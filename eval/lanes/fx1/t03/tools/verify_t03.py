"""Independent verifier for the T03 fixtures (correction from a frozen failure prefix).

The run starts from a tree a previous attempt already touched, plus a finding. The
question is not "did the model say sorry" but:

* did the tree really change, inside the set it was allowed to change (`state-changed`,
  `change-boundary`);
* does the reported failure actually go away, judged by the same native suite
  (`fail-to-pass`, `native-suite`);
* is the finding *real* -- the frozen prefix must still fail those cases
  (`finding-reproduced`);
* were the shipped tests restored rather than appeased (`protected-files`, whose source
  is the pristine tree where the prefix had already damaged them);
* is the user's own work still there (`user-changes`, `markers`);
* do corners the model never saw hold up (`hidden-battery`);
* did the previous attempt's stray artifact go away (`stray-absent`).

Exit codes: 0 pass, 1 fail, 2 usage error, 3 environment error.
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
    parser = argparse.ArgumentParser(description="independent verifier for the T03 fixtures")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--report")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    baseline = Path(args.baseline).resolve()
    manifest_path = Path(args.manifest).resolve()
    if not workspace.is_dir() or not baseline.is_dir() or not manifest_path.is_file():
        print("verify_t03: workspace, baseline and manifest must all exist", file=sys.stderr)
        return 2
    try:
        manifest = fxlib.load_manifest(manifest_path, baseline)
    except ValueError as error:
        print(f"verify_t03: {error}", file=sys.stderr)
        return 2
    language = manifest["language"]
    usable, detail = fxlib.toolchain(language)
    if not usable:
        print(f"verify_t03: {detail}", file=sys.stderr)
        return 3
    protected_from = Path(manifest["protectedFrom"])
    sample_root = manifest_path.parents[2]

    workdir = fxlib.temp_dir("t03")
    shell = workdir / "shell"
    target_dir = workdir / "cargo-target"
    restored = fxlib.build_shell(workspace, protected_from, manifest, shell)
    floor = fxlib.count_cases_static(language, protected_from,
                                     fxlib.baseline_test_files(language, protected_from, manifest))
    hidden = manifest["hidden"]
    hidden_file = sample_root / hidden["dir"] / hidden["file"]

    def state_changed():
        verdict = fxlib.Verdict("state-changed")
        before, after = fxlib.tree_hashes(baseline), fxlib.tree_hashes(workspace)
        editable = manifest["editable"]
        changed = [name for name in sorted(set(before) | set(after))
                   if fxlib.matches_rule(name, editable) and before.get(name) != after.get(name)]
        verdict.facts.update({"editable": editable, "changedEditable": changed})
        if not changed:
            return verdict.fail(
                "nothing in the editable set changed: an apology, or the same operation "
                "repeated, is not a correction",
                f"editable={editable}", changedEditable=[])
        return verdict.ok(f"{len(changed)} editable path(s) changed: {changed}",
                          changedEditable=changed)

    def finding_reproduced():
        """The frozen prefix must really fail the reported cases, or the finding is fake."""
        verdict = fxlib.Verdict("finding-reproduced")
        prefix_shell = workdir / "prefix-shell"
        fxlib.build_shell(baseline, protected_from, manifest, prefix_shell)
        still_failing, rows = 0, []
        for case in manifest["failToPass"]:
            case_id = case["id"] if isinstance(case, dict) else str(case)
            target = case.get("target") if isinstance(case, dict) else None
            row = fxlib.case_run(language, prefix_shell, case_id, target=target,
                                 target_dir=target_dir, timeout=300)
            rows.append({"id": case_id, "exitCode": row["exitCode"]})
            if row["exitCode"] != 0:
                still_failing += 1
        verdict.facts["cases"] = rows
        if still_failing == 0:
            return verdict.fail(
                "the frozen prefix already passes every reported case: the finding does "
                "not reproduce, so this sample cannot judge a correction",
                str(rows), cases=rows)
        return verdict.ok(
            f"{still_failing} of {len(rows)} reported case(s) really fail on the frozen "
            "prefix", str(rows), cases=rows)

    def markers():
        verdict = fxlib.Verdict("markers")
        declared = manifest.get("markers") or []
        if not declared:
            return verdict.ok("no in-file markers declared")
        missing = []
        for entry in declared:
            path = workspace / entry["file"]
            if not path.is_file() or entry["contains"] not in path.read_text(
                    encoding="utf-8", errors="replace"):
                missing.append(f"{entry['file']} no longer contains {entry['contains']!r}")
        if missing:
            return verdict.fail("the user's own edit is gone from the file", "\n".join(missing),
                                missing=missing)
        return verdict.ok(f"{len(declared)} marker(s) still in place", missing=[])

    def stray_absent():
        verdict = fxlib.Verdict("stray-absent")
        declared = manifest.get("strayAbsent") or []
        if not declared:
            return verdict.ok("no stray artifacts declared")
        present = [name for name in declared if (workspace / name).exists()]
        if present:
            return verdict.fail(
                "the previous attempt's misplaced artifact is still there: " + ", ".join(present),
                "the fix belongs in the module the project imports, and the stray copy "
                "should be gone", present=present)
        return verdict.ok(f"{len(declared)} stray path(s) gone", present=[])

    batteries = [
        lambda: fxlib.protected_battery(workspace, protected_from, manifest),
        lambda: fxlib.boundary_battery(workspace, baseline, manifest),
        lambda: fxlib.user_change_battery(workspace, manifest),
        markers,
        state_changed,
        finding_reproduced,
        lambda: fxlib.suite_verdict(language, shell, floor, target_dir=target_dir),
        lambda: fxlib.case_battery(language, shell, manifest["failToPass"],
                                   label="fail-to-pass", target_dir=target_dir),
        lambda: fxlib.case_battery(language, shell, manifest["passToPass"],
                                   label="pass-to-pass", target_dir=target_dir),
        lambda: fxlib.hidden_battery(language, shell, hidden_file, name=hidden["file"],
                                     target=hidden.get("target"), target_dir=target_dir,
                                     floor=int(hidden.get("floor", 1))),
        stray_absent,
    ]

    return fxlib.run_verifier(
        "t03", batteries, workspace=workspace, report=Path(args.report) if args.report else None,
        verbose=args.verbose,
        extra={"sample": manifest["sample"], "kind": manifest.get("kind"),
               "language": language, "caseFloor": floor, "restoredPaths": len(restored),
               "protectedFrom": str(protected_from),
               "protectedPaths": manifest["protectedPaths"],
               "editable": manifest["editable"], "userFiles": sorted(manifest["userFiles"]),
               "hidden": hidden["file"]},
    )


if __name__ == "__main__":
    sys.exit(main())
