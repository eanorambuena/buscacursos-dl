"""Corre una receta (script .py) con límites: solo red a la UC y escritura en su carpeta.

Uso interno del servidor MCP (ver `recetas.py`):
    python -I -c "<agrega el paquete al path>; bc_scraper.sandbox.main()" receta.py [args...]

Los límites se aplican con un audit hook (PEP 578), que el script no puede quitar:
- red: solo hosts *.uc.cl (también a través del proxy del sistema, si lo hay);
- no se pueden lanzar otros programas, cargar librerías nativas ni usar ctypes;
- solo se puede escribir en la carpeta de recetas, en la temporal y en el archivo del
  caché del catálogo; no se pueden leer las carpetas personales del usuario.
- nada que contenga código que corre fuera del sandbox (el paquete y las copias que
  baja el actualizador) se puede mover, borrar ni cambiar de permisos;
- no se pueden crear enlaces, FIFOs ni nodos, usar dir_fd, ni cambiar archivos por su
  descriptor (por eso shutil.rmtree y os.fwalk no funcionan dentro de una receta);
- en Windows, CopyFile2 (shutil.copy2, move y copytree) se revisa como lectura y escritura, y no se pueden
  abrir archivos con _winapi.CreateFile ni crear junctions.
- tampoco se puede llegar al estado del hook (gc, frames del sandbox, trazas).

Es una barrera para que el código no haga nada distinto de usar buscacursos-dl, no un
sandbox de sistema operativo: los audit hooks no fueron pensados para contener código
hecho a propósito para escapar, y lo que no tiene evento de auditoría no se ve (p. ej., con
un proxy del sistema, un socket escrito a mano puede pedirle al proxy otro host, y una
conexión SQLite creada sin sqlite3.connect (p. ej. con sqlite3.Connection(...)) o a la
que se le quita el autorizador puede volver a usar ATTACH, y un módulo posix armado de
nuevo con _imp.create_builtin trae mkfifo y mknod). Por eso el cliente pide
confirmación antes de ejecutar una receta.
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
                     "_winapi.OpenProcess", "_winapi.TerminateProcess", "_winapi.CreateFile",
                     "_winapi.CreateJunction", "_winapi.CreateNamedPipe",
                     "ctypes.", "os.add_dll_directory", "winreg.Create", "winreg.Delete",
                     "winreg.Set", "webbrowser.", "sqlite3.enable_load_extension",
                     "sqlite3.load_extension",
                     # leer o cambiar el estado del hook, o ver lo que hace otro hilo
                     "gc.", "sys.settrace", "sys.setprofile", "sys._current_frames",
                     "sys._current_exceptions", "socket.gethostbyaddr", "socket.getnameinfo",
                     # un enlace hace que lo que escribe el servidor (fuera del sandbox) caiga en otro lado
                     "os.symlink", "os.link")
# posix/nt ya están cargados (os los usa); volver a cargarlos traería mkfifo y mknod de vuelta.
_BLOCKED_IMPORTS = {"ctypes", "_ctypes", "cffi", "gc", "_posixsubprocess", "_testcapi", "_xxsubinterpreters",
                    "_interpreters", "posix", "nt"}
_FRAME_ATTRS = {"tb_frame", "gi_frame", "cr_frame", "ag_frame", "f_back"}
_FRAME_EVENTS = ("sys._getframe", "sys._getframemodulename")
_PATH_TYPES = (pathlib.PosixPath, pathlib.WindowsPath, pathlib.PurePosixPath, pathlib.PureWindowsPath)
_HERE = os.path.normcase(os.path.abspath(__file__))
_WRITE_EVENTS = {"os.remove": 1, "os.rename": 2, "os.replace": 2, "os.rmdir": 1, "os.mkdir": 1,
                 "os.chmod": 1, "os.chown": 1, "os.truncate": 1, "os.chflags": 1, "os.setxattr": 1,
                 "os.removexattr": 1,
                 "os.utime": 1, "shutil.rmtree": 1, "shutil.move": 2, "shutil.copytree": 2}
# Posición de los argumentos dir_fd en cada evento (-1 si no se dio). Una ruta relativa a
# un descriptor de carpeta no se puede revisar contra la carpeta de trabajo: no se permite.
_DIR_FD_ARGS = {"os.remove": (1,), "os.rmdir": (1,), "os.mkdir": (2,), "os.chmod": (2,),
                "os.chown": (3,), "os.rename": (2, 3), "os.replace": (2, 3), "os.utime": (3,)}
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
    full = os.path.normcase(os.path.realpath(os.fsdecode(path)))
    # normcase no cambia nada en macOS, pero APFS no distingue mayúsculas por omisión.
    return full.lower() if sys.platform == "darwin" else full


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


def _absolute_open(real_open: Any) -> Any:
    """os.open con una ruta relativa se bloquea (el evento no trae dir_fd); sin dir_fd, la
    ruta se vuelve absoluta antes, así Path("x").touch() sigue funcionando. Fuera de
    install: la receta ve esta función y no puede llegar al estado del hook desde ella."""
    def os_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: Any = None) -> int:
        if dir_fd is None and type(path) in (str, bytes, *_PATH_TYPES):
            path = os.path.abspath(os.fspath(path))  # tipos exactos: su __fspath__ es el de pathlib
        return real_open(path, flags, mode, dir_fd=dir_fd)
    return os_open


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
    pair_code = getattr(socket.socketpair, "__code__", None)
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

    def check_write(path: Any, creating: bool = False, fd_ok: bool = False) -> None:
        path = plain(path)
        if path is None:
            return
        if isinstance(path, int):  # un descriptor: open() lo acepta (ya se revisó al abrirlo)
            if fd_ok:
                return
            deny("cambiar un archivo a través de su descriptor")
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

    def called_from(code: Any) -> bool:
        """El primer frame fuera del sandbox es de `code` (los frames no se pueden falsificar)."""
        frame = sys._getframe(1)
        while frame is not None and os.path.normcase(frame.f_code.co_filename) == _HERE:
            frame = frame.f_back
        return frame is not None and frame.f_code is code

    def loopback_pair(event: str, args: Tuple[Any, ...]) -> bool:
        """El bind y el connect a la propia máquina con que socket.socketpair (lo usa
        asyncio) arma el par en Windows, donde no hay socketpair nativo."""
        addr = args[1] if len(args) > 1 else None
        return event in ("socket.bind", "socket.connect") and pair_code is not None and \
            type(addr) is tuple and len(addr) >= 2 and addr[0] in ("127.0.0.1", "::1") and \
            type(addr[1]) is int and (event == "socket.connect" or addr[1] == 0) and \
            trusted(called_from, pair_code)

    def check(event: str, args: Tuple[Any, ...]) -> None:
        if loopback_pair(event, args):
            return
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
            # os.open (mode None) acepta dir_fd, que este evento no trae: con una ruta relativa
            # no se sabe a qué carpeta apunta. Las absolutas ignoran dir_fd.
            if mode is None and type(path) in (str, bytes) and not os.path.isabs(path):
                deny(f"usar os.open con la ruta relativa {os.fsdecode(path)!r} (usa una absoluta)")
            wants_write = (type(mode) is str and any(c in mode for c in "wax+")) or \
                (type(flags) is int and flags & _WRITE_FLAGS)
            if wants_write:
                check_write(path, fd_ok=True)
            else:
                check_read(path)
        elif event == "_winapi.CopyFile2":  # shutil.copy2 en Windows: no pasa por open()
            check_read(args[0])
            check_write(args[1])
        elif event == "sqlite3.connect":
            check_write(_sqlite_path(args[0]))
        elif event in _WRITE_EVENTS:
            if any(type(args[i]) is not int or args[i] != -1 for i in _DIR_FD_ARGS.get(event, ())
                   if i < len(args) and args[i] is not None):
                deny(f"{event} con dir_fd")
            for path in args[:_WRITE_EVENTS[event]]:
                check_write(path, creating=event == "os.mkdir")
        elif event in _READ_EVENTS:
            check_read(args[0] if args else None)

    # subprocess se puede importar (muchas librerías lo hacen), pero su fork_exec no tiene
    # evento de auditoría: se le quita, y _posixsubprocess ya no se puede volver a importar.
    import subprocess

    def no_fork_exec(*_: Any, **__: Any) -> None:
        deny("lanzar otros programas")

    # ATTACH (y VACUUM INTO, que lo usa) escribe y lee archivos sin evento de auditoría:
    # las conexiones que abre sqlite3.connect lo traen prohibido. El evento
    # sqlite3.connect/handle llega antes de que la conexión esté lista para esto.
    import sqlite3.dbapi2

    real_connect = sqlite3.connect
    Connection = sqlite3.Connection

    def connect(*a: Any, **kw: Any) -> sqlite3.Connection:
        db = real_connect(*a, **kw)
        # Los métodos de la clase base: una factory= podría reemplazarlos.
        Connection.set_authorizer(db, lambda action, *_: sqlite3.SQLITE_DENY
                                  if action == sqlite3.SQLITE_ATTACH else sqlite3.SQLITE_OK)
        if hasattr(Connection, "setlimit"):
            Connection.setlimit(db, sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        return db

    sqlite3.connect = sqlite3.dbapi2.connect = connect

    os.open = _absolute_open(os.open)


    # mkfifo y mknod no tienen evento de auditoría: crean archivos en cualquier carpeta.
    def no_node(*_: Any, **__: Any) -> None:
        deny("crear FIFOs o nodos")

    for module in (os, sys.modules.get("posix")):
        for name in ("mkfifo", "mknod"):
            if module is not None and hasattr(module, name):
                setattr(module, name, no_node)

    # Lo que se deja en módulos que la receta ve no puede cerrar sobre el estado del hook
    # (inside, trusted, los sets): solo sobre deny y las funciones originales.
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
