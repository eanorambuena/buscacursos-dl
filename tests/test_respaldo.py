import io
import json
import lzma
import os
import tempfile
import unittest
from unittest import mock

from bc_scraper import respaldo
from bc_scraper.scraper import request
from bc_scraper.scraper.request import BotChallengeError


def _row(initials="IIC2233", nrc="10760", section=1):
    return {"name": "Programacion", "credits": 10, "school": "Ingeniería", "area": "", "category": "",
            "initials": initials, "nrc": nrc, "section": section, "teachers": "Docente", "schedule": "",
            "format": "Presencial", "campus": "San Joaquín", "is_english": False, "is_removable": True,
            "is_special": False, "total_quota": 40}


def _periods(*values):
    return [{"periodo": value, "nombre": value, "actual": False} for value in values]


class BackupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = os.path.join(tmp.name, "respaldo.json.xz")

    def _run(self, search, periods=("2026-2", "2026-1"), args=()):
        with mock.patch.object(respaldo, "bc_periods", return_value=_periods(*periods)), \
                mock.patch("bc_scraper.actions.collect.bc_search", search):
            return respaldo.main([*args, "--salida", self.out])

    def _read(self):
        with lzma.open(self.out, "rt", encoding="utf-8") as file:
            return json.load(file)

    def test_saves_every_offered_period_in_snapshot_format(self):
        self.assertEqual(self._run(lambda cfg, query, period: [_row()] if query == "I" else []), 0)
        course = self._read()["IIC2233"]
        self.assertEqual(sorted(course["instances"]), ["2026-1", "2026-2"])
        self.assertEqual(course["instances"]["2026-1"]["sections"]["1"]["nrc"], "10760")
        self.assertEqual(course["instances"]["2026-1"]["sections"]["1"]["quota"], {})

    def test_only_requested_periods(self):
        self.assertEqual(self._run(lambda cfg, query, period: [_row()] if query == "I" else [],
                                   args=["2026-1"]), 0)
        self.assertEqual(list(self._read()["IIC2233"]["instances"]), ["2026-1"])

    def test_challenge_stops_and_keeps_finished_periods(self):
        def search(cfg, query, period):
            self.assertTrue(cfg["raise-on-challenge"])
            if period == "2026-1":
                raise BotChallengeError("verificación")
            return [_row()] if query == "I" else []

        self.assertEqual(self._run(search), 1)
        self.assertEqual(list(self._read()["IIC2233"]["instances"]), ["2026-2"])

    @staticmethod
    def _uc(rows):
        """Como Buscacursos: busca por prefijo de la sigla y entrega 50 secciones como máximo."""
        return lambda cfg, query, period: [r for r in rows if r["initials"].startswith(query)][:50]

    def _saved_sections(self):
        return sum(len(course["instances"]["2026-1"]["sections"]) for course in self._read().values())

    def test_searches_deeper_when_a_prefix_is_capped(self):
        rows = [_row(f"IIC223{course}", f"{course}{n:03}", n) for course in range(10) for n in range(1, 7)]
        rows += [_row("UC_0001", f"U{n}", n) for n in range(1, 31)]
        rows += [_row("UCA0001", f"A{n}", n) for n in range(1, 31)]
        self.assertEqual(self._run(self._uc(rows), args=["2026-1"]), 0)
        self.assertEqual(self._saved_sections(), 120)

    def test_searches_letters_after_the_numbers(self):
        rows = [_row("BIO2950", str(n), n) for n in range(1, 51)]
        rows += [_row("BIO295A", "51", 1), _row("ESM01PS", "52", 1)]
        rows += [_row("ESM0100", str(52 + n), n) for n in range(1, 51)]
        self._run(self._uc(rows), args=["2026-1"])
        self.assertIn("BIO295A", self._read())
        self.assertIn("ESM01PS", self._read())

    def test_creates_the_output_folder_before_downloading(self):
        self.out = os.path.join(os.path.dirname(self.out), "nueva", "respaldo.json.xz")
        rows = [_row()]
        self.assertEqual(self._run(self._uc(rows), args=["2026-1"]), 0)
        self.assertIn("IIC2233", self._read())

    def test_warns_when_a_search_stays_capped(self):
        rows = [_row("DER0001", str(n), n) for n in range(1, 61)]
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(self._run(self._uc(rows), args=["2026-1"]), 1)
        self.assertIn("incompleto", err.getvalue())
        self.assertIn("DER0001", err.getvalue())
        self.assertNotIn("Listo", err.getvalue())
        self.assertEqual(self._saved_sections(), 50)

    def test_warns_when_a_section_cannot_be_read(self):
        rows = [_row(), {**_row(nrc="2", section=2), "schedule": None}]
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err, self.assertLogs("scraper"):
            self.assertEqual(self._run(self._uc(rows), args=["2026-1"]), 1)
        self.assertIn("IIC2233-2", err.getvalue())
        self.assertEqual(self._saved_sections(), 1)

    def test_an_incomplete_rerun_keeps_the_sections_saved_before(self):
        rows = [_row(), _row(nrc="2", section=2)]
        self.assertEqual(self._run(self._uc(rows), args=["2026-1"]), 0)
        rows[1]["schedule"] = None
        with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertLogs("scraper"):
            self.assertEqual(self._run(self._uc(rows), args=["2026-1"]), 1)
        self.assertEqual(self._saved_sections(), 2)

    def test_a_complete_rerun_drops_cancelled_sections(self):
        rows = [_row(), _row(nrc="2", section=2)]
        self._run(self._uc(rows), args=["2026-1"])
        self._run(self._uc(rows[:1]), args=["2026-1"])
        self.assertEqual(self._saved_sections(), 1)

    def test_an_error_page_is_not_read_as_no_sections(self):
        page = mock.Mock(status_code=429, text="Too Many Requests " * 100)
        with mock.patch.object(respaldo, "bc_periods", return_value=_periods("2026-1")), \
                mock.patch.object(request.requests, "get", return_value=page), \
                mock.patch.dict(request.cache, clear=True), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(respaldo.main(["--salida", self.out]), 1)
        self.assertIn("429", err.getvalue())

    def test_period_without_sections_is_not_saved_as_done(self):
        self.assertEqual(self._run(lambda cfg, query, period: []), 1)
        self.assertFalse(os.path.exists(self.out))

    def test_second_run_adds_to_the_same_file(self):
        search = lambda cfg, query, period: [_row()] if query == "I" else []
        self._run(search, args=["2026-2"])
        self._run(search, args=["2026-1"])
        self.assertEqual(sorted(self._read()["IIC2233"]["instances"]), ["2026-1", "2026-2"])


if __name__ == "__main__":
    unittest.main()
