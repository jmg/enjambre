"""Lo que corre en cada PC. Viaja entero por SSH en cada uso: allá no se instala nada.

Tiene que andar solo con la biblioteca estándar y Python 3.8 o más nuevo.

  medir   imprime en JSON la CPU, memoria, GPU y tareas de esta PC.
  correr  lee de stdin una línea JSON con la tarea y después un latido cada
          pocos segundos: "bytes hora vista", hasta dónde le llegó esto, cuándo, y
          la última vez que supo de esta PC. O "cortar", o "listo" cuando tiene el fin.
  cortar  lee de stdin una lista JSON de tareas, las corta, espera a que terminen y las borra.

La tarea no depende de la conexión, para aguantar cortes de Wi-Fi: la maneja un
proceso suelto que guarda la salida en ~/.enjambre/tareas/<uid>/salida, y "correr"
solo la va mostrando. Si se corta, se vuelve a entrar y sigue desde el mismo byte.
Si nadie da señales por un rato ("corte"), la tarea se termina sola: así nunca
queda algo corriendo de una PC que se apagó.

Ese rato se cuenta como lo cuenta quien la mandó, que pasada la tolerancia la da por
perdida y la corre en otra PC. Por eso no alcanza con que llegue un latido: puede venir
atrasado, o haber llegado sin que del otro lado reciban nada. Vale la "vista" que trae,
y por la misma razón no arranca nada hasta que confirman que recibieron MAGIA.

Salida de "correr": MAGIA y después tramas de 1 byte de tipo + 4 de largo + datos.
  o = stdout, e = stderr, m = medida (JSON), f = fin (JSON)
Sale con 3 si la tarea ya no está (la PC se reinició) y con 4 si no arrancó por falta de disco.
"""
import collections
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
PAGINA = os.sysconf("SC_PAGE_SIZE")
LLENO = (errno.ENOSPC, errno.EDQUOT)


def reloj(local=False):
    """No lo mueven los cambios de hora y sí cuenta la suspensión: una notebook que
    despierta después de un rato corta lo que mientras tanto ya se mandó a otra PC.
    En la PC propia no la cuenta: también se durmió el que manda."""
    if local:
        return time.monotonic()
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


def leer(ruta):
    try:
        with open(ruta, errors="replace") as f:     # el nombre de un proceso puede ser cualquier cosa
            return f.read()
    except OSError:
        return ""


def inicio_de(pid):
    """Momento en que arrancó el proceso: distingue un PID reusado. Vacío si ya terminó."""
    datos = leer("/proc/%d/stat" % pid).rsplit(")", 1)[-1].split()
    return datos[19] if datos and datos[0] != "Z" else ""


def procesos():
    """{pid: (padre, sesion, rss en páginas)} de todo lo que corre."""
    todos = {}
    for nombre in os.listdir("/proc"):
        if nombre.isdigit():
            datos = leer("/proc/%s/stat" % nombre)
            if ")" in datos:
                c = datos.rsplit(")", 1)[1].split()
                if c[0] != "Z":
                    todos[int(nombre)] = (int(c[1]), int(c[3]), int(c[21]))
    return todos


def familia(carpeta, maneja=None, todos=None):
    """{pid: rss} de los procesos de una tarea: lo que desciende del que la maneja, que adopta a los
    que se sueltan. Si él murió, los que heredaron su variable, con sus sesiones y descendientes."""
    todos, hijos = todos or procesos(), {}
    for pid, (padre, _, _) in todos.items():
        hijos.setdefault(padre, []).append(pid)
    if maneja:
        pila = list(hijos.get(maneja, []))
    else:
        marca = "/%s/orden\0" % os.path.basename(carpeta)       # ENJAMBRE_ORDEN
        sesiones = {d[1] for p, d in todos.items() if marca in leer("/proc/%d/environ" % p)}
        pila = [p for p, d in todos.items() if d[1] in sesiones]
    vistos = set()
    while pila:
        pid = pila.pop()
        if pid not in vistos:
            vistos.add(pid)
            pila += hijos.get(pid, [])
    return {p: todos[p][2] for p in vistos}


def adoptar():
    """Lo que la tarea deje suelto (setsid, un servidor que se va al fondo) pasa a ser hijo de este
    proceso y no del sistema: así se lo encuentra. Devuelve su PID, o None si acá no se puede."""
    try:
        import ctypes
        prctl = ctypes.CDLL(None).prctl
        prctl(15, b"enjambre", 0, 0, 0)     # PR_SET_NAME: que un «pkill python3» de la tarea no lo mate
        return None if prctl(36, 1, 0, 0, 0) else os.getpid()       # PR_SET_CHILD_SUBREAPER
    except Exception:
        return None


def senal(pids, cual):
    for pid in pids:
        try:
            os.kill(pid, cual)
        except OSError:
            pass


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
    vivos, todos = [], None
    try:
        nombres = os.listdir(ACTIVOS)
    except OSError:
        return vivos
    for nombre in nombres:
        ruta = os.path.join(ACTIVOS, nombre)
        try:
            with open(ruta) as f:
                d = json.load(f)
            carpeta = os.path.join(TAREAS, os.path.basename(d["uid"]))
            if inicio_de(d["pid"]) == d["inicio"]:
                todos = todos or procesos()
                d["usada"] = sum(familia(carpeta, d["pid"], todos).values()) * PAGINA // 1048576
                vivos.append(d)
            else:
                rematar(carpeta)
                os.unlink(ruta)
        except (OSError, ValueError, KeyError):
            pass
    return vivos


def medir():
    total, quieto = tiempos_cpu()
    time.sleep(0.3)
    total2, quieto2 = tiempos_cpu()
    uso = 1 - (quieto2 - quieto) / float(max(1, total2 - total))
    vivos = activos()
    mem, disponible = memoria()     # justo después de lo que usa cada tarea: las dos cosas se restan
    disco, gpus = os.statvfs(os.path.expanduser("~")), placas()
    return {
        "host": os.uname().nodename, "cpus": len(os.sched_getaffinity(0)),
        "uso": round(min(1, max(0, uso)), 3), "carga": os.getloadavg()[0],
        "memoria": mem, "disponible": disponible, "gpus": gpus or [], "placa_muda": gpus is None,
        "disco_libre": disco.f_bavail * disco.f_frsize // 1048576,
        "python": sys.version.split()[0], "activos": vivos,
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
            largo = len(resto)
            self.escrito += largo
            while resto:                    # con poco disco puede escribir solo un pedazo
                try:
                    resto = resto[self.archivo.write(resto):]
                except OSError as e:
                    if e.errno not in LLENO:
                        raise
                    if not os.path.exists(self.reserva):    # otro se quedó con ese lugar
                        self.archivo.truncate(self.escrito - largo)     # con un pedazo no se entendería lo que sigue
                        self.escrito -= largo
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


def contacto(carpeta, visto):
    """Cuándo supo de esta PC por última vez el que manda. Va en la fecha del archivo: anda también con
    el disco lleno. Nunca retrocede: puede haber otra conexión con noticias más nuevas."""
    ruta = os.path.join(carpeta, "contacto")
    if visto > os.stat(ruta).st_mtime:
        os.utime(ruta, (visto, visto))


def viva(carpeta):
    """¿Sigue el proceso que maneja esa tarea? None si todavía no se anotó."""
    datos = leer(os.path.join(carpeta, "quien")).split()
    return inicio_de(int(datos[0])) == datos[1] if len(datos) == 2 else None


def rematar(carpeta):
    """Murió el que la manejaba, o borraron su carpeta: que no quede nada corriendo suelto."""
    fin = time.monotonic() + 3
    while time.monotonic() < fin:
        quedan = familia(carpeta)
        if not quedan:
            return
        senal(quedan, signal.SIGKILL)
        time.sleep(0.05)


def marca_fin(carpeta, largo):
    """Lleva el largo de la salida: tras un corte de luz puede quedar la marca y no el final de la salida."""
    return os.path.join(carpeta, "fin-%d" % largo)


def correr():
    """La parte conectada: lanza la tarea si es nueva y muestra lo que va dejando."""
    entrada, tubo = sys.stdin.buffer, sys.stdout.buffer
    tarea = json.loads(entrada.readline())
    carpeta, local = os.path.join(TAREAS, tarea["uid"]), tarea.get("local")
    ruta = os.path.join(carpeta, "salida")
    os.makedirs(TAREAS, exist_ok=True)
    os.chmod(BASE, 0o700)           # hay copias de proyectos y salidas de comandos
    if tarea.get("nueva"):
        barrer()
        os.makedirs(carpeta, 0o700, exist_ok=True)
    estado = {"termina": False, "visto": None}
    enviado, total = collections.deque(), [0]       # (desde qué byte, cuándo se mandó)

    def mandar(datos):
        enviado.append((total[0], reloj(local)))
        total[0] += len(datos)
        tubo.write(datos)
        tubo.flush()

    def pedidos():
        desfase = float("-inf")         # entre su reloj y este, de menos: es lo que hace falta
        while not estado["termina"]:
            linea = entrada.readline().split()
            try:
                if len(linea) == 3:
                    n, cuando, vista = int(linea[0]), float(linea[1]), float(linea[2])
                    while len(enviado) > 1 and enviado[1][0] < n:
                        enviado.popleft()
                    if enviado[0][0] < n:       # lo recibió después de que salió; si no, es un latido que se cruzó
                        # Baja de a poco porque los relojes no andan parejos.
                        desfase = max(desfase - 0.0005, enviado[0][1] - cuando)
                        estado["visto"] = vista + desfase
                        contacto(carpeta, estado["visto"])
                elif linea == [b"cortar"] or not linea and local:   # sin red en el medio, el final es que se fue
                    open(os.path.join(carpeta, "cortar"), "w").close()
            except OSError:
                pass
            if not linea or linea == [b"listo"]:
                estado["termina"] = linea or True

    if tarea.get("nueva") or os.path.exists(ruta):
        mandar(MAGIA)
        threading.Thread(target=pedidos, daemon=True).start()
    if tarea.get("nueva"):
        limite = time.monotonic() + tarea.get("corte", 75)
        while estado["visto"] is None and not estado["termina"] and time.monotonic() < limite:
            time.sleep(0.01)
        if estado["visto"] is None or estado["termina"]:
            return 0
        try:
            open(ruta, "xb").close()    # una sola conexión la lanza, y ninguna si ya terminó y se borró
        except FileExistsError:
            pass
        else:
            open(os.path.join(carpeta, "contacto"), "w").close()
            os.utime(os.path.join(carpeta, "contacto"), (estado["visto"],) * 2)
            soltar(tarea, carpeta)
    limite = time.monotonic() + 10
    try:
        archivo = open(ruta, "rb")
    except OSError:
        rematar(carpeta)
        return 3
    archivo.seek(tarea.get("desde", 0))
    lleno = os.path.join(carpeta, "lleno")
    try:
        while not estado["termina"]:
            datos = archivo.read(65536)
            if datos:
                mandar(datos)
                continue
            vivo = anotada = viva(carpeta)
            if vivo is None:
                vivo = time.monotonic() < limite and not os.path.exists(lleno)      # todavía está arrancando
            if not vivo and not os.path.exists(marca_fin(carpeta, os.fstat(archivo.fileno()).st_size)):
                if archivo.read(1) == b"":
                    rematar(carpeta)
                    codigo = 4 if os.path.exists(lleno) else 3
                    shutil.rmtree(carpeta, ignore_errors=True)
                    return codigo
                archivo.seek(-1, 1)
            elif anotada is not None and os.fstat(archivo.fileno()).st_size < archivo.tell():
                return 0        # ya mandó un pedazo de trama que se sacó: al volver a entrar sigue desde la última entera
            time.sleep(0.05)
    except (OSError, ValueError):
        pass
    if estado["termina"] == [b"listo"]:
        shutil.rmtree(carpeta, ignore_errors=True)
    return 0


def barrer():
    """Restos de tareas terminadas que nadie vino a buscar en un día."""
    for nombre in os.listdir(TAREAS):
        ruta = os.path.join(TAREAS, nombre)
        try:
            if time.time() - os.path.getmtime(ruta) > 86400 and not viva(ruta):
                rematar(ruta)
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
        signal.signal(signal.SIGHUP, signal.SIG_DFL)    # si nace ignorada, la tarea no la puede usar
        escribir(os.path.join(carpeta, "quien"), "%d %s" % (os.getpid(), inicio_de(os.getpid())))
        manejar(tarea, carpeta)
        # Solo si llegó a escribir su final.
        open(marca_fin(carpeta, os.path.getsize(os.path.join(carpeta, "salida"))), "w").close()
    except BaseException as e:
        rematar(carpeta)
        if isinstance(e, OSError) and e.errno in LLENO and not tarea.get("lanzada"):     # si ya corrió, no es «no arrancó»
            open(os.path.join(carpeta, "lleno"), "w").close()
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
        rematar(c)
        shutil.rmtree(c, ignore_errors=True)
    print(len(siguen))


def manejar(tarea, donde):
    salida, inicio = Salida(donde), time.monotonic()
    limite, maximo, yo = tarea.get("limite") or 0, tarea.get("corte", 75), adoptar()

    def sin_contacto():
        try:
            return reloj(tarea.get("local")) - os.stat(os.path.join(donde, "contacto")).st_mtime
        except OSError:
            return float("inf")         # borraron su carpeta: ya nadie la puede ver ni cortar

    def por_que_parar():
        if os.path.exists(os.path.join(donde, "cortar")):
            return "cancelada"
        if limite and time.monotonic() - inicio > limite:
            return "tiempo"
        return salida.motivo or ("sin contacto" if sin_contacto() > maximo else None)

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
    # Antes de lanzarla, así no queda corriendo si no hay lugar ni para esto.
    os.makedirs(ACTIVOS, exist_ok=True)
    ficha = os.path.join(ACTIVOS, "%s.json" % tarea["uid"])
    escribir(ficha, json.dumps({
        "uid": tarea["uid"], "pid": os.getpid(), "inicio": inicio_de(os.getpid()), "cpus": tarea.get("cpus", 1),
        "memoria": tarea.get("memoria", 0), "gpu": bool(tarea.get("gpu")), "desde": time.time(),
        "quien": tarea.get("quien", ""), "nombre": tarea.get("nombre", ""), "sin_fin": bool(tarea.get("sin_fin"))}))

    def terminar(codigo, motivo, pico=0):
        salida.json(b"f", {"codigo": codigo, "motivo": motivo, "pico": pico,
                           "segundos": round(time.monotonic() - inicio, 2)})

    def pasar(tubo, tipo):
        while True:
            datos = tubo.read1(65536)
            if not datos:
                return
            salida.trama(tipo, datos)

    def juntar():
        """Los adoptados que ya terminaron. El código de `p` lo pide p.poll()."""
        try:
            while True:
                r = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if not r or r.si_pid == p.pid:
                    return
                os.waitpid(r.si_pid, 0)
        except ChildProcessError:
            pass

    def matar(ya):
        for cual, espera in ((signal.SIGTERM, 5), (signal.SIGKILL, 2))[ya:]:
            fin, avisados = time.monotonic() + espera, False
            while time.monotonic() < fin:
                p.poll()
                quedan = familia(donde, yo)
                if not quedan:
                    return
                if not avisados or cual == signal.SIGKILL:
                    senal(quedan, cual)
                    avisados = True
                time.sleep(0.1)

    try:
        motivo, pico, proxima = por_que_parar(), 0, 0
        if motivo:                      # la cancelaron antes de que arrancara
            terminar(130, motivo)
            return
        try:
            p = subprocess.Popen(
                ["bash", "-c", arranque, "enjambre", str(tarea.get("nice", 10)), *bash],
                cwd=carpeta, env=entorno, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            terminar(127, "no arrancó: %s" % e)
            return
        tarea["lanzada"] = True
        lectores = [threading.Thread(target=pasar, args=a, daemon=True)
                    for a in ((p.stdout, b"o"), (p.stderr, b"e"))]
        for hilo in lectores:
            hilo.start()
        while p.poll() is None:
            motivo = por_que_parar()
            if motivo:
                break
            if time.monotonic() >= proxima:
                proxima = time.monotonic() + 2
                juntar()
                usada = sum(familia(donde, yo).values()) * PAGINA // 1048576
                pico = max(pico, usada)
                salida.json(b"m", {"usada": usada, "pico": pico})
            time.sleep(0.05)
        for hilo in lectores:           # lo último que haya escrito
            hilo.join(1 if not motivo else 0)
        # También lo que dejó corriendo de fondo. Sin miramientos si despertó tarde: ya corre en otra.
        matar(sin_contacto() > maximo + 5)
        for hilo in lectores:
            hilo.join(2)
        motivo, codigo = motivo or salida.motivo, p.wait()
        if salida.motivo:
            codigo = codigo or 1        # salió bien, pero su salida está incompleta
        terminar(128 - codigo if codigo < 0 else codigo, motivo, pico)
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
