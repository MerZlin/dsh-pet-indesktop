"""助手面板「忙时关窗只隐藏」之后的延迟释放（K6B2 的收口策略）。

面板本身只保留 `_hidden_while_busy` / `_release_scheduled` 这些**可观察标记**；
判断"现在能不能删、什么时候再审一次"放在这里，理由是 `panel.py` 有 C 线行数预算，
新职责按项目纪律进 `pet/assistant/` 的责任模块（search_ui / jobs_ui 是先例）。

三条不变量：

1. 只在彻底终态、没有补充/写盘屏障/发送准备、且会话层**真的没有待写**时才排释放；
2. 终态与 worker 退出可能落在同一帧，所以排释放之后还留一个很短的重开窗口；
3. 重开/新回合/写盘失败都必须能取消这一次释放，绝不删掉正在用的窗口。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QTimer

from ..chat.lifecycle import release_window_when_idle

log = logging.getLogger(__name__)

#: 终态之后留给"用户重开"的窗口；不是重试节拍，只删一次。
_GRACE_MS = 250
#: 会话写盘还没清空时的复查节拍。
_RETRY_MS = 100


class DeferredRelease:
    def __init__(self, panel) -> None:
        self._panel = panel
        self._retry_scheduled = False

    # ------------------------------------------------------------ 面板入口
    def cancel(self) -> None:
        """用户重开：取消尚未执行的释放；已 deleteLater 的对象由 entry 拒绝复用。"""
        panel = self._panel
        panel._hidden_while_busy = False
        panel._deferred_release = False
        if panel._release_scheduled:
            panel._release_scheduled = False

    def maybe_schedule(self) -> None:
        """隐藏且彻底终态、写盘清空后才排释放；重开仍可取消。"""
        panel = self._panel
        if not panel._hidden_while_busy or panel.isVisible():
            return
        if self._busy_or_blocking():
            return
        if self._session_writes_pending():
            # 慢写还没回来：窗口同时拿着"回复的唯一内存副本"，先等它落盘。
            self._schedule_retry()
            return
        panel._hidden_while_busy = False
        panel._deferred_release = True
        # 终态与 worker 退出可能落在同一帧。留一个很短的窗口给"用户重开"：这段
        # 时间里 `showEvent` 会把 `_deferred_release` 清掉，下面的复核就不会删窗。
        QTimer.singleShot(_GRACE_MS, panel, self._commit)

    # ------------------------------------------------------------ 内部
    def _busy_or_blocking(self) -> bool:
        panel = self._panel
        return bool(panel._busy or panel._steering_pending
                    or panel._delivery_barriers or panel._delivery_save_failed
                    or panel._prepare_job is not None)

    def _session_writes_pending(self) -> bool:
        """会话层还有已接受但未落盘的写入（读不到/读失败时按"仍在写"处理）。

        自动释放删掉的是**唯一**内存副本，所以这一道比"交付票据"更保守：票据只
        证明这一轮提交的写入已结算，这里问的是整个 store 现在干不干净。
        """
        check = getattr(self._panel.store, "has_pending_writes", None)
        if not callable(check):
            return False
        try:
            return bool(check())
        except Exception:  # noqa: BLE001 - 状态不可知时宁可晚点删，不许删掉唯一副本
            log.warning("自动释放前读取会话写盘状态失败（按仍在写处理）", exc_info=True)
            return True

    def _schedule_retry(self) -> None:
        """写盘还没清空：排**一个**复查；终态的多条路径不会各排一个定时器。"""
        if self._retry_scheduled:
            return
        self._retry_scheduled = True
        QTimer.singleShot(_RETRY_MS, self._panel, self._retry)

    def _retry(self) -> None:
        self._retry_scheduled = False
        if self._panel._deferred_release:
            self._commit()
        else:
            self.maybe_schedule()

    def _commit(self) -> None:
        """宽限期到了：复核后真正排释放；期间又忙/又有写盘则继续等。"""
        panel = self._panel
        if not panel._deferred_release or panel.isVisible():
            return
        if self._busy_or_blocking():
            # 宽限期内又来了新工作：恢复"隐藏后待释放"意图，等下次空闲再由
            # `_set_busy(False)` / `_settle_prepare_release` / 屏障结算重排宽限期。
            panel._hidden_while_busy = True
            return
        if self._session_writes_pending():
            self._schedule_retry()
            return
        release_window_when_idle(
            panel, panel._service, guard=self._wanted)

    def _wanted(self) -> bool:
        """真正删除前复核：重开、新回合或写盘失败都必须取消。"""
        panel = self._panel
        if not panel._deferred_release or getattr(panel, '_queue_flush_blocked', False):
            self.cancel()
            return False
        try:
            if panel.isVisible():
                return False
        except RuntimeError:
            return True
        return not self._busy_or_blocking() and not self._session_writes_pending()


def finish_closed_dispatch(panel, turn_id: str) -> bool:
    """确认关闭且原票据仍拥有准备占用时的专用收尾。

    清掉该票据在面板上的请求/busy/busy owner 与 UI 占用，并标记此面板为已摘链的
    关闭实例（入口不得再复用）；不调用普通 `_set_busy(False)` 的终态路径，因此不会
    触发队列续发、恢复扫描、计划重启或重建连接。后续释放由 `_settle_prepare_release`
    交给既有的隐藏延迟释放完成。
    """
    key = str(turn_id or "")
    if not key:
        return False
    try:
        from shiboken6 import isValid
        if not isValid(panel):
            return False
    except Exception:  # noqa: BLE001 - 没有绑定对象按不可用处理
        return False
    active = getattr(panel, "_active_request_id", None)
    if active not in (None, key):
        return False
    if active == key:
        panel._active_request_id = None
    panel._busy = False
    panel._busy_owner = None
    panel._closed_unsubmitted = True
    stop = getattr(panel, "stop_button", None)
    if stop is not None:
        try:
            stop.setVisible(False)
        except RuntimeError:
            pass
    for name in ("_sync_send_enabled", "_sync_header_actions", "_sync_aux_busy"):
        sync = getattr(panel, name, None)
        if not callable(sync):
            continue
        try:
            sync()
        except Exception:  # noqa: BLE001 - 关闭收尾不许被 UI 同步打断
            log.warning("关闭派发收尾同步 UI 失败（已忽略）：%s", name, exc_info=True)
    try:
        from .close_confirm import sync_close_tooltip
        sync_close_tooltip(panel)
    except Exception:  # noqa: BLE001
        log.debug("关闭派发收尾刷新关闭提示失败（已忽略）", exc_info=True)
    try:
        panel._set_state("", kind="")
    except Exception:  # noqa: BLE001
        log.warning("关闭派发收尾清状态行失败（已忽略）", exc_info=True)
    return True
