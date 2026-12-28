#!/usr/bin/env python3
"""Silence watchdog: alerts when the bot is offline, hung or does not save state.

Checks:
- offline: no flatbot run is active and last_run in state.json is older than 2h;
- hung: a run is active (in_progress/queued), but no scan cycle happened for
  more than 1h — the run is cancelled and a fresh one is dispatched;
- stale state: state.json in the private state repo was not committed for
  more than 30 minutes (snapshot step or push is broken).

Technical alerts go to the owner only; "Бот молчит" goes to all subscribers.
A 6-hour cooldown between alerts is stored in watchdog.json (private state).
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from wbsbot.logs import mask_sensitive

ROOT = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("STATE_DIR") or ROOT)
STATE_PATH = STATE_DIR / "state.json"
ALERT_PATH = STATE_DIR / "watchdog.json"

REPO = os.environ.get("GITHUB_REPOSITORY") or "antifluy/berlin-wbs-bot"
REPO_API = f"https://api.github.com/repos/{REPO}"
RUNS_URL = f"{REPO_API}/actions/workflows/flatbot.yml/runs"
SILENCE_SEC = 2 * 3600
STALE_CYCLE_SEC = 60 * 60
STATE_STALE_SEC = 30 * 60
COOLDOWN_SEC = 6 * 3600
RESTART_COOLDOWN_SEC = 30 * 60
ACTIVE_STATUSES = ("in_progress", "queued", "waiting", "pending", "requested")

# httpx logs every request URL at INFO, including the Telegram bot token.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


def state_commit_age(now: float) -> float | None:
    """Age in seconds of the last commit that touched state.json."""
    try:
        cwd = STATE_DIR if (STATE_DIR / ".git").exists() else ROOT
        out = subprocess.run(
            ["git", "log", "-1", "--format=%ct", "--", "state.json"],
            cwd=str(cwd), capture_output=True, text=True, timeout=15)
        ts = int((out.stdout or "").strip() or 0)
        if ts <= 0:
            return None
        return max(0.0, now - ts)
    except Exception:
        return None


def all_paused(st: dict) -> bool:
    subs = [str(c) for c in (st.get("subs") or [])]
    if not subs:
        return True
    users = st.get("users") or {}
    for cid in subs:
        u = users.get(cid) if isinstance(users, dict) else None
        if isinstance(u, dict) and "paused" in u:
            if not u.get("paused"):
                return False
        elif not st.get("paused"):
            return False
    return True


def owner_chats(st: dict) -> list[int]:
    """Owner chats for technical alerts; first subscriber if owner is unknown."""
    subs = []
    for c in st.get("subs") or []:
        try:
            subs.append(int(c))
        except (TypeError, ValueError):
            continue
    owner = st.get("owner_id")
    oid = None
    if owner not in (None, ""):
        try:
            oid = int(owner)
        except (TypeError, ValueError):
            oid = None
    if oid is None and subs:
        oid = subs[0]
    return [oid] if oid is not None else subs


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _parse_ts(value) -> float:
    if not value:
        return 0.0
    try:
        return _dt.datetime.strptime(
            str(value), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=_dt.timezone.utc).timestamp()
    except ValueError:
        return 0.0


def bot_state(now: float, st: dict, http: httpx.Client) -> dict:
    """What the watchdog can tell about the bot now.

    Returns {"alive": bool, "reason": fresh|active|recent|hung|offline,
    "run_id": int|None, "cycle_age": int|None}.
    """
    last_run = int(st.get("last_run") or 0)
    if last_run and now - last_run <= SILENCE_SEC:
        return {"alive": True, "reason": "fresh", "run_id": None, "cycle_age": None}
    offline = {"alive": False, "reason": "offline", "run_id": None, "cycle_age": None}
    try:
        headers = {"Accept": "application/vnd.github+json"}
        gh_token = (os.environ.get("GITHUB_TOKEN") or "").strip()
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"
        r = http.get(RUNS_URL, params={"per_page": 5},
                     headers=headers, timeout=15)
        if r.status_code == 200:
            runs = (r.json() or {}).get("workflow_runs") or []
            for run in runs:
                if run.get("status") in ACTIVE_STATUSES:
                    run_id = run.get("id")
                    started = _parse_ts(run.get("run_started_at")
                                        or run.get("created_at"))
                    base = max(float(last_run), started)
                    age = int(now - base) if base else None
                    if age is not None and age > STALE_CYCLE_SEC:
                        return {"alive": False, "reason": "hung",
                                "run_id": run_id, "cycle_age": age}
                    return {"alive": True, "reason": "active",
                            "run_id": run_id, "cycle_age": age}
            if runs:
                # A run started recently may be starting up.
                started = _parse_ts(runs[0].get("run_started_at")
                                    or runs[0].get("created_at"))
                if started and now - started <= SILENCE_SEC:
                    return {"alive": True, "reason": "recent",
                            "run_id": None, "cycle_age": None}
            return offline
    except Exception as exc:
        print("runs API failed:", mask_sensitive(str(exc))[:120], file=sys.stderr)
    return offline


def bot_alive(now: float, st: dict, http: httpx.Client) -> bool:
    return bool(bot_state(now, st, http)["alive"])


def restart_hung(http: httpx.Client, run_id) -> bool:
    """Cancel the hung flatbot run and start a fresh one. Needs GITHUB_TOKEN."""
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if not token:
        print("watchdog: no GITHUB_TOKEN, cannot restart", file=sys.stderr)
        return False
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "application/vnd.github+json"}
    ok = True
    if run_id:
        try:
            r = http.post(f"{REPO_API}/actions/runs/{run_id}/cancel",
                          headers=headers, timeout=20)
            print(f"watchdog: cancel run {run_id}: HTTP {r.status_code}")
            if r.status_code not in (200, 202, 204, 409):
                ok = False
        except Exception as exc:
            print("watchdog: cancel failed:", type(exc).__name__, file=sys.stderr)
            ok = False
    try:
        r = http.post(f"{REPO_API}/actions/workflows/flatbot.yml/dispatches",
                      headers=headers, json={"ref": "main"}, timeout=20)
        print(f"watchdog: dispatch flatbot: HTTP {r.status_code}")
        if r.status_code not in (201, 204):
            ok = False
    except Exception as exc:
        print("watchdog: dispatch failed:", type(exc).__name__, file=sys.stderr)
        ok = False
    return ok


def main() -> int:
    now = time.time()
    st = load_json(STATE_PATH, {})
    alert = load_json(ALERT_PATH, {})
    if not isinstance(st, dict):
        st = {}
    if not isinstance(alert, dict):
        alert = {}
    last_alert = int(alert.get("last_alert") or 0)
    last_restart = int(alert.get("last_restart") or 0)
    if now - last_alert < COOLDOWN_SEC:
        print("watchdog: cooldown active")
        return 0
    with httpx.Client(follow_redirects=True) as http:
        if all_paused(st):
            print("watchdog: all subscribers paused")
            return 0
        info = bot_state(now, st, http)
        if info["alive"]:
            print("watchdog: bot alive")
            return 0
        token = (os.environ.get("BOT_TOKEN") or "").strip()
        all_subs = []
        for c in st.get("subs") or []:
            try:
                all_subs.append(int(c))
            except (TypeError, ValueError):
                continue
        if not token or not all_subs:
            print("watchdog: no token or no subscribers")
            return 0
        age = state_commit_age(now)
        technical = False
        restarted = False
        if info["reason"] == "hung":
            technical = True
            mins = max(1, int((info.get("cycle_age") or 0) // 60))
            if age is not None and age > STATE_STALE_SEC:
                text = (f"⚠️ <b>Бот работает, но state.json не сохраняется "
                        f"{int(age // 60)} мин.</b>\n"
                        "Проверь GitHub Actions → flatbot (шаг state snapshot и push).")
            else:
                if now - last_restart >= RESTART_COOLDOWN_SEC:
                    restarted = restart_hung(http, info.get("run_id"))
                if restarted:
                    text = (f"⚠️ <b>Бот завис: проверок не было {mins} мин, "
                            "хотя запуск идёт.</b>\nЗапуск отменён, бот перезапущен.")
                else:
                    text = (f"⚠️ <b>Бот завис: проверок не было {mins} мин.</b>\n"
                            "Проверь GitHub Actions → flatbot и перезапусти workflow.")
        else:
            # Offline: no active run and last_run is old. Subscribers get the
            # simple silence alert; technical details stay with the owner.
            text = ("⚠️ <b>Бот молчит больше 2 часов.</b>\n"
                    "Проверь GitHub Actions → flatbot: запуск не идёт или падает.")
        targets = owner_chats(st) if technical else all_subs
        sent = 0
        for chat_id in targets:
            try:
                r = http.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                          "disable_web_page_preview": True},
                    timeout=20)
                if r.status_code == 200 and (r.json() or {}).get("ok"):
                    sent += 1
                else:
                    print(f"watchdog: send failed: HTTP {r.status_code}: "
                          f"{mask_sensitive(r.text[:200])[:120]}",
                          file=sys.stderr)
            except Exception as exc:
                print(f"watchdog: send error: {type(exc).__name__}",
                      file=sys.stderr)
            time.sleep(0.4)
        if sent or restarted:
            if sent:
                alert["last_alert"] = int(now)
            if restarted:
                alert["last_restart"] = int(now)
            ALERT_PATH.write_text(
                json.dumps(alert, ensure_ascii=False), encoding="utf-8")
        if sent:
            print(f"watchdog: alert sent to {sent} chat(s)")
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
