# -*- coding: utf-8 -*-
"""定时任务工具面装配用例（`pet/scheduler/runtime.make_tool_runner`）。

**这份用例守的是"创建能过、到点必失败"**：`policy.TOOL_CAPABILITIES` 收了某个工具，
而工具面装不上它时，创建期一切正常、到点一律 `failed/tool_error`——最差的一种形态，
因为它只在用户等了一整天之后才暴露。所以这里钉住四件事：

1. 记忆工具按 **character** 装上了，写进的是那个角色的 `memory.json`（S-MEM-1..2）；
2. `character` 缺失 → 不挂记忆工具（fail-closed），不是"记到默认角色上"（S-MEM-3）；
3. 工具面不再裸奔：逐工具审计只记长度、动作红线写 `lesson_gate` 行（S-MEM-4..5）；
4. 无人 / 无呈现面时记忆**零写入**（S-MEM-6），且能力表与真实可达工具之间有漂移守卫
   （S-MEM-7）。

时序全部走注入时钟 + 同步 `spawn`：没有 sleep，也没有线程调度可赌。
"""

from __future__ import annotations

import json
import os
from datetime import timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from pet.chat import agent_tools
from pet.chat.memory import ChatMemory, memory_path
from pet.scheduler import policy, runtime as runtime_module, store, timeline
from tests.scheduler_harness import Harness, tool_action

UTC_ISO = "%Y-%m-%dT%H:%M:%SZ"


@pytest.fixture(autouse=True)
def _harness_cleanup():
    yield
    from tests.scheduler_harness import stop_all

    stop_all()


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


class _Config:
    """`make_tool_runner` 需要的那几个读口（`dir` / `instance_id` / `get` / `web_search`）。"""

    def __init__(self, config_dir, **values) -> None:
        self.dir = str(config_dir)
        self.instance_id = str(values.pop("instance_id", ""))
        self.web_search = values.pop("web_search", None)
        self._values = dict(values)

    def get(self, key, default=None):
        return self._values.get(key, default)


def _full_config(config_dir):
    """**全开**的配置：白名单根、工作区写、联网检索都开，用来问"到底挂得上哪些工具"。"""
    from types import SimpleNamespace

    workspace = config_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return _Config(
        config_dir,
        chat_agent_write_enabled=True,
        chat_agent_write_root=str(workspace),
        web_search=SimpleNamespace(enabled=True),
    )


def _memory_file(config_dir, character: str, instance_id: str = ""):
    return memory_path(config_dir, instance_id, character)


def _entries(path) -> list[dict]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get("entries") or []


def _tool_audit_rows(config_dir, instance_id: str = "") -> list[dict]:
    path = store.tool_audit_path(config_dir, instance_id)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


# ---------------------------------------------------------------- S-MEM-1 装配

def test_s_mem_1_a_scheduled_remember_writes_the_task_character_memory(qt_app, tmp_path):
    """到点真的把创建时固定的那句话写进该角色的 `memory.json`（零 LLM 参与）。"""
    config = _Config(tmp_path)
    runner = runtime_module.make_tool_runner(config)
    harness = Harness(tmp_path, tool_runner=runner)
    harness.add_task(kind="at", title="记住周会改期",
                     action=tool_action("memory_remember", text="周会改到周四下午三点"))
    task = harness.service.tasks()[0]
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()

    ends = [record for record in _occurrence_ends(harness)
            if record.get("task_id") == task["task_id"]]
    assert [(record["status"], record["code"]) for record in ends] == [("executed", "ok")]
    entries = _entries(_memory_file(tmp_path, "0"))
    assert [entry.get("text") for entry in entries] == ["周会改到周四下午三点"]


def test_s_mem_2_each_character_gets_its_own_memory_and_registry(tmp_path, monkeypatch):
    """注册表按 character 缓存：同角色复用一份，不同角色各写各的记忆文件。"""
    built: list[str] = []
    original = runtime_module._build_registry  # noqa: SLF001 - 观测装配次数

    def _spy(config, character):
        built.append(character)
        return original(config, character)

    monkeypatch.setattr(runtime_module, "_build_registry", _spy)
    runner = runtime_module.make_tool_runner(_Config(tmp_path))

    for character in ("0", "0", "1"):
        ok, _code, _text = runner(
            "memory_remember", {"text": f"角色 {character} 的一条记忆"}, character=character)
        assert ok, "记忆工具必须挂得上（能力表收了 memory_remember）"

    assert built == ["0", "1"], f"装配次数/顺序不对：{built}"
    assert [entry["text"] for entry in _entries(_memory_file(tmp_path, "0"))] == ["角色 0 的一条记忆"]
    assert [entry["text"] for entry in _entries(_memory_file(tmp_path, "1"))] == ["角色 1 的一条记忆"]


# ---------------------------------------------------------------- S-MEM-3 fail-closed

def test_s_mem_3_without_a_character_no_memory_tool_is_mounted(tmp_path):
    """character 缺失 → 不挂记忆工具：一句长期事实记进谁的记忆，不能靠猜。"""
    registry = runtime_module._build_registry(_Config(tmp_path), "")  # noqa: SLF001
    assert registry is not None and "memory_remember" not in registry.names
    assert registry._lesson_source is None, "没有角色就没有红线来源"  # noqa: SLF001

    runner = runtime_module.make_tool_runner(_Config(tmp_path))
    ok, code, text = runner("memory_remember", {"text": "不该落盘的记忆"}, character="")

    assert ok is False and code in ("unknown_tool", "tool_unavailable"), (code, text)
    assert not list(tmp_path.rglob("memory.json")), "character 缺失时不许写任何记忆文件"


def test_s_mem_3_a_broken_memory_path_still_keeps_the_other_tools(tmp_path, monkeypatch):
    """记忆路径解析失败 → 只少掉记忆这一族，读文件那一族与逐工具审计照旧（可用性方向）。"""
    from pet.chat import memory as memory_module

    def _boom(*_args, **_kwargs):
        raise OSError("路径不可用")

    monkeypatch.setattr(memory_module, "memory_path", _boom)
    registry = runtime_module._build_registry(_Config(tmp_path), "0")  # noqa: SLF001

    assert registry is not None
    assert "memory_remember" not in registry.names
    assert "fs_read" in registry.names
    assert registry._audit is not None, "没有记忆不该连工具审计都没有"  # noqa: SLF001
    assert registry._lesson_source is None  # noqa: SLF001


# ---------------------------------------------------------------- S-MEM-4 审计

def test_s_mem_4_tool_audit_records_lengths_never_the_text(tmp_path):
    """逐工具审计真的写了一行，且正文**只留长度**（定时任务的审计不新增存正文）。"""
    text = "周五之前把合同发给法务"
    runner = runtime_module.make_tool_runner(_Config(tmp_path))

    ok, _code, _text = runner("memory_remember", {"text": text}, character="0")
    assert ok

    rows = _tool_audit_rows(tmp_path)
    assert [row.get("tool") for row in rows] == ["memory_remember"], rows
    assert rows[0]["ok"] is True
    assert rows[0]["args"] == {"text_chars": len(text)}, "正文只许留长度"
    raw = store.tool_audit_path(tmp_path).read_text(encoding="utf-8")
    assert text not in raw, "审计文件里不许出现记忆正文"
    assert rows[0]["character"] == "0"
    assert rows[0]["session"] == "scheduler"


def test_s_mem_5_a_red_line_on_memory_write_is_gated_and_audited(tmp_path):
    """动作红线在定时路径同样生效：约束先进结果文本，再单独留一行 `lesson_gate`。"""
    memory_file = _memory_file(tmp_path, "0")
    added = ChatMemory(memory_file).add("不要把密码或密钥写进记忆", source="manual", layer="lesson")
    assert added is not None

    runner = runtime_module.make_tool_runner(_Config(tmp_path))
    ok, _code, text = runner("memory_remember", {"text": "记住我不吃香菜"}, character="0")

    assert ok, "红线是约束不是拒绝：本次写入仍然成功"
    assert "红线" in text, f"命中的 lesson 必须贴在结果最前面：{text[:80]}"
    tools_audited = [row.get("tool") for row in _tool_audit_rows(tmp_path)]
    assert tools_audited == ["memory_remember", agent_tools.LESSON_GATE_EVENT], tools_audited


# ---------------------------------------------------------------- S-MEM-6 无人零写入

def test_s_mem_6_absent_means_zero_writes(qt_app, tmp_path):
    """无人 → 不派发、不写入：记忆是 A3，授权模型一个字都没改。"""
    config_dir = tmp_path / "absent"
    harness = Harness(config_dir, tool_runner=runtime_module.make_tool_runner(_Config(config_dir)))
    harness.delivery.quiet = True
    harness.add_task(kind="at", title="记住周会改期",
                     action=tool_action("memory_remember", text="不该写进去的记忆"))
    task = harness.service.tasks()[0]
    harness.clock.moment = timeline.parse_iso_utc(task["schedule"]["at_utc"]) + timedelta(seconds=2)

    harness.service.replan_now()

    ends = [record for record in _occurrence_ends(harness) if record.get("task_id") == task["task_id"]]
    assert [(record["status"], record["code"]) for record in ends] == [("skipped", "absent")]
    assert not _memory_file(config_dir, "0").exists(), "无人不许写记忆"


def test_s_mem_6_no_surface_means_zero_writes(qt_app, tmp_path):
    """有窗口全藏起来（无呈现面）→ 同样零写入，原因码是 `no_surface`。"""
    config_dir = tmp_path / "no_surface"
    harness = Harness(config_dir, tool_runner=runtime_module.make_tool_runner(_Config(config_dir)))
    harness.delivery.surface = False
    harness.add_task(kind="at", title="记住周会改期",
                     action=tool_action("memory_remember", text="也不该写进去的记忆"))
    task = harness.service.tasks()[0]
    harness.clock.moment = timeline.parse_iso_utc(task["schedule"]["at_utc"]) + timedelta(seconds=2)

    harness.service.replan_now()

    ends = [record for record in _occurrence_ends(harness) if record.get("task_id") == task["task_id"]]
    assert [(record["status"], record["code"]) for record in ends] == [("skipped", "no_surface")]
    assert not _memory_file(config_dir, "0").exists(), "无呈现面也不许写记忆"


# ---------------------------------------------------------------- S-MEM-7 漂移守卫

def test_s_mem_7_every_declared_capability_is_reachable_or_explicitly_unmounted(tmp_path):
    """能力表 ↔ 真实可达工具：要么真的挂得上，要么明确登记成"装配不到"。

    这条守卫的存在理由就是本节的开头：能力表收了工具而工具面装不上，用户看到的是
    "创建成功、到点必失败"。新增工具时它会强制你做一次选择，而不是悄悄留在原地。
    """
    registry = runtime_module._build_registry(_full_config(tmp_path), "0")  # noqa: SLF001
    assert registry is not None
    mounted = set(registry.names)
    declared = set(policy.TOOL_CAPABILITIES)
    gap = declared - mounted

    assert gap == set(runtime_module.UNMOUNTED_TOOLS), (
        f"能力表与工具面漂移：装不上又没登记的工具={sorted(gap - set(runtime_module.UNMOUNTED_TOOLS))}，"
        f"登记了但已经装上了的={sorted(set(runtime_module.UNMOUNTED_TOOLS) - gap)}"
    )
    assert "memory_remember" in mounted, "memory_remember 必须真的挂得上（本节的改动点）"
    assert "memory_forget" not in declared, "忘记是删除，不进定时任务能力表"
    assert "screen_ocr" in gap and "screen_look" in gap


# ---------------------------------------------------------------- S-MEM-8 锁冲突

def test_s_mem_8_a_memory_lock_conflict_is_visible_not_silent(qt_app, tmp_path):
    """记忆文件被占用 → `failed/tool_error`，原因码进审计，面板与气泡都看得见。

    记忆写入失败不许"什么都没发生"：用户以为到点记下了，其实一条都没有。
    """
    from PySide6.QtCore import QLockFile

    from pet.chat.memory import lock_path_for

    memory_file = _memory_file(tmp_path, "0")
    memory_file.parent.mkdir(parents=True, exist_ok=True)
    holder = QLockFile(str(lock_path_for(memory_file)))
    assert holder.tryLock(500), "用例自己要先拿住那把跨进程锁"
    try:
        harness = Harness(tmp_path, tool_runner=runtime_module.make_tool_runner(_Config(tmp_path)))
        harness.add_task(kind="at", title="记住周会改期",
                         action=tool_action("memory_remember", text="锁冲突时写不进去的记忆"))
        task = harness.service.tasks()[0]
        harness.clock.moment = (
            timeline.parse_iso_utc(task["schedule"]["at_utc"]) + timedelta(seconds=2))

        harness.service.replan_now()

        ends = [record for record in _occurrence_ends(harness)
                if record.get("task_id") == task["task_id"]]
        assert [(record["status"], record["code"]) for record in ends] == [("failed", "tool_error")]
        assert ends[0].get("detail") == "memory_lock_conflict", ends[0]
        row = next(item for item in harness.service.snapshot()
                   if item["task_id"] == task["task_id"])
        assert row["badge"] == "!", "失败必须在面板上带角标"
        assert harness.delivery.total() >= 1, "失败必须有一条用户可见的气泡/暂存"
        assert not memory_file.exists() or not _entries(memory_file), "锁冲突时一条都不许落盘"
    finally:
        holder.unlock()


def _occurrence_ends(harness) -> list[dict]:
    path = harness.service.store_paths()["audit"]
    if not os.path.exists(path):
        return []
    rows = []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        record = json.loads(line)
        if record.get("event") == "occurrence_end":
            rows.append(record)
    return rows
