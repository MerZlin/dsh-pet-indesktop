# -*- coding: utf-8 -*-
"""助手回合的抓屏装配（4.5.0 助手看屏）：只做工厂与生命周期，不复制抓屏逻辑。

抓屏本体（隐藏自家窗口 → 等一帧 → 抓屏 →（可选）裁剪 → 还原、GUI 线程 marshal、
worker 线程编码/OCR）的唯一归属地是 `pet/chat/screen_access.py::QtScreenAccess`。
助手缺的从来不是那份实现，而是"谁在一个回合里造它、谁把它交给工具面"——本模块
就是那一层，`turn.prepare_turn` 在助手回合调用 :func:`build_screen_access`。

三条纪律：

1. **只在 GUI 线程造**。抓屏器的 `_GuiInvoker` 靠线程亲和性把活投回 GUI 线程；
   在 worker 线程造出来等于埋一个跨线程亲和性错误。判不过就不造（返回 ``None``
   + 原因码），上层因此一个屏幕工具都不挂——这是可读降级，不是静默成功。
2. **一个回合一个实例**。不挂父对象、不建模块级表/缓存/单例：多个面板、多只宠物、
   同一进程里的先后回合互不共享一行可变状态。抓屏额度本身挂在各回合自己的
   `AgentRuntime.screen_budget` 上（`agent_screen` 的既有做法），这里不碰。
3. **生命期跟着回合**：适配器只被这一回合的运行环境持有；回合收口、运行环境被丢
   下时随之释放（没有父对象 ⇒ 没有"活在长命对象树里的孤儿"）。:meth:`close`
   给显式释放用，释放后的迟到调用一律可读拒绝。

不新增任何偏好键、不扩大读屏权限：本模块不读配置，是否挂 `screen_look` 仍由
`agent_screen.vision_ready`（vision 模块激活 + 视觉路由可用）判，`screen_ocr`
只要求抓屏通道存在。
"""

from __future__ import annotations

import logging

from ..chat.agent_screen import ScreenCaptureError
from ..chat.screen_access import QtScreenAccess

log = logging.getLogger(__name__)

__all__ = [
    "AssistantScreenAccess",
    "REASON_NOT_GUI_THREAD",
    "REASON_NO_GUI_APPLICATION",
    "REASON_NO_QAPPLICATION",
    "RELEASED_MESSAGE",
    "build_screen_access",
    "gui_unavailable_reason",
    "release",
]

#: 没有 QApplication（非 GUI 进程）：没有事件循环可回，抓屏无从谈起。
REASON_NO_QAPPLICATION = "no_qapplication"
#: 进程里只有 QCoreApplication 这类没有屏幕的应用对象（例如设置子进程）。
REASON_NO_GUI_APPLICATION = "no_gui_application"
#: 不在 GUI 线程：不许在 worker 线程创建 Qt 对象。
REASON_NOT_GUI_THREAD = "not_gui_thread"
#: 回合收口后仍有人调用：明确说"这一回合已经结束"，不假装抓到了。
RELEASED_MESSAGE = "这一回合已经结束，屏幕感知已释放"

#: 上面三个原因码之外的"默认值"哨兵：调用方不传 `app` 时才去问进程。
_MISSING = object()


def gui_unavailable_reason(app=_MISSING) -> str:
    """现在这个进程/线程能不能建抓屏适配器；能则返回空串，不能则返回原因码。

    ``app`` 只为测试与显式传值而存在：不传时取 `QCoreApplication.instance()`，
    传 ``None`` 表示"确定没有应用对象"，传别的对象按"没有屏幕的应用对象"处理。
    """
    from PySide6.QtCore import QCoreApplication, QThread
    from PySide6.QtGui import QGuiApplication

    if app is _MISSING:
        app = QCoreApplication.instance()
    if app is None:
        return REASON_NO_QAPPLICATION
    if not isinstance(app, QGuiApplication):
        return REASON_NO_GUI_APPLICATION
    if QThread.currentThread() != app.thread():
        return REASON_NOT_GUI_THREAD
    return ""


class AssistantScreenAccess(QtScreenAccess):
    """助手回合的抓屏适配器：一个回合一个实例，回合结束即释放。

    继承而不是复制：抓屏/裁剪/编码/OCR 全部沿用 `QtScreenAccess`，这里只加两件
    事——**释放语义**（``close()`` 之后的调用可读拒绝）与**不挂父对象**（父对象会
    把这个跳板挂进长命对象树，于是每回合一个、越攒越多）。
    """

    def __init__(self, *, hider_factory=None, grabber=None, screen_getter=None, settler=None):
        super().__init__(
            None,
            hider_factory=hider_factory,
            grabber=grabber,
            screen_getter=screen_getter,
            settler=settler,
        )
        self._released = False

    @property
    def closed(self) -> bool:
        """本回合的适配器是不是已经释放（释放后不再碰屏幕）。"""
        return self._released

    def close(self) -> None:
        """释放：清掉注入面（不再握窗口/屏幕/抓帧回调），并让后续调用可读拒绝。

        幂等。刻意**不**在这里删除那个 QObject 跳板：删除是运行环境被丢下时
        随 Python 引用计数发生的（没有父对象），而"现在就把 C++ 对象删掉"会和
        可能在飞的阻塞调用撞车——那是把一次可读失败换成一次崩溃。
        """
        if self._released:
            return
        self._released = True
        self._hider_factory = None
        self._grabber = None
        self._screen_getter = None
        self._settler = None

    def marshal(self, fn):
        if self._released:
            raise ScreenCaptureError(RELEASED_MESSAGE)
        return super().marshal(fn)

    def capture(self, region):
        if self._released:
            raise ScreenCaptureError(RELEASED_MESSAGE)
        return super().capture(region)


def build_screen_access(*, app=_MISSING, hider_factory=None, grabber=None,
                        screen_getter=None, settler=None):
    """给一个助手回合造抓屏适配器；造不出来返回 ``None``（原因写日志，不抛）。

    ``hider_factory`` / ``grabber`` / ``screen_getter`` / ``settler`` 原样交给
    `QtScreenAccess`：不给就是它自己的真实实现（懒加载，抓屏那一刻才快照可见窗口），
    给了就是测试用的假宿主——本模块不复制也不需要知道这些细节。
    """
    reason = gui_unavailable_reason(app)
    if reason:
        log.info("助手屏幕感知：本回合不注入抓屏适配器（%s）", reason)
        return None
    return AssistantScreenAccess(
        hider_factory=hider_factory,
        grabber=grabber,
        screen_getter=screen_getter,
        settler=settler,
    )


def release(access) -> None:
    """回合收口时释放适配器；任何异常只记日志（收口路径不许因为释放失败而炸）。"""
    close = getattr(access, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:  # noqa: BLE001 - 释放是旁路，畸形对象不得阻断回合收口
        log.warning("助手屏幕感知：释放抓屏适配器失败（不影响回合收口）", exc_info=True)
