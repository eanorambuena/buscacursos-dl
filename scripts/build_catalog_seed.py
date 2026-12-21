"""Arma la foto inicial del catálogo que viaja en el paquete: bc_scraper/data/catalogo.jsonl.gz.

    python scripts/build_catalog_seed.py --descarga CARPETA [--out RUTA] [REQUISITOS.jsonl FECHA ...]
    python scripts/build_catalog_seed.py --solo-programas CARPETA/programas.jsonl

Con --programas o --solo-programas arma también (o solo) bc_scraper/data/programas.jsonl.gz con
los programas de `scripts/descargar_programas.py` (solo los ramos que tienen uno).

Lo normal es pasarle una descarga completa de hoy (`scripts/descargar_catalogo.py CARPETA`).
Junta, por sigla, y lo que va después gana:
- los datos de cada ramo de `siglascatalogo.stdout.txt` (nombre, créditos, escuela, vigencia);
- los requisitos de `checkpoint.catalogo.stdout.txt` (fecha de su commit);
- los requisitos de cada archivo jsonl extra que se pase con su fecha (AAAA-MM-DD), en el
  formato {"sigla", "req", "conn", "restr", "equiv"};
- los ramos (CARPETA/ramos/*.jsonl) y requisitos (CARPETA/requisitos.jsonl, cada uno con su
  fecha) de la descarga.

Un ramo sin requisitos conocidos queda sin fecha (`actualizado` vacío): el servidor lo
consultará en Catálogo UC la primera vez que haga falta.
"""
import argparse
import gzip
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, Iterator, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bc_scraper.scraper.programs import clean_program  # noqa: E402

_LINE = re.compile(r"^course\[([^\]]+)\]: (\{.*\})$")
_REQ = {"req": "requisitos", "conn": "relacion", "restr": "restricciones", "equiv": "equivalencias"}


def _courses(path: Path) -> Iterator[Tuple[str, dict]]:
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            match = _LINE.match(line.rstrip("\n"))
            if match:
                yield match.group(1), json.loads(match.group(2))


def _jsonl(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            if line.strip():
                yield json.loads(line)


def _commit_date(path: Path) -> str:
    out = subprocess.run(["git", "log", "-1", "--format=%cs", "--", path.name], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout.strip()
    if not out:
        raise SystemExit(f"{path.name} no está en git: no se sabe de qué fecha son sus datos")
    return out


def _requirements(record: dict, date: str) -> Dict[str, str]:
    return {**{new: record[old] for old, new in _REQ.items()}, "actualizado": date}


def _write_gz(path: Path, records: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # mtime=0: el mismo contenido da el mismo archivo, byte a byte.
    with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as gz:
        for r in records:
            gz.write((json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))


def build_programs(source: Path, out: Path) -> None:
    programs: Dict[str, dict] = {}
    cut = 0
    with source.open(encoding="utf-8") as lines:
        records = []
        for line in lines:
            try:
                records.append(json.loads(line))
            except ValueError:  # cortada al interrumpir la descarga (descargar_programas la vuelve a pedir)
                cut += line.strip() != ""
    if cut:
        print(f"{source}: {cut} líneas cortadas, ignoradas")
    for r in records:  # la última lectura de cada sigla gana
        if r.get("programa"):  # clean_program otra vez: lo descargado con una versión anterior
            programs[r["sigla"]] = {"sigla": r["sigla"], "programa": clean_program(r["programa"]),
                                    "actualizado": r["actualizado"]}
        else:
            programs.pop(r["sigla"], None)
    _write_gz(out, (programs[s] for s in sorted(programs)))
    dates = sorted({r["actualizado"] for r in programs.values()})
    print(f"{out}: {len(programs)} programas, leídos entre {dates[0] if dates else '-'} y {dates[-1] if dates else '-'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "bc_scraper" / "data" / "catalogo.jsonl.gz")
    parser.add_argument("--descarga", type=Path, help="carpeta de scripts/descargar_catalogo.py")
    parser.add_argument("--programas", type=Path, help="programas.jsonl de scripts/descargar_programas.py")
    parser.add_argument("--solo-programas", type=Path, help="como --programas, sin rehacer el catálogo")
    parser.add_argument("--out-programas", type=Path,
                        default=ROOT / "bc_scraper" / "data" / "programas.jsonl.gz")
    parser.add_argument("extra", nargs="*", help="pares ARCHIVO.jsonl FECHA")
    args = parser.parse_args()
    if len(args.extra) % 2:
        parser.error("los archivos extra van de a pares: ARCHIVO.jsonl FECHA")
    if args.solo_programas:
        build_programs(args.solo_programas, args.out_programas)
        return
    if args.programas:
        build_programs(args.programas, args.out_programas)

    ramos: Dict[str, dict] = {}
    for sigla, c in _courses(ROOT / "siglascatalogo.stdout.txt"):
        ramos[sigla] = {"sigla": sigla, "nombre": c["name"], "creditos": c["credits"],
                        "escuela": c["school"], "nivel": None,
                        "vigente": int(c["relevance"] == "Vigente")}

    checkpoint = ROOT / "checkpoint.catalogo.stdout.txt"
    date = _commit_date(checkpoint)
    for sigla, c in _courses(checkpoint):
        if sigla in ramos:
            ramos[sigla].update(_requirements(c, date))

    for path, date in zip(args.extra[::2], args.extra[1::2]):
        with open(path, encoding="utf-8") as lines:
            for line in lines:
                r = json.loads(line)
                if r["sigla"] in ramos:
                    ramos[r["sigla"]].update(_requirements(r, date))

    if args.descarga:
        today = set()
        for path in sorted((args.descarga / "ramos").glob("*.jsonl")):
            for r in _jsonl(path):
                today.add(r["sigla"])
                ramos.setdefault(r["sigla"], {}).update(r)
        for r in _jsonl(args.descarga / "requisitos.jsonl"):
            if r["sigla"] in ramos:
                ramos[r["sigla"]].update(r)
        print(f"descarga: {len(today)} ramos hoy; {len(set(ramos) - today)} solo en datos anteriores")

    _write_gz(args.out, (ramos[sigla] for sigla in sorted(ramos)))
    dates: Dict[str, int] = {}
    for r in ramos.values():
        dates[r.get("actualizado", "sin requisitos")] = dates.get(r.get("actualizado", "sin requisitos"), 0) + 1
    print(f"{args.out}: {len(ramos)} ramos; por fecha de requisitos: {dict(sorted(dates.items()))}")


if __name__ == "__main__":
    main()
