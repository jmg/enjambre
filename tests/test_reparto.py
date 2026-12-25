import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from enjambre import agente, base, config, copia, partir, red, reparto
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


def vivo(pid):
    return bool(agente.inicio_de(int(pid)))


def hasta(f, que, limite=30):
    fin = time.monotonic() + limite
    while time.monotonic() < fin:
        if f():
            return
        time.sleep(0.02)
    raise AssertionError("no pasó a tiempo: " + que)


class Conexion:
    """Una conexión con la parte de allá, que habla como red.py pero cuando uno quiere."""

    def __init__(self, casa, cmd, antes="", **tarea):
        self.p = subprocess.Popen([sys.executable, "-I", "-c", antes + red.ARRANQUE, "correr"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={**os.environ, "HOME": str(casa)})
        self.mandar(red._sobre() + json.dumps({"uid": "x-1", "dir": "", "cmd": cmd, "nueva": True, **tarea}).encode() + b"\n")
        self.datos, self.cuando = b"", 0
        threading.Thread(target=self._leer, daemon=True).start()
        hasta(lambda: self.datos or self.p.poll() is not None, "contestar")

    def _leer(self):
        for d in iter(lambda: self.p.stdout.read1(65536), b""):
            self.cuando = time.monotonic()
            self.datos += d

    def mandar(self, texto):
        try:
            self.p.stdin.write(texto)
            self.p.stdin.flush()
        except OSError:
            pass

    def latir(self):
        self.mandar(b"%d %f %f\n" % (len(self.datos), self.cuando, time.monotonic()))

    def tramas(self, tipo):
        d, salida = self.datos[len(agente.MAGIA):], []
        while len(d) >= 5 and len(d) >= 5 + struct.unpack(">I", d[1:5])[0]:
            n = 5 + struct.unpack(">I", d[1:5])[0]
            salida += [d[5:n]] if d[:1] == tipo else []
            d = d[n:]
        return salida

    def fin(self):
        hasta(lambda: self.tramas(b"f") or self.p.poll() is not None, "terminar")
        time.sleep(0.05)
        return json.loads(self.tramas(b"f")[0]) if self.tramas(b"f") else self.p.returncode

    def cerrar(self):
        self.p.kill()
        self.p.wait()
        self.p.stdin.close()


class Agente(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)          # sin su carpeta, además, se corta lo que haya quedado
        self.d = Path(t.name).resolve()

    def entrar(self, cmd="", **k):
        c = Conexion(self.d, cmd, **k)
        self.addCleanup(c.p.stdout.close)
        self.addCleanup(c.cerrar)
        return c

    def leer(self, nombre):
        f = self.d / nombre
        hasta(lambda: f.exists() and f.read_text().endswith("\n"), nombre)
        return f.read_text().split()

    def test_no_queda_nada_suelto_y_corre_como_siempre(self):
        """Lo que se suelta solo, un proceso con un nombre cortado al medio, y las señales."""
        shutil.copy("/bin/sleep", self.d / ("a" * 14 + "ñ"))
        c = self.entrar("trap 'echo HUP' HUP; kill -HUP $$; cat /proc/$PPID/comm; ./a*ñ 300 & (setsid sh -c '"
                        "echo $$ > suelto; exec sleep 300' >/dev/null 2>&1 &); until [ -s suelto ]; do sleep 0.1; done; sleep 0.1")
        c.latir()
        self.assertEqual((c.fin()["codigo"], b"".join(c.tramas(b"o"))), (0, b"HUP\nenjambre\n"))
        self.assertFalse(vivo(self.leer("suelto")[0]))

    def test_corre_una_sola_vez(self):
        """Un pedido o un latido que llegan tarde no la lanzan de nuevo, y si otra conexión la está lanzando no se pierde."""
        cmd = "echo x >> veces"
        tarde, muda = self.entrar(cmd), self.entrar(cmd)
        time.sleep(0.5)
        self.assertFalse((self.d / "veces").exists(), "arrancó sin saber si alguien la espera")
        muda.cerrar()
        c = self.entrar(cmd)            # la carpeta ya está
        c.latir()
        self.assertEqual(c.fin()["codigo"], 0)
        c.mandar(b"listo\n")
        c.p.wait(20)
        tarde.latir()
        self.entrar(cmd)                # otro pedido viejo
        time.sleep(1)
        self.assertEqual(self.leer("veces"), ["x"])

    def test_un_latido_atrasado_no_la_mantiene_viva(self):
        c = self.entrar("echo $$ > pid; exec sleep 300", corte=2)
        c.latir()
        pid, n, cuando = self.leer("pid")[0], len(c.datos), c.cuando
        fin = time.monotonic() + 3
        while time.monotonic() < fin:       # no recibe nada nuevo porque se frenó la pantalla (less), pero está
            viejo = b"%d %f %f\n" % (n, cuando, time.monotonic())
            c.mandar(viejo)
            time.sleep(0.1)
        self.assertTrue(vivo(pid))
        c.latir()
        c.mandar(b"%d %f %f\n" % (n, cuando - 60, time.monotonic()))        # los dos se cruzaron
        hasta(lambda: c.mandar(viejo) or not vivo(pid), "que se corte", 15)
        self.assertEqual(c.fin()["motivo"], "sin contacto")

    def test_se_durmio_la_pc(self):
        """La propia: sigue, porque también se durmió el que manda. Otra: la corta apenas despierta."""
        reloj = "import os,time;r=time.clock_gettime;time.clock_gettime=lambda c:r(c)+100*os.path.exists(%r)\n"
        for local in (True, False):
            with self.subTest(local=local):
                (self.d / "seguir").unlink(missing_ok=True)
                c = self.entrar("trap '' TERM; echo $$ > pid%d; until [ -e seguir ]; do sleep 0.1; done" % local, uid="d-%d" % local,
                                local=local, antes=reloj % str(self.d / ("durmio%d" % local)))
                c.latir()
                pid = self.leer("pid%d" % local)[0]
                viejo = b"%d %f %f\n" % (len(c.datos), c.cuando, time.monotonic())
                (self.d / ("durmio%d" % local)).touch()
                if not local:
                    hasta(lambda: c.mandar(viejo) or not vivo(pid), "cortarla de una, sin esperar a que haga caso", 4)
                time.sleep(1)
                (self.d / "seguir").touch()
                self.assertEqual(c.fin()["motivo"], None if local else "sin contacto")

    def test_corte_de_luz_se_lleva_el_final(self):
        """Queda la marca de que terminó, pero no todo lo que escribió."""
        for uid, queda in (("un-poco", 1000), ("nada", 0)):
            with self.subTest(uid):
                self.entrar("seq 1000", uid=uid).latir()
                hasta(lambda: list(self.d.glob(".enjambre/tareas/%s/fin*" % uid)), "terminar")
                os.truncate(self.d / ".enjambre/tareas" / uid / "salida", queda)
                self.assertEqual(self.entrar(nueva=False, uid=uid).fin(), 3)

    def test_borran_su_carpeta(self):
        for conectada in (True, False):
            with self.subTest(conectada=conectada):
                c = self.entrar("setsid sleep 300 & echo $! $$ > pid; exec sleep 300", corte=60)
                c.latir()
                pids = self.leer("pid")
                if not conectada:
                    c.cerrar()
                shutil.rmtree(self.d / ".enjambre")
                if not conectada:
                    c = self.entrar(nueva=False)
                if conectada:
                    self.assertEqual(c.fin()["motivo"], "sin contacto")
                else:
                    self.assertEqual(c.fin(), 3)
                hasta(lambda: not any(map(vivo, pids)), "que se corte", 5)
                (self.d / "pid").unlink()

    def test_mueren_el_que_la_maneja_y_el_que_manda(self):
        c = self.entrar("setsid sleep 300 & echo $PPID $! $$ > pid; exec sleep 300")
        c.latir()
        maneja, *pids = self.leer("pid")
        c.cerrar()
        with mock.patch.multiple(agente, ACTIVOS=str(self.d / ".enjambre/activos"), TAREAS=str(self.d / ".enjambre/tareas")):
            self.assertEqual([(a["uid"], a["usada"] > 0) for a in agente.activos()], [("x-1", True)])
            os.kill(int(maneja), signal.SIGKILL)
            hasta(lambda: not vivo(maneja), "morir")
            self.assertTrue(all(map(vivo, pids)))
            self.assertEqual(agente.activos(), [])
        self.assertFalse(any(map(vivo, pids)))

    def test_tras_un_reinicio_no_toca_lo_ajeno(self):
        """Los números de antes del reinicio pueden ser ahora de otra sesión de la misma persona."""
        ajeno = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.addCleanup(ajeno.wait)
        self.addCleanup(ajeno.kill)
        d = self.d / ".enjambre/tareas/x-1"
        d.mkdir(parents=True)
        for nombre in ("salida", "contacto", "quien", "hijo"):
            (d / nombre).write_text("%d 1" % ajeno.pid if nombre in ("quien", "hijo") else "")
        self.assertEqual(self.entrar(nueva=False).fin(), 3)
        self.assertIsNone(ajeno.poll())

    def test_se_llena_el_disco_al_arrancar(self):
        """No importa en qué momento: no puede quedar corriendo sin que nadie la maneje."""
        lleno = ("import os;mover=os.rename;van=[]\ndef f(*a):\n van.append(1)\n if len(van)==%d: raise OSError(28,'lleno')\n"
                 " mover(*a)\nos.rename=f\n")
        for vez in (1, 2, 3):
            with self.subTest(vez):
                c = self.entrar("echo $$ > pid; sleep 1; exec sleep 2", antes=lleno % vez, uid="l-%d" % vez)
                c.latir()
                fin = c.fin()
                self.assertIn(fin if isinstance(fin, int) else fin["codigo"], (4, 0))
                if (self.d / "pid").exists():
                    self.assertFalse(vivo(self.leer("pid")[0]))
                    (self.d / "pid").unlink()

    def test_no_se_la_da_por_perdida_si_puede_estar_corriendo(self):
        """Volver a entrar puede fallar de cualquier forma: hasta la tolerancia, no va a otra PC."""
        def sesion(pc, tarea, e, *a):
            e["entro"] = entro
            return 255, "Host key verification failed."
        for entro in (True, False):
            inicio = time.monotonic()
            with mock.patch.object(red, "_sesion", sesion), self.assertRaises(red.Perdida):
                red.correr(PC("a", "a", tolerancia=1), {"uid": "x"}, None)
            self.assertEqual(time.monotonic() - inicio > 1, entro)

    def test_matan_la_parte_conectada_de_esta_pc(self):
        """Un «pkill python3» de la propia tarea: vuelve a entrar y sigue."""
        with mock.patch.dict(os.environ, HOME=str(self.d)), warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            salida = []
            fin = red.correr(PC("aca"), {"uid": "x-1", "dir": "", "cmd": "echo UNO; ps -o pid= --ppid %d | xargs kill -9; sleep 1; "
                                         "echo DOS" % os.getpid()}, lambda canal, datos: salida.append(datos))
        self.assertEqual((fin["codigo"], b"".join(salida)), (0, b"UNO\nDOS\n"))


class Memoria(unittest.TestCase):
    def test_cuenta_lo_que_usa_de_verdad(self):
        """Lo reservado y todavía sin usar no está libre, sea de esta cola o de otra PC. Y lo que usa se
        toma de la misma medida que lo disponible: lo último que avisó la tarea puede ser más nuevo."""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "DIR_DATOS", Path(d)):
            id_ = base.crear("x", config.Proyecto(Path(d)), memoria=1500)
            base.poner(id_, estado="corriendo", pc="a", intentos=1, usada=1500)
            for uid in (base.uid_alla(base.tarea(id_)), "ajena-1"):
                for usada, libre in ((0, 1300), (1500, 2800)):
                    m = medida(disp=2800)
                    m["activos"] = [{"uid": uid, "cpus": 1, "memoria": 1500, "usada": usada, "gpu": False}]
                    if uid == "ajena-1":
                        base.poner(id_, estado="lista", termino=time.time())
                    with base.abrir() as con:
                        r = base.reservas(con, {"a": m})["a"]
                    self.assertEqual(reparto.capacidad(PC("a", "a", dejar_memoria=0), m, r)["memoria"], libre, uid)


if __name__ == "__main__":
    unittest.main()
