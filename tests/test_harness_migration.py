# -*- coding: utf-8 -*-
"""旧 4.5 sessions/journal/jobs → Harness 导入束（`pet.assistant.harness_migration`）。

这一族盯的是**迁移本身不能撒谎**，而不是"字段齐不齐"：

1. **源只读**：一次迁移前后，源树的每个文件（路径 / 大小 / mtime / 摘要）逐字节相同；
   损坏文件也照样留在原地（拒绝记录进束，原始字节进 blob）。
2. **确定性 + 幂等**：同一份源跑两次 → `bundleId` 相同、`records.ndjson` 逐字节相同、
   第二次一个字节都不写（连 mtime 都不动）；dry-run 不创建输出目录。
3. **不伪造 Harness 事实**：旧 journal 不记工具参数/效果类/验证证据，所以那些意图必须
   是 `blocked` 并逐条列出 `missing`；能如实填的（交付、失败/取消终态、工具结果）才是
   `mint`。`completed` 没有 `verificationId` 就**不**产出 `turn_terminal`。
4. **跨会话不串**：文件名与会话 id 不符 → 拒绝；同一 message id 出现在两个会话里 → 两条
   记录，不合并。
5. **未知字段不丢**：未知顶层键/未知事件种类/未知任务行键都进 `manifest.unknowns`，
   原始文件逐字节进 blob。
6. **与旧读侧同一结论**：`fold` 直接复用 `turn_journal.load_turn`，"运行中"的任务行
   结论与 `jobs.JobRegistry` 读回来的一致（不另写一套判据）。

夹具全部由**真实写入器**产出（`SessionStore` / `TurnJournal` / `JobRegistry`），
不是手抄的假 JSON；只有"坏输入"才手写字节。数据根在 `tmp_path` 下，不读真实用户目录。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from pet.assistant import harness_migration as mig
from pet.assistant import jobs as jobs_mod
from pet.assistant import session as asst_session
from pet.assistant import turn_journal as journal_mod
from pet.assistant.namespace import ASSISTANT_NAMESPACE
from pet.chat.models import ChatMessage, ChatSession, utc_now
from pet.chat.session_store import reset_writers_for_tests

REPO_ROOT = Path(__file__).resolve().parents[1]
#: `events.schema.json::namespacedId` / `reasonCode` 的形状（导入方会按契约校验）。
NAMESPACED = re.compile(r"^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")
REASON_CODE = re.compile(r"^[a-z][a-z0-9_]{2,95}$")


# ---------------------------------------------------------------- 真实写入器夹具
def _cfg(tmp_path, instance_id: str = ""):
    from pet.config import Config

    return Config(base=tmp_path / "data", instance_id=instance_id)


def _assistant_root(cfg) -> Path:
    return asst_session.session_dir(cfg)


def _save_session(cfg, *, messages, provider="deepseek", session_id=None,
                  summary=None, roleplay=None, system_prompt="你是肥鱼"):
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id=provider,
                                       system_prompt=system_prompt)
    if session_id is not None:
        session.session_id = str(session_id)
    for role, text in messages:
        session.messages.append(ChatMessage(role, text))
    if summary:
        session.summary = summary
    if roleplay:
        session.roleplay = roleplay
    assert store.save(session) is True
    assert store.flush(10.0) is True, "会话没落盘，后面的断言都不成立"
    reset_writers_for_tests()
    return session


def _turn(cfg, session, turn_index=0, *, tool=None, cancel=False, open_call=False,
          delivery=True):
    """用真实 `TurnJournal` 写一个回合；返回 (journal, outcome)。"""
    user = session.messages[turn_index]
    journal = journal_mod.TurnJournal(cfg, session_id=session.session_id,
                                      turn_id=user.message_id)
    journal.note_turn_started(source="ui")
    journal.note_model(journal_mod.PHASE_ANSWER, journal_mod.MODEL_STARTED,
                       round=1, provider="deepseek", model="deepseek-chat")
    if cancel:
        journal.note_cancel()
    if tool:
        journal.note_tool_started("call_" + tool, tool)
        if not open_call:
            journal.note_tool_result("call_" + tool, tool, tool != "fs_boom")
    if open_call and not tool:
        journal.note_tool_started("call_orphan", "fs_write")
    journal.note_model(journal_mod.PHASE_ANSWER, journal_mod.MODEL_COMPLETED)
    requested = journal_mod.OUTCOME_STOPPED if cancel else journal_mod.OUTCOME_COMPLETED
    journal.close(requested)
    if delivery:
        journal.confirm_delivery(requested, reply_message_id="reply-1")
    return journal


def _job(cfg, session, *, title="改 20 个文件的日期"):
    registry = jobs_mod.registry_for(cfg, instance_id="")
    job = registry.register(session.session_id, "turn", "background", title=title)
    registry.finish(session.session_id, job.job_id, ok=True, summary="3 个文件已改")
    return job


def _snapshot(root: Path) -> dict:
    """源树指纹：路径 → (大小, mtime, sha256)。迁移不许让任何一项变化。"""
    out = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file():
            info = path.stat()
            out[path.relative_to(root).as_posix()] = (
                info.st_size, info.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest())
    return out


def _records(bundle: Path) -> list:
    text = (bundle / mig.RECORDS_NAME).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _rejects(bundle: Path) -> list:
    text = (bundle / mig.REJECTS_NAME).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _by_kind(records, kind) -> list:
    return [row for row in records if row["kind"] == kind]


def _rich_tree(cfg):
    """一份"真实形状"的旧数据：两个会话 + 三种回合 + 一个任务侧车。"""
    first = _save_session(
        cfg,
        messages=[("user", "把这三个文件里的日期改一下"),
                  ("assistant", "改好了：a.md / b.md / c.md")],
        summary={"text": "用户要求批量改日期", "covered": ["m1"], "updated_at": utc_now()},
        roleplay={"scene_rev": 3, "scene_anchor": "m1"})
    _turn(cfg, first, tool="fs_write")
    second = _save_session(
        cfg, messages=[("user", "这段代码为什么慢"), ("assistant", "因为 O(n^2)")])
    _turn(cfg, second, tool="fs_read")
    _job(cfg, first)
    return first, second


# ---------------------------------------------------------------- 1. 空输入
def test_empty_source_produces_an_empty_but_valid_bundle(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    root.mkdir(parents=True)
    out = tmp_path / "bundle"

    result = mig.build(root, out)

    assert result.importable is True
    assert result.counts[mig.DOMAIN_SESSION]["files"] == 0
    assert result.counts[mig.DOMAIN_JOURNAL]["turns"] == 0
    assert result.counts[mig.DOMAIN_JOB]["files"] == 0
    assert result.counts["records"] == 0
    records = _records(out)
    assert records == []
    manifest = mig.read_manifest(out)
    assert manifest["counts"]["records"] == 0
    assert manifest["generatedAt"] is None
    assert manifest["generatedAtSource"] == "no_source_files"
    verification = mig.verify(out)
    assert verification.ok is True, verification.problems
    assert verification.counts["records"] == 0


def test_a_source_root_that_is_not_the_assistant_namespace_is_refused(tmp_path):
    other = tmp_path / "data" / "sessions" / "some-character"
    other.mkdir(parents=True)
    with pytest.raises(mig.MigrationError) as caught:
        mig.build(other, tmp_path / "bundle")
    assert caught.value.code == "source_not_namespace"


def test_a_missing_source_root_is_refused(tmp_path):
    with pytest.raises(mig.MigrationError) as caught:
        mig.build(tmp_path / "nope" / ASSISTANT_NAMESPACE, tmp_path / "bundle")
    assert caught.value.code == "source_missing"


# ---------------------------------------------------------------- 2. 真实形状 + 只读
def test_real_shape_tree_migrates_and_leaves_the_source_byte_identical(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    first, second = _rich_tree(cfg)
    before = _snapshot(root)
    out = tmp_path / "bundle"

    result = mig.build(root, out)

    assert _snapshot(root) == before, "迁移必须只读源：任何字节/mtime 变化都是事故"
    assert result.counts[mig.DOMAIN_SESSION]["files"] == 2
    assert result.counts[mig.DOMAIN_SESSION]["messages"] == 4
    assert result.counts[mig.DOMAIN_JOURNAL]["turns"] == 2
    assert result.counts[mig.DOMAIN_JOB]["files"] == 1
    assert result.counts[mig.DOMAIN_JOB]["rows"] == 1
    assert mig.verify(out).ok is True

    records = _records(out)
    sessions = _by_kind(records, mig.KIND_SESSION)
    messages = _by_kind(records, mig.KIND_MESSAGE)
    turns = _by_kind(records, mig.KIND_JOURNAL_TURN)
    jobs = _by_kind(records, mig.KIND_JOB)
    assert len(sessions) == 2 and len(messages) == 4 and len(turns) == 2 and len(jobs) == 1
    assert {row["legacy"]["sessionId"] for row in sessions} == {
        first.session_id, second.session_id}
    # 每条的 identity 都落到主干，且全部是契约形状的 namespaced id。
    for row in records:
        identity = row["identity"]
        assert identity["branchId"] == "branch:main"
        assert identity["profileId"] == mig.PROFILE_ID
        assert identity["backendId"] == mig.BACKEND_ID
        for key in ("sessionId", "branchId", "profileId", "backendId"):
            assert NAMESPACED.match(identity[key]), (key, identity[key])
        if "turnId" in identity:
            assert NAMESPACED.match(identity["turnId"])

    # 消息正文进 blob，摘要与正文一致；记录里不含正文本身（束是事实+引用，不是第二份原文）。
    for row in messages:
        blob = (out / mig.BLOBS_DIR_NAME / mig.BLOB_ALGO_DIR
                / row["contentDigest"][len("sha256:"):])
        assert blob.is_file()
        assert row["contentRef"]["blobId"] == f"blob:{row['contentDigest']}"
        assert blob.stat().st_size == row["contentRef"]["totalBytes"]
        assert "content" not in row


def test_the_fold_is_the_same_one_turn_journal_reads(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "跑一下测试"), ("assistant", "通过")])
    _turn(cfg, session, tool="fs_read")
    out = tmp_path / "bundle"

    mig.build(root, out)

    turn = _by_kind(_records(out), mig.KIND_JOURNAL_TURN)[0]
    live = journal_mod.load_turn(cfg, session.session_id, session.messages[0].message_id)
    assert turn["foldUnavailable"] is None
    assert turn["fold"]["terminal"] == live.terminal == journal_mod.OUTCOME_COMPLETED
    assert turn["fold"]["deliveryCommitted"] is True
    assert turn["fold"]["completedTools"] == live.completed_tools == 1
    assert turn["readState"] == live.read_state


def test_an_instance_suffixed_tree_still_folds(tmp_path):
    cfg = _cfg(tmp_path, instance_id="slot-1")
    root = _assistant_root(cfg)
    assert root.parent.name == "sessions-slot-1"
    session = _save_session(cfg, messages=[("user", "你好"), ("assistant", "你好呀")])
    _turn(cfg, session)
    out = tmp_path / "bundle"

    mig.build(root, out)

    turn = _by_kind(_records(out), mig.KIND_JOURNAL_TURN)[0]
    assert turn["foldUnavailable"] is None
    assert turn["readState"] == journal_mod.READ_OK


# ---------------------------------------------------------------- 3. 幂等 + dry-run
def test_second_run_is_byte_identical_and_writes_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _rich_tree(cfg)
    out = tmp_path / "bundle"

    first = mig.build(root, out)
    records_bytes = (out / mig.RECORDS_NAME).read_bytes()
    stamps = {path.name: path.stat().st_mtime_ns for path in out.iterdir()}
    second = mig.build(root, out)

    assert second.bundle_id == first.bundle_id
    assert second.changed is False, "同一份源不该有任何写入"
    assert (out / mig.RECORDS_NAME).read_bytes() == records_bytes
    assert {path.name: path.stat().st_mtime_ns for path in out.iterdir()} == stamps


def test_dry_run_writes_nothing_and_reports_the_same_bundle(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _rich_tree(cfg)
    out = tmp_path / "bundle"

    preview = mig.plan(root, out)

    assert preview.dry_run is True
    assert preview.importable is False, "dry-run 的产物不许被导入"
    assert not out.exists(), "dry-run 连输出目录都不该创建"
    built = mig.build(root, out)
    assert preview.bundle_id == built.bundle_id
    assert preview.counts == built.counts
    assert preview.manifest == built.manifest


def test_a_changed_source_changes_the_bundle_id_and_rewrites(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "第一句"), ("assistant", "好")])
    out = tmp_path / "bundle"
    first = mig.build(root, out)

    session.messages.append(ChatMessage("user", "第二句"))
    store = asst_session.store(cfg)
    store.save(session)
    store.flush(10.0)
    reset_writers_for_tests()
    second = mig.build(root, out)

    assert second.bundle_id != first.bundle_id
    assert second.changed is True
    assert second.counts[mig.DOMAIN_SESSION]["messages"] == 3
    assert mig.verify(out).ok is True


# ---------------------------------------------------------------- 4. 坏输入
def test_corrupt_inputs_are_rejected_preserved_and_still_in_the_bundle(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    good = _save_session(cfg, messages=[("user", "正常会话"), ("assistant", "收到")])
    _turn(cfg, good)

    bad_session = root / "badjson0000000000000000000000000.json"
    bad_session.write_bytes(b'{"session_id": "badjson", "messages": [')
    unsupported_jobs = root / jobs_mod.JOBS_DIR_NAME / "ver9.json"
    unsupported_jobs.parent.mkdir(parents=True, exist_ok=True)
    unsupported_jobs.write_text(
        json.dumps({"version": 9, "jobs": []}), encoding="utf-8")
    oversize = root / journal_mod.JOURNAL_DIR_NAME / good.session_id / "toobig.json"
    oversize.write_bytes(b"x" * (journal_mod.MAX_FILE_BYTES + 1))
    bad_journal = root / journal_mod.JOURNAL_DIR_NAME / good.session_id / "broken.json"
    bad_journal.write_bytes(b"\xff\xfe not json")
    # 行级坏数据：一条坏消息 / 三条坏任务行，只丢那一行，文件其余部分照旧进束。
    row_session = _save_session(cfg, messages=[("user", "行级坏数据"), ("assistant", "好")])
    row_file = root / f"{row_session.session_id}.json"
    row_data = json.loads(row_file.read_text(encoding="utf-8"))
    row_data["messages"].append("这不是一条消息")
    row_file.write_text(json.dumps(row_data, ensure_ascii=False), encoding="utf-8")
    row_jobs = root / jobs_mod.JOBS_DIR_NAME / f"{row_session.session_id}.json"
    row_jobs.parent.mkdir(parents=True, exist_ok=True)
    row_jobs.write_text(json.dumps({
        "version": jobs_mod.VERSION,
        "session": row_session.session_id,
        "jobs": [{"id": "ok-1", "status": "done"}, {"id": "no-status"},
                 {"status": "done"}, "not-a-row"],
    }), encoding="utf-8")
    before = _snapshot(root)
    out = tmp_path / "bundle"

    result = mig.build(root, out)

    assert _snapshot(root) == before, "坏文件也不许被删/改"
    rejects = _rejects(out)
    reasons = {(row["domain"], row["file"]): row["reason"] for row in rejects}
    assert reasons[(mig.DOMAIN_SESSION, bad_session.name)] == mig.REJECT_CORRUPT
    assert reasons[(mig.DOMAIN_JOB, "jobs/ver9.json")] == mig.REJECT_UNSUPPORTED
    assert reasons[(mig.DOMAIN_JOURNAL, f"journal/{good.session_id}/toobig.json")] == \
        mig.REJECT_OVERSIZE
    assert reasons[(mig.DOMAIN_JOURNAL, f"journal/{good.session_id}/broken.json")] == \
        mig.REJECT_CORRUPT
    # 拒绝记录自己也有原始字节引用（"读不懂"≠"束里没有它"）。
    for row in rejects:
        if row["reason"] != mig.REJECT_OVERSIZE:
            assert row["rawRef"]["blobId"].startswith("blob:sha256:")
            assert row["preservedInSource"] is True
    row_rejects = [row for row in rejects if row["reason"] == mig.REJECT_INVALID_ROW]
    assert len(row_rejects) == 3, "缺 id / 缺状态 / 不是对象：三条都得拒绝"
    assert {row.get("row") for row in row_rejects} == {1, 2, 3}
    shape_rejects = [row for row in rejects if row["reason"] == mig.REJECT_INVALID_SHAPE]
    assert [row.get("row") for row in shape_rejects] == [2], (
        "'这不是一条消息' 是行级坏数据，只丢那一行")
    assert result.counts[mig.DOMAIN_JOB]["rowsSkipped"] == 3
    assert result.counts["rejects"] == len(rejects)
    # 每域 rejected 与拒绝记录逐条对账（不是十几条返回路径上各记一次）。
    for domain in mig.DOMAINS:
        assert result.counts[domain]["rejected"] == sum(
            1 for row in rejects if row["domain"] == domain)
    assert mig.verify(out).ok is True
    # 正常的那些照旧进束。
    assert result.counts[mig.DOMAIN_SESSION]["imported"] == 2
    assert result.counts[mig.DOMAIN_JOURNAL]["imported"] == 1


def test_a_session_file_whose_id_disagrees_with_its_name_is_rejected(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    source = root / f"{session.session_id}.json"
    copied = root / ("copy00000000000000000000000000ab.json")
    copied.write_bytes(source.read_bytes())     # 跨会话复制：这就是串字的入口
    out = tmp_path / "bundle"

    result = mig.build(root, out)

    rejects = _rejects(out)
    assert [row["reason"] for row in rejects] == [mig.REJECT_IDENTITY_MISMATCH]
    assert rejects[0]["file"] == copied.name
    assert result.counts[mig.DOMAIN_SESSION]["imported"] == 1
    assert result.counts[mig.DOMAIN_SESSION]["messages"] == 2, "复制品不许带出第二条会话"


def test_a_journal_turn_copied_into_another_session_is_rejected(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    first = _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    _turn(cfg, first)
    turn_file = (root / journal_mod.JOURNAL_DIR_NAME / first.session_id
                 / f"{first.messages[0].message_id}.json")
    foreign_dir = root / journal_mod.JOURNAL_DIR_NAME / "othersession0000000000000000aa"
    foreign_dir.mkdir(parents=True)
    (foreign_dir / turn_file.name).write_bytes(turn_file.read_bytes())
    out = tmp_path / "bundle"

    result = mig.build(root, out)

    rejects = _rejects(out)
    assert [row["reason"] for row in rejects] == [mig.REJECT_IDENTITY_MISMATCH]
    assert rejects[0]["file"].startswith("journal/othersession")
    assert result.counts[mig.DOMAIN_JOURNAL]["imported"] == 1, "真正的那个回合才进束"


def test_the_same_message_id_in_two_sessions_is_not_merged(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    shared = "5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f"
    one = ChatSession("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", ASSISTANT_NAMESPACE, "p", "")
    one.messages.append(ChatMessage("user", "甲说", message_id=shared))
    two = ChatSession("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", ASSISTANT_NAMESPACE, "p", "")
    two.messages.append(ChatMessage("user", "乙说", message_id=shared))
    store = asst_session.store(cfg)
    store.save(one)
    store.save(two)
    store.flush(10.0)
    reset_writers_for_tests()
    out = tmp_path / "bundle"

    result = mig.build(root, out)

    messages = _by_kind(_records(out), mig.KIND_MESSAGE)
    assert len(messages) == 2
    assert {row["recordId"] for row in messages} == {
        f"legacy-message:{one.session_id}:0", f"legacy-message:{two.session_id}:0"}
    submission_ids = {row["wire"][0]["payloadDraft"]["submissionId"] for row in messages}
    assert len(submission_ids) == 2, "同一 message id 在不同会话必须得到不同提交号"
    assert result.counts[mig.DOMAIN_SESSION]["files"] == 2


# ---------------------------------------------------------------- 5. 诚实映射
def test_user_and_assistant_messages_declare_exactly_what_is_missing(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _save_session(cfg, messages=[("user", "看下这个仓库"), ("assistant", "看完了")])
    out = tmp_path / "bundle"

    mig.build(root, out)
    user, reply = _by_kind(_records(out), mig.KIND_MESSAGE)

    intent = user["wire"][0]
    assert intent["category"] == "user_intent"
    assert intent["status"] == mig.WIRE_BLOCKED
    assert intent["missing"] == ["payload.acceptanceReceiptRef"], (
        "旧消息从未被 Harness 受理过，这个字段填不了")
    assert intent["payloadDraft"]["intentKind"] == "user_message"
    assert intent["payloadDraft"]["canonicalizationVersion"] == "g1-cjson-v1"

    delivery = reply["wire"][0]
    assert delivery["category"] == "delivery"
    assert delivery["status"] == mig.WIRE_MINT
    assert delivery["missing"] == []
    assert delivery["payloadDraft"]["partial"] is True, (
        "没有验证证据的交付只能是 partial")
    assert NAMESPACED.match(delivery["payloadDraft"]["deliveryId"])

    authoritative = reply["wire"][1]
    assert authoritative["category"] == "model_message"
    assert authoritative["status"] == mig.WIRE_BLOCKED
    assert "payload.modelId" in authoritative["missing"], (
        "旧会话不记每条消息的模型，不许编一个")
    assert authoritative["payloadDraft"]["blocks"][0]["contentRef"] == reply["contentRef"]


def test_journal_turns_never_claim_an_unverified_completion(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "改日期"), ("assistant", "改好了")])
    _turn(cfg, session, tool="fs_write")
    out = tmp_path / "bundle"

    mig.build(root, out)
    turn = _by_kind(_records(out), mig.KIND_JOURNAL_TURN)[0]

    categories = [item["category"] for item in turn["wire"]]
    assert "turn_terminal" not in categories, (
        "completed 缺 verificationId：宁可不产出终态事件，也不许假完成")
    blocked_terminal = next(row for row in turn["unmapped"]
                            if row["kind"] == "turn_terminal"
                            and row["origin"] == "derived")
    assert blocked_terminal["reason"] == mig.UNMAPPED_COMPLETED
    assert blocked_terminal["legacyOrder"] is None
    # 流水里的那条 `turn_terminal` 事件也要如实登记（它只是派生结论的来源）。
    event_rows = [row for row in turn["unmapped"] if row["origin"] == "event"]
    assert {row["kind"] for row in event_rows} >= {
        "turn_started", "model_call", "turn_terminal", "delivery_committed"}

    tool_call = next(item for item in turn["wire"] if item["category"] == "tool_call")
    assert tool_call["status"] == mig.WIRE_BLOCKED
    assert set(tool_call["missing"]) == {
        "payload.toolImplementationVersion", "payload.argumentsDigest",
        "payload.effectClass"}
    # 旧事件本身没有时间戳：`recordedAt` 必须显式声明由导入方签发（不许留空暗示）。
    assert mig.MINT_RECORDED_AT in tool_call["mint"]
    tool_result = next(item for item in turn["wire"] if item["category"] == "tool_result")
    assert tool_result["status"] == mig.WIRE_MINT
    assert mig.MINT_RECORDED_AT in tool_result["mint"]
    assert tool_result["payloadDraft"]["pairState"] == "unpaired_synthetic", (
        "配不上参数的工具调用不导入，结果因此只能是 unpaired_synthetic")


def test_failed_and_cancelled_turns_become_terminal_events(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    failed = _save_session(cfg, messages=[("user", "写文件"), ("assistant", "好")])
    _turn(cfg, failed, open_call=True)           # 未闭合调用 ⇒ 交付被拒 ⇒ failed
    stopped = _save_session(cfg, messages=[("user", "别做了"), ("assistant", "已停")])
    _turn(cfg, stopped, cancel=True)
    out = tmp_path / "bundle"

    mig.build(root, out)
    turns = {row["legacy"]["sessionId"]: row
             for row in _by_kind(_records(out), mig.KIND_JOURNAL_TURN)}

    failed_turn = turns[failed.session_id]
    assert failed_turn["fold"]["terminal"] == journal_mod.OUTCOME_FAILED
    terminal = next(item for item in failed_turn["wire"]
                    if item["category"] == "turn_terminal")
    assert terminal["status"] == mig.WIRE_MINT
    assert terminal["payloadDraft"]["terminalState"] == "failed"
    assert terminal["payloadDraft"]["reasonCodes"]
    for code in terminal["payloadDraft"]["reasonCodes"]:
        assert REASON_CODE.match(code["code"]), code
    assert NAMESPACED.match(terminal["payloadDraft"]["turnId"])

    stopped_turn = turns[stopped.session_id]
    assert stopped_turn["fold"]["terminal"] == journal_mod.OUTCOME_STOPPED
    terminal = next(item for item in stopped_turn["wire"]
                    if item["category"] == "turn_terminal")
    assert terminal["payloadDraft"]["terminalState"] == "cancelled"
    assert terminal["payloadDraft"]["finalizationAttempts"] == 0, (
        "取消的分支从不调模型收尾")


def test_an_abandoned_turn_is_reported_as_not_representable(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    folder = root / journal_mod.JOURNAL_DIR_NAME / session.session_id
    folder.mkdir(parents=True, exist_ok=True)
    turn_id = session.messages[0].message_id
    (folder / f"{turn_id}.json").write_text(json.dumps({
        "version": journal_mod.VERSION,
        "session_id": session.session_id,
        "turn_id": turn_id,
        "character_id": ASSISTANT_NAMESPACE,
        "workspace_id": "",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "omitted_events": 0,
        "compacted_events": 0,
        "write_failures": 0,
        "checkpoint": {"started": True, "terminal": "abandoned",
                       "delivery_committed": True},
        "events": [{"kind": "turn_started", "source": "ui"}],
    }), encoding="utf-8")
    out = tmp_path / "bundle"

    mig.build(root, out)
    turn = _by_kind(_records(out), mig.KIND_JOURNAL_TURN)[0]

    assert turn["fold"]["terminal"] == "abandoned"
    assert not [item for item in turn["wire"] if item["category"] == "turn_terminal"]
    assert any(row["reason"] == mig.UNMAPPED_ABANDONED for row in turn["unmapped"])


def test_a_stale_running_job_matches_the_legacy_reader_conclusion(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "长任务"), ("assistant", "好")])
    registry = jobs_mod.registry_for(cfg, instance_id="")
    running = registry.register(session.session_id, "turn", "background", title="跑很久")
    later = registry.register(session.session_id, "turn", "background", title="随后的")
    registry.finish(session.session_id, later.job_id, ok=True, summary="done")
    out = tmp_path / "bundle"

    mig.build(root, out)
    rows = {row["legacy"]["id"]: row for row in _by_kind(_records(out), mig.KIND_JOB)}

    stale = rows[running.job_id]
    assert stale["status"] == jobs_mod.STATUS_RUNNING
    assert stale["terminal"] is False
    assert stale["derived"]["statusAfterLoad"] == jobs_mod.STATUS_CANCELLED
    assert stale["derived"]["reason"] == jobs_mod.INTERRUPTED
    # 同一个结论从旧读侧拿一次：两边必须一致，迁移不另写判据。
    releaded = jobs_mod.registry_for(cfg, instance_id="").get(session.session_id,
                                                              running.job_id)
    assert releaded.status == jobs_mod.STATUS_CANCELLED
    assert releaded.error == jobs_mod.INTERRUPTED
    assert rows[later.job_id]["status"] == jobs_mod.STATUS_DONE
    assert rows[later.job_id]["text"]["summary"] == "done"
    assert rows[later.job_id]["durationSeconds"] is not None


# ---------------------------------------------------------------- 6. 未知字段
def test_unknown_fields_kinds_and_rows_are_preserved_and_reported(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    session_file = root / f"{session.session_id}.json"
    data = json.loads(session_file.read_text(encoding="utf-8"))
    data["future_session_key"] = {"nested": 1}
    data["messages"][0]["future_message_key"] = "keep me"
    session_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    folder = root / journal_mod.JOURNAL_DIR_NAME / session.session_id
    folder.mkdir(parents=True, exist_ok=True)
    turn_id = session.messages[0].message_id
    (folder / f"{turn_id}.json").write_text(json.dumps({
        "version": journal_mod.VERSION,
        "session_id": session.session_id,
        "turn_id": turn_id,
        "character_id": ASSISTANT_NAMESPACE,
        "workspace_id": "",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "omitted_events": 0,
        "compacted_events": 0,
        "write_failures": 0,
        "future_journal_key": True,
        "checkpoint": {"started": True, "future_checkpoint_key": 1},
        "events": [
            {"kind": "turn_started", "source": "ui"},
            {"kind": "future_event_kind", "payload": {"x": 1}},
            {"kind": "cancel_requested", "source": "user", "future_event_key": 2},
        ],
    }), encoding="utf-8")
    jobs_file = root / jobs_mod.JOBS_DIR_NAME / f"{session.session_id}.json"
    jobs_file.parent.mkdir(parents=True, exist_ok=True)
    jobs_file.write_text(json.dumps({
        "version": jobs_mod.VERSION,
        "session": session.session_id,
        "future_jobs_key": "x",
        "jobs": [{"id": "job-1", "status": "done", "future_job_key": 3}],
    }), encoding="utf-8")
    out = tmp_path / "bundle"

    result = mig.build(root, out)
    unknowns = result.manifest["unknowns"]
    flat = {(row["domain"], row["file"], row["where"]): row for row in unknowns}

    session_row = flat[(mig.DOMAIN_SESSION, f"{session.session_id}.json", "top_level")]
    assert session_row["keys"] == ["future_session_key"]
    assert flat[(mig.DOMAIN_SESSION, f"{session.session_id}.json",
                 "messages[0]")]["keys"] == ["future_message_key"]
    journal_row = flat[(mig.DOMAIN_JOURNAL, f"journal/{session.session_id}/{turn_id}.json",
                        "top_level")]
    assert journal_row["keys"] == ["future_journal_key", "checkpoint.future_checkpoint_key"]
    assert flat[(mig.DOMAIN_JOB, f"jobs/{session.session_id}.json", "top_level")]["keys"] \
        == ["future_jobs_key"]
    assert flat[(mig.DOMAIN_JOB, f"jobs/{session.session_id}.json", "jobs[0]")]["keys"] \
        == ["future_job_key"]

    records = _records(out)
    journal_turn = _by_kind(records, mig.KIND_JOURNAL_TURN)[0]
    assert journal_turn["unknownEventKinds"] == [{"kind": "future_event_kind", "count": 1}]
    assert journal_turn["unknownKeys"] == ["future_journal_key"]
    # 未知事件原文仍在记录里；未知顶层键的原文在 raw blob 里。
    assert any(event.get("kind") == "future_event_kind"
               for event in journal_turn["events"])
    raw_hex = journal_turn["source"]["rawRef"]["digest"][len("sha256:"):]
    raw = (out / mig.BLOBS_DIR_NAME / mig.BLOB_ALGO_DIR / raw_hex).read_text(
        encoding="utf-8")
    assert "future_journal_key" in raw
    assert mig.verify(out).ok is True


def test_non_migrated_and_unknown_layout_entries_are_reported_not_silently_skipped(
        tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    (root / "drafts").mkdir(parents=True, exist_ok=True)
    (root / "attachments").mkdir(parents=True, exist_ok=True)
    (root / journal_mod.JOURNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
    (root / jobs_mod.JOBS_DIR_NAME).mkdir(parents=True, exist_ok=True)
    (root / "mystery_dir").mkdir(parents=True, exist_ok=True)
    (root / "stray.txt").write_text("hi", encoding="utf-8")
    out = tmp_path / "bundle"

    result = mig.build(root, out)
    layout = result.manifest["layout"]

    # The contract's own shape: the importer is handed paths, not objects. The detail the
    # producer used to publish in these two members travels beside them (`layout.inventory`)
    # because `layout` is descriptive and left open.
    assert sorted(layout["knownNotMigrated"]) == ["attachments", "drafts", "jobs", "journal"]
    assert sorted(layout["unknownEntries"]) == ["mystery_dir", "stray.txt"]
    reasons = {row["path"]: row["reason"] for row in layout["inventory"]["skipped"]}
    assert reasons["drafts"] == "draft_of_unsent_input_not_history"
    assert reasons["journal"] == "migrated:journal"
    assert reasons["jobs"] == "migrated:job"
    unknown = {row["path"]: row["kind"] for row in layout["inventory"]["unknown"]}
    assert unknown == {"mystery_dir": "dir", "stray.txt": "file"}


# ---------------------------------------------------------------- 7. 输出安全
def test_the_output_directory_may_not_live_inside_the_source_tree(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])

    with pytest.raises(mig.MigrationError) as caught:
        mig.build(root, root / "bundle")
    assert caught.value.code == "out_inside_source"


def test_a_source_tree_inside_the_output_directory_is_refused(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])

    with pytest.raises(mig.MigrationError) as caught:
        mig.build(root, root.parents[1])
    assert caught.value.code == "source_inside_out"


def test_a_foreign_output_directory_is_never_overwritten(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    out = tmp_path / "bundle"
    out.mkdir()
    (out / "my-notes.txt").write_text("别动我", encoding="utf-8")

    with pytest.raises(mig.MigrationError) as caught:
        mig.build(root, out)
    assert caught.value.code == "out_dir_not_empty"
    assert (out / "my-notes.txt").read_text(encoding="utf-8") == "别动我"


def test_a_conflicting_blob_is_refused_instead_of_overwritten(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    out = tmp_path / "bundle"
    mig.build(root, out)
    digest = hashlib.sha256((root / f"{session.session_id}.json").read_bytes()).hexdigest()
    blob = out / mig.BLOBS_DIR_NAME / mig.BLOB_ALGO_DIR / digest
    blob.write_bytes(b"tampered")

    with pytest.raises(mig.MigrationError) as caught:
        mig.build(root, out)
    assert caught.value.code == "blob_conflict"
    assert blob.read_bytes() == b"tampered", "冲突时也不许覆盖"


def test_no_absolute_user_path_is_recorded(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _rich_tree(cfg)
    out = tmp_path / "bundle"

    mig.build(root, out)
    text = (out / mig.MANIFEST_NAME).read_text(encoding="utf-8")
    records = (out / mig.RECORDS_NAME).read_text(encoding="utf-8")

    assert str(tmp_path) not in text
    assert str(tmp_path) not in records
    assert mig.read_manifest(out)["source"]["absolutePathRecorded"] is False
    for row in _records(out):
        assert not row["source"]["file"].startswith("/")
        assert ":" not in row["source"]["file"].split("/")[0]


# ---------------------------------------------------------------- 8. 完整性核对
def test_verify_catches_tampering_and_missing_blobs(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    out = tmp_path / "bundle"
    mig.build(root, out)
    assert mig.verify(out).ok is True

    records_path = out / mig.RECORDS_NAME
    original = records_path.read_bytes()
    records_path.write_bytes(original.replace(b'"role":"user"', b'"role":"hacker"'))
    tampered = mig.verify(out)
    assert tampered.ok is False
    assert any(problem.startswith("records_digest_mismatch")
               or problem.startswith("record_digest_mismatch")
               for problem in tampered.problems)

    records_path.write_bytes(original)
    assert mig.verify(out).ok is True

    blob_dir = out / mig.BLOBS_DIR_NAME / mig.BLOB_ALGO_DIR
    victim = sorted(blob_dir.iterdir())[0]
    victim.unlink()
    missing = mig.verify(out)
    assert missing.ok is False
    assert any(problem.startswith("blob_missing") for problem in missing.problems)


def test_verify_refuses_a_directory_that_is_not_a_bundle(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(mig.MigrationError) as caught:
        mig.verify(plain)
    assert caught.value.code == "manifest_missing"


# ---------------------------------------------------------------- 9. 契约与边界
def test_manifest_carries_the_import_contract_and_rollback_story(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _rich_tree(cfg)
    out = tmp_path / "bundle"

    mig.build(root, out, label="r2-migration-test")
    manifest = mig.read_manifest(out)

    assert manifest["format"] == mig.BUNDLE_FORMAT
    assert manifest["formatVersion"] == mig.BUNDLE_VERSION
    assert manifest["mappingVersion"] == mig.MAPPING_VERSION
    assert manifest["label"] == "r2-migration-test"
    assert manifest["rollback"]["action"] == "do_not_enable_the_bundle"
    assert manifest["rollback"]["legacyData"] == "untouched_read_only_source"
    importer = manifest["importer"]
    assert importer["idempotencyKey"] == "bundleId + recordId"
    assert set(importer["wireStatus"]) == {mig.WIRE_MINT, mig.WIRE_BLOCKED}
    assert "verificationId" in importer["mintedFields"]
    assert importer["leftToHarness"], "待 Harness 决定的接口必须写在束里，不只写在报告里"
    for domain in mig.DOMAINS:
        assert domain in manifest["mapping"]["domains"]
        assert domain in manifest["counts"]
    assert manifest["counts"]["records"] == sum(
        manifest["counts"]["recordsByKind"].values())


def test_id_mapping_is_stable_and_never_produces_an_invalid_namespaced_id(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    source = root / f"{session.session_id}.json"
    data = json.loads(source.read_text(encoding="utf-8"))
    # 旧 id 允许下划线开头，但 namespaced id 的 opaque 段必须以字母数字开头：
    # 这条就是"映射不能照抄"的真实反例（首字符不合法）。
    legacy_id = "_leading-underscore"
    data["session_id"] = legacy_id
    (root / f"{legacy_id}.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")
    source.unlink()
    first_out = tmp_path / "bundle1"
    second_out = tmp_path / "bundle2"

    mig.build(root, first_out)
    mig.build(root, second_out)

    record = _by_kind(_records(first_out), mig.KIND_SESSION)[0]
    harness_id = record["identity"]["sessionId"]
    assert NAMESPACED.match(harness_id), harness_id
    assert harness_id != f"session:{legacy_id}"
    assert record["legacy"]["sessionId"] == legacy_id, "旧 id 必须原样留着，映射才可逆"
    renamed = mig.read_manifest(first_out)["idMap"]["renamed"]
    assert renamed == [{"prefix": "session:", "legacy": legacy_id, "harness": harness_id}]
    assert _by_kind(_records(second_out), mig.KIND_SESSION)[0]["identity"]["sessionId"]         == harness_id, "同一个旧 id 必须永远映射到同一个 Harness id"


def test_an_underscore_inside_a_legacy_id_is_kept_verbatim(tmp_path):
    """契约的 opaque 段本来就允许下划线：不该无谓改写（可逆优先）。"""
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    source = root / f"{session.session_id}.json"
    data = json.loads(source.read_text(encoding="utf-8"))
    legacy_id = "sess_with_underscore"
    data["session_id"] = legacy_id
    (root / f"{legacy_id}.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")
    source.unlink()
    out = tmp_path / "bundle"

    mig.build(root, out)

    record = _by_kind(_records(out), mig.KIND_SESSION)[0]
    assert record["identity"]["sessionId"] == f"session:{legacy_id}"
    assert mig.read_manifest(out)["idMap"]["renamed"] == []

def test_errors_are_closed_set_and_messages_are_actionable(tmp_path):
    with pytest.raises(mig.MigrationError) as caught:
        mig.build("", tmp_path / "bundle")
    assert caught.value.code == "source_root_missing"
    assert all(isinstance(code, str) for code in mig.REJECT_CODES)


def test_naive_legacy_timestamps_are_not_guessed(tmp_path):
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    session = _save_session(cfg, messages=[("user", "甲"), ("assistant", "乙")])
    source = root / f"{session.session_id}.json"
    data = json.loads(source.read_text(encoding="utf-8"))
    data["created_at"] = "2026-11-10T13:00:00"          # 没有偏移量
    data["updated_at"] = "2026-11-10T13:00:00+00:00"    # 有偏移量
    source.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "bundle"

    mig.build(root, out)
    record = _by_kind(_records(out), mig.KIND_SESSION)[0]

    assert record["createdAt"] is None, "naive 时间戳不许猜一个时区"
    assert record["timestampSource"]["createdAt"] == "naive_without_offset"
    assert record["updatedAt"].endswith("Z")
    assert record["timestampSource"]["updatedAt"] == "legacy_iso_with_offset"
    user_message = _by_kind(_records(out), mig.KIND_MESSAGE)[0]
    mint = user_message["wire"][0]["mint"]
    assert mig.MINT_ENVELOPE[0] in mint


def test_the_module_is_qt_free_and_never_pulls_the_harness_client():
    script = (
        "import sys\n"
        "import pet.assistant.harness_migration\n"
        "bad = [name for name in ('PySide6', 'sqlite3', 'pet.harness_client')\n"
        "       if name in sys.modules]\n"
        "print('|'.join(bad))\n"
    )
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT)
    done = subprocess.run([sys.executable, "-c", script], cwd=str(REPO_ROOT),
                          capture_output=True, text=True, env=env, timeout=120)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "", (
        "迁移模块不许把 Qt / sqlite3 / Harness 传输层拉进进程："
        f"{done.stdout.strip()}")


def test_a_delivery_confirmation_from_another_session_is_not_resolved_across(tmp_path):
    """跨会话串字的第二个入口：B 的回合声称交付了 A 的消息。

    迁移必须只看本会话的消息索引：对不上就如实登记"交付确认没有对应消息"，
    绝不把 A 的正文当成 B 的交付。
    """
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    first = _save_session(cfg, messages=[("user", "甲的问题"), ("assistant", "甲的答案")])
    _turn(cfg, first)
    second = _save_session(cfg, messages=[("user", "乙的问题"), ("assistant", "乙的答案")])
    foreign_message_id = first.messages[1].message_id
    folder = root / journal_mod.JOURNAL_DIR_NAME / second.session_id
    folder.mkdir(parents=True, exist_ok=True)
    turn_id = second.messages[0].message_id
    (folder / f"{turn_id}.json").write_text(json.dumps({
        "version": journal_mod.VERSION,
        "session_id": second.session_id,
        "turn_id": turn_id,
        "character_id": ASSISTANT_NAMESPACE,
        "workspace_id": "",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "omitted_events": 0,
        "compacted_events": 0,
        "write_failures": 0,
        "checkpoint": {"started": True, "terminal": "completed",
                       "delivery_committed": True,
                       "delivery_message_id": foreign_message_id},
        "events": [{"kind": "turn_started", "source": "ui"}],
    }), encoding="utf-8")
    out = tmp_path / "bundle"

    mig.build(root, out)

    turns = {row["legacy"]["sessionId"]: row
             for row in _by_kind(_records(out), mig.KIND_JOURNAL_TURN)}
    second_turn = turns[second.session_id]
    leak = next(row for row in second_turn["unmapped"]
                if row["reason"] == "delivery_confirmed_without_a_session_message")
    assert leak["messageId"] == foreign_message_id
    assert second_turn["sessionRecordId"] == f"legacy-session:{second.session_id}"
    deliveries = [item for item in second_turn["wire"] if item["category"] == "delivery"]
    assert deliveries == [], "别人的消息不许变成这一轮的交付"

    messages = {(row["legacy"]["sessionId"], row["recordId"]): row
                for row in _by_kind(_records(out), mig.KIND_MESSAGE)}
    first_delivery = [row for (session_id, _), row in messages.items()
                      if session_id == first.session_id and row["role"] == "assistant"]
    assert len(first_delivery) == 1
    assert first_delivery[0]["wire"][0]["category"] == "delivery"
    assert first_delivery[0]["wire"][0]["legacy"]["messageId"] == foreign_message_id


def test_the_role_constants_come_from_the_one_qt_free_source():
    """角色常量只有一处真源（`namespace.py`）；本模块与卡片都从它取，不是各写一份。

    2026-11-10 R2-Final 收尾：本模块原来为了 Qt-free 把字符串拼出来（`"assis" + "tant"`），
    那是"合法位置不可被 Qt-free 代码引用"造成的绕行；真源补进 `namespace.py` 之后，
    这里改成**同一对象**（不是只相等），卡片侧也仍然钉住。
    """
    from pet.assistant import namespace as namespace_mod
    from pet.assistant.cards import ROLE_ASSISTANT as cards_role
    from pet.assistant.cards import ROLE_USER as cards_user

    assert mig.ROLE_ASSISTANT is namespace_mod.ROLE_ASSISTANT
    assert mig.ROLE_USER is namespace_mod.ROLE_USER
    assert mig.ROLE_ASSISTANT == cards_role
    assert mig.ROLE_USER == cards_user
    # 拼字符串的写法不许回潮
    source = (Path(mig.__file__)).read_text(encoding="utf-8")
    assert '"assis"' not in source and "'assis'" not in source
