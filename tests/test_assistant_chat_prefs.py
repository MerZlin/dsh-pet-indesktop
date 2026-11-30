# -*- coding: utf-8 -*-
"""两个界面偏好（步骤折叠密度 / 忙时发送行为）与步骤展开态的机器判据。

盯三件事，每件都要**默认不改观感**：

1. 折叠密度三档各自真的改变卡片留几行，出厂 = 8 行（`ui_prefs.STEP_DENSITY_*`）；
2. 忙时按回车的那一档：出厂 = **排队**（`turn_queue` 那份用户口径），改成「立即插话」之后
   Enter 才插话，而 `Ctrl+Enter` 永远是**另一档**（两条路在任何一档下都留着）；
3. 两块折叠区（思考 / 工具步骤）**都记**得住：上一轮亲手摊开，下一张卡按那一档起步。

写盘一律走真实路径：设置页下拉 → `save_local_values`；展开态 → `ui_prefs.set_steps_expanded`
（与 `harness_session.set_reasoning_preference` 同一条口径）。所以"持久化"这一条是拿**新开的
`Config`**（等价于重启后 `reload()`）验的，不是读内存里那份。
"""

from __future__ import annotations

import os
import types
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import ui_prefs  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, _send  # noqa: E402

app = QApplication.instance() or QApplication([])

ROOT = Path(__file__).resolve().parents[1]


def _reload(tmp_path) -> Config:
    """按磁盘那一份新造一个 `Config`（`__init__` 里就会 `reload()`：等价于重启后读回）。"""
    return Config(base=tmp_path)


def _bubble(config, *, role=asst_cards.ROLE_ASSISTANT) -> asst_cards.AssistantBubble:
    bubble = asst_cards.AssistantBubble(role, "", config=config)
    bubble.resize(760, 400)
    return bubble


def _pick(combo, index):
    """模拟用户在下拉里选了第 `index` 项（走 `activated`：程序回填不发它）。"""
    combo.setCurrentIndex(index)
    combo.activated.emit(index)


def _busy_panel(tmp_path):
    """一个真的在跑回合的面板（忙时那几档的判据只在忙时成立）。"""
    panel, service, cfg = _panel(tmp_path)
    rid = _send(panel, service, "长任务")
    return panel, service, cfg, rid


# =============================================================== 1. 折叠密度
def test_the_density_defaults_to_the_standard_eight_lines(tmp_path):
    """出厂档 = 标准 = 8 行：`cards.DEFAULT_STEP_LINES` 就是它的别名。"""
    config = Config(base=tmp_path)
    assert ui_prefs.step_density(config) == ui_prefs.DENSITY_STANDARD
    assert ui_prefs.step_density_lines(config) == 8
    # 卡片那个常量是默认档的别名（不是第二份数字）：两边一起变，观感不漂。
    assert asst_cards.DEFAULT_STEP_LINES == 8 == ui_prefs.step_density_lines(config)


def test_each_density_tier_really_changes_how_many_step_rows_stay(tmp_path):
    """三档各自生效：卡片只留最近的 N 行，N 来自档位表（4 / 8 / 14）。"""
    kept = {}
    for mode in ui_prefs.STEP_DENSITY_MODES:
        config = Config(base=tmp_path / mode)
        config.set(ui_prefs.STEP_DENSITY_KEY, mode)
        bubble = _bubble(config)
        try:
            for index in range(20):
                bubble.steps.add_line(f"第 {index} 步")
            lines = bubble.steps.lines()
            kept[mode] = len(lines)
            assert len(lines) == ui_prefs.STEP_DENSITY_LINES[mode]
            # 留的是**最近**那几步（越早的工具进度越没用），不是最早那几步
            assert lines[-1] == "第 19 步"
            assert lines[0] == f"第 {20 - ui_prefs.STEP_DENSITY_LINES[mode]} 步"
        finally:
            bubble.deleteLater()
    assert kept == {ui_prefs.DENSITY_COMPACT: 4, ui_prefs.DENSITY_STANDARD: 8,
                    ui_prefs.DENSITY_ROOMY: 14}


def test_an_unknown_density_falls_back_to_the_standard_tier(tmp_path):
    """手改坏的取值按出厂档收口：不静默造第四档，也不让卡片和设置页各说一套。"""
    config = Config(base=tmp_path)
    config.set(ui_prefs.STEP_DENSITY_KEY, "dense")
    assert ui_prefs.step_density(config) == ui_prefs.DENSITY_STANDARD
    assert ui_prefs.step_density_lines(config) == 8


def test_the_density_written_in_settings_survives_a_restart(tmp_path):
    """设置页选完就落盘；**新开的 `Config`**（= 重启）读回那一档，新卡片照它裁。"""
    from pet.assistant.execution_page import ExecutionPage

    page = ExecutionPage(Config(base=tmp_path))
    try:
        combo = page.density_combo
        # 下拉项的文字与档位表逐位对齐（行数只有 `STEP_DENSITY_LINES` 一处字面量）
        assert [combo.itemData(index) for index in range(combo.count())] == list(
            ui_prefs.STEP_DENSITY_MODES)
        assert combo.itemText(0) == "紧凑（4 行）"
        assert combo.currentData() == ui_prefs.DENSITY_STANDARD, "出厂回显标准档"
        _pick(combo, ui_prefs.STEP_DENSITY_MODES.index(ui_prefs.DENSITY_ROOMY))
    finally:
        page.deleteLater()

    fresh = _reload(tmp_path)
    assert fresh.get(ui_prefs.STEP_DENSITY_KEY) == ui_prefs.DENSITY_ROOMY, (
        "这个键不在 `Config.reload()` 白名单里就是写盘却读不回来")
    bubble = _bubble(fresh)
    try:
        for index in range(20):
            bubble.steps.add_line(f"第 {index} 步")
        assert len(bubble.steps.lines()) == 14, "重启后新建的卡片要按记住的那一档裁"
    finally:
        bubble.deleteLater()


# =============================================================== 2. 忙时发送
def test_busy_enter_queues_by_default(tmp_path):
    """出厂档：忙时按回车 = **排队**（这一轮结束后自动发出），不是插话。"""
    config = Config(base=tmp_path)
    assert ui_prefs.busy_send_mode(config) == ui_prefs.BUSY_QUEUE
    assert ui_prefs.busy_send_steers(config) is False

    panel, _service, _cfg, _rid = _busy_panel(tmp_path)
    try:
        panel.set_input_text("再补一件")
        panel.send_message()
        app.processEvents()
        assert panel.queue_count() == 1, "忙时回车要进队列"
        assert panel.steering_pending() == 0, "默认不许插进正在跑的这一轮"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_busy_enter_steers_once_the_setting_says_so(tmp_path):
    """改成立即插话：同一句回车变成补充（进队列的那条路一条都不该有）。"""
    panel, service, cfg, _rid = _busy_panel(tmp_path)
    try:
        cfg.set(ui_prefs.BUSY_SEND_KEY, ui_prefs.BUSY_STEER)
        assert ui_prefs.busy_send_steers(cfg) is True
        panel.set_input_text("改成这句")
        panel.send_message()
        app.processEvents()
        assert panel.steering_pending() == 1, "这一档下回车就是插话"
        assert panel.queue_count() == 0
    finally:
        panel.deleteLater()
        _pump_deferred()
        del service


def test_the_shortcut_takes_the_other_branch_in_both_modes(tmp_path):
    """`Ctrl+Enter` = 与 Enter 相反的那一档（出厂插话；改成插话之后是排队）。"""
    panel, _service, cfg, _rid = _busy_panel(tmp_path)
    try:
        panel.set_input_text("显式插一句")
        panel._send_from_shortcut(panel)
        app.processEvents()
        assert panel.steering_pending() == 1, "出厂档下 Ctrl+Enter 是插话"

        cfg.set(ui_prefs.BUSY_SEND_KEY, ui_prefs.BUSY_STEER)
        panel.set_input_text("显式排一条")
        panel._send_from_shortcut(panel)
        app.processEvents()
        assert panel.queue_count() == 1, "改成插话之后 Ctrl+Enter 是排队"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_shortcut_never_bypasses_the_input_routing(tmp_path):
    """`Ctrl+Enter` 在「立即插话」档下是排队，但**不许**绕过三条前置分流。

    命令、待答问题的回答、需要联网确认的那一句，都必须在**同一个归类入口**
    （`send_message`）被接走，只有"排队 vs 插话"这一个决定不同。曾经这一档直接调
    `queue_message("")`：忙时输入 `/stop` 会被当成一句话排进队列——命令不执行，这一轮
    也停不下来；对提问的回答会被挪到回合之后；需要联网确认的那句连问都不问。
    """
    panel, _service, cfg, _rid = _busy_panel(tmp_path)
    try:
        cfg.set(ui_prefs.BUSY_SEND_KEY, ui_prefs.BUSY_STEER)
        assert ui_prefs.busy_send_steers(cfg) is True, "这一档下 Ctrl+Enter 该走排队"
        panel.set_input_text("/help")
        panel._send_from_shortcut(panel)
        app.processEvents()
        assert panel.queue_count() == 0, "命令被当成一条消息排进了队列"
        assert panel.steering_pending() == 0, "命令不该被当成补充插进这一轮"
        assert panel.state_text() == "帮助", (
            f"Ctrl+Enter 没走命令通道：状态行 {panel.state_text()!r}")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_composer_copy_follows_the_setting(tmp_path):
    """占位符与发送键悬停说明**一起**跟着档位翻：不许出现"设置说插话、提示还写排队"。"""
    panel, _service, cfg, _rid = _busy_panel(tmp_path)
    try:
        assert panel.input.placeholderText() == asst_cards.COMPOSER_BUSY_HINT
        tip = panel.send_button.toolTip()
        assert "排队" in tip and "这一轮" in tip and "Ctrl+Enter" in tip, tip

        cfg.set(ui_prefs.BUSY_SEND_KEY, ui_prefs.BUSY_STEER)
        panel._set_busy(True)                       # 同一处重建两句话（真实重绘路径）
        app.processEvents()
        assert panel.input.placeholderText() == asst_cards.COMPOSER_BUSY_STEER_HINT
        tip = panel.send_button.toolTip()
        assert "插话" in tip and "这一轮" in tip and "Ctrl+Enter" in tip, tip
        assert "排队" in tip, "另一档在哪一键也要说清"
        assert asst_cards.COMPOSER_BUSY_STEER_HINT != asst_cards.COMPOSER_BUSY_HINT
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---- 键盘入口与"两句话同步"（同属上面「忙时发送」这一节）
def test_the_keypad_enter_flips_the_same_way_as_the_main_enter(tmp_path):
    """小键盘的 `Ctrl+Enter` 与主键盘的 `Ctrl+Return` 是**同一个动作**（两档都验）。

    Qt 里 `Qt.Key_Enter`（小键盘）与 `Qt.Key_Return`（主键盘）是两个**不同的键码**：
    只注册后者的话，小键盘那一下不是"没反应"，而是落进输入区那个事件过滤器（它只认
    Shift 修饰），被当成**普通发送**发出去——于是选了「立即插话」的用户按它去排队、
    出厂档下按它去插话，两档都做成了**相反**的那一件事。

    按键走真窗口（`QTest.keyClick(QWindow, …)`）：`QTest.keyClick(widget, …)` 直接把
    事件塞给控件、绕过 `QShortcutMap`，那样测不到"这个键码有没有被人接住"。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    panel, _service, cfg, _rid = _busy_panel(tmp_path)
    try:
        panel.show()                    # `WidgetWithChildrenShortcut` 只在可见窗口里生效
        app.processEvents()
        window = panel.windowHandle()
        assert window is not None

        def press(key):
            panel.set_input_text("按一下")
            panel.input.setFocus()
            app.processEvents()
            QTest.keyClick(window, key, Qt.KeyboardModifier.ControlModifier)
            app.processEvents()

        # 出厂档（忙时 Enter = 排队）：Ctrl 版两把键盘都要翻到**插话**
        press(Qt.Key.Key_Enter)
        assert panel.steering_pending() == 1, "小键盘 Ctrl+Enter 没翻档（被当成普通发送了）"
        assert panel.queue_count() == 0
        press(Qt.Key.Key_Return)
        assert panel.steering_pending() == 2
        assert panel.queue_count() == 0

        # 改成立即插话之后：同样的两下都要翻到**排队**
        cfg.set(ui_prefs.BUSY_SEND_KEY, ui_prefs.BUSY_STEER)
        press(Qt.Key.Key_Enter)
        assert panel.queue_count() == 1, "这一档下小键盘 Ctrl+Enter 该排队"
        press(Qt.Key.Key_Return)
        assert panel.queue_count() == 2
        assert panel.steering_pending() == 2, "主键盘那一下不许退回成插话"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_settings_save_moves_the_placeholder_and_the_tooltip_together(tmp_path):
    """设置热更新之后，占位符与发送键悬停说明**同时**换（走真实的保存路径）。

    复现：忙时把那一档改成「立即插话」并保存，占位符当场变了，发送键却还承诺
    "Enter 排队"——悬停说明只在 `_set_busy()` 里写，而这一拍根本没有回合边界。
    两句话说的是同一件事（忙时 Enter 走哪一档），只更新一句就是让同一屏自相矛盾。
    """
    panel, _service, cfg, _rid = _busy_panel(tmp_path)
    try:
        assert panel.input.placeholderText() == asst_cards.COMPOSER_BUSY_HINT
        assert panel.send_button.toolTip() == asst_cards.COMPOSER_QUEUE_TIP

        cfg.set(ui_prefs.BUSY_SEND_KEY, ui_prefs.BUSY_STEER)
        panel._on_settings_saved()          # 设置页保存后真正的那一条刷新路径
        app.processEvents()

        assert panel.input.placeholderText() == asst_cards.COMPOSER_BUSY_STEER_HINT
        assert panel.send_button.toolTip() == asst_cards.COMPOSER_STEER_TIP, (
            f"占位符说插话、悬停还写排队：{panel.send_button.toolTip()!r}")
    finally:
        panel.deleteLater()
        _pump_deferred()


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


def test_the_thinking_expansion_is_rebuilt_from_the_remembered_preference(tmp_path):
    """思考面板那一侧也要按记住的那一档起步（与步骤那一侧同一形态）。

    复现：偏好在盘上是 `True`，新造的 `Config` 也读回 `True`，可新卡收到思考、收口之后
    按钮仍未勾选——写侧记了，读侧却写死成"用户没展开过"。所以这一条盯的是**读侧**：
    气泡构造时读 `harness_session.reasoning_preference`，用它初始化本卡的意图位，
    系统随后的收口（`settle_thinking`）才留得住用户选的那一档。

    激活路径仍是活投影/活偏好，不是一份冻结的布尔：偏好为 `False` 时同样要收起。
    """
    config = Config(base=tmp_path)
    assert session_mod.reasoning_preference(config) is False, "出厂：思考收成一行摘要"
    collapsed = _bubble(config)
    try:
        collapsed.thinking.append_reasoning("先看一眼日志")
        collapsed.settle_thinking()
        assert collapsed.thinking.toggle.isChecked() is False
        assert collapsed.thinking.body.isHidden() is True
    finally:
        collapsed.deleteLater()

    session_mod.set_reasoning_preference(config, True)
    fresh = _reload(tmp_path)
    assert session_mod.reasoning_preference(fresh) is True, (
        "这个键不在 `Config.reload()` 白名单里就是写盘却读不回来")
    remembered = _bubble(fresh)
    try:
        remembered.thinking.append_reasoning("先看一眼日志")
        remembered.settle_thinking()
        assert remembered.thinking.toggle.isChecked() is True, (
            "偏好是摊开，新卡收口后不许折回去")
        assert remembered.thinking.body.isHidden() is False
    finally:
        remembered.deleteLater()


def test_both_expansion_handlers_write_the_same_way(tmp_path):
    """两处折叠态的写侧是同一套实现（`harness_lane` 那两个处理器），一起验。

    为什么不用真 lane：这条判据只关于"写进配置"，绑上真实类的方法就够了；真 lane 那条
    接线由下面那条静态判据盯着（它是唯一会漂的地方）。
    """
    config = Config(base=tmp_path)
    host = types.SimpleNamespace(panel=types.SimpleNamespace(config=config))
    reason = types.MethodType(lane_mod.HarnessLane._remember_reasoning_preference, host)
    steps = types.MethodType(lane_mod.HarnessLane._remember_steps_preference, host)

    steps(True)
    assert _reload(tmp_path).get(ui_prefs.STEPS_EXPANDED_KEY) is True
    steps(False)
    assert _reload(tmp_path).get(ui_prefs.STEPS_EXPANDED_KEY) is False
    reason(True)
    assert _reload(tmp_path).get("assistant_reasoning_expanded") is True
    reason(False)
    assert _reload(tmp_path).get("assistant_reasoning_expanded") is False


def test_both_bool_preferences_go_through_the_one_write_helper(tmp_path, monkeypatch):
    """两条「点一下就记」的偏好只走 `ui_prefs.persist_bool` 这一份实现。

    为什么盯这个：写侧原先是两份逐句手抄的 try/set/save（只差键名与日志文案），
    两侧的行为用例都绿、漂开了也不会有任何一条红——所以判据盯的是"由谁写"，
    而不只是"写进去了没有"。替身替换的正是机关本身，两条 setter 各传自己的键与值。
    """
    seen = []
    monkeypatch.setattr(ui_prefs, "persist_bool", lambda *args: seen.append(args))
    config = Config(base=tmp_path)
    ui_prefs.set_steps_expanded(config, True)
    session_mod.set_reasoning_preference(config, True)
    assert [(key, value) for _config, key, value, _label in seen] == [
        (ui_prefs.STEPS_EXPANDED_KEY, True),
        (session_mod.REASONING_EXPANDED_KEY, True),
    ]


def test_the_step_preference_is_connected_next_to_the_thinking_one():
    """两条接线必须成对出现：只接一个就是本批修掉的那个"一个记得一个不记得"。"""
    source = (ROOT / "pet" / "assistant" / "harness_lane.py").read_text(encoding="utf-8")
    assert "bubble.thinking_preference.connect(self._remember_reasoning_preference)" in source
    assert "bubble.steps_preference.connect(self._remember_steps_preference)" in source


# =============================================================== 4. 配置默认值
def test_config_defaults_match_the_prefs_module(tmp_path):
    """`pet/config.py` 的出厂值必须与 `ui_prefs` 的默认档同值（两处字面量，一个判据）。"""
    config = Config(base=tmp_path)
    assert config.get("assistant_step_density") == ui_prefs.STEP_DENSITY_DEFAULT
    assert config.get("assistant_busy_send") == ui_prefs.BUSY_SEND_DEFAULT
    assert config.get("assistant_steps_expanded") is ui_prefs.steps_expanded(config)
    # 出厂值 = 引入这两档**之前**的行为：8 行 + 排队
    assert config.get("assistant_step_density") == "standard"
    assert config.get("assistant_busy_send") == "queue"
