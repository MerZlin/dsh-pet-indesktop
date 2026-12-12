#!/usr/bin/env python3
"""Static blast-radius measurement for the dsh-pet product and Rust harness.

Module means a Python import name (pet.foo.bar) or a Rust source module path
relative to its crate (pet_loop::lib). Each consuming module is counted once
per symbol. This is lexical/static evidence, not an edit-history estimate.
Known blind spots: getattr/dynamic attribute names, reflection, macro-generated
Rust APIs, and symbol names carried only in strings or external configuration.
Those omissions bias fan-in downward. The repository's explicit Python imports,
Rust pub/use paths, and ordinary direct method calls make this useful for
comparative structural measurement, not a guarantee of required edit count.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
from collections import defaultdict
from pathlib import Path

PRODUCT = {
    "AssistantPanel": ("pet/assistant/panel.py", "class", "AssistantPanel"),
    "AppShell": ("pet/app.py", "class", "AppShell"),
    "OverlayShell": ("pet/overlay_shell.py", "class", "OverlayShell"),
    "agent_link exports": ("pet/agent_link/__init__.py", "exports", ""),
    "DynamicIsland": ("pet/island/dynamic_island.py", "class", "DynamicIsland"),
    "HarnessLane": ("pet/assistant/harness_lane.py", "class", "HarnessLane"),
}
RUST = {
    "pet-loop (TurnSession/TurnRunner)": ("crates/pet-loop/src/lib.rs", ["TurnSession", "TurnRunner"]),
    "pet-context": ("crates/pet-context/src/lib.rs", None),
    "pet-tools": ("crates/pet-tools/src/lib.rs", None),
    "pet-harness": ("crates/pet-harness/src/lib.rs", None),
    "pet-rpc server": ("crates/pet-rpc/src/server.rs", None),
}


def py_module(path: Path, root: Path) -> str:
    rel = path.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def py_symbols(path: Path, mode: str, clsname: str) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    if mode == "exports":
        exported = []
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                exported.extend(alias.asname or alias.name for alias in node.names if alias.name != "*")
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                    try:
                        exported = ast.literal_eval(node.value)
                    except (ValueError, TypeError):
                        pass
        return sorted(set(x for x in exported if isinstance(x, str)))
    cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == clsname), None)
    if cls is None:
        return []
    names = set()
    for node in cls.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return sorted(names)


def py_consumers(files: list[Path], root: Path, target: Path, symbols: list[str], clsname: str = ""):
    result = defaultdict(set)
    target_mod = py_module(target, root)
    for path in files:
        if path.resolve() == target.resolve():
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        mod = py_module(path, root)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        attrs = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute)]
        target_module = py_module(target, root)
        imported_type_names = set()
        imported_module_names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == target_module:
                imported_type_names.update(alias.asname or alias.name for alias in node.names)
            elif isinstance(node, ast.Import):
                imported_module_names.update((alias.asname or target_module.split(".")[-1]) for alias in node.names if alias.name == target_module)
        if clsname:
            receivers = imported_type_names & names
            type_evidence = clsname in names or bool(receivers)
            if not type_evidence:
                continue
            for n in attrs:
                if n.attr in symbols and isinstance(n.value, ast.Name) and n.value.id in receivers:
                    result[n.attr].add(mod)
        else:
            if not imported_type_names and not imported_module_names:
                continue
            for symbol in symbols:
                if symbol in names:
                    result[symbol].add(mod)
    return result


def rust_strip(text: str) -> str:
    # Preserve line layout while removing comments and string/char literals.
    pat = re.compile(r'//[^\n]*|/\*.*?\*/|r#+".*?"#+|r".*?"|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', re.S)
    return pat.sub(lambda m: "\n" * m.group(0).count("\n"), text)


def rust_items(text: str, selected: list[str] | None):
    # Restrict exports to public functions/methods and public types/traits.
    names = set()
    for match in re.finditer(r'\bpub\s+(?:async\s+)?(?:fn|struct|enum|trait|type|const|static)\s+(\w+)', text):
        names.add(match.group(1))
    for match in re.finditer(r'impl(?:<[^{}]*>)?\s+(TurnSession|TurnRunner)\b[\s\S]*?\n}', text):
        names.update(re.findall(r'\bpub\s+(?:async\s+)?fn\s+(\w+)', match.group(0)))
    if selected is not None:
        names = {n for n in names if n in selected or n in {"TurnSession", "TurnRunner"}}
    return sorted(names)


def rust_module(path: Path, crate: Path) -> str:
    rel = path.relative_to(crate / "src").with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "mod":
        parts.pop()
    return "::".join(parts) or "lib"


def measure_rust(repo: Path, spec):
    rel, selected = spec
    target = repo / rel
    crate = target.parents[1]
    workspace = repo
    crate_name = crate.name.replace("-", "_")
    source = rust_strip(target.read_text(encoding="utf-8"))
    symbols = rust_items(source, selected)
    consumers = defaultdict(set)
    files = [p for p in (workspace / "crates").rglob("*.rs") if "tests" not in p.parts]
    for path in files:
        if path.resolve() == target.resolve():
            continue
        text = rust_strip(path.read_text(encoding="utf-8"))
        mod = path.relative_to(workspace / "crates").as_posix().removesuffix(".rs").replace("/src/", "::").replace("/", "::")
        tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text))
        has_crate_import = bool(re.search(r"\buse\s+(?:crate_name::)?" + re.escape(crate_name) + r"::", text)) or crate_name + "::" in text
        for name in symbols:
            if name in tokens and has_crate_import:
                consumers[name].add(mod)
    return symbols, consumers


def cluster(name: str) -> str:
    s = name.lower()
    rules = [("status/state", ("status", "state", "progress", "badge", "fact")),
             ("input/composer", ("input", "send", "draft", "command", "palette", "composer")),
             ("session/conversation", ("session", "conversation", "turn", "branch", "history", "rewind")),
             ("attachment", ("attach", "file", "artifact")),
             ("layout/page", ("page", "build", "show", "hide", "resize", "style", "tab")),
             ("engine/harness", ("harness", "engine", "available", "run", "cancel", "approval"))]
    for label, bits in rules:
        if any(bit in s for bit in bits):
            return label
    return "other"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--product", type=Path, default=Path("D:/dsh-pet-wt-main"))
    p.add_argument("--harness", type=Path, default=Path("D:/dsh-pet-4.5/worktrees/harness-4.5"))
    p.add_argument("--json", type=Path, help="also write machine-readable results")
    args = p.parse_args()
    product = args.product.resolve(); harness = args.harness.resolve()
    pyfiles = list((product / "pet").rglob("*.py"))
    output = {"method": "AST identifiers/attributes + Rust identifier tokens; distinct source modules per symbol", "product": {}, "harness": {}}
    print("METHOD: distinct consuming source modules per public symbol; per-symbol module sets are deduplicated.")
    icon_refs = []
    for path in pyfiles:
        if path.name == "test_icon_pixmap_crop.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        if any(isinstance(n, ast.Name) and n.id == "cropped_icon_pixmap" for n in ast.walk(tree)):
            icon_refs.append(py_module(path, product))
    print(f"CALIBRATION: cropped_icon_pixmap -> {len(set(icon_refs))} product modules: {', '.join(sorted(set(icon_refs)))} (expected window, overlay_shell).")
    output["calibration"] = {"symbol": "cropped_icon_pixmap", "modules": sorted(set(icon_refs)), "matches_expected": set(icon_refs) == {"pet.window", "pet.overlay_shell"}}
    for label, (rel, mode, clsname) in PRODUCT.items():
        target = product / rel
        if not target.exists():
            print(f"\n{label}: NOT FOUND ({rel})"); continue
        symbols = py_symbols(target, mode, clsname)
        consumers = py_consumers(pyfiles, product, target, symbols, clsname)
        if label == "HarnessLane":
            panel = ast.parse((product / "pet/assistant/panel.py").read_text(encoding="utf-8"))
            lane_refs = sum(1 for n in ast.walk(panel) if isinstance(n, ast.Attribute) and n.attr in symbols and isinstance(n.value, ast.Attribute) and n.value.attr == "lane")
            lane_refs += sum(1 for n in ast.walk(panel) if isinstance(n, ast.Attribute) and n.attr in symbols and isinstance(n.value, ast.Name) and n.value.id == "lane")
            lane_refs += sum(1 for n in ast.walk(panel) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "HarnessLane")
            output["product"][label] = {"symbols": symbols, "panel_reference_occurrences": lane_refs}
            print(f"\n{label}: symbols={len(symbols)}; panel references to these names={lane_refs} (occurrences; see uncertainty on receiver binding)")
            continue
        union = set().union(*consumers.values()) if consumers else set()
        clusters = defaultdict(set)
        for sym, mods in consumers.items():
            clusters[cluster(sym)].update(mods)
        output["product"][label] = {"symbols": symbols, "modules": sorted(union), "module_count": len(union), "clusters": {k: sorted(v) for k,v in sorted(clusters.items())}}
        print(f"\n{label}: symbols={len(symbols)}; consuming modules={len(union)}: {', '.join(sorted(union)) or '-'}")
        for key, mods in sorted(clusters.items()): print(f"  {key}: {len(mods)} modules [{', '.join(sorted(mods))}]")
    for label, spec in RUST.items():
        symbols, consumers = measure_rust(harness, spec)
        union = set().union(*consumers.values()) if consumers else set()
        output["harness"][label] = {"symbols": symbols, "modules": sorted(union), "module_count": len(union), "clusters": {k: sorted(v) for k,v in sorted({cluster(s): set().union(*(consumers[x] for x in symbols if cluster(x)==cluster(s))) for s in symbols}.items())}}
        print(f"\n{label}: public symbols={len(symbols)}; consuming modules={len(union)}: {', '.join(sorted(union)) or '-'}")
        print(f"  symbols: {', '.join(symbols)}")
    if args.json:
        args.json.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

if __name__ == "__main__":
    main()
