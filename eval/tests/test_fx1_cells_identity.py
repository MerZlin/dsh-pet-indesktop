"""The FX1 cell scoreboard has to say which bytes the cells were judged on.

47 cells judged by python verifiers look self-contained -- the verifiers read a fixture and
a workspace -- but the run is still a fact about *this machine, this tree, this build*, and
the scoreboard is where a later reader asks "which build was this?". It used to say nothing:
the only identity in the bundle was `eval/runner.py`'s own `bundle.identity()`, written by
the caller, which meant the lane answered a question about itself by pointing at somebody
else's note.

`harnessBinary` / `harnessSha256` now come from `eval/harness_identity.py` -- the same call
fx3's scoreboard makes, so the two lanes produce comparable numbers instead of two
spellings of the same fact (bare hex vs `sha256:` prefix was exactly how H0 grew two
incomparable tree hashes).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from eval import core, harness_identity, pool

REPO = pool.REPO_ROOT
FX1 = REPO / "eval" / "lanes" / "fx1"
RUN_CELLS = FX1 / "run_cells.py"

#: One cell, so the identity assertions cost a second rather than the whole matrix.
ONE_CELL = "RG-zerocase-shape"


def _read(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def test_the_cell_scoreboard_names_the_binary_and_its_digest(tmp_path):
    completed = subprocess.run(
        [sys.executable, str(RUN_CELLS), f"--only={ONE_CELL}",
         f"--out={tmp_path / 'cells'}", f"--scoreboard={tmp_path / 'scoreboard.json'}"],
        cwd=str(FX1), capture_output=True, text=True, encoding="utf-8", timeout=600)
    assert completed.returncode == 0, (f"rc={completed.returncode}\n"
                                       f"stdout={completed.stdout[-1500:]}\n"
                                       f"stderr={completed.stderr[-1500:]}")

    scoreboard = _read(tmp_path / "scoreboard.json")
    identity = harness_identity.identity()

    assert scoreboard.get("harnessBinary") == identity["harnessBinary"], (
        "the scoreboard does not say which binary the cells stood on: "
        + json.dumps(sorted(scoreboard), ensure_ascii=False))
    assert scoreboard.get("harnessSha256") == identity["harnessSha256"], (
        f"the scoreboard's digest {scoreboard.get('harnessSha256')!r} is not the digest of "
        f"the bytes on disk ({identity['harnessSha256']!r})")
    assert scoreboard["harnessSha256"] == core.sha256_file(identity["harnessBinary"]), (
        "the digest must be the file's own bytes, not a value copied from a document")


def test_the_two_lanes_write_the_same_shape_of_identity():
    """One implementation, two scoreboards: a reader can compare them without a converter."""
    identity = harness_identity.identity()
    assert re.match(core.PIN_PATTERN, identity["harnessSha256"]), (
        "the shared identity must be written in the spelling every pin uses "
        f"(`sha256:<64 hex>`), not {identity['harnessSha256']!r}")

    source = RUN_CELLS.read_text(encoding="utf-8")
    assert "harness_identity.identity()" in source, (
        "fx1 must take the digest from eval/harness_identity.py, not from a second copy of "
        "the hashing rule")

    fx3 = REPO / "eval" / "lanes" / "fx3"
    for path in (fx3 / "selftest.py", fx3 / "fx3_plan.py", fx3 / "probes" / "smoke.py"):
        text = path.read_text(encoding="utf-8")
        assert "harness_identity" in text, f"{path.name} grew its own identity call again"
