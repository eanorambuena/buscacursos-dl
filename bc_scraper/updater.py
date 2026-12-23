"""Actualización automática: baja del repositorio el código de una versión más nueva.

Una vez al día (o cuando el usuario lo pide) compara `__version__` de la rama `main`
con la que está corriendo. Si hay una mayor, descarga el zip del repositorio, extrae
solo el paquete `bc_scraper` en `<caché>/codigo/<versión>/` y comprueba en un proceso
aparte que se pueda importar con las dependencias ya instaladas. El lanzador
(`launcher.py`) usa esa copia desde el siguiente inicio; si algo falla, sigue con la
que vino instalada. Solo se descarga cuando sube la versión, pero lo que se baja es
`main` en ese momento (no el commit que la subió): hay que subir `__version__` cuando
`main` está listo, y no dejar commits a medias en `main` después de subirla, porque
quien descargue esa versión más tarde también los recibe.

Solo usa la biblioteca estándar y requests: corre antes de cargar el servidor.
"""
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from . import __version__
from .catalog_cache import default_dir

REPO = "eanorambuena/buscacursos-dl"
BRANCH = "main"
VERSION_URL = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/bc_scraper/__init__.py"
ZIP_URL = f"https://codeload.github.com/{REPO}/zip/refs/heads/{BRANCH}"
CHECK_EVERY = 24 * 3600
MAX_ZIP = 50 * 1024 * 1024
TMP_TTL = 3600  # una descarga a medias de otro proceso se respeta durante una hora
OK = "verificada"  # archivo que marca una copia lista para usarse
BROKEN = "falla"   # archivo que marca una copia que no arrancó (con este Python, ver broken_marker)
_VERSION = re.compile(r'^__version__\s*=\s*["\']([0-9]+(?:\.[0-9]+)*)["\']', re.M)

log = logging.getLogger(__name__)
_lock = threading.Lock()  # la revisión diaria y la pedida por el usuario no se pisan


def parse(version: str) -> Tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def code_dir() -> Path:
    return default_dir() / "codigo"


def installed() -> Optional[Path]:
    """La copia descargada más nueva que sea mayor que esta versión y esté verificada."""
    best: Optional[Tuple[Tuple[int, ...], Path]] = None
    try:
        candidates = list(code_dir().iterdir())
    except OSError:
        return None
    for path in candidates:
        try:
            version = parse(path.name)
        except ValueError:
            continue
        if version > parse(__version__) and (path / OK).exists() and not broken_marker(path).exists():
            if best is None or version > best[0]:
                best = (version, path)
    return best[1] if best else None


def broken_marker(path: Path) -> Path:
    """La marca de copia fallida de este Python: la extensión .mcpb y el plugin (uvx) pueden
    compartir el caché con dependencias distintas, y lo que no arranca en uno sí puede en otro."""
    return path / f"{BROKEN}-{hashlib.sha1(os.fsencode(sys.executable)).hexdigest()[:8]}"


def mark_broken(path: Path, reason: str) -> None:
    try:
        broken_marker(path).write_text(reason, encoding="utf-8")
    except OSError:
        pass


def _get(url: str, timeout: float) -> bytes:
    import requests

    with requests.get(url, timeout=timeout, stream=True) as resp:
        resp.raise_for_status()
        data = io.BytesIO()
        for chunk in resp.iter_content(1 << 16):
            data.write(chunk)
            if data.tell() > MAX_ZIP:
                raise ValueError("descarga demasiado grande")
        return data.getvalue()


def remote_version(timeout: float = 5) -> str:
    match = _VERSION.search(_get(VERSION_URL, timeout).decode("utf-8"))
    if not match:
        raise ValueError("el repositorio no informa su versión")
    return match.group(1)


def _extract(blob: bytes, version: str) -> Path:
    """Extrae bc_scraper/ del zip en <codigo>/<versión>/ y verifica que se pueda importar."""
    final = code_dir() / version
    tmp = code_dir() / f".{version}.{os.getpid()}.{int(time.time())}"
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for info in archive.infolist():
            parts = info.filename.split("/")
            # <repo>-<rama>/bc_scraper/...; nada fuera de bc_scraper, ni '..', ni rutas de
            # Windows ('\\', 'C:') que se saldrían de la carpeta al unirlas
            if len(parts) < 3 or parts[1] != "bc_scraper" or info.is_dir() or \
                    any(p in ("", ".", "..") or "\\" in p or ":" in p for p in parts[1:]):
                continue
            target = tmp.joinpath(*parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))
    init = tmp / "bc_scraper" / "__init__.py"
    match = _VERSION.search(init.read_text(encoding="utf-8")) if init.exists() else None
    if not match or match.group(1) != version:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError(f"el zip no trae la versión {version}")
    # Mismo Python y mismas dependencias que el servidor: si no importa, no sirve.
    probe = ("import sys; sys.path.insert(0, sys.argv[1]); import bc_scraper.mcp_server as m; "
             "assert m.server")
    done = subprocess.run([sys.executable, "-I", "-c", probe, str(tmp)], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=120,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        last = (done.stderr.strip().splitlines() or ["?"])[-1]
        raise RuntimeError(f"la versión {version} no arranca con lo instalado ({last}); "
                           "hay que reinstalar la extensión o el plugin")
    (tmp / OK).write_text(version, encoding="utf-8")
    shutil.rmtree(final, ignore_errors=True)
    tmp.rename(final)
    return final


def copy_of(module_file: Optional[str]) -> Optional[Path]:
    """La copia descargada a la que pertenece `module_file`, un archivo directamente dentro
    de bc_scraper/ como mcp_server.py, no de un subpaquete (None si es del paquete instalado)."""
    if not module_file:
        return None
    here = Path(module_file).resolve().parent.parent
    return here if here.parent == code_dir().resolve() else None


def running_copy() -> Optional[Path]:
    """La copia descargada desde la que corre este módulo (None si es la instalada)."""
    return copy_of(__file__)


def _cleanup(keep: Path, previous: Optional[Path] = None) -> None:
    """Borra las copias viejas, salvo `keep`, la anterior (otro servidor que comparte el
    caché, p. ej. Claude Desktop y Claude Code a la vez, puede estar corriendo desde ella),
    la que corre este proceso y las descargas en curso."""
    spare = {keep.resolve(), previous.resolve() if previous else None, running_copy()}
    for path in code_dir().iterdir():
        try:
            if not path.is_dir() or path.resolve() in spare:
                continue
            if path.name.startswith(".") and time.time() - path.stat().st_mtime < TMP_TTL:
                continue  # otro servidor la está descargando
        except OSError:
            continue
        shutil.rmtree(path, ignore_errors=True)


def _stamp() -> Path:
    return code_dir() / "revision.json"


def check(force: bool = False) -> Dict[str, Any]:
    """Revisa el repositorio y, si hay una versión mayor, la deja lista para el próximo inicio."""
    with _lock:
        return _check(force)


def _check(force: bool) -> Dict[str, Any]:
    status: Dict[str, Any] = {"version_en_uso": __version__}
    ready = installed()
    if ready is not None:
        status["version_descargada"] = ready.name
    try:
        if not force and time.time() - _stamp().stat().st_mtime < CHECK_EVERY:
            status["revisado"] = json.loads(_stamp().read_text(encoding="utf-8")).get("fecha")
            return status
    except (OSError, ValueError):
        pass
    try:
        code_dir().mkdir(parents=True, exist_ok=True)
        latest = remote_version()
        status["version_en_repositorio"] = latest
        # Se anota antes de descargar: si la versión nueva no arranca, se reintenta mañana
        # (o cuando el usuario lo pida), no en cada inicio.
        _stamp().write_text(json.dumps({"fecha": time.strftime("%Y-%m-%d %H:%M"), "version": latest}),
                            encoding="utf-8")
        newest_local = parse(ready.name) if ready else parse(__version__)
        if parse(latest) > newest_local and (force or not broken_marker(code_dir() / latest).exists()):
            # Una copia que el lanzador marcó como rota no se vuelve a bajar sola cada día
            # (al extraerla se borraría la marca); sí cuando el usuario lo pide.
            previous = ready
            ready = _extract(_get(ZIP_URL, 60), latest)
            status["version_descargada"] = ready.name
            _cleanup(ready, previous)
    except Exception as err:  # sin red, GitHub caído, zip malo: se sigue con lo que hay
        log.warning("no se pudo revisar actualizaciones: %s", err)
        status["error"] = f"{type(err).__name__}: {err}"
    if ready is not None and parse(ready.name) > parse(__version__):
        status["mensaje"] = (f"La versión {ready.name} está descargada y se usará al reiniciar "
                             "Claude (o al reconectar el servidor).")
    elif "error" not in status:
        status["mensaje"] = "Ya estás en la última versión."
    return status
