"""Un modelo de IA en varias PCs, detrás de una sola dirección.

Cada PC corre el modelo entero con llama-server, el de llama.cpp: es una tarea común de enjambre que escucha en un
socket de archivo, sin abrir puertos. En esta PC, repartidor.py manda cada pedido a una."""
import errno
import hashlib
import json
import os
import re
import resource
import shlex
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import base, config, copia, modelos, red, reparto
from .cli import al_cortar, avisar, tabla
from .config import Error
from .ejecutar import Ejecutor
from .repartidor import Repartidor, Replica

# Para subir de versión: cambiar las dos cosas a la vez, después de probarla.
VERSION = "b13368"
SUMA = "cf3808175fe69d93f2b5283a9585638603cb61a7b4e6bb7e03fc2f8994ebddd5"
PROGRAMA = "llama-" + VERSION
ARCHIVO = PROGRAMA + "-bin-ubuntu-vulkan-x64.tar.gz"        # el de Vulkan también corre sin placa
URL = "https://github.com/ggml-org/llama.cpp/releases/download/%s/%s" % (VERSION, ARCHIVO)
CARPETA = Path(modelos.CARPETA)
ALLA = ".enjambre/ia"
CODIGO = Path(modelos.__file__).read_bytes()
ADEMAS = 3072           # MB que usa aparte del modelo: contexto, cálculo y caché
LARGO_SOCKET = 107      # lo más que acepta Linux
ARRANCA = 60            # s que puede tardar llama-server en abrir su socket, que es lo primero que hace
OPCIONES = "-c 16384 -np 2 --kv-unified --cache-ram 1024 --load-mode none --offline"
PAQUETES = {"libgomp.so.1": "libgomp1", "libssl.so.3": "libssl3", "libcrypto.so.3": "libssl3", "libstdc++.so.6": "libstdc++6"}

# Lo que empieza con «ia: » se muestra; lo demás queda en el registro.
PRENDER = """cd ~/%(alla)s && umask 077 || exit 1
if [ ! -x %(dir)s/llama-server ]; then
  echo '%(suma)s  %(archivo)s' | sha256sum -c --status || {
    rm -f %(archivo)s; echo 'ia: el programa llegó dañado y lo borré. Corré el comando de nuevo.'; exit 65; }
  t=$(mktemp -d abrir.XXXXXX) && tar xzf %(archivo)s -C "$t" && mv -T "$t/%(dir)s" %(dir)s; rm -rf "$t"
fi
falta=$(ldd %(dir)s/llama-server %(dir)s/libggml-cpu-x64.so 2>&1 | grep 'not found' | sort -u)
[ -z "$falta" ] || { echo "$falta" | sed 's/^/ia: falta /'; exit 66; }
exec %(dir)s/llama-server %(argumentos)s"""


def gigas(bytes_):
    return ("%.1f GB" % (bytes_ / 1e9)).replace(".", ",") if bytes_ >= 5e7 else "%d MB" % max(1, bytes_ // 1e6)


# ---------------------------------------------------------------- el programa

def _suma(ruta):
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        for datos in iter(lambda: f.read(1 << 20), b""):
            h.update(datos)
    return h.hexdigest()


def programa():
    """Deja llama.cpp en CARPETA. Lo que no tenga la suma de siempre no se usa."""
    destino = CARPETA / ARCHIVO
    if destino.is_file() and _suma(destino) == SUMA:
        return destino
    avisar("bajo llama.cpp %s (29 MB, una sola vez)" % VERSION)
    parcial = CARPETA / ("bajando.%d" % os.getpid())
    try:
        with urllib.request.urlopen(URL, timeout=30) as r, open(parcial, "wb") as f:
            for datos in iter(lambda: r.read(1 << 16), b""):
                f.write(datos)
        if _suma(parcial) != SUMA:
            raise Error("Lo que bajé de %s no es lo que tenía que ser (se cortó, o alguien lo cambió) y no lo uso. "
                        "Probá de nuevo." % URL)
        parcial.replace(destino)
    except OSError as e:
        raise Error("No pude bajar llama.cpp: %s. También podés bajar %s a mano y dejarlo en %s." % (e, URL, CARPETA))
    finally:
        if parcial.exists():
            parcial.unlink()
    return destino


# ---------------------------------------------------------------- los modelos

def _preguntar(pc, modo, dato=None):
    """Corre modelos.py en esa PC. Levanta Perdida."""
    def intento():
        try:
            r = subprocess.run(red._agente(pc, modo), input=b"%d\n%s%s\n" % (len(CODIGO), CODIGO, json.dumps(dato).encode()),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        except subprocess.TimeoutExpired:
            return "no contestó en 60 s"
        if r.returncode == 255 and not pc.local:
            return (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["se cortó la conexión"])[-1][:200]
        lineas = [x for x in r.stdout.decode("utf-8", "replace").splitlines() if x.startswith("{")]
        if not lineas:
            raise red.Perdida("contestó algo que no entiendo: " + r.stderr.decode("utf-8", "replace")[-200:])
        salida.append(lineas[-1])
    salida = []
    red.insistir(pc, intento)
    try:
        return json.loads(salida[-1])
    except (ValueError, RecursionError):
        raise red.Perdida("contestó algo que no entiendo")


def _revisado(d):
    """Cada dato con su tipo, como red.revisada."""
    def ficha(m):
        if not re.fullmatch(r"[0-9a-f]{12}", m["huella"]):      # va a ser el nombre de una carpeta
            raise ValueError
        return {"nombre": str(m["nombre"]), "ruta": str(m["ruta"]), "bytes": int(m["bytes"]), "huella": str(m["huella"])}
    pedido = d["pedido"]
    return {**{k: str(d[k]) for k in ("casa", "arquitectura", "libc")}, "vulkan": bool(d["vulkan"]),
            "modelos": [ficha(m) for m in d["modelos"]], "sin_permiso": [str(x) for x in d["sin_permiso"]],
            "pedido": pedido and ({"error": str(pedido["error"])} if "error" in pedido else ficha(pedido))}


def buscar(pcs, rutas=None):
    """({pc: lo que tiene}, {pc: por qué no contesta})"""
    def una(pc):
        try:
            return pc.nombre, _revisado(_preguntar(pc, "modelos", (rutas or {}).get(pc.nombre))), None
        except (red.Perdida, OSError) as e:
            return pc.nombre, None, str(e)
        except (ValueError, TypeError, KeyError, AttributeError):
            return pc.nombre, None, "contestó algo que no entiendo"
    with ThreadPoolExecutor(max(1, len(pcs))) as grupo:
        todas = list(grupo.map(una, pcs))
    return {n: d for n, d, _ in todas if d}, {n: e for n, _, e in todas if e}


def _esta():
    """Los modelos se buscan también acá, aunque esta PC no esté en la lista."""
    return next((p for p in config.pcs(todas=True) if p.local), config.PC("esta PC"))


def partir_ruta(texto):
    """'PC:/ruta/x.gguf' -> (PC, ruta). None si es un archivo de acá o un nombre de Ollama."""
    pc, _, ruta = texto.partition(":")
    if not ruta or Path(texto).exists() or not (ruta.startswith(("/", "~")) or ruta.endswith(".gguf")):
        return None
    return config.buscar_pc(pc), ruta


def corto(nombre):
    return re.sub(r"(\.gguf|:latest)$", "", nombre)


def resolver(texto, hallado, esta):
    """El modelo pedido: {nombre, huella, bytes, donde: {pc: ruta}}. hallado: lo que dio buscar()."""
    lista = [(pc, m) for pc, d in hallado.items() for m in ([d["pedido"]] if d["pedido"] else []) + d["modelos"]]
    pedidos = [(pc, d["pedido"]) for pc, d in hallado.items() if d["pedido"]]
    if pedidos:
        pc, m = pedidos[0]
        if "error" in m:
            raise Error("%s, en %s: %s." % (texto, pc, m["error"]))
        iguales = pedidos
    else:
        iguales = [x for x in lista if texto.lower() in (x[1]["nombre"].lower(), corto(x[1]["nombre"]).lower())]
        if not iguales:             # qwen2.5-coder, y hay solo qwen2.5-coder:7b
            iguales = [x for x in lista if x[1]["nombre"].lower().startswith(texto.lower() + ":")]
            if len({m["huella"] for _, m in iguales}) > 1:
                raise Error("Hay varios «%s»: %s." % (texto, ", ".join(sorted({m["nombre"] for _, m in iguales}))))
        if not iguales:
            nombres = sorted({m["nombre"] for _, m in lista})
            raise Error("No encuentro el modelo «%s». %s" % (texto, "Tengo: %s." % ", ".join(nombres) if nombres else
                                                             "Sirve cualquier archivo .gguf: enjambre ia ~/modelos/x.gguf"))
        iguales.sort(key=lambda x: x[0] != esta)        # si acá hay uno, ese
    m = iguales[0][1]
    return {"nombre": m["nombre"], "huella": m["huella"], "bytes": m["bytes"],
            "donde": {pc: x["ruta"] for pc, x in reversed(lista) if x.get("huella") == m["huella"]},
            "distintos": sorted({pc for pc, x in iguales if x["huella"] != m["huella"]})}


def memoria_que_pide(pide, pc, medida):
    """MB que hay que reservar en esa PC, o None si no entra. Lo que vaya a la placa no ocupa memoria."""
    placa = max([g["libre"] - 1024 for g in medida["gpus"]] + [0])      # llama-server le deja 1 GB libre
    if pide > medida["disponible"] - pc.dejar_memoria + placa:
        return None
    return max(min(pide, 1024), pide - placa)


def por_que_no(pc, medida, d, modelo, pide):
    """Por qué ese modelo no puede correr ahí. None si puede. Se mira antes de copiar nada."""
    libc = re.findall(r"\d+", d["libc"])
    if d["arquitectura"] != "x86_64":
        return "llama.cpp es para x86_64, y es %s" % d["arquitectura"]
    if [int(x) for x in libc[:2]] < [2, 34]:
        return "tiene un sistema viejo para llama.cpp: hace falta Ubuntu 22.04 o más nuevo"
    if len(os.fsencode("%s/%s/%s" % (d["casa"], ALLA, "x" * 27))) > LARGO_SOCKET:
        return "la ruta de la carpeta personal es demasiado larga: %s" % d["casa"]
    if memoria_que_pide(pide, pc, medida) is None:
        placa = max([g["libre"] for g in medida["gpus"]] + [0])
        return ("el modelo no entra: pide unos %s y hay %s de memoria%s. Probá con uno más chico o cerrá programas. Si sabés "
                "que usa menos: --memoria" % (gigas(pide * 1048576), gigas(max(0, medida["disponible"] - pc.dejar_memoria) * 1048576),
                                              " y %s de placa" % gigas(placa * 1048576) if placa else ""))
    if pc.nombre not in modelo["donde"] and modelo["bytes"] / 1048576 + 500 > medida["disco_libre"]:
        return "no hay lugar en el disco para copiar el modelo (%s)" % gigas(modelo["bytes"])
    if medida["disco_libre"] < 150:
        return "no hay lugar en el disco para llama.cpp: quedan %d MB y hacen falta 150" % medida["disco_libre"]
    return None


class Copias:
    """Lleva el modelo adonde falta. Si está solo en otra PC, pasa una vez por esta."""

    def __init__(self, modelo, esta):
        self.modelo, self.esta, self.candado = modelo, esta, threading.Lock()
        archivo = re.sub(r"[^\w.-]", "-", modelo["nombre"]).strip(".-")[:80] or "modelo"
        self.lugar = "modelos/%s/%s" % (modelo["huella"], archivo if archivo.endswith(".gguf") else archivo + ".gguf")

    def aca(self, cortar, avisar):
        while not self.candado.acquire(timeout=0.5):
            if cortar():
                raise copia.Cortada
        try:
            donde = self.modelo["donde"]
            if self.esta not in donde:
                origen = next(iter(donde))
                destino = CARPETA / self.lugar
                destino.parent.mkdir(parents=True, exist_ok=True)
                avisar("traigo el modelo de %s (%s)" % (origen, gigas(self.modelo["bytes"])))
                pc = config.buscar_pc(origen)
                try:
                    self._copiar(pc, "%s:%s" % (pc.ssh, donde[origen]), str(destino), cortar, avisar)
                except red.SinLugar:
                    raise Error("No queda lugar en el disco de esta PC para el modelo (%s)." % gigas(self.modelo["bytes"]))
                except red.Perdida as e:
                    raise Error("No pude traer el modelo de %s: %s" % (origen, e))
                donde[self.esta] = str(destino)
            return donde[self.esta]
        finally:
            self.candado.release()

    def llevar(self, pc, cortar, avisar):
        """Deja allá el programa y el modelo. Devuelve la ruta del modelo en esa PC."""
        donde = self.modelo["donde"]
        if pc.local:
            return self.aca(cortar, avisar)
        self._copiar(pc, str(CARPETA / ARCHIVO), "%s:%s/%s" % (pc.ssh, ALLA, ARCHIVO), cortar, avisar)
        if pc.nombre not in donde:
            origen, inicio = self.aca(cortar, avisar), time.monotonic()
            avisar("copio el modelo (%s, una sola vez)" % gigas(self.modelo["bytes"]))
            try:
                self._copiar(pc, origen, "%s:%s/%s" % (pc.ssh, ALLA, self.lugar), cortar, avisar)
            except red.SinLugar:        # que no le quede el disco lleno con un pedazo
                subprocess.run(red.ssh(pc) + [pc.ssh, "rm -rf -- %s/%s" % (ALLA, shlex.quote(os.path.dirname(self.lugar)))],
                               stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                raise
            avisar("copiado en %d s" % (time.monotonic() - inicio))
            donde[pc.nombre] = self.lugar
        return donde[pc.nombre]

    def _copiar(self, pc, origen, destino, cortar, avisar):
        carpeta = os.path.dirname(destino.partition(":")[2])
        codigo, _, error = copia._rsync(pc, [
            "--no-compress", "--chmod=F600",
            *(["--rsync-path=mkdir -p %s && chmod 700 .enjambre && rsync" % shlex.quote(carpeta)]
              if destino.startswith(pc.ssh + ":") else []), origen, destino], cortar, avisar)
        if codigo:
            raise Error("No pude copiar %s a %s: %s" % (os.path.basename(origen), destino, error[-300:]))


# ---------------------------------------------------------------- una PC con el modelo prendido

class Servidor(Ejecutor):
    """La tarea de siempre: antes de correr lleva lo que falta, y su túnel va de socket a socket."""

    def __init__(self, id_, proy, copias, replica, casa, argumentos, avisar):
        super().__init__(id_, proy, mostrar=self._linea, avisar=avisar)
        self.copias, self.replica, self.casa, self.argumentos = copias, replica, casa, argumentos
        self.resto, self.ultimas, self.dicho = b"", [], []

    def _linea(self, _, datos):
        *lineas, self.resto = (self.resto + datos).split(b"\n")
        for x in lineas:
            x = x.decode("utf-8", "replace")
            self.ultimas = self.ultimas[-7:] + [x]
            if x.startswith("ia: "):
                self.dicho.append(x)
                self.avisar(explicar(x[4:]))

    def _intento(self, pc, t):
        self.replica.presentada = self.replica.llego = False
        modelo = self.copias.llevar(pc, self.cortar, self.avisar)
        nombre = base.uid_alla(t) + ".sock"         # uno por intento: el anterior puede estar apagándose
        alla = "%s/%s/%s" % (self.casa, ALLA, nombre)
        if pc.local:
            self.replica.ruta = alla
        else:
            t["opciones"]["puertos"] = [[self.replica.ruta, alla]]
        t["comando"] = PRENDER % {
            "alla": ALLA, "dir": PROGRAMA, "suma": SUMA, "archivo": ARCHIVO,
            # ./ y no la ruta entera: llama-server la corta en las comas.
            "argumentos": shlex.join(["-m", modelo, "--host", "./" + nombre, *self.argumentos])}
        return super()._intento(pc, t)

    def _tunel(self, pc, puertos):
        """Con cat en lugar de -N: si a enjambre lo matan, el túnel se cierra solo. ExitOnForwardFailure=no: puede
        fallar un LocalForward de ~/.ssh/config, que no tiene nada que ver."""
        (aca, alla), = puertos
        p = subprocess.Popen(
            red.ssh(pc, tunel=True) + ["-o", "ExitOnForwardFailure=no", "-o", "StreamLocalBindUnlink=yes",
                                       "-L", "%s:%s" % (aca, alla), pc.ssh, "exec cat >/dev/null"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
        threading.Thread(target=self._oir, args=(p.stderr,), daemon=True).start()
        return p

    def _oir(self, quejas):
        """Hasta que llama-server arranca, y cuando se apaga, es normal que no se pueda entrar. sshd dice lo mismo si lo
        tiene prohibido, pero entonces no se entró nunca."""
        desde = time.monotonic()
        for x in quejas:
            if b"open failed" in x and desde and time.monotonic() - desde > ARRANCA and not self.replica.llego and not self.cortar():
                self.avisar("el modelo está prendido, pero no llego a él por SSH. En /etc/ssh/sshd_config de esa PC tienen "
                            "que estar en yes AllowTcpForwarding y AllowStreamLocalForwarding. Después, sudo systemctl "
                            "reload ssh y de nuevo este comando")
                desde = None


def explicar(falta):
    """Lo que dice ldd, con lo que hay que hacer."""
    m = re.match(r"falta\s+(\S+) => not found", falta)
    if m:
        return "le falta %s: sudo apt install %s" % (m.group(1), PAQUETES.get(m.group(1), m.group(1)))
    if re.search(r"version `GLIBC", falta):
        return "tiene un sistema viejo para llama.cpp: hace falta Ubuntu 22.04 o más nuevo"
    return falta


# ---------------------------------------------------------------- los comandos

PROPIAS = {"-m", "--model", "--host", "--port"}


def servir(texto, nombres, puerto, cpus, memoria, extra):
    malas = PROPIAS & {x.split("=")[0] for x in extra}
    if malas:
        raise Error("«%s» lo maneja enjambre. El puerto de acá se cambia con --puerto, antes de --." % min(malas))
    activas, esta, en_pc = config.pcs(), _esta(), partir_ruta(texto)
    for n in nombres + ([en_pc[0].nombre] if en_pc else []):
        if config.buscar_pc(n).nombre not in [p.nombre for p in activas]:
            raise Error("%s está en pausa. Para usarla: enjambre pc activar %s" % (n, n))
    if len(os.fsencode("%s/%s" % (CARPETA, "x" * 27))) > LARGO_SOCKET:
        raise Error("La ruta de tu carpeta personal es demasiado larga para esto: %s" % CARPETA)
    CARPETA.mkdir(parents=True, exist_ok=True)
    os.chmod(CARPETA.parent, 0o700)

    if en_pc:
        rutas = {en_pc[0].nombre: en_pc[1]}
    else:
        es_archivo = Path(texto).expanduser().is_file()
        if not es_archivo and (texto.startswith((".", "/", "~"))):
            raise Error("No encuentro %s." % texto)
        rutas = {esta.nombre: str(Path(texto).expanduser().resolve())} if es_archivo else {}
    medidas, errores = red.medidas(activas)
    hallado, mudas = buscar([p for p in activas if p.nombre in medidas] + ([esta] if esta not in activas else []), rutas)
    errores.update(mudas)
    for n in rutas:
        if n in errores:
            raise Error("%s no contesta: %s" % (n, errores[n]))
    modelo = resolver(texto, hallado, esta.nombre)
    if re.search(r"-\d{5}-of-\d{5}\.gguf$", modelo["nombre"]) and not (en_pc and not nombres):
        raise Error("Ese modelo viene en varios archivos y así no lo copio. Con todos en la misma carpeta de una PC: "
                    "enjambre ia PC:/ruta/%s" % modelo["nombre"])
    for n in modelo["distintos"]:
        avisar("en %s, «%s» es otra versión y no la mezclo" % (n, texto))

    quiere = nombres or ([en_pc[0].nombre] if en_pc else [p.nombre for p in activas] if rutas else modelo["donde"])
    pide = memoria or modelo["bytes"] // 1048576 + ADEMAS
    van = []
    for pc in activas:
        if pc.nombre in quiere:
            if pc.nombre in hallado and medidas[pc.nombre]["gpus"] and not hallado[pc.nombre]["vulkan"]:
                avisar("%s: va sin la placa, porque falta un programa: sudo apt install libvulkan1" % pc.nombre)
                medidas[pc.nombre]["gpus"] = []
            motivo = "no contesta: %s" % errores[pc.nombre] if pc.nombre in errores else \
                por_que_no(pc, medidas[pc.nombre], hallado[pc.nombre], modelo, pide)
            if motivo:
                avisar("%s: %s" % (pc.nombre, motivo))
            else:
                van.append(pc)
    if not van:
        raise Error("Ninguna PC puede con ese modelo." if any(p.nombre in quiere for p in activas) else
                    "Ese modelo está solo en %s, que no recibe tareas. Para copiarlo a otra: --en PC" % ", ".join(quiere))

    listo = threading.Event()

    def al_estar(r):
        avisar("%s: listo%s" % (r.nombre, ", %.0f tokens por segundo" % r.velocidad if r.velocidad > 1 else ""))
        if not listo.is_set():
            listo.set()
            print("Chat: http://localhost:%d\nAPI:  http://localhost:%d/v1 (como la de OpenAI, sin clave)\n"
                  "Ctrl-C lo apaga en todas." % (puerto, puerto), flush=True)

    try:
        rep = Repartidor(puerto, max(p.tolerancia for p in van), al_estar)
    except OSError as e:
        raise Error("No puedo usar el puerto %d de esta PC (%s). Con otro: --puerto %d" % (
            puerto, "ya está en uso" if e.errno == errno.EADDRINUSE else e.strerror, puerto + 1))
    programa()
    _, tope = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (tope, tope))        # cada pedido usa dos, y lo común es poder 1024
    threading.Thread(target=rep.serve_forever, daemon=True).start()
    cancelar = threading.Event()
    al_cortar(cancelar)
    proy, copias = config.Proyecto(CARPETA), Copias(modelo, esta.nombre)
    alias = re.sub(r"[,\s]+", "-", corto(modelo["nombre"]))
    codigos = []

    def una(pc):
        m = medidas[pc.nombre]
        ocupan = [f for f in base.lista(vivas=True) if f["gpu"] and f["pc"] == pc.nombre]
        if ocupan and len(ocupan) >= len(m["gpus"]) > 0:
            avisar("%s: la placa la está usando la tarea %d (%s). Este modelo se prende cuando termine. Para usar otra PC: --en"
                   % (pc.nombre, ocupan[0]["id"], ocupan[0]["comando"][:60]))
        hilos = min(cpus, reparto.capacidad(pc, m, [])["cpus"])
        id_ = base.crear("ia " + alias, proy, cpus=hilos, memoria=memoria_que_pide(pide, pc, m), gpu=bool(m["gpus"]),
                         opciones={"en": pc.nombre, "sin_copiar": True, "sin_fin": True, "reintentos": 1 << 30})
        replica = Replica(pc.nombre, CARPETA / ("%s.sock" % base.tarea(id_)["uid"]))

        def decir(que):
            if que.startswith("corriendo en"):
                que = "cargando el modelo"
            if que == "cancelada" and not cancelar.is_set():
                que = "la cancelaste con «enjambre cancelar %d»" % id_
            if que not in ("cancelada", "vuelve a la cola"):
                avisar(que if re.search(r"\b%s\b" % re.escape(pc.nombre), que) else "%s: %s" % (pc.nombre, que))
        s = Servidor(id_, proy, copias, replica, hallado[pc.nombre]["casa"],
                     ["--alias", alias, "-t", str(hilos), *OPCIONES.split(), *extra], decir)
        s.cancelar = cancelar
        rep.sumar(replica)
        try:
            codigos.append(s.correr())
        finally:
            rep.sacar(replica)
            if os.path.exists(replica.ruta):
                os.unlink(replica.ruta)
        if not cancelar.is_set() and base.tarea(id_)["estado"] != "cancelada":
            for x in [] if s.dicho else s.ultimas:
                decir(x)
            decir("se cerró (código %s). Todo lo que dijo: enjambre ver %d" % (codigos[-1], id_))

    hilos = [threading.Thread(target=una, args=(pc,), daemon=True) for pc in van]
    for h in hilos:
        h.start()
    try:
        for h in hilos:
            while h.is_alive():
                h.join(0.2)
        if cancelar.is_set():
            return 0
        avisar("no quedó ninguna PC con el modelo")
        return 0 if len(codigos) == len(van) and all(c in (0, 130) for c in codigos) else 1
    finally:
        cancelar.set()
        rep.shutdown()


def listar():
    """Qué modelos hay y en qué PCs."""
    activas, esta = config.pcs(), _esta()
    medidas, errores = red.medidas(activas)
    hallado, mudas = buscar([p for p in activas if p.nombre in medidas] + ([esta] if esta not in activas else []))
    filas = {}
    for pc, d in hallado.items():
        for m in d["modelos"]:
            f = filas.setdefault(m["huella"], [[], m["bytes"], []])
            for lista, x in ((f[0], m["nombre"]), (f[2], pc)):
                if x not in lista:
                    lista.append(x)
        for x in d["sin_permiso"]:
            avisar("%s: en %s hay modelos que tu usuario no puede leer. Suele alcanzar con esto, y volver a entrar: "
                   "sudo usermod -aG ollama $USER" % (pc, x))
    for pc, e in {**errores, **mudas}.items():
        avisar("%s no contesta: %s" % (pc, e))
    if filas:
        # Primero el de Ollama: el archivo que copió enjambre repite el nombre con otra forma.
        tabla([("MODELO", "TAMAÑO", "PC")] + sorted(
            (sorted(n, key=lambda x: x.endswith(".gguf"))[0], gigas(b), ", ".join(p)) for n, b, p in filas.values()))
    else:
        print("No encontré modelos de Ollama. También sirve cualquier archivo .gguf: enjambre ia ~/modelos/x.gguf")
    return 0


def limpiar():
    """Saca de las otras PCs el programa y los modelos que copió enjambre."""
    if any(f["raiz"] == str(CARPETA) for f in base.lista(vivas=True)):
        raise Error("Hay un modelo prendido: cerralo primero.")
    for pc in config.pcs(todas=True):
        if not pc.local:
            try:
                red.medir(pc)
                d = _preguntar(pc, "borrar")
                print("%s: %s" % (pc.nombre, "hay un modelo prendido, no toqué nada" if d.get("prendidos") else
                                  "borrados %s" % gigas(int(d["bytes"])) if d.get("bytes") else "no había nada de IA"))
            except red.Perdida as e:
                print("%s: no contesta (%s)" % (pc.nombre, e))
    if modelos.ocupa():
        print("En esta PC hay %s en %s. Si no te hace falta, borrá esa carpeta." % (gigas(modelos.ocupa()), CARPETA))
