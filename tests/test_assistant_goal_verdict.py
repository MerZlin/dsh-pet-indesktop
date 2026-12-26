# -*- coding: utf-8 -*-
"""完成判定（`evaluator_verdict`）的用户面读数与三态上屏。

守的是四件事：
1. **三态**：通过 / 未通过 / 无法确定——结论来自引擎事件，理由来自它指向的记录；
2. **无法确定的理由能读**：材料名（判据 id / 产物路径）与"为什么不足"一起上屏，
   引擎没点名的材料一律不编；
3. **严格绑定修订**：判定只对 `(goalId, goalRevision)` 成立，换一版就不显示；
4. **老引擎降级**：没有 store 根 / 没有判定事件 / 记录读不回来时，卡片旧样子逐字不变。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import goal_conversation, goal_verdict  # noqa: E402

app = QApplication.instance() or QApplication([])

GOAL = "goal:conversation"
RUBRIC = "rubric:acceptance"
STATEMENT = "交付物与评分规则一致"
UNPROVEN = goal_verdict._UNKNOWN_UNPROVEN


# ---------------------------------------------------------------- 夹具
def _store(tmp_path):
    """最小 store：只有判定事件需要的那几列，外加一个 `harness_goal`（历史读取用）。"""
    root = tmp_path / "store"
    root.mkdir()
    db = sqlite3.connect(root / "harness.sqlite3")
    db.execute(
        "CREATE TABLE events (sequence INTEGER, category TEXT, published_at TEXT, envelope TEXT)")
    db.execute("CREATE TABLE harness_goal (goal_id TEXT, revision INTEGER, document TEXT)")
    db.execute("CREATE TABLE harness_goal_events (mutation_id TEXT, goal_id TEXT, revision INTEGER,"
               " request_digest TEXT, document TEXT, recorded_at TEXT)")
    return root, db


def _put_verdict(db, blobs, *, goal_id, revision, verdict, record, sequence):
    body = json.dumps(record, ensure_ascii=False)
    digest = "sha256:" + hashlib.sha256(body.encode()).hexdigest()
    blobs[digest] = body
    envelope = {"payload": {
        "kind": "evaluator_verdict", "evaluatorId": "evaluator:1", "goalId": goal_id,
        "goalRevision": revision, "parentTurnId": "turn:judged",
        "subjectDigest": "sha256:" + "c" * 64, "verdict": verdict,
        "evidenceRef": "blob:" + digest, "evidenceDigest": digest,
    }}
    db.execute("INSERT INTO events VALUES (?, 'branch', '2026-12-13T00:00:00Z', ?)",
               (sequence, json.dumps(envelope)))


class VerdictConnection:
    """面板那一条连接的替身：`goal.list` + `hello.storeRoot` + `blob.read`。"""

    def __init__(self, goals, blobs, root=None):
        self.goals = goals
        self.blobs = blobs
        self.calls = []
        self.instance_facts = (SimpleNamespace(store_root=str(root))
                               if root is not None else None)

    def client(self):
        return self

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "goal.list":
            return {"goals": json.loads(json.dumps(self.goals))}
        raise AssertionError(method)

    def read_blob_text(self, digest):
        return self.blobs[digest]


def _goal(*, evidence_revision=1, passed=False):
    return {
        "goalId": GOAL, "objective": "把简报交到我手上", "status": "waiting_user",
        "storedRevision": evidence_revision + 1, "nextAction": "",
        "acceptance": {"criteria": [
            {"id": RUBRIC, "kind": "rubric", "statement": STATEMENT},
        ]},
        "evidence": [{
            "criterionId": RUBRIC, "passed": passed, "independence": "machine",
            "goalRevision": evidence_revision, "attempt": 1,
            "evidenceRef": "sha256:" + "d" * 64,
        }],
        "uncovered": [] if passed else [RUBRIC],
    }


def _labels(row):
    return [label.text() for label in row.findChildren(QLabel) if label.text()]


# ---------------------------------------------------------------- 1. 三态
@pytest.mark.parametrize("verdict,label,reason", [
    ("pass", "通过", "All artifacts match the brief."),
    ("fail", "未通过", "notes.md contradicts the second criterion."),
    ("unknown", "无法确定", ""),
])
def test_the_reader_reports_the_three_verdicts(tmp_path, verdict, label, reason):
    root, db = _store(tmp_path)
    blobs = {}
    record = {"verdict": verdict, "reason": reason or UNPROVEN,
              "material": {"truncated": False, "artifacts": ["notes.md"], "evidence": [RUBRIC]}}
    _put_verdict(db, blobs, goal_id=GOAL, revision=1, verdict=verdict, record=record, sequence=1)
    db.commit()
    db.close()

    judged = goal_verdict.read(VerdictConnection([], blobs, root), GOAL, 1)

    assert judged is not None and judged.verdict == verdict
    assert goal_verdict.VERDICT_LABELS[judged.verdict] == label


# ---------------------------------------------------------------- 2. 缺什么材料
def test_an_unknown_verdict_names_the_material_that_was_not_fully_read(tmp_path):
    root, db = _store(tmp_path)
    blobs = {}
    record = {
        "verdict": "unknown",
        "reason": f"{UNPROVEN}: {RUBRIC}",
        "material": {"truncated": True, "artifacts": ["notes.md", "report.md"],
                     "evidence": [RUBRIC]},
        "parse": "parsed",
    }
    _put_verdict(db, blobs, goal_id=GOAL, revision=1, verdict="unknown", record=record, sequence=1)
    db.commit()
    db.close()

    judged = goal_verdict.read(VerdictConnection([], blobs, root), GOAL, 1)

    assert judged.reason == "判定所依据的材料没有完整读到。", "理由是引擎那句的转述，不是自编的"
    assert judged.detail.startswith(UNPROVEN), "引擎原文必须保留（取证用）"
    gaps = "\n".join(judged.gaps)
    assert RUBRIC in gaps, "缺的是哪条判据要说出来"
    assert "notes.md" in gaps and "report.md" in gaps, "材料名要上屏"
    assert "截断" in gaps, "为什么不足要说出来（材料在上限处被截断）"


# ---------------------------------------------------------------- 3. 卡片三态
@pytest.mark.parametrize("verdict,label,reason,passed", [
    ("pass", "通过", "All artifacts match the brief.", True),
    ("fail", "未通过", "notes.md contradicts the second criterion.", False),
    ("unknown", "无法确定", UNPROVEN, False),
])
def test_the_goal_card_shows_each_verdict_and_its_reason(tmp_path, verdict, label, reason, passed):
    root, db = _store(tmp_path)
    blobs = {}
    _put_verdict(db, blobs, goal_id=GOAL, revision=1, verdict=verdict,
                 record={"verdict": verdict, "reason": reason,
                         "material": {"truncated": False, "artifacts": [], "evidence": [RUBRIC]}},
                 sequence=1)
    db.commit()
    db.close()
    conversation = goal_conversation.GoalConversation(
        VerdictConnection([_goal(passed=passed)], blobs, root))
    card = conversation.load().cards()[0]

    from pet.assistant.goal_conversation_card import _GoalRow

    texts = _labels(_GoalRow(card, lambda *_a: None))

    headline = f"完成判定：{label}"
    if verdict == "unknown":
        headline += " — 判定所依据的材料没有完整读到。"
    else:
        headline += f" — {reason}"
    assert headline in texts


def test_an_unknown_verdict_shows_the_missing_material_on_the_card(tmp_path):
    root, db = _store(tmp_path)
    blobs = {}
    _put_verdict(db, blobs, goal_id=GOAL, revision=1, verdict="unknown",
                 record={"verdict": "unknown", "reason": f"{UNPROVEN}: {RUBRIC}",
                         "material": {"truncated": False, "artifacts": ["notes.md"],
                                      "evidence": [RUBRIC]},
                         "parse": "parsed"},
                 sequence=1)
    db.commit()
    db.close()
    conversation = goal_conversation.GoalConversation(VerdictConnection([_goal()], blobs, root))
    card = conversation.load().cards()[0]

    from pet.assistant.goal_conversation_card import _GoalRow

    texts = _labels(_GoalRow(card, lambda *_a: None))
    joined = "\n".join(texts)

    assert "完成判定：无法确定" in joined
    assert RUBRIC in joined, "缺的判据要上屏"
    assert "notes.md" in joined, "读到的材料名要上屏"


# ---------------------------------------------------------------- 4. 严格绑定修订
def test_a_verdict_about_another_revision_is_not_shown(tmp_path):
    root, db = _store(tmp_path)
    blobs = {}
    _put_verdict(db, blobs, goal_id=GOAL, revision=2, verdict="pass",
                 record={"verdict": "pass", "reason": "ok",
                         "material": {"truncated": False, "artifacts": [], "evidence": []}},
                 sequence=1)
    db.commit()
    db.close()

    # 证据行属于修订 1：修订 2 的判定不能套到它上面。
    judged = goal_verdict.read(VerdictConnection([], blobs, root), GOAL, 1)
    assert judged is None


def test_a_verdict_that_contradicts_the_evidence_row_is_not_shown(tmp_path):
    """最新判定说"通过"、证据行却是未通过：两份事实对不上，宁可不显示也不冒充。"""
    root, db = _store(tmp_path)
    blobs = {}
    _put_verdict(db, blobs, goal_id=GOAL, revision=1, verdict="pass",
                 record={"verdict": "pass", "reason": "ok",
                         "material": {"truncated": False, "artifacts": [], "evidence": []}},
                 sequence=1)
    db.commit()
    db.close()
    conversation = goal_conversation.GoalConversation(
        VerdictConnection([_goal(passed=False)], blobs, root))

    assert conversation.load().cards()[0].criteria[0].verdict == ""


# ---------------------------------------------------------------- 5. 老引擎降级
def test_an_old_engine_shows_no_verdict_block(tmp_path):
    """假连接没有 hello/storeRoot（老引擎的形状）：不读库、不显示、不报错。"""
    connection = VerdictConnection([_goal(passed=True)], {})
    conversation = goal_conversation.GoalConversation(connection).load()
    card = conversation.cards()[0]

    from pet.assistant.goal_conversation_card import _GoalRow

    assert card.criteria[0].verdict == "", "没有判定事实就不许编一个"
    texts = _labels(_GoalRow(card, lambda *_a: None))
    assert not any("完成判定" in text for text in texts)
    assert any(STATEMENT in text for text in texts), "旧行为（判据明细）逐字保留"
