"""Recetas: scripts .py que el asistente escribe sobre buscacursos-dl y quedan guardados
en el computador del usuario para reusarlos.

Se guardan en `<caché>/recetas/` y corren en un proceso aparte, con los límites de
`sandbox.py` (red solo a la UC, escritura solo en su carpeta). Así una pregunta nueva
del usuario puede convertirse en una receta sin tener que publicar otra versión.
"""
import ast
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .catalog_cache import default_dir

NAME = re.compile(r"[a-z0-9_]{1,40}")
SCRATCH = "_ultima"  # código suelto: se guarda aquí para que el usuario pueda verlo
MAX_OUTPUT = 20000
MAX_SECONDS = 600
_PACKAGE_PARENT = str(Path(__file__).resolve().parent.parent)
_LAUNCH = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
           "from bc_scraper import sandbox; sandbox.main()")


def directory() -> Path:
    return default_dir() / "recetas"


def _path(name: str) -> Path:
    if not NAME.fullmatch(name):
        raise ValueError(f"Nombre de receta inválido: '{name}'. Usa minúsculas, dígitos y _ (máx. 40).")
    return directory() / f"{name}.py"


def describe(code: str) -> str:
    try:
        doc = ast.get_docstring(ast.parse(code)) or ""
    except SyntaxError:
        return "(no compila)"
    return doc.strip().splitlines()[0] if doc.strip() else ""


def listing() -> List[Dict[str, Any]]:
    folder = directory()
    if not folder.is_dir():
        return []
    result = []
    for path in sorted(folder.glob("*.py")):
        if path.stem == SCRATCH or not NAME.fullmatch(path.stem):
            continue
        result.append({"nombre": path.stem, "descripcion": describe(path.read_text(encoding="utf-8")),
                       "modificada": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")})
    return result


def read(name: str) -> str:
    path = _path(name)
    if not path.is_file():
        raise FileNotFoundError(f"No hay una receta '{name}'.")
    return path.read_text(encoding="utf-8")


def save(name: str, code: str, replace: bool = False) -> Path:
    path = _path(name)
    compile(code, f"{name}.py", "exec")  # SyntaxError si no compila
    if path.exists() and not replace:
        raise FileExistsError(f"Ya existe la receta '{name}'.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code, encoding="utf-8", newline="\n")
    return path


def _clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    return f"[... {len(text) - MAX_OUTPUT} caracteres omitidos ...]\n" + text[-MAX_OUTPUT:]


def run(name: Optional[str] = None, code: Optional[str] = None, args: Sequence[str] = (),
        seconds: int = 120) -> Dict[str, Any]:
    """Corre una receta guardada (`name`) o código suelto (`code`) con los límites del sandbox."""
    if code is not None:
        compile(code, f"{SCRATCH}.py", "exec")
        script = directory() / f"{SCRATCH}.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(code, encoding="utf-8", newline="\n")
    else:
        script = _path(name or "")
        if not script.is_file():
            raise FileNotFoundError(f"No hay una receta '{name}'.")
    workdir = directory() / "salidas"
    workdir.mkdir(parents=True, exist_ok=True)
    seconds = max(1, min(int(seconds), MAX_SECONDS))
    command = [sys.executable, "-I", "-X", "utf8", "-c", _LAUNCH, _PACKAGE_PARENT, str(script), *map(str, args)]
    try:
        done = subprocess.run(command, cwd=workdir, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=seconds,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as err:
        out = err.stdout.decode("utf-8", "replace") if isinstance(err.stdout, bytes) else (err.stdout or "")
        return {"codigo_salida": None, "salida": _clip(out),
                "error": f"La receta superó el tiempo máximo de {seconds} s y se detuvo."}
    return {"codigo_salida": done.returncode, "salida": _clip(done.stdout), "error": _clip(done.stderr),
            "carpeta": str(workdir)}


def cache_stamp() -> Optional[tuple]:
    """Huella del archivo del caché, para saber si una receta lo modificó."""
    try:
        stat = (default_dir() / "catalogo.jsonl").stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)

