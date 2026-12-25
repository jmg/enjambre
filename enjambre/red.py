"""Hablar con las PCs: medirlas y correr cosas en ellas."""
import json
import random
import shlex
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import base
from .agente import MAGIA

CODIGO = Path(__file__).with_name("agente.py").read_bytes()
ARRANQUE = ("import sys;n=int(sys.stdin.buffer.readline());"
            "exec(compile(sys.stdin.buffer.read(n),'agente','exec'),{'__name__':'agente'})")
SILENCIO = 12    # s sin noticias: se tira esa conexión y se abre otra
FRESCA = 4       # s que vale una medida
PASADA = 15      # s más que se la puede usar mientras otro enjambre toma la nueva
MIDIENDO = threading.Lock()
FALLAS = {}             # veces seguidas que cada PC no contestó, en este proceso

# Con esto no sirve insistir: no es la señal.
SIN_VUELTA = ("Permission denied", "Host key verification failed", "Too many authentication failures")
APAGADA = ("Connection refused", "No route to host", "Could not resolve", "timed out")


class Perdida(Exception):
    """Se perdió la PC: la tarea puede ir a otra."""


class Suelta(Perdida):
    """La PC contesta y ahí ya no corre: no hace falta esperarla."""


class Rechazo(Perdida):
    """ssh no pudo entrar."""


class SinLugar(Perdida):
    """La PC contesta, pero no puede con esta tarea: sin disco, sin rsync, no pudo instalar o no ve
    la carpeta compartida."""


def ssh(pc, tunel=False, espera=6):
    """Sin nada de ~/.ssh/config que rompa esto: terminal, comandos o puertos propios, ni la
    conexión compartida (ControlMaster), que tras un corte deja colgadas a las nuevas. Tampoco avisos
    (Banner, cifrado viejo): al copiar parecerían errores de rsync. En un túnel sí: con INFO dice por
    qué no deja pasar una conexión."""
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=%d" % espera, "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=3", "-o", "ConnectionAttempts=1", "-o", "ControlMaster=no",
            "-o", "ControlPath=none", "-o", "RemoteCommand=none", "-o", "LogLevel=%s" % ("INFO" if tunel else "ERROR"),
            *([] if tunel else ["-o", "ClearAllForwardings=yes"]), *pc.opciones]


def _agente(pc, modo, espera=6):
    if pc.local:
        return [sys.executable, "-I", "-c", ARRANQUE, modo]
    return ssh(pc, espera=espera) + [pc.ssh, "exec python3 -I -c %s %s" % (shlex.quote(ARRANQUE), modo)]


def _sobre():
    return b"%d\n" % len(CODIGO) + CODIGO


def revisada(m):
    """Cada dato con su tipo: una PC que contesta mal no tiene que trabar a las demás."""
    def n(x):
        return min(max(0, x), 1 << 50)
    return {**{k: str(m[k]) for k in ("host", "python", "arranque")},
            **{k: n(m[k]) for k in ("cpus", "uso", "carga", "memoria", "disponible", "disco_libre")},
            "gpus": [{"nombre": str(g["nombre"]), **{k: n(g[k]) for k in ("memoria", "libre", "uso")}} for g in m["gpus"]],
            "placa_muda": bool(m["placa_muda"]),
            "activos": [{"uid": str(a["uid"]), **{k: bool(a.get(k)) for k in ("gpu", "sin_fin")},
                         **{k: n(a[k]) for k in ("cpus", "memoria", "usada")}} for a in m["activos"]]}


def medir(pc, espera=6):
    """Con muchas conexiones a la vez, sshd rechaza algunas al azar (MaxStartups): eso no es
    que la PC esté apagada, así que se prueba de nuevo."""
    for vez in range(4):
        inicio = time.monotonic()
        try:
            return _medir(pc, espera)
        except Rechazo as e:
            if vez == 3 or time.monotonic() - inicio > 3 or any(x in str(e) for x in SIN_VUELTA + APAGADA):
                raise
        time.sleep(random.uniform(0.2, 0.6) * (vez + 1))


def _medir(pc, espera):
    limite = 3 + 2 * espera     # la de ssh no cuenta lo que se traba después de entrar: su bash, su disco
    try:
        r = subprocess.run(_agente(pc, "medir", espera), input=_sobre(), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=limite)
    except subprocess.TimeoutExpired:
        raise Perdida("no contestó en %d s" % limite)
    for linea in reversed(r.stdout.decode("utf-8", "replace").splitlines()):
        if linea.startswith("{"):
            try:
                return revisada(json.loads(linea))
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                raise Perdida("contestó algo que no entiendo")
    lineas = [x for x in r.stderr.decode("utf-8", "replace").strip().splitlines() if x.strip()]
    raise (Rechazo if r.returncode == 255 else Perdida)(
        lineas[-1][:200] if lineas else "no contestó (código %s)" % r.returncode)


def cortar_alla(pc, uids):
    """Corta tareas que quedaron solas allá. Levanta Perdida si no se pudo."""
    try:
        r = subprocess.run(_agente(pc, "cortar"), input=_sobre() + json.dumps(uids).encode() + b"\n",
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25)
    except subprocess.TimeoutExpired:
        raise Perdida("no contestó en 25 s")
    if r.stdout.split()[-1:] != [b"0"]:
        raise Perdida("sigue ocupada con una tarea anterior")


def medidas(pcs, fresca=FRESCA):
    """{nombre: medida} de las que contestan. Guarda todo para la cola y el panel."""
    with MIDIENDO:      # las partes de un trabajo preguntan todas juntas: con la medida de una alcanza
        return _medidas(pcs, fresca)


def _me_toca(con, f, fresca):
    """¿Hay que medir esa PC? Entre varios enjambres la mide uno, y los demás siguen con la de recién."""
    if f["hora"] > time.time() + 1:         # corrigieron la hora: si no, valdría hasta que llegue esa
        return True
    pasada = time.time() - max(f["hora"] + fresca, f["caida_hasta"])
    if pasada <= 0 or pasada > PASADA or not fresca:
        return pasada > 0
    return not f["midiendo"] and con.execute("UPDATE medidas SET midiendo=1 WHERE pc=? AND hora=? AND midiendo=0",
                                             (f["pc"], f["hora"])).rowcount


def _medidas(pcs, fresca):
    with base.abrir() as con:
        filas = {f["pc"]: dict(f) for f in con.execute("SELECT * FROM medidas")}
        viejas = [p for p in pcs if p.nombre not in filas or _me_toca(con, filas[p.nombre], fresca)]
    hay_otra = any(p.nombre in filas and not filas[p.nombre]["error"] for p in pcs)

    def una(pc):
        # Una que ya estaba apagada no tiene que demorar cada comando. Pero puede ser que esté lenta, y
        # con 2 s no volvería nunca: con todo el tiempo si no hay otra, y si hay, una de cada tres veces.
        apurada = hay_otra and pc.nombre in filas and filas[pc.nombre]["error"] and FALLAS.get(pc.nombre, 0) % 3 < 2
        try:
            m = medir(pc, 2 if apurada else 6)
            FALLAS.pop(pc.nombre, None)
            return pc.nombre, m, None
        except (Perdida, OSError, ValueError) as e:
            FALLAS[pc.nombre] = FALLAS.get(pc.nombre, 0) + 1
            return pc.nombre, None, str(e)
    if viejas:
        with ThreadPoolExecutor(len(viejas)) as grupo:
            nuevas = list(grupo.map(una, viejas))
        with base.abrir(True) as con:
            for nombre, datos, error in nuevas:
                ahora = time.time()
                seguia = filas.get(nombre, {}).get("error")
                filas[nombre] = {"pc": nombre, "hora": ahora, "datos": json.dumps(datos) if datos else None,
                                 "error": error, "caida_hasta": ahora + (20 if seguia else 8) if error else 0}
                con.execute("REPLACE INTO medidas (pc,hora,datos,error,caida_hasta) VALUES "
                            "(:pc,:hora,:datos,:error,:caida_hasta)", filas[nombre])
    buenas, errores = {}, {}
    for p in pcs:
        f = filas[p.nombre]
        if f["datos"] and not f["error"]:
            buenas[p.nombre] = json.loads(f["datos"])
        else:
            errores[p.nombre] = f["error"] or "sin datos"
    return buenas, errores


def marcar_caida(pc, motivo):
    ahora = time.time()
    with base.abrir(True) as con:
        con.execute("REPLACE INTO medidas (pc,hora,datos,error,caida_hasta) VALUES (?,?,NULL,?,?)",
                    (pc.nombre, ahora, motivo, ahora + pc.tolerancia + 10))


def insistir(pc, intento, cortar=None, avisar=None, desde=None):
    """Repite `intento` mientras devuelva un texto (se cortó la conexión), hasta la tolerancia.

    `desde()` dice cuándo se supo algo de la PC por última vez.
    """
    avisar = avisar or (lambda texto: None)
    inicio, avisado = time.monotonic(), False
    while True:
        error = intento()
        if error is None:
            if avisado:
                avisar("volvió la conexión con %s, sigue donde estaba" % pc.nombre)
            return True
        if any(x in error for x in SIN_VUELTA):
            raise Perdida(error)
        if cortar and cortar():
            return False
        if time.monotonic() - (desde() if desde else inicio) > pc.tolerancia:
            raise Perdida(error)
        if not avisado:
            avisar("se cortó la conexión con %s, insisto hasta %d s" % (pc.nombre, pc.tolerancia))
            avisado = True
        time.sleep(1)


def correr(pc, tarea, salida, medida=None, cortar=None, avisar=None):
    """Corre `tarea` en la PC. salida(canal, bytes) recibe stdout ('o') y stderr ('e').

    Si se corta la conexión, vuelve a entrar y sigue desde el mismo byte. Devuelve el
    fin: {codigo, motivo, pico, segundos}. Levanta Perdida si la PC no vuelve a tiempo.
    """
    e = {"desde": 0, "vista": time.monotonic(), "entro": False, "fin": None, "roto": None,
         "atrasada": False}
    tarea = {**tarea, "local": pc.local, "corte": pc.corte}
    avisar = avisar or (lambda texto: None)
    avisado = [False]

    def volvio():
        if avisado[0]:
            avisado[0] = False
            avisar("volvió la conexión con %s, sigue donde estaba" % pc.nombre)

    while True:
        codigo, error = _sesion(pc, tarea, e, salida, medida, cortar, volvio)
        if e["roto"]:
            raise e["roto"]
        if e["fin"]:
            return e["fin"]
        if codigo == 3:
            raise Suelta("la PC se reinició o perdió la tarea")
        if codigo == 4 or "No space left on device" in error or "Disk quota exceeded" in error:
            raise SinLugar("no le queda lugar en el disco")
        # Si alguna vez entró, puede estar corriendo allá: hasta la tolerancia no se la puede dar por perdida.
        if not e["entro"] and (pc.local or codigo not in (255, None) or any(x in error for x in SIN_VUELTA)):
            raise Perdida(error)
        if e["atrasada"]:
            try:
                cortar_alla(pc, [tarea["uid"]])
                return {"codigo": 130, "motivo": "cancelada", "pico": 0, "segundos": 0}
            except Perdida:
                pass
        if cortar and cortar():
            avisar("sin conexión con %s: la tarea se corta sola allá en %d s" % (pc.nombre, pc.corte))
            return {"codigo": 130, "motivo": "cancelada", "pico": 0, "segundos": 0}
        if time.monotonic() - e["vista"] > pc.tolerancia:
            raise Perdida(error)
        if not avisado[0]:
            avisado[0] = True
            avisar("se cortó la conexión con %s, insisto hasta %d s" % (pc.nombre, pc.tolerancia))
        time.sleep(1)


def _sesion(pc, tarea, e, salida, medida, cortar, volvio):
    """Una conexión. Devuelve (código de ssh o None si la tiramos nosotros, error)."""
    p = subprocess.Popen(_agente(pc, "correr"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, start_new_session=True)   # Ctrl-C lo manejamos nosotros
    errores = [b""]
    vista, mostrando = [time.monotonic()], [False]
    llego = [(0, 0)]                    # bytes de esta conexión, desde MAGIA, y cuándo

    def leer_errores():
        for linea in p.stderr:
            errores[0] = (errores[0] + linea)[-2000:]

    def exacto(n):
        datos = p.stdout.read(n)
        if len(datos) < n:
            raise EOFError
        vista[0] = e["vista"] = ahora = time.monotonic()
        if llego[0][0]:
            llego[0] = llego[0][0] + n, ahora
        return datos

    def leer():
        try:
            visto = b""
            while not visto.endswith(MAGIA):        # se saltea lo que imprima un .bashrc
                visto = (visto + exacto(1))[-len(MAGIA):]
            e["entro"] = True
            llego[0] = len(MAGIA), time.monotonic()
            latir()                             # recién con esto la lanza
            volvio()
            while True:
                tipo, largo = struct.unpack(">cI", exacto(5))
                datos = b""
                while len(datos) < largo:           # de a poco: con señal lenta también es avance
                    datos += exacto(min(8192, largo - len(datos)))
                e["desde"] += 5 + largo
                if tipo in b"oe":
                    mostrando[0] = True         # si acá frenan la salida (less), no es un corte
                    salida(tipo.decode(), datos)
                    mostrando[0] = False
                elif tipo == b"m":
                    latir()                 # con la tarea callada, es lo único que llega
                    if medida:
                        medida(json.loads(datos))
                elif tipo == b"f":
                    e["fin"] = json.loads(datos)
                    return
        except EOFError:
            pass
        except Exception as error:
            e["roto"] = error

    def mandar(texto):
        try:
            p.stdin.write(texto)
            p.stdin.flush()
        except (OSError, ValueError):
            pass

    def latir():
        mandar(b"%d %.3f %.3f\n" % (*llego[0], e["vista"]))

    hilos = [threading.Thread(target=f, daemon=True) for f in (leer, leer_errores)]
    for h in hilos:
        h.start()
    tirada = False
    try:
        mandar(_sobre() + json.dumps({**tarea, "desde": e["desde"], "nueva": not e["desde"]}).encode() + b"\n")
        proximo, pedido = 0, 0
        while hilos[0].is_alive():
            ahora = time.monotonic()
            if mostrando[0]:
                vista[0] = e["vista"] = ahora
            if ahora - vista[0] > SILENCIO and not pc.local:
                tirada = True
                break
            if cortar and not pedido and cortar():
                pedido, proximo = ahora, 0
            if pedido and ahora - pedido > 4 and ahora - vista[0] < 1 and not pc.local:
                e["atrasada"] = tirada = True   # queda mucha salida por bajar, y ya no le importa a nadie
                break
            if ahora >= proximo:
                proximo = ahora + 1
                latir()
                if pedido:
                    mandar(b"cortar\n")
            hilos[0].join(0.1)
        if e["roto"]:                   # no se pudo mostrar o guardar la salida: que no siga allá
            mandar(b"cortar\n")
            time.sleep(0.3)
        elif e["fin"]:
            mandar(b"listo\n")
        elif not tirada:
            hilos[1].join(1)
    except BaseException:
        mandar(b"cortar\n")            # nos vamos de golpe: que no quede corriendo
        time.sleep(0.3)
        raise
    finally:
        if tirada:
            p.kill()
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(3)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        hilos[0].join()     # que no se mezcle con lo que lea la conexión siguiente
    texto = errores[0].decode("utf-8", "replace").strip().splitlines()
    return (None if tirada else p.returncode), (
        "dejó de contestar" if tirada else texto[-1][:200] if texto else "se cortó la conexión")
