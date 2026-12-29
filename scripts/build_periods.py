"""Convierte fuentes de terceros en las fotos `bc_scraper/data/periodos/<periodo>.json.xz`.

Las fuentes, sus commits y SHA-256 están en `bc_scraper/data/README.md`. Solo lee datos:
no descarga ni ejecuta nada de ellas.

    python -I scripts/build_periods.py --cuposmart sections.csv --jjsm 20252_20261.zip \
        --horario 202520.json 202524.json --keid 2026-2.json 2027-1.json
"""
import argparse
import csv
import gzip
import html
import io
import json
import lzma
import zipfile
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "bc_scraper" / "data"
# Las fuentes traen estos textos con las palabras rotadas: el parser de Buscacursos pasaba de
# "Apellido Nombre" a "Nombre Apellido" y algunas versiones rotaban también estos.
_SHUFFLED = {"Docente Dirección": "Dirección Docente", "Fijar Por": "Por Fijar",
             "Profesores) (Sin": "(Sin Profesores)"}
_DAYS = "lmwjvs"
# (módulo, inicio, término) en minutos desde medianoche.
_MODULES = [(n, h * 60 + m, h * 60 + m + 70) for n, (h, m) in enumerate(
    [(8, 20), (9, 40), (11, 0), (12, 20), (14, 50), (16, 10), (17, 30), (18, 50), (20, 10)], 1)]
_TERMS = {"0": "1", "2": "2", "4": "3"}


def unshuffle(text):
    for wrong, right in _SHUFFLED.items():
        text = text.replace(wrong, right)
    return text


def name_first(teachers):
    """Como `bc_scraper.scraper.search`: "Apellido Nombre" pasa a "Nombre Apellido"."""
    names = [name.strip() for name in teachers.split(",")]
    return ",".join(
        name if name in _SHUFFLED.values()
        else " ".join(name.split(" ")[-1:] + name.split(" ")[:-1])
        for name in names)


def catalog():
    with gzip.open(DATA / "catalogo.jsonl.gz", "rt", encoding="utf-8") as lines:
        return {row["sigla"]: row for row in map(json.loads, lines)}


def add(courses, initials, number, course, section):
    saved = courses.setdefault(initials, {**course, "sections": {}})
    saved["sections"][str(number)] = section


def cell(value, room):
    return [value, room] if room else [value]


def section(nrc, teachers, schedule, total, *, fmt="", campus="", english=None,
            removable=None, special=None, quota=None):
    return {"nrc": str(nrc), "teachers": unshuffle(teachers), "schedule": schedule, "format": fmt,
            "campus": campus, "is_english": english, "is_removable": removable,
            "is_special": special, "total_quota": int(total), "quota": quota or {}}


def course(name, credits, school, area="", category=""):
    return {"name": name, "credits": int(float(credits or 0)), "school": school,
            "area": area, "category": category}


def cuposmart_schedule(text):
    parts = text.split("<>")
    schedule = {}
    for start in range(0, len(parts) - 2, 3):
        when, kind, room = parts[start:start + 3]
        days, _, modules = when.partition(":")
        for day in days.split("-"):
            for module in modules.split(","):
                if day and module:
                    schedule[day.lower() + module] = cell(kind, room)
    return schedule


def from_cuposmart(path, periods):
    csv.field_size_limit(10 ** 9)
    with open(path, encoding="utf-8-sig", newline="") as text:
        for row in csv.DictReader(text):
            if row["period"] not in periods:
                continue
            add(periods[row["period"]], row["initials"], row["section"],
                course(row["name"], row["credits"], row["school"], row["area"], row["category"]),
                section(row["nrc"], row["teachers"], cuposmart_schedule(row["schedule"]),
                        row["total_quota"], fmt=row["format"], campus=row["campus"],
                        english=row["is_english"] == "t", removable=row["is_removable"] == "t",
                        special=row["is_special"] == "t"))


def from_jjsm(path, periods):
    csv.field_size_limit(10 ** 9)
    with zipfile.ZipFile(path) as archive:
        for period in periods:
            member = f"semester_{period.replace('-', '_')}.csv"
            with archive.open(member) as raw:
                for row in csv.DictReader(io.TextIOWrapper(raw, "utf-8-sig", newline="")):
                    add(periods[period], row["initials"], row["section"],
                        course(row["name"], row["credits"], row["school"], row["area"],
                               row["category"]),
                        section(row["nrc"], row["teachers"],
                                json.loads(row["schedule_json"] or "{}"), row["total_quota"],
                                fmt=row["format"], campus=row["campus"],
                                english=row["is_english"] == "1",
                                removable=row["is_removable"] == "1",
                                special=row["is_special"] == "1",
                                quota=json.loads(row["quota_json"] or "{}")))


def minutes(clock):
    hours, _, mins = clock.partition(":")
    return int(hours) * 60 + int(mins)


def horario_schedule(meetings):
    schedule = {}
    for kind, days, start, end, room, *date in meetings:
        # Las pruebas (EXAM, INT1...) y lo que tiene fecha no son el horario semanal.
        if date or kind.startswith(("EXAM", "INT")) or not start or not end:
            continue
        first, last = minutes(start), minutes(end)
        inside = [n for n, begin, finish in _MODULES if first <= begin and finish <= last]
        # Horarios que no calzan con la grilla: los módulos que topan.
        inside = inside or [n for n, begin, finish in _MODULES if first < finish and begin < last]
        for day in days:
            for module in inside:
                schedule[f"{_DAYS[day]}{module}"] = cell(kind, room)
    return schedule


def horario_period(term):
    return f"{term[:4]}-{_TERMS[term[-1]]}"


def from_horario(path, courses, known):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for row in data["sections"]:
        initials = row["c"]
        school = known.get(initials, {}).get("escuela", "")
        area = ", ".join(data["areas"].get(code, code) for code in row.get("a", []))
        name = html.unescape(row["t"])
        add(courses, initials, row["s"], course(name, row["cr"], school, area),
            section(row["n"], html.unescape(",".join(row.get("p", []))), horario_schedule(row.get("m", [])),
                    row["max"], fmt=row.get("f", ""), campus=row.get("ca", "")))


def from_keid(path, courses, known):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for row in data if isinstance(data, list) else data["secciones"]:
        schedule = {}
        for block in row["bloques"]:
            for day, module in block["modulos"]:
                schedule[f"{day.lower()}{module}"] = cell(block["tipo"], block["sala"])
        add(courses, row["sigla"], row["seccion"],
            course(row["nombre"], row["creditos"],
                   row["escuela"] or known.get(row["sigla"], {}).get("escuela", "")),
            section(row["nrc"], name_first(row["profesor"]), schedule,
                    row["vacantes"]["total"], fmt=row.get("formato", ""), campus=row["campus"],
                    english=row.get("en_ingles"), removable=row.get("permite_retiro"),
                    special=row.get("requiere_aprob_especial")))


def write(period, courses):
    data = {initials: {"instances": {period: courses[initials]}} for initials in sorted(courses)}
    target = DATA / "periodos" / f"{period}.json.xz"
    target.parent.mkdir(exist_ok=True)
    with lzma.open(target, "wt", encoding="utf-8", preset=9) as text:
        json.dump(data, text, ensure_ascii=False, separators=(",", ":"))
    total = sum(len(item["sections"]) for item in courses.values())
    print(f"{period}: {len(courses)} ramos, {total} secciones, {target.stat().st_size} bytes")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cuposmart")
    parser.add_argument("--jjsm")
    parser.add_argument("--horario", nargs="*", default=[])
    parser.add_argument("--keid", nargs="*", default=[])
    args = parser.parse_args()
    if args.cuposmart:
        periods = {"2020-1": {}, "2020-2": {}}
        from_cuposmart(args.cuposmart, periods)
        for period, courses in periods.items():
            write(period, courses)
    if args.jjsm:
        periods = {"2025-2": {}, "2026-1": {}}
        from_jjsm(args.jjsm, periods)
        for period, courses in periods.items():
            write(period, courses)
    known = catalog()
    for path in args.horario:
        courses = {}
        from_horario(path, courses, known)
        write(horario_period(json.loads(Path(path).read_text(encoding="utf-8"))["term"]), courses)
    for path in args.keid:
        courses = {}
        from_keid(path, courses, known)
        write(Path(path).stem, courses)


if __name__ == "__main__":
    main()
