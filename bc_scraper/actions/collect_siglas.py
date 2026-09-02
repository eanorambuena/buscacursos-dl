import json
from ..scraper.search_catalogo import catalogo_search
import logging
from typing import Set, Dict, List, Union

log = logging.getLogger("scraper")


CATALOGO_LIMIT = 1000


class CollectSiglasCatalogo:
    processed: Set[str]
    courses: Dict[str, dict]

    def __init__(self):
        self.processed = set()
        self.courses = {}

    def process_courses(self, cfg: dict, courses: List[dict]):
        for c in courses:
            if c['initials'] in self.processed:
                continue
            self.processed.add(c['initials'])

            self.courses[c['initials']] = {
                'name': c['name'],
                'credits': c['credits'],
                'school': c['school'],
                'relevance': c['relevance'],
            }

            print(f"course[{c['initials']}]: {json.dumps(self.courses[c['initials']])}")

            log.info(
                "Processed: %s %s",
                c["initials"],
                c["name"],
            )

    def collect(self, cfg: dict):
        testmode: bool = cfg.get('testmode', False)

        LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        NUMBERS = "0123456789"
        for l1 in LETTERS:
            comb = l1
            log.info("Searching %s", comb)
            courses = catalogo_search(cfg, comb)
            if testmode and len(courses) > 10:
                courses = courses[:10]
                pass
            self.process_courses(cfg, courses)
            if testmode:
                break
            if len(courses) < CATALOGO_LIMIT:
                continue

            for l2 in LETTERS:
                comb = l1 + l2
                log.info("Searching %s", comb)
                courses = catalogo_search(cfg, comb)
                self.process_courses(cfg, courses)
                if len(courses) < CATALOGO_LIMIT:
                    continue

                for l3 in LETTERS:
                    comb = l1 + l2 + l3
                    log.info("Searching %s", comb)
                    courses = catalogo_search(cfg, comb)
                    self.process_courses(cfg, courses)
                    if len(courses) < CATALOGO_LIMIT:
                        continue

                    for n1 in NUMBERS:
                        comb = l1 + l2 + l3 + n1
                        log.info("Searching %s", comb)
                        courses = catalogo_search(cfg, comb)
                        self.process_courses(cfg, courses)
                        if len(courses) < CATALOGO_LIMIT:
                            continue

                        for n2 in NUMBERS:
                            comb = l1 + l2 + l3 + n1 + n2
                            log.info("Searching %s", comb)
                            courses = catalogo_search(cfg, comb)
                            self.process_courses(cfg, courses)

        log.info("Found %s courses", len(self.courses))
