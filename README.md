# enjambre

Reparte tests, compilaciones, renders y otras tareas pesadas entre varias PCs con Ubuntu, por SSH.
No junta las PCs en una sola: cada tarea corre entera en una PC, la que esté más libre.

## Instalar

En la PC desde la que se trabaja (en las otras no se instala nada):

    ./instalar.sh
    enjambre pc agregar ryzen-2

`pc agregar` prueba la conexión, los programas y la velocidad de la red. Las otras PCs necesitan
entrada por SSH sin contraseña, Python 3.8 o más nuevo y `rsync`, además de lo que use cada proyecto
(Node, Docker, Blender). Si el destino SSH no es igual al nombre: `--ssh jm@192.168.0.20`.

## Usar

Desde la carpeta del proyecto:

| Comando | Qué hace |
|---|---|
| `enjambre tests` | Parte los tests y los reparte: Vitest, Jest, Playwright, `node --test`, pytest y Go. Otros corren enteros |
| `enjambre correr "npm run build" --traer dist` | Corre en la PC más libre y trae `dist` |
| `enjambre correr --vivo --puerto 3000 "npm run dev"` | Servidor en otra PC, visible en `localhost:3000`, que recibe los cambios al guardar |
| `enjambre partir "NODE_ENV={} npm test" --valores test,ci` | Una parte por valor. También `--archivos '*.mp4'`, `--lista`, `--rango 1-100 --bloque 10`, `--partes 4` |
| `enjambre blender escena.blend --cuadros 1-250 --gpu` | Reparte los cuadros y los trae a `render/` |
| `enjambre encolar "…"` | Lo deja en la cola y vuelve |
| `enjambre cola`, `ver N -f`, `cancelar N` | La cola |
| `enjambre estado`, `enjambre panel` | Cómo está cada PC. El panel es de solo lectura y se abre solo desde esta PC |
| `enjambre pc pausar ryzen-2` | Deja de mandarle tareas nuevas |

Opciones de las tareas: `--en PC`, `--cpus 4`, `--memoria 4G`, `--gpu [4G]`, `--limite 10m`, `--prioridad 5`,
`--una-vez`. El comando termina con el mismo código que terminó allá.

## Cómo se comporta

- **El proyecto se copia a `~/.enjambre/proyectos/` de la otra PC.** Nunca escribe en los proyectos que ya tenga.
  En la PC propia corre en la carpeta de siempre.
- **No se copian** `node_modules`, los venv, `.git` ni los `.env` (sí `.env.example` y `.env.test`).
- **Las dependencias se instalan solas** la primera vez y cuando cambia el lock o el `requirements.txt`.
- **Funciona por Wi-Fi.** La tarea no depende de la conexión: si la señal se corta, sigue corriendo allá, y al volver
  la salida continúa donde iba. Las copias también siguen desde donde quedaron, y después de la primera viajan solo
  los cambios. Las dependencias las baja cada PC de internet, no pasan por la red de casa.
- **Si una PC no vuelve en 90 s, la tarea empieza de nuevo en otra** (hasta 2 veces). Antes de eso, la que quedó sin
  conexión corta lo suyo, así no corre en las dos. Lo que no se puede repetir va con `--una-vez`.
- **`--cpus` y `--memoria` son lo que se reserva** para no saturar la PC, no un tope que se imponga.
- **`tests` corre una parte por PC a la vez**, porque los tests suelen usar puertos y bases fijas.
- **No usarlo para deploys** ni para nada que toque producción: una tarea puede repetirse.

## Ajustar

Por proyecto, `.enjambre.ini`:

    [proyecto]
    preparar = npm ci && npm run db:test
    incluir = .env
    excluir = videos, /tmp
    cpus = 6
    memoria = 4G
    traer = coverage
    limite = 20m

`preparar = no` no instala nada. `incluir` copia lo que se saltea. Los comentarios van en su propia línea, con `#`.

Por PC, `~/.config/enjambre/config.ini`: `dejar_cpus`, `dejar_memoria` (lo que queda libre para quien la usa),
`max_cpus`, `preferencia` (más alto, más tareas), `tolerancia` (segundos que se espera a que vuelva la conexión, 90)
y `antes` (algo que correr antes, como cargar nvm).

La cola y los registros están en `~/.local/share/enjambre`. `enjambre limpiar --dias 30` borra lo viejo, y con
`--copias` también la copia de este proyecto en las otras PCs.

## Probar

    python3 -m unittest tests/test_reparto.py    # rápidas
    python3 tests/simular.py                     # 4 PCs y un Wi-Fi con cortes, simulados con Docker: 1 minuto
