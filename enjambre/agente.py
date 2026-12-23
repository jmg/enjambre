"""Lo que corre en cada PC. Viaja entero por SSH en cada uso: allá no se instala nada.

Tiene que andar solo con la biblioteca estándar y Python 3.8 o más nuevo.

  medir   imprime en JSON la CPU, memoria, GPU y tareas de esta PC.
  correr  lee de stdin una línea JSON con la tarea y después un latido cada
          pocos segundos. Si los latidos paran, corta la tarea: así nunca queda
          algo corriendo de una PC que se apagó o perdió la red.

Salida de "correr": MAGIA y después tramas de 1 byte de tipo + 4 de largo + datos.
  o = stdout, e = stderr, m = medida (JSON), f = fin (JSON)
"""
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time

MAGIA = b"\x00ENJAMBRE1\x00"
BASE = os.path.expanduser("~/.enjambre")
ACTIVOS = os.path.join(BASE, "activos")


def leer(ruta):
    try:
        with open(ruta) as f:
            return f.read()
    except OSError:
        return ""


def inicio_de(pid):
    """Momento en que arrancó el proceso: distingue un PID reusado."""
    datos = leer("/proc/%d/stat" % pid)
    return datos.rsplit(")", 1)[1].split()[19] if ")" in datos else ""


def procesos():
    """{pid: (padre, sesion, rss en páginas)} de todo lo que corre."""
    todos = {}
    for nombre in os.listdir("/proc"):
        if nombre.isdigit():
            datos = leer("/proc/%s/stat" % nombre)
            if ")" in datos:
                c = datos.rsplit(")", 1)[1].split()
                todos[int(nombre)] = (int(c[1]), int(c[3]), int(c[21]))
    return todos


def familia(raiz, conocidos=()):
    """PIDs de la tarea: su sesión, sus descendientes y los que ya le conocíamos."""
    todos = procesos()
    hijos = {}
    for pid, (padre, _, _) in todos.items():
        hijos.setdefault(padre, []).append(pid)
    pila = [raiz] + [p for p, d in todos.items() if d[1] == raiz]
    pila += [p for p, inicio in conocidos if p in todos and inicio_de(p) == inicio]
    vistos = set()
    while pila:
        pid = pila.pop()
        if pid not in vistos:
            vistos.add(pid)
            pila += hijos.get(pid, [])
    return {p: todos[p][2] for p in vistos if p in todos}


# ---------------------------------------------------------------- medir

def tiempos_cpu():
    c = [int(x) for x in leer("/proc/stat").split("\n", 1)[0].split()[1:9]]
    return sum(c), c[3] + c[4]


def memoria():
    d = {}
    for linea in leer("/proc/meminfo").splitlines():
        clave, valor = linea.split(":")
        d[clave] = int(valor.split()[0]) // 1024
    return d.get("MemTotal", 0), d.get("MemAvailable", 0)


def placas():
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.free,utilization.gpu",
             "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4)
    except (OSError, subprocess.TimeoutExpired):
        return []
    salida = []
    if r.returncode == 0:
        for linea in r.stdout.decode("utf-8", "replace").splitlines():
            c = [x.strip() for x in linea.split(",")]
            if len(c) == 4:
                n = [int(x) if x.isdigit() else 0 for x in c[1:]]
                salida.append({"nombre": c[0], "memoria": n[0], "libre": n[1], "uso": n[2]})
    return salida


def activos():
    vivos = []
    try:
        nombres = os.listdir(ACTIVOS)
    except OSError:
        return vivos
    for nombre in nombres:
        ruta = os.path.join(ACTIVOS, nombre)
        try:
            with open(ruta) as f:
                d = json.load(f)
            if inicio_de(d["pid"]) == d["inicio"]:
                vivos.append(d)
            else:
                os.unlink(ruta)
        except (OSError, ValueError, KeyError):
            pass
    return vivos


def medir():
    total, quieto = tiempos_cpu()
    time.sleep(0.3)
    total2, quieto2 = tiempos_cpu()
    uso = 1 - (quieto2 - quieto) / float(max(1, total2 - total))
    mem, disponible = memoria()
    disco = os.statvfs(os.path.expanduser("~"))
    return {
        "host": os.uname().nodename, "cpus": len(os.sched_getaffinity(0)),
        "uso": round(min(1, max(0, uso)), 3), "carga": os.getloadavg()[0],
        "memoria": mem, "disponible": disponible, "gpus": placas(),
        "disco_libre": disco.f_bavail * disco.f_frsize // 1048576,
        "python": sys.version.split()[0], "activos": activos()}


# ---------------------------------------------------------------- correr

class Salida:
    def __init__(self):
        self.candado = threading.Lock()
        self.rota = False

    def trama(self, tipo, datos):
        with self.candado:
            if self.rota:
                return
            try:
                sys.stdout.buffer.write(tipo + struct.pack(">I", len(datos)) + datos)
                sys.stdout.buffer.flush()
            except (OSError, ValueError):
                self.rota = True

    def json(self, tipo, datos):
        self.trama(tipo, json.dumps(datos).encode())


def correr():
    entrada = sys.stdin.buffer
    tarea = json.loads(entrada.readline())
    sys.stdout.buffer.write(MAGIA)
    sys.stdout.buffer.flush()
    salida = Salida()
    estado = {"latido": time.monotonic(), "motivo": None}

    def latidos():
        while True:
            linea = entrada.readline()
            if not linea:
                estado["motivo"] = estado["motivo"] or "desconectado"
                return
            if linea.strip() == b"cortar":
                estado["motivo"] = estado["motivo"] or "cancelada"
            estado["latido"] = time.monotonic()

    carpeta = os.path.join(os.path.expanduser("~"), tarea["dir"])
    entorno = dict(os.environ)
    entorno.update(tarea.get("env") or {})
    extra = [os.path.join(os.path.expanduser("~"), p) for p in tarea.get("path") or []]
    comando = tarea["cmd"]
    if extra:
        entorno["ENJAMBRE_PATH"] = ":".join(extra)
        comando = 'PATH="$ENJAMBRE_PATH:$PATH"\n' + comando
    if tarea.get("antes"):
        comando = tarea["antes"] + "\n" + comando
    # nice: el escritorio de quien usa la PC va primero. oom_score_adj: si falta
    # memoria, el kernel mata esta tarea y no el escritorio.
    arranque = 'echo 500 > /proc/self/oom_score_adj 2>/dev/null; exec nice -n "$1" bash "$2" "$3"'
    inicio = time.monotonic()
    try:
        p = subprocess.Popen(
            ["bash", "-c", arranque, "enjambre", str(tarea.get("nice", 10)),
             "-lc" if tarea.get("login") else "-c", comando],
            cwd=carpeta, env=entorno, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        salida.json(b"f", {"codigo": 127, "motivo": "no arrancó: %s" % e, "pico": 0, "segundos": 0})
        return
    os.makedirs(ACTIVOS, exist_ok=True)
    ficha = os.path.join(ACTIVOS, "%s.json" % tarea["uid"])
    with open(ficha + ".tmp", "w") as f:
        json.dump({"uid": tarea["uid"], "pid": os.getpid(), "inicio": inicio_de(os.getpid()),
                   "cpus": tarea.get("cpus", 1), "memoria": tarea.get("memoria", 0),
                   "gpu": bool(tarea.get("gpu")), "desde": time.time(),
                   "quien": tarea.get("quien", ""), "nombre": tarea.get("nombre", "")}, f)
    os.rename(ficha + ".tmp", ficha)

    def pasar(tubo, tipo):
        while True:
            datos = tubo.read1(65536)
            if not datos:
                return
            salida.trama(tipo, datos)

    lectores = [threading.Thread(target=pasar, args=a, daemon=True)
                for a in ((p.stdout, b"o"), (p.stderr, b"e"))]
    for hilo in lectores + [threading.Thread(target=latidos, daemon=True)]:
        hilo.start()

    pagina = os.sysconf("SC_PAGE_SIZE")
    conocidos, pico, proxima = set(), 0, 0

    def matar():
        for senal, espera in ((signal.SIGTERM, 5), (signal.SIGKILL, 2)):
            fin = time.monotonic() + espera
            for pid in familia(p.pid, conocidos):
                try:
                    os.kill(pid, senal)
                except OSError:
                    pass
            while time.monotonic() < fin:
                p.poll()
                if not familia(p.pid, conocidos):
                    return
                time.sleep(0.1)

    limite, maximo = tarea.get("limite") or 0, tarea.get("sin_latido", 45)
    try:
        while p.poll() is None:
            ahora = time.monotonic()
            if ahora - estado["latido"] > maximo:
                estado["motivo"] = estado["motivo"] or "sin latidos"
            if limite and ahora - inicio > limite:
                estado["motivo"] = estado["motivo"] or "tiempo"
            if salida.rota:
                estado["motivo"] = estado["motivo"] or "desconectado"
            if estado["motivo"]:
                break
            if ahora >= proxima:
                proxima = ahora + 2
                grupo = familia(p.pid, conocidos)
                conocidos = {(q, inicio_de(q)) for q in grupo}
                usada = sum(grupo.values()) * pagina // 1048576
                pico = max(pico, usada)
                salida.json(b"m", {"usada": usada, "pico": pico})
            time.sleep(0.05)
        for hilo in lectores:           # lo último que haya escrito
            hilo.join(1 if not estado["motivo"] else 0)
        matar()                         # también lo que dejó corriendo de fondo
        for hilo in lectores:
            hilo.join(2)
        codigo = p.wait()
        if codigo < 0:
            codigo = 128 - codigo
        salida.json(b"f", {"codigo": codigo, "motivo": estado["motivo"], "pico": pico,
                           "segundos": round(time.monotonic() - inicio, 2)})
    finally:
        try:
            os.unlink(ficha)
        except OSError:
            pass


if __name__ in ("__main__", "agente"):
    if sys.argv[-1] == "medir":
        print(json.dumps(medir()))
    elif sys.argv[-1] == "correr":
        for s in (signal.SIGHUP, signal.SIGPIPE):
            signal.signal(s, signal.SIG_IGN)
        correr()
        sys.stdout.flush()
        os._exit(0)
