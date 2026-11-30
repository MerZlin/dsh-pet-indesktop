# -*- coding: utf-8 -*-
"""「AI 与助手」窗口里的**第六页：后台目标**（§16.4 的产品面）。

## 这一页存在的理由

目标（goal）的全部权威都在 Rust 侧：`acceptance` 的判定、预算、无进展、完成与否
（`crates/pet-harness/src/goals/`）。缺的一直是**用户能按到的那一下**：没有它的日子里，
"持续做至完成"只存在于设计与测试里，用户既打不开也关不掉。这一页就是那一下。

## 三条不许让的规矩

1. **普通任务不会自己变成长程。** 打开这一页、刷新列表、甚至在对话里跑完一轮，都**不**
   建目标。只有用户点「持续做至完成」才发 `goal.create`，而 `confirmedBy` 必须原样写
   [`AUTHORISING_GESTURE`]——一个 `true` 是页面能默认出来的东西，手势不是。
2. **完成与否不由模型的话决定。** 卡片只显示引擎给的 `status` / `decision` /
   `uncovered` / 证据引用。模型说 DONE 而判据没过时，这一页照实写「模型说做完了，但还有
   判据没过」——这正是 `completionProposals` 存在的意义。
3. **读不到 ≠ 没有目标。** 后端不服务目标（`-32601`）与"一个目标都没有"是两件事，
   前者要说出原因，后者才是空表。

判据层 [`GoalPage`] 不依赖 Qt：`goal.create/pause/resume/list` 的**参数与次序**都在这里，
控件壳 [`GoalWidget`] 只负责把它们画出来。

## 第五件事：按计划自动推进（W39）

卡片上还有一个开关，默认**关**。打开它就建一条 `class: goal` 的定时项（走调度器既有的
创建面，见 [`goal_schedule`]），关掉就撤掉那条；判定与文案全部在 `goal_schedule` 里，
本页只做两件它必须做的事：把开关画出来、把用户点的那一下转成一次判定调用。

## 第六件事：人工核对的入口（W40）

`manual` 判据（"用户自己核对"）的产品面一直是空的：RPC `goal.attestManual` 早就有，
界面上却没有地方能按它，于是这一类判据在界面上根本走不通。卡片上因此多了一段：
把**缺哪条判据**和那条判据的 `criterionId` / `attempt` / `workspaceDigest` 摊给用户看，
让他写一句核对说明后按「我已核对」。

判定与措辞全部在 [`goal_attest`]（零 Qt）：能不能核对、缺什么、记下来的是什么话，都不
在这一层重新发明。这一层只做两件事：把那段画出来、把按钮那一下转成一次 RPC。三条
不许让写在 `goal_attest` 的模块文档里，其中最要紧的一条是**措辞绝不说"已验证/已完成"**
——服务端记的是 `user_attested`，那是用户的话，不是机器验证。

## 第七件事：另外两档判据（W61）

`crates/pet-harness/src/goals/acceptance.rs` 的 `CriterionKind` 有四档，这一页原来只会写
两档：一条命令（`check`）和"你自己核对"（`manual`）。于是**"按产物校验"和"按评分规则"
这两种"做完"的口径，用户既表达不了也没法改**，而判定引擎（`service.rs` 的
`evaluate_artifact` / `evaluate_rubric`）早就在跑。现在卡片上多了两个开关，字段逐字照
Rust 侧来（`artifact`：`path` + `expect{exists|sha256|sizeMin}`；`rubric`：`rubricRef` +
`judgeRef` + `rubricSha`），形状与措辞全在 [`goal_criteria`]（零 Qt）。

`rubric` 那一档多一道闸：judge 是**宿主注册的进程**（`<store>/goal-judges.json`），
没注册时引擎要等到判的那一刻才记一条 `judge_unavailable`——那正是"接受之后静默判不过"。
所以这一页在**建之前**就问一次注册表：读不到 / 没注册 / 登记了但跑不起来，都当场说
「不可用」并给出下一步（哪个文件、那一条长什么样），一个字节都不发。

## 第八件事：评分规则从零写（W69-F1）

W61 那一档要的是 `rubricRef`——store 里**已经存在**的那份 blob 的摘要——而产品侧没有写
blob 的口子（`ipc/1` 只有 `blob.read`）。于是"配一条评分规则"走不完：用户手上不可能有
一个摘要。现在这一格收的是**人写的文本**（`{judgeRef, rubricText}`），由 `goal.create`
落成内容寻址的 blob 并回填 `rubricRef`/`rubricSha`（`goals/rubric_text.rs`）：一次往返，
也不给产品一个通用写入口。三条跟着来的事实：

* **摘要不由页面算**：它是服务端落盘那一次给出的地址（同一份文本两次是同一个 ref），
  页面只把它读回来报给人（[`goal_criteria.rubric_refs`]）。
* **写内容寻址的 blob 要说清是谁在写**：`goal.create` 因此带上 `identity`（与「我已核对」
  同一份注入），缺哪一维当场点名、一个字节都不发；服务端还挡身份不符（`goals/service.rs`
  的 `validate_host_identity`）。
* **上限与可打印字符的判据只有一份**（Rust 侧）：页面不复制阈值，引擎拒的那句话原样带回。
"""

from __future__ import annotations

import re
import shlex
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping

from . import goal_attest, goal_criteria, goal_schedule

#: 授权手势。必须与 Rust `goals::rpc::AUTHORISING_GESTURE` 逐字相同：
#: 页面发的东西就是服务端认的东西，中间不许再翻译一次。
AUTHORISING_GESTURE = "user_clicked_continue_until_done"

#: 入口按钮的对象名（测试与无障碍用它找控件）。
CONTINUE_BUTTON_OBJECT_NAME = "assistantGoalContinueBtn"

#: 人工核对那一段的对象名（测试与无障碍用它找控件）。
ATTEST_TARGET_OBJECT_NAME = "ai-settings-goal-attest-target"
ATTEST_PARAMS_OBJECT_NAME = "ai-settings-goal-attest-params"
ATTEST_MEANING_OBJECT_NAME = "ai-settings-goal-attest-meaning"
ATTEST_ATTESTED_OBJECT_NAME = "ai-settings-goal-attest-attested"
ATTEST_NOTE_OBJECT_NAME = "assistantGoalAttestNote"
ATTEST_BUTTON_OBJECT_NAME = "assistantGoalAttestBtn"

#: 定时推进开关的三个对象名（测试与无障碍用它找控件）。
SCHEDULE_TOGGLE_OBJECT_NAME = "assistantGoalScheduleToggle"
SCHEDULE_MINUTES_OBJECT_NAME = "assistantGoalScheduleMinutes"
SCHEDULE_CAPTION_OBJECT_NAME = "assistantGoalScheduleCaption"

#: 「按产物校验」那一档的对象名（W61）。
ARTIFACT_TOGGLE_OBJECT_NAME = "assistantGoalArtifactToggle"
ARTIFACT_PATH_OBJECT_NAME = "assistantGoalArtifactPath"
ARTIFACT_EXISTS_OBJECT_NAME = "assistantGoalArtifactExists"
ARTIFACT_SHA_OBJECT_NAME = "assistantGoalArtifactSha"
ARTIFACT_SIZE_OBJECT_NAME = "assistantGoalArtifactSize"

#: 「按评分规则」那一档的对象名（W61；`RUBRIC_TEXT_OBJECT_NAME` 自 W69-F1 起收的是
#: **人写的规则文本**，不再是"已存在那份 blob 的摘要"——产品没有写 blob 的口子）。
RUBRIC_TOGGLE_OBJECT_NAME = "assistantGoalRubricToggle"
RUBRIC_JUDGE_OBJECT_NAME = "assistantGoalRubricJudge"
RUBRIC_TEXT_OBJECT_NAME = "assistantGoalRubricText"
RUBRIC_STATE_OBJECT_NAME = "assistantGoalRubricState"

#: 卡片上那两种判据各画一行（`：` 后面接引擎给的事实）。
CARD_ARTIFACT_OBJECT_NAME = "ai-settings-goal-card-artifact"
CARD_RUBRIC_OBJECT_NAME = "ai-settings-goal-card-rubric"

#: 状态 → 一句人话（闭集与 Rust `GoalStatus` 逐字对应）。
STATUS_LABELS = {
    "active": "可推进（执行情况以投递回执为准）",
    "paused": "已暂停",
    "waiting_user": "等你回答",
    "blocked": "卡住了",
    "completed": "已完成（判据都有证据）",
    "cancelled": "已取消",
}

#: 决定 → 一句人话（与 Rust `GoalDecision` 逐字对应）。
DECISION_LABELS = {
    "continue": "还会继续",
    "replan": "下一步换个做法",
    "ask_user": "等你回答",
    "pause": "停下了",
    "complete": "完成",
    "blocked": "卡住了",
    "cancelled": "已取消",
}

#: 默认验收命令的超时/输出上界（与 Rust 侧 `check` 的必填字段对应）。
DEFAULT_TIMEOUT_MS = 120_000
DEFAULT_MAX_OUTPUT_BYTES = 262_144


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
    completion_proposals: int = 0
    spent: dict = field(default_factory=dict)
    budget: dict = field(default_factory=dict)
    evidence: list[dict] = field(default_factory=list)
    acceptance: dict = field(default_factory=dict)
    #: 这次核对对应的 workspace 摘要（引擎给了才有；`goal.attestManual` 的必需参数）。
    workspace_digest: str = ""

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
            completion_proposals=int(payload.get("completionProposals") or 0),
            spent=dict(payload.get("budgetSpent") or {}),
            budget=dict(payload.get("budget") or {}),
            evidence=[dict(item) for item in payload.get("evidence") or []],
            acceptance=dict(payload.get("acceptance") or {}),
            workspace_digest=str(payload.get("workspaceDigest") or ""),
        )

    def status_text(self) -> str:
        label = STATUS_LABELS.get(self.status, self.status or "状态未知")
        if self.status == "active" and self.decision:
            label = f"{label} · {DECISION_LABELS.get(self.decision, self.decision)}"
        return label

    def progress_text(self) -> str:
        """预算与轮次：一句话说清"它还能烧多少"。"""
        spent = self.spent or {}
        budget = self.budget or {}
        return (
            f"续作 {spent.get('continuations', 0)}/{budget.get('maxContinuations', '?')} · "
            f"请求 {spent.get('workRequests', 0)}/{budget.get('maxWorkRequests', '?')} · "
            f"活动 {int(spent.get('activeMs', 0)) // 1000}s/"
            f"{int(budget.get('maxActiveMs', 0)) // 1000}s"
        )

    def completion_text(self) -> str:
        """完成这件事，只按证据说。"""
        if self.status == "completed":
            passed = [item for item in self.evidence if item.get("passed")]
            return f"已完成：{len(passed)} 条判据都有机器证据"
        if self.completion_proposals:
            missing = "、".join(self.uncovered) or "（未列出）"
            return (
                f"模型说过 {self.completion_proposals} 次做完了，但 {missing} 还没有通过证据"
                " —— 那只是提议，不算完成"
            )
        return "还没做完"

    def evidence_text(self) -> str:
        if not self.evidence:
            return "还没有证据"
        parts = []
        for item in self.evidence:
            mark = "通过" if item.get("passed") else "未通过"
            parts.append(f"{item.get('criterionId', '?')}={mark}")
        return " · ".join(parts)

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
                 judge_registry=None):
        self._connection = connection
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
               timeout_ms: int = DEFAULT_TIMEOUT_MS, conditions: str = "",
               artifact: dict | None = None, rubric: dict | None = None) -> bool:
        """按用户确认的条件创建，并向既有执行口投递一次。

        `artifact` / `rubric` 各接一份 **Rust 认的 `evidence` 原样**（不在这里换形状）：
        `{"path", "expect"}`；评分规则有两种形状——`{"judgeRef", "rubricText"}`（人刚写的，
        由服务端落成 blob 并回填地址）与 `{"judgeRef", "rubricRef", "rubricSha"}`（已存在的
        那份 blob）。三档可以一起来——命令与产物是确定性判据，评分规则是独立的另一条，
        `mode: "all"` 要求它们同时成立；只有**一条判据都没有**时才回落到"你自己核对"
        （与这条缝存在之前的形状一致）。
        """
        objective = str(objective or "").strip()
        argv = _split_command(command)
        if not objective:
            self._last_reason = "先写一句目标，再点「持续做至完成」。"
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
                    "timeoutMs": max(1, int(timeout_ms)),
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
        self._submit(str(reply.get("goalId") or ""))
        # "拿到 ref"这一步要落在人眼前：它是服务端落盘那一次回填进判据的地址
        # （`goal_criteria.rubric_refs`），不是页面自己算的。
        landed = goal_criteria.rubric_refs(reply.get("acceptance"))
        if landed:
            self._last_reason = (
                f"{self._last_reason} 评分规则已存成 {'、'.join(landed.values())}"
            )
        self.load()
        return True

    def _submit(self, goal_id: str) -> bool:
        if not goal_id:
            self._last_reason = "启动失败：创建回执没有目标编号，请刷新后核对，勿重复创建。"
            return False
        try:
            reply = self._call("goal.submitWindow", {
                "goalId": goal_id, "windowKey": f"user-start-{uuid.uuid4().hex}",
            })
            if reply.get("accepted") is not True:
                raise RuntimeError(reply.get("reason") or "没有收到投递回执")
            delivery = reply.get("delivery")
            if delivery in {"accepted", "already_accepted"}:
                self._last_reason = "已开始：引擎已确认投递（不代表目标已完成）。"
            elif delivery == "queued":
                self._last_reason = "等待启动：引擎已入队，启动时间由引擎安排。"
            else:
                raise RuntimeError("没有可识别的投递回执，请刷新后核对，勿重复提交")
        except Exception as error:  # noqa: BLE001
            self._last_reason = f"启动失败：{_one_line(error)}"
            return False
        return True

    def pause(self, goal_id: str, revision: int) -> bool:
        return self._change("goal.pause", goal_id, revision)

    def resume(self, goal_id: str, revision: int) -> bool:
        """继续：引擎恢复之后再走**与创建同一条**投递路径，否则「继续」只是改状态。

        回执口径与 [`_submit`] 一致（已开始 / 等待 / 失败），界面照实显示。
        """
        if not self._change("goal.resume", goal_id, revision, reload=False):
            return False
        started = self._submit(goal_id)
        self.load()
        return started

    def _change(self, method: str, goal_id: str, revision: int, *,
                reload: bool = True) -> bool:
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
        if reload:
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
        if not reply.get("accepted"):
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
        reply = self._connection.call(method, params)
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


# ---------------------------------------------------------------------------
# 控件壳
# ---------------------------------------------------------------------------


def _qt():
    from PySide6.QtWidgets import (
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QScrollArea,
        QVBoxLayout,
        QWidget,
    )

    return QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget


class GoalWidget:
    """目标、普通话条件确认、高级命令、目标控制和定时推进开关。"""

    def __init__(self, page: GoalPage, parent=None):
        from PySide6.QtCore import QObject, Signal

        QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget = _qt()
        self.page = page
        self._busy = False


        class Surface(QWidget):
            def showEvent(surface, event):
                super().showEvent(event)
                self.reload()

        class Result(QObject):
            finished = Signal(bool, str)
            #: 开关动作的回执（ok, 一句话, goal_id）。与创建分开一条：两者的收尾不同。
            schedule_finished = Signal(bool, str, str)

        self.widget = Surface(parent)
        self._result = Result(self.widget)
        self._result.finished.connect(self._created)
        self._result.schedule_finished.connect(self._scheduled)
        self.widget.setObjectName("ai-settings-goal-page")
        layout = QVBoxLayout(self.widget)

        self.summary = QLabel()
        self.summary.setObjectName("ai-settings-goal-summary")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        self.objective = QLineEdit()
        self.objective.setObjectName("ai-settings-goal-objective")
        self.objective.setPlaceholderText("要它一直做的那件事（一句话，判据会随着目标一起存下来）")
        layout.addWidget(self.objective)

        self.conditions = QLineEdit()
        self.conditions.setObjectName("ai-settings-goal-conditions")
        self.conditions.setPlaceholderText("做到什么算完？可留空，多条用分号隔开")
        self.conditions.setAccessibleName("做到什么算完")
        layout.addWidget(self.conditions)
        advanced = QPushButton("高级：验收命令（可选）")
        advanced.setCheckable(True)
        self.command = QLineEdit()
        self.command.setObjectName("ai-settings-goal-command")
        self.command.setPlaceholderText("可选：退出 0 = 通过，例如 python -m pytest -q")
        self.command.setVisible(False)
        advanced.toggled.connect(self.command.setVisible)
        layout.addWidget(advanced)
        layout.addWidget(self.command)

        # 「按产物校验」：三个期望键就是 `service.rs::evaluate_artifact` 认的那三个。
        self.artifact_toggle = QPushButton(f"{goal_criteria.ARTIFACT_TIER_LABEL}（可选）")
        self.artifact_toggle.setObjectName(ARTIFACT_TOGGLE_OBJECT_NAME)
        self.artifact_toggle.setCheckable(True)
        self.artifact_toggle.setToolTip(goal_criteria.ARTIFACT_MEANING)
        self.artifact_body = QWidget()
        artifact_layout = QVBoxLayout(self.artifact_body)
        artifact_layout.setContentsMargins(0, 0, 0, 0)
        self.artifact_path = QLineEdit()
        self.artifact_path.setObjectName(ARTIFACT_PATH_OBJECT_NAME)
        self.artifact_path.setPlaceholderText("产物路径（工作区相对，例如 out/report.md）")
        artifact_layout.addWidget(self.artifact_path)
        artifact_row = QHBoxLayout()
        from PySide6.QtWidgets import QCheckBox

        self.artifact_exists = QCheckBox("要求它存在")
        self.artifact_exists.setObjectName(ARTIFACT_EXISTS_OBJECT_NAME)
        self.artifact_exists.setChecked(True)
        artifact_row.addWidget(self.artifact_exists)
        self.artifact_sha = QLineEdit()
        self.artifact_sha.setObjectName(ARTIFACT_SHA_OBJECT_NAME)
        self.artifact_sha.setPlaceholderText("可选：字节摘要 sha256:<64 位小写十六进制>")
        artifact_row.addWidget(self.artifact_sha, 1)
        self.artifact_size = QLineEdit()
        self.artifact_size.setObjectName(ARTIFACT_SIZE_OBJECT_NAME)
        self.artifact_size.setPlaceholderText("最小字节")
        self.artifact_size.setFixedWidth(96)
        artifact_row.addWidget(self.artifact_size)
        artifact_layout.addLayout(artifact_row)
        artifact_note = QLabel(goal_criteria.ARTIFACT_MEANING)
        artifact_note.setWordWrap(True)
        artifact_layout.addWidget(artifact_note)
        self.artifact_body.setVisible(False)
        self.artifact_toggle.toggled.connect(self.artifact_body.setVisible)

        # 「按评分规则」：judge 是**宿主注册的进程**，没注册就必须当场说不可用。
        self.rubric_toggle = QPushButton(f"{goal_criteria.RUBRIC_TIER_LABEL}（可选）")
        self.rubric_toggle.setObjectName(RUBRIC_TOGGLE_OBJECT_NAME)
        self.rubric_toggle.setCheckable(True)
        self.rubric_body = QWidget()
        rubric_layout = QVBoxLayout(self.rubric_body)
        rubric_layout.setContentsMargins(0, 0, 0, 0)
        from PySide6.QtWidgets import QComboBox, QPlainTextEdit

        from .readonly_fact import WrappingFact

        self.rubric_judge = QComboBox()
        self.rubric_judge.setObjectName(RUBRIC_JUDGE_OBJECT_NAME)
        rubric_layout.addWidget(self.rubric_judge)
        # 规则是**人写的多行文本**：产品没有写 blob 的口子（`ipc/1` 只有 `blob.read`），
        # 所以这一格收文本，由 `goal.create` 落成内容寻址的 blob 并回填 `rubricRef`
        # （`goals/rubric_text.rs`）。原来那一格要一个"已经存在的那份 blob 的摘要"——
        # 用户手上不可能有，于是这一档永远配不完。
        self.rubric_text = QPlainTextEdit()
        self.rubric_text.setObjectName(RUBRIC_TEXT_OBJECT_NAME)
        self.rubric_text.setPlaceholderText(
            "这份规则要它做到什么（一条一行；提交时按内容寻址固定下来，之后改就是另一份）"
        )
        self.rubric_text.setFixedHeight(72)
        rubric_layout.addWidget(self.rubric_text)
        # 这一句是**成句的只读事实**（"判不判得了 + 为什么 + 下一步"）：换行读全，不横滚。
        # W69：它以前是裸 `QLabel`，而 `minimumSizeHint().width()` 取的是最长那个不可断的
        # token——这句话里嵌着一条注册表路径（实测 624px），打开这一档就把整页顶宽。
        # `WrappingFact` 把这条例外的长度封顶，并在 tooltip 里留一份没被折过的全文。
        self.rubric_state = WrappingFact()
        self.rubric_state.setObjectName(RUBRIC_STATE_OBJECT_NAME)
        rubric_layout.addWidget(self.rubric_state)
        self.rubric_body.setVisible(False)
        self.rubric_toggle.toggled.connect(self.rubric_body.setVisible)

        # 两个开关**同一行**：竖向空间是这一页的稀缺资源（展开后表单会挤掉卡片列表），
        # 各占一行白花 26px 换不来任何可读性。
        tier_row = QHBoxLayout()
        tier_row.addWidget(self.artifact_toggle)
        tier_row.addWidget(self.rubric_toggle)
        tier_row.addStretch(1)
        layout.addLayout(tier_row)
        layout.addWidget(self.artifact_body)
        layout.addWidget(self.rubric_body)

        self.confirmation = QLabel()
        self.confirmation.setWordWrap(True)
        layout.addWidget(self.confirmation)
        self.confirm_button = QPushButton("确认条件并开始")
        self.confirm_button.setObjectName("assistantGoalConfirmBtn")
        self.confirm_button.setEnabled(False)
        self.confirm_button.clicked.connect(self._confirm)
        layout.addWidget(self.confirm_button)

        row = QHBoxLayout()
        self.continue_button = QPushButton("持续做至完成")
        self.continue_button.setObjectName(CONTINUE_BUTTON_OBJECT_NAME)
        self.continue_button.setToolTip(
            "只有点了这个按钮才会开始长程推进；普通对话不会自己变成长程任务。"
        )
        self.continue_button.clicked.connect(self._on_continue)
        row.addWidget(self.continue_button)
        row.addStretch(1)
        layout.addLayout(row)

        self.status = QLabel()
        self.status.setObjectName("ai-settings-goal-status")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self._cards_holder = QWidget()
        self._cards_layout = QVBoxLayout(self._cards_holder)
        scroll = QScrollArea()
        scroll.setObjectName("ai-settings-goal-cards")
        scroll.setWidgetResizable(True)
        scroll.setWidget(self._cards_holder)
        layout.addWidget(scroll, 1)

        self.objective.textChanged.connect(self._sync_button)
        self.command.textChanged.connect(self._sync_button)
        self.conditions.textChanged.connect(self._sync_button)
        for editor in (self.artifact_path, self.artifact_sha, self.artifact_size):
            editor.textChanged.connect(self._sync_button)
        self.rubric_text.textChanged.connect(self._sync_button)
        self.rubric_judge.currentIndexChanged.connect(self._sync_button)
        self._sync_judges()
        self._sync_button()
        self.page.load()
        self.refresh()

    # ------------------------------------------------- 判据的两档（W61）
    def _sync_judges(self) -> None:
        """读一次宿主注册表，把 judge 清单和"这一档现在能不能用"画出来。

        注册表是**宿主**的文件（`<store>/goal-judges.json`），所以每次进确认这一步都重读
        一次：用户可能刚照上一句提示补完那一条，页面不该让他重开窗口才看见。
        """
        self.page.bind_judges(
            goal_criteria.host_judges(goal_criteria.find_store_root(self.widget))
        )
        registry = self.page.judges()
        chosen = str(self.rubric_judge.currentData() or "")
        self.rubric_judge.blockSignals(True)
        self.rubric_judge.clear()
        names = registry.names()
        if not names:
            self.rubric_judge.addItem(
                "（读不到注册表）" if not registry.readable() else "（一条 judge 都没注册）", ""
            )
        for name in names:
            self.rubric_judge.addItem(name, name)
        if chosen:
            index = self.rubric_judge.findData(chosen)
            if index < 0:
                index = 0
            self.rubric_judge.setCurrentIndex(index)
        self.rubric_judge.blockSignals(False)
        self._sync_rubric_state()

    def _sync_rubric_state(self) -> None:
        reference = str(self.rubric_judge.currentData() or "")
        caption = self.page.judge_availability(reference).caption()
        self.rubric_state.setText(caption)
        # 全文另一个出口：折行会把里面那条路径硬折开，悬停读一份没折过的。
        self.rubric_state.setToolTip(caption)

    def _artifact_evidence(self) -> tuple[dict | None, str]:
        """这一档填了没有。**路径留空 = 这一档不生效**（与验收命令同一条口径）。"""
        text = self.artifact_path.text().strip()
        if not text:
            return None, ""
        try:
            return goal_criteria.artifact_evidence(
                text,
                exists=self.artifact_exists.isChecked(),
                sha256=self.artifact_sha.text(),
                size_min=self.artifact_size.text(),
            ), ""
        except goal_criteria.CriteriaError as error:
            return None, str(error)

    def _rubric_evidence(self) -> tuple[dict | None, str]:
        text = self.rubric_text.toPlainText()
        if not text.strip():
            return None, ""
        try:
            return goal_criteria.rubric_text_evidence(
                str(self.rubric_judge.currentData() or ""), text
            ), ""
        except goal_criteria.CriteriaError as error:
            return None, str(error)

    def _rubric_identity_problem(self, rubric: dict | None) -> str:
        """写这段文本缺什么身份（空串 = 不缺）。

        只有**文本**那一档要身份：它要被落成 store 里的一份内容寻址的 blob
        （`goals/rubric_text.rs` 的 `rubric_identity_required`）。缺哪一维就点名哪一维，
        与「我已核对」那一行同一个判据（`goal_attest.identity_gaps`）。
        """
        if not rubric or goal_criteria.RUBRIC_TEXT_KEY not in (rubric or {}):
            return ""
        gaps = goal_attest.identity_gaps(self.page.identity())
        if not gaps:
            return ""
        return "评分规则这段现在发不出去：缺 identity 里的" + "、".join(gaps) + "。"

    def _on_continue(self) -> None:
        self._sync_judges()
        statements = condition_statements(self.conditions.text(), self.objective.text())
        command = self.command.text().strip()
        artifact, artifact_problem = self._artifact_evidence()
        # judge 能不能判要**先**问：注册表里一条都没有时，说"没选 judge"没有意义——用户
        # 要读的是"宿主没注册，去哪儿加那一条"。
        status = self.page.judge_availability(str(self.rubric_judge.currentData() or ""))
        if self.rubric_text.toPlainText().strip() and not status.registered:
            rubric, rubric_problem = None, status.caption()
        else:
            rubric, rubric_problem = self._rubric_evidence()
        lines = ["请确认完成条件："] + [
            f"{index}. {statement}" for index, statement in enumerate(statements, 1)
        ]
        if command:
            lines.append(f"机器检查：{command} 退出 0")
        if artifact:
            lines.append(
                f"{goal_criteria.ARTIFACT_TIER_LABEL}：{goal_criteria.artifact_statement(artifact)}"
            )
        if rubric:
            lines.append(
                f"{goal_criteria.RUBRIC_TIER_LABEL}：{goal_criteria.rubric_statement(rubric)}"
            )
        problem = artifact_problem or rubric_problem or self._rubric_identity_problem(rubric)
        if problem:
            # 判不了的一条判据不许被确认：建完之后由引擎记一条 `judge_unavailable` 等于
            # 让用户以为它算得出来（`service.rs::evaluate_rubric`）。缺身份同理——发出去
            # 也只会被服务端拒（`rubric_identity_required`），当场说清缺哪一维。
            lines.append(problem)
            self.confirmation.setText("\n".join(lines))
            self.confirm_button.setEnabled(False)
            return
        if artifact:
            lines.append(f"{goal_criteria.ARTIFACT_TIER_LABEL}：{goal_criteria.ARTIFACT_MEANING}")
        if not (command or artifact or rubric):
            lines.append(
                "没有独立判据，这一轮会是「已答复，未独立核验」：交付后仍需你自己核对，"
                "引擎不会把它标成通过。"
            )
        self.confirmation.setText("\n".join(lines))
        self.confirm_button.setEnabled(True)

    def _confirm(self) -> None:
        import threading

        objective, command, conditions = (
            self.objective.text(), self.command.text(), self.conditions.text()
        )
        artifact, artifact_problem = self._artifact_evidence()
        rubric, rubric_problem = self._rubric_evidence()
        problem = (
            artifact_problem or rubric_problem or self._rubric_identity_problem(rubric)
        )
        if problem:
            self.confirmation.setText(problem)
            self.confirm_button.setEnabled(False)
            return
        self._busy = True
        self._sync_button()
        self.status.setText("等待启动：正在创建并投递，尚未收到引擎回执。")
        self.status.show()
        result = self._result
        page = self.page

        def run():
            ok = page.create(objective, command, conditions=conditions,
                             artifact=artifact, rubric=rubric)
            try:
                result.finished.emit(ok, page.last_reason())
            except RuntimeError:
                pass

        threading.Thread(target=run, name="goal-start", daemon=True).start()

    def _created(self, ok: bool, reason: str) -> None:
        self._busy = False
        if ok:
            self.objective.clear()
            self.command.clear()
            self.conditions.clear()
            for editor in (self.artifact_path, self.artifact_sha, self.artifact_size):
                editor.clear()
            self.rubric_text.clear()
            self.artifact_exists.setChecked(True)
            self.confirmation.clear()
        self._sync_button()
        self.refresh()
        self.status.setText(reason)
        self.status.setVisible(bool(reason))

    def _sync_button(self) -> None:
        self.continue_button.setEnabled(bool(self.objective.text().strip()) and not self._busy)
        self.confirm_button.setEnabled(False)
        self.confirmation.clear()
        for editor in (self.objective, self.command, self.conditions,
                       self.artifact_path, self.artifact_sha, self.artifact_size,
                       self.rubric_text):
            editor.setEnabled(not self._busy)
        self._sync_rubric_state()

    # ---------------------------------------------------------------- 画
    def refresh(self) -> None:
        _, QLabel, _, QPushButton, _, QVBoxLayout, QWidget = _qt()
        self.summary.setText(self.page.describe())
        reason = self.page.last_reason()
        self.status.setText(reason if reason else "")
        self.status.setVisible(bool(reason))

        while self._cards_layout.count():
            item = self._cards_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        for card in self.page.cards():
            box = QWidget()
            box_layout = QVBoxLayout(box)
            head = QLabel(f"{card.objective}")
            head.setWordWrap(True)
            head.setObjectName("ai-settings-goal-card-objective")
            box_layout.addWidget(head)
            state = QLabel(card.status_text())
            state.setObjectName("ai-settings-goal-card-status")
            box_layout.addWidget(state)
            detail = QLabel(
                f"{card.completion_text()} · {card.progress_text()} · "
                f"下一步：{card.next_action or '（未给）'}"
            )
            detail.setWordWrap(True)
            detail.setObjectName("ai-settings-goal-card-detail")
            box_layout.addWidget(detail)
            proof = QLabel(card.evidence_text())
            proof.setWordWrap(True)
            proof.setObjectName("ai-settings-goal-card-evidence")
            box_layout.addWidget(proof)
            for criterion in card.criteria():
                row = self._criterion_row(card, criterion)
                if row is not None:
                    box_layout.addWidget(row)
            for target in self.page.attest_targets(card.goal_id):
                box_layout.addWidget(self._attest_block(card, target))
            if card.status in {"active", "paused", "blocked"}:
                pause = card.status == "active"
                action = QPushButton("暂停" if pause else "继续")
                action.setObjectName("assistantGoalPauseBtn" if pause else "assistantGoalResumeBtn")
                action.clicked.connect(lambda _checked=False, c=card, p=pause: self._change_card(c, p))
                box_layout.addWidget(action)
            # 开关画在"活的"卡片上；但**开着的那一个永远要能关**——目标跑完（completed）
            # 之后卡片只剩只读信息，那条还在触发的定时项就会失去出口，只能等它连失败被自动
            # 暂停，或者去另一个面板里翻。
            current = self.page.schedule_state(card.goal_id)
            if current.enabled or card.status in {"active", "paused", "blocked"}:
                box_layout.addWidget(self._schedule_row(card, current))
            self._cards_layout.addWidget(box)

    def _criterion_row(self, card: GoalCard, criterion: dict):
        """产物档与评分规则档各画一行：这一条查什么、现在算不算过、judge 在哪。

        `check` / `manual` 不画（前者在确认那一屏已经写清，后者有自己的核对入口），
        这两种也不许在这里长成第三个入口。
        """
        _, QLabel, _, _, _, _, _ = _qt()
        kind = str(criterion.get("kind") or "")
        evidence = criterion.get("evidence") or {}
        passed = bool(card.criterion_evidence(criterion.get("id")).get("passed"))
        if kind == goal_criteria.KIND_ARTIFACT:
            text = f"{goal_criteria.ARTIFACT_TIER_LABEL} · " \
                   f"{goal_criteria.artifact_statement(evidence)}"
            scope = goal_criteria.artifact_scope_text()
            if passed and scope:
                text = f"{text} · {scope}"
            elif not passed:
                text = f"{text}（这一轮还没有通过证据）"
            label = QLabel(text)
            label.setObjectName(CARD_ARTIFACT_OBJECT_NAME)
            label.setWordWrap(True)
            return label
        if kind == goal_criteria.KIND_RUBRIC:
            status = self.page.judge_availability(evidence.get("judgeRef"))
            text = (
                f"{goal_criteria.RUBRIC_TIER_LABEL} · "
                f"{goal_criteria.rubric_statement(evidence)} · {status.caption()}"
            )
            label = QLabel(text)
            label.setObjectName(CARD_RUBRIC_OBJECT_NAME)
            label.setWordWrap(True)
            return label
        return None

    def _attest_block(self, card: GoalCard, target: goal_attest.AttestTarget):
        """一条人工判据的核对入口：参数摊开 + 一句说明 + 「我已核对」。"""
        from PySide6.QtWidgets import (
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QPushButton,
            QVBoxLayout,
            QWidget,
        )

        box = QWidget()
        box_layout = QVBoxLayout(box)
        box_layout.setContentsMargins(0, 0, 0, 0)
        title = QLabel(
            f"人工核对 · {target.criterion_id}：{target.statement}"
            + ("（引擎说这条还没有机器证据）" if target.uncovered else "")
        )
        title.setObjectName(ATTEST_TARGET_OBJECT_NAME)
        title.setWordWrap(True)
        box_layout.addWidget(title)
        params = QLabel(target.params_text())
        params.setObjectName(ATTEST_PARAMS_OBJECT_NAME)
        params.setWordWrap(True)
        box_layout.addWidget(params)
        meaning = QLabel(goal_attest.MEANING_CAPTION)
        meaning.setObjectName(ATTEST_MEANING_OBJECT_NAME)
        meaning.setWordWrap(True)
        box_layout.addWidget(meaning)
        if target.attested:
            done = QLabel(target.attested_text())
            done.setObjectName(ATTEST_ATTESTED_OBJECT_NAME)
            done.setWordWrap(True)
            box_layout.addWidget(done)
        note = QLineEdit()
        note.setObjectName(ATTEST_NOTE_OBJECT_NAME)
        note.setPlaceholderText(goal_attest.NOTE_PLACEHOLDER)
        note.setToolTip("没有说明的确认等于没有核对，所以这里必须写点什么。")
        note.setEnabled(target.can_attest)
        button = QPushButton(goal_attest.ATTEST_BUTTON_TEXT)
        button.setObjectName(ATTEST_BUTTON_OBJECT_NAME)
        button.setAccessibleName(goal_attest.ATTEST_BUTTON_TEXT)
        button.setToolTip(
            "点它会把你的说明记成 user_attested（你的话，不是机器验证）。"
        )
        button.setEnabled(False)
        note.textChanged.connect(
            lambda text, key=button, item=target: key.setEnabled(
                item.can_attest and not goal_attest.confirmation_error(text)
            )
        )
        button.clicked.connect(
            lambda _checked=False, goal_id=card.goal_id,
            criterion_id=target.criterion_id, editor=note: self._attest(
                goal_id, criterion_id, editor
            )
        )
        row = QHBoxLayout()
        row.addWidget(note, 1)
        row.addWidget(button)
        box_layout.addLayout(row)
        return box

    def _attest(self, goal_id: str, criterion_id: str, editor) -> None:
        self.page.attest(goal_id, criterion_id, editor.text())
        self.refresh()

    def _schedule_row(self, card: GoalCard, current: goal_schedule.GoalScheduleState):
        """定时推进那一行：开关 + 间隔 + 一句"错过的时间窗不补跑"。

        `setChecked` 在接线**之前**：否则画一次卡片就等于用户点了一下，默认关的那条规矩
        会在第一次重画时被自己破掉。
        """
        from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QLineEdit, QVBoxLayout, QWidget

        box = QWidget()
        box_layout = QVBoxLayout(box)
        box_layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        toggle = QCheckBox("按计划自动推进")
        toggle.setObjectName(SCHEDULE_TOGGLE_OBJECT_NAME)
        minutes = QLineEdit(str(current.interval_min))
        minutes.setObjectName(SCHEDULE_MINUTES_OBJECT_NAME)
        minutes.setFixedWidth(56)
        unit = QLabel("分钟一次")
        caption = QLabel(current.caption())
        caption.setObjectName(SCHEDULE_CAPTION_OBJECT_NAME)
        caption.setWordWrap(True)
        toggle.setChecked(bool(current.enabled))
        toggle.setToolTip(
            "打开后由定时任务按间隔自动推进这个目标；关掉就撤掉那条定时项。"
        )
        if current.reason:
            toggle.setEnabled(False)
            minutes.setEnabled(False)
        toggle.toggled.connect(
            lambda checked, goal_id=card.goal_id, editor=minutes: self._toggle_schedule(
                goal_id, checked, editor
            )
        )
        row.addWidget(toggle)
        row.addWidget(minutes)
        row.addWidget(unit)
        row.addStretch(1)
        box_layout.addLayout(row)
        box_layout.addWidget(caption)
        return box

    def _toggle_schedule(self, goal_id: str, checked: bool, minutes) -> None:
        """拨开关：判定与落盘都在 worker 线程（建任务可能要等确认卡，最长 40 秒）。"""
        import threading

        self._busy = True
        self._sync_button()
        self.status.setText("正在改定时推进…")
        self.status.show()
        interval = minutes.text()
        result = self._result
        page = self.page

        def run():
            ok = (
                page.enable_schedule(goal_id, interval)
                if checked
                else page.disable_schedule(goal_id)
            )
            try:
                result.schedule_finished.emit(ok, page.last_reason(), goal_id)
            except RuntimeError:
                pass

        threading.Thread(target=run, name="goal-schedule", daemon=True).start()

    def _scheduled(self, _ok: bool, reason: str, _goal_id: str) -> None:
        # 这个槽在 GUI 线程跑（worker 线程的信号排队过来），正是调度器 QTimer 的归属线程
        # ——开/关之后必须在这里重排一次，否则表根本没排上（见 `goal_schedule.rearm`）。
        self.page.rearm_schedule()
        self._busy = False
        self._sync_button()
        self.refresh()
        self.status.setText(reason)
        self.status.setVisible(bool(reason))

    def _change_card(self, card: GoalCard, pause: bool) -> None:
        change = self.page.pause if pause else self.page.resume
        change(card.goal_id, card.revision)
        self.refresh()

    def reload(self) -> None:
        if not self._busy:
            # 注册表要在**显示的那一刻**再读一次：窗口装配这页的时候控件还没有父，
            # 沿树问不到宿主 config（`ai_settings_entry.extra_pages` 先建页、后装窗）。
            self._sync_judges()
            self.page.load()
            self.refresh()
