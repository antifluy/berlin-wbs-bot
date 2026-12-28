"""Code structure: imports work, no cycles, small modules, portals API names."""
import ast
import importlib
import unittest
from pathlib import Path

from support import ROOT, _wbsbot_modules, patch_all, patched, restore_all

import portals
import wbsbot

MAX_MODULE_BYTES = 16000
PACKAGES = ("wbsbot", "portals")
PORTALS_PUBLIC = (
    "PortalError", "PortalEmpty", "Deadline", "NULL_DL", "load", "save", "get",
    "names", "enabled_names", "toggle_intent", "apply_toggles",
    "config_problems", "extract_street", "_district", "_wbs_from_text", "autodiscover",
    "discover", "discover_all", "fetch", "probe", "probe_all", "doctor",
)


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _package_modules(pkg: str) -> dict[str, Path]:
    mods = {}
    for path in sorted((ROOT / pkg).rglob("*.py")):
        mods[_module_name(path)] = path
    return mods


def _resolve(mod: str, is_pkg: bool, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    parts = mod.split(".") if is_pkg else mod.split(".")[:-1]
    up = node.level - 1
    if up:
        parts = parts[:-up]
    if node.module:
        parts = parts + node.module.split(".")
    return ".".join(parts)


def _import_graph(pkg: str) -> dict[str, set[str]]:
    mods = _package_modules(pkg)
    edges: dict[str, set[str]] = {m: set() for m in mods}
    for mod, path in mods.items():
        is_pkg = path.name == "__init__.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                target = _resolve(mod, is_pkg, node)
            elif isinstance(node, ast.Import):
                target = None
                for alias in node.names:
                    if alias.name in mods and alias.name != mod:
                        edges[mod].add(alias.name)
                continue
            else:
                continue
            if target in mods and target != mod:
                edges[mod].add(target)
    return edges


def _find_cycle(edges: dict[str, set[str]]) -> list[str] | None:
    color: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str):
        color[node] = 1
        stack.append(node)
        for dep in sorted(edges.get(node, ())):
            if color.get(dep) == 1:
                return stack[stack.index(dep):] + [dep]
            if not color.get(dep):
                found = visit(dep)
                if found:
                    return found
        stack.pop()
        color[node] = 2
        return None

    for node in sorted(edges):
        if not color.get(node):
            found = visit(node)
            if found:
                return found
    return None


class StructureTests(unittest.TestCase):
    def test_every_module_imports(self):
        mods = _wbsbot_modules() + [importlib.import_module(m)
                                    for m in _package_modules("portals")]
        self.assertGreater(len(mods), 30)
        self.assertIsNotNone(wbsbot)
        self.assertIsNotNone(portals)

    def test_import_graph_has_no_cycles(self):
        for pkg in PACKAGES:
            with self.subTest(pkg=pkg):
                cycle = _find_cycle(_import_graph(pkg))
                self.assertIsNone(cycle, "import cycle: " + " -> ".join(cycle or []))

    def test_modules_stay_small(self):
        big = []
        for pkg in PACKAGES:
            for path in (ROOT / pkg).rglob("*.py"):
                size = path.stat().st_size
                if size > MAX_MODULE_BYTES:
                    big.append(f"{path.relative_to(ROOT)}: {size} B")
        self.assertEqual(big, [], "modules over 14 KB, split them: " + ", ".join(big))

    def test_package_code_does_not_use_flatbot_entry_point(self):
        bad = []
        for pkg in PACKAGES:
            for path in (ROOT / pkg).rglob("*.py"):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        if any(a.name == "flatbot" for a in node.names):
                            bad.append(str(path))
                    elif isinstance(node, ast.ImportFrom):
                        if node.module == "flatbot" and node.level == 0:
                            bad.append(str(path))
        self.assertEqual(bad, [])

    def test_portals_public_api_is_exported(self):
        missing = [name for name in PORTALS_PUBLIC if not hasattr(portals, name)]
        self.assertEqual(missing, [])

    def test_patch_all_rejects_unknown_name(self):
        with self.assertRaises(AssertionError):
            patch_all("definitely_no_such_function_xyz", 1)

    def test_patched_restores_all_copies(self):
        names = ["MAX_LISTINGS", "REQUEST_TIMEOUT"]
        before = {}
        for name in names:
            for mod in _wbsbot_modules():
                if hasattr(mod, name):
                    before[(mod.__name__, name)] = getattr(mod, name)
        with patched("MAX_LISTINGS", 3):
            self.assertTrue(any(getattr(m, "MAX_LISTINGS", None) == 3
                                for m in _wbsbot_modules()))
        with patched("REQUEST_TIMEOUT", 1):
            self.assertTrue(any(getattr(m, "REQUEST_TIMEOUT", None) == 1
                                for m in _wbsbot_modules()))
        for (modname, name), old in before.items():
            mod = importlib.import_module(modname)
            self.assertEqual(getattr(mod, name), old)


if __name__ == "__main__":
    unittest.main()
