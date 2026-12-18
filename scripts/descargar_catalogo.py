"""Descarga Catálogo UC completo (ramos y requisitos) para armar la foto que viaja en el paquete.

    python scripts/descargar_catalogo.py CARPETA [--hilos 6] [--solo-ramos]

1. Ramos: recorre las siglas por prefijo (`refresh_catalogo.discover`) y guarda
   CARPETA/ramos/<carácter>.jsonl, un archivo por primer carácter de la sigla.
2. Requisitos: lee los de cada ramo que aún no esté en CARPETA/requisitos.jsonl y los agrega
   con la fecha de hoy.

Se puede cortar y volver a correr: sigue donde quedó. Con todo descargado:

    python scripts/build_catalog_seed.py --descarga CARPETA

Toma un par de horas (unos 6 ramos por segundo con 8 hilos): conviene hacerlo una vez por
semestre, al publicar una versión.
"""
import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bc_scraper.actions.refresh_catalogo import _ALPHABET, discover, requirements  # noqa: E402

_CFG = {"disable-cache": True, "raise-on-challenge": True, "tries": 5}


def _jsonl(path: Path):
    if path.exists():
        with path.open(encoding="utf-8") as lines:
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
    return sorted({r["sigla"] for ch in _ALPHABET for r in _jsonl(folder / f"{ch}.jsonl")})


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
    siglas = download_ramos(args.carpeta / "ramos")
    print(f"ramos: {len(siglas)}", flush=True)
    if not args.solo_ramos:
        download_requisitos(args.carpeta / "requisitos.jsonl", siglas, args.hilos)


if __name__ == "__main__":
    main()
