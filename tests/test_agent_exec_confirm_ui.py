# -*- coding: utf-8 -*-
"""受控执行 v2：确认框的真窗口适配器（阶段三b，SPEC §1.7 / §4.3-6 / §2.3.2 T5–T9b）。

每条断言都对着 §1.7 的一条防伪造要求，且都**能证伪**：把对应用例指向「不消毒」「默认
按钮=允许」「clicked 不看 pressed」的实现，用例立刻变红。

线程形状（与产品一致）：`ask()` 在**协调器线程**上阻塞等待，GUI 线程建窗。因此这里用
后台线程跑 `ask()`，主线程 `processEvents()` 泵事件——不是 sleep 猜时序。
"""

from __future__ import annotations

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEventLoop, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit

from pet.agent_exec.confirm import (
    DECISION_ALLOW,
    DECISION_CANCELLED,
    DECISION_DENY,
    DECISION_EXPIRED,
    DECISION_NO_SURFACE,
    DECISION_SUPERSEDED,
    ConfirmDeadline,
    ConfirmPresentation,
)
from pet.chat import exec_confirm as ui


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _presentation(**overrides) -> ConfirmPresentation:
    values = dict(
        request_id="req-1",
        recipe_id="py_run_file",
        effective_tier=3,
        argv_display=(
            "C:\\Python\\python.exe",
            "-B",
            "C:\\ws\\<b>not-bold</b>.py",
            "a\x07b",
            "x\u202eevil",
        ),
        cwd_role="workspace_root",
        timeout_s=60,
        title="模型给的标题不该被用",
        risk_lines=("高风险：这次执行会运行代码（L3）。",),
        tier_lines=("配方最低分级 L3",),
    )
    values.update(overrides)
    return ConfirmPresentation(**values)


def _pump(app, predicate, *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def _ask_in_thread(broker, presentation, *, digest="digest-1", timeout_s=5.0):
    box: dict = {"shown": 0}

    def target():
        window = ConfirmDeadline(timeout_s)
        box["decision"] = broker.ask(
            presentation,
            request_digest=digest,
            window=window,
            on_shown=lambda: box.__setitem__("shown", box["shown"] + 1),
        )

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


# ---------------------------------------------------------------- 对话框本体


def test_text_is_plain_and_sanitized(qt_app):
    """§1.7：强制纯文本；控制字符与双向控制符不得原样进界面。"""
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d", parent=None)
    try:
        assert dialog.windowTitle() == "确认执行（高风险：L3）"  # 程序生成，与模型文本无关
        assert dialog.windowTitle() != "模型给的标题不该被用"
        argv_text = dialog.argv_view.toPlainText()
        # 逐项一行、参数边界保留（不是拼成一条命令行）
        lines = argv_text.splitlines()
        assert lines[0] == "[1] C:\\Python\\python.exe"
        assert lines[1] == "[2] -B"
        assert lines[2] == "[3] C:\\ws\\<b>not-bold</b>.py"  # 尖括号原样，不做富文本
        assert "\\x07" in lines[3] and "\x07" not in argv_text
        assert "\u202e" not in argv_text  # 双向覆盖符被剥掉
        assert dialog.argv_view.isReadOnly()
        for label in dialog.findChildren(QLabel):
            assert label.textFormat() == Qt.TextFormat.PlainText
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_deny_is_the_default_focus_and_enter_space_never_allow(qt_app):
    """§1.7：默认焦点在「拒绝」；Enter / Space 不绑定允许。"""
    decisions: list[str] = []
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    dialog.bind(lambda _rid, decision, _nonce: decisions.append(decision))
    try:
        dialog.show()
        qt_app.processEvents()
        assert dialog.deny_button.hasFocus()
        QTest.keyClick(dialog, Qt.Key.Key_Return)
        QTest.keyClick(dialog, Qt.Key.Key_Enter)
        QTest.keyClick(dialog, Qt.Key.Key_Space)
        qt_app.processEvents()
        assert decisions == []
        assert dialog.allow_button.autoDefault() is False
        assert dialog.deny_button.autoDefault() is False
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        qt_app.processEvents()
        assert decisions == [DECISION_CANCELLED]
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_programmatic_click_does_not_authorize_but_a_real_click_does(qt_app, monkeypatch):
    """§1.7：`button.click()` 这类程序化激活不产生授权；真实按下-释放才允许。"""
    decisions: list[str] = []
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    dialog.bind(lambda _rid, decision, _nonce: decisions.append(decision))
    monkeypatch.setattr(dialog, "_real_activation", lambda: True)
    try:
        dialog.show()
        qt_app.processEvents()
        dialog.allow_button.click()
        qt_app.processEvents()
        assert decisions == [], "程序化 click 未经过 pressed，不许当成用户点击"
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        assert decisions == [DECISION_ALLOW]
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_a_hidden_dialog_never_authorizes(qt_app):
    """对话框不是当前模态窗口时，任何点击都不算（防后台伪造）。"""
    decisions: list[str] = []
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    dialog.bind(lambda _rid, decision, _nonce: decisions.append(decision))
    try:
        dialog._on_allow_pressed()
        dialog._on_allow_clicked()
        dialog._on_deny_clicked()
        assert decisions == []
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


# ---------------------------------------------------------------- broker 契约


def test_no_qapplication_means_no_surface(qt_app, monkeypatch):
    broker = ui.QtConfirmBroker()
    monkeypatch.setattr(QApplication, "instance", staticmethod(lambda: None))
    decision = broker.ask(_presentation(), request_digest="d", window=ConfirmDeadline(1.0), on_shown=lambda: None)
    assert decision.decision == DECISION_NO_SURFACE


def test_close_before_show_is_honoured(qt_app):
    """T9b：关闭早于展示也要生效（新用户输入可能先到）。"""
    broker = ui.QtConfirmBroker()
    broker.close("req-1", "superseded")
    decision = broker.ask(_presentation(), request_digest="d", window=ConfirmDeadline(5.0), on_shown=lambda: None)
    assert decision.decision == DECISION_SUPERSEDED
    assert broker.dialog_for("req-1") is None


def test_allow_returns_the_digest_of_the_shown_snapshot(qt_app):
    broker = ui.QtConfirmBroker()
    thread, box = _ask_in_thread(broker, _presentation(), digest="digest-abc")
    try:
        assert _pump(qt_app, lambda: broker.dialog_for("req-1") is not None)
        assert box["shown"] == 1  # on_shown 在展示那一刻被调用一次（T5）
        dialog = broker.dialog_for("req-1")
        assert QApplication.activeModalWidget() is dialog  # 真·模态：否则点击不算数
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        thread.join(10)
        decision = box["decision"]
        assert decision.decision == DECISION_ALLOW
        assert decision.request_digest == "digest-abc"
    finally:
        thread.join(5)


def test_timeout_expires_and_drops_late_clicks(qt_app):
    """T8：到 60s（这里是 0.3s）即 `expired`；之后的点击不改变结论。"""
    broker = ui.QtConfirmBroker()
    thread, box = _ask_in_thread(broker, _presentation(request_id="req-t"), timeout_s=0.3)
    try:
        assert _pump(qt_app, lambda: broker.dialog_for("req-t") is not None)
        dialog = broker.dialog_for("req-t")
        thread.join(10)
        assert box["decision"].decision == DECISION_EXPIRED
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        assert box["decision"].decision == DECISION_EXPIRED
    finally:
        thread.join(5)


def test_closing_the_dialog_without_a_decision_is_a_cancel(qt_app):
    """父窗销毁 / 程序关窗：没有明确决定的一律按取消（绝不当成允许）。"""
    broker = ui.QtConfirmBroker()
    thread, box = _ask_in_thread(broker, _presentation(request_id="req-c"), timeout_s=30.0)
    try:
        assert _pump(qt_app, lambda: broker.dialog_for("req-c") is not None)
        dialog = broker.dialog_for("req-c")
        dialog.close()
        thread.join(10)
        assert box["decision"].decision == DECISION_CANCELLED
    finally:
        thread.join(5)


def test_a_late_answer_for_an_old_nonce_is_dropped(qt_app):
    """nonce 绑定：上一次展示的回执不许用于这一次（确认框永不记忆授权）。"""
    broker = ui.QtConfirmBroker()
    thread, box = _ask_in_thread(broker, _presentation(request_id="req-n"), timeout_s=30.0)
    try:
        assert _pump(qt_app, lambda: broker.dialog_for("req-n") is not None)
        broker._on_dialog_decision("req-n", DECISION_ALLOW, "stale-nonce")
        broker._on_dialog_decision("other-request", DECISION_ALLOW, broker.dialog_for("req-n").nonce)
        qt_app.processEvents()
        assert not thread.is_alive() is False  # 仍在等：两个回执都不该生效
        dialog = broker.dialog_for("req-n")
        QTest.mouseClick(dialog.deny_button, Qt.MouseButton.LeftButton)
        thread.join(10)
        assert box["decision"].decision == DECISION_DENY
    finally:
        broker.close("req-n", "cancelled")
        thread.join(5)


def test_a_broker_built_off_the_gui_thread_reports_no_surface(qt_app):
    """bridge 只能在 GUI 线程上建：别的线程建了它的 queued 槽永远等不到事件循环。

    不能悄悄等 5s 再当没事发生——那会把「没有可用界面」伪装成「用户没点」。
    """
    box: dict = {}

    def build_and_ask():
        broker = ui.QtConfirmBroker()
        box["decision"] = broker.ask(
            _presentation(request_id="req-offgui"), request_digest="d",
            window=ConfirmDeadline(1.0), on_shown=lambda: None,
        )

    thread = threading.Thread(target=build_and_ask, daemon=True)
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    assert box["decision"].decision == DECISION_NO_SURFACE


def test_surface_provider_can_disable_the_dialog(qt_app):
    """T6：免打扰 / 无窗口 → `no_surface`（不扣预算、不写账本，由协调器保证）。"""
    broker = ui.QtConfirmBroker(surface_provider=lambda: False)
    decision = broker.ask(_presentation(), request_digest="d", window=ConfirmDeadline(1.0), on_shown=lambda: None)
    assert decision.decision == DECISION_NO_SURFACE


def test_dialog_never_renders_rich_text_from_argv(qt_app):
    """§1.7 反例：argv 里的 HTML/Markdown 不许被渲染成富文本或链接。"""
    dialog = ui.ExecConfirmDialog(
        _presentation(argv_display=("<a href='http://evil'>click</a>", "[链接](http://evil)")),
        digest_hint="d",
    )
    try:
        texts = [label.text() for label in dialog.findChildren(QLabel)]
        assert "<a href" not in "".join(texts) or all(
            label.textFormat() == Qt.TextFormat.PlainText for label in dialog.findChildren(QLabel)
        )
        assert dialog.argv_view.toPlainText().splitlines()[0] == "[1] <a href='http://evil'>click</a>"
        assert dialog.findChildren(QPlainTextEdit)  # 参数正文在只读纯文本视图里
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


# ---------------------------------------------------------------- 定时来源行（P1-1）

def test_p1_1_the_source_line_is_a_program_generated_plain_label(qt_app):
    """来源行只显示在**程序生成的区块**里，并按模型文本同级消毒（纯文本、无富文本）。"""
    dialog = ui.ExecConfirmDialog(
        _presentation(source_lines=("定时任务「开会」<b>立刻</b>\u202e",)),
        digest_hint="d",
    )
    try:
        label = dialog.findChild(QLabel, "execConfirmSource")
        assert label is not None, "定时来源的卡必须有来源行"
        assert label.textFormat() == Qt.TextFormat.PlainText
        assert label.text() == "来源：定时任务「开会」<b>立刻</b>"
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_p1_1_a_user_turn_dialog_has_no_source_line(qt_app):
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        assert dialog.findChild(QLabel, "execConfirmSource") is None, "普通用户回合不许出现来源行"
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


# ---------------------------------------------------------------- 外观（复审 P0-6）
def test_dialog_wears_the_blue_white_card_skin(qt_app):
    """确认框换外观（白卡 + 蓝白配色），**行为与文案语义一个字都没动**。"""
    from PySide6.QtWidgets import QFrame, QPushButton

    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        # 标题语义不变（程序生成，与模型无关）
        assert dialog.windowTitle() == "确认执行（高风险：L3）"
        # 白卡容器 + 一句人话标题 + 风险标签
        assert dialog.findChild(QFrame, "execConfirmCard") is not None
        title = dialog.findChild(QLabel, "execConfirmTitle")
        assert title is not None and title.text() == "要执行这条命令吗？"
        chip = dialog.findChild(QLabel, "execConfirmRiskChip")
        assert chip is not None and chip.text() == "高风险"
        assert chip.property("severity") == "high"
        # 命令块：代码块观感（12.5px 等宽 + 浅底），高度最多 6 行
        assert dialog.argv_view.objectName() == "execConfirmArgv"
        six_rows = dialog.argv_view.fontMetrics().lineSpacing() * 6 + 40
        assert dialog.argv_view.height() <= six_rows
        # 按钮权重：拒绝是描边 + 默认焦点，允许是蓝色实心（语义/默认值未变）
        assert isinstance(dialog.deny_button, QPushButton)
        assert dialog.deny_button.text() == "拒绝"
        assert dialog.allow_button.text() == "允许本次执行"
        assert dialog.allow_button.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert dialog.allow_button.autoDefault() is False
        assert dialog.deny_button.autoDefault() is False
        # 样式表里带了蓝白令牌（不是系统默认灰）
        sheet = dialog.styleSheet()
        assert "#4F7BFF" in sheet and "#EEF2F8" in sheet
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_medium_tier_chip_says_medium_risk(qt_app):
    dialog = ui.ExecConfirmDialog(_presentation(effective_tier=2), digest_hint="d")
    try:
        chip = dialog.findChild(QLabel, "execConfirmRiskChip")
        assert chip is not None and chip.text() == "中风险"
        assert chip.property("severity") is None
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_skin_did_not_change_the_allow_guard(qt_app):
    """外观改动后，防伪造三道闸照旧：程序化 click 不产生授权。"""
    decisions: list[str] = []
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    dialog.bind(lambda _rid, decision, _nonce: decisions.append(decision))
    try:
        dialog.show()
        qt_app.processEvents()
        dialog.allow_button.click()
        qt_app.processEvents()
        assert decisions == [], "程序化 click 仍然不算授权"
        assert dialog.argv_view.isReadOnly()
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


# ------------------------------------------------- B7 视觉对齐令牌（规格 §3 / §1.4）
def _rule_for(sheet: str, selector: str) -> str:
    """样式表里某条选择器的规则体（`{` 到 `}`；没有这条规则返回空串）。"""
    head = f"{selector} {{"
    if head not in sheet:
        return ""
    body = sheet.split(head, 1)[1]
    return body.split("}", 1)[0]


def test_b7_buttons_use_the_pinned_field_radius(qt_app):
    """§1.4：确认框的两个按钮圆角 = 字段级 8（旧值 10 是已知债务，B7 收掉）。"""
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        sheet = dialog.styleSheet()
        assert "border-radius: 10px" not in sheet
        for selector in ("QPushButton#execConfirmDeny", "QPushButton#execConfirmAllow"):
            rule = _rule_for(sheet, selector)
            assert "border-radius: 8px" in rule, selector
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_b7_signs_are_painted_with_the_semantic_text_colours(qt_app):
    """§1.1：风险签文字用 `WARN_TEXT`（#8A5D1E），失败签文字用 `FAIL_TEXT`（#B03A33）。

    `WARN`/`FAIL` 只够画图形（4.70 / 4.08），压在小字上读不清；签是**文字**，走深一档。
    """
    dialog = ui.ExecConfirmDialog(_presentation(effective_tier=2), digest_hint="d")
    try:
        rule = _rule_for(dialog.styleSheet(), "QLabel#execConfirmRiskChip")
        assert "color: #8A5D1E" in rule, rule
        high = _rule_for(
            dialog.styleSheet(), 'QLabel#execConfirmRiskChip[severity="high"]')
        assert "color: #B03A33" in high, high
        # 图形色不再出现在这两个签的**文字**色上
        assert "color: #9A6A28" not in rule
    finally:
        dialog.deleteLater()
        qt_app.processEvents()
    chip = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        assert chip.findChild(QLabel, "execConfirmRiskChip").text() == "高风险"
    finally:
        chip.deleteLater()
        qt_app.processEvents()


def test_b7_the_meta_line_is_one_row_of_three_facts(qt_app):
    """§3：底部 meta 是三段事实**合成一行**的 12.5px `INK_MUTED`（旧版是两行）。"""
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        meta = [label for label in dialog.findChildren(QLabel)
                if label.objectName() == "execConfirmMeta"]
        assert len(meta) == 1, "meta 只有一条标签"
        text = meta[0].text()
        assert "\n" not in text, f"三段事实要合成一行：{text!r}"
        assert "工作目录" in text and "秒" in text
        rule = _rule_for(dialog.styleSheet(), "QLabel#execConfirmMeta")
        assert "font-size: 12.5px" in rule and "color: #64708A" in rule
    finally:
        dialog.deleteLater()
        qt_app.processEvents()
