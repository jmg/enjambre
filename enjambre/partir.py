"""Un trabajo grande en partes, cada una en la PC que tenga lugar."""
import hashlib
import inspect
import json
import math
import os
import re
import shlex
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import base, red, reparto
from .config import Error, pcs, sin_control
from .copia import NUNCA
from .ejecutar import Ejecutor, Grupo

A_LA_VEZ = 24
MUCHAS = 5000
GUARDAR = 1 << 20       # lo último de cada parte, para mostrarlo si falla
LINEA = 1 << 17         # una línea más larga se muestra en pedazos


def rellenar(comando, **valores):
    """Reemplaza {}, {parte}, {partes}, {desde}, {hasta}. Las demás llaves quedan igual."""
    for clave, valor in valores.items():
        comando = comando.replace("{%s}" % ("" if clave == "valor" else clave), str(valor))
    return comando


def citar(texto):
    """Como shlex.quote, y además sirve para nombres de archivo que no son UTF-8."""
    crudo = os.fsencode(texto)
    try:
        crudo.decode("utf-8")
        return shlex.quote(texto)
    except UnicodeDecodeError:
        return "$'%s'" % "".join(chr(b) if 32 <= b < 127 and b not in b"\\'" else "\\%03o" % b for b in crudo)


def legible(texto):
    return sin_control(os.fsencode(texto).decode("utf-8", "replace").replace("\n", " "))


def entre_comillas(plantilla):
    """¿Hay un {} dentro de comillas? Ahí las que pone citar() las cierran, y el valor se ejecuta."""
    abierta, i = None, 0
    while i < len(plantilla):
        if abierta and plantilla.startswith("{}", i):
            return True
        c = plantilla[i]
        if c == "\\" and abierta != "'":
            i += 1
        elif c == abierta:
            abierta = None
        elif c in "'\"" and not abierta:
            abierta = c
        i += 1
    return False


def rango(texto, bloque):
    m = re.fullmatch(r"(\d+)-(\d+)", texto.strip())
    if not m or int(m.group(1)) > int(m.group(2)):
        raise Error("El rango «%s» no sirve. Ejemplo: 1-250." % texto)
    a, b = int(m.group(1)), int(m.group(2))
    return [(i, min(b, i + bloque - 1)) for i in range(a, b + 1, bloque)]


def pcs_utiles(pedido, avisar):
    """Cuántas PCs contestan y podrían con el pedido."""
    buenas, errores = red.medidas(pcs())
    for x in errores.items():
        avisar("sin contar %s: %s" % x)
    n = sum(1 for p in reparto.permitidas(pedido, pcs()) if p.nombre in buenas
            and not reparto.imposible(pedido, reparto.capacidad(p, buenas[p.nombre], [])))
    return max(1, n)


# ------------------------------------------------------------------ tests

def _archivos(raiz, patron):
    salida, pila = [], [raiz]
    while pila:
        for x in sorted(pila.pop().iterdir()):
            if x.is_symlink():
                continue
            if x.is_dir():
                if x.name not in NUNCA and not x.name.startswith(".") and os.access(x, os.R_OK | os.X_OK):
                    pila.append(x)
            elif re.search(patron, x.name):
                salida.append(x)
    return sorted(salida)


NINGUNO = "Esta parte no corrió ningún test"


def huella(semilla, ruta):
    return int.from_bytes(hashlib.sha256(b"%d %s" % (semilla, os.fsencode(ruta))).digest()[:2], "big")


# pytest junta los tests como siempre (testpaths, python_files, doctests) y cada parte deja los suyos. De quién es
# un archivo sale solo de su ruta: si una PC junta menos que otra, igual no queda ninguno sin correr.
PYTEST = """import atexit, bisect, functools, hashlib, os, re, sys
import pytest

%s
parte, semilla, *cortes = map(int, os.environ["ENJAMBRE_PARTE"].split(","))
aca = os.getcwd()

@functools.lru_cache(None)
def mio(ruta):
    ruta = re.split("(?:site|dist)-packages/", os.path.relpath(ruta, aca))[-1]
    return bisect.bisect_left(cortes, huella(semilla, ruta)) == parte

def pide(ruta):        # depends(request, [...], scope="session"), adentro de un test
    with open(ruta, "rb") as f:
        return re.search(rb'''depends[(]([^()]|[(][^()]*[)])*["'](session|package)["']''', f.read())

@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    if any(m.kwargs.get("scope") in ("session", "package") for x in items for m in x.iter_markers("dependency")) or (
            "pytest_dependency" in sys.modules and any(pide(x) for x in {str(getattr(x, "path", None) or x.fspath) for x in items} if os.path.isfile(x))):
        raise pytest.UsageError("hay tests que dependen de los de otro archivo (dependency, scope). Usa --partes 1")
    mios, ajenos = [], []
    for x in items:
        (mios if mio(str(getattr(x, "path", None) or x.fspath)) else ajenos).append(x)
    items[:] = mios
    if ajenos:
        config.hook.pytest_deselected(items=ajenos)

@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    if exitstatus == 5 and not hasattr(session.config, "workerinput"):
        session.exitstatus = 0
        atexit.register(print, "%s")
""" % (inspect.getsource(huella), NINGUNO)
CON_PYTEST = ("d=$(mktemp -d) && trap 'rm -rf \"$d\"' EXIT && printf %%s %s > \"$d/enjambre_parte.py\" || exit\n"
              'export PYTHONPATH="$d${PYTHONPATH:+:$PYTHONPATH}"\n' % shlex.quote(PYTEST))


def cortes(archivos, partes):
    """[(ruta, peso)] a [semilla, *dónde cortar la lista ordenada por huella()]. Prueba varias semillas y se queda con
    la que deja más liviana a la parte más pesada."""
    total, mejor = sum(p for _, p in archivos), None
    for semilla in range(1 + 5000 // len(archivos)):
        orden, salida, cargas = sorted((huella(semilla, a), p) for a, p in archivos), [], [0]
        for i, (h, peso) in enumerate(orden, 1):
            cargas[-1] += peso
            faltan = partes - 1 - len(salida)
            if faltan and (sum(cargas) * partes >= total * len(cargas) or len(orden) - i <= faltan):
                salida.append(h)
                cargas.append(0)
        if mejor is None or max(cargas) < mejor[0]:
            mejor = max(cargas), [semilla, *salida]
    return mejor[1]


def _dice(carpeta, patron, *nombres):
    return any(re.search(patron, x.read_text("utf-8", "replace")) for n in nombres for x in carpeta.glob(n) if x.is_file())


PY = "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"


def sin_minimo(nombre, carpeta, comando):
    """Saca el mínimo de cobertura, que solo se puede medir en la corrida entera: cada parte cubre lo suyo."""
    if nombre == "pytest":
        con = " --cov" in comando or _dice(carpeta, r"addopts\s*=(.|\n(?![\w\[]))*?--cov", *PY)
        return comando + " --cov-fail-under=0" if con and _dice(carpeta, "cov-fail-under|fail_under", *PY, ".coveragerc") else comando
    js = "package.json", nombre + ".config.*", "vite.config.*"
    if "coverage" in comando or _dice(carpeta, r"(collectCoverage|enabled)\W+true", *js):
        comando = re.sub(r"""\s--(coverageThreshold|coverage\.thresholds\.[\w.]+|test-coverage-\w+)[= ]('[^']*'|"[^"]*"|\S+)""", "", comando)
        if nombre == "jest" and _dice(carpeta, "coverageThreshold", *js):
            comando += " --coverageThreshold='{}'"
        if nombre == "vitest" and _dice(carpeta, r"\bthresholds\b", *js):
            comando += " --coverage.thresholds.100=false" + "".join(
                " --coverage.thresholds.%s=0" % x for x in ("lines", "functions", "statements", "branches"))
    return comando


def detectar_tests(carpeta):
    """(nombre, comando con {parte}/{partes} o None, comando entero, archivos de test)."""
    js = r"\.(test|spec)\.[cm]?[jt]sx?$|^test[-_.].*\.[cm]?js$|^test\.[cm]?js$"
    if (carpeta / "package.json").exists():
        try:
            datos = json.loads((carpeta / "package.json").read_text("utf-8"))
        except ValueError as e:
            raise Error("package.json no se puede leer: %s" % e)
        guiones = datos.get("scripts") or {}
        # El echo es para sin_tests(): lo que diga el pretest no es de estos tests.
        s, previo = guiones.get("test", "").strip(), "npm run pretest && echo '[enjambre] corriendo los tests' && " if guiones.get("pretest") else ""
        if s and "no test specified" not in s:
            n = _archivos(carpeta, js)
            simple = not re.search(r"&&|\|\||[;|><`]|\$\(", s) and not guiones.get("posttest")
            v = re.search(r"(^|\s)vitest(\s.*|$)", s)
            if simple and v:
                # Repetida, vitest no la acepta; y con --watch no termina.
                resto = re.sub(r"\s(--passWithNoTests|--watch|-w)([= ](true|false))?(?=\s|$)", "", v.group(2))
                if not re.search(r"\s(run|related)(\s|$)", resto):       # puede ir después de las opciones
                    resto = " run" + re.sub(r"^\s+(watch|dev)(?=\s|$)", "", resto)
                s = s[:v.start(2)] + resto
                return "vitest", previo + s + " --passWithNoTests --shard={parte}/{partes}", previo + s, n
            if simple and re.search(r"(^|\s)jest(\s|$)", s):
                s = re.sub(r"\s--watch(All)?([= ](true|false))?(?=\s|$)", "", s)
                v = re.match(r"\D*(\d+)", str({**datos.get("dependencies", {}), **datos.get("devDependencies", {})}.get("jest")))
                if v and int(v.group(1)) < 28:      # no conoce --shard, no avisa, y cada parte los corre todos
                    return "jest", None, previo + s, n
                return "jest", previo + s + " --passWithNoTests --shard={parte}/{partes}", previo + s, n
            if simple and re.search(r"(^|\s)playwright test(\s|$)", s):
                return "playwright", previo + s + " --pass-with-no-tests --shard={parte}/{partes}", previo + s, n
            if simple and re.search(r"(^|\s)node\s(.*\s)?--test(\s|$)", s):
                return "node --test", previo + re.sub(
                    r"(^|\s)node\s", r"\1node --test-shard={parte}/{partes} ", s, count=1), previo + s, n
            # Create React App se queda mirando los cambios, salvo con CI.
            cra = any(re.search(r"\b(react-scripts|craco|react-app-rewired)\s+test\b", str(x)) for x in guiones.values())
            return "npm test", None, "CI=true npm test --" if cra else "npm test --", n
    if (carpeta / "go.mod").exists():
        paquetes = {a.parent for a in _archivos(carpeta, r"_test\.go$")}
        return "go test", ("l=$(go list ./...) || exit 1; p=$(echo \"$l\" | awk 'NR % {partes} == {parte} - 1'); "
                           "[ -z \"$p\" ] && echo '" + NINGUNO + "' || go test $p"), "go test ./...", sorted(paquetes)
    if (carpeta / "Cargo.toml").exists():
        return "cargo test", None, "cargo test", []
    py = _archivos(carpeta, r"(?<!conf)test.*\.py$")      # solo para saber cuántas partes: cuáles son lo dice pytest
    if any(re.search(r"^test_|_test\.py$", x.name) for x in py) or _dice(carpeta, r"\[(tool:)?pytest\]|\[tool\.pytest", *PY):
        return "pytest", "ENJAMBRE_PARTE={parte} python3 -m pytest -p enjambre_parte", "python3 -m pytest", py
    raise Error("No encontré cómo se corren los tests de %s. Usá: enjambre correr \"tu comando\"." % carpeta)


# Repetir solo los que fallaron: {con qué: (el filtro que sí anda, las opciones que no)}
DE_ANTES = {"pytest": ("-k", "--lf", "--last-failed", "--sw", "--stepwise"), "jest": ("-t", "-f", "--onlyFailures"),
            "playwright": ("-g", "--last-failed")}


def partes_de_tests(carpeta, partes, extra, util, avisar=lambda texto: None):
    """(nombre, [comandos]). Un solo comando si no conviene o no se puede partir."""
    nombre, molde, entero, archivos = detectar_tests(carpeta)
    filtro, *malas = DE_ANTES.get(nombre, ("",))
    malas = [x for x in extra if x in malas]
    if malas:
        raise Error("Con %s repartido no va %s: lo que falló antes queda anotado en la PC donde corrió cada uno. "
                    "Usá %s, o nombrá los archivos." % (nombre, " ".join(malas), filtro))
    extra = "".join(" " + shlex.quote(x) for x in extra)
    partes = min(partes or (util * 2 if util > 1 else 1), max(1, len(archivos)))
    if molde is None or partes < 2:
        return nombre, [(entero + extra) if extra or not entero.endswith(" --") else entero[:-3]]
    molde, con_minimo = sin_minimo(nombre, carpeta, molde + extra), molde + extra
    if molde != con_minimo:
        avisar("el mínimo de cobertura no se controla: cada parte cubre solo lo suyo. Con --partes 1, sí")
    if nombre == "pytest":
        donde = "".join(",%d" % x for x in cortes([(str(a.relative_to(carpeta)), a.stat().st_size + 1) for a in archivos], partes))
        return nombre, [molde.replace("{parte}", str(i) + donde, 1) for i in range(partes)]
    return nombre, [rellenar(molde, parte=i, partes=partes) for i in range(1, partes + 1)]


# ------------------------------------------------------------------ correr un grupo

def correr_grupo(proy, partes, opciones, *, cpus, memoria, gpu, prioridad, todo=False, frenar=False,
                 separar=None, cancelar=None, decir=print, tests=None):
    """partes: [(etiqueta, comando)]. Devuelve el código: 0 si todas salieron bien. `tests`: con qué corren, si son tests."""
    if len(partes) > MUCHAS:
        raise Error("Son %d partes, y el máximo es %d. Juntá varias en cada una (con --rango: --bloque)." % (
            len(partes), MUCHAS))
    grupo, inicio, candado = Grupo(proy), time.time(), threading.Lock()
    cancelar = cancelar or threading.Event()
    nombre_grupo = "g%x" % time.time_ns()
    ancho = max(len(e) for e, _ in partes)
    tareas = []
    with base.abrir(True) as con:       # todas de una vez: pueden ser miles
        for i, (etiqueta, comando) in enumerate(partes, 1):
            o = dict(opciones)
            if o.get("traer"):
                o["traer"] = [rellenar(r, parte=i, partes=len(partes)) for r in o["traer"]]
                if separar:
                    o["traer_a"] = "enjambre-resultados/%s/parte-%d" % (separar, i)
            tareas.append((base.crear(comando, proy, etiqueta=etiqueta, grupo=nombre_grupo, cpus=cpus, memoria=memoria,
                                      gpu=gpu, prioridad=prioridad, opciones=o, con=con), etiqueta))
    terminadas = []

    def una(par):
        id_, etiqueta = par
        guardado, resto = bytearray(), {"o": b"", "e": b""}

        def mostrar(canal, datos):
            if not todo:
                guardado.extend(datos)
                if len(guardado) > 2 * GUARDAR:
                    del guardado[:-GUARDAR]
                return
            *lineas, resto[canal] = (resto[canal] + datos).split(b"\n")
            if len(resto[canal]) > LINEA:
                lineas.append(resto[canal])
                resto[canal] = b""
            with candado:
                for x in lineas:
                    decir("%s | %s" % (etiqueta.ljust(ancho), x.decode("utf-8", "replace")))

        def avisar(texto):
            if not texto.startswith(("copiado", "copiando", "corriendo", "esperando")):
                with candado:
                    decir("%s · %s" % (etiqueta.ljust(ancho), sin_control(texto)))
        e = Ejecutor(id_, proy, grupo, mostrar, avisar)
        e.cancelar = cancelar
        codigo = e.correr()
        t = base.tarea(id_)
        with candado:
            terminadas.append((id_, codigo))
            for x in resto.values():
                if x:
                    decir("%s | %s" % (etiqueta.ljust(ancho), x.decode("utf-8", "replace")))
            decir("%s %s  %s en %s, %.1f s   (%d de %d)" % (
                "✓" if codigo == 0 else "✗", etiqueta.ljust(ancho),
                "bien" if codigo == 0 else "cancelada" if t["estado"] == "cancelada" else "falló (código %s)" % codigo,
                t["pc"] or "-", (t["termino"] or 0) - (t["empezo"] or t["termino"] or 0),
                len(terminadas), len(partes)))
            if codigo and t["estado"] != "cancelada" and not todo:
                texto = guardado.decode("utf-8", "replace").rstrip().splitlines()
                if len(texto) > 80:
                    decir("    ... (completo: enjambre ver %d)" % id_)
                for x in texto[-80:]:
                    decir("    " + x)
        if codigo and frenar:
            cancelar.set()
        return codigo

    try:
        def cuidada(par):
            try:
                return una(par)
            except BaseException:
                cancelar.set()          # por ejemplo, cerraron la salida: que terminen todas
                raise
        with ThreadPoolExecutor(min(A_LA_VEZ, len(tareas))) as hilos:
            codigos = list(hilos.map(cuidada, tareas))
    finally:
        grupo.soltar()
        for id_, _ in tareas:           # las que no llegaron a empezar
            if base.tarea(id_)["estado"] == "espera":
                base.poner(id_, estado="cancelada", termino=time.time())
    if tests and not any(codigos) and all(sin_tests(tests, base.registro(i)) for i, _ in tareas):
        decir("✗ No corrió ningún test. ¿El filtro no coincide con nada, o falta algo que no se copia, como .git?")
        return 1
    filas = [base.tarea(i) for i, _ in tareas]
    por_pc = {}
    for f in filas:
        if f["pc"]:
            por_pc[f["pc"]] = por_pc.get(f["pc"], 0) + 1
    decir("%s %d de %d partes bien en %.1f s · %s" % (
        "✓" if not any(codigos) else "✗", sum(c == 0 for c in codigos), len(codigos), time.time() - inicio,
        ", ".join("%s: %d" % x for x in sorted(por_pc.items()))))
    # 130 es una que se cortó por la falla de otra: vale el código de esa.
    return next((c for c in codigos if c not in (0, 130)), 130 if any(codigos) else 0)


SIN_TESTS = r"^(\W|ℹ)*(tests 0|No test( file)?s found.*|%s|.*\[no test(s to run| files)\])$" % NINGUNO
CON_TESTS = r"^(\W|ℹ)*tests [1-9]|^ok +\t(?!.*\[no tests to run\]$)"


def sin_tests(nombre, registro):
    """¿Dice esa parte que no corrió ninguno? En un «npm test» cualquiera no se puede saber."""
    with open(registro, "rb") as f:
        f.seek(max(0, os.fstat(f.fileno()).st_size - (1 << 16)))
        texto = re.split(r"^\[enjambre\] corriendo .*", f.read().decode("utf-8", "replace"), flags=re.M)[-1]  # sin la instalación
    texto = re.sub(r"\x1b\[[\d;]*m|^\[enjambre\] .*|^.*\binject(ed|ing) env \(.*", "", texto, flags=re.M)
    if nombre == "playwright":          # no dice nada
        return not texto.strip()
    return nombre not in ("npm test", "cargo test") and bool(
        re.search(SIN_TESTS, texto, re.M)) and not re.search(CON_TESTS, texto, re.M)


def bloque_por_defecto(total, util):
    return max(1, math.ceil(total / (util * 4)))


def salida_segura(texto):
    sys.stdout.buffer.write(texto.encode("utf-8", "replace") + b"\n")
    sys.stdout.flush()
