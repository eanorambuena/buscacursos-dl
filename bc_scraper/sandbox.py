"""Corre una receta (script .py) con límites: solo red a la UC y escritura en su carpeta.

Uso interno del servidor MCP (ver `recetas.py`):
    python -I -c "<agrega el paquete al path>; bc_scraper.sandbox.main()" receta.py [args...]

Los límites se aplican con un audit hook (PEP 578), que el script no puede quitar:
- red: solo hosts *.uc.cl (también a través del proxy del sistema, si lo hay);
- no se pueden lanzar otros programas, cargar librerías nativas ni usar ctypes;
- solo se puede escribir en la carpeta de recetas, en la temporal y en el archivo del
  caché del catálogo; no se pueden leer las carpetas personales del usuario.
- nada que contenga código que corre fuera del sandbox (el paquete y las copias que
  baja el actualizador) se puede mover, borrar ni cambiar de permisos.
- tampoco se puede llegar al estado del hook (gc, frames del sandbox, trazas).

Es una barrera para que el código no haga nada distinto de usar buscacursos-dl, no un
sandbox de sistema operativo: los audit hooks no fueron pensados para contener código
hecho a propósito para escapar, y lo que no tiene evento de auditoría no se ve (p. ej., con
un proxy del sistema, un socket escrito a mano puede pedirle al proxy otro host). Por eso
el cliente pide confirmación antes de ejecutar una receta.
"""
import os
import pathlib
import re
import runpy
import socket
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path
from types import TracebackType
from typing import Any, Iterable, Set, Tuple
from urllib.parse import unquote, urlsplit

ALLOWED_DOMAIN = "uc.cl"
_BLOCKED_PREFIXES = ("subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork",
                     "os.forkpty", "os.startfile", "os.kill", "os.killpg", "pty.", "_winapi.CreateProcess",
                     "_winapi.OpenProcess", "_winapi.TerminateProcess",
                     "ctypes.", "os.add_dll_directory", "winreg.Create", "winreg.Delete",
                     "winreg.Set", "webbrowser.", "sqlite3.enable_load_extension",
                     "sqlite3.load_extension",
                     # leer o cambiar el estado del hook, o ver lo que hace otro hilo
                     "gc.", "sys.settrace", "sys.setprofile", "sys._current_frames",
                     "sys._current_exceptions", "socket.gethostbyaddr", "socket.getnameinfo")
_BLOCKED_IMPORTS = {"ctypes", "_ctypes", "cffi", "gc", "_posixsubprocess", "_testcapi", "_xxsubinterpreters",
                    "_interpreters"}
_FRAME_ATTRS = {"tb_frame", "gi_frame", "cr_frame", "ag_frame", "f_back"}
_FRAME_EVENTS = ("sys._getframe", "sys._getframemodulename")
_PATH_TYPES = (pathlib.PosixPath, pathlib.WindowsPath, pathlib.PurePosixPath, pathlib.PureWindowsPath)
_HERE = os.path.normcase(os.path.abspath(__file__))
_WRITE_EVENTS = {"os.remove": 1, "os.rename": 2, "os.replace": 2, "os.rmdir": 1, "os.mkdir": 1,
                 "os.chmod": 1, "os.chown": 1, "os.symlink": 2, "os.link": 2, "os.truncate": 1,
                 "os.utime": 1, "shutil.rmtree": 1, "shutil.move": 2, "shutil.copytree": 2}
_READ_EVENTS = ("os.listdir", "os.scandir", "glob.glob")
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
# Primera línea de una petición HTTP a través de un proxy: CONNECT host:puerto o GET http://host/...
_PROXIED_REQUEST = re.compile(rb"^(?:CONNECT \[?([^\s\]/]+?)\]?:\d+ |[A-Z]+ https?://\[?([^\s\]/:?#]+))")


def host_allowed(host: Any) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    host = host.lower().rstrip(".")
    return host == ALLOWED_DOMAIN or host.endswith("." + ALLOWED_DOMAIN)


def _proxy_hosts() -> Set[str]:
    hosts = set()
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = os.environ.get(name)
        if value:
            hosts.add((urlsplit(value if "://" in value else "http://" + value).hostname or "").lower())
    hosts.discard("")
    return hosts


def _norm(path: Any) -> str:
    return os.path.normcase(os.path.realpath(os.fsdecode(path)))


def _roots(paths: Iterable[Any]) -> Tuple[str, ...]:
    return tuple(_norm(p).rstrip(os.sep) + os.sep for p in paths if p)


def _under(path: str, roots: Tuple[str, ...]) -> bool:
    return any((path + os.sep).startswith(root) for root in roots)


def _sqlite_path(database: Any) -> Any:
    """La ruta de una base SQLite, también si viene como URI `file:...` (None si es en memoria)."""
    if type(database) is bytes:
        database = os.fsdecode(database)
    if type(database) is not str:
        return database  # Path y afines: los revisa check_write
    if database.startswith("file:"):
        parts = urlsplit(database)
        if "mode=memory" in parts.query:
            return None
        database = unquote(parts.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", database):
            database = database[1:]
    return None if database in ("", ":memory:") else database


def install(write_roots: Iterable[Any], write_files: Iterable[Any] = (), private: Iterable[Any] = (),
            read_roots: Iterable[Any] = (), protected: Iterable[Any] = ()) -> None:
    """Instala los límites en este proceso. No se pueden quitar después.

    write_roots: carpetas donde se puede escribir. write_files: rutas sueltas donde
    también se puede (p. ej. el archivo del caché). private: carpetas que no se pueden
    leer, salvo lo que esté dentro de read_roots, write_roots o write_files. protected:
    carpetas donde nunca se escribe, aunque queden dentro de write_roots.
    """
    writable_roots = _roots(write_roots)
    writable_files = {_norm(f) for f in write_files}
    readable_roots = writable_roots + _roots(read_roots)
    private_roots = _roots(private)
    protected_roots = _roots(protected)
    proxies = _proxy_hosts()
    # IP de los hosts permitidos: el hook resuelve el nombre él mismo, así que solo entran
    # IP reales de *.uc.cl (o del proxy). Solo el hook guarda una referencia a este set.
    allowed_ips: Set[str] = set()
    inside = threading.local()  # el hook está corriendo en este hilo
    real_getaddrinfo = socket.getaddrinfo

    def name_allowed(host: Any) -> bool:
        if type(host) is bytes:  # tipos exactos: una subclase podría correr código aquí dentro
            host = host.decode("ascii", "replace")
        return type(host) is str and (host_allowed(host) or host.lower() in proxies)

    def remember(host: str, port: Any) -> None:
        for info in real_getaddrinfo(host, port if type(port) in (int, str) else None):
            allowed_ips.add(str(info[4][0]))

    def deny(what: str) -> None:
        raise PermissionError(f"Bloqueado en recetas: {what}. Las recetas solo consultan la UC "
                              "con buscacursos-dl y escriben en su carpeta.")

    def plain(path: Any) -> Any:
        """La ruta como str/bytes sin correr código de la receta (Path y afines, sí)."""
        if type(path) in (str, bytes, int) or path is None:
            return path
        if type(path) in _PATH_TYPES:  # exactos: una subclase podría cambiar __fspath__
            return trusted(os.fspath, path)
        deny(f"usar una ruta de tipo {type(path).__name__}")

    def check_write(path: Any, creating: bool = False) -> None:
        path = plain(path)
        if path is None or isinstance(path, int):  # descriptor ya abierto
            return
        full = _norm(path)
        # Una carpeta que contiene código protegido tampoco se mueve ni se borra: se podría
        # sacar a la temporal, cambiarle el código y devolverla. Crearla vacía, sí.
        holds_protected = not creating and any(root.startswith(full.rstrip(os.sep) + os.sep)
                                               for root in protected_roots)
        if holds_protected or _under(full, protected_roots) or \
                not (_under(full, writable_roots) or full in writable_files):
            deny(f"escribir en {os.fsdecode(path)!r}")

    def check_read(path: Any) -> None:
        path = plain(path)
        if path is None or isinstance(path, int):
            return
        full = _norm(path)
        if _under(full, private_roots) and not (_under(full, readable_roots) or full in writable_files):
            deny(f"leer {os.fsdecode(path)!r}")

    def trusted(fn: Any, *args: Any) -> Any:
        """Corre código del propio hook: los eventos que levante no se revisan."""
        inside.trusted = True
        try:
            return fn(*args)
        finally:
            inside.trusted = False

    def hook(event: str, args: Tuple[Any, ...]) -> None:
        if getattr(inside, "trusted", False):
            return
        busy = getattr(inside, "active", False)
        if busy and (event in _FRAME_EVENTS or (event == "object.__getattr__" and args[1] in _FRAME_ATTRS)):
            # código de la receta corriendo mientras el hook revisa algo: sus frames tienen el estado
            deny("inspeccionar el sandbox")
        inside.active = True
        try:
            check(event, args)
        finally:
            inside.active = busy

    def sandbox_frame(tb: Any) -> bool:
        if type(tb) is not TracebackType:
            return False
        return trusted(lambda: os.path.normcase(tb.tb_frame.f_code.co_filename) == _HERE)

    def check(event: str, args: Tuple[Any, ...]) -> None:
        if event.startswith(_BLOCKED_PREFIXES):
            deny(event)
        elif event == "import":
            if type(args[0]) is not str or args[0].partition(".")[0] in _BLOCKED_IMPORTS:
                deny(f"importar {args[0]!r}")
        elif event == "object.__getattr__":
            if args[1] == "tb_frame" and sandbox_frame(args[0]):
                deny("inspeccionar el sandbox")
        elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex"):
            if not name_allowed(args[0]):
                deny(f"conectarse a {args[0]!r}")
            if event == "socket.getaddrinfo":
                trusted(remember, args[0], args[1])
        elif event == "socket.connect":
            addr = args[1]
            ip = addr[0] if type(addr) is tuple and addr else addr
            if type(ip) is not str or ip not in allowed_ips:
                deny(f"conectarse a {ip!r}")
        elif event in ("socket.bind", "socket.sendto", "socket.sendmsg"):
            deny(event)
        elif event == "http.client.send":  # peticiones que pasan por un proxy
            data = args[1] if type(args[1]) in (bytes, bytearray) else b""
            match = _PROXIED_REQUEST.match(bytes(data[:300]))
            if match and not host_allowed(match.group(1) or match.group(2)):
                deny(f"conectarse a {(match.group(1) or match.group(2)).decode('ascii', 'replace')!r}")
        elif event == "urllib.Request":
            if type(args[0]) is not str or not host_allowed(urlsplit(args[0]).hostname):
                deny(f"conectarse a {args[0]!r}")
        elif event == "open":
            path, mode, flags = args
            wants_write = (type(mode) is str and any(c in mode for c in "wax+")) or \
                (type(flags) is int and flags & _WRITE_FLAGS)
            (check_write if wants_write else check_read)(path)
        elif event == "sqlite3.connect":
            check_write(_sqlite_path(args[0]))
        elif event == "sqlite3.connect/handle":  # ATTACH no tiene evento: se prohíbe en la conexión
            args[0].set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ATTACH
                                   else sqlite3.SQLITE_OK)
            if hasattr(args[0], "setlimit"):
                args[0].setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        elif event in _WRITE_EVENTS:
            for path in args[:_WRITE_EVENTS[event]]:
                check_write(path, creating=event == "os.mkdir")
        elif event in _READ_EVENTS:
            check_read(args[0] if args else None)

    # subprocess se puede importar (muchas librerías lo hacen), pero su fork_exec no tiene
    # evento de auditoría: se le quita, y _posixsubprocess ya no se puede volver a importar.
    import subprocess

    def no_fork_exec(*_: Any, **__: Any) -> None:
        deny("lanzar otros programas")

    if hasattr(subprocess, "_fork_exec"):
        subprocess._fork_exec = no_fork_exec
    sys.modules.pop("_posixsubprocess", None)
    sys.addaudithook(hook)


def main() -> None:
    from .catalog_cache import default_dir

    script, *argv = sys.argv[1:]
    cache = default_dir()
    package_dir = Path(__file__).resolve().parent.parent
    install(write_roots=[Path(script).resolve().parent, os.getcwd(), tempfile.gettempdir()],
            # el caché del catálogo: la carpeta (solo para crearla: contiene codigo/) y su archivo
            write_files=[cache, cache / "catalogo.jsonl"],
            private=[Path.home(), cache],
            protected=[cache / "codigo", package_dir],  # código que corre fuera del sandbox
            read_roots=[package_dir, sys.prefix, sys.base_prefix, sys.exec_prefix,
                        *(p for p in sys.path if p)])
    sys.argv = [script, *argv]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
