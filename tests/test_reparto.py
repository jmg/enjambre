import http.client
import json
import os
import resource
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

from enjambre import agente, base, config, copia, ia, modelos, partir, repartidor, reparto
from enjambre.config import PC, Error


def medida(cpus=12, uso=0.0, mem=32000, disp=28000, gpus=()):
    return {"cpus": cpus, "uso": uso, "memoria": mem, "disponible": disp, "gpus": list(gpus)}


def tarea(uid, cpus=4, memoria=1000, creada=0, **k):
    return {"uid": uid, "grupo": k.pop("grupo", uid), "cpus": cpus, "memoria": memoria, "creada": creada, **k}


GPU = {"nombre": "x", "memoria": 6000, "libre": 5000, "uso": 0}
A, B = PC("a", "a"), PC("b", "b")


class Seguridad(unittest.TestCase):
    def test_llaves_entre_comillas(self):
        for mal in ('cat "{}"', "cat '{}'", "bash -c 'cat {}'", 'echo "a \\" {}"', "echo 'a' \"$(cat {})\""):
            self.assertTrue(partir.entre_comillas(mal), mal)
        for bien in ("cat {}", "echo 'a' {} \"b\"", "echo \\\" {}", "echo it\\'s {}"):
            self.assertFalse(partir.entre_comillas(bien), bien)

    def test_proyecto_de_otro_usuario(self):
        with tempfile.TemporaryDirectory() as d:
            sub = Path(d).resolve() / "trabajo"
            sub.mkdir()
            (sub.parent / ".enjambre.ini").write_text("[proyecto]\npreparar = id\n")
            self.assertEqual(config.proyecto(sub).raiz, sub.parent)
            with mock.patch("os.getuid", return_value=os.getuid() + 1):
                self.assertRaises(Error, config.proyecto, sub)
                self.assertEqual(config.proyecto(sub, raiz=sub.parent).raiz, sub.parent)

    def test_config_solo_para_uno(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DIR_CONFIG", Path(d) / "c"), \
                mock.patch.object(config, "ARCHIVO", Path(d) / "c/config.ini"):
            antes = os.umask(0)
            try:
                config.guardar(config.leer_ini(Path("/dev/null")))
            finally:
                os.umask(antes)
            self.assertEqual((Path(d) / "c").stat().st_mode & 0o777, 0o700)

    def test_sin_control(self):
        self.assertEqual(config.sin_control("a\x1b]0;x\x07b\nñ日"), "a ]0;x b\nñ日")


class Reparto(unittest.TestCase):
    def turno(self, uid, espera, medidas, reservas=None, ahora=10, pcs=(A, B)):
        return reparto.turno(uid, espera, list(pcs), medidas, reservas or {}, ahora)

    def test_va_a_la_mas_libre(self):
        self.assertEqual(self.turno("1", [tarea("1")], {"a": medida(uso=.8), "b": medida(uso=.1)}), "b")

    def test_carga_ajena_no_la_deja_esperando(self):
        self.assertEqual(self.turno("1", [tarea("1")], {"a": medida(uso=1.0)}), "a")

    def test_preferencia(self):
        local = PC("a", "", preferencia=-3)
        self.assertEqual(self.turno("1", [tarea("1")], {"a": medida(), "b": medida(uso=.1)}, pcs=(local, B)), "b")

    def test_no_pasa_de_los_hilos(self):
        r = {"a": [tarea("x", 8)], "b": [tarea("y", 9)]}
        m = {"a": medida(), "b": medida()}
        self.assertEqual(self.turno("1", [tarea("1", 4)], m, r), "a")
        self.assertIsNone(self.turno("1", [tarea("1", 5)], m, r))

    def test_pide_mas_hilos_de_los_que_hay(self):
        self.assertEqual(self.turno("1", [tarea("1", 64)], {"a": medida()}), "a")
        self.assertIsNone(self.turno("1", [tarea("1", 64)], {"a": medida()}, {"a": [tarea("x", 1)]}))

    def test_memoria_reservada_y_sin_usar_cuenta(self):
        m = {"a": medida(disp=10000)}
        self.assertIsNone(self.turno("1", [tarea("1", 1, 4000)], m, {"a": [tarea("x", 1, 6000, usada=0)]}))
        self.assertEqual(self.turno("1", [tarea("1", 1, 4000)], m, {"a": [tarea("x", 1, 6000, usada=6000)]}), "a")

    def test_respeta_el_orden(self):
        espera = [tarea("1", 12), tarea("2", 12)]
        self.assertIsNone(self.turno("2", espera, {"a": medida()}))
        self.assertEqual(self.turno("2", espera, {"a": medida(), "b": medida()}), "b")

    def test_chica_pasa_y_la_grande_no_espera_para_siempre(self):
        r = {"a": [tarea("x", 6)]}
        espera = [tarea("grande", 12), tarea("chica", 2, creada=1)]
        self.assertEqual(self.turno("chica", espera, {"a": medida()}, r, ahora=60), "a")
        self.assertIsNone(self.turno("chica", espera, {"a": medida()}, r, ahora=reparto.PACIENCIA + 5))

    def test_gpu(self):
        m = {"a": medida(), "b": medida(uso=.9, gpus=[GPU])}
        self.assertEqual(self.turno("1", [tarea("1", gpu=True)], m), "b")
        self.assertIsNone(self.turno("1", [tarea("1", gpu=True)], m, {"b": [tarea("x", 1, gpu=True)]}))
        self.assertIsNone(self.turno("1", [tarea("1", gpu=True, gpu_memoria=5500)], m))
        self.assertIn("GPU", reparto.imposible(tarea("1", gpu=True), reparto.capacidad(A, m["a"], [])))

    def test_placa_que_no_llego_a_contestar(self):
        muda = reparto.capacidad(A, {**medida(), "placa_muda": True}, [])
        self.assertIsNone(reparto.imposible(tarea("t", gpu=True), muda))
        self.assertFalse(reparto.cabe(tarea("t", gpu=True), muda))
        self.assertTrue(reparto.cabe(tarea("t"), muda))

    def test_una_por_pc_y_excluidas(self):
        m = {"a": medida(), "b": medida(uso=.9)}
        r = {"a": [tarea("x", 1, grupo="g")]}
        self.assertEqual(self.turno("1", [tarea("1", 1, grupo="g", una_por_pc=True)], m, r), "b")
        self.assertEqual(self.turno("1", [tarea("1", excluir=["a"])], m), "b")
        self.assertIsNone(self.turno("1", [tarea("1", en="c")], m))


class Carpeta(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()

    def crear(self, **archivos):
        for nombre, texto in archivos.items():
            self.poner(nombre, texto)

    def poner(self, ruta, texto=""):
        f = self.d / ruta
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(texto)

    def partes(self, script, n=2):
        self.poner("package.json", json.dumps({"scripts": {"test": script}}))
        for i in range(5):
            self.poner("src/a%d.test.js" % i)
        return partir.partes_de_tests(self.d, n, [], 2)

    def test_comandos_de_tests(self):
        for script, espero in (
                ("vitest run", "vitest run --passWithNoTests --shard=1/2"),
                ("vitest", "vitest run --passWithNoTests --shard=1/2"),
                ("NODE_ENV=test vitest --config x.ts", "NODE_ENV=test vitest run --config x.ts --passWithNoTests --shard=1/2"),
                ("jest --watchAll", "jest --passWithNoTests --shard=1/2"),
                ("playwright test --reporter=list", "playwright test --reporter=list --pass-with-no-tests --shard=1/2"),
                ("node --import tsx --test 'src/*.test.js'", "node --test-shard=1/2 --import tsx --test 'src/*.test.js'")):
            with self.subTest(script):
                self.assertEqual(self.partes(script)[1][0], espero)

    def test_lo_que_no_se_puede_partir_va_entero(self):
        for script in ("node test_runner.js", "vitest run && jest", "npm run build; vitest run"):
            with self.subTest(script):
                self.assertEqual(self.partes(script), ("npm test", ["npm test"]))

    def test_pretest_corre_en_cada_parte(self):
        for i in range(3):
            self.poner("a%d.test.js" % i)
        self.poner("package.json", json.dumps({"scripts": {"pretest": "x", "test": "vitest run"}}))
        self.assertEqual(partir.partes_de_tests(self.d, 2, ["-t", "a b"], 2)[1][1],
                         "npm run pretest && vitest run --passWithNoTests --shard=2/2 -t 'a b'")
        self.assertEqual(partir.partes_de_tests(self.d, 1, [], 1)[1], ["npm run pretest && vitest run"])
        self.poner("package.json", json.dumps({"scripts": {"test": "vitest run", "posttest": "x"}}))
        self.assertEqual(partir.partes_de_tests(self.d, 2, ["-t", "x"], 2)[1], ["npm test -- -t x"])

    def test_go_no_da_bien_si_no_pudo_listar(self):
        self.poner("go.mod", "module x")
        for x in "abc":
            self.poner(x + "/x_test.go")
        for falso, codigo, sale in (("exit 1", 1, ""), ("[ $1 = list ] && printf 'x/a\\nx/b\\nx/c\\n' || echo $@", 0, "test x/b\ntest x/a x/c\n")):
            self.poner("bin/go", "#!/bin/sh\n" + falso)
            (self.d / "bin/go").chmod(0o755)
            r = [subprocess.run(["bash", "-c", x], stdout=subprocess.PIPE, text=True, env={
                "PATH": "%s:%s" % (self.d / "bin", os.environ["PATH"])}) for x in partir.partes_de_tests(self.d, 2, [], 2)[1]]
            self.assertEqual(({x.returncode for x in r}, "".join(x.stdout for x in r)), ({codigo}, sale))

    def test_monorepo_se_instala_una_vez(self):
        self.poner("web/package.json", '{"dependencies": {"a": "1"}}')
        for raiz in ('{"workspaces": ["web"]}', '{}'):
            self.poner("package.json", raiz)
            self.poner("package-lock.json", "{}")
            comando = copia.preparacion(config.Proyecto(self.d))[0]
            self.assertEqual("cd web" in comando, "workspaces" not in raiz)

    def test_nombres_que_no_son_utf8(self):
        self.assertEqual(partir.citar(os.fsdecode(b"a'\\\xf1")), "$'a\\047\\134\\361'")
        self.assertEqual(partir.citar("ñandú x"), "'ñandú x'")
        partir.legible(os.fsdecode(b"\xf1")).encode("utf-8")

    def test_quejas_de_rsync(self):
        for quien in ("[sender] ", "[generator] ", ""):         # las versiones viejas no dicen quién
            self.assertEqual(copia.problemas(
                'rsync: %sopendir "/p/priv" failed: Permission denied (13)\n'
                'rsync: %sopendir "/home/x/.enjambre/c0/pg" failed: Permission denied (13)\n'
                'rsync error: some files/attrs were not transferred (code 23)' % (quien, quien), Path("/p")),
                (["priv"], True, []))
        grave = 'rsync: [receiver] mkstemp "/home/x/a.Xy" failed: Permission denied (13)'
        self.assertEqual(copia.problemas(grave, Path("/p")), ([], False, [grave]))

    def test_no_mas_partes_que_archivos(self):
        self.assertEqual(len(self.partes("vitest run", 50)[1]), 5)

    def test_pytest_todos_una_vez(self):
        for i in range(7):
            self.poner("tests/test_%d.py" % i, "x" * i * 100)
        nombre, comandos = partir.partes_de_tests(self.d, 3, ["-x"], 1)
        vistos = sorted(p for c in comandos for p in c.split() if p.endswith(".py"))
        self.assertEqual((nombre, len(comandos)), ("pytest", 3))
        self.assertEqual(vistos, ["tests/test_%d.py" % i for i in range(7)])
        self.assertTrue(all(c.endswith(" -x") for c in comandos))

    def test_preparacion_cambia_con_los_archivos(self):
        self.poner("package-lock.json", "{}")
        self.poner("server/requirements.txt", "flask")
        p = config.Proyecto(self.d)
        comando, huella = copia.preparacion(p)
        self.assertIn("npm ci", comando)
        self.assertIn("cd server", comando)
        self.poner("server/requirements.txt", "django")
        self.assertNotEqual(copia.preparacion(p)[1], huella)
        self.assertEqual(copia.preparacion(config.Proyecto(self.d, ".", {"preparar": "no"})), (None, None))

    def test_proyecto(self):
        (self.d / "p/.git").mkdir(parents=True)
        (self.d / "p/src").mkdir()
        p = config.proyecto(self.d / "p/src")
        self.assertEqual((p.raiz, p.subcarpeta), (self.d / "p", "src"))
        with mock.patch.dict(os.environ, HOME=str(self.d)), self.assertRaises(Error):
            config.proyecto(self.d)
        for i in range(5):
            (self.d / ("x%d/.git" % i)).mkdir(parents=True)
        with self.assertRaises(Error):
            config.proyecto(self.d)


class Cola(unittest.TestCase):
    def test_que_cuenta_como_ocupado(self):
        """La medida puede ser de hace unos segundos y traer tareas propias que ya terminaron."""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DIR_DATOS", Path(d)):
            uids = {}
            for estado in ("corriendo", "lista", "fallo", "cancelada"):
                id_ = base.crear("x", config.Proyecto(Path(d)), cpus=2)
                base.poner(id_, estado=estado, pc="a", intentos=1, termino=None if estado == "corriendo" else time.time())
                uids[estado] = base.uid_alla(base.tarea(id_))
            medida_ = {"activos": [{"uid": u, "cpus": 2, "memoria": 1, "gpu": False} for u in [*uids.values(), "ajena-1"]]}
            with base.abrir() as con:
                r = base.reservas(con, {"a": medida_})["a"]
            self.assertEqual(sorted(x["uid"] for x in r),
                             sorted([uids["corriendo"].split("-")[0], uids["cancelada"], "ajena-1"]))
            self.assertEqual(base.huerfanas("a", medida_), [uids["lista"], uids["fallo"], uids["cancelada"]])
            self.assertTrue(base.hubo_cortes(60))


class Agente(unittest.TestCase):
    def test_nombre_de_proceso_que_no_es_utf8(self):
        """Linux lo corta en 15 bytes, aunque caiga en el medio de una letra."""
        with tempfile.TemporaryDirectory() as d:
            Path(d, "stat").write_bytes(b"7 (aaaaaaaaaaaaaa\xc3) S 1 7 7")
            self.assertEqual(agente.leer(d + "/stat").rsplit(")", 1)[1].split(), ["S", "1", "7", "7"])

    def test_nvidia_smi_lento(self):
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("nvidia-smi", 4)):
            self.assertIsNone(agente.placas())
        with mock.patch("subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(agente.placas(), [])


def modelo(nombre="m:latest", huella="a" * 12, bytes_=4 << 30):
    return {"nombre": nombre, "ruta": "/r/" + nombre, "bytes": bytes_, "huella": huella}


def hallado(*lista, pedido=None, **k):
    return {"casa": "/home/ana", "arquitectura": "x86_64", "libc": "glibc 2.39", "modelos": list(lista), "sin_permiso": [],
            "pedido": pedido, **k}


class IA(unittest.TestCase):
    def replica(self, nombre, velocidad, en_curso=0, lugares=2):
        r = repartidor.Replica(nombre, "/x")
        r.velocidad, r.en_curso, r.lugares = velocidad, en_curso, lugares
        return r

    def test_a_cual_va_cada_pedido(self):
        rapida, lenta = self.replica("rapida", 50), self.replica("lenta", 5)
        self.assertIs(repartidor.elegir([lenta, rapida]), rapida)
        rapida.en_curso = 5
        self.assertIs(repartidor.elegir([lenta, rapida]), rapida)           # así y todo termina antes
        rapida.en_curso = 20
        self.assertIs(repartidor.elegir([lenta, rapida]), lenta)
        rapida.en_curso, lenta.en_curso = 0, 1
        self.assertIs(repartidor.elegir([lenta, rapida], lenta), lenta)     # ya tiene leída la charla
        lenta.en_curso = 2
        self.assertIs(repartidor.elegir([lenta, rapida], lenta), rapida)    # llena
        self.assertIs(repartidor.elegir([rapida], lenta), rapida)           # se cayó
        self.assertIsNone(repartidor.elegir([]))

    def test_reconoce_la_charla(self):
        def clave(*mensajes):
            return repartidor.charla(json.dumps({"messages": [{"role": r, "content": c} for r, c in mensajes]}))
        uno = clave(("system", "s"), ("user", "hola"))
        self.assertEqual(uno, clave(("system", "s"), ("user", "hola"), ("assistant", "qué tal"), ("user", "bien")))
        self.assertNotEqual(uno, clave(("system", "s"), ("user", "chau")))
        for raro in (b"", b"[]", b"{", b'{"messages": [1]}', b'{"messages": 5}', b'{"input": "x"}'):
            self.assertIsNone(repartidor.charla(raro), raro)

    def test_que_modelo_es(self):
        aca, alla = modelo("Coder:latest"), modelo("coder:latest", "b" * 12)
        r = ia.resolver("coder", {"b": hallado(alla), "aca": hallado(aca), "c": hallado(modelo("copia.gguf"))}, "aca")
        self.assertEqual((r["huella"], set(r["donde"]), r["distintos"]), (aca["huella"], {"aca", "c"}, ["b"]))
        self.assertEqual(ia.resolver("coder", {"b": hallado(modelo("coder:7b"))}, "aca")["donde"], {"b": "/r/coder:7b"})
        self.assertEqual(ia.resolver("x.gguf", {"b": hallado(alla, pedido=modelo("x.gguf", "c" * 12))}, "aca")["donde"], {"b": "/r/x.gguf"})
        for lista, dice in (([modelo("coder:7b"), modelo("coder:3b", "b" * 12)], "varios"), ([modelo("otro:1b")], "otro:1b"), ([], "gguf")):
            with self.assertRaisesRegex(Error, dice):
                ia.resolver("coder", {"b": hallado(*lista)}, "aca")
        with self.assertRaisesRegex(Error, "no existe"):
            ia.resolver("x.gguf", {"b": hallado(pedido={"error": "no existe"})}, "aca")

    def test_ruta_en_otra_pc(self):
        with mock.patch.object(config, "buscar_pc", lambda n: PC(n, n)):
            self.assertEqual(ia.partir_ruta("b:/datos/x.gguf"), (B, "/datos/x.gguf"))
            self.assertEqual(ia.partir_ruta("b:x.gguf"), (B, "x.gguf"))
            for otro in ("qwen:7b", "hf.co/ana/m:Q4", "/x/y.gguf", "coder"):
                self.assertIsNone(ia.partir_ruta(otro), otro)

    def test_si_entra(self):
        pc, m = PC("a", "a", dejar_memoria=1000), medida(disp=9000, gpus=[GPU])
        self.assertEqual(ia.memoria_que_pide(7000, pc, medida(disp=9000)), 7000)
        self.assertIsNone(ia.memoria_que_pide(8001, pc, medida(disp=9000)))
        self.assertEqual(ia.memoria_que_pide(7000, pc, m), 7000 - 3976)      # de los 5000 de la placa quedan 1024 libres
        self.assertEqual(ia.memoria_que_pide(4000, pc, m), 1024)
        self.assertIsNone(ia.memoria_que_pide(12000, pc, m))
        m["disco_libre"], suyo, ajeno = 3000, {**modelo(), "donde": {"a": "/x"}}, {**modelo(), "donde": {"b": "/x"}}
        self.assertIsNone(ia.por_que_no(pc, m, hallado(), suyo, 7000))
        for d, que, pide, dice in ((hallado(), ajeno, 7000, "disco"), (hallado(), suyo, 12000, "no entra"),
                                   (hallado(libc="glibc 2.31"), suyo, 1, "22.04"), (hallado(arquitectura="aarch64"), suyo, 1, "aarch64"),
                                   (hallado(casa="/" + "x" * 80), suyo, 1, "larga")):
            self.assertIn(dice, ia.por_que_no(pc, m, d, que, pide))
        self.assertIn("para llama.cpp", ia.por_que_no(pc, {**m, "disco_libre": 100}, hallado(), suyo, 1))

    def test_modelos_de_ollama(self):
        with tempfile.TemporaryDirectory() as d:
            for ruta, capas in (("registry.ollama.ai/library/coder/7b", ["model"]), ("registry.ollama.ai/ana/m/latest", ["license", "model"]),
                                ("hf.co/ana/m/Q4", ["model"]), ("registry.ollama.ai/library/roto/1", ["license"])):
                f = Path(d, "manifests", ruta)
                f.parent.mkdir(parents=True)
                f.write_text(json.dumps({"layers": [{"mediaType": "application/vnd.ollama.image." + c, "digest": "sha256:" + c} for c in capas]}))
            Path(d, "manifests/registry.ollama.ai/library/coder/basura").write_text("{")
            self.assertEqual(sorted(modelos.de_ollama(d)), [(n, d + "/blobs/sha256-model") for n in ("ana/m:latest", "coder:7b", "hf.co/ana/m:Q4")])

    def test_ficha(self):
        with tempfile.TemporaryDirectory() as d:
            for nombre, datos in (("a", b"GGUF" + b"x" * 3000000), ("b", b"GGUF" + b"x" * 2999999 + b"y"), ("c", b"PK")):
                Path(d, nombre).write_bytes(datos)
            Path(d, "enlace").symlink_to("a")
            a, b, enlace = (modelos.ficha(d + "/" + x) for x in ("a", "b", "enlace"))
            self.assertEqual((a["huella"], a["bytes"], a["ruta"]), (enlace["huella"], 3000004, enlace["ruta"]))
            self.assertNotEqual(a["huella"], b["huella"])
            self.assertRaises(ValueError, modelos.ficha, d + "/c")

    def test_programa_cambiado_o_a_medio_bajar(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ia, "CARPETA", Path(d)), mock.patch.object(ia, "avisar"):
            bueno, archivo = Path(d, "bueno"), Path(d, ia.ARCHIVO)
            bueno.write_bytes(b"programa")
            with mock.patch.object(ia, "SUMA", ia._suma(bueno)), mock.patch.object(ia, "URL", bueno.as_uri()):
                archivo.write_bytes(b"progr")
                self.assertEqual(ia.programa().read_bytes(), b"programa")
                archivo.unlink()
                bueno.write_bytes(b"Programa")
                self.assertRaisesRegex(Error, "no lo uso", ia.programa)
                bueno.unlink()
                self.assertRaisesRegex(Error, "a mano", ia.programa)
            self.assertEqual(os.listdir(d), [])

    def test_lo_que_falta(self):
        self.assertIn("apt install libgomp1", ia.explicar("falta \tlibgomp.so.1 => not found"))
        self.assertIn("22.04", ia.explicar("falta ./llama-server: /lib/libc.so.6: version `GLIBC_2.38' not found (required by x)"))


class Adelante(unittest.TestCase):
    """El repartidor de «enjambre ia», con llama-server de mentira en este mismo proceso."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir, self.pedidos, self.listas = d.name, [], []
        self.rep = repartidor.Repartidor(0, 1.5, self.listas.append)
        self.addCleanup(self.rep.server_close)
        self.addCleanup(self.rep.shutdown)
        threading.Thread(target=self.rep.serve_forever, args=(.05,), daemon=True).start()

    def prender(self, nombre, contestar=lambda pedido: {}):
        """`contestar` recibe cada pedido y devuelve qué dar, o None para cortar la conexión."""
        prueba = self

        class Falso(BaseHTTPRequestHandler):
            def do_GET(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                prueba.pedidos.append(self)
                d = contestar(self)
                if d is not None:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"total_slots": 2, "timings": {"predicted_per_second": 50}, **d}).encode())
            do_POST = do_GET

            def log_message(self, *_):
                pass

        class Servidor(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads, request_queue_size = True, 512
        s = Servidor(os.path.join(self.dir, nombre), Falso)
        threading.Thread(target=s.serve_forever, args=(.05,), daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        r = repartidor.Replica(nombre, s.server_address)
        self.addCleanup(r.fin.set)
        self.rep.sumar(r)
        return r

    def esperar(self, f):
        fin = time.time() + 30
        while not f():
            self.assertLess(time.time(), fin)
            time.sleep(.02)

    def pedir(self, cuerpo="{}", camino="/v1/chat/completions", **cabeceras):
        c = http.client.HTTPConnection("127.0.0.1", self.rep.server_port, timeout=60)
        c._validate_path = lambda _: None
        try:
            c.putrequest("POST", camino)
            for k, v in {"Content_Length": str(len(cuerpo)), **cabeceras}.items():
                c.putheader(k.replace("_", "-"), v)
            c.endheaders(cuerpo.encode())
            r = c.getresponse()
            return r.status, r.read().decode()
        finally:
            c.close()

    def test_mide_de_nuevo_si_se_corta(self):
        veces = []

        def contestar(p):
            if p.path == "/completion":
                veces.append(1)
                return None if len(veces) == 1 else {}
            return {}
        r = self.prender("a", contestar)
        self.esperar(lambda: self.listas)
        self.assertEqual((r.velocidad, r.lugares, len(veces)), (50, 2, 4))

    def test_no_le_da_pedidos_antes_de_medirla(self):
        sigue = threading.Event()
        self.prender("a", lambda p: sigue.wait(20) and {} if p.path == "/props" else {})
        self.esperar(lambda: any(p.path == "/props" for p in self.pedidos))
        self.assertEqual(self.pedir()[0], 503)
        sigue.set()
        self.esperar(lambda: self.listas)
        self.assertEqual(self.pedir()[0], 200)

    def test_la_tolerancia_corre_desde_que_no_hay_ninguna(self):
        """Un pedido que ya llevaba más que eso también espera a que la PC vuelva."""
        def contestar(p):
            if p.path == "/v1/chat/completions" and not hasattr(self, "corto"):
                self.corto = time.sleep(2)          # más que la tolerancia
                r.lista = False
                threading.Timer(.2, setattr, (r, "lista", True)).start()
                return None
            return {}
        r = self.prender("a", contestar)
        self.esperar(lambda: self.listas)
        self.assertEqual(self.pedir()[0], 200)

    def test_llenas_esperan_su_turno(self):
        """Más que la tolerancia, y sin mandarle a la PC más de JUNTOS."""
        ahora, maximo, candado = [0], [0], threading.Lock()

        def contestar(p):
            if p.path != "/v1/chat/completions":
                return {}
            with candado:
                ahora[0] += 1
                maximo[0] = max(maximo[0], ahora[0])
            time.sleep(.5)
            with candado:
                ahora[0] -= 1
            return {}
        self.prender("a", contestar)
        self.esperar(lambda: self.listas)
        with mock.patch.object(repartidor, "JUNTOS", 3), ThreadPoolExecutor(12) as g:
            self.assertEqual({x[0] for x in g.map(lambda _: self.pedir(), range(12))}, {200})
        self.assertEqual(maximo[0], 3)

    def test_con_mas_de_mil_archivos_abiertos(self):
        blando, duro = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(duro, 4096), duro))
        abiertos = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
        try:
            self.prender("a")
            self.esperar(lambda: self.listas)
            self.assertEqual(self.pedir()[0], 200)
        finally:
            for x in abiertos:
                os.close(x)
            resource.setrlimit(resource.RLIMIT_NOFILE, (blando, duro))

    def test_pedidos_raros(self):
        r = self.prender("a")
        self.esperar(lambda: self.listas)
        self.pedidos.clear()
        for esperado, pedido in ((400, {"camino": "/v1/mod\x7fels"}), (413, {"Content_Length": "1000000000000"}),
                                 (411, {"Content_Length": "1" * 5000}), (411, {"Content_Length": "\xb2"}), (411, {"Content_Length": "-1"})):
            cod, texto = self.pedir("", **pedido)
            self.assertEqual(cod, esperado, pedido)
            self.assertIn("enjambre: ", json.loads(texto)["error"]["message"])
        self.assertTrue(r.lista, "la dio por caída")
        self.assertEqual([p.path for p in self.pedidos if p.path != "/health"], [])
        self.pedir(X_Conversation_Id="c", X_Otra="o")
        self.assertEqual([(p.headers["X-Conversation-Id"], p.headers["X-Otra"]) for p in self.pedidos if p.path != "/health"], [(None, "o")])


class Textos(unittest.TestCase):
    def test_memoria(self):
        self.assertEqual([config.megas(x) for x in ("4G", "512M", "2048", "1,5g")], [4096, 512, 2048, 1536])
        with self.assertRaises(Error):
            config.megas("mucho")

    def test_nombres_peligrosos(self):
        for malo in ("-oProxyCommand=x", "a b", "a;b", "ana@pc:2222"):
            with self.assertRaises(Error):
                config._ssh_valido(malo)

    def test_rutas_para_traer(self):
        for mala in ("/etc", "../x", "a/../../b", "-x", "a;b", "$(x)"):
            with self.subTest(mala), self.assertRaises(Error):
                copia.ruta_valida(mala)
        self.assertEqual(copia.ruta_valida("coverage/"), "coverage")

    def test_rango(self):
        self.assertEqual(partir.rango("1-10", 4), [(1, 4), (5, 8), (9, 10)])
        with self.assertRaises(Error):
            partir.rango("9-2", 1)


if __name__ == "__main__":
    unittest.main()
