# -*- coding: utf-8 -*-
"""受控执行 v2：确认框的真窗口适配器（阶段三b，SPEC §1.7 / §4.3-6 / §2.3.2 T5–T9b）。

每条断言都对着 §1.7 的一条防伪造要求，且都**能证伪**：把对应用例指向「不消毒」「默认
按钮=允许」「clicked 不看 pressed」的实现，用例立刻变红。

线程形状（与产品一致）：`ask()` 在**协调器线程**上阻塞等待，GUI 线程建窗。因此这里用
后台线程跑 `ask()`，主线程 `processEvents()` 泵事件——不是 sleep 猜时序。
"""

from __future__ import annotations

import os
import re
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEventLoop, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel, QPlainTextEdit

from pet.agent_exec.confirm import (
    DECISION_ALLOW,
    DECISION_CANCELLED,
    DECISION_DENY,
    DECISION_EXPIRED,
    DECISION_NO_SURFACE,
    DECISION_SUPERSEDED,
    ConfirmDeadline,
    ConfirmPresentation,
    risk_lines_for,
)
from pet.chat import exec_confirm as ui

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")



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
        tier_lines=("配方最低分级 L3",),
    )
    values.update(overrides)
    # 风险句走**生产生成器**（不手抄一份文案）：P1 要守的正是"卡上不出现内部档位名"，
    # 夹具若自带一份「高风险：…（L3）。」就把缺陷复制进了测试。
    values.setdefault("risk_lines", risk_lines_for(int(values["effective_tier"])))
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
        assert dialog.windowTitle() == "确认执行（高风险）"  # 程序生成，与模型文本无关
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
        assert dialog.windowTitle() == "确认执行（高风险）"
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
        # 2026-11-23：允许键键盘可达（安全侧仍是默认焦点，见 `test_keyboard...`）
        assert dialog.allow_button.focusPolicy() == Qt.FocusPolicy.StrongFocus
        assert dialog.allow_button.autoDefault() is False
        assert dialog.deny_button.autoDefault() is False
        # 样式表里带了蓝白令牌（不是系统默认灰）
        sheet = dialog.styleSheet()
        assert "#495F99" in sheet and "#F4F6F9" in sheet
        assert "#4F7BFF" not in sheet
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
    """风险签用 `WARN_TEXT`（#8A5D1E），失败签用 `FAIL_TEXT`（#A93C35）。

    图形色只够画图形，压在小字上读不清；签是**文字**，走深一档。
    """
    dialog = ui.ExecConfirmDialog(_presentation(effective_tier=2), digest_hint="d")
    try:
        rule = _rule_for(dialog.styleSheet(), "QLabel#execConfirmRiskChip")
        assert "color: #8A5D1E" in rule, rule
        high = _rule_for(
            dialog.styleSheet(), 'QLabel#execConfirmRiskChip[severity="high"]')
        assert "color: #A93C35" in high, high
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
        assert "font-size: 12.5px" in rule and "color: #667085" in rule
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


# ------------------------------------------------- A7 模态与动效的最低尊重
#: A1 删掉了抽屉整树上的 `QGraphicsDropShadowEffect`（挂在会重绘的子树祖先上 → 任何子控件
#: 重绘都要把整棵子树重渲染进离屏缓冲再模糊）。确认卡的卡片本体上是同一个做法，A7 一并收掉。
#: 消融实测（`.scratch/assistant-45-completion/a7-probe.py`，`QT_QPA_PLATFORM=windows`）：
#: 命令块 `repaint()` 一次中位 5.705 → 0.485 ms（**11.76×**，p90 9.405 → 0.947）。
def test_a7_the_card_carries_no_graphics_effect(qt_app):
    """卡片本体是一个平的白面 + 细线：不再挂任何 `QGraphicsEffect`。"""
    from PySide6.QtWidgets import QFrame

    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        card = dialog.findChild(QFrame, "execConfirmCard")
        assert card is not None
        assert card.graphicsEffect() is None, (
            "确认卡卡片本体上还挂着图形效果：A1 已经因为「任何子控件重绘都要整树重渲染」"
            "把它从抽屉上删掉了，确认卡是同一处残留"
        )
        # 整棵树都不许有——只查卡片本体会被"挂到页脚/命令块上"绕过
        strays = [
            widget.objectName() or type(widget).__name__
            for widget in dialog.findChildren(QFrame)
            if widget.graphicsEffect() is not None
        ]
        assert not strays, f"确认框里仍有图形效果：{strays}"
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_a7_the_card_and_chip_sit_on_the_pinned_scale(qt_app):
    """卡片用**卡片档**圆角 12（不是对话框档 14），风险签是**药丸** 11（= 22px 签的半高）。

    两者此前都写成了散值：卡片 14 与它自己那行注释「卡片 12、对话框 14」互相矛盾；
    签 8 是字段档，读起来像一个小输入框，而不是一枚"这是哪一档风险"的签。
    """
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        sheet = dialog.styleSheet()
        card = _rule_for(sheet, "QFrame#execConfirmCard")
        assert "border-radius: 12px" in card, card
        assert "border-radius: 14px" not in card, (
            "14 是对话框/窗口外框那一档，卡片本体不是："
            f"{card}")
        chip = _rule_for(sheet, "QLabel#execConfirmRiskChip")
        assert "border-radius: 11px" in chip, chip
        assert "border-radius: 8px" not in chip, chip
        # 签是**文字**，与免确认徽标同一把尺（22px 高、11 半径、500 字重）
        assert "font-weight: 500" in chip, chip
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_a7_the_deny_button_wears_the_strong_hairline(qt_app):
    """次要动作的静息描边用 `BORDER_STRONG`（#C9D0DC），与助手面板的次要按钮同族同档。

    `BORDER`（#DFE3EA）是卡片/字段的**外轮廓**；白底白面的按钮压在上面时，
    它需要深一档才看得出这是一枚可点的按钮，而不是一块留白。
    """
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        rule = _rule_for(dialog.styleSheet(), "QPushButton#execConfirmDeny")
        assert "border: 1px solid #C9D0DC" in rule, rule
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_p2b_the_empty_countdown_row_does_not_reserve_space(qt_app):
    """P2-b（第三轮复审）：倒计时没话说的时候不占位。

    空 QLabel 照样有一个字高的 sizeHint，加上上下两个 10px 间距，页脚上方就是一行
    纯空气（探针实测 34px：14 字高 + 10×2）。所以判据是**页脚上方那段留白**：
    没文案时它只剩布局本身的 10px，有文案时那一行照旧在（用户看的是同一张卡）。
    """
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        dialog.show()
        qt_app.processEvents()
        assert dialog.countdown.text() == ""
        assert dialog.countdown.isHidden(), "空的倒计时行还占着位"
        from PySide6.QtWidgets import QFrame
        footer = dialog.findChildren(QFrame, "execConfirmFooter")[0]
        meta = [label for label in dialog.findChildren(QLabel)
                if label.objectName() == "execConfirmMeta"][0]
        idle_gap = footer.geometry().top() - meta.geometry().bottom() - 1
        assert idle_gap <= 12, f"页脚上方空了 {idle_gap}px"

        window = ConfirmDeadline(60.0)
        window.start()
        dialog.start_countdown(window)
        qt_app.processEvents()
        assert dialog.countdown.text(), "倒计时该说的话不见了"
        assert dialog.countdown.isVisible(), "有文案了却还藏着"
        assert footer.geometry().top() > meta.geometry().bottom() + idle_gap, (
            "有文案时那一行要真的占回自己的位置")
    finally:
        dialog.close()
        dialog.deleteLater()
        qt_app.processEvents()


def test_a7_the_countdown_stops_the_moment_the_dialog_finishes(qt_app):
    """关窗之后倒计时不许继续跳：隐藏的窗口每秒还在改文案是纯白烧的像素。"""
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    try:
        dialog.show()
        qt_app.processEvents()
        dialog.start_countdown(ConfirmDeadline(60.0))
        qt_app.processEvents()
        timer = getattr(dialog, "_countdown_timer", None)
        assert timer is not None and timer.isActive(), "倒计时没起来，用例本身失效"
        dialog.accept()
        qt_app.processEvents()
        assert not timer.isActive(), "确认已经结束，1s 倒计时还在跳"
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_a7_a_finished_dialog_is_released_and_leaves_no_timers(qt_app):
    """一次确认结束之后，那个对话框要被 Qt 真正释放（连同它的倒计时 timer）。

    产品里 `QtConfirmBroker` 不带 `parent_provider`，所以每次弹出的都是一个**无父顶层窗**：
    没人删它就一直在 `topLevelWidgets()` 里，一次会话弹 N 次就留 N 个窗 + N 个每秒还在跳的
    倒计时。实测（`a7-probe2.py`）：裸 `QDialog` 关掉后 0 残留，本模块 6 次留 6 个、
    6 个 Python 引用全部活着、7 个倒计时 timer 仍在 `isActive()`。
    """
    import weakref

    from PySide6.QtCore import QCoreApplication, QEvent

    broker = ui.QtConfirmBroker()
    thread, box = _ask_in_thread(broker, _presentation(request_id="req-rel"), timeout_s=30.0)
    try:
        assert _pump(qt_app, lambda: broker.dialog_for("req-rel") is not None)
        dialog = broker.dialog_for("req-rel")
        ref = weakref.ref(dialog)
        QTest.mouseClick(dialog.deny_button, Qt.MouseButton.LeftButton)
        thread.join(10)
        assert box["decision"].decision == DECISION_DENY
        _pump(qt_app, lambda: True, timeout=0.5)
        # 同步冲掉 deleteLater 投递的 DeferredDelete（不靠 sleep 猜时序）
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qt_app.processEvents()
        alive = [
            widget for widget in QApplication.topLevelWidgets()
            if isinstance(widget, ui.ExecConfirmDialog)
        ]
        assert not any(widget is dialog or widget is ref() for widget in alive), (
            "结束的确认卡还留在顶层窗口里：每次确认都会多留一个窗和一枚 timer")
    finally:
        broker.close("req-rel", "cancelled")
        thread.join(5)


# ---------------------------------------- P1（ops5.5 UI 复审 2026-10-31）：一行完整命令
#: 一条**真实长命令**（6 个参数、长路径、长测试 id）。旧卡片按「每行一个参数」排版，
#: 第 5 行就被 6 行上限切掉一半——评审截图里被切掉的就是这一类。
_LONG_ARGV = (
    "C:\\Python311\\python.exe",
    "-m",
    "pytest",
    "-q",
    "tests/test_voice_chime_service.py::test_chime_outlet_requeue_does_not_overwrite_a_newer_queued_fire",
    "--timeout=120",
)
#: 期望的命令行**逐字写死**：不许拿产品函数算期望值（那等于自己对自己）。
_LONG_COMMAND = (
    "C:\\Python311\\python.exe -m pytest -q "
    "tests/test_voice_chime_service.py::test_chime_outlet_requeue_does_not_overwrite_a_newer_queued_fire --timeout=120"
)


def _long_presentation(**overrides) -> ConfirmPresentation:
    values = dict(
        request_id="req-long",
        recipe_id="pytest_repo",
        effective_tier=2,
        argv_display=_LONG_ARGV,
        cwd_role="workspace_root",
        timeout_s=120,
        title="跑一遍语音测试",
    )
    values.update(overrides)
    values.setdefault("risk_lines", risk_lines_for(int(values["effective_tier"])))
    return ConfirmPresentation(**values)


def test_p1_a_token_with_a_space_keeps_its_boundary(qt_app):
    """带空格的参数必须加引号：拼出来要读成**一条**命令，而不是两条。"""
    line = ui.command_line_for(("python.exe", "C:\\ws\\my script.py", "--x=1"))
    assert "my script.py" in line
    assert line != "python.exe C:\\ws\\my script.py --x=1", "带空格的参数没有加引号"


def test_p1_the_main_reading_surface_is_one_complete_command(qt_app):
    """主阅读面 = **一条**完整命令：不编号、不省略；再长也只换行，绝不被截断。"""
    dialog = ui.ExecConfirmDialog(_long_presentation(), digest_hint="d")
    try:
        dialog.show()
        qt_app.processEvents()
        command = dialog.command_view
        assert command.text() == _LONG_COMMAND, "主阅读面必须是那条被执行的命令（逐字）"
        assert "…" not in command.text() and "..." not in command.text(), "命令被省略号截了"
        assert command.wordWrap() is True, "长命令靠换行保持完整，不许压成一行被裁掉"
        # 裁没裁按**真实排版**算：正文区（去掉 QSS 内边距/边）的高度必须容得下这条命令在
        # 该宽度下换行后的高度。不用 `QLabel.heightForWidth`：它在本机上对同一串忽多忽少
        # （39 字符的单行命令 460px 宽报 82px、1000px 宽报 12px），拿它当判据只会假绿/假红。
        metrics = command.fontMetrics()
        needed = metrics.boundingRect(
            0, 0, command.contentsRect().width(), 10_000,
            Qt.TextFlag.TextWordWrap, command.text(),
        ).height()
        assert needed > metrics.lineSpacing(), "夹具没长到需要换行，用例本身失效"
        assert command.contentsRect().height() >= needed, (
            f"正文区只有 {command.contentsRect().height()}px，"
            f"按当前宽度需要 {needed}px：长命令被裁了")
        # 也不许反过来给成一大块空白（"克制"：块高跟着内容走，不预pad）
        assert command.contentsRect().height() <= needed + metrics.lineSpacing(), (
            "命令块比它的正文高出不止一行：多出来的是留白，不是内容")
        assert not dialog.argv_view.isVisible(), "逐项明细不再是主阅读面（默认收起）"
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_p1_the_argv_detail_is_folded_behind_one_click(qt_app):
    """argv 明细折进「逐项查看 ›」：展开后仍是逐项一行、只读、可滚动。"""
    dialog = ui.ExecConfirmDialog(_long_presentation(), digest_hint="d")
    try:
        dialog.show()
        qt_app.processEvents()
        toggle = dialog.argv_toggle
        assert toggle.isVisible() and toggle.text() == "逐项查看 ›"
        assert not dialog.argv_view.isVisible()
        QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        assert dialog.argv_view.isVisible()
        assert toggle.text() == "收起逐项 ‹"
        assert toggle.accessibleName() == "收起逐项参数"
        lines = dialog.argv_view.toPlainText().splitlines()
        assert len(lines) == len(_LONG_ARGV)
        assert lines[0] == "[1] " + _LONG_ARGV[0]
        assert lines[-1] == f"[{len(_LONG_ARGV)}] {_LONG_ARGV[-1]}"
        assert dialog.argv_view.isReadOnly()
        # 展开后 6 项以内**不该需要滚动**：块高若按未套 QSS 的字体算，最后一行会被切成
        # 两半（评审截图里被切掉的就是这一条）。行高/内边距只要差一点，这里就会冒出滚动条。
        assert len(_LONG_ARGV) <= 6
        assert dialog.argv_view.verticalScrollBar().maximum() == 0, (
            "逐项明细的块高不够：最后一行露不全（要靠滚动才看得见）")
        QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        assert not dialog.argv_view.isVisible()
        assert toggle.text() == "逐项查看 ›"
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_p1_a_single_token_command_has_no_detail_toggle(qt_app):
    """`/clear` 这类一个词的"命令"没有"项"可看：入口不出现（克制，不是空按钮）。"""
    dialog = ui.ExecConfirmDialog(_long_presentation(argv_display=("/clear",)), digest_hint="d")
    try:
        dialog.show()
        qt_app.processEvents()
        assert dialog.command_view.text() == "/clear"
        assert not dialog.argv_toggle.isVisible()
        assert not dialog.argv_view.isVisible()
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_p1_no_internal_tier_name_reaches_the_screen(qt_app):
    """`L2`/`L3` 这类内部档位名不上屏；风险档只由标题旁的标签转达。

    闸门在**生成处**（`risk_lines_for` / `title_for`），不是只把这一个字符串抹掉：
    夹具与截图工装都不许自带一份带档位名的文案。
    """
    for tier, chip_text in ((3, "高风险"), (2, "中风险")):
        dialog = ui.ExecConfirmDialog(_long_presentation(effective_tier=tier), digest_hint="d")
        try:
            texts = [dialog.windowTitle()]
            texts += [label.text() for label in dialog.findChildren(QLabel)]
            texts += [button.text() for button in dialog.findChildren(QAbstractButton)]
            on_screen = "\n".join(texts)
            assert not re.search(r"\bL[0-3]\b", on_screen), f"内部档位名上屏了：{on_screen}"
            assert "配方" not in on_screen, f"内部标识上屏了：{on_screen}"
            chip = dialog.findChild(QLabel, "execConfirmRiskChip")
            assert chip is not None and chip.text() == chip_text
        finally:
            dialog.deleteLater()
            qt_app.processEvents()
    for tier in (0, 2, 3):
        generated = "\n".join(risk_lines_for(tier))
        assert not re.search(r"\bL[0-3]\b", generated), generated
        for level in ("高风险", "中风险", "低风险"):
            assert level not in generated, "风险档由标题旁的标签转达，句子里不再复述一遍"
    for tier in (2, 3):
        assert not re.search(r"\bL[0-3]\b", ui.title_for(tier)), ui.title_for(tier)


def test_p1_the_detail_toggle_does_not_weaken_the_refusal_keys(qt_app):
    """展开明细之后：默认焦点仍在「拒绝」，Enter/Space 仍不构成允许，Esc 仍是取消。"""
    decisions: list[str] = []
    dialog = ui.ExecConfirmDialog(_long_presentation(), digest_hint="d")
    dialog.bind(lambda _rid, decision, _nonce: decisions.append(decision))
    try:
        dialog.show()
        qt_app.processEvents()
        assert dialog.deny_button.hasFocus(), "默认焦点必须仍在「拒绝」"
        QTest.mouseClick(dialog.argv_toggle, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        assert dialog.argv_view.isVisible()
        QTest.keyClick(dialog, Qt.Key.Key_Space)
        QTest.keyClick(dialog, Qt.Key.Key_Return)
        qt_app.processEvents()
        assert decisions == [], "Enter/Space 在任何状态下都不许构成允许"
        dialog.allow_button.click()
        qt_app.processEvents()
        assert decisions == [], "程序化激活仍然不算授权"
        QTest.keyClick(QApplication.focusWidget() or dialog, Qt.Key.Key_Escape)
        qt_app.processEvents()
        assert decisions == [DECISION_CANCELLED], "Esc 必须仍然是取消（不许被新按钮吃掉）"
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_the_allow_button_is_reachable_by_keyboard_and_enter_on_it_allows(qt_app, monkeypatch):
    """Tab 能走到「允许本次执行」；在它上面按回车算一次真实授权（2026-11-23）。

    安全侧没有变：默认焦点与默认回车仍然落在「拒绝」上（`§1.7`）。改前允许键是
    `NoFocus`，只用键盘的人**永远无法**允许执行——而审批卡上同一类按钮一直是可达的。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    decided: list[str] = []
    try:
        dialog.bind(lambda _rid, decision, _nonce, _digest="": decided.append(decision))
        monkeypatch.setattr(dialog, "_real_activation", lambda: True)
        assert dialog.allow_button.focusPolicy() != Qt.FocusPolicy.NoFocus
        dialog.show()
        qt_app.processEvents()
        dialog.allow_button.setFocus(Qt.FocusReason.TabFocusReason)
        qt_app.processEvents()
        assert dialog.allow_button.hasFocus()
        QTest.keyClick(dialog.allow_button, Qt.Key.Key_Return)
        qt_app.processEvents()
        assert decided == ["allow"], decided
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_a_programmatic_click_on_allow_still_does_not_decide(qt_app):
    """键盘可达不等于放行程序化激活：`click()` 依旧不产生授权。"""
    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    decided: list[str] = []
    try:
        dialog.bind(lambda _rid, decision, _nonce, _digest="": decided.append(decision))
        dialog.allow_button.click()
        qt_app.processEvents()
        assert decided == [], decided
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


# ------------------------------------------------ 旧引擎执行确认：真实按键派发（审查 #6）
def test_enter_on_the_focused_allow_button_settles_without_any_monkeypatch(qt_app):
    """不打补丁：显示对话框（生产就是 `setModal(True)` + `show()`）、焦点在「允许」，
    真实 Enter 必须结算 allow。"""
    from PySide6.QtTest import QTest

    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    decided: list[str] = []
    try:
        dialog.bind(lambda _rid, decision, _nonce, _digest="": decided.append(decision))
        dialog.show()
        qt_app.processEvents()
        assert QApplication.activeModalWidget() is dialog, "这不是生产那种模态对话框"
        dialog.allow_button.setFocus(Qt.FocusReason.TabFocusReason)
        qt_app.processEvents()
        assert dialog.allow_button.hasFocus()
        QTest.keyClick(dialog.allow_button, Qt.Key.Key_Return)
        qt_app.processEvents()
        assert decided == [DECISION_ALLOW], decided
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_space_on_the_focused_allow_button_settles_without_any_monkeypatch(qt_app):
    """空格与回车必须同一条真实授权判据（Qt 的空格是**松开**时才发 clicked）。"""
    from PySide6.QtTest import QTest

    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    decided: list[str] = []
    try:
        dialog.bind(lambda _rid, decision, _nonce, _digest="": decided.append(decision))
        dialog.show()
        qt_app.processEvents()
        dialog.allow_button.setFocus(Qt.FocusReason.TabFocusReason)
        qt_app.processEvents()
        QTest.keyClick(dialog.allow_button, Qt.Key.Key_Space)
        qt_app.processEvents()
        assert decided == [DECISION_ALLOW], decided
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_enter_without_moving_the_focus_never_allows(qt_app):
    """默认焦点在「拒绝」：直接回车不许变成允许（§1.7 的默认方向）。"""
    from PySide6.QtTest import QTest

    dialog = ui.ExecConfirmDialog(_presentation(), digest_hint="d")
    decided: list[str] = []
    try:
        dialog.bind(lambda _rid, decision, _nonce, _digest="": decided.append(decision))
        dialog.show()
        qt_app.processEvents()
        assert dialog.deny_button.hasFocus(), "默认焦点不在安全侧"
        QTest.keyClick(dialog.deny_button, Qt.Key.Key_Return)
        QTest.keyClick(dialog, Qt.Key.Key_Return)
        qt_app.processEvents()
        assert DECISION_ALLOW not in decided, decided
    finally:
        dialog.deleteLater()
        qt_app.processEvents()


def test_the_broker_path_settles_allow_from_the_keyboard(qt_app):
    """端到端：走生产那条 `QtConfirmBroker.ask` → 真窗口 → 焦点在允许 → Enter → 结算。"""
    from PySide6.QtTest import QTest

    broker = ui.QtConfirmBroker()
    thread, box = _ask_in_thread(broker, _presentation(), digest="digest-kbd")
    try:
        assert _pump(qt_app, lambda: broker.dialog_for("req-1") is not None)
        dialog = broker.dialog_for("req-1")
        dialog.allow_button.setFocus(Qt.FocusReason.TabFocusReason)
        qt_app.processEvents()
        QTest.keyClick(dialog.allow_button, Qt.Key.Key_Return)
        qt_app.processEvents()
        thread.join(10)
        assert box.get("decision") is not None, "键盘回车没有把决定送回协调器"
        assert box["decision"].decision == DECISION_ALLOW, box["decision"]
    finally:
        broker.close("req-1", "cancelled")
        qt_app.processEvents()
