"""「继续这条」的判定与结局：**零 Qt**，行上的按钮与失败那句中文都从这里来。

## 什么是续跑（H 侧钉住的边界）

`task.resume` 续的是**同一条** child：同一个 `childSessionId` / `childBranchId`、同一个
角色与预算账户，`prompt` 只是这一轮的新指令（`crates/pet-harness/src/tasks/service.rs:2164`
`resume_child`；产品侧只读它）。所以界面不能把它画成"又派了一条新子任务"。

合法相位只有一处：**终态且不是 `unknown`**（`fish_school_batch.rs:1953-1990` 拒绝在跑的、
`:2264-2279` 拒绝非终态与未知）。产品侧看到的 `status` 是 `task_tree.status_of` 折出来的词——
`phase == settled` 会写成 `settled`/`committed`/`failed`/`conflict`/`cancelled` 之一，所以这一族
都算合法；`spawned`/`running`/`queued`/`unknown`/`unreported` 都不算。另外两条是**服务端只有
它知道、产品侧却能先说清**的：

* 父回合必须还开着（`service.rs:2285-2291`）：续跑要占那个回合的名额与预算池，回合结束
  之后服务端一律拒绝，重启之后也不会重建那个名额（`fish_school_batch.rs:2180-2245`）；
* 只有**带角色**的行留下了完整的执行快照（协议 / 端点 / 窗口 / 上限）——
  `fish_school_provider.rs:2569-2585`。普通子任务的续跑会被服务端明确拒绝，这一条不在界面里
  假装能成（不在客户端先判死，因为"拒绝"是服务端的事实，原话必须能上屏）。

## 为什么看起来"能"却还是失败

排队（`status: queued`）不是失败，是受理；不是 `running`（`fish_school_batch.rs:2058-2100`
——槽满了就排队，不绕 cap）。池里没有额度时则是**拒绝**而不是排队
（`fish_school_continuous.rs:2566`，`a_resume_with_no_pool_room_settles_the_new_run...`）。
两者在这里都要分开说，否则用户会以为"没反应"。

## 失败怎么说

服务端拒绝是 `-32602` + `data.reason=not_resumable`（`task_list_rpc.rs:530`），句子在
`message`/`data.detail` 里。这里给一句中文，同时把**服务端原话原样**留在
:attr:`ResumeOutcome.detail`——用户要追问时读到的必须是引擎说过的那句话，不是我们转述的。
认不出的句子只给"服务端拒绝了这次续跑"，绝不改写成成功。

中文那一句**只按服务端 detail 里的事实说，不按错误码猜**。同一个短语在 H 里属于不同分支，
其中 `does not hold it` 一族最容易被猜错：父回合刚结束（真机 e2e 的常态）服务端说的是
"…does not hold it: a resume continues the **live slot** it was accepted with (parent turn,
queue, pinned plan, budget pool)"——那是**那个活着的槽位没了**，不是"引擎重启过"。所以：

* detail 里写了 live slot → 说回合已经结束（:data:`LIVE_SLOT_GONE_TEXT`，与
  :data:`NO_LIVE_TURN_TEXT` 同一句事实）；
* detail 自己写了重启（`restart` / `previous process` / `was killed`）→ 才说重启
  （:data:`ENGINE_RESTARTED_TEXT`），且优先于上面那句；
* 记录里还写着在跑而这一进程手上没有 → 说"可能还在别处跑"；
* `the resumed run could not be started`（`service.rs:2507-2521`）在 H 里是**三条不同的
  收尾**：名额排不上 / 工作区快照做不成 / 停止先到。服务端只把子任务的**结果摘要**拼进这
  句话，`data` 里没有结构化 kind（只有 `reason=not_resumable` + `detail`）：认得出成因才说
  成因，认不出只说"没能重新排进去"并带上原原因；
* 什么都没写 → 只剩中性措辞（:data:`GENERIC_REFUSAL_TEXT`），**不断言具体原因**。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Mapping

#: 行上那枚按钮的字（与 `task_tree_view.RESUME_TEXT` 同一处定义，视图只引用）。
RESUME_TEXT = "继续这条"
#: 已经点下去、请求还在飞。
RESUME_PENDING_TEXT = "续跑中…"
#: 这一轮没有续跑通道（没接上服务端 / 壳层没给）。
NO_CHANNEL_TEXT = "没有发出去：这一轮没有续跑通道（面板没有接上服务端）"
#: 同一个 child 已经有一条在飞（视图与接线层的单飞都不会让第二条真的发出去）。
ALREADY_RESUMING_TEXT = "已经在续跑这一条了：等这次有结局再点"
#: 父回合结束了（或这一轮已经收口）：续跑要的那个名额不存在了。
NO_LIVE_TURN_TEXT = "续不了：它所属的父回合已经结束（续跑要占那个回合的名额与预算池）"
#: 用户点「继续这条」时给这一轮的新指令。它不是"重来"：指令只说接着往下做。
DEFAULT_PROMPT = "接着上次的进展继续把它做完；不要重头再来，也不要重复已经落地的写入。"
#: 这一行根本没有 task id（派单被拒 / 还没派出）。
NO_TASK_ID_TEXT = "这一行没有 task id（派单被拒 / 还没派出），没有可续的子任务"
#: 执行引擎没接上（关过窗 / 连接没了）：没有客户端就发不出去，也不许假装发了。
NO_ENGINE_TEXT = "没有发出去：这一条现在续不了（已断开执行引擎）"
#: 那个「活着的槽位」里到底是什么（服务端原话 parent turn / queue / pinned plan / budget pool）：
#: 下面两句都要说它，只写一遍。
_SLOT_PARTS = "父回合、队列、钉住的计划、预算池"
#: 服务端确认「记录还在、那个活着的槽位没了」（`service.rs` 的终态行分支）：续跑要占的就是
#: 那个槽位，服务端不按记录重建它。事实与 :data:`NO_LIVE_TURN_TEXT` 同一句，只是多说了记录
#: 里还剩这一行——所以从它派生，不另写一遍。
#: **这一句不说"引擎重启过"**：父回合刚结束时服务端说的也是这一句（`does not hold it …
#: live slot`），说重启就是替服务端猜原因。
LIVE_SLOT_GONE_TEXT = NO_LIVE_TURN_TEXT + (
    f"：记录里还有这一行，但那个活着的槽位（{_SLOT_PARTS}）已经不在了，"
    "服务端不按记录重建它")
#: 只有服务端 detail 自己说了重启（`restart` / `previous process` / `was killed`）才说这一句。
ENGINE_RESTARTED_TEXT = (
    f"续不了：引擎重启过——这一行还在记录里，但重启前那个活着的槽位（{_SLOT_PARTS}）"
    "不会按记录重建")
#: 记录里还写着在跑、这一进程手上却没有它：可能还在别处跑，说成"回合结束"就是自相矛盾。
ELSEWHERE_LIVE_TEXT = (
    "续不了：它的记录里还写着在跑，但这一进程手上没有它——这一份活可能还有人在别处跑，"
    "一份活不许跑两次，等它收尾再继续")
#: detail 里没有认得的句子、message 也认不出：只说服务端拒了，**不替它断言原因**。
GENERIC_REFUSAL_TEXT = "续不了：服务端拒绝了这次续跑（它没有说清原因）"

#: `phase == settled` 在产品侧的**全部拼写**（`task_tree.status_of`）。H 只认
#: `ChildPhase::Settled`，产品侧这一族都是它。
RESUMABLE_STATUSES = frozenset({"settled", "committed", "failed", "conflict", "cancelled"})

#: 还在跑 / 还在排队：非终态，H 一律拒绝（"一个活不许跑两次"）。
LIVE_STATUSES = frozenset({"spawned", "running"})

_STATUS_TEXT = {
    "spawned": "已派出",
    "running": "进行中",
    "queued": "排队中",
    "settled": "已收尾",
    "committed": "已交付",
    "conflict": "结果冲突",
    "failed": "失败",
    "cancelled": "已取消",
    "unknown": "结果未知",
    "unreported": "未回报",
    "refused": "没能派出",
    "unreadable": "读不懂这一行",
}


@dataclass(frozen=True)
class ResumeVerdict:
    """这一行能不能续，以及为什么（`reason` 在不能续时非空）。"""

    allowed: bool = False
    reason: str = ""
    #: 能续，但有一条**已知限制**要先说（目前只有"没有角色 → 可能没有完整执行快照"）。
    caveat: str = ""
    #: 不能续，但**入口仍要摆着**：那一种"不能"不是用户从这一行上看不出来的（父回合已经
    #: 结束就属于这种——行上只有「已交付」，没有任何字说它永远续不了）。点了不假装受理，
    #: 只把 :attr:`reason` 写回行上。其它"不能"仍不摆按钮：那是行自己的状态已经说了的事
    #: （在跑、排队、结果未知、未回报）。
    entry_kept: bool = False

    @property
    def tooltip(self) -> str:
        """按钮的悬停提示：这条动作做什么 + 那条已知限制（有就写）。"""
        parts = [f"{RESUME_TEXT}：让同一个子任务接着原来的会话与分支往下做"
                 "（不是新派一条，也不清空它已经做过的事）。"]
        if self.caveat:
            parts.append(self.caveat)
        return "\n".join(parts)


def verdict(row, *, parent_turn_live: bool = True) -> ResumeVerdict:
    """一行是否能续跑。判据全部来自服务端（见模块文档），这里不自己发明相位。

    `parent_turn_live` 由接线层给：这一行出生时的父回合是不是**此刻还开着**的那一个。
    """
    task_id = str(getattr(row, "task_id", "") or "")
    status = str(getattr(row, "status", "") or "")
    if not task_id:
        return ResumeVerdict(reason="这一行没有 task id（派单被拒 / 还没派出），没有可续的子任务")
    if status in LIVE_STATUSES:
        return ResumeVerdict(
            reason=f"它还在跑（{_STATUS_TEXT.get(status, status)}）：同一份活不许跑两次，"
                   "等它收尾后再继续")
    if status == "queued":
        return ResumeVerdict(
            reason="它还在排队：它还没真的跑过，等它跑完收尾了才有可续的那一版")
    if status == "unknown":
        return ResumeVerdict(
            reason="它上一次的结局是「结果未知」（重启或被杀在无法证明副作用的窗口里）："
                   "续跑可能把同样的写入再做一遍，服务端不会续它")
    if status == "unreported":
        return ResumeVerdict(
            reason="它的结局是「未回报」：父回合结束时没人回报它停在哪一步，续不到它后面")
    if status not in RESUMABLE_STATUSES:
        return ResumeVerdict(
            reason=f"当前状态（{_STATUS_TEXT.get(status, status or '未知')}）不是可续的终态")
    if not parent_turn_live:
        # 父回合结束不是这一行自己的相位能说明的（行上只写「已交付」）：入口留着，
        # 点一下才说得出"为什么续不了"。H 侧规则没变（`service.rs:2285-2291` 一律拒绝）。
        return ResumeVerdict(reason=NO_LIVE_TURN_TEXT, entry_kept=True)
    caveat = ""
    if not getattr(row, "has_role", False):
        caveat = ("这一条没有鱼群角色：服务端只给带角色的行留了完整的执行快照，"
                  "续跑可能被拒绝（会在这里写出原因）。")
    return ResumeVerdict(allowed=True, caveat=caveat)


@dataclass(frozen=True)
class ResumeOutcome:
    """一次续跑的结局：受理（在跑 / 排队）或拒绝，外加一句上屏的中文。

    `detail` 是**服务端原话**（拒绝时是 `message`/`data.detail`，受理时是回执里的
    `childSessionId` 之类的原文），原样保留，不改写。
    """

    task_id: str = ""
    accepted: bool = False
    status: str = ""
    queued: bool = False
    note: str = ""
    detail: str = ""
    reason: str = ""

    @property
    def refused(self) -> bool:
        return not self.accepted

    @property
    def running(self) -> bool:
        """受理且**现在就在跑**。排队不是这一格。"""
        return self.accepted and not self.queued

    @property
    def row_text(self) -> str:
        return self.note


def outcome_from_receipt(task_id: str, receipt) -> ResumeOutcome:
    """`task.resume` 的回执 → 结局。`status` 只有 `running` / `queued` 两种拼写。"""
    status = str(getattr(receipt, "status", "") or "")
    queued = bool(getattr(receipt, "queued", False)) or status == "queued"
    child_session = str(getattr(receipt, "child_session_id", "") or "")
    if status not in ("running", "queued"):
        # 回执不是两种已知拼写之一：不知道它有没有重新开始，不许猜成成功。
        return ResumeOutcome(
            task_id=task_id,
            note=f"续跑的答案读不懂（服务端说「{status or '空'}」）：不知道它有没有重新开始",
            detail=f"status={status!r} childSessionId={child_session}",
        )
    if queued:
        return ResumeOutcome(
            task_id=task_id, accepted=True, status="queued", queued=True,
            note="已受理：排队等一个名额（不绕并发上限），轮到了它自己开始",
            detail=f"status=queued childSessionId={child_session}",
        )
    return ResumeOutcome(
        task_id=task_id, accepted=True, status="running", queued=False,
        note="已继续这条子任务：服务端已受理，它接着原来的会话与分支往下做",
        detail=f"status=running childSessionId={child_session}",
    )


def _detail_needles() -> tuple:
    """服务端 `NotResumable` 的句子 → 一句中文。

    针脚取自 H 自己的措辞（`service.rs` 的 `NotResumable { reason }` 各分支）。顺序有意义：
    越具体的先判。**越具体的说法胜过越笼统的那句**——服务端明说重启时，即便同一句里也带着
    `live slot`，说的仍是重启。

    `does not hold it` 在 H 里有三个分支，含义各不相同，不许按这一个短语一刀切：

    * `its row still says "running" and this process does not hold it …` → 可能还在别处跑；
    * `… does not hold it: a resume continues the live slot …` → 那个活着的槽位没了（父回合
      结束；真机 e2e 最常见的一档）；
    * `its outcome is unknown … does not hold its context either` → 结局未知（先判，见上）。

    还有三支只在**后半句**说得清、认错了就会把两件事混成一件：

    * `it is X now, and one job must not run twice` → 这一次续跑没续上（另一次抢先开了）；
    * `its record is not the settled run … (its state or generation moved)` → 记录里那一次
      已经不是这一进程收尾的跑（状态/轮次变了），**不是**"没排上、可以再续一次"；
    * `no provider configured for child tasks` → 快照在，缺的是模型服务（与"没有留下快照"
      是两支）。

    `the resumed run could not be started` 是**一族**句子：H 把排队后没开成的三种收尾
    （名额排不上 / 工作区快照做不成 / 停止先到，`service.rs:2806-2889`）的子任务结果摘要
    原样拼进 `{reason}`，`data` 里没有结构化 kind。三条摘要各有各的针脚，所以各说各的；
    三条都不像时**不挑一个断言**，由 :func:`_unstarted_note` 说"没能重新排进去"并带上
    原原因。认不出的句子不猜，落到 :data:`GENERIC_REFUSAL_TEXT`。
    """
    return (
        ("still `", "它还在跑：同一份活不许跑两次，等它收尾再继续"),
        # 排队期间另一次续跑抢先开始了（`service.rs:2429`）：说的是**这一次没有续上**，
        # 而那一条现在在跑——不是"spawn 之后还在跑，等它收尾"那句。
        ("now, and one job must not run twice",
         "它现在已经在跑了（这一次续跑没有续上：一份活不许跑两次，那一条照旧在跑）"),
        ("outcome is unknown", "它上一次的结局未知：续跑可能把同样的写入再做一遍，服务端不会续它"),
        # 记录里还写着在跑、这一进程手上没有它：先于下面那句，否则会被说成"回合已结束"。
        ("still says `", ELSEWHERE_LIVE_TEXT),
        ("execution snapshot is incomplete",
         "它没有完整的执行快照（协议/端点/上限没记全——普通子任务没有角色快照就是这一档）"),
        ("no execution snapshot",
         "这一行没有留下执行快照（早于那一列的老记录），服务端不会按今天的配置去猜"),
        # 服务端自己说了重启才说重启（`unknown` 那一支的 "previous process was killed" 已被
        # 上面 "outcome is unknown" 先接住，这里接的是真正重启导致的槽位消失）。
        ("restart", ENGINE_RESTARTED_TEXT),
        ("previous process", ENGINE_RESTARTED_TEXT),
        ("was killed", ENGINE_RESTARTED_TEXT),
        # 终态行 + 这个名字：那个活着的槽位没了。**不是**"引擎重启过"。
        ("live slot", LIVE_SLOT_GONE_TEXT),
        # 只剩 `does not hold it` 这个短语：两种成因都说得通，不挑一个断言，把事实说清就好。
        ("does not hold it",
         "续不了：这一条还在记录里，但服务端手上没有它那个活着的槽位（引擎重启过，"
         "或者那个回合已经结束）：续跑不重建名额"),
        ("parent turn has already ended",
         "父回合已经结束：续跑要占那个回合还开着的名额与预算池"),
        ("predates run generations",
         "这一行的轮次早于「第几轮」那一列，分不清新旧两次写入，不在猜的基础上续"),
        # 排队期间记录的状态/轮次被改过（`service.rs:2454`）：那一次已经不是我手上这次
        # 收尾的跑了。它与「没能开成」那一族不同——服务端说的是"这次没有续"，不是"可以再续一次"。
        ("is not the settled run",
         "记录里那一次已经不是我手上这次收尾的跑了（它的状态或轮次变了）：这次没有续，"
         "等记录能读到再试一次"),
        # 快照在，缺的是这个进程的模型服务（`tasks/runner.rs` 的 `snapshot_plan`）：不许说成
        # "这一行没有留下执行快照"——那是另一支。
        ("no provider configured",
         "这个进程没有给子任务配置可用的模型服务：它那份执行快照重建不出来，续跑不拿今天的"
         "配置去猜"),
        # `the resumed run could not be started` 一族的三条成因。服务端只拼子任务的结果摘要
        # （没有结构化 kind），所以按摘要自己的措辞分流；认不出时由 `_unstarted_note` 中性说。
        ("request pool had no room",
         "这次续跑没能开工：这个回合的请求名额（预算池）已经用完了"
         "（它已经收口，可以再续一次）"),
        # 老服务端/测试里的拼写（`the budget pool has no room`）。
        ("budget pool has no room",
         "这次续跑没能开工：这个回合的请求名额（预算池）已经用完了"
         "（它已经收口，可以再续一次）"),
        ("snapshot could not be taken",
         "这次续跑没能开工：工作区快照没能做成，所以它没有开始"
         "（它已经收口，可以再续一次）"),
        ("had not started yet",
         "这次续跑没能开工：它还没开始，停止先到了（它已经收口，可以再续一次）"),
    )


def _note_for(spoken: str) -> str:
    """认得的句子 → 一句中文；一句都认不出返回空串（调用方据此退回中性措辞）。"""
    for needle, note in _detail_needles():
        if needle in spoken:
            return note
    return ""


#: H 对「排队后没开成」的统一开头（`service.rs:2518-2523`）：后面拼的是子任务结果摘要。
_UNSTARTED_NEEDLE = "could not be started"


def _unstarted_reason(spoken: str) -> str:
    """`the resumed run could not be started: {reason}. It is settled...` → `{reason}`。"""
    index = spoken.find(_UNSTARTED_NEEDLE)
    if index < 0:
        return ""
    tail = spoken[index + len(_UNSTARTED_NEEDLE):].lstrip(" :—-")
    for stop in (". It is settled", ". it is settled"):
        cut = tail.find(stop)
        if cut >= 0:
            tail = tail[:cut]
    return tail.strip().rstrip(".").strip()


def _unstarted_note(spoken: str) -> str:
    """`could not be started` 但成因认不出：说"没能重新排进去"+ 原原因，**不猜**成因。

    这一族在服务端有三条不同的收尾（名额 / 快照 / 停止先到），但那三条都靠结果摘要的措辞
    才分得出来。摘要不像任何一条时，硬说是其中一条就是替服务端编原因——这里只复述它说过
    的那段摘要。
    """
    if _UNSTARTED_NEEDLE not in spoken:
        return ""
    reason = _unstarted_reason(spoken)
    if reason:
        return (f"这次续跑没能重新排进去：服务端说的原因是「{reason}」"
                "（它已经收口，可以再续一次）")
    return "这次续跑没能重新排进去：服务端没有说清它为什么没开始（它已经收口，可以再续一次）"


def outcome_from_error(task_id: str, error) -> ResumeOutcome:
    """一次失败 → 结局。`code`/`name`/`data` 按既有信封读；不确定的一律不判成成功。"""
    code = getattr(error, "code", None)
    name = str(getattr(error, "name", "") or "")
    message = str(getattr(error, "message", "") or error or "")
    data = getattr(error, "data", None)
    data = data if isinstance(data, Mapping) else {}
    reason = str(data.get("reason") or "")
    detail = str(data.get("detail") or "")

    def _refused(note: str) -> ResumeOutcome:
        return ResumeOutcome(task_id=task_id, note=note, detail=message or detail,
                             reason=reason)

    if code == -32042 or name == "not_attached" or reason == "not_your_child":
        return _refused("续不了：这条子任务不属于当前回合（服务端按回合核对了所有权）")
    if reason == "unknown_task":
        return _refused("续不了：服务端不认识这个子任务（可能已经随上一个会话消失）")
    if reason in ("prompt_missing", "task_id_missing", "identity_turn_missing", "task_id_shape"):
        return _refused(f"没有发出去：续跑的请求不完整（{message}）")
    kind = type(error).__name__
    if (name in ("timeout", "transport_closed") or kind in ("HarnessTimeout",
                                                           "HarnessTransportClosed")
            or "did not answer" in message):
        return _refused("续跑没有回音：不知道它有没有重新开始（连接超时/断开）")
    spoken = f"{detail} {message}".strip()
    # 事实优先：先只按 `data.detail` 判（那是服务端给的那一句）。detail 与 message 说法打架
    # 时以 detail 为准；detail 里没有认得的句子才看 message；都没有就退回中性措辞——绝不按
    # 错误码（-32602 / not_resumable）猜原因。`could not be started` 一族在 detail 里认不出
    # 成因时也不改看 message 的分支：detail 已经说了"这次没开成"，message 里那半句是转述。
    note = _note_for(detail) or _unstarted_note(detail)
    if not note:
        note = _note_for(message) or _unstarted_note(message)
    if note:
        return _refused(note)
    if "could not be read" in spoken:
        return _refused("记录读不到（不是「没有这条子任务」）：服务端没能证明它现在是什么样子")
    if message:
        return _refused(f"续不了：服务端拒绝了这次续跑（原话：{message}）")
    return _refused(GENERIC_REFUSAL_TEXT)


class SingleFlight:
    """同一个 child 只许一条续跑请求在飞（线程安全；工作线程里真的会并发问）。

    为什么需要第二道闸（视图上已经有一枚按钮的单飞）：按钮属于一个控件，而同一行可能在
    重画/整批动作里换一个控件再发一次；"一个活不许跑两次"这条规矩不能靠控件的生命周期。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy: set = set()

    def claim(self, key: str) -> bool:
        """占住这个 key；已经有人占着就返回 `False`（调用方据此说"已经在续跑"）。"""
        key = str(key or "")
        if not key:
            return False
        with self._lock:
            if key in self._busy:
                return False
            self._busy.add(key)
            return True

    def release(self, key: str) -> None:
        with self._lock:
            self._busy.discard(str(key or ""))

    def busy(self, key: str) -> bool:
        with self._lock:
            return str(key or "") in self._busy


def run(
    task_id: str,
    *,
    identity,
    parent_turn: str,
    live_turn: str,
    client,
    flight: SingleFlight,
    prompt: str = DEFAULT_PROMPT,
) -> ResumeOutcome:
    """把一次「继续这条」走完：判前提 → 单飞 → `task.resume` → 结局（受理/拒绝都说清）。

    这是这条动作的**唯一实现**：接线层只提供三件它才知道的事实（身份、这一行出生的父回合、
    此刻还开着的回合）与客户端，翻译与判据都在这里——所以"失败不许显示成成功"这条规矩
    只有一处可违反。

    `parent_turn != live_turn` 时**不发请求**：续跑要占那个回合还开着的名额与预算池，回合
    结束之后服务端只会拒绝（`service.rs:2285-2291`），先拒绝省一次往返，也把原因说在行上。
    """
    key = str(task_id or "").strip()
    if not key:
        return ResumeOutcome(task_id="", note=NO_TASK_ID_TEXT)
    parent = str(parent_turn or "")
    live = str(live_turn or "")
    if identity is None or not live or parent != live:
        return ResumeOutcome(task_id=key, note=NO_LIVE_TURN_TEXT)
    if client is None:
        return ResumeOutcome(task_id=key, note=NO_ENGINE_TEXT)
    if not flight.claim(key):
        return ResumeOutcome(task_id=key, note=ALREADY_RESUMING_TEXT)
    try:
        receipt = client.resume_child(identity, key, prompt=prompt, turn_id=live)
    except Exception as error:  # noqa: BLE001 - 拒绝原因必须上屏，不许静默吞掉
        return outcome_from_error(key, error)
    finally:
        flight.release(key)
    return outcome_from_receipt(key, receipt)
