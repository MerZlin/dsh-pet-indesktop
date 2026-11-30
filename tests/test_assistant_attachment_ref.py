# -*- coding: utf-8 -*-
"""B1a 附件有界引用合同（`pet/assistant/attachment_ref.py`）。

这一层是**纯逻辑**：只读磁盘算指纹、只做判定，不弹窗、不写盘、不联网、不开线程。
面板侧的接线（落账本、重试闸门）在 `test_assistant_attachment_retry.py` 里钉；
文件末尾那一段是**账本**（`attachment_store`）自己的有界纪律——它也只用 tmp 目录，
不需要窗口。

四条硬要求：

1. 指纹必须真的看得出内容变了（同路径不同内容 → `CHANGED`）；
2. 源文件不在 / 快照被清扫 / 读不了都要说成 `MISSING`，并给出**带文件名**的人话原因；
3. 旧形状 `{name, path}`（没有 digest）不许被当成"验过了"：它是 `UNVERIFIABLE`；
4. dict 往返必须无损（否则持久化的账本自己会漂）。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from pet.assistant import attachment_ref as ref_mod  # noqa: E402
from pet.assistant import attachment_store as store_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn_journal  # noqa: E402
from pet.chat import attachments as chat_attachments  # noqa: E402
from pet.config import Config  # noqa: E402


# ------------------------------------------------------------------ classify
def test_classify_uses_the_same_extension_table_as_the_attachment_tray():
    """两份口径不许漂：引用合同与附件托盘说的是同一件事。"""
    samples = [
        "a.txt", "a.md", "a.json", "a.csv", "a.py", "a.log", "a.yaml", "a.yml",
        "a.xml", "a.docx", "a.png", "a.jpg", "a.jpeg", "a.webp", "a.gif", "a.zip",
        "a.bin", "noext", "a.PNG", "a.DOCX", "a.TXT",
    ]
    for name in samples:
        kind = ref_mod.classify(name)
        path = Path(name)
        if chat_attachments.attachment_is_image(path):
            assert kind == ref_mod.KIND_IMAGE, name
        elif chat_attachments.attachment_is_docx(path):
            assert kind == ref_mod.KIND_DOCX, name
        elif chat_attachments.attachment_is_text(path):
            assert kind == ref_mod.KIND_TEXT, name
        else:
            assert kind == ref_mod.KIND_OTHER, name


def test_classify_accepts_a_ref_a_path_and_a_bare_name():
    first = ref_mod.AttachmentRef(name="截图.PNG")
    assert ref_mod.classify(first) == ref_mod.KIND_IMAGE
    assert ref_mod.classify("C:/tmp/会议记录.docx") == ref_mod.KIND_DOCX
    assert ref_mod.classify("笔记.md") == ref_mod.KIND_TEXT
    assert ref_mod.classify("") == ref_mod.KIND_OTHER


# ------------------------------------------------------------------ digest_of
def test_digest_is_stable_and_matches_sha256_of_the_content(tmp_path):
    doc = tmp_path / "a.txt"
    doc.write_bytes(b"abc")
    expected = hashlib.sha256(b"abc").hexdigest()
    assert ref_mod.digest_of(doc) == expected
    assert ref_mod.digest_of(doc) == expected, "同一个文件两次结果必须一致"


def test_digest_sees_a_content_change_at_the_same_path(tmp_path):
    doc = tmp_path / "a.txt"
    doc.write_bytes(b"v1")
    first = ref_mod.digest_of(doc)
    doc.write_bytes(b"v2")
    assert ref_mod.digest_of(doc) != first


def test_digest_of_a_missing_or_unreadable_path_is_empty(tmp_path):
    assert ref_mod.digest_of(tmp_path / "nope.txt") == ""
    assert ref_mod.digest_of("") == ""
    # 目录不是文件：算不出来就必须说"算不出来"，不许返回一个看起来像指纹的值
    assert ref_mod.digest_of(tmp_path) == ""


def test_digest_streams_in_chunks_instead_of_reading_the_whole_file(tmp_path):
    """大文件按块算：内存里不会有 20MB 的整份内容（上限策略见报告）。"""
    doc = tmp_path / "big.bin"
    doc.write_bytes(b"x" * (3 * 1024 * 1024 + 7))
    assert ref_mod.digest_of(doc) == hashlib.sha256(doc.read_bytes()).hexdigest()


def test_a_file_over_the_limit_is_digested_as_a_bounded_partial_fingerprint(tmp_path):
    """超上限只算前 `limit` 字节，并把**总大小**混进指纹（增长/缩短一定看得出来）。"""
    head = b"h" * 4096
    small = tmp_path / "small.bin"
    small.write_bytes(head)
    big = tmp_path / "big.bin"
    big.write_bytes(head + b"t" * 4096)
    limit = 4096
    assert not ref_mod.digest_of(small, limit=limit).startswith("partial-")
    partial = ref_mod.digest_of(big, limit=limit)
    assert partial.startswith("partial-")
    assert str(len(head) + 4096) in partial, "总大小必须能在指纹里区分开"
    assert partial != ref_mod.digest_of(small, limit=limit)
    # 有界策略的代价：同样的头、同样的总大小、只有尾部不同 → 看不出来。
    # 附件托盘的上限（单图 10MB / 文本 20 万字符 / docx 20MB）之内永远走全量指纹。
    twin = tmp_path / "twin.bin"
    twin.write_bytes(head + b"u" * 4096)
    assert ref_mod.digest_of(twin, limit=limit) == partial


# ------------------------------------------------------------------ make_ref / 序列化
def test_make_ref_records_kind_digest_size_and_the_source_path(tmp_path):
    doc = tmp_path / "会议记录.txt"
    doc.write_text("第三季度预算：先砍一半。", encoding="utf-8")
    ref = ref_mod.make_ref(doc)
    assert ref.name == "会议记录.txt"
    assert ref.kind == ref_mod.KIND_TEXT
    assert ref.path == str(doc)
    assert ref.stored_path == "" and ref.transient is False
    assert ref.size == doc.stat().st_size
    assert ref.digest == hashlib.sha256(doc.read_bytes()).hexdigest()
    assert ref.legacy is False


def test_dict_round_trip_is_lossless_for_every_shape():
    matrix = [
        ref_mod.AttachmentRef(),
        ref_mod.AttachmentRef(
            name="a.txt", kind=ref_mod.KIND_TEXT, digest="deadbeef",
            path="C:/x/a.txt", size=3),
        ref_mod.AttachmentRef(
            name="paste-1.png", kind=ref_mod.KIND_IMAGE, digest="cafe",
            stored_path="C:/d/1/paste-1.png", transient=True, size=9),
        ref_mod.AttachmentRef(name="旧.txt", kind=ref_mod.KIND_TEXT, path="C:/x/旧.txt",
                              legacy=True),
    ]
    for ref in matrix:
        restored = ref_mod.AttachmentRef.from_dict(ref.to_dict())
        assert restored == ref, ref
        # 连 json 一轮也要无损（账本落盘走的就是这条）
        again = ref_mod.AttachmentRef.from_dict(json.loads(json.dumps(ref.to_dict())))
        assert again == ref


def test_an_old_shape_record_is_read_as_legacy_with_an_inferred_kind():
    """旧形状 `{name, path}`：读得进来、digest 空、kind 按后缀推断、明确标 legacy。"""
    ref = ref_mod.AttachmentRef.from_dict({"name": "报告.docx", "path": "C:/x/报告.docx"})
    assert ref.name == "报告.docx"
    assert ref.path == "C:/x/报告.docx"
    assert ref.digest == ""
    assert ref.kind == ref_mod.KIND_DOCX
    assert ref.legacy is True
    assert ref.transient is False and ref.stored_path == ""


def test_from_dict_tolerates_garbage_without_inventing_a_fingerprint():
    for raw in (None, {}, {"name": 5}, {"path": None}, [], "x"):
        ref = ref_mod.AttachmentRef.from_dict(raw)
        assert isinstance(ref, ref_mod.AttachmentRef)
        assert ref.digest == ""
        assert ref.legacy is True
    assert ref_mod.AttachmentRef.from_dict({"name": "a.txt", "digest": "  "}).digest == ""


# ------------------------------------------------------------------ resolve
def _ref_for(path, *, limit=ref_mod.ATTACHMENT_DIGEST_LIMIT_BYTES):
    return ref_mod.make_ref(path, limit=limit)


def test_resolve_ok_original_when_the_source_is_still_the_same(tmp_path):
    doc = tmp_path / "a.txt"
    doc.write_text("同样的一句话", encoding="utf-8")
    result = ref_mod.resolve(_ref_for(doc))
    assert result.status == ref_mod.OK_ORIGINAL
    assert result.ok is True
    assert result.path == str(doc)
    assert result.reason


def test_resolve_missing_when_the_source_file_was_deleted(tmp_path):
    doc = tmp_path / "数据.csv"
    doc.write_text("a,b\n", encoding="utf-8")
    ref = _ref_for(doc)
    doc.unlink()
    result = ref_mod.resolve(ref)
    assert result.status == ref_mod.MISSING
    assert "数据.csv" in result.reason, "原因里必须有文件名"
    assert result.path == ""


def test_resolve_changed_when_the_source_content_changed_at_the_same_path(tmp_path):
    doc = tmp_path / "预算.txt"
    doc.write_text("先砍一半", encoding="utf-8")
    ref = _ref_for(doc)
    doc.write_text("不砍了，全给", encoding="utf-8")
    result = ref_mod.resolve(ref)
    assert result.status == ref_mod.CHANGED
    assert "预算.txt" in result.reason
    assert result.path == "", "变了的内容不许被当成可以重试的输入"


def test_resolve_missing_when_a_transient_snapshot_was_swept(tmp_path):
    snapshot = tmp_path / "paste-1.png"
    snapshot.write_bytes(b"\x89PNG\r\n\x1a\n")
    ref = ref_mod.AttachmentRef(
        name="paste-1.png", kind=ref_mod.KIND_IMAGE,
        digest=ref_mod.digest_of(snapshot), stored_path=str(snapshot),
        transient=True, size=snapshot.stat().st_size)
    assert ref_mod.resolve(ref).status == ref_mod.OK_ORIGINAL
    assert ref_mod.resolve(ref).path == str(snapshot), "剪贴板图只能靠快照重试"
    snapshot.unlink()
    swept = ref_mod.resolve(ref)
    assert swept.status == ref_mod.MISSING
    assert "paste-1.png" in swept.reason


def test_resolve_changed_when_the_snapshot_itself_was_rewritten(tmp_path):
    snapshot = tmp_path / "paste-2.png"
    snapshot.write_bytes(b"one")
    ref = ref_mod.AttachmentRef(
        name="paste-2.png", kind=ref_mod.KIND_IMAGE,
        digest=ref_mod.digest_of(snapshot), stored_path=str(snapshot), transient=True)
    snapshot.write_bytes(b"two")
    assert ref_mod.resolve(ref).status == ref_mod.CHANGED


def test_resolve_missing_when_the_ref_has_no_path_at_all():
    result = ref_mod.resolve(ref_mod.AttachmentRef(name="a.txt"))
    assert result.status == ref_mod.MISSING
    assert "a.txt" in result.reason


def test_a_legacy_ref_is_unverifiable_not_ok(tmp_path):
    """旧记录没有指纹：文件在也不能说"还是原来那份"。"""
    doc = tmp_path / "旧.txt"
    doc.write_text("随便什么", encoding="utf-8")
    ref = ref_mod.AttachmentRef.from_dict({"name": "旧.txt", "path": str(doc)})
    result = ref_mod.resolve(ref)
    assert result.status == ref_mod.UNVERIFIABLE
    assert "旧.txt" in result.reason
    assert result.ok is False


def test_a_legacy_ref_whose_file_is_gone_is_missing_not_unverifiable(tmp_path):
    ref = ref_mod.AttachmentRef.from_dict({"name": "没了.txt", "path": str(tmp_path / "x.txt")})
    assert ref_mod.resolve(ref).status == ref_mod.MISSING


def test_resolve_is_pure_it_writes_nothing(tmp_path):
    doc = tmp_path / "a.txt"
    doc.write_text("内容", encoding="utf-8")
    ref = _ref_for(doc)
    snapshot = tmp_path / "paste-3.png"
    snapshot.write_bytes(b"png")
    transient = ref_mod.AttachmentRef(
        name="paste-3.png", kind=ref_mod.KIND_IMAGE,
        digest=ref_mod.digest_of(snapshot), stored_path=str(snapshot), transient=True)

    def _snapshot_state():
        state = {}
        for entry in sorted(tmp_path.rglob("*")):
            stat = entry.stat()
            state[str(entry.relative_to(tmp_path))] = (
                stat.st_size, stat.st_mtime_ns, entry.is_dir())
        return state

    before = _snapshot_state()
    for _ in range(3):
        ref_mod.resolve(ref)
        ref_mod.resolve(transient)
        ref_mod.resolve(ref_mod.AttachmentRef(name="x.txt"))
    assert _snapshot_state() == before, "resolve 不许写盘（连临时文件都不许留）"


def test_resolve_accepts_a_plain_dict_like_the_one_on_disk(tmp_path):
    doc = tmp_path / "a.txt"
    doc.write_text("x", encoding="utf-8")
    raw = _ref_for(doc).to_dict()
    assert ref_mod.resolve(raw).status == ref_mod.OK_ORIGINAL


def test_retry_path_prefers_the_snapshot_for_transient_refs(tmp_path):
    snapshot = tmp_path / "paste-4.png"
    snapshot.write_bytes(b"png")
    transient = ref_mod.AttachmentRef(
        name="paste-4.png", digest="x", stored_path=str(snapshot), transient=True)
    assert transient.retry_path() == str(snapshot)
    plain = ref_mod.AttachmentRef(name="a.txt", path="C:/x/a.txt")
    assert plain.retry_path() == "C:/x/a.txt"


def test_the_resolve_conclusions_are_a_closed_set():
    assert ref_mod.STATUSES == (
        ref_mod.OK_ORIGINAL, ref_mod.CHANGED, ref_mod.MISSING, ref_mod.UNVERIFIABLE)
    # 三种「可以重试的结论」只有一种：其余三种一律拒绝（面板侧闸门据此判）
    assert [status for status in ref_mod.STATUSES
            if ref_mod.ResolveResult(status).ok] == [ref_mod.OK_ORIGINAL]


@pytest.mark.parametrize("name", ["a.txt", "b.docx", "c.png"])
def test_make_ref_of_a_deleted_file_still_yields_a_usable_ref(tmp_path, name):
    """瞬时的 IO 抖动不该让记账抛异常：算不出指纹就记空串（→ 不可验证）。"""
    missing = tmp_path / name
    ref = ref_mod.make_ref(missing)
    assert ref.name == name and ref.digest == "" and ref.size == 0
    assert ref_mod.resolve(ref).status == ref_mod.MISSING

# ------------------------------------------------------------------ 账本的有界纪律
def _ledger_with_tmp_config(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    session = asst_session.new_session(cfg)
    return store_mod.AttachmentLedger(cfg, session.session_id)


def _fake_clipboard_png(name: str) -> Path:
    """在**真正的剪贴板缓存目录**里放一张假图（只有那里才算"我们自己的临时文件"）。"""
    path = chat_attachments.clipboard_image_dir() / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    return path


def test_the_ledger_is_bounded_and_evicted_turns_lose_their_snapshots(tmp_path):
    ledger = _ledger_with_tmp_config(tmp_path)
    doc = tmp_path / "a.txt"
    doc.write_text("x", encoding="utf-8")
    made = _fake_clipboard_png("paste-b1a-bound-0.png")
    try:
        first = ledger.record(turn_id="t0", text="t",
                             display_text="t\n\n附件：" + made.name, paths=[made])
        assert first.accepted and first.count == 1
        oldest = Path(json.loads(ledger.path.read_text(encoding="utf-8"))
                      ["turns"][0]["refs"][0]["stored_path"])
        assert oldest.is_file()

        for index in range(1, store_mod.MAX_TURN_RECORDS + 2):
            ledger.record(turn_id=f"t{index}", text="t",
                          display_text=f"t{index}\n\n附件：a.txt", paths=[doc])

        turns = ledger.turns()
        assert len(turns) == store_mod.MAX_TURN_RECORDS, "账本必须是有界的"
        assert turns[0].turn_id == "t2", "最旧的先走"
        assert not oldest.exists(), "被淘汰轮次的快照要一起收掉"
        # 只有 t0 有快照（其余是普通文本附件，只存引用），它走了目录就该空
        assert [entry.name for entry in ledger.files_root.iterdir()] == []
    finally:
        made.unlink(missing_ok=True)


def test_a_failed_write_keeps_the_snapshots_of_the_records_still_on_disk(tmp_path, monkeypatch):
    """写失败时只收掉这一轮自己的副本；已有记录的快照一个都不许动。"""
    ledger = _ledger_with_tmp_config(tmp_path)
    made = _fake_clipboard_png("paste-b1a-keep-0.png")
    try:
        assert ledger.record(turn_id="keep", text="t",
                             display_text="t\n\n附件：" + made.name,
                             paths=[made]).accepted
        kept = Path(json.loads(ledger.path.read_text(encoding="utf-8"))
                    ["turns"][0]["refs"][0]["stored_path"])
        assert kept.is_file()

        monkeypatch.setattr(turn_journal, "_supplement_write", lambda *a, **k: False)
        failed = ledger.record(turn_id="boom", text="t",
                               display_text="t\n\n附件：" + made.name, paths=[made])
        assert failed.accepted is False and failed.code == "ledger_write_failed"
        assert "无法沿用" in failed.reason
        assert kept.is_file(), "写失败不许把还有效的记录的快照收掉"
        assert not (ledger.files_root / "boom").exists(), "这一轮自己的副本要回滚"
        assert [turn.turn_id for turn in ledger.turns()] == ["keep"]
    finally:
        made.unlink(missing_ok=True)


def test_pruning_never_leaves_the_ledgers_own_directory(tmp_path):
    """收快照只认我们自己目录下、不是链接的子目录；别的东西一个都不碰。"""
    ledger = _ledger_with_tmp_config(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "important.txt").write_text("别动我", encoding="utf-8")
    ledger.files_root.mkdir(parents=True, exist_ok=True)
    (ledger.files_root / "stale").mkdir()
    (ledger.files_root / "stale" / "x.png").write_bytes(b"x")
    (ledger.files_root / "keep-me").mkdir()
    stray = ledger.files_root / "not-a-dir.txt"
    stray.write_text("我是文件", encoding="utf-8")

    ledger._prune_snapshots(keep=("keep-me",))

    assert not (ledger.files_root / "stale").exists()
    assert (ledger.files_root / "keep-me").is_dir()
    assert stray.is_file(), "同类目录之外的东西不许动"
    assert (outside / "important.txt").is_file()


def test_the_ledger_path_is_per_session_and_sits_next_to_the_journal(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    first = asst_session.new_session(cfg)
    second = asst_session.new_session(cfg)
    one = store_mod.ledger_path(cfg, first.session_id)
    two = store_mod.ledger_path(cfg, second.session_id)
    assert one != two and one.name == f"{first.session_id}.json"
    assert one.parent.parent == turn_journal.journal_dir(cfg, first.session_id).parent.parent
    # 非助手命名空间 / 非法会话 id：给不出路径（不是"换个地方写"）
    assert store_mod.ledger_path(cfg, first.session_id, character_id="someone") is None
    assert store_mod.ledger_path(cfg, "../../etc") is None


def test_a_corrupt_ledger_is_never_overwritten(tmp_path):
    ledger = _ledger_with_tmp_config(tmp_path)
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    ledger.path.write_text("{ 不是 json", encoding="utf-8")
    doc = tmp_path / "a.txt"
    doc.write_text("x", encoding="utf-8")

    result = ledger.record(turn_id="t", text="t", display_text="d", paths=[doc])

    assert result.accepted is False and result.code == store_mod.READ_CORRUPT
    assert ledger.path.read_text(encoding="utf-8") == "{ 不是 json", "读不懂就保留原文件"
