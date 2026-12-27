"""Split a flat script into a package of small modules with explicit imports."""
import ast, builtins, sys
from collections import defaultdict
from pathlib import Path

def node_names(node):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.Assign):
        out = []
        for t in node.targets:
            for n in ast.walk(t):
                if isinstance(n, ast.Name):
                    out.append(n.id)
        return out
    if isinstance(node, ast.AnnAssign):
        return [node.target.id] if isinstance(node.target, ast.Name) else []
    if isinstance(node, ast.Try):
        out = []
        for st in node.body:
            out += node_names(st)
        for h in node.handlers:
            for st in h.body:
                out += node_names(st)
        return sorted(set(out))
    return []

def split(src_path, out_dir, groups, docs, skip_main=True, fixups=None, pkg_prefix=""):
    src = Path(src_path).read_text(encoding="utf-8")
    lines = src.splitlines(keepends=True)
    tree = ast.parse(src)
    imp_src = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for al in node.names:
                nm = al.asname or al.name.split(".")[0]
                imp_src[nm] = f"import {al.name}" + (f" as {al.asname}" if al.asname else "")
        elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
            for al in node.names:
                nm = al.asname or al.name
                imp_src[nm] = f"from {node.module} import {al.name}" + (f" as {al.asname}" if al.asname else "")
    nodes = {}
    order = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if isinstance(node, ast.If):
            continue
        start_line = node.lineno
        for d in getattr(node, "decorator_list", []) or []:
            start_line = min(start_line, d.lineno)
        seg = "".join(lines[start_line-1:node.end_lineno])
        for nm in node_names(node):
            if nm in nodes:
                raise SystemExit(f"duplicate node name {nm}")
            nodes[nm] = {"line": start_line, "seg": seg, "node": node}
            order.append(nm)
    name2mod = {}
    for mod, names in groups.items():
        for nm in names.split():
            if nm not in nodes:
                raise SystemExit(f"group {mod}: missing node {nm}")
            name2mod[nm] = mod
    missing = [n for n in order if n not in name2mod]
    if missing:
        raise SystemExit(f"unassigned: {missing}")
    used_by_mod = defaultdict(set)
    segs_by_mod = defaultdict(list)
    for nm in order:
        mod = name2mod[nm]
        nd = nodes[nm]
        segs_by_mod[mod].append((nd["line"], nd["seg"], nm))
        for n in ast.walk(nd["node"]):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                used_by_mod[mod].add(n.id)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for f in out.rglob("*.py"):
        f.unlink()
    report = {}
    for mod, names in groups.items():
        parts = sorted(segs_by_mod[mod])
        segs = []
        for line, seg, nm in parts:
            seg = seg.rstrip("\n") + "\n"
            if fixups and mod in fixups:
                for old, new in fixups[mod]:
                    if old in seg:
                        seg = seg.replace(old, new)
            segs.append(seg)
        # imports
        used = used_by_mod[mod]
        cross = defaultdict(set)
        std = set()
        for u in used:
            prov = name2mod.get(u)
            if prov and prov != mod:
                if prov.startswith("sources."):
                    if mod.startswith("sources."):
                        target = "." + prov.split(".")[1]
                    else:
                        target = ".sources"
                elif mod.startswith("sources."):
                    target = ".." + prov
                else:
                    target = "." + prov
                cross[target].add(u)
            elif u in imp_src:
                std.add(imp_src[u])
        doc = docs.get(mod, "")
        header = ""
        if doc:
            header = f'"""{doc}"""\n'
        imp_lines = ["from __future__ import annotations", ""]
        if std:
            # stdlib first, then third-party/portals
            std_sorted = sorted(std)
            imp_lines += std_sorted
        if cross:
            if std:
                imp_lines.append("")
            for target in sorted(cross):
                names_sorted = ", ".join(sorted(cross[target]))
                imp_lines.append(f"from {target} import {names_sorted}")
        body = "\n\n".join(segs)
        text = header + "\n".join(imp_lines).rstrip() + "\n\n\n" + body
        # collapse >2 blank lines
        while "\n\n\n\n" in text:
            text = text.replace("\n\n\n\n", "\n\n\n")
        if "." in mod:
            sub, leaf = mod.split(".", 1)
            (out / sub).mkdir(exist_ok=True)
            dest = out / sub / f"{leaf}.py"
        else:
            dest = out / f"{mod}.py"
        dest.write_text(text, encoding="utf-8")
        report[mod] = len(text.encode())
    return report, nodes

if __name__ == "__main__":
    pass
