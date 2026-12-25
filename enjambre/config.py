"""Qué PCs hay y qué necesita cada proyecto."""
import configparser
import fcntl
import hashlib
import os
import re
import shlex
import socket
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

DIR_CONFIG = Path(os.environ.get("ENJAMBRE_CONFIG", "~/.config/enjambre")).expanduser()
DIR_DATOS = Path(os.environ.get("ENJAMBRE_DATOS", "~/.local/share/enjambre")).expanduser()
ARCHIVO = DIR_CONFIG / "config.ini"
ARCHIVO_PROYECTO = ".enjambre.ini"
MONTAJES = "/proc/self/mounts"
OPCIONES = ("preparar", "incluir", "excluir", "cpus", "memoria", "gpu", "traer", "limite", "datos")
MARCAS = ("package.json", "requirements.txt", "pyproject.toml", "composer.json", "go.mod",
          "Cargo.toml", "Makefile", "project.godot", "docker-compose.yml", "setup.py")


class Error(Exception):
    """Algo que la persona puede arreglar: se muestra sin traza."""


def sin_control(texto):
    """Para mostrar: un nombre de archivo o un error ajeno no puede darle órdenes a la terminal."""
    return re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", " ", texto)


def megas(texto):
    """'4G', '512M' o '2048' (MB) a MB."""
    m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*([gGmM]?)[bB]?\s*", str(texto))
    if not m:
        raise Error("No entiendo la memoria «%s». Ejemplos: 4G, 512M." % texto)
    n = float(m.group(1).replace(",", "."))
    return int(n * 1024) if m.group(2).lower() == "g" else int(n)


def _tope(texto):
    n = float(texto.replace(",", "."))
    if not 0 <= n < 1e6 or 0 < n < 0.01:        # un negativo o un nan rsync los toma como «sin tope»
        raise ValueError("«tope_mbps» tiene que ser 0 (sin tope) o más, en megabits por segundo, y dice «%s»" % texto)
    return n


@dataclass
class PC:
    nombre: str
    ssh: str = ""              # vacío: es esta misma PC
    opciones: list = field(default_factory=list)
    max_cpus: int = 0          # 0: todas
    dejar_cpus: int = 0
    dejar_memoria: int = 1024
    preferencia: float = 0
    antes: str = ""
    activa: bool = True
    tolerancia: int = 90       # s que se espera a que vuelva la conexión
    datos: str = ""            # la carpeta compartida: en la PC del disco, su ruta; en esta, ~/datos si está montada
    datos_id: str = ""         # la marca que tiene que tener. Solo en la PC del disco
    datos_solo_leer: bool = False
    tope_mbps: float = 0       # lo más rápido que va cada copia, en megabits por segundo. 0: sin tope

    @property
    def corte(self):
        """s sin noticias tras los que la PC corta la tarea por su cuenta. Es menos que la
        tolerancia: cuando se la manda a otra, en esta ya no corre."""
        return self.tolerancia - 15 if self.tolerancia >= 40 else self.tolerancia * 0.5

    @property
    def local(self):
        return not self.ssh


def _nombre_valido(nombre):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,40}", nombre):
        raise Error("El nombre «%s» no sirve: usá letras, números, punto y guion." % nombre)
    return nombre


def _ssh_valido(destino):
    if re.fullmatch(r"[\w.@-]+:\d+", destino):
        raise Error("El puerto SSH va aparte: --ssh %s --opciones-ssh='-p %s'." % tuple(destino.split(":")))
    if destino and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", destino):
        raise Error("El destino SSH «%s» no sirve. Ejemplos: otra-pc, ana@192.168.0.20." % destino)
    return destino


def leer_ini(ruta):
    c = configparser.ConfigParser(interpolation=None)
    try:
        with open(ruta, encoding="utf-8") as f:
            c.read_file(f)
    except OSError as e:        # si no, parecería vacío, y al guardar se perderían las PCs
        raise Error("No puedo leer %s: %s." % (ruta, e.strerror))
    except (configparser.Error, UnicodeDecodeError) as e:
        raise Error("No entiendo %s: %s" % (ruta, " ".join(str(e).split())))
    return c


def _leer():
    c = configparser.ConfigParser(interpolation=None)
    if ARCHIVO.exists():
        c = leer_ini(ARCHIVO)
    elif not c.sections():
        nombre = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname()) or "esta-pc"
        c["pc " + nombre] = {"dejar_cpus": "2", "dejar_memoria": "2G", "preferencia": "-2"}
    return c


@contextmanager
def cambiando():
    """Para cambiar config.ini: de a uno, así no se pierde lo que cambió otra orden al mismo tiempo."""
    DIR_CONFIG.mkdir(parents=True, exist_ok=True)
    with open(DIR_CONFIG / ".candado", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        c = _leer()
        for seccion in [x for x in c.sections() if x.startswith("pc ")]:    # a mano se escribe también «[pc  torre]»
            bien = "pc " + seccion[3:].strip()
            if bien != seccion:
                if bien in c:
                    raise Error("«%s» está dos veces en %s. Dejá una." % (bien[3:], ARCHIVO))
                c[bien] = dict(c[seccion])
                c.remove_section(seccion)
        yield c
        guardar(c)


def guardar(c):
    DIR_CONFIG.mkdir(parents=True, exist_ok=True)
    os.chmod(DIR_CONFIG, 0o700)     # quien escriba acá corre comandos en todas las PCs
    for seccion in c.sections():
        for opcion, valor in c[seccion].items():
            if re.search(r"[\x00-\x08\x0b-\x1f\x7f\x85\u2028\u2029]", valor):      # un \r se volvería a leer como otra línea
                raise Error("«%s» de [%s] tiene un carácter que no se ve, y así no lo guardo." % (opcion, seccion))
    real = Path(os.path.realpath(ARCHIVO))      # puede ser un enlace, como los de dotfiles
    nuevo = real.with_suffix(".tmp")
    with open(nuevo, "w", encoding="utf-8") as f:
        os.chmod(nuevo, 0o600)                  # fuera de DIR_CONFIG no lo cuida nadie
        f.write("# PCs de enjambre. Se puede editar a mano; las opciones están en el README.\n"
                "# «enjambre pc» y «enjambre datos» lo vuelven a escribir entero: los comentarios que agregues se pierden.\n\n")
        c.write(f)
    nuevo.replace(real)


def pcs(todas=False):
    lista, c = [], _leer()
    for seccion in c.sections():
        if seccion.startswith("pc "):
            s = c[seccion]
            try:
                pc = PC(_nombre_valido(seccion[3:].strip()), _ssh_valido(s.get("ssh", "").strip()),
                        shlex.split(s.get("opciones_ssh", "")), s.getint("max_cpus", 0),
                        s.getint("dejar_cpus", 0), megas(s.get("dejar_memoria", "1G")),
                        s.getfloat("preferencia", 0), s.get("antes", ""), s.getboolean("activa", True),
                        max(10, s.getint("tolerancia", 90)), s.get("datos", "") if s.get("datos_id") else "",
                        s.get("datos_id", ""), s.getboolean("datos_solo_leer", False),
                        _tope(s.get("tope_mbps", "0")))
            except ValueError as e:
                raise Error("%s, [%s]: %s" % (ARCHIVO, seccion, e))
            lista.append(pc)
    del_disco = next((p for p in lista if p.datos), None)
    for pc in lista:
        if pc.local:
            pc.datos, pc.datos_id = str(carpeta_datos()) if del_disco and es_de(del_disco, montaje()) else "", ""
    return [p for p in lista if p.activa or todas]


def carpeta_datos():
    return Path.home().resolve() / "datos"


def montaje():
    """(origen, tipo, opciones) de lo montado en ~/datos, o None. Mirar la carpeta puede colgarse; esto no."""
    hay, punto = None, str(carpeta_datos())
    with open(MONTAJES, encoding="utf-8", errors="surrogateescape") as f:
        for linea in f:
            c = [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), x) for x in linea.split(" ")]
            if c[1] == punto:
                hay = c[0], c[2], c[3].split(",")
    return hay


def origen(pc):
    """La carpeta de esa PC, para sshfs. Con «/.» anda también si allá es un enlace a otra."""
    return "%s:%s" % (pc.ssh, os.path.join(pc.datos, "."))


def es_de(pc, hay):
    """¿Lo montado es la carpeta de esa PC, y como se pidió?"""
    return bool(hay) and hay[:2] == (origen(pc), "fuse.sshfs") and ("ro" in hay[2]) == pc.datos_solo_leer


def disco():
    """La PC que tiene la carpeta compartida."""
    for pc in pcs(todas=True):
        if pc.datos_id:
            return pc
    raise Error("Todavía no hay una carpeta compartida. La primera vez: enjambre datos PC:/ruta")


def poner_datos(nombre, ruta, marca, solo_leer):
    if not re.fullmatch("[0-9a-f]{32}", marca):     # la contesta la otra PC
        raise Error("La marca que hay en %s de %s no la puso enjambre. Borrá su archivo .enjambre-datos y repetí." % (ruta, nombre))
    with cambiando() as c:
        for seccion in c.sections():
            for x in ("datos", "datos_id", "datos_solo_leer"):
                c.remove_option(seccion, x)
        c["pc " + nombre].update(datos=ruta, datos_id=marca, datos_solo_leer="yes" if solo_leer else "no")


def buscar_pc(nombre):
    for pc in pcs(todas=True):
        if pc.nombre == nombre:
            return pc
    raise Error("No conozco la PC «%s». Tengo: %s." % (nombre, ", ".join(p.nombre for p in pcs(True))))


def agregar_pc(nombre, ssh, opciones=""):
    with cambiando() as c:
        seccion = "pc " + _nombre_valido(nombre)
        if seccion in c:
            raise Error("Ya hay una PC «%s»." % nombre)
        c[seccion] = {"ssh": _ssh_valido(ssh)}
        if opciones:
            c[seccion]["opciones_ssh"] = opciones


def quitar_pc(nombre):
    with cambiando() as c:
        c.remove_section("pc " + buscar_pc(nombre).nombre)


@dataclass
class Proyecto:
    raiz: Path
    subcarpeta: str = "."
    opciones: dict = field(default_factory=dict)

    @property
    def clave(self):
        """Carpeta en las otras PCs. Lleva la máquina para que dos PCs no se pisen, aunque se
        llamen igual y tengan el proyecto en la misma ruta."""
        try:
            maquina = Path("/etc/machine-id").read_text().strip()
        except OSError:
            maquina = ""
        h = hashlib.sha256(os.fsencode("%s:%s:%s" % (socket.gethostname(), maquina, self.raiz))).hexdigest()[:10]
        return re.sub(r"[^A-Za-z0-9._-]", "-", self.raiz.name).strip(".-")[:40] + "-" + h

    def lista(self, nombre):
        return [x.strip() for x in self.opciones.get(nombre, "").split(",") if x.strip()]


def proyecto(desde=None, raiz=None, copiar=True):
    aca = Path(desde or os.getcwd()).resolve()
    if raiz:
        base = Path(raiz).resolve()
        if not base.is_dir():
            raise Error("No existe la carpeta %s." % base)
        if base != aca and base not in aca.parents:
            raise Error("Estás en %s, que no está dentro de %s." % (aca, base))
    else:
        base = next((d for d in [aca, *aca.parents]
                     if (d / ARCHIVO_PROYECTO).exists() or (d / ".git").exists()), None)
        if base is None:
            base = next((d for d in [aca, *aca.parents] if any((d / m).exists() for m in MARCAS)), aca)
        for f in [base / m for m in (ARCHIVO_PROYECTO, ".git", *MARCAS)] if base != aca else []:
            if f.exists() and f.lstat().st_uid not in (0, os.getuid()):     # como uno plantado en /tmp
                raise Error("%s es de otro usuario, y sus comandos correrían como vos. Si confiás: --raiz %s" % (f, base))
    casa = Path.home().resolve()
    if copiar and (base == casa or base in casa.parents):
        raise Error("La carpeta a copiar sería %s entera. Entrá a la carpeta del proyecto." % base)
    if copiar and not raiz and not (base / ARCHIVO_PROYECTO).exists() and not (base / ".git").exists():
        hijos = [d for d in base.iterdir() if d.is_dir() and not d.is_symlink() and os.access(d, os.X_OK)]
        if sum((d / ".git").exists() for d in hijos) > 3 or (
                len(hijos) > 40 and not any((base / m).exists() for m in MARCAS)):
            raise Error("%s parece una carpeta con muchos proyectos. Entrá a uno, o poné --raiz." % base)
    if copiar and not raiz and (base / ".enjambre-datos").exists():
        raise Error("La carpeta a copiar sería la compartida entera (%s). Entrá a la carpeta del proyecto, o poné --raiz." % base)
    opciones = {}
    if (base / ARCHIVO_PROYECTO).exists():
        c = leer_ini(base / ARCHIVO_PROYECTO)
        if not c.has_section("proyecto"):
            raise Error("A %s le falta la línea [proyecto]." % (base / ARCHIVO_PROYECTO))
        opciones = dict(c["proyecto"])
        raras = sorted(set(opciones) - set(OPCIONES))
        if raras:
            raise Error("No conozco «%s» en %s. Hay: %s." % (raras[0], base / ARCHIVO_PROYECTO, ", ".join(OPCIONES)))
    return Proyecto(base, os.path.relpath(aca, base), opciones)
