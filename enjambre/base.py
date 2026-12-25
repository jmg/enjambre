"""La cola: un SQLite en la PC desde la que se manda el trabajo. Sin servicio de fondo:
cada tarea la maneja su propio proceso, y si ese proceso muere la cola se da cuenta."""
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager, nullcontext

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
# Cada uno lleva la cola a la versión siguiente: la que ya existe se actualiza sola.
PASOS = (ESQUEMA, """
ALTER TABLE tareas ADD COLUMN visto REAL DEFAULT 0;
ALTER TABLE medidas ADD COLUMN midiendo INTEGER DEFAULT 0;
""")
PIDIENDO = 30       # s: la que hace más que no pide lugar no frena a las de atrás
_quietas = {}


def _conectar(ruta):
    con = sqlite3.connect(ruta, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA synchronous=NORMAL")    # con WAL no se rompe nada, y no espera al disco en cada cambio
    if _version(con) < len(PASOS):
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("BEGIN IMMEDIATE")
        for paso in PASOS[_version(con):]:      # otra vez: la pudo actualizar otro proceso recién
            for orden in paso.split(";"):
                con.execute(orden)
        con.execute("PRAGMA user_version=%d" % len(PASOS))
        con.execute("COMMIT")
    return con


def _version(con):
    return con.execute("PRAGMA user_version").fetchone()[0]


@contextmanager
def abrir(escribir=False):
    config.DIR_DATOS.mkdir(parents=True, exist_ok=True)
    os.chmod(config.DIR_DATOS, 0o700)       # los comandos y registros son privados
    ruta = config.DIR_DATOS / "cola.db"
    con = _conectar(ruta)
    if ruta not in _quietas:        # al cerrarse la última, SQLite vuelca todo al disco: que quede una
        _quietas[ruta] = _conectar(ruta)
    try:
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
          prioridad=0, opciones=None, con_dueno=True, con=None):
    uid = uuid.uuid4().hex[:16]
    dueno, inicio = yo() if con_dueno else (None, None)
    with nullcontext(con) if con else abrir(True) as con:
        cur = con.execute(
            "INSERT INTO tareas (uid,grupo,etiqueta,comando,raiz,subcarpeta,cpus,memoria,gpu,prioridad,"
            "creada,dueno,dueno_inicio,visto,opciones) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, grupo or uid, etiqueta, comando, str(proy.raiz), proy.subcarpeta, cpus, memoria,
             int(gpu), prioridad, time.time(), dueno, inicio, 0 if con_dueno else time.time(),
             json.dumps(opciones or {})))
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
    """No hace falta abrir(True): solo escribe si encuentra alguna."""
    vivas, ahora = "estado IN ('%s')" % "','".join(VIVAS), time.time()
    # Por dueño y no por tarea: un trabajo en miles de partes tiene uno solo.
    for d in con.execute("SELECT dueno, dueno_inicio, min(creada) AS creada FROM tareas WHERE %s "
                         "GROUP BY dueno, dueno_inicio" % vivas).fetchall():
        if not _vivo(d):
            con.execute("UPDATE tareas SET estado='error', termino=?, nota=? WHERE %s AND dueno IS ? "
                        "AND dueno_inicio IS ? AND (dueno NOTNULL OR creada < ?)" % vivas,
                        (ahora, "se cortó el enjambre que la manejaba", d["dueno"], d["dueno_inicio"], ahora - 30))
    for f in con.execute("SELECT * FROM copias").fetchall():
        if inicio_de(f["dueno"]) != f["dueno_inicio"]:
            con.execute("DELETE FROM copias WHERE pc=? AND clave=? AND n=? AND dueno=? AND dueno_inicio=?",
                        (f["pc"], f["clave"], f["n"], f["dueno"], f["dueno_inicio"]))


def pedido(f):
    """La fila como la quiere reparto.py."""
    o = json.loads(f["opciones"]) if isinstance(f["opciones"], str) else f["opciones"]
    return {"uid": f["uid"], "grupo": f["grupo"], "cpus": f["cpus"], "memoria": f["memoria"],
            "gpu": bool(f["gpu"]), "gpu_memoria": o.get("gpu_memoria", 0), "en": o.get("en"),
            "excluir": o.get("excluir", []), "una_por_pc": o.get("una_por_pc"), "raiz": f["raiz"],
            "datos": o.get("datos"), "sin_fin": o.get("sin_fin"),
            "creada": f["creada"], "usada": f["usada"]}


def en_espera(con, t):
    """La tarea `t` y las que van antes, si están pidiendo lugar: ni una parte a la que todavía
    no le tocó ni una suspendida con Ctrl-Z lo van a tomar, y frenarían a las demás."""
    return [pedido(f) for f in con.execute(
        "SELECT * FROM tareas WHERE estado='espera' AND visto > ? AND (prioridad > ? OR (prioridad = ? AND id <= ?)) "
        "ORDER BY prioridad DESC, id", (time.time() - PIDIENDO, t["prioridad"], t["prioridad"], t["id"]))]


def reservas(con, medidas):
    """Por PC: las tareas de esta cola más las que mandaron otras PCs."""
    salida, propias = {}, {}
    marcas = ",".join("?" * len(ACTIVAS))
    for f in con.execute("SELECT * FROM tareas WHERE estado IN (%s)" % marcas, ACTIVAS):
        # Lo que usaba cuando se midió lo disponible: con un dato más nuevo, se contaría como libre lo que ya tomó.
        usada = [a.get("usada", 0) for a in medidas.get(f["pc"], {}).get("activos", [])
                 if a["uid"] in (uid_alla(f), uid_alla(f, True))]
        salida.setdefault(f["pc"], []).append({**pedido(f), "usada": sum(usada)})
        propias[f["uid"]] = f["pc"]

    def terminada(uid):
        return con.execute("SELECT 1 FROM tareas WHERE uid=? AND estado IN ('lista', 'fallo') AND termino > ?",
                           (uid, time.time() - 60)).fetchone()
    for nombre, m in medidas.items():
        for a in m.get("activos", []):
            uid = a["uid"].split("-")[0]
            # Con otro nombre: a esa PC se lo cambiaron. Y la medida puede ser de hace unos segundos:
            # las propias que ya terminaron bien no cuentan.
            if propias.get(uid) != nombre and not terminada(uid):
                salida.setdefault(nombre, []).append(
                    {"uid": a["uid"], "cpus": a["cpus"], "memoria": a["memoria"], "gpu": a["gpu"],
                     "usada": a.get("usada", 0), "sin_fin": a.get("sin_fin")})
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


def huerfanas(medida):
    """Tareas de esta cola que siguen corriendo en la PC de esa medida sin que nadie las espere, porque
    se cancelaron o se dieron por perdidas durante un corte."""
    salida = []
    with abrir() as con:
        for a in (medida or {}).get("activos", []):
            f = con.execute("SELECT * FROM tareas WHERE uid=?", (a["uid"].split("-")[0],)).fetchone()
            if f and not (f["estado"] in ACTIVAS and a["uid"] in (uid_alla(f), uid_alla(f, True))):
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
    with abrir() as con:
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
