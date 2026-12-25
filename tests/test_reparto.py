import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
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

    def partes(self, script, n=2, **k):
        self.poner("package.json", json.dumps({"scripts": {"test": script}}))
        for i in range(5):
            self.poner("src/a%d.test.js" % i)
        return partir.partes_de_tests(self.d, n, [], 2, **k)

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


# Lo que el complemento usa de pytest, para probarlo sin tenerlo instalado.
PYTEST = """import os, sys, types
from importlib import import_module
from pathlib import Path
from pytest import hookimpl
ajenos = []
config = types.SimpleNamespace(hook=types.SimpleNamespace(pytest_deselected=lambda items: ajenos.extend(items)))
items = [types.SimpleNamespace(path=f) for f in sorted(Path.cwd().rglob("*")) if f.suffix in (".py", ".rst")
         and "pytest" not in f.parts and f.name not in os.environ.get("FALTA", "").split()]
if "-p" in sys.argv:
    p, total = import_module(sys.argv[sys.argv.index("-p") + 1]), len(items)
    p.pytest_collection_modifyitems(config, items)
    assert len(items) + len(ajenos) == total
for x in items:
    print("CORRE", x.path.name, *sys.argv[3:])
sesion = types.SimpleNamespace(config=config, exitstatus=0 if items else 5)
if "-p" in sys.argv:
    p.pytest_sessionfinish(sesion, sesion.exitstatus)
sys.exit(sesion.exitstatus)
"""


class Partes(unittest.TestCase):
    setUp, poner, partes = Carpeta.setUp, Carpeta.poner, Carpeta.partes

    def pytest(self, partes, falta=()):
        """Corre cada parte como en la otra PC. `falta`: por parte, el archivo que esa PC no junta."""
        self.poner("pytest/__init__.py", "hookimpl = lambda **k: lambda f: f")
        self.poner("pytest/__main__.py", PYTEST)
        nombre, comandos = partir.partes_de_tests(self.d, partes, ["-x"], 1)
        with tempfile.TemporaryDirectory() as tmp:
            r = [subprocess.run(["bash", "-c", partir.CON_PYTEST + c], cwd=self.d, stdout=subprocess.PIPE, text=True, env={
                **os.environ, "TMPDIR": tmp, "FALTA": dict(enumerate(falta)).get(i, "")}) for i, c in enumerate(comandos)]
            self.assertEqual((nombre, os.listdir(tmp)), ("pytest", []))
        return [x.returncode for x in r], [re.findall(r"CORRE (\S+) -x", x.stdout) for x in r], [x.stdout for x in r]

    def test_pytest_los_mismos_una_vez(self):
        for i in range(7):
            self.poner("tests/test_%d.py" % i, "x" * i * 100)
        self.poner("tests.py")                  # estos dos los junta solo pytest
        self.poner("docs/uso.rst")
        codigos, corrio, _ = self.pytest(3)
        todos = sorted(["test_%d.py" % i for i in range(7)] + ["tests.py", "uso.rst"])
        self.assertEqual((codigos, sorted(sum(corrio, []))), ([0, 0, 0], todos))
        self.assertTrue(all(corrio), corrio)
        # Si una PC no junta un archivo, los demás no cambian de parte: ninguno queda sin correr.
        for falta in todos[::4]:
            self.assertEqual(self.pytest(3, [falta])[1], [[x for x in corrio[0] if x != falta], *corrio[1:]])

    def test_pytest_parte_vacia(self):
        self.poner("test_a.py")
        self.poner("test_b.py")
        codigos, corrio, salida = self.pytest(2, ["test_a.py test_b.py"])
        self.assertEqual((codigos, corrio[0]), ([0, 0], []))
        self.assertEqual(salida[0], partir.NINGUNO + "\n")

    def test_pytest_por_su_configuracion(self):
        self.poner("app/tests.py")
        self.assertRaises(Error, partir.detectar_tests, self.d)
        self.poner("pytest.ini", "[pytest]\npython_files = tests.py\n")
        self.assertEqual(partir.partes_de_tests(self.d, 4, [], 2), ("pytest", ["python3 -m pytest"]))

    def test_partes_parejas(self):
        archivos = [("t/test_%d.py" % i, 100 + i * i) for i in range(40)]
        semilla, *cortes = partir.cortes(archivos, 5)
        cargas = [0] * 5
        for a, peso in archivos:
            cargas[sum(c < partir.huella(semilla, a) for c in cortes)] += peso
        self.assertLess(max(cargas), 1.15 * sum(cargas) / 5)
        self.assertEqual([len(partir.cortes(archivos[:n], n)) for n in (2, 3, 4)], [2, 3, 4])

    def test_sin_minimo_de_cobertura(self):
        cero = " --coverage.thresholds.100=false" + "".join(
            " --coverage.thresholds.%s=0" % x for x in ("lines", "functions", "statements", "branches"))
        for script, archivo, texto, espero in (
                ("jest --coverage", "jest.config.js", "coverageThreshold: {}", " --coverageThreshold='{}'"),
                ("jest", "jest.config.js", "coverageThreshold: {}", None),
                ("jest --coverage", "jest.config.js", "", None),
                ("vitest run --coverage", "vite.config.ts", "thresholds: { 100: true }", cero),
                ("vitest run", "vitest.config.ts", "coverage: {enabled: true, thresholds: {}}", cero)):
            with self.subTest(script + texto):
                self.poner(archivo, texto)
                avisos = []
                comando = self.partes(script, avisar=avisos.append)[1][0]
                self.assertEqual((comando, len(avisos)), (script + " --passWithNoTests --shard=1/2" + (espero or ""), int(bool(espero))))
                (self.d / archivo).unlink()
        # Vitest no acepta dos veces la misma opción.
        self.assertEqual(self.partes("vitest run --coverage --coverage.thresholds.lines=90")[1][0],
                         "vitest run --coverage --passWithNoTests --shard=1/2" + cero)

    def test_sin_minimo_de_cobertura_pytest(self):
        self.poner("test_a.py")
        self.poner("test_b.py")
        for ini, saca in (("[tool.pytest.ini_options]\naddopts = [\n  '-v',\n  '--cov=x',\n]\n[tool.coverage.report]\nfail_under = 90", True),
                          ("[tool.pytest.ini_options]\naddopts = '--cov=x --cov-fail-under=90'", True),
                          ("[tool.pytest.ini_options]\naddopts = '--cov=x'", False),
                          ("[tool.x]\naddopts = '-v'\ncmd = 'pytest --cov=x --cov-fail-under=90'", False)):
            self.poner("pyproject.toml", ini)
            comandos = partir.partes_de_tests(self.d, 2, [], 2)[1]
            self.assertEqual([c.endswith(" --cov-fail-under=0") for c in comandos], [saca] * 2, ini)

    def test_create_react_app(self):
        self.assertEqual(self.partes("react-scripts test"), ("npm test", ["CI=true npm test"]))

    def test_ninguna_parte_corrio(self):
        for nombre, texto, espero in (
                ("node --test", "\x1b[34mℹ tests 0\x1b[39m\nℹ suites 0\n", True), ("node --test", "# tests 0\n# suites 0\n", True),
                ("node --test", "tests 0\nℹ tests 3\n", False), ("jest", "No tests found, exiting with code 0\n", True),
                ("vitest", "\n\x1b[31mNo test files found, exiting with code 0\x1b[39m\n\nfilter: x\n", True),
                ("vitest", " Test Files  2 passed (2)\n", False), ("playwright", "\n", True), ("playwright", "  2 passed (8.2s)\n", False),
                ("pytest", partir.NINGUNO + "\n", True), ("pytest", "==== 3 passed, 9 deselected in 1s ====\n", False),
                ("go test", "?   \tx/a\t[no test files]\nok  \tx/b\t0.002s [no tests to run]\n", True),
                ("go test", "?   \tx/a\t[no test files]\nok  \tx/b\t0.002s\n", False), ("npm test", "No tests found\n", False)):
            self.poner("reg", "[enjambre] copiando a x\nInstalando...\ntests 5\n[enjambre] corriendo en x\n" + texto + "[enjambre] fin\n")
            self.assertEqual(partir.sin_tests(nombre, self.d / "reg"), espero, (nombre, texto))

    def grupo(self, codigos, salida=(), **k):
        """correr_grupo con un Ejecutor de mentira. Devuelve (código, lo que mostró)."""
        class Falso:
            def __init__(self, id_, proy, grupo, mostrar, avisar):
                self.id, self.mostrar = id_, mostrar

            def correr(self):
                codigo = codigos[self.id - 1]
                with open(base.registro(self.id), "ab") as f:
                    for x in salida:
                        f.write(x)
                        self.mostrar("o", x)
                base.poner(self.id, estado="cancelada" if codigo == 130 else "fallo" if codigo else "lista", codigo=codigo, pc="a")
                return codigo
        dicho = []
        with mock.patch.object(config, "DIR_DATOS", self.d / "datos"), mock.patch.object(partir, "Ejecutor", Falso):
            r = partir.correr_grupo(config.Proyecto(self.d), [("p%d" % i, "x") for i in range(len(codigos))], {}, cpus=1,
                                    memoria=1, gpu=False, prioridad=0, decir=dicho.append, **k)
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.d / "datos")])
        return r, dicho

    def test_codigo_del_grupo(self):
        self.assertEqual(self.grupo([130, 0, 5])[0], 5)

    def test_codigo_del_grupo_cancelado(self):
        self.assertEqual(self.grupo([130, 0])[0], 130)

    def test_rojo_si_ninguna_corrio(self):
        r, dicho = self.grupo([0, 0], [b"# tests 0\n"], tests="node --test")
        self.assertEqual((r, dicho[-1][:27]), (1, "✗ No corrió ningún test. ¿E"))

    def test_linea_sin_fin(self):
        """El costo no puede crecer con el cuadrado de lo que escribe."""
        antes = time.process_time()
        _, dicho = self.grupo([0], [b"x" * 4096] * 1500, todo=True)
        self.assertEqual(sum(x.count("x") for x in dicho), 4096 * 1500)
        self.assertLess(time.process_time() - antes, 4)

    def test_mucha_salida_guardada(self):
        antes = time.process_time()
        _, dicho = self.grupo([1], [b"linea %d de una salida larga\n" % i for i in range(30000)] + [b"FIN\n"])
        self.assertEqual((dicho[-2], len(dicho)), ("    FIN", 83))
        self.assertLess(time.process_time() - antes, 4)


class Vivo(unittest.TestCase):
    setUp, poner, partes = Carpeta.setUp, Carpeta.poner, Carpeta.partes

    def test_saltea_lo_mismo_que_rsync(self):
        for x in ("a.js", ".env", ".env.test", "dist/x", "web/dist/y", "web/src/z.pem", "web/src/a.txt", "web/x/src/b.txt", "target/o",
                  "web/target/o", "node_modules/m/i.js", "datos/base.db", "web/datos", "tmp1/a/f", "tmp1/g", "[a]/x", "v/a/b/c", "v/c"):
            self.poner(x, "x")
        (self.d / "enlace").symlink_to("web")
        self.poner("Cargo.toml")
        for excluir in ("/dist, *.pem, datos/", "web/src, tmp?/*, dist/***", "web/**, [!a]*1", "web/*/b.txt, **/a/f, [[]a], v/**/c", ""):
            proy = config.Proyecto(self.d, ".", {"excluir": excluir, "incluir": ".env" if "pem" in excluir else ""})
            r = subprocess.run(["rsync", "-rln", "--out-format=%n", *copia.filtros(proy), "%s/" % self.d, "%s/no/" % self.d],
                               stdout=subprocess.PIPE, text=True, check=True).stdout.splitlines()
            e = ejecutar.Ejecutor.__new__(ejecutar.Ejecutor)
            e.proy = proy
            archivos, carpetas = e._foto()
            self.assertEqual(sorted([*archivos, *(x + "/" for x in carpetas)]), sorted(x for x in r if x != "./"), excluir)

    def test_foto_ve_enlaces_y_permisos(self):
        self.poner("v1/x")
        self.poner("v2/x")
        self.poner("s.sh")
        (self.d / "actual").symlink_to("v1")
        e = ejecutar.Ejecutor.__new__(ejecutar.Ejecutor)
        e.proy = config.Proyecto(self.d)
        antes = e._foto()
        (self.d / "s.sh").chmod(0o755)
        self.assertNotEqual(antes, e._foto())
        antes = e._foto()
        (self.d / "actual").unlink()
        self.assertEqual(set(antes[0]) - set(e._foto()[0]), {"actual"})

    def test_vivo_borra_lo_que_se_borro(self):
        """Con una carpeta en lugar de la otra PC, y lo que pasa acá antes de cada vuelta."""
        self.poner("a", "1")
        self.poner("cosa/x")
        hay, dicho = [], []

        def llevar(pc, proy, n, cortar=None, avisar=None, borrar=True):
            if (self.d / "a").read_text() == "2" and "rama" not in str(hay):
                self.poner("rama/x")            # un git checkout a mitad de la copia
            subprocess.run(["rsync", "-a", *copia.filtros(proy), "%s/" % self.d, alla], check=True, stderr=subprocess.DEVNULL)

        def pasa(*cosas):
            hay.append(sorted(os.listdir(alla)))
            for f, *args in cosas:
                f(*args)
        pasos = iter([(), [(self.poner, "a", "2")], [(shutil.rmtree, self.d / "rama")], [(self.poner, "a", "3")],
                      [(shutil.rmtree, self.d / "cosa"), (self.poner, "cosa", "un archivo")], ()])
        parar = mock.Mock()
        parar.wait = lambda _: pasa(*next(pasos)) if len(hay) < 6 else True
        with tempfile.TemporaryDirectory() as alla, mock.patch.object(copia, "llevar", llevar), \
                mock.patch.object(copia, "carpeta", lambda *_: alla), \
                mock.patch.object(copia, "ssh", lambda pc: ["bash", "-c", 'eval "$1"']):
            e = ejecutar.Ejecutor.__new__(ejecutar.Ejecutor)
            e.proy, e.avisar = config.Proyecto(self.d), dicho.append
            llevar(B, e.proy, 0)
            e._vivo(B, 0, parar, e._foto())
            self.assertEqual((Path(alla) / "cosa").read_text(), "un archivo")
        self.assertEqual(hay, [["a", "cosa"]] * 2 + [["a", "cosa", "rama"]] + [["a", "cosa"]] * 3)
        self.assertEqual(dicho, ["cambios copiados a b"] * 4)


class Ordenes(unittest.TestCase):
    setUp, poner, partes = Carpeta.setUp, Carpeta.poner, Carpeta.partes

    def leer(self, *args):
        a = cli.armar().parse_args(cli.gpu_sola(args))
        if a.que == "correr":
            cli.opciones_atras(a)
        return a

    def test_gpu_antes_del_comando(self):
        a = self.leer("correr", "--cpus", "2", "--gpu", "python3 x.py", "--traer", "dist")
        self.assertEqual((a.gpu, a.comando, a.traer, a.cpus), ("si", ["python3 x.py"], ["dist"], 2))
        a = self.leer("correr", "--gpu", "make", "-j4", "--gpu", "todo")
        self.assertEqual((a.gpu, a.comando), ("si", ["make", "-j4", "--gpu", "todo"]))
        a = self.leer("correr", "--gpu", "4G", "python3", "x.py", "--gpu", "cuda:0")
        self.assertEqual((a.gpu, a.comando), ("4G", ["python3", "x.py", "--gpu", "cuda:0"]))
        a = self.leer("partir", "--valores", "a,b", "--gpu", "echo {}")
        self.assertEqual((a.gpu, a.plantilla), ("si", "echo {}"))
        a = self.leer("blender", "--gpu", "x.blend", "--cuadros", "1-2", "--gpu", "6g")
        self.assertEqual((a.gpu, a.archivo), ("6g", "x.blend"))
        self.assertEqual(self.leer("tests", "--gpu", "--", "--gpu", "x").extra[-2:], ["--gpu", "x"])

    def test_avisa_si_una_opcion_quedo_en_el_comando(self):
        for args, avisa in ((["./build.sh", "--traer", "dist"], True), (["./build.sh", "--en=x"], True), (["--", "x", "--traer", "y"], False),
                            (["docker", "run", "--cpus", "2"], False), (["./build.sh x", "--traer", "dist"], False)):
            with contextlib.redirect_stderr(io.StringIO()) as e:
                self.leer("correr", *args)
            self.assertEqual("queda como parte del comando" in e.getvalue(), avisa, args)

    def test_ver_de_a_pedazos(self):
        """Un registro puede tener 8 GB."""
        with mock.patch.object(config, "DIR_DATOS", self.d / "datos"), mock.patch.object(cli, "salida_directa") as sale, \
                contextlib.redirect_stderr(io.StringIO()):
            id_ = base.crear("x", config.Proyecto(self.d))
            base.poner(id_, estado="lista", codigo=0)
            base.registro(id_).write_bytes(b"x" * (3 << 20) + b"FIN")
            cli.main(["ver", str(id_)])
        pedazos = [x.args[1] for x in sale.call_args_list]
        self.assertEqual((b"".join(pedazos)[-4:], max(map(len, pedazos))), (b"xFIN", 1 << 20))

    def test_falta_python_alla(self):
        for error, dice in ((red.Perdida("bash: line 1: exec: python3: not found"), "apt install python3"),
                            (red.Rechazo("ana@python3: Permission denied (publickey)."), "ssh-copy-id")):
            with mock.patch.object(red, "medir", side_effect=error), contextlib.redirect_stdout(io.StringIO()) as o:
                self.assertEqual(cli.probar(B), 1)
            self.assertEqual([x in o.getvalue() for x in ("apt install python3", "ssh-copy-id")], [dice == x for x in (
                "apt install python3", "ssh-copy-id")])


if __name__ == "__main__":
    unittest.main()
