# -*- coding: utf-8 -*-
"""旧引擎撤回 B1+B2：回合身份（写路径盖章）+ 唯一读侧（历史注入 / 面板显示 / 摘要）。

本文件**先写反例**（第一版是红的），四条反例逐条钉住：

1. `test_a_late_answer_of_the_old_run_stays_on_the_old_branch`
   —— fork 之后**旧 run 的迟到回答**仍属原分支，新分支看不见它（B1）；
2. `test_the_next_real_request_carries_only_the_canonical_history`
   —— 下一次**真实发送**的请求体（`service.send` 收到的 messages）只含活动分支的历史（B2）；
3. `test_the_panel_shows_only_the_canonical_history`
   —— 面板读侧（`_load_session`）走同一个读取器，被撤回那条不再上屏（B2）；
4. `test_an_old_session_without_a_branch_record_is_byte_identical`
   —— 没有 sidecar 的旧会话：不建文件、不多键、请求体与改造前逐条相同（兼容）。

再加四条正向守卫：新分支上的回合盖自己的分支、未盖章的消息属于默认分支、
同一进程两个回合各绑各的（含重启后的兜底）、摘要压缩读的是同一份 canonical 历史。

装配复用 `tests/test_assistant_panel.py` 的 `_FakeService` / `_panel`（不跑线程、不联网、
不调用任何真实模型）。**不做**（见 `evidence/45/RECALL-R2B-B1B2.md`）：嵌套 fork、
运行中撤回（先 stop、等真实静止、再 fork）。
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import session_branches as branch_mod  # noqa: E402
from pet.assistant import turn as asst_turn  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from tests.test_assistant_panel import _FakeService, _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

RECALLED = "要撤回的这条"
RECALLED_ANSWER_PLACEHOLDER = "（这一轮还没回答）"


# ------------------------------------------------------------------ 辅助
def _finish(service, panel, text: str) -> str:
    """让在途回合真的收口（正文落盘）并等写盘落地。"""
    rid = service.sent[-1][2]
    service.finished.emit(rid, text)
    _pump_deferred()
    asst_session.store(panel.config).flush()
    return rid


def _raw_messages(cfg, session_id) -> list:
    """磁盘上的**原始**消息字典（要断言键名，不能用 `ChatMessage` 抹平）。"""
    path = asst_session.session_path(cfg, session_id)
    return list(json.loads(path.read_text(encoding="utf-8"))["messages"])


def _visible(cfg, session_id) -> list:
    path = asst_session.session_path(cfg, session_id)
    messages = [ChatMessage.from_dict(item) for item in _raw_messages(cfg, session_id)]
    return [message.content for message in branch_mod.visible_messages(path, messages)]


def _open_fork(panel, *, recalled: str) -> tuple:
    """在"撤回这一条"的位置开一条新分支（R2b 数据层就是唯一的 fork 入口）。"""
    cfg = panel.config
    session_id = panel._current_session_id()
    path = asst_session.session_path(cfg, session_id)
    flat = list(panel.session.messages)
    cut = next(index for index, message in enumerate(flat)
               if message.content == recalled)
    asst_session.store(cfg).flush()
    branch, _added = branch_mod.fork_session(path, session_id, cut, flat_length=len(flat))
    return branch, path


def _two_turns_then_recall_pending_second_turn(tmp_path):
    """① 一轮收口 → ② 第二轮**派发但还没回答** → ③ 撤回第二轮那条 → 返回迟到前的现场。

    这正是用户在运行中撤回的现场：第二轮已经在飞，fork 发生在它落地**之前**。
    """
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    panel.set_input_text(RECALLED)
    panel.send_message()
    app.processEvents()
    asst_session.store(cfg).flush()
    branch, path = _open_fork(panel, recalled=RECALLED)
    return panel, service, cfg, branch, path


# ================================================================ 1. B1 迟到归属
def test_a_late_answer_of_the_old_run_stays_on_the_old_branch(tmp_path):
    """fork 之后旧 run 的回答才到：它带**旧**分支的身份，新分支看不见它。"""
    panel, service, cfg, branch, path = _two_turns_then_recall_pending_second_turn(tmp_path)
    session_id = panel._current_session_id()
    _finish(service, panel, "迟到的回答")

    raw = _raw_messages(cfg, session_id)
    late = next(item for item in raw if item["content"] == "迟到的回答")
    assert str(late.get("branch_id") or "") == "", (
        "旧 run 的迟到回答属于**原**分支（= 默认分支，缺键即 main）；"
        f"它被盖成了 {late.get('branch_id')!r}")
    assert branch not in json.dumps(raw, ensure_ascii=False), "新分支的消息还没出现，旧消息不许被改写"

    visible = _visible(cfg, session_id)
    assert "迟到的回答" not in visible, "迟到回答不许进入新分支的可见历史"
    assert RECALLED not in visible, "被撤回那条不许进入新分支的可见历史"
    assert visible == ["第一条", "回答一"]
    # 旧分支仍是审计面：它在默认分支上看得见（一条都没被删）。
    everything = [ChatMessage.from_dict(item) for item in raw]
    on_main = branch_mod.visible_messages(path, everything, branch_id=branch_mod.DEFAULT_BRANCH)
    assert [message.content for message in on_main] == [
        "第一条", "回答一", RECALLED, "迟到的回答"]


# ================================================================ 2. B2 真实请求体
def test_the_next_real_request_carries_only_the_canonical_history(tmp_path):
    """下一次真发出去的请求体里，撤回那条与迟到回答**一条都不在**。"""
    panel, service, cfg, _branch, _path = _two_turns_then_recall_pending_second_turn(tmp_path)
    _finish(service, panel, "迟到的回答")

    panel.set_input_text("改写之后的问题")
    panel.send_message()
    app.processEvents()
    body = service.sent[-1][0]
    assert body[0]["role"] == "system"
    assert body[-1]["content"] == "改写之后的问题"
    history = [str(item["content"]) for item in body[1:-1]]
    assert len(history) == 2, history
    assert all("第一条" in line or "回答一" in line for line in history), history
    joined = "\n".join(str(item["content"]) for item in body)
    assert RECALLED not in joined, "被撤回那条不许进请求体"
    assert "迟到的回答" not in joined, "旧分支的迟到回答不许进新分支的请求体"


def test_the_request_body_history_is_exactly_the_visible_messages(tmp_path):
    """集合断言：请求体的历史段与 `visible_messages()` 一一对应（不自己拼第二份）。"""
    panel, service, cfg, _branch, _path = _two_turns_then_recall_pending_second_turn(tmp_path)
    session_id = panel._current_session_id()
    _finish(service, panel, "迟到的回答")
    expected = _visible(cfg, session_id)          # 发这一句**之前**的可见历史
    panel.set_input_text("再问一句")
    panel.send_message()
    app.processEvents()

    body = service.sent[-1][0]
    history = "".join(str(item["content"]) for item in body[1:-1])
    assert expected == ["第一条", "回答一"]
    for content in expected:
        assert content in history, f"可见历史里的一条没有进请求体：{content}"
    for hidden in (RECALLED, "迟到的回答"):
        assert hidden not in history


# ================================================================ 3. B2 面板读侧
def test_the_panel_shows_only_the_canonical_history(tmp_path):
    """重开这一条会话：撤回那条与迟到回答都不上屏（读侧走同一个读取器）。"""
    panel, service, cfg, _branch, _path = _two_turns_then_recall_pending_second_turn(tmp_path)
    _finish(service, panel, "迟到的回答")
    panel._load_session()
    app.processEvents()
    shown = [bubble.text() for bubble in panel._bubbles]
    joined = "\n".join(shown)
    assert "第一条" in joined and "回答一" in joined
    assert RECALLED not in joined, "被撤回那条不许上屏"
    assert "迟到的回答" not in joined, "旧分支的迟到回答不许上屏"


# ================================================================ 4. 兼容
def test_an_old_session_without_a_branch_record_is_byte_identical(tmp_path):
    """没 fork 过的会话：不建 sidecar、消息不多键、请求体与改造前逐条相同。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("老会话第一句")
    panel.send_message()
    _finish(service, panel, "老回答")
    session_id = panel._current_session_id()
    path = asst_session.session_path(cfg, session_id)

    raw = _raw_messages(cfg, session_id)
    assert [item["content"] for item in raw] == ["老会话第一句", "老回答"]
    assert all("branch_id" not in item for item in raw), "没有 fork 过就不许多出分支键"
    assert not branch_mod.sidecar_path(path).exists(), "读/写路径都不许顺手建分支记录"

    panel.set_input_text("老会话第二句")
    panel.send_message()
    app.processEvents()
    history = [str(item["content"]) for item in service.sent[-1][0][1:-1]]
    assert len(history) == 2
    assert "老会话第一句" in history[0] and "老回答" in history[1]


def test_an_unstamped_message_belongs_to_the_default_branch(tmp_path):
    """缺键 = 默认分支这条规则本身：绕过盖章写进来的消息不进新分支，但也没被删。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    session_id = panel._current_session_id()
    path = asst_session.session_path(cfg, session_id)
    branch, _added = branch_mod.fork_session(
        path, session_id, 0, flat_length=len(panel.session.messages))
    # 老代码的写法：直接进内存快照再整份保存（不经过盖章点）。
    panel.session.messages.append(ChatMessage("user", "没盖章的一条"))
    asst_session.store(cfg).save(panel.session)
    asst_session.store(cfg).flush()

    raw = _raw_messages(cfg, session_id)
    loose = next(item for item in raw if item["content"] == "没盖章的一条")
    assert str(loose.get("branch_id") or "") == "", "没盖章就不写键，缺键即默认分支"
    assert branch_mod.active_branch(path) != branch_mod.DEFAULT_BRANCH
    assert "没盖章的一条" not in _visible(cfg, session_id), "默认分支的消息不进新分支"
    on_main = [m.content for m in branch_mod.visible_messages(
        path, [ChatMessage.from_dict(item) for item in raw], branch_id=branch_mod.DEFAULT_BRANCH)]
    assert on_main == ["第一条", "回答一", "没盖章的一条"], "旧分支仍是审计面，一条都没被删"
    assert branch  # 新分支确实开出来了


def test_a_turn_after_the_fork_writes_on_the_new_branch(tmp_path):
    """fork 之后开的新回合：它自己的消息盖新分支，别处的旧消息不进来。"""
    panel, service, cfg, branch, path = _two_turns_then_recall_pending_second_turn(tmp_path)
    session_id = panel._current_session_id()
    _finish(service, panel, "迟到的回答")
    panel.set_input_text("新问题")
    panel.send_message()
    _finish(service, panel, "新回答")

    raw = _raw_messages(cfg, session_id)
    for content in ("新问题", "新回答"):
        item = next(entry for entry in raw if entry["content"] == content)
        assert item.get("branch_id") == branch, f"{content} 应该盖新分支"
    assert _visible(cfg, session_id) == ["第一条", "回答一", "新问题", "新回答"]


def test_a_run_bound_to_the_old_branch_does_not_follow_the_new_one(tmp_path):
    """同一进程里两个回合各绑各的分支：旧 run 的迟到写入不被新回合的绑定带走。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    session_id = panel._current_session_id()
    path = asst_session.session_path(cfg, session_id)
    old_run = asst_turn.prepare_turn(cfg, user_text="还没回答", session=panel.session).run_id
    branch, _added = branch_mod.fork_session(
        path, session_id, 0, flat_length=len(panel.session.messages))
    new_run = asst_turn.prepare_turn(cfg, user_text="新分支上的话", session=panel.session).run_id
    assert branch_mod.branch_for_run(path, new_run) == branch

    late = ChatMessage("assistant", "旧 run 的迟到回答")
    assert asst_session.stamp_for_write(
        cfg, panel.session, (late,), run_id=old_run) == branch_mod.DEFAULT_BRANCH
    assert late.branch_id == "", "旧 run 盖的是它开跑时的分支（默认分支 = 不写键）"

    # 重启（绑定丢了）之后，同一个 runId 退回"现在的活动分支"，不猜一条旧分支。
    branch_mod.forget_runs()
    loose = ChatMessage("assistant", "重启后才写进来的一条")
    assert branch_mod.stamp_for_write(path, (loose,), run_id=old_run) == branch
    assert loose.branch_id == branch


# ================================================================ 5. 摘要也读同一份
def test_the_summary_reads_the_same_canonical_history(tmp_path, monkeypatch):
    """滚动摘要是**提示词可见**的写入者：它读的必须是同一条 canonical 历史。"""
    panel, service, cfg, _branch, _path = _two_turns_then_recall_pending_second_turn(tmp_path)
    session_id = panel._current_session_id()
    _finish(service, panel, "迟到的回答")

    seen: dict = {}

    def _capture(**kwargs):
        seen.update(kwargs)
        return False

    from pet.chat import compaction as compaction_mod

    monkeypatch.setattr(compaction_mod, "schedule_compaction", _capture)
    plan = asst_turn.prepare_turn(cfg, user_text="下一句", session=panel.session)
    assert asst_turn.schedule_compaction_for(
        cfg, plan, store=asst_session.store(cfg), provider=None) is False
    contents = [message.content for message in seen["messages"]]
    assert contents == ["第一条", "回答一"], contents
    assert session_id  # 这条会话确实是被 fork 的那一条
