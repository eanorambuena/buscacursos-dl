from html import unescape
from html.parser import HTMLParser
from time import sleep
from .request import post_text
import logging
from typing import List, Dict, Tuple, Union, Optional

log = logging.getLogger("scraper")

# Celda «Descripción» de la lista: una tabla oculta con <strong>etiqueta:</strong> y <span>valor</span>.
_DESCRIPTION_LABELS = {"Nombre en inglés:": "english_name", "Descripción:": "description"}
_NO_RESULTS = "No hubo resultados"


class _CatalogoParser(HTMLParser):
    first: bool
    nested: int
    text: str
    cols: List[str]
    courses: List[Dict[str, Union[str, bool, int]]]
    extra: Dict[str, str]

    def __init__(self):
        super().__init__()
        self.first = True
        self.nested = 0
        self.text = ""
        self.cols = []
        self.courses = []
        self.extra = {}
        self.label: Optional[str] = None  # texto del <strong> que se está leyendo
        self.value: Optional[str] = None  # texto del <span> que se está leyendo
        self.last_label = ""

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        if tag in ("tr", "td"):
            self.label = self.value = None
            if self.nested == 0:
                self.text = ""
                self.cols = []
                self.extra = {}
            self.nested += 1
        elif self.nested > 2 and tag == "strong":
            self.label = ""
        elif self.nested > 2 and tag == "span":
            self.value = ""
        elif self.value is not None and tag == "br":
            self.value += "\n"
        elif self.value is not None:  # Catálogo UC usa <...> como comillas: "la <Comedia> de Dante"
            self.value += unescape(self.get_starttag_text())

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        self.handle_starttag(tag, attrs)
        if tag in ("tr", "td", "strong", "span"):  # los demás no se cierran: <BR/> es un salto, no dos
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str):
        if tag == "br" and self.value is not None:  # </BR>: el navegador lo toma como <br>
            self.value += "\n"
        elif tag == "strong" and self.label is not None:
            self.last_label, self.label = self.label.strip(), None
        elif tag == "span" and self.value is not None:
            key = _DESCRIPTION_LABELS.get(self.last_label)
            if key:
                self.extra[key] = "\n".join(line.strip() for line in self.value.replace("\r\n", "\n")
                                            .replace("\r", "\n").strip().split("\n"))
            self.value = None
        elif tag in ("tr", "td"):
            # Un <strong> o <span> sin cerrar no se come las celdas siguientes.
            self.label = self.value = None
            if self.nested == 2:
                self.cols.append(self.text)
                self.text = ""
            elif self.nested == 1:
                if self.first:
                    self.first = False
                else:
                    self.process_course()
            self.nested -= 1
        elif self.value is not None:  # el cierre de un <...> del texto (HTMLParser lo da en minúsculas)
            self.value += f"</{tag}>"

    def handle_data(self, data: str):
        if self.label is not None:
            self.label += data
        elif self.value is not None:
            self.value += data
        elif self.nested == 2:
            data = data.strip()
            self.text += data

    def process_course(self):
        course = {
            "school": self.cols[0],
            "initials": self.cols[1],
            "name": self.cols[2],
            "level": self.cols[3],
            "credits": int(self.cols[4]),
            "relevance": self.cols[5],
            **self.extra,
        }

        self.courses.append(course)


def _parse(resp: str, strict: bool) -> Tuple[List[Dict[str, Union[str, bool, int]]], bool]:
    """Los ramos de la página, y si llegó entera (sin ramos, Catálogo UC dice que no hay)."""
    parser = _CatalogoParser()
    try:
        parser.feed(resp)
    except (IndexError, ValueError):  # una tabla que no es la de ramos
        if strict:
            return [], False
        raise
    return parser.courses, "</html>" in resp and (bool(parser.courses) or _NO_RESULTS in resp)


# Search
def catalogo_search(cfg, query: str, name: str = ""):
    strict = bool(cfg.get("raise-on-bad-page"))
    url = f"https://catalogo.uc.cl/index.php?Itemid=378"
    params = {
        "cod_unidad_academ": "",
        "sigla": query,
        "nom_curso": name,
        "nivel": "",
        "vigencia": "2",
        "Buscar": "Buscar",
        "option": "com_catalogo",
        "view": "cursoslist",
        "Itemid": "378",
    }
    resp = post_text(cfg, url, params)
    courses, whole = _parse(resp, strict) if len(resp) >= 1000 else ([], False)

    # Check valid response
    for attempt in range(1, max(2, cfg.get("tries", 2)) if strict else 2):
        if whole or not strict and len(resp) >= 1000:
            break
        log.warn("Too many request prevention")
        sleep(5 * attempt)
        resp = post_text({**cfg, "refresh": True}, url, params)
        courses, whole = _parse(resp, strict)

    if strict and not whole:  # cortada o de error: no es "sin resultados"
        raise Exception("Catálogo UC respondió algo que no es una lista de ramos completa "
                        f"({len(resp)} caracteres) al buscar {f'{query} {name}'.strip()!r}")
    return courses
