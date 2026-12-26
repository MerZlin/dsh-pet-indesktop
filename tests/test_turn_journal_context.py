# -*- coding: utf-8 -*-
"""9A5a：`model_call` 的**有界请求上下文** + 取消/终止事实补齐。

合同：`.scratch/assistant-45-completion/K9A5A-JOURNAL-CONTEXT-CONTRACT.md`
反例矩阵 7 条，本文件逐条钉住：

1. 传了 provider/model/round/messages/chars → 落盘里能读到；不传 → 与今天逐字节相同；
2. 超长 provider / 负 round / 字符串型 chars → **该字段**被丢弃，整条事件仍合法；
3. 敏感串不进盘（URL query / Bearer / sk-）；
4. 旧格式 journal（没有新字段）仍可 fold、可恢复判定不变；
5. `recovery_text` / `recovery_card_text` 有事实时多一句、没有时**逐字节相同**；
6. 三条真实中断路径（停止按钮、应用退出/关窗收口、provider 抛异常）fold 里都看得出
   结束原因；忙时关窗**不是**中断（只隐藏），所以它一条 cancel 事实都不许有；
7. 200 条事件仍只保留 `MAX_EVENTS`，文件不破字节上限。

provider 侧的两条用例走**真实** `OpenAICompatibleProvider.stream`（只替换网络两处：
`_complete_json` 与 `_stream_answer`）与真实 `ChatService`（QThread），证明上下文是
**真实调用点**带出来的，不是测试自己写进去的。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import turn as turn_mod  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.chat.agent_tools import ToolOutcome, ToolRegistry, ToolSpec  # noqa: E402
from pet.chat.providers import OpenAICompatibleProvider  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 小工具


def _raw(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _model_events(path: Path) -> list:
    return [event for event in _raw(path)["events"]
            if event.get("kind") == journal_mod.EVENT_MODEL_CALL]


def _event():
    return threading.Event()


def _drain(generator):
    events = []
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            return events, stop.value


def _tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def _use_probe_registry(monkeypatch, counter=None):
    def handler(_args):
        if counter is not None:
            counter.append(1)
        return ToolOutcome("探针完成")

    registry = ToolRegistry([ToolSpec(
        "probe", "测试用探针", {"type": "object", "properties": {}},
        handler, timeout_s=30.0, idempotent=True)])
    from pet.chat import agent_tools as agent_tools_mod

    monkeypatch.setattr(agent_tools_mod, "build_registry", lambda config: registry)
    return registry


class _Scripted(OpenAICompatibleProvider):
    """只替换网络：QThread / 编排 / 工具注册表 / journal 全是生产代码。"""

    def __init__(self, rounds=(), answer="完成", fail_on_answer=None):
        self.rounds = list(rounds)
        self.answer = answer
        self.fail_on_answer = fail_on_answer
        self.planner_payloads: list = []
        self.answer_messages = None
        self.answer_started = threading.Event()

    def _complete_json(self, payload, config, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.planner_payloads.append(payload["messages"])
        if not self.rounds:
            return {"content": "", "tool_calls": []}
        return self.rounds.pop(0)

    def _stream_answer(self, messages, config, cancel_event, response_holder,
                       on_submit=None):
        if on_submit is not None:
            on_submit()
        self.answer_messages = messages
        self.answer_started.set()
        if self.fail_on_answer is not None:
            raise self.fail_on_answer
        yield self.answer
        return True

    def _open(self, payload, config, accept, on_submit=None):   # pragma: no cover
        raise AssertionError("这一族测试不许真的发请求")


class _BlockingAnswer(_Scripted):
    """最终回答**卡住**：给"停止按钮 / 退出"一个真实的在飞窗口。"""

    def __init__(self, rounds=()):
        super().__init__(rounds=rounds)

    def _stream_answer(self, messages, config, cancel_event, response_holder,
                       on_submit=None):
        if on_submit is not None:
            on_submit()
        self.answer_messages = messages
        self.answer_started.set()
        cancel_event.wait(30)
        if cancel_event.is_set():
            return False
        yield "不该走到这里"
        return True


def _pump_until(predicate, budget: float = 25.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _pump(seconds: float = 0.2) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _assistant_panel(tmp_path, provider, *, name="cfg"):
    cfg = Config(base=tmp_path / name)
    cfg.set("chat_agent_tools", True)
    service = ChatService(provider=provider)
    panel = asst_panel.AssistantPanel(cfg, service=service)
    service.memory_extract_hook = None
    return cfg, service, panel


def _close_panel(panel, service):
    try:
        panel.close()
    finally:
        service.shutdown()
        panel.deleteLater()
        _pump(0.3)


# ---------------------------------------------------------------- 1. 有则记、无则逐字节同


def test_note_model_records_the_request_context_and_absent_args_stay_byte_identical(tmp_path):
    cfg = Config(base=tmp_path)
    plain = journal_mod.TurnJournal(cfg, session_id="sess-plain", turn_id="turn-plain")
    plain.note_turn_started()
    plain.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_STARTED)

    events = _model_events(plain.path)
    assert len(events) == 1
    assert json.dumps(events[0], ensure_ascii=False, separators=(",", ":")) == (
        '{"kind":"model_call","phase":"planner","state":"started","code":""}'), (
        "不传新参数时，事件必须与 9A5a 之前逐字节相同")

    rich = journal_mod.TurnJournal(cfg, session_id="sess-rich", turn_id="turn-rich")
    rich.note_turn_started()
    rich.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_STARTED,
                    round=1, provider="api.example.com", model="vendor/model-x",
                    messages=7, chars=4321)

    event = _model_events(rich.path)[-1]
    assert event["round"] == 1
    assert event["provider"] == "api.example.com"
    assert event["model"] == "vendor/model-x", "模型名里的 `/` 必须保留"
    assert event["messages"] == 7
    assert event["chars"] == 4321

    folded = journal_mod.load_turn(cfg, "sess-rich", "turn-rich")
    assert folded is not None
    assert folded.has_request_context is True
    assert (folded.request_round, folded.request_provider, folded.request_model) == (
        1, "api.example.com", "vendor/model-x")
    assert (folded.request_messages, folded.request_chars) == (7, 4321)
    # 边界：正好到上限的标签必须留下（不是"接近上限就丢"）
    exact = journal_mod.TurnJournal(cfg, session_id="sess-exact", turn_id="turn-exact")
    exact.note_turn_started()
    exact.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_COMPLETED,
                     provider="p" * journal_mod.MAX_PROVIDER_CHARS,
                     model="m" * journal_mod.MAX_MODEL_CHARS,
                     round=journal_mod.MAX_ROUND_NO)
    kept = _model_events(exact.path)[-1]
    assert kept["provider"] == "p" * journal_mod.MAX_PROVIDER_CHARS
    assert kept["model"] == "m" * journal_mod.MAX_MODEL_CHARS
    assert kept["round"] == journal_mod.MAX_ROUND_NO


# ---------------------------------------------------------------- 2. 不合格字段只丢字段


def test_out_of_range_or_mistyped_context_fields_are_dropped_not_the_event(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-bounds", turn_id="turn-bounds")
    journal.note_turn_started()
    cases = [
        ("provider", {"provider": "p" * (journal_mod.MAX_PROVIDER_CHARS + 1)}),
        ("model", {"model": "m" * (journal_mod.MAX_MODEL_CHARS + 1)}),
        ("round", {"round": -1}),
        ("round", {"round": journal_mod.MAX_ROUND_NO + 1}),
        ("chars", {"chars": "1234"}),
        ("chars", {"chars": -5}),
        ("messages", {"messages": True}),
    ]
    for _field, kwargs in cases:
        journal.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_STARTED, **kwargs)

    events = _model_events(journal.path)
    assert len(events) == len(cases), "字段不合格只丢字段，绝不许丢掉整条事件"
    for (field, _kwargs), event in zip(cases, events):
        assert field not in event, (field, event)
        assert event["kind"] == journal_mod.EVENT_MODEL_CALL
        assert event["phase"] == journal_mod.PHASE_PLANNER
        assert event["state"] == journal_mod.MODEL_STARTED
    # 读侧同样不抛、不把流水判成畸形：这些事件仍然折成模型请求事实
    folded = journal_mod.load_turn(cfg, "sess-bounds", "turn-bounds")
    assert folded is not None
    assert folded.read_state == journal_mod.READ_OK
    assert folded.model_calls == (
        (journal_mod.PHASE_PLANNER, journal_mod.MODEL_STARTED),) * len(cases)
    assert folded.has_request_context is False, "一个字段都没通过校验 → 没有上下文事实"

    # 对照组（同一条流水里必须留下）：这些都合格，一条都不许被"防护"掉
    journal.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_COMPLETED,
                       provider="ok.example", model="m-1", round=3, chars=10)
    control = _model_events(journal.path)[-1]
    assert (control["provider"], control["model"], control["round"], control["chars"]) == (
        "ok.example", "m-1", 3, 10), control


# ---------------------------------------------------------------- 3. 敏感串不进盘


def test_secrets_never_reach_the_disk(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-secret", turn_id="turn-secret")
    journal.note_turn_started()
    journal.note_model(
        journal_mod.PHASE_PLANNER, journal_mod.MODEL_STARTED,
        provider="https://user:pass@host.example/path?key=sk-live-abc123&x=1",
        model="sk-live-abc123", messages=3, chars=99)
    journal.note_model(
        journal_mod.PHASE_PLANNER, journal_mod.MODEL_STARTED,
        provider="Bearer xyz-token", model="Bearer xyz-token")

    text = journal.path.read_text(encoding="utf-8")
    for needle in ("sk-live", "Bearer", "bearer", "xyz-token", "user:pass", "key=", "?"):
        assert needle not in text, f"落盘里出现了敏感片段 {needle!r}"

    events = _model_events(journal.path)
    assert len(events) == 2, "脱敏不许把整条事件丢掉"
    assert events[0]["provider"] == "host.example", "URL 只剩主机名"
    assert "model" not in events[0], "看起来像 Key 的模型名整个字段丢掉"
    assert "provider" not in events[1]
    assert "model" not in events[1]
    # fold 侧同样看不到敏感片段
    folded = journal_mod.load_turn(cfg, "sess-secret", "turn-secret")
    dumped = json.dumps([folded.request_provider, folded.request_model,
                         journal_mod.recovery_text(folded),
                         journal_mod.recovery_card_text(folded)],
                        ensure_ascii=False)
    assert "sk-live" not in dumped and "Bearer" not in dumped


@pytest.mark.parametrize("value,expected_provider,expected_model", [
    # 正常标识：原样保留
    ("openai-main", "openai-main", "openai-main"),
    ("api.deepseek.com", "api.deepseek.com", "api.deepseek.com"),
    ("deepseek-v4-flash", "deepseek-v4-flash", "deepseek-v4-flash"),
    # 带端口的本地网关：provider 丢端口，模型名保留（模型名里允许 `:`，端口不敏感）
    ("127.0.0.1:8080", "127.0.0.1", "127.0.0.1:8080"),
    # URL：provider 只剩主机名；模型名按 URL 处理，路径/query 一起丢
    ("https://x.example/y?z=1", "x.example", "x.example"),
    ("https://user:pw@host.example:8443/v1/chat", "host.example", "host.example:8443"),
    # `vendor/model` 是合法模型名；provider 侧按"主机/路径"口径只留第一段
    ("vendor/model-x", "vendor", "vendor/model-x"),
    # 看起来像凭据：整字段丢弃（大小写不敏感）
    ("Bearer abc123", "", ""),
    ("beArEr  zz", "", ""),
    ("sk-live-1", "", ""),
    ("MY-API-KEY", "", ""),
    ("access-key-9", "", ""),
    ("", "", ""),
])
def test_labels_reduce_to_a_host_or_id_and_never_keep_secret_material(
        value, expected_provider, expected_model):
    assert journal_mod._provider_label(value) == expected_provider
    assert journal_mod._model_label(value) == expected_model


# ---------------------------------------------------------------- 4. 旧 journal 兼容

#: 9A5a **之前**的 v2 文件形状：checkpoint 里没有 `request_*` 键。逐字写在测试里，
#: 因为"旧记录还能读"这件事只能靠真实旧格式文件证明，不能靠新代码自己生成。
_OLD_V2_PAYLOAD = {
    "version": 2,
    "session_id": "sess-old",
    "turn_id": "turn-old",
    "character_id": "assistant",
    "workspace_id": "",
    "created_at": "2026-01-01T00:00:00+00:00",
    "updated_at": "2026-01-01T00:00:01+00:00",
    "omitted_events": 0,
    "compacted_events": 2,
    "write_failures": 0,
    "checkpoint": {
        "started": True,
        "phase": "planner",
        "generation_terminal": "",
        "generation_code": "",
        "terminal": "",
        "terminal_code": "",
        "cancel_requested": False,
        "model_calls": [["planner", "completed"]],
        "tool_calls": [],
        "open_calls": [],
        "completed_tools": 1,
        "failed_tools": 0,
        "steering_offered": [],
        "steering_injected": [],
        "recovery_prepared": "",
        "recovery_id": "",
        "new_turn_id": "",
        "recovery_action": "",
        "degraded": False,
        "write_failures": 0,
        "incomplete": False,
        "omitted_events": 0,
        "compacted_events": 0,
        "omitted_calls": 0,
        "omitted_open_calls": 0,
        "delivery_committed": False,
        "delivery_message_id": "",
        "workspace_id": "",
    },
    "events": [
        {"kind": "turn_started", "source": "provider"},
        {"kind": "model_call", "phase": "answer", "state": "started", "code": ""},
        {"kind": "tool_call", "phase": "started", "call_id": "call_1",
         "invocation_id": "call_1", "provider_call_id": "", "tool": "fs_write"},
    ],
}

#: 与 9A5a 之前逐字节相同的恢复话术（下面两条用例都按它判分）。
_RECOVERY_TEXT_NO_CONTEXT = (
    "【上一回合未完成】\n"
    "上一回合没有收口（进程退出或崩溃），终态未知。\n"
    "已完成 0 个工具结果，1 个工具调用的**结果未知**。\n"
    "结果未知的调用：fs_write（invocation=call_1）。\n"
    "先核对磁盘与任务账本上的真实产物，确认这些动作到底发生了什么，再决定下一步。"
    "不要重放旧的规划或工具序列，也不要把结果未知的调用当成成功或失败。"
)
_CARD_NO_CONTEXT = ("上次这一轮没做完", "已完成 0 个工具结果 · 结果未知 1 个", True)

_OPEN_EVENTS = [
    {"kind": journal_mod.EVENT_TURN_STARTED, "source": "provider"},
    {"kind": journal_mod.EVENT_MODEL_CALL, "phase": journal_mod.PHASE_PLANNER,
     "state": journal_mod.MODEL_COMPLETED, "code": ""},
    {"kind": journal_mod.EVENT_TOOL_CALL, "phase": journal_mod.TOOL_STARTED,
     "call_id": "call_1", "invocation_id": "call_1",
     "provider_call_id": "", "tool": "fs_write"},
]


def _write_old_payload(tmp_path) -> tuple:
    cfg = Config(base=tmp_path)
    path = journal_mod.journal_path(cfg, "sess-old", "turn-old")
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_OLD_V2_PAYLOAD), encoding="utf-8")
    return cfg, path


def test_an_old_journal_file_without_the_new_fields_still_folds_and_recovers(tmp_path):
    cfg, path = _write_old_payload(tmp_path)
    before = path.read_bytes()

    folded = journal_mod.load_turn(cfg, "sess-old", "turn-old")
    assert folded is not None
    assert folded.read_state == journal_mod.READ_OK
    assert folded.has_request_context is False
    assert journal_mod.request_context_line(folded) == ""
    # 判定与 9A5a 之前一致：生成没交付过 → 要弹卡、可以继续
    assert folded.started is True
    assert folded.delivery_committed is False
    assert folded.needs_recovery is True
    assert folded.can_continue is True
    assert folded.completed_tools == 1, "旧 checkpoint 里被折叠的工具事实必须还在"
    assert folded.open_calls == ("call_1",), "旧尾部事件里的未闭合调用仍是未知结果"
    assert folded.read_state not in journal_mod.READ_BAD_STATES
    assert path.read_bytes() == before, "只读取不许改写旧证据"

    # 旧文件仍可被写入器继续使用：旧事实一条不少，新事实按新格式追加
    writer = journal_mod.TurnJournal(cfg, session_id="sess-old", turn_id="turn-old")
    assert writer.blocked_state == ""
    writer.note_model(journal_mod.PHASE_ANSWER, journal_mod.MODEL_STARTED,
                      round=0, provider="api.example.com", model="m-1",
                      messages=4, chars=100)
    merged = journal_mod.load_turn(cfg, "sess-old", "turn-old")
    assert merged is not None
    assert merged.completed_tools == 1, "旧 checkpoint 的累计事实不许丢"
    assert merged.request_provider == "api.example.com"
    assert merged.request_chars == 100


# ---------------------------------------------------------------- 5. 恢复话术多一句 / 不变


def _fold(events, *, turn_id="turn-ctx", session_id="sess-ctx"):
    return journal_mod.fold_events(events, turn_id=turn_id, session_id=session_id)


def test_recovery_text_and_card_add_one_line_only_when_the_facts_exist():
    plain = _fold(_OPEN_EVENTS)
    assert journal_mod.recovery_text(plain) == _RECOVERY_TEXT_NO_CONTEXT, (
        "没有请求上下文事实时，恢复话术必须与 9A5a 之前逐字节相同")
    assert journal_mod.recovery_card_text(plain) == _CARD_NO_CONTEXT

    with_ctx = _fold([
        _OPEN_EVENTS[0],
        {"kind": journal_mod.EVENT_MODEL_CALL, "phase": journal_mod.PHASE_PLANNER,
         "state": journal_mod.MODEL_STARTED, "code": "",
         "round": 0, "provider": "api.example.com", "model": "deepseek-v4-flash",
         "messages": 5, "chars": 1234},
        _OPEN_EVENTS[2],
    ])
    sentence = "上一次在等 api.example.com 的 deepseek-v4-flash，第 1 轮规划请求，约 1234 字，5 条消息"
    assert journal_mod.request_context_line(with_ctx) == sentence
    expected = _RECOVERY_TEXT_NO_CONTEXT.replace(
        "上一回合没有收口（进程退出或崩溃），终态未知。\n",
        f"上一回合没有收口（进程退出或崩溃），终态未知。\n{sentence}。\n")
    assert journal_mod.recovery_text(with_ctx) == expected
    title, detail, can_continue = journal_mod.recovery_card_text(with_ctx)
    assert (title, detail, can_continue) == (
        _CARD_NO_CONTEXT[0], f"{_CARD_NO_CONTEXT[1]} · {sentence}", True), (
        "恢复卡只多这一段，其余部件一个字不动")

    # 回答阶段说的是"回答请求"（轮次号是固定值，不许写成第 0 轮）
    answer = _fold([
        {"kind": journal_mod.EVENT_TURN_STARTED},
        {"kind": journal_mod.EVENT_MODEL_CALL, "phase": journal_mod.PHASE_ANSWER,
         "state": journal_mod.MODEL_STARTED, "code": "", "round": 0,
         "provider": "api.example.com", "model": "m-1", "chars": 42},
    ])
    line = journal_mod.request_context_line(answer)
    assert "回答请求" in line and "第" not in line
    assert "42 字" in line
    # 只有一部分事实时也不许编造缺的那部分（字段缺失 = 没有这个事实）
    partial = _fold([
        {"kind": journal_mod.EVENT_TURN_STARTED},
        {"kind": journal_mod.EVENT_MODEL_CALL, "phase": journal_mod.PHASE_PLANNER,
         "state": journal_mod.MODEL_STARTED, "code": "", "round": 4},
    ])
    assert journal_mod.request_context_line(partial) == "上一次在第 5 轮规划请求"
    assert journal_mod.recovery_card_text(partial)[1].count("上一次") == 1


def test_an_empty_or_wrong_typed_optional_field_does_not_drop_the_whole_event():
    """手改出来的空串/None 字段：字段不算事实，但事件本身仍必须被读侧接受。"""
    folded = _fold([
        {"kind": journal_mod.EVENT_TURN_STARTED},
        {"kind": journal_mod.EVENT_MODEL_CALL, "phase": journal_mod.PHASE_PLANNER,
         "state": journal_mod.MODEL_COMPLETED, "code": "",
         "provider": "", "model": "", "round": 2},
    ])
    assert folded.model_calls == ((journal_mod.PHASE_PLANNER, journal_mod.MODEL_COMPLETED),)
    assert folded.request_round == 2
    assert folded.request_provider == ""
    assert journal_mod.request_context_line(folded) == "上一次在第 3 轮规划请求"
    # 类型不符的（字符串型 chars）读侧判这条事件不可信 → 整条丢弃并被如实报成不完整
    broken = _fold([
        {"kind": journal_mod.EVENT_TURN_STARTED},
        {"kind": journal_mod.EVENT_MODEL_CALL, "phase": journal_mod.PHASE_PLANNER,
         "state": journal_mod.MODEL_STARTED, "code": "", "chars": "many"},
    ])
    assert broken.model_calls == ()
    assert broken.has_request_context is False


# ---------------------------------------------------------------- 6. 三条真实中断路径


def _journal_of(panel):
    journal = panel._journal
    assert journal is not None, "派发之后本回合必须有流水"
    return journal


def test_the_stop_button_leaves_an_end_reason_in_the_fold(tmp_path):
    provider = _BlockingAnswer()
    cfg, service, panel = _assistant_panel(tmp_path, provider)
    try:
        panel.set_input_text("跑一个会被停下的回合")
        panel.send_message()
        assert _pump_until(lambda: provider.answer_started.is_set()), "最终请求没发出去"
        journal = _journal_of(panel)
        panel.stop_message()
        assert _pump_until(lambda: not service.has_running_workers())
        _pump(0.3)

        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded is not None
        assert folded.cancel_requested is True
        assert folded.stopped_by_user is True
        assert folded.generation_terminal == journal_mod.OUTCOME_STOPPED
        assert folded.terminal == journal_mod.OUTCOME_STOPPED
        assert "停止" in journal_mod.recovery_card_text(folded)[1]
        # 停止就是停止：交付确实落定了（所以不再弹恢复卡），但生成终态如实是 stopped
        assert folded.delivery_committed is True
        assert folded.needs_recovery is False
    finally:
        _close_panel(panel, service)


def test_app_exit_and_window_release_record_the_cancel_fact(tmp_path):
    provider = _BlockingAnswer()
    cfg, service, panel = _assistant_panel(tmp_path, provider)
    try:
        panel.set_input_text("应用退出时还在跑")
        panel.send_message()
        assert _pump_until(lambda: provider.answer_started.is_set())
        journal = _journal_of(panel)
        # `aboutToQuit` 与关窗收口（`detach`）走的是**同一个** `stop()` 入口。
        service.shutdown()
        _pump(0.3)

        payload = _raw(journal.path)
        cancels = [event for event in payload["events"]
                   if event["kind"] == journal_mod.EVENT_CANCEL_REQUESTED]
        assert cancels == [{"kind": journal_mod.EVENT_CANCEL_REQUESTED,
                            "source": "shutdown"}], (
            "退出也必须在流水里留下为什么结束，而不是只有一条没头的未完成回合")
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded is not None
        assert folded.cancel_requested is True
        assert folded.generation_terminal == journal_mod.OUTCOME_STOPPED
        assert "停止" in journal_mod.recovery_text(folded)
    finally:
        _close_panel(panel, service)


def test_a_provider_exception_leaves_an_end_reason_in_the_fold(tmp_path):
    provider = _Scripted(fail_on_answer=RuntimeError("stream died"))
    cfg, service, panel = _assistant_panel(tmp_path, provider)
    try:
        panel.set_input_text("provider 会抛异常")
        panel.send_message()
        journal = _journal_of(panel)      # 终态处理会把引用交回会话，先抓住
        assert _pump_until(lambda: not service.has_running_workers())
        _pump(0.3)
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded is not None
        assert folded.cancel_requested is False
        assert folded.generation_terminal == journal_mod.OUTCOME_FAILED
        assert folded.terminal == journal_mod.OUTCOME_FAILED
        failure = [event for event in folded.events
                   if event["kind"] == journal_mod.EVENT_MODEL_CALL
                   and event.get("state") == journal_mod.MODEL_FAILED]
        assert failure, "provider 抛异常必须留下 failed 的模型请求事实"
    finally:
        _close_panel(panel, service)


def test_closing_the_window_while_busy_is_not_an_interruption(tmp_path):
    """忙时关窗只隐藏（K6B2）：它不是中断，所以一条 cancel 事实都不许有。"""
    provider = _BlockingAnswer()
    cfg, service, panel = _assistant_panel(tmp_path, provider)
    try:
        panel.set_input_text("关窗但他还在跑")
        panel.send_message()
        assert _pump_until(lambda: provider.answer_started.is_set())
        journal = _journal_of(panel)
        panel.close()
        _pump(0.3)
        assert panel.isHidden() is True, "忙时关窗只隐藏"
        assert service.has_running_workers() is True, "关窗不许把这一轮停掉"
        payload = _raw(journal.path)
        assert [event for event in payload["events"]
                if event["kind"] == journal_mod.EVENT_CANCEL_REQUESTED] == [], (
            "只隐藏没有中断，凭空记一条取消就是把事实说反")
        panel.stop_message()
        assert _pump_until(lambda: not service.has_running_workers())
        folded = journal_mod.load_turn(cfg, journal.session_id, journal.turn_id)
        assert folded is not None and folded.cancel_requested is True
    finally:
        _close_panel(panel, service)


# ---------------------------------------------------------------- 7. 有界


def test_two_hundred_events_keep_the_event_and_byte_budgets(tmp_path):
    cfg = Config(base=tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id="sess-fat", turn_id="turn-fat")
    journal.note_turn_started()
    fat = dict(round=3, provider="p" * journal_mod.MAX_PROVIDER_CHARS,
               model="m" * journal_mod.MAX_MODEL_CHARS,
               messages=journal_mod.MAX_REQUEST_MESSAGES,
               chars=journal_mod.MAX_REQUEST_CHARS)
    for _index in range(200):
        journal.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_STARTED, **fat)

    events = journal.events()
    assert len(events) <= journal_mod.MAX_EVENTS, "变胖也不许突破事件条数上限"
    assert journal.path.stat().st_size <= journal_mod.MAX_FILE_BYTES, (
        "变胖也不许突破单文件字节上限")
    payload = _raw(journal.path)
    assert payload["omitted_events"] == 0, "超过保留策略的事件折进 checkpoint，不算丢事实"
    assert payload["compacted_events"] > 0
    folded = journal_mod.load_turn(cfg, "sess-fat", "turn-fat")
    assert folded is not None
    assert folded.request_round == 3
    assert folded.request_provider == "p" * journal_mod.MAX_PROVIDER_CHARS
    assert folded.request_chars == journal_mod.MAX_REQUEST_CHARS
    assert folded.model_calls, "被折进 checkpoint 的模型请求事实仍然在"


# ---------------------------------------------------------------- 8. 真实调用点带出上下文


def test_the_real_provider_call_sites_carry_the_context(tmp_path, monkeypatch):
    _use_probe_registry(monkeypatch)
    cfg = Config(base=tmp_path)
    plan = turn_mod.prepare_turn(cfg, user_text="读一个探针")
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [_tool_call("call_1", "probe", {})]},
        {"content": "", "tool_calls": [_tool_call("call_2", "probe", {})]},
        {"content": "", "tool_calls": []},
    ], answer="两轮之后回答")

    _drain(provider.stream(plan.messages, plan.provider_config, _event()))
    events = [event for event in plan.journal.events()
              if event["kind"] == journal_mod.EVENT_MODEL_CALL]
    planner_started = [event for event in events
                       if event["phase"] == journal_mod.PHASE_PLANNER
                       and event["state"] == journal_mod.MODEL_STARTED]
    assert [event["round"] for event in planner_started] == [0, 1, 2], (
        "每一轮规划请求都要带上它真实的轮次号")
    for event in planner_started:
        assert event["provider"] == "api.deepseek.com", "只写主机名，不写端点全址"
        assert event["model"] == plan.provider_config.model
        assert event["messages"] >= 2
        assert event["chars"] > 0
    assert planner_started[1]["messages"] > planner_started[0]["messages"], (
        "请求规模是真实条数，不是常数")

    answer_started = [event for event in events
                      if event["phase"] == journal_mod.PHASE_ANSWER
                      and event["state"] == journal_mod.MODEL_STARTED]
    assert len(answer_started) == 1
    assert answer_started[0]["round"] == 0, "回答阶段用固定轮次号（阶段由 phase 区分）"
    from pet.chat.providers import journal_request_chars
    assert provider.answer_messages is not None, "没有捕获到真实回答请求"
    assert answer_started[0]["chars"] == journal_request_chars(provider.answer_messages), (
        "回答上下文字符数必须来自真实请求，不能用 planner 的相对大小猜")
    assert answer_started[0]["provider"] == "api.deepseek.com"

    # 终态事件不带上下文（保持逐字节旧行为），但 fold 仍能给出最近一次的请求事实
    completed = [event for event in events if event["state"] == journal_mod.MODEL_COMPLETED]
    assert all(set(event) == {"kind", "phase", "state", "code"} for event in completed)
    folded = plan.journal.fold()
    assert folded.request_provider == "api.deepseek.com"
    assert folded.request_chars == answer_started[0]["chars"]
    # 整份文件里没有任何凭据痕迹（这个 provider 的 api_key 是配置里的占位或空）
    text = plan.journal.path.read_text(encoding="utf-8")
    for needle in ("sk-", "Bearer", "authorization", "api_key"):
        assert needle.lower() not in text.lower()
