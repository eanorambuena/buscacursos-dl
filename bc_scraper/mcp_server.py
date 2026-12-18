"""Servidor MCP de buscacursos-dl: expone Buscacursos y Catálogo UC como herramientas para Claude.

Es un adaptador más (igual que `main.py` es el adaptador de línea de comandos):
no contiene lógica de scraping, solo traduce llamadas MCP a los scrapers de
`bc_scraper.scraper` y a los constructores de `bc_scraper.actions.collect`.

Uso:
    buscacursos-mcp                      # stdio (Claude Code / Claude Desktop)
    buscacursos-mcp --http --port 8000   # streamable HTTP (conector remoto)

Variables de entorno:
    BC_COOKIES  cookies de un navegador que pasó la verificación anti-bots de la UC
                (solo hacen falta para `obtener_vacantes`).
"""

import argparse
import logging
import os
import re
import sys
from typing import Any, Callable, Dict, List, Optional, TypeVar

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .actions.collect import build_course, build_section
from .scraper.banner import banner_quota
from .scraper.programs import get_program
from .scraper.request import BotChallengeError
from .scraper.requirements import get_requirements
from .scraper.search import bc_periods, bc_search
from .scraper.search_catalogo import catalogo_search

log = logging.getLogger("scraper")

T = TypeVar("T")

# Pocos reintentos y timeout corto: un cliente MCP espera segundos, no los minutos
# de un scrape masivo. Ante la verificación anti-bots, error explicativo en vez de datos vacíos.
_FAST = {"tries": 2, "timeout": 15, "raise-on-challenge": True}
# Catálogo UC (catálogo, requisitos, programas): casi no cambia, caché en memoria.
# Sin cookies: son de Buscacursos y Catálogo no las necesita.
_CATALOG = dict(_FAST)
# Buscacursos (secciones, vacantes, periodos): siempre fresco, con las cookies del usuario.
_LIVE = {**_FAST, "cookies": os.environ.get("BC_COOKIES") or None, "disable-cache": True}

_MAX_RESULTS = 200
_SIGLA = re.compile(r"[A-Z0-9]{1,10}")
_NRC = re.compile(r"\d{1,6}")
_PERIODO = re.compile(r"\d{4}-[1-3]")
_PROGRAM_MISSING = "Programa de curso no disponible"
_HTML_TAG = re.compile(r"<[^>]+>")

_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

server = MCPServer(
    "buscacursos-uc",
    instructions=(
        "Consulta cursos de la Pontificia Universidad Católica de Chile (UC). "
        "Buscacursos tiene las secciones dictadas en un periodo (profesores, horario, "
        "sala, vacantes); Catálogo UC tiene todos los ramos, vigentes o no, con sus "
        "requisitos y programas. Las siglas tienen la forma IIC2233 y los periodos "
        "AAAA-S (1 = primer semestre, 2 = segundo, 3 = TAV). Si no sabes el periodo, "
        "omítelo y se usará el actual; usa `listar_periodos` para ver los disponibles. "
        "Los horarios vienen como {dia+modulo: [tipo, sala]}, p. ej. 'l3' = lunes "
        "módulo 3 (l, m, w, j, v, s)."
    ),
)


def _scrape(fn: Callable[..., T], cfg: dict, *args: Any) -> T:
    """Llama a un scraper y convierte sus fallas en errores que el modelo pueda corregir."""
    try:
        return fn(cfg, *args)
    except BotChallengeError as err:
        if cfg is _CATALOG:  # Catálogo va sin cookies: no hay nada que el usuario pueda pegar
            raise ToolError(
                "Catálogo UC bloqueó la consulta con su verificación anti-bots. "
                f"Reintenta en unos minutos. Detalle: {err}"
            ) from err
        raise ToolError(
            "La UC bloqueó la consulta con su verificación anti-bots. Abre buscacursos.uc.cl "
            "en un navegador, copia sus cookies y pégalas en la opción «Cookies de Buscacursos» "
            "del plugin o la extensión (o en la variable de entorno BC_COOKIES) y reinicia "
            f"el servidor. Detalle: {err}"
        ) from err
    except Exception as err:
        # `cfg` no se registra: contiene las cookies del usuario.
        log.exception("falló %s%s", fn.__name__, args)
        raise ToolError(f"No se pudo consultar la UC ({type(err).__name__}: {err}). "
                        "Reintenta en unos segundos.") from err


def _code(value: Optional[str], name: str, pattern: "re.Pattern[str]", example: str) -> str:
    """Normaliza una sigla, NRC o periodo y rechaza lo que no calce (evita URLs inyectadas)."""
    value = (value or "").strip().upper()
    if not pattern.fullmatch(value):
        raise ToolError(f"`{name}` inválido: '{value}'. Ejemplo: {example}.")
    return value


def _limit(limite: int) -> int:
    return max(1, min(limite, _MAX_RESULTS))


def _current_period() -> str:
    periods = _scrape(bc_periods, _LIVE)
    current = next((p for p in periods if p["actual"]), periods[0] if periods else None)
    if not current:
        raise ToolError("Buscacursos no informó periodos; indica `periodo` explícitamente (p. ej. 2026-1).")
    return current["periodo"]


def _period(periodo: Optional[str]) -> str:
    if periodo is None or not periodo.strip():
        return _current_period()
    return _code(periodo, "periodo", _PERIODO, "2026-1")


@server.tool(title="Listar periodos", annotations=_READ_ONLY)
def listar_periodos() -> List[Dict[str, Any]]:
    """Periodos académicos que Buscacursos permite consultar hoy (solo los recientes).

    `actual` marca el periodo que Buscacursos muestra por defecto.
    """
    return _scrape(bc_periods, _LIVE)


@server.tool(title="Buscar secciones en Buscacursos", annotations=_READ_ONLY)
def buscar_secciones(
    sigla: str = "",
    nrc: str = "",
    periodo: Optional[str] = None,
    limite: int = 30,
) -> Dict[str, Any]:
    """Busca las secciones dictadas en un periodo por sigla (o prefijo, p. ej. 'IIC22') o por NRC.

    Indica solo uno de los dos. Devuelve los cursos agrupados por sigla con sus
    secciones: profesores, horario, campus, formato y vacantes (`total_quota` y
    `available_quota`). No incluye requisitos ni programa: usa `obtener_requisitos`
    y `obtener_programa`. Para buscar por nombre del ramo usa primero
    `buscar_en_catalogo(nombre=...)` y luego busca aquí por sigla.
    Si hay más de `limite` secciones (máximo 200), la respuesta se corta y `truncado`
    es true: afina el prefijo de la sigla.
    """
    if sigla.strip() and nrc.strip():
        raise ToolError("Indica `sigla` o `nrc`, no ambos.")
    by_nrc = bool(nrc.strip())
    if by_nrc:
        query = _code(nrc, "nrc", _NRC, "10026")
    else:
        query = _code(sigla, "sigla", _SIGLA, "IIC2233 o el prefijo IIC22")
    limite = _limit(limite)
    explicit_period = bool(periodo and periodo.strip())
    periodo = _period(periodo)
    found = _scrape(bc_search, _LIVE, query, periodo, by_nrc)

    courses: Dict[str, dict] = {}
    for c in found[:limite]:
        if c["initials"] not in courses:
            course = build_course(c)
            for key in ("req", "conn", "restr", "equiv", "program"):
                del course[key]  # vacíos en esta búsqueda; tienen su propia herramienta
            courses[c["initials"]] = course
        section = build_section(c, quota={})
        del section["quota"]  # el desglose por escuela lo da `obtener_vacantes`
        section["available_quota"] = c["available_quota"]
        courses[c["initials"]]["sections"][str(c["section"])] = section

    result: Dict[str, Any] = {
        "periodo": periodo,
        "total_secciones": len(found),
        "truncado": len(found) > limite,
        "cursos": courses,
    }
    if not found:
        # Si el periodo se tomó de Buscacursos ya es válido; si lo dio el modelo, puede ser antiguo.
        valid = [p["periodo"] for p in _scrape(bc_periods, _LIVE)] if explicit_period else [periodo]
        if periodo not in valid:
            raise ToolError(f"Buscacursos ya no ofrece el periodo {periodo}. Periodos disponibles: {', '.join(valid)}.")
        result["aviso"] = (f"Sin secciones para '{query}' en {periodo}. El ramo puede no dictarse ese "
                           "periodo; verifica la sigla con `buscar_en_catalogo`.")
    return result


@server.tool(title="Buscar en Catálogo UC", annotations=_READ_ONLY)
def buscar_en_catalogo(sigla: str = "", nombre: str = "", limite: int = 50) -> Dict[str, Any]:
    """Busca ramos en Catálogo UC por sigla o prefijo (p. ej. 'IIC' o 'MAT1') y/o por
    palabras del nombre (p. ej. 'programación').

    Incluye ramos que no se dictan actualmente. Devuelve sigla, nombre, créditos,
    escuela, nivel y vigencia de cada ramo. Si hay más de `limite` ramos (máximo 200),
    la respuesta se corta y `truncado` es true: afina la búsqueda.
    """
    if not sigla.strip() and not nombre.strip():
        raise ToolError("Indica `sigla` (p. ej. 'IIC22') o `nombre` (p. ej. 'programación').")
    sigla = _code(sigla, "sigla", _SIGLA, "IIC22") if sigla.strip() else ""
    limite = _limit(limite)
    found = _scrape(catalogo_search, _CATALOG, sigla, nombre.strip())
    return {"total": len(found), "truncado": len(found) > limite, "ramos": found[:limite]}


@server.tool(title="Obtener requisitos", annotations=_READ_ONLY)
def obtener_requisitos(sigla: str) -> Dict[str, str]:
    """Prerrequisitos, relación entre requisitos y restricciones, restricciones y
    equivalencias de un ramo, tal como los publica Catálogo UC.

    En `requisitos`, '(c)' indica correquisito y 'o' / 'y' combinan alternativas.
    """
    sigla = _code(sigla, "sigla", _SIGLA, "IIC2233")
    req, conn, restr, equiv = _scrape(get_requirements, _CATALOG, sigla)
    if {req, conn, restr, equiv} == {"No tiene"} and not _exists_in_catalog(sigla):
        raise ToolError(f"La sigla {sigla} no existe en Catálogo UC; búscala con `buscar_en_catalogo`.")
    return {"sigla": sigla, "requisitos": req, "relacion": conn,
            "restricciones": restr, "equivalencias": equiv}


@server.tool(title="Obtener programa", annotations=_READ_ONLY)
def obtener_programa(sigla: str) -> str:
    """Programa oficial del ramo (descripción, resultados de aprendizaje, contenidos,
    evaluación y bibliografía) en texto plano, según Catálogo UC."""
    sigla = _code(sigla, "sigla", _SIGLA, "IIC2233")
    program = _HTML_TAG.sub("", _scrape(get_program, _CATALOG, sigla)).strip()
    if not program or program.startswith(_PROGRAM_MISSING):
        raise ToolError(f"Catálogo UC no tiene programa para {sigla}; verifica la sigla con `buscar_en_catalogo`.")
    return program


@server.tool(title="Obtener vacantes por escuela", annotations=_READ_ONLY)
def obtener_vacantes(nrc: str, periodo: Optional[str] = None) -> Dict[str, Any]:
    """Desglose de vacantes de una sección (por escuela / programa / tipo de alumno).

    Para el total de vacantes basta `buscar_secciones`. Este endpoint de la UC suele
    exigir cookies de navegador (opción «Cookies de Buscacursos» o variable BC_COOKIES).
    """
    nrc = _code(nrc, "nrc", _NRC, "10026")
    periodo = _period(periodo)
    quota = _scrape(banner_quota, _LIVE, nrc, periodo)
    return {"nrc": nrc, "periodo": periodo, "vacantes": quota}


def _exists_in_catalog(sigla: str) -> bool:
    return any(c["initials"] == sigla for c in _scrape(catalogo_search, _CATALOG, sigla))


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(prog="buscacursos-mcp", description=__doc__.splitlines()[0])
    parser.add_argument("--http", action="store_true", help="servir por streamable HTTP en vez de stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--allowed-host", action="append", default=[], metavar="HOST",
                        help="Host público aceptado (p. ej. mcp.midominio.cl); repetible")
    args = parser.parse_args(argv)

    # stdout es el canal del protocolo en stdio: todo log va a stderr. En Windows
    # stderr usa la página de códigos local (cp1252): un carácter que no quepa no
    # debe convertirse en un error de logging.
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="backslashreplace")
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if not args.http:
        server.run("stdio")
        return

    security = None
    if args.allowed_host:
        from mcp.server.transport_security import TransportSecuritySettings

        security = TransportSecuritySettings(
            allowed_hosts=args.allowed_host,
            allowed_origins=[f"https://{h}" for h in args.allowed_host],
        )
    server.run("streamable-http", host=args.host, port=args.port, transport_security=security)


if __name__ == "__main__":
    main()
