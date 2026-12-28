"""One pass and long loop modes of the bot."""
from __future__ import annotations

import asyncio
import httpx
import os
import portals
import time

from .cycle import run_cycle
from .dedup import cleanup_old_duplicates
from .digest import maybe_send_daily, maybe_send_reminders
from .handlers import poll_updates
from .health import check_state_size
from .logs import setup_logging
from .marks import attach_mark_aliases
from .menu_actions import register_commands
from .settings import LOOP_MAX_SEC, LOOP_POLL_WAIT, REQUEST_TIMEOUT, RUN_BUDGET_SEC, load_config, log
from .state_store import load_state, save_state
from .users import _anyone_active, _has_priority_users, _users_sig


async def one_pass():
    setup_logging()
    t_start = time.time()
    log.info("run start pid=%s budget=%ss", os.getpid(), RUN_BUDGET_SEC)
    cfg = load_config()
    st = load_state()
    changed = cleanup_old_duplicates(st)
    if attach_mark_aliases(st):
        changed = 1
    if changed:
        save_state(st)
    dl = portals.Deadline(RUN_BUDGET_SEC)
    async with httpx.AsyncClient(follow_redirects=True,
                                 timeout=httpx.Timeout(REQUEST_TIMEOUT)) as http:
        await register_commands(http, cfg)
        force = await poll_updates(http, cfg, st)
        changed = portals.apply_toggles(st)
        if changed:
            log.info("portal toggles applied: %s", ", ".join(changed))
        if force or _anyone_active(st):
            await run_cycle(http, cfg, st, dl)
            try:
                await maybe_send_reminders(http, cfg, st)
            except Exception:
                log.exception("reminders failed")
        else:
            log.info("paused, skipping cycle")
    st["last_run"] = int(t_start)
    save_state(st)
    try:
        await check_state_size(http, cfg, st)
    except Exception:
        log.exception("state size check failed")
    log.info("run end in %.1fs", time.time() - t_start)


async def loop_mode():
    """Long-running mode for GitHub Actions: answers commands within seconds
    (Telegram long poll) and scans listings every poll_interval_sec in the
    background. Stops by itself before the 6h job limit so state is committed."""
    setup_logging()
    started = time.time()
    cfg = load_config()
    st = load_state()
    changed = cleanup_old_duplicates(st)
    if attach_mark_aliases(st):
        changed = 1
    if changed:
        save_state(st)
    poll_interval = max(60, int(cfg.get("poll_interval_sec", 180)))
    log.info("loop start pid=%s max=%ss poll=%ss", os.getpid(),
             LOOP_MAX_SEC, poll_interval)
    next_cycle = 0.0
    cycle_task: asyncio.Task | None = None
    rerun = False
    async with httpx.AsyncClient(follow_redirects=True,
                                 timeout=httpx.Timeout(REQUEST_TIMEOUT)) as http:
        await register_commands(http, cfg)
        while time.time() - started < LOOP_MAX_SEC:
            before = (st.get("offset"), tuple(st.get("subs") or []),
                      bool(st.get("paused")), len(st.get("listings") or {}),
                      len(st.get("hidden") or {}), _users_sig(st))
            try:
                force = await poll_updates(http, cfg, st, wait=LOOP_POLL_WAIT)
            except Exception:
                log.exception("poll failed")
                force = False
            if force:
                rerun = True
            dirty = before != (st.get("offset"), tuple(st.get("subs") or []),
                               bool(st.get("paused")), len(st.get("listings") or {}),
                               len(st.get("hidden") or {}), _users_sig(st))
            try:
                if portals.apply_toggles(st):
                    dirty = True
            except Exception:
                log.exception("toggles failed")
            if cycle_task is not None and cycle_task.done():
                try:
                    log.info("cycle done: pushed %s", cycle_task.result())
                except Exception:
                    log.exception("cycle failed")
                cycle_task = None
                delay = (min(poll_interval, 60) if _has_priority_users(st, cfg)
                         else poll_interval)
                next_cycle = time.time() + delay
                st["next_cycle_at"] = int(next_cycle)
                try:
                    await maybe_send_daily(http, cfg, st)
                except Exception:
                    log.exception("daily summary failed")
                try:
                    await maybe_send_reminders(http, cfg, st)
                except Exception:
                    log.exception("reminders failed")
                dirty = True
            now = time.time()
            if cycle_task is None and (rerun or (_anyone_active(st)
                                                 and now >= next_cycle)):
                rerun = False
                st["last_run"] = int(now)
                st["next_cycle_at"] = 0
                cycle_task = asyncio.create_task(
                    run_cycle(http, cfg, st, portals.Deadline(RUN_BUDGET_SEC)))
                dirty = True
            if dirty:
                save_state(st)
                try:
                    await check_state_size(http, cfg, st)
                except Exception:
                    log.exception("state size check failed")
        # Let a running cycle finish while the HTTP client is still open.
        if cycle_task is not None:
            try:
                await asyncio.wait_for(cycle_task, timeout=90)
            except Exception:
                log.warning("cycle cut at loop end")
    save_state(st)
    try:
        await check_state_size(http, cfg, st)
    except Exception:
        log.exception("state size check failed")
    log.info("loop end after %.0fs", time.time() - started)
