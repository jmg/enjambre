"""Llevar el proyecto a la otra PC, dejarle las dependencias listas y traer resultados.

En la otra PC todo va a ~/.enjambre/proyectos/<proyecto>/cN. Nunca se escribe en las
carpetas de proyectos que esa PC ya tenga.
"""
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time

from .config import Error
from .red import SinLugar, insistir, ssh

class Cortada(Exception):
    """Se canceló mientras no había conexión."""


NUNCA = ["node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
         ".next", ".nuxt", ".turbo", ".parcel-cache", ".git", ".godot", "enjambre-resultados",
         ".enjambre-parcial"]
CLAVES_NO = [".env", ".env.*"]
CLAVES_SI = [".env.example", ".env.ejemplo", ".env.sample", ".env.test", ".env.testing"]


def carpeta(proy, n):
    return ".enjambre/proyectos/%s/c%d" % (proy.clave, n)


def filtros(proy):
    reglas = ["--include=" + x for x in proy.lista("incluir") + CLAVES_SI]
    fuera = NUNCA + CLAVES_NO + proy.lista("excluir")
    if (proy.raiz / "Cargo.toml").exists():
        fuera.append("/target")
    if (proy.raiz / "composer.lock").exists():
        fuera.append("/vendor")
    return reglas + ["--exclude=" + x for x in fuera]


def _como_rsync(patron):
    """Un patrón de rsync como expresión regular de "/ruta", que en una carpeta termina en "/"."""
    trozos = re.split(r"(/\*\*\*$|\*\*|\*|\?|\[[^]]+\])", patron.strip("/"))
    cuerpo = "".join(re.escape(x) if i % 2 == 0 else {"/***": "(?:/.+|(?=/$))", "**": ".*", "*": "[^/]*", "?": "[^/]"}.get(x)
                     or "[%s]" % x[1:-1].replace("[", r"\[").replace("!", "^", x[1] == "!") for i, x in enumerate(trozos))
    return ("/" if patron[0] == "/" else "" if patron[:2] == "**" else ".*/") + cuerpo + "(?<!/)/" + "?" * (patron[-1] != "/")


def saltea(proy):
    """filtros() como función: ¿esta ruta no se copia? Las carpetas van con "/" al final."""
    reglas = [x[2:].split("=", 1) for x in filtros(proy)]       # como en rsync, vale la primera que coincide
    una = re.compile("|".join("(?P<%s%d>%s)" % (que, i, _como_rsync(x)) for i, (que, x) in enumerate(reglas)), re.S).fullmatch

    def no_va(ruta):
        m = una("/" + ruta)
        return bool(m) and m.lastgroup.startswith("exclude")
    return no_va


def claves_sin_copiar(proy):
    """Los .env que quedan acá: puede ser la razón de que algo falle allá."""
    if any(x.startswith(".env") for x in proy.lista("incluir")):
        return []
    return sorted(f.name for f in proy.raiz.glob(".env*") if f.is_file() and f.name not in CLAVES_SI)


def _rsync(pc, args, cortar=None, avisar=None):
    """Con cortes en el medio sigue desde donde iba, también dentro de un archivo grande."""
    orden = ["rsync", "-a", "-z", "-s", "--timeout=15", "--partial-dir=.enjambre-parcial",
             "-e", shlex.join(ssh(pc)), *args]
    final = {}

    def intento():
        inicio = time.monotonic()
        r = subprocess.Popen(orden, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        tubos = [None, None]
        hilo = threading.Thread(target=lambda: tubos.__setitem__(slice(None), r.communicate()), daemon=True)
        hilo.start()
        while hilo.is_alive():
            hilo.join(0.2)
            if cortar and cortar():
                try:
                    os.killpg(r.pid, signal.SIGTERM)
                except OSError:
                    pass
                hilo.join(3)
                raise Cortada
        r.stdout, r.stderr = tubos
        texto = r.stderr.decode("utf-8", "replace").strip()
        if time.monotonic() - inicio > 20:
            final["avance"] = time.monotonic() - 15     # estuvo copiando hasta hace poco
        if r.returncode in (10, 12, 30, 35, 255):
            lineas = [x for x in texto.splitlines() if not x.startswith("rsync")] or texto.splitlines()
            return "se cortó la copia: " + (lineas or ["sin detalle"])[-1][:200]
        if r.returncode and re.search(r"No space left on device|Disk quota exceeded", texto):
            raise SinLugar("no le queda lugar en el disco")
        if "is your shell clean" in texto:
            raise Error("%s imprime algo al entrar por SSH y eso rompe la copia. Que «ssh %s true» no muestre nada: "
                        "suele ser un echo en su ~/.bashrc." % (pc.nombre, pc.ssh))
        final["r"] = r.returncode, r.stdout.decode("utf-8", "replace"), texto
        return None
    empezo = time.monotonic()
    if not insistir(pc, intento, cortar, avisar, lambda: final.get("avance", empezo)):
        raise Cortada
    return final["r"]


def problemas(error, raiz):
    """De lo que se quejó rsync: (lo que no pudo leer acá, si quedó algo viejo allá, lo grave)."""
    sin_leer, viejo, grave = [], False, []
    for x in error.splitlines():
        if not x.strip() or re.search(r"^rsync error:|^IO error encountered|vanished", x) \
                or re.search(r"failed to set (times|permissions)|chgrp|chown", x):
            continue
        m = re.search(r'(?:send_files failed to open|opendir|readlink_stat\(?) ?"(.*?)"\)?.*Permission denied', x)
        if m and (m.group(1) + "/").startswith("%s/" % raiz):
            sin_leer.append(os.path.relpath(m.group(1), str(raiz)))
        elif re.search(r"delete_file|cannot delete|opendir", x):
            viejo = True
        else:
            grave.append(x)
    return sin_leer, viejo, grave


def llevar(pc, proy, n, cortar=None, avisar=None, borrar=True):
    """Deja la copia igual a lo de acá. Con borrar=False conserva lo que se haya creado allá."""
    destino, avisar = carpeta(proy, n), avisar or (lambda texto: None)
    try:
        codigo, salida, error = _rsync(pc, [
            *(["--delete", "--ignore-errors"] if borrar else []), "--stats", "--chmod=u+rwX",
            "--rsync-path=mkdir -p %s && chmod 700 .enjambre && rsync" % shlex.quote(destino),
            *filtros(proy), "%s/" % proy.raiz, "%s:%s/" % (pc.ssh, destino)], cortar, avisar)
    except SinLugar:
        if borrar:                  # que no le quede el disco lleno con una copia a medias
            subprocess.run(ssh(pc) + [pc.ssh, "rm -rf -- " + shlex.quote(destino)], stdin=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        raise
    if codigo == 23:
        sin_leer, viejo, grave = problemas(error, proy.raiz)
        if grave:
            raise Error("No pude copiar el proyecto a %s: %s%s" % (
                pc.nombre, " / ".join(grave[:3])[:600], "" if "Permission denied" not in grave[0] else
                "\nQuizá en la copia de allá hay archivos de root, de un contenedor. Se borra con: "
                "ssh -t %s sudo rm -rf %s" % (pc.ssh, destino)))
        if sin_leer:
            avisar("no puedo leer y no copio: %s%s" % (", ".join(sin_leer[:5]), " y %d más" % (len(sin_leer) - 5)
                                                       if len(sin_leer) > 5 else ""))
        if viejo:
            avisar("en la copia de %s quedaron archivos de otro usuario que no puedo borrar" % pc.nombre)
    elif codigo not in (0, 24):       # 24: un archivo se borró mientras copiaba
        raise Error("No pude copiar el proyecto a %s: %s" % (pc.nombre, error[-400:]))
    m = re.search(r"Total transferred file size: ([\d.,]+)", salida)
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
    return ruta.rstrip("/")


def adentro(proy, carpeta_):
    """Un enlace, del repo o traído antes, no puede llevar lo que se trae a otro lado."""
    real = carpeta_.resolve()
    if proy.raiz not in (real, *real.parents):
        raise Error("No traigo nada a %s: es un enlace que sale del proyecto." % carpeta_)
    return carpeta_


def traer(pc, proy, n, rutas, destino=None, cortar=None, avisar=None):
    """Trae rutas del proyecto. Nunca borra acá. Devuelve las que no estaban."""
    faltan = []
    for ruta in [ruta_valida(x, False) for x in rutas]:
        madre = os.path.dirname(ruta)
        aca = adentro(proy, (destino or proy.raiz) / madre)
        aca.mkdir(parents=True, exist_ok=True)
        try:
            codigo, _, error = _rsync(pc, ["--exclude=.git", "%s:%s/%s" % (pc.ssh, carpeta(proy, n), ruta), "%s/" % aca],
                                      cortar, avisar)
        except SinLugar:
            raise Error("No queda lugar en el disco de esta PC para traer «%s»." % ruta)
        if codigo == 23 and "No such file" in error:
            faltan.append(ruta)
        elif codigo not in (0, 24):
            raise Error("No pude traer «%s» de %s: %s" % (ruta, pc.nombre, error[-400:]))
    return faltan


def juntar(proy, rutas, destino):
    """Como traer(), para una parte que corrió en esta misma PC."""
    faltan = []
    for ruta in [ruta_valida(x, False) for x in rutas]:
        hay = [str(x) for x in proy.raiz.glob(ruta)]
        if not hay:
            faltan.append(ruta)
            continue
        aca = destino / os.path.dirname(ruta)
        aca.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["rsync", "-a", *hay, "%s/" % aca], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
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


def preparacion(proy):
    """(comando, huella) para instalar dependencias. La huella evita repetirlo."""
    propio = proy.opciones.get("preparar", "").strip()
    if propio.lower() in ("no", "nada"):
        return None, None
    pasos, archivos, varios = [], [], _varios(proy.raiz)
    carpetas = [proy.raiz] + sorted(d for d in proy.raiz.iterdir()
                                    if d.is_dir() and not d.is_symlink() and d.name not in NUNCA
                                    and not d.name.startswith(".") and os.access(d, os.R_OK | os.X_OK))[:40]
    for d in carpetas:
        rel = os.path.relpath(d, proy.raiz)
        aca = []

        def hay(nombre):
            if os.path.isfile(d / nombre) and os.access(d / nombre, os.R_OK):
                archivos.append(d / nombre)
                return True
            return False
        if varios and d != proy.raiz:
            pass
        elif hay("package-lock.json") or hay("npm-shrinkwrap.json"):
            aca.append("npm ci --no-audit --no-fund")
        elif hay("pnpm-lock.yaml"):
            aca.append("npx --yes pnpm install --frozen-lockfile")
        elif hay("yarn.lock"):
            aca.append("npx --yes yarn install --frozen-lockfile")
        elif hay("package.json") and re.search(r'"(devD|d)ependencies"\s*:\s*\{\s*"',
                                               (d / "package.json").read_text("utf-8", "replace")):
            aca.append("npm install --no-audit --no-fund --no-package-lock")
        if aca and any(d.glob("playwright.config.*")):
            aca.append("npx playwright install")
        pedidos = [x for x in ("requirements.txt", "requirements-dev.txt", "requirements-test.txt",
                               "dev-requirements.txt") if hay(x)]
        if pedidos:
            venv = "venv" if (d / "venv").is_dir() and not (d / ".venv").is_dir() else ".venv"
            aca.append("{ [ -x %s/bin/python ] || python3 -m venv %s; }" % (venv, venv))
            aca.append("%s/bin/pip install -q --disable-pip-version-check %s"
                       % (venv, " ".join("-r " + x for x in pedidos)))
        if hay("composer.lock"):
            aca.append("composer install --no-interaction --no-progress")
        if aca:
            pasos.append("( cd %s && %s )" % (shlex.quote(rel), " && ".join(aca)))
    if propio:
        pasos = [propio]
    if not pasos:
        return None, None
    h = hashlib.sha256(os.fsencode("\n".join(pasos)))
    for a in archivos:
        h.update(a.read_bytes())
    return " && ".join(pasos), h.hexdigest()[:20]


def comando_preparar(comando, huella):
    """No hace nada si esta copia ya se preparó con los mismos archivos."""
    return ('m="../$(basename "$PWD").listo"; [ "$(cat "$m" 2>/dev/null)" = %s ] && exit 0\n'
            'rm -f "$m"; echo "Instalando dependencias..."\n{ %s\n} && echo %s > "$m"'
            % (huella, comando, huella))


def caminos(proy, base_dir):
    """Carpetas de programas del proyecto que van al PATH."""
    salida = []
    for d in dict.fromkeys([proy.subcarpeta, "."]):
        for b in (".venv/bin", "venv/bin", "node_modules/.bin"):
            salida.append(os.path.normpath(os.path.join(base_dir, d, b)))
    return salida
