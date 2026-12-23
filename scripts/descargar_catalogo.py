"""Descarga Catálogo UC completo (ramos y requisitos) para armar la foto que viaja en el paquete.

    python scripts/descargar_catalogo.py CARPETA [--hilos 6] [--solo-ramos]

1. Ramos: recorre las siglas por prefijo (`refresh_catalogo.discover`) y guarda
   CARPETA/ramos/<carácter>.jsonl, un archivo por primer carácter de la sigla, y
   CARPETA/ramos/_.jsonl con las siglas con "_" de la foto actual (p. ej. UC_0001), que no
   se encuentran por prefijo. Si Catálogo UC no devuelve alguna, se detiene y dice cuál.
2. Requisitos: lee los de cada ramo que aún no esté en CARPETA/requisitos.jsonl y los agrega
   con la fecha de hoy.

Se puede cortar y volver a correr: sigue donde quedó. Si Catálogo UC responde una página cortada
o de error, la vuelve a pedir con esperas; si no se arregla, se detiene sin dar por hecha esa letra.
Con todo descargado:

    python scripts/build_catalog_seed.py --descarga CARPETA

Toma un par de horas (unos 6 ramos por segundo con 6 hilos): conviene hacerlo una vez por
semestre, al publicar una versión.
"""
import argparse
import gzip
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bc_scraper.actions.refresh_catalogo import _ALPHABET, discover, metadata, requirements  # noqa: E402
from bc_scraper.scraper.search_catalogo import catalogo_search  # noqa: E402

SEED = Path(__file__).resolve().parent.parent / "bc_scraper" / "data" / "catalogo.jsonl.gz"

_CFG = {"disable-cache": True, "raise-on-challenge": True, "raise-on-bad-page": True, "tries": 5}


def _jsonl(path: Path):
    if path.exists():
        with path.open(encoding="utf-8") as lines:
            for line in lines:
                if line.strip():
                    yield json.loads(line)


def _jsonl_gz(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as lines:
        for line in lines:
            if line.strip():
                yield json.loads(line)


def download_ramos(folder: Path) -> list:
    folder.mkdir(parents=True, exist_ok=True)
    for ch in _ALPHABET:
        out = folder / f"{ch}.jsonl"
        if out.exists():
            continue
        found = discover(_CFG, ch)
        tmp = out.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in found), encoding="utf-8")
        tmp.replace(out)  # solo un archivo completo cuenta como hecho
        print(f"ramos {ch}: {len(found)}", flush=True)
    files = [folder / f"{ch}.jsonl" for ch in _ALPHABET]
    found = {r["sigla"] for f in files for r in _jsonl(f)}
    # En Catálogo UC "_" es comodín y no se puede escapar: por prefijos no se llega a UC_0001.
    # Las siglas con "_" que ya están en la foto se buscan una por una.
    out = folder / "_.jsonl"
    if not out.exists():
        known = [r["sigla"] for r in _jsonl_gz(SEED) if "_" in r["sigla"] and r["sigla"] not in found]
        extra = [metadata(c) for s in known for c in catalogo_search(_CFG, s) if c["initials"] == s]
        tmp = out.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in extra), encoding="utf-8")
        missing = sorted(set(known) - {r["sigla"] for r in extra})
        if missing:  # sin este aviso, la foto nueva volvería a los datos viejos de esos ramos
            sys.exit(f"Catálogo UC no devolvió {', '.join(missing)}: vuelve a correrlo para reintentar (sigue "
                     f"donde quedó). Si ya no existe en Catálogo UC, renombra {tmp} a {out.name}: ese "
                     "ramo quedará con los datos antiguos de siglascatalogo.stdout.txt, sin descripción ni "
                     "requisitos al día.")
        tmp.replace(out)
        print(f"ramos con _: {len(extra)}", flush=True)
    return sorted(found | {r["sigla"] for r in _jsonl(out)})


def download_requisitos(path: Path, siglas: list, hilos: int) -> None:
    done = {r["sigla"] for r in _jsonl(path)}
    todo = [s for s in siglas if s not in done]
    print(f"requisitos: {len(siglas)} ramos, faltan {len(todo)}", flush=True)
    lock, count, start = threading.Lock(), [0], time.time()
    failed = []

    def one(sigla: str) -> None:
        for attempt in range(5):
            try:
                record = requirements(_CFG, sigla)
                break
            except Exception as err:  # la UC a veces corta: espera y reintenta
                last = err
                time.sleep(10 * (attempt + 1))
        else:
            print(f"FALLO {sigla}: {type(last).__name__} {last}", flush=True)
            with lock:
                failed.append(sigla)
            return
        with lock:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
            out.flush()
            count[0] += 1
            if count[0] % 500 == 0:
                rate = count[0] / (time.time() - start)
                print(f"{count[0]}/{len(todo)} {rate:.1f}/s, faltan {(len(todo) - count[0]) / rate / 60:.0f} min",
                      flush=True)

    with path.open("a", encoding="utf-8") as out, ThreadPoolExecutor(hilos) as pool:
        list(pool.map(one, todo))
    print(f"listo: {count[0]} nuevos, {len(failed)} fallidos (vuelve a correrlo para reintentarlos)", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("carpeta", type=Path)
    parser.add_argument("--hilos", type=int, default=6)
    parser.add_argument("--solo-ramos", action="store_true", help="no descargar requisitos")
    args = parser.parse_args()
    try:
        siglas = download_ramos(args.carpeta / "ramos")
    except Exception as err:
        sys.exit(f"{type(err).__name__}: {err}. Se detuvo sin dar por hecha esa letra: vuelve a correrlo "
                 "para seguir donde quedó.")
    print(f"ramos: {len(siglas)}", flush=True)
    if not args.solo_ramos:
        download_requisitos(args.carpeta / "requisitos.jsonl", siglas, args.hilos)


if __name__ == "__main__":
    main()
