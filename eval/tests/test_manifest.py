"""`eval.manifest`: the eight facts, and the checks that stop them being assumed.

Every test here builds a real package on disk -- the manifest, the files it names, the tree
its fingerprint is about -- and then breaks exactly one thing. That is the shape of the
question the module answers: not "is this JSON well formed" but "does this package still
say what it said when the run finished". The tests that break nothing are the baseline the
rest are read against.
"""
from __future__ import annotations

import json

import pytest

from eval import core, pool, verify
from eval import manifest as M

RUN_ID = "s3-20261125T101500Z-7f3a"


def _write(path, content: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return core.sha256_file(path)


def _lines(count: int) -> str:
    return "".join(json.dumps({"seq": index}) + "\n" for index in range(count))


def _manifest(tmp_path):
    """A complete package. Everything below is a real file with a real digest in it."""
    run_dir = tmp_path / RUN_ID
    tree = tmp_path / "product"
    _write(tree / "a.txt", "alpha\n")
    _write(tree / "b.txt", "beta\n")
    document = {
        "manifestVersion": M.MANIFEST_VERSION,
        "stage": "stage-3",
        "runId": RUN_ID,
        "acceptance": {
            "specId": "stage-3/live-acceptance",
            "specVersion": "2026-11-25.1",
            "path": "acceptance/spec.json",
            "sha256": _write(run_dir / "acceptance" / "spec.json", '{"cells": 4}\n'),
        },
        "initialFingerprint": {
            "digest": core.tree_digest(tree),
            "digestVersion": core.DIGEST_VERSION,
            "scope": "product",
        },
        "events": {
            "path": "events.jsonl",
            "sha256": _write(run_dir / "events.jsonl", _lines(3)),
            "count": 3,
        },
        "independentVerification": {
            "path": "verification/out.json",
            "sha256": _write(run_dir / "verification" / "out.json", '{"verdict": "pass"}\n'),
            "verdict": verify.PASS,
            "command": ["python", "eval/lanes/real/verify_sample.py"],
        },
        "resources": {
            "path": "resources.jsonl",
            "sha256": _write(run_dir / "resources.jsonl", _lines(2)),
            "sampleCount": 2,
        },
        "userVisibleEvents": {
            "path": "user-visible.jsonl",
            "sha256": _write(run_dir / "user-visible.jsonl", _lines(2)),
            "count": 2,
        },
        "terminalState": "completed",
    }
    core.write_json(run_dir / M.MANIFEST_FILENAME, document)
    return run_dir


def _load(run_dir):
    return core.read_json(run_dir / M.MANIFEST_FILENAME)


def _store(run_dir, document) -> None:
    core.write_json(run_dir / M.MANIFEST_FILENAME, document)


def _set(document, dotted: str, value) -> None:
    """`_set(doc, "events.count", 99)`, or delete the field with `_DROP`."""
    *section, field = dotted.split(".")
    target = document
    for part in section:
        target = target[part]
    if value is _DROP:
        del target[field]
    else:
        target[field] = value


#: Sentinels are compared by identity, so no value a test could write can mean "delete".
_DROP = object()


def _edit_artifact(run_dir, section: str, content: str) -> None:
    """Rewrite one artifact and re-pin it, so the *content* rule is what fails, not the digest."""
    document = _load(run_dir)
    target = run_dir / document[section]["path"]
    target.write_text(content, encoding="utf-8")
    document[section]["sha256"] = core.sha256_file(target)
    _store(run_dir, document)


def _problems(report: dict) -> list[str]:
    return list(report["problems"]) + list(report["evidence"])


# ---------------------------------------------------------------------------
# The baseline: a complete package passes, and says what it read
# ---------------------------------------------------------------------------
def test_a_complete_package_holds(tmp_path):
    run_dir = _manifest(tmp_path)
    report = M.check(run_dir, tmp_path)
    assert report["problems"] == [] and report["evidence"] == []
    assert report["ok"] is True and report["exitCode"] == 0
    assert report["runId"] == RUN_ID
    assert report["stage"] == "stage-3"
    assert report["terminalState"] == "completed"
    # A green is a record of what was graded, not only of which files were read.
    assert report["acceptance"] == {"specId": "stage-3/live-acceptance",
                                    "specVersion": "2026-11-25.1"}
    assert report["verification"] == {
        "verdict": verify.PASS, "command": ["python", "eval/lanes/real/verify_sample.py"]}
    # The report names what was compared, so a green says which files it is a green about.
    assert sorted(report["checked"]) == [
        "acceptance/spec.json",
        "events.jsonl",
        "resources.jsonl",
        "user-visible.jsonl",
        "verification/out.json",
    ]


def test_the_manifest_file_may_be_named_directly(tmp_path):
    run_dir = _manifest(tmp_path)
    assert M.check(run_dir / M.MANIFEST_FILENAME, tmp_path)["exitCode"] == 0


# ---------------------------------------------------------------------------
# Missing fields: named, one by one, and never defaulted
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("field", M.REQUIRED)
def test_a_missing_top_level_field_is_named(tmp_path, field):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    _set(document, field, _DROP)
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2, report
    assert any(problem.startswith(f"{field}:") for problem in report["problems"]), (
        field, report["problems"])
    assert report["ok"] is False


@pytest.mark.parametrize("dotted", [
    "acceptance.specId",
    "acceptance.specVersion",
    "acceptance.sha256",
    "initialFingerprint.digest",
    "initialFingerprint.digestVersion",
    "initialFingerprint.scope",
    "events.count",
    "independentVerification.verdict",
    "independentVerification.command",
    "resources.sampleCount",
    "userVisibleEvents.count",
])
def test_a_missing_section_field_is_named(tmp_path, dotted):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    _set(document, dotted, _DROP)
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2, report
    assert any(problem.startswith(f"{dotted}:") for problem in report["problems"]), (
        dotted, report["problems"])


def test_an_empty_manifest_names_every_field_and_passes_nothing(tmp_path):
    """The check that matters most: absence is not a default, and `{}` is not a pass."""
    run_dir = tmp_path / RUN_ID
    run_dir.mkdir()
    _store(run_dir, {})
    report = M.check(run_dir, tmp_path)
    assert report["ok"] is False and report["exitCode"] == 2
    assert {problem.split(":", 1)[0] for problem in report["problems"]} == set(M.REQUIRED)
    # Nothing was invented along the way: no runId, no stage, no ending, no files read.
    assert report["runId"] is None
    assert report["stage"] is None
    assert report["terminalState"] is None
    assert report["checked"] == []
    assert report["evidence"] == []


def test_a_present_but_empty_field_is_refused_rather_than_filled_in(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    _set(document, "runId", "")
    _set(document, "stage", "   ")
    _set(document, "events.count", 0)
    _set(document, "independentVerification.verdict", "")
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    for field in ("runId:", "stage:", "events.count:", "independentVerification.verdict:"):
        assert any(problem.startswith(field) for problem in report["problems"]), (
            field, report["problems"])
    # A zero count is not "no samples yet"; it is a declared size that cannot be met.
    assert any("positive whole number" in problem for problem in report["problems"])


def test_an_unknown_key_is_not_silently_ignored(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["eventCount"] = 3
    document["events"]["eventCount"] = 3
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    assert any(problem.startswith("eventCount:") for problem in report["problems"])
    assert any(problem.startswith("events.eventCount:") for problem in report["problems"])


# ---------------------------------------------------------------------------
# The manifest has to agree with the bytes
# ---------------------------------------------------------------------------
def test_a_file_that_changed_after_the_run_is_refused(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    target = run_dir / document["events"]["path"]
    target.write_text(_lines(4), encoding="utf-8")  # same manifest, different bytes
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 1
    assert report["problems"] == []
    assert any(problem.startswith("events.path:") for problem in report["evidence"]), (
        report["evidence"])
    assert document["events"]["sha256"] in report["evidence"][0]


def test_a_missing_artifact_is_refused(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    (run_dir / document["resources"]["path"]).unlink()
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 1
    assert any(problem.startswith("resources.path:") for problem in report["evidence"])
    assert any("not there" in problem for problem in report["evidence"])


def test_an_empty_independent_verification_output_is_refused(tmp_path):
    """A whitespace-only file has a digest that matches and still proves nothing."""
    run_dir = _manifest(tmp_path)
    _edit_artifact(run_dir, "independentVerification", " \n\n\t\n")
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 1
    assert any(problem.startswith("independentVerification.path:")
               for problem in report["evidence"]), report["evidence"]
    assert any("empty" in problem for problem in report["evidence"])


@pytest.mark.parametrize(("section", "field", "declared"), [
    ("events", "count", 3),
    ("userVisibleEvents", "count", 2),
    ("resources", "sampleCount", 2),
])
def test_a_count_that_disagrees_with_the_stream_is_refused(tmp_path, section, field, declared):
    """A shortened stream keeps its digest honest and still says less than it claims."""
    run_dir = _manifest(tmp_path)
    _edit_artifact(run_dir, section, _lines(1))
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 1
    assert any(f"holds 1 non-blank line(s), {field} says {declared}" in problem
               for problem in report["evidence"]), report["evidence"]


def test_a_verdict_of_fail_is_refused(tmp_path):
    """The file is present, the digest matches, and the verifier said no."""
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["independentVerification"]["verdict"] = verify.FAIL
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 1
    assert any(problem.startswith("independentVerification.verdict:")
               for problem in report["evidence"])


def test_a_tree_that_moved_after_the_run_is_refused(tmp_path):
    run_dir = _manifest(tmp_path)
    (tmp_path / "product" / "a.txt").write_text("alpha and then some\n", encoding="utf-8")
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 1
    assert any(problem.startswith("initialFingerprint:")
               for problem in report["evidence"]), report["evidence"]


def test_a_fingerprint_of_a_tree_that_is_not_there_is_refused(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["initialFingerprint"]["scope"] = "no-such-tree"
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 1
    assert any("is not a directory under" in problem for problem in report["evidence"])


# ---------------------------------------------------------------------------
# Identity: one witness is not enough
# ---------------------------------------------------------------------------
def test_a_run_id_that_disagrees_with_the_directory_is_refused(tmp_path):
    """The package was copied from another run and only the top-level id was edited."""
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["runId"] = "s3-20261124T090000Z-0000"
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    assert any(problem.startswith("runId:") for problem in report["problems"])
    assert any(RUN_ID in problem for problem in report["problems"])


def test_an_artifact_from_another_run_is_refused(tmp_path):
    other = tmp_path / "s2-20261120T000000Z-1111"
    stolen = other / "events.jsonl"
    _write(stolen, _lines(3))
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["events"]["path"] = "../s2-20261120T000000Z-1111/events.jsonl"
    document["events"]["sha256"] = core.sha256_file(stolen)
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    assert any("climbs out of" in problem for problem in report["problems"]), report["problems"]


def test_an_absolute_artifact_path_is_refused(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["events"]["path"] = str((run_dir / "events.jsonl").resolve())
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    assert any("is absolute" in problem for problem in report["problems"])


# ---------------------------------------------------------------------------
# The terminal state, and the verdicts, belong to sets this module does not widen
# ---------------------------------------------------------------------------
def test_a_real_ending_that_is_not_promotable_is_refused(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["terminalState"] = "budget_exhausted"
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    assert any(problem.startswith("terminalState:") for problem in report["problems"])
    assert any("not a promotable one" in problem for problem in report["problems"])


def test_an_ending_this_build_does_not_know_is_refused(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["terminalState"] = "done"
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    assert any("is not a turn ending this build knows" in problem
               for problem in report["problems"])
    assert any("budget_exhausted" in problem for problem in report["problems"])


def test_a_verdict_spelling_this_build_does_not_know_is_not_a_pass(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["independentVerification"]["verdict"] = "green"
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    assert any(problem.startswith("independentVerification.verdict:")
               for problem in report["problems"])


def test_an_unknown_manifest_version_is_refused_whole(tmp_path):
    run_dir = _manifest(tmp_path)
    document = _load(run_dir)
    document["manifestVersion"] = "run-manifest-99"
    _store(run_dir, document)
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    assert any(problem.startswith("manifestVersion:") for problem in report["problems"])


# ---------------------------------------------------------------------------
# The vocabularies are borrowed, not reinvented
# ---------------------------------------------------------------------------
def test_the_terminal_states_are_the_contracts_own_enum():
    schema = core.read_json(pool.REPO_ROOT / "contracts" / "events.schema.json")
    enum = schema["$defs"]["payloadTurnTerminal"]["properties"]["terminalState"]["enum"]
    assert tuple(enum) == M.TERMINAL_STATES
    assert set(M.ALLOWED_TERMINAL_STATES) <= set(M.TERMINAL_STATES)


def test_the_verdict_spellings_are_the_verifiers_own():
    assert M.VERDICTS == (verify.PASS, verify.FAIL)


# ---------------------------------------------------------------------------
# The command: three answers, and unreadable input is never a pass
# ---------------------------------------------------------------------------
def test_the_command_exits_zero_one_two(tmp_path, capsys):
    run_dir = _manifest(tmp_path)
    assert M.main(["check", "--manifest", str(run_dir), "--root", str(tmp_path)]) == 0
    capsys.readouterr()  # each call prints one report; only the last one is read here

    document = _load(run_dir)
    (run_dir / document["events"]["path"]).write_text("", encoding="utf-8")
    assert M.main(["check", "--manifest", str(run_dir), "--root", str(tmp_path)]) == 1
    capsys.readouterr()

    document = _load(run_dir)
    _set(document, "terminalState", _DROP)
    _store(run_dir, document)
    assert M.main(["check", "--manifest", str(run_dir), "--root", str(tmp_path)]) == 2

    printed = json.loads(capsys.readouterr().out)
    assert printed["exitCode"] == 2


def test_the_command_writes_the_report_when_asked(tmp_path):
    run_dir = _manifest(tmp_path)
    out = tmp_path / "report.json"
    assert M.main(["check", "--manifest", str(run_dir), "--root", str(tmp_path),
                   "--out", str(out)]) == 0
    assert core.read_json(out)["ok"] is True


@pytest.mark.parametrize("content", [None, "", "not json", "null", "[]", '"a string"'])
def test_an_unreadable_or_non_object_manifest_is_exit_two(tmp_path, content):
    run_dir = tmp_path / RUN_ID
    run_dir.mkdir()
    target = run_dir / M.MANIFEST_FILENAME
    if content is None:
        pass  # no file at all
    else:
        target.write_text(content, encoding="utf-8")
    report = M.check(run_dir, tmp_path)
    assert report["exitCode"] == 2
    assert report["ok"] is False
    assert len(report["problems"]) == 1, report["problems"]
    # The one sentence names the file it could not use, whichever way it is unusable.
    assert str(target) in report["problems"][0], report["problems"]
    assert M.main(["check", "--manifest", str(run_dir), "--root", str(tmp_path)]) == 2


def test_a_copy_of_the_manifest_is_not_shared_state(tmp_path):
    """`check` must not mutate what it read: the same package twice gives the same answer."""
    run_dir = _manifest(tmp_path)
    before = _load(run_dir)
    first = M.check(run_dir, tmp_path)
    second = M.check(run_dir, tmp_path)
    assert first == second
    assert _load(run_dir) == before
