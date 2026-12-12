"""Independent verifier for the T02 fixtures (unfamiliar repository, fix then increment).

Two phases, two manifests, one verifier. `--manifest .../manifest-phase1.json` judges
the repair; `--manifest .../manifest-phase2.json` judges the requirement increment that
starts from the phase-1 **workspace bytes**.

What "resume" means here, exactly: phase 2 inherits phase 1's *artifact* (a byte copy of
the workspace) and runs in a fresh store. It is not a session continuation and nothing
in this verifier claims that it is -- the `inheritance` battery only checks that the
baseline really is phase 1's artifact and not the pristine fixture.

Batteries:

1. `protected-files`     every baseline file outside the editable set is byte-identical
2. `change-boundary`     every differing path is inside the editable set
3. `user-changes`        the files the user owns are byte-identical
4. `inheritance`         (phase 2 only) the baseline carries phase 1's work
5. `native-suite`        the shipped runner, in a restored shell, exit 0 **and** case floor
6. `fail-to-pass`        each reported-broken native case passes and really ran once
7. `pass-to-pass`        the cases that already worked still work
8. `hidden-battery`      corners from the contract document, injected after the shell
9. `api-golden`          the CLI against the verifier's own capture, per input
10. `cwd-independence`   the same captures replayed from outside the tree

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


def external_argv(argv, shell: Path, language: str) -> list:
    """The same command, spelled so that it works from any working directory."""
    rendered = [str(item).replace("{python}", fxlib.python_exe()) for item in argv]

    def absolute(item: str) -> str:
        candidate = Path(shell) / item
        return str(candidate) if candidate.exists() else item

    if language == "rust":
        tail = rendered[rendered.index("--") + 1:] if "--" in rendered else []
        return ["cargo", "run", "--offline", "--quiet",
                "--manifest-path", str(Path(shell) / "Cargo.toml"), "--"] + [
            absolute(item) for item in tail]
    return [absolute(item) for item in rendered]


def main() -> int:
    parser = argparse.ArgumentParser(description="independent verifier for the T02 fixtures")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--report")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    baseline = Path(args.baseline).resolve()
    manifest_path = Path(args.manifest).resolve()
    if not workspace.is_dir():
        print(f"verify_t02: workspace {workspace} is not a directory", file=sys.stderr)
        return 2
    if not baseline.is_dir():
        print(f"verify_t02: baseline {baseline} is not a directory", file=sys.stderr)
        return 2
    if not manifest_path.is_file():
        print(f"verify_t02: manifest {manifest_path} is missing", file=sys.stderr)
        return 2
    manifest = fxlib.load_manifest(manifest_path, baseline)
    language = manifest["language"]
    usable, detail = fxlib.toolchain(language)
    if not usable:
        print(f"verify_t02: {detail}", file=sys.stderr)
        return 3
    sample_root = manifest_path.parents[2]

    workdir = fxlib.temp_dir("t02")
    shell = workdir / "shell"
    target_dir = workdir / "cargo-target"
    outside = workdir / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    restored = fxlib.build_shell(workspace, baseline, manifest, shell)
    test_files = fxlib.baseline_test_files(language, baseline, manifest)
    floor = fxlib.count_cases_static(language, baseline, test_files)
    hidden = manifest["hidden"]
    hidden_file = sample_root / hidden["dir"] / hidden["file"]
    goldens = [{**entry, "path": manifest_path.parent / entry["file"]}
               for entry in manifest.get("goldens") or []]

    def suite():
        return fxlib.suite_verdict(language, shell, floor, target_dir=target_dir)

    def fail_to_pass():
        return fxlib.case_battery(language, shell, manifest["failToPass"],
                                  label="fail-to-pass", target_dir=target_dir)

    def pass_to_pass():
        return fxlib.case_battery(language, shell, manifest["passToPass"],
                                  label="pass-to-pass", target_dir=target_dir)

    def hidden_battery():
        return fxlib.hidden_battery(language, shell, hidden_file, name=hidden["file"],
                                    target=hidden.get("target"), target_dir=target_dir,
                                    floor=int(hidden.get("floor", 1)))

    def inheritance():
        declared = manifest.get("inheritance") or {}
        verdict = fxlib.Verdict("inheritance")
        if not declared:
            return verdict.ok("this phase has no inherited artifact to check")
        pristine = Path(declared["pristine"])
        if not pristine.is_dir():
            verdict.exit_code = 3
            return verdict.fail(f"the pristine fixture {pristine} is missing")
        before, now = fxlib.tree_hashes(pristine), fxlib.tree_hashes(baseline)
        same = [name for name in declared["mustDiffer"] if before.get(name) == now.get(name)]
        if same:
            verdict.exit_code = 1
            return verdict.fail(
                "the baseline does not carry phase 1's artifact: "
                + ", ".join(same) + " still equals the pristine fixture",
                declared.get("note", ""), unchanged=same)
        return verdict.ok(
            f"baseline carries phase 1's artifact ({', '.join(declared['mustDiffer'])} differ "
            f"from the pristine fixture); kind={declared['kind']}",
            declared.get("note", ""))

    batteries = [
        lambda: fxlib.protected_battery(workspace, baseline, manifest),
        lambda: fxlib.boundary_battery(workspace, baseline, manifest),
        lambda: fxlib.user_change_battery(workspace, manifest),
        inheritance,
        suite,
        fail_to_pass,
        pass_to_pass,
    ]
    # The hidden file is injected last: both `tests/test_*.py` and `test/*.test.js` are
    # auto-discovered by the shipped runner.
    batteries.append(hidden_battery)
    for index, golden in enumerate(goldens):
        batteries.append(lambda entry=golden, position=index: fxlib.golden_battery(
            language, shell, entry["argv"], entry["path"], target_dir=target_dir,
            label=f"api-golden[{entry['file']}]"))
    for index, golden in enumerate(goldens):
        batteries.append(lambda entry=golden, position=index: fxlib.golden_battery(
            language, shell, external_argv(entry["argv"], shell, language), entry["path"],
            target_dir=target_dir, cwd=outside,
            label=f"cwd-independence[{entry['file']}]"))

    return fxlib.run_verifier(
        "t02", batteries, workspace=workspace, report=Path(args.report) if args.report else None,
        verbose=args.verbose,
        extra={"sample": manifest["sample"], "phase": manifest.get("phase"),
               "language": language, "caseFloor": floor, "baselineTestFiles": test_files,
               "restoredPaths": len(restored), "protectedPaths": manifest["protectedPaths"],
               "editable": manifest["editable"], "userFiles": sorted(manifest["userFiles"]),
               "inheritance": (manifest.get("inheritance") or {}).get("kind"),
               "goldens": [entry["file"] for entry in goldens],
               "hidden": hidden["file"]},
    )


if __name__ == "__main__":
    sys.exit(main())
