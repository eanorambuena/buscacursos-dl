"""Secciones de periodos que Buscacursos ya no ofrece, desde la foto incluida en el paquete."""

import json
import threading
from functools import lru_cache
from importlib import resources
from typing import Any, Dict, List, Optional, Tuple

# Lo que trae `data/historico-2021-2024.json.xz` (una prueba verifica que coincida).
PERIODS = ("2024-1", "2023-2", "2023-1", "2022-3", "2022-2", "2022-1", "2021-3", "2021-2", "2021-1")
_FILE = "historico-2021-2024.json.xz"
_COURSE_KEYS = ("name", "credits", "school", "area", "category")
# La foto es el release `universal-5` del proyecto original, publicado el 30 de diciembre de 2023:
# 2023-2 y 2024-1 vienen sin salas y 2024-1 es anterior al inicio de sus clases.
_DATE = "publicada en diciembre de 2023"
_NOTES = {
    "2023-2": "Viene sin salas asignadas.",
    "2024-1": "Es la programación preliminar, anterior al inicio de clases y sin salas: profesores, "
              "horarios y secciones pudieron cambiar.",
}
_load_lock = threading.Lock()


def note(period: str) -> str:
    """De cuándo son los datos de `period` y qué les falta."""
    return " ".join(filter(None, (f"Foto {_DATE}.", _NOTES.get(period))))


def has_quota(courses: Dict[str, Any], period: str) -> bool:
    """Si la foto guarda el desglose de vacantes de alguna de las secciones de `courses`."""
    saved = _periods().get(period, {})
    return any(saved[initials]["sections"][number]["quota"]
               for initials, course in courses.items() for number in course["sections"])


def _periods() -> Dict[str, Dict[str, Dict[str, Any]]]:
    """{periodo: {sigla: curso}}; se descomprime (un par de segundos) al primer uso."""
    # Con candado: `lru_cache` solo no impide que varias llamadas simultáneas carguen a la vez.
    with _load_lock:
        return _load()


_periods.cache_clear = lambda: _load.cache_clear()


@lru_cache(maxsize=1)
def _load() -> Dict[str, Dict[str, Dict[str, Any]]]:
    import lzma  # opcional al compilar Python: sin él solo fallan los periodos guardados

    with (resources.files("bc_scraper") / "data" / _FILE).open("rb") as raw, \
            lzma.open(raw, "rt", encoding="utf-8") as text:
        data = json.load(text)
    periods: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for initials, course in data.items():
        for period, instance in course.get("instances", {}).items():
            if instance.get("sections"):
                periods.setdefault(period, {})[initials] = instance
    return periods


def search(query: str, period: str, nrc: bool, limit: int) -> Tuple[Dict[str, Any], int]:
    """Cursos con sus secciones (hasta `limit`) y el total de secciones que calzan.

    `query` es un NRC o el comienzo de una sigla, como en la búsqueda en vivo.
    """
    courses: Dict[str, Any] = {}
    total = 0
    for initials, course in sorted(_periods().get(period, {}).items()):
        if not nrc and not initials.startswith(query):
            continue
        for number, section in sorted(course["sections"].items(), key=lambda item: int(item[0])):
            if nrc and section["nrc"] != query:
                continue
            total += 1
            if total > limit:
                continue
            if initials not in courses:
                courses[initials] = {**{key: course[key] for key in _COURSE_KEYS}, "sections": {}}
            # Copia: quien reciba la respuesta no debe poder cambiar lo que queda en memoria.
            courses[initials]["sections"][number] = {
                **{key: value for key, value in section.items() if key != "quota"},
                "schedule": {module: list(value) for module, value in section["schedule"].items()},
            }
    return courses, total


def quota(nrc: str, period: str) -> Optional[Dict[str, int]]:
    """Vacantes por escuela guardadas de un NRC; `None` si el NRC no está en la foto."""
    for course in _periods().get(period, {}).values():
        for section in course["sections"].values():
            if section["nrc"] == nrc:
                return dict(section["quota"])
    return None


def listing() -> List[Dict[str, Any]]:
    """Los periodos de la foto, con la forma de `listar_periodos`."""
    return [{"periodo": period, "nombre": f"{period} (foto guardada)", "actual": False, "guardado": True}
            for period in PERIODS]
