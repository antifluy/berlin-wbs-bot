"""inberlinwohnen source and the FETCHERS table of all listing sources."""
from __future__ import annotations

from bs4 import BeautifulSoup
from urllib.parse import urlparse
import asyncio
import hashlib
import httpx
import portals
import re

from ..ads import Ad, BASE_HEADERS, SourceError, _parse_posted
from ..settings import log
from ..wbs import parse_wbs_detail
from .ka import kleinanzeigen
from .misc import immoscout, immowelt, ohne_makler, wggesucht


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
