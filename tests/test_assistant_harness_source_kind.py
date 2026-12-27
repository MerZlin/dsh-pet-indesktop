# -*- coding: utf-8 -*-
"""P1-1：这一轮是**谁的路子**提交的，必须由这一轮自己说。

缺陷原样：`sourceKind` 曾挂在 Harness 进程的 `LoopConfig` 上，于是同一个服务进程服务的
四类入口在记录里全叫 `cli`。产品侧与 Harness 侧各有一半，所以本文件分两段钉：

* **产品这一半**：`HarnessLane._payload_extra` 把会话的来路映射成 Harness 的封闭词表并
  放进载荷；映射不上的来路**不带这个键**（"不声明"是合法声明），绝不猜一个最像的值；
* **落地这一半**：`harness_context.payload_for` 会把它原样合并进提交载荷——只断言
  `_payload_extra` 的返回值是不够的，提交链是「lane 给 extra → payload_for 合并」，
  断在中间就会漏掉「给了没用」那一类缺陷。

Harness 侧的解析与拒收（未知名字不许静默回落成 `cli`）在
`crates/pet-kernel/src/event.rs` 与 `crates/pet-harness/src/lib.rs` 的单测里，词表的唯一
拼写在 `SourceKind::as_str`。
"""
import types

from pet.assistant import harness_context as context_mod
from pet.assistant import harness_lane as lane_mod
from pet.assistant import plan_mode


class _Panel:
    def __init__(self, state=""):
        self._state = state
        self.config = types.SimpleNamespace(dir="")
        self.session = types.SimpleNamespace(character_id="assistant")

    def plan_state(self):
        return self._state


def _lane(source="panel"):
    lane = lane_mod.HarnessLane(_Panel(plan_mode.STATE_OFF))
    lane.source = source
    return lane


def _extra(source="panel"):
    return _lane(source)._payload_extra(None)


# ---------------------------------------------------------------------------
# ① 产品把来路说清楚
# ---------------------------------------------------------------------------

def test_the_panel_declares_itself_as_the_ui_transport():
    assert _extra() == {"sourceKind": "ui"}


def test_each_mapped_source_lands_on_the_harness_word_for_it():
    # 两套词不合并，只在这一张表里映射一次：产品的 `source` 是会话记录用的词，Harness 的
    # `sourceKind` 是契约封闭枚举。
    for source, expected in (
        ("panel", "ui"),
        ("island", "island"),
        ("headless", "headless"),
        ("dsh", "dsh"),
        ("cli", "cli"),
        ("scheduler", "scheduler"),
        ("integration", "integration"),
    ):
        assert _extra(source) == {"sourceKind": expected}, (source, _extra(source))


def test_an_unmapped_source_declares_nothing_instead_of_guessing():
    # `import` 是把历史会话导进来的路径，不是一次提交；空串与未知词同理。
    for source in ("import", "", "telegram", None):
        assert _extra(source) is None, (source, _extra(source))


def test_every_word_the_mapping_produces_is_one_the_harness_accepts():
    """映射表只能产出 Harness 认识的名字。

    这份字面量是 `contracts/submit-acceptance.md` 里那张封闭枚举的副本——它是**故意**重复
    的：这个测试文件不该 import Rust 枚举。两边会同时被 Harness 的拒收路径与这里钉住。
    """
    accepted = {"ui", "island", "cli", "headless", "dsh", "scheduler", "integration"}
    for value in lane_mod.SOURCE_KIND_BY_PANEL_SOURCE.values():
        assert value in accepted, value


# ---------------------------------------------------------------------------
# ② 说了真的进载荷
# ---------------------------------------------------------------------------

def test_the_declared_transport_really_lands_in_the_submitted_payload():
    context = context_mod.HarnessContext(text="write the note")
    payload = context_mod.payload_for(context, extra=_extra())
    assert payload["sourceKind"] == "ui"

    island = context_mod.payload_for(context, extra=_extra("island"))
    assert island["sourceKind"] == "island"

    # 不声明的那一侧一个键都不多：载荷字节不变，`payloadDigest` 也就不变。
    quiet = context_mod.payload_for(context, extra=_extra("import"))
    assert "sourceKind" not in quiet


def test_the_transport_and_plan_mode_ride_the_same_extra_without_eating_each_other():
    lane = _lane()
    lane.panel = _Panel(plan_mode.STATE_PLANNING)
    extra = lane._payload_extra({"requests": 4})
    assert extra == {
        "budgetTopUp": {"requests": 4},
        "planMode": True,
        "sourceKind": "ui",
    }, extra
    payload = context_mod.payload_for(
        context_mod.HarnessContext(text="x"), extra=extra)
    assert payload["sourceKind"] == "ui"
    assert payload["planMode"] is True
    assert payload["budgetTopUp"] == {"requests": 4}
