"""Lo que corre en cada PC. Viaja entero por SSH en cada uso: allá no se instala nada.

Tiene que andar solo con la biblioteca estándar y Python 3.8 o más nuevo.

  medir   imprime en JSON la CPU, memoria, GPU y tareas de esta PC.
  correr  lee de stdin una línea JSON con la tarea y después un latido cada
          pocos segundos.
  cortar  lee de stdin una lista JSON de tareas, las corta, espera a que terminen y las borra.

La tarea no depende de la conexión, para aguantar cortes de Wi-Fi: la maneja un
proceso suelto que guarda la salida en ~/.enjambre/tareas/<uid>/salida, y "correr"
solo la va mostrando. Si se corta, se vuelve a entrar y sigue desde el mismo byte.
Si nadie da señales por un rato ("corte"), la tarea se termina sola: así nunca
queda algo corriendo de una PC que se apagó.

Salida de "correr": MAGIA y después tramas de 1 byte de tipo + 4 de largo + datos.
  o = stdout, e = stderr, m = medida (JSON), f = fin (JSON)
Sale con 3 si la tarea ya no está (la PC se reinició).
"""
import errno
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
RESERVA = 262144            # disco apartado para poder avisar que se llenó
TOPE = 8 << 30              # lo más que puede ocupar la salida de una tarea


def reloj():
    """No lo mueven los cambios de hora y sí cuenta la suspensión: una notebook que
    despierta después de un rato corta lo que mientras tanto ya se mandó a otra PC."""
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


def leer(ruta):
    try:
        with open(ruta, errors="replace") as f:     # el nombre de un proceso puede ser cualquier cosa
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


def familia(raiz, conocidos=(), sesion=None):
    """PIDs de la tarea: su sesión, sus descendientes y los que ya le conocíamos."""
    todos = procesos()
    hijos = {}
    for pid, (padre, _, _) in todos.items():
        hijos.setdefault(padre, []).append(pid)
    pila = [raiz] + [p for p, d in todos.items() if d[1] == (sesion or raiz)]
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
    """None si nvidia-smi no llegó a contestar: no es lo mismo que no tener."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.free,utilization.gpu",
             "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4)
    except subprocess.TimeoutExpired:
        return None
    except OSError:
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
    disco, gpus = os.statvfs(os.path.expanduser("~")), placas()
    return {
        "host": os.uname().nodename, "cpus": len(os.sched_getaffinity(0)),
        "uso": round(min(1, max(0, uso)), 3), "carga": os.getloadavg()[0],
        "memoria": mem, "disponible": disponible, "gpus": gpus or [], "placa_muda": gpus is None,
        "disco_libre": disco.f_bavail * disco.f_frsize // 1048576,
        "python": sys.version.split()[0], "activos": activos(),
        "arranque": leer("/proc/sys/kernel/random/boot_id").strip()}


# ---------------------------------------------------------------- correr

class Salida:
    """Tramas a un archivo. Si no hay más lugar, `motivo` lo dice y solo entra el fin."""

    def __init__(self, carpeta):
        self.candado, self.motivo, self.escrito = threading.Lock(), None, 0
        self.reserva = os.path.join(carpeta, "reserva")
        with open(self.reserva, "wb") as f:
            f.write(os.urandom(RESERVA))
        disco = os.statvfs(carpeta)
        self.tope = min(TOPE, disco.f_bavail * disco.f_frsize // 2)
        self.archivo = open(os.path.join(carpeta, "salida"), "ab", buffering=0)

    def trama(self, tipo, datos):
        with self.candado:
            if self.motivo and tipo != b"f":
                return
            resto = memoryview(tipo + struct.pack(">I", len(datos)) + datos)
            self.escrito += len(resto)
            while resto:                    # con poco disco puede escribir solo un pedazo
                try:
                    resto = resto[self.archivo.write(resto):]
                except OSError as e:
                    if e.errno not in (errno.ENOSPC, errno.EDQUOT) or not os.path.exists(self.reserva):
                        raise
                    os.unlink(self.reserva)     # con esto entran esta trama y el fin
                    self.motivo = "se llenó el disco de esa PC"
            if self.escrito > self.tope and not self.motivo:
                self.motivo = ("la salida pasó de %.1f GB y no entra más en el disco: "
                               "guardala en un archivo y usá --traer" % (self.tope / 1e9))

    def json(self, tipo, datos):
        self.trama(tipo, json.dumps(datos).encode())


def escribir(ruta, texto):
    # Con el PID: tras un corte puede haber dos conexiones de la misma tarea a la vez.
    propio = "%s.%d-%d" % (ruta, os.getpid(), threading.get_ident())
    with open(propio, "w") as f:
        f.write(texto)
    os.rename(propio, ruta)


def contacto(carpeta):
    ahora = reloj()             # en la fecha del archivo: anda también con el disco lleno
    os.utime(os.path.join(carpeta, "contacto"), (ahora, ahora))


def viva(carpeta):
    """¿Sigue el proceso que maneja esa tarea? None si todavía no se anotó."""
    datos = leer(os.path.join(carpeta, "quien")).split()
    return inicio_de(int(datos[0])) == datos[1] if len(datos) == 2 else None


def rematar(carpeta):
    """Murió el que la manejaba: que no quede corriendo suelta."""
    datos = leer(os.path.join(carpeta, "hijo")).split()
    if len(datos) == 2:
        for pid in familia(-1, {(int(datos[0]), datos[1])}, int(datos[0])):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def correr():
    """La parte conectada: lanza la tarea si es nueva y muestra lo que va dejando."""
    entrada, tubo = sys.stdin.buffer, sys.stdout.buffer
    tarea = json.loads(entrada.readline())
    carpeta = os.path.join(TAREAS, tarea["uid"])
    os.makedirs(TAREAS, exist_ok=True)
    os.chmod(BASE, 0o700)           # hay copias de proyectos y salidas de comandos
    if tarea.get("nueva"):
        barrer()
        try:
            os.mkdir(carpeta, 0o700)
        except FileExistsError:
            pass                    # se cortó justo después de lanzarla: ya está
        else:
            for nombre in ("contacto", "salida"):
                open(os.path.join(carpeta, nombre), "ab").close()
            contacto(carpeta)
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
            vivo = viva(carpeta)
            if vivo is None:
                vivo = time.monotonic() < limite        # todavía está arrancando
            if not vivo and not os.path.exists(os.path.join(carpeta, "fin")):
                if archivo.read(1) == b"":
                    rematar(carpeta)
                    shutil.rmtree(carpeta, ignore_errors=True)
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
            if time.time() - os.path.getmtime(ruta) > 86400 and not viva(ruta):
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
        manejar(tarea, carpeta)
        open(os.path.join(carpeta, "fin"), "w").close()     # solo si llegó a escribir su final
    except BaseException:
        rematar(carpeta)
    finally:
        os._exit(0)


def cortar(uids):
    """Corta tareas y espera a que terminen. Imprime cuántas siguen."""
    carpetas = [os.path.join(TAREAS, os.path.basename(u)) for u in uids]
    for c in carpetas:
        if viva(c):
            open(os.path.join(c, "cortar"), "w").close()
    fin = time.monotonic() + 9
    while time.monotonic() < fin and any(viva(c) for c in carpetas):
        time.sleep(0.1)
    siguen = [c for c in carpetas if viva(c)]
    for c in set(carpetas) - set(siguen):
        shutil.rmtree(c, ignore_errors=True)
    print(len(siguen))


def manejar(tarea, donde):
    salida = Salida(donde)
    estado = {"motivo": None}

    def sin_contacto():
        try:
            return reloj() - os.stat(os.path.join(donde, "contacto")).st_mtime
        except OSError:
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
    if tarea.get("login"):
        # nvm se carga al final de .bashrc, y ahí no se llega sin una terminal.
        comando = ('command -v node >/dev/null 2>&1 || { n="${NVM_DIR:-$HOME/.nvm}/nvm.sh"; [ ! -s "$n" ] || . "$n"; }'
                   ' >/dev/null 2>&1; unset n\n' + comando)
    bash = ["-l"] if tarea.get("login") else []
    # Va en un archivo privado: con ps lo vería cualquiera, y un comando largo no entra como argumento.
    entorno["ENJAMBRE_ORDEN"] = os.path.join(donde, "orden")
    with open(entorno["ENJAMBRE_ORDEN"], "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(comando)
    bash += ["-c", 'eval "$(<"$ENJAMBRE_ORDEN")"']
    # nice: el escritorio de quien usa la PC va primero. oom_score_adj: si falta
    # memoria, el kernel mata esta tarea y no el escritorio.
    arranque = 'echo 500 > /proc/self/oom_score_adj 2>/dev/null; n=$1; shift; exec nice -n "$n" bash "$@"'
    inicio = time.monotonic()
    try:
        p = subprocess.Popen(
            ["bash", "-c", arranque, "enjambre", str(tarea.get("nice", 10)), *bash],
            cwd=carpeta, env=entorno, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        salida.json(b"f", {"codigo": 127, "motivo": "no arrancó: %s" % e, "pico": 0, "segundos": 0})
        return
    escribir(os.path.join(donde, "hijo"), "%d %s" % (p.pid, inicio_de(p.pid)))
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
            elif salida.motivo:
                estado["motivo"] = salida.motivo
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
        estado["motivo"] = estado["motivo"] or salida.motivo
        codigo = p.wait()
        if salida.motivo:
            codigo = codigo or 1        # salió bien, pero su salida está incompleta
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
    elif sys.argv[-1] == "cortar":
        cortar(json.loads(sys.stdin.buffer.readline()))
