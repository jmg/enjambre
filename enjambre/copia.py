"""Llevar el proyecto a la otra PC, dejarle las dependencias listas y traer resultados.

En la otra PC la copia va a ~/enjambre-copias/<clave>/cN/<proyecto>, y al lado, en cN, las marcas
de lo instalado: borrar cN es empezar de cero. Nunca se escribe en las carpetas de proyectos que
esa PC ya tenga.
"""
import atexit
import fnmatch
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path

from .config import ARCHIVO_PROYECTO, Error
from .red import SinLugar, insistir, ssh


class Cortada(Exception):
    """Se canceló mientras no había conexión."""


NUNCA = ["node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
         ".next", ".nuxt", ".turbo", ".parcel-cache", ".git", ".godot", "enjambre-resultados",
         ".enjambre-parcial"]
CLAVES_NO = [".env", ".env.*"]
CLAVES_SI = [".env.example", ".env.ejemplo", ".env.sample", ".env.test", ".env.testing"]
COPIAS = "enjambre-copias"
# Lo que cambió justo mientras rsync lo leía.
MOVIDO = (r'read errors mapping|failed verification|(send_files failed to open|opendir|readlink_stat).*'
          r'(Is a directory|Not a directory|Too many levels of symbolic links)')
COPIANDO, CANDADO = set(), threading.Lock()


def carpeta(proy, n):
    """A la vista y con el nombre del proyecto: Express no sirve archivos de una carpeta oculta, y
    hay programas que miran cómo se llama la suya."""
    return "%s/%s/c%d/%s" % (COPIAS, proy.clave, n, re.sub(r"[^\w.-]", "-", proy.raiz.name))


def _reglas(proy):
    fuera = NUNCA + CLAVES_NO + proy.lista("excluir")
    if (proy.raiz / "Cargo.toml").exists():
        fuera.append("/target")
    if (proy.raiz / "composer.lock").exists():
        fuera.append("/vendor")
    return proy.lista("incluir") + CLAVES_SI, fuera


def filtros(proy):
    incluir, fuera = _reglas(proy)
    return ["--include=" + x for x in incluir] + ["--exclude=" + x for x in fuera]


def _como_rsync(patron):
    """Un patrón de rsync como expresión regular de "/ruta", que en una carpeta termina en "/"."""
    trozos = re.split(r"(/\*\*\*$|\*\*|\*|\?|\\[][*?\\]|\[(?![!^]\])(?:\\.|[^]\\])+\])", patron.strip("/"))
    cuerpo = "".join(re.escape(x) if i % 2 == 0 else {"/***": "(?:/.+|(?=/$))", "**": ".*", "*": "[^/]*", "?": "[^/]"}.get(x)
                     or (re.escape(x[1]) if x[0] == "\\" else "[%s]" % x[1:-1].replace("[", r"\[").replace("!", "^", x[1] == "!"))
                     for i, x in enumerate(trozos))
    return ("/" if patron[0] == "/" else "" if patron[:2] == "**" else ".*/") + cuerpo + "(?<!/)/" + "?" * (patron[-1] != "/")


def saltea(proy):
    """filtros() como función: ¿esta ruta no se copia? Las carpetas van con "/" al final."""
    reglas = [x[2:].split("=", 1) for x in filtros(proy)]       # como en rsync, vale la primera que coincide
    try:
        una = re.compile("|".join("(?P<%s%d>%s)" % (que, i, _como_rsync(x)) for i, (que, x) in enumerate(reglas)), re.S).fullmatch
    except re.error:
        raise Error("No entiendo algún comodín de incluir o excluir, en %s." % ARCHIVO_PROYECTO)

    def no_va(ruta):
        m = una("/" + ruta)
        return bool(m) and m.lastgroup.startswith("exclude")
    return no_va


def claves_sin_copiar(proy):
    """Los .env que quedan acá: puede ser la razón de que algo falle allá."""
    if any(x.startswith(".env") for x in proy.lista("incluir")):
        return []
    hay, no_va = [], saltea(proy)
    for madre, carpetas, archivos in os.walk(proy.raiz):
        rel = os.path.relpath(madre, proy.raiz) + "/" if madre != str(proy.raiz) else ""
        carpetas[:] = [x for x in carpetas if not no_va(rel + x + "/")]
        hay += [rel + x for x in archivos if (x == ".env" or x.startswith(".env.")) and no_va(rel + x)]
    return sorted(hay, key=lambda x: (x.count("/"), x))


def _matar(r):
    try:
        os.killpg(r.pid, signal.SIGTERM)
    except OSError:
        pass


@atexit.register
def _matar_todos():
    """Con --vivo se copia en un hilo suelto: al salir no puede quedar un rsync escribiendo allá."""
    CANDADO.acquire()               # y que no arranque otro
    for r in list(COPIANDO):
        _matar(r)


def _rsync(pc, args, cortar=None, avisar=None):
    """Con cortes en el medio sigue desde donde iba, también dentro de un archivo grande."""
    # setpriv: si a enjambre lo matan, que no siga copiando solo.
    # modify-window: que compare la hora con decimales, por si algo cambió dos veces en un segundo.
    orden = ["setpriv", "--pdeathsig", "TERM",
             "rsync", "-a", "-z", "-s", "--modify-window=-1", "--timeout=15", "--partial-dir=.enjambre-parcial",
             # vale en los dos sentidos: al traer, rsync se lo pasa a la otra PC
             *(["--bwlimit=%dKB" % max(1, pc.tope_mbps * 125)] if pc.tope_mbps else []),
             "-e", shlex.join(ssh(pc)), *args]
    final = {}

    def intento():
        inicio = time.monotonic()
        with CANDADO:
            r = subprocess.Popen(orden, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            COPIANDO.add(r)
        tubos = [None, None]
        hilo = threading.Thread(target=lambda: tubos.__setitem__(slice(None), r.communicate()), daemon=True)
        try:
            hilo.start()
            while hilo.is_alive():
                hilo.join(0.2)
                if cortar and cortar():
                    raise Cortada
        except BaseException:       # también con dos Ctrl-C: suelto, seguiría copiando y borrando allá
            _matar(r)
            hilo.join(3)
            raise
        finally:
            COPIANDO.discard(r)
        r.stdout, r.stderr = tubos
        texto = r.stderr.decode("utf-8", "replace").strip()
        if time.monotonic() - inicio > 20:
            final["avance"] = time.monotonic() - 15     # estuvo copiando hasta hace poco
        # Estas dos van antes de mirar el código: según quién termine primero, puede ser el de un corte.
        if r.returncode and re.search(r"No space left on device|Disk quota exceeded", texto):
            raise SinLugar("no le queda lugar en el disco")
        if r.returncode and re.search(r"rsync: (command )?not found|not found: rsync", texto):
            raise SinLugar("le falta rsync: sudo apt install rsync")
        if r.returncode in (10, 12, 30, 35, 255):
            lineas = [x for x in texto.splitlines() if not x.startswith("rsync")] or texto.splitlines()
            return "se cortó la copia: " + (lineas or ["sin detalle"])[-1][:200]
        if "is your shell clean" in texto:
            raise Error("%s imprime algo al entrar por SSH y eso rompe la copia. Que «ssh %s true» no muestre nada: "
                        "suele ser un echo en su ~/.bashrc." % (pc.nombre, pc.ssh))
        final["r"] = r.returncode, r.stdout.decode("utf-8", "replace"), texto
        return None
    empezo = time.monotonic()
    for vez in range(2):
        if not insistir(pc, intento, cortar, avisar, lambda: final.get("avance", empezo)):
            raise Cortada
        if vez or final["r"][0] != 23 or not re.search(MOVIDO, final["r"][2]):
            return final["r"]
        time.sleep(0.5)


def problemas(error, raiz):
    """De lo que se quejó rsync: (lo que no pudo leer acá, lo que cambiaba mientras se copiaba, si
    quedó algo viejo allá, lo grave)."""
    sin_leer, movido, viejo, grave = [], [], False, []
    for x in error.splitlines():
        # Lo que no empieza así no es de rsync: lo imprimió el .bashrc de allá.
        if not re.match(r"rsync|could not|cannot|ERROR|WARNING|\*\*\*", x) \
                or re.search(r"^rsync error:|^IO error encountered|vanished", x) \
                or re.search(r"failed to set (times|permissions)|chgrp|chown|failed to open .*, continuing", x):
            continue
        if re.search(MOVIDO, x):
            m = re.search(r'"(.*?)"|: (.*) failed verification', x)
            nombre = os.path.relpath(os.path.join(raiz, m.group(1) or m.group(2)), raiz) if m else x
            movido += [nombre] if nombre not in movido else []
            continue
        m = re.search(r'(?:send_files failed to open|opendir|readlink_stat\(?) ?"(.*?)"\)?.*Permission denied', x)
        if m and (m.group(1) + "/").startswith("%s/" % raiz):
            sin_leer.append(os.path.relpath(m.group(1), str(raiz)))
        elif re.search(r"delete_file|cannot delete|opendir", x):
            viejo = True
        else:
            grave.append(x)
    return sin_leer, movido, viejo, grave


def _nombrar(nombres):
    return ", ".join(nombres[:5]) + (" y %d más" % (len(nombres) - 5) if len(nombres) > 5 else "")


def borrar_copia(pc, proy, n):
    """La copia entera, con lo instalado y sus marcas. Devuelve 1 si quedó algo que no se puede borrar."""
    return subprocess.run(ssh(pc) + [pc.ssh, "rm -rf -- " + shlex.quote(os.path.dirname(carpeta(proy, n)))],
                          stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode


def _con_bash(orden):
    """--rsync-path con algo antes. Quien usa esa PC puede tener otra terminal, como fish, que no entiende esto."""
    return "--rsync-path=bash -c %s bash" % shlex.quote(orden + ' rsync "$@"')


def llevar(pc, proy, n, cortar=None, avisar=None, borrar=True, fue=None):
    """Deja la copia igual a lo de acá. Con borrar=False conserva lo que se haya creado allá.
    En fue, un conjunto, anota las rutas que mandó."""
    destino, avisar = carpeta(proy, n), avisar or (lambda texto: None)
    # Lo que se deja de copiar, --delete no lo borra: si cambian las reglas, la copia se hace de cero.
    lugar, reglas = shlex.quote(os.path.dirname(destino)), _huella(os.fsencode("\n".join(filtros(proy))))
    try:
        codigo, salida, error = _rsync(pc, [
            *(["--delete", "--ignore-errors"] if borrar else []), *(["-8", "--out-format=>%n"] if fue is not None else []), "--stats", "--chmod=u+rwX",
            # LC_ALL: los errores se reconocen por su texto en inglés.
            _con_bash("export LC_ALL=C; %s mkdir -p %s && chmod 700 %s &&" % (
                # Con --vivo no: ahí adentro está corriendo la tarea.
                "[ \"$(cat %s/+reglas 2>/dev/null)\" = %s ] || rm -rf %s; mkdir -p %s && echo %s > %s/+reglas &&" % (
                    lugar, reglas, lugar, lugar, reglas, lugar) if borrar else "", shlex.quote(destino), COPIAS)),
            *filtros(proy), "%s/" % proy.raiz, "%s:%s/" % (pc.ssh, destino)], cortar, avisar)
    except SinLugar:
        if borrar:                  # que no le quede el disco lleno con una copia a medias
            borrar_copia(pc, proy, n)
        raise
    if fue is not None:
        fue.update(x[1:] for x in salida.splitlines() if x[:1] == ">")
    if codigo == 23:
        sin_leer, movido, viejo, grave = problemas(error, proy.raiz)
        # En lugar de un archivo hay una carpeta con algo instalado. Si no se deja borrar, no se insiste.
        if borrar and any("could not make way" in x for x in grave) and borrar_copia(pc, proy, n) != 1:
            return llevar(pc, proy, n, cortar, avisar)
        if grave:
            raise Error("No pude copiar el proyecto a %s: %s%s" % (
                pc.nombre, " / ".join(grave[:3])[:600], "" if "Permission denied" not in error else
                "\nQuizá en la copia de allá hay archivos de root, de un contenedor. Se borra con: "
                "ssh -t %s sudo rm -rf %s" % (pc.ssh, os.path.dirname(destino))))
        if sin_leer:
            avisar("no puedo leer y no copio: " + _nombrar(sin_leer))
        if movido:
            avisar("cambiaba mientras lo copiaba, y allá puede faltar o quedar viejo: " + _nombrar(movido))
        if viejo:
            avisar("en la copia de %s quedaron archivos de otro usuario que no puedo borrar" % pc.nombre)
    elif codigo not in (0, 24):       # 24: un archivo se borró mientras copiaba
        raise Error("No pude copiar el proyecto a %s: %s" % (pc.nombre, error[-400:]))
    m = re.search(r"Literal data: ([\d.,]+)", salida)
    return int(re.sub(r"\D", "", m.group(1))) if m else 0


BORRAR = """import json,os,sys
archivos,carpetas=json.loads(sys.stdin.readline())
for f,x in [(os.unlink,a) for a in archivos]+[(os.rmdir,c) for c in sorted(carpetas,key=len,reverse=True)]:
    try: f(os.path.join(sys.argv[1],x))
    except OSError: pass"""


def borrar_alla(pc, proy, n, archivos, carpetas):
    """Borra de la copia lo que se borró acá, y nada más."""
    try:
        subprocess.run(ssh(pc) + [pc.ssh, "python3 -I -c %s %s" % (shlex.quote(BORRAR), shlex.quote(carpeta(proy, n)))],
                       input=json.dumps([sorted(archivos), sorted(carpetas)]).encode() + b"\n", check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except subprocess.SubprocessError:
        raise Error("no pude borrar en %s lo que se borró acá, pruebo de nuevo" % pc.nombre)


def ruta_valida(ruta, escrita=True):
    """escrita: por la persona. Al traer, adelante puede ir la subcarpeta, que se llama como se llame."""
    if escrita and (not re.fullmatch(r"[\w./*?@+=,#\[\] -]+", ruta) or ruta.startswith("-")) \
            or ruta.startswith("/") or {"..", ".git"} & set(ruta.split("/")):
        raise Error("«%s» no sirve para traer: tiene que ser una ruta dentro del proyecto, y no .git." % ruta)
    return os.path.normpath(re.sub(r"\*\*+", "*", ruta))


def adentro(proy, aca, ruta):
    """Un enlace, del repo o traído antes, no puede llevar lo que se trae a otro lado, ni adentro de un .git o un .venv."""
    ruta = ruta_valida(ruta, False)
    madres = ruta.split("/")[:-1]
    for i in range(len(madres) + 1):
        patron = "/".join(madres[:i])
        for x in [aca / patron, *(aca.glob(patron) if patron else ())]:
            real = x.resolve()
            if proy.raiz not in (real, *real.parents):
                raise Error("No traigo nada a %s: es un enlace que sale del proyecto." % x)
    for x in [aca.joinpath(*madres), *(y.parent for y in aca.glob(ruta))] if madres else []:
        real, propias = x.resolve().relative_to(proy.raiz), {".git", ".venv", "venv"}
        if propias & set(real.parts) and not propias & set(x.relative_to(aca).parts):
            raise Error("No traigo nada a %s: es un enlace a %s." % (x, real))


# -R: con «paquetes/*/dist» cada uno va a su carpeta. -u: lo que acá es más nuevo lo trajo otra parte,
# o se editó mientras corría. Lo segundo sobre .git es para lo de adentro, que -R trae sin pasar por él.
AL_TRAER = ["-R", "--no-implied-dirs", "-u", "--exclude=.git", "--exclude=.git/**"]


def no_se_trae(proy, ruta):
    """Lo que no se lleva tampoco se trae: acá hay otro .venv y otro .env. Si nombran uno, va entero. De la salida de
    una compilación viene también el node_modules, que es parte de ella."""
    propias = NUNCA + CLAVES_NO
    if any(fnmatch.fnmatchcase(y, x) for y in ruta.split("/") for x in propias):
        return [".git"]
    # Un comodín, si es salida todo lo que nombra acá. Y si git ignora hasta la carpeta donde uno trabaja, no se sabe cuál es.
    rutas = {ruta, *(os.path.relpath(x, proy.raiz) for x in proy.raiz.glob(ruta))} if ruta != "." else {ruta}
    ignoradas = _ignoradas(proy.raiz, [*sorted(rutas), proy.subcarpeta])
    # Cuál es salida se deduce, y puede fallar: lo que no se puede volver a hacer no viene nunca.
    return [".git", ".venv", "venv"] + CLAVES_NO if rutas <= ignoradas and proy.subcarpeta not in ignoradas else propias


def _con_lo_de_adentro(reglas):
    """Con «*/*» se llega a lo de adentro de una carpeta sin pasar por ella."""
    return [y for x in reglas for y in (x, x + "/**")]


def _filtrar(reglas):
    return ["--include=" + x for x in _con_lo_de_adentro(CLAVES_SI)] + ["--exclude=" + x for x in _con_lo_de_adentro(reglas)]


def _marca(proy, n):
    return shlex.quote(os.path.dirname(carpeta(proy, n)) + "/+parte")       # con +, no se puede llamar así la copia


def poner_marca(proy, n):
    """Para correr justo antes de una parte: por la misma copia pasan varias, y así se sabe qué dejó cada
    una. La pausa: la fecha con la que se compara avanza de a varios milésimos."""
    return ': > "$HOME"/%s; sleep 0.02\n' % _marca(proy, n)


def traer(pc, proy, n, rutas, destino=None, cortar=None, avisar=None):
    """Trae rutas del proyecto. Nunca borra acá. Devuelve las que no estaban. A otro `destino` va solo lo
    que cambió desde poner_marca()."""
    faltan, aca = [], destino or proy.raiz
    for ruta in [ruta_valida(x, False) for x in rutas]:
        adentro(proy, aca, ruta)
        aca.mkdir(parents=True, exist_ok=True)
        inicio, fuera = time.time(), no_se_trae(proy, ruta)
        try:
            listar, desde = "", ["%s:%s/./%s" % (pc.ssh, carpeta(proy, n), ruta)]
            if destino:
                # Por la fecha de cambio y no la de modificación, que cp -p conserva. Lo que no se trae no puede estar
                # en la lista: rsync da error.
                buscar = 'find "$@" \\( %s \\) ! \\( %s \\) -prune -o ! -type d -cnewer "$0" -print0' % (
                    _en_find(_con_lo_de_adentro(fuera)), _en_find(_con_lo_de_adentro(CLAVES_SI)))
                # Los comodines, sin comillas. Con xargs, porque pueden dar más nombres de los que entran en una orden.
                listar = "(cd %s && printf '%%s\\0' ./%s | xargs -0 sh -c %s \"$HOME\"/%s) > %s.lista 2>/dev/null; " % (
                    shlex.quote(carpeta(proy, n)), re.sub(r"[^*?\[\]]+", lambda x: shlex.quote(x.group(0)), ruta),
                    shlex.quote(buscar), _marca(proy, n), _marca(proy, n))
                desde = ["-0", "--files-from=:%s/+parte.lista" % os.path.dirname(carpeta(proy, n)),
                         "%s:%s/" % (pc.ssh, carpeta(proy, n))]
            codigo, salida, error = _rsync(pc, [
                *AL_TRAER, *_filtrar(fuera), "--stats", _con_bash(listar + "date +rsync-hora:%s >&2;"),
                *desde, "%s/" % aca], cortar, avisar)
        except SinLugar:
            raise Error("No queda lugar en el disco de esta PC para traer «%s»." % ruta)
        hora = re.search(r"rsync-hora:(\d+)\n?", error)
        if hora:
            error = error.replace(hora.group(0), "")
            if avisar and not inicio - 5 < int(hora.group(1)) < time.time() + 5:
                avisar("el reloj de %s no coincide con el de esta PC, y al traer gana lo más nuevo: «%s» puede quedar "
                       "con algo viejo" % (pc.nombre, ruta))
        if codigo == 23 and "No such file" in error:
            if not re.search(r"Number of files: [1-9]", salida):    # con un comodín, a algunas les puede faltar
                faltan.append(ruta)
        elif codigo not in (0, 24):
            raise Error("No pude traer «%s» de %s: %s" % (ruta, pc.nombre, error[-400:]))
        elif destino and not re.search(r"Number of files: [1-9]", salida):
            faltan.append(ruta)
        if avisar and (aca / ruta).is_symlink() and not (aca / ruta).exists():
            avisar("«%s» es un enlace a %s, que no vino: traelo también" % (ruta, os.readlink(aca / ruta)))
    return faltan


def juntar(proy, rutas, destino, desde):
    """Como traer(), para una parte que corrió en esta misma PC, desde la hora `desde`."""
    faltan = []
    for ruta in [ruta_valida(x, False) for x in rutas]:
        hay, fuera = [], no_se_trae(proy, ruta)

        def va(x):
            return x in CLAVES_SI or not any(fnmatch.fnmatchcase(x, y) for y in fuera)
        # Como en la terminal: un [id] que no es comodín de nada es ese nombre.
        nombra = [x for x in proy.raiz.glob(ruta) if all(map(va, x.relative_to(proy.raiz).parts))] if ruta != "." else []
        for x in nombra or [proy.raiz / ruta]:
            for madre, carpetas, archivos in os.walk(x) if x.is_dir() and not x.is_symlink() else [(x.parent, [], [x.name])]:
                archivos += [d for d in carpetas if os.path.islink(os.path.join(madre, d))]
                carpetas[:] = [d for d in carpetas if va(d)]
                for y in filter(va, archivos):
                    y = os.path.join(madre, y)
                    try:
                        if os.lstat(y).st_ctime >= desde:
                            hay.append(y)
                    except OSError:         # lo borró otra parte recién
                        pass
        if not hay:
            faltan.append(ruta)
            continue
        destino.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["rsync", "-a", *AL_TRAER, *_filtrar(fuera), "-0", "--files-from=-", "./", "%s/" % destino],
                           input=b"".join(b"./" + os.fsencode(os.path.relpath(y, proy.raiz)) + b"\0" for y in hay),
                           cwd=str(proy.raiz), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if r.returncode:
            raise Error("No pude juntar «%s»: %s" % (ruta, r.stderr.decode("utf-8", "replace")[-400:]))
    return faltan


def _varios(raiz):
    """¿Es un monorepo donde la instalación de la raíz alcanza para todo?"""
    if (raiz / "pnpm-workspace.yaml").is_file():
        return True
    try:
        return bool(json.loads((raiz / "package.json").read_text("utf-8")).get("workspaces"))
    except (OSError, ValueError, AttributeError):
        return False


def _ignoradas(raiz, carpetas):
    """Las que git ignora son salida de una compilación: su package.json no es para instalar acá. Una con su propio
    .git no: es otro proyecto. Y ninguna, si el proyecto entero está en algo que ignora otro repositorio."""
    try:
        r = subprocess.run(["git", "check-ignore", "--stdin", "-z"], input=b"".join(os.fsencode(x) + b"/\0" for x in (".", *carpetas)),
                           cwd=str(raiz), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        salen = {x[:-1] for x in os.fsdecode(r.stdout).split("\0") if x}
        return {x for x in salen if "." not in salen and not any(
            (raiz / y / ".git").exists() for y in [x, *Path(x).parents][:-1])}
    except OSError:
        return set()


def _extras(texto, seccion):
    """De un pyproject.toml, los grupos que suelen traer lo que piden los tests."""
    m = re.search(r"^\[%s\]\s*$(.*?)(?=^\[|\Z)" % re.escape(seccion), texto, re.M | re.S)
    return [x for x in ("test", "tests", "testing", "dev") if m and re.search(r"^%s\s*=" % x, m.group(1), re.M)]


def preparacion(proy):
    """[(carpeta, comando, huella)] para instalar dependencias. La huella evita repetirlo."""
    propio = proy.opciones.get("preparar", "").strip()
    if propio.lower() in ("no", "nada"):
        return []
    pasos, todos, varios = [], [], _varios(proy.raiz)
    rama = proy.subcarpeta != "." and not propio
    if rama:                        # que una vecina que no se puede instalar no moleste
        partes = Path(proy.subcarpeta).parts
        carpetas = [proy.raiz.joinpath(*partes[:i + 1]) for i in range(len(partes))]
    else:
        carpetas = sorted(d for d in proy.raiz.iterdir()
                          if d.is_dir() and not d.is_symlink() and d.name not in NUNCA + ["requirements"]
                          and not d.name.startswith(".") and os.access(d, os.R_OK | os.X_OK))[:40]
        ignoradas = _ignoradas(proy.raiz, [d.name for d in carpetas])
        carpetas = [d for d in carpetas if d.name not in ignoradas]
    for d in [proy.raiz] + carpetas:
        aca, archivos = [], []

        def leer(nombre):
            ruta = d / nombre
            return ruta.read_text("utf-8", "replace") if ruta.is_file() and os.access(ruta, os.R_OK) else ""

        def hay(nombre):
            if os.path.isfile(d / nombre) and os.access(d / nombre, os.R_OK):
                archivos.append(d / nombre)
                return True
            return False

        def pide(cual):
            m = re.search(r'"packageManager"\s*:\s*"%s@(\d[\w.-]*)' % cual, leer("package.json"))
            return m.group(1) if m else ""
        if varios and d != proy.raiz:
            pass
        elif hay("package-lock.json") or hay("npm-shrinkwrap.json"):
            aca.append("npm ci --no-audit --no-fund")
        elif hay("pnpm-lock.yaml"):
            aca.append(_con_npx("pnpm", pide("pnpm"), "--frozen-lockfile"))
        elif hay("yarn.lock"):      # el formato de yarn 2 en adelante es otro
            aca.append(_con_npx("yarn", pide("yarn"),
                                "--immutable" if "\n__metadata:" in leer("yarn.lock") else "--frozen-lockfile"))
        elif re.search(r'"(devD|d)ependencies"\s*:\s*\{\s*"', leer("package.json")) and hay("package.json"):
            aca.append("npm install --no-audit --no-fund --no-package-lock")
        if aca:         # el cliente de Prisma y los parches van a parar a node_modules
            de_todos = ("*/prisma/**/*.prisma", "*/*/prisma/**/*.prisma") if varios else ()
            for x in sorted(y for z in ("prisma/**/*.prisma", "patches/*.patch", *de_todos) for y in d.glob(z)):
                if "node_modules" not in x.parts:
                    hay(str(x.relative_to(d)))
        if aca and any(d.glob("playwright.config.*")):
            aca.append("npx playwright install")
        texto = leer("pyproject.toml")
        venv = "venv" if (d / "venv").is_dir() and not (d / ".venv").is_dir() else ".venv"
        armar = '{ [ "$antes" ] && [ -x %s/bin/python ] || python3 -m venv --clear %s; }' % (venv, venv)
        pip = venv + "/bin/pip install -q --disable-pip-version-check "
        pedidos = [x for x in ("requirements.txt", "requirements-dev.txt", "requirements-test.txt",
                               "dev-requirements.txt") if hay(x)]
        propia = rama or d == proy.raiz      # y no una de tantas, que puede ni hacer falta
        pedidos += ["requirements/" + x for x in (
            "base.txt", "requirements.txt", "requirements-dev.txt", "requirements-test.txt", "requirements-tests.txt",
            "dev.txt", "test.txt", "tests.txt") if propia and hay("requirements/" + x)]
        vistos = list(pedidos)
        for x in vistos:            # también los que nombran esos, con -r o -c
            for y in re.findall(r"^\s*(?:-[rc]|--requirement|--constraint)[\s=]*([^\s#]+)", leer(x), re.M):
                y = os.path.normpath(os.path.join(os.path.dirname(x), y))
                if y not in vistos and hay(y):
                    vistos.append(y)
        if pedidos:
            aca += [armar, pip + " ".join("-r " + x for x in pedidos)]
        elif propia and re.search(r"^\[(project|build-system)\]", texto, re.M) and hay("pyproject.toml"):
            for x in ("setup.cfg", "setup.py"):     # las dependencias pueden estar ahí
                hay(x)
            extras = ",".join(_extras(texto, "project.optional-dependencies"))
            grupos = "".join(" --group " + x for x in _extras(texto, "dependency-groups"))
            aca += [armar, pip + "-U pip", "{ %s-e '.%s'%s pytest || { echo 'Si se instala de otra forma: preparar "
                    "= ... en .enjambre.ini'; false; }; }" % (pip, "[%s]" % extras if extras else "", grupos)]
        if hay("composer.lock"):
            aca.append("composer install --no-interaction --no-progress")
        todos += archivos
        if aca:
            rel = os.path.relpath(d, proy.raiz)
            pasos.append((rel, "cd %s && %s" % (shlex.quote(rel), " && ".join(aca)), archivos))
    if propio:
        pasos = [("preparar", propio, todos)]
    return [(rel, comando, _huella(os.fsencode(comando), *(a.read_bytes() for a in archivos)))
            for rel, comando, archivos in pasos]


def _huella(*datos):
    return hashlib.sha256(b"\0".join(datos)).hexdigest()[:20]


def _con_npx(cual, version, congelado):
    """Instala con la versión que pide el proyecto y se la deja a mano a sus scripts, en node_modules/.bin, que
    está en el PATH. Sin corepack: el de ahora no anda con Node 18 ni 20."""
    paquete = cual + (version and "@" + version)
    if re.match(r"yarn@([2-9]|\d\d)", paquete):
        paquete = "@yarnpkg/cli-dist" + paquete[4:]
    return "npx --yes -p %s -c '%s install %s && mkdir -p node_modules/.bin && " \
           "ln -sf \"$(command -v %s)\" node_modules/.bin/'" % (paquete, cual, congelado, cual)


# paso CARPETA HUELLA COMANDO, con la marca al lado de la copia. Si falta, está vacía (se cortó la luz) o
# era con otro Python, "antes" queda vacía y el .venv se arma de cero. Los archivos nuevos que deja el
# comando se guardan, porque la copia siguiente los borra: después solo se reponen.
PASO = r"""lista() { find . \( %s \) ! \( %s \) -prune -o ${1:--print0} 2>/dev/null | LC_ALL=C sort -z; }
paso() {
  local m="../listo-$1" v antes hizo
  v=$({ python3 -V; node -v; } 2>/dev/null); antes=$(cat "$m" 2>/dev/null)
  if [ "$antes" = "$2 $v" ] && hizo=$(tar -tf "$m.tar" 2>/dev/null); then       # un corte puede dejar el .tar a medias
    # lo que generó, como un dist, puede salir de un archivo que cambió. No lo que anota el que instala
    hizo=$(echo "$hizo" | grep -Ev '\.egg-info/|/\.(pdm-build|yarn)/|/\.pnp\.' | grep -m1 '[^/]$')
    if [ -z "$hizo" ] || [ "$foto" = "$(cat "$m.fuente" 2>/dev/null)" ]; then
      tar --skip-old-files -xf "$m.tar" && return
    else
      echo "Instalo de nuevo: la instalación había generado $hizo, y el proyecto cambió."; avisado=si
    fi
  fi
  [ "${antes#* }" = "$v" ] || antes=
  rm -f "$m"; [ "$avisado" ] || echo "Instalando dependencias..."; avisado=si
  lista > "$m.antes"
  echo "$foto" > "$m.fuente"
  ( eval "$3" ) || return
  lista | LC_ALL=C comm -z13 "$m.antes" - | tar --null --no-recursion --ignore-failed-read -T - -cf "$m.tar" &&
    echo "$2 $v" > "$m" || rm -f "$m" "$m.tar"
}
# antes del primer paso: lo que genera uno no es un cambio del proyecto para el que sigue
foto=$(lista '! -type d -printf %%p-%%s-%%T@-%%l\0' | sha256sum)
"""


def _en_find(reglas):
    return " -o ".join("-path ." + shlex.quote(x) if x[0] == "/" else "-path " + shlex.quote("*/" + x)
                       if "/" in x else "-name " + shlex.quote(x) for x in (r.rstrip("/") for r in reglas) if x)


def comando_preparar(proy, pasos):
    """Cada paso se hace una sola vez por copia, y de nuevo si cambian sus archivos, Python o Node."""
    dentro, fuera = map(_en_find, _reglas(proy))
    return PASO % (fuera, dentro) + " && ".join("paso %s %s %s" % (
        _huella(os.fsencode(rel))[:8], huella, shlex.quote(comando)) for rel, comando, huella in pasos)


def caminos(proy, base_dir):
    """Carpetas de programas del proyecto que van al PATH."""
    salida = []
    for d in dict.fromkeys([proy.subcarpeta, "."]):
        for b in (".venv/bin", "venv/bin", "node_modules/.bin"):
            salida.append(os.path.normpath(os.path.join(base_dir, d, b)))
    return salida
