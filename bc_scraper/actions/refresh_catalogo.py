"""Casos de uso que revalidan el caché del catálogo contra Catálogo UC."""
import datetime
import logging
import string
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional

from ..catalog_cache import CatalogCache
from ..scraper.requirements import get_requirements
from ..scraper.search_catalogo import catalogo_search

log = logging.getLogger("scraper")

CATALOGO_LIMIT = 1000  # Catálogo UC no devuelve más resultados por búsqueda
_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
WORKERS = 6
RAMOS_POR_SEGUNDO = 4.0  # medido con WORKERS hilos; sirve para estimar
_TEXTS = ("requisitos", "relacion", "restricciones", "equivalencias")


def today() -> str:
    return datetime.date.today().isoformat()


def metadata(course: Dict[str, Any]) -> Dict[str, Any]:
    """Un resultado de `catalogo_search` en el formato del caché (sin `nombre_ingles` ni
    `descripcion` si Catálogo UC no los trae: así no borra los que ya estén guardados)."""
    extra = {new: course[old] for old, new in (("english_name", "nombre_ingles"), ("description", "descripcion"))
             if old in course}
    return {"sigla": course["initials"], "nombre": course["name"], "creditos": course["credits"],
            "escuela": course["school"], "nivel": course.get("level"),
            "vigente": int(course["relevance"] == "Vigente"), **extra}


def requirements(cfg: dict, sigla: str) -> Dict[str, Any]:
    req, conn, restr, equiv = get_requirements(cfg, sigla)
    return {"sigla": sigla, "requisitos": req, "relacion": conn, "restricciones": restr,
            "equivalencias": equiv, "actualizado": today()}


def discover(cfg: dict, prefijo: str, failed: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Todos los ramos cuya sigla empieza por `prefijo`, partiendo la búsqueda si llega al tope.

    Las siglas empiezan con letras: sin prefijo se parte por A-Z (Catálogo busca en cualquier
    parte de la sigla, así que '1' traería miles de búsquedas). Si se da `failed`, una búsqueda
    que falla se anota ahí y el resto sigue; si no, la falla se propaga.
    """
    if not prefijo:
        return [c for ch in string.ascii_uppercase for c in discover(cfg, ch, failed)]
    try:
        found = catalogo_search(cfg, prefijo)
    except Exception:
        if failed is None:
            raise
        log.warning("falló la búsqueda de %s en Catálogo UC", prefijo, exc_info=True)
        failed.append(prefijo)
        return []
    if len(found) < CATALOGO_LIMIT or len(prefijo) >= 8:
        return [metadata(c) for c in found if c["initials"].startswith(prefijo)]
    out: List[Dict[str, Any]] = []
    for ch in _ALPHABET:
        out.extend(discover(cfg, prefijo + ch, failed))
    return out


class Refresh:
    """Revalida un conjunto de ramos (en este hilo o en uno de fondo) y lleva la cuenta."""

    def __init__(self, cache: CatalogCache, cfg: dict, alcance: str,
                 siglas: Iterable[str] = (), prefijo: Optional[str] = None):
        self.cache, self.cfg, self.alcance = cache, cfg, alcance
        self.siglas, self.prefijo = list(siglas), prefijo
        self.total = len(self.siglas) or len(cache.siglas(prefijo or ""))
        self.hechos = 0
        self.fallidos: List[str] = []
        self.cambiados: List[str] = []
        self.nuevos = 0
        self.busquedas_fallidas: List[str] = []
        self.inicio = datetime.datetime.now()
        self.fin: Optional[datetime.datetime] = None
        self.error: Optional[str] = None
        self._lock = threading.Lock()

    def run(self) -> "Refresh":
        try:
            siglas = self.siglas
            if self.prefijo is not None:  # también descubre ramos nuevos y relee nombre, créditos y vigencia
                known = set(self.cache.siglas(self.prefijo))
                found = discover(self.cfg, self.prefijo, self.busquedas_fallidas)
                self.cache.upsert(found)
                self.nuevos = len({c["sigla"] for c in found} - known)
                siglas = sorted(known | {c["sigla"] for c in found})
                self.total = len(siglas)
            with ThreadPoolExecutor(WORKERS) as pool:
                list(pool.map(self._one, siglas))
        except Exception as err:
            log.exception("falló la actualización de %s", self.alcance)
            self.error = f"{type(err).__name__}: {err}"
        self.fin = datetime.datetime.now()
        return self

    def start(self) -> "Refresh":
        threading.Thread(target=self.run, name="actualizar-catalogo", daemon=True).start()
        return self

    def _one(self, sigla: str) -> None:
        err_sigla: Optional[str] = None
        try:
            record = requirements(self.cfg, sigla)
            if self.cache.get(sigla) is None and all(record[k] == "No tiene" for k in _TEXTS):
                raise LookupError("no está en Catálogo UC")  # sigla inventada: no se guarda un ramo vacío
            changed = self.cache.upsert([record])
        except Exception as err:  # una sigla que falla no detiene al resto
            log.warning("no se pudo actualizar %s: %s", sigla, err)
            changed, err_sigla = [], sigla
        with self._lock:
            self.hechos += 1
            self.cambiados += changed
            if err_sigla:
                self.fallidos.append(err_sigla)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            out: Dict[str, Any] = {
                "alcance": self.alcance, "estado": "terminada" if self.fin else "en curso",
                "ramos_revisados": self.hechos, "ramos_totales": self.total,
                "ramos_con_cambios": sorted(self.cambiados)[:100], "ramos_nuevos": self.nuevos,
                "fallidos": sorted(self.fallidos)[:100], "inicio": self.inicio.isoformat(timespec="seconds"),
            }
        if self.fin:
            out["fin"] = self.fin.isoformat(timespec="seconds")
        else:
            out["minutos_restantes"] = round(estimate_seconds(self.total - self.hechos) / 60, 1)
        if self.busquedas_fallidas:  # sus ramos ya conocidos sí se revalidaron
            out["busquedas_fallidas"] = self.busquedas_fallidas[:100]
        if self.error:
            out["error"] = self.error
        return out


def estimate_seconds(ramos: int, discovery_searches: int = 0) -> float:
    return ramos / RAMOS_POR_SEGUNDO + discovery_searches * 1.5
