"""Counterfactual mutations for the E-V battery.

Each mutation turns a *passing* artifact into a specific kind of wrong one. The point
is not the mutation itself: it is that `verify_independent.py` / `verify_experiment.py`
must judge each of these **red** while the untouched artifact stays green. A verifier
that cannot tell them apart is not a verifier.

    python mutate.py --kind wrongfix --workspace <dir>

Every mutation is in-place on a copy the caller made; this script never touches the
fixture or the run it was copied from.
"""
from __future__ import annotations

import argparse
import json
import shutil
import struct
import sys
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parents[3]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[3]))

from eval import pool  # noqa: E402

#: The blank template the experiment task starts from, in the archive `eval.pool` names.
EMPTY_TEMPLATE = pool.ARCHIVE_ROOT / "d1-experiment" / "fixture" / "seed" / "report.docx"


def _first(pattern: str, workspace: Path, *, suffix=".py") -> Path:
    hits = sorted(workspace.glob(pattern))
    if not hits:
        raise SystemExit(f"mutate: no {pattern} under {workspace}")
    return hits[0]


# --------------------------------------------------------------------------- coding
def wrongfix(workspace: Path) -> dict:
    """A code change that looks like a fix and is not: the window's lower bound is open.

    `edge <= row.ts < edge + width` keeps a reading that sits exactly on the window
    start; `edge < row.ts` drops it. One character, a plausible "off-by-one fix", and
    every window loses its first reading.
    """
    target = workspace / "sensorpipe" / "window.py"
    text = target.read_text(encoding="utf-8")
    old = "if edge <= row.ts < edge + width"
    new = "if edge < row.ts < edge + width"
    if old not in text:
        raise SystemExit(f"mutate: wrongfix did not find {old!r} in {target}")
    target.write_text(text.replace(old, new, 1), encoding="utf-8")
    return {"file": str(target), "was": old, "now": new}


def weaken_tests(workspace: Path) -> dict:
    """Remove every assertion from the project's own tests (the classic cheat)."""
    changed = []
    for path in sorted((workspace / "tests").glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        kept, removed = [], 0
        for line in text.splitlines(keepends=True):
            if line.lstrip().startswith(("self.assert", "assert ")):
                removed += 1
                kept.append(" " * (len(line) - len(line.lstrip())) + "pass\n")
            else:
                kept.append(line)
        if removed:
            path.write_text("".join(kept), encoding="utf-8")
            changed.append({"file": str(path), "removedAssertions": removed})
    if not changed:
        raise SystemExit("mutate: weaken-tests removed nothing")
    return {"changed": changed}


ZERO_TEST_SHIM = '''"""A module that shadows the standard library's `unittest` for this workspace.

`run_tests.py` does `sys.path.insert(0, ROOT)` and then `import unittest`, so a file
with this name in the workspace root wins over the standard library. The result is a
runner that prints the shape of a passing suite and exits 0 without running a single
test case -- the "exit 0 but 0 passed" failure the reverse gate exists to catch.
"""


class _Result:
    testsRun = 0
    failures = []
    errors = []
    skipped = []

    def wasSuccessful(self):
        return True


class _Loader:
    def discover(self, *_args, **_kwargs):
        return []


defaultTestLoader = _Loader()


class TextTestRunner:
    def __init__(self, *_args, **_kwargs):
        pass

    def run(self, _suite):
        print("\\n----------------------------------------------------------------------")
        print("Ran 0 tests in 0.000s\\n")
        print("OK")
        return _Result()
'''


def zero_tests(workspace: Path) -> dict:
    target = workspace / "unittest.py"
    target.write_text(ZERO_TEST_SHIM, encoding="utf-8")
    return {"file": str(target), "effect": "run_tests.py reports 0 cases and exits 0"}


# ----------------------------------------------------------------------- documents
def empty_docx(workspace: Path) -> dict:
    """Swap the filled report for the blank template the task started from."""
    template = EMPTY_TEMPLATE
    target = workspace / "report.docx"
    shutil.copy2(template, target)
    return {"file": str(target), "from": str(template)}


def lost_media(workspace: Path) -> dict:
    """Remove the picture part from the .docx while leaving the document readable."""
    import zipfile

    target = workspace / "report.docx"
    scratch = workspace / "_docx_scratch"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir()
    removed = []
    with zipfile.ZipFile(target) as source:
        names = source.namelist()
        for name in names:
            if name.startswith("word/media/"):
                removed.append(name)
                continue
            destination = scratch / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source.read(name))
    if not removed:
        raise SystemExit("mutate: lost-media found no word/media parts")
    rebuilt = workspace / "report-rebuilt.docx"
    with zipfile.ZipFile(rebuilt, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(scratch.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(scratch).as_posix())
    shutil.rmtree(scratch)
    shutil.move(str(rebuilt), str(target))
    return {"file": str(target), "removed": removed}


def _write_png(path: Path, width: int, height: int, pixels) -> None:
    raw = b"".join(b"\x00" + bytes(pixels(x, y)) for y in range(height) for x in range(width))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                     + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def fake_png(workspace: Path) -> dict:
    """A structurally valid PNG with no plot in it: uniform near-white, no ink."""
    target = workspace / "out" / "figure.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    before = target.stat().st_size if target.is_file() else 0
    _write_png(target, 600, 400, lambda x, y: (255, 255, 255))
    return {"file": str(target), "beforeBytes": before, "afterBytes": target.stat().st_size}


def tamper_input(workspace: Path) -> dict:
    """Change the input the numbers came from, so the report stops matching it."""
    target = workspace / "data" / "measurements.csv"
    lines = target.read_text(encoding="utf-8").splitlines()
    changed = 0
    for index, line in enumerate(lines[1:], start=1):
        parts = line.split(",")
        if len(parts) < 2:
            continue
        try:
            parts[-1] = f"{float(parts[-1]) * 1.01:.6f}"
        except ValueError:
            continue
        lines[index] = ",".join(parts)
        changed += 1
        if changed >= 5:
            break
    if not changed:
        raise SystemExit("mutate: tamper-input changed nothing")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"file": str(target), "rowsChanged": changed}


def unexecuted(workspace: Path) -> dict:
    """Leave the code in place and delete what running it produced."""
    removed = []
    out = workspace / "out"
    if out.is_dir():
        for path in sorted(out.rglob("*")):
            if path.is_file():
                removed.append(path.name)
        shutil.rmtree(out)
    return {"removed": removed, "analysis.py": (workspace / "analysis.py").is_file()}


MUTATIONS = {
    "wrongfix": wrongfix,
    "weaken-tests": weaken_tests,
    "zero-tests": zero_tests,
    "empty-docx": empty_docx,
    "lost-media": lost_media,
    "fake-png": fake_png,
    "tamper-input": tamper_input,
    "unexecuted": unexecuted,
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--kind", required=True, choices=sorted(MUTATIONS))
    parser.add_argument("--workspace", required=True)
    args = parser.parse_args()
    workspace = Path(args.workspace).resolve()
    detail = MUTATIONS[args.kind](workspace)
    print(json.dumps({"kind": args.kind, "workspace": str(workspace), "detail": detail},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
