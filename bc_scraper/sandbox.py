"""Corre una receta (script .py) con límites: solo red a la UC y escritura en sus salidas.

Uso interno del servidor MCP (ver `recetas.py`):
    python -I -c "<agrega el paquete al path>; bc_scraper.sandbox.main()" receta.py [args...]

Los límites se aplican con un audit hook (PEP 578), que el script no puede quitar:
- red: solo hosts *.uc.cl (también a través del proxy del sistema, si lo hay);
- no se pueden lanzar otros programas; solo se cargan los módulos nativos de una lista
  blanca (_NATIVE_ALLOWED: casi todos los de la biblioteca estándar y las dependencias que
  buscacursos-dl usa), así que no hay ctypes, cffi, tkinter, readline, curses, mmap,
  dbm nativo ni _testinternalcapi;
- solo se puede escribir en la carpeta actual (salidas/ dentro de la de recetas: las
  recetas guardadas y el Python que corre no se tocan), en la temporal y en el archivo
  del caché del catálogo; no se pueden leer las carpetas personales del usuario ni, en
  Linux, /proc de otros procesos; tampoco se puede cambiar de carpeta (os.chdir), para
  que una ruta relativa no cambie de sentido entre la revisión y el uso.
- nada que contenga código que corre fuera del sandbox (el paquete y las copias que
  baja el actualizador) se puede mover, borrar ni cambiar de permisos;
- no se pueden crear enlaces, FIFOs ni nodos, usar dir_fd, ni cambiar archivos por su
  descriptor (shutil.rmtree y TemporaryDirectory sí funcionan: usan rutas; os.fwalk no);
- tampoco se puede cargar código nativo por fuera de import (_imp.create_builtin pasa por
  el hook, y _imp.create_dynamic no acepta archivos de las carpetas donde se escribe), ni
  abrir subintérpretes (no tienen el hook);
- en Windows, CopyFile2 (shutil.copy2, move y copytree) se revisa como lectura y escritura, y no se pueden
  abrir archivos con _winapi.CreateFile ni crear junctions.
- tampoco se puede llegar al estado del hook (gc, frames del sandbox, trazas): el gc se
  apaga durante toda la receta y el hook nunca suelta la última referencia a un objeto
  de la receta (un __del__ que corriera dentro del hook podría subir por f_back, que no
  tiene evento de auditoría), y signal.signal solo acepta SIG_DFL,
  SIG_IGN y default_int_handler (un manejador en Python podría interrumpir el hook);
- sys.remote_exec (3.14) y fcntl.ioctl están bloqueados.
- conexiones locales solo a sockets TCP que la misma receta dejó escuchando (socketpair
  y asyncio en Windows). En Windows asyncio usa el loop con selectores: el de proactor se
  conecta por _overlapped, que no tiene eventos de auditoría.
- en las peticiones de http.client (requests incluido) el encabezado Host también tiene
  que ser de la UC.

El hook no depende de nada que la receta pueda reemplazar: usa sus propias copias de
builtins, de os y de sus funciones (cambiar os.path.realpath, builtins.getattr o
sandbox.host_allowed no lo afecta), resuelve DNS con la función en C y nunca llama
métodos de los objetos que recibe (solo acepta str y bytes de verdad). Por eso open,
io.open, las funciones de os y sqlite3.connect convierten un Path a str antes de llegar
al hook; en lo demás hay que pasar las rutas como str.

Es una barrera para que el código no haga nada distinto de usar buscacursos-dl, no un
sandbox de sistema operativo: los audit hooks no fueron pensados para contener código
hecho a propósito para escapar (cada revisión encontró caminos nuevos, y bytecode
armado a mano puede saltarse lo que el intérprete no audita), y lo que no tiene evento
de auditoría no se ve (p. ej., con
un proxy del sistema, un socket escrito a mano puede pedirle al proxy otro host; uno que
se conecta a una IP de la UC compartida con otros sitios (p. ej. un CDN) puede pedir otro
sitio con su propio TLS (SNI) o su propio Host; y una conexión SQLite creada sin
sqlite3.connect (p. ej. con sqlite3.Connection(...)) o a la que se le quita el
autorizador puede volver a usar ATTACH). Por eso el cliente pide confirmación antes de
ejecutar una receta.
"""
import _imp
import _signal
import _socket
import builtins
import os
import runpy
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path
from types import CellType, FunctionType, ModuleType, SimpleNamespace, TracebackType
from typing import Any, Dict, Iterable, Tuple
from urllib.parse import urlsplit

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
                     # un subintérprete no tiene este hook (3.12; en 3.13+ no hay evento: ver install)
                     "cpython.PyInterpreterState_New",
                     # un enlace hace que lo que escribe el servidor (fuera del sandbox) caiga en otro lado
                     "os.symlink", "os.link",
                     # 3.14: hace que otro proceso de Python (el servidor) corra un archivo
                     "sys.remote_exec",
                     # TIOCSTI escribe en la terminal como si se tecleara
                     "fcntl.ioctl",
                     # el hook revisa las rutas relativas con la carpeta actual: no puede cambiar
                     "os.chdir")
# posix/nt ya están cargados (os los usa); volver a cargarlos traería mkfifo y mknod de vuelta.
# _overlapped (Windows) conecta sockets sin eventos de auditoría.
_BLOCKED_IMPORTS = frozenset({"ctypes", "_ctypes", "cffi", "gc", "_posixsubprocess", "_testcapi",
                              "_xxsubinterpreters", "_interpreters", "posix", "nt", "_imp",
                              "_overlapped"})
# Los únicos módulos nativos que se pueden cargar (de los que ya están cargados al
# empezar, ninguno da algo peligroso): los que solo calculan o leen y escriben por las
# funciones con eventos de auditoría. Fuera quedan, p. ej., _ctypes y _cffi_backend
# (llaman a C), _tkinter (Tcl lanza programas y abre archivos), readline, _dbm y _gdbm
# (escriben archivos sin evento), _testinternalcapi (subintérpretes), _signal (el
# manejador original recibe el frame del hook), mmap, _curses y _posixsubprocess.
_NATIVE_ALLOWED = frozenset({
    "_abc", "_ast", "_asyncio", "_bisect", "_blake2", "_bz2", "_codecs", "_codecs_cn", "_codecs_hk",
    "_codecs_iso2022", "_codecs_jp", "_codecs_kr", "_codecs_tw", "_collections", "_contextvars", "_csv",
    "_datetime", "_decimal", "_elementtree", "_functools", "_hashlib", "_heapq", "_hmac", "_io", "_json",
    "_locale", "_lzma", "_md5", "_multibytecodec", "_opcode", "_operator", "_pickle", "_queue", "_random",
    "_sha1", "_sha2", "_sha256", "_sha3", "_sha512", "_socket", "_sqlite3", "_sre", "_ssl", "_stat",
    "_statistics", "_string", "_struct", "_suggestions", "_symtable", "_sysconfig", "_thread", "_tokenize",
    "_types", "_typing", "_uuid", "_warnings", "_weakref", "_zoneinfo", "_zstd", "array", "atexit",
    "binascii", "cmath", "errno", "fcntl", "grp", "itertools", "math", "pwd", "pyexpat", "select",
    "termios", "time", "unicodedata", "zlib",
    "_scproxy",  # macOS: el proxy del sistema
    "_winapi", "msvcrt", "winreg", "_wmi",  # Windows: subprocess, mimetypes, urllib y platform
    # de las dependencias: charset_normalizer (requests; md__mypyc en las 3.4.x) y pydantic_core
    # y rpds (los usa el servidor; mcp en sí no carga en una receta: cryptography queda fuera)
    "charset_normalizer.md", "charset_normalizer.md__mypyc", "charset_normalizer.cd",
    "pydantic_core._pydantic_core", "rpds.rpds"})
_FRAME_ATTRS = frozenset({"tb_frame", "gi_frame", "cr_frame", "ag_frame", "f_back"})
_FRAME_EVENTS = ("sys._getframe", "sys._getframemodulename")
_WRITE_EVENTS = {"os.remove": 1, "os.rename": 2, "os.replace": 2, "os.rmdir": 1, "os.mkdir": 1,
                 "os.chmod": 1, "os.chown": 1, "os.truncate": 1, "os.chflags": 1, "os.setxattr": 1,
                 "os.removexattr": 1,
                 "os.utime": 1, "shutil.rmtree": 1, "shutil.move": 2, "shutil.copytree": 2}
# Eventos de funciones en Python que después llaman a os.* (revisadas una por una): una
# ruta que no es str ni bytes se deja pasar aquí y se revisa en esas llamadas.
_PYTHON_LEVEL = ("shutil.rmtree", "shutil.move", "shutil.copytree", "glob.glob")
# Posición de los argumentos dir_fd en cada evento (-1 si no se dio). Una ruta relativa a
# un descriptor de carpeta no se puede revisar contra la carpeta de trabajo: no se permite.
_DIR_FD_ARGS = {"os.remove": (1,), "os.rmdir": (1,), "os.mkdir": (2,), "os.chmod": (2,),
                "os.chown": (3,), "os.rename": (2, 3), "os.replace": (2, 3), "os.utime": (3,)}
_READ_EVENTS = ("os.listdir", "os.scandir", "glob.glob")
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_LOOPBACK = ("127.0.0.1", "::1")
_FS_ENCODING = sys.getfilesystemencoding()
_FS_ERRORS = sys.getfilesystemencodeerrors()
_FOLD_CASE = sys.platform == "darwin"  # normcase no cambia nada en macOS, pero APFS no distingue mayúsculas
_WINDOWS = os.name == "nt"
_HEX = "0123456789abcdefABCDEF"
_FD = object()  # una ruta que es un descriptor de archivo
_PRIVATE_SPACES: Tuple[Dict[str, Any], ...] = ()  # en el hook: sus globales y las de sus copias de os


# Todo lo que sigue hasta install() corre dentro del hook, con una copia propia de builtins
# y de os (ver _private_globals): la receta puede reemplazar funciones de módulos y de
# clases (eso no tiene evento de auditoría), pero no las que usa el hook. Por lo mismo,
# aquí solo se trabaja con tipos exactos (str, bytes, int, tuple): con una subclase, hasta
# un == o un `in` corre código de la receta.

def host_allowed(host: Any) -> bool:
    if type(host) is bytes:
        host = host.decode("ascii", "replace")
    if type(host) is not str or not host.isascii():
        return False
    host = host.lower().rstrip(".")
    return host == ALLOWED_DOMAIN or host.endswith("." + ALLOWED_DOMAIN)


def _decode(path: Any) -> str:
    return path.decode(_FS_ENCODING, _FS_ERRORS) if type(path) is bytes else path


def _norm(path: Any) -> str:
    full = os.path.normcase(os.path.realpath(_decode(path)))
    return full.lower() if _FOLD_CASE else full


def _roots(paths: Iterable[Any]) -> Tuple[str, ...]:
    return tuple(_norm(p).rstrip(os.sep) + os.sep for p in paths if p)


def _under(path: str, roots: Tuple[str, ...]) -> bool:
    return any((path + os.sep).startswith(root) for root in roots)


def _unquote(text: str) -> str:
    """%HH → byte, como lo hace SQLite con las URI (sin urllib, que la receta puede cambiar)."""
    pieces = text.split("%")
    out = [pieces[0].encode("utf-8", "surrogateescape")]
    for piece in pieces[1:]:
        if len(piece) >= 2 and piece[0] in _HEX and piece[1] in _HEX:
            out.append(bytes((int(piece[:2], 16),)) + piece[2:].encode("utf-8", "surrogateescape"))
        else:
            out.append(b"%" + piece.encode("utf-8", "surrogateescape"))
    return b"".join(out).decode("utf-8", "surrogateescape")


def _sqlite_paths(database: Any) -> Tuple[Any, ...]:
    """Los archivos que puede abrir sqlite3.connect(database): el nombre tal cual y, si es una
    URI `file:` (el evento no dice si se pidió uri=True), también su ruta. En 3.10 llega en bytes."""
    database = _decode(database)
    if type(database) is not str:
        return (database,)
    paths = () if database in ("", ":memory:") else (database,)
    if database.startswith("file:"):
        path, _, query = database[5:].partition("#")[0].partition("?")
        modes = [_unquote(p.partition("=")[2]) for p in query.split("&") if _unquote(p.partition("=")[0]) == "mode"]
        if modes and all(m == "memory" for m in modes):
            return paths
        if path.startswith("//"):  # file://localhost/ruta o file:///ruta
            path = "/" + path[2:].partition("/")[2]
        path = _unquote(path)
        if _WINDOWS and len(path) > 2 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        paths += (path,) if path else ()
    return paths


def _url_host(url: str) -> Any:
    netloc = url.partition("://")[2]
    for end in "/?#":
        netloc = netloc.partition(end)[0]
    netloc = netloc.rpartition("@")[2]
    return netloc[1:].partition("]")[0] if netloc.startswith("[") else netloc.partition(":")[0]


def _proxied_host(data: bytes) -> Any:
    """El host de una petición HTTP a un proxy: CONNECT host:puerto o GET http://host/..."""
    method, _, rest = data.lstrip(b"\r\n").partition(b" ")
    target = rest.lstrip(b" ").partition(b" ")[0]
    if method.upper() == b"CONNECT":
        host = target.rpartition(b":")[0]
        return host[1:-1] if host.startswith(b"[") and host.endswith(b"]") else host
    if b"://" in target:  # GET http://host/... (o cualquier otro esquema)
        return _url_host(target.decode("ascii", "replace")).encode("ascii", "replace")
    return None


def _host_headers(data: bytes) -> Tuple[bytes, ...]:
    """Los valores del encabezado Host de una petición HTTP/1 (sin el puerto)."""
    head = data.lstrip(b"\r\n")
    end = head.find(b"\n\r\n")
    if end < 0:
        end = head.find(b"\n\n")
    lines = (head if end < 0 else head[:end + 1]).split(b"\n")
    if not lines[0].rstrip(b"\r").upper().endswith((b" HTTP/1.1", b" HTTP/1.0")):
        return ()
    hosts: Tuple[bytes, ...] = ()
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"host":
            value = value.strip()
            hosts += (value[1:].partition(b"]")[0] if value.startswith(b"[") else value.partition(b":")[0],)
    return hosts


def _make_hook(config: Dict[str, Any]) -> Any:
    writable_roots = _roots(config["write_roots"])
    writable_files = {_norm(f) for f in config["write_files"]}
    readable_roots = writable_roots + _roots(config["read_roots"])
    private_roots = _roots(config["private"])
    protected_roots = _roots(config["protected"])
    # Una carpeta de escritura dentro de una protegida sigue siendo de escritura (salidas/
    # dentro de la carpeta de recetas); el resto de la protegida, no.
    carve_outs = tuple(root for root in writable_roots if _under(root[:-1], protected_roots))
    proxies = frozenset(config["proxies"])
    raw_getaddrinfo = config["getaddrinfo"]  # el de _socket (en C): no pasa por socket.py
    getsockname = config["getsockname"]  # _socket.socket.getsockname: una subclase no lo cambia
    getsockopt = config["getsockopt"]
    sol_socket, so_type, sock_stream = config["so_type"]
    create_builtin = config["create_builtin"]  # el _imp.create_builtin original: solo lo tiene el hook
    namespace = config["namespace"]  # SimpleNamespace (en C): su .name no se puede cambiar
    set_signal = config["signal"]  # el _signal.signal original: solo lo tiene el hook
    default_handler = config["default_handler"]  # signal.default_int_handler (en C: no guarda el frame)
    here = config["here"]
    str_copy = str.__str__  # una subclase de str como str exacto, sin correr su código
    # IP de los hosts permitidos: el hook resuelve el nombre él mismo, así que solo entran
    # IP reales de *.uc.cl (o del proxy). Nada fuera del hook tiene una referencia a esto.
    allowed_ips = set()
    # Sockets de la receta escuchando en la propia máquina. Referencias fuertes, y nunca se
    # sacan: si el hook soltara la última (otro hilo soltó la suya), su __del__ correría aquí.
    listening = []
    inside = config["local"]()  # en este hilo: el hook está corriendo / lo que pidió él mismo

    class Denied(Exception):  # aquí dentro: la receta no la alcanza ni la puede cambiar
        pass

    class DeniedImport(Denied):  # sale como ModuleNotFoundError: lo que esperan los import opcionales
        pass

    class DeniedSignal(Denied):  # sale como ValueError: lo que espera asyncio si no hay señales
        pass

    def deny_import(name: Any) -> None:
        raise DeniedImport(f"Bloqueado en recetas: importar {show(name)}.")

    def deny(what: str) -> None:
        raise Denied(f"Bloqueado en recetas: {what}. Las recetas solo consultan la UC "
                     "con buscacursos-dl y escriben en su carpeta de salidas.")

    def show(value: Any) -> str:
        return repr(value) if type(value) is str or type(value) is bytes else "<objeto>"

    def name_allowed(host: Any) -> bool:
        if type(host) is bytes:
            host = host.decode("ascii", "replace")
        return type(host) is str and host.isascii() and (host_allowed(host) or host.lower() in proxies)

    def remember(host: str, port: Any) -> None:
        if type(port) is not int and not (type(port) is str and port.isascii()):
            port = None
        # bytes: con un str, getaddrinfo pasa por el códec idna, que está en Python.
        query = host.encode("ascii")
        inside.resolving = query  # el evento que levanta esta llamada es del propio hook
        try:
            for info in raw_getaddrinfo(query, port):
                if type(info[4][0]) is str:
                    allowed_ips.add(info[4][0])
        except OSError:  # el nombre no existe: la llamada de la receta da el error de siempre
            pass
        finally:
            inside.resolving = None

    def plain(path: Any, lenient: bool = False) -> Any:
        """La ruta como str o bytes exactos (o _FD), sin correr código de la receta."""
        kind = type(path)
        if kind is str or kind is bytes or path is None:
            return path
        if kind is int or issubclass(kind, int):
            return _FD
        if issubclass(kind, str):
            return str_copy(path)
        if lenient:
            return None
        deny("usar como ruta algo que no es str ni bytes aquí (pásala como str(ruta))")

    def locked(full: str) -> bool:
        """Bajo una carpeta protegida: la receta no lo escribe."""
        return _under(full, protected_roots) and not _under(full, carve_outs)

    def check_write(path: Any, creating: bool = False, fd_ok: bool = False, lenient: bool = False) -> None:
        path = plain(path, lenient)
        if path is None:
            return
        if path is _FD:  # un descriptor: open() lo acepta (ya se revisó al abrirlo)
            if fd_ok:
                return
            deny("cambiar un archivo a través de su descriptor")
        full = _norm(path)
        # Una carpeta que contiene código protegido tampoco se mueve ni se borra: se podría
        # sacar a la temporal, cambiarle el código y devolverla. Crearla vacía, sí.
        holds_protected = not creating and any(root.startswith(full.rstrip(os.sep) + os.sep)
                                               for root in protected_roots)
        if holds_protected or locked(full) or \
                not (_under(full, writable_roots) or full in writable_files):
            deny(f"escribir en {_decode(path)!r}")

    def check_read(path: Any, lenient: bool = False) -> None:
        path = plain(path, lenient)
        if path is None or path is _FD:
            return
        full = _norm(path)
        if _under(full, private_roots) and not (_under(full, readable_roots) or full in writable_files):
            deny(f"leer {_decode(path)!r}")

    def sandbox_frame(tb: Any) -> bool:
        """tb.tb_frame es un frame del hook: de este archivo o de una de sus copias de os
        (que tienen el código de posixpath, pero globales propias)."""
        if type(tb) is not TracebackType:
            return False
        inside.reading = tb  # el evento que levanta tb.tb_frame aquí es del propio hook
        try:
            frame = tb.tb_frame
        finally:
            inside.reading = None
        name = frame.f_code.co_filename
        if type(name) is str and name == here:
            return True
        scope = frame.f_globals
        for space in _PRIVATE_SPACES:
            if scope is space:
                return True
        return False

    def own_event(event: str, args: Tuple[Any, ...]) -> bool:
        """Un evento que levanta el propio hook (al resolver un nombre o leer una traza).
        Se reconoce por identidad: nada fuera del hook tiene esos objetos."""
        if event == "socket.getaddrinfo":
            return len(args) > 0 and args[0] is getattr(inside, "resolving", None) and args[0] is not None
        if event == "object.__getattr__":
            return len(args) > 1 and args[0] is getattr(inside, "reading", None) and args[0] is not None \
                and type(args[1]) is str and args[1] == "tb_frame"
        return False

    def loopback(addr: Any) -> Any:
        """El puerto de (127.0.0.1 o ::1, puerto) con tipos exactos, o None."""
        if type(addr) is tuple and len(addr) >= 2 and type(addr[0]) is str and type(addr[1]) is int:
            host = addr[0]
            if host == _LOOPBACK[0] or host == _LOOPBACK[1]:
                return addr[1]
        return None

    def stream(sock: Any) -> bool:
        try:
            kind = getsockopt(sock, sol_socket, so_type)
        except (OSError, TypeError):
            return False
        return type(kind) is int and kind == sock_stream

    def listening_on(sock: Any, host: str, port: int) -> bool:
        """Algún socket TCP de la receta escucha en esa dirección de la propia máquina (así
        arma socket.socketpair el par en Windows, y asyncio lo usa)."""
        if not stream(sock):
            return False
        for mine in tuple(listening):
            try:
                name = getsockname(mine)
            except OSError:  # cerrado: sigue en la lista, sin descriptor
                continue
            if type(name) is tuple and len(name) >= 2 and type(name[0]) is str and name[0] == host \
                    and type(name[1]) is int and name[1] == port and stream(mine):
                return True
        return False

    def load_builtin(args: Tuple[Any, ...]) -> None:
        """_imp.create_builtin (ver _create_builtin): carga el módulo si se puede importar."""
        if len(args) != 2 or type(args[0]) is not str or type(args[1]) is not list:
            deny("_imp.create_builtin")
        name, box = args
        if not import_allowed(name) or name not in _NATIVE_ALLOWED:
            box.append(None)  # _create_builtin da ImportError
            return
        try:
            module = create_builtin(namespace(name=name))
        except Exception:
            return  # _create_builtin avisa que no se pudo
        box.append(module)

    def register_handler(args: Tuple[Any, ...]) -> None:
        """_signal.signal (ver _set_signal): solo SIG_DFL, SIG_IGN o el manejador de siempre.
        Una señal se atiende en cualquier punto, también dentro del hook, y el manejador
        recibe ese frame (y desde el suyo se llega por f_back, que no tiene evento)."""
        if len(args) != 3 or type(args[2]) is not list:
            deny("signal.signal")
        signum, handler, box = args
        if type(handler) is not int and handler is not default_handler:
            raise DeniedSignal("Bloqueado en recetas: instalar manejadores de señales.")
        if type(signum) is not int:  # un __index__ de la receta correría aquí dentro
            box.append((TypeError, ("signal.signal en recetas: el número de señal tiene que ser int",)))
            return
        try:
            box.append((None, set_signal(signum, handler)))
        except (ValueError, OSError) as err:  # señal inválida, SIGKILL, otro hilo: los de siempre
            box.append((type(err), err.args))

    def import_allowed(name: Any) -> bool:
        # Cualquier parte: un módulo nativo se inicia por el último nombre (x._ctypes es _ctypes).
        return type(name) is str and not any(part in _BLOCKED_IMPORTS for part in name.split("."))

    def check_native(name: Any, path: Any) -> None:
        """_imp.create_dynamic: un módulo de la lista, y nada escrito por la receta (o que
        ella pueda cambiar)."""
        if path is None:
            return
        if type(name) is not str or name not in _NATIVE_ALLOWED:
            deny_import(name)
        if type(path) is not str and type(path) is not bytes:
            deny("cargar código nativo")
        full = _norm(path)
        if (_under(full, writable_roots) and not locked(full)) or full in writable_files:
            deny(f"cargar código nativo desde {_decode(path)!r}")

    def hook(event: str, args: Tuple[Any, ...]) -> None:
        busy = getattr(inside, "active", False)
        if busy and own_event(event, args):
            return
        message = interrupted = None
        kind = PermissionError
        inside.active = True
        try:
            if busy and (event in _FRAME_EVENTS or (event == "object.__getattr__" and len(args) > 1 and
                                                    type(args[1]) is str and args[1] in _FRAME_ATTRS)):
                # código de la receta corriendo mientras el hook revisa algo: sus frames tienen el estado
                deny("inspeccionar el sandbox")
            check(event, args)
        except DeniedImport as err:
            message, kind = err.args[0], ModuleNotFoundError
        except DeniedSignal as err:
            message, kind = err.args[0], ValueError
        except Denied as err:
            message = err.args[0]
        except KeyboardInterrupt:
            interrupted = True
        except BaseException:  # lo que no se pudo revisar no pasa
            message = f"Bloqueado en recetas: no se pudo revisar {event}."
        finally:
            inside.active = busy
        # Una excepción nueva, fuera del except: la traza no lleva los frames de lo que corrió
        # aquí dentro (ni de las copias de os), que tienen el estado del hook.
        if interrupted:
            raise KeyboardInterrupt
        if message is not None:
            raise kind(message)

    def check(event: str, args: Tuple[Any, ...]) -> None:
        if event.startswith(_BLOCKED_PREFIXES):
            deny(event)
        elif event == "import":
            # Bloqueado sale como ModuleNotFoundError, lo que espera quien lo prueba con
            # try/except ImportError. No se mira sys.modules: buscar ahí compara con las
            # claves de la receta (una subclase de str corre su __eq__ dentro del hook).
            if not import_allowed(args[0]):
                deny_import(args[0])
            check_native(args[0], args[1] if len(args) > 1 else None)  # create_dynamic trae el archivo
        elif event == "bc_scraper.create_builtin":
            load_builtin(args)
        elif event == "bc_scraper.signal":
            register_handler(args)
        elif event == "object.__getattr__":
            if len(args) > 1 and type(args[1]) is str and args[1] == "tb_frame" and sandbox_frame(args[0]):
                deny("inspeccionar el sandbox")
        elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex"):
            if not name_allowed(args[0]):
                deny(f"conectarse a {show(args[0])}")
            if event == "socket.getaddrinfo":
                remember(_decode(args[0]), args[1] if len(args) > 1 else None)
        elif event == "socket.bind":
            port = loopback(args[1]) if len(args) > 1 else None
            if port is None or port != 0:  # solo un puerto libre de la propia máquina
                deny("socket.bind")
            listening.append(args[0])
        elif event == "socket.connect":
            addr = args[1] if len(args) > 1 else None
            port = loopback(addr)
            if port is not None and listening_on(args[0], addr[0], port):
                return
            ip = addr[0] if type(addr) is tuple and len(addr) > 0 else addr
            if type(ip) is not str or ip not in allowed_ips:
                deny(f"conectarse a {show(ip)}")
        elif event in ("socket.sendto", "socket.sendmsg"):
            deny(event)
        elif event == "http.client.send":  # el host que se pide (también a través de un proxy)
            data = args[1] if len(args) > 1 else b""
            data = bytes(data) if type(data) is bytes or type(data) is bytearray else b""
            for host in (_proxied_host(data[:300]),) + _host_headers(data):
                if host is not None and not host_allowed(host):
                    deny(f"conectarse a {show(host)}")
        elif event == "urllib.Request":
            if type(args[0]) is not str or not host_allowed(_url_host(args[0])):
                deny(f"conectarse a {show(args[0])}")
        elif event == "open":
            path, mode, flags = args
            # os.open (mode None) acepta dir_fd, que este evento no trae: con una ruta relativa
            # no se sabe a qué carpeta apunta. Las absolutas ignoran dir_fd.
            if mode is None and (type(path) is str or type(path) is bytes) and not os.path.isabs(path):
                deny(f"usar os.open con la ruta relativa {_decode(path)!r} (usa una absoluta)")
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
            for path in _sqlite_paths(plain(args[0])):
                check_write(path)
        elif event in _WRITE_EVENTS:
            if any(type(args[i]) is not int or args[i] != -1 for i in _DIR_FD_ARGS.get(event, ())
                   if i < len(args) and args[i] is not None):
                deny(f"{event} con dir_fd")
            for path in args[:_WRITE_EVENTS[event]]:
                check_write(path, creating=event == "os.mkdir", lenient=event in _PYTHON_LEVEL)
        elif event in _READ_EVENTS:
            check_read(args[0] if args else None, lenient=event in _PYTHON_LEVEL)

    return hook


class _Freezer:
    """Copias de módulos de la biblioteca estándar con sus funciones atadas a las copias:
    lo que la receta cambie en el módulo de verdad (os.path.realpath = ..., os.lstat = ...)
    no llega a ellas. Las clases y las funciones en C se comparten (no se pueden cambiar o
    el hook no las usa)."""

    def __init__(self) -> None:
        self.builtins = dict(vars(builtins))
        self.spaces: Dict[int, ModuleType] = {}
        self.functions: Dict[int, Any] = {}

    def space(self, namespace: Dict[str, Any], name: str = "") -> ModuleType:
        if id(namespace) not in self.spaces:
            copy = self.spaces[id(namespace)] = ModuleType(namespace.get("__name__", name))
            for key, value in list(namespace.items()):
                vars(copy)[key] = self.value(value)
            vars(copy)["__builtins__"] = self.builtins
        return self.spaces[id(namespace)]

    def value(self, value: Any) -> Any:
        if type(value) is ModuleType:
            return self.space(vars(value))
        if type(value) is FunctionType:
            return self.function(value)
        if type(value) in (dict, list, set):
            return type(value)(value)
        return value

    def function(self, fn: Any) -> Any:
        if id(fn) not in self.functions:
            self.functions[id(fn)] = fn  # mientras se copia (una función que se llama a sí misma)
            cells = None
            if fn.__closure__ is not None:
                cells = tuple(self._cell(c) for c in fn.__closure__)
            copy = FunctionType(fn.__code__, vars(self.space(fn.__globals__)), fn.__name__,
                                fn.__defaults__, cells)
            copy.__kwdefaults__ = dict(fn.__kwdefaults__) if fn.__kwdefaults__ else None
            copy.__qualname__ = fn.__qualname__
            self.functions[id(fn)] = copy
        return self.functions[id(fn)]

    def _cell(self, cell: Any) -> Any:
        try:
            return CellType(self.value(cell.cell_contents))
        except ValueError:  # celda vacía
            return CellType()


def _private_globals() -> Dict[str, Any]:
    """Las variables globales con que corre el hook: copias de las de este módulo (la receta
    puede importarlo y cambiarlo), de builtins y de os. Los demás módulos no se usan en el
    hook y quedan en None."""
    frozen = _Freezer()
    here = globals()
    private: Dict[str, Any] = {}
    for key, value in here.items():
        if type(value) is ModuleType or (type(value) is FunctionType and value.__globals__ is not here):
            private[key] = None  # p. ej. urlsplit: el hook no la usa
        elif type(value) is not FunctionType:
            private[key] = frozen.value(value)
    private["os"] = frozen.space(vars(os))
    private["__builtins__"] = frozen.builtins
    private["_PRIVATE_SPACES"] = (private, *(vars(space) for space in list(frozen.spaces.values())))
    for key, value in here.items():
        if type(value) is FunctionType and value.__globals__ is here:
            copy = FunctionType(value.__code__, private, value.__name__, value.__defaults__, value.__closure__)
            copy.__kwdefaults__ = value.__kwdefaults__
            private[key] = copy
    return private


# Lo que sigue queda en módulos que la receta ve: no puede cerrar sobre el estado del hook,
# solo sobre las funciones originales. Si la receta lo cambia, solo cambia lo que ella
# misma le pasa a esas funciones, que el hook revisa igual.

def _deny(what: str) -> None:
    raise PermissionError(f"Bloqueado en recetas: {what}.")


def _as_text(path: Any) -> Any:
    if isinstance(path, (str, bytes, int)) or path is None:
        return path
    return os.fspath(path) if isinstance(path, os.PathLike) else path


def _text_paths(real: Any, count: int, names: Tuple[str, ...]) -> Any:
    """`real` con sus rutas (Path y afines) como str: el hook no llama a __fspath__ (es
    código de la receta y podría devolver otra ruta la segunda vez)."""
    def call(*args: Any, **kwargs: Any) -> Any:
        args = tuple(_as_text(a) if i < count else a for i, a in enumerate(args))
        for name in names:
            if name in kwargs:
                kwargs[name] = _as_text(kwargs[name])
        return real(*args, **kwargs)
    call.__name__ = getattr(real, "__name__", "call")
    call.__doc__ = getattr(real, "__doc__", None)
    return call


def _absolute_open(real_open: Any) -> Any:
    """os.open con una ruta relativa se bloquea (el evento no trae dir_fd); sin dir_fd, la
    ruta se vuelve absoluta antes, así Path("x").touch() sigue funcionando."""
    def os_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: Any = None) -> int:
        path = _as_text(path)
        if dir_fd is None and isinstance(path, (str, bytes)):
            path = os.path.abspath(path)
        return real_open(path, flags, mode, dir_fd=dir_fd)
    return os_open


def _sqlite_connect(real_connect: Any, connection: Any, deny_code: int, attach: int, ok: int,
                    attached_limit: Any) -> Any:
    """ATTACH (y VACUUM INTO, que lo usa) escribe y lee archivos sin evento de auditoría:
    las conexiones que abre sqlite3.connect lo traen prohibido."""
    def authorizer(action: int, *_: Any) -> int:
        return deny_code if action == attach else ok

    def connect(database: Any, *a: Any, **kw: Any) -> Any:
        db = real_connect(_as_text(database), *a, **kw)
        # Los métodos de la clase base: una factory= podría reemplazarlos.
        connection.set_authorizer(db, authorizer)
        if attached_limit is not None:
            connection.setlimit(db, attached_limit, 0)
        return db
    return connect


def _walk_tb(tb: Any) -> Any:
    """traceback.walk_tb que se salta los frames del sandbox (no se pueden leer), para
    que traceback.print_exc() y logging.exception() sigan funcionando en las recetas."""
    while tb is not None:
        try:
            frame = tb.tb_frame
        except PermissionError:
            tb = tb.tb_next  # el resto (la receta) sí se muestra
            continue
        yield frame, tb.tb_lineno
        tb = tb.tb_next


def _walk_tb_positions(real: Any) -> Any:
    def walk(tb: Any) -> Any:
        while tb is not None:
            try:
                tb.tb_frame
            except PermissionError:
                tb = tb.tb_next
                continue
            for item in real(tb):  # una entrada a la vez, cortada en la siguiente
                yield item
                break
            tb = tb.tb_next
    return walk


def _create_builtin(spec: Any) -> Any:
    """_imp.create_builtin: el original lo tiene solo el hook, que lo llama si el módulo se
    puede importar (cargarlo así no tiene evento de auditoría)."""
    box: list = []
    name = spec.name
    sys.audit("bc_scraper.create_builtin", name, box)
    if box and box[0] is None:
        raise ModuleNotFoundError(f"Bloqueado en recetas: importar {name!r}.", name=name)
    if not box:
        raise ImportError(f"no se pudo cargar el módulo {name!r}", name=name)
    return box[0]


def _python_homes() -> Tuple[str, ...]:
    """Las carpetas del Python que corre (en un venv, también la del Python de base)."""
    return tuple({p for p in (sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix) if p})


def _disable_gc() -> None:
    """Apaga el recolector de basura para toda la receta (gc no queda en sys.modules: la
    receta no lo puede importar ni volver a encender).

    El recolector corre los __del__ de la receta donde se active, también dentro del hook
    (en 3.12+ basta con que quede pendiente justo antes del evento: corre al entrar a la
    función, antes de su primera línea); desde ahí, con un frame guardado de antes, se llega
    a los frames del hook por f_back, que no tiene evento de auditoría. Sin recolector, los
    ciclos de la receta se liberan recién al terminar el proceso (la recolección final corre
    desde C, sin el hook en la pila); las recetas tienen tiempo límite, pero una que haga
    miles de peticiones acumula memoria (unos 45 MB cada 4000 con requests)."""
    loaded = "gc" in sys.modules
    import gc
    gc.disable()
    if not loaded:
        del sys.modules["gc"]


def _set_signal(signalnum: Any, handler: Any) -> Any:
    """_signal.signal: el original lo tiene solo el hook (ver register_handler)."""
    box: list = []
    sys.audit("bc_scraper.signal", signalnum, handler, box)
    error, result = box[0]
    if error is not None:  # una excepción nueva: la de adentro lleva los frames del hook
        raise error(*result)
    return result


def _stub(name: str, why: str) -> ModuleType:
    """Un módulo vacío en lugar de uno nativo peligroso: cualquier atributo se bloquea."""
    def blocked(attr: str) -> Any:
        _deny(why)
    stub = ModuleType(name)
    stub.__getattr__ = blocked  # type: ignore[attr-defined]
    return stub


def _selector_asyncio() -> None:
    """Windows: asyncio usa el loop con selectores (pasa por socket, que se audita); el de
    proactor se conecta por _overlapped, que no se audita y queda bloqueado."""
    import warnings

    stub = _stub("_overlapped", "usar _overlapped (en las recetas, asyncio usa el loop con selectores)")
    sys.modules["_overlapped"] = stub
    import asyncio
    import asyncio.windows_events as windows_events

    windows_events._overlapped = stub  # por si ya estaba importado
    with warnings.catch_warnings():  # 3.14 avisa que las políticas se van a ir
        warnings.simplefilter("ignore", DeprecationWarning)
        selector = getattr(windows_events, "_WindowsSelectorEventLoopPolicy", None) or \
            windows_events.WindowsSelectorEventLoopPolicy
        for module in (windows_events, asyncio):
            for name in ("DefaultEventLoopPolicy", "_DefaultEventLoopPolicy"):
                if name in vars(module):
                    setattr(module, name, selector)
            if "EventLoop" in vars(module):  # asyncio.run(loop_factory=asyncio.EventLoop)
                module.EventLoop = windows_events.SelectorEventLoop
        getattr(asyncio.events, "_set_event_loop_policy", asyncio.set_event_loop_policy)(selector())


def _proxy_hosts() -> Tuple[str, ...]:
    hosts = set()
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = os.environ.get(name)
        if value:
            hosts.add((urlsplit(value if "://" in value else "http://" + value).hostname or "").lower())
    hosts.discard("")
    return tuple(hosts)


def install(write_roots: Iterable[Any], write_files: Iterable[Any] = (), private: Iterable[Any] = (),
            read_roots: Iterable[Any] = (), protected: Iterable[Any] = ()) -> None:
    """Instala los límites en este proceso. No se pueden quitar después.

    write_roots: carpetas donde se puede escribir. write_files: rutas sueltas donde
    también se puede (p. ej. el archivo del caché). private: carpetas que no se pueden
    leer, salvo lo que esté dentro de read_roots, write_roots o write_files. protected:
    carpetas donde nunca se escribe, aunque queden dentro de write_roots (salvo una de
    write_roots que esté dentro de ella, como salidas/ en la de recetas). El Python que
    corre (sys.prefix y sys.base_prefix) siempre queda protegido: lo usa también el
    servidor, y así sus módulos nativos cargan aunque esté bajo la carpeta temporal.
    """
    def texts(paths: Iterable[Any]) -> Tuple[str, ...]:
        return tuple(os.fsdecode(p) for p in paths if p)

    _disable_gc()  # antes de que gc quede bloqueado
    config = {"write_roots": texts(write_roots), "write_files": texts(write_files), "private": texts(private),
              "read_roots": texts(read_roots), "protected": texts(protected) + texts(_python_homes()),
              "proxies": _proxy_hosts(),
              "getaddrinfo": _socket.getaddrinfo, "getsockname": _socket.socket.getsockname,
              "getsockopt": _socket.socket.getsockopt,
              "so_type": (_socket.SOL_SOCKET, _socket.SO_TYPE, _socket.SOCK_STREAM),
              "create_builtin": _imp.create_builtin, "namespace": SimpleNamespace,
              "signal": _signal.signal,
              "default_handler": _signal.default_int_handler,
              "local": threading.local, "here": _make_hook.__code__.co_filename}
    hook = _private_globals()["_make_hook"](config)

    # subprocess se puede importar (muchas librerías lo hacen), pero su fork_exec no tiene
    # evento de auditoría: se le quita, y _posixsubprocess ya no se puede volver a importar.
    import shutil
    import subprocess
    import traceback

    import sqlite3.dbapi2

    def no_fork_exec(*_: Any, **__: Any) -> None:
        _deny("lanzar otros programas")

    def no_node(*_: Any, **__: Any) -> None:  # mkfifo y mknod no tienen evento de auditoría
        _deny("crear FIFOs o nodos")

    sqlite3.connect = sqlite3.dbapi2.connect = _sqlite_connect(
        sqlite3.connect, sqlite3.Connection, sqlite3.SQLITE_DENY, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_OK,
        sqlite3.SQLITE_LIMIT_ATTACHED if hasattr(sqlite3.Connection, "setlimit") else None)
    os.open = _absolute_open(os.open)
    # Path y afines llegan como str a lo que el hook revisa (pathlib llama a estas funciones).
    builtins.open = io_open = _text_paths(builtins.open, 1, ("file",))
    sys.modules["io"].open = io_open
    for name, count in (("mkdir", 1), ("rmdir", 1), ("remove", 1), ("unlink", 1), ("rename", 2),
                        ("replace", 2), ("chmod", 1), ("utime", 1), ("truncate", 1), ("listdir", 1),
                        ("scandir", 1)):
        setattr(os, name, _text_paths(getattr(os, name), count, ("path", "src", "dst")))
    accessor = getattr(sys.modules["pathlib"], "_NormalAccessor", None)  # Python 3.10
    if accessor is not None:
        for name in ("open", "listdir", "scandir", "chmod", "mkdir", "unlink", "rmdir", "rename", "replace"):
            real = io_open if name == "open" else getattr(os, name)
            setattr(accessor, name, staticmethod(real))
    traceback.walk_tb = _walk_tb
    if hasattr(traceback, "_walk_tb_with_full_positions"):
        traceback._walk_tb_with_full_positions = _walk_tb_positions(traceback._walk_tb_with_full_positions)
    for module in (os, sys.modules.get("posix")):
        for name in ("mkfifo", "mknod"):
            if module is not None and hasattr(module, name):
                setattr(module, name, no_node)
    if hasattr(subprocess, "_fork_exec"):
        subprocess._fork_exec = no_fork_exec
    if hasattr(subprocess, "_posixsubprocess"):  # 3.10: usa el módulo entero
        subprocess._posixsubprocess = _stub("_posixsubprocess", "lanzar otros programas")
    sys.modules.pop("_posixsubprocess", None)
    # Con rutas en vez de descriptores de carpeta (dir_fd no se puede revisar). 3.14 elige
    # la versión de rmtree al importar shutil.
    shutil._use_fd_functions = False
    if hasattr(shutil, "_rmtree_impl"):
        shutil._rmtree_impl = shutil._rmtree_unsafe
    # Un subintérprete corre sin este hook. Con None, `import _interpreters` da ImportError
    # (concurrent.futures, que asyncio importa en 3.14, lo espera así); si la receta quita
    # el None, el import pasa por el hook y se bloquea.
    for name in ("_interpreters", "_xxsubinterpreters"):
        sys.modules[name] = None  # type: ignore[assignment]
    if _WINDOWS:
        _selector_asyncio()
    _imp.create_builtin = _create_builtin
    _signal.signal = _set_signal  # signal.signal lo llama
    sys.addaudithook(hook)


def main() -> None:
    from .catalog_cache import default_dir

    script, *argv = sys.argv[1:]
    cache = default_dir()
    package_dir = Path(__file__).resolve().parent.parent
    # Linux: en /proc está el entorno (con sus claves) del servidor que lanzó la receta.
    proc = [Path("/proc")] if os.path.isdir("/proc/self") else []
    # La carpeta de recetas se lee pero no se escribe: una receta no cambia las guardadas
    # (al correrlas por nombre, el usuario aprueba el nombre). Las salidas van a la actual.
    recipes = Path(script).resolve().parent
    install(write_roots=[os.getcwd(), tempfile.gettempdir()],
            # el caché del catálogo: la carpeta (solo para crearla: contiene codigo/) y sus archivos
            write_files=[cache, cache / "catalogo.jsonl", cache / "programas.jsonl"],
            private=[Path.home(), cache, *proc],
            protected=[cache / "codigo", package_dir, recipes],  # código que corre sin aprobar su texto
            read_roots=[recipes, package_dir, sys.prefix, sys.base_prefix, sys.exec_prefix,
                        *(p / "self" for p in proc), *(p for p in sys.path if p)])
    sys.argv = [script, *argv]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
