"""Llevar el proyecto a la otra PC, dejarle las dependencias listas y traer resultados.

En la otra PC todo va a ~/.enjambre/proyectos/<proyecto>/cN. Nunca se escribe en las
carpetas de proyectos que esa PC ya tenga.
"""
import hashlib
import os
import re
import shlex
import subprocess
import time

from .config import Error
from .red import insistir, ssh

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
        r = subprocess.run(orden, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        texto = r.stderr.decode("utf-8", "replace").strip()
        if time.monotonic() - inicio > 20:
            final["avance"] = time.monotonic() - 15     # estuvo copiando hasta hace poco
        if r.returncode in (10, 12, 30, 35, 255):
            lineas = [x for x in texto.splitlines() if not x.startswith("rsync")] or texto.splitlines()
            return "se cortó la copia: " + (lineas or ["sin detalle"])[-1][:200]
        final["r"] = r.returncode, r.stdout.decode("utf-8", "replace"), texto
        return None
    empezo = time.monotonic()
    if not insistir(pc, intento, cortar, avisar, lambda: final.get("avance", empezo)):
        raise Cortada
    return final["r"]


def llevar(pc, proy, n, cortar=None, avisar=None):
    destino = carpeta(proy, n)
    codigo, salida, error = _rsync(pc, [
        "--delete", "--stats", "--rsync-path=mkdir -p %s && rsync" % shlex.quote(destino),
        *filtros(proy), "%s/" % proy.raiz, "%s:%s/" % (pc.ssh, destino)], cortar, avisar)
    if codigo not in (0, 24):       # 24: un archivo se borró mientras copiaba
        raise Error("No pude copiar el proyecto a %s: %s" % (pc.nombre, error[-400:]))
    m = re.search(r"Total transferred file size: ([\d.,]+)", salida)
    return int(re.sub(r"\D", "", m.group(1))) if m else 0


def ruta_valida(ruta):
    if not re.fullmatch(r"[\w./*?@+=,#\[\] -]+", ruta) or ruta.startswith(("/", "-")) \
            or ".." in ruta.split("/"):
        raise Error("«%s» no sirve para traer: tiene que ser una ruta dentro del proyecto." % ruta)
    return ruta.rstrip("/")


def traer(pc, proy, n, rutas, destino=None, cortar=None, avisar=None):
    """Trae rutas del proyecto. Nunca borra acá. Devuelve las que no estaban."""
    faltan = []
    for ruta in map(ruta_valida, rutas):
        madre = os.path.dirname(ruta)
        aca = (destino or proy.raiz) / madre
        aca.mkdir(parents=True, exist_ok=True)
        codigo, _, error = _rsync(pc, ["%s:%s/%s" % (pc.ssh, carpeta(proy, n), ruta), "%s/" % aca],
                                  cortar, avisar)
        if codigo == 23 and "No such file" in error:
            faltan.append(ruta)
        elif codigo not in (0, 24):
            raise Error("No pude traer «%s» de %s: %s" % (ruta, pc.nombre, error[-400:]))
    return faltan


def preparacion(proy):
    """(comando, huella) para instalar dependencias. La huella evita repetirlo."""
    propio = proy.opciones.get("preparar", "").strip()
    if propio.lower() in ("no", "nada"):
        return None, None
    pasos, archivos = [], []
    carpetas = [proy.raiz] + sorted(d for d in proy.raiz.iterdir()
                                    if d.is_dir() and not d.is_symlink() and d.name not in NUNCA
                                    and not d.name.startswith("."))[:40]
    for d in carpetas:
        rel = os.path.relpath(d, proy.raiz)
        aca = []

        def hay(nombre):
            if (d / nombre).is_file():
                archivos.append(d / nombre)
                return True
            return False
        if hay("package-lock.json") or hay("npm-shrinkwrap.json"):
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
    h = hashlib.sha256("\n".join(pasos).encode())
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
