# -*- coding: utf-8 -*-
"""延迟历史通知队列：按连接、完整作用域与代次合并，边界与事实刷新分别保留。"""
from __future__ import annotations

FACT_MODES = frozenset({"forget", "purge", "fact_reread"})


class DeferredHistoryQueue:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def __bool__(self) -> bool:
        return bool(self.items)

    def clear(self) -> None:
        self.items.clear()

    def add(self, *, pager, client, params, generation: int, scope_key, kind: str) -> None:
        mode = str(params.get("mode") or "") if isinstance(params, dict) else ""
        existing = next((item for item in self.items
                         if item["pager"] is pager
                         and item["client"] is client
                         and item["scope_key"] == scope_key
                         and item["generation"] == generation
                         and item["kind"] == kind), None)
        if existing is None:
            self.items.append({
                "pager": pager,
                "client": client,
                "params": params,
                "generation": generation,
                "scope_key": scope_key,
                "kind": kind,
                "modes": {mode} if mode and kind != "disconnect" else set(),
                "through": (params.get("throughSequence")
                            if kind == "boundary" and isinstance(params, dict) else None),
            })
            return
        if kind == "disconnect":
            existing["params"] = params
            return
        if mode:
            existing["modes"].add(mode)
        existing["params"] = params
        if kind == "boundary" and isinstance(params, dict):
            through = params.get("throughSequence")
            if isinstance(through, int):
                current = existing.get("through")
                existing["through"] = (through if not isinstance(current, int)
                                       else max(current, through))

    def take(self) -> list[dict]:
        items, self.items = self.items, []
        return items


__all__ = ["DeferredHistoryQueue", "FACT_MODES"]
