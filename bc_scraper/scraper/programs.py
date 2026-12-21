import re
from html.parser import HTMLParser
from typing import Optional

from .request import get_text

PROGRAM_MISSING = "Programa de curso no disponible"
_HTML_TAG = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*(?:\s[^<>]*)?/?>")


class _ProgramParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.toogle = False
        self.text = ""

    def process(self, text):
        self.toogle = False
        self.text = ""
        self.feed(text)
        return self.text

    def handle_starttag(self, tag, attrs):
        if tag == "pre" and not self.toogle:
            self.toogle = True
            self.text = ""
        elif self.toogle:
            self.text += f"<{tag}>"

    def handle_endtag(self, tag):
        if tag == "pre" and self.toogle:
            self.toogle = False
        elif self.toogle:
            self.text += f"</{tag}>"

    def handle_data(self, data):
        if self.toogle:
            self.text += data


def get_program(cfg, initials):
    parser = _ProgramParser()
    query = (
        f"https://catalogo.uc.cl/index.php?tmpl=component&view=programa&sigla={initials}"
    )
    text = get_text(cfg, query)
    return parser.process(text)


def clean_program(html: str) -> Optional[str]:
    """Texto del programa sin etiquetas; None si Catálogo UC no tiene programa para la sigla."""
    program = _HTML_TAG.sub("", html).replace("\r\n", "\n").strip()
    if not program or program.startswith(PROGRAM_MISSING):
        return None
    return program
