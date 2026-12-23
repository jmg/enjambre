"""Hablar con las PCs: medirlas y correr cosas en ellas."""
import json
import os
import shlex
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import base, config

CODIGO = Path(__file__).with_name("agente.py").read_bytes()
ARRANQUE = ("import sys;n=int(sys.stdin.buffer.readline());"
            "exec(compile(sys.stdin.buffer.read(n),'agente','exec'),{'__name__':'agente'})")
SILENCIO = float(os.environ.get("ENJAMBRE_SILENCIO", 20))   # s sin noticias: la PC se cayó
CASTIGO = 60     # s sin usar una PC que se cayó: más que lo que tarda ella en cortar lo suyo
FRESCA = 4       # s que vale una medida


class Perdida(Exception):
    """Se perdió la PC: la tarea puede ir a otra."""


def ssh(pc):
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=3", *pc.opciones]


def _agente(pc, modo):
    if pc.local:
        return [sys.executable, "-c", ARRANQUE, modo]
    return ssh(pc) + [pc.ssh, "exec python3 -c %s %s" % (shlex.quote(ARRANQUE), modo)]


def _sobre():
    return b"%d\n" % len(CODIGO) + CODIGO


def medir(pc):
    try:
        r = subprocess.run(_agente(pc, "medir"), input=_sobre(), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=15)
    except subprocess.TimeoutExpired:
        raise Perdida("no contestó en 15 s")
    for linea in reversed(r.stdout.decode("utf-8", "replace").splitlines()):
        if linea.startswith("{"):
            return json.loads(linea)
    lineas = [x for x in r.stderr.decode("utf-8", "replace").strip().splitlines() if x.strip()]
    raise Perdida(lineas[-1][:200] if lineas else "no contestó (código %s)" % r.returncode)


def medidas(pcs, fresca=FRESCA):
    """{nombre: medida} de las que contestan. Guarda todo para la cola y el panel."""
    ahora = time.time()
    with base.abrir() as con:
        filas = {f["pc"]: dict(f) for f in con.execute("SELECT * FROM medidas")}
    viejas = [p for p in pcs if p.nombre not in filas
              or (ahora - filas[p.nombre]["hora"] > fresca and ahora > filas[p.nombre]["caida_hasta"])]

    def una(pc):
        try:
            return pc.nombre, medir(pc), None
        except (Perdida, OSError, ValueError) as e:
            return pc.nombre, None, str(e)
    if viejas:
        with ThreadPoolExecutor(len(viejas)) as grupo:
            nuevas = list(grupo.map(una, viejas))
        with base.abrir(True) as con:
            for nombre, datos, error in nuevas:
                ahora = time.time()
                filas[nombre] = {"pc": nombre, "hora": ahora, "datos": json.dumps(datos) if datos else None,
                                 "error": error, "caida_hasta": ahora + 8 if error else 0}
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
                    (pc.nombre, ahora, motivo, ahora + CASTIGO))


def correr(pc, tarea, salida, medida=None, cortar=None):
    """Corre `tarea` en la PC. salida(canal, bytes) recibe stdout ('o') y stderr ('e').

    Devuelve el fin: {codigo, motivo, pico, segundos}. Levanta Perdida si se cae.
    """
    p = subprocess.Popen(_agente(pc, "correr"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, start_new_session=True)   # Ctrl-C lo manejamos nosotros
    estado = {"vista": time.monotonic(), "fin": None, "roto": None, "errores": b""}

    def leer_errores():
        for linea in p.stderr:
            estado["errores"] = (estado["errores"] + linea)[-2000:]

    def exacto(n):
        datos = p.stdout.read(n)
        if len(datos) < n:
            raise EOFError
        return datos

    def leer():
        from .agente import MAGIA
        try:
            visto = b""
            while not visto.endswith(MAGIA):        # se saltea lo que imprima un .bashrc
                visto = (visto + exacto(1))[-len(MAGIA):]
            while True:
                tipo, largo = struct.unpack(">cI", exacto(5))
                datos = exacto(largo)
                estado["vista"] = time.monotonic()
                if tipo in b"oe":
                    salida(tipo.decode(), datos)
                elif tipo == b"m" and medida:
                    medida(json.loads(datos))
                elif tipo == b"f":
                    estado["fin"] = json.loads(datos)
                    return
        except EOFError:
            pass
        except Exception as e:
            estado["roto"] = e

    hilos = [threading.Thread(target=f, daemon=True) for f in (leer, leer_errores)]
    for h in hilos:
        h.start()
    pedido = False
    try:
        try:
            p.stdin.write(_sobre() + json.dumps(tarea).encode() + b"\n")
            p.stdin.flush()
        except OSError:
            pass
        proximo = 0
        while hilos[0].is_alive():
            ahora = time.monotonic()
            if ahora - estado["vista"] > SILENCIO:
                raise Perdida("dejó de contestar")
            if cortar and not pedido and cortar():
                pedido, proximo = True, 0
            if ahora >= proximo:
                proximo = ahora + 3
                try:
                    p.stdin.write(b"cortar\n" if pedido else b"\n")
                    p.stdin.flush()
                except OSError:
                    pass
            hilos[0].join(0.1)
        if estado["roto"]:
            raise estado["roto"]
        if estado["fin"] is None:
            hilos[1].join(1)
            texto = estado["errores"].decode("utf-8", "replace").strip().splitlines()
            raise Perdida(texto[-1][:200] if texto else "se cortó la conexión")
        return estado["fin"]
    finally:
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(1 if estado["fin"] else 8 if pc.local else 0.5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
