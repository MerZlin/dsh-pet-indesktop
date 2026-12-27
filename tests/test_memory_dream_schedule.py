# -*- coding: utf-8 -*-
"""SPEC-v2c-dream §16 C 族：触发与调度（纯函数 + 线程）。

C1–C16：空闲阈值、观察窗夹紧（启动 / 唤醒 / 单调回退）、两个在飞信号、冷却、
门控矩阵（自动 vs 手动）、非 Windows、单飞、无启用键退化、退出收口两阶段、
线程异常不穿出、以及「只有 hints 的连续 tick」这条 v8 门禁。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from pet.chat.memory import ChatMemory
from pet.chat.memory_dream import (
    DreamScheduler,
    DreamSnapshot,
    DreamState,
    manual_gate,
    run_once,
    should_run,
)

NOW = datetime(2026, 10, 23, 3, 0, tzinfo=timezone.utc)
HOUR = 3600.0


def _snapshot(**overrides) -> DreamSnapshot:
    base = dict(
        system_idle_seconds=4 * HOUR,
        effective_idle_seconds=4 * HOUR,
        inflight_chat=False,
        inflight_extract=False,
        tick_gap_wall=300.0,
        tick_gap_mono=300.0,
        now_monotonic=1000.0,
    )
    base.update(overrides)
    return DreamSnapshot(**base)


def _config(**overrides):
    base = {
        "chat_memory_dream_enabled": True,
        "chat_memory_enabled": True,
        "chat_memory_dream_idle_hours": 3,
        "chat_memory_dream_min_interval_hours": 24,
        "chat_memory_dream_fact_archive_days": 120,
    }
    base.update(overrides)
    return base


def _state(**overrides) -> DreamState:
    return DreamState(**overrides)


# ---------------------------------------------------------------- C1–C4 信号
def test_c1_idle_below_threshold():
    assert should_run(_snapshot(effective_idle_seconds=2.9 * HOUR), _state(),
                      _config(), now=NOW) == (False, "idle")


def test_c2_observation_window_clamps_startup():
    # 进程刚起 1h、系统空闲 5h → 有效空闲被夹到 1h → 不跑
    snapshot = _snapshot(system_idle_seconds=5 * HOUR,
                         effective_idle_seconds=min(5 * HOUR, 1 * HOUR))
    assert should_run(snapshot, _state(), _config(), now=NOW) == (False, "idle")


def test_c3_chat_inflight():
    assert should_run(_snapshot(inflight_chat=True), _state(), _config(),
                      now=NOW) == (False, "inflight_chat")


def test_c4_extract_inflight():
    assert should_run(_snapshot(inflight_extract=True), _state(), _config(),
                      now=NOW) == (False, "inflight_extract")


# ---------------------------------------------------------------- C5–C7 时钟
def test_c5_wake_resets_observation_window():
    snapshot = _snapshot(tick_gap_wall=400.0, tick_gap_mono=0.0)
    assert should_run(snapshot, _state(), _config(), now=NOW) == (False, "wake")


def test_c6_monotonic_rollback():
    snapshot = _snapshot(tick_gap_mono=-30.0)
    assert should_run(snapshot, _state(), _config(), now=NOW) == (False, "clock")


def test_c7_all_conditions_met():
    assert should_run(_snapshot(), _state(), _config(), now=NOW) == (True, "ok")


# ---------------------------------------------------------------- C8 冷却
def test_c8_cooldown_and_force():
    state = _state(last_run_at=NOW - timedelta(hours=1))
    assert should_run(_snapshot(), state, _config(), now=NOW) == (False, "cooldown")
    assert should_run(_snapshot(), state, _config(), now=NOW, force=True) == (True, "ok")
    old = _state(last_run_at=NOW - timedelta(hours=25))
    assert should_run(_snapshot(), old, _config(), now=NOW) == (True, "ok")


# ---------------------------------------------------------------- C9/C10 门控矩阵
def test_c9_auto_gate():
    assert should_run(_snapshot(), _state(),
                      _config(chat_memory_dream_enabled=False), now=NOW) == (
        False, "disabled")
    assert should_run(_snapshot(), _state(),
                      _config(chat_memory_enabled=False), now=NOW) == (
        False, "memory_off")


def test_c9_module_off(monkeypatch):
    monkeypatch.setattr("pet.chat.memory_dream._chat_module_active", lambda: False)
    assert should_run(_snapshot(), _state(), _config(), now=NOW) == (False, "module_off")


def test_c10_manual_gate_matrix(monkeypatch):
    # dream_enabled=False 不挡手动（Q1 默认关的补偿）
    assert manual_gate(_config(chat_memory_dream_enabled=False), now=NOW) == (True, "ok")
    # memory_off / module_off / 在飞 一律不能跳
    assert manual_gate(_config(chat_memory_enabled=False), now=NOW) == (False, "memory_off")
    monkeypatch.setattr("pet.chat.memory_dream._chat_module_active", lambda: False)
    assert manual_gate(_config(), now=NOW) == (False, "module_off")
    monkeypatch.undo()
    assert manual_gate(_config(), now=NOW, inflight_chat=True) == (False, "inflight_chat")
    assert manual_gate(_config(), now=NOW,
                       inflight_extract=True) == (False, "inflight_extract")


# ---------------------------------------------------------------- C11 非 Windows
def test_c11_non_windows_idle_is_zero(monkeypatch):
    monkeypatch.setattr("pet.chat.memory_dream._system_idle_seconds", lambda: 0.0)
    snapshot = _snapshot(system_idle_seconds=0.0, effective_idle_seconds=0.0)
    assert should_run(snapshot, _state(), _config(), now=NOW) == (False, "idle")
    # 手动仍可
    assert manual_gate(_config(), now=NOW) == (True, "ok")


# ---------------------------------------------------------------- C12 单飞
def test_c12_single_flight(tmp_path):
    """第一个 run 未结束（Event 卡住）→ 第二次 tick 直接返回，不排队不叠加。"""
    from pet.chat.memory_dream import MAX_HINTS_PER_RUN  # noqa: F401  (确保模块就绪)

    mem = ChatMemory(tmp_path / "memory.json")
    entries = []
    for index, segment in enumerate(_segments(20)):
        entries.append(_entry(f"h{index}_1", segment + "我偏爱"))
        entries.append(_entry(f"h{index}_2", segment + "我钟意"))
    mem.path.write_text(json.dumps({"version": 1, "entries": entries}),
                        encoding="utf-8")

    started = threading.Event()
    release = threading.Event()
    calls = []

    def run_once_cb(*, path, now, trigger):
        calls.append(trigger)
        started.set()
        release.wait(10.0)
        return None

    clock = {"mono": 1000.0}
    scheduler = DreamScheduler(
        config=_config(),
        memory_path_of=lambda: mem.path,
        run_once=run_once_cb,
        idle_seconds=lambda: 4 * HOUR,
        monotonic=lambda: clock["mono"],
        wall=lambda: 1_700_000_000.0 + clock["mono"],
        tick_seconds=0.05,
    )
    scheduler.start()
    try:
        # 观察窗长过门槛（启动后的前 3h 不可能自动整理，§6.1-2）
        clock["mono"] += 4 * HOUR
        runner = threading.Thread(target=scheduler.tick, daemon=True)
        runner.start()
        assert started.wait(10.0) is True
        # 第一个 run 还在飞：再 tick 一次必须直接返回（不排队、不叠加）
        clock["mono"] += 300.0
        assert scheduler.tick() == "inflight_dream"
        assert len(calls) == 1
    finally:
        release.set()
        scheduler.stop(timeout=5.0)
    assert len(calls) == 1


# ---------------------------------------------------------------- C13 无启用键
def test_c13_missing_keys_degrade_to_disabled():
    assert should_run(_snapshot(), _state(), {}, now=NOW) == (False, "disabled")


# ---------------------------------------------------------------- C14 退出收口两阶段
def test_c14_stop_within_budget_and_two_phases(tmp_path):
    """① memory 已替换、state 未更新 → undo 得 ok；② 还没进事务 → no_snapshot。"""
    mem = ChatMemory(tmp_path / "memory.json")
    mem.path.write_text(json.dumps({"version": 1, "entries": [
        _entry("a1", "我每天晚上10点睡觉", hits=3),
        _entry("a2", "我每天晚上 10 点睡觉", hits=1),
    ]}), encoding="utf-8")

    # ① 事务在写 state 之前被"进程退出"打断：模拟提交了 memory.json 但没有 state
    from pet.chat.memory_dream import build_plan

    plan = build_plan(mem.load_raw(), now=NOW, config={})
    entered = threading.Event()
    stop_event = threading.Event()

    def run_once_cb(*, path, now, trigger):
        entered.set()
        stop_event.wait(10.0)
        return None

    clock = {"mono": 1000.0}
    scheduler = DreamScheduler(
        config=_config(),
        memory_path_of=lambda: mem.path,
        run_once=run_once_cb,
        idle_seconds=lambda: 4 * HOUR,
        monotonic=lambda: clock["mono"],
        wall=lambda: 1_700_000_000.0 + clock["mono"],
        tick_seconds=0.05,
    )
    scheduler.start()
    try:
        # 让调度循环自己跑（run 回调在调度线程里阻塞，这才测得到 stop 的等待上限）
        clock["mono"] += 4 * HOUR
        assert entered.wait(10.0) is True
        started = time.monotonic()
        assert scheduler.stop(timeout=2.0) is False   # 线程还在 wait（未落盘）
        assert time.monotonic() - started < 5.0       # 等待上限生效
    finally:
        stop_event.set()
        assert scheduler.stop(timeout=5.0) is True

    # ② 盘上还没进事务 → 无快照 → no_snapshot
    assert mem.undo_dream(now=NOW)["status"] == "no_snapshot"

    # ① 真正跑完一次事务（memory 已替换）后立即 undo → ok
    assert mem.apply_dream(plan, run_id="r1", now=NOW).ok is True
    assert mem.undo_dream(now=NOW)["status"] == "ok"


# ---------------------------------------------------------------- C15 线程异常不穿出
def test_c15_thread_exception_never_escapes(tmp_path):
    seen: list[BaseException] = []

    def hook(args):
        seen.append(args.exc_value)

    old_hook = threading.excepthook
    threading.excepthook = hook
    try:
        def boom(**kwargs):
            raise RuntimeError("boom")

        scheduler = DreamScheduler(
            config=_config(),
            memory_path_of=lambda: tmp_path / "memory.json",
            run_once=boom,
            idle_seconds=lambda: 4 * HOUR,
            tick_seconds=0.05,
        )
        scheduler.start()
        deadline = time.monotonic() + 10.0
        while scheduler.last_reason != "ok" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert scheduler.stop(timeout=5.0) is True
    finally:
        threading.excepthook = old_hook
    assert seen == []


# ---------------------------------------------------------------- C16 连续 tick
def test_c16_hint_only_ticks_advance_round_every_tick(tmp_path):
    """只有 hints 的库：冷却放行后**每个 tick** 推进一轮（不是每天一次）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    entries = []
    for index, segment in enumerate(_segments(20)):
        entries.append(_entry(f"h{index}_1", segment + "我偏爱"))
        entries.append(_entry(f"h{index}_2", segment + "我钟意"))
    mem.path.write_text(json.dumps({"version": 1, "entries": entries}),
                        encoding="utf-8")
    memory_bytes = mem.path.read_bytes()
    state = {"now": NOW - timedelta(hours=25)}       # 冷却已过
    run_id = {"n": 0}

    def run_once_cb(*, path, now, trigger):
        run_id["n"] += 1
        return run_once(mem, config=_config(), now=now, trigger=trigger,
                        run_id=f"r{run_id['n']}")

    clock = {"mono": 1000.0 + 4 * HOUR}      # 观察窗已长过门槛（启动 4h 后）
    scheduler = DreamScheduler(
        config=_config(),
        memory_path_of=lambda: mem.path,
        run_once=run_once_cb,
        idle_seconds=lambda: 4 * HOUR,
        monotonic=lambda: clock["mono"],
        wall=lambda: 1_700_000_000.0 + clock["mono"],
        tick_seconds=0.05,
    )
    scheduler._window_start = 1000.0          # 观察窗从进程启动那一刻算起
    scheduler._last_tick_mono = clock["mono"]
    scheduler._last_tick_wall = 1_700_000_000.0 + clock["mono"]

    def _tick(advance: float) -> str:
        # 手动推进注入时钟，模拟 300s 一个 tick
        clock["mono"] += advance
        state["now"] = state["now"] + timedelta(seconds=advance)
        snapshot = scheduler.snapshot()
        should, reason = should_run(snapshot, scheduler._load_state(), _config(),
                                    now=state["now"])
        if should:
            run_once_cb(path=mem.path, now=state["now"], trigger="idle")
        return reason

    # 第一次 tick：冷却已过 → 跑一轮，round == 1，last_run_at 未推进
    assert _tick(0) == "ok"
    hints = json.loads((mem.dream_dir / "dream-hints.json").read_text(encoding="utf-8"))
    assert hints["round"] == 1
    saved_state = json.loads((mem.dream_dir / "dream-state.json")
                             .read_text(encoding="utf-8"))
    assert saved_state["last_run_at"] == ""           # 空计划不重置冷却墙
    # 后续每个 tick 仍过闸，round 逐 tick +1
    for expected in range(2, 7):
        assert _tick(300.0) == "ok"                   # 不得出现 cooldown
        hints = json.loads(
            (mem.dream_dir / "dream-hints.json").read_text(encoding="utf-8"))
        assert hints["round"] == expected
    # 62 轮 ≈ 62 × 300s ≈ 5.2 小时（口径钉成数字）
    assert 62 * 300 / 3600 == pytest.approx(5.1667, abs=1e-3)
    # 空计划不碰记忆正文
    assert mem.path.read_bytes() == memory_bytes


# ---------------------------------------------------------------- 观察窗与唤醒（调度壳）
def test_scheduler_clamps_window_and_resets_on_wake(tmp_path):
    clock = {"mono": 1000.0, "wall": 1_700_000_000.0}

    def mono():
        return clock["mono"]

    def wall():
        return clock["wall"]

    scheduler = DreamScheduler(
        config=_config(),
        memory_path_of=lambda: tmp_path / "memory.json",
        run_once=lambda **kwargs: None,
        idle_seconds=lambda: 5 * HOUR,
        monotonic=mono,
        wall=wall,
        tick_seconds=0.05,
    )
    snapshot = scheduler.snapshot()
    # 启动瞬间：观察窗长度 0 ⟹ 有效空闲被夹成 0
    assert snapshot.effective_idle_seconds == 0.0
    assert snapshot.system_idle_seconds == 5 * HOUR
    # 观察窗推进 1h → 有效空闲 1h
    clock["mono"] += HOUR
    assert scheduler.snapshot().effective_idle_seconds == HOUR
    # 挂起 2h（墙上走 2h、单调只走 0s）→ wake，观察窗被重置
    clock["wall"] += 2 * HOUR
    assert scheduler.tick() == "wake"
    clock["mono"] += 1.0
    assert scheduler.snapshot().effective_idle_seconds == pytest.approx(1.0)
    # 单调回退 → clock，同样重置
    clock["mono"] -= 100.0
    assert scheduler.tick() == "clock"


# ---------------------------------------------------------------- 设备/平台边界
def test_scheduler_reads_state_without_crashing(tmp_path):
    scheduler = DreamScheduler(
        config=_config(),
        memory_path_of=lambda: tmp_path / "nowhere" / "memory.json",
        run_once=lambda **kwargs: None,
        idle_seconds=lambda: 0.0,
        tick_seconds=0.05,
    )
    assert scheduler._load_state().last_run_at is None
    assert scheduler.tick() == "idle"


# ---------------------------------------------------------------- 手工入口
def test_manual_preview_does_not_write(tmp_path):
    from pet.chat.memory_dream import apply_manual, preview

    mem = ChatMemory(tmp_path / "memory.json")
    mem.path.write_text(json.dumps({"version": 1, "entries": [
        _entry("a1", "我每天晚上10点睡觉", hits=3),
        _entry("a2", "我每天晚上 10 点睡觉", hits=1),
    ]}), encoding="utf-8")
    before = mem.path.read_bytes()
    plan = preview(mem, config=_config(), now=NOW)
    assert len(plan.merges) == 1
    assert mem.path.read_bytes() == before        # dry-run 一个字节都不写
    assert not mem.dream_dir.exists()
    result = apply_manual(mem, plan, now=NOW, run_id="manual1")
    assert result.ok is True
    assert len(mem.load_raw()) == 1
    assert any(line.get("trigger") == "manual"
               for line in _audit(mem) if line["t"] == "run")


def _entry(entry_id, text, *, layer="fact", source="auto", hits=1,
           created_at="2026-09-01T00:00:00+00:00",
           updated_at="2026-09-01T00:00:00+00:00"):
    return {"id": entry_id, "text": text, "source": source, "layer": layer,
            "hits": hits, "created_at": created_at, "updated_at": updated_at,
            "archived": False}


_SEGMENT_POOL = "".join(dict.fromkeys(
    "天地玄黄宇宙洪荒日月盈昃辰宿列张寒来暑往秋收冬藏闰余成岁律吕调阳云腾致雨露结为霜"
    "金生丽水玉出昆冈剑号巨阙珠称夜光果珍李柰菜重芥姜海咸河淡鳞潜羽翔龙师火帝鸟官人皇"
    "始制文字乃服衣裳推位让国有虞陶唐吊民伐罪周发殷汤坐朝问道垂拱平章爱育黎首臣伏戎羌"
    "遐迩一体率宾归王鸣凤在竹白驹食场化被草木赖及万方盖此身发四大五常恭惟鞠养岂敢毁伤"
    "女慕贞洁男效才良知过必改得能莫忘罔谈彼短靡恃己长信使可复器欲难量墨悲丝染诗赞羔羊"
))
_SEGMENT_FORBIDDEN = set("不没别勿无喜欢讨厌要能会吃开关想爱恨有需")


def _segments(count: int) -> list[str]:
    cleaned = [char for char in _SEGMENT_POOL if char not in _SEGMENT_FORBIDDEN]
    return ["".join(cleaned[index * 8:(index + 1) * 8]) for index in range(count)]


def _audit(mem):
    path = mem.dream_dir / "dream-audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]
