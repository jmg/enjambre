import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from enjambre import base, config, copia, partir, red, reparto
from enjambre.config import PC, Error
from enjambre.ejecutar import Ejecutor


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
            carpetas = [x[0] for x in copia.preparacion(config.Proyecto(self.d))]
            self.assertEqual(carpetas, ["."] if "workspaces" in raiz else [".", "web"])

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
                (["priv"], [], True, []))
        grave = 'rsync: [receiver] mkstemp "/home/x/a.Xy" failed: Permission denied (13)'
        self.assertEqual(copia.problemas(grave, Path("/p")), ([], [], False, [grave]))
        self.assertEqual(copia.problemas(
            '** WARNING: connection is not using a post-quantum key exchange algorithm.\nSolo personal autorizado\n'
            'rsync: failed to open "/home/x/a", continuing: Permission denied (13)\n' + grave, Path("/p")), ([], [], False, [grave]))
        self.assertEqual(copia.problemas(
            'rsync: read errors mapping "/p/sub/b.js": No data available (61)\n'
            'WARNING: sub/b.js failed verification -- update discarded (will try again).\n'
            'rsync: [sender] send_files failed to open "/p/e": Too many levels of symbolic links (40)\n'
            'ERROR: sub/b.js failed verification -- update discarded.', Path("/p")), ([], ["sub/b.js", "e"], False, []))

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
        raiz, server = copia.preparacion(p)
        self.assertIn("npm ci", raiz[1])
        self.assertIn("cd server", server[1])
        self.poner("server/requirements.txt", "django")
        raiz2, server2 = copia.preparacion(p)
        self.assertEqual((raiz2, server2[:2]), (raiz, server[:2]))
        self.assertNotEqual(server2[2], server[2])
        self.assertEqual(copia.preparacion(config.Proyecto(self.d, ".", {"preparar": "no"})), [])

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


class Copia(unittest.TestCase):
    """Con rsync y bash de verdad. La otra PC es una carpeta, y ssh, un guion que corre todo ahí."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d, self.dichos = Path(t.name).resolve(), []
        for x in ("casa", "bin", "mi proyecto"):
            (self.d / x).mkdir()
        self.programa("ssh", 'while [ "$1" != pc ]; do shift; done; shift; cd "$D/casa"; exec bash -c "$*"')
        # Arma entornos de mentira. Sin python3-venv los deja a medias, como el de verdad.
        self.programa("python3", """[ "$1" != -V ] || { cat "$D/version"; exit; }
[ "$1 $2 $3" = "-m venv --clear" ] || exit 9
rm -rf "$4"; mkdir -p "$4/bin"; echo armado >> "$D/hechos"; printf '#!/bin/sh' > "$4/bin/python"; chmod +x "$4/bin/python"
[ -e "$D/con-venv" ] || exit 1
cat > "$4/bin/pip" <<'X'
#!/bin/sh
echo pip >> "$D/hechos"; [ -s "${0%/*}/python" ] && echo hola > "${0%/*}/../paquete"
X
chmod +x "$4/bin/pip" """)
        self.programa("npm", 'echo "npm ${PWD##*/}" >> "$D/hechos"; [ ! -e no-instala ]')
        (self.d / "version").write_text("Python 3.12.3\n")
        (self.d / "con-venv").touch()
        self.pc, self.aca = PC("pc", "pc", tolerancia=10), self.d / "mi proyecto"
        self.alla = self.d / "casa" / copia.carpeta(self.proy(), 0)
        for parche in (mock.patch.object(copia, "ssh", lambda pc: [str(self.d / "bin/ssh")]), mock.patch.dict(
                os.environ, D=str(self.d), PATH="%s:%s" % (self.d / "bin", os.environ["PATH"]))):
            parche.start()
            self.addCleanup(parche.stop)

    def programa(self, nombre, texto):
        (self.d / "bin" / nombre).write_text("#!/bin/bash\n" + texto)
        (self.d / "bin" / nombre).chmod(0o755)

    def poner(self, ruta, texto=""):
        (self.aca / ruta).parent.mkdir(parents=True, exist_ok=True)
        (self.aca / ruta).write_text(texto)

    def en_alla(self, orden):
        return subprocess.run(["bash", "-c", orden], cwd=str(self.alla), check=True, stdout=subprocess.PIPE, text=True).stdout

    def proy(self, sub=".", **opciones):
        return config.Proyecto(self.aca, sub, opciones)

    def llevar(self, **k):
        return copia.llevar(self.pc, self.proy(), 0, avisar=self.dichos.append, **k)

    def traer(self, *rutas, **k):
        return copia.traer(self.pc, self.proy(), 0, rutas, avisar=self.dichos.append, **k)

    def preparar(self, sub=".", **opciones):
        """Copia, prepara y devuelve (código, lo que se instaló)."""
        proy = self.proy(sub, **opciones)
        copia.llevar(self.pc, proy, 0)
        (self.d / "hechos").write_text("")
        r = subprocess.run(["bash", "-c", copia.comando_preparar(proy, copia.preparacion(proy))], cwd=str(self.alla),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.salida = r.stdout
        return r.returncode, (self.d / "hechos").read_text().split("\n")[:-1]

    def test_a_la_vista_y_con_su_nombre(self):
        self.poner("a", "1")
        self.llevar()
        self.assertEqual((self.alla.name, self.alla.parent.name), ("mi-proyecto", "c0"))
        self.assertEqual((self.alla / "a").read_text(), "1")
        self.assertFalse([x for x in self.alla.relative_to(self.d / "casa").parts if x.startswith(".")])
        self.assertEqual((self.d / "casa/enjambre-copias").stat().st_mode & 0o777, 0o700)

    def test_el_entorno_se_rehace_si_no_quedo_entero(self):
        self.poner("requirements.txt", "x")
        (self.d / "con-venv").unlink()
        self.assertEqual(self.preparar(), (1, ["armado"]))          # falta python3-venv, o se cortó la luz
        (self.d / "con-venv").touch()
        self.assertEqual(self.preparar(), (0, ["armado", "pip"]))
        self.assertEqual(self.preparar(), (0, []))
        self.poner("requirements.txt", "x y")                        # un cambio común no empieza de cero
        self.assertEqual(self.preparar(), (0, ["pip"]))
        self.en_alla("truncate -s0 ../listo-????????; find .venv -type f -exec truncate -s0 {} +")
        self.assertEqual(self.preparar(), (0, ["armado", "pip"]))    # se cortó la luz apenas terminó
        self.assertEqual(self.en_alla("cat .venv/paquete"), "hola\n")
        (self.d / "version").write_text("Python 3.14.0\n")           # subió de Ubuntu
        self.assertEqual(self.preparar(), (0, ["armado", "pip"]))
        self.assertEqual(self.preparar(), (0, []))
        copia.borrar_copia(self.pc, self.proy(), 0)                  # como dice el mensaje
        self.assertFalse(self.alla.parent.exists())
        self.assertEqual(self.preparar(), (0, ["armado", "pip"]))

    def test_lo_que_genero_la_instalacion_sigue_ahi(self):
        self.poner("de-aca", "original")
        self.poner("borrado", "1")
        orden = ("echo x >> ../veces; mkdir -p logs sub/dist datos; echo g > 'sub/dist/con espacio'; echo g > gana; echo g > .env.x;"
                 " echo tocado > de-aca; echo tocado > borrado; echo pesado > datos/x; ln -s nada enlace")
        listar = "find . ! -name . | LC_ALL=C sort; cat de-aca gana"
        k = dict(preparar=orden, excluir="datos", incluir=".env.x")
        self.assertEqual(self.preparar(**k)[0], 0)
        self.poner("gana", "de acá")
        (self.aca / "borrado").unlink()
        self.assertEqual(self.preparar(**k)[0], 0)
        quedo = self.en_alla(listar)
        self.assertEqual(quedo.split("\n"), ["./.env.x", "./datos", "./datos/x", "./de-aca", "./enlace", "./gana", "./logs", "./sub",
                                              "./sub/dist", "./sub/dist/con espacio", "originalde acá"])
        self.assertEqual(self.preparar(**k)[0], 0)
        self.assertEqual((self.en_alla(listar), self.en_alla("cat ../veces")), (quedo, "x\n"))
        self.assertNotIn("datos", self.en_alla("tar -tf ../listo-*.tar"))      # no se borra: guardarlo sería tenerlo dos veces

    def test_preparar_que_falla(self):
        self.assertEqual(self.preparar(preparar="cd /; echo ROTO; exit 7"), (7, []))
        self.assertIn("ROTO", self.salida)
        self.assertEqual(self.preparar(preparar="exit 7")[0], 7)

    def test_una_vecina_que_no_instala_no_molesta(self):
        for x in ("client", "server", "apps/api"):
            self.poner(x + "/package-lock.json", "{}")
        self.poner("client/no-instala")
        self.assertEqual(self.preparar(), (1, ["npm client"]))
        self.assertEqual(self.preparar("server"), (0, ["npm server"]))
        self.assertEqual(self.preparar("apps/api"), (0, ["npm api"]))
        self.assertEqual(self.preparar("server"), (0, []))
        (self.aca / "client/no-instala").unlink()
        self.assertEqual(self.preparar(), (0, ["npm client"]))
        self.poner("server/requirements/base.txt")                   # "preparar" es uno solo: igual desde cualquier lado
        self.assertEqual(self.preparar(preparar="npm x"), (0, ["npm mi-proyecto"]))
        self.assertEqual(self.preparar("server", preparar="npm x"), (0, []))

    def test_que_instala(self):
        self.poner("pyproject.toml", '[project]\nname = "x"\n[project.optional-dependencies]\ntest = [\n  "a",\n]\ndocs = ["b"]\n'
                   '[dependency-groups]\ndev = ["c"]\n[tool.x]\ntests = 1\n')
        self.assertIn("pip install -q --disable-pip-version-check -e '.[test]' --group dev pytest", copia.preparacion(self.proy())[0][1])
        self.poner("pyproject.toml", "[tool.ruff]\nline-length = 100\n")
        self.assertEqual(copia.preparacion(self.proy()), [])
        self.poner("requirements/tests.txt", "a")
        self.poner("requirements/requirements.txt", "a")
        (carpeta, comando, _), = copia.preparacion(self.proy())
        self.assertEqual(carpeta, ".")
        self.assertIn("-r requirements/requirements.txt -r requirements/tests.txt", comando)
        self.poner("web/package.json", "{}")
        for pide, lock, texto, espero in (
                ("", "yarn.lock", "# yarn lockfile v1\n", "-p yarn -c 'yarn install --frozen-lockfile"),
                ("yarn@1.22.19", "yarn.lock", "# yarn lockfile v1\n", "-p yarn@1.22.19 -c 'yarn install --frozen-lockfile"),
                ("yarn@4.17.1+sha512.ab", "yarn.lock", "\n__metadata:\n  version: 8\n",
                 "-p @yarnpkg/cli-dist@4.17.1 -c 'yarn install --immutable"),
                ("pnpm@9.1.0", "pnpm-lock.yaml", "", "-p pnpm@9.1.0 -c 'pnpm install --frozen-lockfile")):
            self.poner("web/" + lock, texto)
            self.poner("web/package.json", json.dumps({"packageManager": pide}))
            self.assertIn("npx --yes " + espero, copia.preparacion(self.proy())[1][1])

    def test_traer_cada_uno_a_su_lugar(self):
        self.poner("paquetes/c/x")
        self.llevar()
        self.en_alla("for p in a b; do mkdir -p paquetes/$p/dist; echo $p > paquetes/$p/dist/i; done; "
                     "mkdir -p .git/hooks; echo MALO > .git/hooks/pre")
        self.assertEqual(self.traer("./paquetes/*/dist/", "nada/*", "*/hooks"), ["nada/*", "*/hooks"])
        self.assertEqual([(self.aca / "paquetes" / p / "dist/i").read_text() for p in "ab"], ["a\n", "b\n"])
        self.assertEqual(sorted(os.listdir(str(self.aca))), ["paquetes"])
        self.assertEqual(copia.juntar(self.proy(), ["paquetes/*/dist", "nada", "."], self.aca / "enjambre-resultados/1"), ["nada"])
        self.assertEqual((self.aca / "enjambre-resultados/1/paquetes/b/dist/i").read_text(), "b\n")
        self.assertFalse((self.aca / "enjambre-resultados/1/enjambre-resultados").exists())
        # Ni con un comodín se sale por un enlace, aunque apunte a algo que no existe.
        for destino in (self.d, self.d / "no-existe"):
            (self.aca / "paquetes/z").symlink_to(destino)
            self.assertRaises(Error, self.traer, "paquetes/*/dist")
            (self.aca / "paquetes/z").unlink()

    def test_traer_no_pisa_lo_mas_nuevo(self):
        self.poner("sal/1", "vieja")
        self.poner("sal/2", "vieja")
        for x in "12":
            os.utime(str(self.aca / "sal" / x), (1e9, 1e9))
        self.llevar()
        self.en_alla("echo nueva > sal/1")
        self.poner("sal/2", "de otra parte")
        self.assertEqual(self.traer("sal"), [])
        self.assertEqual([(self.aca / "sal" / x).read_text() for x in "12"], ["nueva\n", "de otra parte"])
        self.assertEqual(self.dichos, [])
        self.programa("date", "echo rsync-hora:1000")                # el reloj de allá atrasa
        self.traer("sal")
        self.assertIn("el reloj de pc", self.dichos[0])

    def test_dos_cambios_en_el_mismo_segundo(self):
        for texto, hora in (("1", 10 ** 18 + 10 ** 8), ("2", 10 ** 18 + 9 * 10 ** 8)):
            self.poner("a", texto)
            os.utime(str(self.aca / "a"), ns=(hora, hora))
            self.llevar()
            self.assertEqual((self.alla / "a").read_text(), texto)

    def test_dice_lo_que_viajo(self):
        datos = os.urandom(3000000)
        (self.aca / "a").write_bytes(datos)
        self.assertGreaterEqual(self.llevar(), 3000000)
        (self.aca / "a").write_bytes(datos[:-9] + b"x" * 9)
        self.assertLess(self.llevar(), 100000)

    def test_lo_que_no_es_un_corte(self):
        """Aunque rsync salga con 12, como en un corte."""
        for dice, espero in (("bash: line 1: rsync: command not found", "falta rsync"),
                             ("mkdir: cannot create directory ‘enjambre-copias’: No space left on device", "lugar")):
            self.programa("ssh", "echo '%s' >&2; exit 12" % dice)
            with self.assertRaisesRegex(red.SinLugar, espero):
                self.llevar()
        self.assertEqual(self.dichos, [])

    def test_se_rehace_justo_mientras_se_copia(self):
        self.poner("a", "1")
        falla = 'n=$(cat "$D/n" 2>/dev/null); echo $((n+1)) > "$D/n"; [ ${n:-0} -ge %d ] || {{ echo "rsync: read errors mapping ' \
                '\\"$D/mi proyecto/a\\": No data available (61)" >&2; exit 23; }}\nexec /usr/bin/rsync "$@"'
        for veces, aviso in ((1, []), (2, ["cambiaba mientras lo copiaba, y allá puede faltar o quedar viejo: a"])):
            self.programa("rsync", falla.replace("{{", "{").replace("}}", "}") % veces)
            (self.d / "n").write_text("0")
            self.llevar()
            self.assertEqual(self.dichos, aviso)

    def test_al_irse_no_queda_copiando(self):
        """Con dos Ctrl-C, KeyboardInterrupt sale de cualquier lado; con --vivo, copia un hilo suelto."""
        self.programa("rsync", 'echo $$ > "$D/pid"; exec sleep 60')

        def cortar():
            if (self.d / "pid").exists() and (self.d / "pid").read_text():
                raise KeyboardInterrupt
        self.assertRaises(KeyboardInterrupt, self.llevar, cortar=cortar)
        hilo = "import threading,time,os\nfrom enjambre import config,copia\ncopia.ssh = lambda pc: ['x']\n" \
               "threading.Thread(target=copia.llevar,daemon=True,args=(config.PC('pc','pc'),config.Proyecto(config.Path(%r)),0)).start()\n" \
               "while not (os.path.exists(%r) and open(%r).read()): time.sleep(.05)" % (str(self.aca), *[str(self.d / "pid2")] * 2)
        pid = int((self.d / "pid").read_text())
        self.programa("rsync", 'echo $$ > "$D/pid2"; exec sleep 60')
        subprocess.run([sys.executable, "-c", hilo], cwd=str(Path(__file__).parents[1]), check=True)
        fin = time.time() + 10
        while time.time() < fin and any(base.inicio_de(p) for p in (pid, int((self.d / "pid2").read_text()))):
            time.sleep(0.05)
        self.assertEqual([base.inicio_de(p) for p in (pid, int((self.d / "pid2").read_text()))], ["", ""])

    def test_compose_no_se_mezcla(self):
        t = {"id": 1, "uid": "u", "intentos": 1, "cpus": 1, "memoria": 1, "gpu": 0, "opciones": {}}
        nombres = []
        for carpeta in ("Mi.Tienda", "_blog", "ñ"):
            e = Ejecutor(1, config.Proyecto(self.d / carpeta))
            e._c = {"n": 0}
            nombres.append(e._spec(t, self.pc, "x", "y")["env"]["COMPOSE_PROJECT_NAME"])
            self.assertRegex(nombres[-1], r"^[a-z0-9][a-z0-9_-]*-c0$")
            e._c = None
            self.assertNotIn("COMPOSE_PROJECT_NAME", e._spec(t, self.pc, "x", "y")["env"])
        self.assertEqual(len(set(nombres)), 3)


if __name__ == "__main__":
    unittest.main()
