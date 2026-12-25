# enjambre

Reparte tests, compilaciones, renders y otras tareas pesadas entre varias PCs con Ubuntu. Usa SSH y anda por Wi-Fi.

*Run your tests, builds and renders across several Linux PCs over plain SSH. No daemon, nothing to install on the
other machines. The commands and docs are in Spanish.*

![enjambre tests reparte seis partes entre tres PCs](docs/tests.png)

- **En las otras PCs no se instala nada.** Alcanza con SSH, Python 3.8 o más nuevo y `rsync`.
- **Elige sola la PC más libre**, por CPU, memoria y GPU.
- **Aguanta cortes de Wi-Fi.** La tarea sigue corriendo y la salida continúa donde iba.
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

Deja el comando en `~/.local/bin`, sin `sudo`. Después sumá cada PC:

```bash
ssh-copy-id ana@192.168.0.20
enjambre pc agregar notebook --ssh ana@192.168.0.20
```

`pc agregar` prueba la conexión, los programas que hay y la velocidad de la red. Si el nombre ya está en tu
`~/.ssh/config`, alcanza con `enjambre pc agregar notebook`. Para otro puerto SSH: `--opciones-ssh='-p 2222'`.

## Ejemplos

Todo se corre desde la carpeta del proyecto. La primera vez copia el proyecto e instala sus dependencias; después
viajan solo los cambios.

**Repartir los tests.** Reconoce Vitest, Jest, Playwright, `node --test`, pytest y Go. Los demás corren enteros en la
PC más libre.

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

## Un modelo de IA en tus PCs

```bash
enjambre ia                                # qué modelos hay y en qué PC está cada uno
enjambre ia qwen2.5-coder                  # uno que ya bajaste con Ollama
enjambre ia ~/modelos/modelo.gguf          # uno de esta PC: lo copia una sola vez a cada una
enjambre ia notebook:/datos/modelo.gguf    # uno que está en otra: corre solo ahí
```

Abre un chat en `http://localhost:8378` y una API como la de OpenAI en `http://localhost:8378/v1`, sin clave. Ctrl-C lo
apaga en todas.

Cada PC corre el modelo entero, y cada pedido va a la que lo terminaría antes. **No acelera una sola conversación:** sirve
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

La tarea no depende de la conexión. Si la señal vuelve antes de 90 segundos, sigue todo donde estaba, también las
copias a medio hacer y los puertos abiertos. Si no vuelve, la tarea empieza de nuevo en otra PC. Antes de eso, la que
quedó sola corta lo suyo, así nunca corre en las dos a la vez.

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
| `enjambre pc lista`, `agregar`, `probar`, `pausar`, `activar`, `quitar` | Las PCs |
| `enjambre limpiar` | Borra las tareas viejas. Con `--copias`, también la copia de este proyecto en las otras PCs. Con `--ia`, lo que copió `enjambre ia` |

Opciones de las tareas:

| Opción | Qué hace |
|---|---|
| `--en PC` | Solo en esa PC |
| `--cpus 4`, `--memoria 4G`, `--gpu` | Lo que reserva. Sirve para no saturar la PC; no es un tope. La GPU, solo NVIDIA |
| `--traer RUTA` | Trae ese archivo o carpeta al terminar. Nunca `.git` ni nada que caiga fuera del proyecto |
| `--limite 10m` | La corta si se pasa |
| `--prioridad 5` | Más alto, antes |
| `--una-vez` | No repetirla si se pierde la PC |

Con el comando entre comillas, las opciones van antes o después. Sin comillas van antes, porque lo que sigue es parte
del comando: `enjambre correr --en notebook make test`.

## Qué se copia

El proyecto va a `~/.enjambre/proyectos/` de la otra PC, en una carpeta que solo lee ese usuario. Nunca escribe en los
proyectos que esa PC ya tenga. En la PC propia, corre en la carpeta de siempre.

**No se copian** `node_modules`, los entornos virtuales de Python, `.git` ni los `.env` (sí `.env.example` y
`.env.test`). Otros archivos con claves, como un `.pem`, sí se copian si están en el proyecto: sumalos a `excluir`.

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
```

`preparar` reemplaza a la instalación automática (`preparar = no` no instala nada). `incluir` copia lo que se saltea.
Los comentarios van en su propia línea, con `#`.

Por PC, en `~/.config/enjambre/config.ini`:

| Opción | Qué hace |
|---|---|
| `dejar_cpus`, `dejar_memoria` | Lo que queda libre para quien usa esa PC |
| `max_cpus` | Lo más que puede usar |
| `preferencia` | Más alto, más tareas |
| `tolerancia` | Segundos que espera a que vuelva la conexión (90) |
| `antes` | Algo que correr antes de cada tarea, como cargar un entorno |

## Límites

- **No lo uses para deploys** ni para nada que no se pueda repetir: si se pierde una PC, la tarea empieza de nuevo.
- Los tests corren una parte por PC a la vez, porque suelen usar puertos y bases fijas.
- Las tareas no reciben teclado ni las variables de tu terminal: ponelas en el comando, `"FOO=1 npm test"`.
- Los contenedores de Docker que deje prendidos una tarea no se apagan solos.
- `correr`, `tests` y `partir` ejecutan código del proyecto: no los uses en un repo en el que no confíes.
- Para algo de pocos segundos, copiar puede tardar más que correrlo.
- `enjambre ia`: el modelo tiene que entrar entero en una PC, y va uno por placa: el segundo espera. Una PC que estaba
  apagada al empezar no se suma después, y los modelos que vienen en varios archivos no se copian. Si recargás el chat a
  mitad de una respuesta, se corta.

## Problemas comunes

| Qué pasa | Qué hacer |
|---|---|
| `Permission denied` o `Host key verification failed` | Tiene que entrar sin preguntar nada: `ssh-copy-id PC` y `ssh PC true` |
| No encuentra un programa que en esa PC está | Lo carga tu `.bashrc`, que por SSH no se lee entero. Cargalo con `antes`. Con nvm no hace falta |
| Algo falla allá y acá no | Suele ser un `.env` que no se copió. `incluir = .env` |
| «Imprime algo al entrar por SSH» | Sacá el `echo` del `~/.bashrc` de esa PC |
| `enjambre ia` va lento en una PC con placa | A esa PC le falta Vulkan: `sudo apt install libvulkan1`, y el driver de la placa |
| Quedaron archivos de root en la copia | Los dejó un contenedor. El mensaje dice qué borrar |

## Probar

```bash
python3 -m unittest tests/test_reparto.py    # rápidas
python3 tests/simular.py                     # 7 PCs y un Wi-Fi con cortes, simulados con Docker: 3 minutos
python3 tests/caos.py 200                    # 200 segundos de cortes y PCs congeladas al azar
```

La simulación usa SSH de verdad y prueba cortes de señal, PCs que se apagan, discos llenos y cancelaciones. Las
capturas de esta página son de esas PCs simuladas.

## Licencia

[MIT](LICENSE)
