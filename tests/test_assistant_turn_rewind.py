# -*- coding: utf-8 -*-
"""回合级 rewind（对话级回退）：一个回合内被改动的文件，改前留一份可恢复的副本。

这一族盯的是**能不能把这一轮撤回去**，不是"字段存在"：

- 一轮里新增 / 覆盖 / 删除各一个文件，`restore_turn` 之后三者都回到改前状态；
- 幂等：恢复完再恢复一次不会报错，也不会把内容改坏；
- 有界：超出上限时**最旧优先**淘汰，被淘汰的文件在 `list_changes` 里明确「不可恢复」，
  不是抛异常；整轮被淘汰时同样给出明确原因；
- **不覆盖用户的新内容**：文件在这一轮之后被外部改过 → 明确拒绝并说明原因；
- 删除的文件能恢复（含父目录被删、父路径被换成普通文件这类真实故障）；
- 落盘而不是常驻内存：1000 个小改动的快照不许把文件内容留在内存里（tracemalloc 对照）；
- 与既有 journal 的关系：快照是 journal 的**旁路**，旧 journal 数据照旧可读，
  journal 文件的字节不被这一层改动。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pet.assistant import turn_journal as journal_mod
from pet.assistant import turn_rewind as rewind_mod
from pet.config import Config

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION = "s-rewind"
TURN = "t-rewind-1"


def _cfg(tmp_path: Path, *, instance_id: str = "") -> Config:
    return Config(base=tmp_path, instance_id=instance_id)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _changes(cfg, turn_id=TURN, session_id=SESSION) -> dict:
    return {item.path: item for item in
            rewind_mod.list_changes(cfg, session_id, turn_id)}


def _one(cfg, path, turn_id=TURN, session_id=SESSION):
    report = rewind_mod.restore_file(cfg, session_id, turn_id, path)
    assert len(report.results) == 1
    return report, report.results[0]


# ---------------------------------------------------------------- 1. 三个文件一轮回退
def test_restore_turn_puts_create_overwrite_and_delete_back(tmp_path):
    cfg = _cfg(tmp_path)
    created = tmp_path / "work" / "新增.txt"
    overwritten = _write(tmp_path / "work" / "覆盖.txt", "改前的原文")
    deleted = _write(tmp_path / "work" / "删除.txt", "会被删掉的内容")

    # 改前：一个回合准备动这三个文件（此刻盘上是"改前"状态）
    report = rewind_mod.snapshot_turn(
        cfg, SESSION, TURN, [created, overwritten, deleted])
    assert report.ok, report.reason

    # 这一轮里工具真的动了它们：新增 / 覆盖 / 删除
    _write(created, "新增的内容")
    _write(overwritten, "改后的新内容")
    deleted.unlink()
    settle = rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)
    assert settle.ok, settle.reason

    changes = _changes(cfg)
    assert set(changes) == {str(created.resolve()), str(overwritten.resolve()),
                            str(deleted.resolve())}
    assert changes[str(created.resolve())].kind == "create"
    assert changes[str(overwritten.resolve())].kind == "overwrite"
    assert changes[str(deleted.resolve())].kind == "delete"
    assert all(item.restorable for item in changes.values()), changes

    restored = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert restored.ok, restored.results
    assert restored.restored == 3
    # 三者都回到改前状态
    assert not created.exists(), "这一轮新建的文件该被撤掉"
    assert _read(overwritten) == "改前的原文"
    assert _read(deleted) == "会被删掉的内容"


# ---------------------------------------------------------------- 2. 幂等 / 可重复
def test_restore_turn_is_idempotent_and_repeatable(tmp_path):
    cfg = _cfg(tmp_path)
    created = tmp_path / "a.txt"
    overwritten = _write(tmp_path / "b.txt", "原文")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [created, overwritten])
    _write(created, "新的")
    _write(overwritten, "新文")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)

    first = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert first.ok and first.restored == 2
    second = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert second.ok, second.results
    assert second.already == 2 and second.restored == 0
    third = rewind_mod.restore_file(cfg, SESSION, TURN, overwritten)
    assert third.ok and third.results[0].status == "already"
    assert _read(overwritten) == "原文"


# ---------------------------------------------------------------- 3. 有界 + 最旧优先淘汰
def test_eviction_drops_the_oldest_payload_and_says_unrecoverable(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    # 上限刚好只够淘汰**一轮**：这样"淘汰哪一轮"才能区分顺序（否则上限逼着全丢，
    # 谁先谁后看不出差别——这类测试最容易自欺）。
    monkeypatch.setattr(rewind_mod, "MAX_TOTAL_BYTES", 6000)

    oldest = _write(tmp_path / "old.txt", "a" * 1024)
    rewind_mod.snapshot_turn(cfg, SESSION, "t-0", [oldest])
    _write(oldest, "a" * 1024 + "改后")                            # 这一轮真的改了它
    rewind_mod.settle_turn(cfg, SESSION, "t-0", close=True)      # 1024
    middle = _write(tmp_path / "mid.txt", "b" * 1024)
    rewind_mod.snapshot_turn(cfg, SESSION, "t-1", [middle])
    rewind_mod.settle_turn(cfg, SESSION, "t-1", close=True)      # 2048
    newest = _write(tmp_path / "new.txt", "c" * 4096)
    rewind_mod.snapshot_turn(cfg, SESSION, "t-2", [newest])
    rewind_mod.settle_turn(cfg, SESSION, "t-2", close=True)      # 6144 > 6000 → 丢最旧

    item = _changes(cfg, "t-0")[str(oldest.resolve())]
    assert item.restorable is False
    assert item.code == "rewind_evicted"
    assert "淘汰" in item.reason
    # 最旧的被丢，**中间那一轮不受影响**（这就是"最旧优先"的可观测差别）
    assert _changes(cfg, "t-1")[str(middle.resolve())].restorable is True
    assert _changes(cfg, "t-2")[str(newest.resolve())].restorable is True

    report = rewind_mod.restore_turn(cfg, SESSION, "t-0")
    assert report.ok is False
    assert {entry.code for entry in report.results} == {"rewind_evicted"}
    assert not any(entry.status == "restored" for entry in report.results)
    # 没有崩溃，也没有把文件动成半截
    assert _read(oldest) == "a" * 1024 + "改后"


def test_whole_turn_eviction_still_answers_without_raising(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(rewind_mod, "MAX_TURNS", 2)
    for index in range(4):
        turn_id = f"t-{index}"
        path = _write(tmp_path / f"g{index}.txt", "y" * 64)
        rewind_mod.snapshot_turn(cfg, SESSION, turn_id, [path])
        rewind_mod.settle_turn(cfg, SESSION, turn_id, close=True)

    listed = rewind_mod.list_changes(cfg, SESSION, "t-0")
    assert listed, "整轮被淘汰时 list_changes 也必须给出明确结论"
    assert listed[0].code == "rewind_evicted"
    assert listed[0].restorable is False
    report = rewind_mod.restore_turn(cfg, SESSION, "t-0")
    assert report.ok is False and report.code == "rewind_evicted"
    assert report.reason
    # 还在保留窗口里的那一轮不受影响
    assert rewind_mod.list_changes(cfg, SESSION, "t-3")[0].restorable


def test_shipped_caps_are_the_documented_hard_limits():
    assert rewind_mod.MAX_FILE_BYTES == 8 * 1024 * 1024
    assert rewind_mod.MAX_TURN_BYTES == 24 * 1024 * 1024
    assert rewind_mod.MAX_TOTAL_BYTES == 96 * 1024 * 1024
    assert rewind_mod.MAX_TURNS == 12
    assert rewind_mod.MAX_CHANGES_PER_TURN == 1024


# ---------------------------------------------------------------- 4. 外部改动一律拒绝
def test_restore_refuses_when_the_file_changed_after_the_turn(tmp_path):
    cfg = _cfg(tmp_path)
    path = _write(tmp_path / "note.txt", "这一轮之前")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])
    _write(path, "这一轮写的")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)
    # 回合结束之后用户自己又改了
    _write(path, "用户后来手改的内容")

    report, entry = _one(cfg, path)
    assert report.ok is False
    assert entry.status == "refused" and entry.code == "rewind_target_changed"
    assert "改过" in entry.reason
    assert _read(path) == "用户后来手改的内容", "绝不许覆盖用户的新内容"


def test_created_file_kept_when_user_edited_it_after_the_turn(tmp_path):
    cfg = _cfg(tmp_path)
    path = tmp_path / "made.txt"
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])
    _write(path, "助手生成")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)
    _write(path, "用户补的内容")

    report, entry = _one(cfg, path)
    assert report.ok is False and entry.code == "rewind_target_changed"
    assert _read(path) == "用户补的内容"


def test_unsettled_turn_is_refused_instead_of_guessing(tmp_path):
    cfg = _cfg(tmp_path)
    path = _write(tmp_path / "half.txt", "改前")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])
    _write(path, "改后但没有记改后状态")

    report, entry = _one(cfg, path)
    assert report.ok is False
    assert entry.code == "rewind_unverified"
    assert entry.reason
    assert _read(path) == "改后但没有记改后状态"


# ---------------------------------------------------------------- 5. 删除的文件要能回来
def test_deleted_file_comes_back_even_when_its_directory_is_gone(tmp_path):
    cfg = _cfg(tmp_path)
    deep = _write(tmp_path / "proj" / "pkg" / "mod.py", "print('原文')\n")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [deep])
    # 这一轮把整个目录删掉了
    import shutil

    shutil.rmtree(tmp_path / "proj")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)
    assert not deep.exists()

    report = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert report.ok and report.restored == 1
    assert deep.is_file() and _read(deep) == "print('原文')\n"


def test_restore_reports_an_unwritable_target_instead_of_raising(tmp_path):
    cfg = _cfg(tmp_path)
    deep = _write(tmp_path / "proj" / "mod.py", "原文")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [deep])
    import shutil

    shutil.rmtree(tmp_path / "proj")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)
    # 父路径的位置被一个普通文件占住了：建目录必然失败
    _write(tmp_path / "proj", "占位")

    report, entry = _one(cfg, deep)
    assert report.ok is False
    assert entry.status == "failed"
    assert entry.code in ("rewind_dir_unwritable", "rewind_write_failed")
    assert entry.reason
    assert _read(tmp_path / "proj") == "占位", "不许把用户的东西删掉"


# ---------------------------------------------------------------- 6. 落盘 / 有界内存
def test_snapshots_are_on_disk_next_to_the_journal(tmp_path):
    cfg = _cfg(tmp_path)
    path = _write(tmp_path / "x.txt", "内容")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)

    turn_dir = journal_mod.rewind_dir(cfg, SESSION, TURN)
    assert turn_dir is not None and turn_dir.is_dir()
    assert (turn_dir / rewind_mod.TURN_FILE_NAME).is_file()
    blobs = list((turn_dir / rewind_mod.PRE_DIR_NAME).glob("*.bin"))
    assert len(blobs) == 1 and blobs[0].stat().st_size == len("内容".encode())
    # 快照不落在工作区里
    assert not list(tmp_path.rglob(".rewind"))


_MEMORY_PROBE = r'''
import json, sys, tracemalloc
from pathlib import Path
from types import SimpleNamespace
from pet.assistant import turn_rewind as rw

root = Path(sys.argv[1])
cfg = SimpleNamespace(dir=str(root / "config"), instance_id="")
payload = "z" * 16384
paths = []
for index in range(1000):
    path = root / "many" / f"f{index}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    paths.append(str(path))

tracemalloc.start()
base = tracemalloc.get_traced_memory()[0]
rw.snapshot_turn(cfg, "s-mem", "t-mem", paths)
after_capture = tracemalloc.get_traced_memory()[1] - base
rw.settle_turn(cfg, "s-mem", "t-mem", close=True)
after_settle = tracemalloc.get_traced_memory()[1] - base
changes = rw.list_changes(cfg, "s-mem", "t-mem")
peak = tracemalloc.get_traced_memory()[1] - base
retained = tracemalloc.get_traced_memory()[0] - base
tracemalloc.stop()
blobs = list((rw.turn_dir(cfg, "s-mem", "t-mem") / rw.PRE_DIR_NAME).glob("*.bin"))
print(json.dumps({
    "peak": peak, "retained": retained, "after_capture": after_capture,
    "after_settle": after_settle, "count": len(changes),
    "restorable": sum(1 for item in changes if item.restorable),
    "stored": sum(path.stat().st_size for path in blobs),
}))
'''


def test_a_thousand_small_snapshots_do_not_stay_in_memory(tmp_path):
    """1000 个小改动的快照不许把文件内容留在内存里（新进程里量，避免跨用例污染）。

    用**真实子进程**量：`tracemalloc` 的峰值是进程级的，前面用例留下的分配会污染
    同一个进程里的读数（本文件首次实现时实测被抬高到 4.6 MB，而同一段代码在干净
    进程里是 0.7 MB）。子进程只 import 本模块 + 一个 `dir/instance_id` 替身配置。
    """
    script = tmp_path / "memory_probe.py"
    script.write_text(_MEMORY_PROBE, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["QT_QPA_PLATFORM"] = "offscreen"

    completed = subprocess.run(
        [sys.executable, str(script), str(tmp_path)],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=300)
    assert completed.returncode == 0, completed.stderr[-2000:]
    measured = json.loads(completed.stdout.strip().splitlines()[-1])

    total = 1000 * len(("z" * 16384).encode())
    assert measured["count"] == 1000 and measured["restorable"] == 1000
    # 磁盘上确实有这 16 MB
    assert measured["stored"] >= total
    # 内存里没有：捕获 + 收口 + 列出 1000 条改动的峰值远小于原文总量
    # （本机实测 peak≈1.7 MB / retained≈1.6 MB，全是条目元数据，不含任何文件内容）
    assert measured["peak"] < total // 4, measured
    assert measured["retained"] < total // 4, measured


def test_a_too_big_file_is_listed_but_never_copied(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(rewind_mod, "MAX_FILE_BYTES", 128)
    path = _write(tmp_path / "big.bin", "b" * 512)
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])
    _write(path, "c" * 512)
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)

    item = _changes(cfg)[str(path.resolve())]
    assert item.restorable is False
    assert item.code == "rewind_too_large"
    assert item.reason
    turn_dir = journal_mod.rewind_dir(cfg, SESSION, TURN)
    assert not list((turn_dir / rewind_mod.PRE_DIR_NAME).glob("*.bin"))
    report, entry = _one(cfg, path)
    assert report.ok is False and entry.code == "rewind_too_large"


# ---------------------------------------------------------------- 7. 与既有 journal 的关系
def test_old_journal_data_is_still_readable_and_untouched_by_rewind(tmp_path):
    cfg = _cfg(tmp_path)
    # ① 手写一份 v1（旧格式）journal：只有事件，没有 checkpoint
    legacy_turn = "t-legacy"
    legacy_path = journal_mod.journal_path(cfg, SESSION, legacy_turn)
    assert legacy_path is not None
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps({
        "version": 1, "session_id": SESSION, "turn_id": legacy_turn,
        "events": [{"kind": "turn_started"},
                   {"kind": "turn_terminal", "outcome": "completed"}],
        "omitted_events": 0, "write_failures": 0,
    }, ensure_ascii=False), encoding="utf-8")
    legacy_bytes = legacy_path.read_bytes()

    # ② 真实写入器写一份当前格式
    live = journal_mod.TurnJournal(cfg, session_id=SESSION, turn_id=TURN)
    assert live.enabled
    live.note_turn_started(source="test")
    live.note_tool_started("inv-1", "fs_write")
    live.note_tool_result("inv-1", "fs_write", True)
    live.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)
    live.confirm_delivery(journal_mod.OUTCOME_COMPLETED, reply_message_id="m-1")
    live_path = journal_mod.journal_path(cfg, SESSION, TURN)
    live_bytes = live_path.read_bytes()

    # ③ 同一会话里做一轮 rewind（快照 + 恢复）
    path = _write(tmp_path / "doc.txt", "原")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])
    _write(path, "新")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)
    assert rewind_mod.restore_turn(cfg, SESSION, TURN).ok

    # 旧 journal 仍按旧规则读：v1 + terminal = 已交付（不猜成功也不报错）
    legacy = journal_mod.load_turn(cfg, SESSION, legacy_turn)
    assert legacy is not None
    assert legacy.read_state == journal_mod.READ_LEGACY
    assert legacy.delivery_committed is True
    # 两份 journal 的字节一个都没被 rewind 改过
    assert legacy_path.read_bytes() == legacy_bytes
    assert live_path.read_bytes() == live_bytes
    folded = journal_mod.load_turn(cfg, SESSION, TURN)
    assert folded.terminal == journal_mod.OUTCOME_COMPLETED
    assert folded.completed_tools == 1 and folded.open_calls == ()


def test_deleting_a_session_also_drops_its_rewind_store(tmp_path):
    cfg = _cfg(tmp_path)
    journal = journal_mod.TurnJournal(cfg, session_id=SESSION, turn_id=TURN)
    assert journal.enabled
    journal.note_turn_started(source="test")
    path = _write(tmp_path / "d.txt", "内容")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])
    other_turn = "t-other"
    rewind_mod.snapshot_turn(cfg, "s-other", other_turn, [path])

    assert journal_mod.delete_journal(cfg, SESSION) is True
    assert not journal_mod.rewind_dir(cfg, SESSION).exists()
    # 别的会话的 rewind 不受影响
    assert journal_mod.rewind_dir(cfg, "s-other", other_turn).is_dir()


def test_list_changes_on_an_unknown_turn_is_empty_not_an_error(tmp_path):
    cfg = _cfg(tmp_path)
    assert rewind_mod.list_changes(cfg, SESSION, "never-happened") == ()
    report = rewind_mod.restore_turn(cfg, SESSION, "never-happened")
    assert report.ok is False and report.code == "rewind_no_snapshot"
    # 非助手命名空间 / 非法 id：明确拒绝而不是写到别处
    assert rewind_mod.list_changes(
        cfg, SESSION, "../evil", character_id="some-character") == ()
    other = _write(tmp_path / "e.txt", "x")
    refused = rewind_mod.snapshot_turn(
        cfg, SESSION, TURN, [other], character_id="some-character")
    assert refused.ok is False and refused.code == "rewind_disabled"


# ---------------------------------------------------------------- 8. 捕获阶段的失败不许静默
def test_capture_of_a_directory_is_recorded_as_a_restorable_tree(tmp_path):
    """目录不再被记成"不可恢复"：一棵树一个条目，改前副本落在 pre/ 里。

    改写自 `test_capture_of_a_directory_is_recorded_as_unrecoverable`（原文断言
    `rewind_unsupported` + `restorable is False`）。理由：目录现在**有**改前副本了
    （`pet/assistant/rewind_tree.py`），继续断言"不可恢复"等于让一层真实能力保持
    隐身。`rewind_unsupported` 那类语义（非普通文件、没有副本）改由下一个用例
    （链接）继续守着，断言没有放宽。
    """
    cfg = _cfg(tmp_path)
    folder = tmp_path / "dir"
    folder.mkdir()
    _write(folder / "a.txt", "a-改前")
    report = rewind_mod.snapshot_turn(cfg, SESSION, TURN, [folder])
    assert report.ok is True, (report.code, report.reason)
    item = _changes(cfg)[str(folder.resolve())]
    assert item.before == rewind_mod.STATE_DIR
    assert item.bytes_before > 0, "改前副本真的落了字节（不是只有一个条目）"
    # 真的能撤：这一轮里整个目录被搬走 → 撤回之后目录与里面的文件都回来
    moved = tmp_path / "elsewhere"
    os.rename(folder, moved)
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)
    assert _changes(cfg)[str(folder.resolve())].restorable is True
    assert rewind_mod.restore_turn(cfg, SESSION, TURN).ok
    assert _read(folder / "a.txt") == "a-改前"


def test_capture_of_a_special_file_is_recorded_as_unrecoverable(tmp_path):
    """非普通文件（Windows 字符设备 `\\\\.\\NUL` / POSIX `/dev/null`）仍然**没有**副本：
    明确记成不可恢复，不许静默。

    这条接住上一条改写掉的 `rewind_unsupported` 语义：`_file_state` 只认普通文件与
    目录，别的都落 `STATE_UNSUPPORTED`。
    """
    cfg = _cfg(tmp_path)
    device = "\\\\.\\NUL" if os.name == "nt" else "/dev/null"
    report = rewind_mod.snapshot_turn(cfg, SESSION, TURN, [device])
    assert report.ok is False
    assert report.code == "rewind_unsupported"
    item = _changes(cfg)[str(Path(os.path.realpath(device)))]
    assert item.code == "rewind_unsupported" and item.restorable is False
    assert rewind_mod.restore_turn(cfg, SESSION, TURN).ok is False


def test_first_pre_image_wins_within_one_turn(tmp_path):
    cfg = _cfg(tmp_path)
    path = _write(tmp_path / "twice.txt", "真正的改前")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])
    _write(path, "中途")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [path])   # 重复捕获不许覆盖改前那份
    _write(path, "改后")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)
    assert rewind_mod.restore_turn(cfg, SESSION, TURN).ok
    assert _read(path) == "真正的改前"


def test_restore_turn_can_target_a_subset(tmp_path):
    cfg = _cfg(tmp_path)
    one = _write(tmp_path / "one.txt", "one-原")
    two = _write(tmp_path / "two.txt", "two-原")
    rewind_mod.snapshot_turn(cfg, SESSION, TURN, [one, two])
    _write(one, "one-新")
    _write(two, "two-新")
    rewind_mod.settle_turn(cfg, SESSION, TURN, close=True)

    report = rewind_mod.restore_turn(cfg, SESSION, TURN, paths=[one])
    assert report.ok and report.restored == 1
    assert _read(one) == "one-原"
    assert _read(two) == "two-新", "没点名的文件不该被动"


@pytest.mark.parametrize("turn_id", ["../escape", "a/b", "", "x" * 200])
def test_illegal_turn_id_is_refused(tmp_path, turn_id):
    cfg = _cfg(tmp_path)
    assert journal_mod.rewind_dir(cfg, SESSION, turn_id) is None
    assert rewind_mod.list_changes(cfg, SESSION, turn_id) == ()
