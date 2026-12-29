import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from bc_scraper import historic

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_periods.py"
_spec = importlib.util.spec_from_file_location("build_periods", _SCRIPT)
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)


def _keid_row(**changes):
    row = {"nrc": "1", "sigla": "ACO250E", "seccion": 1, "nombre": "Maquillaje", "creditos": 10,
           "profesor": "Vasquez Lilian", "campus": "Oriente", "escuela": None,
           "vacantes": {"total": 20}, "bloques": [{"tipo": "TAL", "modulos": [["W", 5]], "sala": "A"}]}
    return {**row, **changes}


def _convert(rows, known):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "2027-1.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        courses = {}
        build.from_keid(path, courses, known)
    return courses["ACO250E"]


class ConverterTests(unittest.TestCase):
    def test_keid_teachers_are_written_name_first(self):
        course = _convert([_keid_row(profesor="Vasquez Lilian , Pérez Renato")], {})
        self.assertEqual(course["sections"]["1"]["teachers"], "Lilian Vasquez,Renato Pérez")

    def test_keid_placeholders_are_not_reordered(self):
        for text in ("Dirección Docente", "Por Fijar", "(Sin Profesores)"):
            course = _convert([_keid_row(profesor=text)], {})
            self.assertEqual(course["sections"]["1"]["teachers"], text)

    def test_keid_missing_school_comes_from_the_catalog(self):
        course = _convert([_keid_row()], {"ACO250E": {"escuela": "Actuación"}})
        self.assertEqual(course["school"], "Actuación")
        self.assertEqual(_convert([_keid_row()], {})["school"], "")

    def test_every_converter_restores_shuffled_placeholders(self):
        for wrong, right in (("Docente Dirección", "Dirección Docente"), ("Fijar Por", "Por Fijar"),
                             ("Profesores) (Sin", "(Sin Profesores)")):
            self.assertEqual(build.section(1, wrong, {}, 0)["teachers"], right)


class SnapshotTests(unittest.TestCase):
    def test_no_snapshot_has_shuffled_placeholders_or_a_missing_school(self):
        for period in historic.PERIODS:
            for sigla, course in historic._period_data(period).items():
                self.assertIsNotNone(course["school"], f"{period} {sigla}")
                for item in course["sections"].values():
                    for wrong in ("Docente Dirección", "Fijar Por", "Profesores) (Sin"):
                        self.assertNotIn(wrong, item["teachers"], f"{period} {sigla}")


class NoteTests(unittest.TestCase):
    def test_old_periods_warn_about_module_times(self):
        for period in historic.PERIODS:
            old = period < "2023-2"
            self.assertEqual("horas de los módulos" in historic.note(period), old, period)

    def test_incomplete_periods_say_so(self):
        for period in ("2023-2", "2025-1"):
            self.assertIn("faltan", historic.note(period), period)

    def test_note_does_not_claim_missing_schools(self):
        self.assertNotIn("escuela", historic.note("2027-1").replace("por escuela", ""))


if __name__ == "__main__":
    unittest.main()
