# -*- coding: utf-8 -*-
"""会话**全文检索**的界面接线：worker + 令牌 + 结果区（D12 接线批）。

内核（`pet/assistant/session_search.py`）上一批已经交付，但它对界面零引用——
`panel.session_query()` 只过滤标题与 sidecar 的 `preview`（`_session_haystack`），
用户记得的那句话如果落在**正文**里，他一条也搜不到。本模块补的就是这一段：

1. **查询在 worker 上跑**：内核的索引是内存缓存（热态约 2.4 ms / 冷态约 86 ms per
   1000 条），但冷态与"撞 300 会话上限"那一档是**能感觉到的**。搜索框是逐键触发的，
   所以查询一律丢进一条**短命 daemon 线程**，GUI 线程只收一份 `SearchReport`。
   同步实现会让用户每敲一个字就掉一帧——`tests/test_assistant_search_wiring.py` 用
   心跳定时器咬住这件事（搜索期间事件循环必须继续转）。
2. **令牌 + 取消**：连续输入会先 `cancel()` 上一个查询（`threading.Event`，内核的
   取消接口），再起新的。**迟到结果按令牌丢弃**——worker 万一没看见取消标记（或者
   干脆不实现取消），GUI 侧也不会把它的结果贴上屏。取消**不发布部分结果**：内核
   本身要么给完整报告、要么抛 `SearchCancelled`，这里不补"边搜边插行"的第二套语义。
3. **结果区是既有视觉语言的延伸**：一行标题（13/600）、一行「角色 · 时间」（12）、
   一行命中片段（12），没有卡片盒子、没有阴影、没有动画；色值/字号/圆角全部来自
   `assistant_styles.qss` 的既有令牌（本模块的 Python 侧**一个色值都不写**）。
4. **无结果也说话**：空查询不起查询（清空即取消并收起整块）；纯标点照常发（内核会
   退化成字面量子串）；超长查询截到内核上限并在下面如实说一句；撞条数/扫描上限同样
   如实说——不静默截断。
5. **结果多时能继续**：内核在报告里给出**同一查询**的续读游标，结果区摆一枚
   「继续显示」；下一页追加在已有行后面，不是把上一页换掉。续读失败不动上一页，
   只在脚下说这一页没读到。

**没有**：新偏好键、新设置项、常驻轮询、第二条结果总线。去抖是一枚**一次性**
`QTimer`（`DEBOUNCE_MS`），查询线程用完即弃（`shutdown()` 之后一条都不剩）。

成本边界（实测见 `docs/PR-REPORT-4.5-SEARCH-JOBS-UI-2026-10-31.md` §性能）：
- 每一次**生效的查询**多一次 `threading.Thread` 启停（约 0.1–0.2 ms）+ 一次内核
  `search()`；连续输入被去抖合并成一次，中间那些根本不起线程；
- 存在搜索结果区时，面板打开路径多一次控件构造（首开 `TaskLogDrawer` 那一档的
  量级，见报告），没有查询时它 `hide()` 且不占布局。
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..chat.utils import _short_title
from . import theme
from .cards import ROLE_ASSISTANT, ROLE_USER
from .chrome import format_relative_time

#: 生效前的去抖（毫秒）。逐键触发 + 冷态 86 ms/1000 条 ⇒ 每一步都发查询等于把
#: 打字的节奏变成磁盘节奏。180 ms 落在"停手就搜"与"不打断打字"之间（与内核报告
#: §五 建议的 150–250 ms 同一档）。
DEBOUNCE_MS = 180
#: 一次显示多少条命中（内核自己还有 `MAX_RESULTS=50` 的硬上限；界面层更小一档：
#: 20 条已经比一屏多，再多用户也不会往下读）。
RESULT_LIMIT = 20
#: 结果区一页最多画几行（= 内核一页的条数）；超出由内核的续读游标接着给，
#: 不是"画完这 20 条就没了"。
MAX_ROWS = RESULT_LIMIT

#: 结果区顶部那一行（三种状态各一句）。
SEARCHING_TEXT = "正在搜正文…"
NO_HIT_TEXT = "正文里没有命中"
#: 标题也一条都没命中时的同一句（说的是"这次查找整体没有结果"，不是"只搜了正文"）：
#: 只写「正文里没有命中」会让用户以为标题被搜过、只是正文没中——两句话是两件事。
NO_HIT_AT_ALL_TEXT = "标题和正文里都没有命中"
#: 续读的一页**空**了（库在翻页之间变了 / 排序键被删）：说这一页没有更多，
#: 而不是把上一页已经贴出来的行清成空表。
NO_MORE_PAGE_TEXT = "这一页没有更多匹配"
HIT_HEAD = "正文命中"
#: 失败那一行。**带上异常类型名**：只说"出错了"等于什么也没说。
ERROR_PREFIX = "正文搜索失败："
#: 三种"被上限撞到"的自述。一条都不许静默。
TRUNCATED_QUERY_TEXT = "查询太长，只搜了前面一段"
MORE_TAIL = "还有 {count} 条未列出"
SCAN_TAIL = "只搜了最近 {count} 个会话"

#: 失效命中的两个**真动作**（2026-12-05，审计榜第 8 条）。改前只有一句
#: 「这条消息已不在当前会话历史中」，同一条命中还能再点一次——知道去不了，却没有下一步。
RECOVERY_RESEARCH = "重新搜索当前关键词"
RECOVERY_OPEN_ONLY = "只打开该会话"
RECOVERY_NAME = "assistant-search-recovery"

#: 「继续显示」：结果多时的**唯一出路**（游标续读，不是再搜一遍，也不是无路可走）。
#: 空游标时按钮不出现——没有下一页就不摆一枚按了没反应的按钮。
MORE_BUTTON_TEXT = "继续显示"
MORE_PENDING_TEXT = "正在读取下一页…"
#: 续读失败那一句（上一页留在屏上；这一句只解释"这一页没读到"）。
MORE_ERROR_PREFIX = "读取下一页失败："
MORE_NAME = "assistant-search-more"

#: 角色 → 界面上的两个字（`cards.py` 的那两个常量是唯一来源，不在这里写字符串）。
ROLE_LABELS = {ROLE_USER: "你", ROLE_ASSISTANT: "助手"}

#: QSS 里认的 objectName（`assistant_styles.qss` 的「会话全文检索」段按它们取样式）。
QSS_OBJECTS = (
    "assistant-search-results",
    "assistant-search-head",
    "assistant-search-scroll",
    "assistant-search-body",
    "assistant-search-row",
    "assistant-search-title",
    "assistant-search-meta",
    "assistant-search-snippet",
    "assistant-search-note",
    RECOVERY_NAME,
    MORE_NAME,
)

#: 结果行的行内间距（4 栅格）与片段行与标题行的间距。
ROW_PAD_X = 12
ROW_PAD_Y = 8
ROW_INNER_GAP = 2
LIST_GAP = 2


def role_label(role: str) -> str:
    """消息角色 → 两个字（认不出的原样显示：不猜、也不藏起事实）。"""
    key = str(role or "")
    return ROLE_LABELS.get(key, key or "未知角色")


def more_text(count: int) -> str:
    return MORE_TAIL.format(count=max(0, int(count)))


def scan_text(count: int) -> str:
    return SCAN_TAIL.format(count=max(0, int(count)))


def hit_title(hit) -> str:
    """命中项的会话标题：**走既有的 `_short_title`**（`SearchHit` 提供同源兼容属性）。

    本模块不另写一套标题规则：自定义标题 → 首条用户消息 → 「新会话 · HH:MM」的
    优先级是聊天窗与侧轨共用的那一份。
    """
    try:
        return str(_short_title(hit) or "").strip()
    except Exception:  # noqa: BLE001 - 标题是展示层，读不出来就用内核给的原料
        return str(getattr(hit, "session_title", "") or "").strip()


def hit_meta(hit) -> str:
    """「回合 · 角色 · 时间」那一行（时间走侧轨同一个相对时间函数）。

    回合定位只在来源真有回合时出现（`hit.turn > 0`，Harness 转录才有）；旧引擎会话
    没有这个概念，仍显示原来的「角色 · 时间」——不拿消息序号冒充"第几轮"。
    """
    when = format_relative_time(getattr(hit, "message_at", ""))
    role = role_label(getattr(hit, "role", ""))
    try:
        turn = int(getattr(hit, "turn", 0) or 0)
    except (TypeError, ValueError):
        turn = 0
    parts = ([f"第 {turn} 轮"] if turn > 0 else []) + [role] + ([when] if when else [])
    return " · ".join(parts)


def hit_snippet(hit) -> str:
    """片段：内核已经裁好并打码（凭据不进索引），这里只做空白折叠。"""
    return " ".join(str(getattr(hit, "snippet", "") or "").split())


def open_hit(panel, session_id: str, message_index: int, message_id: str, *,
             only_session: bool = False) -> bool | str:
    """打开一条命中所在的会话；`only_session=True` 时**只开会话、不定位**那条消息。

    `only_session` 是失效命中的第二个出口（审计榜第 8 条）：那条消息已经不在历史里
    （或不在这条会话里），再拿它当锚点必然再失败一次；会话本身还在，就先把人送到会话。
    """
    target = str(session_id or "")
    if not target:
        return "搜索结果缺少会话标识。"
    if target.startswith("session:"):
        lane = getattr(panel, "_harness_lane", None)
        if lane is None:
            return "执行引擎无法连接。"
        if panel._busy or lane.turn is not None:
            if lane.fault is not None:
                return "执行引擎连接中断，请重新连接后再试。"
            return "当前回合仍在执行，结束后再试。"
        reasons: list[str] = []
        anchor = "" if only_session else message_id
        if lane.open_if_owned(target, message_id=anchor, on_failure=reasons.append) is not True:
            return reasons[0] if reasons else False
        if anchor:
            panel._reveal_message(anchor)
    else:
        if target != panel._current_session_id():
            if panel._busy:
                return "当前回合仍在执行，结束后再试。"
            if not panel.select_session(target) or panel._current_session_id() != target:
                return "会话可能已删除，或无法读取。"
        if not only_session:
            panel._reveal_message(int(message_index or 0))
    return True


# ---------------------------------------------------------------- 结果行
class _HitRow(QFrame):
    """一条命中：标题 / 「角色 · 时间」/ 片段；点一下（或回车）打开那条会话。

    刻意不是一整行灰文、也不是卡片：三行字，行内没有底色，悬停才给一层
    `PRIMARY_SOFT`（与任务记录的行同一档）。**默认不可聚焦**之外没有别的花样——
    键盘用户 Tab 到它、回车打开，跳转目标与鼠标点击是同一条路。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-search-row")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._session_id = ""
        self._message_index = 0
        self._message_id = ""
        self._activated = None   # type: ignore[assignment]

        layout = QVBoxLayout(self)
        layout.setContentsMargins(ROW_PAD_X, ROW_PAD_Y, ROW_PAD_X, ROW_PAD_Y)
        layout.setSpacing(ROW_INNER_GAP)
        self.title_label = QLabel("", self)
        self.title_label.setObjectName("assistant-search-title")
        self.title_label.setWordWrap(True)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.title_label)
        self.meta_label = QLabel("", self)
        self.meta_label.setObjectName("assistant-search-meta")
        self.meta_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.meta_label)
        self.snippet_label = QLabel("", self)
        self.snippet_label.setObjectName("assistant-search-snippet")
        self.snippet_label.setWordWrap(True)
        self.snippet_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.snippet_label)

    # ---- 绑定 ------------------------------------------------------------
    def bind(self, hit, on_activate) -> None:
        self._session_id = str(getattr(hit, "session_id", "") or "")
        try:
            self._message_index = int(getattr(hit, "message_index", 0) or 0)
        except (TypeError, ValueError):
            self._message_index = 0
        self._message_id = str(getattr(hit, "message_id", "") or "")
        self._activated = on_activate
        title = hit_title(hit)
        meta = hit_meta(hit)
        snippet = hit_snippet(hit)
        self.title_label.setText(title)
        self.meta_label.setText(meta)
        self.snippet_label.setText(snippet)
        self.setAccessibleName(f"{title}：打开这条会话")
        self.setAccessibleDescription(
            "；".join(part for part in (title, meta, snippet) if part))
        self.setToolTip(f"{title}\n{meta}\n{snippet}" if snippet else f"{title}\n{meta}")

    def session_id(self) -> str:
        return self._session_id

    def message_index(self) -> int:
        return self._message_index

    def row_text(self) -> str:
        return "\n".join((self.title_label.text(), self.meta_label.text(),
                          self.snippet_label.text()))

    def activate(self) -> bool:
        if not self._session_id or not callable(self._activated):
            return False
        return bool(self._activated(self._session_id, self._message_index, self._message_id))

    # ---- 鼠标 / 键盘 -----------------------------------------------------
    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            self.activate()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.activate()
            return
        super().keyPressEvent(event)


# ---------------------------------------------------------------- 结果区
class SessionSearchResults(QFrame):
    """搜索结果区：一行状态 + 命中行 + 一行自述（上限/失败）。

    三态：**搜索中**（一行「正在搜正文…」）、**有结果**（N 行）、**没有结果**
    （一行「正文里没有命中」）。失败也是同一行位置的一句，带异常类型名。
    空查询时整块 `hide()`——不占位、不写"这里会显示结果"这种占位文案。

    **点不开的命中要给出下一步**（2026-12-05，审计榜第 8 条）：`_on_row_activated` 失败时，
    除了那句原因，还摆出两个**真动作**——「重新搜索当前关键词」（按现在输入框里的字立刻
    重搜一遍）与「只打开该会话」（不带上那条已经失效的锚点）。动作**没有实现就不出现**：
    没有查询、没有会话标识、或调用方没接这一路时，那一枚按钮根本不会被摆出来——不是灰着，
    也不是点了没反应。
    """

    def __init__(self, parent=None, *, open_hit=None, research=None, open_session=None,
                 load_more=None) -> None:
        super().__init__(parent)
        self._open_hit = open_hit
        self._research = research
        self._open_session = open_session
        self._load_more = load_more
        self.setObjectName("assistant-search-results")
        self._rows: list[_HitRow] = []
        self._pool: list[_HitRow] = []
        self._head = ""
        self._note = ""
        #: 最近一次**完整**报告的关键词（「重新搜索当前关键词」按它重来）。
        self._query = ""
        self._failed_session = ""
        #: 已经贴在屏上的命中条数（跨续读页累计；标题与"还有 N 条"按它算）。
        self._shown = 0
        #: 最近一页的续读事实（下一页的游标；空 = 没有下一页）。
        self._cursor = ""
        self.hide()
        self._build()

    # ---- 构建 ------------------------------------------------------------
    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.head_label = QLabel("", self)
        self.head_label.setObjectName("assistant-search-head")
        self.head_label.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
        layout.addWidget(self.head_label)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("assistant-search-scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget(self.scroll)
        body.setObjectName("assistant-search-body")
        self._body_layout = QVBoxLayout(body)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(LIST_GAP)
        self._body_layout.addStretch(1)
        self.scroll.setWidget(body)
        layout.addWidget(self.scroll, 1)

        self.note_label = QLabel("", self)
        self.note_label.setObjectName("assistant-search-note")
        self.note_label.setWordWrap(True)
        self.note_label.setTextFormat(Qt.TextFormat.PlainText)
        self.note_label.hide()
        layout.addWidget(self.note_label)

        # 「继续显示」：续读下一页（游标由内核的完整报告给出）。没有下一页就不摆出来。
        self.more_button = self._action_button(MORE_BUTTON_TEXT, MORE_NAME)
        self.more_button.clicked.connect(lambda _checked=False: self._on_more())
        self.more_button.hide()
        layout.addWidget(self.more_button, 0, Qt.AlignmentFlag.AlignLeft)

        # 两个出口：按需建、按需显（见类文档最后一段）。默认整行收着，不占位。
        # 竖排（不是并列）：侧栏窄到 200px 时并排放不下两枚完整中文按钮，宁可上下
        # 各占一行，也不裁字。
        self._recovery = QWidget(self)
        self._recovery.setObjectName("assistant-search-recovery-row")
        recovery_row = QVBoxLayout(self._recovery)
        recovery_row.setContentsMargins(0, 0, 0, 0)
        recovery_row.setSpacing(4)
        self.research_button = self._action_button(RECOVERY_RESEARCH)
        self.open_session_button = self._action_button(RECOVERY_OPEN_ONLY)
        self.research_button.setAccessibleDescription("按当前输入框里的关键词重新搜索正文")
        self.open_session_button.setAccessibleDescription("只打开这条会话，不定位已失效的消息")
        self.research_button.clicked.connect(lambda _checked=False: self._on_research())
        self.open_session_button.clicked.connect(lambda _checked=False: self._on_open_session())
        recovery_row.addWidget(self.research_button, 0, Qt.AlignmentFlag.AlignLeft)
        recovery_row.addWidget(self.open_session_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._recovery.hide()
        layout.addWidget(self._recovery)

    @staticmethod
    def _action_button(text: str, name: str = RECOVERY_NAME):
        from PySide6.QtWidgets import QPushButton

        button = QPushButton(text)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAutoDefault(False)
        button.setDefault(False)
        return button

    # ---- 状态 ------------------------------------------------------------
    def _reset_more(self) -> None:
        self.more_button.setText(MORE_BUTTON_TEXT)
        self.more_button.setEnabled(True)
        self.more_button.hide()

    def show_searching(self) -> None:
        """查询已经派出去了（结果还没回来）：一行状态，旧行立刻清掉。"""
        self._clear_rows()
        self._hide_recovery()
        self._shown = 0
        self._cursor = ""
        self._reset_more()
        self.head_label.setText(SEARCHING_TEXT)
        self.head_label.show()
        self._note = ""
        self._sync_note()
        self.setVisible(True)

    def apply_report(self, report, *, titles_matched: bool = True, append: bool = False) -> None:
        """把一份**完整**报告贴上屏（内核保证：取消时不会有报告）。

        ``titles_matched`` 是**列表那一半**的事实（标题/首条消息有没有命中）：没有时
        这句结论要说"标题和正文都没有"，否则用户会以为标题被搜过了。

        ``append=True`` 是**续读下一页**：已有的行不清、不重复；标题按累计条数说，
        游标换成这一页报告带的那个。空的一页（库在翻页之间变了）如实说"这一页没有
        更多匹配"，不把上一页的行清掉。
        """
        hits = tuple(getattr(report, "hits", ()) or ())
        if not append:
            self._clear_rows()
            self._hide_recovery()
            self._shown = 0
        self._query = str(getattr(report, "query", "") or "")
        painted = hits[:MAX_ROWS]
        for hit in painted:
            self._append(hit)
        self._shown += len(painted)
        self._cursor = str(getattr(report, "cursor", "") or "")
        if self._shown:
            head = f"{HIT_HEAD} · {self._shown} 条" if append else f"{HIT_HEAD} · {len(painted)} 条"
            self.head_label.setText(head)
        elif append:
            self.head_label.setText(NO_MORE_PAGE_TEXT)
        else:
            self.head_label.setText(NO_HIT_TEXT if titles_matched else NO_HIT_AT_ALL_TEXT)
        self.head_label.show()
        self._note = "\n".join(self._notes_for(report, self._shown))
        self._sync_note()
        self._sync_more(report)
        self.setVisible(True)

    def show_more_pending(self) -> None:
        """续读已经派出去了：按钮不许再按第二下（第二页回来时重新求值）。"""
        if self.more_button.isHidden():
            return
        self.more_button.setEnabled(False)
        self.more_button.setText(MORE_PENDING_TEXT)

    def show_more_error(self, text: str) -> None:
        """续读失败：**不动上一页**，只在脚下说这一页没读到（按钮恢复可再试）。"""
        self.more_button.setText(MORE_BUTTON_TEXT)
        self.more_button.setEnabled(True)
        self._sync_note(f"{MORE_ERROR_PREFIX}{str(text or '').strip()}")

    def show_error(self, text: str) -> None:
        """失败：一句人话（带异常类型名），不摆空表。"""
        self._clear_rows()
        self._hide_recovery()
        self._shown = 0
        self._cursor = ""
        self._reset_more()
        self.head_label.setText(f"{ERROR_PREFIX}{str(text or '').strip()}")
        self.head_label.show()
        self._note = ""
        self._sync_note()
        self.setVisible(True)

    def clear_results(self) -> None:
        """清空并收起（空查询 / 面板释放）。不发布任何半张结果表。"""
        self._clear_rows()
        self._hide_recovery()
        self._query = ""
        self._shown = 0
        self._cursor = ""
        self._reset_more()
        self.head_label.setText("")
        self._note = ""
        self._sync_note()
        self.hide()

    # ---- 续读 ------------------------------------------------------------
    def _sync_more(self, report) -> None:
        """有下一页游标才摆「继续显示」；按钮上的字与可用性回到默认档。"""
        self.more_button.setText(MORE_BUTTON_TEXT)
        self.more_button.setEnabled(True)
        self.more_button.setVisible(bool(getattr(report, "has_more", False)) and bool(self._cursor))

    def has_more(self) -> bool:
        """现在**真的**能续读（测试与探针读它；按钮可见性由同一份事实推出来）。

        判据用 `isHidden()` 而不是 `isVisible()`：面板/侧栏没显示时子控件的 `isVisible()`
        一律是 False，那会把"有下一页"读成"没有"。
        """
        return bool(self._cursor) and not self.more_button.isHidden()

    def more_cursor(self) -> str:
        return self._cursor

    def _on_more(self) -> None:
        if not callable(self._load_more) or not self._cursor:
            return
        self._load_more(self._query, self._cursor)

    # ---- 上限自述 --------------------------------------------------------
    @staticmethod
    def _notes_for(report, shown: int) -> list[str]:
        """撞到上限就说出来（三条各自一句，顺序 = 用户能理解的范围由大到小）。"""
        notes: list[str] = []
        if bool(getattr(report, "truncated_scan", False)):
            notes.append(scan_text(getattr(report, "scanned_sessions", 0)))
        try:
            total = int(getattr(report, "total_matches", 0) or 0)
        except (TypeError, ValueError):
            total = shown
        if bool(getattr(report, "truncated_results", False)) and total > shown:
            notes.append(more_text(total - shown))
        if bool(getattr(report, "truncated_query", False)):
            notes.append(TRUNCATED_QUERY_TEXT)
        return notes

    def _sync_note(self, activation_error: str = "") -> None:
        text = "\n".join(filter(None, (activation_error, self._note)))
        self.note_label.setText(text)
        self.note_label.setVisible(bool(text))

    # ---- 失效命中的下一步 -------------------------------------------------
    def _hide_recovery(self) -> None:
        self._failed_session = ""
        self._recovery.hide()

    def _show_recovery(self, session_id: str) -> None:
        """摆出**真能点**的出口；哪一种没有实现，就一枚都不摆（不是灰着）。"""
        self._failed_session = str(session_id or "")
        research = callable(self._research) and bool(self._query.strip())
        open_only = callable(self._open_session) and bool(self._failed_session)
        self.research_button.setVisible(research)
        self.open_session_button.setVisible(open_only)
        self._recovery.setVisible(research or open_only)

    def recovery_actions(self) -> dict:
        """现在**真的摆出来**的两个出口（读屏/测试用；没摆出来的不在这里）。"""
        actions = {}
        if self._recovery.isVisible():
            if self.research_button.isVisible():
                actions["research"] = self.research_button
            if self.open_session_button.isVisible():
                actions["open_session"] = self.open_session_button
        return actions

    def _on_research(self) -> None:
        if callable(self._research):
            self._hide_recovery()
            self._research()

    def _on_open_session(self) -> None:
        if not callable(self._open_session) or not self._failed_session:
            return
        session_id, self._failed_session = self._failed_session, ""
        if self._open_session(session_id) is True:
            self._sync_note()
            self._recovery.hide()
            return
        self._failed_session = session_id
        self._sync_note("这条会话也没打开：它可能已经不在了。")

    # ---- 行 --------------------------------------------------------------
    def _append(self, hit) -> None:
        if len(self._pool) > len(self._rows):
            row = self._pool[len(self._rows)]
        else:
            row = _HitRow()
            self._pool.append(row)
        row.bind(hit, self._on_row_activated)
        self._rows.append(row)
        self._body_layout.insertWidget(self._body_layout.count() - 1, row)
        row.show()

    def _clear_rows(self) -> None:
        for row in self._rows:
            self._body_layout.removeWidget(row)
            row.hide()
        self._rows = []

    def _on_row_activated(self, session_id: str, message_index: int, message_id: str) -> bool:
        """单一同步接收方：只有明确的 True 才表示打开成功，失败理由就地显示。"""
        result = self._open_hit(session_id, message_index, message_id) if self._open_hit else None
        if result is True:
            self._hide_recovery()
            self._sync_note()
            return True
        reason = result if isinstance(result, str) and result else "会话未能打开，请再试一次。"
        self._sync_note(f"打不开这条会话：{reason}")
        # 知道去不了，就得给下一步：重搜当前关键词 / 只打开这条会话。
        self._show_recovery(session_id)
        return False

    # ---- 查询（测试 / 探针 / 面板）--------------------------------------
    def row_count(self) -> int:
        return len(self._rows)

    def row_texts(self) -> list[str]:
        return [row.row_text() for row in self._rows]

    def row_session_ids(self) -> list[str]:
        return [row.session_id() for row in self._rows]

    def activate_row(self, index: int) -> bool:
        """按序号激活一行（测试与键盘用例的入口；越界返回 False）。"""
        try:
            row = self._rows[int(index)]
        except (IndexError, TypeError, ValueError):
            return False
        return row.activate()

    def head_text(self) -> str:
        return self.head_label.text()

    def note_text(self) -> str:
        return self._note

    def has_rows(self) -> bool:
        return bool(self._rows)


# ---------------------------------------------------------------- 控制器
class _Hop(QObject):
    """worker → GUI 的单向跳板（队列连接；面板销毁时 Qt 自己断）。

    一条共享跳板 + **令牌**判定就够了：迟到的结果带着旧 token 回来，`_on_done`
    直接丢掉。为每次查询建一个新 QObject 反而多一个"对象归属哪个线程"的失败面。
    """

    done = Signal(object, int)


class SessionSearchController(QObject):
    """把「用户敲了什么」变成「一次可取消的后台查询」的唯一入口。

    `searcher_provider` 是一个**无参可调用**：返回内核的 `SessionSearcher`（面板持
    一个实例，别每次新建——那等于每次付一遍冷态）。它是懒的：`warm()` 之前不会
    import 内核、也不会碰会话目录；`warm()` 自己在**调用线程（GUI）**上调用它一次
    （import 只许发生在这里，理由见 `warm()` 的 docstring）。

    三个信号：`started(query)`（查询真的进了 worker）、`ready(report)`（完整报告）、
    `failed(text)`（一句人话）。`settled()` 在一次查询**以任何方式**结束后发一次，
    面板据此知道"该不该收起搜索中那一行"。
    """

    started = Signal(str)
    ready = Signal(object)
    failed = Signal(str)
    settled = Signal()

    def __init__(self, searcher_provider, parent=None, *,
                 debounce_ms: int = DEBOUNCE_MS, limit: int | None = RESULT_LIMIT) -> None:
        super().__init__(parent)
        self._provider = searcher_provider
        self._limit = RESULT_LIMIT if limit is None else max(0, int(limit))
        self._token = 0
        self._cancel: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._pending = ""
        self._closed = False
        self._warmed = False
        self._hop = _Hop(self)
        self._hop.done.connect(self._on_done, Qt.ConnectionType.QueuedConnection)
        # 去抖：**一次性**定时器，重复 `query()` 只是把它重新起跑（合并连续输入）。
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(max(0, int(debounce_ms)))
        self._debounce.timeout.connect(self._fire)

    # ---- 公开面 ----------------------------------------------------------
    def query(self, text) -> None:
        """用户又敲了一个字：合并进去抖；空白等同于清空（取消 + 不发布）。"""
        value = str(text or "")
        if not value.strip():
            self.cancel()
            return
        if self._closed:
            return
        # 新输入立刻作废在途查询的令牌（不等去抖到点）：否则旧查询若在去抖窗口
        # 内回来，会带着仍有效的令牌贴到新关键词的结果区上。
        self.cancel()
        self._pending = value
        self._debounce.start()

    def run_now(self, text, *, limit=None, cursor=None) -> bool:
        """立刻查（跳过去抖；测试与"用户按了回车"这类显式动作）。返回是否真的起了查询。

        `cursor` 只给**同一查询的下一页**（结果区的「继续显示」传上一页报告的那个）；
        不给就是第一页。游标与查询对不上时内核会抛，这里照常走 failed 那一句。
        """
        value = str(text or "")
        if not value.strip() or self._closed:
            return False
        self._debounce.stop()
        self._pending = value
        return self._launch(value, limit=limit, cursor=cursor)

    def cancel(self) -> None:
        """取消在途查询（含还没到点的去抖）——**不发布任何结果**。"""
        self._debounce.stop()
        self._pending = ""
        self._token += 1
        event = self._cancel
        self._cancel = None
        if event is not None:
            event.set()

    def warm(self) -> bool:
        """把内核的冷态成本（解析会话正文）先付掉，返回是否真的起了一条预热线程。

        只做一次（`_warmed` 钉住）；失败只当没预热（不抛、也不记）——预热是旁路，
        坏了第一次查询自己会付、也会自己把错报给用户。

        **检索器在调用线程（= GUI 线程）上建，worker 只拿建好的对象**：`searcher_provider()`
        第一次调用会 import 内核与 harness 检索源（`session_search` / `harness_search` /
        `session`），那是这条路径上唯一的 import。把它留在 worker 里就是「后台线程 import」
        那族 `0xC0000005`（机理见 `heavy_imports` 的模块 docstring：后台线程 `marshal` 一个
        `.pyc` 与另一根线程的 GC 撞车，import 锁修不了）。所以 provider 在 `warm()` 里同步
        调用一次，线程体里只剩 `searcher.warm()`（解析会话文件，零 import）。

        顺带把第一次**查询**也变干净：provider 是同一个实例（面板缓存它），查询 worker 拿到
        的也是这个建好的 searcher。
        """
        if self._warmed or self._closed:
            return False
        self._warmed = True
        try:
            searcher = self._provider()
        except Exception:  # noqa: BLE001 - 预热是旁路，坏了不许影响第一次查询
            return False
        warm = getattr(searcher, "warm", None)
        if not callable(warm):
            return False

        def _work() -> None:
            try:
                warm()
            except Exception:  # noqa: BLE001 - 预热是旁路，坏了不许影响第一次查询
                pass

        threading.Thread(target=_work, name="assistant-search-warm", daemon=True).start()
        return True

    def shutdown(self) -> None:
        """面板释放：取消在途查询，并让**所有**迟到结果作废（令牌 +8 一次到位）。"""
        self._closed = True
        self.cancel()
        self._token += 1 << 8

    def is_busy(self) -> bool:
        """此刻有没有一个查询在 worker 上（`_cancel` 非空即"在途"）。"""
        return self._cancel is not None

    def token(self) -> int:
        return self._token

    # ---- 内部 -----------------------------------------------------------
    def _fire(self) -> None:
        text = self._pending
        self._pending = ""
        if text.strip():
            self._launch(text)

    def _launch(self, text: str, *, limit=None, cursor=None) -> bool:
        self.cancel()
        token = self._token
        event = threading.Event()
        self._cancel = event
        self.started.emit(text)
        top = self._limit if limit is None else max(0, int(limit))
        thread = threading.Thread(
            target=self._work, args=(text, token, event, top, str(cursor or "")),
            name="assistant-search", daemon=True)
        self._thread = thread
        thread.start()
        return True

    def _work(self, text: str, token: int, event: threading.Event, limit: int,
              cursor: str = "") -> None:
        """worker：只调内核，不碰任何 Qt 对象（结果经队列信号回 GUI）。"""
        try:
            searcher = self._provider()
            extra = {"cursor": cursor} if cursor else {}
            report = searcher.search(text, limit=limit, cancel=event, **extra)
        except Exception as exc:  # noqa: BLE001 - 取消走内核自己的类型判定
            if type(exc).__name__ == "SearchCancelled":
                return                       # 取消不发布任何结果（内核的承诺）
            report = exc
        self._hop.done.emit(report, token)

    def _on_done(self, payload, token: int) -> None:
        if self._closed or int(token) != self._token:
            return                            # 迟到结果按令牌丢弃
        self._cancel = None
        self._thread = None
        if isinstance(payload, Exception):
            self.failed.emit(f"{type(payload).__name__}: {payload}")
        else:
            self.ready.emit(payload)
        self.settled.emit()

    def __del__(self) -> None:  # pragma: no cover - 防御性，正常路径走 shutdown()
        try:
            event = getattr(self, "_cancel", None)
            if event is not None:
                event.set()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 用户操作留痕
RECEIPT_TIP = "这次检索只读，不改任何会话内容。"


def record_search_receipt(panel, report):
    """把一次**显式**检索手势记进对话流（`StepBar(action_receipt=True)`）。

    为什么走 StepBar：留痕是"用户做了什么"，不是消息、更不是工具调用。那套组件的
    `tool_call_count()` 恒为 0，撤回/计数都不认它——与目标条的「你的操作」同一份实现。
    查不动/没有面板/没有查询词时**什么都不放**（不摆一条空回执）。
    """
    if panel is None or report is None:
        return None
    query = str(getattr(report, "query", "") or "").strip()
    layout = getattr(panel, "conversation_layout", None)
    body = getattr(panel, "conversation_body", None)
    if not query or layout is None or body is None:
        return None
    hits = len(tuple(getattr(report, "hits", ()) or ()))
    tail = f"这一页 {hits} 条命中" if hits else "没有匹配"
    from .cards import StepBar

    row = StepBar(body, step_lines=1, action_receipt=True)
    row.add_line(f"你的操作 · 你检索了「{query}」：{tail}")
    row.setToolTip(RECEIPT_TIP)
    layout.insertWidget(max(0, layout.count() - 1), row)
    return row


__all__ = [
    "DEBOUNCE_MS", "HIT_HEAD", "MAX_ROWS", "MORE_BUTTON_TEXT", "MORE_ERROR_PREFIX",
    "MORE_NAME", "MORE_PENDING_TEXT", "NO_HIT_TEXT", "NO_MORE_PAGE_TEXT", "QSS_OBJECTS",
    "RECEIPT_TIP", "RECOVERY_OPEN_ONLY", "RECOVERY_RESEARCH", "RESULT_LIMIT",
    "SEARCHING_TEXT", "ERROR_PREFIX", "SessionSearchController",
    "SessionSearchResults", "TRUNCATED_QUERY_TEXT", "hit_meta", "hit_snippet",
    "hit_title", "more_text", "record_search_receipt", "role_label", "scan_text",
]
