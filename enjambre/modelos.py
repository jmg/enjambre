"""Qué modelos de IA hay en una PC. Viaja por SSH como agente.py, y como él anda con Python 3.8 solo.

  modelos  lee de stdin una ruta en JSON (o null) y contesta qué modelos hay, y cómo es esa PC.
  borrar   saca lo que copió «enjambre ia». De Ollama solo se leen archivos: ni se le habla ni se le escribe.
"""
import ctypes
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import sys
import time

CARPETA = os.path.expanduser("~/.enjambre/ia")
PUNTA = 1 << 20


def ficha(ruta, nombre=None):
    """Con el largo y las dos puntas alcanza para saber si dos archivos son el mismo modelo."""
    ruta = os.path.realpath(os.path.expanduser(ruta))
    with open(ruta, "rb") as f:
        largo = os.fstat(f.fileno()).st_size
        inicio = f.read(PUNTA)
        if inicio[:4] != b"GGUF":
            raise ValueError("no es un modelo .gguf")
        f.seek(max(0, largo - PUNTA))
        huella = hashlib.sha256(b"%d " % largo + inicio + f.read(PUNTA)).hexdigest()[:12]
    return {"nombre": nombre or os.path.basename(ruta), "ruta": ruta, "bytes": largo, "huella": huella}


def carpetas_de_ollama():
    lugares = [os.environ.get("OLLAMA_MODELS") or "", "~/.ollama/models", "/usr/share/ollama/.ollama/models"]
    for servicio in glob.glob("/etc/systemd/system/ollama.service") + glob.glob("/etc/systemd/system/ollama.service.d/*"):
        try:
            with open(servicio) as f:
                lugares += re.findall(r"""^\s*Environment=.*OLLAMA_MODELS=([^"'\s]+)""", f.read(), re.M)
        except (OSError, ValueError):
            pass
    return list(dict.fromkeys(os.path.realpath(os.path.expanduser(x)) for x in lugares if x))


def de_ollama(carpeta):
    """(nombre, archivo) de cada modelo, según sus manifiestos."""
    base = os.path.join(carpeta, "manifests")
    for donde, _, etiquetas in os.walk(base):
        for etiqueta in etiquetas:
            partes = os.path.relpath(donde, base).split(os.sep)
            if partes[0] == "registry.ollama.ai":
                partes = partes[2 if partes[1:2] == ["library"] else 1:]
            try:
                with open(os.path.join(donde, etiqueta)) as f:
                    capas = json.load(f)["layers"]
                capa = next(c["digest"] for c in capas if c["mediaType"] == "application/vnd.ollama.image.model")
            except (OSError, ValueError, KeyError, TypeError, StopIteration):
                continue
            yield "%s:%s" % ("/".join(partes), etiqueta), os.path.join(carpeta, "blobs", capa.replace(":", "-"))


def hay_vulkan():
    try:
        return bool(ctypes.CDLL("libvulkan.so.1"))
    except OSError:
        return False


def buscar(ruta):
    halladas, sin_permiso = [], set()
    for carpeta in carpetas_de_ollama():
        try:
            os.listdir(os.path.join(carpeta, "manifests"))
        except PermissionError:
            sin_permiso.add(carpeta)
        except OSError:
            continue
        halladas += de_ollama(carpeta)
    halladas += [(None, x) for x in glob.glob(os.path.join(CARPETA, "modelos", "*", "*.gguf"))]
    modelos = []
    for nombre, archivo in halladas:
        try:
            modelos.append(ficha(archivo, nombre))
        except PermissionError:
            sin_permiso.add(os.path.dirname(archivo))
        except (OSError, ValueError):
            pass
    pedido = None
    if ruta:
        try:
            pedido = ficha(ruta)
        except FileNotFoundError:
            pedido = {"error": "no existe"}
        except OSError as e:
            pedido = {"error": "no lo puedo leer (%s)" % e.strerror}
        except ValueError as e:
            pedido = {"error": str(e)}
    return {"casa": os.path.expanduser("~"), "arquitectura": os.uname().machine, "libc": os.confstr("CS_GNU_LIBC_VERSION"),
            "vulkan": hay_vulkan(), "modelos": modelos, "sin_permiso": sorted(sin_permiso), "pedido": pedido}


def prendidos():
    """Los llama-server que contestan. De paso saca los sockets que dejaron los que ya no están."""
    vivos = 0
    for ruta in glob.glob(os.path.join(CARPETA, "*.sock")):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(2)
        try:
            s.connect(ruta)
            vivos += 1
        except ConnectionRefusedError:
            if time.time() - os.lstat(ruta).st_mtime > 60:
                os.unlink(ruta)
        except OSError:
            pass
        finally:
            s.close()
    return vivos


def ocupa():
    return sum(os.lstat(os.path.join(d, a)).st_size for d, _, archivos in os.walk(CARPETA) for a in archivos)


def borrar():
    if prendidos():
        return {"prendidos": True}
    bytes_ = ocupa()
    shutil.rmtree(CARPETA, ignore_errors=True)
    return {"prendidos": False, "bytes": bytes_}


if __name__ == "agente":
    dato = json.loads(sys.stdin.buffer.readline())
    if sys.argv[-1] == "borrar":
        print(json.dumps(borrar()))
    else:
        prendidos()
        print(json.dumps(buscar(dato)))
