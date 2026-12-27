"""Immowelt, Ohne-Makler, WG-Gesucht and Immoscout sources."""
from __future__ import annotations

from bs4 import BeautifulSoup
from urllib.parse import urljoin
import asyncio
import portals
import random
import re

from ..ads import Ad, BASE_HEADERS, IS24_API, SOURCE_NAMES, SourceError, WGG_BASE, _district, _euro, _size_rooms
from ..settings import REQUEST_TIMEOUT, log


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
