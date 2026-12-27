# -*- coding: utf-8 -*-
"""助手侧 → 桌宠侧的状态镜像：动作映射内核 + 事件通路。

对标缺口（HARNESS-GAP 2026-10-31 P0-1）：桌宠只镜像**外部** agent（`pet/agent_link/`
的 DSH / Claude / Cursor / OpenCode 监视器），**自己的助手在跑任务时一声不响**。
本批只做助手侧 → 桌宠侧的通路与映射内核，落在 `pet/agent_link/`，呈现走既有
`request_link_anim` / `request_link_idle` 接缝（`overlay_shell.py::OverlayShell.request_link_anim` /
`::OverlayShell.request_link_idle`、`window.py::PetWindow.request_link_anim`）——`overlay_shell.py` 一行都不加。

六条硬要求（本文件逐条钉住）：

1. 六个状态（干活 / 等你回答 / 等你批准 / 完成 / 失败 / 停止）都能发布，且各自
   映射到一个**确定**动作名（数据驱动表，不是散在 if/else 里的字面量）；
2. 速率限制生效：同一状态连发 10 次只出 1 次；
3. 通路未装配 / 桌宠不在 / 素材里没有这个动作 → 静默降级，一个异常都不许穿出去；
4. 既有外部 agent 的状态链路（`_on_agent_state` → `request_link_anim`）行为不变；
5. 发布是非阻塞的（桌宠侧慢不许拖住助手回合）；
6. 有界：状态集合、原因码集合、每种状态的速率窗口都不随对话增长。
"""

from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication

import pet.agent_link.assistant_mirror as assistant_mirror
from pet.agent_link.assistant_mirror import (
    ACTION_TABLE,
    AMBIENT_WINDOW_S,
    KIND_ANIM,
    KIND_IDLE,
    MIRROR_STATES,
    PRIORITY_AMBIENT,
    PRIORITY_RESULT,
    PRIORITY_SALIENT,
    PUBLISH_REASONS,
    REASON_DEDUPED,
    REASON_DELIVERY_FAILED,
    REASON_HIDDEN,
    REASON_NO_ACTION,
    REASON_NO_PORT,
    REASON_RATE_LIMITED,
    REASON_UNKNOWN_STATE,
    SALIENT_WINDOW_S,
    STATE_AWAITING_ANSWER,
    STATE_AWAITING_PLAN,
    STATE_DONE,
    STATE_FAILED,
    STATE_STOPPED,
    STATE_WORKING,
    AssistantMirrorPublisher,
    DirectPort,
    NullPort,
    action_for,
    priority_for_name,
    rejection_reason,
    resolve_action,
)
from pet.agent_link.assistant_mirror_link import AssistantMirrorLink

# 真实角色包（assets/characters/shenshen/videos/random）里的动作名后缀 —— 解析
# 用例必须照真实素材名走，否则"精确名 + 关键词回退"两档都是空话。
REAL_ACTS = [
    "工作状态-忙碌点按",
    "工作状态-原地踱步张望",
    "工作状态-垂头叹气冒汗",
    "工作状态-雀跃庆祝",
    "工作状态-思考冒泡",
    "工作状态-清点归档",
    "轻快记录",
    "漂浮踏步",
]

EXPECTED_ACTION = {
    STATE_WORKING: "工作状态-忙碌点按",
    STATE_AWAITING_ANSWER: "工作状态-思考冒泡",
    STATE_AWAITING_PLAN: "工作状态-原地踱步张望",
    STATE_DONE: "工作状态-雀跃庆祝",
    STATE_FAILED: "工作状态-垂头叹气冒汗",
}


# ---------------------------------------------------------------- 测试替身
class RecordingPort:
    """记录每次投递的端口替身（纯 Python，不依赖 Qt）。"""

    def __init__(self, *, available: bool = True, acts=None, visible: bool = True,
                 raise_on_deliver: bool = False) -> None:
        self.calls: list[tuple] = []
        self._available = available
        self._acts = list(REAL_ACTS if acts is None else acts)
        self._visible = visible
        self._raise = raise_on_deliver

    def available(self) -> bool:
        return self._available

    def target(self, action):
        if action.kind == KIND_IDLE:
            return (KIND_IDLE, "")
        name = resolve_action(action, self._acts)
        return None if name is None else (KIND_ANIM, name)

    def deliver(self, kind, name):
        self.calls.append((kind, name))
        if self._raise:
            raise RuntimeError("桌宠侧炸了")


class _Sink:
    """桌宠侧替身：只暴露 request_link_anim / request_link_idle / cats / isVisible。"""

    def __init__(self, *, acts=None, visible=True, sleep_s=0.0) -> None:
        self.cats = {"acts": list(REAL_ACTS if acts is None else acts)}
        self.idles = ["待机呼吸"]
        self.calls: list[tuple] = []
        self.touched: list[str] = []
        self._visible = visible
        self._sleep_s = sleep_s

    def isVisible(self):
        self.touched.append("isVisible")
        return self._visible

    def request_link_anim(self, name):
        self.touched.append("request_link_anim")
        if self._sleep_s:
            time.sleep(self._sleep_s)
        self.calls.append(("anim", name))

    def request_link_idle(self):
        self.touched.append("request_link_idle")
        if self._sleep_s:
            time.sleep(self._sleep_s)
        self.calls.append(("idle", ""))


class _BareSink:
    """只有 isVisible、没有联动接缝的窗（桌宠不在 / 接缝未装配）。"""

    def isVisible(self):
        return True


@pytest.fixture
def qt_app():
    return QApplication.instance() or QApplication([])


# ============================================================================
# 1. 动作映射内核：状态 → 动作名（数据驱动，六个状态各有确定答案）
# ============================================================================
class TestActionMappingTable:
    @pytest.mark.parametrize("state", MIRROR_STATES)
    def test_every_state_has_a_table_entry(self, state):
        action = action_for(state)
        assert action is not None, f"{state} 没有映射，桌宠对这一状态永远没反应"
        assert action.kind in (KIND_ANIM, KIND_IDLE)
        assert action.summary, "每个状态都要有一句人话说明（报告里那张表就从它生成）"

    @pytest.mark.parametrize("state", MIRROR_STATES)
    def test_mapping_is_deterministic(self, state):
        """同一个状态问两次必须是同一个动作——否则"确定动作"是空话。"""
        assert action_for(state) == action_for(state)

    def test_states_are_bounded(self):
        """状态集合有界且全部在表里：发布面不允许出现表外状态。"""
        assert len(MIRROR_STATES) == 6
        assert set(MIRROR_STATES) == set(ACTION_TABLE)

    @pytest.mark.parametrize("state", MIRROR_STATES)
    def test_every_state_has_a_positive_rate_window(self, state):
        assert action_for(state).window_s > 0

    def test_windows_are_two_tiers_only(self):
        """两档窗口：干活是环境态（久一点），其余是"要你看一眼"（短一点）。"""
        assert action_for(STATE_WORKING).window_s == AMBIENT_WINDOW_S
        for state in (STATE_AWAITING_ANSWER, STATE_AWAITING_PLAN, STATE_DONE,
                      STATE_FAILED):
            assert action_for(state).window_s == SALIENT_WINDOW_S
        assert AMBIENT_WINDOW_S > SALIENT_WINDOW_S

    @pytest.mark.parametrize("state", MIRROR_STATES)
    def test_resolve_against_real_asset_names(self, state):
        """真实角色包素材里必须解析得出确定动作名（不是猜的）。"""
        action = action_for(state)
        got = resolve_action(state, REAL_ACTS)
        if action.kind == KIND_IDLE:
            assert got == "", "回待机不需要素材名"
        else:
            assert got == EXPECTED_ACTION[state]

    def test_keyword_fallback_when_exact_name_missing(self):
        """换了角色包（动作名不统一）时按语义关键词回退，不许直接放弃。"""
        acts = ["忙碌键盘敲击", "原地张望等主人", "垂头冒汗", "开心庆祝", "思考中"]
        assert resolve_action(STATE_WORKING, acts) == "忙碌键盘敲击"
        assert resolve_action(STATE_AWAITING_PLAN, acts) == "原地张望等主人"
        assert resolve_action(STATE_FAILED, acts) == "垂头冒汗"
        assert resolve_action(STATE_DONE, acts) == "开心庆祝"

    def test_missing_assets_degrade_to_none(self):
        """素材里一个都对不上 → None（调用方静默跳过，不报错、不弹窗）。"""
        assert resolve_action(STATE_WORKING, []) is None
        assert resolve_action(STATE_DONE, ["毫不相干的动作"]) is None
        assert resolve_action(STATE_DONE, None) is None

    def test_stopped_requests_idle_not_an_animation(self):
        """停止 = 撤掉正在播的联动动作回待机，不能给它配一段"庆祝"。"""
        action = action_for(STATE_STOPPED)
        assert action.kind == KIND_IDLE
        assert action.name == ""


# ============================================================================
# 2. 去重与速率限制（纯函数层）
# ============================================================================
class TestRateLimitDecision:
    def test_first_publish_is_allowed(self):
        assert rejection_reason(STATE_WORKING, 100.0, "", {}) is None

    def test_same_state_inside_window_is_deduped(self):
        last = {STATE_DONE: 100.0}
        assert rejection_reason(STATE_DONE, 101.0, STATE_DONE, last) == REASON_DEDUPED

    def test_same_state_after_window_is_allowed(self):
        last = {STATE_DONE: 100.0}
        now = 100.0 + SALIENT_WINDOW_S + 0.01
        assert rejection_reason(STATE_DONE, now, STATE_DONE, last) is None

    def test_alternating_states_are_rate_limited(self):
        """A→B→A 抖：A 不是"上一条"也不是首次，但仍在自己的窗口内。"""
        last = {STATE_WORKING: 100.0}
        assert rejection_reason(STATE_WORKING, 101.0, STATE_DONE, last) == REASON_RATE_LIMITED

    def test_unknown_state_is_rejected(self):
        assert rejection_reason("thinking", 100.0, "", {}) == REASON_UNKNOWN_STATE
        assert rejection_reason("", 100.0, "", {}) == REASON_UNKNOWN_STATE

    def test_clock_going_backwards_does_not_lock_a_state_out(self):
        """注入的时钟回拨（测试/系统休眠）不许把某个状态永久卡死。"""
        last = {STATE_DONE: 100.0}
        assert rejection_reason(STATE_DONE, 50.0, STATE_DONE, last) is None


# ============================================================================
# 3. 发布：六个状态都能发出去，且端口收到的动作是确定的
# ============================================================================
class TestPublishing:
    @pytest.mark.parametrize("state", MIRROR_STATES)
    def test_each_state_publishes_one_determinate_delivery(self, state):
        port = RecordingPort()
        pub = AssistantMirrorPublisher(port, clock=lambda: 1000.0)
        assert pub.publish(state) is True
        action = action_for(state)
        expected = ("idle", "") if action.kind == KIND_IDLE else ("anim", EXPECTED_ACTION[state])
        assert port.calls == [expected]
        assert pub.stats()["accepted"] == 1

    def test_same_state_ten_times_delivers_once(self):
        port = RecordingPort()
        pub = AssistantMirrorPublisher(port, clock=lambda: 1000.0)
        results = [pub.publish(STATE_WORKING) for _ in range(10)]
        assert results == [True] + [False] * 9
        assert len(port.calls) == 1, f"桌宠会抽风：连发 10 次出了 {len(port.calls)} 次"
        assert pub.stats()["reasons"][REASON_DEDUPED] == 9

    def test_full_turn_sequence_is_mirrored(self):
        """一个真实回合的形状：干活 → 等你回答 → 接着干 → 完成。"""
        now = [100.0]
        port = RecordingPort()
        pub = AssistantMirrorPublisher(port, clock=lambda: now[0])
        assert pub.publish(STATE_WORKING) is True
        now[0] += 5.0
        assert pub.publish(STATE_AWAITING_ANSWER) is True
        now[0] += 5.0
        assert pub.publish(STATE_WORKING) is True   # 自己的窗口早已过期
        now[0] += 5.0
        assert pub.publish(STATE_DONE) is True
        assert port.calls == [
            ("anim", EXPECTED_ACTION[STATE_WORKING]),
            ("anim", EXPECTED_ACTION[STATE_AWAITING_ANSWER]),
            ("anim", EXPECTED_ACTION[STATE_WORKING]),
            ("anim", EXPECTED_ACTION[STATE_DONE]),
        ]

    def test_unknown_state_never_reaches_the_pet(self):
        port = RecordingPort()
        pub = AssistantMirrorPublisher(port, clock=lambda: 1000.0)
        assert pub.publish("planning") is False
        assert port.calls == []
        assert pub.stats()["reasons"][REASON_UNKNOWN_STATE] == 1

    def test_publish_does_not_interrupt_the_existing_link_seam(self, qt_app):
        """只准碰 request_link_anim / request_link_idle：既有调用方语义不许被改。"""

        class Watched(_Sink):
            def __getattr__(self, name):
                if name.startswith("_"):
                    raise AttributeError(name)
                raise AssertionError(f"镜像碰了不该碰的接缝：{name}")

        sink = Watched()
        link = AssistantMirrorLink(sink, clock=lambda: 1000.0)
        assert link.publish(STATE_WORKING) is True
        qt_app.processEvents()
        assert sink.calls == [("anim", EXPECTED_ACTION[STATE_WORKING])]
        assert set(sink.touched) <= {"isVisible", "request_link_anim", "request_link_idle"}


# ============================================================================
# 4. 静默降级：通路未装配 / 桌宠不在 / 素材缺 / 桌宠侧抛异常
# ============================================================================
class TestSilentDegradation:
    def test_no_port_is_silent(self):
        pub = AssistantMirrorPublisher(None, clock=lambda: 1000.0)
        assert pub.publish(STATE_WORKING) is False
        assert pub.stats()["reasons"][REASON_NO_PORT] == 1

    def test_null_port_is_silent(self):
        pub = AssistantMirrorPublisher(NullPort(), clock=lambda: 1000.0)
        assert pub.publish(STATE_DONE) is False

    def test_port_reporting_unavailable_is_silent(self):
        port = RecordingPort(available=False)
        pub = AssistantMirrorPublisher(port, clock=lambda: 1000.0)
        assert pub.publish(STATE_DONE) is False
        assert port.calls == []
        assert pub.stats()["attempts"] == 1

    def test_missing_asset_is_silent(self):
        port = RecordingPort(acts=[])
        pub = AssistantMirrorPublisher(port, clock=lambda: 1000.0)
        assert pub.publish(STATE_DONE) is False
        assert port.calls == []
        assert pub.stats()["reasons"][REASON_NO_ACTION] == 1

    def test_missing_asset_is_silent_through_the_real_port(self):
        """走**产品端口**（DirectPort）而不是测试替身：素材解析也必须自己兜住。"""
        sink = _Sink(acts=[])
        pub = AssistantMirrorPublisher(DirectPort(sink), clock=lambda: 1000.0)
        assert pub.publish(STATE_DONE) is False
        assert sink.calls == []
        assert pub.stats()["reasons"][REASON_NO_ACTION] == 1
        assert pub.stats()["tracked_states"] == 0, "没真正发出去的状态不许占速率窗口"

    def test_delivery_exception_does_not_escape(self):
        port = RecordingPort(raise_on_deliver=True)
        pub = AssistantMirrorPublisher(port, clock=lambda: 1000.0)
        assert pub.publish(STATE_DONE) is True   # 决定是"该发"，只是没送到
        assert pub.stats()["reasons"][REASON_DELIVERY_FAILED] == 1

    def test_sink_without_link_seam_is_silent(self, qt_app):
        """桌宠接缝没装配（窗口没有 request_link_anim）：静默 False，不抛。"""
        link = AssistantMirrorLink(_BareSink(), clock=lambda: 1000.0)
        assert link.publish(STATE_WORKING) is False
        qt_app.processEvents()
        assert link.stats()["reasons"][REASON_NO_PORT] == 1

    def test_no_sink_at_all_is_silent(self, qt_app):
        link = AssistantMirrorLink(None, clock=lambda: 1000.0)
        assert link.publish(STATE_DONE) is False
        qt_app.processEvents()
        assert link.stats()["reasons"][REASON_NO_PORT] == 1

    def test_hidden_pet_does_not_animate(self, qt_app):
        """桌宠隐藏时不播动作（零功耗语义，与外部 agent 那条路一致）。"""
        sink = _Sink(visible=False)
        link = AssistantMirrorLink(sink, clock=lambda: 1000.0)
        assert link.publish(STATE_WORKING) is True
        qt_app.processEvents()
        assert sink.calls == []
        assert link.stats()["reasons"][REASON_HIDDEN] == 1

    def test_direct_port_reports_hidden_without_raising(self):
        sink = _Sink(visible=False)
        port = DirectPort(sink)
        pub = AssistantMirrorPublisher(port, clock=lambda: 1000.0)
        assert pub.publish(STATE_WORKING) is True
        assert sink.calls == []
        assert pub.stats()["reasons"][REASON_HIDDEN] == 1


# ============================================================================
# 5. 非阻塞：桌宠侧慢不许拖住助手回合
# ============================================================================
class TestNonBlocking:
    def test_publish_returns_before_the_pet_finishes(self, qt_app):
        """桌宠侧一次动作调用 300 ms：发布必须立刻返回，投递排到 GUI 线程。"""
        sink = _Sink(sleep_s=0.3)
        link = AssistantMirrorLink(sink, clock=lambda: 1000.0)

        start = time.perf_counter()
        assert link.publish(STATE_WORKING) is True
        assert link.publish(STATE_DONE) is True
        publish_s = time.perf_counter() - start
        assert publish_s < 0.05, f"发布被桌宠侧拖住了：{publish_s * 1000:.1f} ms"
        # 排到 GUI 线程这一步还没跑（这正是"不阻塞"的证据）
        qt_app.processEvents()
        assert len(sink.calls) == 2

    def test_publish_cost_is_microseconds(self):
        """纯内核一次发布（含去重判定 + 真投递）是微秒级。"""
        now = [0.0]
        port = RecordingPort()
        pub = AssistantMirrorPublisher(port, clock=lambda: now[0])
        samples = []
        state = STATE_DONE
        for i in range(2000):
            # 每次把时钟推过窗口，绕开速率限制——量的是"决定 + 投递"本身
            now[0] = float(i * 10)
            state = STATE_DONE if state == STATE_FAILED else STATE_FAILED
            t0 = time.perf_counter()
            pub.publish(state)
            samples.append(time.perf_counter() - t0)
        assert len(port.calls) == 2000, "这条用例量的是真投递，不是被限速挡下的路径"
        samples.sort()
        median_us = samples[len(samples) // 2] * 1e6
        assert median_us < 200.0, f"一次发布中位 {median_us:.1f} µs，太重了"


# ============================================================================
# 6. 有界：状态集合 / 原因码 / 记账表都不随对话增长
# ============================================================================
class TestBounded:
    def test_reason_codes_are_a_fixed_set(self):
        pub = AssistantMirrorPublisher(RecordingPort(), clock=lambda: 1000.0)
        pub.publish(STATE_WORKING)
        pub.publish("bogus")
        stats = pub.stats()
        assert set(stats["reasons"]) == set(PUBLISH_REASONS)
        assert stats["last_state"] in MIRROR_STATES or stats["last_state"] == ""

    def test_bookkeeping_keys_do_not_grow(self):
        now = [0.0]
        pub = AssistantMirrorPublisher(RecordingPort(), clock=lambda: now[0])
        for i in range(500):
            now[0] = float(i * 10)
            for state in MIRROR_STATES:
                pub.publish(state)
        assert pub.stats()["tracked_states"] <= len(MIRROR_STATES)
        assert pub.stats()["attempts"] == 3000

    def test_reset_clears_the_windows(self):
        port = RecordingPort()
        pub = AssistantMirrorPublisher(port, clock=lambda: 1000.0)
        assert pub.publish(STATE_WORKING) is True
        assert pub.publish(STATE_WORKING) is False
        pub.reset()
        assert pub.publish(STATE_WORKING) is True
        assert len(port.calls) == 2


# ============================================================================
# 7. 既有外部 agent 的状态链路行为不变
# ============================================================================
class _ExternalWin:
    """既有 test_agent_link 里那个 DummyPetWindow 的同形替身（多记一份调用序）。"""

    def __init__(self, acts=None):
        self.cats = {"acts": list(REAL_ACTS if acts is None else acts)}
        self.idles = ["待机呼吸"]
        self.link_calls: list[tuple] = []
        self.other_calls: list[str] = []

    def isVisible(self):
        return True

    def request_link_anim(self, name):
        self.link_calls.append(("anim", name))

    def request_link_idle(self):
        self.link_calls.append(("idle", ""))

    def set_link_next_provider(self, provider):
        self.other_calls.append("set_link_next_provider")
        self.provider = provider

    def clear_pending_link_anim(self):
        self.other_calls.append("clear_pending_link_anim")

    def show_bubble(self, text, duration_ms=3000):
        self.other_calls.append("show_bubble")

    def _pick(self, lst):
        return lst[0]


class TestExternalAgentChainUnchanged:
    def test_external_busy_state_still_drives_the_pet(self, tmp_path):
        from pet.agent_link import AgentLinkManager
        from pet.config import Config

        app = QApplication.instance() or QApplication([])
        win = _ExternalWin()
        mgr = AgentLinkManager(win, Config(base=tmp_path), min_interval=0.0)
        try:
            mgr._on_agent_state("claude", "thinking")
            assert win.link_calls, "外部 agent 开始干活必须照样驱动桌宠"
            first = win.link_calls[-1]
            assert first[0] == "anim"
            app.processEvents()
            # 外部 agent 的状态流不许落到助手镜像上
            stats = mgr.assistant_mirror_stats()
            assert stats["attempts"] == 0
            assert stats["last_state"] == ""
        finally:
            mgr.shutdown()

    def test_external_idle_still_returns_to_idle(self, tmp_path):
        from pet.agent_link import AgentLinkManager
        from pet.config import Config

        app = QApplication.instance() or QApplication([])
        win = _ExternalWin()
        mgr = AgentLinkManager(win, Config(base=tmp_path), min_interval=0.0)
        try:
            mgr._on_agent_state("dsh", "working")
            app.processEvents()
            before = len(win.link_calls)
            mgr._on_agent_state("dsh", "idle")
            app.processEvents()
            assert len(win.link_calls) > before
            assert win.link_calls[-1] == ("idle", "")
        finally:
            mgr.shutdown()

    def test_manager_routes_assistant_state_to_the_link_seam(self, tmp_path):
        """装配点：管理器的发布入口 → 桌宠的 request_link_anim。"""
        from pet.agent_link import AgentLinkManager
        from pet.config import Config

        app = QApplication.instance() or QApplication([])
        win = _ExternalWin()
        mgr = AgentLinkManager(win, Config(base=tmp_path), min_interval=0.0)
        try:
            assert mgr.publish_assistant_state(STATE_WORKING) is True
            app.processEvents()
            assert win.link_calls[-1] == ("anim", EXPECTED_ACTION[STATE_WORKING])
            # 停止 = 回待机，不是"庆祝"
            assert mgr.publish_assistant_state(STATE_STOPPED) is True
            app.processEvents()
            assert win.link_calls[-1] == ("idle", "")
        finally:
            mgr.shutdown()

    def test_manager_without_a_pet_degrades_silently(self, tmp_path):
        from pet.agent_link import AgentLinkManager
        from pet.config import Config

        app = QApplication.instance() or QApplication([])
        mgr = AgentLinkManager(None, Config(base=tmp_path), min_interval=0.0)
        try:
            assert mgr.publish_assistant_state(STATE_DONE) is False
            app.processEvents()
            assert mgr.assistant_mirror_stats()["reasons"][REASON_NO_PORT] == 1
        finally:
            mgr.shutdown()


# ============================================================================
# 8. 联动接缝的优先级：显著态不许被随后的低优先级顶掉（两拓扑同款）
# ============================================================================
#: 三个映射动作名（真实角色包里有），用例只按 tier 用它们，不关心姿势。
ANIM_AMBIENT = EXPECTED_ACTION[STATE_WORKING]
ANIM_SALIENT = EXPECTED_ACTION[STATE_AWAITING_ANSWER]
ANIM_RESULT = EXPECTED_ACTION[STATE_DONE]


class _PrioritySink(_Sink):
    """收 ``priority`` 的桌宠替身（新接缝形态：``request_link_anim(name, priority)``）。"""

    def request_link_anim(self, name, priority=0):
        self.touched.append("request_link_anim")
        self.calls.append(("anim", name, int(priority)))


class TestPriorityTiers:
    """优先级是**表里的一列**（不是散在各处的字面量），三档语义固定。"""

    def test_three_tiers_with_ordered_values(self):
        assert (PRIORITY_AMBIENT, PRIORITY_RESULT, PRIORITY_SALIENT) == (0, 1, 2)

    @pytest.mark.parametrize("state", MIRROR_STATES)
    def test_every_state_declares_one_of_the_tiers(self, state):
        assert action_for(state).priority in (
            PRIORITY_AMBIENT, PRIORITY_RESULT, PRIORITY_SALIENT)

    def test_ambient_result_salient_are_assigned_as_specified(self):
        assert action_for(STATE_WORKING).priority == PRIORITY_AMBIENT
        assert action_for(STATE_DONE).priority == PRIORITY_RESULT
        for state in (STATE_AWAITING_ANSWER, STATE_AWAITING_PLAN, STATE_FAILED):
            assert action_for(state).priority == PRIORITY_SALIENT, (
                f"{state} 是「要你看一眼」的显著态，不许排到完成之下")

    def test_stopped_does_not_claim_a_salient_tier(self):
        """``stopped`` 是撤场（回待机），不该按"等你处理"抢坑位。"""
        assert action_for(STATE_STOPPED).priority == PRIORITY_AMBIENT

    @pytest.mark.parametrize("state", [s for s in MIRROR_STATES
                                       if action_for(s).kind == KIND_ANIM])
    def test_resolved_name_reverse_lookup_keeps_the_tier(self, state):
        """真实素材名（精确命中）反查回来必须是同一档。"""
        assert priority_for_name(EXPECTED_ACTION[state]) == action_for(state).priority

    def test_keyword_fallback_names_keep_the_tier(self):
        """换角色包（名字不统一、靠关键词回退解析）时档位不许掉。"""
        assert priority_for_name("忙碌键盘敲击") == PRIORITY_AMBIENT
        assert priority_for_name("开心庆祝") == PRIORITY_RESULT
        assert priority_for_name("原地张望等主人") == PRIORITY_SALIENT
        assert priority_for_name("思考中") == PRIORITY_SALIENT

    def test_unknown_name_falls_back_to_ambient(self):
        """认不出来的名字按最低档（宁可被顶掉，也不许伪造显著态）。"""
        assert priority_for_name("毫不相干的动作") == PRIORITY_AMBIENT
        assert priority_for_name("") == PRIORITY_AMBIENT
        assert priority_for_name(None) == PRIORITY_AMBIENT


class TestDeliveryCarriesPriority:
    """投递时优先级**真的到了接缝上**（不是只在表里躺着）。"""

    def test_priority_reaches_the_seam(self):
        sink = _PrioritySink()
        pub = AssistantMirrorPublisher(DirectPort(sink), clock=lambda: 1000.0)
        assert pub.publish(STATE_AWAITING_ANSWER) is True
        assert sink.calls == [("anim", ANIM_SALIENT, PRIORITY_SALIENT)]

    def test_queued_link_path_carries_it_too(self, qt_app):
        """Qt 排队通路的载荷只有 ``(kind, name)``：优先级必须在投递时刻仍能到位。"""
        sink = _PrioritySink()
        link = AssistantMirrorLink(sink, clock=lambda: 1000.0)
        assert link.publish(STATE_DONE) is True
        qt_app.processEvents()
        assert sink.calls == [("anim", ANIM_RESULT, PRIORITY_RESULT)]

    def test_keyword_fallback_delivery_carries_the_tier(self):
        """语义回退解析出来的名字，投递时档位一样要对（换角色包的常见路径）。"""
        sink = _PrioritySink(acts=["忙碌键盘敲击", "开心庆祝", "思考中"])
        pub = AssistantMirrorPublisher(DirectPort(sink), clock=lambda: 1000.0)
        assert pub.publish(STATE_DONE) is True
        assert sink.calls == [("anim", "开心庆祝", PRIORITY_RESULT)]

    def test_two_arg_seam_is_still_delivered(self):
        """单进程多窗的扇出代理只收一个参数（``multi_window_shared.py``）：

        接缝形态按**类**探一次签名，投递照常落地；不靠"每次抛 TypeError 再兜住"
        （那会把正常与降级混在同一条路径上，且每次发布白付一次异常构造）。
        """
        sink = _Sink()
        pub = AssistantMirrorPublisher(DirectPort(sink), clock=lambda: 1000.0)
        assert pub.publish(STATE_DONE) is True
        assert sink.calls == [("anim", ANIM_RESULT)]
        assert pub.stats()["delivered"] == 1
        assert pub.stats()["reasons"][REASON_DELIVERY_FAILED] == 0

    def test_seam_shape_is_probed_once_per_sink_type(self, monkeypatch):
        """探一次就够：后续每次投递不再问签名（否则每次发布都付一次 inspect）。"""
        class FreshSink(_PrioritySink):   # 本用例独有的类型 → 缓存必冷
            pass

        probes: list[str] = []
        real = assistant_mirror._seam_accepts_priority  # noqa: SLF001 - 白盒探针计数
        monkeypatch.setattr(
            assistant_mirror, "_seam_accepts_priority",
            lambda sink: probes.append(type(sink).__name__) or real(sink))
        now = [0.0]
        sink = FreshSink()
        pub = AssistantMirrorPublisher(DirectPort(sink), clock=lambda: now[0])
        for i in range(5):
            now[0] = float(i * 10)
            state = STATE_DONE if i % 2 else STATE_FAILED
            assert pub.publish(state) is True
        assert len(sink.calls) == 5
        assert probes == ["FreshSink"], f"接了 {len(probes)} 次探针（应恰好一次）"


# ---------------------------------------------------------------- overlay 拓扑
def _make_overlay_shell(tmp_path):
    """真实 ``OverlayShell``（真 PetSprite + 假素材库），offscreen。

    「一次性动作是否在播」的判据住在 sprite 行为控制器里（``sprite_behavior`` 不在
    本批范围），所以用例把它换成一条状态位——被测对象是「待播坑位 + 优先级」。
    """
    import tests.test_overlay_window_capabilities as cap
    import tests.test_sprite_menu_facade as fac
    from pet.overlay_shell import OverlayShell
    from pet.pet_sprite import PetSprite

    app = QApplication.instance() or QApplication([])
    config = cap.CapConfig(tmp_path)
    instance = cap.CapInstance(config)
    screen = cap.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040))
    shell = OverlayShell(
        app, instance, screen=screen,
        sprite_factory=lambda lib, pos, scale: PetSprite(lib, pos=pos, scale=scale))
    lib = fac.RichLibrary()
    shell.lib = lib
    shell.sprite.library = lib
    shell.overlay.click_feedback = None
    return shell


def _close_overlay(shell) -> None:
    shell._self_talk_timer.stop()
    shell._delete_runtime_marker()


class _OverlaySeam:
    """一条真壳 + 两个替身面：忙碌位（行为控制器）与「实际播了什么」。"""

    def __init__(self, tmp_path) -> None:
        self.shell = _make_overlay_shell(tmp_path)
        self.busy = [False]
        self.played: list[str] = []
        self.shell._link_anim_busy = lambda: self.busy[0]
        self.shell.switch_clip = lambda name, link_request=False: (
            self.played.append(str(name)) or True)

    def close(self) -> None:
        _close_overlay(self.shell)


class TestSeamPriorityOverlayTopology:
    def test_ambient_playing_does_not_eat_the_salient_request(self, tmp_path):
        """红线 1：``working``(0) 在播时发 ``awaiting_answer``(2) → 不被丢弃。"""
        seam = _OverlaySeam(tmp_path)
        try:
            seam.shell.request_link_anim(ANIM_AMBIENT, PRIORITY_AMBIENT)
            assert seam.played == [ANIM_AMBIENT], "环境态没立即开播"

            seam.busy[0] = True          # 那一段还在播（真角色包每段 10.04 s）
            seam.shell.request_link_anim(ANIM_SALIENT, PRIORITY_SALIENT)
            assert seam.shell._pending_link_anim == ANIM_SALIENT, "显著态被丢弃了"

            seam.shell._play_pending_link_anim()   # 前一段播完（驱动器 tick 的落点）
            assert seam.played[-1] == ANIM_SALIENT, "显著态排到队却没播"
        finally:
            seam.close()

    def test_result_request_is_dropped_while_a_salient_one_waits(self, tmp_path):
        """红线 2：``done``(1) 在 ``awaiting_answer``(2) 待播时 → 被丢弃。"""
        seam = _OverlaySeam(tmp_path)
        try:
            seam.busy[0] = True
            seam.shell.request_link_anim(ANIM_SALIENT, PRIORITY_SALIENT)
            seam.shell.request_link_anim(ANIM_RESULT, PRIORITY_RESULT)
            assert seam.shell._pending_link_anim == ANIM_SALIENT, "排队中的显著态被顶掉了"

            seam.busy[0] = False
            seam.shell._play_pending_link_anim()
            assert seam.played == [ANIM_SALIENT]
        finally:
            seam.close()

    def test_equal_or_higher_tier_still_overwrites(self, tmp_path):
        """不许把"优先级"做成"先来先得"：同档/更高档照旧最新覆盖旧的。"""
        seam = _OverlaySeam(tmp_path)
        try:
            seam.busy[0] = True
            seam.shell.request_link_anim(ANIM_RESULT, PRIORITY_RESULT)
            seam.shell.request_link_anim(ANIM_SALIENT, PRIORITY_SALIENT)
            assert seam.shell._pending_link_anim == ANIM_SALIENT
            seam.shell.request_link_anim(ANIM_AMBIENT, PRIORITY_SALIENT)   # 同档
            assert seam.shell._pending_link_anim == ANIM_AMBIENT
        finally:
            seam.close()

    def test_default_priority_keeps_the_old_overwrite_semantics(self, tmp_path):
        """既有调用方（不带 ``priority``）语义逐字节等价：最新覆盖旧的。"""
        seam = _OverlaySeam(tmp_path)
        try:
            seam.busy[0] = True
            seam.shell.request_link_anim(ANIM_SALIENT)
            seam.shell.request_link_anim(ANIM_RESULT)
            assert seam.shell._pending_link_anim == ANIM_RESULT
            seam.busy[0] = False
            seam.shell.request_link_idle()
            assert seam.shell._pending_link_anim is None
            assert seam.shell._pending_link_priority == PRIORITY_AMBIENT
        finally:
            seam.close()


# ---------------------------------------------------------------- legacy 拓扑
def _make_pet_window(tmp_path):
    """真实 ``PetWindow`` + 真实角色包（shenshen），offscreen。"""
    from pet.config import Config
    from pet.library import MovieLibrary
    from pet.window import PetWindow

    QApplication.instance() or QApplication([])
    return PetWindow(MovieLibrary(character_id="shenshen"), Config(base=tmp_path))


class TestSeamPriorityLegacyTopology:
    def test_ambient_playing_does_not_eat_the_salient_request(self, tmp_path):
        """红线 1（legacy 同款）：忙碌判据是**真的** ``_is_one_shot_playing()``。"""
        win = _make_pet_window(tmp_path)
        try:
            assert len(win.acts) >= 3, f"角色包动作太少，用例无法分层：{win.acts}"
            ambient, salient = win.acts[0], win.acts[1]

            win.request_link_anim(ambient, PRIORITY_AMBIENT)
            assert win.anim == ambient
            assert win._is_one_shot_playing() is True

            win.request_link_anim(salient, PRIORITY_SALIENT)
            assert win._pending_link_anim == salient, "显著态被丢弃了"

            win._on_anim_ended(ambient)
            assert win.anim == salient, "显著态排到队却没播"
        finally:
            win.close()
            win.deleteLater()

    def test_result_request_is_dropped_while_a_salient_one_waits(self, tmp_path):
        """红线 2（legacy 同款）。"""
        win = _make_pet_window(tmp_path)
        try:
            assert len(win.acts) >= 3, f"角色包动作太少，用例无法分层：{win.acts}"
            playing, salient, done = win.acts[0], win.acts[1], win.acts[2]

            win._switch(playing)
            assert win._is_one_shot_playing() is True
            win.request_link_anim(salient, PRIORITY_SALIENT)
            win.request_link_anim(done, PRIORITY_RESULT)
            assert win._pending_link_anim == salient, "排队中的显著态被顶掉了"

            win._on_anim_ended(playing)
            assert win.anim == salient
        finally:
            win.close()
            win.deleteLater()

    def test_default_priority_keeps_the_old_overwrite_semantics(self, tmp_path):
        """既有调用方（``agent_link`` / 余额档位）不带 ``priority`` ⇒ 语义不变。"""
        win = _make_pet_window(tmp_path)
        try:
            assert len(win.acts) >= 2
            win._switch(win.acts[0])
            assert win._is_one_shot_playing() is True
            win.request_link_anim("吃Token")
            win.request_link_anim(win.acts[1])
            assert win._pending_link_anim == win.acts[1]
            win.request_link_idle()
            assert win._pending_link_anim is None
            assert win._pending_link_priority == PRIORITY_AMBIENT
        finally:
            win.close()
            win.deleteLater()
