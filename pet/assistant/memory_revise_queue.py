# -*- coding: utf-8 -*-
"""记忆页行内修改的排队票据与可恢复草稿（N-P1-06 / N-P2-03）。

## 排队票据

写忙期间提交的行内修改不能只记 `(entryId, text)`：等当前写入收口并回读后，页面上的
行版本可能已经被本队列的同当前继推进，也可能被外部写者推进。每条排队项因此捕获：

* `scope` / `scope_id` 与 `entry_id`：这条修改属于哪一行、哪个作用域；
* `base_revision`：提交时看到的那一版（CAS 基线）；
* `predecessor`：同一行前一笔尚未结算的票据（没有就是 `None`）；
* `identity`：入队时的页面身份（回合/工作区身份换人后不再自动提交）。

只有同一行前驱票据在**本队列**里真的 committed（且拿到了服务端新版本）才会把后继项的
基线推进到那个新版本；外部写者把行升版、前驱冲突/失败、作用域或身份变化时，该项保留
草稿并停下，不拿回读后的新版本替用户覆盖别人的修改。

## 可恢复草稿

关窗会把页面控件销毁，已经提示「稍后按顺序保存」的排队正文不能只活在内存里。这里用
一个小型原子替换 JSON 保存当前页面上尚未被服务端接受的草稿（`<config.dir>/memory/
revise-drafts.json`），重开时由页面明确恢复为草稿并给出可见说明；不新建第二种写 RPC，
也不要求 GUI 等待后台线程。读取/写盘失败只记日志，不阻断页面。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

log = logging.getLogger(__name__)

DRAFT_VERSION = 1
DRAFTS_RELATIVE_PATH = Path("memory") / "revise-drafts.json"

#: 排队项停下的原因（页面据此给一句可见说明）。
STOP_IDENTITY = "identity"
STOP_MISSING = "missing"
STOP_SCOPE = "scope"
STOP_PREDECESSOR = "predecessor"
STOP_UNKNOWN_REVISION = "unknown_revision"
STOP_REVISION = "revision"


@dataclass
class QueuedRevise:
    """一条排队 / 正在提交的行内修改票据。"""

    ticket: int
    entry_id: str
    text: str
    scope: str
    scope_id: str
    base_revision: int
    identity: tuple
    predecessor: int | None = None


class ReviseQueue:
    """同一页面内行内修改的单飞队列（一条 active + 若干等待项）。"""

    def __init__(self) -> None:
        self._next_ticket = 0
        self._active: QueuedRevise | None = None
        self._waiting: list[QueuedRevise] = []
        #: 已 committed 的前驱票据 → 服务端回执的新版本（0 = 没有可安全推进的版本）。
        self._committed: dict[int, int] = {}

    @property
    def active(self) -> QueuedRevise | None:
        return self._active

    @property
    def waiting(self) -> tuple[QueuedRevise, ...]:
        return tuple(self._waiting)

    def __len__(self) -> int:
        return len(self._waiting)

    def entry_ids(self) -> set[str]:
        """还在排队、尚未提交的 entry id（回执合并草稿时用来保护它们）。"""
        return {item.entry_id for item in self._waiting}

    def enqueue(self, *, entry_id: str, text: str, scope: str, scope_id: str,
                base_revision: int, identity: tuple) -> QueuedRevise:
        predecessor = None
        pending = ([self._active] if self._active is not None else []) + self._waiting
        for item in pending:
            if item.entry_id == entry_id:
                predecessor = item.ticket
        self._next_ticket += 1
        item = QueuedRevise(
            ticket=self._next_ticket,
            entry_id=str(entry_id),
            text=str(text),
            scope=str(scope or ""),
            scope_id=str(scope_id or ""),
            base_revision=int(base_revision or 0),
            identity=tuple(identity or ()),
            predecessor=predecessor,
        )
        self._waiting.append(item)
        return item

    def peek(self) -> QueuedRevise | None:
        return self._waiting[0] if self._waiting else None

    def pop_next(self) -> QueuedRevise:
        """把等待队首升为 active（调用方随后发起一次写）。"""
        if self._active is not None:
            raise RuntimeError("上一条行内修改还没有结算")
        self._active = self._waiting.pop(0)
        return self._active

    def committed_revision(self, ticket: int | None) -> int | None:
        """前驱票据的提交状态：`None` = 未 committed/已失败；`0` = 已提交但回执缺版本。"""
        if ticket is None:
            return None
        return self._committed.get(int(ticket))

    def finish_active(self, *, committed: bool, revision: int = 0):
        """结算 active 票据；返回 `(active, stopped_same_row_items)`。

        前驱 committed 且有服务端新版本时，把直接后继项的 CAS 基线推进到那个新版本；
        前驱失败时同一行的所有等待项都移出队列（草稿仍留在页面上），不再自动重放。
        """
        active = self._active
        self._active = None
        if active is None:
            return None, []
        if committed:
            committed_revision = int(revision or 0)
            #: 0 与"未结算"严格区分：回执缺版本仍是 committed，不能误报成前驱失败。
            self._committed[active.ticket] = committed_revision
            if committed_revision > 0:
                for item in self._waiting:
                    if item.predecessor == active.ticket:
                        item.base_revision = committed_revision
            return active, []
        stopped = [item for item in self._waiting if item.entry_id == active.entry_id]
        self._waiting = [item for item in self._waiting if item.entry_id != active.entry_id]
        return active, stopped

    def drop_row(self, entry_id: str) -> list[QueuedRevise]:
        """停止某一行的全部等待项（草稿留在页面上，不再自动提交）。"""
        stopped = [item for item in self._waiting if item.entry_id == entry_id]
        self._waiting = [item for item in self._waiting if item.entry_id != entry_id]
        return stopped


@dataclass(frozen=True)
class PersistedDraft:
    """磁盘上一条可恢复草稿（带捕获时的作用域身份）。"""

    entry_id: str
    text: str
    scope: str
    scope_id: str


class ReviseDraftStore:
    """`<config.dir>/memory/revise-drafts.json` 的原子读写（纯逻辑，无 Qt）。"""

    def __init__(self, path: Path | str | None) -> None:
        self.path = Path(path) if path else None
        self._last_payload = ""

    def load(self) -> dict[str, PersistedDraft]:
        path = self.path
        if path is None or not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as error:  # noqa: BLE001 - 坏文件不阻断页面
            log.warning("记忆页可恢复草稿读取失败（%s）：%s", path, error)
            return {}
        if not isinstance(data, dict) or int(data.get("version") or 0) != DRAFT_VERSION:
            log.warning("记忆页可恢复草稿版本不可读：%s", path)
            return {}
        raw = data.get("drafts")
        if not isinstance(raw, dict):
            return {}
        drafts: dict[str, PersistedDraft] = {}
        for entry_id, record in raw.items():
            if not isinstance(record, dict):
                continue
            text = str(record.get("text") or "")
            if not str(entry_id or "") or not text:
                continue
            drafts[str(entry_id)] = PersistedDraft(
                entry_id=str(entry_id),
                text=text,
                scope=str(record.get("scope") or ""),
                scope_id=str(record.get("scopeId") or ""),
            )
        return drafts

    def save(self, drafts: Mapping[str, PersistedDraft]) -> None:
        path = self.path
        if path is None:
            return
        payload = json.dumps({
            "version": DRAFT_VERSION,
            "drafts": {
                entry_id: {
                    "text": record.text,
                    "scope": record.scope,
                    "scopeId": record.scope_id,
                }
                for entry_id, record in sorted(drafts.items())
            },
        }, ensure_ascii=False, sort_keys=True)
        if payload == self._last_payload:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(
                f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
            self._last_payload = payload
        except OSError as error:  # noqa: BLE001 - 草稿写盘失败可见但不阻断页面
            log.warning("记忆页可恢复草稿写盘失败（%s）：%s", path, error)


def draft_store_path(config, store_root: str = "") -> Path | None:
    """持久草稿落点：`<config.dir>/memory/revise-drafts.json`（没有目录就不落盘）。"""
    base = getattr(config, "dir", "") if config is not None else ""
    if not base:
        base = str(store_root or "")
    if not base:
        return None
    return Path(base) / DRAFTS_RELATIVE_PATH
