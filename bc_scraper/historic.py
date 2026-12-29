"""Secciones de semestres pasados, desde las fotos incluidas en el paquete."""

import json
import threading
from functools import lru_cache
from importlib import resources
from typing import Any, Dict, List, Optional, Tuple

# Lo que traen los archivos de `data/` (una prueba verifica que coincida): los de 2021 a 2024
# vienen juntos en `_FILE`; el resto, uno por periodo en `periodos/`.
_TOGETHER = ("2024-1", "2023-2", "2023-1", "2022-3", "2022-2", "2022-1", "2021-3", "2021-2", "2021-1")
PERIODS = ("2027-1", "2026-2", "2026-1", "2025-3", "2025-2", "2025-1", *_TOGETHER, "2020-2", "2020-1")
# Semestres que Buscacursos puede seguir ofreciendo: primero se le pregunta a la UC.
LIVE_FIRST = tuple(period for period in PERIODS if period >= "2025")
_FILE = "historico-2021-2024.json.xz"
# El archivo de 2021-2024 es copia sin cambios: estos textos vienen con las palabras rotadas.
_SHUFFLED = {"Docente Dirección": "Dirección Docente", "Fijar Por": "Por Fijar",
             "Profesores) (Sin": "(Sin Profesores)"}
_COURSE_KEYS = ("name", "credits", "school", "area", "category")
# La foto es el release `universal-5` del proyecto original, publicado el 30 de diciembre de 2023:
# 2023-2 y 2024-1 vienen sin salas y 2024-1 es anterior al inicio de sus clases.
_DATE = "publicada en diciembre de 2023"
_NOTES = {
    "2023-2": "Viene sin salas asignadas y es incompleta: faltan secciones en algunas siglas "
              "(p. ej. RII, DER, DNO).",
    "2024-1": "Es la programación preliminar, anterior al inicio de clases y sin salas: profesores, "
              "horarios y secciones pudieron cambiar.",
}
# Los periodos sueltos vienen de otros proyectos; `data/README.md` dice de cuáles.
_CUPOSMART = "Foto del proyecto CupoSmart, sin fecha registrada."
_DECEMBER = ("Foto de diciembre de 2026. No indica si un curso es en inglés o retirable, "
             "ni trae el desglose de vacantes por escuela.")
_MARCH = "Foto de marzo de 2026."
_COMMUNITY = "Foto recopilada por la comunidad en diciembre de 2026."
_OWN_NOTES = {
    "2027-1": (f"{_COMMUNITY} No trae formato, curso en inglés, desglose de vacantes, "
               "área ni categoría."),
    "2026-2": f"{_COMMUNITY} No trae desglose de vacantes por escuela, área ni categoría.",
    "2026-1": _MARCH,
    "2025-3": f"{_DECEMBER} No trae categoría.",
    "2025-2": _MARCH,
    "2025-1": f"{_DECEMBER} Está incompleta: faltan ramos o secciones de algunas unidades "
              "(p. ej. MUC, FIM, ADU). No trae categoría.",
    "2020-2": _CUPOSMART,
    "2020-1": _CUPOSMART,
}
_load_lock = threading.Lock()


def note(period: str) -> str:
    """De cuándo son los datos de `period` y qué les falta."""
    if period in _OWN_NOTES:
        text = _OWN_NOTES[period]
    else:
        text = " ".join(filter(None, (f"Foto {_DATE}.", _NOTES.get(period))))
    if period < "2023-2":
        text += " Ojo: las horas de los módulos de entonces pueden no coincidir con las actuales."
    return text


def has_quota(courses: Dict[str, Any], period: str) -> bool:
    """Si la foto guarda el desglose de vacantes de alguna de las secciones de `courses`."""
    saved = _period_data(period)
    return any(saved[initials]["sections"][number]["quota"]
               for initials, course in courses.items() for number in course["sections"])


def _period_data(period: str) -> Dict[str, Dict[str, Any]]:
    """{sigla: curso} de un periodo de `PERIODS`; vacío si no hay foto de él."""
    if period in _TOGETHER:
        return _periods().get(period, {})
    if period not in PERIODS:
        return {}
    with _load_lock:
        return _load_period(period)


def cache_clear() -> None:
    """Olvida lo cargado (para las pruebas)."""
    _load.cache_clear()
    _load_period.cache_clear()


def _periods() -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Los periodos de `_FILE`; se descomprime (un par de segundos) al primer uso."""
    # Con candado: `lru_cache` solo no impide que varias llamadas simultáneas carguen a la vez.
    with _load_lock:
        return _load()


def _read(*path: str) -> Dict[str, Any]:
    import lzma  # opcional al compilar Python: sin él solo fallan los periodos guardados

    file = resources.files("bc_scraper") / "data"
    for part in path:
        file = file / part
    with file.open("rb") as raw, lzma.open(raw, "rt", encoding="utf-8") as text:
        return json.load(text)


@lru_cache(maxsize=3)  # pocos: cada periodo cargado ocupa decenas de MB
def _load_period(period: str) -> Dict[str, Dict[str, Any]]:
    return {initials: course["instances"][period]
            for initials, course in _read("periodos", f"{period}.json.xz").items()
            if course.get("instances", {}).get(period, {}).get("sections")}


@lru_cache(maxsize=1)
def _load() -> Dict[str, Dict[str, Dict[str, Any]]]:
    data = _read(_FILE)
    periods: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for initials, course in data.items():
        for period, instance in course.get("instances", {}).items():
            if instance.get("sections"):
                for section in instance["sections"].values():
                    for wrong, right in _SHUFFLED.items():
                        section["teachers"] = section["teachers"].replace(wrong, right)
                periods.setdefault(period, {})[initials] = instance
    return periods


def search(query: str, period: str, nrc: bool, limit: int) -> Tuple[Dict[str, Any], int]:
    """Cursos con sus secciones (hasta `limit`) y el total de secciones que calzan.

    `query` es un NRC o el comienzo de una sigla, como en la búsqueda en vivo.
    """
    courses: Dict[str, Any] = {}
    total = 0
    for initials, course in sorted(_period_data(period).items()):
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
    for course in _period_data(period).values():
        for section in course["sections"].values():
            if section["nrc"] == nrc:
                return dict(section["quota"])
    return None


def listing() -> List[Dict[str, Any]]:
    """Los periodos de la foto, con la forma de `listar_periodos`."""
    return [{"periodo": period, "nombre": f"{period} (foto guardada)", "actual": False, "guardado": True}
            for period in PERIODS]
