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


KINDS = ("html", "json", "auto", "pw", "next")


def load() -> dict:
    if not PORTALS_PATH.exists():
        return {}
    try:
        raw = json.loads(PORTALS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("portals.json broken: %s", exc)
        return {}
    data = raw.get("portals") if isinstance(raw, dict) else None
    if not isinstance(data, dict):
        log.warning("portals.json: 'portals' must be an object; ignored")
        return {}
    out = {}
    for name, conf in data.items():
        if isinstance(conf, dict):
            out[str(name)] = conf
        else:
            log.warning("portals.json: portal %r is not an object; skipped", name)
    return out


def config_problems(data: dict | None = None) -> list[str]:
    """Check the structure of portals.json; return human-readable problems."""
    if data is None:
        if not PORTALS_PATH.exists():
            return ["portals.json is missing"]
        try:
            raw = json.loads(PORTALS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return [f"portals.json unreadable: {exc}"]
        if not isinstance(raw, dict) or not isinstance(raw.get("portals"), dict):
            return ["portals.json: 'portals' must be an object"]
        portals_data = raw["portals"]
    else:
        portals_data = data
    if not isinstance(portals_data, dict):
        return ["portals.json: 'portals' must be an object"]
    problems: list[str] = []
    for name in sorted(portals_data):
        p = portals_data[name]
        if not isinstance(p, dict):
            problems.append(f"{name}: portal settings must be an object")
            continue
        if not isinstance(p.get("enabled", False), bool):
            problems.append(f"{name}: enabled must be true or false")
        kind = p.get("kind", "html")
        if kind not in KINDS:
            problems.append(f"{name}: kind must be one of {', '.join(KINDS)}")
        pages = p.get("pages", 1)
        if (isinstance(pages, bool) or not isinstance(pages, int)
                or not (1 <= pages <= 20)):
            problems.append(f"{name}: pages must be an integer 1..20")
        if "url" in p and not isinstance(p["url"], str):
            problems.append(f"{name}: url must be a string")
        cands = p.get("url_candidates", [])
        if not isinstance(cands, list) or any(not isinstance(u, str) for u in cands):
            problems.append(f"{name}: url_candidates must be a list of strings")
        for key in ("href_re", "ignore_href_re", "id_re"):
            pattern = p.get(key)
            if pattern in (None, ""):
                continue
            if not isinstance(pattern, str):
                problems.append(f"{name}: {key} must be a string")
                continue
            try:
                re.compile(pattern)
            except re.error as exc:
                problems.append(f"{name}: {key} is not a valid regex ({exc})")
        for key in ("map", "headers", "post_json"):
            if key in p and not isinstance(p[key], dict):
                problems.append(f"{name}: {key} must be an object")
        for key in ("body_extra", "skip_flags"):
            val = p.get(key, [])
            if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
                problems.append(f"{name}: {key} must be a list of strings")
        if p.get("enabled") is True:
            has_url = bool(p.get("url")) or bool(cands)
            has_home = bool(p.get("home")) or bool(p.get("discover_from"))
            if not (has_url or has_home):
                problems.append(f"{name}: enabled portal needs url, url_candidates or home")
            if kind in ("json", "next") and not isinstance(p.get("map"), dict):
                problems.append(f"{name}: kind {kind} needs a map object")
            if kind in ("html", "auto", "pw") and not str(p.get("card") or "").strip():
                problems.append(f"{name}: kind {kind} needs a card selector")
    return problems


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
    """Apply the on/off switches saved in state to portals.json.

    The switches stay in state (state["portal_toggles"]), so portal
    definitions always come from the public portals.json and only the
    enabled flag is overridden at runtime."""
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
            node = data.get(name)
            if isinstance(node, dict) and bool(node.get("enabled")) != bool(flag):
                node["enabled"] = bool(flag)
                changed.append(name)
        if changed:
            save(data)
        return changed
    finally:
        if lock_fh is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()
