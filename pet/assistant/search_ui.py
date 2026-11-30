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
#: 结果区一次最多画几行（与 `RESULT_LIMIT` 同值；多出来的在脚下如实说一句）。
MAX_ROWS = RESULT_LIMIT

#: 结果区顶部那一行（三种状态各一句）。
SEARCHING_TEXT = "正在搜正文…"
NO_HIT_TEXT = "正文里没有命中"
#: 标题也一条都没命中时的同一句（说的是"这次查找整体没有结果"，不是"只搜了正文"）：
#: 只写「正文里没有命中」会让用户以为标题被搜过、只是正文没中——两句话是两件事。
NO_HIT_AT_ALL_TEXT = "标题和正文里都没有命中"
HIT_HEAD = "正文命中"
#: 失败那一行。**带上异常类型名**：只说"出错了"等于什么也没说。
ERROR_PREFIX = "正文搜索失败："
#: 三种"被上限撞到"的自述。一条都不许静默。
TRUNCATED_QUERY_TEXT = "查询太长，只搜了前面一段"
MORE_TAIL = "还有 {count} 条未列出"
SCAN_TAIL = "只搜了最近 {count} 个会话"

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
    """「角色 · 时间」那一行（时间走侧轨同一个相对时间函数）。"""
    when = format_relative_time(getattr(hit, "message_at", ""))
    role = role_label(getattr(hit, "role", ""))
    return f"{role} · {when}" if when else role


def hit_snippet(hit) -> str:
    """片段：内核已经裁好并打码（凭据不进索引），这里只做空白折叠。"""
    return " ".join(str(getattr(hit, "snippet", "") or "").split())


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
        self._activated = None   # type: ignore[assignment]

        layout = QVBoxLayout(self)
        layout.setContentsMargins(ROW_PAD_X, ROW_PAD_Y, ROW_PAD_X, ROW_PAD_Y)
        layout.setSpacing(ROW_INNER_GAP)
        self.title_label = QLabel("", self)
        self.title_label.setObjectName("assistant-search-title")
        self.title_label.setWordWrap(True)
        layout.addWidget(self.title_label)
        self.meta_label = QLabel("", self)
        self.meta_label.setObjectName("assistant-search-meta")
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
        self._activated = on_activate
        self.title_label.setText(hit_title(hit))
        self.meta_label.setText(hit_meta(hit))
        self.snippet_label.setText(hit_snippet(hit))
        self.setAccessibleName(f"{hit_title(hit)}：打开这条会话")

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
        return bool(self._activated(self._session_id, self._message_index))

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
    """

    activated = Signal(str, int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-search-results")
        self._rows: list[_HitRow] = []
        self._pool: list[_HitRow] = []
        self._head = ""
        self._note = ""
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
        self.note_label.hide()
        layout.addWidget(self.note_label)

    # ---- 状态 ------------------------------------------------------------
    def show_searching(self) -> None:
        """查询已经派出去了（结果还没回来）：一行状态，旧行立刻清掉。"""
        self._clear_rows()
        self.head_label.setText(SEARCHING_TEXT)
        self.head_label.show()
        self._note = ""
        self._sync_note()
        self.setVisible(True)

    def apply_report(self, report, *, titles_matched: bool = True) -> None:
        """把一份**完整**报告贴上屏（内核保证：取消时不会有报告）。

        ``titles_matched`` 是**列表那一半**的事实（标题/首条消息有没有命中）：没有时
        这句结论要说"标题和正文都没有"，否则用户会以为标题被搜过了。
        """
        hits = tuple(getattr(report, "hits", ()) or ())
        self._clear_rows()
        for hit in hits[:MAX_ROWS]:
            self._append(hit)
        if hits:
            self.head_label.setText(f"{HIT_HEAD} · {len(hits)} 条")
            self.head_label.show()
        else:
            self.head_label.setText(NO_HIT_TEXT if titles_matched else NO_HIT_AT_ALL_TEXT)
            self.head_label.show()
        self._note = "\n".join(self._notes_for(report, len(hits)))
        self._sync_note()
        self.setVisible(True)

    def show_error(self, text: str) -> None:
        """失败：一句人话（带异常类型名），不摆空表。"""
        self._clear_rows()
        self.head_label.setText(f"{ERROR_PREFIX}{str(text or '').strip()}")
        self.head_label.show()
        self._note = ""
        self._sync_note()
        self.setVisible(True)

    def clear_results(self) -> None:
        """清空并收起（空查询 / 面板释放）。不发布任何半张结果表。"""
        self._clear_rows()
        self.head_label.setText("")
        self._note = ""
        self._sync_note()
        self.hide()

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

    def _sync_note(self) -> None:
        self.note_label.setText(self._note)
        self.note_label.setVisible(bool(self._note))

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

    def _on_row_activated(self, session_id: str, message_index: int) -> bool:
        self.activated.emit(session_id, message_index)
        return True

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
    一个实例，别每次新建——那等于每次付一遍冷态）。它是懒的：真正要查之前不会
    import 内核、也不会碰会话目录。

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
        self._pending = value
        self._debounce.start()

    def run_now(self, text, *, limit=None) -> bool:
        """立刻查（跳过去抖；测试与"用户按了回车"这类显式动作）。返回是否真的起了查询。"""
        value = str(text or "")
        if not value.strip() or self._closed:
            return False
        self._debounce.stop()
        self._pending = value
        return self._launch(value, limit=limit)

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

        只做一次（`_warmed` 钉住）；失败只记日志——预热是旁路，第一次查询自己会付。
        """
        if self._warmed or self._closed:
            return False
        self._warmed = True

        def _work() -> None:
            try:
                searcher = self._provider()
                warm = getattr(searcher, "warm", None)
                if callable(warm):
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

    def _launch(self, text: str, *, limit=None) -> bool:
        self.cancel()
        token = self._token
        event = threading.Event()
        self._cancel = event
        self.started.emit(text)
        top = self._limit if limit is None else max(0, int(limit))
        thread = threading.Thread(
            target=self._work, args=(text, token, event, top),
            name="assistant-search", daemon=True)
        self._thread = thread
        thread.start()
        return True

    def _work(self, text: str, token: int, event: threading.Event, limit: int) -> None:
        """worker：只调内核，不碰任何 Qt 对象（结果经队列信号回 GUI）。"""
        try:
            searcher = self._provider()
            report = searcher.search(text, limit=limit, cancel=event)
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


__all__ = [
    "DEBOUNCE_MS", "HIT_HEAD", "MAX_ROWS", "NO_HIT_TEXT", "QSS_OBJECTS",
    "RESULT_LIMIT", "SEARCHING_TEXT", "ERROR_PREFIX", "SessionSearchController",
    "SessionSearchResults", "TRUNCATED_QUERY_TEXT", "hit_meta", "hit_snippet",
    "hit_title", "more_text", "role_label", "scan_text",
]
