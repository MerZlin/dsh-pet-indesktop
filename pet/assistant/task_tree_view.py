"""输入栏上方活动坞（`subtasks` 槽）里的子任务视图：列表 + 展开（含 child 自己的工具行）
+ **单停这一个** + **整批停止** + **继续这条**。不是弹窗，也不进正文消息流。

* 块头一行摘要，展开才列出子任务；没有子任务时不占位；有角色（鱼群派出来的）时标题是
  「鱼群」，否则还是「子任务」，右侧那一格由各自的状态数出来（在跑 / 排队 / 未回报 /
  已完成），**不反推**（"总数 − 在跑 = 已结束"曾经把一整批排队中的 child 说成已结束）；
* 每个子任务一行状态；有角色的行写角色名（任务描述进悬停提示），排队中的行写「排队中」；
  点这一行才读 `task.read` 那次调用的结果体
  （产物，同一份权威 blob），以及**这个 child 自己的工具行**（`task.read` RPC：
  工具名 + 目标 + 结果 + 耗时，不带参数正文）；展开还有角色、执行模型与它自己上报的
  最近一步（全是**快照**，不查当前鱼群目录）；
* 取消是**这一个 child** 的：行上的按钮走 `task.cancel`（服务端按
  `(parentTurnId, parentSessionId)` 核对所有权），受理/拒绝/超时三种结局都如实写在
  这一行上。RPC 可能有 20 s 的排空，所以它在工作线程里跑、用队列信号回到 GUI 线程；
  列表底那一行是**整批**：逐项走同一个 `task.cancel`（不新增 RPC、不新增终态），
  再把"全部 / 部分 / 超时"汇总成一句；
* 「继续这条」是**同一个 child 的续跑**（`task.resume`，H 侧 `resume_child`）：只出现在
  已经收尾的相位（`task_resume.verdict`），受理（在跑 / 排队）与拒绝（还在跑、结果未知、
  没有角色快照、引擎重启过、名额满）都写在行上，且拒绝那句是中文 + 服务端原话；
  同一个 child 不会被并发续跑两次（按钮单飞 + `task_resume.SingleFlight`）；
* 读也是**展开时在工作线程里问**的（`task.read` 的客户端超时 45 s，同步读等于把界面
  冻在展开那一拍）：回音带**控件代次**回到 GUI 线程，迟到的答案不覆盖新事实、也不去
  碰已经销毁的控件；读失败留着原因，**收起再展开就重试**——一次断链不许把这一行钉死。
  同一个 child **只许一条在飞**：读在飞时再怎么收起/展开都只记意图，落地时才补发。
* **工作线程不携带控件**（2026-12-10，2026-12-11 收口）：读 / 单停 / 续跑 / 整批停止这四条
  线程只算纯数据，结局经 `offthread.ResultPort` 投回 GUI 线程，由面板**按 child id 找回
  当前那一行**再落地；行已经不在了就记一句「那一行已经不在了」并丢弃。**订阅回调线程也是
  同一族**（它的回调由客户端读线程调用，不是 GUI 线程）：实时摘要同样只投纯文本，由 GUI
  线程写进这一行；实时那一句是易失的，行没了就丢弃、不记「结局丢了」。理由不是洁癖：摘行是
  `setParent(None)` + `deleteLater()`，摘掉之后 Python 侧就是那一行的唯一持有者，
  工作线程闭包若是最后一份引用，C++ 析构就发生在非 GUI 线程上——正是
  `pet/qt_delivery.py` 记着的那族 `0xC0000374` 堆腐蚀。投递口本身也是同一条纪律：worker
  拿到的句柄不持有跳板，跳板的强引用在 GUI 侧（`offthread._REACH`），面板先死、worker
  后收口时 wrapper 的最后一次释放仍发生在 GUI 线程。
* 同一条 child 的新事实（状态/额度/note 变了）落在**同一个控件**上，用户展开的明细
  不会被重画吃掉；控件按稳定键复用，换 child 才换代。

判定全部来自 `pet.assistant.task_tree`（纯函数），这里只画。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from functools import partial
from typing import NamedTuple

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..token_scale import compact_tokens
from . import offthread
from . import task_tree
from . import task_resume
from . import theme
from . import human_error
from .settings_copy import FISH_DUTY_LABELS
from .activity_dock import (
    STATE_DONE,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
    STATE_STOPPED,
    ActivityHeader,
    ActivitySection,
    StatusGlyph,
    state_word,
)
from .background_view import (
    InlineConfirm,
    InlineDisclosure,
    InlineFields,
    InlineLog,
    InlineText,
    inline_action,
    inline_margins,
)

PANEL_OBJECT = "assistant-subtask-panel"
ROW_OBJECT = "assistant-subtask-row"
ROW_TEXT_OBJECT = "assistant-subtask-text"
ROW_STATE_OBJECT = "assistant-subtask-state"
ROW_DETAIL_OBJECT = "assistant-subtask-detail"
ROW_BUTTON_OBJECT = "assistant-subtask-action"

#: 标题行那几个字 + 每行右侧的"必要状态"（只在异常/等待那一侧出现；在跑与完成由
#: 图形自己说，不再写一遍字）。
HEADER_TITLE = "子任务"
#: 有角色的那批 child（鱼群派出来的）用这个标题；一个角色都没有时仍旧是「子任务」。
FISH_TITLE = "鱼群"
STOP_TEXT = "停止"
STOP_SCOPE = "只停这一个子任务：本回合和别的子任务继续跑。"
STOP_PENDING_TEXT = "停止中…"
#: 列表底那一行：一次停掉列表里所有还在跑 / 排队的 child（逐项 `task.cancel`）。
STOP_ALL_TEXT = "全部停止"
STOP_ALL_SCOPE = "停掉列表里所有还在跑或排队的子任务：本回合自己继续。"
STOP_ALL_PENDING_TEXT = "正在逐个停止…"

#: 展开列表的兜底上限（没有可用高度读数时，例如单测直接构造面板）与最小可见行高。
DEFAULT_LIST_MAX_HEIGHT = 224
LIST_MIN_HEIGHT = 24

#: 一根工作线程的名字（`task.read` 与 `task.cancel` 各一根，取结局时按名字认）。
READ_THREAD_NAME = "assistant-subtask-read"
#: 「停止这一个」那根线程（`task.cancel`；与整批停止分开，便于测试按名字认）。
CANCEL_THREAD_NAME = "assistant-subtask-cancel"
#: 「全部停止」那根线程（逐项顺序取消；与单停的线程分开，便于测试按名字认）。
STOP_ALL_THREAD_NAME = "assistant-subtask-stop-all"
#: 「继续这条」那根线程（`task.resume`；与停止分开，取结局时按名字认）。
RESUME_THREAD_NAME = "assistant-subtask-resume"

#: 跳板上的 `kind`：一次 `task.read` / 一次 `task.cancel` / 一次 `task.resume` / 一次整批停止
#: / 一行实时摘要（订阅回调线程发来的，**易失**：没有归处就算了，不记账）。
KIND_READ = "read"
KIND_CANCEL = "cancel"
KIND_RESUME = "resume"
KIND_STOP_ALL = "stop_all"
KIND_LIVE = "live"
#: `kind` 在界面与日志里那两个字（"丢弃"那句的主语只写一遍）。实时摘要不在表里：
#: 它没有"结局"这回事，行没了就直接丢（见 `_on_result_posted`），不该占一句「结局丢了」。
KIND_LABELS = {
    KIND_READ: "读取",
    KIND_CANCEL: "停止",
    KIND_RESUME: "续跑",
    KIND_STOP_ALL: "整批停止",
}
#: 结局回来时那一行已经不在了（这一批 child 被换掉）：不是静默吞掉，也不是猜它属于谁。
DROPPED_TEXT = "那一行子任务已经不在了（这一批刚被换掉）：这次的{}没有落到任何一行"
#: 这一行不挂在面板上：结局没有地方回写（防的是"点了之后永远停在续跑中"）。
NO_PORT_TEXT = "没有发出去：这一行没有接上界面（结局没有地方回写）"

#: 「继续这条」的文案只有一处：`task_resume` 既写着行上那几个字，也写着失败那句中文。
RESUME_TEXT = task_resume.RESUME_TEXT
RESUME_PENDING_TEXT = task_resume.RESUME_PENDING_TEXT

#: 行内状态图形的左侧缩进与到任务名的间隙（行文字与卡片左边缘仍是一条线）
ROW_GLYPH_INSET = 1
ROW_GLYPH_GAP = 8

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ChildReadResult:
    """一次 `task.read` 的回音：**控件代次** + 答案（或失败原因）。

    从工作线程整体替换进这一行（一个不可变对象），GUI 侧只取一次就画：不读半新半旧的
    两个字段，也不需要"先检查再使用"的时序。
    """

    generation: int = 0
    task_id: str = ""
    view: object = None
    error: str = ""


def _row_key(row) -> tuple:
    """同一 child 跨两次折叠的稳定键：有 task id 用 id，没有 id 的按它在流里的次序。"""
    task_id = str(getattr(row, "task_id", "") or "")
    if task_id:
        return ("task", task_id)
    return ("row", int(getattr(row, "order", 0) or 0))


class _ReadState:
    """一行 `task.read` 的**纯 Python** 状态：控件代次 / 在飞条数 / 最近一次答案。

    为什么单独一个对象而不住在行上：读在工作线程里跑，线程手里只许有它。行是 QWidget，
    工作线程一旦持有这一行，行被摘掉之后"最后一份 Python 引用"就在工作线程里放手，
    C++ 析构随之发生在非 GUI 线程上（`pet/qt_delivery.py` 记的那族堆腐蚀）。
    一把锁保护三个字段：工作线程只调 `begin` / `settle`，GUI 线程调 `invalidate`。
    """

    __slots__ = ("lock", "generation", "in_flight", "result")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.generation = 0
        self.in_flight = 0
        self.result = None

    def begin(self) -> int:
        """占一个"在飞"名额并换一代；返回这一次读的代次。"""
        with self.lock:
            self.generation += 1
            self.in_flight += 1
            return self.generation

    def settle(self, result) -> None:
        """工作线程：还名额；同代才落答案（旧代的答案只用来收口，不覆盖新事实）。"""
        with self.lock:
            self.in_flight = max(0, self.in_flight - 1)
            if result.generation == self.generation:
                self.result = result

    def invalidate(self) -> None:
        """换代：旧答案作废；还在飞的那一条仍旧占着名额（落地时补发新的那次读）。"""
        with self.lock:
            self.generation += 1
            self.result = None


class _Posted(NamedTuple):
    """跳板上的一次投递：只带 `kind` + child id + 纯数据（worker 帧里只有它）。

    投递口是 `offthread.ResultPort`（`Signal(object)`）：一次结局合成一个不可变的载荷，
    GUI 线程按 `kind` 分派、按 child id 找回**当前**那一行。
    """

    kind: str
    task_id: str
    payload: object


def _off_thread(work, *, name: str) -> None:
    """起一根短命工作线程：`work` 里只许算纯数据、只许 `_deliver`。

    **不许碰任何 Qt 对象，也不许闭包这一行**（或者它的任何一个子控件）。理由就是
    `offthread.ResultPort` 那段：闭包持有控件，等于把"最后一次释放发生在哪个线程"交给
    工作线程。
    """
    threading.Thread(target=work, name=name, daemon=True).start()


def _deliver(post, kind: str, task_id: str, payload) -> bool:
    """把一份纯数据投回 GUI 线程；投不出去就记一句，不静默（口径只有 `offthread.deliver`）。"""
    what = f"子任务结局（{KIND_LABELS.get(kind) or '实时摘要'} / {task_id or '—'}）"
    return offthread.deliver(post, _Posted(kind, task_id, payload), what=what)


def _worker_call(channel, task_id: str):
    """GUI 线程：把面板收到的通道换成工作线程能拿的东西（`None` = 这一刻没有通道）。

    接线层给的是计划器（`plan(task_id)` 在 GUI 线程现算一份「模块级函数 + 纯数据」：客户端、
    身份、原父回合表都在那一刻定格），所以工作线程的帧里只有一个 `partial`，不持有接线层
    ——否则它顺路就把面板控件带进去了（`pet/qt_delivery.py` 记的那族堆腐蚀）。
    测试与同步调用方给的就是「task_id -> 结局」的函数本身：它不持有控件，包一层即可。
    """
    plan = getattr(channel, "plan", None)
    if callable(plan):
        return plan(str(task_id or ""))
    if callable(channel):
        return partial(_call_with_id, channel, str(task_id or ""))
    return None


def _call_with_id(call, task_id: str):
    """工作线程：调用方给的「task_id -> 结局」函数（纯 Python 调用方走的唯一入口）。"""
    return call(task_id)


class SubtaskRow(QFrame):
    """一个 child 的一行；展开里是它的产物与它自己的工具行。

    两枚动作都只作用于**这一条** child：在跑/排队时有「停止」（`task.cancel`），已收尾时有
    「继续这条」（`task.resume`，用户明确点下去才续，不自动重跑）。
    """

    cancelRequested = Signal(str)   # task_id（空串 = 这一行没有 id，只有被拒的原因）
    #: 工作线程里的取消结局回到 GUI 线程（跨线程 emit 走队列连接）。
    cancelResolved = Signal(object)  # task_tree.CancelOutcome
    #: 工作线程里 `task.resume` 的结局回到 GUI 线程（同上）。
    resumeResolved = Signal(object)  # task_resume.ResumeOutcome
    #: 工作线程里 `task.read` 的回音回到 GUI 线程（同上；载荷带控件代次）。
    childReadResolved = Signal(object)  # _ChildReadResult
    #: 一行实时摘要到了（只是"重画这一行"的信号）。**只在 GUI 线程发出**：
    #: 订阅回调线程只把纯文本投给跳板，由 `deliver_child_live` 在这里 emit。
    childLiveTick = Signal()

    def __init__(self, row, parent=None, *, reader=None, child_reader=None,
                 canceller=None, child_live=None, resumer=None,
                 resume_verdict=None) -> None:
        super().__init__(parent)
        self.setObjectName(ROW_OBJECT)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMinimumHeight(theme.ACTION_ROW_HEIGHT)
        self._row = row
        self._reader = reader
        self._child_reader = child_reader
        self._canceller = canceller
        #: `task_id -> ResumeOutcome` 的续跑通道（`task.resume`）。
        self._resumer = resumer
        #: `row -> ResumeVerdict`：这一行能不能续（相位判据在 `task_resume`，父回合是否还开着
        #: 由接线层回答——那是它自己的状态，不是行的事实）。
        self._resume_verdict = resume_verdict
        #: `child_live(view, on_text) -> 退订函数`：按 child 自己的身份订阅它的实时进度。
        #: 只有**展开**时才订阅，收起/换 child/销毁就退订（不轮询、不常驻）。
        self._child_live = child_live
        self._live_unsubscribe = None
        self._live_text = ""
        #: 实时订阅代次：收起/重开都会推进；旧订阅迟到的投递按代次丢弃。
        self._live_generation = 0
        self._owner = parent
        self.refs = {}
        self._expanded = False
        self._detail_loaded = False
        self._facts_key = None
        self._facts_cache = None
        self._cancel_sent = False
        self._cancel_outcome = None
        self._cancel_note = ""
        #: `task.resume`：点过没有 / 结局 / 行上那句中文。结局留着，行重新画也不许丢。
        self._resume_sent = False
        self._resume_outcome = None
        self._resume_note = ""
        #: `task.read` 的**纯 Python** 状态（代次 / 在飞 / 答案）：工作线程只拿它，不拿这一行。
        self._read_state = _ReadState()
        self._child_read_wanted = False
        #: 控件还活着吗：销毁之后迟到的回音一个字都不许写。
        self._alive = True

        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.ACTIVITY_GAP)
        head = QHBoxLayout()
        head.setSpacing(12)
        layout.addLayout(head)
        self._head = head
        self.expand_button = InlineDisclosure(self)
        self.expand_button.clicked.connect(self.toggle)
        head.addWidget(self.expand_button, 1)
        summary = QHBoxLayout(self.expand_button)
        summary.setContentsMargins(0, 0, InlineDisclosure.CARET_SLOT, 0)
        summary.setSpacing(0)
        self.status_glyph = StatusGlyph(STATE_PENDING, self.expand_button)
        summary.addSpacing(ROW_GLYPH_INSET)
        summary.addWidget(self.status_glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        summary.addSpacing(ROW_GLYPH_GAP)
        self.text_label = InlineText(self.expand_button)
        self.text_label.setObjectName(ROW_TEXT_OBJECT)
        self.text_label.setFont(theme.sans_font(theme.BODY_PX, QFont.Weight.Medium))
        summary.addWidget(self.text_label, 1)
        #: 右侧优先显示动作或异常；有空位时显示折叠行的用量。
        self.state_label = InlineText(self.expand_button)
        self.state_label.setObjectName(ROW_STATE_OBJECT)
        self.state_label.setFont(theme.sans_font(theme.AUX_PX))
        # `InlineText` 默认 `Ignored` 尺寸策略：在 stretch=0 的这一格里它会被排到 0 宽，
        # 于是"必要状态"（排队中 / 已请求取消 / 停不掉的结局）**一个像素都画不出来**。
        # 这一格要是看得见的：给它自己的宽度（名字那一格拿剩下的）。
        self.state_label.setSizePolicy(QSizePolicy.Policy.Maximum,
                                       QSizePolicy.Policy.Preferred)
        summary.addWidget(self.state_label, 0)

        self.cancel_button = inline_action(STOP_TEXT, ROW_BUTTON_OBJECT, self, destructive=True)
        self.cancel_button.setToolTip(STOP_SCOPE + "请在 3 秒内再次点击确认。")
        self.cancel_button.setAccessibleName(f"{STOP_TEXT}（{STOP_SCOPE}）")
        self._cancel_confirm = InlineConfirm(self.cancel_button, self.request_cancel)
        head.addWidget(self.cancel_button)

        # 「继续这条」：只在这一行的相位真的可续（且父回合还开着）时出现。它**不**需要二次
        # 确认（停止是不可逆的，续跑只是接着做），但要防"点两下 = 跑两次"：按钮自己先单飞。
        self.resume_button = inline_action(RESUME_TEXT, ROW_BUTTON_OBJECT, self)
        self.resume_button.clicked.connect(self.request_resume)
        head.addWidget(self.resume_button)

        # 展开的明细是一层**次级软底**表面（`ActivitySection`），比卡面低一档：
        # 缩进对齐到任务名（图形 + 间隙），日志仍由 `InlineLog` 封顶。
        self._detail = ActivitySection(self)
        self._detail.body.setContentsMargins(
            theme.ACTIVITY_SECTION_PAD + ROW_GLYPH_INSET + StatusGlyph.SIZE + ROW_GLYPH_GAP,
            theme.ACTIVITY_SECTION_PAD, theme.ACTIVITY_SECTION_PAD,
            theme.ACTIVITY_SECTION_PAD)
        layout.addWidget(self._detail)
        # 明细是「标签 + 值」两列：值一长就折行，折回的那几行必须落在值列里。用一个
        # QLabel 塞 `\n` 时它们从卡片左边界重新开始，与标签列并排 ⇒ 读起来像又一个字段名。
        # 这一格仍叫 `detail_label`：`text()` / `isVisible()` 是既有的读法（离线渲染器
        # 就是拿这两个判"明细建出来了吗"）。
        self.detail_label = InlineFields(self._detail, object_name=ROW_DETAIL_OBJECT)
        self._detail.body.addWidget(self.detail_label)
        self.tool_log = InlineLog(self._detail)
        self.tool_log.setAccessibleName("子任务的工具调用")
        self._detail.body.addWidget(self.tool_log)
        self._detail.hide()
        self._render_row_text()
        self._sync_cancel_button()
        self._sync_resume_button()

        self.cancelResolved.connect(self._on_cancel_resolved)
        self.resumeResolved.connect(self._on_resume_resolved)
        self.childReadResolved.connect(self._on_child_read_result)
        self.childLiveTick.connect(self._on_child_live_tick)
        self.destroyed.connect(self._on_destroyed)

    # ---- 读 ------------------------------------------------------------
    def row(self):
        return self._row

    def is_expanded(self) -> bool:
        return self._expanded

    def caret_direction(self) -> str:
        """这一行行尾的折叠标记方向（"right" / "down"）。"""
        return self.expand_button.caret_direction()

    def detail_text(self) -> str:
        return "\n".join(filter(None, (self.detail_label.text(), self.tool_log.toPlainText())))

    def cancel_requested(self) -> bool:
        return self._cancel_sent

    def cancel_outcome(self):
        return self._cancel_outcome

    def resume_outcome(self):
        """这一行续跑的结局（`task_resume.ResumeOutcome`）；没点过就是 `None`。"""
        return self._resume_outcome

    def resume_requested(self) -> bool:
        return self._resume_sent

    def resume_text(self) -> str:
        """行上那句续跑的中文（会让行重新画；测试与无障碍描述都读它）。"""
        return self._resume_note

    def child_view(self):
        """展开时读到的 child 事实（`task.read` 的答案）；没读或读不到时 `None`。"""
        result = self._read_state.result
        return result.view if result is not None else None

    def bind_child_reader(self, child_reader) -> None:
        """`task_id -> ChildTaskView` 的读口（只读 RPC）。没有它就没有工具行可画。"""
        self._child_reader = child_reader

    def bind_reader(self, reader) -> None:
        """结果体（`blob.read` 一页）的读口。"""
        self._reader = reader

    def bind_resumer(self, resumer) -> None:
        """`task_id -> ResumeOutcome` 的续跑通道（换回合/重连后由面板重新绑）。"""
        self._resumer = resumer

    def bind_resume_verdict(self, resume_verdict) -> None:
        """这一行能不能续的判据（`row -> ResumeVerdict`）。换判据要立刻重画按钮。"""
        self._resume_verdict = resume_verdict
        self._sync_resume_button()

    def bind_child_live(self, child_live) -> None:
        """`child_live(view, on_text) -> 退订函数`：child 自己事件流的订阅口。

        只有展开时才订阅一次；没有订阅口、或这条 child 没有身份（老服务端）就不订阅——
        界面因此不会出现"看起来在实时更新"的假象。
        """
        self._child_live = child_live
        if self._expanded:
            self._start_child_live()

    def live_text(self) -> str:
        """实时进度那一句（没有就是空串）。"""
        return self._live_text

    def release_live(self) -> None:
        """这一行要被摘掉了：退订（面板在删控件之前调用，不等 `deleteLater` 生效）。"""
        self._stop_child_live()

    def _delivery(self):
        """这一行结局回 GUI 线程的投递口（面板的跳板）；不挂在面板上就是 `None`。

        工作线程只拿这个函数：它认的是跳板，不是这一行。所以行被摘掉、`deleteLater`
        生效之后再没有谁在工作线程里碰它。
        """
        owner = self._owner
        open_port = getattr(owner, "_result_port", None)
        return open_port() if callable(open_port) else None

    def stable_key(self) -> tuple:
        """同一 child 跨两次折叠的稳定键（面板按它复用控件，展开状态因此留得住）。"""
        return _row_key(self._row)

    def bind_row(self, row) -> None:
        """同一条 child 的新事实落在**同一个控件**上：只改内容，不重建。

        两件事会作废旧答案（控件代次 +1，迟到的回音随之作废）：换的是另一个 child
        （`task_id` 变了），或者这条 child 的状态词变了——上一次读到的工具行是旧事实，
        展开着就立刻再问一次（"把展开留住"不等于把内容冻结）。
        """
        previous = self._row
        self._row = row
        if previous.status != row.status:
            self._cancel_confirm.reset()
        if (self._resume_outcome is not None
                and int(getattr(row, "result_revision", 0) or 0)
                > int(getattr(previous, "result_revision", 0) or 0)):
            # 这一条又跑完了一轮（结果 revision 变大）：那句「已继续」说的是上一轮的开头，
            # 不再是最新事实——否则同一行第二次收尾后再也点不了「继续这条」。
            self._resume_outcome = None
            self._resume_note = ""
            self._resume_sent = False
        if (str(getattr(previous, "task_id", "") or "") != str(row.task_id or "")
                or str(getattr(previous, "status", "") or "") != str(row.status or "")):
            self._invalidate_child_read()
        self._render_row_text()
        self._sync_cancel_button()
        self._sync_resume_button()
        if self._expanded:
            self._start_child_read()
            self.refresh_detail()

    def _invalidate_child_read(self) -> None:
        """作废读到的这一份，并让**还在飞**的那一次结果不再改事实（控件代次 +1）。

        在飞的那一条不许被这里"抹掉"：它仍旧占着"单飞"的名额，落地时（哪怕结果是旧的）
        由 `_on_child_read_result` 补发新的那次读——同一时刻永远只有一条在飞。
        """
        self._read_state.invalidate()
        # 身份或状态变了：上一份订阅说的是旧事实，退掉；重画后按新身份再订。
        self._stop_child_live()

    # ---- 展开 ----------------------------------------------------------
    def toggle(self) -> None:
        self._expanded = not self._expanded
        if self._expanded and isinstance(self._owner, SubtaskPanel):
            self._owner._show_child_rows()
        self._detail.setVisible(self._expanded)
        self._render_row_text()
        if self._expanded:
            # 每次展开都问一次（读到过就不再问）：失败过一次不许把这一行钉死。
            self._start_child_read()
            self._start_child_live()
            self.refresh_detail()
        else:
            self._stop_child_live()
            self.refresh_detail()
        self._notify_owner_layout()

    def _notify_owner_layout(self) -> None:
        """行内展开/明细高度变化后，让宿主列表按可用高度重排一次。"""
        sync = getattr(self._owner, "_sync_list_height", None)
        if callable(sync):
            sync()

    def _usage_text(self) -> str:
        usage = self._row.usage or getattr(self.child_view(), "usage", None)
        if usage is None:
            return ""
        return f"输入 {compact_tokens(usage.input_tokens)} · 输出 {compact_tokens(usage.output_tokens)}"

    def refresh_detail(self) -> None:
        """画这一行的明细：「标签 + 值」几行，产物只有读过结果体才写，工具行来自 `task.read`。

        读口由调用方给（`blob.read` 一页 + `task.read` 一问）；没有读口或还没回报时
        **如实说**，不拿"无产物"冒充"没读到"。
        """
        fields = []
        row = self._row
        if row.has_role:
            # 角色是**派单那一刻的快照**（`roleId` + 职责），执行模型是它真跑的那个身份。
            # 两行都不从当前鱼群目录里查：角色后来被改名/删掉，历史行照旧写当时的事实。
            duty = FISH_DUTY_LABELS.get(row.role_kind, row.role_kind) if row.role_kind else ""
            name = row.role_name or row.role_id
            fields.append(("角色", f"{name}（{duty}）" if duty else name))
            fields.append(("执行模型", row.model_id or "未记录"))
        if usage := self._usage_text():
            fields.append(("用量", usage))
        if row.progress_note:
            # 它自己上报的最近一步。与 `note`（读/停那次调用的原话）是两个槽，不互相覆盖。
            fields.append(("最近一步", row.progress_note))
        if row.refusal:
            fields.append(("没能派出的原因", row.refusal))
        budget = " · ".join(filter(None, (
            f"最多 {row.requests} 次请求" if row.requests else "",
            f"工具最多运行 {task_tree._duration(row.tool_time_ms)}" if row.tool_time_ms else "",
        )))
        self.detail_label.setToolTip(budget)
        if row.cancel_requested and not self._cancel_note:
            fields.append(("", "已请求取消（还没证明停下）"))
        if self._cancel_note:
            fields.append(("", self._cancel_note))
        if self._resume_note:
            # 续跑那一句与它的服务端原话都在这里：行右侧那格只放得下一句，追问的人来这里读。
            outcome = self._resume_outcome
            detail = str(getattr(outcome, "detail", "") or "")
            fields.append(("续跑", f"{self._resume_note}（服务端原话：{detail}）"
                           if detail else self._resume_note))
        if self._live_text:
            fields.append(("正在做（实时）", self._live_text))
        facts = self._facts()
        if facts is not None:
            if facts.error:
                fields.append(("结果", facts.error))
            else:
                if facts.summary:
                    fields.append(("结果", facts.summary))
                if facts.verification_state:
                    # 谁说的要写清：这是子任务自己的说法，不是父回合的复核。
                    fields.append(("核验", f"{facts.verification_state}（子任务自己报的）"))
                if facts.requests_used:
                    fields.append(("", f"已用 {facts.requests_used} 次请求"))
                artifacts = facts.artifact_lines()
                if artifacts:
                    fields.append(("产物", "；".join(artifacts)))
                if facts.changed_paths:
                    fields.append(("改动路径", f"{len(facts.changed_paths)} 处"))
        if facts is None:
            result = getattr(self.child_view(), "result", None) or {}
            if result.get("summary"):
                fields.append(("", str(result["summary"])))
        if not facts or (facts is not None and not facts.error and not facts.artifacts):
            if row.is_live and self._reader is not None:
                fields.append(("结果", "等待子任务完成"))
            elif self._reader is None and self.child_view() is None:
                fields.append(("结果", "暂时无法读取产物"))
        self.detail_label.set_fields(fields)
        self.tool_log.set_lines(self._tool_lines())
        if self._expanded:
            self._notify_owner_layout()

    def _tool_lines(self) -> list:
        """这个 child **自己的**动作行（`task.read` RPC），读不到就如实说读不到。

        为什么不是从父回合的结果体里折：那里只有摘要和引用，而且只在模型恰好读过
        的时候才存在。展开一行要能立刻看到"它到底做了什么"。
        """
        row = self._row
        if not row.task_id:
            return []
        if not callable(self._child_reader):
            return ["暂时无法查看工具调用"]
        result = self._read_state.result
        if result is not None and result.error:
            self.tool_log.setToolTip(human_error.detail(result.error))
            if self._read_state.in_flight:
                return ["工具行：读取失败，正在重试…"]
            return ["工具行：没能读取子任务调用记录；收起再展开会重试"]
        self.tool_log.setToolTip("")
        view = result.view if result is not None else None
        if view is None:
            if self._read_state.in_flight:
                return ["工具行：正在读它自己的调用…（读到了这一行会自己刷新）"]
            return ["工具行：还没读它自己的调用（展开时问一次）"]
        if not getattr(view, "tool_calls_known", False):
            return ["工具行：这条记录来自上一次进程，逐次调用没有留下来（读不到，不等于它没调过工具）"]
        calls = getattr(view, "tool_calls", ()) or ()
        spent = int(getattr(view, "tool_time_spent_ms", 0) or 0)
        if not calls:
            return [f"工具行：一次工具都没调（已用工具时长 {(spent + 999) // 1000} 秒）"
                    if spent else "工具行：一次工具都没调"]
        self.tool_log.setAccessibleDescription(chr(10).join(task_tree.tool_lines(calls)))
        lines = list(task_tree.action_row_lines(calls))
        if getattr(view, "tool_calls_truncated", False):
            lines.append("（服务端只保留了上限内的那些调用）")
        return lines

    # ---- 问 `task.read`（工作线程 + 控件代次 + 单飞） -------------------
    def _start_child_read(self) -> None:
        """表达"这一行要读一次"的意图，并在没有在飞的时候真的发出去。

        为什么不在这条 GUI 线程上直接问：客户端给这个 RPC 45 s 超时，同步问等于展开
        期间界面不处理任何事件。做法与「取消这一个」同一条路子——工作线程跑 RPC、
        队列信号回音。**已经读到过就不再问**；读失败会重问（收起再展开 = 重试）。

        **同一个 child 只许一条在飞**：读在飞时用户再怎么收起/展开，都只记下意图
        （`_child_read_wanted`），不另起线程；那一次落地（成或败）时再补发。所以
        "疯狂点展开"不会变成同一个 child 的无界重复 RPC。
        """
        if self.child_view() is not None:
            self._child_read_wanted = False
            return
        self._child_read_wanted = True
        self._dispatch_child_read()

    def _dispatch_child_read(self) -> None:
        """真的发一次读：唯一的闸门是"没有任何一条在飞"。"""
        state = self._read_state
        if not self._child_read_wanted or state.in_flight:
            return
        if self.child_view() is not None:
            self._child_read_wanted = False      # 已经有答案了：这次意图作废
            return
        task_id = str(self._row.task_id or "")
        read = _worker_call(self._child_reader, task_id) if task_id else None
        if read is None:
            self._child_read_wanted = False
            return
        self._child_read_wanted = False
        generation = state.begin()
        post = self._delivery()

        def work() -> None:
            view, error = None, ""
            try:
                view = read()
            except Exception as failure:  # noqa: BLE001 - 读不出来要说，不许假装它没调过工具
                error = str(failure) or type(failure).__name__
            result = _ChildReadResult(
                generation=generation, task_id=task_id, view=view, error=error)
            # 纯 Python 事实先落地（还名额 + 同代才存答案），重画交给 GUI 线程那一次投递：
            # 行已经不在了，这一次投递就没有接收者，但线程手里没有控件可以误伤。
            state.settle(result)
            _deliver(post, KIND_READ, task_id, result)

        _off_thread(work, name=READ_THREAD_NAME)

    def deliver_child_read(self, result) -> None:
        """GUI 线程：工作线程那一次读的回音到了（事实已经在 `_ReadState` 里）。

        由面板按 child id 找回**当前**这一行之后调用；这里只通知（`childReadResolved`
        仍在 GUI 线程上发，迟到的答案不许碰已经销毁的控件）。
        """
        if result is None or not self._alive:
            return
        self.childReadResolved.emit(result)

    def _on_child_read_result(self, result) -> None:
        if result is None or not self._alive:
            return
        # 在飞的都落地了：读在飞期间攒下的那次展开意图在这里补发（此刻仍然只有一条在飞）。
        self._dispatch_child_read()
        if self._read_state.result is not result:
            return                          # 属于旧代 / 已被替换：不拿它重画
        if self._expanded:
            # 身份要到这次读落地才存在：展开时那一次订阅可能还没条件订，在这里补上。
            self._start_child_live()
            self.refresh_detail()

    # ---- 实时进度（child 自己的事件流；只在展开期间订阅） -----------------
    def _start_child_live(self) -> None:
        """展开期间订阅 child 自己的事件流，一次 attach。没有身份就不订。

        回调**不闭包这一行**：订阅回调线程（客户端读线程）只拿 `post` 与 child id，
        收到一行摘要就把它投给跳板，落地由 GUI 线程的 `deliver_child_live` 做。拿控件
        闭包的话，行被摘掉之后回调线程就是它的最后一份 Python 引用（同一族堆腐蚀），
        而且它在非 GUI 线程上碰这一行本身就不成立。
        """
        if self._live_unsubscribe is not None or not callable(self._child_live):
            return
        view = self.child_view()
        if view is None:
            return                          # 读还没落地：等 `_on_child_read_result` 再订
        if not getattr(view, "child_identity", None):
            return                          # 老服务端没有说话的身份：宁可不订，也不冒充
        post = self._delivery()
        if post is None:
            return                          # 不挂在面板上：实时那一句没有落地的接收者
        task_id = str(self._row.task_id or "")
        self._live_generation += 1
        generation = self._live_generation

        def on_text(text) -> None:
            """订阅回调线程：只投一行纯文本（`_deliver` 认得跳板，不认这一行）。"""
            _deliver(post, KIND_LIVE, task_id, (generation, str(text or "")))

        try:
            self._live_unsubscribe = self._child_live(view, on_text)
        except Exception:  # noqa: BLE001 - 订不上只是没有实时进度，不许把这一行打死
            self._live_unsubscribe = None

    def _stop_child_live(self) -> None:
        """收起 / 换 child / 销毁：退订，并把实时那一句清掉（不留在屏幕上的旧话）。"""
        unsubscribe, self._live_unsubscribe = self._live_unsubscribe, None
        self._live_generation += 1
        self._live_text = ""
        if callable(unsubscribe):
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001 - 退订失败不许冒到界面
                pass

    def deliver_child_live(self, payload) -> None:
        """GUI 线程：一行实时摘要到了（订阅回调线程只投了纯文本 + 订阅代次）。

        收起 / 换 child / 销毁之后迟到的那些在这里丢掉：代次不匹配、`_live_text` 只有
        GUI 线程写，屏幕上也因此不会留下旧话。由面板按 child id 找回**当前**这一行之后调用。
        """
        if isinstance(payload, tuple) and len(payload) == 2:
            generation, text = payload
        else:
            generation, text = self._live_generation, payload
        if (int(generation) != int(self._live_generation)
                or not self._alive or not self._expanded
                or self._live_unsubscribe is None):
            return
        self._live_text = str(text or "")
        self.childLiveTick.emit()

    def _on_child_live_tick(self) -> None:
        if self._alive and self._expanded:
            self.refresh_detail()

    def _on_destroyed(self, *_args) -> None:
        """控件已经没了：还在飞的那次读回来时一个字都不许再写，订阅也不许留着。"""
        self._alive = False
        self._stop_child_live()

    def _facts(self):
        """按需读一次结果体。没有 `detail_key` / 没有读口 → `None`。

        按 `detail_key` 记住读到的那一份：同一行的普通状态更新不该把权威 blob 再读一遍，
        换了一份结果体（spawn → read）才重读。
        """
        key = str(self._row.detail_key or "")
        if self._detail_loaded and self._facts_key == key:
            return self._facts_cache
        self._detail_loaded = True
        self._facts_key = key
        self._facts_cache = None
        if not key or self._reader is None:
            return None
        try:
            text = self._read_body()
        except Exception as error:  # noqa: BLE001 - 读不出来要说，不许假装没有产物
            self.detail_label.setToolTip(human_error.detail(error))
            self._facts_cache = task_tree.DetailFacts(error="没能读取子任务结果详情")
            return self._facts_cache
        if not text:
            return None
        self._facts_cache = task_tree.parse_result_body(text)
        return self._facts_cache

    def _read_body(self) -> str:
        """读**同一份**权威 blob（分页实现只有 `harness_projection.read_output_pages`）。"""
        from . import harness_projection

        ref = dict(self.refs.get(self._row.detail_key) or {})
        holder = type("_Row", (), {"output_ref": ref})()
        text, _next = harness_projection.read_output_pages(holder, self._reader)
        return text

    def bind_output_refs(self, refs) -> None:
        """`{detail_key: output_ref}`：展开时按它去读（没有引用就没有读口）。"""
        self.refs = dict(refs or {})

    # ---- 取消（只停这一个） ---------------------------------------------
    def request_cancel(self) -> None:
        """停**这一个** child：受理/拒绝/超时都写回这一行。

        服务端的排空窗口最长 20 s，所以真的发请求时它在工作线程里跑，结局用
        `cancelResolved` 回到 GUI 线程；`on_cancel` 若直接给了结局（测试、或
        调用方已经知道答案），同一根信号走同步路径。
        """
        if self._cancel_sent:
            return
        self._cancel_sent = True
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText(STOP_PENDING_TEXT)
        task_id = str(self._row.task_id or "")
        self.cancelRequested.emit(task_id)
        cancel = _worker_call(self._canceller, task_id)
        post = self._delivery()
        if cancel is None or post is None:
            self._on_cancel_resolved(task_tree.CancelOutcome(
                task_id=task_id, accepted=False, reason="",
                note=("这一轮没有停止通道（面板没有接上服务端）" if cancel is None
                      else NO_PORT_TEXT)))
            return

        def work() -> None:
            try:
                outcome = cancel()
            except Exception as error:  # noqa: BLE001 - 拒绝原因必须上屏
                outcome = task_tree.CancelOutcome(
                    task_id=task_id, accepted=False, reason="",
                    note=str(error) or type(error).__name__)
            if outcome is None:
                outcome = task_tree.CancelOutcome(task_id=task_id, accepted=False,
                                                  reason="", note="服务端没有回答")
            _deliver(post, KIND_CANCEL, task_id, outcome)

        _off_thread(work, name=CANCEL_THREAD_NAME)

    def deliver_cancel(self, outcome) -> None:
        """GUI 线程：面板按 child id 找回这一行之后的落地（工作线程只投了纯数据）。"""
        if outcome is None or not self._alive:
            return
        self.cancelResolved.emit(outcome)

    def _on_cancel_resolved(self, outcome) -> None:
        if outcome is None:
            return
        self.apply_cancel_outcome(outcome)
        panel = self._owner
        note = getattr(panel, "_note_cancel", None)
        if callable(note):
            note(outcome)

    def apply_cancel_outcome(self, outcome) -> None:
        """把一次取消的结局落到这一行（单停与「全部停止」走同一条路）。

        整批停止时这里**不**通知宿主（否则 N 行就是 N 句状态行）：`_on_cancel_resolved`
        才做那一步，整批的汇总由面板底那一行说一次。
        """
        if outcome is None:
            return
        self._cancel_outcome = outcome
        self._cancel_note = outcome.row_text
        self._cancel_sent = True
        self.cancel_button.setText("已停止" if outcome.accepted and outcome.settled
                                   else ("停止被拒" if outcome.refused else "已请求停止"))
        self._render_row_text()
        # 行的明细里也留一份：状态行会被下一次整块重画覆盖，展开里那句是给要追问的人。
        if self._expanded:
            self.refresh_detail()

    # ---- 续跑（继续这一条） ---------------------------------------------
    def resume_verdict(self):
        """这一行此刻能不能续；没有判据就当"不能"（不给一枚点了不知道会发生什么的按钮）。"""
        decide = self._resume_verdict
        if not callable(decide):
            return task_resume.ResumeVerdict(
                reason="这一轮没有续跑通道（面板没有接上服务端）")
        try:
            verdict = decide(self._row)
        except Exception:  # noqa: BLE001 - 判据坏了只是没有这枚按钮，不许把整行打死
            return task_resume.ResumeVerdict(reason="这一行能不能续暂时判断不了")
        return verdict if isinstance(verdict, task_resume.ResumeVerdict) \
            else task_resume.ResumeVerdict()

    def request_resume(self) -> None:
        """续**这一条** child：受理（在跑 / 排队）或拒绝都写回这一行。

        `task.resume` 是一条普通写请求（客户端 45 s 超时），所以它在工作线程里跑、结局经
        跳板回到 GUI 线程再按 child id 找回这一行。**点了第二下不会再发一次**：
        `_resume_sent` 在起线程之前就置位（接线层还有一道按 task id 的单飞）。
        """
        if self._resume_sent:
            return
        self._resume_sent = True
        self.resume_button.setEnabled(False)
        self.resume_button.setText(RESUME_PENDING_TEXT)
        task_id = str(self._row.task_id or "")
        resume = _worker_call(self._resumer, task_id)
        post = self._delivery()
        if resume is None or post is None:
            self._on_resume_resolved(task_resume.ResumeOutcome(
                task_id=task_id,
                note=(task_resume.NO_CHANNEL_TEXT if resume is None else NO_PORT_TEXT)))
            return

        def work() -> None:
            try:
                outcome = resume()
            except Exception as error:  # noqa: BLE001 - 拒绝原因必须上屏，不许静默
                outcome = task_resume.outcome_from_error(task_id, error)
            if outcome is None:
                outcome = task_resume.ResumeOutcome(
                    task_id=task_id, note="续跑没有回音：服务端没有回答")
            _deliver(post, KIND_RESUME, task_id, outcome)

        _off_thread(work, name=RESUME_THREAD_NAME)

    def deliver_resume(self, outcome) -> None:
        """GUI 线程：面板按 child id 找回这一行之后的落地（工作线程只投了纯数据）。"""
        if outcome is None or not self._alive:
            return
        self.resumeResolved.emit(outcome)

    def _on_resume_resolved(self, outcome) -> None:
        if outcome is None:
            return
        self.apply_resume_outcome(outcome)
        panel = self._owner
        note = getattr(panel, "_note_resume", None)
        if callable(note):
            note(outcome)

    def apply_resume_outcome(self, outcome) -> None:
        """把一次续跑的结局落到这一行：受理就写受理在哪一格，拒绝就写原因。

        拒绝**不**改语言成成功：按钮字是「续不了」、行右侧是那句原因、图形仍是它自己的终态；
        `running` 只由一条受理的回执写出来，`queued` 只画成排队。
        """
        if outcome is None:
            return
        self._resume_outcome = outcome
        self._resume_note = str(getattr(outcome, "row_text", "") or "")
        self._resume_sent = True
        self.resume_button.setEnabled(False)
        if getattr(outcome, "refused", True):
            self.resume_button.setText("续不了")
        elif getattr(outcome, "queued", False):
            self.resume_button.setText("已排队")
        else:
            self.resume_button.setText("已继续")
        self._render_row_text()
        if self._expanded:
            self.refresh_detail()

    def task_id(self) -> str:
        return str(getattr(self._row, "task_id", "") or "")

    def state(self) -> str:
        """这一行**画出来**的图形状态（`running` / `done` / `failed` / `stopped` / `pending`）。"""
        row = self._row
        if self._cancel_outcome is not None and self._cancel_outcome.accepted \
                and self._cancel_outcome.settled:
            return STATE_STOPPED
        if self._resume_outcome is not None and getattr(self._resume_outcome, "accepted", False):
            # 服务端回执说它现在在跑 / 在排队：图形照回执画，不照上一次那条行的终态画
            # （否则"已继续"的一行会停在完成态上，看起来根本没续）。
            return STATE_PENDING if getattr(self._resume_outcome, "queued", False) \
                else STATE_RUNNING
        if row.is_live:
            return STATE_RUNNING
        if row.status in ("committed", "settled"):
            return STATE_DONE
        if row.status in ("failed", "refused", "conflict"):
            return STATE_FAILED
        if row.status == "cancelled":
            return STATE_STOPPED
        return STATE_PENDING

    def state_text(self) -> str:
        """右侧"必要状态"那一格的字；正常态（在跑 / 完成）是空串。"""
        return self.state_label.text()

    def glyph_state(self) -> str:
        """屏上那颗图形**实际**画成的状态。"""
        return self.status_glyph.state()

    def _render_row_text(self) -> None:
        """行 = 状态图形 + 任务名（+ 必要状态词），不再是 `子任务(长长的名字)` 调试句式。

        有角色的行写**角色名**（那是用户在小窗里点的那只鱼）；任务描述退到悬停提示，
        两件事实都不丢。排队中的行写「排队中」——它既不是在跑，更不是"已结束"。
        """
        row = self._row
        state = self.state()
        self.status_glyph.set_state(state)
        name = self.role_name() or self.display_name()
        # 续跑那一句比"上一次的取消"更新：两者都有时，行上写更近发生的那一件。
        note = self._resume_note or self._cancel_note or (
            "已请求取消" if row.cancel_requested else "")
        if not note and row.is_live and row.progress_note:
            # 折叠的行保留当前动作：正在做的那一步不必展开才看得到。
            note = row.progress_note
        if not note and row.is_queued:
            note = row.progress_note or "待开始"
        if not note and (row.is_unreported or row.status in ("failed", "refused", "conflict")):
            note = row.refusal or row.note or row.status_text
        if self._cancel_outcome is not None and self._cancel_outcome.accepted \
                and self._cancel_outcome.settled:
            # 结局用服务端那一句原文（「已停止这一个子任务」），不压成一个词
            note = self._cancel_note or "已停止"
        # 在跑 / 完成由图形自己说，不再写一遍字（屏幕上是"名字 + 图形"，不是状态列）。
        # 续跑那一句是**事件**不是状态词：受理/拒绝都要留在行上，不许被这句省掉。
        # 正在跑的当前动作（progress_note）是例外：折叠时它是唯一能看到"它在做什么"的地方。
        if state in (STATE_RUNNING, STATE_DONE) and not self._cancel_sent \
                and not self._resume_note and not (row.is_live and row.progress_note):
            note = ""
        if row.detached and (row.is_live or row.is_queued):
            # 父回合已收尾、这一行还在跑/排队：授权来自用户开着鱼群，行上直接写「后台」。
            # 没有这个词，一棵已收尾的树里出现"进行中"读起来像幽灵。
            note = f"{note} · 后台" if note else "后台"
        self.expand_button.set_caret_direction("down" if self._expanded else "right")
        self._sync_action_column()
        visible_name = self._owner.task_caption(row) if isinstance(self._owner, SubtaskPanel) else name
        self.text_label.setText(visible_name)
        self.state_label.setText(note)
        self.state_label.setVisible(bool(note))
        # 停止对象明确：单停按钮的悬停与读屏都点名这一条，不只写"停止"。
        stop_tip = (f"只停这一个子任务「{name}」：本回合和别的子任务继续跑。"
                    "请在 3 秒内再次点击确认。")
        if self.cancel_button.toolTip() != stop_tip:
            self.cancel_button.setToolTip(stop_tip)
        self.cancel_button.setAccessibleName(
            f"停止「{name}」（只停这一个子任务：本回合和别的子任务继续跑。）")
        # 右侧那一格是**单行右省略**（`InlineText.paintEvent`）：续跑被拒的原因常常比它长，
        # 完整那一句必须还有一处能读到。`state_label` 对鼠标透明，真正接得住悬停的是整条
        # 展开按钮——所以两处都写同一句（无障碍读的是按钮那一条）。
        # 两个来源常常是同一句（例如未回报的行）：去重，别让悬停提示读两遍。
        self.state_label.setToolTip("\n".join(dict.fromkeys(filter(None, (
            note, row.status_text)))))
        self.expand_button.setAccessibleDescription("；".join(
            filter(None, (state_word(state), note, row.status_text))))
        action = "收起" if self._expanded else "查看"
        self.expand_button.setAccessibleName(f"{action}详情：{name}")
        self.expand_button.setToolTip("\n".join(filter(None, (
            f"{action}详情", name, self.role_task_hint(), note))))

    def role_name(self) -> str:
        """有角色时的行名（角色名；没有名字就用 roleId）；没有角色就是空串。"""
        row = self._row
        if not getattr(row, "has_role", False):
            return ""
        return row.role_name or row.role_id

    def role_task_hint(self) -> str:
        """角色行的第二行提示：它领的是哪件事（没有角色时是空串，不写一行废话）。"""
        if not self.role_name():
            return ""
        return f"任务：{self.display_name()}"

    def display_name(self):
        return self._owner.task_name(self._row) if isinstance(self._owner, SubtaskPanel) else "任务描述未记录"

    def showEvent(self, event):  # noqa: N802 - Qt API
        super().showEvent(event)
        self._sync_action_column()

    def changeEvent(self, event):  # noqa: N802 - Qt API
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange:
            self._sync_action_column()

    def _sync_action_column(self) -> None:
        """没有可见行动按钮的行保留同样的行动列，折叠标记/状态列不左右跳动。"""
        buttons = (self.cancel_button, self.resume_button)
        visible = [button for button in buttons if not button.isHidden()]
        spacing = self._head.spacing()
        reserve = self.cancel_button.sizeHint().width()
        if not visible:
            margin = reserve + spacing
        else:
            used = sum(button.sizeHint().width() for button in visible) + spacing * len(visible)
            margin = max(0, reserve + spacing - used)
        self._head.setContentsMargins(0, 0, margin, 0)

    def _sync_cancel_button(self) -> None:
        """收口 / 未回报的行不摆停不掉的按钮；点过取消的那一行把结局留在原处。

        排队中的行照样能停：服务端按 task id 取消，不需要它先起来。
        """
        stoppable = bool(self._row.is_stoppable)
        self.cancel_button.setVisible(stoppable or self._cancel_sent)
        if not self._cancel_sent:
            self.cancel_button.setEnabled(stoppable)

    def _sync_resume_button(self) -> None:
        """合法相位的行摆「继续这条」；**父回合已经结束**的那一行摆着但只解释原因。

        "合法"由 `task_resume.verdict` 回答（相位 + 父回合还开着）。两种"不能"要分开：

        * 行自己的状态已经说了的（在跑 / 排队 / 结果未知 / 未回报）→ 不摆按钮；
        * 只有接线层才知道的（它出生的那个父回合已经结束）→ **摆着**（`entry_kept`）：
          这一行看上去就是个"已交付"，入口一消失，用户只会以为这个功能时有时无。点了
          不发请求（`task_resume.run` 先拒），把那句原因写回行上。

        已经点过的那一行即使相位变了（服务端回执说它又开始跑了）也照旧显示，否则用户看不
        到自己那一下的结局。
        """
        verdict = self.resume_verdict()
        shown = verdict.allowed or verdict.entry_kept or self._resume_outcome is not None
        self.resume_button.setVisible(shown)
        if self._resume_outcome is None and not self._resume_sent:
            self.resume_button.setText(RESUME_TEXT)
            self.resume_button.setEnabled(verdict.allowed or verdict.entry_kept)
            self.resume_button.setToolTip(verdict.tooltip if verdict.allowed
                                          else verdict.reason)
            if verdict.allowed:
                self.resume_button.setAccessibleName(f"{RESUME_TEXT}（同一个子任务接着做）")
            elif verdict.entry_kept:
                self.resume_button.setAccessibleName(
                    f"{RESUME_TEXT}不可用（点一下把原因写在行上）：{verdict.reason}")
            else:
                self.resume_button.setAccessibleName(
                    f"{RESUME_TEXT}不可用：{verdict.reason}")
        self._sync_action_column()

    def sync_resume(self) -> None:
        """重新问一次"这一行现在能不能续"（父回合的开关变了不必重建控件）。"""
        self._sync_resume_button()


class SubtaskPanel(QFrame):
    """页内整块：标题一句 + N 行。没有子任务时调用方整块收起来。"""

    cancelRequested = Signal(str)
    #: 一次「全部停止」的汇总（一句话，+ 是不是全都停成了）；宿主把它写到状态行。
    stopAllResolved = Signal(str, bool)
    #: 一次结局回来时那一行已经不在了：一句话（宿主把它写到状态行，不许静默吞掉）。
    resultDropped = Signal(str)

    def __init__(self, parent=None, *, on_cancel=None, reader=None,
                 child_reader=None, on_cancel_note=None, child_live=None,
                 on_resume=None, resume_verdict=None, on_resume_note=None) -> None:
        super().__init__(parent)
        self.setObjectName(PANEL_OBJECT)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        #: 行的工作线程到 GUI 线程的唯一出口（`offthread.ResultPort`）：只带 kind/id/纯数据。
        self._hop = offthread.ResultPort(self)
        self._hop.posted.connect(self._on_result_posted,
                                 Qt.ConnectionType.QueuedConnection)
        #: 一次结局没有归处（那一行已经不在了）：最近几条，按 `(kind, task_id, 那句话)` 读。
        self._dropped: list = []
        #: `task_id -> CancelOutcome`：行上的「取消这一个」真正打的那个通道。
        self._canceller = on_cancel
        self._on_cancel_note = on_cancel_note
        #: `task_id -> ResumeOutcome`：「继续这条」打的 `task.resume`。
        self._resumer = on_resume
        self._on_resume_note = on_resume_note
        #: `row -> ResumeVerdict`：哪些行能续（接线层按自己的父回合状态回答）。
        self._resume_verdict = resume_verdict
        self._reader = reader
        self._child_reader = child_reader
        #: `child_live(view, on_text) -> 退订函数`：展开一行时订阅 child 自己的事件流。
        self._child_live = child_live
        self._rows: tuple = ()
        self._task_names = {}
        self._widgets: list = []
        self._sig = None
        self._expanded = False
        self._syncing_list = False
        #: 一次「全部停止」在飞（逐项取消是顺序发的，连点不叠第二次）。
        self._stop_all_busy = False
        self._stop_all_note = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(*inline_margins(parent))
        layout.setSpacing(theme.ACTIVITY_GAP)
        # 标题行只有「子任务」/「鱼群」+ 真实数量/运行数/排队数，不再把任务名全部枚举进来
        # （那是调试句式：名字长了整行变成一句读不出重点的话，而且和下面的行重复）。
        self.header = ActivityHeader(HEADER_TITLE, self)
        self.header.clicked.connect(self._toggle_rows)
        layout.addWidget(self.header)
        self._list = QWidget(self)
        self._rows_layout = QVBoxLayout(self._list)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(theme.ACTIVITY_GAP)
        self._list_scroll = QScrollArea(self)
        self._list_scroll.setObjectName("assistant-subtask-scroll")
        self._list_scroll.setWidgetResizable(True)
        self._list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._list_scroll.setMinimumHeight(0)
        self._list_scroll.setWidget(self._list)
        self._list_scroll.hide()
        layout.addWidget(self._list_scroll)
        # 列表底那一行（只在这一块展开时出现）：一次停掉所有还在跑 / 排队的 child。
        # 它不在标题行里——标题行右边只剩 16px 的展开标记槽，塞进按钮会改掉那一行的几何。
        self._bulk = QWidget(self)
        bulk = QHBoxLayout(self._bulk)
        bulk.setContentsMargins(0, 0, 0, 0)
        bulk.setSpacing(12)
        self.stop_all_button = inline_action(
            STOP_ALL_TEXT, ROW_BUTTON_OBJECT, self._bulk, destructive=True)
        self.stop_all_button.setSizePolicy(QSizePolicy.Policy.Maximum,
                                           QSizePolicy.Policy.Fixed)
        self.stop_all_button.setToolTip(STOP_ALL_SCOPE + "请在 3 秒内再次点击确认。")
        self.stop_all_button.setAccessibleName(f"{STOP_ALL_TEXT}（整批）")
        self._stop_all_confirm = InlineConfirm(self.stop_all_button, self.stop_all)
        self.stop_all_scope = InlineText(self._bulk)
        self.stop_all_scope.setObjectName("assistant-subtask-bulk-scope")
        self.stop_all_scope.setFont(theme.sans_font(theme.AUX_PX))
        self.stop_all_scope.hide()
        self.stop_all_note = QLabel("", self._bulk)
        self.stop_all_note.setObjectName(ROW_STATE_OBJECT)
        self.stop_all_note.setTextFormat(Qt.TextFormat.PlainText)
        self.stop_all_note.setFont(theme.sans_font(theme.AUX_PX))
        self.stop_all_note.setWordWrap(True)
        self.stop_all_note.setSizePolicy(QSizePolicy.Policy.Preferred,
                                         QSizePolicy.Policy.Minimum)
        self.stop_all_note.hide()
        bulk.addWidget(self.stop_all_button, 0, Qt.AlignmentFlag.AlignLeft)
        bulk.addWidget(self.stop_all_scope, 1)
        bulk.addWidget(self.stop_all_note, 1)
        self._bulk.hide()
        layout.addWidget(self._bulk)

    # ---- 结局的投递口（工作线程 → GUI 线程） -----------------------------
    def _result_port(self):
        """给行开一个投递口：worker 只拿到一枚记号（`offthread.ResultPort.port`）。

        句柄**不持有**跳板：跳板的强引用在 GUI 侧登记表里（`destroyed` 时摘掉），所以
        面板先销毁、worker 后收口时，wrapper 的最后一次释放仍在 GUI 线程上。
        """
        return self._hop.port()

    def _row_with_id(self, task_id: str):
        """当前列表里那一条 child 的行；不在列表里就是 `None`（**不**猜它属于谁）。"""
        for widget in self._widgets:
            if widget.task_id() == task_id:
                return widget
        return None

    def _on_result_posted(self, posted) -> None:
        """GUI 线程：一次结局到了，**按 child id 找回当前那一行**再落地。

        行已经不在了（这一批 child 被换掉、这一块刚被摘掉、换了回合）：这一次结局没有
        归处，记一句就丢掉——绝不拿一个已经摘掉的行当接收者，那正是把 QWidget 析构留在
        工作线程上的那条路。实时摘要（`KIND_LIVE`）是唯一的例外：它没有归处就算了，
        不占一句「结局丢了」（否则每来一行摘要就刷一条状态行）。
        """
        kind, task_id, payload = posted
        if kind == KIND_STOP_ALL:
            self._on_stop_all_done(payload)
            return
        row = self._row_with_id(task_id) if task_id else None
        if row is None:
            if kind != KIND_LIVE:
                self._note_dropped(kind, task_id)
            return
        if kind == KIND_LIVE:
            row.deliver_child_live(payload)
        elif kind == KIND_READ:
            row.deliver_child_read(payload)
        elif kind == KIND_CANCEL:
            row.deliver_cancel(payload)
        elif kind == KIND_RESUME:
            row.deliver_resume(payload)
        else:
            log.warning("子任务跳板收到不认识的结局（%s / %s）：丢掉", kind, task_id)

    def _note_dropped(self, kind: str, task_id: str) -> None:
        """这一次结局没有归处：日志 + 记账 + 宿主那一条状态行，三处都说同一句话。"""
        text = DROPPED_TEXT.format(KIND_LABELS.get(kind, kind))
        self._dropped = self._dropped[-7:] + [(kind, task_id, text)]
        log.warning("子任务行已不在（%s）：%s", task_id or "—", text)
        self.resultDropped.emit(text)

    def dropped_results(self) -> tuple:
        """最近几次"结局回来时那一行已经不在了"：`(kind, task_id, 那句话)`。"""
        return tuple(self._dropped)

    def refresh_budget(self) -> None:
        """窗口/底栏高度变了：按新的可用高度重算展开列表高度（折叠时不动）。"""
        self._sync_list_height()

    def _sync_list_height(self) -> None:
        """展开的成员列表用满可用高度，但不挤占消息区（大窗多条可见，小窗滚动）。

        可用高度由父级 `ActivityDock.slot_height_budget` 按对话页与底栏实时几何算；
        没有读数（直接构造的测例）时退回 `DEFAULT_LIST_MAX_HEIGHT`。
        """
        if not self._expanded or self._list_scroll is None or self._list_scroll.isHidden():
            return
        if self._syncing_list:
            return
        self._syncing_list = True
        try:
            self._list.adjustSize()
            natural = max(0, int(self._list.sizeHint().height()))
            slot = None
            dock = self.parentWidget()
            provider = getattr(dock, "slot_height_budget", None)
            if callable(provider):
                try:
                    slot = max(0, int(provider("subtasks")))
                except Exception:  # noqa: BLE001 - 读不出预算时用兜底上限
                    slot = None
            budget = DEFAULT_LIST_MAX_HEIGHT
            if slot is not None:
                layout = self.layout()
                margins = layout.contentsMargins() if layout is not None else None
                margin = (margins.top() + margins.bottom()) if margins is not None else 0
                gap = int(layout.spacing()) if layout is not None else 0
                chrome = margin + int(self.header.minimumHeight()) + gap
                if not self._bulk.isHidden():
                    bulk_height = int(self._bulk.sizeHint().height())
                    bulk_layout = self._bulk.layout()
                    if bulk_layout is not None:
                        bulk_layout.activate()
                        bulk_height = max(bulk_height, bulk_layout.minimumSize().height())
                    chrome += gap + bulk_height
                budget = max(0, slot - chrome)
            target = min(natural, budget)
            if natural and target < LIST_MIN_HEIGHT:
                target = min(natural, LIST_MIN_HEIGHT)
            if (self._list_scroll.height() != target
                    or self._list_scroll.maximumHeight() != target):
                self._list_scroll.setFixedHeight(target)
                layout = self.layout()
                if layout is not None:
                    layout.invalidate()
                    layout.activate()
                parent = self.parentWidget()
                parent_layout = parent.layout() if parent is not None else None
                if parent_layout is not None:
                    parent_layout.invalidate()
                    parent_layout.activate()
        finally:
            self._syncing_list = False

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._sync_list_height()

    def _show_child_rows(self) -> None:
        self._expanded = True
        self._list.show()
        self._list_scroll.show()
        self._render_title()
        self._sync_list_height()

    def _toggle_rows(self) -> None:
        if not self._expanded:
            self._show_child_rows()
            return
        for widget in self._widgets:
            if widget.is_expanded():
                widget.toggle()
        self._expanded = False
        self._list.hide()
        self._list_scroll.hide()
        self._render_title()

    # ---- 整批停止（列表底那一行） ---------------------------------------
    def stop_all_note_text(self) -> str:
        """上一次整批停止的汇总（没有就空串）。"""
        return self._stop_all_note

    def _stop_all_targets_text(self) -> str:
        rows = self.stoppable_rows()
        names = [self.row_target_name(row) for row in rows]
        if not names:
            return ""
        shown = "、".join(names[:3])
        return shown + (f" 等 {len(names)} 个" if len(names) > 3 else "")

    def _sync_stop_all(self) -> None:
        """底那一行只在"这一块展开着、而且还有能停的行（或上一次的结局还在）"时出现。"""
        rows = self.stoppable_rows()
        stoppable = bool(rows)
        self._bulk.setVisible(self._expanded and (stoppable or bool(self._stop_all_note)))
        # 没有可停的行时只剩汇总那一句：不给一枚点了什么都不做的按钮。
        self.stop_all_button.setVisible(self._bulk.isVisibleTo(self)
                                        and (stoppable or self._stop_all_busy))
        self.stop_all_button.setEnabled(stoppable and not self._stop_all_busy)
        self.stop_all_button.setText(
            STOP_ALL_PENDING_TEXT if self._stop_all_busy else STOP_ALL_TEXT)
        # 整批停止也要点名对象：谁会被停、一共几个，悬停和读屏都写得出来。
        targets = self._stop_all_targets_text()
        if targets:
            scope = (f"停掉这 {len(rows)} 个还在跑或排队的子任务（{targets}）："
                     "本回合自己继续。")
            self.stop_all_button.setAccessibleName(
                f"{STOP_ALL_TEXT}（整批 {len(rows)} 个：{targets}）")
        else:
            scope = STOP_ALL_SCOPE
            self.stop_all_button.setAccessibleName(f"{STOP_ALL_TEXT}（整批）")
        self.stop_all_button.setToolTip(scope + "请在 3 秒内再次点击确认。")
        self.stop_all_scope.setText(targets)
        self.stop_all_scope.setToolTip(scope)
        self.stop_all_scope.setAccessibleName(scope)
        self.stop_all_scope.setVisible(bool(targets) and not self._stop_all_note)
        self.stop_all_note.setVisible(bool(self._stop_all_note))
        self._sync_list_height()

    def stop_all(self) -> None:
        """一次停掉列表里所有还在跑 / 排队的 child：**逐项** `task.cancel`，再汇总。

        没有新的 RPC：还是那一个 `task.cancel`，只是按列表顺序一条一条发（不并发，
        免得一次打出去 N 个请求）。也没有新的终态：每一行的结局仍由服务端那句原话决定，
        这里只多给一句"整批停成了几个 / 哪几个没成"。
        """
        if self._stop_all_busy:
            return
        tasks = tuple(str(row.task_id) for row in self.stoppable_rows())
        if not tasks:
            return
        # 每条 child 的通道在 GUI 线程上现算（接线层给的是计划器，worker 只拿纯数据）。
        calls = [(task_id, _worker_call(self._canceller, task_id)) for task_id in tasks]
        self._stop_all_busy = True
        self._stop_all_note = ""
        self._sync_stop_all()
        post = self._result_port()

        def work() -> None:
            outcomes = []
            for task_id, cancel in calls:
                if cancel is None:
                    outcomes.append(task_tree.CancelOutcome(
                        task_id=task_id, accepted=False, reason="",
                        note="这一轮没有停止通道（面板没有接上服务端）"))
                    continue
                try:
                    outcome = cancel()
                except Exception as error:  # noqa: BLE001 - 拒绝原因必须上屏
                    outcome = task_tree.CancelOutcome(
                        task_id=task_id, accepted=False, reason="",
                        note=str(error) or type(error).__name__)
                if outcome is None:
                    outcome = task_tree.CancelOutcome(
                        task_id=task_id, accepted=False, reason="",
                        note="服务端没有回答")
                outcomes.append(outcome)
            _deliver(post, KIND_STOP_ALL, "", tuple(outcomes))

        _off_thread(work, name=STOP_ALL_THREAD_NAME)

    def _on_stop_all_done(self, outcomes) -> None:
        """逐项结局落地：每一行写自己的那一句，底那一行写整批的汇总。"""
        self._stop_all_busy = False
        outcomes = tuple(outcomes or ())
        by_task = {str(getattr(item, "task_id", "") or ""): item for item in outcomes}
        for widget in self._widgets:
            outcome = by_task.get(widget.task_id())
            if outcome is not None:
                widget.apply_cancel_outcome(outcome)
        self._stop_all_note = task_tree.stop_all_text(outcomes)
        self.stop_all_note.setText(self._stop_all_note)
        self._sync_stop_all()
        self.stopAllResolved.emit(
            self._stop_all_note,
            bool(outcomes) and all(item.accepted and item.settled for item in outcomes))

    def bind_task_names(self, tools) -> None:
        for cell in tools:
            if task_tree._field(cell, "tool_name") != task_tree.SPAWN_TOOL:
                continue
            match = task_tree.SPAWN_LINE.match(str(task_tree._field(cell, "summary") or ""))
            name = str(task_tree._field(cell, "target") or "").strip()
            if match and name and not name.startswith("task:"):
                self._task_names[match.group("task")] = " ".join(name.split())

    def task_name(self, row):
        recorded = self._task_names.get(row.task_id)
        if recorded:
            return recorded
        if getattr(row, "has_role", False):
            return {
                "executor": "执行分配的工作",
                "planner": "制定执行计划",
                "reviewer": "核对结果与风险",
                "custom": "完成自定义任务",
            }.get(row.role_kind, "执行分配的工作")
        return "任务描述未记录" if row.task_id else "未创建任务"

    def header_state(self) -> str:
        """标题行左边那颗图形：有在跑的就是在跑，否则按失败 → 排队 → 完成 → 待派出排。

        排队中的行落进"待办"那一格：它还没开始跑，但也**不是**"已结束"——所以它既不进
        "全都是终态"那条分支，也不会被画成完成。
        """
        rows = self._rows
        if task_tree.live_count(rows):
            return STATE_RUNNING
        if any(row.status in task_tree.FAILED_STATUSES for row in rows):
            return STATE_FAILED
        if task_tree.queued_count(rows):
            return STATE_PENDING
        if rows and all(row.status in ("committed", "settled", "cancelled") for row in rows):
            return STATE_DONE if all(row.status in ("committed", "settled") for row in rows) \
                else STATE_STOPPED
        return STATE_PENDING

    def status_counts(self) -> dict[str, int]:
        """全部子任务的真实计数（在跑 / 排队 / 没做成 / 未回报 / 已完成 / 已停）。"""
        rows = self._rows
        return {
            "total": len(rows),
            "running": task_tree.live_count(rows),
            "queued": task_tree.queued_count(rows),
            "failed": sum(1 for row in rows if row.status in task_tree.FAILED_STATUSES),
            "unreported": sum(1 for row in rows if row.is_unreported),
            "done": sum(1 for row in rows if row.status in task_tree.DELIVERED_STATUSES),
            "stopped": sum(1 for row in rows if row.status == "cancelled"),
        }

    def meta_from_rows(self) -> str:
        """标题写真实数量：在跑、待开始、待合入、失败与结果待确认。

        每一格都从行自己的状态数出来，不从总数反推。失败与未知始终保留；待合入
        与在跑可以同时出现，因为它们描述不同 child 的真实阶段。
        """
        counts = self.status_counts()
        total = counts["total"]
        if not total:
            return "0 个"
        parts = [f"{total} 个"]
        if counts["failed"]:
            parts.append(f"{counts['failed']} 个没做成")
        if counts["running"]:
            parts.append(f"{counts['running']} 个在跑")
        if counts["queued"]:
            parts.append(f"{counts['queued']} 个待开始")
        if counts["done"]:
            parts.append(f"{counts['done']} 个待合入")
        if counts["stopped"]:
            parts.append(f"{counts['stopped']} 个已停止")
        if counts["unreported"]:
            parts.append(f"{counts['unreported']} 个结果待确认")
        return "，".join(parts)

    def row_target_name(self, row) -> str:
        """停止/当前项要点的那个对象名（角色名优先，其次任务名）。"""
        if getattr(row, "has_role", False):
            return str(getattr(row, "role_name", "") or getattr(row, "role_id", "") or "角色子任务")
        return str(self.task_name(row) or "子任务")

    def current_row(self):
        """折叠时保留的那一行：在跑 → 排队 → 失败 → 未回报 → 第一条。"""
        rows = self._rows
        if not rows:
            return None
        for pick in (
            lambda row: row.is_live,
            lambda row: row.is_queued,
            lambda row: row.status in task_tree.FAILED_STATUSES,
            lambda row: row.is_unreported,
        ):
            for row in rows:
                if pick(row):
                    return row
        return rows[0]

    def task_caption(self, row) -> str:
        name = self.row_target_name(row)
        task = self._task_names.get(row.task_id)
        return f"{name} {task}" if task and task != name else name

    def current_text(self) -> str:
        """折叠时标题行中间保留的对象与当前动作。"""
        row = self.current_row()
        if row is None:
            return ""
        name = self.task_caption(row)
        if row.is_live:
            action = row.progress_note or "进行中"
        elif row.is_queued:
            action = row.progress_note or "待开始"
        elif row.status in task_tree.FAILED_STATUSES:
            reason = str(getattr(row, "refusal", "") or "")
            action = f"{row.status_text}：{reason}" if reason else row.status_text
        else:
            action = row.status_text
        if getattr(row, "detached", False) and (row.is_live or row.is_queued):
            action = f"{action} · 后台"
        return f"{name}：{action}" if action else name

    def header_title_text(self) -> str:
        """标题那一格：有角色（鱼群派出来的）时是「鱼群」，否则还是「子任务」。"""
        if any(getattr(row, "has_role", False) for row in self._rows):
            return FISH_TITLE
        return HEADER_TITLE

    def stoppable_rows(self) -> tuple:
        """能被「全部停止」一次停掉的行（有 task id、且还没收口）。"""
        return tuple(row for row in self._rows
                     if row.is_stoppable and str(row.task_id or "").strip())

    def _render_title(self) -> None:
        rows = self._rows
        title = self.header_title_text()
        current = "" if self._expanded else self.current_text()
        self.header.set_title(title)
        self.header.set_glyph(self.header_state())
        self.header.set_meta(self.meta_from_rows())
        self.header.set_current(current)
        self.header.set_expanded(self._expanded)
        time_limit = max((row.wall_clock_ms for row in rows), default=0)
        budget = f"最长 {task_tree._duration(time_limit)}" if time_limit else ""
        self.header.setAccessibleName(
            " ".join(filter(None, (title, self.meta_from_rows(), current))))
        self.header.setAccessibleDescription(" · ".join(filter(None, (current, budget)))
                                             or "没有子任务")
        self.header.setToolTip("\n".join(filter(None, (
            "收起子任务" if self._expanded else "展开子任务", current, budget))))
        self._sync_stop_all()

    # ---- 读 ------------------------------------------------------------
    def rows(self) -> tuple:
        return self._rows

    def row_widgets(self) -> tuple:
        return tuple(self._widgets)

    def title_text(self) -> str:
        """标题行那一段（`子任务 2 个 · 1 个在跑`）——**不含**任何任务名。"""
        return " ".join(filter(None, (self.header.title_text(), self.header.meta_text())))

    def header_title(self) -> str:
        return self.header.title_text()

    def header_meta(self) -> str:
        return self.header.meta_text()

    def caret_direction(self) -> str:
        return self.header.caret_direction()

    # ---- 写 ------------------------------------------------------------
    def bind_reader(self, reader) -> None:
        self._reader = reader
        for widget in self._widgets:
            widget.bind_reader(reader)

    def bind_child_reader(self, child_reader) -> None:
        """`task.read` 的读口（只读 RPC）：展开时读这个 child 自己的工具行。"""
        self._child_reader = child_reader
        for widget in self._widgets:
            widget.bind_child_reader(child_reader)

    def bind_child_live(self, child_live) -> None:
        """child 自己事件流的订阅口：展开一行才订，收起/销毁就退订。"""
        self._child_live = child_live
        for widget in self._widgets:
            widget.bind_child_live(child_live)

    def release_live(self) -> None:
        """整块要摘掉了：把每一行的订阅都退掉。

        为什么在这里显式退而不是等控件 `destroyed`：PySide 在接收者自己就是被销毁对象时
        会先把它自己的槽断开，靠 `destroyed` 自清理并不可靠。摘块的调用方（lane 的
        `_drop_task_tree`）负这个责，判据才站得住。
        """
        for widget in self._widgets:
            widget.release_live()

    def show_rows(self, rows, *, refs=None, parent_terminal: bool = False) -> None:
        """把一批 child 画上去（幂等：同一批再喂一遍不重建控件）。

        行按**稳定键**复用（有 `taskId` 用 id，没有就按它在流里的次序）：一次普通的状态
        更新只改文字与按钮，不重建控件——否则用户正展开着的明细会被重画吃掉。
        """
        rows = tuple(rows or ())
        refs = dict(refs or {})
        key = (tuple((row.task_id, row.status, row.note, row.cancel_requested,
                      row.requests, row.wall_clock_ms, row.tool_time_ms,
                      getattr(row, "role_id", ""), getattr(row, "role_name", ""),
                      getattr(row, "role_kind", ""), getattr(row, "model_id", ""),
                      getattr(row, "progress_note", ""), getattr(row, "progress_at", 0),
                      getattr(row, "refusal", ""), getattr(row, "result_revision", 0),
                      getattr(row, "detached", False))
                     for row in rows),
               bool(parent_terminal))
        self._rows = rows
        self._render_title()
        if key == self._sig:
            for widget in self._widgets:
                widget.bind_output_refs(refs)
                # 行没变，但"属不属于还开着的那个父回合"可能变了：这一枚要重画。
                widget.sync_resume()
            return
        self._sig = key
        reusable = {widget.stable_key(): widget for widget in self._widgets}
        widgets = []
        for row in rows:
            widget = reusable.pop(_row_key(row), None)
            if widget is None:
                widget = SubtaskRow(row, self, reader=self._reader,
                                    child_reader=self._child_reader,
                                    canceller=self._canceller,
                                    child_live=self._child_live,
                                    resumer=self._resumer,
                                    resume_verdict=self._resume_verdict)
                widget.cancelRequested.connect(self.cancelRequested)
                widget.bind_output_refs(refs)
            else:
                widget.bind_reader(self._reader)
                widget.bind_child_reader(self._child_reader)
                widget.bind_child_live(self._child_live)
                widget.bind_resumer(self._resumer)
                widget.bind_resume_verdict(self._resume_verdict)
                # 先换引用再重画：`bind_row` 会按新的 `detail_key` 去读结果体。
                widget.bind_output_refs(refs)
                widget.bind_row(row)
            widgets.append(widget)
        for stale in reusable.values():
            # 这一行被摘掉了：它的订阅也在这里退掉（不等 `deleteLater` 生效的那一刻，
            # 否则"订阅数回基线"就要靠事件循环什么时候才轮到删对象）。
            stale.release_live()
            self._rows_layout.removeWidget(stale)
            stale.setParent(None)
            stale.deleteLater()
        self._widgets = widgets
        self._relayout(widgets)
        self._render_title()
        self.setVisible(bool(rows))
        self._sync_list_height()

    def _relayout(self, widgets) -> None:
        """键顺序变了才重排（同序时不碰布局，免得每帧都引一次布局）。"""
        current = [self._rows_layout.itemAt(index).widget()
                   for index in range(self._rows_layout.count())]
        if current == list(widgets):
            return
        for widget in widgets:
            self._rows_layout.removeWidget(widget)
        for index, widget in enumerate(widgets):
            self._rows_layout.insertWidget(index, widget)

    def _note_cancel(self, outcome) -> None:
        """一行的取消有了结局：交给宿主（面板）写一句状态行。"""
        if callable(self._on_cancel_note):
            self._on_cancel_note(outcome)

    def _note_resume(self, outcome) -> None:
        """一行的续跑有了结局：交给宿主写一句状态行（`task.resume` 的结果不只在行里）。"""
        if callable(self._on_resume_note):
            self._on_resume_note(outcome)

    def bind_canceller(self, canceller) -> None:
        """换一个停止通道（测试与"这一轮换了回合"都走这里，不重建控件）。"""
        self._canceller = canceller
        for widget in self._widgets:
            widget._canceller = canceller

    def bind_resumer(self, resumer) -> None:
        """换一个续跑通道（同 `bind_canceller`：不重建控件）。"""
        self._resumer = resumer
        for widget in self._widgets:
            widget.bind_resumer(resumer)
