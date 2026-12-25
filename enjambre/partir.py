"""Un trabajo grande en partes, cada una en la PC que tenga lugar."""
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


def repartir_por_peso(archivos, partes):
    """Grupos de tamaño parecido, por el peso en bytes de cada archivo."""
    grupos = [[0, []] for _ in range(partes)]
    for a in sorted(archivos, key=lambda x: (-x.stat().st_size, str(x))):
        g = min(grupos, key=lambda x: x[0])
        g[0] += a.stat().st_size + 1
        g[1].append(a)
    return [sorted(g[1]) for g in grupos if g[1]]


def detectar_tests(carpeta):
    """(nombre, comando con {parte}/{partes} o None, comando entero, archivos de test)."""
    js = r"\.(test|spec)\.[cm]?[jt]sx?$|^test[-_.].*\.[cm]?js$|^test\.[cm]?js$"
    if (carpeta / "package.json").exists():
        try:
            datos = json.loads((carpeta / "package.json").read_text("utf-8"))
        except ValueError as e:
            raise Error("package.json no se puede leer: %s" % e)
        guiones = datos.get("scripts") or {}
        s, previo = guiones.get("test", "").strip(), "npm run pretest && " if guiones.get("pretest") else ""
        if s and "no test specified" not in s:
            n = _archivos(carpeta, js)
            simple = not re.search(r"&&|\|\||[;|><`]|\$\(", s) and not guiones.get("posttest")
            if simple and re.search(r"(^|\s)vitest(\s|$)", s):
                if not re.search(r"vitest\s+(run|related)", s):
                    s = re.sub(r"(^|\s)vitest(\s+watch)?(?=\s|$)", r"\1vitest run", s, count=1)
                return "vitest", previo + s + " --passWithNoTests --shard={parte}/{partes}", previo + s, n
            if simple and re.search(r"(^|\s)jest(\s|$)", s):
                s = re.sub(r"\s--watch(All)?(?=\s|$)", "", s)
                return "jest", previo + s + " --passWithNoTests --shard={parte}/{partes}", previo + s, n
            if simple and re.search(r"(^|\s)playwright test(\s|$)", s):
                return "playwright", previo + s + " --pass-with-no-tests --shard={parte}/{partes}", previo + s, n
            if simple and re.search(r"(^|\s)node\s(.*\s)?--test(\s|$)", s):
                return "node --test", previo + re.sub(
                    r"(^|\s)node\s", r"\1node --test-shard={parte}/{partes} ", s, count=1), previo + s, n
            return "npm test", None, "npm test --", n
    if (carpeta / "go.mod").exists():
        paquetes = {a.parent for a in _archivos(carpeta, r"_test\.go$")}
        return "go test", ("l=$(go list ./...) || exit 1; p=$(echo \"$l\" | awk 'NR % {partes} == {parte} - 1'); "
                           "[ -z \"$p\" ] || go test $p"), "go test ./...", sorted(paquetes)
    if (carpeta / "Cargo.toml").exists():
        return "cargo test", None, "cargo test", []
    py = _archivos(carpeta, r"^test_.*\.py$|_test\.py$")
    if py:
        return "pytest", "pytest", "python3 -m pytest", py
    raise Error("No encontré cómo se corren los tests de %s. Usá: enjambre correr \"tu comando\"." % carpeta)


def partes_de_tests(carpeta, partes, extra, util):
    """(nombre, [comandos]). Un solo comando si no conviene o no se puede partir."""
    nombre, molde, entero, archivos = detectar_tests(carpeta)
    extra = "".join(" " + shlex.quote(x) for x in extra)
    partes = min(partes or (util * 2 if util > 1 else 1), max(1, len(archivos)))
    if molde is None or partes < 2:
        return nombre, [(entero + extra) if extra or not entero.endswith(" --") else entero[:-3]]
    if nombre == "pytest":
        return nombre, [entero + " " + " ".join(citar(str(a.relative_to(carpeta))) for a in g) + extra
                        for g in repartir_por_peso(archivos, partes)]
    return nombre, [rellenar(molde, parte=i, partes=partes) + extra for i in range(1, partes + 1)]


# ------------------------------------------------------------------ correr un grupo

def correr_grupo(proy, partes, opciones, *, cpus, memoria, gpu, prioridad, todo=False, frenar=False,
                 separar=None, cancelar=None, decir=print):
    """partes: [(etiqueta, comando)]. Devuelve el código: 0 si todas salieron bien."""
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
        guardado, resto = [], {"o": b"", "e": b""}

        def mostrar(canal, datos):
            if not todo:
                guardado.append(datos)
                while len(guardado) > 1 and sum(map(len, guardado[1:])) > GUARDAR:
                    del guardado[0]
                return
            *lineas, resto[canal] = (resto[canal] + datos).split(b"\n")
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
                texto = b"".join(guardado).decode("utf-8", "replace").rstrip().splitlines()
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
    filas = [base.tarea(i) for i, _ in tareas]
    por_pc = {}
    for f in filas:
        if f["pc"]:
            por_pc[f["pc"]] = por_pc.get(f["pc"], 0) + 1
    decir("%s %d de %d partes bien en %.1f s · %s" % (
        "✓" if not any(codigos) else "✗", sum(c == 0 for c in codigos), len(codigos), time.time() - inicio,
        ", ".join("%s: %d" % x for x in sorted(por_pc.items()))))
    return next((c for c in codigos if c), 0)


def bloque_por_defecto(total, util):
    return max(1, math.ceil(total / (util * 4)))


def salida_segura(texto):
    sys.stdout.buffer.write(texto.encode("utf-8", "replace") + b"\n")
    sys.stdout.flush()
