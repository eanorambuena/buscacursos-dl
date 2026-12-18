"""Arma la foto inicial del catálogo que viaja en el paquete: bc_scraper/data/catalogo.jsonl.gz.

    python scripts/build_catalog_seed.py [--out RUTA] [REQUISITOS.jsonl FECHA ...]

Junta, por sigla:
- los datos de cada ramo de `siglascatalogo.stdout.txt` (nombre, créditos, escuela, vigencia);
- los requisitos de `checkpoint.catalogo.stdout.txt` (fecha de su commit);
- los requisitos de cada archivo jsonl extra que se pase con su fecha (AAAA-MM-DD), en el
  formato {"sigla", "req", "conn", "restr", "equiv"}; el que va después gana.

Un ramo sin requisitos conocidos queda sin fecha (`actualizado` vacío): el servidor lo
consultará en Catálogo UC la primera vez que haga falta.
"""
import argparse
import gzip
import json
import re
import subprocess
from pathlib import Path
from typing import Dict, Iterator, Tuple

ROOT = Path(__file__).resolve().parent.parent
_LINE = re.compile(r"^course\[([^\]]+)\]: (\{.*\})$")
_REQ = {"req": "requisitos", "conn": "relacion", "restr": "restricciones", "equiv": "equivalencias"}


def _courses(path: Path) -> Iterator[Tuple[str, dict]]:
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            match = _LINE.match(line.rstrip("\n"))
            if match:
                yield match.group(1), json.loads(match.group(2))


def _commit_date(path: Path) -> str:
    out = subprocess.run(["git", "log", "-1", "--format=%cs", "--", path.name], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout.strip()
    if not out:
        raise SystemExit(f"{path.name} no está en git: no se sabe de qué fecha son sus datos")
    return out


def _requirements(record: dict, date: str) -> Dict[str, str]:
    return {**{new: record[old] for old, new in _REQ.items()}, "actualizado": date}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "bc_scraper" / "data" / "catalogo.jsonl.gz")
    parser.add_argument("extra", nargs="*", help="pares ARCHIVO.jsonl FECHA")
    args = parser.parse_args()
    if len(args.extra) % 2:
        parser.error("los archivos extra van de a pares: ARCHIVO.jsonl FECHA")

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

    args.out.parent.mkdir(parents=True, exist_ok=True)
    # mtime=0: el mismo contenido da el mismo archivo, byte a byte.
    with open(args.out, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as gz:
        for sigla in sorted(ramos):
            gz.write((json.dumps(ramos[sigla], ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
    with_req = sum("actualizado" in r for r in ramos.values())
    print(f"{args.out}: {len(ramos)} ramos, {with_req} con requisitos")


if __name__ == "__main__":
    main()
