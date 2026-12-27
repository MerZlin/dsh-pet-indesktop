# -*- coding: utf-8 -*-
"""发送准备的**等待口径**：等谁、多久算卡住、到点说什么（2026-12-12）。

**缺陷原状**（全量门实测，负载下成片）：28 条目标相关用例报
``这一句没有发出去：附件准备超时（输入与附件都还在）``，并让"模型自建目标后的第一次
自动续作"整批失败。三件事叠在一起：

1. **通用工作排进了附件那条等待**。`panel._prepare_attachments(..., operation=...)` 被
   `harness_lane` 借去跑"装配上下文 / 附件入工作区 / 记账 / 清理 / 重试"——于是**纯文本
   回合**也要先在"附件准备"里等一轮；
2. **等待认的是信号，不是完成事件**。跳板的 `finished` 是同线程 `emit`，Qt 不为它唤醒
   事件循环；而这层等待经常在排空点自己的事件处理里起来（自动续作正是）。那条排队调用
   一直躺着，实测确定性坐满 30 秒才被下一次跨线程投递顺带唤醒；
3. **墙钟是整段累计的**，而且到点把整句话吞掉；`goal_autocontinue` 又把这条失败当成永久
   停因写进 `_stop_reasons`，那条目标从此再也不会自动续作。

本文件钉住修好之后的五条口径。①②③在把缺陷放回去时都是红的。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from pet import prepare_wait
from pet.assistant import goal_autocontinue as autocontinue_mod
from pet.assistant import panel as panel_mod
from tests.test_assistant_goal_autocontinue import (  # noqa: F401 - scenario 是 fixture
    _answer, _goal, _model_goal, _pump, _read, _send, scenario)
from tests.test_assistant_panel import _panel, _pump_deferred

#: "附件准备人为延迟"的时长：够长到任何"顺手等一轮"都会露出来。
SLOW_PREPARE = 40.0


def _sleep_in_worker(seconds: float):
    """把附件取材换成"彻底不动"，返回被调用的次数（没被调用 = 纯文本根本没碰附件）。"""
    calls: list = []

    def slow(paths, *, on_progress=None):
        calls.append(tuple(paths))
        time.sleep(seconds)
        return panel_mod.AttachmentSendPayload()

    return slow, calls


# ------------------------------------------------------------------ ① 纯文本
def test_only_attachment_work_borrows_the_attachment_waiter():
    """结构闸：**附件取材以外的东西**一个都不许再借这条等待。

    这就是缺陷 1 的直接形状——`harness_lane` 曾经有七处
    `panel._prepare_attachments((), operation=...)`，把"装配/入工作区/记账/清理/重试"
    全塞进了"附件准备"。通用工作现在走 `_run_on_worker`（不设任何墙钟）。
    """
    lane = Path(panel_mod.__file__).with_name("harness_lane.py").read_text(encoding="utf-8")
    assert "_prepare_attachments(" not in lane, (
        "harness_lane 又在借附件那条等待了：通用工作请走 panel._run_on_worker")
    assert lane.count("_run_on_worker(") >= 7, "通用工作的接线点少了"


def test_a_pure_text_send_is_not_touched_by_attachment_work(tmp_path, monkeypatch):
    """纯文本发送：附件取材被拖到 40 秒也与它无关——照常发出去。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        slow, calls = _sleep_in_worker(SLOW_PREPARE)
        monkeypatch.setattr(panel_mod, "prepare_send_payload", slow)
        panel._on_heavy_ready()

        panel.set_input_text("纯文本一句话")
        started = time.perf_counter()
        panel.send_message()
        elapsed = time.perf_counter() - started

        assert elapsed < 5.0, f"纯文本发送在附件等待里坐了 {elapsed:.1f} 秒"
        assert service.sent, "纯文本必须照常派发"
        assert calls == [], f"纯文本发送碰了附件取材：{calls}"
        assert panel.preparing_attachments() is False
        assert "附件" not in panel.state_text(), panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ ② 卡住才报，且可重试
def test_a_stalled_attachment_prepare_says_how_to_retry(tmp_path, monkeypatch):
    """**毫无进展**到点：不静默吞——原因说清卡在哪与怎么再来一次，输入与附件都还在。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "大文件.txt"
        document.write_text("盛一峰", encoding="utf-8")
        slow, _calls = _sleep_in_worker(2.0)
        monkeypatch.setattr(panel_mod, "prepare_send_payload", slow)
        monkeypatch.setattr(prepare_wait, "stall_window", lambda: 0.15)

        started = time.perf_counter()
        outcome = panel._prepare_attachments([document])
        elapsed = time.perf_counter() - started

        assert elapsed < 1.5, f"空闲阈值没生效：等了 {elapsed:.2f} 秒"
        assert outcome.payload is None, "到点不许把半份结果当成品交出去"
        assert outcome.kind == panel_mod.STATE_FAILED
        assert outcome.retryable is True, "卡住必须是可重试的，不能被判成永久失败"
        assert "没有任何进展" in outcome.reason, outcome.reason
        assert "重试" in outcome.reason, outcome.reason
        assert panel.preparing_attachments() is False, "等待必须收尾，不留一个永久在跑的活"

        panel._report_prepare_abort(outcome)
        line = panel.state_text()
        assert "这一句没有发出去" in line and "重试" in line, line
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_progress_keeps_renewing_the_stall_window(tmp_path, monkeypatch):
    """**还在动就不算迟到**：总耗时超过阈值很多倍，但每一步都在报进展 → 照常成功。

    这一条是"不要裸墙钟"的判据：整段累计口径在这里必然红（1.2 s > 0.8 s）。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "多段.txt"
        document.write_text("盛一峰", encoding="utf-8")

        def moving(paths, *, on_progress=None):
            for _ in range(6):
                time.sleep(0.2)           # 单步 200 ms（含满载 CI 余量），远小于 800 ms 窗口
                if on_progress is not None:
                    on_progress()
            return panel_mod.AttachmentSendPayload(prompt="读完了")

        monkeypatch.setattr(panel_mod, "prepare_send_payload", moving)
        monkeypatch.setattr(prepare_wait, "stall_window", lambda: 0.8)

        started = time.perf_counter()
        outcome = panel._prepare_attachments([document])
        elapsed = time.perf_counter() - started

        assert outcome.payload is not None, (
            f"还在推进却被砍了（{elapsed:.2f}s，阈值 0.8s）：{outcome.reason}")
        assert outcome.payload.prompt == "读完了"
        assert elapsed > 0.8, "这一段本来就该比阈值长，否则这条用例不证明任何事"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ ③ 目标不判死
def test_an_attachment_timeout_does_not_stop_a_goal_for_good(
        scenario,  # noqa: F811 - 参数名就是 fixture 名（pytest 按名字解析）
        monkeypatch):
    """续作发不出去（附件超时那一条）：原因如实，但**不是**永久停因，下一次还能续。"""
    panel, lane, _ = scenario([_model_goal("开始"), _answer("已记下目标"),
                               _answer("已完成这一轮。"), _answer("已完成续作。")],
                              assistant_harness_approval="allow")
    original = type(lane).send_text
    refused = {"count": 0}

    def flaky(self, text, **kwargs):
        # 自动续作的前两次尝试都在本地发不出去——正是"附件准备超时"那一支的形状
        # （`lane.send_text` 返回 False、`on_goal_rejected` 一次都不调）。
        if kwargs.get("goal_continuation") is not None and refused["count"] < 2:
            refused["count"] += 1
            panel._set_state("这一句没有发出去：附件准备超时（输入与附件都还在）",
                             kind=panel_mod.STATE_FAILED)
            return False
        return original(self, text, **kwargs)

    monkeypatch.setattr(type(lane), "send_text", flaky)
    _send(panel, "开始")
    goal = _goal(lane.assistant().client())
    goal_id = goal["goalId"]
    # 本地暂拒不是停因，也不是忙重试的理由：第一次失败后决定留在等待区，
    # 在下一次真实事件到来前不会自己转圈重试。
    assert _pump(lambda: refused["count"] == 1 and not panel._busy, 40), panel.state_text()
    assert goal_id not in panel.goal_autocontinue._stop_reasons, (
        "一次附件超时被写成了永久停因：这条目标再也不会自动续作")
    assert _pump(lambda: goal_id in panel.goal_autocontinue._deferred
                 or goal_id in panel.goal_autocontinue._overflow
                 or goal_id in panel.goal_autocontinue._refused, 10), (
        "决定既没停也没留在等待区：下一次条件满足时没有人会再试")

    # 一次真实事件（用户回到对话页 / Show 走同一条 reconsider）解闸后再试一次；
    # 第二次仍本地失败同样不判死，继续留在等待区。
    panel.goal_autocontinue.reconsider()
    assert _pump(lambda: refused["count"] == 2 and not panel._busy, 10), panel.state_text()
    assert goal_id not in panel.goal_autocontinue._stop_reasons, (
        "第二次附件超时被写成了永久停因：这条目标再也不会自动续作")
    assert _pump(lambda: goal_id in panel.goal_autocontinue._deferred
                 or goal_id in panel.goal_autocontinue._overflow
                 or goal_id in panel.goal_autocontinue._refused, 10), (
        "决定既没停也没留在等待区：下一次条件满足时没有人会再试")

    # 用户再说一句 → 那一轮收口时把留着的决定重读一次，续作照常发生。
    _send(panel, "接着做")
    assert _pump(lambda: lane.last_view and lane.last_view.body == "已完成续作。"
                 and not panel._busy, 40), (
        panel.state_text(), _read(lane.assistant().client(), goal_id))
    assert refused["count"] == 2, "第三次尝试不该再被拦（那就不再是暂时的了）"


def test_a_local_send_failure_is_reported_as_retryable():
    """`goal_continue.submit` 的拒绝带一条事实：本地没发出去 = 还能再试一次。"""
    from pet.assistant import goal_continue

    reason = goal_continue.Refusal("这一句没有发出去：附件准备超时", retry_after=True)
    assert reason == "这一句没有发出去：附件准备超时", "它仍然是那句话本身"
    assert f"{reason}（输入与附件都还在）" == "这一句没有发出去：附件准备超时（输入与附件都还在）"
    assert reason.retry_after is True
    assert goal_continue.Refusal("引擎拒了这次续作").retry_after is False


# ------------------------------------------------------------------ ④ 正常附件
def test_a_normal_attachment_still_reaches_the_request(tmp_path):
    """正常附件发送不受影响：正文照旧进请求，等待按完成事件收口。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "简历.txt"
        document.write_text("盛一峰 自动化测试", encoding="utf-8")
        started = time.perf_counter()
        outcome = panel._prepare_attachments([document])
        elapsed = time.perf_counter() - started

        assert outcome.payload is not None, outcome.reason
        assert "盛一峰 自动化测试" in outcome.payload.prompt, outcome.payload.prompt
        assert elapsed < 5.0, f"一份小文本等了 {elapsed:.2f} 秒"
        assert panel.preparing_attachments() is False
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 口径本身
def test_the_stall_window_is_one_step_times_the_load_factor():
    """空闲阈值 = **一步**的合法上限 × 负载余量；没有整段上限这种东西。"""
    assert prepare_wait.stall_window() == prepare_wait.STEP_BUDGET * prepare_wait.LOAD_FACTOR
    assert prepare_wait.stall_window() == 24.0
    assert not hasattr(prepare_wait, "attachment_budget"), (
        "整段累计上限不该再存在：一份还在推进的活没有'迟到'可言")


def test_the_worker_never_waits_on_a_wall_clock_alone():
    """完成事件先立、信号后发：同线程 `emit` 唤不醒事件循环，只等信号就会坐到墙钟。"""
    source = Path(panel_mod.__file__).read_text(encoding="utf-8")
    start = source.index("def _start_worker(")
    body = source[start:source.index("def _prepare_context(", start)]
    assert body.index('job["done"].set()') < body.index("post_finished(payload, token)"), (
        "worker 必须先立完成事件、再发那条信号")
    assert "prepare_wait.await_completion(" in body, "等待必须走那条完成事件口径"
    assert autocontinue_mod is not None


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
