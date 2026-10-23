# -*- coding: utf-8 -*-
"""Personal Agent v0.5：受控写/编辑工具（工作区内原子写 + 备份 + 撤销）。

测试口径对齐 SPEC-v05-write.md：

- 默认关：``chat_agent_write_enabled`` 默认 False，运行环境不装配写工具；
- 路径围栏：realpath + 工作区内 + 设备名/保留名，``..`` 与目录链接逃逸拒绝；
- 原子写：替换前失败不得留下半截目标文件；
- 备份/撤销：``.feiyu-backup`` 下按 UTC 时间戳命名，撤销本身也备份当前状态；
- 审计：content / new_text 只留长度，写结果与错误都过不可信标记。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from pet.chat import agent_write
from pet.chat.agent_tools import (
    UNTRUSTED_END,
    UNTRUSTED_HEAD,
    AgentAuditLog,
    AgentRuntime,
    ToolRegistry,
    agent_registry,
    build_agent_runtime,
    build_registry,
)
from pet.config import Config

WRITE_TOOL_NAMES = {"fs_write", "fs_edit", "fs_undo", "fs_move"}


def _config(tmp_path, *, enabled=True, root=None) -> Config:
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", enabled)
    if root is not None:
        cfg.set("chat_agent_write_root", str(root))
    return cfg


def _runtime(tmp_path, *, enabled=True, root=None):
    runtime = build_agent_runtime(_config(tmp_path, enabled=enabled, root=root), "")
    assert runtime is not None
    return runtime


def _registry(tmp_path, *, enabled=True, root=None, audit=None):
    runtime = _runtime(tmp_path, enabled=enabled, root=root)
    return agent_registry(runtime, audit=audit)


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


# ---------------------------------------------------------------- 配置 / 装配

def test_write_tools_default_off_and_default_workspace(tmp_path):
    cfg = Config(base=tmp_path / "cfg")

    assert cfg.get("chat_agent_write_enabled") is False
    root = Path(cfg.get("chat_agent_write_root"))
    assert root.is_absolute()
    assert root.name == "肥鱼工作区"


def test_dirty_string_false_does_not_enable_writes(tmp_path):
    cfg = Config(base=tmp_path / "dirty")
    cfg.set("chat_agent_write_enabled", "false")
    assert cfg.data["chat_agent_write_enabled"] is False
    cfg.set("chat_agent_write_enabled", "yes")
    assert cfg.data["chat_agent_write_enabled"] is True


def test_default_off_registers_no_write_tools(tmp_path):
    runtime = _runtime(tmp_path, enabled=False, root=tmp_path / "workspace")

    assert runtime.write_root is None
    names = set(agent_registry(runtime).names)
    assert not (WRITE_TOOL_NAMES & names), f"默认关却挂了写工具：{names}"


def test_enabled_registers_all_write_tools(tmp_path):
    root = tmp_path / "workspace"
    cfg = _config(tmp_path, enabled=True, root=root)

    runtime = build_agent_runtime(cfg, "")
    assert runtime is not None
    assert runtime.write_root == Path(os.path.realpath(str(root)))

    registry = agent_registry(runtime)
    assert WRITE_TOOL_NAMES <= set(registry.names)

    # build_registry（聊天 worker 的实际装配点）同样要带上写工具
    cfg.agent = runtime
    assert WRITE_TOOL_NAMES <= set(build_registry(cfg).names)


def test_tool_descriptions_state_workspace_only_and_tell_user(tmp_path):
    registry = _registry(tmp_path, root=tmp_path / "workspace")
    specs = {tool.name: tool for tool in registry.tools}

    write_desc = specs["fs_write"].description
    assert "只能写工作区目录" in write_desc
    assert "写之前不用问" in write_desc
    assert "告诉用户你写了什么" in write_desc
    for name in WRITE_TOOL_NAMES:
        assert "工作区" in specs[name].description


# ---------------------------------------------------------------- fs_write

def test_fs_write_creates_parent_dirs_and_reports_bytes(tmp_path):
    root = tmp_path / "workspace"
    target = root / "notes" / "hello.txt"
    registry = _registry(tmp_path, root=root)

    outcome = registry.run("fs_write", {"path": "notes/hello.txt", "content": "你好"})

    assert outcome.ok, outcome.text
    assert target.read_text(encoding="utf-8") == "你好"
    assert "已写入" in outcome.text
    assert "6" in outcome.text  # UTF-8: 你好 = 6 字节
    assert ".feiyu-backup" not in outcome.text


def test_fs_write_backup_naming_and_undo_round_trip(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "note.txt"
    target.write_text("old", encoding="utf-8")
    registry = _registry(tmp_path, root=root)

    outcome = registry.run("fs_write", {"path": "note.txt", "content": "new"})
    assert outcome.ok, outcome.text

    backups = list((root / ".feiyu-backup").rglob("note.txt.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "old"
    assert re.fullmatch(r"note\.txt\.\d{8}T\d{12}Z\.bak", backups[0].name)
    assert str(backups[0]) in outcome.text

    undo = registry.run("fs_undo", {"path": "note.txt"})
    assert undo.ok, undo.text
    assert target.read_text(encoding="utf-8") == "old"
    assert "当前状态备份" in undo.text

    # 撤销本身也备份当前状态：再撤销一次即可回到 new（可逆）
    redo = registry.run("fs_undo", {"path": "note.txt"})
    assert redo.ok, redo.text
    assert target.read_text(encoding="utf-8") == "new"


def test_fs_undo_without_backup_reports_code(tmp_path):
    registry = _registry(tmp_path, root=tmp_path / "workspace")

    outcome = registry.run("fs_undo", {"path": "missing.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_no_backup"


def test_fs_write_atomic_replace_failure_keeps_old_file(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "atomic.txt"
    target.write_text("old", encoding="utf-8")
    registry = _registry(tmp_path, root=root)

    real_replace = os.replace

    def fail_target_replace(src, dst):
        if Path(dst) == target:
            raise OSError("simulated crash before replace")
        return real_replace(src, dst)

    monkeypatch.setattr(agent_write.os, "replace", fail_target_replace)
    outcome = registry.run("fs_write", {"path": "atomic.txt", "content": "new"})

    assert outcome.ok is False
    assert target.read_text(encoding="utf-8") == "old"
    assert not list(root.rglob("*.tmp")), "失败后不得留下临时文件"


@pytest.mark.parametrize("content,code", [
    pytest.param("a" * (agent_write.WRITE_MAX_BYTES + 1), "fs_write_too_large", id="oversize"),
    pytest.param("a\x00b", "fs_binary", id="binary"),
])
def test_fs_write_rejects_oversize_and_binary(tmp_path, content, code):
    registry = _registry(tmp_path, root=tmp_path / "workspace")

    outcome = registry.run("fs_write", {"path": "x.txt", "content": content})

    assert outcome.ok is False
    assert outcome.code == code


# ---------------------------------------------------------------- fs_edit

def test_fs_edit_unique_replacement_reports_line_and_context(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "text.txt"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    registry = _registry(tmp_path, root=root)

    outcome = registry.run(
        "fs_edit", {"path": "text.txt", "old_text": "beta", "new_text": "BETA"}
    )

    assert outcome.ok, outcome.text
    assert target.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"
    assert "第 2 行" in outcome.text
    assert "alpha" in outcome.text and "gamma" in outcome.text
    assert len(list((root / ".feiyu-backup").rglob("text.txt.*.bak"))) == 1


def test_fs_edit_zero_matches_hints_nearest_line(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "text.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    registry = _registry(tmp_path, root=root)

    outcome = registry.run(
        "fs_edit", {"path": "text.txt", "old_text": "delta", "new_text": "x"}
    )

    assert outcome.ok is False
    assert outcome.code == "fs_ambiguous_edit"
    assert "第 2 行" in outcome.text


def test_fs_edit_multiple_matches_requires_more_context(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "text.txt").write_text("x\nx\n", encoding="utf-8")
    registry = _registry(tmp_path, root=root)

    outcome = registry.run(
        "fs_edit", {"path": "text.txt", "old_text": "x", "new_text": "y"}
    )

    assert outcome.ok is False
    assert outcome.code == "fs_ambiguous_edit"
    assert "2" in outcome.text


def test_fs_edit_old_and_new_are_size_limited(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "text.txt").write_text("x", encoding="utf-8")
    registry = _registry(tmp_path, root=root)
    oversized = "a" * (agent_write.EDIT_TEXT_MAX_BYTES + 1)

    old_out = registry.run(
        "fs_edit", {"path": "text.txt", "old_text": oversized, "new_text": "y"}
    )
    new_out = registry.run(
        "fs_edit", {"path": "text.txt", "old_text": "x", "new_text": oversized}
    )

    assert old_out.code == "fs_write_too_large"
    assert new_out.code == "fs_write_too_large"


def test_fs_edit_counts_overlapping_matches_as_ambiguous(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "text.txt").write_text("aaa", encoding="utf-8")
    registry = _registry(tmp_path, root=root)

    outcome = registry.run(
        "fs_edit", {"path": "text.txt", "old_text": "aa", "new_text": "b"}
    )

    assert outcome.ok is False
    assert outcome.code == "fs_ambiguous_edit"


def test_fs_edit_rejects_nul_in_new_text(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "text.txt").write_text("x", encoding="utf-8")
    registry = _registry(tmp_path, root=root)

    outcome = registry.run(
        "fs_edit", {"path": "text.txt", "old_text": "x", "new_text": "a\x00b"}
    )

    assert outcome.ok is False
    assert outcome.code == "fs_binary"


# ---------------------------------------------------------------- 路径围栏

@pytest.mark.parametrize("path", ["../outside.txt", "sub/../../outside.txt"])
def test_fs_write_rejects_parent_escape(tmp_path, path):
    root = tmp_path / "workspace"
    outside = tmp_path / "outside.txt"
    registry = _registry(tmp_path, root=root)

    outcome = registry.run("fs_write", {"path": path, "content": "x"})

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert not outside.exists()


def test_fs_write_rejects_absolute_outside_path(tmp_path):
    root = tmp_path / "workspace"
    outside = tmp_path / "outside.txt"
    registry = _registry(tmp_path, root=root)

    outcome = registry.run("fs_write", {"path": str(outside), "content": "x"})

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert not outside.exists()


@pytest.mark.parametrize("path", ["CON.txt", "sub/NUL"])
def test_fs_write_rejects_device_names_as_escape(tmp_path, path):
    registry = _registry(tmp_path, root=tmp_path / "workspace")

    outcome = registry.run("fs_write", {"path": path, "content": "x"})

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"


@pytest.mark.parametrize("path", ["bad. ", "bad."])
def test_fs_write_rejects_trailing_dot_or_space(tmp_path, path):
    registry = _registry(tmp_path, root=tmp_path / "workspace")

    outcome = registry.run("fs_write", {"path": path, "content": "x"})

    assert outcome.ok is False
    assert outcome.code == "fs_invalid_name"


def test_fs_write_rejects_directory_link_escape(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "escape"
    _make_dir_link(link, outside)
    try:
        registry = _registry(tmp_path, root=root)
        outcome = registry.run("fs_write", {"path": "escape/pwn.txt", "content": "x"})
    finally:
        _remove_dir_link(link)

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert not (outside / "pwn.txt").exists()


def test_workspace_root_falls_back_for_system_directories_and_files(tmp_path):
    default = tmp_path / "default-workspace"
    fallback = Path(os.path.realpath(str(default)))
    windows_dir = os.environ.get("WINDIR")
    protected = Path(windows_dir) if windows_dir else Path(Path.home().anchor)

    assert agent_write.resolve_workspace_root(str(protected), default=default) == fallback
    assert agent_write.resolve_workspace_root("", default=default) == fallback

    not_a_dir = tmp_path / "a-file"
    not_a_dir.write_text("x", encoding="utf-8")
    assert agent_write.resolve_workspace_root(str(not_a_dir), default=default) == fallback

    roaming = os.environ.get("APPDATA")
    if roaming:
        assert agent_write.resolve_workspace_root(roaming, default=default) == fallback


# ---------------------------------------------------------------- 审计

def test_write_audit_stores_lengths_not_secret_body(tmp_path):
    root = tmp_path / "workspace"
    secret = "TOPSECRET-BODY"
    audit_path = tmp_path / "audit.jsonl"
    audit = AgentAuditLog(audit_path)
    registry = _registry(tmp_path, root=root, audit=audit)

    outcome = registry.run("fs_write", {"path": "secret.txt", "content": secret})

    assert outcome.ok, outcome.text
    assert outcome.text.startswith(UNTRUSTED_HEAD)
    assert UNTRUSTED_END in outcome.text
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["tool"] == "fs_write"
    assert record["args"]["content_chars"] == len(secret)
    assert "content" not in record["args"]
    assert secret not in audit_path.read_text(encoding="utf-8")


def test_write_error_goes_through_audit_and_untrusted_wrapper(tmp_path):
    secret = "TOPSECRET-BODY"
    audit_path = tmp_path / "audit-error.jsonl"
    audit = AgentAuditLog(audit_path)
    registry = _registry(tmp_path, root=tmp_path / "workspace", audit=audit)

    outcome = registry.run("fs_write", {"path": "../escape.txt", "content": secret})

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert outcome.text.startswith(UNTRUSTED_HEAD)
    assert UNTRUSTED_END in outcome.text
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["code"] == "fs_outside_workspace"
    assert record["args"]["content_chars"] == len(secret)
    assert secret not in audit_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------- fs_move
#
# 口径对齐 SPEC §4 的事务硬顺序：源先拒链接再 realpath → 目标只限工作区 →
# 复制 + 校验字节数 → 备份 + journal → TOCTOU 复核 → 删源。任何一步失败都必须
# 「源还在、目标不存在」，撤销按 journal 搬回原处，重复撤销如实失败。

def _move_registry(workspace, roots=(), *, audit=None):
    """直接按 ``AgentRuntime`` 装配：只读根由用例精确指定，不掺真实用户目录。"""
    runtime = AgentRuntime(
        fs_roots=tuple(roots),
        write_root=workspace,
        character_id="0",
        audit=audit,
    )
    return agent_registry(runtime, audit=audit)


def _journals(workspace: Path) -> list[Path]:
    """移动日志按目标路径哈希分桶：``_moves/<hash>/move-<stamp>.json``。"""
    root = workspace / agent_write.BACKUP_DIR_NAME / agent_write.MOVE_JOURNAL_DIR_NAME
    return sorted(root.rglob("move-*.json"))


def _make_dangling_link(link: Path, target: Path) -> None:
    """造一个**悬空**的目录链接：先连上再删掉目标（Windows 上不悬空就建不出来）。"""
    target.mkdir(parents=True, exist_ok=True)
    _make_dir_link(link, target)
    target.rmdir()


def test_move_limit_is_64_megabytes():
    """上限初值 64 MB（最终值按本机上限处实测校准，见 PR 报告）。"""
    assert agent_write.MOVE_MAX_BYTES == 64 * 1024 * 1024
    assert agent_write.FS_MOVE_MAX_BYTES == agent_write.MOVE_MAX_BYTES


def test_fs_move_renames_inside_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "旧名.txt"
    source.write_text("内容", encoding="utf-8")
    registry = _move_registry(workspace)

    outcome = registry.run("fs_move", {"source": "旧名.txt", "target": "新名.txt"})

    assert outcome.ok, outcome.text
    assert not source.exists()
    assert (workspace / "新名.txt").read_text(encoding="utf-8") == "内容"
    assert "已移动" in outcome.text and "原样备份" in outcome.text


def test_fs_move_from_readonly_root_into_workspace(tmp_path):
    """只读根 → 工作区：源会被真移走，目标逐字一致。"""
    workspace = tmp_path / "workspace"
    readonly = tmp_path / "Downloads"
    workspace.mkdir()
    readonly.mkdir()
    source = readonly / "会议记录.txt"
    payload = "第一行\n第二行\n".encode("utf-8")
    source.write_bytes(payload)
    registry = _move_registry(workspace, (readonly,))

    outcome = registry.run(
        "fs_move", {"source": str(source), "target": "资料/会议记录.txt"})

    assert outcome.ok, outcome.text
    assert not source.exists(), "源必须真的被移走"
    target = workspace / "资料" / "会议记录.txt"
    assert target.read_bytes() == payload
    assert f"字节数：{len(payload)}" in outcome.text


def test_fs_move_creates_missing_parent_dirs(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    registry = _move_registry(workspace)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "深/层/目录/a.txt"})

    assert outcome.ok, outcome.text
    assert (workspace / "深" / "层" / "目录" / "a.txt").is_file()


@pytest.mark.parametrize("existing", ["file", "dir", "dangling_link"])
def test_fs_move_refuses_existing_target(tmp_path, existing):
    """目标已存在一律拒绝——文件、目录、**悬空链接**都算（lexists 口径）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("甲", encoding="utf-8")
    target = workspace / "占位"
    cleanup = None
    if existing == "file":
        target.write_text("别覆盖我", encoding="utf-8")
    elif existing == "dir":
        target.mkdir()
    else:
        # 悬空但解析后仍在工作区内：这一支才真正走到 lexists 判定
        _make_dangling_link(target, workspace / "gone")
        cleanup = target
    try:
        registry = _move_registry(workspace)
        outcome = registry.run("fs_move", {"source": "a.txt", "target": "占位"})
    finally:
        if cleanup is not None:
            _remove_dir_link(cleanup)

    assert outcome.ok is False
    assert outcome.code == "fs_target_exists"
    assert (workspace / "a.txt").exists(), "拒绝时源文件不能被删"
    if existing == "file":
        assert target.read_text(encoding="utf-8") == "别覆盖我"


def test_fs_move_refuses_target_link_pointing_outside(tmp_path):
    """目标是**指向工作区外**的目录链接：解析后不在工作区，按越界拒绝。"""
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (workspace / "a.txt").write_text("甲", encoding="utf-8")
    link = workspace / "占位"
    _make_dir_link(link, outside)
    try:
        registry = _move_registry(workspace)
        outcome = registry.run("fs_move", {"source": "a.txt", "target": "占位/a.txt"})
    finally:
        _remove_dir_link(link)

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert (workspace / "a.txt").exists()
    assert not (outside / "a.txt").exists()


def test_fs_move_refuses_same_source_and_target(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    registry = _move_registry(workspace)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_same_path"
    assert (workspace / "a.txt").exists()


def test_fs_move_refuses_directory_source(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "文件夹").mkdir()
    (workspace / "文件夹" / "a.txt").write_text("x", encoding="utf-8")
    registry = _move_registry(workspace)

    for source in ("文件夹", "文件夹/"):
        outcome = registry.run("fs_move", {"source": source, "target": "搬到这"})
        assert outcome.ok is False
        assert outcome.code == "fs_is_directory"
    assert (workspace / "文件夹" / "a.txt").exists()


def test_fs_move_refuses_link_source(tmp_path):
    """源本身是链接（目录联接）：移动不跟随链接，源和目标都不许动。"""
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("机密", encoding="utf-8")
    link = workspace / "快捷方式"
    _make_dir_link(link, outside)
    try:
        registry = _move_registry(workspace)
        outcome = registry.run("fs_move", {"source": "快捷方式", "target": "搬过来"})
    finally:
        _remove_dir_link(link)

    assert outcome.ok is False
    assert outcome.code == "fs_move_link"
    assert not (workspace / "搬过来").exists()
    assert (outside / "secret.txt").exists()


def test_fs_move_rejects_junction_escape_from_readonly_root(tmp_path):
    """只读根里夹一个联接点：解析后落在根外 → 拒绝，外面那个文件不能被搬走。"""
    workspace = tmp_path / "workspace"
    readonly = tmp_path / "Downloads"
    outside = tmp_path / "outside"
    for directory in (workspace, readonly, outside):
        directory.mkdir()
    (outside / "secret.txt").write_text("机密", encoding="utf-8")
    link = readonly / "逃逸"
    _make_dir_link(link, outside)
    try:
        registry = _move_registry(workspace, (readonly,))
        outcome = registry.run(
            "fs_move", {"source": str(link / "secret.txt"), "target": "偷来的.txt"})
    finally:
        _remove_dir_link(link)

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert (outside / "secret.txt").exists()
    assert not (workspace / "偷来的.txt").exists()


def test_fs_move_rejects_target_through_junction_inside_workspace(tmp_path):
    """工作区里夹一个联接点当目标父目录：realpath 后在工作区外 → 拒绝。"""
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    link = workspace / "外面"
    _make_dir_link(link, outside)
    try:
        registry = _move_registry(workspace)
        outcome = registry.run("fs_move", {"source": "a.txt", "target": "外面/a.txt"})
    finally:
        _remove_dir_link(link)

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert not (outside / "a.txt").exists()
    assert (workspace / "a.txt").exists()


@pytest.mark.parametrize("source,target", [("CON.txt", "out.txt"), ("a.txt", "NUL")])
def test_fs_move_rejects_device_names(tmp_path, source, target):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    registry = _move_registry(workspace)

    outcome = registry.run("fs_move", {"source": source, "target": target})

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"


def test_fs_move_rejects_source_outside_every_root(tmp_path):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (outside / "a.txt").write_text("x", encoding="utf-8")
    registry = _move_registry(workspace)

    outcome = registry.run(
        "fs_move", {"source": str(outside / "a.txt"), "target": "a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert (outside / "a.txt").exists()


def test_fs_move_refuses_source_inside_backup_dir(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backup_dir = workspace / agent_write.BACKUP_DIR_NAME
    backup_dir.mkdir()
    (backup_dir / "old.txt.bak").write_text("x", encoding="utf-8")
    registry = _move_registry(workspace)

    outcome = registry.run(
        "fs_move", {"source": ".feiyu-backup/old.txt.bak", "target": "old.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert (backup_dir / "old.txt.bak").exists()


def test_fs_move_rejects_oversize_and_leaves_everything_alone(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "big.bin"
    source.write_bytes(b"x" * 9)
    monkeypatch.setattr(agent_write, "MOVE_MAX_BYTES", 8)
    registry = _move_registry(workspace)

    outcome = registry.run("fs_move", {"source": "big.bin", "target": "big2.bin"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_too_large"
    assert source.exists() and not (workspace / "big2.bin").exists()


def test_fs_move_accepts_a_file_exactly_at_the_limit(tmp_path, monkeypatch):
    """边界：恰好等于上限要能移动（`>` 而不是 `>=`）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "edge.bin"
    source.write_bytes(b"x" * 8)
    monkeypatch.setattr(agent_write, "MOVE_MAX_BYTES", 8)
    registry = _move_registry(workspace)

    outcome = registry.run("fs_move", {"source": "edge.bin", "target": "edge2.bin"})

    assert outcome.ok, outcome.text
    assert (workspace / "edge2.bin").read_bytes() == b"x" * 8


@pytest.mark.parametrize("args,code", [
    pytest.param({}, "fs_no_path", id="no-source"),
    pytest.param({"source": "a.txt"}, "fs_no_path", id="no-target"),
    pytest.param({"source": "  ", "target": "b.txt"}, "fs_no_path", id="blank-source"),
])
def test_fs_move_missing_arguments_fail_gracefully(tmp_path, args, code):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    registry = _move_registry(workspace)

    outcome = registry.run("fs_move", args)

    assert outcome.ok is False
    assert outcome.code == code
    assert (workspace / "a.txt").exists()


def test_fs_move_rolls_back_when_source_changes_after_copy(tmp_path, monkeypatch):
    """复制后、删源前源被改动 → 撤销新目标 + 备份，源一个字节都不动。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(b"abc")
    registry = _move_registry(workspace)

    real_journal = agent_write._write_journal

    def journal_then_touch(root, entry):
        path = real_journal(root, entry)
        info = source.stat()
        os.utime(str(source), ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
        return path

    monkeypatch.setattr(agent_write, "_write_journal", journal_then_touch)
    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_source_changed"
    assert source.read_bytes() == b"abc"
    assert not (workspace / "归档" / "a.txt").exists()
    assert not list((workspace / ".feiyu-backup").rglob("*.bak")), "回滚后不留备份"
    journals = _journals(workspace)
    assert len(journals) == 1
    record = json.loads(journals[0].read_text(encoding="utf-8"))
    assert record["rolled_back_at"], "回滚要落在 journal 上（不留活记录）"
    assert record["rollback_reason"] == "source_changed"


def test_fs_move_rolls_back_when_unlink_fails(tmp_path, monkeypatch):
    """删源失败 → 删掉新目标并回滚备份，源文件保持原样。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(b"abc")
    registry = _move_registry(workspace)

    real_unlink = os.unlink

    def fail_source_unlink(path, *args, **kwargs):
        if Path(str(path)) == source:
            raise OSError("simulated unlink failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(agent_write.os, "unlink", fail_source_unlink)
    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_unlink_failed"
    assert source.read_bytes() == b"abc"
    assert not (workspace / "归档" / "a.txt").exists()
    assert not list((workspace / ".feiyu-backup").rglob("*.bak")), "回滚后不留备份"


def test_fs_undo_moves_the_file_back_and_marks_the_journal(tmp_path):
    workspace = tmp_path / "workspace"
    readonly = tmp_path / "Downloads"
    workspace.mkdir()
    readonly.mkdir()
    source = readonly / "a.txt"
    source.write_text("甲", encoding="utf-8")
    registry = _move_registry(workspace, (readonly,))
    assert registry.run(
        "fs_move", {"source": str(source), "target": "归档/a.txt"}).ok

    outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok, outcome.text
    assert not (workspace / "归档" / "a.txt").exists(), "撤销后目标要被搬走"
    assert source.read_text(encoding="utf-8") == "甲"
    journals = _journals(workspace)
    assert len(journals) == 1
    assert json.loads(journals[0].read_text(encoding="utf-8"))["undone_at"]


def test_fs_undo_twice_fails_honestly(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("甲", encoding="utf-8")
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok
    assert registry.run("fs_undo", {"path": "归档/a.txt"}).ok

    again = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert again.ok is False
    assert again.code == "fs_move_already_undone"
    assert (workspace / "a.txt").exists()


def test_fs_undo_refuses_when_target_changed_after_the_move(tmp_path):
    """目标被改过就不敢删：撤销如实失败，两边内容都还在。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("原样", encoding="utf-8")
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok
    (workspace / "归档" / "a.txt").write_text("我后来改的", encoding="utf-8")

    outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_target_changed"
    assert (workspace / "归档" / "a.txt").read_text(encoding="utf-8") == "我后来改的"
    assert not (workspace / "a.txt").exists()


def test_fs_move_audit_records_source_and_target(tmp_path):
    """审计要能看出「搬的是哪个文件、搬到哪」——两条路径都记。"""
    workspace = tmp_path / "workspace"
    readonly = tmp_path / "Downloads"
    workspace.mkdir()
    readonly.mkdir()
    source = readonly / "a.txt"
    source.write_text("甲", encoding="utf-8")
    audit_path = tmp_path / "audit.jsonl"
    registry = _move_registry(workspace, (readonly,), audit=AgentAuditLog(audit_path))

    outcome = registry.run(
        "fs_move", {"source": str(source), "target": "归档/a.txt"})

    assert outcome.ok, outcome.text
    assert outcome.text.startswith(UNTRUSTED_HEAD)
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["tool"] == "fs_move"
    assert record["ok"] is True
    # 审计记的是**模型提交**的原文（两条路径都在），解析后的绝对路径在工具结果里
    assert record["args"]["source"] == str(source)
    assert record["args"]["target"] == "归档/a.txt"
    assert str(workspace / "归档" / "a.txt") in outcome.text


def test_fs_move_is_an_action_tool_with_move_vocabulary():
    """动作红线：fs_move 是动作类工具，查询里带移动词与两条路径（本地匹配、不回显）。"""
    from pet.chat import agent_tools as at

    assert "fs_move" in at._ACTION_TOOL_NAMES
    query = at.action_query("fs_move", {
        "source": r"C:\Users\me\Desktop\a.txt",
        "target": r"C:\Users\me\Desktop\肥鱼工作区\归档\a.txt",
    })
    assert "移动" in query and "归档" in query
    assert "a.txt" in query and "肥鱼工作区" in query


def test_fs_move_red_line_is_evaluated_before_the_move(tmp_path):
    """红线闸先于 handler：命中「别乱搬文件」时，搬动仍然发生但结果里带约束块。"""
    from pet.chat.memory_recall import LESSON_CONSTRAINT_HEAD

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("甲", encoding="utf-8")
    lessons = [{
        "id": "l1",
        "text": "整理文件之前先问用户，别自作主张把文件搬走",
        "layer": "lesson",
        "source": "manual",
        "keywords": [],
        "created_at": "2026-10-23T00:00:00+00:00",
        "updated_at": "2026-10-23T00:00:00+00:00",
        "hits": 0,
    }]
    registry = ToolRegistry(
        agent_write.write_tools(workspace), lesson_source=lambda: lessons)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok, outcome.text
    assert outcome.text.startswith(LESSON_CONSTRAINT_HEAD)
    assert "别自作主张把文件搬走" in outcome.text
    assert (workspace / "归档" / "a.txt").is_file()


def test_fs_move_description_says_the_source_really_moves(tmp_path):
    registry = _move_registry(tmp_path / "workspace")
    specs = {tool.name: tool for tool in registry.tools}

    desc = specs["fs_move"].description
    assert "真正移走" in desc
    assert "不覆盖" in desc and "不跟随链接" in desc
    assert "工作区" in desc and "64 MB" in desc
    params = specs["fs_move"].parameters
    assert params["required"] == ["source", "target"]


def test_settings_row_copy_discloses_the_new_side_effect(tmp_path):
    """设置页文案必须同步：源侧删除是新副作用，旧文案只写「写入」等于瞒着用户。"""
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config as _Config
    from pet.settings_widgets import SettingRow

    app = QApplication.instance() or QApplication([])
    page = _AiSettingsPage(_Config(base=tmp_path / "cfg"))
    try:
        row = page.findChild(SettingRow, "settingRow_chat_agent_write_enabled")
        assert row is not None
        text = row.hint_label.text()
        assert "真正移走" in text, text
        assert "撤销" in text and "默认关闭" in text
        assert "目标都仅限肥鱼工作区目录" in text, "写入/移动的目标范围要写清楚"
    finally:
        page.deleteLater()
        app.processEvents()
