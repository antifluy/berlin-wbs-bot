"""Command line entry point: python flatbot.py [--loop|--alert TEXT|--probe ...]."""
from __future__ import annotations

import asyncio
import html
import sys

import httpx
import portals

from .health import send_alert
from .logs import setup_logging
from .runtime import loop_mode, one_pass
from .settings import REQUEST_TIMEOUT, load_config
from .state_store import load_state, save_state


def main():
    setup_logging()
    args = sys.argv[1:]
    try:
        if "--discover-all" in args:
            asyncio.run(portals.discover_all())
        elif "--discover" in args:
            i = args.index("--discover")
            asyncio.run(portals.discover(args[i + 1] if i + 1 < len(args) else ""))
        elif "--probe-all" in args:
            asyncio.run(portals.probe_all())
        elif "--probe" in args:
            i = args.index("--probe")
            asyncio.run(portals.probe(args[i + 1] if i + 1 < len(args) else ""))
        elif "--loop" in args:
            asyncio.run(loop_mode())
        elif "--alert" in args:
            i = args.index("--alert")
            text = args[i + 1] if i + 1 < len(args) else "flatbot: ошибка задания"

            async def _alert():
                cfg = load_config()
                st = load_state()
                async with httpx.AsyncClient(
                        follow_redirects=True,
                        timeout=httpx.Timeout(REQUEST_TIMEOUT)) as http:
                    n = await send_alert(http, cfg, st, html.escape(text),
                                         key="job", cooldown=0, force=True)
                save_state(st)
                print("alert sent to", n, "chat(s)")

            asyncio.run(_alert())
        else:
            asyncio.run(one_pass())
    except KeyboardInterrupt:
        pass
