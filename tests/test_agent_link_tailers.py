# -*- coding: utf-8 -*-
"""`tailers` / `writer_liveness` / `writer_scope` 拆分（第二批）的守卫。

三件事：

1. **patch 面**：三个新模块分别是「名字被查找的地方」。``_os_kill_signal_0`` /
   ``_win32_kernel32`` 只在 ``writer_liveness`` 的全局名里被查找；``_bridge_writer_alive``
   有**两个**查找点——``tailers``（陈旧文件清理）与包入口 ``pet.agent_link``（仍住在
   ``__init__.py`` 里的 ``DshMonitor`` 活跃写者探活）。patch 打错地方不会报错，只会
   静默不生效，所以这里把「打在哪儿影响哪条路径」逐条钉死。
2. **字段级耦合**：tailer 的文件身份 / 偏移 / 半行 / 游标，以及 DirGlob 的子 tailer
   表 / 扫描状态 / 死亡集合，必须和读它们的方法住在同一个文件里。
3. **行为不变**：字节轮转与截断、半行、写者三态、目录扫描候选保留、写者归属、
   petcmd 排除。
"""

from __future__ import annotations

import ast
import errno
import json
import os
from pathlib import Path

import pytest

import pet.agent_link as agent_link
from pet.agent_link import tailers as tailers_mod
from pet.agent_link import writer_liveness as liveness_mod
from pet.agent_link import writer_scope as scope_mod
from pet.agent_link.tailers import (
    _BRIDGE_NON_EVENT_FILE_PATTERNS,
    ByteOffsetTailer,
    DirGlobTailer,
)

PET_AGENT_LINK = Path(agent_link.__file__).parent


def _raiser(exc: BaseException):
    def _raise(*_a, **_kw):
        raise exc
    return _raise


class _FakeKernel32:
    """只覆盖 `_probe_writer_pid_windows` 的失败分支（OpenProcess 拿不到句柄）。"""

    def __init__(self, last_error: int) -> None:
        self.last_error = last_error
        self.closed: list[int] = []

    def OpenProcess(self, _access, _inherit, _pid):
        return 0

    def GetLastError(self) -> int:
        return self.last_error

    def CloseHandle(self, handle) -> None:      # pragma: no cover - 失败分支不会走到
        self.closed.append(handle)


def _module_source(name: str) -> str:
    return (PET_AGENT_LINK / name).read_text(encoding="utf-8")


def _defines_top_level(source: str, name: str) -> bool:
    return any(
        isinstance(node, ast.FunctionDef) and node.name == name
        for node in ast.parse(source).body
    )


# —— 1. patch 面 ——

def test_the_probe_has_exactly_one_definition_in_the_whole_package():
    """三态判据只有一份实现：别处不许再定义一次（两份必然对"权限拒绝"答得不一样）。"""
    definers = sorted(
        path.name for path in PET_AGENT_LINK.glob("*.py")
        if _defines_top_level(path.read_text(encoding="utf-8"), "_bridge_writer_alive")
    )
    assert definers == ["writer_liveness.py"], f"探活实现散在 {definers}"


def test_three_bindings_point_at_the_one_function():
    """`writer_liveness` 定义、`tailers` 与包入口各持一个绑定，三者是同一对象。"""
    assert liveness_mod._bridge_writer_alive is tailers_mod._bridge_writer_alive
    assert liveness_mod._bridge_writer_alive is agent_link._bridge_writer_alive


def test_the_os_boundaries_are_not_part_of_the_package_surface():
    """两个 OS 边界只属于 `writer_liveness`：包入口不再暴露它们。

    这条是**迁移的痕迹**，不是审美：包入口上若重新出现同名属性，就会有人继续把补丁
    打在旧路径上，而探活内部读的是 `writer_liveness` 的全局名——一次静默失效。
    """
    assert not hasattr(agent_link, "_os_kill_signal_0")
    assert not hasattr(agent_link, "_win32_kernel32")
    assert hasattr(liveness_mod, "_os_kill_signal_0")
    assert hasattr(liveness_mod, "_win32_kernel32")


def test_patching_the_liveness_seam_changes_the_verdict(monkeypatch):
    """POSIX 边界的注入**确实**改变判定：ESRCH→已死、EPERM→判不了、不抛→活着。"""
    monkeypatch.setattr(liveness_mod, "_os_kill_signal_0",
                        _raiser(ProcessLookupError(errno.ESRCH, "No such process")))
    assert liveness_mod._probe_writer_pid_posix(4242) is False

    monkeypatch.setattr(liveness_mod, "_os_kill_signal_0",
                        _raiser(PermissionError(errno.EPERM, "Operation not permitted")))
    assert liveness_mod._probe_writer_pid_posix(4242) is None

    monkeypatch.setattr(liveness_mod, "_os_kill_signal_0", lambda pid: None)
    assert liveness_mod._probe_writer_pid_posix(4242) is True


def test_patching_the_windows_seam_changes_the_verdict(monkeypatch):
    """Windows 边界同理：err87（没有这个 pid）→ 已死，err5（拒绝访问）→ 判不了。"""
    monkeypatch.setattr(liveness_mod, "_win32_kernel32",
                        lambda: _FakeKernel32(last_error=87))
    assert liveness_mod._probe_writer_pid_windows(4242) is False

    monkeypatch.setattr(liveness_mod, "_win32_kernel32",
                        lambda: _FakeKernel32(last_error=5))
    assert liveness_mod._probe_writer_pid_windows(4242) is None


def test_patching_the_tailer_binding_flips_the_cleanup_decision(tmp_path, monkeypatch):
    """同一个现场、两个相反的注入 → 清理结论相反：证明 tailer 读的就是这个绑定。"""
    old = 1_700_000_000.0                       # 超龄（远早于 24h 线）
    dead_pid = 4294967288                       # 超出任何平台的 pid 上限

    def _scene() -> Path:
        path = tmp_path / f"dsh-{dead_pid}.jsonl"
        path.write_text("{}\n", encoding="utf-8")
        os.utime(path, (old, old))
        return path

    path = _scene()
    monkeypatch.setattr(tailers_mod, "_bridge_writer_alive", lambda pid: None)
    DirGlobTailer(tmp_path, scan_interval=0.0).read_new_lines()
    assert path.exists(), "判不了存活时必须保守保留"

    os.utime(path, (old, old))
    monkeypatch.setattr(tailers_mod, "_bridge_writer_alive", lambda pid: False)
    tailer = DirGlobTailer(tmp_path, scan_interval=0.0)
    tailer.read_new_lines()
    assert not path.exists(), "明确已死 + 超龄：必须清理"
    assert str(path) in tailer.take_confirmed_dead()


def test_patching_the_package_binding_does_not_reach_the_tailer(tmp_path, monkeypatch):
    """两个查找点互不代偿：包入口上的补丁**不会**改变 tailer 的清理结论。

    这正是本批最容易踩的坑（patch 打不中、测试还绿）。这里把「打不中」本身钉住：
    想控制清理就得 patch `tailers`，想控制监视器探活才 patch 包入口。
    """
    old = 1_700_000_000.0
    dead_path = tmp_path / "dsh-4294967288.jsonl"
    dead_path.write_text("{}\n", encoding="utf-8")
    os.utime(dead_path, (old, old))

    monkeypatch.setattr(agent_link, "_bridge_writer_alive", lambda pid: None)  # 只影响监视器
    DirGlobTailer(tmp_path, scan_interval=0.0).read_new_lines()
    assert not dead_path.exists(), "包入口的补丁不该被 tailer 看见（看见了说明查找点漂了）"


def test_the_monitor_still_looks_the_probe_up_in_the_package_module():
    """监视器读的是**模块全局名**；这就是包入口那份绑定仍然是有效 patch 面的原因。

    如果哪天它改成 `writer_liveness._bridge_writer_alive(...)`，`agent_link` 上的补丁
    就会静默失效——这条会先红。
    """
    tree = ast.parse(_module_source("__init__.py"))
    target = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_maybe_probe_dead_writers"
    )
    bare = [
        node for node in ast.walk(target)
        if isinstance(node, ast.Name) and node.id == "_bridge_writer_alive"
        and isinstance(node.ctx, ast.Load)
    ]
    assert bare, "监视器不再用裸全局名调用探活：包入口的 patch 面已失效"


# —— 2. 字段级耦合 ——

def test_the_tailer_fields_travel_with_the_methods_that_read_them(tmp_path):
    """读游标所需的字段必须在 tailer 自己的 `__init__` 里；一个都不许留在别处。"""
    single = ByteOffsetTailer(tmp_path / "x.jsonl")
    for field in ("offset", "_partial", "_file_id", "_initial_backfill_done",
                  "_discard_until_newline", "max_chunk_bytes"):
        assert field in vars(single), f"ByteOffsetTailer 缺字段 {field}"

    many = DirGlobTailer(tmp_path, scan_interval=0.0)
    for field in ("_tailers", "_last_scan", "_last_directory_mtime_ns",
                  "_confirmed_dead", "_pinned", "exclude_patterns"):
        assert field in vars(many), f"DirGlobTailer 缺字段 {field}"

    # 反向：这些字段不许在包入口的其它类上再出现一份（`_initial_backfill_done` 除外，
    # 它是 DirGlob 对子 tailer 的读写代理）。
    for name in ("ByteOffsetTailer", "DirGlobTailer"):
        assert getattr(agent_link, name) is getattr(tailers_mod, name)


def test_writer_scope_and_tailers_share_no_state():
    """归属层是纯函数：不持有 tailer 的任何字段，也不 import tailers。"""
    tree = ast.parse(_module_source("writer_scope.py"))
    imported = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    assert not [n for n in imported if isinstance(n, ast.ImportFrom) and n.level], \
        "writer_scope 不该相对 import 任何包内模块"
    assert not hasattr(scope_mod, "_tailers")


# —— 3. 行为不变 ——

def test_byte_offset_tailer_reads_only_new_bytes(tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_text("one\ntwo\n", encoding="utf-8")
    tailer = ByteOffsetTailer(path)
    assert tailer.read_new_lines() == []          # 首次 backfill：跳过历史

    with path.open("a", encoding="utf-8") as handle:
        handle.write("three\n")
    assert tailer.read_new_lines() == ["three"]
    assert tailer.read_new_lines() == []          # 不重放


def test_byte_offset_tailer_survives_truncation_and_rotation(tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_text("alpha\nbravo\n", encoding="utf-8")
    tailer = ByteOffsetTailer(path)
    tailer.read_new_lines()

    # 截断：大小 < offset → 回到头部重读
    path.write_text("c\n", encoding="utf-8")
    assert tailer.read_new_lines() == ["c"]

    # 轮转：同路径换成新文件（文件身份变），即便变得更长也必须从头读
    replacement = tmp_path / "new.jsonl"
    replacement.write_text("delta\necho\nfoxtrot\n", encoding="utf-8")
    os.replace(replacement, path)
    assert tailer.read_new_lines() == ["delta", "echo", "foxtrot"]


def test_byte_offset_tailer_never_parses_a_half_line(tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_text("seed\n", encoding="utf-8")
    tailer = ByteOffsetTailer(path)
    tailer.read_new_lines()

    path.write_text("seed\npart", encoding="utf-8")
    assert tailer.read_new_lines() == [], "没有换行 = 没有完整行"
    path.write_text("seed\npartial\n", encoding="utf-8")
    assert tailer.read_new_lines() == ["partial"]


def test_the_read_cursor_carries_the_file_identity(tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_bytes(b"seed\n")          # 字节写：文本模式会按平台翻译换行，偏移就不确定了
    tailer = ByteOffsetTailer(path)
    tailer.read_new_lines()
    path.write_bytes(b"seed\nline\n")

    [(line, cursor)] = tailer.read_new_lines_with_cursors()
    assert line == "line"
    cursor_path, file_id, line_offset = cursor
    assert cursor_path == str(path)
    assert file_id == tailer._file_id, "游标里的文件身份必须就是 tailer 记下的那个"
    assert line_offset == len(b"seed\n"), "行首字节偏移要准（多字节字符下也算字节）"


def test_writer_alive_keeps_three_states_through_the_public_entry(monkeypatch):
    """经包入口的那份绑定看到的仍是三态（不是被压成 bool）。"""
    assert agent_link._bridge_writer_alive(0) is None, "无意义 pid 判不了，不当死"

    # 两个边界都注上：真分派走哪个平台分支，那个分支都已按目标注入
    monkeypatch.setattr(liveness_mod, "_os_kill_signal_0",
                        _raiser(PermissionError(errno.EPERM, "Operation not permitted")))
    monkeypatch.setattr(liveness_mod, "_win32_kernel32",
                        lambda: _FakeKernel32(last_error=5))
    assert agent_link._bridge_writer_alive(4242) is None, "权限拒绝必须判不了"

    monkeypatch.setattr(liveness_mod, "_os_kill_signal_0",
                        _raiser(ProcessLookupError(errno.ESRCH, "No such process")))
    monkeypatch.setattr(liveness_mod, "_win32_kernel32",
                        lambda: _FakeKernel32(last_error=87))
    assert agent_link._bridge_writer_alive(4242) is False, "没有这个 pid 才是确定已死"


def test_directory_scan_keeps_pinned_and_recent_candidates(tmp_path):
    """候选集按 mtime 取前 N，但**本代次写出过新行**的文件被钉住、不许被挤掉。"""
    paths = []
    for index in range(4):
        # 名字不带 pid 线索（`^dsh-(\d+)\.jsonl$` 匹配不上）：本用例只量候选集，
        # 不让"陈旧死写者清理"把夹具删掉。
        path = tmp_path / f"dsh-file{index}.jsonl"
        path.write_text("{}\n", encoding="utf-8")
        stamp = 1_700_000_000 + index          # index 越大越新
        os.utime(path, (stamp, stamp))
        paths.append(path)

    tailer = DirGlobTailer(tmp_path, scan_interval=0.0, max_files=2)
    chosen = {p.name for p in tailer._scan_candidates()}
    assert chosen == {"dsh-file3.jsonl", "dsh-file2.jsonl"}, "mtime 倒序取前 2"

    tailer._note_written(str(paths[0]))        # 最旧的那个本代次真写过
    chosen = {p.name for p in tailer._scan_candidates()}
    assert "dsh-file0.jsonl" in chosen, "钉住的文件必须留在候选集里（它可能正在等审批）"


def test_directory_scan_excludes_petcmd_files(tmp_path):
    """`dsh-petcmd-*.jsonl` 是明文命令文件，名字匹配 `dsh*.jsonl` 但不是事件源。"""
    (tmp_path / "dsh-1.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "dsh-petcmd-1.jsonl").write_text("{}\n", encoding="utf-8")

    tailer = DirGlobTailer(tmp_path, scan_interval=0.0,
                          exclude_patterns=_BRIDGE_NON_EVENT_FILE_PATTERNS)
    chosen = {path.name for path in tailer._scan_candidates()}
    assert chosen == {"dsh-1.jsonl"}

    # 排除只按名字：不传 exclude 时行为与历史一致（照旧会读它）
    plain = DirGlobTailer(tmp_path, scan_interval=0.0)
    assert {p.name for p in plain._scan_candidates()} == {"dsh-1.jsonl", "dsh-petcmd-1.jsonl"}


def test_record_owner_prefers_the_boot_uuid_then_the_cursor_identity():
    cursor = ("p/dsh-101.jsonl", (11, 22), 0)
    assert scope_mod.record_owner({"inst": "boot-1"}, cursor) == "inst:boot-1"
    assert scope_mod.record_owner({}, cursor) == "file:p/dsh-101.jsonl:(11, 22)"
    assert scope_mod.record_owner({}, ("p/dsh-101.jsonl", (33, 44), 0)) != \
        scope_mod.record_owner({}, cursor), "同路径新文件身份 = 新写者"
    assert scope_mod.record_owner({}, None) is None, "推不出归属时不许退化成 pid 猜测"
    assert scope_mod.record_owner({"inst": "  "}, None) is None, "空信封不算归属"


def test_evicting_owner_files_never_drops_a_busy_writer():
    from collections import OrderedDict

    owner_files: OrderedDict[str, str] = OrderedDict(
        [("inst:busy", "p1"), ("inst:quiet-1", "p2"), ("inst:quiet-2", "p3")]
    )
    evicted = scope_mod._evict_inactive_owner_files(owner_files, {"inst:busy"}, max_entries=1)
    assert "inst:busy" in owner_files, "忙写者的映射是它探活的唯一线索，不许淘汰"
    assert set(evicted) == {"inst:quiet-1", "inst:quiet-2"}, f"只淘汰非活跃：{evicted}"
    assert list(owner_files) == ["inst:busy"]

    untouched: OrderedDict[str, str] = OrderedDict([("inst:a", "p1")])
    assert scope_mod._evict_inactive_owner_files(untouched, set(), max_entries=8) == []
    assert scope_mod._evict_inactive_owner_files(
        OrderedDict([("inst:a", "p1"), ("inst:b", "p2")]), {"inst:a", "inst:b"}, max_entries=1
    ) == [], "全部活跃时宁可超容量，也不丢活写者的探活线索"
