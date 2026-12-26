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


def _panel(tmp_path, *, client, session_id="sess-one", engine=True):
    """最小面板：只提供 `message_recall` 真正用到的那几张面（不建 Qt 控件）。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    written = {"text": None, "cursor": None, "stashed": 0, "notices": []}

    class _Tray:
        def __init__(self):
            self.attached = []

        def add_attachments(self, paths, *, user_initiated=True):
            assert user_initiated is False, "撤回不是'用户又选了一遍'"
            self.attached.extend(Path(item) for item in paths)
            return [Path(item) for item in paths]

    tray = _Tray()

    class _Panel:
        def __init__(self):
            self.config = config
            self.attachments = tray

        def set_input_text(self, text):
            written["text"] = text

        def _set_composer_cursor(self, cursor):
            written["cursor"] = int(cursor)

        def _current_session_id(self):
            return session_id

        def _stash_draft(self):
            written["stashed"] += 1
            store = draft_mod.DraftStore(self.config, session_id)
            store.write(written["text"] or "", cursor_pos=written["cursor"] or 0, refs=[])
            return True

        def _show_attachment_problem(self, message, **_kwargs):
            written["notices"].append(("problem", message))

        def _flash_attachment_notice(self, message):
            written["notices"].append(("flash", message))

    panel = _Panel()
    assistant = SimpleNamespace(
        client=lambda: client,
        identity=lambda sid, branch_id="branch:default": SimpleNamespace(
            session_id=sid, branch_id=branch_id, profile_id="p", backend_id="b", key=(sid, branch_id)),
    )
    lane = SimpleNamespace(
        panel=panel, _assistant=assistant if engine else None,
        harness_session_id=lambda: session_id, turn=None,
    )
    # 真实 HarnessLane 一定有 turn 槽与 _selected_branch 方法；替身绑同一个实现，
    # 不在这里复制/放宽迟到帧判据。
    from pet.assistant.harness_lane import HarnessLane

    lane._selected_branch = lambda owner: HarnessLane._selected_branch(lane, owner)
    panel._harness_lane = lane
    return panel, lane, written, config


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


# ================================================================ 1. 成功路径
def test_a_finished_turn_is_taken_back_through_turn_recall_and_refilled(tmp_path):
    """完成态：一次 `turn.recall` → 原文回输入区 + 光标在句尾 + 草案落盘 + 新分支成当前。"""
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, written, config = _panel(tmp_path, client=client)
    _confirm_empty(config)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is True, outcome
    assert [call[0] for call in client.calls].count("turn.recall") == 1
    assert client.calls[0] == ("turn.recall", "turn:t1", "event:intent1")
    assert outcome.text == "发错的这一句", "原文按 blob 取回，不是猜的"
    assert written["text"] == "发错的这一句"
    assert written["cursor"] == len("发错的这一句"), "没有光标记录 ⇒ 落在句尾"
    assert written["stashed"] >= 1, "撤回后必须已经是一份草稿（换会话/关窗都在）"
    assert recall_mod.current_branch(config, "sess-one") == "branch:recall-abc"
    assert ("session.attach", "branch:recall-abc") in client.calls, "新分支要接上"
    assert not any(kind == "problem" for kind, _message in written["notices"])


def test_the_anchor_without_a_blob_falls_back_to_the_record_itself(tmp_path):
    """`contentDigest` 为空：正文只能从锚点记录里取——取不到就如实说，不编。"""
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events(), report=_forked(digest=""))
    panel, _lane, written, _config = _panel(tmp_path, client=client)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is True
    assert outcome.text == "发错的这一句", "退回记录的 preview"
    assert "blob.read" not in [call[0] for call in client.calls]
    assert written["text"] == "发错的这一句"


@pytest.mark.parametrize('blob', [None, ''])
def test_f02_a_failed_blob_never_substitutes_a_possibly_truncated_preview(tmp_path, blob):
    client = _FakeRecorder(events=_intent_events(), blob=blob)
    panel, _lane, written, config = _panel(tmp_path, client=client)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.status == recall_mod.STATUS_FAILED and '原文' in outcome.reason
    assert written['text'] is None and written['stashed'] == 0
    assert not recall_mod.current_branch(config, 'sess-one')


@pytest.mark.parametrize('preview', ['请求里的历史和附件摘录', ''])
def test_c05_missing_original_ref_uses_bound_ledger_words(tmp_path, preview):
    doc = tmp_path / 'a.txt'
    doc.write_text('sample', encoding='utf-8')
    event = _event('user_intent', 'turn:t1', 2, event_id='event:intent1', payload={
        'contentRef': {'digest': 'request', 'preview': preview}})
    client = _FakeRecorder(events=[event], blob='请求里的历史和附件摘录')
    panel, _, written, config = _panel(tmp_path, client=client)
    ledger = store_mod.AttachmentLedger(config, 'sess-one')
    assert ledger.record(turn_id=PRODUCT_ID, text='hello', display_text='hello\n\n附件：a.txt',
                         paths=[doc]).accepted
    assert ledger.bind_harness(PRODUCT_ID, ANCHOR)
    outcome = recall_mod.recall_message(panel, turn_id='turn:t1')
    assert outcome.text == written['text'] == 'hello' and outcome.attachments == (doc,)
    assert not any(call[0] == 'blob.read' for call in client.calls)


def test_c05_unreadable_original_never_falls_back_to_request(tmp_path):
    event = _event('user_intent', 'turn:t1', 2, event_id='event:intent1', payload={
        'userTextVersion': 1, 'userTextRef': {'digest': 'original'},
        'contentRef': {'digest': 'request'}, 'preview': '请求里的历史和附件摘录'})
    client = _FakeRecorder(events=[event], blob=None)
    panel, _, written, config = _panel(tmp_path, client=client)
    _confirm_empty(config)
    outcome = recall_mod.recall_message(panel, turn_id='turn:t1')
    assert outcome.status == recall_mod.STATUS_FAILED and not outcome.text
    assert written['text'] is None and written['stashed'] == 0
    assert [call for call in client.calls if call[0] == 'blob.read'] == [('blob.read', 'original')]
    assert any(kind == 'problem' and '原文' in msg for kind, msg in written['notices'])


def test_a_missing_anchor_is_refused_before_any_recall_request(tmp_path):
    """找不到那条用户消息 ⇒ 不发撤回请求（一次都不发），也不动输入区。"""
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=[_event("model_message", "turn:t1", 3)])
    panel, _lane, written, _config = _panel(tmp_path, client=client)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is False and outcome.status == recall_mod.STATUS_NOT_FOUND
    assert client.calls == [], "没有锚点就不许发撤回"
    assert written["text"] is None and written["stashed"] == 0


# ================================================================ 2. 拒答不伪成功
@pytest.mark.parametrize("status,reason,detail", [
    ("not_quiescent", "not_quiescent", "这一轮还在跑"),
    ("not_quiescent", "turn_not_settled", "本进程没有这一轮的 claim"),
    ("anchor_unrecoverable", "cut_below_retention_floor", "锚点已被保留策略扫掉"),
])
def test_a_refusal_is_reported_truthfully_and_the_input_is_untouched(
        tmp_path, status, reason, detail):
    """未静止/不可恢复：不写分支、不动输入区、不当成成功。"""
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events(),
                           report=_refused(reason=reason, detail=detail, status=status))
    panel, _lane, written, config = _panel(tmp_path, client=client)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is False
    assert outcome.status == recall_mod.STATUS_REFUSED
    assert detail in outcome.reason, outcome.reason
    assert written["text"] is None, "拒答不许把正文塞进输入区（那会像成功）"
    assert written["stashed"] == 0
    assert recall_mod.current_branch(config, "sess-one") == "", "拒答不写分支"
    assert not any(call[0] == "session.attach" for call in client.calls)


def test_a_not_quiescent_refusal_says_the_turn_is_still_running(tmp_path):
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events(), report=_refused())
    panel, _lane, _written, _config = _panel(tmp_path, client=client)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")
    assert "还没被证明停下来" in outcome.reason, outcome.reason
    assert any("先被停下" in fact for fact in outcome.facts)


# ================================================================ 3. 附件与剪贴板
def test_the_original_turns_attachments_come_back_and_unverifiable_ones_are_itemized(tmp_path):
    """附件按**原回合**的账核对：核得上挂回，核不上保留文字并逐项说明。"""
    recall_mod.reset_in_flight()
    doc = tmp_path / "会议记录.txt"
    doc.write_text("第三季度预算：先砍一半。", encoding="utf-8")
    changed = tmp_path / "预算.txt"
    changed.write_text("改过之前", encoding="utf-8")
    client = _FakeRecorder(events=_intent_events(), blob="看看这两份")
    panel, _lane, written, config = _panel(tmp_path, client=client)
    ledger = store_mod.AttachmentLedger(config, "sess-one")
    ledger.record(turn_id=PRODUCT_ID, text="看看这两份",
                  display_text="看看这两份\n\n附件：会议记录.txt、预算.txt",
                  paths=[doc, changed])
    assert ledger.bind_harness(PRODUCT_ID, ANCHOR)
    changed.write_text("改过之后", encoding="utf-8")     # 内容变了：不许静默挂回

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is True
    assert written["text"] == "看看这两份", "附件核对不上也要把文字还回来"
    assert [Path(path).name for path in outcome.attachments] == ["会议记录.txt"]
    assert len(outcome.missing) == 1 and "预算.txt" in outcome.missing[0]
    assert "变" in outcome.missing[0], outcome.missing[0]
    assert any(kind == "problem" for kind, _m in written["notices"]), "缺失必须持续可见"
    assert doc.is_file(), "归还附件不许删原文件"


def test_a_clipboard_attachment_is_not_deleted_by_the_recall(tmp_path):
    """剪贴板临时附件：撤回只**挂回**，物理文件不动（清理只属于明确丢弃）。"""
    recall_mod.reset_in_flight()
    from pet.chat import attachments as chat_attachments

    pasted = chat_attachments.clipboard_image_dir() / "paste-r2a-probe.png"
    pasted.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    client = _FakeRecorder(events=_intent_events(), blob="这张图里是什么")
    panel, _lane, written, config = _panel(tmp_path, client=client)
    ledger = store_mod.AttachmentLedger(config, "sess-one")
    ledger.record(turn_id=PRODUCT_ID, text="这张图里是什么",
                  display_text="这张图里是什么\n\n附件：" + pasted.name, paths=[pasted])
    assert ledger.bind_harness(PRODUCT_ID, ANCHOR)
    try:
        outcome = recall_mod.recall_message(panel, turn_id="turn:t1")
        assert outcome.ok is True
        assert pasted.is_file(), "撤回不许删掉归还的剪贴板附件"
        assert [Path(item).name for item in outcome.attachments] == [pasted.name]
        assert written["text"] == "这张图里是什么"
    finally:
        pasted.unlink(missing_ok=True)


def test_a_foreign_anchor_never_matches_the_wire_id_as_a_product_key(tmp_path):
    client = _FakeRecorder(events=_intent_events(), blob="只有文字")
    panel, _lane, written, config = _panel(tmp_path, client=client)
    doc = tmp_path / 'foreign.txt'
    doc.write_text('other', encoding='utf-8')
    ledger = store_mod.AttachmentLedger(config, 'sess-one')
    assert ledger.record(turn_id='turn:t1', text='只有文字', display_text='只有文字', paths=[doc]).accepted
    assert ledger.bind_harness('turn:t1', ('p', 'b', 'sess-one', 'branch:other', 'turn:t1'))
    outcome = recall_mod.recall_message(panel, turn_id='turn:t1')
    assert outcome.ok and not outcome.attachments and outcome.missing
    assert any(kind == 'problem' and outcome.missing[0] in msg for kind, msg in written['notices'])


def test_a_confirmed_empty_turn_keeps_the_text_quietly(tmp_path):
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events(), blob="只有文字")
    panel, _lane, written, config = _panel(tmp_path, client=client)
    _confirm_empty(config)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is True and outcome.attachments == () and outcome.missing == ()
    assert written["text"] == "只有文字"


# ================================================================ 4. 迟到视图 / 单飞 / 跨会话
def test_a_late_view_from_the_old_branch_never_reaches_the_new_one(tmp_path):
    """撤回之后旧分支的迟到视图必须被丢掉（审计面在 store 里，不进新分支的屏）。"""
    recall_mod.reset_in_flight()
    from pet.assistant.harness_lane import HarnessLane

    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, lane, _written, _config = _panel(tmp_path, client=client)
    recall_mod.recall_message(panel, turn_id="turn:t1")

    lane.assistant = lambda: SimpleNamespace(client=lambda: client)
    late_old = SimpleNamespace(branch_id="branch:default", session_id="sess-one")
    late_new = SimpleNamespace(branch_id="branch:recall-abc", session_id="sess-one")
    assert HarnessLane._view_belongs_elsewhere(lane, late_old) is True
    assert HarnessLane._view_belongs_elsewhere(lane, late_new) is False


def test_a_late_view_from_another_session_never_reaches_this_one(tmp_path):
    """复审 P1-1：**别的会话**的迟到视图一律丢弃（与分支无关）。

    切到 B 之后，A 会话默认分支上还没走完的那一轮会继续发 on_view/on_terminal；它的
    `branch_id` 是空或 `branch:main`，而登记表里 `current_branch(B)` 也是空——只比分支
    就会把 A 的正文写进 B 的气泡。判据必须是 (会话, 分支) 两维。
    """
    recall_mod.reset_in_flight()
    from pet.assistant.harness_lane import HarnessLane

    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, lane, _written, _config = _panel(tmp_path, client=client)

    foreign_default = SimpleNamespace(branch_id="", session_id="sess-other")
    foreign_main = SimpleNamespace(branch_id="branch:main", session_id="sess-other")
    mine_default = SimpleNamespace(branch_id="", session_id="sess-one")
    assert HarnessLane._view_belongs_elsewhere(lane, foreign_default) is True
    assert HarnessLane._view_belongs_elsewhere(lane, foreign_main) is True
    assert HarnessLane._view_belongs_elsewhere(lane, mine_default) is False, (
        "同一会话的默认分支不许被误丢（正常路径）")


def test_a_late_view_without_a_session_is_dropped_not_guessed(tmp_path):
    """残余（复审 P1 同族）：当前会话非空、来帧**没有**会话身份 ⇒ 核不准就不猜，丢弃。"""
    recall_mod.reset_in_flight()
    from pet.assistant.harness_lane import HarnessLane

    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, lane, _written, _config = _panel(tmp_path, client=client)

    anonymous = SimpleNamespace(branch_id="", session_id="")
    same_branch_anonymous = SimpleNamespace(branch_id="branch:main", session_id="")
    assert HarnessLane._view_belongs_elsewhere(lane, anonymous) is True
    assert HarnessLane._view_belongs_elsewhere(lane, same_branch_anonymous) is True, (
        "分支相同也不行：缺会话身份就没法证明它是这一窗的")

    mine = SimpleNamespace(branch_id="", session_id="sess-one")
    assert HarnessLane._view_belongs_elsewhere(lane, mine) is False, "同会话的正常视图照旧放行"


def test_a_late_terminal_from_another_session_does_not_touch_this_session(tmp_path):
    """同一判据管终态：别的会话的 `on_terminal` 在**第一道门**就被丢掉。

    真 `HarnessLane` + 最小面板：终态路径一进门就查 (会话, 分支)，别的会话的视图既不许
    结算本轮、也不许改状态行——修前 `branch_id` 为空时这条判据直接返回 False，A 会话的
    迟到终态会被当成当前会话的。
    """
    from types import SimpleNamespace as NS

    from pet.assistant.harness_lane import HarnessLane
    from pet.config import Config

    config = Config(base=tmp_path)
    calls: list = []
    panel = NS(config=config, _current_session_id=lambda: "sess-one",
               _active_bubble=lambda: None, _set_state=lambda *a, **k: calls.append(a),
               session=NS(messages=[]), _settle_turn_job=lambda *a, **k: calls.append(a),
               _mirror_publish=lambda *a, **k: None, _drop_approval_card=lambda: None,
               _conclude_question_cards=lambda: None, refresh_background_services=lambda: None,
               _maybe_refresh_recovery=lambda: None)
    lane = HarnessLane(panel)
    foreign = NS(branch_id="", session_id="sess-other", turn_id="turn:other",
                 terminal_state="completed", reason_codes=(), tools=(), answer_text="别的会话",
                 job_view=lambda: {"outcome": "completed", "error": "", "title": ""},
                 identity=NS(turn_id="turn:other", session_id="sess-other", branch_id=""))
    assert HarnessLane._view_belongs_elsewhere(lane, foreign) is True
    lane.on_terminal(foreign)                    # 第一道门就返回：不许抛、不许结算
    assert calls == [], calls


def test_intents_skip_steering_notes_and_keep_the_canonical_message(tmp_path):
    """复审 P1-2：插话（`intentKind=steering`）也记成 `user_intent`，但它不是 canonical 用户消息。"""
    steering = _event("user_intent", "turn:2", 6, event_id="event:steer",
                      payload={"intentKind": "steering", "preview": "顺便改成红色"})
    canonical = _event("user_intent", "turn:2", 4, event_id="event:intent2",
                       payload={"intentKind": "user_message", "preview": "第二轮的话"})
    listed = recall_mod.intents([steering, canonical])   # 插话先到也不许抢走身份
    assert [item.event_id for item in listed] == ["event:intent2"], listed


def test_a_second_click_is_single_flight_and_does_not_fork_twice(tmp_path):
    """重复点击：第二次直接答"正在撤回"，**不再发** `turn.recall`。"""
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, _written, _config = _panel(tmp_path, client=client)
    recall_mod._IN_FLIGHT.add(("sess-one", "turn:t1"))   # 第一条还在飞
    try:
        outcome = recall_mod.recall_message(panel, turn_id="turn:t1")
    finally:
        recall_mod.reset_in_flight()
    assert outcome.ok is False and outcome.status == recall_mod.STATUS_BUSY
    assert client.calls == [], "第二次点击不许再发请求（服务端幂等也不该被客户端依赖）"


def test_the_same_turn_twice_after_success_names_the_same_branch(tmp_path):
    """成功之后再点一次：服务端命名同一个分支；这里只要求不再产生第二个分支登记。"""
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, _written, config = _panel(tmp_path, client=client)
    first = recall_mod.recall_message(panel, turn_id="turn:t1")
    second = recall_mod.recall_message(panel, turn_id="turn:t1")
    assert first.branch_id == second.branch_id == "branch:recall-abc"
    assert recall_mod.current_branch(config, "sess-one") == "branch:recall-abc"


def test_a_foreign_identity_never_lands_in_the_current_input(tmp_path):
    """引擎没接上（= 身份不可核对）：直接说这条路不存在，输入区不动。"""
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events())
    panel, _lane, written, _config = _panel(tmp_path, client=client, engine=False)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is False and outcome.status == recall_mod.STATUS_UNSUPPORTED
    assert "旧引擎" in outcome.reason, outcome.reason
    assert written["text"] is None
    assert client.calls == []


# ================================================================ 5. 文件 / 插话 / 草稿恢复
def test_file_changes_are_reported_as_a_separate_fact_and_never_rewound(tmp_path):
    """消息撤回不自动回滚文件：给一句独立事实 + 指向文件撤销，绝不自己删改。"""
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events(), blob="把预算表改一下",
                           rewind={"entries": [{"path": "a.txt"}, {"path": "b.txt"}]})
    panel, _lane, written, config = _panel(tmp_path, client=client)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is True
    assert any("2 个文件" in fact and "不回滚" in fact or "不会" in fact
               for fact in outcome.facts), outcome.facts
    assert any("/undo" in fact for fact in outcome.facts), outcome.facts
    assert not any(call[0] == "rewind.restore" for call in client.calls), "不许自动回滚"
    assert written["text"] == "把预算表改一下"


def test_a_consumed_steering_is_stated_not_erased(tmp_path):
    """插话已经被模型看到：撤回不等于它没发生，必须作为事实说出来。"""
    recall_mod.reset_in_flight()
    events = _intent_events()
    events[0].payload["steering"] = [{"text": "顺便看一眼日志"}]
    client = _FakeRecorder(events=events, blob="发错的这一句")
    panel, _lane, _written, _config = _panel(tmp_path, client=client)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")
    assert any("插话" in fact or "补充消息" in fact for fact in outcome.facts), outcome.facts


def test_the_recalled_text_is_the_draft_that_survives_a_session_round_trip(tmp_path):
    """关窗/换会话重开：这条会话的草稿里就是撤回出来的那句话（R0 那本账）。"""
    recall_mod.reset_in_flight()
    client = _FakeRecorder(events=_intent_events(), blob="先别发，我再想想")
    panel, _lane, _written, config = _panel(tmp_path, client=client)

    recall_mod.recall_message(panel, turn_id="turn:t1")

    stored = draft_mod.DraftStore(config, "sess-one").read()
    assert stored.ok and stored.draft.text == "先别发，我再想想"


def test_the_cursor_comes_from_the_draft_when_that_same_text_was_saved(tmp_path):
    """R0 存过光标就用它；没有记录就落句尾（不假装记得）。"""
    recall_mod.reset_in_flight()
    text = "第一行\n第二行"
    client = _FakeRecorder(events=_intent_events(), blob=text)
    panel, _lane, written, config = _panel(tmp_path, client=client)
    from pet.assistant.turn_queue import ComposerOwner

    owner = ComposerOwner('sess-one', 'branch:default')
    assert draft_mod.DraftStore(config, owner.draft_key, owner_session_id=owner.session_id,
                                branch_id=owner.branch_id).write(text, cursor_pos=3).saved
    assert draft_mod.DraftStore(config, 'sess-one').write(text, cursor_pos=1).saved

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.cursor == 3, outcome.cursor
    assert written["cursor"] == 3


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


def test_recalling_the_second_of_three_turns_targets_that_turn_and_its_anchor(tmp_path):
    """复审 P1：三轮都在投影里时，撤**第二轮**发出去的必须是第二轮的锚点。

    服务端按锚点切（第三轮及它的回答不进新 canonical，这件事在 Rust 侧的真 store 用例里
    已钉住）；产品这一侧要证明的是"选中哪一格就发哪一格的身份"，而不是"永远撤最新"。
    """
    recall_mod.reset_in_flight()
    events = [
        _event("user_intent", "turn:1", 2, event_id="event:intent1",
               payload={"preview": "第一轮的话"}),
        _event("turn_terminal", "turn:1", 3, payload={"terminalState": "completed"}),
        _event("user_intent", "turn:2", 4, event_id="event:intent2",
               payload={"preview": "第二轮的话"}),
        _event("turn_terminal", "turn:2", 5, payload={"terminalState": "completed"}),
        _event("user_intent", "turn:3", 6, event_id="event:intent3",
               payload={"preview": "第三轮的话"}),
    ]
    client = _FakeRecorder(events=events, blob="第二轮的话")
    panel, _lane, written, config = _panel(tmp_path, client=client)

    outcome = recall_mod.recall_message(panel, turn_id="turn:2", anchor_event_id="event:intent2")

    assert outcome.ok is True, outcome.reason
    assert client.calls[0] == ("turn.recall", "turn:2", "event:intent2"), client.calls
    assert written["text"] == "第二轮的话", "拿回来的是第二轮的原话，不是第三轮"
    assert recall_mod.current_branch(config, "sess-one") == "branch:recall-abc"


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


def test_a_failed_branch_record_is_never_reported_as_full_success(tmp_path, monkeypatch):
    """写盘失败：不算完全成功、但要保住用户内容，且**本进程内已经切到新分支**。"""
    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, written, config = _panel(tmp_path, client=client)
    _fail_writes(monkeypatch)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is False, "分支记录没保存不许报完全成功"
    assert outcome.status == recall_mod.STATUS_RESTORED_UNSAVED, outcome.status
    assert outcome.restored is True, "原文与附件确实回来了（那不是谎）"
    assert outcome.branch_record == "memory_only", outcome.branch_record
    assert "分支记录没保存" in outcome.reason, outcome.reason
    # 用户内容一样都不许丢
    assert written["text"] == "发错的这一句"
    assert written["stashed"] >= 1
    stored = draft_mod.DraftStore(config, "sess-one").read()
    assert stored.ok and stored.draft.text == "发错的这一句"
    # **绝不回到旧分支**：本进程内 identity 已经是新分支
    assert recall_mod.current_branch(config, "sess-one") == "branch:recall-abc"
    assert any(kind == "problem" for kind, _m in written["notices"]), "必须持续可见"


def test_the_identity_never_falls_back_to_the_old_branch_after_a_failed_write(tmp_path,
                                                                            monkeypatch):
    """写盘失败之后，这一进程里 `assistant.identity()` 也必须给新分支。"""
    from pet.assistant import harness_session as session_mod

    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, _written, config = _panel(tmp_path, client=client)
    _fail_writes(monkeypatch)
    recall_mod.recall_message(panel, turn_id="turn:t1")

    assistant = session_mod.HarnessAssistant.__new__(session_mod.HarnessAssistant)
    assistant.config = config
    assistant.profile_id = "profile:test"
    assistant.backend_id = "backend:test"
    assert assistant.identity("sess-one").branch_id == "branch:recall-abc", (
        "登记没落盘就又写回旧分支：同一段历史会被写第二遍")


def test_a_retry_writes_the_pending_record_and_the_next_attempt_is_full_success(
        tmp_path, monkeypatch):
    """重试：再撤一次同一条就把记录补写进盘（之后才是完全成功）。"""
    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, _written, config = _panel(tmp_path, client=client)
    _fail_writes(monkeypatch)
    first = recall_mod.recall_message(panel, turn_id="turn:t1")
    assert first.ok is False

    monkeypatch.undo()
    second = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert second.ok is True, second
    assert second.branch_record == "saved"
    assert recall_mod.branch_record_state(config, "sess-one") == "saved"


def test_a_restart_after_a_failed_write_says_the_record_is_missing(tmp_path, monkeypatch):
    """重启（内存清空）：记录确实不在盘上 ⇒ 状态如实是 absent，而不是假装 saved。"""
    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, _written, config = _panel(tmp_path, client=client)
    _fail_writes(monkeypatch)
    recall_mod.recall_message(panel, turn_id="turn:t1")
    assert recall_mod.branch_record_state(config, "sess-one") == "memory_only"

    recall_mod.reset_memory()          # 模拟重启
    assert recall_mod.branch_record_state(config, "sess-one") == "absent"
    assert recall_mod.current_branch(config, "sess-one") == "", (
        "重启之后没有记录就是没有记录：不凭空编一个分支")


def test_the_normal_path_still_reports_full_success(tmp_path):
    """正常路径不变：写盘成功 ⇒ STATUS_OK + branch_record=saved + 一句普通回执。"""
    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, written, config = _panel(tmp_path, client=client)
    _confirm_empty(config)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is True and outcome.branch_record == "saved"
    assert outcome.reason == ""
    assert recall_mod.branch_record_state(config, "sess-one") == "saved"
    assert [kind for kind, _m in written["notices"]] == ["flash"], written["notices"]


# ================================================================ 8. worker 期间切换会话（A → B）
def _switching_panel(tmp_path, client, *, start="sess-A", other="sess-B"):
    panel, lane, written, config = _panel(tmp_path, client=client, session_id=start)
    state = {"session": start}
    panel._current_session_id = lambda: state["session"]
    return panel, lane, written, config, state, other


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


@pytest.mark.parametrize("failure", ["corrupt", "unwritable"])
def test_switched_session_branch_record_failure_is_never_reported_as_recorded(
        tmp_path, monkeypatch, failure):
    """A→B 时分支记录没落盘：不许报 OK / “新分支已记录”，要如实说未保存。"""
    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, written, config, state, other = _switching_panel(tmp_path, client)
    panel.set_input_text("B 里没发出去的话")
    written["stashed"] = 0
    if failure == "corrupt":
        path = Path(recall_mod._branches_path(config))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
    else:
        _fail_writes(monkeypatch)
    _switch_after_worker(monkeypatch, state, other)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is False
    assert outcome.status == recall_mod.STATUS_RESTORED_UNSAVED, outcome.status
    assert outcome.restored is True, "服务端 fork 事实不许被掩盖"
    assert outcome.branch_record == "memory_only", outcome.branch_record
    assert "分支记录没保存" in outcome.reason, outcome.reason
    shown = _shown_notices(written)
    assert "分支记录没保存" in shown, shown
    assert "新分支已记录" not in shown, shown
    assert "没有覆盖当前输入" in shown, shown
    assert any("服务端" in fact for fact in outcome.facts), outcome.facts
    assert written["text"] == "B 里没发出去的话", "当前 B 输入被改动了"
    assert written["stashed"] == 0, "切换后不许把 B 的输入当成本次撤回目标去写草稿"
    from pet.assistant import composer_draft

    draft = composer_draft.store_for_owner(panel, _target_owner()).read()
    assert draft.ok and draft.draft.text == "发错的这一句", draft
    assert recall_mod.current_branch(config, "sess-A") == "branch:recall-abc"


def test_switched_session_draft_failure_never_promises_visible_draft(
        tmp_path, monkeypatch):
    """A→B 时目标草稿写盘失败：不许报 OK，也不许承诺“回到原会话可见草稿”。"""
    from pet.assistant import composer_draft
    from pet.assistant.draft_store import DraftWrite

    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, written, config, state, other = _switching_panel(tmp_path, client)
    panel.set_input_text("B 里没发出去的话")
    written["stashed"] = 0

    class _FailingStore:
        def read(self):
            return SimpleNamespace(ok=False, state=draft_mod.READ_MISSING, draft=None)

        def write(self, *_args, **_kwargs):
            return DraftWrite(False, "draft_write_failed", "助手目录不可写")

    monkeypatch.setattr(composer_draft, "store_for_owner",
                        lambda _panel, _owner: _FailingStore())
    _switch_after_worker(monkeypatch, state, other)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is False, "草稿写失败不许报完全成功"
    assert outcome.status == recall_mod.STATUS_RESTORED_UNSAVED, outcome.status
    assert outcome.restored is True, "服务端 fork 事实不许被掩盖"
    assert outcome.branch_record == "saved", outcome.branch_record
    assert "草稿" in outcome.reason and "没保存" in outcome.reason, outcome.reason
    assert any("服务端" in fact for fact in outcome.facts), outcome.facts
    shown = _shown_notices(written)
    assert "没有覆盖当前输入" in shown, shown
    assert "草稿没保存" in shown, shown
    assert "回到原会话可见草稿" not in shown, shown
    assert "新分支已记录" in shown, shown
    assert written["text"] == "B 里没发出去的话", "当前 B 输入被改动了"
    assert written["stashed"] == 0
    assert recall_mod.branch_record_state(config, "sess-A") == "saved"


def test_switched_session_both_failures_state_fork_and_keep_current_input(
        tmp_path, monkeypatch):
    """分支记录与草稿都失败：两件事都说清，fork 事实保留，当前 B 输入不覆盖。"""
    from pet.assistant import composer_draft
    from pet.assistant.draft_store import DraftWrite

    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, written, _config, state, other = _switching_panel(tmp_path, client)
    panel.set_input_text("B 里没发出去的话")
    written["stashed"] = 0
    _fail_writes(monkeypatch)

    class _FailingStore:
        def read(self):
            return SimpleNamespace(ok=False, state=draft_mod.READ_MISSING, draft=None)

        def write(self, *_args, **_kwargs):
            return DraftWrite(False, "draft_write_failed", "助手目录不可写")

    monkeypatch.setattr(composer_draft, "store_for_owner",
                        lambda _panel, _owner: _FailingStore())
    _switch_after_worker(monkeypatch, state, other)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.status == recall_mod.STATUS_RESTORED_UNSAVED
    assert outcome.restored is True
    assert "分支记录" in outcome.reason and "草稿" in outcome.reason, outcome.reason
    shown = _shown_notices(written)
    assert "分支记录" in shown and "草稿" in shown, shown
    assert "新分支已记录" not in shown, shown
    assert "回到原会话可见草稿" not in shown, shown
    assert "没有覆盖当前输入" in shown, shown
    assert "服务端" in shown, shown
    assert written["text"] == "B 里没发出去的话" and written["stashed"] == 0


def test_switched_session_success_still_reports_target_draft_when_healthy(tmp_path,
                                                                         monkeypatch):
    """正常 A→B：分支已落盘且目标草稿已写入，才说“回到原会话可见草稿”。"""
    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, written, config, state, other = _switching_panel(tmp_path, client)
    panel.set_input_text("B 里没发出去的话")
    written["stashed"] = 0
    _switch_after_worker(monkeypatch, state, other)

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is True and outcome.branch_record == "saved"
    shown = _shown_notices(written)
    assert "新分支已记录" in shown, shown
    assert "没有覆盖当前输入" in shown, shown
    assert "回到原会话可见草稿" in shown, shown
    assert written["text"] == "B 里没发出去的话" and written["stashed"] == 0
    from pet.assistant import composer_draft

    draft = composer_draft.store_for_owner(panel, _target_owner()).read()
    assert draft.ok and draft.draft.text == "发错的这一句"
    assert recall_mod.branch_record_state(config, "sess-A") == "saved"


def test_unswitched_draft_failure_is_not_reported_as_full_success(tmp_path):
    """非切换会话同样检查目标草稿落盘：写失败不许报 OK。"""
    recall_mod.reset_in_flight()
    recall_mod.reset_memory()
    client = _FakeRecorder(events=_intent_events(), blob="发错的这一句")
    panel, _lane, written, config = _panel(tmp_path, client=client)
    panel._stash_draft = lambda: False

    outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

    assert outcome.ok is False
    assert outcome.status == recall_mod.STATUS_RESTORED_UNSAVED, outcome.status
    assert outcome.branch_record == "saved"
    assert "草稿" in outcome.reason and "没保存" in outcome.reason, outcome.reason
    shown = _shown_notices(written)
    assert "草稿没保存" in shown, shown
    assert recall_mod.branch_record_state(config, "sess-one") == "saved"
