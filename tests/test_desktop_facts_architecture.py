"""Ownership gate for the desktop probes formerly exposed by vision."""

import ast
import tomllib
from pathlib import Path


PET = Path(__file__).resolve().parents[1] / "pet"
PROBES = {
    "foreground_app_info", "foreground_window_info", "get_foreground_window_rect",
    "get_system_idle_seconds", "get_cursor_visibility",
}
_RETIRED_EXPORTS = PROBES | {"CURSOR_SHOWING", "CURSOR_SUPPRESSED", "_CursorInfo"}


def _tree(path):
    return ast.parse(path.read_bytes(), filename=str(path))


def _is_vision_path(node, aliases, packages):
    return (
        isinstance(node, ast.Name) and node.id in aliases
        or isinstance(node, ast.Attribute) and node.attr == "vision"
        and isinstance(node.value, ast.Name) and node.value.id in packages
    )


def old_vision_references(tree):
    nodes = list(ast.walk(tree))
    aliases = set()
    packages = {"pet"}
    for node in nodes:
        if isinstance(node, ast.Import):
            aliases.update(item.asname for item in node.names if item.name == "pet.vision" and item.asname)
            packages.update(item.asname for item in node.names if item.name == "pet" and item.asname)
        elif isinstance(node, ast.ImportFrom) and node.module in (None, "pet"):
            aliases.update(item.asname or item.name for item in node.names if item.name == "vision")
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module in ("vision", "pet.vision"):
            if any(item.name in _RETIRED_EXPORTS | {"*"} for item in node.names):
                yield node.lineno
        elif isinstance(node, ast.Attribute) and node.attr in _RETIRED_EXPORTS:
            if _is_vision_path(node.value, aliases, packages):
                yield node.lineno
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id in {"getattr", "hasattr"} and len(node.args) >= 2):
            module, name = node.args[:2]
            if (isinstance(name, ast.Constant) and name.value in _RETIRED_EXPORTS
                    and _is_vision_path(module, aliases, packages)):
                yield node.lineno


def test_desktop_probes_are_not_read_from_vision_anywhere_in_product():
    residual = [f"{path.relative_to(PET)}:{line}"
                for path in sorted(PET.rglob("*.py"))
                for line in old_vision_references(_tree(path))]
    assert not residual, residual


def test_desktop_facts_owns_the_five_probes_and_depends_only_on_platform_facts_and_stdlib():
    tree = _tree(PET / "desktop_facts.py")
    assert {node.name for node in tree.body if isinstance(node, ast.FunctionDef)} >= PROBES
    imports = {(node.level, node.module, item.name)
               for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for item in node.names}
    assert imports == {
        (0, "__future__", "annotations"), (0, "pathlib", "Path"), (1, None, "platform_facts"),
    }
    modules = {item.name for node in ast.walk(tree) if isinstance(node, ast.Import) for item in node.names}
    assert modules == {"ctypes", "ctypes.wintypes", "os"}


def test_vision_keeps_its_feature_entry_without_a_probe_reexport():
    import symtable

    path = PET / "vision.py"
    bindings = symtable.symtable(path.read_text(encoding="utf-8"), str(path), "exec")
    assert _RETIRED_EXPORTS.isdisjoint(bindings.get_identifiers())
    manifest = tomllib.loads((PET / "vision" / "module.toml").read_text(encoding="utf-8"))
    assert manifest["module"]["entry"] == "pet.vision"
