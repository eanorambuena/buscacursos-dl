# buscacursos-uc

Plugin de Claude que agrega el servidor MCP de [buscacursos-dl](https://github.com/eanorambuena/buscacursos-dl): permite preguntarle a Claude por secciones, horarios, vacantes, requisitos y programas de los cursos de la UC.

## Instalar

En Claude Code:

```
/plugin marketplace add eanorambuena/buscacursos-dl
/plugin install buscacursos-uc@buscacursos-dl
```

En Claude Desktop (Cowork): **Agregar → Agregar marketplace** → `eanorambuena/buscacursos-dl`, y luego instala `buscacursos-uc`.

## Requisitos

- **[uv](https://docs.astral.sh/uv/getting-started/installation/)** instalado y en el `PATH`. Es lo único que hay que instalar: `uv` descarga Python 3.10+ y las dependencias la primera vez (unos segundos). No hace falta Python ni `git`.
- Acceso a internet hacia `github.com`, `pypi.org` y `*.uc.cl`.
- El servidor corre en tu computador, así que funciona en **Claude Code** y en **Cowork en el escritorio**. En el chat de claude.ai (web y móvil) los plugins no pueden lanzar programas locales; ahí hace falta una versión alojada en internet (conector remoto).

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

El desglose de vacantes por escuela está detrás de una verificación anti-bots de la UC. Si lo necesitas, abre buscacursos.uc.cl en tu navegador, copia sus cookies y guárdalas en la opción **"Cookies de Buscacursos"** del plugin (Claude Code la pide al instalar; se guarda en el almacén de credenciales). El resto de las herramientas funciona sin cookies.
