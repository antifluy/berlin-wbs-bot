"""Kleinanzeigen source: search queries, detail parsing and filters."""
from __future__ import annotations

from bs4 import BeautifulSoup
from urllib.parse import urljoin
import asyncio
import portals
import random
import re
import time

from ..ads import Ad, BASE_HEADERS, KA_BASE, SOURCE_NAMES, SourceError, _district, _euro, _parse_posted, _size_rooms
from ..settings import REQUEST_TIMEOUT, log
from ..wbs import parse_wbs_detail
from .ka_rules import (KA_CACHE_VERSION, _ka_detail_price, _ka_eligible,
                       _ka_postertype, _ka_reject_reason, _ka_seller_types)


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


async def _ka_fetch_detail(http, ad: Ad, dl) -> tuple[str, str, str] | None:
    """Description text, seller type and seller name of one Kleinanzeigen ad."""
    if dl.expired() or dl.left() < 10:
        return None
    try:
        r = await http.get(ad.url, headers=BASE_HEADERS,
                           timeout=dl.timeout(12), follow_redirects=True)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            el = soup.select_one("#viewad-description-text")
            txt = ""
            if el is not None:
                txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))[:4000]
            post = soup.select_one(".userprofile-teaser--postertype")
            box = post if post is not None else soup.select_one(
                "#vip-userprofile, .userprofile-teaser.is-active")
            stype = _ka_postertype(
                box.get_text(" ", strip=True)[:300] if box is not None else "")
            prof = soup.select_one("#vip-userprofile h2")
            sname = (re.sub(r"\s+", " ", prof.get_text(" ", strip=True))[:120]
                     if prof is not None else "")
            if txt or stype:
                return txt, stype, sname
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
                "jobcenter": 0, "advertiser": 0, "wbs": 0, "not_berlin": 0,
                "detail_checked": 0, "detail_rejected": 0, "detail_cached": 0}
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
        sellers = _ka_seller_types(r.text)
        for art in soup.select("li[data-adid], article.aditem"):
            adid = (art.get("data-adid") or "").strip()
            a = (art.select_one(".adlist--item--boldtitle a, h2 a, "
                                "a.aditem-main--middle--link")
                 or art.select_one("a[href*='/s-anzeige/']"))
            href = (art.get("data-href") or (a.get("href") if a is not None else "")
                    or "").strip()
            if not adid or not href or adid in seen_ids:
                continue
            seen_ids.add(adid)
            title_el = (a or art.select_one("h2 a")
                        or art.select_one(".aditem-main--middle--description"))
            loc_el = art.select_one(".adlist--item--info--location, "
                                    ".aditem-main--top--left")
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
                seller_type=sellers.get(adid, ""),
            )
            ka_stats["cards"] += 1
            reason = _ka_reject_reason(ad)
            if reason:
                ka_stats["rejected"] += 1
                ka_stats[reason] += 1
                continue
            cached = cache.get(ad.key)
            if (isinstance(cached, dict) and cached.get("v") == KA_CACHE_VERSION
                    and now - int(cached.get("ts") or 0) <= 7 * 86400):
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
                if cached.get("price"):
                    ad.price = int(cached["price"])
                out.append(ad)
                ka_stats["kept"] += 1
                continue
            res = await _ka_fetch_detail(http, ad, dl)
            detail = ""
            if res is not None:
                detail, stype, sname = res
                if stype:
                    ad.seller_type = stype
                if sname:
                    ad.seller_name = sname
            if detail:
                ka_stats["detail_checked"] += 1
                ad.body = (detail + " " + ad.body)[:4000]
                dprice = _ka_detail_price(detail)
                if dprice and (not ad.price or dprice > ad.price):
                    ad.price = dprice
                label, special = parse_wbs_detail(detail)
                ad.wbs_label = ad.wbs_label or label
                ad.wbs_special = bool(ad.wbs_special or special)
                low = f"{ad.title} {detail}".lower()
                if re.search(r"wbs[^.|]{0,25}(nicht erforderlich|nicht nötig|\bnein\b)", low):
                    ad.wbs = "none"
                elif re.search(r"\bwbs\b", low):
                    ad.wbs = "required"
            if res is not None or ad.seller_type:
                reason = _ka_reject_reason(ad, checked=True)
                if reason:
                    ka_stats["detail_rejected"] += 1
                    ka_stats["rejected"] += 1
                    ka_stats[reason] += 1
                    if res is not None:
                        cache[ad.key] = {"v": KA_CACHE_VERSION, "ts": now,
                                         "ok": False, "reason": reason,
                                         "label": ad.wbs_label,
                                         "special": bool(ad.wbs_special)}
                    continue
            if detail and st is not None:
                st.setdefault("wbs_cache", {})[ad.url] = {
                    "label": ad.wbs_label, "special": bool(ad.wbs_special),
                    "ts": now}
            if res is not None:
                cache[ad.key] = {"v": KA_CACHE_VERSION, "ts": now,
                                 "ok": True, "reason": "",
                                 "label": ad.wbs_label,
                                 "special": bool(ad.wbs_special),
                                 "wbs": ad.wbs, "price": ad.price}
            out.append(ad)
            ka_stats["kept"] += 1
        await asyncio.sleep(1.0 + random.random())
    if len(cache) > 1500:
        newest = sorted(cache.items(), key=lambda kv: int((kv[1] or {}).get("ts") or 0),
                        reverse=True)[:1500]
        cache.clear()
        cache.update(dict(newest))
    return out
