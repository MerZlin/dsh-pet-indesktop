# -*- coding: utf-8 -*-
"""K4D-FIX：读不出来的**归因**不许过度断言。

同一个 ``PermissionError`` 可能来自三种完全不同的现场，说法必须跟着证据走：

| 现场 | 正确结论 |
|---|---|
| 有人用**独占**句柄占着（``share=0``） | 被占用（``fs_locked``） |
| 系统已经给了明确的非共享冲突 ``winerror`` | 按那个原因说（``fs_permission``），**不再探** |
| 另有**普通读者**持有文件 | 本来就读得出来（所以根本不该报错）；即便报了，也不能断言"被占用" |

关键回归：探针必须复刻**普通读取**的共享条件。旧实现用 ``share=0`` 去探，任何一个
正常读者都会让它失败——于是"别人正在读"被说成"别人在写"。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import sys
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import fs_structured as fsx

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3


def _handle(path, *, access, share):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    value = kernel32.CreateFileW(str(path), access, share, None, OPEN_EXISTING, 0, None)
    invalid = ctypes.c_void_p(-1).value
    if value in (None, invalid):
        raise OSError(ctypes.get_last_error(), "CreateFileW")
    return value, kernel32


def _close(pair) -> None:
    handle, kernel32 = pair
    kernel32.CloseHandle(ctypes.c_void_p(handle))


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    return root


def _registry(workspace: Path) -> at.ToolRegistry:
    runtime = at.AgentRuntime(fs_roots=(workspace,), write_root=workspace)
    return at.agent_registry(runtime)


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Win32 共享模式（探针见 k4d-probe.log）")
def test_an_exclusive_holder_is_reported_as_locked(workspace):
    """真独占句柄：读不出来，且原因就是"被别的程序占用"。"""
    target = workspace / "占用.txt"
    target.write_text("内容\n", encoding="utf-8")
    pair = _handle(target, access=GENERIC_READ | GENERIC_WRITE, share=0)
    try:
        outcome = _registry(workspace).run("fs_read", {"path": str(target)})
    finally:
        _close(pair)
    assert outcome.ok is False
    assert outcome.code == "fs_locked", f"{outcome.code}：{outcome.text[:120]}"
    assert "占用" in outcome.text


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Win32 共享模式（探针见 k4d-probe.log）")
def test_a_plain_reader_never_makes_the_read_fail(workspace):
    """别人只是**在读**：我们的读取照常成功（更不该被说成"被占用"）。"""
    target = workspace / "共享读.txt"
    target.write_text("原件内容\n", encoding="utf-8")
    pair = _handle(target, access=GENERIC_READ,
                   share=FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
    try:
        outcome = _registry(workspace).run("fs_read", {"path": str(target)})
        # 再叠一个只共享读的读者：仍然是"能读"
        second = _handle(target, access=GENERIC_READ, share=FILE_SHARE_READ)
        try:
            again = _registry(workspace).run("fs_read", {"path": str(target)})
        finally:
            _close(second)
    finally:
        _close(pair)
    assert outcome.ok is True, outcome.text
    assert again.ok is True, again.text
    assert "原件内容" in again.text


def test_an_explicit_non_sharing_winerror_is_kept_and_never_probed(monkeypatch):
    """OS 已经说清原因（winerror=5）时按它说，**不再**去探共享条件。"""
    probes: list = []
    monkeypatch.setattr(fsx, "_read_condition",
                        lambda path: probes.append(path) or "blocked")
    exc = PermissionError(13, "拒绝访问")
    exc.winerror = 5
    error = fsx._os_read_error(exc, Path("C:/tmp/x.txt"))
    assert error.code == "fs_permission", error.code
    assert "WinError 5" in str(error)
    assert probes == [], "有明确 winerror 还去探共享条件，会把权限问题说成占用"


def test_a_sharing_violation_winerror_is_locked_without_probing(monkeypatch):
    probes: list = []
    monkeypatch.setattr(fsx, "_read_condition",
                        lambda path: probes.append(path) or "ok")
    exc = PermissionError(13, "占用")
    exc.winerror = 32
    error = fsx._os_read_error(exc, Path("C:/tmp/x.txt"))
    assert error.code == "fs_locked"
    assert probes == []


def test_an_undeterminable_cause_is_reported_as_uncertain(monkeypatch):
    """底层没给原因、探针也探不出来：只能说"权限或占用（分辨不出来）"。"""
    monkeypatch.setattr(fsx, "_read_condition", lambda path: fsx.READ_CONDITION_UNKNOWN)
    error = fsx._os_read_error(PermissionError(13, "Permission denied"), Path("C:/tmp/x.txt"))
    assert error.code == "fs_permission"
    assert "占用" in str(error) and "分辨不出来" in str(error)
    assert "正被别的程序占用（读不出来）" not in str(error), "不确定不许说成确定"


def test_a_probe_that_can_now_read_means_it_was_not_occupancy(monkeypatch):
    monkeypatch.setattr(fsx, "_read_condition", lambda path: "ok")
    error = fsx._os_read_error(PermissionError(13, "Permission denied"), Path("C:/tmp/x.txt"))
    assert error.code == "fs_permission"
    assert "权限" in str(error)
    assert "占用" not in str(error)


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Win32 共享模式（探针见 k4d-probe.log）")
def test_the_read_condition_probe_matches_a_plain_read(workspace):
    """探针本身：普通读者在场时探针必须返回 ``ok``（旧实现会返回 blocked）。"""
    target = workspace / "探针.txt"
    target.write_text("x\n", encoding="utf-8")
    pair = _handle(target, access=GENERIC_READ,
                   share=FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
    try:
        assert fsx._read_condition(target) == "ok"
        exclusive = _handle(target, access=GENERIC_READ | GENERIC_WRITE, share=0) \
            if False else None
        del exclusive
    finally:
        _close(pair)
    pair = _handle(target, access=GENERIC_READ | GENERIC_WRITE, share=0)
    try:
        assert fsx._read_condition(target) == "blocked"
    finally:
        _close(pair)
    assert fsx._read_condition(workspace / "不存在.txt") == "ok"
