#!/usr/bin/env python3
"""Prueba de punta a punta con 4 PCs simuladas (contenedores con SSH de verdad),
conectadas por un Wi-Fi simulado: demoras, señal que se va y conexiones que se cortan.

Usa la red común de Docker, sin crear ninguna. Uso: python3 tests/simular.py [filtro]
"""
import asyncio
import hashlib
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="enjambre-sim-"))
MARCA = "enjsim%d" % os.getpid()
HILOS = os.cpu_count() or 4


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
    return subprocess.run(["docker", "exec", "-u", "jm", "%s-%s" % (MARCA, pc), "bash", "-c", orden],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.strip()


def configurar(archivo, redes):
    archivo.write_text("".join(
        "Host sim-%s\n HostName 127.0.0.1\n Port %d\n User jm\n IdentityFile %s/clave\n IdentitiesOnly yes\n"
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
        sh("docker", "run", "-d", "--rm", "--name", nombre, "--hostname", "sim-" + pc, "--cpuset-cpus", nucleos,
           "--memory", "3g", "--init", "enjambre-pc")
        subprocess.run(["docker", "exec", "-i", "-u", "jm", nombre, "bash", "-c", "cat > ~/.ssh/authorized_keys"],
                       input=(TMP / "clave.pub").read_bytes(), check=True)
        return sh("docker", "inspect", "-f", "{{.NetworkSettings.Networks.bridge.IPAddress}}", nombre)
    with ThreadPoolExecutor(4) as g:
        for pc, ip in zip("abcd", g.map(una, enumerate("abcd"))):
            IPS[pc] = ip
    threading.Thread(target=LAZO.run_forever, daemon=True).start()
    configurar(TMP / "ssh", {pc: Wifi(pc) for pc in "abcd"})
    for pc in "abcd":
        for _ in range(50):
            if subprocess.run(["ssh", "-F", str(TMP / "ssh"), "-o", "BatchMode=yes", "sim-" + pc, "true"],
                              stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(0.2)
        else:
            raise SystemExit("la PC simulada %s no levantó" % pc)


class Caso:
    """Una cola y un proyecto propios."""

    def __init__(self, nombre, pcs="ab", archivos=None, redes=None, ajustes=None, tolerancia=90):
        self.dir = TMP / nombre
        self.p = self.dir / ("proyecto " + nombre)        # con espacio, a propósito
        self.p.mkdir(parents=True)
        (self.p / ".git").mkdir()
        cfg = self.dir / "cfg"
        cfg.mkdir()
        (cfg / "config.ini").write_text("".join(
            "[pc sim-%s]\nssh = sim-%s\nopciones_ssh = -F %s\ndejar_memoria = 100M\ntolerancia = %d\n%s\n"
            % (x, x, self.dir / "ssh" if redes else TMP / "ssh", tolerancia, (ajustes or {}).get(x, "")) for x in pcs))
        if redes:
            configurar(self.dir / "ssh", redes)
        self.env = {**os.environ, "ENJAMBRE_CONFIG": str(cfg), "ENJAMBRE_DATOS": str(self.dir / "datos")}
        for ruta, texto in (archivos or {}).items():
            self.escribir(ruta, texto)

    def escribir(self, ruta, texto):
        f = self.p / ruta
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(texto)

    def abrir(self, *args):
        return subprocess.Popen([str(RAIZ / "bin/enjambre"), *args], cwd=self.p, env=self.env,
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


def hasta(f, limite=20, que=""):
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
