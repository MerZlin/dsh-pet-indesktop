# -*- coding: utf-8 -*-
"""B1b 草稿存储（`pet/assistant/draft_store.py`）：**纯逻辑**，不碰 Qt。

这一层只回答四个问题：

1. 这个会话的草稿写到哪里、什么时候写不进去；
2. 写进去的东西（文字 / 光标 / 附件引用）读回来是不是**逐字**一样；
3. 读不出来时**说清楚**，绝不当成"空草稿"（那会把用户的字静默踩掉）；
4. 有界：正文、附件数、文件大小都有上限，超了要**看得见**地截断。

面板侧的接线（六个保存时机、恢复时逐个 `resolve`)在
`tests/test_assistant_session_draft.py` 里钉；这里只用 tmp 目录，不需要窗口。

写盘纪律：与附件账本 / 补充存储**同一条** `turn_journal._supplement_write`
（tmp + `os.replace`），不新造第二套。这一点由
`test_the_draft_write_goes_through_the_shared_atomic_write` 直接钉住。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import attachment_ref as ref_mod  # noqa: E402
from pet.assistant import draft_store as draft_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn_journal  # noqa: E402
from pet.assistant.turn_queue import ComposerOwner  # noqa: E402
from pet.config import Config  # noqa: E402


# ------------------------------------------------------------------ 辅助
def _store(tmp_path, *, name="cfg"):
    cfg = Config(base=tmp_path / name)
    session = asst_session.new_session(cfg)
    return draft_mod.DraftStore(cfg, session.session_id), cfg, session.session_id


def _doc(tmp_path, name="会议记录.txt", body="第三季度预算：先砍一半。") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


# ------------------------------------------------------------------ 路径
def test_the_draft_path_is_per_session_and_sits_next_to_the_journal(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    first = asst_session.new_session(cfg)
    second = asst_session.new_session(cfg)
    one = draft_mod.draft_path(cfg, first.session_id)
    two = draft_mod.draft_path(cfg, second.session_id)

    assert one is not None and two is not None
    assert one != two, "每会话一份：两条会话不许共用一份草稿"
    assert one.name == f"{first.session_id}.json"
    # 与 journal / attachments 同级（都在 `<...>/assistant/` 下），位置口径不另立一套
    sibling = turn_journal.journal_dir(cfg, first.session_id).parent.parent
    assert one.parent.parent == sibling
    assert draft_mod.drafts_dir(cfg, first.session_id) == one.parent


def test_an_illegal_session_id_or_a_foreign_namespace_has_no_path(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    session = asst_session.new_session(cfg)
    # 会话 id 是目录名的一部分：非法输入是调用错误，不是"换个地方写"
    assert draft_mod.draft_path(cfg, "") is None
    assert draft_mod.draft_path(cfg, "../../etc/passwd") is None
    assert draft_mod.draft_path(cfg, "a" * 200) is None
    # 非助手命名空间没有草稿通道
    assert draft_mod.draft_path(
        cfg, session.session_id, character_id="someone-else") is None
    # 没有配置目录（`config.dir` 为空）也给不出路径
    class _NoDir:
        dir = ""
        instance_id = ""
    assert draft_mod.draft_path(_NoDir(), session.session_id) is None


# ------------------------------------------------------------------ 往返
def test_a_draft_round_trips_text_cursor_and_attachment_refs(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    doc = _doc(tmp_path)
    ref = ref_mod.make_ref(doc)

    written = store.write("打了一半的字", cursor_pos=4, refs=[ref])
    assert written.ok is True and written.saved is True
    assert written.truncated is False

    read = store.read()
    assert read.state == draft_mod.READ_OK
    assert read.draft is not None
    assert read.draft.text == "打了一半的字"
    assert read.draft.cursor_pos == 4
    assert len(read.draft.refs) == 1
    restored = read.draft.refs[0]
    assert isinstance(restored, ref_mod.AttachmentRef)
    assert restored.to_dict() == ref.to_dict(), "引用必须逐字段往返无损"
    assert ref_mod.resolve(restored).status == ref_mod.OK_ORIGINAL
    assert read.draft.updated_at


def test_an_attachment_only_draft_is_a_draft_not_an_empty_one(tmp_path):
    """只有附件没有文字也是**有内容**的草稿（用户的输入不止文字）。"""
    store, _cfg, _sid = _store(tmp_path)
    doc = _doc(tmp_path)
    assert store.write("", cursor_pos=0, refs=[ref_mod.make_ref(doc)]).saved is True
    read = store.read()
    assert read.state == draft_mod.READ_OK and read.draft is not None
    assert read.draft.text == "" and len(read.draft.refs) == 1
    assert read.draft.has_content() is True


def test_two_sessions_never_share_a_draft(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    first = asst_session.new_session(cfg)
    second = asst_session.new_session(cfg)
    one = draft_mod.DraftStore(cfg, first.session_id)
    two = draft_mod.DraftStore(cfg, second.session_id)

    one.write("甲", cursor_pos=1)
    two.write("乙", cursor_pos=1)

    assert one.read().draft.text == "甲"
    assert two.read().draft.text == "乙"
    assert one.path != two.path


def test_a_missing_draft_reads_as_missing_and_not_as_an_empty_draft(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    read = store.read()
    assert read.state == draft_mod.READ_MISSING
    assert read.draft is None, "没有草稿 ≠ 有一份空草稿（面板要分开处理）"


def test_reading_never_creates_the_directory_or_touches_the_file(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    store.read()
    assert not store.path.parent.exists(), "只读一次不写盘、不建目录"
    store.write("x", cursor_pos=1)
    before = store.path.read_bytes()
    mtime = store.path.stat().st_mtime_ns
    store.read()
    assert store.path.read_bytes() == before
    assert store.path.stat().st_mtime_ns == mtime


def test_the_cursor_is_clamped_into_the_saved_text(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    store.write("abc", cursor_pos=99)
    assert store.read().draft.cursor_pos == 3
    store.write("abc", cursor_pos=-5)
    assert store.read().draft.cursor_pos == 0
    store.write("abc", cursor_pos="坏值")
    assert store.read().draft.cursor_pos == 0


# ------------------------------------------------------------------ 损坏
def test_a_corrupt_draft_reads_as_corrupt_with_a_reason(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{ 不是 json", encoding="utf-8")

    read = store.read()
    assert read.state == draft_mod.READ_CORRUPT
    assert read.draft is None, "读不懂绝不当空草稿（否则下一步就把它踩了）"
    assert read.reason, "要给一句人话原因，面板才有东西可显示"
    assert store.path.read_text(encoding="utf-8") == "{ 不是 json", "只读时保留原文件"


def test_a_corrupt_draft_is_backed_up_before_it_is_replaced(tmp_path):
    """损坏的草稿**可以**被新输入替换（不然用户再也存不了草稿），但原文件要留一份。"""
    store, _cfg, _sid = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{ 不是 json", encoding="utf-8")

    written = store.write("新打的字", cursor_pos=2)
    assert written.ok is True and written.saved is True
    backup = store.path.with_suffix(".corrupt")
    assert backup.is_file(), "坏文件要先留底，不许被静默覆盖"
    assert backup.read_text(encoding="utf-8") == "{ 不是 json"
    assert written.notes and "损坏" in "".join(written.notes)
    assert store.read().draft.text == "新打的字", "新输入照常存下来"


def test_a_draft_recording_another_owner_is_refused(tmp_path):
    """被复制/合并进来的、属主不是本会话的草稿一律不认（跨会话串字的入口）。"""
    store, _cfg, sid = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(json.dumps({
        "version": 1,
        "session_id": "someone-else",
        "text": "别人的字",
        "cursor_pos": 1,
        "attachments": [],
    }, ensure_ascii=False), encoding="utf-8")

    read = store.read()
    assert read.state == draft_mod.READ_UNSUPPORTED
    assert read.draft is None
    assert "会话" in read.reason


def test_an_unknown_version_is_reported_and_kept(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"version": 99, "text": "未来版本"}, ensure_ascii=False)
    store.path.write_text(body, encoding="utf-8")
    read = store.read()
    assert read.state == draft_mod.READ_UNSUPPORTED and read.draft is None
    assert store.path.read_text(encoding="utf-8") == body


# ------------------------------------------------------------------ 清空
def test_an_empty_composer_removes_the_draft_file(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    store.write("要被发出去的字", cursor_pos=3)
    assert store.path.is_file()

    written = store.write("", cursor_pos=0)
    assert written.ok is True and written.saved is False
    assert not store.path.exists(), "输入区空了，这份草稿就不该再躺在盘上"


def test_clear_is_idempotent(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    assert store.clear().ok is True
    store.write("x", cursor_pos=1)
    assert store.clear().ok is True and not store.path.exists()
    assert store.clear().ok is True, "重复清空不是错误"


# ------------------------------------------------------------------ 写失败
def test_an_unwritable_draft_directory_reports_failure_without_raising(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    # 真的做一次不可写：把本该是目录的路径占成一个普通文件
    store.path.parent.parent.mkdir(parents=True, exist_ok=True)
    store.path.parent.write_bytes(b"not a directory")

    written = store.write("打了一半", cursor_pos=2)
    assert written.ok is False
    assert written.reason, "写不进去必须有一句人话（面板据此给持续可见提示）"
    assert store.read().state in (draft_mod.READ_DISABLED, draft_mod.READ_CORRUPT,
                                 draft_mod.READ_MISSING)


def test_a_write_exception_is_reported_instead_of_escaping(tmp_path, monkeypatch):
    """写盘炸了（磁盘满 / 权限）不许把异常扔给面板这条 GUI 路径。"""
    store, _cfg, _sid = _store(tmp_path)

    def boom(*_args, **_kwargs):
        raise OSError("磁盘满了")

    monkeypatch.setattr(turn_journal, "_supplement_write", boom)
    written = store.write("打了一半", cursor_pos=2)
    assert written.ok is False and written.reason
    assert "打了一半" not in (written.reason or ""), "原因里不要回显用户正文"


# ------------------------------------------------------------------ 原子写（同一套）
def test_the_draft_write_goes_through_the_shared_atomic_write(tmp_path, monkeypatch):
    """不新造第二套写盘：草稿必须走 `turn_journal._supplement_write`。"""
    store, _cfg, _sid = _store(tmp_path)
    seen: list = []
    real = turn_journal._supplement_write

    def counting(path, data):
        seen.append((Path(path), data))
        return real(path, data)

    monkeypatch.setattr(turn_journal, "_supplement_write", counting)
    assert store.write("走同一条", cursor_pos=1).ok is True
    assert len(seen) == 1
    path, payload = seen[0]
    assert path == store.path
    assert payload["version"] == 1 and payload["text"] == "走同一条"
    # tmp 文件不会留在目录里（`os.replace` 之后就没了）
    assert [name for name in os.listdir(store.path.parent) if name.endswith(".tmp")] == []


# ------------------------------------------------------------------ 有界
def test_a_too_long_draft_is_truncated_and_the_truncation_is_visible(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    body = "字" * (draft_mod.MAX_DRAFT_TEXT_BYTES // 3 + 500)
    assert len(body.encode("utf-8")) > draft_mod.MAX_DRAFT_TEXT_BYTES

    written = store.write(body, cursor_pos=len(body))
    assert written.ok is True
    assert written.truncated is True
    assert written.reason or written.notes, "截断要留下能显示出来的说明"

    read = store.read()
    assert read.state == draft_mod.READ_OK
    assert read.draft.truncated is True
    assert read.draft.text and body.startswith(read.draft.text), "留下的必须是原文前缀"
    assert len(read.draft.text.encode("utf-8")) <= draft_mod.MAX_DRAFT_TEXT_BYTES
    assert store.path.stat().st_size <= draft_mod.MAX_DRAFT_FILE_BYTES
    assert read.draft.cursor_pos <= len(read.draft.text), "光标要夹进留下的那段里"


def test_the_draft_text_budget_leaves_room_under_the_file_cap(tmp_path):
    """正文预算 + JSON 骨架必须塞得进 `_supplement_write` 的单文件上限。"""
    assert draft_mod.MAX_DRAFT_TEXT_BYTES + 64 * 1024 <= draft_mod.MAX_DRAFT_FILE_BYTES
    assert draft_mod.MAX_DRAFT_FILE_BYTES == turn_journal.MAX_SUPPLEMENT_FILE_BYTES


# ------------------------------------------------------------------ 禁用
def test_a_store_without_a_directory_is_disabled_and_writes_nothing(tmp_path):
    class _NoDir:
        dir = ""
        instance_id = ""
    store = draft_mod.DraftStore(_NoDir(), "session-1")
    assert store.enabled is False
    assert store.read().state == draft_mod.READ_DISABLED
    written = store.write("x", cursor_pos=1)
    assert written.ok is False and written.reason


# ------------------------------------------------------------------ 失败原因的措辞边界
def test_every_write_failure_reason_is_a_clause_and_never_repeats_the_state_word(tmp_path,
                                                                               monkeypatch):
    """``DraftWrite.reason`` 只回答**为什么**，状态词由 `terminal_report` 加一次。

    旧账「`_draft_problem` 自重复」：两条 reason 自身以「草稿没能保存…」/「草稿没能
    写盘…」开头，面板 `draft_failed_text()` 又套一层状态词与冒号 ⇒ 用户看到
    `草稿没能保存：没有可用的助手目录：草稿没能保存（…）`：两次状态词、两个冒号。

    修法不在面板那一层裁字符串（那要靠猜前缀，等于第二份真相），而是把边界划清：
    store 给**原因从句**，句子骨架仍然只有 `terminal_report._draft_failed_line` 一处。
    这条用例就是那条边界的机器判据 —— 三条失败出口（通道不可用 / 写盘被拒 / 清不掉旧
    草稿）一个都不许自带状态词或第二个冒号。
    """
    from pet.assistant import terminal_report as report_mod

    class _NoDir:
        dir = ""
        instance_id = ""

    disabled = draft_mod.DraftStore(_NoDir(), "session-1").write("x", cursor_pos=1)

    unwritable_store, _cfg, _sid = _store(tmp_path, name="unwritable")
    unwritable_store.path.parent.parent.mkdir(parents=True, exist_ok=True)
    unwritable_store.path.parent.write_bytes(b"not a directory")
    unwritable = unwritable_store.write("x")

    clear_failed_store, _cfg2, _sid2 = _store(tmp_path, name="clear")
    assert clear_failed_store.write("打了一半").ok is True

    def boom(_self):
        raise OSError("目录不可写")

    monkeypatch.setattr(Path, "unlink", boom)
    clear_failed = clear_failed_store.clear()
    monkeypatch.undo()

    for written in (disabled, unwritable, clear_failed):
        assert written.ok is False and written.reason, written
        assert report_mod.DRAFT_FAILED_STATE not in written.reason, (
            f"原因里自带状态词，面板会再说一遍：{written.reason!r}")
        assert "：" not in written.reason, (
            f"原因是**从句**，拼接冒号归 `terminal_report`：{written.reason!r}")


# ------------------------------------------------------------------ Harness 分支草稿归属清理
def _online(seed: str) -> str:
    return "session:" + seed * 24


def _branch_draft(cfg, owner_session, branch, text):
    key = ComposerOwner(owner_session, branch).draft_key
    store = draft_mod.DraftStore(
        cfg, key, owner_session_id=owner_session, branch_id=branch)
    written = store.write(text, cursor_pos=len(text))
    assert written.ok and written.saved, written
    return key, store


def test_a_branch_draft_records_its_owner_and_branch_without_changing_the_file_key(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    owner = _online("a")
    key, store = _branch_draft(cfg, owner, "branch:main", "A 主分支")
    assert store.path is not None and store.path.name == f"{key}.json"
    assert store.read().draft.text == "A 主分支"
    index = draft_mod.owner_index_path(cfg, owner)
    assert index is not None and index.is_file()
    body = json.loads(index.read_text(encoding="utf-8"))
    assert body["owner_session_id"] == owner
    assert body["entries"]["branch:main"] == key


def test_clearing_one_online_session_removes_all_its_branch_drafts_and_keeps_others(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    a = _online("a")
    b = _online("b")
    a_main_key, _ = _branch_draft(cfg, a, "branch:main", "A 主分支")
    a_fork_key, _ = _branch_draft(cfg, a, "branch:fork-1", "A 分支")
    b_main_key, _ = _branch_draft(cfg, b, "branch:main", "B 主分支")
    legacy = draft_mod.DraftStore(cfg, "legacy-local-p")
    assert legacy.write("旧引擎本地草稿", cursor_pos=3).saved is True

    a_main = draft_mod.draft_path(cfg, a_main_key)
    a_fork = draft_mod.draft_path(cfg, a_fork_key)
    b_main = draft_mod.draft_path(cfg, b_main_key)
    assert a_main.is_file() and a_fork.is_file() and b_main.is_file()
    assert legacy.path.is_file()

    first = draft_mod.clear_session_drafts(cfg, a)
    assert first.ok is True and first.removed == 2, first
    assert set(first.removed_keys) == {a_main_key, a_fork_key}
    assert first.index_state == draft_mod.READ_OK
    assert not a_main.exists() and not a_fork.exists()
    assert b_main.is_file(), "别的线上会话的草稿不许动"
    assert legacy.path.is_file(), "无法可靠归属到 A/B 的旧本地 P 草稿不许动"
    assert draft_mod.DraftStore(cfg, b_main_key).read().draft.text == "B 主分支"
    assert legacy.read().draft.text == "旧引擎本地草稿"

    again = draft_mod.clear_session_drafts(cfg, a)
    assert again.ok is True and again.removed == 0, again
    assert again.index_state == draft_mod.READ_MISSING
    assert b_main.is_file() and legacy.path.is_file()

    second = draft_mod.clear_session_drafts(cfg, b)
    assert second.ok is True and second.removed == 1, second
    assert second.removed_keys == (b_main_key,)
    assert not b_main.exists()
    assert legacy.path.is_file()

    repeat_b = draft_mod.clear_session_drafts(cfg, b)
    assert repeat_b.ok is True and repeat_b.removed == 0, repeat_b


def test_clearing_without_an_owner_index_never_scans_or_guesses_branch_keys(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    a = _online("a")
    _a_key, a_store = _branch_draft(cfg, a, "branch:main", "A 主分支")
    index = draft_mod.owner_index_path(cfg, a)
    assert index is not None and index.is_file()
    index.unlink()

    lookalike = draft_mod.DraftStore(cfg, "f" * 64)
    assert lookalike.write("同目录里另一份哈希草稿", cursor_pos=2).saved is True
    before = a_store.path.read_bytes()

    result = draft_mod.clear_session_drafts(cfg, a)
    assert result.ok is True, result
    assert result.removed == 0
    assert result.index_state == draft_mod.READ_MISSING
    assert a_store.path.read_bytes() == before, "没有索引时不许靠扫描文件猜归属并删除"
    assert lookalike.path.is_file()
    assert not index.exists()


def test_a_corrupt_owner_index_deletes_nothing_and_is_preserved(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    a = _online("a")
    _a_key, a_store = _branch_draft(cfg, a, "branch:main", "A 主分支")
    index = draft_mod.owner_index_path(cfg, a)
    assert index is not None and index.is_file()
    index.write_text("{ 不是 json", encoding="utf-8")

    result = draft_mod.clear_session_drafts(cfg, a)
    assert result.ok is False
    assert result.removed == 0 and result.failed_keys == ()
    assert result.index_state == draft_mod.READ_CORRUPT
    assert a_store.path.is_file(), "索引坏了不许当空索引去删任何草稿"
    assert index.read_text(encoding="utf-8") == "{ 不是 json"


def test_an_index_for_another_owner_is_not_trusted(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    a = _online("a")
    b = _online("b")
    _a_key, a_store = _branch_draft(cfg, a, "branch:main", "A 主分支")
    index = draft_mod.owner_index_path(cfg, a)
    assert index is not None and index.is_file()
    body = json.loads(index.read_text(encoding="utf-8"))
    body["owner_session_id"] = b
    index.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")

    result = draft_mod.clear_session_drafts(cfg, a)
    assert result.ok is False
    assert result.removed == 0
    assert result.index_state == draft_mod.READ_UNSUPPORTED
    assert a_store.path.is_file()


def _write_owner_index(cfg, owner, entries):
    index = draft_mod.owner_index_path(cfg, owner)
    assert index is not None
    index.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "version": draft_mod.OWNER_INDEX_VERSION,
        "owner_session_id": owner,
        "entries": entries,
    }
    index.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return index, index.read_bytes()


@pytest.mark.parametrize("bad_case", ["other-owner-key", "legacy-local-key",
                                      "empty-branch", "mixed-valid-invalid"])
def test_owner_index_entries_must_match_composer_owner_before_any_delete(tmp_path,
                                                                        bad_case):
    cfg = Config(base=tmp_path / bad_case)
    a = _online("a")
    b = _online("b")
    a_key, a_store = _branch_draft(cfg, a, "branch:main", "A 主分支")
    b_key, b_store = _branch_draft(cfg, b, "branch:main", "B 主分支")
    legacy = draft_mod.DraftStore(cfg, "legacy-local-p")
    assert legacy.write("旧引擎本地草稿", cursor_pos=3).saved is True

    if bad_case == "other-owner-key":
        entries = {"branch:main": b_key}
        victims = [b_store]
    elif bad_case == "legacy-local-key":
        entries = {"branch:main": legacy.session_id}
        victims = [legacy]
    elif bad_case == "empty-branch":
        entries = {"": a_key}
        victims = [a_store]
    else:
        entries = {"branch:main": a_key, "branch:fork-1": b_key}
        victims = [a_store, b_store]
    # 索引头完全正确（version + owner_session_id 都对），只有条目本身不可信。
    index, before = _write_owner_index(cfg, a, entries)

    result = draft_mod.clear_session_drafts(cfg, a)

    assert result.ok is False, result
    assert result.removed == 0, result
    assert result.index_state == draft_mod.READ_CORRUPT
    assert index.read_bytes() == before, "不可信索引必须原样保留作为证据"
    for store in victims:
        assert store.path.is_file(), f"{bad_case}：错属/混排条目触发了删除"
    assert legacy.path.is_file()


@pytest.mark.parametrize("damage", ["invalid-json", "unsupported-version",
                                    "wrong-owner-header", "wrong-entry"])
def test_a_broken_owner_index_fails_closed_on_write_and_later_clear(tmp_path, damage):
    cfg = Config(base=tmp_path / damage)
    a = _online("a")
    b = _online("b")
    a_key, a_store = _branch_draft(cfg, a, "branch:main", "A 主分支")
    b_key, b_store = _branch_draft(cfg, b, "branch:main", "B 主分支")
    index = draft_mod.owner_index_path(cfg, a)
    assert index is not None and index.is_file()
    if damage == "invalid-json":
        index.write_text("{ 不是 json", encoding="utf-8")
    elif damage == "unsupported-version":
        body = json.loads(index.read_text(encoding="utf-8"))
        body["version"] = 99
        index.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    elif damage == "wrong-owner-header":
        body = json.loads(index.read_text(encoding="utf-8"))
        body["owner_session_id"] = b
        index.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    else:
        index.write_text(json.dumps({
            "version": draft_mod.OWNER_INDEX_VERSION,
            "owner_session_id": a,
            "entries": {"branch:main": b_key},
        }, ensure_ascii=False), encoding="utf-8")
    broken = index.read_bytes()

    fork_branch = "branch:fork-1"
    fork_key = ComposerOwner(a, fork_branch).draft_key
    fork = draft_mod.DraftStore(cfg, fork_key, owner_session_id=a, branch_id=fork_branch)
    written = fork.write("A 分支正文", cursor_pos=6)

    assert written.ok is True and written.saved is True, "正文本身必须照常保存"
    assert fork.read().state == draft_mod.READ_OK
    assert fork.read().draft.text == "A 分支正文"
    assert written.notes and any("正文" in note and "索引" in note
                                 for note in written.notes), written.notes
    assert index.read_bytes() == broken, "坏索引不能被静默重建覆盖"

    result = draft_mod.clear_session_drafts(cfg, a)
    assert result.ok is False, result
    assert result.removed == 0
    assert result.index_state in (draft_mod.READ_CORRUPT, draft_mod.READ_UNSUPPORTED)
    assert a_store.path.is_file() and fork.path.is_file() and b_store.path.is_file()
    assert index.read_bytes() == broken


def test_a_missing_owner_index_is_created_normally_by_a_branch_write(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    a = _online("a")
    index = draft_mod.owner_index_path(cfg, a)
    assert index is not None and not index.exists()
    key, store = _branch_draft(cfg, a, "branch:main", "A 主分支")
    assert index.is_file()
    body = json.loads(index.read_text(encoding="utf-8"))
    assert body["entries"] == {"branch:main": key}
    assert store.read().draft.text == "A 主分支"

    result = draft_mod.clear_session_drafts(cfg, a)
    assert result.ok is True and result.removed == 1
    assert result.removed_keys == (key,)
    assert not store.path.exists() and not index.exists()


# ------------------------------------------------------------------ UTF-16 坐标（Qt cursor）
def test_the_cursor_round_trips_in_qt_utf16_code_units(tmp_path):
    """Qt 的 cursor.position() 是 UTF-16 code units；草稿存取必须用同一把尺子。"""
    store, _cfg, _sid = _store(tmp_path)
    for text, cursor in (("甲🐟", 3), ("🐟甲", 3), ("🐟甲", 2), ("中文", 2)):
        written = store.write(text, cursor_pos=cursor)
        assert written.ok is True and written.cursor_pos == cursor, (text, cursor)
        read = store.read()
        assert read.draft.text == text
        assert read.draft.cursor_pos == cursor, (text, cursor)


def test_a_cursor_inside_a_surrogate_pair_is_clamped_to_a_boundary(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    store.write("甲🐟", cursor_pos=2)  # 🐟 占 UTF-16 的 1..3，2 是代理对中间
    assert store.read().draft.cursor_pos == 1
    store.write("甲🐟", cursor_pos=99)
    assert store.read().draft.cursor_pos == 3
    store.write("甲🐟", cursor_pos="坏值")
    assert store.read().draft.cursor_pos == 0


def test_a_utf8_truncated_draft_keeps_whole_fish_and_clamps_cursor_in_utf16(tmp_path):
    store, _cfg, _sid = _store(tmp_path)
    keep = draft_mod.MAX_DRAFT_TEXT_BYTES // 4
    body = "🐟" * (keep + 1)
    written = store.write(body, cursor_pos=2 * len(body))
    assert written.truncated is True
    read = store.read()
    assert read.draft.truncated is True
    assert read.draft.text == "🐟" * keep
    assert read.draft.cursor_pos == 2 * keep, "截断后光标应夹到所留正文的 UTF-16 末尾"
