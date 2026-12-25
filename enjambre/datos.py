"""La carpeta compartida: el disco está en una PC y acá se ve en ~/datos, montada con sshfs.

Este proceso nunca mira adentro de ~/datos. Si la otra PC no contesta, el que lo intenta queda
trabado y a veces no muere ni con kill -9: por eso mira otro proceso, y se lo espera un rato."""
import errno
import fcntl
import json
import os
import random
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager, suppress
from dataclasses import replace

from . import config, red
from .agente import leer
from .config import Error
from .copia import Cortada

ESPERA = 15     # s para mirar la carpeta
MIRAR = """import json,os,sys
ruta,nueva=sys.argv[1:]
f=os.path.join(ruta,".enjambre-datos")
try:
    try:
        with open(f) as x: marca=x.read(99).strip()
    except FileNotFoundError: marca=""
    if nueva and len(marca)!=32:
        with open(f,"w") as x: x.write(nueva+"\\n")
        marca=nueva
    s=os.statvfs(ruta)
    visto=[marca,s.f_bavail*s.f_frsize,s.f_blocks*s.f_frsize]
except OSError as e: visto=[e.errno,e.strerror]
print("\\nVISTO"+json.dumps(visto))"""
# Tiene la marca abierta desde el principio: si la conexión se perdió, aunque haya vuelto, leerla da error.
TESTIGO = """import os,sys
f=sys.argv[1]+"/.enjambre-datos"
with open("/proc/self/comm","w") as x: x.write("enjambre")
d=os.open(f,os.O_RDONLY)
def bien():
    os.posix_fadvise(d,0,0,os.POSIX_FADV_DONTNEED)
    assert os.pread(d,32,0)==open(f,"rb").read(32)==sys.argv[2].encode()
    os.write(1,b".")
bien()
sys.stdin.readline()
bien()"""


class Caida(red.Perdida):
    """Se cortó la carpeta mientras la usaba una tarea."""


def _revisado(texto):
    """Cada dato con su tipo, como red.revisada: lo contesta otra PC."""
    try:
        d = json.loads(texto)
        if len(d) == 2:
            error = OSError(int(d[0]), str(d[1])[:200])
        else:
            marca, libre, total = d
            return str(marca), int(libre), int(total)
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise red.Perdida("contestó algo que no entiendo")
    raise error


def mirar(pc, nueva=""):
    """(marca, libre, total) de la carpeta de esa PC. Con `nueva`, le deja esa marca si no tenía.
    Levanta Perdida si no contesta y OSError si allá no se puede."""
    codigo = ["-I", "-c", MIRAR, pc.datos, nueva]
    orden = [sys.executable, *codigo] if pc.local else red.ssh(pc) + [pc.ssh, shlex.join(["python3", *codigo])]
    for vez in range(4):
        p = subprocess.Popen(orden, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            salida, error = [x.decode("utf-8", "replace") for x in p.communicate(timeout=ESPERA)]
        except subprocess.TimeoutExpired:
            p.kill()                    # sin esperarlo: puede estar trabado
            raise red.Perdida("no contestó en %d s" % ESPERA)
        visto = [x[5:] for x in salida.splitlines() if x.startswith("VISTO")][-1:]
        if visto:
            return _revisado(*visto)
        error = (error.strip().splitlines() or ["no contestó"])[-1][:200]
        if vez == 3 or p.returncode != 255 or any(x in error for x in red.SIN_VUELTA + red.APAGADA):
            raise red.Rechazo(error)
        time.sleep(random.uniform(0.2, 0.6) * (vez + 1))    # muchas conexiones a la vez: sshd rechaza algunas


def _alla(pc, nueva=""):
    """mirar() en la PC del disco, con los errores para la persona. Sin carpeta es como sin marca."""
    try:
        return mirar(pc, nueva)
    except red.Perdida as e:
        raise Error("%s no contesta: %s.%s" % (pc.nombre, e, (
            " Lo que esté usando ~/datos espera hasta %d s y después recibe un error. Cuando vuelva, anda sola."
            % _aguanta(pc)) if config.montaje() else ""))
    except OSError as e:
        if not nueva:
            return "", 0, 0

        def crear(ruta):
            return "ssh -t %s %s" % (pc.ssh, shlex.quote("sudo install -d -o $USER " + shlex.quote(ruta)))
        raise Error("No puedo usar %s de %s (%s). %s" % (pc.datos, pc.nombre, e.strerror, {
            errno.ENOENT: "¿Está montado el disco en esa PC? Si está, y falta la carpeta: " + crear(pc.datos),
            errno.ENOTDIR: "Tiene que ser una carpeta.",
            errno.ENOSPC: "Hacé un poco de lugar: hay que dejarle una marca.",
        }.get(e.errno, "Hay que dejarle una marca, también para solo leer. Elegí una carpeta tuya, o hacé una ahí: "
                       + crear(os.path.join(pc.datos, "compartida")))))


def _es_la_de_siempre(pc, marca):
    if marca != pc.datos_id:
        raise Error("%s de %s no es la carpeta de siempre: le falta la marca. ¿Está montado el disco en esa PC? "
                    "Si la cambiaste a propósito: enjambre datos %s:%s" % (pc.datos, pc.nombre, pc.nombre, pc.datos))


@contextmanager
def _candado():
    config.DIR_DATOS.mkdir(parents=True, exist_ok=True)
    with open(config.DIR_DATOS / "datos.candado", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _aca():
    """Cómo está lo montado: lo que devuelve mirar(), False si murió sshfs, None si no contesta."""
    fin = time.monotonic() + ESPERA
    while time.monotonic() < fin:
        try:
            return mirar(config.PC("", datos=str(config.carpeta_datos())))
        except red.Perdida:
            return None
        except OSError as e:
            if e.errno in (errno.ENOTCONN, errno.ECONNABORTED):
                return False
        time.sleep(0.5)             # sshfs está reconectando
    return None


def _aguanta(pc):
    """s sin noticias tras los que ssh da por perdida la conexión, y los programas reciben un error. TCP reintenta
    cada vez más espaciado: de un corte de N s puede volver recién a los 2N. Por eso es más que dos tolerancias."""
    return 13 * -(-pc.tolerancia // 6)


def orden_sshfs(pc, punto):
    # Con la espera de red.ssh (15 s) se pierde lo que se estaba escribiendo. ssh se queda con la primera que lee.
    orden = ["ssh", "-o", "ServerAliveInterval=%d" % (_aguanta(pc) // 13), "-o", "ServerAliveCountMax=12",
             *red.ssh(pc)[1:]]
    for x in orden:
        if re.search(r"\s", x):
            raise Error("sshfs no acepta espacios en opciones_ssh, y «%s» tiene. Pasalo a ~/.ssh/config." % x)
    escapada = " ".join(orden).replace("\\", "\\\\").replace(",", "\\,")
    # De fábrica recuerda 20 s los tamaños y las listas: se leería cortado un archivo que recién creció allá. Sin
    # recordar nada (dir_cache=no), listar 2000 archivos por Wi-Fi pasa de 0,2 a 14 s.
    return ["sshfs", config.origen(pc), str(punto), "-o",
            "reconnect,idmap=user,cache_timeout=1,cache_dir_timeout=0,attr_timeout=0%s,ssh_command=%s" % (
                ",ro" if pc.datos_solo_leer else "", escapada)]


def _montar(pc):
    punto = config.carpeta_datos()
    if os.path.lexists(punto) and (punto.is_symlink() or not punto.is_dir() or os.listdir(punto)):
        raise Error("Ya tenés algo tuyo en %s y no lo toco. Para dejarle el lugar: mv ~/datos ~/datos-viejo" % punto)
    orden = orden_sshfs(pc, punto)
    for x in (signal.SIGHUP, signal.SIGTERM):       # si cierran la terminal en el medio, que igual la bloquee
        signal.signal(x, lambda *_: sys.exit(130))
    punto.mkdir(exist_ok=True)
    abajo = os.open(punto, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fchmod(abajo, 0o700)
        try:
            r = subprocess.run(orden, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               timeout=60, start_new_session=True)
        except subprocess.TimeoutExpired:
            _desmontar("-uz")
            raise Error("%s dejó de contestar mientras montaba la carpeta. Probá de nuevo: enjambre datos" % pc.nombre)
        if r.returncode:
            raise Error("sshfs no pudo montar la carpeta: %s" % r.stderr.decode("utf-8", "replace").strip()[-300:])
        if os.listdir(abajo):
            _desmontar("-uz")
            raise Error("Mientras la montaba, algo escribió en %s de esta PC. Fijate qué es, movelo y repetí." % punto)
    finally:
        os.fchmod(abajo, 0o500)         # si se cae, nadie escribe acá creyendo que es la otra PC
        os.close(abajo)
    visto = _aca()
    if not visto:
        _desmontar("-uz")
        raise Error("La monté, pero no contesta. Probá de nuevo: enjambre datos")
    return visto


def _desmontar(como):
    programa = "fusermount3" if shutil.which("fusermount3") else "fusermount"
    return subprocess.run([programa, como, str(config.carpeta_datos())], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def compartir(nombre, ruta, solo_leer=False):
    """Anota qué carpeta es y la monta. Si no puede, queda la que había.
    Devuelve si le tuvo que poner la marca, y lo de montar()."""
    pc = config.buscar_pc(nombre)
    if pc.local:
        raise Error("%s es esta PC. Poné la que tiene el disco: enjambre datos OTRA:%s" % (nombre, ruta))
    nueva, ruta = uuid.uuid4().hex, os.path.normpath(ruta)
    if ruta != ruta.strip():
        raise Error("El nombre de esa carpeta termina en espacio, y así no la puedo anotar. Cambiáselo en %s." % nombre)
    marca = _alla(replace(pc, datos=ruta), nueva)[0]
    antes = [p for p in config.pcs(todas=True) if p.datos_id and (p.nombre, p.datos, p.datos_solo_leer) != (nombre, ruta, solo_leer)]
    config.poner_datos(nombre, ruta, marca, solo_leer)
    try:
        return marca == nueva, montar()
    except Error:
        for p in antes:
            config.poner_datos(p.nombre, p.datos, p.datos_id, p.datos_solo_leer)
            with suppress(Error):
                montar()
        raise


def montar():
    """La deja montada. Devuelve (la PC del disco, libre, total)."""
    pc = config.disco()
    if not shutil.which("sshfs"):
        raise Error("Falta sshfs en esta PC: sudo apt install sshfs")
    with _candado():
        marca, hay = _alla(pc)[0], config.montaje()
        try:
            _es_la_de_siempre(pc, marca)
        except Error as e:
            if not hay:
                raise
            try:
                paso = _soltar()        # si no, lo que se escriba va a otro disco
            except Error as uso:
                paso = str(uso)
            raise Error("%s\n%s" % (e, paso))
        if hay and not config.es_de(pc, hay):
            _soltar()
            hay = None
        visto = _aca() if hay else False
        if visto is None:
            raise Error("%s contesta, pero ~/datos todavía no: está retomando la conexión. Probá de nuevo en un rato "
                        "(hasta %d s) o soltala: enjambre datos soltar" % (pc.nombre, _aguanta(pc)))
        if hay and not visto:
            _desmontar("-uz")
        return (pc, *(visto or _montar(pc))[1:])


def soltar():
    """Devuelve lo que pasó, para mostrarlo."""
    with _candado():
        return _soltar()


def _soltar():
    hay = config.montaje()
    if not hay:
        return "No estaba montada."
    if hay[1] != "fuse.sshfs":
        raise Error("Lo que hay en ~/datos (%s) no lo montó enjambre: no lo toco." % hay[0])
    os.chdir("/")
    if _desmontar("-u"):
        return "Soltada. ~/datos queda vacía y no deja escribir, para que nada se guarde ahí por error."
    if _aca():
        raise Error("~/datos está en uso: %s. Cerralo y repetí." % (", ".join(quienes()) or "por un programa de otro usuario"))
    for pid, orden in _procesos():
        if os.path.basename(orden[0]) == "sshfs" and str(config.carpeta_datos()) in orden:
            os.kill(pid, signal.SIGKILL)        # con esto se destraban los que la estaban usando
    _desmontar("-uz")
    return "No contestaba, así que la solté igual. Lo que la estaba usando recibe un error."


def _procesos():
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open("/proc/%s/cmdline" % pid) as f:
                yield int(pid), f.read().split("\0")
        except (OSError, ValueError):
            pass


def quienes():
    """Los programas con algo abierto en ~/datos. Los enlaces de /proc se leen sin tocar la carpeta."""
    punto, salida = str(config.carpeta_datos()), []
    for pid, _ in _procesos():
        aca = "/proc/%d/" % pid
        try:
            abiertos = [aca + "cwd", aca + "exe"] + [aca + "fd/" + x for x in os.listdir(aca + "fd")]
        except OSError:
            continue                # es de otro usuario
        if any((_destino(x) + "/").startswith(punto + "/") for x in abiertos):
            salida.append("%s (%d)" % (leer(aca + "comm").strip(), pid))
    return salida


def _destino(enlace):
    try:
        return os.readlink(enlace)
    except OSError:
        return ""


# ------------------------------------------------------------------ tareas con --datos

class Testigo:
    """Mira ~/datos mientras corre una tarea en esta PC. Con la carpeta caída, un programa puede
    no encontrar nada y terminar con 0: eso no vale."""

    def __init__(self):
        self.pc = config.disco()
        self.p = subprocess.Popen([sys.executable, "-I", "-c", TESTIGO, str(config.carpeta_datos()), self.pc.datos_id],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  bufsize=0, start_new_session=True)
        if not self._bien(ESPERA):
            self.soltar()
            raise red.SinLugar("~/datos no contesta. Se arregla con: enjambre datos")

    def _bien(self, espera, cortar=None):
        fin = time.monotonic() + espera
        while time.monotonic() < fin and not (cortar and cortar()):
            if select.select([self.p.stdout], [], [], 0.2)[0]:
                return self.p.stdout.read(1) == b"."
        return False

    def sigue(self, cortar):
        try:
            self.p.stdin.write(b"\n")
        except OSError:
            return False
        return self._bien(_aguanta(self.pc) + ESPERA, cortar)

    def soltar(self):
        self.p.kill()               # sin esperarlo: puede estar trabado
        self.p.stdin.close()
        self.p.stdout.close()


def comprobar(pc, cortar, avisar):
    """Antes de correr en la PC del disco: ¿está el disco?"""
    def intento():
        try:
            marca.append(mirar(pc)[0])
        except red.Perdida as e:
            return str(e)
        except OSError:
            marca.append("")
    marca = []
    if not red.insistir(pc, intento, cortar, avisar):
        raise Cortada
    _es_la_de_siempre(pc, marca[0])
