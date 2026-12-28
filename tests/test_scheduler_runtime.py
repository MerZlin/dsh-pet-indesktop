# -*- coding: utf-8 -*-
"""定时任务工具面装配用例（`pet/scheduler/runtime.make_tool_runner`）。

**这份用例守的是"创建能过、到点必失败"**：`policy.TOOL_CAPABILITIES` 收了某个工具，
而工具面装不上它时，创建期一切正常、到点一律 `failed/tool_error`——最差的一种形态，
因为它只在用户等了一整天之后才暴露。所以这里钉住这些事：

1. 记忆工具按 **character（角色 id）** 装上了，写进的是那个角色的 `memory.json`，
   而且用**聊天侧的读取路径**能读到同一条（S-MEM-1..2）；
2. `character` 缺失 → 不挂记忆工具（fail-closed），不是"记到默认角色上"（S-MEM-3）；
3. 工具面不再裸奔：逐工具审计只记长度、动作红线写 `lesson_gate` 行（S-MEM-4..5）；
4. 无人 / 无呈现面时记忆**零写入**（S-MEM-6），且能力表与真实可达工具之间有漂移守卫
   （S-MEM-7）；
5. 创建期要求的参数名必须等于**真实 ToolSpec 的 required**（S-MEM-9）——`fs_write`
   曾经写的是 `text` 而真实工具读 `content`，定时写入变成"创建空文件/清空已有文件"；
6. 注册表缓存键含**配置指纹**（S-MEM-10..11）：关掉写入开关、改掉工作区根之后，
   旧的授权不许继续生效。

角色 id 一律用真实值（`catalog.DEFAULT_CHARACTER` / 另一个真实存在的形象 id），
不再用数字自证——数字曾经让"写错角色"这条缺陷自洽地通过。

时序全部走注入时钟 + 同步 `spawn`：没有 sleep，也没有线程调度可赌。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from pet.catalog import DEFAULT_CHARACTER
from pet.chat import agent_tools
from pet.chat.memory import ChatMemory, memory_path
from pet.chat.session_store import SessionStore
from pet.config import Config
from pet.scheduler import model, policy, runtime as runtime_module, store, timeline
from tests.scheduler_harness import Harness, config_double_extra_attributes, tool_action

UTC_ISO = "%Y-%m-%dT%H:%M:%SZ"
#: 第二个真实形象 id（多角色隔离用；两个都是单段目录名）。
OTHER_CHARACTER = "big_blue_fat_fish"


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
    """`make_tool_runner` 读到的配置面，**逐字借用真实 `Config` 的实现**。

    为什么不再自己写一份：这里曾经自带一个 `.web_search` 属性，而真实 `Config`
    **没有**它——联网设置挂在 `data["chat"]` 下，只经 `chat_settings()` 取得。
    替身比真货"更好用"，于是 `runtime._build_registry` 里那句
    `getattr(config, "web_search", None)` 永远拿到 None：用户在设置里开了联网搜索，
    定时任务里从来没有 `web_search` / `web_fetch`，创建期还被能力表放行，到点必失败。
    替身必须与真货**同形**，否则用例测的是替身自己（守卫见
    `test_the_config_double_has_no_attribute_the_real_config_lacks`）。
    """

    #: `get` 读的就是 `self.data`；`chat_settings()` 也只依赖 `self.data`。
    #: 直接绑定真实实现，替身与真货不会各写一份解析逻辑。
    get = Config.get
    chat_settings = Config.chat_settings

    def __init__(self, config_dir, **values) -> None:
        self.dir = str(config_dir)
        self.instance_id = str(values.pop("instance_id", ""))
        self.data = dict(values)

    def set(self, key, value) -> None:
        """用例里"用户在设置页改了配置"（缓存指纹必须因此失效）。只改内存，不落盘。"""
        self.data[str(key)] = value


def _web_chat(*, enabled: bool = True, fetch_pages: bool = True,
              engine: str = "baidu") -> dict:
    """`config.data["chat"]` 里的联网段（形状与 `WebSearchSettings.from_dict` 对齐）。"""
    return {"web_search": {"enabled": bool(enabled), "engine": engine,
                           "max_results": 5, "fetch_pages": bool(fetch_pages)}}


def _full_config(config_dir):
    """**全开**的配置：白名单根、工作区写、联网检索都开，用来问"到底挂得上哪些工具"。"""
    workspace = config_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return _Config(
        config_dir,
        chat_agent_write_enabled=True,
        chat_agent_write_root=str(workspace),
        chat=_web_chat(),
    )


@pytest.fixture(autouse=True)
def _deterministic_default_fs_roots(monkeypatch, tmp_path):
    """默认只读根显式指向本用例真实存在的临时目录，不赌宿主家目录目录或 lru_cache 暖机顺序。"""
    root = tmp_path / "default-read-root"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("pet.chat.agent_tools.default_fs_roots", lambda use_qt=True: (root,))


def _memory_file(config_dir, character: str, instance_id: str = ""):
    """调度器侧写入的记忆路径（`runtime._memory_face` 用的那个函数）。"""
    return memory_path(config_dir, instance_id, character)


def _chat_memory_file(config_dir, character: str, instance_id: str = ""):
    """**聊天侧**的读取路径，逐字照抄 `pet/chat/widgets.py` 的
    `ChatMemory(self.store.root / self.character_id / "memory.json")`。

    刻意不调 `memory_path`：这条路径是"用户真的能否看到那条记忆"的判据，
    必须由读侧自己算出来，否则写入与读取用同一个函数自证，写错角色也照样绿。
    """
    return SessionStore(config_dir, instance_id).root / character / "memory.json"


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
    """到点真的把创建时固定的那句话写进该角色的 `memory.json`（零 LLM 参与）。

    `character` 是**角色 id**（默认角色 `shenshen`）。断言用的是聊天侧读取路径：
    任务报"执行成功"而聊天窗口永远看不到那条记忆，就是这条用例要拦的形态。
    """
    config = _Config(tmp_path)
    runner = runtime_module.make_tool_runner(config)
    harness = Harness(tmp_path, tool_runner=runner)
    harness.add_task(kind="at", title="记住周会改期", character=DEFAULT_CHARACTER,
                     action=tool_action("memory_remember", text="周会改到周四下午三点"))
    task = harness.service.tasks()[0]
    assert task["character"] == DEFAULT_CHARACTER
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()

    ends = [record for record in _occurrence_ends(harness)
            if record.get("task_id") == task["task_id"]]
    assert [(record["status"], record["code"]) for record in ends] == [("executed", "ok")]
    written = _memory_file(tmp_path, DEFAULT_CHARACTER)
    chat_side = _chat_memory_file(tmp_path, DEFAULT_CHARACTER)
    assert chat_side == written, "写入路径必须与聊天侧读取路径同源"
    texts = [entry.get("text") for entry in ChatMemory(chat_side).load()]
    assert texts == ["周会改到周四下午三点"], (
        f"聊天侧 {chat_side} 读不到那条记忆：{texts}；"
        f"目录下现有：{sorted(str(p) for p in tmp_path.rglob('memory.json'))}"
    )


def test_s_mem_2_each_character_gets_its_own_memory_and_registry(tmp_path, monkeypatch):
    """注册表按「角色 + 配置指纹」缓存：同角色复用一份，不同角色各写各的记忆文件。"""
    built: list[str] = []
    original = runtime_module._build_registry  # noqa: SLF001 - 观测装配次数

    def _spy(config, character):
        built.append(character)
        return original(config, character)
    monkeypatch.setattr(runtime_module, "_build_registry", _spy)
    runner = runtime_module.make_tool_runner(_Config(tmp_path))

    for character in (DEFAULT_CHARACTER, DEFAULT_CHARACTER, OTHER_CHARACTER):
        ok, _code, _text = runner(
            "memory_remember", {"text": f"角色 {character} 的一条记忆"}, character=character)
        assert ok, "记忆工具必须挂得上（能力表收了 memory_remember）"

    assert built == [DEFAULT_CHARACTER, OTHER_CHARACTER], f"装配次数/顺序不对：{built}"
    mine = [entry["text"] for entry in
            ChatMemory(_chat_memory_file(tmp_path, DEFAULT_CHARACTER)).load()]
    other = [entry["text"] for entry in
             ChatMemory(_chat_memory_file(tmp_path, OTHER_CHARACTER)).load()]
    assert mine == [f"角色 {DEFAULT_CHARACTER} 的一条记忆"]
    assert other == [f"角色 {OTHER_CHARACTER} 的一条记忆"]


# ---------------------------------------------------------------- S-MEM-3 fail-closed

def test_s_mem_3_without_a_character_no_memory_tool_is_mounted(tmp_path):
    """character 缺失 → 不挂记忆工具：一句长期事实记进谁的记忆，不能靠猜。"""
    registry, cacheable = runtime_module._build_registry(  # noqa: SLF001
        _Config(tmp_path), "")
    assert registry is not None and "memory_remember" not in registry.names
    assert registry._lesson_source is None, "没有角色就没有红线来源"  # noqa: SLF001
    assert cacheable is True, "character 缺失是**有意的** fail-closed，可以缓存"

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
    registry, cacheable = runtime_module._build_registry(  # noqa: SLF001
        _Config(tmp_path), DEFAULT_CHARACTER)

    assert registry is not None
    assert cacheable is False, "降级装配不许进缓存（环境恢复后要能自愈）"
    assert "memory_remember" not in registry.names
    assert "fs_read" in registry.names
    assert registry._audit is not None, "没有记忆不该连工具审计都没有"  # noqa: SLF001
    assert registry._lesson_source is None  # noqa: SLF001


# ---------------------------------------------------------------- S-MEM-4 审计

def test_s_mem_4_tool_audit_records_lengths_never_the_text(tmp_path):
    """逐工具审计真的写了一行，且正文**只留长度**（定时任务的审计不新增存正文）。"""
    text = "周五之前把合同发给法务"
    runner = runtime_module.make_tool_runner(_Config(tmp_path))

    ok, _code, _text = runner("memory_remember", {"text": text}, character=DEFAULT_CHARACTER)
    assert ok

    rows = _tool_audit_rows(tmp_path)
    assert [row.get("tool") for row in rows] == ["memory_remember"], rows
    assert rows[0]["ok"] is True
    assert rows[0]["args"] == {"text_chars": len(text)}, "正文只许留长度"
    raw = store.tool_audit_path(tmp_path).read_text(encoding="utf-8")
    assert text not in raw, "审计文件里不许出现记忆正文"
    assert rows[0]["character"] == DEFAULT_CHARACTER
    assert rows[0]["session"] == "scheduler"


def test_s_mem_5_a_red_line_on_memory_write_is_gated_and_audited(tmp_path):
    """动作红线在定时路径同样生效：约束先进结果文本，再单独留一行 `lesson_gate`。"""
    memory_file = _memory_file(tmp_path, DEFAULT_CHARACTER)
    added = ChatMemory(memory_file).add("不要把密码或密钥写进记忆", source="manual", layer="lesson")
    assert added is not None

    runner = runtime_module.make_tool_runner(_Config(tmp_path))
    ok, _code, text = runner("memory_remember", {"text": "记住我不吃香菜"}, character=DEFAULT_CHARACTER)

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
    assert not _memory_file(config_dir, DEFAULT_CHARACTER).exists(), "无人不许写记忆"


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
    assert not _memory_file(config_dir, DEFAULT_CHARACTER).exists(), "无呈现面也不许写记忆"


# ---------------------------------------------------------------- S-MEM-7 漂移守卫

def test_s_mem_7_every_declared_capability_is_reachable_or_explicitly_unmounted(tmp_path):
    """能力表 ↔ 真实可达工具：要么真的挂得上，要么明确登记成"装配不到"。

    这条守卫的存在理由就是本节的开头：能力表收了工具而工具面装不上，用户看到的是
    "创建成功、到点必失败"。新增工具时它会强制你做一次选择，而不是悄悄留在原地。
    """
    registry, _cacheable = runtime_module._build_registry(  # noqa: SLF001
        _full_config(tmp_path), DEFAULT_CHARACTER)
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

    memory_file = _memory_file(tmp_path, DEFAULT_CHARACTER)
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


# ---------------------------------------------------------------- S-MEM-9 参数名漂移守卫

# ---------------------------------------------------------------- K4 发现类不开放给定时任务

def test_k4_discovery_tools_are_refused_at_creation_time():
    """K4 的发现类只读工具**不开放**给定时任务：创建期直接拒，不是"创建能过、到点才失败"。

    它们确实只读，但一次调用会递归遍历整棵目录、批量读 16 个文件；定时任务多半在
    无人时触发，把这种扫描挂上去等于把成本与噪声交给定时器。放开必须先单独决定
    扫描预算与在场要求——所以这里钉住"能力表没有它们 + 创建期拒"，而不是靠
    "工具面刚好没挂"这种偶然事实。
    """
    for tool in ("fs_find", "fs_grep", "fs_read_many"):
        assert policy.tool_capability(tool) is None, f"{tool} 不该进 TOOL_CAPABILITIES"
        assert policy.tool_mounted(tool) is False
        draft = {
            "title": "扫一下项目里的 py",
            "kind": "at",
            "schedule": {"at": "2026-10-27T09:00:00+08:00"},
            "action": tool_action(tool, pattern="*.py", paths=["a.txt"]),
            "character": DEFAULT_CHARACTER,
        }
        task, code = model.build_task(
            draft, now=datetime(2026, 10, 26, 12, 0, 0, tzinfo=timezone.utc))
        assert task is None, f"{tool} 的动作必须零落盘"
        assert code == model.REJECT_SCHEMA_INVALID


def test_k4b_directory_tools_are_refused_at_creation_time():
    """K4B 的目录操作**不开放**给定时任务：能力表不收、创建期拒、装配面也不挂。

    与发现类不同，这批工具会真的移动/删除用户的文件（删除是移进删除区，但用户看到
    的就是"东西不在了"）。定时任务在无人时触发、没有确认面，所以三个方向都要钉住：
    ① 能力表没有它们；② 创建期 `build_task` 直接拒（不是"创建能过、到点才失败"）；
    ③ 调度器真实工具面里也没有它们（装配点只调 `write_tools`，不调目录工具工厂）。
    """
    tools = ("fs_mkdir", "fs_copy", "fs_delete", "fs_restore", "fs_batch")
    for tool in tools:
        assert policy.tool_capability(tool) is None, f"{tool} 不该进 TOOL_CAPABILITIES"
        assert policy.tool_mounted(tool) is False
        draft = {
            "title": "到点把报告复制一份",
            "kind": "at",
            "schedule": {"at": "2026-10-27T09:00:00+08:00"},
            "action": tool_action(tool, path="a.txt", source="a.txt", target="b.txt",
                                 operations=[]),
            "character": DEFAULT_CHARACTER,
        }
        task, code = model.build_task(
            draft, now=datetime(2026, 10, 26, 12, 0, 0, tzinfo=timezone.utc))
        assert task is None, f"{tool} 的动作必须零落盘"
        assert code == model.REJECT_SCHEMA_INVALID


def test_k4b_directory_tools_are_not_on_the_scheduler_tool_face(tmp_path):
    """装配面：调度器的注册表里没有目录工具（即使写开关是开的）。"""
    registry, _cacheable = runtime_module._build_registry(  # noqa: SLF001
        _full_config(tmp_path), DEFAULT_CHARACTER)
    assert registry is not None
    mounted = set(registry.names)
    assert {"fs_write", "fs_edit", "fs_undo", "fs_move"} <= mounted
    assert not (mounted & {"fs_mkdir", "fs_copy", "fs_delete", "fs_restore", "fs_batch"}), (
        sorted(mounted & {"fs_mkdir", "fs_copy", "fs_delete", "fs_restore", "fs_batch"})
    )


def test_s_mem_9_creation_param_names_equal_the_real_tool_specs(tmp_path):
    """创建期要求的参数名 == 真实 `ToolSpec` 的 `required`（两向都不许漂）。

    这条守卫的来历是真实的破坏：`policy.TOOL_CAPABILITIES["fs_write"]` 写的是
    `("path", "text")`，而真实工具只读 `content`——模型按 policy 的 schema 传
    `{"path":..., "text":...}`，到点 `fs_write` 拿到空 `content`，于是**创建空文件
    或清空已有文件，还报成功**。反过来 `fs_edit` 只要求 `path`，缺
    `old_text/new_text` 也能创建，到点必失败。

    所以断言取等号，不是子集：多一个键（`text`）就是"创建期教的参数名没人读"，
    少一个键（`old_text`）就是"创建期放过了注定失败的任务"。
    """
    registry, _cacheable = runtime_module._build_registry(  # noqa: SLF001
        _full_config(tmp_path), DEFAULT_CHARACTER)
    assert registry is not None
    specs = {tool.name: tool for tool in registry.tools}
    checked = []
    for name, capability in policy.TOOL_CAPABILITIES.items():
        if name in runtime_module.UNMOUNTED_TOOLS:
            assert name not in specs, f"{name} 登记成装配不到，却又真的挂上了"
            continue
        spec = specs.get(name)
        assert spec is not None, f"能力表里的 {name} 没挂上（漂移守卫见 S-MEM-7）"
        required = set((spec.parameters or {}).get("required") or ())
        assert set(capability.keys) == required, (
            f"{name} 的创建期参数名与真实 ToolSpec 不一致："
            f"policy={sorted(capability.keys)}，ToolSpec.required={sorted(required)}"
        )
        checked.append(name)
    assert {"fs_write", "fs_edit", "fs_move", "memory_remember"} <= set(checked)


def test_s_mem_9_a_scheduled_fs_write_writes_the_content_it_was_created_with(qt_app, tmp_path):
    """到点 `fs_write` 落盘的必须是创建时那句话（不是空文件、不是清空已有文件）。"""
    config_dir = tmp_path / "write"
    config = _full_config(config_dir)
    workspace = config_dir / "workspace"
    target = workspace / "notes.txt"
    target.write_text("原有内容不能被清空\n", encoding="utf-8")

    harness = Harness(config_dir, tool_runner=runtime_module.make_tool_runner(config))
    harness.add_task(kind="at", title="把结论写进笔记",
                     action=tool_action("fs_write", path="notes.txt", content="结论：周四下午三点"),
                     now=None)
    task = harness.service.tasks()[0]
    assert task["action"]["args"] == {"path": "notes.txt", "content": "结论：周四下午三点"}
    harness.clock.moment = (
        timeline.parse_iso_utc(task["schedule"]["at_utc"]) + timedelta(seconds=2))

    harness.service.replan_now()

    ends = [record for record in _occurrence_ends(harness)
            if record.get("task_id") == task["task_id"]]
    assert [(record["status"], record["code"]) for record in ends] == [("executed", "ok")]
    assert target.read_text(encoding="utf-8") == "结论：周四下午三点", (
        "定时 fs_write 的参数名必须与真实工具一致：写空/清空就是这条缺陷回来")


# ---------------------------------------------------------------- S-MEM-10 缓存不许吃掉设置

def test_s_mem_10_disabling_write_takes_effect_on_a_warm_registry(tmp_path):
    """先跑一次形成缓存 → 关掉「允许写文件」→ 同一角色再跑写工具必须失败。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = _Config(tmp_path, chat_agent_write_enabled=True,
                     chat_agent_write_root=str(workspace))
    runner = runtime_module.make_tool_runner(config)

    ok, _code, text = runner("fs_write", {"path": "a.txt", "content": "第一版"},
                             character=DEFAULT_CHARACTER)
    assert ok, text
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "第一版"

    config.set("chat_agent_write_enabled", False)
    ok, code, text = runner("fs_write", {"path": "b.txt", "content": "不该写进去"},
                            character=DEFAULT_CHARACTER)
    assert ok is False, "关掉写入开关后旧注册表的写工具还在生效（缓存键缺配置指纹）"
    assert code in ("unknown_tool", "tool_unavailable"), (code, text)
    assert not (workspace / "b.txt").exists(), "关掉写入开关后不许再落盘"


def test_s_mem_11_changing_the_workspace_root_moves_within_the_new_root(tmp_path):
    """改工作区根 → 搬移必须落在新根；旧根里的源文件不许被真删。"""
    workspace_a = tmp_path / "ws_a"
    workspace_b = tmp_path / "ws_b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    (workspace_a / "old.txt").write_text("旧根里的文件\n", encoding="utf-8")
    (workspace_b / "new.txt").write_text("新根里的文件\n", encoding="utf-8")

    config = _Config(tmp_path, chat_agent_write_enabled=True,
                     chat_agent_write_root=str(workspace_a))
    runner = runtime_module.make_tool_runner(config)
    # 先形成缓存（旧根）
    ok, _code, text = runner("fs_write", {"path": "warm.txt", "content": "预热"},
                             character=DEFAULT_CHARACTER)
    assert ok, text

    config.set("chat_agent_write_root", str(workspace_b))
    ok, _code, text = runner(
        "fs_move", {"source": "new.txt", "target": "archive/new.txt"},
        character=DEFAULT_CHARACTER)
    assert ok, text
    assert (workspace_b / "archive" / "new.txt").exists(), "搬移必须落在新根"
    assert not (workspace_b / "new.txt").exists()

    # 旧根的文件不能借旧注册表被搬走/真删
    ok, code, text = runner(
        "fs_move", {"source": str(workspace_a / "old.txt"), "target": "stolen.txt"},
        character=DEFAULT_CHARACTER)
    assert ok is False, "改根之后旧根不再是工作区，源必须被拒"
    assert code == "fs_outside_workspace", (code, text)
    assert (workspace_a / "old.txt").exists(), "旧根的源文件不许被真删"


# ---------------------------------------------------------------- S-WEB 联网工具真的挂得上

def test_the_config_double_has_no_attribute_the_real_config_lacks(tmp_path):
    """**替身同形守卫**：假 `_Config` 不许提供真实 `Config` 没有的属性。

    这条守卫是防御"上一类缺陷再次被掩盖"的关键：`_Config` 曾经自带 `.web_search`，
    而真实 `Config` 根本没有这个属性（`hasattr(Config, "web_search") is False`）。
    替身比真货更好用 → `_build_registry` 里读不到设置的死代码永远绿着。

    守卫方式：把替身与**真实** `Config` 的属性面（实例 + 类）求差；多出来的每个名字
    都必须在本用例里显式豁免（目前一个都没有，所以断言取空集）。
    """
    fake = _Config(tmp_path / "fake", chat=_web_chat())

    assert config_double_extra_attributes(fake, tmp_path / "real") == [], (
        "假 _Config 提供了真实 Config 没有的属性：替身与真货不同形，"
        "读到它的产品代码在生产环境里永远拿到 None")
    assert hasattr(Config, "chat_settings"), "联网设置的真入口是 chat_settings()"
    assert hasattr(Config, "web_search") is False, (
        "真实 Config 没有 web_search：一旦它真有了，本守卫与 _web_settings 都要复核")


def test_the_real_config_mounts_the_web_tools_the_user_enabled(tmp_path):
    """真实 `Config` + 设置里开了联网 → 定时任务工具面真的有 `web_search`/`web_fetch`。

    这里刻意用**真货**跑装配：`getattr(config, "web_search", None)` 那种写法在这条
    用例下必然露馅（真实 `Config` 没有该属性 → 永远不挂 web 工具）。
    """
    real = Config(base=tmp_path / "base")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    real.data["chat_agent_write_enabled"] = True
    real.data["chat_agent_write_root"] = str(workspace)
    real.data["chat"] = _web_chat(enabled=True, fetch_pages=True)

    registry, cacheable = runtime_module._build_registry(real, "")  # noqa: SLF001
    assert registry is not None and cacheable is True
    assert {"web_search", "web_fetch"} <= set(registry.names), (
        f"设置里开了联网，定时任务却没有 web 工具：{sorted(registry.names)}")

    real.data["chat"] = _web_chat(enabled=True, fetch_pages=False)
    registry, _cacheable = runtime_module._build_registry(real, "")  # noqa: SLF001
    assert "web_search" in registry.names
    assert "web_fetch" not in registry.names, "fetch_pages 关掉就不许挂 web_fetch"

    real.data["chat"] = _web_chat(enabled=False)
    registry, _cacheable = runtime_module._build_registry(real, "")  # noqa: SLF001
    assert "web_search" not in registry.names and "web_fetch" not in registry.names


def test_web_settings_are_part_of_the_cache_fingerprint(tmp_path):
    """联网设置进配置指纹：设置里关掉联网之后，旧注册表（还挂着 web 工具）必须作废。

    探针用空搜索词：`web_search` 在发请求**之前**就把它拒成 `web_empty_query`，
    所以这条用例不碰网络；工具没挂上时同一个调用返回 `unknown_tool`。
    """
    config = _full_config(tmp_path)
    runner = runtime_module.make_tool_runner(config)

    ok, code, _text = runner("web_search", {"query": ""}, character="")
    assert (ok, code) == (False, "web_empty_query"), (ok, code)

    config.data["chat"] = _web_chat(enabled=False)
    ok, code, _text = runner("web_search", {"query": ""}, character="")
    assert code == "unknown_tool", f"关掉联网后旧注册表还在用：{code}"


# ---------------------------------------------------------------- S-CACHE 失败不许被钉住

def test_a_transient_assembly_failure_is_retried_on_the_next_call(tmp_path, monkeypatch):
    """一次瞬时装配失败不许让同配置同角色**后续永远**没有工具面。

    失败结果（`None`）不进缓存：磁盘抖动/路径暂时不可读恢复之后，下一次工具调用
    必须重新装配并成功。
    """
    original = agent_tools.ToolRegistry
    calls = {"n": 0}

    def _flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("磁盘抖了一下")
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_tools, "ToolRegistry", _flaky)
    runner = runtime_module.make_tool_runner(_Config(tmp_path))

    ok, code, _text = runner("memory_remember", {"text": "第一次"}, character=DEFAULT_CHARACTER)
    assert ok is False and code == "tool_unavailable", (ok, code)

    ok, code, text = runner("memory_remember", {"text": "第二次"}, character=DEFAULT_CHARACTER)
    assert ok is True, f"瞬时失败被永久缓存了（第二次仍然 {code}: {text}）"
    assert [entry["text"] for entry in
            ChatMemory(_chat_memory_file(tmp_path, DEFAULT_CHARACTER)).load()] == ["第二次"]


def test_a_degraded_memory_face_is_not_cached_forever(tmp_path, monkeypatch):
    """记忆路径**暂时**解析不了 → 这一次降级（只剩 fs 工具），恢复后必须自愈。"""
    from pet.chat import memory as memory_module

    real_memory_path = memory_module.memory_path
    calls = {"n": 0}

    def _flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("会话目录暂时不可读")
        return real_memory_path(*args, **kwargs)

    monkeypatch.setattr(memory_module, "memory_path", _flaky)
    runner = runtime_module.make_tool_runner(_Config(tmp_path))

    ok, code, _text = runner("memory_remember", {"text": "恢复前"}, character=DEFAULT_CHARACTER)
    assert ok is False and code in ("unknown_tool", "tool_unavailable"), (ok, code)

    ok, code, text = runner("memory_remember", {"text": "恢复后"}, character=DEFAULT_CHARACTER)
    assert ok is True, f"降级装配被永久缓存了（恢复后仍然 {code}: {text}）"
    assert [entry["text"] for entry in
            ChatMemory(_chat_memory_file(tmp_path, DEFAULT_CHARACTER)).load()] == ["恢复后"]


# ---------------------------------------------------------------- S-ARGS 加载期的参数契约

def test_a_tool_call_with_a_key_the_real_schema_does_not_know_is_refused(tmp_path):
    """执行前对着**真实 schema** 核参数：多余键与缺必填键都拒，不许按缺省值静默跑。"""
    config = _full_config(tmp_path)
    workspace = tmp_path / "workspace"
    runner = runtime_module.make_tool_runner(config)

    ok, code, text = runner("fs_write", {"path": "a.txt", "text": "旧参数名"},
                            character=DEFAULT_CHARACTER)
    assert ok is False and code == "tool_args_mismatch", (ok, code, text)
    assert "缺少 content" in text and "不认识 text" in text, text
    assert not (workspace / "a.txt").exists(), "契约不成立时一个字都不许落盘"


def test_a_null_content_is_a_type_error_not_an_empty_file(tmp_path):
    """`content: null` 是**类型错误**，不是"写空文件"：不许清空已有文件还报成功。

    真实 `ToolSpec` 的 `content` 是 `string`。创建期校验允许 `None`，而
    `agent_write._text_arg` 把 `None` 折成 `""`——一个其它字段都合法、用户也确认过的
    任务因此能把已有文件清空并记成功。显式空串（`content: ""`）才是合法的"写空文件"，
    两种形态必须分开：一个是用户确认过的意图，一个是参数类型错。
    """
    config_dir = tmp_path / "null-content"
    config = _full_config(config_dir)
    target = config_dir / "workspace" / "notes.txt"
    target.write_text("原有内容不能被清空\n", encoding="utf-8")
    runner = runtime_module.make_tool_runner(config)

    ok, code, text = runner("fs_write", {"path": "notes.txt", "content": None},
                            character=DEFAULT_CHARACTER)
    assert ok is False, (ok, code, text)
    assert code == "tool_args_type", (ok, code, text)
    assert "content" in text, f"原因要说清是哪个键：{text}"
    assert target.read_text(encoding="utf-8") == "原有内容不能被清空\n", (
        "null 被当成空串就是这条缺陷：文件没了还报成功")

    # 显式空串是合法的：那是用户确认过的"把文件写成空的"这个意图
    ok, code, text = runner("fs_write", {"path": "notes.txt", "content": ""},
                            character=DEFAULT_CHARACTER)
    assert ok is True, (ok, code, text)
    assert target.read_text(encoding="utf-8") == ""


def test_values_whose_type_contradicts_the_schema_are_refused_before_the_tool_runs(tmp_path):
    """`string` 键收到数字/列表/布尔 → 拒；不许走成"工具自己想办法"或落盘。

    参数契约校验原来只核**键集合**，类型一概不看：`path: 123` 会一路走到工具层，
    由各个工具自己做隐式转换（或抛一个用户看不懂的异常）。
    """
    config_dir = tmp_path / "typed"
    config = _full_config(config_dir)
    workspace = config_dir / "workspace"
    runner = runtime_module.make_tool_runner(config)

    cases = (
        ("fs_write", {"path": 123, "content": "正文"}),
        ("fs_write", {"path": "a.txt", "content": ["a"]}),
        ("fs_read", {"path": True}),
        ("fs_write", {"path": "a.txt", "content": {"body": "正文"}}),
        ("memory_remember", {"text": 42}),
    )
    for name, args in cases:
        ok, code, text = runner(name, args, character=DEFAULT_CHARACTER)
        assert (ok, code) == (False, "tool_args_type"), (name, args, ok, code, text)
        assert text, f"{name} {args} 的拒绝必须带人话原因"
    assert not (workspace / "a.txt").exists(), "类型不成立时一个字都不许落盘"


def test_the_type_gate_does_not_eat_legitimate_string_values(tmp_path):
    """反证：类型校验只拒**类型不符**，正常字符串（含显式空串）照常放行。"""
    config_dir = tmp_path / "legit"
    config = _full_config(config_dir)
    runner = runtime_module.make_tool_runner(config)

    ok, code, text = runner("fs_write", {"path": "b.txt", "content": ""},
                            character=DEFAULT_CHARACTER)
    assert ok is True, (ok, code, text)
    ok, code, text = runner("fs_list", {"path": "."}, character=DEFAULT_CHARACTER)
    assert ok is True, (ok, code, text)


class _SchemaSpec:
    """只有 schema、没有 handler 的工具规格（只为问"类型校验覆盖到哪些 schema 类型"）。"""

    def __init__(self, name, parameters):
        self.name = name
        self.parameters = parameters


class _SchemaRegistry:
    def __init__(self, *specs):
        self.tools = list(specs)


def test_the_type_gate_covers_every_schema_type_it_declares():
    """`string`/`integer`/`number`/`boolean`/`array`/`object` 都要按 schema 判类型。

    调度器这一面现在的工具参数全是 `string`，所以集成路径证明不了这几类——这层
    判据用带完整 schema 的替身直接钉住（将来挂上带整数/布尔参数的工具就靠它）。
    """
    parameters = {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "count": {"type": "integer"},
            "ratio": {"type": "number"},
            "flag": {"type": "boolean"},
            "items": {"type": "array"},
            "options": {"type": "object"},
            "maybe": {"type": ["string", "null"]},
        },
        "required": ["text", "count", "flag", "items"],
    }
    registry = _SchemaRegistry(_SchemaSpec("probe", parameters))

    def _code(args):
        return runtime_module._args_contract_problem(registry, "probe", args)  # noqa: SLF001

    good = {"text": "x", "count": 3, "flag": True, "items": ["a"],
            "ratio": 0.5, "options": {"k": 1}, "maybe": None}
    assert _code(good) == ("", ""), _code(good)

    bad = (
        {"text": "x", "count": "3", "flag": True, "items": []},
        {"text": "x", "count": True, "flag": True, "items": []},  # bool 不是 integer
        {"text": "x", "count": 3, "flag": 1, "items": []},
        {"text": "x", "count": 3, "flag": True, "items": "a"},
        {"text": None, "count": 3, "flag": True, "items": []},
        {"text": "x", "count": 3, "flag": True, "items": [], "ratio": "0.5"},
        {"text": "x", "count": 3, "flag": True, "items": [], "options": [1]},
        {"text": "x", "count": 3, "flag": True, "items": [], "maybe": 7},
    )
    for args in bad:
        assert _code(args)[0] == "tool_args_type", (args, _code(args))


def test_a_legacy_fs_write_task_loaded_from_disk_cannot_empty_the_file(qt_app, tmp_path):
    """从磁盘加载的**旧任务**不重新过 `build_task`：`{"path","text"}` 必须被拒。

    这是真实的数据破坏形态：`fs_write` 读不到 `content` → `_text_arg` 返回空串 →
    **清空已有文件并报成功**。加载期的参数契约校验要让它变成一次明确的失败。
    """
    config_dir = tmp_path / "legacy"
    config = _full_config(config_dir)
    target = config_dir / "workspace" / "notes.txt"
    target.write_text("原有内容不能被清空\n", encoding="utf-8")

    moment = datetime(2026, 10, 23, 12, 0, 0, tzinfo=timezone.utc)
    draft = {
        "title": "把结论写进笔记",
        "kind": "at",
        "schedule": {"at_utc": timeline.format_iso_utc(moment + timedelta(seconds=60))},
        "action": tool_action("fs_write", path="notes.txt", content="结论：周四下午三点"),
        "character": DEFAULT_CHARACTER,
        "allow_absent_egress": False,
    }
    task, code = model.build_task(draft, now=moment)
    assert code == "", code
    # 模拟历史版本落在盘上的形状：参数名是 `text` 而不是 `content`。
    task["action"]["args"] = {"path": "notes.txt", "text": "结论：周四下午三点"}
    scheduler_store = store.SchedulerStore(config_dir)
    assert scheduler_store.save_tasks([task])
    assert scheduler_store.save_state(model.empty_state())

    from tests.scheduler_harness import MutableClock

    harness = Harness(config_dir, clock=MutableClock(moment),
                      tool_runner=runtime_module.make_tool_runner(config))
    harness.service.reload()  # 这条用例要的正是"从磁盘读回来的任务"
    loaded = harness.service.tasks()[0]
    assert loaded["action"]["args"] == {"path": "notes.txt", "text": "结论：周四下午三点"}, (
        "用例前提：旧任务的参数必须原样从磁盘读回来（不重新过 build_task）")
    harness.clock.moment = (
        timeline.parse_iso_utc(loaded["schedule"]["at_utc"]) + timedelta(seconds=2))

    harness.service.replan_now()

    ends = [record for record in _occurrence_ends(harness)
            if record.get("task_id") == loaded["task_id"]]
    assert [(record["status"], record["code"]) for record in ends] == [("failed", "tool_error")], ends
    assert ends[0].get("detail") == "tool_args_mismatch", ends[0]
    assert target.read_text(encoding="utf-8") == "原有内容不能被清空\n", (
        "旧任务不许清空已有文件（缺 content 被当成空串就是这条缺陷回来）")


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
