"""Kleinanzeigen source: search queries, detail parsing and filters."""
from __future__ import annotations

from bs4 import BeautifulSoup
from urllib.parse import urljoin
import asyncio
import portals
import random
import re
import time

from ..ads import Ad, BASE_HEADERS, KA_BASE, SOURCE_NAMES, SourceError, _ad_is_berlin, _district, _euro, _parse_posted, _size_rooms
from ..settings import REQUEST_TIMEOUT, log
from ..util import _fold
from ..wbs import is_wg, parse_wbs_detail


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
                        "label": ad.wbs_label, "special": bool(ad.wbs_special),
                        "ts": now}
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
