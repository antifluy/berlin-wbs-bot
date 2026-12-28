#!/usr/bin/env python3
"""Silence watchdog: alerts when the bot is offline, hung, failing or does
not save state.

Checks:
- broken state: state.json is missing, not JSON, empty or lost subscribers;
- failing: 3+ failed flatbot runs in the last 30 minutes;
- hung: no scan cycle for more than 1h although a run is active — the run is
  cancelled and a fresh one is dispatched (unless state.json is not saved);
- offline: no flatbot run is active and last_run in state.json is older than 2h;
- stale state: state.json in the private state repo was not committed for more
  than 30 minutes (snapshot step or push is broken).

Technical alerts go to the owner only (state/config owner or env
OWNER_ID/OWNER_IDS); "Бот молчит" goes to all subscribers. Cooldowns are per
alert kind and stored in watchdog.json (private state).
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
FAIL_WINDOW_SEC = 30 * 60
COOLDOWN_SEC = 6 * 3600
RESTART_COOLDOWN_SEC = 30 * 60
ACTIVE_STATUSES = ("in_progress", "queued", "waiting", "pending", "requested")
FAILED = ("failure", "timed_out", "startup_failure")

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


def _env_owners() -> list[int]:
    out: list[int] = []
    for name in ("OWNER_ID", "OWNER_IDS"):
        raw = (os.environ.get(name) or "").replace(";", ",")
        for part in raw.split(","):
            part = part.strip()
            try:
                cid = int(part)
            except ValueError:
                continue
            if cid not in out:
                out.append(cid)
    return out


def owner_chats(st: dict) -> list[int]:
    """Owner chats for technical alerts: env OWNER_ID/OWNER_IDS, then
    owner_id from state, then the first subscriber."""
    env = _env_owners()
    if env:
        return env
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


def read_state() -> tuple[dict, str]:
    """Return (state, problem). problem is "" when the state looks usable."""
    try:
        raw = STATE_PATH.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return {}, "state.json не найден"
    except OSError as exc:
        return {}, f"state.json не читается ({type(exc).__name__})"
    try:
        st = json.loads(raw)
    except ValueError:
        return {}, "state.json повреждён (не JSON)"
    if not isinstance(st, dict):
        return {}, "state.json повреждён (не объект)"
    if not (st.get("subs") or st.get("users") or st.get("owner_id")):
        return {}, "state.json пустой (нет подписчиков и владельца)"
    return st, ""


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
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


def _result(alive: bool, reason: str, run_id=None, cycle_age=None,
            failures: int = 0) -> dict:
    return {"alive": alive, "reason": reason, "run_id": run_id,
            "cycle_age": cycle_age, "failures": failures}


def bot_state(now: float, st: dict, http: httpx.Client) -> dict:
    """What the watchdog can tell about the bot now.

    Returns {"alive": bool, "reason": fresh|active|recent|hung|failing|
    offline, "run_id": int|None, "cycle_age": int|None, "failures": int}.
    """
    last_run = int(st.get("last_run") or 0)
    if last_run and now - last_run <= SILENCE_SEC:
        return _result(True, "fresh")
    try:
        headers = {"Accept": "application/vnd.github+json"}
        gh_token = (os.environ.get("GITHUB_TOKEN") or "").strip()
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"
        r = http.get(RUNS_URL, params={"per_page": 15},
                     headers=headers, timeout=15)
        if r.status_code != 200:
            print(f"runs API HTTP {r.status_code}", file=sys.stderr)
            return _result(False, "offline")
        runs = (r.json() or {}).get("workflow_runs") or []
        failures = 0
        window_start = now - FAIL_WINDOW_SEC
        for run in runs:
            if run.get("status") != "completed":
                continue
            if run.get("conclusion") not in FAILED:
                continue
            when = _parse_ts(run.get("updated_at") or run.get("run_started_at")
                             or run.get("created_at"))
            if when >= window_start:
                failures += 1
        if failures >= 3:
            return _result(False, "failing", failures=failures)
        active = [run for run in runs
                  if run.get("status") in ACTIVE_STATUSES]
        if active:
            # Prefer a run that is really executing over queued/pending ones.
            active.sort(key=lambda run: 0
                        if run.get("status") == "in_progress" else 1)
            run = active[0]
            run_id = run.get("id")
            started = _parse_ts(run.get("run_started_at")
                                or run.get("created_at"))
            base = max(float(last_run), started)
            age = int(now - base) if base else None
            if age is not None and age > STALE_CYCLE_SEC:
                return _result(False, "hung", run_id=run_id, cycle_age=age,
                               failures=failures)
            return _result(True, "active", run_id=run_id, cycle_age=age,
                           failures=failures)
        if runs:
            # A run started recently may still be starting up.
            started = 0.0
            for run in runs:
                started = max(started, _parse_ts(run.get("run_started_at")
                                                 or run.get("created_at")))
            if started and now - started <= SILENCE_SEC:
                return _result(True, "recent", failures=failures)
        return _result(False, "offline", failures=failures)
    except Exception as exc:
        print("runs API failed:", mask_sensitive(str(exc))[:120],
              file=sys.stderr)
    return _result(False, "offline")


def bot_alive(now: float, st: dict, http: httpx.Client) -> bool:
    return bool(bot_state(now, st, http)["alive"])


def restart_bot(http: httpx.Client, run_id=None) -> bool:
    """Cancel the given run (if any) and start a fresh flatbot run.
    Needs GITHUB_TOKEN."""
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
            print("watchdog: cancel failed:", type(exc).__name__,
                  file=sys.stderr)
            ok = False
    try:
        r = http.post(f"{REPO_API}/actions/workflows/flatbot.yml/dispatches",
                      headers=headers, json={"ref": "main"}, timeout=20)
        print(f"watchdog: dispatch flatbot: HTTP {r.status_code}")
        if r.status_code not in (201, 204):
            ok = False
    except Exception as exc:
        print("watchdog: dispatch failed:", type(exc).__name__,
              file=sys.stderr)
        ok = False
    return ok


def _restart_once(http: httpx.Client, run_id, alert: dict, now: float) -> bool:
    """Restart the bot at most once per RESTART_COOLDOWN_SEC. On success
    alert["last_restart"] is updated (caller saves the alert file)."""
    if now - int(alert.get("last_restart") or 0) < RESTART_COOLDOWN_SEC:
        print("watchdog: restart cooldown active")
        return False
    if not restart_bot(http, run_id=run_id):
        return False
    alert["last_restart"] = int(now)
    return True


def _alert_due(alert: dict, kind: str, now: float,
               cooldown: float = COOLDOWN_SEC) -> bool:
    kinds = alert.get("kinds")
    if isinstance(kinds, dict):
        ts = kinds.get(kind)
        if ts is None and not kinds:
            ts = alert.get("last_alert")
    else:
        ts = alert.get("last_alert")
    return now - int(ts or 0) >= cooldown


def _record_alert(alert: dict, kind: str, now: float) -> None:
    kinds = alert.get("kinds")
    if not isinstance(kinds, dict):
        kinds = {}
    kinds[kind] = int(now)
    alert["kinds"] = kinds


def _save_alert(alert: dict) -> None:
    try:
        ALERT_PATH.write_text(json.dumps(alert, ensure_ascii=False),
                              encoding="utf-8")
    except OSError as exc:
        print("watchdog: cannot save alert file:", exc, file=sys.stderr)


def _send_all(http: httpx.Client, token: str, targets: list[int],
              text: str) -> int:
    sent = 0
    for chat_id in targets:
        try:
            r = http.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text,
                      "parse_mode": "HTML",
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
    return sent


def _deliver(http, token: str, alert: dict, kind: str, targets: list[int],
             text: str, now: float, saved: list) -> tuple[int, bool]:
    """Send one alert kind if its cooldown has passed. Returns (sent, failed)
    where failed means a send was due but no message got through."""
    if not token:
        print("watchdog: no BOT_TOKEN, alert skipped")
        return 0, False
    if not targets:
        print(f"watchdog: alert '{kind}' has no recipients")
        return 0, False
    if not _alert_due(alert, kind, now):
        print(f"watchdog: alert '{kind}' in cooldown")
        return 0, False
    sent = _send_all(http, token, targets, text)
    if sent:
        _record_alert(alert, kind, now)
        saved[0] = True
        print(f"watchdog: alert '{kind}' sent to {sent} chat(s)")
    return sent, not sent


def main() -> int:
    now = time.time()
    st, problem = read_state()
    alert = load_json(ALERT_PATH, {})
    if not isinstance(alert, dict):
        alert = {}
    token = (os.environ.get("BOT_TOKEN") or "").strip()
    subs: list[int] = []
    for c in st.get("subs") or []:
        try:
            subs.append(int(c))
        except (TypeError, ValueError):
            continue
    owners = owner_chats(st)
    saved = [False]
    failed = False
    restarted_before = alert.get("last_restart")
    with httpx.Client(follow_redirects=True) as http:
        if problem:
            text = ("⚠️ <b>state.json повреждён или пуст.</b>\n"
                    f"{problem}. Бот не может работать с таким state.\n"
                    "Проверь state-репозиторий (state.json и state.backup.json) "
                    "и последний коммит flatbot.")
            sent, bad = _deliver(http, token, alert, "state", owners,
                                 text, now, saved)
            if bad:
                failed = True
            if saved[0]:
                _save_alert(alert)
            print(f"watchdog: state problem: {problem}; alert sent={sent}")
            return 1 if failed else 0
        if all_paused(st):
            print("watchdog: all subscribers paused")
            return 0
        info = bot_state(now, st, http)
        age = state_commit_age(now)
        stale = age is not None and age > STATE_STALE_SEC
        reason = info["reason"]
        if info["alive"]:
            if stale:
                mins = max(1, int(age // 60))
                text = (f"⚠️ <b>Бот работает, но state.json не сохраняется "
                        f"{mins} мин.</b>\n"
                        "Проверь GitHub Actions → flatbot (шаг state snapshot "
                        "и push).")
                _, bad = _deliver(http, token, alert, "state", owners, text,
                                  now, saved)
                if bad:
                    failed = True
            print("watchdog: bot alive")
        elif reason == "hung":
            mins = max(1, int((info.get("cycle_age") or 0) // 60))
            if stale:
                smins = max(1, int(age // 60))
                text = (f"⚠️ <b>Бот завис: проверок не было {mins} мин, "
                        f"state.json не сохраняется {smins} мин.</b>\n"
                        "Перезапуск не делаю, пока state не начнёт сохраняться. "
                        "Проверь GitHub Actions → flatbot.")
                _, bad = _deliver(http, token, alert, "hung", owners, text,
                                  now, saved)
                if bad:
                    failed = True
            else:
                restarted = _restart_once(http, info.get("run_id"), alert,
                                          now)
                if restarted:
                    text = (f"⚠️ <b>Бот завис: проверок не было {mins} мин, "
                            "хотя запуск идёт.</b>\n"
                            "Запуск отменён, бот перезапущен.")
                else:
                    text = (f"⚠️ <b>Бот завис: проверок не было {mins} мин.</b>\n"
                            "Перезапустить не удалось. Проверь GitHub Actions "
                            "→ flatbot и перезапусти workflow вручную.")
                _, bad = _deliver(http, token, alert, "hung", owners, text,
                                  now, saved)
                if bad:
                    failed = True
        elif reason == "failing":
            n = int(info.get("failures") or 0)
            text = (f"⚠️ <b>Запуски flatbot падают подряд: {n} за 30 мин.</b>\n"
                    "Проверь Actions → flatbot: последний упавший запуск "
                    "и его лог.")
            _, bad = _deliver(http, token, alert, "failing", owners, text,
                              now, saved)
            if bad:
                failed = True
        else:
            restarted = _restart_once(http, None, alert, now)
            if restarted:
                text = ("⚠️ <b>Бот не работал больше 2 часов.</b>\n"
                        "Запуск flatbot был остановлен или отсутствовал — "
                        "запущен заново.")
                _, bad = _deliver(http, token, alert, "offline", owners,
                                  text, now, saved)
                if bad:
                    failed = True
            else:
                text = ("⚠️ <b>Бот молчит больше 2 часов.</b>\n"
                        "Мы уже разбираемся; как только всё заработает, "
                        "квартиры снова начнут приходить.")
                _, bad = _deliver(http, token, alert, "offline", subs,
                                  text, now, saved)
                if bad:
                    failed = True
        if saved[0] or alert.get("last_restart") != restarted_before:
            _save_alert(alert)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
