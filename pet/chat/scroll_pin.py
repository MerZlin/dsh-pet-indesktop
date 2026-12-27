"""窗口级贴底补偿拍：一发、可取消、可合并。

聊天窗在 ``window_base.ChatWindowView`` 决定跟随和补拍时机；本模块只管理补拍计时器。

缺陷（Astra P1-04）：贴底曾经排成 ``QTimer.singleShot(0/80, self, _apply_bottom)``。
``singleShot`` 既没有句柄也没有取消口，用户在这几十毫秒内上翻阅读时，迟到的那拍
照样执行，把他刚要读的位置夺回底部。这里换成窗口持有的单发计时器：``request()``
重启即合并（同一窗口永远只有一拍在飞），``cancel()`` 让「用户接管滚动 / 切会话 /
关窗 / 流式结束」把它作废——已经投递到事件队列的 ``timeout`` 也会被 ``_armed``
拦住，不再靠「回调里再判一次」碰运气。

为什么只留一拍、不再赌 80ms：贴底真正需要的补偿是「布局落定后 maximum 才追上内容
高度」，那件事由 scrollbar 的 ``rangeChanged`` 事件精确触发（共享视图按跟随状态补拍）。固定 80ms 只是猜一个够晚的时间点——本机实测同一段内容的高度结算
落在 50~90ms 之间来回漂，猜早猜晚都得靠第二套兜底。

**三个宿主共用同一个实现**（4.5 A13 / PR #245 的第三个 hunk）：现代聊天窗
（``chat/widgets.py``）、经典聊天窗（``chat/legacy_widgets.py``）与助手面板
（``assistant/panel.py`` 的 ``_scroll_to_bottom_soon``）。助手面板此前是
``QTimer.singleShot(0, self, self._follow_bottom)``——**同一类缺陷的另一半**：
没有句柄、不能取消，每次请求都往事件队列里排一个待派发的可调用对象（聊天窗那边
实测 1000 次请求的待派发 Python 分配 536032B → 32B）。两边判据本来就该是同一个：
"用户上翻就停跟、贴底才跟"——助手面板的 ``_follow_bottom`` 自己会再判一次
``_stick_to_bottom``，所以迟到的那一拍在原实现里也伤不到用户（这一点与聊天窗不同，
不要把它当成同一个 bug 修），差别只在资源与"一窗只有一拍在飞"。

谁该调用 ``cancel()``：聊天窗在「关窗 / 切会话 / 流式结束」处显式取消；助手面板
目前**不取消**（它的迟到回调被 ``_stick_to_bottom`` 挡住，且面板生命周期由页栈管、
没有关窗即销毁的语义）。若将来给面板加"切会话即断拍"，取消点应加在那里，不要再
在回调里判第二次。
"""
from __future__ import annotations

from PySide6.QtCore import QObject, QTimer


class ScrollPin(QObject):
    """一个窗口一个实例；``apply`` 是宿主窗口真正贴底的方法。"""

    def __init__(self, window, apply, *, delay: int = 0) -> None:
        super().__init__(window)
        self._apply = apply
        self._armed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(delay)
        self._timer.timeout.connect(self._fire)

    def request(self) -> None:
        """排下一拍贴底：重启即合并，不会叠出第二拍。"""
        self._armed = True
        self._timer.start()

    def cancel(self) -> None:
        """作废未到点的那一拍。"""
        self._armed = False
        self._timer.stop()

    def _fire(self) -> None:
        if not self._armed:
            return
        self._apply()
