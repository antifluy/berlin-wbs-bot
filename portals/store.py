"""portals.json load/save, portal list, toggles and the Deadline helper."""
from __future__ import annotations

from pathlib import Path
import json
import logging
import os
import re


try:
    import fcntl
except ImportError:
    fcntl = None


log = logging.getLogger("portals")


PORTALS_PATH = Path(__file__).resolve().parent.parent / "portals.json"


PORTALS_LOCK = PORTALS_PATH.with_suffix(".lock")


DEFAULTS = {
    "enabled": False,
    "kind": "html",
    "home": "",
    "url": "",
    "url_candidates": [],
    "page_url": "",
    "pages": 1,
    "card": "",
    "link": "a[href]",
    "title": "h2|h3|h4",
    "price": "",
    "size": "",
    "rooms": "",
    "district": "",
    "href_re": "",
    "ignore_href_re": "",
    "detail_url_tpl": "",
    "id_re": r"([0-9]{4,})",
    "delay": 1.2,
    "headers": {},
    "retries": 2,
    "token_url": "",
    "token_header": "",
    "page_size": 0,
    "wbs_default": "",
    "detail_price": False,
    "wbs_detail_text": False,
}


BASE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"),
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.6",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}


SIGNAL = re.compile(r"(€|EUR|m²|Zimmer|Zi\.)", re.I)


SEARCH_HINTS = re.compile(
    r"(immobil|wohnung|miet|suche|angebot|objekt|apartment|freie|bestand)", re.I)


SKIP_HINTS = re.compile(
    r"(login|kontakt|impressum|datenschutz|cookie|agb|karriere|presse|"
    r"mein[-_]?konto|bewerbung|newsletter)", re.I)


HASH_RE = re.compile(r"[a-zA-Zа-яА-Я]{3,}")


MAX_BODY = 4000


REQUEST_TIMEOUT = 15


AUTODISCOVER_MAX = 6


class PortalError(RuntimeError):
    """Site answered, but not with anything usable."""


class PortalEmpty(RuntimeError):
    """200 OK and a parsable page with zero listings."""


class Deadline:
    def __init__(self, seconds: float):
        import time
        self._end = time.monotonic() + seconds

    def left(self) -> float:
        import time
        return self._end - time.monotonic()

    def expired(self) -> bool:
        return self.left() <= 0.5

    def timeout(self, cap: float) -> float:
        return max(1.0, min(cap, self.left()))


class NullDeadline:
    def left(self) -> float:
        return 1e9

    def expired(self) -> bool:
        return False

    def timeout(self, cap: float) -> float:
        return cap


NULL_DL = NullDeadline()


def load() -> dict:
    if not PORTALS_PATH.exists():
        return {}
    try:
        return json.loads(PORTALS_PATH.read_text(encoding="utf-8")).get("portals") or {}
    except json.JSONDecodeError as exc:
        log.warning("portals.json broken: %s", exc)
        return {}


def save(data: dict):
    tmp = PORTALS_PATH.with_suffix(f".json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"portals": data}, indent=2, ensure_ascii=False),
                   encoding="utf-8")
    tmp.replace(PORTALS_PATH)


def get(name: str) -> dict:
    p = dict(DEFAULTS)
    p.update(load().get(name) or {})
    return p


def names() -> list[str]:
    return sorted(load())


def enabled_names() -> list[str]:
    data = load()
    return [n for n in sorted(data) if (data[n] or {}).get("enabled")]


def toggle_intent(name: str, flag: bool) -> bool:
    return name in load()


def apply_toggles(state: dict) -> list[str]:
    intents = state.get("portal_toggles") or {}
    if not intents:
        return []
    lock_fh = None
    if fcntl is not None:
        lock_fh = PORTALS_LOCK.open("a+", encoding="utf-8")
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
    try:
        data = load()
        changed = []
        for name, flag in list(intents.items()):
            if name in data:
                if bool(data[name].get("enabled")) != bool(flag):
                    data[name]["enabled"] = bool(flag)
                    changed.append(name)
            intents.pop(name, None)
        if changed:
            save(data)
        return changed
    finally:
        if lock_fh is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()
