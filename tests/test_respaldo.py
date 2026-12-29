import json
import lzma
import os
import tempfile
import unittest
from unittest import mock

from bc_scraper import respaldo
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
