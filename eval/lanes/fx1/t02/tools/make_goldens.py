"""Capture the T02 golden outputs from the reference trees, once, reproducibly.

Each capture is `{command, working tree, output file}`. Running this script is the only
way a golden changes, and the command it used is written next to it in `PROVENANCE.md`,
so a reader can re-run the capture instead of trusting a number.

What it writes:

* `t02/fixtures/<sample>/expected/cli-*`   the capture the shipped suite compares against
* `t02/reference/<sample>/phase2/expected/cli-*`  the same file after the phase-2 change
* `t02/expected/<sample>/golden-*.txt`     the verifier's own copies, both phases

    python make_goldens.py [--check]

`--check` re-captures into a temporary tree and compares instead of writing: a golden
that no longer matches its own reference is a defect, not something to accept.
"""
from __future__ import annotations

import argparse
import difflib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "fxlib.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root (common/fxlib.py) above it")
sys.path.insert(0, str(_H0C / "common"))

import fxlib  # noqa: E402

T02 = HERE.parent

#: sample -> capture table. `repo` names the file that also lives inside the repository
#: (and therefore may be edited by the agent in phase 2).
CAPTURES = {
    "t02py-textstat": {
        "phase1": [
            {"name": "golden-p1-one.txt", "argv": ["{python}", "cli.py", "--json", "data/one.txt"],
             "repo": "expected/cli-sample.json"},
            {"name": "golden-p1-extra.txt", "argv": ["{python}", "cli.py", "--json", "data/extra.txt"]},
        ],
        "phase2": [
            {"name": "golden-p2-one.txt", "argv": ["{python}", "cli.py", "--json", "data/one.txt"],
             "repo": "expected/cli-sample.json"},
            {"name": "golden-p2-extra-top4.txt",
             "argv": ["{python}", "cli.py", "--json", "--top", "4", "data/extra.txt"]},
        ],
    },
    "t02node-ranges": {
        "phase1": [
            {"name": "golden-p1-ranges.txt",
             "argv": ["node", "bin/cli.js", "--json", "data/ranges.json"],
             "repo": "expected/cli-ranges.json"},
            {"name": "golden-p1-extra.txt",
             "argv": ["node", "bin/cli.js", "--json", "data/extra.json"]},
        ],
        "phase2": [
            {"name": "golden-p2-ranges.txt",
             "argv": ["node", "bin/cli.js", "--json", "data/ranges.json"],
             "repo": "expected/cli-ranges.json"},
            {"name": "golden-p2-extra.txt",
             "argv": ["node", "bin/cli.js", "--json", "--gaps", "0:110", "data/extra.json"]},
        ],
    },
    "t02rs-unitconv": {
        "phase1": [
            {"name": "golden-p1-sample.txt", "argv": ["cargo", "run", "--offline", "--quiet", "--",
                                                      "data/sample.txt"],
             "repo": "expected/cli-sample.txt"},
            {"name": "golden-p1-extra.txt", "argv": ["cargo", "run", "--offline", "--quiet", "--",
                                                     "data/extra.txt"]},
        ],
        "phase2": [
            {"name": "golden-p2-sample.txt", "argv": ["cargo", "run", "--offline", "--quiet", "--",
                                                      "data/sample.txt"],
             "repo": "expected/cli-sample.txt"},
            {"name": "golden-p2-extra.txt", "argv": ["cargo", "run", "--offline", "--quiet", "--",
                                                     "--decimals", "2", "data/extra.txt"]},
        ],
    },
}

#: Which overlay trees make up each phase's reference tree, in order.
OVERLAYS = {
    "phase1": ["phase1"],
    "phase2": ["phase1", "phase2"],
}


def materialise(sample: str, phase: str, dest: Path) -> list:
    fxlib.copy_tree(T02 / "fixtures" / sample, dest)
    applied = []
    for part in OVERLAYS[phase]:
        source = T02 / "reference" / sample / part
        if not source.is_dir():
            raise SystemExit(f"make_goldens: {source} is missing")
        for path in sorted(source.rglob("*")):
            if not path.is_file():
                continue
            target = dest / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
            applied.append(path.relative_to(source).as_posix())
    return applied


def capture(sample: str, entry: dict, workdir: Path) -> tuple:
    language = "rust" if sample.startswith("t02rs") else (
        "node" if sample.startswith("t02node") else "python")
    env = {}
    argv = [str(item).replace("{python}", fxlib.python_exe()) for item in entry["argv"]]
    if language == "rust":
        env = {"CARGO_NET_OFFLINE": "true", "CARGO_TERM_COLOR": "never",
               "CARGO_TARGET_DIR": str(workdir.parent / "cargo-target")}
    result = fxlib.run(argv, cwd=workdir, timeout=600, env=env)
    return result, argv


def main() -> int:
    parser = argparse.ArgumentParser(description="capture the T02 goldens")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    workroot = fxlib.temp_dir("goldens")
    problems = []
    provenance = ["# Golden provenance", "",
                  "Produced by `h0c/make_goldens.py`; each row is the real command and the",
                  "reference tree it ran in. `--check` re-runs every capture.", ""]
    try:
        for sample, phases in CAPTURES.items():
            for phase, entries in phases.items():
                tree = workroot / sample / phase
                applied = materialise(sample, phase, tree)
                provenance.append(f"## {sample} / {phase}")
                provenance.append("")
                provenance.append(f"overlay: {', '.join(applied)}")
                provenance.append("")
                for entry in entries:
                    result, argv = capture(sample, entry, tree)
                    text = fxlib.normalize_newlines(result["stdout"])
                    targets = [T02 / "expected" / sample / entry["name"]]
                    if entry.get("repo"):
                        if phase == "phase1":
                            targets.append(T02 / "fixtures" / sample / entry["repo"])
                        else:
                            targets.append(T02 / "reference" / sample / "phase2" / entry["repo"])
                    provenance.append(f"* `{entry['name']}` <- `{' '.join(argv)}` (exit "
                                      f"{result['exitCode']})")
                    if result["exitCode"] != 0:
                        problems.append(f"{sample}/{phase}/{entry['name']}: the capture command "
                                        f"exited {result['exitCode']}: "
                                        f"{(result['stderr'] or '')[-300:]}")
                        continue
                    for target in targets:
                        if args.check:
                            if not target.is_file():
                                problems.append(f"{target} is missing")
                                continue
                            current = fxlib.normalize_newlines(
                                target.read_text(encoding="utf-8"))
                            if current != text:
                                diff = "\n".join(list(difflib.unified_diff(
                                    current.splitlines(), text.splitlines(),
                                    fromfile=str(target), tofile="captured", lineterm=""))[:20])
                                problems.append(f"{target} drifted:\n{diff}")
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_text(text, encoding="utf-8")
                provenance.append("")
    finally:
        import shutil
        shutil.rmtree(workroot, ignore_errors=True)
    (T02 / "expected" / "PROVENANCE.md").write_text("\n".join(provenance) + "\n", encoding="utf-8")
    for problem in problems:
        print(f"  [PROBLEM] {problem}")
    print(f"goldens: {sum(len(v) for p in CAPTURES.values() for v in p.values())} capture(s), "
          f"{len(problems)} problem(s)")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
