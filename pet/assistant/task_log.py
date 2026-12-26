# -*- coding: utf-8 -*-
"""助手任务记录：Harness 当前谱系；引擎关闭时沿用严格归属的旧审计。

活动任务仍来自面板的在途快照。两种历史源都只读，并复用同一套日期组头与行池。

排版（视觉第二版）：编辑式的清单——**按日期分组**（组头是一枚小字日期），每条是
「小字时间 + 标题 + 工具 · 结果」的三段行，行与行之间一条发丝线，没有卡片盒子。
结果用"✓ / ×"加文字（不是只靠颜色）。空态是「一句标题 + 一句说明」两层。

间距与槽位：行高 48（与 QSS 的 `min-height` 同值）/ 节距 52（`LIST_GAP` 4）/
跨天组间距 12，节距与组间距落在 4 栅格上；日期组头与行首状态图形共用同一条左轴
（`DAY_HEADER_INDENT`）；`⋯` 的槽位**常占**（`retainSizeWhenHidden`），耗时列定宽
（`DURATION_COLUMN_WIDTH`）且始终占位，所以悬停、聚焦或缺失读数时三列都不动。
"""

from __future__ import annotations

import logging
from datetime import date, datetime

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSpacerItem,
    QVBoxLayout,
    QWidget,
)

from ..chat.agent_timeline import load_day
from . import human_error, jobs_ui
from .task_records_ui import TaskRecordsUi
from . import theme
from .status_glyph import STATUS_GLYPH_STATES, StatusGlyph
from .chrome import tinted_icon
from .namespace import ASSISTANT_NAMESPACE
from .settings_rows import SETTINGS_SCROLL_SLOT, settings_scroll

log = logging.getLogger(__name__)

#: 列表说明（复审 P2：去掉"只读 / 只在本机"的术语腔，说人话）
_SUBTITLE = "这里只记录助手做过的事，都在你这台电脑上。"

#: 用户主动拒绝类的结果码（这些不算故障，行文案/配色按"已拒绝"处理）
_DENIED_CODES = frozenset({"exec_denied_by_user", "denied"})

#: 一次最多列多少条（超过就说清"只显示最近的"）。
MAX_ROWS = 60

#: 跨天时组头的写法相对"今天"这两个字。
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# ------------------------------------------------ 行/节距/槽位（4-8 栅格）
#: 行高：**有效值的所有者是 QSS**（`QFrame#assistantTaskLogRow { min-height: 56px }`，
#: 它在 polish 时覆盖 `setMinimumHeight`）。这个令牌必须与它同值，否则就是在撒谎。
#:
#: 2026-11-21 设置批：44 → **48**，与设置行同一档（`theme.SETTINGS_ROW_MIN_H`）——
#: 今天页的行高取的是"内容 + 2 × 内距"，而内容是空的。四格（时间/标题/细节/耗时）
#: 垂直居中住在 48 里，不裁字（守卫见 `tests/test_assistant_settings_unify.py`）。
TASK_ROW_HEIGHT = theme.SETTINGS_ROW_MIN_H
#: 行内左右内边距（时间列、正文、耗时列共用；日期组头也按这个缩进，见
#: `DAY_HEADER_INDENT`，所以组头与行内文字始终同一条轴）
TASK_ROW_PAD_X = 12
#: 行内上下内边距：内容在 48 里居中所需的余量（48 − 33 = 15 → 7 + 8）。
TASK_ROW_PAD_Y = 7
#: 行与行之间（body 布局的 spacing）：高密度清单，行间只留 4px
LIST_GAP = 4
#: 跨天时日期组头之前的额外留白：必须比 `LIST_GAP` 大，否则分不出组
DAY_GAP = 12
#: 日期组头的文字缩进 = 行内文字的左缘（组头今天比所有文字左伸 12px，读起来像孤字）
DAY_HEADER_INDENT = TASK_ROW_PAD_X
#: 时间列宽（右对齐的一列数字）
TIME_COLUMN_WIDTH = 48
#: 耗时列宽（右对齐、定宽）：不同行的耗时写法不同，固定列宽让摘要列右缘也对齐
DURATION_COLUMN_WIDTH = 84
#: 会话选择条与下面的历史区之间的间距
SELECTOR_GAP = 12
#: `⋯` 的槽位宽（= 按钮边长）。按钮靠 `retainSizeWhenHidden` **常占一格**：
#: 悬停/焦点时它出现，耗时列因此一个像素都不动（改前实测跳 32px）。
MENU_SLOT = theme.TAG_HEIGHT
#: 行内控件之间的间距
ROW_INNER_GAP = 8
#: 行尾那条**常占带**：右内距 + `⋯` 槽 + 它前面那道间距。耗时列因此永远停在
#: "行右缘 − 这一段"上，`⋯` 出现与否都不挪（这一段是本页右侧唯一的固定裕量）。
#:
#: 副标题那一行（副标题 + 「刷新」）要让出**同一段**，两个右缘才会落在同一条线上
#: （2026-11-26：改前「刷新」在 1187、行尾耗时在 1145，同一页里两条右缘差 42px，
#: 扫一列数字时眼睛找不到那条竖线）。
ROW_TRAILING_BAND = TASK_ROW_PAD_X + MENU_SLOT + ROW_INNER_GAP
#: 空态：标题一行 + 说明一行（两行同字号同颜色时，空态连"这是空态"都看不出来）
EMPTY_TITLE = "还没有任务记录"
EMPTY_HINT = "让助手整理文件或跑命令后，这里会留下记录。"

#: 「只看这一轮」时**真的没有**这一条会话的记录（复审 P2 2026-11-23）。旧实现会退回到
#: "最新那一条任务"，于是用户把别的会话的任务当成这一轮的证据——那不是少一条记录，
#: 是给了一份错证据。所以现在明说找不到，并且给一条回到全部记录的出口。
FOCUS_EMPTY_TITLE = "没有找到这一轮记录"
FOCUS_EMPTY_HINT = ("这一轮可能还没写进记录，或者记录已经清掉了。"
                    "点「看全部记录」可以看这台电脑上的全部记录。")
#: 焦点态那一行副标题（**不许**写"点刷新回到全部"：刷新保留筛选，回到全部是另一件事）
FOCUS_SUBTITLE = "只看这一轮所在会话的记录；点「看全部记录」回到全部。"
SHOW_ALL_LABEL = "看全部记录"
#: 读不到记录时那枚按钮（只重读这一页，不动任何数据）。
RETRY_TEXT = "重试"
EMPTY_TITLE_PX = theme.HEADER_TITLE_PX
EMPTY_SPACING = 4



_TIME_FONT_CACHE: list[QFont] = []


def _time_font() -> QFont:
    """时间列用**等宽**数字（12 号）：一列时间上下对得齐，不随数字宽度跳动。

    造一次就缓存（每次建行要两枚：时间列 + 耗时列；`QFont` 每次构造都要重新解析
    字族与字号，实测 9 行内容里有 18 次）。返回的是**拷贝**：`QLabel.setFont()` 会
    持有它，给同一份对象会让两条标签共享一个 QFont 实例。
    """
    if not _TIME_FONT_CACHE:
        font = QFont(theme.mono_family())
        font.setPixelSize(theme.AUX_PX)
        _TIME_FONT_CACHE.append(font)
    return QFont(_TIME_FONT_CACHE[0])


def _local_now() -> datetime:
    return datetime.now().astimezone()


#: 工具名 → 用户看得懂的动作（复审 P0-7：任务记录说人话）。
TOOL_LABELS = {
    "fs_list": "列目录",
    "fs_read": "读文件",
    "fs_find": "查找文件",
    "fs_glob": "查找文件",
    "fs_search": "检索内容",
    "fs_grep": "检索内容",
    "fs_read_many": "批量读文件",
    # K4C：文档读 / 定点改表格与幻灯片 / 生成 PDF
    "fs_document": "读文档",
    "doc_read": "读文档",
    "fs_office_edit": "改文档",
    "doc_replace": "改文档",
    "fs_pdf_create": "生成 PDF",
    "fs_mkdir": "新建目录",
    "fs_copy": "复制",
    "fs_delete": "移入删除区",
    "fs_restore": "恢复文件",
    "fs_batch": "批量操作",
    "fs_write": "写文件",
    "fs_edit": "改文件",
    "fs_undo": "撤销改动",
    "fs_move": "移动文件",
    "exec_shell": "执行命令",
    "exec_run": "执行命令",
    "exec": "执行命令",
    "web_search": "联网搜索",
    "web_fetch": "读网页",
    "memory_remember": "记一条记忆",
    "memory_forget": "忘掉一条记忆",
    "schedule_list": "看定时任务",
    "schedule_create": "建定时任务",
    "schedule_cancel": "取消定时任务",
    "schedule_pause": "暂停定时任务",
    "schedule_resume": "恢复定时任务",
    "screen_ocr": "识别屏幕",
    "screen_look": "看屏幕",
}

#: 结果码 → 用户看得懂的一句话。未知码统一提示并由复制摘要保留原始原因。
CODE_LABELS = {
    # 用户主动拒绝不是故障：文案与颜色都按"已按你的意思停住"处理
    "exec_denied_by_user": "已拒绝",
    "exec_denied_policy": "被策略拦下",
    "exec_timeout": "超时",
    "exec_nonzero": "命令返回了错误",
    "exec_cancelled": "已取消",
    "fs_not_found": "文件不存在",
    "fs_exists": "目标已存在",
    "fs_outside_workspace": "越出工作区被拒",
    "permission_denied": "没有权限",
    "denied": "被拦下",
    "timeout": "超时",
}


def tool_label(name: str) -> str:
    """工具名 → 用户动作；认不出的原样显示（不隐藏"它到底调了什么"）。

    Harness 线上的工具名是点号写法（`fs.read` / `fs.write` / `exec.run`），旧审计是
    下划线写法（`fs_read` / `exec_shell`）。两种写法归到同一张动作表，屏上不再出现
    原始工具名。
    """
    key = str(name or "").strip()
    label = TOOL_LABELS.get(key)
    if label is None and "." in key:
        label = TOOL_LABELS.get(key.replace(".", "_"))
    return label or key or "未知工具"


def code_label(code: str) -> str:
    """结果码 → 人话；未知码用固定提示，原文仍留在复制摘要中。"""
    key = str(code or "").strip()
    if not key:
        return "没成功"
    return CODE_LABELS.get(key, "结果原因暂不可识别")


#: 结果的三种记号（**记号 + 文字**，不只靠颜色；§3 任务记录）。
#: 任务结果 → 自绘状态图形的形态（2026-11-21 设置批：`✓/✗/⊘` 文本记号撤掉）。
#: 「你拒绝了」不是故障：图形画成"停下"（短横）而不是"失败"（叉）。
OUTCOME_DONE = "done"
OUTCOME_DENIED = "stopped"
OUTCOME_FAILED = "failed"

#: K7：没有耗时读数时的三个字（与 `pet/assistant/usage.py` 同一句人话）。
DURATION_MISSING_TEXT = "未提供"
#: 行内可见的缺失耗时写法：把「耗时」这个主语带上，独立成一句「耗时未提供」。
DURATION_MISSING_LABEL = f"耗时{DURATION_MISSING_TEXT}"
#: 历史区标题；与运行区（`JobsStrip.HEAD_PREFIX`）各占一个标题。
HISTORY_HEAD_PREFIX = "历史记录"
#: 一秒以内的读数**不上屏**（`38ms` 这种毫秒数是开发者读数，用户读不出差别）；
#: 它只在悬停里说一句「不到 1 秒」，主面上一处 `ms` 都不留。
DURATION_UNDER_SECOND_TEXT = "不到 1 秒"


def format_duration(ms, *, provided: bool = True) -> str:
    """一步的耗时 → 用户看得懂的一段（``1.2 秒`` / 一秒以内 → 空串 / ``未提供``）。

    ``provided=False`` = 这一行**没有**耗时读数（老审计行/畸形行）：写「未提供」，
    绝不写 ``0 秒``——那是在说"这一步一下都没花时间"，是一句假话。真读数但不到
    一秒时不占字（毫秒数不上屏，ops5.5 UI 评审 P1）。
    """
    if not provided:
        return DURATION_MISSING_TEXT
    try:
        value = max(0.0, float(ms))
    except (TypeError, ValueError):
        return DURATION_MISSING_TEXT
    if value != value:  # NaN
        return DURATION_MISSING_TEXT
    if value < 1000.0:
        return ""
    return f"{value / 1000.0:.1f} 秒"


def _steps_text(task, *, missing_label: str = DURATION_MISSING_TEXT) -> str:
    """「工具 + 它这一步的耗时」逐条列出（一秒以内的那一步只留动作名）。"""
    tools = list(getattr(task, "tools", ()) or ())
    pending = getattr(task, "unmatched_results", 0)
    if not tools:
        if pending or getattr(task, "omitted_operation_events", 0):
            return "已记录工具操作，暂无可展开的步骤"
        if getattr(task, "truncated_turn", False):
            return "已读范围内未见工具操作"
        return "没调用工具"
    parts = []
    for tool in tools:
        provided = bool(getattr(tool, "duration_provided", True))
        duration = (format_duration(tool.duration_ms, provided=True)
                    if provided else missing_label)
        label = tool_label(tool.name)
        parts.append(f"{label} {duration}" if duration else label)
    if pending:
        parts.append("另有工具结果尚未配对")
    return "、".join(parts)


def format_total_duration(ms, *, provided: bool = True, complete: bool = True) -> str:
    """整条任务的合计耗时：``1.2 秒``；只有部分 → ``≥1.2 秒``；一秒以内 → 空串。

    P2-7：畸形/缺失的耗时（NaN、Infinity、字符串数字、bool、缺字段）**不进合计**，
    所以合计要么完整、要么明确标成下界（``≥``），绝不把部分和写成完整总量；
    一步有效读数都没有时说「未提供」，不写 0。读数不到一秒时整段不写（不上屏）。
    """
    if not provided:
        return DURATION_MISSING_TEXT
    text = format_duration(ms, provided=True)
    if not text:
        return ""
    return f"≥{text}" if not complete else text


def _total_text(task) -> str:
    """整条任务的合计耗时；一步都没有真读数时说「未提供」，一秒以内不占字。"""
    tools = list(getattr(task, "tools", ()) or ())
    if not tools:
        return ""
    provided = bool(getattr(task, "total_provided", True))
    complete = bool(getattr(task, "total_complete", provided))
    text = format_total_duration(task.total_ms, provided=provided, complete=complete)
    return f"耗时 {text}" if text else ""


def hidden_step_count(task) -> int:
    """行内**看不见**的步数：有真读数但不到 1 秒（`format_duration` 让它不占字）。

    合计里含着它们，行内却看不到——两者相加对不上时，差额就是这一笔（复审 P2）。
    """
    hidden = 0
    for tool in list(getattr(task, "tools", ()) or ()):
        if not bool(getattr(tool, "duration_provided", True)):
            continue
        try:
            value = float(tool.duration_ms)
        except (TypeError, ValueError):
            continue
        if 0.0 <= value < 1000.0:
            hidden += 1
    return hidden


def total_note(task) -> str:
    """合计耗时的悬停说明：行内只写 ≥1 秒的步骤，合计却含短步骤——差额要说清。

    为什么不在行内补字：一秒以内的步骤不占字是既定语（毫秒数是开发者读数），行内补一截
    "另有 N 步"会让每条任务都长出一句尾巴；而"合计 9.1 秒、行内加起来 8.2 秒"是会被
    用户当场抓住的假账，所以解释挂在合计那一格的悬停里，一句就够。
    """
    text = _total_text(task)
    if not text:
        return ""
    hidden = hidden_step_count(task)
    if hidden:
        return f"{text} · 含 {hidden} 步不到 1 秒（行内不写）"
    return text


def _outcome(task) -> tuple[str, str]:
    """(图形形态, 文字)：完成 / 失败 / **你拒绝了**（用户主动拒绝不是故障，形状也不同）。"""
    if hasattr(task, "outcome_text"):
        return task.outcome_kind, task.outcome_text
    failed = [tool for tool in task.tools if not tool.ok]
    if not failed:
        return OUTCOME_DONE, "完成"
    denied = [tool for tool in failed if str(tool.code or "") in _DENIED_CODES]
    if len(denied) == len(failed):
        return OUTCOME_DENIED, "你拒绝了"
    reasons = "、".join(code_label(tool.code) for tool in failed[:3])
    return OUTCOME_FAILED, reasons


def _task_line(task) -> str:
    """一条任务的一行文案：时间 · 标题 · 动作+耗时 · 结果 · 合计耗时。

    K7：每一步的耗时都在这行里（``执行命令 1.2 秒``），合计另说一句；没有耗时读数
    的步骤写「未提供」（不是 0），一秒以内的步骤不写时长（毫秒数不上屏）。
    """
    when = task.started.astimezone().strftime("%H:%M")
    _state, outcome = _outcome(task)
    title = str(task.title or "").strip() or "（无标题任务）"
    parts = [f"{when}  {title}  {_steps_text(task)}"]
    extra = _total_text(task)
    if extra:
        parts.append(extra)
    parts.append(outcome)
    return "  ".join(parts)


def _day_label(day: date, today: date) -> str:
    """组头文案：今天 / 昨天 / 具体日期（带星期）。"""
    if day == today:
        return "今天"
    offset = (today - day).days
    if offset == 1:
        return "昨天"
    return f"{day.isoformat()} {_WEEKDAYS[day.weekday()]}"


def _set_style_prop(widget, name: str, value, *, repolish: bool = True) -> None:
    """动态属性只在**真的变了**时才重排样式（`[ok="false"]` 这类选择器靠它生效）。

    `setProperty` 本身不会让 QSS 重新匹配，所以属性变了必须 `unpolish/polish` 一次；
    反过来说，值没变还去 polish 就是白花——实测这一页 62 ms 里约 23 ms 是 QSS 规则
    匹配（30 行 × 6 个控件），省下来的正是这一笔。

    ``repolish=False`` 是给**刚建出来的控件**用的：它还没被 polish 过，下面那次
    `show()` 本来就会带着当前属性值匹配一遍样式，先 unpolish/polish 一次是第二次白花
    （实测 9 行内容建下来这一项占 4 ms，见
    `.scratch/assistant-45-completion/a5tail2-profile.py`）。
    """
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    if not repolish:
        return
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)


def _glyph_state(state: str) -> str:
    """结果形态 → 自绘状态图形；未核验（neutral）不是待办/成功/失败，用中性停下形。"""
    if state == "neutral":
        return "stopped"
    return STATUS_GLYPH_STATES.get(state, "pending")


class _TaskRow(QFrame):
    """一条任务一行：**时间（右对齐、等宽）+ 标题 + 工具 · 结果**，发丝线分隔。

    刻意不是一整行灰文，也不是一张卡片：行高 44，时间在左列但**右对齐**
    （一列时间上下才对得齐），标题 13/600，第二行是工具与结果。
    结果用**记号 + 文字**（✓ 完成 / ✗ 失败 / ⊘ 你拒绝了）：拒绝不是故障，
    记号不同、颜色也不同（`WARN_TEXT` 而不是 `FAIL_TEXT`）。

    悬停时行右端露出一枚 `⋯`（**焦点进入这一行时也露出**，见 `_sync_menu_visibility`）：
    它只有「复制摘要」——没有跳转后端，就不做 `↗`。

    **壳与内容分家**（A5 尾巴二，2026-10-31）。这一行有两个层次：

    - **壳**（这个 `QFrame` 自己）：焦点策略、悬停、最小高度。壳必须一行一个——
      一页 60 行就是 60 个 Tab 站位（A5 落法第 5 条），这条不许为了变快缩水；
    - **内容**（时间 / 标题 / 细节 / 耗时 / `⋯` 五个子控件）：由 `materialize()` 建。

    为什么分：首开那 71.7 ms 里，30 个**完整行**建进带 QSS 的宿主要 30.6 ms，同样
    30 个**空壳**只要 2.8 ms，而一屏只看得见 7–11 行（实测见
    `.scratch/assistant-45-completion/a5tail2-breakdown.py`、`a5tail2-rowsize.py`）。
    首帧替看不见的 20 行付钱是纯浪费，所以内容等它"要被人看见"再建：进视口（
    `TaskLogDrawer.materialize_visible()`）、拿到焦点（`focusInEvent`）、或者被调用方
    读到某个子控件（`time_label` 这类属性）——三条路都建同一种内容，没有第二条实现。
    """

    def __init__(self, task=None, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistantTaskLogRow")
        self._text = ""
        #: 这一行的结果形态（`done` / `stopped` / `failed`），画在行首的 StatusGlyph 上
        self._state = OUTCOME_DONE
        self._hovered = False
        #: 菜单正开着（`QMenu.exec` 会把焦点拿走；这期间按钮不许自己收回去，
        #: 否则菜单关掉之后焦点回不到一枚已经藏起来的按钮）
        self._menu_open = False
        #: 内容建出来了没有（`materialize()` 之后为真，不回退）
        self._built = False
        #: 要落到内容控件上的值：`bind()` 只写这里（内容没建的时候碰不到控件）
        self._values: dict = {}
        #: 这一行现在装的是哪一条任务：`(开始时刻, 标题)`。刷新重排之后靠它把焦点
        #: 交还给"同一条任务"（行的控件是按序号复用的，同一条任务会换一枚壳）。
        self._key: tuple | None = None
        self._state_glyph = None
        self._time_label = None
        self._title_label = None
        self._detail_label = None
        self._duration_label = None
        self._menu_button = None
        self._navigate = None
        self.setMinimumHeight(TASK_ROW_HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        # 行本身必须 Tab 得到：`⋯` 平时是藏着的，藏着的控件进不了 Tab 链，
        # 所以键盘用户唯一的到达方式就是"先到这一行，按钮才出现"（A5 落法第 5 条）。
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        if task is not None:
            self.bind(task)

    # ---- 内容：懒建 ------------------------------------------------------
    def is_materialized(self) -> bool:
        """内容控件建出来了没有（壳永远在；问的是"有没有子控件"）。"""
        return bool(self._built)

    def materialize(self) -> None:
        """把这一行的内容建出来（幂等）。进了视口 / 拿到焦点才该调它。

        建法与 A5 那一版一致（先写属性再进布局，QSS 只匹配一次），所以"建出来的样子"
        和"一开始就建好的样子"没有任何差别——差别只在**什么时候**付这笔钱。

        三个省法（都是实测挑出来的，见 `.scratch/.../a5tail2-profile.py`）：

        1. `hide()` → 建 → `show()`：新子控件挂在**已经可见**的父级上时不会自己显示出来，
           一个个 `setVisible(True)` 会各触发一次重排/重绘；整行藏好、建完、一次 `show()`
           把子控件一起带上来，只有一次。**例外是这一行正拿着焦点**（Tab 刚落到一枚壳
           上）：`hide()` 会把焦点当场交给别人，所以那条路不藏整行，改成逐个 show 子控件。
        2. `setUpdatesEnabled(False)`：建的过程中不排重绘。
        3. 子控件的动态属性 `repolish=False`：它们还没被 polish 过，下面那次 `show()`
           本来就会按当前属性值匹配样式，先 unpolish/polish 一次是第二次白花。
        """
        if self._built:
            return
        # 先置位：建的途中任何回访（`_apply_values()` 会摸子控件）都不再进来
        self._built = True

        # 这一行正拿着焦点时不许藏（藏 = 焦点当场交给别人，Tab 进来就丢）。
        # 那种情况只在"Tab 落到一枚还没建内容的壳上"时出现，代价是子控件各 show 一次。
        keeps_focus = QApplication.focusWidget() is self
        if not keeps_focus:
            self.hide()
        try:
            layout = QHBoxLayout(self)
            layout.setContentsMargins(TASK_ROW_PAD_X, TASK_ROW_PAD_Y,
                                      TASK_ROW_PAD_X, TASK_ROW_PAD_Y)
            layout.setSpacing(ROW_INNER_GAP)

            # 行首状态图形：结果由**形状**表达（勾 / 短横 / 叉），不是字体里的记号
            self._state_glyph = StatusGlyph(_glyph_state(self._state), self)
            layout.addWidget(self._state_glyph, 0, Qt.AlignmentFlag.AlignTop)

            self._time_label = QLabel("", self)
            self._time_label.setObjectName("assistantTaskLogTime")
            self._time_label.setFixedWidth(TIME_COLUMN_WIDTH)
            self._time_label.setFont(_time_font())
            self._time_label.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
            layout.addWidget(self._time_label, 0)

            copy = QVBoxLayout()
            copy.setContentsMargins(0, 0, 0, 0)
            copy.setSpacing(2)
            self._title_label = QLabel("", self)
            self._title_label.setTextFormat(Qt.TextFormat.PlainText)
            self._title_label.setObjectName("assistantTaskLogTitle")
            self._title_label.setWordWrap(True)
            copy.addWidget(self._title_label)

            self._detail_label = QLabel("", self)
            self._detail_label.setObjectName("assistantTaskLogDetail")
            self._detail_label.setWordWrap(True)
            self._detail_label.setTextFormat(Qt.TextFormat.PlainText)
            self._detail_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            copy.addWidget(self._detail_label)
            layout.addLayout(copy, 1)

            # K7：合计耗时单独成一列（右对齐、等宽）：一列数字上下对得齐，扫一眼就能
            # 比较哪一轮慢。没有耗时读数时这一列写「未提供」，不写 0ms。
            self._duration_label = QLabel("", self)
            self._duration_label.setObjectName("assistantTaskLogDuration")
            self._duration_label.setFont(_time_font())
            self._duration_label.setFixedWidth(DURATION_COLUMN_WIDTH)
            self._duration_label.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
            layout.addWidget(self._duration_label, 0, Qt.AlignmentFlag.AlignTop)

            # 悬停才出现的 `⋯`：只放"复制摘要"，不承诺任何跳转（没有后端）
            self._menu_button = QPushButton("⋯", self)
            self._menu_button.setObjectName("assistantTaskLogMenu")
            self._menu_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._menu_button.setAutoDefault(False)
            self._menu_button.setFlat(True)
            self._menu_button.setFixedSize(MENU_SLOT, MENU_SLOT)
            self._menu_button.setAccessibleName("这一条任务的更多操作")
            # **槽位常占**：按钮显示/隐藏不许改变布局。默认的 `QSizePolicy` 在
            # `setVisible(False)` 时会把这一格从行里摘掉，于是 `⋯` 一出现，耗时列就
            # 被推走 32px（`MENU_SLOT` 22 + `ROW_INNER_GAP` 8 = 30，实测 32 含取整），
            # 一列数字上下对不齐，"扫一眼比较哪一轮慢"当场失效。
            # `retainSizeWhenHidden` 是 Qt 给这件事的标准开关：藏起来仍然占位。
            menu_policy = self._menu_button.sizePolicy()
            menu_policy.setRetainSizeWhenHidden(True)
            self._menu_button.setSizePolicy(menu_policy)
            self._menu_button.clicked.connect(self._show_menu)
            # 按钮自己的焦点进出也要重算：Tab 从行走到按钮时行不会收到 FocusOut，
            # 从按钮走到下一行时行**也**收不到——不收这一路就会留下一串常显的 `⋯`。
            self._menu_button.installEventFilter(self)
            layout.addWidget(self._menu_button, 0, Qt.AlignmentFlag.AlignTop)
            # Tab 顺序显式钉住：子控件是**后来才建**的，Qt 的焦点链按插入顺序走，不钉就会
            # 出现"两行都排在 `⋯` 前面"（实测：row, row, ⋯, 「刷新」）。A5 落法第 5 条
            # 要求的是"行 → 它自己的 `⋯` → 下一行"，与内容的建造时机无关。
            QWidget.setTabOrder(self, self._menu_button)

            self._apply_values(repolish=False)
        finally:
            if keeps_focus:
                # 没藏整行 = show() 不会把新子控件带上来，只能逐个 show
                for child in (self._time_label, self._title_label,
                              self._detail_label):
                    child.show()
            else:
                # 一次 show() 把子控件一起带上来（见 docstring 第 1 条）
                self.show()
        # show() 会把 `⋯` 也一起显示出来：悬停/焦点都不在它上面时收回去
        self._sync_menu_visibility()

    # 子控件按需建：调用方（测试、报告、别处的探针）按名字读它们时就地建出来，
    # 所以"懒建"对读的人是隐形的（读到的永远是同一个控件，只是它此刻才存在）。
    @property
    def time_label(self):
        self.materialize()
        return self._time_label

    @property
    def title_label(self):
        self.materialize()
        return self._title_label

    @property
    def detail_label(self):
        self.materialize()
        return self._detail_label

    @property
    def duration_label(self):
        self.materialize()
        return self._duration_label

    @property
    def menu_button(self):
        self.materialize()
        return self._menu_button

    def task_key(self) -> tuple | None:
        """这一行装的是哪一条任务（重排后交还焦点用）；空行是 None。"""
        return self._key

    def focus_role(self, widget) -> str:
        """`widget` 在这一行里是什么角色：``row`` / ``menu`` / 空串（不在本行）。

        刻意**不建内容**：判断"焦点还在不在这行"是每条刷新都做的事，为它把一个
        看不见的行建出来就白省了。
        """
        if widget is self:
            return "row"
        if widget is not None and self._menu_button is not None \
                and widget is self._menu_button:
            return "menu"
        return ""

    def bind(self, task) -> None:
        """把这一行改成另一条任务（**复用**：控件一个都不重建，只改内容）。

        A5 尾巴实测：这一页每次渲染 62 ms，其中 50 ms 是"30 行 × 6 个控件拆了重造"
        （构造 25.0 + 析构 9.5 + 可见挂载 41.8，含约 23 ms QSS 规则匹配）。所以行控件
        进池子复用，这里只写文字与动态属性。

        动态属性（`ok` / `denied` / `missing` / `partial`）只在**真的变了**的时候才
        重新 polish：QSS 匹配是这一页最贵的一项，值没变还去重排样式就是白花。
        悬停/菜单态也在这一步清掉——它属于"用户正指着的那一行"，不属于池里的控件。

        内容还没建时这里**只算值**（`self._values`），一个控件都不碰：首开 30 条任务
        只付 30 份算术，不付 30 份控件构造。
        """
        self._text = _task_line(task)
        self._hovered = False
        self._menu_open = False
        turn_id = getattr(task, "turn_id", "")
        self._key = (task.session_id, turn_id) if turn_id else (task.started, str(task.title or "").strip())
        state, outcome = _outcome(task)
        failed = state == OUTCOME_FAILED
        deny_all = state == OUTCOME_DENIED
        self._state = state
        has_tools = bool(getattr(task, "tools", ()))
        provided = bool(getattr(task, "total_provided", True))
        duration_complete = bool(getattr(task, "total_complete", provided))
        if not has_tools:
            duration_note = ""
        elif not provided:
            duration_note = f"{DURATION_MISSING_LABEL}：这一步没有耗时记录"
        else:
            duration_note = total_note(task) or DURATION_UNDER_SECOND_TEXT
        if has_tools and not duration_complete and (provided or not turn_id):
            duration_note += "（部分步骤没有耗时记录，合计是已知部分的下界）"
        raw_duration = (format_total_duration(task.total_ms, provided=provided,
                                              complete=duration_complete)
                        if has_tools else "")
        duration_display = (DURATION_MISSING_LABEL
                            if raw_duration == DURATION_MISSING_TEXT else raw_duration)
        self._values = {
            "time": task.started.astimezone().strftime("%H:%M"),
            "title": str(task.title or "").strip() or "（无标题任务）",
            "detail": f"{_steps_text(task, missing_label=DURATION_MISSING_LABEL)} · {outcome}",
            "outcome_accessible": outcome if turn_id else (
                "完成" if state == OUTCOME_DONE else "你拒绝了" if deny_all else "失败"),
            "ok": not failed,
            "denied": deny_all,
            "duration": raw_duration,
            "duration_display": duration_display,
            "duration_missing": has_tools and not provided,
            "duration_partial": not duration_complete,
            "duration_tip": duration_note,
        }
        self.setAccessibleName(
            f"{self._values['title']}，{self._values['outcome_accessible']}，{self._values['time']}")
        if self._built:
            self._apply_values()
            return
        # 壳自己的两个动态属性：还没 polish 过时**直接写值**就够——第一次 show 的
        # 样式匹配本来就会读到它们，多一次 unpolish/polish 是白花（30 行 × 2 次）。
        self.setProperty("ok", not failed)
        self.setProperty("denied", deny_all)

    def _apply_values(self, *, repolish: bool = True) -> None:
        """把 `bind()` 算好的值落到内容控件上（只在内容建出来之后调）。

        ``repolish=False`` 只在"刚建出来、还没 polish 过"那一次用：属性直接写值就够，
        细节见 `_set_style_prop()`。
        """
        values = self._values
        if not values or not self._built:
            return
        _set_style_prop(self, "ok", values["ok"], repolish=repolish)
        _set_style_prop(self, "denied", values["denied"], repolish=repolish)
        self._time_label.setText(values["time"])
        self._title_label.setText(values["title"])
        self._detail_label.setText(values["detail"])
        _set_style_prop(self._detail_label, "ok", values["ok"], repolish=repolish)
        _set_style_prop(self._detail_label, "denied", values["denied"],
                        repolish=repolish)
        self._duration_label.setText(values.get("duration_display", values["duration"]))
        _set_style_prop(self._duration_label, "missing", values["duration_missing"],
                        repolish=repolish)
        # 合计不完整（有步骤没有有效耗时）时给一个明确的悬停说明，别让 ``≥`` 靠猜
        _set_style_prop(self._duration_label, "partial", values["duration_partial"],
                        repolish=repolish)
        self._duration_label.setToolTip(values["duration_tip"])
        # 耗时列**始终占位**（哪怕没有读数）：隐藏它会让摘要列在行与行之间变宽，
        # 三列对齐就散了。空串仍占 DURATION_COLUMN_WIDTH。
        self._duration_label.setVisible(True)
        if self._state_glyph is not None:
            self._state_glyph.set_state(_glyph_state(self._state))
            self._state_glyph.setAccessibleName(values["outcome_accessible"])
        self._sync_menu_visibility()

    # ---- 悬停 / 焦点 / 菜单 -----------------------------------------------
    def enterEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().enterEvent(event)
        self.set_hovered(True)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().leaveEvent(event)
        self.set_hovered(False)

    def focusInEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().focusInEvent(event)
        # 焦点进来了就先建内容：键盘用户 Tab 到的行必须立刻有字、有 `⋯`
        # （"看不见的行不建"不能变成"Tab 到一条空白行"）。
        self.materialize()
        self._sync_menu_visibility()

    def focusOutEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().focusOutEvent(event)
        self._sync_menu_visibility()

    def set_navigation(self, callback) -> None:
        self._navigate = callback

    def _move_focus_by(self, key) -> bool:
        if self._navigate is None:
            return False
        return bool(self._navigate(self, key))

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        key = event.key()
        blocked = event.modifiers() & (
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier)
        if not blocked and key in (Qt.Key.Key_Up, Qt.Key.Key_Down,
                                   Qt.Key.Key_Home, Qt.Key.Key_End):
            if self._move_focus_by(key):
                event.accept()
                return
        if not blocked and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter,
                                   Qt.Key.Key_Space):
            self._show_menu()
            event.accept()
            return
        super().keyPressEvent(event)

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        """`⋯` 自己的焦点进出（Tab 到它、再从它走开）也要重算显隐。

        行的 `focusOutEvent` 只在**行本身**失焦时来；焦点从行移到按钮、再从按钮移到
        下一行，这两步行都收不到事件——不收的话按钮会一直留着（一页 60 行就是一串
        常显的 `⋯`）。按钮上的上下键/Home/End 也沿用行的行间移动。
        """
        if obj is self._menu_button:
            if event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
                self._sync_menu_visibility()
            elif event.type() == QEvent.Type.KeyPress:
                key = event.key()
                blocked = event.modifiers() & (
                    Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
                    | Qt.KeyboardModifier.MetaModifier)
                if not blocked and key in (Qt.Key.Key_Up, Qt.Key.Key_Down,
                                           Qt.Key.Key_Home, Qt.Key.Key_End):
                    if self._move_focus_by(key):
                        event.accept()
                        return True
        return super().eventFilter(obj, event)

    def set_hovered(self, hovered: bool) -> None:
        hovered = bool(hovered)
        if hovered == self._hovered:
            return
        self._hovered = hovered
        self._sync_menu_visibility()

    def _sync_menu_visibility(self) -> None:
        """`⋯` 的显隐：悬停 / 焦点在行内 / 菜单正开着，三者之一就显示。

        只在 `enterEvent` 显露等于把键盘用户挡在外面（A5 落法第 5 条）：行本身可 Tab
        到达，焦点进来就露出按钮，Tab 下一步就能到它、Space/Enter 打开菜单。
        「当前行保持可见」= 鼠标走开但焦点还在这一行时**不许**收回去。

        内容还没建时没有按钮可显示——这里**不建**（鼠标悬停跨过一行不该顺手把内容
        建出来；真建也是"要被人看见"，由 `materialize_visible()` 那一遍负责）。
        """
        if self._menu_button is None:
            return
        self._menu_button.setVisible(
            self._hovered or self._menu_open or self._focus_inside())

    def _focus_inside(self) -> bool:
        """焦点是不是在本行内（行自己或它的子控件，含 `⋯`）。

        `QApplication.focusWidget()` 在 `focusOutEvent` **已经**指向新的目标控件
        （Qt 6 实测：`setFocus` 先把 `focus_widget` 换掉，再派发 FocusOut），所以这里
        可以直接问"新目标是不是还在本行里"，不需要延时重算、也不需要猜事件顺序。
        """
        focused = QApplication.focusWidget()
        if focused is None:
            return False
        return focused is self or self.isAncestorOf(focused)

    def is_hovered(self) -> bool:
        return self._hovered

    def build_menu(self, parent=None):
        """`⋯` 的菜单：只有「复制摘要」（剪贴板；**不**造跳转）。"""
        from PySide6.QtWidgets import QMenu

        menu = QMenu(parent or self)
        menu.setObjectName("assistantTaskLogMenuPopup")
        action = menu.addAction(tinted_icon(menu, "copy", theme.INK, 14), "复制摘要")
        # 打开时把这唯一一项设为当前项：键盘直接按 Enter 就能复制（QMenu 默认无当前项，
        # 只按 Enter 会什么都不发生）。
        menu.setActiveAction(action)
        text = self._text
        action.triggered.connect(lambda _checked=False: self._copy_text(text))
        return menu

    def _copy_text(self, text: str) -> bool:
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return False
        clipboard.setText(str(text))
        return True

    def copy_summary(self) -> bool:
        return self._copy_text(self._text)

    def _restore_menu_focus(self, origin: str, key) -> bool:
        """菜单关闭后把焦点还给打开它的控件；行已被复用/收起时不抢焦点。"""
        if self._key != key or not self.isVisible():
            return False
        if origin == "row":
            self.setFocus(Qt.FocusReason.PopupFocusReason)
            return True
        if self._menu_button is None:
            return False
        # 按钮在失焦时会收起；先让行拿到焦点把按钮露出来，再把焦点交给按钮。
        self.setFocus(Qt.FocusReason.PopupFocusReason)
        self._sync_menu_visibility()
        if self._menu_button.isVisible():
            self._menu_button.setFocus(Qt.FocusReason.PopupFocusReason)
            return True
        return self.hasFocus()

    def _show_menu(self) -> None:
        menu = self.build_menu(self.window())
        # `exec()` 是模态事件循环：焦点会跑到菜单上。这期间把"菜单开着"当成显示理由，
        # 否则按钮会在菜单打开的那一瞬间藏起来，菜单关掉之后焦点回不到它。
        focused = QApplication.focusWidget()
        origin = "row" if focused is self or self.focus_role(focused) == "row" else "menu"
        key = self._key
        self._menu_open = True
        try:
            menu.exec(self.menu_button.mapToGlobal(QPoint(0, self.menu_button.height())))
        finally:
            self._menu_open = False
            menu.deleteLater()
            self._restore_menu_focus(origin, key)
            self._sync_menu_visibility()

    def row_text(self) -> str:
        return self._text

    def duration_text(self) -> str:
        """这一行的耗时读数（K7）：「1.2 秒」或「未提供」；一秒以内/没调工具是空串。

        读的是 `bind()` 算好的值，不是标签文字——内容还没建出来时也有答案。
        """
        return str(self._values.get("duration", ""))


class TaskLogDrawer(QFrame):
    """助手任务记录（主区里的一整页；只读）。

    **活动任务区（D3 接线批，2026-10-31）**：页顶多一块 `jobs_ui.JobsStrip`——
    它画的是 `JobRegistry` 里**当前会话当前属主**的活动任务（状态 / 开始时间 / 当前
    步骤 / 停止）。数据由面板注入（`jobs_provider`），停止由面板注入
    （`stop_job`，那边是既有的 `stop_message`），本页不碰注册表、不碰执行器：

    - 没有活动任务时整块**完全隐藏**（不是空占位），页面与从前逐像素一致；
    - 终态之后由面板推一份新快照过来，历史通过 `refresh()` 重读；
    - Harness 分支后台单飞；旧引擎仍同步读当日审计。
    """

    def __init__(self, config, parent=None, *, jobs_provider=None,
                 stop_job=None, unconfirmed_provider=None, resolve_job=None,
                 records_provider=None, records_mode=None) -> None:
        super().__init__(parent)
        self.config = config
        self.setObjectName("assistant-task-log")
        self._tasks: tuple = ()
        #: 活动任务的数据源（面板给：当前会话 + 当前属主的活动 job 快照）。
        self._jobs_provider = jobs_provider if callable(jobs_provider) else None
        #: 停止回调（面板给：`stop_message` 那条唯一入口）。None = 只显示不给停。
        self._stop_job = stop_job if callable(stop_job) else None
        #: 「需要你核对」那一段的数据源与处置回调（H0-W5b④）。两个都不给时整块不存在。
        self._unconfirmed_provider = (
            unconfirmed_provider if callable(unconfirmed_provider) else None)
        self._resolve_job = resolve_job if callable(resolve_job) else None
        #: 列表里真实的日期组头（吸附浮层要读它们的位置）
        self._header_widgets: list[QLabel] = []
        #: 行 / 组头 / 日期间距的复用池（A5 尾巴：这一页每次渲染 62 ms，全是拆了重造）
        self._row_pool: list[_TaskRow] = []
        self._header_pool: list[QLabel] = []
        self._gap_pool: list[QWidget] = []
        #: 正在批量建视口内的行（`materialize_visible` 重入标记：内层不许再关更新）
        self._materializing = False
        #: 当前按顺序摆在列表里的控件（上一轮的序列，用来判断要不要重排）
        self._slots: list[QWidget] = []
        self.nav_summary = None
        self._build()
        self._records = (TaskRecordsUi(self, records_provider, records_mode or (lambda: "harness"))
                         if records_provider is not None else None)
        self.refresh_jobs()

    # ------------------------------------------------------------ 构建
    def _build(self) -> None:
        root = QVBoxLayout(self)
        # 横向 0：这一页的左右缘由面板写进它那一层（`panel._apply_axis` 给每张辅助页的
        # 正文布局写的是同一条内容轴，与页头标题/「返回对话」逐像素相同）。本抽屉原来
        # 自己再让 20 / 16，于是同一页里标题在 444、副标题在 464，「返回对话」在 1203、
        # 「刷新」在 1187——三条右缘、两条左缘各说各的（2026-11-26）。
        root.setContentsMargins(0, 16, 0, 20)
        root.setSpacing(0)

        head = QHBoxLayout()
        # 右侧让出行尾那条常占带 + 滚动槽位：让「刷新」的右缘与行尾耗时列**同一个数**
        # （列表住在常驻槽位的滚动区里，视口比本行窄 8px，那 8px 也要让出来）。
        head.setContentsMargins(0, 0, ROW_TRAILING_BAND + SETTINGS_SCROLL_SLOT, 0)
        head.setSpacing(8)
        self.subtitle = QLabel(_SUBTITLE, self)
        # 页面副标题（A5 更名）：旧名字 `assistant-drawer-summary` 是浮层抽屉时代的
        # 遗留——抽屉在 A1 已经撤掉，这一行现在是任务记录**页**的副标题。
        self.subtitle.setObjectName("assistant-page-summary")
        self.subtitle.setWordWrap(True)
        self.refresh_btn = QPushButton("刷新", self)
        self.refresh_btn.setObjectName("assistantTaskLogRefresh")
        self.refresh_btn.setProperty("variant", "pill")
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.setAutoDefault(False)
        self.refresh_btn.clicked.connect(self.refresh)
        # 「看全部记录」：焦点态（只看这一轮）时露出来，点一下清掉筛选并按磁盘重读。
        # 复审 P2：没有它，用户进到一条"找不到这一轮"的空页就没有出口了。
        self.show_all_btn = QPushButton(SHOW_ALL_LABEL, self)
        self.show_all_btn.setObjectName("assistantTaskLogShowAll")
        self.show_all_btn.setProperty("variant", "pill")
        self.show_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.show_all_btn.setAutoDefault(False)
        self.show_all_btn.clicked.connect(self.show_all_records)
        self.show_all_btn.hide()
        head.addWidget(self.subtitle, 1)
        head.addWidget(self.show_all_btn, 0, Qt.AlignmentFlag.AlignTop)
        head.addWidget(self.refresh_btn, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(head)
        root.addSpacing(16)
        self._session_selector_slot = root.count()
        root.addSpacing(SELECTOR_GAP)
        self._nav_right_margin = ROW_TRAILING_BAND + SETTINGS_SCROLL_SLOT

        # ---- 活动任务区（没有活动任务时整块隐藏，一个像素都不占）--------------
        self.job_strip = jobs_ui.JobsStrip(self, stop=self._stop_job)
        root.addWidget(self.job_strip)

        # ---- 「需要你核对」（结果未知的任务 + 四条处置路，H0-W5b④）--------------
        # 与上面那一块分开：它的标题不能说「正在跑」（它没在跑），而"有一条没核对
        # 的事"与"有一个还在跑的任务"是两件不同的事。
        self.unconfirmed_strip = jobs_ui.UnconfirmedStrip(self)
        self.unconfirmed_strip.resolve_requested.connect(self._on_resolve_job)
        root.addWidget(self.unconfirmed_strip)

        # 历史区标题：与上面的运行区 / 待核对区各自成段，不在同一块里混说。
        self.history_head = QLabel(HISTORY_HEAD_PREFIX, self)
        self.history_head.setObjectName("assistantTaskLogDate")
        self.history_head.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
        self.history_head.setAccessibleName(HISTORY_HEAD_PREFIX)
        root.addWidget(self.history_head)

        # ---- 空态：一句标题 + 一句说明（两层字号，不是两行一模一样的灰字）------
        # 标题用面板本体空态那枚 objectName（`assistant-empty-title`，QSS 给的是 `INK`），
        # 字号由这里给（`EMPTY_TITLE_PX`/600）；说明沿用 `assistantTaskLogEmpty`
        # （QSS 已经是 13px `INK_MUTED`），文案不改，一个字都没删。
        self._empty_box = QWidget(self)
        self._empty_box.setObjectName("assistantTaskLogEmptyBox")
        empty_layout = QVBoxLayout(self._empty_box)
        empty_layout.setContentsMargins(0, 0, 0, 0)
        empty_layout.setSpacing(EMPTY_SPACING)
        # 上下各一段 stretch：两行字作为一个整体居中（不各自摊开占满整块空白）
        empty_layout.addStretch(1)
        self.empty_title = QLabel(EMPTY_TITLE, self._empty_box)
        self.empty_title.setObjectName("assistant-empty-title")
        self.empty_title.setFont(theme.sans_font(EMPTY_TITLE_PX, QFont.Weight.DemiBold))
        self.empty_title.setWordWrap(True)
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addWidget(self.empty_title)
        self.empty_label = QLabel(EMPTY_HINT, self._empty_box)
        self.empty_label.setObjectName("assistantTaskLogEmpty")
        self.empty_label.setProperty("hint", True)
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addWidget(self.empty_label)
        empty_layout.addStretch(1)
        root.addWidget(self._empty_box, 1)
        root.addSpacing(8)

        # 列表滚动区走设置页那一只（`settings_rows.settings_scroll`）：竖向槽位**常驻**。
        # 为什么这里非要常驻：本页的右缘是一条算得出来的线（副标题那行让掉
        # `ROW_TRAILING_BAND` + 槽位），按需出现的滚动条会让"有得滚"与"没得滚"两档的行尾
        # 耗时差 8px——一列数字在内容长到要滚的那一刻整列左跳，正是这次要消掉的那种漂移。
        # 空槽位由 `assistant_styles.qss` 的 `scrollSlotEmpty` 规则画成透明，不假装
        # "还能往下滚"。
        self.scroll = settings_scroll(self, name="assistantTaskLogScroll")
        body = QWidget(self.scroll)
        body.setObjectName("assistantTaskLogBody")
        self._body_layout = QVBoxLayout(body)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(LIST_GAP)
        self._body_layout.addStretch(1)
        self.scroll.setWidget(body)
        root.addWidget(self.scroll, 1)
        # 组头吸附：真正的那行组头滚到视口上方之后，用这枚浮层把当前组名**钉在顶部**。
        # 它就是同一个字（12/600 INK_MUTED + 抽屉底色），所以"钉住"看不出是另一个控件。
        self._sticky = QLabel("", self.scroll.viewport())
        self._sticky.setObjectName("assistantTaskLogSticky")
        self._sticky.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
        # 缩进与真身一致：否则组头滚出视口、浮层接手的那一瞬间文字会横跳一下
        self._sticky.setIndent(DAY_HEADER_INDENT)
        self._sticky.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._sticky.hide()
        # 滚动一变：既重算吸附组头，也把滚进视口的那几行建出来（首开只建了第一屏）
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scrolled)
        # 视口尺寸变化（窗口拉大）会把新的一批行露出来，同样要建（见 `eventFilter`）
        self.scroll.viewport().installEventFilter(self)

        #: 只看哪条会话（空 = 全部）；由 `focus_session` 设、`refresh()` 保留，
        #: 只有用户点「看全部记录」（`show_all_records`）或从「任务记录」正门进来
        #: （面板的 `open_task_log` 先调 `clear_focus`）才清掉。刷新**不**清筛选。
        self._focus = ""
        self.error_bar = QWidget(self)
        self.error_bar.setObjectName("assistantTaskLogErrorBar")
        error_layout = QHBoxLayout(self.error_bar)
        error_layout.setContentsMargins(0, 4, 0, 0)
        error_layout.setSpacing(12)
        self.error_label = QLabel("", self.error_bar)
        self.error_label.setObjectName("assistantTaskLogError")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        # 「重试」跟着错误一起出现（2026-11-23）：读不到记录时，这一页原本只给一句话，用户
        # 只能离开再进来。按钮走同一条只读入口，不新增数据源。
        self.error_retry = QPushButton(RETRY_TEXT, self.error_bar)
        self.error_retry.setObjectName("assistantTaskLogRetry")
        # 与页头那枚「刷新」同一套药丸外观：这一页不许出现第二颗原生控件。
        self.error_retry.setProperty("variant", "pill")
        self.error_retry.setAutoDefault(False)
        self.error_retry.setCursor(Qt.CursorShape.PointingHandCursor)
        self.error_retry.clicked.connect(self._retry_read)
        self.error_retry.hide()
        error_layout.addWidget(self.error_label, 1, Qt.AlignmentFlag.AlignTop)
        error_layout.addWidget(self.error_retry, 0, Qt.AlignmentFlag.AlignTop)
        self.error_bar.hide()
        root.addWidget(self.error_bar)

        #: 页尾的**松弛位**：这一页的"多余的竖直空间"必须有且只有一个主人。
        #: 没有它的时候（活动任务区在、历史列表与空态都收起），`QBoxLayout` 会把剩下
        #: 的空间按 Preferred 平摊给**每个** item——实测子标题被拉高到 227px、活动
        #: 任务区被拉高到 227px，屏上像两段被扯开的布局（真实截图自审发现）。
        #: 纯占位、不画任何东西：有内容时它的 stretch 是 0（一点空间都不占）。
        self._slack = QSpacerItem(0, 0, QSizePolicy.Policy.Minimum,
                                  QSizePolicy.Policy.Expanding)
        root.addItem(self._slack)
        self._slack_index = root.count() - 1
        self._sync_slack()

    def _sync_slack(self) -> None:
        """页尾松弛位的 stretch：这一页还有"会占满"的内容时归 0，否则它吸收余量。"""
        layout = self.layout()
        if layout is None:
            return
        has_slack_owner = not self._empty_box.isHidden() or not self.scroll.isHidden()
        layout.setStretch(self._slack_index, 0 if has_slack_owner else 1)

    # ------------------------------------------------------------ 读取
    def refresh_harness_records(self) -> None:
        if self.isVisible() and self._records is not None:
            self._records.schedule_changed()

    def _retry_read(self) -> None:
        """错误旁的「重试」：更早一页读失败时续读那一页，其余情况重读整页。"""
        if self._records is not None and self._records.retry_after_error():
            return
        self.refresh()

    def set_error(self, text: str, detail: str = "") -> None:
        """显示页内错误行与重试按钮（空态盒让位给错误）。"""
        self.error_label.setText(str(text))
        self.error_label.setToolTip(str(detail or ""))
        self.error_label.show()
        self.error_retry.show()
        self.error_bar.show()

    def clear_error(self) -> None:
        self.error_label.hide()
        self.error_label.setToolTip("")
        self.error_retry.hide()
        self.error_bar.hide()

    def refresh(self, *, now: datetime | None = None) -> None:
        """读一次当天（+ 最近）的助手任务；任何异常都如实显示，不静默。

        活动任务区一起重画：它是这一页的一部分，两个数据源（注册表 / 审计）在同一屏，
        分开两次刷新只会让人看到"上面还在跑、下面已经结束"这种自相矛盾的画面。
        """
        self.refresh_jobs()
        if self._records is not None and self._records.sync_mode():
            self._records.refresh()
            return
        try:
            day = load_day(
                self.config.dir,
                getattr(self.config, "instance_id", "") or "",
                ASSISTANT_NAMESPACE,
                now=now or _local_now(),
                # 严格归属：没有 `character` 的老审计行属于**角色**的历史，不属于助手。
                # 默认口径（匿名行属于所有人）会让这里显示别人的工具记录。
                strict_ownership=True,
            )
        except Exception as exc:  # noqa: BLE001 - 读不到要说出来，不装空
            # 技术原文进日志与悬停（排查要查得到），屏上只留人话 + 「重试」。
            #
            # 那句话必须点名**这次读没读成**：`human_error.text()` 只说"动本机文件时
            # 出错了"这类结论，用户在这一页上读不出"是哪件事没成"——这一页只做一件事，
            # 所以说"任务记录读取失败"不是术语腔，是把主语补回来（与改动前那句
            # "任务记录读取失败：…" 同一个主语，只是后半截换成人话）。
            log.warning("任务记录读取失败", exc_info=True)
            self._tasks = ()
            self._clear_rows()
            self.set_error(
                "没能读取任务记录；没有可保留的记录；点「重试」重新读取任务记录。",
                human_error.detail(exc),
            )
            self._empty_box.hide()
            return
        self.clear_error()
        self._tasks = tuple(day.tasks)
        # 当日任务之外，`tasks_truncated` 也要如实说
        if self._focus:
            self.subtitle.setText(FOCUS_SUBTITLE)
        elif day.tasks_truncated:
            self.subtitle.setText("当日任务过多，只显示最近的若干条（审计文件有上限）。")
        else:
            self.subtitle.setText(_SUBTITLE)
        self._render_rows(now=now or _local_now())
        self._sync_sticky_header()

    # ------------------------------------------------------------ 活动任务区
    def refresh_jobs(self) -> None:
        """按注入的数据源重画两块任务区（**推**过来的，不轮询）。

        数据源都是"当前会话 + 当前属主的快照"，由面板给；本页不认识注册表，
        也就不可能顺手显示别人的任务。数据源没给 / 读的时候炸了 → 一律当"没有"
        （整块收起）：这些块是旁路，坏了不许把任务记录一起挡住。
        """
        strip = getattr(self, "job_strip", None)
        if strip is not None:
            jobs = ()
            if self._jobs_provider is not None:
                try:
                    jobs = tuple(self._jobs_provider() or ())
                except Exception:  # noqa: BLE001 - 旁路：读不到就当好没有
                    jobs = ()
            strip.apply(jobs)
        pending = ()
        if self._unconfirmed_provider is not None:
            try:
                pending = tuple(self._unconfirmed_provider() or ())
            except Exception:  # noqa: BLE001 - 同上
                pending = ()
        unconfirmed = getattr(self, "unconfirmed_strip", None)
        if unconfirmed is not None:
            unconfirmed.apply(pending)
        self._sync_empty_box()

    def _on_resolve_job(self, job_id: str, verdict: str) -> None:
        """「需要你核对」的四个动作 → 面板回调；回调失败**不改**这一屏的状态。

        处置是旁路（`jobs.resolve_unconfirmed` 自己已经吞过一层），这里再兜一层：
        回调抛异常不许让任务记录页一起炸，也不许让屏上那一条"看起来已经被处理"。
        """
        handler = self._resolve_job
        if callable(handler):
            try:
                handler(str(job_id), str(verdict))
            except Exception:  # noqa: BLE001 - 旁路：处置失败只记日志
                log.warning("「未确认」任务处置失败（这一屏照旧）", exc_info=True)
        self.refresh_jobs()

    def jobs_visible(self) -> bool:
        """活动任务区此刻是否真的露着（有活动任务且没被收起）。"""
        strip = getattr(self, "job_strip", None)
        return bool(strip is not None and not strip.isHidden() and not strip.is_empty())

    def unconfirmed_visible(self) -> bool:
        """「需要你核对」那一段此刻是否真的露着。"""
        strip = getattr(self, "unconfirmed_strip", None)
        return bool(strip is not None and not strip.isHidden() and not strip.is_empty())

    def _sync_empty_box(self) -> None:
        """空态的可见性：**有任何一块任务区时不算空页**（否则屏上同时说"还没有记录"
        和"有一个没核对的任务"，两句话互相打脸）。

        例外是"这一条会话没有记录"：那是焦点态的一句结论，必须看得见（见
        `_empty_box_wanted`）。
        """
        self._sync_focus_copy()
        self._empty_box.setVisible(self._empty_box_wanted())
        self._sync_slack()

    def focus_session(self, session_id: str) -> bool:
        """只看**这一条会话**的任务（P2 附项 A-⑤：从核对/故障卡跳过来时用）。

        判据是任务自己带的 `session_id`（时间线本来就有这一格），不是猜"最近那条"：
        同一会话里更早的几条也一起列出来，因为它们常常就是这一轮的前置步骤。

        **没有这一条会话的记录时也照样接受这个筛选**（返回 True）：筛选项是用户点的那
        一轮的事实，页面按"没有找到这一轮记录"如实说空，绝不退回别的会话的最新一条
        （复审 P2：那会把另一轮的任务当成这一轮的证据）。回到全部的出口是「看全部记录」
        （`show_all_records`），「刷新」只按磁盘重读、保留筛选。
        """
        sid = str(session_id or "").strip()
        if not sid:
            return False
        self._focus = sid
        if self._records is not None:
            self._records.selected = ""
        self.refresh()
        return True

    def show_all_records(self) -> None:
        """清掉"只看这一轮"并按磁盘重读（「看全部记录」那个动作的唯一落点）。"""
        self.clear_focus()
        self.refresh()

    def clear_focus(self) -> None:
        self._focus = ""
        if self._records is not None:
            self._records.reset()
        self.subtitle.setText(_SUBTITLE)
        self._render_rows()

    def focus_active(self) -> bool:
        """此刻是不是"只看某一条会话"（用例与自审读它，不去猜控件状态）。"""
        return bool(str(getattr(self, "_focus", "") or ""))

    def focus_empty(self) -> bool:
        """焦点态下这一条会话**一条记录都没有**（此时屏上是"没有找到这一轮记录"）。"""
        return (self.focus_active() and not self._matching_tasks()
                and not (self._records is not None and self._records.events_read))

    def _matching_tasks(self) -> list:
        """只按 `session_id` 过滤（**不**退回其它会话）——筛选与空态共用的唯一判据。"""
        if self._records is not None and self._records.current_mode is not None:
            return list(self._tasks)
        tasks = sorted(self._tasks, key=lambda task: task.started, reverse=True)
        focus = str(getattr(self, "_focus", "") or "")
        if not focus:
            return tasks
        return [task for task in tasks
                if str(getattr(task, "session_id", "") or "") == focus]

    def _visible_tasks(self) -> list:
        tasks = self._matching_tasks()
        return tasks if self._records is not None and self._records.current_mode is not None else tasks[:MAX_ROWS]

    def _sync_focus_copy(self) -> None:
        """焦点态的**文案与出口**：空态标题/说明换成人话，并露出「看全部记录」。

        三种世界各说各的，不能互相借用：没有任务（EMPTY_*）、这一条会话没有记录
        （FOCUS_EMPTY_*）、有记录（正常列表 + 副标题那句筛选说明）。
        """
        focused = self.focus_active()
        self.show_all_btn.setVisible(focused)
        if self.is_loading():
            self.empty_title.setText("正在读取任务记录…")
            self.empty_label.setText("")
        elif self._records is not None and not self._tasks and (
                self._records.events_read
                or (self._records.page is not None and self._records.page.before is not None)):
            self.empty_title.setText("已读取会话事件，这里没有可展示的任务")
            more = self._records.page is not None and self._records.page.before is not None
            self.empty_label.setText(
                "可继续读取更早的消息，寻找其中的任务记录。" if more
                else "已到最早保留的消息。")
        elif focused and not self._matching_tasks():
            self.empty_title.setText(FOCUS_EMPTY_TITLE)
            self.empty_label.setText(
                "这条会话没有可读记录。可选择其它会话。"
                if self._records is not None and self._records.current_mode is not None else FOCUS_EMPTY_HINT)
        else:
            self.empty_title.setText(EMPTY_TITLE)
            self.empty_label.setText(EMPTY_HINT)

    def _empty_box_wanted(self, tasks: list | None = None) -> bool:
        """空态那行字这一刻该不该占着屏。

        "这一条会话没有记录"**单独成立**：它是一句结论，不因为上面还有活动任务就消失
        （那会让用户在一张只列着活动任务的页面上以为自己看到的是这一轮的记录）。
        """
        if self._records is not None and not self.error_label.isHidden():
            return False
        visible = self._visible_tasks() if tasks is None else tasks
        if not visible and self._records is not None and self._records.events_read:
            return True
        return self.focus_empty() or (not visible and not self.jobs_visible())

    def _clear_rows(self) -> None:
        """把列表收起来（行控件回池子，**不拆**：重建成本就是这么省下来的）。

        焦点如果在被收起来的那一行上，交还给「刷新」（和重排同一条纪律：不许让它
        掉到一个谁也说不清的地方）。
        """
        anchor = self._focus_anchor()
        self._header_widgets = []
        self._slots = []
        while self._body_layout.count() > 1:
            item = self._body_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
        self._restore_focus(anchor)

    def _sync_history_head(self) -> None:
        """历史区标题：有记录时带上条数，空时只留标题（不写 0 条占位）。"""
        count = self.task_count()
        text = f"{HISTORY_HEAD_PREFIX} · {count} 条任务" if count else HISTORY_HEAD_PREFIX
        if self.history_head.text() != text:
            self.history_head.setText(text)

    def _render_rows(self, *, now: datetime | None = None) -> None:
        # 统一时间倒序：最新的一条在最上面（跨天也不会出现"今天的在上面、昨天的插在
        # 中间"这种按批次顺序的排列），日期组头跟着分组走。
        tasks = self._visible_tasks()
        self._sync_history_head()
        self._sync_focus_copy()
        # 空态的判据是"这一页真的什么都没有"：有活动任务时由上面那一块占着，不写空话；
        # "这一条会话没有记录"是例外，它自己就是一句要说出来的话。
        self._empty_box.setVisible(self._empty_box_wanted(tasks))
        # 空态垂直居中：没有任务时把列表让出来，让这行字占满剩余空间居中显示
        self.scroll.setVisible(bool(tasks))
        self._sync_slack()
        today = (now or _local_now()).date()
        plan: list[tuple[str, object]] = []
        current_day = None
        for task in tasks:
            day = task.started.astimezone().date()
            if day != current_day:
                if current_day is not None:
                    plan.append(("gap", None))
                current_day = day
                plan.append(("header", _day_label(day, today)))
            plan.append(("row", task))
        self._place(plan)

    # ------------------------------------------------------------ 行池
    def _place(self, plan: list[tuple[str, object]]) -> None:
        """按 plan 把行/组头/间距摆进列表；**同样的序列不重排**，控件只改内容。

        池子里的控件一旦建好就不再拆：复用省掉的是"构造 25.0 + 析构 9.5 + 可见挂载
        41.8 ms"（A5 尾巴实测），其中约 23 ms 是每个新控件都要做的 QSS 规则匹配。

        焦点现场在**动任何一行之前**记下来：`_take_row()` 里的 `bind()` 会把那一行
        "装的是哪一条任务"改成新的，先 bind 再记就成了"记下了新内容"——重排之后
        拿它比对，永远看起来"没变"（这个坑实测踩过一次）。
        """
        anchor = self._focus_anchor()
        slots: list[QWidget] = []
        row_index = header_index = gap_index = 0
        headers: list[QLabel] = []
        for kind, payload in plan:
            if kind == "row":
                slots.append(self._take_row(row_index, payload))
                row_index += 1
            elif kind == "header":
                header = self._take_header(header_index, str(payload))
                header_index += 1
                headers.append(header)
                slots.append(header)
            else:
                slots.append(self._take_gap(gap_index))
                gap_index += 1
        self._header_widgets = headers
        if slots != self._slots:
            self._reorder(slots, anchor)
        # 摆好之后把视口里那几行的内容建出来（形状没变也要走：新滚进来的行可能是壳）
        self.materialize_visible()

    def _reorder(self, slots: list[QWidget], anchor: tuple | None = None) -> None:
        """槽位序列变了才动布局：按新顺序摆回去，**并且不让焦点跟着丢**。

        原来这里把槽位全部 `hide()` 再 `show()`：被藏起来的那一行当场交出焦点，焦点
        随机跳到下一个控件上（实测跳到「刷新」按钮——用户按着 Tab 找的一条任务，
        一刷新就"人没了"）。现在两条纪律：

        1. **留在场上的控件不 hide()**：它留在父级上、只是被摘下再插回布局，焦点不受
           影响（实测 `takeAt` / `insertWidget` 不动焦点，`hide()` 才动）；
        2. 被换下去的控件如果正带着焦点，重排之后把焦点交给**同一条任务**现在的位置；
           那条任务没了就落到第一行，一行都不剩就落到「刷新」（`_restore_focus`）。

        ``anchor`` 由 `_place()` 在 bind 之前记好传进来；直接调用时（`_clear_rows` 那条
        路自己记）这里兜底再记一次。
        """
        layout = self._body_layout
        keep = set(slots)
        if anchor is None:
            anchor = self._focus_anchor()
        while layout.count() > 1:
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None and widget not in keep:
                widget.hide()
        for widget in slots:
            layout.insertWidget(layout.count() - 1, widget)
            widget.show()
        self._slots = list(slots)
        self._restore_focus(anchor)

    # ------------------------------------------------------------ 视口里的行
    def materialize_visible(self) -> int:
        """把**视口里**那几行的内容建出来，返回这一次建了几行。

        首开那 71.7 ms 里最贵的一段是把 30 行 × 5 个子控件一次建完（实测 30.6 ms），
        而一屏只看得到 6–10 行（三档实测）；看不见的行没必要在第一帧付钱。**行壳一行不少**——
        60 行仍然是 60 个 Tab 站位，延迟的只有内容（`_TaskRow.materialize()`）。

        调用点（三条路，都会走到这里）：刷新摆好之后、进页/滚动/视口尺寸变化、以及
        行自己拿到焦点时的兜底。
        """
        viewport = self.scroll.viewport()
        # 页还没真正显示时视口高度是一个占位值（实测 28 px），行的 y 全是 0——
        # 按它判断"谁在视口里"会把 30 行全建出来（实测反而比原来更慢）。等真正显示了
        # 再判断：`showEvent` / 滚动 / 视口 Resize 都会再进来一次。
        if not viewport.isVisible():
            return 0
        height = viewport.height()
        if height <= 0:
            return 0
        built = 0
        pending: list[_TaskRow] = []
        for row in self.row_widgets():
            if row.is_materialized():
                continue
            top = row.mapTo(viewport, QPoint(0, 0)).y()
            if top >= height:
                break                      # 行按顺序摆着：后面全在视口下面
            if top + row.height() > 0:
                pending.append(row)
        if not pending:
            return 0
        # 一批行一起建：关掉 body 布局的重排与重绘，建完只重排一次（逐个建会让每一行
        # 都触发一次整表重排）。
        #
        # **必须防重入**：建行的时候 `show()`/`hide()` 会让视口发 Resize，事件过滤器又
        # 打回这里；内层若再读一次 `updatesEnabled()`（那时已经是 False）并在 finally
        # 里"恢复"成 False，整个抽屉就永久不再重绘——实测后果是一页行全是空白（症状是
        # 控件都有文字、有几何、`isVisible()` 为真，但一个像素都画不出来）。
        nested = self._materializing
        layout = self._body_layout
        self._materializing = True
        if not nested:
            layout.setEnabled(False)
            self.setUpdatesEnabled(False)
        try:
            for row in pending:
                row.materialize()
                built += 1
        finally:
            self._materializing = False
            if not nested:
                self.setUpdatesEnabled(True)
                layout.setEnabled(True)
        return built

    def capture_focus_anchor(self) -> tuple | None:
        """外部刷新前记下焦点所在任务与角色（供异步结果回来后恢复）。"""
        return self._focus_anchor()

    def restore_focus_anchor(self, anchor: tuple | None) -> bool:
        """结果回来后把焦点交还给同一条任务；那条任务不在这一页返回 False、不抢焦点。"""
        if anchor is None:
            return False
        key, role = anchor
        return self._focus_task(key, role, fallback=False)

    def _focus_anchor(self) -> tuple | None:
        """焦点此刻落在哪一条任务上：``(任务键, 角色)``；不在行里就是 None。"""
        focused = QApplication.focusWidget()
        if focused is None:
            return None
        for widget in self._slots:
            if isinstance(widget, _TaskRow):
                role = widget.focus_role(focused)
                if role:
                    return (widget.task_key(), role)
        return None

    def _focus_task(self, key, role: str, *, fallback: bool) -> bool:
        rows = [widget for widget in self._slots if isinstance(widget, _TaskRow)]
        focused = QApplication.focusWidget()
        for row in rows:
            if row.focus_role(focused) and row.task_key() == key:
                return True
        target = next((row for row in rows if row.task_key() == key), None)
        if target is None and fallback:
            target = rows[0] if rows else None
        if target is None:
            if fallback:
                self.refresh_btn.setFocus(Qt.FocusReason.OtherFocusReason)
            return False
        # 先把内容建出来再给焦点：免得"给焦点 → focusInEvent 建内容 → 建的过程把这行
        # 藏了一下 → 焦点又跑了"这一串
        target.materialize()
        target.setFocus(Qt.FocusReason.OtherFocusReason)
        if role == "menu" and target.menu_button.isVisible():
            # 原来焦点在 `⋯` 上：交还给 `⋯`（行拿到焦点之后它才重新露出来）
            target.menu_button.setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    def _restore_focus(self, anchor: tuple | None) -> None:
        """重排/收起之后把焦点交还给**同一条任务**（换位置就跟着换）。

        判据是"焦点所在的那一行**现在装的是不是同一条任务**"，不是"焦点还在某一行上"：
        行是按序号复用的，刷新时列表里插进一条新任务，被聚焦的那枚壳会原地换成别的
        任务——那对用户来说就是"我盯着的那条被换掉了"。所以：

        - 焦点还在装同一条任务的行上 → 一个指头都不许动（抢焦点是另一种 bug）；
        - 那枚壳现在装了别的任务 / 那条任务没了 → 把焦点交给装同一条任务的行，
          没有则第一行；
        - 一行都不剩 → 「刷新」（这一页上唯一"再做一次"的东西）。
        """
        if anchor is None:
            return
        key, role = anchor
        self._focus_task(key, role, fallback=True)

    def _move_row_focus(self, row, key) -> bool:
        """方向键在可见行之间移动焦点（上下 / Home / End，不绕回）。"""
        rows = self.row_widgets()
        if row not in rows:
            return False
        index = rows.index(row)
        if key == Qt.Key.Key_Up:
            target_index = max(0, index - 1)
        elif key == Qt.Key.Key_Down:
            target_index = min(len(rows) - 1, index + 1)
        elif key == Qt.Key.Key_Home:
            target_index = 0
        elif key == Qt.Key.Key_End:
            target_index = len(rows) - 1
        else:
            return False
        target = rows[target_index]
        target.materialize()
        target.setFocus(Qt.FocusReason.TabFocusReason)
        self.scroll.ensureWidgetVisible(target, 0, LIST_GAP)
        return True

    def engine_applied(self):
        if self._records is None:
            return
        self._records.reset()
        self._focus = ""
        if self.isVisible():
            self.refresh()
        else:
            self._records.sync_mode()

    # ------------------------------------------------------------ 首帧 / 滚动
    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        """进页这一刻就把视口里的行建出来。

        `_place()` 在页还不可见时跑（面板先刷新再切页），那时的几何是零，`mapTo` 判不出
        谁在视口里；所以进页后再补一遍——这就是"第一次真正可见时才建"的那一下。
        """
        super().showEvent(event)
        if self._records is not None:
            self._records.resume()
        self.materialize_visible()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._records is not None:
            self._records.pause()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().changeEvent(event)
        records = getattr(self, "_records", None)
        if event.type() == QEvent.Type.StyleChange and records is not None:
            records.refresh_theme()

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        """视口尺寸变了（窗口拉大/拉小）也要把新露出来的行建出来。"""
        if obj is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            self.materialize_visible()
        return super().eventFilter(obj, event)

    def _on_scrolled(self, _value: int) -> None:
        """滚动一动：重算吸附组头，并把滚进视口的那几行建出来。"""
        self._sync_sticky_header()
        self.materialize_visible()

    def _take_row(self, index: int, task) -> _TaskRow:
        while len(self._row_pool) <= index:
            # 建的时候不挂父级：属性写完之后再进布局，QSS 只匹配一次
            self._row_pool.append(_TaskRow())
        row = self._row_pool[index]
        row.bind(task)
        row.set_navigation(self._move_row_focus)
        return row

    def _take_header(self, index: int, text: str) -> QLabel:
        while len(self._header_pool) <= index:
            header = QLabel("", self)
            header.setObjectName("assistantTaskLogDate")
            header.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
            # 组头落在**行内文字**那条轴上（不是行框左缘）：改前它比所有文字左伸 12px，
            # 读起来像一行贴错位置的孤字。`DAY_HEADER_INDENT` 就是行内左内边距。
            header.setIndent(DAY_HEADER_INDENT)
            self._header_pool.append(header)
        header = self._header_pool[index]
        if header.text() != text:
            header.setText(text)
        return header

    def _take_gap(self, index: int) -> QWidget:
        while len(self._gap_pool) <= index:
            gap = QWidget(self)
            gap.setObjectName("assistantTaskLogGap")
            gap.setFixedHeight(DAY_GAP)
            self._gap_pool.append(gap)
        return self._gap_pool[index]

    # ------------------------------------------------------------ 组头吸附
    def sticky_header(self):
        """钉在视口顶的那枚组头（没有钉住时是 None）。"""
        if self._sticky is None or self._sticky.isHidden() or not self._sticky.text():
            return None
        return self._sticky

    def _sync_sticky_header(self) -> None:
        """把"当前这一组"的组名钉在视口顶：滚过组头之后它不该跟着滚走。

        判定只看几何：视口坐标里，最后一个 y <= 0 的组头就是"当前组"；它的真身一旦
        滚出视口（还没到下边界），就由浮层接手显示。滚动条一动就重算，代价是一次
        遍历组头（几十个控件封顶）。
        """
        if self._sticky is None:
            return
        headers = [widget for widget in self._header_widgets if widget.isVisible()]
        if not headers:
            self._sticky.hide()
            return
        viewport = self.scroll.viewport()
        current = None
        bottom = 0
        for header in headers:
            top = header.mapTo(viewport, QPoint(0, 0)).y()
            if top <= 1:
                current = (header, top)
        if current is None:
            # 第一个组头还在下方：不需要吸附
            self._sticky.hide()
            return
        header, top = current
        bottom = top + header.height()
        self._sticky.setText(header.text())
        self._sticky.setGeometry(0, 0, viewport.width(), header.height())
        # 真身还在视口里（哪怕只露一点）时不重复画一遍
        self._sticky.setVisible(bottom <= 1)
        self._sticky.raise_()

    # ------------------------------------------------------------ 查询（测试/面板用）
    def is_loading(self) -> bool:
        return self._records is not None and self._records.is_loading()

    def harness_rows(self) -> tuple:
        return self._records.all_rows() if self._records is not None and self._records.current_mode is not None else ()

    def task_count(self) -> int:
        if self._records is not None and self._records.current_mode is not None:
            return len(self._records.order)
        return len(self._tasks)

    def labels(self) -> list[str]:
        """当前展示的行文案（不含日期组头/空态/错误提示）。"""
        out = []
        for index in range(self._body_layout.count() - 1):
            widget = self._body_layout.itemAt(index).widget()
            if widget is not None and widget.objectName() == "assistantTaskLogRow":
                out.append(widget.row_text())
        return out

    def row_widgets(self) -> list:
        """当前展示的行控件（倒序用例读它们）。"""
        out = []
        for index in range(self._body_layout.count() - 1):
            widget = self._body_layout.itemAt(index).widget()
            if widget is not None and widget.objectName() == "assistantTaskLogRow":
                out.append(widget)
        return out

    def day_headers(self) -> list[str]:
        """当前展示的日期组头（视觉自审与分组用例读它）。"""
        out = []
        for index in range(self._body_layout.count() - 1):
            widget = self._body_layout.itemAt(index).widget()
            if widget is not None and widget.objectName() == "assistantTaskLogDate":
                out.append(widget.text())
        return out

    def empty_hint_visible(self) -> bool:
        """空态（标题 + 说明）此刻是不是露着。"""
        return not self._empty_box.isHidden()
