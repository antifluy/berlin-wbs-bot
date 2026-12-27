"""Config-driven scraper for Berlin landlord portals.

The code is split into small modules:
  store  - portals.json load/save, portal list, toggles, Deadline
  text   - shared parsing helpers (price, street, district, WBS, hrefs)
  page   - page parsing: cards, embedded JSON, listing objects
  fetch  - fetch one portal: render fallback, detail prices, retries
  api    - autodiscover, discover, discover_all, fetch, probe, probe_all, doctor
Everything public is re-exported here, so `import portals; portals.fetch(...)`
keeps working.
"""
from __future__ import annotations

from .store import *  # noqa: F401,F403
from .text import *  # noqa: F401,F403
from .page import *  # noqa: F401,F403
from .fetch import *  # noqa: F401,F403
from .api import *  # noqa: F401,F403
from .text import _district, _wbs_from_text  # noqa: F401  (used by wbsbot.state_store)

if __name__ == "__main__":
    import asyncio
    import sys

    mode = sys.argv[1] if len(sys.argv) > 1 else "probe-all"
    target = sys.argv[2] if len(sys.argv) > 2 else ""
    if mode == "doctor":
        asyncio.run(doctor())
    elif mode == "probe" and target:
        asyncio.run(probe(target))
    else:
        asyncio.run(probe_all())
