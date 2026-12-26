# -*- coding: utf-8 -*-
"""旧引擎 canonical 分支（R2b 数据层）：append-only fork + 活动指针 + 唯一读取器。

钉住的四件事（都**不**要求改旧引擎的写路径）：

1. **旧数据零改**：没有分支记录的会话读出来与改造前逐条相同，且**不**创建文件；
2. **真分支**：fork 之后读取器只给父分支 `[:cut]` + 新分支自己的尾巴，被撤回那条与它的
   回答不再出现——不是"复制正文"，也不是"把旧消息标成隐藏"；
3. **append-only**：原始消息一条不删（旧分支仍是审计面），重复 fork 命名同一个分支；
4. **重启/嵌套**：从盘上重读得到同一个活动分支与同一份可见消息；在分支上再 fork 也对。

**逐消息归属（B1）已经接上**：消息可以带 `branch_id`，缺键 = 默认分支；`visible_messages`
的尾巴按归属过滤，所以"撤回之后旧分支的迟到回答"不会混进新分支（那条的反例在
`tests/test_assistant_recall_b1b2.py`，走的是真实写路径与真实请求体）。
**本文件不含**嵌套 fork 与运行中撤回的验收（见 `evidence/45/RECALL-R2B-B1B2.md`）。
"""

from __future__ import annotations

import json

import pytest

from pet.assistant import session_branches as branch_mod
from pet.chat.models import ChatMessage, ChatSession
from pet.chat.session_store import SessionStore


def _messages(count=6):
    return [f"消息{i}" for i in range(count)]


def _session(tmp_path):
    path = tmp_path / "s1.json"
    path.write_text(json.dumps({"messages": []}, ensure_ascii=False), encoding="utf-8")
    return path


# ================================================================ 1. 旧数据兼容
def test_a_session_without_a_branch_record_reads_exactly_as_before(tmp_path):
    path = _session(tmp_path)
    messages = _messages()
    assert branch_mod.active_branch(path) == branch_mod.DEFAULT_BRANCH
    assert branch_mod.visible_messages(path, messages) == messages
    assert branch_mod.forks(path) == ()
    assert not branch_mod.sidecar_path(path).exists(), "只读路径不许顺手建文件"


def test_a_corrupt_branch_record_degrades_to_the_old_behaviour(tmp_path):
    path = _session(tmp_path)
    branch_mod.sidecar_path(path).write_text("{不是 JSON", encoding="utf-8")
    messages = _messages()
    assert branch_mod.visible_messages(path, messages) == messages
    assert branch_mod.active_branch(path) == branch_mod.DEFAULT_BRANCH


# ================================================================ 2. 真分支
class _Msg:
    """一条消息（读取器只看 `branch_id` 这一个字段；写路径盖章后就是这样）。"""

    def __init__(self, text, branch=""):
        self.text = text
        self.branch_id = branch


def _texts(messages):
    return [message.text for message in messages]


def test_a_fork_hides_the_recalled_message_and_its_answer(tmp_path):
    """撤回第 2 条（0 基）：父前缀 + fork 之后**属于新分支**的尾巴。

    尾巴带的是写入那一刻盖上去的分支（B1 的写路径），所以被撤回那条与它那一轮的回答
    都不在可见面里；原始列表一条都不许被改或删。
    """
    path = _session(tmp_path)
    flat = [_Msg("Q0"), _Msg("A0"), _Msg("Q1"), _Msg("A1")]   # 要撤回 Q1（index 2）
    branch, added = branch_mod.fork_session(path, "s1", 2, flat_length=4)
    assert added is True
    assert branch_mod.active_branch(path) == branch

    later = flat + [_Msg("Q1-改写", branch), _Msg("A1-新回答", branch)]
    assert _texts(branch_mod.visible_messages(path, later)) == [
        "Q0", "A0", "Q1-改写", "A1-新回答"]
    assert [message.text for message in flat] == ["Q0", "A0", "Q1", "A1"], "旧消息一条都不许被改或删"


def test_a_fork_does_not_copy_text_or_hide_messages_out_of_band(tmp_path):
    """分支记录里只有切点与身份：没有正文副本（复制正文不是撤回）。"""
    path = _session(tmp_path)
    branch_mod.fork_session(path, "s1", 2, flat_length=4)
    record = json.loads(branch_mod.sidecar_path(path).read_text(encoding="utf-8"))
    blob = json.dumps(record, ensure_ascii=False)
    assert "Q1" not in blob and "A1" not in blob, blob
    assert record["version"] == 1 and record["forks"][0]["parentCut"] == 2


def test_the_same_cut_on_the_same_parent_is_one_branch(tmp_path):
    """同一父分支、同一切点的重复 fork 只留一条记录（重复点击不开第二个分支）。"""
    path = _session(tmp_path)
    first, added_first = branch_mod.fork_session(path, "s1", 2, flat_length=4)
    branch_mod.set_active(path, branch_mod.DEFAULT_BRANCH)      # 回到父分支再撤一次同一条
    second, added_second = branch_mod.fork_session(path, "s1", 2, flat_length=4)
    assert first == second and added_first is True and added_second is False
    assert len(branch_mod.forks(path)) == 1, "幂等：一条记录"


# ================================================================ 3. 嵌套 / 重启
def test_the_active_branch_survives_a_restart(tmp_path):
    path = _session(tmp_path)
    branch, _ = branch_mod.fork_session(path, "s1", 1, flat_length=3)
    again = branch_mod.load(path)
    assert again["active"] == branch, "重启后活动分支还是它（记录在盘上）"
    assert branch_mod.active_branch(path) == branch


def test_setting_an_unknown_branch_is_refused(tmp_path):
    path = _session(tmp_path)
    assert branch_mod.set_active(path, "branch:不存在") is False
    assert branch_mod.active_branch(path) == branch_mod.DEFAULT_BRANCH


def test_a_failed_write_leaves_the_previous_record_untouched(tmp_path, monkeypatch):
    path = _session(tmp_path)
    branch_mod.fork_session(path, "s1", 1, flat_length=3)
    before = branch_mod.sidecar_path(path).read_text(encoding="utf-8")

    real = branch_mod.Path

    class _Boom(real):          # noqa: N801
        _flavour = getattr(real, "_flavour", None)

        def write_text(self, *args, **kwargs):
            raise OSError("disk full")

    monkeypatch.setattr(branch_mod, "Path", _Boom)
    try:
        branch_mod.fork_session(path, "s1", 2, flat_length=4)
    finally:
        monkeypatch.undo()
    assert branch_mod.sidecar_path(path).read_text(encoding="utf-8") == before, (
        "写失败不许把已有记录弄坏")


# ================================================================ 3b. 嵌套（B3）
def test_a_nested_fork_cuts_the_branch_itself(tmp_path):
    """在分支上再撤回一条：切点是在**父分支的可见面**上数的，不是 flat 下标。

    main = Q0,A0 | 撤回 Q1 → B；B 上跑出 Q2,A2 | 在 B 上撤回 Q2 → C。
    C 看得到的只有 Q0,A0；B 自己的可见面不受影响（撤回不是删，旧分支仍是审计面）。
    """
    path = _session(tmp_path)
    flat = [_Msg("Q0"), _Msg("A0"), _Msg("Q1"), _Msg("A1")]
    branch_b, _added = branch_mod.fork_session(path, "s1", 2, flat_length=4)
    flat = flat + [_Msg("Q2", branch_b), _Msg("A2", branch_b)]
    assert _texts(branch_mod.visible_messages(path, flat)) == ["Q0", "A0", "Q2", "A2"]

    # B 的可见面是 [Q0,A0,Q2,A2]：撤回 Q2 = 父可见面上的 2
    branch_c, added = branch_mod.fork_session(path, "s1", 2, flat_length=6)
    assert added is True and branch_c != branch_b
    assert branch_mod.active_branch(path) == branch_c
    assert _texts(branch_mod.visible_messages(path, flat)) == ["Q0", "A0"]

    flat = flat + [_Msg("Q3", branch_c), _Msg("A3", branch_c)]
    assert _texts(branch_mod.visible_messages(path, flat)) == ["Q0", "A0", "Q3", "A3"]
    assert _texts(branch_mod.visible_messages(path, flat, branch_id=branch_b)) == [
        "Q0", "A0", "Q2", "A2"], "父分支的可见面不被子分支改变"
    assert _texts(branch_mod.visible_messages(path, flat, branch_id=branch_mod.DEFAULT_BRANCH)) == [
        "Q0", "A0", "Q1", "A1"]


def test_a_nested_fork_without_flat_length_still_projects_correctly(tmp_path):
    """`branch_start` 只是剪枝：归属（`branch_id`）才是真相。

    调用方没给 `flat_length` 时 `branch_start` 会退回可见面上的 cut（对嵌套来说是个
    flat 下标与可见下标混用的值），投影照样正确——因为尾巴按归属过滤，落在那一段里的
    别家消息一条都进不来。
    """
    path = _session(tmp_path)
    flat = [_Msg("Q0"), _Msg("A0"), _Msg("Q1"), _Msg("A1")]
    branch_b, _ = branch_mod.fork_session(path, "s1", 2, flat_length=4)
    flat = flat + [_Msg("Q2", branch_b), _Msg("A2", branch_b)]
    branch_c, _ = branch_mod.fork_session(path, "s1", 2)          # 故意不给 flat_length
    flat = flat + [_Msg("Q3", branch_c), _Msg("A3", branch_c)]
    assert _texts(branch_mod.visible_messages(path, flat)) == ["Q0", "A0", "Q3", "A3"]


def test_a_late_message_of_the_grandparent_branch_stays_out_of_every_child(tmp_path):
    """main 上的迟到消息（跨两层）不进 B、也不进 C；它仍在 main 上看得见。"""
    path = _session(tmp_path)
    flat = [_Msg("Q0"), _Msg("A0"), _Msg("Q1"), _Msg("A1")]
    branch_b, _ = branch_mod.fork_session(path, "s1", 2, flat_length=4)
    flat = flat + [_Msg("Q2", branch_b), _Msg("A2", branch_b)]
    branch_c, _ = branch_mod.fork_session(path, "s1", 2, flat_length=6)
    # main 上那一轮的迟到回答（缺键 = 默认分支），落在两个 fork 之后
    late = _Msg("A1-迟到")
    flat = flat + [late]

    for view in (branch_b, branch_c):
        assert "A1-迟到" not in _texts(branch_mod.visible_messages(path, flat, branch_id=view))
    assert _texts(branch_mod.visible_messages(path, flat, branch_id=branch_mod.DEFAULT_BRANCH)) == [
        "Q0", "A0", "Q1", "A1", "A1-迟到"]


def test_recalling_twice_on_the_new_branch_keeps_cutting_correctly(tmp_path):
    """连续撤回：第二次的切点在**新分支**的可见面上数。"""
    path = _session(tmp_path)
    flat = [_Msg("Q0"), _Msg("A0"), _Msg("Q1"), _Msg("A1")]
    branch_b, _ = branch_mod.fork_session(path, "s1", 2, flat_length=4)   # 撤回 Q1
    flat = flat + [_Msg("Q2", branch_b), _Msg("A2", branch_b)]
    branch_c, _ = branch_mod.fork_session(path, "s1", 2, flat_length=6)   # 在 B 上撤回 Q2
    flat = flat + [_Msg("Q3", branch_c), _Msg("A3", branch_c)]
    branch_d, _ = branch_mod.fork_session(path, "s1", 2, flat_length=8)   # 在 C 上撤回 Q3
    flat = flat + [_Msg("Q4", branch_d), _Msg("A4", branch_d)]

    assert _texts(branch_mod.visible_messages(path, flat)) == ["Q0", "A0", "Q4", "A4"]
    assert len(branch_mod.forks(path)) == 3
    assert _texts(branch_mod.visible_messages(path, flat, branch_id=branch_c)) == [
        "Q0", "A0", "Q3", "A3"]


# ================================================================ 3c. 写盘失败（内存先赢）
def test_a_failed_save_switches_the_branch_in_memory_not_only_in_words(tmp_path):
    """写盘失败：盘上还是旧记录，但**读侧/写侧都已经在新分支上**（与 R2a 同语义）。"""
    path = _session(tmp_path)
    branch, added = branch_mod.fork_session(path, "s1", 2, flat_length=4)
    assert added is True
    before = branch_mod.sidecar_path(path).read_text(encoding="utf-8")
    branch_mod.reset_memory()
    branch_mod.flush_pending()

    real = branch_mod._save
    branch_mod._save = lambda *args, **kwargs: False       # 模拟写盘失败
    try:
        failed, added_again = branch_mod.fork_session(path, "s1", 2, flat_length=6)
    finally:
        branch_mod._save = real
    assert added_again is True and failed != branch
    assert branch_mod.branch_record_state(path) == "memory_only"
    assert branch_mod.active_branch(path) == failed, "内存里已经切过去了"
    assert branch_mod.sidecar_path(path).read_text(encoding="utf-8") == before, "盘上没变"
    flat = [_Msg("Q0"), _Msg("A0", branch), _Msg("Q1", branch), _Msg("A1", branch)]
    assert [m.text for m in branch_mod.visible_messages(path, flat)] == ["Q0"], (
        "读侧必须按内存里的记录投影")

    # 补写之后重启仍正确
    assert branch_mod.flush_pending() == 1
    assert branch_mod.branch_record_state(path) == "saved"
    branch_mod.reset_memory()
    assert branch_mod.active_branch(path) == failed
    assert [m.text for m in branch_mod.visible_messages(path, flat)] == ["Q0"]


def test_a_restart_after_a_failed_save_falls_back_to_the_disk_truth(tmp_path):
    """重启之后没写进盘的那一步**如实未知**：退回默认分支（看得到全部 = 旧行为）。"""
    path = _session(tmp_path)
    real = branch_mod._save
    branch_mod._save = lambda *args, **kwargs: False       # 模拟写盘失败
    try:
        branch_mod.fork_session(path, "s1", 2, flat_length=4)
    finally:
        branch_mod._save = real
    assert branch_mod.active_branch(path) != branch_mod.DEFAULT_BRANCH
    branch_mod.reset_memory()                              # 重启
    assert branch_mod.branch_record_state(path) == "absent"
    assert branch_mod.active_branch(path) == branch_mod.DEFAULT_BRANCH
    assert branch_mod.forks(path) == ()


def test_flushing_does_not_resurrect_a_deleted_session(tmp_path):
    """会话被删之后，待写的那条记录不许把 sidecar 写回来（不留孤儿）。"""
    path = _session(tmp_path)
    real = branch_mod._save
    branch_mod._save = lambda *args, **kwargs: False       # 模拟写盘失败
    try:
        branch_mod.fork_session(path, "s1", 1, flat_length=3)
    finally:
        branch_mod._save = real
    path.unlink()                                          # 用户把会话删了
    assert branch_mod.flush_pending() == 0
    assert not branch_mod.sidecar_path(path).exists()
    assert branch_mod.branch_record_state(path) == "absent"


# ================================================================ 4. 存储命名空间
def test_the_branch_record_survives_a_session_list_refresh(tmp_path):
    """分支记录**不在 `*.json` 命名空间里**：会话列表刷新一次都不碰它。

    反例（实测）：把后缀写成 `<id>.branches.json` 时，`SessionStore.list_meta` 的
    目录枚举会把它当成"一条读不通的会话"，`_isolate_corrupt` 当场改名成
    `<id>.branches.corrupt-<ts>.json`——面板每刷新一次列表，分支记录就被搬走一次，
    投影立刻退回"看到全部"。
    """
    store = SessionStore(str(tmp_path), "")
    session = ChatSession.create("assistant", "", "")
    session.messages = [ChatMessage("user" if index % 2 == 0 else "assistant", f"m{index}")
                        for index in range(4)]
    assert store.save(session)
    store.flush()
    path = store.root / "assistant" / f"{session.session_id}.json"
    branch, added = branch_mod.fork_session(path, session.session_id, 2, flat_length=4)
    assert added is True and branch_mod.active_branch(path) == branch

    assert store.list_meta("assistant"), "列表刷新本身要有结果（否则这条用例什么也没证明）"
    store.flush()
    assert [item.branch_id for item in branch_mod.forks(path)] == [branch], (
        "分支记录被列表路径当成会话处理掉了")
    assert branch_mod.sidecar_path(path).exists()
    assert not list(path.parent.glob("*.corrupt-*")), "目录里不许出现被隔离的「会话」"
