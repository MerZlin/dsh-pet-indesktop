# -*- coding: utf-8 -*-
"""「新建定时任务」这一格的输入面：一个时刻 + 一句话 → 调度器认的 draft。

**这一格不是第二条创建路径**（2026-12-05，45 完整性审计 R1：设置页那行写「开关、增删与
暂停都在『定时任务』面板里」，面板却只有管理，没有"增"）。所以本模块只做两件事：

1. 把用户的两次输入翻成 `model.build_task` 认的 draft（`new_task_draft`）；
2. 提供那两格的对话框（`NewTaskDialog`）。

校验、凭据闸、确定性确认卡、落盘、审计、重排**全在** `SchedulerService.create_task` 上，
这里既不多写一个字节的文件，也不多排一张表。所以本模块零 I/O、零 timer：它连调度器都不
认识，`panel.py` 才是把 draft 送出去的那一层。

只造**提醒类**任务（`policy.ACTION_NOTIFY`）：周期、条件、工具/执行动作不是"再放几个控
件"，而是换一件事——那属于对话里的模型或目标页的判定层，这一格不猜。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from PySide6.QtCore import QDateTime
from PySide6.QtWidgets import (
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QVBoxLayout,
)

from . import model, policy, timeline
from ..catalog import DEFAULT_CHARACTER

__all__ = [
    "DEFAULT_LEAD_MIN",
    "FAILED_CODE",
    "NewTaskDialog",
    "REFUSALS",
    "new_task_draft",
    "refusal_text",
]

#: 默认给多久之后：用户点这一下的意思几乎总是"等一下提醒我"，而 5 分钟既不会落在
#: `model.MIN_LEAD_S` 的拒绝区里，也不像"现在"。
DEFAULT_LEAD_MIN = 5

#: 面板这一格能撞上的拒绝码 → 一句话（可行动，不承诺重试）。**只有**面板撞得上的那几个；
#: 其余码走兜底那句"没能创建（码）"，不编一句到此一游的安慰话。
#:
#: 与 `goal_schedule._REFUSALS`（目标页那一面）、`scheduler.tools._HINTS`（给模型看的那
#: 一面）措辞不同不是重复实现：三处服务三个读者，同一句文案被三个读者共用时，改一个人的
#: 口气就会改坏另外两个。真正不许分叉的是**原因码集合**，那只有 `model.REJECT_CODES` 一份。
REFUSALS = {
    model.REJECT_DENIED_DISABLED: "定时任务总开关是关着的：先勾上「启用定时任务」。",
    model.REJECT_SCHEMA_INVALID: "这条任务没通过校验（时刻或内容不合规），改一下再试。",
    model.REJECT_TIME_IN_PAST: (
        f"这个时刻已经过去或太近：至少要比现在晚 {model.MIN_LEAD_S} 秒。"
    ),
    model.REJECT_LIMIT_EXCEEDED: f"定时任务已到上限 {model.MAX_TASKS} 条，先取消不用的。",
    model.REJECT_NO_SURFACE: "现在没有能显示确认卡的窗口，所以没有创建。",
    model.REJECT_DENIED_BY_USER: "你在确认卡上取消了，没有创建。",
    model.REJECT_STORE_BLOCKED: "没能写进磁盘，请检查磁盘空间或权限。",
}

#: 面板自己的失败标记（**不是**调度器的拒绝码）：创建过程抛了异常。刻意与
#: `model.REJECT_CODES` 不重名——兜底那句"没能创建（码）"不许把内部异常说成一个原因码。
FAILED_CODE = "panel_create_failed"

#: 上面那个标记（以及"没建成又没给码"这种不该发生的形态）的一句话。
FAILED_TEXT = "创建时出了错，任务没有建。"


def new_task_draft(text, moment, *, character: str = DEFAULT_CHARACTER) -> dict:
    """「一句话 + 一个时刻」→ `model.build_task` 认的 draft。

    校验一个都不在本地做：缺字段、时刻太近都由 `create_task` → `build_task` 判，面板只把
    原因码翻成一句话给用户看（一份校验，不两处各判一遍）。

    `character` 是任务**归属**（决定到点把记忆写进谁的文件）：面板是进程级命令面，手上
    没有"当前对话身份"，所以取目录里的默认角色 id。归属是身份判据不是参数，面板也不许
    让用户在这一格里选一个。
    """
    body = str(text or "").strip()
    return {
        "title": body,
        "kind": timeline.KIND_AT,
        "schedule": {"at_utc": timeline.format_iso_utc(moment)},
        "action": {"class": policy.ACTION_NOTIFY, "text": body},
        "character": str(character or ""),
    }


def refusal_text(code) -> str:
    """一次没建成的结果 → 一句话。空码/未知码都兜底成一句实话，不吞掉原因。"""
    body = str(code or "")
    if not body or body == FAILED_CODE:
        return FAILED_TEXT
    return REFUSALS.get(body, f"没能创建（{body}）。")


class NewTaskDialog(QDialog):
    """最小的「新建定时任务」：一个时刻 + 一句话。

    两格就是全部。时刻按**秒**取（`toSecsSinceEpoch`），不走 `QDateTime.toPython()` 的
    本地/无时区歧义：这条时间要原样落进 `scheduler-tasks*.json`。
    """

    def __init__(self, parent=None, *, default_moment: datetime | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("schedulerNewTaskDialog")
        self.setWindowTitle("新建定时任务")
        self.setModal(True)
        moment = default_moment or (
            datetime.now(timezone.utc) + timedelta(minutes=DEFAULT_LEAD_MIN)
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        layout.addWidget(QLabel("什么时候提醒", self))
        self.time_edit = QDateTimeEdit(self)
        self.time_edit.setObjectName("schedulerNewTaskTime")
        self.time_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.time_edit.setCalendarPopup(True)
        self.time_edit.setDateTime(
            QDateTime.fromSecsSinceEpoch(int(timeline.as_utc(moment).timestamp()))
        )
        layout.addWidget(self.time_edit)

        layout.addWidget(QLabel("提醒什么（一句话）", self))
        self.text_edit = QLineEdit(self)
        self.text_edit.setObjectName("schedulerNewTaskText")
        # 上限取调度器自己的常量：输入框允许写下的字数必须能过 `build_task`，否则用户
        # 打完一句 300 字的话才被告知"格式不合法"。
        self.text_edit.setMaxLength(model.MAX_NOTIFY_TEXT_CHARS)
        layout.addWidget(self.text_edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        self.create_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.create_button.setText("创建")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        # 空白内容不许提交：`build_task` 会拒 `schema_invalid`，但没必要让用户先点一次
        # 才被告知"你没写要提醒什么"。
        self.create_button.setEnabled(False)
        self.text_edit.textChanged.connect(self._on_text_changed)
        self.setMinimumWidth(360)

    def _on_text_changed(self, text) -> None:
        self.create_button.setEnabled(bool(str(text or "").strip()))

    # ---- 取值 ------------------------------------------------------------

    def moment(self) -> datetime:
        return datetime.fromtimestamp(
            int(self.time_edit.dateTime().toSecsSinceEpoch()), timezone.utc
        )

    def text(self) -> str:
        return self.text_edit.text().strip()

    def draft(self) -> dict:
        return new_task_draft(self.text(), self.moment())
