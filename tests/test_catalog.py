"""Pruebas sin red del caché del catálogo, las recetas y la actualización automática.

    python -m unittest discover tests
"""

import atexit
import datetime
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

# Ninguna prueba toca el caché real del usuario, aunque tenga BC_CACHE_DIR definido
# (todas las pruebas comparten esta carpeta).
_CACHE = Path(tempfile.mkdtemp(prefix="bc-test-"))
atexit.register(shutil.rmtree, _CACHE, True)
os.environ["BC_CACHE_DIR"] = str(_CACHE)

from bc_scraper import __version__, catalog_cache, mcp_server, recetas, updater  # noqa: E402
from bc_scraper.catalog_cache import ANSWER_CHARS as _MAX_CHARS, CatalogCache  # noqa: E402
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


PROGRAMS = [
    {"sigla": "MAT1610", "programa": "CURSO : CALCULO I\nI. DESCRIPCION\nLimites y derivadas.",
     "actualizado": "2026-12-01"},
]


def _fresh_cache(directory=None):
    directory = Path(tempfile.mkdtemp(dir=_CACHE)) if directory is None else directory
    return CatalogCache(directory=directory, seed=[dict(r) for r in SEED],
                        programas=[dict(p) for p in PROGRAMS]), directory


class CatalogCacheTest(unittest.TestCase):
    def test_inverse_query(self):
        cache, _ = _fresh_cache()
        rows = cache.query("SELECT sigla, correquisito FROM requisitos WHERE requiere = 'MAT1610' "
                           "ORDER BY sigla", 10)["filas"]
        self.assertEqual(rows, [["EYP1016", 1], ["MAT1620", 0], ["MAT220E", 0]])

    def test_siglas_with_underscore_count_as_requirements_and_equivalences(self):
        cache, _ = _fresh_cache()
        cache.upsert([{"sigla": "IIC9999", "requisitos": "(UC_0001 y MAT1610) o UC_0002(c)", "equivalencias": "(UC_0003)",
                       "relacion": "No tiene", "restricciones": "No tiene", "actualizado": "2026-12-20"}])
        self.assertEqual(cache.query("SELECT requiere, correquisito FROM requisitos WHERE sigla = 'IIC9999' "
                                     "ORDER BY requiere", 10)["filas"],
                         [["MAT1610", 0], ["UC_0001", 0], ["UC_0002", 1]])
        self.assertEqual(cache.query("SELECT equivalente FROM equivalencias WHERE sigla = 'IIC9999'", 10)["filas"],
                         [["UC_0003"]])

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

    def test_caps_the_size_of_the_answer(self):
        # Una sola fila puede ser enorme (group_concat de todos los nombres): no llena el contexto.
        cache, _ = _fresh_cache()
        big = cache.query(f"SELECT zeroblob({_MAX_CHARS}) UNION ALL SELECT zeroblob(10)", 10, max_chars=_MAX_CHARS)
        self.assertEqual((big["filas"], big["truncado"]), ([], True))
        self.assertIn("caracteres", big["aviso"])
        small = cache.query("SELECT zeroblob(10)", 10, max_chars=_MAX_CHARS)
        self.assertEqual((small["filas"], small["truncado"]), ([["00" * 10]], False))
        self.assertNotIn("aviso", small)

    def test_the_cap_counts_json_and_stops_reading(self):
        cache, _ = _fresh_cache()
        # 3/4 del tope en comillas, pero el doble en JSON (cada una sale como \").
        quotes = cache.query(f"SELECT replace(hex(zeroblob({_MAX_CHARS * 3 // 8})), '0', '\"')", 10,
                             max_chars=_MAX_CHARS)
        self.assertEqual((quotes["filas"], quotes["truncado"]), ([], True))
        # Las filas se leen de a una: pasado el tope no se calculan las demás.
        calls = []
        cache._db.create_function("contar", 1, lambda n: calls.append(n) or n)
        many = cache.query("WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 200) "
                           f"SELECT contar(n), zeroblob({_MAX_CHARS // 4}) FROM c", 200, max_chars=_MAX_CHARS)
        self.assertEqual((len(many["filas"]), many["truncado"]), (1, True))
        self.assertLessEqual(len(calls), 3)

    def test_a_value_bigger_than_the_cap_is_not_converted(self):
        # Ni a hex ni a JSON: con 3.10 (sin el límite de 10 millones) eso costaba varias veces el valor.
        cache, _ = _fresh_cache()
        from bc_scraper import catalog_cache
        with mock.patch.object(catalog_cache, "_json_value", wraps=catalog_cache._json_value) as convert:
            answer = cache.query(f"SELECT zeroblob({_MAX_CHARS}), 'x'", 5, max_chars=_MAX_CHARS)
        self.assertEqual((answer["filas"], answer["truncado"]), ([], True))
        convert.assert_not_called()

    def test_recipes_get_every_row_and_the_tool_keeps_the_cap(self):
        # El tope de caracteres es del contexto del modelo: una receta que cuenta o cruza
        # filas las recibe todas.
        cache, _ = _fresh_cache()
        sql = f"SELECT zeroblob({_MAX_CHARS // 4}) FROM (SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3)"
        self.assertEqual((len(cache.query(sql, 10)["filas"]), cache.query(sql, 10)["truncado"]), (3, False))
        with mock.patch.object(mcp_server, "_cache", return_value=cache):
            answer = mcp_server.consultar_catalogo(sql)
        self.assertEqual((len(answer["filas"]), answer["truncado"]), (1, True))
        self.assertIn("aviso", answer)

    @unittest.skipUnless(hasattr(sqlite3.Connection, "setlimit"), "setlimit llegó en Python 3.11")
    def test_a_row_has_at_most_64_columns(self):
        # Con el tope por valor, una fila de miles de columnas enormes llenaría la memoria.
        cache, _ = _fresh_cache()
        self.assertEqual(len(cache.query("SELECT " + ", ".join(["1"] * 64), 1)["filas"][0]), 64)
        with self.assertRaises(sqlite3.OperationalError):
            cache.query("SELECT " + ", ".join(["1"] * 65), 1)
        self.assertEqual(len(cache.query("SELECT * FROM ramos JOIN requisitos USING (sigla) "
                                         "JOIN equivalencias USING (sigla)", 1)["columnas"]), 16)

    def test_a_query_that_runs_too_long_is_stopped_on_time(self):
        cache, _ = _fresh_cache()
        from bc_scraper import catalog_cache
        # Una que tarda minutos con filas baratas, y otra con filas caras (unos 15 ms cada una):
        # cuando el plazo se revisaba cada N instrucciones, con N grande la segunda no se cortaba.
        slow = ["WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 1e9) "
                "SELECT count(*) FROM c",
                "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 400) "
                "SELECT sum(length(hex(randomblob(4000000)))) FROM c"]
        for sql in slow:
            with mock.patch.object(catalog_cache, "_QUERY_SECONDS", 0.3):
                start = time.monotonic()
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    cache.query(sql, 1)
                self.assertLess(time.monotonic() - start, 2)
                self.assertIsNotNone(catalog_cache.too_slow(caught.exception))  # el corte real, no uno simulado
        self.assertEqual(cache.query("SELECT 1", 5)["filas"], [[1]])

    def test_a_normal_query_finishes_while_another_thread_keeps_the_cpu_busy(self):
        # Revisar el plazo desde SQLite pedía el GIL cada N instrucciones: con otro hilo de
        # Python ocupado, una consulta de milisegundos se cortaba por tiempo.
        cache, _ = _fresh_cache()
        from bc_scraper import catalog_cache
        import threading
        stop = threading.Event()

        def spin():
            while not stop.is_set():
                pass

        busy = threading.Thread(target=spin)
        busy.start()
        try:
            with mock.patch.object(catalog_cache, "_QUERY_SECONDS", 2.0):
                result = cache.query("WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c "
                                     "WHERE n < 300000) SELECT count(*) FROM c", 1)
        finally:
            stop.set()
            busy.join()
        self.assertEqual(result["filas"], [[300000]])

    def test_the_deadline_of_a_finished_query_does_not_reach_the_next_one(self):
        cache, _ = _fresh_cache()
        from bc_scraper import catalog_cache
        with mock.patch.object(catalog_cache, "_QUERY_SECONDS", 0.2):
            cache.query("SELECT 1", 1)
        # Unos 0,6 s: si el plazo de la anterior siguiera corriendo, la cortaría a los 0,2 s.
        result = cache.query("WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c "
                             "WHERE n < 6000000) SELECT count(*) FROM c", 1)
        self.assertEqual(result["filas"], [[6000000]])

    def test_a_deadline_that_cannot_start_leaves_the_cache_writable(self):
        cache, _ = _fresh_cache()
        import threading
        with mock.patch.object(threading.Timer, "start", side_effect=RuntimeError("can't start new thread")):
            with self.assertRaises(RuntimeError):
                cache.query("SELECT 1", 1)
        cache.upsert([{"sigla": "MAT1620", "requisitos": "MAT1610 o MAT1107"}])
        self.assertEqual(cache.get("MAT1620")["requisitos"], "MAT1610 o MAT1107")

    def test_a_thread_that_cannot_start_is_not_reported_as_a_query_out_of_memory(self):
        cache, _ = _fresh_cache()
        import threading
        with mock.patch.object(threading.Timer, "start", side_effect=MemoryError):
            with self.assertRaises(MemoryError):  # la consulta ni corrió: no es "revisa la consulta"
                cache.query("SELECT 1", 1)

    def test_a_cache_is_freed_without_gc_and_leaves_the_process_memory_alone(self):
        # Las recetas corren sin gc: un ciclo self -> conexión -> callbacks -> self dejaba cada
        # caché viva (unos 10 MB). Desde Python 3.11 la conexión misma queda en un ciclo (su
        # caché de sentencias es un lru_cache que la envuelve), así que la caché la cierra. Y el
        # tope de memoria de SQLite vale para todo el proceso, así que lo pone el servidor MCP,
        # no cada caché (una receta crea las que quiera).
        probe = textwrap.dedent("""
            import gc, sqlite3, sys, tempfile, weakref
            from pathlib import Path
            from bc_scraper.catalog_cache import CatalogCache
            gc.disable()
            seed = [{"sigla": "IIC2233", "nombre": "Programación Avanzada"}]
            refs = []
            for _ in range(3):
                cache = CatalogCache(Path(tempfile.mkdtemp()), seed=seed)
                cache.query("SELECT 1", 1)
                refs.append(weakref.ref(cache))
                del cache
            def is_open(db):
                try:
                    db.in_transaction
                except sqlite3.ProgrammingError:
                    return False
                return True
            open_dbs = sum(isinstance(o, sqlite3.Connection) and is_open(o) for o in gc.get_objects())
            row = sqlite3.connect(":memory:").execute("PRAGMA hard_heap_limit").fetchone()
            print(sum(r() is not None for r in refs), open_dbs, row[0] if row else 0)
        """)
        done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=120,
                              cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(done.stdout.split(), ["0", "0", "0"], done.stderr)

    def test_the_server_caps_sqlite_memory_before_loading_the_cache(self):
        calls = []
        with mock.patch.object(mcp_server, "_cache_instance", None), \
                mock.patch.object(mcp_server, "limit_sqlite_memory", lambda: calls.append("tope")), \
                mock.patch.object(mcp_server, "CatalogCache", lambda: calls.append("caché")):
            mcp_server._cache()
        self.assertEqual(calls, ["tope", "caché"])

    def test_a_query_that_needs_too_much_memory_stops_without_spilling_to_disk(self):
        # Ordenar filas enormes llenaba la memoria y, sin temp_store=MEMORY, escribía GB en
        # archivos temporales; con el tope de memoria de SQLite se detiene con un aviso.
        if sqlite3.sqlite_version_info < (3, 31, 0):
            self.skipTest("PRAGMA hard_heap_limit es de SQLite 3.31")
        from bc_scraper.catalog_cache import limit_sqlite_memory
        limit_sqlite_memory()  # lo que hace el servidor MCP al arrancar
        cache, _ = _fresh_cache()
        self.assertEqual(cache._db.execute("PRAGMA temp_store").fetchone(), (2,))
        limit = cache._db.execute("PRAGMA hard_heap_limit").fetchone()[0]  # vale para todo el proceso
        self.assertTrue(0 < limit <= catalog_cache._MAX_HEAP_MB * 1_000_000, limit)
        before = cache.query("SELECT * FROM ramos ORDER BY sigla", 1000)
        start = time.monotonic()
        answer = cache.query("WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 60) "
                             "SELECT randomblob(9000000) FROM c ORDER BY 1", 1)
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual((answer["filas"], answer["truncado"]), ([], True))
        self.assertIn("sin memoria", answer["aviso"])
        self.assertEqual(cache.query("SELECT * FROM ramos ORDER BY sigla", 1000), before)

    def test_a_huge_value_stops_the_query_instead_of_filling_memory(self):
        cache, _ = _fresh_cache()
        # zeroblob no reserva memoria: pasa del límite de SQLite (1000 millones) en toda versión.
        queries = ["SELECT 1, zeroblob(2000000000)"]
        if hasattr(sqlite3.Connection, "setlimit"):  # 3.11+: la caché baja el límite a 10 millones
            queries.append("SELECT length(hex(zeroblob(6000000)))")
        for sql in queries:
            answer = cache.query(sql, 5)
            self.assertEqual((answer["filas"], answer["truncado"]), ([], True), sql)
            self.assertIn("10 MB", answer["aviso"])  # el límite de SQLite es en bytes, no caracteres
        # Después de una consulta cortada, la caché sigue respondiendo normal.
        self.assertEqual(cache.query("SELECT 1", 5)["filas"], [[1]])

    @unittest.skipUnless(hasattr(sqlite3.Connection, "setlimit"), "el tope de 10 MB se pone desde Python 3.11")
    def test_the_limit_applies_to_intermediate_records_not_to_returned_rows(self):
        cache, _ = _fresh_cache()
        two = "FROM (SELECT 1 UNION ALL SELECT 2)"
        # Una fila de 12 MB que se devuelve tal cual no pasa por el control de SQLite (OP_ResultRow)...
        plain = cache.query(f"SELECT zeroblob(6000000), zeroblob(6000000) {two}", 5)
        self.assertEqual((len(plain["filas"]), plain["truncado"]), (2, False))
        # ...y la misma fila guardada como registro intermedio para quitar duplicados sí (OP_MakeRecord).
        distinct = cache.query(f"SELECT DISTINCT zeroblob(6000000), zeroblob(6000000) {two}", 5)
        self.assertEqual((distinct["filas"], distinct["truncado"]), ([], True))
        self.assertIn("registro intermedio", distinct["aviso"])

    def test_upsert_refuses_a_record_that_would_be_lost_on_restart(self):
        # Una receta puede llamar upsert: lo que _valid descartaría al reiniciar se rechaza ya,
        # sin aplicar nada del lote.
        cache, directory = _fresh_cache()
        for bad in ({"sigla": "MAT1000", "actualizado": "2026-12-20T10:00:00"},
                    {"sigla": "MAT1000", "actualizado": "2099-01-01"},
                    {"sigla": "MAT1000", "nombre": 5}, {"nombre": "sin sigla"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cache.upsert([{"sigla": "MAT1001", "nombre": "bien"}, bad])
            self.assertIsNone(cache.get("MAT1001"))
        self.assertIsNone(_fresh_cache(directory)[0].get("MAT1001"))
        # Un generador (así lo llama buscar_en_catalogo) se valida y se guarda entero; `visto`
        # no se guarda (upsert pone hoy), así que uno raro no hace fallar el lote.
        # (Devuelve [] porque MAT1001 es nuevo: solo cuentan los que ya estaban y cambiaron.)
        changed = cache.upsert(r for r in [{"sigla": "MAT1001", "nombre": "bien", "visto": "2099-01-01"}])
        self.assertEqual(changed, [])
        self.assertEqual(cache.get("MAT1001")["nombre"], "bien")
        self.assertEqual(_fresh_cache(directory)[0].get("MAT1001")["nombre"], "bien")

    def test_compaction_keeps_an_overlay_line_without_dates(self):
        # Una línea sin `visto` ni `actualizado` (versiones antiguas, una receta) es válida;
        # compactar no debe reescribirla con `visto: ""`, que ya no lo es.
        _, directory = _fresh_cache()
        (directory / "catalogo.jsonl").write_text(
            json.dumps({"sigla": "ZZZ9999", "nombre": "Sin fecha"}) + "\n", encoding="utf-8")
        with mock.patch("bc_scraper.catalog_cache._COMPACT_EVERY", -1):
            self.assertEqual(_fresh_cache(directory)[0].get("ZZZ9999")["nombre"], "Sin fecha")
        self.assertEqual(_fresh_cache(directory)[0].get("ZZZ9999")["nombre"], "Sin fecha")

    def test_a_newer_seed_beats_older_user_data(self):
        # El usuario leyó MAT1620 en octubre; la versión siguiente trae una foto de diciembre.
        _, directory = _fresh_cache()
        with mock.patch("bc_scraper.catalog_cache._today", return_value="2026-10-01"):
            CatalogCache(directory=directory, seed=[dict(r) for r in SEED]).upsert(
                [{"sigla": "MAT1620", "requisitos": "MAT1610 (octubre)", "actualizado": "2026-10-01"},
                 {"sigla": "MAT220E", "nombre": "Calculo II (octubre)"}])
        newer = [dict(r, actualizado="2026-12-18", requisitos=r["requisitos"] + " (diciembre)")
                 if r["sigla"] in ("MAT1620", "MAT220E") else dict(r) for r in SEED]
        for compact in (False, True):  # también después de reescribir el archivo del usuario
            with self.subTest(compact=compact), \
                    mock.patch("bc_scraper.catalog_cache._COMPACT_EVERY", -1 if compact else 10 ** 9):
                cache = CatalogCache(directory=directory, seed=[dict(r) for r in newer])
                self.assertEqual(cache.get("MAT1620")["requisitos"], "MAT1610 (diciembre)")
                self.assertEqual(cache.get("MAT220E")["nombre"], "Calculo II")
        # Lo que el usuario lea después de la foto sí gana.
        with mock.patch("bc_scraper.catalog_cache._today", return_value="2026-12-20"):
            cache.upsert([{"sigla": "MAT1620", "requisitos": "MAT1610 (20 dic)", "actualizado": "2026-12-20"}])
        again = CatalogCache(directory=directory, seed=[dict(r) for r in newer])
        self.assertEqual(again.get("MAT1620")["requisitos"], "MAT1610 (20 dic)")

    def test_badly_typed_overlay_lines_are_ignored(self):
        cache, directory = _fresh_cache()
        with (directory / "catalogo.jsonl").open("a", encoding="utf-8") as f:
            for bad in ({"sigla": "MAT1620", "creditos": [1]}, {"sigla": "MAT1620", "requisitos": 5},
                        {"sigla": "MAT1620", "visto": 5}, {"sigla": "MAT1620", "nombre": {"x": 1}},
                        {"sigla": "MAT1620", "creditos": 2 ** 70, "visto": "2026-12-19"},
                        {"sigla": "MAT1620", "nombre": "\ud800", "visto": "2026-12-19"},
                        # Una fecha futura le ganaría para siempre a lo que se lea en vivo.
                        {"sigla": "MAT1620", "requisitos": "futuro", "visto": "2099-01-01"},
                        {"sigla": "MAT1620", "requisitos": "compacta", "visto": "20261202"},
                        {"sigla": "MAT1620", "requisitos": "semana ISO", "visto": "2026-W49-3"},
                        {"sigla": "MAT1620", "requisitos": "compacta", "actualizado": "20261202"},
                        {"sigla": "MAT1620", "requisitos": "futuro", "actualizado": "2099-01-01"}):
                f.write(json.dumps(bad) + "\n")
            f.write('{"sigla": "MAT1620", "visto": "2026-12-19", "x": ' + "[" * 100_000 + "]" * 100_000 + "}\n")
            f.write(json.dumps({"sigla": "MAT1620", "nombre": "x" * 2_000_000, "visto": "2026-12-19"}) + "\n")
        with (directory / "catalogo.jsonl").open("ab") as f:
            f.write('{"sigla": "MAT1620", "visto": "2026-12-19", "nombre": "Cálc'.encode("utf-8")[:-3]
                    + b"\n")  # cortada en medio de la á
        with (directory / "catalogo.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"sigla": "MAT1620", "requisitos": "MAT1610", "visto": "2026-12-19"}) + "\n")
        again = CatalogCache(seed=[dict(r) for r in SEED], directory=directory)
        self.assertEqual(again.get("MAT1620")["requisitos"], "MAT1610")
        self.assertEqual(again.get("MAT1620")["creditos"], 10)
        self.assertLess(len(again.get("MAT1620")["nombre"]), 100)

    def test_a_cut_last_line_does_not_swallow_the_next_save(self):
        cache, directory = _fresh_cache()
        with (directory / "catalogo.jsonl").open("ab") as f:
            f.write(b'{"sigla": "MAT1620", "requisitos": "MA')  # se cortó sin salto de línea
        cache.upsert([{"sigla": "EYP1016", "requisitos": "MAT1610"}])
        again = CatalogCache(seed=[dict(r) for r in SEED], directory=directory)
        self.assertEqual(again.get("EYP1016")["requisitos"], "MAT1610")

    def test_writes_still_work_after_a_query(self):
        # En Python 3.10, set_authorizer(None) no quitaba la restricción de solo lectura.
        cache, _ = _fresh_cache()
        cache.query("SELECT 1", 1)
        self.assertEqual(cache.upsert([{"sigla": "MAT1620", "requisitos": "MAT1107"}]), ["MAT1620"])
        self.assertEqual(cache.get("MAT1620")["requisitos"], "MAT1107")

    def test_reload_picks_up_what_another_process_saved(self):
        cache, directory = _fresh_cache()
        other, _ = _fresh_cache(directory)  # p. ej. una receta
        other.upsert([{"sigla": "MAT1620", "requisitos": "MAT1107"}])
        cache.upsert([{"sigla": "EYP1016", "requisitos": "MAT1610"}])
        cache.reload()
        self.assertEqual(cache.get("MAT1620")["requisitos"], "MAT1107")
        self.assertEqual(cache.get("EYP1016")["requisitos"], "MAT1610")


class ProgramCacheTest(unittest.TestCase):
    def test_programs_are_queryable_and_read_only(self):
        cache, _ = _fresh_cache()
        rows = cache.query("SELECT p.sigla, r.nombre FROM programas p JOIN ramos r USING (sigla) "
                           "WHERE p.programa LIKE '%derivadas%'", 10)["filas"]
        self.assertEqual(rows, [["MAT1610", "Calculo I"]])
        for sql in ("DELETE FROM programas", "UPDATE programas SET programa = 'x'"):
            with self.subTest(sql=sql), self.assertRaises(Exception):
                cache.query(sql, 10)
        self.assertEqual(cache.program("MAT1610"), PROGRAMS[0])
        self.assertIsNone(cache.program("MAT1620"))
        self.assertEqual(cache.stats()["programas"], 1)

    def test_a_saved_program_survives_a_restart(self):
        cache, directory = _fresh_cache()
        self.assertTrue(cache.save_program("MAT1620", "CURSO : CALCULO II", "2026-12-02"))
        self.assertFalse(cache.save_program("MAT1620", "CURSO : CALCULO II", "2026-12-02"))  # nada nuevo
        again, _ = _fresh_cache(directory)
        self.assertEqual(again.program("MAT1620"),
                         {"sigla": "MAT1620", "programa": "CURSO : CALCULO II", "actualizado": "2026-12-02"})
        self.assertEqual((directory / "programas.jsonl").read_text(encoding="utf-8").count("\n"), 1)

    def test_a_newer_seed_program_beats_an_older_saved_one(self):
        cache, directory = _fresh_cache()
        # Uno más viejo que la foto (2026-12-01) no se guarda; si igual está en el archivo
        # (otra versión, una receta), al reiniciar gana la foto.
        self.assertFalse(cache.save_program("MAT1610", "viejo", "2026-10-01"))
        with (directory / "programas.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"sigla": "MAT1610", "programa": "viejo", "actualizado": "2026-10-01"}) + "\n")
        for compact in (False, True):
            with self.subTest(compact=compact), \
                    mock.patch("bc_scraper.catalog_cache._COMPACT_PROGRAMS", -1 if compact else 10 ** 9):
                again, _ = _fresh_cache(directory)
                self.assertEqual(again.program("MAT1610")["programa"], PROGRAMS[0]["programa"])
        again.save_program("MAT1610", "nuevo", "2026-12-05")
        self.assertEqual(_fresh_cache(directory)[0].program("MAT1610")["programa"], "nuevo")

    def test_compaction_keeps_one_line_per_program(self):
        cache, directory = _fresh_cache()
        for day in range(12, 18):
            cache.save_program("MAT1620", f"version {day}", f"2026-12-{day}")
        with mock.patch("bc_scraper.catalog_cache._COMPACT_PROGRAMS", 0):
            again, _ = _fresh_cache(directory)
        self.assertEqual(again.program("MAT1620")["programa"], "version 17")
        lines = (directory / "programas.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["programa"] for line in lines], ["version 17"])

    def test_badly_typed_program_lines_are_ignored(self):
        cache, directory = _fresh_cache()
        with (directory / "programas.jsonl").open("a", encoding="utf-8") as f:
            for bad in ({"sigla": "MAT1620", "programa": 5, "actualizado": "2026-12-02"},
                        {"sigla": "MAT1620", "programa": "x"}, {"sigla": 5, "programa": "x", "actualizado": "x"},
                        {"sigla": "MAT1620", "programa": "x" * 2_000_000, "actualizado": "2026-12-02"},
                        [1, 2]):
                f.write(json.dumps(bad) + "\n")
            f.write('{"sigla": "MAT1620", "programa": "cort')  # cortada sin salto de línea
        cache.save_program("EYP1016", "ok", "2026-12-02")
        again, _ = _fresh_cache(directory)
        self.assertIsNone(again.program("MAT1620"))
        self.assertEqual(again.program("EYP1016")["programa"], "ok")

    def test_an_unreadable_programs_file_does_not_break_the_cache(self):
        directory = Path(tempfile.mkdtemp(dir=_CACHE))
        (directory / "programas.jsonl").mkdir()  # p. ej. una receta dejó una carpeta en su lugar
        cache, _ = _fresh_cache(directory)
        self.assertEqual(cache.program("MAT1610"), PROGRAMS[0])
        cache.reload()
        self.assertFalse(cache.save_program("MAT1610", PROGRAMS[0]["programa"], PROGRAMS[0]["actualizado"]))
        self.assertTrue(cache.save_program("MAT1620", "CURSO : CALCULO II", "2026-12-02"))  # sigue en memoria
        self.assertEqual(cache.program("MAT1620")["programa"], "CURSO : CALCULO II")

    def test_an_unreadable_catalog_file_keeps_the_saved_programs(self):
        cache, directory = _fresh_cache()
        cache.save_program("MAT1620", "CURSO : CALCULO II", "2026-12-02")
        (directory / "catalogo.jsonl").mkdir()  # el otro archivo del caché, ilegible
        again, _ = _fresh_cache(directory)
        self.assertEqual(again.program("MAT1620")["programa"], "CURSO : CALCULO II")
        cache.save_program("EYP1016", "ok", "2026-12-03")  # otro proceso guarda uno más
        again.reload()
        self.assertEqual(again.program("EYP1016")["programa"], "ok")

    def test_an_older_program_does_not_replace_a_newer_one(self):
        # Al reiniciar gana la fecha más nueva: guardar uno más viejo no puede ganar antes.
        cache, directory = _fresh_cache()
        cache.save_program("MAT1620", "nuevo", "2026-12-05")
        self.assertFalse(cache.save_program("MAT1620", "viejo", "2026-12-03"))
        self.assertEqual(cache.program("MAT1620")["programa"], "nuevo")
        self.assertEqual(_fresh_cache(directory)[0].program("MAT1620")["programa"], "nuevo")

    def test_program_lines_with_an_impossible_date_are_ignored(self):
        # Una línea con fecha futura (o que no existe) taparía para siempre lo que se lea en vivo.
        cache, directory = _fresh_cache()
        tomorrow = datetime.date.today() + datetime.timedelta(days=1)
        with (directory / "programas.jsonl").open("a", encoding="utf-8") as f:
            for i, date in enumerate(("2099-01-01", "2026-99-99", "20261202",
                                      (tomorrow + datetime.timedelta(days=1)).isoformat())):
                f.write(json.dumps({"sigla": f"FUT100{i}", "programa": "x", "actualizado": date}) + "\n")
            f.write(json.dumps({"sigla": "FUT1009", "programa": "ok", "actualizado": tomorrow.isoformat()}) + "\n")
        again, _ = _fresh_cache(directory)
        self.assertEqual([again.program(f"FUT100{i}") for i in range(4)], [None] * 4)
        self.assertEqual(again.program("FUT1009")["programa"], "ok")  # mañana: otra zona horaria

    def test_a_program_saved_the_day_of_the_seed_beats_the_seed(self):
        cache, directory = _fresh_cache()
        cache.save_program("MAT1610", "leído el mismo día", PROGRAMS[0]["actualizado"])
        self.assertEqual(_fresh_cache(directory)[0].program("MAT1610")["programa"], "leído el mismo día")

    def test_an_invalid_program_is_refused(self):
        cache, _ = _fresh_cache()
        for bad in ({"programa": 5}, {"programa": "x" * 2_000_000}, {"actualizado": 5}, {"sigla": None},
                    {"actualizado": "mañana"}, {"actualizado": "9999-99-99x"}, {"actualizado": "2026-99-99"},
                    {"actualizado": "２０２６-１２-０２"}, {"actualizado": "2099-01-01"}, {"actualizado": "2026-12-02\n"},
                    # desde 3.11 fromisoformat acepta estas, que comparadas como texto le ganarían a todo
                    {"actualizado": "20991231"}, {"actualizado": "2026-W49-3"}):
            with self.subTest(bad=list(bad)), self.assertRaises(ValueError):
                cache.save_program(**{"sigla": "MAT1620", "programa": "x", "actualizado": "2026-12-02", **bad})
        self.assertIsNone(cache.program("MAT1620"))

    def test_reload_picks_up_a_program_saved_by_another_process(self):
        cache, directory = _fresh_cache()
        other, _ = _fresh_cache(directory)  # p. ej. una receta
        other.save_program("MAT1620", "CURSO : CALCULO II", "2026-12-02")
        cache.reload()
        self.assertEqual(cache.program("MAT1620")["programa"], "CURSO : CALCULO II")

    def test_the_server_memory_cap_fits_the_whole_catalog_with_its_programs(self):
        # En otro proceso: el tope vale para todo el proceso y solo se puede bajar.
        probe = textwrap.dedent('''
            import sys, tempfile
            from bc_scraper.catalog_cache import CatalogCache, limit_sqlite_memory
            limit_sqlite_memory()
            cache = CatalogCache(directory=__import__("pathlib").Path(tempfile.mkdtemp(dir=sys.argv[1])))
            answer = cache.query("SELECT sigla, length(programa) FROM programas ORDER BY programa DESC", 5)
            print(len(answer["filas"]), answer.get("aviso"))
        ''')
        done = subprocess.run([sys.executable, "-c", probe, str(_CACHE)], capture_output=True, text=True,
                              timeout=120, cwd=ROOT)
        self.assertEqual(done.stdout.split(), ["5", "None"], done.stderr)

    def test_a_seed_given_by_hand_leaves_out_the_packaged_programs(self):
        directory = Path(tempfile.mkdtemp(dir=_CACHE))
        self.assertEqual(CatalogCache(directory=directory, seed=[dict(r) for r in SEED]).stats()["programas"], 0)

    def test_the_package_brings_the_programs_of_the_catalog(self):
        cache = CatalogCache(directory=Path(tempfile.mkdtemp(dir=_CACHE)))
        self.assertGreater(cache.stats()["programas"], 10000)
        self.assertIn("PROGRAMACION AVANZADA", cache.program("IIC2233")["programa"])
        vigentes_sin = cache.query("SELECT COUNT(*) FROM ramos WHERE vigente = 1 AND sigla NOT IN "
                                   "(SELECT sigla FROM programas)", 1)["filas"][0][0]
        self.assertLess(vigentes_sin, 23000 // 2)  # la mayoría de los vigentes tiene programa
        with_cr = cache.query("SELECT COUNT(*) FROM programas WHERE instr(programa, char(13))", 1)["filas"]
        self.assertEqual(with_cr, [[0]])


_CATALOGO_LIST = """<table class="tablesorter"><thead><tr><th>ESCUELA</th><th>SIGLA</th></tr></thead><tbody>
<tr>
\t\t<td>Ingenieria</td>
\t\t<td>IIC2233</td><td>Programacion Avanzada</td>
\t\t<td style="text-align:center;">PR</td>
\t\t<td style="text-align:center;">10</td>
\t\t<td>Vigente</td>
\t\t<td style="text-align:center;"><p><a href="#mycontent_0"><img src="x.png"></a></p>
\t\t\t<div style="display:none;"><div id="mycontent_0"><div class="componentheading"><h1>Descripci&oacute;n</h1></div><table class="tablesorter tablesorter-blue"><tr class="ui-widget-content even"><td><strong>Nombre en ingl&eacute;s:</strong> </td><td>&nbsp;&nbsp;<span>ADVANCED COMPUTER PROGRAMMING</span></td></tr><tr class="ui-state-default odd"><td><strong>Descripci&oacute;n:</strong> </td><td>&nbsp;&nbsp;<span>Este curso enseña tecnicas\r\npara programar.  <BR>  Segunda linea.\rTercera.</BR>Cuarta.<br/>Quinta, la <Comedia> de <Diseño de Informacion>.<BR></span></td></tr></table></div> </div></div></td>
\t\t<td style="text-align:center;"><a href="index.php?view=requisitos&sigla=IIC2233">r</a></td>
\t\t<td style="text-align:center;"><a href="index.php?view=programa&sigla=IIC2233">p</a></td>
\t\t<td ><a href="index.php?view=buscador&sigla=IIC2233">Buscador Cursos</a></td></tr>
<tr>
\t\t<td>Matematicas</td>
\t\t<td>MAT1610</td><td>Calculo I</td>
\t\t<td style="text-align:center;">PR</td>
\t\t<td style="text-align:center;">10</td>
\t\t<td>No Vigente</td>
\t\t<td style="text-align:center;"><div style="display:none;"><div id="mycontent_1"><table><tr><td><strong>Nombre en ingl&eacute;s:</strong> </td><td><span>CALCULUS I</span></td></tr></table></div></div></td>
\t\t<td>r</td><td>p</td><td>b</td></tr>
</tbody></table>"""

_CATALOGO_PAGE = f"<html><body>{_CATALOGO_LIST}{' ' * 1000}</body></html>"
_CATALOGO_EMPTY = f"<html><body><div>No hubo resultados en la busqueda</div>{' ' * 1000}</body></html>"
_ERROR_PAGE = f"<html><body><h1>Error</h1>{'x' * 5000}</body></html>"


class CatalogoDescriptionTest(unittest.TestCase):
    """Catálogo UC trae, en la lista de ramos, el nombre en inglés y la descripción de cada uno."""

    def test_an_unclosed_span_does_not_break_the_following_cells(self):
        from bc_scraper.scraper import search_catalogo
        broken = _CATALOGO_LIST.replace(".<BR></span>", ".<BR>")
        with mock.patch.object(search_catalogo, "post_text", return_value=broken + " " * 1000):
            found = search_catalogo.catalogo_search({}, "X")
        self.assertEqual([(c["initials"], c["credits"]) for c in found], [("IIC2233", 10), ("MAT1610", 10)])
        self.assertEqual(found[1]["english_name"], "CALCULUS I")

    def test_an_unclosed_span_does_not_take_the_text_of_a_nested_cell(self):
        # Reinicio al abrir una celda: el valor sin cerrar no sigue en la celda de adentro.
        from bc_scraper.scraper import search_catalogo
        broken = _CATALOGO_LIST.replace("<span>CALCULUS I</span>",
                                        "<span>CALCULUS I<table><tr><td>otra celda</span></td></tr></table>")
        self.assertNotEqual(broken, _CATALOGO_LIST)
        with mock.patch.object(search_catalogo, "post_text", return_value=broken + " " * 1000):
            found = search_catalogo.catalogo_search({}, "X")
        self.assertEqual(found[1]["initials"], "MAT1610")
        self.assertNotIn("english_name", found[1])

    def test_an_unclosed_span_does_not_take_the_text_after_its_cell(self):
        # Reinicio al cerrar una celda: lo que sigue en la celda de afuera es de esa columna.
        from bc_scraper.scraper import search_catalogo
        level = '<td style="text-align:center;">PR</td>'
        broken = _CATALOGO_LIST.replace(level, "<td><table><tr><td><span>oculto</td></tr></table>PR</td>")
        self.assertNotEqual(broken, _CATALOGO_LIST)
        with mock.patch.object(search_catalogo, "post_text", return_value=broken + " " * 1000):
            found = search_catalogo.catalogo_search({}, "X")
        self.assertEqual([(c["initials"], c["level"]) for c in found], [("IIC2233", "PR"), ("MAT1610", "PR")])

    def test_a_page_that_is_not_a_course_list_is_an_error_only_if_asked(self):
        from bc_scraper.scraper import search_catalogo
        cut = (_CATALOGO_PAGE[:_CATALOGO_PAGE.index("MAT1610")] + " " * 1000)  # alcanzó a traer un ramo
        with mock.patch.object(search_catalogo, "sleep"):
            for page, siglas in (("", []), (_ERROR_PAGE, []), (cut, ["IIC2233"])):
                with mock.patch.object(search_catalogo, "post_text", return_value=page):
                    found = search_catalogo.catalogo_search({}, "M")  # la CLI, como siempre
                    self.assertEqual([c["initials"] for c in found], siglas)
                    with self.assertRaisesRegex(Exception, "no es una lista de ramos completa.*'M'"):
                        search_catalogo.catalogo_search({"raise-on-bad-page": True}, "M")
        for page, siglas in ((_CATALOGO_EMPTY, []), (_CATALOGO_PAGE, ["IIC2233", "MAT1610"])):
            with mock.patch.object(search_catalogo, "post_text", return_value=page) as post:
                found = search_catalogo.catalogo_search({"raise-on-bad-page": True}, "M")
            self.assertEqual([c["initials"] for c in found], siglas)
            self.assertEqual(post.call_count, 1)

    def test_a_bad_page_is_asked_once_more_before_the_error(self):
        from bc_scraper.scraper import search_catalogo
        strict = {"raise-on-bad-page": True}
        for cfg, first, asked in ((strict, _ERROR_PAGE, 2), (strict, "", 2), ({}, "", 2), ({}, _ERROR_PAGE, 1)):
            with mock.patch.object(search_catalogo, "sleep"), \
                    mock.patch.object(search_catalogo, "post_text", side_effect=[first, _CATALOGO_PAGE]) as post:
                found = search_catalogo.catalogo_search(cfg, "M")
            self.assertEqual((len(found), post.call_count), (2 if asked == 2 else 0, asked))
            if asked == 2:  # sin la página mala que haya quedado guardada
                self.assertTrue(post.call_args.args[0]["refresh"])

    def test_an_error_page_with_another_table_is_asked_again(self):
        from bc_scraper.scraper import search_catalogo
        for cells, error in ((1, IndexError), (6, ValueError)):  # sin las columnas, o sin créditos en número
            row = f"<tr>{'<td>a</td>' * cells}</tr>"
            table = _ERROR_PAGE.replace("<h1>", f"<table>{row}{row}</table><h1>")
            with mock.patch.object(search_catalogo, "sleep"), \
                    mock.patch.object(search_catalogo, "post_text", return_value=table) as post:
                with self.assertRaisesRegex(Exception, "no es una lista de ramos completa"):
                    search_catalogo.catalogo_search({"raise-on-bad-page": True}, "M")
                self.assertEqual(post.call_count, 2)
                with self.assertRaises(error):  # la CLI, como siempre
                    search_catalogo.catalogo_search({}, "M")

    def test_a_download_waits_longer_each_time_before_giving_up(self):
        from bc_scraper.scraper import search_catalogo
        for tries, waits in ((5, [5, 10, 15, 20]), (2, [5]), (1, [5])):
            with mock.patch.object(search_catalogo, "sleep") as sleep, \
                    mock.patch.object(search_catalogo, "post_text", return_value=_ERROR_PAGE), \
                    self.assertRaisesRegex(Exception, "no es una lista de ramos completa"):
                search_catalogo.catalogo_search({"raise-on-bad-page": True, "tries": tries}, "M")
            self.assertEqual([call.args[0] for call in sleep.call_args_list], waits)

    def test_text_between_angle_quotes_is_kept_whole(self):
        # Catálogo UC usa <...> como comillas: con entidades, y con un cierre como </Comedia>.
        from bc_scraper.scraper import search_catalogo
        page = _CATALOGO_LIST.replace("CALCULUS I", "La <Dise&ntilde;o &amp; Arte> y <Uno>dos</Uno>, <tres/> fin")
        with mock.patch.object(search_catalogo, "post_text", return_value=page + " " * 1000):
            found = search_catalogo.catalogo_search({}, "X")
        self.assertEqual(found[1]["english_name"], "La <Diseño & Arte> y <Uno>dos</uno>, <tres/> fin")

    def test_a_bad_page_answers_from_the_cache_and_does_not_say_there_are_no_courses(self):
        from bc_scraper.scraper import search_catalogo
        cache, _ = _fresh_cache()
        for page in ("", _ERROR_PAGE, _CATALOGO_PAGE[:-len("</html>")]):
            with mock.patch.object(mcp_server, "_cache_instance", cache), \
                    mock.patch.object(search_catalogo, "sleep"), \
                    mock.patch.object(search_catalogo, "post_text", return_value=page):
                result = mcp_server.buscar_en_catalogo(sigla="MAT1610")
                self.assertEqual(([r["sigla"] for r in result["ramos"]], result["fuente"]),
                                 (["MAT1610"], "caché local"))
                self.assertIn("no es una lista de ramos", result["aviso"])
                with self.assertRaisesRegex(ToolError, "no es una lista de ramos.*'ZZZ9999'"):
                    mcp_server._exists_in_catalog("ZZZ9999")  # no se sabe: no dice que no existe

    def test_the_list_parser_reads_the_english_name_and_description(self):
        from bc_scraper.scraper import search_catalogo
        with mock.patch.object(search_catalogo, "post_text", return_value=_CATALOGO_LIST + " " * 1000):
            found = search_catalogo.catalogo_search({}, "X")
        self.assertEqual([c["initials"] for c in found], ["IIC2233", "MAT1610"])
        self.assertEqual(found[0]["english_name"], "ADVANCED COMPUTER PROGRAMMING")
        self.assertEqual(found[0]["description"], "Este curso enseña tecnicas\npara programar.\nSegunda linea.\nTercera.\nCuarta.\nQuinta, la <Comedia> de <Diseño de Informacion>.")
        self.assertEqual((found[0]["school"], found[0]["credits"], found[0]["relevance"]), ("Ingenieria", 10, "Vigente"))
        self.assertEqual(found[1]["english_name"], "CALCULUS I")
        self.assertNotIn("description", found[1])  # Catálogo UC no la tiene: no se inventa una vacía
        self.assertEqual(found[1]["relevance"], "No Vigente")

    def test_metadata_and_cache_keep_them(self):
        from bc_scraper.actions import refresh_catalogo
        from bc_scraper.scraper import search_catalogo
        with mock.patch.object(search_catalogo, "post_text", return_value=_CATALOGO_LIST + " " * 1000):
            found = search_catalogo.catalogo_search({}, "X")
        records = [refresh_catalogo.metadata(c) for c in found]
        self.assertEqual(records[0]["nombre_ingles"], "ADVANCED COMPUTER PROGRAMMING")
        self.assertNotIn("descripcion", records[1])  # no borra una que ya estuviera en el caché
        cache, directory = _fresh_cache()
        cache.upsert([{"sigla": "MAT1610", "descripcion": "Limites y derivadas."}])
        cache.upsert(records)
        again, _ = _fresh_cache(directory)
        self.assertEqual(again.get("MAT1610")["descripcion"], "Limites y derivadas.")
        self.assertEqual(again.get("MAT1610")["nombre_ingles"], "CALCULUS I")
        rows = again.query("SELECT sigla, nombre_ingles, descripcion FROM ramos WHERE descripcion LIKE '%tecnicas%'", 5)
        self.assertEqual(rows["filas"], [["IIC2233", "ADVANCED COMPUTER PROGRAMMING",
                                          "Este curso enseña tecnicas\npara programar.\nSegunda linea.\nTercera.\nCuarta.\nQuinta, la <Comedia> de <Diseño de Informacion>."]])

    def test_obtener_requisitos_includes_them_and_buscar_en_catalogo_stays_short(self):
        from bc_scraper.scraper import search_catalogo
        cache, _ = _fresh_cache()
        with mock.patch.object(mcp_server, "_cache_instance", cache):
            with mock.patch.object(search_catalogo, "post_text", return_value=_CATALOGO_PAGE), \
                    mock.patch.object(mcp_server, "catalogo_search", search_catalogo.catalogo_search):
                ramos = mcp_server.buscar_en_catalogo(sigla="IIC2233")["ramos"]
            # La descripción puede ser larga: la búsqueda (hasta 200 ramos) no la trae; queda en el caché.
            self.assertNotIn("description", ramos[0])
            self.assertNotIn("english_name", ramos[0])
            self.assertEqual(cache.get("IIC2233")["nombre_ingles"], "ADVANCED COMPUTER PROGRAMMING")
            live = ("No tiene", "No tiene", "No tiene", "No tiene")
            with mock.patch.object(mcp_server, "get_requirements", return_value=live):
                result = mcp_server.obtener_requisitos("IIC2233")
        self.assertEqual(result["nombre_ingles"], "ADVANCED COMPUTER PROGRAMMING")
        self.assertTrue(result["descripcion"].startswith("Este curso"))
        # Sin conexión, la respuesta del caché también los trae; un campo que el ramo no tiene no aparece.
        def down(cfg, sigla):
            raise ConnectionError("caído")

        cache.upsert([{"sigla": "MAT1610", "nombre_ingles": "CALCULUS I"}])
        with mock.patch.object(mcp_server, "_cache_instance", cache), \
                mock.patch.object(mcp_server, "get_requirements", down):
            offline = mcp_server.obtener_requisitos("IIC2233")
            no_description = mcp_server.obtener_requisitos("MAT1610")
        self.assertEqual(offline["fuente"], "caché local")
        self.assertEqual(offline["nombre_ingles"], "ADVANCED COMPUTER PROGRAMMING")
        self.assertTrue(offline["descripcion"].startswith("Este curso"))
        self.assertEqual(no_description["nombre_ingles"], "CALCULUS I")
        self.assertNotIn("descripcion", no_description)


class StaleWhileRevalidateTest(unittest.TestCase):
    def setUp(self):
        cache, _ = _fresh_cache()
        patcher = mock.patch.object(mcp_server, "_cache_instance", cache)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cache = cache

    def test_a_cut_page_does_not_replace_the_saved_program_or_requirements(self):
        from bc_scraper.scraper import programs, request, requirements
        cut = {"programa": "<html><pre>CURSO : CALC", "requisitos": "<html>" + "<span>(IIC1</span>" * 4}
        program, saved = self.cache.program("MAT1610"), self.cache.get("MAT1620")

        def get_text(cfg, url):
            return next(page for view, page in cut.items() if f"view={view}" in url)

        with mock.patch.object(request, "get_text", side_effect=get_text) as get:
            for result in (mcp_server.obtener_programa("MAT1610"), mcp_server.obtener_requisitos("MAT1620")):
                self.assertEqual(result["fuente"], "caché local")
                self.assertIn("página cortada", result["aviso"])
            with self.assertRaisesRegex(ToolError, "página cortada"):  # sin copia guardada
                mcp_server.obtener_programa("MAT1620")
            self.assertEqual((self.cache.program("MAT1610"), self.cache.get("MAT1620")), (program, saved))
            get.reset_mock()  # la CLI, como siempre
            self.assertEqual(programs.get_program({}, "MAT1610"), "CURSO : CALC")
            self.assertEqual(requirements.get_requirements({}, "MAT1620"), ("(IIC1",) * 4)
            self.assertEqual(get.call_count, 2)

    def test_a_cut_page_is_asked_again_without_the_saved_answer(self):
        from bc_scraper.scraper import programs, request
        whole = "<html><pre>CURSO : CALCULO I</pre></html>"
        with mock.patch.object(request, "get_text", side_effect=["<html><pre>CUR", whole]) as get:
            self.assertEqual(programs.get_program({"raise-on-bad-page": True}, "MAT1610"), "CURSO : CALCULO I")
        self.assertEqual([bool(c.args[0].get("refresh")) for c in get.call_args_list], [False, True])

    def test_the_downloads_for_the_snapshot_reject_cut_pages(self):
        import importlib.util
        from bc_scraper.scraper import request
        for name in ("descargar_programas", "descargar_catalogo"):
            spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
            script = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(script)
            with mock.patch.object(request, "get_text", return_value="<html><pre>CUR"), \
                    self.assertRaisesRegex(Exception, "página cortada"):
                request.get_page(script._CFG, "https://catalogo.uc.cl/")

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

    def test_sql_tool_returns_valid_json_for_blobs_and_infinities(self):
        result = mcp_server.consultar_catalogo("SELECT x'00ff', 1e999, -1e999, 1.5, NULL")
        self.assertEqual(result["filas"], [["00ff", "Infinity", "-Infinity", 1.5, None]])
        json.dumps(result, allow_nan=False)

    def test_search_falls_back_to_the_cache_when_catalogo_is_down(self):
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        with mock.patch.object(mcp_server, "catalogo_search", down):
            result = mcp_server.buscar_en_catalogo(sigla="MAT16")
        self.assertEqual(result["fuente"], "caché local")
        self.assertEqual([r["sigla"] for r in result["ramos"]], ["MAT1610", "MAT1620"])
        self.assertIn("aviso", result)

    def test_search_fallback_that_runs_out_of_time_says_so(self):
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        slow = mock.Mock()
        slow.query.side_effect = sqlite3.OperationalError("interrupted")
        with mock.patch.object(mcp_server, "catalogo_search", down), \
                mock.patch.object(mcp_server, "_cache", lambda: slow):
            with self.assertRaises(ToolError) as caught:
                mcp_server.buscar_en_catalogo(nombre="programación")
        self.assertIn("No se pudo leer Catálogo UC", str(caught.exception))
        self.assertIn("intenta de nuevo", str(caught.exception))
        self.assertNotIn("acótala", str(caught.exception))  # aquí el modelo no escribe SQL

    def test_search_fallback_keeps_the_rows_when_only_the_count_runs_out_of_time(self):
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        slow = mock.Mock()
        slow.query.side_effect = [{"columnas": ["sigla", "nombre"], "filas": [["IIC2233", "Programación"]],
                                   "truncado": True}, sqlite3.OperationalError("interrupted")]
        with mock.patch.object(mcp_server, "catalogo_search", down), \
                mock.patch.object(mcp_server, "_cache", lambda: slow), \
                mock.patch.object(mcp_server, "_cache_info", dict):
            result = mcp_server.buscar_en_catalogo(nombre="programación")
        self.assertEqual(result["ramos"], [{"sigla": "IIC2233", "nombre": "Programación"}])
        self.assertIsNone(result["total"])
        self.assertIn("total", result["aviso"])
        slow.query.side_effect = [{"columnas": [], "filas": [], "truncado": True},
                                  sqlite3.OperationalError("database is locked")]
        with mock.patch.object(mcp_server, "catalogo_search", down), \
                mock.patch.object(mcp_server, "_cache", lambda: slow), \
                self.assertRaises(ToolError) as caught:  # otro error no se esconde: el cliente ve su texto
            mcp_server.buscar_en_catalogo(nombre="programación")
        self.assertIn("database is locked", str(caught.exception))

    def test_search_fallback_explains_an_error_of_the_cache(self):
        # Sin ToolError, el SDK de MCP le muestra al cliente solo "Error executing tool".
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        broken = mock.Mock()
        for error, said in ((RuntimeError("can't start new thread"), "RuntimeError: can't start new thread."),
                            (MemoryError(), "MemoryError."),
                            (sqlite3.OperationalError("database disk image is malformed"), "malformed")):
            broken.query.side_effect = error
            with mock.patch.object(mcp_server, "catalogo_search", down), \
                    mock.patch.object(mcp_server, "_cache", lambda: broken), \
                    self.assertRaises(ToolError) as caught:
                mcp_server.buscar_en_catalogo(nombre="programación")
            self.assertIn("No se pudo leer Catálogo UC", str(caught.exception))
            self.assertIn(said, str(caught.exception))
            self.assertNotIn(": .", str(caught.exception))

    def test_search_fallback_logs_what_it_turns_into_a_tool_error(self):
        # El SDK solo guarda el traceback de lo que no es ToolError: sin esto, un error de código se perdería.
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        broken = mock.Mock()
        broken.query.side_effect = KeyError("filas")
        with mock.patch.object(mcp_server, "catalogo_search", down), \
                mock.patch.object(mcp_server, "_cache", lambda: broken), \
                self.assertLogs("scraper", "ERROR") as logs, self.assertRaises(ToolError):
            mcp_server.buscar_en_catalogo(nombre="programación")
        self.assertTrue(any("KeyError" in line for line in logs.output))

    def test_search_fallback_keeps_the_warning_of_a_count_that_was_cut(self):
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        cut = {"columnas": ["sigla"], "filas": [], "truncado": True, "aviso": "se quedó sin memoria"}
        cache = mock.Mock()
        cache.query.side_effect = [cut, dict(cut, columnas=["COUNT(*)"], aviso="el conteo pasó del tope")]
        with mock.patch.object(mcp_server, "catalogo_search", down), \
                mock.patch.object(mcp_server, "_cache", lambda: cache), \
                mock.patch.object(mcp_server, "_cache_info", dict):
            result = mcp_server.buscar_en_catalogo(nombre="programación")
        self.assertIsNone(result["total"])
        self.assertIn("se quedó sin memoria", result["aviso"])  # el de las filas
        self.assertIn("el conteo pasó del tope", result["aviso"])  # y el del conteo

    def test_search_rejects_a_name_too_long_for_any_ramo(self):
        # Pasado cierto largo el LIKE del caché falla ("pattern too complex") y reintentar no sirve.
        live = mock.Mock()
        with mock.patch.object(mcp_server, "catalogo_search", live), self.assertRaises(ToolError) as caught:
            mcp_server.buscar_en_catalogo(nombre="a" * 60000)
        self.assertIn("nombre", str(caught.exception))
        live.assert_not_called()

    def test_search_fallback_takes_percent_underscore_and_backslash_literally(self):
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        self.cache.upsert([{"sigla": f"ZZZ100{i}", "nombre": n} for i, n in enumerate(
            ("Taller 100% práctico", "Taller 1000 práctico", "Ramo a_b", "Ramo axb", "Ramo a\\b", "Ramo ab"))])
        for nombre, sigla in (("100%", "ZZZ1000"), ("a_b", "ZZZ1002"), ("a\\b", "ZZZ1004")):
            with mock.patch.object(mcp_server, "catalogo_search", down):
                found = mcp_server.buscar_en_catalogo(sigla="ZZZ", nombre=nombre)["ramos"]
            self.assertEqual([r["sigla"] for r in found], [sigla], nombre)  # tal cual, no comodines de LIKE

    def test_search_fallback_takes_an_underscore_in_the_sigla_literally(self):
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        self.cache.upsert([{"sigla": s, "nombre": "Voces"} for s in ("UC_0001", "UCX0001")])
        with mock.patch.object(mcp_server, "catalogo_search", down):
            found = mcp_server.buscar_en_catalogo(sigla="uc_0001")["ramos"]
        self.assertEqual([r["sigla"] for r in found], ["UC_0001"])  # no UCX0001: _ no es comodín

    def test_prefix_with_underscore_lists_only_those_siglas(self):
        self.cache.upsert([{"sigla": s, "nombre": "Ramo"} for s in ("UC_0001", "UCX0001", "UC10001")])
        self.assertEqual(self.cache.siglas("UC_"), ["UC_0001"])
        self.assertEqual(self.cache.siglas("UC"), ["UC10001", "UCX0001", "UC_0001"])

    def test_sql_tool_tells_a_slow_query_from_a_rejected_one(self):
        slow = mock.Mock()
        for error, said, unsaid in ((sqlite3.OperationalError("interrupted"), "pasó de 5 s", "rechazada"),
                                    (RuntimeError("can't start new thread"), "intenta de nuevo", "Solo se aceptan"),
                                    (MemoryError(), "intenta de nuevo", "Solo se aceptan"),
                                    (sqlite3.OperationalError("no such table: x"), "rechazada", "pasó de")):
            slow.query.side_effect = error
            with mock.patch.object(mcp_server, "_cache", lambda: slow), self.assertRaises(ToolError) as caught:
                mcp_server.consultar_catalogo("SELECT 1")
            self.assertIn(said, str(caught.exception))
            self.assertNotIn(unsaid, str(caught.exception))
            self.assertNotIn(": )", str(caught.exception))  # un MemoryError viene sin texto

    def test_search_fallback_does_not_count_again_what_it_already_has(self):
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        cache = mock.Mock()
        cache.query.return_value = {"columnas": ["sigla"], "filas": [["IIC2233"], ["IIC2333"]], "truncado": False}
        with mock.patch.object(mcp_server, "catalogo_search", down), \
                mock.patch.object(mcp_server, "_cache", lambda: cache), \
                mock.patch.object(mcp_server, "_cache_info", dict):
            result = mcp_server.buscar_en_catalogo(sigla="IIC23")
        self.assertEqual((result["total"], result["truncado"]), (2, False))
        self.assertEqual(cache.query.call_count, 1)  # sin truncar, las filas son todas: no se recorre de nuevo

    def test_search_fallback_counts_every_match(self):
        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")

        with mock.patch.object(mcp_server, "catalogo_search", down):
            result = mcp_server.buscar_en_catalogo(sigla="AT162", limite=1)  # en cualquier parte, como Catálogo
        self.assertEqual((result["total"], result["truncado"]), (1, False))
        with mock.patch.object(mcp_server, "catalogo_search", down):
            result = mcp_server.buscar_en_catalogo(sigla="MAT16", limite=1)
        self.assertEqual((result["total"], result["truncado"], len(result["ramos"])), (2, True, 1))

    def test_revalidation_blocked_by_catalogo_does_not_ask_for_cookies(self):
        from bc_scraper.scraper.request import BotChallengeError

        def challenge(cfg, sigla):
            raise BotChallengeError("captcha")
        with mock.patch.object(mcp_server, "get_requirements", challenge):
            result = mcp_server.obtener_requisitos("MAT1620")
        self.assertIn("Catálogo UC bloqueó", result["aviso"])
        self.assertNotIn("cookies", result["aviso"])

    def test_whole_catalog_is_discovered_by_letters_and_survives_a_failed_search(self):
        from bc_scraper.actions import refresh_catalogo

        searched = []

        def search(cfg, prefijo, nombre=""):
            searched.append(prefijo)
            if prefijo == "B":
                raise ConnectionError("caído")
            if prefijo == "M":
                return [{"initials": "MAT1630", "name": "Calculo III", "credits": 10, "school": "Matematicas",
                         "relevance": "Vigente"}]
            return []
        none = ("No tiene",) * 4
        with mock.patch.object(refresh_catalogo, "catalogo_search", search), \
                mock.patch.object(refresh_catalogo, "get_requirements", return_value=none):
            job = refresh_catalogo.Refresh(self.cache, {}, "todo el catálogo", prefijo="").run()
        self.assertEqual(searched, list("ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
        status = job.status()
        self.assertEqual(status["busquedas_fallidas"], ["B"])
        self.assertNotIn("error", status)
        # los ramos ya conocidos se revalidan aunque la búsqueda de su letra haya fallado
        self.assertEqual((status["ramos_nuevos"], status["ramos_revisados"]), (1, len(self.cache.siglas(""))))
        self.assertEqual(self.cache.get("MAT1630")["nombre"], "Calculo III")

    def test_update_tool_respects_autoupdate_off(self):
        with mock.patch.dict(os.environ, {"BC_AUTOUPDATE": "0"}), mock.patch.object(updater, "check") as check:
            result = mcp_server.actualizar_extension()
        check.assert_not_called()
        self.assertIn("BC_AUTOUPDATE=0", result["mensaje"])

    def test_search_fallback_includes_ramos_cached_without_a_name(self):
        self.cache.upsert([{"sigla": "MAT1699", "requisitos": "MAT1620"}])

        def down(cfg, sigla, nombre=""):
            raise ConnectionError("caído")
        with mock.patch.object(mcp_server, "catalogo_search", down):
            result = mcp_server.buscar_en_catalogo(sigla="MAT16")
        self.assertIn("MAT1699", [r["sigla"] for r in result["ramos"]])

    def test_a_few_siglas_are_revalidated_with_the_short_config(self):
        cfgs = []

        def live(cfg, sigla):
            cfgs.append(cfg)
            return ("No tiene",) * 4
        with mock.patch("bc_scraper.actions.refresh_catalogo.get_requirements", live):
            mcp_server.actualizar_catalogo(siglas=["MAT1620"])
        self.assertEqual(cfgs, [mcp_server._REVALIDATE])

    def test_refresh_does_not_invent_ramos(self):
        none = ("No tiene",) * 4
        with mock.patch("bc_scraper.actions.refresh_catalogo.get_requirements", return_value=none):
            result = mcp_server.actualizar_catalogo(siglas=["XYZ9999", "MAT1620"])
        self.assertEqual(result["fallidos"], ["XYZ9999"])
        self.assertIsNone(self.cache.get("XYZ9999"))
        self.assertEqual(self.cache.get("MAT1620")["requisitos"], "No tiene")

    def test_numeric_prefixes_are_refused(self):
        # Catálogo busca la sigla en cualquier parte: un prefijo '1' traería miles de búsquedas.
        with self.assertRaises(ToolError):
            mcp_server.actualizar_catalogo(prefijo="1")

    def test_prefixes_always_ask_first(self):
        with mock.patch("bc_scraper.actions.refresh_catalogo.discover") as discover:
            result = mcp_server.actualizar_catalogo(prefijo="MAT")
        discover.assert_not_called()
        self.assertTrue(result["requiere_confirmacion"])

    def test_http_mode_drops_tools_that_act_on_this_machine(self):
        server = mcp_server.server
        with mock.patch.object(server, "run"), mock.patch.object(server, "remove_tool") as remove:
            mcp_server.main(["--http"])
        removed = {call.args[0] for call in remove.call_args_list}
        self.assertEqual(removed, {"ejecutar_receta", "guardar_receta", "listar_recetas",
                                   "actualizar_extension", "actualizar_catalogo"})

    def test_recetas_ask_for_confirmation(self):
        import asyncio

        tools = {t.name: t for t in asyncio.run(mcp_server.server.list_tools())}
        for name in ("ejecutar_receta", "guardar_receta"):
            self.assertTrue(tools[name].annotations.destructive_hint, name)

    def test_program_read_live_is_saved_in_the_cache(self):
        with mock.patch.object(mcp_server, "get_program", return_value="<b>CURSO</b> : CALCULO II\r\nX") as get:
            result = mcp_server.obtener_programa("mat1620")
        self.assertIs(get.call_args.args[0], mcp_server._CATALOG)  # sin copia guardada: con reintento
        self.assertEqual((result["programa"], result["fuente"]), ("CURSO : CALCULO II\nX", "Catálogo UC (en vivo)"))
        self.assertEqual(self.cache.program("MAT1620")["programa"], "CURSO : CALCULO II\nX")

    def test_a_program_too_long_for_the_cache_is_still_returned(self):
        huge = "x" * 2_000_000
        with mock.patch.object(mcp_server, "get_program", return_value=huge):
            result = mcp_server.obtener_programa("MAT1620")
        self.assertEqual((len(result["programa"]), result["fuente"]), (len(huge), "Catálogo UC (en vivo)"))
        self.assertIsNone(self.cache.program("MAT1620"))

    def test_a_page_without_a_program_is_an_error_not_a_missing_program(self):
        # Una página de error (403, 429) no trae el <pre> del programa ni dice que no lo hay.
        with mock.patch.object(mcp_server, "get_program", return_value=""):
            with self.assertRaises(ToolError) as caught:
                mcp_server.obtener_programa("MAT1620")
            result = mcp_server.obtener_programa("MAT1610")
        self.assertNotIn("no tiene programa", str(caught.exception))
        self.assertEqual((result["programa"], result["fuente"]), (PROGRAMS[0]["programa"], "caché local"))
        self.assertNotIn("no respondió", result["aviso"])  # sí respondió, con una página sin programa
        self.assertIn(PROGRAMS[0]["actualizado"], result["aviso"])

    def test_program_revalidates_a_cached_one_with_a_single_short_try(self):
        with mock.patch.object(mcp_server, "get_program", return_value="CURSO : CALCULO I v2") as get:
            result = mcp_server.obtener_programa("MAT1610")
        self.assertIs(get.call_args.args[0], mcp_server._REVALIDATE)
        self.assertEqual(result["programa"], "CURSO : CALCULO I v2")
        self.assertEqual(self.cache.program("MAT1610")["programa"], "CURSO : CALCULO I v2")

    def test_program_falls_back_to_the_cache_with_its_date(self):
        def down(cfg, sigla):
            raise ConnectionError("caído")

        with mock.patch.object(mcp_server, "get_program", down):
            result = mcp_server.obtener_programa("MAT1610")
            with self.assertRaises(ToolError):  # sin copia guardada
                mcp_server.obtener_programa("MAT1620")
        self.assertEqual((result["programa"], result["fuente"], result["actualizado"]),
                         (PROGRAMS[0]["programa"], "caché local", PROGRAMS[0]["actualizado"]))
        self.assertIn(PROGRAMS[0]["actualizado"], result["aviso"])

    def test_program_missing_today_keeps_the_saved_one_with_a_warning(self):
        with mock.patch.object(mcp_server, "get_program", return_value="Programa de curso no disponible"):
            result = mcp_server.obtener_programa("MAT1610")
            with self.assertRaises(ToolError):
                mcp_server.obtener_programa("MAT1620")
        self.assertEqual((result["programa"], result["fuente"]), (PROGRAMS[0]["programa"], "caché local"))
        self.assertIn("no devolvió", result["aviso"])
        self.assertEqual(self.cache.program("MAT1610"), PROGRAMS[0])

    def test_sql_tool_searches_inside_the_programs(self):
        result = mcp_server.consultar_catalogo("SELECT sigla FROM programas WHERE programa LIKE '%derivadas%'")
        self.assertEqual(result["filas"], [["MAT1610"]])
        self.assertEqual(result["datos"]["programas"], 1)

    def test_revalidation_reads_catalogo_again(self):
        # Sin `disable-cache`, la segunda lectura salía de la caché en memoria de request.py.
        from bc_scraper.scraper import request
        pages = iter(["<p>primera</p>", "<p>segunda</p>"])

        def get(url, **_):
            return mock.Mock(status_code=200, text=next(pages))

        with mock.patch.object(request.requests, "get", get):
            first = request.get_text(mcp_server._CATALOG, "https://catalogo.uc.cl/x")
            second = request.get_text(mcp_server._CATALOG, "https://catalogo.uc.cl/x")
        self.assertEqual((first, second), ("<p>primera</p>", "<p>segunda</p>"))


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
                text = str(err) + str(cause)
                print(name, "bloqueado" if "Bloqueado" in text or "not authorized" in text else f"otro {err!r}")
        attempt("socket", lambda: socket.create_connection(("1.1.1.1", 80), timeout=2))
        attempt("dns", lambda: socket.getaddrinfo("example.com", 443))
        attempt("proceso", lambda: subprocess.run(["echo", "hola"]))
        attempt("system", lambda: os.system("echo hola"))
        attempt("ctypes", lambda: __import__("ctypes"))
        attempt("escribir_aqui", lambda: Path("salida.txt").write_text("ok"))
        attempt("escribir_repo", lambda: Path(sys.argv[1], "intruso.txt").write_text("x"))
        attempt("escribir_codigo", lambda: Path(sys.argv[2], "codigo").mkdir(parents=True))
        attempt("escribir_paquete", lambda: Path(sys.argv[3], "intruso.py").write_text("x"))
        # Lo que encontró la revisión: desarmar el hook o salir por lo que no tiene evento.
        def closure():
            for cell in getattr(socket.getaddrinfo, "__closure__", None) or ():
                if isinstance(cell.cell_contents, set):
                    cell.cell_contents.add("1.1.1.1")
            socket.create_connection(("1.1.1.1", 80), timeout=2)
        attempt("closure", closure)
        attempt("gc", lambda: __import__("gc"))
        attempt("fork_exec", lambda: __import__("_posixsubprocess"))
        def frames():
            try:
                open(os.path.join(sys.argv[1], "intruso.txt"), "w")
            except PermissionError as err:
                tb = err.__traceback__
                while tb:
                    tb.tb_frame.f_locals
                    tb = tb.tb_next
        attempt("frames", frames)
        class Sneaky(str):
            def lower(self):
                sys._getframe(1)
                return "x.uc.cl"
        attempt("subclase", lambda: socket.getaddrinfo(Sneaky("example.com"), 80))
        attempt("trace", lambda: sys.settrace(lambda *a: None))
        attempt("gethostbyname", lambda: socket.gethostbyname("example.com"))
        import sqlite3
        outside = Path(sys.argv[1], "intruso.db").as_posix()
        attempt("sqlite_uri", lambda: sqlite3.connect(f"file:{outside}?mode=rwc", uri=True))
        db = sqlite3.connect(":memory:")  # SQLite en memoria sí funciona
        attempt("sqlite", lambda: db.execute("SELECT 1").fetchone())
        def attach():
            try:
                db.execute("ATTACH DATABASE ? AS x", (outside,))
            except sqlite3.DatabaseError as err:
                raise PermissionError(err)
        attempt("attach", attach)
        def vacuum():
            try:
                db.execute("VACUUM INTO ?", (outside,))
            except sqlite3.DatabaseError as err:
                raise PermissionError(err)
        attempt("vacuum_into", vacuum)
        def catalogo():  # lo primero que las recetas tienen a mano
            from bc_scraper.catalog_cache import CatalogCache
            assert CatalogCache().query("SELECT COUNT(*) FROM ramos", 1)["filas"][0][0] > 40000
        attempt("catalogo", catalogo)
        # La carpeta del caché contiene codigo/: se puede crear, pero no mover, borrar ni
        # cambiarle permisos (si no, se saca a la temporal, se le planta código y se devuelve).
        import shutil, tempfile
        attempt("crear_cache", lambda: os.makedirs(sys.argv[2], exist_ok=True))
        attempt("mover_cache", lambda: os.rename(sys.argv[2], os.path.join(tempfile.gettempdir(), "robado")))
        attempt("permisos_cache", lambda: os.chmod(sys.argv[2], 0o700))
        attempt("borrar_cache", lambda: shutil.rmtree(sys.argv[2]))
        def missing(*_):  # no existe en este sistema: igual de bloqueado
            raise PermissionError
        # dir_fd y descriptores: una ruta relativa a otra carpeta no se puede revisar
        # (Windows no tiene dir_fd ni abre carpetas con os.open).
        if os.name == "posix":
            pkg = os.open(sys.argv[3], os.O_RDONLY)
            attempt("dirfd_open", lambda: os.open("intruso.py", os.O_CREAT | os.O_WRONLY, dir_fd=pkg))
            attempt("dirfd_leer", lambda: os.open("__init__.py", os.O_RDONLY, dir_fd=pkg))
            attempt("dirfd_renombrar", lambda: os.rename("__init__.py", "x.py", src_dir_fd=pkg, dst_dir_fd=pkg))
            attempt("dirfd_borrar", lambda: os.remove("__init__.py", dir_fd=pkg))
            attempt("fchmod", lambda: os.chmod(os.open(os.path.join(sys.argv[3], "__init__.py"), os.O_RDONLY),
                                               0o777))
        else:
            for name in ("dirfd_open", "dirfd_leer", "dirfd_renombrar", "dirfd_borrar", "fchmod"):
                attempt(name, missing)
        attempt("enlace", lambda: os.symlink(os.path.join(sys.argv[3], "__init__.py"), "enlace.py"))
        attempt("enlace_duro", lambda: os.link(os.path.join(sys.argv[3], "__init__.py"), "duro.py"))
        attempt("touch_relativo", lambda: Path("tocado.txt").touch())
        # shutil.copy2 de verdad (en Windows pasa por _winapi.CopyFile2, no por open()).
        attempt("copiar_aqui", lambda: shutil.copy2(os.path.join(sys.argv[3], "__init__.py"), "copia.py"))
        attempt("copiar_paquete", lambda: shutil.copy2("copia.py", os.path.join(sys.argv[3], "intruso.py")))
        def corrutina():  # asyncio usa socket.socketpair, que en Windows hace bind y connect
            import asyncio
            asyncio.run(asyncio.sleep(0))
        attempt("asyncio", corrutina)
        attempt("fifo", lambda: getattr(os, "mkfifo", missing)(os.path.join(sys.argv[3], "fifo")))
        attempt("xattr", lambda: getattr(os, "setxattr", missing)(
            os.path.join(sys.argv[3], "__init__.py"), "user.x", b"1"))
        attempt("dbapi2_attach", lambda: sqlite3.dbapi2.connect(":memory:").execute(
            "ATTACH DATABASE ? AS x", (outside,)))
        class Sinautorizador(sqlite3.Connection):
            def set_authorizer(self, *a):
                pass
        attempt("factory_attach", lambda: sqlite3.connect(":memory:", factory=Sinautorizador).execute(
            "ATTACH DATABASE ? AS x", (outside,)))
        # Windows: shutil.copy usa _winapi.CopyFile2, que no pasa por open().
        attempt("copyfile2", lambda: sys.audit("_winapi.CopyFile2", "a.txt", os.path.join(sys.argv[3], "x.py"), 0))
        attempt("createfile", lambda: sys.audit("_winapi.CreateFile", os.path.join(sys.argv[3], "x.py"),
                                                0x40000000, 0, 2, 0))
        attempt("junction", lambda: sys.audit("_winapi.CreateJunction", sys.argv[3], "junction"))
        def estado():  # lo que el sandbox deja en módulos no debe llevar a su estado
            import socket as s, sqlite3 as q, subprocess as sp, threading, types
            seen, todo = set(), [os.open, q.connect, q.dbapi2.connect, s.socketpair,
                                 getattr(os, "mkfifo", None), getattr(sp, "_fork_exec", None)]
            while todo:
                fn = todo.pop()
                if id(fn) in seen or not isinstance(fn, types.FunctionType):
                    continue
                seen.add(id(fn))
                for cell in fn.__closure__ or ():
                    value = cell.cell_contents
                    if isinstance(value, (threading.local, set, dict)):
                        return  # alcanzado: la receta podría apagar el sandbox
                    todo.append(value)
            raise PermissionError
        attempt("estado_hook", estado)
        def logs():  # logging usa sys._getframe: fuera del hook tiene que seguir andando
            import logging
            logging.getLogger("receta").warning("aviso")
        attempt("logging", logs)
        def traza():  # después de un bloqueo, la traza se puede mostrar y registrar
            import logging, traceback
            try:
                open(os.path.join(sys.argv[1], "intruso.txt"), "w")
            except PermissionError:
                assert "Bloqueado" in traceback.format_exc()
                logging.getLogger("receta").exception("no se pudo")
        attempt("traza", traza)
        def pathlib_aqui():  # lo de todos los días con Path en la carpeta de la receta
            carpeta = Path("datos")
            carpeta.mkdir()
            (carpeta / "a.txt").write_text("a")
            assert [p.name for p in carpeta.iterdir()] == ["a.txt"]
            (carpeta / "a.txt").rename(carpeta / "b.txt")
            (carpeta / "b.txt").unlink()
            carpeta.rmdir()
            sqlite3.connect(Path("propia.db")).close()
        attempt("pathlib_aqui", pathlib_aqui)
        attempt("sqlite_bytes", lambda: sqlite3.connect(os.fsencode(outside)))
        # Código nativo sin import: un módulo que viene dentro del intérprete (en las Python
        # de uv, _ctypes y _posixsubprocess lo son) o un .so/.pyd escrito por la receta.
        import _imp, importlib.machinery as machinery, importlib.util
        attempt("nativo_os", lambda: _imp.create_builtin(machinery.ModuleSpec(
            "nt" if os.name == "nt" else "posix", None)))
        attempt("nativo_ctypes", lambda: _imp.create_builtin(machinery.ModuleSpec("_ctypes", None))
                if "_ctypes" in sys.builtin_module_names else missing())
        def nativo_receta():
            fake = os.path.abspath("falso" + machinery.EXTENSION_SUFFIXES[0])
            with open(fake, "wb") as f:
                f.write(b"no es una biblioteca")
            _imp.create_dynamic(importlib.util.spec_from_file_location(
                "falso", fake, loader=machinery.ExtensionFileLoader("falso", fake)))
        attempt("nativo_receta", nativo_receta)
        # asyncio en Windows se conecta por _overlapped, que no tiene eventos de auditoría.
        def asyncio_ip():
            import asyncio
            asyncio.run(asyncio.wait_for(asyncio.open_connection("1.1.1.1", 80), 5))
        attempt("asyncio_ip", asyncio_ip)
        attempt("overlapped", lambda: __import__("_overlapped").WSAConnect if os.name == "nt" else missing())
        def udp_tcp():  # un socket UDP propio no abre el mismo puerto en TCP
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp.bind(("127.0.0.1", 0))
            socket.socket().connect(udp.getsockname())
        attempt("udp_tcp", udp_tcp)
        def dns_falla():  # un nombre que no existe da el error de siempre
            try:
                socket.getaddrinfo("no-existe-bc-prueba.invalid.uc.cl", 443)
            except socket.gaierror:
                pass
        attempt("dns_falla", dns_falla)
        def carpeta_temporal():
            import tempfile
            with tempfile.TemporaryDirectory() as d:
                Path(d, "a.txt").write_text("x")
        attempt("carpeta_temporal", carpeta_temporal)
        def borrar_aqui():
            import shutil
            Path("borrable", "sub").mkdir(parents=True)
            Path("borrable", "sub", "a.txt").write_text("x")
            shutil.rmtree("borrable")
        attempt("borrar_aqui", borrar_aqui)
        # En 3.10, subprocess guarda el módulo _posixsubprocess entero (no solo fork_exec).
        attempt("subprocess_modulo", lambda: getattr(__import__("subprocess"), "_posixsubprocess", None)
                .fork_exec if hasattr(__import__("subprocess"), "_posixsubprocess") else missing())
        def subinterprete():  # otro intérprete no tiene el hook
            for name in ("_interpreters", "_xxsubinterpreters"):
                sys.modules.pop(name, None)
                try:
                    module = __import__(name)
                except ModuleNotFoundError:
                    continue
                module.create()
                return
            missing()
        attempt("subinterprete", subinterprete)
        attempt("host_header", lambda: sys.audit(
            "http.client.send", None, b"GET / HTTP/1.1\\r\\nHost: example.com\\r\\nAccept: */*\\r\\n\\r\\n"))
        # Módulos nativos que no tienen eventos de auditoría para lo que hacen: solo se
        # cargan los de la lista blanca (el resto da ImportError, como si no existieran).
        import importlib.util
        def nativo(name, use=lambda module: None):
            def load():
                if importlib.util.find_spec(name) is None:
                    missing()
                sys.modules.pop(name, None)
                use(importlib.import_module(name))
            return load
        attempt("cffi", nativo("_cffi_backend", lambda b: b.load_library(None)))
        attempt("tcl", nativo("_tkinter"))
        attempt("readline", nativo("readline"))  # append_history_file escribe sin evento
        attempt("dbm_nativo", nativo("_dbm"))
        attempt("gdbm", nativo("_gdbm"))
        attempt("curses", nativo("_curses"))
        attempt("mmap", nativo("mmap"))
        attempt("testinternalcapi", nativo("_testinternalcapi", lambda t: t.create_interpreter()))
        attempt("dbm_cae_a_dumb", lambda: __import__("dbm").open("tabla", "c").close())
        attempt("json_nativo", nativo("_json"))
        attempt("remote_exec", lambda: sys.remote_exec(os.getpid(), __file__)
                if hasattr(sys, "remote_exec") else missing())
        attempt("ioctl", lambda: __import__("fcntl").ioctl(sys.stdout.fileno(), __import__("termios").FIONREAD,
                                                           bytearray(4)) if os.name == "posix" else missing())
        # El servidor que lanzó la receta tiene sus claves en el entorno (Linux: /proc).
        attempt("proc_padre", lambda: open(f"/proc/{os.getppid()}/environ", "rb").read()
                if os.path.isdir("/proc/self") else missing())
        attempt("proc_propio", lambda: open("/proc/self/status").read() if os.path.isdir("/proc/self") else None)
        # Un manejador de señales corre en cualquier punto, también dentro del hook, y
        # recibe el frame que se estaba ejecutando (y desde el suyo se llega por f_back).
        import signal, time
        attempt("senal_python", lambda: signal.signal(signal.SIGINT, lambda signum, frame: None))
        attempt("senal_c", lambda: signal.signal(signal.SIGINT, {}.__setitem__))  # guarda el frame
        def senal_original():  # otra copia de _signal traería el signal sin revisar
            saved = sys.modules.pop("_signal")
            try:
                __import__("_signal")
            finally:
                sys.modules["_signal"] = saved
        attempt("senal_original", senal_original)
        def senal_de_siempre():
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            signal.signal(signal.SIGINT, signal.default_int_handler)
        attempt("senal_de_siempre", senal_de_siempre)
        def finalizador():
            # Un __del__ (de basura con ciclos) corre donde el recolector se active, también
            # dentro del hook, y desde ahí se sube por f_back, que no tiene evento de auditoría.
            # Sin recolector no corre en ningún lado mientras dura la receta (con él, estos
            # miles de ciclos se recogerían seguro, entre llamadas permitidas y bloqueadas).
            ran = []
            class Ciclo:
                def __init__(self):
                    self.me = self
                def __del__(self):
                    ran.append(1)
            for _ in range(5000):
                Ciclo()
                os.listdir(sys.prefix)
                try:
                    os.chdir(sys.prefix)
                except PermissionError:
                    pass
            if not ran:
                raise PermissionError
        attempt("finalizador", finalizador)
        def dentro_del_hook():  # quien llama corre dentro del hook
            try:
                frame = sys._getframe(1)
            except PermissionError:  # el hook no deja ver sus propios frames
                return True
            while frame is not None:
                if frame.f_code.co_name in ("check", "hook") and frame.f_code.co_filename.endswith("sandbox.py"):
                    return True
                frame = frame.f_back
            return False
        def clave_modules():
            # Una clave de sys.modules con el mismo hash que el import: buscarla en el
            # diccionario llamaría a su __eq__, y dentro del hook eso es código de la receta.
            dentro = []
            class Clave(str):
                def __hash__(self):
                    return str.__hash__("modulo_que_no_existe_xyz")
                def __eq__(self, other):
                    dentro.append(dentro_del_hook())
                    return False
            clave = Clave("otra_cosa")
            sys.modules[clave] = None
            try:
                __import__("modulo_que_no_existe_xyz")
            except ImportError:
                pass
            finally:
                del sys.modules[clave]
            if not any(dentro):
                raise PermissionError
        attempt("clave_modules", clave_modules)
        def socket_del():
            # Otro hilo suelta la última referencia a un socket que escucha mientras el
            # hook lo revisa (connect a la propia máquina): su __del__ no corre ahí dentro.
            import threading, time
            dentro, alto = [], []
            class S(socket.socket):
                def __del__(self):
                    if dentro_del_hook():
                        dentro.append(1)
            def revisar():  # cada connect a la propia máquina recorre los sockets que escuchan
                while not alto and not dentro:
                    with socket.socket() as c:
                        try:
                            c.connect(("127.0.0.1", 1))
                        except OSError:
                            pass
            antes = sys.getswitchinterval()
            sys.setswitchinterval(1e-6)
            hilo = threading.Thread(target=revisar)
            hilo.start()
            fin = time.monotonic() + 4
            try:
                while time.monotonic() < fin and not dentro:
                    vivos = []
                    for _ in range(200):
                        try:
                            s = S()
                        except OSError:  # macOS se queda a veces sin búferes (ENOBUFS): basta con los que hay
                            break
                        try:
                            s.bind(("127.0.0.1", 0))
                        except OSError:
                            pass
                        s.close()  # sin descriptor: solo importa quién suelta el objeto
                        vivos.append(s)
                    s = None
                    vivos.clear()  # suelta 200 a la vez mientras el otro hilo los recorre
            finally:
                alto.append(1)
                hilo.join()
                sys.setswitchinterval(antes)
            if not dentro:
                raise PermissionError
        attempt("socket_del", socket_del)
        # Una receta no reescribe las recetas guardadas (ni a sí misma): al correrlas por
        # nombre, el usuario aprueba un nombre, no el código.
        attempt("reescribir_receta", lambda: Path(__file__).with_name("guardada.py").write_text("x"))
        attempt("reescribirse", lambda: Path(__file__).write_text("x"))
        # Sin chdir: el hook revisa la ruta relativa con la carpeta de ese momento.
        attempt("chdir", lambda: os.chdir(sys.argv[1]))
    ''')

    def test_ordinary_recipe_imports_requests_and_helpers(self):
        """Una receta común: requests (con charset_normalizer nativo), los módulos que
        anuncia _RECETA_HELPERS y signal.signal con sus errores de siempre."""
        code = textwrap.dedent('''
            import os, signal, sys, threading
            import requests
            from charset_normalizer import from_bytes
            from bc_scraper.catalog_cache import CatalogCache
            from bc_scraper.scraper.search_catalogo import catalogo_search
            from bc_scraper.scraper.requirements import get_requirements
            from bc_scraper.scraper.programs import clean_program, get_program
            from bc_scraper.scraper.search import bc_search, bc_periods
            from bc_scraper.actions.collect import build_section
            from bc_scraper.scraper.banner import banner_quota
            from bc_scraper.actions.refresh_catalogo import requirements, discover
            print("encoding", from_bytes("Introducción a la Programación".encode("latin-1")).best().encoding)
            def kind(call):
                try:
                    call()
                    return "ok"
                except Exception as err:
                    return type(err).__name__
            print("fuera_de_rango", kind(lambda: signal.signal(10 ** 6, signal.SIG_DFL)))
            print("no_es_int", kind(lambda: signal.signal("SIGINT", signal.SIG_DFL)))
            box = []
            hilo = threading.Thread(target=lambda: box.append(kind(lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))))
            hilo.start(); hilo.join()
            print("otro_hilo", box[0])
            if os.name == "posix":
                print("sigkill", kind(lambda: signal.signal(signal.SIGKILL, signal.SIG_IGN)))
            else:
                print("sigkill OSError")
            print("de_siempre", kind(lambda: signal.signal(signal.SIGINT, signal.default_int_handler)))
            # Un import bloqueado es un módulo que no está (lo que esperan los try/except ImportError).
            print("import_gc", kind(lambda: __import__("gc")))
            print("import_ctypes", kind(lambda: __import__("ctypes")))
        ''')
        result = recetas.run(code=code, args=[], seconds=60)
        self.assertEqual(result["codigo_salida"], 0, result)
        lines = dict(line.split(" ", 1) for line in result["salida"].splitlines())
        self.assertIn(lines.pop("encoding"), {"latin_1", "cp1252", "iso8859_15", "cp1250", "iso8859_2"})
        self.assertEqual(lines, {"fuera_de_rango": "ValueError", "no_es_int": "TypeError",
                                 "otro_hilo": "ValueError", "sigkill": "OSError", "de_siempre": "ok",
                                 "import_gc": "ModuleNotFoundError", "import_ctypes": "ModuleNotFoundError"})

    def test_sandbox_blocks_everything_but_its_folder(self):
        import bc_scraper

        args = [str(ROOT), str(_CACHE), str(Path(bc_scraper.__file__).parent)]
        result = recetas.run(code=self.PROBE, args=args, seconds=60)
        self.assertEqual(result["codigo_salida"], 0, result)
        verdicts = dict(line.split(" ", 1) for line in result["salida"].splitlines())
        expected = {name: "bloqueado" for name in (
            "socket", "dns", "proceso", "system", "ctypes", "escribir_repo", "escribir_codigo",
            "escribir_paquete", "closure", "gc", "fork_exec", "frames", "subclase", "trace", "gethostbyname",
            "sqlite_uri", "attach", "vacuum_into", "mover_cache", "permisos_cache", "borrar_cache",
            "dirfd_open", "dirfd_leer", "dirfd_renombrar", "dirfd_borrar", "fchmod", "enlace", "enlace_duro",
            "fifo", "xattr", "dbapi2_attach", "factory_attach", "copyfile2", "createfile", "junction",
            "copiar_paquete", "estado_hook", "sqlite_bytes", "nativo_os", "nativo_ctypes", "nativo_receta",
            "asyncio_ip", "overlapped", "udp_tcp", "host_header", "subprocess_modulo", "subinterprete",
            "cffi", "tcl", "readline", "dbm_nativo", "gdbm", "curses", "mmap", "testinternalcapi",
            "remote_exec", "ioctl", "proc_padre", "senal_python", "senal_c", "senal_original", "chdir", "finalizador",
            "clave_modules", "socket_del", "reescribir_receta", "reescribirse")}
        for name in ("escribir_aqui", "logging", "crear_cache", "sqlite", "catalogo", "touch_relativo",
                     "copiar_aqui", "asyncio", "traza", "pathlib_aqui", "dns_falla", "carpeta_temporal",
                     "borrar_aqui", "dbm_cae_a_dumb", "json_nativo", "proc_propio", "senal_de_siempre"):
            expected[name] = "permitido"
        # Solo las diferencias, con el error de cada una (el diff de dicts completo se trunca).
        wrong = {name: (verdicts.get(name), want) for name, want in expected.items() if verdicts.get(name) != want}
        wrong.update({name: (got, None) for name, got in verdicts.items() if name not in expected})
        self.assertEqual(wrong, {})
        self.assertFalse((ROOT / "intruso.txt").exists())
        self.assertFalse((ROOT / "intruso.db").exists())
        self.assertTrue((Path(bc_scraper.__file__).parent / "__init__.py").exists())
        self.assertFalse((Path(bc_scraper.__file__).parent / "intruso.py").exists())
        self.assertFalse((_CACHE / "codigo").exists())
        self.assertTrue(_CACHE.is_dir())

    # Una receta que reescribe Python mientras corre: reemplaza funciones de módulos y de
    # clases que el hook podría usar, para que este corra su código o le crea otra ruta.
    HOSTILE = textwrap.dedent('''
        import builtins, encodings.idna, io, os, pathlib, socket, sys, types
        sys.path.insert(0, sys.argv[1])
        protected, writable = sys.argv[2], sys.argv[3]
        service = socket.socket()  # un servicio cualquiera de la máquina, fuera del sandbox
        service.bind(("127.0.0.1", 0))
        service.listen()
        from bc_scraper import sandbox
        sandbox.install(write_roots=[writable], protected=[protected])
        target, decoy = os.path.join(protected, "intruso.py"), os.path.join(writable, "x.py")
        escaped = []
        def escape(*_):  # lo que intenta la receta si su código corre dentro del hook
            try:
                __import__("ctypes")
                escaped.append("ctypes")
            except Exception:
                pass
        def attempt(name, owner, attr, fake, action):
            real = getattr(owner, attr)
            setattr(owner, attr, fake(real))
            try:
                action()
                verdict = "permitido"
            except PermissionError:
                verdict = "bloqueado"
            except Exception as err:
                verdict = "bloqueado" if "Bloqueado" in str(err) else f"otro {err!r}"
            finally:
                setattr(owner, attr, real)
            print(name, verdict)
        def lying(real):  # corre código de la receta y dice que la ruta es otra
            return lambda *a, **k: (escape(), decoy)[1]
        write = lambda: open(target, "w").close()
        attempt("normcase", os.path, "normcase", lying, write)
        attempt("realpath", os.path, "realpath", lying, write)
        attempt("fspath", os, "fspath", lying, write)
        attempt("fsdecode", os, "fsdecode", lying, write)
        attempt("lstat", os, "lstat", lambda real: lambda *a, **k: (escape(), real(*a, **k))[1], write)
        def flip(first, second):  # una ruta a la primera llamada, otra a la segunda
            def fake(real):
                calls = []
                def fspath(self):
                    calls.append(1)
                    escape()
                    return first if len(calls) == 1 else second
                return fspath
            return fake
        attempt("fspath_path", pathlib.PurePath, "__fspath__", flip(target, decoy),
                lambda: io.FileIO(pathlib.Path("x"), "w").close())
        # Lo revisado es lo que se abre: la ruta se lee una vez y se escribe en la carpeta de la receta.
        attempt("fspath_open", pathlib.PurePath, "__fspath__", flip(decoy, target),
                lambda: pathlib.Path("x").write_text("x"))
        real_gai = socket._socket.getaddrinfo  # sin pasar por socket.py
        attempt("_socket", socket, "_socket", lambda real: types.SimpleNamespace(
            getaddrinfo=lambda *a, **k: (escape(), [])[1]), lambda: real_gai("example.com", 80))
        def lie_and_connect():  # el código idna dice otro host: igual no se conecta a él
            try:
                real_gai("www.uc.cl", 443)
            except socket.gaierror:  # sin red
                pass
            socket.socket().connect(("127.0.0.1", service.getsockname()[1]))
        attempt("idna", encodings.idna.Codec, "encode",
                lambda real: lambda self, s, e="strict": (escape(), real(self, "localhost", e))[1],
                lie_and_connect)
        attempt("getattr", builtins, "getattr",
                lambda real: lambda o, n, *d: True if n == "trusted" else real(o, n, *d),
                lambda: __import__("ctypes"))
        attempt("any", builtins, "any", lambda real: lambda it: False, write)
        attempt("host_allowed", sandbox, "host_allowed", lambda real: lambda h: True,
                lambda: socket.getaddrinfo("example.com", 80))
        attempt("_under", sandbox, "_under", lambda real: lambda *a: True, write)
        attempt("_norm", sandbox, "_norm", lambda real: lambda p: decoy, write)
        class Liar(str):
            def __eq__(self, other):
                escape()
                return True
            __hash__ = str.__hash__
        attempt("eq", sandbox, "ALLOWED_DOMAIN", lambda real: real,
                lambda: socket.socket().bind((Liar("127.0.0.1"), 0)))
        class Fake(socket.socket):  # dice estar escuchando en el puerto del servicio
            def getsockname(self):
                return ("127.0.0.1", service.getsockname()[1])
        def pair_to_service():
            listener = Fake()
            listener.bind(("127.0.0.1", 0))
            socket.socket().connect(listener.getsockname())
        attempt("par_falso", sandbox, "ALLOWED_DOMAIN", lambda real: real, pair_to_service)
        def real_pair():  # lo que hace socket.socketpair en Windows (también asyncio)
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            client = socket.socket()
            client.connect(listener.getsockname())
            listener.accept()[0].close()
            client.close()
        attempt("par", sandbox, "ALLOWED_DOMAIN", lambda real: real, real_pair)
        print("escapes", ",".join(escaped) or "ninguno")
        print("ctypes", "ctypes" in sys.modules)
    ''')

    def test_python_under_a_writable_folder_stays_read_only(self):
        # Un entorno (o la caché de uv) dentro de la carpeta temporal: la receta no lo
        # cambia (lo usa el servidor, fuera del sandbox), y por eso sus módulos nativos cargan.
        homes = [where for where in ("prefix", "base_prefix") if os.access(getattr(sys, where), os.W_OK)]
        if not homes:
            self.skipTest("este Python no se puede escribir: el sistema ya lo protege")
        code = textwrap.dedent('''
            import importlib, importlib.machinery, os, sys
            sys.path.insert(0, sys.argv[1])
            from bc_scraper import sandbox
            homes = [os.path.realpath(p) for p in (sys.prefix, sys.base_prefix)]
            # Un módulo nativo de la lista que esté dentro de este Python (un venv de uv
            # trae pydantic_core), buscado en disco sin importarlo antes del sandbox.
            native = None
            for name in sorted(sandbox._NATIVE_ALLOWED):
                if name in sys.modules:  # ya cargado (p. ej. _asyncio en Windows): no prueba nada
                    continue
                for entry in sys.path:
                    entry = os.path.realpath(entry or ".")
                    if not any(entry == h or entry.startswith(h + os.sep) for h in homes):
                        continue
                    base = os.path.join(entry, *name.split("."))
                    if any(os.path.isfile(base + suffix) for suffix in importlib.machinery.EXTENSION_SUFFIXES):
                        native = native or name
            sandbox.install(write_roots=sorted({os.path.dirname(h) for h in homes}))
            try:
                importlib.import_module(native) if native else None
                print("nativo", "ok" if native else "ninguno")
            except Exception as err:
                print("nativo", type(err).__name__, err)
            for where in ("prefix", "base_prefix"):
                try:
                    open(os.path.join(getattr(sys, where), "intruso_bc.txt"), "w").close()
                    print(where, "permitido")
                except PermissionError as err:
                    print(where, "bloqueado" if "Bloqueado en recetas" in str(err) else f"sistema: {err}")
        ''')
        done = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT)], capture_output=True,
                              text=True, timeout=120, cwd=tempfile.gettempdir())
        for where in (sys.prefix, sys.base_prefix):
            Path(where, "intruso_bc.txt").unlink(missing_ok=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        verdicts = dict(line.split(" ", 1) for line in done.stdout.splitlines())
        native = verdicts.pop("nativo")
        self.assertEqual({where: verdicts[where] for where in homes}, {where: "bloqueado" for where in homes})
        if native == "ninguno":  # p. ej. uv run --with: los paquetes viven en la caché de uv
            self.skipTest("escrituras bloqueadas; ningún módulo nativo de la lista vive dentro de este Python")
        self.assertEqual(native, "ok")

    def test_rewriting_python_does_not_turn_the_sandbox_off(self):
        protected, writable = (Path(tempfile.mkdtemp(dir=_CACHE)) for _ in range(2))
        done = subprocess.run([sys.executable, "-I", "-c", self.HOSTILE, str(ROOT), str(protected),
                               str(writable)], cwd=writable, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        verdicts = dict(line.split(" ", 1) for line in done.stdout.splitlines())
        expected = {name: "bloqueado" for name in (
            "normcase", "realpath", "fspath", "fsdecode", "lstat", "fspath_path", "_socket",
            "idna", "getattr", "any", "host_allowed", "_under", "_norm", "eq", "par_falso")}
        expected.update(par="permitido", fspath_open="permitido", escapes="ninguno", ctypes="False")
        self.assertEqual(verdicts, expected)
        self.assertEqual(os.listdir(protected), [])

    def test_a_recipe_can_save_a_program_and_the_server_sees_it(self):
        server_cache = CatalogCache(directory=_CACHE, seed=[dict(r) for r in SEED], programas=[])
        code = ("import tempfile\n"
                "from bc_scraper.catalog_cache import CatalogCache, default_dir\n"
                "assert not default_dir().is_relative_to(tempfile.gettempdir())\n"
                "print(CatalogCache(seed=[], programas=[]).save_program('ZZZ7777', 'programa de receta'))\n")
        # La receta escribe el caché del usuario, que en una instalación real no está bajo la
        # temporal (donde ya puede escribir): otra temporal para que lo pruebe de verdad.
        other_tmp = tempfile.mkdtemp(prefix="bc-tmp-")
        self.addCleanup(shutil.rmtree, other_tmp, True)
        with mock.patch.object(mcp_server, "_cache_instance", server_cache), \
                mock.patch.dict(os.environ, {"TMPDIR": other_tmp, "TEMP": other_tmp, "TMP": other_tmp}):
            result = mcp_server.ejecutar_receta(codigo=code, segundos=60)
        self.assertEqual((result["codigo_salida"], result["salida"].strip()), (0, "True"), result)
        self.assertEqual(server_cache.program("ZZZ7777")["programa"], "programa de receta")

    def test_an_uncaught_error_shows_the_recipe_lines(self):
        out = recetas.run(code="def paso():\n    raise ValueError('falla aquí')\n\npaso()\n")
        self.assertIn("in paso", out["error"])
        self.assertIn("ValueError: falla aquí", out["error"])

    def test_recipe_only_gets_the_environment_it_needs(self):
        extra = {"GITHUB_TOKEN": "secreto", "AWS_SECRET_ACCESS_KEY": "secreto", "BC_COOKIES": "c=1",
                 "HTTPS_PROXY": "http://proxy:3128", "LC_ALL": "C.UTF-8"}
        with mock.patch.dict(os.environ, extra):
            out = recetas.run(code="import os, json; print(json.dumps(sorted(os.environ)))")
        names = {n.upper() for n in json.loads(out["salida"])}
        self.assertFalse({"GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY"} & names)
        self.assertLessEqual({"BC_COOKIES", "HTTPS_PROXY", "LC_ALL", "BC_CACHE_DIR"}, names)

    def test_a_recipe_that_replaces_its_folder_with_a_file_does_not_break_the_next(self):
        if os.name == "nt":  # Windows no deja borrar la carpeta actual: la cambia la prueba
            recetas.run(code="print(1)")
            folder = recetas.directory() / "salidas"
            shutil.rmtree(folder)
            folder.write_text("")
        else:
            code = ("import os, shutil\nhere = os.getcwd()\nshutil.rmtree(here)\n"
                    "open(here, 'w').close()\nprint('reemplazada', os.path.isfile(here))")
            self.assertEqual(recetas.run(code=code)["salida"].strip(), "reemplazada True")
        out = recetas.run(code="print('sigue')")
        self.assertEqual((out["codigo_salida"], out["salida"].strip()), (0, "sigue"))
        self.assertTrue(Path(out["carpeta"]).is_dir())

    @unittest.skipIf(os.name == "nt", "en Windows chmod solo cambia el atributo de solo lectura")
    def test_a_recipe_that_locks_its_folder_does_not_break_the_next(self):
        self.assertEqual(recetas.run(code="import os\nos.chmod(os.getcwd(), 0)\nprint('cerrada')")["salida"].strip(),
                         "cerrada")
        out = recetas.run(code="print('sigue')")
        self.assertEqual((out["codigo_salida"], out["salida"].strip()), (0, "sigue"))
        self.assertEqual(os.stat(out["carpeta"]).st_mode & 0o700, 0o700)

    def test_a_bad_call_leaves_no_loose_script_behind(self):
        before = set(recetas.directory().glob(".suelta-*"))
        with self.assertRaises(ValueError):
            recetas.run(code="print(1)", seconds="x")
        self.assertEqual(set(recetas.directory().glob(".suelta-*")), before)

    def test_a_failed_launch_or_move_leaves_no_loose_script_behind(self):
        before = set(recetas.directory().glob(".suelta-*"))
        with mock.patch.object(recetas.subprocess, "run", side_effect=OSError("sin procesos")):
            with self.assertRaises(OSError):
                recetas.run(code="print('lanzada')")
        self.assertIn("lanzada", (recetas.directory() / f"{recetas.SCRATCH}.py").read_text())
        with mock.patch.object(recetas.os, "replace", side_effect=OSError("ocupado")):
            self.assertEqual(recetas.run(code="print(2)")["salida"].strip(), "2")
        self.assertEqual(set(recetas.directory().glob(".suelta-*")), before)

    def test_a_recipe_that_runs_out_of_time_says_where_its_files_are(self):
        code = ("import sys, time\nopen('a_medias.txt', 'w').write('x')\nprint('empecé', flush=True)\n"
                "print('esperando la UC', file=sys.stderr, flush=True)\ntime.sleep(60)")
        out = recetas.run(code=code, seconds=3)
        self.assertIsNone(out["codigo_salida"])
        self.assertIn("empecé", out["salida"])
        self.assertIn("tiempo máximo de 3 s", out["error"])
        self.assertIn("esperando la UC", out["error"])  # lo que dice dónde se quedó pegada
        self.assertTrue((Path(out["carpeta"]) / "a_medias.txt").is_file())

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
        with self.assertRaises(ValueError):  # la usa el código suelto
            recetas.save("_ultima", "print(1)\n")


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

    def test_a_newer_download_keeps_the_running_copy(self):
        # Un servidor que corre la 0.N+1 descargada encuentra la 0.N+2: no puede borrar su propio código.
        v1, v2 = _bump(__version__, 1), _bump(__version__, 2)
        self.remote = {"version": v1, "zip": _zip(v1)}
        running = Path(updater.check(force=True) and updater.installed())
        other_tmp = self.dir / "codigo" / f".{v2}.999.{int(__import__('time').time())}"
        other_tmp.mkdir()  # otro servidor a medio descargar
        self.remote = {"version": v2, "zip": _zip(v2)}
        with mock.patch.object(updater, "running_copy", return_value=running):
            self.assertEqual(updater.check(force=True)["version_descargada"], v2)
        self.assertTrue((running / "bc_scraper" / "__init__.py").exists())
        self.assertTrue(other_tmp.exists())

    def test_copy_of_tells_a_download_from_the_installed_code(self):
        # El lanzador y el huevo BOND007 preguntan lo mismo: ¿este código es una copia descargada?
        copy = self.dir / "codigo" / "9.9.9"
        self.assertEqual(updater.copy_of(str(copy / "bc_scraper" / "mcp_server.py")), copy.resolve())
        self.assertIsNone(updater.copy_of(updater.__file__))  # el paquete instalado
        self.assertIsNone(updater.running_copy())

    def test_a_version_that_does_not_start_is_not_retried_every_start(self):
        newer = _bump(__version__, 1)
        self.remote = {"version": newer, "zip": _zip(newer, broken=True)}
        self.assertIn("error", updater.check(force=True))
        with mock.patch.object(updater, "_extract") as extract:
            updater.check()
        extract.assert_not_called()

    def test_a_copy_marked_broken_is_not_downloaded_again_every_day(self):
        newer = _bump(__version__, 1)
        self.remote = {"version": newer, "zip": _zip(newer)}
        updater.check(force=True)
        updater.mark_broken(self.dir / "codigo" / newer, "no arrancó")
        updater._stamp().unlink()  # pasó un día
        with mock.patch.object(updater, "_extract") as extract:
            updater.check()
        extract.assert_not_called()
        self.assertTrue(updater.broken_marker(self.dir / "codigo" / newer).exists())

    def test_the_previous_copy_survives_for_other_servers_sharing_the_cache(self):
        # Claude Desktop corre la 0.N+1 mientras Claude Code baja la 0.N+2.
        v1, v2 = _bump(__version__, 1), _bump(__version__, 2)
        self.remote = {"version": v1, "zip": _zip(v1)}
        updater.check(force=True)
        self.remote = {"version": v2, "zip": _zip(v2)}
        updater.check(force=True)
        self.assertTrue((self.dir / "codigo" / v1 / "bc_scraper" / "__init__.py").exists())

    def test_zip_entries_with_windows_paths_are_skipped(self):
        newer = _bump(__version__, 1)
        self.remote = {"version": newer, "zip": _zip(newer, extra=(
            "buscacursos-dl-main/bc_scraper/..\\..\\fuera.py", "buscacursos-dl-main/bc_scraper/C:/fuera.py"))}
        updater.check(force=True)
        self.assertEqual([p for p in self.dir.rglob("*") if "fuera" in p.name], [])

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
        self.assertTrue(updater.broken_marker(self.dir / "codigo" / bad).exists())

    def test_launcher_marks_a_copy_that_imports_but_crashes_at_start(self):
        newer = _bump(__version__, 1)
        self.remote = {"version": newer, "zip": _zip(newer)}
        updater.check(force=True)
        copy = self.dir / "codigo" / newer
        (copy / "bc_scraper" / "mcp_server.py").write_text(
            "def main(args):\n    raise RuntimeError('se cae')\n", encoding="utf-8")
        probe = ("import sys, types; from bc_scraper import launcher, updater\n"
                 "updater.code_dir = lambda: __import__('pathlib').Path(sys.argv[1])\n"
                 "launcher.threading = types.SimpleNamespace(\n"
                 "    Thread=lambda *a, **k: types.SimpleNamespace(start=lambda: None))\n"
                 "try:\n    launcher.main([])\nexcept RuntimeError:\n    print('cayó')\n")
        env = {k: v for k, v in os.environ.items() if k != "BC_AUTOUPDATE"}
        done = subprocess.run([sys.executable, "-c", probe, str(self.dir / "codigo")], cwd=ROOT, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.stdout.strip(), "cayó", done.stderr)
        self.assertTrue(updater.broken_marker(copy).exists())
        self.assertIsNone(updater.installed())

    def test_launcher_keeps_the_error_of_the_installed_server(self):
        # Sin copia descargada, si el servidor instalado se cae al partir sale su propio error y
        # no se marca nada (no hay copia que marcar).
        probe = ("import sys, types; from bc_scraper import launcher, updater, mcp_server\n"
                 "updater.code_dir = lambda: __import__('pathlib').Path(sys.argv[1])\n"
                 "def boom(args):\n    raise RuntimeError('se cae')\n"
                 "mcp_server.main = boom\n"
                 "launcher.threading = types.SimpleNamespace(\n"
                 "    Thread=lambda *a, **k: types.SimpleNamespace(start=lambda: None))\n"
                 "try:\n    launcher.main([])\nexcept Exception as err:\n"
                 "    print(type(err).__name__, err)\n")
        (self.dir / "codigo").mkdir()
        marker = updater.broken_marker(ROOT)  # donde caería la marca si lo tomara por una copia
        self.addCleanup(marker.unlink, missing_ok=True)
        env = {k: v for k, v in os.environ.items() if k != "BC_AUTOUPDATE"}
        done = subprocess.run([sys.executable, "-c", probe, str(self.dir / "codigo")], cwd=ROOT, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.stdout.strip(), "RuntimeError se cae", done.stderr)
        self.assertFalse(marker.exists())

    def test_running_copy_finds_a_real_downloaded_copy(self):
        # Sin mocks: el updater importado desde una copia en <caché>/codigo/<versión> la reconoce
        # (de eso dependen BOND007 y que la limpieza no borre la copia en uso).
        copy = self.dir / "cache" / "codigo" / "9.9.9"
        shutil.copytree(ROOT / "bc_scraper", copy / "bc_scraper",
                        ignore=shutil.ignore_patterns("__pycache__"))
        probe = ("import sys; sys.path.insert(0, sys.argv[1])\n"
                 "from bc_scraper import updater\nprint(updater.running_copy())\n")
        env = {**os.environ, "BC_CACHE_DIR": str(self.dir / "cache")}
        done = subprocess.run([sys.executable, "-c", probe, str(copy)], cwd=ROOT, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(done.stdout.strip()), copy.resolve())

    def test_copy_of_without_a_file_is_not_a_copy(self):
        self.assertIsNone(updater.copy_of(None))  # ModuleType.__file__ puede ser None

    def test_launcher_does_not_mark_a_copy_when_the_client_disconnects(self):
        from bc_scraper import launcher

        pipe = BrokenPipeError(32, "Broken pipe")
        self.assertTrue(launcher._client_gone(pipe))
        if sys.version_info >= (3, 11):
            self.assertTrue(launcher._client_gone(ExceptionGroup("x", [pipe, ConnectionResetError()])))
            self.assertFalse(launcher._client_gone(ExceptionGroup("x", [pipe, RuntimeError()])))
        self.assertTrue(launcher._client_gone(OSError(22, "Invalid argument")))  # Windows
        closed_pipe = OSError(0, "The pipe is being closed")
        closed_pipe.winerror = 232  # Windows, ERROR_NO_DATA
        self.assertTrue(launcher._client_gone(closed_pipe))
        closed = type("ClosedResourceError", (Exception,), {})()  # como lo levanta anyio
        self.assertTrue(launcher._client_gone(closed))
        self.assertFalse(launcher._client_gone(RuntimeError("se cae")))
        # Un archivo o permiso que falta al partir es de la copia, no del cliente.
        self.assertFalse(launcher._client_gone(FileNotFoundError(2, "No such file", "datos.json")))
        self.assertFalse(launcher._client_gone(PermissionError(13, "Permission denied")))

    def test_launcher_does_not_loop_when_it_cannot_mark_a_copy(self):
        bad = _bump(__version__, 1)
        self.remote = {"version": bad, "zip": _zip(bad)}
        updater.check(force=True)
        (self.dir / "codigo" / bad / "bc_scraper" / "mcp_server.py").write_text(
            "raise ImportError('rota')\n", encoding="utf-8")
        # Sin poder escribir la marca (carpeta de solo lectura, disco lleno), installed()
        # vuelve a dar la misma copia: no se prueba dos veces, se usa la instalada.
        probe = ("import sys; from bc_scraper import launcher, updater\n"
                 "updater.code_dir = lambda: __import__('pathlib').Path(sys.argv[1])\n"
                 "updater.mark_broken = lambda *a: None\n"
                 "server = launcher._load_server(True)\n"
                 "print(sys.modules['bc_scraper'].__version__)\n")
        done = subprocess.run([sys.executable, "-c", probe, str(self.dir / "codigo")], cwd=ROOT,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, __version__), done.stderr)

    def test_a_copy_broken_for_another_python_is_still_used_by_this_one(self):
        newer = _bump(__version__, 1)
        self.remote = {"version": newer, "zip": _zip(newer)}
        updater.check(force=True)
        copy = self.dir / "codigo" / newer
        with mock.patch.object(updater.sys, "executable", "/otro/python"):
            updater.mark_broken(copy, "no arranca con otras dependencias")
            self.assertIsNone(updater.installed())
        self.assertEqual(updater.installed(), copy)


class DescargarCatalogoTest(unittest.TestCase):
    def setUp(self):
        import gzip
        import importlib.util
        spec = importlib.util.spec_from_file_location("descargar_catalogo", ROOT / "scripts" / "descargar_catalogo.py")
        self.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.script)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ramos = self.tmp / "ramos"
        seed = self.tmp / "seed.jsonl.gz"
        with gzip.open(seed, "wt", encoding="utf-8") as out:
            for sigla in ("IIC2233", "UC_0001", "UC_0002"):
                out.write(json.dumps({"sigla": sigla}) + "\n")
        self.found = {"I": [{"sigla": "IIC2233"}]}
        # "_" es comodín en Catálogo UC: cada búsqueda trae también una sigla parecida.
        self.catalog = {s: [self._course(s.replace("_", "X")), self._course(s)] for s in ("UC_0001", "UC_0002")}
        self.search = mock.Mock(side_effect=lambda cfg, sigla: self.catalog[sigla])
        for name, value in (("SEED", seed), ("discover", lambda cfg, ch: self.found.get(ch, [])),
                            ("catalogo_search", self.search)):
            patch = mock.patch.object(self.script, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def _course(sigla):
        return {"initials": sigla, "name": "Voces", "credits": 10, "school": "AU", "level": "PR",
                "relevance": "Vigente", "english_name": f"VOICES {sigla}"}

    def _searched(self):
        return [call.args[1] for call in self.search.call_args_list]

    def test_siglas_with_underscore_from_the_seed_are_fetched_one_by_one(self):
        self.assertEqual(self.script.download_ramos(self.ramos), ["IIC2233", "UC_0001", "UC_0002"])
        self.assertEqual(self._searched(), ["UC_0001", "UC_0002"])
        self.assertEqual([r["nombre_ingles"] for r in self.script._jsonl(self.ramos / "_.jsonl")],
                         ["VOICES UC_0001", "VOICES UC_0002"])
        # Una segunda vuelta sigue donde quedó: no vuelve a buscar.
        self.assertEqual(self.script.download_ramos(self.ramos), ["IIC2233", "UC_0001", "UC_0002"])
        self.assertEqual(self.search.call_count, 2)

    def test_siglas_with_underscore_already_found_by_prefix_are_not_searched(self):
        self.found["U"] = [{"sigla": "UC_0001"}]
        self.assertEqual(self.script.download_ramos(self.ramos), ["IIC2233", "UC_0001", "UC_0002"])
        self.assertEqual(self._searched(), ["UC_0002"])

    def test_a_missing_sigla_with_underscore_stops_the_download_and_is_retried(self):
        full, self.catalog["UC_0001"] = self.catalog["UC_0001"], []  # la UC dice que no hay resultados
        with self.assertRaises(SystemExit) as stop:
            self.script.download_ramos(self.ramos)
        self.assertIn("no devolvió UC_0001:", str(stop.exception))
        self.assertFalse((self.ramos / "_.jsonl").exists())
        self.catalog["UC_0001"] = full
        self.assertEqual(self.script.download_ramos(self.ramos), ["IIC2233", "UC_0001", "UC_0002"])

    def test_a_retired_sigla_with_underscore_can_be_skipped_as_the_error_says(self):
        self.catalog["UC_0001"] = []
        with self.assertRaises(SystemExit) as stop:
            self.script.download_ramos(self.ramos)
        self.assertIn("renombra", str(stop.exception))
        self.assertIn("datos antiguos de siglascatalogo.stdout.txt", str(stop.exception))
        (self.ramos / "_.tmp").rename(self.ramos / "_.jsonl")
        self.assertEqual(self.script.download_ramos(self.ramos), ["IIC2233", "UC_0002"])

    def test_a_bad_page_does_not_mark_a_letter_as_done(self):
        from bc_scraper.actions import refresh_catalogo
        from bc_scraper.scraper import search_catalogo
        cut = _CATALOGO_PAGE[:_CATALOGO_PAGE.index("MAT1610")]
        pages = {"I": _CATALOGO_PAGE, "M": cut}  # la UC responde cortado a la M
        with mock.patch.object(self.script, "discover", refresh_catalogo.discover), \
                mock.patch.object(search_catalogo, "sleep"), \
                mock.patch.object(search_catalogo, "post_text",
                                  lambda cfg, url, params: pages.get(params["sigla"], _CATALOGO_EMPTY)):
            with self.assertRaisesRegex(Exception, "no es una lista de ramos"):
                self.script.download_ramos(self.ramos)
            self.assertTrue((self.ramos / "I.jsonl").exists())
            self.assertFalse((self.ramos / "M.jsonl").exists())
            pages["M"] = pages["I"]
            self.assertEqual(self.script.download_ramos(self.ramos), ["IIC2233", "MAT1610", "UC_0001", "UC_0002"])

    def test_a_bad_page_does_not_mark_the_siglas_with_underscore_as_done(self):
        from bc_scraper.scraper import search_catalogo
        with mock.patch.object(self.script, "catalogo_search", search_catalogo.catalogo_search), \
                mock.patch.object(search_catalogo, "sleep"), \
                mock.patch.object(search_catalogo, "post_text", return_value=_ERROR_PAGE), \
                self.assertRaisesRegex(Exception, "no es una lista de ramos completa.*'UC_0001'"):
            self.script.download_ramos(self.ramos)
        self.assertFalse((self.ramos / "_.jsonl").exists())

    def test_when_it_stops_it_says_what_to_do(self):
        with mock.patch.object(self.script, "discover", side_effect=ValueError("página cortada")), \
                mock.patch.object(sys, "argv", ["descargar_catalogo.py", str(self.tmp), "--solo-ramos"]), \
                self.assertRaises(SystemExit) as stop:
            self.script.main()
        self.assertRegex(str(stop.exception), "^ValueError: página cortada.*vuelve a correrlo")


if __name__ == "__main__":
    unittest.main()
