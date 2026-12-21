"""Recetas: scripts .py que el asistente escribe sobre buscacursos-dl y quedan guardados
en el computador del usuario para reusarlos.

Se guardan en `<caché>/recetas/` y corren en un proceso aparte, con los límites de
`sandbox.py`: red solo a la UC, y escritura solo en `salidas/` (su carpeta actual), la
temporal y el caché del catálogo, sin poder cambiar las recetas guardadas. Así una pregunta
nueva del usuario puede convertirse en una receta sin tener que publicar otra versión.
"""
import ast
import os
import re
import subprocess
import sys
import tempfile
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
    if name.startswith("_"):  # p. ej. _ultima: la usa el código suelto y no aparece en la lista
        raise ValueError(f"El nombre de una receta no puede empezar con '_': '{name}'.")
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


def _tail(f: Any) -> str:
    """El final de lo que la receta escribió en `f` (un archivo temporal, no la memoria)."""
    size = f.seek(0, os.SEEK_END)
    keep = MAX_OUTPUT * 4  # bytes de sobra para MAX_OUTPUT caracteres en UTF-8
    f.seek(max(0, size - keep))
    text = f.read().decode("utf-8", "replace")
    if size > keep:
        return f"[... {size - keep} bytes omitidos ...]\n" + text[-MAX_OUTPUT:]
    return _clip(text)


# Lo único del entorno del servidor que recibe una receta: lo que necesitan Python, el
# sistema y las consultas a la UC (proxy, certificados, BC_COOKIES). Nada de tokens ajenos.
_ENV_NAMES = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "TMPDIR",
              "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CACHE_HOME", "LANG", "LANGUAGE", "TZ",
              "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
              "BC_COOKIES"}


def _passed_on(name: str) -> bool:
    name = name.upper()
    return name in _ENV_NAMES or name.startswith("LC_") or name.endswith("_PROXY")


def _outputs() -> Path:
    """La carpeta donde corre la receta. Si una receta anterior la cambió por un archivo
    (puede borrar su propia carpeta) se vuelve a crear, y si le quitó los permisos se los
    devuelve."""
    workdir = directory() / "salidas"
    if not workdir.is_dir():
        workdir.unlink(missing_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt" and workdir.stat().st_mode & 0o700 != 0o700:
        workdir.chmod(workdir.stat().st_mode | 0o700)
    return workdir


def run(name: Optional[str] = None, code: Optional[str] = None, args: Sequence[str] = (),
        seconds: int = 120) -> Dict[str, Any]:
    """Corre una receta guardada (`name`) o código suelto (`code`) con los límites del sandbox."""
    seconds = max(1, min(int(seconds), MAX_SECONDS))
    if code is not None:
        compile(code, f"{SCRATCH}.py", "exec")
    else:
        script = _path(name or "")
        if not script.is_file():
            raise FileNotFoundError(f"No hay una receta '{name}'.")
    workdir = _outputs()
    if code is not None:
        # Un archivo por ejecución (dos a la vez no se pisan); al terminar queda como
        # _ultima.py, o se borra si no se puede mover.
        fd, name = tempfile.mkstemp(prefix=".suelta-", suffix=".py", dir=directory())
        script = Path(name)
    try:
        if code is not None:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(code)
        command = [sys.executable, "-I", "-X", "utf8", "-c", _LAUNCH, _PACKAGE_PARENT, str(script),
                   *map(str, args)]
        env = {k: v for k, v in os.environ.items() if _passed_on(k)}
        env["BC_CACHE_DIR"] = str(default_dir())
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                done = subprocess.run(command, cwd=workdir, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                      timeout=seconds, env=env,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired:
                stopped = f"La receta superó el tiempo máximo de {seconds} s y se detuvo."
                return {"codigo_salida": None, "salida": _tail(out), "error": f"{stopped}\n{_tail(err)}".strip(),
                        "carpeta": str(workdir)}
            return {"codigo_salida": done.returncode, "salida": _tail(out), "error": _tail(err),
                    "carpeta": str(workdir)}
    finally:
        if code is not None:
            try:
                os.replace(script, directory() / f"{SCRATCH}.py")
            except OSError:  # _ultima.py ocupada (Windows): al menos no queda el archivo suelto
                try:
                    script.unlink(missing_ok=True)
                except OSError:
                    pass


def cache_stamp() -> tuple:
    """Huella de los archivos del caché (ramos y programas), para saber si una receta los modificó."""
    stamps: List[Optional[tuple]] = []
    for name in ("catalogo.jsonl", "programas.jsonl"):
        try:
            stat = (default_dir() / name).stat()
            stamps.append((stat.st_mtime_ns, stat.st_size))
        except OSError:
            stamps.append(None)
    return tuple(stamps)

