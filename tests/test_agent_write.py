# -*- coding: utf-8 -*-
"""Personal Agent v0.5：受控写/编辑工具（工作区内原子写 + 备份 + 撤销）。

测试口径对齐 SPEC-v05-write.md：

- 默认开（4.5.0 UX 返工）：``chat_agent_write_enabled`` 默认 True、工作区根是桌面，
  关掉之后运行环境一个写工具都不装配（关的那一侧仍在 ``test_default_off_*`` 里钉住）；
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
import threading
from pathlib import Path

import pytest

from pet.chat import agent_write
from pet.chat.agent_tools import (
    AUDIT_ARG_CHARS,
    UNTRUSTED_END,
    UNTRUSTED_HEAD,
    AgentAuditLog,
    AgentRuntime,
    ToolError,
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

def test_write_tools_default_on_and_default_workspace_is_the_desktop(tmp_path):
    """4.5.0 UX 返工：写能力默认开，默认工作区就是**桌面根目录**（不再套一层目录）。"""
    from pet.config import default_agent_write_root

    cfg = Config(base=tmp_path / "cfg")

    assert cfg.get("chat_agent_write_enabled") is True
    root = Path(cfg.get("chat_agent_write_root"))
    assert root.is_absolute()
    assert root == Path(default_agent_write_root())
    assert root.name.lower() == "desktop"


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
    # 2026-10-31 改写：原文 `assert "写之前不用问" in write_desc`。写授权三档接上之后
    # 那句话在 `confirm` / `workspace`（覆盖写）档下是假的——工具**会**先问一次。新断言
    # 钉的是同一件事里永远成立的那一半：说明必须讲清"要不要问由档位决定、工具自己处理、
    # 被拒时原因可读"，并且仍然要求模型写完之后告诉用户（原文第二条保留）。
    assert "由授权档位决定" in write_desc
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
        # K4D-FIX：提交面不再"直接 replace 到目标"，而是先把**核对过的那一份**改名挪开
        # （`os.replace(target, keeper)`），再用排他创建挂上新内容。这里就打第一步。
        if Path(src) == target:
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


#: 事务面测试用的固定内容（bytes 字面量只能写 ASCII，中文一律 encode）。
SOURCE_TEXT = "源内容".encode("utf-8")
OTHER_TEXT = "别人写的内容".encode("utf-8")
ORIGINAL_TEXT = "原样".encode("utf-8")
EDITED_TEXT = "我后来改的".encode("utf-8")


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


def test_fs_move_concurrent_same_target_only_one_wins(tmp_path, monkeypatch):
    """两个 fs_move 同时抢同一个目标：**恰好一个**成功，另一个如实报 fs_target_exists。

    竞态是手工造的（不是靠 sleep 猜时序）：两边都过了「目标是否存在」检查——在
    ``_ensure_parent`` 里对齐，那是检查之后、提交之前的唯一公共接缝——再一起去提交。
    提交必须是「不存在才创建」：旧实现用 ``os.replace`` 落目标，后者会盖掉前者，
    两个源都被删掉、目标只剩一个人的内容，却两边都报成功。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payloads = {"a.txt": "甲的内容".encode("utf-8"), "b.txt": "乙的内容".encode("utf-8")}
    for name, payload in payloads.items():
        (workspace / name).write_bytes(payload)
    registry = _move_registry(workspace)

    barrier = threading.Barrier(2, timeout=60)
    real_ensure_parent = agent_write._ensure_parent

    def align_then_ensure(target, root):
        # 先对齐再干活：`_ensure_parent` 的调用点就在「目标是否存在」检查之后，所以两边
        # 一到栅栏就已经都通过了检查；把栅栏放在建目录/复制之前，后面任何一步失败都不会
        # 把另一边晾在栅栏上（那会变成一条假的竞态失败）。
        barrier.wait()
        real_ensure_parent(target, root)

    monkeypatch.setattr(agent_write, "_ensure_parent", align_then_ensure)

    results: dict[str, object] = {}

    def worker(name, source):
        results[name] = registry.run(
            "fs_move", {"source": source, "target": "归档/同名.txt"})

    threads = [
        threading.Thread(target=worker, args=("a", "a.txt"), daemon=True),
        threading.Thread(target=worker, args=("b", "b.txt"), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert set(results) == {"a", "b"}, f"两个线程都必须收口：{results}"
    winners = [name for name, outcome in results.items() if outcome.ok]
    assert len(winners) == 1, f"同一目标只能有一个移动成功：{results}"
    winner = winners[0]
    loser = "b" if winner == "a" else "a"
    assert results[loser].code == "fs_target_exists"

    target = workspace / "归档" / "同名.txt"
    assert target.read_bytes() == payloads[f"{winner}.txt"], "目标必须是成功那一侧的完整内容"
    assert not (workspace / f"{winner}.txt").exists(), "成功那一侧的源被移走"
    assert (workspace / f"{loser}.txt").read_bytes() == payloads[f"{loser}.txt"], \
        "失败那一侧的源文件必须原样还在"
    assert len(_journals(workspace)) == 1, "只有一次移动落地，只能有一条日志"
    assert not [item for item in (workspace / "归档").iterdir() if item.name.endswith(".tmp")], \
        "失败那一侧不许留下临时文件"


def test_commit_new_file_refuses_to_overwrite_the_same_target_twice(tmp_path):
    """提交原语的确定性口径：同一个目标只认第一个提交者（不靠线程调度）。"""
    source_a = tmp_path / "a.bin"
    source_a.write_bytes(SOURCE_TEXT)
    source_b = tmp_path / "b.bin"
    source_b.write_bytes(OTHER_TEXT)
    target = tmp_path / "target.bin"

    staged_a = agent_write._stage_copy(source_a, target.parent, target.name)
    agent_write._commit_new_file(staged_a, target)
    staged_b = agent_write._stage_copy(source_b, target.parent, target.name)
    with pytest.raises(FileExistsError):
        agent_write._commit_new_file(staged_b, target)

    assert target.read_bytes() == SOURCE_TEXT, "后提交的必须失败，且不许盖掉先提交的内容"
    assert not list(target.parent.glob(".*.tmp")), "失败提交的临时文件要清掉"


def test_fs_move_rollback_never_deletes_a_target_it_does_not_own(tmp_path, monkeypatch):
    """回滚只删本事务创建的目标：事务中途目标被别人换掉，回滚一个字都不许碰。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    real_journal = agent_write._write_journal

    def journal_then_source_moves_and_target_is_stolen(root, entry):
        path = real_journal(root, entry)
        info = source.stat()
        os.utime(str(source), ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
        # 目标在提交之后被别的写面换掉（fs_write/覆盖写就是 os.replace 语义）
        (workspace / "抢位.tmp").write_bytes(OTHER_TEXT)
        os.replace(str(workspace / "抢位.tmp"), str(target))
        return path

    monkeypatch.setattr(
        agent_write, "_write_journal", journal_then_source_moves_and_target_is_stolen)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_source_changed"
    assert target.read_bytes() == OTHER_TEXT, "回滚删掉了不是本事务创建的文件"
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须原样还在"


def test_fs_move_rolls_back_the_new_target_when_the_backup_dir_is_blocked(tmp_path):
    """备份目录被同名文件占住：删源之前就失败，新目标必须被撤掉，源原地不动。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    moved = workspace / agent_write.BACKUP_DIR_NAME / agent_write.MOVED_BACKUP_DIR_NAME
    moved.parent.mkdir(parents=True, exist_ok=True)
    moved.write_text("同名文件占位", encoding="utf-8")
    registry = _move_registry(workspace)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_write_failed"
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须还在"
    assert not (workspace / "归档" / "a.txt").exists(), "删源前的失败必须把新目标撤掉"
    assert not _journals(workspace), "没落地就没有日志"


def test_fs_move_rolls_back_the_new_target_when_the_journal_write_fails(tmp_path, monkeypatch):
    """写移动日志失败：源还在但目标已落盘、又没有日志可撤销——必须回滚成「只有源」。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    registry = _move_registry(workspace)

    def fail_journal(root, entry):
        raise ToolError("写移动日志失败（模拟）", code="fs_write_failed")

    monkeypatch.setattr(agent_write, "_write_journal", fail_journal)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_write_failed"
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须还在"
    assert not (workspace / "归档" / "a.txt").exists(), "没有日志的新目标必须撤掉"
    assert not list((workspace / agent_write.BACKUP_DIR_NAME).rglob("*.bak")), \
        "这次移动的备份也要撤掉"


def test_fs_move_without_hardlink_support_still_refuses_to_overwrite(tmp_path, monkeypatch):
    """文件系统不支持硬链接（FAT/部分网络盘）时退回 O_EXCL 占位：**仍然**不覆盖。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_bytes(SOURCE_TEXT)
    (workspace / "b.txt").write_bytes(OTHER_TEXT)
    registry = _move_registry(workspace)

    def no_hardlinks(src, dst, *args, **kwargs):
        raise OSError(1, "simulated: no hardlink support", str(dst))

    monkeypatch.setattr(agent_write.os, "link", no_hardlinks)

    first = registry.run("fs_move", {"source": "a.txt", "target": "归档/同名.txt"})
    assert first.ok, first.text
    assert (workspace / "归档" / "同名.txt").read_bytes() == SOURCE_TEXT

    second = registry.run("fs_move", {"source": "b.txt", "target": "归档/同名.txt"})
    assert second.ok is False
    assert second.code == "fs_target_exists"
    assert (workspace / "归档" / "同名.txt").read_bytes() == SOURCE_TEXT, "后者不许覆盖前者"
    assert (workspace / "b.txt").read_bytes() == OTHER_TEXT

    # 兜底路径落地的事务同样能撤销
    assert registry.run("fs_undo", {"path": "归档/同名.txt"}).ok
    assert (workspace / "a.txt").read_bytes() == SOURCE_TEXT


def test_exclusive_placeholder_is_cleaned_up_when_the_write_fails(tmp_path, monkeypatch):
    """兜底提交写到一半失败：占位文件必须按归属清掉，不许留半截目标。"""
    staged = tmp_path / "staged.bin"
    staged.write_bytes(b"x" * 4096)
    target = tmp_path / "target.txt"

    with monkeypatch.context() as patched:
        patched.setattr(
            agent_write.shutil, "copyfileobj",
            lambda *a, **k: (_ for _ in ()).throw(OSError("simulated write failure")))
        with pytest.raises(OSError):
            agent_write._write_new_file_exclusive(staged, target)
    assert not target.exists(), "写失败必须清掉自己创建的占位文件"

    target.write_bytes(OTHER_TEXT)
    with pytest.raises(FileExistsError):
        agent_write._write_new_file_exclusive(staged, target)
    assert target.read_bytes() == OTHER_TEXT, "占位提交同样不许覆盖已有文件"

    # 同名**目录**在 Windows 上会让 O_EXCL 报 PermissionError：要统一成「目标已存在」，
    # 否则并发抢位会被报成一次普通失败。
    occupied = tmp_path / "占位目录"
    occupied.mkdir()
    with pytest.raises(FileExistsError):
        agent_write._write_new_file_exclusive(staged, occupied)


def test_unlink_owned_only_deletes_files_this_transaction_created(tmp_path):
    """归属校验的单元口径：没有凭据、或者 inode 对不上，一个字都不删。"""
    path = tmp_path / "x.txt"
    path.write_bytes(SOURCE_TEXT)

    assert agent_write._unlink_owned(path, None) is False
    assert agent_write._unlink_owned(path, (0, 0)) is False
    assert path.exists()

    info = os.lstat(str(path))
    assert agent_write._unlink_owned(path, (info.st_dev, info.st_ino)) is True
    assert not path.exists()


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


def _fail_publish_to(monkeypatch, blocked: Path) -> None:
    """让「把文件发布到 ``blocked`` 这个路径」这一步失败（权限变化 / 文件被占用）。

    旧实现用 ``os.replace(staged, source)`` 发布，新实现走「不存在才创建」的
    ``_publish_new_file``；两边都打断——测的是发布失败之后磁盘留下了什么，而不是
    具体的发布手段。
    """
    real_replace = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(str(dst)) == blocked:
            raise PermissionError(13, "simulated publish failure", str(dst))
        return real_replace(src, dst, *args, **kwargs)

    def publish(staged, target):
        raise PermissionError(13, "simulated publish failure", str(target))

    monkeypatch.setattr(agent_write.os, "replace", replace)
    monkeypatch.setattr(agent_write, "_publish_new_file", publish, raising=False)


def test_fs_undo_keeps_the_target_when_the_restore_cannot_be_published(tmp_path, monkeypatch):
    """恢复源文件那一步失败：目标必须仍然在，不许出现「两处都没有文件」。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payload = "甲的内容".encode("utf-8")
    (workspace / "a.txt").write_bytes(payload)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok

    with monkeypatch.context() as patched:
        _fail_publish_to(patched, workspace / "a.txt")
        outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_failed"
    assert target.read_bytes() == payload, "恢复失败把唯一一份完整文件删掉了"
    assert not (workspace / "a.txt").exists()
    assert not [item for item in workspace.iterdir() if item.name.endswith(".tmp")], \
        "失败后不留临时文件"

    # 故障消失后必须能自愈：再来一次撤销就搬回去了
    retry = registry.run("fs_undo", {"path": "归档/a.txt"})
    assert retry.ok, retry.text
    assert (workspace / "a.txt").read_bytes() == payload
    assert not target.exists()


def test_fs_undo_rolls_the_source_back_when_the_target_cannot_be_removed(tmp_path, monkeypatch):
    """源已恢复、目标删不掉：把刚恢复的源撤回，磁盘回到「文件仍在目标处」。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payload = "甲的内容".encode("utf-8")
    (workspace / "a.txt").write_bytes(payload)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok

    real_unlink = os.unlink

    def fail_target_unlink(path, *args, **kwargs):
        if Path(str(path)) == target:
            raise PermissionError(13, "simulated unlink failure", str(path))
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(agent_write.os, "unlink", fail_target_unlink)
        outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_failed"
    assert target.read_bytes() == payload, "文件必须仍完整留在目标处"
    assert not (workspace / "a.txt").exists(), "撤销没有执行完，刚恢复的源要撤回"

    retry = registry.run("fs_undo", {"path": "归档/a.txt"})
    assert retry.ok, retry.text
    assert (workspace / "a.txt").read_bytes() == payload


def test_fs_undo_does_not_delete_a_target_that_changed_during_the_restore(
        tmp_path, monkeypatch):
    """恢复途中目标被改过：宁可整体不撤销，也不删掉那份改过的文件。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_bytes(ORIGINAL_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok

    real_stage = agent_write._stage_copy

    def stage_then_touch(*args, **kwargs):
        staged = real_stage(*args, **kwargs)
        target.write_bytes(EDITED_TEXT)
        return staged

    monkeypatch.setattr(agent_write, "_stage_copy", stage_then_touch)

    outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_target_changed"
    assert target.read_bytes() == EDITED_TEXT, "改过的目标不许删"
    assert not (workspace / "a.txt").exists(), "撤销没有执行，刚恢复的源要撤回"
    assert not [item for item in workspace.iterdir() if item.name.endswith(".tmp")]


def test_fs_move_audit_records_source_and_target(tmp_path):
    """审计要能看出「搬的是哪个文件、搬到哪」，长路径按产品上限截断。

    审计记的是**模型提交**的原文，但 ``summarize_args`` 对超过
    ``AUDIT_ARG_CHARS`` 的字符串保留前 120 字符并以省略号收尾——这是产品策略，
    用例验证它而不是要求取消它；解析后的绝对目标路径仍在工具结果里。
    """
    workspace = tmp_path / "workspace"
    # 目录嵌套把源路径稳定顶过 120 字符：Windows 临时根的长度因机器而异。
    readonly = tmp_path / "Downloads" / ("d" * 40) / ("e" * 40)
    workspace.mkdir()
    readonly.mkdir(parents=True)
    source = readonly / "a.txt"
    source.write_text("甲", encoding="utf-8")
    assert len(str(source)) > AUDIT_ARG_CHARS
    audit_path = tmp_path / "audit.jsonl"
    registry = _move_registry(workspace, (readonly,), audit=AgentAuditLog(audit_path))

    outcome = registry.run(
        "fs_move", {"source": str(source), "target": "归档/a.txt"})

    assert outcome.ok, outcome.text
    assert outcome.text.startswith(UNTRUSTED_HEAD)
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["tool"] == "fs_move"
    assert record["ok"] is True
    # 长 source 按 120 字符截断；短 target 原样保留。两者都是模型提交的原文。
    assert record["args"]["source"] == str(source)[:AUDIT_ARG_CHARS] + "…"
    assert len(record["args"]["source"]) == AUDIT_ARG_CHARS + 1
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


def test_the_write_trust_row_carries_the_cost_the_removed_switch_used_to_state(tmp_path):
    """B3 改写（原文钉 `settingRow_chat_agent_write_enabled` 的文案）。

    规格 §2.5 #21：「允许写文件」那一行整行从用户面移除（键与运行时不动，顶栏档位是它的
    写入者），所以"写入有什么真实副作用"不能再靠那一行的说明来披露。判据换成两半，
    强度不变——**代价必须仍有出处**：

    ① 剩下的那条写授权行（「写文件前问我」）逐字写明它的代价（定时任务没有确认窗 ⇒
       逐条确认档会拒绝写），三档后果仍由 `exec_trust.write_tier_copy` 逐档说清；
    ② 源侧删除 / 目标范围 / 撤销这些 `fs_move` 语义仍由工具描述如实披露（本文件上方
       那几条用例守，多一个字节都没少）。
    """
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.assistant.settings_copy import ADVANCED_WRITE_TRUST_DESC
    from pet.chat.exec_trust import write_tier_copy
    from pet.config import Config as _Config

    app = QApplication.instance() or QApplication([])
    page = AssistantSettingsDrawer(_Config(base=tmp_path / "cfg"))
    try:
        assert page.findChild(object, "settingRow_chat_agent_write_enabled") is None
        assert "chat_agent_write_enabled" not in page.rows
        assert "定时任务没有确认窗" in ADVANCED_WRITE_TRUST_DESC
        assert "拒绝写" in ADVANCED_WRITE_TRUST_DESC
        for tier in ("confirm", "workspace", "always"):
            assert write_tier_copy(tier), tier
        assert "工作区外" in write_tier_copy("always"), "工作区外一律拒绝这一句不许丢"
    finally:
        page.deleteLater()
        app.processEvents()


# --------------------------------------------------- 事务面残余（复审第三轮）
#
# 四条都是「报成功/报失败但磁盘不是那么回事」的残余：
# ① 发布后按路径重新读身份却不和提交凭据比对，会把别人换进来的文件记成本事务目标；
# ② ``_unlink_owned`` 无条件 True，删不掉也被当成撤回成功；
# ③ 移动日志永久抢占撤销链，``move → edit → undo`` 永远撤不掉那次编辑；
# ④ 归属校验与按路径删除不原子，同进程的写可以在窗口里插进来（需要路径锁）。


def _owned_token(path: Path) -> tuple[int, int]:
    info = os.lstat(str(path))
    return (int(info.st_dev), int(info.st_ino))


def _lock_is_free_from_another_thread(path) -> bool:
    """在**另一个线程**里试拿该路径的进程内锁。

    ``threading.RLock`` 只有持有线程能重入，所以「另一个线程拿不到」= 确实有线程
    正持有它（不靠 sleep 猜时序）；操作结束后再拿一次必须成功。
    """
    verdict: dict[str, bool] = {}

    def probe() -> None:
        lock = agent_write._write_lock_for(path)
        if lock.acquire(blocking=False):
            verdict["free"] = True
            lock.release()
        else:
            verdict["free"] = False

    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(30)
    assert verdict, "路径锁探针没有收口"
    return verdict["free"]


def test_unlink_owned_reports_a_failed_delete(tmp_path, monkeypatch):
    """缺陷 2（单元）：删不掉就是 False——旧实现无条件 True，调用点据此报「撤回成功」。"""
    path = tmp_path / "x.txt"
    path.write_bytes(SOURCE_TEXT)
    token = _owned_token(path)

    def fail_unlink(target, *args, **kwargs):
        raise PermissionError(13, "simulated unlink failure", str(target))

    with monkeypatch.context() as patched:
        patched.setattr(agent_write.os, "unlink", fail_unlink)
        assert agent_write._unlink_owned(path, token) is False
    assert path.exists(), "删除失败时文件必须还在"

    assert agent_write._unlink_owned(path, token) is True
    assert not path.exists()


def test_fs_undo_reports_both_copies_when_neither_side_can_be_removed(tmp_path, monkeypatch):
    """缺陷 2（端到端）：目标删不掉、刚恢复的源也撤不回来 → 必须如实说「两份都在」。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payload = "甲的内容".encode("utf-8")
    (workspace / "a.txt").write_bytes(payload)
    source = workspace / "a.txt"
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok

    real_unlink = os.unlink

    def fail_both(path, *args, **kwargs):
        if Path(str(path)) in (target, source):
            raise PermissionError(13, "simulated unlink failure", str(path))
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(agent_write.os, "unlink", fail_both)
        outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_failed"
    assert target.read_bytes() == payload
    assert source.read_bytes() == payload, "两处各留一份完整内容"
    assert str(source) in outcome.text and str(target) in outcome.text, \
        f"两份都在时要把两个路径都写出来让用户确认删哪个：{outcome.text}"


def test_fs_move_fails_when_the_target_is_replaced_right_after_publish(tmp_path, monkeypatch):
    """缺陷 1：发布之后、读身份之前目标被别人换掉——不许把它记成本事务的目标。

    换文件的一方用裸 ``os.replace``，等价于**另一个进程**的写面：那是不受本进程
    路径锁约束的窗口，只能靠发布后复核 ``(dev, ino)`` 归属来拦。用 ``threading.Barrier``
    把两边对齐，不靠 sleep 猜时序。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    stolen = tmp_path / "抢位.bin"
    stolen.write_bytes(OTHER_TEXT)
    registry = _move_registry(workspace)

    barrier = threading.Barrier(2, timeout=60)
    real_commit = agent_write._commit_new_file

    def commit_then_let_the_other_writer_in(staged, where):
        token = real_commit(staged, where)
        barrier.wait()  # 本事务已经发布
        barrier.wait()  # 对方的 os.replace 已经落地
        return token

    monkeypatch.setattr(agent_write, "_commit_new_file", commit_then_let_the_other_writer_in)

    def other_writer() -> None:
        barrier.wait()
        os.replace(str(stolen), str(target))
        barrier.wait()

    thief = threading.Thread(target=other_writer, daemon=True)
    thief.start()
    try:
        outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})
    finally:
        thief.join(30)

    assert outcome.ok is False, f"目标被换掉还报移动成功：{outcome.text}"
    assert outcome.code == "fs_move_target_replaced"
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须没有动"
    assert target.read_bytes() == OTHER_TEXT, "回滚不许删掉别人换进来的文件"
    assert not _journals(workspace), "没走到记日志就不该有日志"
    assert not list((workspace / agent_write.BACKUP_DIR_NAME).rglob("*.bak"))
    assert not [item for item in target.parent.iterdir() if item.name.endswith(".tmp")], \
        "失败后不留临时文件"


def test_write_lock_is_shared_per_path(tmp_path):
    """缺陷 4 的口径前提：同一路径（realpath 归一 + 大小写归一）只有一把锁。"""
    workspace = tmp_path / "workspace"
    (workspace / "sub").mkdir(parents=True)
    first = agent_write._write_lock_for(workspace / "a.txt")
    assert agent_write._write_lock_for(workspace / "sub" / ".." / "a.txt") is first
    assert agent_write._write_lock_for(workspace / "b.txt") is not first
    if os.name == "nt":
        assert agent_write._write_lock_for(workspace / "A.TXT") is first


@pytest.mark.parametrize("case", ["fs_write", "fs_move", "fs_undo", "rollback"])
def test_write_entries_hold_the_path_lock_through_their_window(tmp_path, monkeypatch, case):
    """缺陷 4：四段（写提交 / 移动窗口 / 撤销整段 / 回滚）全程持有该路径的锁。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)
    if case == "fs_undo":
        assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok

    lock_path = workspace / "w.txt" if case == "fs_write" else target
    seam = {
        # K4D-FIX：写提交面的临时文件写入搬进了 `os_transaction.stage_bytes`
        # （同一个窗口：版本守卫 + 路径锁都还持着）
        "fs_write": "os_transaction.stage_bytes",
        "fs_move": "_write_journal",
        "fs_undo": "_mark_journal",
        "rollback": "_mark_journal",
    }[case]
    if "." in seam:
        module_name, attribute = seam.split(".", 1)
        seam_module = getattr(agent_write, module_name)
        real = getattr(seam_module, attribute)
        setter = lambda value: monkeypatch.setattr(seam_module, attribute, value)  # noqa: E731
    else:
        real = getattr(agent_write, seam)
        setter = lambda value: monkeypatch.setattr(agent_write, seam, value)  # noqa: E731
    inside: dict[str, bool] = {}

    def probing(*args, **kwargs):
        inside["free"] = _lock_is_free_from_another_thread(lock_path)
        return real(*args, **kwargs)

    if case == "rollback":
        # 写完日志之后让源文件变样 → 事务回滚；回滚里的 _mark_journal 就是探针点
        real_journal = agent_write._write_journal

        def journal_then_bump_source(root, entry):
            path = real_journal(root, entry)
            info = os.stat(str(workspace / "a.txt"))
            os.utime(str(workspace / "a.txt"),
                     ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
            return path

        monkeypatch.setattr(agent_write, "_write_journal", journal_then_bump_source)

    setter(probing)
    if case == "fs_write":
        outcome = registry.run("fs_write", {"path": "w.txt", "content": "内容"})
    elif case in ("fs_move", "rollback"):
        outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})
    else:
        outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert inside.get("free") is False, f"{case} 的窗口里没有人持有路径锁"
    assert outcome.ok is (case != "rollback"), outcome.text
    assert _lock_is_free_from_another_thread(lock_path) is True, f"{case} 结束后没有放锁"


def test_fs_write_cannot_replace_the_target_inside_a_move_window(tmp_path, monkeypatch):
    """缺陷 4 的行为面：移动的「查存在→提交→记身份→删源」窗口里同进程的写不许插进来。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    in_window = threading.Event()
    release = threading.Event()
    real_journal = agent_write._write_journal

    def journal_then_hold(root, entry):
        path = real_journal(root, entry)
        in_window.set()
        assert release.wait(60), "移动窗口没有被放行"
        return path

    write_done = threading.Event()
    real_write_file = agent_write._write_file

    def write_then_flag(*args, **kwargs):
        result = real_write_file(*args, **kwargs)
        write_done.set()
        return result

    monkeypatch.setattr(agent_write, "_write_journal", journal_then_hold)
    monkeypatch.setattr(agent_write, "_write_file", write_then_flag)

    results: dict[str, object] = {}

    def mover() -> None:
        results["move"] = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    def writer() -> None:
        results["write"] = registry.run(
            "fs_write", {"path": "归档/a.txt", "content": "乙写的内容"})

    move_thread = threading.Thread(target=mover, daemon=True)
    move_thread.start()
    assert in_window.wait(60), "移动没有走到窗口"
    write_thread = threading.Thread(target=writer, daemon=True)
    write_thread.start()
    # 移动仍停在窗口里：写必须被同一把路径锁挡在提交之外（旧实现里它几百毫秒内就换了目标）
    blocked = not write_done.wait(2.0)
    release.set()
    move_thread.join(30)
    write_thread.join(30)

    assert blocked, "移动没走完，同进程的写就把目标换掉了"
    assert set(results) == {"move", "write"}, f"两边都要收口：{results}"
    assert results["move"].ok, results["move"].text
    assert results["write"].ok, results["write"].text
    assert target.read_text(encoding="utf-8") == "乙写的内容"
    assert not (workspace / "a.txt").exists()


def test_fs_undo_after_a_move_and_an_edit_undoes_the_edit(tmp_path):
    """缺陷 3：移动之后又编辑过，撤销要撤**那次编辑**，不许被移动日志拦住。

    移动日志只在「目标仍是日志记录的那一份」时才算数；被写过之后它不再是用户的
    最后一步动作，撤销必须落到备份链上。日志本身不许被这次撤销消费掉。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("原样", encoding="utf-8")
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok
    assert registry.run(
        "fs_edit", {"path": "归档/a.txt", "old_text": "原样", "new_text": "我后来改的"}).ok
    assert target.read_text(encoding="utf-8") == "我后来改的"

    outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok, f"撤销被移动日志拦住了：{outcome.text}"
    assert target.read_text(encoding="utf-8") == "原样", "撤销要回到移动之后、编辑之前的内容"
    journals = _journals(workspace)
    assert len(journals) == 1
    assert not json.loads(journals[0].read_text(encoding="utf-8")).get("undone_at"), \
        "这次撤的是编辑，移动日志不许被消费掉"
    assert not (workspace / "a.txt").exists(), "移动没被撤销，源不许擅自搬回去"


def test_fs_undo_keeps_walking_the_backup_chain_after_undoing_the_edit(tmp_path):
    """编辑撤销之后再来一次：走可逆的备份链（回到撤销前），仍然不许报移动错误。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("原样", encoding="utf-8")
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok
    assert registry.run(
        "fs_edit", {"path": "归档/a.txt", "old_text": "原样", "new_text": "我后来改的"}).ok
    assert registry.run("fs_undo", {"path": "归档/a.txt"}).ok

    again = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert again.ok, f"备份链又被移动日志拦住了：{again.text}"
    assert target.read_text(encoding="utf-8") == "我后来改的", "撤销的撤销（可逆语义）"
    assert not json.loads(_journals(workspace)[0].read_text(encoding="utf-8")).get("undone_at")


def test_fs_undo_after_the_move_was_undone_and_the_path_recreated(tmp_path):
    """移动已撤销 → 重新创建同名文件 → 编辑 → 撤销：撤的是编辑，不许报「已撤销过」。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("甲", encoding="utf-8")
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok
    assert registry.run("fs_undo", {"path": "归档/a.txt"}).ok
    assert not target.exists()
    assert registry.run("fs_write", {"path": "归档/a.txt", "content": "乙"}).ok
    assert registry.run(
        "fs_edit", {"path": "归档/a.txt", "old_text": "乙", "new_text": "丙"}).ok
    assert target.read_text(encoding="utf-8") == "丙"

    outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok, f"撤销被「移动已撤销」拦住了：{outcome.text}"
    assert target.read_text(encoding="utf-8") == "乙", "撤的是重建之后那次编辑"


# --------------------------------------------------- 事务面残余（复审第四轮）
#
# 五条仍然都是「报成功/报失败但磁盘不是那么回事」：
# ① ``fs_move`` 只锁目标不锁源：源路径上的写与移动不互斥，写入的新内容会被 unlink 带走；
# ② ``fs_undo`` 按旧日志取锁、按新日志执行：真正要动的源不在锁集合里；
# ③ 发布凭据只比 ``(dev, ino)``：同 inode 原地覆写发现不了，且删源前不再复核目标；
# ④ ``_rollback_move`` 丢弃删除结果：删不掉仍说「已撤销新文件」；
# ⑤ ``fs_edit`` 的读与写在锁外：旧快照盖掉别人的更新。


def _stat_identity(path: Path) -> tuple[int, int, int, int]:
    return agent_write._identity(os.lstat(str(path)))


def _rewrite_in_place(path: Path, payload: bytes) -> None:
    """**同 inode** 原地覆写：等价于另一个进程用 ``file.write()`` 覆盖（不走 os.replace）。

    inode 不变、size/mtime 变——只比 ``(dev, ino)`` 的归属判定会把它当成「还是我的」。
    这里顺手断言这两个前提，免得用例自己写错了还以为在测原地覆写。
    """
    before = _stat_identity(path)
    with open(path, "r+b") as handle:
        handle.write(payload)
        handle.truncate()
        handle.flush()
        os.fsync(handle.fileno())
    after = _stat_identity(path)
    assert after[:2] == before[:2], "原地覆写必须保持同一个 inode"
    assert after != before, "原地覆写必须让 size/mtime 变"


def test_fs_move_holds_the_source_lock_so_a_concurrent_write_is_not_deleted(tmp_path, monkeypatch):
    """缺陷 1：只锁目标时，源路径上的写能在「源 lstat 之后、删源之前」插进来被删掉。

    移动持有的目标锁与 ``fs_write`` 持有的**源**锁毫无关系，于是：别人刚写进源的新内容
    既不在移动的备份里（备份的是它覆盖之前的旧内容），也不在目标里，被 ``unlink`` 送走
    之后彻底消失，而移动照样报成功。修复后移动同时持源锁，写只能排在移动之后，
    新内容落在源路径上、不被删。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_text("旧内容", encoding="utf-8")
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    in_window = threading.Event()
    release = threading.Event()
    real_journal = agent_write._write_journal

    def journal_then_hold(root, entry):
        # 源 lstat 已经在锁内做过；日志写完、删源之前是这个缺陷的窗口
        path = real_journal(root, entry)
        in_window.set()
        assert release.wait(60), "移动窗口没有被放行"
        return path

    write_done = threading.Event()
    real_write_file = agent_write._write_file

    def write_then_flag(*args, **kwargs):
        result = real_write_file(*args, **kwargs)
        write_done.set()
        return result

    monkeypatch.setattr(agent_write, "_write_journal", journal_then_hold)
    monkeypatch.setattr(agent_write, "_write_file", write_then_flag)

    results: dict[str, object] = {}

    def mover() -> None:
        results["move"] = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    def writer() -> None:
        results["write"] = registry.run(
            "fs_write", {"path": "a.txt", "content": "别人刚写的新内容"})

    move_thread = threading.Thread(target=mover, daemon=True)
    move_thread.start()
    assert in_window.wait(60), "移动没有走到窗口"
    write_thread = threading.Thread(target=writer, daemon=True)
    write_thread.start()
    # 移动停在窗口里：写必须被**源**的路径锁挡住（旧实现里它立刻落地，随后被删）
    blocked = not write_done.wait(2.0)
    release.set()
    move_thread.join(60)
    write_thread.join(30)

    assert blocked, "移动窗口里同进程的写直接把源换掉了（移动没有持有源的路径锁）"
    assert set(results) == {"move", "write"}, f"两边都要收口：{results}"
    assert results["move"].ok, results["move"].text
    assert results["write"].ok, results["write"].text
    assert target.read_text(encoding="utf-8") == "旧内容", "目标必须是搬走的那一份"
    assert source.read_text(encoding="utf-8") == "别人刚写的新内容", \
        "别人写进源的新内容被移动删掉了"


def test_fs_undo_relocks_when_the_journal_appears_after_it_picked_its_locks(
        tmp_path, monkeypatch):
    """缺陷 2：撤销按**旧**日志取锁、按**新**日志执行，恢复的源不在锁集合里。

    时序全部用事件对齐（不猜时间）：撤销第一次查日志时日志还不存在（拿到 ``None``），
    让它停在那儿；另一条线程把移动做完（日志此刻才出现）；撤销继续，按「只有目标」取的
    锁进去后重读到新日志。修复后必须核对锁集合、放锁按新集合重取，最终**持有源的锁**
    才去恢复文件。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    first_check_done = threading.Event()
    move_done = threading.Event()
    real_live = agent_write._live_move_journal
    calls = {"n": 0}

    def hide_the_journal_the_first_time(root, where):
        calls["n"] += 1
        if calls["n"] == 1:
            first_check_done.set()
            assert move_done.wait(60), "另一条线程没有把移动做完"
            return None
        return real_live(root, where)

    monkeypatch.setattr(agent_write, "_live_move_journal", hide_the_journal_the_first_time)

    held: dict[str, bool] = {}
    probed = {"done": False}
    real_check = agent_write._check_target_unchanged

    def check_then_probe_locks(entry, where):
        if not probed["done"]:
            probed["done"] = True
            held["source"] = not _lock_is_free_from_another_thread(source)
            held["target"] = not _lock_is_free_from_another_thread(target)
        return real_check(entry, where)

    monkeypatch.setattr(agent_write, "_check_target_unchanged", check_then_probe_locks)

    results: dict[str, object] = {}

    def undoing() -> None:
        results["undo"] = registry.run("fs_undo", {"path": "归档/a.txt"})

    def moving() -> None:
        assert first_check_done.wait(60), "撤销没有先查一次日志"
        results["move"] = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})
        move_done.set()

    undo_thread = threading.Thread(target=undoing, daemon=True)
    move_thread = threading.Thread(target=moving, daemon=True)
    undo_thread.start()
    move_thread.start()
    undo_thread.join(90)
    move_thread.join(30)

    assert results.get("move") is not None and results["move"].ok, f"移动没有成功：{results}"
    assert calls["n"] >= 3, f"撤销没有按新日志重取锁（只查了 {calls['n']} 次日志）"
    assert held.get("source") is True, "撤销恢复源文件时没有持有源的路径锁"
    assert held.get("target") is True, "撤销没有持有目标的路径锁"
    assert results.get("undo") is not None and results["undo"].ok, f"撤销失败：{results}"
    assert source.read_bytes() == SOURCE_TEXT, "文件要搬回原处"
    assert not target.exists()


def test_fs_undo_gives_up_honestly_when_the_locked_paths_keep_changing(tmp_path, monkeypatch):
    """缺陷 2 的上限：日志集合一直在变时必须**有界**——如实报冲突并放弃，不无限重取。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "归档" / "a.txt"
    target.parent.mkdir()
    target.write_bytes(SOURCE_TEXT)
    registry = _move_registry(workspace)

    calls = {"n": 0}

    def always_a_new_source(root, where):
        calls["n"] += 1
        return (workspace / "不存在.json", {
            "kind": "move",
            "version": 1,
            "source": str(workspace / f"源{calls['n']}.txt"),
            "target": str(target),
            "backup": str(workspace / "不存在.bak"),
            "bytes": len(SOURCE_TEXT),
            "target_identity": list(_stat_identity(target)),
        })

    monkeypatch.setattr(agent_write, "_live_move_journal", always_a_new_source)

    outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_undo_lock_conflict", f"没有如实报锁冲突：{outcome.text}"
    assert calls["n"] >= 4, f"撤销根本没有重取锁：只查了 {calls['n']} 次日志"
    assert calls["n"] <= agent_write.UNDO_LOCK_ATTEMPTS * 2, \
        f"重取次数没有上限：{calls['n']} 次（上限 {agent_write.UNDO_LOCK_ATTEMPTS} 轮）"
    assert target.read_bytes() == SOURCE_TEXT, "放弃时不许动目标"


def test_fs_move_detects_an_in_place_rewrite_of_the_target_after_publish(tmp_path, monkeypatch):
    """缺陷 3a：同 inode 原地覆写（size/mtime 变、inode 不变）必须被认出来。

    旧实现只比 ``(dev, ino)``，把别人就地改过的文件记成「本事务的目标」，随后删源、
    报移动成功——别人的改动只剩在目标那一份里，撤销时又被当成「未改变」删掉。
    这里在发布之后、读身份之前注入一次原地覆写。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    real_commit = agent_write._commit_new_file

    def commit_then_rewrite_in_place(staged, where):
        token = real_commit(staged, where)
        _rewrite_in_place(where, OTHER_TEXT)
        return token

    monkeypatch.setattr(agent_write, "_commit_new_file", commit_then_rewrite_in_place)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False, f"目标被就地改过还报移动成功：{outcome.text}"
    assert outcome.code == "fs_move_target_modified"
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须原样还在"
    assert target.read_bytes() == OTHER_TEXT, "别人就地改过的内容不许被回滚删掉"


def test_fs_move_rechecks_the_target_before_deleting_the_source(tmp_path, monkeypatch):
    """缺陷 3b：读完目标身份到删源之间没有任何复核——同 inode 原地覆写能钻这个窗口。

    删源之前再 ``lstat`` 一次目标（很便宜）：身份不符就回滚，且**不删**那份被改过的
    文件（同一个 inode，删了就把别人的改动带走了），如实告诉用户目标处留了一份。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    real_journal = agent_write._write_journal

    def journal_then_rewrite(root, entry):
        # 日志写在「读目标身份」之后、「删源」之前，正是这个窗口
        path = real_journal(root, entry)
        _rewrite_in_place(target, OTHER_TEXT)
        return path

    monkeypatch.setattr(agent_write, "_write_journal", journal_then_rewrite)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False, f"删源之前没复核目标：{outcome.text}"
    assert outcome.code == "fs_move_target_modified"
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须原样还在"
    assert target.read_bytes() == OTHER_TEXT, "别人就地改过的内容不许被删"
    assert str(target) in outcome.text, f"要告诉用户目标处留了一份文件：{outcome.text}"


def test_fs_move_says_the_target_is_left_over_when_rollback_cannot_delete_it(
        tmp_path, monkeypatch):
    """缺陷 4：回滚删不掉新目标时，不许再告诉用户「已撤销新文件」。

    构造：删源失败 → 回滚要删本事务的新目标，而这一步也失败（文件被占用/权限变化）。
    旧实现丢掉 ``_unlink_owned`` 的返回值、照删备份并报「已撤销新文件」，用户以为
    干净了，其实目标还在；备份也没了，事后连线索都没有。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    real_unlink = os.unlink

    def fail_both(path, *args, **kwargs):
        if Path(str(path)) in (source, target):
            raise PermissionError(13, "simulated unlink failure", str(path))
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(agent_write.os, "unlink", fail_both)
        outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_unlink_failed"
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须没有动"
    assert target.read_bytes() == SOURCE_TEXT, "删不掉的新目标仍然在"
    assert "已撤销新文件" not in outcome.text, f"目标还在却说撤掉了：{outcome.text}"
    assert str(target) in outcome.text, f"没告诉用户目标处多了一份文件：{outcome.text}"
    assert list((workspace / agent_write.BACKUP_DIR_NAME).rglob("*.bak")), \
        "目标没删掉就把这次移动的备份也删了（事后没有线索）"


def test_fs_edit_holds_the_lock_from_read_to_write(tmp_path, monkeypatch):
    """缺陷 5：读 → 唯一匹配校验 → 写不在同一把锁里，旧快照会盖掉别人的更新。

    另一个写者在「编辑读到旧文本」之后写入新文本，编辑再用旧快照整份写回并报成功：
    别人的更新消失。修复后整段在同一把（可重入）锁里，写只能排在编辑之后。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "text.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    registry = _move_registry(workspace)

    read_done = threading.Event()
    release = threading.Event()
    real_read = agent_write._read_text_file

    def read_then_hold(where):
        text = real_read(where)
        read_done.set()
        assert release.wait(60), "编辑窗口没有被放行"
        return text

    write_done = threading.Event()
    real_write_file = agent_write._write_file

    def write_then_flag(*args, **kwargs):
        result = real_write_file(*args, **kwargs)
        write_done.set()
        return result

    monkeypatch.setattr(agent_write, "_read_text_file", read_then_hold)
    monkeypatch.setattr(agent_write, "_write_file", write_then_flag)

    results: dict[str, object] = {}

    def editing() -> None:
        results["edit"] = registry.run(
            "fs_edit", {"path": "text.txt", "old_text": "beta", "new_text": "BETA"})

    def writing() -> None:
        assert read_done.wait(60), "编辑没有读到文本"
        results["write"] = registry.run(
            "fs_write", {"path": "text.txt", "content": "别人写的新内容"})

    edit_thread = threading.Thread(target=editing, daemon=True)
    edit_thread.start()
    assert read_done.wait(60), "编辑没有读到文本"
    write_thread = threading.Thread(target=writing, daemon=True)
    write_thread.start()
    # 编辑停在「读到旧文本、还没写」：写必须被同一把路径锁挡住
    blocked = not write_done.wait(2.0)
    release.set()
    edit_thread.join(60)
    write_thread.join(30)

    assert blocked, "编辑还没写完，同进程的写就把文件换掉了（读写在锁外）"
    assert set(results) == {"edit", "write"}, f"两边都要收口：{results}"
    assert results["edit"].ok, results["edit"].text
    assert results["write"].ok, results["write"].text
    assert target.read_text(encoding="utf-8") == "别人写的新内容"
    backups = [
        item.read_text(encoding="utf-8")
        for item in (workspace / agent_write.BACKUP_DIR_NAME).rglob("text.txt.*.bak")
    ]
    assert "alpha\nBETA\n" in backups, f"编辑的结果没有先落地（被旧快照盖掉）：{backups}"


# --------------------------------------------------- 事务面残余（复审第五轮）
#
# 一处**代码里根本没有**的检查（不是极窄的跨进程窗口）：``fs_move`` 发布目标并记下
# ``(dev, ino, size, mtime_ns)`` 之后，外部写者**原地改写**目标（同 inode，``open(w)``
# 不走 ``os.replace``），随后事务的任一步失败走回滚——回滚里的删除判据只比 ``(dev, ino)``，
# 于是把别人刚改进去的内容当自己的删掉，而那份内容不在任何备份里。
# 上一轮只在两条**成功路径**上加了四元组比对，失败回滚分支调用的删除函数仍然只比归属。


def _backup_files(workspace: Path) -> list[Path]:
    return list((workspace / agent_write.BACKUP_DIR_NAME).rglob("*.bak"))


def _move_journal_record(workspace: Path) -> dict:
    journals = _journals(workspace)
    assert len(journals) == 1, f"本次移动应当只有一条日志：{journals}"
    return json.loads(journals[0].read_text(encoding="utf-8"))


def test_fs_move_rollback_keeps_an_in_place_rewrite_when_the_source_changed(
        tmp_path, monkeypatch):
    """源也变了 → 走 ``source_changed`` 回滚：目标的原地改写**不许**被连带删掉。

    日志写完、源复核之前是这条分支的入口。目标的 (dev, ino) 没变、size/mtime 变了，
    只比归属的回滚会把这份改动删掉——它不在任何备份里（备份的是移动开始时的源）。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    real_journal = agent_write._write_journal

    def journal_then_rewrite_target_and_touch_source(root, entry):
        path = real_journal(root, entry)
        info = source.stat()
        os.utime(str(source), ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
        _rewrite_in_place(target, OTHER_TEXT)
        return path

    monkeypatch.setattr(
        agent_write, "_write_journal", journal_then_rewrite_target_and_touch_source)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_source_changed", outcome.text
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须原样还在"
    assert target.read_bytes() == OTHER_TEXT, "回滚删掉了别人对目标的原地改写"
    assert "已撤销新文件" not in outcome.text, f"目标还在却说撤掉了：{outcome.text}"
    assert str(target) in outcome.text, f"没告诉用户目标处留了一份：{outcome.text}"
    assert _backup_files(workspace), "目标没删掉就把这次移动的唯一副本删了"
    record = _move_journal_record(workspace)
    assert record["target_removed"] is False, record
    assert record["target_leftover"] is True, record


def test_fs_move_rollback_keeps_an_in_place_rewrite_when_the_backup_dir_is_blocked(
        tmp_path, monkeypatch):
    """准备阶段失败（备份目录被同名文件占住）也走回滚，同一条判据：别人的改动不删。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    moved = workspace / agent_write.BACKUP_DIR_NAME / agent_write.MOVED_BACKUP_DIR_NAME
    moved.parent.mkdir(parents=True, exist_ok=True)
    moved.write_text("同名文件占位", encoding="utf-8")
    registry = _move_registry(workspace)

    real_backup_path = agent_write._move_backup_path

    def rewrite_then_take_the_backup_path(where, root):
        _rewrite_in_place(target, OTHER_TEXT)
        return real_backup_path(where, root)

    monkeypatch.setattr(agent_write, "_move_backup_path", rewrite_then_take_the_backup_path)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_write_failed", outcome.text
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须原样还在"
    assert target.read_bytes() == OTHER_TEXT, "回滚删掉了别人对目标的原地改写"
    assert "已撤销新文件" not in outcome.text, f"目标还在却说撤掉了：{outcome.text}"
    assert str(target) in outcome.text, f"没告诉用户目标处留了一份：{outcome.text}"


def test_fs_move_rollback_keeps_an_in_place_rewrite_when_the_journal_write_fails(
        tmp_path, monkeypatch):
    """准备阶段失败（journal 写不进去）也走回滚：别人的改动不删，备份也不许跟着删。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    def rewrite_then_fail_journal(root, entry):
        _rewrite_in_place(target, OTHER_TEXT)
        raise ToolError("写移动日志失败（模拟）", code="fs_write_failed")

    monkeypatch.setattr(agent_write, "_write_journal", rewrite_then_fail_journal)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_write_failed", outcome.text
    assert source.read_bytes() == SOURCE_TEXT, "源文件必须原样还在"
    assert target.read_bytes() == OTHER_TEXT, "回滚删掉了别人对目标的原地改写"
    assert "已撤销新文件" not in outcome.text, f"目标还在却说撤掉了：{outcome.text}"
    assert str(target) in outcome.text, f"没告诉用户目标处留了一份：{outcome.text}"
    assert _backup_files(workspace), "目标没删掉就把这次移动的唯一副本删了"


def test_fs_move_rollback_still_deletes_an_untouched_target(tmp_path, monkeypatch):
    """正常回滚（目标没被改过）必须照旧：目标删掉、备份清掉、日志如实标 removed。

    收紧判据不许把正常路径一起收掉——否则每次失败都留一份多余文件。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(SOURCE_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)

    real_journal = agent_write._write_journal

    def journal_then_touch_source(root, entry):
        path = real_journal(root, entry)
        info = source.stat()
        os.utime(str(source), ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
        return path

    monkeypatch.setattr(agent_write, "_write_journal", journal_then_touch_source)

    outcome = registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_source_changed", outcome.text
    assert "已撤销新文件" in outcome.text, f"正常回滚也没敢删目标：{outcome.text}"
    assert not target.exists(), "目标没被改过就该被撤掉"
    assert not _backup_files(workspace), "目标真删掉了，这次移动的备份也要清掉"
    record = _move_journal_record(workspace)
    assert record["target_removed"] is True, record
    assert record["target_leftover"] is False, record


def test_fs_undo_does_not_delete_a_target_rewritten_in_place_during_the_restore(
        tmp_path, monkeypatch):
    """撤销侧走同一个判据：恢复源之后发现目标被原地改写，不删、把刚恢复的源撤回。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.txt"
    source.write_bytes(ORIGINAL_TEXT)
    target = workspace / "归档" / "a.txt"
    registry = _move_registry(workspace)
    assert registry.run("fs_move", {"source": "a.txt", "target": "归档/a.txt"}).ok

    real_stage = agent_write._stage_copy

    def stage_then_rewrite_in_place(*args, **kwargs):
        staged = real_stage(*args, **kwargs)
        _rewrite_in_place(target, EDITED_TEXT)
        return staged

    monkeypatch.setattr(agent_write, "_stage_copy", stage_then_rewrite_in_place)

    outcome = registry.run("fs_undo", {"path": "归档/a.txt"})

    assert outcome.ok is False
    assert outcome.code == "fs_move_target_changed", outcome.text
    assert target.read_bytes() == EDITED_TEXT, "撤销删掉了别人对目标的原地改写"
    assert not source.exists(), "撤销没有执行完，刚恢复的源要撤回"
