"""Duplicate detection and cleanup."""
from __future__ import annotations

from urllib.parse import unquote
from urllib.parse import urlparse
import re

from .ads import Ad
from .geo import _to_ads
from .settings import log
from .util import _fold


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
