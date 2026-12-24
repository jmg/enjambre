import errno
import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from enjambre import base, cli, config, copia, datos, partir, reparto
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


    def test_carpeta_compartida(self):
        """Primero la PC del disco, aunque esté más cargada; después esta, si la montó. Las otras, nunca."""
        disco, aca = PC("disco", "d", datos="/datos", datos_id="1", preferencia=-9), PC("aca", "", datos="/home/x/datos")
        m = {"disco": medida(uso=.9), "aca": medida(), "b": medida()}
        leer, llena = [tarea("1", datos="leer")], {"disco": [tarea("x", 12)]}
        pcs = (aca, B, disco)
        self.assertEqual(self.turno("1", leer, m, pcs=pcs), "disco")
        self.assertEqual(self.turno("1", leer, m, llena, pcs=pcs), "aca")
        self.assertIsNone(self.turno("1", leer, m, llena, pcs=(PC("aca", ""), B, disco)))
        self.assertIsNone(self.turno("1", [tarea("1", datos="escribir")], m, llena, pcs=pcs))
        self.assertIn(self.turno("1", [tarea("1")], m, pcs=pcs), ("aca", "b"))


class Datos(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        (self.d / "montajes").write_text("")
        for p in (mock.patch.dict(os.environ, HOME=str(self.d)), mock.patch.object(config, "MONTAJES", self.d / "montajes"),
                  mock.patch.object(config, "DIR_CONFIG", self.d), mock.patch.object(config, "ARCHIVO", self.d / "config.ini")):
            p.start()
            self.addCleanup(p.stop)
        (self.d / "config.ini").write_text("[pc aca]\n[pc a]\nssh = ana@a\nactiva = no\n[pc b]\nssh = b\n")

    def test_config_y_montaje(self):
        self.assertRaises(Error, config.disco)
        config.poner_datos("b", "/vieja", "m0", True)
        config.poner_datos("a", "/mis datos", "m1", False)
        self.assertEqual([(p.nombre, p.datos, p.datos_id) for p in config.pcs(True)],
                         [("aca", "", ""), ("a", "/mis datos", "m1"), ("b", "", "")])
        linea = "ana@a:%s/. %s/datos fuse.sshfs %s,nosuid,user_id=1000 0 0\n"
        for origen, modo, espero in (("/mis\\040datos", "rw", str(self.d / "datos")), ("/mis\\040datos", "ro", ""), ("/otra", "rw", "")):
            (self.d / "montajes").write_text("proc /proc proc rw 0 0\n" + linea % (origen, self.d, modo))
            self.assertEqual(config.pcs()[0].datos, espero)

    def test_orden_sshfs(self):
        orden = datos.orden_sshfs(PC("a", "ana@a", ["-o", "Ciphers=x,y"], tolerancia=60, datos="/mis datos"), "/p")
        self.assertEqual(orden[:3], ["sshfs", "ana@a:/mis datos/.", "/p"])
        self.assertIn("Ciphers=x\\,y", orden[4])
        self.assertRaises(Error, datos.orden_sshfs, PC("a", "a", ["-F", "/mi carpeta/ssh"], datos="/d"), "/p")
        for tolerancia in (10, 17, 90, 300):       # un corte de esa duración: TCP puede volver recién al doble
            orden = datos.orden_sshfs(PC("a", "a", tolerancia=tolerancia, datos="/d"), "/p")[4]
            cada, veces = map(int, re.search("ssh -o ServerAliveInterval=(\\d+) -o ServerAliveCountMax=(\\d+) ", orden).groups())
            self.assertGreater(cada * (veces + 1), 2 * tolerancia + 1)

    def test_consejos_sin_peligro(self):
        """Sobre una carpeta que ya existe nunca se aconseja cambiarle el dueño."""
        for codigo, va, no_va in ((errno.ENOENT, "$USER /etc'", "compartida"), (errno.EACCES, "$USER /etc/compartida'", "/etc'"),
                                  (errno.ENOTDIR, "ser una carpeta", "sudo"), (errno.ENOSPC, "lugar", "sudo")):
            with mock.patch.object(datos, "mirar", side_effect=OSError(codigo, "no")), self.assertRaises(Error) as e:
                datos._alla(PC("a", "a", datos="/etc"), "marca")
            self.assertIn(va, str(e.exception))
            self.assertNotIn(no_va, str(e.exception))

    def test_comando_con_opciones_perdidas(self):
        for partes in (["./una.sh", "--datos-escribir"], ["make", "test", "--una-vez"], ["./una.sh", "--datos", "/x"]):
            with self.assertRaises(Error) as e:
                cli.comando_de(partes)
            self.assertIn("-- " + " ".join(partes), str(e.exception))
            self.assertEqual(cli.comando_de(["--", *partes]), " ".join(partes))
        self.assertEqual(cli.comando_de(["./una.sh --datos"]), "./una.sh --datos")
        self.assertEqual(cli.comando_de(["npm", "test", "--", "--silent"]), "npm test -- --silent")

    def test_no_toca_una_carpeta_con_cosas(self):
        (self.d / "datos").mkdir(0o755)
        (self.d / "datos/x").write_text("")
        with self.assertRaises(Error), mock.patch("subprocess.run", side_effect=AssertionError):
            datos._montar(PC("a", "a", datos="/d"))
        self.assertEqual((self.d / "datos").stat().st_mode & 0o777, 0o755)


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
