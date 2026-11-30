# -*- coding: utf-8 -*-
"""空态：**不摆建议卡片阵**，只有"先连上一个模型"这一行（Kimi Code 参考 §3.5）。

2026-11-24 用户点名：空态就是 logo + 标题 + 一行说明 + 输入框，没有三张建议卡
（`docs/KIMICODE-UI-REFERENCE-2026-11-21.md` §3.5）。所以本文件从"三条建议跟着
能力开关消失"改钉新设计的三件事：

1. **默认一条建议都没有**：模型连上了，空态只剩标题与那一行说明——推荐做什么
   是用户自己的事，不由界面替他决定；
2. **唯一保留的那一行是「先连上一个模型」**：模型没连上时它是此刻唯一能做的事，
   点它去设置页（不是填输入框）；这条不许被"撤建议阵"顺手删掉；
3. **说明行仍按真实能力裁剪**：关掉的开关不许出现在"说一句就好"的承诺里——
   建议阵撤了，但这半句承诺的纪律没撤。

旧的"三条建议按开关收敛 / 兜底一条 / 三条永远在"那几条断言守的是**被用户否决的
设计**（建议卡片阵），随它一起下线；它们原本防的"画做不到的饼"并没有消失，而是
上面第 3 条（说明行）继续守着。

另外两条硬边界照旧：开窗零请求、不读凭据。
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
def test_a_configured_model_leaves_no_suggestion_array(tmp_path):
    """模型连上了：空态**一条建议都不摆**（说的那半句由 `empty_hint` 负责）。"""
    config = _config(tmp_path)
    assert _titles(config) == []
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


def test_tools_off_never_brings_a_suggestion_back(tmp_path):
    """反方向：拨开关**不会**把撤掉的建议阵拨回来（空态只有那一条「先连上模型」）。"""
    for flags in ({}, {"chat_agent_tools": False}, {"chat_agent_write_enabled": False},
                  {"chat_agent_exec": False}):
        config = _config(tmp_path, **flags)
        assert _titles(config) == [], flags


# ---------------------------------------------------------------- 3. 唯一保留的那一行
def test_no_capability_still_says_how_to_get_started(tmp_path):
    """能力全关时不摆任何建议，但也不会冒出"聊两句"这类废行。"""
    config = _config(tmp_path, chat_agent_tools=False, chat_agent_write_enabled=False,
                     chat_agent_exec=False)
    assert asst_cards.empty_intents(config) == ()
    assert asst_cards.empty_hint(config).strip(), "全关时那句说明要指出开关在设置里"


# ---------------------------------------------------------------- 4. 面板行为
def test_panel_suggestions_follow_the_model_not_the_switches(tmp_path):
    """面板：换开关不改变空态（一条都没有）；模型掉线才长出那一行。"""
    panel, _service, config = _panel(tmp_path)
    try:
        assert panel.suggestion_texts() == []
        config.set("chat_agent_write_enabled", False)
        panel.refresh_status()
        _pump_deferred()
        assert panel.suggestion_texts() == []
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


def test_panel_shows_no_suggestion_rows_with_capabilities_on(tmp_path):
    panel, _service, _config_ = _panel(tmp_path)
    try:
        assert panel.empty_state.suggestions == []
        assert panel.suggestion_texts() == []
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
        assert len(visible) == 3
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
        assert asst_cards.empty_intents(config) == ()
        assert asst_cards.empty_hint(config)
        state = asst_cards.AssistantEmptyState(config=config)
        try:
            assert state.suggestion_texts() == []
        finally:
            state.deleteLater()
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
