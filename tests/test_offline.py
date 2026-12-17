"""Pruebas sin red de las piezas compartidas por la CLI y el servidor MCP.

    python -m unittest discover tests
"""

import unittest
from unittest import mock

from bc_scraper.actions.collect import build_course, build_section
from bc_scraper.actions.schedule import process_schedule
from bc_scraper.scraper import request
from bc_scraper.scraper.search import _PERIOD_OPTION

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
        found = [(v, "selected" in a, n) for v, a, n in _PERIOD_OPTION.findall(html)]
        self.assertEqual(found, [("2026-3", True, "2026 TAV"), ("2026-2", False, "2026 Segundo Semestre")])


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


if __name__ == "__main__":
    unittest.main()
