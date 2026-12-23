"""Descarga de Catálogo UC el programa vigente de cada ramo de la foto del catálogo.

    python scripts/descargar_programas.py CARPETA [--hilos 12] [--solo-vigentes]

Lee las siglas de bc_scraper/data/catalogo.jsonl.gz (todos los ramos, vigentes o no, salvo
con --solo-vigentes) y agrega a CARPETA/programas.jsonl una línea {"sigla", "programa", "actualizado"}
por ramo; `programa` queda en null si Catálogo UC no tiene programa para esa sigla. Se puede
cortar y volver a correr: sigue donde quedó. Con todo descargado:

    python scripts/build_catalog_seed.py --solo-programas CARPETA/programas.jsonl

(--programas rehace también el catálogo: va con --descarga de una descarga de hoy).

Toma algo más de 1 hora con 12 hilos (unos 10 ramos por segundo, unos 43 mil ramos); más hilos
cargan de más al servidor de la UC.
"""
import argparse
import datetime
import gzip
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bc_scraper.scraper.programs import clean_program, get_program  # noqa: E402

_CFG = {"disable-cache": True, "raise-on-challenge": True, "raise-on-bad-page": True, "tries": 5, "timeout": 30}
_SEED = ROOT / "bc_scraper" / "data" / "catalogo.jsonl.gz"


def _jsonl(path: Path):
    if path.exists():
        with path.open(encoding="utf-8") as lines:
            for line in lines:
                try:
                    yield json.loads(line)
                except ValueError:  # vacía, o cortada al interrumpir la descarga: se vuelve a pedir
                    pass


def siglas(solo_vigentes: bool) -> list:
    with gzip.open(_SEED, "rt", encoding="utf-8") as lines:
        ramos = [json.loads(line) for line in lines if line.strip()]
    return sorted(r["sigla"] for r in ramos if not solo_vigentes or r.get("vigente"))


def download(path: Path, todas: list, hilos: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    done = {r["sigla"] for r in _jsonl(path)}
    todo = [s for s in todas if s not in done]
    print(f"programas: {len(todas)} ramos, faltan {len(todo)}", flush=True)
    lock, count, found, start, failed = threading.Lock(), [0], [0], time.time(), []

    def one(sigla: str) -> None:
        for attempt in range(5):
            try:
                programa = clean_program(get_program(_CFG, sigla))
                break
            except Exception as err:  # la UC a veces corta: espera y reintenta
                last = err
                if attempt < 4:
                    time.sleep(10 * (attempt + 1))
        else:
            print(f"FALLO {sigla}: {type(last).__name__} {last}", flush=True)
            with lock:
                failed.append(sigla)
            return
        record = {"sigla": sigla, "programa": programa, "actualizado": datetime.date.today().isoformat()}
        with lock:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
            out.flush()
            count[0] += 1
            found[0] += programa is not None
            if count[0] % 500 == 0:
                rate = count[0] / (time.time() - start)
                print(f"{count[0]}/{len(todo)} ({found[0]} con programa) {rate:.1f}/s, "
                      f"faltan {(len(todo) - count[0]) / rate / 60:.0f} min", flush=True)

    if path.exists() and path.stat().st_size and not path.read_bytes().endswith(b"\n"):
        with path.open("a", encoding="utf-8") as out:
            out.write("\n")  # una línea cortada al interrumpir no se pega a la siguiente
    with path.open("a", encoding="utf-8") as out, ThreadPoolExecutor(hilos) as pool:
        list(pool.map(one, todo))
    print(f"listo: {count[0]} nuevos ({found[0]} con programa), {len(failed)} fallidos "
          "(vuelve a correrlo para reintentarlos)", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("carpeta", type=Path)
    parser.add_argument("--hilos", type=int, default=12)
    parser.add_argument("--solo-vigentes", action="store_true", help="omitir los ramos no vigentes")
    args = parser.parse_args()
    download(args.carpeta / "programas.jsonl", siglas(args.solo_vigentes), args.hilos)


if __name__ == "__main__":
    main()
