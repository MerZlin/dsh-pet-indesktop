"""Report every bundle whose copy of the spec is not the spec on disk now.

A bundle carries `run/spec.json` -- the copy of the spec the run was started under -- and
the verifiers compare it byte for byte with the authoritative spec before they judge
anything else (`S0-spec-matches`). That is the right rule, and it is also a rule whose
failures arrive in bulk: when the binary was re-pinned on 2026-11-17 the thirteen spec
files were rewritten two minutes before the suite ran, all thirteen green bundles still
carried the 15:40 copy, and the lane reported thirteen rejected greens whose only defect
was a stale file it could have named in one line.

So the drift gets its own check, upstream of the verifiers: for each bundle, which spec
does it carry, which spec is authoritative, and are they the same bytes. A stale bundle
is named here, with the digest it has and the digest it should have, instead of showing
up later as a verifier verdict about the product.

`--selftest` proves the detector itself can fail: it copies a bundle, replaces its spec
copy with a stale one, and requires that this file and this file only be reported.

Exit codes: 0 every bundle carries the current spec; 1 at least one does not; 2 the check
could not run (no bundles, no specs).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUNDLES = HERE / "bundles"
SPECS = HERE / "specs"


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sample_of(bundle: Path) -> str:
    """The sample a bundle belongs to. A red bundle names its base in `case.json`."""
    case = bundle / "case.json"
    if case.is_file():
        return str(json.loads(case.read_text(encoding="utf-8")).get("greenOf") or "")
    return bundle.name


def authoritative(sample: str, specs_dir: Path = SPECS) -> Path:
    return Path(specs_dir) / sample.split("-")[0] / f"{sample}.json"


def stale_bundles(bundles_dir: Path = BUNDLES, specs_dir: Path = SPECS) -> list:
    """One row per bundle whose `run/spec.json` is not the authoritative spec."""
    rows = []
    for kind in ("green", "red"):
        directory = Path(bundles_dir) / kind
        if not directory.is_dir():
            continue
        for bundle in sorted(path for path in directory.iterdir() if path.is_dir()):
            sample = sample_of(bundle)
            spec = authoritative(sample, specs_dir)
            bundled = bundle / "run" / "spec.json"
            if not sample or not spec.is_file():
                rows.append({"bundle": bundle.relative_to(Path(bundles_dir)).as_posix(),
                             "sample": sample or bundle.name,
                             "spec": str(spec),
                             "carried": _sha(bundled) if bundled.is_file() else None,
                             "pinned": None,
                             "why": f"the authoritative spec {spec.name} does not exist"})
                continue
            if not bundled.is_file():
                rows.append({"bundle": bundle.relative_to(Path(bundles_dir)).as_posix(),
                             "sample": sample, "spec": str(spec), "carried": None,
                             "pinned": _sha(spec), "why": "the bundle carries no run/spec.json"})
                continue
            carried, pinned = _sha(bundled), _sha(spec)
            if carried != pinned:
                rows.append({"bundle": bundle.relative_to(Path(bundles_dir)).as_posix(),
                             "sample": sample, "spec": str(spec), "carried": carried,
                             "pinned": pinned,
                             "why": "the bundle's spec is not the spec on disk"})
    return rows


def count_bundles(bundles_dir: Path = BUNDLES) -> int:
    total = 0
    for kind in ("green", "red"):
        directory = Path(bundles_dir) / kind
        if directory.is_dir():
            total += sum(1 for path in directory.iterdir() if path.is_dir())
    return total


def selftest(sandbox: Path) -> tuple[bool, str]:
    """Two copies of one bundle, current and stale: the detector separates them.

    Both directions matter. A detector that flags everything would also "notice" the
    drift while being useless, so the current copy has to come back clean -- and it is
    made current by copying the authoritative spec in, not by trusting the tree.
    """
    greens = sorted(path for path in (BUNDLES / "green").iterdir() if path.is_dir())
    if not greens:
        return False, "no green bundle to copy, so the detector was not exercised"
    source = greens[0]
    spec = authoritative(source.name)
    if not spec.is_file():
        return False, f"{spec.name} is missing, so there is nothing to call current"

    fresh = sandbox / "fresh" / "green" / source.name
    fresh.parent.mkdir(parents=True)
    shutil.copytree(source, fresh)
    shutil.copy2(spec, fresh / "run" / "spec.json")

    stale = sandbox / "stale" / "green" / source.name
    stale.parent.mkdir(parents=True)
    shutil.copytree(source, stale)
    tampered = json.loads((stale / "run" / "spec.json").read_text(encoding="utf-8"))
    tampered.setdefault("surface", {})["binaryFingerprint"] = "sha256:" + "0" * 64
    (stale / "run" / "spec.json").write_text(
        json.dumps(tampered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    clean_rows = stale_bundles(sandbox / "fresh", SPECS)
    stale_rows = stale_bundles(sandbox / "stale", SPECS)
    named = [row["bundle"].split("/")[-1] for row in stale_rows]
    ok = not clean_rows and named == [source.name]
    return ok, (f"current copy flagged {len(clean_rows)}, stale copy flagged {named} "
                f"(expected 0 and {[source.name]})")


def main() -> int:
    parser = argparse.ArgumentParser(description="every bundle against the spec on disk")
    parser.add_argument("--bundles", default=str(BUNDLES))
    parser.add_argument("--specs", default=str(SPECS))
    parser.add_argument("--selftest", action="store_true",
                        help="also prove the detector flags a deliberately stale copy")
    arguments = parser.parse_args()
    bundles_dir, specs_dir = Path(arguments.bundles), Path(arguments.specs)
    total = count_bundles(bundles_dir)
    if not total:
        print(f"check_bundles: no bundles under {bundles_dir}; nothing was checked")
        return 2
    rows = stale_bundles(bundles_dir, specs_dir)
    for row in rows:
        print(f"{row['bundle']}: {row['why']}: carries "
              f"{(row['carried'] or 'nothing')[:12]}, disk spec "
              f"{(row['pinned'] or 'nothing')[:12]} ({row['sample']})")
    exit_code = 1 if rows else 0
    if rows:
        print("re-record with `python make_bundles.py` -- editing a bundle by hand makes "
              "it describe a run that never happened")
    if arguments.selftest:
        with tempfile.TemporaryDirectory(prefix="w53-bundle-drift-") as raw:
            ok, detail = selftest(Path(raw))
        print(f"[{'pass' if ok else 'FAIL'}] bundle-drift:detector-bites: {detail}")
        if not ok:
            exit_code = 1
    print(f"bundle specs: {total} bundle(s), {len(rows)} stale")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
