#!/usr/bin/env python3
"""Berlin rental bot: Telegram commands + scraped listings, one pass per run.

State (seen ads, subscribers, update offset, portal toggles, learned portal URLs)
lives in state.json inside STATE_DIR (the private state repo in Actions),
committed back by the workflow so runs are stateless between invocations.
Portal selectors live in portals.json and are never written by a command
handler — only by portals.apply_toggles under a lock.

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
import math
import os
import random
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, quote_plus, unquote, urlparse
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

import portals

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
# Subscriber data lives in a private repo. Actions sets STATE_DIR to its
# checkout; locally it defaults to the folder of this file.
STATE_DIR = Path(os.environ.get("STATE_DIR") or ROOT)
STATE_PATH = STATE_DIR / "state.json"
STATE_BACKUP_PATH = STATE_DIR / "state.backup.json"

try:
    BERLIN_TZ = ZoneInfo("Europe/Berlin")
except Exception:
    BERLIN_TZ = timezone.utc

log = logging.getLogger("flatbot")

MAX_PUSH_PER_RUN = 25
MAX_PRIORITY_PUSH_PER_RUN = 10
RUN_BUDGET_SEC = 420
STATE_KEEP_DAYS = 45
MAX_SEEN = 20000
MAX_LISTINGS = 150
REQUEST_TIMEOUT = 15
LOOP_MAX_SEC = int(os.environ.get("LOOP_MAX_SEC", "19500"))
LOOP_POLL_WAIT = 15
ALERT_COOLDOWN = 6 * 3600
QUALITY_VERSION = 2
REMOVE_PUSH_LIMIT = 8
GEO_KEEP_DAYS = 180
OUTBOX_MAX = 150
OUTBOX_TTL = 3 * 86400
OUTBOX_MAX_TRIES = 20
OUTBOX_DRAIN_MAX = 25
SOURCE_MISS_LIMIT = {"inberlinwohnen": 2, "kleinanzeigen": 3, "immowelt": 3,
                     "ohne_makler": 3, "wggesucht": 3, "immoscout": 3}
IBW_FULL_SCAN_PERIOD = 2 * 3600
ALIVE_TIMEOUT = 6.0
ALIVE_PERIOD_PRIO = 20 * 60
ALIVE_CHECK_MAX = 8
# Folded (ascii, lowercase) phrases that mean the listing page is gone.
ALIVE_GONE_MARKERS = (
    "anzeige ist nicht mehr verfugbar",
    "anzeige wurde geloscht",
    "anzeige nicht gefunden",
    "anzeige ist leider nicht mehr",
    "diese anzeige ist nicht mehr",
    "inserat ist nicht mehr verfugbar",
    "inserat nicht mehr verfugbar",
    "wohnung ist nicht mehr verfugbar",
    "wohnung nicht mehr verfugbar",
    "objekt nicht mehr verfugbar",
    "angebot ist nicht mehr verfugbar",
    "nicht mehr online",
)

DEFAULTS = {
    "bot_token": "",
    "poll_interval_sec": 120,
    "silent_first_run": True,
    "apply_remind_hours": 12,
    "radius_km": 10,
    "household_size": 1,
    "wbs_level": 100,
    "daily_summary_hour": 20,
    "pages": {"inberlinwohnen": 4, "kleinanzeigen": 3, "wggesucht": 1},
    "sources": {"inberlinwohnen": True, "kleinanzeigen": True,
                "wggesucht": False, "immoscout": False,
                "immowelt": True, "ohne_makler": True},
    "filters": {
        "min_rent_warm": 0,
        "max_rent_warm": 650,
        "min_rooms": 1.0,
        "max_rooms": 3.0,
        "min_size_m2": 20,
        "max_size_m2": 50,
        "require_price": True,
        "districts": [],
        "priority_districts": [],
        "near_limit_pct": 10,
        "max_walk_min_to_metro": 0,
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
    "daily_summary_hour": int,
    "apply_remind_hours": int,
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
    "filters.priority_districts": list,
    "filters.max_walk_min_to_metro": int,
    "filters.near_limit_pct": int,
    "filters.exclude_keywords": list,
    "filters.require_keywords": list,
}

HELP = (
    "Команды:\n"
    "/filters — текущие фильтры (у каждого подписчика свои)\n"
    "/set filters.max_rent_warm 650 — поменять значение (только у тебя)\n"
    "/set filters.districts Mitte,Kreuzberg — районы (пусто = весь Берлин)\n"
    "/set filters.exclude_keywords WG-Zimmer,Tauschwohnung\n"
    "/set filters.require_keywords Balkon,Aufzug — обязательные слова (любое из них)\n"
    "/sources — какие источники включены\n"
    "/portals — площадки застройщиков и их статус\n"
    "/portal degewo off — включить/выключить площадку (только владелец)\n"
    "/portal degewo reset — забыть запомненный URL площадки (только владелец)\n"
    "Напоминание: нажми «✅ Откликнулся» под квартирой — напоминать не буду.\n"
    "/now — прогнать проверку сразу\n"
    "/list — список найденных квартир (кнопки «Скрыть», «Откликнулся», «Письмо» и «Ещё»)\n"
    "/list 25 — показать больше квартир из списка\n"
    "/wbs — требования WBS 100 и лимиты Jobcenter\n"
    "/limit — лимиты Jobcenter и текущий порог цены\n"
    "/apply — готовый текст письма и список документов\n"
    "/apply 2 — то же письмо под квартиру №2 из /list\n"
    "/status — что делает бот и статус всех источников\n"
    "/menu — меню: мой поиск и критерии\n"
    "Меню — в синей кнопке «Меню» рядом с полем ввода: «🏠 Мой поиск», «⚙️ Фильтры», «📋 Список квартир», «📝 Письмо», «📊 Статус», «❓ Помощь»\n"
    "⚙️ Фильтры — меню: цена, площадь, комнаты, районы, метро, WBS, слова\n"
    "⭐ Приоритетные районы — кнопки с названиями в «⚙️ Фильтры → ⭐ Приоритетные районы»\n"
    "/set filters.max_walk_min_to_metro 10 — отсев дальше N минут пешком до метро\n"
    "/set filters.priority_districts Mitte,Pankow — приоритетные районы (⭐ и быстрый пинг)\n"
    "/set filters.near_limit_pct 10 — «почти подходит»: до +10% к цене (0 = выкл)\n"
    "/set apply_remind_hours 12 — напоминание об отклике через N часов (0 = выкл)\n"
    "/pause, /resume\n"
    "/stats\n"
    "/admin — админ-панель: подписчики и их Telegram-аккаунты (только владелец)\n"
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
    so /set never stores the token in config.json (the file lives in the
    private state repo at runtime)."""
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
            log.warning("state.json unreadable, trying backup")
            st = {}
            try:
                if STATE_BACKUP_PATH.exists():
                    st = json.loads(STATE_BACKUP_PATH.read_text(encoding="utf-8"))
                    log.warning("state restored from backup")
            except (json.JSONDecodeError, OSError):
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
    st.setdefault("warm_cache", {})
    st.setdefault("outbox", [])
    st.setdefault("ibw_full_ts", 0)
    st.setdefault("geo_cache", {})
    st.setdefault("alerts", {})
    st.setdefault("hidden", {})
    st.setdefault("users", {})
    st.setdefault("hidden_by_user", {})
    st.setdefault("applied_by_user", {})
    st.setdefault("reminded_by_user", {})
    st.setdefault("owner_id", None)
    st.setdefault("last_catalog_count", 0)
    st.setdefault("source_stats", {})
    st.setdefault("day_stats", {})
    st.setdefault("daily_summary_day", "")
    st.setdefault("last_run", 0)
    st.setdefault("next_cycle_at", 0)
    if not isinstance(st["seen"], dict):
        st["seen"] = {}
    if not isinstance(st["listings"], dict):
        st["listings"] = {}
    if not isinstance(st["wbs_cache"], dict):
        st["wbs_cache"] = {}
    if not isinstance(st["warm_cache"], dict):
        st["warm_cache"] = {}
    if not isinstance(st["outbox"], list):
        st["outbox"] = []
    if not isinstance(st["geo_cache"], dict):
        st["geo_cache"] = {}
    if not isinstance(st["alerts"], dict):
        st["alerts"] = {}
    if not isinstance(st["hidden"], dict):
        st["hidden"] = {}
    if not isinstance(st["users"], dict):
        st["users"] = {}
    if not isinstance(st["hidden_by_user"], dict):
        st["hidden_by_user"] = {}
    if not isinstance(st["applied_by_user"], dict):
        st["applied_by_user"] = {}
    if not isinstance(st["reminded_by_user"], dict):
        st["reminded_by_user"] = {}
    if not isinstance(st["source_stats"], dict):
        st["source_stats"] = {}
    if not isinstance(st["day_stats"], dict):
        st["day_stats"] = {}
    if not st.get("owner_id") and isinstance(st.get("subs"), list) and st["subs"]:
        try:
            st["owner_id"] = int(st["subs"][0])
        except (TypeError, ValueError):
            pass
    if not st.get("subs_healed"):
        subs = st.get("subs")
        if not isinstance(subs, list):
            subs = []
        known = set()
        for c in subs:
            try:
                known.add(int(c))
            except (TypeError, ValueError):
                pass
        restored = 0
        for uid, u in (st.get("users") or {}).items():
            if not isinstance(u, dict) or u.get("unsubscribed"):
                continue
            if not isinstance(u.get("filters"), dict) or not u.get("filters"):
                continue
            try:
                cid = int(uid)
            except (TypeError, ValueError):
                continue
            if cid not in known:
                subs.append(cid)
                known.add(cid)
                restored += 1
        st["subs"] = subs
        st["subs_healed"] = True
        if restored:
            log.info("restored %d subscriber(s) with personal filters", restored)
    normalize_portal_rows(st)
    prune_portal_state(st)
    return st


def normalize_portal_rows(st: dict) -> None:
    """Fix stored rows from portals whose district/WBS parsing changed."""
    rows = st.get("listings") or {}
    if not isinstance(rows, dict):
        return
    pdata = portals.load()
    for row in rows.values():
        if not isinstance(row, dict):
            continue
        src = row.get("source")
        if src == "adler":
            dist = str(row.get("district") or "").strip()
            if not dist or dist == "Berlin" or re.fullmatch(r"\d{5}", dist):
                fixed = portals._district(row.get("body") or "")
                if fixed:
                    row["district"] = fixed
        if src not in pdata:
            continue
        if not row.get("wbs"):
            txt = " ".join(filter(None, [str(row.get("title") or ""),
                                         str(row.get("body") or "")]))
            wbs = portals._wbs_from_text(txt)
            if not wbs:
                wbs = str((pdata.get(src) or {}).get("wbs_default") or "")
            if wbs:
                row["wbs"] = wbs


def prune_portal_state(st: dict) -> None:
    """Forget cached status/URL/seen/listing data of portals switched off."""
    data = portals.load()
    off = {n for n, p in data.items() if not (p or {}).get("enabled")}
    if not off:
        return
    for key in ("portal_stats", "portal_urls", "warm_cache"):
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


def _row_seen_keys(row) -> set[str]:
    """Keys that a catalog row and its duplicate checks put into seen."""
    out: set[str] = set()
    if not isinstance(row, dict):
        return out
    if row.get("key"):
        out.add(str(row["key"]))
    url = str(row.get("url") or "")
    if url:
        out.add("u:" + _canon_url(url))
    ads = _to_ads([row])
    if ads:
        fp = _fp_key(ads[0])
        if fp:
            out.add(fp)
    return out


def _trim_catalog(st: dict) -> None:
    """Keep the catalog within MAX_LISTINGS: removed rows go first, then the
    oldest ones. Forget seen keys of dropped rows, so a flat that is still on
    its site is checked again and returns to the catalog instead of being
    ignored forever."""
    cat = st.get("listings")
    if not isinstance(cat, dict) or len(cat) <= MAX_LISTINGS:
        return
    def rank(kv):
        row = kv[1] if isinstance(kv[1], dict) else {}
        return (0 if row.get("removed") else 1, int(row.get("ts") or 0))
    keep = dict(sorted(cat.items(), key=rank, reverse=True)[:MAX_LISTINGS])
    dropped = [row for key, row in cat.items() if key not in keep]
    st["listings"] = keep
    seen = st.get("seen")
    if not isinstance(seen, dict):
        return
    used: set[str] = set()
    for row in keep.values():
        used.update(_row_seen_keys(row))
    for row in dropped:
        for key in _row_seen_keys(row):
            if key not in used:
                seen.pop(key, None)


def save_state(st: dict):
    prune_portal_state(st)
    cutoff = int(time.time()) - STATE_KEEP_DAYS * 86400
    seen = {k: v for k, v in list(st["seen"].items()) if int(v) >= cutoff}
    if len(seen) > MAX_SEEN:
        newest = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN]
        seen = dict(newest)
    st["seen"] = seen
    _trim_catalog(st)
    gc = st.get("geo_cache")
    if isinstance(gc, dict):
        gcut = int(time.time()) - GEO_KEEP_DAYS * 86400
        st["geo_cache"] = {k: v for k, v in gc.items()
                           if int((v or {}).get("ts") or 0) >= gcut}
    try:
        if STATE_PATH.exists():
            old_text = STATE_PATH.read_text(encoding="utf-8")
            json.loads(old_text)
            btmp = STATE_BACKUP_PATH.with_suffix(".json.tmp")
            btmp.write_text(old_text, encoding="utf-8")
            btmp.replace(STATE_BACKUP_PATH)
    except (json.JSONDecodeError, OSError):
        pass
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
    metro_min: int | None = None
    metro_station: str = ""
    posted: int | None = None     # unix ts when the listing was published
    posted_exact: bool = False    # True when the source gave date and time


SOURCE_NAMES = {
    "kleinanzeigen": "Kleinanzeigen",
    "wggesucht": "WG-Gesucht",
    "immoscout": "ImmobilienScout24",
    "immowelt": "Immowelt",
    "ohne_makler": "Ohne-Makler",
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
    m = (re.search(r"(\d+(?:[.,]\d+)?)\s*-?\s*(?:Zimmer|Zi\.)", text, re.I)
         or re.search(r"Zimmer\s*:?\s*(\d+(?:[.,]\d+)?)", text, re.I))
    if m:
        rooms = float(m.group(1).replace(",", "."))
    if size is None:
        m = re.search(r"\b(\d+)\s+(\d+(?:[.,]\d+)?)\s*m²", text)
        if m:
            rooms = rooms if rooms is not None else float(m.group(1))
            size = float(m.group(2).replace(",", "."))
    return size, rooms


def _parse_posted(text: str | None, now: int | None = None) -> tuple[int, bool] | None:
    """German listing date -> (unix ts, time_known), Berlin time.
    Understands 'Heute, 15:30', 'Gestern, 23:20' and '21.12.2026'."""
    if not text:
        return None
    t = str(text)
    base = int(now) if now is not None else int(time.time())
    now_dt = datetime.fromtimestamp(base, BERLIN_TZ)
    m = re.search(r"\b(heute|gestern),?\s*(\d{1,2}):(\d{2})\b", t, re.I)
    if m:
        day = now_dt.date()
        if m.group(1).lower() == "gestern":
            day -= timedelta(days=1)
        try:
            dt = datetime(day.year, day.month, day.day,
                          int(m.group(2)), int(m.group(3)), tzinfo=BERLIN_TZ)
        except ValueError:
            return None
        return int(dt.timestamp()), True
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})\b"
                  r"(?:[,\s]+(\d{1,2}):(\d{2}))?", t)
    if m:
        day, mon, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if year < 100:
            year += 2000
        hh = int(m.group(4)) if m.group(4) is not None else 0
        mm = int(m.group(5)) if m.group(5) is not None else 0
        try:
            dt = datetime(year, mon, day, hh, mm, tzinfo=BERLIN_TZ)
        except ValueError:
            return None
        return int(dt.timestamp()), m.group(4) is not None
    return None


def _district(text: str) -> str | None:
    m = re.search(r"Berlin\s*\(([^)]{2,40})\)", text)
    if m:
        return "Berlin " + m.group(1).strip()
    m = re.search(r"\b(1\d{4})\s+Berlin(?:\s+([A-ZÄÖÜ][\wÄÖÜäöüß-]+))?", text)
    if m:
        return " ".join(p for p in m.groups() if p)
    return _district_from_text(text)


_BERLIN_BEZIRKE = (
    "Mitte", "Friedrichshain-Kreuzberg", "Pankow",
    "Charlottenburg-Wilmersdorf", "Spandau", "Steglitz-Zehlendorf",
    "Tempelhof-Schöneberg", "Neukölln", "Treptow-Köpenick",
    "Marzahn-Hellersdorf", "Lichtenberg", "Reinickendorf",
)

_BERLIN_ORTS_TEILE = {
    "Mitte": ["Moabit", "Wedding", "Tiergarten", "Hansaviertel",
              "Alexanderplatz", "Rosenthaler Platz"],
    "Friedrichshain-Kreuzberg": ["Friedrichshain", "Kreuzberg",
                                "Boxhagener Platz", "Hermannplatz",
                                "Warschauer Straße"],
    "Pankow": ["Pankow", "Prenzlauer Berg", "Weißensee", "Heinersdorf",
               "Blankenburg", "Karow", "Französisch Buchholz", "Rosenthal",
               "Niederschönhausen", "Wilhelmsruh", "Blankenfelde",
               "Kollwitzplatz", "Schönhauser Allee"],
    "Charlottenburg-Wilmersdorf": ["Charlottenburg-Nord", "Charlottenburg",
                                   "Wilmersdorf", "Westend", "Grunewald",
                                   "Halensee", "Schmargendorf",
                                   "Kurfürstendamm", "Savignyplatz"],
    "Spandau": ["Spandau", "Staaken", "Gatow", "Kladow", "Hakenfelde",
                "Falkenhagener Feld", "Haselhorst", "Siemensstadt",
                "Wilhelmstadt"],
    "Steglitz-Zehlendorf": ["Steglitz", "Zehlendorf", "Lankwitz",
                            "Lichterfelde", "Dahlem", "Nikolassee", "Wannsee",
                            "Schlachtensee"],
    "Tempelhof-Schöneberg": ["Tempelhof", "Schöneberg", "Mariendorf",
                             "Marienfelde", "Lichtenrade", "Friedenau"],
    "Neukölln": ["Neukölln", "Britz", "Buckow", "Rudow", "Gropiusstadt"],
    "Treptow-Köpenick": ["Treptow", "Köpenick", "Adlershof", "Altglienicke",
                         "Bohnsdorf", "Grünau", "Müggelheim", "Rahnsdorf",
                         "Friedrichshagen", "Schmöckwitz", "Oberschöneweide",
                         "Niederschöneweide", "Johannisthal"],
    "Marzahn-Hellersdorf": ["Marzahn", "Hellersdorf", "Biesdorf", "Kaulsdorf",
                            "Mahlsdorf"],
    "Lichtenberg": ["Lichtenberg", "Friedrichsfelde", "Karlshorst", "Rummelsburg",
                    "Fennpfuhl", "Hohenschönhausen", "Alt-Hohenschönhausen",
                    "Neu-Hohenschönhausen", "Wartenberg", "Falkenberg",
                    "Frankfurter Allee"],
    "Reinickendorf": ["Reinickendorf", "Tegel", "Heiligensee", "Hermsdorf",
                      "Frohnau", "Waidmannslust", "Wittenau",
                      "Märkisches Viertel", "Lübars", "Borsigwalde",
                      "Konradshöhe"],
}
_PLACE_PATTERNS: list[tuple[re.Pattern, str]] | None = None


def _place_patterns() -> list[tuple[re.Pattern, str]]:
    global _PLACE_PATTERNS
    if _PLACE_PATTERNS is None:
        pats: list[tuple[re.Pattern, str]] = []
        for bez, places in _BERLIN_ORTS_TEILE.items():
            names = list(places) + ([bez] if bez != "Mitte" else [])
            for name in sorted(set(names), key=len, reverse=True):
                f = _fold(name)
                if f:
                    pats.append((re.compile(
                        r"(?<![a-z0-9])" + re.escape(f) + r"(?![a-z0-9])"), bez))
        pats.sort(key=lambda x: -len(x[0].pattern))
        _PLACE_PATTERNS = pats
    return _PLACE_PATTERNS


def _district_from_text(text: str) -> str | None:
    """Berlin Bezirk from a district or Ortsteil name in free text."""
    low = _fold(text)
    if not low:
        return None
    for pat, bez in _place_patterns():
        if pat.search(low):
            return bez
    if re.search(r"(?:berlin[\s-]+mitte\b|\bmitte\s*[,/()\-–]|\(\s*mitte\s*\)"
                 r"|\bin\s+mitte\b|\bmitte\s+berlin\b)", low):
        return "Mitte"
    return None


def _bezirk_name(raw: str) -> str:
    """Canonical Bezirk name for an OSM address part."""
    f = _fold(raw or "")
    if not f:
        return ""
    for bez in _BERLIN_BEZIRKE:
        if _fold(bez) == f:
            return bez
    for bez, places in _BERLIN_ORTS_TEILE.items():
        for pl in places:
            if _fold(pl) == f:
                return bez
    return ""


def _berlin_plz(text: str) -> str:
    m = re.search(r"\b(1[0-4]\d{3})\b", text or "")
    return m.group(1) if m else ""


_BERLIN_WORD_RE = re.compile(r"\bberlin\b", re.I)
_BERLIN_PLZ_RE = re.compile(r"^(?:1[0-3]\d{3}|14[01]\d{2})$")


def _ad_is_berlin(obj) -> bool:
    """True when the ad is in Berlin. Explicit non-Berlin cities/PLZ are
    rejected; Berlin-only sources stay trusted when no location is present."""
    if isinstance(obj, dict):
        vals = [obj.get(k) for k in ("title", "district", "body", "street")]
        src = str(obj.get("source") or "")
    else:
        vals = [getattr(obj, k, None) for k in ("title", "district", "body", "street")]
        src = str(getattr(obj, "source", "") or "")
    txt = " ".join(str(v) for v in vals if v)
    if _BERLIN_WORD_RE.search(txt):
        return True
    plzs = re.findall(r"\b(\d{5})\b", txt)
    if any(_BERLIN_PLZ_RE.match(p) for p in plzs):
        return True
    if plzs:
        return False
    return src != "kleinanzeigen"


_KA_SWAP_RE = re.compile(
    r"\btauschwohnung\w*|\bwohnungss?wap\w*|\bwohnungstausch\w*"
    r"|\btauschangebot\w*|\btausch\b|\btausche\b|\bzum\s+tausch\b"
    r"|\bwohnung\s+zu\s+tauschen\b",
    re.I,
)
_KA_NO_SWAP_RE = re.compile(
    r"\bkein(?:en)?\s+tausch\w*|\bnicht\s+zum\s+tausch\b|\btausch\s+nicht\b",
    re.I,
)
_KA_SHORT_TERM_RE = re.compile(
    r"\bzwischenmiete\w*|\bzwischenvermietung\w*|\buntermiete\w*|\buntervermietung\w*"
    r"|\bkurzzeit\w*|\bkurzfristig\w*|\bferienwohnung\w*|\bferienapartment\w*"
    r"|\bmonteurzimmer\b|\bmonteurwohnung\w*|\bairbnb\b|\bbefristet\w*"
    r"|\btemporar\w*|\bprobe-?wohnen\b"
    r"|\bfur\s+(?:max\.?|maximal|ca\.?|circa)?\s*\d+\s*(?:monate|monaten|wochen)\b"
    r"|\b\d{1,2}\.\d{1,2}\.\s*(?:-|–|—|bis)\s*\d{1,2}\.\d{1,2}\."
    r"|\b(?:januar|februar|marz|april|mai|juni|juli|august|september|oktober|november|dezember)"
    r"\s*(?:-|–|—|bis)\s*(?:\d{1,2}\.?\s*)?(?:januar|februar|marz|april|mai|juni|juli|august|september|oktober|november|dezember)\b"
    r"|\b\d{1,2}\.\s*(?:januar|februar|marz|april|mai|juni|juli|august|september|oktober|november|dezember)"
    r"\s*(?:-|–|—|bis)\s*\d{1,2}\.",
    re.I,
)
_KA_FURNISHED_RE = re.compile(
    r"\bmobliert\w*|\bteilmobliert\w*|\bvollmobliert\w*|\bteilsmobliert\w*"
    r"|\bhalbmobliert\w*|\b(?:teil|voll|teils|halb)\s+mobliert\w*"
    r"|\bmit\s+mobeln\b|\bfurnished\b",
    re.I,
)
_KA_UNFURNISHED_RE = re.compile(
    r"\b(?:unmobliert\w*|nicht\s+mobliert\w*|kein\s+mobliert\w*|ohne\s+mobeln?)\b",
    re.I,
)
_KA_JC_REJECT_RE = re.compile(
    r"\bkein(?:e|en|er)?\s+(?:jobcenter|jc|hartz(?:\s*(?:iv|4))?|alg\s*(?:i+|2|ii)"
    r"|burger(?:geld)?|sozialhilfe|sozialamt|mieter\s+mit\s+jobcenter"
    r"|mietubernahme|ubernahme\s+der\s+miete)\b"
    r"|\bjobcenter\s+(?:wird\s+)?(?:nicht|abgelehnt|ubernimmt\s+nicht)\b"
    r"|\bnicht\s+(?:an\s+)?(?:uber\s+)?(?:das\s+)?jobcenter\b"
    r"|\bhartz\s*(?:iv|4)\s+(?:nicht|nein|unerwunscht|verboten)\b",
    re.I,
)


def _ka_reject_reason(ad: Ad) -> str:
    """Reason why a Kleinanzeigen ad is not a long-term empty flat for
    Jobcenter, or '' when it fits."""
    raw = " ".join(filter(None, [ad.title, ad.body, ad.district]))
    raw = raw.replace("–", "-").replace("—", "-")
    hay = _fold(raw)
    if not hay:
        return ""
    if not _ad_is_berlin(ad):
        return "not_berlin"
    if _KA_SWAP_RE.search(_KA_NO_SWAP_RE.sub(" ", hay)):
        return "swap"
    if _KA_SHORT_TERM_RE.search(hay):
        return "short_term"
    if _KA_JC_REJECT_RE.search(hay):
        return "jobcenter"
    if is_wg(ad):
        return "wg"
    clean = _KA_UNFURNISHED_RE.sub(" ", hay)
    if _KA_FURNISHED_RE.search(clean):
        return "furnished"
    return ""


def _ka_eligible(ad: Ad) -> bool:
    """Kleinanzeigen: only long-term, unfurnished/empty flats that Jobcenter
    can rent; drop short-term, swap, sublet, furnished and anti-Jobcenter ads."""
    return not _ka_reject_reason(ad)


KA_EXTRA_QUERIES = ("unmobliert", "nachmieter")


def _ka_search_url(page: int, keyword: str = "") -> str:
    base = f"{KA_BASE}/s-wohnung-mieten/berlin"
    if keyword:
        base += f"/{keyword}"
        tail = "k0c203l3331"
    else:
        tail = "c203l3331"
    if page > 1:
        return f"{base}/seite:{page}/{tail}"
    return f"{base}/{tail}"


async def _ka_fetch_detail(http, ad: Ad, dl) -> str | None:
    """Full description text of one Kleinanzeigen ad (the listing card is
    often truncated)."""
    if dl.expired() or dl.left() < 10:
        return None
    try:
        r = await http.get(ad.url, headers=BASE_HEADERS,
                           timeout=dl.timeout(12), follow_redirects=True)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            el = soup.select_one("#viewad-description-text")
            if el is not None:
                txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
                if txt:
                    return txt[:4000]
    except Exception as exc:
        log.info("ka detail failed %s: %s", ad.url, str(exc)[:80])
    finally:
        await asyncio.sleep(0.35 + random.random() * 0.35)
    return None


async def kleinanzeigen(http, cfg, dl, st: dict | None = None) -> list[Ad]:
    pages = int((cfg.get("pages") or {}).get("kleinanzeigen", 3))
    now = int(time.time())
    cache = (st.setdefault("ka_detail_cache", {}) if st is not None else {})
    for k, v in list(cache.items()):
        if not isinstance(v, dict) or now - int(v.get("ts") or 0) > 7 * 86400:
            cache.pop(k, None)
    ka_stats = {"ts": now, "cards": 0, "kept": 0, "rejected": 0,
                "short_term": 0, "swap": 0, "furnished": 0, "wg": 0,
                "jobcenter": 0, "not_berlin": 0, "detail_checked": 0,
                "detail_rejected": 0, "detail_cached": 0}
    if st is not None:
        st["ka_filter_stats"] = ka_stats
    specs = [(page, "") for page in range(1, pages + 1)]
    specs += [(1, kw) for kw in KA_EXTRA_QUERIES]
    out: list[Ad] = []
    seen_ids: set[str] = set()
    for page, keyword in specs:
        if dl.expired():
            log.warning("kleinanzeigen: deadline hit")
            break
        url = _ka_search_url(page, keyword)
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
            if not adid or not href or adid in seen_ids:
                continue
            seen_ids.add(adid)
            title_el = (a or art.select_one("h2 a")
                        or art.select_one(".aditem-main--middle--description"))
            loc_el = art.select_one(".aditem-main--top--left")
            price_el = art.select_one(
                ".adlist--item--price, .aditem-main--middle--price-shipping--price")
            body = art.get_text(" ", strip=True)
            size, rooms = _size_rooms(body)
            title = title_el.get_text(" ", strip=True) if title_el else body[:80]
            date_el = art.select_one(".adlist--item--info--date, "
                                     ".aditem-main--top--right")
            posted_s = (date_el.get_text(" ", strip=True)
                        if date_el is not None else "")
            if not posted_s:
                m = re.search(r"\b(?:Heute|Gestern),\s*\d{1,2}:\d{2}\b", body)
                posted_s = m.group(0) if m else ""
            pp = _parse_posted(posted_s, now)
            ad = Ad(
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
                posted=pp[0] if pp else None,
                posted_exact=bool(pp[1]) if pp else False,
            )
            ka_stats["cards"] += 1
            reason = _ka_reject_reason(ad)
            if reason:
                ka_stats["rejected"] += 1
                ka_stats[reason] += 1
                continue
            cached = cache.get(ad.key)
            if isinstance(cached, dict) and now - int(cached.get("ts") or 0) <= 7 * 86400:
                ka_stats["detail_cached"] += 1
                if not cached.get("ok"):
                    ka_stats["rejected"] += 1
                    rsn = str(cached.get("reason") or "short_term")
                    if rsn in ka_stats:
                        ka_stats[rsn] += 1
                    continue
                ad.wbs_label = str(cached.get("label") or "")
                ad.wbs_special = bool(cached.get("special"))
                if cached.get("wbs"):
                    ad.wbs = str(cached.get("wbs"))
                out.append(ad)
                ka_stats["kept"] += 1
                continue
            detail = await _ka_fetch_detail(http, ad, dl)
            if detail:
                ka_stats["detail_checked"] += 1
                ad.body = (detail + " " + ad.body)[:4000]
                label, special = parse_wbs_detail(detail)
                ad.wbs_label = ad.wbs_label or label
                ad.wbs_special = bool(ad.wbs_special or special)
                reason = _ka_reject_reason(ad)
                if reason:
                    ka_stats["detail_rejected"] += 1
                    ka_stats["rejected"] += 1
                    ka_stats[reason] += 1
                    cache[ad.key] = {"ts": now, "ok": False, "reason": reason,
                                     "label": ad.wbs_label,
                                     "special": bool(ad.wbs_special)}
                    continue
                low = f"{ad.title} {detail}".lower()
                if re.search(r"wbs[^.|]{0,25}(nicht erforderlich|nicht nötig|\bnein\b)", low):
                    ad.wbs = "none"
                elif re.search(r"\bwbs\b", low):
                    ad.wbs = "required"
                if st is not None:
                    st.setdefault("wbs_cache", {})[ad.url] = {
                        "label": ad.wbs_label, "special": bool(ad.wbs_special)}
                cache[ad.key] = {"ts": now, "ok": True, "reason": "",
                                 "label": ad.wbs_label,
                                 "special": bool(ad.wbs_special),
                                 "wbs": ad.wbs}
            out.append(ad)
            ka_stats["kept"] += 1
        await asyncio.sleep(1.0 + random.random())
    if len(cache) > 1500:
        newest = sorted(cache.items(), key=lambda kv: int((kv[1] or {}).get("ts") or 0),
                        reverse=True)[:1500]
        cache.clear()
        cache.update(dict(newest))
    return out


IMMOWELT_URL = ("https://www.immowelt.de/suche/mieten/wohnung/"
                "berlin/berlin-10115/ad08de8634")
OHNE_MAKLER_URL = "https://www.ohne-makler.net/immobilien/wohnung-mieten/berlin/"


async def immowelt(http, cfg, dl) -> list[Ad]:
    """Immowelt Berlin search page: cards carry price, rooms, size and address."""
    r = await http.get(IMMOWELT_URL, headers=BASE_HEADERS,
                       timeout=dl.timeout(25), follow_redirects=True)
    if r.status_code != 200:
        raise SourceError(f"immowelt HTTP {r.status_code}")
    soup = BeautifulSoup(r.text, "html.parser")
    out: list[Ad] = []
    seen: set[str] = set()
    cards = soup.select('[data-testid="serp-core-classified-card-testid"]')
    if not cards:
        cards = soup.select('a[href*="/expose/"]')
    for card in cards:
        a = card if card.name == "a" else card.select_one('a[href*="/expose/"]')
        if a is None:
            continue
        href = a.get("href") or ""
        m = re.search(r"/expose/([0-9a-fA-F-]{8,})", href)
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        title_attr = a.get("title") or ""
        body = card.get_text(" ", strip=True)
        price = _euro(title_attr) or _euro(body)
        size, rooms = _size_rooms(title_attr)
        if size is None or rooms is None:
            s2, r2 = _size_rooms(body)
            size = size if size is not None else s2
            rooms = rooms if rooms is not None else r2
        title = re.sub(r"^Wohnung zur Miete\s*-\s*Berlin\s*-\s*[\d.,]+\s*€\s*-\s*",
                       "", title_attr).strip()
        if not title:
            title = body[:100]
        street = None
        district = None
        m2 = re.search(r"([A-ZÄÖÜ][^·]{3,70}?\s+\d+[a-zA-Z]?)\s*,\s*"
                       r"([A-ZÄÖÜ][\wÄÖÜäöüß-]+)\s*,\s*Berlin\s*\((\d{5})\)",
                       body)
        if m2:
            street = portals.extract_street(m2.group(1)) or m2.group(1).strip()
            district = f"{m2.group(3)} {m2.group(2)}"
        if not street:
            street = portals.extract_street(f"{title_attr} {body}")
        if not district:
            district = _district(body) or "Berlin"
        out.append(Ad(
            key=f"iw:{m.group(1)}",
            source="immowelt",
            title=title[:180],
            url=urljoin("https://www.immowelt.de", href),
            price=price,
            size=size,
            rooms=rooms,
            district=district,
            body=body[:4000],
            street=street,
            developer=SOURCE_NAMES["immowelt"],
        ))
    return out


async def ohne_makler(http, cfg, dl) -> list[Ad]:
    """Ohne-Makler Berlin private rental list (HTML cards, no login)."""
    r = await http.get(OHNE_MAKLER_URL, headers=BASE_HEADERS,
                       timeout=dl.timeout(25), follow_redirects=True)
    if r.status_code != 200:
        raise SourceError(f"ohne-makler HTTP {r.status_code}")
    soup = BeautifulSoup(r.text, "html.parser")
    out: list[Ad] = []
    seen: set[str] = set()
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        m = re.fullmatch(r"/immobilie/(\d+)/", href)
        if not m or m.group(1) in seen:
            continue
        body = a.get_text(" ", strip=True)
        if "€" not in body:
            continue
        seen.add(m.group(1))
        price = _euro(body)
        size, rooms = _size_rooms(body)
        title = re.sub(r"^\s*[\d.,]+\s*€\s*", "", body).strip()
        title = re.split(r"\s+(?:1\d{4})\s+Berlin", title)[0].strip() or title
        m3 = re.search(r"(1\d{4})\s+Berlin(?:\s*\(([^)]+)\))?", body)
        district = (f"{m3.group(1)} {m3.group(2)}" if m3 and m3.group(2)
                    else (m3.group(1) + " Berlin" if m3 else (_district(body) or "Berlin")))
        out.append(Ad(
            key=f"om:{m.group(1)}",
            source="ohne_makler",
            title=title[:180],
            url=urljoin("https://www.ohne-makler.net", href),
            price=price,
            size=size,
            rooms=rooms,
            district=district,
            body=body[:4000],
            street=portals.extract_street(f"{title} {body}"),
            developer=SOURCE_NAMES["ohne_makler"],
        ))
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
    size = _de_float((_ibw_field(txt, "Wohnfläche") or "").replace("m²", ""))
    rooms = _de_float(_ibw_field(txt, "Zimmeranzahl"))
    wbs_raw = (_ibw_field(txt, "WBS") or "").lower()
    if "nicht" in wbs_raw or "nein" in wbs_raw:
        wbs = "none"
    elif "erforderlich" in wbs_raw or wbs_raw == "ja":
        wbs = "required"
    elif re.search(r"\b(?:100|140|160|180|220)\b", wbs_raw):
        wbs = "required"
    elif wbs_raw:
        wbs = "unknown"
    else:
        wbs = ""
    label, special = parse_wbs_detail(txt.split("Alle Details")[0])
    if not label:
        label2, special2 = parse_wbs_detail(txt)
        label = label or label2
        special = bool(special or special2)
    if not wbs and label and not special:
        wbs = "required"
    elif not wbs and re.search(r"\bohne\s+wbs\b", txt, re.I):
        wbs = "none"
    pp = _parse_posted(_ibw_field(txt, "Eingestellt am") or "")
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
        posted=pp[0] if pp else None,
        posted_exact=bool(pp[1]) if pp else False,
    )


async def inberlinwohnen(http, cfg, dl) -> list[Ad]:
    """Official joint portal of Berlin's state-owned landlords (7 companies).
    Cards carry address, rooms, size, cold rent, extras, warm rent and WBS.
    Full scan on the first run (all pages), then only the newest pages."""
    full = bool(cfg.get("_ibw_full_scan"))
    pages = 0 if full else int((cfg.get("pages") or {}).get("inberlinwohnen", 4))
    out: list[Ad] = []
    seen: set[str] = set()
    total_pages: int | None = None
    pages_scanned = 0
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
        pages_scanned = page
        page += 1
        if (total_pages is None or page <= total_pages) and (full or page <= pages):
            await asyncio.sleep(0.35)
    cfg["_ibw_all_pages"] = bool(total_pages is not None and pages_scanned >= total_pages
                                 and not dl.expired())
    return out


FETCHERS = {
    "inberlinwohnen": inberlinwohnen,
    "kleinanzeigen": kleinanzeigen,
    "immowelt": immowelt,
    "ohne_makler": ohne_makler,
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


def _wbs_label_match(label: str, level: int) -> bool:
    """Chosen WBS level must match the level required by the listing.
    A single level is exact; a range (WBS 100–160) accepts levels inside it."""
    nums = [int(n) for n in re.findall(r"\b(\d{3})\b", label or "")
            if 100 <= int(n) <= 220]
    if not nums:
        return True
    if len(nums) == 1:
        return nums[0] == level
    return min(nums) <= level <= max(nums)


def wbs_fit(ad: Ad, level: int = 100) -> tuple[bool, str]:
    state = (ad.wbs or "").strip().lower()
    label = (ad.wbs_label or "").strip()
    try:
        level = int(level)
    except (TypeError, ValueError):
        level = 100
    if ad.wbs_special:
        return False, "особые требования (возраст / особый жилой спрос) — не подходит"
    if state == "none" and not label:
        return True, "не нужен"
    if label:
        if not _wbs_label_match(label, level):
            return False, f"нужен ({label}) — твой WBS {level} не подходит"
        return True, f"нужен ({label}) — твой WBS {level} подходит"
    if state in ("required", "erforderlich", "ja"):
        return True, f"нужен (уровень не указан) — уточнить у застройщика (твой WBS {level})"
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
    if warm > limit:
        note += f", выше на {round(warm - limit)} €"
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


def _match_reject_reason(ad: Ad, f: dict, cfg: dict | None = None,
                         pre: bool = False) -> str:
    """Why the ad does not pass these filters; '' when it passes."""
    if not _ad_is_berlin(ad):
        return "not_berlin"
    price = ad.price
    if price is not None:
        if f.get("max_rent_warm") and price > f["max_rent_warm"]:
            return "price"
        if f.get("min_rent_warm") and price < f["min_rent_warm"]:
            return "price"
    elif f.get("require_price"):
        return "price"

    if ad.size is not None:
        if f.get("min_size_m2") and ad.size < f["min_size_m2"]:
            return "size"
        if f.get("max_size_m2") and ad.size > f["max_size_m2"]:
            return "size"

    if ad.rooms is not None:
        if f.get("min_rooms") and ad.rooms < f["min_rooms"]:
            return "rooms"
        if f.get("max_rooms") and ad.rooms > f["max_rooms"]:
            return "rooms"

    if f.get("exclude_wg", True) and is_wg(ad):
        return "wg"

    hay = _fold(" ".join(filter(None, [ad.title, ad.body, ad.district])))

    for kw in f.get("exclude_keywords") or []:
        if _fold(kw) and _fold(kw) in hay:
            return "keyword"

    req = [k for k in (f.get("require_keywords") or []) if k.strip()]
    if req and not any(_fold(k) in hay for k in req):
        return "keyword"

    districts = [d for d in (f.get("districts") or []) if d.strip()]
    if districts:
        loc = _fold(" ".join(filter(None, [ad.district, ad.body])))
        if not any(_fold(d) in loc for d in districts):
            return "district"

    if pre:
        return ""
    max_walk = int(f.get("max_walk_min_to_metro") or 0)
    if max_walk and ad.metro_min is not None and ad.metro_min > max_walk:
        return "metro"
    if f.get("wbs_ok_only", True):
        ok, _ = wbs_fit(ad, int((cfg or {}).get("wbs_level") or 100))
        if not ok:
            return "wbs"
    min_ch = str(f.get("min_jobcenter_chance") or "").strip().lower()
    if min_ch and min_ch != "any":
        level, _ = jobcenter_chance(ad, cfg or {})
        if CHANCE_RANK.get(level, 0) < CHANCE_RANK.get(min_ch, 2):
            return "jobcenter"
    return ""


def matches(ad: Ad, f: dict, cfg: dict | None = None, pre: bool = False) -> bool:
    return not _match_reject_reason(ad, f, cfg, pre=pre)


def near_miss(ad: Ad, f: dict, cfg: dict, pct: int) -> str:
    """Return a short reason when the ad almost matches this user's filters
    (price within pct% above the limit, or metro up to +5 min), else ''."""
    if pct <= 0:
        return ""
    if matches(ad, f, cfg):
        return ""
    f2 = dict(f)
    max_rent = f.get("max_rent_warm") or 0
    price_over = False
    if max_rent and ad.price is not None and ad.price > max_rent:
        cap = max_rent * (1 + pct / 100.0)
        if ad.price > cap:
            return ""
        f2["max_rent_warm"] = int(math.ceil(cap))
        price_over = True
    walk = int(f.get("max_walk_min_to_metro") or 0)
    if walk:
        f2["max_walk_min_to_metro"] = walk + 5
    f2["min_jobcenter_chance"] = "any"
    if not matches(ad, f2, cfg):
        return ""
    reasons = []
    if price_over and ad.price is not None and ad.price > max_rent:
        reasons.append(f"цена на {int(round(ad.price - max_rent))} € выше твоего лимита")
    if walk and ad.metro_min is not None and ad.metro_min > walk:
        reasons.append(f"до метро ~{ad.metro_min} мин, а лимит {walk} мин")
    return "; ".join(reasons) or "чуть отличается от твоих фильтров"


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


async def send_status(http, cfg, chat_id: int, text: str,
                      reply_markup: dict | None = None) -> str:
    """Send a Telegram message. Returns "ok", "retry" (temporary failure)
    or "drop" (Telegram rejected the chat/message, do not retry)."""
    url = f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage"
    params = dict(chat_id=chat_id, text=text, parse_mode="HTML",
                  disable_web_page_preview=False)
    if reply_markup:
        params["reply_markup"] = reply_markup
    last = ""
    for attempt in range(4):
        try:
            r = await http.post(url, json=params, timeout=45)
        except Exception as exc:
            last = type(exc).__name__
            await asyncio.sleep(1 + attempt * 2)
            continue
        if r.status_code == 429:
            try:
                retry = int((r.json().get("parameters") or {}).get("retry_after", 3))
            except Exception:
                retry = 3
            await asyncio.sleep(max(1, min(retry, 30)))
            last = "429"
            continue
        if r.status_code >= 500:
            last = f"HTTP {r.status_code}"
            await asyncio.sleep(1 + attempt * 2)
            continue
        try:
            data = r.json()
        except Exception:
            return "retry"
        if data.get("ok"):
            return "ok"
        desc = str(data.get("description") or "")
        log.warning("send rejected: %s", desc[:160])
        if 400 <= r.status_code < 500:
            return "drop"
        last = desc[:120]
        await asyncio.sleep(1 + attempt * 2)
    log.warning("send failed: %s", last)
    return "retry"


async def send(http, cfg, chat_id: int, text: str, reply_markup: dict | None = None):
    return (await send_status(http, cfg, chat_id, text, reply_markup)) == "ok"


def _outbox_list(st: dict) -> list:
    q = st.get("outbox")
    if not isinstance(q, list):
        q = []
        st["outbox"] = q
    return q


def _queue_message(st: dict, cid, text: str, key: str | None = None,
                   kind: str = "", prio: bool = False) -> bool:
    """Keep an undelivered alert in state so a later cycle sends it again."""
    q = _outbox_list(st)
    now = int(time.time())
    for it in q:
        if (isinstance(it, dict) and it.get("cid") == cid
                and it.get("text") == text and it.get("kind") == kind):
            return True
    if len(q) >= OUTBOX_MAX:
        q[:] = [it for it in q
                if isinstance(it, dict) and now - int(it.get("ts") or 0) <= OUTBOX_TTL]
    if len(q) >= OUTBOX_MAX:
        q.pop(0)
    q.append({"cid": int(cid), "text": text, "key": key or "",
              "kind": kind, "prio": bool(prio), "ts": now, "tries": 0})
    return True


async def send_or_queue(http, cfg, st: dict, cid, text: str,
                        key: str | None = None, kind: str = "",
                        prio: bool = False, dl=None) -> bool:
    """Send now; on a temporary error keep the alert in the outbox.
    Returns True only when Telegram confirmed delivery."""
    if dl is not None and dl.expired():
        _queue_message(st, cid, text, key, kind, prio)
        return False
    markup = _page_keyboard([key], chat_id=cid, st=st) if key else None
    res = await send_status(http, cfg, cid, text, markup)
    if res == "ok":
        return True
    if res == "retry":
        _queue_message(st, cid, text, key, kind, prio)
    return False


async def drain_outbox(http, cfg, st: dict, dl) -> int:
    """Deliver alerts kept from earlier cycles when Telegram is reachable."""
    q = _outbox_list(st)
    if not q:
        return 0
    now = int(time.time())
    sent = 0
    keep: list = []
    stop = False
    for item in q:
        if not isinstance(item, dict):
            continue
        cid = item.get("cid")
        text = str(item.get("text") or "")
        ts = int(item.get("ts") or 0)
        tries = int(item.get("tries") or 0)
        if not cid or not text or now - ts > OUTBOX_TTL or tries >= OUTBOX_MAX_TRIES:
            continue
        if stop or dl.expired() or sent >= OUTBOX_DRAIN_MAX:
            keep.append(item)
            continue
        key = str(item.get("key") or "") or None
        if key and (_key_flat_marked(st, cid, key, "hidden_by_user")
                    or _key_flat_marked(st, cid, key, "applied_by_user")):
            log.info("outbox skipped %s: flat is marked", item.get("kind"))
            continue
        markup = _page_keyboard([key], chat_id=cid, st=st) if key else None
        res = await send_status(http, cfg, int(cid), text, markup)
        if res == "ok":
            sent += 1
            await asyncio.sleep(0.3)
        elif res == "drop":
            log.warning("outbox dropped %s", item.get("kind"))
        else:
            item["tries"] = tries + 1
            keep.append(item)
            stop = True
    st["outbox"] = keep
    if sent or keep:
        log.info("outbox: delivered %d, left %d", sent, len(keep))
    return sent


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


def render(ad: Ad, index: int | None = None, cfg: dict | None = None,
           new: bool = False, posted: int | None = None,
           posted_exact: bool | None = None) -> str:
    title = ad.title[:160]
    if _priority_of(ad, cfg):
        title = f"⭐ {title}"
    if new:
        title = f"🆕 {title}"
    if index is not None:
        title = f"{index}. {title}"
    lines = [f"<b>{html.escape(title)}</b>"]
    if new:
        when = posted if posted is not None else ad.posted
        exact = (bool(posted_exact) if posted_exact is not None
                 else bool(ad.posted_exact if posted is None else True))
        when_txt = _fmt_posted(when, exact)
        if when_txt:
            lines.append(f"🕒 Выложена: {when_txt}")
    lines.append(f"🏢 Застройщик: {html.escape(developer_of(ad))}")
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
    lines.append(f"💶 Цена (тёплая): {f'{ad.price} €' if ad.price else 'не указана'}")
    if ad.rooms:
        lines.append(f"🚪 Комнат: {_num_fmt(ad.rooms)}")
    if district:
        lines.append(f"🗺 Район: {html.escape(district)}")
    if getattr(ad, "metro_min", None) is not None:
        st_name = getattr(ad, "metro_station", "") or ""
        metro = f"🚇 До метро: ~{ad.metro_min} мин"
        if st_name:
            metro += f" ({html.escape(st_name)})"
        lines.append(metro)
    _, wbs_text = wbs_fit(ad, int((cfg or {}).get("wbs_level") or 100))
    lines.append(f"📄 WBS: {html.escape(wbs_text)}")
    level, note = jobcenter_chance(ad, cfg or {})
    jc_line = f"🏛 Jobcenter: шанс {CHANCE_LABELS.get(level, level)}"
    if note:
        jc_line += f" ({html.escape(note)})"
    lines.append(jc_line)
    lines.append(f'🔗 <a href="{html.escape(ad.url, quote=True)}">Ссылка на квартиру</a>')
    return "\n".join(lines)


async def broadcast(http, cfg, st, text: str, reply_markup: dict | None = None):
    for chat_id in list(st["subs"]):
        await send(http, cfg, chat_id, text, reply_markup=reply_markup)
        await asyncio.sleep(0.4)


def _page_keyboard(keys: list[str], next_offset: int | None = None,
                   chat_id=None, st: dict | None = None) -> dict | None:
    rows: list[list[dict]] = []
    for i, key in enumerate(keys):
        if not key or len("letter|" + str(key)) > 64:
            continue
        suffix = f" {i + 1}" if len(keys) > 1 else ""
        done = (_key_flat_marked(st, chat_id, key, "applied_by_user")
                if (st is not None and chat_id is not None) else False)
        rows.append([
            {"text": f"🙈 Скрыть{suffix}", "callback_data": "hide|" + str(key)},
            {"text": (f"✅ Отправлено{suffix}" if done
                      else f"✅ Откликнулся{suffix}"),
             "callback_data": "app|" + str(key)},
            {"text": f"✉️ Письмо{suffix}", "callback_data": "letter|" + str(key)},
        ])
    if next_offset is not None:
        rows.append([{"text": "Ещё ➡️", "callback_data": f"more|{next_offset}"}])
    return {"inline_keyboard": rows} if rows else None


def _priority_of(obj, cfg: dict | None) -> bool:
    names = [str(d).strip() for d in (((cfg or {}).get("filters") or {})
                                     .get("priority_districts") or []) if str(d).strip()]
    if not names:
        return False
    if isinstance(obj, dict):
        vals = [obj.get("district"), obj.get("body"), obj.get("title")]
    else:
        vals = [getattr(obj, "district", ""), getattr(obj, "body", ""),
                getattr(obj, "title", "")]
    loc = _fold(" ".join(str(x) for x in vals if x))
    return any(_fold(n) in loc for n in names)


def _catalog_rows(st: dict, limit: int, cfg: dict | None = None,
                  chat_id=None) -> list[dict]:
    all_rows = st.get("listings") or {}
    rows = [r for r in all_rows.values()
            if isinstance(r, dict) and not r.get("removed") and _ad_is_berlin(r)]
    if chat_id is not None:
        legacy = st.get("hidden") or {}
        mine = (st.get("hidden_by_user") or {}).get(str(chat_id)) or {}
        rows = [r for r in rows
                if r.get("key") not in legacy and r.get("key") not in mine
                and not _row_flat_marked(st, chat_id, r, "hidden_by_user")]
    rows.sort(key=lambda r: (1 if _is_developer_ad(r) else 0,
                             1 if _priority_of(r, cfg) else 0,
                             r.get("ts") or 0),
              reverse=True)
    return rows[:limit]


def _user_catalog(st: dict, cfg: dict, chat_id, limit: int = 10000) -> list[dict]:
    """Listings that match this user's own filters and are not hidden by them."""
    ucfg = user_cfg(st, cfg, chat_id)
    rows = _catalog_rows(st, 100000, ucfg, chat_id)
    out: list[dict] = []
    for r in rows:
        ads = _to_ads([r])
        if ads and matches(ads[0], ucfg.get("filters") or {}, ucfg):
            out.append(r)
            if len(out) >= limit:
                break
    return out


def _catalog_chunks(cfg: dict, rows: list[dict], head: str) -> list[tuple[str, list[str]]]:
    chunks: list[tuple[str, list[str]]] = []
    cur = head
    keys: list[str] = []
    shown = 0
    for row in rows:
        ads = _to_ads([row])
        if not ads:
            continue
        shown += 1
        card = render(ads[0], index=shown, cfg=cfg)
        if len(cur) + len(card) + 2 > 3800 and cur != head:
            chunks.append((cur, keys))
            cur = card
            keys = [ads[0].key]
        else:
            cur = cur + "\n\n" + card
            keys.append(ads[0].key)
    if cur != head:
        chunks.append((cur, keys))
    return chunks


async def _send_catalog_page(http, cfg, st, chat_id: int, offset: int,
                             limit: int, head: str | None = None,
                             allow_more: bool = True) -> int:
    ucfg = user_cfg(st, cfg, chat_id)
    all_rows = _user_catalog(st, ucfg, chat_id)
    page = all_rows[offset:offset + limit]
    if not page:
        await send(http, cfg, chat_id, "Больше квартир в списке нет.")
        return 0
    if head is None:
        head = (f"Найдено под твои фильтры: {len(all_rows)}. "
                f"Показываю {offset + 1}–{offset + len(page)}.")
    chunks = _catalog_chunks(ucfg, page, head)
    total = len(all_rows)
    for idx, (text, keys) in enumerate(chunks):
        nxt = None
        if allow_more and idx == len(chunks) - 1 and offset + limit < total:
            nxt = offset + limit
        await send(http, cfg, chat_id, text,
                   reply_markup=_page_keyboard(keys, nxt, chat_id=chat_id, st=st))
        await asyncio.sleep(0.4)
    return len(chunks)


async def send_digest(http, cfg, st) -> int:
    """Send the found-flat list to each subscriber once after the first scan."""
    st["ibw_digest_sent"] = True
    n = 0
    for chat_id in list(st.get("subs") or []):
        ucfg = user_cfg(st, cfg, chat_id)
        all_rows = _user_catalog(st, ucfg, chat_id)
        if not all_rows:
            continue
        rows = all_rows[:50]
        head = (f"Первый полный скан завершён. Под твои фильтры подходит: "
                f"{len(all_rows)}. Показываю последние {len(rows)}.")
        chunks = _catalog_chunks(ucfg, rows, head)
        for text, keys in chunks:
            await send(http, cfg, chat_id, text,
                       reply_markup=_page_keyboard(keys, chat_id=chat_id, st=st))
            await asyncio.sleep(0.4)
            n += 1
    return n


async def maybe_send_reminders(http, cfg, st) -> int:
    """One reminder per user and flat when it is still available and the user
    has not marked it as applied."""
    now = int(time.time())
    cat = st.get("listings") or {}
    n = 0
    for cid in list(st.get("subs") or []):
        if user_paused(st, cid):
            continue
        ucfg = user_cfg(st, cfg, cid)
        try:
            hours = float(ucfg.get("apply_remind_hours", 12))
        except (TypeError, ValueError):
            hours = 12.0
        if hours <= 0:
            continue
        reminded = user_reminded(st, cid)
        for old in list(reminded):
            if old not in cat or now - int(reminded.get(old) or 0) > 30 * 86400:
                reminded.pop(old, None)
        rows = _user_catalog(st, ucfg, cid, 200)
        sent_here = 0
        for r in rows:
            if sent_here >= 5:
                break
            key = str(r.get("key") or "")
            if (not key or key in reminded
                    or _key_flat_marked(st, cid, key, "applied_by_user")):
                continue
            added = int(r.get("added") or r.get("ts") or 0)
            if not added or now - added < hours * 3600:
                continue
            ads = _to_ads([r])
            if not ads:
                continue
            reminded[key] = now
            sent_here += 1
            n += 1
            text = ("⏰ <b>Напоминание:</b> квартира ещё в списке, а ты не отметил заявку.\n\n"
                    + render(ads[0], cfg=ucfg))
            await send(http, cfg, cid, text,
                       reply_markup=_page_keyboard([key], chat_id=cid, st=st))
            await asyncio.sleep(0.4)
    if n:
        log.info("apply reminders sent: %d", n)
    return n


async def maybe_send_daily(http, cfg, st) -> int:
    """Once a day after daily_summary_hour (Berlin time) send a short summary."""
    now = datetime.now(BERLIN_TZ)
    day = now.strftime("%Y-%m-%d")
    subs = list(st.get("subs") or [])
    if not subs:
        return 0
    ds = (st.get("day_stats") or {}).get(day) or {}
    start_ts = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    n = 0
    for chat_id in subs:
        ucfg = user_cfg(st, cfg, chat_id)
        try:
            hour = int(ucfg.get("daily_summary_hour", 20))
        except (TypeError, ValueError):
            hour = 18
        if hour < 0 or now.hour < hour:
            continue
        unode = st.setdefault("users", {}).setdefault(str(chat_id), {})
        if unode.get("summary_day") == day:
            continue
        unode["summary_day"] = day
        active = _user_catalog(st, ucfg, chat_id)
        lines = [
            f"📊 <b>Итог дня</b> ({now.strftime('%d.%m')})",
            f"Новых квартир: {int(ds.get('new') or 0)}",
            f"Снято с сайта: {int(ds.get('removed') or 0)}",
            f"Сейчас в базе под твои фильтры: {len(active)}",
        ]
        fresh = sorted([r for r in active if (r.get("ts") or 0) >= start_ts
                        and not _row_flat_marked(st, chat_id, r,
                                                 "applied_by_user")],
                       key=lambda r: r.get("ts") or 0, reverse=True)[:3]
        if fresh:
            lines.append("")
            lines.append("Последние новые:")
            for r in fresh:
                bits = []
                if r.get("price"):
                    bits.append(f"{r['price']} € тёпл.")
                if r.get("size"):
                    bits.append(f"{_num_fmt(float(r['size']))} м²")
                if r.get("district"):
                    bits.append(str(r["district"]))
                head = " · ".join(bits)
                title = str(r.get("title") or "")[:80]
                link = html.escape(str(r.get("url") or ""), quote=True)
                row = f'• <a href="{link}">{html.escape(title)}</a>'
                if head:
                    row += f" — {html.escape(head)}"
                lines.append(row)
        await send(http, cfg, chat_id, "\n".join(lines))
        await asyncio.sleep(0.4)
        n += 1
    if n:
        log.info("daily summary for %s sent to %d chat(s)", day, n)
    return n


# ---------------------------------------------------------------- cycle

def _to_ads(rows: list[dict]) -> list[Ad]:
    """Portal rows -> Ad without trusting the producer's key set. Missing keys
    become None, unknown keys are dropped, so Ad(**row) can never TypeError."""
    fields = ("key", "source", "title", "url", "price", "size", "rooms",
              "district", "body", "street", "developer", "cold", "extras",
              "wbs", "wbs_label", "wbs_special", "metro_min", "metro_station",
              "posted", "posted_exact")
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
        try:
            kw["metro_min"] = (int(kw["metro_min"])
                                if kw.get("metro_min") is not None else None)
        except (TypeError, ValueError):
            kw["metro_min"] = None
        kw["metro_station"] = str(kw.get("metro_station") or "")
        try:
            kw["posted"] = (int(kw["posted"])
                            if kw.get("posted") is not None else None)
        except (TypeError, ValueError):
            kw["posted"] = None
        kw["posted_exact"] = bool(kw.get("posted_exact"))
        if not kw["url"].startswith("http"):
            continue
        if not kw.get("street"):
            kw["street"] = portals.extract_street(" ".join(
                str(x) for x in (kw["title"], kw.get("district"), kw["body"]) if x))
        if not kw.get("developer"):
            kw["developer"] = SOURCE_NAMES.get(kw["source"])
        out.append(Ad(**kw))
    return out


NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
VBB_NEARBY_URL = "https://v6.vbb.transport.rest/locations/nearby"
GEO_HEADERS = {"User-Agent": "berlin-wbs-bot/1.0 (https://github.com/antifluy/berlin-wbs-bot)"}


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


async def _metro_lookup(http, street: str, dl, plz: str = "") -> dict | None:
    """Street -> nearest U/S-Bahn station and Bezirk via OSM (cached)."""
    q = (f"{street}, {plz} Berlin, Germany" if plz
         else f"{street}, Berlin, Germany")
    r = await http.get(NOMINATIM_URL,
                       params={"format": "json", "limit": 1, "q": q,
                               "addressdetails": 1},
                       headers=GEO_HEADERS, timeout=dl.timeout(10))
    if r.status_code != 200:
        return None
    data = r.json() or []
    if not data:
        return None
    lat, lon = float(data[0]["lat"]), float(data[0]["lon"])
    addr = data[0].get("address") or {}
    district = ""
    for field in ("borough", "city_district", "district", "suburb"):
        district = _bezirk_name(str(addr.get(field) or ""))
        if district:
            break
    try:
        rr = await http.get(VBB_NEARBY_URL,
                            params={"latitude": lat, "longitude": lon,
                                    "results": 100, "distance": 1500},
                            headers=GEO_HEADERS, timeout=dl.timeout(12))
        if rr.status_code == 200:
            stops = rr.json() or []
            best = None
            for s in stops:
                prod = s.get("products") or {}
                if not (prod.get("subway") or prod.get("suburban")):
                    continue
                dist = s.get("distance")
                if dist is None:
                    loc = s.get("location") or {}
                    if loc.get("latitude") is None or loc.get("longitude") is None:
                        continue
                    dist = _haversine_m(lat, lon, float(loc["latitude"]),
                                        float(loc["longitude"]))
                name = re.sub(r"\s*\(Berlin\)$", "", str(s.get("name") or ""))
                if best is None or float(dist) < best[0]:
                    best = (float(dist), name)
            if best is None:
                return {"min": None, "station": "", "district": district,
                        "ts": int(time.time())}
            minutes = max(1, int(round(best[0] / 80.0)))
            return {"min": minutes, "station": best[1], "district": district,
                    "ts": int(time.time())}
    except Exception as exc:
        log.info("vbb nearby failed: %s", str(exc)[:80])
    if district:
        return {"min": None, "station": "", "district": district,
                "ts": int(time.time())}
    return None


async def _enrich_geo(http, cfg, st, ad: Ad, dl, budget: list[int]):
    if not ad.street:
        return
    cache = st.setdefault("geo_cache", {})
    plz = _berlin_plz(f"{ad.district or ''} {ad.title} {ad.body[:600]}")
    key = ad.street.strip().lower() + (f" @{plz}" if plz else "")
    weak = not ad.district or str(ad.district).strip() in ("Berlin", "berlin")
    hit = cache.get(key)
    if isinstance(hit, dict):
        if hit.get("min") is not None:
            ad.metro_min = int(hit["min"])
            ad.metro_station = str(hit.get("station") or "")
        if weak and hit.get("district"):
            ad.district = str(hit["district"])
        if hit.get("district") or not weak:
            return
    if budget[0] <= 0 or dl.expired() or dl.left() < 25:
        return
    budget[0] -= 1
    geo = None
    try:
        geo = await _metro_lookup(http, ad.street, dl, plz)
    except Exception as exc:
        log.info("geo lookup failed %s: %s", ad.street, str(exc)[:80])
    if geo is not None:
        cache[key] = {"min": geo.get("min"), "station": geo.get("station") or "",
                      "district": geo.get("district") or "", "ts": int(time.time())}
        if geo.get("min") is not None:
            ad.metro_min = int(geo["min"])
            ad.metro_station = str(geo.get("station") or "")
        if weak and geo.get("district"):
            ad.district = str(geo["district"])
    await asyncio.sleep(1.0)


def _wbs_from_detail(text: str) -> str:
    """WBS state from structured fields on a detail page (not from menu links)."""
    t = text or ""
    if re.search(r"(?:WBS|Wohnberechtigungsschein)\s*(?:erforderlich)?\s*[:\-]?\s*"
                 r"(?:nein|nicht erforderlich|nicht nötig|kein)\b", t, re.I):
        return "none"
    if re.search(r"(?:WBS|Wohnberechtigungsschein)\s*(?:erforderlich)?\s*[:\-]?\s*"
                 r"(?:ja|erforderlich)\b", t, re.I):
        return "required"
    if re.search(r"(?:ohne|kein(?:en)?)\s+(?:WBS|Wohnberechtigungsschein)\b", t, re.I):
        return "none"
    return ""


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
    pconf = portals.get(ad.source) if ad.source else {}
    detail_wbs = bool(pconf.get("detail_wbs"))
    need_detail = state in ("required", "unknown") or (not state and detail_wbs)
    if not need_detail or ad.wbs_label or ad.wbs_special:
        return
    wc = (st.get("warm_cache") or {}).get(ad.source or "")
    wentry = wc.get(ad.url) if isinstance(wc, dict) else None
    if isinstance(wentry, (list, tuple)) and len(wentry) >= 3:
        if wentry[2]:
            ad.wbs = str(wentry[2])
        return
    cache = st.setdefault("wbs_cache", {})
    hit = cache.get(ad.url)
    if isinstance(hit, dict) and ("wbs" in hit or not detail_wbs):
        ad.wbs_label = ad.wbs_label or str(hit.get("label") or "")
        ad.wbs_special = ad.wbs_special or bool(hit.get("special"))
        if not ad.wbs and hit.get("wbs"):
            ad.wbs = str(hit.get("wbs"))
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
            if not ad.wbs:
                ad.wbs = _wbs_from_detail(dtext)
    except Exception as exc:
        log.info("wbs enrich failed %s: %s", ad.url, str(exc)[:80])
    cache[ad.url] = {"label": ad.wbs_label, "special": bool(ad.wbs_special),
                     "wbs": ad.wbs}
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


def _street_key(street: str | None) -> str:
    raw = (street or "").lower().replace("ß", "ss")
    raw = re.sub(r"[^a-z0-9 ]", " ", _fold(raw))
    parts = []
    for tok in raw.split():
        parts.append(re.sub(r"str(?:asse)?$", "str", tok))
    return "".join(parts)


def _fp_key(ad: Ad) -> str:
    """Fingerprint to catch the same flat published on different sites with a
    different URL. Does not depend on the source name, so a flat on
    Kleinanzeigen, Immowelt and Ohne-Makler is stored only once."""
    if ad.size is None or ad.price is None or not ad.street:
        return ""
    street = _street_key(ad.street)
    if not street:
        return ""
    rooms = round(float(ad.rooms), 1) if ad.rooms else 0
    return f"fp:{street}:{round(float(ad.size), 1)}:{rooms}:{int(ad.price)}"


def _url_id_key(url: str) -> str:
    """Host + last URL path segment when it looks like a listing id, e.g.
    'howoge.de|1771-12782-22'. inberlinwohnen and the landlord site often
    share this id for the same flat."""
    try:
        p = urlparse(str(url or ""))
    except ValueError:
        return ""
    host = (p.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    seg = unquote((p.path or "").rstrip("/").rsplit("/", 1)[-1]).lower()
    seg = re.sub(r"\.(?:html?|php|aspx?)$", "", seg)
    if not host or len(seg) < 4 or not re.search(r"\d", seg):
        return ""
    return f"{host}|{seg}"


def _norm_rooms(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, 1) if f > 0 else None


def _flat_same_row(ad: Ad, row: dict) -> bool:
    """True when the ad and a stored catalog row are the same flat. Exact
    URL, URL id and exact fingerprint always count. A small size/rent
    tolerance counts only for another site, because inberlinwohnen and
    landlord portals round them a little differently (374 € vs 375 €)."""
    if not isinstance(row, dict):
        return False
    url = str(row.get("url") or "")
    if url and ad.url:
        if _canon_url(ad.url) == _canon_url(url):
            return True
        uid = _url_id_key(ad.url)
        if uid and uid == _url_id_key(url):
            return True
    street = _street_key(ad.street)
    if not street or _street_key(str(row.get("street") or "")) != street:
        return False
    rooms = _norm_rooms(ad.rooms)
    rrooms = _norm_rooms(row.get("rooms"))
    if rooms is not None and rrooms is not None:
        if abs(rooms - rrooms) > 0.1:
            return False
    elif rooms != rrooms:
        return False
    size = float(ad.size) if ad.size is not None else None
    price = int(ad.price) if ad.price is not None else None
    if size is None or price is None:
        return False
    try:
        rsize = float(row.get("size"))
        rprice = int(row.get("price"))
    except (TypeError, ValueError):
        return False
    if row.get("source") == ad.source:
        return (round(rsize, 1) == round(size, 1) and rprice == price)
    if abs(rsize - size) > 0.3:
        return False
    tol = max(5, int(round(price * 0.01)))
    return abs(rprice - price) <= tol


def _mark_same_row(ad: Ad, row: dict) -> bool:
    """Same flat for per-user marks. Like _flat_same_row, but a price change
    does not break the match between sites: a rent drop must not bring back
    a flat the user hid or already applied to."""
    if not isinstance(row, dict):
        return False
    url = str(row.get("url") or "")
    if url and ad.url:
        if _canon_url(ad.url) == _canon_url(url):
            return True
        uid = _url_id_key(ad.url)
        if uid and uid == _url_id_key(url):
            return True
    if row.get("source") == ad.source:
        return _flat_same_row(ad, row)
    street = _street_key(ad.street)
    if not street or _street_key(str(row.get("street") or "")) != street:
        return False
    rooms = _norm_rooms(ad.rooms)
    rrooms = _norm_rooms(row.get("rooms"))
    if rooms is not None and rrooms is not None:
        if abs(rooms - rrooms) > 0.1:
            return False
    elif rooms != rrooms:
        return False
    size = float(ad.size) if ad.size is not None else None
    try:
        rsize = float(row.get("size"))
    except (TypeError, ValueError):
        return False
    return size is not None and abs(rsize - size) <= 0.3


def _same_flat_key(ad: Ad, cat: dict) -> str | None:
    """Key of the catalog row from another site that is this same flat, or
    None."""
    for key, row in (cat or {}).items():
        if not isinstance(row, dict) or row.get("removed"):
            continue
        if row.get("source") == ad.source:
            continue
        if _flat_same_row(ad, row):
            return key
    return None


def _same_flat_other_source(ad: Ad, cat: dict) -> bool:
    """True when the catalog already has this flat from another site."""
    return bool(_same_flat_key(ad, cat))


DEDUP_CLEANUP = 1


def cleanup_old_duplicates(st: dict) -> int:
    """One-time removal of cross-site duplicates stored before the tolerant
    same-flat check existed. Keeps the landlord portal row over
    inberlinwohnen, then the oldest row, and moves per-user marks (hidden,
    applied, reminded) of a dropped row to the kept row."""
    cat = st.get("listings")
    if (not isinstance(cat, dict)
            or int(st.get("dedup_cleanup") or 0) >= DEDUP_CLEANUP):
        return 0
    active = [(str(k), r) for k, r in cat.items()
              if isinstance(r, dict) and not r.get("removed")]
    active.sort(key=lambda kv: (1 if kv[1].get("source") == "inberlinwohnen"
                                else 0,
                                int(kv[1].get("ts") or kv[1].get("added") or 0),
                                kv[0]))
    kept: dict = {}
    moved: dict[str, str] = {}
    for key, row in active:
        ads = _to_ads([row])
        target = _same_flat_key(ads[0], kept) if ads else None
        if target:
            moved[key] = target
        else:
            kept[key] = row
    if moved:
        st["listings"] = {
            k: r for k, r in cat.items()
            if k not in moved or (isinstance(r, dict) and r.get("removed"))}
        for field in ("hidden", "hidden_by_user", "applied_by_user",
                      "reminded_by_user"):
            node = st.get(field)
            if not isinstance(node, dict):
                continue
            maps = ([node] if field == "hidden" else
                    [m for m in node.values() if isinstance(m, dict)])
            for marks in maps:
                for old, new in moved.items():
                    if old in marks:
                        ts = marks.pop(old)
                        if new not in marks:
                            marks[new] = ts
        st["last_catalog_count"] = sum(
            1 for r in st["listings"].values()
            if isinstance(r, dict) and not r.get("removed"))
        log.info("dedup cleanup: dropped %d old duplicate(s): %s",
                 len(moved), ", ".join(sorted(moved)))
    st["dedup_cleanup"] = DEDUP_CLEANUP
    return len(moved)


MARK_ALIAS_VERSION = 1


def _is_mark_alias(key) -> bool:
    return str(key).startswith("~")


def _flat_alias_keys(ad: Ad) -> list[str]:
    """Flat identities stored next to the listing key in per-user marks,
    so a mark still works when the listing gets a new key or its row is gone."""
    out: list[str] = []
    u = _canon_url(ad.url)
    if u:
        out.append("~u:" + u)
    uid = _url_id_key(ad.url)
    if uid:
        out.append("~id:" + uid)
    fp = _fp_key(ad)
    if fp:
        out.append("~" + fp)
    return out


def _marks_for(st: dict, field: str, chat_id) -> dict:
    node = (st.get(field) or {}).get(str(chat_id))
    return node if isinstance(node, dict) else {}


def _flat_marked(st: dict, chat_id, ad: Ad, field: str) -> bool:
    """True when this user hid or applied to this flat in any form: the same
    listing key, a saved alias, or another copy of the same flat."""
    marks = _marks_for(st, field, chat_id)
    if not marks:
        return False
    if ad.key in marks:
        return True
    if any(a in marks for a in _flat_alias_keys(ad)):
        return True
    rows = st.get("listings")
    if not isinstance(rows, dict):
        return False
    for mk in marks:
        if _is_mark_alias(mk):
            continue
        row = rows.get(mk)
        if isinstance(row, dict) and _mark_same_row(ad, row):
            return True
    return False


def _ad_marked(st: dict, chat_id, ad: Ad) -> bool:
    return (_flat_marked(st, chat_id, ad, "hidden_by_user")
            or _flat_marked(st, chat_id, ad, "applied_by_user"))


def _key_flat_marked(st: dict, chat_id, key: str, field: str) -> bool:
    marks = _marks_for(st, field, chat_id)
    if str(key) in marks:
        return True
    rows = st.get("listings")
    row = rows.get(str(key)) if isinstance(rows, dict) else None
    if not isinstance(row, dict):
        return False
    ads = _to_ads([row])
    return bool(ads) and _flat_marked(st, chat_id, ads[0], field)


def _row_flat_marked(st: dict, chat_id, row: dict, field: str) -> bool:
    if not _marks_for(st, field, chat_id):
        return False
    ads = _to_ads([row])
    return bool(ads) and _flat_marked(st, chat_id, ads[0], field)


def _add_flat_mark(marks: dict, key: str, row: dict | None, now: int) -> None:
    marks[key] = now
    ads = _to_ads([row]) if isinstance(row, dict) else []
    if ads:
        for a in _flat_alias_keys(ads[0]):
            marks.setdefault(a, now)


def _clear_flat_mark(st: dict, marks: dict, key: str, row: dict | None) -> None:
    """Remove the mark of this flat: its key, its aliases, and any mark on
    another copy of the same flat."""
    drop = {key}
    ads = _to_ads([row]) if isinstance(row, dict) else []
    ad = ads[0] if ads else None
    rows = st.get("listings") if isinstance(st.get("listings"), dict) else {}
    if ad:
        for a in _flat_alias_keys(ad):
            if a in marks:
                drop.add(a)
        for mk in list(marks):
            if _is_mark_alias(mk):
                continue
            mrow = rows.get(mk)
            if isinstance(mrow, dict) and _mark_same_row(ad, mrow):
                drop.add(mk)
                mads = _to_ads([mrow])
                if mads:
                    for a in _flat_alias_keys(mads[0]):
                        if a in marks:
                            drop.add(a)
    for d in drop:
        marks.pop(d, None)


def attach_mark_aliases(st: dict) -> int:
    """One-time: add flat aliases to marks made before aliases existed."""
    if int(st.get("mark_aliases") or 0) >= MARK_ALIAS_VERSION:
        return 0
    rows = st.get("listings") if isinstance(st.get("listings"), dict) else {}
    n = 0
    for field in ("hidden_by_user", "applied_by_user"):
        for marks in (st.get(field) or {}).values():
            if not isinstance(marks, dict):
                continue
            for k, ts in list(marks.items()):
                if _is_mark_alias(k):
                    continue
                row = rows.get(k)
                ads = _to_ads([row]) if isinstance(row, dict) else []
                if not ads:
                    continue
                for a in _flat_alias_keys(ads[0]):
                    if a not in marks:
                        marks[a] = ts
                        n += 1
    st["mark_aliases"] = MARK_ALIAS_VERSION
    if n:
        log.info("mark aliases added: %d", n)
    return n


PER_USER_KEYS = {
    k for k in SETTABLE
    if k.startswith("filters.") or k in ("household_size", "wbs_level",
                                         "daily_summary_hour",
                                         "apply_remind_hours")
}


def user_cfg(st: dict, cfg: dict, chat_id) -> dict:
    """Global config with this user's personal overrides on top."""
    users = st.get("users") if isinstance(st, dict) else None
    u = (users or {}).get(str(chat_id)) if chat_id is not None else None
    if not isinstance(u, dict):
        u = {}
    out = dict(cfg)
    for k in ("household_size", "wbs_level", "daily_summary_hour",
              "apply_remind_hours"):
        if k in u:
            out[k] = u[k]
    f = dict(cfg.get("filters") or {})
    uf = u.get("filters")
    if isinstance(uf, dict):
        f.update(uf)
    out["filters"] = f
    return out


def save_user_value(st: dict, chat_id, cfg: dict, key: str, value) -> None:
    """Store a personal setting in state and keep the passed user cfg in sync."""
    users = st.setdefault("users", {})
    u = users.setdefault(str(chat_id), {})
    if key.startswith("filters."):
        f = u.setdefault("filters", {})
        f[key.split(".", 1)[1]] = value
    else:
        u[key] = value
    set_path(cfg, key, value)


def user_paused(st: dict, chat_id) -> bool:
    u = (st.get("users") or {}).get(str(chat_id))
    if isinstance(u, dict) and "paused" in u:
        return bool(u.get("paused"))
    return bool(st.get("paused"))


def set_user_paused(st: dict, chat_id, flag: bool) -> None:
    users = st.setdefault("users", {})
    users.setdefault(str(chat_id), {})["paused"] = bool(flag)


def ensure_subscribed(st: dict, chat_id) -> None:
    """Add a user to subs unless they pressed /stop."""
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return
    u = (st.get("users") or {}).get(str(cid))
    if isinstance(u, dict) and u.get("unsubscribed"):
        return
    subs = st.setdefault("subs", [])
    if cid not in subs:
        subs.append(cid)


def _save_tg_user(st: dict, chat_id, frm: dict | None) -> None:
    """Remember the Telegram account (username and name) of the user."""
    if not isinstance(frm, dict) or not frm:
        return
    try:
        cid = str(int(chat_id))
    except (TypeError, ValueError):
        return
    u = st.setdefault("users", {}).setdefault(cid, {})
    info = {"username": str(frm.get("username") or ""),
            "first_name": str(frm.get("first_name") or ""),
            "last_name": str(frm.get("last_name") or "")}
    if u.get("tg") != info:
        u["tg"] = info


def _anyone_active(st: dict) -> bool:
    subs = list(st.get("subs") or [])
    if not subs:
        return not bool(st.get("paused"))
    return any(not user_paused(st, c) for c in subs)


def user_hidden(st: dict, chat_id) -> dict:
    return _user_key_map(st, "hidden_by_user", chat_id)


def user_applied(st: dict, chat_id) -> dict:
    return _user_key_map(st, "applied_by_user", chat_id)


def user_reminded(st: dict, chat_id) -> dict:
    return _user_key_map(st, "reminded_by_user", chat_id)


def _user_key_map(st: dict, field: str, chat_id) -> dict:
    hb = st.setdefault(field, {})
    node = hb.setdefault(str(chat_id), {})
    if not isinstance(node, dict):
        node = {}
        hb[str(chat_id)] = node
    return node


def is_owner(st: dict, chat_id, cfg: dict | None = None) -> bool:
    if chat_id is None:
        return False
    ids: set[str] = set()
    for env_key in ("OWNER_ID", "OWNER_IDS"):
        for part in str(os.environ.get(env_key) or "").replace(";", ",").split(","):
            if part.strip():
                ids.add(part.strip())
    for key in ("owner_id", "owner_ids"):
        val = (cfg or {}).get(key)
        if isinstance(val, (list, tuple)):
            ids.update(str(x).strip() for x in val if str(x).strip())
        elif val is not None and str(val).strip():
            ids.add(str(val).strip())
    if st.get("owner_id") not in (None, ""):
        ids.add(str(st.get("owner_id")))
    return str(chat_id) in ids


def _users_sig(st: dict) -> str:
    raw = json.dumps({"u": st.get("users") or {},
                      "h": st.get("hidden_by_user") or {},
                      "a": st.get("applied_by_user") or {},
                      "r": st.get("reminded_by_user") or {}},
                     sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(raw.encode()).hexdigest()


def _recipients(st: dict, cfg: dict, ad: Ad, pre: bool = False) -> list:
    """Subscribers whose personal filters match this ad; [None] when there
    are no subscribers yet (listing is still stored in the catalog)."""
    subs = list(st.get("subs") or [])
    if not subs:
        return [None] if matches(ad, cfg.get("filters") or {}, cfg, pre=pre) else []
    out = []
    for cid in subs:
        if user_paused(st, cid) or _ad_marked(st, cid, ad):
            continue
        ucfg = user_cfg(st, cfg, cid)
        if matches(ad, ucfg.get("filters") or {}, ucfg, pre=pre):
            out.append(cid)
    return out


def _near_recipients(st: dict, cfg: dict, ad: Ad,
                     pre: bool = False) -> list[tuple[int, str]]:
    """Subscribers whose personal filters the ad almost matches."""
    subs = list(st.get("subs") or [])
    out: list[tuple[int, str]] = []
    for cid in subs:
        if user_paused(st, cid) or _ad_marked(st, cid, ad):
            continue
        ucfg = user_cfg(st, cfg, cid)
        f = ucfg.get("filters") or {}
        try:
            pct = int(f.get("near_limit_pct") or 0)
        except (TypeError, ValueError):
            pct = 0
        if pct <= 0:
            continue
        if pre:
            if matches(ad, f, ucfg, pre=True):
                continue
        if near_miss(ad, f, ucfg, pct):
            out.append((cid, "" if pre else near_miss(ad, f, ucfg, pct)))
    return out


def _any_priority(st: dict, cfg: dict, ad: Ad) -> bool:
    for cid in list(st.get("subs") or []):
        ucfg = user_cfg(st, cfg, cid)
        if _priority_of(ad, ucfg):
            return True
    return False


def _has_priority_users(st: dict, cfg: dict) -> bool:
    for cid in list(st.get("subs") or []):
        if user_paused(st, cid):
            continue
        ucfg = user_cfg(st, cfg, cid)
        prio = (ucfg.get("filters") or {}).get("priority_districts") or []
        if any(str(d).strip() for d in prio):
            return True
    return False


_PRIVATE_SOURCES = {"kleinanzeigen", "immowelt", "ohne_makler",
                    "wggesucht", "immoscout"}


async def _url_alive(http, obj, dl=None) -> bool | None:
    """Open the listing page and check that it is still online.
    True = alive, False = gone for sure (404/410 or a 'not available' page),
    None = could not check (bot wall, timeout, server error)."""
    if http is None:
        return None
    if isinstance(obj, dict):
        url = str(obj.get("url") or "")
    elif isinstance(obj, Ad):
        url = obj.url
    else:
        url = str(obj or "")
    if not url.startswith("http"):
        return None
    if dl is not None and dl.expired():
        return None
    try:
        r = await http.get(url, headers=BASE_HEADERS,
                           timeout=httpx.Timeout(ALIVE_TIMEOUT))
    except Exception:
        return None
    if r.status_code in (404, 410):
        return False
    if r.status_code != 200:
        return None
    try:
        text = _fold(r.text[:80000])
    except Exception:
        return None
    for marker in ALIVE_GONE_MARKERS:
        if marker in text:
            return False
    return True


def _is_developer_ad(obj) -> bool:
    """State-owned landlords and their portals (inberlinwohnen, HOWOGE,
    degewo, Gewobag, GESOBAU, WBM, Stadt und Land, Berlinovo)."""
    src = (obj.get("source") if isinstance(obj, dict)
           else getattr(obj, "source", ""))
    return str(src or "") not in _PRIVATE_SOURCES


def _sort_priority(st: dict, cfg: dict, ads: list) -> list:
    return sorted(ads, key=lambda a: (0 if _is_developer_ad(a) else 1,
                                     0 if _any_priority(st, cfg, a) else 1))


def _today_berlin() -> str:
    return datetime.now(BERLIN_TZ).strftime("%Y-%m-%d")


def _bump_day(st: dict, key: str, n: int = 1) -> None:
    ds = st.setdefault("day_stats", {})
    cur = ds.setdefault(_today_berlin(), {})
    cur[key] = int(cur.get(key) or 0) + n
    for old in sorted(ds)[:-14]:
        ds.pop(old, None)


def _bump_filter_stat(st: dict, reason: str) -> None:
    if not reason:
        return
    fs = st.setdefault("filter_stats", {})
    counts = fs.setdefault("counts", {})
    counts[reason] = int(counts.get(reason) or 0) + 1


def _fmt_posted(when: int | None, exact: bool = True) -> str:
    if not when:
        return ""
    try:
        dt = datetime.fromtimestamp(int(when), BERLIN_TZ)
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    today = datetime.now(BERLIN_TZ).date()
    day = dt.date()
    if day == today:
        txt = "сегодня"
    elif day == today - timedelta(days=1):
        txt = "вчера"
    else:
        txt = dt.strftime("%d.%m.%Y")
    if exact:
        txt += f" в {dt.strftime('%H:%M')}"
    return txt


def _fmt_age(sec: int) -> str:
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин"
    h, m = divmod(sec // 60, 60)
    if h < 24:
        return f"{h} ч {m} мин"
    d, h = divmod(h, 24)
    return f"{d} д {h} ч"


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
    if not sources.get("immowelt"):
        off.append("iw:")
    if not sources.get("ohne_makler"):
        off.append("om:")
    if not off:
        return
    prefixes = tuple(off)
    for key in ("seen", "listings"):
        node = st.get(key)
        if isinstance(node, dict):
            for k in list(node):
                if str(k).startswith(prefixes):
                    node.pop(k, None)


def _alert_allowed(st: dict, key: str, cooldown: int) -> bool:
    alerts = st.setdefault("alerts", {})
    now = int(time.time())
    if now - int(alerts.get(key) or 0) < cooldown:
        return False
    alerts[key] = now
    return True


async def send_alert(http, cfg, st, text: str, key: str = "alert",
                     cooldown: int = ALERT_COOLDOWN, force: bool = False) -> int:
    if not force and not _alert_allowed(st, key, cooldown):
        return 0
    n = 0
    for chat_id in list(st.get("subs") or []):
        await send(http, cfg, chat_id, text)
        await asyncio.sleep(0.4)
        n += 1
    return n


async def send_owner(http, cfg, st, text: str) -> int:
    """Service message to the owner only."""
    owners = [cid for cid in list(st.get("subs") or [])
              if is_owner(st, cid, cfg)]
    n = 0
    for chat_id in owners:
        await send(http, cfg, chat_id, text)
        await asyncio.sleep(0.3)
        n += 1
    return n


def _portal_quality_issues(st: dict) -> list[str]:
    """Problems found in the latest developer-portal scan."""
    stats = st.get("portal_stats") or {}
    issues: list[str] = []
    for name in portals.enabled_names():
        s = stats.get(name) or {}
        status = s.get("status") or ("?" if s else "—")
        if status != "ok":
            if status == "empty":
                issues.append(f"• {name}: 0 объявлений (сайт пуст или сломался парсер)")
            elif status == "—":
                issues.append(f"• {name}: ещё не опрашивалась")
            else:
                issues.append(f"• {name}: не ответила ({status})")
            continue
        q = s.get("quality") or {}
        n = int(q.get("n") or 0)
        if n <= 0:
            continue
        for field, label in (("district", "район не определяется"),
                             ("wbs", "WBS не указан"),
                             ("price", "цена не определяется"),
                             ("size", "площадь не определяется")):
            got = int(q.get(field) or 0)
            if got * 2 < n:
                issues.append(f"• {name}: {label} — у {n - got} из {n}")
    return issues


async def check_portal_quality(http, cfg, st) -> int:
    """Once a day check parsed fields of all enabled developer portals and
    send problems to the owner only."""
    day = _today_berlin()
    pq = st.setdefault("portal_quality", {})
    if pq.get("day") == day and pq.get("v") == QUALITY_VERSION:
        return 0
    pq["day"] = day
    pq["v"] = QUALITY_VERSION
    issues = _portal_quality_issues(st)
    pq["issues"] = issues
    pq["ts"] = int(time.time())
    if not issues:
        log.info("portal quality ok")
        return 0
    text = (f"🔍 <b>Проверка данных застройщиков</b> ({day[8:10]}.{day[5:7]})\n"
            + "\n".join(issues)
            + "\n\nПроверь парсер площадки или напиши /portals.")
    n = await send_owner(http, cfg, st, text)
    if n:
        log.warning("portal quality alert: %s", "; ".join(issues)[:200])
    return n


async def _mark_removed(http, cfg, st, name, ads, pushed, dl):
    """A portal returned its full list: rows of this portal that vanished are
    reported once as removed."""
    present = {a.key for a in ads}
    cat = st.get("listings") or {}
    now = int(time.time())
    gone = 0
    for key, row in list(cat.items()):
        if key in present or not isinstance(row, dict):
            continue
        if row.get("source") != name or row.get("removed"):
            continue
        row["removed"] = now
        gone += 1
        a = _to_ads([row])
        if a and pushed < MAX_PUSH_PER_RUN and gone <= REMOVE_PUSH_LIMIT:
            for cid in _recipients(st, cfg, a[0]):
                if cid is None or pushed >= MAX_PUSH_PER_RUN:
                    continue
                pushed += 1
                ucfg = user_cfg(st, cfg, cid)
                text = "🔴 <b>Снята с сайта:</b>\n\n" + render(a[0], cfg=ucfg)
                if await send_or_queue(http, cfg, st, cid, text, kind="removed",
                                       prio=False, dl=dl):
                    await asyncio.sleep(0.3)
    if gone:
        log.info("portal %s: %d listing(s) removed", name, gone)
        _bump_day(st, "removed", gone)
    return pushed


async def _mark_source_missing(http, cfg, st, name, ads, pushed, dl,
                               covered: bool = True):
    """Mark listings of a general source as removed after they disappeared
    from its results SOURCE_MISS_LIMIT scans in a row. Missing scans are only
    counted when the source returned a complete list (covered=True)."""
    if not covered:
        return pushed
    present = {a.key for a in ads}
    cat = st.get("listings") or {}
    now = int(time.time())
    limit = int(SOURCE_MISS_LIMIT.get(name, 3))
    gone_rows: list[dict] = []
    for key, row in list(cat.items()):
        if not isinstance(row, dict) or row.get("removed"):
            continue
        if row.get("source") != name:
            continue
        if key in present:
            if row.get("miss"):
                row["miss"] = 0
            continue
        row["miss"] = int(row.get("miss") or 0) + 1
        if row["miss"] >= limit:
            row["removed"] = now
            gone_rows.append(row)
    if not gone_rows:
        return pushed
    log.info("source %s: %d listing(s) removed", name, len(gone_rows))
    _bump_day(st, "removed", len(gone_rows))
    # Only the joint portal returns its complete list; notify about those.
    # Private search pages shift fast, so drop their stale rows silently.
    if name != "inberlinwohnen":
        return pushed
    return await _notify_removed(http, cfg, st, gone_rows, pushed, dl)


async def _notify_removed(http, cfg, st, rows, pushed, dl) -> int:
    """Tell subscribers (skipping hidden/applied ones) that these flats are
    gone from the site."""
    notified = 0
    for row in rows:
        if notified >= REMOVE_PUSH_LIMIT or pushed >= MAX_PUSH_PER_RUN or dl.expired():
            break
        a = _to_ads([row])
        if not a:
            continue
        notified += 1
        for cid in _recipients(st, cfg, a[0]):
            if cid is None or pushed >= MAX_PUSH_PER_RUN:
                continue
            pushed += 1
            ucfg = user_cfg(st, cfg, cid)
            text = "🔴 <b>Снята с сайта:</b>\n\n" + render(a[0], cfg=ucfg)
            if await send_or_queue(http, cfg, st, cid, text, kind="removed",
                                   prio=False, dl=dl):
                await asyncio.sleep(0.3)
    return pushed


async def _check_priority_alive(http, cfg, st, pushed, dl) -> int:
    """Re-check listings in priority districts every ALIVE_PERIOD_PRIO seconds.
    A flat whose page is gone is marked removed and subscribers get
    «Снята с сайта» instead of keeping a dead link in /list."""
    cat = st.get("listings") or {}
    now = int(time.time())
    cand: list[tuple[int, str, dict]] = []
    for key, row in cat.items():
        if not isinstance(row, dict) or row.get("removed"):
            continue
        if not _any_priority(st, cfg, row):
            continue
        last = int(row.get("alive_ts") or row.get("added") or row.get("ts") or 0)
        if last and now - last < ALIVE_PERIOD_PRIO:
            continue
        cand.append((last, key, row))
    if not cand or dl.expired():
        return pushed
    cand.sort(key=lambda t: t[0])
    gone_rows: list[dict] = []
    for last, key, row in cand[:ALIVE_CHECK_MAX]:
        if dl.expired():
            break
        res = await _url_alive(http, row, dl)
        row["alive_ts"] = now
        if res is False:
            row["removed"] = now
            row["alive_ts"] = 0
            gone_rows.append(row)
    if not gone_rows:
        return pushed
    log.info("priority alive check: %d listing(s) removed", len(gone_rows))
    _bump_day(st, "removed", len(gone_rows))
    return await _notify_removed(http, cfg, st, gone_rows, pushed, dl)


async def _ingest(http, cfg, st, ads, first, pushed, dl=None, geo_budget=None):
    cat = st.setdefault("listings", {})
    dl = dl or portals.NULL_DL
    filters = cfg.get("filters") or {}
    budget = [60 if first else 8]
    geo_budget = geo_budget if geo_budget is not None else [20 if first else 6]
    silent = first and cfg.get("silent_first_run", True)
    for ad in ads:
        if ad.key in st["seen"] and not isinstance(cat.get(ad.key), dict):
            # The catalog row is gone (trimmed or deduplicated): forget the
            # stale seen key and check the ad again.
            st["seen"].pop(ad.key, None)
        if ad.key in st["seen"]:
            existing = cat.get(ad.key)
            if isinstance(existing, dict) and existing.get("removed"):
                # Back in the source results: return it to the catalog.
                existing.pop("removed", None)
                existing["miss"] = 0
                existing["ts"] = int(time.time())
                if ad.price:
                    existing["price"] = ad.price
                if ad.size:
                    existing["size"] = ad.size
                if ad.district and (not existing.get("district")
                                    or existing.get("district") in ("Berlin",)):
                    existing["district"] = ad.district
                if (ad.wbs and ad.wbs != existing.get("wbs")
                        and existing.get("wbs") in ("", "unknown", None)):
                    existing["wbs"] = ad.wbs
                continue
            if isinstance(existing, dict):
                if (ad.district
                        and (not existing.get("district")
                             or str(existing.get("district")).strip() == "Berlin")):
                    existing["district"] = ad.district
                if (ad.wbs and ad.wbs != existing.get("wbs")
                        and existing.get("wbs") in ("", "unknown", None)):
                    existing["wbs"] = ad.wbs
            if (isinstance(existing, dict) and ad.price and existing.get("price")):
                if int(ad.price) > int(existing["price"]):
                    existing["price"] = ad.price
                    if ad.size:
                        existing["size"] = ad.size
                    continue
            if (isinstance(existing, dict)
                    and ad.price and existing.get("price")
                    and int(ad.price) < int(existing["price"])):
                old = existing["price"]
                ad.wbs = ad.wbs or str(existing.get("wbs") or "")
                ad.wbs_label = ad.wbs_label or str(existing.get("wbs_label") or "")
                ad.wbs_special = bool(ad.wbs_special or existing.get("wbs_special"))
                if existing.get("metro_min") is not None and ad.metro_min is None:
                    ad.metro_min = int(existing["metro_min"])
                    ad.metro_station = str(existing.get("metro_station") or "")
                now = int(time.time())
                existing.update({
                    "price": ad.price,
                    "cold": ad.cold if ad.cold is not None else existing.get("cold"),
                    "extras": ad.extras if ad.extras is not None else existing.get("extras"),
                    "body": ad.body[:300], "wbs": ad.wbs,
                    "wbs_label": ad.wbs_label, "wbs_special": ad.wbs_special,
                    "metro_min": ad.metro_min, "metro_station": ad.metro_station,
                    "ts": now,
                })
                if not silent:
                    recs = [c for c in _recipients(st, cfg, ad) if c is not None]
                    if recs:
                        _bump_day(st, "price_down")
                    prio_sent = 0
                    for cid in recs:
                        ucfg = user_cfg(st, cfg, cid)
                        prio = _priority_of(ad, ucfg)
                        text = ((f"💶 <b>Цена снижена: {old} € → {ad.price} €</b>\n\n")
                                + render(ad, cfg=ucfg))
                        if prio:
                            if prio_sent >= MAX_PRIORITY_PUSH_PER_RUN:
                                _queue_message(st, cid, text, ad.key, "down", True)
                                continue
                            prio_sent += 1
                        elif pushed >= MAX_PUSH_PER_RUN:
                            _queue_message(st, cid, text, ad.key, "down", False)
                            continue
                        else:
                            pushed += 1
                        if await send_or_queue(http, cfg, st, cid, text, key=ad.key,
                                               kind="down", prio=prio, dl=dl):
                            await asyncio.sleep(0.3)
            continue
        if not (_recipients(st, cfg, ad, pre=True)
                or _near_recipients(st, cfg, ad, pre=True)):
            rsn = _match_reject_reason(ad, cfg.get("filters") or {}, cfg, pre=True)
            _bump_filter_stat(st, rsn)
            continue
        dup_keys = ["u:" + _canon_url(ad.url)]
        fp = _fp_key(ad)
        if fp:
            dup_keys.append(fp)
        if any(k in st["seen"] for k in dup_keys):
            _bump_filter_stat(st, "duplicate")
            continue
        if _same_flat_other_source(ad, cat):
            _bump_filter_stat(st, "duplicate")
            continue
        await _enrich_wbs(http, cfg, st, ad, dl, budget)
        await _enrich_geo(http, cfg, st, ad, dl, geo_budget)
        recs = _recipients(st, cfg, ad)
        nrecs = _near_recipients(st, cfg, ad)
        if not recs and not nrecs:
            rsn = _match_reject_reason(ad, cfg.get("filters") or {}, cfg)
            _bump_filter_stat(st, rsn)
            continue
        now = int(time.time())
        posted = int(ad.posted) if ad.posted else now
        posted_exact = bool(ad.posted_exact) if ad.posted else True
        alive = True
        if not silent and (recs or nrecs) and ad.source in _PRIVATE_SOURCES:
            alive = await _url_alive(http, ad, dl)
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
            "metro_min": ad.metro_min, "metro_station": ad.metro_station,
            "ts": now, "added": now,
            "posted": posted, "posted_exact": posted_exact,
            "alive_ts": now,
        }
        if alive is False:
            cat[ad.key]["removed"] = now
            cat[ad.key]["alive_ts"] = 0
            _bump_day(st, "removed", 1)
            _bump_filter_stat(st, "gone")
            log.info("listing already gone, skipped: %s", ad.url)
            continue
        if len(cat) > MAX_LISTINGS:
            _trim_catalog(st)
            cat = st["listings"]
        _bump_day(st, "new")
        if nrecs:
            _bump_day(st, "near")
        if silent:
            continue
        prio_sent = 0
        cap_hit = False
        for cid in recs:
            if cid is None:
                continue
            ucfg = user_cfg(st, cfg, cid)
            prio = _priority_of(ad, ucfg)
            text = render(ad, cfg=ucfg, new=True, posted=posted,
                          posted_exact=posted_exact)
            if prio:
                if prio_sent >= MAX_PRIORITY_PUSH_PER_RUN:
                    _queue_message(st, cid, text, ad.key, "new", True)
                    continue
                prio_sent += 1
            else:
                if pushed >= MAX_PUSH_PER_RUN:
                    _queue_message(st, cid, text, ad.key, "new", False)
                    cap_hit = True
                    continue
                pushed += 1
            if await send_or_queue(http, cfg, st, cid, text, key=ad.key,
                                   kind="new", prio=prio, dl=dl):
                await asyncio.sleep(0.3)
        for cid, reason in nrecs:
            ucfg = user_cfg(st, cfg, cid)
            text = ("🔎 <b>Почти подходит</b>\n" + html.escape(reason) + "\n\n"
                    + render(ad, cfg=ucfg, new=True, posted=posted,
                             posted_exact=posted_exact))
            if pushed >= MAX_PUSH_PER_RUN:
                _queue_message(st, cid, text, ad.key, "near", False)
                cap_hit = True
                continue
            pushed += 1
            if await send_or_queue(http, cfg, st, cid, text, key=ad.key,
                                   kind="near", prio=False, dl=dl):
                await asyncio.sleep(0.3)
        if cap_hit:
            log.warning("push cap reached, remainder next run")
            return pushed, True
    return pushed, False


async def run_cycle(http, cfg, st, dl) -> int:
    first = len(st["seen"]) == 0
    pushed = 0
    scanned = 0
    prune_portal_state(st)
    prune_disabled_sources(st, cfg)
    st["filter_stats"] = {"ts": int(time.time()), "counts": {}}
    try:
        pushed = await drain_outbox(http, cfg, st, dl)
    except Exception:
        log.exception("outbox drain failed")
    stats = st.setdefault("portal_stats", {})
    geo_budget = [20 if first else 8]

    # Developer portals first: the bot's main focus is state-owned landlords.
    for name in portals.enabled_names():
        if dl.expired():
            log.warning("deadline hit before portal %s", name)
            break
        cached = (st.get("portal_urls") or {}).get(name)
        try:
            raw, used = await portals.fetch(http, name, cached_url=cached, dl=dl,
                                            cache=st.setdefault("warm_cache", {}))
            ads = _to_ads(raw)
            pconf = portals.get(name)
            quality = {
                "n": len(ads),
                "district": sum(1 for a in ads if a.district),
                "wbs": (len(ads) if pconf.get("detail_wbs")
                        else sum(1 for a in ads if a.wbs)),
                "price": sum(1 for a in ads if a.price),
                "size": sum(1 for a in ads if a.size),
            }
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
                       "ts": int(time.time()), "url": used,
                       "quality": quality}
        scanned += len(ads)
        log.info("portal %s: %d ads from %s", name, len(ads), used)
        pushed, capped = await _ingest(http, cfg, st, _sort_priority(st, cfg, ads),
                                       first, pushed, dl, geo_budget)
        if capped:
            return pushed
        pushed = await _mark_removed(http, cfg, st, name, ads, pushed, dl)

    await check_portal_quality(http, cfg, st)

    for name, fetcher in FETCHERS.items():
        if not (cfg.get("sources") or {}).get(name):
            continue
        if dl.expired():
            log.warning("deadline hit before source %s", name)
            break
        first_ibw_full = name == "inberlinwohnen" and not st.get("ibw_full_scan")
        periodic_ibw_full = (name == "inberlinwohnen" and bool(st.get("ibw_full_scan"))
                             and int(time.time()) - int(st.get("ibw_full_ts") or 0)
                             >= IBW_FULL_SCAN_PERIOD)
        full_ibw = first_ibw_full or periodic_ibw_full
        src_cfg = dict(cfg)
        src_cfg["_ibw_all_pages"] = False
        if full_ibw:
            src_cfg["_ibw_full_scan"] = True
        try:
            if name == "kleinanzeigen":
                ads = await fetcher(http, src_cfg, dl, st=st)
            else:
                ads = await fetcher(http, src_cfg, dl)
        except Exception as exc:
            log.warning("%s failed: %s", name, exc)
            st.setdefault("source_stats", {})[name] = {
                "count": 0, "status": "error", "error": str(exc)[:160],
                "ts": int(time.time())}
            continue
        st.setdefault("source_stats", {})[name] = {
            "count": len(ads), "status": "ok", "error": "",
            "ts": int(time.time())}
        if first_ibw_full:
            st["ibw_full_scan"] = True
        if full_ibw:
            st["ibw_full_ts"] = int(time.time())
        scanned += len(ads)
        log.info("%s: %d ads", name, len(ads))
        silent = first or (first_ibw_full and cfg.get("silent_first_run", True))
        pushed, capped = await _ingest(http, cfg, st, _sort_priority(st, cfg, ads),
                                       silent, pushed, dl, geo_budget)
        if (name == "inberlinwohnen" and st.get("ibw_full_scan")
                and not st.get("ibw_digest_sent")):
            n = await send_digest(http, cfg, st)
            log.info("first-scan digest: %d message(s)", n)
        if capped:
            return pushed
        try:
            pushed = await _mark_source_missing(
                http, cfg, st, name, ads, pushed, dl,
                covered=(name != "inberlinwohnen"
                         or bool(src_cfg.get("_ibw_all_pages"))))
        except Exception:
            log.exception("mark missing failed for %s", name)
        await asyncio.sleep(0.8 + random.random() * 0.5)

    if st.get("ibw_full_scan") and not st.get("ibw_digest_sent"):
        n = await send_digest(http, cfg, st)
        log.info("first-scan digest: %d message(s)", n)

    try:
        pushed = await _check_priority_alive(http, cfg, st, pushed, dl)
    except Exception:
        log.exception("priority alive check failed")

    enabled = portals.enabled_names()
    if enabled and not dl.expired():
        ok = [n for n in enabled if (stats.get(n) or {}).get("status") == "ok"]
        if not ok:
            detail = "; ".join(
                f"{n}: {(stats.get(n) or {}).get('status', '?')}" for n in enabled)
            n = await send_alert(
                http, cfg, st,
                "⚠️ <b>Все площадки застройщиков не ответили</b>\n"
                + html.escape(detail[:350]), key="portals")
            if n:
                log.warning("portal alert sent: %s", detail[:200])

    active_now = sum(1 for r in (st.get("listings") or {}).values()
                     if isinstance(r, dict) and not r.get("removed"))
    prev_count = int(st.get("last_catalog_count") or 0)
    if prev_count >= 10 and active_now < prev_count * 0.5:
        n = await send_alert(
            http, cfg, st,
            ("⚠️ <b>Каталог квартир резко уменьшился</b>\n"
             f"Было {prev_count}, стало {active_now}. "
             "Проверь площадки и state.json."), key="catalog_drop")
        if n:
            log.warning("catalog drop alert: %s -> %s", prev_count, active_now)
    st["last_catalog_count"] = active_now

    if st.get("outbox") and not dl.expired():
        try:
            await drain_outbox(http, cfg, st, dl)
        except Exception:
            log.exception("outbox drain failed")
    log.info("done: scanned %d, pushed %d, %.0fs", scanned, pushed,
             RUN_BUDGET_SEC - dl.left())
    return pushed


# ---------------------------------------------------------------- commands

async def cmd_set(http, cfg, chat_id: int, rest: str, st: dict | None = None):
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
    if st is not None and key in PER_USER_KEYS:
        save_user_value(st, chat_id, cfg, key, value)
        await send(http, cfg, chat_id,
                   f"{key} = {json.dumps(value, ensure_ascii=False)} (только для тебя)")
        return
    if not is_owner(st, chat_id, cfg):
        await send(http, cfg, chat_id,
                   "Это общая настройка бота — её меняет только владелец.\n"
                   "Личные фильтры меняй кнопкой «⚙️ Фильтры» или /set filters.*")
        return
    set_path(cfg, key, value)
    save_config(cfg)
    await send(http, cfg, chat_id, f"{key} = {json.dumps(value, ensure_ascii=False)}")


async def cmd_list(http, cfg, chat_id: int, st: dict, rest: str):
    try:
        limit = int(rest.strip()) if rest.strip() else 5
    except ValueError:
        limit = 5
    limit = max(1, min(limit, 20))
    prune_disabled_sources(st, cfg)
    if not _user_catalog(st, cfg, chat_id, 1):
        await send(http, cfg, chat_id,
                   "Пока пусто: бот ещё не нашёл квартир под твои фильтры.")
        return
    await _send_catalog_page(http, cfg, st, chat_id, 0, limit)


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
    lines.append(f"Бот показывает квартиры с требованием WBS {level} и квартиры без WBS.")
    lines.append("Квартиры с другим уровнем WBS (например, 140 при твоём 100) отклоняются.")
    lines.append("Особые требования (возраст, особый жилой спрос, студенты, WG) — тоже минус.")
    lines.append("Поменять: /set household_size 2")
    await send(http, cfg, chat_id, "<pre>" + html.escape("\n".join(lines)) + "</pre>")


async def cmd_limit(http, cfg, chat_id: int):
    h = max(1, int(cfg.get("household_size") or 1))
    heat = jc_heat(h)
    reg = jc_base(h, False) + heat
    soc = jc_base(h, True) + heat
    soft = max(reg, soc)
    f = cfg.get("filters") or {}
    lines = [
        f"Лимит Jobcenter, Берлин 2026, {h} чел.:",
        f"• обычная квартира: {jc_base(h, False):.0f} € + отопление {heat:.0f} € = {reg:.0f} €",
        f"• соцжильё / WBS: {jc_base(h, True):.0f} € + отопление {heat:.0f} € = {soc:.0f} €",
        f"• высокий шанс: до {reg:.0f} €",
        f"• средний шанс: до {soft:.0f} €",
        f"• низкий шанс: до {soft * 1.05:.0f} € (+5%)",
        f"• фильтр цены сейчас: до {f.get('max_rent_warm', '—')} € тёплыми",
        "",
        "В карточке видно, какой лимит применён и на сколько цена выше.",
    ]
    await send(http, cfg, chat_id, "<pre>" + html.escape("\n".join(lines)) + "</pre>")


async def cmd_status(http, cfg, chat_id: int, st: dict):
    now = int(time.time())
    last = int(st.get("last_run") or 0)
    when = (time.strftime("%d.%m %H:%M UTC", time.gmtime(last))
            if last else "ещё не было")
    ago = _fmt_age(now - last) + " назад" if last else "—"
    active = _user_catalog(st, cfg, chat_id)
    my_hidden = (sum(1 for k in user_hidden(st, chat_id)
                     if not _is_mark_alias(k))
                 + len(st.get("hidden") or {}))
    nxt = int(st.get("next_cycle_at") or 0)
    if nxt and nxt > now:
        eta = _fmt_age(nxt - now)
        local = datetime.fromtimestamp(nxt, BERLIN_TZ).strftime("%H:%M")
        next_txt = f"через {eta} (в {local} по Берлину)"
    elif last and now - last < 600:
        next_txt = "скоро — идёт проверка или она только что закончилась"
    else:
        next_txt = "по расписанию (опрос раз в ~1–2 мин, с приоритетом — чаще)"
    lines = [
        f"Цикл: {when} ({ago})",
        f"Следующий прогон: {next_txt}",
        "Новые настройки работают со следующего прогона.",
        f"Берлин сейчас: {datetime.now(BERLIN_TZ).strftime('%d.%m %H:%M')}",
        f"Состояние: {'пауза' if user_paused(st, chat_id) else 'работает'}",
        f"Подписчиков: {len(st.get('subs') or [])} · под твои фильтры: {len(active)} · "
        f"всего в базе: {_real_seen_count(st)} · скрыто тобой: {my_hidden}",
    ]
    ob = st.get("outbox")
    if isinstance(ob, list) and ob:
        lines.append(f"Очередь отправки (повтор при сбое): {len(ob)}")
    sources = cfg.get("sources") or {}
    enabled = [n for n, on in sources.items() if on]
    sstats = st.get("source_stats") or {}
    lines.append("")
    lines.append(f"Источники ({len(enabled)} вкл):")
    for n in enabled:
        s = sstats.get(n) or {}
        if s:
            tail = f"{s.get('count', 0)} шт · {s.get('status', '?')}"
            if s.get("error") and s.get("status") != "ok":
                tail += f" · {str(s['error'])[:70]}"
        else:
            tail = "ещё не опрашивался"
        lines.append(f"• {n}: {tail}")
    pen = portals.enabled_names()
    pstats = st.get("portal_stats") or {}
    okp = sum(1 for n in pen
              if (pstats.get(n) or {}).get("status") == "ok")
    lines.append("")
    lines.append(f"Площадки застройщиков: вкл {len(pen)}, ok {okp}")
    for n in pen:
        s = pstats.get(n) or {}
        if s:
            tail = f"{s.get('count', 0)} шт · {s.get('status', '?')}"
            if s.get("error") and s.get("status") != "ok":
                tail += f" · {str(s['error'])[:60]}"
        else:
            tail = "ещё не опрашивался"
        lines.append(f"• {n}: {tail}")
    ds = (st.get("day_stats") or {}).get(_today_berlin()) or {}
    lines.append("")
    lines.append(f"Сегодня: новых {int(ds.get('new') or 0)}, "
                 f"дешевле {int(ds.get('price_down') or 0)}, "
                 f"снято {int(ds.get('removed') or 0)}")
    lines.append("Дневная сводка: " +
                 (f"в {int(cfg.get('daily_summary_hour', 20))}:00 по Берлину"
                  if int(cfg.get("daily_summary_hour", 20)) >= 0
                  else "выключена"))
    await send(http, cfg, chat_id, "<pre>" + html.escape("\n".join(lines)) + "</pre>")


async def cmd_apply(http, cfg, chat_id: int, st: dict, rest: str):
    ad = None
    raw = rest.strip()
    if raw:
        try:
            n = int(raw)
        except ValueError:
            n = 0
        rows = _user_catalog(st, cfg, chat_id, 20)
        if 1 <= n <= len(rows):
            ads = _to_ads([rows[n - 1]])
            ad = ads[0] if ads else None
        elif n:
            await send(http, cfg, chat_id,
                       f"Нет квартиры №{n}. Посмотри /list и возьми номер оттуда.")
            return
    await _send_apply_letter(http, cfg, chat_id, ad, st)


async def _send_apply_letter(http, cfg, chat_id: int, ad: Ad | None = None,
                             st: dict | None = None):
    """Send the German application letter and document checklist for one flat
    (or the generic template when ad is None). Optional personal wording for
    the owner is read from state["owner_letter"], not from the code."""
    h = max(1, int(cfg.get("household_size") or 1))
    level = int(cfg.get("wbs_level") or 100)
    if h == 1:
        who = f"Ich bin 1 Person und habe einen Wohnberechtigungsschein (WBS {level})."
    else:
        who = f"Wir sind {h} Personen und haben einen Wohnberechtigungsschein (WBS {level})."
    if ad:
        subj = f"Bewerbung um die Wohnung: {ad.title[:90]}"
        bits = []
        if ad.price:
            bits.append(f"{ad.price} € warm")
        if ad.size:
            bits.append(f"{_num_fmt(ad.size)} m²")
        if ad.rooms:
            bits.append(f"{_num_fmt(ad.rooms)} Zimmer")
        if bits:
            subj += " – " + ", ".join(bits)
        obj = "die Wohnung (" + ", ".join(bits) + ")" if bits else "die oben genannte Wohnung"
    else:
        subj = "Bewerbung um die Wohnung: [название и параметры из объявления]"
        obj = "die oben genannte Wohnung"
    # Personal wording for the owner's letter lives only in the private state
    # (state["owner_letter"] = {"extra": "...", "traits": "..."}), never in code.
    extra = ""
    traits = "Ich bin zuverlässig, Nichtraucher/in und habe keine Mietschulden. "
    if st is not None and is_owner(st, chat_id, cfg):
        own = st.get("owner_letter")
        if isinstance(own, dict):
            extra = str(own.get("extra") or "")
            if extra and not extra.startswith(" "):
                extra = " " + extra
            own_traits = str(own.get("traits") or "").strip()
            if own_traits:
                traits = own_traits + " "
    letter = (
        f"Betreff: {subj}\n\n"
        "Sehr geehrte Damen und Herren,\n\n"
        f"hiermit bewerbe ich mich um {obj}. {who} Die Warmmiete liegt in meinem Budget.{extra}\n\n"
        f"{traits}Alle Unterlagen reiche ich sofort nach.\n\n"
        "Mit freundlichen Grüßen\n"
        "[Имя и фамилия]\n"
        "[Телефон]\n"
        "[E-Mail]"
    )
    head = "📝 <b>Готовый текст письма</b>"
    if ad:
        head += (f'\n🔗 <a href="{html.escape(ad.url, quote=True)}">'
                 f"{html.escape(ad.title[:100])}</a>")
    checks = (
        "📎 <b>Документы для отклика</b>\n"
        f"• WBS {level} — копия (Wohnberechtigungsschein)\n"
        "• Паспорт / Aufenthaltstitel\n"
        "• Доход: Bescheid Jobcenter или справка о зарплате за 3 месяца\n"
        "• Mietschuldenfreiheitsbescheinigung — справка об отсутствии долгов по аренде\n"
        "• Mieterselbstauskunft — анкета арендатора от Anbieter\n"
        "• Если есть: Schwerbehindertenausweis\n"
        "\n💡 Скопируй текст и отправь через форму или e-mail в объявлении. "
        "Перед отправкой вставь свои имя, телефон и почту."
    )
    await send(http, cfg, chat_id, head + "\n<pre>" + html.escape(letter) + "</pre>")
    await asyncio.sleep(0.4)
    await send(http, cfg, chat_id, checks)


# ---------------------------------------------------------------- button UI

DISTRICTS_UI = [
    ("Mitte", "Митте"),
    ("Friedrichshain", "Фридрихсхайн-Кройцберг"),
    ("Pankow", "Панков"),
    ("Charlottenburg", "Шарлоттенбург-Вильмерсдорф"),
    ("Spandau", "Шпандау"),
    ("Steglitz", "Штеглиц-Целендорф"),
    ("Tempelhof", "Темпельхоф-Шёнеберг"),
    ("Neukölln", "Нойкёльн"),
    ("Treptow", "Трептов-Кёпеник"),
    ("Marzahn", "Марцан-Хеллерсдорф"),
    ("Lichtenberg", "Лихтенберг"),
    ("Reinickendorf", "Райникендорф"),
]

BTN_HOME = "🏠 Мой поиск"
BTN_FILTERS = "⚙️ Фильтры"
BTN_LIST = "📋 Список квартир"
BTN_APPLY = "📝 Письмо"
BTN_STATUS = "📊 Статус"
BTN_HELP = "❓ Помощь"

REMOVE_KEYBOARD = {"remove_keyboard": True}

UI_KEYS = {
    "rent": "filters.max_rent_warm",
    "smin": "filters.min_size_m2",
    "smax": "filters.max_size_m2",
    "rmin": "filters.min_rooms",
    "rmax": "filters.max_rooms",
    "metro": "filters.max_walk_min_to_metro",
    "hh": "household_size",
    "wbs": "wbs_level",
    "chance": "filters.min_jobcenter_chance",
    "near": "filters.near_limit_pct",
    "remind": "apply_remind_hours",
}

CHANCE_UI = [("high", "высокий"), ("medium", "средний"),
             ("low", "низкий"), ("any", "любой")]

BOT_COMMANDS = [
    ("menu", "🏠 Мой поиск — сводка и пауза"),
    ("filters", "⚙️ Фильтры — цена, площадь, комнаты, районы"),
    ("list", "📋 Список квартир"),
    ("apply", "📝 Письмо арендодателю"),
    ("status", "📊 Статус поиска"),
    ("help", "❓ Помощь"),
    ("limit", "Лимиты Jobcenter"),
    ("wbs", "Требования WBS"),
    ("now", "Проверить площадки сейчас"),
    ("sources", "Источники объявлений"),
    ("portals", "Площадки застройщиков"),
    ("stats", "Статистика"),
    ("admin", "👥 Админ-панель (владелец)"),
    ("pause", "Пауза"),
    ("resume", "Продолжить поиск"),
    ("stop", "Отписаться"),
]


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _kb(rows: list) -> dict:
    return {"inline_keyboard": [r for r in rows if r]}


def _num_out(v) -> str:
    try:
        return f"{float(v):g}".replace(".", ",")
    except (TypeError, ValueError):
        return str(v)


def _opt_rows(opts, cur, alias: str, suffix: str = "") -> list:
    rows: list = []
    pair: list = []
    for v in opts:
        active = cur is not None and _num_out(cur) == _num_out(v)
        label = ("✅ " if active else "") + f"{_num_out(v)}{suffix}"
        pair.append(_btn(label, f"f|s|{alias}|{_num_out(v)}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    return rows


DEFAULT_EXCLUDE_KEYWORDS = tuple(DEFAULTS["filters"]["exclude_keywords"])


def _keyword_lists(cfg: dict) -> tuple[list[str], list[str]]:
    f = cfg.get("filters") or {}
    req = [str(k).strip() for k in (f.get("require_keywords") or [])
           if str(k).strip()]
    exc = [str(k).strip() for k in (f.get("exclude_keywords") or [])
           if str(k).strip()]
    return req, exc


def _custom_stop_words(exc: list[str]) -> list[str]:
    defaults = {_fold(w) for w in DEFAULT_EXCLUDE_KEYWORDS}
    return [w for w in exc if _fold(w) not in defaults]


def _parse_keywords(raw: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;\n]+", raw or ""):
        word = re.sub(r"\s+", " ", part).strip(" .;,")
        if not word or len(word) > 40:
            continue
        fw = _fold(word)
        if not fw or fw in seen:
            continue
        seen.add(fw)
        out.append(word)
        if len(out) >= 20:
            break
    return out


def _save_keywords(ucfg: dict, raw: str, kind: str) -> tuple[list[str], list[str]]:
    """Add words from raw to the user's list. Returns (all words, new words)."""
    key = "require_keywords" if kind == "require" else "exclude_keywords"
    f = ucfg.setdefault("filters", {})
    cur = [str(x).strip() for x in (f.get(key) or []) if str(x).strip()]
    have = {_fold(x) for x in cur}
    new = [w for w in _parse_keywords(raw) if _fold(w) not in have]
    if len(cur) + len(new) > 60:
        new = new[:max(0, 60 - len(cur))]
    res = cur + new
    f[key] = res
    return res, new


def _filter_lines(cfg: dict) -> list[str]:
    f = cfg.get("filters") or {}
    price = f.get("max_rent_warm") or 0
    smin = f.get("min_size_m2") or 0
    smax = f.get("max_size_m2") or 0
    rmin = f.get("min_rooms") or 0
    rmax = f.get("max_rooms") or 0
    if rmin and rmax:
        rooms = (_num_out(rmin) if float(rmin) == float(rmax)
                 else f"{_num_out(rmin)}–{_num_out(rmax)}")
    elif rmax:
        rooms = f"до {_num_out(rmax)}"
    elif rmin:
        rooms = f"от {_num_out(rmin)}"
    else:
        rooms = "любое количество"
    dists = [str(d) for d in (f.get("districts") or []) if str(d).strip()]
    labels = {k: label for k, label in DISTRICTS_UI}
    if dists:
        dist_txt = ", ".join(labels.get(d, d) for d in dists)
    else:
        dist_txt = "весь Берлин"
    prio = [str(d) for d in (f.get("priority_districts") or []) if str(d).strip()]
    prio_txt = ", ".join(labels.get(d, d) for d in prio) if prio else ""
    walk = int(f.get("max_walk_min_to_metro") or 0)
    chance = str(f.get("min_jobcenter_chance") or "any").lower()
    chance_txt = dict(CHANCE_UI).get(chance, chance)
    h = int(cfg.get("household_size") or 1)
    lvl = int(cfg.get("wbs_level") or 100)
    if smin and smax:
        size_txt = f"{_num_out(smin)}–{_num_out(smax)} м²"
    elif smax:
        size_txt = f"до {_num_out(smax)} м²"
    elif smin:
        size_txt = f"от {_num_out(smin)} м²"
    else:
        size_txt = "любая"
    near = int(f.get("near_limit_pct") or 0)
    try:
        remind = int(cfg.get("apply_remind_hours", 12))
    except (TypeError, ValueError):
        remind = 12
    lines = [
        f"💶 Цена: до {price} € тёплыми" if price else "💶 Цена: без ограничения",
        f"📐 Площадь: {size_txt}",
        f"🚪 Комнаты: {rooms}",
        f"🗺 Районы: {html.escape(dist_txt)}",
        ("⭐ Приоритет: " + html.escape(prio_txt) + " (ищутся и другие районы)"
         if prio else "⭐ Приоритет: не выбран (ищутся все районы)"),
        (f"🚇 До метро: до {walk} мин пешком" if walk
         else "🚇 До метро: без ограничения"),
        f"🏛 Шанс Jobcenter: {chance_txt}",
        f"👤 Профиль: {h} чел., WBS {lvl} (квартиры под твой уровень WBS)",
        (f"🔎 Почти подходит: до +{near}% к цене" if near
         else "🔎 Почти подходит: выключено"),
        (f"⏰ Напоминание об отклике: через {remind} ч" if remind > 0
         else "⏰ Напоминание об отклике: выключено"),
    ]
    req, exc = _keyword_lists(cfg)
    custom_stop = _custom_stop_words(exc)
    word_bits = []
    if req:
        word_bits.append("обязательно: " + ", ".join(req[:6])
                         + (" …" if len(req) > 6 else ""))
    if custom_stop:
        word_bits.append("стоп: " + ", ".join(custom_stop[:6])
                         + (" …" if len(custom_stop) > 6 else ""))
    words_txt = (" · ".join(word_bits) if word_bits
                 else "не заданы (только стандартные стоп-слова)")
    lines.append(f"🔤 Слова: {html.escape(words_txt)}")
    return lines


def _search_text(cfg: dict, st: dict, chat_id=None) -> str:
    paused = user_paused(st, chat_id) if chat_id is not None else bool(st.get("paused"))
    lines = [
        "🏠 <b>Мой поиск</b>",
        f"Состояние: {'⏸ пауза' if paused else '▶️ идёт поиск'}",
        "",
    ] + _filter_lines(cfg)
    lines.append("")
    lines.append("Сначала показываются квартиры застройщиков (inberlinwohnen, HOWOGE, degewo и др.), потом частные.")
    lines.append("Нажми «⚙️ Изменить критерии», чтобы выбрать цену, площадь, комнаты, районы и метро.")
    return "\n".join(lines)


async def _admin_text(http, cfg, st) -> str:
    subs: list[int] = []
    for c in st.get("subs") or []:
        try:
            subs.append(int(c))
        except (TypeError, ValueError):
            pass
    users = st.get("users") or {}
    sub_set = set(subs)
    order = [str(c) for c in subs]
    for uid in users:
        if uid not in order:
            order.append(str(uid))
    lines = ["👥 <b>Админ-панель</b>",
             f"Подписчиков: {len(subs)} · всего пользователей: {len(users)}"]
    for i, uid in enumerate(order, 1):
        u = users.get(uid) if isinstance(users.get(uid), dict) else {}
        tg = u.get("tg") if isinstance(u.get("tg"), dict) else {}
        if not tg.get("username") and not tg.get("first_name"):
            try:
                chat = await tg_call(http, cfg["bot_token"], "getChat",
                                     chat_id=int(uid))
                tg = {"username": str(chat.get("username") or ""),
                      "first_name": str(chat.get("first_name") or ""),
                      "last_name": str(chat.get("last_name") or "")}
                node = users.setdefault(uid, {})
                if isinstance(node, dict):
                    node["tg"] = tg
            except Exception as exc:
                log.info("getChat failed: %s", str(exc)[:80])
                tg = tg if isinstance(tg, dict) else {}
        name = " ".join(x for x in (tg.get("first_name"), tg.get("last_name")) if x)
        uname = ("@" + str(tg.get("username")) if tg.get("username")
                 else "без username")
        try:
            cid = int(uid)
        except (TypeError, ValueError):
            cid = 0
        if cid in sub_set:
            status = "на паузе" if user_paused(st, cid) else "подписан"
        elif u.get("unsubscribed"):
            status = "отписался"
        else:
            status = "не подписан — нажми /start в боте"
        role = "владелец, " if is_owner(st, cid, cfg) else ""
        lines.append("")
        lines.append(f"{i}. <b>{html.escape(name or 'Без имени')}</b> — "
                     f"{html.escape(uname)}")
        lines.append(f"    ID: <code>{html.escape(str(uid))}</code> · {role}{status}")
    return "\n".join(lines)


def _home_kb(st: dict, chat_id=None, cfg: dict | None = None) -> dict:
    paused = user_paused(st, chat_id) if chat_id is not None else bool(st.get("paused"))
    pause = "▶️ Возобновить поиск" if paused else "⏸ Поставить на паузу"
    rows = [
        [_btn(pause, "f|pause")],
        [_btn("⚙️ Изменить критерии", "f|filters"), _btn("⭐ Приоритетные районы", "f|prio")],
        [_btn("📋 Список квартир", "f|list"), _btn("📝 Письмо", "f|apply")],
        [_btn("📊 Статус", "f|status")],
    ]
    if cfg is not None and chat_id is not None and is_owner(st, chat_id, cfg):
        rows.append([_btn("👥 Админ-панель", "adm")])
    return _kb(rows)


def _near_menu(cfg: dict):
    cur = int((cfg.get("filters") or {}).get("near_limit_pct") or 0)
    rows = []
    for v, label in ((0, "Выключено"), (5, "до +5% к цене"),
                     (10, "до +10% к цене"), (15, "до +15% к цене")):
        rows.append([_btn(("✅ " if cur == v else "") + label, f"f|s|near|{v}")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("🔎 <b>«Почти подходит»</b>\n"
            "Бот пришлёт отдельное уведомление, если квартира не проходит только по цене "
            "(в пределах выбранного %) или на ~5 минут дальше от метро.\n"
            "Если потом цена снизится до твоего лимита, придёт обычное уведомление.\n"
            f"Сейчас: {'до +' + str(cur) + '%' if cur else 'выключено'}.")
    return text, _kb(rows)


def _remind_menu(cfg: dict):
    try:
        cur = int(cfg.get("apply_remind_hours", 12))
    except (TypeError, ValueError):
        cur = 12
    rows = []
    for v, label in ((0, "Выключить"), (6, "Через 6 часов"),
                     (12, "Через 12 часов"), (24, "Через 24 часа")):
        rows.append([_btn(("✅ " if cur == v else "") + label, f"f|s|remind|{v}")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("⏰ <b>Напоминание об отклике</b>\n"
            "Если квартира висит N часов, а ты не нажал «✅ Откликнулся», бот напомнит один раз.\n"
            f"Сейчас: {'через ' + str(cur) + ' ч' if cur > 0 else 'выключено'}.")
    return text, _kb(rows)


def _prio_menu(cfg: dict):
    sel = [str(x) for x in ((cfg.get("filters") or {}).get("priority_districts") or [])
           if str(x).strip()]
    rows = []
    for kw, label in DISTRICTS_UI:
        act = kw in sel
        rows.append([_btn(("✅ " if act else "▫️ ") + label, f"f|p|{kw}")])
    if sel:
        rows.append([_btn("🧹 Сбросить приоритет", "f|pclear")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    labels = {k: label for k, label in DISTRICTS_UI}
    cur = ", ".join(labels.get(d, d) for d in sel) if sel else "не выбран"
    text = ("⭐ <b>Приоритетные районы</b>\n"
            "Нажми на район, чтобы отметить или снять. Можно выбрать несколько.\n\n"
            "Что даёт приоритет:\n"
            "• квартиры из этих районов приходят со звёздочкой ⭐ рядом с названием;\n"
            "• они идут первыми и не теряются при лимите рассылки;\n"
            "• бот проверяет площадки чаще — примерно раз в минуту.\n\n"
            "Поиск идёт по всем районам: приоритет ничего не исключает.\n"
            "Ограничить поиск конкретными районами можно в «🗺 Районы».\n"
            f"Сейчас: {html.escape(cur)}.")
    return text, _kb(rows)


def _words_menu(cfg: dict):
    req, exc = _keyword_lists(cfg)
    defaults = {_fold(w) for w in DEFAULT_EXCLUDE_KEYWORDS}
    rows: list = []
    pair: list = []
    for i, w in enumerate(req):
        pair.append(_btn(f"❌ {w[:24]}", f"f|kwdel|req|{i}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    for i, w in enumerate(exc):
        if _fold(w) in defaults:
            continue
        pair.append(_btn(f"❌ {w[:24]}", f"f|kwdel|exc|{i}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    custom = _custom_stop_words(exc)
    rows.append([_btn("➕ Обязательное слово", "f|kwadd|req")])
    rows.append([_btn("🚫 Стоп-слово", "f|kwadd|exc")])
    if custom:
        rows.append([_btn("🧹 Убрать свои стоп-слова", "f|kwreset")])
    if req:
        rows.append([_btn("🧹 Очистить обязательные", "f|kwclear")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    req_txt = ", ".join(req) if req else "не заданы"
    custom_txt = ", ".join(custom) if custom else "только стандартные"
    lines = [
        "🔤 <b>Слова в объявлении</b>",
        "",
        f"✅ Обязательные: {html.escape(req_txt)}",
        "Квартира придёт, только если в тексте есть хотя бы одно из них.",
        "",
        f"🚫 Стоп-слова: {html.escape(custom_txt)}",
        f"Стандартных стоп-слов: {len(DEFAULT_EXCLUDE_KEYWORDS)} "
        "(WG, обмен, субаренда, студенты, 50+ и др.).",
        "Если в тексте есть стоп-слово, квартира не приходит.",
        "",
        "«➕» — добавить слово: бот попросит написать его сообщением.",
        "«❌» — убрать слово. Регистр и умлауты не важны.",
    ]
    return "\n".join(lines), _kb(rows)


def _filters_menu(cfg: dict):
    text = ("⚙️ <b>Критерии поиска</b>\n\n" + "\n".join(_filter_lines(cfg))
            + "\n\nНовое значение сохраняется сразу и работает со следующего прогона "
              "(обычно через 1–2 минуты; с приоритетом — примерно через минуту).\n"
              "Выбери раздел:")
    kb = _kb([
        [_btn("💶 Цена", "f|price"), _btn("📐 Площадь", "f|size")],
        [_btn("🚪 Комнаты", "f|rooms"), _btn("🗺 Районы", "f|dist")],
        [_btn("🚇 До метро", "f|metro"), _btn("🏛 Jobcenter", "f|chance")],
        [_btn("⭐ Приоритетные районы", "f|prio")],
        [_btn("🔤 Слова в объявлении", "f|words")],
        [_btn("🔎 Почти подходит", "f|near"), _btn("⏰ Напоминания", "f|remind")],
        [_btn("👤 Профиль (чел., WBS)", "f|profile")],
        [_btn("🏠 Мой поиск", "f|home")],
    ])
    return text, kb


def _price_menu(cfg: dict):
    cur = int((cfg.get("filters") or {}).get("max_rent_warm") or 0)
    rows = _opt_rows([400, 450, 500, 550, 600, 650, 700, 750, 800, 900, 1000],
                     cur, "rent", " €")
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("💶 <b>Максимальная цена</b>\n"
            "Тёплая аренда (с отоплением), € в месяц.\n"
            f"Сейчас: {'до ' + str(cur) + ' €' if cur else 'без ограничения'}.\n"
            "Выбери вариант:")
    return text, _kb(rows)


def _size_menu(cfg: dict):
    f = cfg.get("filters") or {}
    smin = f.get("min_size_m2") or 0
    smax = f.get("max_size_m2") or 0
    rows = [
        [_btn(f"Минимум: {_num_out(smin)} м²" if smin else "Минимум: не задан",
              "f|sizemin")],
        [_btn(f"Максимум: {_num_out(smax)} м²" if smax else "Максимум: не задан",
              "f|sizemax")],
        [_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")],
    ]
    text = ("📐 <b>Площадь квартиры</b>\n"
            f"Сейчас: {_num_out(smin) if smin else '0'}–{_num_out(smax) if smax else '∞'} м²\n"
            "Выбери, что изменить:")
    return text, _kb(rows)


def _smin_menu(cfg: dict):
    cur = (cfg.get("filters") or {}).get("min_size_m2") or 0
    rows = _opt_rows([15, 20, 25, 30, 35, 40], cur, "smin", " м²")
    rows.append([_btn("🔙 Назад", "f|size"), _btn("🏠 Мой поиск", "f|home")])
    return "📐 <b>Минимальная площадь</b>\nВыбери вариант:", _kb(rows)


def _smax_menu(cfg: dict):
    cur = (cfg.get("filters") or {}).get("max_size_m2") or 0
    rows = _opt_rows([30, 35, 40, 45, 50, 55, 60, 70, 80], cur, "smax", " м²")
    rows.append([_btn("🔙 Назад", "f|size"), _btn("🏠 Мой поиск", "f|home")])
    return "📐 <b>Максимальная площадь</b>\nВыбери вариант:", _kb(rows)


ROOM_PRESETS = [(1, 1, "1 комната"), (1, 2, "до 2 комнат"),
                (1, 3, "до 3 комнат"), (2, 3, "2–3 комнаты"),
                (0, 0, "без ограничений")]


def _rooms_menu(cfg: dict):
    f = cfg.get("filters") or {}
    cur = (float(f.get("min_rooms") or 0), float(f.get("max_rooms") or 0))
    rows = []
    for a, b, label in ROOM_PRESETS:
        act = cur == (float(a), float(b))
        rows.append([_btn(("✅ " if act else "") + label, f"f|rooms|{a}|{b}")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    return "🚪 <b>Количество комнат</b>\nВыбери вариант:", _kb(rows)


def _dist_menu(cfg: dict):
    sel = [str(x) for x in ((cfg.get("filters") or {}).get("districts") or [])]
    rows = []
    for kw, label in DISTRICTS_UI:
        act = kw in sel
        rows.append([_btn(("✅ " if act else "▫️ ") + label, f"f|d|{kw}")])
    rows.append([_btn("🌐 Весь Берлин (сбросить)", "f|distclear")])
    rows.append([_btn("⭐ Приоритетные районы", "f|prio")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("🗺 <b>Районы Берлина</b>\n"
            "Нажми на район, чтобы выбрать или убрать. Можно выбрать несколько.\n"
            "Пусто = весь Берлин.\n\n"
            "Этот выбор ограничивает поиск только выбранными районами.\n"
            "Если хочешь искать везде, но выделять любимые районы — "
            "нажми «⭐ Приоритетные районы».")
    return text, _kb(rows)


def _metro_menu(cfg: dict):
    cur = int((cfg.get("filters") or {}).get("max_walk_min_to_metro") or 0)
    rows: list = []
    pair: list = []
    for v in (0, 5, 10, 15, 20, 30):
        label = "Без ограничения" if v == 0 else f"до {v} мин"
        label = ("✅ " if cur == v else "") + label
        pair.append(_btn(label, f"f|s|metro|{v}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("🚇 <b>Время до метро</b>\n"
            "Сколько минут пешком до U/S-Bahn допустимо.\n"
            "«Без ограничения» = не учитывать.")
    return text, _kb(rows)


def _chance_menu(cfg: dict):
    cur = str((cfg.get("filters") or {}).get("min_jobcenter_chance") or "any").lower()
    rows = [[_btn(("✅ " if cur == v else "") + f"Шанс {label}",
                  f"f|s|chance|{v}")] for v, label in CHANCE_UI]
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    return "🏛 <b>Минимальный шанс одобрения Jobcenter</b>\nВыбери порог:", _kb(rows)


def _profile_menu(cfg: dict):
    h = int(cfg.get("household_size") or 1)
    lvl = int(cfg.get("wbs_level") or 100)
    rows = [
        [_btn(f"👤 Человек в семье: {h}", "f|profilehh")],
        [_btn(f"📄 Уровень WBS: {lvl}", "f|profilewbs")],
        [_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")],
    ]
    text = (f"👤 <b>Профиль</b>\nСейчас: {h} чел., WBS {lvl}\n"
            "Выбери раздел:")
    return text, _kb(rows)


def _profile_hh_menu(cfg: dict):
    cur = int(cfg.get("household_size") or 1)
    rows = [[_btn(("✅ " if cur == v else "") + f"{v} чел.",
                  f"f|s|hh|{v}")] for v in (1, 2, 3, 4, 5)]
    rows.append([_btn("🔙 Назад", "f|profile"), _btn("🏠 Мой поиск", "f|home")])
    return "👤 <b>Сколько человек в семье</b>\nВыбери вариант:", _kb(rows)


def _profile_wbs_menu(cfg: dict):
    cur = int(cfg.get("wbs_level") or 100)
    rows = [[_btn(("✅ " if cur == v else "") + f"WBS {v}",
                  f"f|s|wbs|{v}")] for v in (100, 140, 160, 180, 220)]
    rows.append([_btn("🔙 Назад", "f|profile"), _btn("🏠 Мой поиск", "f|home")])
    text = (f"📄 <b>Уровень WBS</b>\nСейчас: WBS {cur}.\n"
            f"Поиск покажет квартиры с требованием WBS {cur} и квартиры без WBS.\n"
            "Квартиры с другим уровнем WBS отклоняются.\n"
            "Выбери вариант:")
    return text, _kb(rows)


MENU_BUILDERS = {
    "price": _price_menu,
    "words": _words_menu,
    "size": _size_menu,
    "sizemin": _smin_menu,
    "sizemax": _smax_menu,
    "rooms": _rooms_menu,
    "dist": _dist_menu,
    "prio": _prio_menu,
    "metro": _metro_menu,
    "chance": _chance_menu,
    "near": _near_menu,
    "remind": _remind_menu,
    "profile": _profile_menu,
    "profilehh": _profile_hh_menu,
    "profilewbs": _profile_wbs_menu,
}

MENU_AFTER_SET = {
    "rent": _price_menu,
    "smin": _smin_menu,
    "smax": _smax_menu,
    "metro": _metro_menu,
    "chance": _chance_menu,
    "near": _near_menu,
    "remind": _remind_menu,
    "hh": _profile_hh_menu,
    "wbs": _profile_wbs_menu,
}


async def _show_menu(http, cfg, chat_id: int, text: str, kb: dict | None = None,
                     message_id: int | None = None):
    params = dict(chat_id=chat_id, text=text, parse_mode="HTML",
                  disable_web_page_preview=True)
    if kb is not None:
        params["reply_markup"] = kb
    if message_id:
        try:
            await tg_call(http, cfg["bot_token"], "editMessageText",
                          message_id=message_id, **params)
            return
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return
    try:
        await tg_call(http, cfg["bot_token"], "sendMessage", **params)
    except Exception as exc:
        log.warning("menu send failed: %s", exc)


async def register_commands(http, cfg):
    try:
        await tg_call(http, cfg["bot_token"], "setMyCommands",
                      commands=[{"command": c, "description": d}
                                for c, d in BOT_COMMANDS])
    except Exception as exc:
        log.info("setMyCommands failed: %s", str(exc)[:80])
    try:
        await tg_call(http, cfg["bot_token"], "setChatMenuButton",
                      menu_button={"type": "commands"})
    except Exception as exc:
        log.info("setChatMenuButton failed: %s", str(exc)[:80])


async def _handle_filter_cb(http, cfg, st, cid: int, data: str, cb: dict):
    msg = cb.get("message") or {}
    mid = msg.get("message_id")
    parts = data.split("|")
    action = parts[1] if len(parts) > 1 else ""
    ucfg = user_cfg(st, cfg, cid)
    f = ucfg.setdefault("filters", {})
    if action == "home":
        await _show_menu(http, ucfg, cid, _search_text(ucfg, st, cid), _home_kb(st, cid, ucfg), mid)
        return
    if action == "filters":
        text, kb = _filters_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "pause":
        set_user_paused(st, cid, not user_paused(st, cid))
        await _show_menu(http, ucfg, cid, _search_text(ucfg, st, cid), _home_kb(st, cid, ucfg), mid)
        return
    if action == "list":
        await _send_catalog_page(http, ucfg, st, cid, 0, 5)
        return
    if action == "status":
        await cmd_status(http, ucfg, cid, st)
        return
    if action == "apply":
        await cmd_apply(http, ucfg, cid, st, "")
        return
    if action == "s" and len(parts) >= 4:
        alias = parts[2]
        raw = "|".join(parts[3:])
        key = UI_KEYS.get(alias)
        kind = SETTABLE.get(key) if key else None
        if key and kind:
            try:
                save_user_value(st, cid, ucfg, key, coerce(raw, kind))
            except Exception as exc:
                log.warning("menu set %s: %s", key, exc)
        builder = MENU_AFTER_SET.get(alias)
        if builder:
            text, kb = builder(ucfg)
            await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "rooms" and len(parts) >= 4:
        try:
            save_user_value(st, cid, ucfg, "filters.min_rooms", coerce(parts[2], float))
            save_user_value(st, cid, ucfg, "filters.max_rooms", coerce(parts[3], float))
        except Exception as exc:
            log.warning("menu rooms: %s", exc)
        text, kb = _rooms_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "d" and len(parts) >= 3:
        kw = parts[2]
        cur = [str(x) for x in (f.get("districts") or []) if str(x).strip()]
        if kw in cur:
            cur.remove(kw)
        else:
            cur.append(kw)
        save_user_value(st, cid, ucfg, "filters.districts", cur)
        text, kb = _dist_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "distclear":
        save_user_value(st, cid, ucfg, "filters.districts", [])
        text, kb = _dist_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "p" and len(parts) >= 3:
        kw = parts[2]
        cur = [str(x) for x in (f.get("priority_districts") or []) if str(x).strip()]
        if kw in cur:
            cur.remove(kw)
        else:
            cur.append(kw)
        save_user_value(st, cid, ucfg, "filters.priority_districts", cur)
        text, kb = _prio_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "pclear":
        save_user_value(st, cid, ucfg, "filters.priority_districts", [])
        text, kb = _prio_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwadd" and len(parts) >= 3:
        kind = "require" if parts[2] == "req" else "exclude"
        node = st.setdefault("users", {}).setdefault(str(cid), {})
        node["await_kw"] = {"kind": kind, "ts": int(time.time())}
        title = "обязательные слова" if kind == "require" else "стоп-слова"
        note = ("Квартира придёт, если в тексте есть хотя бы одно из этих слов."
                if kind == "require" else
                "Квартира не придёт, если в тексте есть любое из этих слов.")
        text = (f"🔤 <b>Добавить {title}</b>\n\n"
                "Напиши слово или несколько слов через запятую.\n"
                f"{note}\n\nНапример: Balkon, Aufzug, Einbauküche")
        kb = _kb([[_btn("❌ Отмена", "f|kwcancel")]])
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwcancel":
        st.setdefault("users", {}).setdefault(str(cid), {}).pop("await_kw", None)
        text, kb = _words_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwdel" and len(parts) >= 4:
        kind, idx = parts[2], parts[3]
        key = "filters.require_keywords" if kind == "req" else "filters.exclude_keywords"
        cur = [str(x) for x in (f.get(key.split(".", 1)[1]) or [])
               if str(x).strip()]
        try:
            cur.pop(int(idx))
        except (ValueError, IndexError):
            pass
        save_user_value(st, cid, ucfg, key, cur)
        text, kb = _words_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwreset":
        save_user_value(st, cid, ucfg, "filters.exclude_keywords",
                        list(DEFAULT_EXCLUDE_KEYWORDS))
        text, kb = _words_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwclear":
        save_user_value(st, cid, ucfg, "filters.require_keywords", [])
        text, kb = _words_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    builder = MENU_BUILDERS.get(action)
    if builder:
        text, kb = builder(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)


async def _handle_callback(http, cfg, st, cb: dict):
    cid = ((cb.get("message") or {}).get("chat") or {}).get("id")
    data = str(cb.get("data") or "")
    if cid is None:
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"))
        except Exception:
            pass
        return
    _save_tg_user(st, cid, cb.get("from"))
    ensure_subscribed(st, cid)
    if data == "adm":
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"))
        except Exception:
            pass
        if is_owner(st, cid, cfg):
            text = await _admin_text(http, cfg, st)
            kb = _kb([[_btn("🔄 Обновить", "adm")],
                      [_btn("🏠 Мой поиск", "f|home")]])
            await _show_menu(http, cfg, cid, text, kb,
                             (cb.get("message") or {}).get("message_id"))
        return
    if data.startswith("f|"):
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"))
        except Exception:
            pass
        await _handle_filter_cb(http, cfg, st, cid, data, cb)
        return
    if data.startswith("letter|"):
        key = data[7:]
        row = (st.get("listings") or {}).get(key)
        ad = None
        if isinstance(row, dict) and not row.get("removed"):
            ads = _to_ads([row])
            ad = ads[0] if ads else None
        if ad is None:
            try:
                await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                              callback_query_id=cb.get("id"),
                              text="Квартиры уже нет в списке")
            except Exception:
                pass
            return
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"), text="✉️ Письмо готово")
        except Exception:
            pass
        try:
            await _send_apply_letter(http, user_cfg(st, cfg, cid), cid, ad, st)
        except Exception:
            log.exception("letter send failed")
        return
    toast = ""
    edit_msg = None
    if data.startswith("hide|"):
        key = data[5:]
        row = (st.get("listings") or {}).get(key)
        if row:
            _add_flat_mark(user_hidden(st, cid), key, row, int(time.time()))
            toast = "🙈 Скрыто для тебя"
        else:
            toast = "Квартиры уже нет в списке"
        edit_msg = cb.get("message") or {}
    elif data.startswith("app|"):
        key = data[4:]
        row = (st.get("listings") or {}).get(key)
        applied = user_applied(st, cid)
        was = _key_flat_marked(st, cid, key, "applied_by_user")
        gone = bool(isinstance(row, dict) and row.get("removed"))
        if isinstance(row, dict) and not was and not gone:
            alive = await _url_alive(http, row)
            if alive is False:
                gone = True
                row["removed"] = int(time.time())
                row["alive_ts"] = 0
                _bump_day(st, "removed", 1)
                log.info("listing gone on apply click: %s", row.get("url"))
        if gone:
            toast = "🔴 Объявление уже снято с сайта"
        elif row or was:
            if was:
                _clear_flat_mark(st, applied, key, row)
                toast = "↩️ Отметка снята"
            else:
                _add_flat_mark(applied, key, row, int(time.time()))
                if isinstance(row, dict):
                    row["alive_ts"] = int(time.time())
                toast = "✅ Откликнулся"
        else:
            toast = "Квартиры уже нет в списке"
        edit_msg = cb.get("message") or {}
    elif data.startswith("more|"):
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"))
        except Exception:
            pass
        try:
            off = max(0, int(data.split("|", 1)[1]))
        except ValueError:
            off = 0
        await _send_catalog_page(http, cfg, st, cid, off, 5)
        return
    try:
        params = {"callback_query_id": cb.get("id")}
        if toast:
            params["text"] = toast
        await tg_call(http, cfg["bot_token"], "answerCallbackQuery", **params)
    except Exception:
        pass
    if edit_msg and edit_msg.get("message_id"):
        try:
            await tg_call(http, cfg["bot_token"], "editMessageReplyMarkup",
                          chat_id=cid, message_id=edit_msg["message_id"],
                          reply_markup={"inline_keyboard": []})
        except Exception:
            pass


async def handle_update(http, cfg, st, upd: dict) -> bool:
    cb = upd.get("callback_query")
    if cb:
        await _handle_callback(http, cfg, st, cb)
        return False
    msg = upd.get("message")
    if not msg:
        return False
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    ucfg = user_cfg(st, cfg, chat_id)
    user = st.setdefault("users", {}).setdefault(str(chat_id), {})
    _save_tg_user(st, chat_id, msg.get("from"))
    if int(user.get("kb_v") or 0) < 2:
        guess = (text.split()[0] if text else "").split("@")[0].lower()
        if guess != "/start":
            await send(http, cfg, chat_id,
                       "Нижние кнопки убраны. Меню — в синей кнопке «Меню» рядом с полем ввода.",
                       reply_markup=REMOVE_KEYBOARD)
        user["kb_v"] = 2
    ensure_subscribed(st, chat_id)
    if text == BTN_HOME:
        await _show_menu(http, ucfg, chat_id, _search_text(ucfg, st, chat_id),
                         _home_kb(st, chat_id, ucfg))
        return False
    if text == BTN_FILTERS:
        t, kb = _filters_menu(ucfg)
        await _show_menu(http, ucfg, chat_id, t, kb)
        return False
    if text == BTN_LIST:
        await cmd_list(http, ucfg, chat_id, st, "")
        return False
    if text == BTN_APPLY:
        await cmd_apply(http, ucfg, chat_id, st, "")
        return False
    if text == BTN_STATUS:
        await cmd_status(http, ucfg, chat_id, st)
        return False
    if text == BTN_HELP:
        await send(http, ucfg, chat_id, HELP)
        return False
    pend = user.get("await_kw") if isinstance(user, dict) else None
    if isinstance(pend, dict) and text and not text.startswith("/"):
        user.pop("await_kw", None)
        if int(time.time()) - int(pend.get("ts") or 0) <= 900:
            kind = pend.get("kind")
            if kind in ("require", "exclude"):
                if re.fullmatch(r"(отмена|cancel|-|нет)", text.strip(), flags=re.I):
                    t, kb = _words_menu(ucfg)
                    await _show_menu(http, ucfg, chat_id, t, kb)
                    return False
                key = ("filters.require_keywords" if kind == "require"
                       else "filters.exclude_keywords")
                all_words, new = _save_keywords(ucfg, text, kind)
                save_user_value(st, chat_id, ucfg, key, all_words)
                if new:
                    note = ("✅ Добавлено: " + ", ".join(new[:8])
                            + (f" и ещё {len(new) - 8}" if len(new) > 8 else ""))
                else:
                    note = "Такие слова уже есть."
                t, kb = _words_menu(ucfg)
                await _show_menu(http, ucfg, chat_id, note + "\n\n" + t, kb)
                return False
    if not text.startswith("/"):
        return False
    user.pop("await_kw", None)
    cmd, _, rest = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    force = False
    if cmd != "/stop":
        ensure_subscribed(st, chat_id)

    if cmd == "/start":
        st.setdefault("users", {}).setdefault(str(chat_id), {}).pop("unsubscribed", None)
        if chat_id not in st["subs"]:
            st["subs"].append(chat_id)
        if not st.get("owner_id"):
            st["owner_id"] = int(chat_id)
        await send(http, cfg, chat_id,
                   "Подписал. Бот работает постоянно и отвечает за несколько секунд.\n"
                   "Новые квартиры приходят сюда автоматически.\n"
                   "Меню — в синей кнопке «Меню» рядом с полем ввода: «🏠 Мой поиск», "
                   "«⚙️ Фильтры», «📋 Список квартир», «📝 Письмо», «📊 Статус», «❓ Помощь».\n\n" + HELP,
                   reply_markup=REMOVE_KEYBOARD)
        await _show_menu(http, ucfg, chat_id, _search_text(ucfg, st, chat_id),
                         _home_kb(st, chat_id, ucfg))
    elif cmd == "/menu":
        await _show_menu(http, ucfg, chat_id, _search_text(ucfg, st, chat_id),
                         _home_kb(st, chat_id, ucfg))
    elif cmd == "/stop":
        st["subs"] = [c for c in st["subs"] if c != chat_id]
        st.setdefault("users", {}).setdefault(str(chat_id), {})["unsubscribed"] = True
        await send(http, cfg, chat_id, "Отписал. Вернёшься — /start.")
    elif cmd == "/pause":
        set_user_paused(st, chat_id, True)
        await send(http, ucfg, chat_id, "Пауза. Тебе новые квартиры не приходят, у других поиск идёт.")
    elif cmd == "/resume":
        set_user_paused(st, chat_id, False)
        await send(http, ucfg, chat_id, "Погнали.")
    elif cmd == "/now":
        force = True
        await send(http, cfg, chat_id, "Проверяю сейчас.")
    elif cmd == "/list":
        await cmd_list(http, ucfg, chat_id, st, rest)
    elif cmd == "/wbs":
        await cmd_wbs(http, ucfg, chat_id)
    elif cmd == "/limit":
        await cmd_limit(http, ucfg, chat_id)
    elif cmd == "/apply":
        await cmd_apply(http, ucfg, chat_id, st, rest)
    elif cmd == "/status":
        await cmd_status(http, ucfg, chat_id, st)
    elif cmd == "/filters":
        t, kb = _filters_menu(ucfg)
        await _show_menu(http, ucfg, chat_id, t, kb)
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
        if not is_owner(st, chat_id, cfg):
            await send(http, cfg, chat_id,
                       "Площадки застройщиков — общая настройка, её меняет только владелец.\n"
                       "Статус покажет /portals.")
            return False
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
        ka = st.get("ka_filter_stats") or {}
        ka_labels = (("short_term", "краткосрочные"), ("swap", "обмен"),
                     ("furnished", "меблированные"), ("wg", "WG"),
                     ("jobcenter", "запрет Jobcenter"),
                     ("not_berlin", "не из Берлина"))
        ka_rej = [f"{label} {int(ka.get(k) or 0)}"
                  for k, label in ka_labels if int(ka.get(k) or 0)]
        ka_txt = (f"Kleinanzeigen: карточек {int(ka.get('cards') or 0)}, "
                  f"прошло {int(ka.get('kept') or 0)}, "
                  f"отсеяно {int(ka.get('rejected') or 0)}")
        if ka_rej:
            ka_txt += "\n  " + ", ".join(ka_rej)
        if int(ka.get("detail_checked") or 0):
            ka_txt += f"\n  описаний проверено: {int(ka['detail_checked'])}"
        fs = st.get("filter_stats") or {}
        counts = fs.get("counts") or {}
        flt_labels = (("not_berlin", "не из Берлина"), ("price", "цена"),
                      ("size", "площадь"), ("rooms", "комнаты"), ("wg", "WG"),
                      ("keyword", "стоп-слова"), ("district", "район"),
                      ("metro", "метро"), ("wbs", "WBS"),
                      ("jobcenter", "шанс Jobcenter"), ("duplicate", "дубли"),
                      ("gone", "уже снято с сайта"))
        flt_rej = [f"{label} {int(counts.get(k) or 0)}"
                   for k, label in flt_labels if int(counts.get(k) or 0)]
        flt_txt = "Фильтры (последний цикл): " + (
            ", ".join(flt_rej) if flt_rej else "отсева не было")
        await send(http, cfg, chat_id,
                   f"в базе: {_real_seen_count(st)} объявлений\n"
                   f"подписчиков: {len(st['subs'])}\n"
                   f"площадок вкл: {len(enabled)}, ok: {ok}\n"
                   f"последний прогон: {when}\n\n"
                   f"{ka_txt}\n{flt_txt}")
    elif cmd == "/admin":
        if not is_owner(st, chat_id, cfg):
            await send(http, cfg, chat_id, "Админ-панель доступна только владельцу.")
            return False
        text = await _admin_text(http, cfg, st)
        kb = _kb([[_btn("🔄 Обновить", "adm")],
                  [_btn("🏠 Мой поиск", "f|home")]])
        await _show_menu(http, cfg, chat_id, text, kb)
    elif cmd == "/set":
        await cmd_set(http, ucfg, chat_id, rest, st)
    else:
        await send(http, ucfg, chat_id, HELP)
    return force


async def poll_updates(http, cfg, st, wait: int = 0) -> bool:
    params = {"offset": st.get("offset", 0), "timeout": wait,
              "allowed_updates": ["message", "callback_query"]}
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

# A Telegram bot token (123456:AA...) and long numeric IDs (chat ids, user ids).
_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{25,}")
_LONG_ID_RE = re.compile(r"(?<!\d)\d{8,}(?!\d)")


def mask_sensitive(text) -> str:
    """Hide bot tokens and long numeric IDs in a log line."""
    text = _TOKEN_RE.sub("<token>", str(text))
    return _LONG_ID_RE.sub("<id>", text)


class MaskingFormatter(logging.Formatter):
    """Mask tokens and long IDs in log messages and in tracebacks."""

    def format(self, record):
        return mask_sensitive(super().format(record))


def setup_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(MaskingFormatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    # httpx logs every request URL at INFO, including the Telegram bot token.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def one_pass():
    setup_logging()
    t_start = time.time()
    log.info("run start pid=%s budget=%ss", os.getpid(), RUN_BUDGET_SEC)
    cfg = load_config()
    st = load_state()
    changed = cleanup_old_duplicates(st)
    if attach_mark_aliases(st):
        changed = 1
    if changed:
        save_state(st)
    dl = portals.Deadline(RUN_BUDGET_SEC)
    async with httpx.AsyncClient(follow_redirects=True,
                                 timeout=httpx.Timeout(REQUEST_TIMEOUT)) as http:
        await register_commands(http, cfg)
        force = await poll_updates(http, cfg, st)
        changed = portals.apply_toggles(st)
        if changed:
            log.info("portal toggles applied: %s", ", ".join(changed))
        if force or _anyone_active(st):
            await run_cycle(http, cfg, st, dl)
            try:
                await maybe_send_reminders(http, cfg, st)
            except Exception:
                log.exception("reminders failed")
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
    changed = cleanup_old_duplicates(st)
    if attach_mark_aliases(st):
        changed = 1
    if changed:
        save_state(st)
    poll_interval = max(60, int(cfg.get("poll_interval_sec", 180)))
    log.info("loop start pid=%s max=%ss poll=%ss", os.getpid(),
             LOOP_MAX_SEC, poll_interval)
    next_cycle = 0.0
    cycle_task: asyncio.Task | None = None
    rerun = False
    async with httpx.AsyncClient(follow_redirects=True,
                                 timeout=httpx.Timeout(REQUEST_TIMEOUT)) as http:
        await register_commands(http, cfg)
        while time.time() - started < LOOP_MAX_SEC:
            before = (st.get("offset"), tuple(st.get("subs") or []),
                      bool(st.get("paused")), len(st.get("listings") or {}),
                      len(st.get("hidden") or {}), _users_sig(st))
            try:
                force = await poll_updates(http, cfg, st, wait=LOOP_POLL_WAIT)
            except Exception:
                log.exception("poll failed")
                force = False
            if force:
                rerun = True
            dirty = before != (st.get("offset"), tuple(st.get("subs") or []),
                               bool(st.get("paused")), len(st.get("listings") or {}),
                               len(st.get("hidden") or {}), _users_sig(st))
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
                delay = (min(poll_interval, 60) if _has_priority_users(st, cfg)
                         else poll_interval)
                next_cycle = time.time() + delay
                st["next_cycle_at"] = int(next_cycle)
                try:
                    await maybe_send_daily(http, cfg, st)
                except Exception:
                    log.exception("daily summary failed")
                try:
                    await maybe_send_reminders(http, cfg, st)
                except Exception:
                    log.exception("reminders failed")
                dirty = True
            now = time.time()
            if cycle_task is None and (rerun or (_anyone_active(st)
                                                 and now >= next_cycle)):
                rerun = False
                st["last_run"] = int(now)
                st["next_cycle_at"] = 0
                cycle_task = asyncio.create_task(
                    run_cycle(http, cfg, st, portals.Deadline(RUN_BUDGET_SEC)))
                dirty = True
            if dirty:
                save_state(st)
        # Let a running cycle finish while the HTTP client is still open.
        if cycle_task is not None:
            try:
                await asyncio.wait_for(cycle_task, timeout=90)
            except Exception:
                log.warning("cycle cut at loop end")
    save_state(st)
    log.info("loop end after %.0fs", time.time() - started)


if __name__ == "__main__":
    setup_logging()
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
        elif "--alert" in args:
            i = args.index("--alert")
            text = args[i + 1] if i + 1 < len(args) else "flatbot: ошибка задания"

            async def _alert():
                cfg = load_config()
                st = load_state()
                async with httpx.AsyncClient(
                        follow_redirects=True,
                        timeout=httpx.Timeout(REQUEST_TIMEOUT)) as http:
                    n = await send_alert(http, cfg, st, html.escape(text),
                                         key="job", cooldown=0, force=True)
                save_state(st)
                print("alert sent to", n, "chat(s)")

            asyncio.run(_alert())
        else:
            asyncio.run(one_pass())
    except KeyboardInterrupt:
        pass
