# -*- coding: utf-8 -*-
"""K3：会话级持久任务账本（`todo_write`）。

覆盖目标（与总账批 5 逐条对应）：

* 契约：13 条被拒、重复文本被拒、非法状态 / 空文本被拒、同时两个进行中被拒；
* 更新语义：完整列表替换（第二次更新覆盖第一次），完成项留盘但**不再注入**下一回合；
* 存储：助手命名空间下的会话 sidecar、原子写、文件字节上限、损坏 / 超限 fail-soft；
* 写失败是**真实的 ToolOutcome 失败**（不是"看着像成功"的自言自语）；
* 隔离：角色会话没有路径、不可读写；调度器拿不到 `todo_write`；
* 复用既有通道：ToolRegistry 的参数契约 / 审计 / 不可信信封 / 现有活动行，
  且**不新增模型请求**；
* 工具关闭时逐字节回到旧行为；
* 真实进程边界：子进程写账本后退出，父进程只读不重放；
* 跨 3 个模型回合的脚本化任务：每步状态落盘，最终未完成项如实显示。

这些用例不联网：文件工具与账本工具走真实 `ToolRegistry` + 真实磁盘；只有
provider 的 `_complete_json` / `_stream_answer` 被打桩（那是网络边界）。
脚本化 provider 只证明**编排与持久化**，不宣称真实模型的规划能力。
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path

import pytest

from pet.assistant import plan as asst_plan
from pet.assistant import prompt as asst_prompt
from pet.assistant import session as asst_session
from pet.assistant import turn as asst_turn
from pet.chat import agent_progress as ap
from pet.chat import agent_tools as at
from pet.chat.models import ChatMessage
from pet.chat.providers import OpenAICompatibleProvider
from pet.config import Config

#: 逐字节比较类用例共用的**一个**时刻。
#: `pet/assistant/prompt.py::harness_engine_context` 里是 `now or datetime.now()`，时间块分辨率 `%H:%M`
#: （`pet/chat/prompt.py::build_messages`）⇒ 三次现取时钟里任意一次跨过分钟边界，三条消息就
#: 不再逐字节相同（实测：污染下 825 行报 `09:23 != 09:24`）。
#: 正确姿势见 `tests/test_assistant_prompt.py`（`test_empty_memory_and_summary_are_byte_stable`）。
NOON = datetime(2026, 10, 31, 12, 0, tzinfo=datetime.now().astimezone().tzinfo)


# ------------------------------------------------------------------ 夹具
def _config(tmp_path, *, tools=True, write=True):
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", tools)
    cfg.set("chat_agent_write_enabled", write)
    cfg.set("chat_agent_exec", False)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_fs_roots", str(workspace))
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    return cfg, workspace


def _session(cfg, *, text="把这几步做完"):
    session = asst_session.new_session(cfg, provider_id="k3", system_prompt="")
    session.messages = [ChatMessage("user", text), ChatMessage("assistant", "好。")]
    return session


def _plan(cfg, session=None, *, text="继续", now=NOON):
    return asst_turn.prepare_turn(cfg, user_text=text, session=session, now=now)


def _system(plan) -> str:
    assert plan.messages[0]["role"] == "system"
    return str(plan.messages[0]["content"])


def _registry(plan):
    return at.agent_registry(plan.runtime)


def _todo(plan, items):
    return _registry(plan).run(asst_plan.TOOL_NAME, {"items": items})


def _item(text, status="pending"):
    return {"text": text, "status": status}


# ------------------------------------------------------------------ 路径 / 隔离
def test_plan_path_is_a_session_sidecar_in_the_assistant_namespace(tmp_path):
    cfg, _ = _config(tmp_path)
    path = asst_plan.plan_path(cfg, "abc123")
    assert path is not None
    assert path.parent.name == "plan"
    assert path.parent.parent.name == "assistant"
    assert path.name == "abc123.json"
    # 不合法会话 id 一律拒绝（文件名的一部分，不许 .. / 分隔符 / 盘符）
    for bad in ("../x", "a/b", "a\\b", "", "x" * 65):
        assert asst_plan.plan_path(cfg, bad) is None


def test_todo_tool_schema_declares_the_list_contract(tmp_path):
    cfg, _ = _config(tmp_path)
    spec = asst_plan.make_todo_tool(cfg, "abc123")
    assert spec is not None and spec.name == asst_plan.TOOL_NAME
    parameters = spec.parameters
    assert parameters["required"] == ["items"]
    items = parameters["properties"]["items"]
    assert items["type"] == "array"
    assert set(items["items"]["properties"]["status"]["enum"]) == set(asst_plan.STATUSES)
    assert items["items"]["required"] == ["text", "status"]


def test_role_session_has_no_plan_path_and_cannot_touch_the_ledger(tmp_path):
    cfg, _ = _config(tmp_path)
    # 角色命名空间没有账本路径
    assert asst_plan.plan_path(cfg, "abc123", character_id="shenshen") is None
    assert asst_plan.load_items(cfg, "abc123", character_id="shenshen") == []
    with pytest.raises(asst_plan.PlanWriteError):
        asst_plan.write_items(
            cfg, "abc123", [_item("角色不该有的账本")], character_id="shenshen")
    assert asst_plan.make_todo_tool(
        cfg, "abc123", character_id="shenshen") is None

    # 助手回合真的会拿到路径；角色会话的回合装配既不挂工具也不注入
    role_session = asst_session.new_session(cfg, provider_id="p", system_prompt="")
    role_session.character_id = "shenshen"
    role_plan = _plan(cfg, role_session)
    assert role_plan.runtime.plan_path is None
    assert role_plan.runtime.plan_tools == ()
    assert role_plan.plan_path is None
    assert asst_plan.TOOL_NAME not in set(_registry(role_plan).names)


# ------------------------------------------------------------------ 契约反例
def test_thirteenth_item_is_rejected_and_the_ledger_is_unchanged(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    ok = _todo(plan, [_item(f"第 {index} 步") for index in range(asst_plan.MAX_ITEMS)])
    assert ok.ok is True
    before = asst_plan.load_items(cfg, session.session_id)
    assert len(before) == asst_plan.MAX_ITEMS

    rejected = _todo(plan, [_item(f"第 {index} 步") for index in range(asst_plan.MAX_ITEMS + 1)])
    assert rejected.ok is False
    assert rejected.code == asst_plan.CODE_TOO_MANY
    assert asst_plan.load_items(cfg, session.session_id) == before
    # 拒绝也要经不可信信封回到模型（不是裸文本）
    assert at.UNTRUSTED_HEAD in rejected.text


def test_duplicate_text_is_rejected_after_whitespace_and_case_normalisation(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    rejected = _todo(plan, [_item("修 build 脚本"), _item("  修   BUILD 脚本  ")])
    assert rejected.ok is False
    assert rejected.code == asst_plan.CODE_DUPLICATE
    assert asst_plan.load_items(cfg, session.session_id) == []


@pytest.mark.parametrize(
    "raw, code",
    [
        ([_item("没写状态", status="doing")], "plan_invalid_status"),
        ([_item("   ", status="pending")], "plan_empty_text"),
        ([{"text": "缺状态"}], "plan_invalid_status"),
        (["纯字符串"], "plan_invalid_argument"),
        ({"text": "对象不是列表"}, "plan_invalid_argument"),
    ],
)
def test_invalid_items_are_rejected_with_an_explicit_code(tmp_path, raw, code):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    outcome = _registry(plan).run(asst_plan.TOOL_NAME, {"items": raw})
    assert outcome.ok is False
    assert outcome.code == code
    assert asst_plan.load_items(cfg, session.session_id) == []


def test_two_items_in_progress_are_rejected(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    rejected = _todo(plan, [
        _item("读代码", "in_progress"),
        _item("改代码", "in_progress"),
    ])
    assert rejected.ok is False
    assert rejected.code == asst_plan.CODE_MULTIPLE_IN_PROGRESS
    assert asst_plan.load_items(cfg, session.session_id) == []


def test_missing_or_null_items_never_clears_the_ledger(tmp_path):
    """走 ToolRegistry 的公共参数契约：缺 `items` / `items: null` 都是失败。"""
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    missing = _registry(plan).run(asst_plan.TOOL_NAME, {})
    assert missing.ok is False
    assert missing.code == asst_plan.CODE_INVALID_ARGUMENT
    # items=null 由契约层直接拦（None 会被各工具静默折成缺省值，那是"清空账本"）
    null_outcome = _registry(plan).run(asst_plan.TOOL_NAME, {"items": None})
    assert null_outcome.ok is False
    assert null_outcome.code == "tool_args_type"
    assert asst_plan.load_items(cfg, session.session_id) == []


def test_credentials_and_absolute_paths_never_enter_the_ledger(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    secret = "sk-livePlanLeak0123456789abcdef"
    credential = _todo(plan, [_item(f"把 {secret} 写进配置")])
    assert credential.ok is False
    assert credential.code == asst_plan.CODE_CREDENTIAL
    assert secret not in credential.text

    absolute = _todo(plan, [_item(r"整理 D:\work\季度报表.docx")])
    assert absolute.ok is False
    assert absolute.code == asst_plan.CODE_PATH
    assert asst_plan.load_items(cfg, session.session_id) == []
    assert secret not in json.dumps(
        _plan(cfg, session, text="继续").messages, ensure_ascii=False)


def test_redaction_covers_every_credential_category_not_just_the_first(tmp_path):
    """一段文本里同时有两种凭据：两类都要洗。

    K3 复审（Astra）反例：旧实现命中第一类就 ``return``，第二类原样留下——而账本
    正文会落盘、会注入下一回合，漏掉的那一类就是永久泄露。
    """
    secret = "sk-livePlanLeak0123456789abcdef"
    text = f"部署 {secret} 并把 password: hunter2secret 换成环境变量"
    cleaned, kind = asst_plan._redact_credentials(text)
    assert kind == "openai_key", "首个命中的类别只作诊断，不是'只洗这一类'"
    assert secret not in cleaned
    assert "hunter2secret" not in cleaned
    assert cleaned.count("[已隐去凭据:") == 2

    # 读盘侧同一条纪律：手改过的账本注入前，两类凭据都只剩占位
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    path = asst_plan.plan_path(cfg, session.session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"version": 1, "session_id": session.session_id, "items": [_item(text)]},
        ensure_ascii=False), encoding="utf-8")
    stored = asst_plan.load_items(cfg, session.session_id)
    assert len(stored) == 1
    assert secret not in stored[0]["text"] and "hunter2secret" not in stored[0]["text"]


@pytest.mark.parametrize("text", [
    "整理 /tmp/季度报表.docx",
    "看 /etc/passwd 里那一行",
    "打开 /var/log/app/err.log",
    "见 /tmp",
    r"归档到 D:\work\季度报表.docx",
    r"拷到 \\nas01\share\报表.xlsx",
])
def test_absolute_paths_are_rejected_in_posix_windows_and_unc_forms(tmp_path, text):
    """POSIX 绝对路径与 Windows / UNC 同一条红线（K3 复审反例：只认 /Users|/home|/root）。"""
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    outcome = _todo(plan, [_item(text)])
    assert outcome.ok is False and outcome.code == asst_plan.CODE_PATH
    assert asst_plan.load_items(cfg, session.session_id) == []


@pytest.mark.parametrize("text", [
    "见 https://example.com/a/b 这份说明",
    "甲/乙 二选一",
    "工作/休息 交替进行",
    "10/26 交付第一版",
    "按 README.md 的 2/3 段改",
    "用 Ctrl+S 保存后提交",
])
def test_ordinary_prose_and_urls_are_not_mistaken_for_paths(text):
    """补全判定不许误伤普通正文与 URL：只有真正的绝对路径才拦。"""
    assert asst_plan._ABS_PATH_RE.search(text) is None, f"误判成绝对路径：{text}"
    assert asst_plan._ABS_PATH_RE.sub("[路径]", text) == text


# ------------------------------------------------------------------ 更新语义
def test_second_update_replaces_the_whole_list_and_counts_are_real(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    first = _todo(plan, [
        _item("读 build.py", "in_progress"),
        _item("修 add()"),
        _item("跑 pytest"),
    ])
    assert first.ok is True
    assert first.detail and "进行中「读 build.py」" in first.detail

    second = _todo(plan, [
        _item("读 build.py", "done"),
        _item("修 add()", "in_progress"),
    ])
    assert second.ok is True
    items = asst_plan.load_items(cfg, session.session_id)
    assert [(item["text"], item["status"]) for item in items] == [
        ("读 build.py", "done"),
        ("修 add()", "in_progress"),
    ]
    assert asst_plan.counts(items) == {
        "pending": 0, "in_progress": 1, "done": 1, "total": 2}


def test_completed_items_stay_on_disk_but_are_not_reinjected(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    _todo(plan, [_item("读 build.py", "done"), _item("修 add()", "pending")])

    nxt = _plan(cfg, session, text="继续")
    system = _system(nxt)
    assert asst_plan.PLAN_HEAD in system
    assert "修 add()" in system
    assert "读 build.py" not in system, "完成项不许反复注入"
    # 磁盘上仍然留着完成项（活动/界面要能看见它）
    assert [item["status"] for item in
            asst_plan.load_items(cfg, session.session_id)] == ["done", "pending"]

    # 全部完成 → 下一回合不再注入这一段
    _todo(plan, [_item("读 build.py", "done"), _item("修 add()", "done")])
    done_plan = _plan(cfg, session, text="还有吗")
    assert asst_plan.PLAN_HEAD not in _system(done_plan)


def test_empty_list_clears_the_ledger(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    _todo(plan, [_item("读 build.py", "pending")])
    cleared = _todo(plan, [])
    assert cleared.ok is True
    assert asst_plan.load_items(cfg, session.session_id) == []
    assert asst_plan.PLAN_HEAD not in _system(_plan(cfg, session, text="继续"))


def test_long_item_text_is_clipped_and_says_so(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    outcome = _todo(plan, [_item("长" * (asst_plan.MAX_ITEM_CHARS + 40))])
    assert outcome.ok is True
    items = asst_plan.load_items(cfg, session.session_id)
    assert len(items[0]["text"]) <= asst_plan.MAX_ITEM_CHARS + 4
    assert "已截断" in outcome.text


# ------------------------------------------------------------------ 损坏 / 超限 / 写失败
@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        json.dumps({"version": 999, "session_id": "x", "items": []}),
        json.dumps({"version": 1, "session_id": "x", "items": "not-a-list"}),
        json.dumps({"version": 1, "session_id": "x", "items": [{"text": 1}]}),
        json.dumps([1, 2, 3]),
    ],
)
def test_corrupt_ledger_fails_soft_into_no_plan(tmp_path, payload):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    path = asst_plan.plan_path(cfg, session.session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")

    assert asst_plan.load_items(cfg, session.session_id) == []
    plan = _plan(cfg, session, text="继续")
    assert asst_plan.PLAN_HEAD not in _system(plan)
    # 坏文件不妨碍本回合重新写一份好账本
    assert _todo(plan, [_item("重新开始")]).ok is True


def test_oversized_ledger_is_ignored_and_a_write_stays_under_the_cap(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    path = asst_plan.plan_path(cfg, session.session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x" * (asst_plan.MAX_FILE_BYTES + 1), encoding="utf-8")
    assert asst_plan.load_items(cfg, session.session_id) == []

    plan = _plan(cfg, session, text="继续")
    assert asst_plan.PLAN_HEAD not in _system(plan)
    full = [_item(f"第 {index} 步") for index in range(asst_plan.MAX_ITEMS)]
    assert _todo(plan, full).ok is True
    assert path.stat().st_size <= asst_plan.MAX_FILE_BYTES


def test_write_failure_is_a_real_tool_failure_and_keeps_the_old_file(tmp_path, monkeypatch):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    assert _todo(plan, [_item("原来那一步")]).ok is True
    before = asst_plan.plan_path(cfg, session.session_id).read_text(encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise OSError("injected replace failure")

    monkeypatch.setattr(asst_plan.os, "replace", boom)
    failed = _todo(plan, [_item("新的一步")])
    assert failed.ok is False
    assert failed.code == asst_plan.CODE_WRITE_FAILED
    monkeypatch.undo()
    path = asst_plan.plan_path(cfg, session.session_id)
    assert path.read_text(encoding="utf-8") == before
    assert [item["text"] for item in asst_plan.load_items(cfg, session.session_id)] == [
        "原来那一步"]


def test_delete_plan_removes_only_the_target_session(tmp_path):
    cfg, _ = _config(tmp_path)
    ids = ["planA123", "planB456"]
    for session_id in ids:
        session = _session(cfg)
        session.session_id = session_id
        plan = _plan(cfg, session)
        assert _todo(plan, [_item(f"{session_id} 的步骤")]).ok is True
    assert asst_plan.plan_path(cfg, ids[0]).exists()
    assert asst_plan.delete_plan(cfg, ids[0]) is True
    assert not asst_plan.plan_path(cfg, ids[0]).exists()
    assert asst_plan.plan_path(cfg, ids[1]).exists()
    assert asst_plan.delete_plan(cfg, ids[0]) is True  # 幂等
    assert asst_plan.delete_plan(cfg, "../x") is False
    assert asst_plan.delete_plan(cfg, ids[1], character_id="shenshen") is False


# ------------------------------------------------------------------ 调度器 / 请求数 / 工具关闭
def test_todo_write_is_not_reachable_from_the_scheduler(tmp_path):
    from pet.scheduler import policy as scheduler_policy
    from pet.scheduler import runtime as scheduler_runtime

    assert asst_plan.TOOL_NAME not in scheduler_policy.TOOL_CAPABILITIES, (
        "任务账本是会话级的；开放给定时任务等于让无人值守的回合改用户的任务清单")
    assert asst_plan.TOOL_NAME not in scheduler_policy.UNMOUNTED_TOOLS

    class _SchedConfig:
        def get(self, key, default=None):
            return default

    registry, _cacheable = scheduler_runtime._build_registry(  # noqa: SLF001
        _SchedConfig(), "shenshen")
    assert registry is None or asst_plan.TOOL_NAME not in set(registry.names)


def _provider_double(monkeypatch, rounds, answers):
    provider = OpenAICompatibleProvider()
    seen = {"planner": [], "answer": []}

    def fake_complete_json(payload, config, response_holder):
        seen["planner"].append(payload)
        return rounds.pop(0) if rounds else {"role": "assistant", "content": "无需工具"}

    def fake_answer(messages, config, cancel, response_holder):
        seen["answer"].append(messages)
        yield answers.pop(0) if answers else "好"
        return True

    monkeypatch.setattr(provider, "_complete_json", fake_complete_json)
    monkeypatch.setattr(provider, "_stream_answer", fake_answer)
    return provider, seen


def test_ledger_injection_adds_no_model_request(tmp_path, monkeypatch):
    cfg, workspace = _config(tmp_path)
    (workspace / "note.txt").write_text("x", encoding="utf-8")
    session = _session(cfg)
    plan = _plan(cfg, session)
    assert _todo(plan, [_item("读 note.txt", "in_progress")]).ok is True

    provider, seen = _provider_double(monkeypatch, [], [])
    returned = _plan(cfg, session, text="继续")
    list(provider.stream(returned.messages, returned.provider_config, threading.Event()))

    assert len(seen["planner"]) == 1, "账本注入不允许新增 planner 请求"
    assert len(seen["answer"]) == 1, "账本注入不允许新增回答请求"
    planner_system = seen["planner"][0]["messages"][0]["content"]
    assert asst_plan.PLAN_HEAD in planner_system, "planner 必须看到跨回合未完成项"
    assert planner_system.count(asst_plan.PLAN_HEAD) == 1
    assert asst_plan.PLAN_HEAD in seen["answer"][0][0]["content"]


def test_the_planner_context_keeps_every_fact_while_the_ledger_stays_single(tmp_path, monkeypatch):
    """`planner_context` 是"完整装配好的系统提示"，不许因为去重把别的段丢掉。

    反例（旧实现）：planner 提示词 = 静态提示 + 工具动态补充（`todo_write.prompt_note`
    已经拼了【当前任务账本】）+ 再拼一遍 `planner_context`（它里面也有账本）⇒ 账本
    出现两次。正确做法是**只去掉重复的那一份动态补充**，而授权事实、工作区说明、
    跨回合工作记录、时间块这些都必须原样留在 planner 看到的那份提示里。
    """
    cfg, workspace = _config(tmp_path)
    (workspace / "note.txt").write_text("x", encoding="utf-8")
    session = _session(cfg)
    plan = _plan(cfg, session)
    assert _todo(plan, [_item("读 note.txt", "in_progress")]).ok is True
    recorded = at.agent_registry(plan.runtime).run(
        "fs_read", {"path": str(workspace / "note.txt")})
    plan.work_record.note_tool_call(
        "fs_read", {"path": str(workspace / "note.txt")}, recorded)
    plan.work_record.finish("completed")

    provider, seen = _provider_double(monkeypatch, [], [])
    returned = _plan(cfg, session, text="继续")
    list(provider.stream(returned.messages, returned.provider_config, threading.Event()))

    planner_system = seen["planner"][0]["messages"][0]["content"]
    assert planner_system.count(asst_plan.PLAN_HEAD) == 1, planner_system.count(
        asst_plan.PLAN_HEAD)
    from pet.assistant import work_record as wr

    assert wr.WORK_RECORD_HEAD in planner_system, "跨回合工作记录不许丢"
    assert "note.txt" in planner_system
    assert asst_prompt.SECURITY_HEAD in planner_system, "授权事实不许丢"
    assert asst_prompt.TIME_HEAD in planner_system, "时间块不许丢"


def test_ledger_text_with_braces_never_breaks_the_planner_request(tmp_path, monkeypatch):
    """账本正文原样进 planner 提示词，但它**不是**模板：正文里的 ``{…}`` 不许被
    当成占位符。K3 复审（Astra）反例：一条写着 ``{PLACEHOLDER}`` 的待办能让 provider
    对整段提示词做 ``.format(today=…)`` 时抛 KeyError，这一回合一个工具都调不了。"""
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    assert _todo(plan, [_item("把 {PLACEHOLDER} 换成真值", "in_progress")]).ok is True

    provider, seen = _provider_double(monkeypatch, [], [])
    returned = _plan(cfg, session, text="继续")
    list(provider.stream(returned.messages, returned.provider_config, threading.Event()))

    planner_system = seen["planner"][0]["messages"][0]["content"]
    assert "{PLACEHOLDER}" in planner_system, "账本原话要原样出现，不许被格式化吃掉"
    assert asst_plan.PLAN_HEAD in planner_system
    # 固定模板本身仍然被格式化：{today} 必须由真实时间替换，不许漏到模型面前
    assert "{today}" not in planner_system


def test_tools_off_is_byte_identical_and_writes_nothing(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    assert _todo(plan, [_item("读 note.txt")]).ok is True
    path = asst_plan.plan_path(cfg, session.session_id)
    assert path.exists()

    cfg.set("chat_agent_tools", False)
    off_with_plan = _plan(cfg, session, text="继续")
    assert off_with_plan.runtime is None
    assert off_with_plan.plan_path is None
    assert asst_plan.PLAN_HEAD not in _system(off_with_plan)
    with_plan = json.dumps(off_with_plan.messages, ensure_ascii=False, sort_keys=True)

    hidden = path.with_suffix(".hidden")
    path.rename(hidden)
    try:
        off_without_plan = _plan(cfg, session, text="继续")
        without_plan = json.dumps(
            off_without_plan.messages, ensure_ascii=False, sort_keys=True)
        assert with_plan == without_plan
        assert asst_plan.PLAN_HEAD not in _system(off_without_plan)
    finally:
        hidden.rename(path)


# ------------------------------------------------------------------ 活动行 / 审计
def test_activity_uses_the_existing_progress_line_with_real_counts(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    _todo(plan, [_item("读 build.py", "done"), _item("修 add()", "in_progress")])
    outcome = _todo(plan, [
        _item("读 build.py", "done"),
        _item("修 add()", "in_progress"),
        _item("跑 pytest", "pending"),
    ])
    detail = outcome.detail
    assert "进行中「修 add()」" in detail
    assert "待办 1" in detail and "完成 1" in detail

    line = "".join(ap.ProgressNarrator().narrate(
        ap.result_progress(asst_plan.TOOL_NAME, {}, ok=True, detail=detail)))
    assert line.startswith(ap.spec_for(asst_plan.TOOL_NAME).glyph)
    assert "进行中「修 add()」" in line and "待办 1" in line
    # 计划正文不进 target（target 只放文件名/主机名这类短目标）
    assert ap.target_of(asst_plan.TOOL_NAME, {"items": [_item("修 add()")]}) == ""


def test_failed_update_never_renders_as_success(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    outcome = _registry(plan).run(asst_plan.TOOL_NAME, {
        "items": [_item(f"第 {index} 步") for index in range(20)]})
    assert outcome.ok is False
    progress = ap.result_progress(
        asst_plan.TOOL_NAME, {"items": []}, ok=outcome.ok, code=outcome.code)
    assert progress.phase == ap.PHASE_FAIL
    lines = ap.ProgressNarrator().narrate(progress)
    assert lines and "没成功" in lines[0]
    assert "待办" not in lines[0] and "完成" not in lines[0]


def test_audit_records_counts_without_the_plan_text(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    registry = _registry(plan)
    assert registry.run(asst_plan.TOOL_NAME, {
        "items": [_item("机密任务甲", "in_progress"), _item("机密任务乙")]}).ok is True
    audit_path = Path(cfg.dir) / at.AUDIT_FILE_NAME
    rows = [json.loads(line) for line in
            audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    todo_rows = [row for row in rows if row["tool"] == asst_plan.TOOL_NAME]
    assert todo_rows, "账本更新必须留审计行"
    row = todo_rows[-1]
    assert row["ok"] is True
    assert row["args"].get("items") == 2
    assert row["args"].get("in_progress") == 1
    assert "机密任务甲" not in json.dumps(row, ensure_ascii=False)


def test_todo_audit_keeps_only_counts_and_types_in_every_outcome(tmp_path):
    """成功 / 失败 / 拒绝三条路径都只记计数与类型。

    K3 复审（Astra）反例：通用 ``summarize_args`` 只认**顶层**键的形态——
    清单被模型写成 JSON 字符串时（``items`` 是 str），前 120 字被原样抄进审计；
    模型多塞一个带正文的参数（``note``）同样落盘。凭据进审计 = 永久泄露。
    """
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    registry = _registry(plan)
    secret = "sk-livePlanLeak0123456789abcdef"

    rejected = registry.run(asst_plan.TOOL_NAME, {
        "items": [_item(f"把 {secret} 写进配置")]})
    shaped = registry.run(asst_plan.TOOL_NAME, {
        "items": json.dumps([_item(f"把 {secret} 写进配置")], ensure_ascii=False)})
    accepted = registry.run(asst_plan.TOOL_NAME, {
        "items": [_item("读 build.py")], "note": secret})
    assert (rejected.ok, shaped.ok, accepted.ok) == (False, False, True)

    rows = [json.loads(line) for line in
            (Path(cfg.dir) / at.AUDIT_FILE_NAME).read_text(
                encoding="utf-8").splitlines() if line.strip()]
    rows = [row for row in rows if row["tool"] == asst_plan.TOOL_NAME]
    assert [row["ok"] for row in rows] == [False, False, True]
    blob = json.dumps(rows, ensure_ascii=False)
    assert secret not in blob, "凭据不许进通用审计"
    assert "把" not in blob, "清单正文一个字都不许进审计"
    allowed = {"items", "in_progress", "pending", "done", "status_unknown"}
    for row in rows:
        assert set(row["args"]) <= allowed, f"审计里出现了非白名单键：{row['args']}"
    assert rows[0]["args"] == {
        "items": 1, "in_progress": 0, "pending": 1, "done": 0}
    assert rows[1]["args"] == {"items": "str"}, "形态只记类型名"
    assert rows[2]["args"] == {
        "items": 1, "in_progress": 0, "pending": 1, "done": 0}


# ------------------------------------------------------------------ 重启 / 停止
def test_stopped_turn_keeps_unfinished_items_for_the_next_turn(tmp_path):
    """回合中途停下/进程退出：账本按上一次**真实**写入留在盘上，不自动重放。"""
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    assert _todo(plan, [
        _item("读 build.py", "done"),
        _item("修 add()", "in_progress"),
        _item("跑 pytest", "pending"),
    ]).ok is True
    path = asst_plan.plan_path(cfg, session.session_id)
    before = path.stat().st_mtime_ns

    # 新 Config（模拟重启），同一会话 id
    cfg2 = Config(base=tmp_path / "cfg")
    cfg2.set("chat_agent_tools", True)
    cfg2.set("chat_agent_write_enabled", True)
    cfg2.set("chat_agent_exec", False)
    cfg2.set("chat_agent_write_root", str(tmp_path / "ws"))
    cfg2.set("chat_agent_fs_roots", str(tmp_path / "ws"))
    cfg2.set("chat_memory_enabled", False)
    cfg2.set("chat_auto_compact", False)
    session2 = asst_session.new_session(cfg2, provider_id="k3", system_prompt="")
    session2.session_id = session.session_id
    resumed = _plan(cfg2, session2, text="继续没做完的")
    system = _system(resumed)
    assert "修 add()" in system and "跑 pytest" in system
    assert "读 build.py" not in system
    assert path.stat().st_mtime_ns == before, "恢复只读，不许改账本"


def test_real_process_writes_and_a_second_process_reads(tmp_path):
    """真实进程边界：子进程写账本后退出，父进程只加载、不重写、不重放。"""
    cfg_dir = tmp_path / "restart-cfg"
    workspace = tmp_path / "restart-ws"
    workspace.mkdir()
    session_id = uuid.uuid4().hex
    child = r"""
import sys
from pet.config import Config
from pet.assistant import session as asst_session
from pet.assistant import turn as asst_turn
from pet.chat import agent_tools as at

cfg = Config(base=sys.argv[1])
cfg.set("chat_agent_tools", True)
cfg.set("chat_agent_write_enabled", True)
cfg.set("chat_agent_exec", False)
cfg.set("chat_agent_write_root", sys.argv[2])
cfg.set("chat_agent_fs_roots", sys.argv[2])
cfg.set("chat_memory_enabled", False)
cfg.set("chat_auto_compact", False)
session = asst_session.new_session(cfg, provider_id="child", system_prompt="")
session.session_id = sys.argv[3]
plan = asst_turn.prepare_turn(cfg, user_text="列三步", session=session)
registry = at.agent_registry(plan.runtime)
outcome = registry.run("todo_write", {"items": [
    {"text": "子进程写下的第一步", "status": "done"},
    {"text": "子进程写下的第二步", "status": "in_progress"},
]})
assert outcome.ok, outcome.text
"""
    repo_root = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, "-c", child, str(cfg_dir), str(workspace), session_id],
        cwd=repo_root, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)

    cfg = Config(base=cfg_dir)
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_exec", False)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_fs_roots", str(workspace))
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    path = asst_plan.plan_path(cfg, session_id)
    assert path is not None and path.exists()
    before = path.read_text(encoding="utf-8")

    session = asst_session.new_session(cfg, provider_id="parent", system_prompt="")
    session.session_id = session_id
    resumed = _plan(cfg, session, text="继续")
    system = _system(resumed)
    assert "子进程写下的第二步" in system
    assert "子进程写下的第一步" not in system, "完成项不跨回合注入"
    assert path.read_text(encoding="utf-8") == before
    asst_session.store(cfg).flush()
    assert not asst_session.has_session_file(cfg, session_id), "读账本不该顺手写会话"


# ------------------------------------------------------------------ 跨 3 个模型回合
def _run_scripted_turn(monkeypatch, cfg, session, *, planner_rounds, answer="好"):
    """跑一个**真实**的工具回合：真 registry + 真磁盘，只把网络两端打桩。"""
    provider, seen = _provider_double(monkeypatch, list(planner_rounds), [answer])
    plan = asst_turn.prepare_turn(
        cfg, user_text=f"第 {len(session.messages)} 轮", session=session)
    events = list(provider.stream(plan.messages, plan.provider_config, threading.Event()))
    return plan, seen, events


def test_three_model_turns_keep_every_step_persisted(tmp_path, monkeypatch):
    """脚本化 provider 的跨回合任务：每步状态真落盘，最终未完成项如实显示。

    这只证明**编排与持久化**（模型脚本是写死的），不代表真实模型的规划能力。
    """
    cfg, workspace = _config(tmp_path)
    (workspace / "build.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    session = _session(cfg)

    def call(name, args, call_id):
        return {"role": "assistant", "content": "", "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }]}

    todo = asst_plan.TOOL_NAME

    # 回合 1：列三步
    plan1, seen1, _events1 = _run_scripted_turn(monkeypatch, cfg, session, planner_rounds=[
        call(todo, {"items": [
            _item("读 build.py", "in_progress"),
            _item("修 add() 的减号"),
            _item("跑 pytest 验证"),
        ]}, "c1"),
    ])
    assert plan1.runtime.plan_path is not None
    assert [item["status"] for item in
            asst_plan.load_items(cfg, session.session_id)] == [
        "in_progress", "pending", "pending"]

    # 回合 2：真读文件、账本推进到第二项
    plan2, _seen2, _events2 = _run_scripted_turn(monkeypatch, cfg, session, planner_rounds=[
        call("fs_read", {"path": "build.py"}, "c2"),
        call(todo, {"items": [
            _item("读 build.py", "done"),
            _item("修 add() 的减号", "in_progress"),
            _item("跑 pytest 验证"),
        ]}, "c3"),
    ])
    # 回合 2 的 system 里必须已经带着回合 1 留下的未完成项
    assert "修 add() 的减号" in str(plan2.messages[0]["content"])
    assert [item["status"] for item in
            asst_plan.load_items(cfg, session.session_id)] == [
        "done", "in_progress", "pending"]

    # 回合 3：换一个**全新的 session 对象**（同一 id）——真源只能是磁盘
    fresh = asst_session.new_session(cfg, provider_id="k3", system_prompt="")
    fresh.session_id = session.session_id
    plan3, seen3, _events3 = _run_scripted_turn(
        monkeypatch, cfg, fresh, planner_rounds=[], answer="还没做完")
    system3 = str(plan3.messages[0]["content"])
    assert "修 add() 的减号" in system3 and "跑 pytest 验证" in system3
    assert "读 build.py" not in system3
    assert asst_plan.PLAN_HEAD in str(seen3["planner"][0]["messages"][0]["content"])
    # 三个回合各一次 planner + 一次回答：账本没有新增请求
    for seen in (seen1, seen3):
        assert len(seen["answer"]) == 1


# ------------------------------------------------------------------ prompt 层契约
def test_ledger_segment_sits_after_the_work_record_and_before_the_summary():
    messages = asst_prompt.build_assistant_messages(
        user_text="继续",
        history=[],
        persona_raw="人设",
        memory_payload=None,
        summary_text="【摘要】早前的事",
        work_record_text="【上一回合工具工作记录】\n- [fs_read] a.py",
        plan_text=at.wrap_untrusted(asst_plan.PLAN_HEAD + "\n1. [进行中] 修 add()"),
    )
    system = messages[0]["content"]
    order = [
        system.index("人设"),
        system.index("【上一回合工具工作记录】"),
        system.index(asst_plan.PLAN_HEAD),
        system.index("【摘要】早前的事"),
        system.index(asst_prompt.TIME_HEAD),
    ]
    assert order == sorted(order)
    assert system.split("\n\n")[-1].startswith(asst_prompt.TIME_HEAD)


def test_plan_text_defaults_to_none_and_changes_nothing():
    # 三次构建共用 `now=NOON`：这条断言证明的是"plan_text 的默认值/空值不改变
    # 输出"，不是"时钟走得比一次用例慢"。
    baseline, baseline_messages = asst_prompt.build_assistant_messages(
        user_text="在吗", history=[], persona_raw="人设", now=NOON)
    explicit, explicit_messages = asst_prompt.build_assistant_messages(
        user_text="在吗", history=[], persona_raw="人设", plan_text=None, now=NOON)
    blank, blank_messages = asst_prompt.build_assistant_messages(
        user_text="在吗", history=[], persona_raw="人设", plan_text="   ", now=NOON)
    assert asst_plan.PLAN_HEAD not in baseline
    assert baseline_messages == explicit_messages == blank_messages
    assert baseline == explicit == blank
