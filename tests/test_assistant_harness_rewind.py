# -*- coding: utf-8 -*-
"""默认引擎上的 `/undo`：id 形状 + 改前副本 + "撤回不发模型请求"（H0-W76 缺陷 2）。

真机缺陷（`H0-W75-G5-LEGACY-14` §3.2）：harness 真的写出了 `stub-note.txt`，`/undo` 却
永远回「还没有可以撤回的一轮」。本文件钉住三层事实，每层都能单独红：

1. **id 形状**：本版 id 是 namespaced 形状（`session:6f42…` / `turn:9a1c…-5`）。旧判据
   `^[A-Za-z0-9_-]{1,64}$` 把它们全判死 ⇒ `rewind_dir()` 返回 None ⇒ `TurnRewind` 的
   `enabled` 恒为 False。现在校验用**显式白名单**（不含斜杠/反斜杠/空白），落盘用一次
   可逆映射（冒号在 Windows 文件名里非法），并且**旧的 hex id 目录名逐字节不变**。
2. **真的有副本**：默认引擎的写发生在 Rust 进程里，产品这边一次都不拍。`HarnessRewind`
   从 harness 已经发出来的工具行里认出"要动盘的那几次"，趁副作用之前拍改前副本。
3. **撤回不发模型请求**：撤回只读写磁盘，结构上够不着任何 client / provider。

第 2、3 条用真的 `turn_rewind` 内核跑一遍（写 → 撤 → 文件回到从前），不是只断言函数
被调用过。
"""

from __future__ import annotations

from pathlib import Path

from pet.assistant import harness_rewind as rewind_lane
from pet.assistant import turn_journal as journal_mod
from pet.assistant import turn_rewind as rewind_mod
from pet.config import Config

#: 本机真机观测到的形状（`H0-W75-G5-LEGACY-14` §3.2 的 store 里就是这两种）。
HARNESS_SESSION = "session:624262977b9bcb4688aa01be"
HARNESS_TURN = "turn:60ba6db2a1f14b0e9c3d5a7b-5"
#: 旧引擎（产品自己生成）的形状，升级不许让历史快照失效。
LEGACY_SESSION = "4ba2c0a593e340bdadf3fff8061c23ad"
LEGACY_TURN = "e2e37dde26994d36b974108a31d82a93"


def _cfg(tmp_path: Path) -> Config:
    return Config(base=tmp_path)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# ① id 形状：能认、能落盘、仍然安全
# ---------------------------------------------------------------------------

def test_rewind_dir_accepts_this_versions_id_shape(tmp_path):
    cfg = _cfg(tmp_path)
    session_dir = journal_mod.rewind_dir(cfg, HARNESS_SESSION)
    turn_dir = journal_mod.rewind_dir(cfg, HARNESS_SESSION, HARNESS_TURN)
    assert session_dir is not None and turn_dir is not None, (
        "namespaced id 被旧判据判死：/undo 在默认引擎上永远不可用"
    )
    # 目录名里不能有冒号（Windows 会把它当数据流分隔符，mkdir 直接失败）。
    assert ":" not in session_dir.name and ":" not in turn_dir.name
    assert session_dir.is_absolute() and turn_dir.parent == session_dir
    # 真能建出来：判据过了不等于建得成。
    turn_dir.mkdir(parents=True)
    assert turn_dir.is_dir()


def test_the_mapping_is_injective_and_keeps_old_names_byte_identical(tmp_path):
    cfg = _cfg(tmp_path)
    # 旧 hex：逐字节不变（升级不能让历史快照失效）。
    assert journal_mod.rewind_dir(cfg, LEGACY_SESSION).name == LEGACY_SESSION
    assert (journal_mod.rewind_dir(cfg, LEGACY_SESSION, LEGACY_TURN).name
            == LEGACY_TURN)
    # 新形状：`turn:a-b` 与一个**看起来一样**的合法 id 不许撞名——`~` 不在白名单里，
    # 所以没有任何输入本身能产生它。
    mapped = journal_mod.rewind_dir(cfg, HARNESS_SESSION, "turn:a-b")
    assert mapped.name == "turn~a-b"
    assert journal_mod.rewind_dir(cfg, HARNESS_SESSION, "turn~a-b") is None


def test_path_escapes_are_still_refused(tmp_path):
    cfg = _cfg(tmp_path)
    for value in ("..", ".", "a/b", "a\\b", "a b", "turn:" + "x" * 300, ""):
        assert journal_mod.rewind_dir(cfg, value) is None, value
        assert journal_mod.rewind_dir(cfg, HARNESS_SESSION, value) is None, value


def test_journal_and_dispatch_paths_share_the_same_mapping(tmp_path):
    cfg = _cfg(tmp_path)
    journal = journal_mod.journal_dir(cfg, HARNESS_SESSION)
    assert journal is not None and ":" not in journal.name
    path = journal_mod.journal_path(cfg, HARNESS_SESSION, HARNESS_TURN)
    assert path is not None and path.name == "turn~60ba6db2a1f14b0e9c3d5a7b-5.json"
    dispatch = journal_mod.dispatch_path(cfg, HARNESS_SESSION, HARNESS_TURN)
    assert dispatch is not None
    # 只看**相对 assistant 根**的那两段：盘符里的冒号是路径语法，不是目录名。
    assert ":" not in dispatch.parent.name and ":" not in dispatch.name
    assert dispatch.parent.name.startswith("session~")


# ---------------------------------------------------------------------------
# ② 改前副本：写 → 撤 → 回到从前（走真的 turn_rewind）
# ---------------------------------------------------------------------------

def _write_row(operation, target, effect="write"):
    return {"operation_id": operation, "effect_class": effect, "target": str(target)}


def test_a_harness_write_can_be_undone(tmp_path):
    cfg = _cfg(tmp_path)
    note = tmp_path / "workspace" / "stub-note.txt"
    rewind = rewind_lane.HarnessRewind(cfg, HARNESS_SESSION, HARNESS_TURN)
    assert rewind.enabled, "快照落点装配不出来（id 形状或命名空间被拒）"

    # harness 发出来的那一行（`tool_call` 意图）：产品趁副作用之前拍一份。
    assert rewind.note_rows([_write_row("operation:o1", note)]) == 1
    # 副作用真的发生了（harness 写的）。
    _write(note, "35 bytes written by the harness\n")
    rewind.close()

    changes = rewind_mod.list_changes(cfg, HARNESS_SESSION, HARNESS_TURN)
    assert len(changes) == 1, changes
    assert str(changes[0].path).endswith("stub-note.txt")

    report = rewind_mod.restore_turn(cfg, HARNESS_SESSION, HARNESS_TURN)
    assert report.ok, getattr(report, "reason", "")
    assert not note.exists(), "/undo 之后这个文件必须回到改前「不存在」的状态（原先是新增）"


def test_an_overwritten_file_comes_back_with_its_old_bytes(tmp_path):
    cfg = _cfg(tmp_path)
    target = tmp_path / "workspace" / "notes.txt"
    _write(target, "before\n")
    rewind = rewind_lane.HarnessRewind(cfg, HARNESS_SESSION, HARNESS_TURN)
    assert rewind.note_rows([_write_row("operation:o1", target)]) == 1
    _write(target, "clobbered by the harness\n")
    rewind.close()

    report = rewind_mod.restore_turn(cfg, HARNESS_SESSION, HARNESS_TURN)
    assert report.ok, getattr(report, "reason", "")
    assert target.read_text(encoding="utf-8") == "before\n"


def test_reads_and_target_less_exec_are_not_snapshotted(tmp_path):
    cfg = _cfg(tmp_path)
    rewind = rewind_lane.HarnessRewind(cfg, HARNESS_SESSION, HARNESS_TURN)
    read_row = _write_row("operation:r1", tmp_path / "a.txt", effect="read")
    exec_row = _write_row("operation:e1", "", effect="execute")
    assert rewind.note_rows([read_row, exec_row]) == 0
    # 一次调用被反复喂进来（同一行原地推进）：只拍一次，不堆条目。
    row = _write_row("operation:o1", tmp_path / "b.txt")
    assert rewind.note_rows([row]) == 1
    assert rewind.note_rows([row]) == 0
    rewind.close()
    assert len(rewind_mod.list_changes(cfg, HARNESS_SESSION, HARNESS_TURN)) == 1


def test_a_turn_without_a_snapshot_root_reports_disabled(tmp_path):
    cfg = _cfg(tmp_path)
    # 角色扮演/普通 AI 的命名空间没有回退能力：不落目录、不谎称可撤。
    rewind = rewind_lane.HarnessRewind(cfg, HARNESS_SESSION, HARNESS_TURN,
                                       character_id="some-roleplay-character")
    assert not rewind.enabled
    assert rewind.note_rows([_write_row("operation:o1", tmp_path / "x.txt")]) == 0


# ---------------------------------------------------------------------------
# ③ 撤回不发模型请求（结构性证据 + 行为证据）
# ---------------------------------------------------------------------------

def test_undoing_never_reaches_a_client_or_a_provider():
    """撤回这条路结构上够不着任何 client/provider：模块里没有一处提交路径。

    这是"撤回本身不触发新模型请求"的**结构**证据；行为证据在
    `tests/test_assistant_harness_rewind_undo.py`（走 `/undo` 的真实入口）。
    """
    source = Path(rewind_lane.__file__).read_text(encoding="utf-8")
    for forbidden in ("HarnessClient", "submit(", ".client()", "Provider", "assistant."):
        assert forbidden not in source, f"撤回链上出现了 {forbidden!r}"
