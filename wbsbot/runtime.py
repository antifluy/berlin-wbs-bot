"""Main loop, stall watchdog thread and backoff helpers."""
from __future__ import annotations

import asyncio
import json
import os
import portals
import sys
import threading
import time

import httpx

from .cycle import run_cycle
from .handlers import poll_updates
from .health import (check_portal_quality, check_state_size, prune_disabled_sources,
                     send_alert)
from .settings import (CYCLE_FAIL_ALERT_COOLDOWN, CYCLE_FAIL_ALERT_AFTER,
                       HEARTBEAT_STALE_SEC, ROOT, STATE_PATH, log)
from .state_store import last_snapshot_ts, load_state, save_state
from .telegram import send
from .util import _real_seen_count


def loop_mode() -> str:
    """Bot loop mode: 'long' (default, long polling in one process) or
    'one_pass' was removed on purpose: the bot must always keep polling."""
    return "long"


def _write_heartbeat(st: dict) -> None:
    st["heartbeat"] = int(time.time())
    try:
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, separators=(",", ":")),
                       encoding="utf-8")
        tmp.replace(STATE_PATH)
    except OSError as exc:
        log.debug("heartbeat write failed: %s", exc)


def _start_stall_watchdog(st: dict) -> bool:
    """Daemon thread: if the main loop does not refresh heartbeat in
    HEARTBEAT_STALE_SEC seconds, print a fatal error and kill the process,
    so GitHub Actions marks the run failed and the alert step fires."""
    try:
        stale = max(60, int(os.environ.get("HEARTBEAT_STALE_SEC")
                            or HEARTBEAT_STALE_SEC))
    except ValueError:
        stale = HEARTBEAT_STALE_SEC
    if stale <= 0:
        log.info("stall watchdog off")
        return False

    def watch():
        while True:
            time.sleep(10)
            hb = int(st.get("heartbeat") or 0)
            if hb and time.time() - hb > stale:
                print(f"STALL: heartbeat is stale for {int(time.time() - hb)}s "
                      f"(limit {stale}s), stopping the bot", file=sys.stderr,
                      flush=True)
                os._exit(1)

    threading.Thread(target=watch, name="stall-watchdog", daemon=True).start()
    return True


def _backoff_enabled() -> bool:
    return str(os.environ.get("BACKOFF", "1")) not in ("0", "false", "no")


def _write_alert_text(st: dict) -> str:
    failing = int(st.get("cycle_fail_count") or 0)
    last = int(st.get("last_run") or 0)
    lines = ["⚠️ <b>Бот падает при работе.</b>"]
    if failing:
        lines.append(f"Сбоев подряд: {failing}")
    if last:
        lines.append("Последний успешный цикл: "
                     + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(last)))
    lines.append("Проверь логи: Actions → flatbot.")
    return "\n".join(lines)


async def cycle_failed(http, cfg, st, exc: Exception) -> None:
    """Count a failed scan cycle; alert the owner after several failures in a
    row or when nothing succeeded for a long time. No endless loop here."""
    n = int(st.get("cycle_fail_count") or 0) + 1
    st["cycle_fail_count"] = n
    log.warning("cycle failed (%d in a row): %s", n, exc)
    now = int(time.time())
    last_ok = int(st.get("last_run") or 0)
    stuck = last_ok and now - last_ok >= CYCLE_FAIL_ALERT_AFTER
    if n >= CYCLE_FAIL_ALERT_AFTER or stuck:
        await send_alert(http, cfg, st, _write_alert_text(st), key="cycle_fail",
                         cooldown=CYCLE_FAIL_ALERT_COOLDOWN)


async def _flush_outbox(http, cfg, st) -> None:
    out = st.get("outbox") or []
    if not out:
        return
    left = []
    for item in out:
        if await send(http, cfg, item["cid"], item["text"]):
            continue
        item["tries"] = int(item.get("tries") or 0) + 1
        if item["tries"] < 3:
            left.append(item)
    st["outbox"] = left


def _should_snapshot(st: dict) -> bool:
    """True when the last successful state.json commit is stale."""
    last = last_snapshot_ts()
    if not last:
        return False
    return int(time.time()) - last >= 900


async def run_bot() -> None:
    cfg = load_state_cfg()
    st = load_state()
    applied = portals.apply_toggles(st.get("portal_toggles"))
    if applied:
        log.info("portal toggles applied: %s", applied)
        save_state(st)
    if not load_state_cfg().get("sources", {}).get("wggesucht"):
        pass
    from .settings import load_config
    cfg = load_config()
    prune_disabled_sources(st, cfg)
    save_state(st)
    _write_heartbeat(st)
    _start_stall_watchdog(st)
    poll_wait = max(10, min(50, int(cfg.get("poll_interval_sec") or 60)))
    next_cycle = 0.0
    last_snapshot_try = 0.0
    await _flush_outbox(http_global(), cfg, st) if False else asyncio.sleep(0)
    async with httpx.AsyncClient(follow_redirects=True,
                                 timeout=httpx.Timeout(40)) as http:
        await _flush_outbox(http, cfg, st)
        while True:
            now = time.time()
            if now >= next_cycle:
                st["next_cycle_at"] = int(now)
                try:
                    _dl = portals.Deadline(int(cfg.get("cycle_budget_sec") or 90))
                    count = await run_cycle(http, cfg, st, _dl)
                    st["cycle_fail_count"] = 0
                    st["last_run"] = int(time.time())
                    log.info("cycle done: %s ads", count)
                except Exception as exc:
                    await cycle_failed(http, cfg, st, exc)
                _write_heartbeat(st)
                try:
                    save_state(st)
                    last_snapshot_try = time.time()
                except Exception:
                    log.exception("save_state failed")
                try:
                    await check_state_size(http, cfg, st)
                    await check_portal_quality(http, cfg, st)
                    await send_alert(
                        http, cfg, st,
                        f"Бот жив. В базе: {_real_seen_count(st)} обявлений.",
                        key="start", cooldown=6 * 3600)
                except Exception:
                    log.exception("post-cycle checks failed")
                await _flush_outbox(http, cfg, st)
                _write_heartbeat(st)
                await asyncio.sleep(3)
                next_cycle = time.time() + max(30, int(cfg.get("poll_interval_sec") or 60))
            elif _should_snapshot(st) and time.time() - last_snapshot_try >= 300:
                # A cycle has not run for a while (long sleep between scans):
                # save state so the snapshot step gets a fresh state.json.
                _write_heartbeat(st)
                try:
                    save_state(st)
                    last_snapshot_try = time.time()
                except Exception:
                    log.exception("save_state failed")
            try:
                force = await poll_updates(http, cfg, st,
                                           wait=min(poll_wait,
                                                    max(1, int(next_cycle - time.time()))))
                if force:
                    next_cycle = 0.0
            except Exception:
                log.exception("poll_updates failed")
            _write_heartbeat(st)


def load_state_cfg() -> dict:
    from .settings import load_config
    return load_config()


def http_global():
    return None
