# -*- coding: utf-8 -*-
"""助手设置抽屉：免确认执行（完全授权）那一行（2026-10-25）。

这一行与同卡其它行**语义不同**：它是**即时写盘**的，而且开启方向要二次确认。
两条硬要求各自对应一个真实故障：

1. **开启必须过一次二次确认**（默认按钮与焦点都是「暂时不用」，Esc 同）：这是把
   「每条都问」改成「不问」的那一下，误触的默认方向必须是不放开。
2. **确认后当场落盘**（`set` + `save`）：若跟着抽屉底部的「保存」走，就会出现
   「抽屉显示开、磁盘是关、徽标不亮」这种自相矛盾的界面。
"""

from __future__ import annotations

import json
import os
import re
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.agent_exec import confirm as confirm_module  # noqa: E402
from pet.assistant import settings as settings_module  # noqa: E402
from pet.assistant.settings import AssistantSettingsDrawer  # noqa: E402
from pet.chat import exec_trust as trust_module  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

ROW_KEY = "chat_agent_exec_trust_mode"
CONFIG_FILE = "config.json"


def _cfg(tmp_path) -> Config:
    return Config(base=tmp_path)


def _drawer(tmp_path) -> AssistantSettingsDrawer:
    return AssistantSettingsDrawer(_cfg(tmp_path))


def _disk_values(tmp_path) -> dict:
    """盘上那份 config.json（路径来自 `pet.config`，不猜目录名）。"""
    from pet.config import APP_DIR_NAME

    path = tmp_path / APP_DIR_NAME / CONFIG_FILE
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 行本身


def test_the_row_exists_with_a_matching_default_and_short_copy(tmp_path):
    drawer = _drawer(tmp_path)
    try:
        toggle = drawer.rows[ROW_KEY]
        assert toggle.objectName() == "assistantChatAgentExecTrust"
        assert toggle.isChecked() is False, "默认是逐条确认：开关必须关着"
        assert ROW_KEY in settings_module.PERMISSION_KEYS

        hint = drawer.hint_for(ROW_KEY)
        assert hint and len(hint) <= 130, f"说明太长（{len(hint)} 字）：{hint}"
        assert "**" not in hint
        for fragment in ("不再问你", "内置配方", "不是沙箱", "免打扰期间也会执行",
                         "记录可查", "默认关"):
            assert fragment in hint, fragment
    finally:
        drawer.deleteLater()


def test_the_row_title_is_the_full_授权_wording(tmp_path):
    from pet.settings_widgets import SettingRow

    drawer = _drawer(tmp_path)
    try:
        row = drawer.findChild(SettingRow, f"settingRow_{ROW_KEY}")
        assert row is not None
        assert row.label.text() == "免确认执行（完全授权）"
        # 说明里必须如实告知「免打扰期间也会执行」（用户可见的知情面）。
        # 复审 P1-3 之后它收在「了解更多」里，读全文断言同一个事实。
        assert "免打扰" in drawer.hint_for(ROW_KEY)
        assert "免打扰" in drawer.detail_for(ROW_KEY)
        # 收起态虽然只有一行，也必须看得懂"开了会怎样"
        short = drawer.short_hint_for(ROW_KEY)
        assert "不再问" in short and "内置配方" in short, short
    finally:
        drawer.deleteLater()


def test_the_exec_row_copy_points_at_the_trust_row_below(tmp_path):
    """同卡上一行（`chat_agent_exec`）要把两件事说清：完全授权在哪、预算多少秒。"""
    drawer = _drawer(tmp_path)
    try:
        hint = drawer.hint_for("chat_agent_exec")
        assert "完全授权模式（下一行）下不再弹框" in hint
        assert "120 秒" in hint
        assert len(hint) <= 130, f"说明太长（{len(hint)} 字）：{hint}"
    finally:
        drawer.deleteLater()


def test_the_toggle_follows_the_disk_value(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        assert drawer.rows[ROW_KEY].isChecked() is True
        # refresh 不许触发二次确认（只挂 clicked，不挂 toggled）
        drawer.refresh()
        assert drawer.rows[ROW_KEY].isChecked() is True
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 开启方向


def test_cancelling_the_enable_writes_nothing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    asked: list[int] = []
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm",
                            lambda: (asked.append(1), False)[1])
        drawer.rows[ROW_KEY].click()
        assert asked == [1], "开启方向必须问一次"
        assert drawer.rows[ROW_KEY].isChecked() is False, "取消 → 开关回关"
        assert cfg.get(ROW_KEY) == "confirm"
        assert _disk_values(tmp_path).get(ROW_KEY) in (None, "confirm")
    finally:
        drawer.deleteLater()


def test_confirming_the_enable_writes_it_immediately(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    emitted: list[int] = []
    drawer.settings_saved.connect(lambda: emitted.append(1))
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        drawer.rows[ROW_KEY].click()
        assert cfg.get(ROW_KEY) == "always"
        assert drawer.rows[ROW_KEY].isChecked() is True
        # 当场落盘：另一个 Config 实例（不经抽屉）读盘也必须是 always
        assert Config(base=tmp_path).get(ROW_KEY) == "always"
        assert emitted == [1], "面板要收到一次保存信号去刷新徽标"
        assert drawer.save_status.isHidden(), "成功时不该留未保存提示"
    finally:
        drawer.deleteLater()


def test_a_failed_write_rolls_the_switch_back(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        cfg.save = lambda: False  # 落盘失败的确定注入面
        drawer.rows[ROW_KEY].click()
        assert drawer.rows[ROW_KEY].isChecked() is False, "写不进去就不许显示成开"
        assert cfg.get(ROW_KEY) == "confirm", "内存也要回退（否则重启仍是逐条确认）"
        assert not drawer.save_status.isHidden()
        assert "未保存" in drawer.save_status.text()
    finally:
        drawer.deleteLater()


def test_a_writing_error_is_reported_and_also_rolls_back(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)

        def _boom():
            raise OSError("磁盘已满")

        cfg.save = _boom
        drawer.rows[ROW_KEY].click()
        assert drawer.rows[ROW_KEY].isChecked() is False
        assert cfg.get(ROW_KEY) == "confirm"
        assert "未保存" in drawer.save_status.text()
        assert "OSError" in drawer.save_status.text()
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 关闭方向


def test_turning_it_off_needs_no_confirmation_and_writes_at_once(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        def _never():
            raise AssertionError("关闭方向不该弹二次确认")

        monkeypatch.setattr(drawer, "_ask_trust_confirm", _never)
        assert drawer.rows[ROW_KEY].isChecked() is True
        drawer.rows[ROW_KEY].click()
        assert drawer.rows[ROW_KEY].isChecked() is False
        assert cfg.get(ROW_KEY) == "confirm"
        assert Config(base=tmp_path).get(ROW_KEY) == "confirm"
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 二次确认框


def test_the_confirm_dialog_defaults_to_not_now():
    dialog = settings_module.trust_confirm_dialog()
    try:
        assert dialog.objectName() == "assistantTrustConfirm"
        assert dialog.windowTitle() == "开启免确认执行？"
        assert dialog.default_button.text() == "暂时不用"
        assert dialog.isModal()
        # 默认按钮 = 焦点，Esc 与它同向（都是"不放开"）
        assert dialog.default_button.isDefault() is True
        assert dialog.enable_button.isDefault() is False
        assert dialog.focusWidget() is dialog.default_button
        body = dialog.findChild(QLabel, "assistantTrustConfirmBody")
        assert body is not None
        assert body.textFormat() == Qt.TextFormat.PlainText
        text = body.text()
        for fragment in ("内置配方", "不是沙箱", "免打扰", "记录", "随时", "逐条确认"):
            assert fragment in text, fragment
        assert "**" not in text
    finally:
        dialog.deleteLater()


# ---------------------------------------------------------------- 保存往返


def test_a_plain_save_roundtrip_keeps_the_immediate_value(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        drawer.rows[ROW_KEY].click()
        assert cfg.get(ROW_KEY) == "always"

        drawer.rows["chat_agent_tool_rounds"].setValue(3)
        assert drawer.save() is True
        assert cfg.get(ROW_KEY) == "always", "普通保存不许把即时写盘的档位改回去"
        assert Config(base=tmp_path).get(ROW_KEY) == "always"
        assert drawer.rows[ROW_KEY].isChecked() is True
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- P0-1：发布时机
# 授权档位是**运行态**输入（确认面每次 `ask()` 现读），所以「先改内存、再等写盘」这段
# 窗口里 worker 已经能免确认执行了。契约只有一条：**落盘成功才发布给运行态**，
# 失败期间运行态一个字都不许变成 always。


def _presentation(request_id: str = "req-blocked") -> confirm_module.ConfirmPresentation:
    return confirm_module.ConfirmPresentation(
        request_id=request_id,
        recipe_id="py_run_file",
        effective_tier=3,
        argv_display=("python.exe", "-B", "slow.py"),
        cwd_role="workspace_root",
        timeout_s=60,
        title="确认执行",
        risk_lines=confirm_module.risk_lines_for(3),
    )


def _broker_for(cfg, config_dir) -> trust_module.TrustConfirmBroker:
    """生产形态的确认面：内层真卡 + 授权档位包装器（档位每次 `ask()` 现读）。"""
    return trust_module.TrustConfirmBroker(
        confirm_module.ManualConfirmBroker(),
        trust_provider=lambda: trust_module.trust_active(cfg),
        config_dir=str(config_dir),
    )


def _ask_in_background(broker, presentation, *, expect_allowed: bool) -> dict:
    """在后台线程投一次真实的 `ask()`（写盘阻塞期间并发），返回决策容器。"""
    box: dict = {}

    def run() -> None:
        box["decision"] = broker.ask(
            presentation,
            request_digest="digest-blocked",
            window=confirm_module.ConfirmDeadline(10.0),
            on_shown=lambda: box.__setitem__("shown", box.get("shown", 0) + 1),
        )

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    inner = broker._inner  # noqa: SLF001 - 内层是这层包装器的注入面
    inner.wait_until_asked(after=0)
    box["inner_asks"] = inner.ask_count
    if not expect_allowed:
        assert inner.answer(presentation.request_id, confirm_module.DECISION_ALLOW)
    thread.join(20)
    assert not thread.is_alive(), "确认卡没有被放行（ask 卡住了）"
    return box


def test_p0_1_the_runtime_stays_on_confirm_until_the_write_really_lands(tmp_path, monkeypatch):
    """写盘阻塞期间：`trust_active` 全程 False，内层确认卡被真的弹到（一次）。"""
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    broker = _broker_for(cfg, tmp_path)
    observed: list = []
    real_save = cfg.save
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)

        def blocking_save():
            # 写盘**还在进行**（磁盘上仍是 confirm）：运行态此刻不许已经是 always。
            observed.append(("while-writing", trust_module.trust_active(cfg)))
            box = _ask_in_background(broker, _presentation(), expect_allowed=False)
            observed.append(("card-asked", box["inner_asks"]))
            observed.append(("card-decision", box["decision"].decision))
            observed.append(("shown", box.get("shown")))
            ok = real_save()
            observed.append(("after-write", trust_module.trust_active(cfg)))
            return ok

        monkeypatch.setattr(cfg, "save", blocking_save)
        drawer.rows[ROW_KEY].click()
    finally:
        drawer.deleteLater()

    assert ("while-writing", False) in observed, f"写盘期间运行态直接变成免确认了：{observed}"
    assert ("card-asked", 1) in observed, f"写盘期间内层确认卡没有被弹到：{observed}"
    assert ("card-decision", confirm_module.DECISION_ALLOW) in observed
    assert ("shown", 1) in observed, f"确认卡没有被真的展示（on_shown 应当恰好一次）：{observed}"
    assert ("after-write", True) in observed, f"落盘成功后运行态才该发布为免确认：{observed}"
    assert drawer.rows[ROW_KEY].isChecked() is True
    assert Config(base=tmp_path).get(ROW_KEY) == "always"


def test_p0_1_a_failed_write_never_authorises_and_the_switch_stays_off(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    observed: list = []
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)

        def failing_save():
            observed.append(("while-writing", trust_module.trust_active(cfg)))
            return False

        monkeypatch.setattr(cfg, "save", failing_save)
        drawer.rows[ROW_KEY].click()
        observed.append(("after-failure", trust_module.trust_active(cfg)))
    finally:
        drawer.deleteLater()

    assert ("while-writing", False) in observed, f"写盘期间运行态就已经免确认了：{observed}"
    assert ("after-failure", False) in observed, f"落盘失败后运行态仍被发布成免确认：{observed}"
    assert drawer.rows[ROW_KEY].isChecked() is False
    assert "未保存" in drawer.save_status.text()


# ---------------------------------------------------------------- P0-2：文案不许承诺目录围栏


def test_p0_2_the_copy_tells_the_truth_about_the_workspace_fence(tmp_path):
    """入口被限制在工作区 ≠ 被运行的代码被关在工作区里；两句话必须都在。"""
    drawer = _drawer(tmp_path)
    dialog = settings_module.trust_confirm_dialog()
    try:
        texts = {
            "行说明（收起态）": drawer.short_hint_for(ROW_KEY),
            "行说明（全文）": drawer.hint_for(ROW_KEY),
            "确认框正文": dialog.findChild(QLabel, "assistantTrustConfirmBody").text(),
        }
    finally:
        drawer.deleteLater()
        dialog.deleteLater()

    for name, text in texts.items():
        assert not re.search(r"只在[^。；]{0,10}目录", text), (
            f"{name} 仍然承诺「只在某个目录里」，但 py_run_file 跑的是任意 Python：{text}")
    # 「工作区」与「工作区外」必须同时出现在**解释边界**的那两处（入口受限 ≠ 代码受限）
    for name in ("行说明（全文）", "确认框正文"):
        assert "工作区" in texts[name], f"{name} 没有说清作用范围：{texts[name]}"
        assert "工作区外" in texts[name], texts[name]
    # 收起态那一行也要能判断后果，不能只用「内置配方」弱化
    short = texts["行说明（收起态）"]
    assert "权限" in short and "内置配方" in short, short
    # 既有断言保留：内置配方 / 不是沙箱 / 免打扰 / 记录 / 默认关
    full = texts["行说明（全文）"]
    for fragment in ("内置配方", "不是沙箱", "免打扰期间也会执行", "记录可查", "默认关"):
        assert fragment in full, fragment
    assert "联网" in full, f"被运行的代码能联网，这件事必须说：{full}"
    assert len(full) <= 130, f"说明太长（{len(full)} 字）：{full}"


# ---------------------------------------------------------------- P1-1：失败文案按真实档位


def test_p1_1_a_failed_close_says_it_is_still_always(tmp_path, monkeypatch):
    """从 always 关回确认**失败**时真实状态仍是 always：文案不许说"已回退到逐条确认"。"""
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        monkeypatch.setattr(cfg, "save", lambda: False)
        drawer.rows[ROW_KEY].click()
        text = drawer.save_status.text()
        assert "关闭未成功" in text and "免确认执行" in text, text
        assert "已回退到逐条确认" not in text, f"文案在撒谎（真实状态仍是免确认）：{text}"
        assert drawer.rows[ROW_KEY].isChecked() is True, "真实档位仍是 always，开关不许显示成关"
        assert trust_module.trust_active(cfg) is True, "关不掉就必须还在免确认执行"
    finally:
        drawer.deleteLater()


def test_p1_1_a_failed_open_says_it_fell_back_to_confirm(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        monkeypatch.setattr(cfg, "save", lambda: False)
        drawer.rows[ROW_KEY].click()
        text = drawer.save_status.text()
        assert "已回退到逐条确认" in text, text
        assert "仍在免确认执行" not in text, text
        assert drawer.rows[ROW_KEY].isChecked() is False
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- P1：回显读已提交值
# 授权档位那一行的开关以前读 `config.get`（内存）。设置面是 `SlotRoutedConfig`（主配置 +
# 每宠档案两路），主配置还有未保存草稿时 `reload()` 跳过整份重读，于是外部入口撤权之后
# 内存里仍是旧的 `always`：开关显示"开"，而运行态（broker 与徽标）已经是 `confirm`。
# 方向安全（不会多执行一次），但界面在撒谎。契约：回显与 broker 读**同一份已提交值**。


def test_p1_the_toggle_shows_the_committed_value_while_a_draft_is_pending(tmp_path):
    from pet.chat.exec_trust import trust_active
    from pet.settings_slot_config import route_settings_config

    main = Config(base=tmp_path)
    main.set(ROW_KEY, "always")
    assert main.save() is True

    cfg = route_settings_config(Config(base=tmp_path, instance_id="slot-0"))
    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert drawer.rows[ROW_KEY].isChecked() is True

        cfg.set("chat_agent_tool_rounds", 3)      # 用户改了别的行还没保存
        assert cfg._pending_main, "用例前提：主配置这一路有未保存草稿"

        other = Config(base=tmp_path)             # 外部入口撤权并落盘
        other.set(ROW_KEY, "confirm")
        assert other.save() is True

        cfg.reload()                               # 抽屉重开前的那次对齐
        assert trust_active(cfg) is False, "撤权被未保存草稿挡住了"
        assert cfg.get(ROW_KEY) == "always", "用例前提：内存里仍是旧值（草稿挡住了重读）"

        drawer.refresh_trust_toggle()              # 抽屉重开
        assert drawer.rows[ROW_KEY].isChecked() is False, (
            "开关回显读的是内存旧值：运行态已是 confirm，界面却说还开着")
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- P1-3：授权行只维护自己
# 即时写盘的授权行以前在**成功**时清掉整个 `_unsaved_reason` 并隐藏状态行：别的行（人设、
# 写入目录）还没保存的草稿提示就此消失——用户以为"都存好了"，而那些改动还在控件里、
# 磁盘上一个字节都没写。契约：这一行只清自己的反馈，别人的未保存状态照旧可见。


def test_p1_3_the_trust_row_does_not_wipe_the_forms_unsaved_draft(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        drawer.persona_edit.setPlainText("你是我的助理，说话短一点")
        assert drawer.is_dirty() is True
        assert not drawer.save_status.isHidden()

        drawer.rows[ROW_KEY].click()          # 授权开关：即时写盘成功

        assert cfg.get(ROW_KEY) == "always", "授权行仍然即时写盘"
        assert drawer.persona_edit.toPlainText() == "你是我的助理，说话短一点", (
            "授权开关把人设草稿吞了")
        assert drawer.is_dirty() is True, "人设仍是草稿（用户没点保存）"
        assert not drawer.save_status.isHidden(), "别的行还有未保存，角标不许被抹掉"
        assert "未保存" in drawer.save_status.text()
    finally:
        drawer.deleteLater()


def test_p1_3_the_trust_row_own_failure_clears_after_a_later_success(tmp_path, monkeypatch):
    """这一行自己的反馈仍然由它自己收：写失败 → 再写成功之后那条失败提示要消失。"""
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        monkeypatch.setattr(cfg, "save", lambda: False)
        drawer.rows[ROW_KEY].click()
        assert not drawer.save_status.isHidden()
        assert "未保存" in drawer.save_status.text()

        monkeypatch.setattr(cfg, "save", lambda: True)
        drawer.rows[ROW_KEY].click()
        assert drawer.is_dirty() is False, "这一行不是草稿：控件跟着盘走"
        assert drawer.save_status.isHidden(), "自己的失败提示要随这次成功消失"
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- P1-1：显式提交不许被基线吞掉
def _other_writer(tmp_path, mode: str) -> None:
    """另一个入口（独立设置进程）直接改盘上那一份授权档位。"""
    other = Config(base=tmp_path)
    other.set(ROW_KEY, mode)
    assert other.save() is True


def test_p1_1_an_explicit_submission_equal_to_a_stale_baseline_still_lands(tmp_path, monkeypatch):
    """用户点了「开」，磁盘就必须是开：显式提交过这一键时不能当成"没改过"。

    复现（复审三审给的六步）：
    ① 本进程把档位开成 ``always`` 并落盘（基线因此也是 always）；
    ② 外部入口把盘上改成 ``confirm``；
    ③ 本进程只刷新授权快照（`refresh_persisted_authorization`，草稿路径用的就是它）——
       于是"已提交档位"= confirm，而**编辑基线仍停在 always**；
    ④ 抽屉按已提交值显示"关"，用户点开；
    ⑤ `set(always) + save()`：旧实现看 `before == after`（基线 always == 本地 always）就
       判"没改过"，合并时保留磁盘那份 confirm —— 保存**成功**但一点也没生效；
    ⑥ 界面却按入参回显成"开"：开关开着、磁盘与 broker 都是关。
    """
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")          # ①
    assert cfg.save() is True
    _other_writer(tmp_path, "confirm")  # ②
    assert cfg.refresh_persisted_authorization() is True   # ③
    assert cfg.persisted_get(ROW_KEY) == "confirm"
    assert cfg._save_baseline.get(ROW_KEY) == "always", "用例前提：编辑基线还停在 always"

    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert drawer.rows[ROW_KEY].isChecked() is False, "用例前提：抽屉按已提交值显示关"
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        drawer.rows[ROW_KEY].click()    # ④⑤
        assert drawer.rows[ROW_KEY].isChecked() is True
    finally:
        drawer.deleteLater()

    assert _disk_values(tmp_path).get(ROW_KEY) == "always", (
        "用户显式点了开、保存也报了成功，磁盘却还是 confirm")
    assert trust_module.trust_active(cfg) is True, "运行态必须跟上已落盘的 always"
    assert drawer.rows[ROW_KEY].isChecked() is trust_module.trust_active(cfg), (
        "回显必须读已提交值，不许把入参当成结果")


def test_p1_1_a_persona_only_save_does_not_rewrite_the_stale_authorization(tmp_path):
    """反例：用户没动授权行、只保存人设 → 授权行一个字节都不写。

    显式写集合只收**这次真的被 set 过**的键，不许把"内存里还留着旧 always"当成提交意愿，
    否则一次人设保存就会把外部刚撤掉的免确认重新写回磁盘。
    """
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")
    assert cfg.save() is True
    _other_writer(tmp_path, "confirm")
    assert cfg.refresh_persisted_authorization() is True
    assert cfg.get(ROW_KEY) == "always", "用例前提：内存与编辑基线还停在 always"

    drawer = AssistantSettingsDrawer(cfg)
    try:
        drawer.persona_edit.setPlainText("只改人设，不碰授权行")
        assert drawer.save() is True
    finally:
        drawer.deleteLater()

    assert _disk_values(tmp_path).get(ROW_KEY) == "confirm", (
        "没动授权行，旧 always 却被当成显式提交写回磁盘")
    assert trust_module.trust_active(cfg) is False


# ---------------------------------------------------------------- P0-1：回滚不是提交
# astra 四审的阻断项：`_rollback_exec_trust` 用 `config.set()` 把内存退回操作前的档位，
# 而 `set()` 会把这个键登记成「调用方点名要写」（`Config._explicit_keys`），路由层还留下
# `_pending_main`。窄刷新（草稿挡住整份重读时走的那条）只更新已提交快照，两个待写区
# 一个都不动，于是下一次**无关**保存按显式提交把磁盘强覆盖回旧档位——而且那次没有任何
# 确认框。回滚的语义必须是「恢复操作前的样子」，不是「再提一次旧值」。


def _router(tmp_path):
    from pet.settings_slot_config import route_settings_config

    return route_settings_config(Config(base=tmp_path, instance_id="slot-0"))


def test_p0_1_a_failed_rollback_never_rewrites_the_disk_on_a_later_unrelated_save(
        tmp_path, monkeypatch):
    """always → 关闭失败（回滚）→ 另一实例关到 confirm → 窄刷新 → 只保存人设 → 仍是 confirm。"""
    from pet.chat.exec_trust import trust_active

    _other_writer(tmp_path, "always")               # ① 盘上已经是免确认
    cfg = _router(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    real_save = cfg.save
    try:
        cfg.set("chat_agent_tool_rounds", 3)        # 一条合法的未保存草稿（挡住整份重读）
        assert drawer.rows[ROW_KEY].isChecked() is True

        monkeypatch.setattr(cfg, "save", lambda: False)   # ② 关闭方向写盘失败
        drawer.rows[ROW_KEY].click()

        assert drawer.rows[ROW_KEY].isChecked() is True, "关闭失败：磁盘上仍是 always"
        assert ROW_KEY not in cfg._pending_main, "回滚在路由层留下了待写登记"
        assert ROW_KEY not in cfg._main._explicit_keys, "回滚被登记成一次新的显式提交"
        assert "chat_agent_tool_rounds" in cfg._pending_main, "回滚误删了别的行的合法草稿"

        _other_writer(tmp_path, "confirm")          # ③ 另一入口成功撤权
        cfg.reload()                                # ④ 有草稿 → 只做窄刷新
        assert trust_active(cfg) is False, "窄刷新没读到磁盘上的 confirm"
        assert cfg.get(ROW_KEY) == "always", "用例前提：内存与编辑基线还停在旧档位"

        monkeypatch.setattr(cfg, "save", real_save)          # ⑤ 用户只保存人设
        drawer.persona_edit.setPlainText("只改人设，不碰授权行")
        assert drawer.save() is True
    finally:
        drawer.deleteLater()

    assert _disk_values(tmp_path).get(ROW_KEY) == "confirm", (
        "回滚留下的写意图被一次人设保存重放，磁盘又被改回 always（这次没有确认框）")
    assert trust_active(cfg) is False, "磁盘是 confirm，运行态却仍是免确认"
    assert ROW_KEY not in cfg._main._explicit_keys, "授权键的写意图残留到了下一次保存"
    assert _disk_values(tmp_path).get("assistant_persona") == "只改人设，不碰授权行", (
        "用例前提：人设那次保存真的落盘了")


def test_p0_1_a_rollback_keeps_the_deliberate_path_writable(tmp_path, monkeypatch):
    """回滚只是「不产生写意图」，不许把用户主动再点一次的普通路径也堵死。"""
    from pet.chat.exec_trust import trust_active

    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    real_save = cfg.save
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        monkeypatch.setattr(cfg, "save", lambda: False)
        drawer.rows[ROW_KEY].click()                # 开：写盘失败 → 回滚
        assert cfg.get(ROW_KEY) == "confirm", "回滚没把内存退回操作前的档位"
        assert drawer.rows[ROW_KEY].isChecked() is False

        monkeypatch.setattr(cfg, "save", real_save)
        drawer.rows[ROW_KEY].click()                # 再点一次：正常路径
        assert _disk_values(tmp_path).get(ROW_KEY) == "always", (
            "回滚把正常提交路径一起堵死了：用户再点了一次，磁盘没变")
        assert trust_active(cfg) is True
        assert ROW_KEY not in cfg._explicit_keys, "落盘成功后显式写集合必须清空"
    finally:
        drawer.deleteLater()


def test_p0_1_a_rollback_keeps_a_pre_existing_write_intent(tmp_path, monkeypatch):
    """操作前就有授权写意图时，回滚只把它退回原样——不许一律清空。"""
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")
    assert cfg.save() is True
    cfg.set(ROW_KEY, "always")   # 操作前：另一条路径已经点名要写这一键（还没落盘）
    assert ROW_KEY in cfg._explicit_keys
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(cfg, "save", lambda: False)
        drawer.rows[ROW_KEY].click()                # 关：写盘失败 → 回滚
        assert cfg.get(ROW_KEY) == "always", "回滚没恢复到操作前的值"
        assert ROW_KEY in cfg._explicit_keys, "回滚把操作前就存在的写意图误删了"
    finally:
        drawer.deleteLater()
def test_p0_1_a_failed_rollback_restores_the_memory_value_not_the_committed_one(
        tmp_path, monkeypatch):
    """窄刷新之后「已提交档位」与「内存值」分叉：回滚必须还原内存原值。

    astra 五审：`previous` 取的是已提交快照，回滚把它回填进内存，于是内存里留下一份
    相对编辑基线的普通差异（内存 always / 基线 confirm），下一次**无关**保存照样把
    always 写出去——不靠显式提交，走普通差异那条路。回滚要还原的是"操作前内存里是
    什么"，不是"盘上现在是什么"。
    """
    from pet.chat.exec_trust import trust_active

    cfg = _router(tmp_path)                     # 盘上 confirm，内存/基线都是 confirm
    cfg.set("chat_agent_tool_rounds", 3)        # 一条合法草稿：让 reload 走窄刷新
    assert cfg.get(ROW_KEY) == "confirm"

    _other_writer(tmp_path, "always")           # 另一个入口把盘上改成 always
    cfg.reload()                                # 有草稿 → 只换已提交快照
    assert trust_active(cfg) is True, "窄刷新没读到盘上的 always"
    assert cfg.get(ROW_KEY) == "confirm", "用例前提：内存与编辑基线仍停在 confirm"

    drawer = AssistantSettingsDrawer(cfg)
    real_save = cfg.save
    try:
        assert drawer.rows[ROW_KEY].isChecked() is True
        monkeypatch.setattr(cfg, "save", lambda: False)
        drawer.rows[ROW_KEY].click()            # 关 → 写盘失败 → 回滚

        assert cfg.get(ROW_KEY) == "confirm", (
            "回滚把内存填成了已提交档位 always（相对基线的普通差异就此成立）")
        assert cfg._main.data.get(ROW_KEY) == cfg._main._save_baseline.get(ROW_KEY), (
            "回滚之后内存与编辑基线不该在这一键上分叉")
        assert ROW_KEY not in cfg._main._explicit_keys, "回滚被登记成一次新的显式提交"
        assert "chat_agent_tool_rounds" in cfg._pending_main, "回滚误删了别的行的合法草稿"

        _other_writer(tmp_path, "confirm")      # 另一个入口成功撤权
        cfg.reload()                            # 仍走窄刷新
        assert trust_active(cfg) is False

        monkeypatch.setattr(cfg, "save", real_save)      # 用户只保存人设
        drawer.persona_edit.setPlainText("只改人设，不碰授权行")
        assert drawer.save() is True
    finally:
        drawer.deleteLater()

    assert _disk_values(tmp_path).get(ROW_KEY) == "confirm", (
        "回滚留下的普通差异被一次人设保存重放，磁盘又被改回 always（这次没有确认框）")
    assert trust_active(cfg) is False, "磁盘是 confirm，运行态却仍是免确认"
    assert _disk_values(tmp_path).get("assistant_persona") == "只改人设，不碰授权行"
