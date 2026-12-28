"""Metro distance lookup and WBS/geo enrichment."""
from __future__ import annotations

from bs4 import BeautifulSoup
import asyncio
import math
import portals
import re
import time

from .ads import Ad, BASE_HEADERS, SOURCE_NAMES, _berlin_plz, _bezirk_name
from .settings import log
from .wbs import _AGE_RE, parse_wbs_detail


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
                     "wbs": ad.wbs, "ts": int(time.time())}
    await asyncio.sleep(0.25)
