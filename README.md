# enjambre

Reparte tests, compilaciones, renders y otras tareas pesadas entre varias PCs con Ubuntu. Usa SSH y anda por Wi-Fi.

*Run your tests, builds and renders across several Linux PCs over plain SSH. No daemon, nothing to install on the
other machines. The commands and docs are in Spanish.*

![enjambre tests reparte seis partes entre tres PCs](docs/tests.png)

- **De enjambre no se instala nada en las otras PCs.** Alcanza con SSH, Python 3.8 o más nuevo y `rsync`.
- **Elige sola la PC más libre**, por CPU, memoria y GPU.
- **Aguanta cortes de Wi-Fi.** La tarea sigue corriendo y la salida continúa donde iba.
- **Comparte una carpeta y modelos de IA** entre las PCs: [`enjambre datos`](#una-carpeta-compartida) y
  [`enjambre ia`](#un-modelo-de-ia-en-tus-pcs).
- **Sin dependencias ni servicios de fondo.** Es Python con su biblioteca estándar.

No junta las PCs en una sola: cada tarea corre entera en una PC. Lo que acelera es el trabajo que se puede partir
(tests, cuadros de un render, archivos) o que conviene sacar de la PC que estás usando.

## Instalar

En la PC desde la que trabajás:

```bash
git clone https://github.com/jmg/enjambre.git
cd enjambre
./instalar.sh
```

Deja el comando en `~/.local/bin`, sin `sudo`. Es un enlace a esta carpeta, así que no la borres. Para actualizar,
`git pull` acá.

En cada una de las otras PCs hace falta `sudo apt install openssh-server rsync`. Si nunca usaste claves de SSH, creá la
tuya con `ssh-keygen`. Después sumá cada PC:

```bash
ssh-copy-id ana@192.168.0.20
enjambre pc agregar notebook --ssh ana@192.168.0.20
```

`pc agregar` prueba la conexión, los programas que hay y la velocidad de la red. Si el nombre ya está en tu
`~/.ssh/config`, alcanza con `enjambre pc agregar notebook`. Para otro puerto SSH: `--opciones-ssh='-p 2222'`.

## Ejemplos

Todo se corre desde la carpeta del proyecto. La primera vez copia el proyecto e instala sus dependencias en las otras
PCs; después viajan solo los cambios.

Los programas que usa cada tarea (Node, Blender, ffmpeg) tienen que estar en todas las PCs, también en la tuya. Para
Python, además, `python3-venv`. `enjambre pc probar PC` muestra varios. Si a una le falta algo: `enjambre pc pausar PC`.

**Repartir los tests.** Reconoce Vitest, Jest 28 o más nuevo, Playwright, `node --test`, pytest y Go. Los demás corren
enteros en la PC más libre.

```bash
enjambre tests
enjambre tests --traer coverage         # lo de cada parte queda en enjambre-resultados/
enjambre tests -- --reporter=dot        # después de -- van opciones para los tests
```

**Compilar en otra PC y traer el resultado.**

```bash
enjambre correr "npm run build" --traer dist
```

**Tener el servidor de desarrollo en otra PC.** Lo ves en tu `localhost:3000` y recibe los cambios al guardar.

```bash
enjambre correr "npm run dev" --vivo --puerto 3000
```

**Convertir muchos archivos**, uno por tarea:

```bash
enjambre partir "ffmpeg -i {} {}.webm" --archivos 'videos/*.mp4' --traer videos
```

`{}` va sin comillas: enjambre se las pone, así que los nombres con espacios andan.

**Probar con varios valores o por tramos:**

```bash
enjambre partir "NODE_ENV={} npm test" --valores test,ci
enjambre partir "python3 procesar.py {desde} {hasta}" --rango 1-1000 --bloque 100
```

**Repartir un render de Blender.** Los cuadros quedan en `render/`, y avisa si falta alguno.

```bash
enjambre blender escena.blend --cuadros 1-250 --gpu
```

**Dejar algo en la cola y seguir con otra cosa:**

```bash
enjambre encolar "npm run test:largo"
enjambre cola
enjambre ver 12 -f
```

## Una carpeta compartida

Para usar desde esta PC un disco grande que está en otra:

```bash
sudo apt install sshfs                  # solo en esta PC, una vez
enjambre datos notebook:/datos          # la primera vez; con --solo-leer no se puede modificar desde acá
```

Queda en `~/datos`. Después alcanza con `enjambre datos`: la monta si hace falta y dice cuánto lugar queda.
`enjambre datos soltar` la desmonta.

**Tareas que la usan.** Van a la PC que tiene el disco. Si está ocupada, corren en la tuya por la red. El comando
recibe la ruta de cada PC en `$DATOS`. Va con comillas simples, para que no lo reemplace tu terminal.

```bash
enjambre correr 'python3 entrenar.py $DATOS/fotos' --datos --traer modelo    # la lee
enjambre correr './ordenar.sh $DATOS' --datos-escribir    # la modifica: solo en la PC del disco, y nunca se repite
```

**Si se corta la conexión** hasta 90 segundos, los programas esperan y siguen, sin perder nada. Pueden tardar en seguir
tanto como duró el corte. Si no vuelve, a los 3 minutos reciben un error y lo que no llegó a guardarse se pierde. Si la
otra PC se apaga o se reinicia, pasa lo mismo con los archivos que estaban abiertos. Sin la otra PC, `~/datos` no deja
escribir, para que nada quede en tu disco por error. Una tarea a la que se le cortó la carpeta se repite, aunque haya
terminado bien.

**Si el disco no está montado en la otra PC,** enjambre no la usa. Reconoce la carpeta por una marca que le deja,
`.enjambre-datos`, y la mira antes de cada tarea. Si el disco se suelta después de montarla acá, tus programas no se
enteran: `enjambre datos` lo avisa y la desmonta.

Para que se monte sola al iniciar sesión, sumá esto a las aplicaciones de inicio:
`sh -c 'until ~/.local/bin/enjambre datos; do sleep 10; done'`

No sirve para bases de datos, para un repositorio git que usan las dos PCs ni para carpetas de Docker. Con miles de
archivos chicos es lenta: ahí conviene `--en` con la PC del disco. Compartirla no es tener una copia de respaldo.

- **Enlaces simbólicos:** los sigue la PC que los abre. Si uno apunta a `/tmp/x`, desde acá lee y escribe el `/tmp/x` de
  tu disco. Las versiones nuevas de sshfs no siguen esos ni los que tienen `..`. Si tus datos los usan, corré todo con
  `--en` y la PC del disco.
- **Disco lleno:** `cp` da error, pero un `echo algo > archivo` puede terminar bien y dejarlo vacío.
- **Escribir de a pedacitos** muchos MB a veces se frena. Es más rápido escribir en tu disco y después copiar con `cp`.

## Un modelo de IA en tus PCs

```bash
enjambre ia                                # qué modelos hay y en qué PC está cada uno
enjambre ia qwen2.5-coder                  # uno que ya bajaste con Ollama
enjambre ia ~/modelos/modelo.gguf          # uno de esta PC: lo copia una sola vez a cada una
enjambre ia notebook:/datos/modelo.gguf    # uno que está en otra: corre solo ahí
```

Abre un chat en `http://localhost:8378` y una API como la de OpenAI en `http://localhost:8378/v1`, sin clave. Ctrl-C lo
apaga en todas.

Cada PC corre el modelo entero, y cada pedido va a la que lo terminaría antes. La velocidad de cada una se mira mientras
contesta: si se carga con otra cosa, le tocan menos pedidos. **No acelera una sola conversación:** sirve
para tener varias a la vez, procesar muchos textos o sacar la IA de la PC que estás usando.

- **El programa es [llama.cpp](https://github.com/ggml-org/llama.cpp).** Se baja una vez (29 MB, siempre la misma versión, y se
  comprueba que no haya cambiado) y se copia a `~/.enjambre/ia`. Usa la placa si hay, y si no, el procesador. Pide Ubuntu
  22.04 o más nuevo.
- **De Ollama solo lee los archivos.** No usa su servicio ni escribe en sus carpetas. Corre en las PCs que ya tienen el
  modelo; para copiarlo a otra, nombralas a todas: `--en notebook,torre`.
- **Si se corta una PC**, lo que no empezó a contestar va a otra. Si iba por la mitad, el programa que preguntó recibe un
  error y hay que preguntar de nuevo.
- **No abre puertos en las otras PCs**, y en esta solo entra tu usuario.
- `--cpus`, `--memoria` y `--puerto` cambian lo que usa. Lo que va después de `--` es para llama-server: `-- -c 32768`.
- `enjambre limpiar --ia` borra de las otras PCs el programa y los modelos que copió. De esta solo dice cuánto ocupan y en
  qué carpeta.

Usá modelos de origen conocido: un `.gguf` preparado con malicia puede aprovechar una falla del programa que lo abre.

## Si se corta el Wi-Fi

![La conexión se corta en medio de una tarea y la salida sigue sin perder nada](docs/wifi.png)

La tarea no depende de la conexión. Si la señal vuelve antes de 75 segundos, sigue todo donde estaba, también las
copias a medio hacer y los puertos abiertos. Si no vuelve, la tarea empieza de nuevo en otra PC. Antes de eso, la que
quedó sola corta lo suyo, así no corre en las dos a la vez. La excepción: si la que se suspende es la PC donde corría,
al despertar puede seguir menos de medio segundo antes de cortarse.

Si suspendés la PC desde la que mandás, al despertar sigue lo que corría en ella. Lo que corría en otras empieza de
nuevo si durmió más de 75 segundos.

## Panel

`enjambre panel` lo abre en `http://localhost:8377`. Es de solo lectura y solo se entra desde la misma PC.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/panel-oscuro.png">
  <img alt="Panel con tres PCs, las tareas que corren y las últimas" src="docs/panel.png">
</picture>

## Comandos

| Comando | Qué hace |
|---|---|
| `enjambre correr "…"` | Corre en la PC más libre y termina con el mismo código que terminó allá |
| `enjambre tests` | Parte los tests y los reparte |
| `enjambre partir "… {}"` | Una parte por valor: `--valores`, `--archivos`, `--lista`, `--rango` o `--partes` |
| `enjambre blender x.blend --cuadros 1-250` | Reparte un render |
| `enjambre ia MODELO` | Prende un modelo de IA en las PCs, con chat y API |
| `enjambre encolar "…"` | Lo deja en la cola y vuelve |
| `enjambre cola`, `ver N`, `cancelar N` | La cola |
| `enjambre estado`, `enjambre panel` | Cómo está cada PC |
| `enjambre datos PC:/ruta`, `datos`, `datos soltar` | Una carpeta de otra PC, en `~/datos` |
| `enjambre pc lista`, `agregar`, `probar`, `pausar`, `activar`, `quitar` | Las PCs |
| `enjambre limpiar` | Borra las tareas viejas. Con `--copias`, también la copia de este proyecto en las otras PCs. Con `--ia`, lo que copió `enjambre ia` |

Opciones de las tareas:

| Opción | Qué hace |
|---|---|
| `--en PC` | Solo en esa PC |
| `--cpus 4`, `--memoria 4G`, `--gpu` | Lo que reserva. Sirve para no saturar la PC; no es un tope. La GPU, solo NVIDIA |
| `--traer RUTA` | Trae ese archivo o carpeta al terminar; acepta comodines. Nunca pisa lo que acá es más nuevo ni toca `.git` o algo fuera del proyecto. Con `.` o una carpeta no vienen `.env`, `node_modules`, `.venv`, `.next` y similares: para traer uno, nombralo. De una carpeta que git ignora, como `dist`, viene también su `node_modules` |
| `--limite 10m` | La corta si se pasa |
| `--prioridad 5` | Más alto, antes |
| `--una-vez` | No repetirla si se pierde la PC |
| `--datos`, `--datos-escribir` | Usa la carpeta compartida: la lee o la modifica |

Con el comando entre comillas, las opciones van antes o después. Sin comillas, o si es una sola palabra, van antes,
porque lo que sigue es parte del comando: `enjambre correr --en notebook make test`.

## Qué se copia

El proyecto va a `~/enjambre-copias/` de la otra PC, en una carpeta que solo lee ese usuario. Nunca escribe en los
proyectos que esa PC ya tenga. En la PC propia, corre en la carpeta de siempre.

**Las dependencias se instalan una vez en cada una de las otras PCs**, y de nuevo si cambian o si cambia la versión de
Python o de Node. Reconoce npm, yarn, pnpm, Composer, `requirements.txt` (también `-dev` y `-test`) y `pyproject.toml`.
Con uv, Poetry u otra cosa, usá `preparar`. Si en una PC no se pueden instalar, la tarea va a otra. En la tuya no instala
nada: el proyecto ya tiene que andar ahí.

Si al instalar se genera algo a partir de tu código, como un `dist`, se instala de nuevo cada vez que cambia el
proyecto, para no probar con lo viejo. Si eso tarda, dejá en `preparar` solo las dependencias y poné la compilación en
el comando: `"npm run build && npm test"`. Hacé lo mismo si ese `dist` ya está en tu PC, porque se copia y vale el tuyo, o
si está en `excluir`, porque ahí no se mira.

**No se copian** `node_modules`, los entornos virtuales de Python, `.git` ni los `.env` (sí `.env.example` y
`.env.test`). Tampoco las cachés ni lo que se vuelve a compilar, como `.next`, `.nuxt` o el `target` de Rust. Otros archivos
con claves, como un `.pem`, sí se copian si están en el proyecto: sumalos a `excluir`.

## Ajustar

Por proyecto, en `.enjambre.ini`:

```ini
[proyecto]
preparar = npm ci && npm run db:test
incluir = .env
excluir = videos, *.pem
cpus = 6
memoria = 4G
traer = coverage
limite = 20m
datos = leer
```

`preparar` reemplaza a la instalación automática (`preparar = no` no instala nada). `incluir` copia lo que se saltea.
Los comentarios van en su propia línea, con `#`.

Por PC, en `~/.config/enjambre/config.ini`:

| Opción | Qué hace |
|---|---|
| `dejar_cpus`, `dejar_memoria` | Lo que queda libre para quien usa esa PC |
| `max_cpus` | Lo más que reserva entre todas las tareas. Para que además no puedan pasarse: `antes = taskset -acp 0,1 $$ >/dev/null` |
| `preferencia` | Más alto, más tareas |
| `tolerancia` | Segundos que espera a que vuelva la conexión (90). La tarea se corta 15 antes; con menos de 40, a la mitad |
| `tope_mbps` | Lo más rápido que va cada copia, de ida y de vuelta, en megabits por segundo. Sin esto no hay tope. No vale para la carpeta compartida |
| `antes` | Algo que correr antes de cada tarea, como cargar un entorno |

## Límites

- **No lo uses para deploys** ni para nada que no se pueda repetir: si se pierde una PC, la tarea empieza de nuevo.
- Los tests de un proyecto corren de a una parte por PC, porque suelen usar puertos y bases fijas.
- Las tareas no reciben teclado ni, en otra PC, las variables de tu terminal: ponelas en el comando, `"FOO=1 npm test"`.
- Al terminar, una tarea apaga todo lo que dejó corriendo, también un demonio compartido como el de Gradle. Los
  contenedores de Docker no: esos no se apagan solos. Con Compose, cada copia usa su propio nombre de proyecto.
- Si dos PCs le mandan trabajo a una tercera en el mismo momento, pueden pasarse de sus hilos o su memoria.
- `--traer` compara fechas: los relojes tienen que estar en hora. Avisa si difieren más de 5 segundos.
- `correr`, `tests` y `partir` ejecutan código del proyecto: no los uses en un repo en el que no confíes.
- Para algo de pocos segundos, copiar puede tardar más que correrlo.
- `enjambre ia`: el modelo tiene que entrar entero en una PC, y va uno por placa: el segundo espera. Una PC que estaba
  apagada al empezar no se suma después, y los modelos que vienen en varios archivos no se copian. Si recargás el chat a
  mitad de una respuesta, se corta.

## Problemas comunes

| Qué pasa | Qué hacer |
|---|---|
| `Permission denied` o `Host key verification failed` | Tiene que entrar sin preguntar nada: `ssh-copy-id PC` y `ssh PC true`. Si tu clave tiene contraseña: `ssh-add` |
| Una PC prendida figura «no contesta» | `enjambre pc probar PC` dice por qué, y si contesta la vuelve a sumar |
| `command not found` en algunas partes | A esa PC le falta el programa. Instalalo, o `enjambre pc pausar PC` |
| No encuentra un programa que en esa PC está | Lo carga tu `.bashrc`, que por SSH no se lee entero. Cargalo con `antes`. Con nvm no hace falta |
| Algo falla allá y acá no | Suele ser que no se copian `.env` ni `.git`. `incluir = .env, .git` |
| Actualizaste enjambre desde la 0.3 | Las copias viejas quedaron en `~/.enjambre/proyectos` de cada PC. Podés borrarlas |
| «Imprime algo al entrar por SSH» | Sacá el `echo` del `~/.bashrc` de esa PC |
| `enjambre ia` va lento en una PC con placa | A esa PC le falta Vulkan: `sudo apt install libvulkan1`, y el driver de la placa |
| Quedaron archivos de root en la copia | Los dejó un contenedor. El mensaje dice qué borrar |

## Probar

```bash
python3 -m unittest tests/test_reparto.py    # rápidas
python3 tests/simular.py                     # 8 PCs y un Wi-Fi con cortes, simulados con Docker: unos minutos
python3 tests/caos.py 200                    # 200 segundos de cortes y PCs congeladas al azar
```

La simulación usa SSH de verdad y prueba cortes de señal, PCs que se apagan, discos llenos y cancelaciones. Las
capturas de esta página son de esas PCs simuladas.

## Licencia

[MIT](LICENSE)
