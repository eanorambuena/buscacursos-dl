# buscacursos-dl como servidor MCP

Análisis de cómo simplificar el uso de la herramienta y del diseño elegido: un servidor MCP que expone el scraper a Claude con cambios mínimos y sin duplicar lógica.

## 1. Punto de partida

Hasta ahora, para obtener datos había que:

1. Clonar el repo e instalar `requests` a mano (no había `pyproject.toml` ni `requirements.txt`).
2. Copiar cookies del navegador a un archivo `.cred`. `main.py` además las imprime en el log.
3. Correr `python3 main.py 2026-1 > stdout.txt 2> stderr.txt` y esperar horas.
4. Limpiar `stdout.txt`, que mezcla líneas `course[...]`/`section[...]` con el JSON final. Por eso existen `get-json.py`, `merge.py` y `make-universal.py`.
5. Buscar en un JSON de cientos de MB lo que de verdad se quería saber (un ramo, un horario, un requisito).

Problemas encontrados al probar en vivo (diciembre 2026):

| Problema | Efecto | Estado |
|---|---|---|
| El endpoint de vacantes (`informacionVacReserva.ajax.php`) responde con una página "Verificación de Seguridad" | Antes: 10 reintentos inútiles y la página guardada en `.requestcache` como si fueran datos | Se detecta en `get_text_raw`: nunca se cachea y se ignora si ya estaba en una caché antigua. El servidor MCP (`raise-on-challenge`) responde con `BotChallengeError` al primer intento y la herramienta le dice a Claude qué página abrir en el navegador del usuario (Claude in Chrome o el navegador integrado), que sí pasa la verificación, y qué leer ahí; si Claude no tiene navegador, le da el enlace al usuario; la CLI recibe la página como antes y sus parsers la leen como "sin datos" (p. ej. `quota: {}`), así que su salida no cambia en ningún modo |
| `requests` sin `timeout` | Un socket colgado bloqueaba el scraper para siempre | `timeout=30` (configurable con `cfg["timeout"]`) |
| Errores 5xx y respuestas cortas ("too many requests") quedaban en la caché | El reintento de 5 s leía la misma respuesta mala desde la caché | Los 5xx se reintentan sin cachearse; los 4xx se entregan como antes pero no se cachean; el reintento por respuesta corta ignora la caché (`refresh`) |
| `log.log("retrying...")` sin nivel | `TypeError` dentro del manejador de errores | `log.info` |
| Periodos antiguos (p. ej. `2024-1`) devuelven 0 resultados sin error | Parece que el ramo no existe | `bc_periods()` lee los periodos vigentes del selector de Buscacursos y el MCP los informa |
| Sigla inexistente en Catálogo devuelve "No tiene" ×4 | Parece un ramo sin requisitos | El MCP confirma contra el catálogo antes de responder |
| Construcción de curso/sección escrita inline en `CollectCourses` | Una segunda interfaz tendría que copiarla | `build_course` / `build_section` compartidos |
| El texto de los programas trae la `ñ` como `?` y las vocales casi siempre sin tilde (a veces con `?`) | Viene así desde catalogo.uc.cl (el HTML ya trae el `?`) | Sin arreglo posible desde aquí; para buscar, `_` en vez de cada `ñ` o vocal con tilde (`LIKE '%dise_o%'`, `'%an_lisis%'`) |

## 2. Alternativas evaluadas

| Opción | Esfuerzo | A quién sirve | Contras |
|---|---|---|---|
| **A. Pulir la CLI** (argparse, `--out`, cookies por env, `pip install`) | Bajo | Quien ya programa | Sigue siendo un scrape masivo de horas para responder preguntas puntuales |
| **B. Servidor MCP local (stdio)** | Bajo: un archivo adaptador + `pyproject.toml` | Usuarios de Claude Code y Claude Desktop | Necesita uv o Python en la máquina |
| **C. Paquete MCPB** (`.mcpb`, instalación con doble clic en Claude Desktop) | Medio | Usuarios sin terminal | Con `server.type: "uv"` (manifest 0.4) no se empaqueta Python: Desktop instala las dependencias. Requiere una versión de Desktop que soporte manifest 0.4. El directorio de Anthropic ya no acepta envíos MCPB, así que se reparte en la página de la rama `gh-pages` |
| **D. Conector remoto** (Streamable HTTP público) | Medio/alto: hosting, HTTPS, límites | claude.ai web y móvil, sin instalar nada | Hay que operar un servicio; la IP del servidor puede caer en la verificación anti-bots; límites de ~150 mil caracteres y 240 s por llamada |

**Recomendación: B y C ahora (B como plugin de Claude Code/Cowork, C para el chat de Claude Desktop, sobre todo en Windows); D cuando haya hosting.** B entrega casi todo el valor (preguntas en lenguaje natural, datos en vivo) con un archivo nuevo. El mismo código ya soporta D (`--http`), así que llegar ahí es un tema de despliegue y no de código.

## 3. Arquitectura

```
          adaptadores (entrada)                     núcleo
 ┌──────────────────────────────┐   ┌──────────────────────────────────┐
 │ main.py          (CLI, JSON) │──▶│ bc_scraper/actions               │
 │ bc_scraper/mcp_server.py     │──▶│   build_course / build_section   │
 │   (MCP: stdio o HTTP)        │   │   process_schedule, Collect*     │
 │ bc_scraper/launcher.py       │   │   refresh_catalogo (SWR)         │
 │   (elige la copia del código)│   ├──────────────────────────────────┤
 └──────────────────────────────┘   │ catalog_cache (SQLite en memoria)│
                                    │ recetas + sandbox (PEP 578)      │
                                    │ updater (solo bc_scraper/)       │
                                    ├──────────────────────────────────┤
                                    │ bc_scraper/scraper (infra)       │
                                    │   bc_search, bc_periods,         │
                                    │   catalogo_search, requirements, │
                                    │   programs, banner_quota         │
                                    │   request: caché, reintentos,    │
                                    │   timeout, BotChallengeError     │
                                    └──────────────────────────────────┘
```

- **Regla de dependencia:** el servidor MCP depende del núcleo y el núcleo no sabe que existe MCP. `main.py` no cambió.
- **Un solo esquema:** `build_course`/`build_section` producen el mismo formato que documenta el README. El MCP solo quita campos pesados (`req`, `program`, …) que se piden aparte.
- **El servidor no hace scraping:** cada herramienta son unas 5–15 líneas que validan la entrada, llaman al scraper vía `_scrape()` y traducen las fallas a `ToolError` con un mensaje accionable.
- **Caché del catálogo (*stale-while-revalidate*):** el paquete trae `bc_scraper/data/catalogo.jsonl.gz` (todos los ramos de Catálogo UC, vigentes o no, con lo que Catálogo UC dice de cada uno: nombre, nombre en inglés, descripción, créditos, escuela, nivel, vigencia, requisitos, relación, restricciones y equivalencias, y la fecha en que se leyeron los requisitos) y `bc_scraper/data/programas.jsonl.gz` (el programa de cada ramo que tiene uno, vigente o no, con su fecha). Se arma descargando el catálogo completo con `scripts/descargar_catalogo.py` (un par de horas, reanudable) y los programas con `scripts/descargar_programas.py` (algo más de 1 hora con 12 hilos, reanudable), y juntándolos con `scripts/build_catalog_seed.py`; conviene rehacerla en cada versión, para que la foto de base esté al día y la revalidación solo cubra lo que cambie después. Al iniciar se carga en un SQLite en memoria (1 a 2 s; SQLite ocupa unos 105 MB, casi todo programas, y el servidor MCP entero unos 225 MB, con un pico de unos 300 MB al cargar) junto con lo que el usuario ya refrescó (`catalogo.jsonl` y `programas.jsonl` en su carpeta de caché, `BC_CACHE_DIR`); cada línea lleva la fecha en que se leyó (`visto` en los ramos, `actualizado` en los programas) y solo se aplica si no es más vieja que la foto, así que una versión con una foto más nueva no queda tapada por datos viejos del usuario. `obtener_requisitos` y `obtener_programa` revalidan el ramo en la misma llamada (`obtener_requisitos` con un intento de ~10 s, o dos si la página llega cortada; `obtener_programa` también, si ya hay una copia guardada, y si no, con reintentos) y `buscar_en_catalogo` consulta en vivo; los tres guardan lo que leen y, si la UC no responde o manda una página cortada o de error, devuelven lo guardado con su fecha. `consultar_catalogo` responde preguntas sobre muchos ramos (inversas, conteos, filtros) con SQL de solo lectura sobre el caché (hasta 200 filas y 60 mil caracteres de JSON por respuesta, leídas de a una, así que lo que pasa del tope no se calcula; desde Python 3.11, SQLite no arma valores de más de 10 MB (en bytes: una letra con tilde ocupa 2) ni registros intermedios de más de 10 MB, los que arma según el plan de la consulta (p. ej. al ordenar o quitar duplicados; una fila devuelta tal cual no pasa por ese control): la consulta se detiene con un aviso, o la función devuelve NULL, como `printf`. Desde Python 3.11, una fila tiene a lo más 64 columnas. SQLite no escribe archivos temporales (`temp_store = MEMORY`), y en el servidor MCP no usa más de 256 MB en todo el proceso (el catálogo cargado ocupa unos 105 MB) (`PRAGMA hard_heap_limit`, desde SQLite 3.31, que una consulta no puede subir; rige donde SQLite lleva la cuenta de memoria, que es lo normal): un ORDER BY o GROUP BY que necesita más se detiene con un aviso en vez de llenar la memoria o el disco. El plazo de 5 s lo vigila otro hilo, que interrumpe la consulta (`Connection.interrupt`; SQLite lo revisa entre instrucciones sin pedir el GIL, así que se cumple con muchas filas caras y no corta una consulta corta de pocas filas porque otro hilo de Python esté ocupado; leer cada fila y las funciones en Python, como `sin_tildes`, sí piden el GIL, y el hilo del plazo también lo necesita para interrumpir, así que con el proceso muy ocupado una consulta que devuelve muchas filas (en una receta) o que llama a esas funciones puede cortarse, o el corte atrasarse), pero una sola llamada a una función muy cara (p. ej. `instr` sobre textos de millones de caracteres) no se interrumpe hasta que termina, y mientras tanto las demás herramientas del caché esperan. Las recetas usan los mismos límites salvo el de caracteres y el de memoria (que pone solo el servidor, porque vale para todo el proceso), y reciben todas las filas que pidan), sin tocar la red, e informa la fecha de los datos; `actualizar_catalogo` estima cuánto tardaría refrescar y lo hace si el usuario lo pide. Las secciones, vacantes y periodos que ofrece Buscacursos siempre se consultan frescos. No se escribe `.requestcache` desde el MCP.
- **Periodos antiguos:** Buscacursos solo ofrece los últimos, así que el paquete trae fotos de las secciones desde 2020-1 (no hay datos de 2020-3, 2023-3, 2024-2 ni 2024-3). De 2020-1 a 2024-1, `buscar_secciones` y `obtener_vacantes` responden solo desde la foto; de 2025-1 a 2027-1 consultan en vivo y usan la foto si la UC no responde o ya no ofrece el periodo. La respuesta lo dice en `aviso`. Las fuentes, licencias y limitaciones de cada foto están en [bc_scraper/data/README.md](../bc_scraper/data/README.md). La foto de 2021 a 2024 se carga entera y ocupa unos 130 MB; de las demás quedan en memoria a lo más tres. El desglose de vacantes solo existe para parte de las secciones. Para no perder los periodos vigentes, `buscacursos-respaldar` los guarda en el mismo formato.
- **Recetas:** para preguntas que ninguna herramienta cubre, Claude puede escribir un script que use `bc_scraper`, correrlo (`ejecutar_receta`) y guardarlo (`guardar_receta`). Corre en otro proceso (`python -I`) con audit hooks ([PEP 578](https://peps.python.org/pep-0578/)) que solo permiten conectarse a `*.uc.cl`, impiden lanzar procesos, cargar módulos nativos fuera de una lista blanca (`_NATIVE_ALLOWED`: casi toda la biblioteca estándar y las dependencias de buscacursos-dl; quedan fuera `ctypes`, `cffi`, `tkinter`, `readline`, `curses`, `mmap`, `dbm` nativo, `_testinternalcapi` y similares, también por `_imp.create_builtin` o con un `.so`/`.pyd` escrito por la receta), abrir subintérpretes (no tienen el hook), usar `sys.remote_exec` (3.14) o `fcntl.ioctl`, cambiar de carpeta (`os.chdir`), leer `/proc` de otros procesos en Linux, inspeccionar el propio hook (`gc`, frames, trazas; el gc queda apagado durante toda la receta y el hook nunca suelta la última referencia a un objeto de la receta, para que un `__del__` no corra dentro del hook; los ciclos se liberan al terminar, y `signal.signal` solo acepta `SIG_DFL`, `SIG_IGN` y `default_int_handler`) y escribir fuera de `<caché>/recetas/salidas` (su carpeta actual), la temporal y los archivos del caché, de ramos y de programas (no pueden cambiar las recetas guardadas ni el Python que las corre, aunque esté bajo la temporal), y lo cortan por tiempo. Un import bloqueado da `ModuleNotFoundError`, como un módulo que no está. Nada que contenga código que corre fuera del sandbox (el paquete y `<caché>/codigo/`) se puede mover, borrar ni cambiar de permisos, ni siquiera la carpeta del caché, que solo se puede crear. Tampoco se pueden crear enlaces, FIFOs ni nodos, usar `dir_fd` (`os.open` sin `dir_fd` vuelve absoluta la ruta relativa), cambiar archivos por su descriptor ni usar `ATTACH` o `VACUUM INTO` de SQLite; `shutil.rmtree` y `TemporaryDirectory` sí funcionan (se usan con rutas), `os.fwalk` no. En Windows, la copia de `shutil.copy2`, `move` y `copytree` (`_winapi.CopyFile2`) se revisa como lectura y escritura, y `_winapi.CreateFile` y las junctions están bloqueados. El hook no depende de nada que la receta pueda reemplazar (usa sus propias copias de `builtins` y `os`, y resuelve DNS con la función en C), las conexiones locales solo van a sockets TCP que la misma receta dejó escuchando (`socketpair` y asyncio en Windows, donde asyncio usa el loop con selectores porque el de proactor se conecta por `_overlapped` sin eventos de auditoría), en las peticiones de `http.client` (y `requests`) el encabezado `Host` también tiene que ser de la UC, y la receta recibe solo las variables de entorno que necesita (sistema, idioma, proxy, certificados y `BC_COOKIES`), no los tokens del servidor. Es una barrera contra errores y descuidos del modelo dentro de Python, no un sandbox del sistema operativo: lo que no tiene evento de auditoría no se ve (p. ej., con un proxy del sistema, un socket escrito a mano puede pedirle otro host al proxy; uno que se conecta a una IP de la UC compartida con otros sitios (p. ej. un CDN) puede pedir otro sitio con su propio TLS (SNI) o su propio `Host`; y una conexión SQLite creada sin `sqlite3.connect` (p. ej. con `sqlite3.Connection(...)`) o a la que se le quita el autorizador puede volver a usar `ATTACH` y crear archivos SQLite donde el usuario pueda escribir), así que no contiene código hecho a propósito para escapar: cada ronda de revisión de seguridad encontró caminos nuevos, y bytecode armado a mano puede saltarse lo que el intérprete no audita. Aislar de verdad pediría un sandbox del sistema operativo (AppContainer en Windows, seccomp/namespaces en Linux, `sandbox-exec` en macOS), distinto en cada plataforma; por ahora la protección real es la confirmación: `ejecutar_receta` y `guardar_receta` se anuncian como destructivas y el cliente pide confirmación antes de correr o guardar el script.
- **Autoactualización:** `launcher.py` es el punto de entrada. Usa la copia más nueva de `bc_scraper` descargada en `<caché>/codigo/<versión>/` que no esté marcada como fallida, y si no importa la marca y prueba la siguiente (al final, la del paquete instalado). Una vez al día, en un hilo aparte, `updater.py` lee `__version__` de `main` en raw.githubusercontent.com; si es mayor, baja el zip de codeload.github.com, extrae solo `bc_scraper/` (sin rutas que salgan de la carpeta, tampoco con `\\` o `C:` de Windows), verifica que importe en otro proceso y queda para el siguiente inicio. Lo que se baja es `main` en el momento de la descarga, no el commit que subió la versión: `__version__` se sube cuando `main` está listo. La revisión se anota aunque la versión nueva no arranque, así que no se reintenta en cada inicio, y una copia que el lanzador marcó como fallida no se vuelve a bajar sola; la limpieza de copias viejas respeta la que está corriendo, la anterior (otro servidor que comparte el caché puede estar usándola) y las descargas en curso de otros procesos. `actualizar_extension` (y el comando `/actualizar-buscacursos` del plugin) fuerzan esa revisión; con `BC_AUTOUPDATE=0` solo informan que está desactivada. Las dependencias no se actualizan así: una versión que necesite otras se publica como extensión nueva. `BC_AUTOUPDATE=0` lo desactiva, y en modo HTTP no se usa. Para comprobar a simple vista qué código corre, pide la sigla BOND007 (en `obtener_requisitos`, `obtener_programa`, `buscar_en_catalogo` o `buscar_secciones`): responde "I'm Bond, James Bond" con la versión y si ese código llegó con la actualización automática o es el que vino instalado, sin consultar a la UC. Las versiones anteriores a la 0.3.2 tratan BOND007 como cualquier sigla: `obtener_requisitos` dice que no existe, `obtener_programa` que no tiene programa, `buscar_en_catalogo` no encuentra ramos y `buscar_secciones` consulta Buscacursos. Para la prueba conviene pedir los requisitos de BOND007.
- **stdout limpio:** en stdio, stdout es el canal del protocolo; todo el logging va a stderr.

## 4. Diseño de las herramientas

Basado en [Writing effective tools for agents](https://www.anthropic.com/engineering/writing-tools-for-agents) y en la [especificación MCP de tools](https://modelcontextprotocol.io/specification/2025-06-18/server/tools):

| Principio | Cómo se aplica |
|---|---|
| Pocas herramientas, alineadas con tareas reales | 12 herramientas: 6 que responden preguntas de estudiantes (en vez de exponer los 5 endpoints crudos), 2 sobre el caché, 3 de recetas y 1 de actualización |
| Nombres sin ambigüedad, en el idioma del dominio | `buscar_secciones`, `obtener_requisitos`; parámetros `sigla`, `nrc`, `periodo` |
| Valores por defecto sensatos | `periodo` omitido = periodo actual (leído de Buscacursos, no hardcodeado) |
| Entradas validadas | Siglas, NRC y periodos se validan con expresiones regulares antes de armar URLs; vacío o con caracteres raros → error que muestra un ejemplo |
| Respuestas acotadas | `limite` en `buscar_secciones` (30 por defecto) y `buscar_en_catalogo` (50), máx. 200, con `truncado: true`; requisitos y programa van por separado para no inflar cada búsqueda (Claude Code avisa sobre 10 mil tokens) |
| Errores accionables | "Buscacursos ya no ofrece el periodo 2019-1. Periodos disponibles: 2026-3, 2026-2, 2026-1. Además hay secciones guardadas de 2020-1, …"; "La sigla ZZZ9999 no existe en Catálogo UC; búscala con `buscar_en_catalogo`." |
| Contexto del dominio una sola vez | Las `instructions` del servidor explican siglas, periodos (3 = TAV) y el formato de horario `l3` |
| Anotaciones | Las de consulta llevan `readOnlyHint: true` (que guarden lo leído en el caché es un detalle interno); `actualizar_catalogo`, `guardar_receta`, `ejecutar_receta` y `actualizar_extension` no, para que el cliente pueda pedir confirmación |
| Salida estructurada | Los tipos de retorno generan `outputSchema`; el cliente recibe JSON validado además del texto |
| Latencia | Las herramientas usan 2 intentos con timeout de 15 s (la CLI sigue con 10 intentos y 30 s). Lo normal es responder en pocos segundos. Si la UC no responde, una herramienta puede tardar minutos: `buscar_secciones` encadena hasta 4 requests más una pausa de 5 s, y el timeout de `requests` limita cada conexión y cada lectura, no la respuesta completa. Algunos clientes cortan antes (el SDK de TypeScript usa 60 s por defecto); en ese caso el error es del cliente y basta reintentar |
| Privacidad | `BC_COOKIES` solo se envía a Buscacursos (no a Catálogo UC) y nunca se registra en los logs |

## 5. Verificación realizada

Con un cliente MCP real (`mcp.client.stdio`) contra `uv run buscacursos-mcp`:

- `initialize` y `list_tools`: 12 herramientas, todas con `outputSchema` y anotaciones.
- `consultar_catalogo("SELECT … FROM requisitos WHERE requiere = 'MAT1610'")` → los 24 ramos vigentes que piden MAT1610 en milisegundos, con fecha; contrastados uno a uno con `obtener_requisitos` en vivo (EYP1016, ICE1514, MAT1620, …).
- `ejecutar_receta` con un script que pide catalogo.uc.cl (OK) y example.com (bloqueado).
- `actualizar_extension` contra GitHub y, en pruebas, contra zips falsos: versión igual, nueva, zip roto, rutas con `..` y copia que no importa.
- `listar_periodos` → `2026-3` (actual), `2026-2`, `2026-1`.
- `buscar_secciones(sigla="IIC")` → secciones con el horario ya decodificado; `sigla="iic2233"` se normaliza.
- `buscar_secciones(sigla="IIC2233", periodo="2019-1")` → error que lista los periodos válidos.
- `buscar_secciones(sigla="IIC2233", periodo="2024-1")` → secciones desde la foto guardada, sin consultar a la UC.
- `buscar_en_catalogo(nombre="programación")` → 80 ramos, cortados a `limite`; `sigla="MAT"` → 747 ramos, cortados a 50.
- `buscar_en_catalogo`, `obtener_requisitos("IIC2233")` (`IIC1103 o IIC1102`, equivalencia `(IIC1222)`) y `obtener_programa` → OK.
- `obtener_requisitos("ZZZ9999")` → error "no existe en Catálogo UC"; `obtener_programa("ZZZ9999")` → error "no tiene programa".
- Siglas vacías o con caracteres como `&`, y `sigla` + `nrc` juntos → error que explica qué enviar.
- `listar_periodos`, `buscar_secciones` y `obtener_vacantes` ante la verificación anti-bots → error con la página de Buscacursos (la búsqueda o las vacantes del NRC; el buscador si falta el periodo) y qué leer en ella, para que Claude la abra en el navegador del usuario (Claude in Chrome o el navegador integrado), sin pedir cookies.
- Regresión de la CLI, **incluyendo vacantes**: `python main.py --test --skip-program --skip-requirements --disable-cache 2026-1` emite las mismas 10 secciones que `main`, con `quota: {}` porque la UC bloquea el endpoint de vacantes.
- `python -m unittest discover tests`: 243 pruebas (en CI con Python 3.10, 3.12 y 3.14, en Windows, macOS y Linux) sin red (horario, constructores, periodos, caché y detección anti-bots, comportamiento de la CLI ante el bloqueo, la capa de herramientas MCP, el caché del catálogo, el sandbox de recetas, el actualizador y la coherencia entre plugin, extensión `.mcpb`, zip de GitHub y servidor).

### Instalación en un computador vacío

`scripts/mcp-smoke.sh <comando>` habla MCP por stdio usando solo bash: `initialize`, `tools/list`, `listar_periodos` (si buscacursos.uc.cl le pide a la máquina su verificación anti-bots, queda como saltado: no depende del servidor), `obtener_requisitos("IIC2233")`, una búsqueda con tildes (para comprobar UTF-8 en Windows), una consulta inversa al caché, `obtener_programa("IIC2233")` y una receta que intenta salir de la UC. Se corrió así:

| Entorno | Plugin (`uvx --python 3.12 --from <zip de GitHub>`) | Extensión `.mcpb` (`uv run --directory <ext> server.py`) |
|---|---|---|
| Debian sin Python, sin git, sin uv | falla: `uvx: command not found` (uv es el único requisito) | n/a (lo pone Claude Desktop) |
| Debian sin Python ni git, con solo uv | OK (uv bajó su Python por defecto) | OK |
| GitHub Actions `windows-latest`, uv con el instalador oficial, `UV_PYTHON_PREFERENCE=only-managed` y caché de uv y Pythons vacíos en cada paso | OK (uv bajó su Python por defecto) | OK |
| GitHub Actions `ubuntu-latest` y `macos-latest`, igual | OK | OK |

Se usa el zip de GitHub y no `git+https://…` para que el computador no necesite `git`; `.gitattributes` deja fuera del zip los logs de scraping (unos 12 MB): el zip pesa unos 24 MB, casi todo la foto de los programas, y una prueba vigila que siga bajo el tope de 50 MB del actualizador. La extensión `.mcpb` lleva un `uv.lock` generado al armarla, y un `.python-version` (3.12), así que fija las versiones de las dependencias y de Python (si no, uv tomaría el Python más nuevo, para el que quizá no hay wheels de `pywin32`), y sus archivos van con LF aunque se arme en Windows; el plugin fija Python 3.12 con `uvx --python 3.12` pero toma las dependencias más nuevas compatibles y el código de `main` (ver paso siguiente 5). `uvx` revisa esa URL en cada inicio, así que tras cada push a `main` (aunque solo cambie la documentación) cada usuario del plugin vuelve a bajar el zip entero, unos 24 MB desde que trae los programas; fijar el plugin a un tag lo evitaría. La CI corre también cada semana para detectar si una dependencia nueva rompe la instalación. La extensión se probó además instalándola en Claude Desktop para Windows.

**Releases:** al subir un tag `vX.Y.Z` (o al crear la release con ese tag en la página de GitHub), la CI "Instalación limpia" prueba la versión y, si pasa en Windows y Linux, adjunta a la release las cuatro extensiones. La de macOS se arma en Linux y ese archivo no se prueba: el job de macOS arma y prueba uno equivalente cuando GitHub le asigna un runner, pero la release no lo espera ni se detiene si falla. El tag tiene que coincidir con la versión de `mcpb/manifest.json`.

## 6. Pasos siguientes (en orden de valor/esfuerzo)

1. **Publicar en PyPI** (`uv build && uv publish`). La instalación queda en `uvx buscacursos-mcp` y, si se quiere, se puede registrar en el [MCP Registry](https://github.com/modelcontextprotocol/registry).
2. **CLI como entry point** (`buscacursos-dl = ...`) leyendo `BC_COOKIES` además de `.cred`, sin imprimir las cookies en el log y con argparse. Es un cambio aislado en `main.py`.
3. **Reemplazar los cinco bucles anidados de "drill-down"** de `CollectCourses.collect` (letra → letra → letra → dígito → dígito) por una función recursiva; hoy repiten la misma lógica en cada nivel.
4. **Conector remoto para claude.ai**:
   ```bash
   buscacursos-mcp --http --host 0.0.0.0 --port 8000 --allowed-host mcp.ejemplo.cl
   ```
   Pon HTTPS delante (Cloudflare Tunnel, Fly.io, Railway, …) y agrega `https://mcp.ejemplo.cl/mcp` en Settings → Connectors → Add custom connector. Sin autenticación, cualquiera con la URL puede usarlo; como solo lee datos públicos el riesgo es bajo, pero conviene limitar la tasa de llamadas. **No configures `BC_COOKIES` en un despliegue público sin autenticación**: cualquiera estaría consultando la UC con la sesión de quien entregó esas cookies.
5. **Versiones**: el plugin descarga el zip de `main` y tanto el plugin como la extensión se autoactualizan desde `main`, así que `main` es el canal de publicación: lo que se mezcle ahí llega a todos en un día. Si se quiere un canal más lento, `updater.BRANCH` puede apuntar a una rama `estable`.
