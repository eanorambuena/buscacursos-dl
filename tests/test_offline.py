"""Pruebas sin red de las piezas compartidas por la CLI y el servidor MCP.

    python -m unittest discover tests
"""

import asyncio
import atexit
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

# Ninguna prueba toca el caché real del usuario.
if "BC_CACHE_DIR" not in os.environ:
    os.environ["BC_CACHE_DIR"] = tempfile.mkdtemp(prefix="bc-test-")
    atexit.register(shutil.rmtree, os.environ["BC_CACHE_DIR"], True)

from bc_scraper import historic, mcp_server  # noqa: E402
from bc_scraper.actions.collect import CollectCourses, build_course, build_section  # noqa: E402
from bc_scraper.actions.schedule import process_schedule  # noqa: E402
from bc_scraper.scraper import request, search, search_catalogo  # noqa: E402
from bc_scraper.scraper.request import BotChallengeError, CutPageError  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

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


CHALLENGE = "<title>Verificación de Seguridad</title>"


class TeacherNameTest(unittest.TestCase):
    def test_placeholders_are_not_reordered_even_next_to_a_name(self):
        self.assertEqual(search.name_first("Dirección Docente,Zaviezo Tania"),
                         "Dirección Docente,Tania Zaviezo")
        self.assertEqual(search.name_first("Por Fijar"), "Por Fijar")
        self.assertEqual(search.name_first("(Sin Profesores)"), "(Sin Profesores)")


class BotChallengeTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(request.cache, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_challenge_is_raised_without_retry_or_cache(self):
        fetch = mock.Mock(return_value=CHALLENGE)
        with self.assertRaises(request.BotChallengeError):
            request.get_text_raw({"raise-on-challenge": True}, "https://x", "k-challenge", fetch)
        fetch.assert_called_once()
        self.assertNotIn("k-challenge", request.cache)

    def test_cli_gets_challenge_page_as_before_but_uncached(self):
        fetch = mock.Mock(return_value=CHALLENGE)
        self.assertEqual(request.get_text_raw({}, "https://x", "k-cli", fetch), CHALLENGE)
        fetch.assert_called_once()
        self.assertNotIn("k-cli", request.cache)

    def test_client_error_pages_are_returned_but_not_cached(self):
        fetch = mock.Mock(side_effect=request.ClientErrorPage(429, "lento"))
        self.assertEqual(request.get_text_raw({}, "https://x", "k-4xx", fetch), "lento")
        fetch.assert_called_once()
        self.assertNotIn("k-4xx", request.cache)

    def test_challenge_sent_with_an_error_status_is_still_recognised(self):
        fetch = mock.Mock(side_effect=request.ClientErrorPage(403, CHALLENGE))
        cfg = {"raise-on-client-error": True, "raise-on-challenge": True, "disable-cache": True}
        with mock.patch.object(request, "sleep"), self.assertRaises(request.BotChallengeError):
            request.get_text_raw(cfg, "https://x", "k-403", fetch)
        fetch.assert_called_once()

    def test_retries_are_configurable(self):
        fetch = mock.Mock(side_effect=OSError("red caída"))
        with mock.patch.object(request, "sleep"), self.assertRaises(Exception):
            request.get_text_raw({"tries": 2, "disable-cache": True}, "https://x", "k", fetch)
        self.assertEqual(fetch.call_count, 2)

    def test_cached_challenge_pages_are_refetched(self):
        request.cache["k-old"] = CHALLENGE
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

    def test_post_timeout_comes_from_cfg(self):
        resp = mock.Mock(status_code=200, text="ok")
        with mock.patch.object(request.requests, "post", return_value=resp) as post:
            request.post_text({"timeout": 9, "disable-cache": True}, "https://x", {"a": "b"})
        self.assertEqual(post.call_args.kwargs["timeout"], 9)

    def test_real_5xx_response_is_retried(self):
        responses = [mock.Mock(status_code=503, text="caída"), mock.Mock(status_code=200, text="ok")]
        with mock.patch.object(request.requests, "get", side_effect=responses) as get, \
                mock.patch.object(request, "sleep"):
            self.assertEqual(request.get_text({"tries": 2}, "https://x/5xx"), "ok")
        self.assertEqual(get.call_count, 2)


class CliChallengeTest(unittest.TestCase):
    """La CLI conserva su comportamiento previo cuando la UC pide la verificación anti-bots."""

    def test_quota_challenge_keeps_section_without_quota(self):
        collector = CollectCourses()
        page = mock.Mock(status_code=403, text=CHALLENGE)
        with mock.patch.object(request.requests, "get", return_value=page), \
                mock.patch.dict(request.cache, clear=True), mock.patch("builtins.print"), \
                mock.patch("bc_scraper.scraper.banner.sleep"):
            collector.process_courses({"fetch-quota": True}, [RAW_SECTION], "2026-1")
        self.assertEqual(collector.courses["IIC1103"]["sections"]["1"]["quota"], {})


class McpServerTest(unittest.TestCase):
    def test_bond007_easter_egg_answers_without_asking_the_uc(self):
        # Huevo de pascua para comprobar a simple vista que llegó una versión nueva.
        calls = (lambda: mcp_server.obtener_requisitos("bond007"),
                 lambda: mcp_server.obtener_programa("BOND007"),
                 lambda: mcp_server.buscar_en_catalogo(sigla="BOND007"),
                 lambda: mcp_server.buscar_secciones(sigla=" Bond007 "))
        with mock.patch.object(request.requests, "get") as get, mock.patch.object(request.requests, "post") as post:
            for call in calls:
                answer = call()
                self.assertEqual(answer["sigla"], "BOND007")
                self.assertIn("I'm Bond, James Bond", answer["mensaje"])
                self.assertIn(mcp_server.__version__, answer["mensaje"])
        get.assert_not_called()
        post.assert_not_called()

    def test_bond007_says_where_the_running_code_came_from(self):
        # Solo dice que la actualización automática funcionó si corre la copia que bajó el actualizador.
        from pathlib import Path
        with mock.patch.object(mcp_server.updater, "running_copy", return_value=Path("/c/codigo/0.3.2")):
            self.assertIn("llegó con la actualización automática", mcp_server.obtener_requisitos("BOND007")["mensaje"])
        with mock.patch.object(mcp_server.updater, "running_copy", return_value=None):
            msg = mcp_server.obtener_requisitos("BOND007")["mensaje"]
        self.assertIn("vino instalado", msg)
        self.assertNotIn("llegó con", msg)

    def test_bond007_does_not_hide_real_siglas(self):
        # Solo la sigla exacta: un prefijo o una sigla más larga se buscan como siempre.
        for sigla in ("BOND", "BOND00", "BOND0071", "IIC2233"):
            self.assertIsNone(mcp_server._bond(sigla), sigla)
        with self.assertRaises(ToolError):  # un NRC es numérico: BOND007 no pasa la validación
            mcp_server.buscar_secciones(nrc="BOND007")

    def test_bond007_still_validates_the_other_arguments(self):
        for call in (lambda: mcp_server.buscar_secciones(sigla="BOND007", periodo="basura"),
                     lambda: mcp_server.buscar_en_catalogo(sigla="BOND007", nombre="x" * 300)):
            with self.assertRaises(ToolError):
                call()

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

    def test_accepts_siglas_with_underscore(self):
        # UC_0001 (Voces. Diálogo Ciudadano y Bien Común) existe en Buscacursos y Catálogo UC.
        voces = {**RAW_SECTION, "initials": "UC_0001", "name": "Voces. Diálogo Ciudadano y Bien Común"}
        with mock.patch.object(mcp_server, "bc_search", return_value=[voces]) as bc:
            result = mcp_server.buscar_secciones(sigla="uc_0001", periodo="2027-2")
        self.assertEqual(bc.call_args.args[1], "UC_0001")
        self.assertIn("UC_0001", result["cursos"])
        for sigla in ("UC_0001", "UC_", "UC_00"):
            self.assertEqual(mcp_server._code(sigla, "sigla", mcp_server._SIGLA, "x"), sigla)

    def test_underscore_does_not_open_the_sigla_to_other_characters(self):
        for sigla in ("_", "_UC0001", "UC-0001", "UC_0001&x=1", "UC 0001", "UC_00012345"):
            with self.subTest(sigla=sigla), self.assertRaises(ToolError):
                mcp_server._code(sigla, "sigla", mcp_server._SIGLA, "x")

    def test_buscar_secciones_groups_and_truncates(self):
        second = {**RAW_SECTION, "nrc": "10027", "section": 2}
        with mock.patch.object(mcp_server, "bc_search", return_value=[RAW_SECTION, second]):
            result = mcp_server.buscar_secciones(sigla="iic1103", periodo="2027-2", limite=1)
        self.assertEqual(result["total_secciones"], 2)
        self.assertTrue(result["truncado"])
        section = result["cursos"]["IIC1103"]["sections"]["1"]
        self.assertEqual(section["available_quota"], 140)
        self.assertNotIn("quota", section)
        self.assertNotIn("req", result["cursos"]["IIC1103"])

    def test_catalog_search_by_name(self):
        page = "<html>No hubo resultados en la busqueda" + " " * 1000 + "</html>"
        with mock.patch.object(search_catalogo, "post_text", return_value=page) as post:
            self.assertEqual(mcp_server.buscar_en_catalogo(nombre="programación")["total"], 0)
        self.assertEqual(post.call_args.args[2]["nom_curso"], "programación")
        self.assertEqual(post.call_args.args[2]["sigla"], "")

    def test_a_cut_buscacursos_page_is_not_a_course_without_sections(self):
        with mock.patch.object(search, "sleep"), mock.patch.object(search, "get_text", return_value="corta"):
            self.assertEqual(search.bc_search({}, "IIC2233", "2027-2"), [])  # la CLI, como siempre
            with mock.patch.object(mcp_server, "bc_periods",
                                   return_value=[{"periodo": "2027-2", "nombre": "2027-2", "actual": True}]), \
                    self.assertRaisesRegex(ToolError, "página cortada"):
                mcp_server.buscar_secciones(sigla="IIC2233", periodo="2027-2")

    def test_a_buscacursos_page_that_arrives_whole_the_second_time_is_used(self):
        whole = "<html>" + " " * 1000 + "</html>"
        with mock.patch.object(search, "sleep"), \
                mock.patch.object(search, "get_text", side_effect=["corta", whole]) as get:
            self.assertEqual(search.bc_search({"raise-on-bad-page": True}, "IIC2233", "2027-2"), [])
        self.assertEqual(get.call_count, 2)

    def test_a_cut_page_of_a_retired_period_lists_the_valid_ones(self):
        now = [{"periodo": "2026-3", "nombre": "2026 TAV", "actual": True}]
        for periods, said in ((now, "ya no ofrece el periodo 2024-2.*2026-3"), ([], "página cortada")):
            with mock.patch.object(search, "sleep"), mock.patch.object(search, "get_text", return_value="corta"), \
                    mock.patch.object(mcp_server, "bc_periods", return_value=periods), \
                    self.assertRaisesRegex(ToolError, said):
                mcp_server.buscar_secciones(sigla="IIC2233", periodo="2024-2")
        with mock.patch.object(search, "get_text", side_effect=ValueError("otra falla")), \
                mock.patch.object(mcp_server, "bc_periods") as periods, self.assertRaisesRegex(ToolError, "otra falla"):
            mcp_server.buscar_secciones(sigla="IIC2233", periodo="2024-2")
        periods.assert_not_called()  # otra falla no es señal de un periodo antiguo

    def test_catalog_search_is_bounded(self):
        rows = [{"initials": f"IIC{i:04}", "name": "Ramo", "credits": 10, "school": "Ingeniería",
                 "level": "Pregrado", "relevance": "Vigente"} for i in range(300)]
        with mock.patch.object(mcp_server, "catalogo_search", return_value=rows):
            result = mcp_server.buscar_en_catalogo(sigla="IIC", limite=500)
        self.assertEqual((result["total"], len(result["ramos"]), result["truncado"]), (300, 200, True))

    def test_missing_program_is_an_error(self):
        with mock.patch.object(mcp_server, "get_program", return_value="Programa de curso no disponible"), \
                self.assertRaises(ToolError):
            mcp_server.obtener_programa("ZZZ9999")

    def test_sigla_and_nrc_together_is_an_error(self):
        with self.assertRaises(ToolError):
            mcp_server.buscar_secciones(sigla="IIC2233", nrc="10026", periodo="2027-2")

    def test_catalog_requests_carry_no_buscacursos_cookies(self):
        self.assertNotIn("cookies", mcp_server._CATALOG)

    def test_mcp_raises_on_challenge(self):
        self.assertTrue(mcp_server._CATALOG["raise-on-challenge"])
        self.assertTrue(mcp_server._LIVE["raise-on-challenge"])

    def _blocked_buscacursos(self, call, **patches):
        """Error de una herramienta cuando Buscacursos responde con su verificación anti-bots.

        La página llega por `requests`, así que el error es el que arman `request.get_text` y
        los scrapers de verdad, con las URLs que consultan.
        Sin cookies, aunque quien corre las pruebas tenga BC_COOKIES en su entorno.
        """
        page = mock.Mock(status_code=403, text=CHALLENGE)
        with mock.patch.object(request.requests, "get", return_value=page), \
                mock.patch.object(request.requests, "post", return_value=page), \
                mock.patch.dict(mcp_server._LIVE, {"cookies": None}), \
                mock.patch.multiple(mcp_server, **patches) if patches else mock.patch.dict({}), \
                self.assertRaises(ToolError) as ctx:
            call()
        return str(ctx.exception)

    def test_challenge_sends_claude_to_the_browser_not_to_cookies(self):
        # Quien no es técnico no sabe copiar cookies: Claude abre la página en el navegador del
        # usuario (Claude in Chrome o el navegador integrado), que sí pasa la verificación.
        msg = self._blocked_buscacursos(mcp_server.listar_periodos)
        self.assertIn("verificación anti-bots", msg)  # scripts/mcp-smoke.sh la reconoce así
        self.assertIn("Claude in Chrome", msg)
        self.assertIn("navegador integrado", msg)
        self.assertIn("https://buscacursos.uc.cl/", msg)
        self.assertNotIn("cookie", msg.lower())

    def test_challenge_says_the_server_stays_blocked(self):
        # Pasar la verificación en el navegador no desbloquea al servidor (no tiene esas cookies):
        # Claude no debe reintentar esa consulta, sino leerla en el navegador.
        msg = self._blocked_buscacursos(mcp_server.listar_periodos)
        self.assertIn("Esta consulta seguirá bloqueada aunque el usuario pase la verificación: "
                      "no la reintentes", msg)
        self.assertIn("pídele al usuario que la complete en esa pestaña", msg)
        self.assertIn("los periodos del selector de semestre", msg)
        self.assertIn("te copie", msg)  # sin navegador: qué hace el usuario con el enlace

    def test_challenge_does_not_give_up_on_the_other_tools(self):
        # A menudo la UC bloquea solo las vacantes (docs/MCP.md): un bloqueo no debe hacer que
        # Claude deje de usar las otras herramientas de Buscacursos en toda la conversación.
        msg = self._blocked_buscacursos(lambda: mcp_server.obtener_vacantes(nrc="10026", periodo="2027-2"))
        self.assertNotIn("en esta conversación", msg)
        self.assertIn("Las otras herramientas de Buscacursos pueden seguir funcionando", msg)

    def test_challenge_on_sections_gives_the_exact_page(self):
        msg = self._blocked_buscacursos(lambda: mcp_server.buscar_secciones(sigla="iic2233", periodo="2027-2"))
        self.assertIn("https://buscacursos.uc.cl/?cxml_semestre=2027-2&cxml_sigla=IIC2233", msg)
        self.assertIn("las secciones de la sigla IIC2233", msg)
        self.assertNotIn("cookie", msg.lower())
        msg = self._blocked_buscacursos(lambda: mcp_server.buscar_secciones(nrc="10026", periodo="2027-2"))
        self.assertIn("https://buscacursos.uc.cl/?cxml_semestre=2027-2&cxml_nrc=10026", msg)
        self.assertIn("las secciones del NRC 10026", msg)
        self.assertNotIn("cookie", msg.lower())

    def test_challenge_without_period_says_what_to_search(self):
        # Sin periodo no se puede armar la URL de la búsqueda: se abre el buscador y se busca ahí.
        msg = self._blocked_buscacursos(lambda: mcp_server.buscar_secciones(sigla="IIC2233"))
        self.assertIn("Abre https://buscacursos.uc.cl/ ", msg)
        self.assertIn("las secciones de la sigla IIC2233", msg)
        self.assertIn("semestre actual", msg)
        self.assertNotIn("cookie", msg.lower())
        msg = self._blocked_buscacursos(lambda: mcp_server.obtener_vacantes(nrc="10026"))
        self.assertIn("Abre https://buscacursos.uc.cl/ ", msg)
        self.assertIn("las vacantes del NRC 10026: búscalo en el semestre actual y abre sus vacantes", msg)

    def test_challenge_after_the_period_lookup_uses_the_resolved_period(self):
        # Lo más común sin periodo: la consulta de periodos responde y después se bloquea la
        # búsqueda o las vacantes. La página a abrir lleva el periodo que se resolvió.
        periods = mock.Mock(return_value=[{"periodo": "2026-2", "nombre": "x", "actual": True}])
        msg = self._blocked_buscacursos(lambda: mcp_server.buscar_secciones(sigla="ZZZ9999"), bc_periods=periods)
        self.assertIn("https://buscacursos.uc.cl/?cxml_semestre=2026-2&cxml_sigla=ZZZ9999", msg)
        self.assertNotIn("None", msg)
        msg = self._blocked_buscacursos(lambda: mcp_server.obtener_vacantes(nrc="10026"), bc_periods=periods)
        self.assertIn("https://buscacursos.uc.cl/informacionVacReserva.ajax.php?nrc=10026&termcode=2026-2", msg)
        self.assertIn("https://buscacursos.uc.cl/?cxml_semestre=2026-2&cxml_nrc=10026", msg)
        self.assertNotIn("semestre actual", msg)
        self.assertNotIn("None", msg)

    def test_challenge_after_empty_search_says_what_to_read(self):
        # La búsqueda no trajo secciones y la consulta de periodos que sigue es la bloqueada.
        msg = self._blocked_buscacursos(lambda: mcp_server.buscar_secciones(sigla="IIC2233", periodo="2027-2"),
                                        bc_search=mock.Mock(return_value=[]))
        self.assertIn("https://buscacursos.uc.cl/?cxml_semestre=2027-2&cxml_sigla=IIC2233", msg)
        self.assertIn("lee ahí si hay secciones de la sigla IIC2233 en 2027-2 y, si no, en qué periodos "
                      "(selector de semestre)", msg)
        self.assertNotIn("lee ahí los datos", msg)

    def test_challenge_on_quota_falls_back_to_the_nrc_search(self):
        # El fragmento AJAX de vacantes abierto solo puede verse vacío: se da también la búsqueda.
        msg = self._blocked_buscacursos(lambda: mcp_server.obtener_vacantes(nrc="10026", periodo="2027-2"))
        self.assertIn("si sale vacía, abre https://buscacursos.uc.cl/?cxml_semestre=2027-2&cxml_nrc=10026 "
                      "y mira ahí el detalle de vacantes por escuela del NRC", msg)
        self.assertNotIn("y abre ahí", msg)

    def test_challenge_gives_the_user_the_page_a_person_can_read(self):
        # Sin navegador, el usuario recibe la búsqueda del NRC, no el fragmento AJAX de vacantes.
        msg = self._blocked_buscacursos(lambda: mcp_server.obtener_vacantes(nrc="10026", periodo="2027-2"))
        self.assertIn("Si no tienes navegador, dale https://buscacursos.uc.cl/?cxml_semestre=2027-2&cxml_nrc=10026 "
                      "al usuario", msg)
        # Sin navegador, la persona también necesita saber qué buscar en esa página.
        self.assertIn("explícale qué buscar ahí (lo mismo que leerías tú)", msg)
        msg = self._blocked_buscacursos(lambda: mcp_server.buscar_secciones(sigla="IIC2233", periodo="2027-2"))
        self.assertIn("Si no tienes navegador, dale https://buscacursos.uc.cl/?cxml_semestre=2027-2&cxml_sigla=IIC2233 "
                      "al usuario", msg)

    def test_blank_or_unfilled_cookies_count_as_none(self):
        # Una opción vacía puede llegar como espacios o como el marcador sin reemplazar.
        for raw in (None, "", "   ", "${user_config.bc_cookies}"):
            self.assertIsNone(mcp_server._cookies(raw), raw)
        self.assertEqual(mcp_server._cookies(" cf_clearance=1 "), "cf_clearance=1")

    def test_live_config_reads_bc_cookies_through_the_normalizer(self):
        # _LIVE se arma al importar: una opción sin completar no debe llegar como cookie.
        import sys
        probe = "from bc_scraper import mcp_server; print(repr(mcp_server._LIVE['cookies']))"
        for raw, expected in (("${user_config.bc_cookies}", "None"), ("  ", "None"),
                              (" cf_clearance=1 ", "'cf_clearance=1'")):
            env = {**os.environ, "BC_COOKIES": raw, "BC_AUTOUPDATE": "0"}
            done = subprocess.run([sys.executable, "-c", probe], cwd=DistributionTest.ROOT, env=env,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout.strip(), expected, raw)

    def test_challenge_with_cookies_set_says_they_did_not_help(self):
        # Quien configuró cookies debe saber que no bastaron, sin que se le pidan otras; sin cookies no se nombran.
        def blocked(cfg, *args):
            raise request.BotChallengeError("x")
        with self.assertRaises(ToolError) as ctx:
            mcp_server._scrape(blocked, {**mcp_server._LIVE, "cookies": "cf_clearance=1"})
        msg = str(ctx.exception)
        self.assertIn("Las cookies configuradas (opción «Cookies de Buscacursos» o BC_COOKIES) no bastaron", msg)
        self.assertIn("reiniciar Claude", msg)  # se leen al partir
        self.assertIn("borrarlas de donde las configuró", msg)  # la opción o BC_COOKIES
        self.assertIn("o el servidor, si corre aparte", msg)  # modo HTTP
        self.assertNotIn("cf_clearance", msg)  # el valor de las cookies no sale en el error
        self.assertNotIn("Sigue con el navegador", msg)  # va justo después de "Si no tienes navegador"
        self.assertNotIn("ya no sirven", msg)  # puede que nunca hayan servido
        self.assertNotIn("renov", msg)  # no se le piden cookies nuevas al usuario
        self.assertIn("Para seguir no hace falta tocarlas", msg)
        self.assertIn("y no solo las vacantes", msg)  # las vacantes se bloquean también con cookies buenas
        with self.assertRaises(ToolError) as ctx:
            mcp_server._scrape(blocked, {**mcp_server._LIVE, "cookies": None})
        self.assertNotIn("cookie", str(ctx.exception).lower())

    def test_challenge_on_quota_gives_the_exact_page(self):
        msg = self._blocked_buscacursos(lambda: mcp_server.obtener_vacantes(nrc="10026", periodo="2027-2"))
        self.assertIn("https://buscacursos.uc.cl/informacionVacReserva.ajax.php?nrc=10026&termcode=2027-2", msg)
        self.assertNotIn("cookie", msg.lower())

    def test_challenge_error_from_recipes_points_to_the_browser(self):
        # Las recetas ven el BotChallengeError tal cual: tampoco debe pedir cookies.
        page = mock.Mock(status_code=403, text=CHALLENGE)
        with mock.patch.object(request.requests, "get", return_value=page), \
                self.assertRaises(request.BotChallengeError) as ctx:
            request.get_text({"raise-on-challenge": True, "disable-cache": True}, "https://buscacursos.uc.cl/")
        # El texto es neutro: también lo ven los scripts de descarga del mantenedor.
        self.assertIn("abre https://buscacursos.uc.cl/ en un navegador", str(ctx.exception))
        self.assertIn("pide a una persona que abra ese enlace y copie lo que ve", str(ctx.exception))
        self.assertIn("copie lo que ve", str(ctx.exception))  # sin navegador
        self.assertNotIn("cookie", str(ctx.exception).lower())
        self.assertNotIn("Claude", str(ctx.exception))
        # Qué navegador usar se le dice a Claude en la guía de recetas, para todo Buscacursos.
        self.assertIn("Claude in Chrome", mcp_server._RECETA_HELPERS)
        guide = mcp_server._RECETA_HELPERS.replace("\n  ", " ")
        self.assertIn("Las funciones de Buscacursos (bc_search, bc_periods y banner_quota) pueden lanzar "
                      "BotChallengeError", guide)
        self.assertNotIn("banner_quota(cfg, nrc, periodo) (", guide)
        self.assertNotIn("(banner_quota, a menudo)", guide)
        # banner_quota abre el fragmento AJAX, que puede verse vacío: el respaldo es la búsqueda del NRC.
        from bc_scraper.scraper.search import search_url
        self.assertIn(search_url("NRC", "AAAA-S", nrc=True), guide)
        self.assertIn("Sin navegador, dale al usuario esa búsqueda", guide)  # no el fragmento AJAX
        # Para Catálogo UC, la guía remite al error, que dice qué abrir y qué repetir.
        self.assertIn("Las de Catálogo UC también pueden lanzarlo, rara vez: haz lo que dice el error "
                      "o reintenta más tarde", guide)
        # Qué funciones revisan que la página llegue entera, y cuáles no.
        self.assertIn("bc_periods y banner_quota no la revisan", guide)
        for line in mcp_server._RECETA_HELPERS.splitlines():
            if "BotChallengeError" in line or "Claude in Chrome" in line:
                self.assertLessEqual(len(line), 100, line)

    def test_challenge_error_from_a_post_names_an_openable_page(self):
        # En un POST (Catálogo UC) la página a abrir es la URL, sin los campos del formulario.
        page = mock.Mock(status_code=403, text=CHALLENGE)
        with mock.patch.object(request.requests, "post", return_value=page), \
                self.assertRaises(request.BotChallengeError) as ctx:
            request.post_text({"raise-on-challenge": True, "disable-cache": True},
                              "https://catalogo.uc.cl/index.php?Itemid=378", {"sigla": "IIC2233"})
        # Esa URL es el formulario vacío: los datos aparecen al repetir la búsqueda.
        self.assertIn("abre https://catalogo.uc.cl/index.php?Itemid=378 en un navegador y repite ahí la búsqueda",
                      str(ctx.exception))
        self.assertIn("pide a una persona que abra ese enlace, repita ahí la búsqueda y copie lo que ve",
                      str(ctx.exception))
        self.assertNotIn("lee ahí los datos", str(ctx.exception))
        self.assertNotIn("sigla", str(ctx.exception))

    def test_no_tool_description_mentions_cookies(self):
        for tool in asyncio.run(mcp_server.server.list_tools()):
            self.assertNotIn("cookie", (tool.description or "").lower(), tool.name)

    def test_instructions_tell_claude_to_use_the_browser_when_blocked(self):
        text = mcp_server.server.instructions
        self.assertIn("verificación anti-bots", text)
        self.assertIn("Claude in Chrome", text)
        self.assertIn("si no tienes navegador, dale el enlace al usuario", text)
        self.assertIn("No le pidas cookies", text)

    def test_page_urls_match_the_scrapers(self):
        # La página que se le da a Claude es la misma que consulta el scraper.
        from bc_scraper.scraper import banner, search
        urls = []
        def get_text(cfg, url):
            urls.append(url)
            return ""
        with mock.patch.object(search, "get_text", get_text), mock.patch.object(banner, "get_text", get_text), \
                mock.patch.object(search, "sleep"), mock.patch.object(banner, "sleep"):
            search.bc_search({}, "IIC2233", "2026-1")
            search.bc_search({}, "10026", "2026-1", True)
            banner.banner_quota({}, "10026", "2026-1")
        self.assertEqual(urls[0], search.search_url("IIC2233", "2026-1"))
        self.assertIn(search.search_url("10026", "2026-1", True), urls)
        self.assertEqual(urls[-1], banner.quota_url("10026", "2026-1"))

    def test_catalog_challenge_does_not_ask_for_buscacursos_cookies(self):
        # Catálogo se consulta sin cookies: pegarlas no lo desbloquearía.
        def blocked(cfg):  # un detalle que pida cookies no debe llegar al mensaje de Catálogo
            raise request.BotChallengeError("https://catalogo.uc.cl/ respondió con la verificación anti-bots "
                                            "de la UC; entrega cookies de un navegador que la haya superado")
        with self.assertRaises(ToolError) as ctx:
            mcp_server._scrape(blocked, mcp_server._CATALOG)
        self.assertIn("Catálogo UC", str(ctx.exception))
        self.assertNotIn("cookies", str(ctx.exception).lower())

    def test_program_is_plain_text(self):
        with mock.patch.object(mcp_server, "get_program", return_value="<b>CURSO</b> : X"):
            self.assertEqual(mcp_server.obtener_programa("IIC2233")["programa"], "CURSO : X")
        raw = '<p class="x">Aprueba con nota < 4,0 si a<b</p><br/>Fin'
        with mock.patch.object(mcp_server, "get_program", return_value=raw):
            self.assertEqual(mcp_server.obtener_programa("IIC2233")["programa"], "Aprueba con nota < 4,0 si a<bFin")
        with mock.patch.object(mcp_server, "get_program", return_value="A\r\nB\rC\r\r\nD"):  # \r suelto también
            self.assertEqual(mcp_server.obtener_programa("IIC2233")["programa"], "A\nB\nC\n\nD")

    def test_unknown_sigla_requirements_is_an_error(self):
        with mock.patch.object(mcp_server, "get_requirements", return_value=("No tiene",) * 4), \
                mock.patch.object(mcp_server, "catalogo_search", return_value=[]), \
                self.assertRaises(ToolError):
            mcp_server.obtener_requisitos("ZZZ9999")

    def test_no_sections_in_current_period_fetches_periods_once(self):
        periods = [{"periodo": "2026-3", "nombre": "2026 TAV", "actual": True}]
        with mock.patch.object(mcp_server, "bc_periods", return_value=periods) as bc_periods, \
                mock.patch.object(mcp_server, "bc_search", return_value=[]):
            result = mcp_server.buscar_secciones(sigla="IIC2233")
        self.assertEqual(bc_periods.call_count, 1)
        self.assertIn("aviso", result)

    def test_no_sections_in_retired_period_lists_valid_ones(self):
        periods = [{"periodo": "2026-3", "nombre": "2026 TAV", "actual": True}]
        with mock.patch.object(mcp_server, "bc_periods", return_value=periods), \
                mock.patch.object(mcp_server, "bc_search", return_value=[]), \
                self.assertRaisesRegex(ToolError, "2026-3"):
            mcp_server.buscar_secciones(sigla="IIC2233", periodo="2024-2")

    def test_current_period_falls_back_to_first(self):
        periods = [{"periodo": "2026-2", "nombre": "x", "actual": False}]
        with mock.patch.object(mcp_server, "bc_periods", return_value=periods):
            self.assertEqual(mcp_server._current_period(), "2026-2")
        with mock.patch.object(mcp_server, "bc_periods", return_value=[]), self.assertRaises(ToolError):
            mcp_server._current_period()


class HistoricPeriodsTest(unittest.TestCase):
    """Periodos que Buscacursos ya no ofrece, desde la foto del paquete: nada de esto usa la red."""

    def setUp(self):
        for name in ("bc_search", "bc_periods", "banner_quota"):
            patcher = mock.patch.object(mcp_server, name, side_effect=AssertionError(f"{name} consultó a la UC"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_periods_constant_matches_the_data(self):
        files = {path.name.split(".")[0] for path in (Path(historic.__file__).parent / "data/periodos").glob("*.xz")}
        self.assertEqual(sorted(files | set(historic._periods()), reverse=True), list(historic.PERIODS))
        self.assertEqual(historic.LIVE_FIRST, tuple(p for p in historic.PERIODS if p >= "2025"))

    def test_every_saved_period_loads_with_the_live_shape(self):
        sample = historic._period_data("2024-1")["IIC2233"]
        for period in historic.PERIODS:
            courses = historic._period_data(period)
            self.assertGreater(len(courses), 50, period)  # TAV (-3) tiene pocos ramos
            for course in courses.values():
                self.assertEqual(set(course), set(sample), period)
                for section in course["sections"].values():
                    self.assertEqual(set(section), set(sample["sections"]["1"]), period)

    def test_old_saved_periods_never_ask_uc(self):
        for period in ("2020-1", "2020-2"):
            result = mcp_server.buscar_secciones(sigla="IIC2233", periodo=period)
            self.assertGreater(result["total_secciones"], 0, period)
            self.assertIn("CupoSmart", result["aviso"])
            nrc = result["cursos"]["IIC2233"]["sections"]["1"]["nrc"]
            self.assertEqual(mcp_server.obtener_vacantes(nrc=nrc, periodo=period)["vacantes"], {})

    def test_a_period_file_is_read_once_and_only_when_asked(self):
        historic.cache_clear()
        self.addCleanup(historic.cache_clear)
        with mock.patch.object(historic.json, "load", wraps=historic.json.load) as load:
            historic.search("IIC2233", "2020-1", False, 1)
            historic.search("IIC2233", "2020-1", False, 1)
        self.assertEqual(load.call_count, 1)

    def test_sections_by_sigla(self):
        result = mcp_server.buscar_secciones(sigla="iic2233", periodo=" 2024-1 ")
        self.assertEqual(result["periodo"], "2024-1")
        self.assertIn("foto guardada", result["aviso"])
        section = result["cursos"]["IIC2233"]["sections"]["1"]
        self.assertEqual((section["nrc"], section["total_quota"]), ("10760", 110))
        self.assertNotIn("quota", section)
        self.assertNotIn("available_quota", section)  # la foto no lo registra: no se inventa
        self.assertEqual(result["total_secciones"], len(result["cursos"]["IIC2233"]["sections"]))
        self.assertFalse(result["truncado"])

    def test_preliminary_periods_say_so_and_give_the_date(self):
        for period in ("2024-1", "2023-2"):
            aviso = mcp_server.buscar_secciones(sigla="IIC2233", periodo=period)["aviso"]
            self.assertIn("diciembre de 2023", aviso)
            self.assertIn("sin salas", aviso)
        aviso = mcp_server.buscar_secciones(sigla="IIC2233", periodo="2023-1")["aviso"]
        self.assertIn("diciembre de 2023", aviso)
        self.assertNotIn("sin salas", aviso)

    def test_the_notice_does_not_promise_a_missing_breakdown(self):
        self.assertNotIn("obtener_vacantes", mcp_server.buscar_secciones(sigla="IIC2233", periodo="2021-1")["aviso"])
        self.assertIn("obtener_vacantes", mcp_server.buscar_secciones(sigla="IIC2233", periodo="2024-1")["aviso"])

    def test_empty_nrc_search_does_not_talk_about_the_sigla_catalog(self):
        aviso = mcp_server.buscar_secciones(nrc="99999", periodo="2024-1")["aviso"]
        self.assertIn("el NRC 99999", aviso)
        self.assertNotIn("buscar_en_catalogo", aviso)

    def test_parallel_first_calls_load_the_snapshot_once(self):
        historic.cache_clear()
        self.addCleanup(historic.cache_clear)
        real_load = json.load

        def slow_load(*args, **kwargs):
            time.sleep(0.2)
            return real_load(*args, **kwargs)

        with mock.patch.object(historic.json, "load", side_effect=slow_load) as load:
            threads = [threading.Thread(target=historic.quota, args=("10760", "2024-1")) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(load.call_count, 1)

    def test_snapshot_without_lzma_keeps_the_live_error(self):
        with mock.patch.dict(sys.modules, {"lzma": None}):
            historic._load.cache_clear()
            historic._load_period.cache_clear()
            with mock.patch.object(mcp_server, "_live_sections", side_effect=ToolError("la UC no responde")):
                with self.assertRaisesRegex(ToolError, "la UC no responde"):
                    mcp_server.buscar_secciones(sigla="IIC2233", periodo="2026-1")

    def test_server_imports_without_lzma(self):
        code = "import sys; sys.modules['lzma'] = None; import bc_scraper.mcp_server"
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])

    def test_listing_with_an_empty_live_answer_is_an_error_naming_saved_periods(self):
        with mock.patch.object(mcp_server, "bc_periods", return_value=[]):
            with self.assertRaisesRegex(ToolError, "2024-1"):
                mcp_server.listar_periodos()

    def test_blocked_listing_still_names_the_saved_periods(self):
        with mock.patch.object(mcp_server, "bc_periods", side_effect=BotChallengeError("x")):
            with self.assertRaisesRegex(ToolError, "verificación anti-bots(.|\n)*2024-1"):
                mcp_server.listar_periodos()

    def test_sections_have_the_live_shape(self):
        course = mcp_server.buscar_secciones(sigla="IIC2233", periodo="2024-1")["cursos"]["IIC2233"]
        live = build_course(RAW_SECTION, "", ("", "", "", ""))
        for key in ("req", "conn", "restr", "equiv", "program"):
            del live[key]
        self.assertEqual(set(course), set(live))
        saved = set(course["sections"]["1"])
        built = set(build_section(RAW_SECTION, quota={})) - {"quota"}
        self.assertEqual(saved, built)

    def test_sections_by_nrc_and_by_prefix_respect_the_limit(self):
        result = mcp_server.buscar_secciones(nrc="10760", periodo="2024-1")
        self.assertEqual((list(result["cursos"]), result["total_secciones"]), (["IIC2233"], 1))
        result = mcp_server.buscar_secciones(sigla="IIC", periodo="2022-2", limite=5)
        self.assertEqual(sum(len(c["sections"]) for c in result["cursos"].values()), 5)
        self.assertGreater(result["total_secciones"], 5)
        self.assertTrue(result["truncado"])

    def test_unknown_course_says_it_is_the_snapshot(self):
        result = mcp_server.buscar_secciones(sigla="ZZZ9999", periodo="2021-1")
        self.assertEqual((result["total_secciones"], result["cursos"]), (0, {}))
        self.assertIn("foto guardada de 2021-1 no tiene secciones", result["aviso"])

    def test_changing_an_answer_does_not_change_the_next_one(self):
        first = mcp_server.buscar_secciones(nrc="10760", periodo="2024-1")
        section = first["cursos"]["IIC2233"]["sections"]["1"]
        expected = json.dumps(first, sort_keys=True)
        section["nrc"] = "0"
        for value in section["schedule"].values():
            value.clear()
        again = mcp_server.buscar_secciones(nrc="10760", periodo="2024-1")
        self.assertEqual(json.dumps(again, sort_keys=True), expected)

    def test_vacancies_from_the_snapshot(self):
        result = mcp_server.obtener_vacantes("10760", periodo="2024-1")
        self.assertTrue(result["vacantes"])
        self.assertIn("foto guardada", result["aviso"])
        with self.assertRaisesRegex(ToolError, "no tiene el NRC 99999"):
            mcp_server.obtener_vacantes("99999", periodo="2024-1")
        with mock.patch.object(historic, "quota", return_value={}):
            self.assertIn("no tiene el desglose", mcp_server.obtener_vacantes("10760", "2024-1")["aviso"])

    def test_listing_adds_the_saved_periods_after_the_live_ones(self):
        now = [{"periodo": "2026-3", "nombre": "2026 TAV", "actual": True}]
        with mock.patch.object(mcp_server, "bc_periods", return_value=list(now)):
            result = mcp_server.listar_periodos()
        self.assertEqual(result[0], now[0])
        self.assertEqual([p["periodo"] for p in result[1:]], list(historic.PERIODS))
        self.assertTrue(all(p["guardado"] and not p["actual"] for p in result[1:]))


class SavedFallbackTest(unittest.TestCase):
    """Semestres recientes: primero la UC en vivo; la foto guardada solo si la UC no responde o ya no los da."""

    PERIOD = "2026-1"

    def setUp(self):
        cookies = mock.patch.dict(mcp_server._LIVE, {"cookies": None})
        cookies.start()
        self.addCleanup(cookies.stop)

    def _uc(self, **patches):
        patcher = mock.patch.multiple(mcp_server, **patches)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _blocked(self):
        return mock.Mock(side_effect=BotChallengeError("verificación"))

    def _offers(self, *periods):
        return mock.Mock(return_value=[{"periodo": p, "nombre": p, "actual": False} for p in periods])

    def _with_quota(self):
        for course in historic._period_data(self.PERIOD).values():
            for section in course["sections"].values():
                if section["quota"]:
                    return section
        self.fail("ninguna sección trae desglose")

    def test_live_answer_wins(self):
        self._uc(bc_search=mock.Mock(return_value=[RAW_SECTION]))
        result = mcp_server.buscar_secciones(sigla="IIC2233", periodo=self.PERIOD)
        self.assertNotIn("aviso", result)
        self.assertEqual(result["total_secciones"], 1)

    def test_blocked_uc_answers_from_the_snapshot_and_says_how_to_get_current_data(self):
        self._uc(bc_search=self._blocked())
        result = mcp_server.buscar_secciones(sigla="IIC2233", periodo=self.PERIOD)
        self.assertGreater(result["total_secciones"], 0)
        for said in ("foto guardada", "marzo de 2026", "no se pudo consultar", "navegador",
                     search.search_url("IIC2233", self.PERIOD)):
            self.assertIn(said, result["aviso"])
        self.assertNotIn("available_quota", result["cursos"]["IIC2233"]["sections"]["1"])

    def test_blocked_uc_without_saved_matches_is_still_an_error(self):
        self._uc(bc_search=self._blocked())
        with self.assertRaisesRegex(ToolError, "cxml_sigla=ZZZ9999"):
            mcp_server.buscar_secciones(sigla="ZZZ9999", periodo=self.PERIOD)

    def test_retired_period_with_a_cut_page_needs_no_link(self):
        self._uc(bc_search=mock.Mock(side_effect=CutPageError("cortada"), __name__="search"),
                 bc_periods=self._offers("2027-2"))
        aviso = mcp_server.buscar_secciones(sigla="IIC2233", periodo=self.PERIOD)["aviso"]
        self.assertIn("ya no ofrece", aviso)
        self.assertNotIn("https://", aviso)

    def test_empty_answer_for_a_retired_period_uses_the_snapshot(self):
        self._uc(bc_search=mock.Mock(return_value=[]), bc_periods=self._offers("2027-2"))
        result = mcp_server.buscar_secciones(sigla="IIC2233", periodo=self.PERIOD)
        self.assertGreater(result["total_secciones"], 0)
        self.assertIn("ya no ofrece", result["aviso"])
        result = mcp_server.buscar_secciones(sigla="ZZZ9999", periodo=self.PERIOD)
        self.assertEqual(result["total_secciones"], 0)
        self.assertIn("foto guardada", result["aviso"])

    def test_period_newer_than_the_offered_ones_is_not_called_retired(self):
        self._uc(bc_search=mock.Mock(return_value=[]), bc_periods=self._offers("2025-2"))
        aviso = mcp_server.buscar_secciones(sigla="IIC2233", periodo=self.PERIOD)["aviso"]
        self.assertIn("todavía no ofrece", aviso)
        self.assertNotIn("ya no ofrece", aviso)

    def test_retired_period_without_lzma_keeps_the_error(self):
        self._uc(bc_search=mock.Mock(return_value=[]), bc_periods=self._offers("2027-2"))
        with mock.patch.object(historic, "search", side_effect=ImportError("lzma")), \
                self.assertRaisesRegex(ToolError, "ya no ofrece"):
            mcp_server.buscar_secciones(sigla="IIC2233", periodo=self.PERIOD)

    def test_error_status_is_not_read_as_no_sections(self):
        page = mock.Mock(status_code=403, text="Prohibido")
        with mock.patch.object(request.requests, "get", return_value=page), \
                mock.patch.object(request, "sleep"):
            result = mcp_server.buscar_secciones(sigla="IIC2233", periodo=self.PERIOD)
        self.assertIn("IIC2233", result["cursos"])
        self.assertIn("no se pudo consultar", result["aviso"])

    def test_empty_answer_for_an_offered_period_stays_empty(self):
        self._uc(bc_search=mock.Mock(return_value=[]), bc_periods=self._offers(self.PERIOD))
        result = mcp_server.buscar_secciones(sigla="IIC2233", periodo=self.PERIOD)
        self.assertEqual(result["total_secciones"], 0)
        self.assertNotIn("foto guardada", result["aviso"])

    def test_empty_answer_that_cannot_be_confirmed_uses_the_snapshot(self):
        for periods in (self._blocked(), self._offers()):
            self._uc(bc_search=mock.Mock(return_value=[]), bc_periods=periods)
            result = mcp_server.buscar_secciones(sigla="IIC2233", periodo=self.PERIOD)
            self.assertGreater(result["total_secciones"], 0)
            self.assertIn("no se pudo confirmar", result["aviso"])
            result = mcp_server.buscar_secciones(sigla="ZZZ9999", periodo=self.PERIOD)
            self.assertEqual(result["total_secciones"], 0)
            self.assertIn("Sin secciones", result["aviso"])

    def test_omitted_period_falls_back_to_the_snapshot_too(self):
        current = mock.Mock(return_value=[{"periodo": self.PERIOD, "nombre": "", "actual": True}])
        self._uc(bc_search=self._blocked(), bc_periods=current)
        result = mcp_server.buscar_secciones(sigla="IIC2233")
        self.assertGreater(result["total_secciones"], 0)
        self.assertIn("foto guardada", result["aviso"])

    def test_empty_vacancies_give_the_saved_quota_or_say_so(self):
        section = self._with_quota()
        self._uc(banner_quota=mock.Mock(return_value={}))
        result = mcp_server.obtener_vacantes(nrc=section["nrc"], periodo=self.PERIOD)
        self.assertEqual(result["vacantes"], section["quota"])
        self.assertIn("no las que quedan", result["aviso"])
        result = mcp_server.obtener_vacantes(nrc="1", periodo=self.PERIOD)
        self.assertEqual(result["vacantes"], {})
        self.assertIn("sin desglose", result["aviso"])

    def test_live_vacancies_win(self):
        self._uc(banner_quota=mock.Mock(return_value={"Vacantes libres": 3}))
        result = mcp_server.obtener_vacantes(nrc="10026", periodo=self.PERIOD)
        self.assertEqual(result, {"nrc": "10026", "periodo": self.PERIOD, "vacantes": {"Vacantes libres": 3}})

    def test_blocked_vacancies_give_the_saved_total_quota(self):
        section = self._with_quota()
        self._uc(banner_quota=self._blocked())
        result = mcp_server.obtener_vacantes(nrc=section["nrc"], periodo=self.PERIOD)
        self.assertEqual(result["vacantes"], section["quota"])
        self.assertIn("no las que quedan", result["aviso"])
        self.assertIn("navegador", result["aviso"])

    def test_blocked_vacancies_without_a_saved_breakdown_are_still_an_error(self):
        self._uc(banner_quota=self._blocked())
        with self.assertRaisesRegex(ToolError, "informacionVacReserva"):
            mcp_server.obtener_vacantes(nrc="1", periodo=self.PERIOD)


class DistributionTest(unittest.TestCase):
    """El plugin de Claude, la extensión .mcpb y el servidor deben decir lo mismo."""

    ROOT = Path(__file__).resolve().parent.parent

    def _json(self, rel):
        return json.loads((self.ROOT / rel).read_text(encoding="utf-8"))

    def test_versions_match_package(self):
        from bc_scraper import __version__ as version

        self.assertIn('version = {attr = "bc_scraper.__version__"}',
                      (self.ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(self._json("mcpb/manifest.json")["version"], version)
        self.assertEqual(self._json("plugins/buscacursos-uc/.claude-plugin/plugin.json")["version"], version)

    def test_mcpb_lists_exactly_the_server_tools(self):
        served = {t.name for t in asyncio.run(mcp_server.server.list_tools())}
        listed = {t["name"] for t in self._json("mcpb/manifest.json")["tools"]}
        self.assertEqual(listed, served)

    def test_the_repository_zip_fits_what_the_updater_downloads(self):
        # La autoactualización baja el zip del repositorio que arma GitHub (como `git archive`,
        # sin lo marcado export-ignore) y lo corta pasado MAX_ZIP: si main creciera más, ninguna
        # instalación podría actualizarse sola.
        from bc_scraper.updater import MAX_ZIP

        try:
            archive = subprocess.run(["git", "archive", "--format=zip", "HEAD"], cwd=self.ROOT,
                                     capture_output=True)
        except FileNotFoundError:
            self.skipTest("git no está instalado")
        if archive.returncode:
            self.skipTest("no es un checkout de git")
        self.assertLess(len(archive.stdout), MAX_ZIP * 0.8)  # margen para que crezca un poco

    def test_plugin_runs_from_github_archive_without_git(self):
        spec = self._json("plugins/buscacursos-uc/.mcp.json")["mcpServers"]["buscacursos"]
        self.assertEqual(spec["command"], "uvx")
        source = spec["args"][spec["args"].index("--from") + 1]
        # Un zip de GitHub no necesita git en el computador del usuario (git+https sí).
        self.assertRegex(source, r"^https://github\.com/eanorambuena/buscacursos-dl/archive/.+\.zip$")
        self.assertEqual(spec["args"][-1], "buscacursos-mcp")
        # Igual que la extensión (.python-version): sin fijarlo uv tomaría el Python más nuevo,
        # para el que quizá aún no hay wheels de las dependencias.
        self.assertEqual(spec["args"][spec["args"].index("--python") + 1], "3.12")
        self.assertEqual(spec["env"]["BC_COOKIES"], "${user_config.bc_cookies}")

    def test_cookie_settings_are_optional_everywhere(self):
        for opt in (self._json("plugins/buscacursos-uc/.claude-plugin/plugin.json")["userConfig"]["bc_cookies"],
                    self._json("mcpb/manifest.json")["user_config"]["bc_cookies"]):
            self.assertTrue(opt["sensitive"])
            self.assertEqual(opt["default"], "")  # sin default, Cowork ignora la variable

    def test_plugin_declares_the_hosts_uv_downloads_python_from(self):
        hosts = set(self._json("plugins/buscacursos-uc/.claude-plugin/plugin.json")["network"]["hosts"])
        self.assertLessEqual({"releases.astral.sh", "release-assets.githubusercontent.com",
                              "objects.githubusercontent.com"}, hosts)

    def test_github_archive_skips_scrape_logs_but_keeps_the_server(self):
        # El plugin baja el zip de GitHub en cada instalación: sin los ~50 MB de logs.
        if shutil.which("git") is None or not (self.ROOT / ".git").exists():
            self.skipTest("sin git")
        def ignored(path):
            out = subprocess.run(["git", "check-attr", "export-ignore", "--", path], cwd=self.ROOT,
                                 capture_output=True, text=True, check=True).stdout
            return out.strip().endswith(": set")
        for big in ("checkpoint.catalogo.stdout.txt", "checkpoint.catalogo.stderr.txt",
                    "siglascatalogo.stdout.txt", "siglascatalogo.stderr.txt"):
            self.assertTrue(ignored(big), big)
        for needed in ("pyproject.toml", "bc_scraper/mcp_server.py", "LICENSE"):
            self.assertFalse(ignored(needed), needed)

    def test_mcpb_pins_a_python_its_lock_has_wheels_for(self):
        # Sin .python-version, uv elige el CPython más nuevo y el uv.lock publicado (pywin32 solo trae
        # wheels) dejaría de instalarse en Windows cuando salga una versión nueva de Python.
        spec = importlib.util.spec_from_file_location("build_mcpb", self.ROOT / "scripts" / "build_mcpb.py")
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        self.assertIn(".python-version", build.FILES)
        pinned = (self.ROOT / "mcpb" / ".python-version").read_text(encoding="utf-8").strip()
        self.assertRegex(pinned, r"^3\.1[0-3]$")  # versiones con wheels de todas las dependencias
        floor = re.search(r'requires-python = ">=3\.(\d+)"', (self.ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertGreaterEqual(int(pinned.split(".")[1]), int(floor[1]))

    def test_mcpb_files_use_lf_even_when_built_on_windows(self):
        # El .mcpb del release se arma en el runner de Windows y se publica para todos los sistemas.
        if shutil.which("git") is None or not (self.ROOT / ".git").exists():
            self.skipTest("sin git")
        for path in ("mcpb/server.py", "mcpb/manifest.json", "mcpb/.python-version",
                     "bc_scraper/mcp_server.py", "LICENSE", "scripts/mcp-smoke.sh"):
            out = subprocess.run(["git", "check-attr", "eol", "--", path], cwd=self.ROOT,
                                 capture_output=True, text=True, check=True).stdout
            self.assertTrue(out.strip().endswith(": lf"), out)


if __name__ == "__main__":
    unittest.main()
