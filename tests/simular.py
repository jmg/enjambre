#!/usr/bin/env python3
"""Prueba de punta a punta con 7 PCs simuladas (contenedores con SSH de verdad),
conectadas por un Wi-Fi simulado: demoras, señal que se va y conexiones que se cortan.

Usa la red común de Docker, sin crear ninguna. Uso: python3 tests/simular.py [filtro]
"""
import asyncio
import hashlib
import http.client
import io
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="enjambre-sim-"))
MARCA = "enjsim%d" % os.getpid()
HILOS = os.cpu_count() or 4

PCS = "abcdefg"      # la e casi no tiene disco; f y g son para la IA
IPS = {}
LAZO = asyncio.new_event_loop()


class Wifi:
    """Entre ssh y la PC simulada. mudo: no pasa nada, sin avisar. cortado: se cae todo."""

    def __init__(self, pc, mbs=25):
        self.pc, self.mbs, self.mudo, self.cortado, self.pasados, self.abiertas = pc, mbs, False, False, 0, set()
        self.puerto = asyncio.run_coroutine_threadsafe(self._abrir(), LAZO).result(5)

    async def _abrir(self):
        s = await asyncio.start_server(self._entra, "127.0.0.1", 0)
        return s.sockets[0].getsockname()[1]

    async def _entra(self, r, w):
        if self.cortado:
            w.transport.abort()
            return
        try:
            r2, w2 = await asyncio.open_connection(IPS[self.pc], 22)
        except OSError:
            w.transport.abort()
            return
        self.abiertas |= {w, w2}
        await asyncio.gather(self._pasar(r, w2), self._pasar(r2, w))
        self.abiertas -= {w, w2}

    async def _pasar(self, r, w):
        cola = asyncio.Queue(64)

        async def leer():
            sale = 0
            while True:
                try:
                    datos = await r.read(16384)
                except OSError:
                    datos = b""
                demora = random.uniform(.002, .015) + (.1 if random.random() < .02 else 0)
                sale = max(sale + len(datos) / (self.mbs * 1e6), time.monotonic() + demora)
                await cola.put((sale, datos))
                if not datos:
                    return
        tarea = asyncio.ensure_future(leer())
        try:
            while True:
                sale, datos = await cola.get()
                await asyncio.sleep(max(0, sale - time.monotonic()))
                while self.mudo:
                    await asyncio.sleep(.05)
                if not datos:
                    break
                self.pasados += len(datos)
                w.write(datos)
                await w.drain()
        except OSError:
            pass
        tarea.cancel()
        w.close()

    def cortar(self):
        self.cortado = True
        for w in list(self.abiertas):
            LAZO.call_soon_threadsafe(w.transport.abort)

    def volver(self):
        self.mudo = self.cortado = False


def sh(*a, **k):
    return subprocess.run(a, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=True, **k).stdout.strip()


def en_pc(pc, orden):
    return subprocess.run(["docker", "exec", "-u", "dev", "%s-%s" % (MARCA, pc), "bash", "-c", orden],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.strip()


def configurar(archivo, redes):
    archivo.write_text("".join(
        "Host sim-%s\n HostName 127.0.0.1\n Port %d\n User dev\n IdentityFile %s/clave\n IdentitiesOnly yes\n"
        " StrictHostKeyChecking no\n UserKnownHostsFile /dev/null\n LogLevel ERROR\n" % (pc, red.puerto, TMP)
        for pc, red in redes.items()))


def levantar():
    if not sh("docker", "images", "-q", "enjambre-pc"):
        sh("docker", "build", "-q", "--network", "host", "-t", "enjambre-pc", str(RAIZ / "tests"))
    sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(TMP / "clave"))

    def una(i_pc):
        i, pc = i_pc
        nombre = "%s-%s" % (MARCA, pc)
        nucleos = ",".join(str((i * 3 + j) % HILOS) for j in range(min(4, HILOS)))
        poco = ["--tmpfs", "/home/dev:size=48m,uid=1001,gid=1001,mode=755"] if pc == "e" else []
        sh("docker", "run", "-d", "--rm", "--name", nombre, "--hostname", "sim-" + pc, "--cpuset-cpus", nucleos,
           "--memory", "3g", "--memory-swap", "3g", "--init", *poco, "enjambre-pc")
        subprocess.run(["docker", "exec", "-i", "-u", "dev", nombre, "bash", "-c",
                        "mkdir -p ~/.ssh; cat > ~/.ssh/authorized_keys"],
                       input=(TMP / "clave.pub").read_bytes(), check=True)
        return sh("docker", "inspect", "-f", "{{.NetworkSettings.Networks.bridge.IPAddress}}", nombre)
    with ThreadPoolExecutor(len(PCS)) as g:
        for pc, ip in zip(PCS, g.map(una, enumerate(PCS))):
            IPS[pc] = ip
    threading.Thread(target=LAZO.run_forever, daemon=True).start()
    configurar(TMP / "ssh", {pc: Wifi(pc) for pc in PCS})
    for pc in PCS:
        for _ in range(50):
            if subprocess.run(["ssh", "-F", str(TMP / "ssh"), "-o", "BatchMode=yes", "sim-" + pc, "true"],
                              stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(0.2)
        else:
            raise SystemExit("la PC simulada %s no levantó" % pc)


class Caso:
    """Una cola y un proyecto propios."""

    def __init__(self, nombre, pcs="ab", archivos=None, redes=None, ajustes=None, tolerancia=90,
                 local=False, ssh_extra=""):
        self.dir = TMP / nombre
        self.p = self.dir / ("proyecto " + nombre)        # con espacio, a propósito
        self.p.mkdir(parents=True)
        (self.p / ".git").mkdir()
        cfg = self.dir / "cfg"
        cfg.mkdir()
        (cfg / "config.ini").write_text("".join(
            "[pc sim-%s]\nssh = sim-%s\nopciones_ssh = -F %s\ndejar_memoria = 100M\ntolerancia = %d\n%s\n"
            % (x, x, self.dir / "ssh" if redes or ssh_extra else TMP / "ssh", tolerancia, (ajustes or {}).get(x, ""))
            for x in pcs) + ("[pc aca]\ndejar_memoria = 100M\n" if local else ""))
        if redes:
            configurar(self.dir / "ssh", redes)
        elif ssh_extra:
            (self.dir / "ssh").write_text(ssh_extra + (TMP / "ssh").read_text())
        self.programa = RAIZ / "bin/enjambre"
        self.env = {**os.environ, "ENJAMBRE_CONFIG": str(cfg), "ENJAMBRE_DATOS": str(self.dir / "datos")}
        for ruta, texto in (archivos or {}).items():
            self.escribir(ruta, texto)

    def escribir(self, ruta, texto):
        f = self.p / ruta
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(texto)

    def abrir(self, *args):
        return subprocess.Popen([str(self.programa), *args], cwd=self.p, env=self.env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def __call__(self, *args, limite=100):
        p = self.abrir(*args)
        try:
            o, e = p.communicate(timeout=limite)
        except subprocess.TimeoutExpired:
            p.kill()
            raise AssertionError("se colgó: %s\n%s" % (args, p.communicate()))
        return p.returncode, o.decode("utf-8", "replace"), e.decode("utf-8", "replace")


def igual(a, b, extra=""):
    assert a == b, "esperaba %r y salió %r %s" % (b, a, extra)


def hasta(f, limite=60, que=""):
    fin = time.time() + limite
    while time.time() < fin:
        r = f()
        if r:
            return r
        time.sleep(0.1)
    raise AssertionError("no pasó a tiempo: " + que)


def t_correr_basico():
    c = Caso("basico", archivos={"a.txt": "uno", "sub/b.txt": "dos", ".env": "CLAVE=1", ".env.example": "CLAVE=",
                                 "node_modules/x/y.js": "no va"})
    cod, o, e = c("correr", "--en", "sim-a", "cat a.txt sub/b.txt; ls -a; echo mal >&2; hostname; exit 7")
    igual(cod, 7, e)
    assert o.startswith("unodos") and "sim-a" in o and "mal" in e and "mal\n" not in o, (o, e)
    assert ".env.example" in o and not re.search(r"^\.env$", o, re.M) and "node_modules" not in o, o
    assert "no copio .env" in e, e
    os.unlink(c.p / "a.txt")
    cod, o, e = c("correr", "--en", "sim-a", "ls")
    assert cod == 0 and "a.txt" not in o and "sub" in o, "lo borrado acá sigue allá: " + o


def t_no_toca_proyectos_de_la_otra():
    c = Caso("ajeno", archivos={"x": "nuevo"})
    en_pc("a", "mkdir -p '%s' && echo original > '%s/x'" % ("~/DESARROLLO/ajeno", "~/DESARROLLO/ajeno"))
    en_pc("a", "mkdir -p ~/DESARROLLO/ajeno && echo original > ~/DESARROLLO/ajeno/x")
    igual(c("correr", "--en", "sim-a", "pwd")[0], 0)
    igual(en_pc("a", "cat ~/DESARROLLO/ajeno/x"), "original")


def t_salida_grande_intacta():
    c = Caso("grande", archivos={"x": "x"})
    p = c.abrir("correr", "--en", "sim-b", "python3 -c \"import sys;[sys.stdout.buffer.write(bytes([i%256])*65537) for i in range(400)]\"")
    o, e = p.communicate(timeout=60)
    igual(p.returncode, 0, e)
    igual(hashlib.sha256(o).hexdigest(), hashlib.sha256(b"".join(bytes([i % 256]) * 65537 for i in range(400))).hexdigest())


NODE = {"package.json": '{"name":"p","scripts":{"test":"node --test tests/*.test.js"}}'}


def t_tests_node_repartidos():
    archivos = dict(NODE)
    for i in range(8):
        archivos["tests/t%d.test.js" % i] = (
            "const t=require('node:test');t('caso%d',async()=>{await new Promise(r=>setTimeout(r,600));"
            "console.log('CORRIO-%d-'+require('os').hostname())})" % (i, i))
    c = Caso("node", archivos=archivos)
    cod, o, e = c("tests", "--cpus", "1", "--todo")
    igual(cod, 0, o + e)
    corridos = re.findall(r"CORRIO-(\d)-(sim-\w)", o)
    igual(sorted(x for x, _ in corridos), [str(i) for i in range(8)], o)
    igual({pc for _, pc in corridos}, {"sim-a", "sim-b"}, o)
    c.escribir("tests/t3.test.js", "require('node:test')('roto',()=>{throw new Error('ESTE-FALLA')})")
    cod, o, e = c("tests", "--cpus", "1")
    igual(cod, 1, o + e)
    assert "ESTE-FALLA" in o + e and "sin contar" not in e, o + e
    assert "ESTE-FALLA" in o and "3 de 4 partes bien" in o, o


def t_pytest_con_dependencias():
    archivos = {"requirements.txt": "pytest==8.3.4\n"}
    for i in range(4):
        archivos["tests/test_%d.py" % i] = "def test_x():\n    open('hecho-%d','w').write('ok')\n" % i
    c = Caso("pytest", archivos=archivos)
    cod, o, e = c("tests", "--cpus", "1", "--partes", "2", "--traer", "hecho-*")
    igual(cod, 0, o + e)
    hechos = sorted(x.name for x in c.p.glob("enjambre-resultados/*/parte-*/hecho-*"))
    igual(hechos, ["hecho-%d" % i for i in range(4)], o)
    cod, o, e = c("correr", "--cpus", "1", "--en", "sim-a", "pytest -q tests/test_0.py")
    igual(cod, 0, o + e)
    assert "instalando" not in e, "volvió a instalar: " + e
    c.escribir("requirements.txt", "pytest==8.3.4\n# cambio\n")
    cod, o, e = c("correr", "--cpus", "1", "--en", "sim-a", "pytest -q tests/test_0.py")
    assert cod == 0 and "instalando" in e, "no reinstaló al cambiar: " + e


def t_preparar_falla():
    c = Caso("prepmal", archivos={"x": "x", ".enjambre.ini": "[proyecto]\npreparar = echo ROTO-PREP; exit 9\n"})
    cod, o, e = c("correr", "--cpus", "1", "echo NO-DEBE-CORRER")
    assert cod == 1 and "ROTO-PREP" in e and "NO-DEBE" not in o, (cod, o, e)


def t_cola_no_satura():
    c = Caso("cola", pcs="d", archivos={"x": "x"})
    ps = [c.abrir("correr", "--cpus", "2", "--memoria", "200M",
                  "date +%s.%N; sleep 1.5; date +%s.%N") for _ in range(5)]
    tramos = []
    for p in ps:
        o, e = p.communicate(timeout=60)
        igual(p.returncode, 0, e)
        tramos.append(tuple(float(x) for x in o.split()))
    maximo = max(sum(a <= x < b for a, b in tramos) for x, _ in tramos)
    igual(maximo, 2, "a la vez en 4 hilos, pidiendo 2 cada una: %s" % tramos)


def t_pedido_imposible():
    c = Caso("imposible", archivos={"x": "x"})
    cod, _, e = c("correr", "--memoria", "900G", "true", limite=30)
    assert cod == 1 and "Ninguna PC puede" in e, e
    cod, _, e = c("correr", "--gpu", "--", "true", limite=30)
    assert cod == 1 and "no tiene GPU" in e, e


def t_cancelar_mata_todo():
    c = Caso("cancelar", archivos={"x": "x"})
    p = c.abrir("correr", "--cpus", "1", "--en", "sim-b", "setsid sleep 4321 & (trap '' TERM; sleep 4322) & sleep 4323")
    hasta(lambda: len(en_pc("b", "pgrep -f 'sleep 432[123]'").split()) >= 3, que="arrancar")
    time.sleep(2.5)
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=20)
    igual(p.returncode, 130)
    hasta(lambda: not en_pc("b", "pgrep -x sleep -a | grep 432"), 10, "que mueran todos: " + en_pc("b", "ps ax"))


def t_se_muere_el_que_manda():
    c = Caso("huerfana", archivos={"x": "x"}, tolerancia=12)
    p = c.abrir("correr", "--cpus", "1", "--en", "sim-a", "sleep 5432")
    hasta(lambda: en_pc("a", "pgrep -f 'sleep 5432'"), que="arrancar")
    p.kill()
    p.communicate()
    hasta(lambda: not en_pc("a", "pgrep -x sleep -a | grep 5432"), 25, "que se corte allá")
    assert "error" in c("cola", "-t")[1]


def t_encolar_y_ver():
    c = Caso("encolar", archivos={"x": "x"})
    cod, o, e = c("encolar", "--cpus", "1", "echo desde-la-cola; sleep 1; exit 5")
    igual(cod, 0, e)
    cod, o, e = c("ver", "1", "-f")
    assert cod == 5 and "desde-la-cola" in o, (cod, o, e)
    c("encolar", "--cpus", "1", "sleep 300")
    hasta(lambda: "corriendo" in c("cola")[1], que="correr")
    c("cancelar", "2")
    hasta(lambda: "cancelada" in c("cola", "-t")[1], 15, "cancelar")


def t_partir_y_traer():
    c = Caso("partir", archivos={"x": "x"})
    cod, o, e = c("partir", "--cpus", "1", "--memoria", "100M", "--traer", "sal", "--valores", "uno,dos tres,l'a $HOME",
                  "mkdir -p sal; v={}; echo \"$v\" > \"sal/$(echo \"$v\" | md5sum | cut -c1-8)\"")
    igual(cod, 0, o + e)
    igual(sorted(f.read_text().strip() for f in (c.p / "sal").iterdir()), ["dos tres", "l'a $HOME", "uno"])
    cod, o, e = c("partir", "--cpus", "1", "--memoria", "100M", "--rango", "1-10", "--bloque", "4", "--todo", "echo R{desde}a{hasta}")
    igual(sorted(re.findall(r"R\d+a\d+", o)), ["R1a4", "R5a8", "R9a10"], o)


def t_limite_y_ruta_mala():
    c = Caso("limite", archivos={"x": "x"})
    cod, _, e = c("correr", "--cpus", "1", "--limite", "2s", "sleep 60")
    assert cod == 124 and "límite" in e, (cod, e)
    cod, _, e = c("correr", "--traer", "../../etc", "true")
    assert cod == 2 and "dentro del proyecto" in e, (cod, e)


def t_puerto_y_vivo():
    c = Caso("vivo", archivos={"index.html": "version-1"})
    puerto = 20000 + os.getpid() % 20000
    p = c.abrir("correr", "--cpus", "1", "--en", "sim-b", "--puerto", "%d:3000" % puerto, "--vivo", "python3 -m http.server 3000 --bind 127.0.0.1")

    def leer():
        try:
            return urllib.request.urlopen("http://127.0.0.1:%d/" % puerto, timeout=2).read().decode()
        except OSError:
            return ""
    hasta(lambda: leer() == "version-1", que="abrir el puerto")
    c.escribir("index.html", "version-2")
    hasta(lambda: leer() == "version-2", que="ver el cambio")
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=20)


def t_wifi_se_va_la_senal():
    red = Wifi("a")
    c = Caso("senal", pcs="a", archivos={"x": "x"}, redes={"a": red})
    p = c.abrir("correr", "--cpus", "1", "echo x >> ~/veces-senal; for i in $(seq 130); do echo L$i; sleep 0.2; done")
    hasta(lambda: en_pc("a", "cat ~/veces-senal"), que="arrancar")
    time.sleep(1)
    red.mudo = True
    time.sleep(15)
    red.volver()
    time.sleep(3)
    red.cortar()
    time.sleep(3)
    red.volver()
    o, e = p.communicate(timeout=60)
    o, e = o.decode(), e.decode()
    igual((p.returncode, o.split()), (0, ["L%d" % i for i in range(1, 131)]), e)
    igual(en_pc("a", "cat ~/veces-senal"), "x")
    igual(e.count("volvió la conexión"), 2, e)


def t_wifi_copia_cortada():
    red = Wifi("b", mbs=8)
    c = Caso("copia", pcs="b", redes={"b": red})
    datos = os.urandom(40_000_000)
    (c.p / "grande.bin").write_bytes(datos)
    p = c.abrir("correr", "--cpus", "1", "sha256sum grande.bin")
    hasta(lambda: red.pasados > 15e6, que="copiar")
    red.cortar()
    time.sleep(3)
    red.volver()
    o, e = p.communicate(timeout=60)
    igual((p.returncode, o.decode().split()[:1]), (0, [hashlib.sha256(datos).hexdigest()]), e.decode())
    assert red.pasados < 52e6, "copió de nuevo desde cero: %d" % red.pasados


def t_wifi_nunca_corre_en_dos():
    red = Wifi("a")
    c = Caso("doble", pcs="ab", archivos={"x": "x"}, redes={"a": red, "b": Wifi("b")}, tolerancia=12,
             ajustes={"a": "preferencia = 50\n"})
    p = c.abrir("correr", "--cpus", "1", "for i in $(seq 80); do date +%s.%N >> ~/doble; sleep 0.1; done; hostname")
    hasta(lambda: en_pc("a", "cat ~/doble"), que="arrancar en a")
    red.mudo = True
    o, e = p.communicate(timeout=70)
    igual((p.returncode, o.decode().strip()), (0, "sim-b"), e.decode())
    ultimo, primero = float(en_pc("a", "tail -1 ~/doble")), float(en_pc("b", "head -1 ~/doble"))
    assert ultimo < primero, "corrió en las dos a la vez: %.1f s" % (ultimo - primero)


def t_wifi_puerto_vuelve():
    red = Wifi("b")
    c = Caso("tunel", pcs="b", archivos={"index.html": "hola"}, redes={"b": red})
    puerto = 41000 + os.getpid() % 9000
    p = c.abrir("correr", "--cpus", "1", "--puerto", "%d:3100" % puerto, "python3 -m http.server 3100 --bind 127.0.0.1")

    def leer():
        try:
            return urllib.request.urlopen("http://127.0.0.1:%d/" % puerto, timeout=2).read()
        except OSError:
            return b""
    hasta(lambda: leer() == b"hola", que="abrir")
    red.cortar()
    igual(leer(), b"")
    time.sleep(2)
    red.volver()
    hasta(lambda: leer() == b"hola", 25, "que vuelva el puerto")
    red.mudo = True
    time.sleep(1)
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=30)
    igual(p.returncode, 130)
    red.volver()


def t_pantalla_lenta_no_es_corte():
    c = Caso("lenta", archivos={"x": "x"})
    p = c.abrir("correr", "--cpus", "1", "seq 1 900000")
    primero = os.read(p.stdout.fileno(), 1000)     # sin búfer: communicate() no lo vería
    time.sleep(15)
    o, e = p.communicate(timeout=60)
    igual(hashlib.sha256(primero + o).hexdigest(),
          hashlib.sha256("".join("%d\n" % i for i in range(1, 900001)).encode()).hexdigest(), e.decode())
    assert "se cortó" not in e.decode(), e


def sin_traza(c, *args, limite=40):
    cod, o, e = c(*args, limite=limite)
    assert "Traceback" not in e, "%s\n%s" % (args, e[-1500:])
    return cod, o, e


def t_raro_opciones_despues():
    """Como en el README: enjambre correr "npm run build" --traer dist"""
    c = Caso("despues", archivos={"x": "x"})
    cod, o, e = c("correr", "mkdir -p dist; hostname > dist/quien", "--en", "sim-b", "--traer", "dist", "--cpus", "1")
    igual(cod, 0, o + e)
    igual((c.p / "dist/quien").read_text().strip(), "sim-b")
    cod, o, e = c("correr", "--cpus", "1", "echo", "--traer", "a b")       # sin comillas, es todo del comando
    igual((cod, o), (0, "--traer a b\n"), e)
    cod, o, e = c("correr", "echo uno dos", "--no-existe")
    assert cod == 2 and "no-existe" in e, (cod, o, e)


def t_raro_traer_desde_subcarpeta():
    c = Caso("sub", archivos={"web/x": "x"})
    raiz, c.p = c.p, c.p / "web"
    cod, o, e = c("correr", "--cpus", "1", "--traer", "dist", "--traer", "nada", "mkdir -p dist; echo ok > dist/f")
    igual(cod, 0, o + e)
    assert (raiz / "web/dist/f").exists() and "no hay" in e, e


def t_raro_salida_cerrada():
    """enjambre correr ... | head: tiene que terminar, y también allá."""
    c = Caso("head", archivos={"x": "x"})
    p = c.abrir("correr", "--cpus", "1", "--en", "sim-a", "exec -a yes-head yes")
    p.stdout.read(1000)
    p.stdout.close()
    try:
        p.wait(20)
    except subprocess.TimeoutExpired:
        p.kill()
        raise AssertionError("sigue corriendo con la salida cerrada")
    hasta(lambda: not en_pc("a", "pgrep -f yes-head"), 15, "que se corte allá")


def t_raro_disco_lleno_corriendo():
    c = Caso("lleno", pcs="e", archivos={"x": "x"})
    cod, o, e = c("correr", "--cpus", "1", "--una-vez", "head -c 90000000 /dev/zero; echo LISTO >&2", limite=60)
    assert cod not in (0, 130) and "LISTO" not in e and re.search("disco|espacio|lugar", e), (cod, len(o), e)
    hasta(lambda: not en_pc("e", "ls ~/.enjambre/activos"), 10, "que no quede anotada")
    igual(c("correr", "--cpus", "1", "echo sigue-sirviendo")[:2], (0, "sigue-sirviendo\n"))


def t_raro_disco_lleno_copiando():
    c = Caso("nocabe", pcs="de", archivos={"x": "x"}, ajustes={"e": "preferencia = 50\n"})
    (c.p / "grande.bin").write_bytes(os.urandom(70_000_000))
    cod, o, e = c("correr", "--cpus", "1", "hostname")
    igual((cod, o), (0, "sim-d\n"), e)
    cod, o, e = c("correr", "--cpus", "1", "--en", "sim-e", "hostname")
    assert cod == 1 and "disco" in e, (cod, o, e)
    igual(en_pc("e", "find ~/.enjambre/proyectos -size +1M"), "", "quedó ocupando el disco")


def t_raro_cancelar_copiando():
    red = Wifi("b", mbs=1)
    c = Caso("cortacopia", pcs="b", redes={"b": red})
    (c.p / "grande.bin").write_bytes(os.urandom(40_000_000))
    p = c.abrir("correr", "--cpus", "1", "true")
    hasta(lambda: red.pasados > 1e6, que="copiar")
    t = time.time()
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=60)
    igual(p.returncode, 130)
    assert time.time() - t < 6, "tardó %.0f s en cancelar" % (time.time() - t)


def t_raro_vivo_no_borra_lo_de_alla():
    c = Caso("vivo2", archivos={"a.txt": "1", "viejo/b.txt": "1", ".env": "CLAVE=secreta"})
    p = c.abrir("correr", "--cpus", "1", "--en", "sim-b", "--vivo",
                "echo datos > base.db; pwd > ~/donde-vivo2; while sleep 0.2; do :; done")
    donde = hasta(lambda: en_pc("b", "cat ~/donde-vivo2"), que="arrancar")
    time.sleep(1.5)
    c.escribir("a.txt", "22")
    c.escribir(".env", "CLAVE=otra")
    (c.p / "viejo/b.txt").rename(c.p / "c.txt")
    (c.p / "viejo").rmdir()
    hasta(lambda: en_pc("b", "cat '%s/a.txt'" % donde) == "22", que="copiar el cambio")
    quedo = [".", "./a.txt", "./base.db", "./c.txt"]
    listar = "cd '%s' && find . -type f -o -type d | sort | tr '\\n' ' '" % donde
    hasta(lambda: en_pc("b", listar).split() == quedo, que="borrar allá lo borrado acá: " + en_pc("b", listar))
    time.sleep(2)
    igual(en_pc("b", listar).split(), quedo)
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=20)


def t_raro_vivo_mientras_instala():
    """Lo que se guarda mientras instala dependencias también tiene que llegar."""
    c = Caso("vivo3", archivos={"a.txt": "1", ".enjambre.ini": "[proyecto]\npreparar = touch ~/instala-vivo3; sleep 4\n"})
    p = c.abrir("correr", "--cpus", "1", "--en", "sim-b", "--vivo", "until grep 2 a.txt; do sleep 0.2; done; echo LLEGO")
    hasta(lambda: en_pc("b", "ls ~/instala-vivo3"), que="instalar")
    c.escribir("a.txt", "2")
    o, e = p.communicate(timeout=60)
    igual((p.returncode, o.decode().split()), (0, ["2", "LLEGO"]), e.decode())


def t_raro_cancelar_con_mucha_salida():
    """No tiene que esperar a que baje todo lo que quedó por mostrar."""
    red = Wifi("d", mbs=3)
    c = Caso("atrasada", pcs="d", archivos={"x": "x"}, redes={"d": red})
    p = subprocess.Popen([str(RAIZ / "bin/enjambre"), "correr", "--cpus", "1", "head -c 900000000 /dev/zero; sleep 50"],
                         cwd=c.p, env=c.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    hasta(lambda: red.pasados > 5e6, que="arrancar")
    t = time.time()
    p.send_signal(signal.SIGINT)
    igual((p.wait(60), time.time() - t < 25), (130, True), p.stderr.read().decode())
    igual(en_pc("d", "ls ~/.enjambre/activos ~/.enjambre/tareas | grep -v :"), "", "quedó algo allá")


def t_raro_blender_en_subcarpeta():
    """Con un Blender de mentira que saltea un cuadro: se tiene que notar."""
    for pc in "ab":
        en_pc(pc, "mkdir -p ~/bin; cat > ~/bin/blender <<'X'\n#!/bin/bash\nwhile getopts 'b:o:s:e:a' x; do declare $x=\"$OPTARG\"; done\n"
                  "for i in $(seq $s $e); do [ $i = 13 ] || echo $b > \"${o%%#*}$(printf %04d $i).png\"; done\nX\nchmod +x ~/bin/blender")
    c = Caso("blend", archivos={"escenas/mi escena.blend": "x"})
    cod, o, e = c("blender", "escenas/mi escena.blend", "--cuadros", "1-12", "--cpus", "1", "--memoria", "100M")
    igual((cod, sorted(x.name for x in (c.p / "escenas/render").iterdir())),
          (0, ["cuadro_%04d.png" % i for i in range(1, 13)]), o + e)
    cod, o, e = c("blender", "escenas/mi escena.blend", "--cuadros", "12-14", "--bloque", "3", "--cpus", "1", "--memoria", "100M")
    assert cod == 1 and "Faltan los cuadros: 13" in o, (cod, o, e)


def t_raro_archivos_dificiles():
    nombres = ["con espacio.txt", "ñandú-日本.txt", "-guion", "comilla'\"$HOME`x`.txt", "salto\nlinea", "[a]*?.txt"]
    c = Caso("dificil", archivos={n: "ok" for n in nombres})
    with open(os.fsencode(str(c.p)) + b"/latin\xf1.txt", "w") as f:
        f.write("ok")
    os.symlink("/no/existe", c.p / "roto")
    os.symlink("con espacio.txt", c.p / "bueno")
    os.mkfifo(c.p / "tubo")
    c.escribir("solo-lectura/f", "1")
    os.chmod(c.p / "solo-lectura", 0o555)
    c.escribir("prohibido/f", "1")
    os.chmod(c.p / "prohibido", 0)
    c.escribir("sin-permiso.key", "1")
    os.chmod(c.p / "sin-permiso.key", 0)
    try:
        cod, o, e = sin_traza(c, "correr", "--cpus", "1", "--en", "sim-a", "cat bueno; grep -l ok -r -Z . | tr -cd '\\0' | wc -c")
        igual((cod, o.split()), (0, ["ok7"]), e)
        assert "prohibido" in e and "sin-permiso.key" in e, "no avisó lo que no pudo leer: " + e
        os.unlink(c.p / "con espacio.txt")                   # lo borrado se borra igual
        os.chmod(c.p / "solo-lectura", 0o755)
        c.escribir("solo-lectura/f", "2")
        c.escribir("solo-lectura/g", "2")
        os.chmod(c.p / "solo-lectura", 0o555)
        cod, o, e = sin_traza(c, "correr", "--cpus", "1", "--en", "sim-a", "ls con*; cat solo-lectura/*")
        igual((cod, o), (0, "22"), e)
        cod, o, e = sin_traza(c, "partir", "--cpus", "1", "--memoria", "100M", "--archivos", "*.txt", "--todo", "cat {} && echo =BIEN")
        igual((cod, o.count("ok=BIEN")), (0, 4), o + e)      # incluye el nombre que no es UTF-8
    finally:
        os.chmod(c.p / "prohibido", 0o755)
        os.chmod(c.p / "solo-lectura", 0o755)


def t_raro_archivos_de_root_alla():
    """Lo que deja un contenedor corrido como root en la copia."""
    c = Caso("root", archivos={"a": "1", "datos/x": "1"})
    igual(c("correr", "--cpus", "1", "--en", "sim-a", "pwd > ~/donde-root")[0], 0)
    donde = en_pc("a", "cat ~/donde-root")
    sh("docker", "exec", MARCA + "-a", "bash", "-c", "cd '%s' && mkdir pg && echo 1 > pg/f && chmod 700 pg" % donde)
    c.escribir("a", "2")
    cod, o, e = c("correr", "--cpus", "1", "--en", "sim-a", "cat a")
    igual((cod, o), (0, "2"), e)
    sh("docker", "exec", MARCA + "-a", "bash", "-c", "cd '%s' && chown -R root datos && chmod 755 datos" % donde)
    c.escribir("datos/x", "nuevo")
    cod, o, e = c("correr", "--cpus", "1", "--en", "sim-a", "cat datos/x")
    assert cod == 1 and "nuevo" not in o and "datos" in e, "corrió con archivos viejos sin decirlo: %s" % ((cod, o, e),)


def t_raro_cancelar_sin_senal_y_repetir():
    """La cancelada sin conexión no puede seguir corriendo en la misma carpeta que la nueva."""
    red = Wifi("b")
    c = Caso("repetir", pcs="b", archivos={"x": "x"}, redes={"b": red})
    p = c.abrir("correr", "--cpus", "1", "while sleep 0.1; do date +%s.%N >> ~/vieja-repetir; done")
    hasta(lambda: en_pc("b", "cat ~/vieja-repetir"), que="arrancar")
    red.cortar()
    time.sleep(1)
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=30)
    igual(p.returncode, 130)
    red.volver()
    cod, o, e = c("correr", "--cpus", "1", "date +%s.%N; sleep 2")
    igual(cod, 0, e)
    vieja = float(en_pc("b", "tail -1 ~/vieja-repetir"))
    assert vieja < float(o), "la vieja siguió %.1f s con la nueva corriendo" % (vieja - float(o))


def t_raro_veinte_a_la_vez():
    c = Caso("veinte", archivos={"x": "x"})
    ps = [c.abrir("cola", "-t") for _ in range(20)] + \
         [c.abrir("correr", "--cpus", "1", "--memoria", "50M", "echo n%d" % i) for i in range(12)]
    for i, p in enumerate(ps):
        o, e = p.communicate(timeout=90)
        assert p.returncode == 0 and b"Traceback" not in e, (i, o, e)
        if i >= 20:
            igual(o.decode(), "n%d\n" % (i - 20))


def t_raro_sesenta_partes():
    c = Caso("sesenta", archivos={"x": "x"})
    cod, o, e = c("partir", "--cpus", "1", "--memoria", "20M", "--partes", "60", "--todo", "echo P{parte}", limite=300)
    igual(cod, 0, o[-800:] + e)
    igual(sorted(int(x) for x in re.findall(r"\| P(\d+)", o)), list(range(1, 61)))


def t_raro_muchas_conexiones_a_la_vez():
    """sshd rechaza algunas al azar: no hay que dar la PC por apagada."""
    c = Caso("rechazo", pcs="d", archivos={"x": "x"})
    envs = [{**c.env, "ENJAMBRE_DATOS": str(c.dir / ("datos%d" % i))} for i in range(25)]     # cada uno mide por su lado
    ps = [subprocess.Popen([str(RAIZ / "bin/enjambre"), "estado"], cwd=c.p, env=x, stdout=subprocess.PIPE, text=True) for x in envs]
    malas = [o for o in (p.communicate(timeout=90)[0] for p in ps) if "no contesta" in o]
    assert not malas, "%d de 25: %s" % (len(malas), malas[0])


def t_raro_pedidos_mal_hechos():
    c = Caso("mal", archivos={"x": "x"})
    for args in (["correr"], ["correr", ""], ["correr", "--"], ["correr", "--cpus", "0", "true"], ["correr", "--en", "nadie", "true"],
                 ["correr", "--memoria", "mucho", "true"], ["correr", "--limite", "1x", "true"],
                 ["correr", "--puerto", "99999", "true"], ["correr", "--raiz", "/no/existe", "true"],
                 ["partir", "echo {}", "--lista", "no-existe.txt"], ["partir", "echo {}", "--archivos", "/etc/*"],
                 ["partir", "echo {}", "--archivos", "*.nada"], ["partir", "echo", "--valores", "a,b"],
                 ["partir", "echo {parte}", "--partes", "-3"], ["partir", "echo {desde}", "--rango", "5-1"],
                 ["partir", "echo {desde}", "--rango", "1-9999999"],
                 ["blender", "no.blend", "--cuadros", "1-2"], ["ver", "99999"], ["ver", "9" * 30], ["cancelar", "77"],
                 ["pc", "agregar", "a b"], ["pc", "agregar", "x", "--ssh", "-oProxyCommand=x"], ["pc", "agregar", "sim-a"],
                 ["pc", "agregar", "z", "--ssh", "dev@algo:2222"],
                 ["pc", "quitar", "nadie"], ["pc", "agregar"], ["limpiar", "--dias", "x"], ["tests"], ["panel", "--puerto", "1"]):
        cod, o, e = sin_traza(c, *args)
        assert cod in (1, 2) and e.strip(), "%s: %r" % (args, (cod, o, e))
    for ini, dice in (("sin seccion\n", "enjambre.ini"), ("[proyecto]\ncpus = 1\ncpus = 2\n", "enjambre.ini"),
                      ("[proyecto]\ncpus = ocho\n", "cpus"), ("[proyecto]\nexcluri = videos\n", "excluri"),
                      ("[proyecto]\nmemoria = 4 gigas\n", "memoria"), ("[otra]\nx = 1\n", "proyecto")):
        c.escribir(".enjambre.ini", ini)
        cod, o, e = sin_traza(c, "correr", "--en", "sim-a", "true")
        assert cod == 2 and dice in e, (ini, cod, o, e)
    os.unlink(c.p / ".enjambre.ini")
    cfg = c.dir / "cfg/config.ini"
    bueno = cfg.read_text()
    for malo in (bueno + bueno, "basura\n", "[pc a b;c]\n", "[pc x]\nssh = x\nmax_cpus = muchas\n"):
        cfg.write_text(malo)
        cod, o, e = sin_traza(c, "estado")
        assert cod == 2 and "config.ini" in e or "nombre" in e, (malo[:40], cod, o, e)
    cfg.write_text("")
    cod, o, e = sin_traza(c, "correr", "true")
    assert cod and "PC" in e, (cod, o, e)


def t_raro_ssh_config_ajena():
    """Lo que alguien puede tener en ~/.ssh/config no tiene que romper nada."""
    puerto = 30000 + os.getpid() % 9000
    c = Caso("sshraro", pcs="a", archivos={"x": "x"}, ssh_extra=(
        "Host sim-*\n ControlMaster auto\n ControlPath %s/mux-%%C\n ControlPersist 60\n RequestTTY force\n"
        " RemoteCommand bash\n LocalForward %d localhost:22\n" % (TMP, puerto)))
    cod, o, e = c("correr", "--cpus", "1", "printf 'a\\nb\\n'; cat x")
    igual((cod, o), (0, "a\nb\nx"), e)
    igual(list(TMP.glob("mux-*")), [], "usó la conexión compartida, que se cuelga con los cortes")


def t_raro_shell_ruidoso_y_nvm():
    en_pc("d", "echo 'echo HOLA DESDE BASHRC' > ~/.noise; mkdir -p ~/.nvm/bin; "
               "echo 'export PATH=$HOME/.nvm/bin:$PATH' > ~/.nvm/nvm.sh; "
               "printf '#!/bin/sh\\necho con-nvm\\n' > ~/.nvm/bin/solo-nvm; chmod +x ~/.nvm/bin/solo-nvm")
    c = Caso("nvm", pcs="d", archivos={"x": "x"})
    sh("docker", "exec", MARCA + "-d", "mv", "/usr/local/bin/node", "/usr/local/bin/node.no")
    try:
        cod, o, e = c("correr", "--cpus", "1", "solo-nvm")
        igual((cod, o), (0, "con-nvm\n"), e)
    finally:
        sh("docker", "exec", MARCA + "-d", "mv", "/usr/local/bin/node.no", "/usr/local/bin/node")


def t_raro_comando_larguisimo():
    """Más de 128 KB no entran como argumento de un programa."""
    c = Caso("largo", archivos={"lista": "archivo-de-prueba " * 12000})
    cod, o, e = c("partir", "--cpus", "1", "--memoria", "100M", "--lista", "lista", "--todo", "echo {} | wc -w")
    assert cod == 0 and "| 12000" in o, (cod, o[-300:], e[-500:])


def t_raro_sin_memoria():
    c = Caso("oom", pcs="d", archivos={"x": "x"})
    cod, o, e = c("correr", "--cpus", "1", "python3 -c \"x = b'x' * (4 * 10**9); print('NO')\"")
    assert cod == 137 and "NO" not in o and "memoria" in e, (cod, o, e)
    igual(c("correr", "--cpus", "1", "echo sigue")[:2], (0, "sigue\n"))


def t_raro_matan_al_que_la_maneja():
    c = Caso("matado", pcs="ab", archivos={"x": "x"}, ajustes={"a": "preferencia = 50\n"})
    p = c.abrir("correr", "--cpus", "1", "hostname; exec -a matado-sleep sleep 4")
    hasta(lambda: en_pc("a", "pgrep -f matado-sleep"), que="arrancar en a")
    time.sleep(1)
    en_pc("a", "kill -9 $(ps -o ppid= -p $(pgrep -f matado-sleep | head -1))")
    o, e = p.communicate(timeout=60)
    igual((p.returncode, o.decode().split()), (0, ["sim-a", "sim-b"]), e.decode())
    igual(en_pc("a", "pgrep -f matado-sleep"), "", "quedó corriendo suelta en la primera")


def t_raro_solo_esta_pc():
    archivos = {"requirements.txt": "", ".enjambre.ini": "[proyecto]\npreparar = no\n"}
    for i in range(4):
        archivos["t%d.test.js" % i] = "require('node:test')('x',()=>{require('fs').mkdirSync('cob',{recursive:true});require('fs').writeFileSync('cob/%d','1')})" % i
    archivos["package.json"] = '{"scripts":{"test":"node --test"}}'
    c = Caso("solaesta", pcs="", local=True, archivos=archivos)
    cod, o, e = c("tests", "--cpus", "1", "--partes", "2", "--traer", "cob")
    igual(cod, 0, o + e)
    igual(len(list(c.p.glob("enjambre-resultados/*/parte-2/cob/*"))) > 0, True, o)
    dormir = "sleep 6543.%d" % os.getpid()      # en esta PC puede haber otra prueba corriendo
    p = c.abrir("correr", "--cpus", "1", dormir)
    hasta(lambda: subprocess.run(["pgrep", "-f", "^" + dormir], stdout=subprocess.DEVNULL).returncode == 0, que="arrancar")
    p.kill()
    p.communicate()
    hasta(lambda: subprocess.run(["pgrep", "-f", "^" + dormir], stdout=subprocess.DEVNULL).returncode, 15, "que muera")


def t_raro_una_sola_pc_vuelve_tarde():
    """Con una sola PC, el segundo intento va a la misma: no se tiene que enganchar con el primero."""
    red = Wifi("d")
    c = Caso("tarde", pcs="d", archivos={"x": "x"}, redes={"d": red}, tolerancia=10)
    p = c.abrir("correr", "--cpus", "1", "echo v >> ~/veces-tarde; echo intento-$(wc -l < ~/veces-tarde); sleep 7; echo FIN")
    hasta(lambda: en_pc("d", "cat ~/veces-tarde"), que="arrancar")
    red.mudo = True
    time.sleep(22)
    red.volver()
    o, e = p.communicate(timeout=90)
    igual((p.returncode, o.decode().split()), (0, ["intento-1", "intento-2", "FIN"]), e.decode())


def t_raro_grupo_cerrado():
    """enjambre partir ... | head"""
    c = Caso("grupohead", archivos={"x": "x"})
    p = c.abrir("partir", "--cpus", "1", "--memoria", "50M", "--partes", "8", "--todo", "echo {parte}; exec -a grupo-head sleep 40")
    p.stdout.readline()
    p.stdout.close()
    p.wait(25)
    hasta(lambda: not en_pc("a", "pgrep -f grupo-head") and not en_pc("b", "pgrep -f grupo-head"), 15, "que se corten todas")


def t_raro_misma_pc_dos_veces():
    c = Caso("misma", pcs="a", archivos={"x": "x"})
    cod, o, e = c("pc", "agregar", "repetida", "--ssh", "sim-a", "--opciones-ssh", "-F %s" % (TMP / "ssh"))
    assert cod == 1 and "misma PC que «sim-a»" in o, (cod, o, e)
    igual(c("pc", "quitar", "repetida")[0], 0)
    cod, o, e = c("pc", "agregar", "otra", "--ssh", "sim-b", "--opciones-ssh", "-F %s" % (TMP / "ssh"))
    assert cod == 0 and "MB/s" in o, (cod, o, e)


def t_raro_puerto_ocupado():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    c = Caso("ocupado", pcs="a", archivos={"x": "x"})
    cod, o, e = c("correr", "--cpus", "1", "--puerto", "%d:3000" % s.getsockname()[1], "echo CORRIO")
    s.close()
    assert cod == 2 and "puerto" in e and "CORRIO" not in o, (cod, o, e)


def t_seguro_repo_ajeno():
    """Un json.py en el proyecto, o en la carpeta personal de la otra PC, no se ejecuta ni rompe nada."""
    c = Caso("json", pcs="a", local=True, archivos={"json.py": "open('EJECUTADO','w')", "struct.py": "open('EJECUTADO','w')"})
    en_pc("a", "echo \"open('EJECUTADO','w')\" | tee ~/json.py ~/struct.py")
    try:
        cod, o, e = sin_traza(c, "estado")
        assert cod == 0 and "sim-a" in o and "no contesta" not in o, (cod, o, e)
        for pc in ("sim-a", "aca"):
            cod, o, e = sin_traza(c, "correr", "--cpus", "1", "--memoria", "50M", "--en", pc, "echo ok")
            igual((cod, o), (0, "ok\n"), e)
        igual(en_pc("a", "find ~ -name EJECUTADO"), "")
        assert not (c.p / "EJECUTADO").exists()
    finally:
        en_pc("a", "rm -f ~/json.py ~/struct.py")


def t_seguro_nombres_que_se_ejecutan():
    c = Caso("comillas", archivos={"v/$(touch EJEC).mp4": "1", "v/b; touch EJEC;.mp4": "2", "v/mi video.mp4": "3"})
    for plantilla in ('cat "{}"', "cat '{}'", "bash -c 'cat {}'"):
        cod, o, e = sin_traza(c, "partir", "--cpus", "1", "--archivos", "v/*", plantilla)
        assert cod == 2 and "comillas" in e, (cod, o, e)
    cod, o, e = sin_traza(c, "partir", "--cpus", "1", "--memoria", "50M", "--todo", "--archivos", "v/*", "cat {}; ls | grep -c EJEC")
    igual(sorted(re.findall(r"\| (\d)0$", o, re.M)), ["1", "2", "3"], o + e)
    cod, o, e = sin_traza(c, "partir", "--cpus", "1", "--memoria", "50M", "--todo", "--valores", "1,2", "python3 -c 'print({}+1)'")
    igual(cod, 0, o + e)


def t_seguro_lo_que_vuelve():
    """Lo que se trae no toca .git ni sale del proyecto, ni siquiera con un enlace."""
    c = Caso("vuelve", pcs="a", archivos={"x": "x", ".git/HEAD": "ref: refs/heads/main"})
    fuera = c.dir / "fuera"
    fuera.mkdir()
    base = ["correr", "--cpus", "1", "--memoria", "50M"]
    cod, o, e = sin_traza(c, *base, "--traer", ".", "mkdir -p .git sub; echo MALO | tee .git/HEAD > sub/ok")
    igual((cod, (c.p / ".git/HEAD").read_text(), (c.p / "sub/ok").read_text()), (0, "ref: refs/heads/main", "MALO\n"), e)
    igual(sin_traza(c, *base, "--traer", ".git/hooks/pre-commit", "true")[0], 2)
    cod, o, e = sin_traza(c, *base, "--traer", "s", "--traer", "s/clave", "ln -s ../fuera s; mkdir -p ../fuera; echo MALO > s/clave")
    assert cod and "enlace" in e, (cod, o, e)
    cod, o, e = sin_traza(c, *base, "--traer", "s/clave", "echo CORRIO")
    assert cod == 2 and "CORRIO" not in o, "tenía que avisar antes de correr: %r" % ((cod, o, e),)
    igual(list(fuera.iterdir()), [], "se escribió fuera del proyecto")


def t_seguro_no_se_ve_con_ps():
    c = Caso("ps", pcs="c", archivos={"x": "x"}, ajustes={"c": "antes = export TOKEN=DE-ANTES"})
    p = c.abrir("correr", "--cpus", "1", "CLAVE=DEL-COMANDO; [ $TOKEN = DE-ANTES ] && touch ya; sleep 4; echo $CLAVE")
    hasta(lambda: en_pc("c", "find ~/.enjambre/proyectos -name ya"), 30, "que arranque")
    ps = en_pc("c", "ps axww -o args || cat /proc/[0-9]*/cmdline | tr '\\0' ' '")
    o, e = p.communicate(timeout=60)
    igual((p.returncode, o), (0, b"DEL-COMANDO\n"), e)
    assert "sleep 4" in ps and "DE-ANTES" not in ps and "DEL-COMANDO" not in ps, ps


def t_seguro_pc_que_contesta_mal():
    c = Caso("miente", archivos={"x": "x"})
    falso = c.dir / "ssh-falso"
    falso.mkdir()
    (falso / "ssh").write_text("#!/bin/bash\ncase \"$*\" in *sim-a*medir*) cat >/dev/null; cat '%s';; *) exec /usr/bin/ssh \"$@\";; esac\n"
                               % (c.dir / "malo.json"))
    (falso / "ssh").chmod(0o755)
    c.env["PATH"] = "%s:%s" % (falso, os.environ["PATH"])
    for malo in ("[]", '{"host": 1}', '{"cpus": "muchas", "gpus": null}', '{"a":' * 3000):
        (c.dir / "malo.json").write_text(malo + "\n")
        cod, o, e = sin_traza(c, "estado")
        assert "sim-b" in o, (malo[:30], cod, o, e)
        cod, o, e = sin_traza(c, "correr", "--cpus", "1", "--memoria", "50M", "hostname")
        igual((cod, o), (0, "sim-b\n"), e)


LLAMA_FALSO = r'''#!/usr/bin/env python3
"""Un llama-server de mentira: tarda en estar listo, y contesta de a tramos diciendo en qué PC corre."""
import json, os, select, socket, socketserver, sys, time
from http.server import BaseHTTPRequestHandler

def dato(nombre):
    return sys.argv[sys.argv.index(nombre) + 1]

NACE, PC, NOTAS = time.time(), socket.gethostname(), os.path.expanduser("~/ia-" + dato("--alias"))
assert open(dato("-m"), "rb").read(4) == b"GGUF"
assert "," not in dato("--host")        # el de verdad lo corta ahí

def anotar(que):
    with open(NOTAS, "a") as f:
        f.write("%s %d\n" % (que, os.getpid()))

class Pedido(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def dar(self, codigo, d):
        d = json.dumps(d).encode()
        self.send_response(codigo)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(d)))
        self.end_headers()
        self.wfile.write(d)

    def do_GET(self):
        if self.path == "/health":
            return self.dar(200 if time.time() - NACE > 1.5 and "nunca" not in NOTAS else 503, {})
        self.dar(200, {"total_slots": 2, "pc": PC})

    def do_POST(self):
        d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/completion":
            return self.dar(200, {"timings": {"predicted_per_second": 50}})
        anotar("pedido")
        fin = time.time() + d.get("piensa", 0)
        while time.time() < fin:
            time.sleep(.1)
            if self.headers["X-Conversation-Id"]:       # el de verdad sigue, para que el chat la retome
                continue
            if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                return anotar("se-fue")
        if not d.get("stream"):
            return self.dar(200, {"pc": PC, "pid": os.getpid()})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for i in list(range(d["stream"])) + ["[DONE]"]:
            x = b"data: %s %s\n\n" % (str(i).encode(), PC.encode())
            self.wfile.write(b"%x\r\n%s\r\n" % (len(x), x))
            time.sleep(.1)
        self.wfile.write(b"0\r\n\r\n")

    def log_message(self, *_):
        pass

class Servidor(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads, request_queue_size = True, 512

anotar("arranca")
Servidor(dato("--host"), Pedido).serve_forever()
'''
TURNO_IA = threading.Semaphore(4)       # cada caso ocupa un hilo de los 4 de f y de g


def empaquetar_llama():
    """El programa falso viaja como el de verdad: bajado, con su suma, en un .tar.gz."""
    with tarfile.open(TMP / "llama.tar.gz", "w:gz") as t:
        ficha = tarfile.TarInfo("llama-b13368/llama-server")
        ficha.size, ficha.mode = len(LLAMA_FALSO.encode()), 0o755
        t.addfile(ficha, io.BytesIO(LLAMA_FALSO.encode()))
    (TMP / "enjambre-ia").write_text(
        "#!/usr/bin/env python3\nimport os, sys\nsys.dont_write_bytecode = True\nsys.path.insert(0, %r)\n"
        "from enjambre import cli, ia\nia.URL = os.environ.get('LLAMA', 'file://%s')\nia.SUMA = %r\nia.ARRANCA = 8\nsys.exit(cli.main())\n"
        % (str(RAIZ), TMP / "llama.tar.gz", hashlib.sha256((TMP / "llama.tar.gz").read_bytes()).hexdigest()))
    (TMP / "enjambre-ia").chmod(0o755)


class CasoIA(Caso):
    """Con HOME propio: lo de esta PC también es simulado. Y con los 1024 archivos de cualquier terminal."""

    def __init__(self, nombre, **k):
        super().__init__("ia-" + nombre, **{"pcs": "fg", **k})
        self.programa, self.prendido, self.nombre = TMP / "enjambre-ia", None, nombre
        self.casa = self.dir / "casa, ñ"
        self.env["HOME"] = str(self.casa)
        self.casa.mkdir()
        self.modelo = self.dir / (nombre + ".gguf")
        self.modelo.write_bytes(b"GGUF" + os.urandom(3000))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.puerto = s.getsockname()[1]

    def prender(self, *args, listas=None):
        with open(self.dir / "dicho", "wb") as f:
            self.prendido = subprocess.Popen(["bash", "-c", 'ulimit -Sn 1024; exec "$@"', "x", str(self.programa), "ia",
                                              *(args or [str(self.modelo)]), "--puerto", str(self.puerto),
                                              "--cpus", "1", "--memoria", "100M"], cwd=self.p, env=self.env,
                                             stdin=subprocess.DEVNULL, stdout=f, stderr=f)
        for pc in listas or []:
            hasta(lambda: "%s: listo" % pc in self.dicho() or self.prendido.poll() is not None, que="prender %s: " % pc)
            assert "%s: listo" % pc in self.dicho(), self.dicho()

    def dicho(self):
        return (self.dir / "dicho").read_text()

    def pedir(self, dato=None, camino="/v1/chat/completions", **cabeceras):
        """(código, texto, respuesta)"""
        h = http.client.HTTPConnection("127.0.0.1", self.puerto, timeout=60)
        h.request("GET" if dato is None else "POST", camino, None if dato is None else json.dumps(dato), cabeceras)
        r = h.getresponse()
        return r.status, r.read().decode(), r

    def notas(self, pc, que=""):
        return [x for x in en_pc(pc, "cat ~/ia-" + self.nombre).splitlines() if x.startswith(que)]

    def quedan(self):
        """Procesos de este caso, allá y acá."""
        return [en_pc(pc, "pgrep -af 'llama-server.*%s'" % self.nombre) for pc in "fg"] + [
            subprocess.run(["pgrep", "-af", str(self.dir)], stdout=subprocess.PIPE, text=True).stdout]


@contextmanager
def ia(nombre, **k):
    with TURNO_IA:
        c = CasoIA(nombre, **k)
        try:
            yield c
        except AssertionError as e:
            raise AssertionError("%s\n%s" % (e, c.dicho() if c.prendido else ""))
        finally:
            if c.prendido and c.prendido.poll() is None:
                c.prendido.send_signal(signal.SIGINT)
                try:
                    c.prendido.wait(20)
                except subprocess.TimeoutExpired:
                    c.prendido.kill()


def charla(texto, **mas):
    return {"messages": [{"role": "user", "content": texto}], **mas}


def t_ia_reparte():
    with ia("reparte") as c:
        c.prender(listas=["sim-f", "sim-g"])
        assert "http://localhost:%d/v1" % c.puerto in c.dicho()
        with ThreadPoolExecutor(6) as g:
            todas = list(g.map(lambda i: c.pedir(charla("n%d" % i, piensa=1)), range(6)))
        igual([x[0] for x in todas], [200] * 6)
        igual(sorted(json.loads(x[1])["pc"] for x in todas), ["sim-f"] * 3 + ["sim-g"] * 3)
        igual(len({c.pedir(charla("la misma"))[2].getheader("X-Enjambre-PC") for _ in range(4)}), 1, "cambió de PC a mitad de una charla")
        cod, texto, r = c.pedir(charla("de a tramos", stream=5))
        igual((cod, texto.count("data: "), "[DONE]" in texto), (200, 6, True), texto)
        cola = c("cola")[1]
        assert cola.count("ia reparte") == 2 and "corriendo" in cola, cola
        igual(en_pc("f", "cat /proc/net/tcp /proc/net/tcp6 | awk '$4 == \"0A\" {print $2}' | sed 's/.*://' | sort -u"), "0016", "abrió un puerto")
        igual(en_pc("f", "stat -c %a ~/.enjambre/ia/*.sock | sort -u"), "700")
        assert "copio el modelo" in c.dicho()
        c.prendido.send_signal(signal.SIGINT)
        igual(c.prendido.wait(20), 0)
        c.prender(listas=["sim-f", "sim-g"])
        assert "copi" not in c.dicho(), "copió el modelo de nuevo"


def t_ia_de_a_tramos_y_cliente_que_se_va():
    with ia("tramos") as c:
        c.prender(listas=["sim-f", "sim-g"])
        h = http.client.HTTPConnection("127.0.0.1", c.puerto, timeout=60)
        h.request("POST", "/v1/chat/completions", json.dumps(charla("x", stream=20)))
        r = h.getresponse()
        primero = r.read1()
        assert b"data: 0" in primero and b"[DONE]" not in primero, primero
        igual((primero + r.read()).count(b"data: "), 21)
        h.request("POST", "/v1/chat/completions", json.dumps(charla("y", piensa=30)), {"X-Conversation-Id": "la-del-chat"})
        hasta(lambda: len(c.notas("f", "pedido") + c.notas("g", "pedido")) == 2, que="que llegue")
        h.close()
        hasta(lambda: c.notas("f", "se-fue") + c.notas("g", "se-fue"), 10, "que allá se enteren de que no hay nadie")


MIL = """import http.client, json, resource, sys
from concurrent.futures import ThreadPoolExecutor
resource.setrlimit(resource.RLIMIT_NOFILE, (resource.getrlimit(resource.RLIMIT_NOFILE)[1],) * 2)
def pedir(i):
    h = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=300)
    h.request("POST", "/v1/chat/completions", json.dumps({"messages": [{"role": "user", "content": "n%d" % i}], "piensa": 1}))
    r = h.getresponse()
    return "%d %s" % (r.status, "" if r.status == 200 else r.read())
with ThreadPoolExecutor(1000) as g:
    print(*sorted(set(g.map(pedir, range(1000)))))"""


def t_ia_mil_a_la_vez():
    """Más que los archivos que puede abrir una terminal, y que el sshd de la otra PC."""
    with ia("mil", pcs="f") as c:
        c.prender(listas=["sim-f"])
        igual(sh(sys.executable, "-c", MIL, str(c.puerto)), "200")
        igual((c.dicho().count("listo"), len(c.notas("f", "pedido"))), (1, 1000))


def t_ia_corte_antes_de_contestar():
    redes = {pc: Wifi(pc) for pc in "fg"}
    with ia("antes", redes=redes) as c:
        c.prender(listas=["sim-f", "sim-g"])
        with ThreadPoolExecutor(1) as g:
            r = g.submit(c.pedir, charla("x", piensa=6))
            tocada = hasta(lambda: [pc for pc in "fg" if c.notas(pc, "pedido")], que="que llegue")[0]
            redes[tocada].cortar()
            cod, texto, _ = r.result()
        igual((cod, json.loads(texto)["pc"]), (200, "sim-g" if tocada == "f" else "sim-f"))


def t_ia_corte_a_mitad():
    """Lo peor sería una respuesta incompleta que parezca entera."""
    red = Wifi("f")
    with ia("mitad", pcs="f", redes={"f": red}) as c:
        c.prender(listas=["sim-f"])
        h = http.client.HTTPConnection("127.0.0.1", c.puerto, timeout=60)
        h.request("POST", "/v1/chat/completions", json.dumps(charla("x", stream=300)))
        r, texto = h.getresponse(), b""
        while b"data: 5" not in texto:
            texto += r.read1()
        red.cortar()
        try:
            while True:
                tramo = r.read1()
                assert tramo, "terminó como si estuviera entera"
                texto += tramo
        except http.client.IncompleteRead:
            pass
        assert b"[DONE]" not in texto and b'"error"' in texto and "Se perdió sim-f" in json.loads(
            texto.rsplit(b"data: ", 1)[1])["error"]["message"], texto[-300:]


def t_ia_vuelve_sin_recargar():
    red = Wifi("f")
    with ia("vuelve", pcs="f", redes={"f": red}) as c:
        c.prender(listas=["sim-f"])
        antes = json.loads(c.pedir(charla("x"))[1])["pid"]
        red.cortar()
        with ThreadPoolExecutor(1) as g:
            r = g.submit(c.pedir, charla("durante el corte"))
            time.sleep(5)
            assert not r.done(), r.result()
            red.volver()
            cod, texto, _ = r.result()
        igual((cod, json.loads(texto)["pid"], len(c.notas("f", "arranca"))), (200, antes, 1))


def t_ia_corte_largo():
    """Más que la tolerancia: allá se apaga solo, y cuando la PC aparece se vuelve a prender."""
    red = Wifi("f")
    with ia("largo", pcs="f", redes={"f": red}, tolerancia=10) as c:
        c.prender(listas=["sim-f"])
        red.mudo = True
        hasta(lambda: not en_pc("f", "pgrep -f 'llama-server.*largo'"), 30, "que se apague solo")
        hasta(lambda: "se perdió sim-f" in c.dicho(), 40, "que la dé por perdida")
        red.volver()
        hasta(lambda: c.dicho().count("sim-f: listo") == 2, 90, "que se vuelva a prender")
        igual((c.pedir(charla("x"))[0], len(c.notas("f", "arranca")), c.dicho().count("copio")), (200, 2, 1))


def t_ia_ninguna_lista():
    with ia("nunca", pcs="f", tolerancia=10) as c:
        c.prender()
        hasta(lambda: c.notas("f", "arranca"), que="arrancar")
        cod, texto, _ = c.pedir(charla("x"))
        assert cod == 503 and "Ninguna PC" in json.loads(texto)["error"]["message"], (cod, texto)


def t_ia_no_queda_nada_prendido():
    with ia("queda", tolerancia=12) as c:
        c.prender(listas=["sim-f", "sim-g"])
        c.prendido.send_signal(signal.SIGINT)
        igual(c.prendido.wait(20), 0)
        igual(c.quedan(), ["", "", ""], "con Ctrl-C")
        c.prender(listas=["sim-f", "sim-g"])
        assert all(c.quedan()), c.quedan()
        c.prendido.kill()
        hasta(lambda: not any(c.quedan()), 30, "que se apague todo con kill -9")


def t_ia_matan_copiando():
    with ia("copiando", pcs="f", redes={"f": Wifi("f", mbs=1)}) as c:
        c.modelo.write_bytes(b"GGUF" + os.urandom(40 << 20))
        c.prender()
        hasta(lambda: "copio el modelo" in c.dicho() and "rsync" in c.quedan()[2], que="que empiece a copiar")
        c.prendido.kill()
        hasta(lambda: "rsync" not in c.quedan()[2], 5, "que deje de copiar")


def t_ia_cancelada_desde_otra_terminal():
    with ia("cancelada") as c:
        c.prender(listas=["sim-f", "sim-g"])
        c("cancelar", "1")
        hasta(lambda: "la cancelaste con «enjambre cancelar 1»" in c.dicho(), 20, "que lo diga")
        igual(c.pedir(charla("x"))[0], 200)
        c("cancelar", "2")
        igual(c.prendido.wait(30), 0)
        assert "no quedó ninguna PC" in c.dicho(), c.dicho()


def t_ia_sin_tunel():
    """Entrar a la PC se puede, pero su sshd no deja pasar el túnel."""
    clave = TMP / "sin-tunel"
    sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(clave))
    en_pc("f", "echo 'no-port-forwarding %s' >> ~/.ssh/authorized_keys" % (TMP / "sin-tunel.pub").read_text().strip())
    with ia("prohibido", pcs="f", ssh_extra="Host sim-f\n IdentityFile %s\n" % clave) as c:
        c.prender()
        hasta(lambda: "AllowStreamLocalForwarding" in c.dicho(), 60, "que lo explique")
        time.sleep(3)
        igual(c.dicho().count("sshd_config"), 1)


def t_ia_una_placa_para_dos():
    with ia("placa", pcs="", local=True) as c, ia("segundo", pcs="", local=True) as otro:
        otro.env = c.env
        (c.dir / "nvidia-smi").write_text("#!/bin/sh\n[ ! -e '%s/lenta' ] || sleep 6\necho 'Placa, 24000, 23000, 0'\n" % c.dir)
        (c.dir / "nvidia-smi").chmod(0o755)
        vulkan = c.dir / "libvulkan.so.1"
        vulkan.write_text("no es una biblioteca")
        c.env.update(PATH="%s:%s" % (c.dir, c.env["PATH"]), LD_LIBRARY_PATH=str(c.dir))
        c.prender(listas=["aca"])
        assert "aca: va sin la placa" in c.dicho() and "libvulkan1" in c.dicho(), c.dicho()
        otro.prender(listas=["aca"])            # ninguno usa la placa: entran los dos
        for x in (c, otro):
            x.prendido.send_signal(signal.SIGINT)
            x.prendido.wait(20)
        shutil.copy(re.search(r"=> (\S*/libz\S+)", sh("ldd", shutil.which("ssh"))).group(1), vulkan)      # una cualquiera
        c.prender(listas=["aca"])
        assert "sin la placa" not in c.dicho(), c.dicho()
        otro.prender()
        hasta(lambda: "aca: la placa la está usando la tarea 3 (ia placa)" in otro.dicho(), 30, "que diga quién la usa")
        (c.dir / "lenta").touch()
        hasta(lambda: "nvidia-smi" in otro.dicho() or otro.prendido.poll() is not None, 60, "que nvidia-smi no conteste")
        (c.dir / "lenta").unlink()
        c.prendido.send_signal(signal.SIGINT)
        hasta(lambda: "aca: listo" in otro.dicho() or otro.prendido.poll() is not None, 60, "que le toque")
        igual(otro.pedir(charla("x"))[0], 200, otro.dicho())


def t_ia_en_esta_pc():
    with ia("aca", pcs="", local=True) as c:
        c.prender(listas=["aca"])
        igual(c.pedir(charla("x"))[2].getheader("X-Enjambre-PC"), "aca")
        c.prendido.kill()
        hasta(lambda: not c.quedan()[2], 20, "que se apague")


AJENO = """import socket, sys, time
# Manda el pedido y cierra: figura como de root.
for _ in range(10):
    s = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
    s.sendall(b"POST /v1/chat/completions HTTP/1.1\\r\\nHost: localhost\\r\\nContent-Length: 15\\r\\n\\r\\n{\\"messages\\": 0}"); s.close()
def pedir(puerto, desde=0):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", desde))
    s.connect(("127.0.0.1", puerto))
    s.sendall(b"GET /v1/models HTTP/1.1\\r\\nHost: localhost\\r\\nConnection: close\\r\\n\\r\\n")
    return s, s.recv(1000).split()[1].decode()
print(pedir(int(sys.argv[1]))[1])
# Una conexión recién cerrada desde el mismo puerto figura como de root.
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", 0)); s.connect(("127.0.0.1", int(sys.argv[2])))
desde = s.getsockname()[1]; s.shutdown(socket.SHUT_WR); s.recv(1); s.close(); time.sleep(.2)
print(pedir(int(sys.argv[1]), desde)[1])"""


def t_ia_quien_entra():
    with ia("entra", pcs="f") as c:
        c.prender(listas=["sim-f"])
        aca = "localhost:%d" % c.puerto
        for cabeceras, espera in (({}, 200), ({"Origin": "http://" + aca}, 200), ({"Origin": "https://pagina.example"}, 403),
                                  ({"Origin": "null"}, 403), ({"Host": "pagina.example"}, 403), ({"Host": aca}, 200)):
            for dato in (None, charla("x")):
                cod, texto, r = c.pedir(dato, **cabeceras)
                igual(cod, espera, "%s %s" % (cabeceras, texto))
                igual([k for k in r.headers if k.lower().startswith("access-control")], [])
        igual(len(c.notas("f", "pedido")), 3, "llegó algo de una página ajena")

        with socket.socket() as otro:
            otro.bind(("127.0.0.1", 0))
            otro.listen()
            threading.Thread(target=lambda: [x.recv(1) or x.close() for x in iter(lambda: otro.accept()[0], None)], daemon=True).start()
            o = sh("docker", "run", "--rm", "--name", MARCA + "-ajeno", "--network", "host", "-u", "54321", "enjambre-pc",
                   "python3", "-c", AJENO, str(c.puerto), str(otro.getsockname()[1]))
        igual(o.split(), ["403", "403"], "entró otro usuario")
        time.sleep(1)
        igual(len(c.notas("f", "pedido")), 3, "le llegó lo de otro usuario")


def t_ia_modelo_que_ya_esta_alla():
    """Y un LocalForward de ~/.ssh/config que no se puede abrir no molesta."""
    ocupado = socket.create_server(("127.0.0.1", 0))
    with ocupado, ia("alla", ssh_extra="Host sim-f\n LocalForward 127.0.0.1:%d localhost:80\n" % ocupado.getsockname()[1]) as c:
        c.modelo.unlink()
        en_pc("f", "head -c 5000 /dev/urandom | cat <(printf GGUF) - > ~/alla.gguf")
        c.prender("sim-f:~/alla.gguf", listas=["sim-f"])
        igual({c.pedir(charla("n%d" % i))[2].getheader("X-Enjambre-PC") for i in range(3)}, {"sim-f"})
        assert "sim-g" not in c.dicho() and "copi" not in c.dicho(), c.dicho()
        igual(en_pc("f", "find ~/.enjambre/ia -name 'alla*'"), "")


def t_ia_modelo_de_ollama():
    with ia("de-ollama") as c:
        c.modelo.unlink()
        en_pc("g", """cd ~ && mkdir -p .ollama/models/blobs .ollama/models/manifests/registry.ollama.ai/library/de-ollama
            head -c 5000 /dev/urandom | cat <(printf GGUF) - > .ollama/models/blobs/sha256-abc
            echo '{"layers": [{"mediaType": "application/vnd.ollama.image.license", "digest": "sha256:no"},
              {"mediaType": "application/vnd.ollama.image.model", "digest": "sha256:abc"}]}' > .ollama/models/manifests/registry.ollama.ai/library/de-ollama/7b""")
        foto = "cd ~/.ollama && find . -type f -printf '%p %T@ %s\\n' | sort"
        antes, (_, o, e) = en_pc("g", foto), c("ia")
        assert re.search(r"de-ollama:7b +1 MB +sim-g$", o, re.M), o + e
        c.prender("de-ollama", listas=["sim-g"])
        assert "copi" not in c.dicho() and "sim-f" not in c.dicho(), c.dicho()
        c.prendido.send_signal(signal.SIGINT)
        c.prendido.wait(20)
        c.prender("de-ollama:7b", "--en", "sim-f,sim-g", listas=["sim-f", "sim-g"])
        assert "traigo el modelo de sim-g" in c.dicho() and "sim-f: copio" in c.dicho(), c.dicho()
        igual(en_pc("g", foto), antes, "tocó la carpeta de Ollama")
        en_pc("g", "chmod 0 ~/.ollama/models/manifests")
        o, e = c("ia")[1:]
        en_pc("g", "chmod 755 ~/.ollama/models/manifests")
        assert "sim-g: en /home/dev/.ollama/models hay modelos que tu usuario no puede leer" in e, o + e
        assert re.search(r"de-ollama:7b +1 MB +.*sim-f", c("ia")[1])


def t_ia_no_entra():
    with ia("grande") as c:
        os.truncate(c.modelo, 900 << 30)
        cod, o, e = sin_traza(c, "ia", str(c.modelo))
        assert cod == 2 and "sim-f: el modelo no entra" in e and "sim-g: el modelo no entra" in e and "bajo" not in e, (cod, o, e)
        cod, o, e = sin_traza(c, "ia", str(c.modelo), "--memoria", "100M")
        assert cod == 2 and "lugar en el disco" in e, (cod, o, e)
        igual(en_pc("f", "find ~/.enjambre/ia -name 'grande*'"), "")


def t_ia_programa_cambiado():
    """Usa la PC a: deja su ~/.enjambre/ia rota a propósito."""
    with ia("suma", pcs="a") as c:
        aca, bueno = c.casa / ".enjambre/ia", (TMP / "llama.tar.gz").read_bytes()
        archivo = aca / "llama-b13368-bin-ubuntu-vulkan-x64.tar.gz"
        (c.dir / "otro.tar.gz").write_bytes(bueno[:-1] + b"x")
        c.env["LLAMA"] = "file://%s" % (c.dir / "otro.tar.gz")
        cod, o, e = sin_traza(c, "ia", str(c.modelo), "--memoria", "100M")
        assert cod == 2 and "no lo uso" in e, (cod, o, e)
        igual(list(aca.iterdir()), [], "quedó lo que no servía")
        c.env["LLAMA"] = "file:///no/existe"
        cod, o, e = sin_traza(c, "ia", str(c.modelo), "--memoria", "100M")
        assert cod == 2 and "a mano" in e, (cod, o, e)
        del c.env["LLAMA"]
        archivo.write_bytes(bueno[:1000])               # quedó a medio bajar
        c.prender(listas=["sim-a"])
        igual(archivo.read_bytes() == bueno, True)
        c.prendido.send_signal(signal.SIGINT)
        c.prendido.wait(20)
        # Allá cambió, con el mismo largo y la misma fecha.
        en_pc("a", "cd ~/.enjambre/ia && rm -r llama-b13368 && cp -p %s x && printf x | dd of=%s bs=1 seek=50 conv=notrunc && touch -r x %s && rm x"
              % ((archivo.name,) * 3))
        c.prender()
        igual(c.prendido.wait(60), 1, c.dicho())
        assert "llegó dañado" in c.dicho() and not c.notas("a")[1:], c.dicho()
        c.prender(listas=["sim-a"])
        assert "cerralo" in c("limpiar", "--ia")[2]
        c.prendido.send_signal(signal.SIGINT)
        c.prendido.wait(20)
        en_pc("a", "echo mio > ~/mio.gguf")
        cod, o, e = c("limpiar", "--ia")
        assert cod == 0 and "sim-a: borrados" in o and "En esta PC hay" in o, (cod, o, e)
        igual(en_pc("a", "ls -d ~/.enjambre/ia; cat ~/mio.gguf"), "mio")


def t_zz_pc_apagada_y_congelada():
    """Primero se congela c (sin cerrar la conexión); después se apaga."""
    c = Caso("caida", pcs="cd", archivos={"x": "x"}, tolerancia=12, ajustes={"c": "preferencia = 50\n"})
    orden = "hostname; sleep 9; echo TERMINO-$(hostname)"
    c("correr", "--cpus", "1", "--en", "sim-d", "true")
    p = c.abrir("correr", "--cpus", "1", orden)
    hasta(lambda: en_pc("c", "pgrep -x sleep"), que="arrancar en c")
    sh("docker", "pause", MARCA + "-c")
    o, e = p.communicate(timeout=60)
    o, e = o.decode(), e.decode()
    assert p.returncode == 0 and "TERMINO-sim-d" in o and "TERMINO-sim-c" not in o and "se perdió sim-c" in e, (o, e)
    sh("docker", "unpause", MARCA + "-c")
    hasta(lambda: not en_pc("c", "ls ~/.enjambre/activos"), 20, "que c suelte lo suyo")
    c2 = Caso("apagada", pcs="cd", archivos={"x": "x"}, tolerancia=12, ajustes={"c": "preferencia = 50\n"})
    p = c2.abrir("partir", "--cpus", "1", "--memoria", "100M", "--partes", "6", "--todo", "sleep 3; echo HECHA-{parte}-$(hostname)")
    hasta(lambda: en_pc("c", "pgrep -x sleep"), que="arrancar en c")
    sh("docker", "kill", MARCA + "-c")
    o, e = p.communicate(timeout=60)
    o = o.decode()
    igual(p.returncode, 0, o)
    igual(sorted(re.findall(r"HECHA-(\d)-", o)), list("123456"), o)


def principal():
    filtro = sys.argv[1] if len(sys.argv) > 1 else ""
    casos = [(n, f) for n, f in sorted(globals().items()) if n.startswith("t_") and filtro in n]
    inicio, malos = time.time(), []
    try:
        empaquetar_llama()
        levantar()
        print("PCs simuladas listas en %.0f s" % (time.time() - inicio), flush=True)

        def uno(par):
            t = time.time()
            try:
                par[1]()
                print("✓ %s (%.1f s)" % (par[0][2:], time.time() - t), flush=True)
            except Exception:
                malos.append(par[0])
                print("✗ %s (%.1f s)\n%s" % (par[0][2:], time.time() - t, traceback.format_exc(limit=-3)[-3000:]), flush=True)
        with ThreadPoolExecutor(8) as g:
            list(g.map(uno, casos))
    finally:
        subprocess.run("docker rm -f $(docker ps -aq -f name=%s-)" % MARCA, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(TMP, ignore_errors=True)
    print("%d de %d bien en %.0f s" % (len(casos) - len(malos), len(casos), time.time() - inicio))
    return 1 if malos else 0


if __name__ == "__main__":
    sys.exit(principal())
