"""聊天窗与助手面板的收口生命周期：关闭即销毁；**助手忙时关窗只隐藏**（K6B2）。

聊天窗由 ``window_base.ChatWindowView._finish_window`` 交接给此处释放；助手面板
直接复用此处的实现，只在**释放时机**上多一条：这一轮还在跑的时候关窗不许销毁
（见 :func:`release_window_when_idle` 的 ``guard``）。

背景（用户实机反馈「AI 对话窗口关闭后占用的内存不返还」）：两套窗口此前都是
**进程级缓存单例**——``closeEvent`` 只 ``hide()`` 不销毁，``PetInstance`` 一直
持有引用，于是关窗后整棵控件树 + 会话气泡 + ChatService 常驻到进程结束。反复
开关不涨（探针证实不是泄漏），但一次开窗的驻留再也不还。

两条硬约束：

* **不许带着在飞 worker 一起死**：``ChatService`` 的 worker 是 ``QThread``，
  运行中被销毁会让进程直接崩（``service.shutdown`` 的 docstring 记着同款）。
  关闭时先 ``stop()``，仍有余下的 worker 就等它们的 ``finished`` 再删。
* **销毁只排一次**：X / Esc / ``reject`` / ``append_look_sync`` 之外的多条收口
  路径都会走到 ``QDialog.done()``，重复 ``deleteLater`` 虽无害但会让「谁负责
  收口」变模糊，所以用实例标记钉一次。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer

#: 延迟释放的复核节拍与上限（约 2 秒）。只在**带 guard** 的排程里用：
#: `finished` 是"先发信号、后置位 isRunning"的，回调里可能仍看到线程在跑，
#: 这时等一拍再来，绝不带着运行中的 QThread 删窗口。
_RELEASE_WAIT_MS = 20
_RELEASE_WAIT_ATTEMPTS = 100


def has_running_workers(service) -> bool:
    """服务里还有没有没退出的 worker（含已 stop 但线程仍在校尾的）。

    这是「worker 忙闲」的唯一契约：优先读 ``has_running_workers()``，缺席时回退到
    ``busy``（属性或可调用）。服务对象可能已随窗口销毁（``RuntimeError``），或测试
    替身没有这两个方法——两种情形都按「没有在飞 worker」处理，绝不让清理路径抛异常。
    """
    check = getattr(service, "has_running_workers", None)
    if callable(check):
        try:
            return bool(check())
        except RuntimeError:
            return False
    busy = getattr(service, "busy", False)
    try:
        return bool(busy() if callable(busy) else busy)
    except RuntimeError:
        return False


def _detach_service(service) -> None:
    """销毁前先摘线：worker 已发但未投递的排队信号不许再进即将消失的对象。"""
    detach = getattr(service, "detach", None)
    if callable(detach):
        try:
            detach()
        except RuntimeError:
            pass


def _release_now(window, service) -> None:
    if getattr(window, "_release_committed", False):
        return
    # 最终交接才可能首次发现写盘失败。交接被否决时 entry 必须还能复用原窗口。
    finalize = getattr(window, "_finalize_release", None)
    if callable(finalize):
        if finalize() is False:
            window._release_scheduled = False
            window._release_committed = False
            return
    else:
        release_links = getattr(window, "_release_service_links", None)
        if callable(release_links):
            try:
                release_links()
            except RuntimeError:
                pass
    window._release_committed = True
    notify = getattr(window, "_notify_release_committed", None)
    if callable(notify):
        notify()
    _detach_service(service)
    window.deleteLater()


def release_window_when_idle(window, service, *, guard=None) -> None:
    """关窗即销毁：没有在飞 worker 立刻 deleteLater，否则等 worker 退出再删。

    ``guard``（K6B2）是**可撤销排程**的钩子：助手面板「忙时关窗只隐藏」，等这一轮
    彻底终态、并且回复/补充都已落盘之后，才排这次释放；用户在这之前又把窗口打开时，
    这次释放必须能取消——否则会把一个正在用的窗口删掉。``guard() is False`` 时取消本次
    排程并清掉标记（允许以后再排）。``guard=None``（聊天窗的既有调用点）时行为与改动前
    逐位一致：判定-连接-复查，`finished` 一到就删。

    「等 worker 退出」这件事本身没变：QThread 运行中被销毁会直接崩进程，这条约束对
    隐藏窗口同样成立。
    """
    if getattr(window, "_release_scheduled", False):
        return
    window._release_scheduled = True
    if not has_running_workers(service):
        _release_when_ready(window, service, guard)
        return
    for worker in list(getattr(service, "_workers", None) or ()):
        worker.finished.connect(lambda w=window: _release_when_ready(w, service, guard),
                                Qt.ConnectionType.QueuedConnection)
    # 连上之后再复查一次：worker 可能恰好在「判定忙碌」和「建立连接」之间退出，
    # 那时 finished 已经发过了，没人再叫醒我们。
    if not has_running_workers(service):
        _release_when_ready(window, service, guard)


def _release_when_ready(window, service, guard, attempt: int = 0) -> None:
    """真的删之前的最后一道门：``guard`` 同意、且没有线程在跑。

    没有 guard 的调用点（聊天窗）走原来那条路：直接删，语义与改动前一致。
    """
    if guard is not None:
        try:
            wanted = bool(guard())
        except Exception:  # noqa: BLE001 - guard 坏了按"还要删"处理，别把窗口卡住
            wanted = True
        if not wanted:
            # 取消本次排程：窗口还在用（用户重开/又有新回合），清标记让以后还能再排。
            window._release_scheduled = False
            return
        if has_running_workers(service):
            if attempt < _RELEASE_WAIT_ATTEMPTS:
                QTimer.singleShot(
                    _RELEASE_WAIT_MS,
                    lambda: _release_when_ready(window, service, guard, attempt + 1))
                return
            # 等不到线程退出：宁可不销毁（下次关窗再试），也不能带着运行中的 QThread 删。
            window._release_scheduled = False
            return
    _release_now(window, service)
