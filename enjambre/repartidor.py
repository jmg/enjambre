"""Una sola dirección para varios llama-server: elige a cuál va cada pedido y pasa lo que contesta tal cual llega."""
import http.client
import json
import select
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .panel import es_mia

ACA = ("localhost", "127.0.0.1")
VECES = 3               # PCs que se prueban con un pedido: si las voltea a todas, el problema es el pedido
CHARLAS = 2000          # conversaciones de las que se recuerda la PC
NO_PASAN = {"connection", "keep-alive", "transfer-encoding", "content-length", "server", "date", "host", "expect", "origin"}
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

    def pedir(self, metodo, camino, dato=None, espera=5):
        c = Conexion(self.ruta, espera)
        try:
            c.request(metodo, camino, None if dato is None else json.dumps(dato), {"Content-Type": "application/json"})
            r = c.getresponse()
            texto = r.read()
            if r.status != 200:
                raise OSError("contestó %d" % r.status)
            return json.loads(texto)
        finally:
            c.close()

    def medir(self):
        """Tokens por segundo: la mejor de tres, porque con la PC ocupada una sola engaña."""
        hasta = time.monotonic() + 15
        try:
            self.lugares = max(1, int(self.pedir("GET", "/props")["total_slots"]))
            for _ in range(3):
                if time.monotonic() < hasta:
                    r = self.pedir("POST", "/completion", {"prompt": "Uno, dos, tres,", "n_predict": 16, "cache_prompt": False}, 60)
                    self.velocidad = max(self.velocidad, float(r["timings"]["predicted_per_second"]))
        except (*CORTES, ValueError, KeyError, TypeError):
            pass                    # con --embeddings, por ejemplo, no genera texto
        self.velocidad = self.velocidad or 1.0

    def vigilar(self, al_estar):
        while not self.fin.wait(3 if self.lista else 1):
            try:
                self.pedir("GET", "/health")
                self.lista = True
                if not self.presentada:
                    self.medir()
                    self.presentada = True
                    al_estar(self)
            except (*CORTES, ValueError):
                self.lista = False


def elegir(replicas, antes=None):
    """La que terminaría primero, según lo que ya tiene y lo rápida que es. Una conversación vuelve a la de
    `antes` si no está llena: esa ya leyó lo anterior."""
    if antes in replicas and antes.en_curso < antes.lugares:
        return antes
    return min(replicas, key=lambda r: (r.en_curso + 1) / (r.velocidad or 1), default=None)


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
    request_queue_size = 128

    def __init__(self, puerto, espera, al_estar):
        self.replicas, self.charlas, self.candado = [], {}, threading.Lock()
        self.espera, self.al_estar = espera, al_estar
        super().__init__(("127.0.0.1", puerto), Pedido)

    def sumar(self, replica):
        self.replicas.append(replica)
        threading.Thread(target=replica.vigilar, args=(self.al_estar,), daemon=True).start()

    def sacar(self, replica):
        replica.lista = False
        replica.fin.set()
        with self.candado:
            self.replicas.remove(replica)

    def tomar(self, clave, menos):
        with self.candado:
            r = elegir([x for x in self.replicas if x.lista and x not in menos], self.charlas.get(clave))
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
        if self.headers.get("Host", "").rsplit(":", 1)[0] not in ACA or origen and urlsplit(origen).hostname not in ACA:
            return self.negar(403, "Solo desde esta PC, por http://localhost")
        if not self.path.isascii():
            return self.negar(400, "La dirección tiene letras que van codificadas con %")
        largo = self.headers.get("Content-Length", "0")
        if self.headers.get("Transfer-Encoding") or not largo.isdigit():
            return self.negar(411, "Falta Content-Length")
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
        clave, hasta, fallaron, error = charla(cuerpo), time.monotonic() + self.server.espera, [], ""
        while len(fallaron) < VECES:
            r = self.server.tomar(clave, fallaron) or self.server.tomar(clave, ())
            if not r:
                if time.monotonic() > hasta:
                    return self.negar(503, "Ninguna PC tiene el modelo listo" + (" (%s)" % error if error else ""))
                self.sigue(.3)
                continue
            c = Conexion(r.ruta)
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
            listos = select.select([self.connection] + ([sock] if sock else []), [], [], espera)[0]
            if self.connection not in listos:
                return
            if not self.connection.recv(1, socket.MSG_PEEK):
                raise SeFue
            if sock in listos:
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
