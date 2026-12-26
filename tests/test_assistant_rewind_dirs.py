# -*- coding: utf-8 -*-
"""回合回退的**目录那一半**：目录的创建 / 删除 / 移动 / 递归覆盖都进账本。

上一批（[REWIND-WIRING](../docs/PR-REPORT-REWIND-WIRING-2026-10-31.md)）把回合级快照
挂到了 `agent_write` 的五个落盘原语上，但 `fs_directory_ops` 的目录分支走裸
`os.rename`，**一条都不经过那些原语**——于是"模型删掉整个目录"在回合账本里看不见，
`/undo` 撤不回来。这一族盯的就是那句缺口，断言**磁盘上的字节**，不是字段：

1. **红线**：删一个含 3 个文件的目录 → `/undo` 之后目录与 3 个文件都回来（逐字节相等）；
2. **有界**：一个目录可能有几万文件。快照写死文件数 / 单文件 / 总量上限，超限的部分
   **明确报「部分不可恢复」并列出被跳过的部分**——既不静默放弃，也不把磁盘写爆；
3. **不覆盖用户新内容**：恢复时目标已被外部改过 → 拒绝且一个字都不动（逐字节验证）；
4. **只碰这一轮**：别的回合删掉的目录一个字节都不动；
5. **既有单文件 `/undo` 行为不变**（`fs_undo` 与文件级回合恢复都照旧）；
6. 空目录 / 链接 / 只读 / 被占用：每一类都有明确行为 + 用例。

所有用例都走真实磁盘 + 公共 seam（`agent_registry` / `turn_rewind` 的公开 API），
不 mock 文件系统：目录语义的 bug 几乎全在"真的动了一下"的那些边界上。
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from pet.assistant import turn_rewind as rewind_mod
from pet.chat.agent_tools import AgentRuntime, agent_registry
from pet.config import Config

SESSION = "s-dirs"
TURN = "t-dirs-1"
OTHER_TURN = "t-dirs-2"


# ---------------------------------------------------------------- 夹具 / 工具

def _cfg(tmp_path: Path) -> Config:
    return Config(base=tmp_path / "cfg")


@pytest.fixture()
def cfg(tmp_path: Path) -> Config:
    return _cfg(tmp_path)


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _sink(cfg, turn_id=TURN):
    return rewind_mod.TurnRewind(cfg, SESSION, turn_id)


def _registry(cfg, workspace, *, turn_id=TURN):
    """照 `turn.prepare_turn` 的形状装一个运行环境（sink 挂在 runtime 上）。"""
    sink = _sink(cfg, turn_id)
    runtime = AgentRuntime(
        write_root=Path(workspace), fs_roots=(),
        turn_uid=str(turn_id), session_id=SESSION, rewind=sink,
    )
    return agent_registry(runtime), sink


def _run(registry, name, args):
    outcome = registry.run(name, args)
    assert outcome is not None, "run 必须返回 ToolOutcome"
    assert outcome.text or outcome.code, outcome
    return outcome


def _tree(root: Path) -> dict:
    """真实磁盘的目录快照：相对 posix 路径 → 字节（目录记成 ``rel/`` → b""）。

    只用于断言，不参与产品逻辑：红线是"逐字节相等"，不是"文件数对得上"。
    """
    out: dict = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            out[rel + "/"] = b""
        else:
            out[rel] = path.read_bytes()
    return out


def _make_dir_link(link: Path, target: Path) -> None:
    """优先 symlink；Windows 无权限时退回 junction（`mklink /J` 不需要管理员）。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        pytest.skip("当前环境不允许创建目录链接")
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True)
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


def _material(folder: Path) -> Path:
    """一个"有内容"的目录：3 个文件（含子目录、空目录、CRLF、中文、二进制）。"""
    (folder / "子目录").mkdir(parents=True, exist_ok=True)
    (folder / "空的").mkdir(parents=True, exist_ok=True)
    (folder / "笔记.txt").write_bytes("第一行\r\n第二行\n".encode("utf-8"))
    (folder / "子目录" / "数据.bin").write_bytes(bytes(range(256)) * 4)
    (folder / "子目录" / "说明.md").write_bytes(b"# hello\n")
    return folder


def _codes(report) -> list:
    return [item.code for item in report.results]


def _reasons(report) -> str:
    return "\n".join(item.reason for item in report.results)


def _entry(sink, folder: Path):
    return {item.path: item for item in sink.changes()}[str(folder.resolve())]


# ---------------------------------------------------------------- 1. 红线：删目录 → 撤回
def test_a_deleted_directory_comes_back_byte_for_byte(cfg, workspace):
    """红线：删一个含 3 个文件的目录 → `/undo` 之后目录与 3 个文件都回来。"""
    folder = _material(workspace / "素材")
    before = _tree(folder)
    mtimes = {path.relative_to(folder).as_posix(): path.stat().st_mtime_ns
              for path in folder.rglob("*") if path.is_file()}
    registry, sink = _registry(cfg, workspace)

    deleted = _run(registry, "fs_delete", {"path": "素材"})
    assert deleted.ok, deleted.text
    assert not folder.exists(), "前置条件：目录真的被搬走了"

    entry = _entry(sink, folder)
    assert entry.kind == rewind_mod.KIND_DELETE
    assert entry.before == rewind_mod.STATE_DIR
    assert entry.restorable is True, entry.reason

    report = sink.restore()
    assert report.ok, (report.code, report.reason,
                       [(item.path, item.status, item.reason)
                        for item in report.results])
    assert report.restored >= 3
    assert folder.is_dir(), "目录本身必须回来"
    assert _tree(folder) == before, "逐字节相等（含空目录与子目录结构）"
    for rel, mtime_ns in mtimes.items():
        assert (folder / rel).stat().st_mtime_ns == mtime_ns, f"{rel} 的修改时间没还原"

    again = sink.restore()
    assert again.ok and again.restored == 0
    assert _tree(folder) == before, "再撤一次不许把内容改坏（幂等）"


# ---------------------------------------------------------------- 2. 有界：超限说清哪一块没救
def test_a_directory_over_the_file_cap_reports_partial_unrecoverable(cfg, workspace):
    """红线：目录内文件数超过上限 → 恢复时明确报「部分不可恢复」并列出被跳过的部分。"""
    limit = int(rewind_mod.MAX_DIR_FILES)
    folder = workspace / "大目录"
    folder.mkdir()
    for index in range(limit + 40):
        (folder / f"f{index:04d}.txt").write_text(f"内容 {index}\n", encoding="utf-8")
    registry, sink = _registry(cfg, workspace)

    assert _run(registry, "fs_delete", {"path": "大目录"}).ok
    turn_path = Path(str(rewind_mod.turn_dir(cfg, SESSION, TURN)))
    blobs = sorted((turn_path / rewind_mod.PRE_DIR_NAME).glob("*.bin"))
    assert len(blobs) == limit, "磁盘上只允许落上限那么多份副本"

    report = sink.restore()

    assert report.ok is False, "有内容没救回来，不许报全成功"
    assert "部分不可恢复" in _reasons(report), _reasons(report)
    assert rewind_mod.CODE_DIR_TRUNCATED in _codes(report)
    # 被跳过的部分**点得出名字**：第一个超过上限的那一项（扫描按名字排序，确定）
    skipped = str(folder.resolve() / f"f{limit:04d}.txt")
    listed = {item.path for item in report.results if item.status == rewind_mod.STATUS_REFUSED}
    assert skipped in listed, sorted(listed)[:3]
    # 上限以内的那些真的回来了
    assert (folder / "f0000.txt").read_text(encoding="utf-8") == "内容 0\n"
    assert report.restored == limit
    assert not (folder / f"f{limit:04d}.txt").exists(), "没进快照的那份不会被凭空造出来"


# ---------------------------------------------------------------- 3. 移动目录 → 回原位
def test_a_moved_directory_returns_to_its_original_place(cfg, workspace):
    """红线：目录被搬走（父目录也一起没了）→ `/undo` 之后回到原位置。"""
    source = _material(workspace / "甲" / "文件")
    before = _tree(source)
    target = workspace / "文件"
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [source, target])
    os.rename(source, target)
    os.rmdir(workspace / "甲")
    assert target.is_dir() and not source.exists()
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)

    report = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert report.ok, (report.code, report.reason,
                       [(item.path, item.status, item.reason)
                        for item in report.results])
    assert source.is_dir(), "回到原位置（父目录 甲 也一并重建）"
    assert _tree(source) == before
    assert not target.exists(), "新位置那份被撤掉"


# ---------------------------------------------------------------- 4. 外部改动 → 拒绝
def test_restore_refuses_when_the_directory_was_reused_after_the_turn(cfg, workspace):
    """红线：恢复时目标已存在且被外部改过 → 拒绝且不动它。"""
    folder = _material(workspace / "稿件")
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_delete", {"path": "稿件"}).ok

    # 用户自己又建了同名目录，并写进了自己的东西
    folder.mkdir(parents=True)
    mine = folder / "用户新建.txt"
    payload = "这是用户自己写的内容\n".encode("utf-8")
    mine.write_bytes(payload)

    report = sink.restore()
    assert report.ok is False
    assert rewind_mod.CODE_TARGET_CHANGED in _codes(report)
    assert mine.read_bytes() == payload
    assert sorted(path.name for path in folder.iterdir()) == ["用户新建.txt"], (
        "用户的内容一个字都不许被覆盖，也不许被塞进别的东西")


def test_restore_refuses_when_a_created_directory_gained_new_files(cfg, workspace):
    """创建后又被外部加过文件 → 撤回"创建"会把用户的新文件一起删掉，所以拒绝。"""
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_mkdir", {"path": "输出"}).ok
    sink.settle(None, close=True)
    mine = workspace / "输出" / "用户后来放的.txt"
    mine.write_text("别删我\n", encoding="utf-8")

    report = sink.restore()
    assert report.ok is False
    assert rewind_mod.CODE_TARGET_CHANGED in _codes(report)
    assert mine.read_text(encoding="utf-8") == "别删我\n"


def test_a_directory_created_then_filled_in_the_same_turn_is_fully_removed(cfg, workspace):
    """同一回合里"先建目录、再往里写"：收口之后撤回要把整条新建链撤干净。

    这条锁的是**收口重记目录改后状态**（目录是可变的容器：建目录那一刻记的 post
    在回合结束前就过时了，不重记的话撤回会把本回合自己写的东西当成"被别人改过"）。
    """
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_mkdir", {"path": "产物/中间"}).ok
    assert _run(registry, "fs_write",
                {"path": "产物/中间/结果.txt", "content": "结果\n"}).ok
    sink.settle(None, close=True)

    report = sink.restore()
    assert report.ok, (report.code, report.reason,
                       [(item.path, item.status, item.reason)
                        for item in report.results])
    assert not (workspace / "产物").exists()


# ---------------------------------------------------------------- 5. 只碰这一轮
def test_restore_of_one_turn_never_touches_another_turns_directory(cfg, workspace):
    """红线：非本轮改动的目录不受影响。"""
    first = _material(workspace / "第一轮")
    first_before = _tree(first)
    second = _material(workspace / "第二轮")
    second_before = _tree(second)

    old_registry, old_sink = _registry(cfg, workspace, turn_id=OTHER_TURN)
    assert _run(old_registry, "fs_delete", {"path": "第二轮"}).ok
    old_sink.settle(None, close=True)

    registry, sink = _registry(cfg, workspace, turn_id=TURN)
    assert _run(registry, "fs_delete", {"path": "第一轮"}).ok
    sink.settle(None, close=True)

    assert sink.restore().ok
    assert _tree(first) == first_before
    assert not second.exists(), "别的回合删掉的目录不该被这一轮撤销顺手救回来"
    assert old_sink.restore().ok
    assert _tree(second) == second_before


# ---------------------------------------------------------------- 6. 既有单文件行为不变
def test_the_single_file_rewind_still_behaves_the_same(cfg, workspace):
    """红线：既有的单文件 `/undo`（回合级恢复 + `fs_undo`）行为一个字都没变。"""
    path = workspace / "配置.txt"
    path.write_text("改前的配置\n", encoding="utf-8")
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_write", {"path": "配置.txt", "content": "改后的配置\n"}).ok
    sink.settle(None, close=True)

    assert sink.restore().ok
    assert path.read_text(encoding="utf-8") == "改前的配置\n"
    assert sink.restore().ok
    assert path.read_text(encoding="utf-8") == "改前的配置\n"

    # 单文件 `fs_undo`（备份链）也不受影响
    assert _run(registry, "fs_write", {"path": "配置.txt", "content": "第三版\n"}).ok
    assert _run(registry, "fs_undo", {"path": "配置.txt"}).ok
    assert path.read_text(encoding="utf-8") == "改前的配置\n"


# ---------------------------------------------------------------- 7. 空目录
def test_an_empty_directory_round_trips(cfg, workspace):
    """空目录：没有文件可抄，但"目录本身"必须回来（不是报不可恢复）。"""
    folder = workspace / "空目录"
    folder.mkdir()
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_delete", {"path": "空目录"}).ok

    entry = _entry(sink, folder)
    assert entry.restorable is True, entry.reason

    report = sink.restore()
    assert report.ok and report.restored >= 1
    assert folder.is_dir() and list(folder.iterdir()) == []


def test_a_created_empty_directory_is_removed_by_undo(cfg, workspace):
    """创建空目录（含多级）→ `/undo` 把整条新建链撤掉，既有兄弟目录不动。"""
    (workspace / "既有").mkdir()
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_mkdir", {"path": "新建/两层/三层"}).ok
    sink.settle(None, close=True)

    report = sink.restore()
    assert report.ok, (report.code, report.reason,
                       [(item.path, item.status, item.reason)
                        for item in report.results])
    assert not (workspace / "新建").exists(), "最外层那一级新建的目录整条撤掉"
    assert (workspace / "既有").is_dir(), "既有目录一个字节都不该动"


# ---------------------------------------------------------------- 8. 链接
def test_a_link_inside_the_directory_is_not_followed_and_is_reported(
        cfg, workspace, tmp_path):
    """符号链接 / 目录联接：不跟随、不抄外部内容，恢复时明确报「这一项没救回来」。"""
    outside = tmp_path / "外部"
    outside.mkdir()
    secret = outside / "秘密.txt"
    secret.write_bytes(b"external-secret\n")

    folder = workspace / "带链接"
    folder.mkdir()
    (folder / "普通.txt").write_bytes(b"ordinary\n")
    link = folder / "链接"
    _make_dir_link(link, outside)
    try:
        registry, sink = _registry(cfg, workspace)
        assert _run(registry, "fs_delete", {"path": "带链接"}).ok
        report = sink.restore()
    finally:
        if link.exists() or link.is_symlink():
            _remove_dir_link(link)

    assert report.ok is False, "链接那一项没有救回来，不许报全成功"
    assert rewind_mod.CODE_DIR_LINK_SKIPPED in _codes(report)
    assert "部分不可恢复" in _reasons(report)
    refused = {item.path for item in report.results
               if item.status == rewind_mod.STATUS_REFUSED}
    assert str(folder.resolve() / "链接") in refused, refused
    assert (folder / "普通.txt").read_bytes() == b"ordinary\n"
    assert not (folder / "链接").exists(), "恢复不造链接（也不跟随它抄外面那份）"
    assert secret.read_bytes() == b"external-secret\n", "外部那份一个字节都不该被碰"
    assert not (workspace / "秘密.txt").exists(), "链接目标的内容不许被抄进工作区"


# ---------------------------------------------------------------- 9. 只读
@pytest.mark.skipif(sys.platform != "win32", reason="只读属性/占用阻止删除是 Windows 语义")
def test_a_read_only_file_blocks_only_its_own_removal(cfg, workspace):
    """只读：撤"创建"要删掉目录里的东西，只读那一项删不掉 → 如实报失败，不谎报已删。

    只读属性不会随复制传播（``fs_copy`` 写的是字节，不是文件属性），所以这里的场景
    必须是"这一轮自己建出来、之后被设成只读"的那一份——这正是用户中途改权限的样子。
    """
    folder = workspace / "锁定目录"
    locked = folder / "锁定.txt"
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_mkdir", {"path": "锁定目录"}).ok
    assert _run(registry, "fs_write",
                {"path": "锁定目录/锁定.txt", "content": "锁定\n"}).ok
    assert _run(registry, "fs_write",
                {"path": "锁定目录/普通.txt", "content": "普通\n"}).ok
    sink.settle(None, close=True)   # 面板在终态做的收口（此处照做，否则是未收口的回合）
    os.chmod(locked, stat.S_IREAD)
    try:
        report = sink.restore()
        assert report.ok is False
        assert rewind_mod.CODE_DIR_REMOVE_FAILED in _codes(report), _codes(report)
        assert locked.read_bytes() == "锁定\n".encode("utf-8"), (
            "删不掉的那一项还在原处（不许说成已删掉）")
        assert not (folder / "普通.txt").exists(), "能删的那一项照样撤掉"
    finally:
        os.chmod(locked, stat.S_IWRITE)


# ---------------------------------------------------------------- 10. 被占用
@pytest.mark.skipif(sys.platform != "win32", reason="只读属性/占用阻止删除是 Windows 语义")
def test_a_busy_directory_is_not_deleted_and_the_ledger_says_unchanged(cfg, workspace):
    """被占用：目录里有打开的文件句柄（Windows 上 rename 必然失败）→ 删除如实失败，
    账本上这一项**等于没动过**（撤回时不会去删一个还在原处的目录）。"""
    folder = _material(workspace / "占用中")
    before = _tree(folder)
    registry, sink = _registry(cfg, workspace)
    handle = open(folder / "笔记.txt", "r", encoding="utf-8")
    try:
        failed = _run(registry, "fs_delete", {"path": "占用中"})
    finally:
        handle.close()
    assert failed.ok is False, "被占用的目录不许报删除成功"
    assert folder.is_dir() and _tree(folder) == before

    entry = _entry(sink, folder)
    # 改前改后都是"目录"：与既有文件语义同一口径（写失败也是 overwrite，不是 noop）
    assert entry.kind == rewind_mod.KIND_OVERWRITE
    report = sink.restore()
    assert report.ok is True and report.restored == 0
    assert _tree(folder) == before


# ---------------------------------------------------------------- 11. 递归覆盖
def test_recursive_overwrite_returns_the_whole_subtree(cfg, workspace):
    """递归覆盖：一轮里改一个、删一个、加一个 → `/undo` 之后子树整体回到改前。"""
    folder = _material(workspace / "资料")
    before = _tree(folder)
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [folder])
    (folder / "笔记.txt").write_bytes("被改过\n".encode("utf-8"))
    (folder / "子目录" / "说明.md").unlink()
    (folder / "新增.tmp").write_bytes(b"temp\n")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)

    report = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert report.ok, (report.code, report.reason,
                       [(item.path, item.status, item.reason)
                        for item in report.results])
    assert _tree(folder) == before
    assert not (folder / "新增.tmp").exists(), "本轮新建的那份要撤掉"


# ---------------------------------------------------------------- 12. 副本丢了
def test_a_directory_replaced_by_a_file_after_the_turn_is_refused(cfg, workspace):
    """改前是目录、改后被换成同名**文件**：没有"变回目录"的副本语义 → 拒绝且不动它。"""
    folder = _material(workspace / "稿件")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [folder])
    shutil.rmtree(folder)
    folder.write_bytes(b"now-a-file\n")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)

    report = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert report.ok is False
    assert rewind_mod.CODE_TARGET_CHANGED in _codes(report), _codes(report)
    assert folder.read_bytes() == b"now-a-file\n", "别人的文件一个字节都不许动"


def test_a_file_replaced_by_a_directory_after_the_turn_is_refused(cfg, workspace):
    """改前是文件、改后成了同名目录：按文件那条路如实拒绝，绝不删那棵树。"""
    path = workspace / "条目"
    path.write_bytes(b"before\n")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])
    path.unlink()
    path.mkdir()
    (path / "里面有东西.txt").write_bytes(b"keep\n")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)

    report = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert report.ok is False
    assert (path / "里面有东西.txt").read_bytes() == b"keep\n", "目录树一个字都不许删"


def test_a_missing_directory_blob_is_refused_not_a_crash(cfg, workspace):
    """副本文件不在了（被清理/搬走）：如实说"不可恢复"，不崩、也不假装置换过。"""
    folder = _material(workspace / "副本丢了")
    before = _tree(folder)
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [folder])
    (folder / "笔记.txt").write_bytes("改过\n".encode("utf-8"))
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)

    turn_path = Path(str(rewind_mod.turn_dir(cfg, SESSION, TURN)))
    blobs = sorted((turn_path / rewind_mod.PRE_DIR_NAME).glob("*.bin"))
    assert blobs, "前置条件：目录快照真的落了 blob"
    for blob in blobs:
        blob.unlink()

    report = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert report.ok is False
    assert rewind_mod.CODE_BLOB_MISSING in _codes(report), _codes(report)
    assert (folder / "笔记.txt").read_bytes() == "改过\n".encode("utf-8"), (
        "没有副本就不许动盘上那份")
    assert set(_tree(folder)) == set(before)
