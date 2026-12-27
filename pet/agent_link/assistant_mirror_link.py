# -*- coding: utf-8 -*-
"""助手状态镜像的 Qt 半边：把内核的投递**排队到桌宠自己的线程**。

## 为什么需要一个 QObject

助手的回合并**不在** GUI 线程上跑（模型流、工具、worker 都在后台线程），而桌宠
的一切（`request_link_anim` → 行为控制器 → 素材绑定）必须在拥有它的线程上动。
两者之间只有一条既有且被这份代码库反复用过的桥：**排队信号**
（`AGENTS.md`：“Keep Qt objects on their owning thread and communicate across
threads with queued signals”）。

于是本类的形状是：

- ``publish(state)`` 在**调用线程**上只做纯判定（微秒级），再把
  ``(state, kind, name)`` 用 ``QueuedConnection`` 发出去——**立刻返回**，桌宠侧
  再慢也拖不住助手回合（用例：桌宠侧一次调用 300 ms，两次发布的总耗时 < 50 ms）；
- 真正的投递在**本对象所属线程**（生产环境 = GUI 线程）上执行：可见性检查、
  已解析好的动作名、``request_link_anim`` / ``request_link_idle``；
- 投递结果（送到 / 隐藏 / 接缝缺失 / 抛异常）回报给内核的计数器，**不影响**
  已经返回的那次发布调用。

## 静默降级（本类的全部错误处理策略）

桌宠不在、没有联动接缝、窗口隐藏、素材里没这个动作、桌宠侧抛异常——五种情况都
只落一个原因码（``stats()["reasons"]``），**不弹窗、不重试、不抛给助手**。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, Signal

from .assistant_mirror import (
    KIND_IDLE,
    AssistantMirrorPublisher,
    MirrorAction,
    deliver_to_sink,
    delivery_target,
    sink_has_link_seam,
)

log = logging.getLogger("dsh-pet-standalone")


class _LinkPort:
    """内核端口 → Qt 排队信号的适配器（本类只被 :class:`AssistantMirrorLink` 用）。"""

    def __init__(self, link: "AssistantMirrorLink") -> None:
        self._link = link

    def available(self) -> bool:
        # 纯属性判断（发布可能在工作线程上）：可见性留到投递时刻再问。
        return sink_has_link_seam(self._link.sink)

    def target(self, action: MirrorAction) -> tuple[str, str] | None:
        return delivery_target(self._link.sink, action)

    def deliver(self, kind: str, name: str) -> None:
        self._link._request_delivery(kind, name)  # noqa: SLF001 - 同文件内配对


class AssistantMirrorLink(QObject):
    """助手状态 → 桌宠动作的装配件（每个 AgentLinkManager 一份）。

    ``sink`` 是桌宠侧的呈现面：`PetWindow`、`OverlayShell` 或单进程多宠的
    `SharedAgentLinkManager`（它的 ``win`` 是 `MultiWindowProxy`，扇出到所有可见窗）。
    只要对象上有 ``request_link_anim`` 就算接上了；没有就是"通路未装配"，
    发布一律静默返回 False。
    """

    #: (kind, name)：kind 取 ``anim`` / ``idle``。队列投递，跨线程安全。
    _deliver_requested = Signal(str, str)

    def __init__(self, sink: Any = None, *, clock: Callable[[], float] = time.monotonic,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._sink = sink
        self._publisher = AssistantMirrorPublisher(_LinkPort(self), clock=clock)
        self._deliver_requested.connect(
            self._on_deliver_request, Qt.ConnectionType.QueuedConnection)

    # ---------------------------------------------------------------- 装配
    @property
    def sink(self) -> Any:
        return self._sink

    def set_sink(self, sink: Any) -> None:
        """换呈现面（桌宠重建 / 多宠集合变化）。换完不重置速率窗口。"""
        self._sink = sink

    # ---------------------------------------------------------------- 发布面
    def publish(self, state: Any) -> bool:
        """发布一个助手状态。任意线程可调；不等待桌宠，永不抛。"""
        return self._publisher.publish(state)

    def stats(self) -> dict[str, Any]:
        """计数快照（键集合固定）。"""
        return self._publisher.stats()

    def reset(self) -> None:
        self._publisher.reset()

    # ---------------------------------------------------------------- 投递面
    def _request_delivery(self, kind: str, name: str) -> None:
        """（任意线程）把一次投递排进自己的线程队列。"""
        if kind != KIND_IDLE:
            name = str(name or "")
        self._deliver_requested.emit(str(kind), name)

    def _on_deliver_request(self, kind: str, name: str) -> None:
        """（本对象所属线程）真正落到桌宠的既有接缝上。"""
        ok, reason = deliver_to_sink(self._sink, kind, name)
        self._publisher.note_delivery(ok, reason)
