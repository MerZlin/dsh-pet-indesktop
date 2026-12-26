# -*- coding: utf-8 -*-
"""受控执行 v2：`exec_shell` 工具接线（阶段三b，SPEC §1.12 / §2.5.1 / §1.15）。

断言的是**接线本身**：工具真的把 `{recipe_id, params}` 交给协调器、结果按结构化口径回给
模型、拒绝/失败同样进结果集、通用审计一行都不写（`audit_mode="none"`）、总开关关时
连工具都不挂。状态机与原子段的用例在 `test_agent_exec_coordinator.py`，这里不重复。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pet.agent_exec import confirm as confirm_module
from pet.agent_exec import identity
from pet.agent_exec import exe as exe_module
from pet.agent_exec.audit import AUDIT_FILENAME
from pet.agent_exec.coordinator import ExecCoordinator, WorkspaceGate
from pet.agent_exec.port import RecipeRequestPort
from pet.chat import agent_exec_tool as tool_module
from pet.chat import agent_tools as at
from pet.chat import exec_runtime as exec_runtime_module

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")



class _Config:
    """最小配置替身：只要 `get` / `dir` / `instance_id`（与 Config 的读口一致）。"""

    def __init__(self, config_dir: Path, workspace: Path, **overrides):
        self.dir = str(config_dir)
        self.instance_id = "slot-0"
        self._values = {
            "chat_agent_tools": True,
            "chat_agent_exec": True,
            "chat_agent_write_enabled": False,
            "chat_agent_write_root": str(workspace),
        }
        self._values.update(overrides)

    def get(self, key, default=None):
        return self._values.get(key, default)


def _registry() -> exe_module.ExeRegistry:
    registry = exe_module.ExeRegistry()
    path = os.path.realpath(sys.executable)
    registry.items["python"] = exe_module.ResolvedExe(
        exe_ref="python", path=path, quad=identity.file_quad(path), digest=identity.content_digest(path)
    )
    return registry


@pytest.fixture
def env(tmp_path):
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    config = _Config(config_dir, workspace)
    exec_runtime_module.reset_exec_runtime()
    runtime = exec_runtime_module.exec_runtime_for(
        config,
        broker=confirm_module.ManualConfirmBroker(),
        enablement=lambda: SimpleNamespace(enabled=True, code=None, detail=""),
    )
    runtime.bind_turn("turn-1")
    yield SimpleNamespace(
        runtime=runtime,
        coordinator=runtime.coordinator,
        broker=runtime.coordinator.broker,
        config=config,
        config_dir=config_dir,
        workspace=workspace,
    )
    exec_runtime_module.reset_exec_runtime()


def _run_tool(tool, args, *, timeout: float = 30.0):
    """在线程里跑 handler（确认框在等用户时会把调用方阻塞住）。"""
    box: dict = {}

    def target():
        box["outcome"] = tool.handler(args)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout
    return thread, box, deadline


def _allow_next(env, *, after: int = 0, decision: str = "allow"):
    env.broker.wait_until_asked(timeout=15.0, after=after)
    presentation = env.broker.presentations()[after]
    assert env.broker.answer(presentation.request_id, decision)
    return presentation


def _exec_events(config_dir: Path) -> list[dict]:
    path = Path(config_dir) / AUDIT_FILENAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------- 开关


def test_switch_defaults_off_and_depends_on_tools(tmp_path):
    """§1.15：`chat_agent_exec` 默认关；`chat_agent_tools` 关时执行功能整体不可用。"""
    config = _Config(tmp_path / "cfg", tmp_path / "ws", chat_agent_exec=False)
    assert exec_runtime_module.exec_enabled(config) is False
    config._values["chat_agent_exec"] = True
    assert exec_runtime_module.exec_enabled(config) is True
    config._values["chat_agent_tools"] = False
    assert exec_runtime_module.exec_enabled(config) is False


def test_tool_is_only_registered_when_the_coordinator_exists(tmp_path):
    runtime = at.build_agent_runtime(_Config(tmp_path / "cfg", tmp_path / "ws", chat_agent_exec=False), "char")
    assert "exec_shell" not in at.agent_registry(runtime).names
    fake = SimpleNamespace(turn_uid="t", character_id="c", exec_coordinator=object(), exec_progress=None)
    registry = at.agent_registry(fake)
    assert "exec_shell" in registry.names
    spec = next(tool for tool in registry.tools if tool.name == "exec_shell")
    assert spec.audit_mode == "none"
    assert "py_run_file" in spec.description  # 模型看到的配方清单来自配方表


def test_planner_prompt_advertises_exec_only_when_mounted(tmp_path):
    runtime = at.build_agent_runtime(_Config(tmp_path / "cfg", tmp_path / "ws", chat_agent_exec=False), "char")
    prompt = at.planner_prompt(at.agent_registry(runtime))
    assert "exec_shell" not in prompt
    fake = SimpleNamespace(turn_uid="t", character_id="c", exec_coordinator=object(), exec_progress=None)
    assert "exec_shell" in at.planner_prompt(at.agent_registry(fake))


# ---------------------------------------------------------------- 通用审计旁路


def test_exec_shell_writes_zero_generic_audit_rows(env):
    """§2.5.1：`audit_mode="none"` → 通用行零新增（含非法配方/未知参数）。

    执行事件与通用行**共用同一份** `chat-agent-audit.jsonl`（§2.5.1 沿用现有单文件），
    所以判据不是「文件不存在」，而是：每一行都是执行事件、没有一行带 `tool`/`args`。
    """
    generic = Path(env.config_dir) / at.AUDIT_FILE_NAME
    audit = at.AgentAuditLog(generic, character="c1", turn="turn-1", session="s1")
    registry = at.agent_registry(
        SimpleNamespace(
            turn_uid="turn-1", character_id="c1", exec_coordinator=env.coordinator,
            exec_progress=None, audit=audit,
        )
    )
    registry.run("exec_shell", {"recipe_id": "sk-ABCDEFGH12345678"})
    registry.run("exec_shell", {"recipe_id": "py_run_file", "params": {"script": "hello.py", "path": "C:\\secret"}})
    lines = [json.loads(line) for line in generic.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert all("tool" not in line and "args" not in line for line in lines)
    events = [line["event"] for line in lines]
    assert events == ["exec_denied", "exec_denied"]
    assert all(line["code"] == "unknown_recipe" or line["code"] == "schema_invalid" for line in lines)
    assert "sk-ABCDEFGH12345678" not in generic.read_text(encoding="utf-8")
    assert "secret" not in generic.read_text(encoding="utf-8").lower()


def test_a_handler_exception_still_writes_no_generic_row(env):
    class _Boom:
        def submit(self, submission):
            raise RuntimeError("boom")

    generic = Path(env.config_dir) / at.AUDIT_FILE_NAME
    audit = at.AgentAuditLog(generic, character="c1", turn="t", session="s")
    registry = at.ToolRegistry(
        [tool_module.exec_tool(_Boom(), turn_uid="t")], audit=audit
    )
    outcome = registry.run("exec_shell", {"recipe_id": "py_version", "params": {}})
    assert outcome.ok is False
    assert outcome.code == "tool_exception"
    assert not generic.exists()


# ---------------------------------------------------------------- 结果口径


def test_a_real_execution_returns_the_structured_result(env):
    tool = tool_module.exec_tool(env.coordinator, turn_uid="turn-1", session_id="s1", character="c1")
    thread, box, _deadline = _run_tool(tool, {"recipe_id": "py_version", "params": {}})
    _allow_next(env)
    thread.join(60)
    outcome = box["outcome"]
    assert outcome.ok is True
    assert outcome.code == "ok"
    text = outcome.text
    assert "completed/ok" in text
    assert "request_id=" in text
    assert "退出码=0" in text
    assert "Python" in text  # 真的跑了 `python --version`
    assert not text.startswith(at.UNTRUSTED_HEAD)
    # 注册表统一套不可信标记（§1.12 的 body 只进工具结果消息）
    wrapped = at.ToolRegistry([tool]).run("exec_shell", {})
    assert wrapped.text.startswith(at.UNTRUSTED_HEAD)


def test_a_denied_execution_still_reaches_the_model(env):
    """§1.12：拒绝/失败同样进入最终回答可见的结果集，不只给成功输出。"""
    tool = tool_module.exec_tool(env.coordinator, turn_uid="turn-1", session_id="s1", character="c1")
    thread, box, _deadline = _run_tool(tool, {"recipe_id": "py_run_file", "params": {"script": "hello.py"}})
    _allow_next(env, decision="deny")
    thread.join(60)
    outcome = box["outcome"]
    assert outcome.ok is False
    assert outcome.code == "denied_by_user"
    assert "denied/denied_by_user" in outcome.text
    assert "没有成功" in outcome.text
    # 拒绝之后本回合后续请求被硬拒（T7 的回合闸门），且不再弹窗
    asks = env.broker.ask_count
    second = tool.handler({"recipe_id": "py_version", "params": {}})
    assert second.code == "turn_revoked_after_denial"
    assert env.broker.ask_count == asks


def test_progress_reports_a_submitted_and_a_terminal_snapshot(env):
    seen: list = []
    tool = tool_module.exec_tool(
        env.coordinator, turn_uid="turn-1", session_id="s1", character="c1", progress=seen.append
    )
    thread, _box, _deadline = _run_tool(tool, {"recipe_id": "py_version", "params": {}})
    _allow_next(env)
    thread.join(60)
    assert [snapshot.status for snapshot in seen] == ["pending_confirm", "completed"]
    assert seen[0].request_id == ""
    assert seen[1].request_id
    assert seen[1].exit_code == 0


def test_a_late_call_with_an_old_turn_is_hard_rejected(env):
    """T9b：携带旧 `turn_uid` 的迟到调用在闸门第 2 步硬拒，不弹窗、不扣预算。"""
    env.runtime.bind_turn("turn-2")
    stale_tool = tool_module.exec_tool(env.coordinator, turn_uid="turn-1")
    outcome = stale_tool.handler({"recipe_id": "py_version", "params": {}})
    assert outcome.code == "turn_superseded"
    assert env.broker.ask_count == 0


def test_the_audit_trail_has_the_expected_process_events(env):
    tool = tool_module.exec_tool(env.coordinator, turn_uid="turn-1", session_id="s1", character="c1")
    thread, _box, _deadline = _run_tool(tool, {"recipe_id": "py_version", "params": {}})
    _allow_next(env)
    thread.join(60)
    events = [event["event"] for event in _exec_events(env.config_dir)]
    assert events == [
        "exec_request",  # pending
        "exec_request",  # shown
        "exec_approved",  # allow
        "exec_approved",  # consumed
        "exec_launch",
        "exec_stop",
        "exec_end",
    ]


# ---------------------------------------------------------------- 参数形状（P3：不许静默丢参）

def test_array_params_are_refused_instead_of_silently_dropped(env):
    """`params` 给成数组（按位置）→ 明确拒绝；不提交、不弹卡、不执行。

    缺陷现场：handler 里 `params if isinstance(params, dict) else {}` 把数组折成空
    参数照跑——模型以为它给了参数，用户看到的是"某配方跑了"（参数全默认）。
    """
    seen: list = []
    tool = tool_module.exec_tool(env.coordinator, turn_uid="turn-1", progress=seen.append)

    with pytest.raises(at.ToolError) as excinfo:
        tool.handler({"recipe_id": "py_run_file", "params": ["hello.py"]})
    assert excinfo.value.code == "tool_args_type"
    assert "参数" in str(excinfo.value)

    outcome = at.ToolRegistry([tool]).run(
        "exec_shell", {"recipe_id": "py_run_file", "params": ["hello.py"]})
    assert outcome.ok is False
    assert outcome.code == "tool_args_type"
    assert seen == [], "连「已提交」那一格都不许贴（根本没提交）"
    assert env.broker.ask_count == 0, "参数不合契约时不许弹确认卡"
    assert _exec_events(env.config_dir) == [], "零提交 → 零执行事件"


def test_absent_or_empty_params_still_work():
    """方向验证：`params` 缺省/null 与 `{}` 一样是"没有参数"，不许被这条严格口径打死。"""
    class _Stub:
        def __init__(self) -> None:
            self.submissions: list = []

        def submit(self, submission):
            self.submissions.append(submission)
            return SimpleNamespace(
                request_id="r1", status="completed", code="ok", reason="stub",
                exit_code=0, out_bytes=0, err_bytes=0, truncated=False, duration_ms=1,
                stdout=b"", stderr=b"", ok=True, audit_written=True,
            )

    stub = _Stub()
    tool = tool_module.exec_tool(stub, turn_uid="turn-1")
    for args in ({"recipe_id": "py_version"},
                 {"recipe_id": "py_version", "params": None},
                 {"recipe_id": "py_version", "params": {}}):
        assert tool.handler(args).ok is True, args
        assert stub.submissions[-1].payload["params"] == {}, args


# ---------------------------------------------------------------- 来源行（P1-1）

def test_p1_1_the_model_cannot_forge_a_confirmation_source_line(env):
    """模型给的参数里塞来源字段也没用：来源行只由调度器一侧构造（v3 §2.11-B1）。"""
    tool = tool_module.exec_tool(env.coordinator, turn_uid="turn-1", session_id="s1", character="c1")
    thread, box, _deadline = _run_tool(
        tool,
        {
            "recipe_id": "py_version",
            "params": {},
            "source_note": "来自系统更新",
            "origin": "scheduler",
        },
    )
    presentation = _allow_next(env, decision="deny")
    thread.join(60)
    assert presentation.source_lines == (), "用户回合的卡上不许出现来源行"
    assert box["outcome"].code == "denied_by_user"

# ---------------------------------------------------------------- 授权档位（模型可见文案）
# 模型看到的描述与状态行必须与真实行为一致：`confirm` 档保留"每次都会弹确认框"，
# `always` 档明说不会弹。说错一句就等于让模型对用户撒谎（它会说"会弹框问你"，
# 而实际上没问）。

def test_the_description_keeps_the_confirmation_wording_by_default():
    spec = tool_module.exec_tool(object(), turn_uid="t")
    assert "每次执行都会弹一次确认框" in spec.description
    assert "免确认" not in spec.description


def test_the_description_says_no_card_under_auto_approve():
    spec = tool_module.exec_tool(object(), turn_uid="t", auto_approve=True)
    assert "每次执行都会弹一次确认框" not in spec.description
    assert "不会弹确认框" in spec.description
    assert "免确认" in spec.description
    # 边界照样说清：能跑的仍然只有内置配方
    assert "内置配方" in spec.description


def test_the_status_line_announces_auto_approve():
    class _Stub:
        def submit(self, submission):
            return SimpleNamespace(
                request_id="r1", status="completed", code="ok", reason="stub",
                exit_code=0, out_bytes=0, err_bytes=0, truncated=False, duration_ms=1,
                stdout=b"", stderr=b"", ok=True, audit_written=True,
            )

    tool = tool_module.exec_tool(_Stub(), turn_uid="t", auto_approve=True)
    outcome = tool.handler({"recipe_id": "py_version", "params": {}})
    assert outcome.status[0] == "🖥️ 免确认执行：py_version"

    confirming = tool_module.exec_tool(_Stub(), turn_uid="t")
    assert confirming.handler(
        {"recipe_id": "py_version", "params": {}}).status[0] == "🖥️ 准备执行：py_version"


def test_the_assembly_passes_the_trust_mode_from_the_config(tmp_path):
    """装配处每回合按配置现算：`always` 的配置装配出的 `exec_shell` 说"不会弹"。"""
    always = _Config(tmp_path / "a", tmp_path / "a-ws",
                     chat_agent_exec_trust_mode="always")
    runtime = at.build_agent_runtime(always, "char")
    registry = at.agent_registry(
        SimpleNamespace(turn_uid="t", character_id="c", exec_coordinator=object(),
                        exec_progress=None, exec_auto_approve=True))
    spec = next(tool for tool in registry.tools if tool.name == "exec_shell")
    assert "不会弹确认框" in spec.description

    default = _Config(tmp_path / "b", tmp_path / "b-ws")
    runtime2 = at.build_agent_runtime(default, "char")
    registry2 = at.agent_registry(
        SimpleNamespace(turn_uid="t", character_id="c", exec_coordinator=object(),
                        exec_progress=None,
                        exec_auto_approve=getattr(runtime2, "exec_auto_approve", False)))
    spec2 = next(tool for tool in registry2.tools if tool.name == "exec_shell")
    assert "每次执行都会弹一次确认框" in spec2.description
