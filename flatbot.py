#!/usr/bin/env python3
"""Berlin rental bot: Telegram commands + scraped listings, one pass per run.

State (seen ads, subscribers, update offset, portal toggles, learned portal URLs)
lives in state.json beside this file, committed back by the workflow so runs are
stateless between invocations. Portal selectors live in portals.json and are
never written by a command handler — only by portals.apply_toggles under a lock.

Every network loop runs against a hard Deadline so one slow portal cannot push
the job past the cron interval. A run that exceeds its budget stops early and
still commits state.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import random
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, quote_plus, unquote, urlparse

import httpx
from bs4 import BeautifulSoup

import portals

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"

log = logging.getLogger("flatbot")

MAX_PUSH_PER_RUN = 25
RUN_BUDGET_SEC = 420
STATE_KEEP_DAYS = 45
MAX_SEEN = 20000
MAX_LISTINGS = 150
REQUEST_TIMEOUT = 15
LOOP_MAX_SEC = int(os.environ.get("LOOP_MAX_SEC", "19500"))
LOOP_POLL_WAIT = 15

DEFAULTS = {
    "bot_token": "",
    "poll_interval_sec": 180,
    "silent_first_run": True,
    "radius_km": 10,
    "household_size": 1,
    "wbs_level": 100,
    "pages": {"inberlinwohnen": 2, "kleinanzeigen": 2, "wggesucht": 1},
    "sources": {"inberlinwohnen": True, "kleinanzeigen": True,
                "wggesucht": False, "immoscout": False},
    "filters": {
        "min_rent_warm": 0,
        "max_rent_warm": 650,
        "min_rooms": 1.0,
        "max_rooms": 3.0,
        "min_size_m2": 20,
        "max_size_m2": 50,
        "require_price": True,
        "districts": [],
        "exclude_wg": True,
        "wbs_ok_only": True,
        "min_jobcenter_chance": "medium",
        "exclude_keywords": ["WG-Zimmer", "Wohngemeinschaft", "Tauschwohnung",
                             "Wohnungsswap", "Wohnungswap", "Wohnungstausch",
                             "Untermiete", "Zwischenmiete", "nur an Frauen",
                             "Seniorenwohnung", "Seniorenresidenz", "Senioren",
                             "ältere Menschen", "WohnAktiv", "Ruhestand",
                             "ab 50", "ab 55", "ab 60", "ab 65",
                             "Studentenwohnheim", "Studierendenwohnheim",
                             "Wohnheim", "Studis", "Azubis", "Studierende",
                             "Studenten", "Auszubildende", "besonderem Wohnbedarf",
                             "möbliertes Zimmer"],
        "require_keywords": [],
    },
}

SETTABLE = {
    "poll_interval_sec": int,
    "silent_first_run": bool,
    "radius_km": float,
    "household_size": int,
    "wbs_level": int,
    "pages.inberlinwohnen": int,
    "pages.kleinanzeigen": int,
    "pages.wggesucht": int,
    "filters.max_rent_warm": int,
    "filters.min_rent_warm": int,
    "filters.min_rooms": float,
    "filters.max_rooms": float,
    "filters.min_size_m2": float,
    "filters.max_size_m2": float,
    "filters.require_price": bool,
    "filters.exclude_wg": bool,
    "filters.wbs_ok_only": bool,
    "filters.min_jobcenter_chance": str,
    "filters.districts": list,
    "filters.exclude_keywords": list,
    "filters.require_keywords": list,
}

HELP = (
    "Команды:\n"
    "/filters — текущие фильтры\n"
    "/set filters.max_rent_warm 1200 — поменять значение\n"
    "/set filters.districts Mitte,Kreuzberg — районы (пусто = весь Берлин)\n"
    "/set filters.exclude_keywords WG-Zimmer,Tauschwohnung\n"
    "/sources — какие источники включены\n"
    "/portals — площадки застройщиков и их статус\n"
    "/portal degewo off — включить/выключить площадку\n"
    "/portal degewo reset — забыть запомненный URL площадки\n"
    "/now — прогнать проверку сразу\n"
    "/list — список найденных квартир (ссылка, застройщик, площадь, цена, улица)\n"
    "/list 25 — показать больше квартир из списка\n"
    "/wbs — требования WBS 100 и лимиты Jobcenter\n"
    "/pause, /resume\n"
    "/stats\n"
    "/stop — отписаться"
)


# ---------------------------------------------------------------- config

def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config() -> dict:
    raw = {}
    if CONFIG_PATH.exists():
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg = deep_merge(DEFAULTS, raw)
    cfg["bot_token"] = (os.environ.get("BOT_TOKEN") or cfg.get("bot_token") or "").strip()
    if not cfg["bot_token"] or ":" not in cfg["bot_token"]:
        sys.exit("BOT_TOKEN missing: set the Actions secret or put it in config.json")
    return cfg


def save_config(cfg: dict):
    """Write user settings to config.json. The env BOT_TOKEN is never written,
    otherwise a /set command would commit the token to the public repo."""
    out = {k: v for k, v in cfg.items() if k != "bot_token"}
    disk_token = ""
    if CONFIG_PATH.exists():
        try:
            disk_token = str(json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                             .get("bot_token") or "")
        except (json.JSONDecodeError, OSError):
            disk_token = ""
    out["bot_token"] = disk_token
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def set_path(cfg: dict, dotted: str, value):
    parts = dotted.split(".")
    node = cfg
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value


def coerce(raw: str, kind):
    if kind is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on", "да", "y")
    if kind is int:
        return int(float(raw.replace(",", ".")))
    if kind is float:
        return float(raw.replace(",", "."))
    if kind is list:
        return [p.strip() for p in raw.split(",") if p.strip()]
    return raw


# ---------------------------------------------------------------- state

def load_state() -> dict:
    st: dict = {}
    if STATE_PATH.exists():
        try:
            st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("state.json unreadable, starting clean")
            st = {}
    st.setdefault("seen", {})
    st.setdefault("subs", [])
    st.setdefault("offset", 0)
    st.setdefault("paused", False)
    st.setdefault("portal_stats", {})
    st.setdefault("portal_toggles", {})
    st.setdefault("portal_urls", {})
    st.setdefault("listings", {})
    st.setdefault("wbs_cache", {})
    st.setdefault("last_run", 0)
    if not isinstance(st["seen"], dict):
        st["seen"] = {}
    if not isinstance(st["listings"], dict):
        st["listings"] = {}
    if not isinstance(st["wbs_cache"], dict):
        st["wbs_cache"] = {}
    prune_portal_state(st)
    return st


def prune_portal_state(st: dict) -> None:
    """Forget cached status/URL/seen/listing data of portals switched off."""
    data = portals.load()
    off = {n for n, p in data.items() if not (p or {}).get("enabled")}
    if not off:
        return
    for key in ("portal_stats", "portal_urls"):
        node = st.get(key)
        if isinstance(node, dict):
            for n in list(node):
                if n in off:
                    node.pop(n, None)
    for key in ("seen", "listings"):
        node = st.get(key)
        if isinstance(node, dict):
            for k in list(node):
                if k.startswith("portal:"):
                    parts = k.split(":", 2)
                    if len(parts) >= 2 and parts[1] in off:
                        node.pop(k, None)


def save_state(st: dict):
    prune_portal_state(st)
    cutoff = int(time.time()) - STATE_KEEP_DAYS * 86400
    seen = {k: v for k, v in list(st["seen"].items()) if int(v) >= cutoff}
    if len(seen) > MAX_SEEN:
        newest = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN]
        seen = dict(newest)
    st["seen"] = seen
    listings = st.get("listings")
    if isinstance(listings, dict):
        listings = dict(listings)
        if len(listings) > MAX_LISTINGS:
            newest = sorted(listings.items(),
                            key=lambda kv: (kv[1] or {}).get("ts", 0),
                            reverse=True)
            st["listings"] = dict(newest[:MAX_LISTINGS])
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    tmp.replace(STATE_PATH)


# ---------------------------------------------------------------- listings

KA_BASE = "https://www.kleinanzeigen.de"
WGG_BASE = "https://www.wg-gesucht.de"
IS24_API = "https://api.mobile.immobilienscout24.de/search/list"

BASE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"),
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.6",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


class SourceError(RuntimeError):
    pass


@dataclass
class Ad:
    key: str
    source: str
    title: str
    url: str
    price: int | None = None
    size: float | None = None
    rooms: float | None = None
    district: str | None = None
    body: str = ""
    street: str | None = None
    developer: str | None = None
    cold: float | None = None
    extras: float | None = None
    wbs: str = ""            # "none" | "required" | "unknown" | ""
    wbs_label: str = ""      # e.g. "WBS 160–220"
    wbs_special: bool = False


SOURCE_NAMES = {
    "kleinanzeigen": "Kleinanzeigen",
    "wggesucht": "WG-Gesucht",
    "immoscout": "ImmobilienScout24",
}


def _euro(text: str) -> int | None:
    """German price -> int. Handles 1.326,12 € / 894,48 € / 1200 €."""
    if not text:
        return None
    t = text.replace("\xa0", " ")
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


def _size_rooms(text: str) -> tuple[float | None, float | None]:
    size = rooms = None
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*m²", text)
    if m:
        size = float(m.group(1).replace(",", "."))
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:Zimmer|Zi\.)", text, re.I)
    if m:
        rooms = float(m.group(1).replace(",", "."))
    return size, rooms


def _district(text: str) -> str | None:
    m = re.search(r"Berlin\s*\(([^)]{2,40})\)", text)
    if m:
        return "Berlin " + m.group(1).strip()
    m = re.search(r"\b(1\d{4})\s+Berlin(?:\s+([A-ZÄÖÜ][\wÄÖÜäöüß-]+))?", text)
    if m:
        return " ".join(p for p in m.groups() if p)
    return None


async def kleinanzeigen(http, cfg, dl) -> list[Ad]:
    pages = int((cfg.get("pages") or {}).get("kleinanzeigen", 2))
    out: list[Ad] = []
    for page in range(1, pages + 1):
        if dl.expired():
            log.warning("kleinanzeigen: deadline hit")
            break
        url = (f"{KA_BASE}/s-wohnung-mieten/berlin/c203l3331" if page == 1
               else f"{KA_BASE}/s-wohnung-mieten/berlin/seite:{page}/c203l3331")
        r = await http.get(url, headers=BASE_HEADERS, timeout=dl.timeout(REQUEST_TIMEOUT),
                           follow_redirects=True)
        if r.status_code != 200:
            raise SourceError(f"kleinanzeigen HTTP {r.status_code}")
        soup = BeautifulSoup(r.text, "html.parser")
        for art in soup.select("li[data-adid], article.aditem"):
            adid = (art.get("data-adid") or "").strip()
            a = art.select_one("a[href*='/s-anzeige/']") or art.select_one("h2 a")
            href = (art.get("data-href") or (a.get("href") if a is not None else "")
                    or "").strip()
            if not adid or not href:
                continue
            title_el = (a or art.select_one("h2 a")
                        or art.select_one(".aditem-main--middle--description"))
            loc_el = art.select_one(".aditem-main--top--left")
            price_el = art.select_one(
                ".adlist--item--price, .aditem-main--middle--price-shipping--price")
            body = art.get_text(" ", strip=True)
            size, rooms = _size_rooms(body)
            title = title_el.get_text(" ", strip=True) if title_el else body[:80]
            out.append(Ad(
                key=f"ka:{adid}",
                source="kleinanzeigen",
                title=title,
                url=urljoin(KA_BASE, href),
                price=_euro(price_el.get_text(" ", strip=True) if price_el else "")
                      or _euro(body),
                size=size,
                rooms=rooms,
                district=(loc_el.get_text(" ", strip=True) if loc_el else None)
                         or _district(body),
                body=body[:4000],
                street=portals.extract_street(f"{title} {body[:1500]}"),
                developer=SOURCE_NAMES["kleinanzeigen"],
            ))
        await asyncio.sleep(1.0 + random.random())
    return out


async def wggesucht(http, cfg, dl) -> list[Ad]:
    pages = int((cfg.get("pages") or {}).get("wggesucht", 1))
    out: list[Ad] = []
    for page in range(pages):
        if dl.expired():
            log.warning("wggesucht: deadline hit")
            break
        url = f"{WGG_BASE}/wohnungen-in-Berlin.8.2.1.{page}.html"
        r = await http.get(url, headers=BASE_HEADERS, timeout=dl.timeout(REQUEST_TIMEOUT),
                           follow_redirects=True)
        if r.status_code != 200:
            raise SourceError(f"wggesucht HTTP {r.status_code}")
        soup = BeautifulSoup(r.text, "html.parser")
        seen: set[str] = set()
        for card in soup.select("a.wgg-list-card, a.offer_list_item, div.wgg_card, li.offer_list_item"):
            href = card.get("href") if card.name == "a" else ""
            if not href:
                a = card.select_one("a[href]")
                href = (a.get("href") if a is not None else "") or ""
            m = re.search(r"[./-](\d{5,})\.html", href)
            if not m or m.group(1) in seen:
                continue
            ext = m.group(1)
            seen.add(ext)
            body = card.get_text(" ", strip=True)
            h3 = card.select_one("h3")
            title = (card.get("aria-label")
                     or (h3.get_text(" ", strip=True) if h3 else "")
                     or card.get("title") or "").strip()
            size, rooms = _size_rooms(body)
            out.append(Ad(
                key=f"wgg:{ext}",
                source="wggesucht",
                title=title or body[:80],
                url=urljoin(WGG_BASE, href),
                price=_euro(body),
                size=size,
                rooms=rooms,
                district=_district(body),
                body=body[:4000],
                street=portals.extract_street(f"{title} {body[:1500]}"),
                developer=SOURCE_NAMES["wggesucht"],
            ))
        await asyncio.sleep(1.5 + random.random())
    return out


async def immoscout(http, cfg, dl) -> list[Ad]:
    f = cfg.get("filters") or {}
    params = {
        "searchType": "radius",
        "geocoordinates": f"52.5200;13.4050;{cfg.get('radius_km', 10)}",
        "realestatetype": "apartmentrent",
        "pagenumber": "1",
        "pagesize": "50",
        "sorting": "2",
        "lang": "de",
    }
    if f.get("max_rent_warm"):
        params["price"] = f"-{f['max_rent_warm']}.0"
    if f.get("min_rooms"):
        params["numberofrooms"] = f"{f['min_rooms']}.0-"
    if f.get("min_size_m2"):
        params["livingspace"] = f"{f['min_size_m2']}.0-"

    headers = {"User-Agent": "IS24_Android_App/12.0.0", "Accept": "application/json"}
    r = await http.get(IS24_API, params=params, headers=headers,
                       timeout=dl.timeout(REQUEST_TIMEOUT), follow_redirects=True)
    if r.status_code != 200:
        raise SourceError(f"immoscout HTTP {r.status_code}")

    out: list[Ad] = []
    for entry in (r.json() or {}).get("resultListItems", []):
        item = entry.get("item") or {}
        rid = str(item.get("@id") or item.get("realestateId") or "").strip()
        if not rid:
            continue
        attrs = {a.get("type"): a.get("value") for a in item.get("attributes", [])}
        addr = (item.get("address") or {}).get("line") or attrs.get("ADDRESS") or ""
        size, rooms = _size_rooms(
            f"{attrs.get('LIVING_SPACE', '')} {attrs.get('NUMBER_OF_ROOMS', '')} Zimmer")
        out.append(Ad(
            key=f"is24:{rid}",
            source="immoscout",
            title=item.get("title") or "ImmobilienScout24",
            url=f"https://www.immobilienscout24.de/expose/{rid}",
            price=_euro(str(attrs.get("PRICE", ""))),
            size=size,
            rooms=rooms,
            district=addr or None,
            body=" ".join(str(v) for v in attrs.values() if v)[:4000],
        ))
    return out


IBW_URL = "https://www.inberlinwohnen.de/wohnungsfinder"
IBW_DEVELOPERS = {
    "howoge.de": "HOWOGE",
    "degewo.de": "degewo",
    "gewobag.de": "Gewobag",
    "stadtundland.de": "Stadt und Land",
    "gesobau.de": "GESOBAU",
    "wbm.de": "WBM",
    "berlinovo.de": "Berlinovo",
}


def _de_float(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return float(str(s).strip().replace(".", "").replace(",", "."))
    except ValueError:
        return None


def _ibw_field(txt: str, label: str) -> str | None:
    m = re.search(re.escape(label) + r":\s*\|\s*([^|]+)", txt)
    return m.group(1).strip() if m else None


def _ibw_card(card) -> Ad | None:
    txt = card.get_text(" | ", strip=True)
    if "Wohnfläche:" not in txt or "Adresse:" not in txt:
        return None
    link = ""
    for a in card.select("a[href^='http']"):
        h = a.get("href") or ""
        host = urlparse(h).netloc.lower()
        if any(x in host for x in ("matomo", "openstreetmap", "osmfoundation")):
            continue
        link = h
        break
    if not link:
        return None
    title = txt.split("Alle Details")[0].strip(" |").replace("\n", " ")
    title = re.sub(r"\s+", " ", title).strip() or txt[:80]
    address = _ibw_field(txt, "Adresse") or ""
    street = address.split(",")[0].strip() or None
    if street and not re.search(r"\d", street):
        street = portals.extract_street(f"{address} {txt[:600]}") or street
    plz = re.search(r"\b(\d{5})\b", address)
    area_name = address.rsplit(",", 1)[-1].strip() if "," in address else ""
    district = " ".join(p for p in [plz.group(1) if plz else "", area_name]
                        if p and not p.isdigit())
    cold = _de_float((_ibw_field(txt, "Kaltmiete") or "").replace("€", ""))
    extras = _de_float((_ibw_field(txt, "Nebenkosten") or "").replace("€", ""))
    warm = _de_float((_ibw_field(txt, "Gesamtmiete") or "").replace("€", ""))
    if warm is None and cold is not None:
        warm = cold + (extras or 0)
    size = _de_float((_ibw_field(txt, "Wohnfläche") or "").replace("m²", ""))
    rooms = _de_float(_ibw_field(txt, "Zimmeranzahl"))
    wbs_raw = (_ibw_field(txt, "WBS") or "").lower()
    if "nicht" in wbs_raw or "nein" in wbs_raw:
        wbs = "none"
    elif "erforderlich" in wbs_raw or wbs_raw == "ja":
        wbs = "required"
    elif wbs_raw:
        wbs = "unknown"
    else:
        wbs = ""
    label, special = parse_wbs_detail(txt.split("Alle Details")[0])
    host = urlparse(link).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    developer = next((v for k, v in IBW_DEVELOPERS.items() if host.endswith(k)),
                     host or "inberlinwohnen")
    return Ad(
        key="ibw:" + hashlib.sha1(link.encode()).hexdigest()[:14],
        source="inberlinwohnen",
        title=title[:180],
        url=link,
        price=int(round(warm)) if warm is not None else None,
        size=size,
        rooms=rooms,
        district=district[:80] or "Berlin",
        body=txt[:4000],
        street=street,
        developer=developer,
        cold=cold,
        extras=extras,
        wbs=wbs,
        wbs_label=label,
        wbs_special=special,
    )


async def inberlinwohnen(http, cfg, dl) -> list[Ad]:
    """Official joint portal of Berlin's state-owned landlords (7 companies).
    Cards carry address, rooms, size, cold rent, extras, warm rent and WBS.
    Full scan on the first run (all pages), then only the newest pages."""
    full = bool(cfg.get("_ibw_full_scan"))
    pages = 0 if full else int((cfg.get("pages") or {}).get("inberlinwohnen", 2))
    out: list[Ad] = []
    seen: set[str] = set()
    total_pages: int | None = None
    page = 1
    while True:
        if total_pages is not None and page > total_pages:
            break
        if not full and page > pages:
            break
        if dl.expired():
            log.warning("inberlinwohnen: deadline hit at page %s", page)
            break
        url = IBW_URL if page == 1 else f"{IBW_URL}?page={page}"
        r = None
        cards = []
        for attempt in range(3):
            try:
                r = await http.get(url, headers=BASE_HEADERS,
                                   timeout=dl.timeout(25), follow_redirects=True)
            except httpx.HTTPError as exc:
                log.warning("inberlinwohnen page %s net: %s", page, exc)
                r = None
            if r is not None and r.status_code == 200:
                soup = BeautifulSoup(r.text, "html.parser")
                cards = soup.select("div.list__details")
                if cards:
                    break
            await asyncio.sleep(1.5 + attempt)
        if r is None or r.status_code != 200 or not cards:
            if page == 1:
                code = r.status_code if r is not None else "net"
                raise SourceError(f"inberlinwohnen HTTP {code} / no cards")
            break
        if total_pages is None:
            m = re.search(r"Zeige\s+\d+\s+bis\s+\d+\s+von\s+(\d+)",
                          soup.get_text(" ", strip=True))
            if m:
                total = int(m.group(1))
                total_pages = max(1, (total + 9) // 10) if total else 1
        for card in cards:
            ad = _ibw_card(card)
            if ad is None or ad.key in seen:
                continue
            seen.add(ad.key)
            out.append(ad)
        page += 1
        if (total_pages is None or page <= total_pages) and (full or page <= pages):
            await asyncio.sleep(0.35)
    return out


FETCHERS = {
    "inberlinwohnen": inberlinwohnen,
    "kleinanzeigen": kleinanzeigen,
    "wggesucht": wggesucht,
    "immoscout": immoscout,
}


# ---------------------------------------------------------------- wbs / jobcenter

WBS_LIMITS = {
    100: (12000, 18000, 4100, 500),
    140: (16800, 25200, 5740, 700),
    160: (19200, 28800, 6560, 800),
    180: (21600, 32400, 7380, 900),
    220: (26400, 39600, 9020, 1100),
}

# Jobcenter Berlin, AV-Wohnen 2026: Richtwert Bruttokaltmiete (regular / social
# housing +10 %), heating limit (Erdgas 100-250 m²), Klimabonus.
JC_BASE = {1: 449.0, 2: 543.40, 3: 668.80, 4: 752.40, 5: 903.72}
JC_SOCIAL = {1: 494.0, 2: 598.0, 3: 736.0, 4: 828.0, 5: 994.50}
JC_HEAT = {1: 133.0, 2: 172.9, 3: 212.8, 4: 239.4, 5: 271.32}
JC_KLIMA = {1: 24.0, 2: 31.0, 3: 38.0, 4: 43.0, 5: 48.5}
JC_EXTRA = 106.32
JC_SOCIAL_EXTRA = 117.0
JC_HEAT_EXTRA = 31.0
JC_KLIMA_EXTRA = 5.5
CHANCE_LABELS = {"high": "высокий", "medium": "средний", "low": "низкий",
                 "no": "очень низкий", "unknown": "неизвестно"}
CHANCE_RANK = {"no": 0, "low": 1, "medium": 2, "high": 3, "unknown": 2}

_AGE_RE = re.compile(
    r"\bab\s+(?:50|55|60|65)\b|(?:50|55|60|65)\s*Jahre?\b"
    r"|Wohnen im Alter|WohnAktiv|Servicewohnen|betreutes Wohnen|Senioren(?:wohn|residenz|\b)",
    re.I,
)
_WG_RE = re.compile(
    r"(?<![a-zäöüß])wg(?![a-zäöüß])"
    r"|wohngemeinschaft|mitbewohner(?:in)?\b|flatmates?|roommates?"
    r"|\bshared\s+(?:flat|apartment|room)\b|\broom\s+in\b"
    r"|\bzimmer\s+in\s+(?:einer\s+)?(?:wg|wohngemeinschaft)\b"
    r"|wg[-\s]?(?:tauglich|geeignet|fähig|zimmer|wohnen)\b|\bco-?living\b",
    re.I,
)


def is_wg(ad: Ad) -> bool:
    txt = " ".join(filter(None, [ad.title, ad.district, ad.body]))
    return bool(_WG_RE.search(txt or ""))


def wbs_income_limit(level: int, household: int, children: int = 0) -> int:
    base1, base2, per_extra, per_child = WBS_LIMITS.get(level, WBS_LIMITS[100])
    h = max(1, int(household))
    lim = base1 if h == 1 else base2 + per_extra * (h - 2)
    return lim + per_child * max(0, int(children))


def parse_wbs_detail(txt: str) -> tuple[str, bool]:
    """WBS level label ("WBS 160–220") and special-needs flag from free text."""
    if not txt:
        return "", False
    special = bool(re.search(
        r"besonderem\s+wohnbedarf|besondere[nr]?\s+wohnbed(?:arf|ürfnis)",
        txt, re.I))
    vals: set[int] = set()
    for m in re.finditer(r"wbs[^.|]{0,45}", txt, re.I):
        for n in re.findall(r"\b(\d{3})\b", m.group(0)):
            v = int(n)
            if 100 <= v <= 220:
                vals.add(v)
    for m in re.finditer(r"\b(\d{3})\s*%?\s*wbs\b", txt, re.I):
        v = int(m.group(1))
        if 100 <= v <= 220:
            vals.add(v)
    label = ""
    if vals:
        lo, hi = min(vals), max(vals)
        label = f"WBS {lo}" if lo == hi else f"WBS {lo}–{hi}"
    return label, special


def wbs_fit(ad: Ad) -> tuple[bool, str]:
    state = (ad.wbs or "").strip().lower()
    label = (ad.wbs_label or "").strip()
    if ad.wbs_special:
        return False, "особые требования (возраст / особый жилой спрос) — не подходит"
    if state == "none" and not label:
        return True, "не нужен"
    if state in ("required", "erforderlich", "ja") or label:
        tail = f" ({label})" if label else ""
        return True, f"нужен{tail} — твой WBS 100 подходит"
    if state == "unknown":
        return True, "неизвестно (уточнить у застройщика)"
    return True, "не указан"


def jc_base(h: int, social: bool = False) -> float:
    h = max(1, int(h))
    table = JC_SOCIAL if social else JC_BASE
    if h <= 5:
        return table[h]
    extra = JC_SOCIAL_EXTRA if social else JC_EXTRA
    return table[5] + extra * (h - 5)


def jc_heat(h: int) -> float:
    h = max(1, int(h))
    if h <= 5:
        return JC_HEAT[h]
    return JC_HEAT[5] + JC_HEAT_EXTRA * (h - 5)


def jobcenter_chance(ad: Ad, cfg: dict | None = None) -> tuple[str, str]:
    """Estimate whether Jobcenter accepts the warm rent (AV-Wohnen 2026)."""
    cfg = cfg or {}
    h = max(1, int(cfg.get("household_size") or 1))
    if not ad.price:
        return "unknown", ""
    social = (ad.wbs or "").strip().lower() == "required"
    heat = jc_heat(h)
    limit = jc_base(h, social) + heat
    other = jc_base(h, not social) + heat
    soft = max(limit, other)
    warm = float(ad.price)
    if warm <= limit:
        level = "high"
    elif warm <= soft:
        level = "medium"
    elif warm <= soft * 1.05:
        level = "low"
    else:
        level = "no"
    note = f"лимит {round(limit)} €, {h} чел." + (", WBS-жильё" if social else "")
    if ad.size and ad.size > 50 * h:
        if level == "high":
            level = "medium"
        note += f"; площадь {_num_fmt(ad.size)} м² > {50 * h} м²"
    return level, note


# ---------------------------------------------------------------- filters

def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = s.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s).lower()


def matches(ad: Ad, f: dict, cfg: dict | None = None, pre: bool = False) -> bool:
    price = ad.price
    if price is not None:
        if f.get("max_rent_warm") and price > f["max_rent_warm"]:
            return False
        if f.get("min_rent_warm") and price < f["min_rent_warm"]:
            return False
    elif f.get("require_price"):
        return False

    if ad.size is not None:
        if f.get("min_size_m2") and ad.size < f["min_size_m2"]:
            return False
        if f.get("max_size_m2") and ad.size > f["max_size_m2"]:
            return False

    if ad.rooms is not None:
        if f.get("min_rooms") and ad.rooms < f["min_rooms"]:
            return False
        if f.get("max_rooms") and ad.rooms > f["max_rooms"]:
            return False

    if f.get("exclude_wg", True) and is_wg(ad):
        return False

    hay = _fold(" ".join(filter(None, [ad.title, ad.body, ad.district])))

    for kw in f.get("exclude_keywords") or []:
        if _fold(kw) and _fold(kw) in hay:
            return False

    req = [k for k in (f.get("require_keywords") or []) if k.strip()]
    if req and not any(_fold(k) in hay for k in req):
        return False

    districts = [d for d in (f.get("districts") or []) if d.strip()]
    if districts:
        loc = _fold(" ".join(filter(None, [ad.district, ad.body])))
        if not any(_fold(d) in loc for d in districts):
            return False

    if pre:
        return True
    if f.get("wbs_ok_only", True):
        ok, _ = wbs_fit(ad)
        if not ok:
            return False
    min_ch = str(f.get("min_jobcenter_chance") or "").strip().lower()
    if min_ch and min_ch != "any":
        level, _ = jobcenter_chance(ad, cfg or {})
        if CHANCE_RANK.get(level, 0) < CHANCE_RANK.get(min_ch, 2):
            return False
    return True


# ---------------------------------------------------------------- telegram

async def tg_call(http, token: str, method: str, _timeout: float = 45, **params):
    url = f"https://api.telegram.org/bot{token}/{method}"
    for attempt in range(4):
        r = await http.post(url, json=params, timeout=_timeout)
        if r.status_code == 429:
            retry = (r.json().get("parameters") or {}).get("retry_after", 3)
            await asyncio.sleep(retry)
            continue
        if r.status_code >= 500:
            await asyncio.sleep(2 + attempt * 2)
            continue
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"{method}: {data.get('description')}")
        return data["result"]
    raise RuntimeError(f"{method}: retries exhausted")


async def send(http, cfg, chat_id: int, text: str):
    try:
        await tg_call(http, cfg["bot_token"], "sendMessage",
                      chat_id=chat_id, text=text, parse_mode="HTML",
                      disable_web_page_preview=False)
    except Exception as exc:
        log.warning("send to %s failed: %s", chat_id, exc)


def _num_fmt(v: float) -> str:
    return f"{v:g}".replace(".", ",")


def _district_hint(ad: Ad) -> str:
    d = (ad.district or "").strip()
    if d and d != "Berlin" and not d.isdigit():
        return d
    if ad.source in SOURCE_NAMES:
        return ""
    m = re.search(r"\|\s*([A-ZÄÖÜ][A-Za-zÄÖÜäöüß-]{2,})", ad.body or "")
    if m and m.group(1) not in ("Berlin", "Warmmiete", "Kaltmiete", "Zimmer"):
        return m.group(1)
    return ""


def google_maps_url(street: str, context: str = "", district: str = "") -> str:
    m = re.search(r"\b(1\d{4})\b", context or "")
    if m:
        place = f"{street}, {m.group(1)} Berlin"
    elif district:
        place = f"{street}, {district}, Berlin"
    else:
        place = f"{street}, Berlin"
    return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(place)


def developer_of(ad: Ad) -> str:
    return ad.developer or SOURCE_NAMES.get(ad.source) or ad.source or "—"


def render(ad: Ad, index: int | None = None, cfg: dict | None = None) -> str:
    title = ad.title[:160]
    if index is not None:
        title = f"{index}. {title}"
    lines = [f"<b>{html.escape(title)}</b>",
             f"🏢 Застройщик: {html.escape(developer_of(ad))}"]
    street = ad.street or portals.extract_street(
        f"{ad.title} {ad.district or ''} {ad.body}")
    soft = False
    if not street:
        street = portals.extract_street(ad.title, with_number=False)
        soft = bool(street)
    district = _district_hint(ad)
    if street:
        url = google_maps_url(street, f"{ad.district or ''} {ad.title} {ad.body}",
                              district)
        tail = " (без номера дома)" if soft else ""
        lines.append(f'📍 Улица: {html.escape(street)}{tail} — '
                     f'<a href="{html.escape(url, quote=True)}">Google Maps</a>')
    else:
        lines.append("📍 Улица: не указана")
    lines.append(f"📐 Площадь: {_num_fmt(ad.size) + ' м²' if ad.size else 'не указана'}")
    lines.append(f"💶 Цена: {f'{ad.price} €' if ad.price else 'не указана'}")
    if ad.rooms:
        lines.append(f"🚪 Комнат: {_num_fmt(ad.rooms)}")
    if district:
        lines.append(f"🗺 Район: {html.escape(district)}")
    _, wbs_text = wbs_fit(ad)
    lines.append(f"📄 WBS: {html.escape(wbs_text)}")
    level, note = jobcenter_chance(ad, cfg or {})
    jc_line = f"🏛 Jobcenter: шанс {CHANCE_LABELS.get(level, level)}"
    if note:
        jc_line += f" ({html.escape(note)})"
    lines.append(jc_line)
    lines.append(f'🔗 <a href="{html.escape(ad.url, quote=True)}">Ссылка на квартиру</a>')
    return "\n".join(lines)


async def broadcast(http, cfg, st, text: str):
    for chat_id in list(st["subs"]):
        await send(http, cfg, chat_id, text)
        await asyncio.sleep(0.4)


def _catalog_rows(st: dict, limit: int) -> list[dict]:
    all_rows = st.get("listings") or {}
    return sorted(all_rows.values(), key=lambda r: (r or {}).get("ts") or 0,
                  reverse=True)[:limit]


def _catalog_chunks(cfg: dict, rows: list[dict], head: str) -> list[str]:
    chunks: list[str] = []
    cur = head
    shown = 0
    for row in rows:
        ads = _to_ads([row])
        if not ads:
            continue
        shown += 1
        card = render(ads[0], index=shown, cfg=cfg)
        if len(cur) + len(card) + 2 > 3800 and cur != head:
            chunks.append(cur)
            cur = card
        else:
            cur = cur + "\n\n" + card
    if cur != head:
        chunks.append(cur)
    return chunks


async def send_digest(http, cfg, st) -> int:
    """Send the found-flat list to subscribers once after the first full scan."""
    all_rows = st.get("listings") or {}
    rows = _catalog_rows(st, 50)
    if not rows:
        st["ibw_digest_sent"] = True
        return 0
    head = (f"Первый полный скан завершён. Под фильтры подходит: {len(all_rows)}. "
            f"Показываю последние {len(rows)}.")
    chunks = _catalog_chunks(cfg, rows, head)
    for chat_id in list(st.get("subs") or []):
        for chunk in chunks:
            await send(http, cfg, chat_id, chunk)
            await asyncio.sleep(0.4)
    st["ibw_digest_sent"] = True
    return len(chunks)


# ---------------------------------------------------------------- cycle

def _to_ads(rows: list[dict]) -> list[Ad]:
    """Portal rows -> Ad without trusting the producer's key set. Missing keys
    become None, unknown keys are dropped, so Ad(**row) can never TypeError."""
    fields = ("key", "source", "title", "url", "price", "size", "rooms",
              "district", "body", "street", "developer", "cold", "extras",
              "wbs", "wbs_label", "wbs_special")
    out = []
    for row in rows:
        kw = {k: row.get(k) for k in fields}
        kw["key"] = str(kw.get("key") or "")
        kw["source"] = str(kw.get("source") or "portal")
        kw["title"] = str(kw.get("title") or "Immobilie")
        kw["url"] = str(kw.get("url") or "")
        kw["body"] = str(kw.get("body") or "")
        kw["wbs"] = str(kw.get("wbs") or "")
        kw["wbs_label"] = str(kw.get("wbs_label") or "")
        kw["wbs_special"] = bool(kw.get("wbs_special"))
        if not kw["url"].startswith("http"):
            continue
        if not kw.get("street"):
            kw["street"] = portals.extract_street(" ".join(
                str(x) for x in (kw["title"], kw.get("district"), kw["body"]) if x))
        if not kw.get("developer"):
            kw["developer"] = SOURCE_NAMES.get(kw["source"])
        out.append(Ad(**kw))
    return out


async def _enrich_wbs(http, cfg, st, ad: Ad, dl, budget: list[int]):
    """Fill WBS state from the card text, then (for the joint portal) from the
    landlord detail page once per listing; results are cached in state."""
    txt = f"{ad.title} | {ad.body}"
    label, special = parse_wbs_detail(txt)
    if label and not ad.wbs_label:
        ad.wbs_label = label
    if special:
        ad.wbs_special = True
    if not ad.wbs:
        low = txt.lower()
        if re.search(r"wbs[^.|]{0,25}(nicht erforderlich|nicht nötig|\bnein\b)", low):
            ad.wbs = "none"
        elif re.search(r"\bwbs\b", low):
            ad.wbs = "required"
    state = (ad.wbs or "").strip().lower()
    if state not in ("required", "unknown") or ad.wbs_label or ad.wbs_special:
        return
    cache = st.setdefault("wbs_cache", {})
    hit = cache.get(ad.url)
    if isinstance(hit, dict):
        ad.wbs_label = ad.wbs_label or str(hit.get("label") or "")
        ad.wbs_special = ad.wbs_special or bool(hit.get("special"))
        return
    if budget[0] <= 0 or dl.expired() or dl.left() < 30:
        return
    budget[0] -= 1
    try:
        r = await http.get(ad.url, headers=BASE_HEADERS, timeout=dl.timeout(12),
                           follow_redirects=True)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            for tag in soup(["script", "style"]):
                tag.decompose()
            dtext = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
            dlabel, dspecial = parse_wbs_detail(dtext)
            if state == "unknown" and _AGE_RE.search(dtext):
                dspecial = True
            ad.wbs_label = ad.wbs_label or dlabel
            ad.wbs_special = ad.wbs_special or dspecial
    except Exception as exc:
        log.info("wbs enrich failed %s: %s", ad.url, str(exc)[:80])
    cache[ad.url] = {"label": ad.wbs_label, "special": bool(ad.wbs_special)}
    await asyncio.sleep(0.25)


def _canon_url(url: str) -> str:
    try:
        p = urlparse(url)
    except ValueError:
        return url
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = unquote(p.path or "").rstrip("/")
    return f"{host}{path}"


def _fp_key(ad: Ad) -> str:
    """Fingerprint to catch the same flat published on inberlinwohnen and on a
    landlord site with a different URL."""
    if ad.size is None or ad.price is None or not ad.street:
        return ""
    dev = re.sub(r"[^a-z0-9]", "", _fold(ad.developer or ""))
    street = re.sub(r"[^a-z0-9]", "", _fold(ad.street or ""))
    if not dev or not street:
        return ""
    return f"fp:{dev}:{street}:{round(float(ad.size), 1)}:{int(ad.price)}"


def _real_seen_count(st: dict) -> int:
    return sum(1 for k in st.get("seen") or {}
               if not str(k).startswith(("u:", "fp:")))


def prune_disabled_sources(st: dict, cfg: dict) -> None:
    """Drop cached seen/listing rows of sources switched off in config."""
    sources = cfg.get("sources") or {}
    off = []
    if not sources.get("wggesucht"):
        off.append("wgg:")
    if not sources.get("kleinanzeigen"):
        off.append("ka:")
    if not sources.get("immoscout"):
        off.append("is24:")
    if not off:
        return
    prefixes = tuple(off)
    for key in ("seen", "listings"):
        node = st.get(key)
        if isinstance(node, dict):
            for k in list(node):
                if str(k).startswith(prefixes):
                    node.pop(k, None)


async def _ingest(http, cfg, st, ads, first, pushed, dl=None):
    cat = st.setdefault("listings", {})
    dl = dl or portals.NULL_DL
    filters = cfg.get("filters") or {}
    budget = [60 if first else 8]
    for ad in ads:
        if ad.key in st["seen"]:
            continue
        if not matches(ad, filters, cfg, pre=True):
            continue
        dup_keys = ["u:" + _canon_url(ad.url)]
        fp = _fp_key(ad)
        if fp:
            dup_keys.append(fp)
        if any(k in st["seen"] for k in dup_keys):
            continue
        await _enrich_wbs(http, cfg, st, ad, dl, budget)
        if not matches(ad, filters, cfg):
            continue
        now = int(time.time())
        st["seen"][ad.key] = now
        for k in dup_keys:
            st["seen"].setdefault(k, now)
        cat[ad.key] = {
            "key": ad.key, "source": ad.source, "title": ad.title,
            "url": ad.url, "price": ad.price, "size": ad.size,
            "rooms": ad.rooms, "district": ad.district, "body": ad.body[:300],
            "street": ad.street, "developer": ad.developer,
            "cold": ad.cold, "extras": ad.extras, "wbs": ad.wbs,
            "wbs_label": ad.wbs_label, "wbs_special": bool(ad.wbs_special),
            "ts": now,
        }
        if len(cat) > MAX_LISTINGS:
            newest = sorted(cat.items(), key=lambda kv: kv[1].get("ts", 0),
                            reverse=True)[:MAX_LISTINGS]
            st["listings"] = dict(newest)
            cat = st["listings"]
        if first and cfg.get("silent_first_run", True):
            continue
        if pushed >= MAX_PUSH_PER_RUN:
            log.warning("push cap reached, remainder next run")
            return pushed, True
        pushed += 1
        await broadcast(http, cfg, st, render(ad, cfg=cfg))
        await asyncio.sleep(0.3)
    return pushed, False


async def run_cycle(http, cfg, st, dl) -> int:
    first = len(st["seen"]) == 0
    pushed = 0
    scanned = 0
    prune_portal_state(st)
    prune_disabled_sources(st, cfg)
    stats = st.setdefault("portal_stats", {})

    for name, fetcher in FETCHERS.items():
        if not (cfg.get("sources") or {}).get(name):
            continue
        if dl.expired():
            log.warning("deadline hit before source %s", name)
            break
        full_ibw = name == "inberlinwohnen" and not st.get("ibw_full_scan")
        src_cfg = dict(cfg, _ibw_full_scan=True) if full_ibw else cfg
        try:
            ads = await fetcher(http, src_cfg, dl)
        except Exception as exc:
            log.warning("%s failed: %s", name, exc)
            continue
        if full_ibw:
            st["ibw_full_scan"] = True
        scanned += len(ads)
        log.info("%s: %d ads", name, len(ads))
        silent = first or (full_ibw and cfg.get("silent_first_run", True))
        pushed, capped = await _ingest(http, cfg, st, ads, silent, pushed, dl)
        if (name == "inberlinwohnen" and st.get("ibw_full_scan")
                and not st.get("ibw_digest_sent")):
            n = await send_digest(http, cfg, st)
            log.info("first-scan digest: %d message(s)", n)
        if capped:
            return pushed
        await asyncio.sleep(0.8 + random.random() * 0.5)

    if st.get("ibw_full_scan") and not st.get("ibw_digest_sent"):
        n = await send_digest(http, cfg, st)
        log.info("first-scan digest: %d message(s)", n)

    for name in portals.enabled_names():
        if dl.expired():
            log.warning("deadline hit before portal %s", name)
            break
        cached = (st.get("portal_urls") or {}).get(name)
        try:
            raw, used = await portals.fetch(http, name, cached_url=cached, dl=dl)
            ads = _to_ads(raw)
        except portals.PortalEmpty as exc:
            log.warning("portal %s EMPTY: %s", name, exc)
            stats[name] = {"count": 0, "status": "empty",
                           "error": str(exc)[:200], "ts": int(time.time()),
                           "url": cached or ""}
            continue
        except httpx.HTTPError as exc:
            log.warning("portal %s NET: %s", name, exc)
            stats[name] = {"count": 0, "status": "net",
                           "error": f"{type(exc).__name__}: {exc}"[:200],
                           "ts": int(time.time()), "url": cached or ""}
            continue
        except Exception as exc:
            log.warning("portal %s failed: %s", name, exc)
            stats[name] = {"count": 0, "status": "error",
                           "error": str(exc)[:200], "ts": int(time.time()),
                           "url": cached or ""}
            continue
        st.setdefault("portal_urls", {})[name] = used
        stats[name] = {"count": len(ads), "status": "ok", "error": "",
                       "ts": int(time.time()), "url": used}
        scanned += len(ads)
        log.info("portal %s: %d ads from %s", name, len(ads), used)
        pushed, capped = await _ingest(http, cfg, st, ads, first, pushed)
        if capped:
            return pushed

    log.info("done: scanned %d, pushed %d, %.0fs", scanned, pushed,
             RUN_BUDGET_SEC - dl.left())
    return pushed


# ---------------------------------------------------------------- commands

async def cmd_set(http, cfg, chat_id: int, rest: str):
    parts = rest.split(None, 1)
    if len(parts) != 2:
        await send(http, cfg, chat_id, "Формат: /set filters.max_rent_warm 1200")
        return
    key, raw = parts
    kind = SETTABLE.get(key)
    if kind is None:
        await send(http, cfg, chat_id, "Можно: " + ", ".join(sorted(SETTABLE)))
        return
    try:
        value = coerce(raw, kind)
    except Exception as exc:
        await send(http, cfg, chat_id, f"Не понял значение: {exc}")
        return
    set_path(cfg, key, value)
    save_config(cfg)
    await send(http, cfg, chat_id, f"{key} = {json.dumps(value, ensure_ascii=False)}")


async def cmd_list(http, cfg, chat_id: int, st: dict, rest: str):
    try:
        limit = int(rest.strip()) if rest.strip() else 10
    except ValueError:
        limit = 10
    limit = max(1, min(limit, 50))
    prune_disabled_sources(st, cfg)
    all_rows = st.get("listings") or {}
    rows = _catalog_rows(st, limit)
    if not rows:
        await send(http, cfg, chat_id,
                   "Пока пусто: бот ещё не нашёл квартир под фильтры.")
        return
    head = f"Найдено под фильтры: {len(all_rows)}. Показываю последние {len(rows)}."
    for chunk in _catalog_chunks(cfg, rows, head):
        await send(http, cfg, chat_id, chunk)
        await asyncio.sleep(0.4)


async def cmd_wbs(http, cfg, chat_id: int):
    h = max(1, int(cfg.get("household_size") or 1))
    level = int(cfg.get("wbs_level") or 100)
    if level not in WBS_LIMITS:
        level = 100
    lines = [f"Твой профиль: {h} чел., WBS {level}.", ""]
    lines.append("WBS (Berlin 2026), доход в год:")
    for lv in (100, 140, 160, 180, 220):
        mark = "  ← твой" if lv == level else ""
        lines.append(f"• WBS {lv}: до {wbs_income_limit(lv, h)} € на {h} чел.{mark}")
    lines.append("WBS 100: +4 100 € за каждого следующего, +500 € за ребёнка.")
    lines.append("")
    lines.append(f"Jobcenter Berlin (AV-Wohnen 2026), {h} чел.:")
    reg = jc_base(h, False) + jc_heat(h)
    soc = jc_base(h, True) + jc_heat(h)
    lines.append(f"• обычная квартира: {jc_base(h, False):.0f} € + отопление {jc_heat(h):.0f} € = {reg:.0f} €")
    lines.append(f"• соцжильё / WBS: {jc_base(h, True):.0f} € + отопление {jc_heat(h):.0f} € = {soc:.0f} €")
    klima = JC_KLIMA.get(min(h, 5), JC_KLIMA[5]) + max(0, h - 5) * JC_KLIMA_EXTRA
    lines.append(f"• климбонус (хороший дом): +{klima:.0f} €; с 07.2026 максимум 1,5× лимита")
    lines.append("Шанс: высокий — до лимита, средний — до лимита соцжилья, низкий — +5%.")
    lines.append("")
    lines.append("Квартиры с «WBS нужен» подходят для WBS 100 (кроме особых требований:")
    lines.append("особый жилой спрос, 60+, студенты, WG — бот их исключает).")
    lines.append("Поменять: /set household_size 2")
    await send(http, cfg, chat_id, "<pre>" + html.escape("\n".join(lines)) + "</pre>")


async def handle_update(http, cfg, st, upd: dict) -> bool:
    msg = upd.get("message")
    if not msg:
        return False
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return False
    cmd, _, rest = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    force = False

    if cmd == "/start":
        if chat_id not in st["subs"]:
            st["subs"].append(chat_id)
        await send(http, cfg, chat_id,
                   "Подписал. Бот работает постоянно и отвечает за несколько секунд.\n"
                   "Новые квартиры приходят сюда автоматически.\n\n" + HELP)
    elif cmd == "/stop":
        st["subs"] = [c for c in st["subs"] if c != chat_id]
        await send(http, cfg, chat_id, "Отписал. Вернёшься — /start.")
    elif cmd == "/pause":
        st["paused"] = True
        await send(http, cfg, chat_id, "Пауза.")
    elif cmd == "/resume":
        st["paused"] = False
        await send(http, cfg, chat_id, "Погнали.")
    elif cmd == "/now":
        force = True
        await send(http, cfg, chat_id, "Проверяю сейчас.")
    elif cmd == "/list":
        await cmd_list(http, cfg, chat_id, st, rest)
    elif cmd == "/wbs":
        await cmd_wbs(http, cfg, chat_id)
    elif cmd == "/filters":
        await send(http, cfg, chat_id, "<pre>" + html.escape(
            json.dumps(cfg["filters"], indent=2, ensure_ascii=False)) + "</pre>")
    elif cmd == "/sources":
        await send(http, cfg, chat_id, "<pre>" + html.escape(
            json.dumps(cfg["sources"], indent=2, ensure_ascii=False)) + "</pre>")
    elif cmd == "/portals":
        rows = []
        for name in portals.names():
            p = portals.get(name)
            if not p.get("enabled"):
                rows.append(f"выкл  {name}")
                continue
            stat = (st.get("portal_stats") or {}).get(name) or {}
            status = stat.get("status") or ("—" if not stat else "?")
            tail = f" · {stat.get('count', 0)} шт · {status}" if stat else ""
            u = stat.get("url") or ""
            if u:
                path = "/" + u.split("/", 3)[-1] if u.count("/") >= 3 else u
                tail += f" · {path[:44]}"
            if stat.get("error") and status != "ok":
                tail += f"\n     {stat['error']}"
            rows.append(f"вкл   {name}{tail}")
        pending = st.get("portal_toggles") or {}
        if pending:
            rows.append("")
            rows.append("ждёт применения: " + ", ".join(
                f"{k}={'on' if v else 'off'}" for k, v in pending.items()))
        await send(http, cfg, chat_id, "<pre>" + html.escape("\n".join(rows)) + "</pre>")
    elif cmd == "/portal":
        parts = rest.split()
        verb = parts[1].lower() if len(parts) == 2 else ""
        if len(parts) != 2 or verb not in ("on", "off", "вкл", "выкл", "reset"):
            await send(http, cfg, chat_id,
                       "Формат: /portal degewo on | off | reset\n"
                       "reset сбрасывает запомненный рабочий URL")
            return False
        name = parts[0]
        if not portals.toggle_intent(name, False):
            await send(http, cfg, chat_id, "нет такого портала")
            return False
        if verb == "reset":
            st.get("portal_urls", {}).pop(name, None)
            st.get("portal_stats", {}).pop(name, None)
            await send(http, cfg, chat_id,
                       f"{name}: кеш URL и статус сброшены")
            return False
        flag = verb in ("on", "вкл")
        st.setdefault("portal_toggles", {})[name] = flag
        await send(http, cfg, chat_id,
                   f"{name} → {'вкл' if flag else 'выкл'}, применится в следующем прогоне")
    elif cmd == "/stats":
        last = int(st.get("last_run") or 0)
        when = (time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(last))
                if last else "ещё не было")
        enabled = portals.enabled_names()
        pstats = st.get("portal_stats") or {}
        ok = sum(1 for n in enabled
                 if (pstats.get(n) or {}).get("status") == "ok")
        await send(http, cfg, chat_id,
                   f"в базе: {_real_seen_count(st)} объявлений\n"
                   f"подписчиков: {len(st['subs'])}\n"
                   f"площадок вкл: {len(enabled)}, ok: {ok}\n"
                   f"последний прогон: {when}")
    elif cmd == "/set":
        await cmd_set(http, cfg, chat_id, rest)
    else:
        await send(http, cfg, chat_id, HELP)
    return force


async def poll_updates(http, cfg, st, wait: int = 0) -> bool:
    params = {"offset": st.get("offset", 0), "timeout": wait,
              "allowed_updates": ["message"]}
    try:
        updates = await tg_call(http, cfg["bot_token"], "getUpdates",
                                _timeout=wait + 30, **params)
    except Exception as exc:
        log.warning("getUpdates: %s", exc)
        return False
    force = False
    for upd in updates:
        st["offset"] = upd["update_id"] + 1
        try:
            if await handle_update(http, cfg, st, upd):
                force = True
        except Exception:
            log.exception("handler failed")
    return force


# ---------------------------------------------------------------- entry

def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


async def one_pass():
    setup_logging()
    t_start = time.time()
    log.info("run start pid=%s budget=%ss", os.getpid(), RUN_BUDGET_SEC)
    cfg = load_config()
    st = load_state()
    dl = portals.Deadline(RUN_BUDGET_SEC)
    async with httpx.AsyncClient(follow_redirects=True,
                                 timeout=httpx.Timeout(REQUEST_TIMEOUT)) as http:
        force = await poll_updates(http, cfg, st)
        changed = portals.apply_toggles(st)
        if changed:
            log.info("portal toggles applied: %s", ", ".join(changed))
        if force or not st.get("paused"):
            await run_cycle(http, cfg, st, dl)
        else:
            log.info("paused, skipping cycle")
    st["last_run"] = int(t_start)
    save_state(st)
    log.info("run end in %.1fs", time.time() - t_start)


async def loop_mode():
    """Long-running mode for GitHub Actions: answers commands within seconds
    (Telegram long poll) and scans listings every poll_interval_sec in the
    background. Stops by itself before the 6h job limit so state is committed."""
    setup_logging()
    started = time.time()
    cfg = load_config()
    st = load_state()
    poll_interval = max(60, int(cfg.get("poll_interval_sec", 180)))
    log.info("loop start pid=%s max=%ss poll=%ss", os.getpid(),
             LOOP_MAX_SEC, poll_interval)
    next_cycle = 0.0
    cycle_task: asyncio.Task | None = None
    rerun = False
    async with httpx.AsyncClient(follow_redirects=True,
                                 timeout=httpx.Timeout(REQUEST_TIMEOUT)) as http:
        while time.time() - started < LOOP_MAX_SEC:
            before = (st.get("offset"), tuple(st.get("subs") or []),
                      bool(st.get("paused")))
            try:
                force = await poll_updates(http, cfg, st, wait=LOOP_POLL_WAIT)
            except Exception:
                log.exception("poll failed")
                force = False
            if force:
                rerun = True
            dirty = before != (st.get("offset"), tuple(st.get("subs") or []),
                               bool(st.get("paused")))
            try:
                if portals.apply_toggles(st):
                    dirty = True
            except Exception:
                log.exception("toggles failed")
            if cycle_task is not None and cycle_task.done():
                try:
                    log.info("cycle done: pushed %s", cycle_task.result())
                except Exception:
                    log.exception("cycle failed")
                cycle_task = None
                next_cycle = time.time() + poll_interval
                dirty = True
            now = time.time()
            if cycle_task is None and (rerun or (not st.get("paused")
                                                 and now >= next_cycle)):
                rerun = False
                st["last_run"] = int(now)
                cycle_task = asyncio.create_task(
                    run_cycle(http, cfg, st, portals.Deadline(RUN_BUDGET_SEC)))
                dirty = True
            if dirty:
                save_state(st)
    if cycle_task is not None:
        try:
            await asyncio.wait_for(cycle_task, timeout=90)
        except Exception:
            log.warning("cycle cut at loop end")
    save_state(st)
    log.info("loop end after %.0fs", time.time() - started)


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        if "--discover-all" in args:
            asyncio.run(portals.discover_all())
        elif "--discover" in args:
            i = args.index("--discover")
            asyncio.run(portals.discover(args[i + 1] if i + 1 < len(args) else ""))
        elif "--probe-all" in args:
            asyncio.run(portals.probe_all())
        elif "--probe" in args:
            i = args.index("--probe")
            asyncio.run(portals.probe(args[i + 1] if i + 1 < len(args) else ""))
        elif "--loop" in args:
            asyncio.run(loop_mode())
        else:
            asyncio.run(one_pass())
    except KeyboardInterrupt:
        pass
