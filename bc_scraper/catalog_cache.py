"""Caché local de Catálogo UC (stale-while-revalidate): todos los ramos con sus requisitos y programas.

Parte de una foto que viene con el paquete (`data/catalogo.jsonl.gz`, y los programas en
`data/programas.jsonl.gz`) y le superpone
lo que el usuario ya actualizó (`catalogo.jsonl` en su carpeta de caché, una línea por
ramo actualizado, con la fecha en que se leyó en `visto`). Una línea solo se aplica si
no es más vieja que lo que ya hay: así una foto más nueva, de una versión posterior,
le gana a lo que el usuario leyó antes. Cada ramo guarda la fecha en que se leyeron
sus requisitos (`actualizado`), para que quien responda pueda decir de cuándo es el dato.
Los programas van aparte, con su propia fecha y su propio archivo del usuario (`programas.jsonl`).

No hace consultas a la red: eso lo hacen los casos de uso (`actions/refresh_catalogo.py`)
y el servidor MCP, que llaman a `upsert` con lo que traen.
"""
import datetime
import gzip
import json
import logging
import math
import os
import re
import sqlite3
import sys
import threading
import unicodedata
from importlib import resources
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

log = logging.getLogger("scraper")

FIELDS = ("sigla", "nombre", "creditos", "escuela", "nivel", "vigente",
          "requisitos", "relacion", "restricciones", "equivalencias", "actualizado",
          "nombre_ingles", "descripcion")
_INT_FIELDS = ("creditos", "vigente")
SCHEMA = """
CREATE TABLE ramos (
    sigla TEXT PRIMARY KEY, nombre TEXT, creditos INTEGER, escuela TEXT, nivel TEXT,
    vigente INTEGER, requisitos TEXT, relacion TEXT, restricciones TEXT,
    equivalencias TEXT, actualizado TEXT, nombre_ingles TEXT, descripcion TEXT
);
CREATE TABLE requisitos (sigla TEXT, requiere TEXT, correquisito INTEGER);
CREATE TABLE equivalencias (sigla TEXT, equivalente TEXT);
CREATE TABLE programas (sigla TEXT PRIMARY KEY, programa TEXT, actualizado TEXT);
CREATE INDEX requisitos_sigla ON requisitos (sigla);
CREATE INDEX requisitos_requiere ON requisitos (requiere);
CREATE INDEX equivalencias_sigla ON equivalencias (sigla);
CREATE INDEX equivalencias_equivalente ON equivalencias (equivalente);
"""
# Siglas dentro de un texto de requisitos, p. ej. "(MAT1610 y FIS1513(c)) o MAT1620".
_SIGLA_EN_TEXTO = re.compile(r"\b([A-Z]{2,4}_?[0-9]{3,4}[A-Z]{0,2})(\(c\))?")
_COMPACT_EVERY = 20000  # líneas de sobra en el overlay antes de reescribirlo
_COMPACT_PROGRAMS = 2000  # lo mismo en el de programas (unos 5 mil caracteres por línea)
PROGRAM_FIELDS = ("sigla", "programa", "actualizado")
_QUERY_SECONDS = 5.0
# Tope de las filas que una herramienta MCP devuelve, en JSON como lo manda el SDK (las recetas no
# lo usan: reciben todo). 200 filas de todas las columnas de ramos ocupan unos 58 mil caracteres sin
# descripción, unos 150 mil con ella y hasta unos 350 mil con las más largas (con la sangría de mcp
# 2.3; 2.4 no sangra: menos), así que un SELECT * de muchos ramos se corta antes de las 200; con
# esto la respuesta apunta a quedar dentro del límite por defecto de Claude Code para un MCP (25 mil
# tokens), aun con textos llenos de siglas (unos 2,5 caracteres por token).
ANSWER_CHARS = 60_000
# Tope en bytes (SQLITE_LIMIT_LENGTH) de un texto o blob y de cada registro intermedio que SQLite
# arma según el plan de la consulta (OP_MakeRecord: p. ej. al ordenar o quitar duplicados); las
# filas que devuelve tal cual (OP_ResultRow) no pasan por ese control.
_MAX_TEXT = 10_000_000
_MAX_COLUMNS = 64  # ramos tiene 13 columnas; un SELECT * de las cuatro unidas USING (sigla), 18
# Tope de la memoria de SQLite en el servidor MCP (el catálogo cargado usa unos 105 MB, casi todo
# programas: cabe ordenarlos todos una vez). Junto con temp_store=MEMORY, un ORDER BY o GROUP BY
# enorme se detiene en vez de llenar la memoria o escribir GB en archivos temporales. Vale para
# todo el proceso, así que no lo pone cada caché.
_MAX_HEAP_MB = 256
_VALUE_TOO_BIG = ("Un valor de la consulta, o un registro intermedio que SQLite armó para resolverla (p. ej. al "
                  f"ordenar o quitar duplicados), pasaba del tope de SQLite ({_MAX_TEXT // 1_000_000} MB desde "
                  "Python 3.11) y se detuvo: el catálogo entero ocupa menos, revisa la consulta.")
_TOO_MUCH_MEMORY = ("La consulta se quedó sin memoria y se detuvo: el catálogo entero, con sus programas, "
                    "ocupa unos 105 MB; revisa la consulta.")
_READ_ONLY = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE)


def limit_sqlite_memory() -> None:
    """Pone el tope de memoria de SQLite para todo el proceso (solo se puede bajar). No
    rige donde SQLite se compiló sin la cuenta de memoria (SQLITE_DEFAULT_MEMSTATUS=0)."""
    with sqlite3.connect(":memory:") as db:
        db.execute(f"PRAGMA hard_heap_limit = {_MAX_HEAP_MB * 1_000_000}")
    db.close()


def too_slow(err: BaseException) -> Optional[str]:
    """Qué decir de una consulta que el plazo cortó (interrupt()), o None si el error es otro."""
    if isinstance(err, sqlite3.OperationalError) and str(err) == "interrupted":
        return (f"La consulta pasó de {_QUERY_SECONDS:g} s y se detuvo: acótala (WHERE, menos filas o "
                "menos llamadas a sin_tildes); si era corta, el servidor estaba ocupado: intenta de nuevo.")
    return None


class _Guard:
    """Autorizador de las consultas. Va aparte de CatalogCache para que la conexión no apunte
    de vuelta a la caché: sin ese ciclo, una caché se libera sin el gc (las recetas corren sin él)."""

    def __init__(self) -> None:
        self.read_only = False

    def authorize(self, action: int, *_: Any) -> int:
        if action == sqlite3.SQLITE_ATTACH or (self.read_only and action not in _READ_ONLY):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK


def _today() -> str:
    return datetime.date.today().isoformat()


def _text(v: Any) -> bool:
    """Un texto que SQLite acepta: sin surrogates sueltos (no se pasan a UTF-8) y bajo el
    tope de largo (la fila entera también tiene que caber)."""
    if not isinstance(v, str):
        return False
    try:
        return len(v.encode("utf-8")) <= _MAX_TEXT // 10
    except UnicodeEncodeError:
        return False


_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _past_date(v: str) -> bool:
    """Una fecha AAAA-MM-DD que existe y no es de después de mañana (mañana, por las zonas
    horarias): una línea con fecha futura le ganaría para siempre a lo que se lea en vivo."""
    if not _DATE.fullmatch(v):
        return False
    try:
        return datetime.date.fromisoformat(v) <= datetime.date.today() + datetime.timedelta(days=1)
    except ValueError:
        return False


def _valid(r: Any) -> bool:
    """Una línea del overlay que SQLite acepta con los tipos del esquema (una receta puede
    escribir ese archivo: una línea mal formada se ignora en vez de romper el caché en
    cada inicio)."""
    if not isinstance(r, dict) or not _text(r.get("sigla")):
        return False
    # Al reiniciar gana la fecha más nueva (ver _merge): una imposible o futura no entra.
    if any(r.get(k) is not None and not (_text(r[k]) and _past_date(r[k])) for k in ("visto", "actualizado")):
        return False
    for k in FIELDS:
        v = r.get(k)
        if k in _INT_FIELDS:
            ok = type(v) is bool or (type(v) is int and -(2 ** 63) <= v < 2 ** 63)
        else:
            ok = _text(v)
        if v is not None and not ok:
            return False
    return True


def _valid_program(r: Any) -> bool:
    """Una línea del archivo de programas del usuario que se puede aplicar."""
    return (isinstance(r, dict) and all(_text(r.get(k)) for k in PROGRAM_FIELDS)
            and _past_date(r["actualizado"]))


def _seen(r: Dict[str, Any]) -> str:
    """Fecha en que se leyó un registro (las líneas antiguas del overlay no traen `visto`)."""
    return r.get("visto") or r.get("actualizado") or ""


def default_dir() -> Path:
    """Carpeta de caché del usuario (BC_CACHE_DIR la reemplaza)."""
    if os.environ.get("BC_CACHE_DIR"):
        return Path(os.environ["BC_CACHE_DIR"]).expanduser().resolve()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "buscacursos-dl"


def like_literal(text: str) -> str:
    """`text` escapado para un LIKE con ESCAPE '\\': %, _ y \\ se buscan tal cual (UC_0001)."""
    return re.sub(r"([\\%_])", r"\\\1", text)


def sin_tildes(text: Optional[str]) -> Optional[str]:
    """Minúsculas y sin tildes, para comparar nombres ('Programación' == 'programacion')."""
    if text is None:
        return None
    return "".join(c for c in unicodedata.normalize("NFD", str(text)) if not unicodedata.combining(c)).lower()


def _packaged(name: str) -> Iterable[Dict[str, Any]]:
    seed = resources.files("bc_scraper") / "data" / name
    if not seed.is_file():
        log.warning("sin foto inicial del catálogo (%s)", seed)
        return
    with seed.open("rb") as raw, gzip.open(raw, "rt", encoding="utf-8") as lines:
        for line in lines:
            yield json.loads(line)


def seed_records() -> Iterable[Dict[str, Any]]:
    """Ramos de la foto incluida en el paquete (ninguno si no está)."""
    return _packaged("catalogo.jsonl.gz")


def seed_programs() -> Iterable[Dict[str, Any]]:
    """Programas de la foto incluida en el paquete: {sigla, programa, actualizado}."""
    return _packaged("programas.jsonl.gz")


def _read_jsonl(path: Optional[Path], valid: Callable[[Any], bool]) -> List[Dict[str, Any]]:
    """Las líneas válidas de un archivo del usuario (ninguna si no existe)."""
    if not path or not path.exists():
        return []
    lines = []
    # errors="replace": una línea cortada a medio carácter no corta la lectura.
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except (ValueError, RecursionError):  # cortada por un cierre a medias, o rara
                continue
            if valid(r):
                lines.append(r)
    return lines


def _append(path: Path, records: List[Dict[str, Any]]) -> None:
    with path.open("ab+") as f:
        # Si la última línea quedó cortada (sin salto), lo nuevo no se pega a ella.
        if f.seek(0, os.SEEK_END) and (f.seek(-1, os.SEEK_END), f.read(1))[1] != b"\n":
            f.write(b"\n")
        f.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records).encode("utf-8"))


def _rewrite(path: Path, records: Iterable[Dict[str, Any]]) -> None:
    """Reemplaza un archivo del usuario de una vez (si falla, queda el anterior)."""
    tmp = path.with_name(f".{path.stem}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except OSError as err:  # otro proceso lo tiene abierto (Windows) o no hay permiso: otra vez será
        log.warning("no se pudo compactar %s: %s", path.name, err)
        try:
            tmp.unlink()
        except OSError:
            pass


def _raw_size(value: Any) -> int:
    """Lo mínimo que ocupa un valor en JSON, sin convertirlo."""
    if isinstance(value, bytes):
        return 2 * len(value)
    return len(value) if isinstance(value, str) else 1


def _json_size(values: List[Any]) -> int:
    """Lo que ocupa una fila en la respuesta: JSON sin escapar los acentos, más la sangría
    con que mcp 2.3 la manda (unos 8 caracteres por valor; mcp 2.4 ya no sangra)."""
    return len(json.dumps(values, ensure_ascii=False)) + 8 * len(values) + 8


def _json_value(value: Any) -> Any:
    """Un valor de SQLite que se puede mandar como JSON: BLOB en hex, infinito como texto."""
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, float) and not math.isfinite(value):
        return "Infinity" if value > 0 else "-Infinity" if value < 0 else "NaN"
    return value


class CatalogCache:
    def __init__(self, directory: Optional[Path] = None, seed: Optional[Iterable[Dict[str, Any]]] = None,
                 programas: Optional[Iterable[Dict[str, Any]]] = None):
        """`seed` y `programas` reemplazan las fotos del paquete; con `seed` y sin `programas`,
        se parte sin programas (así una prueba con pocos ramos no carga los del paquete)."""
        self._lock = threading.RLock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.executescript(SCHEMA)
        self._db.create_function("sin_tildes", 1, sin_tildes, deterministic=True)
        # El autorizador queda puesto siempre y se activa solo en `query` (en Python 3.10,
        # set_authorizer(None) no lo quitaba). ATTACH nunca.
        self._guard = _Guard()
        self._db.set_authorizer(self._guard.authorize)
        self._db.execute("PRAGMA temp_store = MEMORY")
        if hasattr(self._db, "setlimit"):  # Python 3.11+
            self._db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_TEXT)
            self._db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            self._db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, _MAX_COLUMNS)
        self._overlay: Optional[Path] = None
        self._programs: Optional[Path] = None
        self._seen: Dict[str, str] = {}  # siglas que vienen del overlay y cuándo se leyeron
        self._program_seen: set = set()  # siglas cuyo programa viene del archivo del usuario

        records: Dict[str, Dict[str, Any]] = {r["sigla"]: r for r in (seed_records() if seed is None else seed)}
        lines: List[Dict[str, Any]] = []
        directory = default_dir() if directory is None else directory
        try:
            directory.mkdir(parents=True, exist_ok=True)
            self._overlay = directory / "catalogo.jsonl"
            self._programs = directory / "programas.jsonl"
        except OSError as err:  # sin carpeta escribible: el caché vive solo en memoria
            log.warning("caché del catálogo solo en memoria: %s", err)
            self._overlay = self._programs = None
        try:
            lines = self._read_overlay()
        except OSError as err:  # p. ej. una carpeta en su lugar: se usan los ramos del paquete
            log.warning("no se pudieron leer los ramos guardados: %s", err)
        for line in lines:
            merged = self._merge(records.get(line["sigla"]), line)
            if merged is not None:
                records[line["sigla"]] = merged

        for r in records.values():
            self._insert(r, fresh=True)
        if programas is None:
            programas = seed_programs() if seed is None else ()
        self._db.executemany("INSERT OR REPLACE INTO programas VALUES (?, ?, ?)",
                             ([p[k] for k in PROGRAM_FIELDS] for p in programas))
        try:
            program_lines = self._read_programs()
        except OSError as err:  # p. ej. una carpeta en su lugar: se usan los del paquete
            log.warning("no se pudieron leer los programas guardados: %s", err)
            program_lines = []
        self._db.commit()
        if self._overlay and len(lines) > len(self._seen) + _COMPACT_EVERY:
            self._compact()
        if self._programs and len(program_lines) > len(self._program_seen) + _COMPACT_PROGRAMS:
            _rewrite(self._programs, filter(None, (self.program(s) for s in sorted(self._program_seen))))

    def __del__(self) -> None:
        # Desde Python 3.11 la conexión queda en un ciclo (su caché de sentencias la envuelve)
        # y sin el gc (las recetas corren sin él) no se cerraba: la base en memoria quedaba viva.
        db = getattr(self, "_db", None)
        if db is not None:
            db.close()

    # --- overlay ---------------------------------------------------------------------

    def _read_overlay(self) -> List[Dict[str, Any]]:
        return _read_jsonl(self._overlay, _valid)

    def _read_programs(self) -> List[Dict[str, Any]]:
        """Aplica los programas que el usuario ya leyó, salvo los más viejos que los guardados."""
        lines = _read_jsonl(self._programs, _valid_program)
        for line in lines:
            current = self.program(line["sigla"])
            if current is None or line["actualizado"] >= current["actualizado"]:
                self._db.execute("INSERT OR REPLACE INTO programas VALUES (?, ?, ?)",
                                 [line[k] for k in PROGRAM_FIELDS])
                self._program_seen.add(line["sigla"])
        return lines

    def _merge(self, current: Optional[Dict[str, Any]], line: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """`current` con la línea del overlay encima, o None si la línea es más vieja."""
        sigla, seen = line["sigla"], _seen(line)
        if current is not None and seen < self._seen.get(sigla, current.get("actualizado") or ""):
            return None
        self._seen[sigla] = seen
        return {**(current or {}), **{k: v for k, v in line.items() if k in FIELDS}}

    def reload(self) -> None:
        """Aplica lo que otro proceso (p. ej. una receta) agregó al overlay."""
        with self._lock:
            try:
                lines = self._read_overlay()
            except OSError as err:  # los programas se releen igual
                log.warning("no se pudo releer el caché del catálogo: %s", err)
                lines = []
            for line in lines:
                merged = self._merge(self.get(line["sigla"]), line)
                if merged is not None:
                    self._insert(merged)
            try:
                self._read_programs()
            except OSError as err:
                log.warning("no se pudo releer los programas del caché: %s", err)
            self._db.commit()

    # --- escritura -------------------------------------------------------------------

    def upsert(self, records: Iterable[Dict[str, Any]]) -> List[str]:
        """Guarda ramos (completos o parciales: solo se cambian los campos presentes).

        Devuelve las siglas cuyo contenido cambió (sin contar la fecha `actualizado`). Lanza
        ValueError, sin guardar nada del lote, si en un registro lo que se guardaría (los campos
        de FIELDS) no se podría volver a leer al reiniciar (ver _valid), p. ej. con un
        `actualizado` que no es una fecha AAAA-MM-DD de mañana o antes. El `visto` que traiga se
        ignora: upsert pone hoy.
        """
        records = list(records)  # se recorre dos veces (puede ser un generador)
        for r in records:  # se guarda lo de FIELDS (`visto` lo pone upsert: hoy)
            if not isinstance(r, dict) or not _valid({k: v for k, v in r.items() if k in FIELDS}):
                raise ValueError(f"registro inválido para el catálogo: {str(r)[:200]}")
        with self._lock:
            changed, modified = [], []
            today = _today()
            for r in records:
                old = self.get(r["sigla"]) or {}
                merged = {**old, **{k: v for k, v in r.items() if k in FIELDS}}
                if merged != old:
                    self._insert(merged)
                    changed.append({**{k: v for k, v in r.items() if k in FIELDS}, "visto": today})
                    self._seen[r["sigla"]] = today
                    if old and any(merged[k] != old.get(k) for k in merged if k != "actualizado"):
                        modified.append(r["sigla"])
            self._db.commit()
            if changed and self._overlay:
                try:
                    _append(self._overlay, changed)
                except OSError as err:
                    log.warning("no se pudo guardar el caché del catálogo: %s", err)
        return modified

    def save_program(self, sigla: str, programa: str, actualizado: Optional[str] = None) -> bool:
        """Guarda el programa de un ramo leído en `actualizado` (hoy, si no se indica). Devuelve
        si había algo nuevo (otro texto u otra fecha, no más vieja que la guardada) que guardar."""
        record = {"sigla": sigla, "programa": programa, "actualizado": actualizado or _today()}
        if not _valid_program(record):
            raise ValueError(f"programa inválido para {sigla}")
        with self._lock:
            current = self.program(sigla)
            # Al reiniciar gana la fecha más nueva (ver _read_programs): uno más viejo no reemplaza.
            if current == record or (current and record["actualizado"] < current["actualizado"]):
                return False
            self._db.execute("INSERT OR REPLACE INTO programas VALUES (?, ?, ?)",
                             [record[k] for k in PROGRAM_FIELDS])
            self._db.commit()
            self._program_seen.add(sigla)
            if self._programs:
                try:
                    _append(self._programs, [record])
                except OSError as err:
                    log.warning("no se pudo guardar el programa en el caché: %s", err)
        return True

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
        """Reescribe el overlay con una línea por ramo que vino de él (no con toda la foto)."""
        if self._overlay is None:
            return
        with self._lock:
            records = [{**{k: v for k, v in r.items() if v is not None}, **({"visto": seen} if seen else {})}
                       for sigla, seen in sorted(self._seen.items()) for r in [self.get(sigla)] if r]
            _rewrite(self._overlay, records)

    # --- lectura ---------------------------------------------------------------------

    def get(self, sigla: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._db.execute("SELECT * FROM ramos WHERE sigla = ?", (sigla,)).fetchone()
        return dict(zip(FIELDS, row)) if row else None

    def program(self, sigla: str) -> Optional[Dict[str, Any]]:
        """{sigla, programa, actualizado} guardado para el ramo, o None."""
        with self._lock:
            row = self._db.execute("SELECT * FROM programas WHERE sigla = ?", (sigla,)).fetchone()
        return dict(zip(PROGRAM_FIELDS, row)) if row else None

    def siglas(self, prefijo: str = "") -> List[str]:
        with self._lock:
            rows = self._db.execute("SELECT sigla FROM ramos WHERE sigla LIKE ? || '%' ESCAPE '\\' "
                                    "ORDER BY sigla", (like_literal(prefijo),)).fetchall()
        return [s for (s,) in rows]

    def dump(self) -> Iterable[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM ramos ORDER BY sigla").fetchall()
        return [{k: v for k, v in zip(FIELDS, row) if v is not None} for row in rows]

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            total, oldest, newest = self._db.execute(
                "SELECT count(*), min(actualizado), max(actualizado) FROM ramos").fetchone()
            programs, p_oldest, p_newest = self._db.execute(
                "SELECT count(*), min(actualizado), max(actualizado) FROM programas").fetchone()
        return {"ramos": total, "requisitos_mas_antiguos": oldest, "requisitos_mas_recientes": newest,
                "programas": programs, "programas_mas_antiguos": p_oldest, "programas_mas_recientes": p_newest}

    def query(self, sql: str, max_rows: int, params: Iterable[Any] = (),
              max_chars: Optional[int] = None) -> Dict[str, Any]:
        """Ejecuta un SELECT de solo lectura; corta a los `max_rows` primeros, a los 5 s y, si se
        da `max_chars`, cuando las filas pasan de esos caracteres en JSON (con un `aviso`)."""
        limit = float("inf") if max_chars is None else max_chars
        too_big = (f"Las filas pasaban de {limit // 1000:.0f} mil caracteres y se cortaron: pide menos "
                   "columnas o filas, o acorta los textos con substr().")
        out: List[List[Any]] = []
        columns: List[str] = []
        size, truncated, warning = 0, False, None
        with self._lock:
            # El plazo lo vigila otro hilo con interrupt(), que SQLite revisa entre instrucciones
            # sin pedir el GIL: revisarlo desde SQLite (set_progress_handler) lo pedía cada N
            # instrucciones, y con otro hilo de Python ocupado una consulta corta se cortaba. Siguen
            # pidiéndolo leer cada fila, las funciones en Python (sin_tildes) y el propio hilo del
            # plazo para llamar a interrupt(). Una sola llamada a una función (p. ej. instr sobre textos
            # enormes) no se interrumpe.
            watchdog = threading.Timer(_QUERY_SECONDS, self._db.interrupt)
            watchdog.daemon = True
            self._guard.read_only = True
            try:
                watchdog.start()  # si falla (sin hilos o sin memoria), su error tal cual
                try:
                    cur = self._db.execute(sql, tuple(params))
                    try:
                        columns = [d[0] for d in cur.description or ()]
                        # De a una fila: lo que pasa del tope no se calcula ni queda en memoria
                        # (la fila que lo pasa sí se lee entera: _MAX_TEXT es por valor).
                        for row in iter(cur.fetchone, None):
                            if len(out) == max_rows:
                                truncated = True
                                break
                            # Cota barata primero: el JSON nunca es más corto que el valor (un BLOB
                            # va en hex, el doble), así que lo enorme no se convierte.
                            if size + sum(_raw_size(v) for v in row) > limit:
                                truncated, warning = True, too_big
                                break
                            values = [_json_value(v) for v in row]
                            if max_chars is not None:
                                size += _json_size(values)
                                if size > limit:
                                    truncated, warning = True, too_big
                                    break
                            out.append(values)
                    finally:
                        cur.close()
                except sqlite3.DataError:  # un valor pasó de _MAX_TEXT (o del límite de SQLite en 3.10)
                    truncated, warning = True, _VALUE_TOO_BIG
                except MemoryError:  # en el servidor MCP, SQLite llegó a _MAX_HEAP_MB
                    truncated, warning = True, _TOO_MUCH_MEMORY
            finally:
                # Antes de soltar el candado: un interrupt() tardío no alcanza a otra consulta
                # (sin consultas corriendo, SQLite lo ignora).
                watchdog.cancel()
                if watchdog.ident is not None:  # si no arrancó, no hay nada que esperar
                    watchdog.join()
                self._guard.read_only = False
        result: Dict[str, Any] = {"columnas": columns, "filas": out, "truncado": truncated}
        if warning:
            result["aviso"] = warning
        return result
