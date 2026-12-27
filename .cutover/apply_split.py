"""Build the wbsbot/ and portals/ packages and split tests from the old files.

Runs inside the repository root. Reads the current flatbot.py, portals.py and
tests/test_flatbot.py, writes the small modules, updates README.md and removes
the old monoliths. Run tests afterwards.
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path.cwd()

def run(script):
    subprocess.check_call([sys.executable, str(ROOT / ".cutover" / script)])

# keep the original sources for split_tests.py (path map) and testing
for name, tmp in (("flatbot.py", "/tmp/flatbot_orig.py"),
                  ("portals.py", "/tmp/portals_orig.py"),
                  ("tests/test_flatbot.py", "/tmp/tests_orig.py")):
    shutil.copyfile(ROOT / name, tmp)

# 1. flatbot -> wbsbot package
run("run_split_flatbot.py")
(ROOT / "wbsbot/__init__.py").write_text('''"""Berlin rental bot package.

Small modules, one area each. `flatbot.py` is only the entry point and calls
`wbsbot.cli.main()`. Tests live in `tests/test_*.py`.
"""
''', encoding="utf-8")
(ROOT / "wbsbot/sources/__init__.py").write_text('''"""Listing sources. FETCHERS maps a source name to its fetch coroutine."""
from .ka import kleinanzeigen
from .misc import immowelt, immoscout, ohne_makler, wggesucht
from .ibw import FETCHERS

__all__ = ["FETCHERS", "immoscout", "immowelt", "kleinanzeigen",
           "ohne_makler", "wggesucht"]
''', encoding="utf-8")

orig = Path("/tmp/flatbot_orig.py").read_text(encoding="utf-8")
lines = orig.splitlines(keepends=True)
start = next(i for i, l in enumerate(lines)
             if l.startswith('if __name__ == "__main__":'))
body = "".join(lines[start + 1:])
cli = '''"""Command line entry point: python flatbot.py [--loop|--alert TEXT|--probe ...]."""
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
''' + body
(ROOT / "wbsbot/cli.py").write_text(cli, encoding="utf-8")
(ROOT / "flatbot.py").write_text('''#!/usr/bin/env python3
"""Berlin rental bot entry point.

The bot code lives in the `wbsbot` package (small modules, one area each).
This file only calls `wbsbot.cli.main()`, so workflows, probes and tests keep
working with `python flatbot.py ...`.
"""
from wbsbot.cli import main

if __name__ == "__main__":
    main()
''', encoding="utf-8")

# 2. portals -> portals package
run("run_split_portals.py")
(ROOT / "portals/__init__.py").write_text('''"""Config-driven scraper for Berlin landlord portals.

The code is split into small modules:
  store  - portals.json load/save, portal list, toggles, Deadline
  text   - shared parsing helpers (price, street, district, WBS, hrefs)
  page   - page parsing: cards, embedded JSON, listing objects
  fetch  - fetch one portal: render fallback, detail prices, retries
  api    - autodiscover, fetch, probe, probe_all, doctor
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
''', encoding="utf-8")

# 3. split tests
# split_tests.py expects the old tests file at ROOT/tests/test_flatbot.py
run("split_tests.py")

# tidy generated tests: remove a stray "os" line, unused portals/watchdog
# imports and add the missing copy import in test_keywords.py
for p in sorted((ROOT / "tests").glob("test_*.py")):
    s = p.read_text(encoding="utf-8")
    lines = [ln for ln in s.splitlines() if ln.strip() != "os"]
    for mod in ("portals", "watchdog"):
        imp = f"import {mod}  # noqa: E402"
        if imp in lines:
            other = "\n".join(l for l in lines if l != imp)
            stripped = re.sub(r'"""[\s\S]*?"""', "", other)
            stripped = re.sub(r'"(?:[^"\\]|\\.)*"', "", stripped)
            if not re.search(rf"\b{mod}\b", stripped):
                lines = [l for l in lines if l != imp]
    s = "\n".join(lines) + "\n"
    s = re.sub(r"\n{4,}", "\n\n\n", s)
    p.write_text(s, encoding="utf-8")
p = ROOT / "tests/test_keywords.py"
s = p.read_text(encoding="utf-8")
if "import copy" not in s:
    s = s.replace('"""Include/exclude keyword filters."""\n',
                  '"""Include/exclude keyword filters."""\nimport copy\n')
    p.write_text(s, encoding="utf-8")

(ROOT / "tests/test_flatbot.py").unlink()
(ROOT / "portals.py").unlink()

# 4. README updates
p = ROOT / "README.md"
s = p.read_text(encoding="utf-8")
old = "- Workflow `flatbot` запускается по cron каждые 10 минут и держит бота онлайн до 5,5 часов (`python flatbot.py --loop`). Пока задание идёт, следующий запуск ждёт в очереди и стартует сразу после его конца — паузы между заданиями почти нет."
new = "- Workflow `flatbot` держит бота онлайн до 5,5 часов (`python flatbot.py --loop`), затем сам запускает следующий запуск: пока текущий работает, следующий ждёт в очереди и стартует сразу после его конца или отмены. GitHub-cron оставлен как резерв, но он срабатывает ненадёжно. Так пауз между заданиями почти нет."
assert s.count(old) == 1
s = s.replace(old, new)
old = "- **Тесты.** В репозитории есть юнит-тесты (`tests/test_flatbot.py`, без сети и без Telegram):"
new = "- **Структура кода.** `flatbot.py` — только точка входа, она вызывает `wbsbot.cli.main()`. Код бота лежит в пакете `wbsbot/` небольшими модулями по темам: `settings.py` (пути, константы, config.json), `state_store.py`, `ads.py`, `sources/` (площадки), `wbs.py`, `filters.py`, `util.py`, `telegram.py`, `render.py`, `catalog.py`, `digest.py`, `geo.py`, `dedup.py`, `marks.py`, `users.py`, `health.py`, `ingest.py`, `cycle.py`, `commands.py`, `letters.py`, `ui.py`, `keywords.py`, `admin.py`, `menus.py`, `menus_filters.py`, `menu_actions.py`, `callbacks.py`, `handlers.py`, `logs.py`, `runtime.py`, `cli.py`. Парсер площадок застройщиков — пакет `portals/` (`store.py`, `text.py`, `page.py`, `fetch.py`, `api.py`). Каждый файл небольшой (до ~13 КБ), поэтому правки коммитятся напрямую без временных workflow; импорты между модулями обычные (`from .marks import _key_flat_marked`).\n- **Тесты.** В репозитории есть юнит-тесты (`tests/test_*.py`, без сети и без Telegram; общие помощники и подмена функций — `tests/support.py`):"
assert s.count(old) == 1
s = s.replace(old, new)
old = "Workflow `tests` запускает их при каждом push и pull request; выкладка изменений тоже прогоняет тесты до коммита."
new = "Workflow `tests` запускает их при каждом push и pull request в `wbsbot/**`, `portals/**`, `tests/**` и workflow-файлы; выкладка изменений тоже прогоняет тесты до коммита."
assert s.count(old) == 1
s = s.replace(old, new)
p.write_text(s, encoding="utf-8")
print("split applied")
