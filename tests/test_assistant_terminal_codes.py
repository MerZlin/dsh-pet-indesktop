# -*- coding: utf-8 -*-
"""B2 终态码（纯逻辑）：终止原因从既有事实派生，四值 `OUTCOMES` 语义不变。

口径（与 `R0-TERMINAL-VOCABULARY-2026-10-29.md` §1.2 的五归类对齐）：

* 四值 `OUTCOMES` 只回答"结束了没有"；`REASON_*` 回答"**以什么方式**结束"。
  两者正交：本批不改任何一个四值的语义（旧 journal 落盘记录必须继续读得出来）。
* 每个码都必须能从 :class:`pet.assistant.turn_journal.TurnFold` 的**既有**字段
  派生（不许新造"通用任务证明器"，也不许要求 provider 上报它本来没有的事实）。
* provider 侧只多做一件事：把**已经发生过**的降级事实写进
  `generation_terminal.code`（轮数上限 / 时间预算 / planner 降级 / 输出被截断）。

本文件不建 QApplication、不碰面板：面板呈现见 `tests/test_assistant_panel.py`。
"""

from __future__ import annotations

import hashlib
import json
import threading
from types import SimpleNamespace

import pytest

from pet.assistant import terminal_report as report_mod
from pet.assistant import turn_journal as journal
from pet.chat import terminal_reason as reason


# ---------------------------------------------------------------- 造真 fold
def _turn(*extra, terminal="completed", code="", delivered=True, cancel=False):
    """一条完整回合的事件流（production 折子的同一份输入）。"""
    events = [{"kind": "turn_started"}]
    events += [
        {"kind": "model_call", "phase": "answer", "state": "started"},
        {"kind": "model_call", "phase": "answer", "state": "completed"},
    ]
    if cancel:
        events.append({"kind": "cancel_requested", "source": "panel"})
    events.extend(extra)
    events.append({"kind": "generation_terminal", "outcome": terminal, "code": code})
    if delivered:
        events.append({"kind": "delivery_committed", "outcome": terminal,
                       "message_id": "m1"})
        events.append({"kind": "turn_terminal", "outcome": terminal})
    return events


def _fold(*extra, **kw):
    return journal.fold_events(_turn(*extra, **kw))


def _tool(invocation, ok, code="", tool="fs_read"):
    return [
        {"kind": "tool_call", "phase": "started", "invocation_id": invocation,
         "tool": tool},
        {"kind": "tool_call", "phase": "result", "invocation_id": invocation,
         "ok": bool(ok), "code": code},
    ]


def _report(folded, requested="completed", **kw):
    return report_mod.report_for(folded, requested, **kw)


# ---------------------------------------------------------------- 1. 常态
def test_a_plain_reply_is_the_normal_end():
    report = _report(_fold())
    assert report.code == journal.REASON_NORMAL_END
    assert report.outcome == journal.OUTCOME_COMPLETED
    assert report.state_text == "完成"
    assert report.headline == "", "常态成功不额外加结论行（既有视觉合同）"


# ---------------------------------------------------------------- 2. 轮数上限
def test_exhausted_tool_rounds_is_not_reported_as_a_plain_completion():
    """反例 1：轮数耗尽 → 用户可见结论不是「完成」，且带「轮数上限」。"""
    report = _report(_fold(code=journal.REASON_ROUNDS_EXHAUSTED))
    assert report.code == journal.REASON_ROUNDS_EXHAUSTED
    assert report.outcome == journal.OUTCOME_COMPLETED, "四值语义不变"
    assert report.state_text != "完成"
    assert "轮数上限" in report.state_text
    assert report.headline, "降级成功必须有自己的结论句"


# ---------------------------------------------------------------- 3. 时间上限
def test_a_time_limit_does_not_read_like_a_user_stop():
    """反例 2：时间到与用户按停止**不再是同一句话**（R0 §4 I-9 的缺陷）。"""
    timed = _report(_fold(*_tool("c1", False, "tool_timeout")))
    stopped = _report(_fold(terminal="stopped", delivered=False, cancel=True),
                      "stopped")
    assert timed.code == journal.REASON_TIME_EXHAUSTED
    assert stopped.code == journal.REASON_USER_STOPPED
    assert timed.state_text != stopped.state_text
    assert "时间" in timed.state_text
    assert "停在" not in timed.state_text and "停下" not in timed.state_text


def test_the_planner_deadline_reports_the_same_time_fact_as_a_tool_timeout():
    """planner 阶段预算尽（provider 侧的码）与单工具超时（工具码）是同一件事。"""
    deadline = _report(_fold(code=journal.REASON_TIME_EXHAUSTED))
    timeout = _report(_fold(*_tool("c1", False, "tool_timeout")))
    assert deadline.code == timeout.code == journal.REASON_TIME_EXHAUSTED
    assert deadline.state_text == timeout.state_text


# ---------------------------------------------------------------- 4. 输出截断
def test_a_reply_cut_by_the_token_limit_says_truncated():
    """反例 3：有正文但 finish_reason=length → 「输出被截断」，不是完成。"""
    report = _report(_fold(code=journal.REASON_OUTPUT_TRUNCATED))
    assert report.code == journal.REASON_OUTPUT_TRUNCATED
    assert report.state_text != "完成"
    assert "截断" in report.state_text
    assert "切断" in report.headline


# ---------------------------------------------------------------- 5. planner 降级
def test_planner_degradation_is_reported_as_its_own_fact():
    """反例 4：planner 降级 → 显示降级事实，不是完成。"""
    report = _report(_fold(code=journal.REASON_PLANNER_DEGRADED))
    assert report.code == journal.REASON_PLANNER_DEGRADED
    assert report.state_text != "完成"
    # 措辞锚点用"规划"而不是工程词"降级"：状态行给普通用户看，不该出现内部术语。
    assert "规划" in report.state_text
    assert "已有资料" in report.headline


# ---------------------------------------------------------------- 6. 部分产物
def test_partial_work_says_written_and_unwritten_separately():
    """反例 5：部分产物 + 回复失败 → 已写/未写分开说。"""
    folded = _fold(*_tool("c1", True), *_tool("c2", False, "exec_nonzero"),
                   terminal="failed")
    report = _report(folded, "failed")
    assert report.code == journal.REASON_PARTIAL_ARTIFACTS
    assert report.outcome == journal.OUTCOME_FAILED
    assert "1" in report.headline and "生效" in report.headline
    assert "没做成" in report.headline
    assert "1" in report.state_text


def test_only_failures_are_reported_as_tool_failure_not_partial_work():
    folded = _fold(*_tool("c1", False, "exec_nonzero"),
                   *_tool("c2", False, "fs_not_found"))
    report = _report(folded)
    assert report.code == journal.REASON_TOOL_FAILED
    assert "2" in report.state_text


# ---------------------------------------------------------------- 7. 旧记录兼容
def test_an_old_journal_without_a_code_still_reads_as_a_plain_completion():
    """反例 6：旧记录（无新码）→ 读得出来、不崩、按「只知道 completed」显示。"""
    legacy = _fold()
    assert legacy.generation_code == ""
    report = _report(legacy)
    assert report.code == journal.REASON_NORMAL_END
    assert report.state_text == "完成"
    # 连 fold 都没有（假 service / 没有流水的旧路径）同样不许崩
    blind = _report(None)
    assert blind.code == journal.REASON_NORMAL_END
    assert blind.state_text == "完成"


def test_an_unrecognised_generation_code_falls_through_to_the_other_facts():
    """旧码（不是本批的 REASON_*）不许当成降级，也不许抛。"""
    report = _report(_fold(code="journal_generation_not_completed"))
    assert report.code == journal.REASON_NORMAL_END
    assert report.state_text == "完成"


# ---------------------------------------------------------------- 8. 待用户动作
def test_pending_supplements_are_an_awaiting_user_fact():
    folded = _fold({"kind": "steering", "phase": "offered", "message_id": "s1"})
    report = _report(folded, pending_supplements=1)
    assert report.code == journal.REASON_AWAITING_USER
    assert "保留" in report.state_text and "未生效" in report.state_text
    # 面板不传时按流水自己的事实算（同一个结论，不靠调用方猜）
    assert _report(folded).code == journal.REASON_AWAITING_USER


# ---------------------------------------------------------------- 9. 拒绝 vs 拦下
def test_user_denial_is_a_different_code_from_a_blocked_tool():
    mine = _report(_fold(*_tool("c1", False, "exec_denied_by_user")))
    policy = _report(_fold(*_tool("c1", False, "exec_denied_policy")))
    assert mine.code == journal.REASON_USER_DENIED
    assert policy.code == journal.REASON_TOOL_DENIED
    assert mine.state_text != policy.state_text
    assert "你拒绝" in mine.state_text
    assert "拦下" in policy.state_text


def test_the_denied_vocabulary_covers_the_narration_table():
    """播报层的拒绝码不许有任何一个落在本表的两个集合之外（两张表不许各说一套）。"""
    from pet.chat import agent_progress

    uncovered = set(agent_progress.DENIED_CODES) - (
        set(reason.USER_DENIED_CODES) | set(reason.TOOL_DENIED_CODES))
    assert not uncovered, f"未归类的拒绝码：{sorted(uncovered)}"


def test_the_plan_mode_refusal_is_a_gate_denial_with_a_visible_sentence():
    """P1：`plan_mode_readonly` 既是播报层的拒绝码，也必须被终态口径认成「拦下」。

    播报层说"被拦下"、终态口径说"工具出错"= 同一件事两套说法（R0 §4 I-3 那类缺陷）。
    所以这条用例同时钉三件事：它进了 `DENIED_CODES`、它有一句人话、终态归到
    :data:`pet.assistant.turn_journal.REASON_TOOL_DENIED`。
    """
    from pet.chat import agent_progress

    code = "plan_mode_readonly"
    assert code in agent_progress.DENIED_CODES
    assert agent_progress.DENIED_TEXT[code] == "计划模式里批准前不动手"
    assert agent_progress.phase_of(False, code) == agent_progress.PHASE_DENIED
    assert code in reason.TOOL_DENIED_CODES, "终态口径必须与播报层同一档（不许只改一边）"

    report = _report(_fold(*_tool("c1", False, code)))
    assert report.code == journal.REASON_TOOL_DENIED, report
    assert "拦下" in report.state_text, report.state_text


# ---------------------------------------------------------------- 10. 未决计划
def test_an_unresolved_tool_call_is_a_pending_plan():
    folded = journal.fold_events([
        {"kind": "turn_started"},
        {"kind": "tool_call", "phase": "started", "invocation_id": "c1",
         "tool": "fs_write"},
        {"kind": "generation_terminal", "outcome": "completed", "code": ""},
    ])
    report = _report(folded)
    assert report.code == journal.REASON_PENDING_PLAN
    assert report.state_text != "完成"
    assert report.outcome == journal.OUTCOME_FAILED, "有未闭合调用时不许假完成"


def test_a_broken_workspace_identity_is_a_pending_plan():
    folded = journal.fold_events(_turn(), workspace_id="old", workspace_now="new")
    assert folded.workspace_changed is True
    report = _report(folded)
    assert report.code == journal.REASON_PENDING_PLAN


# ---------------------------------------------------------------- 11. 四值不许改
def test_the_four_outcome_values_keep_their_meaning():
    assert journal.OUTCOMES == frozenset(
        {"completed", "failed", "stopped", "abandoned"})
    # 既有结算一个字都没动：未闭合调用照样把 completed 拒绝成 failed
    folded = journal.fold_events([
        {"kind": "turn_started"},
        {"kind": "tool_call", "phase": "started", "invocation_id": "c1",
         "tool": "fs_write"},
        {"kind": "generation_terminal", "outcome": "completed", "code": ""},
    ])
    assert journal.derive_terminal(folded, "completed") == (
        "failed", journal.CODE_OPEN_CALL)
    assert journal.derive_delivery(folded, "completed")[0] == "failed"
    # 非法终态仍按旧口径收敛成 failed
    assert report_mod.report_for(folded, "wat").code == journal.REASON_FAILED


# ---------------------------------------------------------------- 12. 一个码一句话
def test_every_reason_code_has_exactly_one_visible_wording():
    """§4 那九组不一致的根治判据：**同一内部状态只有一句用户可见措辞**。"""
    seen = {}
    for code in sorted(reason.REASONS):
        text = report_mod.state_text_for(code)
        assert text, f"{code} 没有措辞"
        assert text not in seen, f"{code} 与 {seen[text]} 共用同一句「{text}」"
        seen[text] = code



def test_the_idle_watchdog_wording_says_what_happened_in_plain_words():
    """看门狗判停那一档：状态行与结论行都是**人话**，说得出「那边没回话」。

    为什么单独一条：这个码由 Harness 侧新写（`stream_idle_timeout`），产品侧原先没有
    它的措辞，于是状态行落到「状态未知 · 没有可识别的结论」。这一档与
    `REASON_TIME_EXHAUSTED`（「到时间了，按已有资料收尾」）也不许共用——后者这一轮已经
    交出了东西，前者一个字的答复都还没等到。
    """
    code = reason.REASON_STREAM_IDLE
    assert code in reason.REASONS, "码必须注册在唯一那份码表里"
    assert code in reason.TERMINATION_ORDER
    state = report_mod.state_text_for(code)
    headline = report_mod.headline_for(code)
    assert state and headline
    # 人话：说得出「网络那头没响应 / 这一轮被中断」
    assert "网络" in state and "中断" in state, state
    assert "网络" in headline and "中断" in headline, headline
    # 技术术语与内部码一个都不许上屏
    for text in (state, headline):
        for token in ("timeout", "idle", "stream", "turn_", "reasonCode"):
            assert token not in text, f"内部术语漏到了界面上：{text}"
    # 「我们自己的时间用完了」是另一档，不许被这一档借用
    assert state != report_mod.state_text_for(reason.REASON_TIME_EXHAUSTED)
    assert state != report_mod.state_text_for(reason.REASON_FAILED)
    # 配色跟着终态走：这一轮确实是一次没做成
    assert report_mod.kind_for(code) == "failed"


def test_the_idle_watchdog_code_keeps_the_four_outcome_values_untouched():
    """它不新造四值：`OUTCOMES` 与其余档一个字都没动。"""
    assert journal.OUTCOMES == frozenset(
        {"completed", "failed", "stopped", "abandoned"})
    # 只由 Harness 侧产出：provider 能写的那一档里不许出现它
    assert reason.REASON_STREAM_IDLE not in reason.GENERATION_CODES
    assert reason.pick([reason.REASON_STREAM_IDLE]) == reason.REASON_STREAM_IDLE


def test_the_terminal_mark_reads_back_the_state_the_bubble_uses():
    """落盘标记读回来的状态 === 气泡用的状态（`cards.STATE_*`），逐值相等。

    `terminal_state_of` 把落盘标记翻回消息格状态时走 `kind_for`（`_TEXTS` 第二列，
    状态行配色读的也是那一列），不写第三份字面量。但这层等价关系本身没有别的钉子：
    第二列哪天被改掉，重开的失败轮会被静默画成一条"答完了"的回复——用户最难发现的
    一类造假。`terminal_report` 不能 import `cards`（`cards` 反向依赖它，会成环），
    所以这条等式只能在这里、两边都 import 来钉。

    后两条走完整路径（标记 → 状态）：比前两条多覆盖"标记字面量与 `_TEXTS` 的对应"。
    """
    # 函数级 import：本文件其余用例是纯逻辑、不建 QApplication；`cards` 会拉 Qt 进来，
    # 让它只出现在需要它的这一个用例里。
    from pet.assistant import cards

    assert report_mod.kind_for(journal.REASON_FAILED) == cards.STATE_FAILED
    assert report_mod.kind_for(journal.REASON_USER_STOPPED) == cards.STATE_STOPPED
    assert report_mod.terminal_state_of(
        report_mod.TERMINAL_FAILED_MARK) == cards.STATE_FAILED
    assert report_mod.terminal_state_of(
        report_mod.TERMINAL_STOPPED_MARK) == cards.STATE_STOPPED


def test_the_reason_vocabulary_covers_the_required_facts():
    """任务要求的 11 类终止事实都必须有码（少一个就是漏了反例）。"""
    required = {
        "正常回复结束": journal.REASON_NORMAL_END,
        "轮数上限": journal.REASON_ROUNDS_EXHAUSTED,
        "时间上限": journal.REASON_TIME_EXHAUSTED,
        "planner 降级": journal.REASON_PLANNER_DEGRADED,
        "部分输出": journal.REASON_PARTIAL_ARTIFACTS,
        "未决计划": journal.REASON_PENDING_PLAN,
        "待用户确认": journal.REASON_AWAITING_USER,
        "输出被截断": journal.REASON_OUTPUT_TRUNCATED,
        "工具受限或失败": journal.REASON_TOOL_FAILED,
        "被用户停止": journal.REASON_USER_STOPPED,
        "被用户拒绝": journal.REASON_USER_DENIED,
    }
    for label, code in required.items():
        assert code in reason.REASONS, f"{label} 没有码"
        assert report_mod.state_text_for(code), f"{label} 没有措辞"


# ---------------------------------------------------------------- 13. 优先级只有一份
def test_the_shared_precedence_agrees_with_the_derived_ladder():
    """`pick()`（provider 侧）与 `derive_termination`（读侧）不许各判一套。

    provider 只能写**生成侧**的码（`GENERATION_CODES`），所以只在那一档上要求两侧
    完全一致：写下去的那个码，读侧必须原样选回同一个。
    """
    assert reason.pick([]) == ""
    assert reason.pick([journal.REASON_NORMAL_END,
                        journal.REASON_ROUNDS_EXHAUSTED]) == (
        journal.REASON_ROUNDS_EXHAUSTED)
    assert reason.pick([journal.REASON_ROUNDS_EXHAUSTED,
                        journal.REASON_OUTPUT_TRUNCATED]) == (
        journal.REASON_OUTPUT_TRUNCATED)
    for first in sorted(reason.GENERATION_CODES):
        for second in sorted(reason.GENERATION_CODES):
            picked = reason.pick([first, second])
            folded = _fold(code=picked)
            assert journal.derive_termination(folded, "completed")[0] == picked, (
                f"{first} / {second} 的优先级在两侧不一致（挑出 {picked}）")
    # 生成侧的码必须整档排在把工具侧之前，否则"写下来的码"与"显示出来的码"会分叉
    order = list(reason.TERMINATION_ORDER)
    worst_generation = max(order.index(code) for code in reason.GENERATION_CODES)
    best_tool = min(order.index(code) for code in (
        journal.REASON_TOOL_FAILED, journal.REASON_TOOL_DENIED,
        journal.REASON_PARTIAL_ARTIFACTS))
    assert worst_generation < best_tool


def test_the_tool_side_precedence_also_matches_the_declared_order():
    """工具侧的码虽然不写进流水，但同一条顺序表也得管得住派生结果。"""
    folded = _fold(*_tool("c1", False, "exec_denied_by_user"),
                   *_tool("c2", False, "exec_denied_policy"))
    assert journal.derive_termination(folded, "completed")[0] == (
        journal.REASON_USER_DENIED)
    assert reason.pick([journal.REASON_TOOL_DENIED,
                        journal.REASON_USER_DENIED]) == journal.REASON_USER_DENIED

    folded = _fold(*_tool("c1", True), *_tool("c2", False, "exec_denied_policy"))
    denied_or_partial = journal.derive_termination(folded, "completed")[0]
    assert denied_or_partial == reason.pick([journal.REASON_TOOL_DENIED,
                                             journal.REASON_PARTIAL_ARTIFACTS])


# ---------------------------------------------------------------- 14. 纯逻辑
def test_deriving_a_reason_does_not_touch_the_fold():
    folded = _fold(code=journal.REASON_ROUNDS_EXHAUSTED)
    before = dict(folded.__dict__)
    first = journal.derive_termination(folded, "completed")
    second = journal.derive_termination(folded, "completed")
    assert first == second
    assert dict(folded.__dict__) == before


# ================================================================
# 生产侧上报：provider 必须把降级事实写进 generation_terminal 的 code
# ================================================================
class _SSE:
    """`urlopen` 的最小替身：`_stream_answer` 按块读字节。"""

    def __init__(self, body: bytes) -> None:
        self._body = body
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._body[self._pos:]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        pass


def _sse(*payloads) -> bytes:
    lines = []
    for payload in payloads:
        lines.append("data: " + json.dumps(payload, ensure_ascii=False))
        lines.append("")
    lines.append("data: [DONE]")
    lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _content(text):
    return {"choices": [{"delta": {"content": text}, "finish_reason": None}]}


def _finish(name):
    return {"choices": [{"delta": {}, "finish_reason": name}]}


class _JournalSpy:
    """只认 provider 与本模块之间那一条契约：码写进 `generation_terminal`。"""

    def __init__(self) -> None:
        object.__setattr__(self, "terminals", [])

    def __getattr__(self, name):
        return lambda *a, **kw: None

    def derive_generation(self, outcome):
        return outcome, ""

    def note_generation_terminal(self, outcome, *, code=""):
        self.terminals.append((outcome, code))
        return outcome, code


def _call(call_id, name, arguments=None):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments or {})}}


def _drive(monkeypatch, *, journal_obj, planner, answer_body, max_rounds=1):
    """跑一次真实 `stream()`：planner 与网络都用替身，编排/收口全走生产代码。"""
    from pet.chat import agent_tools as at
    from pet.chat.models import ProviderConfig
    from pet.chat.providers import OpenAICompatibleProvider

    provider = OpenAICompatibleProvider()
    queue = list(planner)
    monkeypatch.setattr(
        provider, "_complete_json",
        lambda payload, config, holder: queue.pop(0) if queue
        else {"content": "够了", "tool_calls": []})
    monkeypatch.setattr(
        provider, "_open",
        lambda payload, config, accept, on_submit=None: _SSE(answer_body))
    spec = at.ToolSpec("probe", "测试工具", {"type": "object", "properties": {}},
                       lambda args: at.ToolOutcome("做完了"))
    monkeypatch.setattr(at, "build_registry", lambda config: at.ToolRegistry([spec]))

    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.agent = SimpleNamespace(max_rounds=max_rounds)
    config.turn_journal = journal_obj
    cancel = threading.Event()
    list(provider.stream([{"role": "user", "content": "开始"}], config, cancel))
    return journal_obj.terminals


def test_the_provider_writes_the_round_limit_into_the_terminal_code(monkeypatch):
    spy = _JournalSpy()
    terminals = _drive(
        monkeypatch, journal_obj=spy,
        planner=[{"content": "", "tool_calls": [_call("c1", "probe")]}],
        answer_body=_sse(_content("答完了"), _finish("stop")))
    assert terminals[-1] == ("completed", journal.REASON_ROUNDS_EXHAUSTED), terminals
    # 写进流水之后，读侧必须还原成同一个结论（同一份事实两处不许各判一套）
    replay = journal.fold_events([
        {"kind": "turn_started"},
        {"kind": "generation_terminal", "outcome": terminals[-1][0],
         "code": terminals[-1][1]},
    ])
    assert _report(replay).code == journal.REASON_ROUNDS_EXHAUSTED


def test_the_provider_writes_the_planner_degrade_into_the_terminal_code(monkeypatch):
    from pet.chat.providers import ProviderError

    spy = _JournalSpy()
    provider_errors = [ProviderError("planner 挂了")]

    def planner(payload, config, holder):
        if provider_errors:
            raise provider_errors.pop(0)
        return {"content": "够了", "tool_calls": []}

    from pet.chat import agent_tools as at
    from pet.chat.models import ProviderConfig
    from pet.chat.providers import OpenAICompatibleProvider

    provider = OpenAICompatibleProvider()
    monkeypatch.setattr(provider, "_complete_json", planner)
    monkeypatch.setattr(
        provider, "_open",
        lambda payload, config, accept, on_submit=None: _SSE(
            _sse(_content("直接答"), _finish("stop"))))
    spec = at.ToolSpec("probe", "测试工具", {"type": "object", "properties": {}},
                       lambda args: at.ToolOutcome("做完了"))
    monkeypatch.setattr(at, "build_registry", lambda config: at.ToolRegistry([spec]))
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.agent = SimpleNamespace(max_rounds=2)
    config.turn_journal = spy
    list(provider.stream([{"role": "user", "content": "开始"}], config,
                         threading.Event()))
    assert spy.terminals[-1] == ("completed", journal.REASON_PLANNER_DEGRADED), (
        spy.terminals)


def test_the_provider_reports_a_truncated_reply_even_with_content(monkeypatch):
    """有正文但 finish_reason=length：不再是"正常结束"（旧实现只在无正文时才抛）。"""
    spy = _JournalSpy()
    terminals = _drive(monkeypatch, journal_obj=spy, planner=[],
                       answer_body=_sse(_content("写到一半"), _finish("length")))
    assert terminals[-1] == ("completed", journal.REASON_OUTPUT_TRUNCATED), terminals


def test_the_provider_keeps_the_old_failure_when_only_reasoning_survives(monkeypatch):
    """旧行为不变：有推理无正文 + length 仍然抛（失败出口不换）。"""
    from pet.chat.providers import ProviderError

    spy = _JournalSpy()
    with pytest.raises(ProviderError):
        _drive(monkeypatch, journal_obj=spy, planner=[],
               answer_body=_sse(
                   {"choices": [{"delta": {"reasoning_content": "想了很久"},
                                 "finish_reason": None}]},
                   _finish("length")))
    assert spy.terminals[-1][0] == "failed"
    assert spy.terminals[-1][1] == journal.REASON_OUTPUT_TRUNCATED, spy.terminals


def test_a_normal_stream_writes_no_reason_code(monkeypatch):
    """没有降级事实时一个码都不加（旧记录/旧行为逐字节不变）。"""
    spy = _JournalSpy()
    terminals = _drive(monkeypatch, journal_obj=spy, planner=[],
                       answer_body=_sse(_content("答完了"), _finish("stop")))
    assert terminals[-1] == ("completed", ""), terminals


# ---------------------------------------------------------------- 11. 未解决的工具失败（与 headless 同一判据）
def _op(name: str) -> str:
    return (name * 64)[:64]


def test_the_unresolved_tool_failure_derivation_is_shared_with_headless():
    """同 (工具, 操作摘要) 的后续成功才洗白；累计数不变（headless 与本表同一份判据）。"""
    import hashlib

    operation = hashlib.sha256(b"read a.txt").hexdigest()
    resolved = journal.fold_events(_turn(
        {"kind": "tool_call", "phase": "started", "invocation_id": "c1",
         "tool": "fs_read", "operation_id": operation},
        {"kind": "tool_call", "phase": "result", "invocation_id": "c1",
         "tool": "fs_read", "ok": False, "code": "fs_not_found",
         "operation_id": operation},
        {"kind": "tool_call", "phase": "started", "invocation_id": "c2",
         "tool": "fs_read", "operation_id": operation},
        {"kind": "tool_call", "phase": "result", "invocation_id": "c2",
         "tool": "fs_read", "ok": True, "operation_id": operation},
    ))
    assert resolved.failed_tools == 1, "累计审计数不许被洗掉"
    assert journal.unresolved_tool_failures(resolved) == ({}, "")

    other_path = journal.fold_events(_turn(
        {"kind": "tool_call", "phase": "started", "invocation_id": "c1",
         "tool": "fs_read", "operation_id": operation},
        {"kind": "tool_call", "phase": "result", "invocation_id": "c1",
         "tool": "fs_read", "ok": False, "code": "fs_not_found",
         "operation_id": operation},
        {"kind": "tool_call", "phase": "started", "invocation_id": "c2",
         "tool": "fs_write", "operation_id": _op("a")},
        {"kind": "tool_call", "phase": "result", "invocation_id": "c2",
         "tool": "fs_write", "ok": True, "operation_id": _op("a")},
    ))
    unresolved, code = journal.unresolved_tool_failures(other_path)
    assert unresolved and code == "fs_not_found", (unresolved, code)


def test_a_legacy_success_without_identity_cannot_clear_a_failure():
    """旧记录（没有操作摘要）里的成功**不能**当复测通过：证据不足就是没洗白。"""
    folded = journal.fold_events(_turn(
        {"kind": "tool_call", "phase": "result", "invocation_id": "c1",
         "tool": "fs_read", "ok": False, "code": "missing"},
        {"kind": "tool_call", "phase": "result", "invocation_id": "c2",
         "tool": "fs_read", "ok": True, "code": "ok"},
    ))
    _unresolved, code = journal.unresolved_tool_failures(folded)
    assert code == journal.CODE_INCOMPLETE, code


# ---------------------------------------------------------------- 12. 交付码参与裁决
def test_a_delivery_code_that_says_unfinished_is_never_a_success():
    """`resolved=completed` + 交付码说"输出被截断"：**不许**算做成（交付码参与裁决）。"""
    folded = _fold()
    settled = []
    published = []
    settle = report_mod.settle_for(
        folded, {"session_id": "s", "job_id": "j", "owner": "o"}, "摘要", 0,
        settle_job=lambda outcome, **kw: settled.append((outcome, kw.get("error"))),
        publish=lambda ok: published.append(ok))

    verdict = settle.finish(resolved=journal.OUTCOME_COMPLETED,
                            code=journal.REASON_OUTPUT_TRUNCATED)
    assert verdict.ok is False, verdict
    assert settled and settled[0][0] == "failed", settled
    assert [item.ok for item in published] == [False], published
    assert published[0].state_text == "输出被截断", published
    assert "截断" in (settled[0][1] or ""), settled
    # 交付码为空时同一份事实照旧算做成（不是把整条链判死）
    ok_verdict = settle.finish(resolved=journal.OUTCOME_COMPLETED, code="")
    assert ok_verdict.ok is True, ok_verdict
    assert [item.ok for item in published] == [False, True], published


# ---------------------------------------------------------------- 13. 超时/拒绝只看未解决调用
def _same_operation(code):
    # 操作摘要必须是 64 位十六进制：不是这个形状的事件会被流水整条判为无效
    # （`turn_journal._valid_event`），既不计入审计数也不参与"洗白"。
    operation = hashlib.sha256(code.encode("utf-8")).hexdigest()
    return journal.fold_events(_turn(
        {"kind": "tool_call", "phase": "started", "invocation_id": "c1",
         "tool": "fs_read", "operation_id": operation},
        {"kind": "tool_call", "phase": "result", "invocation_id": "c1",
         "tool": "fs_read", "ok": False, "code": code, "operation_id": operation},
        {"kind": "tool_call", "phase": "started", "invocation_id": "c2",
         "tool": "fs_read", "operation_id": operation},
        {"kind": "tool_call", "phase": "result", "invocation_id": "c2",
         "tool": "fs_read", "ok": True, "operation_id": operation},
    ))


@pytest.mark.parametrize("code", ["tool_timeout", "denied_by_user", "permission_denied"])
def test_a_timeout_or_denial_that_was_retried_successfully_is_not_a_failure_code(code):
    """同 operation 复测通过之后：超时/拒绝**不许**再据历史把这一轮说成没做成。"""
    folded = _same_operation(code)
    report = _report(folded)
    assert report.code not in (
        journal.REASON_TIME_EXHAUSTED, journal.REASON_USER_DENIED,
        journal.REASON_TOOL_DENIED), report
    settle = report_mod.settle_for(folded, None, "", 0)
    assert settle.ok(resolved=journal.OUTCOME_COMPLETED) is True, report
    assert folded.failed_tools == 1, "累计审计数照旧保留"


def test_a_really_exhausted_phase_budget_still_blocks_on_its_own():
    """真的阶段预算耗尽（生成侧写的码）与"某个工具超时过"是两件事：前者照旧阻断。"""
    folded = _fold(code=journal.REASON_TIME_EXHAUSTED)
    report = _report(folded)
    assert report.code == journal.REASON_TIME_EXHAUSTED, report
    assert report_mod.settle_for(folded, None, "", 0).ok(
        resolved=journal.OUTCOME_COMPLETED) is False


# ----------------------------- 2026-11-21：不把"补判据"当用户的作业，也不指向假入口
def test_the_missing_criterion_line_does_not_hand_the_user_homework():
    """终态仍如实写"没有独立核验"，但不再让用户去"提交里声明"或"就在这里写一行命令"。

    用户没有那两个入口：`verification` 由产品拼进提交，设置页也没有一个"教你写命令"的
    位置。指向不存在的东西比不说更糟。
    """
    from pet.assistant import terminal_report

    fix = terminal_report.PENDING_CRITERION_FIX
    for forbidden in ("在提交里声明", "verification 命令", "补法：", "就在这里写"):
        assert forbidden not in fix, (forbidden, fix)
    assert "不会被标成完成" in fix, fix
    assert "没有独立核验" not in fix and "判据" not in fix, fix

    detail = terminal_report.pending_items_detail(
        [{"code": "verification_inconclusive"}])
    assert "在提交里声明" not in detail, detail
    assert "不会被标成完成" in detail, detail
    # 真正点名的那一条照旧如实呈现（不能因为改了措辞就把它吞掉）
    assert "verification_inconclusive" in detail or "原话" in detail, detail


# ---------------------------------------------------------------- 终态行的段规则（三条终态路共用）
def test_a_blank_segment_never_occupies_a_slot():
    """空白段不占位：状态行不留悬空分隔、tooltip 不多一行空白。

    合并之前失败/停止侧用 `if part`（只有空白也算"有"），完成侧用
    `str(part or "").strip()`——同一种"只有空白的段"在两条路上给出不同结果。合并时统一
    到"只有空白等于没有"：状态行是**一行**，悬空分隔（`完成 ·   `）比少一段更难读，
    tooltip 里多一整行空白同理；而且本模块处处把"空"当作"不说"（`_format("")` 给空串、
    `supplements_retained_state(0)` 给空串），段规则跟这条一致才不会冒出第二种空。

    这条用例就是那个决定的钉子：改规则必须先改它。
    """
    assert report_mod.join_state_parts("完成", "   ") == "完成"
    assert report_mod.join_state_parts("完成", None) == "完成"
    assert report_mod.join_detail_parts("原因", "  ") == "原因"
    assert report_mod.join_detail_parts("  ") == ""
    # 有可见内容就照常占位（不许把真内容一起吞掉）。
    assert report_mod.join_state_parts("完成", "2 条补充未生效") == "完成 · 2 条补充未生效"
    assert report_mod.join_detail_parts("原因", "详情") == "原因\n详情"
    # 失败/停止那两条现在也走同一套规则：只有空白的 reason / supplements 不再占位。
    assert report_mod.failed_state_line("  ") == (report_mod.FAILED_STATE, "")
    assert report_mod.stopped_state_line(supplements=" ")[0] == report_mod.STOPPED_STATE
    assert report_mod.stopped_state_line(supplements=" ")[1] == report_mod.STOPPED_CONCLUSION
