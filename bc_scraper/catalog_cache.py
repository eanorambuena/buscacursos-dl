"""Caché local de Catálogo UC (stale-while-revalidate): todos los ramos con sus requisitos.

Parte de una foto que viene con el paquete (`data/catalogo.jsonl.gz`) y le superpone
lo que el usuario ya actualizó (`catalogo.jsonl` en su carpeta de caché, una línea por
ramo actualizado; la última gana). Cada ramo guarda la fecha en que se leyeron sus
requisitos (`actualizado`), para que quien responda pueda decir de cuándo es el dato.

No hace consultas a la red: eso lo hacen los casos de uso (`actions/refresh_catalogo.py`)
y el servidor MCP, que llaman a `upsert` con lo que traen.
"""
import gzip
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from importlib import resources
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

log = logging.getLogger("scraper")

FIELDS = ("sigla", "nombre", "creditos", "escuela", "nivel", "vigente",
          "requisitos", "relacion", "restricciones", "equivalencias", "actualizado")
SCHEMA = """
CREATE TABLE ramos (
    sigla TEXT PRIMARY KEY, nombre TEXT, creditos INTEGER, escuela TEXT, nivel TEXT,
    vigente INTEGER, requisitos TEXT, relacion TEXT, restricciones TEXT,
    equivalencias TEXT, actualizado TEXT
);
CREATE TABLE requisitos (sigla TEXT, requiere TEXT, correquisito INTEGER);
CREATE TABLE equivalencias (sigla TEXT, equivalente TEXT);
CREATE INDEX requisitos_sigla ON requisitos (sigla);
CREATE INDEX requisitos_requiere ON requisitos (requiere);
CREATE INDEX equivalencias_sigla ON equivalencias (sigla);
CREATE INDEX equivalencias_equivalente ON equivalencias (equivalente);
"""
# Siglas dentro de un texto de requisitos, p. ej. "(MAT1610 y FIS1513(c)) o MAT1620".
_SIGLA_EN_TEXTO = re.compile(r"\b([A-Z]{2,4}[0-9]{3,4}[A-Z]{0,2})(\(c\))?")
_COMPACT_EVERY = 20000  # líneas de sobra en el overlay antes de reescribirlo
_QUERY_SECONDS = 5.0


def default_dir() -> Path:
    """Carpeta de caché del usuario (BC_CACHE_DIR la reemplaza)."""
    if os.environ.get("BC_CACHE_DIR"):
        return Path(os.environ["BC_CACHE_DIR"])
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "buscacursos-dl"


def sin_tildes(text: Optional[str]) -> Optional[str]:
    """Minúsculas y sin tildes, para comparar nombres ('Programación' == 'programacion')."""
    if text is None:
        return None
    return "".join(c for c in unicodedata.normalize("NFD", str(text)) if not unicodedata.combining(c)).lower()


def seed_records() -> Iterable[Dict[str, Any]]:
    """Ramos de la foto incluida en el paquete (ninguno si no está)."""
    seed = resources.files("bc_scraper") / "data" / "catalogo.jsonl.gz"
    if not seed.is_file():
        log.warning("sin foto inicial del catálogo (%s)", seed)
        return
    with seed.open("rb") as raw, gzip.open(raw, "rt", encoding="utf-8") as lines:
        for line in lines:
            yield json.loads(line)


class CatalogCache:
    def __init__(self, directory: Optional[Path] = None, seed: Optional[Iterable[Dict[str, Any]]] = None):
        self._lock = threading.RLock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.executescript(SCHEMA)
        self._db.create_function("sin_tildes", 1, sin_tildes, deterministic=True)
        self._overlay: Optional[Path] = None

        records: Dict[str, Dict[str, Any]] = {r["sigla"]: r for r in (seed_records() if seed is None else seed)}
        lines = 0
        directory = default_dir() if directory is None else directory
        try:
            directory.mkdir(parents=True, exist_ok=True)
            self._overlay = directory / "catalogo.jsonl"
            if self._overlay.exists():
                with self._overlay.open(encoding="utf-8") as f:
                    for line in f:
                        try:
                            r = json.loads(line)
                        except ValueError:  # una línea cortada por un cierre a medias
                            continue
                        records[r["sigla"]] = {**records.get(r["sigla"], {}), **r}
                        lines += 1
        except OSError as err:  # sin carpeta escribible: el caché vive solo en memoria
            log.warning("caché del catálogo solo en memoria: %s", err)
            self._overlay = None

        for r in records.values():
            self._insert(r, fresh=True)
        self._db.commit()
        if self._overlay and lines > _COMPACT_EVERY:
            self._compact()

    # --- escritura -------------------------------------------------------------------

    def upsert(self, records: Iterable[Dict[str, Any]]) -> List[str]:
        """Guarda ramos (completos o parciales: solo se cambian los campos presentes).

        Devuelve las siglas cuyo contenido cambió (sin contar la fecha `actualizado`).
        """
        with self._lock:
            changed, modified = [], []
            for r in records:
                old = self.get(r["sigla"]) or {}
                merged = {**old, **{k: v for k, v in r.items() if k in FIELDS}}
                if merged != old:
                    self._insert(merged)
                    changed.append({k: v for k, v in r.items() if k in FIELDS})
                    if old and any(merged[k] != old.get(k) for k in merged if k != "actualizado"):
                        modified.append(r["sigla"])
            self._db.commit()
            if changed and self._overlay:
                try:
                    with self._overlay.open("a", encoding="utf-8", newline="\n") as f:
                        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in changed)
                except OSError as err:
                    log.warning("no se pudo guardar el caché del catálogo: %s", err)
        return modified

    def _insert(self, r: Dict[str, Any], fresh: bool = False) -> None:
        """Guarda un ramo y sus filas de requisitos y equivalencias (`fresh`: no las tenía)."""
        sigla = r["sigla"]
        self._db.execute(f"INSERT OR REPLACE INTO ramos VALUES ({','.join('?' * len(FIELDS))})",
                         [r.get(k) for k in FIELDS])
        if not fresh:
            self._db.execute("DELETE FROM requisitos WHERE sigla = ?", (sigla,))
            self._db.execute("DELETE FROM equivalencias WHERE sigla = ?", (sigla,))
        found = {(s, bool(c)) for s, c in _SIGLA_EN_TEXTO.findall(r.get("requisitos") or "")}
        self._db.executemany("INSERT INTO requisitos VALUES (?, ?, ?)",
                             [(sigla, s, int(c)) for s, c in sorted(found)])
        equiv = {s for s, _ in _SIGLA_EN_TEXTO.findall(r.get("equivalencias") or "")}
        self._db.executemany("INSERT INTO equivalencias VALUES (?, ?)", [(sigla, s) for s in sorted(equiv)])

    def _compact(self) -> None:
        tmp = self._overlay.with_suffix(".tmp")
        with self._lock, tmp.open("w", encoding="utf-8", newline="\n") as f:
            for r in self.dump():
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, self._overlay)

    # --- lectura ---------------------------------------------------------------------

    def get(self, sigla: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._db.execute("SELECT * FROM ramos WHERE sigla = ?", (sigla,)).fetchone()
        return dict(zip(FIELDS, row)) if row else None

    def siglas(self, prefijo: str = "") -> List[str]:
        with self._lock:
            rows = self._db.execute("SELECT sigla FROM ramos WHERE sigla LIKE ? || '%' ORDER BY sigla",
                                    (prefijo,)).fetchall()
        return [s for (s,) in rows]

    def dump(self) -> Iterable[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM ramos ORDER BY sigla").fetchall()
        return [{k: v for k, v in zip(FIELDS, row) if v is not None} for row in rows]

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            total, oldest, newest = self._db.execute(
                "SELECT count(*), min(actualizado), max(actualizado) FROM ramos").fetchone()
        return {"ramos": total, "requisitos_mas_antiguos": oldest, "requisitos_mas_recientes": newest}

    def query(self, sql: str, max_rows: int, params: Iterable[Any] = ()) -> Dict[str, Any]:
        """Ejecuta un SELECT de solo lectura; corta a los `max_rows` primeros y a los 5 s."""
        deadline = time.monotonic() + _QUERY_SECONDS
        with self._lock:
            self._db.set_authorizer(_read_only)
            self._db.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
            try:
                cur = self._db.execute(sql, tuple(params))
                rows = cur.fetchmany(max_rows + 1)
                columns = [d[0] for d in cur.description or ()]
            finally:
                self._db.set_authorizer(None)
                self._db.set_progress_handler(None, 0)
        return {"columnas": columns, "filas": [list(r) for r in rows[:max_rows]],
                "truncado": len(rows) > max_rows}


def _read_only(action: int, *_: Any) -> int:
    allowed = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE)
    return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY
