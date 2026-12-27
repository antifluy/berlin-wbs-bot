"""Listing filter matching and near-miss logic."""
from __future__ import annotations

import math

from .ads import Ad, _ad_is_berlin
from .util import _fold
from .wbs import CHANCE_RANK, is_wg, jobcenter_chance, wbs_fit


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
