# -*- coding: utf-8 -*-
"""受控执行 v2：对话时间线里的执行卡片（SPEC §2.7.3 / §4.3-7）。

三件事分三层，前两层**不 import Qt**（模型要能在没有窗口的环境里被断言）：

1. `summary_line()`：摘要行的唯一文案口径——`status` / `code` / `exit_code` /
   `out_bytes` / `err_bytes` / `truncated` / 用时（§2.7.3「默认视图只显示摘要行」）。
2. `body_text()`：展开视图的正文——先 `redact`（已知形态的凭据换成
   `[redacted:<n>]`），再把控制字符换成可见转义，最后截到 4 KiB。**默认视图不渲染
   正文**（不是「渲染了再藏起来」：藏起来的 `QPlainTextEdit` 文档照样能被
   `findChildren` 读到，验收要断言「默认视图找不到凭据串」）。
3. `ExecCardDeck`：节流与有界队列。规则逐字对 spec：**每 100ms 最多渲染一次**，
   多次更新合并为一条快照，队列**最多保留最后 1 条**（覆盖式）。

Qt 层（`ExecTaskCard`）只是把上面三样接上：一行摘要 + 一个「查看输出」开关 +
折叠的只读纯文本正文。卡片挂在助手气泡里（对话时间线），每个请求一张。
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from .agent_exec_tool import CardSnapshot

__all__ = [
    "CARD_BODY_LIMIT",
    "CARD_INTERVAL_S",
    "ExecCardBus",
    "ExecCardDeck",
    "ExecTaskCard",
    "body_text",
    "format_bytes",
    "redact_for_display",
    "summary_line",
]

#: 展开正文的显示上限（§2.7.3：脱敏后 4 KiB）。
CARD_BODY_LIMIT = 4 * 1024
#: 更新节流：每 100ms 最多渲染一次（§2.7.3）。
CARD_INTERVAL_S = 0.1

_STATUS_TEXT = {
    "pending_confirm": "等待确认",
    "starting": "启动中",
    "running": "执行中",
    "cleaning": "收尾中",
    "completed": "已完成",
    "non_zero_exit": "退出码非零",
    "denied": "被拒绝",
    "failed_to_start": "没能启动",
    "cancelled": "已取消",
    "timeout": "超时",
    "output_limit": "输出到限",
    "cleanup_failed": "清理失败",
    "result_unknown": "结果未知",
}


def _status_label(status: str) -> str:
    return _STATUS_TEXT.get(str(status or ""), str(status or "未知状态"))


def format_bytes(count: int) -> str:
    size = int(count or 0)
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def summary_line(snapshot: CardSnapshot) -> str:
    """摘要行：状态 / 原因码 / 退出码 / 两流字节数 / 截断标记 / 用时。"""
    parts = [f"🖥️ {snapshot.recipe_id or '执行'}"]
    label = _status_label(snapshot.status)
    if snapshot.code:
        label += f"（{snapshot.code}）"
    parts.append(label)
    if snapshot.exit_code is not None:
        parts.append(f"退出码 {snapshot.exit_code}")
    if snapshot.out_bytes or snapshot.err_bytes:
        parts.append(f"stdout {format_bytes(snapshot.out_bytes)} / stderr {format_bytes(snapshot.err_bytes)}")
    if snapshot.truncated:
        parts.append("已达输出上限")
    if snapshot.duration_ms:
        parts.append(f"用时 {snapshot.duration_ms / 1000:.1f}s")
    return " · ".join(parts)


def _escape_controls(text: str) -> str:
    out: list[str] = []
    for char in text:
        code = ord(char)
        if char in ("\n", "\t"):
            out.append(char)
        elif code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            out.append(f"\\x{code:02x}")
        else:
            out.append(char)
    return "".join(out)


#: §2.7.3 的脱敏范围（**只覆盖已知形态**，不是秘密识别器）。
_REDACT_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"://[^/\s:]+:[^/\s]+@"),
    re.compile(r"[A-Za-z0-9+/_-]{32,}={0,2}"),
)


def redact_for_display(text: str) -> str:
    """把已知形态的凭据换成 `[redacted:<长度>]`（§2.7.3 的卡片口径）。"""
    result = str(text or "")
    for pattern in _REDACT_PATTERNS:
        result = pattern.sub(lambda match: f"[redacted:{len(match.group(0))}]", result)
    return result


def body_text(snapshot: CardSnapshot, *, limit: int = CARD_BODY_LIMIT) -> str:
    """展开视图正文：脱敏 → 控制字符转义 → 截到 4 KiB（**只在展开时调用**）。"""
    raw = str(snapshot.body or "")
    if not raw:
        return "（没有输出）"
    redacted = redact_for_display(raw)
    escaped = _escape_controls(redacted)
    if len(escaped) <= limit:
        return escaped
    return escaped[:limit] + f"\n…（只显示前 {limit} 个字符）"


@dataclass
class _Card:
    key: str
    model: "ExecCardModel"


class ExecCardModel:
    """单张卡片的节流器：有界队列（最多 1 条）+ 100ms 节流。"""

    def __init__(self, *, interval_s: float = CARD_INTERVAL_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.interval_s = float(interval_s)
        self._clock = clock
        self._last_render: float | None = None
        self._queued: CardSnapshot | None = None
        self.latest: CardSnapshot | None = None
        self.rendered: int = 0

    def push(self, snapshot: CardSnapshot) -> CardSnapshot | None:
        """返回「现在就该渲染的快照」；被节流的更新只留最后一条。"""
        self.latest = snapshot
        now = self._clock()
        if self._last_render is None or now - self._last_render >= self.interval_s:
            self._last_render = now
            self._queued = None
            self.rendered += 1
            return snapshot
        self._queued = snapshot
        return None

    def drain(self) -> CardSnapshot | None:
        """定时器回调：节流窗过去了就把那条待渲染的快照放出来。"""
        if self._queued is None:
            return None
        now = self._clock()
        if self._last_render is not None and now - self._last_render < self.interval_s:
            return None
        snapshot = self._queued
        self._queued = None
        self._last_render = now
        self.rendered += 1
        return snapshot


class ExecCardDeck:
    """一次对话里所有执行卡片的调度（纯逻辑，无 Qt）。

    「已提交」快照没有 `request_id`（协调器还没建请求），终态快照有。因此这里做一次
    归属合并：同一配方最近的一张未绑定卡片，被第一条带 `request_id` 的快照认领，
    整段执行因此只用一张卡片（不是先来一张空卡片再多一张）。
    """

    def __init__(self, *, interval_s: float = CARD_INTERVAL_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.interval_s = float(interval_s)
        self._clock = clock
        self._cards: "OrderedDict[str, ExecCardModel]" = OrderedDict()
        self._unbound: list[str] = []
        self._seq = 0

    def model_for(self, key: str) -> ExecCardModel | None:
        return self._cards.get(key)

    def apply(self, snapshot: CardSnapshot) -> tuple[str, CardSnapshot] | None:
        """登记一条快照；返回「该渲染的 (卡片 key, 快照)」。"""
        key = self._key_for(snapshot)
        model = self._cards.get(key)
        if model is None:
            model = ExecCardModel(interval_s=self.interval_s, clock=self._clock)
            self._cards[key] = model
        ready = model.push(snapshot)
        return None if ready is None else (key, ready)

    def drain(self) -> tuple[str, CardSnapshot] | None:
        for key, model in self._cards.items():
            ready = model.drain()
            if ready is not None:
                return (key, ready)
        return None

    def keys(self) -> tuple[str, ...]:
        return tuple(self._cards)

    # ---- 归属 ------------------------------------------------------------

    def _key_for(self, snapshot: CardSnapshot) -> str:
        if snapshot.request_id:
            for key in list(self._unbound):
                model = self._cards.get(key)
                if model is not None and model.latest is not None and model.latest.recipe_id == snapshot.recipe_id:
                    self._unbound.remove(key)
                    bound = f"req:{snapshot.request_id}"
                    self._cards[bound] = model
                    self._cards.pop(key, None)
                    return bound
            return f"req:{snapshot.request_id}"
        self._seq += 1
        key = f"pending:{self._seq}"
        self._unbound.append(key)
        return key


# --------------------------------------------------------------------------
# Qt 层
# --------------------------------------------------------------------------


class ExecCardBus:
    """执行快照的进程级发布点（工具体在聊天 worker 线程里发布，界面在 GUI 线程收）。

    延迟 import Qt：`pet/chat/agent_exec_tool.py` 只依赖它的**回调签名**，不依赖 Qt。
    """

    _instance: "ExecCardBus | None" = None

    def __new__(cls):  # 单例：一个进程一条总线
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._qobject = None
        return cls._instance

    def _ensure(self):
        if self._qobject is None:
            from PySide6.QtCore import QObject, Signal

            class _Bus(QObject):
                snapshot_received = Signal(object)

            self._qobject = _Bus()
        return self._qobject

    @property
    def signal(self):
        return self._ensure().snapshot_received

    def publish(self, snapshot: CardSnapshot) -> None:
        """任意线程可调；订阅方在 GUI 线程（Qt 自动走 queued 连接）。"""
        try:
            self.signal.emit(snapshot)
        except Exception:  # noqa: BLE001 - 界面快照失败绝不影响执行
            return


def card_bus() -> ExecCardBus:
    return ExecCardBus()


class ExecTaskCard:
    """执行卡片（延迟构造 QWidget，避免在无 Qt 环境 import 就炸）。"""

    def __init__(self, parent=None) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import (
            QFrame,
            QHBoxLayout,
            QLabel,
            QPlainTextEdit,
            QPushButton,
            QVBoxLayout,
        )

        self.widget = QFrame(parent)
        self.widget.setObjectName("execTaskCard")
        layout = QVBoxLayout(self.widget)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        self.summary = QLabel(self.widget)
        self.summary.setObjectName("execTaskSummary")
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(False)
        # 摘要行按字符硬截断：再长的配方名/原因码也不会把右侧按钮挤出可视区（§1.7）。
        self._summary_budget = 72
        header.addWidget(self.summary, 1)
        self.toggle = QPushButton("查看输出", self.widget)
        self.toggle.setObjectName("execTaskToggle")
        self.toggle.setCheckable(True)
        self.toggle.setAutoDefault(False)
        self.toggle.toggled.connect(self._on_toggled)
        header.addWidget(self.toggle, 0)
        layout.addLayout(header)

        self.body = QPlainTextEdit(self.widget)
        self.body.setObjectName("execTaskBody")
        self.body.setReadOnly(True)
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.body.setMaximumHeight(220)
        self.body.hide()
        layout.addWidget(self.body)

        self._snapshot: CardSnapshot | None = None
        self._expanded = False

    # ---- 对外 ------------------------------------------------------------

    def apply(self, snapshot: CardSnapshot) -> None:
        self._snapshot = snapshot
        text = summary_line(snapshot)
        self.summary.setText(text[: self._summary_budget] + ("…" if len(text) > self._summary_budget else ""))
        if self._expanded:
            # 展开状态才写正文（默认视图连文档里都不该有正文）。
            self.body.setPlainText(body_text(snapshot))

    def _on_toggled(self, checked: bool) -> None:
        self._expanded = bool(checked)
        self.toggle.setText("收起输出" if checked else "查看输出")
        if checked and self._snapshot is not None:
            self.body.setPlainText(body_text(self._snapshot))
            self.body.show()
        else:
            self.body.clear()
            self.body.hide()
