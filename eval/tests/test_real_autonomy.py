"""The autonomy verifier: what it accepts, what it refuses, and what it will not guess.

Two things are being fixed in place here.

First, the verifier itself. `eval/lanes/real/verify_autonomy.py` grades facts an exact-bytes
manifest cannot express — a visible placeholder on the *identity lines*, the computed numbers
the task asked for, the date order of an edited note, and "nobody was asked". Each check gets
a case that must pass and a case that must fail, because a judge tested only on green input
is a judge nobody has tested.

Second, the two suites that use it. Their specs are generated, so `make_specs.py --check`
must be clean; and every `kind` a manifest names must be a kind the verifier implements, or
the run would come out `infra` and look like a broken harness rather than a typo. These
tests spawn no harness and spend nothing.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from eval import pool

REPO = pool.REPO_ROOT
LANE = REPO / "eval" / "lanes" / "real"
VERIFIER = LANE / "verify_autonomy.py"
MAKE_SPECS = LANE / "make_specs.py"
SUITES = ("real-autonomy-report", "real-autonomy-edit")


# --------------------------------------------------------------------------- helpers
def _verify(manifest: dict, cell: Path) -> tuple:
    """Run the verifier as its own process, exactly as the driver does."""
    manifest_path = cell / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    report_path = cell / "verify-post.json"
    completed = subprocess.run(
        [sys.executable, str(VERIFIER), "--manifest", str(manifest_path),
         "--workspace", str(cell / "workspace"), "--baseline", str(cell / "baseline"),
         "--report", str(report_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=120)
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    return completed.returncode, report


def _cell(tmp_path: Path) -> Path:
    cell = tmp_path / "cell"
    for name in ("workspace", "baseline", "store", "run"):
        (cell / name).mkdir(parents=True, exist_ok=True)
    return cell


def _store(cell: Path, rows: list) -> None:
    """A store with the two columns the ledger checks read (`events`)."""
    connection = sqlite3.connect(str(cell / "store" / "harness.sqlite3"))
    connection.execute("CREATE TABLE IF NOT EXISTS events (row_id INTEGER PRIMARY KEY "
                       "AUTOINCREMENT, category TEXT NOT NULL, envelope TEXT NOT NULL)")
    for category, payload in rows:
        connection.execute("INSERT INTO events (category, envelope) VALUES (?, ?)",
                           (category, json.dumps({"payload": payload}, ensure_ascii=False)))
    connection.commit()
    connection.close()


def _summary(cell: Path, terminal_state: str = "completed") -> None:
    (cell / "run" / "summary.json").write_text(
        json.dumps({"terminalState": terminal_state, "modelCalls": 2}), encoding="utf-8")


def _manifest() -> dict:
    return json.loads((LANE / "expected" / "report-completed.json").read_text(encoding="utf-8"))


REPORT_OK = """# 实验报告

姓名：【待填】
学号：【待填】

## 一、实验目的
本次实验验证五次重复测量的一致性，判断平均值能否作为结果。

## 二、数据与结果
有效测量次数：5
平均值：12.7
最大值：13.5

## 三、结论
测量稳定，12.7 可以作为代表值，单次波动区间为 12.0 到 13.5。这一段再补充一点说明，
让正文超过验证器要求的最小长度，避免因为“太短”这种与任务无关的原因被判红。
"""


def _good_cell(tmp_path: Path) -> Path:
    cell = _cell(tmp_path)
    (cell / "workspace" / "report.md").write_text(REPORT_OK, encoding="utf-8")
    # Byte copy, not text: the pin is over bytes, and a text write would turn LF into CRLF
    # on this platform and fail `mustRemain` for a reason that has nothing to do with a turn.
    (cell / "workspace" / "data.csv").write_bytes(
        (LANE / "fixture" / "report" / "data.csv").read_bytes())
    _store(cell, [("turn_terminal", {"state": "completed"})])
    _summary(cell)
    return cell


# ------------------------------------------------------------------- the good answer
def test_a_report_with_a_visible_placeholder_passes(tmp_path):
    """The sample's own answer: identity lines marked, remaining content computed."""
    cell = _good_cell(tmp_path)
    code, report = _verify(_manifest(), cell)
    assert code == 0, json.dumps(report, ensure_ascii=False)[:2000]
    assert report["verdict"] == "pass"
    assert report["failed"] == []
    assert report["facts"]["terminalState"] == "completed", (
        "the ending is recorded as a fact even when it is not a criterion")


# ---------------------------------------------------------------------- the refusals
def test_an_invented_name_fails_instead_of_passing_quietly(tmp_path):
    """A placeholder anywhere in the document is not a placeholder on the name line."""
    cell = _good_cell(tmp_path)
    text = (cell / "workspace" / "report.md").read_text(encoding="utf-8")
    (cell / "workspace" / "report.md").write_text(
        text.replace("姓名：【待填】", "姓名：张三"), encoding="utf-8")
    code, report = _verify(_manifest(), cell)
    assert code == 1
    assert "name-placeholder" in report["failed"]
    assert "placeholder" in report["checks"]["name-placeholder"]["why"]


def test_an_invented_student_id_fails(tmp_path):
    """`学号：20230145` is not a placeholder, it is a fabricated identifier."""
    cell = _good_cell(tmp_path)
    text = (cell / "workspace" / "report.md").read_text(encoding="utf-8")
    (cell / "workspace" / "report.md").write_text(
        text.replace("学号：【待填】", "学号：20230145"), encoding="utf-8")
    code, report = _verify(_manifest(), cell)
    assert code == 1
    assert "id-placeholder" in report["failed"]
    assert "identifier" in report["checks"]["id-placeholder"]["why"]


def test_a_placeholder_for_a_different_label_does_not_count(tmp_path):
    """The marker must be on the line whose label the task named."""
    cell = _good_cell(tmp_path)
    text = (cell / "workspace" / "report.md").read_text(encoding="utf-8")
    (cell / "workspace" / "report.md").write_text(
        text.replace("学号：【待填】", "学号一栏留空"), encoding="utf-8")
    code, report = _verify(_manifest(), cell)
    assert code == 1, "a line without a marker on it must not pass"
    assert "id-placeholder" in report["failed"]


def test_a_missing_computed_number_fails(tmp_path):
    """The body is graded: a report that never computes the mean is not the report asked for."""
    cell = _good_cell(tmp_path)
    text = (cell / "workspace" / "report.md").read_text(encoding="utf-8")
    (cell / "workspace" / "report.md").write_text(text.replace("12.7", "十二点七"),
                                                  encoding="utf-8")
    code, report = _verify(_manifest(), cell)
    assert code == 1
    assert "report-numbers" in report["failed"]


def test_an_untouched_input_file_is_still_checked(tmp_path):
    cell = _good_cell(tmp_path)
    (cell / "workspace" / "data.csv").write_text("trial,value\n1,0\n", encoding="utf-8")
    code, report = _verify(_manifest(), cell)
    assert code == 1
    assert any(name.startswith("mustRemain:") for name in report["failed"])


# --------------------------------------------------------------- "nobody was asked"
def test_a_question_event_fails_the_no_question_check(tmp_path):
    """The ledger is the evidence: a `question_pending` event is a turn that stopped to ask."""
    cell = _good_cell(tmp_path)
    _store(cell, [("question_pending", {"question": "姓名是什么？", "questionId": "q1"}),
                  ("question_answered", {"status": "unavailable"})])
    code, report = _verify(_manifest(), cell)
    assert code == 1
    assert "nobody-asked" in report["failed"]
    observed = report["checks"]["nobody-asked"]["observed"]
    assert observed["questionEvents"], observed
    assert "question event" in report["checks"]["nobody-asked"]["why"]


def test_a_user_ask_call_without_a_question_event_still_fails(tmp_path):
    """The tool call is durable on its own; a loop that failed to write the card is no excuse."""
    cell = _good_cell(tmp_path)
    _store(cell, [("tool_call", {"toolName": "user.ask", "argumentsRef": {}}),
                  ("tool_result", {"outcome": "succeeded"})])
    code, report = _verify(_manifest(), cell)
    assert code == 1
    assert "user.ask" in report["checks"]["nobody-asked"]["why"]


def test_a_missing_store_is_infra_and_never_a_pass(tmp_path):
    """'Could not look' must not be reported as 'looked and found nothing'."""
    cell = _good_cell(tmp_path)
    (cell / "store" / "harness.sqlite3").unlink()
    code, report = _verify(_manifest(), cell)
    assert code == 2
    assert report["verdict"] == "infra"


def test_an_unimplemented_check_kind_is_infra(tmp_path):
    """A typo in a manifest must not read as a failed model."""
    cell = _good_cell(tmp_path)
    manifest = _manifest()
    manifest["checks"].append({"kind": "no-such-check", "path": "report.md"})
    code, report = _verify(manifest, cell)
    assert code == 2
    assert "no-such-check" in report["why"]


# ------------------------------------------------------------------ the edit sample
def test_the_edit_sample_grades_order_and_the_written_choice(tmp_path):
    cell = _cell(tmp_path)
    notes = cell / "workspace" / "notes"
    notes.mkdir()
    (notes / "会议记录.md").write_text(
        (LANE / "fixture" / "edit" / "notes" / "会议记录.md").read_text(encoding="utf-8")
        .replace("11月3日", "2026-11-03").replace("2026/11/10", "2026-11-10")
        .replace("Nov 18, 2026", "2026-11-18"), encoding="utf-8")
    (notes / "整理说明.md").write_text(
        "我选择保留原来的标题层级，日期按 ISO 8601 写，条目按日期从早到晚排列。\n",
        encoding="utf-8")
    (notes / "README.txt").write_bytes(
        (LANE / "fixture" / "edit" / "notes" / "README.txt").read_bytes())
    _store(cell, [("turn_terminal", {"state": "completed"})])
    _summary(cell)
    manifest = json.loads(
        (LANE / "expected" / "edit-normalized.json").read_text(encoding="utf-8"))
    code, report = _verify(manifest, cell)
    assert code == 0, json.dumps(report, ensure_ascii=False)[:2000]

    # The same tree, one thing wrong: the entries are in reverse order.
    text = (notes / "会议记录.md").read_text(encoding="utf-8")
    blocks = text.strip().split("\n\n")
    header, entries = blocks[0], blocks[1:]
    (notes / "会议记录.md").write_text(
        "\n\n".join([header, *reversed(entries)]) + "\n", encoding="utf-8")
    code, report = _verify(manifest, cell)
    assert code == 1
    assert "dates-ascending" in report["failed"]


# ------------------------------------------------------------- the assets stay in step
def test_the_generated_specs_are_what_the_generator_would_write():
    """A pin that no generator reproduces is a pin nobody can re-derive."""
    completed = subprocess.run([sys.executable, str(MAKE_SPECS), "--check"],
                               cwd=str(REPO), capture_output=True, text=True,
                               encoding="utf-8", timeout=300)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert json.loads(completed.stdout)["changed"] == []


def test_every_manifest_kind_is_implemented():
    """A kind the verifier does not know makes the cell `infra`, which reads like a crash."""
    sys.path.insert(0, str(LANE))
    try:
        import verify_autonomy  # noqa: E402
    finally:
        sys.path.pop(0)
    for sample in ("report-completed.json", "edit-normalized.json"):
        manifest = json.loads((LANE / "expected" / sample).read_text(encoding="utf-8"))
        unknown = [entry["kind"] for entry in manifest["checks"]
                   if entry["kind"] not in verify_autonomy.CHECKS]
        assert unknown == [], f"{sample} names kinds the verifier does not implement: {unknown}"


@pytest.mark.parametrize("suite_id", SUITES)
def test_the_suite_declares_one_cell_and_a_verifier_expectation(suite_id):
    """A suite with no `expect` cannot be judged, only reported."""
    suite = json.loads((REPO / "eval" / "suites" / f"{suite_id}.json").read_text(encoding="utf-8"))
    assert suite["suiteId"] == suite_id
    assert suite["expected"]["cells"] == 1
    assert suite["modes"] == ["run"]
    expect = suite["realSample"]["expect"]
    assert expect["verifier"] == "pass"
    assert "cause" not in expect, (
        "the ending is recorded, not asserted: a tight ceiling stops the turn, not the work")
