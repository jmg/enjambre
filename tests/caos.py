#!/usr/bin/env python3
"""Muchas tareas mientras al azar se corta la señal, se congelan PCs y se matan procesos.

De cada tarea comprueba que la salida llegó entera y en orden, que el código y el archivo
traído son los correctos, y que nunca corrió en dos lugares a la vez.
Uso: python3 tests/caos.py [segundos] [semilla]
"""
import hashlib
import random
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import simular as S

# Cada intento deja una marca por décima de segundo, con la hora: así se ve si dos se pisaron.
TAREA = r"""echo "I {i}"; f=~/caos/{i}.$(date +%s%N); mkdir -p sal
for n in $(seq {n}); do echo "L$n"; date +%s.%N >> $f; [ $((n % 7)) != 0 ] || [ {bulto} = 0 ] || {{ head -c {bulto} /dev/zero | tr '\0' x | fold -w 1000; echo; }}; sleep 0.{pausa}; done
echo "{i}-listo" > sal/{i}.txt; echo FIN; exit {codigo}"""


def maldades(pc, azar, redes, fin, cuenta):
    def anotar(x):
        cuenta[x] = cuenta.get(x, 0) + 1
    while time.time() < fin:
        time.sleep(azar.uniform(0.5, 9))
        que = azar.choice(["mudo", "mudo", "corte", "corte", "corte", "lento", "congelada", "matar", "matar"])
        anotar(que)
        if que == "mudo":
            redes[pc].mudo = True
            time.sleep(azar.choice([1, 5, 14, 25]))
            redes[pc].volver()
        elif que == "corte":
            redes[pc].cortar()
            time.sleep(azar.choice([0, 0.5, 3, 20]))
            redes[pc].volver()
        elif que == "lento":
            redes[pc].mbs = azar.choice([0.3, 2, 25])
        elif que == "congelada":
            S.sh("docker", "pause", "%s-%s" % (S.MARCA, pc))
            time.sleep(azar.choice([2, 10, 25]))
            S.sh("docker", "unpause", "%s-%s" % (S.MARCA, pc))
        else:           # un proceso de enjambre cualquiera: el conectado o el que maneja la tarea
            S.en_pc(pc, "kill -9 $(pgrep -f \"'agente','exec'\" | shuf -n1)")
    redes[pc].volver()
    redes[pc].mbs = 25


def revisar(i, n, codigo, bulto, salida, error, rc, caso):
    """Lo que se vio: uno o más intentos, todos desde L1 y sin saltos, y el último entero."""
    if rc == 75 or (rc == 1 and "sigue ocupada" in error):
        return "perdida"            # se perdieron 3 PCs seguidas: es lo que tiene que decir
    assert rc == codigo, "código %s en lugar de %s\n%s" % (rc, codigo, error[-1500:])
    intentos = salida.split("I %d\n" % i)
    assert intentos[0] == "", "empieza con otra cosa: %r" % intentos[0][:200]
    entero = "".join("L%d\n" % k + (("x" * 1000 + "\n") * (bulto // 1000)
                     if k % 7 == 0 else "") for k in range(1, n + 1)) + "FIN\n"
    assert intentos[-1] == entero, "la salida no está entera: %d de %d bytes, %s\n%s" % (
        len(intentos[-1]), len(entero), hashlib.md5(intentos[-1].encode()).hexdigest(), error[-1500:])
    for x in intentos[1:-1]:
        assert entero.startswith(x), "un intento anterior tiene la salida mezclada: %r" % x[-200:]
    assert (caso.p / ("sal/%d.txt" % i)).read_text() == "%d-listo\n" % i, "no trajo el archivo"
    return "bien" if len(intentos) == 2 else "bien tras repetirla"


def principal():
    segundos = int(sys.argv[1]) if len(sys.argv) > 1 else 120
    semilla = int(sys.argv[2]) if len(sys.argv) > 2 else random.randrange(10 ** 6)
    azar = random.Random(semilla)
    print("semilla %d, %d s" % (semilla, segundos), flush=True)
    sys.argv[1:] = []
    malos, cuenta, hechas = [], {}, {}
    try:
        S.levantar()
        for pc in "abd":
            S.en_pc(pc, "mkdir -p ~/caos")
        redes = {pc: S.Wifi(pc) for pc in "abd"}
        caso = S.Caso("caos", pcs="abd", archivos={"x": "x"}, redes=redes, tolerancia=20)
        fin = time.time() + segundos
        for k, pc in enumerate("abd"):
            threading.Thread(target=maldades, args=(pc, random.Random(semilla + k), redes, fin, cuenta), daemon=True).start()

        def una(i):
            if time.time() > fin:
                return
            r = random.Random(semilla * 1000 + i)
            n, codigo, bulto = r.randint(5, 60), r.choice([0, 0, 0, 3]), r.choice([0, 1000, 300000])
            p = caso.abrir("correr", "--cpus", "1", "--memoria", "50M", "--traer", "sal/%d.txt" % i, TAREA.format(
                i=i, n=n, codigo=codigo, bulto=bulto, pausa=r.randint(1, 3)))
            try:
                o, e = p.communicate(timeout=400)
                como = revisar(i, n, codigo, bulto, o.decode(), e.decode(), p.returncode, caso)
            except subprocess.TimeoutExpired:
                p.kill()
                como = "MAL"
                malos.append("tarea %d: colgada\n%s" % (i, p.communicate()[1].decode()[-1500:]))
            except AssertionError as error:
                como = "MAL"
                malos.append("tarea %d: %s" % (i, error))
            hechas[como] = hechas.get(como, 0) + 1
        with ThreadPoolExecutor(10) as g:
            list(g.map(una, range(100000)))
        # ¿Alguna corrió en dos lugares a la vez?
        tramos = {}
        for pc in "abd":
            for linea in S.en_pc(pc, "cd ~/caos && for f in *; do echo $f $(head -1 $f) $(tail -1 $f); done").splitlines():
                c = linea.split()
                if len(c) == 3:
                    tramos.setdefault(c[0].split(".")[0], []).append((float(c[1]), float(c[2]), pc))
        for i, lista in tramos.items():
            lista.sort()
            for (a, b, pc), (a2, b2, pc2) in zip(lista, lista[1:]):
                if a2 < b:
                    malos.append("tarea %s: corrió en %s y %s a la vez durante %.1f s" % (i, pc, pc2, min(b, b2) - a2))
        time.sleep(3)
        for pc in "abd":
            quedo = S.en_pc(pc, "ps ax -o args | grep -E \"caos/|'agente'\" | grep -v grep")
            if quedo:
                malos.append("quedó algo corriendo en %s: %s" % (pc, quedo[:300]))
        print("tareas: %s\nmaldades: %s\nintentos en total: %d" % (hechas, cuenta, sum(map(len, tramos.values()))))
    finally:
        subprocess.run("docker unpause $(docker ps -aq -f name=%s-); docker rm -f $(docker ps -aq -f name=%s-)" % (S.MARCA, S.MARCA),
                       shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(S.TMP, ignore_errors=True)
    print("\n".join(malos[:8]) if malos else "todo bien")
    return 1 if malos else 0


if __name__ == "__main__":
    sys.exit(principal())
