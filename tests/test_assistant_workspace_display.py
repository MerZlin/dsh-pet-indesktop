# -*- coding: utf-8 -*-
"""B2 工作区显示：写根 / 执行根 / 可读根 / 待重启差异都要如实说。

三个根在代码里本来就是三份真值（`work_record.workspace_id` 同时吃这三个），
但旧显示只看写根短名（`turn.py::workspace_summary` → `workspace_label`）：
执行器固定根与只读根**一个字都不入显示**，用户看到「工作区 桌面」就以为
助手写进桌面、读也只在桌面。

本文件钉四件事：

1. 三个根不同时，顶栏那一行**都要出现**；
2. 只读根只在"不是出厂默认"时出现（默认三目录是常量，不值得占顶栏）；
3. 执行器根在本次进程内固定：配置改了没重启，必须明说「重启后生效」；
4. 显示不许新造第二套工作区计算：身份仍由 `workspace_id_now` 算，
   本批只是把同一次解析的**三个根**取出来显示。

不建 QApplication：`turn.py` 的这两条路只读配置与进程内执行器实例。
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from pet.assistant import turn as asst_turn
from pet.assistant import work_record
from pet.config import Config


def _config(tmp_path):
    return Config(base=tmp_path)


def _workspace(tmp_path, name="项目"):
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    return root


def _real(path) -> str:
    """比较用的规范化形式（Windows 上 realpath 会展开短名，字符串不一定逐字相等）。"""
    return os.path.normcase(os.path.realpath(str(path)))


def _same(first, second) -> bool:
    return _real(first) == _real(second)


def _fake_exec_runtime(root):
    """只读替身：`peek_exec_runtime` 的返回形状（exec_coordinator.workspace_root）。"""
    return SimpleNamespace(
        coordinator=SimpleNamespace(workspace_root=str(root)),
        workspace_root=str(root))


@pytest.fixture
def no_exec_runtime(monkeypatch):
    monkeypatch.setattr("pet.chat.exec_runtime.peek_exec_runtime", lambda: None)


def _set_exec_runtime(monkeypatch, root):
    monkeypatch.setattr("pet.chat.exec_runtime.peek_exec_runtime",
                        lambda: _fake_exec_runtime(root))


# ---------------------------------------------------------------- 常态
def test_the_plain_line_names_the_write_root_only(tmp_path, no_exec_runtime):
    cfg = _config(tmp_path)
    root = _workspace(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(root))
    line = asst_turn.workspace_line(cfg)
    assert line == "工作区 项目", line
    assert asst_turn.status_summary(cfg).startswith("工作区 项目")


def test_the_default_read_roots_do_not_occupy_the_top_line(tmp_path, no_exec_runtime, monkeypatch):
    default_root = tmp_path / "default-read"
    default_root.mkdir()
    monkeypatch.setattr("pet.chat.agent_tools.default_fs_roots", lambda use_qt=True: (default_root,))
    cfg = _config(tmp_path)
    root = _workspace(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(root))
    facts = asst_turn.workspace_facts(cfg)
    # 出厂白名单是"装好就不会变"的常量：它真实存在，但不占顶栏那一行。
    assert facts.fs_roots, "白名单根必须真的读得到（真实权限事实）"
    assert facts.extra_roots == ()
    assert "可读" not in asst_turn.workspace_line(cfg), (
        "出厂默认的可读根不该占顶栏（用户没改就不喊）")
    # 但它们必须在 tooltip 里如实列出——用户想核对权限就得看得到。
    detail = asst_turn.workspace_detail(cfg)
    for item in facts.fs_roots:
        assert os.path.normcase(str(item)) in os.path.normcase(detail), detail


# ---------------------------------------------------------------- 反例 7
def test_write_exec_and_read_roots_are_all_shown_when_they_differ(
        tmp_path, monkeypatch):
    """写根 / 执行根 / 可读根三者不同时，三个都要显示出来。"""
    cfg = _config(tmp_path)
    write = _workspace(tmp_path, "项目")
    exec_root = _workspace(tmp_path, "旧项目")
    read = _workspace(tmp_path, "资料")
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(write))
    cfg.set("chat_agent_fs_roots", str(read))
    _set_exec_runtime(monkeypatch, exec_root)

    line = asst_turn.workspace_line(cfg)
    assert "工作区 项目" in line, line
    assert "执行 旧项目" in line, line
    assert "可读" in line and "资料" in line, line
    facts = asst_turn.workspace_facts(cfg)
    assert facts.exec_root == str(exec_root)
    assert any(_same(item, read) for item in facts.fs_roots)


# ---------------------------------------------------------------- 反例 8
def test_a_changed_workspace_says_it_takes_effect_after_a_restart(
        tmp_path, monkeypatch):
    """执行器根在本进程内固定：配置改了没重启，必须明说「重启后生效」。"""
    cfg = _config(tmp_path)
    write = _workspace(tmp_path, "新目录")
    exec_root = _workspace(tmp_path, "旧目录")
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(write))
    _set_exec_runtime(monkeypatch, exec_root)

    line = asst_turn.workspace_line(cfg)
    assert "重启后生效" in line, line
    detail = asst_turn.workspace_detail(cfg)
    normalized = os.path.normcase(detail)
    assert "重启" in detail
    assert _real(exec_root) in normalized and _real(write) in normalized, detail


def test_the_same_root_is_not_reported_as_a_pending_restart(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    root = _workspace(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(root))
    _set_exec_runtime(monkeypatch, root)

    line = asst_turn.workspace_line(cfg)
    assert "执行" not in line and "重启后生效" not in line, line


# ---------------------------------------------------------------- 只读
def test_read_only_keeps_its_old_contract_but_still_shows_the_executor(
        tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    root = _workspace(tmp_path, "旧项目")
    cfg.set("chat_agent_write_enabled", False)
    _set_exec_runtime(monkeypatch, root)

    assert asst_turn.workspace_summary(cfg) == "只读（不可写）", "旧契约不变"
    line = asst_turn.workspace_line(cfg)
    assert line.startswith("工作区 只读"), line
    assert "执行 旧项目" in line, "写关着但执行器仍固定在一个根上，必须说"
    assert "重启后生效" in line, "关掉写能力同样要重启才换执行器"


# ---------------------------------------------------------------- 不新造第二套真值
def test_the_identity_still_comes_from_the_same_three_roots(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    write = _workspace(tmp_path, "项目")
    exec_root = _workspace(tmp_path, "旧项目")
    read = _workspace(tmp_path, "资料")
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(write))
    cfg.set("chat_agent_fs_roots", str(read))
    _set_exec_runtime(monkeypatch, exec_root)

    facts = asst_turn.workspace_facts(cfg)
    expected = work_record.workspace_id(
        write, fs_roots=facts.fs_roots, exec_root=exec_root)
    assert asst_turn.workspace_id_now(cfg) == expected, (
        "显示用的三个根必须与身份用的三个根是同一份解析")


# ---------------------------------------------------------------- 顶栏塞得下
def test_the_line_stays_short_and_the_tooltip_carries_the_paths(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    write = _workspace(tmp_path, "一个名字很长很长的工作区目录")
    exec_root = _workspace(tmp_path, "另一个名字也很长的执行根目录")
    read = _workspace(tmp_path, "第三个可读根")
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(write))
    cfg.set("chat_agent_fs_roots", str(read))
    _set_exec_runtime(monkeypatch, exec_root)

    line = asst_turn.workspace_line(cfg)
    assert len(line) <= 60, f"顶栏那一行放不下：{line}"
    detail = os.path.normcase(asst_turn.workspace_detail(cfg))
    for root in (write, exec_root, read):
        assert str(root) not in line, f"顶栏不摆绝对路径：{line}"
        assert _real(root) in detail, f"路径要在 tooltip 里：{root}"


def test_root_labels_use_short_names(tmp_path, no_exec_runtime):
    """短名规则：只取目录名，顶部不是路径栏。"""
    cfg = _config(tmp_path)
    root = tmp_path / "deep" / "nested" / "资料库"
    root.mkdir(parents=True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(root))
    assert asst_turn.workspace_line(cfg) == "工作区 资料库"


def test_the_tooltip_explains_why_a_restart_is_needed(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    write = _workspace(tmp_path, "新目录")
    exec_root = _workspace(tmp_path, "旧目录")
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(write))
    _set_exec_runtime(monkeypatch, exec_root)

    detail = asst_turn.workspace_detail(cfg)
    assert "本进程" in detail or "启动时" in detail, detail
    assert "写入根" in detail and "执行根" in detail and "可读根" in detail, detail


# ---------------------------------------------------------------- 不许炸
def test_a_broken_exec_runtime_never_breaks_the_header(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    root = _workspace(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(root))

    def explode():
        raise RuntimeError("执行器探针炸了")

    monkeypatch.setattr("pet.chat.exec_runtime.peek_exec_runtime", explode)
    assert "工作区 项目" in asst_turn.workspace_line(cfg)


def test_a_missing_write_root_is_reported_as_unset(tmp_path, no_exec_runtime):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(tmp_path / "不存在的目录"))
    facts = asst_turn.workspace_facts(cfg)
    assert facts.write_root, "解析失败的路径原样保留（与 workspace_summary 同一条兜底）"
    assert asst_turn.workspace_line(cfg).startswith("工作区 ")
