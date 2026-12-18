"""Punto de entrada del servidor MCP (comando `buscacursos-mcp` y extensión .mcpb).

Antes de cargar el servidor elige qué código usar: la versión más nueva que el
actualizador (`updater.py`) dejó descargada y verificada, o la que vino instalada.
Después revisa, en segundo plano y como mucho una vez al día, si hay otra versión.
Desactiva todo esto con la variable de entorno BC_AUTOUPDATE=0 (y por HTTP no se usa).
"""
import importlib
import os
import sys
import threading
from typing import List, Optional

from . import updater


def _forget_package() -> None:
    for name in [m for m in sys.modules if m == "bc_scraper" or m.startswith("bc_scraper.")]:
        del sys.modules[name]


def _load_server(auto: bool):
    """Importa bc_scraper.mcp_server de la copia descargada más nueva que arranque o,
    si ninguna arranca, de la que vino instalada."""
    newer = updater.installed() if auto else None
    while newer is not None:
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


def main(argv: Optional[List[str]] = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    auto = os.environ.get("BC_AUTOUPDATE", "1") != "0" and "--http" not in args
    server = _load_server(auto)
    if auto:
        # El actualizador de la versión que quedó cargada (puede ser la nueva).
        fresh = importlib.import_module("bc_scraper.updater")
        threading.Thread(target=fresh.check, name="actualizar-buscacursos", daemon=True).start()
    server.main(args)


if __name__ == "__main__":
    main()
