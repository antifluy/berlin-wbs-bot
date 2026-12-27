"""One ingestion pass: filters, dedup, alerts and state updates."""
from __future__ import annotations

import asyncio
import html
import portals
import time

from .dedup import _canon_url, _fp_key, _same_flat_other_source
from .filters import _match_reject_reason
from .geo import _enrich_geo, _enrich_wbs
from .health import _url_alive
from .render import render
from .settings import MAX_LISTINGS, MAX_PRIORITY_PUSH_PER_RUN, MAX_PUSH_PER_RUN, log
from .state_store import _trim_catalog
from .telegram import _queue_message, send_or_queue
from .users import _near_recipients, _recipients, user_cfg
from .util import _PRIVATE_SOURCES, _bump_day, _bump_filter_stat, _priority_of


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
