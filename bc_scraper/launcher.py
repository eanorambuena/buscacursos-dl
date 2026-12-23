"""Punto de entrada del servidor MCP (comando `buscacursos-mcp` y extensión .mcpb).

Antes de cargar el servidor elige qué código usar: la versión más nueva que el
actualizador (`updater.py`) dejó descargada y verificada, o la que vino instalada.
Después revisa, en segundo plano y como mucho una vez al día, si hay otra versión.
Desactiva todo esto con la variable de entorno BC_AUTOUPDATE=0 (y por HTTP no se usa).
"""
import errno
import importlib
import os
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

from . import updater


def _forget_package() -> None:
    for name in [m for m in sys.modules if m == "bc_scraper" or m.startswith("bc_scraper.")]:
        del sys.modules[name]


def _load_server(auto: bool):
    """Importa bc_scraper.mcp_server de la copia descargada más nueva que arranque o,
    si ninguna arranca, de la que vino instalada."""
    newer = updater.installed() if auto else None
    tried = set()  # si no se pudo escribir la marca, installed() vuelve a dar la misma copia
    while newer is not None and newer not in tried:
        tried.add(newer)
        sys.path.insert(0, str(newer))
        _forget_package()
        try:
            return importlib.import_module("bc_scraper.mcp_server")
        except Exception as err:  # esta copia no arranca: se marca y se prueba la siguiente
            updater.mark_broken(newer, f"{type(err).__name__}: {err}")
            sys.path.remove(str(newer))
            _forget_package()
            newer = updater.installed()
    return importlib.import_module("bc_scraper.mcp_server")


STARTUP_GRACE = 60  # una copia que se cae antes de esto no arranca: se marca como fallida


# Cómo llega un cliente que cerró la conexión a través de anyio (sin importarlo aquí).
_CLOSED = {"BrokenResourceError", "ClosedResourceError", "EndOfStream"}
# Una tubería o conexión cerrada: EINVAL es como llega en Windows una tubería cerrada, y
# los winerror son ERROR_BROKEN_PIPE, ERROR_NO_DATA y ERROR_PIPE_NOT_CONNECTED.
_GONE_ERRNO = {getattr(errno, name) for name in ("EPIPE", "EINVAL", "ECONNRESET", "ECONNABORTED", "ESHUTDOWN")
               if hasattr(errno, name)}
_GONE_WINERROR = {109, 232, 233}


def _client_gone(err: BaseException) -> bool:
    """El cliente cerró la conexión (p. ej. se cerró Claude): no es culpa de la copia.
    Un archivo que falta o un permiso negado al partir sí es de la copia."""
    if isinstance(err, (ConnectionError, EOFError)) or type(err).__name__ in _CLOSED:
        return True
    if isinstance(err, OSError):
        return err.errno in _GONE_ERRNO or getattr(err, "winerror", None) in _GONE_WINERROR
    group = getattr(err, "exceptions", None)  # ExceptionGroup (anyio) en Python 3.11+
    return isinstance(group, tuple) and bool(group) and all(_client_gone(e) for e in group)


def main(argv: Optional[List[str]] = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    auto = os.environ.get("BC_AUTOUPDATE", "1") != "0" and "--http" not in args
    server = _load_server(auto)
    if auto:
        # El actualizador de la versión que quedó cargada (puede ser la nueva).
        fresh = importlib.import_module("bc_scraper.updater")
        threading.Thread(target=fresh.check, name="actualizar-buscacursos", daemon=True).start()
    started = time.monotonic()
    try:
        server.main(args)
    except Exception as err:
        # Importó pero se cae al partir: la próxima vez se usa la anterior (o la instalada).
        # `updater` es el instalado: se pregunta por el archivo del servidor que quedó cargado.
        copy = updater.copy_of(server.__file__) if auto else None
        if auto and copy is not None and not _client_gone(err) and \
                time.monotonic() - started < STARTUP_GRACE:
            updater.mark_broken(copy, f"{type(err).__name__}: {err}")
        raise


if __name__ == "__main__":
    main()
