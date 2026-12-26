# -*- coding: utf-8 -*-
"""后台目标的**判据层**（§16.4；2026-11-30 起设置里没有这一页了）。

## 为什么只剩逻辑

2026-11-25 那一版在设置里加了一页「后台目标」，页面上是一张表单：写目标、填验收命令、
勾四档判据、按「持续做至完成」。2026-11-30 用户否掉了它，并说清要的是什么——**任务过程
中自动触发**，不是在设置里手填表。那张表单（`GoalWidget`）因此整块删除，[`GoalCard`] 与
[`GoalPage`] 原样留下：怎么建、怎么暂停/继续、怎么按计划推进、人工核对要带哪些参数，
这些事实与 Qt 无关。对话里的目标条复用这一层读目标和处理用户动作，不提供创建表单。

目标（goal）的全部权威仍在 Rust 侧：`acceptance` 的判定、预算、无进展、完成与否
（`crates/pet-harness/src/goals/`）。

## 三条不许让的规矩

1. **普通任务不会自己变成长程。** 读一次列表、甚至在对话里跑完一轮，都**不**建目标。
   只有真正的用户手势才发 `goal.create`，而 `confirmedBy` 必须原样写
   [`AUTHORISING_GESTURE`]——一个 `true` 是界面能默认出来的东西，手势不是。
   （工具化之后这一条不变：工具替用户按下这一下之前，必须先拿到他的授权。）
2. **完成与否不由模型的话决定。** 卡片只搬引擎给的 `status` / `decision` /
   `uncovered` / 证据引用；模型说 DONE 只是引擎记录里的一次提议（`completionProposals`），
   产品不为它单独写一句结论。
3. **读不到 ≠ 没有目标。** 后端不服务目标（`-32601`）与"一个目标都没有"是两件事，
   前者要说出原因，后者才是空表。

判据层 [`GoalPage`] 不依赖 Qt：`goal.create/pause/resume/list` 的**参数与次序**都在这里
（原来的控件壳已删除，见上）。

## 第五件事：按计划自动推进（W39）

4.5 的界面不提供定时入口。旧开关调用的内部能力仍保留（`enable_schedule` /
`disable_schedule` / `rearm_schedule`，见 [`goal_schedule`]）。对话里的续作由面板发起：
用户可点「继续」，也可以在可见面板内对当前会话绑定的目标自动续作（`goal_autocontinue`）。

## 第六件事：人工核对（W40）

`manual` 判据（"用户自己核对"）由对话里的目标条提供签认入口。这一层只处理核对的判据和 RPC：
`attest_targets()` 说清**缺哪条判据**、缺哪个参数（`criterionId` / `attempt` / `turnId` /
`workspaceDigest`），`GoalPage.attest()` 把一句核对说明转成一次 `goal.attestManual`。

判定与措辞全部在 [`goal_attest`]（零 Qt）：能不能核对、缺什么、记下来的是什么话，都不
在这一层重新发明。三条不许让写在 `goal_attest` 的模块文档里，其中最要紧的一条是
**措辞绝不说"已验证/已完成"**——服务端记的是 `user_attested`，那是用户的话，不是机器验证。

## 第七件事：另外两档判据（W61）

`crates/pet-harness/src/goals/acceptance.rs` 的 `CriterionKind` 有四档，这一层原来只会写
两档：一条命令（`check`）和"你自己核对"（`manual`）。于是**"按产物校验"和"按评分规则"
这两种"做完"的口径，用户既表达不了也没法改**，而判定引擎（`service.rs` 的
`evaluate_artifact` / `evaluate_rubric`）早就在跑。`GoalPage.create()` 因此多接两份
`evidence`，字段逐字照 Rust 侧来（`artifact`：`path` + `expect{exists|sha256|sizeMin}`；
`rubric`：`rubricRef` + `judgeRef` + `rubricSha`），形状与措辞全在 [`goal_criteria`]（零 Qt）。

`rubric` 那一档多一道闸：judge 是**宿主注册的进程**（`<store>/goal-judges.json`），
没注册时引擎要等到判的那一刻才记一条 `judge_unavailable`——那正是"接受之后静默判不过"。
所以这一层在**建之前**就问一次注册表：读不到 / 没注册 / 登记了但跑不起来，都当场说
「不可用」并给出下一步（哪个文件、那一条长什么样），一个字节都不发。

## 第八件事：评分规则从零写（W69-F1）

W61 那一档要的是 `rubricRef`——store 里**已经存在**的那份 blob 的摘要——而产品侧没有写
blob 的口子（`ipc/1` 只有 `blob.read`）。于是"配一条评分规则"走不完：用户手上不可能有
一个摘要。现在这一格收的是**人写的文本**（`{judgeRef, rubricText}`），由 `goal.create`
落成内容寻址的 blob 并回填 `rubricRef`/`rubricSha`（`goals/rubric_text.rs`）：一次往返，
也不给产品一个通用写入口。三条跟着来的事实：

* **摘要不由这一层算**：它是服务端落盘那一次给出的地址（同一份文本两次是同一个 ref），
  这一层只把它读回来报给人（[`goal_criteria.rubric_refs`]）。
* **写内容寻址的 blob 要说清是谁在写**：`goal.create` 因此带上 `identity`（与「我已核对」
  同一份注入），缺哪一维当场点名、一个字节都不发；服务端还挡身份不符（`goals/service.rs`
  的 `validate_host_identity`）。
* **上限与可打印字符的判据只有一份**（Rust 侧）：这一层不复制阈值，引擎拒的那句话原样带回。

## 第九件事：预算（2026-12-08）

引擎的卡片把「没有上限」写成三个 `u64::MAX`（IPC 契约要求三整数，见
`rpc.rs::card_budget`）。这一层只认这一个哨兵：进度写「不限」，`exhausted_limits()`
永不把它当耗尽，卡片也不因此要求用户加点数——没有显式上限的目标照旧自动续作。
用户显式设的上限用完时，`resume(..., budget/budget_add)` 用**同一条记录**原地恢复
（判据与证据都不动）；加多少由用户现填，这一层不给默认点数。
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping

from . import goal_attest, goal_criteria, goal_provenance, goal_schedule, off_gui

#: 授权手势。必须与 Rust `goals::rpc::AUTHORISING_GESTURE` 逐字相同：
#: 发出去的东西就是服务端认的东西，中间不许再翻译一次。
AUTHORISING_GESTURE = "user_clicked_continue_until_done"

#: 状态 → 一句人话（闭集与 Rust `GoalStatus` 逐字对应）。
STATUS_LABELS = {
    "active": "可推进（执行情况以投递回执为准）",
    "paused": "已暂停",
    "waiting_user": "等你回答",
    "waiting_review": "待你验收",
    "blocked": "卡住了",
    "completed": "已完成（判据都有证据）",
    "cancelled": "已取消",
}

#: 决定 → 一句人话（与 Rust `GoalDecision` 逐字对应）。
DECISION_LABELS = {
    "continue": "可手动继续",
    "replan": "下一步换个做法",
    "ask_user": "等你回答",
    "pause": "停下了",
    "complete": "完成",
    "blocked": "卡住了",
    "cancelled": "已取消",
}

#: 默认验收命令的超时/输出上界（与 Rust 侧 `check` 的必填字段对应）。
#: `timeoutMs` 是每条验收命令的**显式**预算：`GoalPage(default_timeout_ms=...)` 或
#: `create(..., timeout_ms=...)` 可以配置，创建时写进 criterion 的 `timeoutMs` 字段。
#: 宿主评分规则注册表的 `timeoutMs` 上限（`goal_criteria.JUDGE_TIMEOUT_MS_MAX`）仍与
#: Rust `goals/process_judge.rs` 同源，不靠这里的默认值改变。
DEFAULT_TIMEOUT_MS = 120_000
DEFAULT_MAX_OUTPUT_BYTES = 262_144

#: 引擎在 IPC 的三整数里用 `u64::MAX` 表示「没有上限」（`rpc.rs::card_budget`：
#: `budget.max_continuations.unwrap_or(UNBOUNDED)`）。产品只在这一个常量上认这个
#: 哨兵：显示「不限」、永不判耗尽、永不据此弹预算动作。把别的巨大数字也当无上限
#: 就成了猜；哨兵只有一个。
UNBOUNDED = (1 << 64) - 1

#: 三档上限的唯一映射：`budgetSpent` 键 / `goal.resume.budgetAdd` 键 / `goal.budget` 键 /
#: 人话标签 / 输入单位。进度、耗尽判定、卡片动作都从这一张表取，不各写一份。
_LIMIT_ROWS = (
    ("continuations", "addContinuations", "maxContinuations", "续作轮数", "轮"),
    ("workRequests", "addWorkRequests", "maxWorkRequests", "请求次数", "次"),
    ("activeMs", "addActiveMs", "maxActiveMs", "活动时长", "毫秒"),
)


@dataclass(frozen=True)
class SpentLimit:
    """一档**显式**上限被用完：引擎给的两个数 + 界面要说的话。"""

    key: str          # budgetSpent 里的键
    add_key: str      # goal.resume budgetAdd 里的键
    budget_key: str   # goal.budget 里的键
    label: str        # 「续作轮数」
    unit: str         # 「轮」
    spent: int
    limit: int


def explicit_limit(budget: Mapping[str, Any], key: str) -> int | None:
    """这一档的上限；`None` = 没有上限（缺键 / null / `u64::MAX` 哨兵）。"""
    value = (budget or {}).get(key)
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or number >= UNBOUNDED:
        return None
    return number


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


@dataclass
class GoalCard:
    """一张卡片：只搬引擎给的事实，不重新推导。"""

    goal_id: str
    revision: int
    objective: str
    status: str
    decision: str
    next_action: str
    uncovered: list[str] = field(default_factory=list)
    spent: dict = field(default_factory=dict)
    budget: dict = field(default_factory=dict)
    evidence: list[dict] = field(default_factory=list)
    acceptance: dict = field(default_factory=dict)
    #: 这次核对对应的 workspace 摘要（引擎给了才有；`goal.attestManual` 的必需参数）。
    workspace_digest: str = ""
    waiting_reason: str = ""
    consumed_turns: int = 0
    continuation_turns: int = 0
    current_reason: str = ""
    completion_proposals: int | None = None
    #: 模型自己拟的那一句。引擎 2026-12-11 起把它和事实源分开：`objective` 恒等于用户
    #: 原话（`basis`），模型那句只住在这里（`objectiveLabel`，缺省 = 没有独立标签）。
    objective_label: str = ""

    @classmethod
    def of(cls, payload: dict) -> "GoalCard":
        return cls(
            goal_id=str(payload.get("goalId") or ""),
            revision=int(payload.get("storedRevision", payload.get("revision")) or 0),
            objective=str(payload.get("objective") or ""),
            status=str(payload.get("status") or ""),
            decision=str(payload.get("decision") or ""),
            next_action=str(payload.get("nextAction") or ""),
            uncovered=[str(item) for item in payload.get("uncovered") or []],
            spent=dict(payload.get("budgetSpent") or {}),
            budget=dict(payload.get("budget") or {}),
            evidence=[dict(item) for item in payload.get("evidence") or []],
            acceptance=dict(payload.get("acceptance") or {}),
            workspace_digest=str(payload.get("workspaceDigest") or ""),
            waiting_reason=str(payload.get("waitingReason") or ""),
            consumed_turns=int(payload.get("consumedTurns") or 0),
            continuation_turns=int((payload.get("budgetSpent") or {}).get("continuations") or 0),
            current_reason=str(payload.get("nextAction") or ""),
            completion_proposals=(int(payload.get("completionProposals") or 0)
                                  if "completionProposals" in payload else None),
            objective_label=str(payload.get("objectiveLabel") or ""),
        )

    def status_text(self) -> str:
        label = STATUS_LABELS.get(self.status, self.status or "状态未知")
        if self.status == "active" and self.decision:
            label = f"{label} · {DECISION_LABELS.get(self.decision, self.decision)}"
        return label

    def progress_text(self) -> str:
        """预算与轮次：一句话说清"它还能烧多少"；显式上限之外一律写「不限」。"""
        spent = self.spent or {}
        return (
            f"续作 {_count(spent.get('continuations'))}/"
            f"{self._limit_text('maxContinuations')} · "
            f"请求 {_count(spent.get('workRequests'))}/"
            f"{self._limit_text('maxWorkRequests')} · "
            f"活动 {_count(spent.get('activeMs')) // 1000}s/"
            f"{self._limit_text('maxActiveMs', scale=1000)}"
        )

    def _limit_text(self, budget_key: str, *, scale: int = 1) -> str:
        limit = explicit_limit(self.budget, budget_key)
        if limit is None:
            return "不限"
        return f"{limit // scale}s" if scale > 1 else str(limit)

    def exhausted_limits(self) -> tuple[SpentLimit, ...]:
        """哪些**显式**上限已经用完（`u64::MAX` / 缺键 / null 永远不算）。

        只认记录里的两个数，不看停因措辞：引擎在受理口与 runner 口都按
        `spent >= max` 拒，这里与它同一口径，卡片因此不会对一个还能跑的
        「无限」目标摆出加预算动作。
        """
        rows = []
        for key, add_key, budget_key, label, unit in _LIMIT_ROWS:
            limit = explicit_limit(self.budget, budget_key)
            if limit is None:
                continue
            spent = _count(self.spent.get(key))
            if spent >= limit:
                rows.append(SpentLimit(key, add_key, budget_key, label, unit, spent, limit))
        return tuple(rows)

    def at_explicit_limit(self) -> bool:
        return bool(self.exhausted_limits())

    def criteria(self) -> list[dict]:
        """引擎给的那张判据表（`acceptance.criteria`），一行一条，**不看类型**。

        卡片按 `kind` 决定怎么画（见控件壳）：`check`/`manual` 各有各的入口，
        `artifact`/`rubric` 这两档原来连一行都没有。
        """
        rows = (self.acceptance or {}).get("criteria")
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    def criterion_evidence(self, criterion_id: str) -> dict:
        """这条判据最近一次的证据（没有就是空 dict）。"""
        for item in self.evidence:
            if str(item.get("criterionId") or "") == str(criterion_id or ""):
                return dict(item)
        return {}


class GoalPage:
    """判据层：读列表、建目标、暂停/继续、按计划自动推进。不依赖 Qt。"""

    def __init__(self, connection: Any, *, schedule=None, attest_identity=None,
                 judge_registry=None, default_timeout_ms: int = DEFAULT_TIMEOUT_MS):
        self._connection = connection
        #: 本页创建 `check` 判据时使用的默认 `timeoutMs` 显式预算；调用方或
        #: `create(timeout_ms=...)` 可覆盖，实际值仍写进每条 criterion。
        self._default_timeout_ms = max(1, int(default_timeout_ms))
        self._cards: list[GoalCard] = []
        self._problem = ""
        self._loaded = False
        self._last_reason = ""
        #: 定时推进的判定层（`goal_schedule.GoalSchedule`）。注入点同时是测试替身的口：
        #: 默认那一个每次调用都重新取进程里的调度器（它是懒建的，存引用会永久拿到 None）。
        self._schedule = schedule if schedule is not None else goal_schedule.GoalSchedule()
        #: 人工核对用的身份：映射，或返回映射的取值函数。**注入点，不是默认值**：
        #: 这一页只负责把它和判据行的事实合起来，不在这里编任何一维
        #: （见 `goal_attest.identity_gaps`）。注入的这一份只需要**五维 + instanceEpoch**，
        #: 回合不在这里——它来自判据行自带的 `turnId`（`goal_attest.manual_targets`）。
        self._attest_identity = attest_identity
        #: 宿主评分规则注册表（judge）。三种注入都认：store 根（`Path`）、
        #: `goal_criteria.JudgeRegistry`、或一份现成的映射。**不注入 = 不知道**，这时
        #: `rubric` 那一档照实说"读不到注册表"，不假装能用、也不假装没注册。
        self._judge_registry = judge_registry
        #: 控件壳在画之前从控件树上量到的那一份（页面自己不去碰窗口/Qt）。
        self._bound_registry: goal_criteria.JudgeRegistry | None = None

    # ------------------------------------------------------------------ 读
    def load(self) -> "GoalPage":
        """读一次列表。失败留一句原因，**不清空**上次读到的卡片。"""
        try:
            reply = self._call("goal.list", {})
        except Exception as error:  # noqa: BLE001 - 任何传输失败都要变成一句人话
            self._problem = f"后台目标这会儿读不到：{_one_line(error)}"
            self._loaded = True
            return self
        self._problem = ""
        self._cards = [GoalCard.of(item) for item in reply.get("goals") or []]
        self._loaded = True
        return self

    def cards(self) -> list[GoalCard]:
        return list(self._cards)

    def problem(self) -> str:
        return self._problem

    def last_reason(self) -> str:
        """上一次动作被拒的原因（人话）；空 = 没被拒。"""
        return self._last_reason

    @property
    def default_timeout_ms(self) -> int:
        """创建 `check` 判据时当前生效的默认超时预算（毫秒）。"""
        return self._default_timeout_ms

    def describe(self) -> str:
        if self._problem:
            return self._problem
        if not self._cards:
            return (
                "还没有后台目标。普通任务跑完就结束——要让它一直做到判据满足，"
                "点下面的「持续做至完成」。"
            )
        return f"共 {len(self._cards)} 个后台目标。完成与否只看判据证据，不看模型说不说做完。"

    # ------------------------------------------------------------------ 写
    def create(self, objective: str, command: str = "", *,
               timeout_ms: int | None = None, conditions: str = "",
               artifact: dict | None = None, rubric: dict | None = None,
               source_quote: str = "") -> bool:
        """按用户确认的条件创建；只有调度器才投递定时窗口。

        `source_quote` 是**触发这次创建的用户原话**。`goal.create` 这条 RPC 只收
        `objective`/`acceptance`/`confirmedBy`，没有 basis 字段（引擎的工具入口才有，见
        [`goal_provenance`]），所以原话落不了盘：产品只能在发出去之前拿它做字面校验，
        objective 缺了原话点名的交付物就退回，并把缺的词写进拒因。

        `artifact` / `rubric` 各接一份 **Rust 认的 `evidence` 原样**（不在这里换形状）：
        `{"path", "expect"}`；评分规则有两种形状——`{"judgeRef", "rubricText"}`（人刚写的，
        由服务端落成 blob 并回填地址）与 `{"judgeRef", "rubricRef", "rubricSha"}`（已存在的
        那份 blob）。三档可以一起来——命令与产物是确定性判据，评分规则是独立的另一条，
        `mode: "all"` 要求它们同时成立；只有**一条判据都没有**时才回落到"你自己核对"
        （与这条缝存在之前的形状一致）。
        """
        objective = str(objective or "").strip()
        effective_timeout_ms = (
            self._default_timeout_ms if timeout_ms is None else int(timeout_ms)
        )
        argv = _split_command(command)
        if not objective:
            self._last_reason = "先写一句目标，再点「持续做至完成」。"
            return False
        if source_quote:
            problem = goal_provenance.quote_problem(source_quote, objective)
            if problem:
                # 缺词就一个字节都不发：建出来的是模型改写的版本，原话从此只活在日志里。
                self._last_reason = problem
                return False
        if str(command or "").strip() and not argv:
            self._last_reason = "验收命令的引号没有配对，请修改或留空。"
            return False
        criteria = []
        # 写评分规则文本要带上的身份（只在那一档需要，且必须是本机的五维 + epoch）。
        wire_identity: dict | None = None
        if argv:
            criteria.append({
                "id": "check:acceptance",
                "statement": f"`{command.strip()}` 退出 0",
                "required": True,
                "kind": "check",
                "evidence": {
                    "command": argv, "cwd": ".",
                    "timeoutMs": max(1, effective_timeout_ms),
                    "maxOutputBytes": DEFAULT_MAX_OUTPUT_BYTES, "expectedExit": 0,
                },
                "independence": "machine",
            })
        if artifact is not None:
            try:
                criteria.append(goal_criteria.artifact_criterion(artifact))
            except goal_criteria.CriteriaError as error:
                self._last_reason = f"按产物校验这一条没写对：{error}"
                return False
        if rubric is not None:
            try:
                criterion = goal_criteria.rubric_criterion(rubric)
            except goal_criteria.CriteriaError as error:
                self._last_reason = f"按评分规则这一条没写对：{error}"
                return False
            status = self.judge_availability(criterion["evidence"].get("judgeRef"))
            if not status.registered:
                # 建完之后才由引擎记一条 `judge_unavailable`（`service.rs::evaluate_rubric`）
                # = 用户以为它算得出来，几天后读到一条永远不通过的判据。所以在这里挡住，
                # 并把"哪个文件、那条长什么样"写清楚。
                self._last_reason = f"评分规则这一档现在用不了——{status.caption()}"
                return False
            if goal_criteria.RUBRIC_TEXT_KEY in criterion["evidence"]:
                # 这段字节要落进 store，服务端要求说清是谁在写（`goals/rubric_text.rs`
                # 的 `rubric_identity_required`）。缺哪一维就当场点名、一个字节都不发；
                # 填一个默认值等于替引擎编一份它没说过的事实。
                identity = self.identity()
                gaps = goal_attest.identity_gaps(identity)
                if gaps:
                    self._last_reason = (
                        "评分规则这段现在发不出去：缺 identity 里的" + "、".join(gaps) + "。"
                    )
                    return False
                wire_identity = dict(identity)
            criteria.append(criterion)
        if not criteria:
            criteria = [{
                "id": f"manual:acceptance-{index}", "statement": statement,
                "required": True, "kind": "manual", "evidence": {},
                "independence": "user_attested",
            } for index, statement in enumerate(condition_statements(conditions, objective), 1)]
        params = {
            "objective": objective,
            "acceptance": {"mode": "all", "criteria": criteria},
            "confirmedBy": AUTHORISING_GESTURE,
            "mutationId": f"goal-create:{uuid.uuid4().hex}",
        }
        if wire_identity is not None:
            params["identity"] = wire_identity
        try:
            reply = self._call("goal.create", params)
        except Exception as error:  # noqa: BLE001
            self._last_reason = f"没能建起来：{_one_line(error)}"
            return False
        if not reply.get("accepted"):
            self._last_reason = _refusal_text(reply.get("reason"), reply.get("detail"))
            return False
        self._last_reason = "已创建目标。"
        # "拿到 ref"这一步要落在人眼前：它是服务端落盘那一次回填进判据的地址
        # （`goal_criteria.rubric_refs`），不是页面自己算的。
        landed = goal_criteria.rubric_refs(reply.get("acceptance"))
        if landed:
            self._last_reason = (
                f"{self._last_reason} 评分规则已存成 {'、'.join(landed.values())}"
            )
        self.load()
        return True

    def pause(self, goal_id: str, revision: int) -> bool:
        return self._change("goal.pause", goal_id, revision)

    def resume(self, goal_id: str, revision: int, *, budget: Mapping[str, Any] | None = None,
               budget_add: Mapping[str, Any] | None = None) -> bool:
        """恢复目标；`budget` / `budgetAdd` 与引擎的 `goal.resume` 逐字同形。

        这是「原地加预算」唯一的入口：同一份记录、同一批判据与证据，只把上限抬高
        （`budgetAdd`）或改成给定值/撤掉（`budget` 里给 `null`）。不新建目标。
        """
        params: dict[str, Any] = {
            "goalId": goal_id,
            "expectedRevision": int(revision),
            "mutationId": self._resume_mutation(goal_id, revision, budget, budget_add),
        }
        if budget is not None:
            params["budget"] = dict(budget)
        if budget_add is not None:
            params["budgetAdd"] = dict(budget_add)
        try:
            reply = self._call("goal.resume", params)
        except Exception as error:  # noqa: BLE001
            self._last_reason = f"没能继续：{_one_line(error)}"
            return False
        if not reply.get("accepted"):
            self._last_reason = _refusal_text(reply.get("reason"))
            self.load()
            return False
        self._last_reason = ""
        self.load()
        return True

    @staticmethod
    def _resume_mutation(goal_id, revision, budget, budget_add) -> str:
        """同一次加预算的同一个幂等键；金额不同就是另一次意图。

        只拿 `goalId:revision` 不够：同一 revision 上先发 2 轮、再改成 5 轮是两次
        不同的写，服务端会把同键不同内容判成 mutation conflict。没有 budget 的
        普通恢复保持旧键，既有的双击幂等不受影响。
        """
        base = f"goal.resume:{goal_id}:{int(revision)}"
        if budget is None and budget_add is None:
            return base
        shape = json.dumps([dict(budget or {}), dict(budget_add or {})],
                           sort_keys=True, separators=(",", ":"))
        return f"{base}:{hashlib.sha1(shape.encode('utf-8')).hexdigest()[:16]}"

    def card(self, goal_id: str) -> GoalCard | None:
        """这张卡当前的事实（不要求它可续作；读失败/不存在就是 None）。"""
        return self._card(goal_id)

    def _change(self, method: str, goal_id: str, revision: int) -> bool:
        try:
            reply = self._call(
                method,
                {
                    "goalId": goal_id,
                    "expectedRevision": int(revision),
                    "mutationId": f"{method}:{goal_id}:{revision}",
                },
            )
        except Exception as error:  # noqa: BLE001
            self._last_reason = f"没能改：{_one_line(error)}"
            return False
        if not reply.get("accepted"):
            self._last_reason = _refusal_text(reply.get("reason"))
            return False
        self._last_reason = ""
        self.load()
        return True

    # ------------------------------------------------------ 评分规则 judge
    def bind_judges(self, registry: Any) -> None:
        """控件壳量到的宿主注册表交进来（只在构造时**没**注入过的情况下生效）。

        方向是"控件壳 → 判据层"而不是反过来：读控件树拿 `config` 只在有窗口的进程里成立，
        而这一层要能在没有窗口的进程里跑真值表。注入过的那一份优先——测试替身与调用方
        显式给的事实，不许被控件树里量到的另一份覆盖。
        """
        if self._judge_registry is not None:
            return
        self._bound_registry = registry

    def judges(self) -> goal_criteria.JudgeRegistry:
        """现在这份宿主注册表是什么。读不到 ≠ 一条都没注册（`problem` 非空即前者）。"""
        given = self._judge_registry
        if isinstance(given, goal_criteria.JudgeRegistry):
            return given
        if isinstance(given, Mapping):
            return goal_criteria.JudgeRegistry(None, dict(given), "")
        if given is not None:
            return goal_criteria.host_judges(given)
        if self._bound_registry is not None:
            return self._bound_registry
        return goal_criteria.host_judges(None)

    def judge_availability(self, judge_ref: Any) -> goal_criteria.JudgeStatus:
        """这一个 judge 现在能不能判（不能就说清为什么 + 下一步）。"""
        return self.judges().status(judge_ref)

    # -------------------------------------------------------- 人工核对
    def identity(self):
        """这次核对用的身份：构造时注入的那一个（映射或取值函数）。拿不到 = None。

        只要五维 + `instanceEpoch`。**不含回合**：回合由判据行给（`manual_targets` 从
        `acceptance.criteria[].turnId` 读），拼合在 `goal_attest.attest_params` 里一次做完。
        """
        source = self._attest_identity
        if callable(source):
            try:
                return source()
            except Exception:  # noqa: BLE001 - 取不到身份就是缺参数，不是崩溃
                return None
        return source

    def attest_targets(self, goal_id: str) -> list[goal_attest.AttestTarget]:
        """这条目标上每一条人工判据现在能不能核对、缺什么（只读，零 RPC）。"""
        card = self._card(goal_id)
        if card is None:
            return []
        return goal_attest.manual_targets(card, identity=self.identity())

    def attest(self, goal_id: str, criterion_id: str, note: str) -> bool:
        """按「我已核对」：把用户的核对说明记成 `user_attested`（**不是**验证）。

        参数缺一项就本地挡住、一个字节都不发：填默认值等于替引擎编一份它没说过的事实。
        `criterionId` / `attempt` / `turnId` / `workspaceDigest` 全部来自**判据行**，
        五维身份来自注入点——两边都在 `goal_attest.attest_params` 里合一次。
        `revision_conflict` 只把最新状态读回来给用户看，**不**拿新 revision 静默重试。
        """
        card = self._card(goal_id)
        target = next(
            (
                item
                for item in self.attest_targets(goal_id)
                if item.criterion_id == str(criterion_id or "")
            ),
            None,
        )
        if card is None or target is None:
            self._last_reason = "这条目标或判据已经不在列表里，先刷新再核对。"
            return False
        try:
            params = goal_attest.attest_params(
                goal_id=card.goal_id,
                target=target,
                note=note,
                identity=self.identity(),
                # 与 `_change` 同一种口径：同一次核对（同一目标、同一 revision、同一判据）
                # 永远是同一个幂等键，双击不会写两条。
                mutation_id=(
                    f"goal-attest:{card.goal_id}:{card.revision}:{target.criterion_id}"
                ),
            )
        except goal_attest.AttestRefusal as refusal:
            self._last_reason = str(refusal)
            return False
        try:
            reply = self._call("goal.attestManual", params)
        except Exception as error:  # noqa: BLE001
            self._last_reason = f"没能记下你的核对：{_one_line(error)}"
            return False
        if reply.get("accepted") is not True:
            reason = str(reply.get("reason") or "")
            self._last_reason = goal_attest.refusal_text(reason)
            if reason in {"revision_conflict", "goal revision conflict or terminal goal"}:
                self.load()
            return False
        self._last_reason = goal_attest.recorded_text(reply)
        self.load()
        return True

    def _card(self, goal_id: str) -> GoalCard | None:
        wanted = str(goal_id or "")
        return next((item for item in self._cards if item.goal_id == wanted), None)

    # ---------------------------------------------------- 按计划自动推进
    def schedule(self):
        """定时推进的判定层（控件壳与测试都从这一处拿，不自己拼）。"""
        return self._schedule

    def schedule_state(self, goal_id: str) -> goal_schedule.GoalScheduleState:
        """现在这条目标有没有那条定时项。**只读**：画一次卡片不会创建任何东西。"""
        return self._schedule.state(goal_id)

    def enable_schedule(self, goal_id: str, interval_min=None) -> bool:
        """打开开关：建一条 `class: goal` 定时项（间隔与归属由调度器再校验一遍）。"""
        card = next(
            (item for item in self._cards if item.goal_id == str(goal_id or "")), None
        )
        ok, reason = self._schedule.enable(
            goal_id,
            objective=card.objective if card is not None else "",
            interval_min=interval_min,
        )
        self._last_reason = reason
        return ok

    def disable_schedule(self, goal_id: str) -> bool:
        """关掉开关：撤掉那条定时项（取消是终态，不可恢复）。"""
        ok, reason = self._schedule.disable(goal_id)
        self._last_reason = reason
        return ok

    def rearm_schedule(self) -> bool:
        """开关动作的收尾：回到 GUI 线程把调度器的表重排一次（见 `goal_schedule.rearm`）。"""
        return self._schedule.rearm()

    # ------------------------------------------------------------------
    def _call(self, method: str, params: dict) -> dict:
        reply = off_gui.run(lambda: self._connection.call(method, params),
                            name="assistant-goal-rpc")
        if not isinstance(reply, dict):
            raise RuntimeError(f"{method} 回了非对象的结果")
        return reply


def condition_statements(text: str, objective: str) -> list[str]:
    return [item.strip() for item in re.split(r"[；;\n]+", text) if item.strip()] or [
        f"交付与「{objective}」对应的成果，并列出可供核对的内容"
    ]


def _split_command(text: str) -> list[str]:
    """把一行命令拆成 argv。

    用 POSIX 规则拆（Windows 上请写正斜杠路径，`cmd.exe` 两条都认）：这一页不自己实现一套
    引号规则，也不把整行丢给 shell——`check` 的语义是"一个可执行文件加参数"，不是一段脚本。
    """
    text = str(text or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return []


#: 评分规则文本被拒时那几句人话。`reason` 是服务端给的稳定代号
#: （`crates/pet-harness/src/goals/rubric_text.rs::RubricTextRefusal::code`）；数字与
#: 具体字符**不**写在这里——那是引擎原话（`detail`），页面照抄，免得两处阈值分叉。
RUBRIC_REFUSALS = {
    "rubric_text_empty": "评分规则这一档是空的：写一句它要判什么，或者把这一档关掉。",
    "rubric_text_too_large": "评分规则太长了，judge 收不下。",
    "rubric_text_not_printable": "评分规则里有控制字符，judge 会把它原样当成一条命令行参数。",
    "rubric_text_conflicts_with_reference": "这次同时给了规则文本和它的引用，只能给一样。",
    "rubric_text_is_not_a_string": "评分规则的正文必须是一段文字。",
    "rubric_identity_required": "写评分规则要先说清是谁在写，而这一屏拿不到身份。",
    "rubric_identity_mismatch": "这条评分规则不是这台主机写的。",
    "rubric_text_not_stored": "评分规则没能落盘。",
}


def _refusal_text(reason: Any, detail: Any = "") -> str:
    code = str(reason or "")
    text = RUBRIC_REFUSALS.get(code) or {
        "explicit_user_action_required": "这条路只认用户点的那一下，页面自己不能替你按。",
        "acceptance_has_no_criteria": "没有判据就没有「做完」，所以这个目标不给建。",
        "goal_id_already_exists": "已经有一个同样的目标了。",
        "revision_conflict": "这个目标在别处被改过，刷新一下再操作。",
        "a finished goal cannot be paused": "已经结束的目标不能再暂停。",
    }.get(code, f"被拒绝了：{reason}")
    extra = str(detail or "").strip()
    # 引擎原话只在评分规则那几档后面跟一句：那句话里带着页面不许自己写的数字与字符。
    if code in RUBRIC_REFUSALS and extra:
        return f"{text}（引擎原话：{_one_line(extra)}）"
    return text


def _one_line(error: Any) -> str:
    text = str(error).strip().replace("\n", " ")
    return text[:300] if text else f"{type(error).__name__}"
