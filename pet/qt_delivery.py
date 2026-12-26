# -*- coding: utf-8 -*-
"""跨线程投递与释放的唯一入口。

三件事，一条纪律：**QObject 只许在自己的线程（GUI）里析构与 emit**。

* `channel(owner, name)`：GUI 线程侧的投递口（闭包**强持有**属主，所以属主只能是普通
  QObject，控件一律拒绝）。属主已经删除时不投、不抛——这一次投递本来就没有意义，
  `RuntimeError` 不许穿进 worker。
* `borrowed_channel(board, token, name)`：worker 线程手里只留这个（**句柄在 GUI 线程
  建好**再交给 worker；worker 现建是误用，会被点名并只能排队）。它不持有任何 QObject，
  每次投递都按 token 在 `board` 里**现找**属主；找不到（或已经销毁）就返回 False。
* `SurfaceRegistry`：GUI 线程侧的「token → 界面侧对象」登记表，也是 worker 侧那枚 token
  的强引用所在。worker 帧里只许有 token；对象按 token 找回，找不回来就丢弃并记录——
  **别把控件写回线程帧里的载荷**。
* `live_signal(owner, name)`：控件也能用的投递口——闭包里是 `weakref.ref(owner)`，worker
  因此**不持有**控件；属主已销毁时丢弃并记录（`_deliver` / 投递口各记一句），worker 不会
  看到 `RuntimeError`。
* `hand_off(owner)`：把 `owner` 的最后一次 Python 释放排到 GUI 线程的下一拍。

**投递的单一所有权（2026-12-12，终审 R2 阻断项 1）**：`emit` 只发生在 GUI 线程，
worker 只把 `(resolve, name, args)` 放进一条队列，由 GUI 线程侧唯一的排空点落成
`emit`。旧实现里 worker 自己按记号取属主、判活、emit——"取到属主"与"GUI 侧 `destroyed`
摘登记并销毁 C++ 对象"之间没有任何同步，交叠一次就是在已销毁的对象上 emit（Qt 的
连接表正被析构线程改着）。现在 worker 连属主都不取：它读的只有一枚记号与登记表的
成员关系（纯 Python，GIL 下无撕裂），判定与 emit 都在属主自己的线程上重做一遍。

**建口也必须发生在 GUI 线程（2026-12-13）**：就地 `emit` 的判据不是"建口那一拍的
线程"，而是"这一拍就是 QApplication 的 GUI 线程"——把投递口建在 worker 上、又在
worker 里投递，两个条件都会假绿，`emit` 就落在 worker 上。那种用法由
`off_gui_thread()` 当时点名（`log.error`），这个口之后**只能排队**，绝不在建口的
线程上就地落成 `emit`。

为什么需要 `hand_off`：跳板和投递口的最后一份引用常常握在**短命 worker 线程**手里
（附件取材、命令确认、回合消费）。最后一个引用在哪个线程放手，C++ 对象就在哪个线程
析构；在非属主线程析构 QObject 会把 Qt 的排队事件表留成一个已删除的接收方，下一次
事件派发就是 access violation（本机真实 dump：`QEventLoop::exec` 里
`QThread::currentThread()` 拿到空指针，故障地址 0x8）。

方向（worker → GUI 线程）由两段表达：worker 只 append 队列，GUI 线程的排空点
（`_Inbox.drain`）负责 `emit`；事件循环没转起来时投递就停在队列里，不会在别的线程上
落成 `emit`。本模块不建对象、不改线程亲和性，也不延长任何对象的**语义**寿命——只决定
"`emit` 与最后一次释放发生在哪个线程"。

**导入本模块不导入 Qt。** headless CLI（`pet.agent_headless`）经 `harness_session`
会 import 到这里，而那条路的契约是连 PySide6 都不导入（`tests/test_agent_headless.py`
在子进程里拦 import 验证）。所以 PySide6 / shiboken6 只在**真正用到**时才 import：
`channel` 要 shiboken6 判属主是否还活着，`hand_off` 要一个 GUI 事件，排空点要一个
`QObject`。进程里没有 Qt 时 `hand_off` **不 import、直接返回 False**——那种进程里
根本不存在 QObject，也就没有线程亲和性要照顾，这不是把错误吞掉，而是"没有这个前提，
这件事本身不成立"。
"""
from __future__ import annotations

import logging
import sys
import threading
import weakref

__all__ = ["SurfaceRegistry", "borrowed_channel", "channel", "hand_off", "live_signal",
           "off_gui_thread", "qt_loaded"]

log = logging.getLogger(__name__)

#: 私有事件类型偏移：载荷是一次"在 GUI 线程放手"。
_HANDOFF_OFFSET = 0x5D
#: 私有事件类型偏移：GUI 线程收到它就排空投递队列。
_DRAIN_OFFSET = 0x5E

_handoff_lock = threading.Lock()
_handoff_class = None
_pump_lock = threading.Lock()
_pump_kit_value = None


def qt_loaded() -> bool:
    """这个进程**已经**加载了 PySide6 吗（只看 `sys.modules`，不 import）。

    本模块是这条判断的唯一来源：`hand_off` 要能回答"有没有 Qt"而**不能**自己 import
    一次来问。它不是"这套部署有没有 Qt"——那是 `document_worker.qt_deployable()`
    的问题（宿主声明问的是**子进程**能不能渲染，不能拿本进程的加载状态去答）。
    """
    return "PySide6" in sys.modules


def _handoff_event(owner):
    """`_HandOff` 事件：第一次用到时才建那个类（建它要先 import `QEvent`）。"""
    global _handoff_class
    with _handoff_lock:
        if _handoff_class is None:
            from PySide6.QtCore import QEvent

            event_type = QEvent.Type(QEvent.Type.User.value + _HANDOFF_OFFSET)

            class _HandOff(QEvent):
                """把一份引用送到 GUI 线程：事件在 GUI 线程被销毁时，那份引用就在那里释放。"""

                def __init__(self, owner) -> None:
                    super().__init__(event_type)
                    self.owner = owner

            _handoff_class = _HandOff
        event_class = _handoff_class
    return event_class(owner)


class SurfaceRegistry:
    """GUI 线程侧的「token → 界面侧对象」登记表：这一次的**唯一持有者**。

    登记的既可以是控件，也可以是结局落点（`offthread.ResultPort` 这类普通 QObject
    跳板）；worker / 协调器线程手里只许有 token（纯数据）：对象按 token 在这里找回，
    找不回来就是「这一次的接收方已经没了」，调用方丢弃并留一句。反过来说，**别把控件
    写回线程帧里的那个载荷**——载荷的最后一次释放会落在持有它的那根线程上，C++ 析构
    随之落在非 GUI 线程。

    **归属：整张表只在 GUI 线程上读写**（`track` / `get` / `take` / `len` / `in`）。
    `destroyed` 在 GUI 线程发出：那时 C++ 已经销毁，这里只摘登记、不碰对象；摘完最后
    一份 Python 引用也就落在 GUI 线程上。worker 侧唯一被允许碰的登记表操作是
    `token in board`（纯成员判断，`borrowed_channel` 的 `live`）——**不许**用它取对象，
    取对象那一步交给 `_Inbox.drain`（GUI 线程）。
    """

    __slots__ = ("_items", "_name")

    def __init__(self, name: str = "") -> None:
        self._items: dict = {}
        self._name = str(name or "")

    @property
    def name(self) -> str:
        """这张表的代号（只用于投递丢弃时那句记录）。"""
        return self._name

    def track(self, token, surface) -> None:
        """登记这一次的接收方，并挂上自己的摘登记（`destroyed`，GUI 线程）。"""
        self._items[token] = surface
        surface.destroyed.connect(
            lambda *_args, token=token, items=self._items: items.pop(token, None)
        )

    def get(self, token):
        """按 token 取（不摘）；登记表里没有就是 `None`。只在 GUI 线程上用。"""
        return self._items.get(token)

    def take(self, token):
        """按 token 摘走并返回；找不到就是 `None`（调用方据此丢弃并记录）。"""
        return self._items.pop(token, None)

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, token) -> bool:
        return token in self._items

    def __repr__(self) -> str:
        return f"SurfaceRegistry({self._name or '?'}, {len(self._items)} live)"


def _pump_kit():
    """`(排空点类, 排空事件类型)`：第一次用到时才建（建它要 import `QObject`/`QEvent`）。"""
    global _pump_kit_value
    with _pump_lock:
        if _pump_kit_value is None:
            from PySide6.QtCore import QCoreApplication, QEvent, QObject

            drain_type = QEvent.Type(QEvent.Type.User.value + _DRAIN_OFFSET)

            class _Drain(QEvent):
                """「该排空了」这一拍：载荷是空的，动作由接收者的 `event()` 完成。"""

                def __init__(self) -> None:
                    super().__init__(drain_type)

            class _Pump(QObject):
                """GUI 线程上的排空点：所有跨线程投递都在这里落成一次 `emit`。"""

                def __init__(self) -> None:
                    super().__init__(QCoreApplication.instance())
                    self.inbox = None

                def event(self, event):
                    if event.type() == drain_type:
                        inbox = self.inbox
                        if inbox is not None:
                            inbox.drain()
                        return True
                    return super().event(event)

            _pump_kit_value = (_Pump, _Drain)
        return _pump_kit_value


class _Inbox:
    """跨线程投递的唯一队列：worker 只放纯数据，GUI 线程排空并 `emit`。

    一次投递是 `(resolve, name, args, note)`：`resolve` 是纯 Python 的取属主闭包
    （`lambda: owner` 或 `lambda: board.get(token)`），**只被 GUI 线程调用**——所以
    worker 的帧里既没有属主、也没有对属主的判活/`emit`。
    """

    __slots__ = ("_lock", "_pending", "_scheduled", "_pump", "_drain_type")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: list = []
        self._scheduled = False
        self._pump = None
        self._drain_type = None

    # ---- GUI 线程 -------------------------------------------------------
    def attach(self):
        """在 QApplication 的 GUI 线程上建排空点（幂等）；不在那根线程就不是它的事。

        排空点是个 `QObject`：在别的线程建它，投给它的排空事件永远等不到事件循环
        （那条连接会静默失灵，看起来像"投递丢了"）。所以这里用 `_is_qt_gui_thread()`
        做门，而不是"谁先来谁建"。
        """
        if self._pump is not None:
            return self._pump
        if not _is_qt_gui_thread():
            return None
        pump_type, drain_type = _pump_kit()
        pump = pump_type()
        pump.inbox = self
        pump.destroyed.connect(self._drop_pump)
        self._pump = pump
        self._drain_type = drain_type
        return pump

    def _drop_pump(self, pump) -> None:
        """排空点没了（`QApplication` 被销毁）：下一次投递再建一个，并且重新叫醒。

        不这么做的话，进程里换过一个 `QApplication` 之后（测试会这么做），投递会一直排进
        一个已经不存在的排空点：`postEvent` 抛 `RuntimeError` 被吞掉，队列再也没有人排。
        """
        if self._pump is not pump:
            return
        self._pump = None
        self._drain_type = None
        with self._lock:
            self._scheduled = False

    def drain(self) -> None:
        """GUI 线程：把手上的投递全部落成 `emit`（排空期间又有新投递就接着排）。"""
        while True:
            with self._lock:
                if not self._pending:
                    self._scheduled = False
                    return
                batch, self._pending = self._pending, []
            for item in batch:
                _deliver(item)

    # ---- 任意线程 -------------------------------------------------------
    def submit(self, item) -> bool:
        """把一次投递排进队列，并在"由空转非空"那一下叫醒 GUI 线程。"""
        if self._pump is None:
            # 没有排空点 = 这个进程里没有 GUI 线程可投（登记表也不该在别的线程建投递口）。
            log.warning("没有 GUI 排空点，这一次投递丢弃")
            return False
        with self._lock:
            self._pending.append(item)
            wake = not self._scheduled
            self._scheduled = True
        if wake:
            self._wake()
        return True

    def _wake(self) -> None:
        from PySide6.QtCore import QCoreApplication

        try:
            QCoreApplication.postEvent(self._pump, self._drain_type())
        except RuntimeError:  # 事件循环已经收口（进程在退出）：这一拍本来也没有接收方
            log.info("GUI 事件循环已经收口，这一次投递丢弃")


#: 全局唯一那条投递队列：`channel` 与 `borrowed_channel` 共用一套排空。
_INBOX = _Inbox()


def _is_qt_gui_thread() -> bool:
    """这一根线程是 **QApplication 的** GUI 线程吗（`destroyed` 与控件都活在这里）。

    只用来回答"能不能在这一拍建排空点"：没有 Qt / 没有 QApplication 都返回 False——
    那种进程里没有事件循环可投，也就不该在这里建一个属于别的线程的 `QObject`。
    """
    if not qt_loaded():
        return False
    from PySide6.QtCore import QCoreApplication, QThread

    app = QCoreApplication.instance()
    if app is None:
        return False
    return QThread.currentThread() is app.thread()


def off_gui_thread() -> bool:
    """这一根线程是**已经确定的**非 GUI 线程吗（建投递口 / 结局落点的明确误用）。

    Qt 起来、`QApplication` 在时，判据就是"当前线程不是 `app.thread()`"。还没有
    `QApplication` 时只有主线程可能成为它（Qt 要求 `QApplication` 建在主线程），所以
    别的线程当场就算误用；主线程是"未定"，返回 False——建口允许早于 app，
    `_poster.post` 会在投递那一拍用 `_is_qt_gui_thread()` 重新判。

    与 `_is_qt_gui_thread()` 的分工：那个回答"能不能在这一拍建排空点"（没有 app 就是
    不能）；这个只回答"这一根线程已经被排除在 GUI 线程之外了吗"，给"建口 / 建落点"
    那一拍做点名用，不参与投递判定。
    """
    if not qt_loaded():
        return False
    from PySide6.QtCore import QCoreApplication, QThread

    app = QCoreApplication.instance()
    if app is None:
        return threading.current_thread() is not threading.main_thread()
    return QThread.currentThread() is not app.thread()


def _is_valid(owner) -> bool:
    """属主的 C++ 对象还在吗（只读一个存活标记，不看信号、不 emit）。"""
    import shiboken6

    try:
        return bool(shiboken6.isValid(owner))
    except RuntimeError:            # 壳已经被回收：当作不在
        return False


def _deliver(item) -> bool:
    """**`emit` 的唯一落点**：只在 GUI 线程上跑，接收方不在了就丢弃并留一句。"""
    resolve, name, args, note = item
    owner = resolve()
    if owner is None or not _is_valid(owner):
        log.info("%s：接收方已经不在了，这一次投递丢弃", note)
        return False
    try:
        getattr(owner, name).emit(*args)
    except RuntimeError:            # 判活之后它还是被销毁了：丢弃，绝不抛进调用线程
        log.info("%s：接收方已经销毁，这一次投递丢弃", note)
        return False
    return True


def _poster(resolve, name: str, note: str, live=None):
    """投递口的**唯一实现**：`resolve` 与 `emit` 都只发生在 GUI 线程上。

    就地 `emit` 有两个前提，缺一不可：这一次投递与建投递口是**同一根线程**，而且那一
    根就是 **QApplication 的 GUI 线程**。只看"建口那一拍的线程"不够——worker 里建的口
    在 worker 里投递时那个判据会假绿，`emit` 就落在 worker 上。建口这一拍已经确定不在
    GUI 线程时（`off_gui_thread()`），这里留一条 error 并让这个口**只能排队**：错误用法
    要被点名，不能靠"看起来投出去了"掩盖过去。

    `live` 是调用方对自己那份「接收方还在不在」的回答，只许读纯 Python 的东西
    （登记表成员、wrapper 存活标记）——它把"这一拍就已经没有接收方"如实告诉 worker，
    免得调用方白等一次超时；真正的判定与 `emit` 仍然在排空时重做一遍。
    """
    owner_ident = threading.get_ident()
    _INBOX.attach()              # 建在投递口所属的线程上；没有 QApplication 时是空操作
    if off_gui_thread():
        log.error(
            "%s：投递口建在非 GUI 线程（%s）上。投递口只许在 GUI 线程上建"
            "（交给 worker 的应当是建好的句柄，不是让 worker 现建）；"
            "这一口之后只能排队投递，绝不会在建口的那根线程上就地 emit。",
            note, threading.current_thread().name)

    def post(*args) -> bool:
        if live is not None and not live():
            return False
        item = (resolve, name, args, note)
        if threading.get_ident() == owner_ident and _is_qt_gui_thread():
            _INBOX.attach()      # 建的时机可能早于 QApplication（幂等）
            return _deliver(item)
        return _INBOX.submit(item)

    post.__name__ = f"post_{name}"
    return post


def live_signal(owner, name: str, *, what: str = ""):
    """`owner.<name>` 的投递口，但**不持有属主**（`weakref.ref`）：控件也能交给 worker。

    与 `channel` 只差一条：闭包里记的是弱引用，所以 worker 帧里**没有控件**——控件的最
    后一次 Python 释放仍发生在 GUI 线程（`channel` 会把它拉进 worker 帧，那正是
    `_refuse_widget_owner` 挡住的那条 AV 通路）。投递本身仍走 `_poster` / `_Inbox`：
    worker 只排队，`emit` 由 GUI 线程的排空点落成。

    属主已销毁时这一次结局**丢弃并记一句**（`what` 指明是哪一次），worker 不会看到
    `RuntimeError`——所以 `threading.excepthook` 保持空白。按契约在 GUI 线程上建。
    """
    label = what or f"{type(owner).__name__}.{name}"
    getattr(owner, name)          # 名字写错在接线那一刻就炸，不留给 worker 线程去发现
    ref = weakref.ref(owner)

    def resolve():
        target = ref()
        if target is None:
            return None
        if not qt_loaded():       # 没有 Qt 的进程里，"属主"不可能是个 QObject
            return target
        return target if _is_valid(target) else None

    post = _poster(resolve, name, label, live=lambda: resolve() is not None)

    def send(*args) -> bool:
        if post(*args):
            return True
        if resolve() is None:
            # `live` 判死的那一路不进队列，所以"丢了一次"这句话由这里补上；进过队列、
            # 排空时才发现接收方没了的，`_deliver` 已经记过同一句。
            log.info("%s：接收方已经不在了，这一次投递丢弃", label)
        return False

    send.__name__ = f"post_{name}"
    return send


def channel(owner, name: str):
    """`owner.<name>` 的投递口：属主已删除时返回 False，其余情况返回 True。

    跨线程时 True 的意思是"已经排给 GUI 线程"，真正的 `emit` 在排空那一拍落成（还是
    同一个判据：接收方不在了就丢弃并留一句）。

    这个闭包**强持有**属主，所以属主只能是 GUI 侧自己也在持有的普通 QObject（跳板）；
    控件一律拒绝——见 `_refuse_widget_owner`。worker 侧要拿投递口请用
    `borrowed_channel`（它一个 QObject 都不持有）。本函数按契约在 GUI 线程上调用：
    建在 worker 上时 `_poster` 留一条 error，那个口之后只能排队。
    """
    _refuse_widget_owner(owner)
    getattr(owner, name)     # 名字写错在接线那一刻就炸，不留给 worker 线程去发现
    return _poster(lambda: owner, name, f"{type(owner).__name__}.{name}",
                   live=lambda: _is_valid(owner))


def borrowed_channel(board, token, name: str):
    """按 `board.get(token)` **现找**属主投递：worker 侧只拿这个，不持有任何 QObject。

    `board` 是 `SurfaceRegistry`（纯 Python，GUI 线程侧维护）：接收方被销毁时它在
    `destroyed` 里摘掉登记，摘掉那一下发生在 GUI 线程——wrapper 的最后一份强引用因此
    也在 GUI 线程放手，worker 线程永远不是它的持有者。

    worker 侧这一路只看一枚记号：`token in board` 判"登记还在不在"，投递本身排进
    `_INBOX` 由 GUI 线程落成 `emit`（`_deliver`）。worker 不去 `get` 属主，也就不存在
    "取到属主"与"GUI 侧摘登记并销毁对象"交叠的窗口。

    这个句柄按契约在 GUI 线程建（`ResultPort.port()` / `OffThreadCall.start` 都在那里
    调）：建口那一刻才 `get` 一次属主做名字校验。若建口这一拍已经确定在非 GUI 线程
    （误用），连这一次 `getattr` 都不做——`_poster` 会在那里点名，之后只能排队。
    """
    if not off_gui_thread():
        owner = board.get(token)
        if owner is not None:
            try:
                getattr(owner, name)  # 名字在接线这一刻就验（此刻属主还在），不留到 worker
            except RuntimeError:
                pass                  # C++ 已经销毁：下一次投递本来就会返回 False
    return _poster(lambda: board.get(token), name,
                   f"{board.name or '登记表'}.{name}",
                   live=lambda: token in board)


def _refuse_widget_owner(owner) -> None:
    """控件不许当投递口属主：闭包会持有属主，控件因此落进 worker 帧。

    这不是洁癖，是那条 0xC0000005 / 0xC0000374 的通路：worker 成了控件的最后持有者，
    线程收尾时 C++ 析构就发生在非 GUI 线程上。要投结局就给一个普通 QObject 跳板
    （`pet/assistant/offthread.ResultPort`），或在 GUI 侧用登记表 + `borrowed_channel`。
    """
    from PySide6.QtWidgets import QWidget

    if isinstance(owner, QWidget):
        raise TypeError(
            f"投递口的属主不能是控件（{type(owner).__name__}）：闭包会持有属主，控件因此"
            "落进 worker 帧，最后一次释放（C++ 析构）也就发生在那里。"
            "worker 侧请用 offthread.ResultPort 的投递句柄（borrowed_channel）。")


def hand_off(owner) -> bool:
    """把 `owner` 的最后一次释放交给 GUI 线程（worker 线程调用）。

    没有 Qt 的进程（headless CLI / 无界面测试）直接返回 False，连 PySide6 都不 import；
    Qt 已经加载但没有 QApplication 时（进程收尾）同样返回 False：那种情况下调用方本来
    也不该继续持有 Qt 对象，按原样放手即可。
    """
    if not qt_loaded():
        return False

    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return False
    try:
        QCoreApplication.postEvent(app, _handoff_event(owner))
    except RuntimeError:
        return False
    return True
