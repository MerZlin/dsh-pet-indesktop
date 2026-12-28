# -*- coding: utf-8 -*-
"""消息撤回 R2a：Harness 产品侧（草稿/附件回填 + 回合接线）。

用户口径（设计 §3B/§5/§6、计划 R2）：发错的那条消息要能拿回输入框改完再发。**三步在服务端**
（`turn.recall`：停 → 等真实静止 → 追加分支切换），产品这一侧只做四件事：读回原文、按原回合
附件账核对后重挂、把正文落成**本会话草稿**、把"文件改动没回滚 / 插话已被看到 / 未知副作用"
作为**独立事实**说出来。

本文件的判据：

1. 运行中 / 完成态走**同一条路**（都调 `turn.recall`，产品不自己拼 cancel + fork）；
2. `not_quiescent` / `anchor_unrecoverable` **不伪成功**，输入区一个字都不动；
3. 原话按 `userTextRef` 读取，旧内联事件另测兼容；附件按原回合账核对，核不上的保留
   文字并逐项说明；剪贴板附件不物理删除；
4. 新分支成为当前分支（登记表），旧分支留在 store 里可审计；**旧分支的迟到视图不进新分支**；
5. 重复点击单飞（不双 fork）；跨会话/错身份不归回当前输入；
6. 关窗/换会话重开恢复同一会话的草稿；文件改动不自动 rewind，只给事实。

不联网：`turn.recall` 的答案由替身客户端按 R1B 契约（`recallResult`）给出。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import message_recall as recall_mod  # noqa: E402
from pet.assistant import attachment_ref as ref_mod  # noqa: E402
from pet.assistant import attachment_store as store_mod  # noqa: E402
from pet.assistant import draft_store as draft_mod  # noqa: E402


# ---------------------------------------------------------------- 夹具
@pytest.fixture(autouse=True)
def _clean_recall_state():
    """每个用例前后清掉进程级状态（分支内存登记 + 单飞表）。

    这两样都是**进程级**缓存（设计如此：写盘失败也不许回到旧分支），所以跨用例必须清，
    否则上一条用例的"新分支"会让这一条看到假记录。
    """
    recall_mod.reset_memory()
    recall_mod.reset_in_flight()
    yield
    recall_mod.reset_memory()
    recall_mod.reset_in_flight()


def _event(category, turn_id, sequence, *, event_id="", payload=None):
    return SimpleNamespace(
        category=category,
        identity=SimpleNamespace(turn_id=turn_id),
        sequence=sequence,
        event_id=event_id or f"event:{category}{sequence}",
        payload=payload if payload is not None else {},
    )


def _quiescence(*, cancel=False, quiescent=True, waited=0):
    return {"cancelRequested": cancel, "executionQuiescent": quiescent,
            "waitedMs": waited}


def _forked(turn_id="turn:t1", branch="branch:recall-abc", digest="sha256:deadbeef",
            sequence=3):
    return SimpleNamespace(
        status="forked", turn_id=turn_id, forked=True,
        cancel_requested=True, execution_quiescent=True, waited_ms=120,
        branch_id=branch, parent_branch_id="branch:default",
        from_turn_id=turn_id, forked_at_sequence=sequence,
        anchor={"eventId": "event:intent1", "sequence": 2, "turnId": turn_id,
                "contentDigest": digest},
        refusal=None, refusal_reason="", refusal_detail="",
        anchor_digest=digest,
    )


def _refused(reason="not_quiescent", detail="这一轮还在跑", status="not_quiescent"):
    return SimpleNamespace(
        status=status, turn_id="turn:t1", forked=False,
        cancel_requested=True, execution_quiescent=False, waited_ms=5000,
        branch_id="", parent_branch_id="", from_turn_id="", forked_at_sequence=None,
        anchor=None, refusal={"reason": reason, "detail": detail},
        refusal_reason=reason, refusal_detail=detail, anchor_digest="",
    )


class _FakeRecorder:
    """像真客户端一样只读地记账：调用序列本身就是断言对象。"""

    profile_id = "profile:test"
    backend_id = "backend:test"

    def __init__(self, *, events=(), report=None, blob="原文这一句", rewind=None,
                 recall_error=None):
        self.events = tuple(events)
        self.report = report if report is not None else _forked()
        self.blob = blob
        self.rewind = rewind if rewind is not None else {"entries": []}
        self.recall_error = recall_error
        self.calls: list = []

    def projection(self, identity):
        return SimpleNamespace(events=self.events)

    def recall(self, identity, *, anchor_event_id, turn_id, timeout=None):
        self.calls.append(("turn.recall", turn_id, anchor_event_id))
        if self.recall_error is not None:
            raise self.recall_error
        return self.report

    def read_blob_text(self, digest, **_kwargs):
        self.calls.append(("blob.read", digest))
        if self.blob is None:
            raise RuntimeError("blob 读不到")
        return self.blob

    def attach(self, identity, **_kwargs):
        self.calls.append(("session.attach", identity.branch_id))
        return SimpleNamespace(high_watermark=1, subscription_id="sub:1")

    def read_rewind(self, identity, turn_id):
        self.calls.append(("rewind.read", turn_id))
        return self.rewind


PRODUCT_ID = 'f' * 32
ANCHOR = ('p', 'b', 'sess-one', 'branch:default', 'turn:t1')


def _confirm_empty(config):
    ledger = store_mod.AttachmentLedger(config, 'sess-one')
    assert ledger.bind_harness(PRODUCT_ID, ANCHOR, confirmed_empty=True)


def _intent_events(turn_id="turn:t1"):
    return [
        _event("user_intent", turn_id, 2, event_id="event:intent1",
               payload={"preview": "发错的这一句"}),
        _event("turn_terminal", turn_id, 5, payload={"terminalState": "completed"}),
    ]


def test_intents_skip_steering_notes_and_keep_the_canonical_message(tmp_path):
    """复审 P1-2：插话（`intentKind=steering`）也记成 `user_intent`，但它不是 canonical 用户消息。"""
    steering = _event("user_intent", "turn:2", 6, event_id="event:steer",
                      payload={"intentKind": "steering", "preview": "顺便改成红色"})
    canonical = _event("user_intent", "turn:2", 4, event_id="event:intent2",
                       payload={"intentKind": "user_message", "preview": "第二轮的话"})
    listed = recall_mod.intents([steering, canonical])   # 插话先到也不许抢走身份
    assert [item.event_id for item in listed] == ["event:intent2"], listed


def test_the_branch_registry_is_bounded_and_atomic(tmp_path):
    """登记表：缺失时正常创建；坏文件读成"没有记录"、拒绝覆盖并原样保留。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    path = Path(recall_mod._branches_path(config))
    assert not path.exists()
    assert recall_mod.current_branch(config, "sess-one") == ""
    assert recall_mod.remember_branch(config, "sess-one", "branch:recall-abc") is True
    assert recall_mod.current_branch(config, "sess-one") == "branch:recall-abc"
    assert path.is_file()
    # 键是归一后的线上会话 id（session_token）：产品 id 与线上 id 命中同一条。
    key = recall_mod._branch_key("sess-one")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored[key]["branchId"] == "branch:recall-abc"

    path.write_text("{不是 JSON", encoding="utf-8")
    recall_mod.reset_memory()   # 模拟重启：内存没有，只能看盘
    with pytest.raises(recall_mod.BranchRegistryError):
        recall_mod.current_branch(config, "sess-one")
    assert recall_mod.remember_branch(config, "sess-one", "branch:recall-xyz") is False
    assert path.read_text(encoding="utf-8") == "{不是 JSON", "坏登记表必须原样保留"
    assert recall_mod.current_branch(config, "sess-one") == "branch:recall-xyz", (
        "盘上拒写时，本进程仍先记住新分支（不回到旧分支）")
    assert recall_mod.branch_record_state(config, "sess-one") == "memory_only"


def test_a_healthy_branch_registry_updates_only_the_target_session(tmp_path):
    from pet.config import Config

    config = Config(base=tmp_path)
    recall_mod.reset_memory()
    assert recall_mod.remember_branch(config, "session:a", "branch:a1") is True
    assert recall_mod.remember_branch(config, "session:b", "branch:b1") is True
    assert recall_mod.remember_branch(config, "session:a", "branch:a2") is True
    stored = json.loads(Path(recall_mod._branches_path(config)).read_text(encoding="utf-8"))
    assert stored[recall_mod._branch_key("session:a")]["branchId"] == "branch:a2"
    assert stored[recall_mod._branch_key("session:b")]["branchId"] == "branch:b1"
    recall_mod.reset_memory()
    assert recall_mod.current_branch(config, "session:a") == "branch:a2"
    assert recall_mod.current_branch(config, "session:b") == "branch:b1"


@pytest.mark.parametrize("corrupt_text", [
    "{broken",
    "[]",
    json.dumps({"session:other": {"branchId": "branch:ok"},
                "session:bad": {"branchId": "not-a-branch"}}),
])
def test_a_corrupt_branch_registry_refuses_writes_and_keeps_the_file(tmp_path,
                                                                     corrupt_text):
    """损坏/形状不对的登记表不许当空表：拒写、保留原文件、不丢其他会话。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    path = Path(recall_mod._branches_path(config))
    recall_mod.reset_memory()
    assert recall_mod.remember_branch(config, "session:other", "branch:other") is True
    path.write_text(corrupt_text, encoding="utf-8")
    recall_mod.reset_memory()   # 模拟重启之后才撤回另一条会话

    assert recall_mod.remember_branch(config, "session:new", "branch:new") is False
    assert path.read_text(encoding="utf-8") == corrupt_text, "损坏表被覆盖了"
    assert recall_mod.flush_pending(config) == 0
    assert path.read_text(encoding="utf-8") == corrupt_text
    assert recall_mod.current_branch(config, "session:new") == "branch:new"
    assert recall_mod.branch_record_state(config, "session:new") == "memory_only"


@pytest.mark.parametrize('branch', ['branch:main', 'branch:fork'])
def test_corrupt_branch_requires_authority(tmp_path, branch):
    from dataclasses import replace
    from pet.assistant import harness_session as session_mod
    from pet.config import Config

    recall_mod.reset_memory()
    assistant = session_mod.HarnessAssistant.__new__(session_mod.HarnessAssistant)
    config = assistant.config = Config(base=tmp_path)
    assistant.profile_id, assistant.backend_id = 'profile:test', 'backend:test'
    sid = 'session:corrupt'
    identity = assistant.identity(sid)
    assert recall_mod.branch_record_state(config, sid) == 'absent'
    path = recall_mod._branches_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{')
    assert recall_mod.branch_record_state(config, sid) == 'corrupt'
    with pytest.raises(ValueError, match='分支'):
        assistant.identity(sid)
    assistant._adopt_accepted_head(replace(identity, branch_id=branch))
    assert assistant.identity(sid).branch_id == branch
    assert path.read_bytes() == b'{'
    recall_mod.reset_memory()


def test_the_identity_follows_the_remembered_branch(tmp_path):
    """`HarnessAssistant.identity()` 读登记表：撤回之后这一轮的提交接着写在新分支上。"""
    from pet.assistant import harness_session as session_mod
    from pet.config import Config

    config = Config(base=tmp_path)
    assistant = session_mod.HarnessAssistant.__new__(session_mod.HarnessAssistant)
    assistant.config = config
    assistant.profile_id = "profile:test"
    assistant.backend_id = "backend:test"
    plain = assistant.identity("sess-one")
    assert plain.branch_id != "branch:recall-abc", "还没撤回过 ⇒ 默认分支"
    recall_mod.remember_branch(config, "sess-one", "branch:recall-abc")
    followed = assistant.identity("sess-one")
    assert followed.branch_id == "branch:recall-abc", followed.branch_id
    explicit = assistant.identity("sess-one", branch_id="branch:other")
    assert explicit.branch_id == "branch:other", "调用方点名分支时以它为准"


def test_the_intent_index_lists_each_turn_once_in_order():
    """`intents()`：同一回合多条 user_intent 只算一条，顺序按事件顺序。"""
    events = [
        _event("user_intent", "turn:1", 2, event_id="event:a", payload={"preview": "一"}),
        _event("user_intent", "turn:1", 3, event_id="event:a2", payload={"preview": "一（补充）"}),
        _event("user_intent", "turn:2", 4, event_id="event:b", payload={"preview": "二"}),
    ]
    listed = recall_mod.intents(events)
    assert [item.turn_id for item in listed] == ["turn:1", "turn:2"]
    assert [item.event_id for item in listed] == ["event:a", "event:b"]
    assert [item.text for item in listed] == ["一", "二"]


# ================================================================ 6. 真二进制（能力门）
def test_the_bundled_engine_exposes_turn_recall_or_says_it_is_too_old():
    """真引擎里有没有 `turn.recall` 这件事必须**被核一次**，而不是假设。

    这台机器上的 `pet-harness.exe` 是 R1B **之前**构建的（方法表里没有 `turn.recall`）：
    这一条于是如实报"跳过 + 为什么"，而不是伪造一条"跑过了"。重新构建之后同一个用例会
    真的走一遍 `client.recall(...)`（身份缺 turnId 的那条会被服务端以 `-32602` 拒绝，
    证明方法名与参数形状对得上）。
    """
    from tests.test_harness_client_support import harness_binary

    binary = harness_binary()
    if binary is None:
        pytest.skip("这台机器没有构建 pet-harness：真链路未验")
    blob = Path(binary).read_bytes()
    if b"turn.recall" not in blob:
        pytest.skip("这个 pet-harness 早于 R1B（方法表里没有 turn.recall）："
                    "重新构建 harness 后这条会真的跑")
    # 2026-11-23（R3 真二进制门）：原来的第二条断言是 `b"recallResult" in blob`，实测**不成立**
    # ——`recallResult` 是契约表里的名字（`contracts/ipc.schema.json` +
    # `crates/pet-types/src/contracts/ipc.rs`），那张表没有链进 `pet-harness` 的可执行文件；
    # 二进制里能查到的是**服务端真的会写的那些字**。所以这里换成行为证据：
    # 方法名 + 三个状态字面量 + 一个只在结果里出现的字段名（`forkedAtSequence`）。
    # 契约名那一侧由 `pet/harness_client/client.py::RecallReport` 的解析用例守（同一次门）。
    for needle, why in (
        (b"not_quiescent", "turn.recall 的静止三态之一"),
        (b"anchor_unrecoverable", "turn.recall 的锚点不可恢复"),
        (b"forkedAtSequence", "recallResult 独有的字段名"),
    ):
        assert needle in blob, f"二进制里没有 {needle.decode()}（{why}）：契约不一致"


# ================================================================ 7. 分支记录写盘失败（复审）
def _fail_writes(monkeypatch):
    """让登记表的**落盘**失败（内存登记仍要成立）。"""
    monkeypatch.setattr(recall_mod, "_write_table",
                        lambda path, table: False)


def _switch_after_worker(monkeypatch, state, other):
    real = recall_mod._run_off_gui

    def run(work):
        value = real(work)
        state["session"] = other
        return value

    monkeypatch.setattr(recall_mod, "_run_off_gui", run)


def _target_owner():
    from pet.assistant.turn_queue import ComposerOwner

    return ComposerOwner("sess-A", "branch:recall-abc")


def _shown_notices(written) -> str:
    return "\n".join(message for _kind, message in written["notices"])
