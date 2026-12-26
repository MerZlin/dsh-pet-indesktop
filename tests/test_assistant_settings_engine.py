# -*- coding: utf-8 -*-
"""F02 / F03 / F16：设置抽屉按**实际引擎**呈现，能力清单只说真的。

三条口径（`evidence/45/H0-A-CONSOLIDATED-REGISTER-2026-11-15.md` 的 F02/F03/F16）：

1. **F02 按实际引擎呈现**：Harness 真正读的是 `assistant_harness_approval` /
   `assistant_harness_verify`，而抽屉过去只提供旧引擎的
   工具轮数与配方入口——用户按界面调不动真正生效的那几项。这里钉住：抽屉有这三行、
   保存后**下一回合真的按它们跑**（判据用的是 `harness_session` 的读数，不是界面自述）、
   验证命令仍是可选项、留空 = **不声明独立判据**（W30-N07 之后不再说"默认产物档"）、
   旧轮数/配方行不再暗示控制 Harness。
2. **F03 能力清单诚实**：每一行都要有**来源 + 状态**（启用/已关闭/未配置/不可用 + 原因）。
   联网那一行必须是"不可用"并说清本版没有搜索/网页读取工具——文案不许宣称不存在的能力。
3. **F16 注释与行为一致**：`harness_session` 的 `ENGINE_OFF` 注释过去写成"当前默认"
   （实际默认是 PIPE），`pet/config.py` 的 `assistant_harness_verify` 注释先写成"空 = 这一轮
   没有独立验证"、后写成"空 = 产物档"——两次都与行为不符（现在空 = 不声明判据）。
   注释就是这一条的交付物，所以用文本守卫钉住它，并同批断言**行为**确实是注释说的那样
   （否则守卫会保护一句新的假话）。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.assistant import settings_copy  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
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


def _workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


# ------------------------------------------------------------------ F02 可见面
def test_diagnostics_owns_switches_but_not_approval_or_timeout(tmp_path):
    """B3 改写：三个 Harness 键的可见面重新分工（规格 §1.5 / §2.6 #29）。

    * 审批档**没有控件**（顶栏那枚权限按钮是唯一写口，诊断组只给一行只读事实）；
    * 验证判据**没有控件**（核验责任不由用户开关）；
    * 旧回合超时键只为兼容读取，页面上没有控件。
    """
    cfg, drawer = _drawer(tmp_path)
    try:
        assert {"assistant_harness_approval", "assistant_harness_verify",
                "assistant_harness_timeout"} <= set(cfg.data)
        assert "assistant_harness_approval" not in drawer.rows
        assert "assistant_harness_verify" not in drawer.rows, "核验责任不再由用户开关"
        assert "assistant_harness_timeout" not in drawer.rows
        assert drawer.groups[0].rows[2].title_text == "外部工具超时"
        # 2026-11-30（设置瘦身第一批）：引擎开关那一行也删了（默认内置引擎、读取保留），
        # 所以它同样"没有控件"。正控制：同一组第一行（工具开关）还在、可见。
        assert "assistant_harness_engine" not in drawer.rows
        assert drawer.rows["chat_agent_tools"].isVisibleTo(drawer)
    finally:
        drawer.deleteLater()


def test_what_the_drawer_saves_is_what_the_next_turn_reads(tmp_path):
    """保存 → 重开抽屉 → **下一回合**的真实读数；三处必须是同一份。"""
    from pet.assistant import harness_session as session_mod
    from pet.assistant.settings import AssistantSettingsDrawer

    workspace = _workspace(tmp_path)
    # 审批档的**唯一**修改入口是输入区那枚模式位（`mode_chip.py`，Alt+M）；抽屉这一行
    # 只显示（2026-11-17 收口：第二处可选控件已撤）。所以这里照产品里真实发生的那一步
    # 写配置（模式位写的就是这两个键），再验证重开抽屉时读数一致。
    cfg = _cfg(tmp_path, chat_agent_write_root=str(workspace),
               assistant_harness_approval="deny",
               assistant_harness_verify='["cmd", "/c", "echo", "ok"]')
    cfg.save()

    reopened_cfg = Config(base=tmp_path / "config-root")
    reopened = AssistantSettingsDrawer(reopened_cfg)
    try:
        assert "assistant_harness_approval" not in reopened.rows
        assert "assistant_harness_verify" not in reopened.rows
        assert reopened_cfg.get("assistant_harness_verify") == '["cmd", "/c", "echo", "ok"]'
    finally:
        reopened.deleteLater()

    # 下一回合真正读到的就是这两个值（同一条键、同一份配置）
    assert session_mod.approval_mode(reopened_cfg) == "deny"
    assert session_mod.verification_default(reopened_cfg, workspace) == {
        "command": ["cmd", "/c", "echo", "ok"],
        "cwd": str(workspace),
        "expectExitCode": 0,
    }


def test_a_legacy_timeout_is_hidden_and_not_written_back(tmp_path):
    """旧超时没有控件，其他设置的写盘保留旧值。"""
    cfg, drawer = _drawer(tmp_path, assistant_harness_timeout=999999.0)
    try:
        assert "assistant_harness_timeout" not in drawer.rows

        # 只改别的控件：这一项没被用户碰过，磁盘上的 999999 不许被悄悄换成 86400
        drawer.rows["chat_agent_tools"].click()
        assert Config(base=tmp_path / "config-root").get(
            "assistant_harness_timeout") == 999999.0
    finally:
        drawer.deleteLater()


def test_the_verification_config_is_still_optional(tmp_path):
    from pet.assistant import harness_session as session_mod

    cfg, drawer = _drawer(tmp_path)
    try:
        assert session_mod.verification_default(cfg, _workspace(tmp_path)) is None
        assert "assistant_harness_verify" not in drawer.rows, "没有独立核验开关，但仍按默认策略核验"
        # 旧参数不再作为用户控件
        assert "chat_agent_tool_rounds" not in drawer.rows
        # 执行状态入口仍保留（「工具」组的第二行），用于查看旧引擎状态
        assert "chat_agent_exec_status" in drawer.rows
        # B3 起高级页的行是 `settings_rows.SettingsRow`（B1 的行原语），不是主设置窗那份
        from pet.assistant.settings_rows import SettingsRow
        status = drawer.findChild(SettingsRow, "settingRow_chat_agent_exec_status")
        assert status is not None
        assert status.title_text == "旧引擎配方"
        assert drawer.groups[1].rows[1] is status, "它在「工具」组里、排在工具管理之后"
    finally:
        drawer.deleteLater()


def test_the_drawer_offers_no_control_that_changes_the_approval_tier(tmp_path):
    cfg, drawer = _drawer(tmp_path, assistant_harness_approval="ask")
    try:
        assert "assistant_harness_approval" not in drawer.rows
        assert drawer.findChild(object, "settingRow_assistant_harness_approval") is None
        # 诊断组只给一行只读事实，没有可取值控件
        texts = [label.text() for label in drawer.fact_labels]
        assert "审批：每次问我" in texts
    finally:
        drawer.deleteLater()


def test_no_page_write_ever_touches_the_approval_tier(tmp_path):
    """② 任何一次页面写入都不写回 `approvalMode`（这一页没有它的控件，也没有第二个写口）。"""
    cfg, drawer = _drawer(tmp_path, assistant_harness_approval="deny")
    try:
        assert cfg.save() is True
        drawer.rows["chat_agent_tools"].click()
        drawer.rows["chat_agent_tools"].click()
        drawer.groups[2].set_detail_open(True)
        drawer.refresh()
    finally:
        drawer.deleteLater()

    assert Config(base=tmp_path / "config-root").get("assistant_harness_approval") == "deny"


def test_a_draft_from_the_old_build_can_no_longer_resurrect_the_approval_tier(tmp_path):
    """旧版本留下的草稿注册表整条删除之后，审批档不可能被"草稿复活"写回去。

    B3 删掉了 `stash_draft` / `take_draft` / `clear_draft` / `draft_key` 与
    `_UNSETTLED_DRAFTS`（偏好即时之后没有草稿这种状态）。判据换成机制层：那几个入口
    一个都不存在（只剩面板要调的空实现 `has_stashed_draft`，恒 False）。
    """
    import pet.assistant.settings as settings_mod

    for name in ("stash_draft", "take_draft", "clear_draft", "draft_key", "_UNSETTLED_DRAFTS",
                 "FORM_KEYS", "PENDING_COPY", "RESTORED_COPY"):
        assert not hasattr(settings_mod, name), f"草稿机制还留着 {name}"
    assert settings_mod.has_stashed_draft(_cfg(tmp_path)) is False

    cfg, drawer = _drawer(tmp_path, assistant_harness_approval="deny")
    try:
        assert cfg.save() is True
        assert "assistant_harness_approval" not in drawer.rows
        assert drawer.is_dirty() is False
    finally:
        drawer.deleteLater()
    assert Config(base=tmp_path / "config-root").get("assistant_harness_approval") == "deny"


def test_the_drawer_has_no_mode_redirect(tmp_path):
    _, drawer = _drawer(tmp_path)
    try:
        assert not hasattr(drawer, "mode_change_requested")
    finally:
        drawer.deleteLater()


def test_the_exec_tier_has_no_control_and_no_draft_path(tmp_path):
    """① 执行档（"能做到哪一步"）这一页既没有控件也没有草稿路径（顶栏那枚权限按钮是唯一写口）。"""
    cfg, drawer = _drawer(tmp_path, assistant_harness_exec_tier="read-only")
    try:
        assert "assistant_harness_exec_tier" not in drawer.rows
        assert drawer.findChild(object, "settingRow_assistant_harness_exec_tier") is None
        assert drawer.is_dirty() is False
    finally:
        drawer.deleteLater()


def test_no_page_write_ever_touches_the_exec_tier(tmp_path):
    """② 任何一次页面写入都不写回 `assistant_harness_exec_tier`。"""
    cfg, drawer = _drawer(tmp_path, assistant_harness_exec_tier="read-only")
    try:
        assert cfg.save() is True
        drawer.rows["chat_agent_tools"].click()
        drawer.rows["chat_agent_tools"].click()
        drawer.refresh()
    finally:
        drawer.deleteLater()

    assert Config(base=tmp_path / "config-root").get("assistant_harness_exec_tier") == "read-only"


def test_a_draft_from_the_old_build_can_no_longer_resurrect_the_exec_tier(tmp_path):
    """草稿机制整条删除之后，执行档同样不可能被"草稿复活"写回去（机制层判据）。"""
    import pet.assistant.settings as settings_mod

    for name in ("stash_draft", "take_draft", "clear_draft", "draft_key", "_UNSETTLED_DRAFTS"):
        assert not hasattr(settings_mod, name), f"草稿机制还留着 {name}"

    cfg, drawer = _drawer(tmp_path, assistant_harness_exec_tier="read-only")
    try:
        assert cfg.save() is True
        assert "assistant_harness_exec_tier" not in drawer.rows
        drawer.refresh()
    finally:
        drawer.deleteLater()
    assert Config(base=tmp_path / "config-root").get("assistant_harness_exec_tier") == "read-only"


def test_the_tools_row_states_that_web_reading_is_a_tool(tmp_path):
    """工具关掉之后**只剩聊天**：网页读取也是工具，一起用不上。

    W4/CAP2 之后 Harness 的工具表里**有** `web.fetch`（配置好搜索后端时还有 `web.search`），
    所以这一行的真话从"没有联网工具"变成"联网读网页也是工具、关掉就没有"。判据没放松：
    仍然不许把不存在的能力说成还在，并且**必须**把联网这一项绑回工具开关。
    """
    cfg, drawer = _drawer(tmp_path)
    try:
        row = drawer.findChild(object, "settingRow_chat_agent_tools")
        hint = row.desc_label.text()
        assert "只剩聊天与联网" not in hint, f"这一句在宣称不存在的能力：{hint}"
        # 规格 §1.5 的逐字文案：关掉之后**网页读取也用不上**（它也是工具）
        assert hint == settings_copy.ADVANCED_TOOLS_GATE_DESC
        assert "不能读网页" in hint, f"联网读网页是工具，必须在这一行说清楚：{hint}"
    finally:
        drawer.deleteLater()


# ------------------------------------------------------------------ F03 能力清单
def test_the_inventory_states_a_source_and_a_state_for_every_row(tmp_path):
    from pet.assistant import settings as settings_mod

    cfg = _cfg(tmp_path)
    rows = settings_mod.capability_inventory(cfg)
    assert rows, "能力清单不能是空的"
    for row in rows:
        assert row.name, row
        assert row.state in settings_mod.CAPABILITY_STATES, f"{row.name}：{row.state}"
        assert row.source, f"{row.name} 没有写来源"
        # 非"启用"的每一行都要有说得出的话（未配置/不可用必须给原因）
        if row.state != settings_mod.CAPABILITY_ENABLED:
            assert row.detail.strip(), f"{row.name} 状态是 {row.state} 却没给原因"


def test_the_inventory_never_claims_networking_it_cannot_deliver(tmp_path):
    """两行联网：网页读取（web.fetch，工具表真的有）与搜索（取决于后端配置）。

    判据没放松：**没开搜索时搜索行必须说"关着"**；开着且引擎可用时才是"启用"，而且说明
    里要点名是哪个引擎。W11-WEBBRIDGE 之后默认引擎 `baidu` 是**可用**的（经宿主桥回到产品
    里同一份抓取实现），所以这一格的正向断言从"tavily 才启用"扩成"两条路都能启用"。
    """
    from pet.assistant import settings as settings_mod

    # 开着 + 默认引擎：网页读取可用，搜索也真的可用（宿主桥），说明里点名引擎
    cfg = _cfg(tmp_path / "default", assistant_harness_engine="pipe")
    cfg.data.setdefault("chat", {})["web_search"] = {"enabled": True, "engine": "baidu"}
    rows = {row.name: row for row in settings_mod.capability_inventory(cfg)}
    fetch = [row for name, row in rows.items() if "网页" in name]
    search = [row for name, row in rows.items() if "联网（搜索）" in name]
    assert len(fetch) == 1 and len(search) == 1, sorted(rows)
    assert fetch[0].state == settings_mod.CAPABILITY_ENABLED, fetch[0]
    assert "web.fetch" in fetch[0].source, fetch[0]
    assert search[0].state == settings_mod.CAPABILITY_ENABLED, search[0]
    assert "baidu" in search[0].detail, search[0].detail
    assert "抓取" in search[0].detail, search[0].detail
    assert "chat.web_search" in search[0].source, search[0].source

    # 关掉联网搜索：搜索行明说"关着"，并且不宣称能力
    off = _cfg(tmp_path / "off", assistant_harness_engine="pipe")
    off.data.setdefault("chat", {})["web_search"] = {"enabled": False, "engine": "tavily"}
    search_off = [
        row for row in settings_mod.capability_inventory(off) if "联网（搜索）" in row.name
    ][0]
    assert search_off.state == settings_mod.CAPABILITY_DISABLED, search_off

    # 正方向：API 型引擎 + 配置里就有 Key ⇒ 启用，并且来源指向同一份配置
    on = _cfg(tmp_path / "on", assistant_harness_engine="pipe")
    on.data.setdefault("chat", {})["web_search"] = {
        "enabled": True, "engine": "tavily", "api_key": "k-in-config", "max_results": 5,
    }
    search_on = [
        row for row in settings_mod.capability_inventory(on) if "联网（搜索）" in row.name
    ][0]
    assert search_on.state == settings_mod.CAPABILITY_ENABLED, search_on
    assert "tavily" in search_on.detail, search_on.detail
    assert "不核对" in search_on.detail, (
        f"设置页不读钥匙串，就必须说明 Key 没被核对过：{search_on.detail}")

    # 旧引擎（进程内）跑自己的联网设置，Harness 的 web 工具对它不生效
    legacy = _cfg(tmp_path / "legacy", assistant_harness_engine="off")
    fetch_legacy = [
        row for row in settings_mod.capability_inventory(legacy) if "网页" in row.name
    ][0]
    assert fetch_legacy.state != settings_mod.CAPABILITY_ENABLED, fetch_legacy


def test_the_inventory_follows_the_engine_and_the_three_switches(tmp_path):
    from pet.assistant import settings as settings_mod

    def by_name(config, needle):
        for row in settings_mod.capability_inventory(config):
            if needle in row.name:
                return row
        raise AssertionError(f"能力清单里没有 {needle} 这一行")

    harness = _cfg(tmp_path / "a", assistant_harness_engine="stdio")
    assert "Harness" in by_name(harness, "引擎").detail

    legacy = _cfg(tmp_path / "b", assistant_harness_engine="off")
    legacy_row = by_name(legacy, "引擎")
    assert "旧引擎（进程内）" in legacy_row.detail, legacy_row
    assert "Harness（pipe）" not in legacy_row.detail, legacy_row

    # 工具总开关关着 ⇒ 写/执行**实际用不上**：照配置值报"启用"是在骗用户
    off = _cfg(tmp_path / "c", chat_agent_tools=False)
    assert by_name(off, "工具").state == settings_mod.CAPABILITY_DISABLED
    assert by_name(off, "写文件").state == settings_mod.CAPABILITY_DISABLED
    assert by_name(off, "执行命令").state == settings_mod.CAPABILITY_DISABLED
    # 只关写：工具照旧，写这一项变成已关闭
    no_write = _cfg(tmp_path / "c2", chat_agent_write_enabled=False)
    assert by_name(no_write, "工具").state == settings_mod.CAPABILITY_ENABLED
    assert by_name(no_write, "写文件").state == settings_mod.CAPABILITY_DISABLED

    approval = _cfg(tmp_path / "d", assistant_harness_engine="stdio",
                    assistant_harness_approval="deny")
    assert approval.save() is True
    row = by_name(approval, "审批")
    assert "deny" in (row.state + row.detail).lower() or "拒绝" in (row.state + row.detail)


def test_the_inventory_reads_no_keychain_and_no_provider_probe(tmp_path, monkeypatch):
    """清单是开设置页就会跑的东西：只读配置，不读钥匙串、不联网、不探 provider。"""
    from pet.assistant import settings as settings_mod

    def forbidden(*_args, **_kwargs):
        raise AssertionError("能力清单不许读钥匙串/探测 provider")

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(Config, "resolve_api_key", forbidden, raising=False)
    rows = settings_mod.capability_inventory(cfg)
    assert rows


def test_the_inventory_reports_the_model_provider_state(tmp_path, monkeypatch):
    """出厂就有一个默认服务商；判据与空态共用 `cards.model_configured`（不读凭据）。"""
    from pet.assistant import cards as cards_mod
    from pet.assistant import settings as settings_mod

    cfg = _cfg(tmp_path)

    def model_row():
        rows = [row for row in settings_mod.capability_inventory(cfg) if "模型" in row.name]
        assert len(rows) == 1, [row.name for row in settings_mod.capability_inventory(cfg)]
        return rows[0]

    assert model_row().state == settings_mod.CAPABILITY_ENABLED, model_row()
    monkeypatch.setattr(cards_mod, "model_configured", lambda _config: False)
    row = model_row()
    assert row.state == settings_mod.CAPABILITY_UNCONFIGURED
    assert "服务商" in row.detail or "模型" in row.detail


def test_the_drawer_no_longer_shows_the_internal_inventory(tmp_path):
    _, drawer = _drawer(tmp_path)
    try:
        assert "assistant_capability_inventory" not in drawer.rows
    finally:
        drawer.deleteLater()


# --------------------------------------------------- F02 真进程：下一回合的实际配置
#: 这台机器有没有构建 `pet-harness`（没构建就跳过，不当成失败——跳过与失败必须能区分）。
HARNESS_BINARY = harness_binary()


def test_the_saved_settings_reach_the_real_harness_process(tmp_path, monkeypatch):
    """真 `pet-harness` 一轮：抽屉里存下的审批档真的成了子进程的命令行。

    判据不是界面自述，而是产品自己交给 `subprocess` 的那串 argv（`StdioTransport.argv`
    就是 `start()` 直接 Popen 的那一份）——这是 F02 那句"改完重开并检查下一回合真实
    有效配置"的真机版本：配置 → 会话 → 子进程命令，一条链走到底。

    用 stdio 而不是生产默认的 pipe：pipe 的管道名是**进程外全局**的，并发跑测试时会
    连到别人已经起好的服务上，那一条 argv 就证明不了本用例的配置。stdio 每次都自己
    养一个子进程，隔离得住。脚本 provider：不联网、不读凭据、不碰真实用户目录
    （`isolated` 把 AppData/Temp/HOME 全指向 tmp）。
    """
    if HARNESS_BINARY is None:
        pytest.skip("pet-harness is not built on this machine")
    from pet.assistant import harness_lane as lane_mod
    from pet.assistant import harness_session as session_mod
    from pet.assistant import panel as asst_panel
    from pet.harness_client import transport as transport_mod
    from tests.test_assistant_panel import _FakeService

    recorded: dict = {}
    real_argv = transport_mod.StdioTransport.argv

    def spy(self):
        argv = list(real_argv(self))
        recorded["argv"] = argv
        return argv

    monkeypatch.setattr(transport_mod.StdioTransport, "argv", spy)

    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, [{"text": "好的", "finishReason": "stop"}])
        cfg = _cfg(
            tmp_path,
            assistant_harness_engine=session_mod.ENGINE_STDIO,
            assistant_harness_script=str(script),
            assistant_harness_root=str(tmp_path / "harness-store"),
            chat_agent_write_root=str(workspace),
            # 审批档由输入区那枚模式位写；抽屉只显示它（2026-11-17 收口）。
            assistant_harness_approval="deny",
        )
        cfg.save()
        cfg = Config(base=tmp_path / "config-root")
        panel = asst_panel.AssistantPanel(cfg, service=_FakeService())
        try:
            panel.set_input_text("说一句就好")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None and lane.turn is not None, "这一轮必须在 Harness 上跑"
            deadline = time.monotonic() + 120.0
            while time.monotonic() < deadline and panel._busy:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            assert lane.turn is None, "终态之后不许还挂着一个在途回合"
        finally:
            lane_mod.close_lane(panel)
            panel.deleteLater()

    argv = recorded.get("argv") or []
    assert argv, "这一轮没有真的把 pet-harness 拉起来"
    assert "--approval" in argv, argv
    assert argv[argv.index("--approval") + 1] == "deny", (
        f"抽屉里存的审批档没有进真子进程的命令行：{argv}")


# ------------------------------------------------------------------ F16 注释

def test_the_engine_default_comment_matches_the_code(monkeypatch):
    """`off` 是显式回退档，默认是 PIPE——注释与常量、与真实读数三者一致。"""
    from pet.assistant import harness_session as session_mod

    # conftest 给每个用例设了 `DSH_PET_ASSISTANT_ENGINE=off`（既有用例按进程内引擎写），
    # 这里要看的是**产品默认**，所以先把那个覆盖摘掉。
    monkeypatch.delenv(session_mod.ENGINE_ENV, raising=False)

    source = (REPO_ROOT / "pet" / "assistant" / "harness_session.py").read_text(
        encoding="utf-8")
    assert "`off` 是当前默认" not in source, "注释还在说 off 是默认（实际 ENGINE_DEFAULT = pipe）"
    assert session_mod.ENGINE_DEFAULT == session_mod.ENGINE_PIPE
    # 行为：不设这一键时真的是 PIPE，不是 off
    assert session_mod.engine_mode(None) == session_mod.ENGINE_PIPE


def test_the_verify_default_comment_matches_verification_default(tmp_path):
    """`assistant_harness_verify` 留空 = **不声明独立判据**（不是产物档，也不是"没有验证"）。

    这一条的交付物就是那句注释，所以断言钉的是**注释里的字**：它必须写"不声明判据"，
    而且不许再出现"产物"（旧口径"空 = 产物档"是这一批要消掉的假话），同时行为侧必须
    真的是"没有 spec"——否则守卫会保护一句新的假话。
    """
    from pet.assistant import harness_session as session_mod

    workspace = _workspace(tmp_path)
    source = (REPO_ROOT / "pet" / "config.py").read_text(encoding="utf-8")
    line = next(row for row in source.splitlines()
                if '"assistant_harness_verify"' in row and "#" in row)
    assert "没有独立验证" not in line, f"配置表注释与行为相反：{line.strip()}"
    # 缺省不再声称产物档（这是新事实，比旧断言更严：一句里连"产物"都不许有）
    assert "产物" not in line, f"缺省已经不是产物档，注释不许再这么写：{line.strip()}"
    assert "不声明" in line and "判据" in line, (
        f"这一行必须写出「留空 = 不声明独立判据」：{line.strip()}")

    # 行为侧：留空 → 不声明 spec；显式 off → 同样是 None（读数相同，说法不同见
    # `test_delivered_unverified_surface.py` 里那一条两档对照）
    assert session_mod.verification_default(_cfg(tmp_path), workspace) is None
    off = _cfg(tmp_path / "off", assistant_harness_verify="off")
    assert session_mod.verification_default(off, workspace) is None
    # 只有**显式**写下的判据才进验证路径（缺省不会被补出来）
    explicit = _cfg(tmp_path / "explicit",
                    assistant_harness_verify='["cmd","/c","exit","0"]')
    assert session_mod.verification_default(explicit, workspace) is not None
    # 写坏的那一份必须是**可捕获的拒绝**，不许静默退回"没有判据"
    broken = _cfg(tmp_path / "broken", assistant_harness_verify='["cmd","/c"')
    with pytest.raises(session_mod.VerifyConfigError):
        session_mod.verification_default(broken, workspace)




def test_disabling_the_engine_bypasses_an_existing_lane_for_the_next_send(tmp_path):
    """`assistant_harness_engine=off` 仍然生效——只是不再有开关可拨。

    2026-11-30（设置瘦身第一批）：那一行删了，键的**读取保留**（显式选过旧引擎的用户继续
    走旧引擎）。所以判据改成直接写配置：写盘之后下一回合真的不再派给 Harness。
    """
    from types import SimpleNamespace

    from pet.assistant.harness_lane import lane_for, send_lane

    cfg, drawer = _drawer(tmp_path, assistant_harness_engine="pipe")
    lane = object()
    panel = SimpleNamespace(config=cfg, _harness_lane=lane)
    try:
        assert drawer.findChild(QWidget, "settingRow_assistant_harness_engine") is None
        # 派发判据只有一个入口：`(lane, "")` = 走 Harness；`(None, "")` = 引擎明确关着。
        assert send_lane(panel) == (lane, "")
        cfg.set("assistant_harness_engine", "off")
        assert cfg.save() is True
        assert Config(base=tmp_path / "config-root").get("assistant_harness_engine") == "off"
        assert send_lane(panel) == (None, "")
        assert lane_for(panel) is lane
        cfg.set("assistant_harness_engine", "pipe")
        assert cfg.save() is True
        assert send_lane(panel) == (lane, "")
    finally:
        drawer.deleteLater()


# =============================================================== 设置瘦身第一批（2026-11-30）
def test_the_engine_switch_row_is_gone_but_the_read_is_kept(tmp_path, monkeypatch):
    """那一行删了，**读取保留**：显式选过旧引擎的用户没被强制切走。

    这是本批唯一一条"删行不删读"的处置。审计点名过的那批用户（盘上写着 `off`）如果被
    强制切到内置引擎，等于产品替他们改了决定；反过来把开关留着，又是"设置是常态"。
    所以：不再有开关，新用户默认内置，旧值照旧生效。
    """
    from pet.assistant import harness_session as session_mod
    from pet.assistant import settings_copy

    cfg, drawer = _drawer(tmp_path, assistant_harness_engine="off")
    try:
        assert "assistant_harness_engine" not in drawer.rows
        assert drawer.findChild(QWidget, "assistantHarnessEngine") is None
        assert not [name for name in dir(settings_copy) if name.startswith("ADVANCED_ENGINE")]
        # 正控制：同一组的第一行（工具开关）仍在，证明上面两条"找不到"不是查找失效。
        assert drawer.findChild(QWidget, "assistantChatAgentTools") is not None
    finally:
        drawer.deleteLater()

    # 已显式选过旧引擎的用户继续走旧引擎（值仍在盘上，读点也仍在）。
    assert cfg.get("assistant_harness_engine") == "off"
    assert session_mod.engine_mode(cfg) == session_mod.ENGINE_OFF

    # 新用户（键为空）默认内置 Harness。测试进程里 conftest 设了 env 覆盖，摘掉才看得到
    # 产品默认值。
    monkeypatch.delenv(session_mod.ENGINE_ENV, raising=False)
    fresh = Config(base=tmp_path / "fresh")
    assert fresh.get("assistant_harness_engine") == ""
    assert session_mod.engine_mode(fresh) == session_mod.ENGINE_DEFAULT
    assert session_mod.ENGINE_DEFAULT == session_mod.ENGINE_PIPE
