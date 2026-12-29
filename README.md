# Buscacursos UC, extensión para Claude

<img src="docs/logo.svg" alt="" width="96" align="right">

**Autor:** [eanorambuena](https://github.com/eanorambuena)

Pregúntale a Claude por los cursos de la UC: secciones, profesores, horarios, salas, vacantes, requisitos y programas, con los datos de [Buscacursos](https://buscacursos.uc.cl/) y [Catálogo UC](https://catalogo.uc.cl/). Por ejemplo: «¿Qué secciones de IIC2233 hay este semestre y a qué hora?».

**[Descargar la extensión](https://eanorambuena.github.io/buscacursos-dl/)**

## Tutorial: instalar y usar

[Video de 54 segundos](https://eanorambuena.github.io/buscacursos-dl/tutorial/tutorial-buscacursos.mp4) (sin audio) o [en la página de descarga](https://eanorambuena.github.io/buscacursos-dl/#tutorial). Las ventanas de Claude Desktop son ilustraciones; la captura de la página y los datos de los ejemplos son reales.

<details>
<summary>Ver las 9 imágenes</summary>

<img src="https://eanorambuena.github.io/buscacursos-dl/tutorial/paso-0.png" width="360" alt="Tutorial de Buscacursos UC, imagen 1 de 9">
<img src="https://eanorambuena.github.io/buscacursos-dl/tutorial/paso-1.png" width="360" alt="Tutorial de Buscacursos UC, imagen 2 de 9">
<img src="https://eanorambuena.github.io/buscacursos-dl/tutorial/paso-2.png" width="360" alt="Tutorial de Buscacursos UC, imagen 3 de 9">
<img src="https://eanorambuena.github.io/buscacursos-dl/tutorial/paso-3.png" width="360" alt="Tutorial de Buscacursos UC, imagen 4 de 9">
<img src="https://eanorambuena.github.io/buscacursos-dl/tutorial/paso-4.png" width="360" alt="Tutorial de Buscacursos UC, imagen 5 de 9">
<img src="https://eanorambuena.github.io/buscacursos-dl/tutorial/paso-5.png" width="360" alt="Tutorial de Buscacursos UC, imagen 6 de 9">
<img src="https://eanorambuena.github.io/buscacursos-dl/tutorial/paso-6.png" width="360" alt="Tutorial de Buscacursos UC, imagen 7 de 9">
<img src="https://eanorambuena.github.io/buscacursos-dl/tutorial/paso-7.png" width="360" alt="Tutorial de Buscacursos UC, imagen 8 de 9">
<img src="https://eanorambuena.github.io/buscacursos-dl/tutorial/paso-8.png" width="360" alt="Tutorial de Buscacursos UC, imagen 9 de 9">

</details>

## Respaldar los periodos vigentes

Buscacursos deja de mostrar los periodos antiguos. Para guardarlos antes, desde tu computador
(con [uv](https://docs.astral.sh/uv/)):

```bash
uvx --from https://github.com/eanorambuena/buscacursos-dl/archive/refs/heads/main.zip buscacursos-respaldar
```

Escribe `respaldo-buscacursos.json.xz` en la carpeta actual, con los cupos totales por sección, sin vacantes disponibles,
programas ni requisitos. Si la UC pide su verificación anti-bots, se detiene.

## Instalar

La extensión es un servidor [MCP](https://modelcontextprotocol.io) que consulta Buscacursos y Catálogo UC en vivo. Funciona en Windows, macOS, Linux y WSL; la CI "Instalación limpia" la instala en los tres sistemas partiendo de un computador sin Python ni caché de uv.

- **Claude Desktop (chat normal), sin instalar nada más**: descarga la extensión de tu sistema (`buscacursos-uc-windows.mcpb`, `-macos` o `-linux`) desde la [página de descarga](https://eanorambuena.github.io/buscacursos-dl/) (rama `gh-pages`) y ábrela con doble clic (o arrástrala a Configuración → Extensiones). Trae su propio Python y todas las dependencias, así que no descarga nada al instalarse; se arma con `scripts/build_mcpb_standalone.py`. La versión liviana `buscacursos-uc.mcpb` (`scripts/build_mcpb.py`) deja que Claude Desktop descargue Python y las dependencias en la primera consulta.
- **Claude Code o Cowork, como plugin** (requiere [uv](https://docs.astral.sh/uv/getting-started/installation/); en Windows `winget install --id=astral-sh.uv -e`):

  ```
  /plugin marketplace add eanorambuena/buscacursos-dl
  /plugin install buscacursos-uc@buscacursos-dl
  ```

  En Cowork: **Agregar → Agregar marketplace** → `eanorambuena/buscacursos-dl`.

Detalles, requisitos y lo que la instalación no puede resolver están en [plugins/buscacursos-uc/README.md](plugins/buscacursos-uc/README.md). Si clonaste el repo, el archivo `.mcp.json` ya registra el servidor para el proyecto: basta con abrir `claude` en la carpeta y aceptarlo.

| Herramienta | Qué hace |
|---|---|
| `listar_periodos` | Periodos que Buscacursos ofrece hoy (y cuál es el actual), más los antiguos guardados. |
| `buscar_secciones` | Secciones por sigla (o prefijo) o NRC: profesores, horario, sala, vacantes. De 2020-1 a 2024-1 (sin 2020-3 ni 2023-3), desde una [foto guardada](bc_scraper/data/README.md); de 2025-1 a 2027-1 (sin 2024-2, 2024-3 ni 2026-3), en vivo con la foto de respaldo. |
| `buscar_en_catalogo` | Ramos del catálogo (vigentes o no) por sigla, prefijo o palabras del nombre. |
| `obtener_requisitos` | Prerrequisitos, relación, restricciones y equivalencias, leídos en vivo (y guardados en el caché). |
| `consultar_catalogo` | Preguntas sobre todos los ramos a la vez con SQL de solo lectura sobre el caché local, p. ej. qué ramos piden MAT1610 o qué programas mencionan un tema. Dice la fecha de los datos. |
| `actualizar_catalogo` | Refresca el caché con Catálogo UC (todo o un prefijo) y avisa cuánto tardará. |
| `listar_recetas`, `guardar_receta`, `ejecutar_receta` | Scripts en Python que Claude escribe con buscacursos-dl para preguntas que ninguna herramienta cubre; corren aislados (ver abajo). |
| `actualizar_extension` | Revisa el repositorio y deja lista la versión nueva, si la hay. |
| `obtener_programa` | Texto del programa del curso, leído en vivo (y guardado en el caché). |
| `obtener_vacantes` | Vacantes de una sección por escuela. De periodos antiguos, o si la UC no responde, sale de una foto guardada, que no siempre lo tiene. |

**Caché del catálogo.** El paquete trae una foto de los ~43 000 ramos de Catálogo UC con todo lo que Catálogo UC dice de cada uno (nombre en inglés, descripción, créditos, escuela, vigencia, requisitos, restricciones, equivalencias) y sus programas (el de cada ramo que tiene uno), descargada completa al publicar cada versión, y cada respuesta en vivo la actualiza (en la carpeta de caché del usuario: `%LOCALAPPDATA%\buscacursos-dl` en Windows, `~/Library/Caches/buscacursos-dl` en macOS, `~/.cache/buscacursos-dl` en Linux; `BC_CACHE_DIR` la cambia). Las preguntas sobre un ramo se responden en vivo; las preguntas sobre muchos ramos salen del caché al instante, con la fecha de los datos, y Claude ofrece refrescarlos si hace falta (*stale-while-revalidate*).

**Recetas.** Cuando ninguna herramienta responde una pregunta, Claude puede escribir un script que use buscacursos-dl, correrlo y guardarlo para la próxima. Las recetas corren en otro proceso con límites: solo se conectan a sitios `*.uc.cl`, no lanzan programas, solo cargan los módulos nativos de una lista blanca (casi toda la biblioteca estándar y las dependencias de buscacursos-dl; quedan fuera, p. ej., `ctypes`, `tracemalloc`, `faulthandler` y `cProfile`) y solo escriben en su carpeta de salidas (`<caché>/recetas/salidas`), en la carpeta temporal y en los archivos del caché del catálogo (ramos y programas); no pueden cambiar las recetas guardadas ni el Python que las corre. Es una barrera dentro de Python (audit hooks de [PEP 578](https://peps.python.org/pep-0578/)) contra errores y descuidos del asistente, no un sandbox del sistema operativo: los audit hooks no se diseñaron para contener código escrito a propósito para escapar, y las revisiones de seguridad siguen encontrando caminos nuevos. La protección real es que Claude te pide confirmación antes de ejecutar o guardar una receta: léela antes de aceptar. Por HTTP (`--http`) las recetas y la actualización están desactivadas.

**Actualizaciones.** Una vez al día el servidor revisa la versión de la rama `main` en GitHub; si hay una mayor, baja solo el paquete `bc_scraper`, comprueba que arranque con lo instalado y la usa desde el siguiente inicio (si no arranca, sigue con la anterior). Para revisar en el momento, pídele a Claude "actualiza buscacursos" o usa `/actualizar-buscacursos` en Claude Code. `BC_AUTOUPDATE=0` lo desactiva.

**Verificación anti-bots.** Si Buscacursos le pide su verificación anti-bots a tu computador, Claude abre en tu navegador (Claude in Chrome o el navegador integrado de Claude) la página de Buscacursos que corresponde, o el buscador si no sabe el semestre, y lee los datos ahí; si la página muestra la verificación, la completas tú en esa pestaña. Si no tiene navegador, te da el enlace. No hace falta copiar cookies. Quien sepa hacerlo puede, en vez de eso, guardar las cookies de un navegador en la opción "Cookies de Buscacursos" de la extensión o el plugin (o en `BC_COOKIES`); no se ha probado con cookies reales y puede no bastar si la UC ata la verificación al navegador. El diseño, las alternativas evaluadas y los pasos siguientes están en [docs/MCP.md](docs/MCP.md).

## El scraper (buscacursos-dl)

Debajo de la extensión está `buscacursos-dl`, un scraper de línea de comandos que entrega en bruto la información de Buscacursos y Catálogo UC. Este repo agrega al original:

- **Nuevo modo `siglascatalogo`**: un tercer modo de scraping (además de `buscacursos` y `catalogo`) que extrae **solo las siglas** de los cursos del catálogo UC, junto con sus datos básicos (`name`, `credits`, `school`, `relevance`). Al omitir el fetch de programas (`program`) y requisitos (`req`, `conn`, `restr`, `equiv`) por curso, es **mucho más rápido** que el modo `catalogo` completo: hace únicamente los POST requests de búsqueda del catálogo en vez de los ~2 requests individuales por curso.

    ```bash
    python3 main.py siglascatalogo > siglas.txt 2> stderr.txt
    ```

Esto permite obtener todo el universo de siglas del catálogo UC (vigentes y no vigentes) en minutos, en lugar de horas.

### Descargar datos precocinados

Los datos pre-scrapeados de buscacursos y catálogo UC están disponibles para descargar en [releases](https://github.com/negamartin/buscacursos-dl/releases) como archivos `.json` gigantes.

## Correr el scraper

El primer paso es clonar el repositorio:

```bash
git clone https://github.com/negamartin/buscacursos-dl.git
```

Luego, elegir si quieres scrapear buscacursos, catalogo, o ambos.

### Scrapear Buscacursos

Buscacursos contiene informacion sobre las instancias de los cursos que se han dictado en los últimos semestres,
incluyendo profesores, horarios, etc.
La información de buscacursos está asociada a un periodo particular, y *no* contiene información sobre los cursos
que no se dictaron ese periodo.

Para correr el scraper de buscacursos primero es necesario elegir los periodos a scrapear (eg. `2023-1`, `2022-2`).
Luego, se corre el archivo `main.py` con los periodos como argumentos:

```bash
python3 main.py 2023-1 2022-2 > stdout.txt 2> stderr.txt
```

El resultado del scraper se condensa en un JSON en la ultima linea de `stdout.txt`.
Se puede extraer esta ultima linea a un archivo aislado usando el script `get-json.py`.

### Scrapear Catálogo UC

Catálogo UC contiene información sobre todos los ramos en la base de datos de la UC, aunque no contiene información
sobre instancias particulares de estos ramos (eg. no tiene información sobre profesores, horarios ni periodos en
que se han dictado los cursos).
Hay aproximadamente 10x la cantidad de cursos disponibles que en Buscacursos, ya que se incluyen los cursos obsoletos.

Para correr el scraper de catálogo UC, es necesario entregar como único argumento la palabra `catalogo`:

```bash
python3 main.py catalogo > stdout.txt 2> stderr.txt
```

El resultado del scraper se condensa en un JSON en la ultima linea de `stdout.txt`.
Se puede extraer esta ultima linea a un archivo aislado usando el script `get-json.py`.

### Juntar resultados de varios scrapeos

El script `make-universal.py` permite agregar los resultados de varios scrapeos en una mega base de datos.
En particular, permite agrupar scrapeos de buscacursos y de catálogo UC en un mismo `.json` universal.

Por ejemplo, para juntar los datos de un scrapeo de catalogo y 2 scrapeos de buscacursos:

```bash
python3 make-universal.py catalogo.json buscacursos-1.json buscacursos-2.json
```

El script autodetecta si los `.json` son informacion de buscacursos o de catalogo.
Debe haber exactamente 1 `.json` de Catálogo UC.
Debe haber al menos 1 `.json` de Buscacursos, ya que se usa para suplir la información que Catálogo no provee.

### Detalles importantes

- El scraper puede tomar varias horas en descargar todos los cursos.
- El scraper imprime el progreso y el `.json` final a `stdout` y `stderr`.
    En particular, **no** guarda el `.json` resultante en ningún archivo en particular.
    Los únicos otros archivos con los que interactúa el scraper es `.cred` (cookies que incluir
    en los requests) y `.requestcache` (cache).
- El scraper **no** puede scrapear buscacursos y catalogo en una misma ejecucion.
- Para obtener un `.json` limpio con los resultados es necesario extrar la última línea de output de `stdout.txt`.

## Formato de los datos

### Formato del scraper de buscacursos

```javascript
{
    // Datos de un semestre (puede haber mas de un semestre en un mismo archivo)
    "2022-2": {
        // Datos de un ramo (con varias secciones)
        "IEE2713": {
            "name": "Sistemas Digitales",
            "credits": 10,
            // Requerimientos en terminos de que ramos hay que tomar antes
            "req": "MAT1202 o MAT1203",
            // Ver ejemplo mas adelante
            "conn": "No tiene",
            "restr": "No tiene",
            "equiv": "No tiene",
            // Descripcion del curso
            "program": "CURSO: SISTEMAS DIGITALES...",
            // Facultad
            "school": "Ingeniería",
            // Ver ejemplo mas adelante
            "area": "",
            "category": "",
            // Secciones del ramo en el semestre dado
            "sections": {
                // Los numeros de seccion son strings, porque pueden haber "hoyos"
                // (ie. que exista la seccion 2 pero no la 1)
                "1": {
                    // Unico para cada (ramo, seccion)
                    "nrc": "10962",
                    "teachers": "Cristian Garces",
                    "schedule": {
                        // Martes y Jueves 2do modulo, clase en la sala BC25
                        "m2": ["CLAS", "BC25"],
                        "j2": ["CLAS", "BC25"],
                        // Ayudantia Miercoles 6to modulo en la sala BC25
                        "w6": ["AYU", "BC25"]
                    },
                    // Presencial, hibrido o remoto
                    "format": "Presencial",
                    "campus": "San Joaquin",
                    "is_english": false,
                    // Es botable?
                    "is_removable": true,
                    // ?
                    "is_special": false,
                    // Cupos totales ofrecidos para la seccion
                    "total_quota": 60,
                    // Desglose sobre los programas para los que se ofrecen los cupos
                    "quota": {
                        "Vacantes libres": 57,
                        "09 - College": 3
                    }
                }
            }
        },
        "ICS3413": {
            "name": "Finanzas",
            // Este ramo se puede tomar si tomaste ICS2613 *o* si has aprobado 300 creditos o mas
            "req": "ICS2613",            // requirements
            "conn": "o",                 // connector
            "restr": "(Creditos >= 300)" // restrictions
            "equiv": "(ICS3532)",        // equivalencies
            // ... omitidos por brevedad ...
        },
        "SUS1000": {
            // Quizas para los OFG?
            "area": "Ecolog Integra y Sustentabilidad",
            "category": "Aprendizaje Servicio",
            // ... omitidos por brevedad ...
        },
        "TSL596": {
            // Requiere que la carrera sea distinta a "Trabajo Social"
            "restr": "(Carrera <> Trabajo Social)",
            // ... omitidos por brevedad ...
        },
        "IHI0224": {
            "sections": {
                "1": {
                    "quota": {
                        "Vacantes libres": 63,
                        // Programa compuesto de College y restringido a Pregrado
                        "09 - College/Pregrado": 18,
                        "20 - Educación/Pregrado": 10,
                        "56 - Historia/Pregrado": 4,
                        "97 - Actividades Universitarias": 2
                    },
                    // ... omitidos por brevedad ...
                },
                // ... omitidos por brevedad ...
            },
            // ... omitidos por brevedad ...
        }
    }
}
```

## Créditos

- **Martín Andrighetti** ([kovaxis / negamartin](https://github.com/negamartin)): creó el [buscacursos-dl original](https://github.com/negamartin/buscacursos-dl), el scraper sobre el que se construye todo este proyecto.
- [ramos-uc](https://github.com/open-source-uc/ramos-uc), de Open Source UC: la implementación en la que se basa el scraper.
