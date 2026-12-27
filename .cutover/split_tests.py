import ast, re, sys
from pathlib import Path

ROOT = Path.cwd()
src = (ROOT / "tests/test_flatbot.py").read_text(encoding="utf-8")
lines = src.splitlines(keepends=True)
tree = ast.parse(src)

# module map for flatbot names
rtext = Path(".cutover/run_split_flatbot.py").read_text(encoding="utf-8")
m = re.search(r"^groups = (\{.*?^\})", rtext, re.S | re.M)
groups = ast.literal_eval(m.group(1))
name2mod = {}
for mod, names in groups.items():
    for nm in names.split():
        name2mod[nm] = ("sources" if mod.startswith("sources.") else mod)

def seg(node):
    return "".join(lines[node.lineno - 1:node.end_lineno])

def transform(code):
    code = code.replace('mock.patch.object(flatbot, "MAX_LISTINGS", 3)',
                        'patched("MAX_LISTINGS", 3)')
    parts = re.split(r'("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')', code)
    used = set()
    for i in range(0, len(parts), 2):
        chunk = parts[i]
        chunk = re.sub(r"\bflatbot\.portals\b", "portals", chunk)
        def repl(mo):
            name = mo.group(1)
            if name in name2mod:
                used.add(name)
                return name
            raise SystemExit(f"unknown flatbot attr: {name}")
        chunk = re.sub(r"\bflatbot\.([A-Za-z_][A-Za-z0-9_]*)", repl, chunk)
        if re.search(r"\bflatbot\b", chunk):
            raise SystemExit(f"leftover flatbot: {chunk[:120]}")
        parts[i] = chunk
    return "".join(parts), used


# gather classes / helpers
classes = {}
top = []
for node in tree.body:
    if isinstance(node, ast.ClassDef):
        classes[node.name] = node
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        top.append(node)

HELPERS = ["permissive", "mkcfg", "mkst", "mkad", "row_of", "make_http"]

# ---------- support.py ----------
botcase = seg(classes["BotCase"])
# adapt BotCase patching to work across the package modules
botcase = botcase.replace("        self._orig = {}\n", "        self._undo = []\n")
old_loop = '''        for name, fn in (("tg_call", fake_tg_call), ("send", fake_send),
                         ("send_or_queue", fake_send_or_queue),
                         ("_enrich_wbs", noop), ("_enrich_geo", noop)):
            self._orig[name] = getattr(flatbot, name)
            setattr(flatbot, name, fn)
'''
new_loop = '''        for name, fn in (("tg_call", fake_tg_call), ("send", fake_send),
                         ("send_or_queue", fake_send_or_queue),
                         ("_enrich_wbs", noop), ("_enrich_geo", noop)):
            self._undo += patch_all(name, fn)
'''
assert botcase.count(old_loop) == 1, "loop not found"
botcase = botcase.replace(old_loop, new_loop)
old_td = '''    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(flatbot, name, fn)
'''
new_td = '''    def tearDown(self):
        restore_all(self._undo)
'''
assert botcase.count(old_td) == 1, "teardown not found"
botcase = botcase.replace(old_td, new_td)

helper_srcs = []
helper_used = set()
for node in top:
    if node.name not in HELPERS:
        continue
    code, used = transform(seg(node))
    helper_used |= used
    helper_srcs.append(code.rstrip("\n"))

support_imp = [] 
by_mod = {}
for u in helper_used:
    by_mod.setdefault(name2mod[u], set()).add(u)
for mod in sorted(by_mod):
    support_imp.append(f"from wbsbot.{mod} import {', '.join(sorted(by_mod[mod]))}")

support = '''"""Shared helpers for the tests: fake config/state, fake Telegram, patching.

Run all tests locally from the repo root:
    BOT_TOKEN=1:test python -m unittest discover -s tests -v
CI runs the same command in .github/workflows/tests.yml.
"""
import asyncio
import contextlib
import copy
import importlib
import os
import pkgutil
import sys
import unittest
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

import wbsbot  # noqa: E402

''' + "\n".join(support_imp) + '''  # noqa: E402


def _wbsbot_modules():
    """Every module of the wbsbot package."""
    mods = [wbsbot]
    for info in pkgutil.walk_packages(wbsbot.__path__, wbsbot.__name__ + "."):
        mods.append(importlib.import_module(info.name))
    return mods


def patch_all(name, value):
    """Set a module-level name in every wbsbot module that has it.

    Modules import names with `from .other import name`, so a test that wants
    to replace a function or constant must patch every copy of the name.
    Returns a list of (module, name, old value) for restore_all().
    """
    saved = []
    for mod in _wbsbot_modules():
        if hasattr(mod, name):
            saved.append((mod, name, getattr(mod, name)))
            setattr(mod, name, value)
    return saved


def restore_all(saved):
    for mod, name, old in saved:
        setattr(mod, name, old)


@contextlib.contextmanager
def patched(name, value):
    """Context manager form of patch_all()."""
    saved = patch_all(name, value)
    try:
        yield value
    finally:
        restore_all(saved)


''' + "\n\n\n".join(helper_srcs) + "\n\n\n" + botcase.rstrip("\n") + "\n"
(ROOT / "tests/support.py").write_text(support, encoding="utf-8")

# ---------- test files ----------
FILES = {
    "test_marks.py": ("MarkTests", "Hide/apply marks across duplicate listings and callbacks."),
    "test_letters.py": ("LetterTests", "Apply letter: buttons, personal owner text from state."),
    "test_keywords.py": ("KeywordTests", "Include/exclude keyword filters."),
    "test_alive.py": ("AliveTests", "Listing liveness checks, removed alerts, priority checks."),
    "test_catalog_trim.py": ("CatalogTrimTests", "Catalog trimming, dedup and ingest of dead ads."),
    "test_logging_privacy.py": ("LoggingPrivacyTests", "Logs hide tokens and long numeric IDs."),
    "test_state_dir.py": ("StateDirTests", "State and watchdog files follow STATE_DIR."),
    "test_workflow_state.py": ("WorkflowPrivateStateTests", "Workflows keep runtime data in the private state repo."),
}
STD_IMPORTS = {
    "asyncio": "import asyncio",
    "os": "import os",
    "sys": "import sys",
    "time": "import time",
    "unittest": "import unittest",
    "Path": "from pathlib import Path",
    "io": "import io",
    "logging": "import logging",
    "subprocess": "import subprocess",
    "tempfile": "import tempfile",
}
for fname, (cname, doc) in FILES.items():
    raw = seg(classes[cname])
    if cname == "StateDirTests":
        raw = raw.replace('"import flatbot; print(flatbot.STATE_PATH); "',
                          '"from wbsbot import settings; print(settings.STATE_PATH); "')
        raw = raw.replace('"print(flatbot.STATE_BACKUP_PATH)"',
                          '"print(settings.STATE_BACKUP_PATH)"')
    code, used = transform(raw)
    # detect simple imports needed
    needed = []
    for nm, stmt in STD_IMPORTS.items():
        if re.search(rf"\b{nm}\b", code):
            needed.append(stmt)
    support_names = [h for h in HELPERS + ["BotCase", "patched"] if re.search(rf"\b{h}\b", code)]
    mod_imports = {}
    for u in used:
        mod_imports.setdefault(name2mod[u], set()).add(u)
    out = [f'"""{doc}"""']
    out += sorted(needed)
    out.append("")
    out.append("from test_support_path import ROOT  # noqa: F401") if False else None
    out.append("")
    out.append("os.environ.setdefault(\"BOT_TOKEN\", \"1:test\")" if "os" in [x for x in [n for n in STD_IMPORTS if re.search(rf'\\b{n}\\b', code)]] else "")
    # clean approach: always add path bootstrap block
    out = [f'"""{doc}"""'] + sorted(needed)
    if "os" not in [n for n in STD_IMPORTS if re.search(rf"\b{n}\b", code)]:
        out.insert(1, "import os")
        needed.append("os")
    if "sys" not in [n for n in STD_IMPORTS if re.search(rf"\b{n}\b", code)]:
        out.insert(2, "import sys")
    out += [
        "",
        'os.environ.setdefault("BOT_TOKEN", "1:test")',
        "ROOT = Path(__file__).resolve().parents[1] if 'Path' in globals() else None",
    ]
    # simpler: fixed bootstrap with pathlib import
    out = [f'"""{doc}"""'] + sorted(set(needed + ["import os", "import sys", "from pathlib import Path"]))
    out += [
        "",
        'os.environ.setdefault("BOT_TOKEN", "1:test")',
        "ROOT = Path(__file__).resolve().parents[1]",
        "for _p in (str(ROOT), str(Path(__file__).resolve().parent)):",
        "    if _p not in sys.path:",
        "        sys.path.insert(0, _p)",
        "",
        "import portals  # noqa: E402" if re.search(r"\bportals\b", code) else "",
        "import watchdog  # noqa: E402" if re.search(r"\bwatchdog\b", code) else "",
        ("from support import " + ", ".join(sorted(support_names)) + "  # noqa: E402") if support_names else "",
    ]
    for mod in sorted(mod_imports):
        out.append(f"from wbsbot.{mod} import {', '.join(sorted(mod_imports[mod]))}  # noqa: E402")
    out += ["", "", code.rstrip("\n"), "", "", 'if __name__ == "__main__":', "    unittest.main()", ""]
    text = "\n".join(x for x in out if x != "" or True)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    (ROOT / "tests" / fname).write_text(text, encoding="utf-8")
print("written")
