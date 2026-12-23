"""Lo que corre en cada PC. Viaja entero por SSH en cada uso: allá no se instala nada.

Tiene que andar solo con la biblioteca estándar y Python 3.8 o más nuevo.

  medir   imprime en JSON la CPU, memoria, GPU y tareas de esta PC.
  correr  lee de stdin una línea JSON con la tarea y después un latido cada
          pocos segundos.

La tarea no depende de la conexión, para aguantar cortes de Wi-Fi: la maneja un
proceso suelto que guarda la salida en ~/.enjambre/tareas/<uid>/salida, y "correr"
solo la va mostrando. Si se corta, se vuelve a entrar y sigue desde el mismo byte.
Si nadie da señales por un rato ("corte"), la tarea se termina sola: así nunca
queda algo corriendo de una PC que se apagó.

Salida de "correr": MAGIA y después tramas de 1 byte de tipo + 4 de largo + datos.
  o = stdout, e = stderr, m = medida (JSON), f = fin (JSON)
Sale con 3 si la tarea ya no está (la PC se reinició).
"""
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time

MAGIA = b"\x00ENJAMBRE1\x00"
BASE = os.path.expanduser("~/.enjambre")
ACTIVOS = os.path.join(BASE, "activos")
TAREAS = os.path.join(BASE, "tareas")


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
    """Tramas a un archivo. Una sola escritura por trama."""

    def __init__(self, ruta):
        self.candado = threading.Lock()
        self.archivo = open(ruta, "ab", buffering=0)

    def trama(self, tipo, datos):
        with self.candado:
            self.archivo.write(tipo + struct.pack(">I", len(datos)) + datos)

    def json(self, tipo, datos):
        self.trama(tipo, json.dumps(datos).encode())


def escribir(ruta, texto):
    # Con el PID: tras un corte puede haber dos conexiones de la misma tarea a la vez.
    propio = "%s.%d-%d" % (ruta, os.getpid(), threading.get_ident())
    with open(propio, "w") as f:
        f.write(texto)
    os.rename(propio, ruta)


def contacto(carpeta):
    # Reloj monótono: no lo mueven los cambios de hora ni cuenta la suspensión.
    escribir(os.path.join(carpeta, "contacto"), repr(time.monotonic()))


def correr():
    """La parte conectada: lanza la tarea si es nueva y muestra lo que va dejando."""
    entrada, tubo = sys.stdin.buffer, sys.stdout.buffer
    tarea = json.loads(entrada.readline())
    carpeta = os.path.join(TAREAS, tarea["uid"])
    os.makedirs(TAREAS, mode=0o700, exist_ok=True)
    if tarea.get("nueva"):
        barrer()
        try:
            os.mkdir(carpeta, 0o700)
        except FileExistsError:
            pass                    # se cortó justo después de lanzarla: ya está
        else:
            contacto(carpeta)
            open(os.path.join(carpeta, "salida"), "ab").close()
            soltar(tarea, carpeta)
    estado = {"termina": False}

    def pedidos():
        while True:
            linea = entrada.readline()
            if not linea:
                if tarea.get("local"):      # sin red en el medio, esto es que se fue
                    open(os.path.join(carpeta, "cortar"), "w").close()
                estado["termina"] = True
                return
            try:
                contacto(carpeta)
                if linea.strip() == b"cortar":
                    open(os.path.join(carpeta, "cortar"), "w").close()
            except OSError:
                pass
            if linea.strip() == b"listo":
                shutil.rmtree(carpeta, ignore_errors=True)
                estado["termina"] = True
                return

    try:
        archivo = open(os.path.join(carpeta, "salida"), "rb")
        contacto(carpeta)
    except OSError:
        return 3
    archivo.seek(tarea.get("desde", 0))
    threading.Thread(target=pedidos, daemon=True).start()
    limite = time.monotonic() + 3
    try:
        tubo.write(MAGIA)
        tubo.flush()
        while not estado["termina"]:
            datos = archivo.read(65536)
            if datos:
                tubo.write(datos)
                tubo.flush()
                continue
            try:
                with open(os.path.join(carpeta, "quien")) as f:
                    pid, inicio = f.read().split()
                vivo = inicio_de(int(pid)) == inicio
            except OSError:
                vivo = time.monotonic() < limite        # todavía está arrancando
            if not vivo and not os.path.exists(os.path.join(carpeta, "fin")):
                if archivo.read(1) == b"":
                    return 3
                archivo.seek(-1, 1)
            time.sleep(0.05)
    except (OSError, ValueError):
        pass
    return 0


def barrer():
    """Restos de tareas terminadas que nadie vino a buscar en un día."""
    for nombre in os.listdir(TAREAS):
        ruta = os.path.join(TAREAS, nombre)
        try:
            if time.time() - os.path.getmtime(ruta) > 86400:    # cambia con cada contacto
                shutil.rmtree(ruta, ignore_errors=True)
        except OSError:
            pass


def soltar(tarea, carpeta):
    """Lanza el proceso que maneja la tarea, sin lazos con esta conexión."""
    pid = os.fork()
    if pid:
        os.waitpid(pid, 0)
        return
    try:
        os.setsid()
        if os.fork():
            os._exit(0)
        nada = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(nada, fd)
        escribir(os.path.join(carpeta, "quien"), "%d %s" % (os.getpid(), inicio_de(os.getpid())))
        try:
            manejar(tarea, carpeta)
        finally:
            open(os.path.join(carpeta, "fin"), "w").close()
    finally:
        os._exit(0)


def manejar(tarea, donde):
    salida = Salida(os.path.join(donde, "salida"))
    estado = {"motivo": None}

    def sin_contacto():
        try:
            with open(os.path.join(donde, "contacto")) as f:
                return time.monotonic() - float(f.read())
        except (OSError, ValueError):
            return 0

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
    for hilo in lectores:
        hilo.start()

    pagina = os.sysconf("SC_PAGE_SIZE")
    conocidos, pico, proxima, revisado = set(), 0, 0, 0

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

    limite, maximo = tarea.get("limite") or 0, tarea.get("corte", 75)
    try:
        while p.poll() is None:
            ahora = time.monotonic()
            if os.path.exists(os.path.join(donde, "cortar")):
                estado["motivo"] = "cancelada"
            elif limite and ahora - inicio > limite:
                estado["motivo"] = "tiempo"
            elif ahora - revisado > 1:
                revisado = ahora
                if sin_contacto() > maximo:
                    estado["motivo"] = "sin contacto"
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
        os._exit(correr())
