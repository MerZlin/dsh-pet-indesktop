# -*- coding: utf-8 -*-
"""P6：任务账本的**只读清单**——`todo_write` 一直在写账本，用户在这里看得见它。

**要解决的问题**：`pet/assistant/plan.py` 交付的任务账本数据齐全（12 条上限、状态、
原子写、fail-soft），但它对用户只以"一行活动播报 + 回合开场注入"的形式存在——那行字
随这一轮的步骤行走，回合结束就只剩"账本更新完"，用户看不到**清单本身**。这一层只做
"看见"和"展开/收起"，**不新增任何状态**：条目、状态、备注全部来自磁盘上那一份账本
（:func:`pet.assistant.plan.load_items` 读的正是 `todo_write` 写下的那条记录）。

**结构（2026-11-21 视觉重做，Kimi Code 实截图口径）**：

```
┌──────────────────────────────────────────────┐
│ ◉ 当前进度                        完成 1/3  ⌄ │ ← 标题行（14/500）+ 真实计数（12）
│ ● 读一遍项目笔记里的三条待办                  │ ← 每行只有状态图形 + 正文（14）
│ ◉ 补齐验收清单                                │
│ ○ 约一次复盘                                  │
└──────────────────────────────────────────────┘
```

四条纪律：**标题在上、列表在下**；计数是**真实完成数/总数**（含超出行数的条目）；
折叠时标题行中间保留当前项 / 当前动作，完整说明仍在 tooltip / 可访问描述里；
**行内不写状态文字**——状态由自绘图形表达（`activity_dock.StatusGlyph`），屏上不再出现
`✓ 完成 ·` 这种调试句式。

**为什么单独一个模块**：`pet/assistant/panel.py` 已经 8100+ 行且带着行预算。清单的排版、
逐行图形、标题行的计数、"还有 N 项"的门槛、三态（空/正常/超多）的判断全部落在这里；
面板只做两件事——建一次 + 交给活动坞的 `todo` 槽，刷新走一处 `apply()`。

**挂在哪里**：清单与子任务、后台服务共用输入栏上方的活动坞
（`pet/assistant/activity_dock.py`），**不进正文消息流**——这三样都是"现在正在发生
什么"，不是助手说过的话。坞为空格藏着，`apply()` 把控件显出来后坞自己出现。

**四条视觉纪律**：

1. **无阴影、无动画**：状态换了就换图形与文字属性，没有 `QGraphicsDropShadowEffect`
   （挂上去=任何子控件重绘都重渲整棵子树），也没有 `QPropertyAnimation` / `QTimer`。
2. **只取既有令牌**：色值/字号/圆角全部来自 `theme`（QSS 里只用 `__TOKEN__` 占位符），
   字号不小于 12px。
3. **不喧宾夺主**：账本为空/读不到时**整个控件收起**，一个像素都不占。
4. **默认收起**：清单是"我要看一眼"的东西，不是常驻看板；账本变空之后展开态一起复位。

**三态（都有用例钉住）**：

* **空账本 / 坏账本 / 读不到**：安静收起——没有"暂无待办"这种占位文案，也不抛异常
  （账本读取本身已是 fail-soft，这里再兜一层：`apply()` 绝不因为畸形条目而抛）。
* **正常**：标题行（`当前进度` + `完成 N/M`）+ 展开后的逐行清单；tooltip 里是
  `plan.detail_line` 那一份长描述（与活动播报同一份口径）。
* **超多**：最多画 :data:`MAX_VIEW_ROWS` 行，多出来的折成一句「还有 N 项未显示」——
  绝不把控件撑成一面墙，也不静默吃掉条目（如实计数）。正文高度另有
  :data:`MAX_BODY_HEIGHT` 封顶：够不着的那几行用滚动条翻，**不拿窗口的最小高度换清单长度**
  （理由与实测见那个常量的注释）。

**成本**：`apply()` 先算签名（行 + 隐藏数），没变就**一次控件操作都不做**；所以"每来
一条播报行就重算一次清单"在常态下只是一次小 JSON 读 + 一次元组比较。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import plan
from . import theme
from .activity_dock import (
    STATE_DONE,
    STATE_PENDING,
    STATE_RUNNING,
    ActivityHeader,
    StatusGlyph,
)

#: QSS 里认的 objectName（`assistant_styles.qss` 的「任务账本」段按它们取样式）。
PANEL_OBJECT = "assistant-todo-view"
BODY_OBJECT = "assistant-todo-body"
SCROLL_OBJECT = "assistant-todo-scroll"
ROWS_OBJECT = "assistant-todo-rows"
ROW_OBJECT = "assistant-todo-row"
TEXT_OBJECT = "assistant-todo-text"
MORE_OBJECT = "assistant-todo-more"

#: 标题行那四个字：它必须一眼看出"这一块是进度"，而不是又一行状态播报。
HEADER_TITLE = "当前进度"

#: 状态 → 图形状态。`plan` 只有三态，图形有五种：进行中的项画"圆环 + 中心点"，
#: 完成的画"实心 + 对勾"，待办的画细圆环。
STATUS_GLYPHS = {
    plan.STATUS_PENDING: STATE_PENDING,
    plan.STATUS_IN_PROGRESS: STATE_RUNNING,
    plan.STATUS_DONE: STATE_DONE,
}

#: 一次最多画几行；多出来的折成一句「还有 N 项未显示」。取账本自己的上限：
#: `todo_write` 最多写 12 条，所以正常路径永远画得全，只有磁盘被手改成更多条时
#: 才会用到这条门槛（那时如实说还有几项）。
MAX_VIEW_ROWS = plan.MAX_ITEMS

#: 清单正文的高度上限（px）。**这不是美学数字，是布局约束的实测值**：
#: 底栏（= 活动坞 + 状态行 + 输入区）越长，页的最小高度越高；底栏再长 131px，
#: 860×580 那档窗口就顶不回去了（实测 12 条全展开时窗口被撑到 711px，
#: `theme.WINDOW_MINIMUM` 失效）。所以正文装进一个有上限的滚动区：
#: 6 行（22px/行）看得见，更多的用那 8px 细滚动条翻——**不拿窗口尺寸换清单长度**。
MAX_BODY_HEIGHT = 132

#: 行内状态图形与正文之间的间隙（与卡片内的 8px 节奏同一个数）
ROW_GAP_X = 8

#: 单行正文的最小行高（14px 字号）与行间距；`_refit_scroll` 按它们和真实换行高度
#: 相加得到正文该有多高（行间距必须与 `_body_layout.setSpacing` 是同一个数）。
ROW_MIN_HEIGHT = 20
ROW_GAP = 6


# ---------------------------------------------------------------- 纯函数
def status_label(status) -> str:
    """状态 → 人话（`待办` / `进行中` / `完成`）；未知状态给原值（空就是空串）。"""
    value = str(status or "")
    return plan.STATUS_LABELS.get(value, value)


def glyph_state(status) -> str:
    """账本状态 → 图形状态（未知状态按待办画：不猜它是成功还是失败）。"""
    return STATUS_GLYPHS.get(str(status or ""), STATE_PENDING)


def _row_of(item) -> tuple[str, str] | None:
    """一条账本条目 → ``(状态, 正文)``；读不成就不画这一行（绝不抛）。

    账本读侧（`load_items`）已经按白名单清洗过一遍，这里再判一次是因为 `apply()` 是
    公开入口：任何调用方（测试、探针、将来的第二个落点）递进来的畸形条目都只影响
    "这一行画不画"，不许把界面炸掉。
    """
    if not isinstance(item, dict):
        return None
    status = item.get("status")
    if not isinstance(status, str) or status not in plan.STATUSES:
        return None
    text = " ".join(str(item.get("text") or "").split())
    if not text:
        return None
    return status, text


def _valid_rows(items) -> list[tuple[str, str]]:
    """账本里所有能画的 ``(状态, 正文)`` 行（不截断：计数必须数全，不数看得见的）。"""
    rows: list[tuple[str, str]] = []
    for item in items or ():
        row = _row_of(item)
        if row is not None:
            rows.append(row)
    return rows


def visible_rows(items) -> tuple[list[tuple[str, str]], int]:
    """``(要画的 (状态, 正文) 行, 没画出来的条数)``。

    顺序就是账本顺序（模型写的顺序 = 执行顺序）：不按状态重排——重排会让做完的往下沉，
    用户每次刷新都要重新找自己刚看的那一项。
    """
    rows = _valid_rows(items)
    return rows[:MAX_VIEW_ROWS], max(0, len(rows) - MAX_VIEW_ROWS)


def status_counts(items) -> dict[str, int]:
    """按状态数**全部合法条目**（不是只数屏幕上画出来的那几行）。"""
    rows = _valid_rows(items)
    result = {"total": len(rows), plan.STATUS_PENDING: 0,
              plan.STATUS_IN_PROGRESS: 0, plan.STATUS_DONE: 0}
    for status, _text in rows:
        result[status] = result.get(status, 0) + 1
    return result


def progress_counts(items) -> tuple[int, int]:
    """``(完成数, 总数)``——标题行右侧那个计数的**唯一来源**（读的是同一份账本）。"""
    counts = status_counts(items)
    return counts[plan.STATUS_DONE], counts["total"]


def progress_text(items) -> str:
    """标题行右侧那一段字；空账本 → 空串。"""
    done, total = progress_counts(items)
    return f"完成 {done}/{total}" if total else ""


def header_state(items) -> str:
    """标题行左边那颗图形：进行中 → 待办 → 完成的优先级（一眼看出这一份清单在动）。"""
    rows = _valid_rows(items)
    states = [status for status, _text in rows]
    if plan.STATUS_IN_PROGRESS in states:
        return STATE_RUNNING
    if plan.STATUS_PENDING in states:
        return STATE_PENDING
    if states:
        return STATE_DONE
    return STATE_PENDING


def current_text(items) -> str:
    """折叠时留在标题行中间的**当前项 / 当前动作**（完整清单里优先进行中项）。"""
    rows = _valid_rows(items)
    if not rows:
        return ""
    for status, text in rows:
        if status == plan.STATUS_IN_PROGRESS:
            return f"进行中「{text}」"
    for status, text in rows:
        if status == plan.STATUS_PENDING:
            return f"待办「{text}」"
    return "全部完成"


def summary_text(items) -> str:
    """tooltip / 可访问描述那一整句（**不上屏**：标题行只放标题 + 计数）。

    计数与"进行中「…」"的措辞直接取 :func:`plan.detail_line`——活动播报行用的是同一份
    口径，两处不同就是"同一件事在屏上被说成两句不同的话"。
    """
    rows = _valid_rows(items)
    if not rows:
        return ""
    normalized = [{"text": text, "status": status} for status, text in rows]
    return f"{HEADER_TITLE} · {plan.detail_line(normalized)}"


def hidden_line(hidden) -> str:
    """超出门槛时那一句；没有隐藏项 → 空串（那一行不占位）。"""
    count = int(hidden or 0)
    return f"还有 {count} 项未显示" if count > 0 else ""


# ---------------------------------------------------------------- 控件
class PlanTodoView(QFrame):
    """活动坞（`todo` 槽）里的**当前进度**：标题行在上、清单在下。

    它不持有一份"我记得的账本"：每次 `apply()` 都按传进来的条目重画，所以"磁盘上
    有什么"和"屏上写着什么"永远是同一件事（模型下一次 `todo_write` 覆盖整份清单时，
    界面跟着变——那正是这个控件的用途）。

    展开态是这个控件唯一的内部状态，而且**不落盘**：它是一次阅读姿势，不是一个偏好。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName(PANEL_OBJECT)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.ACTIVITY_GAP)

        # 标题行在上（用户口径：标题"当前进度 1/5"在顶部，列表在标题下）。
        self.header = ActivityHeader(HEADER_TITLE, self)
        self.header.clicked.connect(lambda _checked=False: self.toggle())
        layout.addWidget(self.header)

        # 清单在标题下面直接铺在卡面上（不是第二层色块）；正文装在**有高度上限**的
        # 滚动区里（上限的理由见 `MAX_BODY_HEIGHT`）。
        self.body = QWidget(self)
        self.body.setObjectName(BODY_OBJECT)
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 2)
        body_layout.setSpacing(0)
        self._scroll = QScrollArea(self.body)
        self._scroll.setObjectName(SCROLL_OBJECT)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._scroll.installEventFilter(self)
        # 卡面是白底：滚动区与它的视口都必须透明，否则会多出一块浅灰面。
        self._scroll.viewport().setAutoFillBackground(False)
        self._rows_host = QWidget(self._scroll)
        self._rows_host.setObjectName(ROWS_OBJECT)
        self._rows_host.setAutoFillBackground(False)
        self._rows_host.setSizePolicy(QSizePolicy.Policy.Expanding,
                                      QSizePolicy.Policy.Maximum)
        self._body_layout = QVBoxLayout(self._rows_host)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(ROW_GAP)
        self._scroll.setWidget(self._rows_host)
        body_layout.addWidget(self._scroll)
        layout.addWidget(self.body)
        self.body.hide()

        #: 「还有 N 项未显示」那一句（永远排在清单最末一行；没有隐藏项时收起）
        self._more = QLabel("", self._rows_host)
        self._more.setObjectName(MORE_OBJECT)
        self._more.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.Normal))
        self._more.setTextFormat(Qt.TextFormat.PlainText)
        self._more.hide()
        self._body_layout.addWidget(self._more)
        # 行在「还有 N 项」之前、末尾一段弹性吃掉多余高度（否则滚动区被拉高时行会被
        # 均匀撑开，看起来像一堆空行）。
        self._body_layout.addStretch(1)

        #: 逐行控件池 `(行容器, 图形, 正文列)`；重建时逐条回收，池子长度 = 上一次要画的行数
        self._rows: list[tuple[QWidget, StatusGlyph, QLabel]] = []
        #: 上一次画上去的签名 `(行, 隐藏数, 版本)`；没变就一次控件操作都不做。
        self._signature: tuple | None = ()
        #: tooltip / 可访问描述那一段字（`apply()` 算一次，展开/收起时不再重算账本）
        self._summary = ""
        #: 全部合法条目的真实计数（含超出 `MAX_VIEW_ROWS` 没画出来的行）。
        self._counts: tuple[int, int] = (0, 0)
        self._status_counts: dict[str, int] = {
            "total": 0, plan.STATUS_PENDING: 0,
            plan.STATUS_IN_PROGRESS: 0, plan.STATUS_DONE: 0}
        #: 折叠时留在标题行里的当前项 / 当前动作。
        self._current = ""
        #: 清单对应的**计划版本**（`planRevision.revision`；0 = 引擎没报过，老会话就是这样）。
        #: 它不是说"完成到第几项"，只是"这一份清单是哪一版"——版本与进度各说各的。
        self._revision = 0
        self._expanded = False

        self.setVisible(False)

    # ---- 读 -------------------------------------------------------------
    def signature(self) -> tuple | None:
        """上一次画上去的签名（测试/探针读事实，不读控件内部）。"""
        return self._signature

    def has_ledger(self) -> bool:
        """屏上现在有没有一份非空清单（False = 整个控件收起）。"""
        return bool(self._signature and self._signature[0])

    def is_expanded(self) -> bool:
        return bool(self._expanded)

    def is_body_visible(self) -> bool:
        """清单正文此刻是不是真的显示着（收起 / 空账本时是 False）。"""
        return not self.body.isHidden()

    def header_title(self) -> str:
        """标题行那几个字（固定是 `当前进度`）。"""
        return self.header.title_text()

    def progress_text(self) -> str:
        """标题行右侧那一段（`完成 1/3`）；空账本是空串。"""
        return self.header.meta_text()

    def counts(self) -> tuple[int, int]:
        """这份清单的 ``(完成数, 总数)``：数全部合法条目，不是只数画出来的行。"""
        return self._counts

    def status_counts(self) -> dict[str, int]:
        """按状态的计数（``total`` / 待办 / 进行中 / 完成），全部合法条目都算。"""
        return dict(self._status_counts)

    def current_text(self) -> str:
        """折叠时标题行中间保留的当前项 / 当前动作。"""
        return self._current

    def summary(self) -> str:
        """tooltip / 可访问描述那一句（含进行中项与全部计数；**不上屏**）。"""
        return self._summary

    def row_texts(self) -> list[str]:
        """逐行文案（= 条目正文本身，**不带状态文字**）；收起时仍可读到。"""
        rows = self._signature[0] if self._signature else ()
        return [text for _status, text in rows]

    def rendered_row_texts(self) -> list[str]:
        """逐行**画在屏上**的那段字（读控件本身，不读账本模型：两者不同就说明行里多写了东西）。"""
        return [body.text() for _holder, _glyph, body in self._rows]

    def row_states(self) -> list[str]:
        """逐行的账本状态（`pending` / `in_progress` / `done`）。"""
        rows = self._signature[0] if self._signature else ()
        return [status for status, _text in rows]

    def glyph_states(self) -> list[str]:
        """逐行**画出来的**图形状态（与 `row_states` 一一对应）。"""
        return [glyph.state() for _holder, glyph, _body in self._rows]

    def header_state(self) -> str:
        return self.header.glyph_state()

    def row_count(self) -> int:
        """清单里画出来的条目行数（不含「还有 N 项未显示」那一句）。"""
        return len(self._rows)

    def more_text(self) -> str:
        """超出门槛时的补充说明；没有就是空串。"""
        return self._more.text()

    def revision(self) -> int:
        """这一份清单对应的计划版本（`planRevision.revision`；0 = 引擎没报过）。"""
        return int(self._revision)

    # ---- 画 -------------------------------------------------------------
    def apply(self, items, revision=0) -> bool:
        """按账本重画；签名没变就返回 ``False``（一次控件操作都不做）。

        空清单 = 安静收起（没有占位文案）；条目变多/变少/换状态都只重画变化的那些行。

        ``revision`` 是**引擎报的计划版本**（`receipt.planRevision.revision`，Astra §4）：
        只进悬停/无障碍描述，不改「完成 N/M」——那份计数只能来自计划条目本身。
        0 = 老引擎没报过（旧行为逐字不变）。
        """
        rows, hidden = visible_rows(items)
        version = max(0, int(revision or 0))
        signature = (tuple(rows), int(hidden), version)
        if signature == self._signature:
            return False
        self._signature = signature
        self._revision = version
        self._summary = summary_text(items) if rows else ""
        self._counts = progress_counts(items) if rows else (0, 0)
        self._status_counts = status_counts(items) if rows else {
            "total": 0, plan.STATUS_PENDING: 0,
            plan.STATUS_IN_PROGRESS: 0, plan.STATUS_DONE: 0}
        self._current = current_text(items) if rows else ""

        empty = not rows
        if empty:
            # 账本空了：展开态一起复位，下一次有账本时回到收起态（不记上一次的姿势）。
            self._expanded = False
        self._sync_rows(rows, hidden)
        self._sync_header(items if rows else ())
        self._sync_body()
        self.setVisible(not empty)
        return True

    def set_expanded(self, expanded: bool) -> bool:
        """展开/收起清单；返回"界面真的变了"（没有账本时永远收起）。"""
        wanted = bool(expanded) and self.has_ledger()
        if wanted == self._expanded:
            return False
        self._expanded = wanted
        self._sync_body()
        return True

    def toggle(self) -> bool:
        """标题行被点：展开 ⇄ 收起。"""
        return self.set_expanded(not self._expanded)

    # ---- 内部 -----------------------------------------------------------
    def _sync_header(self, items) -> None:
        """标题行：图形 + `当前进度` + 真实计数；长描述只进 tooltip / 可访问描述。"""
        state = header_state(items)
        self.header.set_glyph(state)
        done, total = self._counts
        self.header.set_meta(f"完成 {done}/{total}" if total else "")
        # 计划版本进 tooltip：它是引擎报的（`planRevision`），不是从正文里数的；
        # 没报过（0 = 老引擎/老会话）就一个字都不加，旧文案逐字不变。
        version = f"计划 rev {self._revision}" if self._revision else ""
        # 当前项在折叠标题行里会按宽度省略；完整原文也留在 tooltip / 可访问描述里。
        current = "" if self._expanded else self._current
        head = "\n".join(filter(None, (self._summary, current, version)))
        self.header.setToolTip(
            (head + ("\n\n" if head else ""))
            + ("收起清单" if self._expanded else "展开清单"))
        self.header.setAccessibleName(
            " ".join(filter(None, (HEADER_TITLE, f"完成 {done}/{total}" if total else ""))))
        self.header.setAccessibleDescription(head)

    def _sync_body(self) -> None:
        """正文显隐 + 展开标记 + 折叠时的当前项（标题行的三角由 `ActivityHeader` 自绘）。"""
        visible = bool(self._summary) and self._expanded
        self.header.set_expanded(visible)
        # 展开时逐行清单已经摆出当前项；折叠时才把当前项 / 当前动作留在标题行中间。
        self.header.set_current("" if visible else self._current)
        self.body.setVisible(visible)
        if visible:
            self._refit_scroll()

    def _sync_rows(self, rows, hidden: int) -> None:
        """行控件的**池子**：行数没变就只改字，变了才增删控件。"""
        while len(self._rows) > len(rows):
            holder, glyph, body = self._rows.pop()
            self._body_layout.removeWidget(holder)
            holder.setParent(None)
            holder.deleteLater()
            glyph.deleteLater()
            body.deleteLater()
        for position, (status, text) in enumerate(rows):
            if position >= len(self._rows):
                self._rows.append(self._make_row())
            _holder, glyph, body = self._rows[position]
            glyph.set_state(glyph_state(status))
            body.setText(text)
            body.setProperty("status", status)
            style = body.style()
            if style is not None:
                style.unpolish(body)
                style.polish(body)
        self._more.setText(hidden_line(hidden))
        self._more.setVisible(bool(hidden))
        self._refit_scroll()

    def _refit_scroll(self) -> None:
        """按内容高度给正文定高，再用 `MAX_BODY_HEIGHT` 封顶（滚动条只在超出时出现）。

        高度**自己算**（每行正文的 `heightForWidth` + 行距），不等 Qt 的 sizeHint：布局
        是惰性的，刚加进来的行还没走布局，`sizeHint()` 会返回上一轮的旧值（实测 12 行
        时读到 3 行的 80px，于是正文卡在 3 行高、只剩滚动条）。`heightForWidth` 只依赖
        "文字 + 宽度"，所以同一帧里算出来的就是这一刻该有的高度。滚动区的 Resize 事件
        也调这里（`eventFilter`）：宽度变了换行就变。
        """
        width = self._scroll.viewport().width()
        if width <= 1:
            width = max(1, self.width())
        text_width = max(40, width - StatusGlyph.SIZE - ROW_GAP_X)
        total = 0
        for _holder, _glyph, body in self._rows:
            need = body.heightForWidth(text_width)
            if need <= 0:
                need = body.sizeHint().height()
            total += max(ROW_MIN_HEIGHT, int(need)) + ROW_GAP
        if not self._more.isHidden():
            total += ROW_MIN_HEIGHT + ROW_GAP
        if total:
            total -= ROW_GAP  # 最后一行之后没有行距
        wanted = max(1, min(total, int(MAX_BODY_HEIGHT)))
        if self._scroll.height() != wanted:
            self._scroll.setFixedHeight(wanted)
            # 正文高度变了要**往上**说一声：视图自己的 sizeHint 因此重算，坞与底栏才会
            # 跟着收。少了这一句，展开那一帧按未布局的窄宽度算出来的大高度会留在卡上，
            # 卡片底下白出一片（实测 156 vs 106）。
            self._scroll.updateGeometry()
            self.body.updateGeometry()
            self.updateGeometry()

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        """滚动区**自己**尺寸变了就重算正文高度（宽度变了换行就变）。

        为什么不挂本控件的 `resizeEvent`：它比子控件的重新布局**先**发生，那一刻滚动区
        的视口还是旧宽度，按旧宽度算出来的行高是错的（实测首帧 3 行被算成 132px）。
        滚动区的 Resize 就是"宽度已经定了"的那一刻。
        """
        if obj is self._scroll and event.type() == QEvent.Type.Resize:
            self._refit_scroll()
        return False

    def _make_row(self) -> tuple[QWidget, StatusGlyph, QLabel]:
        """新建一行（状态图形 + 正文），插在「还有 N 项」那句**之前**。"""
        holder = QWidget(self._rows_host)
        holder.setObjectName(ROW_OBJECT)
        line = QHBoxLayout(holder)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(ROW_GAP_X)
        glyph = StatusGlyph(STATE_PENDING, holder)
        # 圆点占一整行的高度（图形在格子里居中）：多行条目也只在**第一行**中间，
        # 不会跟着整块文字往下漂。
        glyph.setFixedSize(StatusGlyph.SIZE, ROW_MIN_HEIGHT)
        body = QLabel("", holder)
        body.setObjectName(TEXT_OBJECT)
        body.setFont(theme.sans_font(theme.BODY_PX))
        body.setTextFormat(Qt.TextFormat.PlainText)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        line.addWidget(glyph, 0, Qt.AlignmentFlag.AlignTop)
        line.addWidget(body, 1)
        # 行不参与"分掉多余高度"：滚动区按内容高度取高（上限另算），行被拉长只会变成
        # 一条一条的空隙。`Maximum` = 可以缩、但不许超过自己的 sizeHint。
        holder.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        # 行按自己的序号插在「还有 N 项」与末尾弹性之前（`len(self._rows)` 是 append
        # 之前的长度，正好等于这一行要占的位置）。
        self._body_layout.insertWidget(len(self._rows), holder)
        return holder, glyph, body


__all__ = [
    "BODY_OBJECT",
    "HEADER_TITLE",
    "MAX_BODY_HEIGHT",
    "MAX_VIEW_ROWS",
    "MORE_OBJECT",
    "PANEL_OBJECT",
    "PlanTodoView",
    "ROWS_OBJECT",
    "ROW_GAP",
    "ROW_GAP_X",
    "ROW_MIN_HEIGHT",
    "ROW_OBJECT",
    "SCROLL_OBJECT",
    "STATUS_GLYPHS",
    "TEXT_OBJECT",
    "current_text",
    "glyph_state",
    "header_state",
    "hidden_line",
    "progress_counts",
    "progress_text",
    "status_counts",
    "status_label",
    "summary_text",
    "visible_rows",
]
