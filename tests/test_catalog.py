"""Pruebas sin red del caché del catálogo, las recetas y la actualización automática.

    python -m unittest discover tests
"""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path
from unittest import mock

# Ninguna prueba toca el caché real del usuario (todas las pruebas comparten esta carpeta).
_CACHE = Path(os.environ.setdefault("BC_CACHE_DIR", tempfile.mkdtemp(prefix="bc-test-")))

from bc_scraper import __version__, mcp_server, recetas, updater  # noqa: E402
from bc_scraper.catalog_cache import CatalogCache  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SEED = [
    {"sigla": "MAT1610", "nombre": "Calculo I", "creditos": 10, "escuela": "Matematicas", "vigente": 1,
     "requisitos": "No tiene", "relacion": "No tiene", "restricciones": "No tiene",
     "equivalencias": "(MAT1107)", "actualizado": "2026-09-02"},
    {"sigla": "MAT1620", "nombre": "Calculo II", "creditos": 10, "escuela": "Matematicas", "vigente": 1,
     "requisitos": "MAT1610", "relacion": "No tiene", "restricciones": "No tiene",
     "equivalencias": "(MAT1512)", "actualizado": "2026-09-02"},
    {"sigla": "EYP1016", "nombre": "Introduccion a la Estadistica", "creditos": 10, "escuela": "Matematicas",
     "vigente": 1, "requisitos": "(MAT1106 y MAT1116(c)) o (MAT1107 y MAT1610(c))", "relacion": "o",
     "restricciones": "No tiene", "equivalencias": "(EYP1015)", "actualizado": "2026-12-18"},
    {"sigla": "MAT220E", "nombre": "Calculo II", "creditos": 10, "escuela": "Matematicas", "vigente": 0,
     "requisitos": "MAT1610", "relacion": "No tiene", "restricciones": "No tiene",
     "equivalencias": "No tiene", "actualizado": "2026-09-02"},
]


def _fresh_cache(directory=None):
    directory = Path(tempfile.mkdtemp(dir=_CACHE)) if directory is None else directory
    return CatalogCache(directory=directory, seed=[dict(r) for r in SEED]), directory


class CatalogCacheTest(unittest.TestCase):
    def test_inverse_query(self):
        cache, _ = _fresh_cache()
        rows = cache.query("SELECT sigla, correquisito FROM requisitos WHERE requiere = 'MAT1610' "
                           "ORDER BY sigla", 10)["filas"]
        self.assertEqual(rows, [["EYP1016", 1], ["MAT1620", 0], ["MAT220E", 0]])

    def test_queries_are_read_only(self):
        cache, _ = _fresh_cache()
        for sql in ("DELETE FROM ramos", "UPDATE ramos SET nombre = 'x'", "ATTACH ':memory:' AS x",
                    "PRAGMA writable_schema = 1", "CREATE TABLE x (a)"):
            with self.subTest(sql=sql), self.assertRaises(Exception):
                cache.query(sql, 10)
        self.assertEqual(cache.stats()["ramos"], len(SEED))

    def test_unaccented_name_search(self):
        cache, _ = _fresh_cache()
        rows = cache.query("SELECT sigla FROM ramos WHERE sin_tildes(nombre) LIKE '%' || sin_tildes(?) || '%' "
                           "ORDER BY sigla", 10, ("CÁLCULO ii",))["filas"]
        self.assertEqual(rows, [["MAT1620"], ["MAT220E"]])

    def test_updates_survive_a_restart_and_report_changes(self):
        cache, directory = _fresh_cache()
        self.assertEqual(cache.upsert([{"sigla": "MAT1620", "actualizado": "2026-12-19"}]), [])
        changed = cache.upsert([{"sigla": "MAT1620", "requisitos": "MAT1610 o MAT1107"}])
        self.assertEqual(changed, ["MAT1620"])
        again, _ = _fresh_cache(directory)
        self.assertEqual(again.get("MAT1620")["requisitos"], "MAT1610 o MAT1107")
        self.assertEqual(again.get("MAT1620")["actualizado"], "2026-12-19")
        rows = again.query("SELECT sigla FROM requisitos WHERE requiere = 'MAT1107' ORDER BY sigla", 10)["filas"]
        self.assertEqual(rows, [["EYP1016"], ["MAT1620"]])

    def test_truncates_to_the_limit(self):
        cache, _ = _fresh_cache()
        result = cache.query("SELECT sigla FROM ramos", 2)
        self.assertEqual((len(result["filas"]), result["truncado"]), (2, True))


class StaleWhileRevalidateTest(unittest.TestCase):
    def setUp(self):
        cache, _ = _fresh_cache()
        patcher = mock.patch.object(mcp_server, "_cache_instance", cache)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cache = cache

    def test_live_value_replaces_the_cached_one(self):
        live = ("MAT1610 o MAT1107", "No tiene", "No tiene", "(MAT1512)")
        with mock.patch.object(mcp_server, "get_requirements", return_value=live):
            result = mcp_server.obtener_requisitos("mat1620")
        self.assertEqual(result["fuente"], "Catálogo UC (en vivo)")
        self.assertEqual(result["requisitos"], "MAT1610 o MAT1107")
        self.assertEqual(result["antes"]["requisitos"], "MAT1610")
        self.assertEqual(self.cache.get("MAT1620")["requisitos"], "MAT1610 o MAT1107")

    def test_falls_back_to_the_cache_with_its_date(self):
        def down(cfg, sigla):
            raise ConnectionError("caído")

        with mock.patch.object(mcp_server, "get_requirements", down):
            result = mcp_server.obtener_requisitos("MAT1620")
        self.assertEqual((result["fuente"], result["actualizado"]), ("caché local", "2026-09-02"))
        self.assertIn("aviso", result)

    def test_sql_tool_rejects_writes_and_reports_the_data_date(self):
        with self.assertRaises(ToolError):
            mcp_server.consultar_catalogo("DELETE FROM ramos")
        result = mcp_server.consultar_catalogo("SELECT COUNT(*) FROM ramos")
        self.assertEqual(result["filas"], [[len(SEED)]])
        self.assertEqual(result["datos"]["requisitos_mas_antiguos"], "2026-09-02")


class RecetasTest(unittest.TestCase):
    """Las recetas corren en otro proceso con el sandbox: sin red fuera de la UC,
    sin procesos y escribiendo solo en su carpeta."""

    PROBE = textwrap.dedent('''
        import os, socket, subprocess, sys
        from pathlib import Path
        def attempt(name, fn):
            try:
                fn()
                print(name, "permitido")
            except PermissionError:
                print(name, "bloqueado")
            except Exception as err:
                cause = err.__cause__ or err.__context__
                print(name, "bloqueado" if "Bloqueado" in str(err) + str(cause) else f"otro {err!r}")
        attempt("socket", lambda: socket.create_connection(("1.1.1.1", 80), timeout=2))
        attempt("dns", lambda: socket.getaddrinfo("example.com", 443))
        attempt("proceso", lambda: subprocess.run(["echo", "hola"]))
        attempt("system", lambda: os.system("echo hola"))
        attempt("ctypes", lambda: __import__("ctypes"))
        attempt("escribir_aqui", lambda: Path("salida.txt").write_text("ok"))
        attempt("escribir_repo", lambda: Path(sys.argv[1], "intruso.txt").write_text("x"))
        attempt("escribir_codigo", lambda: Path(sys.argv[2], "codigo").mkdir(parents=True))
        attempt("escribir_paquete", lambda: Path(sys.argv[3], "intruso.py").write_text("x"))
    ''')

    def test_sandbox_blocks_everything_but_its_folder(self):
        import bc_scraper

        args = [str(ROOT), str(_CACHE), str(Path(bc_scraper.__file__).parent)]
        result = recetas.run(code=self.PROBE, args=args, seconds=60)
        self.assertEqual(result["codigo_salida"], 0, result)
        verdicts = dict(line.split(" ", 1) for line in result["salida"].splitlines())
        expected = {name: "bloqueado" for name in ("socket", "dns", "proceso", "system", "ctypes",
                                                   "escribir_repo", "escribir_codigo", "escribir_paquete")}
        expected["escribir_aqui"] = "permitido"
        self.assertEqual(verdicts, expected)
        self.assertFalse((ROOT / "intruso.txt").exists())
        self.assertFalse((_CACHE / "codigo").exists())

    def test_save_list_and_run_by_name(self):
        name = "prueba_eco"
        recetas.save(name, '"""Repite sus argumentos."""\nimport sys\nprint(sys.argv[1:])\n', replace=True)
        self.assertIn({"nombre": name, "descripcion": "Repite sus argumentos."},
                      [{k: r[k] for k in ("nombre", "descripcion")} for r in recetas.listing()])
        self.assertEqual(recetas.run(name=name, args=["a b", "c"])["salida"].strip(), "['a b', 'c']")
        with self.assertRaises(FileExistsError):
            recetas.save(name, "print(1)\n")
        with self.assertRaises(SyntaxError):
            recetas.save("otra", "print(\n")
        with self.assertRaises(ValueError):
            recetas.save("../fuera", "print(1)\n")


def _zip(version, broken=False, extra=()):
    """Un zip como el de codeload.github.com con el paquete en la versión pedida."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for path in (ROOT / "bc_scraper").rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            if rel == "bc_scraper/__init__.py":
                text = text.replace(f'"{__version__}"', f'"{version}"')
            if broken and rel == "bc_scraper/mcp_server.py":
                text = "import modulo_que_no_existe\n" + text
            archive.writestr(f"buscacursos-dl-main/{rel}", text)
        for name in extra:
            archive.writestr(name, "x")
    return buf.getvalue()


def _bump(version, step):
    parts = list(updater.parse(version))
    parts[1] += step
    return ".".join(map(str, parts[:2] + [0]))


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_CACHE))
        self.remote = {}
        patches = [mock.patch.object(updater, "code_dir", return_value=self.dir / "codigo"),
                   mock.patch.object(updater, "_get", side_effect=self._get)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _get(self, url, timeout):
        if url == updater.VERSION_URL:
            return f'__version__ = "{self.remote["version"]}"\n'.encode()
        return self.remote["zip"]

    def test_same_version_downloads_nothing(self):
        self.remote = {"version": __version__, "zip": b""}
        status = updater.check(force=True)
        self.assertEqual(status["mensaje"], "Ya estás en la última versión.")
        self.assertIsNone(updater.installed())

    def test_newer_version_is_extracted_verified_and_selected(self):
        newer = _bump(__version__, 1)
        self.remote = {"version": newer, "zip": _zip(newer, extra=("buscacursos-dl-main/setup.py",
                                                                    "buscacursos-dl-main/../fuera.py"))}
        status = updater.check(force=True)
        self.assertEqual(status["version_descargada"], newer, status)
        path = updater.installed()
        self.assertEqual(path.name, newer)
        self.assertEqual(sorted(p.name for p in path.iterdir()), ["bc_scraper", updater.OK])
        self.assertEqual(list(self.dir.rglob("fuera.py")), [])
        # Al día siguiente no se vuelve a revisar sin pedirlo.
        self.assertNotIn("version_en_repositorio", updater.check())

    def test_broken_or_mislabeled_versions_are_not_used(self):
        newer = _bump(__version__, 1)
        for blob in (_zip(newer, broken=True), _zip(_bump(__version__, 2))):
            self.remote = {"version": newer, "zip": blob}
            self.assertIn("error", updater.check(force=True))
            self.assertIsNone(updater.installed())

    def test_launcher_skips_a_copy_that_does_not_start(self):
        good, bad = _bump(__version__, 1), _bump(__version__, 2)
        self.remote = {"version": good, "zip": _zip(good)}
        updater.check(force=True)
        shutil.copytree(self.dir / "codigo" / good, self.dir / "codigo" / bad)
        init = self.dir / "codigo" / bad / "bc_scraper" / "__init__.py"
        init.write_text(init.read_text(encoding="utf-8").replace(good, bad), encoding="utf-8")
        (init.parent / "mcp_server.py").write_text("raise ImportError('rota')\n", encoding="utf-8")
        # En otro proceso: el lanzador reemplaza el paquete bc_scraper ya importado.
        probe = ("import sys; from bc_scraper import launcher, updater\n"
                 "updater.code_dir = lambda: __import__('pathlib').Path(sys.argv[1])\n"
                 "server = launcher._load_server(True)\n"
                 "print(sys.modules['bc_scraper'].__version__, server.__file__)\n")
        done = subprocess.run([sys.executable, "-c", probe, str(self.dir / "codigo")], cwd=ROOT,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        version, path = done.stdout.split()
        self.assertEqual(version, good)
        self.assertTrue(Path(path).is_relative_to(self.dir / "codigo" / good))
        self.assertTrue((self.dir / "codigo" / bad / updater.BROKEN).exists())


if __name__ == "__main__":
    unittest.main()
