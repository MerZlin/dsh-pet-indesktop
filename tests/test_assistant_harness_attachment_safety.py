# -*- coding: utf-8 -*-
"""H0-AT：附件账本的三个数据完整性缺陷（B01 / B02 / B08）。

三条都发生在 `pet/assistant/harness_attachments.py` 这一层，都是**纯文件操作**，
所以这个文件不建任何 Qt 窗口、不连任何进程：

1. **B01（P0）清理不许删掉用户的东西。** `stage()` 的正文明确让模型按工作区路径
   改那些副本；第九轮附件触发清理时，旧实现只看目录 mtime/数量，把"模型已经改好的
   交付文件"和"别的版本/别的进程留下的、我们认不出身份的目录"一起删掉。这里的判据是
   三条：**被改过的目录转为产物保留**、**被 pin 的回合目录保留**、**认不出身份的目录
   保留**；清理删不掉时**如实报出来**（不是 `ignore_errors=True` 假装上界成立）。
   没被改过的纯输入副本仍然按条数收回——上界本身不许被放松。
2. **B02（P0）Windows 上大小写不同的两个名字是同一个文件。** 不同目录里的 `A.csv`
   与 `a.csv` 必须落到两个不同的路径上，两个 `StagedFile.digest` 都要对应磁盘上
   真实的那一份；返回之前要核验所有副本的 path + digest。
3. **B08（P1）复制预算要在复制循环里扣。** 只用复制前的 `st_size` 判预算时，复制期间
   还在增长的源可以突破预算。剩余预算必须逐块扣减、超了立刻中止并删掉半份
   （`*.dsh-part`），取消与 deadline 同样要在循环里生效。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import time
from pathlib import Path

import pytest

from pet.assistant import harness_attachments as stage_mod

BASE = stage_mod.ATTACHMENTS_DIR_NAME


# ---------------------------------------------------------------- 小工具
def _root(workspace: Path) -> Path:
    return workspace / BASE


def _turn(workspace: Path, turn_id: str) -> Path:
    return _root(workspace) / turn_id


def _files(workspace: Path, turn_id: str) -> list:
    folder = _turn(workspace, turn_id)
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.iterdir() if path.is_file())


def _parts(workspace: Path) -> list:
    folder = _root(workspace)
    if not folder.is_dir():
        return []
    return sorted(folder.rglob(f"*{stage_mod.PART_SUFFIX}"))


def _source(tmp_path: Path, name: str = "数据.txt", text: str = "原样复制") -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _fill(workspace: Path, source: Path, count: int, *, prefix: str = "turn"):
    """占满前 `count` 个回合目录（每个都是**没被改过**的纯输入副本）。"""
    for index in range(count):
        result = stage_mod.stage(workspace, f"{prefix}-{index:02d}", [source])
        assert result.ok, result.problems


# ---------------------------------------------------------------- B02：大小写撞名
def test_names_that_only_differ_in_case_land_on_two_distinct_paths(tmp_path):
    """不同源目录的 `A.csv` / `a.csv` 在 Windows 上是同一个目标文件：必须各自落一份。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    upper = _source(tmp_path / "甲", "A.csv", "上半")
    lower = _source(tmp_path / "乙", "a.csv", "下半（更长一点）")

    result = stage_mod.stage(workspace, "turn-case", [upper, lower])

    assert result.ok, result.problems
    assert len(result.files) == 2, result.files
    paths = [Path(staged.path) for staged in result.files]
    assert len({os.path.normcase(str(path)) for path in paths}) == 2, (
        f"两个名字落到了同一个文件上：{paths}")
    # 磁盘上就是这两份字节，一份都没被另一份盖掉
    assert {path.read_bytes() for path in paths} == {upper.read_bytes(), lower.read_bytes()}
    # 两个 digest 都必须对应磁盘上真实的那一份（B02 的原话：不能只对一个成立）
    for staged in result.files:
        on_disk = Path(staged.path).read_bytes()
        assert hashlib.sha256(on_disk).hexdigest() == staged.digest, (
            f"{staged.name} 的 digest 与磁盘上的字节不符")


def test_staging_verifies_every_copy_before_calling_the_turn_ok(tmp_path, monkeypatch):
    """兜底：哪怕去重让两份落到同一个名字上，返回前核验也必须把这一轮判失败。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    first = _source(tmp_path / "甲", "报告.docx", "甲")
    second = _source(tmp_path / "乙", "报告.docx", "乙乙（不同长度）")

    def _no_dedup(taken, name):
        return name

    monkeypatch.setattr(stage_mod, "_unique_name", _no_dedup)
    result = stage_mod.stage(workspace, "turn-collide", [first, second])

    assert result.ok is False, "两份副本落到同一个路径上，这一轮不许说成功"
    assert result.problems, result.problems
    assert _files(workspace, "turn-collide") == [], "判失败的那一轮不许留下半份副本"


# ---------------------------------------------------------------- B01：清理安全
def test_a_copy_the_model_edited_is_kept_as_a_deliverable(tmp_path):
    """模型照着正文里的路径改出来的文件是**交付物**，不许随旧目录被清理掉。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    _fill(workspace, source, stage_mod.MAX_STAGED_TURNS)

    deliverable = _files(workspace, "turn-00")[0]
    deliverable.write_text("模型改好的最终稿", encoding="utf-8")

    # 再发几轮，把 turn-00 挤出"最近 8 个"的窗口
    for index in range(stage_mod.MAX_STAGED_TURNS, stage_mod.MAX_STAGED_TURNS + 2):
        result = stage_mod.stage(workspace, f"turn-{index:02d}", [source])
        assert result.ok, result.problems

    kept = _files(workspace, "turn-00")
    assert kept, "被改过的副本（用户要的交付物）不许被清理掉"
    assert kept[0].read_text(encoding="utf-8") == "模型改好的最终稿"


def test_a_turn_directory_we_cannot_identify_is_never_pruned(tmp_path):
    """认不出身份的目录（别的版本/别的进程留下）一律不碰：删错比留着贵。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    orphan = _turn(workspace, "turn-orphan")
    orphan.mkdir(parents=True)
    (orphan / "用户交付.docx").write_bytes(b"important")

    source = _source(tmp_path)
    _fill(workspace, source, stage_mod.MAX_STAGED_TURNS + 2)

    assert (orphan / "用户交付.docx").read_bytes() == b"important", (
        "没有副本身份记录的目录不许被清理")


def test_a_pinned_turn_directory_is_never_pruned(tmp_path):
    """pin 是"这一轮仍被引用"的显式声明：有 pin 就不许清理。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    assert stage_mod.stage(workspace, "turn-00", [source]).ok

    assert stage_mod.pin(workspace, "turn-00", reason="用户还在引用这一轮") is True
    assert "turn-00" in stage_mod.pinned_turns(workspace)

    for index in range(1, stage_mod.MAX_STAGED_TURNS + 3):
        assert stage_mod.stage(workspace, f"turn-{index:02d}", [source]).ok
    assert _files(workspace, "turn-00"), "被 pin 的回合目录不许被清理"

    assert stage_mod.unpin(workspace, "turn-00") is True
    assert "turn-00" not in stage_mod.pinned_turns(workspace)
    outcome = stage_mod.prune(workspace)
    assert any(Path(path).name == "turn-00" for path in outcome.removed), (
        f"取消 pin 之后就该按条数收回了：{outcome}")


def test_untouched_copies_are_still_bounded_and_the_removal_is_reported(tmp_path):
    """上界本身不许放松：没被改过的纯输入副本照旧收回，并且报出删了什么。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    _fill(workspace, source, stage_mod.MAX_STAGED_TURNS)

    result = stage_mod.stage(workspace, "turn-next", [source])

    assert result.ok, result.problems
    assert result.prune.ok, result.prune
    assert any(Path(path).name == "turn-00" for path in result.prune.removed), (
        f"最旧的那一轮应该被收回并报出来：{result.prune}")
    assert not _turn(workspace, "turn-00").exists()
    assert result.prune.freed_bytes > 0


def test_a_pruning_failure_is_reported_instead_of_swallowed(tmp_path, monkeypatch):
    """删不掉必须进可见结果（旧实现 `ignore_errors=True` 假装上界成立）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    _fill(workspace, source, stage_mod.MAX_STAGED_TURNS)

    real_rmtree = shutil.rmtree

    def _stuck(path, *args, **kwargs):
        if Path(path).name == "turn-00":
            raise OSError(13, "被占用")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(stage_mod.shutil, "rmtree", _stuck)
    result = stage_mod.stage(workspace, "turn-next", [source])

    assert result.ok, "副本都复制成功了，这一轮该发；清理失败是另一条事实"
    assert result.prune.problems, "删不掉的旧副本必须如实报出来"
    assert any("turn-00" in problem for problem in result.prune.problems), result.prune.problems
    assert not result.prune.ok
    assert _files(workspace, "turn-00"), "删不掉的东西仍然在盘上，不许报成删掉了"


def test_a_turn_name_that_sanitizes_to_nothing_is_never_a_target(tmp_path):
    """空串/全是符号的"回合名"不是回合：pin 与 discard 都不许兜成某个默认目录。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    assert stage_mod.stage(workspace, "turn", [source]).ok       # 恰好叫 turn 的一轮
    assert stage_mod.stage(workspace, "turn-real", [source]).ok

    assert stage_mod.pin(workspace, "", reason="空名字") is False
    assert stage_mod.pin(workspace, "///", reason="全是符号") is False
    assert stage_mod.pinned_turns(workspace) == ()

    outcome = stage_mod.discard(workspace, ["", "///", ".."])
    assert outcome.removed == (), f"点不出名字的 id 一个目录都不许删：{outcome}"
    assert _files(workspace, "turn"), "叫 turn 的那一轮不是这些名字的目标"
    assert _files(workspace, "turn-real")


def test_prune_keeps_a_turn_the_caller_says_is_still_live(tmp_path, monkeypatch):
    """`live_turns` 与 pin 等价：调用方说"这一轮还在被引用"，清理就不许动它。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    # 先把自动清理临时抬高，攒够 10 个回合目录（否则 staging 时旧的已经被收走了）
    monkeypatch.setattr(stage_mod, "MAX_STAGED_TURNS", 99)
    _fill(workspace, source, 10)
    monkeypatch.setattr(stage_mod, "MAX_STAGED_TURNS", 8)

    outcome = stage_mod.prune(workspace, live_turns=["turn-00"])

    assert not any(Path(path).name == "turn-00" for path in outcome.removed), outcome
    assert _files(workspace, "turn-00"), "调用方点名还活着的回合不许被清理"


# ---------------------------------------------------------------- B08：复制预算
def test_the_copy_loop_charges_the_budget_per_chunk(tmp_path):
    """预算传到复制循环里：超了立刻中止，半份副本不留。"""
    source = _source(tmp_path, "big.bin", "z" * (2 * 1024 * 1024))
    target = tmp_path / "out.bin"

    with pytest.raises(stage_mod._CopyError) as caught:
        stage_mod._copy_verified(source, target, budget=1024)

    assert "预算" in str(caught.value), caught.value
    assert not target.exists()
    assert not target.with_name(target.name + stage_mod.PART_SUFFIX).exists()


def test_the_copy_loop_stops_when_the_caller_cancels(tmp_path):
    source = _source(tmp_path, "big.bin", "z" * (2 * 1024 * 1024))
    target = tmp_path / "out.bin"

    with pytest.raises(stage_mod._CopyError) as caught:
        stage_mod._copy_verified(source, target, cancel=lambda: True)

    assert "取消" in str(caught.value) or "中止" in str(caught.value), caught.value
    assert not target.exists()
    assert not target.with_name(target.name + stage_mod.PART_SUFFIX).exists()


def test_the_copy_loop_stops_at_its_deadline(tmp_path):
    source = _source(tmp_path, "big.bin", "z" * stage_mod.CHUNK_BYTES)
    target = tmp_path / "out.bin"

    with pytest.raises(stage_mod._CopyError) as caught:
        stage_mod._copy_verified(source, target, deadline=time.monotonic() - 1)

    assert "超时" in str(caught.value), caught.value
    assert not target.exists()


def test_a_source_that_grows_while_being_copied_cannot_break_the_budget(tmp_path, monkeypatch):
    """源文件在复制期间继续变大：复制前的 size 说 4 KiB，实际读出来 3 MiB。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path, "增长中.bin", "g" * (3 * 1024 * 1024))
    monkeypatch.setattr(stage_mod, "MAX_STAGE_BYTES", 1024 * 1024)

    real_stat = os.stat

    def _lying_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if os.path.basename(os.fspath(path)) == source.name:
            values = list(info)
            values[6] = 4096          # 复制前看起来只有 4 KiB
            return os.stat_result(values)
        return info

    monkeypatch.setattr(os, "stat", _lying_stat)
    result = stage_mod.stage(workspace, "turn-grow", [source])

    assert result.ok is False, "复制过程中突破了预算，这一轮不许说成功"
    assert any("预算" in problem for problem in result.problems), result.problems
    assert _files(workspace, "turn-grow") == [], "超预算的半份副本必须删掉"
    assert _parts(workspace) == [], f"临时 part 不许留在盘上：{_parts(workspace)}"


def test_the_identity_record_does_not_grow_with_vanished_directories(tmp_path):
    """身份记录自己也要有界：目录已经不在盘上的回合，记录跟着走。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    assert stage_mod.stage(workspace, "turn-gone", [source]).ok
    assert "turn-gone" in stage_mod._read_state(_root(workspace))

    shutil.rmtree(_turn(workspace, "turn-gone"))     # 用户自己删了（或别的工具搬走）
    assert stage_mod.stage(workspace, "turn-after", [source]).ok

    state = stage_mod._read_state(_root(workspace))
    assert "turn-gone" not in state, f"目录不在了，身份记录还留着：{sorted(state)}"
    assert "turn-after" in state



# ---------------------------------------- 两个会话同一个工作区：pin 要记"谁声明的"
# 工作区的附件根只有一份（`.dsh-attachments/`），而一个工作区里可以同时开着好几个会话。
# 修前 `release_stale_pins()` 算的是「工作区里所有 pin − 本会话 live」，于是 A 跑一次
# 清理就把 B 还引用着的副本撤了；再过 MAX_STAGED_TURNS 轮，B 的副本被当旧副本收走。
# 现在 pin 记着声明者（账本键 = 会话 id），松手只撤自己声明过的那几条。
SESSION_A = "session:aaaaaaaa"
SESSION_B = "session:bbbbbbbb"


def _declare(workspace: Path, turn_id: str, owner: str) -> bool:
    return stage_mod.pin(workspace, turn_id, owner=owner, reason="账本仍引用这一轮")


def test_one_sessions_release_leaves_the_others_pin_alone(tmp_path):
    """各自 pin / 各自 unpin：松手只动自己的那几条。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    assert stage_mod.stage(workspace, "a1", [source]).ok
    assert stage_mod.stage(workspace, "b1", [source]).ok
    assert _declare(workspace, "a1", SESSION_A)
    assert _declare(workspace, "b1", SESSION_B)
    assert set(stage_mod.pinned_turns(workspace)) == {"a1", "b1"}

    released, problems = stage_mod.release_stale_pins(workspace, ["a1"], owner=SESSION_A)

    assert (released, problems) == ((), ()), "A 的账本还引用着 a1：没有东西该被撤"
    assert set(stage_mod.pinned_turns(workspace)) == {"a1", "b1"}, (
        "A 松手把 B 的 pin 一起撤了（跨会话误撤）")

    released, problems = stage_mod.release_stale_pins(workspace, (), owner=SESSION_B)

    assert (released, problems) == (("b1",), ()), "B 自己松手时只撤 b1 那一条"
    assert stage_mod.pinned_turns(workspace) == ("a1",)


def test_pruning_in_one_session_keeps_the_other_sessions_pinned_turn(tmp_path):
    """A 一直发到上限之外，B 仍引用着的那一轮必须还在盘上（修前这里会少一个目录）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    assert stage_mod.stage(workspace, "b1", [source]).ok
    assert _declare(workspace, "b1", SESSION_B)

    for index in range(stage_mod.MAX_STAGED_TURNS + 3):
        turn = f"a{index:02d}"
        assert stage_mod.stage(workspace, turn, [source]).ok
        assert _declare(workspace, turn, SESSION_A)
        stage_mod.release_stale_pins(workspace, [turn], owner=SESSION_A)

    assert _files(workspace, "b1"), "B 仍引用着的副本被 A 的清场收走了"
    assert "b1" in stage_mod.pinned_turns(workspace)
    # 上界本身没有放松：A 自己那些没被改过的副本照样按条数收回（b1 之外只留上限那几个）
    directories = [path.name for path in _root(workspace).iterdir() if path.is_dir()]
    assert len(directories) == stage_mod.MAX_STAGED_TURNS + 1, directories
    assert "a00" not in directories, directories


def test_a_release_without_a_declared_owner_releases_nothing(tmp_path):
    """说不清是谁的声明就不动：宁可多留一份，也不撤一个可能还在用的。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    assert stage_mod.stage(workspace, "t1", [source]).ok
    assert _declare(workspace, "t1", SESSION_A)

    assert stage_mod.release_stale_pins(workspace, ()) == ((), ())
    assert stage_mod.pinned_turns(workspace) == ("t1",)


def test_pin_records_who_declared_it_and_unpin_touches_only_the_declaration(tmp_path):
    """pin 幂等、记下声明者；unpin 只撤声明，不删副本（回收仍归清理那一步）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    assert stage_mod.stage(workspace, "t1", [source]).ok

    assert _declare(workspace, "t1", SESSION_A) is True
    assert _declare(workspace, "t1", SESSION_A) is True, "同一条 pin 再声明一次也必须成功"
    assert stage_mod._read_state(_root(workspace))["t1"]["pin_owner"] == SESSION_A

    assert stage_mod.unpin(workspace, "t1") is True
    assert stage_mod.unpin(workspace, "t1") is True, "没有 pin 过的回合 unpin 也算成功（幂等）"
    assert stage_mod.pinned_turns(workspace) == ()
    assert _files(workspace, "t1"), "unpin 只撤声明，副本要等清理那一步才收"


def test_a_pin_written_before_owners_existed_is_honoured_and_never_released_by_a_stranger(
        tmp_path):
    """旧 pin（记录里没有声明者）：读得懂、照样保护副本、也不许被别的会话撤掉。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    assert stage_mod.stage(workspace, "old", [source]).ok

    base = _root(workspace)
    state = stage_mod._read_state(base)
    state["old"]["pinned"] = True
    state["old"].pop("pin_owner", None)      # 升级前写下的记录：只有 pinned，没有声明者
    assert stage_mod._write_state(base, state)

    assert "old" in stage_mod.pinned_turns(workspace), "旧 pin 读不懂就等于把它的副本判死"
    assert stage_mod.release_stale_pins(workspace, (), owner=SESSION_A) == ((), ()), (
        "认不出声明者的旧 pin 被别的会话撤掉了")
    assert "old" in stage_mod.pinned_turns(workspace)

    _fill(workspace, source, stage_mod.MAX_STAGED_TURNS + 2)
    assert _files(workspace, "old"), "旧 pin 同样保护它那份副本"

    # 点名收回这条路仍然可用（会话删除走的就是它），旧 pin 不会永久钉住磁盘
    assert stage_mod.unpin(workspace, "old") is True
    stage_mod.prune(workspace)
    assert _files(workspace, "old") == []


def test_a_legacy_pin_is_adopted_by_the_ledger_that_pins_it_again(tmp_path):
    """旧 pin 在下一轮被本账 re-pin 时补上声明者，此后按新规则可撤（不会永久钉住）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _source(tmp_path)
    assert stage_mod.stage(workspace, "t1", [source]).ok
    base = _root(workspace)
    state = stage_mod._read_state(base)
    state["t1"]["pinned"] = True
    state["t1"].pop("pin_owner", None)
    assert stage_mod._write_state(base, state)

    assert _declare(workspace, "t1", SESSION_A) is True
    assert stage_mod._read_state(base)["t1"]["pin_owner"] == SESSION_A

    released, _problems = stage_mod.release_stale_pins(workspace, (), owner=SESSION_A)
    assert released == ("t1",), "补上声明者之后，本账松手就该撤掉"
    assert stage_mod.pinned_turns(workspace) == ()
