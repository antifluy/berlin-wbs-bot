"""Listing liveness checks, portal quality checks, removals and owner alerts."""
from __future__ import annotations

import asyncio
import httpx
import portals
import time

from .ads import Ad, BASE_HEADERS
from .settings import ALERT_COOLDOWN, ALIVE_CHECK_MAX, ALIVE_GONE_MARKERS, ALIVE_PERIOD_PRIO, ALIVE_TIMEOUT, PORTAL_MISS_LIMIT, QUALITY_VERSION, SOURCE_MISS_LIMIT, STATE_PATH, STATE_SIZE_WARN_BYTES, log
from .telegram import send
from .users import _any_priority, owner_ids
from .util import _fold, _is_developer_ad, _today_berlin


async def _url_alive(http, obj, dl=None) -> bool | None:
    """Open the listing page and check that it is still online.
    True = alive, False = gone for sure (404/410 or a 'not available' page),
    None = could not check (bot wall, timeout, server error)."""
    if http is None:
        return None
    if isinstance(obj, dict):
        url = str(obj.get("url") or "")
    elif isinstance(obj, Ad):
        url = obj.url
    else:
        url = str(obj or "")
    if not url.startswith("http"):
        return None
    if dl is not None and dl.expired():
        return None
    try:
        r = await http.get(url, headers=BASE_HEADERS,
                           timeout=httpx.Timeout(ALIVE_TIMEOUT))
    except Exception:
        return None
    if r.status_code in (404, 410):
        return False
    if r.status_code != 200:
        return None
    try:
        text = _fold(r.text[:80000])
    except Exception:
        return None
    for marker in ALIVE_GONE_MARKERS:
        if marker in text:
            return False
    return True


def _sort_priority(st: dict, cfg: dict, ads: list) -> list:
    return sorted(ads, key=lambda a: (0 if _is_developer_ad(a) else 1,
                                     0 if _any_priority(st, cfg, a) else 1))


def prune_disabled_sources(st: dict, cfg: dict) -> None:
    """Drop cached seen/listing rows of sources switched off in config."""
    sources = cfg.get("sources") or {}
    off = []
    if not sources.get("wggesucht"):
        off.append("wgg:")
    if not sources.get("kleinanzeigen"):
        off.append("ka:")
    if not sources.get("immoscout"):
        off.append("is24:")
    if not sources.get("immowelt"):
        off.append("iw:")
    if not sources.get("ohne_makler"):
        off.append("om:")
    if not off:
        return
    prefixes = tuple(off)
    for key in ("seen", "listings"):
        node = st.get(key)
        if isinstance(node, dict):
            for k in list(node):
                if str(k).startswith(prefixes):
                    node.pop(k, None)


def _alert_ready(st: dict, key: str, cooldown: int) -> bool:
    alerts = st.get("alerts")
    if not isinstance(alerts, dict):
        alerts = {}
    now = int(time.time())
    return now - int(alerts.get(key) or 0) >= cooldown


def _alert_recipients(st: dict, cfg: dict) -> list:
    """Technical alerts go to the owner only (state/config owner or env
    OWNER_ID/OWNER_IDS); all subscribers only when no owner is known."""
    subs = list(st.get("subs") or [])
    owners = owner_ids(st, cfg)
    return owners or subs


async def send_alert(http, cfg, st, text: str, key: str = "alert",
                     cooldown: int = ALERT_COOLDOWN, force: bool = False) -> int:
    """Service alert for the owner only (all subscribers if no owner is set).
    The cooldown starts only after Telegram confirmed at least one delivery,
    so a failed send is retried on the next cycle."""
    if not force and not _alert_ready(st, key, cooldown):
        return 0
    n = 0
    for chat_id in _alert_recipients(st, cfg):
        if await send(http, cfg, chat_id, text):
            n += 1
        await asyncio.sleep(0.4)
    if n:
        st.setdefault("alerts", {})[key] = int(time.time())
    return n


async def send_owner(http, cfg, st, text: str) -> int:
    """Service message to the owner only."""
    n = 0
    for chat_id in owner_ids(st, cfg):
        if await send(http, cfg, chat_id, text):
            n += 1
        await asyncio.sleep(0.3)
    return n


def _portal_quality_issues(st: dict) -> list[str]:
    """Problems found in the latest developer-portal scan."""
    stats = st.get("portal_stats") or {}
    issues: list[str] = []
    for name in portals.enabled_names():
        s = stats.get(name) or {}
        status = s.get("status") or ("?" if s else "—")
        if status != "ok":
            if status == "empty":
                issues.append(f"• {name}: 0 объявлений (сайт пуст или сломался парсер)")
            elif status == "—":
                issues.append(f"• {name}: ещё не опрашивалась")
            else:
                issues.append(f"• {name}: не ответила ({status})")
            continue
        q = s.get("quality") or {}
        n = int(q.get("n") or 0)
        if n <= 0:
            continue
        for field, label in (("district", "район не определяется"),
                             ("wbs", "WBS не указан"),
                             ("price", "цена не определяется"),
                             ("size", "площадь не определяется")):
            got = int(q.get(field) or 0)
            if got * 2 < n:
                issues.append(f"• {name}: {label} — у {n - got} из {n}")
    return issues


async def check_portal_quality(http, cfg, st) -> int:
    """Once a day check parsed fields of all enabled developer portals and
    send problems to the owner only."""
    day = _today_berlin()
    pq = st.setdefault("portal_quality", {})
    if pq.get("day") == day and pq.get("v") == QUALITY_VERSION:
        return 0
    pq["day"] = day
    pq["v"] = QUALITY_VERSION
    issues = _portal_quality_issues(st)
    pq["issues"] = issues
    pq["ts"] = int(time.time())
    if not issues:
        log.info("portal quality ok")
        return 0
    text = (f"🔍 <b>Проверка данных застройщиков</b> ({day[8:10]}.{day[5:7]})\n"
            + "\n".join(issues)
            + "\n\nПроверь парсер площадки или напиши /portals.")
    n = await send_owner(http, cfg, st, text)
    if n:
        log.warning("portal quality alert: %s", "; ".join(issues)[:200])
    return n


async def _mark_removed(http, cfg, st, name, ads, pushed, dl):
    """Rows of this portal that vanished from its list get a miss counter.
    After PORTAL_MISS_LIMIT scans in a row without the ad they are marked
    removed, so they disappear from /list (no message is sent). A partial
    page read (one missing scan) must not hide a flat."""
    present = {a.key for a in ads}
    cat = st.get("listings") or {}
    now = int(time.time())
    limit = max(1, int(PORTAL_MISS_LIMIT))
    gone = 0
    for key, row in list(cat.items()):
        if not isinstance(row, dict) or row.get("removed"):
            continue
        if row.get("source") != name:
            continue
        if key in present:
            if row.get("miss"):
                row["miss"] = 0
            continue
        miss = int(row.get("miss") or 0) + 1
        if miss < limit:
            row["miss"] = miss
            continue
        row["removed"] = now
        gone += 1
    if gone:
        log.info("portal %s: %d listing(s) removed", name, gone)
    return pushed


async def _mark_source_missing(http, cfg, st, name, ads, pushed, dl,
                               covered: bool = True):
    """Mark listings of a general source as removed after they disappeared
    from its results SOURCE_MISS_LIMIT scans in a row. Missing scans are only
    counted when the source returned a complete list (covered=True)."""
    if not covered:
        return pushed
    present = {a.key for a in ads}
    cat = st.get("listings") or {}
    now = int(time.time())
    limit = int(SOURCE_MISS_LIMIT.get(name, 3))
    gone = 0
    for key, row in list(cat.items()):
        if not isinstance(row, dict) or row.get("removed"):
            continue
        if row.get("source") != name:
            continue
        if key in present:
            if row.get("miss"):
                row["miss"] = 0
            continue
        row["miss"] = int(row.get("miss") or 0) + 1
        if row["miss"] >= limit:
            row["removed"] = now
            gone += 1
    if gone:
        log.info("source %s: %d listing(s) removed", name, gone)
    return pushed


async def _check_priority_alive(http, cfg, st, pushed, dl) -> int:
    """Re-check listings in priority districts every ALIVE_PERIOD_PRIO seconds.
    A flat whose page is gone is marked removed and disappears from /list."""
    cat = st.get("listings") or {}
    now = int(time.time())
    cand: list[tuple[int, str, dict]] = []
    for key, row in cat.items():
        if not isinstance(row, dict) or row.get("removed"):
            continue
        if not _any_priority(st, cfg, row):
            continue
        last = int(row.get("alive_ts") or row.get("added") or row.get("ts") or 0)
        if last and now - last < ALIVE_PERIOD_PRIO:
            continue
        cand.append((last, key, row))
    if not cand or dl.expired():
        return pushed
    cand.sort(key=lambda t: t[0])
    gone = 0
    for last, key, row in cand[:ALIVE_CHECK_MAX]:
        if dl.expired():
            break
        res = await _url_alive(http, row, dl)
        row["alive_ts"] = now
        if res is False:
            row["removed"] = now
            row["alive_ts"] = 0
            gone += 1
    if gone:
        log.info("priority alive check: %d listing(s) removed", gone)
    return pushed


async def check_state_size(http, cfg, st) -> int:
    """Warn the owner once a day when state.json grows too big."""
    try:
        size = STATE_PATH.stat().st_size
    except OSError:
        return 0
    if size <= STATE_SIZE_WARN_BYTES:
        return 0
    mb = size / (1024 * 1024)
    n = await send_alert(
        http, cfg, st,
        (f"⚠️ <b>state.json большой: {mb:.1f} МБ.</b>\n"
         "Бот работает, но снимок состояния может сохраняться медленно. "
         "Проверь размер кэшей в state.json."),
        key="state_size", cooldown=24 * 3600)
    if n:
        log.warning("state size alert: %.1f MB", mb)
    return n
