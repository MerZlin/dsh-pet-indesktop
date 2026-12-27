"""Conversation projection for the current workspace connection's goals."""

import logging
from dataclasses import dataclass

from . import goal_verdict
from .goal_attest import CONFIRMED_CAPTION, AttestTarget
from .goal_page import DECISION_LABELS, GoalCard, GoalPage, SpentLimit
from .goal_card_history import previous_attestations, recorded_goal_sources
from .goal_provenance import drift_from_quote, independent_label

log = logging.getLogger(__name__)

#: 对话里会摆出来的目标状态。`waiting_review` 也在这里：它同样是**停止态**，只是停的
#: 原因是人还没签认——不是可自动续作的 `active`，不是 `paused`，也不是 `completed`。
#: 自动续作只认 `active`（`goal_autocontinue._advance_one`），不靠这张表。
RESUMABLE_STATUSES = {"active", "paused", "waiting_user", "waiting_review", "blocked"}

#: `waiting_review` 的原因句。引擎进入这一档只有一种情形（机器判据都满足了、只剩
#: `manual` 那一条），而 `nextAction` 是一句英文工程话；卡片照状态说清"待你验收"，
#: 不把这句话读成暂停或完成。
WAITING_REVIEW_REASON = (
    "工作已提交验收：机器判据都满足了，只剩你要核对的人工判据；你签认后目标才会完成。"
)

#: `AttestTarget.missing` 里这些说的是"现在不是在等你"：机器判据还没过 / 还没有可签认的
#: 结果 / 目标已经结束。其余（identity、attempt、turnId、workspaceDigest）只是宿主或引擎
#: 还没把参数给全——判据仍然是等你核对的那一条，卡片照旧写「待你核对」/「待你验收」，
#: 由 refusal 说明为什么还按不下去（`goal_attest.MISSING_REASONS` 的两种语气就是这么分的）。
_NOT_WAITING = frozenset({"machine_pending", "proposal_pending", "terminal"})


class GoalIdentityUnavailable(RuntimeError):
    pass


DELETED_GOAL_IDENTITY = '当前对话已删除，不能从此处操作工作区目标。'
UNKNOWN_GOAL_IDENTITY = '暂时无法确认当前对话身份，未刷新工作区目标。'


# The current wire format joins engine clauses and may prefix them with a criterion ID.
_REASON_FRAGMENTS = {
    "manual_attestation": ("user_attested only", "manual acceptance requires an explicit user attestation"),
    "budget_exhausted": ("budget exceeded", "edit exhausted budget"),
    "blocker": ("resolve the reported blocker",),
    "answer_needed": ("wait for the user's answer",),
    "new_facts_needed": ("provide new facts or choose a different action",),
    "criteria_changed": ("review changed acceptance and resume",),
    "user_paused": ("paused by the user",),
    "model_paused": ("paused by the model",),
    "interrupted": ("续作已停止",),
    # 全部判据都满足（其中 manual 那一档由用户本人签认）：引擎的 nextAction 以
    # `acceptance covered` 开头，并把人工那一条点名为 `user_attested:`。这里只照它说，
    # 不把"你本人核对"说成机器验证。
    "acceptance_covered": ("acceptance covered",),
    "user_attested_covered": ("user_attested:",),
}
_REASON_COPY = {
    "manual_attestation": "人工核对不算机器验证。",
    "budget_exhausted": "目标已达到预算上限。",
    "blocker": "目标遇到阻碍，请先处理阻碍。",
    "answer_needed": "目标需要你回答后才能推进。",
    "new_facts_needed": "继续前需要补充新信息或换个做法。",
    "criteria_changed": "判据已变更，请先核对新的判据。",
    "user_paused": "目标已由你暂停。",
    "model_paused": "模型已暂停目标。",
    "interrupted": "目标已中断，不再自动续作。",
    "acceptance_covered": "判据都已满足。",
    "user_attested_covered": "其中人工核对的那一条是你本人的话，不是机器验证。",
}


def _reason_copy(card: GoalCard) -> tuple[str, str, bool]:
    """(人话, 引擎原文, 认出来了没有)。

    第三项是给 `completed` 用的：那一条的 nextAction 现在说的是"判据都满足了、其中
    人工那一条是 user_attested"。认得出来就把这句人话摆上卡片；认不出来就什么都不说
    ——完成的目标不该因为一句认不出的 nextAction 被写成"无法推进"。
    """
    raw = card.waiting_reason or card.current_reason
    if not raw:
        return "", "", False
    if raw in DECISION_LABELS:
        return DECISION_LABELS[raw], "", True
    codes = [code for code, fragments in _REASON_FRAGMENTS.items()
             if any(fragment in raw for fragment in fragments)]
    if not codes:
        return "目标暂时无法推进，请查看详情。", raw, False
    return "".join(_REASON_COPY[code] for code in codes), raw, True


@dataclass(frozen=True)
class GoalCriterionRow:
    criterion_id: str
    kind: str
    statement: str
    status_text: str
    waiting_for_user: bool = False
    refusal: str = ""
    evidence_ref: str = ""
    previous_attested: bool = False
    #: 独立评审的结论（`goal_verdict.Verdict` 的三格；空 = 没有这条事实，不上屏）。
    verdict: str = ""
    verdict_reason: str = ""
    verdict_gaps: tuple = ()
    verdict_detail: str = ""
    verdict_materials: tuple = ()

    @classmethod
    def of(cls, criterion: dict, evidence: dict, target: AttestTarget | None,
           previous_attested: bool = False, verdict=None):
        criterion_id = str(criterion.get("id") or "")
        kind = str(criterion.get("kind") or "")
        statement = str(criterion.get("statement", criterion_id))
        confirmed = target is not None and target.attested
        waiting = (target is not None and not confirmed
                   and not _NOT_WAITING.intersection(target.missing))
        refusal = ""
        if kind == "manual" and not confirmed:
            if target is None:
                refusal = "没有取到这条判据的核对条件或凭据。"
            elif target.missing:
                refusal = target.missing_text()
        if kind == "manual":
            status = CONFIRMED_CAPTION if confirmed else "未核对"
        elif evidence.get("passed") is True:
            status = "通过"
        elif evidence.get("passed") is False:
            status = "未通过"
        else:
            status = "还没有证据"
        judged = ()
        if verdict is not None:
            judged = (verdict.verdict, verdict.reason, verdict.gaps,
                      verdict.detail, verdict.materials)
        return cls(criterion_id, kind, statement, status, waiting, refusal,
                   target.evidence_ref if target is not None else "",
                   previous_attested and waiting, *judged)


@dataclass(frozen=True)
class ConversationGoal:
    goal_id: str
    objective: str
    source_quote: str
    consumed_turns: int
    continuation_turns: int
    status: str
    status_text: str
    progress_text: str
    waiting_reason: str
    criteria: tuple[GoalCriterionRow, ...]
    reason_detail: str = ""
    #: 已经用完的**显式**上限（`u64::MAX`/缺键不算）。卡片据此只给「加预算并继续」，
    #: 不再给一个会被引擎拒掉的「继续」。
    exhausted_limits: tuple[SpentLimit, ...] = ()
    #: 未覆盖的判据里有 `manual` 那一条：`waiting_user` 时这才叫「等你核对」；
    #: 没有它就是在等一句回答（`ask_user`），卡片不许把两种等待说成同一件事。
    needs_attestation: bool = False
    #: 模型自己拟的那一句（引擎 `objectiveLabel`），**只有**它跟 objective 不同时才成立；
    #: 空 = 没有独立标签（旧记录，或模型那句就是原话）。`objective` 本身已是用户原话，
    #: 卡片靠这一个字段才知道该不该摆副标题。
    objective_label: str = ""
    #: 模型的独立标签逐字缺了原话里的哪些交付物（`goal_provenance` 的字面规则）。
    #: 原话来自引擎记录的 `basis`；同源文本（原话 == objective）不判，读不到也不判——
    #: 无从核对不等于"没丢词"。
    missing_from_quote: tuple[str, ...] = ()


class GoalConversation:
    def __init__(self, connection, *, attest_identity=None):
        self._connection = connection
        self._page = GoalPage(connection, attest_identity=attest_identity)
        self._prior_attestations: dict[str, set[str]] = {}
        self._goal_sources: dict[str, str] = {}
        self._verdicts: dict = {}

    def load(self) -> "GoalConversation":
        self._page.load()
        self._load_history()
        self._goal_sources = recorded_goal_sources(
            self._connection,
            {card.goal_id for card in self._page.cards() if card.goal_id})
        self._verdicts = self._read_verdicts()
        return self

    def _read_verdicts(self) -> dict:
        """独立评审的结论，按证据行自己的 `(goalId, goalRevision)` 读。

        读不到（老引擎 / 没有 hello 的假连接 / 没有判定事件）就是空表：卡片不显示
        新块，旧行为逐字不变。这一步只读，任何异常都不许把目标条整个打掉。
        """
        try:
            client = self._connection.client()
        except Exception:  # noqa: BLE001 - 连接拿不到 = 没有判定可读
            return {}
        pairs = []
        for card in self._page.cards():
            for criterion in card.criteria():
                if str(criterion.get("kind") or "") != "rubric":
                    continue
                proof = card.criterion_evidence(str(criterion.get("id") or ""))
                if "goalRevision" in proof:
                    pairs.append((card.goal_id, proof.get("goalRevision")))
        if not pairs:
            return {}
        try:
            return goal_verdict.read_all(client, pairs)
        except Exception:  # noqa: BLE001 - 判定是取证，读坏了只降级
            log.warning("完成判定读取失败", exc_info=True)
            return {}

    def _load_history(self) -> None:
        self._prior_attestations = previous_attestations(self._connection, {
            card.goal_id: card.revision for card in self._active_cards()
            if any(criterion.get("kind") == "manual"
                   and str(criterion.get("id") or "") in card.uncovered
                   for criterion in card.criteria())
        })

    def cards(self) -> tuple[ConversationGoal, ...]:
        return tuple(self._project(card) for card in self._page.cards()
                     if card.goal_id and (card.status in RESUMABLE_STATUSES or
                         (card.status == "completed" and (card.consumed_turns > 0 or
                          any(target.attested for target in self._page.attest_targets(card.goal_id))))))

    def problem(self) -> str:
        return self._page.problem()

    def last_reason(self) -> str:
        return self._page.last_reason()

    def attest(self, goal_id: str, criterion_id: str, note: str) -> bool:
        return self._page.attest(goal_id, criterion_id, note)

    def continuation(self, goal_id: str) -> GoalCard | None:
        return self._find(goal_id)

    def resume(self, goal_id: str, *, budget=None, budget_add=None) -> bool:
        """原地恢复/加预算：用的是这条记录自己的 revision，不新建目标。"""
        card = self._page.card(goal_id)
        if card is None:
            return False
        return self._page.resume(goal_id, card.revision,
                                 budget=budget, budget_add=budget_add)

    def stop(self, goal_id: str) -> bool:
        card = self._find(goal_id)
        return card is not None and self._page.pause(goal_id, card.revision)

    def _active_cards(self) -> list[GoalCard]:
        return [card for card in self._page.cards()
                if card.goal_id and card.status in RESUMABLE_STATUSES]

    def _find(self, goal_id: str) -> GoalCard | None:
        return next((card for card in self._active_cards() if card.goal_id == goal_id), None)

    def _project(self, card: GoalCard) -> ConversationGoal:
        targets = {target.criterion_id: target for target in self._page.attest_targets(card.goal_id)}
        rows = []
        uncovered = {str(item) for item in card.uncovered}
        for criterion in card.criteria():
            criterion_id = str(criterion.get("id") or "")
            evidence = card.criterion_evidence(criterion_id)
            previous_attested = criterion_id in uncovered and criterion_id in self._prior_attestations.get(
                card.goal_id, set())
            verdict = self._verdicts.get((card.goal_id, evidence.get("goalRevision"))) \
                if str(criterion.get("kind") or "") == "rubric" else None
            if verdict is not None and (evidence.get("passed") is True) != (verdict.verdict == "pass"):
                # 同一修订先后有两份判定时取最新那份；最新那份与这一行证据的结论对不上
                # （证据说通过、判定说没通过，或反过来），就不拿它冒充这条证据。
                verdict = None
            rows.append(GoalCriterionRow.of(criterion, evidence, targets.get(criterion_id),
                                            previous_attested=previous_attested,
                                            verdict=verdict))
        reason, detail, known = _reason_copy(card)
        if card.status == "waiting_review":
            # 这一档的引擎原话只有一种（工作已提交验收、只剩人工那一条），但那是一句
            # 英文工程话；卡片照状态说清"待你验收、签认之后才完成"。
            reason, detail = WAITING_REVIEW_REASON, ""
        elif card.status == "active":
            reason = detail = ""
        elif card.status not in RESUMABLE_STATUSES:
            # 不可续作的状态不挂"为什么停住"：completed 只在认得出引擎那句"判据都满足了
            # （其中人工那一条是 user_attested）"时说一句；认不出就什么都不说——完成的
            # 目标不该被一句认不出的 nextAction 写成"无法推进"。cancelled 等照旧清掉。
            # 可续作那几档（waiting_user / waiting_review / paused / blocked）保持原样：
            # 认不出时仍给兜底句 + tooltip。
            if card.status != "completed" or not known:
                reason = detail = ""
        needs_attestation = any(row.waiting_for_user for row in rows)
        quote = self._goal_sources.get(card.goal_id, "")
        label = independent_label(card.objective, card.objective_label)
        # 没有独立标签的旧记录：那时 objective 本身就是模型改写，原话与它仍是两个事实，
        # 照原规则核对。同源文本（objective 已是原话）没有可核对的第二句，不判。
        compared = label or (card.objective if quote and card.objective != quote else "")
        return ConversationGoal(card.goal_id, card.objective, quote, card.consumed_turns,
                                card.continuation_turns, card.status,
                                card.status_text(),
                                card.progress_text(), reason, tuple(rows), detail,
                                card.exhausted_limits(), needs_attestation,
                                objective_label=label,
                                missing_from_quote=drift_from_quote(quote, compared))


# ------------------------------------------------------------------ `/goal` 命令接缝


def _goal_connection(owner):
    from .goal_conversation_card import goal_connection

    return goal_connection(owner)


def _goal_attest_identity(owner, connection):
    try:
        from .ai_settings_entry import attest_identity_source

        return attest_identity_source(owner, connection)()
    except Exception:  # noqa: BLE001 - 身份不可用时仍执行 RPC，只是不留痕
        log.info("目标命令无法确认会话身份，跳过动作留痕", exc_info=True)
        return None


def _refresh_goal_card(owner) -> None:
    card = getattr(owner, "goal_conversation_card", None)
    refresh = getattr(card, "refresh", None)
    if callable(refresh):
        try:
            refresh()
        except Exception:  # noqa: BLE001 - 刷新是旁路，失败不覆盖引擎回执
            log.info("目标卡刷新失败", exc_info=True)


def _goal_page(connection) -> GoalPage:
    page = GoalPage(connection)
    page.load()
    return page


def _pick_goal_command_target(cards, explicit=""):
    wanted = str(explicit or "").strip()
    if wanted:
        match = next((card for card in cards if card.goal_id == wanted), None)
        if match is None:
            return None, f"没有这个目标：{wanted}"
        if match.status in ("completed", "cancelled"):
            return None, f"目标已经结束（{match.status_text()}），不能再改：{wanted}"
        return match, ""
    active = [card for card in cards if card.status == "active"]
    if len(active) == 1:
        return active[0], ""
    if len(active) > 1:
        return None, ("有多个可推进目标，请用 /goal pause <目标编号> 指定："
                      + "、".join(card.goal_id for card in active))
    others = [card for card in cards
              if card.status in RESUMABLE_STATUSES and card.status != "active"]
    if len(others) == 1:
        return others[0], ""
    if len(others) > 1:
        return None, ("有多个可操作目标，请用 /goal pause <目标编号> 指定："
                      + "、".join(card.goal_id for card in others))
    return None, "当前工作区没有可操作的后台目标。"


def _run_goal_action(owner, connection, method, card, args, call):
    """执行一次写操作；成功时把回执写进既有 GoalActionHistory 事件投影。"""
    history = getattr(owner, "goal_action_history", None)
    identity = _goal_attest_identity(owner, connection)
    if history is not None and identity:
        try:
            bound = history.bind(call, dict(identity), method, card, args)
            return history.finish(bound())
        except Exception:  # noqa: BLE001 - 留痕是回路，失败不改变 RPC 结论
            log.info("目标命令动作留痕失败", exc_info=True)
    return call()


def _goal_query_command(connection) -> str:
    page = _goal_page(connection)
    if page.problem():
        return page.problem()
    cards = page.cards()
    if not cards:
        return "当前工作区还没有后台目标。"
    lines = ["当前工作区目标："]
    for card in cards:
        lines.append(f"· {card.status_text()} · {card.objective}（{card.goal_id}）")
    return "\n".join(lines)


def _goal_action_command(owner, connection, action, target_id) -> str:
    page = _goal_page(connection)
    if page.problem():
        return page.problem()
    card, problem = _pick_goal_command_target(page.cards(), target_id)
    if card is None:
        return problem
    if action == "resume":
        ok = _run_goal_action(
            owner, connection, "resume", card, (),
            lambda: page.resume(card.goal_id, card.revision))
        if not ok:
            return f"没能恢复目标：{page.last_reason() or '引擎没有受理'}"
        _refresh_goal_card(owner)
        reconsider = getattr(getattr(owner, "goal_autocontinue", None), "reconsider", None)
        if callable(reconsider):
            try:
                reconsider()
            except Exception:  # noqa: BLE001 - 自动续作控制器是旁路
                log.info("目标恢复后的 reconsider 失败", exc_info=True)
        return f"已恢复目标：{card.objective}（{card.goal_id}）"
    if action == "pause" and card.status == "paused":
        return f"目标已经是暂停状态：{card.objective}（{card.goal_id}）"
    if action == "clear" and card.status == "paused":
        return (f"目标已经是暂停状态：{card.objective}（{card.goal_id}）；"
                "当前执行引擎不支持 clear/取消目标（没有对应接口），没有可做的改动。")
    controller = getattr(owner, "goal_autocontinue", None)
    pause = getattr(controller, "pause_goal", None)
    if callable(pause):
        try:
            pause(card.goal_id)
        except Exception:  # noqa: BLE001 - 自动续作控制器是旁路
            log.info("目标暂停前的自动续作停止失败", exc_info=True)
    ok = _run_goal_action(
        owner, connection, "stop", card, (),
        lambda: page.pause(card.goal_id, card.revision))
    if not ok:
        return f"没能暂停目标：{page.last_reason() or '引擎没有受理'}"
    _refresh_goal_card(owner)
    if action == "clear":
        return (f"已暂停目标：{card.objective}（{card.goal_id}）；"
                "当前执行引擎不支持 clear/取消目标（没有对应接口），暂停是现有 Goal 服务"
                "能做到的停止态，不会自动续作。")
    return f"已暂停目标：{card.objective}（{card.goal_id}）"


def _goal_replace_command(owner, connection, objective) -> str:
    objective = str(objective or "").strip()
    if not objective:
        return "要换成什么目标？写成 /goal replace 你的目标"
    page = _goal_page(connection)
    if page.problem():
        return page.problem()
    previous = [item.goal_id for item in page.cards()
                if item.status not in ("completed", "cancelled")]
    paused = []
    for card in [item for item in page.cards()
                 if item.status in ("active", "waiting_user", "waiting_review", "blocked")]:
        if not page.pause(card.goal_id, card.revision):
            _refresh_goal_card(owner)
            return (f"没能替换目标：旧目标没能暂停（{page.last_reason() or card.goal_id}）")
        paused.append(card.goal_id)
    existing = next((
        card for card in page.cards()
        if card.objective == objective and card.status not in ("completed", "cancelled")
    ), None)
    if existing is not None:
        if existing.status == "paused" and page.resume(existing.goal_id, existing.revision):
            _refresh_goal_card(owner)
            return f"已替换目标：{objective}（恢复原有目标 {existing.goal_id}）"
        _refresh_goal_card(owner)
        return (f"没有新建目标：已有相同目标「{objective}」"
                f"（{existing.goal_id}，{existing.status_text()}）")
    if not page.create(objective):
        _refresh_goal_card(owner)
        return f"没能设置目标：{page.last_reason() or '引擎没有受理'}"
    _refresh_goal_card(owner)
    if previous:
        old_ids = paused or previous
        return f"已替换目标：{objective}（旧目标已暂停：{'、'.join(old_ids)}）"
    return f"已设置目标：{objective}"


def command_goal(owner, argument) -> str:
    """`/goal [pause|resume|clear|replace <目标>|<目标>]`：全部走现有 Goal 服务。"""
    text = str(argument or "").strip()
    parts = text.split(None, 1) if text else []
    verb = parts[0].casefold() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    connection = _goal_connection(owner)
    if connection is None:
        return "执行引擎未连接，读不到后台目标。"
    if verb in ("pause", "resume", "clear"):
        return _goal_action_command(owner, connection, verb, rest)
    if verb == "replace":
        if not rest:
            return "要换成什么目标？写成 /goal replace 你的目标"
        return _goal_replace_command(owner, connection, rest)
    if verb == "objective":
        return (_goal_replace_command(owner, connection, rest) if rest
                else _goal_query_command(connection))
    if text:
        return _goal_replace_command(owner, connection, text)
    return _goal_query_command(connection)
