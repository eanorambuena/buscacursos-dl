"""Corre una receta (script .py) con límites: solo red a la UC y escritura en su carpeta.

Uso interno del servidor MCP (ver `recetas.py`):
    python -I -c "<agrega el paquete al path>; bc_scraper.sandbox.main()" receta.py [args...]

Los límites se aplican con un audit hook (PEP 578), que el script no puede quitar:
- red: solo hosts *.uc.cl (también a través del proxy del sistema, si lo hay);
- no se pueden lanzar otros programas, cargar librerías nativas ni usar ctypes;
- solo se puede escribir en la carpeta de recetas, en la temporal y en el caché del
  catálogo; no se pueden leer las carpetas personales del usuario.

Es una barrera para que el código no haga nada distinto de usar buscacursos-dl, no un
sandbox de sistema operativo: no aísla de código hecho a propósito para escapar.
"""
import os
import re
import runpy
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Set, Tuple
from urllib.parse import urlsplit

ALLOWED_DOMAIN = "uc.cl"
_BLOCKED_PREFIXES = ("subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork",
                     "os.forkpty", "os.startfile", "os.kill", "os.killpg", "pty.", "_winapi.CreateProcess",
                     "_winapi.OpenProcess", "_winapi.TerminateProcess",
                     "ctypes.", "os.add_dll_directory", "winreg.Create", "winreg.Delete",
                     "winreg.Set", "webbrowser.", "sqlite3.enable_load_extension",
                     "sqlite3.load_extension")
_BLOCKED_IMPORTS = {"ctypes", "_ctypes", "cffi"}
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
    allowed_ips: Set[str] = set()
    real_getaddrinfo = socket.getaddrinfo

    def name_allowed(host: Any) -> bool:
        name = host.decode("ascii", "replace") if isinstance(host, bytes) else host
        return host_allowed(name) or (isinstance(name, str) and name.lower() in proxies)

    def getaddrinfo(host, *args, **kwargs):  # recuerda las IP de los hosts permitidos
        result = real_getaddrinfo(host, *args, **kwargs)
        if name_allowed(host):
            allowed_ips.update(str(info[4][0]) for info in result)
        return result

    socket.getaddrinfo = getaddrinfo

    def deny(what: str) -> None:
        raise PermissionError(f"Bloqueado en recetas: {what}. Las recetas solo consultan la UC "
                              "con buscacursos-dl y escriben en su carpeta.")

    def check_write(path: Any) -> None:
        if path is None or isinstance(path, int):  # descriptor ya abierto
            return
        full = _norm(path)
        if _under(full, protected_roots) or not (_under(full, writable_roots) or full in writable_files):
            deny(f"escribir en {os.fsdecode(path)!r}")

    def check_read(path: Any) -> None:
        if path is None or isinstance(path, int):
            return
        full = _norm(path)
        if _under(full, private_roots) and not (_under(full, readable_roots) or full in writable_files):
            deny(f"leer {os.fsdecode(path)!r}")

    def hook(event: str, args: Tuple[Any, ...]) -> None:
        if event.startswith(_BLOCKED_PREFIXES):
            deny(event)
        elif event == "import":
            if args[0].partition(".")[0] in _BLOCKED_IMPORTS:
                deny(f"importar {args[0]}")
        elif event == "socket.getaddrinfo":
            if not name_allowed(args[0]):
                deny(f"conectarse a {args[0]!r}")
        elif event == "socket.connect":
            addr = args[1]
            ip = addr[0] if isinstance(addr, tuple) else addr
            if str(ip) not in allowed_ips:
                deny(f"conectarse a {ip!r}")
        elif event in ("socket.bind", "socket.sendto", "socket.sendmsg"):
            deny(event)
        elif event == "http.client.send":  # peticiones que pasan por un proxy
            data = args[1] if isinstance(args[1], (bytes, bytearray)) else b""
            match = _PROXIED_REQUEST.match(bytes(data[:300]))
            if match and not host_allowed(match.group(1) or match.group(2)):
                deny(f"conectarse a {(match.group(1) or match.group(2)).decode('ascii', 'replace')!r}")
        elif event == "urllib.Request":
            if not host_allowed(urlsplit(args[0]).hostname):
                deny(f"conectarse a {args[0]!r}")
        elif event == "open":
            path, mode, flags = args
            wants_write = (isinstance(mode, str) and any(c in mode for c in "wax+")) or \
                (isinstance(flags, int) and flags & _WRITE_FLAGS)
            (check_write if wants_write else check_read)(path)
        elif event == "sqlite3.connect":
            if args[0] not in (":memory:", "", b":memory:", b""):
                check_write(args[0])
        elif event in _WRITE_EVENTS:
            for path in args[:_WRITE_EVENTS[event]]:
                check_write(path)
        elif event in _READ_EVENTS:
            check_read(args[0] if args else None)

    sys.addaudithook(hook)


def main() -> None:
    from .catalog_cache import default_dir

    script, *argv = sys.argv[1:]
    cache = default_dir()
    package_dir = Path(__file__).resolve().parent.parent
    install(write_roots=[Path(script).resolve().parent, os.getcwd(), tempfile.gettempdir()],
            # el caché del catálogo: la carpeta (para crearla) y sus dos archivos
            write_files=[cache, cache / "catalogo.jsonl", cache / "catalogo.tmp"],
            private=[Path.home(), cache],
            protected=[cache / "codigo", package_dir],  # código que corre fuera del sandbox
            read_roots=[package_dir, sys.prefix, sys.base_prefix, sys.exec_prefix,
                        *(p for p in sys.path if p)])
    sys.argv = [script, *argv]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
