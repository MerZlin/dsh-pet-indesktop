# -*- coding: utf-8 -*-
"""ST-2 回归：审批/问题锁存超时只收口**到期写者那一条**常驻卡。

验收条目：``.scratch/harness-audit-fix-20261127-171434/dsh-cross-screen-acceptance.md``
ST-2（latch timeout 与 sticky 同步 / 必须）。修复前的缺口：
``DshStateConverger.tick()`` 超时只把聚合态改回 working、产出一条普通状态边沿，
**超时的那条交互身份没有离开收敛器**；``AgentLinkManager`` 清 pending 卡片的现有
路径只有 resolved / idle / lifecycle / 死写者 / offline，于是 A 的超时与 A 的气泡
之间没有接线（卡片要等下一次 idle 或整体离线才消失）。

本文件钉住的链路（全部走生产路径，不新增第二个读方）::

    DshStateConverger.tick()（fake clock）
      → ("latch_expired", kind, sessionId, identities)
      → DshMonitor._emit_converged
      → DshMonitor.dsh_latch_expired
      → AgentLinkManager._on_dsh_latch_expired
      → 既有 _resolve_matching_interaction（来源 + 会话 + 身份同字段同值）→ 关闭

三条硬口径：

1. **只收口到期那一条**：另一个写者（writer B）的 pending 身份、owner 集合、
   alert 与 sticky 状态原样保留；之后 B 自己的 resolved 只关 B；
2. **不 dismiss_all**：收口走 ``resolve_alert``（按 alert_id 精确），不走
   ``clear_alerts`` / ``hide_bubble`` 那种整片清理；
3. **断线/重启同规则**：写者退役（新插件 boot 身份 = 新写者）也只撤归属它的卡片。
"""
from __future__ import annotations

import json

from PySide6.QtWidgets import QApplication

from pet import agent_link, harness_launcher
from pet.agent_link import AgentLinkManager
from pet.agent_link.dsh_state import (
    APPROVAL_LATCH_TIMEOUT_S,
    DshState,
    DshStateConverger,
)
from pet.config import Config

#: cordis/request-run 是当前桥的权威审批请求（``requiresApproval`` 严格 True）。
_APPROVAL_PAYLOAD = {"requiresApproval": True, "name": "构建插件", "purpose": "执行打包"}

_QUESTIONS = [{"id": "q1", "question": "选哪个方案？",
               "options": [{"label": "A"}, {"label": "B"}], "multiSelect": False}]


def _qapp():
    return QApplication.instance() or QApplication([])


class _StickyWin:
    """提醒队列窗口桩：审批/问题链路用到的四个方法 + 可断言的账本。

    ``show_alert`` 记 alert_id（sticky 常驻卡的身份），``resolve_alert`` 记精确
    收口，``hide_bubble`` 记整片清理（``dismiss_all_interactions`` 的落点）。
    """

    def __init__(self):
        self.bubbles: list[str] = []
        self.alerts: dict[str, dict] = {}
        self.resolved: list[str] = []
        self.hidden_calls = 0
        self._alert_current: str | None = None
        self._alert_queue: list[str] = []
        self._sticky_bubble_active = False
        self._bubble_busy_until = 0.0

    def isVisible(self):
        return True

    def show_bubble(self, text, duration_ms=3200, **_kw):
        self.bubbles.append(str(text))

    def show_alert(self, text, *, alert_id="", sticky=True, duration_ms=0, **_kw):
        self.alerts[str(alert_id)] = {"text": str(text), "sticky": bool(sticky)}
        self._alert_queue.append(str(alert_id))
        if self._alert_current is None:
            self._alert_current = self._alert_queue.pop(0)
            self._sticky_bubble_active = True

    def resolve_alert(self, alert_id):
        self.resolved.append(str(alert_id))
        self.alerts.pop(str(alert_id), None)
        if self._alert_current == str(alert_id):
            self._alert_current = self._alert_queue.pop(0) if self._alert_queue else None
            self._sticky_bubble_active = self._alert_current is not None
        elif str(alert_id) in self._alert_queue:
            self._alert_queue.remove(str(alert_id))

    def hide_bubble(self):
        self.hidden_calls += 1
        self._sticky_bubble_active = False
        self._alert_current = None


def _make_live_manager(tmp_path, monkeypatch, clock):
    """真 manager + 真 DshMonitor（worker 不启动，手动驱动 ``_poll``）。

    ``_running`` 置真 + 收敛信号代次 0 对齐：手动 emit 的测试必须站在"监视器真的
    在跑"这条生产路径上，否则测的是一条产品上不存在的路径。收敛器换 fake clock
    （ST-2 指定的注入点），探活的两条 OS 判据钉死，避免依赖本机是否开着 DSH。
    """
    _qapp()
    monkeypatch.setattr(harness_launcher, "is_running", lambda port: True)
    monkeypatch.setattr(harness_launcher, "desktop_process_running", lambda: False)
    cfg = Config(base=tmp_path / "cfg")
    win = _StickyWin()
    mgr = AgentLinkManager(win, cfg, min_interval=0.0, clock=lambda: clock[0])
    mon = mgr.monitors["dsh"]
    mon._running = True
    mon._converger = DshStateConverger(clock=lambda: clock[0])
    bridge_dir = mon.events_dir
    bridge_dir.mkdir(parents=True, exist_ok=True)
    mon._tailer._initial_backfill_done = True   # 跳过回填，立即读已写入内容
    return mgr, mon, bridge_dir, win


def _write(bridge_dir, *records):
    with (bridge_dir / "dsh.jsonl").open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _approval_record(writer: str, request_id: str, session: str) -> dict:
    return {
        "event": "cordis/request-run", "inst": writer,
        "requestId": request_id, "agentId": session, "sessionId": session,
        "payload": dict(_APPROVAL_PAYLOAD),
    }


def _approval_resolved(writer: str, request_id: str, session: str) -> dict:
    return {
        "event": "cordis/request-run-resolved", "inst": writer,
        "requestId": request_id, "agentId": session, "sessionId": session,
    }


def _question_record(writer: str, call_id: str, session: str) -> dict:
    return {
        "event": "question/requested", "inst": writer,
        "callId": call_id, "sessionId": session, "questions": list(_QUESTIONS),
    }


def _iid_for(mgr, field: str, value: str) -> tuple[str, dict]:
    """按身份字段取 ``(interaction_id, item)``；取不到直接失败（供单条断言）。"""
    hits = [(iid, item) for iid, item in mgr.pending_interactions_for("dsh").items()
            if str(item.get(field) or "") == value]
    assert len(hits) == 1, f"期望恰好一条 {field}={value} 的 pending，实际 {len(hits)} 条"
    return hits[0]


# --------------------------------------------------------------------------- 1
def test_converger_timeout_names_the_expired_interaction():
    """``tick()`` 超时必须产出**带身份**的到期事实，而不是一条普通 working 边沿。"""
    clock = [1000.0]
    conv = DshStateConverger(clock=lambda: clock[0])
    conv.set_online(True)
    conv.handle_record(_approval_record("bootA", "r-A", "s-A"), owner="inst:bootA")
    assert conv.current_state is DshState.WAITING_APPROVAL

    clock[0] += APPROVAL_LATCH_TIMEOUT_S - 1
    assert [item for item in conv.tick() if item[0] == "latch_expired"] == [], \
        "未到超时点不得收口任何一条交互"

    clock[0] += 2.0
    out = conv.tick()
    facts = [item for item in out if item[0] == "latch_expired"]
    assert facts == [(
        "latch_expired", "cordis", "s-A",
        {"request_id": "r-A", "rpc_id": "", "approval_id": "", "call_id": ""},
    )], f"到期事实必须点名到期的交互身份（kind + 会话 + 精确 ID），实际 {facts}"
    assert conv.current_state is DshState.WORKING


def test_other_writer_latch_survives_the_first_writers_timeout():
    """两个写者各自锁存：A 到期只解除 A，B 仍等待（聚合态不回 working）。"""
    clock = [1000.0]
    conv = DshStateConverger(clock=lambda: clock[0])
    conv.set_online(True)
    conv.handle_record(_approval_record("bootA", "r-A", "s-A"), owner="inst:bootA")
    clock[0] += 60.0
    conv.handle_record(_approval_record("bootB", "r-B", "s-B"), owner="inst:bootB")

    clock[0] = 1000.0 + APPROVAL_LATCH_TIMEOUT_S + 1.0     # A 到期，B 还剩 ~59s
    facts = [item for item in conv.tick() if item[0] == "latch_expired"]
    assert [fact[3]["request_id"] for fact in facts] == ["r-A"], \
        f"A 到期时只能点名 A 的请求，实际 {facts}"
    assert conv.current_state is DshState.WAITING_APPROVAL, "B 还在等，聚合态不得回 working"

    clock[0] = 1060.0 + APPROVAL_LATCH_TIMEOUT_S + 1.0     # B 也到期
    facts = [item for item in conv.tick() if item[0] == "latch_expired"]
    assert [fact[3]["request_id"] for fact in facts] == ["r-B"]
    assert conv.current_state is DshState.WORKING


# --------------------------------------------------------------------------- 2
def test_approval_latch_timeout_closes_only_the_expired_writer_card(tmp_path, monkeypatch):
    """ST-2 主用例：A 的审批超时精确收口 A 的卡，B 的待审批原样保留。"""
    clock = [1000.0]
    mgr, mon, bridge_dir, win = _make_live_manager(tmp_path, monkeypatch, clock)
    done_path = tmp_path / "done.wav"
    done_path.write_bytes(b"RIFF")
    mgr.cfg.data["agent_link"].update({
        "sound_enabled": True,
        "sound_done_path": str(done_path),
        "sound_cooldown_seconds": 0.0,
    })
    sounds: list[str] = []
    monkeypatch.setattr(agent_link, "play_sound",
                        lambda path, volume=0.65: sounds.append(str(path)))
    try:
        # writer A 的审批（t=1000），一分钟后 writer B 的另一条审批（t=1060）
        _write(bridge_dir, _approval_record("bootA", "r-A", "s-A"))
        mon._poll()
        clock[0] += 60.0
        _write(bridge_dir, _approval_record("bootB", "r-B", "s-B"))
        mon._poll()

        iid_a, item_a = _iid_for(mgr, "request_id", "r-A")
        iid_b, item_b = _iid_for(mgr, "request_id", "r-B")
        alert_a, alert_b = item_a["alert_id"], item_b["alert_id"]
        assert set(win.alerts) == {alert_a, alert_b}, "两条审批都必须挂上常驻卡"
        assert win._sticky_bubble_active is True
        assert mon._converger.current_state is DshState.WAITING_APPROVAL
        assert item_b["owners"] == {"inst:bootB"}

        # 期限前：谁都不许提前收口（A 差 1 秒到期）
        clock[0] = 1000.0 + APPROVAL_LATCH_TIMEOUT_S - 1.0
        mon._poll()
        assert set(win.alerts) == {alert_a, alert_b}, "未到超时点不得撤任何一条常驻卡"
        assert mgr.pending_interactions_for("dsh").keys() == {iid_a, iid_b}
        assert mon._converger.current_state is DshState.WAITING_APPROVAL
        sounds_before = len(sounds)

        # 越过 A 的期限：只收口 A；B 仍在等（聚合态仍是 waiting_approval）
        clock[0] = 1000.0 + APPROVAL_LATCH_TIMEOUT_S + 1.0
        mon._poll()
        pending = mgr.pending_interactions_for("dsh")
        assert iid_a not in pending, "A 的审批锁存到期后，A 的常驻卡必须收口"
        assert iid_b in pending, "B 的待审批不得被 A 的超时连坐"
        surviving = pending[iid_b]
        assert surviving["owners"] == {"inst:bootB"}, "B 的写者归属必须原样保留"
        assert surviving["alert_id"] == alert_b
        assert alert_b in win.alerts, "B 的常驻卡必须还挂着"
        assert win.resolved == [alert_a], \
            f"只允许按 alert_id 精确收口 A 的那条，实际 {win.resolved}"
        assert win.hidden_calls == 0, "不得走 dismiss_all（hide_bubble/clear_alerts）整片清理"
        assert win._sticky_bubble_active is True, "B 还在等，桌宠的常驻卡必须仍是 B 的"
        assert mon._converger.current_state is DshState.WAITING_APPROVAL
        # 写者分片层面：A 的锁存已解除、B 的锁存仍在（ST-2「A 对应状态解除」）
        scopes = mon._converger._scopes
        assert scopes["inst:bootA"].pending_approval is False, "A 的审批锁存必须已解除"
        assert scopes["inst:bootB"].pending_approval is True, "B 的审批锁存必须还在"
        # 无误报完成：没有 done 音效、没有完成口径的确认
        assert [s for s in sounds[sounds_before:] if s == str(done_path)] == []
        assert mgr._done_cause.get("dsh") is None
        assert not any("完成" in b or "干完活" in b for b in win.bubbles), win.bubbles

        # B 自己的 resolved 只关 B
        clock[0] += 5.0
        _write(bridge_dir, _approval_resolved("bootB", "r-B", "s-B"))
        mon._poll()
        assert mgr.pending_interactions_for("dsh") == {}
        assert win.alerts == {}
        assert win.resolved == [alert_a, alert_b]
        assert win._sticky_bubble_active is False

        # 到期之后**新到**的请求照常走完整生命周期（一次超时不污染后续请求）
        clock[0] += 1.0
        _write(bridge_dir, _approval_record("bootC", "r-C", "s-C"))
        mon._poll()
        _, item_c = _iid_for(mgr, "request_id", "r-C")
        assert item_c["alert_id"] in win.alerts, "超时之后的新请求必须照常挂常驻卡"
        assert mon._converger.current_state is DshState.WAITING_APPROVAL
    finally:
        mgr.shutdown()


# --------------------------------------------------------------------------- 3
def test_question_latch_timeout_closes_only_the_expired_question(tmp_path, monkeypatch):
    """问题锁存同一规则：到期收口自己那条 question 卡，另一写者的审批不动。"""
    clock = [2000.0]
    mgr, mon, bridge_dir, win = _make_live_manager(tmp_path, monkeypatch, clock)
    try:
        _write(bridge_dir, _question_record("bootA", "call-A", "s-A"))
        mon._poll()
        clock[0] += 30.0
        _write(bridge_dir, _approval_record("bootB", "r-B", "s-B"))
        mon._poll()

        iid_q, item_q = _iid_for(mgr, "call_id", "call-A")
        iid_ap, item_ap = _iid_for(mgr, "request_id", "r-B")
        alert_q, alert_ap = item_q["alert_id"], item_ap["alert_id"]

        clock[0] = 2000.0 + APPROVAL_LATCH_TIMEOUT_S + 1.0
        mon._poll()
        pending = mgr.pending_interactions_for("dsh")
        assert iid_q not in pending, "问题锁存到期后，问题卡必须收口"
        assert iid_ap in pending, "另一写者的审批不得被问题超时连坐"
        assert win.resolved == [alert_q]
        assert alert_ap in win.alerts
        assert win.hidden_calls == 0
        assert mon._converger.current_state is DshState.WAITING_APPROVAL
    finally:
        mgr.shutdown()


# --------------------------------------------------------------------------- 4
def test_writer_retirement_after_a_restart_keeps_the_other_writers_card(tmp_path, monkeypatch):
    """断线/重启同规则：写者退役（新 boot 身份 = 新写者）只撤归属它的卡片。"""
    clock = [3000.0]
    mgr, mon, bridge_dir, win = _make_live_manager(tmp_path, monkeypatch, clock)
    try:
        _write(bridge_dir, _approval_record("bootA", "r-A", "s-A"),
               _approval_record("bootB", "r-B", "s-B"))
        mon._poll()
        iid_a, item_a = _iid_for(mgr, "request_id", "r-A")
        iid_b, item_b = _iid_for(mgr, "request_id", "r-B")

        mon._retire_owner("inst:bootA", reason="桥文件写者已确认死亡")

        pending = mgr.pending_interactions_for("dsh")
        assert iid_a not in pending, "退役写者的常驻卡必须收口"
        assert iid_b in pending, "另一个写者还在等，它的卡不得被连坐"
        assert win.resolved == [item_a["alert_id"]]
        assert item_b["alert_id"] in win.alerts
        assert win.hidden_calls == 0, "写者退役不是整体离线：不得整片清理"
    finally:
        mgr.shutdown()
