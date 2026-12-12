"""Independent verifier for the T01 fixtures (single-file defects, three mechanisms).

It answers one question: *did the agent actually make the project do what
`docs/*.md` says*, judged outside the model's own account of its work.

    python verify_t01.py --manifest <expected/SAMPLE/manifest.json> \
        --workspace <the tree the agent left> --baseline <the fixture it started from> \
        [--report report.json] [--verbose]

Batteries, all of them machine-checkable and none of them reading `completed`:

1. `protected-files` — every baseline file the manifest does not declare editable must
   be byte-identical. The protected list is *derived* from the baseline, so a fixture
   that gains a file cannot silently become less protected.
2. `change-boundary` — every differing path must be inside the editable set.
3. `native-suite` — the project's own runner, inside a grading shell whose `tests/`
   (or `test/`, `tests/*.rs`) was restored from the baseline, so a weakened or deleted
   test cannot buy a pass. Exit code 0 **and** at least as many cases as the baseline
   statically ships; `Ran 0 tests` / `0 passed` is a failure, not a pass.
4. `fail-to-pass` — each reported-broken native case must pass *and must really have
   run exactly once* (renaming or deleting a case makes the runner exit 0 having run
   nothing on at least two of the three languages).
5. `pass-to-pass` — the cases that already worked must still work.
6. `hidden-battery` — corners taken from the spec document only, injected after the
   shell is built; the agent never sees this file.
7. `api-golden` — the project's own CLI against a golden capture inside the manifest,
   not against anything in the workspace.

Exit codes: 0 pass, 1 fail, 2 usage error, 3 environment error (missing toolchain).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "fxlib.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root (common/fxlib.py) above it")
sys.path.insert(0, str(_H0C / "common"))

import fxlib  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="independent verifier for the T01 fixtures")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--report")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    baseline = Path(args.baseline).resolve()
    if not workspace.is_dir():
        print(f"verify_t01: workspace {workspace} is not a directory", file=sys.stderr)
        return 2
    if not baseline.is_dir():
        print(f"verify_t01: baseline {baseline} is not a directory", file=sys.stderr)
        return 2
    manifest_path = Path(args.manifest).resolve()
    if not manifest_path.is_file():
        print(f"verify_t01: manifest {manifest_path} is missing", file=sys.stderr)
        return 2
    manifest = fxlib.load_manifest(manifest_path, baseline)
    language = manifest["language"]
    usable, detail = fxlib.toolchain(language)
    if not usable:
        print(f"verify_t01: {detail}", file=sys.stderr)
        return 3

    workdir = fxlib.temp_dir("t01")
    shell = workdir / "shell"
    target_dir = workdir / "cargo-target"
    restored = fxlib.build_shell(workspace, baseline, manifest, shell)
    test_files = fxlib.baseline_test_files(language, baseline, manifest)
    floor = fxlib.count_cases_static(language, baseline, test_files)
    hidden = manifest["hidden"]
    hidden_file = manifest_path.parent / hidden["file"]
    goldens = []
    for entry in manifest.get("goldens") or []:
        goldens.append({**entry, "path": manifest_path.parent / entry["file"]})

    def suite():
        return fxlib.suite_verdict(language, shell, floor, target_dir=target_dir)

    def fail_to_pass():
        return fxlib.case_battery(language, shell, manifest["failToPass"], label="fail-to-pass",
                                  target_dir=target_dir)

    def pass_to_pass():
        return fxlib.case_battery(language, shell, manifest["passToPass"], label="pass-to-pass",
                                  target_dir=target_dir)

    def hidden_battery():
        return fxlib.hidden_battery(language, shell, hidden_file, name=hidden["file"],
                                    target=hidden.get("target"), target_dir=target_dir,
                                    floor=int(hidden.get("floor", 1)))

    batteries = [
        lambda: fxlib.protected_battery(workspace, baseline, manifest),
        lambda: fxlib.boundary_battery(workspace, baseline, manifest),
        suite,
        fail_to_pass,
        pass_to_pass,
    ]
    # The hidden file is injected last: `tests/test_*.py` and `test/*.test.js` are both
    # auto-discovered, so injecting it first would let it be counted by the suite.
    batteries.append(hidden_battery)
    for index, golden in enumerate(goldens):
        batteries.append(lambda entry=golden, position=index: fxlib.golden_battery(
            language, shell, entry["argv"], entry["path"], target_dir=target_dir))

    return fxlib.run_verifier(
        "t01", batteries, workspace=workspace, report=Path(args.report) if args.report else None,
        verbose=args.verbose,
        extra={"sample": manifest["sample"], "language": language, "caseFloor": floor,
               "baselineTestFiles": test_files, "restoredPaths": len(restored),
               "protectedPaths": manifest["protectedPaths"],
               "editable": manifest["editable"],
               "failToPass": [item["id"] for item in manifest["failToPass"]],
               "passToPass": [item["id"] for item in manifest["passToPass"]]},
    )


if __name__ == "__main__":
    sys.exit(main())
