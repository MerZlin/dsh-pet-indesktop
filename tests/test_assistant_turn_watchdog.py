"""产品看门狗只负责显式墙钟；没有默认空闲/墙钟上限。

长思考、长工具运行、reasoning 缓冲期间没有 durable event 都是正常形态。Harness
自身负责 stream-idle、loop progress/fingerprint 与预算收口；产品侧只有在调用方
显式给了 `terminal_timeout` 时才设墙钟 deadline，传输/心跳失联则由客户端
`failure` / `next_event` 立即抛出故障。
"""
import re

import pytest

from pet.assistant import turn_watchdog
from pet.assistant.turn_watchdog import TurnWatchdog


class Clock:
    """可推进的单调钟：看门狗只读它，测试不需要 sleep。"""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_no_wall_limit_means_no_deadline_even_after_hours_of_silence():
    clock = Clock()
    watchdog = TurnWatchdog(clock, None)
    assert watchdog.remaining() == (None, "")
    clock.advance(24 * 3600.0)
    assert watchdog.remaining() == (None, "")


def test_rust_child_tool_idle_seconds_do_not_limit_a_silent_product_turn():
    from scripts.build_harness_bundle import GateFailure, resolve_harness_root

    try:
        model = resolve_harness_root(None) / "crates/pet-harness/src/tasks/model.rs"
        source = model.read_text(encoding="utf-8")
    except (GateFailure, OSError) as error:
        pytest.skip(f"无法读取 Harness 子工具空闲阈值：{error}")
    match = re.search(
        r"^\s*pub\s+const\s+DEFAULT_CHILD_TOOL_IDLE_SECONDS\s*:\s*u64\s*=\s*([\d_]+)\s*;",
        source, re.MULTILINE,
    )
    assert match, f"请核对 {model} 中 DEFAULT_CHILD_TOOL_IDLE_SECONDS 的声明"
    idle = int(match[1])
    assert idle == 300, "子工具空闲默认值变化时需复核两端的超时边界"
    clock = Clock()
    unlimited = TurnWatchdog(clock)
    explicit = TurnWatchdog(clock, idle + 2)
    clock.advance(idle + 1)
    assert unlimited.remaining() == (None, "")
    assert explicit.remaining() == (1, turn_watchdog.WALL_CLOCK_REASON)


def test_an_explicit_wall_limit_is_counted_down_and_reported():
    clock = Clock()
    watchdog = TurnWatchdog(clock, 30.0)
    remaining, reason = watchdog.remaining()
    assert remaining == 30.0
    assert "wall-clock" in reason

    clock.advance(30.0)
    remaining, reason = watchdog.remaining()
    assert remaining == 0.0
    assert "wall-clock" in reason


def test_an_explicit_wall_limit_is_not_capped_by_a_hidden_product_constant():
    clock = Clock()
    watchdog = TurnWatchdog(clock, 50_000.0)
    remaining, _ = watchdog.remaining()
    assert remaining == 50_000.0


def test_zero_explicit_wall_limit_expires_immediately():
    clock = Clock()
    watchdog = TurnWatchdog(clock, 0.0)
    remaining, _ = watchdog.remaining()
    assert remaining == 0.0


def test_the_old_default_idle_and_wall_constants_are_gone():
    assert not hasattr(turn_watchdog, "TERMINAL_IDLE_TIMEOUT")
    assert not hasattr(turn_watchdog, "TERMINAL_WALL_LIMIT")
