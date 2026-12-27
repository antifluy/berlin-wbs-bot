#!/usr/bin/env python3
"""Silence watchdog: alerts subscribers in Telegram when the bot is offline
(longer than 2 hours without a run), with a 6-hour cooldown.

Alive = a flatbot workflow run is in progress/queued OR the last run in
state.json is fresh. The GitHub API check avoids false alarms while a job is
running and has not committed its state yet.

Subscriber data and watchdog.json (alert cooldown) live in STATE_DIR (the
private state repo in Actions), so a run never changes the public repo.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("STATE_DIR") or ROOT)
STATE_PATH = STATE_DIR / "state.json"
ALERT_PATH = STATE_DIR / "watchdog.json"

REPO = os.environ.get("GITHUB_REPOSITORY") or "antifluy/berlin-wbs-bot"
RUNS_URL = f"https://api.github.com/repos/{REPO}/actions/workflows/flatbot.yml/runs"
SILENCE_SEC = 2 * 3600
STATE_STALE_SEC = 30 * 60
COOLDOWN_SEC = 6 * 3600

# Hide bot tokens and long numeric IDs in whatever the watchdog prints.
_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{25,}")
_LONG_ID_RE = re.compile(r"(?<!\d)\d{8,}(?!\d)")


def mask_sensitive(text) -> str:
    text = _TOKEN_RE.sub("<token>", str(text))
    return _LONG_ID_RE.sub("<id>", text)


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


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def bot_alive(now: float, st: dict, http: httpx.Client) -> bool:
    last_run = int(st.get("last_run") or 0)
    if last_run and now - last_run <= SILENCE_SEC:
        return True
    try:
        headers = {"Accept": "application/vnd.github+json"}
        gh_token = (os.environ.get("GITHUB_TOKEN") or "").strip()
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"
        r = http.get(RUNS_URL, params={"per_page": 5},
                     headers=headers, timeout=15)
        if r.status_code == 200:
            runs = r.json().get("workflow_runs") or []
            for run in runs:
                if run.get("status") in ("in_progress", "queued", "waiting",
                                         "pending", "requested"):
                    return True
            if runs:
                # A run started recently may be starting up.
                import datetime as _dt
                ts = runs[0].get("run_started_at") or runs[0].get("created_at")
                if ts:
                    started = _dt.datetime.strptime(
                        ts, "%Y-%m-%dT%H:%M:%SZ").replace(
                            tzinfo=_dt.timezone.utc).timestamp()
                    if now - started <= SILENCE_SEC:
                        return True
            return False
    except Exception as exc:
        print("runs API failed:", mask_sensitive(str(exc))[:120], file=sys.stderr)
    return False


def main() -> int:
    now = time.time()
    st = load_json(STATE_PATH, {})
    alert = load_json(ALERT_PATH, {})
    if not isinstance(st, dict):
        st = {}
    last_alert = int((alert or {}).get("last_alert") or 0)
    if now - last_alert < COOLDOWN_SEC:
        print("watchdog: cooldown active")
        return 0
    with httpx.Client(follow_redirects=True) as http:
        if all_paused(st):
            print("watchdog: all subscribers paused")
            return 0
        if bot_alive(now, st, http):
            print("watchdog: bot alive")
            return 0
        token = (os.environ.get("BOT_TOKEN") or "").strip()
        subs = [int(c) for c in (st.get("subs") or [])]
        if not token or not subs:
            print("watchdog: no token or no subscribers")
            return 0
        age = state_commit_age(now)
        if age is not None and age > STATE_STALE_SEC:
            mins = int(age // 60)
            text = (f"⚠️ <b>state.json не обновлялся {mins} мин.</b>\n"
                    "Бот работает, но состояние не сохраняется — проверь GitHub Actions → flatbot "
                    "(шаг state snapshot и push).")
        else:
            text = ("⚠️ <b>Бот молчит больше 2 часов.</b>\n"
                    "Проверь GitHub Actions → flatbot: запуск не идёт или падает.")
        sent = 0
        for chat_id in subs:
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
        if sent:
            ALERT_PATH.write_text(
                json.dumps({"last_alert": int(now)}, ensure_ascii=False),
                encoding="utf-8")
            print(f"watchdog: alert sent to {sent} chat(s)")
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
