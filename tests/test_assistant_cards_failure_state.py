# -*- coding: utf-8 -*-
"""失败卡的运行态行与"能不能发消息"两级判据（2026-11-25）。

三件事各是一条验收：

1. **能选模型 ≠ 能发消息**：`model_configured` 只看模型名与地址，缺密钥时第一句必定
   失败，而首屏当时说"已就绪"。`chat_ready` 在它之上多问一句，缺密钥的证据只来自
   **发生过的事**（401/403 那一轮），不读系统钥匙串（首屏读它实测要付 ~850 ms，
   详见 `cards._AUTH_REFUSED` 的说明）。
2. **运行态标题与它的动作贴身**：改前"标题 → 重试"实测隔 589px（标题吃掉了整行余量）。
3. **失败块正文与标题文字同列**：改前正文 x=484、标题 x=506，差的是图形那一列 22px。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtGui import QFontMetrics  # noqa: E402
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(times: int = 6) -> None:
    for _ in range(times):
        app.processEvents()


class _SettingsHost(QWidget):
    """面板替身：`open_model_settings` 沿父链找的就是这两个接缝。"""

    def __init__(self) -> None:
        super().__init__()
        self.opened = 0
        self.settings_host = self
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)

    def open_settings(self) -> None:
        self.opened += 1

    def open_category(self) -> None:
        self.opened += 10


@pytest.fixture
def host():
    widget = _SettingsHost()
    widget.resize(940, 680)
    widget.setStyleSheet(theme.stylesheet(None))
    widget.show()
    try:
        yield widget
    finally:
        widget.hide()
        widget.deleteLater()
        _pump()


def _bubble(host, *, width: int = 720, config=None, reason: str = "") -> asst_cards.AssistantBubble:
    bubble = asst_cards.AssistantBubble(
        asst_cards.ROLE_ASSISTANT, "", host, config=config)
    host._layout.addWidget(bubble)
    bubble.apply_available_width(width)
    bubble.show()
    bubble.set_state(asst_cards.STATE_STREAMING)
    if reason:
        bubble.fail(reason)
    _pump()
    return bubble


# ---------------------------------------------------------------- 1. 两级判据
def test_chat_ready_says_no_when_the_model_fields_are_empty(tmp_path):
    """第一级就不成立时，第二级也必须是"发不出去"（同一个字段判据，不是两套）。"""
    config = Config(base=tmp_path)
    settings = config.chat_settings()
    provider = settings.active_config
    provider.model = ""
    provider.base_url = ""
    config.set_chat_settings(settings)

    assert asst_cards.model_configured(config) is False
    assert asst_cards.chat_ready(config) is False
    assert asst_cards.empty_intents(config) == (asst_cards.EMPTY_INTENT_CONNECT_MODEL,)
    assert asst_cards.empty_hint(config) == ""


def test_a_fresh_config_is_optimistic_because_nothing_was_refused_yet(tmp_path):
    """**没有证据时不许指认用户"没配"**：旧流程写在默认条目名下的钥匙读不出来会冤枉人。"""
    config = Config(base=tmp_path)
    assert asst_cards.chat_ready(config) is True
    assert len(asst_cards.empty_intents(config)) >= 2
    assert asst_cards.empty_hint(config)


def test_a_refused_key_downgrades_the_empty_state_to_the_real_next_step(tmp_path, host):
    """401/403 之后空态不再说"已就绪"：只剩「先连上一个模型」那一行，说明行收起来。"""
    config = Config(base=tmp_path)
    bubble = _bubble(host, config=config, reason="provider 返回 401：invalid_api_key")
    try:
        assert asst_cards.is_credential_failure(bubble.detail_text()) is True
        assert asst_cards.chat_ready(config) is False
        assert asst_cards.empty_intents(config) == (asst_cards.EMPTY_INTENT_CONNECT_MODEL,)
        assert asst_cards.empty_hint(config) == "", "发不出去时不许再承诺「说一句就好」"
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_the_evidence_belongs_to_one_config_instance(tmp_path, host):
    """证据跟着**这一份配置**走：换一份配置（重启 / 另开面板）就重新乐观。"""
    refused = Config(base=tmp_path)
    bubble = _bubble(host, config=refused, reason="403 forbidden")
    try:
        assert asst_cards.chat_ready(refused) is False
        assert asst_cards.chat_ready(Config(base=tmp_path)) is True
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_saving_a_new_key_clears_the_evidence(tmp_path, host):
    """存了新密钥 ⇒ 凭据条目换了 ⇒ 身份对不上，证据自动作废（不需要失效信号）。"""
    config = Config(base=tmp_path)
    bubble = _bubble(host, config=config, reason="401 unauthorized")
    try:
        assert asst_cards.chat_ready(config) is False
        settings = config.chat_settings()
        settings.active_config.api_key_ref = "provider/assistant/0123456789abcdef"
        config.set_chat_settings(settings)
        assert asst_cards.chat_ready(config) is True
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_a_plain_network_failure_is_not_a_key_problem(tmp_path, host):
    """只有凭据/权限那一档才降级：网络超时不该让空态改口说"没连上模型"。"""
    config = Config(base=tmp_path)
    bubble = _bubble(host, config=config, reason="timeout: 连不上模型服务")
    try:
        assert asst_cards.is_credential_failure(bubble.detail_text()) is False
        assert asst_cards.chat_ready(config) is True
    finally:
        bubble.hide()
        bubble.deleteLater()


# ---------------------------------------------------------------- 2. 标题与动作贴身
@pytest.mark.parametrize("width", [720, 540])
def test_the_runtime_action_sits_right_after_the_title_text(host, width):
    """标题不吃余量：动作紧跟在文字后面（改前 589px 的空白）。"""
    bubble = _bubble(host, width=width, reason="模型服务拒了这次请求 401")
    try:
        metrics = QFontMetrics(bubble.runtime_text.fontMetrics())
        text_end = (bubble.runtime_text.mapTo(bubble.surface, bubble.runtime_text.rect().topLeft()).x()
                    + metrics.horizontalAdvance(bubble.runtime_text.text()))
        action_left = bubble._retry_short.mapTo(
            bubble.surface, bubble._retry_short.rect().topLeft()).x()
        assert bubble.runtime_text.width() <= metrics.horizontalAdvance(
            bubble.runtime_text.text()) + asst_cards.RUNTIME_GLYPH_COLUMN * 2, (
            "标题的宽度上限是它自己的单行宽度，不许吃满整行")
        assert 0 <= action_left - text_end <= 24, (action_left, text_end)
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_a_long_title_still_uses_the_whole_row(host):
    """反向守卫：长标题照旧铺满整行（贴身的另一半是"长文案不被挤成窄条"）。"""
    reason = "provider 返回 429：当前额度不足；已重试 2 次，最后一次在 12:41:07 放弃。"
    bubble = _bubble(host, width=440, reason=reason)
    try:
        assert bubble.runtime_text.width() > 120, bubble.runtime_text.width()
    finally:
        bubble.hide()
        bubble.deleteLater()


# ---------------------------------------------------------------- 3. 正文与标题同列
def test_the_failure_body_lines_up_with_the_title_text(host):
    """失败块的正文（原始错误）与标题**文字**同列，不再左出 22px。"""
    bubble = _bubble(host, reason="provider 返回 401：unauthorized")
    try:
        bubble.detail_toggle.click()
        _pump()
        assert bubble.details_expanded() is True
        title_x = bubble.runtime_text.mapTo(
            bubble.surface, bubble.runtime_text.rect().topLeft()).x()
        body_x = bubble.detail_label.mapTo(
            bubble.surface, bubble.detail_label.rect().topLeft()).x()
        assert title_x == asst_cards.RUNTIME_GLYPH_COLUMN, title_x
        assert body_x == title_x, (body_x, title_x)
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_a_finished_turn_keeps_its_body_on_the_bubble_edge(host):
    """反向守卫：运行态行不在屏上时正文回到气泡左边——不留没有对位物的悬挂缩进。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "", host)
    host._layout.addWidget(bubble)
    bubble.apply_available_width(720)
    bubble.show()
    bubble.finish("归档完了。")
    bubble.set_conclusion("这一轮做完了。", "")
    _pump()
    try:
        assert bubble.runtime_row.isHidden()
        assert bubble.conclusion_label.mapTo(
            bubble.surface, bubble.conclusion_label.rect().topLeft()).x() == 0
    finally:
        bubble.hide()
        bubble.deleteLater()


# ---------------------------------------------------------------- 失败页那一枚动作
def test_a_refused_key_turns_the_retry_action_into_go_fill_a_key(host):
    """401/403 的唯一出路不是"再试一次"，所以那枚按钮改叫「去填密钥」并去设置页。"""
    bubble = _bubble(host, reason="provider 返回 403：forbidden")
    try:
        assert bubble._retry_short.text() == asst_cards.FIX_KEY_TEXT
        assert bubble._retry_short.toolTip() == asst_cards.FIX_KEY_TIP
        typed = []
        bubble.retry_requested.connect(lambda: typed.append(True))
        bubble._retry_short.click()
        _pump()
        assert typed == [], "这一档不许把「再试一次」接上（同一个拒绝会再来一次）"
        assert host.opened == 11, "点了要去设置页的「模型与连接」那一类"
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_other_failures_keep_the_plain_retry(host):
    """反向守卫：网络/超时那一档仍是「重试」，点了真的重发（不误伤正常恢复路径）。"""
    bubble = _bubble(host, reason="timeout: 连不上模型服务")
    try:
        assert bubble._retry_short.text() == "重试"
        typed = []
        bubble.retry_requested.connect(lambda: typed.append(True))
        bubble._retry_short.click()
        _pump()
        assert typed == [True]
        assert host.opened == 0
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_the_stopped_card_keeps_its_own_wording(host):
    """停下不是失败：那一枚按钮说的是「接着做」（判据没被这次改动搅乱）。"""
    bubble = _bubble(host)
    bubble.stopped()
    _pump()
    try:
        assert bubble._retry_short.text() == "接着做"
        assert bubble._retry_short.toolTip() == ""
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_a_user_row_in_a_terminal_state_never_looks_for_the_retry_action(host):
    """非助手那一格也会被推进终态（steer_cancel 实测：终态打到了插话气泡上）。

    那一格没有运行态行，重试也不归它：状态投影只许画它自己有的东西。修前这里在
    `_sync_action_row` 里无条件取 `_retry_short`，于是终态一落就抛
    `AttributeError`——失败卡没画出来，整轮还卡在"正在写回答"。
    """
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_USER, "插一句", host)
    host._layout.addWidget(bubble)
    bubble.show()
    bubble.apply_available_width(720)
    bubble.set_state(asst_cards.STATE_FAILED)
    bubble.apply_available_width(600)      # 同一条投影的第二个入口
    _pump()
    try:
        assert bubble.state() == asst_cards.STATE_FAILED
        assert bubble.retry_button is None, "用户那一格没有重试入口"
    finally:
        bubble.hide()
        bubble.deleteLater()


# ---------------------------------------------------------------- 面板一侧的同一份判据
def test_the_composer_and_the_empty_state_follow_the_same_refusal(tmp_path):
    """真面板：401 之后**三处措辞一起变**（标题 / 占位 / 悬停）且发送键关上。

    这条守的是 `chrome.apply_model_gate` 的"一个判据管三处"，不是三条规则各写一遍。
    """
    from pet.assistant import chrome as asst_chrome
    from tests.test_assistant_panel import _last_bubble, _panel, _pump_deferred, _send

    panel, service, config = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        request_id = _send(panel, service, "跑一下测试")
        service.error.emit(request_id, "provider 返回 401：invalid_api_key")
        _pump_deferred()
        assert _last_bubble(panel).state() == asst_cards.STATE_FAILED

        panel.refresh_status()
        _pump_deferred()
        assert asst_cards.chat_ready(config) is False
        assert panel.empty_state.title.text() == asst_chrome.MODEL_MISSING_TITLE
        assert panel.input.placeholderText() == asst_chrome.MODEL_MISSING_PLACEHOLDER
        assert panel.input.toolTip() == asst_chrome.MODEL_MISSING_TIP
        assert panel.suggestion_texts() == [asst_cards.EMPTY_INTENT_CONNECT_MODEL[0]]
        assert panel.send_enabled() is False, "发不出去时发送键不许亮着"
    finally:
        panel.deleteLater()
        _pump_deferred()
