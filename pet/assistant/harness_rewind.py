# -*- coding: utf-8 -*-
"""默认引擎上的**回合快照**：把 harness 的写面接回 `/undo`（H0-W76 缺陷 2）。

**要解决的问题**（`H0-W75-G5-LEGACY-14` §3.2 的真机观测）：harness 真的写出了
`stub-note.txt`，`/undo` 却永远回「还没有可以撤回的一轮」。两条原因叠在一起：

1. 旧引擎里"改前副本"是**产品自己的工具注册表**在每次调用前后拍的
   （`pet.chat.rewind_scope` → `turn_rewind.TurnRewind.capture/settle`）。默认引擎的
   工具跑在 Rust 进程里，这条路一次都不走 ⇒ `rewind/<session>/<turn>/` 从来没被建过，
   即使 id 合法也"这一轮没有改动过文件"；
2. 默认引擎的回合**不写产品消息**（用户那句只上气泡），所以面板取"最近一轮"取到的是
   空串 ⇒ 连快照落点都装配不出来，报的还是上一句「还没有可以撤回的一轮」。

这一层只做一件事：从 harness **已经发出来的**工具行（`tool_call` 意图）里认出"要动盘
的那几次"，在产品侧拍一份改前副本。判据全部来自事件，不猜模型意图：

* 只认 `effectClass ∈ {write, delete}`（读、网络、桌面一律不拍——`/undo` 不该为一次
  `fs.read` 建目录）；
* 只认**有规范化文件目标**的那些（`exec.run` 没有目标路径：它写了什么是子进程决定的，
  本批**不**假装能撤，见报告"边界"）；
* 同一次操作只拍一次（`operation_id` 去重，同一行的后续推进不会覆盖"改前"）；
* 拍不到就说拍不到：`TurnRewind.capture` 的报告里有 code，界面照它说，不静默。

为什么是"意图"那一刻而不是"结果"之后：改前副本必须在**副作用发生之前**取得。harness
在执行前先落 `tool_call` 意图（授权之前就落盘并发布），所以只要这一次调用需要审批，
拿到事件的时间窗就是整个等待期；yolo/免审批时窗口很窄——那时若副本已经是改后内容，
`turn_rewind` 的恢复判据（改后摘要比对）会拒绝覆盖，结果如实是"没撤回"，不会假装撤回
成功。

成本：一次 `capture` = 一次有界文件拷贝（上限见 `turn_rewind.MAX_FILE_BYTES` /
`MAX_TURN_BYTES`），只在**写类调用**上发生；读类工具一行都不做。快照根在
`<config>/sessions/assistant/rewind/<session>/<turn>/`，与旧引擎同一套保留策略
（条数/总字节上限、淘汰墓碑），不新增第二种存储。
"""

from __future__ import annotations

import logging

from ..harness_client.errors import HarnessRpcError, RpcCode
from . import off_gui
from . import turn_rewind
from .namespace import ASSISTANT_NAMESPACE

log = logging.getLogger(__name__)

#: harness 的 `EffectClass`（`crates/pet-kernel/src/event.rs`，`snake_case`）里"动了盘"
#: 的那两档。`execute` 不在里面：它有没有写盘由子进程决定，本批不撤（见模块文档）。
MUTATING_EFFECTS = ("write", "delete")


class HarnessRewind:
    """一个 harness 回合的改前副本边界（薄封装：真实现全在 `turn_rewind`）。

    `session_id` 用**产品会话 id**（`ChatSession.session_id`），`turn_id` 用面板记账用的
    那一轮 id（`harness_lane` 派发时生成的 uuid）——`/undo` 问的正是后者，两边必须是
    同一个字符串，否则会撤到另一轮上。
    """

    def __init__(self, config, session_id, turn_id, *,
                 character_id: str = ASSISTANT_NAMESPACE):
        self.session_id = str(session_id or "")
        self.turn_id = str(turn_id or "")
        # 空串按助手命名空间处理：装配点拿到的 `session.character_id` 可能是空
        # （没有会话对象时），而"没有命名空间"不等于"不是助手"。
        self.character_id = str(character_id or ASSISTANT_NAMESPACE)
        self._seen: set[str] = set()
        self._sink = None
        if not (self.session_id and self.turn_id):
            return
        try:
            sink = turn_rewind.TurnRewind(
                config, self.session_id, self.turn_id, character_id=self.character_id)
        except Exception:  # noqa: BLE001 - 旁路能力：装配失败只意味着这一轮撤不回来
            log.warning("Harness 回合快照装配失败（这一轮不可回退）", exc_info=True)
            return
        if sink.enabled:
            self._sink = sink

    @property
    def enabled(self) -> bool:
        """这一轮有没有快照落点（没有就一个字节都不写，也不谎称可撤）。"""
        return self._sink is not None

    def note_rows(self, rows) -> int:
        """从工具行里认出"要动盘的"，给它们拍改前副本。返回拍了几条。

        同一行会随 `start → result` 被反复喂进来（面板原地推进同一张卡），所以按
        `operation_id` 去重：先到的那一份就是"改前"。
        """
        sink = self._sink
        if sink is None:
            return 0
        wanted: list[str] = []
        for row in rows or ():
            operation = str(_get(row, "operation_id", "") or "")
            if not operation or operation in self._seen:
                continue
            effect = str(_get(row, "effect_class", "") or "")
            if effect not in MUTATING_EFFECTS:
                continue
            target = str(_get(row, "target", "") or "").strip()
            if not target:
                # `exec.run` 这类没有规范化目标：撤不了就说撤不了，不猜它写了哪。
                continue
            self._seen.add(operation)
            wanted.append(target)
        if not wanted:
            return 0
        report = sink.capture(wanted)
        if not getattr(report, "ok", False) and getattr(report, "code", ""):
            log.info("Harness 回合快照没有全部拍成：%s（%s）",
                     report.code, getattr(report, "reason", ""))
        return len(wanted)

    def close(self) -> None:
        """回合收口：把每条条目的"改后状态"补齐并定稿（幂等，永不抛）。"""
        sink = self._sink
        if sink is None:
            return
        try:
            sink.close()
        except Exception:  # noqa: BLE001 - 收口失败只让这一轮不可回退
            log.warning("Harness 回合快照收口失败", exc_info=True)


def _get(row, key, default=None):
    """读一行的一个字段（`ToolRow` 是数据类；测试也可以给同形状的 dict）。"""
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


# `rewind.read` 的六态，各自一句人话。
#
# 为什么必须分开说：`no_effect`（账本证明什么都没发布）与 `uncertain`（写越过了屏障、
# 却没留下可信凭据）是用户会做**不同决定**的两件事——前者不用撤回，后者必须自己去看
# 文件。把两者说成同一句"这一轮没有可撤回的改动"，就是把后者讲成"文件没动"，而这个
# 项目已经因为"以为没动其实动了"付过一次代价。
_AVAILABILITY_REASONS = {
    "no_effect": "这次写入没有改动目标文件，不用撤回",
    "uncertain": "写入中断，文件可能已经改动；无法安全撤回",
    "expired": "撤回副本已过保留期，无法撤回",
    "no_record": "这一轮没有撤回记录",
    "in_progress": "这一轮还没结束，暂时不能撤回",
    "ready": "",
}


def availability_reason(availability: str) -> str:
    """一个 `rewind.read` 判决对应的界面句子；`ready` 与未知值都返回空串。

    未知值返回空串是刻意的：编一句"无法撤回"会把"这一版不认识这个判决"讲成"这件事
    不能做"，而那正是本仓反复收紧的那类谎。
    """
    return _AVAILABILITY_REASONS.get(str(availability or ""), "")


class ExecutionRewind:
    """Adapt the Rust restore turn to the existing page's undo report."""

    def __init__(self, client, identity, turn_id, show_approvals):
        self.client = client
        self.identity = identity
        self.turn_id = turn_id
        self.show_approvals = show_approvals
        self.pending = ()
        self.restore_id = ""
        self.cancel_requested = False

    def close(self):
        """Execution has already recorded the file versions."""

    def changes(self):
        from types import SimpleNamespace

        try:
            read = off_gui.run(
                lambda: self.client.read_rewind(self.identity, self.turn_id),
                name="assistant-rewind-read")
        except Exception:  # noqa: BLE001 - a failed read must not offer a restore
            return (SimpleNamespace(path="", restorable=False, reason="无法读取这一轮的撤回记录"),)
        availability = str(read.get("availability") or "")
        if availability and availability != "ready":
            # 账本的判决压过逐条猜测：`no_effect` 的 entries 里其实有内容（状态是
            # `not_applied`），把它们逐条摆出来会让人以为"这些文件可以撤回，只是核对不上"。
            return (SimpleNamespace(path="", restorable=False,
                                    reason=availability_reason(availability)),)
        return tuple(SimpleNamespace(path=entry["target"]["normalized"],
                                     restorable=entry.get("after") is not None,
                                     reason="没有可核对的改后版本") for entry in read["entries"])

    def approve(self, request_id, decision):
        request = next(item for item in self.pending if item.request_id == request_id)
        self.client.respond_approval(request, decision, identity=self.identity)

    def cancel(self):
        self.cancel_requested = True

    def restore(self):
        import time
        import uuid

        try:
            if self.cancel_requested:
                return turn_rewind.RestoreReport(reason="撤回已取消")
            read = self.client.read_rewind(self.identity, self.turn_id)
            availability = str(read.get("availability") or "")
            if availability and availability != "ready":
                # 判决不是 `ready` 就先说判决：`uncertain` 走到下面那句"没有可核对的
                # 改后版本"是对的（确实没有），但 `no_effect` 与 `expired` 需要各自的
                # 理由，否则用户分不清"不用撤"和"撤不了"。
                return turn_rewind.RestoreReport(reason=availability_reason(availability))
            entries = tuple(read["entries"])
            if not entries:
                return turn_rewind.RestoreReport(reason="这一轮没有可撤回的文件改动")
            if not any(item.get("after") is not None for item in entries):
                return turn_rewind.RestoreReport(reason="这一轮没有可核对的改后版本")
            self.client.attach(self.identity)
            accepted = self.client.restore_rewind(
                self.identity, self.turn_id, revision=read["revision"],
                mutation_id=f"mutation:{uuid.uuid4().hex}",
            )
            self.restore_id = accepted["turnId"]
            projection = self.client.projection(self.identity)
            deadline = time.monotonic() + 180
            sent_cancel = False
            while time.monotonic() < deadline:
                events = tuple(event for event in projection.events
                               if event.identity.turn_id == self.restore_id)
                terminal = next((event for event in events if event.category == "turn_terminal"), None)
                if terminal is not None:
                    return self._report(entries, events, terminal.payload.get("terminalState"))
                if self.cancel_requested and not sent_cancel:
                    self.client.cancel(self.identity, turn_id=self.restore_id)
                    sent_cancel = True
                pending = tuple(item for item in projection.pending_approvals()
                                if item.identity.turn_id == self.restore_id)
                if pending != self.pending:
                    self.pending = pending
                    self.show_approvals(self, pending)
                time.sleep(0.05)
            return turn_rewind.RestoreReport(reason="撤回未收到最终结果，请核对文件后再试")
        except Exception as error:  # noqa: BLE001 - the worker must always return a report to Qt
            # 分支被占是**状态**，不是连接故障：内核把占着它的回合名点出来了
            # （`runningTurnId`），上一个回合没能证明停干净时也直说（`quiescencePending`）。
            # 这里若照旧回「请检查助手连接和文件」，就是把用户送去查一个并不存在的故障
            # ——本文件别处反复禁止的那种谎。撤回最自然的使用时机（刚看完结果不满意）
            # 恰恰落在"回合已终态、收尾还没走完"的窗口里，所以这句必须说准。
            if isinstance(error, HarnessRpcError):
                data = error.data if isinstance(error.data, dict) else {}
                if error.rpc_code is RpcCode.PROTOCOL_VIOLATION and data.get("runningTurnId"):
                    return turn_rewind.RestoreReport(
                        code="in_progress",
                        reason=(
                            "上一个操作还没确认停稳，稍后再撤回"
                            if data.get("quiescencePending")
                            else _AVAILABILITY_REASONS["in_progress"]
                        ),
                    )
            log.warning("Harness 撤回未能核对结果", exc_info=True)
            return turn_rewind.RestoreReport(reason="无法核对撤回结果，请检查助手连接和文件")
        finally:
            self.pending = ()
            self.show_approvals(self, ())

    @staticmethod
    def _report(entries, events, terminal_state):
        calls = {event.payload.get("operationId"): event.payload.get("target", {}).get("normalizedTarget")
                 for event in events if event.category == "tool_call"}
        results = {calls.get(event.payload.get("operationId")): event.payload
                   for event in events if event.category == "tool_result"}
        rows = []
        for entry in entries:
            path = entry["target"]["normalized"]
            result = results.get(path, {})
            if result.get("outcome") == "succeeded" and result.get("summary") in ("restored", "already"):
                status = (turn_rewind.STATUS_RESTORED if result["summary"] == "restored"
                          else turn_rewind.STATUS_ALREADY)
                rows.append(turn_rewind.RestoreResult(path=path, status=status))
            else:
                reason = ("撤回已取消" if terminal_state == "cancelled" else
                          "没有可核对的改后版本" if entry.get("after") is None else
                          "文件已变动、操作被拒绝或未能确认")
                rows.append(turn_rewind.RestoreResult(path=path, status=turn_rewind.STATUS_REFUSED,
                                                      reason=reason))
        restored = sum(row.status == turn_rewind.STATUS_RESTORED for row in rows)
        already = sum(row.status == turn_rewind.STATUS_ALREADY for row in rows)
        refused = len(rows) - restored - already
        return turn_rewind.RestoreReport(
            ok=not refused, results=tuple(rows), restored=restored, already=already, refused=refused,
            reason=next((row.reason for row in rows if row.reason), ""),
        )


__all__ = ["ExecutionRewind", "HarnessRewind", "MUTATING_EFFECTS"]
