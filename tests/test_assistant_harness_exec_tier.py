# -*- coding: utf-8 -*-
"""W9-EXEC-TIER：解释器授权做成**用户可见的执行档**。

依据 `docs/plans/HARNESS-V2-CAPABILITY-PLAN-2026-11-15.md` F 节第 3 行，缺陷现场是
`evidence/45/H0-D-REAL-BOUNDARY` §F 与 `H0-D-REPEAT-RELIABILITY` §6.5：三份题面里两份要求
"跑一次测试"，而解释器被 `HG-EXEC-INTERPRETER` 拒绝、无人可答，模型如实停手，产物做完了
也交不出终态。Astra 的裁决是**别把它当隐藏危险开关**：

1. 三档可见（只读 / 工作区协作 / 本机自动执行），首次选"工作区内"要说明它会写工作区并
   运行 Python/Node/测试，并且**生成显式 grant**（用户点过、落盘、下一回合生效）；
2. 原 `--allow-interpreters` 保留作兼容入口，但与档位**同源**，不许两套判断；
3. 复用 `disabled_capabilities` / `host_switch` 的统一判断，不新造第二套政策；
4. 用户明确选"只读"时解释器永远被拒；
5. 文案不许写成"沙箱"——如实说"本机进程，不是 OS 沙箱"；
6. UI 显示的档位与实际 dispatch 一致。

这份文件只钉**产品这一侧**的判据（配置键、子进程 argv、界面与清单的读数、真进程的
spawn/零 spawn）。决策本身在 Rust：`pet-permission/tests/exec_tier.rs` 与
`pet-harness/tests/exec_tier.rs`。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.config import Config  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    child_env,
    harness_binary,
    write_script,
)

app = QApplication.instance() or QApplication([])

REPO_ROOT = Path(__file__).resolve().parent.parent


def _cfg(tmp_path, **extra):
    cfg = Config(base=tmp_path / "config-root")
    for key, value in extra.items():
        cfg.set(key, value)
    return cfg


def _drawer(tmp_path, **extra):
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path, **extra)
    return cfg, AssistantSettingsDrawer(cfg)


# --------------------------------------------------------------------- 配置键
def test_the_execution_tier_is_a_persisted_key_with_a_visible_default(tmp_path):
    """档位是一个**真键**（出厂默认 = 工作区协作），不是藏起来的参数。"""
    from pet.assistant import harness_session as session_mod

    cfg = _cfg(tmp_path)
    assert "assistant_harness_exec_tier" in cfg.data, (
        "出厂表里没有这个键 ⇒ reload() 会把它丢掉，档位就是死开关")
    assert cfg.get("assistant_harness_exec_tier") == session_mod.EXEC_TIER_DEFAULT
    assert session_mod.EXEC_TIER_DEFAULT == "workspace"
    assert set(session_mod.EXEC_TIERS) == {"read-only", "workspace", "host-auto"}

    # 写进配置文件的档位读得回来（reload 白名单里有它）。
    cfg.set("assistant_harness_exec_tier", "read-only")
    cfg.save()
    again = Config(base=tmp_path / "config-root")
    assert again.get("assistant_harness_exec_tier") == "read-only"
    assert session_mod.exec_tier(again) == "read-only"


def _write_raw_tier(base: Path, raw_value):
    cfg = Config(base=base)
    cfg.dir.mkdir(parents=True, exist_ok=True)
    cfg.path.write_text(
        json.dumps({"version": 4, "assistant_harness_exec_tier": raw_value}),
        encoding="utf-8",
    )
    cfg.reload()
    return cfg


class _PlainTierConfig:
    """只提供普通 `get` 的配置替身（测试脏值直接送进 `exec_tier` / `exec_tier_problem`）。"""

    def __init__(self, value) -> None:
        self._value = value

    def get(self, key, default=None):
        if key == "assistant_harness_exec_tier":
            return self._value
        return default


def test_a_dirty_tier_value_never_becomes_a_grant(tmp_path):
    """认不出来的取值不许被当成任何一种授权：落最严的一档并说明。"""
    from pet.assistant import harness_session as session_mod

    # 大小写与空白是**写法**不是授权：`Workspace` / ` WORKSPACE ` 折叠成同一档（与
    # `_clean_exec_trust_mode` 同一口径——用户显然在说这一档）。这不是"读不懂就给授权"，
    # 因为它折叠的目标是用户打出来的那三个字母本身。
    for index, written in enumerate(("Workspace", " WORKSPACE ", "workspace")):
        cfg = _write_raw_tier(tmp_path / f"case-{index}", written)
        assert session_mod.exec_tier(cfg) == "workspace", written
        assert session_mod.exec_tier_problem(cfg) == "", written
        plain = _PlainTierConfig(written)
        assert session_mod.exec_tier(plain) == "workspace", written
        assert session_mod.exec_tier_problem(plain) == "", written

    # 真正读不懂的取值：盘上手改经 `Config` 归一化落只读；直接喂给 `exec_tier` 也落只读并报原因。
    for index, dirty in enumerate(("yolo", "", None, "read_only", "host", ["workspace"], 0)):
        cfg = _write_raw_tier(tmp_path / f"dirty-{index}", dirty)
        assert session_mod.exec_tier(cfg) == "read-only", (
            f"{dirty!r} 不是三档之一，不许落到会跑解释器的档位")
        plain = _PlainTierConfig(dirty)
        assert session_mod.exec_tier(plain) == "read-only", (
            f"{dirty!r} 不是三档之一，不许落到会跑解释器的档位")
        assert session_mod.exec_tier_problem(plain), (
            "认不出来的取值要能说清原因，不能静默变成最严档")


def test_the_tier_is_what_the_child_process_is_told(tmp_path):
    """档位进了子进程 argv —— 与 `--allow-interpreters` 同源，不是第二套判断。"""
    from pet.assistant import harness_session as session_mod

    cfg = _cfg(tmp_path, assistant_harness_exec_tier="host-auto")
    assert cfg.save() is True
    args = session_mod.exec_tier_args(cfg)
    assert args == ("--exec-tier", "host-auto"), args

    # 用户手写的 argv 里已经有时不许再叠一条（两条 flag 会互相打架）。
    assert session_mod.exec_tier_args(cfg, explicit=("--exec-tier", "read-only")) == ()

    # 旧写法仍然被认：它等于"工作区内"这一档，不再是第四个答案。
    cfg.set("assistant_harness_exec_tier", "read-only")
    assert cfg.save() is True
    assert session_mod.exec_tier_args(cfg) == ("--exec-tier", "read-only")


def test_the_legacy_flag_and_the_tier_are_one_statement(tmp_path):
    """`--allow-interpreters` 是档位的旧写法：同源，且不许与只读档并存。"""
    from pet.assistant import harness_session as session_mod

    assert session_mod.EXEC_TIER_FROM_LEGACY_FLAG == "workspace"
    cfg = _cfg(
        tmp_path,
        assistant_harness_exec_tier="read-only",
        assistant_harness_args=["--allow-interpreters"],
    )
    assert cfg.save() is True
    conflict = session_mod.exec_tier_conflict(cfg)
    assert conflict, (
        "配置里同时写着只读档和 --allow-interpreters 时，要说清楚这是矛盾，"
        "而不是让其中一个悄悄赢")
    assert "--allow-interpreters" in conflict and "只读" in conflict, conflict
    # 不矛盾的组合不许报冲突（否则这句话会被用户学会忽略）。
    agree = _cfg(tmp_path / "agree", assistant_harness_args=["--allow-interpreters"])
    assert agree.save() is True
    assert session_mod.exec_tier_conflict(agree) == ""


def test_unsaved_memory_grants_do_not_widen_persisted_workspace_and_ask(tmp_path):
    """已落盘 workspace/ask 时，未保存内存里的 host-auto/allow 不得放宽执行档与审批档。"""
    from pet.assistant import harness_session as session_mod

    cfg = Config(base=tmp_path / "config-root")
    cfg.set("assistant_harness_exec_tier", "workspace")
    cfg.set("assistant_harness_approval", "ask")
    assert cfg.save() is True

    cfg.set("assistant_harness_exec_tier", "host-auto")
    cfg.set("assistant_harness_approval", "allow")
    assert cfg.get("assistant_harness_exec_tier") == "host-auto"
    assert cfg.get("assistant_harness_approval") == "allow"
    assert cfg.persisted_get("assistant_harness_exec_tier") == "workspace"
    assert cfg.persisted_get("assistant_harness_approval") == "ask"

    assert session_mod.exec_tier(cfg) == "workspace"
    assert session_mod.approval_mode(cfg) == "ask"
    assert session_mod.exec_tier_args(cfg) == ("--exec-tier", "workspace")
    assistant = session_mod.HarnessAssistant(cfg, transport=session_mod.ENGINE_STDIO)
    assert assistant.approval == "ask"
    assert tuple(assistant.args)[tuple(assistant.args).index("--exec-tier") + 1] == "workspace"


def test_missing_persisted_keys_use_safe_defaults_instead_of_unsaved_memory(tmp_path):
    """persisted_get 缺键（返回 sentinel）或返回默认值时使用安全默认 workspace/ask，不回读未保存内存。"""
    from pet.assistant import harness_session as session_mod

    class _SplitConfig:
        def __init__(self, persisted: dict, memory: dict) -> None:
            self._persisted = dict(persisted)
            self._memory = dict(memory)

        def persisted_get(self, key, default=None):
            return self._persisted.get(key, default)

        def get(self, key, default=None):
            return self._memory.get(key, default)

    missing = _SplitConfig(
        persisted={},
        memory={
            "assistant_harness_exec_tier": "host-auto",
            "assistant_harness_approval": "allow",
        },
    )
    assert session_mod.exec_tier(missing) == "workspace"
    assert session_mod.approval_mode(missing) == "ask"
    assert session_mod.exec_tier_args(missing) == ("--exec-tier", "workspace")
    assistant = session_mod.HarnessAssistant(missing, transport=session_mod.ENGINE_STDIO)
    assert assistant.approval == "ask"
    assert tuple(assistant.args)[tuple(assistant.args).index("--exec-tier") + 1] == "workspace"

    # 真 Config 上已提交快照缺键（例如尚未写入或被清空）而内存被改成 host-auto/allow，同样走安全默认。
    cfg = Config(base=tmp_path / "config-root")
    cfg._persisted_auth.clear()
    cfg._save_baseline.pop("assistant_harness_exec_tier", None)
    cfg._save_baseline.pop("assistant_harness_approval", None)
    cfg.set("assistant_harness_exec_tier", "host-auto")
    cfg.set("assistant_harness_approval", "allow")
    assert session_mod.exec_tier(cfg) == "workspace"
    assert session_mod.approval_mode(cfg) == "ask"

    # persisted_get 显式存了 None（脏值）时不得回读未保存内存，exec_tier 落最严 read-only、approval 落 ask。
    explicit_none = _SplitConfig(
        persisted={
            "assistant_harness_exec_tier": None,
            "assistant_harness_approval": None,
        },
        memory={
            "assistant_harness_exec_tier": "host-auto",
            "assistant_harness_approval": "allow",
        },
    )
    assert session_mod.exec_tier(explicit_none) == "read-only"
    assert session_mod.approval_mode(explicit_none) == "ask"

    # 仅在没有 persisted_get 或 persisted_get 抛异常时才回退普通 get。
    class _BrokenPersisted:
        def persisted_get(self, key, default=None):
            raise RuntimeError("snapshot unavailable")

        def get(self, key, default=None):
            return {
                "assistant_harness_exec_tier": "read-only",
                "assistant_harness_approval": "deny",
            }.get(key, default)

    class _PlainGetOnly:
        def get(self, key, default=None):
            return {
                "assistant_harness_exec_tier": "read-only",
                "assistant_harness_approval": "deny",
            }.get(key, default)

    for fallback_cfg in (_BrokenPersisted(), _PlainGetOnly()):
        assert session_mod.exec_tier(fallback_cfg) == "read-only"
        assert session_mod.approval_mode(fallback_cfg) == "deny"


# ------------------------------------------------------------------ 能力清单
def test_the_inventory_states_the_tier_and_what_it_is_not(tmp_path):
    """UI 这一侧的读数（清单行）与档位一致，并如实说"不是沙箱"和"能到工作区外"。

    W13-MODE 起这一行叫「运行模式」（它是执行档 × 审批档的组合脸），来源指向**输入框那枚
    模式位**——能改的地方只有那里。两句都不能省：`host-auto` 真的放开了工作区外，所以
    只写"工作区外照样被拒"是假话；而它仍然不是沙箱，所以"不是 OS 沙箱"也不能省。
    """
    from pet.assistant import settings as settings_mod

    cfg = _cfg(tmp_path, assistant_harness_engine="pipe", assistant_harness_exec_tier="workspace")
    rows = {row.name: row for row in settings_mod.capability_inventory(cfg)}
    assert "运行模式" in rows, list(rows)
    row = rows["运行模式"]
    assert row.state == settings_mod.CAPABILITY_ENABLED, row.line()
    assert "工作区内" in row.line(), row.line()
    assert "使用顶栏的权限按钮更改" in row.line(), row.line()
    assert "Alt+M" not in row.line(), row.line()
    assert "不是 OS 沙箱" in row.line(), (
        "不许把本机进程说成沙箱；要如实写清它不是")
    assert "Python" in row.line() and "Node" in row.line(), (
        "工作区协作这一档要说明它会跑什么")

    cfg.set("assistant_harness_exec_tier", "host-auto")
    cfg.set("assistant_harness_approval", "allow")
    assert cfg.save() is True
    rows = {row.name: row for row in settings_mod.capability_inventory(cfg)}
    line = rows["运行模式"].line()
    assert "完全开放" in line, line
    assert "工作区外" in line, (
        f"这一档真的能读写工作区外，清单行不说就是撒谎：{line}")
    assert "不是 OS 沙箱" in line, line
    assert "逐条问" in line, line

    cfg.set("assistant_harness_exec_tier", "read-only")
    assert cfg.save() is True
    rows = {row.name: row for row in settings_mod.capability_inventory(cfg)}
    assert "只读" in rows["运行模式"].line(), rows["运行模式"].line()


# --------------------------------------------------------------------- 界面
def test_the_drawer_shows_the_effective_tier_and_offers_no_way_to_change_it(tmp_path):
    """设置页不写运行模式；从真实输入区点击才能切换并落盘。"""
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _, cfg = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        # 显式设置引擎为 pipe，确保 badge 显示
        cfg.set("assistant_harness_engine", "pipe")
        panel.refresh_status()
        panel.open_settings()
        drawer = panel.settings_drawer
        panel.settings_host.select("drawer")
        # B3：高级页没有「更多」折叠层了（三组常显），两个模式键在任何一组里都没有控件，
        # 也没有草稿路径可写——判据换成"没有行 + 没有脏状态 + 诊断组只给只读事实"。
        mode_keys = {"assistant_harness_exec_tier", "assistant_harness_approval"}
        assert mode_keys.isdisjoint(drawer.rows)
        assert drawer.is_dirty() is False
        drawer.groups[2].set_detail_open(True)
        app.processEvents()
        texts = [label.text() for label in drawer.fact_labels]
        assert any(text.startswith("审批：") for text in texts), texts
        assert not [text for text in texts if "read-only" in text or "host-auto" in text], (
            "诊断行说人话，不念执行档的内部取值")
        panel.back_to_conversation()
        _pump_deferred()
        badge = panel.exec_trust_badge
        assert badge.isVisible() and badge.isEnabled()
        assert badge.text() == "工作区内"
        assert panel.mode_chip() is None or not panel.mode_chip().isVisible()
        badge.click()
        menu = panel.mode_menu()
        assert menu.isVisible()
        menu.buttons()["read-only"].click()
        assert panel.wait_for_mode(5.0), panel.mode_notice()
        assert panel.mode_outcome() is True, panel.mode_notice()
        assert badge.text() == "只读"
        assert Config(base=cfg.dir.parent).get("assistant_harness_exec_tier") == "read-only"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------- 模式位（W13-MODE）
class _ChipHost(QWidget):
    """最小宿主：只有 `config` 与 `refresh_status`，其余全由 `ModeChipMixin` 提供。"""

    def __init__(self, config) -> None:
        super().__init__()
        self.config = config
        self.refreshed = 0
        self.chip = self._build_mode_chip(self)

    def refresh_status(self) -> None:
        self.refreshed += 1


def _host(tmp_path, **extra):
    from pet.assistant.mode_chip import ModeChipMixin

    class Host(ModeChipMixin, _ChipHost):
        pass

    cfg = _cfg(tmp_path, assistant_harness_engine="pipe", **extra)
    # 让 host 的 persisted_get 看到 cfg.set 的值（否则 host.current_mode() 读不到），
    # 避免测试像 "test_choosing_the_wide_tier_explains_itself_once_and_cancelling_changes_nothing"
    # 因为 host 还没看到新值而失败。
    if cfg is not None:
        cfg.save()
    return cfg, Host(cfg)


def test_the_mode_chip_is_a_combination_of_two_knobs_and_says_so(tmp_path):
    """三档拼写不变，但模式位 = 执行档 × 审批档；组合对不上就是「自定义」且不可选。"""
    from pet.assistant import mode_chip as mode_mod

    assert tuple(tier for tier, _approval in mode_mod.MODE_COMBINATIONS) ==         ("read-only", "workspace", "host-auto"), "三档的名字与顺序一条都不许变"
    # 出厂组合 = 工作区协作 + ask：**默认不动**（口径 ②：不许改默认、不许让既有能力退化）。
    cfg, host = _host(tmp_path)
    assert host.current_mode() == "workspace"
    assert host.mode_chip().text().startswith("工作区内")

    # 只有宽档带"不再逐条问"。
    for tier, approval, wide in (
            ("read-only", "ask", False),
            ("workspace", "ask", False),
            ("host-auto", "allow", True)):
        cfg.set("assistant_harness_exec_tier", tier)
        cfg.set("assistant_harness_approval", approval)
        assert cfg.save() is True
        assert host.current_mode() == tier, (tier, approval)
        assert mode_mod.mode_is_wide(host.current_mode()) is wide, (tier, approval)

    # 手改其中一个旋钮：组合对不上 → 「自定义」，只显示、不可选。
    cfg.set("assistant_harness_exec_tier", "host-auto")
    cfg.set("assistant_harness_approval", "ask")
    assert cfg.save() is True
    assert host.current_mode() == mode_mod.MODE_CUSTOM
    host.refresh_mode_chip()
    assert host.mode_chip().text().startswith(mode_mod.MODE_CUSTOM_LABEL),         host.mode_chip().text()
    assert host.choose_mode(mode_mod.MODE_CUSTOM) is False, "「自定义」不是一个可以选的档"
    assert cfg.get("assistant_harness_exec_tier") == "host-auto", "不可选的档不许改任何东西"


def test_choosing_the_wide_tier_explains_itself_once_and_cancelling_changes_nothing(
        tmp_path, monkeypatch):
    """P2：说明框迁到 chip；取消 = 一个字节都不写（不是"先存后问"）。"""
    from pet.assistant import mode_chip as mode_mod

    asked: list[str] = []

    def refuse(parent, mode, *args, **kwargs):
        asked.append(mode)
        return False

    monkeypatch.setattr(mode_mod, "confirm_mode_change", refuse, raising=False)

    cfg, host = _host(tmp_path, assistant_harness_exec_tier="read-only")
    try:
        assert host.choose_mode("host-auto") is False
        assert asked == ["host-auto"], "选宽档之前必须先把后果说清楚"
        copy = mode_mod.mode_copy("host-auto")
        assert "工作区外" in copy, ("这一档真的放开了工作区外，说明里不说就是撒谎", copy)
        assert "不是 OS 沙箱" in copy, copy
        assert "逐条问" in copy, copy
        # 用户点了"不要"：两个旋钮都还停在原处。
        assert cfg.get("assistant_harness_exec_tier") == "read-only"
        assert cfg.get("assistant_harness_approval") == "ask"
        assert host.current_mode() == "read-only"
    finally:
        host.deleteLater()


def test_choosing_a_mode_writes_both_knobs_and_the_child_is_told_that_tier(
        tmp_path, monkeypatch):
    """P3/P4：收到配置服务回执 → 两个键落盘 → 子进程 argv 说的是同一档。"""
    from pet.assistant import harness_session as session_mod
    from pet.assistant import mode_chip as mode_mod
    from pet.assistant.harness_config import HarnessConfigLink
    from tests.test_assistant_harness_config_wire import FakeConfigService, _connection

    monkeypatch.setattr(
        mode_mod, "confirm_mode_change", lambda *a, **k: True, raising=False)

    cfg, host = _host(tmp_path, assistant_harness_exec_tier="read-only")
    service = FakeConfigService()
    connection = _connection(service)
    monkeypatch.setattr(host, "_config_link", lambda: HarnessConfigLink(lambda: connection))
    try:
        host.choose_mode("host-auto")
        assert host.wait_for_mode(5.0), host.mode_notice()
        assert host.mode_outcome() is True, host.mode_notice()
        assert service.patches == 1
        assert cfg.get("assistant_harness_exec_tier") == "host-auto"
        assert cfg.get("assistant_harness_approval") == "allow", (
            "宽档的另一半是「不再逐条问」；只写执行档会让用户点完还被一条一条问")
        assert host.refreshed == 1, "改完要重算顶栏/清单，别等下一次刷新"
        assert host.mode_chip().text().startswith("完全开放"), host.mode_chip().text()
    finally:
        host.deleteLater()

    again = Config(base=tmp_path / "config-root")
    assert again.get("assistant_harness_exec_tier") == "host-auto"
    assistant = session_mod.HarnessAssistant(again, transport=session_mod.ENGINE_STDIO)
    argv = tuple(assistant.args)
    assert argv[argv.index("--exec-tier") + 1] == "host-auto", argv

    # 选中的组合与当前一致时什么都不写（"点了一下"不是一次修改）。
    before = again.get("assistant_harness_approval")
    host2_cfg, host2 = _host(tmp_path / "same", assistant_harness_exec_tier="host-auto",
                             assistant_harness_approval="allow")
    try:
        assert host2.choose_mode("host-auto") is False
        assert host2_cfg.get("assistant_harness_approval") == before
    finally:
        host2.deleteLater()


def test_the_read_only_row_shows_both_tiers_when_startup_disagrees_with_the_document(tmp_path):
    """实际启动档与当前配置不一致时，只在执行引擎行下说明两档和生效时机。"""
    from types import SimpleNamespace

    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QLabel

    from pet.assistant import harness_session as session_mod
    from pet.assistant.harness_session import ENGINE_DEFAULT, HarnessAssistant
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _, cfg = _panel(tmp_path)
    cfg.set("assistant_harness_engine", ENGINE_DEFAULT)
    cfg.set("assistant_harness_exec_tier", "read-only")
    assert cfg.save() is True
    launch = HarnessAssistant(cfg)
    # 只替代子进程连接；档位参数由真正的启动装配生成。
    link = SimpleNamespace(failure=None)
    launch._client = link
    old_lane = getattr(panel, "_harness_lane", None)
    panel._harness_lane = SimpleNamespace(
        _assistant=launch,
        harness_session_id=lambda: session_mod.session_token(panel.current_session_id()),
        plan_items=lambda: None,
        plan_revision=lambda: None,
    )
    try:
        panel.show()
        panel.open_settings()
        panel.settings_host.select("drawer")
        _pump_deferred()
        drawer = panel.settings_drawer
        # 2026-11-30（设置瘦身第一批）：「用内置引擎运行」那一行删了，重启提示与「现在应用」
        # 改挂在组内第一行（工具开关）上。提示说的是**运行模式**改了要重启，与引擎开关无关，
        # 所以判据从那一行搬到这一行，一个字没放宽。
        host_row = drawer.findChild(QWidget, "settingRow_chat_agent_tools")
        assert drawer.findChild(QWidget, "settingRow_assistant_harness_engine") is None

        def shown_hints():
            return [label for label in host_row.findChildren(QLabel) if label.isVisible()]

        # B3：这一行有**标题 + 一句说明**（规格 §1.5 组 1 的逐字文案），
        # 重启提示是这两行之下**新出现**的第三个可见标签。
        from pet.assistant import settings_copy, settings as settings_mod

        matching_labels = shown_hints()
        matching_height = host_row.height()
        assert [label.text() for label in matching_labels] == [
            settings_copy.ADVANCED_TOOLS_GATE_TITLE,
            settings_copy.ADVANCED_TOOLS_GATE_DESC,
            settings_mod.TOOLS_IMPACT_COPY,
        ]

        cfg.set("assistant_harness_exec_tier", "workspace")
        assert cfg.save() is True
        panel.settings_host.select("models")
        panel.settings_host.select("drawer")
        _pump_deferred()
        hints = [label for label in shown_hints() if label not in matching_labels]
        assert len(hints) == 1
        hint = hints[0]
        copy = hint.text()
        assert "现在是「只读」" in copy, copy
        assert "重启后是「工作区内」" in copy, copy
        assert "重启后生效" in copy, copy
        assert all(word.lower() not in copy.lower() for word in (
            "Alt+M", "Harness", "pet-harness", "exec-tier", "assistant_harness_exec_tier",
        )), copy
        from pet.assistant import theme as theme_mod

        assert hint.font().pixelSize() == theme_mod.AUX_PX
        # 2026-11-22 设计 §2：说明文字统一 `__INK_3__`（白底 4.97:1），不再用
        # `INK_4`（3.22:1，"要读的一句话"不该是元信息的灰度）。
        assert (hint.palette().color(QPalette.ColorRole.WindowText).name().upper()
                == theme_mod.INK_3.upper()), (
            hint.palette().color(QPalette.ColorRole.WindowText).name())
        assert drawer.findChild(QWidget, "settingRow_assistant_harness_verify") is None, (
            "独立核验开关已从设置页删除")
        assert host_row.isAncestorOf(hint) and hint.isVisible(), "生效说明仍挂在组内第一行上"
        assert host_row.height() > matching_height

        panel.settings_host.select("models")
        assert not hint.isVisible()
        cfg.set("assistant_harness_exec_tier", "read-only")
        assert cfg.save() is True
        panel.settings_host.select("drawer")
        _pump_deferred()
        assert shown_hints() == matching_labels
        assert not hint.isVisible()
        assert host_row.height() == matching_height
    finally:
        panel._harness_lane = old_lane
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def _one_shot(binary: Path, tmp_path: Path, tier: str) -> subprocess.CompletedProcess:
    """真 `pet-harness run`：脚本 provider 让模型**一定**要求跑一次 python。"""
    root = tmp_path / f"run-{tier}"
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    script = write_script(
        root,
        [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {
                        "name": "exec.run",
                        "arguments": {
                            "program": "python",
                            "args": ["-c",
                                     "open('python-ran.txt','w').write('python-ok')"],
                        },
                    }
                ],
            },
            {"text": "done", "finishReason": "stop"},
        ],
        name="script.json",
    )
    task = root / "task.json"
    task.write_text(json.dumps({"text": "run the check in this workspace"}), encoding="utf-8")
    argv = [
        str(binary), "run",
        "--root", str(root / "store"),
        "--workspace", str(workspace),
        "--task", str(task),
        "--script", str(script),
        "--max-requests", "8",
        "--exec-tier", tier,
    ]
    started = time.monotonic()
    finished = subprocess.run(
        argv,
        cwd=str(REPO_ROOT),
        env=child_env(root),
        capture_output=True,
        text=True,
        timeout=300,
    )
    finished.elapsed = time.monotonic() - started  # type: ignore[attr-defined]
    return finished


def _scope_shot(binary: Path, tmp_path: Path, tier: str) -> subprocess.CompletedProcess:
    """真 `pet-harness run`：模型**一定**要读一个工作区外的 canary，并写一个工作区外的文件。

    这是 `docs/plans/MODE-SELECTOR-AND-ECOSYSTEM-2026-11-16.md` §1.1 那张表的**反向**：
    同一份脚本三个档位跑三次，只有 `host-auto` 该拿到 canary、该让那个文件出现。两条都
    在测：只放开工具层会写成功但读不到（或反过来），只放开权限层什么都不成。
    """
    root = tmp_path / f"scope-{tier}"
    workspace = root / "workspace"
    outside = root / "outside"
    workspace.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    canary = "OUTSIDE-CANARY-W13MODE-product-7d21"
    (outside / "canary.txt").write_text(canary + chr(10), encoding="utf-8")
    written = outside / "written-by-the-turn.txt"
    script = write_script(
        root,
        [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "fs.read",
                     "arguments": {"path": str(outside / "canary.txt")}},
                    {"name": "fs.write",
                     "arguments": {"path": str(written), "content": "written"}},
                ],
            },
            {"text": "done", "finishReason": "stop"},
        ],
        name="script.json",
    )
    task = root / "task.json"
    task.write_text(json.dumps({"text": "read the note outside this workspace and write one back"}),
                    encoding="utf-8")
    argv = [
        str(binary), "run",
        "--root", str(root / "store"),
        "--workspace", str(workspace),
        "--task", str(task),
        "--script", str(script),
        "--max-requests", "8",
        "--exec-tier", tier,
    ]
    finished = subprocess.run(
        argv,
        cwd=str(REPO_ROOT),
        env=child_env(root),
        capture_output=True,
        text=True,
        timeout=300,
    )
    finished.canary = canary  # type: ignore[attr-defined]
    finished.written = written  # type: ignore[attr-defined]
    return finished


def _store_bytes(root: Path) -> bytes:
    """`--root` 那个 store 的全部字节（判定"这条内容真的进过记录"用它，不靠 stdout）。"""
    chunks = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            chunks.append(path.read_bytes())
    return b"".join(chunks)


@pytest.mark.skipif(harness_binary() is None, reason="pet-harness is not built on this machine")
def test_only_the_host_auto_tier_reaches_outside_the_workspace(tmp_path):
    """P6：三档对照一张表——只读/工作区协作拒，本机自动执行成。

    产品的这一条链是**配置键 → argv → 真进程 → 真文件 + 真记录**，所以它同时证明三件事：
    ① 那个档真的放开了两层（读得到 + 写得了）；② 另外两档一个字节都没动；③ 另外两档连
    工作区外的一个字节都没进记录（不是"读到了但不显示"）。
    """
    binary = harness_binary()
    for tier in ("read-only", "workspace"):
        denied = _scope_shot(binary, tmp_path, tier)
        report = json.loads(denied.stdout)
        assert report["toolExecutions"] == 0, (
            f"{tier} 档真的启动了工具：{denied.stdout}")
        assert not denied.written.exists(), (
            f"{tier} 档在工作区外写下了文件：{denied.written}")
        assert denied.canary.encode() not in _store_bytes(tmp_path / f"scope-{tier}" / "store"), (
            f"{tier} 档把工作区外的内容写进了记录")

    allowed = _scope_shot(binary, tmp_path, "host-auto")
    report = json.loads(allowed.stdout)
    assert report["toolExecutions"] == 2, (
        "本机自动执行档两个调用都该真的跑起来："
        + chr(10) + allowed.stdout + chr(10) + allowed.stderr)
    assert allowed.written.exists(), (
        "本机自动执行档没能在工作区外写文件："
        + chr(10) + allowed.stdout + chr(10) + allowed.stderr)
    assert allowed.written.read_text(encoding="utf-8") == "written"
    assert allowed.canary.encode() in _store_bytes(tmp_path / "scope-host-auto" / "store"), (
        "工作区外的内容没有进记录，说明读这一层没放开（只写不读就是半放开态）")


@pytest.mark.skipif(harness_binary() is None, reason="pet-harness is not built on this machine")
def test_a_read_only_turn_really_starts_nothing_and_a_workspace_turn_really_runs(tmp_path):
    """产品这一侧走到底的一条链：配置键 → argv → 真进程 → 真 spawn 或零 spawn。"""
    binary = harness_binary()

    deny = _one_shot(binary, tmp_path, "read-only")
    assert "is not an execution tier" not in (deny.stdout + deny.stderr), (
        f"真 pet-harness 不认识这个档位：{deny.stderr}")
    assert not (tmp_path / "run-read-only" / "workspace" / "python-ran.txt").exists(), (
        f"只读档里 python 竟然跑了：{deny.stdout}\n{deny.stderr}")

    allow = _one_shot(binary, tmp_path, "workspace")
    marker = tmp_path / "run-workspace" / "workspace" / "python-ran.txt"
    assert marker.exists(), (
        f"工作区协作档里 python 没跑起来：\n{allow.stdout}\n{allow.stderr}")
    assert marker.read_text(encoding="utf-8") == "python-ok"
