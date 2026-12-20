#!/usr/bin/env python3
"""Config-driven scraper for Berlin landlord portals (v2).

Fixes over v1:
  * session warm-up: homepage GET first, cookies carried into the search request
  * autodiscover: when every candidate 404s or comes back empty, the homepage is
    crawled for search-looking links and each is tested for real cards
  * js fallback: kind=auto renders with Chromium via Playwright when the raw HTML
    carries zero listings
  * object links: the anchor inside the card wins; listing-page hrefs are
    rejected by ignore_href_re; detail_url_tpl rebuilds a direct URL from the id
  * retries per candidate with backoff; one portal failing never aborts the run

Failure policy: PortalError means the site said no, PortalEmpty means 200 with
zero listings (anti-bot or layout change), httpx.HTTPError means the network did.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import unicodedata
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

try:
    import fcntl
except ImportError:
    fcntl = None

log = logging.getLogger("portals")

PORTALS_PATH = Path(__file__).resolve().with_name("portals.json")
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


# ---------------------------------------------------------------- config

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


# ---------------------------------------------------------------- parsing

def _sels(spec: str) -> list[str]:
    return [s.strip() for s in (spec or "").split("|") if s.strip()]


def _pick(node, spec: str) -> str | None:
    for sel in _sels(spec):
        try:
            el = node.select_one(sel)
        except Exception:
            continue
        if el is not None:
            txt = el.get_text(" ", strip=True)
            if txt:
                return txt
    return None


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = s.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s).lower()


def _euro(text) -> int | None:
    """German price -> int. Handles 1.326,12 € / 894,48 € / 1200 €."""
    if not text:
        return None
    t = str(text).replace("\xa0", " ")
    pat = r"(\d{1,3}(?:\.\d{3})+|\d+)(?:,\d{1,2})?"
    m = re.search(pat + r"\s*(?:€|EUR)", t)
    if not m:
        m = re.search(r"(?:€|EUR)\s*" + pat, t)
    if not m:
        return None
    try:
        return int(float(m.group(1).replace(".", "")))
    except ValueError:
        return None


_WARM_RE = re.compile(
    r"(?:Warmmiete|Gesamtmiete|Miete\s+inkl\.?\s*NK)\s*:?\s*"
    r"((?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d{1,2})?)\s*(?:€|EUR)", re.I)
_WARM_BEFORE_RE = re.compile(
    r"((?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d{1,2})?)\s*(?:€|EUR)\s*"
    r"(?:Warmmiete|Gesamtmiete)\b", re.I)


def _warm_from_text(text: str) -> int | None:
    """Warm rent only: Warmmiete / Gesamtmiete / Miete inkl. NK."""
    t = (text or "").replace("\xa0", " ")
    m = _WARM_RE.search(t) or _WARM_BEFORE_RE.search(t)
    if not m:
        return None
    try:
        return int(float(m.group(1).replace(".", "").replace(",", ".")))
    except ValueError:
        return None


def _html_text(raw: str) -> str:
    soup = BeautifulSoup(raw or "", "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True))


_SUFFIX_RE = (
    r"(?i:straße|strasse|str\.|weg|allee|damm|platz|ring|gasse|ufer|chaussee|"
    r"steig|pfad|zeile|anger|promenade|brücke|bruecke|berg|feld|kamp|blick|"
    r"siedlung|viertel|tor|wall|deich|garten)"
)
_STANDALONE = (
    r"(?:Straße|Strasse|Weg|Allee|Damm|Platz|Ring|Gasse|Ufer|Chaussee|Steig|"
    r"Pfad|Zeile|Anger|Promenade|Brücke|Berg|Feld|Kamp|Blick|Siedlung|"
    r"Viertel|Tor|Wall|Deich|Garten)"
)
_WORD = r"[A-ZÄÖÜ][A-Za-zÄÖÜäöüß.-]*"
_HOUSE = r"(\d{1,4}(?:\s?[a-zA-Z](?![A-Za-z]))?(?:\s?[-–/]\s?\d{1,4}(?:\s?[a-zA-Z](?![A-Za-z]))?)?)"
_STREET_RE = re.compile(
    rf"\b((?:{_WORD}{_SUFFIX_RE}|(?:{_WORD}\s+)?{_STANDALONE}))\s+{_HOUSE}(?!\d)"
)


_STREET_NAME_RE = re.compile(rf"\b((?:{_WORD}{_SUFFIX_RE}|(?:{_WORD}\s+)?{_STANDALONE}))\b")


def extract_street(text: str, with_number: bool = True) -> str | None:
    """Pull a German street out of free text ("Stendaler Straße 73").
    with_number=False returns just the street name when no house number exists."""
    if not text:
        return None
    if with_number:
        m = _STREET_RE.search(text)
        if m:
            name = re.sub(r"\s+", " ", m.group(1)).strip()
            num = re.sub(r"\s+", " ", m.group(2)).strip()
            return f"{name} {num}"
        return None
    m = _STREET_NAME_RE.search(text)
    if not m:
        return None
    return re.sub(r"\s+", " ", m.group(1)).strip()



def _num(v, kind=float):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return kind(v)
    s = re.sub(r"[^\d.,]", "", str(v))
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return kind(float(s))
    except ValueError:
        return None


def _size_rooms(text) -> tuple[float | None, float | None]:
    t = text or ""
    size = rooms = None
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:m²|qm|m2)", t, re.I)
    if m:
        size = _num(m.group(1))
    m = (re.search(r"(\d+(?:[.,]\d+)?)\s*-?\s*(?:Zimmer|Zi\.)", t, re.I)
         or re.search(r"Zimmer\s*:?\s*(\d+(?:[.,]\d+)?)", t, re.I))
    if m:
        rooms = _num(m.group(1))
    if size is None:
        m = re.search(r"\b(\d+)\s+(\d+(?:[.,]\d+)?)\s*(?:m²|qm|m2)", t, re.I)
        if m:
            rooms = rooms if rooms is not None else _num(m.group(1))
            size = _num(m.group(2))
    return size, rooms


_BEZIRK_PLZ = {
    "Mitte": "10115 10117 10119 10178 10179 10551 10553 10555 10557 10559 "
             "10785 10787 13347 13349 13351 13353 13355 13357 13359",
    "Friedrichshain-Kreuzberg": "10243 10245 10247 10249 10961 10963 10965 "
                                "10967 10969 10997 10999",
    "Pankow": "10405 10407 10409 10435 10437 10439 13086 13088 13089 13125 "
              "13127 13129 13156 13158 13159 13187 13189",
    "Charlottenburg-Wilmersdorf": "10585 10587 10589 10623 10625 10627 10629 "
                                  "10707 10709 10711 10713 10715 10717 10719 "
                                  "10789 13627 14050 14052 14053 14055 14057 "
                                  "14059 14193 14197 14199",
    "Spandau": "13581 13583 13585 13587 13589 13591 13593 13595 13597 13599 "
               "13629 14089",
    "Steglitz-Zehlendorf": "12163 12165 12167 12169 12203 12205 12207 12209 "
                           "12247 12249 14109 14129 14163 14165 14167 14169 "
                           "14195",
    "Tempelhof-Schöneberg": "10777 10779 10781 10783 10823 10825 10827 10829 "
                            "12099 12101 12103 12105 12107 12109 12157 12159 "
                            "12161 12277 12279 12305 12307 12309",
    "Neukölln": "12043 12045 12047 12049 12051 12053 12055 12057 12059 12347 "
                "12349 12351 12353 12355 12357 12359",
    "Treptow-Köpenick": "12435 12437 12439 12459 12487 12489 12524 12526 "
                        "12527 12555 12557 12559 12587 12589",
    "Marzahn-Hellersdorf": "12619 12621 12623 12627 12629 12679 12681 12683 "
                           "12685 12687 12689",
    "Lichtenberg": "10315 10317 10318 10319 10365 10367 10369 13051 13053 "
                   "13055 13057 13059",
    "Reinickendorf": "13403 13405 13407 13409 13435 13437 13439 13465 13467 "
                     "13469 13503 13505 13507 13509",
}
BERLIN_PLZ_BEZIRK = {plz: name for name, plzs in _BEZIRK_PLZ.items()
                     for plz in plzs.split()}


def bezirk_for_plz(plz: str) -> str:
    return BERLIN_PLZ_BEZIRK.get(str(plz or "").strip(), "")


def district_from_plz(text) -> str:
    """PLZ -> Berlin Bezirk, e.g. "13125 Pankow"."""
    m = re.search(r"\b(1\d{4})\b", text or "")
    if not m:
        return ""
    bezirk = bezirk_for_plz(m.group(1))
    return f"{m.group(1)} {bezirk}" if bezirk else ""


def _has_bezirk(text: str) -> bool:
    f = _fold(text)
    return any(_fold(b) in f for b in _BEZIRK_PLZ)


def _district(text) -> str | None:
    t = text or ""
    m = re.search(r"\b(1\d{4})\s+Berlin(?:\s+([A-ZÄÖÜ][\wÄÖÜäöüß-]+))?", t)
    if m:
        plz = m.group(1)
        parts = [plz]
        extra = (m.group(2) or "").strip()
        bezirk = bezirk_for_plz(plz)
        if extra and extra in _BEZIRK_PLZ:
            parts.append(extra)
        elif bezirk:
            parts.append(bezirk)
        elif extra:
            parts.append(extra)
        return " ".join(parts)
    mapped = district_from_plz(t)
    return mapped or None


def _wbs_from_text(text) -> str:
    """WBS state from free text: "none", "required" or ""."""
    low = (text or "").lower()
    if not low:
        return ""
    if re.search(r"ohne\s+(?:wbs|wohnberechtigungsschein)|"
                 r"(?:kein|keinen|keiner)\s+(?:wbs|wohnberechtigungsschein)", low):
        return "none"
    if re.search(r"(?:wbs|wohnberechtigungsschein)[^.|]{0,30}"
                 r"(?:nicht erforderlich|nicht nötig|nicht notwendig|\bnein\b)", low):
        return "none"
    if re.search(r"\b(?:wbs|wohnberechtigungsschein)\b", low):
        return "required"
    return ""


def _is_listing_href(href: str, p: dict) -> bool:
    ig = p.get("ignore_href_re") or ""
    if ig and re.search(ig, href or ""):
        return True
    return False


def _card_href(card, p: dict) -> str | None:
    for attr in ("data-href", "data-url", "data-link", "data-detail-url"):
        try:
            v = card.get(attr)
        except Exception:
            v = None
        if v and str(v).startswith(("/", "http")):
            if not _is_listing_href(str(v), p):
                return str(v)
    href_re = re.compile(p.get("href_re") or ".", re.I)
    loose = None
    sels = _sels(p.get("link") or "a[href]")
    for sel in sels:
        try:
            els = card.select(sel)
        except Exception:
            continue
        for el in els:
            h = el.get("href")
            if not h or h.startswith("#") or h.startswith("javascript:"):
                continue
            if _is_listing_href(h, p):
                continue
            if href_re.search(h):
                return h
            if loose is None:
                loose = h
    return loose


def _detail_from_tpl(href: str, body: str, p: dict) -> str | None:
    tpl = p.get("detail_url_tpl") or ""
    if not tpl:
        return None
    m = re.search(p.get("id_re") or r"([0-9]{4,})", href or "")
    if not m:
        m = re.search(p.get("id_re") or r"([0-9]{4,})", body or "")
    if not m:
        return None
    try:
        return str(tpl).format(id=m.group(1))
    except (KeyError, IndexError, ValueError):
        return None


def _fallback_pairs(soup, p: dict) -> list[tuple]:
    href_re = p.get("href_re") or ""
    if not href_re:
        return []
    out, seen = [], set()
    rx = re.compile(href_re, re.I)
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        if href.startswith("#") or _is_listing_href(href, p):
            continue
        if not rx.search(href) or href in seen:
            continue
        node, best = a, None
        for _ in range(5):
            parent = node.parent
            if parent is None:
                break
            txt = parent.get_text(" ", strip=True)
            if len(txt) > 900:
                break
            if SIGNAL.search(txt):
                best = parent
            node = parent
        if best is None:
            continue
        seen.add(href)
        out.append((best, href))
    return out


def _extract_cards(soup, p: dict) -> list[tuple]:
    cards = []
    for sel in _sels(p.get("card") or ""):
        try:
            nodes = soup.select(sel)
        except Exception:
            continue
        if nodes:
            cards = nodes
            break
    pairs = []
    if cards:
        for card in cards:
            href = _card_href(card, p)
            if href:
                pairs.append((card, href))
        if pairs:
            return pairs
    return _fallback_pairs(soup, p)


def _make_key(name: str, href: str, p: dict) -> str:
    m = re.search(p.get("id_re") or r"([0-9]{4,})", href)
    if m:
        return f"portal:{name}:{m.group(1)}"
    return f"portal:{name}:{hashlib.sha1(href.encode()).hexdigest()[:12]}"


def _parse_html(name: str, text: str, page_url: str, p: dict) -> list[dict]:
    soup = BeautifulSoup(text, "html.parser")
    out = []
    for card, href in _extract_cards(soup, p):
        if href.startswith("#"):
            continue
        absolute = urljoin(page_url, href)
        if not absolute.startswith("http"):
            continue
        if absolute.split("#")[0].rstrip("/") == page_url.split("#")[0].rstrip("/"):
            continue
        body = card.get_text(" ", strip=True)
        if len(body) < 15:
            continue
        title = _pick(card, p.get("title") or "")
        if not title:
            anchor = card if getattr(card, "name", "") == "a" else card.select_one("a[href]")
            title = (anchor.get_text(" ", strip=True) if anchor is not None else "") or body[:80]
        size, rooms = _size_rooms(" ".join(filter(None, [
            _pick(card, p.get("size") or ""),
            _pick(card, p.get("rooms") or ""),
            body,
        ])))
        price = _euro(_pick(card, p.get("price") or "") or "") or _euro(body)
        district = _pick(card, p.get("district") or "") or _district(body)
        if not district:
            plzs = re.findall(r"\b(\d{5})\b", body)
            berlin_plz = any(re.match(r"^(?:1[0-3]\d{3}|14[01]\d{2})$", z)
                             for z in plzs)
            district = "" if plzs and not berlin_plz else "Berlin"
        street = extract_street(" ".join(filter(None, [title, district, body])))
        wbs = _wbs_from_text(body) or str(p.get("wbs_default") or "")
        out.append({
            "key": _make_key(name, href, p),
            "source": name,
            "title": title[:180],
            "url": absolute,
            "price": price,
            "size": size,
            "rooms": rooms,
            "district": district[:80],
            "body": body[:MAX_BODY],
            "street": street,
            "developer": p.get("developer") or name,
            "wbs": wbs,
        })
    return out


def _walk(obj, path: str):
    cur = obj
    for part in (path or "").split("."):
        if not part:
            continue
        m = re.match(r"([^\[\]]+)((?:\[\d+\])*)$", part)
        if not m:
            return None
        key, idx = m.group(1), m.group(2)
        cur = cur.get(key) if isinstance(cur, dict) else None
        for i in re.findall(r"\[(\d+)\]", idx):
            if not isinstance(cur, list):
                return None
            n = int(i)
            cur = cur[n] if n < len(cur) else None
        if cur is None:
            return None
    return cur


def _next_data(text: str):
    tag = BeautifulSoup(text, "html.parser").find("script", id="__NEXT_DATA__")
    if not tag or not tag.string:
        return None
    try:
        return json.loads(tag.string)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- render

def _pw_render(url: str, p: dict) -> str:
    from playwright.sync_api import sync_playwright
    headers = dict(BASE_HEADERS)
    headers.update(p.get("headers") or {})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(
            user_agent=headers["User-Agent"],
            locale="de-DE",
            viewport={"width": 412, "height": 915},
        )
        page = ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3500)
        html = page.content()
        browser.close()
        return html


async def _render(url: str, p: dict, dl: Deadline) -> str:
    if os.environ.get("PORTAL_PW", "0") != "1":
        raise PortalError("playwright disabled (set PORTAL_PW=1)")
    if dl.expired():
        raise PortalError("deadline hit before render")
    try:
        import playwright  # noqa: F401
    except ImportError as exc:
        raise PortalError("playwright not installed") from exc
    return await asyncio.to_thread(_pw_render, url, p)


# ---------------------------------------------------------------- fetch

async def _warmup(http, p: dict, dl: Deadline):
    home = p.get("home") or p.get("discover_from") or ""
    if not home:
        return
    try:
        await http.get(home, headers=BASE_HEADERS, timeout=dl.timeout(REQUEST_TIMEOUT),
                       follow_redirects=True)
    except httpx.HTTPError:
        log.info("warmup failed for %s", home)


def _candidates(p: dict, cached_url: str | None = None) -> list[str]:
    out: list[str] = []
    for u in [p.get("url"), cached_url, *(p.get("url_candidates") or [])]:
        if u and str(u) not in out:
            out.append(str(u))
    return out


def _json_ads(name: str, items: list, p: dict, page_url: str) -> list[dict]:
    """Map API items to ad dicts using p["map"] (field -> dotted path in item)."""
    m = p.get("map") or {}
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if any(_walk(it, f) for f in (p.get("skip_flags") or []) if f):
            continue

        def g(field):
            path = m.get(field) or ""
            return _walk(it, path) if path else None

        ident = g("id")
        link = g("url")
        tpl = p.get("url_tpl") or ""
        if not link and tpl and ident not in (None, ""):
            try:
                link = str(tpl).format(
                    id=quote(str(ident), safe=""),
                    slug=quote(str(g("slug") or ident), safe=""))
            except (KeyError, IndexError, ValueError):
                link = ""
        if not link:
            continue
        url = urljoin(page_url, str(link))
        if not url.startswith("http"):
            continue
        title = str(g("title") or "Immobilie")
        body = str(g("body") or "")
        extra = []
        for f in p.get("body_extra") or []:
            val = _walk(it, f) if f else None
            if val not in (None, ""):
                extra.append(f"{f.split('.')[-1]}: {val}")
        if extra:
            body = (body + " " + " ".join(extra)).strip()
        text = f"{title} {body}"
        district = str(g("district") or "").strip()
        if re.fullmatch(r"\d{5}", district):
            district = _district(district) or district
        elif district and not _has_bezirk(district):
            mapped = _district(text)
            if mapped:
                district = f"{district}, {mapped}"
        if not district:
            district = _district(text) or "Berlin"
        raw_price = g("price")
        price = _num(raw_price, int) if raw_price is not None else None
        if price is None:
            price = _euro(str(raw_price or ""))
        if ident in (None, ""):
            ident = hashlib.sha1(url.encode()).hexdigest()[:12]
        wbs = ""
        wbs_raw = g("wbs")
        if isinstance(wbs_raw, bool):
            wbs = "required" if wbs_raw else "none"
        elif wbs_raw not in (None, ""):
            ws = str(wbs_raw).strip().lower()
            if ws in ("1", "true", "ja", "yes", "required", "erforderlich"):
                wbs = "required"
            elif ws in ("0", "false", "nein", "no", "none"):
                wbs = "none"
            else:
                wbs = "unknown"
        if not wbs:
            wbs = _wbs_from_text(text) or str(p.get("wbs_default") or "")
        street = str(g("street") or "").strip() if m.get("street") else ""
        if not street:
            street = extract_street(text)
        out.append({
            "key": f"portal:{name}:{ident}",
            "source": name,
            "title": title[:180],
            "url": url,
            "price": price,
            "size": _num(g("size")),
            "rooms": _num(g("rooms")),
            "district": district[:80],
            "body": body[:MAX_BODY],
            "street": street,
            "developer": p.get("developer") or name,
            "wbs": wbs,
        })
    return out


def _parse_page(name: str, text: str, url: str, p: dict) -> list[dict]:
    kind = p.get("kind") or "html"
    if kind == "html" or kind == "auto" or kind == "pw":
        return _parse_html(name, text, url, p)
    if kind == "json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PortalError(f"{name}: response is not JSON") from exc
    else:
        data = _next_data(text)
        if data is None:
            raise PortalError(f"{name}: no __NEXT_DATA__")
    items = _walk(data, p.get("items") or "") or []
    if not isinstance(items, list):
        return []
    if p.get("map"):
        return _json_ads(name, items, p, url)
    return items


async def _apply_detail_prices(http, name: str, ads: list[dict], p: dict,
                               dl: Deadline,
                               cache: dict | None = None) -> None:
    """Use the warm rent from each detail page (list APIs often give cold
    rent). If the warm rent cannot be read, the price stays empty.
    For portals with wbs_detail_text also read the WBS requirement from the
    same page (empty string when the page does not state it).
    cache[portal][url] = [cold_price, warm_price, wbs]: the detail page is
    opened again only for a new ad or when the cold price in the list changed."""
    headers = dict(BASE_HEADERS)
    headers.update(p.get("headers") or {})
    headers["Accept"] = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                         "*/*;q=0.8")
    pcache = None
    if isinstance(cache, dict):
        node = cache.get(name)
        pcache = node if isinstance(node, dict) else {}
        cache[name] = pcache
        current = {str(ad.get("url") or "") for ad in ads}
        for u in list(pcache):
            if u not in current:
                pcache.pop(u, None)
    sem = asyncio.Semaphore(5)
    want_wbs = bool(p.get("wbs_detail_text"))

    async def one(ad: dict) -> None:
        url = str(ad.get("url") or "")
        cold = ad.get("price")
        if pcache is not None and cold is not None:
            hit = pcache.get(url)
            if (isinstance(hit, (list, tuple)) and len(hit) == 3
                    and hit[0] == cold and isinstance(hit[1], int)
                    and hit[1] > 0):
                ad["price"] = hit[1]
                if want_wbs and hit[2]:
                    ad["wbs"] = hit[2]
                return
        warm = None
        wbs = ""
        async with sem:
            for attempt in range(2):
                if dl.expired():
                    break
                try:
                    await asyncio.sleep(0.1)
                    r = await http.get(url, headers=headers,
                                       timeout=dl.timeout(REQUEST_TIMEOUT),
                                       follow_redirects=True)
                    if r.status_code == 200:
                        text = _html_text(r.text)
                        warm = _warm_from_text(text)
                        if want_wbs:
                            wbs = _wbs_from_text(text)
                        if warm is not None:
                            break
                except httpx.HTTPError as exc:
                    log.info("%s detail price net: %s", ad.get("source"),
                             type(exc).__name__)
                await asyncio.sleep(0.8 + attempt)
        ad["price"] = warm
        if want_wbs and wbs:
            ad["wbs"] = wbs
        if pcache is not None and warm is not None and cold is not None:
            pcache[url] = [cold, warm, wbs]

    await asyncio.gather(*(one(ad) for ad in ads))


async def _fetch_one(http, name: str, base_url: str, p: dict,
                     dl=NULL_DL, cache: dict | None = None) -> list[dict]:
    headers = dict(BASE_HEADERS)
    headers["Referer"] = p.get("home") or base_url
    headers.update(p.get("headers") or {})
    if p.get("token_url"):
        turl = str(p["token_url"])
        try:
            tr = await http.get(turl,
                                 headers={**BASE_HEADERS, "Accept": "application/json",
                                          "Referer": p.get("home") or base_url},
                                 timeout=dl.timeout(REQUEST_TIMEOUT),
                                 follow_redirects=True)
        except httpx.HTTPError as exc:
            raise httpx.HTTPError(f"{name}: token {type(exc).__name__}") from exc
        if tr.status_code != 200:
            raise PortalError(f"{name}: token HTTP {tr.status_code}")
        try:
            token = str((tr.json() or {}).get("token") or "")
        except ValueError:
            token = ""
        if not token:
            raise PortalError(f"{name}: empty token")
        if p.get("token_header"):
            headers[str(p["token_header"])] = token
    pages = max(1, int(p.get("pages") or 1))
    out: list[dict] = []
    rendered = False
    for page in range(1, pages + 1):
        if dl.expired():
            raise PortalError(f"{name}: deadline before page {page}")
        if page == 1:
            url = base_url
        else:
            tpl = p.get("page_url") or ""
            if not tpl:
                break
            size = int(p.get("page_size") or 0)
            url = str(tpl).format(page=page,
                                  offset=(page - 1) * size if size else "")
        text = None
        try:
            if (p.get("method") or "GET").upper() == "POST":
                r = await http.post(url, headers=headers,
                                    json=p.get("post_json") or {},
                                    timeout=dl.timeout(REQUEST_TIMEOUT),
                                    follow_redirects=True)
            else:
                r = await http.get(url, headers=headers,
                                   timeout=dl.timeout(REQUEST_TIMEOUT),
                                   follow_redirects=True)
            if r.status_code != 200:
                raise PortalError(f"{name} HTTP {r.status_code} ({url})")
            text = r.text
        except httpx.HTTPError as exc:
            raise httpx.HTTPError(f"{name}: {type(exc).__name__} on {url}") from exc
        ads = _parse_page(name, text, url, p)
        if not ads and (p.get("kind") in ("auto", "pw")) and not rendered:
            rendered = True
            try:
                html = await _render(url, p, dl)
            except PortalError as exc:
                log.info("%s: render skipped (%s)", name, exc)
                html = None
            if html:
                ads = _parse_page(name, html, url, p)
        if page > 1 and not ads:
            break
        out.extend(ads)
        if page < pages:
            await asyncio.sleep(float(p.get("delay") or 1.2) + random.random() * 0.6)
    seen, uniq = set(), []
    for ad in out:
        if not isinstance(ad, dict) or not ad.get("key"):
            continue
        if ad["key"] in seen:
            continue
        seen.add(ad["key"])
        uniq.append(ad)
    if not uniq:
        raise PortalEmpty(f"{name}: 200 OK, zero listings ({base_url})")
    if p.get("detail_price"):
        await _apply_detail_prices(http, name, uniq, p, dl, cache)
    return uniq


async def _quick_count(http, name: str, url: str, p: dict, dl=NULL_DL) -> int:
    try:
        r = await http.get(url, headers=BASE_HEADERS, timeout=dl.timeout(REQUEST_TIMEOUT),
                           follow_redirects=True)
    except httpx.HTTPError:
        return -1
    if r.status_code != 200:
        return -2
    try:
        return len(_parse_page(name, r.text, url, p))
    except Exception:
        return -3


async def autodiscover(http, name: str, p: dict, dl: Deadline) -> str | None:
    """Crawl the homepage for search-looking links, test each, return the first
    that yields cards. Used when every configured candidate is dead."""
    home = p.get("home") or p.get("discover_from") or ""
    if not home:
        return None
    try:
        r = await http.get(home, headers=BASE_HEADERS, timeout=dl.timeout(REQUEST_TIMEOUT),
                           follow_redirects=True)
    except httpx.HTTPError as exc:
        log.warning("%s autodiscover home failed: %s", name, exc)
        return None
    if r.status_code != 200:
        return None
    soup = BeautifulSoup(r.text, "html.parser")
    host = urlparse(str(r.url)).netloc
    cands, seen = [], set()
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        txt = a.get_text(" ", strip=True)
        if not href or href.startswith("#"):
            continue
        if not (SEARCH_HINTS.search(href) or SEARCH_HINTS.search(txt)):
            continue
        if SKIP_HINTS.search(href) or SKIP_HINTS.search(txt):
            continue
        url = urljoin(str(r.url), href)
        if urlparse(url).netloc != host or url in seen:
            continue
        seen.add(url)
        cands.append(url)
    log.info("%s autodiscover: %d candidates from %s", name, len(cands), home)
    tested = 0
    for url in cands:
        if dl.expired() or tested >= AUTODISCOVER_MAX:
            break
        tested += 1
        n = await _quick_count(http, name, url, p, dl)
        log.info("%s autodiscover: %s -> %s cards", name, url, n)
        if n > 0:
            return url
        await asyncio.sleep(0.6)
    return None


async def fetch(http, name: str, p: dict | None = None,
                cached_url: str | None = None,
                dl=NULL_DL, cache: dict | None = None) -> tuple[list[dict], str]:
    p = p or get(name)
    cands = _candidates(p, cached_url)
    if not cands and not (p.get("home") or p.get("discover_from")):
        raise PortalError(f"{name}: no url and no home in portals.json")
    errors: list[str] = []
    empty_hit = False
    retries = max(1, int(p.get("retries") or 2))
    await _warmup(http, p, dl)
    for base_url in cands:
        if dl.expired():
            errors.append("deadline hit")
            break
        for attempt in range(retries):
            try:
                ads = await _fetch_one(http, name, base_url, p, dl, cache)
                return ads, base_url
            except PortalEmpty as exc:
                empty_hit = True
                errors.append(str(exc))
                break
            except httpx.HTTPError as exc:
                errors.append(f"{base_url}: {type(exc).__name__}")
            except PortalError as exc:
                msg = str(exc)
                errors.append(msg)
                if re.search(r"HTTP 5\d\d", msg):
                    await asyncio.sleep(1.0 + attempt * 1.5)
                    continue
                break
            await asyncio.sleep(1.0 + attempt * 1.5)
    if not dl.expired():
        found = await autodiscover(http, name, p, dl)
        if found:
            try:
                ads = await _fetch_one(http, name, found, p, dl, cache)
                return ads, found
            except (PortalError, PortalEmpty, httpx.HTTPError) as exc:
                errors.append(f"autodiscover {found}: {exc}")
    detail = " | ".join(errors[:5])
    if empty_hit:
        raise PortalEmpty(f"{name}: all candidates empty: {detail}")
    raise PortalError(f"{name}: all candidates failed: {detail}")


# ---------------------------------------------------------------- probe

async def probe(name: str, show: int = 2):
    p = get(name)
    print(f"=== {name} :: kind={p.get('kind')} home={p.get('home')}")
    if not _candidates(p):
        print("  нет ни url, ни url_candidates")
        return
    headers = dict(BASE_HEADERS)
    headers.update(p.get("headers") or {})
    async with httpx.AsyncClient(follow_redirects=True, timeout=REQUEST_TIMEOUT) as http:
        r = None
        for cand in _candidates(p):
            try:
                r = await http.get(cand, headers=headers, follow_redirects=True)
            except httpx.HTTPError as exc:
                print(f"  {cand} -> HTTPError {type(exc).__name__}")
                continue
            print(f"  {cand} -> HTTP {r.status_code} final={r.url}")
            if r.status_code == 200:
                break
        if r is None or r.status_code != 200:
            print("  ни один кандидат не отдал 200 — пробую autodiscover")
            found = await autodiscover(http, name, p, NULL_DL)
            print("  autodiscover:", found or "ничего не нашлось")
            return
    soup = BeautifulSoup(r.text, "html.parser")
    pairs = _extract_cards(soup, p)
    print(f"  карточек: {len(pairs)}   ссылок: {len({h for _, h in pairs})}")
    for _, href in pairs[:20]:
        print("    " + href[:140])
    for card, href in pairs[:show]:
        print(f"  --- {href}")
        print("  " + card.get_text(" ", strip=True)[:400])


async def probe_all():
    for name in names():
        try:
            await probe(name, show=0)
        except Exception as exc:
            print(f"=== {name} :: ERROR {exc}")
        print()


async def doctor():
    """One screen per portal: candidates, statuses, autodiscover result."""
    async with httpx.AsyncClient(follow_redirects=True, timeout=REQUEST_TIMEOUT) as http:
        for name in names():
            p = get(name)
            if not p.get("enabled"):
                print(f"--- {name} (выкл)")
                continue
            print(f"--- {name} kind={p.get('kind')}")
            for cand in _candidates(p):
                n = await _quick_count(http, name, cand, p, NULL_DL)
                print(f"    {cand} -> {n}")
            found = await autodiscover(http, name, p, NULL_DL)
            print(f"    autodiscover -> {found or 'нет'}")


if __name__ == "__main__":
    import sys
    mode = sys.argv[1] if len(sys.argv) > 1 else "probe-all"
    target = sys.argv[2] if len(sys.argv) > 2 else ""
    if mode == "doctor":
        asyncio.run(doctor())
    elif mode == "probe" and target:
        asyncio.run(probe(target))
    else:
        asyncio.run(probe_all())
