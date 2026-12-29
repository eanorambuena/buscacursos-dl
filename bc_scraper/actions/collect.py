from ..scraper.search import bc_search
from ..scraper.programs import get_program
from ..scraper.requirements import get_requirements
from ..scraper.banner import banner_quota
from .schedule import process_schedule
from .errors import handle
import logging
from typing import Dict, List, Union
import json

log = logging.getLogger("scraper")

SEARCH_LIMIT = 50  # secciones que Buscacursos entrega como máximo por búsqueda
SIGLA_LENGTH = 7
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
NUMBERS = "0123456789"


def build_course(c: dict, program: str = "", requirements=("", "", "", "")) -> dict:
    """Curso en el formato de salida documentado (sin secciones aún)."""
    req, conn, restr, equiv = requirements
    return {
        "name": c["name"],
        "credits": c["credits"],
        "req": req,
        "conn": conn,
        "restr": restr,
        "equiv": equiv,
        "program": program,
        "school": c["school"],
        "area": c["area"],
        "category": c["category"],
        "sections": {},
    }


def build_section(c: dict, quota: dict) -> dict:
    """Sección en el formato de salida documentado, con el horario ya procesado."""
    return {
        "nrc": c["nrc"],
        "teachers": c["teachers"],
        "schedule": process_schedule(c["schedule"]),
        "format": c["format"],
        "campus": c["campus"],
        "is_english": c["is_english"],
        "is_removable": c["is_removable"],
        "is_special": c["is_special"],
        "total_quota": c["total_quota"],
        "quota": quota,
    }


class CollectCourses:
    processed_initials: Dict[str, bool]
    processed_nrcs: Dict[str, bool]
    new_sections: int
    new_courses: int

    # Map code to course
    courses: Dict[str, dict]

    def __init__(self):
        # Global procesed courses and sections
        self.procesed_initials = {}
        self.procesed_nrcs = {}
        self.new_sections = 0
        self.new_courses = 0
        self.courses = {}
        self.failed = []  # secciones que se vieron pero no se pudieron leer
        self.cut = []  # prefijos que siguen en el tope aun con la sigla completa

    def process_courses(self, cfg, courses: List[Dict[str, Union[str, bool, int]]], period: str):
        """For a list of courses, process and gathers all related data and commits to DB."""
        for c in courses:
            # Skip recently procesed sections
            if c["nrc"] in self.procesed_nrcs:
                continue

            # Mark as procesed inmediatly to avoid repeating errors
            self.procesed_nrcs[c["nrc"]] = True

            try:
                # Save Course if needed
                if c["initials"] not in self.procesed_initials:
                    # Get Course related data
                    program = ""
                    if cfg.get("fetch-program"):
                        program = get_program(cfg, c["initials"])
                    req, con, restr, equiv = "", "", "", ""
                    if cfg.get("fetch-requirements"):
                        req, con, restr, equiv = get_requirements(cfg, c["initials"])

                    # Save Course
                    self.courses[c["initials"]] = build_course(
                        c, program, (req, con, restr, equiv))
                    print(
                        f"course[{c['initials']}]: {json.dumps(self.courses[c['initials']])}")
                    self.new_courses += 1

                    self.procesed_initials[c["initials"]] = True

                # Get course quota
                quota = {}
                if cfg.get("fetch-quota"):
                    quota = banner_quota(cfg, c["nrc"], period)

                # Save Section
                self.courses[c["initials"]]["sections"][str(c["section"])] = build_section(
                    c, quota)
                print(
                    f"section[{c['initials']}][{c['section']}]: {json.dumps(self.courses[c['initials']]['sections'][str(c['section'])])}")
                self.new_sections += 1

                # Commit to DB
                log.info(
                    "Processed: %s %s",
                    c["initials"] + "-" + str(c["section"]),
                    c["name"],
                )

            except Exception as err:
                self.failed.append(f"{c['initials']}-{c['section']}")
                handle(c, err)

    def _search(self, cfg: dict, prefix: str, period: str):
        log.info("Searching %s", prefix)
        return bc_search(cfg, prefix, period)

    def _process_prefix(self, cfg: dict, prefix: str, courses: list, period: str):
        """Procesa una búsqueda y, si llegó al tope, la repite con un carácter más."""
        self.process_courses(cfg, courses, period)
        if len(courses) < SEARCH_LIMIT:
            return
        if len(prefix) == SIGLA_LENGTH:
            self.cut.append(prefix)
            return
        # Tras las tres letras vienen dígitos o letras (BIO295A, ESM01PS), salvo UC_ (UC_0001).
        alphabet = NUMBERS + LETTERS if len(prefix) >= 3 else LETTERS + ("_" if prefix == "UC" else "")
        for char in alphabet:
            self._process_prefix(cfg, prefix + char, self._search(cfg, prefix + char, period), period)

    def collect(self, period: str, cfg: dict):
        """Iterates a search throw all BC and process all courses and sections found."""

        testmode: bool = cfg.get('testmode', False)

        for letter in LETTERS:
            courses = self._search(cfg, letter, period)
            if testmode:
                self.process_courses(cfg, courses[:10], period)
                break
            self._process_prefix(cfg, letter, courses, period)

        log.info("New courses: %s", self.new_courses)
        log.info("New sections: %s", self.new_sections)
        log.info("Total courses: %s", len(self.procesed_initials))
        log.info("Total sections: %s", len(self.procesed_nrcs))
