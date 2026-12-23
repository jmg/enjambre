"""Lleva una tarea de principio a fin: espera lugar, copia, prepara, corre y trae.
Si la PC se cae en el medio, la manda a otra."""
import json
import os
import socket
import subprocess
import threading
import time

from . import base, copia, red, reparto
from .config import Error, pcs


class Cancelada(Exception):
    pass


class Grupo:
    """Copias que comparten las partes de un mismo trabajo: se copia una vez por PC."""

    def __init__(self, proy):
        self.proy, self.copias, self.candado = proy, {}, threading.Lock()

    def lugar(self, pc, uid):
        with self.candado:
            if pc.nombre not in self.copias:
                n = base.tomar_copia(pc.nombre, self.proy.clave, uid)
                self.copias[pc.nombre] = {"n": n, "lista": False, "candado": threading.Lock()}
            return self.copias[pc.nombre]

    def perder(self, pc):
        with self.candado:
            c = self.copias.pop(pc.nombre, None)
        if c:
            base.soltar_copia(pc.nombre, self.proy.clave, c["n"])

    def soltar(self):
        for nombre, c in list(self.copias.items()):
            base.soltar_copia(nombre, self.proy.clave, c["n"])
        self.copias.clear()


class Ejecutor:
    def __init__(self, id_, proy, grupo=None, mostrar=None, avisar=None):
        self.id, self.proy = id_, proy
        self.grupo, self.grupo_propio = grupo or Grupo(proy), grupo is None
        self.mostrar = mostrar or (lambda canal, datos: None)
        self._avisar = avisar or (lambda texto: None)
        self.cancelar = threading.Event()
        self.registro = None
        self._visto, self._corte = 0, False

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
        avisado, dicho = time.monotonic() + 3, None
        while True:
            if self.cortar():
                raise Cancelada
            t = base.tarea(self.id)
            pedido = base.pedido(t)
            disponibles = pcs()
            posibles = reparto.permitidas(pedido, disponibles)
            if not posibles:
                raise Error("No queda ninguna PC donde correrla" + (
                    ": «%s» no está o está desactivada." % pedido["en"] if pedido["en"] and not pedido["excluir"]
                    else " (fallaron: %s)." % ", ".join(pedido["excluir"]) if pedido["excluir"] else "."))
            buenas, errores = red.medidas(disponibles)
            razones = {p.nombre: reparto.imposible(pedido, reparto.capacidad(p, buenas[p.nombre], []))
                       for p in posibles if p.nombre in buenas}
            if len(razones) == len(posibles) and all(razones.values()):
                raise Error("Ninguna PC puede con esta tarea: " + "; ".join(
                    "%s %s" % x for x in razones.items()) + ".")
            with base.abrir(True) as con:
                base.limpiar_muertas(con)
                destino = reparto.turno(t["uid"], base.en_espera(con), disponibles, buenas,
                                        base.reservas(con, buenas), time.time())
                if destino:
                    con.execute("UPDATE tareas SET estado='copiando', pc=?, empezo=COALESCE(empezo,?), "
                                "intentos=intentos+1, usada=0 WHERE id=?", (destino, time.time(), self.id))
                    return next(p for p in disponibles if p.nombre == destino)
            if time.monotonic() > avisado:
                texto = "esperando lugar" if any(p.nombre in buenas for p in posibles) else \
                    "ninguna PC contesta (%s)" % "; ".join("%s: %s" % x for x in errores.items())
                if texto != dicho:
                    self.avisar(texto)
                    dicho = texto
                avisado = time.monotonic() + 20
            time.sleep(0.5)

    def _spec(self, t, pc, dir_, comando, uid=None):
        return {"uid": uid or t["uid"], "dir": dir_, "cmd": comando, "cpus": t["cpus"],
                "memoria": t["memoria"], "gpu": bool(t["gpu"]), "limite": t["opciones"].get("limite"),
                "login": not pc.local, "antes": pc.antes, "quien": socket.gethostname(),
                "nombre": self.proy.raiz.name, "env": {
                    "ENJAMBRE": "1", "ENJAMBRE_PC": pc.nombre, "ENJAMBRE_TAREA": str(t["id"])}}

    def _medida(self, m):
        base.poner(self.id, usada=m["usada"], pico=max(m["pico"], base.tarea(self.id)["pico"]))

    def _copiar(self, pc, t, c):
        with c["candado"]:
            if c["lista"]:
                return
            self.avisar("copiando a %s" % pc.nombre)
            inicio = time.monotonic()
            bytes_ = copia.llevar(pc, self.proy, c["n"], self.cortar, self.avisar)
            self.avisar("copiado: %.1f MB nuevos en %.1f s" % (bytes_ / 1e6, time.monotonic() - inicio))
            comando, huella = copia.preparacion(self.proy)
            if comando and t["opciones"].get("preparar", True):
                base.poner(self.id, estado="preparando")
                spec = self._spec(t, pc, copia.carpeta(self.proy, c["n"]),
                                  copia.comando_preparar(comando, huella))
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
                if fin["codigo"]:
                    self.mostrar("e", b"".join(cola)[-3000:])
                    raise Error("No se pudieron instalar las dependencias en %s (código %s)."
                                % (pc.nombre, fin["codigo"]))
            c["lista"] = True

    def _intento(self, pc, t):
        o = t["opciones"]
        if pc.local:
            c, dir_ = None, str(self.proy.raiz)
        elif o.get("sin_copiar"):
            c, dir_ = None, ""
        else:
            c = self.grupo.lugar(pc, t["uid"])
            dir_ = copia.carpeta(self.proy, c["n"])
            self._copiar(pc, t, c)
        spec = self._spec(t, pc, os.path.normpath(os.path.join(dir_, self.proy.subcarpeta))
                          if dir_ else "", t["comando"])
        spec["path"] = copia.caminos(self.proy, dir_) if dir_ else []
        base.poner(self.id, estado="corriendo")
        self.avisar("corriendo en %s" % pc.nombre)
        parar, tunel = threading.Event(), None
        try:
            if not pc.local and o.get("puertos"):
                tunel = threading.Thread(target=self._cuidar_tunel, daemon=True,
                                         args=(pc, o["puertos"], self._tunel(pc, o["puertos"]), parar))
                tunel.start()
            if c and o.get("vivo"):
                threading.Thread(target=self._vivo, args=(pc, c["n"], parar), daemon=True).start()
            fin = red.correr(pc, spec, self._salida, self._medida, self.cortar, self.avisar)
        finally:
            parar.set()
            if tunel:
                tunel.join(5)
        if fin["motivo"] == "cancelada":
            raise Cancelada
        if fin["motivo"] == "sin contacto":
            raise red.Perdida("se cortó la conexión")
        if fin["motivo"] == "tiempo":
            self.avisar("se pasó del límite de %s s" % o["limite"])
            fin["codigo"] = 124
        elif fin["motivo"]:
            self.avisar(fin["motivo"])
        if c and o.get("traer"):
            base.poner(self.id, estado="trayendo")
            destino = self.proy.raiz / o["traer_a"] if o.get("traer_a") else None
            for ruta in copia.traer(pc, self.proy, c["n"], o["traer"], destino, self.cortar, self.avisar):
                self.avisar("no hay «%s» para traer" % ruta)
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

    def _tunel(self, pc, puertos):
        orden = red.ssh(pc) + ["-N", "-o", "ExitOnForwardFailure=yes"]
        for aca, alla in puertos:
            orden += ["-L", "127.0.0.1:%d:127.0.0.1:%d" % (aca, alla)]
        p = subprocess.Popen(orden + [pc.ssh], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, start_new_session=True)
        time.sleep(1)
        if p.poll() is not None:
            raise Error("No pude abrir el puerto: " + p.stderr.read().decode("utf-8", "replace").strip()[-300:])
        for aca, _ in puertos:
            self.avisar("abierto en http://localhost:%d" % aca)
        return p

    def _vivo(self, pc, n, parar):
        """Vuelve a copiar cuando cambia algo, para trabajar con recarga automática."""
        def foto():
            f = set()
            fuera = set(copia.NUNCA)
            for d, carpetas, archivos in os.walk(self.proy.raiz):
                carpetas[:] = [x for x in carpetas if x not in fuera]
                for a in archivos:
                    try:
                        s = os.stat(os.path.join(d, a))
                        f.add((d, a, s.st_mtime_ns, s.st_size))
                    except OSError:
                        pass
            return f
        antes = foto()
        while not parar.wait(1):
            ahora = foto()
            if ahora != antes:
                try:
                    copia.llevar(pc, self.proy, n)
                    antes = ahora
                    self.avisar("cambios copiados a %s" % pc.nombre)
                except (red.Perdida, Error) as e:
                    self.avisar(str(e))

    def correr(self):
        """Devuelve el código de salida del comando."""
        estado, codigo, nota = "error", 1, ""
        dueno, inicio = base.yo()
        base.poner(self.id, dueno=dueno, dueno_inicio=inicio)
        self.registro = open(base.registro(self.id), "ab", buffering=0)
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
                    self.grupo.perder(pc)
                    red.marcar_caida(pc, str(e))
                    o = t["opciones"]
                    self.avisar("se perdió %s: %s" % (pc.nombre, e))
                    if t["intentos"] > o.get("reintentos", 2):
                        codigo, nota = 75, "se perdió la PC: %s" % e
                        break
                    if not o.get("en"):
                        o["excluir"] = sorted(set(o.get("excluir", [])) | {pc.nombre})
                        if not reparto.permitidas(base.pedido(t), pcs()):
                            o["excluir"] = []       # ya fallaron todas: que vuelva la que vuelva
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
    return Ejecutor(id_, config.proyecto(raiz / t["subcarpeta"], raiz))
