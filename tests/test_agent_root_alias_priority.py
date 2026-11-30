# -*- coding: utf-8 -*-
"""K4D-FIX：写工作区进入可读面之后，**不许抢走既有短名/相对路径的解析结果**。

K4D 让"刚写进去的文件能立刻读回来"（写根进可读面）。代价必须付得干净：

1. **短名/别名匹配仍然只认原有只读根**：新追加的目录即便恰好叫 `文档`/`Downloads`
   （或是某个短名），也不会把原本解析到既有只读根的短名抢走；
2. **同名相对路径优先级不变**：同一个相对路径在"原有只读根"和"写工作区"里都存在时，
   仍然解析到**原有只读根**那一份（顺序在前，这是旧行为）；
3. **自定义工作区仍然写后能读**（K4D 的收益不许因为修回归而丢）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.config import Config


def _runtime(read_roots, write_root):
    return at.AgentRuntime(fs_roots=tuple(read_roots), write_root=Path(write_root))


def _registry(read_roots, write_root):
    return at.agent_registry(_runtime(read_roots, write_root))


def test_a_same_named_file_in_the_workspace_does_not_win_over_the_read_root(tmp_path):
    """同名**文件**：相对路径仍然解析到原有只读根那一份。"""
    read_root = tmp_path / "documents"
    read_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (read_root / "notes.txt").write_text("只读根里的那一份\n", encoding="utf-8")
    (workspace / "notes.txt").write_text("工作区里的那一份\n", encoding="utf-8")

    registry = _registry([read_root], workspace)
    outcome = registry.run("fs_read", {"path": "notes.txt"})
    assert outcome.ok is True, outcome.text
    assert "只读根里的那一份" in outcome.text, "短名/相对路径被写工作区抢走了"
    assert "工作区里的那一份" not in outcome.text


def test_a_same_named_directory_in_the_workspace_does_not_win(tmp_path):
    """同名**目录**：`项目/report.txt` 仍然解析到只读根里的 `项目/`。"""
    read_root = tmp_path / "documents"
    (read_root / "项目").mkdir(parents=True)
    workspace = tmp_path / "workspace"
    (workspace / "项目").mkdir(parents=True)
    (read_root / "项目" / "report.txt").write_text("只读根的项目\n", encoding="utf-8")
    (workspace / "项目" / "report.txt").write_text("工作区的项目\n", encoding="utf-8")

    registry = _registry([read_root], workspace)
    outcome = registry.run("fs_read", {"path": "项目/report.txt"})
    assert outcome.ok is True, outcome.text
    assert "只读根的项目" in outcome.text, "相对目录被写工作区抢走了"


def test_a_file_named_like_the_workspace_still_wins_over_the_workspace_name(tmp_path):
    """只读根里有个**无扩展名文件**恰好与写工作区同名：相对路径必须解析到那份文件。

    这条正是"短名匹配把写根当别名"的现场：写工作区叫 `archive`，只读根里也有一个
    叫 `archive` 的文件。短名匹配如果允许新追加的写根参与，就会把它解析成**目录**
    （写工作区本身），于是 `fs_read archive` 报"这是一个目录"——而用户要的是那份文件。
    """
    read_root = tmp_path / "documents"
    read_root.mkdir()
    (read_root / "archive").write_text("只读根里的同名文件" + chr(10), encoding="utf-8")
    workspace = tmp_path / "archive"
    workspace.mkdir()
    (workspace / "工作区里的东西.txt").write_text("工作区内容" + chr(10), encoding="utf-8")

    registry = _registry([read_root], workspace)
    outcome = registry.run("fs_read", {"path": "archive"})
    assert outcome.ok is True, f"短名被写工作区抢走了：{outcome.code} {outcome.text[:160]}"
    assert "只读根里的同名文件" in outcome.text


def test_a_directory_named_like_the_workspace_still_wins(tmp_path):
    """只读根里有个**同名目录**：`fs_list archive` 必须列只读根那个目录。"""
    read_root = tmp_path / "documents"
    (read_root / "archive").mkdir(parents=True)
    (read_root / "archive" / "只读根的说明.txt").write_text("内容" + chr(10), encoding="utf-8")
    workspace = tmp_path / "archive"
    workspace.mkdir()
    (workspace / "工作区里的东西.txt").write_text("工作区内容" + chr(10), encoding="utf-8")

    registry = _registry([read_root], workspace)
    outcome = registry.run("fs_list", {"path": "archive"})
    assert outcome.ok is True, outcome.text
    assert "只读根的说明.txt" in outcome.text, f"短名解析到了写工作区：{outcome.text[:200]}"
    assert "工作区里的东西.txt" not in outcome.text


def test_a_chinese_alias_of_an_existing_root_is_unaffected_by_the_workspace(tmp_path):
    """中文别名（`文档`）仍然指既有的只读根，写工作区换成什么名字都不影响。"""
    read_root = tmp_path / "Documents"
    read_root.mkdir()
    (read_root / "说明.txt").write_text("只读根的说明" + chr(10), encoding="utf-8")
    workspace = tmp_path / "文档"
    workspace.mkdir()
    (workspace / "别处.txt").write_text("工作区的文件" + chr(10), encoding="utf-8")

    registry = _registry([read_root], workspace)
    for alias in ("文档", "Documents", "documents"):
        outcome = registry.run("fs_list", {"path": alias})
        assert outcome.ok is True, f"{alias}: {outcome.text}"
        assert "说明.txt" in outcome.text, f"短名 {alias} 被抢走了：{outcome.text[:200]}"


def test_a_custom_workspace_is_still_readable_right_after_writing(tmp_path):
    """K4D 的收益不许丢：自定义工作区（不在任何只读根里）写完之后立刻能读回来。"""
    read_root = tmp_path / "documents"
    read_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    registry = _registry([read_root], workspace)

    target = workspace / "产出" / "报告.txt"
    assert registry.run(
        "fs_write", {"path": str(target), "content": "刚写的内容\n"}).ok is True
    read_back = registry.run("fs_read", {"path": str(target)})
    assert read_back.ok is True, read_back.text
    assert "刚写的内容" in read_back.text
    # 相对路径也读得到（根下确实存在这个相对路径时，写根是合法候选）
    by_relative = registry.run("fs_read", {"path": "产出/报告.txt"})
    assert by_relative.ok is True, by_relative.text
    assert "刚写的内容" in by_relative.text
    # 反向：只在只读根里的文件仍然读得到
    (read_root / "原件.txt").write_text("只读根内容\n", encoding="utf-8")
    assert "只读根内容" in registry.run("fs_read", {"path": "原件.txt"}).text


def test_the_production_assembly_keeps_the_same_priority(tmp_path):
    """生产装配（`build_agent_runtime` + `agent_registry`）走同一条优先级。"""
    config = Config(base=tmp_path / "cfg")
    read_root = tmp_path / "documents"
    read_root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (read_root / "same.txt").write_text("只读根\n", encoding="utf-8")
    (workspace / "same.txt").write_text("工作区\n", encoding="utf-8")
    config.set("chat_agent_tools", True)
    config.set("chat_agent_write_enabled", True)
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_agent_fs_roots", str(read_root))

    runtime = at.build_agent_runtime(config, "")
    assert runtime is not None
    registry = at.agent_registry(runtime)
    outcome = registry.run("fs_read", {"path": "same.txt"})
    assert outcome.ok is True, outcome.text
    assert "只读根" in outcome.text
    assert "工作区" not in outcome.text
