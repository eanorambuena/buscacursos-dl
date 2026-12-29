"""Servidor MCP de buscacursos-dl: expone Buscacursos y Catálogo UC como herramientas para Claude.

Es un adaptador más (igual que `main.py` es el adaptador de línea de comandos):
no contiene lógica de scraping, solo traduce llamadas MCP a los scrapers de
`bc_scraper.scraper` y a los constructores de `bc_scraper.actions.collect`.

Uso:
    buscacursos-mcp                      # stdio (Claude Code / Claude Desktop)
    buscacursos-mcp --http --port 8000   # streamable HTTP (conector remoto)

Variables de entorno:
    BC_COOKIES  opcional: cookies de un navegador que pasó la verificación anti-bots de
                Buscacursos. Sin ellas, si Buscacursos la pide, el error le indica a Claude
                qué página abrir en el navegador del usuario.
"""

import argparse
import inspect
import logging
import os
import re
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, TypeVar

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import __version__, historic, recetas, updater
from .actions import refresh_catalogo
from .actions.collect import build_course, build_section
from .catalog_cache import ANSWER_CHARS, CatalogCache, like_literal, limit_sqlite_memory, sin_tildes, too_slow
from .scraper.banner import banner_quota, quota_url
from .scraper.programs import clean_program, get_program
from .scraper.request import BotChallengeError, CutPageError
from .scraper.requirements import get_requirements
from .scraper.search import bc_periods, bc_search, search_url
from .scraper.search_catalogo import catalogo_search

log = logging.getLogger("scraper")

T = TypeVar("T")

# Pocos reintentos y timeout corto: un cliente MCP espera segundos, no los minutos
# de un scrape masivo. Ante la verificación anti-bots o una página cortada o de error, un error
# explicativo en vez de datos vacíos. De Buscacursos solo se detecta la página cortada en las
# secciones, y si trae menos de 1000 caracteres: no se sabe cómo termina una entera.
_FAST = {"tries": 2, "timeout": 15, "raise-on-challenge": True, "raise-on-bad-page": True}
# Catálogo UC (catálogo, requisitos, programas): siempre se vuelve a leer, porque lo que
# se guarda es el caché del catálogo (`catalog_cache`), no las páginas. Sin cookies: son de
# Buscacursos y Catálogo no las necesita.
_CATALOG = {**_FAST, "disable-cache": True}
# Revalidar un ramo mientras el usuario espera la respuesta: un intento de ~10 s (dos si la página llega cortada).
_REVALIDATE = {**_CATALOG, "tries": 1, "timeout": 10}
_TODO_SEARCHES = 1700  # búsquedas para descubrir todo el catálogo partiendo por A-Z (medido sobre el seed)


def _cookies(raw: Optional[str]) -> Optional[str]:
    """BC_COOKIES sin espacios en los extremos; vacía, solo espacios o el marcador sin
    reemplazar de la opción de la extensión (`${user_config.bc_cookies}`) es sin cookies."""
    raw = (raw or "").strip()
    return None if not raw or raw.startswith("${") else raw


# Buscacursos (secciones, vacantes, periodos): sin caché, con las cookies del usuario.
_LIVE = {**_FAST, "cookies": _cookies(os.environ.get("BC_COOKIES")), "disable-cache": True}


def _strict() -> Dict[str, Any]:
    """`_LIVE` para Buscacursos, donde una página de error (4xx) se leería como "sin secciones"."""
    return {**_LIVE, "raise-on-client-error": True}

_MAX_RESULTS = 200
# Hay siglas con guion bajo, como UC_0001 (Actividades Universitarias). Es seguro en la URL.
_SIGLA = re.compile(r"[A-Z0-9][A-Z0-9_]{0,9}")
_NRC = re.compile(r"\d{1,6}")
_PERIODO = re.compile(r"\d{4}-[1-3]")
# Hasta cuántos ramos se revalidan dentro de la misma llamada (~10 s); más, en segundo plano.
_SYNC_REFRESH = 40
_BUSCACURSOS = "https://buscacursos.uc.cl/"

_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

server = MCPServer(
    "buscacursos-uc",
    version=__version__,
    instructions=(
        "Consulta cursos de la Pontificia Universidad Católica de Chile (UC). "
        "Buscacursos tiene las secciones dictadas en un periodo (profesores, horario, "
        "sala, vacantes); Catálogo UC tiene todos los ramos, vigentes o no, con sus "
        "requisitos y programas. Las siglas tienen la forma IIC2233 (algunas llevan guion bajo, como "
        "UC_0001) y los periodos "
        "AAAA-S (1 = primer semestre, 2 = segundo, 3 = TAV). Si no sabes el periodo, "
        "omítelo y se usará el actual; usa `listar_periodos` para ver los disponibles. "
        "Desde 2020-1 hay además fotos guardadas de las secciones (sin 2020-3, 2023-3, 2024-2, 2024-3 ni 2026-3), "
        "para los periodos que Buscacursos ya no ofrece o si no responde: pide `periodo` en "
        "`buscar_secciones` u `obtener_vacantes` y mira el `aviso`. "
        "Los horarios vienen como {dia+modulo: [tipo, sala]}, p. ej. 'l3' = lunes "
        "módulo 3 (l, m, w, j, v, s). "
        "Hay un caché local con todos los ramos del Catálogo, sus requisitos y sus programas: para "
        "preguntas sobre muchos ramos (p. ej. qué ramos piden MAT1610, ramos de 10 créditos de una "
        "escuela, qué programas mencionan aprendizaje automático) "
        "usa `consultar_catalogo`, que responde al instante desde el caché, y dile al usuario de "
        "qué fecha son esos datos. Ofrece `actualizar_catalogo` solo si el usuario quiere datos "
        "más recientes, diciéndole cuánto tardará. Para un ramo puntual, `obtener_requisitos` y "
        "`obtener_programa` ya consultan el Catálogo en vivo y actualizan el caché. "
        "Si ninguna herramienta responde la pregunta, escribe una receta: un script Python que use "
        "buscacursos-dl (ver `ejecutar_receta`); revisa antes `listar_recetas` por si ya existe una. "
        "Si Buscacursos pide su verificación anti-bots, el error dice qué página abrir: ábrela con el "
        "navegador que tengas (Claude in Chrome o el navegador integrado de Claude) y lee los datos "
        "ahí; si no tienes navegador, dale el enlace al usuario. No le pidas cookies."
    ),
)


def _scrape(fn: Callable[..., T], cfg: dict, *args: Any, page: str = _BUSCACURSOS,
            what: str = "los datos", user_page: Optional[str] = None) -> T:
    """Llama a un scraper y convierte sus fallas en errores que el modelo pueda corregir.

    Si Buscacursos pide su verificación anti-bots, el error le dice al modelo qué página (`page`)
    abrir en el navegador del usuario, que sí la pasa, y qué leer en ella (`what`). Sin navegador,
    le da al usuario `user_page` (por omisión `page`): una página que una persona sepa leer.
    """
    try:
        return fn(cfg, *args)
    except BotChallengeError as err:
        # Catálogo casi nunca la pide, y requisitos y programas tienen caché de respaldo:
        # basta con reintentar.
        if any(cfg is c for c in (_CATALOG, _REVALIDATE)):
            raise ToolError(
                "Catálogo UC bloqueó la consulta con su verificación anti-bots. "
                "Reintenta en unos minutos."
            ) from err
        stale = (" Las cookies configuradas (opción «Cookies de Buscacursos» o BC_COOKIES) no "
                 "bastaron: puede que hayan vencido o que la UC no las acepte. Para seguir no hace "
                 "falta tocarlas. Si fallan todas las herramientas de Buscacursos, y no solo las "
                 "vacantes, el usuario puede probar sin ellas: borrarlas de donde las configuró y "
                 "reiniciar Claude (o el servidor, si corre aparte)."
                 if cfg.get("cookies") else "")
        raise ToolError(
            "Buscacursos le pidió su verificación anti-bots a este computador y no entregó los "
            f"datos. Abre {page} con el navegador que tengas (Claude in Chrome o el navegador "
            f"integrado de Claude) y lee ahí {what}. Si la página muestra la verificación, pídele "
            "al usuario que la complete en esa pestaña y vuelve a leerla. Esta consulta seguirá "
            "bloqueada aunque el usuario pase la verificación: no la reintentes. Las otras "
            "herramientas de Buscacursos pueden seguir funcionando; si alguna da este mismo error, "
            f"usa el navegador también para ella. Si no tienes navegador, dale {user_page or page} "
            "al usuario, explícale qué buscar ahí (lo mismo que leerías tú) y pídele que te copie "
            f"lo que ve.{stale}"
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


def _current_period(what: str = "el periodo actual (el semestre elegido en el buscador)") -> str:
    periods = _scrape(bc_periods, _strict(), what=what)
    current = next((p for p in periods if p["actual"]), periods[0] if periods else None)
    if not current:
        raise ToolError("Buscacursos no informó periodos; indica `periodo` explícitamente (p. ej. 2026-1).")
    return current["periodo"]


def _period(periodo: Optional[str], what: str) -> str:
    """El periodo indicado o, si no hay, el actual; `what` es lo que habría que leer en el navegador."""
    if periodo is None or not periodo.strip():
        return _current_period(what)
    return _code(periodo, "periodo", _PERIODO, "2026-1")


@server.tool(title="Listar periodos", annotations=_READ_ONLY)
def listar_periodos() -> List[Dict[str, Any]]:
    """Periodos académicos consultables: los recientes, que ofrece Buscacursos, y los antiguos guardados.

    `actual` marca el periodo que Buscacursos muestra por defecto. Los que tienen `guardado`
    vienen de una foto incluida en la extensión, no de Buscacursos.
    """
    saved = f"Sin consultar a la UC hay secciones guardadas de {', '.join(historic.PERIODS)}."
    try:
        live = _scrape(bc_periods, _strict(), what="los periodos del selector de semestre (el elegido es el actual)")
    except ToolError as err:
        raise ToolError(f"{err} {saved}") from err
    if not live:
        raise ToolError(f"Buscacursos respondió sin la lista de periodos. Reintenta en unos minutos. {saved}")
    offered = {p["periodo"] for p in live}
    return live + [p for p in historic.listing() if p["periodo"] not in offered]


class _RetiredPeriod(ToolError):
    """El periodo pedido no está entre los de Buscacursos."""

    def __init__(self, periodo: str, when: str, detail: str):
        self.summary = f"Buscacursos {when} ofrece {periodo}."
        super().__init__(f"Buscacursos {when} ofrece el periodo {periodo}. {detail}")


def _old_period(periodo: str, valid: List[str]) -> ToolError:
    when = "todavía no" if valid and periodo > max(valid) else "ya no"  # AAAA-S se ordena como texto
    return _RetiredPeriod(periodo, when, f"Periodos disponibles: {', '.join(valid)}. "
                          f"Además hay secciones guardadas de {', '.join(historic.PERIODS)}.")


_BROWSER = "el navegador que tengas (Claude in Chrome o el navegador integrado de Claude)"


def _saved_sections(query: str, periodo: str, by_nrc: bool, limite: int, why: str = "") -> Dict[str, Any]:
    """`buscar_secciones` desde la foto guardada, sin consultar a la UC. `why` se agrega al aviso."""
    courses, total = historic.search(query, periodo, by_nrc, limite)
    aviso = (f"Datos de {periodo} desde una foto guardada en la extensión, no de Buscacursos en vivo. "
             f"{historic.note(periodo)} No registra cuántas vacantes quedaron disponibles.")
    if historic.has_quota(courses, periodo):
        aviso += " `obtener_vacantes` da el desglose por escuela de las secciones que lo tienen."
    if not total:
        hint = (f"el NRC {query}; los NRC cambian entre semestres: busca por sigla" if by_nrc
                else f"la sigla {query}; verifica la sigla con `buscar_en_catalogo`")
        aviso = f"La foto guardada de {periodo} no tiene secciones para {hint}. {historic.note(periodo)}"
    return {"periodo": periodo, "total_secciones": total, "truncado": total > limite, "cursos": courses,
            "aviso": " ".join(filter(None, (aviso, why)))}


class _Unconfirmed(Exception):
    """La UC respondió sin secciones, pero no se pudo confirmar que todavía ofrezca el periodo."""

    def __init__(self, result: Dict[str, Any]):
        super().__init__(result["aviso"])
        self.result = result


def _recent_sections(query: str, periodo: str, by_nrc: bool, limite: int, explicit: bool) -> Dict[str, Any]:
    """Un semestre reciente: la UC en vivo y, si no responde o ya no lo ofrece, la foto guardada."""
    try:
        return _live_sections(query, periodo, by_nrc, limite, explicit)
    except _Unconfirmed as err:
        try:
            saved = _saved_sections(
                query, periodo, by_nrc, limite,
                f"La UC respondió sin secciones, pero no se pudo confirmar que todavía ofrezca {periodo}.")
        except ImportError:  # Python sin lzma: no hay fotos
            return err.result
        return saved if saved["total_secciones"] else err.result
    except _RetiredPeriod as err:
        try:
            return _saved_sections(query, periodo, by_nrc, limite, err.summary)
        except ImportError:  # Python sin lzma: no hay fotos
            raise err from None
    except ToolError as err:
        page = search_url(query, periodo, by_nrc)
        try:
            saved = _saved_sections(
                query, periodo, by_nrc, limite,
                "Ahora no se pudo consultar a la UC, así que pueden estar desactualizados: para los datos "
                f"actuales abre {page} con {_BROWSER}, o dale el enlace al usuario.")
        except ImportError:  # Python sin lzma: no hay fotos, importa el error en vivo
            raise err from None
        if not saved["total_secciones"]:
            raise
        return saved


def _bond(sigla: str) -> Optional[Dict[str, Any]]:
    """Huevo de pascua: BOND007 muestra a simple vista que llegó esta versión."""
    if sigla != "BOND007":
        return None
    origin = ("llegó con la actualización automática" if updater.running_copy()
              else "es el código que vino instalado, no uno bajado por la actualización automática")
    return {"sigla": sigla, "mensaje": f"I'm Bond, James Bond. 🍸 (buscacursos-uc {__version__}: {origin})"}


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
    y `obtener_programa`. De 2020-1 a 2024-1 (sin 2020-3 ni 2023-3) responde desde una foto
    guardada, sin `available_quota`; de 2025-1 a 2027-1 (sin 2024-2, 2024-3 ni 2026-3, que no hay)
    consulta en vivo y usa la foto solo si la UC no responde o ya no ofrece el periodo (lo dice
    el `aviso`). Para buscar por nombre del ramo usa primero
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
    if not by_nrc and (egg := _bond(query)):
        if explicit_period:
            _code(periodo, "periodo", _PERIODO, "2026-1")  # se valida igual, sin consultar a la UC
        return egg
    if explicit_period:
        periodo = periodo.strip()
    else:
        target = f"del NRC {query}" if by_nrc else f"de la sigla {query}"
        periodo = _current_period(f"las secciones {target}: búscalas en el semestre actual")
    if periodo in historic.LIVE_FIRST:
        return _recent_sections(query, periodo, by_nrc, limite, explicit_period)
    if explicit_period and periodo in historic.PERIODS:
        return _saved_sections(query, periodo, by_nrc, limite)
    return _live_sections(query, periodo, by_nrc, limite, explicit_period)


def _live_sections(query: str, periodo: Optional[str], by_nrc: bool, limite: int,
                   explicit: bool) -> Dict[str, Any]:
    """`buscar_secciones` contra Buscacursos; `explicit` si el periodo lo dio quien pregunta."""
    target = f"del NRC {query}" if by_nrc else f"de la sigla {query}"
    periodo = _period(periodo, f"las secciones {target}: búscalas en el semestre actual")
    page = search_url(query, periodo, by_nrc)
    in_other_periods = f"si hay secciones {target} en {periodo} y, si no, en qué periodos (selector de semestre)"
    try:
        found = _scrape(bc_search, _strict(), query, periodo, by_nrc, page=page, what=f"las secciones {target}")
    except ToolError as err:
        # Un periodo antiguo también podría dar una página corta: ahí reintentar no sirve, cambiarlo sí.
        if explicit and isinstance(err.__cause__, CutPageError):
            valid = [p["periodo"] for p in _scrape(bc_periods, _strict(), page=page, what=in_other_periods)]
            if valid and periodo not in valid:
                raise _old_period(periodo, valid) from err
        raise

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
        recent = periodo in historic.LIVE_FIRST
        try:
            valid = ([p["periodo"] for p in _scrape(bc_periods, _strict(), page=page, what=in_other_periods)]
                     if explicit else [periodo])
        except ToolError:
            if not recent:
                raise
            valid = []
        if periodo not in valid and (valid or not recent):
            raise _old_period(periodo, valid)
        result["aviso"] = (f"Sin secciones para '{query}' en {periodo}. El ramo puede no dictarse ese "
                           "periodo; verifica la sigla con `buscar_en_catalogo`.")
        if recent and not valid:
            raise _Unconfirmed(result)
    return result


_cache_instance: Optional[CatalogCache] = None
_cache_lock = threading.Lock()
_refresh_job: Optional[refresh_catalogo.Refresh] = None
_refresh_lock = threading.Lock()


def _cache() -> CatalogCache:
    """El caché del catálogo, cargado la primera vez que se usa (foto del paquete + lo ya actualizado)."""
    global _cache_instance
    with _cache_lock:
        if _cache_instance is None:
            limit_sqlite_memory()
            _cache_instance = CatalogCache()
        return _cache_instance


def _cache_info() -> Dict[str, Any]:
    info = _cache().stats()
    if _refresh_job is not None:
        info["actualizacion"] = _refresh_job.status()
    return info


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
    if len(nombre.strip()) > 200:  # ningún ramo tiene un nombre de más de 100 caracteres
        raise ToolError("`nombre` es demasiado largo (máx. 200 caracteres): usa unas pocas palabras del nombre.")
    if (egg := _bond(sigla)):
        return egg
    limite = _limit(limite)
    try:
        found = _scrape(catalogo_search, _CATALOG, sigla, nombre.strip())
    except ToolError as err:  # sin Catálogo en vivo: lo que haya en el caché, con su fecha
        # Como Catálogo: la sigla puede estar en cualquier parte y el nombre sin tildes.
        # % y _ se buscan tal cual, no como comodines de LIKE (UC_0001 lleva guion bajo).
        where = ("FROM ramos WHERE sigla LIKE ? ESCAPE '\\' "
                 "AND sin_tildes(COALESCE(nombre, '')) LIKE ? ESCAPE '\\'")
        params = (f"%{like_literal(sigla)}%", f"%{like_literal(sin_tildes(nombre.strip()) or '')}%")
        aviso = f"No se pudo leer Catálogo UC; estos resultados vienen del caché. {err}"
        try:
            cached = _cache().query(f"SELECT sigla, nombre, creditos, escuela, nivel, vigente {where} "
                                    "ORDER BY sigla", limite, params, max_chars=ANSWER_CHARS)
        except Exception as late:  # sin ToolError, el cliente MCP solo vería "Error executing tool"
            raise ToolError(f"No se pudo leer Catálogo UC, y el caché tampoco sirvió: {_cache_failure(late)} {err}") from late
        if cached.get("aviso"):
            aviso = f"{aviso} {cached['aviso']}"
        total: Optional[int] = len(cached["filas"])  # sin truncar, ya están todas
        if cached["truncado"]:
            try:
                counted = _cache().query(f"SELECT COUNT(*) {where}", 1, params)
            except Exception as late:
                if too_slow(late) is None:
                    raise ToolError(f"No se pudo leer Catálogo UC, y el caché tampoco sirvió: {_cache_failure(late)} {err}") from late
                counted = {"filas": []}
            total = counted["filas"][0][0] if counted["filas"] else None  # sin filas: se cortó
            if total is None:  # las filas ya están: se devuelven sin el total, con el porqué
                aviso = f"{aviso} No se alcanzó a contar el total. {counted.get('aviso', '')}".rstrip()
        return {"total": total, "truncado": cached["truncado"],
                "ramos": [dict(zip(cached["columnas"], r)) for r in cached["filas"]],
                "fuente": "caché local", "datos": _cache_info(), "aviso": aviso}
    _cache().upsert(refresh_catalogo.metadata(c) for c in found)
    # La descripción y el nombre en inglés quedan en el caché: con hasta 200 ramos alargarían
    # mucho la respuesta (obtener_requisitos los da para un ramo).
    ramos = [{k: v for k, v in c.items() if k not in ("english_name", "description")} for c in found[:limite]]
    return {"total": len(found), "truncado": len(found) > limite, "ramos": ramos}


def _cache_failure(err: BaseException) -> str:
    """Por qué falló una búsqueda en el caché que el modelo no escribió (no hay SQL que acotar)."""
    if too_slow(err) is not None:
        return "la búsqueda pasó del plazo porque el servidor estaba ocupado; intenta de nuevo."
    log.error("falló la búsqueda en el caché", exc_info=err)  # el SDK no guarda el traceback de un ToolError
    return f"{type(err).__name__}: {err}." if str(err) else f"{type(err).__name__}."


def _about(cached: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Nombre en inglés y descripción guardados del ramo (solo los que hay)."""
    return {k: cached[k] for k in ("nombre_ingles", "descripcion") if cached and cached.get(k) is not None}


@server.tool(title="Obtener requisitos", annotations=_READ_ONLY)
def obtener_requisitos(sigla: str) -> Dict[str, Any]:
    """Prerrequisitos, relación entre requisitos y restricciones, restricciones y
    equivalencias de un ramo, leídos en vivo de Catálogo UC (y guardados en el caché).

    En `requisitos`, '(c)' indica correquisito y 'o' / 'y' combinan alternativas.
    Si Catálogo UC no responde, devuelve lo guardado en el caché con su fecha
    (`actualizado`) y un `aviso`. Si el dato cambió respecto del caché, `antes` trae
    lo que había. También trae el nombre en inglés y la descripción del ramo guardados en el
    caché. Para saber qué ramos piden un ramo usa `consultar_catalogo`.
    """
    sigla = _code(sigla, "sigla", _SIGLA, "IIC2233")
    if (egg := _bond(sigla)):
        return egg
    cached = _cache().get(sigla)
    keys = ("requisitos", "relacion", "restricciones", "equivalencias")
    try:
        req, conn, restr, equiv = _scrape(get_requirements, _REVALIDATE, sigla)
    except ToolError as err:
        if not cached or not cached.get("actualizado"):
            raise
        return {"sigla": sigla, "nombre": cached.get("nombre"), **_about(cached), **{k: cached[k] for k in keys},
                "actualizado": cached["actualizado"], "fuente": "caché local",
                "aviso": f"No se pudo leer Catálogo UC; este dato es del {cached['actualizado']}. {err}"}
    if {req, conn, restr, equiv} == {"No tiene"} and not cached and not _exists_in_catalog(sigla):
        raise ToolError(f"La sigla {sigla} no existe en Catálogo UC; búscala con `buscar_en_catalogo`.")
    fresh = {"sigla": sigla, "requisitos": req, "relacion": conn, "restricciones": restr,
             "equivalencias": equiv, "actualizado": refresh_catalogo.today()}
    _cache().upsert([fresh])
    result: Dict[str, Any] = {"sigla": sigla, "nombre": (cached or {}).get("nombre"), **_about(cached),
                              **{k: fresh[k] for k in keys}, "actualizado": fresh["actualizado"],
                              "fuente": "Catálogo UC (en vivo)"}
    if cached and cached.get("actualizado") and any(cached[k] != fresh[k] for k in keys):
        result["antes"] = {**{k: cached[k] for k in keys}, "actualizado": cached["actualizado"]}
    return result


@server.tool(title="Consultar el catálogo (caché)", annotations=_READ_ONLY)
def consultar_catalogo(sql: str, limite: int = 100) -> Dict[str, Any]:
    """Consulta SQL (SQLite, solo SELECT) sobre el caché local con todos los ramos de
    Catálogo UC. Responde al instante y sin consultar a la UC: úsala para preguntas
    sobre muchos ramos, y dile al usuario la fecha de los datos (`datos`).

    Tablas:
    - ramos(sigla, nombre, creditos, escuela, nivel, vigente, requisitos, relacion,
      restricciones, equivalencias, actualizado, nombre_ingles, descripcion). `vigente` es
      1/0; los textos sin requisitos dicen 'No tiene'; `actualizado` es la fecha
      (AAAA-MM-DD) en que se leyeron los requisitos de ese ramo; `descripcion` es la
      descripción breve de Catálogo UC (NULL si Catálogo UC nunca le mostró una; el detalle está en `programas`;
      hasta unos 3.600 caracteres: no la pidas, ni SELECT *, para muchos ramos a la vez).
      Los nombres y las descripciones vienen sin tildes (la ñ sí está): compara con
      sin_tildes(nombre) LIKE '%' || sin_tildes('programación') || '%' (igual con
      descripcion o nombre_ingles).
    - requisitos(sigla, requiere, correquisito): una fila por sigla mencionada en los
      requisitos de `sigla` (correquisito = 1 si lleva '(c)'). Sirve para la pregunta
      inversa, p. ej. qué ramos vigentes piden MAT1610:
      SELECT r.sigla, r.nombre, r.requisitos FROM requisitos q JOIN ramos r USING (sigla)
      WHERE q.requiere = 'MAT1610' AND r.vigente = 1
    - equivalencias(sigla, equivalente): una fila por sigla equivalente.
    - programas(sigla, programa, actualizado): el programa de cada ramo que lo tiene en
      Catálogo UC (unos 5 mil caracteres cada uno), en texto plano, con la fecha en que se
      leyó. Catálogo UC escribe la ñ como '?' y las vocales casi siempre sin tilde (a veces
      con '?' en su lugar): busca con LIKE poniendo '_' en vez de cada ñ o vocal con tilde
      (p. ej. programa LIKE '%dise_o%' o '%an_lisis%'), no con sin_tildes, que no arregla los
      '?' y sobre todos los programas tarda segundos. Pide
      pedazos con substr() o instr(), no el programa entero de muchos ramos: para uno,
      `obtener_programa`.

    Si hay más de `limite` filas (máximo 200) o las filas pasan de 60 mil caracteres en
    JSON, se corta y `truncado` es true (con un `aviso` si fue por tamaño): agrega
    filtros, ORDER BY o un COUNT(*), o pide menos columnas. Si el usuario quiere datos más
    recientes, ofrécele `actualizar_catalogo`.
    """
    try:
        result = _cache().query(sql, _limit(limite), max_chars=ANSWER_CHARS)
    except (RuntimeError, MemoryError) as err:  # el servidor no pudo, no la consulta
        detail = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__  # MemoryError viene sin texto
        raise ToolError(f"No se pudo ejecutar la consulta ({detail}); intenta de nuevo.") from err
    except Exception as err:  # SQL inválido, escritura o consulta muy lenta
        raise ToolError(too_slow(err) or f"Consulta rechazada ({type(err).__name__}: {err}). Solo se aceptan "
                        "SELECT sobre ramos, requisitos, equivalencias y programas, de menos de 5 s.") from err
    return {**result, "datos": _cache_info()}


@server.tool(title="Actualizar el caché del catálogo",
             annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                         idempotent_hint=True, open_world_hint=True))
def actualizar_catalogo(siglas: Optional[List[str]] = None, prefijo: str = "", todo: bool = False,
                        confirmar: bool = False) -> Dict[str, Any]:
    """Vuelve a leer de Catálogo UC los ramos indicados y actualiza el caché local.

    Indica `siglas` (lista), `prefijo` (p. ej. 'IIC': también descubre ramos nuevos) o
    `todo=true` (todo el catálogo, ~43.000 ramos: horas). Sin argumentos, informa el
    estado del caché y de la actualización en curso.
    Hasta 40 `siglas` se actualizan en la misma llamada (unos segundos). Para más, o
    para un prefijo, la primera llamada solo estima cuánto tardará: díselo al usuario y, si acepta, vuelve a
    llamar con `confirmar=true`; corre en segundo plano y su avance aparece en `datos`
    de `consultar_catalogo` o llamando a esta herramienta sin argumentos.
    Úsala solo si el usuario pide datos más recientes que los del caché. No relee los
    programas: `obtener_programa` revalida el de cada ramo que se consulta.
    """
    global _refresh_job
    siglas = [_code(s, "siglas", _SIGLA, "IIC2233") for s in (siglas or []) if s.strip()]
    prefijo = _code(prefijo, "prefijo", _SIGLA, "IIC") if prefijo.strip() else ""
    if prefijo and not prefijo[0].isalpha():  # Catálogo busca la sigla en cualquier parte: '1' trae miles
        raise ToolError("El prefijo debe empezar con letras (p. ej. 'IIC' o 'MAT1').")
    if sum(map(bool, (siglas, prefijo, todo))) > 1:
        raise ToolError("Indica solo una de `siglas`, `prefijo` o `todo`.")
    if not (siglas or prefijo or todo):
        return {"datos": _cache_info()}
    alcance = "todo el catálogo" if todo else (f"prefijo {prefijo}" if prefijo else f"{len(siglas)} ramos")
    with _refresh_lock:  # una actualización a la vez
        if _refresh_job is not None and not _refresh_job.fin:
            return {"aviso": "Ya hay una actualización en curso; espera a que termine.", "datos": _cache_info()}
        job = refresh_catalogo.Refresh(_cache(), _CATALOG, alcance, siglas,
                                       prefijo=None if siglas else prefijo)
        if siglas and job.total <= _SYNC_REFRESH:
            job.cfg = _REVALIDATE  # quien pregunta está esperando: un intento corto por ramo
            _refresh_job = job
    if _refresh_job is job:  # pocos ramos: en esta misma llamada
        return {**job.run().status(), "datos": _cache().stats()}
    if not confirmar:
        minutes = refresh_catalogo.estimate_seconds(job.total, _TODO_SEARCHES if todo else 1) / 60
        return {"requiere_confirmacion": True, "alcance": alcance, "ramos": job.total,
                "minutos_estimados": round(minutes, 1), "datos": _cache().stats(),
                "mensaje": "Pregunta al usuario si quiere esperar ese tiempo (sigue usando el caché "
                           "mientras tanto) y, si acepta, llama de nuevo con confirmar=true."}
    with _refresh_lock:
        if _refresh_job is not None and not _refresh_job.fin:
            return {"aviso": "Ya hay una actualización en curso; espera a que termine.", "datos": _cache_info()}
        _refresh_job = job.start()
    return {"iniciada": True, **job.status()}


_RECETA_TOOLS = ("listar_recetas", "guardar_receta", "ejecutar_receta")
_RECETA_HELPERS = """Lo que una receta puede importar (cfg = {"tries": 2, "timeout": 15, "raise-on-challenge": True,
  "raise-on-bad-page": True}: con las dos últimas, la verificación anti-bots y una página cortada o de
  error lanzan un error en vez de parecer "sin resultados"; de Buscacursos, bc_search solo detecta la
  página de menos de 1000 caracteres, y bc_periods y banner_quota no la revisan):
- from bc_scraper.catalog_cache import CatalogCache: CatalogCache().query(sql, max_filas) ->
  {columnas, filas, truncado, aviso?} (todas las filas hasta max_filas, sin los topes de caracteres y
  de memoria de `consultar_catalogo`; sí con sus otros límites: 5 s por consulta, que lanza
  OperationalError, y desde Python 3.11 64 columnas por fila, que también lo lanza, y 10 MB por valor
  (en bytes: una letra con tilde ocupa 2) y por registro intermedio que SQLite arme según el plan de la
  consulta (p. ej. al ordenar o quitar duplicados; una fila devuelta tal cual no pasa por ese control),
  que cortan la consulta con un `aviso` o hacen que la función que armaría el valor devuelva NULL, como
  printf; leer cada fila pide el GIL, así que con otro hilo de la receta ocupado una consulta de muchas
  filas puede pasar del plazo). Crea la caché una vez
  (cache = CatalogCache(), 1 a 2 s: trae también los programas) y úsala para todo; para muchos
  ramos, una consulta con IN o JOIN en vez de una por ramo. También .get(sigla), .siglas(prefijo),
  .upsert([registros]) (ValueError, sin guardar nada del lote, si uno es inválido, p. ej. con
  `actualizado` que no es una fecha AAAA-MM-DD de mañana o antes), .program(sigla) ->
  {sigla, programa, actualizado} o None, .save_program(sigla, texto), .stats(); mismas tablas
  (programas incluida).
- from bc_scraper.scraper.search_catalogo import catalogo_search: catalogo_search(cfg, sigla, nombre)
  -> [{initials, name, credits, school, level, relevance ('Vigente'/'No Vigente'), english_name?,
  description?}] (máx. 1000).
- from bc_scraper.scraper.requirements import get_requirements: (requisitos, relacion,
  restricciones, equivalencias) = get_requirements(cfg, sigla).
- from bc_scraper.scraper.programs import get_program, clean_program: texto del programa (None si
  Catálogo UC no tiene; ValueError si la página no lo trae, p. ej. una de error: reintenta) =
  clean_program(get_program(cfg, sigla)).
- from bc_scraper.scraper.search import bc_search, bc_periods: bc_periods(cfg) -> periodos;
  bc_search(cfg, sigla_o_prefijo, periodo, nrc=False) -> secciones [{nrc, initials, section, name,
  teachers, campus, credits, total_quota, available_quota, school, format, schedule, ...}];
  from bc_scraper.actions.collect import build_section: build_section(s, {})["schedule"] da el
  horario como {dia+modulo: [tipo, sala]}.
- from bc_scraper.scraper.banner import banner_quota: banner_quota(cfg, nrc, periodo) -> vacantes
  por escuela.
- Las funciones de Buscacursos (bc_search, bc_periods y banner_quota) pueden lanzar
  BotChallengeError si Buscacursos pide su verificación anti-bots (banner_quota es la que más la
  pide): abre la página que nombra el error con el navegador que tengas (Claude in Chrome o el
  navegador integrado de Claude) y lee ahí los datos. La de banner_quota puede verse vacía: usa
  entonces https://buscacursos.uc.cl/?cxml_semestre=AAAA-S&cxml_nrc=NRC y mira ahí el detalle de
  vacantes por escuela del NRC. Sin navegador, dale al usuario esa búsqueda del NRC, no la página
  de banner_quota. Las de Catálogo UC también pueden lanzarlo, rara vez: haz lo que dice el error
  o reintenta más tarde.
- from bc_scraper.actions.refresh_catalogo import requirements, discover: registro de requisitos
  listo para upsert = requirements(cfg, sigla); ramos (sigla, nombre, créditos...) con un prefijo
  = discover(cfg, prefijo), listos para upsert.
- La biblioteca estándar de Python y requests (solo hacia *.uc.cl)."""


@server.tool(title="Listar recetas", annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
def listar_recetas(nombre: str = "") -> Dict[str, Any]:
    """Recetas guardadas en este computador: scripts Python sobre buscacursos-dl que ya
    respondieron preguntas antes. Sin `nombre`, lista nombre y descripción de cada una;
    con `nombre`, devuelve su código. Revísalas antes de escribir una receta nueva."""
    try:
        if nombre.strip():
            return {"nombre": nombre.strip(), "codigo": recetas.read(nombre.strip())}
        return {"carpeta": str(recetas.directory()), "recetas": recetas.listing()}
    except (ValueError, OSError) as err:
        raise ToolError(str(err)) from err


@server.tool(title="Guardar receta",
             annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                         idempotent_hint=True, open_world_hint=False))
def guardar_receta(nombre: str, codigo: str, reemplazar: bool = False) -> Dict[str, Any]:
    """Guarda un script Python como receta para reusarlo con `ejecutar_receta(nombre=...)`.

    `nombre`: minúsculas, dígitos y _ (p. ej. 'ramos_que_piden'). Empieza el código con un
    docstring de una línea que diga qué responde: es la descripción en `listar_recetas`.
    Recibe sus parámetros por sys.argv. Guarda solo recetas que ya funcionaron y que
    sirvan para otras preguntas parecidas. Para cambiar una existente usa `reemplazar=true`.
    """
    try:
        path = recetas.save(nombre.strip(), codigo, replace=reemplazar)
    except SyntaxError as err:
        raise ToolError(f"La receta no compila: {err}") from err
    except (ValueError, OSError) as err:
        raise ToolError(str(err)) from err
    return {"guardada": nombre.strip(), "archivo": str(path), "descripcion": recetas.describe(codigo)}


_EJECUTAR_RECETA_DOC = inspect.cleandoc("""Corre una receta guardada (`nombre`) o código Python suelto (`codigo`) que usa
    buscacursos-dl, y devuelve lo que imprime. Úsala cuando ninguna otra herramienta
    responda la pregunta, p. ej. cruzar datos de varios ramos o periodos.

    Límites: solo puede conectarse a sitios de la UC (*.uc.cl), no puede lanzar otros
    programas y solo escribe en `salidas/` dentro de la carpeta de recetas (su carpeta
    actual: ahí puede dejar archivos, p. ej. un CSV), en la temporal o en el caché del
    catálogo; las recetas guardadas no se pueden cambiar desde una receta. No intentes
    saltarte estos límites ni usar otras fuentes: si algo no se puede hacer con
    buscacursos-dl, díselo al usuario. Imprime solo
    lo necesario (la salida se corta a 20.000 caracteres). `argumentos` llega en sys.argv[1:].
    `segundos`: tiempo máximo (hasta 600). Si sirvió y es reusable, guárdala con
    `guardar_receta`.
    """) + "\n\n" + _RECETA_HELPERS


@server.tool(title="Ejecutar receta", description=_EJECUTAR_RECETA_DOC,
             annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                         idempotent_hint=False, open_world_hint=True))
def ejecutar_receta(nombre: str = "", codigo: str = "", argumentos: Optional[List[str]] = None,
                    segundos: int = 120) -> Dict[str, Any]:
    if bool(nombre.strip()) == bool(codigo.strip()):
        raise ToolError("Indica `nombre` (receta guardada) o `codigo` (script suelto), uno de los dos.")
    before = recetas.cache_stamp()
    try:
        result = recetas.run(name=nombre.strip() or None, code=codigo if codigo.strip() else None,
                             args=argumentos or (), seconds=segundos)
    except SyntaxError as err:
        raise ToolError(f"El código no compila: {err}") from err
    except (ValueError, OSError) as err:
        raise ToolError(str(err)) from err
    if recetas.cache_stamp() != before:  # la receta actualizó el caché: se aplica lo que agregó
        _cache().reload()
    return result


@server.tool(title="Actualizar la extensión",
             annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                         idempotent_hint=True, open_world_hint=True))
def actualizar_extension() -> Dict[str, Any]:
    """Revisa ahora mismo si el repositorio de buscacursos-dl tiene una versión más nueva
    y, si la hay, la descarga y la deja lista. La nueva versión se usa al reiniciar Claude
    (o al reconectar el servidor). Sin esto se revisa sola una vez al día. Úsala cuando el
    usuario pida actualizar buscacursos o pregunte qué versión tiene."""
    if os.environ.get("BC_AUTOUPDATE", "1") == "0":  # el lanzador no usaría lo descargado
        return {"version_en_uso": __version__,
                "mensaje": "La actualización automática está desactivada (BC_AUTOUPDATE=0): "
                           "se usa siempre la versión instalada. Para actualizar, reinstala la "
                           "extensión o el plugin, o quita esa variable."}
    return updater.check(force=True)


@server.tool(title="Obtener programa", annotations=_READ_ONLY)
def obtener_programa(sigla: str) -> Dict[str, Any]:
    """Programa oficial del ramo (descripción, resultados de aprendizaje, contenidos,
    evaluación y bibliografía) en texto plano, leído en vivo de Catálogo UC (y guardado en el caché).

    Si Catálogo UC no responde, o hoy no lo devuelve, entrega el guardado en el caché con su
    fecha (`actualizado`) y un `aviso`. Catálogo UC escribe la ñ como '?' y las vocales casi
    siempre sin tilde. Para buscar entre todos los programas usa `consultar_catalogo`.
    """
    sigla = _code(sigla, "sigla", _SIGLA, "IIC2233")
    if (egg := _bond(sigla)):
        return egg
    cached = _cache().program(sigla)
    try:
        # Con una copia guardada, quien pregunta no espera los reintentos largos.
        program = clean_program(_scrape(get_program, _REVALIDATE if cached else _CATALOG, sigla))
    except (ToolError, ValueError) as err:  # ValueError: una página sin programa (p. ej. de error)
        if not cached:
            raise ToolError(f"{err}; intenta de nuevo en un rato.") if isinstance(err, ValueError) else err
        return {**cached, "fuente": "caché local",
                "aviso": f"No se pudo leer el programa en Catálogo UC; este es del {cached['actualizado']}. {err}"}
    if program is None:
        if not cached:
            raise ToolError(f"Catálogo UC no tiene programa para {sigla}; verifica la sigla con `buscar_en_catalogo`.")
        return {**cached, "fuente": "caché local",
                "aviso": f"Catálogo UC no devolvió programa para {sigla} hoy; este es el guardado del "
                         f"{cached['actualizado']}."}
    fresh = {"sigla": sigla, "programa": program, "actualizado": refresh_catalogo.today()}
    try:
        _cache().save_program(**fresh)
    except ValueError as err:  # más largo de lo que el caché guarda: se entrega igual
        log.warning("%s", err)
    return {**fresh, "fuente": "Catálogo UC (en vivo)"}


@server.tool(title="Obtener vacantes por escuela", annotations=_READ_ONLY)
def obtener_vacantes(nrc: str, periodo: Optional[str] = None) -> Dict[str, Any]:
    """Desglose de vacantes de una sección (por escuela / programa / tipo de alumno).

    Para el total de vacantes basta `buscar_secciones`. Este endpoint de la UC suele pedir su
    verificación anti-bots: el error indica qué página abrir en el navegador.
    De 2020-1 a 2024-1 responde desde la foto guardada, que no siempre tiene el desglose (nunca en
    2020 ni 2021). De 2025 en adelante consulta en vivo y, si la UC no responde, da el desglose
    guardado cuando lo hay (cupos totales, no los que quedan).
    """
    nrc = _code(nrc, "nrc", _NRC, "10026")
    explicit = (periodo or "").strip()
    if explicit in historic.PERIODS and explicit not in historic.LIVE_FIRST:
        periodo = explicit
        saved = historic.quota(nrc, periodo)
        if saved is None:
            raise ToolError(f"La foto guardada de {periodo} no tiene el NRC {nrc}.")
        aviso = f"Desglose de {periodo} desde una foto guardada en la extensión, no de Buscacursos en vivo."
        if not saved:
            aviso = f"La foto guardada de {periodo} no tiene el desglose de vacantes del NRC {nrc}."
        return {"nrc": nrc, "periodo": periodo, "vacantes": saved, "aviso": aviso}
    periodo = _period(periodo, f"las vacantes del NRC {nrc}: búscalo en el semestre actual y abre "
                               "sus vacantes")
    search = search_url(nrc, periodo, nrc=True)
    try:
        quota = _scrape(banner_quota, _LIVE, nrc, periodo, page=quota_url(nrc, periodo), user_page=search,
                        what=f"las vacantes por escuela del NRC {nrc} (si sale vacía, abre {search} "
                             "y mira ahí el detalle de vacantes por escuela del NRC)")
    except ToolError:
        saved = _saved_quota(nrc, periodo, search, "Ahora no se pudo consultar a la UC.")
        if not saved:
            raise
        return saved
    if not quota:
        why = "La UC respondió sin desglose de vacantes."
        return _saved_quota(nrc, periodo, search, why) or {
            "nrc": nrc, "periodo": periodo, "vacantes": quota,
            "aviso": f"La UC respondió sin desglose de vacantes para el NRC {nrc}: compruébalo en {search} "
                     f"con {_BROWSER}, o dale el enlace al usuario."}
    return {"nrc": nrc, "periodo": periodo, "vacantes": quota}


def _saved_quota(nrc: str, periodo: str, search: str, why: str) -> Optional[Dict[str, Any]]:
    """Los cupos totales guardados de un semestre reciente, si los hay."""
    try:
        saved = historic.quota(nrc, periodo) if periodo in historic.LIVE_FIRST else None
    except ImportError:  # Python sin lzma: no hay fotos
        return None
    if not saved:
        return None
    return {"nrc": nrc, "periodo": periodo, "vacantes": saved,
            "aviso": f"{why} Estos son los cupos totales por escuela de una foto guardada, no las que "
                     f"quedan. {historic.note(periodo)} Para las vacantes actuales abre {search} con "
                     f"{_BROWSER}, o dale el enlace al usuario."}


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

    # Por HTTP el servidor atiende a otros: no corre código ajeno en esta máquina ni
    # deja que cualquiera lance horas de consultas a la UC.
    for name in (*_RECETA_TOOLS, "actualizar_extension", "actualizar_catalogo"):
        server.remove_tool(name)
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
