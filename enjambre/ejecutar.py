"""Lleva una tarea de principio a fin: espera lugar, copia, prepara, corre y trae.
Si la PC se cae en el medio, la manda a otra."""
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time

from . import base, copia, datos, red, reparto
from .config import Error, pcs


class Cancelada(Exception):
    pass


class Grupo:
    """Lo que comparten las partes de un mismo trabajo. Sobre todo las copias: se copia una vez por PC."""

    def __init__(self, proy):
        self.proy, self.copias, self.viejas, self.candado = proy, {}, [], threading.Lock()
        self.vistas, self.mal = [], None

    def lugar(self, pc, uid):
        with self.candado:
            if pc.nombre not in self.copias:
                n = base.tomar_copia(pc.ssh, self.proy.clave, uid)      # el nombre se lo pueden cambiar
                self.copias[pc.nombre] = {"pc": pc, "n": n, "lista": False, "rota": None, "usan": set(),
                                          "candado": threading.Lock()}
            self.copias[pc.nombre]["usan"].add(uid)
            return self.copias[pc.nombre]

    def dejar(self, c, uid, perdida=False):
        """La parte `uid` ya no usa esa copia. Si la perdió, la próxima arma otra; pero mientras una
        hermana siga corriendo ahí, el número no se suelta: el que lo tome le borraría lo suyo."""
        if c is None:
            return
        with self.candado:
            c["usan"].discard(uid)
            if perdida and self.copias.get(c["pc"].nombre) is c:    # si no, otra parte ya empezó una nueva
                self.viejas.append(self.copias.pop(c["pc"].nombre))
            if c in self.viejas and not (c["lista"] and c["usan"]):
                self.viejas.remove(c)
                base.soltar_copia(c["pc"].ssh, self.proy.clave, c["n"])

    def soltar(self):
        for c in [*self.copias.values(), *self.viejas]:
            base.soltar_copia(c["pc"].ssh, self.proy.clave, c["n"])
        self.copias.clear()
        self.viejas.clear()

    def pcs(self, avisar):
        """También las que están en pausa. Mientras alguien edita el archivo y está mal o vacío, las
        de antes: que no se caigan todas las que esperan."""
        try:
            self.vistas, self.mal = pcs(todas=True) or self.vistas, None
        except Error as e:
            if not self.vistas:
                raise
            if str(e) != self.mal:
                self.mal = str(e)
                avisar("%s. Mientras, sigo con las PCs de antes." % self.mal.rstrip("."))
        return self.vistas


class Ejecutor:
    def __init__(self, id_, proy, grupo=None, mostrar=None, avisar=None):
        self.id, self.proy = id_, proy
        self.grupo, self.grupo_propio = grupo or Grupo(proy), grupo is None
        self.mostrar = mostrar or (lambda canal, datos: None)
        self._avisar = avisar or (lambda texto: None)
        self.cancelar = threading.Event()
        self.registro = None
        self._visto, self._corte, self._c = 0, False, None

    def avisar(self, texto):
        if self.registro:
            self.registro.write(("[enjambre] %s\n" % texto).encode())
        self._avisar(texto)

    def cortar(self):
        if self.cancelar.is_set():
            return True
        if time.monotonic() - self._visto > 1:
            self._visto = time.monotonic()
            self._corte = bool(base.tarea(self.id)["cortar"])
        return self._corte

    def _salida(self, canal, datos):
        self.registro.write(datos)
        self.mostrar(canal, datos)

    def esperar_lugar(self):
        llego = time.monotonic()
        avisado, dicho = llego + 3, None
        while True:
            if self.cortar():
                raise Cancelada
            t = base.tarea(self.id)
            pedido, o = base.pedido(t), t["opciones"]
            todas = self.grupo.pcs(self.avisar)
            en_pausa = [p.nombre for p in reparto.permitidas(pedido, todas) if not p.activa]
            disponibles = [p for p in todas if p.activa]
            posibles = reparto.permitidas(pedido, disponibles)
            sin_datos = "; ".join("%s %s" % (p.nombre, reparto.sin_datos(pedido, p)) for p in disponibles
                                  if pedido["en"] in (None, p.nombre) and reparto.sin_datos(pedido, p))
            if not posibles and not en_pausa and not o.get("perdidas"):
                raise Error("No queda ninguna PC donde correrla" + (
                    ": %s." % sin_datos if sin_datos and not pedido["excluir"]
                    else ": «%s» ya no está." % pedido["en"] if pedido["en"] and not pedido["excluir"]
                    else " (fallaron: %s)." % ", ".join(pedido["excluir"]) if pedido["excluir"] else "."))
            buenas, errores = red.medidas(disponibles)
            razones = {p.nombre: reparto.imposible(pedido, reparto.capacidad(p, buenas[p.nombre], []))
                       for p in posibles if p.nombre in buenas}
            # Ninguna otra contesta y puede, o hace rato que no tiene lugar: que vuelva la que vuelva.
            if o.get("perdidas") and (None not in razones.values() or time.monotonic() - llego > reparto.PACIENCIA):
                o["excluir"] = sorted(set(o["excluir"]) - set(o.pop("perdidas")))
                base.poner(self.id, opciones=json.dumps(o))
                continue
            if razones and len(razones) == len(posibles) and all(razones.values()):
                nadie = "; ".join("%s %s" % x for x in razones.items())
                if not en_pausa:
                    raise Error("Ninguna PC puede con esta tarea: " + nadie + ".")
                posibles, sin_datos = [], nadie     # la que está en pausa puede ser la que sirve
            if time.time() - t["visto"] > base.PIDIENDO / 3:
                base.poner(self.id, visto=time.time())
            # Primero sin tomar la cola: casi siempre no hay lugar, y con muchas esperando nadie más podría escribir.
            for tomar in (False, True):
                with base.abrir(tomar) as con:
                    base.limpiar_muertas(con)
                    destino = reparto.turno(t["uid"], base.en_espera(con, t), disponibles, buenas,
                                            base.reservas(con, buenas), time.time())
                    if destino and tomar:
                        con.execute("UPDATE tareas SET estado='copiando', pc=?, empezo=COALESCE(empezo,?), "
                                    "intentos=intentos+1, usada=0 WHERE id=?", (destino, time.time(), self.id))
                        return next(p for p in disponibles if p.nombre == destino)
                if not destino:
                    break
            if time.monotonic() > avisado:
                mudas = [n for n in razones if pedido["gpu"] and buenas[n].get("placa_muda")]
                texto = "espero a que conteste nvidia-smi en %s" % ", ".join(mudas) if mudas else \
                    "esperando lugar" if any(p.nombre in buenas for p in posibles) else \
                    "ninguna PC contesta (%s)" % "; ".join("%s: %s" % x for x in errores.items()) if posibles else \
                    "en pausa: %s. Para que siga: enjambre pc activar %s" % (", ".join(en_pausa), en_pausa[0])
                texto += ". Las otras no sirven: " + sin_datos if sin_datos else ""
                fallaron = set(pedido["excluir"]) - set(o.get("perdidas", ()))
                texto += ". Ya fallaron: " + ", ".join(sorted(fallaron)) if fallaron else ""
                if texto != dicho:
                    self.avisar(texto)
                    dicho = texto
                avisado = time.monotonic() + 20
            time.sleep(0.5)

    def _spec(self, t, pc, dir_, comando, uid=None):
        env = {"ENJAMBRE": "1", "ENJAMBRE_PC": pc.nombre, "ENJAMBRE_TAREA": str(t["id"])}
        if t["opciones"].get("datos"):
            env["DATOS"] = pc.datos
        if self._c:
            # Compose usa el nombre de la carpeta, y ese lo pueden compartir dos copias y un proyecto de esa PC.
            env["COMPOSE_PROJECT_NAME"] = re.sub(r"[^a-z0-9_-]", "-", (
                "%s-c%d" % (self.proy.clave, self._c["n"])).lower()).lstrip("_-")
        return {"uid": uid or base.uid_alla(t), "dir": dir_, "cmd": comando, "cpus": t["cpus"],
                "memoria": t["memoria"], "gpu": bool(t["gpu"]), "limite": t["opciones"].get("limite"),
                "login": not pc.local, "antes": pc.antes, "quien": socket.gethostname(),
                "nombre": self.proy.raiz.name, "sin_fin": t["opciones"].get("sin_fin"), "env": env}

    def _medida(self, m):
        base.poner(self.id, usada=m["usada"], pico=max(m["pico"], base.tarea(self.id)["pico"]))

    def _copiar(self, pc, t, c):
        """La primera parte que llega copia y prepara; las demás esperan y usan lo mismo."""
        while not c["candado"].acquire(timeout=0.5):
            if self.cortar():
                raise Cancelada
        try:
            if c["rota"]:
                raise c["rota"]
            if c["lista"]:
                return
            try:
                self._copiar_ya(pc, t, c)
            except (red.Perdida, Error) as e:
                c["rota"] = e
                raise
        finally:
            c["candado"].release()

    def _copiar_ya(self, pc, t, c):
        solas = base.hubo_cortes(pc.tolerancia + 30) and base.huerfanas(
            red.medidas([pc], fresca=0)[0].get(pc.nombre))
        if solas:
            self.avisar("corto en %s lo que quedó de una tarea anterior" % pc.nombre)
            red.cortar_alla(pc, solas)
        self.avisar("copiando a %s" % pc.nombre)
        inicio = time.monotonic()
        bytes_ = copia.llevar(pc, self.proy, c["n"], self.cortar, self.avisar)
        self.avisar("copiado: %.1f MB nuevos en %.1f s" % (bytes_ / 1e6, time.monotonic() - inicio))
        pasos = copia.preparacion(self.proy) if t["opciones"].get("preparar", True) else []
        if pasos:
            base.poner(self.id, estado="preparando")
            spec = self._spec(t, pc, copia.carpeta(self.proy, c["n"]),
                              copia.comando_preparar(self.proy, pasos), base.uid_alla(t, True))
            spec["limite"] = 1800
            cola = []

            def guardar(_, datos):
                self.registro.write(datos)
                cola.append(datos)
                del cola[:-40]
                if b"Instalando dependencias" in datos:
                    self._avisar("instalando dependencias en %s (solo la primera vez)" % pc.nombre)
            fin = red.correr(pc, spec, guardar, self._medida, self.cortar, self.avisar)
            if fin["motivo"] == "cancelada":
                raise Cancelada
            if fin["motivo"] == "sin contacto":
                raise red.Suelta("se cortó la conexión")
            if fin["codigo"]:
                texto = b"".join(cola)
                self.mostrar("e", texto[-3000:])
                if re.search(rb"not a git repository|without the \.git folder", texto):
                    self.avisar("esta copia no lleva .git. Si hace falta: incluir = .git en .enjambre.ini")
                m = red.medidas([pc], fresca=0)[0].get(pc.nombre)
                if b"No space left on device" in texto or m and m["disco_libre"] < 50:
                    copia.borrar_copia(pc, self.proy, c["n"])
                    raise red.SinLugar("se llenó el disco al instalar las dependencias")
                raise red.SinLugar("no se pudieron instalar las dependencias (código %s)" % fin["codigo"])
        c["lista"] = True

    def _intento(self, pc, t):
        o, self._c = t["opciones"], None
        destino = self.proy.raiz / o["traer_a"] if o.get("traer_a") else None
        if destino and t["intentos"] > 1:       # lo que alcanzó a venir de la PC que se perdió no es de este intento
            shutil.rmtree(str(destino), ignore_errors=True)
        if pc.local:
            c, dir_ = None, str(self.proy.raiz)
        elif o.get("sin_copiar"):
            c, dir_ = None, ""
        else:
            c = self._c = self.grupo.lugar(pc, t["uid"])
            dir_ = copia.carpeta(self.proy, c["n"])
            antes = self._foto() if o.get("vivo") else None     # antes de copiar: así no se pierde ningún cambio
            self._copiar(pc, t, c)
        spec = self._spec(t, pc, os.path.normpath(os.path.join(dir_, self.proy.subcarpeta))
                          if dir_ else "", (copia.poner_marca(self.proy, c["n"]) if c and o.get("traer_a") else "")
                          + o.get("inicio", "") + t["comando"])
        spec["path"] = copia.caminos(self.proy, dir_) if dir_ else []
        testigo = None
        if pc.local and (o.get("datos") or pc.datos and (str(self.proy.raiz) + "/").startswith(pc.datos + "/")):
            testigo = datos.Testigo()
        elif o.get("datos"):
            datos.comprobar(pc, self.cortar, self.avisar)
        base.poner(self.id, estado="corriendo")
        desde = time.time() - 0.02      # la fecha de un archivo puede atrasar unos milésimos
        self.avisar("corriendo en %s" % pc.nombre)
        parar, tunel = threading.Event(), None
        for aca, alla in o.get("puertos") or [] if pc.local else []:
            self.avisar("le tocó a esta PC: está en http://localhost:%d" % alla)
        try:
            if not pc.local and o.get("puertos"):
                tunel = threading.Thread(target=self._cuidar_tunel, daemon=True,
                                         args=(pc, o["puertos"], self._tunel(pc, o["puertos"]), parar))
                tunel.start()
            if c and o.get("vivo"):
                threading.Thread(target=self._vivo, args=(pc, c["n"], parar, antes), daemon=True).start()
            fin = red.correr(pc, spec, self._salida, self._medida, self.cortar, self.avisar)
            if testigo and fin["motivo"] != "cancelada" and not testigo.sigue(self.cortar):
                raise datos.Caida("~/datos se cortó mientras corría: lo que hizo no vale")
        finally:
            parar.set()
            if testigo:
                testigo.soltar()
            if tunel:
                tunel.join(5)
        if fin["motivo"] == "cancelada":
            raise Cancelada
        if fin["motivo"] == "sin contacto":
            raise red.Suelta("se cortó la conexión")
        if fin["motivo"] == "tiempo":
            self.avisar("se pasó del límite de %s s" % o["limite"])
            fin["codigo"] = 124
        elif fin["motivo"]:
            self.avisar(fin["motivo"])
        elif fin["codigo"] == 137:
            self.avisar("la mató el sistema (código 137): casi siempre es que faltó memoria")
        faltan = []
        if c and o.get("traer"):
            base.poner(self.id, estado="trayendo")
            faltan = copia.traer(pc, self.proy, c["n"], o["traer"], destino, self.cortar, self.avisar)
        elif pc.local and destino:
            faltan = copia.juntar(self.proy, o["traer"], destino, desde)
        for ruta in faltan:
            self.avisar(("esta parte no dejó nada en «%s»" if destino else "no hay «%s» para traer") % ruta)
        return fin

    def _cuidar_tunel(self, pc, puertos, p, parar):
        """Si se corta, lo vuelve a abrir."""
        while not parar.wait(0.5):
            if p.poll() is not None:
                try:
                    p = self._tunel(pc, puertos)
                except Error:
                    parar.wait(1)
        p.terminate()
        p.wait()
        p.stdin.close()

    def _tunel(self, pc, puertos):
        """Allá corre un cat, en vez de usar -N: si matan a enjambre, el cat se queda sin entrada y ssh sale."""
        orden = red.ssh(pc, tunel=True) + ["-o", "ExitOnForwardFailure=yes"]
        for aca, alla in puertos:
            orden += ["-L", "127.0.0.1:%d:127.0.0.1:%d" % (aca, alla)]
        p = subprocess.Popen(orden + [pc.ssh, "exec cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, start_new_session=True)
        time.sleep(1)
        if p.poll() is not None:
            raise Error("No pude abrir el puerto: " + p.stderr.read().decode("utf-8", "replace").strip()[-300:])
        # ssh escribe una línea por conexión rechazada. Si nadie las lee, a las mil se cuelga.
        threading.Thread(target=lambda: [None for _ in p.stderr], daemon=True).start()
        for aca, _ in puertos:
            self.avisar("abierto en http://localhost:%d" % aca)
        return p

    def _foto(self):
        """({archivo: cómo está}, {carpetas}) de lo que se copia. Lo demás no se mira: allá hay otro propio."""
        archivos, carpetas, saltea = {}, set(), copia.saltea(self.proy)
        raiz = str(self.proy.raiz)
        pila = [raiz]
        while pila:
            try:
                with os.scandir(pila.pop()) as entradas:
                    for x in entradas:
                        ruta, es_carpeta = x.path[len(raiz) + 1:], x.is_dir(follow_symlinks=False)
                        if saltea(ruta + "/" * es_carpeta):
                            continue
                        if es_carpeta:
                            carpetas.add(ruta)
                            pila.append(x.path)
                            continue
                        try:
                            s = x.stat(follow_symlinks=False)
                            archivos[ruta] = s.st_mtime_ns, s.st_size, s.st_mode
                        except OSError:         # se borró mientras miraba
                            pass
            except OSError:
                pass
        return archivos, carpetas

    def _vivo(self, pc, n, parar, antes):
        """Vuelve a copiar cuando cambia algo, para trabajar con recarga automática.

        Allá solo se borra lo que se borró acá: lo que creó el servidor (su base, lo que
        compiló) tiene que quedar.
        """
        archivos, carpetas, dicho = set(antes[0]), antes[1], None       # lo que pudo haber llegado allá
        while not parar.wait(1):
            ahora = self._foto()
            sobran = archivos - ahora[0].keys(), carpetas - ahora[1]
            if ahora == antes and not any(sobran):
                continue
            try:
                if any(sobran):         # primero: donde había una carpeta puede ir un archivo
                    copia.borrar_alla(pc, self.proy, n, *sobran)
                archivos, carpetas = archivos | ahora[0].keys(), carpetas | ahora[1]
                fue = set()             # también lo que apareció y se borró mientras copiaba
                copia.llevar(pc, self.proy, n, parar.is_set, borrar=False, fue=fue)
                archivos = ahora[0].keys() | {x for x in fue if x[-1:] != "/"}
                carpetas = ahora[1] | {x[:-1] for x in fue if x[-1:] == "/"} - {"."}
                antes, dicho = ahora, None
                self.avisar("cambios copiados a %s" % pc.nombre)
            except copia.Cortada:       # terminó la tarea
                return
            except (red.Perdida, Error) as e:
                if str(e) != dicho:
                    dicho = str(e)
                    self.avisar(dicho)

    def _otras(self, t):
        """Las PCs que le quedan a una que ya falló en alguna."""
        return reparto.permitidas(base.pedido(t), [p for p in self.grupo.pcs(self.avisar) if p.activa])

    def correr(self):
        """Devuelve el código de salida del comando."""
        estado, codigo, nota = "error", 1, ""
        dueno, inicio = base.yo()
        # Si tardó en arrancar, ya la dieron por muerta: vuelve a la cola.
        base.poner(self.id, dueno=dueno, dueno_inicio=inicio, estado="espera", termino=None, nota="")
        self.registro = open(base.registro(self.id), "ab", buffering=0)
        t = base.tarea(self.id)
        try:
            while True:
                pc = self.esperar_lugar()
                t = base.tarea(self.id)
                try:
                    fin = self._intento(pc, t)
                    codigo = fin["codigo"]
                    estado = "lista" if codigo == 0 else "fallo"
                    break
                except red.Perdida as e:
                    if self.cortar():
                        raise Cancelada
                    o, sin_lugar = t["opciones"], isinstance(e, red.SinLugar)
                    self.grupo.dejar(self._c, t["uid"], perdida=not sin_lugar)  # así, las demás del grupo ni lo intentan ahí
                    if sin_lugar:
                        self.avisar("%s: %s" % (pc.nombre, e))
                        o["excluir"] = sorted(set(o.get("excluir", [])) | {pc.nombre})
                        o["sin_lugar"] = o.get("sin_lugar", 0) + 1      # ahí no corrió: no gasta un intento
                        if o.get("en") or not self._otras(t) and not o.get("perdidas"):
                            nota = "%s: %s" % (pc.nombre, e)
                            break
                        base.poner(self.id, estado="espera", pc=None, opciones=json.dumps(o))
                        continue
                    if isinstance(e, datos.Caida):
                        nota = str(e)
                    else:
                        if not isinstance(e, red.Suelta):
                            red.marcar_caida(pc, str(e))
                        nota = "se perdió %s: %s" % (pc.nombre, e)
                    self.avisar(nota)
                    if t["intentos"] - o.get("sin_lugar", 0) > o.get("reintentos", 2):
                        codigo = 75
                        break
                    nota = ""
                    if not o.get("en") and not (o.get("datos") and pc.datos_id):    # sin esa, la carpeta no está en ninguna
                        for x in ("excluir", "perdidas"):
                            o[x] = sorted(set(o.get(x, [])) | {pc.nombre})
                    self.avisar("vuelve a la cola")
                    base.poner(self.id, estado="espera", pc=None, opciones=json.dumps(o))
        except (Cancelada, copia.Cortada):
            estado, codigo, nota = "cancelada", 130, "cancelada"
            self.avisar("cancelada")
        except Error as e:
            nota = str(e)
            self.avisar(nota)
        except BaseException as e:
            nota = "error de enjambre: %r" % e
            raise
        finally:
            base.poner(self.id, estado=estado, codigo=codigo, termino=time.time(), nota=nota)
            self.grupo.dejar(self._c, t["uid"])
            if self.grupo_propio:
                self.grupo.soltar()
            self.registro.close()
        return codigo


def desde_base(id_):
    """Rearma el ejecutor de una tarea encolada."""
    from . import config
    t = base.tarea(id_)
    raiz = config.Path(t["raiz"])
    if not raiz.is_dir():
        base.poner(id_, estado="error", termino=time.time(), nota="ya no existe la carpeta")
        raise Error("Ya no existe %s." % raiz)
    return Ejecutor(id_, config.proyecto(raiz / t["subcarpeta"], raiz, not t["opciones"].get("sin_copiar")))
