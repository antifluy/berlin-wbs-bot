#!/usr/bin/env python3
"""Config-driven scraper for Berlin developer/landlord portals.

Selectors live in portals.json, not in Python: a broken portal gets fixed by
editing JSON from a phone. `--probe <name>` shows what the page really returns;
`--discover <name>` finds the live search URL when a portal moves.

Failure policy: one portal failing never aborts the run. Every fetch separates
"the site said no" (PortalError), "the network said no" (httpx.HTTPError) and
"the site said 200 with nothing in it" (PortalEmpty) — a captcha page looks
exactly like a quiet market if you only count results.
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
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

try:
    import fcntl
except ImportError:  # non-POSIX dev box; Actions runners are Linux
    fcntl = None

log = logging.getLogger("portals")

PORTALS_PATH = Path(__file__).resolve().with_name("portals.json")
PORTALS_LOCK = PORTALS_PATH.with_suffix(".lock")

DEFAULTS = {
    "enabled": False,
    "kind": "html",
    "url": "",
    "url_candidates": [],
    "discover_from": "",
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
    "id_re": r"([0-9]{4,})",
    "delay": 1.2,
    "headers": {},
}

BASE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"),
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.6",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

SIGNAL = re.compile(r"(€|EUR|m²|Zimmer|Zi\.)", re.I)
SEARCH_HINTS = re.compile(
    r"(immobil|wohnung|miet|suche|angebot|objekt|apartment|freie)", re.I)
API_HINTS = re.compile(
    r"""["'](https?://[^"'\\ <>]*(?:/api/|/rest/|/graphql|\.json)[^"'\\ <>]*)["']""",
    re.I)
MAX_BODY = 4000
REQUEST_TIMEOUT = 15


class PortalError(RuntimeError):
    """The site answered, but not with anything usable (4xx/5xx/wrong shape)."""


class PortalEmpty(RuntimeError):
    """200 OK and a parsable page, but zero listings. Usually anti-bot or a
    silently changed layout — a warning, never 'no flats on the market'."""


class Deadline:
    """Hard wall-clock budget. Every network loop asks it how long it may wait,
    so a single slow portal can't push the job past the cron interval."""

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
    """Validate a toggle request. The write happens later in apply_toggles,
    so a command handler never races the workflow's commit."""
    return name in load()


def apply_toggles(state: dict) -> list[str]:
    """Apply pending /portal intents to portals.json under an exclusive lock.
    Only this function writes portals.json."""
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
    if not text:
        return None
    t = str(text).replace("\xa0", " ")
    m = re.search(r"(\d{1,3}(?:\.\d{3})+|\d+)\s*(?:€|EUR)", t)
    if not m:
        m = re.search(r"(?:€|EUR)\s*(\d{1,3}(?:\.\d{3})+|\d+)", t)
    if not m:
        return None
    try:
        return int(m.group(1).replace(".", ""))
    except ValueError:
        return None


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
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*m²", t)
    if m:
        size = _num(m.group(1))
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:Zimmer|Zi\.)", t, re.I)
    if m:
        rooms = _num(m.group(1))
    return size, rooms


def _district(text) -> str | None:
    m = re.search(r"\b(1\d{4})\s+Berlin(?:\s+([A-ZÄÖÜ][\wÄÖÜäöüß-]+))?", text or "")
    if m:
        return " ".join(p for p in m.groups() if p)
    return None


def _card_href(card, p: dict) -> str | None:
    if getattr(card, "name", "") == "a" and card.get("href"):
        return card.get("href")
    for sel in _sels(p.get("link") or "") or ["a[href]"]:
        try:
            el = card.select_one(sel)
        except Exception:
            continue
        if el is not None and el.get("href"):
            return el.get("href")
    return None


def _fallback_pairs(soup, href_re: str) -> list[tuple]:
    """No usable card selector: grow each matching anchor to a text block."""
    if not href_re:
        return []
    out, seen = [], set()
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        if not re.search(href_re, href) or href in seen:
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
    return _fallback_pairs(soup, p.get("href_re") or "")


def _make_key(name: str, href: str, p: dict) -> str:
    m = re.search(p.get("id_re") or r"([0-9]{4,})", href)
    if m:
        return f"portal:{name}:{m.group(1)}"
    return f"portal:{name}:{hashlib.sha1(href.encode()).hexdigest()[:12]}"


def _parse_html(name: str, text: str, page_url: str, p: dict) -> list[dict]:
    soup = BeautifulSoup(text, "html.parser")
    out = []
    for card, href in _extract_cards(soup, p):
        absolute = urljoin(page_url, href)
        if not absolute.startswith("http"):
            continue
        if absolute.rstrip("/") == page_url.rstrip("/"):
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
        district = _pick(card, p.get("district") or "") or _district(body) or "Berlin"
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
        })
    return out


def _walk(obj, path: str):
    """Dotted path with indexing: 'a.b[0].c'."""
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


def _field(item, p: dict, key: str):
    path = p.get(key) or ""
    return _walk(item, path) if path else None


def _json_district(item, p: dict) -> str | None:
    """Walk district_fields in order, dedupe, keep up to three informative parts.
    address.city alone collapses every flat to 'Berlin', so it's last, not first."""
    parts: list[str] = []
    for path in (p.get("district_fields") or []):
        val = _walk(item, path)
        if val is None or isinstance(val, (dict, list)):
            continue
        s = str(val).strip()
        if not s or s in parts:
            continue
        parts.append(s)
        if len(parts) >= 3:
            break
    if not parts:
        single = _field(item, p, "district_field")
        if single:
            parts = [str(single)]
    return " ".join(parts) if parts else None


def _json_url(item, p: dict) -> str | None:
    """Absolute url_field wins; relative url_field and bare id both go through
    url_tpl with the leading slash stripped, so one code path, one format."""
    val = _field(item, p, "url_field")
    rid = _field(item, p, "id_field")
    tpl = p.get("url_tpl") or ""
    if val:
        s = str(val)
        if s.startswith("http"):
            return s
        if tpl:
            try:
                return str(tpl).format(id=s.lstrip("/"))
            except (KeyError, IndexError, ValueError):
                pass
        return s
    if rid is not None and tpl:
        try:
            return str(tpl).format(id=str(rid).lstrip("/"))
        except (KeyError, IndexError, ValueError):
            return None
    return None


def _parse_items(name: str, data, page_url: str, p: dict) -> list[dict]:
    items = _walk(data, p.get("items") or "") or []
    if not isinstance(items, list):
        raise PortalError(f"{name}: items path is not a list")
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url_val = _json_url(item, p)
        if not url_val:
            continue
        absolute = urljoin(page_url, url_val)
        if not absolute.startswith("http"):
            continue
        title = str(_field(item, p, "title_field") or "Immobilie")
        price = _num(_field(item, p, "price_field"), int)
        if price is None:
            price = _euro(_field(item, p, "price_field"))
        size = _num(_field(item, p, "size_field"))
        rooms = _num(_field(item, p, "rooms_field"))
        district = _json_district(item, p) or "Berlin"
        body = json.dumps(item, ensure_ascii=False)[:MAX_BODY]
        out.append({
            "key": _make_key(name, absolute, p),
            "source": name,
            "title": title[:180],
            "url": absolute,
            "price": price,
            "size": size,
            "rooms": rooms,
            "district": district[:80],
            "body": body,
        })
    return out


# ---------------------------------------------------------------- fetch

def _decode_json(text: str, where: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        head = (text or "")[:120].replace("\n", " ")
        raise PortalError(f"{where}: not JSON ({exc}); starts with {head!r}") from exc


def _candidates(p: dict, cached_url: str | None = None) -> list[str]:
    """Working URL first (learned last run), then declared fallbacks, then the
    canonical one. Order is the point: a stale cache costs one request."""
    out: list[str] = []
    for u in [cached_url, *(p.get("url_candidates") or []), p.get("url")]:
        if u and str(u) not in out:
            out.append(str(u))
    return out


async def _fetch_one(http, name: str, base_url: str, p: dict,
                     dl=NULL_DL) -> list[dict]:
    """One candidate URL. Page 1 is base_url; pages 2..N come from page_url."""
    headers = dict(BASE_HEADERS)
    headers.update(p.get("headers") or {})
    pages = max(1, int(p.get("pages") or 1))
    out: list[dict] = []
    for page in range(1, pages + 1):
        if dl.expired():
            raise PortalError(f"{name}: deadline hit before page {page}")
        if page == 1:
            url = base_url
        else:
            tpl = p.get("page_url") or ""
            if not tpl:
                break
            url = str(tpl).format(page=page)
        try:
            r = await http.get(url, headers=headers,
                               timeout=dl.timeout(REQUEST_TIMEOUT),
                               follow_redirects=True)
        except httpx.HTTPError as exc:
            raise httpx.HTTPError(f"{name}: {type(exc).__name__} on {url}") from exc
        if r.status_code != 200:
            raise PortalError(f"{name} HTTP {r.status_code} ({url})")
        kind = p.get("kind") or "html"
        if kind == "html":
            out.extend(_parse_html(name, r.text, url, p))
        else:
            data = (_decode_json(r.text, f"{name} p{page}")
                    if kind == "json" else _next_data(r.text))
            if data is None:
                raise PortalError(f"{name}: no __NEXT_DATA__ on page (JS-only render?)")
            out.extend(_parse_items(name, data, url, p))
        if page < pages:
            await asyncio.sleep(float(p.get("delay") or 1.2) + random.random() * 0.6)
    seen, uniq = set(), []
    for ad in out:
        if ad["key"] in seen:
            continue
        seen.add(ad["key"])
        uniq.append(ad)
    if not uniq:
        raise PortalEmpty(f"{name}: 200 OK, zero listings ({base_url})")
    return uniq


async def fetch(http, name: str, p: dict | None = None,
                cached_url: str | None = None,
                dl=NULL_DL) -> tuple[list[dict], str]:
    """Try candidates in order until one yields listings. Returns (ads, used_url)
    so the caller can cache the winner. Raises PortalEmpty only when at least one
    candidate answered 200-but-empty; otherwise PortalError."""
    p = p or get(name)
    cands = _candidates(p, cached_url)
    if not cands:
        raise PortalError(f"{name}: no url in portals.json")
    errors: list[str] = []
    empty_hit = False
    for base_url in cands:
        if dl.expired():
            errors.append("deadline hit")
            break
        try:
            ads = await _fetch_one(http, name, base_url, p, dl)
        except PortalEmpty as exc:
            empty_hit = True
            errors.append(str(exc))
            log.info("%s: candidate empty, trying next: %s", name, base_url)
            continue
        except httpx.HTTPError as exc:
            errors.append(f"{base_url}: {type(exc).__name__}")
            continue
        except PortalError as exc:
            errors.append(str(exc))
            continue
        return ads, base_url
    detail = " | ".join(errors[:4])
    if empty_hit:
        raise PortalEmpty(f"{name}: {len(cands)} candidates, all empty: {detail}")
    raise PortalError(f"{name}: {len(cands)} candidates failed: {detail}")


# ---------------------------------------------------------------- probe

async def _quick_count(http, url: str, p: dict, dl=NULL_DL) -> str:
    try:
        r = await http.get(url, headers=BASE_HEADERS, timeout=dl.timeout(REQUEST_TIMEOUT),
                           follow_redirects=True)
    except httpx.HTTPError as exc:
        return f"NET {type(exc).__name__}"
    if r.status_code != 200:
        return f"HTTP {r.status_code}"
    if (p.get("kind") or "html") == "html":
        soup = BeautifulSoup(r.text, "html.parser")
        return f"200 · карточек {len(_extract_cards(soup, p))}"
    data = json.loads(r.text) if p.get("kind") == "json" else _next_data(r.text)
    if data is None:
        return "200 · нет __NEXT_DATA__"
    items = _walk(data, p.get("items") or "")
    return f"200 · items {len(items) if isinstance(items, list) else '?'}"


async def probe(name: str, show: int = 2):
    p = get(name)
    print(f"=== {name} :: kind={p.get('kind')}")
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
            print("  ни один кандидат не отдал 200")
            return
    print(f"  {len(r.text)} байт")
    if (p.get("kind") or "html") != "html":
        if p.get("kind") == "json":
            try:
                data = json.loads(r.text)
            except json.JSONDecodeError as exc:
                print(f"  не JSON: {exc}; начало: {r.text[:200]!r}")
                return
        else:
            data = _next_data(r.text)
        if data is None:
            print("  __NEXT_DATA__ не найден — страница рисуется в браузере")
            return
        items = _walk(data, p.get("items") or "")
        print(f"  items: {len(items) if isinstance(items, list) else 'не список'}")
        if isinstance(items, list) and items:
            print(json.dumps(items[0], ensure_ascii=False)[:800])
            print("  district_fields ->", _json_district(items[0], p))
            print("  url ->", _json_url(items[0], p))
        return
    soup = BeautifulSoup(r.text, "html.parser")
    pairs = _extract_cards(soup, p)
    print(f"  карточек найдено: {len(pairs)}")
    for _, href in pairs[:20]:
        print("    " + href[:140])
    for card, href in pairs[:show]:
        print(f"  --- {href}")
        print("  " + card.get_text(" ", strip=True)[:400])
    if not pairs:
        print("  совпадений нет. первые ссылки со страницы:")
        for a in soup.select("a[href]")[:40]:
            print("    " + str(a.get("href"))[:140])


async def probe_all():
    for name in names():
        try:
            await probe(name, show=0)
        except Exception as exc:
            print(f"=== {name} :: ERROR {exc}")
        print()


async def discover(name: str, check: int = 10):
    """Find the real search URL: scan the homepage for search-ish links, then
    report HTTP status and card count for each. This is how a 404 gets fixed
    without guessing — the page tells you its own addresses."""
    p = get(name)
    seeds = [u for u in [p.get("discover_from"), p.get("url")] if u]
    if not seeds:
        print(f"=== {name} :: нет discover_from и нет url")
        return
    async with httpx.AsyncClient(follow_redirects=True, timeout=REQUEST_TIMEOUT) as http:
        for seed in seeds:
            print(f"=== {name} :: seed {seed}")
            try:
                r = await http.get(seed, headers=BASE_HEADERS)
            except httpx.HTTPError as exc:
                print(f"  HTTPError {type(exc).__name__}: {exc}")
                continue
            print(f"  HTTP {r.status_code}  final={r.url}  {len(r.text)} байт")
            if r.status_code != 200:
                print("  главная не отдаёт 200 — сайт лежит или раннер заблокирован")
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            host = str(r.url).split("/")[2]
            seen, cands = set(), []
            for a in soup.select("a[href]"):
                href = a.get("href") or ""
                txt = a.get_text(" ", strip=True)[:50]
                if not (SEARCH_HINTS.search(href) or SEARCH_HINTS.search(txt)):
                    continue
                url = urljoin(str(r.url), href)
                if not url.startswith("http") or url in seen:
                    continue
                if host not in url:
                    continue
                seen.add(url)
                cands.append((url, txt))
            print(f"  кандидатов на главной: {len(cands)}")
            for url, txt in cands[:30]:
                print(f"    {url}    {txt}")
            print(f"  --- проверяю первые {min(check, len(cands))} на карточки")
            for url, _ in cands[:check]:
                print(f"    {await _quick_count(http, url, p):28}  {url}")
                await asyncio.sleep(0.4)
            apis = sorted(set(API_HINTS.findall(r.text)))[:15]
            if apis:
                print(f"  --- API-похожие URL в исходнике: {len(apis)}")
                for u in apis:
                    print(f"    {u}")
            if _next_data(r.text) is not None:
                print("  есть __NEXT_DATA__ — портал можно вести как kind=next")
            print()


async def discover_all():
    for name in names():
        try:
            await discover(name)
        except Exception as exc:
            print(f"=== {name} :: ERROR {exc}\n")
