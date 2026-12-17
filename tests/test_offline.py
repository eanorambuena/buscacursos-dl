"""Pruebas sin red de las piezas compartidas por la CLI y el servidor MCP.

    python -m unittest discover tests
"""

import unittest
from unittest import mock

from bc_scraper import mcp_server
from bc_scraper.actions import collect
from bc_scraper.actions.collect import CollectCourses, build_course, build_section
from bc_scraper.actions.schedule import process_schedule
from bc_scraper.scraper import request, search, search_catalogo
from bc_scraper.scraper.request import BotChallengeError
from mcp.server.mcpserver.exceptions import ToolError

RAW_SECTION = {
    "nrc": "10026", "initials": "IIC1103", "section": 1, "name": "Introducción a la Programación",
    "credits": 10, "school": "Ingeniería", "area": "", "category": "", "format": "Presencial",
    "campus": "San Joaquín", "teachers": "Ricardo Urvina", "is_english": False,
    "is_removable": False, "is_special": False, "total_quota": 140, "available_quota": 140,
    "schedule": "\nROW: L-W:1,2<>CLAS<>(Por Asignar)<>\nROW: V:4<>LAB<>B12<><>",
}


class ScheduleTest(unittest.TestCase):
    def test_expands_days_and_modules(self):
        self.assertEqual(process_schedule(RAW_SECTION["schedule"]), {
            "l1": ["CLAS", "(Por Asignar)"], "l2": ["CLAS", "(Por Asignar)"],
            "w1": ["CLAS", "(Por Asignar)"], "w2": ["CLAS", "(Por Asignar)"],
            "v4": ["LAB", "B12"],
        })


class BuildersTest(unittest.TestCase):
    def test_course_has_cli_schema(self):
        course = build_course(RAW_SECTION, "programa", ("IIC1102", "No tiene", "No tiene", "No tiene"))
        self.assertEqual(course["req"], "IIC1102")
        self.assertEqual(course["program"], "programa")
        self.assertEqual(course["sections"], {})

    def test_section_parses_schedule(self):
        section = build_section(RAW_SECTION, {"Libres": 3})
        self.assertEqual(section["quota"], {"Libres": 3})
        self.assertEqual(section["schedule"]["v4"], ["LAB", "B12"])


class PeriodsTest(unittest.TestCase):
    def test_parses_selector(self):
        html = ('<option value="2026-3" selected>2026 TAV</option>'
                '<option value="2026-2" >2026 Segundo Semestre</option>')
        with mock.patch.object(search, "get_text", return_value=html):
            self.assertEqual(search.bc_periods({}), [
                {"periodo": "2026-3", "nombre": "2026 TAV", "actual": True},
                {"periodo": "2026-2", "nombre": "2026 Segundo Semestre", "actual": False},
            ])


class BotChallengeTest(unittest.TestCase):
    def test_challenge_is_raised_without_retry_or_cache(self):
        fetch = mock.Mock(return_value="<title>Verificación de Seguridad</title>")
        with self.assertRaises(request.BotChallengeError):
            request.get_text_raw({}, "https://x", "k-challenge", fetch)
        fetch.assert_called_once()
        self.assertNotIn("k-challenge", request.cache)

    def test_retries_are_configurable(self):
        fetch = mock.Mock(side_effect=OSError("red caída"))
        with mock.patch.object(request, "sleep"), self.assertRaises(Exception):
            request.get_text_raw({"tries": 2, "disable-cache": True}, "https://x", "k", fetch)
        self.assertEqual(fetch.call_count, 2)

    def test_cached_challenge_pages_are_refetched(self):
        request.cache["k-old"] = "<title>Verificación de Seguridad</title>"
        fetch = mock.Mock(return_value="datos")
        self.assertEqual(request.get_text_raw({}, "https://x", "k-old", fetch), "datos")

    def test_short_response_retry_skips_cache(self):
        request.cache["k-short"] = "corta"
        fetch = mock.Mock(return_value="fresca")
        self.assertEqual(request.get_text_raw({"refresh": True}, "https://x", "k-short", fetch), "fresca")
        self.assertEqual(request.cache["k-short"], "fresca")

    def test_server_errors_are_retried_and_not_cached(self):
        fetch = mock.Mock(side_effect=[request.ServerError("502"), "ok"])
        with mock.patch.object(request, "sleep"):
            self.assertEqual(request.get_text_raw({"tries": 2}, "https://x", "k-5xx", fetch), "ok")
        self.assertEqual(request.cache["k-5xx"], "ok")

    def test_timeout_comes_from_cfg(self):
        resp = mock.Mock(status_code=200, text="ok")
        with mock.patch.object(request.requests, "get", return_value=resp) as get:
            request.get_text({"timeout": 7, "disable-cache": True}, "https://x")
        self.assertEqual(get.call_args.kwargs["timeout"], 7)


class CliChallengeTest(unittest.TestCase):
    """La CLI conserva su comportamiento previo cuando la UC pide la verificación anti-bots."""

    def test_quota_challenge_keeps_section_without_quota(self):
        collector = CollectCourses()
        with mock.patch.object(collect, "banner_quota", side_effect=BotChallengeError("x")), \
                mock.patch("builtins.print"):
            collector.process_courses({"fetch-quota": True}, [RAW_SECTION], "2026-1")
        self.assertEqual(collector.courses["IIC1103"]["sections"]["1"]["quota"], {})

    def test_search_challenge_counts_as_no_results(self):
        with mock.patch.object(collect, "bc_search", side_effect=BotChallengeError("x")):
            self.assertEqual(collect.search_or_empty({}, "IIC", "2026-1"), [])


class McpServerTest(unittest.TestCase):
    def test_failure_log_does_not_leak_cookies(self):
        def boom(cfg, sigla):
            raise OSError("red caída")
        with self.assertLogs("scraper", "ERROR") as logs, self.assertRaises(ToolError):
            mcp_server._scrape(boom, {"cookies": "SECRETO=1"}, "IIC2233")
        self.assertNotIn("SECRETO", "\n".join(logs.output))
        self.assertIn("IIC2233", "\n".join(logs.output))

    def test_rejects_blank_or_malformed_codes(self):
        for call in (lambda: mcp_server.obtener_requisitos(" "),
                     lambda: mcp_server.obtener_programa("IIC2233&x=1"),
                     lambda: mcp_server.obtener_vacantes(""),
                     lambda: mcp_server.buscar_secciones(nrc="12a"),
                     lambda: mcp_server.buscar_en_catalogo()):
            with self.assertRaises(ToolError):
                call()

    def test_buscar_secciones_groups_and_truncates(self):
        second = {**RAW_SECTION, "nrc": "10027", "section": 2}
        with mock.patch.object(mcp_server, "bc_search", return_value=[RAW_SECTION, second]):
            result = mcp_server.buscar_secciones(sigla="iic1103", periodo="2026-1", limite=1)
        self.assertEqual(result["total_secciones"], 2)
        self.assertTrue(result["truncado"])
        section = result["cursos"]["IIC1103"]["sections"]["1"]
        self.assertEqual(section["available_quota"], 140)
        self.assertNotIn("quota", section)
        self.assertNotIn("req", result["cursos"]["IIC1103"])

    def test_catalog_search_by_name(self):
        with mock.patch.object(search_catalogo, "post_text", return_value="x" * 1000) as post:
            mcp_server.buscar_en_catalogo(nombre="programación")
        self.assertEqual(post.call_args.args[2]["nom_curso"], "programación")
        self.assertEqual(post.call_args.args[2]["sigla"], "")

    def test_catalog_search_is_bounded(self):
        rows = [{"initials": f"IIC{i:04}"} for i in range(300)]
        with mock.patch.object(mcp_server, "catalogo_search", return_value=rows):
            result = mcp_server.buscar_en_catalogo(sigla="IIC", limite=500)
        self.assertEqual((result["total"], len(result["ramos"]), result["truncado"]), (300, 200, True))

    def test_missing_program_is_an_error(self):
        with mock.patch.object(mcp_server, "get_program", return_value="Programa de curso no disponible"), \
                self.assertRaises(ToolError):
            mcp_server.obtener_programa("ZZZ9999")

    def test_sigla_and_nrc_together_is_an_error(self):
        with self.assertRaises(ToolError):
            mcp_server.buscar_secciones(sigla="IIC2233", nrc="10026", periodo="2026-1")

    def test_catalog_requests_carry_no_buscacursos_cookies(self):
        self.assertNotIn("cookies", mcp_server._CATALOG)


if __name__ == "__main__":
    unittest.main()
