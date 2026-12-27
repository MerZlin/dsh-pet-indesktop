# -*- coding: utf-8 -*-
"""K4B / F3：目录操作（新建目录 / 复制 / 受控删除 / 安全恢复 / 有界批量）。

五条硬要求（总账批 6 扩展 F3）：

1. **真的能调**：五个能力都是 :class:`ToolSpec`，走 `ToolRegistry` 的入参契约、
   动作红线、审计、不可信信封与活动行——只写 helper 而模型摸不到等于没做。
2. **不覆盖、不跟随、可回滚**：目标已存在就失败；符号链接/目录联接一律不跟随
   （它们是逃逸口）；目录复制走 staging + 校验 + 原子发布，失败后不留半成品。
3. **删除不是永久删除**：文件/目录移进工作区 `.feiyu-backup` 的删除专用区并留
   journal；工作区根、保护区、备份区、链接目标一律拒绝。
4. **恢复可撤销且不覆盖**：按 journal 搬回原位置（或指定新位置），原位置已有
   内容就拒绝；同一个删除项不许恢复两次。
5. **批量逐项如实**：最多 16 项，逐项成功/失败/跳过 + 原因；部分失败不许报全成功；
   每项有 `operation_id`，重复/重试不重复执行、不重复复制。

所有用例都走公共 seam（`agent_registry` / `directory_tools` → `ToolRegistry`）与
真实磁盘，不 mock 文件系统（只在"复制校验失败"这一条上替换复制原语）。
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from pet.chat import agent_progress
from pet.chat import agent_tools as at
from pet.chat import fs_directory_ops as fsd
from pet.chat.agent_tools import ToolRegistry

DIRECTORY_TOOL_NAMES = {"fs_mkdir", "fs_copy", "fs_delete", "fs_restore", "fs_batch"}


# ---------------------------------------------------------------- 夹具 / 工具

@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def _registry(workspace, roots=()) -> ToolRegistry:
    return ToolRegistry(fsd.directory_tools(workspace, roots))


def _run(registry: ToolRegistry, name: str, args: dict):
    return registry.run(name, args)


def _make_dir_link(link: Path, target: Path) -> None:
    """优先 symlink；Windows 无权限时退回 junction（mklink /J 不需要管理员）。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        pytest.skip("当前环境不允许创建目录链接")
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"无法创建 junction：{result.stdout}{result.stderr}")


def _remove_dir_link(link: Path) -> None:
    try:
        link.unlink()
    except OSError:
        try:
            link.rmdir()
        except OSError:
            pass


def _tree(root: Path) -> dict[str, bytes]:
    """目录快照（相对 posix 路径 → 字节）；只用于断言，不参与产品逻辑。"""
    out: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            out[rel + "/"] = b""
        else:
            out[rel] = path.read_bytes()
    return out


def _staging_leftovers(parent: Path) -> list[str]:
    return sorted(item.name for item in parent.iterdir() if ".tmp" in item.name)


def _journals(workspace: Path) -> list[Path]:
    base = workspace / ".feiyu-backup" / fsd.DELETE_JOURNAL_DIR_NAME
    if not base.is_dir():
        return []
    return sorted(base.rglob("*.json"))


def _deleted_zone(workspace: Path) -> Path:
    return workspace / ".feiyu-backup" / fsd.DELETE_ZONE_DIR_NAME


# ---------------------------------------------------------------- 装配 / 契约

def test_directory_tools_are_specs_only_when_there_is_a_workspace():
    """装配面：没有工作区就一个都不挂（工具关闭的旧行为逐调用不变）。"""
    assert not (set(at.AgentRuntime().fs_roots) & DIRECTORY_TOOL_NAMES)
    empty = at.agent_registry(at.AgentRuntime())
    assert not (DIRECTORY_TOOL_NAMES & set(empty.names))

    mounted = at.agent_registry(at.AgentRuntime(write_root=Path.cwd()))
    assert DIRECTORY_TOOL_NAMES <= set(mounted.names)
    specs = {tool.name: tool for tool in mounted.tools}
    assert specs["fs_mkdir"].parameters["required"] == ["path"]
    assert specs["fs_copy"].parameters["required"] == ["source", "target"]
    assert specs["fs_delete"].parameters["required"] == ["path"]
    assert specs["fs_restore"].parameters["required"] == ["path"]
    assert specs["fs_batch"].parameters["required"] == ["operations"]


def test_existing_write_assembly_is_unchanged():
    """`write_tools`（agent_write 的既有装配）不多挂新工具：写事务面职责不外扩。

    调度器 `_build_registry` 直接调 `write_tools`，新能力若混进去，定时任务就静默
    多出一整族目录写操作——那正是本批明确不做的事。
    """
    from pet.chat import agent_write

    names = {tool.name for tool in agent_write.write_tools(Path.cwd())}
    assert names == {"fs_write", "fs_edit", "fs_undo", "fs_move"}
    assert not (names & DIRECTORY_TOOL_NAMES)


def test_new_tools_are_action_tools_with_their_own_vocabulary():
    """动作红线：五个新工具都过闸，查询里带人话动作词（本地匹配，不回显正文）。"""
    assert DIRECTORY_TOOL_NAMES <= at._ACTION_TOOL_NAMES  # noqa: SLF001
    assert "删除" in at.action_query("fs_delete", {"path": "旧报告.docx"})
    assert "复制" in at.action_query("fs_copy", {"source": "a", "target": "b"})
    assert "新建目录" in at.action_query("fs_mkdir", {"path": "归档"})
    assert "恢复" in at.action_query("fs_restore", {"path": "旧报告.docx"})


def test_red_line_is_injected_before_a_delete_happens(workspace):
    """红线闸先于 handler：命中「删东西之前先问」时，删除仍然发生但结果带约束块。"""
    from pet.chat.memory_recall import LESSON_CONSTRAINT_HEAD

    (workspace / "旧报告.txt").write_text("甲", encoding="utf-8")
    lessons = [{
        "id": "l1",
        "text": "删除任何文件之前先问用户，别自作主张把文件删掉",
        "layer": "lesson",
        "source": "manual",
        "keywords": [],
        "created_at": "2026-10-26T00:00:00+00:00",
        "updated_at": "2026-10-26T00:00:00+00:00",
        "hits": 0,
    }]
    registry = ToolRegistry(
        fsd.directory_tools(workspace), lesson_source=lambda: lessons)

    outcome = registry.run("fs_delete", {"path": "旧报告.txt"})

    assert outcome.ok, outcome.text
    assert outcome.text.startswith(LESSON_CONSTRAINT_HEAD)
    assert "别自作主张把文件删掉" in outcome.text
    assert not (workspace / "旧报告.txt").exists()


def test_planner_prompt_advertises_directory_tools_only_when_mounted(workspace):
    """提示词只宣传**真的挂上**的工具：没有工作区时一个字都不提。"""
    mounted = at.planner_prompt(at.agent_registry(at.AgentRuntime(write_root=workspace)),
                                today="2026-10-26")
    for name in ("fs_mkdir", "fs_copy", "fs_delete", "fs_restore", "fs_batch"):
        assert name in mounted, name
    assert "移到删除区" in mounted or "删除区" in mounted
    assert "不覆盖" in mounted and "不跟随" in mounted

    bare = at.planner_prompt(at.agent_registry(at.AgentRuntime()), today="2026-10-26")
    assert "fs_mkdir" not in bare and "fs_batch" not in bare


def test_batch_audit_summary_and_glyph_are_wired():
    """批量在校验/播报两侧都有落点：审计按类别计数，活动行只报项数。"""
    summary = at.audit_args_for("fs_batch", {"operations": [
        {"operation_id": "a", "op": "mkdir", "path": "x"},
        {"operation_id": "b", "op": "delete", "path": "y"},
    ]})
    assert summary == {"operations": 2, "mkdir": 1, "delete": 1}
    assert agent_progress.line_bucket("🗑️ 已移入删除区:x") == "tool"


def test_audit_records_real_paths_and_a_batch_summary(workspace):
    """审计：单个操作记真实路径；批量只记逐类计数，不把 16 条路径写进一行。"""
    audit = at.AgentAuditLog(workspace.parent / "audit.jsonl")
    registry = ToolRegistry(fsd.directory_tools(workspace), audit=audit)

    registry.run("fs_mkdir", {"path": "归档"})
    registry.run("fs_batch", {"operations": [
        {"operation_id": "m1", "op": "mkdir", "path": "a"},
        {"operation_id": "m2", "op": "mkdir", "path": "b"},
        {"operation_id": "c1", "op": "copy", "source": "seed.txt", "target": "c.txt"},
    ]})

    lines = [json.loads(line) for line in
             (workspace.parent / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    by_tool = {line["tool"]: line for line in lines}
    assert by_tool["fs_mkdir"]["args"]["path"].endswith("归档")
    summary = by_tool["fs_batch"]["args"]
    assert summary["operations"] == 3
    assert summary["mkdir"] == 2 and summary["copy"] == 1
    assert "source" not in summary, "批量不要展开逐项路径"


# ---------------------------------------------------------------- fs_mkdir

def test_mkdir_creates_recursively_and_reports_the_real_path(workspace):
    outcome = _run(_registry(workspace), "fs_mkdir", {"path": "项目/子目录/深层"})

    target = workspace / "项目" / "子目录" / "深层"
    assert outcome.ok, outcome.text
    assert target.is_dir()
    assert str(target) in outcome.text
    assert "3" in outcome.text, "要如实给新建层数"
    assert outcome.detail and "3" in outcome.detail


def test_mkdir_existing_directory_and_file_fail_without_touching_anything(workspace):
    (workspace / "已有").mkdir()
    (workspace / "已有文件.txt").write_text("原样", encoding="utf-8")
    registry = _registry(workspace)

    for path in ("已有", "已有文件.txt"):
        outcome = _run(registry, "fs_mkdir", {"path": path})
        assert not outcome.ok, outcome.text
        assert outcome.code == "fs_exists", outcome.code

    assert (workspace / "已有").is_dir()
    assert (workspace / "已有文件.txt").read_text(encoding="utf-8") == "原样"


def test_mkdir_refuses_the_workspace_root(workspace):
    registry = _registry(workspace)
    for path in ("", ".", "./", str(workspace), str(workspace) + os.sep):
        outcome = _run(registry, "fs_mkdir", {"path": path})
        assert not outcome.ok, (path, outcome.text)
        assert outcome.code in {"fs_is_root", "fs_no_path"}, outcome.code


def test_mkdir_refuses_escape_device_names_and_the_backup_zone(workspace):
    registry = _registry(workspace)
    cases = {
        "../外面": "fs_outside_workspace",
        str(workspace.parent / "外面"): "fs_outside_workspace",
        ".feiyu-backup/x": "fs_outside_workspace",
        "CON": "fs_outside_workspace",
        "尾点.": "fs_invalid_name",
    }
    for path, code in cases.items():
        outcome = _run(registry, "fs_mkdir", {"path": path})
        assert not outcome.ok, (path, outcome.text)
        assert outcome.code == code, (path, outcome.code)
    assert not (workspace.parent / "外面").exists()


def test_mkdir_does_not_cross_a_junction(workspace, tmp_path):
    """链接逃逸：工作区里指到外面的联接点不能被当作可写父目录。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    link = workspace / "跳板"
    _make_dir_link(link, outside)
    try:
        outcome = _run(_registry(workspace), "fs_mkdir", {"path": "跳板/新目录"})
        assert not outcome.ok, outcome.text
        assert outcome.code == "fs_link_escape", outcome.code
        assert not (outside / "新目录").exists()
    finally:
        _remove_dir_link(link)


def test_mkdir_refuses_a_file_in_the_middle_of_the_path(workspace):
    (workspace / "占位.txt").write_text("我是文件", encoding="utf-8")
    outcome = _run(_registry(workspace), "fs_mkdir", {"path": "占位.txt/子目录"})
    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_not_directory", outcome.code
    assert (workspace / "占位.txt").read_text(encoding="utf-8") == "我是文件"


def test_mkdir_handles_chinese_and_long_paths(workspace):
    deep = "/".join(["中文目录"] * 6 + ["最深的那个"])
    outcome = _run(_registry(workspace), "fs_mkdir", {"path": deep})
    assert outcome.ok, outcome.text
    target = workspace.joinpath(*deep.split("/"))
    assert target.is_dir()
    assert len(str(target)) > 100


def test_mkdir_missing_path_and_wrong_type_fail_cleanly(workspace):
    """参数契约：聊天侧装配（`require_args_keys=True`）下缺键/类型错都拦在执行之前。"""
    typed = ToolRegistry(fsd.directory_tools(workspace), require_args_keys=True)

    missing = typed.run("fs_mkdir", {})
    assert not missing.ok and missing.code == "tool_args_mismatch", missing.code

    null = typed.run("fs_mkdir", {"path": None})
    assert not null.ok and null.code == "tool_args_type", null.code
    assert not any(workspace.iterdir()), "被契约拒掉的调用一个字节都不该动"


# ---------------------------------------------------------------- fs_copy：文件

def test_copy_file_keeps_the_source_and_reports_real_counts(workspace):
    (workspace / "源.txt").write_text("内容是中文\n", encoding="utf-8")
    outcome = _run(_registry(workspace), "fs_copy",
                   {"source": "源.txt", "target": "备份/副本.txt"})

    source = workspace / "源.txt"
    target = workspace / "备份" / "副本.txt"
    assert outcome.ok, outcome.text
    assert target.read_bytes() == source.read_bytes()
    assert source.is_file(), "复制不许动源文件"
    assert str(source) in outcome.text and str(target) in outcome.text
    assert "1 个文件" in outcome.text or "文件 1 个" in outcome.text
    assert outcome.detail and "1 个文件" in outcome.detail
    assert _staging_leftovers(workspace / "备份") == []


def test_copy_refuses_an_existing_target_and_leaves_it_alone(workspace):
    (workspace / "源.txt").write_text("新", encoding="utf-8")
    (workspace / "已存在.txt").write_text("旧的", encoding="utf-8")

    outcome = _run(_registry(workspace), "fs_copy",
                   {"source": "源.txt", "target": "已存在.txt"})

    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_target_exists", outcome.code
    assert (workspace / "已存在.txt").read_text(encoding="utf-8") == "旧的"


def test_copy_refuses_same_path_and_unknown_source(workspace):
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    registry = _registry(workspace)
    same = _run(registry, "fs_copy", {"source": "a.txt", "target": "a.txt"})
    assert not same.ok and same.code == "fs_same_path", same.code

    missing = _run(registry, "fs_copy", {"source": "没有.txt", "target": "b.txt"})
    assert not missing.ok and missing.code == "fs_not_found", missing.code
    assert not (workspace / "b.txt").exists()


# ---------------------------------------------------------------- fs_copy：目录

def test_copy_directory_is_staged_verified_and_published_atomically(workspace):
    project = workspace / "项目"
    (project / "src").mkdir(parents=True)
    (project / "空目录").mkdir()
    (project / "a.py").write_text("print(1)\n", encoding="utf-8")
    (project / "src" / "b.py").write_text("print(2)\n", encoding="utf-8")

    outcome = _run(_registry(workspace), "fs_copy",
                   {"source": "项目", "target": "归档/项目副本"})

    assert outcome.ok, outcome.text
    copied = workspace / "归档" / "项目副本"
    assert _tree(copied) == _tree(project)
    assert (copied / "空目录").is_dir()
    assert "2 个文件" in outcome.text and "3 个目录" in outcome.text, outcome.text
    assert _staging_leftovers(workspace / "归档") == []


def test_copy_directory_rolls_back_when_verification_fails(workspace, monkeypatch):
    """校验失败 → 目标位置什么都没有，staging 也不留。"""
    project = workspace / "项目"
    project.mkdir()
    for index in range(3):
        (project / f"f{index}.txt").write_text("x" * 10, encoding="utf-8")

    def _truncate(source, destination):
        destination.write_bytes(b"short")

    monkeypatch.setattr(fsd, "_copy_file_bytes", _truncate)

    outcome = _run(_registry(workspace), "fs_copy",
                   {"source": "项目", "target": "副本"})

    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_copy_mismatch", outcome.code
    assert not (workspace / "副本").exists(), "失败不许留半成品"
    assert _staging_leftovers(workspace) == []
    assert (project / "f0.txt").is_file(), "源文件必须原样在"


def test_copy_refuses_links_inside_the_source_tree(workspace, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("不该被复制出去", encoding="utf-8")
    project = workspace / "项目"
    project.mkdir()
    link = project / "跳板"
    _make_dir_link(link, outside)
    try:
        outcome = _run(_registry(workspace), "fs_copy",
                       {"source": "项目", "target": "副本"})
        assert not outcome.ok, outcome.text
        assert outcome.code == "fs_link_escape", outcome.code
        assert not (workspace / "副本").exists()
    finally:
        _remove_dir_link(link)


def test_copy_refuses_a_linked_source(workspace, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.txt").write_text("x", encoding="utf-8")
    link = workspace / "链接源"
    _make_dir_link(link, outside)
    try:
        outcome = _run(_registry(workspace), "fs_copy",
                       {"source": "链接源", "target": "副本"})
        assert not outcome.ok, outcome.text
        assert outcome.code == "fs_link_escape", outcome.code
    finally:
        _remove_dir_link(link)


def test_copy_enforces_file_and_byte_limits_without_partial_output(workspace, monkeypatch):
    project = workspace / "项目"
    project.mkdir()
    for index in range(3):
        (project / f"f{index}.txt").write_text("x", encoding="utf-8")
    registry = _registry(workspace)

    monkeypatch.setattr(fsd, "FS_COPY_MAX_FILES", 2)
    too_many = _run(registry, "fs_copy", {"source": "项目", "target": "副本"})
    assert not too_many.ok, too_many.text
    assert too_many.code == "fs_copy_too_many", too_many.code
    assert not (workspace / "副本").exists()

    monkeypatch.setattr(fsd, "FS_COPY_MAX_FILES", 2000)
    monkeypatch.setattr(fsd, "FS_COPY_MAX_BYTES", 2)
    too_big = _run(registry, "fs_copy", {"source": "项目", "target": "副本2"})
    assert not too_big.ok, too_big.text
    assert too_big.code == "fs_copy_too_large", too_big.code
    assert not (workspace / "副本2").exists()


def test_copy_limits_are_inclusive_at_the_boundary(workspace, monkeypatch):
    """边界值：文件数/字节数**正好等于**上限时允许（上限是"最多这么多"，不是"少于"）。"""
    project = workspace / "项目"
    project.mkdir()
    for index in range(2):
        (project / f"f{index}.txt").write_bytes(b"x" * 10)
    registry = _registry(workspace)

    monkeypatch.setattr(fsd, "FS_COPY_MAX_FILES", 2)
    monkeypatch.setattr(fsd, "FS_COPY_MAX_BYTES", 20)
    outcome = registry.run("fs_copy", {"source": "项目", "target": "副本"})

    assert outcome.ok, outcome.text
    assert (workspace / "副本" / "f1.txt").is_file()

    monkeypatch.setattr(fsd, "FS_COPY_MAX_BYTES", 19)
    over = registry.run("fs_copy", {"source": "项目", "target": "副本2"})
    assert not over.ok and over.code == "fs_copy_too_large", over.code


def test_copy_from_a_read_only_root_into_the_workspace(workspace, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "素材.txt").write_text("从只读根来", encoding="utf-8")

    outcome = _run(_registry(workspace, (shared,)), "fs_copy",
                   {"source": str(shared / "素材.txt"), "target": "素材.txt"})

    assert outcome.ok, outcome.text
    assert (workspace / "素材.txt").read_text(encoding="utf-8") == "从只读根来"


def test_copy_refuses_a_target_inside_the_backup_zone(workspace):
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    outcome = _run(_registry(workspace), "fs_copy",
                   {"source": "a.txt", "target": ".feiyu-backup/a.txt"})
    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_outside_workspace", outcome.code


def test_concurrent_copies_to_the_same_target_keep_exactly_one(workspace):
    (workspace / "源").mkdir()
    for index in range(5):
        (workspace / "源" / f"f{index}.txt").write_text("x" * 100, encoding="utf-8")
    registry = _registry(workspace)
    results: list = []
    barrier = threading.Barrier(2)

    def _copy():
        barrier.wait(timeout=10)
        results.append(registry.run("fs_copy", {"source": "源", "target": "副本"}))

    threads = [threading.Thread(target=_copy) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 2
    oks = [item for item in results if item.ok]
    assert len(oks) == 1, [item.text for item in results]
    other = [item for item in results if not item.ok][0]
    assert other.code in {"fs_target_exists", "fs_target_replaced"}, other.code
    assert len(list((workspace / "副本").rglob("f*.txt"))) == 5


def test_copy_reports_a_source_that_changed_during_the_copy(workspace, monkeypatch):
    """复制期间源被改写 → 如实失败并回滚（不许把半新半旧的内容说成复制成功）。"""
    source = workspace / "源.txt"
    source.write_text("原始内容", encoding="utf-8")
    original = fsd._copy_file_bytes

    def _mutate(src, dst):
        original(src, dst)
        src.write_text("复制期间被改掉了", encoding="utf-8")

    monkeypatch.setattr(fsd, "_copy_file_bytes", _mutate)

    outcome = _run(_registry(workspace), "fs_copy",
                   {"source": "源.txt", "target": "副本.txt"})

    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_copy_source_changed", outcome.code
    assert not (workspace / "副本.txt").exists()


# ---------------------------------------------------------------- fs_delete

def test_delete_moves_the_file_into_the_backup_zone_with_a_journal(workspace):
    (workspace / "旧报告.txt").write_text("要留证据的内容", encoding="utf-8")

    outcome = _run(_registry(workspace), "fs_delete", {"path": "旧报告.txt"})

    assert outcome.ok, outcome.text
    assert not (workspace / "旧报告.txt").exists()
    journal_files = _journals(workspace)
    assert len(journal_files) == 1
    entry = json.loads(journal_files[0].read_text(encoding="utf-8"))
    assert entry["kind"] == "delete"
    assert entry["path"] == str(workspace / "旧报告.txt")
    moved = Path(entry["deleted_to"])
    assert moved.is_file() and moved.read_text(encoding="utf-8") == "要留证据的内容"
    assert _deleted_zone(workspace) in moved.parents
    assert "1 个文件" in outcome.text
    assert outcome.detail and "1 个文件" in outcome.detail


def test_delete_refuses_root_backup_zone_and_outside_paths(workspace):
    registry = _registry(workspace)
    (workspace / ".feiyu-backup").mkdir()
    (workspace / ".feiyu-backup" / "旧.bak").write_text("x", encoding="utf-8")

    root = _run(registry, "fs_delete", {"path": "."})
    assert not root.ok and root.code == "fs_is_root", root.code

    backup = _run(registry, "fs_delete", {"path": ".feiyu-backup"})
    assert not backup.ok and backup.code == "fs_outside_workspace", backup.code

    inside = _run(registry, "fs_delete", {"path": ".feiyu-backup/旧.bak"})
    assert not inside.ok and inside.code == "fs_outside_workspace", inside.code
    assert (workspace / ".feiyu-backup" / "旧.bak").is_file()

    outside = _run(registry, "fs_delete", {"path": "../外面.txt"})
    assert not outside.ok and outside.code == "fs_outside_workspace", outside.code


def test_delete_refuses_a_linked_target(workspace, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("不该被搬走", encoding="utf-8")
    link = workspace / "链接"
    _make_dir_link(link, outside)
    try:
        outcome = _run(_registry(workspace), "fs_delete", {"path": "链接"})
        assert not outcome.ok, outcome.text
        assert outcome.code == "fs_link_escape", outcome.code
        assert (outside / "keep.txt").is_file()
    finally:
        _remove_dir_link(link)


def test_delete_of_a_directory_that_contains_a_link_does_not_traverse_it(workspace, tmp_path):
    """目录里有链接时删除照常（整目录搬走），但绝不跟进去统计/搬动外面的东西。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("不该被搬走", encoding="utf-8")
    project = workspace / "项目"
    project.mkdir()
    (project / "a.txt").write_text("甲", encoding="utf-8")
    link = project / "跳板"
    _make_dir_link(link, outside)
    try:
        outcome = _run(_registry(workspace), "fs_delete", {"path": "项目"})
        assert outcome.ok, outcome.text
        assert not (workspace / "项目").exists()
        assert (outside / "keep.txt").read_text(encoding="utf-8") == "不该被搬走"
        assert "1 个文件" in outcome.text, "统计只数真实文件，链接只记不跟"
    finally:
        _remove_dir_link(link)


def test_delete_refuses_a_protected_location(workspace, monkeypatch):
    """系统保护区（家目录根、盘符根、Windows/Program Files）不能删。

    "哪些路径算保护区"是 `agent_write._is_protected` 的既有实现（`test_agent_write.py`
    已钉住它的判定）；这里钉的是**删除这条路径真的过那一道闸**——删东西的动作里
    少一次保护区检查，后果是不可恢复的。
    """
    (workspace / "普通.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(fsd, "_is_protected", lambda path: Path(path).name == "普通.txt")

    outcome = _run(_registry(workspace), "fs_delete", {"path": "普通.txt"})

    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_outside_workspace", outcome.code
    assert (workspace / "普通.txt").is_file(), "被保护区闸拦下时一个字都不许动"


def test_delete_missing_path_is_reported_not_silently_ok(workspace):
    outcome = _run(_registry(workspace), "fs_delete", {"path": "没有这个.txt"})
    assert not outcome.ok and outcome.code == "fs_not_found", outcome.code


def test_delete_never_overwrites_an_existing_backup(workspace, monkeypatch):
    """同名两次删除：备份区里两份都要留（第二份换名，绝不覆盖第一份）。"""
    monkeypatch.setattr(fsd, "_stamp", lambda: "20261026T000000000000Z")
    (workspace / "同名.txt").write_text("第一份", encoding="utf-8")
    registry = _registry(workspace)
    assert registry.run("fs_delete", {"path": "同名.txt"}).ok

    (workspace / "同名.txt").write_text("第二份", encoding="utf-8")
    assert registry.run("fs_delete", {"path": "同名.txt"}).ok

    moved = sorted(path for path in _deleted_zone(workspace).rglob("*") if path.is_file())
    assert len(moved) == 2, moved
    assert sorted(path.read_text(encoding="utf-8") for path in moved) == ["第一份", "第二份"]


def test_delete_of_a_big_directory_is_counted_bounded_not_refused(workspace, monkeypatch):
    """条目很多时删除照常（统计到上限就如实说），不能因为"数不清"就删不掉。"""
    monkeypatch.setattr(fsd, "FS_DELETE_SCAN_MAX_ENTRIES", 5)
    project = workspace / "大目录"
    project.mkdir()
    for index in range(20):
        (project / f"f{index}.txt").write_text("x", encoding="utf-8")

    outcome = _run(_registry(workspace), "fs_delete", {"path": "大目录"})

    assert outcome.ok, outcome.text
    assert not project.exists()
    assert "上限" in outcome.text, outcome.text


def test_delete_a_directory_counts_files_and_directories(workspace):
    project = workspace / "项目"
    (project / "src").mkdir(parents=True)
    (project / "a.txt").write_text("x", encoding="utf-8")
    (project / "src" / "b.txt").write_text("y", encoding="utf-8")

    outcome = _run(_registry(workspace), "fs_delete", {"path": "项目"})

    assert outcome.ok, outcome.text
    assert not (workspace / "项目").exists()
    assert "2 个文件" in outcome.text
    assert "2 个文件" in outcome.detail


# ---------------------------------------------------------------- fs_restore

def test_delete_then_restore_brings_the_directory_back_intact(workspace):
    project = workspace / "项目"
    (project / "src").mkdir(parents=True)
    (project / "a.txt").write_text("甲", encoding="utf-8")
    (project / "src" / "b.txt").write_text("乙", encoding="utf-8")
    before = _tree(project)
    registry = _registry(workspace)

    assert registry.run("fs_delete", {"path": "项目"}).ok
    outcome = registry.run("fs_restore", {"path": "项目"})

    assert outcome.ok, outcome.text
    assert _tree(workspace / "项目") == before
    entry = json.loads(_journals(workspace)[0].read_text(encoding="utf-8"))
    assert entry.get("restored_at"), "journal 必须标记已恢复（撤销链一致）"
    assert entry.get("restored_to") == str(workspace / "项目")
    assert "2 个文件" in outcome.text


def test_restore_twice_is_refused(workspace):
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    registry = _registry(workspace)
    assert registry.run("fs_delete", {"path": "a.txt"}).ok
    assert registry.run("fs_restore", {"path": "a.txt"}).ok

    again = registry.run("fs_restore", {"path": "a.txt"})
    assert not again.ok, again.text
    assert again.code == "fs_delete_already_restored", again.code


def test_restore_refuses_when_the_original_spot_is_occupied(workspace):
    (workspace / "a.txt").write_text("原件", encoding="utf-8")
    registry = _registry(workspace)
    assert registry.run("fs_delete", {"path": "a.txt"}).ok
    (workspace / "a.txt").write_text("新的，谁放的都别覆盖", encoding="utf-8")

    outcome = registry.run("fs_restore", {"path": "a.txt"})

    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_target_exists", outcome.code
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "新的，谁放的都别覆盖"
    entry = json.loads(_journals(workspace)[0].read_text(encoding="utf-8"))
    assert not entry.get("restored_at"), "没恢复就不许标记已恢复"


def test_restore_can_target_a_new_location(workspace):
    (workspace / "a.txt").write_text("原件", encoding="utf-8")
    registry = _registry(workspace)
    assert registry.run("fs_delete", {"path": "a.txt"}).ok

    outcome = registry.run("fs_restore", {"path": "a.txt", "to": "归档/a.txt"})

    assert outcome.ok, outcome.text
    assert (workspace / "归档" / "a.txt").read_text(encoding="utf-8") == "原件"
    assert not (workspace / "a.txt").exists()


def test_restore_never_overwrites_a_file_that_appeared_meanwhile(workspace, monkeypatch):
    """恢复期间的竞态：目标在「查过之后」被别人建出来，必须失败而不是覆盖。

    模拟方式是替换 staging 原语：它一返回就在目标位置放一个「别人的」文件，
    于是排他提交那一步必须报 `fs_target_exists`，那个文件必须原样活着。
    """
    (workspace / "a.txt").write_text("原件", encoding="utf-8")
    registry = _registry(workspace)
    assert registry.run("fs_delete", {"path": "a.txt"}).ok

    original = fsd._stage_file

    def _stage_then_race(source, dest_dir, name):
        staged = original(source, dest_dir, name)
        (dest_dir / name).write_text("别人刚写的", encoding="utf-8")
        return staged

    monkeypatch.setattr(fsd, "_stage_file", _stage_then_race)

    outcome = registry.run("fs_restore", {"path": "a.txt"})

    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_target_exists", outcome.code
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "别人刚写的"
    assert _staging_leftovers(workspace) == []


def test_restore_without_a_journal_says_so(workspace):
    outcome = _run(_registry(workspace), "fs_restore", {"path": "从没删过.txt"})
    assert not outcome.ok and outcome.code == "fs_no_delete_journal", outcome.code


def test_restore_refuses_a_damaged_backup(workspace):
    (workspace / "a.txt").write_text("原件", encoding="utf-8")
    registry = _registry(workspace)
    assert registry.run("fs_delete", {"path": "a.txt"}).ok
    entry = json.loads(_journals(workspace)[0].read_text(encoding="utf-8"))
    Path(entry["deleted_to"]).unlink()

    outcome = registry.run("fs_restore", {"path": "a.txt"})

    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_delete_backup_missing", outcome.code


# ---------------------------------------------------------------- fs_batch

def _seed(workspace):
    (workspace / "seed.txt").write_text("种子", encoding="utf-8")


def test_batch_runs_each_item_and_reports_counts(workspace):
    _seed(workspace)
    registry = _registry(workspace)
    outcome = registry.run("fs_batch", {"operations": [
        {"operation_id": "m1", "op": "mkdir", "path": "归档"},
        {"operation_id": "c1", "op": "copy", "source": "seed.txt", "target": "归档/seed.txt"},
        {"operation_id": "d1", "op": "delete", "path": "seed.txt"},
        {"operation_id": "r1", "op": "restore", "path": "seed.txt"},
    ]})

    assert outcome.ok, outcome.text
    assert (workspace / "归档" / "seed.txt").is_file()
    assert (workspace / "seed.txt").is_file(), "删掉又恢复回来了"
    assert "共 4 项" in outcome.text
    assert "成功 4" in outcome.text
    assert outcome.detail and "成功 4" in outcome.detail


def test_batch_partial_failure_is_never_reported_as_full_success(workspace):
    _seed(workspace)
    (workspace / "占用.txt").write_text("旧的", encoding="utf-8")
    registry = _registry(workspace)

    outcome = registry.run("fs_batch", {"operations": [
        {"operation_id": "m1", "op": "mkdir", "path": "归档"},
        {"operation_id": "c1", "op": "copy", "source": "seed.txt", "target": "占用.txt"},
        {"operation_id": "c2", "op": "copy", "source": "seed.txt", "target": "归档/种子.txt"},
        {"operation_id": "d9", "op": "delete", "path": "没有这个.txt"},
    ]})

    assert not outcome.ok, outcome.text
    assert outcome.code == "fs_batch_partial", outcome.code
    assert "成功 2" in outcome.text and "失败 2" in outcome.text
    assert "fs_target_exists" in outcome.text and "fs_not_found" in outcome.text
    assert "成功 2 · 失败 2" in outcome.detail
    assert (workspace / "占用.txt").read_text(encoding="utf-8") == "旧的"
    assert (workspace / "归档" / "种子.txt").is_file()


def test_batch_that_fails_entirely_says_failed_not_partial(workspace):
    outcome = _run(_registry(workspace), "fs_batch", {"operations": [
        {"operation_id": "m1", "op": "mkdir", "path": "../外面"},
        {"operation_id": "m2", "op": "mkdir", "path": "../外面2"},
    ]})
    assert not outcome.ok
    assert outcome.code == "fs_batch_failed", outcome.code


def test_batch_rejects_duplicate_ids_and_more_than_sixteen_operations(workspace):
    _seed(workspace)
    registry = _registry(workspace)

    duplicate = registry.run("fs_batch", {"operations": [
        {"operation_id": "same", "op": "mkdir", "path": "a"},
        {"operation_id": "same", "op": "mkdir", "path": "b"},
    ]})
    assert not duplicate.ok
    assert duplicate.code == "fs_batch_duplicate_id", duplicate.code
    assert not (workspace / "a").exists(), "重复 id 的批次一项都不许执行"

    too_many = registry.run("fs_batch", {"operations": [
        {"operation_id": f"m{index}", "op": "mkdir", "path": f"d{index}"}
        for index in range(fsd.FS_BATCH_MAX_OPS + 1)
    ]})
    assert not too_many.ok
    assert too_many.code == "fs_batch_too_many", too_many.code
    assert not (workspace / "d0").exists()

    # 边界值：正好 16 项是合法的（上限是"最多 16"，不是"少于 16"）
    exactly = registry.run("fs_batch", {"operations": [
        {"operation_id": f"n{index}", "op": "mkdir", "path": f"e{index}"}
        for index in range(fsd.FS_BATCH_MAX_OPS)
    ]})
    assert exactly.ok, exactly.text
    assert "共 16 项" in exactly.text
    assert (workspace / "e15").is_dir()


def test_batch_rejects_unknown_operation_and_bad_ids(workspace):
    registry = _registry(workspace)
    unknown = registry.run("fs_batch", {"operations": [
        {"operation_id": "x1", "op": "chmod", "path": "a"},
    ]})
    assert not unknown.ok and unknown.code == "fs_batch_invalid_op", unknown.code

    bad_id = registry.run("fs_batch", {"operations": [
        {"operation_id": "../跳出", "op": "mkdir", "path": "a"},
    ]})
    assert not bad_id.ok and bad_id.code == "fs_batch_invalid_id", bad_id.code

    empty = registry.run("fs_batch", {"operations": []})
    assert not empty.ok and empty.code == "fs_bad_operations", empty.code


def test_batch_retry_with_the_same_operation_id_does_not_copy_twice(workspace):
    _seed(workspace)
    registry = _registry(workspace)
    operations = [{"operation_id": "c-once", "op": "copy",
                   "source": "seed.txt", "target": "副本.txt"}]

    first = registry.run("fs_batch", {"operations": operations})
    assert first.ok, first.text
    (workspace / "副本.txt").write_text("被改过的内容", encoding="utf-8")

    second = registry.run("fs_batch", {"operations": operations})

    assert second.ok, second.text
    assert "跳过 1" in second.text
    assert "duplicate_operation" in second.text
    assert (workspace / "副本.txt").read_text(encoding="utf-8") == "被改过的内容", (
        "重试不许再复制一次把别人的改动盖掉")


def test_batch_retry_after_a_failure_is_allowed(workspace, ):
    _seed(workspace)
    (workspace / "占用.txt").write_text("旧的", encoding="utf-8")
    registry = _registry(workspace)
    operations = [{"operation_id": "c-retry", "op": "copy",
                   "source": "seed.txt", "target": "占用.txt"}]

    first = registry.run("fs_batch", {"operations": operations})
    assert not first.ok and first.code == "fs_batch_failed", first.code

    (workspace / "占用.txt").unlink()
    second = registry.run("fs_batch", {"operations": operations})

    assert second.ok, second.text
    assert "成功 1" in second.text
    assert (workspace / "占用.txt").read_text(encoding="utf-8") == "种子"


def test_batch_ledger_is_bounded_and_never_grows_without_limit(workspace, monkeypatch):
    monkeypatch.setattr(fsd, "BATCH_LEDGER_MAX_RECORDS", 3)
    _seed(workspace)
    registry = _registry(workspace)
    for index in range(5):
        outcome = registry.run("fs_batch", {"operations": [
            {"operation_id": f"m{index}", "op": "mkdir", "path": f"d{index}"}]})
        assert outcome.ok, outcome.text

    ledger = json.loads(fsd.batch_ledger_path(workspace).read_text(encoding="utf-8"))
    assert len(ledger["operations"]) <= 3


def test_batch_is_not_a_transaction_but_each_item_is_atomic(workspace):
    """批量不是整批事务：前面成功的不回滚；但失败项自己不留半成品。"""
    _seed(workspace)
    (workspace / "占用").mkdir()
    (workspace / "占用" / "keep.txt").write_text("旧", encoding="utf-8")
    registry = _registry(workspace)

    outcome = registry.run("fs_batch", {"operations": [
        {"operation_id": "m1", "op": "mkdir", "path": "先建的"},
        {"operation_id": "c1", "op": "copy", "source": "seed.txt", "target": "占用"},
    ]})

    assert not outcome.ok
    assert (workspace / "先建的").is_dir(), "前面成功的不回滚（非全事务）"
    assert (workspace / "占用" / "keep.txt").read_text(encoding="utf-8") == "旧"
    assert _staging_leftovers(workspace) == []


# ---------------------------------------------------------------- 活动行 / K1

def test_activity_line_shows_real_direction_and_counts(workspace):
    """活动行：复制说「源 → 目标」，批量说真实计数（不把源误记成目标）。"""
    (workspace / "源.txt").write_text("x" * 10, encoding="utf-8")
    registry = _registry(workspace)
    outcome = registry.run("fs_copy", {"source": "源.txt", "target": "副本.txt"})

    assert outcome.ok, outcome.text
    narrator = agent_progress.ProgressNarrator()
    lines = narrator.narrate(agent_progress.result_progress(
        "fs_copy", {"source": "源.txt", "target": "副本.txt"},
        ok=True, detail=outcome.detail))
    assert lines and "1 个文件" in lines[0], lines

    start = agent_progress.start_progress(
        "fs_copy", {"source": r"C:\w\源.txt", "target": r"C:\w\副本.txt"})
    assert start.target == "源.txt → 副本.txt", start.target

    batch = agent_progress.start_progress("fs_batch", {"operations": [{}, {}]})
    assert batch.target == "2 个操作", batch.target

    delete = agent_progress.start_progress("fs_delete", {"path": r"C:\w\旧报告.txt"})
    assert delete.target == "旧报告.txt", delete.target
    assert delete.tool in agent_progress.SOBER_TOOLS, "删除/复制先说事实，不套模型句子"


def test_failed_delete_line_never_reads_as_success(workspace):
    """失败行按真实原因码翻人话："没成功" + 原因，不许出现"已完成"。"""
    registry = _registry(workspace)
    outcome = registry.run("fs_delete", {"path": "../外面.txt"})
    assert not outcome.ok

    narrator = agent_progress.ProgressNarrator()
    lines = narrator.narrate(agent_progress.result_progress(
        "fs_delete", {"path": "../外面.txt"}, ok=False, code=outcome.code))
    assert lines and "没成功" in lines[0], lines
    assert "fs_outside_workspace" in lines[0]
    assert "已移入删除区" not in lines[0], "失败行不许带成功口径"


def test_new_reason_codes_have_plain_language():
    expected = {
        "fs_exists": "那里已经有东西了",
        "fs_is_root": "工作区根本身不能改",
        "fs_link_escape": "链接不跟随",
        "fs_copy_mismatch": "复制出来的内容对不上",
        "fs_copy_source_changed": "复制期间源文件变了",
        "fs_batch_partial": "有操作没成功",
        "fs_batch_failed": "这些操作都没成功",
        "fs_no_delete_journal": "没有删除记录",
        "fs_delete_already_restored": "这次删除已经恢复过了",
        "fs_delete_backup_missing": "删除区里的备份不见了",
    }
    for code, text in expected.items():
        assert agent_progress.reason_text(code) == text, code


def test_work_record_keeps_real_source_and_target(workspace):
    """K1：记录里带真实源/目标（相对形态），不是「目标 → 目标」。"""
    from pet.assistant import work_record

    assert DIRECTORY_TOOL_NAMES <= work_record.RECORDED_TOOLS
    (workspace / "源.txt").write_text("内容", encoding="utf-8")
    registry = _registry(workspace)
    outcome = registry.run("fs_copy", {"source": "源.txt", "target": "归档/副本.txt"})

    entry = work_record._entry_for(  # noqa: SLF001 - 记录抽取是模块内部 seam
        "fs_copy", {"source": "源.txt", "target": "归档/副本.txt"}, outcome,
        write_root=workspace, fs_roots=())

    assert entry is not None
    assert entry["tool"] == "fs_copy"
    assert entry["path"] == "归档/副本.txt"
    assert "源.txt" in entry["result"] and "归档/副本.txt" in entry["result"]
    assert "副本.txt → 副本.txt" not in entry["result"]


def test_work_record_keeps_a_batch_summary_without_the_full_body(workspace):
    from pet.assistant import work_record

    _seed(workspace)
    (workspace / "占用.txt").write_text("旧的", encoding="utf-8")
    registry = _registry(workspace)
    outcome = registry.run("fs_batch", {"operations": [
        {"operation_id": "m1", "op": "mkdir", "path": "归档"},
        {"operation_id": "c1", "op": "copy", "source": "seed.txt", "target": "占用.txt"},
        {"operation_id": "c2", "op": "copy", "source": "seed.txt", "target": "归档/s.txt"},
    ]})

    entry = work_record._entry_for(  # noqa: SLF001
        "fs_batch", {"operations": []}, outcome, write_root=workspace, fs_roots=())

    assert entry is not None
    assert "共 3 项" in entry["result"]
    assert "成功 2" in entry["result"] and "失败 1" in entry["result"]
    assert len(entry["excerpt"]) <= work_record.MAX_EXCERPT_CHARS
    assert entry["truncated"] is True or len(entry["excerpt"]) < work_record.MAX_EXCERPT_CHARS


def test_work_record_truncates_a_long_batch_body(workspace):
    """16 项的批量正文超出片段预算时，如实标 ``truncated``（不静默丢内容）。"""
    from pet.assistant import work_record

    _seed(workspace)
    registry = _registry(workspace)
    operations = []
    for index in range(12):
        operations.append({"operation_id": f"m{index}", "op": "mkdir",
                           "path": f"很长的目录名字用来把正文撑过片段预算{index:02d}"})
    for index in range(4):
        operations.append({"operation_id": f"c{index}", "op": "copy",
                           "source": "seed.txt",
                           "target": f"很长的目录名字用来把正文撑过片段预算{index:02d}/种子.txt"})
    outcome = registry.run("fs_batch", {"operations": operations})
    assert outcome.ok, outcome.text

    entry = work_record._entry_for(  # noqa: SLF001
        "fs_batch", {"operations": operations}, outcome,
        write_root=workspace, fs_roots=())

    assert entry is not None
    assert entry["truncated"] is True, entry["excerpt"]
    assert len(entry["excerpt"]) <= work_record.MAX_EXCERPT_CHARS
    assert "共 16 项" in entry["result"]


def test_work_record_marks_a_failed_delete_truthfully(workspace):
    from pet.assistant import work_record

    registry = _registry(workspace)
    outcome = registry.run("fs_delete", {"path": "../外面.txt"})

    entry = work_record._entry_for(  # noqa: SLF001
        "fs_delete", {"path": "../外面.txt"}, outcome,
        write_root=workspace, fs_roots=())

    assert entry is not None
    assert entry["ok"] is False
    assert entry["code"] == "fs_outside_workspace"
    assert entry["result"].startswith("失败（fs_outside_workspace）")


def test_role_sessions_never_record_directory_ops(tmp_path):
    """角色隔离：工作记录只接受助手命名空间；角色会话的记录器根本没开。"""
    from pet.assistant import work_record as wr
    from pet.config import Config

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_write_root", str(tmp_path))

    role = wr.WorkRecorder(cfg, session_id="s1", turn_id="t1", character_id="role-a")
    assert role.enabled is False
    assert role.path is None
    assert wr.record_path(cfg, "s1", character_id="role-a") is None

    assistant = wr.WorkRecorder(cfg, session_id="s1", turn_id="t1")
    assert assistant.enabled is True, "助手自己必须有记录落点"
    assert DIRECTORY_TOOL_NAMES <= wr.RECORDED_TOOLS
