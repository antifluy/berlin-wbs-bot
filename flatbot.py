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
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

import portals

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"

log = logging.getLogger("flatbot")

MAX_PUSH_PER_RUN = 25
RUN_BUDGET_SEC = 300
STATE_KEEP_DAYS = 45
MAX_SEEN = 20000
REQUEST_TIMEOUT = 15

DEFAULTS = {
    "bot_token": "",
    "poll_interval_sec": 180,
    "silent_first_run": True,
    "radius_km": 10,
    "pages": {"kleinanzeigen": 2, "wggesucht": 1},
    "sources": {"kleinanzeigen": True, "wggesucht": True, "immoscout": False},
    "filters": {
        "min_rent_warm": 0,
        "max_rent_warm": 1300,
        "min_rooms": 1.0,
        "max_rooms": 3.0,
        "min_size_m2": 35,
        "max_size_m2": 150,
        "require_price": True,
        "districts": [],
        "exclude_keywords": ["WG-Zimmer", "Tauschwohnung", "Untermiete",
                             "Zwischenmiete", "nur an Frauen", "Seniorenwohnung"],
        "require_keywords": [],
    },
}

SETTABLE = {
    "poll_interval_sec": int,
    "silent_first_run": bool,
    "radius_km": float,
    "pages.kleinanzeigen": int,
    "pages.wggesucht": int,
    "filters.max_rent_warm": int,
    "filters.min_rent_warm": int,
    "filters.min_rooms": float,
    "filters.max_rooms": float,
    "filters.min_size_m2": float,
    "filters.max_size_m2": float,
    "filters.require_price": bool,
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
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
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
    st.setdefault("last_run", 0)
    if not isinstance(st["seen"], dict):
        st["seen"] = {}
    return st


def save_state(st: dict):
    cutoff = int(time.time()) - STATE_KEEP_DAYS * 86400
    seen = {k: v for k, v in st["seen"].items() if int(v) >= cutoff}
    if len(seen) > MAX_SEEN:
        newest = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN]
        seen = dict(newest)
    st["seen"] = seen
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


def _euro(text: str) -> int | None:
    if not text:
        return None
    m = re.search(r"(\d{1,3}(?:\.\d{3})+|\d+)\s*(?:€|EUR)",
                  text.replace("\xa0", " "))
    if not m:
        return None
    try:
        return int(m.group(1).replace(".", ""))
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
        for art in soup.select("article.aditem"):
            adid = (art.get("data-adid") or "").strip()
            href = (art.get("data-href") or "").strip()
            if not adid or not href:
                continue
            title_el = art.select_one("h2 a") or art.select_one(
                ".aditem-main--middle--description")
            loc_el = art.select_one(".aditem-main--top--left")
            price_el = art.select_one(".aditem-main--middle--price-shipping--price")
            body = art.get_text(" ", strip=True)
            size, rooms = _size_rooms(body)
            out.append(Ad(
                key=f"ka:{adid}",
                source="kleinanzeigen",
                title=(title_el.get_text(" ", strip=True) if title_el else body[:80]),
                url=urljoin(KA_BASE, href),
                price=_euro(price_el.get_text(" ", strip=True) if price_el else ""),
                size=size,
                rooms=rooms,
                district=(loc_el.get_text(" ", strip=True) if loc_el else None)
                         or _district(body),
                body=body[:4000],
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
        for card in soup.select("div.wgg_card, div.offer_list_item"):
            a = card.select_one("a[href$='.html']")
            if not a:
                continue
            href = a.get("href") or ""
            m = re.search(r"/(\d{5,})\.html", href)
            if not m or m.group(1) in seen:
                continue
            ext = m.group(1)
            seen.add(ext)
            body = card.get_text(" ", strip=True)
            h3 = card.select_one("h3")
            title = (a.get("title") or (h3.get_text(" ", strip=True) if h3 else "")).strip()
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


FETCHERS = {
    "kleinanzeigen": kleinanzeigen,
    "wggesucht": wggesucht,
    "immoscout": immoscout,
}


# ---------------------------------------------------------------- filters

def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = s.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s).lower()


def matches(ad: Ad, f: dict) -> bool:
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

    return True


# ---------------------------------------------------------------- telegram

async def tg_call(http, token: str, method: str, **params):
    url = f"https://api.telegram.org/bot{token}/{method}"
    for attempt in range(4):
        r = await http.post(url, json=params, timeout=45)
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


def render(ad: Ad) -> str:
    bits = []
    if ad.price:
        bits.append(f"{ad.price} €")
    if ad.size:
        bits.append(f"{ad.size:g} м²")
    if ad.rooms:
        bits.append(f"{ad.rooms:g} комн.")
    meta = " · ".join(bits) if bits else "цена/метраж не указаны"
    return (f"<b>{html.escape(ad.title[:140])}</b>\n"
            f"{html.escape(meta)}\n"
            f"{html.escape(ad.district or 'Берлин')}\n"
            f"{html.escape(ad.url)}\n"
            f"<i>{ad.source}</i>")


async def broadcast(http, cfg, st, text: str):
    for chat_id in list(st["subs"]):
        await send(http, cfg, chat_id, text)
        await asyncio.sleep(0.4)


# ---------------------------------------------------------------- cycle

def _to_ads(rows: list[dict]) -> list[Ad]:
    """Portal rows -> Ad without trusting the producer's key set. Missing keys
    become None, unknown keys are dropped, so Ad(**row) can never TypeError."""
    fields = ("key", "source", "title", "url", "price",
              "size", "rooms", "district", "body")
    out = []
    for row in rows:
        kw = {k: row.get(k) for k in fields}
        kw["key"] = str(kw.get("key") or "")
        kw["source"] = str(kw.get("source") or "portal")
        kw["title"] = str(kw.get("title") or "Immobilie")
        kw["url"] = str(kw.get("url") or "")
        kw["body"] = str(kw.get("body") or "")
        if not kw["url"].startswith("http"):
            continue
        out.append(Ad(**kw))
    return out


async def _ingest(http, cfg, st, ads, first, pushed):
    for ad in ads:
        if ad.key in st["seen"]:
            continue
        if not matches(ad, cfg.get("filters") or {}):
            continue
        st["seen"][ad.key] = int(time.time())
        if first and cfg.get("silent_first_run", True):
            continue
        if pushed >= MAX_PUSH_PER_RUN:
            log.warning("push cap reached, remainder next run")
            return pushed, True
        pushed += 1
        await broadcast(http, cfg, st, render(ad))
        await asyncio.sleep(0.3)
    return pushed, False


async def run_cycle(http, cfg, st, dl) -> int:
    first = len(st["seen"]) == 0
    pushed = 0
    scanned = 0
    stats = st.setdefault("portal_stats", {})

    for name, fetcher in FETCHERS.items():
        if not (cfg.get("sources") or {}).get(name):
            continue
        if dl.expired():
            log.warning("deadline hit before source %s", name)
            break
        try:
            ads = await fetcher(http, cfg, dl)
        except Exception as exc:
            log.warning("%s failed: %s", name, exc)
            continue
        scanned += len(ads)
        log.info("%s: %d ads", name, len(ads))
        pushed, capped = await _ingest(http, cfg, st, ads, first, pushed)
        if capped:
            return pushed
        await asyncio.sleep(0.8 + random.random() * 0.5)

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
                   "Подписал. Проверка по cron GitHub, обычно раз в 10–25 минут.\n\n" + HELP)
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
            stat = (st.get("portal_stats") or {}).get(name) or {}
            mark = "вкл " if p.get("enabled") else "выкл"
            status = stat.get("status") or ("—" if not stat else "?")
            tail = f" · {stat.get('count', 0)} шт · {status}" if stat else ""
            u = stat.get("url") or ""
            if u:
                path = "/" + u.split("/", 3)[-1] if u.count("/") >= 3 else u
                tail += f" · {path[:44]}"
            if stat.get("error") and status != "ok":
                tail += f"\n     {stat['error']}"
            rows.append(f"{mark}  {name}{tail}")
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
        ok = sum(1 for v in (st.get("portal_stats") or {}).values()
                 if (v or {}).get("status") == "ok")
        await send(http, cfg, chat_id,
                   f"в базе: {len(st['seen'])} объявлений\n"
                   f"подписчиков: {len(st['subs'])}\n"
                   f"порталов ok: {ok}\n"
                   f"последний прогон: {when}")
    elif cmd == "/set":
        await cmd_set(http, cfg, chat_id, rest)
    else:
        await send(http, cfg, chat_id, HELP)
    return force


async def poll_updates(http, cfg, st) -> bool:
    try:
        updates = await tg_call(http, cfg["bot_token"], "getUpdates",
                                offset=st.get("offset", 0), timeout=0,
                                allowed_updates=["message"])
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
    setup_logging()
    while True:
        try:
            await one_pass()
        except Exception:
            log.exception("pass failed")
        cfg = load_config()
        await asyncio.sleep(int(cfg.get("poll_interval_sec", 180)))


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
