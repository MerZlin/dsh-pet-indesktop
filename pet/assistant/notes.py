# -*- coding: utf-8 -*-
"""助手记忆的两条**手动**写入口（S6-7）：「记住：…」指令与「钉为记忆」。

两条纪律：

1. **只写助手自己的** `sessions[-inst]/assistant/memory.json`（`ChatMemory` 全复用：
   三锁、四层、凭据闸、去重、上限都在那边）——绝不把角色记忆读进来或搬过去；
2. **凭据拒写要说清楚**：`ChatMemory.add` 命中凭据闸返回 None，这里把
   `last_reject` 翻成人话（"含疑似凭据"而不是"文件被占用"），且不回显被拒正文。

`remember` 返回结构化的 :class:`RememberResult`（创建 / 已存在 / 拒绝 / 空参数），
气泡文案与命令状态行共用同一次判定，不按文案子串猜成功。

**后台自动提炼（`chat_memory_auto_extract`）本版不接**：助手回复里大量内容是工具
输出（文件内容、命令 stdout、网页正文），自动提炼会把"工具看到的东西"当事实写进
记忆，污染面比聊天大得多；而且提炼频率与静默语义都是按聊天轮次设计的。等 S7 有了
"哪些段落允许进记忆"的裁剪规则再接（PR 报告里登记为待办）。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..chat.memory import reject_notice

#: 记忆正文上限（与面板输入框同量级；`ChatMemory` 自己还会截断）。
MAX_PIN_CHARS = 2000

REMEMBER_CREATED = "created"
REMEMBER_EXISTING = "existing"
REMEMBER_REJECTED = "rejected"
REMEMBER_EMPTY = "empty"


@dataclass(frozen=True)
class RememberResult:
    """一次「记住」写入的结构化结果：气泡文案与命令状态行共用同一份判定。"""

    kind: str
    reply: str

    @property
    def created(self) -> bool:
        return self.kind == REMEMBER_CREATED

    @property
    def existing(self) -> bool:
        return self.kind == REMEMBER_EXISTING

    @property
    def state_text(self) -> str:
        if self.kind == REMEMBER_CREATED:
            return "已记下"
        if self.kind == REMEMBER_EXISTING:
            return "本来就记得"
        return "没记下"


def remember(memory, command: str) -> RememberResult:
    """写一条用户显式要求记住的内容，返回**给用户看的回执**（不抛）。"""
    text = str(command or "").strip()
    if not text:
        return RememberResult(
            REMEMBER_EMPTY,
            "要记点什么？在「记住：」后面写上内容，比如「记住：我的周报都放桌面」。")
    text = text[:MAX_PIN_CHARS]
    try:
        result = memory.add(text, source="manual")
    except Exception as exc:  # noqa: BLE001 - 记忆坏了不许影响对话
        return RememberResult(
            REMEMBER_REJECTED, f"这条没存下来（{type(exc).__name__}），稍后再试一次。")
    if result is None:
        return RememberResult(
            REMEMBER_REJECTED,
            reject_notice(
                memory.last_reject,
                fallback="这条我没存下来（记忆文件正被占用），稍后再试一次。"))
    _entry, created = result
    if created:
        return RememberResult(REMEMBER_CREATED, f"好，我记住了：{text}")
    return RememberResult(REMEMBER_EXISTING, f"这条我本来就记得：{text}")


def pin(memory, text: str) -> str:
    """把一段已有正文（通常是助手自己的回复）钉进记忆，返回回执。"""
    body = str(text or "").strip()
    if not body:
        return "这条没有内容，没钉。"
    body = body[:MAX_PIN_CHARS]
    try:
        result = memory.add(body, source="manual")
    except Exception as exc:  # noqa: BLE001
        return f"没钉上（{type(exc).__name__}）。"
    if result is None:
        return reject_notice(
            memory.last_reject,
            fallback="没钉上（记忆文件正被占用），稍后再试。")
    _entry, created = result
    return "已钉为记忆。" if created else "这条记忆里已经有了。"


__all__ = [
    "MAX_PIN_CHARS",
    "REMEMBER_CREATED",
    "REMEMBER_EMPTY",
    "REMEMBER_EXISTING",
    "REMEMBER_REJECTED",
    "RememberResult",
    "pin",
    "remember",
]
