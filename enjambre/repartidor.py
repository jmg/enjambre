"""Una sola dirección para varios llama-server: elige a cuál va cada pedido y pasa lo que contesta tal cual llega."""
import http.client
import json
import re
import select
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .panel import es_mia

ACA = ("localhost", "127.0.0.1")
VECES = 3               # PCs que se prueban con un pedido: si las voltea a todas, el problema es el pedido
JUNTOS = 200            # pedidos a la vez en cada PC, los demás esperan acá: con 1000, sshd se queda sin archivos
LARGO = 100 << 20       # bytes de un pedido: lo más que acepta llama-server
CHARLAS = 2000          # conversaciones de las que se recuerda la PC
MIRAR = 3               # s entre una mirada y otra a cada PC
VIEJA = 60              # s que vale la velocidad de una PC sin pedidos, mientras las otras tienen
# Con x-conversation-id, llama-server sigue generando aunque el que preguntó se vaya, y el Stop del chat puede ir a otra PC.
NO_PASAN = {"connection", "keep-alive", "transfer-encoding", "content-length", "server", "date", "host", "expect", "origin",
            "x-conversation-id"}
CORTES = (OSError, http.client.HTTPException)


class SeFue(Exception):
    """El que preguntó cerró la conexión: no hay para quién seguir."""


class Conexion(http.client.HTTPConnection):
    def __init__(self, ruta, espera=None):
        super().__init__("localhost", timeout=espera)
        self.ruta = ruta

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.ruta)


class Replica:
    """El llama-server de una PC, visto desde acá: `ruta` es el socket, o la punta de su túnel."""

    def __init__(self, nombre, ruta):
        self.nombre, self.ruta = nombre, str(ruta)
        self.lista, self.velocidad, self.lugares, self.en_curso = False, 0.0, 1, 0
        self.presentada, self.fin = False, threading.Event()
        self.llego = False              # si contestó algo alguna vez: el túnel anda
        self.antes, self.vence = None, 0.0

    def pedir(self, metodo, camino, dato=None, espera=5):
        c = Conexion(self.ruta, espera)
        try:
            c.request(metodo, camino, None if dato is None else json.dumps(dato), {"Content-Type": "application/json"})
            r = c.getresponse()
            self.llego = True
            texto = r.read()
            if r.status != 200:
                raise ValueError("contestó %d" % r.status)
            return json.loads(texto)
        finally:
            c.close()

    def medir(self, espera=60):
        """Tokens por segundo: la mejor de tres, porque con la PC ocupada una sola engaña. Si se corta, hay que repetirla."""
        inicio, mejor = time.monotonic(), 0.0
        try:
            self.lugares = max(1, int(self.pedir("GET", "/props", espera=espera)["total_slots"]))
            for _ in range(3):
                if time.monotonic() - inicio < espera / 4:
                    r = self.pedir("POST", "/completion", {"prompt": "Uno, dos, tres,", "n_predict": 16, "cache_prompt": False}, espera)
                    mejor = max(mejor, float(r["timings"]["predicted_per_second"]))
        except socket.timeout:
            mejor = mejor or 16 / espera
        except (ValueError, KeyError, TypeError):
            pass                    # con --embeddings, por ejemplo, no genera texto
        self.velocidad = mejor or 1.0
        ahora = time.monotonic()
        self.vence = ahora + max(VIEJA, 20 * (ahora - inicio))      # a una muy ocupada, medirla también le cuesta

    def mirar(self):
        """La velocidad de ahora, por lo que avanzó lo que está contestando: puede haberse cargado después de medirla."""
        try:
            van = {s["id_task"]: s["next_token"][0]["n_decoded"] for s in self.pedir("GET", "/slots") if s["is_processing"]}
        except (*CORTES, ValueError, KeyError, TypeError, IndexError):      # con --no-slots, por ejemplo
            self.antes = None
            return
        ahora, antes = time.monotonic(), self.antes
        self.antes = ahora, van
        # Con 0 todavía está leyendo la pregunta. Los que recién empiezan cuentan como los que ya venían.
        avance = [van[x] - antes[1][x] for x in van if antes[1].get(x)] if antes else []
        if avance:
            medida = sum(avance) / len(avance) * len(van) / (ahora - antes[0])
            self.velocidad = max(.05, (self.velocidad + 2 * medida) / 3)     # un tropiezo solo no la hunde
            self.vence = ahora + VIEJA

    def vigilar(self, al_estar, hay_pedidos):
        while not self.fin.wait(MIRAR if self.lista else 1):
            try:
                self.pedir("GET", "/health")
                if not self.presentada:
                    self.medir()            # antes de darle pedidos, que la harían parecer lenta
                    self.presentada = self.lista = True
                    al_estar(self)
                self.lista = True
                if self.en_curso:
                    self.mirar()
                else:
                    self.antes = None
                    if time.monotonic() > self.vence and hay_pedidos():
                        self.medir(20)
            except (*CORTES, ValueError):
                self.lista, self.antes = False, None        # si se prende de nuevo, cuenta desde cero


def elegir(replicas, antes=None):
    """La que terminaría primero, según lo que ya tiene y lo rápida que es. Una conversación vuelve a la de
    `antes`, que ya leyó lo anterior, si no está llena ni quedó mucho más lenta que otra."""
    def tarda(r):
        return (r.en_curso + 1) / (r.velocidad or 1)
    mejor = min(replicas, key=tarda, default=None)
    if antes in replicas and antes.en_curso < antes.lugares and tarda(antes) <= 4 * tarda(mejor):
        return antes
    return mejor


def charla(cuerpo):
    """Con qué se reconoce una conversación: el principio, que vuelve entero en cada pedido."""
    try:
        d = json.loads(cuerpo)
        mensajes = d.get("messages")
        if mensajes:
            primero = next((i for i, m in enumerate(mensajes) if m.get("role") == "user"), 0)
            return hash(json.dumps(mensajes[:primero + 1]))
        return hash(json.dumps(d["prompt"])[:1000]) if d.get("prompt") else None
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return None


class Repartidor(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 4096

    def __init__(self, puerto, espera, al_estar):
        self.replicas, self.charlas, self.candado = [], {}, threading.Lock()
        self.espera, self.al_estar, self.ultimo = espera, al_estar, 0.0
        super().__init__(("127.0.0.1", puerto), Pedido)

    def sumar(self, replica):
        self.replicas.append(replica)
        threading.Thread(target=replica.vigilar, args=(self.al_estar, self.hay_pedidos), daemon=True).start()

    def hay_pedidos(self):
        """¿Importa cuál es más rápida? Con una sola PC, o si nadie pregunta, no hay que darle trabajo para medirla."""
        return len(self.replicas) > 1 and self.ultimo and time.monotonic() - self.ultimo < VIEJA

    def sacar(self, replica):
        replica.lista = False
        replica.fin.set()
        with self.candado:
            self.replicas.remove(replica)

    def tomar(self, clave, menos):
        self.ultimo = time.monotonic()
        with self.candado:
            r = elegir([x for x in self.replicas if x.lista and x.en_curso < JUNTOS and x not in menos],
                       self.charlas.get(clave))
            if r:
                r.en_curso += 1
                if clave is not None:
                    self.charlas.pop(clave, None)       # al final de la fila: se olvidan las más viejas
                    self.charlas[clave] = r
                    if len(self.charlas) > CHARLAS:
                        del self.charlas[next(iter(self.charlas))]
            return r

    def soltar(self, r):
        with self.candado:
            r.en_curso -= 1

    def handle_error(self, *_):
        if not isinstance(sys.exc_info()[1], OSError):      # que el cliente se vaya no es una falla
            super().handle_error(*_)


class Pedido(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60
    disable_nagle_algorithm = True

    def atender(self):
        origen = self.headers.get("Origin")
        if not es_mia(self.client_address[1]):
            return self.negar(403, "Este modelo es de otro usuario")
        if self.headers.get("Host", "").rsplit(":", 1)[0] not in ACA or origen and not re.fullmatch(
                r"[a-z][a-z0-9+.-]*://(localhost|127\.0\.0\.1)(:\d+)?", origen):
            return self.negar(403, "Solo desde esta PC, por http://localhost")
        if not re.fullmatch("[!-~]+", self.path):
            return self.negar(400, "La dirección tiene letras que van codificadas con %")
        largo = self.headers.get("Content-Length", "0")
        if self.headers.get("Transfer-Encoding") or not re.fullmatch("[0-9]{1,20}", largo):
            return self.negar(411, "Falta Content-Length, o no es un número")
        if int(largo) > LARGO:
            return self.negar(413, "El pedido es demasiado grande: hasta %d MB" % (LARGO >> 20))
        cuerpo = self.rfile.read(int(largo))
        if len(cuerpo) < int(largo):
            self.close_connection = True
            return
        try:
            self.repartir(cuerpo)
        except SeFue:
            self.close_connection = True

    do_GET = do_POST = do_DELETE = do_OPTIONS = atender

    def repartir(self, cuerpo):
        clave, sin_nadie, fallaron, error = charla(cuerpo), None, [], ""
        while len(fallaron) < VECES:
            r = self.server.tomar(clave, fallaron) or self.server.tomar(clave, ())
            if not r:                       # con todas llenas espera su turno; sin ninguna, hasta la tolerancia
                sin_nadie = None if any(x.lista for x in self.server.replicas) else sin_nadie or time.monotonic()
                if sin_nadie and time.monotonic() - sin_nadie > self.server.espera:
                    return self.negar(503, "Ninguna PC tiene el modelo listo" + (" (%s)" % error if error else ""))
                self.sigue(.3)
                continue
            c, sin_nadie = Conexion(r.ruta), None
            try:
                try:
                    respuesta, datos = self.preguntar(c, cuerpo)
                except CORTES as e:         # al cliente todavía no le llegó nada: va a otra
                    r.lista, error = False, "%s: %s" % (r.nombre, e or type(e).__name__)
                    fallaron.append(r)
                    continue
                return self.pasar(r, respuesta, datos)
            finally:
                c.close()
                self.server.soltar(r)
        self.negar(502, "Se cayeron %d veces con este pedido. La última, %s" % (VECES, error))

    def sigue(self, espera=None, sock=None):
        """Espera a que `sock` tenga algo, atento a que el cliente no se haya ido."""
        while True:
            p = select.poll()
            for s in [self.connection] + ([sock] if sock else []):
                p.register(s, select.POLLIN)
            listos = [fd for fd, _ in p.poll(espera and espera * 1000)]
            if self.connection.fileno() not in listos:
                return
            if not self.connection.recv(1, socket.MSG_PEEK):
                raise SeFue
            if sock and sock.fileno() in listos:
                return
            time.sleep(.3)              # ya mandó el pedido siguiente
            if espera:
                return

    def preguntar(self, c, cuerpo):
        c.request(self.command, self.path, cuerpo, {k: v for k, v in self.headers.items() if k.lower() not in NO_PASAN})
        self.sigue(sock=c.sock)
        r = c.getresponse()
        if r.status == 503:
            raise OSError("todavía no está listo")
        if self.request_version == "HTTP/1.0":      # sin tramos no podría saber si le llegó entera
            datos, r.chunked = r.read(), False
            return r, datos
        return r, r.read1(65536) if r.chunked else r.read()

    def pasar(self, replica, r, datos):
        self.send_response(r.status)
        for k, v in r.getheaders():
            if k.lower() not in NO_PASAN and not k.lower().startswith("access-control-"):
                self.send_header(k, v)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Enjambre-PC", replica.nombre)
        self.send_header(*("Transfer-Encoding", "chunked") if r.chunked else ("Content-Length", str(len(datos))))
        self.end_headers()
        if not r.chunked:
            self.wfile.write(datos)
            return
        while datos:
            self.tramo(datos)
            try:
                datos = r.read1(65536)
            except CORTES:
                # Sin el tramo final, el cliente ve que quedó incompleta. A los de streaming además se les dice.
                self.close_connection, replica.lista = True, False
                if "event-stream" in r.getheader("Content-Type", ""):
                    self.tramo(b"\n\ndata: %s\n\n" % self.error(
                        502, "Se perdió %s a mitad de la respuesta: hay que preguntar de nuevo" % replica.nombre))
                return
        self.tramo(b"")

    def tramo(self, datos):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(datos), datos))

    def error(self, codigo, texto):
        return json.dumps({"error": {"message": "enjambre: " + texto, "type": "enjambre", "code": codigo}}).encode()

    def negar(self, codigo, texto):
        datos = self.error(codigo, texto)
        self.close_connection = True
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(datos)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(datos)

    def log_message(self, *_):
        pass
