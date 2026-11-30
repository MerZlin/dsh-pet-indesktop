"""输入栏上方活动坞（`subtasks` 槽）里的子任务视图：列表 + 展开（含 child 自己的工具行）
+ **单停这一个** + **整批停止**。不是弹窗，也不进正文消息流。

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
* 读也是**展开时在工作线程里问**的（`task.read` 的客户端超时 45 s，同步读等于把界面
  冻在展开那一拍）：回音带**控件代次**回到 GUI 线程，迟到的答案不覆盖新事实、也不去
  碰已经销毁的控件；读失败留着原因，**收起再展开就重试**——一次断链不许把这一行钉死。
  同一个 child **只许一条在飞**：读在飞时再怎么收起/展开都只记意图，落地时才补发。
* 同一条 child 的新事实（状态/额度/note 变了）落在**同一个控件**上，用户展开的明细
  不会被重画吃掉；控件按稳定键复用，换 child 才换代。

判定全部来自 `pet.assistant.task_tree`（纯函数），这里只画。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import task_tree
from . import theme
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

#: 一根工作线程的名字（`task.read` 与 `task.cancel` 各一根，取结局时按名字认）。
READ_THREAD_NAME = "assistant-subtask-read"
#: 「全部停止」那根线程（逐项顺序取消；与单停的线程分开，便于测试按名字认）。
STOP_ALL_THREAD_NAME = "assistant-subtask-stop-all"

#: 行内状态图形的左侧缩进与到任务名的间隙（行文字与卡片左边缘仍是一条线）
ROW_GLYPH_INSET = 1
ROW_GLYPH_GAP = 8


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


class SubtaskRow(QFrame):
    """一个 child 的一行；展开里是它的产物与它自己的工具行，按钮只停这一个。"""

    cancelRequested = Signal(str)   # task_id（空串 = 这一行没有 id，只有被拒的原因）
    #: 工作线程里的取消结局回到 GUI 线程（跨线程 emit 走队列连接）。
    cancelResolved = Signal(object)  # task_tree.CancelOutcome
    #: 工作线程里 `task.read` 的回音回到 GUI 线程（同上；载荷带控件代次）。
    childReadResolved = Signal(object)  # _ChildReadResult
    #: child 自己事件流的一行实时摘要到了（读线程 → GUI 线程；只是"重画这一行"的信号）。
    childLiveTick = Signal()

    def __init__(self, row, parent=None, *, reader=None, child_reader=None,
                 canceller=None, child_live=None) -> None:
        super().__init__(parent)
        self.setObjectName(ROW_OBJECT)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._row = row
        self._reader = reader
        self._child_reader = child_reader
        self._canceller = canceller
        #: `child_live(view, on_text) -> 退订函数`：按 child 自己的身份订阅它的实时进度。
        #: 只有**展开**时才订阅，收起/换 child/销毁就退订（不轮询、不常驻）。
        self._child_live = child_live
        self._live_unsubscribe = None
        self._live_text = ""
        self._owner = parent
        self.refs = {}
        self._expanded = False
        self._detail_loaded = False
        self._facts_key = None
        self._facts_cache = None
        self._cancel_sent = False
        self._cancel_outcome = None
        self._cancel_note = ""
        #: `task.read`：代次 / 在飞条数 / 待读意图 / 最近一次落地的答案（`None` = 还没读到）。
        self._read_lock = threading.Lock()
        self._read_generation = 0
        self._reads_in_flight = 0
        self._child_read_wanted = False
        self._child_result = None
        #: 控件还活着吗：销毁之后迟到的回音一个字都不许写。
        self._alive = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.ACTIVITY_GAP)
        head = QHBoxLayout()
        head.setSpacing(12)
        layout.addLayout(head)
        self.expand_button = InlineDisclosure(self)
        self.expand_button.clicked.connect(self.toggle)
        head.addWidget(self.expand_button, 1)
        summary = QHBoxLayout(self.expand_button)
        summary.setContentsMargins(0, 0, 0, 0)
        summary.setSpacing(0)
        self.status_glyph = StatusGlyph(STATE_PENDING, self.expand_button)
        summary.addSpacing(ROW_GLYPH_INSET)
        summary.addWidget(self.status_glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        summary.addSpacing(ROW_GLYPH_GAP)
        self.text_label = InlineText(self.expand_button)
        self.text_label.setObjectName(ROW_TEXT_OBJECT)
        self.text_label.setFont(theme.sans_font(theme.BODY_PX, QFont.Weight.Medium))
        summary.addWidget(self.text_label, 1)
        #: 右侧"必要状态"：只在**异常/等待**那一侧出现（已请求取消 / 没能派出 / 已停止 /
        #: 失败）。在跑与完成由图形自己说，不再写一遍字。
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

        self.cancelResolved.connect(self._on_cancel_resolved)
        self.childReadResolved.connect(self._on_child_read_result)
        self.childLiveTick.connect(self._on_child_live_tick)
        self.destroyed.connect(self._on_destroyed)

    # ---- 读 ------------------------------------------------------------
    def row(self):
        return self._row

    def is_expanded(self) -> bool:
        return self._expanded

    def detail_text(self) -> str:
        return "\n".join(filter(None, (self.detail_label.text(), self.tool_log.toPlainText())))

    def cancel_requested(self) -> bool:
        return self._cancel_sent

    def cancel_outcome(self):
        return self._cancel_outcome

    def child_view(self):
        """展开时读到的 child 事实（`task.read` 的答案）；没读或读不到时 `None`。"""
        result = self._child_result
        return result.view if result is not None else None

    def bind_child_reader(self, child_reader) -> None:
        """`task_id -> ChildTaskView` 的读口（只读 RPC）。没有它就没有工具行可画。"""
        self._child_reader = child_reader

    def bind_reader(self, reader) -> None:
        """结果体（`blob.read` 一页）的读口。"""
        self._reader = reader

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
        if (str(getattr(previous, "task_id", "") or "") != str(row.task_id or "")
                or str(getattr(previous, "status", "") or "") != str(row.status or "")):
            self._invalidate_child_read()
        self._render_row_text()
        self._sync_cancel_button()
        if self._expanded:
            self._start_child_read()
            self.refresh_detail()

    def _invalidate_child_read(self) -> None:
        """作废读到的这一份，并让**还在飞**的那一次结果不再改事实（控件代次 +1）。

        在飞的那一条不许被这里"抹掉"：它仍旧占着"单飞"的名额，落地时（哪怕结果是旧的）
        由 `_on_child_read_result` 补发新的那次读——同一时刻永远只有一条在飞。
        """
        with self._read_lock:
            self._read_generation += 1
            self._child_result = None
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
                fields.append(("结果", "还没回报（子任务还在跑，产物等它收尾后才存在）"))
            elif self._reader is None and self.child_view() is None:
                fields.append(("结果", "这一轮没有读口，产物读不出来"))
        self.detail_label.set_fields(fields)
        self.tool_log.set_lines(self._tool_lines())

    def _tool_lines(self) -> list:
        """这个 child **自己的**动作行（`task.read` RPC），读不到就如实说读不到。

        为什么不是从父回合的结果体里折：那里只有摘要和引用，而且只在模型恰好读过
        的时候才存在。展开一行要能立刻看到"它到底做了什么"。
        """
        row = self._row
        if not row.task_id:
            return []
        if not callable(self._child_reader):
            return ["工具行：这一轮没有读口，看不到它自己的工具调用"]
        result = self._child_result
        if result is not None and result.error:
            if self._reads_in_flight:
                return [f"工具行：上一次读失败（{result.error}），正在重试…"]
            return [f"工具行：读不出来（{result.error}）：收起再展开会再问一次"]
        view = result.view if result is not None else None
        if view is None:
            if self._reads_in_flight:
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
        if not self._child_read_wanted or self._reads_in_flight:
            return
        if self.child_view() is not None:
            self._child_read_wanted = False      # 已经有答案了：这次意图作废
            return
        task_id = str(self._row.task_id or "")
        reader = self._child_reader
        if not task_id or not callable(reader):
            self._child_read_wanted = False
            return
        self._child_read_wanted = False
        with self._read_lock:
            self._read_generation += 1
            generation = self._read_generation
            self._reads_in_flight += 1

        def work() -> None:
            view, error = None, ""
            try:
                view = reader(task_id)
            except Exception as failure:  # noqa: BLE001 - 读不出来要说，不许假装它没调过工具
                error = str(failure) or type(failure).__name__
            self._apply_child_read(_ChildReadResult(
                generation=generation, task_id=task_id, view=view, error=error))

        threading.Thread(target=work, name=READ_THREAD_NAME, daemon=True).start()

    def _apply_child_read(self, result) -> None:
        """工作线程把回音落到这一行：代次不是当前这个就不改事实，但**照样报一次收口**。

        事实整体替换一个不可变对象（读侧只取一次）。这里落的都是**纯 Python 事实**
        （`_reads_in_flight` / `_child_result`，一把 `threading.Lock` 保护），不碰任何
        Qt 对象；真正画由 GUI 线程上那根信号负责。控件已经销毁时连信号都不发，
        写进死对象的也只是这两个 Python 属性（`test_..._does_not_touch_it` 用
        `threading.excepthook` + `child_view()` 两侧钉住）。
        """
        with self._read_lock:
            self._reads_in_flight = max(0, self._reads_in_flight - 1)
            if result.generation == self._read_generation:
                self._child_result = result
        if not self._alive:
            return
        try:
            self.childReadResolved.emit(result)
        except RuntimeError:
            # C++ 那一半已经销毁（`deleteLater` 生效）：这次回音只能作废。
            return

    def _on_child_read_result(self, result) -> None:
        if result is None or not self._alive:
            return
        # 在飞的都落地了：读在飞期间攒下的那次展开意图在这里补发（此刻仍然只有一条在飞）。
        self._dispatch_child_read()
        if self._child_result is not result:
            return                          # 属于旧代 / 已被替换：不拿它重画
        if self._expanded:
            # 身份要到这次读落地才存在：展开时那一次订阅可能还没条件订，在这里补上。
            self._start_child_live()
            self.refresh_detail()

    # ---- 实时进度（child 自己的事件流；只在展开期间订阅） -----------------
    def _start_child_live(self) -> None:
        """展开期间订阅 child 自己的事件流，一次 attach。没有身份就不订。"""
        if self._live_unsubscribe is not None or not callable(self._child_live):
            return
        view = self.child_view()
        if view is None:
            return                          # 读还没落地：等 `_on_child_read_result` 再订
        if not getattr(view, "child_identity", None):
            return                          # 老服务端没有说话的身份：宁可不订，也不冒充
        try:
            self._live_unsubscribe = self._child_live(view, self._on_child_live_text)
        except Exception:  # noqa: BLE001 - 订不上只是没有实时进度，不许把这一行打死
            self._live_unsubscribe = None
            return
        if not self._live_text:
            self._live_text = ""

    def _stop_child_live(self) -> None:
        """收起 / 换 child / 销毁：退订，并把实时那一句清掉（不留在屏幕上的旧话）。"""
        unsubscribe, self._live_unsubscribe = self._live_unsubscribe, None
        self._live_text = ""
        if callable(unsubscribe):
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001 - 退订失败不许冒到界面
                pass

    def _on_child_live_text(self, text) -> None:
        """读线程里收到一行实时摘要：只落纯 Python 事实，重画交给 GUI 线程的信号。

        收起或已经退订之后迟到的那一行**不许再进来**（否则它会在屏幕上留到下次展开）。
        """
        if self._live_unsubscribe is None or not self._expanded or not self._alive:
            return
        self._live_text = str(text or "")
        try:
            self.childLiveTick.emit()
        except RuntimeError:
            return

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
            self._facts_cache = task_tree.DetailFacts(error=f"读不出来：{error}")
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

        服务端的排空窗口最长 20 s，所以真的发请求时它在工作线程里跑，结果用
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
        canceller = self._canceller
        if not callable(canceller):
            self._on_cancel_resolved(task_tree.CancelOutcome(
                task_id=task_id, accepted=False, reason="",
                note="这一轮没有停止通道（面板没有接上服务端）"))
            return

        def work() -> None:
            try:
                outcome = canceller(task_id)
            except Exception as error:  # noqa: BLE001 - 拒绝原因必须上屏
                outcome = task_tree.CancelOutcome(
                    task_id=task_id, accepted=False, reason="",
                    note=str(error) or type(error).__name__)
            if outcome is None:
                outcome = task_tree.CancelOutcome(task_id=task_id, accepted=False,
                                                  reason="", note="服务端没有回答")
            self.cancelResolved.emit(outcome)

        threading.Thread(target=work, name="assistant-subtask-cancel", daemon=True).start()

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

    def task_id(self) -> str:
        return str(getattr(self._row, "task_id", "") or "")

    def state(self) -> str:
        """这一行**画出来**的图形状态（`running` / `done` / `failed` / `stopped` / `pending`）。"""
        row = self._row
        if self._cancel_outcome is not None and self._cancel_outcome.accepted \
                and self._cancel_outcome.settled:
            return STATE_STOPPED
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
        note = self._cancel_note or ("已请求取消" if row.cancel_requested else "")
        if not note and row.is_queued:
            note = row.status_text
        if not note and (row.is_unreported or row.status in ("failed", "refused", "conflict")):
            note = row.refusal or row.note or row.status_text
        if self._cancel_outcome is not None and self._cancel_outcome.accepted \
                and self._cancel_outcome.settled:
            # 结局用服务端那一句原文（「已停止这一个子任务」），不压成一个词
            note = self._cancel_note or "已停止"
        # 在跑 / 完成由图形自己说，不再写一遍字（屏幕上是"名字 + 图形"，不是状态列）。
        if state in (STATE_RUNNING, STATE_DONE) and not self._cancel_sent:
            note = ""
        self.text_label.setText(name)
        self.state_label.setText(note)
        self.state_label.setVisible(bool(note))
        self.state_label.setToolTip(row.status_text)
        self.expand_button.setAccessibleDescription("；".join(
            filter(None, (state_word(state), note, row.status_text))))
        action = "收起" if self._expanded else "查看"
        self.expand_button.setAccessibleName(f"{action}详情：{name}")
        self.expand_button.setToolTip("\n".join(filter(None, (
            f"{action}详情", name, self.role_task_hint()))))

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

    def _sync_cancel_button(self) -> None:
        """收口 / 未回报的行不摆停不掉的按钮；点过取消的那一行把结局留在原处。

        排队中的行照样能停：服务端按 task id 取消，不需要它先起来。
        """
        stoppable = bool(self._row.is_stoppable)
        self.cancel_button.setVisible(stoppable or self._cancel_sent)
        if not self._cancel_sent:
            self.cancel_button.setEnabled(stoppable)


class SubtaskPanel(QFrame):
    """页内整块：标题一句 + N 行。没有子任务时调用方整块收起来。"""

    cancelRequested = Signal(str)
    #: 一次「全部停止」的汇总（一句话，+ 是不是全都停成了）；宿主把它写到状态行。
    stopAllResolved = Signal(str, bool)
    #: 工作线程里逐项取消的顺序结局回到 GUI 线程（跨线程 emit 走队列连接）。
    stopAllDone = Signal(object)

    def __init__(self, parent=None, *, on_cancel=None, reader=None,
                 child_reader=None, on_cancel_note=None, child_live=None) -> None:
        super().__init__(parent)
        self.setObjectName(PANEL_OBJECT)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        #: `task_id -> CancelOutcome`：行上的「取消这一个」真正打的那个通道。
        self._canceller = on_cancel
        self._on_cancel_note = on_cancel_note
        self._reader = reader
        self._child_reader = child_reader
        #: `child_live(view, on_text) -> 退订函数`：展开一行时订阅 child 自己的事件流。
        self._child_live = child_live
        self._rows: tuple = ()
        self._task_names = {}
        self._widgets: list = []
        self._sig = None
        self._expanded = False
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
        self._list.hide()
        layout.addWidget(self._list)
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
        self.stopAllDone.connect(self._on_stop_all_done)
        self.stop_all_note = QLabel("", self._bulk)
        self.stop_all_note.setObjectName(ROW_STATE_OBJECT)
        self.stop_all_note.setTextFormat(Qt.TextFormat.PlainText)
        self.stop_all_note.setFont(theme.sans_font(theme.AUX_PX))
        self.stop_all_note.setWordWrap(True)
        self.stop_all_note.setSizePolicy(QSizePolicy.Policy.Preferred,
                                         QSizePolicy.Policy.Minimum)
        self.stop_all_note.hide()
        bulk.addWidget(self.stop_all_button, 0, Qt.AlignmentFlag.AlignLeft)
        bulk.addWidget(self.stop_all_note, 1)
        self._bulk.hide()
        layout.addWidget(self._bulk)

    def _show_child_rows(self) -> None:
        self._expanded = True
        self._list.show()
        self._render_title()

    def _toggle_rows(self) -> None:
        if not self._expanded:
            self._show_child_rows()
            return
        for widget in self._widgets:
            if widget.is_expanded():
                widget.toggle()
        self._expanded = False
        self._list.hide()
        self._render_title()

    # ---- 整批停止（列表底那一行） ---------------------------------------
    def stop_all_note_text(self) -> str:
        """上一次整批停止的汇总（没有就空串）。"""
        return self._stop_all_note

    def _sync_stop_all(self) -> None:
        """底那一行只在"这一块展开着、而且还有能停的行（或上一次的结局还在）"时出现。"""
        stoppable = bool(self.stoppable_rows())
        self._bulk.setVisible(self._expanded and (stoppable or bool(self._stop_all_note)))
        # 没有可停的行时只剩汇总那一句：不给一枚点了什么都不做的按钮。
        self.stop_all_button.setVisible(self._bulk.isVisibleTo(self)
                                        and (stoppable or self._stop_all_busy))
        self.stop_all_button.setEnabled(stoppable and not self._stop_all_busy)
        self.stop_all_button.setText(
            STOP_ALL_PENDING_TEXT if self._stop_all_busy else STOP_ALL_TEXT)
        self.stop_all_note.setVisible(bool(self._stop_all_note))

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
        canceller = self._canceller
        self._stop_all_busy = True
        self._stop_all_note = ""
        self._sync_stop_all()

        def work() -> None:
            outcomes = []
            for task_id in tasks:
                if not callable(canceller):
                    outcomes.append(task_tree.CancelOutcome(
                        task_id=task_id, accepted=False, reason="",
                        note="这一轮没有停止通道（面板没有接上服务端）"))
                    continue
                try:
                    outcome = canceller(task_id)
                except Exception as error:  # noqa: BLE001 - 拒绝原因必须上屏
                    outcome = task_tree.CancelOutcome(
                        task_id=task_id, accepted=False, reason="",
                        note=str(error) or type(error).__name__)
                if outcome is None:
                    outcome = task_tree.CancelOutcome(
                        task_id=task_id, accepted=False, reason="",
                        note="服务端没有回答")
                outcomes.append(outcome)
            self.stopAllDone.emit(tuple(outcomes))

        threading.Thread(target=work, name=STOP_ALL_THREAD_NAME, daemon=True).start()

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
        return self._task_names.get(row.task_id) or ("任务描述未记录" if row.task_id else "未创建任务")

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

    def meta_from_rows(self) -> str:
        """标题行右侧该写的**真实**数量：`4 个 · 1 个没做成 · 2 个在跑`。

        每一格都从行自己的状态数出来，**不许反推**（"总数 − 在跑 ⇒ 已结束"曾经把一整批
        排队中的 child 说成"已结束"）。一格都没有（全部已交付）时才写完成数，写的是
        完成数本身，不是"已结束"这种把未知也算进去的总结。

        **"没做成"必须写进这一行，且排在总数后第一位**：折叠是默认态，这一行是用户在
        展开前能读到的全部信息；而标题图形只在没有在跑的行时才轮到失败（`header_state`
        先判 running），所以"1 个失败 + 1 个还在跑"的那一格里，除了这一句没有任何失败信号。
        也不翻 `header_state` 的优先级：那批确实还在跑，把图形改成 ✗ 同样是假话。
        """
        rows = self._rows
        total = len(rows)
        if not total:
            return "0 个"
        parts = [f"{total} 个"]
        failed = sum(1 for row in rows if row.status in task_tree.FAILED_STATUSES)
        if failed:
            parts.append(f"{failed} 个没做成")
        running = task_tree.live_count(rows)
        queued = task_tree.queued_count(rows)
        if running:
            parts.append(f"{running} 个在跑")
        if queued:
            parts.append(f"{queued} 个排队")
        unreported = sum(row.is_unreported for row in rows)
        if unreported:
            parts.append(f"{unreported} 个未回报")
        done = sum(1 for row in rows if row.status in task_tree.DELIVERED_STATUSES)
        if done and not running and not queued:
            parts.append(f"{done} 个已完成")
        return " · ".join(parts)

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
        self.header.set_title(title)
        self.header.set_glyph(self.header_state())
        self.header.set_meta(self.meta_from_rows())
        self.header.set_expanded(self._expanded)
        time_limit = max((row.wall_clock_ms for row in rows), default=0)
        budget = f"最长 {task_tree._duration(time_limit)}" if time_limit else ""
        self.header.setAccessibleName(
            " ".join(filter(None, (title, self.meta_from_rows()))))
        self.header.setAccessibleDescription(budget or "没有子任务")
        self.header.setToolTip("\n".join(filter(None, (
            "收起子任务" if self._expanded else "展开子任务", budget))))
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
                      getattr(row, "progress_note", ""), getattr(row, "progress_at", 0))
                     for row in rows),
               bool(parent_terminal))
        self._rows = rows
        self._render_title()
        if key == self._sig:
            for widget in self._widgets:
                widget.bind_output_refs(refs)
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
                                    child_live=self._child_live)
                widget.cancelRequested.connect(self.cancelRequested)
                widget.bind_output_refs(refs)
            else:
                widget.bind_reader(self._reader)
                widget.bind_child_reader(self._child_reader)
                widget.bind_child_live(self._child_live)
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

    def bind_canceller(self, canceller) -> None:
        """换一个停止通道（测试与"这一轮换了回合"都走这里，不重建控件）。"""
        self._canceller = canceller
        for widget in self._widgets:
            widget._canceller = canceller
