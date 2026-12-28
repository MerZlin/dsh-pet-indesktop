# -*- coding: utf-8 -*-
"""两个界面偏好（步骤展开态 / 思考展开态）、折叠行数固定值与忙时发送固定口径的机器判据。

盯三件事：

1. 折叠窗口 = 产品固定值 4 行（2026-11-30 设置瘦身：三档与设置行一起删除，卡片不再读
   配置——旧配置里写着宽松也仍是 4 行，那条"它真的不在了"的判据在这里）；
2. 忙时发送**没有选项**（2026-11-30 A5）：Enter 恒排队（本轮结束后发出）、`Ctrl+Enter`
   恒插话，设置页上那一行与该档配置键都已删除——剩下的判据是"两个键各做一件事"，
   不是"哪一档更默认"；
3. 两块折叠区（思考 / 工具步骤）**都记**得住：上一轮亲手摊开，下一张卡按那一档起步。

写盘一律走真实路径：展开态走 `ui_prefs.set_steps_expanded`（与
`harness_session.set_reasoning_preference` 同一条口径）。所以"持久化"这一条是拿**新开的
`Config`**（等价于重启后 `reload()`）验的，不是读内存里那份。
"""

from __future__ import annotations

import os
import types
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import ui_prefs  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, _send  # noqa: E402

app = QApplication.instance() or QApplication([])

ROOT = Path(__file__).resolve().parents[1]


def _reload(tmp_path) -> Config:
    """按磁盘那一份新造一个 `Config`（`__init__` 里就会 `reload()`：等价于重启后读回）。"""
    return Config(base=tmp_path)


def _bubble(config, *, role=asst_cards.ROLE_ASSISTANT) -> asst_cards.AssistantBubble:
    bubble = asst_cards.AssistantBubble(role, "", config=config)
    bubble.resize(760, 400)
    return bubble


# =============================================================== 1. 折叠行数（产品固定值）
def test_the_step_window_is_the_product_four_lines(tmp_path):
    """折叠窗口是**产品固定值** 4 行：`cards.DEFAULT_STEP_LINES` 就是它的别名。

    2026-11-30（设置瘦身第一批）：三档与设置项都删了，卡片不再读配置——所以这里比的
    是"卡片真的留几行"与那个常量，而不是"配置里选了哪一档"。
    """
    config = Config(base=tmp_path)
    assert ui_prefs.STEP_LINES == 4
    assert asst_cards.DEFAULT_STEP_LINES == ui_prefs.STEP_LINES
    bubble = _bubble(config)
    try:
        for index in range(20):
            bubble.steps.add_line(f"第 {index} 步")
        lines = bubble.steps.lines()
        assert len(lines) == 4
        # 留的是**最近**那几步（越早的工具进度越没用），不是最早那几步
        assert lines[-1] == "第 19 步"
        assert lines[0] == "第 16 步"
    finally:
        bubble.deleteLater()


def test_an_old_density_on_disk_no_longer_decides_how_many_rows_stay(tmp_path):
    """旧配置里的档位**不再生效**——不是"藏起来还照读"。

    产品口径（用户原话）：「只删设置行有啥用勒？」所以这里钉的是**读侧**：盘上写着
    宽松 / 标准 / 脏值，屏上都只有 4 行。旧值仍留在盘上（键没删，`legacy_config_keys`），
    只是没人读它。
    """
    for stale in ("roomy", "standard", "dense", ""):
        base = tmp_path / (stale or "empty")
        config = Config(base=base)
        config.set("assistant_step_density", stale)
        assert config.save() is True
        fresh = _reload(base)
        assert fresh.get("assistant_step_density") in (stale, "compact"), (
            "兼容键仍要能读回盘上那份值（不丢旧数据）")
        bubble = _bubble(fresh)
        try:
            for index in range(20):
                bubble.steps.add_line(f"第 {index} 步")
            assert len(bubble.steps.lines()) == 4, f"旧值 {stale!r} 还在决定行数"
        finally:
            bubble.deleteLater()


def test_the_step_density_setting_is_gone(tmp_path):
    """那一行、那个下拉、那三档、那几条文案**全删了**：行数不再由用户决定。"""
    from pet.assistant import settings_copy
    from pet.assistant.execution_page import ExecutionPage

    assert not [name for name in dir(ui_prefs) if "DENSITY" in name]
    assert not [name for name in dir(ui_prefs) if name.startswith("step_density")]
    assert not [name for name in dir(settings_copy) if name.startswith("EXEC_STEP_DENSITY")]
    assert not any("工具步骤显示几行" == text for text in settings_copy.ALL_COPY)

    page = ExecutionPage(Config(base=tmp_path))
    try:
        assert not hasattr(page, "density_combo")
        # 正控制：同一页上确实能按 objectName 找到另一个下拉，证明下面那条"找不到"不是
        # 因为查找本身失效（`findChild` 传错类型会静默返回空表）。
        assert page.findChild(QWidget, "assistantKeepRunningOnClose") is page.close_combo
        assert page.findChild(QWidget, "assistantStepDensity") is None
    finally:
        page.deleteLater()

    # 兼容键仍在出厂表里（旧用户的值不丢），但已无读点：它在
    # `pet/features.py::legacy_config_keys` 里，不在 `config_keys` 里。
    from pet.features import FEATURES

    assert "assistant_step_density" in FEATURES["assistant"].legacy_config_keys
    assert "assistant_step_density" not in FEATURES["assistant"].config_keys


# =============================================================== 2. 忙时发送（固定口径）
def test_the_busy_send_setting_is_gone(tmp_path):
    """A5：那一档、那一行、那个键**全删了**，不留"读配置但永远 false"的死开关。"""
    from pet.assistant import settings_copy

    assert not [name for name in dir(ui_prefs) if name.startswith("BUSY_")]
    assert not [name for name in dir(ui_prefs) if name.startswith("busy_")]
    assert not [name for name in dir(settings_copy) if name.startswith("EXEC_BUSY_SEND")]
    assert not any("这一轮还在跑时按回车" == text for text in settings_copy.ALL_COPY)

    from pet.assistant.execution_page import ExecutionPage

    page = ExecutionPage(Config(base=tmp_path))
    try:
        assert not hasattr(page, "busy_combo")
        # 正控制：同一页上确实能按 objectName 找到另一个下拉，证明下面那条"找不到"不是
        # 因为查找本身失效（`findChildren` 传错类型会静默返回空表）。
        assert page.findChild(QWidget, "assistantKeepRunningOnClose") is page.close_combo
        assert page.findChild(QWidget, "assistantBusySend") is None
    finally:
        page.deleteLater()

    # 配置里也不再有这个键：出厂表与 reload 白名单都不收它（`test_config_schema` 那份
    # 键集快照会连同这条一起变红，两处都改才算删干净）。
    config = Config(base=tmp_path)
    assert "assistant_busy_send" not in config.data


# =============================================================== 3. 展开态记忆
def test_the_step_expansion_is_remembered_and_rebuilt(tmp_path):
    """用户亲手摊开 → 记进配置 → 下一张卡按那一档起步（与思考面板成对）。"""
    config = Config(base=tmp_path)
    assert ui_prefs.steps_expanded(config) is False, "出厂：摘要行才是常态"
    bubble = _bubble(config)
    try:
        assert bubble.steps.collapsed() is True
        bubble.steps.add_line("读一份资料")
        recorded: list[bool] = []
        bubble.steps_preference.connect(recorded.append)
        bubble.steps.toggle.click()                 # 用户亲手摊开
        assert bubble.steps.collapsed() is False
        assert recorded == [True], "用户那一下要报给写侧（程序自己的收放不许报）"
        bubble.steps.toggle.click()                 # 再收起来
        assert recorded == [True, False]
    finally:
        bubble.deleteLater()

    ui_prefs.set_steps_expanded(config, True)
    assert _reload(tmp_path).get(ui_prefs.STEPS_EXPANDED_KEY) is True, (
        "这个键同样要在 `Config.reload()` 白名单里（否则重启就忘了）")
    remembered = _bubble(_reload(tmp_path))
    try:
        remembered.steps.add_line("读一份资料")
        assert remembered.steps.collapsed() is False, "重建的卡片按记住的那一档起步"
        # 系统随后的收口（终态 `collapse()`）不许把用户选的这一档折回去
        remembered.steps.collapse()
        assert remembered.steps.collapsed() is False
    finally:
        remembered.deleteLater()


def test_thinking_expansion_is_local_to_each_message_and_new_messages_start_collapsed(tmp_path):
    config = Config(base=tmp_path)
    config.set("assistant_reasoning_expanded", True)
    first, second, fresh = (_bubble(config) for _ in range(3))
    try:
        for bubble in (first, second, fresh):
            bubble.thinking.append_reasoning("思考片段")
        first.thinking.toggle.click()
        assert first.thinking.toggle.isChecked() is True
        assert second.thinking.toggle.isChecked() is False
        assert fresh.thinking.toggle.isChecked() is False
        first.settle_thinking()
        second.settle_thinking()
        fresh.settle_thinking()
        assert first.thinking.body.isHidden() is False
        assert second.thinking.body.isHidden() is True
        assert fresh.thinking.body.isHidden() is True
    finally:
        for bubble in (first, second, fresh):
            bubble.deleteLater()


def test_step_expansion_preference_still_persists(tmp_path):
    config = Config(base=tmp_path)
    host = types.SimpleNamespace(panel=types.SimpleNamespace(config=config))
    steps = types.MethodType(lane_mod.HarnessLane._remember_steps_preference, host)
    steps(True)
    assert _reload(tmp_path).get(ui_prefs.STEPS_EXPANDED_KEY) is True
    steps(False)
    assert _reload(tmp_path).get(ui_prefs.STEPS_EXPANDED_KEY) is False


def test_step_expansion_uses_the_shared_write_helper(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ui_prefs, "persist_bool", lambda *args: seen.append(args))
    config = Config(base=tmp_path)
    ui_prefs.set_steps_expanded(config, True)
    assert [(key, value) for _config, key, value, _label in seen] == [
        (ui_prefs.STEPS_EXPANDED_KEY, True),
    ]


def test_thinking_expansion_is_not_connected_to_a_global_preference():
    source = (ROOT / "pet" / "assistant" / "harness_lane.py").read_text(encoding="utf-8")
    assert "bubble.thinking_preference.connect" not in source
    assert "bubble.steps_preference.connect(self._remember_steps_preference)" in source


# =============================================================== 4. 配置默认值
def test_config_defaults_match_the_prefs_module(tmp_path):
    """步骤设置与兼容键保持现有配置默认。"""
    config = Config(base=tmp_path)
    # 2026-11-30：密度已是兼容键（零读点），出厂值「compact」只为不丢旧用户盘上那份，
    # 屏上留几行由 `ui_prefs.STEP_LINES` 一处决定。
    assert config.get("assistant_step_density") == "compact"
    assert ui_prefs.STEP_LINES == 4
    assert config.get("assistant_steps_expanded") is ui_prefs.steps_expanded(config)


# ============================================ 3. 自动续作开关：只有 off→on 才是恢复事件
def test_autocontinue_off_to_on_is_the_only_resume_signal(tmp_path):
    """开关只在 off→on（且写盘成功）时发恢复信号；on→off 不是"继续"。"""
    from pet.assistant import goal_switch
    from pet.assistant.execution_page import ExecutionPage

    config = Config(base=tmp_path)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    assert config.save()
    page = ExecutionPage(config)
    try:
        page.refresh()
        fired = []
        page.goal_autocontinue_resumed.connect(lambda: fired.append(True))
        assert goal_switch.enabled(config) is True
        page.goal_autocontinue_toggle.click()          # on → off
        assert goal_switch.enabled(config) is False
        assert fired == [], "on→off 不是恢复事件"
        page.goal_autocontinue_toggle.click()          # off → on
        assert goal_switch.enabled(config) is True
        assert fired == [True]
        page.goal_autocontinue_toggle.click()          # on → off，仍然不发
        assert fired == [True]
    finally:
        page.deleteLater()
