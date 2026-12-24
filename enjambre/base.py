"""La cola: un SQLite en la PC desde la que se manda el trabajo. Sin servicio de fondo:
cada tarea la maneja su propio proceso, y si ese proceso muere la cola se da cuenta."""
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager

from . import config
from .agente import inicio_de

ACTIVAS = ("copiando", "preparando", "corriendo", "trayendo")
VIVAS = ("espera",) + ACTIVAS
ESQUEMA = """
CREATE TABLE IF NOT EXISTS tareas (
  id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT UNIQUE, grupo TEXT, etiqueta TEXT DEFAULT '',
  comando TEXT, raiz TEXT, subcarpeta TEXT, estado TEXT DEFAULT 'espera', pc TEXT,
  cpus INTEGER, memoria INTEGER, gpu INTEGER, prioridad INTEGER DEFAULT 0,
  creada REAL, empezo REAL, termino REAL, codigo INTEGER, intentos INTEGER DEFAULT 0,
  dueno INTEGER, dueno_inicio TEXT, usada INTEGER DEFAULT 0, pico INTEGER DEFAULT 0,
  cortar INTEGER DEFAULT 0, opciones TEXT DEFAULT '{}', nota TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS por_estado ON tareas(estado);
CREATE TABLE IF NOT EXISTS medidas (pc TEXT PRIMARY KEY, hora REAL, datos TEXT, error TEXT,
  caida_hasta REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS copias (pc TEXT, clave TEXT, n INTEGER, de TEXT, dueno INTEGER,
  dueno_inicio TEXT, PRIMARY KEY (pc, clave, n));
"""


@contextmanager
def abrir(escribir=False):
    config.DIR_DATOS.mkdir(parents=True, exist_ok=True)
    os.chmod(config.DIR_DATOS, 0o700)       # los comandos y registros son privados
    con = sqlite3.connect(config.DIR_DATOS / "cola.db", timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        if con.execute("PRAGMA user_version").fetchone()[0] < 1:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(ESQUEMA + "PRAGMA user_version=1;")
        if escribir:
            con.execute("BEGIN IMMEDIATE")
        yield con
        if escribir:
            con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def yo():
    return os.getpid(), inicio_de(os.getpid())


def _vivo(fila):
    if fila["dueno"] is None:               # recién encolada, su proceso está arrancando
        return time.time() - fila["creada"] < 30
    return inicio_de(fila["dueno"]) == fila["dueno_inicio"]


def crear(comando, proy, *, etiqueta="", grupo=None, cpus=4, memoria=2048, gpu=False,
          prioridad=0, opciones=None, con_dueno=True):
    uid = uuid.uuid4().hex[:16]
    dueno, inicio = yo() if con_dueno else (None, None)
    with abrir(True) as con:
        cur = con.execute(
            "INSERT INTO tareas (uid,grupo,etiqueta,comando,raiz,subcarpeta,cpus,memoria,gpu,prioridad,"
            "creada,dueno,dueno_inicio,opciones) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, grupo or uid, etiqueta, comando, str(proy.raiz), proy.subcarpeta, cpus, memoria,
             int(gpu), prioridad, time.time(), dueno, inicio, json.dumps(opciones or {})))
        return cur.lastrowid


def tarea(id_):
    with abrir() as con:
        fila = con.execute("SELECT * FROM tareas WHERE id=?", (id_,)).fetchone()
    if not fila:
        raise config.Error("No hay una tarea %s." % id_)
    d = dict(fila)
    d["opciones"] = json.loads(d["opciones"])
    return d


def poner(id_, **campos):
    with abrir(True) as con:
        con.execute("UPDATE tareas SET %s WHERE id=?" % ",".join(k + "=?" for k in campos),
                    (*campos.values(), id_))


def limpiar_muertas(con):
    marcas = ",".join("?" * len(VIVAS))
    for f in con.execute("SELECT * FROM tareas WHERE estado IN (%s)" % marcas, VIVAS).fetchall():
        if not _vivo(f):
            con.execute("UPDATE tareas SET estado='error', termino=?, nota=? WHERE id=?",
                        (time.time(), "se cortó el enjambre que la manejaba", f["id"]))
    for f in con.execute("SELECT * FROM copias").fetchall():
        if inicio_de(f["dueno"]) != f["dueno_inicio"]:
            con.execute("DELETE FROM copias WHERE pc=? AND clave=? AND n=?", (f["pc"], f["clave"], f["n"]))


def pedido(f):
    """La fila como la quiere reparto.py."""
    o = json.loads(f["opciones"]) if isinstance(f["opciones"], str) else f["opciones"]
    return {"uid": f["uid"], "grupo": f["grupo"], "cpus": f["cpus"], "memoria": f["memoria"],
            "gpu": bool(f["gpu"]), "gpu_memoria": o.get("gpu_memoria", 0), "en": o.get("en"),
            "excluir": o.get("excluir", []), "una_por_pc": o.get("una_por_pc"),
            "creada": f["creada"], "usada": f["usada"]}


def en_espera(con):
    return [pedido(f) for f in con.execute(
        "SELECT * FROM tareas WHERE estado='espera' ORDER BY prioridad DESC, id")]


def reservas(con, medidas):
    """Por PC: las tareas de esta cola más las que mandaron otras PCs."""
    salida, propias = {}, set()
    marcas = ",".join("?" * len(ACTIVAS))
    for f in con.execute("SELECT * FROM tareas WHERE estado IN (%s)" % marcas, ACTIVAS):
        # Lo que usaba cuando se midió lo disponible: con un dato más nuevo, se contaría como libre lo que ya tomó.
        usada = [a.get("usada", 0) for a in medidas.get(f["pc"], {}).get("activos", [])
                 if a["uid"] in (uid_alla(f), uid_alla(f, True))]
        salida.setdefault(f["pc"], []).append({**pedido(f), "usada": sum(usada)})
        propias.add(f["uid"])
    # La medida puede ser de hace unos segundos: las propias que ya terminaron bien no cuentan.
    terminadas = {f["uid"] for f in con.execute(
        "SELECT uid FROM tareas WHERE estado IN ('lista', 'fallo') AND termino > ?", (time.time() - 60,))}
    for nombre, m in medidas.items():
        for a in m.get("activos", []):
            if a["uid"].split("-")[0] not in propias | terminadas:
                salida.setdefault(nombre, []).append(
                    {"uid": a["uid"], "cpus": a["cpus"], "memoria": a["memoria"], "gpu": a["gpu"],
                     "usada": a.get("usada", 0)})
    return salida


def uid_alla(t, preparar=False):
    """El de cada intento es distinto: uno nuevo nunca se engancha con lo que dejó el anterior."""
    return "%s-%d%s" % (t["uid"], t["intentos"], "p" if preparar else "")


def hubo_cortes(segundos):
    """¿Pudo quedar algo corriendo solo en otra PC? Pasado ese tiempo se corta por su cuenta."""
    with abrir() as con:
        return bool(con.execute(
            "SELECT 1 FROM tareas WHERE (termino > ? AND estado IN ('cancelada', 'error')) "
            "OR (intentos > 1 AND (termino IS NULL OR termino > ?))", (time.time() - segundos,) * 2).fetchone())


def huerfanas(pc, medida):
    """Tareas de esta cola que siguen corriendo en esa PC sin que nadie las espere, porque
    se cancelaron o se dieron por perdidas durante un corte."""
    salida = []
    with abrir() as con:
        for a in (medida or {}).get("activos", []):
            f = con.execute("SELECT * FROM tareas WHERE uid=?", (a["uid"].split("-")[0],)).fetchone()
            if f and not (f["estado"] in ACTIVAS and f["pc"] == pc and a["uid"] in (uid_alla(f), uid_alla(f, True))):
                salida.append(a["uid"])
    return salida


def tomar_copia(pc, clave, de):
    """Número de copia libre del proyecto en esa PC: dos tareas nunca comparten carpeta."""
    dueno, inicio = yo()
    with abrir(True) as con:
        limpiar_muertas(con)
        usadas = {f["n"] for f in con.execute("SELECT n FROM copias WHERE pc=? AND clave=?", (pc, clave))}
        n = next(i for i in range(len(usadas) + 1) if i not in usadas)
        con.execute("INSERT INTO copias VALUES (?,?,?,?,?,?)", (pc, clave, n, de, dueno, inicio))
        return n


def soltar_copia(pc, clave, n):
    with abrir(True) as con:
        con.execute("DELETE FROM copias WHERE pc=? AND clave=? AND n=? AND dueno=?", (pc, clave, n, os.getpid()))


def lista(limite=30, vivas=False):
    with abrir(True) as con:
        limpiar_muertas(con)
        if vivas:
            q = "SELECT * FROM tareas WHERE estado IN (%s) ORDER BY id" % ",".join("?" * len(VIVAS))
            return [dict(f) for f in con.execute(q, VIVAS)]
        filas = con.execute("SELECT * FROM tareas ORDER BY id DESC LIMIT ?", (limite,)).fetchall()
        return [dict(f) for f in reversed(filas)]


def registro(id_):
    d = config.DIR_DATOS / "registros"
    d.mkdir(parents=True, exist_ok=True)
    return d / ("%d.log" % id_)
