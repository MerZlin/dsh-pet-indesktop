"""One JSON layout for the tree; five lane-level names only forward to it.

Why this file exists
--------------------
`eval/core.py` states one JSON document one way -- UTF-8, two-space indent, one trailing
newline -- and `h0b_core.write_json` was already the lane family's forwarder (it adds
`default=str`, which is an encoder setting, not a layout). Four more modules grew their own
copy anyway, and one of them grew two: `fx4/fx_core` rendered the same `json.dumps(...)` in a
private `_write` **and** in a `write_json` that only renamed it. Every copy was one line away
from a difference in whitespace, `ensure_ascii`, the trailing newline or `default` -- and a
reader comparing two cells produced by different lanes could not tell a lane difference from a
spelling difference.

What is *not* the criterion
---------------------------
The debt was recorded as "`grep -c \"def write_json\"` over the tree == 1", and that number
cannot be reached by design: a lane ships no package, its callers say `fxlib.write_json(...)`
or `core.write_json(...)`, and deleting the name would migrate eleven call sites for no
behavioural change. The count is six -- one implementation and five forwarding names -- and
what the number was standing in for is the two properties below: no second layout under any
of those names, and bytes that cannot differ. Both are machine-checked here; a lane that
re-implements the layout under its own name turns the first test red, and a lane whose bytes
drift turns the second one red.

What this file does **not** claim: that `eval/core.py` is the only place in the tree that
ever serialises JSON to a file. It is not, and by design -- a spec generator renders bytes to
compare against disk (`eval/spec_check.py`), `eval/tools/repin.py` writes specs itself, and
document-shaped receipts and JSONL rows are their own formats. Those are separate spellings
with their own reasons; this file's subject is the `write_json` names, which had four copies
of *one* layout.

The lane modules are loaded from their file paths rather than imported: `eval/lanes/` holds no
packages, which is the same reason their callers put the lane directory on `sys.path`.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from eval import core, pool

REPO = pool.REPO_ROOT
EVAL = pool.EVAL_ROOT

#: The one implementation. Every other `write_json` in the tree hands the job to it.
CANONICAL = "eval/core.py"

#: The lane-level names, and the directory each has to be importable from. `h0b_core` is the
#: family's own facade (eleven call sites reach it as `core.write_json`), and the other four
#: are the copies this pass removed.
FORWARDERS = {
    "eval/lanes/h0b/h0b_core.py": "eval/lanes/h0b",
    "eval/lanes/common/fxlib.py": "eval/lanes/common",
    "eval/lanes/common/bundle45.py": "eval/lanes/common",
    "eval/lanes/fx3/lib/util.py": "eval/lanes/fx3/lib",
    "eval/lanes/fx4/fx_core.py": "eval/lanes/fx4",
}


def _definitions() -> dict:
    """`{relative path: the module-level `def write_json` node}` across the eval tree."""
    found = {}
    for path in sorted(EVAL.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(REPO).as_posix()
        if relative.split("/")[1] == "tests":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "write_json":
                found[relative] = node
    return found


def _body_text(node: ast.FunctionDef) -> str:
    """The function's statements, docstring excluded -- a docstring may discuss `json.dumps`."""
    statements = node.body
    if (statements and isinstance(statements[0], ast.Expr)
            and isinstance(statements[0].value, ast.Constant)
            and isinstance(statements[0].value.value, str)):
        statements = statements[1:]
    return "\n".join(ast.unparse(statement) for statement in statements)


def _delegates(node: ast.FunctionDef) -> bool:
    """Does the body hand the write to *another module's* `write_json`?"""
    return any(isinstance(call.func, ast.Attribute) and call.func.attr == "write_json"
               for call in ast.walk(node) if isinstance(call, ast.Call))


def _load(name: str, relative: str):
    """The lane module, by path, with its own directory importable *only while loading*.

    The entry is put back afterwards: `sys.path` is shared with every other test in the run,
    and a lane directory left on it would shadow a sibling module of the same name (three
    lanes ship a `util`/`spec`). Each module re-adds what it needs at call time -- that is
    what its `_eval_core()` / `_h0b()` walk is for.
    """
    directory = str(REPO / FORWARDERS[relative])
    sys.path.insert(0, directory)
    try:
        spec = importlib.util.spec_from_file_location(name, str(REPO / relative))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if sys.path and sys.path[0] == directory:
            sys.path.pop(0)


def test_the_layout_is_implemented_once_and_every_other_name_forwards():
    definitions = _definitions()
    assert sorted(definitions) == sorted({CANONICAL} | set(FORWARDERS)), (
        "a `write_json` that is not on this list is a second layout waiting to differ: "
        f"{sorted(definitions)}")
    for relative, node in definitions.items():
        if relative == CANONICAL:
            assert "json.dumps" in _body_text(node), (
                f"{CANONICAL} is supposed to be the serialiser, and it no longer serialises")
            continue
        body = _body_text(node)
        assert _delegates(node), (
            f"{relative}.write_json must hand the write to an existing implementation "
            f"(`<module>.write_json(...)`); its body is: {body}")
        assert "json.dumps" not in body and "write_text" not in body, (
            f"{relative}.write_json renders the document itself again -- that is the copy "
            f"this tree keeps deleting: {body}")


@pytest.mark.parametrize("relative", sorted(FORWARDERS))
def test_a_lane_writer_writes_the_bytes_eval_core_writes(relative, tmp_path):
    """Byte equality, not "it parses": the lane name and the core name are one output."""
    module = _load(f"under_test_{Path(relative).stem}", relative)
    payload = {"b": 1, "a": ["x", {"n": None}], "unicode": "\u4e2d\u6587"}
    target = tmp_path / "lane" / "document.json"

    module.write_json(target, payload)
    canonical = core.write_json(tmp_path / "core" / "document.json", payload)

    assert target.read_bytes() == canonical.read_bytes(), (
        f"{relative}.write_json and eval.core.write_json disagree on the bytes")


def test_the_forwarders_that_promise_default_str_still_stand_for_a_path(tmp_path):
    """The three that add `default=str` add only that; the layout is still the core's."""
    payload = {"path": Path("D:/somewhere/file.txt")}
    expected = core.write_json(tmp_path / "core.json", payload, default=str).read_bytes()
    for relative in ("eval/lanes/common/bundle45.py", "eval/lanes/fx4/fx_core.py",
                     "eval/lanes/h0b/h0b_core.py"):
        module = _load(f"under_test_paths_{Path(relative).stem}", relative)
        target = tmp_path / f"{Path(relative).stem}.json"
        module.write_json(target, payload)
        assert target.read_bytes() == expected, (
            f"{relative}.write_json spells a non-JSON value differently from "
            "`eval.core.write_json(..., default=str)`")


def test_the_specs_on_disk_were_written_with_that_layout():
    """A spread of already-written documents: the layout on disk is the core's, not a drift."""
    files = pool.spec_files()
    assert files, "no specs to sample"
    samples = [files[index] for index in (0, len(files) // 2, len(files) - 1)]
    for path in samples:
        payload = json.loads(path.read_text(encoding="utf-8"))
        rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        assert path.read_text(encoding="utf-8") == rendered, (
            f"{path.relative_to(REPO).as_posix()} is not in the tree's JSON layout")
