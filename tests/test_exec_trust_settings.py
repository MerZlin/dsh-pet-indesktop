# -*- coding: utf-8 -*-
"""免确认执行（完全授权）这一档的**运行时**语义（B3 重建之后的落点）。

> **2026-11-21（设置页重构 B3，规格 §2.5 #23–#25 / 裁定 #2）**：`chat_agent_exec_trust_mode`
> 那一行、它的页内确认条（`trust_confirm`）与「已生效：…」都从设置页删除——权限档只活在
> 顶栏那枚权限按钮（`exec_trust_badge` + `mode_menu`）。这份文件因此从"抽屉那一行"的
> UI 判据收缩成"这一键的运行时判据"，一个字都没松的是下面四条：

1. **先落盘、后生效**：`trust_active` 读 `Config.persisted_get`，写盘还没回来的整段时间
   里运行态仍是 `confirm`；写失败时**全程**是 `confirm`。
2. **回滚不是一次提交**：失败回退走 `restore_without_intent`，不许留下"要点名写这个键"
   的写意图（否则下一次无关保存会把磁盘强覆盖回旧档位，而且没有确认框）。
3. **显式提交过就落地**：用户点名写了这一键，即使值等于旧基线也要写进磁盘。
4. **没动过就不许被无关保存改写**：别的行保存时，授权键一个字节都不动。

写口现在是 `pet/assistant/settings_sections.save_local_values`（顶栏的
`mode_chip.choose_mode` 与设置页的每一次即时写入都走它），所以判据打在它身上——
删掉 UI 不等于删掉这些约束。
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import settings as settings_module  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant.settings_sections import save_local_values  # noqa: E402
from pet.chat import exec_trust as trust_module  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

ROW_KEY = "chat_agent_exec_trust_mode"
CONFIG_FILE = "config.json"


from pet.assistant.mode_chip import ModeChipMixin as _ChipMixin

def _cfg(tmp_path) -> Config:
    return Config(base=tmp_path / "cfg")


def _disk_values(tmp_path) -> dict:
    """盘上那份 config.json（路径来自 `pet.config`，不猜目录名）。"""
    from pet.config import APP_DIR_NAME

    path = tmp_path / "cfg" / APP_DIR_NAME / CONFIG_FILE
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _other_writer(tmp_path, mode: str) -> None:
    """另一个入口（独立设置进程 / 顶栏）直接改盘上那一份授权档位。"""
    other = Config(base=tmp_path / "cfg")
    other.set(ROW_KEY, mode)
    assert other.save() is True


def _router(tmp_path):
    from pet.settings_slot_config import route_settings_config

    return route_settings_config(Config(base=tmp_path / "cfg", instance_id="slot-0"))


# ---------------------------------------------------------------- 用户面：没有控件
def test_the_exec_trust_knob_has_no_settings_page_control_but_keeps_its_semantics(tmp_path):
    """控件删除 ≠ 键删除：出厂默认、脏值归一、运行态读法一个都没动。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert ROW_KEY not in drawer.rows
        assert drawer.findChild(object, f"settingRow_{ROW_KEY}") is None
        assert not hasattr(drawer, "trust_confirm"), "页内确认条随那一行一起删除"
        assert not hasattr(drawer, "trust_state_label")
        # 键与语义都还在
        assert cfg.data[ROW_KEY] == "confirm", "出厂默认仍是逐条确认"
        cfg.set(ROW_KEY, "yolo")
        assert trust_module.trust_mode(cfg) == trust_module.TRUST_CONFIRM, "脏值按最严档"
        cfg.set(ROW_KEY, "always")
        assert cfg.save() is True
        assert trust_module.trust_active(cfg) is True
    finally:
        drawer.deleteLater()


def test_the_settings_page_no_longer_states_the_effective_tier(tmp_path):
    """「已生效：…」那句随控件删除；当前档位只由顶栏药丸与诊断组那一行说。"""
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.assistant.settings_diagnostics import facts

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        texts = [label.text() for label in drawer.findChildren(object)
                 if hasattr(label, "text") and callable(label.text)]
        assert not [text for text in texts if "已生效" in str(text)]
        # 诊断组给的是**审批档**那一行（内置引擎读的那一档），不是这个旧引擎键
        assert not [text for text in facts(_cfg(tmp_path)) if "免确认执行" in text]
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 先落盘、后生效
def test_the_runtime_stays_on_confirm_until_the_write_really_lands(tmp_path, monkeypatch):
    """写盘还在进行时 `trust_active` 必须是 False；`save()` 回来之后才是 True。"""
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    observed: list = []
    real_save = cfg.save

    def blocking_save():
        observed.append(("while-writing", trust_module.trust_active(cfg)))
        ok = real_save()
        observed.append(("after-write", trust_module.trust_active(cfg)))
        return ok

    monkeypatch.setattr(cfg, "save", blocking_save)
    error = save_local_values(cfg, {ROW_KEY: "always"})
    assert error == ""
    assert ("while-writing", False) in observed, (
        f"写盘期间运行态直接变成免确认了：{observed}")
    assert ("after-write", True) in observed, (
        f"落盘成功之后运行态才该发布为免确认：{observed}")
    assert _disk_values(tmp_path).get(ROW_KEY) == "always"


def test_a_failed_write_never_authorises(tmp_path, monkeypatch):
    """写不进去就**全程**是逐条确认：运行态、磁盘、内存三处一致。"""
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    observed: list = []

    def failing_save():
        observed.append(("while-writing", trust_module.trust_active(cfg)))
        return False

    monkeypatch.setattr(cfg, "save", failing_save)
    error = save_local_values(cfg, {ROW_KEY: "always"})
    assert error, "写盘失败必须有一句人话"
    observed.append(("after-failure", trust_module.trust_active(cfg)))
    assert ("while-writing", False) in observed
    assert ("after-failure", False) in observed, f"失败之后被发布成免确认：{observed}"
    assert cfg.get(ROW_KEY) == "confirm", "失败要退回原值"
    assert _disk_values(tmp_path).get(ROW_KEY) in (None, "confirm")


def test_a_raising_write_does_not_authorise_either(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True

    def _boom():
        raise OSError("磁盘已满")

    monkeypatch.setattr(cfg, "save", _boom)
    # `save_local_values` 把 OS 错误翻成人话（不往外抛），但回滚与"不授权"两条都必须成立
    error = save_local_values(cfg, {ROW_KEY: "always"})
    assert error and "磁盘已满" in error, error
    assert trust_module.trust_active(cfg) is False
    assert cfg.get(ROW_KEY) == "confirm", "抛异常那次也要退回原值"


# ---------------------------------------------------------------- 回滚不是一次提交
def test_a_failed_write_leaves_no_write_intent_behind(tmp_path, monkeypatch):
    """失败回退只还原内存，**不许**把这一键登记成一次新的显式提交。

    否则下一次无关保存（哪怕只存人设）就会把磁盘强覆盖回旧档位，而且没有确认框。
    """
    cfg = _router(tmp_path)
    cfg.set("chat_agent_tool_rounds", 3)          # 一条合法草稿：让 reload 走窄刷新
    assert ROW_KEY not in cfg._pending_main, "用例前提：路由层没有这一键的待写登记"

    monkeypatch.setattr(cfg, "save", lambda: False)
    assert save_local_values(cfg, {ROW_KEY: "always"})
    assert ROW_KEY not in cfg._pending_main, "回滚在路由层留下了待写登记"
    assert ROW_KEY not in cfg._main._explicit_keys, "回滚被登记成一次新的显式提交"
    assert "chat_agent_tool_rounds" in cfg._pending_main, "回滚误删了别的行的合法草稿"


def test_a_rollback_never_rewrites_the_disk_on_a_later_unrelated_save(tmp_path, monkeypatch):
    """失败回滚之后，另一个入口撤权 + 只存人设：磁盘上仍是那个撤权后的档位。"""
    from pet.chat.exec_trust import trust_active

    _other_writer(tmp_path, "always")
    cfg = _router(tmp_path)
    cfg.set("chat_agent_tool_rounds", 3)
    monkeypatch.setattr(cfg, "save", lambda: False)
    assert save_local_values(cfg, {ROW_KEY: "confirm"})     # 关闭方向写盘失败 → 回滚
    monkeypatch.undo()

    _other_writer(tmp_path, "confirm")                      # 另一个入口成功撤权
    cfg.reload()                                            # 有草稿 → 只做窄刷新
    assert trust_active(cfg) is False, "窄刷新没读到磁盘上的 confirm"
    assert save_local_values(cfg, {"assistant_persona": "只改人设，不碰授权行"}) == ""

    assert _disk_values(tmp_path).get(ROW_KEY) == "confirm", (
        "回滚留下的写意图被一次人设保存重放，磁盘又被改回 always（这次没有确认框）")
    assert trust_active(cfg) is False
    assert ROW_KEY not in cfg._main._explicit_keys, "授权键的写意图残留到了下一次保存"


def test_a_successful_write_clears_its_write_intent(tmp_path):
    """正常路径不许被回滚判据堵死：写成功之后显式写集合清空、磁盘就是新档位。"""
    from pet.chat.exec_trust import trust_active

    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    assert save_local_values(cfg, {ROW_KEY: "always"}) == ""
    assert _disk_values(tmp_path).get(ROW_KEY) == "always"
    assert trust_active(cfg) is True
    assert ROW_KEY not in cfg._explicit_keys, "落盘成功后显式写集合必须清空"


# ---------------------------------------------------------------- 显式提交 vs 无关保存
def test_an_explicit_submission_equal_to_a_stale_baseline_still_lands(tmp_path):
    """用户点名写了这一键，即使值等于旧基线也要落盘（否则"保存成功但一点没生效"）。"""
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")
    assert cfg.save() is True
    _other_writer(tmp_path, "confirm")
    assert cfg.refresh_persisted_authorization() is True
    assert cfg.persisted_get(ROW_KEY) == "confirm"
    assert cfg._save_baseline.get(ROW_KEY) == "always", "用例前提：编辑基线还停在 always"

    assert save_local_values(cfg, {ROW_KEY: "always"}) == ""
    assert _disk_values(tmp_path).get(ROW_KEY) == "always", (
        "用户显式写了这一键、保存也报了成功，磁盘却还是 confirm")
    assert trust_module.trust_active(cfg) is True


def test_an_unrelated_save_does_not_rewrite_the_authorization(tmp_path):
    """没动授权键、只存人设 → 授权键一个字节都不写（旧 always 不许被当成交付意愿）。"""
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")
    assert cfg.save() is True
    _other_writer(tmp_path, "confirm")
    assert cfg.refresh_persisted_authorization() is True
    assert cfg.get(ROW_KEY) == "always", "用例前提：内存与编辑基线还停在 always"

    assert save_local_values(cfg, {"assistant_persona": "只改人设，不碰授权行"}) == ""
    assert _disk_values(tmp_path).get(ROW_KEY) == "confirm", (
        "没动授权键，旧 always 却被当成显式提交写回磁盘")
    assert trust_module.trust_active(cfg) is False


# ---------------------------------------------------------------- 文案：不许承诺目录围栏
def test_the_copy_tells_the_truth_about_the_workspace_fence():
    """入口被限制在工作区 ≠ 被运行的代码被关在工作区里；两句话必须都在。

    B3 改写：这一段话的落点从"抽屉那一行 + 页内确认条"搬到顶栏档位与模式文案
    （`mode_chip.mode_copy` / `harness_session.exec_tier_copy`）——控件没了，但
    **不许承诺目录围栏**这条判据一个字都没松。
    """
    from pet.assistant import harness_session as session_mod
    from pet.assistant import mode_chip

    texts = {
        "本机自动执行档": session_mod.exec_tier_copy(session_mod.EXEC_TIER_HOST_AUTO),
        "工作区协作档": session_mod.exec_tier_copy(session_mod.EXEC_TIER_WORKSPACE),
        "模式位文案": mode_chip.mode_copy(session_mod.EXEC_TIER_HOST_AUTO),
    }
    for name, text in texts.items():
        assert not [chunk for chunk in text.split("。")
                    if "只在" in chunk and "目录" in chunk], (
            f"{name} 仍然承诺「只在某个目录里」，但 py_run_file 跑的是任意 Python：{text}")
        assert "不是 OS 沙箱" in text or "不是沙箱" in text, f"{name} 没说清不是沙箱：{text}"
        assert "工作区外" in text, f"{name} 没有说清作用范围：{text}"


def test_the_write_tier_vocabulary_is_the_same_everywhere():
    """设置页 / 授权层 / 配置层三处的写文件档位名与默认值必须逐字相同。"""
    assert tuple(tier for tier, _label in settings_module.WRITE_TRUST_CHOICES) == (
        "confirm", "workspace", "always")
    assert {tier for tier, _label in settings_module.WRITE_TRUST_CHOICES} == (
        trust_module.WRITE_TRUST_MODES)
    assert settings_module.WRITE_TRUST_ROW_KEY == "chat_agent_write_trust_mode"
    for tier in trust_module.WRITE_TRUST_MODES:
        assert trust_module.write_tier_copy(tier)
    assert trust_module.DEFAULT_WRITE_TRUST == "always"
    for value in (None, "", "confirm", "workspace", "always"):
        assert trust_module.write_trust(value) in trust_module.WRITE_TRUST_MODES


# ------------------------ 2026-11-21：最高档 = 完全开放（写授权与执行同一次原子保存写下去）
class _LegacyHost(_ChipMixin):
    """只有 `config` 的裸宿主：走 `ENGINE_OFF` 那条 save_local_values 分支。"""

    def __init__(self, config):
        self.config = config
        self.notes = []

    def refresh_mode_chip(self):
        return None

    def _note_mode(self, text):
        self.notes.append(str(text or ""))


def test_the_open_tier_writes_the_write_trust_in_the_same_atomic_save(tmp_path):
    """选了「完全开放」就**不能**还在写文件时弹确认：两个键走同一次保存。

    改前只写 `chat_agent_tools` / `chat_agent_exec` / `chat_agent_exec_trust_mode`，
    `chat_agent_write_trust_mode` 留在原值——界面说"读写不逐项问"，写盘仍然弹确认卡。
    """
    from pet.config import Config

    config = Config(base=tmp_path)
    config.set("chat_agent_write_trust_mode", "confirm")
    config.save()
    host = _LegacyHost(config)
    assert host.choose_mode(session_mod.EXEC_TIER_HOST_AUTO, confirmed=True) is True
    # 读侧（真配置重读，不是内存里的临时变量）
    reread = Config(base=tmp_path)
    assert reread.get("chat_agent_exec_trust_mode") == "always"
    assert reread.get("chat_agent_write_trust_mode") == "always", (
        "界面说完全开放，写文件却仍然弹确认")


def test_a_lower_tier_does_not_touch_the_write_trust_key(tmp_path):
    """别的档位一个字节都不写：工作区协作不会替用户把写授权改成 always。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    config.set("chat_agent_write_trust_mode", "confirm")
    config.save()
    host = _LegacyHost(config)
    # 返回值可能是 False（"已经是这一档"不写盘）——这条只关心**别动写授权**那个键
    host.choose_mode(session_mod.EXEC_TIER_WORKSPACE, confirmed=True)
    reread = Config(base=tmp_path)
    assert reread.get("chat_agent_write_trust_mode") == "confirm", (
        "非最高档被顺手改成了 always")
    assert reread.get("chat_agent_exec_trust_mode") == "confirm"


def test_the_open_tier_copy_matches_what_the_code_actually_does():
    """最高档的用户文案叫「完全开放」，并准确说"授权范围内不逐项询问 / 硬边界直接拒绝"。"""
    label = session_mod.EXEC_TIER_LABELS[session_mod.EXEC_TIER_HOST_AUTO]
    assert label == "完全开放", label
    copy = session_mod.exec_tier_copy(session_mod.EXEC_TIER_HOST_AUTO)
    assert "不逐项询问" in copy, copy
    assert "硬边界" in copy and "直接拒绝" in copy, copy
    # 不再承诺"敏感路径还会问你一次"（代码事实是硬边界直接拒，不弹卡）
    assert "仍会问一次" not in copy, copy
    # 出厂档那一句仍然逐字保留（别的档位文案没动）
    read_only = session_mod.exec_tier_copy(session_mod.EXEC_TIER_READ_ONLY)
    assert "只能读" in read_only and "不启动任何进程" in read_only
