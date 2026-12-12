"""`<job>/manifest.json`: one statement about a fixture job, written in one place.

T07 and T08 build the same artifact for the same reader — somebody holding a job directory,
asking what it is and whether its workspace still hashes to what the lane pinned. So they
write it through this module rather than each spelling the JSON in its own generator; a
second copy of these three fields is how the two scenarios would drift apart without anybody
deciding to.

What it says: the sample's name, the axis its `kind` names, and the digest of the
`workspace/` tree (the only part the runner copies into a run).

What it deliberately does not say
---------------------------------
`builtAt` was a clock reading. It moved on every rebuild of an unchanged corpus and took
`fixture.fingerprint` with it, so the pin meant "when the generator last ran" instead of
"these are the bytes the samples grade against", and `make_specs.py --check` went red for
nothing anyone could act on.

`jobFingerprint` (T07 carried one) was a digest of the directory *containing* this file. A
file cannot carry the digest of the tree it sits in: the value was computed before the file
was written, so it described the previous build's tree, matched nothing on disk, and
re-derived differently on every run — the same class of defect as `builtAt`, spelled as a
digest. The whole-job pin belongs where a reader can compare it against a tree without the
tree having to agree with itself: the spec's `fixture.fingerprint`, derived by
`fixturegen/make_specs.py` over a job tree that now moves only when a file in it moves.
"""
from __future__ import annotations

from pathlib import Path

import util


def write(job: Path, sample: str, kind: str) -> None:
    """Write `job/manifest.json` for `sample`, classified by `kind`.

    `kind` is the scenario's own classifier, not a second opinion: T08 passes the oracle's
    `kind` (`normal` / `fault` / `search`) and T07 passes the capability its six samples are
    split by (`supported` / `unknown` / `unsupported`).
    """
    job = Path(job)
    util.write_json(job / "manifest.json", {
        "sample": sample, "kind": kind,
        "workspaceFingerprint": util.tree_fingerprint(job / "workspace")})
