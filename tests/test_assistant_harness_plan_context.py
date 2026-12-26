# -*- coding: utf-8 -*-
"""计划（X12/B13）：消费侧只读「本分支日志里最后一次 `plan.update` 的输出」。

修的是什么（施工前两条都在）：

1. **两套事实源并存**：`harness_context.build` 把旧引擎的磁盘账本
   （`pet/assistant/plan.py` 的 `load_items` / `render_for_prompt`）注入 Harness 回合的
   提示词，而模型在 Harness 下改计划用的是 `plan.update` 工具，事实落在分支日志里。
   模型写日志、读磁盘 —— 计划是什么取决于谁先注入。
2. **没有消费侧**：`plan.update` 的结果是普通 `tool_result`，界面、上下文与重启恢复
   都没有一处读它，"最后一次写下的计划"在产品侧不存在。

现在三处消费者读的是同一份字节：
* 界面投影 → `HarnessProjection.plan_snapshot(reader)`；
* 本轮上下文 → `harness_context.build(plan=…)`（只在这一轮用得上时注入）；
* 重启恢复 → 同一批 durable 事件重放出来的投影给出同一份快照。

四条不许自欺的判据也在这里：
* 有记录但读不成 → 说"读不成"，不静默变"没有计划"；
* 全部标完成 → `model_claim`，绝不是验证；
* 旧磁盘账本在 Harness 路径上**一个字都不注入**；
* 出处（第几条、哪个 eventId）必须写在注入段里。
"""

from __future__ import annotations

import json

import pytest

from pet.assistant import harness_context as context_mod
from pet.assistant import harness_projection as proj
from pet.assistant import plan as plan_mod

IDENTITY = {
    "profileId": "profile:p1",
    "instanceId": "instance:i1",
    "instanceEpoch": 7,
    "backendId": "backend:local-harness",
    "sessionId": "session:s1",
    "branchId": "branch:b1",
    "turnId": "turn:t1",
}


def durable(category, payload, sequence, **identity_over):
    identity = dict(IDENTITY)
    identity.update(identity_over)
    return {
        "eventId": f"event:e{sequence}-{category}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": identity,
        "sequence": sequence,
        "watermark": {"stage": "published"},
        "recordedAt": "2026-02-01T10:00:03Z",
        "payload": payload,
    }


def plan_call(sequence, operation_id="operation:plan-1"):
    return durable("tool_call", {
        "operationId": operation_id,
        "toolName": proj.PLAN_TOOL,
        "toolImplementationVersion": "1",
        "argumentsDigest": "sha256:" + "b" * 64,
        "effectClass": "read",
        "target": {"targetKind": "unknown"},
    }, sequence)


def plan_result(sequence, digest, *, operation_id="operation:plan-1", total_bytes=200):
    return durable("tool_result", {
        "operationId": operation_id,
        "outcome": "succeeded",
        "pairState": "paired",
        "outputRef": {
            "blobId": f"blob:{digest}",
            "digest": digest,
            "totalBytes": total_bytes,
            "durability": "durable",
            "reachable": True,
        },
        "outputDigest": digest,
    }, sequence)


def snapshot_text(items):
    return json.dumps({"items": items}, ensure_ascii=False, indent=2).encode("utf-8")


def feed(projection, *messages):
    for message in messages:
        projection.apply(message)
    return projection


def reader_for(blobs):
    """`blob.read` 的替身：只认给定的摘要，其余抛错（读不到就要能说出来）。"""
    def read(digest, *, offset=0, max_bytes=8192):
        if digest not in blobs:
            raise RuntimeError(f"no such blob {digest}")
        return blobs[digest][offset:offset + max_bytes].decode("utf-8")
    return read


DIGEST_ONE = "sha256:" + "1" * 64
DIGEST_TWO = "sha256:" + "2" * 64


# ---------------------------------------------------------------- 投影侧
def test_the_projection_reads_the_last_plan_update_output():
    """最后一次写下的胜：两条计划，读回来的是第二条。"""
    first = [{"id": "1", "text": "收集数字", "status": "pending"}]
    second = [
        {"id": "1", "text": "收集数字", "status": "completed"},
        {"id": "2", "text": "写报告", "status": "in_progress"},
    ]
    blobs = {
        DIGEST_ONE: snapshot_text(first),
        DIGEST_TWO: snapshot_text(second),
    }
    view = proj.HarnessProjection()
    feed(view,
         plan_call(1, "operation:plan-1"),
         plan_result(2, DIGEST_ONE, operation_id="operation:plan-1"),
         plan_call(3, "operation:plan-2"),
         plan_result(4, DIGEST_TWO, operation_id="operation:plan-2"))

    snapshot = view.plan_snapshot(reader_for(blobs))
    assert snapshot is not None and snapshot.ok
    assert [item.text for item in snapshot.items] == ["收集数字", "写报告"]
    assert snapshot.counts() == {"total": 2, "pending": 0, "inProgress": 1, "completed": 1}
    assert snapshot.completion() == "remaining"
    # 出处必须可指认：界面与上下文都要能说"这一份来自第几条"。
    assert snapshot.sequence == 4
    assert snapshot.event_id == "event:e4-tool_result"


def test_a_branch_without_a_plan_says_there_is_none():
    """从来没有计划 → None（与"有记录但读不成"必须分开）。"""
    view = proj.HarnessProjection()
    feed(view, durable("user_intent", {"submissionId": "submission:s1"}, 1))
    assert view.plan_snapshot(reader_for({})) is None


def test_a_plan_record_that_cannot_be_read_is_stated_not_skipped():
    """有记录、读不成 → 带 error 的快照；渲染出来是"读不成"，不是"计划是空的"。"""
    view = proj.HarnessProjection()
    feed(view,
         plan_call(1),
         plan_result(2, DIGEST_ONE))

    snapshot = view.plan_snapshot(reader_for({}))       # 读口里没有这份
    assert snapshot is not None and not snapshot.ok
    assert "读不到" in snapshot.error
    rendered = proj.render_plan_block(snapshot)
    assert "读不成" in rendered
    assert "空的" not in rendered.replace("不要假设计划是空的", "")
    assert snapshot.completion() == "unreadable"


def test_a_malformed_snapshot_is_not_guessed_at():
    """不是合法快照 → 报出第几项错，绝不猜出一份计划。"""
    blobs = {DIGEST_ONE: json.dumps(
        {"items": [{"id": "1", "text": "x", "status": "done"}]}).encode("utf-8")}
    view = proj.HarnessProjection()
    feed(view, plan_call(1), plan_result(2, DIGEST_ONE))

    snapshot = view.plan_snapshot(reader_for(blobs))
    assert snapshot is not None and not snapshot.ok
    assert "第 1 项" in snapshot.error


def test_a_replayed_log_gives_the_same_plan_after_a_restart():
    """重启恢复：同一批 durable 事件重放 → 同一份快照（同一个事实源）。"""
    blobs = {DIGEST_ONE: snapshot_text(
        [{"id": "1", "text": "收集数字", "status": "pending"}])}
    events = [plan_call(1), plan_result(2, DIGEST_ONE)]

    live = proj.HarnessProjection()
    feed(live, *events)
    replayed = proj.HarnessProjection()
    feed(replayed, *events)

    assert (live.plan_snapshot(reader_for(blobs)).as_dict()
            == replayed.plan_snapshot(reader_for(blobs)).as_dict())


# ---------------------------------------------------------------- 快照也要能回答计划
def test_a_snapshot_carries_the_reader_instead_of_needing_the_live_projection():
    """`last_view` 存的是快照：计划读取器必须跟着快照走。

    缺陷现场（E4 §7.2 / H0-PROGRESS L7）：`harness_lane._plan_snapshot_checked` 对
    `last_view` 调 `view.plan_snapshot(...)`，但 `last_view` 的三条赋值路径给的都可能是
    基类 `Projection` 快照（`harness_projection.py::HarnessProjection` 的
    `.snapshot()`），于是每回合都抛 `AttributeError`、被 `except`
    接住，界面上多一条"计划快照读不出来"的旁注。修法不是吞异常，而是让快照自己带读取器。
    """
    blobs = {DIGEST_ONE: snapshot_text(
        [{"id": "1", "text": "收集数字", "status": "pending"}])}
    view = proj.HarnessProjection()
    feed(view, plan_call(1), plan_result(2, DIGEST_ONE))

    snapshot = view.snapshot()
    assert isinstance(snapshot, proj.Projection)
    assert callable(snapshot.plan_reader), \
        "快照没带读取器，lane 那边就只能抛 AttributeError"
    # 同一个读口读同一份字节 → 与活投影逐项相同
    assert (snapshot.plan_reader(reader_for(blobs)).as_dict()
            == view.plan_snapshot(reader_for(blobs)).as_dict())


def test_a_snapshot_without_a_reader_means_no_plan_not_an_unreadable_one():
    """没有读取器的快照 → 「这一分支没有计划」，不是「有记录但读不成」。

    三态必须分得开：`None`（从来没有计划）/ 带 `error` 的快照（有记录读不成）/ `ok`。
    默认值必须是 `None`——不能为了少一条旁注就伪造一个 error 快照。
    """
    assert proj.Projection().plan_reader is None


# ---------------------------------------------------------------- 上下文侧
def test_all_completed_is_a_model_claim_not_a_verification():
    blobs = {DIGEST_ONE: snapshot_text(
        [{"id": "1", "text": "收集数字", "status": "completed"}])}
    view = proj.HarnessProjection()
    feed(view, plan_call(1), plan_result(2, DIGEST_ONE))
    snapshot = view.plan_snapshot(reader_for(blobs))

    assert snapshot.completion() == "all_completed_by_model"
    assert snapshot.basis() == proj.PLAN_COMPLETION_BASIS == "model_claim"
    rendered = proj.render_plan_block(snapshot)
    assert "model_claim" in rendered
    assert "证明" in rendered
    assert snapshot.as_dict()["completionBasis"] == "model_claim"


def test_the_context_injects_the_plan_from_the_log_and_names_its_source(monkeypatch):
    """上下文注入的那一段来自日志，且写明出处；它不再是磁盘账本。"""
    blobs = {DIGEST_ONE: snapshot_text([
        {"id": "1", "text": "收集数字", "status": "completed"},
        {"id": "2", "text": "写报告", "status": "pending"},
    ])}
    view = proj.HarnessProjection()
    feed(view, plan_call(1), plan_result(2, DIGEST_ONE))
    snapshot = view.plan_snapshot(reader_for(blobs))

    context = context_mod.build(
        _config_stub(), user_text="接下来做什么", plan=snapshot)

    assert "【当前计划】" in context.text
    assert "写报告" in context.text
    assert "第 2 条" in context.text
    assert "event:e2-tool_result" in context.text
    # 不可信信封：计划是模型自己写的，不是授权。
    from pet.chat.agent_tools import UNTRUSTED_HEAD

    assert UNTRUSTED_HEAD in context.text
    assert "【不可信内容结束】" in context.text
    assert context.structured["planChars"] > 0


def test_the_old_disk_ledger_is_not_injected_on_the_harness_path(tmp_path, monkeypatch):
    """Harness 路径上，旧磁盘账本一个字都不许进提示词（两套事实源不许并存）。"""
    items = [{"id": "1", "text": "旧账本里的秘密条目", "status": "pending"}]
    monkeypatch.setattr(plan_mod, "load_items",
                        lambda *a, **k: list(items))
    monkeypatch.setattr(plan_mod, "render_for_prompt",
                        lambda *a, **k: "【当前任务账本】\n- 旧账本里的秘密条目")

    # 给一个 session：旧实现正是"有 session 才读磁盘账本"，不给就等于没测到那条路。
    context = context_mod.build(_config_stub(), session=_Session(), user_text="随便问一句")

    assert "旧账本里的秘密条目" not in context.text
    assert plan_mod.PLAN_HEAD not in context.text
    assert context.structured["planChars"] == 0


# ---------------------------------------------------------------- 夹具
class _Session:
    session_id = "session:s1"
    character_id = "assistant"
    messages = ()
    summary = None


def _config_stub():
    """最小配置：只要 `_get` 与 `chat_settings` 答得出来。"""

    class Config:
        def get(self, key, default=None):
            return default

        def __getitem__(self, key):
            return ""

        def chat_settings(self):
            raise KeyError("这个用例不需要窗口设置")

    return Config()


# ---------------------------------------------------------------- 底栏清单（UI 消费侧）
def test_the_todo_view_reads_the_log_and_never_falls_back_to_the_disk_ledger(monkeypatch):
    """Harness 引擎下底栏清单读分支日志；磁盘账本一次都不许被读。

    "按引擎选"而不是"按哪份读得到选"：后者会让一份过期的磁盘账本在日志还没有计划时
    顶上来，而它们说的是两件事。
    """
    from pet.assistant.panel import AssistantPanel

    calls = {"disk": 0}

    def disk_ledger(*args, **kwargs):
        calls["disk"] += 1
        return [{"id": "1", "text": "磁盘账本里的条目", "status": "pending"}]

    monkeypatch.setattr(plan_mod, "load_items", disk_ledger)

    class View:
        def __init__(self):
            self.items = None
            self.revision = None

        def apply(self, items, revision=0):
            self.items = list(items)
            self.revision = revision
            return True

    class Lane:
        def plan_items(self):
            return [{"id": "1", "text": "日志里的条目", "status": "done"}]

    class Stub:
        todo_view = View()
        config = object()
        _harness_lane = Lane()

        def _current_session_id(self):
            return "session:s1"

    stub = Stub()
    AssistantPanel._refresh_todo_view(stub)

    assert calls["disk"] == 0, "Harness 引擎下不许再读磁盘账本（两套事实源）"
    assert stub.todo_view.items == [
        {"id": "1", "text": "日志里的条目", "status": "done"}]
    assert stub.todo_view.revision == 0, (
        "回执没报 planRevision 时版本是 0（老引擎），不许编一个版本号")


def test_the_todo_status_words_are_the_old_vocabulary_and_do_not_drift():
    """`TODO_STATUS` 的值必须正好是旧账本的三值词表（控件只认这一套）。"""
    assert set(proj.TODO_STATUS.values()) == set(plan_mod.STATUSES)
    assert proj.TODO_STATUS[proj.PLAN_STATUS_COMPLETED] == plan_mod.STATUS_DONE
    assert proj.PLAN_STATUSES == (
        plan_mod.STATUS_PENDING, plan_mod.STATUS_IN_PROGRESS, "completed")
