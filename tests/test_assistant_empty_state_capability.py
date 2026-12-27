# -*- coding: utf-8 -*-
"""印象空态：少量真实工作入口，按能力过滤，模型未就绪时接入设置。

1. 纯文字与代码入口不需要工具；文件、资料与提醒只在对应能力存在时出现。
2. 模型未就绪时保留「先连上一个模型」，点击打开模型设置而非自动发送。
3. 说明行按同一能力事实裁剪；入口只填输入框，不替用户发送。
4. 开窗零网络请求、零凭据读取。
"""

from __future__ import annotations

import os
import socket
import urllib.request

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet import http_util  # noqa: E402
from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import turn as turn_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


def _config(tmp_path, **flags) -> Config:
    config = Config(base=tmp_path)
    for key, value in flags.items():
        config.set(key, value)
    return config


def _titles(config) -> list:
    return [row[0] for row in asst_cards.empty_intents(config)]


#: 空态文案里不许出现的**开发者 / 系统词**。判据只覆盖用户看得见的那两处（说明行 + 建议行的
#: 标题与说明）：复审第二轮 P2 点的就是说明行里的「跑命令」。
_DEV_WORDS = ("跑命令", "命令", "代码", "脚本", "终端", "python", "pytest", "git",
              "工作区", "argv", "配方", "fs_write")


# ---------------------------------------------------------------- 1. 默认空态
def test_a_configured_model_offers_a_small_real_work_set(tmp_path):
    """模型连上了：保留少量不需要额外能力就能做的真实工作入口。"""
    config = _config(tmp_path)
    assert _titles(config) == [row[0] for row in asst_cards.EMPTY_INTENTS[:2]]
    assert asst_cards.empty_hint(config) == asst_cards.EMPTY_HINT


def test_the_empty_state_copy_reads_like_a_personal_agent(tmp_path):
    """开窗第一屏说人话：不摆 coding agent 的词，也不把开关叫成「跑命令」。

    为什么单独钉一条：这是用户还没说第一句话时看到的全部文字，一个「跑命令」就把产品
    读成 coding agent（复审第二轮 P2）。建议阵撤了，但**唯一保留的那一行**与说明行
    仍然逐字受这条约束（模型没连上时那一行就是屏上唯一的建议）。
    """
    config = _config(tmp_path)
    hint = asst_cards.empty_hint(config)
    assert hint, "默认能力下说明行必须给出来"
    for word in _DEV_WORDS:
        assert word not in hint, f"说明行里还有开发者词：{word!r} in {hint!r}"
    for title, detail, *_rest in (asst_cards.EMPTY_INTENT_CONNECT_MODEL,):
        for text in (title, detail):
            for word in _DEV_WORDS:
                assert word not in text, f"建议行里还有开发者词：{word!r} in {text!r}"


def test_capability_facts_mirror_the_turn_truth(tmp_path):
    config = _config(tmp_path, chat_agent_tools=False, chat_agent_write_enabled=False,
                     chat_agent_exec=False)
    facts = turn_mod.capability_facts(config)
    assert facts.tools is False
    assert facts.write is False
    assert facts.exec is False
    # 与 turn.py 里真正用来装配的那几个读数逐位一致（不是第二套判定）
    assert facts.tools == turn_mod._tools_enabled(config)
    assert facts.write == turn_mod._write_enabled(config)
    assert facts.exec == turn_mod._exec_enabled(config)


# ---------------------------------------------------------------- 2. 说明行仍按开关收敛
def test_exec_off_removes_the_computer_hands_promise_from_the_hint(tmp_path):
    """执行关掉之后说明行不再承诺「操作电脑」（原来那句是「跑命令」）。"""
    assert "操作电脑" in asst_cards.empty_hint(_config(tmp_path))
    off = _config(tmp_path, chat_agent_exec=False)
    hint = asst_cards.empty_hint(off)
    assert "操作电脑" not in hint, hint
    assert "整理文件" in hint, hint


def test_tools_off_removes_every_tool_promise_from_the_hint(tmp_path):
    config = _config(tmp_path, chat_agent_tools=False)
    hint = asst_cards.empty_hint(config)
    for promise in ("整理文件", "操作电脑", "定提醒", "读资料"):
        assert promise not in hint, f"工具关掉了还在承诺「{promise}」：{hint}"


def test_tool_switches_keep_only_the_entries_that_remain_executable(tmp_path):
    """能力开关只移除对应工作：Agent 入口按真实能力出现，不足时用纯内容入口补位。"""
    agent_titles = {row[0] for row in asst_cards.EMPTY_AGENT_INTENTS}
    config = _config(tmp_path)
    assert set(_titles(config)) == agent_titles, "默认能力下先摆两条真实 Agent 工作"

    write_off = _config(tmp_path, chat_agent_write_enabled=False)
    assert "检查项目并修复失败测试" not in _titles(write_off)
    assert "让几个子任务并行评审" in _titles(write_off)
    assert len(_titles(write_off)) == asst_cards.EMPTY_INTENT_LIMIT

    exec_off = _config(tmp_path, chat_agent_exec=False)
    assert "检查项目并修复失败测试" not in _titles(exec_off)
    assert "让几个子任务并行评审" in _titles(exec_off)

    tools_off = _config(tmp_path, chat_agent_tools=False)
    assert not set(_titles(tools_off)) & agent_titles
    assert set(_titles(tools_off)) == {
        row[0] for row in asst_cards.EMPTY_FALLBACK_INTENTS}


# ---------------------------------------------------------------- 3. 唯一保留的那一行
def test_no_capability_still_says_how_to_get_started(tmp_path):
    """能力全关时仍保留纯内容工作，但不承诺工具、文件或提醒。"""
    config = _config(tmp_path, chat_agent_tools=False, chat_agent_write_enabled=False,
                     chat_agent_exec=False)
    assert asst_cards.empty_intents(config) == asst_cards.EMPTY_FALLBACK_INTENTS
    assert asst_cards.empty_hint(config).strip(), "全关时那句说明要指出开关在设置里"


# ---------------------------------------------------------------- 4. 面板行为
def test_panel_suggestions_follow_the_model_not_the_switches(tmp_path):
    """面板：能力开关只过滤对应工作；模型掉线时切换到模型设置入口。"""
    panel, _service, config = _panel(tmp_path)
    try:
        assert len(panel.suggestion_texts()) >= 2
        config.set("chat_agent_write_enabled", False)
        panel.refresh_status()
        _pump_deferred()
        assert len(panel.suggestion_texts()) >= 2
        settings = config.chat_settings()
        provider = settings.active_config
        provider.model = ""
        provider.base_url = ""
        config.set_chat_settings(settings)
        panel.refresh_status()
        _pump_deferred()
        assert panel.suggestion_texts() == [asst_cards.EMPTY_INTENT_CONNECT_MODEL[0]]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_panel_shows_real_work_suggestions_with_capabilities_on(tmp_path):
    panel, _service, _config_ = _panel(tmp_path)
    try:
        assert len(panel.empty_state.suggestions) >= 2
        assert len(panel.suggestion_texts()) >= 2
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_suggestion_click_only_fills_the_input_and_never_sends(tmp_path):
    # 断言一字未减：点建议**只填输入框、不发送**。产品默认空态不再摆建议阵，所以这里
    # 显式注入一组示例行（`SuggestionRow` 还在用：模型没连上时那一行就是它）；测的是行
    # 本身的行为，不该依赖产品的默认推荐。注入放在**构造期那次延迟刷新之后**，否则那一
    # 拍会用面板自己的配置（= 零行）把注入的行掀掉。
    panel, service, _config_ = _panel(tmp_path)
    try:
        _pump_deferred()
        panel.show()
        panel.empty_state.apply_capabilities(intents=asst_cards.EMPTY_INTENTS)
        _pump_deferred()
        visible = [row for row in panel.empty_state.suggestions if not row.isHidden()]
        assert len(visible) == len(asst_cards.EMPTY_INTENTS)
        visible[0].click()
        _pump_deferred()
        assert panel.input_text() == asst_cards.EMPTY_INTENTS[0][0]
        assert service.sent == [], "点建议绝不许替用户按发送"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 5. 开窗零请求

def test_building_the_empty_state_makes_no_network_request(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("空态判定不许联网 / 探测 provider")

    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(http_util, "dial", boom)   # 模型主链路的唯一连接出口
    config = _config(tmp_path)
    for flags in ({}, {"chat_agent_tools": False}, {"chat_agent_exec": False}):
        for key, value in flags.items():
            config.set(key, value)
        assert len(asst_cards.empty_intents(config)) >= 2
        assert asst_cards.empty_hint(config)
        state = asst_cards.AssistantEmptyState(config=config)
        try:
            assert len(state.suggestion_texts()) >= 2
        finally:
            state.deleteLater()
            _pump_deferred()


def test_agent_entries_are_first_and_only_fill_the_composer(tmp_path):
    """默认空态先给真实 Agent 工作入口；点击只填输入框，绝不自动发送。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.show()
        _pump_deferred()
        titles = panel.suggestion_texts()
        assert titles == [row[0] for row in asst_cards.EMPTY_AGENT_INTENTS]
        assert titles == ["检查项目并修复失败测试", "让几个子任务并行评审"]
        for row in panel.empty_state.suggestions:
            assert row.isVisibleTo(panel.empty_state)
        panel.empty_state.suggestions[0].click()
        _pump_deferred()
        assert panel.input_text() == "检查项目并修复失败测试"
        assert service.sent == [], "点空态入口只填输入，不自动发送"
        assert panel._bubbles == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_empty_state_does_not_touch_the_provider_list(tmp_path, monkeypatch):
    """能力判定只读 `chat_agent_*` 三个键 + 聊天服务商配置本身，**绝不碰凭据表**。

    ⑦ 之后（ops5.5 评审 P1-7）空态多了一条"连没连上模型"的事实，它由
    `ChatSettings.active_config` 的 `model` / `base_url` 判定，走的是
    `Config.chat_settings()`——那个方法顺带读一条 `chat_auto_compact`（它自己的既有
    实现，与"配没配模型"无关，但配置块没有第二个只读入口）。所以白名单按**实际读取
    面**收紧，同时把"不碰凭据"单独钉死：凭据解析与钥匙串在本用例里都是炸弹。
    """
    from pet.chat import models as chat_models

    touched = []
    original = Config.get

    def counting_get(self, key, default=None):
        touched.append(str(key))
        return original(self, key, default)

    def boom(*args, **kwargs):
        raise AssertionError("空态判定不许读凭据")

    monkeypatch.setattr(Config, "get", counting_get)
    monkeypatch.setattr(Config, "resolve_api_key", boom)
    monkeypatch.setattr(chat_models.SecretStore, "get", boom)
    config = _config(tmp_path)
    asst_cards.empty_intents(config)
    asst_cards.empty_hint(config)
    assert touched, "能力判定应该读配置（否则它凭什么知道开关状态）"
    allowed = {"feature_activation", "chat_auto_compact"}
    for key in touched:
        assert key.startswith("chat_agent_") or key in allowed, key
