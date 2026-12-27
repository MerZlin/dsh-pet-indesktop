# -*- coding: utf-8 -*-
"""B1a 面板侧：附件落账本 + 「重试」的附件闸门。

装配复用 `tests/test_assistant_panel.py` 的 `_FakeService`（不跑线程、不联网）。
这里钉的是**用户可观察的行为**，不是内部实现：

1. 带附件的一轮发出去之后，附件（文件名 + 内容指纹 + 快照）真的落了账本；
2. 重试时全部 `OK_ORIGINAL` → 用**原文件**重发同一件事（请求正文一字不差）；
3. 源文件被删 / 内容改了 / 剪贴板快照被清扫 / 旧格式无指纹 → **不重发**，
   给出**持续可见**的提示（不是 5 秒消失的那种），并列出哪个附件、为什么；
4. 纯文字轮重试与今天逐字节一致（连账本都不写）；
5. 账本写盘失败 → 这一轮照常发送，但有可见提示；
6. 别的会话的（或无属主的孤儿）引用不许串进来。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import attachment_ref as ref_mod  # noqa: E402
from pet.assistant import attachment_store as store_mod  # noqa: E402
from pet.assistant import harness_lane as harness_lane_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _FakeService,
    _panel,
    _pump_deferred,
)

app = QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ 辅助
def _attach(panel, paths) -> list:
    return panel.add_attachments([str(path) for path in paths])


def _finish(panel, service, reply: str = "办完了") -> None:
    """把当前这一轮收口（面板回到不忙），之后才允许重试。"""
    rid = service.sent[-1][2]
    service.finished.emit(rid, reply)
    app.processEvents()


def _sent_user_content(service) -> object:
    return service.sent[-1][0][-1]["content"]


def _ledger(panel):
    return store_mod.AttachmentLedger(panel.config, panel._current_session_id())


def _notice(panel) -> str:
    return panel.attachment_notice_text()


def _make_text_file(tmp_path, name="会议记录.txt", body="第三季度预算：先砍一半。"):
    doc = tmp_path / name
    doc.write_text(body, encoding="utf-8")
    return doc


# ------------------------------------------------------------------ 落账本
def test_a_turn_with_attachments_is_recorded_with_a_digest_and_a_source_path(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path)
        assert _attach(panel, [doc]) == [doc.resolve()]
        panel.set_input_text("这份预算说了什么")
        panel.send_message()

        turn = _ledger(panel).latest_for("这份预算说了什么\n\n附件：会议记录.txt")
        assert turn is not None, "带附件的一轮必须留下账本"
        assert len(turn.refs) == 1
        ref = turn.refs[0]
        assert ref.name == "会议记录.txt"
        assert ref.kind == ref_mod.KIND_TEXT
        assert ref.path == str(doc)
        assert ref.digest == ref_mod.digest_of(doc)
        assert ref.transient is False and ref.legacy is False
        assert ref.size == doc.stat().st_size
        # 普通文件只存引用：原文件一个字节都不动
        assert doc.exists()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_clipboard_image_gets_a_snapshot_because_the_temp_file_is_reclaimed(tmp_path):
    """剪贴板临时文件发完就收回，所以图必须**先**留一份自己的快照（否则没法重试）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        image = QImage(8, 6, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.red)
        QApplication.clipboard().setImage(image)
        panel.input.paste()
        _pump_deferred()
        pasted = panel.attachment_paths[0]
        panel.set_input_text("这张图里是什么")
        panel.send_message()
        assert not pasted.exists(), "剪贴板临时文件按既有纪律收回"

        turn = _ledger(panel).latest_for("这张图里是什么\n\n附件：" + pasted.name)
        ref = turn.refs[0]
        assert ref.transient is True and ref.path == ""
        assert ref.stored_path and Path(ref.stored_path).is_file()
        assert ref.digest == ref_mod.digest_of(ref.stored_path)
        assert ref_mod.resolve(ref).status == ref_mod.OK_ORIGINAL
    finally:
        QApplication.clipboard().clear()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 重试：全部原样
def test_retry_reuses_the_original_files_and_republishes_the_same_request(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "off")
        doc = _make_text_file(tmp_path)
        _attach(panel, [doc])
        panel.set_input_text("这份预算说了什么")
        panel.send_message()
        first = _sent_user_content(service)
        assert "第三季度预算：先砍一半。" in str(first)
        _finish(panel, service, "预算要砍一半。")

        assert panel.retry_last_turn() is True
        assert len(service.sent) == 2, "重试要真的再发一次"
        assert _sent_user_content(service) == first, (
            "重试是重做同一件事：请求正文必须与第一次一字不差（含附件内容）")
        assert panel.attachment_paths == [], "重试后不该把附件留在输入区"
        assert "沿用原附件" in _notice(panel)
        assert "会议记录.txt" in _notice(panel)
        original, retried = _ledger(panel).turns()
        assert original.turn_id != retried.turn_id
        assert original.refs == retried.refs
        assert doc.is_file()
        assert list(_ledger(panel).path.parent.glob("*.json")) == [_ledger(panel).path]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_clipboard_image_retry_uses_the_snapshot_not_the_swept_temp_file(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        image = QImage(8, 6, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        QApplication.clipboard().setImage(image)
        panel.input.paste()
        _pump_deferred()
        panel.set_input_text("这张图里是什么")
        panel.send_message()
        first = _sent_user_content(service)
        _finish(panel, service, "一张图。")

        assert panel.retry_last_turn() is True
        second = _sent_user_content(service)
        assert isinstance(second, list) and second[1]["type"] == "image_url"
        assert second[1]["image_url"]["url"] == first[1]["image_url"]["url"], (
            "快照必须与第一次发出去的那张图是同一份内容")
        original, retried = _ledger(panel).turns()
        assert retried.refs[0].transient is True
        assert retried.refs[0].digest == original.refs[0].digest
        assert Path(retried.refs[0].stored_path).is_file()
        assert retried.refs[0].stored_path != original.refs[0].stored_path, (
            "重试要落一份新回合自己的快照，不能两家共用一份"
        )
        assert Path(original.refs[0].stored_path).is_file(), "上一轮的快照不能被搬走"
        assert panel.attachment_paths == []
        assert "沿用原附件" in _notice(panel)
    finally:
        QApplication.clipboard().clear()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 1：源文件被删
def test_a_deleted_source_file_blocks_the_retry_and_names_it(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path, "数据.csv", "a,b\n1,2\n")
        _attach(panel, [doc])
        panel.set_input_text("读一下这个表")
        panel.send_message()
        _finish(panel, service, "读完了。")
        doc.unlink()

        assert panel.retry_last_turn() is False, "源文件没了就不许重发"
        assert len(service.sent) == 1, "被拒的重试一个请求都不发"
        assert "数据.csv" in _notice(panel)
        assert panel.attachment_notice_is_persistent() is True, (
            "这类提示必须持续可见，不能 5 秒就消失")
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 2：内容改了
def test_a_changed_source_file_blocks_the_retry_and_never_sends_the_new_content(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path, "预算.txt", "先砍一半")
        _attach(panel, [doc])
        panel.set_input_text("按这份预算来")
        panel.send_message()
        _finish(panel, service, "好的。")
        doc.write_text("不砍了，全给", encoding="utf-8")

        assert panel.retry_last_turn() is False
        assert len(service.sent) == 1
        assert "不砍了，全给" not in repr(service.sent), (
            "严禁静默使用变化后的内容")
        assert "预算.txt" in _notice(panel)
        assert "变" in _notice(panel), "原因要说清是「内容变了」"
        assert panel.attachment_notice_is_persistent() is True
        assert panel.attachment_paths == [], "被拒时不许把新内容挂进输入区"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 3：快照被清扫
def test_a_swept_snapshot_blocks_the_retry_of_a_pasted_image(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        image = QImage(8, 6, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.green)
        QApplication.clipboard().setImage(image)
        panel.input.paste()
        _pump_deferred()
        pasted_name = panel.attachment_paths[0].name
        panel.set_input_text("图里是什么")
        panel.send_message()
        _finish(panel, service, "一张图。")

        turn = _ledger(panel).latest_for("图里是什么\n\n附件：" + pasted_name)
        Path(turn.refs[0].stored_path).unlink()

        assert panel.retry_last_turn() is False
        assert len(service.sent) == 1
        assert pasted_name in _notice(panel)
        assert panel.attachment_notice_is_persistent() is True
    finally:
        QApplication.clipboard().clear()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 4：旧格式
def test_a_legacy_record_without_a_digest_is_unverifiable_and_the_retry_is_refused(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path, "旧记录.txt", "老内容")
        _attach(panel, [doc])
        panel.set_input_text("看看这个")
        panel.send_message()
        _finish(panel, service, "看完了。")
        assert len(service.sent) == 1

        # 把这条记录改写成**旧形状** `{name, path}`（本功能之前落下的记录就长这样）
        ledger = _ledger(panel)
        raw = json.loads(ledger.path.read_text(encoding="utf-8"))
        assert len(raw["turns"]) == 1
        raw["turns"][0]["refs"] = [{"name": "旧记录.txt", "path": str(doc)}]
        ledger.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

        turn = ledger.latest_for("看看这个\n\n附件：旧记录.txt")
        assert turn is not None
        assert turn.refs[0].legacy is True and turn.refs[0].digest == ""
        assert panel.retry_last_turn() is False, "没有指纹就不许假装「还是原来那份」"
        assert len(service.sent) == 1
        assert "旧记录.txt" in _notice(panel)
        assert panel.attachment_notice_is_persistent() is True
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 5：纯文字轮
def test_the_retry_button_on_a_failed_turn_reuses_the_original_files(tmp_path):
    """用户点的是气泡上的「重试」按钮（不是直调方法）：整条链都要通。"""
    panel, service, _ = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path, "预算.txt", "先砍一半")
        _attach(panel, [doc])
        panel.set_input_text("按这份预算来")
        panel.send_message()
        first = _sent_user_content(service)
        rid = service.sent[-1][2]
        service.error.emit(rid, "provider 返回 500")
        app.processEvents()

        bubble = panel._bubbles[-1]
        assert not bubble.retry_button.isHidden(), "失败那一轮才有「重试」按钮"
        bubble.retry_button.click()
        app.processEvents()

        assert len(service.sent) == 2, "按钮要真的再发一次"
        assert _sent_user_content(service) == first
        assert "沿用原附件" in _notice(panel)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_plain_text_turn_retries_exactly_as_before_and_writes_no_ledger(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.set_input_text("把下载里的截图归档")
        panel.send_message()
        _finish(panel, service, "归档好了。")
        draft = _make_text_file(tmp_path, "草稿.txt", "只留在输入区")
        _attach(panel, [draft])
        assert panel.retry_last_turn() is True
        assert len(service.sent) == 2
        assert _sent_user_content(service) == "把下载里的截图归档"
        assert panel.attachment_paths == [draft.resolve()]
        # 纯文字轮连账本文件都不建（"逐字节一致"的实证）
        assert _ledger(panel).path is not None
        assert not _ledger(panel).path.exists()
        assert _notice(panel) == ""
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 6：写盘失败
def test_a_ledger_write_failure_still_sends_the_turn_but_says_so(tmp_path):
    """账本写不进去不该阻断对话，但**必须**有可见提示（不许静默当成功）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path)
        ledger = _ledger(panel)
        assert ledger.path is not None
        # 真的做一次不可写：把本应是目录的路径占成一个普通文件
        ledger.path.parent.parent.mkdir(parents=True, exist_ok=True)
        ledger.path.parent.write_bytes(b"not a directory")
        assert ledger.path.parent.is_file()

        _attach(panel, [doc])
        panel.set_input_text("这份预算说了什么")
        panel.send_message()

        assert len(service.sent) == 1, "记账失败不许阻断这一轮"
        assert "第三季度预算：先砍一半。" in str(_sent_user_content(service))
        assert panel.session.messages[-1].content.endswith("附件：会议记录.txt")
        assert panel.attachment_paths == [], "发送侧仍然照常清空输入区"
        assert "附件" in _notice(panel) and (
            "没能保存" in _notice(panel) or "无法沿用" in _notice(panel))
        assert panel.attachment_notice_is_persistent() is True
        _finish(panel, service)

        assert panel.retry_last_turn() is False
        assert len(service.sent) == 1
        assert "会议记录.txt" in _notice(panel)
        assert panel.attachment_notice_is_persistent() is True
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_corrupt_ledger_is_reported_instead_of_silently_dropping_the_attachments(tmp_path):
    """账本读不出来时不能假装"这一轮没有附件"（那会静默丢掉附件重发）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        ledger = _ledger(panel)
        ledger.path.parent.mkdir(parents=True, exist_ok=True)
        ledger.path.write_text("{ 不是 json", encoding="utf-8")
        panel.set_input_text("随便说一句")
        panel.send_message()
        _finish(panel, service, "好。")

        assert panel.retry_last_turn() is False
        assert len(service.sent) == 1
        assert panel.attachment_notice_is_persistent() is True
        assert "记录" in _notice(panel)
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 反例 7：串会话
def test_another_session_cannot_borrow_this_sessions_attachments(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path, "甲的附件.txt", "只属于会话甲")
        _attach(panel, [doc])
        panel.set_input_text("看看这个")
        panel.send_message()
        _finish(panel, service, "看完了。")
        first_session = panel._current_session_id()
        assert _ledger(panel).latest_for("看看这个\n\n附件：甲的附件.txt") is not None
        doc.unlink()  # 就算源文件没了，也轮不到别的会话去碰它

        panel.new_session()
        _pump_deferred()
        assert panel._current_session_id() != first_session
        assert _ledger(panel).latest_for("看看这个\n\n附件：甲的附件.txt") is None

        panel.set_input_text("看看这个")
        panel.send_message()
        _finish(panel, service, "好。")
        assert panel.retry_last_turn() is True
        assert len(service.sent) == 3
        assert "甲的附件.txt" not in repr(service.sent[-1][0]), (
            "别的会话的附件不许串进这一轮")
        assert "只属于会话甲" not in repr(service.sent[-1][0])
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_orphan_record_with_a_foreign_owner_is_ignored(tmp_path):
    """被复制/合并进来的、属主不是本会话的记录一律不认（孤儿引用不串台）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path, "孤儿.txt", "孤儿内容")
        ledger = _ledger(panel)
        ledger.path.parent.mkdir(parents=True, exist_ok=True)
        ledger.path.write_text(json.dumps({
            "version": 1,
            "turns": [{
                "turn_id": "t1",
                "session_id": "someone-else",
                "text": "看看这个",
                "display_text": "看看这个\n\n附件：孤儿.txt",
                "refs": [ref_mod.make_ref(doc).to_dict()],
                "created_at": "2026-01-01T00:00:00+00:00",
            }],
        }, ensure_ascii=False), encoding="utf-8")

        assert ledger.latest_for("看看这个\n\n附件：孤儿.txt") is None
        panel.set_input_text("看看这个")
        panel.send_message()
        _finish(panel, service, "好。")
        assert panel.retry_last_turn() is True
        assert "孤儿内容" not in repr(service.sent[-1][0])
        assert "孤儿.txt" not in repr(service.sent[-1][0])
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 引擎切换
def test_switching_the_engine_off_keeps_the_harness_turns_attachments_on_retry(tmp_path):
    """Harness 记的账在旧引擎下也要读得到。

    否则「Harness 发过 → 切回旧引擎 → 点重试」会只重发文字、附件静默消失，而
    `retry_last_turn()` 还返回 True（伪成功）。
    """
    from tests.test_assistant_harness_attachments import (
        _panel as _harness_panel,
        _send as _harness_send,
        _terminal_view,
    )

    panel, lane, fake, _workspace = _harness_panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path, "季度预算.txt", "第三季度预算：先砍一半。")
        assert panel.attachments.add_attachments([doc]) == [doc]
        _harness_send(panel, lane, text="按这份预算来")
        display = fake.turns[-1].kwargs["context"].structured["displayText"]
        harness_ledger = store_mod.AttachmentLedger(
            panel.config, lane.attachment_ledger_session())
        original = harness_ledger.latest_for(display)
        assert original is not None and original.refs, "Harness 这一轮要落了账本"
        assert store_mod.AttachmentLedger(
            panel.config, panel._current_session_id()).latest_for(display) is None

        lane.on_terminal(_terminal_view(lane))
        panel.config.set("assistant_harness_engine", "off")
        # 引擎关掉之后这条 lane 不再参与（真实场景是重启成旧引擎）：面板只剩
        # 产品会话 id，读路径必须自己把 Harness 那本账也算上。
        harness_lane_mod.close_lane(panel)

        assert panel.retry_last_turn() is True, _notice(panel)
        assert len(panel.service.sent) == 1, "旧引擎要真的再发一次"
        assert "第三季度预算：先砍一半。" in str(_sent_user_content(panel.service)), (
            "读不到 Harness 那本账时会把附件正文静默丢掉")
        assert "沿用原附件" in _notice(panel)
        assert "季度预算.txt" in _notice(panel)
        assert panel.attachment_paths == [], "重试后不该把附件留在输入区"

        retried = store_mod.AttachmentLedger(
            panel.config, panel._current_session_id()).latest_for(display)
        assert retried is not None and retried.turn_id != original.turn_id
        assert retried.refs[0].digest == original.refs[0].digest
        assert retried.refs[0].path == original.refs[0].path
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_engine_off_retry_refuses_when_the_harness_record_is_gone(tmp_path):
    """账本丢了就不许把「带附件的一轮」退化成纯文字重发（那是换输入，不是重做）。"""
    from tests.test_assistant_harness_attachments import (
        _panel as _harness_panel,
        _send as _harness_send,
        _terminal_view,
    )

    panel, lane, fake, _workspace = _harness_panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path, "季度预算.txt", "第三季度预算：先砍一半。")
        assert panel.attachments.add_attachments([doc]) == [doc]
        _harness_send(panel, lane, text="按这份预算来")
        lane.on_terminal(_terminal_view(lane))
        harness_ledger = store_mod.AttachmentLedger(
            panel.config, lane.attachment_ledger_session())
        harness_ledger.path.unlink()
        panel.config.set("assistant_harness_engine", "off")

        assert panel.retry_last_turn() is False, "找不到那一轮的附件记录就不许重发"
        assert panel.service.sent == [], "被拒的重试一个请求都不发"
        assert "季度预算.txt" in _notice(panel)
        assert panel.attachment_notice_is_persistent() is True
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 交互细节
def test_the_retry_refuses_while_the_input_box_still_holds_attachments(tmp_path):
    """输入区还挂着别的附件时不猜、不合并：说清楚，让用户自己决定。"""
    panel, service, _ = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path, "原件.txt", "原件内容")
        _attach(panel, [doc])
        panel.set_input_text("看看这个")
        panel.send_message()
        _finish(panel, service, "好。")

        other = _make_text_file(tmp_path, "另一份.txt", "别的内容")
        _attach(panel, [other])
        assert panel.retry_last_turn() is False
        assert len(service.sent) == 1
        assert "另一份.txt" in _notice(panel) or "附件" in _notice(panel)
        assert panel.attachment_notice_is_persistent() is True
        assert panel.attachment_paths == [other.resolve()], "输入区的附件原样留着"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_retry_notice_is_cleared_when_the_user_switches_session(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        doc = _make_text_file(tmp_path)
        _attach(panel, [doc])
        panel.set_input_text("这份预算说了什么")
        panel.send_message()
        _finish(panel, service, "好。")
        doc.unlink()
        assert panel.retry_last_turn() is False
        assert panel.attachment_notice_is_persistent() is True

        panel.new_session()
        _pump_deferred()
        assert _notice(panel) == "", "换会话之后上一条会话的提示不该继续挂着"
        assert panel.attachment_notice_is_persistent() is False
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_plain_notice_still_autohides_while_a_problem_notice_does_not(tmp_path):
    """两种提示不是一个东西：普通提示仍按老规矩短暂提示，问题提示不自动消失。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel._flash_attachment_notice("附件最多 10 个")
        assert _notice(panel) == "附件最多 10 个"
        assert panel.attachment_notice_is_persistent() is False
        panel._show_attachment_problem("这一轮不能重试：附件变了")
        assert panel.attachment_notice_is_persistent() is True
        # 之前的 5 秒定时器到点也不许把问题提示清掉
        panel._clear_attachment_notice()
        assert "不能重试" in _notice(panel)
    finally:
        panel.deleteLater()
        _pump_deferred()
