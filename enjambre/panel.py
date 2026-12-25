"""Panel web, solo lectura y solo desde esta PC."""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import base, config, red, reparto
from .agente import leer

VISTAS, CANDADO = [0, set()], threading.Lock()       # cuándo se miró, y las conexiones que eran de este usuario
PAGINA = r"""<!doctype html><html lang="es"><meta charset="utf-8"><title>enjambre</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--f:#f6f7f5;--c:#fff;--t:#1d2320;--s:#66706b;--b:#dde2de;--v:#1f7a55;--a:#b06a00;--r:#b3362b;--u:#2f6f9f}
@media(prefers-color-scheme:dark){:root{--f:#141816;--c:#1c211f;--t:#e6ebe8;--s:#94a09a;--b:#2e3632;--v:#58c394;--a:#e0a040;--r:#ef7b6f;--u:#6fb1e0}}
*{box-sizing:border-box}body{margin:0;background:var(--f);color:var(--t);font:15px/1.45 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px}h1{font-size:20px;margin:0}h2{font-size:15px;margin:28px 0 10px}
header{display:flex;justify-content:space-between;align-items:baseline;gap:12px}#hora,.s{color:var(--s);font-size:13px}
#pcs{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px;margin-top:16px}
.pc{background:var(--c);border:1px solid var(--b);border-radius:8px;padding:14px}.pc b{font-size:16px}
.f{display:flex;justify-content:space-between;font-size:13px;margin-top:10px}.barra{height:6px;border-radius:3px;background:var(--b);overflow:hidden;margin-top:4px}
.barra i{display:block;height:100%;background:var(--u)}.barra i.alto{background:var(--a)}
.caja{overflow-x:auto;background:var(--c);border:1px solid var(--b);border-radius:8px}table{border-collapse:collapse;width:100%;font-size:14px}
td,th{text-align:left;padding:8px 12px;border-top:1px solid var(--b);white-space:nowrap}th{border:0;color:var(--s);font-weight:500;font-size:13px}
td.c{font-family:ui-monospace,monospace;font-size:13px;max-width:420px;overflow:hidden;text-overflow:ellipsis}td.n{font-variant-numeric:tabular-nums}
.lista{color:var(--v)}.fallo,.error,.mal{color:var(--r)}.espera,.cancelada{color:var(--s)}.corriendo,.copiando,.preparando,.trayendo{color:var(--u)}
</style><main><header><h1>enjambre</h1><span id="hora"></span></header><div id="pcs"></div>
<h2>Ahora</h2><div class="caja"><table id="ahora"></table></div><h2>Últimas</h2><div class="caja"><table id="antes"></table></div></main>
<script>
const $=i=>document.getElementById(i),el=(t,x,c)=>{const e=document.createElement(t);if(x!=null)e.textContent=x;if(c)e.className=c;return e}
const gb=m=>(m/1024).toFixed(1).replace('.',',')+' GB',dur=s=>s==null?'':s<60?s.toFixed(1).replace('.',',')+' s':Math.floor(s/60)+' min '+Math.round(s%60)+' s'
function barra(n,v,p){const d=el('div'),f=el('div',null,'f');f.append(el('span',n),el('span',v,'s'));const b=el('div',null,'barra'),i=el('i',null,p>.85?'alto':'');i.style.width=Math.min(100,p*100)+'%';b.append(i);d.append(f,b);return d}
function tabla(t,filas,vacio){t.replaceChildren();if(!filas.length){const r=el('tr'),d=el('td',vacio,'s');d.style.border=0;r.append(d);t.append(r);return}
const h=el('tr');['N.º','Estado','PC','Proyecto','Comando','Duración','Memoria máx.'].forEach(x=>h.append(el('th',x)));t.append(h)
for(const f of filas){const r=el('tr');const c=el('td',(f.etiqueta?f.etiqueta+' · ':'')+f.comando,'c');c.title=f.comando;const e=el('td',f.estado+(f.estado=='fallo'?' ('+f.codigo+')':''),f.estado);e.title=f.nota;
r.append(el('td',f.id,'n'),e,el('td',f.pc||'–'),el('td',f.proyecto),c,el('td',dur(f.segundos),'n'),el('td',f.pico?gb(f.pico):'','n'));t.append(r)}}
async function ver(){try{const d=await(await fetch('/api/estado')).json();$('pcs').replaceChildren(...d.pcs.map(p=>{const c=el('div',null,'pc');c.append(el('b',p.nombre));
if(p.error){c.append(el('div',p.activa?'No contesta: '+p.error:'En pausa',p.activa?'mal':'s'));return c}
c.append(el('div',p.tareas+(p.tareas==1?' tarea':' tareas')+' · '+p.reservadas+' de '+p.dar+' hilos reservados','s'),barra('CPU',Math.round(p.uso*100)+'% de '+p.cpus+' hilos',p.uso),barra('Memoria',gb(p.memoria-p.disponible)+' de '+gb(p.memoria),1-p.disponible/p.memoria));
p.gpus.forEach(g=>c.append(barra(g.nombre.replace('NVIDIA GeForce ',''),g.uso+'% · '+gb(g.memoria-g.libre)+' de '+gb(g.memoria),g.uso/100)));return c}));
tabla($('ahora'),d.ahora,'No hay nada corriendo ni esperando.');tabla($('antes'),d.antes,'Todavía no corrió nada.');$('hora').textContent='Al día: '+new Date().toLocaleTimeString('es-AR',{hour12:false})}
catch(e){$('hora').textContent='El panel dejó de contestar'}setTimeout(ver,3000)}ver()
</script></html>"""


def estado():
    todas = config.pcs(todas=True)
    buenas, errores = red.medidas([p for p in todas if p.activa])
    with base.abrir() as con:
        reservas = base.reservas(con, buenas)
    lista = []
    for p in todas:
        m = buenas.get(p.nombre)
        if not m:
            lista.append({"nombre": p.nombre, "activa": p.activa, "error": errores.get(p.nombre, "en pausa")})
            continue
        cap = reparto.capacidad(p, m, reservas.get(p.nombre, []))
        lista.append({"nombre": p.nombre, "activa": True, "error": None, "tareas": len(reservas.get(p.nombre, [])),
                      "dar": cap["cpus"], "reservadas": cap["reservadas"],
                      **{k: m[k] for k in ("cpus", "uso", "memoria", "disponible", "gpus")}})
    ahora = time.time()

    def fila(f):
        return {**{k: f[k] for k in ("id", "estado", "pc", "comando", "etiqueta", "codigo", "nota", "pico")},
                "proyecto": config.Path(f["raiz"]).name,
                "segundos": (f["termino"] or ahora) - f["empezo"] if f["empezo"] else None}
    return {"pcs": lista, "ahora": [fila(f) for f in base.lista(vivas=True)],
            "antes": [fila(f) for f in reversed(base.lista(40)) if f["estado"] not in base.VIVAS]}


def _mias():
    """Los puertos de 127.0.0.1 desde los que está conectado este usuario."""
    puertos = set()
    for linea in (leer("/proc/net/tcp") + leer("/proc/net/tcp6")).splitlines():
        c = linea.split()
        # Una que su dueño ya cerró figura como de root, sea de quien sea: de root, solo las abiertas (01).
        if c[1][-13:-5] == "0100007F" and (c[7] == str(os.getuid()) or c[7] == "0" and c[3] == "01"):
            puertos.add(int(c[1][-4:], 16))
    return puertos


def es_mia(puerto):
    """¿La conexión es de este usuario? Los comandos no los tiene que ver otro de la misma PC."""
    pregunta = time.monotonic()
    with CANDADO:
        if VISTAS[0] <= pregunta:       # con cientos a la vez, una lectura les sirve a todas las que esperaban
            VISTAS[:] = time.monotonic(), _mias()
        return puerto in VISTAS[1]


class Pedido(BaseHTTPRequestHandler):
    timeout = 10        # las conexiones a medio hacer no se acumulan

    def do_GET(self):
        if not es_mia(self.client_address[1]):
            return self._dar(403, "text/plain", "Este panel es de otro usuario".encode())
        # Solo si se entró como localhost: así otra página no puede leer el panel.
        if self.headers.get("Host", "").rsplit(":", 1)[0] not in ("localhost", "127.0.0.1"):
            return self._dar(403, "text/plain", b"Entra por http://localhost")
        if self.path == "/":
            return self._dar(200, "text/html; charset=utf-8", PAGINA.encode())
        if self.path == "/api/estado":
            return self._dar(200, "application/json", json.dumps(estado()).encode())
        self._dar(404, "text/plain", b"No existe")

    def _dar(self, codigo, tipo, cuerpo):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(cuerpo)

    def log_message(self, *_):
        pass


def servir(puerto):
    ThreadingHTTPServer.daemon_threads = True
    s = ThreadingHTTPServer(("127.0.0.1", puerto), Pedido)
    print("Panel en http://localhost:%d (Ctrl-C para cerrarlo)" % s.server_port, flush=True)
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        pass
