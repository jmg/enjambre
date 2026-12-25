"""El comando `enjambre`."""
import argparse
import errno
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import VERSION, base, config, copia, partir, red, reparto
from .config import Error
from .ejecutar import Ejecutor, desde_base

AYUDA = """Reparte trabajo entre tus PCs.

  enjambre estado                         cómo está cada PC
  enjambre correr "npm run build"         lo corre en la más libre
  enjambre tests                          reparte los tests del proyecto
  enjambre partir "cmd {}" --valores a,b  una parte por valor
  enjambre blender x.blend --cuadros 1-250
  enjambre encolar "cmd"                  lo deja en la cola y vuelve
  enjambre cola | ver N | cancelar N
  enjambre datos PC:/ruta                 esa carpeta, compartida: se ve en ~/datos
  enjambre ia MODELO                      un modelo de IA en tus PCs, con chat y API
  enjambre panel                          panel en el navegador
  enjambre pc agregar NOMBRE              suma una PC (por SSH)
"""


def segundos(texto):
    m = re.fullmatch(r"(\d+)\s*([smh]?)", texto.strip())
    if not m:
        raise Error("No entiendo el tiempo «%s». Ejemplos: 90s, 10m, 2h." % texto)
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


def avisar(texto):
    color = sys.stderr.isatty()
    print(("\033[2m▸ %s\033[0m" if color else "▸ %s") % config.sin_control(texto), file=sys.stderr, flush=True)


def _puerto(texto):
    m = re.fullmatch(r"(\d+)(?::(\d+))?", texto)
    par = (int(m.group(1)), int(m.group(2) or m.group(1))) if m else (0, 0)
    if not all(0 < x < 65536 for x in par):
        raise Error("El puerto «%s» no sirve. Ejemplos: 3000, 8080:3000." % texto)
    return par


def recursos(a, proy):
    """Opciones de la línea de comandos; lo que falta sale de .enjambre.ini."""
    p = proy.opciones
    gpu = a.gpu if a.gpu is not None else (p.get("gpu", "no").strip() or "no")
    con_gpu = str(gpu).lower() not in ("no", "0", "false")
    traer = [x.strip() for t in (a.traer or [p.get("traer", "")]) for x in t.split(",") if x.strip()]
    for t in traer:
        copia.ruta_valida(re.sub(r"\{partes?\}", "x", t))
    if a.traer and proy.subcarpeta != ".":      # lo que se escribe a mano es desde donde uno está
        traer = [os.path.join(proy.subcarpeta, t) for t in traer]
    for t in traer:                             # mejor ahora que después de una hora de trabajo
        copia.adentro(proy, proy.raiz, t)
    limite = a.limite or p.get("limite")
    if a.en:
        config.buscar_pc(a.en)
    try:
        cpus = int(p.get("cpus", 4) if a.cpus is None else a.cpus)
    except ValueError:
        raise Error("«cpus» tiene que ser un número.")
    if cpus < 1:
        raise Error("«cpus» tiene que ser 1 o más.")
    datos = "escribir" if a.datos_escribir else "leer" if a.datos else p.get("datos", "no").strip()
    if datos not in ("no", "leer", "escribir"):
        raise Error("«datos» en %s puede ser leer, escribir o no." % config.ARCHIVO_PROYECTO)
    if datos != "no":
        del_disco = config.disco()
        porque = a.en and reparto.sin_datos({"datos": datos}, config.buscar_pc(a.en))
        if porque:
            raise Error("%s %s. El disco está en %s." % (a.en, porque, del_disco.nombre))
        if datos == "escribir" and not del_disco.activa:
            raise Error("%s tiene el disco y está en pausa: enjambre pc activar %s" % ((del_disco.nombre,) * 2))
    opciones = {"en": a.en, "traer": traer, "limite": segundos(limite) if limite else None,
                "preparar": not a.sin_preparar, "reintentos": 0 if a.una_vez or datos == "escribir" else 2,
                "datos": datos if datos != "no" else None,
                "gpu_memoria": config.megas(gpu) if con_gpu and re.match(r"\d", str(gpu)) else 0}
    return dict(cpus=cpus, memoria=config.megas(a.memoria or p.get("memoria", "2G")), gpu=con_gpu,
                prioridad=a.prioridad), opciones


def comando_de(partes, que="correr"):
    if partes and partes[0] == "--":
        partes = partes[1:]
    else:           # sin comillas, o de una palabra, lo que sigue es del comando. Estas no se pueden perder callado
        for x in partes[1:]:
            if x in ("--datos", "--datos-escribir", "--una-vez"):
                juntas = " ".join(shlex.quote(p) if re.search(r"\s", p) else p for p in partes if p != x)
                raise Error("%s va antes del comando: enjambre %s %s %s\nSi es una opción del comando, poné -- adelante: -- %s"
                            % (x, que, x, shlex.quote(juntas), shlex.join(partes)))
    if not "".join(partes).strip():
        raise Error("Falta el comando.")
    return partes[0] if len(partes) == 1 else shlex.join(partes)


def al_cortar(evento):
    """El primer Ctrl-C corta prolijo en la otra PC; el segundo sale ya."""
    def manejar(*_):
        if evento.is_set():
            raise KeyboardInterrupt
        evento.set()
        try:
            avisar("cortando...")
        except OSError:         # cerraron la terminal
            pass
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, manejar)


def va_a_otra(a):
    """¿Puede correr en otra PC? A la de --en va aunque esté en pausa: la espera."""
    return any(not p.local and p.nombre == (a.en or p.nombre) for p in config.pcs(todas=bool(a.en)))


def avisar_claves(a, proy):
    faltan = va_a_otra(a) and copia.claves_sin_copiar(proy)
    if faltan:
        avisar("no copio %s (claves). Si hace falta: incluir = .env en %s"
               % (", ".join(faltan[:4]) + (" y %d más" % (len(faltan) - 4) if faltan[4:] else ""), config.ARCHIVO_PROYECTO))


def salida_directa(canal, datos):
    f = sys.stdout if canal == "o" else sys.stderr
    f.buffer.write(datos)
    f.flush()


def hasta_que_cierren(evento):
    """salida_directa, pero si nadie lee más (| head) corta la tarea, como cualquier comando."""
    def mostrar(canal, datos):
        if evento.is_set():
            return
        try:
            salida_directa(canal, datos)
        except BrokenPipeError:
            evento.set()
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return mostrar


CON_VALOR = "--cpus", "--en", "--memoria", "--traer", "--limite", "--prioridad", "--raiz", "--puerto"


def gpu_sola(argv):
    """--gpu "python3 entrenar.py": lo que sigue no es cuánta memoria de video, es el comando."""
    argv, i = list(argv), 1
    while i < len(argv) and argv[i] != "--":
        if argv[i] == "--gpu" and not re.fullmatch(r"\d+([.,]\d+)?\s*[gGmM]?[bB]?|si|no", "".join(argv[i + 1:i + 2])):
            argv[i] = "--gpu=si"
        elif not argv[i].startswith("-") and argv[0] in ("correr", "encolar"):
            break               # de acá en adelante es del comando
        i += 2 if argv[i] in CON_VALOR else 1
    return argv


def opciones_atras(a):
    """enjambre correr "npm run build" --traer dist: con el comando entre comillas, lo que
    sigue son opciones. Sin comillas (enjambre correr make --traer x) es todo del comando."""
    if len(a.comando) > 1 and a.comando[0] != "--" and re.search(r"\s", a.comando[0]):
        antes = a.comando[0]
        resto = armar().parse_args([a.que, *a.comando[1:]])
        if resto.comando:
            raise Error("Sobra «%s» después del comando. Si es parte, va adentro de las comillas." % resto.comando[0])
        for nombre, valor in vars(resto).items():
            if nombre in ("traer", "puerto"):
                setattr(a, nombre, (getattr(a, nombre) or []) + (valor or []))
            elif valor is not None and valor is not False and (nombre != "prioridad" or valor):
                setattr(a, nombre, valor)
        a.comando = [antes]
    elif a.comando[:1] != ["--"]:       # "./build.sh" --traer dist: las comillas acá no llegan
        for x in a.comando[1:]:
            if x.split("=")[0] in CON_VALOR[1:] + ("--una-vez", "--sin-preparar", "--sin-copiar", "--vivo"):
                avisar("«%s» queda como parte del comando. Si es para enjambre, va antes: enjambre %s %s ... %s"
                       % (x, a.que, x, a.comando[0]))
                break


def puertos_libres(puertos):
    for aca, _ in puertos:
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", aca))
            except OSError as e:
                raise Error("No puedo usar el puerto %d de esta PC (%s). Con otro: --puerto %d:%d" % (
                    aca, "ya está en uso" if e.errno == errno.EADDRINUSE else e.strerror, aca + 1000, _))


def c_correr(a):
    opciones_atras(a)
    proy = config.proyecto(raiz=a.raiz, copiar=not a.sin_copiar)
    rec, op = recursos(a, proy)
    op["sin_copiar"] = a.sin_copiar
    op["puertos"] = [_puerto(x) for x in a.puerto or []]
    op["vivo"] = a.vivo
    if a.sin_copiar and not a.traer:
        op["traer"] = []                # el de .enjambre.ini
    if a.sin_copiar and (op["traer"] or a.vivo):
        raise Error("Con --sin-copiar no hay proyecto allá: sacá --traer y --vivo.")
    comando = comando_de(a.comando, a.que)
    puertos_libres(op["puertos"])
    if a.que == "encolar":
        id_ = base.crear(comando, proy, opciones=op, con_dueno=False, **rec)
        with open(base.registro(id_), "ab") as f:
            subprocess.Popen([sys.executable, str(Path(__file__).parents[1] / "bin/enjambre"), "_manejar", str(id_)], stdin=subprocess.DEVNULL,
                             stdout=f, stderr=f, start_new_session=True, cwd="/")
        print("Encolada: %d. Para verla: enjambre ver %d -f" % (id_, id_))
        return 0
    if not a.sin_copiar:
        avisar_claves(a, proy)
    e = Ejecutor(base.crear(comando, proy, opciones=op, **rec), proy, avisar=avisar)
    e.mostrar = hasta_que_cierren(e.cancelar)
    al_cortar(e.cancelar)
    codigo = e.correr()
    t = base.tarea(e.id)
    avisar("%s en %s, %.1f s, hasta %d MB (tarea %d)" % (
        "bien" if codigo == 0 else "terminó con código %d" % codigo, t["pc"] or "ninguna PC",
        t["termino"] - (t["empezo"] or t["termino"]), t["pico"], e.id))
    return codigo


def c_manejar(a):
    e = desde_base(a.id)
    al_cortar(e.cancelar)
    return e.correr()


def _grupo(a, proy, partes, rec, op, **kw):
    evento = threading.Event()
    al_cortar(evento)
    avisar_claves(a, proy)
    return partir.correr_grupo(proy, partes, op, cancelar=evento, todo=a.todo, frenar=a.frenar,
                               decir=partir.salida_segura, **rec, **kw)


def _pedido(rec, op):
    return {**rec, **op, "excluir": []}


def c_tests(a):
    proy = config.proyecto(raiz=a.raiz)
    rec, op = recursos(a, proy)
    op["una_por_pc"] = True       # los tests suelen usar puertos y bases fijas
    extra = a.extra[1:] if a.extra[:1] == ["--"] else a.extra
    carpeta = proy.raiz / proy.subcarpeta
    nombre, comandos = partir.partes_de_tests(carpeta, a.partes, extra, partir.pcs_utiles(_pedido(rec, op), avisar), avisar)
    n = len(comandos)
    if nombre == "pytest" and n > 1:
        op["inicio"] = partir.CON_PYTEST
    if nombre == "pytest" and va_a_otra(a) and not a.sin_preparar:
        con = [rel for rel, comando, _ in copia.preparacion(proy) if "/bin/pip install" in comando or rel == "preparar"]
        if con and not {".", "preparar", proy.subcarpeta} & set(con):
            avisar("en las otras PCs instalo solo las dependencias de Python de %s. Si falta pytest, corré enjambre tests desde ahí, "
                   "o poné cómo se instala en «preparar», en %s" % (", ".join(con), config.ARCHIVO_PROYECTO))
    print("Tests con %s: %s" % (nombre, "%d partes" % n if n > 1 else "una sola parte"), flush=True)
    return _grupo(a, proy, [("%d/%d" % (i, n), c) for i, c in enumerate(comandos, 1)], rec, op,
                  # con decimales: al repetir una parte se borra su carpeta, y no puede ser la de otro «enjambre tests»
                  separar=time.strftime("%Y%m%d-%H%M%S-") + "%06d" % (time.time_ns() // 1000 % 10 ** 6), tests=nombre)


def c_partir(a):
    proy = config.proyecto(raiz=a.raiz)
    rec, op = recursos(a, proy)
    op["una_por_pc"] = a.una_por_pc
    fuentes = [x for x in (a.valores, a.lista, a.archivos, a.rango, a.partes) if x]
    if len(fuentes) != 1:
        raise Error("Elegí una: --valores, --lista, --archivos, --rango o --partes.")
    if a.rango:
        d, h = partir.rango(a.rango, 10 ** 12)[0]
        if (a.bloque or 1) < 1 or (h - d + 1) / (a.bloque or 1) > partir.MUCHAS:
            raise Error("Son más de %d partes: juntá varias en cada una con --bloque." % partir.MUCHAS)
        bloques = partir.rango(a.rango, a.bloque or 1)
        partes = [("%d-%d" % b, partir.rellenar(a.plantilla, desde=b[0], hasta=b[1])) for b in bloques]
        marcas = ("{desde}", "{hasta}")
    elif a.partes:
        partes = [("%d/%d" % (i, a.partes), partir.rellenar(a.plantilla, parte=i, partes=a.partes))
                  for i in range(1, a.partes + 1)]
        marcas = ("{parte}",)
    else:
        if a.valores:
            valores = [v.strip() for v in a.valores.split(",") if v.strip()]
        elif a.lista:
            crudo = sys.stdin.buffer.read() if a.lista == "-" else Path(a.lista).read_bytes()
            if b"\0" in crudo:
                raise Error("--lista va con un valor por línea, y ahí hay bytes nulos. Con find: sin -print0.")
            valores = [v for v in re.split(r"\r?\n", os.fsdecode(crudo)) if v.strip()]
        else:
            aca = proy.raiz / proy.subcarpeta
            if ".." in a.archivos.split("/"):
                raise Error("--archivos busca de esta carpeta para adentro. Ejemplo: 'videos/*.mp4'.")
            try:
                valores = sorted(str(p.relative_to(aca)) for p in aca.glob(a.archivos))
            except (NotImplementedError, ValueError):
                raise Error("--archivos busca dentro del proyecto. Ejemplo: 'videos/*.mp4'.")
        if partir.entre_comillas(a.plantilla) and any(partir.citar(v) != v for v in valores):
            raise Error("Sacale las comillas a {}: enjambre ya las pone. Dentro de bash -c '...', va así: "
                        "bash -c '... \"$1\"' _ {}")
        nombres = [partir.legible(v) for v in valores]
        partes = [(x if len(x) < 31 else "…" + x[-29:], partir.rellenar(a.plantilla, valor=partir.citar(v)))
                  for x, v in zip(nombres, valores)]
        marcas = ("{}",)
    if not partes:
        raise Error("No hay nada para repartir.")
    if not any(m in a.plantilla for m in marcas):
        raise Error("El comando tiene que decir dónde va cada parte: %s." % " o ".join(marcas))
    return _grupo(a, proy, partes, rec, op)


def c_blender(a):
    blend = Path(a.archivo).resolve()
    if not blend.is_file():
        raise Error("No encuentro %s." % a.archivo)
    proy = config.proyecto(blend.parent, a.raiz)
    a.traer = (a.traer or []) + [str(Path(a.salida).parent)]
    rec, op = recursos(a, proy)
    if str(Path(a.salida).parent) == ".":
        raise Error("La salida tiene que ir en una carpeta. Ejemplo: --salida render/cuadro_####")
    total = sum(h - d + 1 for d, h in partir.rango(a.cuadros, 10 ** 9))
    if a.bloque is not None and a.bloque < 1:
        raise Error("--bloque tiene que ser 1 o más.")
    bloques = partir.rango(a.cuadros, a.bloque or partir.bloque_por_defecto(
        total, partir.pcs_utiles(_pedido(rec, op), avisar)))
    m = re.fullmatch(r"([\w./-]*?)(#*)", a.salida)
    if not m:
        raise Error("La salida solo puede tener letras, números, punto, guion, barra y # al final.")
    ancho = len(m.group(2)) or 4
    # Blender sale con 0 aunque falle un cuadro: se mira que esté cada uno.
    molde = ('mkdir -p {dir} && m=$(mktemp) && sleep 0.05 && blender -b {blend} -o "$PWD"/{salida} -s {a} -e {b} -a{gpu}'
             ' || exit 1; f=; for i in $(seq {a} {b}); do [ -n "$(find {dir} -name {base}"$(printf %0{ancho}d "$i").*" '
             '-newer "$m")" ] || f="$f $i"; done; rm -f "$m"; '
             '[ -z "$f" ] || {{ echo "Faltan los cuadros:$f" >&2; exit 1; }}')
    partes = [("%d-%d" % (d, h), molde.format(
        dir=Path(a.salida).parent, blend=shlex.quote(blend.name), base=Path(m.group(1)).name if not
        m.group(1).endswith("/") else "", ancho=ancho, salida=m.group(1) + "#" * ancho, a=d, b=h,
        gpu=" -- --cycles-device CUDA" if rec["gpu"] else "")) for d, h in bloques]
    print("%d cuadros en %d partes" % (total, len(partes)), flush=True)
    return _grupo(a, proy, partes, rec, op)


def _duracion(f):
    if not f["empezo"]:
        return ""
    s = (f["termino"] or time.time()) - f["empezo"]
    return "%.1f s" % s if s < 60 else "%d min %d s" % (s // 60, s % 60)


def tabla(filas):
    filas = [[config.sin_control(str(x)) for x in f] for f in filas]
    anchos = [max(len(str(f[i])) for f in filas) for i in range(len(filas[0]))]
    for f in filas:
        print("  ".join(str(x).ljust(w) for x, w in zip(f, anchos)).rstrip())


def c_cola(a):
    filas = base.lista(a.ultimas, vivas=not a.todas)
    if not filas:
        print("No hay nada corriendo ni esperando." if not a.todas else "Todavía no corrió nada.")
        return 0
    ancho = max(20, shutil.get_terminal_size((120, 20)).columns - 62)
    tabla([("N.º", "ESTADO", "PC", "PROYECTO", "TIEMPO", "COMANDO")] + [
        (f["id"], f["estado"] + (" (%s)" % f["codigo"] if f["estado"] == "fallo" else ""), f["pc"] or "-",
         Path(f["raiz"]).name[:20], _duracion(f),
         ((f["etiqueta"] + " · " if f["etiqueta"] else "") + f["comando"].replace("\n", " "))[:ancho]) for f in filas])
    return 0


def c_ver(a):
    t = base.tarea(a.id)
    avisar("tarea %d: %s · %s · %s · %s" % (a.id, t["estado"], t["pc"] or "sin PC", _duracion(t) or "sin empezar",
                                            t["comando"]))
    ruta = base.registro(a.id)
    pos = 0
    while True:
        viva = base.tarea(a.id)["estado"] in base.VIVAS
        if ruta.exists():
            with open(ruta, "rb") as f:
                f.seek(pos)
                for datos in iter(lambda: f.read(1 << 20), b""):
                    pos += len(datos)
                    salida_directa("o", datos)
        if not a.seguir or not viva:
            break
        with base.abrir() as con:
            base.limpiar_muertas(con)
        time.sleep(0.5)
    t = base.tarea(a.id)
    if t["nota"]:
        avisar(t["nota"])
    return (t["codigo"] or 0) if a.seguir else 0


def c_cancelar(a):
    for id_ in a.id:
        t = base.tarea(id_)
        ids = [f["id"] for f in base.lista(vivas=True) if f["grupo"] == t["grupo"]] if a.grupo else [id_]
        for i in ids:
            if base.tarea(i)["estado"] in base.VIVAS:
                base.poner(i, cortar=1)
                print("Cancelando la %d." % i)
            else:
                print("La %d ya había terminado." % i)
    return 0


def c_estado(a):
    from .panel import estado
    filas = [("PC", "TAREAS", "HILOS LIBRES", "CPU", "MEMORIA LIBRE", "GPU")]
    for p in estado()["pcs"]:
        if p["error"]:
            filas.append((p["nombre"], "-", "-", "-", "-", "no contesta: " + p["error"] if p["activa"] else "en pausa"))
        else:
            filas.append((p["nombre"], p["tareas"], "%d de %d" % (max(0, p["dar"] - p["reservadas"]), p["cpus"]),
                          "%d%%" % (p["uso"] * 100), "%.1f de %.1f GB" % (p["disponible"] / 1024, p["memoria"] / 1024),
                          ", ".join("%s %d%%, %.1f GB libres" % (g["nombre"].replace("NVIDIA GeForce ", ""), g["uso"],
                                                                 g["libre"] / 1024) for g in p["gpus"]) or "-"))
    tabla(filas)
    return 0


def c_datos(a):
    from . import datos
    if a.carpeta == "soltar":
        print(datos.soltar())
        return 0
    if a.carpeta:
        m = re.fullmatch(r"([^:/]+):(/[^\x00-\x1f]*)", a.carpeta)
        if not m:
            raise Error("Va la PC y la ruta completa de allá. Ejemplo: enjambre datos notebook:/datos")
        marque, (pc, libre, total) = datos.compartir(*m.groups(), a.solo_leer)
        if marque:
            print("Le dejé una marca a la carpeta, para no confundirla con otra: %s/.enjambre-datos" % m.group(2).rstrip("/"))
    elif a.solo_leer:
        raise Error("--solo-leer va con la carpeta. Ejemplo: enjambre datos notebook:/datos --solo-leer")
    else:
        pc, libre, total = datos.montar()
    print("%s de %s está en ~/datos%s. Quedan %.1f de %.1f GB." % (
        pc.datos, pc.nombre, ", solo para leer" if pc.datos_solo_leer else "", libre / 1e9, total / 1e9))
    if a.carpeta and os.path.dirname(pc.datos) == "/" and not os.path.lexists(pc.datos):
        print("Opcional, para que la ruta sea la misma en las dos: sudo ln -s ~/datos %s" % shlex.quote(pc.datos))
    return 0


def c_panel(a):
    from .panel import servir
    try:
        servir(a.puerto)
    except OSError as e:
        raise Error("No puedo usar el puerto %d de esta PC (%s). Con otro: enjambre panel --puerto %d" % (
            a.puerto, "ya está en uso: ¿hay otro panel abierto?" if e.errno == errno.EADDRINUSE else e.strerror, a.puerto + 1))
    return 0


def c_ia(a):
    from . import ia
    i = a.modelo.index("--") if "--" in a.modelo else len(a.modelo)
    if not i:
        return ia.listar()
    despues = armar().parse_args(["ia", *a.modelo[1:i]])        # las opciones van antes o después del modelo
    if despues.modelo:
        raise Error("Sobra «%s». Lo que es para llama-server va al final, después de --." % despues.modelo[0])
    for nombre in ("en", "puerto", "cpus", "memoria"):
        if getattr(despues, nombre) is not None:
            setattr(a, nombre, getattr(despues, nombre))
    if a.cpus is not None and a.cpus < 1:
        raise Error("«cpus» tiene que ser 1 o más.")
    return ia.servir(a.modelo[0], [x.strip() for x in (a.en or "").split(",") if x.strip()], _puerto(a.puerto or "8378")[0],
                     a.cpus or 4, config.megas(a.memoria) if a.memoria else None, a.modelo[i + 1:])


def c_pc(a):
    if a.accion == "lista":
        tabla([("PC", "DESTINO", "")] + [(p.nombre, p.ssh or "esta PC", "" if p.activa else "en pausa")
                                         for p in config.pcs(todas=True)])
        return 0
    if not a.nombre:
        raise Error("Falta el nombre de la PC.")
    if a.accion == "agregar":
        config.agregar_pc(a.nombre, a.ssh or a.nombre, a.opciones_ssh or "")
        print("Agregada. La pruebo:")
        return probar(config.buscar_pc(a.nombre))
    if a.accion == "quitar":
        pc = config.buscar_pc(a.nombre)
        config.quitar_pc(a.nombre)
        print("Quitada de la lista. " + ("En esa PC no se borró nada." if not pc.local else
              "Era esta PC. Para que vuelva, sumá una línea [pc %s] a %s" % (pc.nombre, config.ARCHIVO)))
        if pc.datos_id:
            print("Tenía la carpeta compartida. Si sigue en ~/datos: enjambre datos soltar")
    elif a.accion in ("pausar", "activar"):
        with config.cambiando() as c:
            c["pc " + config.buscar_pc(a.nombre).nombre]["activa"] = "yes" if a.accion == "activar" else "no"
        print("%s: %s." % (a.nombre, "activa" if a.accion == "activar" else "en pausa, no recibe tareas nuevas"))
    else:
        return probar(config.buscar_pc(a.nombre))
    return 0


COMUNES = "rsync", "node", "npm", "docker", "blender", "ffmpeg", "go", "cargo"


def probar(pc):
    try:
        m = red.medir(pc)
    except red.Perdida as e:
        falta = "python3" in str(e) and not isinstance(e, red.Rechazo)
        print("✗ Entra, pero falta Python 3.8 o más nuevo: sudo apt install python3" if falta else "✗ No contesta: %s" % e)
        if not pc.local and not falta:
            entrar = shlex.join([*pc.opciones, pc.ssh])
            print("  Tiene que entrar sin preguntar nada: ssh-copy-id %s, y después ssh %s true. Si pide la contraseña de tu clave: "
                  "ssh-add" % (entrar, entrar) if any(x in str(e) for x in red.SIN_VUELTA) else
                  "  Fijate que esté prendida, en la misma red y con SSH. Si no lo tiene: sudo apt install openssh-server")
            print("  Cuando entre: enjambre pc probar %s" % pc.nombre)
        return 1
    with base.abrir(True) as con:       # si estaba anotada como caída, ya no
        con.execute("DELETE FROM medidas WHERE pc=? AND error NOTNULL", (pc.nombre,))
    for otra in config.pcs(todas=True):
        if otra.nombre != pc.nombre:
            try:
                s = red.medir(otra) if otra.local else (red.medidas([otra])[0].get(otra.nombre) or {})
            except red.Perdida:
                continue
            if s and (s["host"], s.get("arranque")) == (m["host"], m["arranque"]):
                print("✗ Es la misma PC que «%s», y así le mandaría el doble de trabajo. Sacá una: enjambre pc quitar %s"
                      % (otra.nombre, pc.nombre))
                return 1
    print("✓ Contesta: %s, %d hilos, %.0f GB de memoria, Python %s" % (m["host"], m["cpus"], m["memoria"] / 1024, m["python"]))
    print("%s GPU: %s" % ("✓" if m["gpus"] else "-", ", ".join(g["nombre"] for g in m["gpus"]) or "ninguna NVIDIA"))
    salida = []
    try:
        red.correr(pc, {"uid": "prueba%x" % time.time_ns(), "dir": "", "login": not pc.local, "antes": pc.antes,
                        "limite": 20, "cpus": 0, "cmd": "for p in %s; do command -v $p >/dev/null && echo $p; done; true"
                        % " ".join(COMUNES)}, lambda c, d: salida.append(d))
    except red.Perdida as e:
        print("✗ No pude correr nada ahí: %s" % e)
        return 1
    hay = [x for x in b"".join(salida).decode("utf-8", "replace").split() if x in COMUNES]
    falta_rsync = not pc.local and "rsync" not in hay
    print("%s Programas: %s" % ("✗" if falta_rsync else "✓", ", ".join(hay) or "ninguno de los comunes"))
    if falta_rsync:
        print("  Falta rsync, sin eso no se puede copiar: sudo apt install rsync")
    if not pc.local:
        inicio = time.monotonic()
        try:
            habla = subprocess.run(red.ssh(pc) + [pc.ssh, "true"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=20).stdout
        except subprocess.TimeoutExpired:
            print("✗ Dejó de contestar")
            return 1
        if habla:
            print("✗ Imprime algo al entrar por SSH, y así no se puede copiar: suele ser un echo en su ~/.bashrc")
        vacio = time.monotonic() - inicio
        tope = pc.tope_mbps / 8                     # con tope alcanza una muestra corta: no satura el Wi-Fi
        mb = 4 if tope else 24
        bloque = os.urandom(1 << 20) * mb
        inicio = time.monotonic()
        try:
            r = subprocess.run(red.ssh(pc) + [pc.ssh, "cat >/dev/null"], input=bloque, timeout=40)
            tardo = max(0.01, time.monotonic() - inicio - vacio)
            if r.returncode == 0:
                v = min(mb / tardo, tope or 1e9)
                print("%s Red: %.0f MB/s%s y %.1f s por conexión. Un proyecto de 100 MB tarda unos %.0f s la primera vez; "
                      "después van solo los cambios" % ("✓" if v > 3 else "-", v, " (con el tope)" if v == tope else "", vacio, 100 / v))
        except subprocess.TimeoutExpired:
            print("- Red: menos de 1 MB/s, la primera copia de cada proyecto va a tardar")
    return 1 if falta_rsync or not pc.local and habla else 0


def c_limpiar(a):
    limite, n = time.time() - a.dias * 86400, 0
    with base.abrir(True) as con:
        base.limpiar_muertas(con)
        ids = [f["id"] for f in con.execute(
            "SELECT id FROM tareas WHERE termino < ? AND estado NOT IN (%s) AND (grupo IS NULL OR grupo NOT IN "
            "(SELECT grupo FROM tareas WHERE grupo IS NOT NULL AND estado IN (%s)))" % ((",".join("?" * len(base.VIVAS)),) * 2),
            (limite, *base.VIVAS, *base.VIVAS))]
        con.executemany("DELETE FROM tareas WHERE id=?", [(i,) for i in ids])
    for i in ids:
        base.registro(i).unlink(missing_ok=True)
        n += 1
    print("Borradas %d tareas de más de %d días y sus registros." % (n, a.dias))
    if a.copias:
        proy = config.proyecto(raiz=a.raiz)
        with base.abrir() as con:
            if con.execute("SELECT 1 FROM copias WHERE clave=?", (proy.clave,)).fetchone():
                raise Error("Hay tareas de este proyecto corriendo: esperá a que terminen.")
        ruta = copia.carpeta(proy, 0)
        ruta = ruta[:ruta.index(proy.clave) + len(proy.clave)]      # con todas sus copias
        for pc in config.pcs(todas=True):
            if not pc.local:
                r = subprocess.run(red.ssh(pc) + [pc.ssh, "rm -rf -- " + shlex.quote(ruta)], stdin=subprocess.DEVNULL)
                print("%s: %s" % (pc.nombre, "borrada la copia de " + proy.raiz.name if r.returncode == 0 else "no se pudo"))
    if a.ia:
        from . import ia
        ia.limpiar()
    return 0


def armar():
    p = argparse.ArgumentParser(prog="enjambre", description=AYUDA, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version="enjambre " + VERSION)
    s = p.add_subparsers(dest="que", metavar="ORDEN", required=True)
    p.ordenes = s.choices

    def comunes(q):
        q.add_argument("--en", metavar="PC", help="solo en esa PC")
        q.add_argument("--cpus", type=int, help="hilos que reserva (4)")
        q.add_argument("--memoria", metavar="4G", help="memoria que reserva (2G)")
        q.add_argument("--gpu", nargs="?", const="si", metavar="4G", help="necesita GPU, y cuánta memoria de video")
        q.add_argument("--traer", action="append", metavar="RUTA", help="trae esa ruta al terminar")
        q.add_argument("--limite", metavar="10m", help="la corta si se pasa")
        q.add_argument("--prioridad", type=int, default=0, help="más alto, antes (0)")
        q.add_argument("--una-vez", action="store_true", help="no repetirla en otra PC si se cae la primera")
        q.add_argument("--datos", action="store_true", help="lee la carpeta compartida: está en $DATOS")
        q.add_argument("--datos-escribir", action="store_true", help="la modifica: solo en la PC del disco y una vez")
        q.add_argument("--sin-preparar", action="store_true", help="no instalar dependencias")
        q.add_argument("--raiz", help="carpeta que se copia (la del proyecto)")

    def grupales(q):
        q.add_argument("--todo", action="store_true", help="muestra la salida de todas las partes")
        q.add_argument("--frenar", action="store_true", help="si una falla, corta las demás")

    for orden, ayuda in (("correr", "corre un comando en la PC más libre"), ("encolar", "igual, pero sin esperar")):
        q = s.add_parser(orden, help=ayuda)
        comunes(q)
        q.add_argument("--sin-copiar", action="store_true", help="no lleva el proyecto")
        q.add_argument("--puerto", action="append", metavar="3000", help="abre acá un puerto de allá")
        q.add_argument("--vivo", action="store_true", help="copia los cambios mientras corre")
        q.add_argument("comando", nargs=argparse.REMAINDER)
        q.set_defaults(f=c_correr)
    q = s.add_parser("tests", help="reparte los tests del proyecto")
    comunes(q), grupales(q)
    q.add_argument("--partes", type=int, help="en cuántas partes")
    q.add_argument("extra", nargs=argparse.REMAINDER, help="-- y más opciones para los tests")
    q.set_defaults(f=c_tests)
    q = s.add_parser("partir", help="un comando repetido por valor, archivo, rango o parte")
    comunes(q), grupales(q)
    q.add_argument("plantilla", help="comando con {}, {parte}/{partes} o {desde}/{hasta}")
    q.add_argument("--valores", metavar="a,b,c")
    q.add_argument("--lista", metavar="ARCHIVO", help="un valor por línea (- para la entrada)")
    q.add_argument("--archivos", metavar="GLOB")
    q.add_argument("--rango", metavar="1-100")
    q.add_argument("--bloque", type=int, help="cuántos por parte, con --rango")
    q.add_argument("--partes", type=int)
    q.add_argument("--una-por-pc", action="store_true")
    q.set_defaults(f=c_partir)
    q = s.add_parser("blender", help="reparte un render por cuadros")
    comunes(q), grupales(q)
    q.add_argument("archivo")
    q.add_argument("--cuadros", required=True, metavar="1-250")
    q.add_argument("--bloque", type=int, help="cuadros por parte")
    q.add_argument("--salida", default="render/cuadro_####")
    q.set_defaults(f=c_blender)
    q = s.add_parser("cola", help="lo que corre y lo que espera")
    q.add_argument("-t", "--todas", action="store_true", help="también las terminadas")
    q.add_argument("-n", "--ultimas", type=int, default=30)
    q.set_defaults(f=c_cola)
    q = s.add_parser("ver", help="la salida de una tarea")
    q.add_argument("id", type=int)
    q.add_argument("-f", "--seguir", action="store_true", help="hasta que termine; sale con su código")
    q.set_defaults(f=c_ver)
    q = s.add_parser("cancelar", help="corta tareas")
    q.add_argument("id", type=int, nargs="+")
    q.add_argument("--grupo", action="store_true", help="todas las partes del mismo trabajo")
    q.set_defaults(f=c_cancelar)
    s.add_parser("estado", help="cómo está cada PC").set_defaults(f=c_estado)
    q = s.add_parser("panel", help="panel en el navegador")
    q.add_argument("--puerto", type=int, default=8377)
    q.set_defaults(f=c_panel)
    q = s.add_parser("datos", help="una carpeta de otra PC, a la vista en ~/datos")
    q.add_argument("carpeta", nargs="?", metavar="PC:/ruta | soltar", help="la primera vez, cuál es; o soltarla")
    q.add_argument("--solo-leer", action="store_true", help="desde acá no se puede modificar")
    q.set_defaults(f=c_datos)
    q = s.add_parser("ia", help="un modelo de IA en las PCs; sin modelo, dice cuáles hay")
    q.add_argument("--en", metavar="PC,PC", help="solo en esas PCs")
    q.add_argument("--puerto", metavar="8378", help="el de acá")
    q.add_argument("--cpus", type=int, help="hilos que usa en cada PC (4)")
    q.add_argument("--memoria", metavar="8G", help="lo que ocupa el modelo andando, si el cálculo no acierta")
    q.add_argument("modelo", nargs=argparse.REMAINDER,
                   help="un .gguf, PC:/ruta/x.gguf o el nombre de uno de Ollama; después de --, opciones de llama-server")
    q.set_defaults(f=c_ia)
    q = s.add_parser("pc", help="las PCs")
    q.add_argument("accion", choices=["lista", "agregar", "probar", "pausar", "activar", "quitar"])
    q.add_argument("nombre", nargs="?")
    q.add_argument("--ssh", help="destino SSH, si no es igual al nombre")
    q.add_argument("--opciones-ssh")
    q.set_defaults(f=c_pc)
    q = s.add_parser("limpiar", help="borra tareas viejas y, con --copias, este proyecto de las otras PCs")
    q.add_argument("--dias", type=int, default=30)
    q.add_argument("--copias", action="store_true")
    q.add_argument("--ia", action="store_true", help="de las otras PCs, el programa y los modelos que copió «enjambre ia»")
    q.add_argument("--raiz")
    q.set_defaults(f=c_limpiar)
    q = s.add_parser("_manejar")
    q.add_argument("id", type=int)
    q.set_defaults(f=c_manejar)
    return p


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        armar().print_help()
        return 0
    if re.match("[a-z]", argv[0]) and argv[0] not in armar().ordenes:
        print("enjambre: no conozco «%s». Con enjambre --help están todas las órdenes." % config.sin_control(argv[0]), file=sys.stderr)
        return 2
    a = armar().parse_args(gpu_sola(argv))
    try:
        return a.f(a)
    except Error as e:
        print("enjambre: %s" % config.sin_control(str(e)), file=sys.stderr)
        return 2
    except UnicodeEncodeError as e:
        print("enjambre: hay un nombre que no es UTF-8, y acá no lo puedo usar: %s"
              % config.sin_control(os.fsencode(e.object).decode("utf-8", "replace"))[:300], file=sys.stderr)
        return 2
    except sqlite3.Error as e:
        print("enjambre: no puedo usar la cola de %s (%s). ¿Queda lugar en el disco?" % (config.DIR_DATOS, e),
              file=sys.stderr)
        return 2
    except BrokenPipeError:         # enjambre cola | head
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141
    except (OSError, OverflowError, UnicodeError) as e:
        print("enjambre: %s" % e, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
