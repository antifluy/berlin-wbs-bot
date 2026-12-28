"""Smoke check before the bot starts: config, portals.json and state.json.

Run as `python -m wbsbot.smoke` in the flatbot workflow step before the bot
loop starts. Exits non-zero on broken config or broken portals.json, so a bad
commit or bad runtime copy fails fast with an alert instead of after hours.
"""
from __future__ import annotations

import sys

import portals

from .state_store import load_state
from .settings import load_config


def run_smoke() -> list[str]:
    """Raise on broken code or config; return problems of portals.json."""
    load_config()
    problems = portals.config_problems()
    load_state()
    return problems


def main() -> int:
    problems = run_smoke()
    if problems:
        print("smoke failed: portals.json problems:", file=sys.stderr)
        for item in problems:
            print("  " + item, file=sys.stderr)
        return 1
    print("smoke ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
