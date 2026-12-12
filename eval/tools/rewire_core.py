"""Point every migrated lane's fingerprint function at `eval.core`, keeping its version.

Four lanes grew four copies of "hash this tree". They disagree, so a pin written by one
lane cannot be checked by the next. This replaces each copy with a delegation to the one
implementation, naming the digest version that lane's existing pins were written in — the
lane keeps grading exactly what it graded before, and there is one algorithm in the tree.

Nothing else in a lane is touched: a runner's behaviour, its criteria and its samples are
not up for revision here.
"""
from __future__ import annotations

import re
from pathlib import Path

EVAL = Path(__file__).resolve().parent.parent

HEADER = '''
def _eval_core():
    """The single judge, found by walking up to the directory that owns `core.py`."""
    import sys from_placeholder
'''

HEADER_TEMPLATE = '''
def _eval_core():
    """The single judge, found by walking up to the directory that owns `core.py`."""
    import importlib
    import sys

    for base in Path(__file__).resolve().parents:
        if (base / "core.py").is_file() and (base / "lanes").is_dir():
            if str(base.parent) not in sys.path:
                sys.path.insert(0, str(base.parent))
            return importlib.import_module("eval.core")
    raise ImportError(f"cannot find eval/core.py above {__file__}")

'''

#: module -> [(function name, digest version, extra body lines)]
TARGETS = {
    "lanes/h0b/h0b_core.py": [
        ("tree_fingerprint", "h0b-tree-0", ""),
        ("fingerprint_of", "h0b-tree-0", ""),
    ],
    "lanes/common/fxlib.py": [
        ("tree_digest", "eval-tree-1", ""),
    ],
    "lanes/common/h0c_spec.py": [
        ("tree_fingerprint", "h0b-tree-0", ""),
        ("fingerprint_of", "h0b-tree-0", ""),
    ],
    "lanes/fx3/lib/util.py": [
        ("tree_fingerprint", "fx3-tree-0", ""),
    ],
}


def body_for(name: str, version: str, module_doc: str) -> str:
    if name == "fingerprint_of" and module_doc == "h0b":
        return (
            'def fingerprint_of(source, *, kind: str = "dir", paths=None) -> str:\n'
            '    """A tree, a file or a named subset, hashed by the single judge."""\n'
            f'    return _eval_core().fingerprint_of(source, version="{version}",\n'
            '                                        kind=kind, paths=paths)\n'
        )
    if name == "fingerprint_of":
        return (
            'def fingerprint_of(source) -> str:\n'
            '    """A tree or a file, hashed by the single judge."""\n'
            f'    return _eval_core().fingerprint_of(source, version="{version}")\n'
        )
    return (
        f'def {name}(root) -> str:\n'
        '    """Delegates to `eval.core`: one algorithm, versioned.\n\n'
        f'    `{version}` is the version this lane\'s pins were written in. A frozen version\n'
        '    is kept readable on purpose; see `eval/legacy.py` for what each one got wrong.\n'
        '    """\n'
        f'    return _eval_core().tree_digest(root, version="{version}")\n'
    )


def replace_function(text: str, name: str, replacement: str) -> tuple:
    pattern = re.compile(
        rf"^def {re.escape(name)}\(.*?(?=^def |^class |\Z)", re.MULTILINE | re.DOTALL
    )
    match = pattern.search(text)
    if not match:
        return text, False
    return text[:match.start()] + replacement + "\n" + text[match.end():], True


def main() -> int:
    changed = 0
    for relative, targets in TARGETS.items():
        path = EVAL / relative
        text = path.read_text(encoding="utf-8")
        module_doc = "h0b" if "h0b" in relative else "other"
        touched = []
        for name, version, _extra in targets:
            text, ok = replace_function(text, name, body_for(name, version, module_doc))
            if ok:
                touched.append(name)
        if "_eval_core()" in text and "def _eval_core()" not in text:
            anchor = text.find("\n\n\n")
            head = text[:anchor] if anchor > 0 else ""
            rest = text[anchor:] if anchor > 0 else text
            text = head + "\n" + HEADER_TEMPLATE + rest.lstrip("\n")
        if touched:
            path.write_text(text, encoding="utf-8")
            changed += 1
            print(f"{relative}: rewired {touched}")
    print(f"modules changed: {changed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
