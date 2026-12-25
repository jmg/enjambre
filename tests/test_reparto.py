import http.client
import errno
import contextlib
import io
import json
import os
import resource
import socketserver
import re
import shlex
import sqlite3
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
import warnings
from pathlib import Path
from unittest import mock

from enjambre import (agente, base, cli, config, copia, datos, ejecutar, ia, modelos, partir, red, repartidor,
                      reparto)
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
        config.poner_datos("b", "/vieja", "0" * 32, True)
        config.poner_datos("a", "/mis datos", "1" * 32, False)
        self.assertEqual([(p.nombre, p.datos, p.datos_id) for p in config.pcs(True)],
                         [("aca", "", ""), ("a", "/mis datos", "1" * 32), ("b", "", "")])
        linea = "ana@a:%s/. %s/datos fuse.sshfs %s,nosuid,user_id=1000 0 0\n"
        for origen, modo, espero in (("/mis\\040datos", "rw", str(self.d / "datos")), ("/mis\\040datos", "ro", ""), ("/otra", "rw", "")):
            (self.d / "montajes").write_text("proc /proc proc rw 0 0\n" + linea % (origen, self.d, modo))
            self.assertEqual(config.pcs()[0].datos, espero)

    def test_la_otra_pc_no_escribe_en_la_configuracion(self):
        """Un \\r en la marca se volvía a leer como líneas nuevas: con eso agregaba una PC local con su «antes»."""
        antes = (self.d / "config.ini").read_text()
        mala = "0" * 32 + "\r[pc zzz]\rantes = id\r"
        for marca in (mala, "0" * 33, ""):
            self.assertRaises(Error, config.poner_datos, "a", "/d", marca, False)
        c = config._leer()
        c["pc a"]["antes"] = mala
        self.assertRaises(Error, config.guardar, c)
        self.assertEqual((self.d / "config.ini").read_text(), antes)
        for texto in ("[1]", '["x", "y", "z"]', "{}", "7", "[" * 5000, '["x", "y"]'):
            self.assertRaises(red.Perdida, datos._revisado, texto)
        self.assertRaises(OSError, datos._revisado, '[2, "no"]')

    def test_si_no_se_puede_compartir_queda_la_que_habia(self):
        config.poner_datos("b", "/d", "0" * 32, False)
        antes = (self.d / "config.ini").read_text()
        for que in (("b", "/d", True), ("a", "/otra", False)):
            with mock.patch.object(datos, "_alla", return_value=("0" * 32, 1, 1)), mock.patch.object(
                    datos, "montar", side_effect=Error("en uso")), self.assertRaises(Error):
                datos.compartir(*que)
            self.assertEqual((self.d / "config.ini").read_text(), antes, que)

    def test_dos_ordenes_cambian_la_configuracion(self):
        hilos = [threading.Thread(target=config.agregar_pc, args=("n%d" % i, "n%d" % i)) for i in range(20)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join()
        self.assertEqual(len([x for x in config._leer().sections() if x.startswith("pc n")]), 20)
        self.assertEqual([x for x in os.listdir(str(self.d)) if "config" in x], ["config.ini"])

    def test_configuracion_que_es_un_enlace(self):
        """Como los de dotfiles: se cambia el archivo de verdad, y el enlace queda."""
        (self.d / "mios").mkdir()
        (self.d / "config.ini").rename(self.d / "mios/enjambre.ini")
        (self.d / "config.ini").symlink_to("mios/enjambre.ini")
        config.agregar_pc("c", "c")
        self.assertTrue((self.d / "config.ini").is_symlink())
        self.assertIn("[pc c]", (self.d / "mios/enjambre.ini").read_text())

    def test_configuracion_que_no_se_puede_leer(self):
        """No es lo mismo que vacía: agregar una PC borraba las demás."""
        antes = (self.d / "config.ini").read_text()
        with mock.patch("builtins.open", side_effect=lambda f, *a, _abrir=open, **k: _abrir(f, *a, **k) if a[:1] == ("w",)
                        else (_ for _ in ()).throw(PermissionError(13, "Permission denied"))):
            self.assertRaises(Error, config.pcs)
            self.assertRaises(Error, config.agregar_pc, "c", "c")
        self.assertEqual((self.d / "config.ini").read_text(), antes)

    def test_seccion_con_espacios_de_mas(self):
        (self.d / "config.ini").write_text("[pc aca]\n[pc  torre]\nssh = torre\n")
        self.assertRaises(Error, config.agregar_pc, "torre", "x")
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["pc", "pausar", "torre"]), 0)
        self.assertEqual([(p.nombre, p.ssh, p.activa) for p in config.pcs(True)], [("aca", "", True), ("torre", "torre", False)])
        config.quitar_pc("torre")
        self.assertEqual([p.nombre for p in config.pcs(True)], ["aca"])
        dos = "[pc torre]\nssh = nueva\n[pc  torre]\nssh = vieja\n"        # cuál vale no se sabe: que no se pierda ninguna
        (self.d / "config.ini").write_text(dos)
        self.assertRaises(Error, config.agregar_pc, "c", "c")
        self.assertEqual((self.d / "config.ini").read_text(), dos)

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
            propuesta = shlex.split(re.search("enjambre (correr .*)", str(e.exception)).group(1))
            self.assertNotEqual(propuesta[1:], partes)
            cli.comando_de(cli.armar().parse_args(propuesta).comando)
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
                ("vitest --watch false", "vitest run --passWithNoTests --shard=1/2"),
                ("vitest dev -w --passWithNoTests=true --run", "vitest run --run --passWithNoTests --shard=1/2"),
                ("pnpm -w exec vitest --config x.ts run", "pnpm -w exec vitest --config x.ts run --passWithNoTests --shard=1/2"),
                ("jest --watchAll", "jest --passWithNoTests --shard=1/2"),
                ("jest --watchAll false", "jest --passWithNoTests --shard=1/2"),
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
                         "npm run pretest && echo '[enjambre] corriendo los tests' && vitest run --passWithNoTests --shard=2/2 -t 'a b'")
        self.assertEqual(partir.partes_de_tests(self.d, 1, [], 1)[1], ["npm run pretest && echo '[enjambre] corriendo los tests' && vitest run"])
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
        self.poner("c/.enjambre-datos")
        self.assertRaises(Error, config.proyecto, self.d / "c")
        self.assertEqual(config.proyecto(self.d / "c", copiar=False).raiz, self.d / "c")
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


# Lo que el complemento usa de pytest, para probarlo sin tenerlo instalado.
PYTEST = """import os, sys, types
sys.modules.update({x: types for x in os.environ.get("CON", "").split()})
from importlib import import_module
from pathlib import Path
from pytest import hookimpl
ajenos = []
config = types.SimpleNamespace(hook=types.SimpleNamespace(pytest_deselected=lambda items: ajenos.extend(items)))
items = [types.SimpleNamespace(path=f, iter_markers=lambda nombre: []) for f in sorted(Path.cwd().rglob("*")) if f.suffix in (".py", ".rst")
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
        self.poner("pytest/__init__.py", "hookimpl = lambda **k: lambda f: f\ndef UsageError(x): return SystemExit(4)")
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

    def test_pytest_depende_de_otro_archivo(self):
        """Con depends() adentro del test no hay marca: quedaría salteado, y todo «bien»."""
        self.poner("test_a.py")
        for texto, codigo in (("depends(request, ['x'])\n@fixture(scope='session')", 0), ("depends(request,\n  ['test_a.py::x'], scope='session')", 4),
                              ("depends(f(x), ['x'.format(y)])\n@fixture(scope='session')", 0), ("depends(request, ['test_a.py::x[{}]'.format(x)], 'session')", 4)):
            self.poner("test_b.py", texto)
            self.assertEqual(self.pytest(2)[0], [0, 0], texto)      # sin ese complemento, depends() es otra cosa
            with mock.patch.dict(os.environ, CON="pytest_dependency"):
                self.assertEqual(self.pytest(2)[0], [codigo] * 2, texto)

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

    def test_repetir_los_que_fallaron(self):
        """Qué falló antes está anotado en la PC donde corrió cada uno: daría «bien» sin correr lo roto."""
        for script, malas, van in (("jest", ["-f", "--onlyFailures"], ["-t", "x"]), ("playwright test", ["--last-failed"], ["-g", "x"])):
            self.partes(script)
            for x in malas:
                self.assertRaises(Error, partir.partes_de_tests, self.d, 2, [x], 2)
            self.assertEqual(len(partir.partes_de_tests(self.d, 2, van, 2)[1]), 2)
        (self.d / "package.json").unlink()
        self.poner("test_a.py")
        for x in ("--lf", "--last-failed", "--sw", "--stepwise"):
            self.assertRaises(Error, partir.partes_de_tests, self.d, 2, ["-x", x], 2)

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
                ("playwright", "> pretest\nlisto\n[enjambre] corriendo los tests\n[dotenv@17.2.1] injecting env (0) from .env\n", True),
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
        for excluir in ("/dist, *.pem, datos/", "web/src, tmp?/*, dist/***", "web/**, [!a]*1", "web/*/b.txt, **/a/f, [[]a], v/**/c", r"\[a\], v/\*, web/s[\[r]c, [!]", ""):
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

        def llevar(pc, proy, n, cortar=None, avisar=None, borrar=True, fue=()):
            if (self.d / "a").read_text() == "2" and "rama" not in str(hay):
                self.poner("rama/x")            # un git checkout a mitad de la copia
                fue.update(["rama/", "rama/x"])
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

    def test_avisos_de_tests_solo_si_va_a_otra(self):
        (self.d / ".git").mkdir()
        for x in (".env", "test_a.py", "docs/requirements.txt"):
            self.poner(x)
        pausada = PC("c", "c", activa=False)
        for args, avisa in (((), True), (("--en", "aca"), False), (("--en", "c"), True)):
            with contextlib.redirect_stderr(io.StringIO()) as e, contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
                    config, "pcs", lambda todas=False: [PC("aca"), B] + [pausada] * todas), mock.patch.object(partir, "correr_grupo"), \
                    mock.patch.object(partir, "pcs_utiles", return_value=2), mock.patch.object(cli, "al_cortar"), mock.patch("os.getcwd", return_value=str(self.d)):
                cli.c_tests(self.leer("tests", *args))
            self.assertEqual(["de Python de docs" in e.getvalue(), "no copio .env" in e.getvalue()], [avisa] * 2)

    def test_dos_veces_en_el_mismo_segundo(self):
        """Al repetir una parte se borra su carpeta: no puede ser la misma que usa el otro."""
        self.poner("a.test.js")
        self.poner("package.json", '{"scripts": {"test": "node --test"}}')
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
                partir, "correr_grupo") as g, mock.patch.object(partir, "pcs_utiles", return_value=1), mock.patch.object(cli, "al_cortar"), \
                mock.patch("os.getcwd", return_value=str(self.d)), mock.patch("time.strftime", return_value="20261225-030000"):
            for _ in range(2):
                cli.c_tests(self.leer("tests"))
        self.assertEqual(len({x[1]["separar"] for x in g.call_args_list}), 2)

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

    def test_tope_de_las_copias(self):
        """tope_mbps llega a rsync, también con coma. Uno que rsync tomaría como «sin tope» no se acepta."""
        class Hasta(BaseException):
            pass

        def orden():
            with mock.patch.object(copia.subprocess, "Popen", side_effect=Hasta) as p, self.assertRaises(Hasta):
                copia._rsync(config.buscar_pc("a"), ["x", "a:y"])
            return [x for x in p.call_args[0][0] if x.startswith("--bwlimit")]
        for texto, esperado in (("", []), ("tope_mbps = 0", []), ("tope_mbps = 40", ["--bwlimit=5000KB"]),
                                ("tope_mbps = 2,5", ["--bwlimit=312KB"])):
            config.ARCHIVO.write_text("[pc a]\nssh = a\n%s\n" % texto)
            self.assertEqual(orden(), esperado, texto)
        for texto in "-1", "nan", "inf", "0.001", "mucho":
            config.ARCHIVO.write_text("[pc a]\nssh = a\ntope_mbps = %s\n" % texto)
            with self.assertRaises(Error, msg=texto):
                config.pcs()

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
            self.assertEqual(pasaron(-9999, 0), 1, "el reloj estaba adelantado y lo corrigieron")

    def test_pc_que_se_queda_colgada(self):
        """Deja entrar y no contesta más: si ya estaba caída, no puede demorar 15 s cada orden."""
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ssh", 1)) as r:
            for espera, limite in ((6, 15), (2, 7)):
                self.assertRaises(red.Perdida, red.medir, A, espera)
                self.assertEqual(r.call_args[1]["timeout"], limite)

    def test_probar_la_saca_de_las_caidas(self):
        config.ARCHIVO.write_text("[pc a]\nssh = a\n")
        red.marcar_caida(A, "timed out")
        sana = {**medida(), "activos": [], "host": "a", "arranque": "x", "python": "3"}
        with mock.patch.object(red, "medir", return_value=sana), mock.patch.object(red, "correr", side_effect=red.Perdida("x")), \
                mock.patch("sys.stdout", io.StringIO()):
            cli.main(["pc", "probar", "a"])
            self.assertEqual(list(red.medidas([A])[0]), ["a"])

    def test_guardar_la_pc_solo_si_sirve(self):
        def chica(grande, m, r=(), terminaron=()):
            m = {**m, "activos": [{"usada": 0, "gpu": False, **x} for x in (*r, *terminaron)]}
            return reparto.turno("chica", [grande, tarea("chica", 1, 100)], [A], {"a": m}, {"a": list(r)}, reparto.PACIENCIA + 5)
        m = medida(cpus=12, mem=32000, disp=14000)              # 17 GB los usa otro programa
        self.assertEqual(chica(tarea("g", 4, 20000), m), "a")
        self.assertIsNone(chica(tarea("g", 4, 20000), m, [tarea("x", 1, 9000, usada=9000)]), "entra cuando termine x")
        ocupada = medida(gpus=[{**GPU, "libre": 100}])
        self.assertEqual(chica(tarea("g", 4, gpu=True, gpu_memoria=5000), ocupada), "a")
        self.assertIsNone(chica(tarea("g", 4, gpu=True, gpu_memoria=5000), ocupada, [tarea("x", 1, gpu=True)]))
        # x terminó recién, y lo que se midió es de antes: si entra otra chica, la grande no entra nunca.
        self.assertIsNone(chica(tarea("g", 4, 20000), m, terminaron=[tarea("x", 1, 9000, usada=9000)]))
        self.assertIsNone(chica(tarea("g", 4, gpu=True, gpu_memoria=5000), ocupada, terminaron=[tarea("x", 1, gpu=True)]))
        # Dos placas: una la tiene un modelo de IA, y la otra se libera cuando termine x.
        dos, ia = medida(gpus=[{**GPU, "libre": 100}] * 2), tarea("ia", 1, gpu=True, sin_fin=True)
        self.assertIsNone(chica(tarea("g", 4, gpu=True, gpu_memoria=5000), dos, [ia, tarea("x", 1, gpu=True)]))
        self.assertEqual(chica(tarea("g", 4, gpu=True, gpu_memoria=5000), dos, [ia, {**ia, "uid": "ia2"}]), "a")
        tests = dict(una_por_pc=True, raiz="/p")
        self.assertEqual(chica(tarea("t2", 4, grupo="t", **tests), medida(), [tarea("t1", 4, grupo="t", **tests)]), "a")

    def test_modelo_que_prendio_otra_pc(self):
        """Tampoco termina solo: la grande que no entra con él no puede dejar a las chicas esperando para siempre."""
        grande, chica = self.crear(memoria=20000), self.crear(cpus=1, memoria=100)
        base.poner(grande["id"], creada=time.time() - reparto.PACIENCIA - 5)
        activo = {"uid": "de-otra-1", "cpus": 4, "memoria": 16000, "usada": 16000, "gpu": False}
        for sin_fin in (True, False):
            cruda = {**medida(disp=14000), "host": "a", "python": "3", "arranque": "x", "carga": 1, "disco_libre": 9999, "placa_muda": False,
                     "activos": [{**activo, "sin_fin": sin_fin}]}
            m = {"a": red.revisada(cruda)}
            with base.abrir() as con:
                self.assertEqual(reparto.turno(chica["uid"], base.en_espera(con, chica), [A], m, base.reservas(con, m), time.time()),
                                 "a" if sin_fin else None)

    def test_vuelve_a_la_que_se_perdio(self):
        """Si la otra está apagada o no puede con la tarea, no hay que esperarla: puede ser para siempre."""
        config.ARCHIVO.write_text("[pc a]\n[pc b]\n")
        chico = {**medida(mem=1100), "activos": []}
        for b in (chico, red.Perdida("timed out"), {**medida(), "activos": []}):
            corrio = []

            def intento(e, pc, t):
                corrio.append(pc.nombre)
                if len(corrio) == 1:
                    raise red.Suelta("se reinició")
                return {"codigo": 0, "motivo": None}

            def medir(pc, espera):
                if pc.nombre == "a":
                    return {**medida(uso=0 if not corrio else .9), "activos": []}
                if isinstance(b, Exception) or not corrio:
                    raise b if isinstance(b, Exception) else red.Perdida("todavía no")
                return b
            with base.abrir(True) as con:
                con.execute("DELETE FROM medidas")
            with mock.patch.object(red, "medir", medir), mock.patch.object(ejecutar.Ejecutor, "_intento", intento), \
                    mock.patch.object(red, "FRESCA", 0):
                e = ejecutar.Ejecutor(self.crear()["id"], self.proy)
                reloj = threading.Timer(40, e.cancelar.set)
                reloj.start()
                self.addCleanup(reloj.cancel)
                e.correr()
            self.assertEqual((corrio[:1], len(corrio)), (["a"], 2), (b, base.tarea(e.id)["nota"]))

    def test_vuelve_si_la_otra_deja_de_servir(self):
        """La otra contestaba cuando se perdió esta. Después se apaga mientras espera lugar ahí, o resulta que no puede."""
        config.ARCHIVO.write_text("[pc a]\n[pc b]\n")
        for sin_lugar, corren in ((False, ["a", "a"]), (True, ["a", "b", "a"])):
            corrio = []

            def intento(e, pc, t):
                corrio.append(pc.nombre)
                if pc.nombre == "b":
                    raise red.SinLugar("no se pudieron instalar las dependencias")
                if len(corrio) == 1:
                    raise red.Suelta("se reinició")
                return {"codigo": 0, "motivo": None}

            def medir(pc, espera):
                if pc.nombre == "b" and corrio and not sin_lugar:       # la medida de recién decía que estaba
                    raise red.Perdida("timed out")
                return {**medida(uso=0 if pc.nombre == "a" else .5), "activos": [] if sin_lugar or pc.nombre == "a" else [
                    {"uid": "ajena-1", "cpus": 12, "memoria": 1, "usada": 1, "gpu": False}]}
            with base.abrir(True) as con:
                con.execute("DELETE FROM medidas")
            with mock.patch.object(red, "medir", medir), mock.patch.object(ejecutar.Ejecutor, "_intento", intento):
                e = ejecutar.Ejecutor(self.crear()["id"], self.proy)
                reloj = threading.Timer(40, e.cancelar.set)
                reloj.start()
                self.addCleanup(reloj.cancel)
                e.correr()
            self.assertEqual((corrio, base.tarea(e.id)["estado"]), (corren, "lista"), base.tarea(e.id)["nota"])

    def test_vuelve_si_la_otra_nunca_tiene_lugar(self):
        """La otra contesta y podría, pero su memoria la usa un programa que no es de enjambre."""
        config.ARCHIVO.write_text("[pc a]\n[pc b]\n")
        corrio = []

        def intento(e, pc, t):
            corrio.append(pc.nombre)
            if len(corrio) == 1:
                raise red.Suelta("se reinició")
            return {"codigo": 0, "motivo": None}

        def medir(pc, espera):
            return {**medida(disp=28000 if pc.nombre == "a" else 1100), "activos": []}
        with mock.patch.object(red, "medir", medir), mock.patch.object(ejecutar.Ejecutor, "_intento", intento), \
                mock.patch.object(reparto, "PACIENCIA", 2):
            e = ejecutar.Ejecutor(self.crear()["id"], self.proy)
            reloj = threading.Timer(40, e.cancelar.set)
            reloj.start()
            self.addCleanup(reloj.cancel)
            e.correr()
        self.assertEqual((corrio, base.tarea(e.id)["estado"]), (["a", "a"], "lista"))

    def test_dice_cual_ya_fallo(self):
        """Una se perdió y no vuelve, la otra no pudo instalar: el aviso dice las dos cosas."""
        config.ARCHIVO.write_text("[pc a]\n[pc b]\n")
        corrio, dijo = [], []

        def intento(e, pc, t):
            corrio.append(pc.nombre)
            raise red.Perdida("timed out") if pc.nombre == "a" else red.SinLugar("no se pudieron instalar las dependencias")

        def medir(pc, espera):
            if pc.nombre == "a" and corrio:
                raise red.Perdida("timed out")
            return {**medida(uso=0 if pc.nombre == "a" else .5), "activos": []}
        e = ejecutar.Ejecutor(self.crear()["id"], self.proy)

        def avisar(texto):
            dijo.append(texto)
            if "contesta" in texto:
                e.cancelar.set()
        with mock.patch.object(red, "medir", medir), mock.patch.object(ejecutar.Ejecutor, "_intento", intento), \
                mock.patch.object(e, "avisar", avisar):
            reloj = threading.Timer(40, e.cancelar.set)
            reloj.start()
            self.addCleanup(reloj.cancel)
            e.correr()
        self.assertEqual(corrio, ["a", "b"])
        self.assertIn("ninguna PC contesta (a: timed out). Ya fallaron: b", dijo)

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


class Copia(unittest.TestCase):
    """Con rsync y bash de verdad. La otra PC es una carpeta, y ssh, un guion que corre todo ahí."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d, self.dichos = Path(t.name).resolve(), []
        for x in ("casa", "bin", "mi proyecto"):
            (self.d / x).mkdir()
        self.programa("ssh", 'while [ "$1" != pc ]; do shift; done; shift; cd "$D/casa"; export HOME="$PWD"; exec bash -c "$*"')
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
        return subprocess.run(["bash", "-c", orden], cwd=str(self.alla), check=True, stdout=subprocess.PIPE, text=True,
                              env={**os.environ, "HOME": str(self.d / "casa")}).stdout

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
        self.assertEqual(self.preparar(**k)[0], 0)
        quedo = self.en_alla(listar)
        self.assertEqual(quedo.split("\n"), ["./.env.x", "./borrado", "./datos", "./datos/x", "./de-aca", "./enlace", "./gana", "./logs",
                                              "./sub", "./sub/dist", "./sub/dist/con espacio", "originalg", ""])
        self.assertEqual(self.preparar(**k)[0], 0)
        self.assertEqual((self.en_alla(listar), self.en_alla("cat ../veces")), (quedo, "x\n"))
        self.assertNotIn("datos", self.en_alla("tar -tf ../listo-*.tar"))      # no se borra: guardarlo sería tenerlo dos veces
        # Si cambia algo del proyecto, lo generado puede haber quedado viejo: se genera otra vez, y se dice.
        self.poner("de-aca", "cambiado")
        (self.aca / "borrado").unlink()
        self.assertEqual(self.preparar(**k)[0], 0)
        self.assertEqual(self.en_alla("cat ../veces"), "x\nx\n")
        self.assertIn("Instalo de nuevo: la instalación había generado ./.env.x, y el proyecto cambió.", self.salida)
        # Y si lo que cambió pisa lo generado, gana lo de acá.
        self.poner("gana", "de acá")
        self.assertEqual(self.preparar(**dict(k, preparar="[ -e gana ] || echo g > gana; echo g > otro"))[0], 0)
        self.assertEqual(self.en_alla("cat gana"), "de acá")

    def test_no_instala_de_mas(self):
        """Lo que genera un paso no es un cambio del proyecto para el siguiente, y lo que anota yarn o pdm no sale del código."""
        self.programa("npm", 'echo "npm ${PWD##*/}" >> "$D/hechos"; mkdir -p dist; echo x > dist/x')
        for x in ("", "a/", "b/"):
            self.poner(x + "package-lock.json", "{}")
        self.assertEqual(self.preparar(), (0, ["npm mi-proyecto", "npm a", "npm b"]))
        self.assertEqual(self.preparar(), (0, []))
        self.poner("código.js", "1")
        self.assertEqual(self.preparar(), (0, ["npm mi-proyecto", "npm a", "npm b"]))
        for x in ("", "a/", "b/"):
            (self.aca / x / "package-lock.json").unlink()
        k = dict(preparar="echo x >> ../veces; mkdir -p .yarn a/.pdm-build x.egg-info; touch .pnp.cjs .yarn/estado a/.pdm-build/.gitignore x.egg-info/y")
        for texto in "123":
            self.poner("código.js", texto)
            self.assertEqual(self.preparar(**k)[0], 0)
        self.assertEqual(self.en_alla("cat ../veces; ls .pnp.cjs; ls .yarn/estado; ls a/.pdm-build/.gitignore").split(),
                         ["x", ".pnp.cjs", ".yarn/estado", "a/.pdm-build/.gitignore"])

    def test_no_queda_lo_viejo(self):
        for x in "12":
            self.poner("v%s/x" % x, x)
        (self.aca / "actual").symlink_to("v1")
        k = dict(preparar="mkdir -p dist; cp actual/x dist/x; head -c 30000 /dev/zero | tee dist/a dist/b > dist/c")
        self.preparar(**k)
        self.assertEqual(self.en_alla("cat dist/x"), "1")
        (self.aca / "actual").unlink()
        (self.aca / "actual").symlink_to("v2")
        self.preparar(**k)
        self.assertEqual(self.en_alla("cat dist/x"), "2")
        self.en_alla("truncate -s 50000 ../listo-*.tar")             # se cortó la luz
        for _ in range(3):
            self.assertEqual(self.preparar(**k)[0], 0)
            self.assertEqual(self.en_alla("cat dist/? | wc -c"), "90001\n")

    def test_dependencias_en_otro_archivo(self):
        self.poner("pyproject.toml", "[build-system]\nrequires = ['setuptools']\n")
        self.poner("setup.cfg", "[options]\ninstall_requires = a\n")
        self.assertEqual(self.preparar(), (0, ["armado", "pip", "pip"]))
        self.poner("setup.cfg", "[options]\ninstall_requires = b\n")
        self.assertEqual(self.preparar(), (0, ["pip", "pip"]))
        self.poner("requirements.txt", "-r requirements/produccion.txt\n")
        self.poner("requirements/produccion.txt", "--constraint=../topes.txt\n-r produccion.txt\na\n")
        self.poner("topes.txt", "a<2\n")
        self.assertEqual(self.preparar(), (0, ["pip"]))
        self.assertEqual(self.preparar(), (0, []))
        self.poner("topes.txt", "a<3\n")
        self.assertEqual(self.preparar(), (0, ["pip"]))
        self.poner("web/package-lock.json", "{}")
        self.poner("web/prisma/schema.prisma", "1")
        self.assertEqual(self.preparar(), (0, ["npm web"]))
        self.poner("web/prisma/schema.prisma", "2")
        self.assertEqual(self.preparar(), (0, ["npm web"]))
        self.assertEqual(self.preparar(), (0, []))
        self.poner("package.json", '{"workspaces": ["paquetes/*"]}')     # se instala todo desde la raíz
        self.poner("package-lock.json", "{}")
        self.poner("paquetes/db/prisma/schema.prisma", "1")
        self.assertEqual(self.preparar()[1][:1], ["npm mi-proyecto"])
        self.poner("paquetes/db/prisma/schema.prisma", "2")
        self.assertEqual(self.preparar()[1][:1], ["npm mi-proyecto"])

    @unittest.skipUnless(shutil.which("git"), "hace falta git")
    def test_lo_que_git_ignora(self):
        subprocess.run(["git", "init", "-q", str(self.aca)], check=True)
        self.poner(".gitignore", "salida/\naño/\napi/\n")
        for x in ("salida", "año", "api", "web", "-x"):
            self.poner(x + "/package-lock.json", "{}")
        self.assertEqual([x[0] for x in copia.preparacion(self.proy())], ["-x", "web"])
        self.poner("api/.git/HEAD")                                  # otro repositorio, adentro de este
        self.assertEqual([x[0] for x in copia.preparacion(self.proy())], ["-x", "api", "web"])
        # De la salida de una compilación viene su node_modules, que es parte de ella. Un .env, ni de ahí.
        self.poner("salida/.env", "de acá")
        self.llevar()
        for x in ("salida/.env", "salida/venv/m", "salida/server/node_modules/m", ".next/standalone/node_modules/m", "web/node_modules/m", "web/x"):
            self.en_alla("mkdir -p %s; echo x > %s" % (os.path.dirname(x), x))
        for destino in (None, self.aca / "enjambre-resultados/1"):
            self.en_alla(copia.poner_marca(self.proy(), 0) + "touch -c salida/server/node_modules/m .next/standalone/node_modules/m web/*/m web/x")
            self.assertEqual(self.traer("salida", ".next", "web", destino=destino), [])
            self.assertEqual(sorted(str(x.relative_to(destino or self.aca)) for x in (destino or self.aca).rglob("[mx]")),
                             [".next/standalone/node_modules/m", "salida/server/node_modules/m", "web/x"])
        self.assertEqual((self.aca / "salida/.env").read_text(), "de acá")
        self.assertRaises(Error, copia.saltea, self.proy(excluir="[z-a]"))

    @unittest.skipUnless(shutil.which("git"), "hace falta git")
    def test_carpeta_de_trabajo_que_git_ignora(self):
        """No es la salida de una compilación: ahí hay un .env y un .venv de acá."""
        for i, (repo, ignora, mia, sub, ruta) in enumerate((
                ("p0", "pruebas/", "pruebas", "pruebas", "pruebas/."), ("p1", "/*\n!/web/", "web", ".", "*"),
                ("p2", "api/", "api/web", ".", "api/web"), (".", "*", "web", ".", "web"))):
            self.aca = self.d / ("p%d" % i)
            for x in (".env", ".venv/x", "node_modules/x"):
                self.poner("%s/%s" % (mia, x), "de acá")
                os.utime(str(self.aca / mia / x), (1, 1))
            self.poner("package-lock.json", "{}")
            self.poner(mia + "/package-lock.json", "{}")
            for x in (self.d / repo, *([self.aca / "api"] if "api" in mia else [])):
                subprocess.run(["git", "init", "-q", str(x)], check=True)
            (self.d / repo / ".gitignore").write_text(ignora + "\n")
            self.alla = self.d / "casa" / copia.carpeta(self.proy(), 0)
            self.llevar()
            self.en_alla("cd %s; mkdir .venv node_modules; for x in .env .venv/x node_modules/x hecho; do echo de allá > $x; done" % mia)
            with self.subTest(ruta):
                self.assertEqual(copia.traer(self.pc, self.proy(sub), 0, [ruta]), [])
                self.assertEqual({(self.aca / mia / x).read_text() for x in (".env", ".venv/x", "node_modules/x")}, {"de acá"})
                self.assertEqual((self.aca / mia / "hecho").read_text(), "de allá\n")
        self.assertEqual([x[0] for x in copia.preparacion(self.proy())], [".", "web"])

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
        self.poner(".env", "CLAVE=1")
        self.assertEqual(copia.juntar(self.proy(), ["paquetes/*/dist", "nada", "."], self.aca / "enjambre-resultados/1", 0), ["nada"])
        self.assertEqual((self.aca / "enjambre-resultados/1/paquetes/b/dist/i").read_text(), "b\n")
        self.assertEqual(sorted(os.listdir(str(self.aca / "enjambre-resultados/1"))), ["paquetes"])
        # Ni con un comodín se sale por un enlace, aunque apunte a algo que no existe.
        for destino in (self.d, self.d / "no-existe"):
            (self.aca / "paquetes/z").symlink_to(destino)
            self.assertRaises(Error, self.traer, "paquetes/*/dist")
            (self.aca / "paquetes/z").unlink()

    def test_de_cada_parte_solo_lo_suyo(self):
        self.poner("sal/viejo", "x")
        self.llevar()
        r = self.aca / "enjambre-resultados"

        def archivos(d):
            return sorted(str(x.relative_to(d)) for x in d.rglob("*") if not x.is_dir() or x.is_symlink())
        for parte, hace in (("1", "echo 1 > sal/uno; ln -s . 'sal/un enlace'"), ("2", "echo 2 > sal/dos; cp -p sal/viejo 'sal/ñ 2'")):
            self.en_alla(copia.poner_marca(self.proy(), 0) + hace)
            self.assertEqual(self.traer("sal", "s*/[a-z]*", "nada", destino=r / parte), ["nada"])
        self.assertEqual(self.traer("sal/viejo", destino=r / "3"), ["sal/viejo"])
        self.assertEqual((archivos(r / "1"), archivos(r / "2")), (["sal/un enlace", "sal/uno"], ["sal/dos", "sal/ñ 2"]))
        # Lo mismo cuando la parte corrió acá.
        desde = time.time() - 0.02
        self.poner("sal/tres", "3")
        self.assertEqual(copia.juntar(self.proy(), ["sal", "sal/v*"], r / "4", desde), ["sal/v*"])
        self.assertEqual(archivos(r / "4"), ["sal/tres"])

    def test_de_cada_parte_no_viene_lo_instalado(self):
        """rsync da error si en la lista hay algo de una carpeta que se saltea, y la parte quedaba como fallada."""
        self.poner("tests/test_a.py")
        self.llevar()
        r, desde = self.aca / "enjambre-resultados", time.time() - 0.02
        hace = "mkdir -p tests/__pycache__ .venv web/node_modules/m; for x in tests/__pycache__/a tests/ok .venv/a .env web/node_modules/m/i web/ok; do echo x > $x; done"
        self.en_alla(copia.poner_marca(self.proy(), 0) + hace)
        subprocess.run(["bash", "-c", hace], cwd=str(self.aca), check=True)
        for i, (ruta, espero) in enumerate(((".", ["tests/ok", "web/ok"]), ("*", ["tests/ok", "web/ok"]), ("tests", ["tests/ok"]), ("web/*", ["web/ok"]),
                                              ("*/*", ["tests/ok", "web/ok"]))):
            self.assertEqual(self.traer(ruta, destino=r / ("a%d" % i)), [])
            self.assertEqual(copia.juntar(self.proy(), [ruta], r / ("b%d" % i), desde), [])
            for d in "ab":
                hay = sorted(str(x.relative_to(r / (d + str(i)))) for x in (r / (d + str(i))).rglob("*") if x.is_file())
                self.assertEqual([x for x in hay if x != "tests/test_a.py"], espero, (d, ruta))

    def test_comodin_que_entra_en_lo_instalado(self):
        """«*/*» nombra lo de adentro sin pasar por la carpeta: rsync daba error y no venía nada, y uno viejo lo mezclaba."""
        mias = [".venv/lib/x", "venv/lib/x", "node_modules/m.json", "web/venv/lib/x"]
        for x in mias:
            self.poner(x, "de acá")
            os.utime(str(self.aca / x), (1, 1))
        self.llevar()
        hace = "mkdir -p web/lib xvenv/lib sal/.env.test; for x in %s web/lib/x web/m.json xvenv/lib/x sal/.env.test/x; do mkdir -p ${x%%/*}; echo de allá > $x; done" % " ".join(mias)
        self.en_alla(copia.poner_marca(self.proy(), 0) + hace)
        for destino in (self.aca / "enjambre-resultados/1", None):
            self.assertEqual(self.traer("*/lib", "*/*.json", "sal", "*/*/lib", destino=destino), ["*/*/lib"])
            hay = {str(x.relative_to(destino or self.aca)) for x in (destino or self.aca).rglob("*") if x.is_file()}
            self.assertEqual({x for x in hay if "enjambre-resultados" not in x} - set(mias if not destino else ()),
                             {"web/lib/x", "web/m.json", "xvenv/lib/x", "sal/.env.test/x"})
        self.assertEqual({(self.aca / x).read_text() for x in mias}, {"de acá"})

    def test_enlace_a_lo_que_no_se_toca(self):
        """No sale del proyecto, pero lleva a los programas de git o al .venv de acá."""
        for nombre, a in (("g", ".git"), ("env", ".venv"), ("v", "web/venv")):
            self.poner(a + "/hooks/x", "de acá")
            os.utime(str(self.aca / a / "hooks/x"), (1, 1))
            (self.aca / nombre).symlink_to(a)
            self.llevar()
            self.en_alla("mkdir -p %s/hooks; echo de allá > %s/hooks/x" % (a, a))
            for ruta in (nombre + "/hooks", "*/hooks"):
                self.assertRaises(Error, self.traer, ruta)
            self.assertEqual((self.aca / a / "hooks/x").read_text(), "de acá")
            self.en_alla("mkdir -p dist; touch dist/x")
            self.assertEqual(self.traer(nombre, "*/x"), [])         # el enlace, sí, y no molesta a lo demás
            (self.aca / nombre).unlink()
        shutil.move(str(self.aca / ".venv"), str(self.aca / "venv"))
        (self.aca / ".venv").symlink_to("venv")
        self.assertEqual(self.traer(".venv/hooks"), [])             # y si lo nombran
        self.assertEqual((self.aca / "venv/hooks/x").read_text(), "de allá\n")

    def test_comodin_con_muchos_archivos(self):
        """Más nombres de los que entran en una orden. Con esa pila, el tope es de 128 KB."""
        self.programa("ssh", 'while [ "$1" != pc ]; do shift; done; shift; cd "$D/casa"; export HOME="$PWD"; ulimit -s 512; exec bash -c "$*"')
        self.poner("a")
        self.llevar()
        self.en_alla(copia.poner_marca(self.proy(), 0) + "mkdir -p sal/[id]; touch sal/un-nombre-bastante-largo-para-que-no-entren-{1..3000} sal/[id]/x")
        self.assertEqual(self.traer("sal/*", "sal/[id]", destino=self.aca / "enjambre-resultados/1"), [])
        self.assertEqual(len(os.listdir(str(self.aca / "enjambre-resultados/1/sal"))), 3001)
        self.poner("sal/[id]/x")                                     # en esta PC, igual
        self.assertEqual(copia.juntar(self.proy(), ["sal/[id]"], self.aca / "enjambre-resultados/2", 0), [])

    def test_nombre_del_proyecto_igual_al_de_una_marca(self):
        for x in ("reglas", "parte"):
            self.aca = self.d / x
            self.poner("a", "1")
            self.alla = self.d / "casa" / copia.carpeta(self.proy(), 0)
            self.llevar()
            self.en_alla(copia.poner_marca(self.proy(), 0) + "echo 1 > b")
            self.assertEqual(self.traer("b", destino=self.aca / "enjambre-resultados/1"), [])

    def test_no_se_puede_borrar_lo_de_alla(self):
        """Lo de root: rm no puede, y copiar de nuevo daría siempre lo mismo."""
        self.poner("datos/x")
        self.llevar()
        self.en_alla("mkdir datos/node_modules; touch datos/node_modules/x")
        shutil.rmtree(str(self.aca / "datos"))
        self.poner("datos", "ahora es un archivo")
        self.programa("rm", 'echo x >> "$D/veces"; exit 1')
        with self.assertRaisesRegex(Error, "could not make way"):
            self.llevar()
        self.assertEqual((self.d / "veces").read_text(), "x\n")
        (self.d / "bin/rm").unlink()
        self.llevar()
        self.assertEqual((self.alla / "datos").read_text(), "ahora es un archivo")

    @unittest.skipUnless(shutil.which("fish"), "hace falta fish")
    def test_la_otra_persona_usa_fish(self):
        self.programa("ssh", 'while [ "$1" != pc ]; do shift; done; shift; cd "$D/casa"; export HOME="$PWD"; exec fish -c "$*"')
        self.poner("clave.pem", "x")
        self.llevar()
        copia.llevar(self.pc, self.proy(excluir="*.pem"), 0)
        self.assertEqual(self.en_alla("ls"), "")
        self.en_alla(copia.poner_marca(self.proy(), 0) + "echo 1 > b")
        self.assertEqual(self.traer("b", destino=self.aca / "enjambre-resultados/1"), [])

    def test_traer_todo_no_trae_claves_ni_entornos(self):
        self.poner(".env", "la de acá")
        self.llevar()
        self.en_alla("echo de allá > .env; echo x > .env.example; mkdir -p .venv web/node_modules; echo x > .venv/a; "
                     "echo x > web/node_modules/b; echo x > web/c; ln -s falta roto")
        self.assertEqual(self.traer("."), [])
        self.assertEqual(sorted(str(x.relative_to(self.aca)) for x in self.aca.rglob("*")), [".env", ".env.example", "roto", "web", "web/c"])
        self.assertEqual((self.aca / ".env").read_text(), "la de acá")
        self.assertEqual(self.traer(".venv", "roto"), [])           # si lo nombran, sí
        self.assertTrue((self.aca / ".venv/a").exists())
        self.assertTrue([x for x in self.dichos if "«roto» es un enlace a falta" in x], self.dichos)

    def test_claves_que_no_viajan(self):
        for x in (".env", "web/.env.local", "web/.env.example", "node_modules/m/.env", "a/b/.env", ".envrc"):
            self.poner(x, "x")
        self.assertEqual(copia.claves_sin_copiar(self.proy()), [".env", "web/.env.local", "a/b/.env"])
        # Ni mira en lo que se excluye, que puede ser enorme, ni nombra lo que sí va.
        self.assertEqual(copia.claves_sin_copiar(self.proy(excluir="a, *.mp4", incluir="web/.env.local")), [".env"])
        self.assertEqual(copia.claves_sin_copiar(self.proy(incluir="a/b/.env", excluir="web")), [".env"])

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
        self.mandar(red._sobre() + json.dumps({"uid": "x%d-1" % os.getpid(), "dir": "", "cmd": cmd, "nueva": True, **tarea}).encode() + b"\n")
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
        c = self.entrar("echo $$ > pid; exec sleep 300", corte=4)
        hasta(lambda: c.latir() or (self.d / "pid").exists(), "que arranque")
        pid, n, cuando = self.leer("pid")[0], len(c.datos), c.cuando
        fin = time.monotonic() + 6
        while time.monotonic() < fin:       # no recibe nada nuevo porque se frenó la pantalla (less), pero está
            viejo = b"%d %f %f\n" % (n, cuando, time.monotonic())
            c.mandar(viejo)
            time.sleep(0.1)
        self.assertTrue(vivo(pid))
        hasta(lambda: len(c.datos) > n, "que llegue algo nuevo")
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
            self.assertEqual([(a["uid"], a["usada"] > 0) for a in agente.activos()], [("x%d-1" % os.getpid(), True)])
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

    def test_pedazo_de_trama_que_se_saco(self):
        """Se llenó el disco a mitad de una trama y otro se quedó con la reserva: el pedazo ya se había mandado."""
        falla = b'''
class Falla:
    van = 0
    def __init__(self, f):
        self.f = f
    def __getattr__(self, x):
        return getattr(self.f, x)
    def write(self, d):
        if self.van == 0 and d[:1] == b"o" and len(d) > 1000:
            self.van = 1
            return self.f.write(d[:900])
        if self.van == 1:
            time.sleep(0.5)
            self.van += not os.path.exists(os.path.dirname(self.f.name) + "/reserva")
            raise OSError(errno.ENOSPC, "lleno")
        return self.f.write(d)
class Salida:'''
        codigo = red.CODIGO.replace(b"class Salida:", falla[1:], 1).replace(b"buffering=0)\n", b"buffering=0)\n        self.archivo = Falla(self.archivo)\n", 1)
        salida, fin = [], []

        def correr():
            fin.append(red.correr(PC("aca"), {"uid": "x-1", "dir": "", "cmd": "echo hola; sleep 0.5; head -c 9000 /dev/zero; sleep 60"},
                                  lambda canal, datos: salida.append(datos)))
        with mock.patch.dict(os.environ, HOME=str(self.d)), mock.patch.object(red, "CODIGO", codigo):
            threading.Thread(target=correr, daemon=True).start()
            hasta(lambda: fin, "que se entienda el final")
        self.assertEqual((fin[0]["motivo"], salida), ("se llenó el disco de esa PC", [b"hola\n"]))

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
        rapida.en_curso, lenta.en_curso, lenta.velocidad = 0, 1, 26
        self.assertIs(repartidor.elegir([lenta, rapida], lenta), lenta)     # ya tiene leída la charla
        lenta.velocidad = 5
        self.assertIs(repartidor.elegir([lenta, rapida], lenta), rapida)    # se cargó: conviene leerla de nuevo
        lenta.en_curso, lenta.velocidad = 2, 26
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

    def test_aviso_de_que_no_deja_pasar_el_tunel(self):
        """sshd también contesta «open failed» si allá el modelo se apagó, y ahí no hay nada que tocar en sshd."""
        for llego, corta, avisa in ((False, False, 1), (True, False, 0), (False, True, 0)):
            r, dijo = self.replica("a", 1), []
            r.llego = llego
            s = mock.Mock(replica=r, cortar=lambda: corta, avisar=dijo.append)
            with mock.patch.object(ia, "ARRANCA", -1):
                ia.Servidor._oir(s, [b"channel 3: open failed: connect failed: open failed\n"] * 2)
            self.assertEqual(len(dijo), avisa, (llego, corta))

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
                    self.wfile.write(json.dumps(d if isinstance(d, list) else {
                        "total_slots": 2, "timings": {"predicted_per_second": 50}, **d}).encode())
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

    def test_se_entera_si_una_se_carga_y_cuando_se_libera(self):
        """La velocidad de cuando se prendió no vale para siempre. Y una sin pedidos se mide sola, si las otras tienen."""
        inicio, cargada, sigue = time.monotonic(), threading.Event(), threading.Event()
        self.addCleanup(sigue.set)

        def contestar(nombre):
            def f(p):
                lenta = nombre == "a" and cargada.is_set()
                if p.path == "/slots":          # dos respuestas a la vez, y otra que recién lee la pregunta
                    n = int((time.monotonic() - inicio) * (1 if lenta else 40) * 10)
                    return [{"id_task": i, "is_processing": i < 2, "next_token": [{"n_decoded": n}]} for i in range(3)]
                if p.path == "/completion":
                    return {"timings": {"predicted_per_second": 2 if lenta else 50}}
                if p.path == "/largo":
                    sigue.wait(30)
                return {"pc": nombre}
            return f
        with mock.patch.object(repartidor, "MIRAR", .1), mock.patch.object(repartidor, "VIEJA", 1), ThreadPoolExecutor(1) as g:
            a = self.prender("a", contestar("a"))
            self.esperar(lambda: self.listas)
            largo = g.submit(self.pedir, "{}", "/largo")
            self.esperar(lambda: a.en_curso and a.velocidad > 300)      # 2 respuestas a 400
            inicio, _ = time.monotonic(), cargada.set()
            b = self.prender("b", contestar("b"))
            self.esperar(lambda: b.lista and a.velocidad < 25)
            self.assertEqual({json.loads(self.pedir()[1])["pc"] for _ in range(5)}, {"b"})
            sigue.set()
            self.assertEqual(largo.result()[0], 200)
            self.esperar(lambda: self.pedir() and a.velocidad == 2)     # sin pedidos, la mide sola
            cargada.clear()
            self.esperar(lambda: self.pedir() and a.velocidad == 50)
            self.rep.ultimo = 0
            time.sleep(1)               # por si estaba midiendo
            medidas = sum(p.path == "/completion" for p in self.pedidos)
            time.sleep(2)
            self.assertEqual(sum(p.path == "/completion" for p in self.pedidos), medidas, "nadie pregunta y les da trabajo")

    def test_sin_poder_mirar_sigue_con_lo_que_sabia(self):
        """Con «-- --no-slots», llama-server contesta otra cosa."""
        for raro in ({}, [], [1], [{"is_processing": True}], [{"id_task": 1, "is_processing": True, "next_token": []}], None):
            r = repartidor.Replica("a", "/x")
            r.velocidad = 7
            with mock.patch.object(r, "pedir", lambda *_: raro):
                r.mirar()
                r.mirar()
            self.assertEqual(r.velocidad, 7, raro)

    def test_si_se_prende_de_nuevo_cuenta_desde_cero(self):
        """El llama-server nuevo repite los números de pedido del que se cayó, con menos tokens."""
        lleva, caida = [1000], threading.Event()

        def contestar(p):
            if p.path == "/slots":
                lleva[0] += 100
                return [{"id_task": 1, "is_processing": True, "next_token": [{"n_decoded": lleva[0]}]}]
            return None if caida.is_set() else {}
        with mock.patch.object(repartidor, "MIRAR", .1):
            r = self.prender("a", contestar)
            self.esperar(lambda: self.listas)
            r.en_curso = 1
            self.esperar(lambda: r.antes and r.velocidad > 100)
            caida.set()
            self.esperar(lambda: not r.lista and not r.antes)
            lleva[0], r.velocidad, minima = 0, 500, []
            caida.clear()
            self.esperar(lambda: minima.append(r.velocidad) or lleva[0] > 500)
        self.assertGreater(min(minima), 50)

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
        for origen in ("http://localhost:3000", "tauri://localhost"):       # el segundo, un programa de escritorio
            self.assertEqual(self.pedir("", Origin=origen)[0], 200, origen)
        self.pedidos.clear()
        for esperado, pedido in ((400, {"camino": "/v1/mod\x7fels"}), (413, {"Content_Length": "1000000000000"}),
                                 (411, {"Content_Length": "1" * 5000}), (411, {"Content_Length": "\xb2"}), (411, {"Content_Length": "-1"}),
                                 (403, {"Origin": "http://[::1"}), (403, {"Origin": "http://localhost:1@x.com"}), (403, {"Origin": "null"})):
            cod, texto = self.pedir("", **pedido)
            self.assertEqual(cod, esperado, pedido)
            self.assertIn("enjambre: ", json.loads(texto)["error"]["message"])
        self.assertTrue(r.lista, "la dio por caída")
        self.assertEqual([p.path for p in self.pedidos if p.path != "/health"], [])
        self.pedir(X_Conversation_Id="c", X_Otra="o")
        self.assertEqual([(p.headers["X-Conversation-Id"], p.headers["X-Otra"]) for p in self.pedidos if p.path != "/health"], [(None, "o")])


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
