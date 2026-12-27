"""Bind the goal strip's user gesture to the open Harness turn lane."""

import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace

from ..harness_client.errors import HarnessProtocolError, HarnessRpcError
from ..harness_client.projection import (
    MODEL_MESSAGE_CATEGORY, TERMINAL_CATEGORY, SessionProjection, durable_from_envelope,
)
from .goal_action_history import GoalAction
from .goal_page import GoalPage
from .harness_context import continuation_text
from .harness_projection import HarnessProjection
from .memory_turn_refs import open_readonly, store_root_of

log = logging.getLogger(__name__)
_MAX_TURN_EVENTS = 4000
#: 一轮超过投影窗口时的尾部读取：终态一定在最后一页，往前翻只为了带上它前面那条
#: 模型答复。页数有硬上限，内存因此有界——超限不再等于"这一轮读不到"。
_TAIL_PAGE_EVENTS = 512
_TAIL_PAGE_LIMIT = 4
_AUTO_SUBMISSION_PREFIX = "submission:feiyu-auto-goal-v1-"
#: 这一轮确实没有可核对的结算事实（记录缺失 / 没绑定回合 / 没有终态）。
_NO_SETTLED_TURN = "目标的当前修订没有可核对的已结算回合，不自动提交。"
_NO_TERMINAL = "目标上一轮没有读到终态，不自动提交。"


class Refusal(str):
    """一次续作**被本地拒掉**的原因：仍然是那句话本身，外加一条事实。

    用 `str` 子类是为了让既有调用方（`accepted, reason = submit(...)`、把原因原样上屏、
    拼进日志）一个字都不用改——它还是那句话。另带以下事实：

    * `ack_pending`：提交可能已受理，必须等待原会话核对回执。

    * `retry_after`：**下一次条件满足时可以再试**（面板还在忙 / 附件取材到点 / 装配没回来 /
      引擎这一刻连不上）。自动续作见到它只把决定留在等待区、等下一次真实事件再重读，
      **不许**记成永久停因，也不许当场自转重试；
    * `basis_changed`：这条决定抄下来的基准回合已经过时——目标当前修订自己的已结算回合
      确实换了另一轮。只有这种被回执证实的变化才允许自动续作去掉 `after_turn` 再试一次。

    2026-12-12 的缺陷：一次"附件准备超时"被当成 `False` 写进 `_stop_reasons`，于是那条
    目标从此再也不会自动续作——原因对，处置错。
    """

    retry_after = False
    basis_changed = False

    def __new__(cls, text: str, *, retry_after: bool = False, basis_changed: bool = False,
                ack_pending: bool = False):
        obj = super().__new__(cls, str(text))
        obj.ack_pending = ack_pending
        obj.retry_after = bool(retry_after)
        obj.basis_changed = bool(basis_changed)
        return obj


def awaiting_ack(panel, scope):
    return any(scope.matches(identity) for identity in getattr(panel, '_pending_submissions', ()))


def automatic_display(number):
    return f"自动继续目标（第 {number} 次）"


def tag_automatic_submission(submission, number):
    if not submission.payload.get("goalContinuation") or number < 1:
        raise ValueError("automatic submission requires a goal continuation and sequence number")
    suffix = submission.submission_id.removeprefix("submission:")
    return replace(submission, submission_id=f"{_AUTO_SUBMISSION_PREFIX}{number}-{suffix}")


def automatic_submission_number(submission_id):
    if not isinstance(submission_id, str) or not submission_id.startswith(_AUTO_SUBMISSION_PREFIX):
        return 0
    value, sep, suffix = submission_id[len(_AUTO_SUBMISSION_PREFIX):].partition("-")
    if sep and len(suffix) == 24 and all(c in "0123456789abcdef" for c in suffix):
        return int(value) if 0 < len(value) <= 10 and value.isascii() and value.isdigit() else 0
    return 0


def goals_bound_to_turn(root, turn_id, *, workspace_id):
    """这条已结算回合创建或最后推进的目标（持久化事实，按目标 id 排序）。

    两个绑定都来自引擎落盘的记录，不看时间戳：
    * `basisEventId` 指向这一轮的开场用户消息——模型用 `goal.create` 建的目标带它，
      用户经 `goal.create` RPC 建的目标不带；
    * `lastTurnId` 是目标最后一次折叠进记录的那一轮——续作回合结束后就是它。

    定位只看**本工作区 + 本回合**：不拿一张全局页再在内存里筛（页会把这一轮挤出去）。
    某条记录的 JSON 坏了只跳过那一条并写一条点名诊断，不让同一轮里其它目标一起消失。
    """
    turn = str(turn_id or "")
    if not root or not turn:
        return ()
    if not workspace_id:
        raise ValueError("缺少执行引擎的工作区身份")
    db, problem = open_readonly(root)
    if db is None:
        raise RuntimeError(problem)
    with closing(db):
        # 一条坏 JSON 不许让整轮的发现都失败：`json_valid` 先把它挡在页外，再单独
        # 点名是哪几条；否则 SQLite 的 `malformed JSON` 会让同一轮里其它目标一起消失。
        rows = db.execute(
            "SELECT goal_id, document FROM harness_goal "
            "WHERE json_valid(document) "
            "AND json_extract(document, '$.workspaceId') = ? "
            "AND (json_extract(document, '$.lastTurnId') = ? "
            "OR json_extract(document, '$.basisEventId') IN ("
            "SELECT event_id FROM events WHERE turn_id = ? "
            "AND category = 'user_intent' AND published_at IS NOT NULL)) ORDER BY goal_id",
            (workspace_id, turn, turn),
        ).fetchall()
        broken = [goal_id for (goal_id,) in db.execute(
            "SELECT goal_id FROM harness_goal WHERE NOT json_valid(document) ORDER BY goal_id")]
    if broken:
        log.warning("目标记录 JSON 解析失败，本轮发现跳过 %d 条：%s",
                    len(broken), "、".join(broken[:8]))
    return tuple(goal_id for (goal_id, _document) in rows)


def goal_ids_in_tool_results(client, digests):
    """模型目标工具自己交出来的结果（`{goalId, status}`），按引用读回。

    只用来补 `goal.update`：它不写 `basisEventId` / `lastTurnId`，store 里没有
    回合与目标的连接；这一次工具结果的 blob 是唯一把「这一轮」和「哪个目标」
    连起来的落盘事实。读不出来就报告失败，由发现队列在下一次真实事件重试。
    """
    found = {}
    for digest in dict.fromkeys(digests):
        payload = json.loads(client.read_blob_text(digest))
        goal_id = payload.get("goalId") if isinstance(payload, dict) else None
        if not isinstance(goal_id, str) or not goal_id.startswith("goal:"):
            raise ValueError(f"目标工具结果缺少有效身份：{digest}")
        found[goal_id] = None
    return tuple(found)


def recorded_automatic_turns(root, candidates):
    db, problem = open_readonly(root)
    if db is None:
        raise RuntimeError(problem)
    with closing(db):
        return {turn_id for turn_id, event_id, submission_id in candidates if db.execute(
            "SELECT 1 FROM turns AS t JOIN acceptances AS a "
            "ON a.session_id = t.session_id AND a.branch_id = t.branch_id "
            "AND a.submission_id = t.submission_id "
            "WHERE t.turn_id = ? AND a.admitted_event_id = ? AND a.submission_id = ? "
            "AND EXISTS (SELECT 1 FROM harness_goal_events AS g "
            "WHERE g.mutation_id = 'goal-start:' || g.goal_id || ':' || t.turn_id)",
            (turn_id, event_id, submission_id),
        ).fetchone()}


def _turn_events(db, scope, turn_id):
    """这一轮的事件（有界）：短回合整轮读，长回合只读终态之前的尾部若干页。

    终态事件的 sequence 由 `turns.terminal_event_id` 给出，尾部读以它为锚：最后一页
    必然含终态，再往前翻只为了带上终态前面那条模型答复；页数有硬上限，所以 4000+
    事件的回合也不会把整轮读进内存。
    """
    session_id, branch_id, terminal_sequence = scope
    (count,) = db.execute(
        "SELECT COUNT(*) FROM events WHERE session_id = ? AND branch_id = ? AND turn_id = ? "
        "AND published_at IS NOT NULL",
        (session_id, branch_id, turn_id),
    ).fetchone()
    if count <= _MAX_TURN_EVENTS:
        return tuple(durable_from_envelope(json.loads(envelope)) for (envelope,) in db.execute(
            "SELECT envelope FROM events WHERE session_id = ? AND branch_id = ? AND turn_id = ? "
            "AND published_at IS NOT NULL ORDER BY sequence",
            (session_id, branch_id, turn_id),
        ))
    events: list = []
    ceiling = int(terminal_sequence)
    for _page in range(_TAIL_PAGE_LIMIT):
        rows = db.execute(
            "SELECT envelope FROM events WHERE session_id = ? AND branch_id = ? AND turn_id = ? "
            "AND published_at IS NOT NULL AND sequence <= ? ORDER BY sequence DESC LIMIT ?",
            (session_id, branch_id, turn_id, ceiling, _TAIL_PAGE_EVENTS),
        ).fetchall()
        # 页是倒序取的；插到最前面时整页翻回来，累积窗口仍然是正序。
        events[:0] = [durable_from_envelope(json.loads(envelope))
                      for (envelope,) in reversed(rows)]
        if len(rows) < _TAIL_PAGE_EVENTS:
            break
        if any(event.category == TERMINAL_CATEGORY for event in events) and any(
                event.category == MODEL_MESSAGE_CATEGORY for event in events):
            break
        ceiling = events[0].sequence - 1
    return tuple(events)


def _previous_view(root, goal, *, why=None):
    """Project only the published turn named by this exact goal revision.

    `why`（可选）在返回 `None` 时追加**真实原因**：自动续作拿它上屏，不再把"读不到"
    冒充成"这一轮没有结算"。手动「继续」不需要它。
    """
    def refuse(reason):
        if why is not None:
            why.append(reason)
        return None

    db, problem = open_readonly(root)
    if db is None:
        log.debug("目标上一轮读不到：%s", problem)
        return refuse(f"读不到执行引擎的会话库：{problem}")
    try:
        with closing(db):
            row = db.execute(
                "SELECT document FROM harness_goal WHERE goal_id = ? AND revision = ?",
                (goal.goal_id, goal.revision),
            ).fetchone()
            if row is None:
                return refuse(_NO_SETTLED_TURN)
            record = json.loads(row[0])
            turn_id = record.get("lastTurnId")
            if not turn_id and record.get("basisEventId"):
                basis = db.execute(
                    "SELECT envelope FROM events WHERE event_id = ? AND category = 'user_intent' "
                    "AND published_at IS NOT NULL", (record["basisEventId"],),
                ).fetchone()
                if basis is not None:
                    event = durable_from_envelope(json.loads(basis[0]))
                    if event.payload.get("intentKind") == "user_message":
                        turn_id = event.identity.turn_id
            if not turn_id:
                return refuse(_NO_SETTLED_TURN)
            scope = db.execute(
                "SELECT t.session_id, t.branch_id, e.sequence FROM turns AS t "
                "JOIN events AS e ON e.event_id = t.terminal_event_id "
                "WHERE t.turn_id = ? AND t.terminal_event_id IS NOT NULL",
                (turn_id,),
            ).fetchone()
            if scope is None:
                return refuse(_NO_SETTLED_TURN)
            events = _turn_events(db, scope, turn_id)
        if not events:
            return refuse(_NO_SETTLED_TURN)
        projection = SessionProjection(events[0].identity.session(), max_events=_MAX_TURN_EVENTS)
        projection.apply_recent(events)
        view = HarnessProjection(projection).snapshot()
        if (view.session_id, view.branch_id, view.terminal_turn_id) == (*scope[:2], turn_id) and view.is_terminal:
            return view
        return refuse(_NO_TERMINAL)
    except (sqlite3.Error, ValueError, TypeError, AttributeError, HarnessProtocolError) as error:
        log.warning("目标上一轮读不到", exc_info=True)
        return refuse(f"读取目标上一轮终态失败：{type(error).__name__}: {error}")


#: 用户点了「继续」但目标没能进入可续作状态（预算仍卡着、修订冲突、读不回来）。
_RESUME_REFUSED = "目标没有恢复成可继续的状态，请先处理卡片上列出的原因。"


def _resume_for_gesture(connection, goal):
    """用户点「继续」＝本人的显式恢复：先发 `goal.resume`，返回恢复后的记录。

    引擎的续作受理只认 `active`（`goals/conversation.rs::admit_inner`：a continuation
    is **not** a person resuming），暂停/等回答/被阻塞的目标必须由这一次手势恢复再提交。
    恢复不了就带着原因拒绝，不提交一个必然被引擎拒掉的回合。
    """
    page = GoalPage(connection)
    if not page.resume(goal.goal_id, goal.revision):
        return None, page.last_reason() or _RESUME_REFUSED
    resumed = page.card(goal.goal_id)
    if resumed is None or resumed.status != "active":
        return None, page.last_reason() or _RESUME_REFUSED
    return resumed, ""


def resume_goal(owner, goal_id):
    from .goal_conversation_card import goal_connection

    connection = goal_connection(owner)
    if connection is None:
        return False, "无法连接执行引擎，请刷新后再继续目标。"
    page = GoalPage(connection)
    page.load()
    goal = page.card(goal_id)
    if goal is None:
        return False, page.last_reason() or _RESUME_REFUSED
    return submit(owner, connection, goal)


def submit(owner, connection, goal, *, automatic_number=0, after_turn=None):
    lane = owner._harness_lane
    if owner._busy or owner.preparing_attachments() or lane.turn is not None:
        # 用户/面板正忙：等它过去就能续，不是这条目标的问题。
        return False, Refusal("当前对话还在处理上一轮，请等它结束后再继续目标。",
                              retry_after=True)
    assistant = lane.assistant()
    if assistant is None or assistant._client is not connection.client():
        return False, Refusal("执行引擎连接已变更，请刷新后再继续。", retry_after=True)
    if not automatic_number and after_turn is None and goal.status != "active":
        # 自动续作（`automatic_number > 0`）永远不恢复暂停的目标：用户暂停必须由人
        # 解除，不能被下一轮自动续作顺手复活。这里只是把「继续」那一下手势落成
        # 引擎认可的显式 `goal.resume`。
        before_scope = None
        if callable(getattr(lane, "composer_owner", None)):
            try:
                before_scope = lane.composer_owner()
            except Exception:  # noqa: BLE001 - 轻量宿主没有分支登记
                before_scope = None
        goal, refusal = _resume_for_gesture(connection, goal)
        if goal is None:
            return False, refusal
        if (owner._harness_lane is not lane or lane.assistant() is not assistant
                or assistant._client is not connection.client()):
            return False, Refusal("执行引擎连接已变更，请刷新后再继续。", retry_after=True)
        if owner._busy or lane.turn is not None:
            return False, Refusal("当前对话还在处理上一轮，请等它结束后再继续目标。",
                                  retry_after=True)
        if before_scope is not None and callable(getattr(lane, "composer_owner", None)):
            try:
                if lane.composer_owner() != before_scope:
                    return False, Refusal("会话已切换，请重新继续目标。", retry_after=True)
            except Exception:  # noqa: BLE001
                pass
    root = store_root_of(connection) or getattr(assistant, "root", "")
    why = []
    view = _previous_view(root, goal, why=why)
    # 显式手势可在打开的对话继续工作区目标。自动决定只属于原会话和分支。
    scope = None
    if automatic_number or after_turn is not None:
        if view is None:
            return False, why[-1] if why else _NO_SETTLED_TURN
        scope = lane.composer_owner()
        if not scope.session_id or not scope.branch_id or not scope.matches(view):
            return False, Refusal("请切回目标的原会话和分支后继续。", retry_after=True)
        if after_turn is not None and view.terminal_turn_id != after_turn:
            return False, Refusal(_NO_SETTLED_TURN, basis_changed=True)
    previous = "\n\n没有取到上一轮目标答复；不要把当前对话的其他答复当作目标进展。"
    if view is not None:
        previous = "\n\n上一轮答复：\n" + (view.body or "（没有正文）")
        previous += "\n" + continuation_text(view)
    heading = "未覆盖判据" if goal.uncovered else "必需判据"
    rows = goal.criteria()
    if any(not isinstance(row.get("id"), str) or not row.get("statement") for row in rows):
        return False, "无法核对目标判据，请刷新后再试。"
    selected = set(goal.uncovered) or {c["id"] for c in rows if c.get("required")}
    criteria = "\n".join(f"- [{row['id']}] {row['statement']}" for row in rows
                         if row.get("id") in selected)
    # 引擎 2026-12-11 起 `objective` 恒等于用户原话（`basis`），模型自己拟的那句住在
    # `objectiveLabel`；两者相同（或无标签）时引擎不写，这里也就不多摆一行。
    statement = f"用户原话：{goal.objective}"
    label = str(getattr(goal, "objective_label", "") or "")
    if label and label != goal.objective:
        statement += f"\n模型归纳：{label}"
    body = f"{statement}\n{heading}：\n{criteria or '（未列出）'}{previous}"
    history = owner.goal_action_history

    display = automatic_display(automatic_number) if automatic_number else f"继续目标：{goal.objective}"

    def record(turn):
        action = GoalAction.of("resume", goal, (), turn.harness_turn_id,
                               display_text=display if automatic_number else "")
        history.accept(history.wire_scope(turn.identity), action, before=owner._answer_bubble())

    rejection = []
    accepted = lane.send_text(body, display_text=display,
                              goal_continuation={"goalId": goal.goal_id,
                                                 "expectedRevision": goal.revision},
                              on_goal_accepted=record, on_goal_rejected=rejection.append,
                              automatic_goal_number=automatic_number, queue_owner=scope)
    if accepted:
        return True, ""
    if rejection:
        error = rejection[0]
        return False, Refusal(str(error), retry_after=not isinstance(error, HarnessRpcError))
    # ACK 未定走 lane 的原提交核对，不按面板级缓存推断当前分支。
    if scope is not None and awaiting_ack(owner, scope):
        return False, Refusal(owner.state_text(), ack_pending=True)
    return False, Refusal(owner.state_text(), retry_after=True)
