# -*- coding: utf-8 -*-
"""任务中心的活动任务区（D3 接线批）：`JobRegistry` 已经有数据，这里让它**看得见**。

内核（`pet/assistant/jobs.py`）上一批交付了注册表、属主隔离、终态不可变与侧车持久化，
但界面对它**零引用**——用户在「任务记录」页看不到这一轮在跑什么，也没有一个能停的
入口。本模块只做三件事：

1. **一行摘要**：`正在跑 · N 个任务`（没有活动任务时**整块 `hide()`**，不写"暂无任务"
   这种占位——空占位比没有更吵）；
2. **逐行活动任务**：标题 + 「状态 · 开始时间 · 进度/当前步骤」+ 一枚「停止」；
3. **停止走既有入口**：这个按钮不直接碰注册表，它调**面板注入的回调**
   （面板那边是 `stop_message`——同一轮的唯一停止入口，不绕过执行器）。
   本模块因此没有第二套取消语义。

**它不是轮询**：`apply(jobs)` 由面板在"注册表说有变化"的那一刻调用（内核的
`on_change` 每次状态变化都推一份快照），没有常驻定时器、没有后台线程。活动区只画
**活动**任务（`queued` / `running`）——终态由"从这块里消失"表达，历史那一半仍由
`task_log.load_day` 按既有路径刷新。

**视觉**：零新色值。状态用字说话（`排队中` / `运行中`），不用圆点动画；行内没有底色，
悬停才给一层既有 `PRIMARY_SOFT`；字号全部 ≥ 12（标题 13/600，其余 12）。中文与
「会面与书页」那一套一致：只有发丝线、没有卡片盒子、没有动画。
"""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import jobs as jobs_mod
from . import terminal_report
from . import theme
from .status_words import status_word

#: QSS 里认的 objectName（`assistant_styles.qss` 的「任务中心」段按它们取样式）。
QSS_OBJECTS = (
    "assistant-jobs-strip",
    "assistant-jobs-head",
    "assistant-jobs-row",
    "assistant-jobs-state",
    "assistant-jobs-title",
    "assistant-jobs-meta",
    "assistant-jobs-stop",
    # H0-W5b④：「需要你核对」那一段（状态未知的任务 + 四个处置动作）
    "assistant-unconfirmed-strip",
    "assistant-unconfirmed-head",
    "assistant-unconfirmed-row",
    "assistant-unconfirmed-actions",
    "assistant-unconfirmed-action",
)

#: 状态 → 用户看得懂的两个字。未知状态原样显示（不猜）。
#:
#: 第五态（`delivered_unverified`）不是两个字：它说的是"已答复，未独立核验"，而那
#: 句话只有一个出处（`terminal_report`）。这里从那个常量派生，免得卡片与状态行
#: 各写一遍、改一处漏一处。
STATUS_LABELS = {
    jobs_mod.STATUS_QUEUED: status_word(jobs_mod.STATUS_QUEUED),
    jobs_mod.STATUS_RUNNING: status_word(jobs_mod.STATUS_RUNNING),
    # H0-F06 的下游：断链之后结果未知。既不是「运行中」（假忙），也不是「失败」
    # （替未知下结论）——用户在任务记录里看到的就是这三个字。
    jobs_mod.STATUS_UNCONFIRMED: status_word(jobs_mod.STATUS_UNCONFIRMED),
    jobs_mod.STATUS_DONE: status_word(jobs_mod.STATUS_DONE),
    jobs_mod.STATUS_FAILED: status_word(jobs_mod.STATUS_FAILED),
    jobs_mod.STATUS_CANCELLED: status_word(jobs_mod.STATUS_CANCELLED),
    # W30-N07：中性终止。既不是「已完成」（没有验证过），也不是「失败」（答复交付了）。
    jobs_mod.STATUS_DELIVERED_UNVERIFIED:
        terminal_report.DELIVERED_UNVERIFIED_STATE.rstrip("。"),
}

#: 进程退出时还在跑的那一条（内核载入时把它结算成 cancelled + error=interrupted）。
INTERRUPTED_TEXT = "已中断"
#: 关窗时结算的那一条（内核的 `CANCEL_OWNER_CLOSED`）。
OWNER_CLOSED_TEXT = "已取消"

#: 区块标题的前四个字 + 任务条数。
HEAD_PREFIX = "正在跑"
#: 停止按钮的文案：页头那颗是「停止这一轮」，行内这颗点明停的是这一项任务。
STOP_TEXT = "停止任务"

#: 行内间距（4 栅格）与行内边距。
ROW_PAD_X = 12
ROW_PAD_Y = 8
ROW_INNER_GAP = 8


def status_text(job) -> str:
    """状态 → 两个字。**「已中断」压过「已取消」**：用户要知道那是进程退出造成的。"""
    status = str(getattr(job, "status", "") or "")
    if status == jobs_mod.STATUS_CANCELLED:
        if str(getattr(job, "error", "") or "") == jobs_mod.INTERRUPTED:
            return INTERRUPTED_TEXT
        return STATUS_LABELS[jobs_mod.STATUS_CANCELLED]
    return STATUS_LABELS.get(status, status)


def started_text(job) -> str:
    """开始时间（本地 `HH:MM`）；还没开始就是空串（不编一个假时间出来）。"""
    raw = getattr(job, "started_at", None)
    if raw is None:
        return ""
    try:
        stamp = datetime.fromtimestamp(float(raw)).astimezone()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    return stamp.strftime("%H:%M")


def progress_text(job) -> str:
    """进度那一格：有分数就给百分比，否则给**当前步骤**（未知总数时不伪造百分比）。"""
    value = getattr(job, "progress", None)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number == number and 0.0 <= number <= 1.0:
            return f"{int(round(number * 100))}%"
    return str(getattr(job, "note", "") or "").strip()


def meta_text(job) -> str:
    """「开始时间 · 进度/当前步骤」那一行（缺什么就少一段，不补占位）。

    **不含状态**：状态在行右端自己占一格（`_JobRow.state_label`），在这一行里再说一遍
    就是同一句话写两次（真实截图自审发现：左边「运行中 · 15:26 · …」、右边还挂着一个
    「运行中」）。
    """
    parts: list[str] = []
    when = started_text(job)
    if when:
        parts.append(when)
    progress = progress_text(job)
    if progress:
        parts.append(progress)
    return " · ".join(parts)


def row_text(job) -> str:
    """一条活动任务的完整读数（标题 + 状态 + 时间/进度）：复制与读屏拿到的是全的。"""
    title = str(getattr(job, "title", "") or "").strip() or "一个任务"
    return f"{title}\n{status_text(job)} · {meta_text(job)}"


def outcome_text(job) -> str:
    """终态的一句话（回看与诊断用；活动区不画它，但它必须与状态一致）。

    三种"没做成"要分开说：失败带原因、进程退出叫「已中断」、关窗结算叫「已取消」——
    这三种在用户眼里是完全不同的事，混成一句"已取消"等于把崩溃说成用户自己按的。
    """
    status = str(getattr(job, "status", "") or "")
    if status == jobs_mod.STATUS_DONE:
        summary = str(getattr(job, "summary", "") or "").strip()
        return f"已完成：{summary}" if summary else "已完成"
    if status == jobs_mod.STATUS_DELIVERED_UNVERIFIED:
        # 第五态（W30-N07）：一句话只有一处出处。job 的 `summary` 就是同源的同一句
        # （`harness_projection._summary`），再拼一次就会在卡片上写两遍。
        return terminal_report.DELIVERED_UNVERIFIED_STATE
    if status == jobs_mod.STATUS_FAILED:
        error = str(getattr(job, "error", "") or "").strip()
        return f"失败：{error}" if error else "失败"
    if status == jobs_mod.STATUS_CANCELLED:
        if str(getattr(job, "error", "") or "") == jobs_mod.INTERRUPTED:
            return "已中断（进程退出时它还在跑）"
        reason = str(getattr(job, "cancel_reason", "") or "")
        if reason == jobs_mod.CANCEL_OWNER_CLOSED:
            return "已取消（关窗时结算）"
        return "已取消"
    return status_text(job)


def is_active(job) -> bool:
    """活动区只画这两档：排队中与运行中（终态靠"消失"表达）。

    「未确认」**不在**这里：这条区间的标题是「正在跑 · N 个任务」，而它没在跑——
    画进来就是假忙，正是 H0-F06 要修的那件事。它照样不丢：由
    :class:`UnconfirmedStrip`（「需要你核对」）画，并有四个处置动作（H0-W5b④）。
    """
    return str(getattr(job, "status", "") or "") in (
        jobs_mod.STATUS_QUEUED, jobs_mod.STATUS_RUNNING)


def is_unconfirmed(job) -> bool:
    """这条任务是不是「未确认」（断链之后结果未知，等**人**给判决）。"""
    return str(getattr(job, "status", "") or "") == jobs_mod.STATUS_UNCONFIRMED


# ---------------------------------------------------------------- 行
class _JobRow(QFrame):
    """一条活动任务：标题 / 「状态 · 开始时间 · 当前步骤」/ 「停止」。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-jobs-row")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._job_id = ""
        self._on_stop = None       # type: ignore[assignment]

        layout = QHBoxLayout(self)
        layout.setContentsMargins(ROW_PAD_X, ROW_PAD_Y, ROW_PAD_X, ROW_PAD_Y)
        layout.setSpacing(ROW_INNER_GAP)

        copy = QVBoxLayout()
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(2)
        self.title_label = QLabel("", self)
        self.title_label.setObjectName("assistant-jobs-title")
        self.title_label.setWordWrap(True)
        copy.addWidget(self.title_label)
        self.meta_label = QLabel("", self)
        self.meta_label.setObjectName("assistant-jobs-meta")
        self.meta_label.setWordWrap(True)
        self.meta_label.setTextFormat(Qt.TextFormat.PlainText)
        copy.addWidget(self.meta_label)
        layout.addLayout(copy, 1)

        self.state_label = QLabel("", self)
        self.state_label.setObjectName("assistant-jobs-state")
        self.state_label.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
        layout.addWidget(self.state_label, 0, Qt.AlignmentFlag.AlignTop)

        self.stop_button = QPushButton(STOP_TEXT, self)
        self.stop_button.setObjectName("assistant-jobs-stop")
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.setAutoDefault(False)
        self.stop_button.setDefault(False)
        self.stop_button.setAccessibleName(STOP_TEXT)
        # 与后台服务/子任务同一份确认节奏（`InlineConfirm`：3 秒内再点一次才停）。
        from .background_view import InlineConfirm

        self._stop_confirm = InlineConfirm(self.stop_button, self._request_stop)
        layout.addWidget(self.stop_button, 0, Qt.AlignmentFlag.AlignTop)

    def bind(self, job, on_stop) -> None:
        previous = self._job_id
        self._job_id = str(getattr(job, "job_id", "") or "")
        self._on_stop = on_stop
        title = str(getattr(job, "title", "") or "").strip() or "一个任务"
        self.title_label.setText(title)
        self.meta_label.setText(meta_text(job))
        self.state_label.setText(status_text(job))
        self.setProperty("status", str(getattr(job, "status", "") or ""))
        style = self.state_label.style()
        style.unpolish(self.state_label)
        style.polish(self.state_label)
        self.stop_button.setAccessibleName(f"{STOP_TEXT}「{title}」")
        self.stop_button.setToolTip(f"只停止这一项任务：{title}。请在 3 秒内再次点击确认")
        if self._job_id != previous:
            self._stop_confirm.reset()

    def job_id(self) -> str:
        return self._job_id

    def row_text(self) -> str:
        meta = self.meta_label.text()
        state = self.state_label.text()
        return f"{self.title_label.text()}\n{state} · {meta}" if meta else (
            f"{self.title_label.text()}\n{state}")

    def _request_stop(self) -> None:
        if callable(self._on_stop):
            self._on_stop(self._job_id)


# ---------------------------------------------------------------- 区块
class JobsStrip(QWidget):
    """「任务记录」页顶部的活动任务区（空 → 整块隐藏）。"""

    stop_requested = Signal(str)

    def __init__(self, parent=None, *, stop=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-jobs-strip")
        self._stop = stop if callable(stop) else None
        self._jobs: tuple = ()
        self._rows: list[_JobRow] = []
        self._pool: list[_JobRow] = []
        self.hide()
        self._build()

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        # 底部留白跟着控件走：藏起来的时候（没有活动任务）连这段间距都不占，
        # 这样"整块隐藏"才是真的零像素，而不是留一条空白带。
        layout.setContentsMargins(0, 0, 0, 12)
        layout.setSpacing(4)
        self.head_label = QLabel("", self)
        self.head_label.setObjectName("assistant-jobs-head")
        self.head_label.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
        layout.addWidget(self.head_label)
        self._rows_layout = QVBoxLayout()
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(0)
        layout.addLayout(self._rows_layout)

    # ---- 数据 ------------------------------------------------------------
    def apply(self, jobs) -> None:
        """按一份快照重画（**只认活动任务**；空 → 收起整块）。

        同一个 ``job_id`` 的行**原地续用**、不藏不重挂：进度说明每次变化都会重新推一份快照，
        若把行藏掉再挂回，停止按钮的 3 秒确认态会被这次刷新清回原样，第二下永远点不出来。
        只有换了任务（行被另一条复用）或该任务离开活动列表时才重置确认态。
        """
        active = tuple(job for job in (jobs or ()) if is_active(job))
        self._jobs = active
        if not active:
            self.head_label.setText("")
            self._clear_rows()
            self.hide()
            return
        self.head_label.setText(f"{HEAD_PREFIX} · {len(active)} 个任务")
        spare = list(self._rows)
        ordered: list[_JobRow] = []
        for job in active:
            key = str(getattr(job, "job_id", "") or "")
            row = next((candidate for candidate in spare if candidate.job_id() == key), None)
            if row is not None:
                spare.remove(row)
            elif spare:
                row = spare.pop(0)
            else:
                row = _JobRow()
                self._pool.append(row)
            row.bind(job, self._on_row_stop)
            ordered.append(row)
        for row in spare:
            self._rows_layout.removeWidget(row)
            row.hide()
        while self._rows_layout.count():
            self._rows_layout.takeAt(0)
        for row in ordered:
            self._rows_layout.addWidget(row)
            row.show()
        self._rows = ordered
        self.show()

    def _clear_rows(self) -> None:
        for row in self._rows:
            self._rows_layout.removeWidget(row)
            row.hide()
        self._rows = []

    # ---- 停止 ------------------------------------------------------------
    def _on_row_stop(self, job_id: str) -> None:
        if self.stop_job(job_id):
            self.stop_requested.emit(job_id)

    def stop(self, index: int) -> bool:
        """按序号点那一枚「停止」（测试与键盘入口）；越界或失败返回 False。"""
        try:
            row = self._rows[int(index)]
        except (IndexError, TypeError, ValueError):
            return False
        return self.stop_job(row.job_id())

    def stop_job(self, job_id: str) -> bool:
        """只允许停**这一屏看得见的**任务（看不见的一律 False，不猜、不绕道）。"""
        key = str(job_id or "")
        if not key or not any(row.job_id() == key for row in self._rows):
            return False
        if not callable(self._stop):
            return False
        try:
            return bool(self._stop(key))
        except Exception:  # noqa: BLE001 - 停止回调坏了只当没停成，不许炸页面
            return False

    # ---- 查询 ------------------------------------------------------------
    def rows(self) -> list[dict]:
        """当前画出来的行（测试与截图脚本读它，不读控件内部）。"""
        out = []
        for index, job in enumerate(self._jobs):
            out.append({
                "job_id": str(getattr(job, "job_id", "") or ""),
                "title": str(getattr(job, "title", "") or ""),
                "status": status_text(job),
                "started": started_text(job),
                "progress": progress_text(job),
                "text": row_text(job),
                "can_stop": index < len(self._rows) and callable(self._stop),
            })
        return out

    def is_empty(self) -> bool:
        return not self._jobs

    def head_text(self) -> str:
        return self.head_label.text()

    def job_ids(self) -> list[str]:
        return [str(getattr(job, "job_id", "") or "") for job in self._jobs]


# ---------------------------------------------------------------- 「需要你核对」（H0-W5b④）
#: 这一段标题的前几个字（与「正在跑」并列，但**不是**同一件事：它没在跑）。
UNCONFIRMED_HEAD_PREFIX = "需要你核对"
#: 四种处置动作（闭集）。前三个是"怎么把这一条收掉"，最后一个是不再跟它。
UNCONFIRMED_ACTIONS = ("reconnect", "done", "failed", "dismiss")
#: 动作 → 按钮文案。`reconnect` 是**先接上让真实终态结算**，不是替这一条下结论。
UNCONFIRMED_ACTION_LABELS = {
    "reconnect": "重新连接",
    "done": "做成了",
    "failed": "没做成",
    "dismiss": "放弃",
}


class _UnconfirmedRow(QFrame):
    """一条「未确认」：标题 / 「未确认 · 开始时间 · 那句话」/ 四个动作。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-unconfirmed-row")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._job_id = ""
        self._on_action = None     # type: ignore[assignment]
        self._buttons: dict = {}
        self._status = ""

        layout = QHBoxLayout(self)
        layout.setContentsMargins(ROW_PAD_X, ROW_PAD_Y, ROW_PAD_X, ROW_PAD_Y)
        layout.setSpacing(ROW_INNER_GAP)

        copy = QVBoxLayout()
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(2)
        self.title_label = QLabel("", self)
        self.title_label.setObjectName("assistant-jobs-title")
        self.title_label.setWordWrap(True)
        copy.addWidget(self.title_label)
        self.meta_label = QLabel("", self)
        self.meta_label.setObjectName("assistant-jobs-meta")
        self.meta_label.setWordWrap(True)
        self.meta_label.setTextFormat(Qt.TextFormat.PlainText)
        copy.addWidget(self.meta_label)
        layout.addLayout(copy, 1)

        actions = QWidget(self)
        actions.setObjectName("assistant-unconfirmed-actions")
        action_layout = QHBoxLayout(actions)
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(6)
        for name in UNCONFIRMED_ACTIONS:
            button = QPushButton(UNCONFIRMED_ACTION_LABELS[name], actions)
            button.setObjectName("assistant-unconfirmed-action")
            button.setProperty("action", name)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAutoDefault(False)
            button.setDefault(False)
            button.clicked.connect(lambda _checked=False, key=name: self._request(key))
            action_layout.addWidget(button)
            self._buttons[name] = button
        layout.addWidget(actions, 0, Qt.AlignmentFlag.AlignTop)

    def bind(self, job, on_action=None) -> None:
        self._job_id = str(getattr(job, "job_id", "") or "")
        self._on_action = on_action if callable(on_action) else None
        self._status = status_text(job)
        title = str(getattr(job, "title", "") or "").strip() or "一个任务"
        self.title_label.setText(title)
        self.meta_label.setText(meta_text(job))
        for name, button in self._buttons.items():
            button.setAccessibleName(f"{UNCONFIRMED_ACTION_LABELS[name]}「{title}」")
            # "重新连接"只对**当前这一轮**有意义；数据源没给判据时一律不给按
            # （按钮可见但禁用，用户看得见"有一条路"这件事，也不会按出一个假动作）。
            if name == "reconnect":
                button.setEnabled(bool(getattr(job, "reconnectable", True)))

    def job_id(self) -> str:
        return self._job_id

    def row_text(self) -> str:
        meta = self.meta_label.text()
        state = self._status
        return f"{self.title_label.text()}\n{state} · {meta}" if meta else (
            f"{self.title_label.text()}\n{state}")

    def actions(self) -> tuple:
        return tuple(self._buttons)

    def click(self, verdict: str) -> bool:
        button = self._buttons.get(str(verdict or ""))
        if button is None or not button.isEnabled():
            return False
        button.click()
        return True

    def _request(self, verdict: str) -> None:
        if callable(self._on_action):
            self._on_action(self._job_id, verdict)


class UnconfirmedStrip(QWidget):
    """「需要你核对 · N 个任务」：断链之后结果未知的那些任务 + 四条处置路。

    为什么单独一块而不是塞进 `JobsStrip`：那一块的标题是「正在跑」，而「未确认」
    **没在跑**（H0-F06）。两块挨着放，用户看到的是"有一件没核对的事"，而不是
    "有一个还在跑的任务"。

    本控件**不判结局**：它只把"用户点了哪一个动作"转成
    :attr:`resolve_requested`（`job_id, verdict`）。判决怎么落到注册表、能不能落，
    全在 `jobs.resolve_unconfirmed` / 面板那一侧。
    """

    resolve_requested = Signal(str, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-unconfirmed-strip")
        self._jobs: tuple = ()
        self._rows: list[_UnconfirmedRow] = []
        self._pool: list[_UnconfirmedRow] = []
        self.hide()
        self._build()

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 12)
        layout.setSpacing(4)
        self.head_label = QLabel("", self)
        self.head_label.setObjectName("assistant-unconfirmed-head")
        self.head_label.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
        layout.addWidget(self.head_label)
        self._rows_layout = QVBoxLayout()
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(0)
        layout.addLayout(self._rows_layout)

    # ---- 数据 ------------------------------------------------------------
    def apply(self, jobs) -> None:
        """按一份快照重画（只认「未确认」；空 → 收起整块）。"""
        pending = tuple(job for job in (jobs or ()) if is_unconfirmed(job))
        self._jobs = pending
        self._clear_rows()
        if not pending:
            self.head_label.setText("")
            self.hide()
            return
        self.head_label.setText(f"{UNCONFIRMED_HEAD_PREFIX} · {len(pending)} 个任务")
        for job in pending:
            self._append(job)
        self.show()

    def _append(self, job) -> None:
        if len(self._pool) > len(self._rows):
            row = self._pool[len(self._rows)]
        else:
            row = _UnconfirmedRow(self)
            self._pool.append(row)
        row.bind(job, self._forward)
        self._rows.append(row)
        self._rows_layout.addWidget(row)
        row.show()

    def _clear_rows(self) -> None:
        for row in self._rows:
            self._rows_layout.removeWidget(row)
            row.hide()
        self._rows = []

    # ---- 处置 ------------------------------------------------------------
    def act(self, index: int, verdict: str) -> bool:
        """按序号点那一枚动作（测试与键盘入口）；越界 / 未定义动作返回 False。"""
        try:
            row = self._rows[int(index)]
        except (IndexError, TypeError, ValueError):
            return False
        return row.click(verdict)

    def _forward(self, job_id: str, verdict: str) -> None:
        if not job_id or verdict not in UNCONFIRMED_ACTIONS:
            return
        self.resolve_requested.emit(job_id, verdict)

    def resolve_job(self, job_id: str, verdict: str) -> bool:
        """只允许处置**这一屏看得见的**任务（看不见的一律 False，不猜、不绕道）。"""
        key = str(job_id or "")
        if not key or verdict not in UNCONFIRMED_ACTIONS:
            return False
        if not any(row.job_id() == key for row in self._rows):
            return False
        self.resolve_requested.emit(key, verdict)
        return True

    # ---- 查询 ------------------------------------------------------------
    def rows(self) -> list[dict]:
        out = []
        for index, job in enumerate(self._jobs):
            row = self._rows[index] if index < len(self._rows) else None
            out.append({
                "job_id": str(getattr(job, "job_id", "") or ""),
                "title": str(getattr(job, "title", "") or ""),
                "status": status_text(job),
                "note": str(getattr(job, "note", "") or ""),
                "started": started_text(job),
                "actions": row.actions() if row is not None else (),
                "text": row.row_text() if row is not None else row_text(job),
            })
        return out

    def is_empty(self) -> bool:
        return not self._jobs

    def head_text(self) -> str:
        return self.head_label.text()

    def job_ids(self) -> list[str]:
        return [str(getattr(job, "job_id", "") or "") for job in self._jobs]


__all__ = [
    "HEAD_PREFIX", "INTERRUPTED_TEXT", "JobsStrip", "QSS_OBJECTS", "STATUS_LABELS",
    "STOP_TEXT", "UNCONFIRMED_ACTIONS", "UNCONFIRMED_ACTION_LABELS",
    "UNCONFIRMED_HEAD_PREFIX", "UnconfirmedStrip", "is_active", "is_unconfirmed",
    "meta_text", "outcome_text", "progress_text", "row_text",
    "started_text", "status_text",
]
