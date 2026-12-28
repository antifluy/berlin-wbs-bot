"""Smoke check before the bot starts: config, portals.json, state.json and
Telegram access.

Run as `python -m wbsbot.smoke` in the flatbot workflow step before the bot
loop starts. Exits non-zero on broken config, broken portals.json, unreadable
state or a bad Telegram token, so a bad commit fails fast with an alert.
A network error of the Telegram check is not fatal: the bot can start when
the API is only briefly unreachable.
"""
from __future__ import annotations

import asyncio
import sys

import httpx
import portals

from .state_store import load_state, state_problems
from .settings import load_config

TELEGRAM_API = "https://api.telegram.org"

TELEGRAM_TIMEOUT = 20


async def telegram_problems(http, cfg: dict) -> list[str]:
    """Check the bot token (getMe) and that no webhook blocks getUpdates."""
    token = str(cfg.get("bot_token") or "")
    base = f"{TELEGRAM_API}/bot{token}"
    try:
        r = await http.get(base + "/getMe")
    except Exception as exc:
        print("smoke: Telegram check skipped (%s)" % type(exc).__name__,
              file=sys.stderr)
        return []
    if r.status_code in (401, 404):
        return [f"Telegram token is invalid (getMe HTTP {r.status_code})"]
    if r.status_code != 200:
        print(f"smoke: Telegram getMe HTTP {r.status_code}, skipped",
              file=sys.stderr)
        return []
    try:
        data = r.json() or {}
    except ValueError:
        return ["Telegram getMe returned no JSON"]
    if not data.get("ok"):
        return ["Telegram getMe failed: "
                + str(data.get("description") or "")[:120]]
    try:
        w = await http.get(base + "/getWebhookInfo")
    except Exception as exc:
        print("smoke: webhook check skipped (%s)" % type(exc).__name__,
              file=sys.stderr)
        return []
    if w.status_code == 200:
        try:
            info = (w.json() or {}).get("result") or {}
        except ValueError:
            info = {}
        if str(info.get("url") or ""):
            return ["Telegram webhook is set: getUpdates (bot commands) "
                    "will not work"]
    return []


def check_telegram(cfg: dict) -> list[str]:
    """Run telegram_problems() with a fresh client."""
    async def run() -> list[str]:
        async with httpx.AsyncClient(follow_redirects=True,
                                     timeout=TELEGRAM_TIMEOUT) as http:
            return await telegram_problems(http, cfg)
    return asyncio.run(run())


def run_smoke() -> list[str]:
    """Raise on broken code or config; return all problems found."""
    load_config()
    problems = portals.config_problems()
    problems += state_problems()
    load_state()
    return problems


def main() -> int:
    problems = run_smoke()
    cfg = load_config()
    problems += check_telegram(cfg)
    if problems:
        print("smoke failed:", file=sys.stderr)
        for item in problems:
            print("  " + item, file=sys.stderr)
        return 1
    print("smoke ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
