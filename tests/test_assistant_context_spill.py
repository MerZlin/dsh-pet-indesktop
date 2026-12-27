# -*- coding: utf-8 -*-
"""9A2a：确定性 microcompact（超大工具结果溢出 + 可回查）公共 seam 反例。

本文件是**先红**的那一份：它只碰合同允许的三处接缝——`pet/assistant/context_spill.py`
的公开面、`turn.prepare_turn` 的装配结果、`providers` 里 planner 历史的内容。

合同四组不变量（每条都有对应反例）：

1. **只在大结果上动手**：`> SPILL_THRESHOLD_CHARS` 才溢出；小结果/空结果/工具关闭/
   非助手会话的请求逐字节不变。
2. **可证伪的预览**：预览有界、保留头尾、写清原始/保存/截断/清洗事实，并给出稳定
   `result_id`；同一结果重复预览幂等，`_fit_planner_budget` 再压缩时只变短不变长、
   配对骨架不断。
3. **回查不是任意读**：只认本会话已发放的 opaque id + offset/limit；路径、`..`、
   跨会话、跨实例、跨工作区、损坏/未知版本/超大都明确失败，且不泄露别的记录是否存在。
4. **清洗闸与隔离**：凭据与绝对路径在落盘、预览、回查三处都不出现；删除会话只清
   自己的 context。
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import context_spill as spill_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn as asst_turn  # noqa: E402
from pet.chat import agent_tools as agent_tools_mod  # noqa: E402
from pet.chat.agent_tools import ToolOutcome, ToolRegistry, ToolSpec  # noqa: E402
from pet.config import Config  # noqa: E402

SESSION = "sess-spill-1"
TURN = "turn-spill-1"
BIG = "A" * 5000


# ---------------------------------------------------------------- 装配小工具


def _cfg(tmp_path, name="cfg", *, tools=True, instance=None):
    cfg = Config(base=tmp_path / name)
    cfg.set("chat_agent_tools", tools)
    cfg.set("chat_agent_write_enabled", False)
    cfg.set("chat_agent_exec", False)
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    if instance is not None:
        cfg.instance_id = instance
    return cfg


def _spiller(cfg, *, session_id=SESSION, turn_id=TURN, workspace="ws-1"):
    spiller = spill_mod.make_spiller(
        cfg, session_id=session_id, turn_id=turn_id)
    assert spiller is not None
    spiller.bind_workspace(workspace)
    return spiller


def _envelope(text: str) -> str:
    """与注册表同一条信封（复制一份**只为构造输入**，不复制实现）。"""
    return agent_tools_mod.wrap_untrusted(text)


def _inner(content: str) -> str:
    head = agent_tools_mod.UNTRUSTED_HEAD
    end = agent_tools_mod.UNTRUSTED_END
    body = str(content or "")
    index = body.find(head)
    if index >= 0:
        body = body[index + len(head):]
    if body.rstrip().endswith(end):
        body = body[: body.rfind(end)]
    return body.strip()


# ---------------------------------------------------------------- 1. 阈值与不触发


def test_a_small_result_is_not_spilled_and_stays_byte_identical(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    small = "小结果" * 10
    content = _envelope(small)
    assert spiller.spill_for_planner("fs_read", "call-1", content) is None
    assert spiller.stats()["written"] == 0
    assert spill_mod.context_root(cfg, SESSION) is not None
    folder = spill_mod.context_root(cfg, SESSION)
    assert not folder.exists() or not any(folder.rglob("*.json"))


def test_the_threshold_is_exclusive_and_explicit(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    threshold = spill_mod.SPILL_THRESHOLD_CHARS
    # 恰好等于阈值：不溢出（"超过"才溢出）
    exact = _envelope("A" * threshold)
    assert spiller.spill_for_planner("fs_read", "call-1", exact) is None
    # 超过一个字：溢出
    over = _envelope("A" * (threshold + 1))
    preview = spiller.spill_for_planner("fs_read", "call-2", over)
    assert preview is not None
    assert spill_mod.result_id_of(preview)


def test_an_empty_result_is_never_spilled(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    for content in ("", _envelope(""), "\n\n  \n"):
        assert spiller.spill_for_planner("fs_read", "call-1", content) is None


def test_a_big_failed_result_is_spilled_but_keeps_its_verdict(tmp_path):
    """溢出只改 planner 正文；ok/code 由注册表定，结果事实不许被 spill 改。"""
    cfg = _cfg(tmp_path)
    registry = _outcome_registry(
        ToolOutcome(_envelope("B" * 9000), False, code="exec_nonzero"))
    payloads = _run_stream_once(cfg, registry, spill=_spiller(cfg))
    tool_messages = [message for message in payloads[-1] if message.get("role") == "tool"]
    assert tool_messages, payloads[-1]
    body = str(tool_messages[0]["content"])
    assert spill_mod.result_id_of(body), body[:200]
    assert "B" * 5000 not in body, "大结果全文不许进 planner"


# ---------------------------------------------------------------- 2. 预览可证伪


def test_the_preview_is_bounded_keeps_head_and_tail_and_states_the_facts(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    body = "HEAD-" + "M" * 8000 + "-TAIL"
    preview = spiller.spill_for_planner("fs_read", "call-1", _envelope(body))
    assert preview is not None
    inner = _inner(preview)
    assert len(inner) <= spill_mod.PREVIEW_MAX_CHARS, len(inner)
    assert "HEAD-" in inner and "-TAIL" in inner, "预览必须保留头尾"
    assert spill_mod.result_id_of(inner), inner[:200]
    assert spill_mod.LOOKUP_TOOL_NAME in inner, "预览必须说明怎么回查"
    # 事实：原始/保存/截断/清洗
    assert f"原始 {len(body)} 字" in inner, inner[:400]
    assert "保存 " in inner and "未截断" in inner.replace("已截断", "未截断")
    assert "已清洗" in inner


def test_the_preview_stays_inside_the_planner_budget_for_six_big_results(tmp_path):
    """6×20000 字：planner 请求里每一条都只剩预览，全文一次都不出现。"""
    cfg = _cfg(tmp_path)
    registry = _six_round_registry()
    payloads = _run_stream_six(cfg, registry, spill=_spiller(cfg))
    joined = json.dumps(payloads[-1], ensure_ascii=False)
    for index in range(6):
        full = ("R%d-" % index) + ("Z" * 19980)
        assert full not in joined, f"第 {index} 条全文进了 planner"
    ids = spill_mod.result_ids_in(joined)
    assert len(ids) >= 6, ids
    # 配对骨架：每个 tool 消息都有一个带 tool_call_id 的 assistant 调用
    call_ids = {call["id"] for message in payloads[-1]
                if isinstance(message, dict) and message.get("tool_calls")
                for call in message["tool_calls"]}
    tool_ids = {message.get("tool_call_id") for message in payloads[-1]
                if isinstance(message, dict) and message.get("role") == "tool"}
    assert tool_ids and tool_ids <= call_ids, (tool_ids, call_ids)


def test_pending_call_arguments_survive_a_spill(tmp_path):
    """一轮多个待执行调用：溢出只动已进历史的 tool 正文，参数一个字节都不许变。"""
    cfg = _cfg(tmp_path)
    args_seen: list = []
    registry = _two_call_registry(args_seen)
    payloads = _run_stream_two_calls(cfg, registry, spill=_spiller(cfg))
    first_round = payloads[0]
    calls = [call for message in first_round if isinstance(message, dict)
             for call in (message.get("tool_calls") or ())]
    assert args_seen, "两个工具都必须真的执行"
    # 第二轮规划请求里，上一轮的调用参数仍是原文（没被 spill 改成 {}）
    second_round = json.dumps(payloads[-1], ensure_ascii=False)
    assert "needle-arguments" in second_round, second_round[:400]


def test_repeated_preview_is_idempotent(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    content = _envelope("HEAD" + "K" * 9000 + "TAIL")
    first = spiller.spill_for_planner("fs_read", "call-1", content)
    second = spiller.spill_for_planner("fs_read", "call-1", content)
    assert first == second, "同一结果重复预览必须逐字节一致"
    records = list(spill_mod.context_root(cfg, SESSION).rglob("*.json"))
    assert len(records) == 1, records
    stats = spiller.stats()
    assert stats["written"] == 1 and stats["reused"] == 1, stats


def test_two_concurrent_spills_do_not_overwrite_each_other(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    contents = [_envelope("FIRST" + "Q" * 8000), _envelope("SECOND" + "W" * 8000)]
    results: dict = {}

    def worker(index: int):
        results[index] = spiller.spill_for_planner(
            "fs_read", f"call-{index}", contents[index])

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    ids = {spill_mod.result_id_of(results[index]) for index in range(2)}
    assert len(ids) == 2, ids
    for result_id in ids:
        text = spiller.lookup(result_id, 0, 100)[0]
        assert "FIRST" in text or "SECOND" in text
    assert len(list(spill_mod.context_root(cfg, SESSION).rglob("*.json"))) == 2


def test_the_budget_pass_compacts_a_preview_without_inflating_it(tmp_path):
    """`_fit_planner_budget` 再压缩：预览只许变短，result_id 必须留着，配对不断。

    两条工具结果（预算只够压掉较早那条），这样真的走到第 1 步的"旧结果压缩"分支——
    只有一条工具消息时那一步按设计不碰最新结果，测不到本批新增的配合逻辑。
    """
    from pet.chat import providers as providers_mod

    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    first = spiller.spill_for_planner("fs_read", "call-1", _envelope("H" + "X" * 9000))
    second = spiller.spill_for_planner("fs_read", "call-2", _envelope("K" + "Y" * 9000))
    first_id = spill_mod.result_id_of(first)
    assert first_id and spill_mod.result_id_of(second)
    planner = [
        {"role": "system", "content": "系统提示"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "fs_read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": first},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c2", "type": "function",
             "function": {"name": "fs_read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": second},
    ]
    before = providers_mod._planner_total_chars(planner)
    bounded = providers_mod._fit_planner_budget(planner, max_chars=2200, spill=spiller)
    after = providers_mod._planner_total_chars(bounded)
    assert after <= 2200, (after, before)
    body = str(bounded[2]["content"])
    assert first_id in body, f"再压缩后仍要能回查（id 不许被抹掉）：{body[:200]}"
    assert len(body) < len(first), "再压缩只许变短"
    assert bounded[1]["tool_calls"][0]["id"] == "c1"
    assert bounded[3]["tool_calls"][0]["id"] == "c2"
    # 配对骨架：两条 tool 响应都还在，且仍对应各自的调用
    assert bounded[2]["tool_call_id"] == "c1"
    assert bounded[4]["tool_call_id"] == "c2"


def test_a_foreign_preview_shape_is_not_trusted(tmp_path):
    """看起来像预览的伪造文本：不许从中"凭空"得到一个可用的 id。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    fake = _envelope("【工具结果过大，已存为可回查记录】\nresult_id=ctx-deadbeef0000\n")
    # 不是我们发的记录 → 回查必须失败，而不是返回空正文冒充成功
    with pytest.raises(spill_mod.SpillError) as excinfo:
        spiller.lookup("ctx-deadbeef0000", 0, 100)
    assert excinfo.value.code == spill_mod.CODE_NOT_FOUND


# ---------------------------------------------------------------- 3. 回查


def _lookup_body(text: str) -> str:
    """回查正文（标记之间那一段）；事实行在标记外面。"""
    body = str(text or "")
    start = body.find(spill_mod.LOOKUP_BODY_START)
    end = body.find(spill_mod.LOOKUP_BODY_END)
    if start < 0 or end < 0:
        return ""
    return body[start + len(spill_mod.LOOKUP_BODY_START):end].strip("\n")


def _spilled(spiller, text, *, tool="fs_read", call="call-1"):
    preview = spiller.spill_for_planner(tool, call, _envelope(text))
    assert preview is not None
    return spill_mod.result_id_of(preview)


def test_lookup_reads_head_middle_and_tail(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    body = "HEAD|" + "M" * 6000 + "|TAIL"
    result_id = _spilled(spiller, body)

    head, code = spiller.lookup(result_id, 0, 8)
    assert code == "" and _lookup_body(head) == "HEAD|" + "M" * 3, (head, code)
    middle, code = spiller.lookup(result_id, 3000, 8)
    assert code == "" and _lookup_body(middle) == "M" * 8, (middle, code)
    tail, code = spiller.lookup(result_id, len(body) - 6, 6)
    assert code == "" and _lookup_body(tail).endswith("|TAIL"), (tail, code)
    assert "共 6010 字" in tail, tail


def test_lookup_reports_a_true_eof(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    body = "D" * 5000
    result_id = _spilled(spiller, body)
    text, code = spiller.lookup(result_id, 4990, 100)
    assert code == ""
    assert _lookup_body(text) == "D" * 10, text
    assert "已到末尾" in text, text
    # offset 超过内容长度：明确说"已到末尾"，不是静默空串
    beyond, code = spiller.lookup(result_id, 6000, 100)
    assert code == ""
    assert "已到末尾" in beyond and "5000" in beyond, beyond
    assert _lookup_body(beyond) == ""


@pytest.mark.parametrize("offset,limit", [
    (-1, 100), (0, -1), (0, 0), (1.5, 10), (0, 2.5), (True, 10), (0, False),
    ("0", 10), (0, "10"), (float("nan"), 10), (0, float("inf")),
    (10 ** 12, 10), (0, 10 ** 12),
])
def test_illegal_ranges_are_rejected_not_silently_accepted(tmp_path, offset, limit):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    result_id = _spilled(spiller, "S" * 5000)
    with pytest.raises(spill_mod.SpillError) as excinfo:
        spiller.lookup(result_id, offset, limit)
    assert excinfo.value.code == spill_mod.CODE_BAD_RANGE, (offset, limit, excinfo.value)


@pytest.mark.parametrize("bad_id", [
    "", "ctx-", "ctx-0123", "../ctx-0123456789ab",
    "ctx-0123456789ab/../../x", "C:/ctx-0123456789ab", "ctx-0123456789AB",
    "ctx-zzzzzzzzzzzz", "ctx-0123456789ab\n", 123, None, True,
])
def test_illegal_result_ids_are_rejected(tmp_path, bad_id):
    """形态非法 = **参数错**（`context_bad_result_id`），不是"没有这条记录"。

    两者混同会让"路径被当成 id"这类越权尝试看起来像一次普通 miss，也让守卫是否真的
    生效变得不可观测：`is_result_id` 一旦被放宽，用例必须能红。
    """
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    with pytest.raises(spill_mod.SpillError) as excinfo:
        spiller.lookup(bad_id, 0, 10)
    assert excinfo.value.code == spill_mod.CODE_BAD_ID, (bad_id, excinfo.value)
    # 形态合法、只是确实不存在 → 才走 NOT_FOUND
    with pytest.raises(spill_mod.SpillError) as missing:
        spiller.lookup("ctx-0123456789ab", 0, 10)
    assert missing.value.code == spill_mod.CODE_NOT_FOUND


def test_lookup_never_reveals_whether_a_foreign_record_exists(tmp_path):
    """别的会话/别的实例有同名 id 时，回查必须与"根本不存在"完全同形的失败。"""
    cfg_a = _cfg(tmp_path, "a")
    cfg_b = _cfg(tmp_path, "b", instance="slot-7")
    other = _spiller(cfg_a, session_id="sess-other")
    foreign_id = _spilled(other, "F" * 9000)

    mine = _spiller(cfg_a, session_id=SESSION)
    with pytest.raises(spill_mod.SpillError) as not_found:
        mine.lookup(foreign_id, 0, 10)
    assert not_found.value.code == spill_mod.CODE_NOT_FOUND
    with pytest.raises(spill_mod.SpillError) as missing:
        mine.lookup("ctx-000000000000", 0, 10)
    assert str(missing.value) == str(not_found.value), "文案不许泄露'存在但无权'"

    other_instance = _spiller(cfg_b, session_id="sess-other")
    other_instance.bind_workspace("ws-1")
    with pytest.raises(spill_mod.SpillError) as excinfo:
        other_instance.lookup(foreign_id, 0, 10)
    assert excinfo.value.code == spill_mod.CODE_NOT_FOUND


def test_a_changed_workspace_refuses_the_lookup(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg, workspace="ws-old")
    result_id = _spilled(spiller, "G" * 9000)
    fresh = _spiller(cfg, workspace="ws-new")
    with pytest.raises(spill_mod.SpillError) as excinfo:
        fresh.lookup(result_id, 0, 10)
    assert excinfo.value.code == spill_mod.CODE_WORKSPACE_CHANGED


def test_corrupt_unknown_and_oversize_records_fail_explicitly(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    result_id = _spilled(spiller, "H" * 9000)
    path = next(spill_mod.context_root(cfg, SESSION).rglob(f"{result_id}.json"))

    path.write_text("{不是 JSON", encoding="utf-8")
    with pytest.raises(spill_mod.SpillError) as corrupt:
        spiller.lookup(result_id, 0, 10)
    assert corrupt.value.code == spill_mod.CODE_CORRUPT

    path.write_text(json.dumps({"version": 99, "result_id": result_id}), encoding="utf-8")
    with pytest.raises(spill_mod.SpillError) as unsupported:
        spiller.lookup(result_id, 0, 10)
    assert unsupported.value.code == spill_mod.CODE_UNSUPPORTED

    path.write_bytes(b"x" * (spill_mod.MAX_FILE_BYTES + 1024))
    with pytest.raises(spill_mod.SpillError) as oversize:
        spiller.lookup(result_id, 0, 10)
    assert oversize.value.code == spill_mod.CODE_OVERSIZE


def test_a_write_failure_falls_back_to_the_old_truncation(tmp_path, monkeypatch):
    """写盘失败：不阻断工具回合、不假装可回查——退回既有有界截断。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    monkeypatch.setattr(spill_mod, "_write_record", lambda *a, **k: False)
    content = _envelope("W" * 9000)
    assert spiller.spill_for_planner("fs_read", "call-1", content) is None
    assert spiller.stats()["failed"] == 1
    # 未落盘 ⇒ 也没有可回查的 id
    with pytest.raises(spill_mod.SpillError):
        spiller.lookup("ctx-000000000000", 0, 10)


def test_records_are_bounded_per_turn(tmp_path):
    """按**真实**上限写满再越一条：到顶就拒绝新溢出，文件数不许涨过上限。

    不用 monkeypatch 改小上限——那会把"上限检查本身失效"这条缺陷一起掩盖掉。
    """
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    limit = spill_mod.MAX_RECORDS_PER_TURN
    kept = []
    for index in range(limit + 2):
        preview = spiller.spill_for_planner(
            "fs_read", f"call-{index}", _envelope(f"R{index:04d}" + "Y" * 8000))
        if preview is not None:
            kept.append(spill_mod.result_id_of(preview))
    records = list(spill_mod.context_root(cfg, SESSION).rglob("*.json"))
    assert len(records) == limit, (len(records), limit)
    assert len(kept) == limit, len(kept)
    assert spiller.stats()["dropped"] >= 2, spiller.stats()


# ---------------------------------------------------------------- 4. 清洗与隔离


def test_credentials_and_absolute_paths_never_reach_disk_preview_or_lookup(tmp_path):
    secret = "sk-live-abcdef0123456789abcdef"
    absolute = str(Path(tmp_path).resolve() / "private" / "notes.txt").replace("\\", "/")
    body = ("行首正常内容\n"
            f"token={secret}\n"
            f"路径={absolute}\n" + "Z" * 5000)
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    preview = spiller.spill_for_planner(
        "fs_read", "call-1", _envelope(body), roots=())
    assert preview is not None
    result_id = spill_mod.result_id_of(preview)
    path = next(spill_mod.context_root(cfg, SESSION).rglob(f"{result_id}.json"))
    on_disk = path.read_text(encoding="utf-8")
    for haystack, label in ((preview, "预览"), (on_disk, "落盘"), (spiller.lookup(result_id, 0, spill_mod.MAX_LOOKUP_CHARS)[0], "回查")):
        assert secret not in haystack, f"{label}泄露了凭据"
        assert absolute not in haystack, f"{label}泄露了绝对路径"
    assert "已清洗" in preview
    assert "[已隐去凭据" in on_disk or "[绝对路径]" in on_disk


def test_a_truncated_saved_copy_says_so_and_matches_the_lookup(tmp_path, monkeypatch):
    """保存被容量截断时：文案说"已截断"，回查长度必须等于**保存**长度。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    monkeypatch.setattr(spill_mod, "MAX_SAVED_CHARS", 2000)
    body = "H" + "L" * 20000
    preview = spiller.spill_for_planner("fs_read", "call-1", _envelope(body))
    assert preview is not None
    inner = _inner(preview)
    assert "已截断" in inner and "保存 2000 字" in inner, inner[:300]
    result_id = spill_mod.result_id_of(inner)
    text, code = spiller.lookup(result_id, 0, spill_mod.MAX_LOOKUP_CHARS)
    assert code == ""
    assert "共 2000 字" in text or "2000 字" in text, text[-200:]


# ---------------------------------------------------------------- 5. 装配与生命周期


def test_prepare_turn_installs_the_spiller_and_the_lookup_tool_for_the_assistant(
        tmp_path):
    cfg = _cfg(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="读个大文件")
    assert plan.spill is not None
    assert getattr(plan.provider_config, "spill", None) is plan.spill
    names = [tool.name for tool in getattr(plan.runtime, "plan_tools", ()) or ()]
    assert spill_mod.LOOKUP_TOOL_NAME in names, names


def test_plain_chat_roleplay_and_tools_off_get_no_spill_at_all(tmp_path):
    # 工具关闭：助手也没有
    cfg_off = _cfg(tmp_path, "off", tools=False)
    plan_off = asst_turn.prepare_turn(cfg_off, user_text="在吗")
    assert plan_off.spill is None
    assert getattr(plan_off.provider_config, "spill", None) is None
    assert not (spill_mod.context_root(cfg_off) or Path(".")).exists()

    # 角色扮演 / 普通 AI：命名空间不同 → 连路径都没有
    cfg = _cfg(tmp_path, "role")
    chat_session = asst_session.store(cfg).create("shenshen", "p", "角色人设")
    plan_role = asst_turn.prepare_turn(
        cfg, user_text="角色在说话", session=chat_session)
    assert plan_role.spill is None
    assert getattr(plan_role.provider_config, "spill", None) is None
    # 装配点是拿**会话自己的 character_id** 来判的（与 prepare_turn 一致）：
    assert spill_mod.make_spiller(
        cfg, session_id=chat_session.session_id, turn_id="t-role",
        character_id=chat_session.character_id) is None
    # 入参自己就说是别的命名空间时，纯函数层也必须拒
    assert spill_mod.make_spiller(
        cfg, session_id=SESSION, turn_id="t-role", character_id="shenshen") is None
    # 角色回合没有产生任何助手目录
    assert not spill_mod.context_root(cfg, chat_session.session_id).exists()


def test_deleting_a_session_only_clears_its_own_context(tmp_path):
    cfg = _cfg(tmp_path)
    keep = _spiller(cfg, session_id="sess-keep")
    drop = _spiller(cfg, session_id="sess-drop")
    keep_id = _spilled(keep, "K" * 9000)
    drop_id = _spilled(drop, "D" * 9000)
    other_instance = _cfg(tmp_path, "other", instance="slot-7")
    remote = _spiller(other_instance, session_id="sess-drop")
    remote_id = _spilled(remote, "R" * 9000)

    assert spill_mod.delete_session_context(cfg, "sess-drop") is True

    assert not spill_mod.context_root(cfg, "sess-drop").exists()
    assert spill_mod.context_root(cfg, "sess-keep").is_dir()
    assert keep.lookup(keep_id, 0, 10)[0]
    with pytest.raises(spill_mod.SpillError):
        drop.lookup(drop_id, 0, 10)
    # 另一个实例同 ID 的记录一个都不许动
    assert remote.lookup(remote_id, 0, 10)[0]
    # 非法会话 id 不许当路径用
    assert spill_mod.delete_session_context(cfg, "../etc") is False


def test_the_provider_request_is_untouched_without_the_spill_hook(tmp_path):
    """没有 spill 钩子时（普通 AI/角色/工具关闭），planner 正文与旧行为一致。"""
    cfg = _cfg(tmp_path)
    registry = _outcome_registry(ToolOutcome(_envelope("B" * 9000)))
    with_hook = _run_stream_once(cfg, registry, spill=_spiller(cfg))
    without = _run_stream_once(cfg, registry, spill=None)
    with_body = [message for message in with_hook[-1] if message.get("role") == "tool"][0]
    plain_body = [message for message in without[-1] if message.get("role") == "tool"][0]
    assert spill_mod.result_id_of(with_body["content"])
    assert not spill_mod.result_id_of(plain_body["content"])
    assert len(plain_body["content"]) > len(with_body["content"])


# ---------------------------------------------------------------- providers seam


class _ScriptedProvider:
    """只替换网络：`_open` 回脚本字节，其余（工具循环/预算/信封）都是生产代码。"""

    def __init__(self, planner_bodies, on_planner=None):
        from pet.chat.providers import OpenAICompatibleProvider

        self.planner_bodies = list(planner_bodies)
        self.planner_payloads: list = []
        self.answer_calls = 0
        self.on_planner = on_planner
        provider = OpenAICompatibleProvider()
        outer = self

        class _Resp:
            def __init__(self, body: bytes) -> None:
                self._body = body
                self._pos = 0
                self.status = 200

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

        def _open(payload, config, accept, on_submit=None):
            if on_submit is not None:
                on_submit()
            if accept == "text/event-stream":
                outer.answer_calls += 1
                event = {"choices": [{"delta": {"content": "答完"},
                                      "finish_reason": "stop"}]}
                body = ("data: " + json.dumps(event, ensure_ascii=False)
                        + "\n\ndata: [DONE]\n\n").encode("utf-8")
                return _Resp(body)
            outer.planner_payloads.append(json.loads(json.dumps(payload["messages"])))
            message = None
            if outer.on_planner is not None:
                message = outer.on_planner(outer.planner_payloads[-1],
                                           len(outer.planner_payloads))
            if message is None:
                message = outer.planner_bodies.pop(0) if outer.planner_bodies else {
                    "content": "", "tool_calls": []}
            return _Resp(json.dumps({"choices": [{"message": message}]},
                                    ensure_ascii=False).encode("utf-8"))

        provider._open = _open
        self.provider = provider


def _provider_config(cfg, *, max_rounds=3):
    provider_config = cfg.chat_settings().active_config
    provider_config.agent = agent_tools_mod.AgentRuntime(max_rounds=max_rounds)
    return provider_config


def _drain(provider, config):
    import threading as _threading

    parts = []
    for item in provider.stream(
            [{"role": "user", "content": "读个大文件"}], config, _threading.Event()):
        if isinstance(item, str):
            parts.append(item)
    return "".join(parts)


def _outcome_registry(outcome):
    def handler(_args):
        return outcome

    return ToolRegistry([ToolSpec(
        "fs_read", "读文件", {"type": "object", "properties": {}}, handler,
        timeout_s=30.0, idempotent=True)])


def _run_stream_once(cfg, registry, *, spill):
    original = agent_tools_mod.build_registry
    agent_tools_mod.build_registry = lambda config: registry
    try:
        scripted = _ScriptedProvider([
            {"content": "", "tool_calls": [{
                "id": "call_read_1", "type": "function",
                "function": {"name": "fs_read", "arguments": "{}"}}]},
            {"content": "", "tool_calls": []},
        ])
        config = _provider_config(cfg)
        if spill is not None:
            config.spill = spill
        _drain(scripted.provider, config)
        return scripted.planner_payloads
    finally:
        agent_tools_mod.build_registry = original


def _six_round_registry():
    calls = {"n": 0}

    def handler(_args):
        index = calls["n"]
        calls["n"] += 1
        return ToolOutcome(_envelope(("R%d-" % index) + ("Z" * 19980)))

    return ToolRegistry([ToolSpec(
        "fs_read", "读文件", {"type": "object", "properties": {}}, handler,
        timeout_s=30.0, idempotent=True)])


def _run_stream_six(cfg, registry, *, spill):
    original = agent_tools_mod.build_registry
    agent_tools_mod.build_registry = lambda config: registry
    try:
        rounds = []
        for index in range(6):
            rounds.append({"content": "", "tool_calls": [{
                "id": f"call_{index}", "type": "function",
                "function": {"name": "fs_read", "arguments": "{}"}}]})
        rounds.append({"content": "", "tool_calls": []})
        scripted = _ScriptedProvider(rounds)
        config = _provider_config(cfg, max_rounds=8)
        config.spill = spill
        _drain(scripted.provider, config)
        return scripted.planner_payloads
    finally:
        agent_tools_mod.build_registry = original


def _two_call_registry(args_seen):
    def handler(args):
        args_seen.append(dict(args))
        return ToolOutcome(_envelope("needle-arguments " + "T" * 9000))

    return ToolRegistry([ToolSpec(
        "fs_read", "读文件",
        {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        handler, timeout_s=30.0, idempotent=True)])


def _run_stream_two_calls(cfg, registry, *, spill):
    original = agent_tools_mod.build_registry
    agent_tools_mod.build_registry = lambda config: registry
    try:
        scripted = _ScriptedProvider([
            {"content": "", "tool_calls": [
                {"id": "call_a", "type": "function",
                 "function": {"name": "fs_read", "arguments": "{\"path\": \"needle-arguments-a\"}"}},
                {"id": "call_b", "type": "function",
                 "function": {"name": "fs_read", "arguments": "{\"path\": \"needle-arguments-b\"}"}},
            ]},
            {"content": "", "tool_calls": []},
        ])
        config = _provider_config(cfg)
        config.spill = spill
        _drain(scripted.provider, config)
        return scripted.planner_payloads
    finally:
        agent_tools_mod.build_registry = original


# ---------------------------------------------------------------- 回查工具（模型面）


def test_the_lookup_tool_returns_the_requested_slice(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    body = "HEAD|" + "M" * 6000 + "|TAIL"
    result_id = _spilled(spiller, body)
    registry = ToolRegistry(list(spill_mod.lookup_tools(spiller)))
    outcome = registry.run(spill_mod.LOOKUP_TOOL_NAME,
                           {"result_id": result_id, "offset": 3000, "limit": 8})
    assert outcome.ok is True, outcome.text
    assert outcome.code == ""
    assert _lookup_body(outcome.text) == "M" * 8, outcome.text


def test_the_lookup_tool_fails_explicitly_and_never_fakes_an_empty_body(tmp_path):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    result_id = _spilled(spiller, "S" * 5000)
    registry = ToolRegistry(list(spill_mod.lookup_tools(spiller)))
    for args, expected in (
        ({"result_id": result_id, "offset": -1}, spill_mod.CODE_BAD_RANGE),
        ({"result_id": result_id, "limit": 10 ** 9}, spill_mod.CODE_BAD_RANGE),
        ({"result_id": "../../etc/passwd", "offset": 0}, spill_mod.CODE_BAD_ID),
        ({"result_id": "ctx-000000000000", "offset": 0}, spill_mod.CODE_NOT_FOUND),
    ):
        outcome = registry.run(spill_mod.LOOKUP_TOOL_NAME, dict(args))
        assert outcome.ok is False, (args, outcome.text)
        assert outcome.code == expected, (args, outcome.code)
        assert spill_mod.LOOKUP_BODY_START not in outcome.text, "失败不许伪造正文"


def test_the_lookup_tool_rejects_wrong_types_at_the_registry_contract(tmp_path):
    """字符串/bool 形态的 offset 连 handler 都到不了（入参契约先拒），不会静默按 0 算。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    result_id = _spilled(spiller, "S" * 5000)
    registry = ToolRegistry(list(spill_mod.lookup_tools(spiller)))
    for args in ({"result_id": result_id, "offset": "0"},
                 {"result_id": result_id, "limit": "4000"},
                 {"result_id": result_id, "offset": True},
                 {"result_id": result_id, "offset": 1.5}):
        outcome = registry.run(spill_mod.LOOKUP_TOOL_NAME, dict(args))
        assert outcome.ok is False and outcome.code, (args, outcome.code)
        assert spill_mod.LOOKUP_BODY_START not in outcome.text


# ---------------------------------------------------------------- 五个最脆弱假设
#
# 合同要求：交付前自找最脆弱的五个假设，各写一条反例。下面每条都写明"假设"与
# "为什么它会碎"，并有对应的机器判定。

def test_assumption_1_a_preview_shaped_text_can_grant_access(tmp_path):
    """假设 1：**看起来像预览**的文本就等于一条可回查的记录。

    会碎在：工具结果（网页、文件正文、模型自己写的内容）完全可以长成
    「【工具结果过大…】result_id=ctx-…」的样子；如果回查只按文本里的 id 认账，
    就等于让不可信内容伪造一个读取权限。
    """
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    fabricated = _envelope(
        spill_mod.SPILL_HEAD + "\nresult_id=ctx-ffffffffffff\n原始 99999 字")
    # 伪造文本可以被"再压缩"（那只是文本），但**不会**因此产生记录
    assert spill_mod.result_id_of(spiller.compact_marker(fabricated) or "") == \
        "ctx-ffffffffffff"
    with pytest.raises(spill_mod.SpillError) as excinfo:
        spiller.lookup("ctx-ffffffffffff", 0, 100)
    assert excinfo.value.code == spill_mod.CODE_NOT_FOUND
    assert not list(spill_mod.context_root(cfg, SESSION).rglob("*.json"))


def test_assumption_2_model_arguments_are_always_native_json_ints(tmp_path):
    """假设 2：模型给的 `offset/limit` 一定是 JSON 整数。

    会碎在：模型经常把数字写成字符串（`"0"`）、给浮点（`1.5`）、给 bool；若把它们
    直接 `int()` 折一下，就会"静默按 0 算"，用户以为读到了别的段。
    """
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    result_id = _spilled(spiller, "H" + "M" * 6000)
    for bad in ("0", 1.5, True, False, float("nan"), float("inf"), None, [], {}):
        with pytest.raises(spill_mod.SpillError) as excinfo:
            spiller.lookup(result_id, bad, 10)
        assert excinfo.value.code == spill_mod.CODE_BAD_RANGE, bad
    for bad_limit in ("8", 8.0, True, float("nan"), 0, -1):
        with pytest.raises(spill_mod.SpillError) as excinfo:
            spiller.lookup(result_id, 0, bad_limit)
        assert excinfo.value.code == spill_mod.CODE_BAD_RANGE, bad_limit


def test_assumption_3_sanitizing_never_changes_the_length(tmp_path):
    """假设 3：清洗是等长的，所以"原文偏移"可以直接当"保存偏移"。

    会碎在：`sk-…`/`AKIA…` 会被换成更长的占位符（`[已隐去凭据:sk]`），绝对路径换成
    `[绝对路径]`。偏移与 `保存 N 字` 必须**都按清洗后的内容**算，否则回查会错位、
    甚至把清洗掉的片段切一半出来。
    """
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    secret = "sk-live-0123456789abcdef0123"
    # 真实的凭据总是出现在 `token=`/引号/空白之后（贴着字母的 `AAAsk-…` 不是密钥形态）
    body = "AAA\ntoken=" + secret + "\nBBB" + "Z" * 6000
    result_id = _spilled(spiller, body)
    record = next(spill_mod.context_root(cfg, SESSION).rglob(f"{result_id}.json"))
    payload = json.loads(record.read_text(encoding="utf-8"))
    assert payload["saved_chars"] == len(payload["text"])
    assert len(payload["text"]) != len(body), "清洗一定会改变长度（这条假设本来就不成立）"
    # 整段回查拼起来必须等于保存内容本身（偏移一致，不错位）
    pieces, cursor = [], 0
    while cursor < payload["saved_chars"]:
        text, code = spiller.lookup(result_id, cursor, 1000)
        assert code == ""
        pieces.append(_lookup_body(text))
        cursor += 1000
    assert "".join(pieces) == payload["text"]


def test_assumption_4_writing_always_succeeds(tmp_path, monkeypatch):
    """假设 4：溢出写盘一定成功（目录可写、空间够）。

    会碎在：只读配置目录、磁盘满、杀毒软件锁文件。写不进去时**必须**退回旧的
    有界截断，且工具结果的 `ok/code` 一个字都不许变——不能因为"记不下"就说工具失败。
    """
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    monkeypatch.setattr(spill_mod, "_write_record", lambda *a, **k: False)
    registry = _outcome_registry(ToolOutcome(_envelope("B" * 9000), True, code=""))
    payloads = _run_stream_once(cfg, registry, spill=spiller)
    tool_messages = [m for m in payloads[-1] if m.get("role") == "tool"]
    assert tool_messages
    body = str(tool_messages[0]["content"])
    assert not spill_mod.result_id_of(body), "没写成就不能声称可回查"
    assert "B" * 9000 in body, "退回旧路径：原文照旧进 planner（由预算层截断）"
    assert spiller.stats()["failed"] >= 1


def test_assumption_5_two_results_never_arrive_at_the_same_time(tmp_path):
    """假设 5：同一回合的两个结果不会同时溢出。

    会碎在：并行工具调用/重试都可能在两个线程里同时落盘。上限检查、"同 id 复用"、
    清理旧回合这三步必须在一把锁里，否则两个结果会互相覆盖或把对方删掉。
    """
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    monkeypatch_limit = 2
    original = spill_mod.MAX_RECORDS_PER_TURN
    spill_mod.MAX_RECORDS_PER_TURN = monkeypatch_limit
    try:
        ids: list = []
        lock = threading.Lock()

        def worker(index: int):
            preview = spiller.spill_for_planner(
                "fs_read", f"call-{index}", _envelope(f"C{index}-" + "P" * 8000))
            with lock:
                ids.append(spill_mod.result_id_of(preview or ""))

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)

        stored = list(spill_mod.context_root(cfg, SESSION).rglob("*.json"))
        assert len(stored) <= monkeypatch_limit, stored
        # 落盘的那几条必须每一份都完整、且能被自己 id 读回
        for record in stored:
            payload = json.loads(record.read_text(encoding="utf-8"))
            assert payload["text"].endswith("P" * 100)
            text, code = spiller.lookup(payload["result_id"], 0, 100)
            assert code == "" and _lookup_body(text).startswith("C")
        # 被上限挡掉的那些**没有**假装成功（preview 为空）
        assert ids.count("") >= len(ids) - monkeypatch_limit
    finally:
        spill_mod.MAX_RECORDS_PER_TURN = original


def test_the_lookup_tool_is_registered_whenever_the_spill_is_installed(tmp_path):
    """不变量：**有预览就必须有回查工具**（否则预览等于把内容丢进黑洞）。

    注册表只在 `runtime.plan_path` 非空时挂 `plan_tools`（`agent_registry` 的既有判据）。
    这条用真实注册表核对"两边同时在场"，而不是只看 `plan_tools` 元组。
    """
    cfg = _cfg(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="读个大文件")
    names = [tool.name for tool in agent_tools_mod.agent_registry(plan.runtime).tools]
    if plan.spill is not None:
        assert spill_mod.LOOKUP_TOOL_NAME in names, names


def test_a_missing_ledger_landing_disables_the_spill_instead_of_orphan_previews(
        tmp_path, monkeypatch):
    """退化路径：账本落点装配失败（注册表不会挂 plan_tools）时，溢出必须一起关掉。

    否则模型会拿到"有 result_id、却调不到回查工具"的预览——比不溢出更糟。
    """
    from pet.assistant import plan as asst_plan

    def boom(*_args, **_kwargs):
        raise RuntimeError("plan face broken")

    monkeypatch.setattr(asst_plan, "plan_face", boom)
    cfg = _cfg(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="读个大文件")
    assert plan.plan_path is None
    assert plan.spill is None, "没有落点就不许溢出（否则预览无法回查）"
    assert getattr(plan.provider_config, "spill", None) is None
    names = [tool.name for tool in agent_tools_mod.agent_registry(plan.runtime).tools]
    assert spill_mod.LOOKUP_TOOL_NAME not in names, names


# ---------------------------------------------------------------- 输入健壮性（§8 边界）


def test_a_lone_surrogate_body_falls_back_instead_of_raising(tmp_path):
    """正文里有孤立代理字符（utf-8 编不出来）：写盘失败 → 退回旧路径，绝不抛给工具回合。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    body = "S" * 5000 + "\ud800"
    assert spiller.spill_for_planner("fs_read", "call-1", _envelope(body)) is None
    assert spiller.stats()["failed"] == 1, spiller.stats()


def test_a_non_utf8_record_file_reads_as_corrupt_not_a_crash(tmp_path):
    """记录文件被手改成非 UTF-8 字节：明确报"损坏"，不许抛解码异常。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    result_id = _spilled(spiller, "X" * 9000)
    path = next(spill_mod.context_root(cfg, SESSION).rglob(f"{result_id}.json"))
    path.write_bytes(b"\xff\xfe\x00broken")
    with pytest.raises(spill_mod.SpillError) as excinfo:
        spiller.lookup(result_id, 0, 10)
    assert excinfo.value.code == spill_mod.CODE_CORRUPT


# ================================================================ 返工 R1–R6
#
# 逐条对应 `.scratch/assistant-45-completion/K9A2-REWORK-CONTRACT.md`。前缀 `r1_`…`r6_`
# 便于主线按条复跑；每条反例都先红后绿（红证据见 `K9A2-DS-REPORT.md`）。


# ---------------------------------------------------------------- R1：回查结果永不二次溢出
#
# 实测缺陷：`DEFAULT_LOOKUP_CHARS == SPILL_THRESHOLD_CHARS == 4000`，而回查输出 = 头部 + 标记
# + 正文（约 4130 字），于是模型照抄预览里给出的
# `context_lookup(result_id=…, offset=0, limit=4000)` 拿回来的**又是一条新预览**：精确内容
# 永远进不了 planner，还白写一条记录、多花一个 result_id。


def _lookup_advert_re():
    """预览里那行回查说明（逐字照抄用的参数就在里面）。"""
    return re.compile(
        re.escape(spill_mod.LOOKUP_TOOL_NAME)
        + r'\(result_id="(ctx-[0-9a-f]{12})", offset=(\d+), limit=(\d+)\)')


def _tool_bodies(payload, call_id):
    return [str(message.get("content"))
            for message in payload
            if isinstance(message, dict) and message.get("role") == "tool"
            and message.get("tool_call_id") == call_id]


def _record_paths(cfg, session_id=SESSION):
    root = spill_mod.context_root(cfg, session_id)
    if root is None or not root.is_dir():
        return []
    return sorted(str(path) for path in root.rglob("*.json"))


def test_r1_the_lookup_tool_result_is_never_spilled_again(tmp_path):
    """按**工具名**豁免（不是按长度）：回查自己的输出多大都不许再变成预览。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    big = _envelope("L" * 30000)
    for name in (spill_mod.LOOKUP_TOOL_NAME,
                 spill_mod.LOOKUP_TOOL_NAME.upper(),
                 f" {spill_mod.LOOKUP_TOOL_NAME}\t"):
        assert spiller.spill_for_planner(name, "call-1", big) is None, name
    # 空名/未知工具**不许**借这条豁免绕过阈值（否则溢出闸就被一个空名字关掉了）
    for name in ("", "   ", None, "fs_read", "unknown_tool"):
        assert spiller.spill_for_planner(name, "call-2", big) is not None, name
    assert spiller.stats()["written"] == 1, spiller.stats()
    # 三个数必须自洽：预览文案给出的默认 limit 自己必须是合法 limit（≤ 硬上限、≥ 1）
    assert 1 <= spill_mod.DEFAULT_LOOKUP_CHARS <= spill_mod.MAX_LOOKUP_CHARS


def test_r1_copying_the_preview_command_verbatim_reaches_the_planner(tmp_path):
    """端到端（生产 `_tool_rounds` + 真实回查工具）：照抄预览参数 → planner 拿到正文。

    三条断言就是合同的硬指标：含真实片段、不含 `SPILL_HEAD`、磁盘记录数不增加。
    """
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    sentinel = "MIDDLE-SENTINEL-R1"
    body = "HEAD-LINE\n" + "a" * 900 + sentinel + "\n" + "b" * 18000 + "\nTAIL-LINE"
    registry = ToolRegistry([
        ToolSpec("fs_read", "读文件", {"type": "object", "properties": {}},
                 lambda _args: ToolOutcome(_envelope(body)),
                 timeout_s=30.0, idempotent=True),
        *spill_mod.lookup_tools(spiller),
    ])
    advert: dict = {}

    def on_planner(messages, round_no):
        if round_no == 1:
            return {"content": "", "tool_calls": [{
                "id": "call_read_1", "type": "function",
                "function": {"name": "fs_read", "arguments": "{}"}}]}
        if round_no == 2:
            preview = "\n".join(str(message.get("content") or "") for message in messages
                                if isinstance(message, dict) and message.get("role") == "tool")
            match = _lookup_advert_re().search(preview)
            assert match, preview[:400]
            # 逐字照抄：id / offset / limit 全部来自预览原文，一个数都不许自己改
            advert["args"] = {"result_id": match.group(1),
                              "offset": int(match.group(2)),
                              "limit": int(match.group(3))}
            advert["records_before"] = _record_paths(cfg)
            return {"content": "", "tool_calls": [{
                "id": "call_lookup_1", "type": "function",
                "function": {"name": spill_mod.LOOKUP_TOOL_NAME,
                             "arguments": json.dumps(advert["args"])}}]}
        return {"content": "", "tool_calls": []}

    payloads = _run_stream_with(cfg, registry, spill=spiller, on_planner=on_planner)

    assert advert["args"]["limit"] == spill_mod.DEFAULT_LOOKUP_CHARS, advert
    assert advert["args"]["offset"] == 0, advert
    bodies = _tool_bodies(payloads[-1], "call_lookup_1")
    assert bodies, "回查结果没有进 planner"
    lookup_body = bodies[0]
    assert sentinel in lookup_body, lookup_body[:400]
    assert spill_mod.SPILL_HEAD not in lookup_body, "回查结果又被换成预览了"
    assert "【结果回查】" in lookup_body, lookup_body[:200]
    assert _record_paths(cfg) == advert["records_before"], "回查不该再写一条记录"
    assert len(advert["records_before"]) == 1, advert["records_before"]


# ---------------------------------------------------------------- R2：写成功 ⇔ 可读
#
# 实测缺陷：`_cap_saved` 按 `len(body.encode("utf-8"))` 判 512KB，落盘却是
# `json.dumps(payload)`——控制字符膨胀成 `\uXXXX`（6 字节/字），120000 个 `\x00` 写出
# 720189 字节 > 524288，回查直接 `context_oversize`。工具读二进制/异常文本就能造出来。


def test_r2_every_written_record_can_be_read_back(tmp_path):
    """五类字符各一条：**本模块说"已保存"就必须读得回来**（写成功 ⇔ 可读）。

    拒写是允许的（fail-soft 退回旧路径），但那时不许留下任何读不回来的文件；
    也不再允许 `context_oversize`。
    """
    cases = {
        "control": "\x00" * 120000,
        "cjk": "汉字正文" * 30000,
        "quotes": '"\\' * 60000,
        "emoji": "\U0001f41f" * 120000,
        "surrogate": "S" * 5000 + "\ud800",
    }
    written = []
    for name, body in cases.items():
        cfg = _cfg(tmp_path, name)
        spiller = _spiller(cfg)
        preview = spiller.spill_for_planner("fs_read", "call-1", _envelope(body))
        records = _record_paths(cfg)
        if preview is None:
            assert not records, (name, records)
            assert spiller.stats()["failed"] >= 1, (name, spiller.stats())
            continue
        assert len(records) == 1, (name, records)
        size = Path(records[0]).stat().st_size
        assert size <= spill_mod.MAX_FILE_BYTES, (name, size)
        payload = json.loads(Path(records[0]).read_text(encoding="utf-8"))
        assert payload["saved_chars"] == len(payload["text"]), name
        result_id = payload["result_id"]
        pieces, cursor = [], 0
        while cursor < payload["saved_chars"]:
            text, code = spiller.lookup(result_id, cursor, spill_mod.MAX_LOOKUP_CHARS)
            assert code != spill_mod.CODE_OVERSIZE, (name, code)
            assert code == "", (name, cursor, code)
            assert spill_mod.LOOKUP_BODY_START in text, (name, text[:200])
            pieces.append(_lookup_body(text))
            cursor += spill_mod.MAX_LOOKUP_CHARS
        assert "".join(pieces) == payload["text"], name
        written.append(name)
    assert {"control", "cjk", "quotes", "emoji"} <= set(written), written


def test_r2_the_turn_budget_is_counted_in_bytes_not_characters(tmp_path):
    """回合上限必须与文件大小**同口径**：字节 + 字符混算会让回合超写到名义上限之外。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    written = 0
    for index in range(spill_mod.MAX_RECORDS_PER_TURN):
        # 前缀而不是后缀：后缀会被字符上限裁掉，几条变成同一份内容（同 id 复用）
        if spiller.spill_for_planner(
                "fs_read", f"call-{index}", _envelope(f"{index:02d}" + "\x00" * 120000)):
            written += 1
    assert written >= 1, spiller.stats()
    records = _record_paths(cfg)
    total = sum(Path(path).stat().st_size for path in records)
    assert total <= spill_mod.MAX_TURN_BYTES, (total, spill_mod.MAX_TURN_BYTES)
    assert len(records) < spill_mod.MAX_RECORDS_PER_TURN, records
    assert spiller.stats()["dropped"] >= 1, spiller.stats()
    for path in records:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        text, code = spiller.lookup(payload["result_id"], 0, 16)
        assert code == "", (path, code)
        assert _lookup_body(text), path


# ---------------------------------------------------------------- R3：`.tmp` 残留
#
# 实测缺陷：写失败后回合目录里留着 `.ctx-*.json.*.tmp`；`_turn_records` 按"不以点开头"
# 过滤 → 不计容量；`delete_session_context` 因 `rmdir` 失败返回 False，文件全留着。


def test_r3_a_failed_write_leaves_no_temp_file_behind(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(spill_mod.os, "replace", boom)
    assert spiller.spill_for_planner("fs_read", "call-1", _envelope("W" * 9000)) is None
    assert spiller.stats()["failed"] == 1, spiller.stats()
    folder = spill_mod.context_root(cfg, SESSION) / TURN
    leftovers = sorted(item.name for item in folder.iterdir()) if folder.is_dir() else []
    assert leftovers == [], leftovers


def test_r3_a_temp_file_that_cannot_be_deleted_does_not_raise(tmp_path, monkeypatch):
    """连临时文件都删不掉时也不许抛：写失败只让这一次退回旧路径。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    def locked(*_args, **_kwargs):
        raise OSError("locked by antivirus")

    monkeypatch.setattr(spill_mod.os, "replace", boom)
    monkeypatch.setattr(Path, "unlink", locked)
    assert spiller.spill_for_planner("fs_read", "call-1", _envelope("W" * 9000)) is None
    assert spiller.stats()["failed"] == 1, spiller.stats()


def test_r3_temp_residue_is_counted_and_the_session_still_deletes(tmp_path):
    """残留（进程被杀留下的）必须计入回合容量，且删会话时真的清空并 `rmdir`。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    result_id = _spilled(spiller, "K" * 9000)
    folder = spill_mod.context_root(cfg, SESSION) / TURN
    residue = folder / f".{result_id}.json.999.888.tmp"
    residue.write_text("x" * 4096, encoding="utf-8")

    counted = spill_mod._turn_bytes(folder)
    assert counted >= 4096, counted
    assert counted >= residue.stat().st_size + 9000, counted

    assert spill_mod.delete_session_context(cfg, SESSION) is True
    assert not spill_mod.context_root(cfg, SESSION).exists(), "残留不许让删会话半途而废"


# ---------------------------------------------------------------- R4：预算再压缩的生产路径
#
# 实测缺陷：`providers.py::_fit_planner_budget` 的两处调用 `_fit_planner_budget(planner)` **都没传
# `spill`**，`_spill_omit` 在生产路径上从未执行过——再压缩把 `result_id` 一起抹掉了。


def test_r4_a_real_tool_round_keeps_the_result_id_after_budget_recompression(tmp_path):
    """真实 `_tool_rounds` 顶穿 48 KB 预算：留下的标记里必须有可回查的 `result_id`。"""
    cfg = _cfg(tmp_path)
    spiller = _spiller(cfg)
    counter = {"n": 0}

    def handler(_args):
        index = counter["n"]
        counter["n"] += 1
        return ToolOutcome(_envelope(f"R{index:03d}-" + "Z" * 19990))

    registry = ToolRegistry([ToolSpec(
        "fs_read", "读文件", {"type": "object", "properties": {}}, handler,
        timeout_s=30.0, idempotent=True)])
    rounds = []
    for round_no in range(4):
        rounds.append({"content": "", "tool_calls": [
            {"id": f"call_{round_no}_{index}", "type": "function",
             "function": {"name": "fs_read", "arguments": "{}"}}
            for index in range(4)]})
    rounds.append({"content": "", "tool_calls": []})

    payloads = _run_stream_with(cfg, registry, spill=spiller,
                                planner_bodies=rounds, max_rounds=6)
    assert counter["n"] == 16, counter
    last = payloads[-1]
    compact = [str(message.get("content")) for message in last
               if isinstance(message, dict) and message.get("role") == "tool"
               and spill_mod.SPILL_COMPACT_HEAD in str(message.get("content"))]
    assert compact, ("预算再压缩没有走 spill 的紧凑标记（生产路径没接上 spill）",
                     json.dumps(last, ensure_ascii=False)[:600])
    ids = set()
    for body in compact:
        ids |= set(spill_mod.result_ids_in(body))
    assert ids, compact[:2]
    for result_id in ids:
        text, code = spiller.lookup(result_id, 0, 200)
        assert code == "", (result_id, code)
        assert _lookup_body(text), result_id


# ---------------------------------------------------------------- R5：workspace 码不可探测
#
# 合同 §架构与不变量 5 要求"跨会话/跨实例/跨工作区/不存在一律失败且文案同形"。当前实现
# 对跨工作区给独立 `context_workspace_changed`（主线裁决：**保留**，见报告的显式偏离
# 说明）。这条反例证明它不可能被用来探测其他会话/实例。


def test_r5_the_workspace_code_cannot_probe_other_sessions_or_instances(tmp_path):
    cfg = _cfg(tmp_path)
    mine = _spiller(cfg, workspace="ws-mine")

    other_session = _spiller(cfg, session_id="sess-other", workspace="ws-mine")
    other_session_id = _spilled(other_session, "O" * 9000)

    foreign_cfg = _cfg(tmp_path, "foreign", instance="slot-7")
    other_instance = _spiller(foreign_cfg, session_id=SESSION, workspace="ws-mine")
    other_instance_id = _spilled(other_instance, "F" * 9000)

    probes = {
        "forged": "ctx-0123456789ab",
        "other_session": other_session_id,
        "other_instance": other_instance_id,
    }
    codes = {}
    for label, result_id in probes.items():
        with pytest.raises(spill_mod.SpillError) as excinfo:
            mine.lookup(result_id, 0, 10)
        codes[label] = excinfo.value.code
    assert codes == {"forged": spill_mod.CODE_NOT_FOUND,
                     "other_session": spill_mod.CODE_NOT_FOUND,
                     "other_instance": spill_mod.CODE_NOT_FOUND}, codes
    assert spill_mod.CODE_WORKSPACE_CHANGED not in codes.values(), codes

    # 把别的会话的**真实记录文件**拷进本会话目录：身份字段对不上 → 损坏，仍不是 workspace 码
    source = spill_mod.context_root(cfg, "sess-other") / TURN / f"{other_session_id}.json"
    assert source.is_file(), source
    turn_dir = spill_mod.context_root(cfg, SESSION) / TURN
    turn_dir.mkdir(parents=True, exist_ok=True)
    (turn_dir / f"{other_session_id}.json").write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(spill_mod.SpillError) as planted:
        mine.lookup(other_session_id, 0, 10)
    assert planted.value.code == spill_mod.CODE_CORRUPT, planted.value.code

    # 唯一会给出 workspace 码的情形：**本会话里确实存在**这条记录，只是工作区身份变了。
    # 记录属于我自己，不构成对别人会话/实例的探测面。
    own = _spiller(cfg, turn_id="turn-ws", workspace="ws-old")
    own_id = _spilled(own, "W" * 9000)
    changed = _spiller(cfg, turn_id="turn-ws", workspace="ws-new")
    with pytest.raises(spill_mod.SpillError) as moved:
        changed.lookup(own_id, 0, 10)
    assert moved.value.code == spill_mod.CODE_WORKSPACE_CHANGED


# ---------------------------------------------------------------- R6：预览要说明有界保留


def test_r6_the_preview_states_the_bounded_retention_and_it_is_true(tmp_path):
    """预览写明的保留上限必须是真的：超出后被清掉的 id 真的会 `context_not_found`。"""
    cfg = _cfg(tmp_path)
    keep = spill_mod.MAX_SESSION_TURNS
    first = _spiller(cfg, turn_id="turn-000")
    preview = first.spill_for_planner("fs_read", "call-0", _envelope("T0-" + "Q" * 8000))
    first_id = spill_mod.result_id_of(preview)
    oldest = spill_mod.context_root(cfg, SESSION) / "turn-000"
    os.utime(oldest, (1_000_000.0, 1_000_000.0))
    for index in range(1, keep + 2):
        later = _spiller(cfg, turn_id=f"turn-{index:03d}")
        assert later.spill_for_planner(
            "fs_read", f"call-{index}", _envelope(f"T{index}-" + "Q" * 8000))

    inner = _inner(preview)
    assert f"最近 {keep} 个回合" in inner, inner
    assert "失效" in inner, inner
    assert len(inner) <= spill_mod.PREVIEW_MAX_CHARS, len(inner)
    assert not oldest.exists(), "超出的回合目录必须真的被清掉"
    with pytest.raises(spill_mod.SpillError) as excinfo:
        first.lookup(first_id, 0, 10)
    assert excinfo.value.code == spill_mod.CODE_NOT_FOUND


# ---------------------------------------------------------------- 通用脚本化 runner


def _run_stream_with(cfg, registry, *, spill, planner_bodies=(), on_planner=None,
                     max_rounds=4):
    """真实 `provider.stream` + 真实 `_tool_rounds`；只把注册表与网络 `_open` 换掉。"""
    original = agent_tools_mod.build_registry
    agent_tools_mod.build_registry = lambda config: registry
    try:
        scripted = _ScriptedProvider(list(planner_bodies), on_planner=on_planner)
        config = _provider_config(cfg, max_rounds=max_rounds)
        config.spill = spill
        _drain(scripted.provider, config)
        return scripted.planner_payloads
    finally:
        agent_tools_mod.build_registry = original
