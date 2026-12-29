"""Guarda en un archivo las secciones de los periodos que Buscacursos ofrece hoy.

Buscacursos deja de mostrar los periodos antiguos: esto se corre antes de que desaparezcan,
desde un computador al que Buscacursos le responda. No baja vacantes, programas ni
requisitos. Si la UC pide su verificación anti-bots, se detiene: no la intenta pasar.

    buscacursos-respaldar              # todos los periodos vigentes
    buscacursos-respaldar 2026-1       # solo ese
"""

import argparse
import contextlib
import io
import json
import lzma
import os
import sys
from typing import List, Optional

from .actions.collect import CollectCourses
from .scraper.request import BotChallengeError
from .scraper.search import bc_periods

_INSTANCE_KEYS = ("name", "credits", "school", "area", "category", "sections")


def _config() -> dict:
    return {"tries": 5, "timeout": 30, "raise-on-challenge": True, "raise-on-bad-page": True,
            "raise-on-client-error": True,
            "disable-cache": True, "cookies": os.environ.get("BC_COOKIES", "").strip() or None}


def _load(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with lzma.open(path, "rt", encoding="utf-8") as file:
        return json.load(file)


def _save(path: str, data: dict) -> None:
    partial = path + ".tmp"
    with lzma.open(partial, "wt", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    os.replace(partial, path)  # nunca queda un archivo a medias


def _collect(period: str, cfg: dict) -> CollectCourses:
    collector = CollectCourses()
    with contextlib.redirect_stdout(io.StringIO()):  # el recolector imprime cada sección
        collector.collect(period, cfg)
    return collector


def _add(data: dict, period: str, courses: dict, merge: bool) -> None:
    """Con `merge` (descarga incompleta) conserva las secciones guardadas que no volvieron."""
    for initials, course in courses.items():
        saved = data.setdefault(initials, {**{k: v for k, v in course.items() if k != "sections"},
                                           "instances": {}})
        instance = {key: course[key] for key in _INSTANCE_KEYS}
        if merge and period in saved["instances"]:
            # Las claves del archivo son texto: se comparan como texto.
            instance["sections"] = {**saved["instances"][period]["sections"],
                                    **{str(number): section
                                       for number, section in instance["sections"].items()}}
        saved["instances"][period] = instance


def _kept(path: str) -> str:
    saved = f"Lo terminado quedó en {path}" if os.path.exists(path) else "No alcancé a guardar nada"
    return f"{saved}; repite más tarde con los periodos que falten."


def _missing(period: str, collector: CollectCourses) -> Optional[str]:
    parts = []
    if collector.failed:
        parts.append(f"no pude leer {', '.join(collector.failed)}")
    if collector.cut:
        parts.append(f"Buscacursos cortó los resultados de {', '.join(collector.cut)}")
    return f"{period} quedó incompleto: {'; '.join(parts)}." if parts else None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="buscacursos-respaldar", description=__doc__.split("\n")[0])
    parser.add_argument("periodos", nargs="*", help="p. ej. 2026-1; sin ninguno, todos los vigentes")
    parser.add_argument("--salida", default="respaldo-buscacursos.json.xz", help="archivo a escribir")
    args = parser.parse_args(argv)
    cfg = _config()
    try:
        periods = args.periodos or [p["periodo"] for p in bc_periods(cfg)]
        if not periods:
            print("Buscacursos no entregó ningún periodo; intenta más tarde.", file=sys.stderr)
            return 1
        # Antes de descargar: que una carpeta que falta no haga perder el trabajo.
        os.makedirs(os.path.dirname(os.path.abspath(args.salida)), exist_ok=True)
        data = _load(args.salida)
        empty, incomplete = [], []
        for period in periods:
            print(f"Guardando {period} (toma varios minutos)...", file=sys.stderr, flush=True)
            collector = _collect(period, cfg)
            courses = collector.courses
            sections = sum(len(course["sections"]) for course in courses.values())
            if not sections:
                empty.append(period)
                continue
            missing = _missing(period, collector)
            if missing:
                incomplete.append(missing)
            _add(data, period, courses, merge=bool(missing))
            _save(args.salida, data)
            print(f"  {period}: {len(courses)} ramos, {sections} secciones.", file=sys.stderr)
    except BotChallengeError:
        print(f"La UC pidió su verificación anti-bots y me detuve. {_kept(args.salida)}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"Me detuve: {error}\n{_kept(args.salida)}", file=sys.stderr)
        return 1
    for missing in incomplete:
        print(missing, file=sys.stderr)
    if empty:
        print(f"Sin secciones (no se guardaron): {', '.join(empty)}.", file=sys.stderr)
    if empty or incomplete:
        return 1
    print(f"Listo: {os.path.abspath(args.salida)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
