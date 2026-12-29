import os
import traceback
from typing import Callable, Dict, Optional
import requests
from time import sleep
import logging
import hashlib
import json
import binascii


log = logging.getLogger("scraper")

TIMEOUT = 30  # segundos por request (configurable con cfg["timeout"])
# Marca de la página anti-bots que la UC antepone a algunos endpoints.
BOT_CHALLENGE_MARKER = "Verificación de Seguridad"


class BotChallengeError(Exception):
    """La UC respondió con su página de verificación anti-bots en vez de datos.

    Reintentar no sirve: la página se lee en un navegador, que sí pasa la verificación
    (quien usa la CLI puede entregar sus cookies en `.cred`; el servidor MCP, en `BC_COOKIES`).
    Solo se lanza con `cfg["raise-on-challenge"]` (servidor MCP); la CLI recibe
    la página como antes, sin cachearla, y sus parsers la leen como "sin datos".
    """


class ClientErrorPage(Exception):
    """Respuesta 4xx: se entrega como texto (igual que antes) pero no se cachea."""

    def __init__(self, status: int, text: str):
        super().__init__(f"HTTP {status}")
        self.text = text


class ServerError(Exception):
    """La UC respondió con un error 5xx: se reintenta y no se guarda en caché."""


class CutPageError(Exception):
    """La UC respondió una página cortada. Solo se lanza con `cfg["raise-on-bad-page"]`."""


cache = {}
cachefile = None

def load_cache():
    global cachefile
    
    if os.path.exists(".requestcache"):
        with open(".requestcache", 'r') as file:
            for line in file.readlines():
                c = json.loads(line)
                cache[c['key']] = c['resp']
    cachefile = open(".requestcache", 'a')


def add_to_cache(key: str, resp: str):
    cache[key] = resp
    if cachefile:
        json.dump({'key': key, 'resp': resp}, cachefile)
        cachefile.write('\n')
        cachefile.flush()


def get_text_raw(cfg, url: str, key: str, fetchtext: Callable[[], str],
                 open_url: Optional[str] = None):
    # `open_url` es la página que se puede abrir en un navegador (la URL de un POST, sin sus campos).
    # "refresh" ignora la caché al leer (p. ej. al reintentar una respuesta corta),
    # pero guarda la respuesta nueva.
    if not cfg.get("disable-cache") and not cfg.get("refresh"):
        # Una página anti-bots guardada por versiones anteriores no es un dato válido.
        if key in cache and BOT_CHALLENGE_MARKER not in cache[key][:5000]:
            log.info("request to %s hit cache", url)
            return cache[key]

    tries = cfg.get("tries", 10)
    last = None
    while True:
        try:
            try:
                resp, cacheable = fetchtext(), True
            except ClientErrorPage as page:
                # La verificación anti-bots puede llegar con 403: se reconoce más abajo.
                if cfg.get("raise-on-client-error") and BOT_CHALLENGE_MARKER not in page.text[:5000]:
                    raise  # si no, se leería como "sin secciones"
                resp, cacheable = page.text, False
            if BOT_CHALLENGE_MARKER in resp[:5000]:
                if cfg.get("raise-on-challenge"):
                    raise BotChallengeError(
                        "La UC respondió con su verificación anti-bots: abre "
                        f"{open_url or url} en un navegador y "
                        f"{'repite ahí la búsqueda' if open_url else 'lee ahí los datos'}; si no hay navegador "
                        "disponible, pide a una persona que abra ese enlace"
                        f"{', repita ahí la búsqueda' if open_url else ''} y copie lo que ve"
                    )
                log.warning("%s respondió con la verificación anti-bots de la UC", url)
                cacheable = False
            if cacheable and not cfg.get("disable-cache"):
                add_to_cache(key, resp)
            return resp
        except BotChallengeError:
            raise
        except Exception as err:
            last = err
            log.error(f"request to {url} failed:")
            log.error(traceback.format_exc())
            tries -= 1
            sleep(1)
            if tries > 0:
                log.info("retrying...")
            else:
                break
    raise Exception(f'too many tries to URL "{url}": {last}')


def make_key(obj) -> str:
    return binascii.hexlify(hashlib.blake2b(json.dumps(obj).encode(encoding='UTF-8')).digest()).decode("ascii")


def _body(resp: requests.Response) -> str:
    if resp.status_code >= 500:
        raise ServerError(f"HTTP {resp.status_code}")
    if resp.status_code >= 400:
        raise ClientErrorPage(resp.status_code, resp.text)
    return resp.text


def get_text(cfg, query: str) -> str:
    cookies = cfg.get("cookies")
    key = make_key({
        'm': 'get',
        'url': query,
        'cks': cookies,
    })

    def fetch():
        return _body(requests.get(query, headers={"Cookie": cookies},
                                  timeout=cfg.get("timeout", TIMEOUT)))

    return get_text_raw(cfg, query, key, fetch)


def get_page(cfg, url: str) -> str:
    """Una página de Catálogo UC, que siempre termina en `</html>`. Con `cfg["raise-on-bad-page"]`, si
    llega cortada se vuelve a pedir, y si sigue cortada es un error; sin la opción, se entrega igual."""
    resp = get_text(cfg, url)
    if cfg.get("raise-on-bad-page") and "</html>" not in resp:
        resp = get_text({**cfg, "refresh": True}, url)
        if "</html>" not in resp:
            raise CutPageError(f"Catálogo UC respondió una página cortada ({len(resp)} caracteres)")
    return resp


def post_text(cfg, url: str, form_params: Dict[str, str]):
    cookies = cfg.get("cookies")
    key = make_key({
        'm': 'post',
        'url': url,
        'cks': cookies,
        'prm': form_params,
    })

    def post():
        return _body(requests.post(url, data=form_params, headers={"Cookie": cookies},
                                   timeout=cfg.get("timeout", TIMEOUT)))

    return get_text_raw(cfg, f"{url} & {form_params}", key, post, open_url=url)
