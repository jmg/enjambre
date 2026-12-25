import io
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from enjambre import base, cli, config, copia, ejecutar, partir, red, reparto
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
            self.assertEqual(base.huerfanas(medida_), [uids["lista"], uids["fallo"], uids["cancelada"]])
            self.assertTrue(base.hubo_cortes(60))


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


class ColaCargada(unittest.TestCase):
    """La cola con muchas tareas, con otros enjambres a la vez y con el config a medio editar."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        self.proy = config.Proyecto(self.d / "p")
        for donde, que, vale in ((config, "DIR_DATOS", self.d / "datos"), (config, "ARCHIVO", self.d / "config.ini")):
            p = mock.patch.object(donde, que, vale)
            p.start()
            self.addCleanup(p.stop)

    def crear(self, visto=None, **k):
        id_ = base.crear("x", self.proy, **k)
        base.poner(id_, visto=time.time() if visto is None else visto)
        return base.tarea(id_)

    def llenar(self, n, estado, termino=None):
        with base.abrir(True) as con:
            con.executemany("INSERT INTO tareas (uid,estado,creada,termino,dueno,dueno_inicio,raiz) VALUES (?,?,?,?,?,?,'/p')",
                            [("v%d" % i, estado, time.time() - 9999, termino, *base.yo()) for i in range(n)])

    def pasos(self, f):
        """Cuánto trabaja SQLite: no depende de la carga de la PC."""
        n = [0]

        def contar():
            n[0] += 1
        with base.abrir() as con:
            con.set_progress_handler(contar, 100)
            f(con)
        return n[0]

    def test_las_viejas_no_cuestan(self):
        self.llenar(5000, "lista", 1.0)
        medida_ = {"a": {"activos": [{"uid": "v7-1", "cpus": 1, "memoria": 1, "gpu": False}]}}
        self.assertLess(self.pasos(lambda con: base.reservas(con, medida_)), 10)

    def test_mil_partes_son_un_solo_dueno(self):
        self.llenar(1000, "espera")
        t = self.crear()
        with mock.patch.object(base, "inicio_de", wraps=base.inicio_de) as mirar, base.abrir() as con:
            base.limpiar_muertas(con)
            self.assertEqual(mirar.call_count, 1)
            self.assertEqual([p["uid"] for p in base.en_espera(con, t)], [t["uid"]])

    def test_muertas(self):
        vivas = [self.crear()["id"], self.crear(con_dueno=False)["id"]]
        muertas = [self.crear()["id"] for _ in range(3)] + [self.crear(con_dueno=False)["id"]]
        for i in muertas[:3]:
            base.poner(i, dueno_inicio="1")
        base.poner(muertas[3], creada=time.time() - 31)
        self.assertEqual([f["id"] for f in base.lista(vivas=True)], vivas)
        self.assertEqual({base.tarea(i)["estado"] for i in muertas}, {"error"})

    def test_no_espera_al_disco(self):
        with base.abrir(True) as con:
            self.assertEqual(con.execute("PRAGMA synchronous").fetchone()[0], 1)
        self.crear()
        self.assertTrue((self.d / "datos/cola.db-wal").exists(), "volcó todo al cerrar")

    def test_cola_de_antes(self):
        """Una cola que ya existe se actualiza sola, también si la estrenan varios a la vez."""
        (self.d / "datos").mkdir()
        con = sqlite3.connect(self.d / "datos/cola.db")
        con.executescript("PRAGMA journal_mode=WAL;" + base.ESQUEMA + "PRAGMA user_version=1;"
                          "INSERT INTO tareas (uid, estado, comando) VALUES ('u', 'lista', 'de antes');"
                          "INSERT INTO medidas (pc, hora) VALUES ('a', 1);")
        con.close()
        with ThreadPoolExecutor(8) as g:
            self.assertEqual(list(g.map(lambda _: base.tarea(1)["comando"], range(8))), ["de antes"] * 8)
        with base.abrir() as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], len(base.PASOS))
            self.assertEqual(con.execute("SELECT midiendo FROM medidas").fetchone()[0], 0)
        self.crear()

    def test_solo_cuentan_las_que_piden_lugar(self):
        self.crear(visto=0)                                     # una parte a la que no le tocó hilo
        self.crear(visto=time.time() - 60)                      # suspendida con Ctrl-Z
        adelante, encolada = self.crear(prioridad=1), base.tarea(base.crear("x", self.proy, con_dueno=False))
        yo, _ = self.crear(), self.crear()
        with base.abrir() as con:
            self.assertEqual([p["uid"] for p in base.en_espera(con, yo)], [x["uid"] for x in (adelante, encolada, yo)])

    def test_pc_con_otro_nombre(self):
        t = self.crear()
        base.poner(t["id"], estado="corriendo", pc="a", intentos=1)
        medida_ = {"activos": [{"uid": t["uid"] + "-1", "cpus": 4, "memoria": 1, "gpu": False}]}
        with base.abrir() as con:
            self.assertEqual(len(base.reservas(con, {"a": medida_})["a"]), 1)
            self.assertEqual(len(base.reservas(con, {"notebook": medida_})["notebook"]), 1)
        self.assertEqual(base.huerfanas(medida_), [], "no hay que cortarla")

    def esperar(self, medida_, id_=None):
        """Un esperar_lugar() de verdad en otro hilo, con esa medida."""
        e = ejecutar.Ejecutor(id_ or self.crear(visto=0)["id"], self.proy, avisar=lambda x: avisos.append(x))
        avisos, salio = [], []

        def correr():
            try:
                salio.append(e.esperar_lugar().nombre)
            except BaseException as error:
                salio.append(error)
        p = mock.patch.object(red, "medir", return_value=medida_)
        p.start()
        self.addCleanup(p.stop)
        hilo = threading.Thread(target=correr)
        hilo.start()
        self.addCleanup(hilo.join)
        self.addCleanup(e.cancelar.set)
        return e, avisos, salio

    def hasta(self, f):
        fin = time.monotonic() + 60
        while not f():
            self.assertLess(time.monotonic(), fin, "no pasó a tiempo")
            time.sleep(0.05)

    def test_esperar_no_toma_la_cola(self):
        config.ARCHIVO.write_text("[pc a]\n")
        ocupa = self.crear(cpus=12)
        base.poner(ocupa["id"], estado="corriendo", pc="a")
        with mock.patch.object(reparto, "turno", wraps=reparto.turno) as turno:
            e, _, salio = self.esperar({**medida(), "activos": []})
            self.hasta(lambda: turno.call_count > 1)
            with base.abrir(True):                              # otro la tiene tomada
                n = turno.call_count
                self.hasta(lambda: turno.call_count > n + 1)
            base.poner(ocupa["id"], estado="lista")
            self.hasta(lambda: salio)
        self.assertEqual((salio, base.tarea(e.id)["estado"]), (["a"], "copiando"))

    def test_config_a_medio_editar(self):
        """En pausa, mal escrito o vacío un instante: la que espera sigue esperando, y avisa."""
        config.ARCHIVO.write_text("[pc a]\nactiva = no\n[pc b]\n")
        yo = self.crear(visto=0, opciones={"en": "a"})
        e, avisos, salio = self.esperar({**medida(), "activos": []}, yo["id"])
        self.hasta(lambda: "pc activar a" in " ".join(avisos))
        with mock.patch.object(ejecutar, "pcs", wraps=config.pcs) as leer:
            for texto in ("[pc a]\nmax_cpus = ocho\n[pc b]\n", ""):
                config.ARCHIVO.write_text(texto)
                n = leer.call_count
                self.hasta(lambda: leer.call_count > n + 2)
                self.assertEqual(salio, [], texto)
        config.ARCHIVO.write_text("[pc a]\n")
        self.hasta(lambda: salio)
        self.assertEqual(salio, ["a"])
        self.assertEqual(len([x for x in avisos if "ocho" in x]), 1, avisos)

    def test_config_se_lee_una_vez(self):
        config.ARCHIVO.write_text("[pc a]\n[pc b]\n[pc c]\n")
        with mock.patch.object(config, "_leer", wraps=config._leer) as leer:
            self.assertEqual([p.nombre for p in config.pcs()], ["a", "b", "c"])
        self.assertEqual(leer.call_count, 1)

    def test_mide_una_sola(self):
        def medir(pc, espera):
            time.sleep(0.2)
            return {"host": pc.nombre}
        with mock.patch.object(red, "medir", side_effect=medir) as m:
            with ThreadPoolExecutor(8) as g:                    # las partes de un trabajo, con todo por medir
                list(g.map(lambda _: red.medidas([A, B]), range(8)))
            self.assertEqual(m.call_count, 2)

            def pasaron(segundos, midiendo):
                with base.abrir(True) as con:
                    con.execute("UPDATE medidas SET hora=?, midiendo=?", (time.time() - segundos, midiendo))
                m.reset_mock()
                self.assertEqual(red.medidas([A])[0], {"a": {"host": "a"}})
                return m.call_count
            self.assertEqual(pasaron(1, 0), 0)
            self.assertEqual(pasaron(6, 0), 1)
            self.assertEqual(pasaron(6, 1), 0, "ya la está midiendo otro enjambre")
            self.assertEqual(pasaron(60, 1), 1, "el que la medía se murió")

    def test_guardar_la_pc_solo_si_sirve(self):
        def chica(grande, m, r=()):
            return reparto.turno("chica", [grande, tarea("chica", 1, 100)], [A], {"a": m}, {"a": list(r)}, reparto.PACIENCIA + 5)
        m = medida(cpus=12, mem=32000, disp=14000)              # 17 GB los usa otro programa
        self.assertEqual(chica(tarea("g", 4, 20000), m), "a")
        self.assertIsNone(chica(tarea("g", 4, 20000), m, [tarea("x", 1, 9000, usada=9000)]), "entra cuando termine x")
        ocupada = medida(gpus=[{**GPU, "libre": 100}])
        self.assertEqual(chica(tarea("g", 4, gpu=True, gpu_memoria=5000), ocupada), "a")
        self.assertIsNone(chica(tarea("g", 4, gpu=True, gpu_memoria=5000), ocupada, [tarea("x", 1, gpu=True)]))
        tests = dict(una_por_pc=True, raiz="/p")
        self.assertEqual(chica(tarea("t2", 4, grupo="t", **tests), medida(), [tarea("t1", 4, grupo="t", **tests)]), "a")

    def test_dos_veces_los_tests_del_mismo_proyecto(self):
        def turno(raiz, **k):
            r = [tarea("x", 1, una_por_pc=True, raiz="/p")]
            return reparto.turno("1", [tarea("1", 1, raiz=raiz, **k)], [A], {"a": medida()}, {"a": r}, 10)
        self.assertIsNone(turno("/p", una_por_pc=True))
        self.assertEqual(turno("/otro", una_por_pc=True), "a")
        self.assertEqual(turno("/p"), "a")
        self.assertEqual(base.pedido(self.crear())["raiz"], str(self.proy.raiz))

    def test_no_se_suelta_una_copia_en_uso(self):
        g, vecino = ejecutar.Grupo(self.proy), ejecutar.Grupo(self.proy)
        c = g.lugar(A, "1")
        self.assertIs(g.lugar(A, "2"), c)
        c["lista"] = True
        g.dejar(c, "2", perdida=True)
        self.assertEqual([g.lugar(A, "2")["n"], vecino.lugar(A, "x")["n"]], [1, 2], "la 1 sigue corriendo en la 0")
        g.dejar(c, "1")
        self.assertEqual(ejecutar.Grupo(self.proy).lugar(A, "y")["n"], 0, "ya no la usa nadie")
        g.soltar()
        self.assertEqual(ejecutar.Grupo(self.proy).lugar(A, "z")["n"], 1)
        c = vecino.copias["a"]                                  # se perdió copiando: las que esperaban no la usaron
        vecino.lugar(A, "x2")
        vecino.dejar(c, "x", perdida=True)
        self.assertEqual(vecino.lugar(A, "x")["n"], 2)

    def test_cancelar_la_que_espera_que_otra_instale(self):
        e = ejecutar.Ejecutor(self.crear()["id"], self.proy)
        c = e.grupo.lugar(A, "1")
        with c["candado"]:
            base.poner(e.id, cortar=1)
            inicio = time.monotonic()
            self.assertRaises(ejecutar.Cancelada, e._copiar, A, {}, c)
        self.assertLess(time.monotonic() - inicio, 20)

    def test_encolada_que_arranca_tarde(self):
        t = self.crear(con_dueno=False)
        base.poner(t["id"], creada=time.time() - 40)
        self.assertEqual(base.lista()[0]["estado"], "error")
        config.ARCHIVO.write_text("[pc a]\n")
        fin = {"codigo": 0, "motivo": None}
        with mock.patch.object(red, "medir", return_value={**medida(), "activos": []}), \
                mock.patch.object(ejecutar.Ejecutor, "_intento", return_value=fin):
            self.assertEqual(ejecutar.Ejecutor(t["id"], self.proy).correr(), 0)
        self.assertEqual([base.tarea(t["id"])[k] for k in ("estado", "nota")], ["lista", ""])

    def test_tunel(self):
        """Con un ssh de mentira: que no se frene si escribe mucho, y que salga si matan a enjambre."""
        falso = self.d / "ssh"
        falso.write_text("#!/bin/bash\nsleep 1.5\nhead -c 300000 /dev/zero | tr '\\0' '\\n' >&2\ntouch %s/sigue\n%s\n" % (
            self.d, 'eval "${@: -1}"'))
        falso.chmod(0o755)
        with mock.patch.dict(os.environ, PATH="%s:%s" % (self.d, os.environ["PATH"])):
            p = ejecutar.Ejecutor(1, self.proy)._tunel(A, [(1, 2)])
        self.addCleanup(p.stderr.close)
        self.addCleanup(p.kill)
        self.hasta((self.d / "sigue").exists)
        time.sleep(0.3)
        self.assertIsNone(p.poll())
        p.stdin.close()                 # lo que pasa al morir enjambre
        p.wait(30)

    def test_cola_que_no_se_puede_usar(self):
        for error in (sqlite3.OperationalError("disk I/O error"), sqlite3.OperationalError("database or disk is full")):
            with mock.patch.object(base, "abrir", side_effect=error), mock.patch("sys.stderr", io.StringIO()) as e:
                self.assertEqual(cli.main(["cola"]), 2)
            self.assertIn("lugar en el disco", e.getvalue())


if __name__ == "__main__":
    unittest.main()
