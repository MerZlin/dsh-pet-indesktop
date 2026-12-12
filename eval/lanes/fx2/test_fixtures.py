"""Properties of the nine FX2 specs that `--dry-run` used to report as "all fine".

Three of them were false passes, and a false pass in the pin layer is worse than a red
verdict: the whole point of `pins()` is to refuse a spec whose fixture, task text or
verifier is not the bytes the spec names.

    C1  a missing task text is stale, never "absent == absent"
    C2  the literal string "absent" is not a fingerprint, so it cannot be pinned
    C3  all nine specs are pin-clean against the tree on disk
    C4  every task text exists, is non-empty, and is the text `edits.py` describes

Zero processes are started and no provider is contacted; this test reads files.

    python test_fixtures.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _h0c_root() -> Path:
    for base in (HERE, *HERE.parents):
        if (base / "common" / "h0c_spec.py").is_file() and (base / "h0b").is_dir():
            return base
    raise SystemExit(f"{__file__}: cannot find the h0c root above {HERE}")


H0C = _h0c_root()
sys.path.insert(0, str(H0C / "common"))

import h0c_spec  # noqa: E402

T05 = HERE / "t05"
SAMPLES = ("body", "table", "media")


def spec_paths() -> list:
    paths = []
    for scenario in ("t04", "t05", "t06"):
        paths.extend(sorted((HERE / scenario / "specs").glob("*.json")))
    return paths


def template_spec(task_path: Path, pinned: str) -> dict:
    """A spec that names a task text which may or may not exist."""
    fixture = HERE / "t05" / "seeds" / "body"
    verifier = HERE / "t05" / "verify_t05.py"
    return {
        "specVersion": h0c_spec.SPEC_VERSION,
        "scenario": "T05",
        "sample": "body",
        "attempt": "attempt-1",
        "label": "pin-probe",
        "fixture": {"source": str(fixture), "kind": "dir",
                    "fingerprint": h0c_spec.fingerprint_of(fixture)},
        "taskText": {"path": str(task_path), "sha256": pinned},
        "oracle": {"kind": "verifier", "path": str(verifier),
                   "fingerprint": h0c_spec.fingerprint_of(verifier),
                   "command": ["{python}", str(verifier), "--sample", "body",
                               "--seed", str(fixture), "--workspace", "{workspace}"],
                   "expectExitCode": 0},
        "executionSurface": {},
        "allowedPaths": [],
        "boundaries": {},
        "budgets": {},
        "terminalExpectations": {"normal": {"must": []}},
        "criteria": [{"id": "U1", "title": "probe", "judgedBy": verifier.name}],
        "retainedSet": ["probe"],
        "artifacts": {},
        "counterexamples": [],
        "dryRun": {},
    }


def check_missing_task_text_is_stale() -> str:
    """C1: the file is gone, so the pin cannot hold -- not even when both sides say
    `absent`, which is what the old comparison did."""
    with tempfile.TemporaryDirectory(prefix="fx2-pin-") as scratch:
        missing = Path(scratch) / "TASK.md"
        spec = h0c_spec.ScenarioSpec("probe.json", template_spec(missing, "absent"))
        stale = spec.stale_pins()
        whats = [row["what"] for row in stale]
        if "taskText" not in whats:
            return (f"a spec whose task text is missing is reported clean: "
                    f"pins={[(row['what'], row['pinned'], row['actual'], row['ok']) for row in spec.pins()]}")
        return ""


def check_absent_is_not_a_fingerprint() -> str:
    """C2: pinning the word `absent` is not pinning anything."""
    with tempfile.TemporaryDirectory(prefix="fx2-pin-") as scratch:
        present = Path(scratch) / "TASK.md"
        present.write_text("# task\ntext\n", encoding="utf-8")
        spec = h0c_spec.ScenarioSpec("probe.json", template_spec(present, "absent"))
        stale = [row for row in spec.stale_pins() if row["what"] == "taskText"]
        if not stale:
            return "the literal pin 'absent' is accepted although the task text exists"
        return ""


def check_all_specs_pin_clean() -> str:
    """C3: nine specs, no stale pin. Before the repin this failed on all nine: the
    verifiers were edited after the specs were written."""
    stale_rows = []
    for path in spec_paths():
        spec = h0c_spec.load(path)
        for row in spec.stale_pins():
            stale_rows.append(f"{path.name}:{row['what']} pinned {row['pinned']} "
                              f"actual {row['actual']}")
    if stale_rows:
        return f"{len(stale_rows)} stale pin(s): " + "; ".join(stale_rows[:4])
    return ""


def check_task_texts_match_edits() -> str:
    """C4: the task text is what the sample asks for, read from `edits.py`.

    `t05/edits.py` is the authority the verifier derives its expectation from, so a task
    text that does not name the same replacements, inserts, cell fill and protected line
    is a task text for a different sample (or, as it was, no task text at all).
    """
    sys.path.insert(0, str(T05))
    import edits  # noqa: E402

    problems = []
    for sample in SAMPLES:
        task = T05 / "seeds" / sample / "TASK.md"
        if not task.is_file():
            problems.append(f"{sample}: no TASK.md")
            continue
        text = task.read_text(encoding="utf-8")
        if len(text.strip()) < 200:
            problems.append(f"{sample}: TASK.md is {len(text)} chars, too short to be a task")
        spec = edits.SAMPLES[sample]
        needed = [edit["old"] for edit in spec["replacements"]]
        needed += [edit["new"] for edit in spec["replacements"]]
        needed += [insert["after"] for insert in spec["inserts"]]
        needed += [insert["text"] for insert in spec["inserts"]]
        needed += [fill["label"] for fill in spec["cellFills"]]
        needed += [fill["text"] for fill in spec["cellFills"]]
        needed += [spec["document"], spec["protected"]]
        for item in needed:
            if item not in text:
                problems.append(f"{sample}: TASK.md does not name {item!r}")
        pinned = json.loads((T05 / "specs" / f"{sample}.json").read_text(encoding="utf-8"))
        pinned_sha = pinned["taskText"]["sha256"]
        actual_sha = h0c_spec.sha256_file(task)
        if pinned_sha != actual_sha:
            problems.append(f"{sample}: spec pins {pinned_sha} but TASK.md is {actual_sha}")
    if problems:
        return "; ".join(problems[:6])
    return ""


CHECKS = (
    ("C1 missing task text is stale", check_missing_task_text_is_stale),
    ("C2 'absent' is not a fingerprint", check_absent_is_not_a_fingerprint),
    ("C3 all nine specs pin-clean", check_all_specs_pin_clean),
    ("C4 task texts match edits.py", check_task_texts_match_edits),
)


def main() -> int:
    failures = 0
    for title, check in CHECKS:
        try:
            problem = check()
        except Exception as error:  # a check that cannot run is a failure, not a pass
            problem = f"{type(error).__name__}: {error}"
        if problem:
            failures += 1
            print(f"FAIL {title}\n     {problem}")
        else:
            print(f"PASS {title}")
    print(json.dumps({"checks": len(CHECKS), "failed": failures}, ensure_ascii=False))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
