# buscacursos-uc

Agrega a Claude el servidor MCP de [buscacursos-dl](https://github.com/eanorambuena/buscacursos-dl), para preguntarle por secciones, horarios, vacantes, requisitos y programas de los cursos de la UC.

Hay dos formas de instalarlo, según dónde uses Claude. La CI "Instalación limpia" ejecuta los comandos de ambas en Windows, macOS y Linux partiendo de un computador sin Python ni caché de uv, y la extensión `.mcpb` se probó en Claude Desktop para Windows.

## Claude Desktop (chat normal): extensión `.mcpb`

1. Descarga `buscacursos-uc.mcpb` desde la [página de descarga](https://eanorambuena.github.io/buscacursos-dl/).
2. Ábrelo con doble clic, o en Claude Desktop ve a **Configuración → Extensiones** y arrástralo ahí.
3. Pulsa **Instalar**. Según la especificación MCPB, Claude Desktop descarga Python y las dependencias por su cuenta: no hay que instalar nada más. Necesita una versión de Claude Desktop que soporte extensiones de tipo `uv` (manifest 0.4); si la tuya no la acepta, actualízala o usa el plugin.

## Claude Code y Cowork: plugin

En Claude Code:

```
/plugin marketplace add eanorambuena/buscacursos-dl
/plugin install buscacursos-uc@buscacursos-dl
```

En Claude Desktop (Cowork): **Agregar → Agregar marketplace** → `eanorambuena/buscacursos-dl`, y luego instala `buscacursos-uc`.

El plugin necesita **[uv](https://docs.astral.sh/uv/getting-started/installation/)**, que se instala una sola vez:

- **Windows** (PowerShell): `winget install --id=astral-sh.uv -e`, o bien `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`.
- **macOS / Linux / WSL**: `curl -LsSf https://astral.sh/uv/install.sh | sh`.

Después **cierra Claude por completo y vuelve a abrirlo** para que vea `uv`. En Windows, si usas Claude Code en una terminal, abre **una terminal nueva**: la que ya estaba abierta no ve el `PATH` actualizado.

No hace falta Python ni `git`. La primera vez uv descarga Python y las dependencias (unos 40 MB): puede tardar uno o dos minutos. Si el servidor no alcanza a iniciar, en Claude Code usa `/mcp` → **Reconnect**, o déjalo listo de antemano con:

```
uvx --python 3.12 --from https://github.com/eanorambuena/buscacursos-dl/archive/refs/heads/main.zip buscacursos-mcp --help
```

En WSL, uv tiene que estar instalado **donde corre Claude**: dentro de WSL si usas Claude Code en WSL, y en Windows si usas Claude Desktop.

## Qué no puede resolver la instalación

- **Internet** hacia `github.com`, `pypi.org` y `*.uc.cl` (la primera vez también hacia los servidores de descarga de Python). Una red que bloquee esos sitios lo impide.
- **El chat de claude.ai en el navegador o el celular** no puede ejecutar programas en tu computador. Ahí hace falta una versión alojada en internet (conector remoto), ver [docs/MCP.md](../../docs/MCP.md).
- **Organizaciones (Team/Enterprise)**: un administrador puede bloquear extensiones, conectores o marketplaces propios.
- **La verificación anti-bots de Buscacursos**: si la UC se la pide a tu computador, Claude lee los datos en tu navegador; ver [Verificación anti-bots](#verificación-anti-bots).

## Herramientas

| Herramienta | Qué hace |
|---|---|
| `listar_periodos` | Periodos que Buscacursos ofrece hoy (y cuál es el actual), más los antiguos guardados. |
| `buscar_secciones` | Secciones por sigla (o prefijo) o NRC: profesores, horario, sala, vacantes. De 2020-1 a 2024-1 (sin 2020-3 ni 2023-3), desde una [foto guardada](../../bc_scraper/data/README.md); de 2025-1 a 2027-1 (sin 2024-2, 2024-3 ni 2026-3), en vivo con la foto de respaldo. |
| `buscar_en_catalogo` | Ramos del catálogo (vigentes o no) por sigla, prefijo o palabras del nombre. |
| `obtener_requisitos` | Prerrequisitos, relación, restricciones y equivalencias, leídos en vivo. |
| `consultar_catalogo` | Preguntas sobre todos los ramos a la vez (p. ej. qué ramos piden MAT1610) sobre el caché local, con la fecha de los datos. |
| `actualizar_catalogo` | Refresca el caché con Catálogo UC y avisa cuánto tardará. |
| `listar_recetas`, `guardar_receta`, `ejecutar_receta` | Scripts que Claude escribe con buscacursos-dl para preguntas nuevas; tienen límites (solo sitios `*.uc.cl`, escriben solo en su carpeta de salidas) contra descuidos, no contra código hecho para escapar: Claude pide confirmación antes de correrlos, léelos antes de aceptar. |
| `actualizar_extension` | Revisa el repositorio y deja lista la versión nueva, si la hay. |
| `obtener_programa` | Texto del programa del curso, leído en vivo (si Catálogo UC no responde, el guardado en el caché, con su fecha). |
| `obtener_vacantes` | Vacantes de una sección por escuela. De periodos antiguos, o si la UC no responde, sale de una foto guardada, que no siempre lo tiene. |

## Actualizaciones

No hace falta reinstalar. Una vez al día el servidor revisa si `main` tiene una versión mayor; si la hay, baja solo el paquete, comprueba que arranque y la usa desde el siguiente inicio de Claude (o tras `/mcp` → **Reconnect**). Para revisar en el momento usa `/actualizar-buscacursos` o pídele a Claude "actualiza buscacursos". `BC_AUTOUPDATE=0` lo desactiva.

## Verificación anti-bots

Si Buscacursos le pide su verificación anti-bots a tu computador, Claude abre en tu navegador (Claude in Chrome o el navegador integrado de Claude) la página de Buscacursos que corresponde, o el buscador si no sabe el semestre, y lee los datos ahí; si la página muestra la verificación, la completas tú en esa pestaña. Si no tiene navegador, te da el enlace. No hace falta copiar cookies. Si sabes hacerlo y prefieres no usar el navegador, puedes guardar las cookies de un navegador que pasó la verificación en la opción **"Cookies de Buscacursos"** (opcional; esto no se ha probado con cookies reales y puede no bastar si la UC ata la verificación al navegador).
