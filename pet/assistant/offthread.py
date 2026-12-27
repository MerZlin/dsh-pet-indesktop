# -*- coding: utf-8 -*-
"""把一个**会阻塞**的调用挪出 GUI 线程：一次调用一枚令牌，取消之后结果作废。

为什么单独成模块：`pet/assistant/` 里已经有一件同类工具（`background_view.run_action`），
但它是"跑完一定回调"的——没有令牌、没有取消。MCP 的连接测试恰恰两样都要（一次握手最长
按服务器自己的上限走，慢服务器实测 3–4 秒），而"取消"必须是**界面不用再等**，不是"再等
它一会儿，然后假装没看见"。

三条纪律，全在这个文件里兑现：

1. **回调只在 GUI 线程**：worker 用 `_finished` 投递，本类用 `Qt.ConnectionType.QueuedConnection`
   自己接住，再从 GUI 线程发 `settled`。调用方不需要记得选连接类型——这一步忘记选，
   回调就会在 worker 线程里碰控件（那是真正的崩点，且现象飘忽）。
2. **迟到结果按令牌丢弃**：`cancel()` 与下一次 `start()` 都会换令牌，旧结果回来时对不上号，
   直接丢掉；取消**不**发 `settled`（"我取消了"由调用方自己说，见调用点）。
3. **不 join、不等**：worker 是 daemon 线程，`cancel()` 立刻返回。被取消的那一次调用会自己
   跑完（它握着的是它自己的超时上限），只是再没有人听它的结果。

**边界（如实写在代码里）**：本类取消的是"这一次界面对它的等待"，不是那个子进程本身。
`mcp_settings.default_probe` 用 `subprocess.run(timeout=120)` 起引擎，取消之后它仍会按
服务器自己的 `limits.timeoutMs` 收场——界面不等它，线程也不会一直挂在这里。

**`ResultPort` 是同一件事的另一半**，也是 `pet/assistant/` 里唯一的"结局落点"：worker
帧里只许有投递口和纯数据，控件按载荷里的代次 / 记号在 GUI 线程找回，找不回来就丢弃并记
一句（`deliver`）。本文件的 `OffThreadCall.start` 自己也走这条路——它不再把 `self._run`
（本对象的绑定方法）交给线程。

**强引用归 GUI 侧**（2026-12-11，终审阻断项）：worker 拿到的投递口是
`qt_delivery.borrowed_channel`——它只认一枚记号，**不持有**跳板。跳板的强引用在
`_REACH` 这张 GUI 线程侧登记表里，跳板销毁时（`destroyed`，GUI 线程）摘掉并放手；
所以"面板先死、worker 后收口"这个次序里，wrapper 的最后一次释放一定发生在 GUI 线程，
而不是线程收尾时（`tests/test_assistant_hop_lifetime.py`）。

**投递也只发生在 GUI 线程**（2026-12-12，终审 R2 阻断项 1）：worker 手里那个投递口
只做两件事——`token in _REACH` 判"登记还在不在"、把纯数据排进 `qt_delivery` 的队列；
取属主与 `emit` 都由 GUI 线程的排空点完成。所以"取到跳板"与"跳板被销毁"之间没有
可交叠的窗口：worker 从来就没取到过它（`tests/test_qt_delivery_registry_race.py`）。

**落点必须在 GUI 线程上建**（2026-12-13）：`ResultPort` / `OffThreadCall` 一构造就把
自己登记进 `_REACH`，而这张表只归 GUI 线程读写。非 GUI 线程上的构造**不登记**
（`_token` / `_reach` 为 0）并留一条 error：`ResultPort.port()` 退化成 `None`，
`OffThreadCall.start()` 拒绝起调用。这样既不会让 worker 的 `destroyed` 去动 GUI 侧的
表，也不会留一条永远摘不掉的强引用（那种情况下对象不会被析构，`destroyed` 永远不来）。
"""

from __future__ import annotations

import itertools
import logging
import threading

from PySide6.QtCore import QObject, Qt, Signal

from .. import qt_delivery

log = logging.getLogger(__name__)

#: GUI 线程侧的落点登记表：token → 跳板。**强引用在这里**，worker 侧只拿 token；
#: `destroyed` 时摘掉，摘掉那一下发生在 GUI 线程（wrapper 的最后一份引用也在那里放手）。
#: worker 只读它的成员关系（`token in _REACH`），取对象与 `emit` 都归 GUI 线程的排空点
#: （`qt_delivery._Inbox.drain`）。
_REACH = qt_delivery.SurfaceRegistry("offthread")
_TOKENS = itertools.count(1)


def _register(owner) -> int:
    """把一个落点登记到 GUI 侧（强引用），返回 worker 只认的那枚记号。

    登记表只在 GUI 线程上读写：非 GUI 线程建落点是明确误用，这里**不登记**并返回 0。
    不登记的两个后果都是刻意的——`destroyed` 不会在别的线程上动这张表；这个落点也不会
    被一张永远收不到 `destroyed` 的登记表抓住（那张表会成为它唯一的持有者，一条无法
    回收的强引用）。调用方按 0 安全退化：`ResultPort.port()` 返回 None，
    `OffThreadCall.start()` 拒绝起调用，两边都留一条 error。
    """
    if qt_delivery.off_gui_thread():
        log.error(
            "%s 在非 GUI 线程（%s）上创建：结局落点必须在 GUI 线程上建。"
            "本次不登记（不留无法回收的强引用），投递口不可用，结局会被丢弃。",
            type(owner).__name__, threading.current_thread().name)
        return 0
    token = next(_TOKENS)
    _REACH.track(token, owner)
    return token


class ResultPort(QObject):
    """一次后台调用的**结局落点**：worker 帧里只有这个投递口，GUI 帧里只有纯数据。

    为什么不能把回调直接交给 worker：回调若是控件上的绑定方法（
    `run_action(call, partial(self._deliver, …))`），worker 线程的帧就顺理成章地成了那个
    控件的持有者。控件被 `deleteLater` 删掉之后 Python 壳还挂在 worker 帧上，线程收尾时
    最后一次释放就发生在非 GUI 线程，QObject 的 C++ 析构随之落在那里
    （`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374`）。

    所以 worker 只拿 `port()` 返回的投递句柄（**不持有本对象**），载荷是调用方自己约定
    的**纯数据**；控件只在 GUI 线程按载荷里的代次 / 记号找回，找不回来就丢弃并记录。

    属主必须是**普通 QObject**：`qt_delivery.channel` 会拒绝控件，而本对象的强引用由
    `_REACH` 登记表持着（`destroyed` 时摘掉）——挂不挂在别的控件下都不影响这条纪律，
    挂上只是让 C++ 生命周期跟宿主一起结束，省一次显式销毁。

    本对象**必须在 GUI 线程上构造**：`_REACH` 只归 GUI 线程读写。建在别的线程上时
    不登记、留一条 error，`port()` 返回 `None`（见 `_register`）——那种落点既不该让
    别的线程的 `destroyed` 去动登记表，也不该被它抓成一条永远摘不掉的强引用。
    """

    #: 一次结局。载荷写成 `object`：签名里钉 `int` 在跨线程排队时是最难查的一类错。
    posted = Signal(object)

    def __init__(self, host=None) -> None:
        super().__init__(host)
        #: 0 = 建在非 GUI 线程（没有登记，`port()` 返回 None；见 `_register`）。
        self._token = _register(self)

    def port(self):
        """worker 线程只拿这个函数；属主已经删除、或本对象没有登记（建在非 GUI 线程，
        `_token == 0`）时返回 None，不抛。
        """
        if not self._token:
            return None
        return qt_delivery.borrowed_channel(_REACH, self._token, "posted")


def deliver(post, *payload, what: str) -> bool:
    """worker 线程：把一次结局投回去；投不出去就**记一句再丢**，绝不抛进线程。

    「控件没了 → 丢弃并记录」只有这一处实现：调用方不必各自记得怎么记、记在哪。
    """
    if post is None:
        log.info("%s：没有投递口（宿主不在了，或落点没有在 GUI 线程上登记），结果丢弃", what)
        return False
    if not post(*payload):
        log.info("%s：接收方已经不在了，结果丢弃", what)
        return False
    return True


class OffThreadCall(QObject):
    """跑一次阻塞调用；`settled(结果, 错误, 令牌)` 在 GUI 线程发出。

    `错误` 是 `类型名: 原文`（与 `McpPage.test_connection` 那句人话同一个口径）；
    成功时它是空串，失败时结果是 `None`。
    """

    #: worker → 本对象的跳板（跨线程，本类自己钉排队连接）
    _finished = Signal(object, str, int)
    #: GUI 线程上的结局
    settled = Signal(object, str, int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        #: 本对象在 GUI 侧登记表里的记号（强引用在那里）；worker 只认它。
        #: 0 = 建在非 GUI 线程（没有登记，`start()` 拒绝起调用；见 `_register`）。
        self._reach = _register(self)
        self._token = 0
        self._running = False
        self._finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    def start(self, work) -> int:
        """起一次调用（上一个还没回来就先作废它）。返回这一次的令牌。"""
        if not self._reach:
            log.error(
                "后台调用没有起点：本对象不是在 GUI 线程上建的（结局落点没有登记），"
                "这一次调用不起，结局也不会有接收方。")
            return 0
        self.cancel()
        self._token += 1
        token = self._token
        self._running = True
        # worker 帧里只有这次调用、这个记号和一个投递口：不把 `self._run`（本对象的绑定
        # 方法）交给线程——那正是"worker 握着 QObject"那条路的入口，也是本文件开头第一节
        # 要避免的东西。投递口不持有本对象（`borrowed_channel` 只认记号）。
        post = qt_delivery.borrowed_channel(_REACH, self._reach, "_finished")
        threading.Thread(
            target=_run, args=(work, token, post), name="assistant-offthread", daemon=True
        ).start()
        return token

    def is_running(self) -> bool:
        return self._running

    def cancel(self) -> bool:
        """不再等这一次的结果（迟到的结果按令牌丢掉）。返回是否真的取消了在途的一次。"""
        was = self._running
        self._running = False
        self._token += 1
        return was

    # ---- 内部 -----------------------------------------------------------
    def _deliver(self, result, error, token: int) -> None:
        if int(token) != self._token:
            return                  # 取消过、或已经换成下一次调用：迟到结果作废
        self._running = False
        self.settled.emit(result, error, int(token))


def _run(work, token: int, post) -> None:
    """worker 主体：只算 `work()`，把纯数据投回去；不碰任何 Qt 对象。"""
    result = None
    error = ""
    try:
        result = work()
    except Exception as failure:  # noqa: BLE001 - 失败原因必须回显，不许静默
        error = f"{type(failure).__name__}: {failure}"
        log.warning("后台调用失败：%s", error)
    deliver(post, result, error, int(token), what="后台调用结局")


__all__ = ["OffThreadCall", "ResultPort", "deliver"]
