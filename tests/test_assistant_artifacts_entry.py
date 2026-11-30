# -*- coding: utf-8 -*-
"""W58：回合有产物时，面板要给一个**真能打开**的产物入口。

缺陷原文（`evidence/45/H0-W56-REALMACHINE` 的实机结论，T13）：一轮真的写了
`stub-note.txt`，面板只给「写文件 stub-note.txt」这一行和「读取这一步的完整输出」，
**没有任何可点开的产物控件**——用户拿不到那一份产出的入口。

这里钉四条判断：

1. **入口挂在那一行上**（`StepBar` 的工具行），点了真的去打开：Windows 上是
   "打开所在目录并选中这个文件"（`explorer /select,`），其它平台退化成打开所在目录。
2. **路径来自 durable 事实**，不许扫工作区猜：工具结果的 `artifacts` 块
   （`pet-tool-artifacts-v1` 的 `added` + `modified`），或写类工具那次调用的
   `target.normalizedTarget`（`effectClass=write` + `targetKind=file` + `succeeded`）。
3. **没有产物就没有控件**：不留一个点了没反应的死按钮。
4. **打开失败要说**（文件不在/目录不在），不许假装点开了。

投影那一份是"harness 投影里的产物字段"，`StepBar` 只是把它读出来——不做第二次扫描。
"""

from __future__ import annotations

import pytest

from PySide6.QtWidgets import QApplication, QLabel, QToolButton  # noqa: E402

from pet import platform_facts  # noqa: E402
from pet.assistant import artifacts as artifacts_mod  # noqa: E402
from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import harness_projection as proj  # noqa: E402

app = QApplication.instance() or QApplication([])

IDENTITY = {
    "profileId": "profile:p1",
    "instanceId": "instance:i1",
    "instanceEpoch": 7,
    "backendId": "backend:local-harness",
    "sessionId": "session:s1",
    "branchId": "branch:b1",
    "turnId": "turn:t1",
}


def _durable(category, payload, sequence):
    return {
        "eventId": f"event:e{sequence}-{category}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": dict(IDENTITY),
        "sequence": sequence,
        "watermark": {"stage": "published"},
        "recordedAt": "2026-02-01T10:00:03Z",
        "payload": payload,
    }


def _tool_call(sequence, operation_id, *, name="fs.write", effect="write",
               target="/tmp/ws/stub-note.txt", target_kind="file"):
    return _durable("tool_call", {
        "operationId": operation_id,
        "toolName": name,
        "toolImplementationVersion": "1.0.0",
        "argumentsDigest": "sha256:" + "a" * 64,
        "effectClass": effect,
        "target": {"targetKind": target_kind, "normalizedTarget": target},
    }, sequence)


def _tool_result(sequence, operation_id, outcome, **over):
    payload = {"operationId": operation_id, "outcome": outcome, "pairState": "paired"}
    payload.update(over)
    return _durable("tool_result", payload, sequence)


def _entry(path, size=11):
    return {"path": path, "sha256": "sha256:" + "b" * 64, "bytes": size}


def _block(*, added=(), modified=(), root="/tmp/ws"):
    """`payloadToolResult.artifacts`（`pet-tool-artifacts-v1`）的一块。"""
    return {
        "version": "pet-tool-artifacts-v1",
        "complete": True,
        "sourceComplete": True,
        "root": root,
        "added": [_entry(path) for path in added],
        "modified": [_entry(path) for path in modified],
        "removed": [],
        "refused": [],
        "dropped": {"added": 0, "modified": 0, "removed": 0, "refused": 0},
    }


def _cells(view) -> list[dict]:
    return list(view.panel_view()["tools"])


def _buttons(bar) -> list[QToolButton]:
    return bar.findChildren(QToolButton, "assistant-step-artifact")


@pytest.fixture()
def opened(monkeypatch):
    """把"真去打开"换成记录器（OS 边界替身：不去真开资源管理器）。"""
    calls: list[str] = []

    def fake(path):
        calls.append(str(path))
        return ""

    monkeypatch.setattr(artifacts_mod, "open_artifact", fake)
    return calls


# ---------------------------------------------------------------- 入口存在且真的打开
def test_a_turn_that_wrote_a_file_offers_an_entry_that_opens_it(opened):
    """`exec.run` 的 `artifacts` 块里有产物 ⇒ 那一行上一个入口，点了就打开那个文件。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="exec.run", effect="execute",
                       target="python", target_kind="process"))
    p.apply(_tool_result(2, "operation:o1", "succeeded",
                         artifacts=_block(added=["/tmp/ws/report.docx"])))
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.upsert_tool(_cells(p.snapshot())[0])
        buttons = _buttons(bubble.steps)
        assert len(buttons) == 1, "这一轮有产物，那一行必须给一个可点开的入口"
        buttons[0].click()
        assert opened == ["/tmp/ws/report.docx"], opened
    finally:
        bubble.deleteLater()


def test_a_write_tool_without_a_scan_block_still_names_the_file_it_wrote(opened):
    """`fs.write` 的结果**不带** `artifacts` 块（Rust 侧刻意如此）：那一行按调用自己的
    `target.normalizedTarget` 给入口——那是它 prepare 时观察到的路径，不是猜的。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="fs.write", effect="write",
                       target="/tmp/ws/stub-note.txt"))
    p.apply(_tool_result(2, "operation:o1", "succeeded", summary="写入 11 字节"))
    view = p.snapshot()
    cell = _cells(view)[0]
    assert [fact["path"] for fact in cell["artifacts"]] == ["/tmp/ws/stub-note.txt"], cell

    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.upsert_tool(cell)
        buttons = _buttons(bubble.steps)
        assert len(buttons) == 1, "写成功的文件必须有一个能打开它的入口"
        buttons[0].click()
        assert opened == ["/tmp/ws/stub-note.txt"], opened
    finally:
        bubble.deleteLater()


def test_a_modified_file_is_an_artifact_too():
    """覆盖已有文件也是一份产物（`modified` 不是"不是产物"）。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="exec.run", effect="execute",
                       target="python", target_kind="process"))
    p.apply(_tool_result(2, "operation:o1", "succeeded",
                         artifacts=_block(modified=["/tmp/ws/out/report.md"])))
    cell = _cells(p.snapshot())[0]
    assert [fact["path"] for fact in cell["artifacts"]] == ["/tmp/ws/out/report.md"], cell


# ---------------------------------------------------------------- 没有产物就没有控件
def test_a_read_only_row_has_no_entry():
    """读文件不产生产物：那一行**没有**入口（不留死按钮）。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="fs.read", effect="read",
                       target="/tmp/ws/a.txt"))
    p.apply(_tool_result(2, "operation:o1", "succeeded", summary="3 行"))
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        cell = _cells(p.snapshot())[0]
        bubble.upsert_tool(cell)
        assert list(cell["artifacts"]) == [], cell
        assert _buttons(bubble.steps) == [], "没有产物就不该有产物入口"
    finally:
        bubble.deleteLater()


def test_a_failed_write_has_no_entry():
    """写失败了 ⇒ 那份文件没有落地，不给入口（也不许把 target 当成产物）。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="fs.write", effect="write",
                       target="/tmp/ws/stub-note.txt"))
    p.apply(_tool_result(2, "operation:o1", "failed", errorClass="permission_denied"))
    cell = _cells(p.snapshot())[0]
    assert list(cell["artifacts"]) == [], cell


def test_an_unknown_version_block_contributes_nothing():
    """认不出 `version` 的块**一条都不贡献**（不许猜一半）。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="exec.run", effect="execute",
                       target="python", target_kind="process"))
    block = _block(added=["/tmp/ws/report.docx"])
    block["version"] = "pet-tool-artifacts-v2"
    p.apply(_tool_result(2, "operation:o1", "succeeded", artifacts=block))
    cell = _cells(p.snapshot())[0]
    assert list(cell["artifacts"]) == [], cell


def test_removed_files_are_not_offered_as_artifacts():
    """`removed` 记的是"没了"：检查都不能拿它站住，界面更不许给一个打不开的入口。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="exec.run", effect="execute",
                       target="python", target_kind="process"))
    block = _block()
    block["removed"] = [_entry("/tmp/ws/gone.txt")]
    p.apply(_tool_result(2, "operation:o1", "succeeded", artifacts=block))
    cell = _cells(p.snapshot())[0]
    assert list(cell["artifacts"]) == [], cell


# ---------------------------------------------------------------- 点击到底做了什么
def test_the_click_opens_the_folder_and_selects_the_file(monkeypatch, tmp_path):
    """Windows：`explorer /select,<文件>`（打开所在目录并选中它）。"""
    seen: list[tuple] = []
    monkeypatch.setattr(platform_facts, "is_windows", lambda: True)
    monkeypatch.setattr(artifacts_mod, "_spawn",
                        lambda argv: (seen.append(tuple(argv)) or (True, "")))
    target = tmp_path / "stub-note.txt"
    target.write_text("产物", encoding="utf-8")

    reason = artifacts_mod.open_artifact(str(target))
    assert reason == "", reason
    assert len(seen) == 1, seen
    argv = seen[0]
    assert argv[0].lower().startswith("explorer"), argv
    assert argv[1] == f"/select,{target}", argv


def test_opening_a_file_that_is_gone_says_so(monkeypatch, tmp_path):
    """文件不在了：说清是哪一份不在，不许静默什么都不做。"""
    seen: list[tuple] = []
    monkeypatch.setattr(platform_facts, "is_windows", lambda: True)
    monkeypatch.setattr(artifacts_mod, "_spawn",
                        lambda argv: (seen.append(tuple(argv)) or (True, "")))
    missing = tmp_path / "把整棵目录也搬走了" / "stub-note.txt"

    reason = artifacts_mod.open_artifact(str(missing))
    assert reason, "打不开必须给出一句原因"
    assert "stub-note.txt" in reason, reason
    assert seen == [], "路径不存在时不去开一个空目录"


def test_a_failed_open_reaches_the_row_instead_of_a_silent_click(monkeypatch):
    """点开失败：那句话挂到那一行上（静默就等于没做）。"""
    monkeypatch.setattr(artifacts_mod, "open_artifact",
                        lambda path: f"打不开：{path}")
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="fs.write", effect="write",
                       target="/tmp/ws/stub-note.txt"))
    p.apply(_tool_result(2, "operation:o1", "succeeded"))
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.upsert_tool(_cells(p.snapshot())[0])
        _buttons(bubble.steps)[0].click()
        # 重画之后读**新**那一行的悬停描述：旧控件已经被换掉了。
        tips = [label.toolTip() or ""
                for label in bubble.steps.findChildren(QLabel, "assistant-step-text")]
        assert any("打不开" in tip for tip in tips), tips
        assert _buttons(bubble.steps), "失败之后入口还要在（文件和目录可能只是暂时不在）"
    finally:
        bubble.deleteLater()
