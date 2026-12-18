# buscacursos-uc

Agrega a Claude el servidor MCP de [buscacursos-dl](https://github.com/eanorambuena/buscacursos-dl), para preguntarle por secciones, horarios, vacantes, requisitos y programas de los cursos de la UC.

Hay dos formas de instalarlo, según dónde uses Claude. Ambas están probadas en Windows, macOS y Linux partiendo de un computador sin Python (CI "Instalación limpia").

## Claude Desktop (chat normal): extensión `.mcpb`

1. Descarga `buscacursos-uc.mcpb` desde [Releases](https://github.com/eanorambuena/buscacursos-dl/releases).
2. Ábrelo con doble clic, o en Claude Desktop ve a **Configuración → Extensiones** y arrástralo ahí.
3. Pulsa **Instalar**. Claude Desktop descarga Python y las dependencias por su cuenta: no hay que instalar nada más.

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

Después **cierra y vuelve a abrir Claude** para que vea `uv`. No hace falta Python ni `git`: uv descarga Python 3.10+ y las dependencias la primera vez (unos segundos).

En WSL, uv tiene que estar instalado **donde corre Claude**: dentro de WSL si usas Claude Code en WSL, y en Windows si usas Claude Desktop.

## Qué no puede resolver la instalación

- **Internet** hacia `github.com`, `pypi.org` y `*.uc.cl` (la primera vez también hacia los servidores de descarga de Python). Una red que bloquee esos sitios lo impide.
- **El chat de claude.ai en el navegador o el celular** no puede ejecutar programas en tu computador. Ahí hace falta una versión alojada en internet (conector remoto), ver [docs/MCP.md](../../docs/MCP.md).
- **Organizaciones (Team/Enterprise)**: un administrador puede bloquear extensiones, conectores o marketplaces propios.
- **Vacantes por escuela**: necesitan cookies (ver abajo).

## Herramientas

| Herramienta | Qué hace |
|---|---|
| `listar_periodos` | Periodos que Buscacursos ofrece hoy y cuál es el actual. |
| `buscar_secciones` | Secciones por sigla (o prefijo) o NRC: profesores, horario, sala, vacantes. |
| `buscar_en_catalogo` | Ramos del catálogo (vigentes o no) por sigla, prefijo o palabras del nombre. |
| `obtener_requisitos` | Prerrequisitos, relación, restricciones y equivalencias. |
| `obtener_programa` | Texto del programa del curso. |
| `obtener_vacantes` | Vacantes de una sección por escuela (necesita cookies, ver abajo). |

## Cookies (opcional)

El desglose de vacantes por escuela está detrás de una verificación anti-bots de la UC. Si lo necesitas, abre buscacursos.uc.cl en tu navegador, copia sus cookies y guárdalas en la opción **"Cookies de Buscacursos"** (la extensión y el plugin la piden al instalar y la guardan como dato sensible). El resto de las herramientas funciona sin cookies.
