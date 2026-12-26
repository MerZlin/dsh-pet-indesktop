"""Persist projection pressure in the scheduler state under the reporting owner.

两条路径共用**同一份**判定（2026-12-13，回执结算移出 GUI 线程）：

* GUI 线程：`ReceiptCapacity` 读写内存真值 `service._state`；
* 结算线程：下面那几个 `*_of(state, ...)` 纯函数，作用在**盘上的基础快照**上。

写盘只有一个口（`SchedulerStore.save_state`，锁内替换），所以"谁先谁后"由那把锁决定；
这里只负责"FULL 应该是什么形态"这一条规则，避免内存侧与结算侧各写一份算术。
"""
from __future__ import annotations

import logging

from ..harness_client.instance_facts import same_path

FULL = "receipt_projection_full"
_OWNER_FIELDS = ("store_id", "profile_id", "backend_id", "product_id", "workspace_id")
log = logging.getLogger(__name__)


def same_owner(left, right):
    return (left["profile_id"] == right["profile_id"] and left["backend_id"] == right["backend_id"]
            and same_path(left["store_id"], right["store_id"]))


def _valid_owner(owner):
    return isinstance(owner, dict) and all(isinstance(owner.get(key), str) and owner[key] for key in _OWNER_FIELDS)


def clean_full(value):
    if value is True:  # Legacy data has no recorded owner.
        return True
    if value is None or value is False:
        return None
    owners = value.get("owners") if isinstance(value, dict) else None
    if not isinstance(owners, list) or not all(_valid_owner(owner) for owner in owners):
        return {"owners": [], "unattributed": True}
    unknown = value.get("unattributed") is True
    return {"owners": owners, "unattributed": unknown} if owners or unknown else None


# ---------------------------------------------------------------- 纯规则（两侧共用）

def owners_of(state) -> list:
    value = state.get(FULL) if isinstance(state, dict) else None
    return list(value["owners"]) if isinstance(value, dict) else []


def unattributed_of(state) -> bool:
    value = state.get(FULL) if isinstance(state, dict) else None
    return value is True or (isinstance(value, dict) and value["unattributed"])


def legacy_of(state) -> bool:
    """`True` = 迁移之前那种"没有归属人的满标记"（带着证据，不许被普通记录覆盖掉）。"""
    return isinstance(state, dict) and state.get(FULL) is True


def merge_reported(state, reported) -> list:
    """把引擎回报的归属并进 `owners`（同一归属只留一份）。"""
    owners = owners_of(state)
    for owner in reported:
        if not any(same_owner(owner, old) for old in owners):
            owners.append(owner)
    return owners


def available_only(state, available) -> list:
    """去掉已证明恢复容量的归属之后剩下的那些。"""
    return [owner for owner in owners_of(state) if not any(same_owner(owner, ready) for ready in available)]


def with_full(state, owners, unattributed) -> dict:
    """`state` 的副本，FULL 换成给定形态（空则删除该键）。不动入参。"""
    candidate = dict(state)
    if owners or unattributed:
        candidate[FULL] = {"owners": list(owners), "unattributed": bool(unattributed)}
    else:
        candidate.pop(FULL, None)
    return candidate


def legacy_capacity(state, tasks):
    """只用盘上待投项归属旧标记，内存里可能还有写盘失败的项。"""
    by_id = {task.get("task_id"): task for task in tasks}
    pending = [(by_id.get(row["receipt"]["taskId"]), row)
               for row in state.get("receipt_outbox", {}).values()]
    pending.extend((task, row) for task in tasks for row in task.get("receipt_outbox", ()))
    owners = []
    for task, row in pending:
        owner = task.get("host_owner") if task else None
        if (not _valid_owner(owner) or not isinstance(row, dict) or not task.get("host_receipt_token")
                or row.get("receiptToken") != task["host_receipt_token"]
                or (owners and not same_owner(owners[0], owner))):
            owners = []
            break
        if not owners:
            owners.append(owner)
    if not owners:
        log.warning("旧定时回执满状态无法从持久待投项唯一归属")
    return owners, not owners


class ReceiptCapacity:
    def __init__(self, service):
        self.service = service

    def owners(self):
        return owners_of(self.service._state)

    def unattributed(self):
        return unattributed_of(self.service._state)

    def blocked(self, owner):
        return any(same_owner(owner, blocked) for blocked in self.owners())

    def apply_full(self, owners, unattributed) -> None:
        """把一次**已经落盘**（或刻意保留在内存里）的 FULL 形态写回内存真值。

        结算线程只负责写盘，内存只在这里变——所以"盘上是什么"与"内存说是什么"之间
        没有第二个出口。
        """
        state = self.service._state
        if owners or unattributed:
            state[FULL] = {"owners": list(owners), "unattributed": bool(unattributed)}
        else:
            state.pop(FULL, None)
