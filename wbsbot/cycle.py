"""One full scan cycle over all sources."""
from __future__ import annotations

import asyncio
import html
import httpx
import portals
import random
import time

from .digest import send_digest
from .geo import _to_ads
from .health import _check_priority_alive, _mark_removed, _mark_source_missing, _sort_priority, check_portal_quality, prune_disabled_sources, send_alert
from .ingest import _ingest
from .settings import IBW_FULL_SCAN_PERIOD, RUN_BUDGET_SEC, log
from .sources import FETCHERS
from .state_store import prune_portal_state
from .telegram import drain_outbox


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
        try:
            pushed, capped = await _ingest(http, cfg, st, _sort_priority(st, cfg, ads),
                                           first, pushed, dl, geo_budget)
        except Exception as exc:
            log.exception("portal %s ingest failed: %s", name, exc)
            stats[name]["status"] = "error"
            stats[name]["error"] = f"ingest: {exc}"[:200]
            continue
        if capped:
            return pushed
        try:
            pushed = await _mark_removed(http, cfg, st, name, ads, pushed, dl)
        except Exception:
            log.exception("mark removed failed for portal %s", name)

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
        try:
            pushed, capped = await _ingest(http, cfg, st, _sort_priority(st, cfg, ads),
                                           silent, pushed, dl, geo_budget)
        except Exception as exc:
            log.exception("%s ingest failed: %s", name, exc)
            st.setdefault("source_stats", {})[name] = {
                "count": len(ads), "status": "error",
                "error": f"ingest: {exc}"[:160], "ts": int(time.time())}
            continue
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
