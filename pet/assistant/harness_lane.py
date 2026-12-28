# -*- coding: utf-8 -*-
"""面板上的 Harness 引擎协作对象（R2-Wiring）：提交 / 停止 / 插话 / 审批 / 重试 / 继续。

为什么是协作对象而不是又一段 `panel.py` 代码：面板有条数预算（`test_architecture`
的 `ASSISTANT_PANEL_PY_LINE_BUDGET`），规则是"新职责先进责任模块"——`search_ui` /
`jobs_ui` / `write_confirm` / `plan_*` 都是先例。本模块因此拥有这一条引擎的全部接线，
面板只留四个钩子（发送 / 停止 / 插话 / 释放）与一个卡片插入点。

三条纪律：

1. **同一份投影**：气泡正文、任务中心的 `note`/状态、终态结论行、失败后的重试/继续
   都读 `harness_session.HarnessTurn.view()` —— 那是 canonical `SessionProjection`
   算出来的同一份视图，本模块不另算一份。
2. **不跑 provider**：Harness 引擎下这一轮一个字节都不走 `ChatService`；起不来就当场
   判失败（`_fail`），绝不偷偷回落进程内引擎。
3. **取消不是终态**：按停止只发 `turn.cancel`，终态由投影判定；`job.note` 在终态那一刻
   由任务注册表清空（L6）。
4. **附件先是工作区里的文件**：用户选的附件在发送口按回合复制进
   `<工作区>/.dsh-attachments/<turn>/`（`harness_attachments`），正文里写明工作区相对
   路径——模型的工具才真能打开那份文件。复制失败就**不发**这一句；账本与清场与旧引擎
   同一口径，重试按账本把原来那份重新挂上。

线程模型：`HarnessTurn.start()` 的消费线程只发排队信号；本模块的**方法**都在 GUI 线程
被调用（`on_view`/`on_terminal` 也是排队过来的），所以碰控件是安全的。

后台服务、终态用量、子任务 RPC 以及审批 / 提问 / 取消 / 关窗取消这些会阻塞的 RPC 都由
工作线程执行。子任务的模块级函数 `_child_read_offthread` / `_child_cancel_offthread` /
`_child_resume_offthread` / `_task_rows_offthread` / `_child_live_attach_offthread` /
`_child_live_detach_offthread`：子任务视图与子任务坞把它们放进工作线程
跑（`task.read` / `task.cancel` / `task.resume` / `task.list` 与实时 `session.attach` /
`session.detach` 都是会阻塞的 RPC）；决策卡与
取消的 worker 函数同样只拿纯数据，回执经跳板按令牌回到 GUI 线程。它们只拿
"客户端 + 身份 + 原父回合 + task id"这些纯数据，**不碰本类实例**，也不碰任何 QObject——否则
工作线程的帧就成了面板的持有者，面板先销毁时最后一次释放会落在非 GUI 线程
（`pet/qt_delivery.py` 记的那族）。接线层交给视图的是 `_ChildWorkerPlan`（计划器），
`plan(task_id)` 在 GUI 线程现算那份 `partial`。

**子任务列表读取是帧驱动 + 事件级触发的后台读取**（2026-12-13）：`_sync_task_tree` 每帧
只把已知的结构化行与这一帧的工具事实画出来，**不在 GUI 线程发 `task.list`**；要不要再问
一次由 `_maybe_read_task_rows` 判（新 `task.*` 事实、换回合、要问的回合集合变了、或者还有
在跑的行且过了合并窗），一次至多一条在飞，结局经 `offthread.OffThreadCall` 回到 GUI 线程
再按回合合并。迟到的答案按代次（`_task_read_epoch`）与逐 child 的帧事实代次丢弃。
"""
from __future__ import annotations

import logging
import threading
import time
import types
import uuid
import weakref
from dataclasses import dataclass
from functools import partial

from PySide6.QtCore import QObject, Qt, QTimer, Signal, QSize
from PySide6.QtGui import QFont, QTextOption
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout
from shiboken6 import isValid

from . import budget_top_up as top_up_mod
from . import close_confirm as close_confirm_mod
from . import deferred_release as deferred_release_mod
from . import delivery_context
from . import session_navigation
from . import session as session_view
from . import session_rail_refresh
from . import gui_identity
from .dispatch_ticket import DispatchTicket
from . import human_error
from . import background_view as background_mod
from . import harness_attachments as stage_mod
from . import harness_context as context_mod
from . import harness_history_ui as history_ui
from . import history_notice_queue
from . import harness_projection as projection_mod
from . import harness_rewind as rewind_mod
from . import harness_session as session_mod
from . import harness_sessions as sessions_mod
from . import harness_steer_plan as steer_plan_mod
from . import harness_usage as usage_mod
from . import jobs as jobs_mod
from . import memory_page as memory_page_mod
from . import off_gui
from . import plan_mode as plan_mode_mod
from . import problem_notice
from . import state_row as state_row_mod
from . import task_carryover
from . import task_resume as task_resume_mod
from . import task_tree as task_tree_mod
from . import task_tree_view as task_tree_view_mod
from . import terminal_report as report_mod
from . import ui_prefs
from . import theme
from .chrome import tinted_icon
from .cards import ROLE_ASSISTANT, ROLE_USER, STATE_DONE, STATE_FAILED, STATE_STREAMING
from .source_text import SourceTextEdit
from .decision_dock import DecisionCard, action_button
from .harness_connection import LaneConnection
from . import offthread
from .offthread import OffThreadCall
from ..chat import question_card as question_mod
from ..chat import terminal_reason as reason_mod
from .. import qt_delivery
from ..harness_client import client as harness_client_mod
from ..harness_client.errors import HarnessConnectError, HarnessRpcError, HarnessTransportClosed
from ..harness_client.identity import SessionIdentity

log = logging.getLogger(__name__)


def _is_harness_assistant(value) -> bool:
    """测试把模块里的 `HarnessAssistant` 换成 `partial(..., profile_id=...)` 时仍认得出真实类型。"""
    cls = session_mod.HarnessAssistant
    while isinstance(cls, partial):
        cls = cls.func
    return isinstance(cls, type) and isinstance(value, cls)

#: "气泡 → turn"记忆的上限（一条会话同时挂在屏上的轮次远小于它；最坏也只是少一个入口）。
MAX_TURN_BUBBLES = 256

#: 行上那句实时摘要最多这么多个字（一行、截断，不把整段输出搬进明细）。
LIVE_TEXT_LIMIT = 120

#: 一次子任务列表读取最多替几个回合问（活回合 + 若干原父回合）。一帧至多派一条读取，
#: 每个回合一条 RPC；超出这个数的原父回合按"最久没读过"轮转，不会有谁被永远跳过。
TASK_LIST_MAX_TURNS = 8

#: 两帧之间至少隔这么久才为"还在跑/排队的行"再问一次列表。它是**合并窗**不是定时器：
#: 没有帧就没有读取，也没有任何定时器；同一时刻至多一条在飞。
TASK_LIST_COALESCE_S = 1.0


def live_line(item) -> str:
    """一条 child 事件 → 行上那一句实时摘要（认不出的返回空串，不编）。

    实时进度只用来回答"它现在在干什么"：取最近一段显示输出的最后一行；没有显示文本时
    退到 durable 事件里的 `summary`/`text`。截断到 `LIVE_TEXT_LIMIT`，不把整段正文塞进页面。
    """
    text = str(getattr(item, "text", "") or "")
    source = text
    if not source:
        payload = getattr(item, "payload", None)
        if isinstance(payload, dict):
            for key in ("summary", "text", "title", "name"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    source = value
                    break
    lines = [line.strip() for line in str(source or "").splitlines() if line.strip()]
    if not lines:
        return ""
    last = lines[-1]
    return last[-LIVE_TEXT_LIMIT:] if len(last) > LIVE_TEXT_LIMIT else last

#: 产物档（`verifySpec {mode: "artifacts"}`）的结论行必须带上这一句：那一档核对的是
#: "这一轮写下的文件还在、字节还是那一刻读回的那份、能打开的格式结构完整"，**没有**
#: 跑任何功能检查。写"测试通过"就是把一条真证据冒充成另一条（产品纪律：不许）。
ARTIFACT_SCOPE_TEXT = "产物已核对（未做功能检查）"

INCONCLUSIVE_NOTICE = "结果待确认"
PENDING_ITEMS_NOTICE = "还有 {count} 项待处理"

#: 桌宠镜像状态名。与 `pet.agent_link.assistant_mirror.MIRROR_STATES` 和
#: `panel._MIRROR_*` 是同一套词（`tests/test_assistant_harness_panel.py` 钉着这层对齐）：
#: 换词必须两边一起改，否则桌宠那边按 `unknown_state` 静默拒收。
MIRROR_WORKING = "working"
MIRROR_DONE = "done"
MIRROR_FAILED = "failed"
MIRROR_STOPPED = "stopped"

#: 面板"控制台状态行"的 kind（与 `panel.STATE_FAILED` 同值）。
STATE_BUSY = "busy"
CONNECTION_PENDING_TEXT = "正在接回执行引擎，请就绪后再试"

#: 引擎**开着**却拿不到接线时那两句（`send_lane` 的第三条路）：这一轮不派发、不回落旧引擎。
#: 两句都说清"没动任何东西"与下一步，因为用户看到的是状态行上唯一那一行字。
LANE_UNAVAILABLE_TEXT = (
    "执行引擎没接上（Harness 接线建不起来）：这一句没有发送，一个字节都没动，"
    "也没有退回旧引擎——重开助手再试，详情见日志。")
LANE_CLOSED_TEXT = (
    "这个助手窗口已经关了：这一句没有发送，也没有退回旧引擎——重新打开助手再发。")

#: 断网这一档**自己的**状态行 kind（不是 `failed`）：`terminal_report` 只给失败/停下两档
#: 动作措辞，别的档一个控件都不摆——而这一档恰恰不许摆「重试」。这一轮的结果是**未知**，
#: 重发等于把副作用不明的调用再打一次；能做的只有「重新连接」（见 `on_fault`）。
STATE_UNCONFIRMED = "unconfirmed"

#: 状态行在**没有具体动作**时那句兜底（P1-3 缺口 1）：投影没给 `note` 就回到这一句，
#: 一个阶段词都不编。运行期 `note` 变空时回落它；提交被 Harness 收下之后也由
#: [`SUBMIT_STATE_TEXT`] 换成它——同一句、同一处措辞，两个时刻共用一份文案。
#: W75-G5 第 5 项之后不再是「正在处理… · Harness」：`Harness` 是**实现细节**（哪个引擎
#: 在跑），用户按这一行判断"还要不要等"，得到的却是一个内部名字。这一刻唯一确定的事
#: 是"请求已经发出去了、在等模型的第一个字节"，所以就说这一件。
BUSY_STATE_TEXT = "正在等模型"

#: 按了发送、引擎还没收下时那一句（P2-2）。
#:
#: 提交被受理之前就写「正在等模型」是产品给不出的事实：引擎可能没起、共享连接可能被上一轮
#: 占着、提交也可能被直接拒掉——而这三种情况下用户都在盯着一句「正在等模型」，可那一轮
#: 根本没到过模型面前。两个时刻两句话：这句只说已经发生的事（交出去了、正在提交），
#: `turn.submit()` 不带异常返回的那一刻（Harness 真的收下了）才换成 [`BUSY_STATE_TEXT`]。
SUBMIT_STATE_TEXT = "已交给助手，正在提交"

#: 上下文代次在准备期间变化导致这一句没有提交时，状态行说的那一句。
#: 与 [`SUBMIT_STATE_TEXT`] 成对：`send_text()` 先写下提交中的事实，拒发时必须把它
#: 换成这句诚实的可重发提示，不能把用户留在「正在提交」的假忙里。
STALE_DISPATCH_STATE_TEXT = "会话上下文已更新，这一句没有发出去，请重新发送"
STALE_DISPATCH_TOOLTIP = "等上下文重读完成后重新发送即可；输入与附件都还在。"

#: 产品的"这条会话从哪儿来" → Harness 的来路词表（P1-1）。
#:
#: Harness 侧是**封闭枚举**（`contracts/submit-acceptance.md` / `events.md` 的
#: `payloadUserIntent.sourceKind`）：`ui` / `island` / `cli` / `headless` / `dsh` /
#: `scheduler` / `integration`。产品这边的 `source` 是会话记录用的另一套词（`panel` 等），
#: 两套词**不合并**，只在这一张表里映射一次。
#:
#: 映射不上的 `source`（例如 `import`：那是把历史会话导进来的路径，不是一次提交）
#: **不带这个键**——"提交方不声明来路"是合法声明，Harness 会按进程默认记录；猜一个最像
#: 的值，就是把四类入口全记成一条的老毛病换个方向再犯一次。
SOURCE_KIND_BY_PANEL_SOURCE = {
    "panel": "ui",
    "island": "island",
    "headless": "headless",
    "dsh": "dsh",
    "cli": "cli",
    "scheduler": "scheduler",
    "integration": "integration",
}

APPROVAL_OBJECT = "assistant-approval-card"
APPROVAL_SCOPE_FACT = "本次会话 30 分钟内，同一个工具同一版本对同一目标免询问"

#: 两个出口的措辞（决策坞四张卡共用一套词）：否定一律「不允许」，肯定按**真实范围**
#: 说清是哪一种——这张卡发的是本会话 30 分钟的 session grant，写文件确认那一次是
#: 一次性的。用同一个"允许"盖住两种范围，用户点完不知道自己刚才同意了多大一片。
APPROVAL_ALLOW_TEXT = "允许并记住 30 分钟"
APPROVAL_DENY_TEXT = "不允许"

#: 完整 diff 折叠区的尺寸带：矮了读不全一行增删，高了会把卡片撑掉整块对话区。
#: 宽度不设限——它跟卡片走（布局里是 Expanding）。
APPROVAL_DIFF_MIN_HEIGHT = 100
APPROVAL_DIFF_MAX_HEIGHT = 220

#: 短摘要按内容收紧，长路径和原文在只读区内换行。
APPROVAL_SUMMARY_MIN_HEIGHT = 34
APPROVAL_SUMMARY_MAX_HEIGHT = 120
APPROVAL_QUESTION_LIMIT = 48
APPROVAL_SUMMARY_LEAD = "仅操作摘要"

#: 展开区的两个形态共用同一块只读区，**材料也只有一种**：`theme.SINK` 底、无边框、
#: 圆角与卡片同心（卡 20 − 8 = `theme.RADIUS_SECTION`）。改前 diff 是 8px 圆角 + 1px
#: 描边、摘要是 4px 圆角 + 1px 描边，同一张卡上两种"材料"，而且那一条边框与卡片自己的
#: 发丝边叠成双层框（ops5.5 复核 P0①）。字体差异保留：diff 等宽（读的是代码），摘要
#: 跟随面板的常规 UI 字体（读的是一句话）。
_APPROVAL_DIFF_STYLE = f"""
    QTextEdit {{
        background: {theme.SINK};
        border: none;
        border-radius: {theme.RADIUS_SECTION}px;
        font-family: 'Consolas', 'Courier New', monospace;
        font-size: 13px;
        padding: 4px 10px;
        margin: 0;
    }}
"""

#: 一行摘要：**不写** `font-family`（跟随面板的常规 UI 字体），也不撑高度的下界。
#: 外边距**只能是 0**：左右两边的 16 由骨架的卡内距给一次，这一层再写一次就会叠成
#: 28/32 并把这一块推到比问句更靠右的位置（ops5.5 复核 ①）。
_APPROVAL_SUMMARY_STYLE = f"""
    QTextEdit {{
        background: {theme.SINK};
        border: none;
        border-radius: {theme.RADIUS_SECTION}px;
        font-size: 13px;
        padding: 1px 8px;
        margin: 0;
    }}
"""

#: 「允许」的完整范围由详情和按钮提示共用；简短事实行明确保留例外。
#:
#: T13 修的是措辞与行为的矛盾：卡上写着「只对这一次生效；不会记住授权」，而紧接着同一
#: 工具、同一目标的下一次调用没有弹卡，`permission_decision` 记的是 `session_grant`。
#: 行为是对的（W38 起就是这个设计），所以改的是这句话，不是放开/收紧授权。
#:
#: 逐条对得上实现，改这句之前先核这六处：
#:   * **30 分钟** —— `crates/pet-permission/src/lib.rs::SESSION_GRANT_TTL_MS`
#:     （30 * 60 * 1000）；`SessionGrantLedger::issue` 以最后一次允许起算（同一条 grant
#:     重复签发只把 deadline 往后推）；
#:   * **本次会话** —— grant 带 `session_id`，只有同一会话的回合读得到它
#:     （`SessionGrantLedger::live_for`）；
#:   * **同一个工具的同一条目标** —— 覆盖判据是工具名 + 实现版本 + 策略代次 + 目标前缀
#:     包含（`layer_b`），所以换工具、换目标都对不上；
#:   * **内存里、不写盘** —— 账本在 `TurnRunner` 上（`pet-loop`），进程退出即全部失效；
#:     因此这里**不**写"关掉窗口就失效"：`assistant_keep_running_on_close` 打开时关窗只
#:     detach、服务与账本都还在；
#:   * **被拒撤 grant** —— `revoke_tool` 撤掉该工具已发的所有 grant（跨会话），所以这条
#:     事实写在「拒绝」那颗按钮上（`APPROVAL_DENY_SCOPE`），不混进这句允许的承诺里；
#:   * **硬守卫不吃 grant** —— layer A 的 ask 在 `evaluate` 里直接压过 layer B，任何 grant
#:     都答不了它（那几条 ask 由执行档位 `ExecTier::answers` 单独回答）。
APPROVAL_ALLOW_SCOPE = (
    "允许的范围：本次会话内 30 分钟，同一个工具的同一版本对同一条目标（目录含它下面的路径）不再询问，"
    "以最后一次允许起算；换工具或换目标仍会再问，换一个会话也不认。"
    "这些允许不写盘，服务退出或重启就没了。"
    "例外：系统目录、解释器与终端、本机与内网地址这类询问不吃这里的允许"
    "（另行判定：再问你一次，或由你选的执行档位、声明过的端点预先回答）。"
)

#: 「拒绝」的后果里有一条用户看不见的：这次拒绝同时撤掉**这个工具**已发的允许
#: （`pet-loop` 的 deny 分支只认人的拒绝，见 `revoke_session_grants_for`）。跨会话撤回
#: 是刻意的——一句"不"否定的是同一份授权，重问一遍是用户刚选的那个结果。
APPROVAL_DENY_SCOPE = "不允许这一次调用（同时撤掉这个工具已经给过的允许）；这一轮会继续收尾"

#: 「需要确认」那条常显带（H0-F12）：审批/核对卡可能在**消息流中间**，用户往上读历史
#: 时看不见它。带子在会话页**顶部**常显，带一个跳转入口，替代"把用户拽到底部"。
NEED_CONFIRM_OBJECT = "assistant-need-confirm"
NEED_CONFIRM_TEXT_OBJECT = "assistant-need-confirm-text"
NEED_CONFIRM_JUMP_OBJECT = "assistant-need-confirm-jump"

#: 连接/消费故障与审批未确认挂在问题行上的**键**（H0-F06 / H0-F11）。两者都住在
#: `problem_notice` 的键表里：键决定"谁做了什么事之后撤掉自己那一条"，两处各有一份
#: 就会漂（本批之前这两个键住在这个文件里，键表里查不到）。
PROBLEM_FAULT = problem_notice.PROBLEM_FAULT
PROBLEM_APPROVAL = problem_notice.PROBLEM_APPROVAL
PROBLEM_BACKGROUND_REFRESH = "harness_background_refresh"
#: 引擎交来的计划没能进计划状态机（`plan-mode/<sid>.json` 仍是空稿）：卡不会出现，
#: 这句是它唯一的出口（修前只有一条 warning）。
PROBLEM_PLAN_ADOPT = "harness_plan_adopt"

#: 故障那一句（与 `harness_session.TurnFault.text` 同源，这里只做转出）。
FAULT_NOTICE = session_mod.FAULT_TEXT_TRANSPORT

#: 会产生后台服务的工具（L1 产品侧 `exec.start` 一起子进程，`background.list` 里就多
#: 一条待保留的服务）。帧到达时的刷新判据只看这一个名字——不猜还有谁会起进程。
BACKGROUND_SERVICE_TOOLS = frozenset({"exec.start"})


class NeedConfirmBar(QFrame):
    """会话页顶部那条常显的「需要确认」（H0-F12）。

    为什么需要它：审批卡与核对卡都插在**消息流**里，用户往上翻着读历史时它可能
    完全在视口外。修前那两处每次更新都 `_scroll_to_bottom()`，等于用"把用户拽到底部"
    换"看得见卡"——刚修好的历史阅读体验又被审批破坏。现在改成：滚动**只在用户本来
    就贴底时跟随**（`force=False`），另外在顶部常显一条带子告诉你"有一件事等你点头"
    并给一个跳转入口。
    """

    jump_requested = Signal()
    #: 故障那一档的第二个动作：按游标重新连接（只补事件，不重放调用）。
    reconnect_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName(NEED_CONFIRM_OBJECT)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(8)
        self.label = QLabel("", self)
        self.label.setObjectName(NEED_CONFIRM_TEXT_OBJECT)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        self.label.setFont(theme.sans_font(theme.AUX_PX))
        row.addWidget(self.label, 1)
        self.jump_button = QPushButton("前往", self)
        self.jump_button.setObjectName(NEED_CONFIRM_JUMP_OBJECT)
        self.jump_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.jump_button.setAutoDefault(False)
        self.jump_button.setDefault(False)
        self.jump_button.setAccessibleName("前往等你处理的那一条")
        self.jump_button.clicked.connect(lambda _checked=False: self.jump_requested.emit())
        row.addWidget(self.jump_button, 0)
        self.reconnect_button = QPushButton("重新连接", self)
        self.reconnect_button.setObjectName("assistant-need-confirm-reconnect")
        self.reconnect_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reconnect_button.setAutoDefault(False)
        self.reconnect_button.setDefault(False)
        self.reconnect_button.setAccessibleName("重新连接这一轮")
        self.reconnect_button.clicked.connect(
            lambda _checked=False: self.reconnect_requested.emit())
        self.reconnect_button.hide()
        row.addWidget(self.reconnect_button, 0)
        self.hide()

    def show_text(self, text: str, *, reconnect: bool = False) -> None:
        """写一句并显示（空串 = 收起，一个像素都不占）。

        `reconnect=True` 时动作位**只留**「重新连接」：这一档说明这一轮**跟丢了**
        （连接/消费故障），用户能做的不是"前往看看"（那一跳找的是待确认卡，而断网时
        通常一张卡都没有，点下去只会把这条带子自己清掉），而是"接回去看结果"，或者
        自己去核对。所以「前往/核对」在这一档不出现。
        """
        message = str(text or "").strip()
        self.label.setText(message)
        self.reconnect_button.setVisible(bool(message) and bool(reconnect))
        self.jump_button.setVisible(bool(message) and not reconnect)
        self.setVisible(bool(message))


def engine_mode(config) -> str:
    """引擎取值（转发到接线层：读配置的规则只有一处）。"""
    return session_mod.engine_mode(config)


def conclusion_text(summary, *, artifacts: bool) -> str:
    """终态结论行（状态行与任务中心共用这一句，**一处措辞**）。

    产物档不是"测试通过"：它只核对产物落盘与结构。那句话必须跟着结论走，否则用户
    会以为有人替他做过功能检查。
    """
    base = str(summary or "").strip() or "完成"
    if not artifacts:
        return base
    return f"{base} · {ARTIFACT_SCOPE_TEXT}"


def bubble_terminal_verb(view) -> str:
    """终态气泡按停止、未判定、已知原因、失败或正常收口。

    为什么把这条判据单独拎出来：`inconclusive`（没人判过）与 `fail`（判过没通过）在
    四值里都是 `failed`，但**画法不许一样**——走 `fail` 就会在节点上写「失败：这一轮
    没做成」，与同一屏状态行的「无法判定是否做成」直接相反（C3 评审批 B P3）。
    产品四值封闭不变（第五终态 `delivered_unverified` 刻意不落四值），这里只决定
    "用哪一种措辞与归属"。

    第五态 `delivered_unverified`（W30-N07）排在**最前面**判，落点是 ``finish``：
    正文按正常收口摆好，**不写任何结论行**。它既不是 `failed` 那一族（不许画成"没做
    成"），也不是正常完成（`finish()` 不写完成字样，只摆正文、收起步骤）。
    """
    if str(getattr(view, "terminal_state", "") or "") == "cancelled":
        return "stopped"
    if str(getattr(view, "terminal_state", "") or "") == "delivered_unverified":
        # Kimi Code 参考 §3.2 / §3.4：助手正文就是字——没有卡片、没有状态行、没有核验
        # 标签。`delivered_unverified` 是「这一轮没声明 verifySpec」的内核事实，而**没有
        # 工具执行的一轮根本不存在「核验」这件事**；把它写成每句回答的抬头，等于对用户说
        # 「我刚说的话没经过验证」（用户口径原话：「这是用户看的，不是给你我看的状态机」）。
        # 有工具执行时结论由工具行与轮级摘要自己说（§3.4），同样不需要这一行。
        return "finish"
    codes = tuple(str(code or "") for code in (getattr(view, "reason_codes", ()) or ()))
    if any(report_mod.is_inconclusive(code) for code in codes):
        return "inconclusive"
    if (getattr(view, "specific_terminal_summary", False)
            or (codes and codes[0] == reason_mod.REASON_PARENT_BUDGET_EXHAUSTED)):
        return "conclude"
    if view.job_view()["status"] == jobs_mod.STATUS_FAILED:
        return "fail"
    return "finish"


def _qt_host():
    """跳板的 GUI 侧父宿主：**应用对象**，不是面板。

    面板会先于迟到终态消失（关窗之后消费线程才收口），所以不能拿面板当父宿主——那会把
    「终态必须送到 lane」这条既有语义一起删掉（`tests/test_assistant_harness_delivery_notify.py`
    的迟到终态用例）。挂到 `QApplication` 上，`~QObject` 就只发生在 GUI 线程（应用收尾）；
    跳板本身由 lane 在**没有下一帧**时 `deleteLater()` 收回（`_retire_relays`），所以它
    不会陪应用活到进程结束，也不会把 lane/面板钉住。
    """
    return QApplication.instance()


class _Hop(QObject):
    """把消费线程上的投影变化投到 GUI 线程。

    与 `panel._PrepareHop` 同一形态：**只投递、不判断、不持有面板**——载荷是一份不可变的
    投影快照（`harness_projection.Projection`），槽里只读它。

    父宿主是 `QApplication`（见 `_qt_host`）：本对象与 lane、与交给回合的投递闭包互相
    引用，Python 侧收不干净，C++ 生命因此不能交给 GC——而它又必须活过面板销毁（迟到
    终态仍要送到 lane），所以唯一的 GUI 侧宿主是应用对象。
    """

    changed = Signal(object)
    finished = Signal(object)
    #: 连接/消费故障（H0-F06）：**独立**于 `finished` 的一路，因为它是"终态没到"，
    #: 把两者合并就等于用一次故障回调伪造一个 Harness 终态。
    fault = Signal(object)
    rewind_approvals = Signal(object, object)
    consumer_exited = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        #: 审批 / 提问 / 取消这些后台 RPC 的统一落点：worker 只拿它的投递口，
        #: 行回执按令牌回 GUI 线程；跳板销毁时登记表自动摘除。
        self.rpc_port = offthread.ResultPort(self)


class _QuestionHop(QObject):
    """把读线程上的 `question.request` 投到 GUI 线程。

    提问卡是 `QWidget`，只能在 GUI 线程建；而通知是在客户端读线程上被 `_publish` 出来的。
    跳板把来源连接和 `QuestionRequest` 一起投递，槽里核对当前连接后才碰控件。
    """

    asked = Signal(object)


class BudgetTopUpCard(QFrame):
    """页内的一次追加预算入口（D3）：**不是弹窗**。

    预算耗尽的那一轮之后，用户在这一页里能做三件事，这张卡把前两件摆在一行：给这一轮
    再要一次预算（`action_button`，按钮上写清要追加多少），或者不加预算直接新开一轮
    （`keep_button`）。第三件（什么都不做）就是关掉面板——不点，终态一直有效。

    为什么是一张**独立的**卡而不是塞进恢复卡：恢复卡里的「继续」是"新开一轮"，与
    "给这一轮追加"是两笔不同的账（一个重新计费上下文，一个在这一轮上加额度）。把它们
    做成同一个按钮，用户点完不知道自己刚才选的是哪一种。
    """

    def __init__(self, parent=None, *, offer, on_top_up=None, on_keep=None) -> None:
        super().__init__(parent)
        self.setObjectName(top_up_mod.CARD_OBJECT)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.title_label = QLabel(str(getattr(offer, "title", "") or ""), self)
        self.title_label.setObjectName(top_up_mod.CARD_TITLE_OBJECT)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        self.title_label.setFont(theme.sans_font(theme.BODY_PX, QFont.Weight.DemiBold))
        layout.addWidget(self.title_label)

        self.detail_label = QLabel(str(getattr(offer, "detail", "") or ""), self)
        self.detail_label.setObjectName(top_up_mod.CARD_TEXT_OBJECT)
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail_label.setFont(theme.sans_font(theme.AUX_PX))
        layout.addWidget(self.detail_label)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.action_button = QPushButton(str(getattr(offer, "action_text", "") or ""), self)
        self.action_button.setObjectName(top_up_mod.CARD_ACTION_OBJECT)
        self.action_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.action_button.setAutoDefault(False)
        self.action_button.setDefault(False)
        self.action_button.setAccessibleName(self.action_button.text())
        if callable(on_top_up):
            self.action_button.clicked.connect(lambda _checked=False: on_top_up())
        row.addWidget(self.action_button)
        self.keep_button = QPushButton(str(getattr(offer, "keep_text", "") or ""), self)
        self.keep_button.setObjectName(top_up_mod.CARD_KEEP_OBJECT)
        self.keep_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.keep_button.setAutoDefault(False)
        self.keep_button.setDefault(False)
        self.keep_button.setAccessibleName(self.keep_button.text())
        if callable(on_keep):
            self.keep_button.clicked.connect(lambda _checked=False: on_keep())
        row.addWidget(self.keep_button)
        row.addStretch(1)
        layout.addLayout(row)

    def settle(self, note: str = "") -> None:
        """收尾：追加这件事已经有结论 → 不再给第二次点击（卡留着说明发生过什么）。"""
        self.action_button.setEnabled(False)
        self.action_button.setText(note or "这一轮的追加已经用掉了")
        self.keep_button.setEnabled(False)


class ApprovalCard(DecisionCard):
    """对象与范围常显。原文和差异按需展开，答复后原位保留服务端回执。"""

    answered = Signal(str, str)   # (request_id, "allow"|"deny")

    def __init__(self, parent=None) -> None:
        super().__init__(parent, kicker="需要授权", question="", glyph_state=None)
        self.setObjectName(APPROVAL_OBJECT)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        # 第一行：盾徽（图形格）+ "需要授权"（骨架的 kicker）。字级、字色与内距**只在 QSS
        # 里**（`#assistant-approval-shield-label`）：这里再写一份内联样式就等于同一件事
        # 有两个真值，改 QSS 的人看到的和屏上的永远不一样。
        self.shield_icon = QLabel(self)
        self.shield_icon.setFixedHeight(theme.TAG_HEIGHT)
        self.shield_icon.setPixmap(tinted_icon(self, "shield", theme.PRIMARY, theme.BADGE_ICON).pixmap(QSize(theme.BADGE_ICON, theme.BADGE_ICON)))
        self.shield_icon.setObjectName("assistant-approval-shield-icon")
        self.replace_glyph(self.shield_icon)
        self.shield_label = self.kicker_label
        self.shield_label.setObjectName("assistant-approval-shield-label")
        self.shield_label.style().unpolish(self.shield_label)
        self.shield_label.style().polish(self.shield_label)

        # 第二行：完整问句（骨架给的 16/500）。objectName 仍用 `#assistant-approval-question`
        # ——它自己的那条规则现在只剩字级/字色，内距收成 0：左右 16 由卡的内距给一次，
        # 问句、说明、摘要因此落在同一条左缘上。
        self.question_label.setObjectName("assistant-approval-question")
        self.question_label.setWordWrap(True)

        self._diff_display = self._reader("assistant-approval-diff", "操作摘要")
        self._preview = self._reader("assistant-approval-preview", "操作对象和预览")
        self.body.setSpacing(4)
        self.add_body(self._preview)
        self.add_body(self._diff_display)

        info_row = QHBoxLayout()
        info_row.setContentsMargins(0, 0, 0, 0)
        info_row.setSpacing(8)
        self.info_label = QLabel(self)
        self.info_label.setObjectName("assistant-approval-info")
        self.info_label.setTextFormat(Qt.TextFormat.PlainText)
        self.info_label.setWordWrap(True)
        self.info_label.setToolTip(APPROVAL_ALLOW_SCOPE)
        info_row.addWidget(self.info_label, 1)
        self.view_original = action_button("查看原文", parent=self)
        self.view_original.setObjectName("assistant-approval-original")
        self.view_original.clicked.connect(self._toggle_original)
        info_row.addWidget(self.view_original)
        self.view_changes = action_button("查看改动", parent=self)
        self.view_changes.setObjectName("assistant-approval-view-changes")
        self.view_changes.clicked.connect(self._show_changes)
        info_row.addWidget(self.view_changes)
        self.add_body_layout(info_row)
        self._child_scope = QLabel(APPROVAL_SCOPE_FACT, self)
        self._child_scope.setWordWrap(True)
        self._child_scope.hide()
        self.add_body(self._child_scope)
        self.original_display = self._reader("assistant-approval-original-text", "请求原文")
        self.add_body(self.original_display)

        # 最后：动作区（骨架的 `actions`）。两颗都走 `decision_dock.action_button`
        # （28px、8px 圆角、令牌取色、`[primary]`/`[danger]` 两种语义）：改前这里是定宽
        # 84×28 / 72×28 + 各自一份内联样式表，于是同一张纸上的按钮和另外三张决策卡不是
        # 一套几何（ops5.5 复核 ⑧）。
        self.allow_button = action_button(APPROVAL_ALLOW_TEXT, primary=True, parent=self)
        self.allow_button.setObjectName("assistant-approval-allow")
        # 设置 toolTip 为真实授权范围
        self.allow_button.setToolTip(APPROVAL_ALLOW_SCOPE)
        self.allow_button.clicked.connect(lambda: self._clicked("allow"))
        # 「不允许」是这张卡的**安全侧**，长相与写确认条的「不允许」「先不回答」同一枚
        # secondary：拒绝不是破坏性动作，红色描边会把"安全的那一边"画成危险的那一边
        # （同一屏上三张卡的两个"不"必须同一种长相，ops5.5 复核 ⑩）。
        self.deny_button = action_button(APPROVAL_DENY_TEXT, parent=self)
        self.deny_button.setObjectName("assistant-approval-deny")
        # 设置拒绝后果 tooltips
        self.deny_button.setToolTip(APPROVAL_DENY_SCOPE)
        self._deny_confirm = background_mod.InlineConfirm(self.deny_button, lambda: self._clicked("deny"))
        # 两颗按钮成一组靠右：骨架的弹性空白在动作区最前，所以先「不允许」（次要）再
        # 「允许并记住 30 分钟」（主要）。分散到卡片两端会让"哪颗是主操作"要靠颜色猜。
        self.add_action(self.deny_button)
        self.add_action(self.allow_button)

        self.setTabOrder(self.deny_button, self.allow_button)
        self.allow_button.setAccessibleDescription(APPROVAL_ALLOW_SCOPE)
        self.deny_button.setAccessibleDescription(APPROVAL_DENY_SCOPE)
        self._request_id = ""
        self._request_summary = ""
        self._resolved = ""
        self._pending = False
        self._request_raw = {}
        self._patch = ""
        self._original = ""

    def _reader(self, name: str, label: str) -> SourceTextEdit:
        display = SourceTextEdit(self)
        display.setObjectName(name)
        display.setAccessibleName(label)
        display.setReadOnly(True)
        display.setTabChangesFocus(True)
        display.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        display.document().setDocumentMargin(0)
        display.setMinimumWidth(0)
        display.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        display.setStyleSheet(_APPROVAL_SUMMARY_STYLE)
        display.hide()
        return display

    @staticmethod
    def _classify_action(summary: str, raw: dict | None = None) -> str:
        """按工具名与摘要关键词识别真实动作：read / write / exec / ""。"""
        data = dict(raw or {})
        tool = str(data.get("toolName") or "").strip().lower()
        text = str(summary or "").strip()
        head, sep, rest = text.partition(": ")
        if not tool and sep and head:
            tool = head.strip().lower()
        body = rest if sep else text
        prefix, on_sep, _ = body.partition(" on ")
        if not tool and on_sep and prefix.strip():
            tool = prefix.strip().lower()

        if tool in ("fs.read", "doc.read", "fs.list", "fs.glob", "fs.search", "read_file"):
            return "read"
        if tool in ("fs.write", "fs.edit", "doc.replace", "task.merge", "write_file", "edit_file"):
            return "write"
        if tool.startswith("exec") or tool in ("run_command",):
            return "exec"

        lowered = text.lower()
        if any(token in lowered for token in ("exec.run", "exec.start", "exec.stop", "execute")) \
                or lowered.startswith("exec") or text.startswith("执行") or text.startswith("运行"):
            return "exec"
        if any(token in lowered for token in ("fs.read", "doc.read", "read_file")) \
                or lowered.startswith("read") or text.startswith("读取") or text.startswith("查看"):
            return "read"
        if any(token in lowered for token in ("fs.write", "fs.edit", "doc.replace", "write_file", "edit_file")) \
                or lowered.startswith("write") or text.startswith("写入") or text.startswith("写文件"):
            return "write"
        return ""

    @staticmethod
    def _target(raw: dict) -> str:
        target = str(raw.get("normalizedTarget") or "")
        return target if target.strip() and target != "<unknown target>" else ""

    def _format_question(self, summary: str, raw: dict | None = None) -> str:
        """将摘要转换为授权问句，严格保留真实动作（读/写/执行）。

        `raw` 的取值规则：给了就用给的；**摘要非空而没给 raw 时不继承**
        `self._request_raw`——那是上一条审批的载荷（`toolName` / `normalizedTarget`），
        拿它判这一句会把动作说反（先展示过 `fs.write`，再算 `"读取 项目笔记.md"`
        就成了「写入」）。动作只能由这一句摘要自己说。摘要为空时才回退到那一条，
        那时屏上没有别的可读来源。
        """
        import re

        text = str(summary or "").strip()
        if raw is not None:
            data = dict(raw)
        elif text:
            data = {}
        else:
            data = dict(self._request_raw or {})
        action = self._classify_action(summary, data)
        verb = {"read": "读取", "write": "写入", "exec": "执行"}.get(action, "")
        target = self._target(data)
        tool = str(data.get("toolName") or "")
        if target:
            if action in ("read", "write"):
                name = target.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
                if name and len(name) <= APPROVAL_QUESTION_LIMIT:
                    # 问句只说人话：内部工具名（`fs.write` 等）不进用户可见文本，
                    # 它仍是应答身份与预览区的事实（2026-12-20 去内部协议词）。
                    return f"允许肥鱼{verb}「{name}」吗？"
            if action == "exec":
                return "允许肥鱼执行以下命令吗？"
            return f"允许肥鱼使用 {tool} 吗？" if tool else "允许以下操作吗？"
        if not text or len(text) > APPROVAL_QUESTION_LIMIT or " on " in text or "\n" in text:
            return "允许肥鱼执行以下命令吗？" if action == "exec" else "允许以下操作吗？"

        # 中文简短摘要对 .md 文件做书名号包裹，但动词必须按实际动作，绝不把所有 .md 都说成写入
        md_match = re.match(r"^(写入|读取|执行)\s+[\'\"]?([^\s\'\"]+\.md)[\'\"]?$", text)
        if md_match:
            matched_verb, filename = md_match.group(1), md_match.group(2)
            return f"允许肥鱼{verb or matched_verb}「{filename}」吗？"

        return f"允许肥鱼{text}吗？"

    @staticmethod
    def _unified_diff(raw: dict) -> str:
        import re

        for key in ("diff", "patch"):
            text = str(raw.get(key) or "")
            if re.search(r"^@@ -[0-9]+(?:,[0-9]+)? \+[0-9]+(?:,[0-9]+)? @@", text, re.MULTILINE):
                return text
        return ""

    def _preview_text(self) -> str:
        raw = self._request_raw
        target = self._target(raw)
        tool = str(raw.get("toolName") or "")
        sources = dict.fromkeys(str(value) for value in (
            self._request_summary, raw.get("summary"), raw.get("changeSummary"),
            raw.get("preview"), raw.get("diff"), raw.get("patch")) if value and value != self._patch)
        self._original = "\n\n".join(sources)
        # 仅折叠与两个结构字段逐字相等的标准回显。不同目录、空白与附加参数都保留。
        if target and tool:
            for echo in (target, f"{tool} on {target}", f"{tool}: {tool} on {target}"):
                sources.pop(echo, None)
        parts = [target] if target else []
        parts.extend(sources)
        if not parts and tool:
            parts.append(tool)
        preview = "\n".join(parts)
        if not self._patch:
            return f"{APPROVAL_SUMMARY_LEAD} · {preview}" if preview else APPROVAL_SUMMARY_LEAD
        return preview

    @staticmethod
    def _fit_reader(display, *, diff=False, expanded=False):
        floor = APPROVAL_DIFF_MIN_HEIGHT if diff else APPROVAL_SUMMARY_MIN_HEIGHT
        cap = APPROVAL_DIFF_MAX_HEIGHT if expanded else APPROVAL_SUMMARY_MAX_HEIGHT
        chrome = display.height() - display.viewport().height()
        height = int(display.document().size().height()) + chrome
        display.setFixedHeight(max(floor, min(cap, height)))

    def _reveal_reader(self, display) -> None:
        dock = getattr(self.window(), "decision_dock", None)
        if dock is not None:
            dock.reveal_after_layout(display)

    def _toggle_original(self):
        opened = self.original_display.isHidden()
        if opened:
            self.original_display.set_source(self._original)
        self.original_display.setVisible(opened)
        self.view_original.setText("收起原文" if opened else "查看原文")
        if opened:
            self._fit_reader(self.original_display, expanded=True)
            self._reveal_reader(self.original_display)

    def _show_changes(self):
        opened = self._diff_display.isHidden()
        if opened:
            self._diff_display.set_source(self._patch)
        self._diff_display.setVisible(opened)
        self.view_changes.setText("收起改动" if opened else "查看改动")
        if opened:
            self._fit_reader(self._diff_display, diff=True, expanded=True)
            self._reveal_reader(self._diff_display)

    def _clicked(self, decision: str) -> None:
        if self._resolved or self._pending or not self._request_id:
            return
        self.answered.emit(self._request_id, decision)

    def is_pending(self) -> bool:
        return bool(self._pending)

    def show_pending(self, decision: str = "") -> bool:
        """答复已交给后台 RPC：锁住按钮并挂一句 pending 回执，等结果落卡。"""
        if self._resolved or self._pending or not self._request_id:
            return False
        self._pending = True
        what = "允许" if str(decision or "") == "allow" else "拒绝"
        self.allow_button.setEnabled(False)
        self.deny_button.setEnabled(False)
        self.set_hint(f"正在提交「{what}」的答复…")
        self.updateGeometry()
        self.live_changed.emit()
        return True

    def note_origin(self, text: str) -> None:
        """写一句"这条审批是谁问的"（空串 = 没有这一行，父回合自己的审批不写）。"""
        self.info_label.setText(text or APPROVAL_SCOPE_FACT)
        self._child_scope.setVisible(bool(text))

    # ---- 读 -------------------------------------------------------------
    def request_id(self) -> str:
        return self._request_id

    def is_resolved(self) -> bool:
        return bool(self._resolved)

    def show_request(self, request) -> None:
        """把一条审批画上去（`ApprovalRequest`：`summary` / `options` / `request_id`）。"""
        request_id = str(getattr(request, "request_id", "") or "")
        raw = dict(getattr(request, "raw", None) or {})
        summary = str(getattr(request, "summary", "") or "")
        options = tuple(getattr(request, "options", ()) or ("allow", "deny"))
        self.allow_button.setVisible("allow" in options)
        self.deny_button.setVisible("deny" in options)
        if request_id == self._request_id and raw == self._request_raw and summary == self._request_summary:
            return
        if request_id != self._request_id:
            self._deny_confirm.reset()
            self.note_origin("")
        self._request_id = request_id
        self._request_raw = raw
        self._request_summary = summary
        self.set_question(self._format_question(summary, raw))
        self._patch = self._unified_diff(raw)
        preview = self._preview_text()
        self.view_original.setVisible(bool(self._original))
        self.view_original.setText("查看原文")
        self.original_display.hide()
        self.view_changes.setVisible(bool(self._patch))
        self.view_changes.setText("查看改动")
        self._preview.hide()
        self._diff_display.hide()
        self._diff_display.setAccessibleName("完整差异" if self._patch else "操作摘要")
        self._diff_display.setStyleSheet(_APPROVAL_DIFF_STYLE if self._patch else _APPROVAL_SUMMARY_STYLE)
        if preview:
            reader = self._preview if self._patch else self._diff_display
            reader.set_source(preview)
            reader.show()
            self._fit_reader(reader)

    def sizeHint(self):
        # 决策坞按 sizeHint 分配高度，换行标签应按卡片实际宽度计行。
        size = super().sizeHint()
        if self.isVisible() and self.layout().hasHeightForWidth():
            size.setWidth(self.width())
            size.setHeight(self.layout().totalHeightForWidth(self.width()))
        return size

    def keyPressEvent(self, event):
        """键盘事件：Esc 不允许。"""
        from PySide6.QtCore import Qt
        if event.key() == Qt.Key_Escape:
            self._clicked("deny")
        else:
            super().keyPressEvent(event)

    def resolve(self, note: str = "") -> None:
        """收尾：按钮禁用隐藏 + 把回执落成一条**只读事实行**（重复调用不炸）。

        这一行不是装饰：点完「允许」之后卡片留在原处当证据，用户回头要能读到刚才那一下
        换来了什么（"已允许：本次会话内 30 分钟…" / "连接断了，这次答复还没确认受理"）。
        改前这里只记 `_resolved` 一个字段就没了下文，而调用方紧接着把卡片 `deleteLater()`，
        于是审批成功等于零回执——同一张屏上四个字都没留下。
        """
        if self._resolved:
            return
        self._pending = False
        self._resolved = note or "已答复"
        # 禁用并隐藏所有操作按钮（这一问已经有答案了，再点一次只会变成第二次答复）
        for button in (self.allow_button, self.deny_button):
            button.setEnabled(False)
            button.hide()
        for widget in (self.view_original, self.view_changes, self.original_display,
                       self._preview, self._diff_display, self._child_scope):
            widget.hide()
        if self.info_label.text() == APPROVAL_SCOPE_FACT:
            self.info_label.hide()
        self.set_hint(self._resolved)
        self.updateGeometry()
        self.live_changed.emit()


class LaneUnavailable(RuntimeError):
    """引擎开着（不是显式关闭），但这一轮**拿不到** Harness 接线。

    只在构造 `HarnessLane` 抛异常时由 :func:`_construct_lane` 抛出。发送路径必须把它
    当成"这一轮不许派发"，而不是"该换旧引擎":同一句话交给另一个引擎，用户以为在
    Harness 上跑，实际写的是另一份会话、另一套工具授权。
    """


def _construct_lane(panel):
    """**唯一**一处构造接线的地方：建不出来就抛 :class:`LaneUnavailable`。

    两个调用方对"建不出来"的处置不同（`lane_for` 吞掉、`send_lane` 报给界面），
    但"怎么建、建失败算什么"只有这一份。
    """
    try:
        lane = HarnessLane(panel)
    except Exception as exc:  # noqa: BLE001 - 任何构造异常都是"这一轮不可用"
        log.warning("Harness 协作对象建不起来（不派发，也不退回旧引擎）", exc_info=True)
        raise LaneUnavailable(LANE_UNAVAILABLE_TEXT) from exc
    panel._harness_lane = lane
    return lane


def lane_for(panel):
    """面板的 Harness 协作对象（懒建；引擎关着 / 建不出来时 ``None``）。

    缓存挂在面板自己的 `_harness_lane` 槽上（面板释放时一起消失），这样面板只需要
    一个字段和四行钩子，不必把这条引擎的接线再写进骨架。

    **"没有 lane"在这里有两种意思**，所以这个函数只回答"有没有"，不回答"为什么"：
    引擎明确关着、面板已收口、构造失败都返回 ``None``。**发送**不能拿它当判据
    （那正是"构造失败 → 落旧引擎"那条断链），发送走 :func:`send_lane`。

    关过窗的面板不再建新的：`close_lane` 会在面板上留下一格墓碑，而迟到的终态/
    刷新侧栏仍会走到这里（`panel.refresh_sessions` 就是入口之一）——给它们建一份新
    接线，等于把 `pet-harness` 重新拉起来（见 `close_lane`）。
    """
    lane = getattr(panel, "_harness_lane", None)
    if lane is not None:
        return lane
    if getattr(panel, "_harness_lane_closed", False):
        return None
    if session_mod.engine_mode(panel.config) == session_mod.ENGINE_OFF:
        return None
    try:
        return _construct_lane(panel)
    except LaneUnavailable:
        return None


def send_lane(panel) -> tuple[object | None, str]:
    """**发送**路径的判据：``(lane, 拒绝理由)``。三种结果必须分得开。

    * ``(lane, "")`` —— 这一轮走 Harness；
    * ``(None, "")`` —— 引擎**明确关着**（`ENGINE_OFF`：设置里选的旧引擎、或测试/排障
      用的覆盖）。这是唯一允许落回旧引擎的情形；
    * ``(None, 理由)`` —— 引擎开着却拿不到接线（构造异常 / 面板已收口）：这一轮**不许
      派发**。

    为什么不能用 `lane_for(...) is None` 当判据：那等于把"引擎开着但接不上"读成"用户
    选了旧引擎"，同一句话会被另一个引擎执行——会话、工具授权、审计全换了一套，而界面上
    看不出换了。
    """
    if session_mod.engine_mode(panel.config) == session_mod.ENGINE_OFF:
        return None, ""
    lane = getattr(panel, "_harness_lane", None)
    if lane is not None:
        return lane, ""
    if getattr(panel, "_harness_lane_closed", False):
        return None, LANE_CLOSED_TEXT
    try:
        return _construct_lane(panel), ""
    except LaneUnavailable as exc:
        return None, str(exc)


def discard_session_aliases(panel, session_id, lane, *, conversation=False):
    online_id = session_mod.session_token(session_id) if lane is not None else session_id
    primary = panel._discard_session_attachments(online_id, conversation=conversation)
    if online_id == session_id:
        return primary
    legacy = panel._discard_session_attachments(session_id, conversation=conversation)
    if primary is None or legacy is None:
        return primary or legacy
    from .attachment_store import DiscardResult

    report = DiscardResult(primary.ok and legacy.ok, primary.removed_dirs + legacy.removed_dirs,
                           primary.freed_bytes + legacy.freed_bytes,
                           primary.ledger_removed or legacy.ledger_removed,
                           primary.snapshots_removed or legacy.snapshots_removed,
                           primary.problems + legacy.problems)
    panel._last_attachment_discard = report
    return report


class _AttachmentDiscardHop(QObject):
    """一次后台附件清理的**落地口**：worker 只拿投递口（记号），不拿本对象。

    worker 帧里若握着本对象的信号，"面板先销毁、worker 后收口"时本对象的最后一次释放
    就落在非 GUI 线程上（`pet/qt_delivery.py` 记的那族）。投递口的强引用在
    `offthread._REACH` 登记表里（`destroyed` 时摘掉，仍在 GUI 线程）。
    """

    def __init__(self, panel):
        super().__init__(panel)
        self._hop = offthread.ResultPort(self)
        self._hop.posted.connect(self.deliver)

    def port(self):
        """worker 线程只拿这个函数（不持有本对象）。"""
        return self._hop.port()

    def deliver(self, payload):
        panel = self.parent()
        if panel is None:
            return
        report, problems = payload
        panel._last_attachment_discard = report
        for problem in problems:
            panel._show_attachment_problem(problem)
        if report is not None and report.ok:
            panel._flash_attachment_notice("附件清理完成。")
        self.deleteLater()


def discard_attachment_work(panel, worker, session_id):
    from . import attachment_store

    config = panel.config
    attachment_store.invalidate_session(config, session_id)
    if prepare_worker_active(panel):
        from threading import Thread

        hop = _AttachmentDiscardHop(panel)
        post = hop.port()

        def clean():
            problems = []
            report = worker(config, session_id, on_problem=problems.append)
            if report is None and not problems:
                problems.append("附件清理未能完成，可能仍留有副本。")
            offthread.deliver(post, (report, problems), what="附件清理结局")

        Thread(target=clean, name="assistant-attachment-discard", daemon=True).start()
        return None
    problems = []
    prepared = panel._run_on_worker(lambda: (worker(
        config, session_id, on_problem=problems.append),))
    if not isinstance(prepared.payload, tuple):
        return None
    for problem in problems:
        panel._show_attachment_problem(problem)
    return prepared.payload[0]


def prepare_worker_active(panel):
    finished = getattr(panel, "_prepare_worker_finished", None)
    return finished is not None and not finished.is_set()


def write_attachment_ledger(panel, ledger, ledger_session, turn_id, text, display_text, paths, staged,
                            prior_refs=()):
    def record():
        return ledger.record(turn_id=turn_id, text=text, display_text=display_text,
                             paths=paths, staged=staged, prior_refs=prior_refs)

    if ledger_session is None:
        return record()
    outcome = panel._run_on_worker(record)
    if getattr(outcome.payload, "code", "") == "ledger_invalidated" or not ledger.is_current():
        if staged is not None:
            from threading import Thread

            Thread(target=lambda: stage_mod.discard(staged.root, (turn_id,)),
                   name="assistant-attachment-discard", daemon=True).start()
        return None
    if isinstance(outcome.payload, Exception):
        raise outcome.payload
    return outcome.payload


def attachment_ledger_keys(panel) -> tuple:
    """**没有 lane 时**的两个附件账本键：Harness 的散列写法在前，产品会话 id 在后。

    这条推导只回答"同一个产品会话 id 会落到哪本账上"，它算出的 `session:<token>`
    是**兼容键**：Harness 真正写账用的键是 `HarnessLane.attachment_ledger_session()`
    （store 里那条会话的 id），冷开之后它与这里的散列可以不同，所以有 lane 的时候
    首选键由 lane 自己给（见 `HarnessLane.attachment_ledgers`）。进程内（旧）引擎
    记在产品会话 id 名下，换引擎之后「重试」仍要读得到对方那本，否则附件会被静默丢掉。
    """
    product = str(panel._current_session_id() or "").strip()
    if not product:
        return ()
    harness = session_mod.session_token(product)
    if session_mod.engine_mode(panel.config) == session_mod.ENGINE_OFF:
        return tuple(dict.fromkeys((product, harness)))
    return tuple(dict.fromkeys((harness, product)))


def close_lane(panel) -> None:
    """面板释放：把在途回合与客户端一起收口（幂等），并摘掉这个把手。

    **关窗之后就不再连**：关窗取消的终态是在 `close_lane` **之后**才到的，它走既有的
    `on_terminal` → `refresh_background_services` / `panel.refresh_sessions` 时会把
    `HarnessAssistant` 懒建回来，于是 stdio 形态下"关窗即停"漏了一个生命周期
    （实测：关窗后所有 harness 进程都已退出，再跑一次事件循环就多出一个
    `pet-harness`、`shared_supervisor_count()` 从 0 变 1）。所以这里在**面板**上留一格
    墓碑，`lane_for` 与 `HarnessLane.assistant` 都以它早退——终态本身照旧记账，
    只是不重连。

    判据是"**这一次是用户关的窗**"，不是"任何一次断开都永不再连"：墓碑挂在面板对象
    上，而重开助手是一个**新**面板（`entry.open_panel` 在 `finished` 之后新建），
    它没有这一格，照常连。
    """
    try:
        panel._harness_lane_closed = True
    except Exception:  # noqa: BLE001 - C++ 对象已经销毁时属性写入会抛，收口不许炸
        pass
    lane = getattr(panel, "_harness_lane", None)
    if lane is not None:
        lane.close()
        try:
            panel._harness_lane = None
        except Exception:  # noqa: BLE001 - C++ 对象已经销毁时属性写入会抛，收口不许炸
            pass


def image_transport_notice(count: int, declared, *, submitted=None,
                           refused: int = 0, over_budget: bool = False,
                           degraded: str = "", engine_note: str = "") -> str:
    """图片到底发没发的那句话 —— **措辞的唯一出处在 `harness_context`**（D4.5-C1）。

    面板与 headless 都要说同一句，而 headless 必须 Qt-free，所以定义搬到了不认 Qt 的
    那一层，这里只是把它转出来（`harness_lane.image_transport_notice` 仍是既有调用方
    认的那个名字，既有测试一个字都不用改）。一条纪律没变：这句话只有一个定义处。

    `declared` 现在是三态（``True`` / ``False`` / ``None``，见
    `harness_session.image_input_declared`）：H0-F04 之前面板把
    `{"imageInput": false}` 也读成支持，于是"明确不支持"被说成"已发送"。
    """
    return context_mod.image_transport_notice(
        count, declared, submitted=submitted, refused=refused, over_budget=over_budget,
        degraded=degraded, engine_note=engine_note)


def image_declaration(panel):
    """这一轮交给 Harness 的图片能力声明 → ``True`` / ``False`` / ``None``。

    唯一来源是 `harness_session.image_input_declared`（用户对这条模型的视觉路由/模型
    事实）；这里只做"读不出设置就按未声明说"的那一层，不猜能力。三种结果对图片的
    意思是：``True`` 真的作为图片送出；``False`` 明确不发；``None`` 未声明，Harness 的
    缺省同样**不发**（`capability_args` 的说明）。所以只有 ``True`` 是原生视觉，
    另外两种都要走本机 OCR 降级（见 `HarnessLane._prepare_image_degradation`）。
    """
    try:
        from .harness_session import image_input_declared

        settings = panel.config.chat_settings()
        provider = getattr(settings, "active_config", None)
        return image_input_declared(provider, config=panel.config)
    except Exception:  # noqa: BLE001 - 读不出设置 = 不替用户下结论
        return None


def tool_output_preview(row, *, reader=None, page_bytes: int = 8192,
                        pages: int = 2) -> str:
    """工具行的完整输出**分页**读一段（H0-B19）。

    分页实现只有一份（`harness_projection.read_output_pages`）；这里只负责"第一次
    从 0 开始读"这一件事。没有 `output_ref` 的行返回空串——**没有引用就没有读口**。
    """
    text, _next = projection_mod.read_output_pages(
        row, reader, offset=0, page_bytes=page_bytes, pages=pages)
    return text


def _cancel_refusal_text(error) -> str:
    """把一次 `task.cancel` 的失败翻成一句人话（**不含**协议的原文噪音）。

    四种要分开说：不是这个回合的 child（`-32042 not_attached` — 所有权）、参数不完整、
    断链/超时（"不知道停没停"）、以及服务端内部错。把它们说成同一句"取消失败"就是把
    用户的下一个问题也一起吞掉。
    """
    code = getattr(error, "code", None)
    name = str(getattr(error, "name", "") or "")
    message = str(getattr(error, "message", "") or error)
    if code == -32042 or name == "not_attached":
        return "没有取消：这个子任务不属于当前回合（服务端按回合核对了所有权）"
    if code == -32602:
        return f"没有取消：请求不完整（{message}）"
    if name in ("timeout", "transport_closed") or "did not answer" in message:
        return "取消没有回音：不知道这个子任务停没停（连接超时/断开）"
    return f"没有取消：{message}"


class _ChildWorkerPlan:
    """子任务视图递给工作线程的三个口之一：**计划器**，不是被 worker 调用的对象。

    面板在 GUI 线程调 `plan(task_id)`，拿到的是 `functools.partial(模块级函数, 客户端,
    身份, 原父回合, task id)`——一份**纯数据**。本对象（持有接线层 → 面板）一步也不进工作
    线程；它自己也**不是 callable**，所以哪一处漏了 `plan`，只会在视图侧得到"没有通道"，
    而不是在工作线程的帧里跑到接线层（`pet/qt_delivery.py` 记的那族堆腐蚀）。
    """

    __slots__ = ("_build",)

    def __init__(self, build) -> None:
        self._build = build

    def plan(self, task_id: str):
        return self._build(str(task_id or ""))


class _ChildLiveState:
    """一次子任务实时订阅的纯 Python 状态（attach worker 与 teardown 共用，不持有 Qt 对象）。

    收起早于 attach 完成时先 `retire()`：worker 拿到 subscription 后 `publish()` 返回
    False，当场在工作线程退订并 detach，不让订阅悬挂；attach 完成后收起则由 `retire()`
    交出订阅标识，由 detach worker 在后台释放。
    """

    __slots__ = ("_lock", "_retired", "_unsubscribe", "_subscription")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._retired = False
        self._unsubscribe = None
        self._subscription = ""

    def active(self) -> bool:
        with self._lock:
            return not self._retired

    def publish(self, unsubscribe, subscription: str) -> bool:
        with self._lock:
            if self._retired:
                return False
            self._unsubscribe = unsubscribe
            self._subscription = str(subscription or "")
            return True

    def retire(self):
        with self._lock:
            if self._retired:
                return None
            self._retired = True
            unsubscribe, self._unsubscribe = self._unsubscribe, None
            subscription, self._subscription = self._subscription, ""
            return unsubscribe, subscription


def _child_live_detach_offthread(client, subscription: str) -> None:
    """工作线程：退订一个 child 实时订阅（纯数据；失败只记一句）。"""
    if not str(subscription or ""):
        return
    try:
        client.detach(subscription, reason="idle")
    except Exception:  # noqa: BLE001 - 连接已经没了：退订本来就无从谈起
        log.info("子任务实时订阅退订失败（已忽略）", exc_info=True)


def _child_live_matches(item, child_identity) -> bool:
    """这条连接帧是否属于本 child 的 (profile, backend, session, branch) 身份。"""
    identity = getattr(item, "identity", None)
    if identity is None:
        return False
    return all(
        str(getattr(identity, field, "") or "") == str(getattr(child_identity, field, "") or "")
        for field in ("profile_id", "backend_id", "session_id", "branch_id"))


def _child_live_attach_offthread(client, child_identity, on_text, state) -> None:
    """工作线程：attach + subscribe 一条 child 的实时流；不持有接线层与任何控件。"""
    def on_event(item) -> None:
        if not state.active() or not _child_live_matches(item, child_identity):
            return
        try:
            text = live_line(item)
        except Exception:  # noqa: BLE001 - 一条读不懂的事件不打断订阅
            return
        if not text or not state.active():
            return
        try:
            on_text(text)
        except Exception:  # noqa: BLE001 - 行已经不在/投递口没了：丢掉这一行
            pass

    try:
        attached = client.attach(child_identity, want_display=True)
        unsubscribe = client.subscribe(on_event)
    except Exception as error:  # noqa: BLE001 - 订不上只是没有实时进度，不能把这一行打死
        log.info("订阅子任务实时进度失败（%s）", error, exc_info=True)
        return
    subscription = str(getattr(attached, "subscription_id", "") or "")
    if state.publish(unsubscribe, subscription):
        return
    try:
        unsubscribe()
    except Exception:  # noqa: BLE001 - 退订失败不许冒到界面
        pass
    _child_live_detach_offthread(client, subscription)


def _child_read_offthread(client, identity, turn_id: str, task_id: str):
    """工作线程：读一条 child（模块级函数 + 纯数据；不持有接线层与面板）。"""
    if identity is None or not turn_id:
        raise RuntimeError("这一条子任务没有可核对的原父回合")
    if client is None:
        # 关过窗（或引擎不可用）：没有连接就没有只读口，如实说清楚而不是炸在 None 上。
        raise RuntimeError("这一条子任务现在读不到：已断开执行引擎")
    return client.read_child(identity, task_id, turn_id=turn_id)


def _task_rows_offthread(epoch: int, clock: int, readings):
    """工作线程：按 `(回合, 身份)` 逐个问 `task.list`，只回**纯数据**。

    `readings` 是 `((turnId, identity, client), …)`：回合与身份都在 GUI 线程定格（原父回合
    不随新回合变），worker 不持有接线层、面板或任何 QObject。每个回合各自捕获失败——一个
    回合读不到（连接断了 / 权限变了）不许把同一批里别的回合的行一起判成"没有 child"。

    结局是 `(epoch, clock, ((turnId, identity, 行|None, 失败原文), …))`：`epoch` 判"这一次
    早就作废了"（切会话 / 换引擎 / 关窗），`clock` 判"读它之后某条 child 又来过新帧事实"，
    `identity` 让"只从列表里认识的 child"也能记下自己出生那一回合的身份。
    """
    results = []
    for turn_id, identity, client in readings:
        try:
            listing = client.list_tasks(identity, turn_id=turn_id)
        except Exception as error:  # noqa: BLE001 - 读不到要说，不许当成"没有子任务"
            results.append((turn_id, identity, None, f"{type(error).__name__}: {error}"))
            continue
        results.append((turn_id, identity, tuple(getattr(listing, "children", ()) or ()), ""))
    return (int(epoch), int(clock), tuple(results))


def _child_cancel_offthread(client, identity, turn_id: str, task_id: str):
    """工作线程：只停这一条 child（`task.cancel` 的唯一实现，同步调用口也走它）。"""
    if not str(task_id or "").strip():
        return task_tree_mod.CancelOutcome(
            task_id="", accepted=False, reason="",
            note="这一行没有 task id（是派出被拒的记录），没有可停的 child")
    if identity is None or not str(turn_id or "").strip():
        return task_tree_mod.CancelOutcome(
            task_id=task_id, accepted=False, reason="",
            note="这一轮已经结束，没有可停止的子任务")
    if client is None:
        return task_tree_mod.CancelOutcome(
            task_id=task_id, accepted=False, reason="",
            note="没有取消：已经断开执行引擎")
    try:
        result = client.cancel_child(
            identity, task_id, turn_id=turn_id, reason="user_stop_child")
    except Exception as error:  # noqa: BLE001 - 拒绝原因必须上屏
        log.info("子任务单停被拒（%s）", error, exc_info=True)
        return task_tree_mod.CancelOutcome(
            task_id=task_id, accepted=False, reason="", note=_cancel_refusal_text(error))
    return task_tree_mod.CancelOutcome(
        task_id=result.task_id or task_id,
        accepted=result.accepted,
        reason=result.reason,
        phase=result.phase,
        phase_before=result.phase_before,
        settled=result.settled,
        drained=result.drained,
        quiescent=result.quiescent,
        note=result.note,
    )


def _child_resume_offthread(client, identity, parent_turn: str, live_turn: str,
                            flight, task_id: str):
    """工作线程：续跑一条 child（判据/单飞/信封翻译都在 `task_resume.run`，这里只给事实）。"""
    return task_resume_mod.run(
        str(task_id or "").strip(), identity=identity,
        parent_turn=str(parent_turn or ""), live_turn=live_turn,
        client=client, flight=flight)


def _background_context(identity) -> tuple[str, str]:
    return (str(getattr(identity, "session_id", "") or ""),
            str(getattr(identity, "branch_id", "") or ""))


def _background_identity_ready(identity) -> bool:
    return identity is not None and all(
        str(getattr(identity, name, "") or "")
        for name in ("profile_id", "backend_id", "session_id", "branch_id"))


class _BackgroundRefreshOutcome:
    """工作线程交回 GUI 的纯数据：代次 + 实际使用的 SessionIdentity + 列表结局。"""

    __slots__ = ("generation", "identity", "result", "error")

    def __init__(self, generation: int, identity, result, error: str) -> None:
        self.generation = int(generation)
        self.identity = identity
        self.result = result
        self.error = str(error or "")


def _background_refresh_offthread(client, assistant, session, known_identity, generation):
    """工作线程：解析身份并读后台列表；身份未知时不在 GUI 线程问引擎。"""
    identity = known_identity if _background_identity_ready(known_identity) else None
    result = None
    error = ""
    try:
        if identity is None:
            identity = assistant.identity(session) if assistant is not None else None
        if not _background_identity_ready(identity):
            identity = None
            error = "无法核对当前会话或分支"
        else:
            result = client.background_list(identity)
    except Exception as failure:  # noqa: BLE001 - 回执必须带回 GUI，不许静默
        error = str(failure) or type(failure).__name__
    return _BackgroundRefreshOutcome(generation, identity, result, error)


def _background_action_offthread(client, assistant, session, ticket, identity,
                                 action: str, task_id: str, expected):
    """身份解析也可能失败，发起票据独立于解析结果。"""
    generation, owner = ticket
    try:
        resolved = identity if identity is not None else assistant.identity(session)
        if not _background_identity_ready(resolved) or resolved != owner:
            return generation, owner, False, None, ""
    except Exception as exc:  # noqa: BLE001 - 当前列表已无法验权
        return generation, owner, False, None, str(exc) or type(exc).__name__
    try:
        request = client.background_retain if action == "retain" else client.background_stop
        control = request(resolved, task_id, expected_revision=expected)
        return generation, owner, True, control, ""
    except Exception as exc:  # noqa: BLE001 - 归属已确认，错误只落到原行
        return generation, owner, True, None, str(exc) or type(exc).__name__


def turn_identity(turn, fallback_session_id: str = "") -> tuple[str, str]:
    """一次提交的 `(线上 sessionId, 回执真实 turnId)`；拿不到就是空串（不猜）。

    两格都必须是**线上**那一份：审计 `memory_injected` 写的是
    `session:<…>`（`session_token` 的结果）与 Harness 自己铸的 `turn:…`
    （`pet-harness/src/lib.rs::start_turn`），而 lane 里的 `turn_id`（`uuid4().hex`）
    只是账本标签——拿它去查永远查不到，还容易被当成"本轮没有注入"。
    """
    identity = getattr(turn, "identity", None)
    session_id = str(getattr(identity, "session_id", "") or "")
    if not session_id and fallback_session_id:
        session_id = session_mod.session_token(fallback_session_id)
    return session_id, str(getattr(turn, "harness_turn_id", "") or "")


def wire_turn_id(turn) -> str:
    """线上回合 id（``turn:…``）；回执未到或不是线上身份时给空串，不拿产品 `turn_id` 顶替。"""
    return turn_identity(turn)[1]


def _terminal_turn_id(view) -> str:
    return (getattr(view, "terminal_turn_id", "") or memory_terminal_key(view)
            or getattr(view, "turn_id", ""))


def memory_terminal_key(view) -> str:
    """这份终态属于**哪一轮**：`terminalPayload.turnId` 优先，认不出返回空串。

    走公开路径：`HarnessProjection.projection` 是 canonical 投影，
    `projection.terminal_payload["turnId"]` 就是 `pet-loop` 写下的那个回合身份。认不出
    （老构建 / 非终态视图 / 替身）返回空串——调用方据此**不动**任何缓存，而不是"大概
    是这一轮"。
    """
    payload = getattr(getattr(view, "projection", None), "terminal_payload", None)
    if isinstance(payload, dict):
        named = str(payload.get("turnId") or "").strip()
        if named:
            return named
    return ""


def has_history_pager(panel) -> bool:
    lane = getattr(panel, "_harness_lane", None)
    pager = lane._history_pager if lane is not None else None
    return pager is not None and not pager.button.isHidden()


PENDING_KIND_SUBMISSION = "submission"
PENDING_KIND_STEERING = "steering"
STEERING_RECEIPT_CATEGORY = "steering_receipt"
STEERING_UNDELIVERED = "undelivered"
_PENDING_HISTORY_STATUS = '历史中尚未核对到原提交，请稍后重新打开会话。'


class PendingStatus(str):
    """命令结果和状态行共用的提示，绑定生成它的提交。"""

    def __new__(cls, text, entries):
        obj = super().__new__(cls, text)
        obj.entries = tuple(entries)
        return obj

    def unresolved(self, panel):
        pending = getattr(panel, '_pending_submissions', {})
        return any(pending.get(key) == record for key, record in self.entries)


class PendingSubmission(str):
    """pending 提交号 + 核对契约（普通提交 / 插话与目标回合）。

    继承 ``str`` 是为了兼容既有面板状态和测试：旧记录就是裸字符串，按普通提交读取；
    旧测试里的 ``pending[identity] == submission_id`` 也保持成立，不需要迁移已有字典。
    """

    def __new__(cls, submission_id, *, kind: str = PENDING_KIND_SUBMISSION,
                target_turn_id: str = ""):
        obj = super().__new__(cls, str(submission_id))
        obj.kind = str(kind or PENDING_KIND_SUBMISSION)
        obj.target_turn_id = str(target_turn_id or "")
        return obj

    @property
    def submission_id(self) -> str:
        return str(self)


def pending_submission_record(value) -> PendingSubmission:
    """兼容读取旧字符串记录与结构记录；不修改/迁移面板现有字典。"""
    if isinstance(value, PendingSubmission):
        return value
    return PendingSubmission(value)


def _is_matching_steering_undelivered(identity, record: PendingSubmission, event) -> bool:
    if record.kind != PENDING_KIND_STEERING:
        return False
    if getattr(event, "category", "") != STEERING_RECEIPT_CATEGORY:
        return False
    event_identity = getattr(event, "identity", None)
    if event_identity is None or event_identity.session() != identity:
        return False
    payload = getattr(event, "payload", None)
    if not isinstance(payload, dict):
        return False
    if payload.get("status") != STEERING_UNDELIVERED:
        return False
    if payload.get("submissionId") != str(record):
        return False
    target = str(payload.get("targetTurnId") or "").strip()
    return bool(target and record.target_turn_id and target == record.target_turn_id)


def _submission_outcome_uncertain(error: BaseException) -> bool:
    """提交异常是否属于"已写出、回执未确认"（普通提交与插话共用同一判据）。

    `HarnessRpcError`（服务端明确拒绝）、`SubmitNotSent`（客户端按是否进入
    `transport.write` 的结构事实给出的写前失败，没有字节写出）与
    `HarnessUnavailable`（本地写前拒绝，例如回合已关闭）都是**明确未受理**，可以重试；
    其余异常（写后 `HarnessTimeout` / `HarnessTransportClosed` 等）可能已经被服务端受理，
    必须按原 `submissionId` 记入 pending 并等 durable `user_intent` 核对，不能鼓动用户
    重发。
    """
    return not isinstance(
        error, (HarnessRpcError, harness_client_mod.SubmitNotSent,
                session_mod.HarnessUnavailable))


@dataclass(frozen=True)
class _UsageTicket:
    """仅 GUI 保管。worker 只拿 client、identity 和线上 turn_id。"""

    client: object
    identity: SessionIdentity
    turn_id: str
    generation: tuple
    bubble: object
    state: str
    kind: str
    tooltip: str
    silent: bool


def _turn_cancel_offthread(client, identity, reason: str, turn_id: str):
    """工作线程：只发一次 `turn.cancel`（纯数据，不碰接线层或控件）。"""
    return client.cancel(identity, reason=reason, turn_id=turn_id)


def _approval_respond_offthread(client, request, decision: str):
    """工作线程：审批第二跳（请求对象在 GUI 线程取自那一条待批请求）。"""
    return client.respond_approval(request, decision)


def _approval_turn_offthread(turn, request_id: str, decision: str):
    """工作线程：回合替身/旧接口的 `approve`（测试替身与兼容路径）。"""
    return turn.approve(request_id, decision)


def _rewind_approval_offthread(sink, request_id: str, decision: str):
    """工作线程：撤销回合的审批第二跳。"""
    return sink.approve(request_id, decision)


def _question_respond_offthread(client, method: str, params):
    """工作线程：只发 `question.respond`（参数在 GUI 线程由卡拼好）。"""
    if method != question_mod.METHOD_RESPOND:
        raise ValueError(f"unexpected question method {method!r}")
    return client.respond_question(dict(params or {}))


def _question_send_offthread(send, method: str, params):
    """工作线程：调用注入的答复发送口（测试/自定义接线）。"""
    return send(method, params)


class HarnessLane:
    """一个面板一份的 Harness 接线（懒建；引擎关着时根本不存在）。

    `panel` 需要提供的面（都已在 `AssistantPanel` 上）：`config`、`_add_bubble`、
    `_active_bubble`、`_set_state`、`_set_busy`、`_mirror_publish`、`_note_turn_job`、
    `_register_turn_job`、`_settle_turn_job`、`_current_session_id`、`refresh_sessions`、
    `_scroll_to_bottom`、`_scroll_to_bottom_soon`、`_sync_header_title`、`session`、
    `conversation_layout`、`conversation_body`、`activity_dock`、`_sync_empty_state`、
    `_flash_attachment_notice`、`_show_attachment_problem`、`_record_turn_attachments`、
    `_release_sent_attachments`、`_retry_attachment_turn`、
    `_retry_with_original_attachments`、`input_text`、`set_input_text`、`_stash_draft`、
    `RecoveryCard`。
    """

    def __init__(self, panel):
        self.panel = panel
        self._assistant = None
        self._connection = None
        self._refresh_rail_on_connection = False
        self._connected_rail = None
        self._connected_rail_call = None
        #: `用户气泡 → (会话, 分支, turn:…)`（提交那一刻记下；长消息在投影里没有 preview
        #: 时靠它绑）。**弱键**：气泡被销毁就自动消失，不替 Qt 拉着控件不放。
        self._turn_bubbles: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
        #: 撤回 fork 成功后记下 `(线上会话, 被撤回的旧 turn:…, 新分支)`：旧回合对象还没走
        #: 终态时，编辑归属的 `_selected_branch` 不能拿它的旧分支覆盖刚刚 fork 的新分支。
        self._recalled_branch: tuple[str, str, str] = ()
        self._recall_projection_owner = None
        #: 这份接线已经为用户关窗收口了（`close`）。之后**不再建任何连接**：关窗取消的
        #: 终态是迟到的那一条（收口之后才到），懒建一份新接线就是重新拉起 `pet-harness`。
        self._closed = False
        self._active_dispatch = None
        self._navigation_serial = 0
        self._navigation_depth = 0
        self._nested_rpc_depth = 0
        self._queue_after_rpc = False
        self._hop = None
        #: 关窗那一刻还在飞的那一轮：它的终态/故障到了之后跳板才允许收回
        #: （`_retire_relays`）。空串 = 关窗时没有在途回合。
        self._retire_turn_id = ""
        #: 审批 / 提问 / 取消的异步 RPC：令牌 → GUI 回调。worker 只拿令牌和纯数据。
        self._rpc_serial = 0
        self._rpc_callbacks: dict = {}
        #: 正在飞的「按停止」：同一回合重复点击不再发第二次。
        self._cancel_token = None
        self._cancel_turn = None
        #: 正在飞的审批答复票据 `(generation, request_id, decision, card, turn, sink)`。
        self._approval_generation = 0
        self._approval_ticket = None
        #: 关窗时该回合的取消回执还没回来：先留住 assistant/hop，迟到末帧仍能回收。
        self._close_cancel_token = None
        self._closing_assistant = None
        self._retire_wanted = False
        #: 提问答复的输入框归属：questionId → 输入框提交时的 AnswerOrigin
        #: （来源 / 文档 revision / owner / epoch）。卡片来源不登记，成功回执只按它清输入框。
        self._question_input_marks: dict = {}
        self.turn = None
        #: 最近一次的终态视图（重试/继续要读它；回合把手在同一刻摘掉，两件事分开）。
        self.last_view = None
        self.text = ""
        self.reasoning = ""
        #: 状态行上此刻写着的那一份 `(turn_id, note)`（P1-3 缺口 1）。变了才写一次——同一份
        #: note 每帧重写会把状态行与它下方的问题行一起刷一遍，而用户看到一个字都没变。
        self._note_key = ("", "")
        self._approval_card = None
        self._approval_shortcut = None  # 页面级 Esc 快捷键，用于拒绝当前审批
        self._recovery_card = None
        #: 提问卡（`question.request`）：`QuestionCardHost` 按 `questionId` 复用同一张，
        #: 这里只记"已经插进消息流的是哪几张"，免得重连重投把同一张插两遍。
        self._question_host = None
        self._question_cards: dict = {}
        self._early_questions: list = []
        #: 读线程 → GUI 线程的跳板（只在 GUI 线程建：它的线程归属决定槽在哪跑）。
        self._question_hop = None
        #: 已经订阅过的连接（`(client, unsubscribe)`）：共享连接换了一条要重新订。
        self._question_watch = None
        #: 「结果没核对」那张卡（与恢复卡分开：它记录事实，不发新回合）。
        self._reconcile_card = None
        self._reconciling = False
        #: 已经受理的**追加预算**（D3；`budget_top_up.Granted`，None = 没追加过）。
        #: 它决定两件事：这一条链还愿不愿意给"再追加"的入口，以及状态行上那句
        #: 「本轮已追加 1 次：+N 请求」。只在这一轮真的被受理之后才记。
        self._top_up = None
        #: 页内那张追加预算卡（不是弹窗；预算耗尽的那一轮才有）。
        self._top_up_card = None
        #: 输入栏上方活动坞里的那块**子任务视图**（D1；懒建，一个子任务都没有时整块收起）。
        self._task_tree = None
        #: 子任务视图交给工作线程的三个口：**计划器**（GUI 线程现算"模块级函数 + 纯数据"）。
        #: worker 拿到的是 `plan(task_id)` 的那份 `partial`；这三个对象自己不进线程。
        self._child_read_channel = _ChildWorkerPlan(self._child_read_plan)
        self._child_cancel_channel = _ChildWorkerPlan(self._child_cancel_plan)
        self._child_resume_channel = _ChildWorkerPlan(self._child_resume_plan)
        #: 同一座坞里的**后台服务一栏**（L1 产品侧；懒建，没有服务时整块收起）。
        self._background_panel = None
        #: `background.*` 异步回音的跳板（只在 GUI 线程建；没有它就得在 GUI 线程等 20 s）。
        self._background_bridge = None
        #: 在飞的后台刷新票据 `(generation, SessionIdentity|None, session)`；None = 没有在飞。
        #: `_background_busy` 只是它的只读投影（不另存一份状态）。
        self._background_ticket = None
        self._background_generation = 0
        #: 已上屏后台列表所属的 owner identity（动作必须与行同 owner）。
        self._background_owner = None
        #: owner 所属的本地会话 token（切换后即使身份未知也先退掉旧行）。
        self._background_owner_session = ""
        #: 已经据以刷过后台服务的那些 `exec.start` 操作（`(turnId, operationId)`）。帧级
        #: 限流用它判"这一帧有没有新事实"：同一个工具行在后续每一帧里都会重投一遍，按帧
        #: 计数就会一帧一次 RPC。换一轮就清空（OperationId 只在它自己那一轮里唯一）。
        self._background_ops: set = set()
        self._background_ops_turn = ""
        #: 跨回合保留的子任务行与原父身份；64 条展示窗和下一回合都不拥有这些事实。
        self._task_rows: dict = {}
        #: 上一次由 `task.list` 给出的行（结构化缓存）。摘要折出来的行永远不许覆盖它们。
        self._task_canonical: dict = {}
        self._child_parents: dict = {}
        #: 每个父回合最近一次 `task.list` 的答案（回合 → `task_carryover.Snapshot`）。
        #: 读取是后台的：帧里只读这份缓存，读不到就沿用上一份（读不到 ≠ 没有 child）。
        self._task_lists: dict = {}
        #: `turnId -> identity`：**不可覆盖**的回合身份映射（出生回合的身份只补不换）。
        #: 历史/迟到视图（view 的回合 != 当前回合）靠它拿到那一回合自己的读身份；拿当前
        #: 回合的身份去顶会被服务端按所有权拒（`-32042`）。
        self._task_turn_ids: dict = {}
        #: 每个 child 的**帧事实代次**：这一帧带来了它的一条新 `task.*` 事实就 +1。
        #: 一份列表答案只在"派发之后它没有新事实"时说得上话——当前帧事实优先。
        self._task_fact_seq: dict = {}
        #: 全局事实代次：每次新事实 +1，列表答案记下派发那一刻的值。
        self._task_fact_clock = 0
        #: 每个 child 最近一条已记账的事实（去重：同一行在后续每一帧都会重投一遍）。
        self._task_fact_last: dict = {}
        #: 子任务列表读取：同一时刻至多一条在飞；结局经 `OffThreadCall` 回到 GUI 线程。
        self._task_read_call = None
        self._task_read_busy = False
        self._task_read_dirty = True
        self._task_read_retry = False
        self._task_read_at = 0.0
        self._task_read_seen: dict = {}
        self._task_read_signature: tuple = ()
        self._task_read_live_turn = ""
        self._task_read_session = ""
        #: 当前任务树所属的线上分支：同 session fork 换分支时与换会话一样重置整棵缓存树。
        self._task_read_branch = ""
        #: 切会话 / 换引擎 / 关窗：迟到结果按这个代次作废（`_invalidate_task_reads`）。
        self._task_read_epoch = 0
        #: 合并窗（秒）：还在跑的行隔这么久才换一次列表读取。测试可以调小它，生产不读配置。
        self._task_read_interval = TASK_LIST_COALESCE_S
        #: 最近一帧的子任务视图：后台答案回来时按它重画（没有新帧就不等下一帧）。
        self._task_view = None
        #: 同一个 child 只许一条 `task.resume` 在飞（视图上那枚按钮的单飞只管一个控件）。
        self._resume_flight = task_resume_mod.SingleFlight()
        self._retry_count = 0
        #: 这一轮"图片这件事"的构造事实（`HarnessContext`）；提交结果与终态到达时
        #: 用同一份重说（H0-F04）。没有图片的轮次是 ``None``。
        self._image_context = None
        #: 这一轮图片的**总数**与**没能变成可发送引用的张数**（坏图那一档的判据），
        #: 在发送那一刻从副本算一次；提交结果/终态重说时沿用，不在幸存者里重算。
        self._image_total = 0
        self._image_refused = 0
        #: 这一轮图片降级的真实事实 `(state, engine_note)`：原生视觉是
        #: `(DEGRADE_NATIVE, "")`，没跑识别是 ``None``（届时按探针回答）。
        self._image_degradation = None
        #: 「需要确认」那条顶部常显带（懒建；没有待确认时整条收起）。
        self._need_confirm = None
        #: 最近一次连接/消费故障（`harness_session.TurnFault`）；有值说明这一轮的
        #: 结论**未知**——它不是终态，也不是失败。
        self.fault = None
        #: 上一次提交的请求快照：重试要"用原来那句话"，就靠这一份（不进磁盘）。
        self._last: dict | None = None
        #: 这一份回合现场（`_last` / 终态卡 / 派发动作）所属的上下文身份：
        #: `(代次, 线上会话 id)`。上下文切换时 `clear_turn_context` 把代次 +1 并清空
        #: 现场；旧卡排队的回调与派发边界都拿这份身份核对，不只看 UI 是否还在。
        self._context_epoch = 0
        self._clearing_sessions: set[str] = set()
        self._usage_call = None
        self._usage_ticket = None
        self._last_origin: tuple | None = None
        #: 这一面板**此刻**的回合（记忆页来问；只读内存，不查库、不广播）。
        #: `session_id` 是线上那个（`session:<…>`），`turn_id` 是**回执里的真实 id**。
        self._memory_turn = memory_page_mod.TurnContext()
        #: 最近一次**属于当前那一轮**的终态（`(sessionId, turnId)`）。旧终态写不进来：
        #: 键对不上就什么都不做——那是"旧终态误作废新一轮"的正解。
        self._memory_finished = ("", "")
        #: 这一轮**第一次**转向被受理那一刻**在用的计划**（`harness_steer_plan.SteerMark`）。
        #: ``None`` = 这一轮没有被转向过；终态那一拍由 `_settle_steer_plan` 结算并清空。
        #: 同一轮里的第二次转向**不覆盖**它（对照永远是第一次转向之前那份计划）。
        #: 转向 = 改写计划：旧计划里没做完的步骤必须被作废或改写，不能只是把新要求
        #: 叠在上面（`steer_cancel` R3 的缺陷形态）。
        self._steer_mark = None
        #: 引擎在 `submitResult.receipt.planRevision` 上**报过**的计划版本（结构化事实）。
        #: 只由 `note_plan_revision` 写：产品不自己数 `plan.update` 次数、也不比对文本。
        #: 与它属于哪条会话一起存：换了会话，旧版本号不是"这条会话的计划版本"。
        self._plan_revision = None
        self._plan_revision_session = ""
        #: 转向的送达留痕行（`StepBar(action_receipt=True)`）。它们不是消息：换会话时
        #: 面板只清气泡，所以这一份由 `clear_steer_receipts()` 跟着同一条时机摘掉。
        self._steer_receipts = []
        #: 还停在"排队"（`deferred`）的插话：`{row, delivery}`。回合收尾必须对账成
        #: 已送达/未送达，否则界面永远停在"排队"，没人告诉用户那句话到底进没进。
        self._queued_steers = []

        #: 这一轮提交的验证档（`""` = 没有 spec，`command` / `artifacts` 见
        #: `harness_session.verification_default`）。终态那句结论按它说。
        self._verify_mode = ""
        #: 最近一次进入 `_dispatch` 的派发尝试（turn_id）：恢复 stale 拒发现场时
        #: 据此判断自己是否还拥有面板状态（新回合已接手就一个字都不动）。
        self._ui_claim_turn_id = ""
        #: 已提交或已打开的 Harness 会话，以及绑定时面板的产品会话 id。
        self.session_id = ""
        self._bound_panel_session_id = None
        #: 侧栏当前真正可见的线上会话行（显式打开线上会话时记录，选回本地会话即清）。
        self._online_visible = ""
        #: 当前历史页的只读对话，不作为提交上下文。
        self.history: tuple = ()
        self._history_pager = None
        #: 这条索引从哪来（panel = 面板里发的；import = 导入的历史）。
        self.source = "panel"
        self.rewind_turn = ""
        self._rewind_session = ""

    def recall_turn_id(self) -> str:
        """最近一轮的 Harness turn id（``turn:…``）；拿不到就给空串。

        运行中用**当前那一轮**（回执里的真实 id），结束之后用刚落定的那一轮。只保留
        最近一轮是有意的：产品侧的 Harness 气泡不落产品会话库，历史轮在翻页/重启之后
        没有 id 可认——那时宁可**没有**撤回入口，也不猜一条去撤别人的轮。回执还没带回
        线上 turnId 时同样是不可用（空串），绝不拿产品侧的提交标签 `turn_id` 代替。
        """
        if self.turn is not None:
            return wire_turn_id(self.turn)
        return str(getattr(self.last_view, "turn_id", "") or "")

    def note_recalled_branch(self, session_id, turn_id, branch_id) -> None:
        """撤回成功 fork：把旧回合的编辑归属切到新分支（旧回合对象仍在场时也生效）。"""
        session = str(session_id or "")
        turn = str(turn_id or "")
        branch = str(branch_id or "")
        if not (session and turn and branch):
            return
        self._recalled_branch = (session, turn, branch)
        target = session_mod.session_token(session)
        if not target or self._task_read_session != target:
            return
        current = self._task_read_branch
        has_tasks = bool(
            self._task_rows or self._child_parents or self._task_lists
            or self._task_tree is not None)
        if branch != current and (current or has_tasks):
            self._task_read_branch = branch
            self._task_view = None
            self._reset_task_state()
            self._invalidate_task_reads()
        elif not current:
            self._task_read_branch = branch

    def _remember_turn_bubble(self, bubble, turn) -> None:
        """记下"这一格用户气泡提交时的 `(会话, 分支, turn:…)`"。

        三格都取自**提交那一刻**的 `turn.identity`（真实身份），不是读取时从 lane 反推。
        只记 turn id 是不够的：切会话/换分支之后，旧气泡仍能被问到，而那时的投影已经是
        别人的——拿旧 turn 去解释新投影就是串会话（复审 P1）。
        """
        turn_id = wire_turn_id(turn)
        if bubble is None or not turn_id:
            return
        identity = getattr(turn, "identity", None)
        session = str(getattr(identity, "session_id", "") or "")
        branch = str(getattr(identity, "branch_id", "") or "")
        self._turn_bubbles[bubble] = (session, branch, turn_id)
        client = getattr(turn, 'client', None)
        if client is not None and _background_identity_ready(identity):
            try:
                self._recall_projection_owner = weakref.ref(client), identity
            except TypeError:
                self._recall_projection_owner = None
        overflow = len(self._turn_bubbles) - MAX_TURN_BUBBLES
        if overflow > 0:
            # 先落成 list 再删：弱字典的迭代在 GC 刚好回收一个键时会被打断（RuntimeError）。
            for stale in list(self._turn_bubbles)[:overflow]:
                self._turn_bubbles.pop(stale, None)

    def recall_turn_record(self, bubble) -> tuple:
        """这一格提交时的 `(会话, 分支, turn:…)`；没记过（或那一格已销毁）给空元组。"""
        try:
            return tuple(self._turn_bubbles.get(bubble, ()) or ())
        except TypeError:                      # 不可哈希/已失效的包装
            return ()

    def _current_recall_branch(self) -> str | None:
        """空串代表缺失，None 代表未知。"""
        try:
            return self._selected_branch(self.harness_session_id())
        except Exception:  # noqa: BLE001 - 无法核对时拒绝撤回
            return None

    def recall_turn_for(self, bubble) -> str:
        """这一格的 `turn:…`：**只有**它属于现在的 (会话, 分支) 才给，否则空串。

        长消息在投影里**没有 preview**（`pet-store/blob.rs`：超过 512 字节就不给），
        那时正文核不了，这条登记就是唯一诚实的绑定证据。也正因为它是"证据"，必须
        **同时**核对会话与分支：登记里任一格与现在不符（或核不出来）就当作没有。
        """
        session, branch, turn_id = (self.recall_turn_record(bubble) + ("", "", ""))[:3]
        if not turn_id:
            return ""
        # 会话：**两边都必须非空且逐字相等**。缺任何一侧都不是"通配"，而是核不准
        # ——修前这里是 `if session and current_session and session != current_session`，
        # 当前会话为空时整句被跳过，只要分支默认值相同就把旧 turn 还回去（复审 P2）。
        current_session = str(self.harness_session_id() or "")
        if not session or not current_session or session != current_session:
            return ""
        # 分支：登记表里"没有记录"就是默认分支（与 `identity()` 同一条口径），所以两边都
        # 归一成默认值再比——空串不当作"随便哪个分支"。
        current_branch = self._current_recall_branch()
        if current_branch is None or (branch or session_mod.BRANCH_DEFAULT) != (
                current_branch or session_mod.BRANCH_DEFAULT):
            return ""
        return str(turn_id)

    def recall_intents(self) -> tuple:
        """本分支投影里**每条用户消息**的 `(turnId, 锚点事件, 原话)`，按事件顺序。

        只读、不建连接：client 还没建（或已经失效）就返回空元组——撤回入口宁可没有，
        也不为了一个 hover 去连一条 harness。用户面拿它把屏上的气泡按顺序 + 正文绑到
        具体的 `turn:…` 上（见 `recall_action.target`）。
        """
        assistant = self._assistant
        client = getattr(assistant, "_client", None) if assistant is not None else None
        if client is None or getattr(client, "failure", None) is not None:
            return ()
        try:
            from . import message_recall as recall_mod

            session = self.harness_session_id()
            identity = self._background_local_identity(session, client=client)
            if identity is None and self.turn is None and self._recall_projection_owner:
                connection, cached = self._recall_projection_owner
                if connection() is client and cached.session_id == session:
                    identity = cached
            if identity is None or identity.branch_id != (
                    self._selected_branch(session) or session_mod.BRANCH_DEFAULT):
                return ()
            return recall_mod.intents(tuple(client.projection(identity).events))
        except Exception:  # noqa: BLE001 - 读不到就是没有（不猜，也不抛到界面）
            log.info("读撤回身份失败（这一格不给入口）", exc_info=True)
            return ()

    def rewind_for(self, turn_id):
        session = self.harness_session_id()
        if not turn_id.startswith("turn:") or not session:
            return None
        client = gui_identity.existing_client(self._assistant, self._connection)
        if self._closed or client is None:
            return None
        identity = self._local_owner(session, client=client)
        if identity is None:
            return None
        hop = self._hop_instance()
        return rewind_mod.ExecutionRewind(client, identity, turn_id,
                                          qt_delivery.channel(hop, "rewind_approvals"))

    def latest_rewind_turn(self):
        return self.rewind_turn if self._rewind_session == self.harness_session_id() else ""

    def _rewind_approvals(self, sink, pending):
        if self._panel_destroyed():
            return
        job = self.panel._undo_job
        if job is not None and job.get("sink") is sink:
            self._sync_approval_card(types.SimpleNamespace(pending_approvals=pending))

    # ------------------------------------------------------------ 引擎与连接
    def engine(self) -> str:
        return session_mod.engine_mode(self.panel.config)

    # ---- 换引擎：热应用（P2 附项 A-④） --------------------------------------
    def engine_needs_restart(self) -> bool:
        """这条**已经起来的**接线，与配置里现在写的还一致吗（不一致 = 需要应用）。

        比两件事，都是"起进程时定下来、之后不会自己变"的：

        * 引擎（内置 / 旧引擎）；
        * 启动参数里的执行档（`--exec-tier`）——档位改了不重起子进程，旧进程仍按旧档跑。
        """
        from . import harness_session as session_mod

        live = str(getattr(self._assistant, "engine", "") or "")
        if not live:
            connection = getattr(self, "_connection", None)
            return connection is not None and connection.pending()
        try:
            wanted = session_mod.engine_mode(self.panel.config)
            if live != wanted:
                return True
            return session_mod.launch_tier_mismatch(self._assistant, self.panel.config)
        except Exception:  # noqa: BLE001 - 读不出配置就不假装"需要重启"
            return False

    def apply_engine_now(self) -> bool:
        """把"换了引擎"这件事**现在**应用掉：收口旧接线，下一次派发按新配置重建。

        为什么这样就够：接线（`HarnessAssistant`）在**建的时候**读引擎；引擎是这一层
        唯一读它的地方，所以"丢掉它"就等于"下次用新的那一套"。会话、草稿、附件账本
        都不在这条接线上，因此这一步不丢草稿、不换会话、不重启应用。

        两条边界：这一轮还在跑的时候**不动**（换引擎会打断它）；收不掉旧接线时如实说，
        不假装应用成功。
        """
        if not self.engine_needs_restart():
            self.panel._set_state("当前引擎已经是最新的，不用再应用")
            return False
        if bool(getattr(self.panel, "_busy", False)):
            self.panel._set_state(
                "这一轮还在跑：等它跑完再换引擎（草稿都还在，不用重启应用）")
            return False
        connection = getattr(self, "_connection", None)
        if connection is not None:
            connection.retire_pending()
        assistant, self._assistant = self._assistant, None
        # 换了引擎：旧引擎的列表答案与由它派生的行一律不许画；在飞的那次读取也作废。
        self._drop_task_list_state()
        self._invalidate_task_reads()
        try:
            close = getattr(assistant, "close", None)
            if callable(close):
                close()
        except Exception:  # noqa: BLE001 - 收口失败要说，但不把面板卡住
            log.warning("换引擎时收口旧接线失败（继续）", exc_info=True)
        from .harness_records import refresh_after_engine_apply

        refresh_after_engine_apply(self.panel)
        self.panel._set_state("已切换执行引擎 · 下一条提问起生效（草稿都还在）")
        return True

    def connection_ticket(self, current):
        if self._closed:
            return None
        assistant = self._assistant
        if assistant is not None:
            return lambda _cancel: assistant
        sid = session_mod.session_token(current) if current else ""
        if self._connection is None:
            self._connection = LaneConnection(self.panel, self._connection_ready)
        return self._connection.acquire(self.panel.config, sid)

    def assistant(self):
        # Synchronous callers can borrow a ready connection but must not wait on a kept ping.
        if self._closed:
            return None
        if self._assistant is not None:
            return self._assistant
        if self._connection_pending():
            return None
        current = self._selected_session_id()
        if current and sessions_mod.has_kept(self.panel.config, session_mod.session_token(current)):
            self.connection_ticket(current)
            return None
        try:
            self._assistant = session_mod.HarnessAssistant(self.panel.config)
        except Exception:  # noqa: BLE001 - construction failure is reported by the caller
            log.warning("Harness 接线建不起来（这一轮不会派发）", exc_info=True)
        return self._assistant

    def restore_recent_on_startup(self) -> bool:
        """启动恢复最近会话；真实 Harness 的读回等事件循环，不在构造期阻塞连线。

        返回真表示这条路径已接手（含已排到事件循环）；面板只在没有 lane 时自己调
        `session_navigation.maybe_restore_recent`。
        """
        panel = self.panel
        if self._starts_with_real_harness():
            target = session_navigation.recent_session_id(panel)
            meta = next((m for m in getattr(panel, "_session_metas", ())
                         if str(getattr(m, "session_id", "")) == target), None)
            if meta is not None and hasattr(meta, "branch_id"):
                panel._session_restore_pending = True
                QTimer.singleShot(0, panel, self._deferred_restore_recent)
                return True
        session_navigation.maybe_restore_recent(panel)
        return True

    def _starts_with_real_harness(self) -> bool:
        return _is_harness_assistant(getattr(self, "_assistant", None))

    def _deferred_restore_recent(self) -> None:
        panel = self.panel
        if not getattr(panel, "_session_restore_pending", False):
            return
        if not getattr(panel, "_first_paint_done", False):
            # 首帧之前不自动开线上会话：避免与用户的首次导航/历史读回抢占。
            if panel.isVisible() and not self._closed:
                QTimer.singleShot(50, panel, self._deferred_restore_recent)
            return
        panel._session_restore_pending = False
        if (panel.page_stack.currentWidget() is not panel.conversation_page
                or panel.session_query()):
            return
        session_navigation.maybe_restore_recent(panel)

    def _connection_pending(self):
        connection = getattr(self, '_connection', None)
        return connection is not None and connection.pending()

    def _show_connection_pending(self, on_failure=None):
        if on_failure is None:
            self.panel._set_state(CONNECTION_PENDING_TEXT, kind=STATE_BUSY)
        else:
            on_failure(CONNECTION_PENDING_TEXT)
        return False

    def _connection_ready(self, ticket):
        if self._closed or self._panel_destroyed():
            return
        self._assistant = ticket.assistant
        # 接上的是另一条连线：旧连接给出的列表答案与派生状态不许画，在飞的那次读取
        # 迟到回来也不许写回（代次作废）。
        self._drop_task_list_state()
        self._invalidate_task_reads()
        if self.panel.state_text() == CONNECTION_PENDING_TEXT:
            if ticket.assistant is None:
                self.panel._set_state("执行引擎无法连接，请重试", kind=STATE_FAILED)
            else:
                self.panel._set_state("", kind="")
        if ticket.notice:
            self._note_kept_notice(ticket.notice)
        refresh, self._refresh_rail_on_connection = self._refresh_rail_on_connection, False
        assistant = ticket.assistant
        if refresh and assistant is not None:
            config = self.panel.config
            if self._connected_rail_call is None:
                self._connected_rail_call = OffThreadCall(self.panel)
                self._connected_rail_call.settled.connect(self._cold_rail_ready)
            self._connected_rail_call.start(lambda: (assistant, sessions_mod.discover(config, assistant)))

    def _cold_rail_ready(self, result, _failure, _token):
        if result is None or self._closed or self._panel_destroyed() or self._assistant is not result[0]:
            return
        self._connected_rail = result[1]
        try:
            self.panel.refresh_sessions()
        finally:
            self._connected_rail = None

    def _note_kept_notice(self, text: str) -> None:
        """把那句"没接回"挂到页内提示行上，**排到下一拍**。

        为什么不能当场写：这条路第一次被走到是在面板构造期（`refresh_sessions` →
        `session_metas` → `assistant()`），而紧接着的 `_load_session()` 会
        `_reset_attachment_notice()` 清一次提示行——当场写等于自己把话吞掉，用户永远
        看不到"这一次是新建的"。排一拍只改时机，不改那句话与那枚键（显式关闭 /
        换会话时收起，与其余问题行同一条规则）。
        """

        def apply() -> None:
            try:
                self.panel._set_problem(problem_notice.PROBLEM_HARNESS_KEPT, text)
            except Exception:  # noqa: BLE001 - 面板可能已经释放：这句话就只剩日志
                log.debug("页内提示没写上（面板已释放）", exc_info=True)

        try:
            QTimer.singleShot(0, self.panel, apply)
        except Exception:  # noqa: BLE001 - 排不上也不许弄坏"新建连接"这条主路
            log.warning("页内提示没排上（关窗保留的连接没接回这件事只在日志里）",
                        exc_info=True)

    def available(self) -> bool:
        assistant = self.assistant()
        return bool(assistant is not None and assistant.available())

    def unavailable_reason(self) -> str:
        """这一轮派不出去的原因（连不上，或没有模型服务商）。空串 = 可以派。"""
        assistant = self.assistant()
        if assistant is None:
            return CONNECTION_PENDING_TEXT if self._connection_pending() else "执行引擎无法连接"
        return assistant.unavailable_reason() or assistant.submit_refusal()

    def _payload_extra(self, budget_top_up, goal_continuation=None) -> dict | None:
        """本轮提交的额外声明；目标续作只交身份与版本，由引擎读判据。

        计划模式**只在「规划中 / 等批准」两态**声明：`executing` 是用户已经批准，
        闸门必须打开；`off` 一个键都不带，所以没有计划模式的回合载荷逐字节不变
        （`payloadDigest` 也不变）。

        **读不懂的计划产物也声明**（`STATE_UNREADABLE`）：那一格说的是"不知道现在是不是
        只读期"，不声明就等于按"没开"放行——坏文件会变成绕过闸门的第二条路。闸门是
        **层 A** 的，产品这边 `plan_mode_refusal` 到不了 Rust 进程，所以这里不声明就是
        真的没闸。

        为什么由产品声明而不是产品自己拦：默认引擎的工具在 Rust 进程里跑，产品这边的
        `plan_mode_refusal` 那一道闸**到不了**那边（`H0-W75-G5-LEGACY-14` §3.1 实测
        `fs_write` 直接写了文件）。所以产品只交事实（"这个会话现在在计划模式"），由
        Harness 把它落进**既有的**权限判据（`HG-PLAN-READONLY`，层 A 拒绝），不另造一套。
        """
        extra: dict = {}
        if goal_continuation is not None:
            extra["goalContinuation"] = goal_continuation
        if budget_top_up:
            extra["budgetTopUp"] = dict(budget_top_up)
        # 谁来路（P1-1）：同一个 Harness 进程服务多个入口，所以「这一轮是谁的路子」必须是
        # **本轮**的声明，不能是进程级配置——否则四类入口在记录里全叫 `cli`。
        # 词表是 Harness 的封闭枚举（`contracts/submit-acceptance.md`），产品只做一次
        # 名字映射；映射不上的入口**不带这个键**（等于"提交方不声明来路"，Harness 按启动
        # 默认记录），绝不猜一个最像的值。
        source_kind = SOURCE_KIND_BY_PANEL_SOURCE.get(str(self.source or ""))
        if source_kind:
            extra["sourceKind"] = source_kind
        try:
            # 函数级 import：计划模式的状态词表只有 `plan_mode` 一处，不在本模块复制一份。
            from . import plan_mode as plan_mode_mod

            readonly = (plan_mode_mod.STATE_PLANNING, plan_mode_mod.STATE_AWAITING_APPROVAL,
                        plan_mode_mod.STATE_UNREADABLE)
            if str(self.panel.plan_state() or "") in readonly:
                extra["planMode"] = True
        except Exception:  # noqa: BLE001 - 读不到状态 = 本轮不声明（旧行为）
            log.warning("计划模式状态读不出来（本轮按没有计划模式提交）", exc_info=True)
        return extra or None

    def _hop_instance(self):
        if self._hop is None:
            hop = _Hop(_qt_host())
            hop.changed.connect(self.on_view, Qt.ConnectionType.QueuedConnection)
            hop.finished.connect(self.on_terminal, Qt.ConnectionType.QueuedConnection)
            hop.fault.connect(self.on_fault, Qt.ConnectionType.QueuedConnection)
            hop.rewind_approvals.connect(self._rewind_approvals, Qt.ConnectionType.QueuedConnection)
            hop.consumer_exited.connect(self._retire_relays, Qt.ConnectionType.QueuedConnection)
            hop.rpc_port.posted.connect(self._on_rpc_posted)
            self._hop = hop
        return self._hop

    # ------------------------------------------------------------ 异步 RPC（审批 / 提问 / 取消）
    def _start_async_rpc(self, work, on_done, what: str) -> int:
        """把一次会阻塞的 RPC 交给 daemon worker；回执经跳板按令牌回 GUI 线程。

        返回 0 = 没有投递口（非 GUI 线程 / 跳板不可用），调用方按可见失败处理。
        worker 帧里只有纯数据 `work`、令牌与投递口，不持有接线层、面板或任何控件。
        """
        self._rpc_serial += 1
        token = self._rpc_serial
        self._rpc_callbacks[token] = on_done
        try:
            hop = self._hop_instance()
            post = hop.rpc_port.port()
        except Exception:  # noqa: BLE001 - 跳板建不起来等同没有投递口
            post = None
        if post is None:
            self._rpc_callbacks.pop(token, None)
            return 0

        def run() -> None:
            result = None
            error = None
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001 - 回执失败必须回 GUI 线程
                error = exc
            offthread.deliver(post, ("rpc", token, result, error), what=what)

        threading.Thread(target=run, name="assistant-harness-rpc", daemon=True).start()
        return token

    def _on_rpc_posted(self, payload) -> None:
        try:
            kind, token, result, error = payload
        except (TypeError, ValueError):
            return
        if kind != "rpc":
            return
        callback = self._rpc_callbacks.pop(int(token), None)
        if callback is None:
            return
        try:
            callback(int(token), result, error)
        except Exception:  # noqa: BLE001 - 回调坏了不许打断 GUI 事件循环
            log.warning("Harness 异步回执落地面失败（已忽略）", exc_info=True)

    # ------------------------------------------------------------ 记忆页的回合上下文
    def turn_context(self) -> "memory_page_mod.TurnContext":
        """这一面板此刻的回合（记忆页按归属来问；`finished` 只对当前那一轮成立）。"""
        turn = self._memory_turn
        if not turn.session_id:
            return memory_page_mod.TurnContext()
        owner = self._visible_owner_session()
        if owner and turn.session_id != owner:
            return memory_page_mod.TurnContext()
        if not turn.turn_id:
            return memory_page_mod.TurnContext(turn.session_id, "")
        finished = (turn.session_id, turn.turn_id) == self._memory_finished
        return memory_page_mod.TurnContext(turn.session_id, turn.turn_id,
                                           finished=finished)

    def _visible_owner_session(self) -> str:
        try:
            return session_mod.session_token(self.visible_row_id())
        except Exception:  # noqa: BLE001 - 无界面宿主没有可见会话：不做归属比对
            return ""

    def _note_memory_terminal(self, view) -> None:
        """终态：只把**产生这份终态的那一轮**标成已结束（不改身份、不碰别的面板）。"""
        key = memory_terminal_key(view)
        if not key or key != self._memory_turn.turn_id:
            return
        self._memory_finished = (self._memory_turn.session_id, key)

    def _refresh_memory_page(self, *, facts_changed=False) -> None:
        """终态或匹配的事实失效：只通知这一个面板。

        复用已有的对象链（面板 → 页内宿主 → 六页 → 记忆页壳），不走进程级广播：
        别的面板、别的 store 的页面碰不到。页面关着就什么都不做——下次打开时 `load()`
        会自己拉到真值，所以既不是轮询，也不需要常驻订阅。
        """
        host = getattr(self.panel, "settings_host", None)
        window = getattr(host, "_ai_window", None)
        widget = getattr(window, "memory_widget", None)
        name = "refresh_facts_if_visible" if facts_changed else "refresh_if_visible"
        freshen = getattr(widget, name, None)
        if callable(freshen):
            freshen()

    # ------------------------------------------------------------ 发送
    def send_text(self, text: str, *, display_text: str = "", attachment=None,
                  clear_input: bool = False, attachment_paths=None,
                  goal_continuation=None, on_goal_accepted=None, on_goal_rejected=None,
                  automatic_goal_number=0, original_user_text=None, composer_revision=None,
                  approved_plan=None, prior_refs=(), queue_owner=None) -> bool:
        """一次发送：附件进工作区 → 上屏 → 装上下文 → 提交 → 开始消费投影。

        返回值表示提交是否受理，供队列判断是否需要放回；消费失败另行显示。

        上下文由 `harness_context.build` 按**现行发送准备链**装出来（人设/时间/授权/
        工作区/分层记忆/工作记录/账本/摘要/历史 + 工作区里的附件路径 + 文本附件正文）。
        这一条路径**不**写老会话库、不建 Turn Journal、不装配 Python 运行时。

        `attachment_paths` 是**按下发送那一刻**的托盘快照（`send_snapshot()`）：附件
        复制、账本记账、成功后清场认的都是这一份，所以准备期间用户又拖进来的文件既
        不进这一轮的正文、也不会被这次收尾收走。
        """
        body = str(text or "").strip()
        if not body:
            # 只发附件时与旧引擎同一句话（否则模型会收到一条空的用户消息）。
            has_prompt = bool(str(getattr(attachment, "prompt", "") or "").strip())
            if not has_prompt:
                self.panel._set_state("这一句是空的", kind=STATE_FAILED)
                return False
            body = "请分析这些附件。"
        panel = self.panel
        if self._recovery_submit_blocked():
            return False
        shown = str(display_text or "").strip() or body
        origin = self._context_token()
        assistant = self.assistant()
        if assistant is None and self._connection_pending():
            # This click is not accepted. Leave the composer intact for an explicit resend.
            return self._show_connection_pending()
        refusal = self._unavailable_text(assistant)
        turn_id = uuid.uuid4().hex
        staged = None
        ledger = panel._attachment_ledger(self.attachment_ledger_session())
        if not refusal:
            # 附件先落进工作区：正文里写的路径必须真的指向一份能与源文件逐字节比对的
            # 文件，所以复制失败时**这一句根本不发**（原因贴在持久问题行上）。
            staged = self._stage_attachments(assistant, turn_id, attachment_paths, ledger=ledger)
            if staged is None:
                return False
        config, session = panel.config, panel.session
        original = original_user_text if goal_continuation is None and self.source in ("panel", "import") else None
        plan_args = self._plan_context_args(approved_plan)
        # 图片这一轮的事实：候选（副本里看上去是图片的那几份）与交给 Harness 的能力声明。
        # 两个都在 GUI 线程上读，OCR 本身在准备 worker 上跑（`_prepare_image_degradation`）。
        candidates = stage_mod.image_candidates(staged.files if staged is not None else ())
        declared = image_declaration(panel) if candidates else None
        self._forget_image_facts()
        self._image_total = len(candidates)
        # 坏图那一档的判据：候选里**拿不出**可发送引用（相对路径 + 摘要）的那几份。
        # 必须在候选上算，别在 `attachmentImages` 的幸存者里算——那永远算出 0，
        # 于是"3 张里 1 张没送出"会被说成"2 张全部送出"（静默丢图）。
        self._image_refused = sum(
            1 for item in candidates
            if not (str(getattr(item, "relative", "") or "").strip()
                    and str(getattr(item, "digest", "") or "").strip()))
        prepared_state: dict = {}

        def assemble():
            degradation = (self._prepare_image_degradation(candidates, declared)
                           if candidates else None)
            prepared_state["degradation"] = degradation
            return context_mod.build(
                config, session=session, user_text=body, original_user_text=original,
                history=session_view.model_history(config, session),
                display_text=shown, attachment=attachment,
                files_text=staged.text_block() if staged is not None else "",
                files=staged.relative_paths() if staged is not None else (),
                images=candidates,
                image_text=(degradation.text if degradation is not None else ""),
                **plan_args)

        prepared = panel._run_on_worker(assemble)
        if not isinstance(prepared.payload, context_mod.HarnessContext):
            if not prepared.stale:
                panel._report_prepare_abort(prepared)
            panel._settle_prepare_release()
            self._forget_image_facts()
            return False
        context = prepared.payload
        if approved_plan is not None and not context.explicit_approval:
            panel._set_state("无法核对已批准计划的执行说明，这一轮没有发出去。", kind=STATE_FAILED)
            panel._settle_prepare_release()
            self._forget_image_facts()
            return False
        degradation = prepared_state.get("degradation")
        from . import image_degrade as degrade_mod

        if candidates:
            # 有降级结果就是这一轮真的跑过本机识别；没有（原生视觉）就记 `native`，
            # 别让提交结果/终态那两次重说退回去按探针猜一遍。
            self._image_degradation = (
                (degradation.state, degradation.note) if degradation is not None
                else (degrade_mod.DEGRADE_NATIVE, ""))
        last = {"user_text": body, "display_text": shown, "original_user_text": original}
        if approved_plan is not None:
            last['approved_plan'] = approved_plan
        if goal_continuation is None:
            self._last = last
            self._last_origin = origin
        panel._mirror_publish(MIRROR_WORKING)
        composer = panel._prepare_context(), panel.input_text()
        def show_accepted():
            user = panel._add_bubble(ROLE_USER, shown) if goal_continuation is None else None
            bubble = panel._add_bubble(ROLE_ASSISTANT)
            bubble.set_state(STATE_STREAMING)
            bubble.steps_preference.connect(self._remember_steps_preference)
            return user
        # 交出去之前不写「正在等模型」：这一句此刻还不是事实（P2-2）。受理在同一处
        # `_dispatch` 里换成 `BUSY_STATE_TEXT`。
        self._ui_claim_turn_id = turn_id
        ticket = self._begin_dispatch_ticket(turn_id, origin)
        panel._set_state(SUBMIT_STATE_TEXT, kind=STATE_BUSY)
        panel._set_busy(True)
        panel._sync_header_title()
        self._drop_recovery_card()
        self._drop_reconcile_card()
        self._report_unmapped(context)
        self._report_image_transport(context, assistant)
        if refusal:
            self._note_image_outcome(submitted=False)
            self._fail(f"执行引擎不可用：{refusal}；这一句没有发出去", mark_bubble=False)
            self._settle_dispatch(ticket)
            return False
        accepted = self._dispatch(context, shown, assistant=assistant, turn_id=turn_id,
                                  attachment_paths=attachment_paths or (), staged=staged, ledger=ledger,
                                  show_accepted=show_accepted, goal_continuation=goal_continuation,
                                  on_goal_accepted=on_goal_accepted, on_goal_rejected=on_goal_rejected,
                                  automatic_goal_number=automatic_goal_number, approved_plan=approved_plan,
                                  prior_refs=prior_refs, context_origin=origin, queue_owner=queue_owner,
                                  ticket=ticket)
        if accepted and goal_continuation is not None and not self._closed:
            # 续作回合不覆盖用户上一轮：`_last` 是「继续 / 重试 / 追加预算」的事实来源，
            # 它必须留着用户真正打的那句话（含 `originalUserText`），否则下一轮只能拿
            # 合成提示当原话——既开不了新目标，也说不清是哪一个用户回合的续作。
            previous = self._last
            self._last = {**(previous or last), "goal_id": goal_continuation["goalId"]}
            if previous is None or self._last_origin is None:
                self._last_origin = origin
        if (accepted and clear_input and not self._closed
                and (composer_revision is None or panel.input.document().revision() == composer_revision)
                and (panel._prepare_context(), panel.input_text()) == composer
                and composer[1] == (original_user_text if original_user_text is not None else body)):
            panel.set_input_text("")
            panel._stash_draft()
        return accepted

    def _unavailable_text(self, assistant) -> str:
        """这一轮派不出去的原因（空串 = 可以派）；**只算一次**，发送口与派发口同源。"""
        if assistant is None:
            return "执行引擎无法连接"
        return assistant.unavailable_reason() or ""

    def _stage_attachments(self, assistant, turn_id, paths, *, ledger=None):
        """把这一轮的附件复制进工作区 → `StageResult`；失败返回 ``None``（并已说清）。"""
        snapshot = tuple(paths or ())
        if not snapshot:
            return stage_mod.StageResult(True)
        workspace = str(getattr(assistant, "workspace", "") or "")
        # X6：`stage()` 内部会顺手按条数清一次旧回合目录。账本里还引用着的回合是
        # "重试还要用的那一份"——先把它们 pin 上，否则这次清理可能把它当旧副本收走
        # （`prune` 只看 pin 与副本身份，不看界面有没有正在显示）。
        def stage():
            pinned, problems = self._renew_attachment_pins(ledger, workspace)
            result = stage_mod.stage(workspace, turn_id, snapshot, protect=True, collect=pinned,
                                     pin_owner=str(getattr(ledger, "session_id", "") or ""),
                                     cancel=(lambda: not ledger.is_current()) if ledger else None)
            if ledger is not None and not ledger.is_current():
                stage_mod.discard(workspace, (turn_id,))
            return result, problems

        prepared = self.panel._run_on_worker(stage)
        result, problems = prepared.payload if isinstance(prepared.payload, tuple) else (None, ())
        for problem in problems:
            self.panel._show_attachment_problem(problem)
        if not isinstance(result, stage_mod.StageResult) or (ledger is not None and not ledger.is_current()):
            if not prepared.stale:
                self.panel._report_prepare_abort(prepared)
            self.panel._settle_prepare_release()
            return None
        self._report_prune_problems(getattr(result, "prune", None))
        if result.ok:
            return result
        panel = self.panel
        panel._show_attachment_problem(
            "附件没能复制进工作区，所以这一句没有发出去：\n"
            + "\n".join(f"· {problem}" for problem in result.problems))
        panel._set_state(
            "附件没能复制进工作区，这一句没有发出去", kind=STATE_FAILED,
            tooltip="\n".join(result.problems))
        return None

    def attachment_ledger_session(self) -> str:
        # 旧引擎（`engine=off`）的回合记在产品会话 id 名下；lane 对象可能还挂着
        # （刚切回旧引擎），写侧不能因此把旧引擎的账记进 Harness 那本。
        if session_mod.engine_mode(self.panel.config) == session_mod.ENGINE_OFF:
            return self.panel._current_session_id()
        assistant = self._assistant
        if assistant is not None and callable(getattr(assistant, "identity", None)):
            return self.harness_session_id()
        return self.panel._current_session_id()

    def attachment_ledgers(self) -> tuple:
        """这一**会话**可能记在哪几本账上：真正记账的那本在前，旧写法在后。

        首选键是**写侧用的那一个**（`attachment_ledger_session`），不是拿面板当前的
        产品会话 id 反推出来的散列：冷开之后 `lane.session_id` 已经是 store 里那条会话
        的 id，而面板当前的产品会话 id 可能是一条**新草稿**，两者散列不同——按产品 id
        反推会指向一本不存在的账，冷开后的重试于是读不到自己发过的附件。

        旧键仍留在后面：换引擎之前那些账记在产品会话 id 名下（`attachment_ledger_keys`
        那条兼容推导），换引擎之后也要读得到。兼容的是"这份账以前记在哪个键下"，不是
        "把别人会话的账读进来"：每一行的归属仍由它所在那本账（以及行上的
        `harness_anchor`）决定。
        """
        keys = (self.attachment_ledger_session(), *attachment_ledger_keys(self.panel))
        return tuple(ledger for ledger in
                     (self.panel._attachment_ledger(key) for key in dict.fromkeys(keys) if key)
                     if ledger is not None)

    @staticmethod
    def _renew_attachment_pins(ledger, workspace):
        """把**这本账**还引用着的回合 pin 上，并撤掉**这本账**自己已经不要的那些。

        `owner` 必须是这本账的键（= 会话 id）：pin 是工作区级的，只带"声明者"才分得清
        哪些是别人的引用声明（见 `harness_attachments.release_stale_pins`）。
        """
        if ledger is None:
            return False, ("附件账本不可确认，本次不清理旧副本。",)
        rows, _ = ledger._load()
        if rows is None or not ledger.is_current():
            return False, ("附件账本不可确认，本次不清理旧副本。",)
        live = [str(row.turn_id) for row in rows if row.refs]
        owner = str(getattr(ledger, "session_id", "") or "")
        # 先把**这本账**已经不要的回合松手（pin 的语义是"还引用着"），再给账本里的上 pin。
        # 只加不撤的话，账本淘汰掉的那一轮永远 pin 着，它那份副本也就永远收不回来；
        # 撤别人的则会把同工作区另一个会话还引用着的副本撤掉（那是跨会话误删）。
        _released, stale = stage_mod.release_stale_pins(workspace, live, owner=owner)
        failed = [name for name in live if not stage_mod.pin(
            workspace, name, owner=owner, reason="附件账本仍引用这一轮")]
        problems = (*stale, *(f"附件回合 {name} 无法保护，本次不清理旧副本。" for name in failed))
        return not problems, problems

    def _prune_staged(self, workspace, *, turn_id: str = "") -> bool:
        """按**账本里还活着的回合**清一次旧副本，并把删不掉的如实说出来（X6）。"""
        ledger = self.panel._attachment_ledger(self.attachment_ledger_session())

        def prune():
            pinned, problems = self._renew_attachment_pins(ledger, workspace)
            outcome = stage_mod.prune(workspace, live_turns=(turn_id,)) if pinned else None
            return outcome, problems

        prepared = self.panel._run_on_worker(prune)
        if not isinstance(prepared.payload, tuple):
            return False
        outcome, problems = prepared.payload
        for problem in problems:
            self.panel._show_attachment_problem(problem)
        self._report_prune_problems(outcome)
        return True

    def _report_prune_problems(self, outcome) -> None:
        """`PruneOutcome.problems` → **持续可见**的问题行（删不掉不是"上界成立"）。"""
        problems = tuple(getattr(outcome, "problems", ()) or ())
        if not problems:
            return
        self.panel._show_attachment_problem(
            "旧附件副本没能全部收回（工作区会继续占着这些字节）：\n"
            + "\n".join(f"· {problem}" for problem in problems))

    def _report_unmapped(self, context) -> None:
        """线缆上表达不了的东西**当面说**（不许静默丢）。"""
        unmapped = tuple(getattr(context, "unmapped", ()) or ())
        if not unmapped:
            return
        reasons = "；".join(str(item.get("kind")) for item in unmapped)
        self.panel._flash_attachment_notice(
            f"这一轮有 {len(unmapped)} 类内容无法送进执行引擎（{reasons}）："
            "已如实告知，没有假装它被模型看过")

    def _prepare_image_degradation(self, candidates, declared):
        """图片不走原生视觉时跑一次本机 OCR（在准备 worker 上）→ `Degradation` 或 None。

        放在这里而不是 UI 线程：一次识别是"起子进程 + 加载模型"的秒级动作，直接跑在
        发送按钮那一下就是面板卡死。准备 worker 本来就在读附件，多这一段不新增等待面。

        判据只有一条：`declared is True` 才是原生视觉——那一档一个字节都不读（模型真的
        拿到了图，再给它一段"从图里认出来的字"会让它以为图没送到）。其余两档
        （明确不支持 / 未声明）都是"图片不发"，所以走降级。
        """
        if declared is True:
            return None
        from . import image_degrade as degrade_mod
        from . import image_ocr

        try:
            return image_ocr.degrade(candidates)
        except Exception as error:  # noqa: BLE001 - 备援失败只能降级成"没有文字"
            log.warning("图片 OCR 降级失败（按没有文字处理）：%s", error)
            return image_ocr.Degradation(
                state=degrade_mod.DEGRADE_UNAVAILABLE,
                note=f"本地 OCR 没能完成（{type(error).__name__}）")

    def _forget_image_facts(self) -> None:
        """这一轮没有图片（或已经收口）：不要把上一轮的图片事实当成这一轮重说。"""
        self._image_context = None
        self._image_total = 0
        self._image_refused = 0
        self._image_degradation = None

    def _report_image_transport(self, context, assistant=None, *, submitted=None,
                                over_budget: bool = False) -> None:
        """图片到底发了没有，**当面说清**（D4.5-A9 / H0-F04 / 2026-12-10 降级）。

        判据与交给 Harness 的那份声明同源（`harness_session.image_input_declared` →
        `chat.agent_screen.vision_route`）。三条纪律（F04 修的就是前两条）：

        1. **声明读真值，不读"参数在不在"**。修前判据是
           `"--capabilities" in " ".join(capability_args(provider))`：另一配视觉端点
           那条路由返回的正是 `{"imageInput": false}`（明确不支持），却因此被当成
           支持，通知随即说"已按你的设置作为图片随请求发送"——一个字节都没发。
        2. **提交之前只说"计划"**。这句话的调用点在 `_dispatch` 之前，那时还不知道
           这一句会不会被受理；`submitted=None` 因此落在「计划」那一档。真的发没发由
           提交结果（`submitted=True/False`）与终态（`over_budget`）决定。
        3. **降级说的是这一轮真的发生了什么**。`ocr_text` 来自发送前那次本机识别
           （`_image_degradation`，由 `_prepare_image_degradation` 产出）；没有那次
           事实时才按探针说 `not_wired`/`unavailable`。原生视觉那一档没有降级句。

        七分支见 `harness_context.image_transport_state`：计划 / 支持 / 不支持 /
        未声明 / 坏图 / 超预算 / 提交失败。
        """
        images = list((getattr(context, "structured", {}) or {}).get("attachmentImages") or ())
        if not images and not self._image_total:
            self._forget_image_facts()
            return
        # 记下这一轮"图片这件事"的构造事实：提交结果与终态到达时要用同一份重算，
        # 不许在别处再拼一遍。
        self._image_context = context
        count, refused = context_mod.image_facts(
            images, total=self._image_total or None)
        if self._image_refused:
            refused = max(refused, int(self._image_refused))
        declared = image_declaration(self.panel)
        from . import image_degrade as degrade_mod

        if declared is True:
            degrade_state, engine_note = degrade_mod.DEGRADE_NATIVE, ""
        elif self._image_degradation is None:
            # 没有发送前那次识别的事实（例如上下文不是本 lane 装的）：按真实探针说。
            degrade_state, engine_note = degrade_mod.fallback_fact()
        else:
            degrade_state, engine_note = self._image_degradation
        self.panel._flash_attachment_notice(image_transport_notice(
            count, declared, submitted=submitted, refused=refused,
            over_budget=over_budget, degraded=degrade_state,
            engine_note=engine_note))

    def _note_image_outcome(self, *, submitted=None, over_budget: bool = False) -> None:
        """提交结果 / 终态到达之后，用**同一份构造事实**重说一遍（H0-F04）。"""
        context = self._image_context
        if context is None:
            return
        self._report_image_transport(context, submitted=submitted, over_budget=over_budget)

    def _prepare_history_context(self, context, assistant, session_id, *,
                                 turn_id: str = "", ticket=None):
        panel = self.panel
        config = panel.config

        def review():
            client, identity = assistant.client(), assistant.identity(session_id)
            fixed = types.SimpleNamespace(client=lambda: client, identity=lambda _session: identity)
            reviewed = context_mod.with_history_memory(context, config, fixed, session_id)
            return reviewed, (client, identity, context)

        prepared = panel._run_on_worker(review)
        if prepared.payload is None:
            if ticket is not None and (
                    self._closed or self._panel_destroyed() or ticket.closing):
                return None
            if prepared.stale:
                self._settle_stale_dispatch(turn_id)
                return None
            panel._report_prepare_abort(prepared)
            panel._active_request_id = None
            panel._set_busy(False)
            panel._settle_prepare_release()
            return None
        return prepared.payload if isinstance(prepared.payload, tuple) else (context, None)

    def _settle_stale_dispatch(self, turn_id: str, *, pending: bool = False) -> None:
        """上下文切换或提交归属待核对导致拒发：把**这一次**派发尝试的界面状态收干净。

        调用方已经拦截提交，这里只做对称收尾：
        只在本尝试仍拥有面板状态时清 `_active_request_id` / busy、结算准备释放屏障、
        保留输入与草稿，并按拒发原因提示重新发送或先核对。新回合已经接手的现场不动。
        """
        panel = self.panel
        if not turn_id or getattr(self, "_ui_claim_turn_id", "") != turn_id:
            log.info("stale dispatch %s: newer attempt owns the panel; UI left untouched", turn_id)
            panel._settle_prepare_release()
            return
        if self.turn is not None or panel._active_request_id not in (None, turn_id):
            log.info("stale dispatch %s: newer turn owns the panel; UI left untouched", turn_id)
            panel._settle_prepare_release()
            return
        self._note_image_outcome(submitted=False)
        if panel._active_request_id == turn_id:
            panel._active_request_id = None
        panel._set_busy(False)
        panel._mirror_publish(MIRROR_FAILED)
        if pending:
            self._refresh_submit_uncertain(
                notice='提交记录尚未核对，这一句没有发出去。请重新打开会话核对。', kind=STATE_FAILED)
        else:
            panel._set_state(STALE_DISPATCH_STATE_TEXT, kind=STATE_FAILED,
                             tooltip=STALE_DISPATCH_TOOLTIP)
        if str(panel.input_text() or "").strip():
            try:
                panel._stash_draft()
            except Exception:  # noqa: BLE001 - 存草稿是旁路，不许盖过拒发提示
                log.warning("stale dispatch: 保存草稿失败", exc_info=True)
        panel._settle_prepare_release()
        self._ui_claim_turn_id = ""

    def has_active_dispatch(self) -> bool:
        ticket = getattr(self, "_active_dispatch", None)
        return bool(ticket is not None and not ticket.settled)

    def _begin_dispatch_ticket(self, turn_id: str, context_origin=None) -> DispatchTicket:
        ticket = DispatchTicket(turn_id, context_origin,
                                session_id=str(self.harness_session_id() or ""))
        self._active_dispatch = ticket
        return ticket

    @staticmethod
    def _settle_dispatch(ticket) -> None:
        if ticket is not None:
            ticket.settle(None)

    def _dispatch_ui_alive(self, ticket, context_origin) -> bool:
        return (not self._closed and not self._panel_destroyed()
                and ticket is not None and not ticket.cancelled
                and self._context_matches(context_origin))

    def _dispatch(self, context, display_text: str, *args, **kwargs) -> bool:
        self._dispatch_depth = int(getattr(self, "_dispatch_depth", 0)) + 1
        try:
            return self._dispatch_inner(context, display_text, *args, **kwargs)
        finally:
            self._dispatch_depth = max(0, int(getattr(self, "_dispatch_depth", 1)) - 1)
            if not self._dispatch_depth:
                self._flush_deferred_history()

    # ---- 派发票据收口（准备/写出/ACK 各阶段的停止与关窗）
    def _finish_closed_dispatch(self, ticket) -> None:
        ticket_id = str(getattr(ticket, "turn_id", "") or "") if ticket is not None else ""
        if ticket is not None:
            ticket.settle(self)
            if ticket_id and self._ui_claim_turn_id == ticket_id:
                self._ui_claim_turn_id = ""
        assistant, self._closing_assistant = self._closing_assistant, None
        if assistant is not None:
            try:
                assistant.close()
            except Exception:  # noqa: BLE001 - 收口路径不许抛
                log.warning("派发关窗后释放 Harness 连接失败（已忽略）", exc_info=True)
        if not self._panel_destroyed():
            if ticket_id:
                try:
                    deferred_release_mod.finish_closed_dispatch(self.panel, ticket_id)
                except Exception:  # noqa: BLE001 - 关窗收口路径不许抛
                    log.warning("关闭派发后清理面板占用失败（已忽略）", exc_info=True)
            settle = getattr(self.panel, "_settle_prepare_release", None)
            if callable(settle):
                try:
                    settle()
                except Exception:  # noqa: BLE001 - 关窗收口路径不许抛
                    log.warning("关窗派发收口释放准备屏障失败（已忽略）", exc_info=True)
        if self._close_cancel_token is None:
            self._retire_relays()
        else:
            self._retire_wanted = True

    def _finish_dispatch_if_closing(self, ticket, turn=None) -> bool:
        closing = (self._closed or self._panel_destroyed()
                   or (ticket is not None and ticket.closing))
        if not closing:
            return False
        if turn is not None:
            try:
                turn.close()
            except Exception:  # noqa: BLE001
                log.warning("未写派发关窗收口回合失败（已忽略）", exc_info=True)
        self._finish_closed_dispatch(ticket)
        return True

    def _abort_unclosed_error(self, ticket, turn, exc) -> bool:
        log.warning("已关闭/切走上下文的提交错误：不触碰面板（%s）", exc)
        if turn is not None:
            try:
                turn.close()
            except Exception:  # noqa: BLE001
                log.warning("提交错误后关闭回合失败（已忽略）", exc_info=True)
        self._finish_closed_dispatch(ticket)
        return False

    def _abort_cancelled_error(self, ticket, turn, context_origin, exc, *,
                               submission=None, budget_top_up=False) -> bool:
        log.warning("已停止提交的失败回执：收口且不启动回合（%s）", exc)
        if self._closed or self._panel_destroyed():
            if turn is not None:
                try:
                    turn.close()
                except Exception:  # noqa: BLE001
                    log.warning("提交错误后关闭回合失败（已忽略）", exc_info=True)
            self._finish_closed_dispatch(ticket)
            return False
        if turn is not None:
            try:
                turn.close()
            except Exception:  # noqa: BLE001
                log.warning("停止后提交错误关闭回合失败（已忽略）", exc_info=True)
        panel = self.panel
        if self._context_matches(context_origin) and self.turn is None:
            panel._active_request_id = None
            panel._set_busy(False, rail_async=True)
            if submission is not None and _submission_outcome_uncertain(exc):
                message = self._note_pending_submission(
                    submission, subject='追加预算' if budget_top_up else '提交')
                panel._mirror_publish(MIRROR_FAILED)
                panel._set_state(message, kind=STATE_FAILED)
            else:
                panel._mirror_publish(MIRROR_FAILED)
                panel._set_state(human_error.text(exc), kind=STATE_FAILED)
            self._ui_claim_turn_id = ""
        ticket.settle(self)
        return False

    def _abort_unissued_dispatch(self, ticket, turn, context_origin) -> bool:
        if turn is not None:
            try:
                turn.close()
            except Exception:  # noqa: BLE001
                log.warning("未写提交收口失败（已忽略）", exc_info=True)
        if self._closed or self._panel_destroyed() or ticket.closing:
            self._finish_closed_dispatch(ticket)
            return False
        panel = self.panel
        if ticket.cancelled:
            if (not self._closed and not self._panel_destroyed()
                    and self._context_matches(context_origin)
                    and self.turn is None
                    and self._ui_claim_turn_id == ticket.turn_id):
                if panel._active_request_id == ticket.turn_id:
                    panel._active_request_id = None
                panel._set_busy(False, rail_async=True)
                panel._mirror_publish(MIRROR_STOPPED)
                panel._set_state("已停止，这一句没有发出去。", kind="stopped")
                self._ui_claim_turn_id = ""
                try:
                    panel._settle_prepare_release()
                except Exception:  # noqa: BLE001
                    pass
        else:
            self._settle_stale_dispatch(ticket.turn_id)
        ticket.settle(self)
        return False

    def _cancel_written_turn_for_close(self, ticket, turn) -> bool:
        ticket.mark_accepted()
        if self._closing_assistant is None:
            self._closing_assistant = self._assistant
        self._retire_wanted = True
        self._hop_instance()
        try:
            work = self._cancel_work(turn)
        except Exception:  # noqa: BLE001 - 收口路径不许抛
            log.warning("关窗时准备取消未认领回合失败（已忽略）", exc_info=True)
            self._finish_close_cancel(turn, None)
            ticket.settle(self)
            return False
        token = self._start_async_rpc(
            work,
            lambda tok, result, error: self._on_closed_dispatch_cancel(
                tok, turn, ticket, result, error),
            "关窗取消")
        if token:
            ticket.mark_cancelling(token)
            self._close_cancel_token = token
            self._cancel_token = token
            self._cancel_turn = turn
        else:
            self._finish_close_cancel(turn, None)
            ticket.settle(self)
        return False

    def _on_closed_dispatch_cancel(self, token, turn, ticket, result, error) -> None:
        if self._close_cancel_token == token:
            self._finish_close_cancel(turn, error)
        else:
            if error is not None:
                log.warning("已写待 ACK 回合取消失败（已忽略）", exc_info=error)
            try:
                turn.close()
            except Exception:  # noqa: BLE001
                log.warning("已写待 ACK 回合收口失败（已忽略）", exc_info=True)
            if self._close_cancel_token is None and self._retire_wanted:
                self._retire_relays()
        ticket.settle(self)

    def _discard_written_turn(self, ticket, turn, context_origin) -> bool:
        ticket.mark_accepted()
        self._hop_instance()
        try:
            work = self._cancel_work(turn)
        except Exception:  # noqa: BLE001
            work = None
        if work is None:
            try:
                turn.close()
            except Exception:  # noqa: BLE001
                pass
            if self._closed or self._panel_destroyed() or ticket.closing:
                self._finish_closed_dispatch(ticket)
            else:
                ticket.settle(self)
            return False

        def done(tok, result, error):
            if self._cancel_token == tok:
                self._cancel_token = None
                self._cancel_turn = None
            if error is not None:
                self._cancel_work_failed(turn)
                log.warning("上下文已切换的已写回合取消失败（已忽略）", exc_info=error)
            if self._close_cancel_token == tok:
                self._finish_close_cancel(turn, error)
                ticket.settle(self)
                return
            if self._closed or self._panel_destroyed() or ticket.closing:
                try:
                    turn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._finish_closed_dispatch(ticket)
                return
            try:
                turn.close()
            except Exception:  # noqa: BLE001
                pass
            ticket.settle(self)

        token = self._start_async_rpc(work, done, "丢弃已写回合")
        if token:
            ticket.mark_cancelling(token)
            self._cancel_token = token
            self._cancel_turn = turn
        else:
            done(0, None, None)
        return False

    def _history_recall_pending(self) -> bool:
        for bubble in getattr(self.panel, "_bubbles", ()) or ():
            action = getattr(bubble, "recall_action", None)
            if getattr(action, "_pending", False):
                return True
        return False

    def _history_can_flush(self) -> bool:
        return (not int(getattr(self, "_dispatch_depth", 0))
                and not int(getattr(self, "_nested_rpc_depth", 0))
                and not self._history_recall_pending())

    def _schedule_history_retry(self) -> None:
        if getattr(self, "_history_retry_scheduled", False):
            return
        self._history_retry_scheduled = True
        try:
            QTimer.singleShot(25, self._retry_deferred_history)
        except Exception:  # noqa: BLE001 - 没有事件循环时由下一次派发收口
            self._history_retry_scheduled = False

    def _retry_deferred_history(self) -> None:
        self._history_retry_scheduled = False
        pending = getattr(self, "_deferred_history", None)
        if not pending:
            return
        if not self._history_can_flush():
            self._schedule_history_retry()
            return
        self._flush_deferred_history()

    def _defer_history(self, pager, client, params, *, generation=None, scope_key=None,
                       kind="boundary") -> None:
        pending = getattr(self, "_deferred_history", None)
        if pending is None:
            pending = self._deferred_history = history_notice_queue.DeferredHistoryQueue()
        pending.add(pager=pager, client=client, params=params,
                    generation=int(generation if generation is not None
                                   else getattr(pager, "generation", 0)),
                    scope_key=scope_key, kind=str(kind or "boundary"))
        self._schedule_history_retry()

    def _flush_deferred_history(self) -> None:
        pending = getattr(self, "_deferred_history", None)
        if not pending:
            return
        if not self._history_can_flush():
            self._schedule_history_retry()
            return
        entries = pending.take()
        for entry in entries:
            pager = entry["pager"]
            if not isValid(pager):
                continue
            try:
                pager._apply_deferred_entry(entry)
            except Exception:  # noqa: BLE001 - 历史刷新失败不许影响派发结果
                log.warning("延迟历史刷新失败（已忽略）", exc_info=True)

    def _dispatch_inner(self, context, display_text: str, *, recovery_text: str = "",
                  nonce_suffix: str = "", assistant=None, turn_id: str = "",
                  attachment_paths=(), staged=None, ledger=None, budget_top_up=None,
                  user_bubble=None, show_accepted=None, goal_continuation=None,
                  on_goal_accepted=None, on_goal_rejected=None,
                  automatic_goal_number=0, approved_plan=None,
                  prior_refs=(), context_origin=None, queue_owner=None,
                  ticket=None) -> bool:
        explicit_turn_id = str(turn_id or "").strip()
        if ticket is None:
            turn_id = explicit_turn_id or uuid.uuid4().hex
            ticket = self._begin_dispatch_ticket(turn_id, context_origin)
        else:
            ticket_id = str(ticket.turn_id or "").strip()
            if explicit_turn_id and ticket_id and explicit_turn_id != ticket_id:
                log.warning("派发回合 ID 与票据不一致：显式 %s ≠ 票据 %s，拒绝本轮",
                            explicit_turn_id, ticket_id)
                ticket.settle(self)
                return False
            turn_id = ticket_id or explicit_turn_id or uuid.uuid4().hex
            if not ticket.turn_id:
                ticket.turn_id = turn_id
        if not self._context_matches(context_origin):
            log.info("派发身份已切换（%r ≠ %r）：这一轮不提交",
                     context_origin, self._context_token())
            if self._finish_dispatch_if_closing(ticket):
                return False
            # 只有发送准备已认领的忙态才需收尾。过期的卡片动作不能接管新会话。
            if turn_id and self._ui_claim_turn_id == turn_id:
                self._settle_stale_dispatch(turn_id)
            ticket.settle(self)
            return False
        self._ui_claim_turn_id = turn_id
        assistant = assistant if assistant is not None else self.assistant()
        reason = self._unavailable_text(assistant)
        if assistant is None or reason:
            if self._finish_dispatch_if_closing(ticket):
                return False
            self._note_image_outcome(submitted=False)
            self._fail(f"执行引擎不可用：{reason}；这一句没有发出去")
            ticket.settle(self)
            return False
        panel = self.panel
        if self._submit_blocked():
            if self._finish_dispatch_if_closing(ticket):
                return False
            self._settle_stale_dispatch(turn_id, pending=True)
            ticket.settle(self)
            return False
        # 上一轮要是"跟丢了"（故障后 turn 还在），这里先收口再开新的——否则那条连接
        # 占用与消费线程会留在原地，而面板已经开始下一轮（H0-F06 之后 `_busy` 为
        # False，用户可以直接再发一句）。故障那条问题行**不撤**：上一轮的结果仍未确认
        # 这件事要留着，谁也没核对过。
        self._retire_previous_turn()
        session_id = self._selected_session_id(bind=True)
        panel._turn_serial += 1
        panel._active_request_id = turn_id
        panel._active_runtime = None
        panel._journal = None
        panel._steering = None
        self.text = ""
        self.reasoning = ""
        # 新的一轮开始了：上一轮"缺判据"那条事实不再挂着（它与本轮的判据无关）。
        # 键只撤自己那一条，别的持久问题继续留在屏上。
        # 延迟导入：键表在 `problem_notice`（它自己不带 panel 依赖），而面板是 Qt 面，
        # 本模块在 headless 一侧也要能导入。
        from .problem_notice import PROBLEM_VERIFICATION

        self.panel._clear_problem(PROBLEM_VERIFICATION)
        try:
            verification = (session_mod.verification_default(panel.config, assistant.workspace)
                            if goal_continuation is None else None)
        except session_mod.VerifyConfigError as exc:
            # 写坏了的判据是一条**配置错误**，不是"这一轮没有判据"（W30-N07 裁决 §4/§6）。
            # 交上去会被 Harness 收成中性第五态，等于让那个终态替用户吞掉一个错，
            # 而且表面上"没有判据"的用例全都照样通过。所以在提交之前就停下并说清哪里坏了。
            log.warning("Harness 回合的验证判据写坏了：这一轮不提交", exc_info=True)
            if self._finish_dispatch_if_closing(ticket):
                return False
            self._note_image_outcome(submitted=False)
            self._fail(str(exc), mark_bubble=show_accepted is None)
            ticket.settle(self)
            return False
        # 普通轮读 `assistant_harness_verify`；目标续作的判据由引擎按目标版本读取。
        # 档位记下来是为了终态那句结论：产物档要如实说"核对的是产物、没做功能检查"。
        # 没有 `mode` 键的命令 spec 在 Rust 那边就是 command 档（缺省值），这里按同一
        # 口径归一，不另判一套。
        if verification is None:
            self._verify_mode = ""
        else:
            self._verify_mode = str(verification.get("mode") or "command")
        # 账本先记（与旧引擎同一条时机）：提交被拒/进程崩了也能按原附件重试；
        # 清场要等**真的派出去**之后（见下）。
        if self._record_attachments(turn_id, context, display_text, attachment_paths,
                                    staged=staged, ledger=ledger,
                                    workspace=str(getattr(assistant, "workspace", "") or ""),
                                    prior_refs=prior_refs) is False:
            if self._finish_dispatch_if_closing(ticket):
                return False
            if session_id == self._selected_session_id():
                panel._active_request_id = None
                panel._set_busy(False)
            panel._settle_prepare_release()
            self._note_image_outcome(submitted=False)
            ticket.settle(self)
            return False
        history_ticket = None
        if context_mod.history_memory_enabled(panel.config) and callable(getattr(assistant, "client", None)):
            prepared = self._prepare_history_context(
                context, assistant, session_id, turn_id=turn_id, ticket=ticket)
            if prepared is None:
                if self._finish_dispatch_if_closing(ticket):
                    return False
                self._note_image_outcome(submitted=False)
                ticket.settle(self)
                return False
            context, history_ticket = prepared
        if ledger is not None and not ledger.is_current():
            if self._finish_dispatch_if_closing(ticket):
                return False
            self._note_image_outcome(submitted=False)
            self._fail("附件已被删除或清空，这一句没有发出去。", mark_bubble=show_accepted is None)
            ticket.settle(self)
            return False
        plan_owner = getattr(context, 'plan_owner', None)
        if approved_plan is not None and (
                plan_owner is None or not context.explicit_approval
                or not plan_mode_mod.same_approved_revision(approved_plan, panel._plan_snapshot())):
            if self._finish_dispatch_if_closing(ticket):
                return False
            self._note_image_outcome(submitted=False)
            self._fail("刚批准的计划已变更，这一轮没有发出去。", mark_bubble=show_accepted is None)
            ticket.settle(self)
            return False
        if not self._dispatch_ui_alive(ticket, context_origin):
            log.info("派发身份已切换（%r ≠ %r）：提交前复核不通过，这一轮不提交",
                     context_origin, self._context_token())
            return self._abort_unissued_dispatch(ticket, None, context_origin)
        hop = self._hop_instance()
        turn = None
        submission = None
        stop_after_accept = False
        try:
            submit_kwargs = {
                "session_id": session_id,
                "turn_id": turn_id,
                "nonce": f"{turn_id}{nonce_suffix}",
                "verification": verification,
                "context": context,
                "recovery_text": recovery_text,
                "payload_extra": self._payload_extra(budget_top_up, goal_continuation),
                "on_view": qt_delivery.channel(hop, "changed"),
                "on_terminal": qt_delivery.channel(hop, "finished"),
                "on_fault": qt_delivery.channel(hop, "fault"),
            }
            if history_ticket is not None:
                submit_kwargs["history_ticket"] = history_ticket
            if _is_harness_assistant(assistant):
                submit_kwargs["bind_schedule"] = False
            user_text = str(getattr(context, "structured", {}).get("userText", "") or "")
            turn = self._run_off_gui(
                lambda: assistant.submit_turn(user_text, **submit_kwargs),
                name="assistant-submit-turn")
            ticket.attach_turn(turn)
            if self._closed or self._panel_destroyed() or ticket.closing:
                return self._abort_unissued_dispatch(ticket, turn, context_origin)
            if ticket.cancelled or not self._context_matches(context_origin):
                log.info("派发身份在准备提交期间切换/被取消：这一轮不提交")
                return self._abort_unissued_dispatch(ticket, turn, context_origin)
            if _is_harness_assistant(assistant):
                bind_schedule = getattr(assistant, "bind_schedule_binding", None)
                if callable(bind_schedule):
                    bind_schedule(turn)
            if automatic_goal_number:
                from .goal_continue import tag_automatic_submission

                turn.submission = tag_automatic_submission(turn.submission, automatic_goal_number)
            # 先保全旧编辑，再采纳线上头。拒发、订阅失败也必须与新头的输入区一致。
            switched_editor = False
            if _is_harness_assistant(assistant):
                switched_editor = self._adopt_editor_head(assistant, turn.identity)
            if plan_owner is not None and not plan_owner.matches(turn.identity):
                raise harness_client_mod.SubmitNotSent("计划所属的会话或分支已切换，请重新核对。")
            if queue_owner is not None and not queue_owner.matches(turn.identity):
                raise harness_client_mod.SubmitNotSent("排队消息所属的会话或分支已切换")
            self.watch_questions(turn.client)
            if not self._dispatch_ui_alive(ticket, context_origin):
                return self._abort_unissued_dispatch(ticket, turn, context_origin)
            # 装配和订阅都在提交之前，只有进入 submit 才可能丢回执。
            submission = getattr(turn, 'submission', None)
            ticket.mark_submit_started()
            receipt = self._run_off_gui(turn.submit, name="assistant-turn-submit")
            ticket.mark_accepted()
            if self._closed or self._panel_destroyed() or ticket.closing:
                log.info("派发关窗发生在提交等待期间：交给关窗票据真实取消")
                return self._cancel_written_turn_for_close(ticket, turn)
            if ticket.cancelled:
                if not self._context_matches(context_origin):
                    return self._discard_written_turn(ticket, turn, context_origin)
                log.info("停止发生在提交等待期间：保留已写回合与终态跟踪")
                stop_after_accept = True
            elif not self._context_matches(context_origin):
                log.info("派发身份在提交等待期间切换：对已写回合真实取消且不写进新会话")
                return self._discard_written_turn(ticket, turn, context_origin)
            # 回执上那两格结构化事实（Astra §4）：计划版本读来给面板/判定用，
            # 送达状态只有插话那条路消费。回执可能没有这两格（老引擎）——不猜。
            self.note_plan_revision(getattr(receipt, "receipt", None))
        except Exception as exc:  # noqa: BLE001 - 提交失败必须当场说，且不留"运行中"
            log.warning("Harness 回合提交失败：%s", exc)
            if self._closed or self._panel_destroyed() or ticket.closing:
                return self._abort_unclosed_error(ticket, turn, exc)
            if ticket.cancelled:
                return self._abort_cancelled_error(
                    ticket, turn, context_origin, exc,
                    submission=submission, budget_top_up=bool(budget_top_up))
            if turn is not None:
                # 这一轮已经占住了连接（stdio 共享连接从提交起就占用）：失败也必须还回去，
                # 否则之后每一次提交都会被自己上一轮的残留占用挡掉。
                turn.close()
            if submission is not None and _submission_outcome_uncertain(exc):
                message = self._note_pending_submission(
                    submission, subject='追加预算' if budget_top_up else '提交')
                if self._context_matches(context_origin) and not self._panel_destroyed():
                    panel._active_request_id = None
                    panel._set_busy(False, rail_async=True)
                    panel._set_state(message, kind=STATE_FAILED)
                else:
                    log.warning("未确认提交发生在已切换的上下文：保留待核对记录，不触碰当前界面")
                    self._ui_claim_turn_id = ""
                ticket.settle(self)
                return False
            self._note_image_outcome(submitted=False)
            if not self._context_matches(context_origin) or self._panel_destroyed():
                ticket.settle(self)
                return False
            if budget_top_up:
                # 追加被拒（D3）：Harness 的理由要**原样**让用户读到——"已经追加过一次"
                # 与"这一轮不是预算停的"是两件不同的事，而两者都要给出下一步。
                sentence = top_up_mod.refusal_text(
                    top_up_mod.refusal_code_from_error(exc))
                self._fail(sentence)
                self.panel._set_state(sentence, kind=STATE_FAILED, tooltip=str(exc))
                ticket.settle(self)
                return False
            if on_goal_rejected is not None:
                on_goal_rejected(exc)
            self._fail(human_error.text(exc), mark_bubble=show_accepted is None)
            ticket.settle(self)
            return False
        self.turn = turn
        ticket.mark_accepted()
        ticket.settle(self)
        self._recalled_branch = ()
        # 新的一轮从"没被转向过"开始：上一轮那份转向基准不属于它（上一轮若真的被转向过，
        # 它的终态那一拍已经把结论说完了；没等到终态就重发，那是那一轮自己的事）。
        self._steer_mark = None
        # 上一轮没等到终态就重发：还挂着"排队"的插话这一拍落成"未送达"（没拿到终态
        # 确认就是没确认），不许跟着新的一轮继续显示排队。
        self._settle_queued_steers()
        if show_accepted is not None:
            user_bubble = show_accepted()
        self._register_job(turn_id, display_text)
        anchor = self._attachment_anchor(getattr(turn, "identity", None), turn_identity(turn, session_id)[1])
        if self._last is not None and user_bubble is not None:
            self._last["anchor"] = anchor
            self._last["has_attachments"] = bool(attachment_paths)
        if anchor:
            ledger = ledger or panel._attachment_ledger(self.attachment_ledger_session())
            if ledger is not None and not ledger.bind_harness(
                    turn_id, anchor, confirmed_empty=not attachment_paths):
                log.warning("Harness attachment provenance binding failed")
        panel.goal_autocontinue.turn_accepted(turn)
        close_confirm_mod.sync_close_tooltip(panel)
        # 到这里 `turn.submit()` 已经不带异常返回：Harness 收下了这一轮，所以状态行可以
        # 从「正在提交」换成「正在等模型」——这才是那句话成立的时刻（P2-2）。放在这里而
        # 不是发送口，是因为受理发生在这一格；放在 `turn.start()` 之前，是因为受理与
        # 开始消费是两件事，被拒的那一轮永远走不到下行，也就不该说自己在等模型。
        self.panel._set_state(BUSY_STATE_TEXT, kind=STATE_BUSY)
        # 撤回身份：**提交这一格的那一刻**就知道它是哪个 `turn:…`（不靠正文猜）。
        # 它是长消息（投影里没有 preview）时唯一的绑定证据，见 `recall_action`。
        self._remember_turn_bubble(user_bubble, turn)
        if on_goal_accepted is not None:
            on_goal_accepted(turn)
        self._rewind_session, self.rewind_turn = turn_identity(turn, session_id)
        if not switched_editor:
            self._release_attachments(attachment_paths)
        sessions_mod.note_session(
            panel.config, session_mod.session_token(session_id),
            title=display_text or "", state=sessions_mod.STATE_RUNNING,
            source=self.source or "panel",
            workspace=str(getattr(assistant, "workspace", "") or ""),
        )
        try:
            turn.start()
        except Exception as exc:  # noqa: BLE001 - 起不来也必须当场说，不许留"运行中"
            self._handle_consumer_start_failure(turn, session_id, exc)
            # 服务端已经受理，队列不能按「未派发」把这条重新排回去。
            return True
        self._flush_early_questions(turn)
        if isinstance(turn.client, harness_client_mod.HarnessClient):
            self._history_surface().watch_turn(turn.client, turn.identity)
        self._note_image_outcome(submitted=True)
        # 记忆页认的"这一轮"是**回执里的真实 turnId**（Harness 铸的 `turn:…`，审计里写的
        # 就是它）。记在**这一面板**上，不广播：拿不到就把这一格记成"没有可核对的回合"，
        # 不拿最近一条审计顶替。
        self._memory_turn = memory_page_mod.TurnContext.of(
            *turn_identity(turn, session_id))
        # 一轮真的起来了：上一轮那张"再给一次"的卡不再可点（它属于上一轮的终态），
        # 而"本轮已追加"这件事只对追加花掉的那一轮有效——新开一轮就是新的一条账。
        self._drop_budget_top_up_card()
        if not budget_top_up:
            self._top_up = None
        if stop_after_accept:
            self.cancel()
        return True

    def _record_attachments(self, turn_id: str, context, display_text: str, paths,
                            *, staged=None, workspace=None, ledger=None,
                            prior_refs=()) -> bool | None:
        """这一轮的附件落成账本（**与旧引擎同一份** `AttachmentLedger`，失败只报不拦）。

        为什么 Harness 分支也要记：重试的判据是"这一轮发过哪些附件、它们现在还是不是
        原来那份"。没有账本，重试只能重发文字——附件静默消失，用户以为重做的是同一件事。

        X6（2026-11-15）：记完账要**立刻**把这一轮 pin 上并带账本里的活回合清一次——
        账本引用是"这一份还要用"的唯一凭证，而 `stage()` 那次清理发生在记账**之前**
        （那时账本还不知道有这一轮）。两个时机各管一件事：stage 那次保当前回合，
        这一次保账本能看见的所有回合。
        """
        if not tuple(paths or ()):
            return          # 纯文字轮：不建账本文件（与旧引擎同一条）
        root = str(workspace or getattr(staged, "root", "") or "")
        try:
            recorded = self.panel._record_turn_attachments(
                turn_id=turn_id,
                text=str(getattr(context, "structured", {}).get("userText", "") or ""),
                display_text=display_text,
                paths=list(paths),
                ledger_session=self.attachment_ledger_session(), ledger=ledger,
                # D4.5-A11：副本那份事实（工作区相对路径/副本 digest/size/根）一起落账，
                # 否则"模型到底收到哪一份"事后不可查。
                staged=staged,
                prior_refs=prior_refs,
            )
        except Exception:  # noqa: BLE001 - 记账是旁路，炸了也不许吞掉这一轮
            log.warning("Harness 回合的附件记账失败（这一轮照常发送）", exc_info=True)
            return
        if recorded is False:
            return False
        if root and not self._prune_staged(root, turn_id=turn_id):
            return False
        return None

    def _release_attachments(self, paths) -> None:
        """派发成功 → 收走**这一轮真的发出去的那几份**附件（快照判据在 `send_prep`）。"""
        if not tuple(paths or ()):
            return
        try:
            self.panel._release_sent_attachments(tuple(paths))
        except Exception:  # noqa: BLE001 - 清场失败不许影响已派发的回合
            log.warning("Harness 回合发出后清场失败（已忽略）", exc_info=True)

    def _handle_consumer_start_failure(self, turn, session_id: str, error: Exception) -> None:
        log.warning("Harness 回合没能开始消费：%s", error)
        try:
            receipt = turn.cancel(reason="consumer_start_failed")
        except Exception as exc:  # noqa: BLE001 - 连取消回执也没拿到，不能引导重发
            log.warning("Harness 回合取消未确认", exc_info=True)
            fault = session_mod.fault_for(exc)
        else:
            fault = (None if receipt.cancel_requested and receipt.quiescent
                     else session_mod.fault_for(error))
        finally:
            turn.close()
        self._note_image_outcome(submitted=True)
        if fault is not None:
            self.on_fault(fault, text="回合已受理，取消结果未确认")
            return
        sessions_mod.note_session(
            self.panel.config, session_mod.session_token(session_id),
            state=sessions_mod.STATE_IDLE, terminal="cancelled")
        self._fail(human_error.text(error, hint="这一轮已取消，可以再发"))

    def _register_job(self, turn_id: str, text: str):
        """这一轮登记成 job（内容只来自投影；登记借 `register_turn` 同一套校验）。"""
        plan = types.SimpleNamespace(
            session=self.panel.session,
            user_message=types.SimpleNamespace(message_id=turn_id, content=text),
        )
        return self.panel._register_turn_job(plan)

    def _fail(self, message: str, *, mark_bubble=True) -> None:
        panel = self.panel
        bubble = panel._active_bubble() if mark_bubble else None
        if bubble is not None:
            bubble.fail(message)
        panel._settle_turn_job("failed", error=message)
        self.turn = None
        panel._active_request_id = None
        panel._set_busy(False)
        panel._mirror_publish(MIRROR_FAILED)
        panel._set_state("失败", kind=STATE_FAILED, tooltip=message)

    # ------------------------------------------------------------ 重试 / 继续
    @staticmethod
    def _attachment_anchor(identity, turn_id) -> tuple[str, ...]:
        from .attachment_store import harness_anchor

        return harness_anchor(identity, turn_id)

    def _recovery_submit_blocked(self) -> bool:
        """重试 / 继续 / 追加预算的统一前置闸：pending 未核对时拒绝，且不制造界面副作用。

        这些入口在 `_dispatch` 之前会先造 streaming 气泡、置忙、掉卡，受理成功后还会记
        预算授权；`_dispatch` 里的最后防线挡不住已经发生的这些前置副作用。因此它们必须
        先问同一份 pending 判据（`_submit_blocked()`），被挡住时只更新状态行。
        """
        if self._clearing_sessions and self.harness_session_id() in self._clearing_sessions:
            return True
        return self._refresh_submit_uncertain(
            notice='上一轮提交未确认，请重新打开会话核对。', kind=STATE_FAILED)

    def retry_from_history(self) -> bool | None:
        if self._recovery_submit_blocked():
            return False
        panel = self.panel
        bubble = next((item for item in reversed(panel._bubbles)
                       if item.role == ROLE_USER
                       and str(item.property("origin") or "")
                       != session_view.ORIGIN_COMMAND), None)
        key = bubble.property("harnessMessageId") if bubble is not None else None
        if not key:
            if bubble is not None and self._last and self._last.get("anchor"):
                if self._last["anchor"][2] == self.harness_session_id():
                    return self.retry_turn()
                return False
            return None
        source = next((item.user_event for item in self.history if item.user_event is not None
                       and sessions_mod.event_message_id(item.user_event) == key), None)
        pager = self._history_pager
        if source is None or pager is None or pager.client is None or pager.identity is None:
            panel._show_attachment_problem("历史回合原话不可核对，不能安全重试。")
            return False
        client, identity = pager.client, pager.identity
        session = self.harness_session_id()
        ticket = pager.retry_ticket()
        if ticket is None:
            return False
        anchor = self._attachment_anchor(source.identity, source.identity.turn_id)
        ledgers = panel._attachment_ledgers()
        prepared = panel._run_on_worker(lambda: sessions_mod.prepare_history_retry(
            client, identity, key, anchor, ledgers))
        panel._settle_prepare_release()
        if (prepared.stale or self._closed or self.turn is not None or session != self.harness_session_id()
                or ticket != pager.retry_ticket()):
            return False
        if prepared.payload is None or isinstance(prepared.payload, Exception):
            panel._show_attachment_problem(prepared.reason or "历史回合原话不可核对，不能安全重试。")
            return False
        original, record, problem = prepared.payload
        if problem:
            panel._show_attachment_problem(problem)
            return False
        if record.refs:
            return panel._retry_with_original_attachments(record, original_user_text=original)
        return panel._send_text(original, parse_commands=False, attachment_paths=(), original_user_text=original)

    def retry_turn(self) -> bool:
        """「重试」：同一会话/分支上把**原来那句话**重新提交一次（新的 nonce）。

        附件也要重做（与旧引擎同一道闸）：按**附件账本**找到这一轮的那份记录，逐个
        核对"还是不是原来那份"——

        * 全部还是原样 → 把原文件重新挂回输入区，走同一条发送路径（正文里那句
          "沿用原附件"由面板说出来），新的回合目录里再放一份副本；
        * 有一个变了/没了/没法验证 → **一个回合都不提交**，持续可见地说清是哪个、
          为什么。用户点重试是想重做同一件事，不是想换输入；
        * 账本读不懂 → 同样拒绝：读不懂不等于"那一轮没有附件"，静默重发文字就是
          悄悄换输入。
        """
        last = self._last
        if not last:
            return False
        origin = self._last_origin or self._context_token()
        if not self._recovery_action_matches(origin):
            return False      # 这张恢复卡属于已经切走/正在切走的上下文
        if self.turn is not None:
            return False      # 还有一轮在跑：不叠第二个回合
        if self._recovery_submit_blocked():
            return False
        if last.get("goal_id"):
            return self._resume_last_goal(last["goal_id"])
        turn = None
        if last.get("has_attachments"):
            ledger = self.panel._attachment_ledger(self.attachment_ledger_session())
            if ledger is not None and last.get("anchor"):
                turn, _ = ledger.lookup_harness(last["anchor"])
            if turn is None:
                self.panel._show_attachment_problem("找不到原回合的已核对附件，不能安全重试。")
                return False
        self._retry_count += 1
        if turn is not None:
            return self.panel._retry_with_original_attachments(
                turn, original_user_text=last.get("original_user_text"))
        context = context_mod.build(
            self.panel.config,
            session=self.panel.session,
            history=session_view.model_history(self.panel.config, self.panel.session),
            user_text=last["user_text"],
            original_user_text=last.get("original_user_text"),
            display_text=last["display_text"],
            **self._plan_context_args(last.get('approved_plan')),
        )
        # 重试的上下文里没有新的图片（带附件的那条走 `_retry_with_original_attachments`
        # 的发送路径）：上一轮的图片事实不能拿来当这一轮的。
        self._forget_image_facts()
        self.panel._add_bubble(ROLE_ASSISTANT).set_state(STATE_STREAMING)
        ticket = self._begin_dispatch_ticket(uuid.uuid4().hex, origin)
        self.panel._set_state("正在重试…", kind=STATE_BUSY)
        self.panel._set_busy(True)
        self._drop_recovery_card()
        self._drop_reconcile_card()
        return self._dispatch(context, last["display_text"],
                              approved_plan=last.get('approved_plan'),
                              nonce_suffix=f":retry{self._retry_count}",
                              context_origin=origin, turn_id=ticket.turn_id,
                              ticket=ticket)

    def _resume_last_goal(self, goal_id) -> bool:
        from .goal_continue import resume_goal

        accepted, reason = resume_goal(self.panel, goal_id)
        if not accepted and reason:
            self.panel._set_state(reason, kind=STATE_FAILED)
        return accepted

    def continue_turn(self) -> bool:
        """「继续」：同一会话/分支上新开一轮，把上一轮的事实带进去（不重放旧动作）。"""
        return self._continue_from_last(keep_goal=True)

    def keep_without_budget(self) -> bool:
        """「不加预算，新开一轮」：从用户原话重开普通一轮，不碰已经耗尽的续作额度。

        与 :meth:`continue_turn` 只差一件事：不把 `_last.goal_id` 当成这一拍的目标。
        预算耗尽时卡片给的是"不加预算，新开一轮"——那一下必须真的新开，而不是再撞
        一次 `goal.resume`/续作受理（引擎会以同一个预算理由拒绝）。
        """
        return self._continue_from_last(keep_goal=False)

    def _continue_from_last(self, *, keep_goal: bool) -> bool:
        last = self._last
        view = self.last_view
        if not last or view is None or not view.is_terminal or self.turn is not None:
            return False
        origin = self._last_origin or self._context_token()
        if not self._recovery_action_matches(origin):
            return False      # 这张卡属于已经切走/正在切走的上下文
        if self._recovery_submit_blocked():
            return False
        if keep_goal and last.get("goal_id"):
            return self._resume_last_goal(last["goal_id"])
        recovery = context_mod.continuation_text(view)
        context = context_mod.build(
            self.panel.config,
            session=self.panel.session,
            history=session_view.model_history(self.panel.config, self.panel.session),
            user_text=last["user_text"],
            original_user_text=last.get("original_user_text"),
            display_text=last["display_text"],
            recovery_text=recovery,
            **self._plan_context_args(last.get('approved_plan')),
        )
        # 续作/追加预算的上下文里没有新的图片：不要把上一轮的图片事实重说一遍。
        self._forget_image_facts()
        self.panel._add_bubble(ROLE_ASSISTANT).set_state(STATE_STREAMING)
        ticket = self._begin_dispatch_ticket(uuid.uuid4().hex, origin)
        self.panel._set_state("正在接着做…", kind=STATE_BUSY)
        self.panel._set_busy(True)
        self._drop_recovery_card()
        self._drop_reconcile_card()
        return self._dispatch(context, last["display_text"],
                              approved_plan=last.get('approved_plan'),
                              recovery_text=recovery,
                              nonce_suffix=f":continue{self._retry_count + 1}",
                              context_origin=origin, turn_id=ticket.turn_id,
                              ticket=ticket)

    def _remember_steps_preference(self, expanded: bool) -> None:
        """工具步骤展开偏好落进配置（与上一条同一条口径、同一个落点）。

        写侧只挂在 Harness 这条接线**是与思考一致的**（思考的偏好也只在 `_start_turn` 里
        接线），读侧在卡片构造（`ui_prefs.steps_expanded`），所以两种引擎重开的卡片都按
        记住的那一档起步，而"点一下就记住"只发生在 Harness 引擎下——两处一起缺，不会出现
        一个记得住另一个记不住。
        """
        ui_prefs.set_steps_expanded(self.panel.config, bool(expanded))

    # ------------------------------------------------------------ 追加预算（D3）
    def top_up_grant(self):
        """已经受理的那一次追加（`budget_top_up.Granted`；没有就是一个 ``None``）。"""
        return self._top_up

    def _top_up_offer(self):
        """这一刻该不该给"再给这一轮 N 次请求"的入口（`None` = 不给）。"""
        return top_up_mod.offer(self.last_view, self._top_up)

    def grant_budget_top_up(self) -> bool:
        """「再给这一轮 N 次请求 / N 分钟，继续」：把一次追加交上去，并接着这一轮跑。

        三条纪律：

        1. **不点不追加**。这个方法只在按钮上被调用一次，别处（终态、视图刷新）都不会
           顺手追加——追加是资源决定，只能由人做。
        2. **追加不是"再开一轮"**。载荷里带 `budgetTopUp{stoppedTurnId, requestedBy,
           requests, wallClockMs}`，`stoppedTurnId` 就是**这一轮**在 Harness 里的回合 id
           （`view.turn_id`，不是产品侧那个 nonce）。能不能给、给多少由 Harness 按它自己
           的 durable 记录判（一次一轮）；引擎明确不适用的 token 追加不展示入口。
        3. **被拒不许记成已追加**。只有 `_dispatch` 返回 True（提交被受理）才记下这次
           追加；被拒时把 Harness 的理由上状态行，并保持"没追加过"。
        """
        offer = self._top_up_offer()
        last = self._last
        if (offer is None or not last or self.turn is not None or self.panel._busy
                or self.panel.preparing_attachments()):
            # 没有可追加的一轮 / 上一轮还在跑：一个回合都不提交（叠第二个回合是另一种故障）。
            return False
        origin = self._last_origin or self._context_token()
        if not self._recovery_action_matches(origin):
            return False      # 这张预算卡属于已经切走/正在切走的上下文
        if self._recovery_submit_blocked():
            return False
        recovery = context_mod.continuation_text(self.last_view)
        context = context_mod.build(
            self.panel.config,
            session=self.panel.session,
            history=session_view.model_history(self.panel.config, self.panel.session),
            user_text=last["user_text"],
            original_user_text=last.get("original_user_text"),
            display_text=last["display_text"],
            recovery_text=recovery,
            **self._plan_context_args(last.get('approved_plan')),
        )
        # 追加预算的上下文里没有新的图片：上一轮的图片事实不能拿来当这一轮的。
        self._forget_image_facts()
        self.panel._add_bubble(ROLE_ASSISTANT).set_state(STATE_STREAMING)
        ticket = self._begin_dispatch_ticket(uuid.uuid4().hex, origin)
        self.panel._set_state("正在接着做…", kind=STATE_BUSY)
        self.panel._set_busy(True)
        self._drop_recovery_card()
        self._drop_reconcile_card()
        accepted = self._dispatch(
            context, last["display_text"],
            approved_plan=last.get('approved_plan'),
            recovery_text=recovery,
            nonce_suffix=f":topup{self._retry_count + 1}",
            budget_top_up=top_up_mod.ask_payload(offer),
            context_origin=origin, turn_id=ticket.turn_id, ticket=ticket,
        )
        if not accepted:
            return False
        self._top_up = top_up_mod.record(
            self._top_up, offer.stopped_turn_id, offer.requests, offer.wall_clock_ms)
        line = top_up_mod.granted_line(self._top_up)
        self.panel._set_state(
            f"{line} · 正在接着做…",
            kind=STATE_BUSY,
            tooltip=offer.detail)
        card = self._top_up_card
        if card is not None:
            card.settle(line)
        return True

    def _show_budget_top_up_card(self, view) -> None:
        """预算耗尽的那一轮：把页内那张"再给一次"的卡摆出来（不是弹窗）。"""
        offer = top_up_mod.offer(view, self._top_up)
        if offer is None:
            stale, self._top_up_card = self._top_up_card, None
            if stale is not None:
                stale.setParent(None)
                stale.deleteLater()
            return
        current = self._top_up_card
        if (current is not None and current.action_button.text() == offer.action_text
                and current.title_label.text() == offer.title and current.detail_label.text() == offer.detail):
            current.setVisible(True)
            return
        self._drop_budget_top_up_card()
        token = self._context_token()
        card = BudgetTopUpCard(
            self.panel.conversation_body,
            offer=offer,
            on_top_up=self._bound_action(self.grant_budget_top_up, token),
            # 「不加预算，新开一轮」是新开一条普通回合：不能复用「继续」的目标分支，
            # 否则它会再撞一次已经耗尽的续作额度（同一个预算理由必然被拒）。
            on_keep=self._bound_action(self.keep_without_budget, token),
        )
        self.panel.conversation_layout.insertWidget(
            self.panel.conversation_layout.count() - 1, card)
        self._top_up_card = card
        self.panel._sync_empty_state()
        # 与恢复卡同一条纪律：终态之后不强拽用户回底部（他可能正在读这一轮的正文）。
        self.panel._scroll_to_bottom(force=False)

    def _drop_budget_top_up_card(self) -> None:
        card, self._top_up_card = self._top_up_card, None
        if card is None:
            return
        card.setParent(None)
        card.deleteLater()

    def _note_top_up_turn(self, view) -> None:
        """把"追加花在哪一轮上"补进记录（第一条视图到达时一次）。

        为什么要记：这一轮再耗尽时，入口必须**不再**出现（一次只追加一次）。判据是
        "这条链已经追加过"，而链上的第二轮就是追加花掉的那一轮——它的 id 只有视图到达
        之后才知道（Harness 生成的，不是产品侧那个 nonce）。
        """
        if self._top_up is None or view is None:
            return
        turn_id = str(getattr(view, "turn_id", "") or "")
        if not turn_id:
            return
        self._top_up = top_up_mod.attach_turn(self._top_up, turn_id)

    # ------------------------------------------------------------ 投影回调
    def _view_belongs_elsewhere(self, view) -> bool:
        """这一帧是不是**别的会话或旧分支**的迟到视图（必须丢掉）。

        两种迟到都在这里挡：撤回之后旧分支上的回合会继续发终态/正文（R2a），切到 B 之后
        A 会话上还没走完的回合也会继续发（复审 P1-1）。它们都属于**审计面**，不许再写进
        当前会话/分支的气泡与状态行。

        判据是 **(会话, 分支) 与"现在该用的那一个"逐维比**：
        * **会话不同 ⇒ 无条件丢弃**（分支空不空都一样，默认分支也是别人家的）；
        * 会话相同再看分支：**已受理回合**的线上分支优先（服务端当前头），没有
          在途回合才看登记表里的撤回记录。登记表可能落后（撤回写盘失败后重启），
          本地提示不许否决引擎已经受理的分支。
        """
        branch = str(getattr(view, "branch_id", "") or "")
        session = str(getattr(view, "session_id", "") or "")
        current_session = str(self.harness_session_id() or "")
        if session != current_session:
            if not session or not current_session:
                # 任一侧缺会话身份 ⇒ **核不准就不猜**：宁可丢一帧，也不写进当前气泡。
                log.info("迟到视图的会话身份核不准（%r vs %r）：按不猜处理，丢弃",
                         session, current_session)
            return True
        if not branch:
            return False
        try:
            current = self._selected_branch(current_session)
        except Exception:  # noqa: BLE001 - 分支未知时不能认领迟到帧
            return True
        return bool(current) and branch != current

    def _selected_branch(self, session):
        from . import message_recall

        identity = getattr(self.turn, 'identity', None)
        accepted = ''
        if getattr(identity, 'session_id', '') == session:
            accepted = getattr(identity, 'branch_id', '')
            recalled = getattr(self, '_recalled_branch', ())
            if (recalled and len(recalled) == 3
                    and recalled[0] == session
                    and recalled[1] == wire_turn_id(self.turn)
                    and recalled[2]):
                accepted = recalled[2]
        return message_recall.attribution_branch(self.panel.config, session, accepted)

    def composer_owner(self):
        from .turn_queue import ComposerOwner

        if session_mod.engine_mode(self.panel.config) == session_mod.ENGINE_OFF:
            return ComposerOwner(self.panel._current_session_id())
        session = self.harness_session_id()
        from . import message_recall

        try:
            branch = self._selected_branch(session)
        except message_recall.BranchRegistryError:
            return ComposerOwner(session)
        return ComposerOwner(session, branch or session_mod.BRANCH_DEFAULT)

    def _adopt_editor_head(self, assistant, identity):
        panel = self.panel
        owner = self.composer_owner()
        store = panel._draft_store()
        if owner.session_id != identity.session_id:
            raise harness_client_mod.SubmitNotSent('会话已切换')
        if store is not None and store.branch_id == identity.branch_id:
            if not owner.matches(identity):
                assistant._adopt_accepted_head(identity)
            return False
        if store is not None and not panel._stash_draft():
            raise harness_client_mod.SubmitNotSent('旧分支草稿无法保存，请先保留输入')
        assistant._adopt_accepted_head(identity)
        panel._composer_epoch += 1
        panel._session_generation = getattr(panel, "_session_generation", 0) + 1
        panel._restore_draft()
        panel._sync_queue_strip()
        return True

    def _panel_destroyed(self) -> bool:
        if isValid(self.panel):
            return False
        log.debug("丢弃助手面板销毁后到达的 Harness 界面回调")
        return True

    def _owns_terminal_ui(self, view) -> bool:
        turn = self.turn
        terminal_id = _terminal_turn_id(view)
        if turn is None:
            previous = self.last_view
            if previous is None:
                return True
            previous_id = _terminal_turn_id(previous)
            if terminal_id == previous_id:
                return True
            return (getattr(view, "turn_generation", -1) > getattr(previous, "turn_generation", -1))
        active_id = turn_identity(turn)[1]
        if active_id:
            return terminal_id == active_id
        owns = getattr(turn, "_own_terminal", None)
        return owns(view) if owns is not None else not terminal_id

    def on_view(self, view) -> None:
        """投影变化 → 气泡（正文/思考/工具行）、任务进展与审批卡（GUI 线程）。"""
        if view is None or self._panel_destroyed():
            return
        if self._view_belongs_elsewhere(view):
            return
        if getattr(view, "terminal_state", "") and not self._owns_terminal_ui(view):
            self._note_memory_terminal(view)
            return
        if not self._permits_history_view(view):
            return
        panel = self.panel
        bubble = panel._active_bubble()
        if bubble is not None:
            text = view.answer_text
            if text.startswith(self.text) and len(text) > len(self.text):
                bubble.append_text(text[len(self.text):])
            elif text != self.text:
                # durable 重建后的正文：整段替换（不把草稿与权威正文拼在一起）。
                bubble.set_content(text)
            self.text = text
            reasoning = view.reasoning
            if reasoning.startswith(self.reasoning) and reasoning:
                delta = reasoning[len(self.reasoning):]
                if delta:
                    bubble.thinking.append_reasoning(delta)
            self.reasoning = reasoning
            if reasoning:
                # 默认收起；用户亲手展开过的那一块由 `settle_thinking` 保持展开。
                bubble.settle_thinking()
            # H0-F09/X5：工具行按 `(turnId, operationId)` **原地推进**同一张卡。
            # 修前这里是"按拼接串去重、状态变化追加新行"：同一次调用的开始与结果是两行，
            # 两次真调用只要工具名与目标逐字相同就会被合并成一行（Lane PR 把身份化做进了
            # `cards.StepBar.upsert_tool`，生产链路差的就是这一行接线）。
            for row in view.tools:
                bubble.upsert_tool(row, read_output=self._read_tool_output)
            panel._scroll_to_bottom(force=False)
        if view.note:
            panel._note_turn_job(view.note)
        # 追加花在哪一轮上：视图一到就记（不是等到再耗尽才记，那时已经晚了）。
        self._note_top_up_turn(view)
        if self._question_cards and not getattr(view, "terminal_state", ""):
            self._note_question_wait()
        self._sync_activity(view)
        self._sync_approval_card(view)
        self._sync_task_tree(view)
        self._note_background_hint(view)

    def _note_background_hint(self, view) -> None:
        """帧到达：**这一帧带来了新的 `exec.start` 事实**时才读一次列表（零轮询）。

        为什么需要这条接线：`refresh_background_services` 原来只在「回合结束 / 翻开助手页 /
        点完动作」三处调，而回合进行中面板上根本没有这一栏——`ExecStart::on_turn_end`
        （`crates/pet-tools/src/background.rs`）会先停掉 turn-owned 的进程，所以
        「回合结束再读」那一刻按钮已经没用了，用户只能在回合结束**之前**点保留，而那时
        它还没上屏。

        限流是**事件级**的，不是时间窗：判据是"这条 `exec.start` 的 `operationId` 这一轮
        见过没有"。所以每次 `exec.start` 至多换一次 `background.list`（本地 RPC、零模型
        请求）；没有 `exec.start` 的帧一次都不读。失败/被拒的 `exec.start` 也会读一次——
        一次空列表只是让那一栏整块收起，比"漏掉真在跑的服务"便宜得多。

        在飞时不记账（`refresh_background_services` 返回 False）：那一刻的读取已经会让
        真值上屏，下一次帧再判；真到回合结束还没补上，终态那次刷新兜底。
        """
        if view is None:
            return
        turn_id = str(getattr(view, "turn_id", "") or "")
        if turn_id != self._background_ops_turn:
            self._background_ops_turn = turn_id
            self._background_ops = set()
        fresh = []
        for row in tuple(getattr(view, "tools", ()) or ()):
            if str(getattr(row, "tool_name", "") or "") not in BACKGROUND_SERVICE_TOOLS:
                continue
            key = (turn_id, str(getattr(row, "operation_id", "") or ""))
            if key in self._background_ops:
                continue
            fresh.append(key)
        if not fresh:
            return
        self._background_ops.update(fresh)
        if not self.refresh_background_services():
            # 一次在飞：这一次的列表读取已经在路上了（同一份真值），下一帧再判。
            self._background_ops.difference_update(fresh)

    def _sync_activity(self, view) -> None:
        """把投影这一刻的 `note` 写进**面板状态行**（P1-3 缺口 1）。

        修前这一段只有 `_note_turn_job`（任务记录抽屉），主界面整个回合停在
        「正在处理… · Harness」——用户在面板上看不到它现在在读哪个文件、跑哪条命令，
        得去抽屉里翻。投影其实早就算好了（`harness_projection.tool_running_note`），
        差的只是这一行接线。

        三条纪律：① 只写投影**真实给出**的 note，一个阶段词都不编——note 空着就一个字都
        不动，屏上留着的正是发送那一刻那句兜底（`BUSY_STATE_TEXT`），于是"没有具体动作"
        时看到的是兜底、不是上一刻那个动作；② 变了才写（同一份 note 每帧重写会把状态行
        连同它下方的问题行刷一遍，而用户看到一个字都没变）；③ 终态不写——那一刻的结论行
        由 `on_terminal` 落，运行期这一层不许抢在它前面说话。

        去重键带上 `turn_id`：第二轮重跑同一个动作（note 逐字相同）也必须重新写上屏，
        所以"说过没有"只能按回合算，跨轮比较会把新回合的第一次动作吞掉。

        等待回答时保留状态行的「等你回答」，不让工具活动盖过它；相对时限只在提问卡内显示。
        """
        note = str(getattr(view, "note", "") or "")
        key = (str(getattr(view, "turn_id", "") or ""), note)
        if not note or key == self._note_key:
            return
        if self.pending_question() is not None:
            return
        self._note_key = key
        if getattr(view, "terminal_state", ""):
            return
        shown, tooltip = state_row_mod.activity_state(note)
        self.panel._set_state(shown, kind=STATE_BUSY, tooltip=tooltip)

    def _read_tool_output(self, digest: str, *, offset: int = 0, max_bytes: int = 8192):
        """工具结果的完整输出读口（`blob.read` 一页，H0-B19）。

        作用域由服务端判：只认已被事件引用的摘要，跨 profile 直接拒。所以这里不需要
        （也不许）自己再造一套"这一份能不能看"的判据。读失败原样抛给调用方。
        """
        assistant = self.assistant()
        if assistant is None:
            raise RuntimeError("执行引擎无法连接")
        return assistant.client().read_blob(
            digest, offset=int(offset), max_bytes=int(max_bytes)).text

    def plan_items(self):
        """底栏待办清单的条目：本分支日志里最后一次 `plan.update` 的输出（X12）。

        返回 ``None`` ＝ 这个分支里还没有计划（**不是**"读不出来"）；读不出来时投影
        给的是带 ``error`` 的快照，这里同样如实返回给控件一个有错的对象也没意义，
        所以调用方只按"有没有条目"画，而"读不成"这件事由 `plan_snapshot()` 说得清。
        形状换成旧待办控件的三值词表（`PlanSnapshot.as_todo_items`）。
        """
        snapshot = self.plan_snapshot()
        if snapshot is None or not snapshot.ok:
            return None
        return snapshot.as_todo_items()

    def plan_snapshot(self):
        """本分支日志里最后一次 `plan.update` 的输出 → 计划快照（X12）。

        计划只有一份事实：模型写下它那一次工具结果的输出字节。它由投影从 canonical
        事件里折出来（`HarnessProjection.plan_snapshot`），读口是 `blob.read`（作用域由
        服务端判）。所以这里既不读磁盘账本，也不自己判"这一份能不能看"。

        **读不成是可见问题**（H0-W5b②）：`PlanSnapshot.error` 早就把原因说清楚了，但
        修前它没有出口——`plan_items()` 返回 None 让底栏清单收起，与"这个分支还没有
        计划"完全一样。所以这里顺手把"有一份计划、读不出来"挂上常显问题行。
        """
        snapshot, error = self._plan_snapshot_checked()
        self._note_plan_unreadable(error)
        return snapshot

    def _plan_snapshot_checked(self):
        """→ `(快照, 读不成的原因)`；原因空串 = 要么读成了，要么本来就没有计划。

        三种结局严格分开（W3A §③-7 的登记）：
        `last_view is None` / 投影给 `None` = 这一分支没有计划；投影抛异常或给出带
        `error` 的快照 = **有记录但读不成**，那是一条要说出来的事实。
        """
        view = self.last_view
        if view is None:
            return None, ""
        # `last_view` 的三条赋值路径里既有活投影也有快照（`harness_lane.py::HarnessLane.send_text` 给的就是
        # `HarnessProjection(...).snapshot()`）。活投影有 `plan_snapshot`，快照把同一个
        # 读取器放在 `plan_reader` 上；两者都没有才是"这一分支没有计划"，不是"读不成"。
        reader = getattr(view, "plan_snapshot", None) or getattr(view, "plan_reader", None)
        if reader is None:
            return None, ""
        try:
            snapshot = reader(self._read_tool_output)
        except Exception as error:  # noqa: BLE001 - 计划段是旁路，但失败必须看得见
            log.warning("计划快照读不出来，本回合不注入计划", exc_info=True)
            return None, f"计划快照读不出来（{type(error).__name__}）：{error}"
        if snapshot is None:
            return None, ""
        if not getattr(snapshot, "ok", False):
            return snapshot, str(getattr(snapshot, "error", "") or "这条计划记录读不成快照")
        return snapshot, ""

    def _note_plan_unreadable(self, error: str) -> None:
        """读不成 → 常显问题行；读成了/没有计划 → 撤掉自己那一条。

        键只撤自己那一条：附件、审批、连接故障的几条事实各归各的（A6 的键表纪律）。
        """
        from .problem_notice import PROBLEM_PLAN_UNREADABLE

        detail = str(error or "").strip()
        if not detail:
            self.panel._clear_problem(PROBLEM_PLAN_UNREADABLE)
            return
        # 原因写进**可见**那一行（诊断要能直接读），完整理由同时挂 tooltip。
        self.panel._set_problem(
            PROBLEM_PLAN_UNREADABLE,
            "本分支有一份计划，但这次读不出来（底栏清单已收起，不代表没有计划）："
            f"{detail}",
            detail=detail)

    def _plan_context_args(self, approved_plan=None):
        """在 GUI 线程固定投影和线上归属，装配线程只用本地会话定位计划文件。"""
        if approved_plan is not None:
            return dict(plan_owner=self.composer_owner(),
                        plan_mode_text=plan_mode_mod.render_for_prompt(approved_plan, harness=True))
        view = self.last_view
        plan = self._plan_for_context()
        state = self.panel.plan_state()
        owner = self.composer_owner() if plan is not None else None
        if plan is not None and getattr(view, 'branch_id', '') and not owner.matches(view):
            plan = None
        return dict(plan=plan, plan_owner=owner, plan_mode_text=plan_mode_mod.harness_instruction(state))

    def _plan_for_context(self):
        """本分支日志里最后一次 `plan.update` 的输出 → 计划快照（X12）。

        计划只有一份事实：模型写下它那一次工具结果的输出字节。它由投影从 canonical
        事件里折出来（`HarnessProjection.plan_snapshot`），读口是 `blob.read`（作用域由
        服务端判）。所以这里既不读磁盘账本，也不自己判"这一份能不能看"。
        """
        return self.plan_snapshot()

    def _release_terminal(self, view, mirror, *, recalled=False, release_busy=True) -> None:
        panel = self.panel
        self._drop_approval_card()
        self.unwatch_questions()
        self._conclude_question_cards()
        self.turn = None
        self.last_view = None if recalled else view
        sessions_mod.note_session(
            panel.config, self.harness_session_id(),
            terminal=view.terminal_state, state=sessions_mod.STATE_IDLE, turns=1,
            workspace=str(getattr(self._assistant, "workspace", "") or panel.live_harness_workspace()),
        )
        self.text = ""
        self.reasoning = ""
        panel._active_request_id = None
        if not recalled:
            self._note_top_up_turn(view)
        panel._mirror_publish(mirror)
        if release_busy:
            panel._set_busy(False, rail_async=True)

    def _settle_recalled_turn(self, view) -> None:
        """fork 后只释放仍由原轮持有的运行状态，旧投影不能成为新分支的 last_view。"""
        panel = self.panel
        session, wire = turn_identity(self.turn)
        if (not wire or self._recalled_branch[:2] != (session, wire)
                or session != self.harness_session_id() or getattr(view, 'session_id', '') != session
                or getattr(view, 'branch_id', '') != self.turn.identity.branch_id
                or not self._owns_terminal_ui(view) or not getattr(view, 'terminal_state', '')
                or panel._active_request_id != self.turn.turn_id):
            return
        self._note_memory_terminal(view)
        panel.hold_queue()
        panel._drop_pending_plan_start()
        panel._settle_turn_job(view.job_view()['status'])
        panel._set_state('')
        self._release_terminal(view, MIRROR_STOPPED, recalled=True)

    def on_terminal(self, view) -> None:
        """终态：气泡收口 + 任务结算 + 失败/预算给重试或继续（全部来自同一份投影）。"""
        self._maybe_retire_relays(view)
        if view is None or self._panel_destroyed():
            return
        if self._view_belongs_elsewhere(view):
            self._settle_recalled_turn(view)
            return
        if not self._owns_terminal_ui(view):
            self._note_memory_terminal(view)
            return
        panel = self.panel
        owner_ticket = delivery_context.capture_owner(panel, self)

        def owner_current() -> bool:
            return delivery_context.owner_matches(
                owner_ticket, panel, self, allow_closed=True)
        # 真终态到了：此前那条"连接中断/等不到终态"的故障不再成立（H0-F06）。
        if self.fault is not None:
            self._clear_need_confirm()
        self.fault = None
        panel._clear_problem(PROBLEM_FAULT)
        # 这一轮结束了：**只**结束自己那一轮（旧终态不碰新的），再通知本面板那一页
        # 一次——它开着才重画（重画才读库），关着就等下次打开。
        self._note_memory_terminal(view)
        job = view.job_view()
        bubble = panel._active_bubble()
        # _release_terminal 会摘掉 turn，只在这里留本地归属，清 busy 后才读账。
        usage_client = getattr(self._assistant, '_client', None)
        usage_identity = self._background_local_identity(view.session_id, client=usage_client)
        usage_generation = self._usage_generation()
        # 模型额度：这一次接线上"补了/裁了什么"的事实（`HarnessAssistant.model_limits`）。
        # 读这一格而不是解析 argv——那份数字只有一处出处（`harness_session`）。这里不调
        # `self.assistant()`：终态不该为一个只用来读一格事实的东西再懒建一次接线。
        limits = getattr(self._assistant, "model_limits", None) or {}
        if bubble is not None:
            verb = bubble_terminal_verb(view)
            if verb == "stopped":
                bubble.stopped()
            elif verb == "inconclusive":
                # 没人判过：节点说「未判定」、结论行写终态自己那句（只写一次）。
                code = (view.reason_codes or ("",))[0]
                bubble.inconclusive(report_mod.headline_for(code) or view.summary,
                                    view.summary_detail, state=view.summary)
            elif verb == "conclude":
                bubble.conclude(view.summary, view.summary_detail)
            elif verb == "fail":
                bubble.fail(job["error"] or view.summary or "这一轮没有做成")
            else:
                bubble.finish(view.answer_text)
            # 模型额度立即可见，用量明细稍后补到同一格气泡。
            detail = report_mod.model_limit_detail(limits)
            if detail:
                bubble.setToolTip(detail)
        if view.terminal_state == "cancelled":
            outcome = "cancelled"
            mirror = MIRROR_STOPPED
            # W9-UX：这一轮是停下来的 → 回合队列保留但**不自动派发**（停止优先于队列）。
            panel.hold_queue()
            # 引擎侧取消（不经过 `stop_message`）同样撤掉待派发的批准：收口那一拍
            # `_set_busy(False)` 之前槽位必须已经是空的。
            drop = getattr(panel, "_drop_pending_plan_start", None)
            if drop is not None:
                drop()
        elif job["status"] == jobs_mod.STATUS_DELIVERED_UNVERIFIED:
            # 第五态（W30-N07）：结算成 job 自己的**中性终止**状态——不是 `done`、也不是
            # `failed`。漏掉这一支就会落到下面的 `else`，把"已答复、未核验"记成失败。
            #
            # 桌宠那一层没有这一档（`assistant_mirror.MIRROR_STATES` 是闭集，本批不改
            # 那里），而庆祝（完成）与垂头（失败）都会说假话；`MIRROR_STOPPED` 在映射表
            # 里就是 `KIND_IDLE`——"撤掉正在播的动作、回待机，不庆祝也不垂头"。这是
            # 现有素材里唯一不说假话的那一格。
            outcome = jobs_mod.STATUS_DELIVERED_UNVERIFIED
            mirror = MIRROR_STOPPED
        elif job["status"] == jobs_mod.STATUS_DONE:
            outcome = "done"
            mirror = MIRROR_DONE
        else:
            outcome = "failed"
            mirror = MIRROR_FAILED
        conclusion = self._conclusion(view, outcome)
        self._note_pending_items(view)
        # F04：这一轮要是"装不下"，图片确定没送出——终态给了这条事实就得改口。
        codes = tuple(str(code or "") for code in (view.reason_codes or ()))
        if reason_mod.REASON_CONTEXT_OVERFLOW in codes:
            self._note_image_outcome(submitted=True, over_budget=True)
        panel._settle_turn_job(outcome, summary=conclusion, error=job["error"])
        # L1 产品侧：回合结束是"后台服务状态变了"的唯一确定时刻（本轮的可能刚被停、
        # 用户保留过的仍在跑）。**读一次**，不轮询。
        self.refresh_background_services()
        if not owner_current():
            return
        self._release_terminal(view, mirror, release_busy=False)
        if not owner_current():
            return
        # 先显示结论与模型额度。用量回执只能补充仍由这一轮持有的状态行。
        # 第五终态（`delivered_unverified`）：正文就是答复，这一行**什么都不说**——
        # 内核词汇不上用户屏。用量已经在输入框下面那行小字里（用户口径：
        # `本对话 12k tokens`），在这里再报一遍就是同一件事说两个地方。
        # 整行收起，高度还给内容。
        silent_state = outcome == jobs_mod.STATUS_DELIVERED_UNVERIFIED
        state = "" if silent_state else (conclusion or "完成")
        # 额度那一句**留着**：它说的是"你要的输出上限被裁了"，是一条可得可查的事实，
        # 不是对结果的评价。吞掉它就等于让用户以为自己拿到的是满额。
        limit_line = report_mod.model_limit_state(limits)
        blocked_top_up = top_up_mod.blocked_text(getattr(view, "token_top_up_block", None))
        # W9-UX §3.10：配色档也由投影给（`summary_kind`）——「没人判过」是中性档，
        # 面板不再从原因码自己推一遍（推一遍就是第二个真相）。
        state_detail = str(getattr(view, "summary_detail", "") or "")
        panel._set_state(
            # 追加过就带上「本轮已追加 1 次：+N 请求」（D3 第③条：这一句必须如实出现在
            # 状态行上）。没追加过时 `with_top_up` 原样返回，这一行与改造前逐字相同。
            state_row_mod.with_top_up(
                " · ".join(part for part in (state, blocked_top_up, limit_line) if part),
                self._top_up),
            kind=str(getattr(view, "summary_kind", "") or ""),
            tooltip=state_detail)
        if state_detail and view.terminal_state == projection_mod.TERMINAL_BUDGET:
            panel.state_label.setToolTip(state_detail)
        self._start_turn_usage(view, usage_client, usage_identity, usage_generation, bubble, silent_state)
        self._show_recovery_card(view)
        # H0-W76 ④：把 harness 交出来的计划稿交给产品状态机，并刷一次计划 UI——
        # 默认引擎上"计划卡始终不出现"就是从这一格断的（没有 `submit_plan` 工具，
        # 却没有第二条把计划交上去的路）。
        self._adopt_harness_plan(view.turn_id, expects_plan=self._turn_wrote_plan(view))
        # 转向 = 改写计划：这一轮被转向过的话，旧步骤必须被作废或改写——没改写就当场
        # 说出来（`steer_cancel` R3：两套产物并存的根在这里）。
        self._settle_steer_plan(view)
        # 排队（`deferred`）的插话在这一拍必须落成已送达/未送达：回合都结束了还挂着
        # "排队"，用户就永远不知道那句话进没进（Astra §4 的终态核对）。
        self._settle_steer_deliveries(view)
        if not owner_current():
            return
        was_busy = bool(getattr(panel, "_busy", False))
        panel._set_busy(False, rail_async=True)
        if not was_busy:
            session_rail_refresh.refresh_after_terminal(panel, self, owner_ticket)
        if not owner_current():
            return
        panel._scroll_to_bottom_soon()
        if not owner_current():
            return
        # 记忆页唯一的一次通知：这一轮结束了，**本面板**那一页开着才重画（重画才读库）。
        self._refresh_memory_page()
        if not owner_current():
            return
        panel._notify_harness_terminal(view)
        if not owner_current():
            return
        panel.goal_autocontinue.terminal(self, view)

    @staticmethod
    def _turn_wrote_plan(view) -> bool:
        """本轮的展示窗口里有没有 `plan.update`（`ToolRow.tool_name`）。

        这是"要不要采纳、丢了要不要报"的唯一终态证据：**没有这一行 = 这一轮本来没写
        计划**，普通计划模式回合完全可以只调研不改计划，那不该报错（F2 的假警报就是
        把"没有"读成了"丢了"）。反过来，有这一行而投影里那份仍是别的回合，才是真丢失。

        边界：`view.tools` 是**展示窗口**（最近 `MAX_TOOL_ROWS` 行），一轮里工具多到把
        `plan.update` 挤出窗口时这里会给 False——那种情形下 adopt 仍然按"投影里最新一份
        的 `turn_id` 是不是本轮"判，认得出就照常采纳；只有"挤出了窗口 ∧ 投影也丢了"
        才会退回静默跳过（修前的行为），不制造假警报。
        """
        turn_id = str(getattr(view, "turn_id", "") or "")
        for row in (getattr(view, "tools", ()) or ()):
            if str(getattr(row, "tool_name", "") or "") != projection_mod.PLAN_TOOL:
                continue
            owner = str(getattr(row, "turn_id", "") or "")
            if not turn_id or not owner or owner == turn_id:
                return True
        return False

    def _adopt_harness_plan(self, turn_id: str = "", *, expects_plan: bool = False,
                            _retry: bool = True) -> None:
        """把本轮的 `plan.update` 交给产品状态机，不重交分支历史里的旧计划。

        三种结局必须分开（`expects_plan` 由终态给出：本轮的 `view.tools` 里有没有
        `plan.update`，见 :meth:`_turn_wrote_plan`）：

        * `expects_plan is False` —— **本轮本来没写计划**（分支里没有计划，或最新一份还是
          上一轮的）：不重读、不挂新的问题行，并且把**上一轮**留下的那条问题行收掉——它
          说的是上一轮的事，本轮一个字都没写过计划，常驻在屏上就是"常显问题行"；
        * `expects_plan is True` —— 本轮确实写了，投影里那份却仍是别的回合：终态那一拍剩下
          的 `changed` 帧正是在同一个事件循环里折进投影的，所以先排**一拍零延时重读**；
          重读仍认不出本轮才 WARNING + 常显问题行（真实丢失必须看得见）；
        默认 `expects_plan=False` 就是"没有证据就不指控"：只有终态（
        :meth:`_turn_wrote_plan`）说本轮写过计划时才会重读与报警，调用方不该靠猜。
        生产调用点只有一个（`on_terminal`），它必须把这个事实传进来。

        这条函数**永不抛**：它跑在 `on_terminal` 的尾部之前，一次读盘/读状态的异常不许把
        终态收口（`refresh_sessions` / 记忆页 / `goal_autocontinue.terminal`）一起打断（F4）。
        已关闭的接线连入口都不进：`close()` 之前排进去的那一拍重读必须变成空操作（F3）。
        """
        panel = self.panel
        #: 走到"真的要把这份计划交给状态机"那一步没有：失败要不要报，取决于它。
        #: 卡在"投影还没认领本轮"那一关时只有终态证据能说话（F2）；一旦开始采纳，任何
        #: 失败（例如状态机拒了凭据步骤）都是**已经发生的事实**，必须照样说出来。
        adopting = False
        try:
            if getattr(self, "_closed", False):
                return
            if not expects_plan:
                # 没有 `plan.update` 证据的回合：上一轮那条「计划没能上卡」到此为止。
                # 只在**没有证据**时收口——终态说本轮写过计划（`expects_plan=True`）时，
                # 下面照旧"重读一次、仍认不出才报"，真丢失一个字都不许被这条洗掉。
                clear = getattr(panel, "_clear_problem", None)
                if clear is not None:
                    clear(PROBLEM_PLAN_ADOPT)
            session_id = panel._current_session_id()
            if not session_id or panel.plan_state() not in (
                    plan_mode_mod.STATE_PLANNING, plan_mode_mod.STATE_AWAITING_APPROVAL):
                return
            snapshot = self.plan_snapshot()
            owner = str(getattr(snapshot, "turn_id", "") or "")
            if turn_id and owner != turn_id:
                self._plan_not_this_turn(panel, turn_id, owner,
                                         expects_plan=expects_plan, retry=_retry)
                return
            steps = [str(getattr(item, "text", "") or "").strip()
                     for item in (getattr(snapshot, "items", ()) or ())]
            steps = [step for step in steps if step]
            if not steps:
                return
            # 界由引擎声明（`plan.update` 答案里的 `limits`）：原样交给状态机，产品不另存
            # 一份数字。旧引擎没声明时这里是 `None`——不猜、也不拿表单的 12/120 顶替。
            adopting = True
            plan_mode_mod.submit(panel.config, session_id, steps, editing=False,
                                 limits=getattr(snapshot, "limits", None))
        except Exception as error:  # noqa: BLE001 - 旁路：失败不许打断终态收口
            log.warning("Harness 计划稿没有交给状态机（本轮计划卡不出现）", exc_info=True)
            if adopting or expects_plan:
                report = getattr(panel, "_set_problem", None)
                if report is not None:
                    report(PROBLEM_PLAN_ADOPT, "这一轮的计划没能上卡。",
                           detail=str(error) or type(error).__name__)
        else:
            clear = getattr(panel, "_clear_problem", None)
            if clear is not None:
                clear(PROBLEM_PLAN_ADOPT)
        try:
            panel._refresh_plan_ui()
        except Exception:  # noqa: BLE001 - 界面刷不动不该影响终态收口
            log.debug("计划 UI 刷新失败（已忽略）", exc_info=True)

    def _plan_not_this_turn(self, panel, turn_id: str, owner: str, *,
                            expects_plan: bool, retry: bool) -> None:
        """本轮的 `plan.update` 还没被投影认领：按有没有终态证据决定"沉默 / 重读 / 报出来"。

        重读是**一拍零延时**的排队重跑（不是定时轮询，也不改任何状态）。已关闭的接线
        既不重读也不报：那一刻谁也不会再画这张卡（F3）。
        """
        if getattr(self, "_closed", False):
            return
        if expects_plan is False:
            return
        if retry:
            QTimer.singleShot(
                0, panel,
                lambda: self._adopt_harness_plan(
                    turn_id, expects_plan=expects_plan, _retry=False))
            return
        # 到这里只剩"终态说本轮写过计划"这一种：那是真丢失，必须看得见。
        log.warning("本轮的计划稿没进投影（本轮 %s / 最新是 %s），这一轮的计划没有上卡",
                    turn_id or "（未声明）", owner or "（没有计划）")
        report = getattr(panel, "_set_problem", None)
        if report is not None:
            report(PROBLEM_PLAN_ADOPT, "这一轮的计划没能上卡。",
                   detail=f"投影里还没有本轮的 plan.update（最新是 {owner or '没有'}）")

    def _note_pending_items(self, view) -> None:
        """按投影原因解释待处理项。没有待处理项时，让答复自然收尾。"""
        from .problem_notice import PROBLEM_VERIFICATION

        items = tuple(str(item) for item in (getattr(view, "pending_items", ()) or ())
                      if str(item or "").strip())
        if not items:
            self.panel._clear_problem(PROBLEM_VERIFICATION)
            return
        reasons = tuple(dict(entry) for entry in (getattr(view, "harness_reason_codes", ()) or ()))
        codes = {entry.get("code") for entry in reasons}
        if codes.intersection({"delivered_without_criteria", "verification_inconclusive"}):
            self.panel._clear_problem(PROBLEM_VERIFICATION)
            return
        notice = PENDING_ITEMS_NOTICE.format(count=len(items))
        detail = "\n".join(["待处理项：", *items])
        self.panel._set_problem(PROBLEM_VERIFICATION, notice, detail=detail)

    def _cancel_turn_usage(self):
        self._usage_ticket = None
        if self._usage_call is not None and isValid(self._usage_call):
            self._usage_call.cancel()

    def _usage_generation(self):
        return (self._context_token(), self.panel._turn_serial, self.panel._composer_epoch,
                getattr(self._history_pager, 'generation', None), self._recalled_branch)

    def _start_turn_usage(self, view, client, identity, generation, bubble, silent):
        if self._closed or self.last_view is not view or self.turn is not None:
            return
        self._usage_ticket = None
        turn_id = _terminal_turn_id(view)
        if (not turn_id or client is None or identity is None
                or _background_context(identity) != _background_context(view)
                or generation != self._usage_generation()):
            return
        try:
            if self._usage_call is None:
                self._usage_call = OffThreadCall(self.panel)
                self._usage_call.settled.connect(self._on_turn_usage)
            label = self.panel.state_label
            self._usage_ticket = _UsageTicket(
                client, identity, turn_id, generation, weakref.ref(bubble) if bubble is not None else None,
                label.text(), label.property('state'), label.toolTip(), silent)
            self._usage_call.start(partial(usage_mod.read_usage, client, identity, turn_id))
        except Exception:  # noqa: BLE001 - 用量旁路不能打断终态通知
            self._usage_ticket = None
            log.info('Harness 用量读取未启动', exc_info=True)

    def _on_turn_usage(self, usage, error, _token):
        ticket, self._usage_ticket = self._usage_ticket, None
        if not ticket or error or not usage or self._closed or self._panel_destroyed():
            return
        panel, view = self.panel, self.last_view
        if (self.turn is not None or panel._busy or panel._active_request_id is not None
                or ticket.generation != self._usage_generation()
                or ticket.client is not getattr(self._assistant, '_client', None)
                or ticket.turn_id != usage.get('turnId')
                or ticket.turn_id != _terminal_turn_id(view)
                or _background_context(ticket.identity) != _background_context(view)):
            return
        known = self._background_local_identity(ticket.identity.session_id)
        if known is not None and known != ticket.identity:
            return
        bubble = ticket.bubble() if ticket.bubble else None
        if bubble is not panel._active_bubble() or (bubble is not None and not isValid(bubble)):
            return
        line = usage_mod.summary_line(usage)
        if not line:
            return
        if bubble is not None:
            bubble.setToolTip('\n\n'.join(filter(None, (usage_mod.tooltip(usage), bubble.toolTip()))))
        label = panel.state_label
        if (not ticket.silent and label.text() == ticket.state
                and label.property('state') == ticket.kind and label.toolTip() == ticket.tooltip):
            panel._set_state(f'{ticket.state} · {line}', kind=ticket.kind, tooltip=ticket.tooltip)
            if ticket.tooltip and not ticket.kind:
                label.setToolTip(ticket.tooltip)

    def _conclusion(self, view, outcome: str) -> str:
        """终态那一条结论行的正文（状态行与任务中心共用同一句）。

        只有**做成**的产物档才追加核对口径：失败/停止照抄投影的说法，别人的失败原因
        不许被这一层改写。
        """
        summary = str(getattr(view, "summary", "") or "")
        if outcome == jobs_mod.STATUS_DELIVERED_UNVERIFIED:
            # Kimi Code 参考 §3.2：**助手正文就是字，没有状态行**。第五态原本把内核账本
            # 原样顶上状态行——「已答复，未独立核验。／· 1 次请求·输入 12k（缓存 1.9k）·
            # 输出 68 · 全部实测／这一轮没有独立判据判定过」——三行里没有一行是用户要的
            # 结论，而"没声明 verifySpec"是我们自己的机制事实。
            # 用量统一由输入框下方那行小字说（用户口径，两次点名）；这里退回空串。
            return ""
        if outcome != "done":
            return summary
        return conclusion_text(summary, artifacts=self._verify_mode ==
                               session_mod.VERIFY_MODE_ARTIFACTS)

    # ------------------------------------------------------------ 审批
    def _sync_approval_card(self, view) -> None:
        """待批 → 卡片；无待批请求 → 摘卡（已答复的卡留着当证据）。

        只在原本贴底时跟随，不用顶部横幅重复审批摘要。

        两处"留着"都是刻意的：① 没有待批了、但手里这张卡已经收尾 ⇒ 它是刚才那一下的
        回执，摘掉就等于零回执（见 `_on_approval_answered`）；② 服务端又列出同一条请求、
        而本地这张已经收尾 ⇒ **权威在服务端**，换一张能答的卡，不把用户锁在只读证据上。
        """
        from PySide6.QtWidgets import QSizePolicy

        pending = tuple(getattr(view, "pending_approvals", ()) or ())
        card = self._approval_card
        if not pending:
            if card is not None and (card.is_resolved() or card.is_pending()):
                self._clear_need_confirm()
                return
            self._drop_approval_card()
            self._clear_need_confirm()
            return
        request = pending[0]
        request_id = str(getattr(request, "request_id", "") or "")
        if card is not None and (request_id != card.request_id() or card.is_resolved()):
            if card.is_pending():
                self._approval_ticket = None
            self._unmount_decision("approval", card)
            card.deleteLater()
            card = None
        if card is None:
            card = ApprovalCard()
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            card.answered.connect(self._on_approval_answered)
            self._mount_decision("approval", card)
            self._approval_card = card
            self.panel._sync_empty_state()
            self._setup_approval_shortcut(request_id)
        card.show_request(request)
        # 来自子任务的审批与父回合自己的那条长得一样：按"允许"之前得知道是哪个
        # child 在问（同一个应答通道，不是第二套）。
        child_task = str(getattr(request, "child_task", "") or "")
        card.note_origin(f"来自子任务 {child_task}" if child_task else "")
        self.panel._scroll_to_bottom(force=False)

    def _setup_approval_shortcut(self, request_id: str) -> None:
        """Esc 拒绝当前审批——**作用域只到这张卡**，不是整个面板（终审 F3）。

        改前是 `QShortcut(Qt.Key_Escape, self.panel)`（窗口级）：不管焦点在辅助页的返回
        按钮、页内确认条还是输入法组合态，都会先被它吃掉、当成"拒绝"。注释写着"仅当审批
        卡片可见"，回调却只比 `requestId`。现在把快捷键挂到审批卡本身并收窄到卡片子树：
        只有焦点落在**这一张可见的卡**上时 Esc 才代表拒绝它。焦点在别处（输入区、坞滚动
        区、面板本身）时由面板 `keyPressEvent` 兜底，同样要求这张卡是**可见的活卡**。
        """
        self._clear_approval_shortcut()
        card = self._approval_card
        if card is None:
            return
        from PySide6.QtGui import QShortcut
        from PySide6.QtCore import Qt

        shortcut = QShortcut(Qt.Key.Key_Escape, card)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)

        def on_esc():
            if (self._approval_card is card and card.request_id() == request_id
                    and not card.is_resolved()):
                card._clicked("deny")

        shortcut.activated.connect(on_esc)
        self._approval_shortcut = shortcut

    def _clear_approval_shortcut(self) -> None:
        """清理审批卡作用域的 Esc 快捷键。"""
        if self._approval_shortcut is not None:
            self._approval_shortcut.setEnabled(False)
            self._approval_shortcut.deleteLater()
            self._approval_shortcut = None

    # ------------------------------------------------------------ 子任务（D1）
    def _sync_task_tree(self, view) -> None:
        """子任务行：**结构化行说得算**，durable 工具事实只做兜底与补充。

        每一次视图帧都会走到这里（含重连后的第一帧）。这一帧**不在 GUI 线程发 RPC**：
        先用已知的结构化行（后台读取上一次的答案）与这一帧的工具事实对齐，再把"要不要再
        问一次"交给 `_maybe_read_task_rows`。读不到不是"没有子任务"——缓存里那份照样说得算。
        """
        if view is None:
            return
        session = str(getattr(view, "session_id", "") or "")
        branch = str(getattr(view, "branch_id", "") or "")
        reset = False
        if session and session != self._task_read_session:
            # 切了会话：上一条会话派出去的读取迟到回来一条都不许写；坞里那几行属于
            # **另一个会话的回合**，身份也跟着换了，不能拿旧身份继续问（服务端会按
            # 所有权拒）。清掉身份记账，下一次读取只问新会话自己的回合。
            self._task_read_session = session
            reset = True
        if branch:
            if self._task_read_branch and branch != self._task_read_branch:
                # 同一线上会话 fork 到另一分支：旧分支的行、原父身份与列表缓存一条都不留，
                # 在飞的旧分支读取按代次作废；新分支从自己的身份重新读。
                reset = True
            self._task_read_branch = branch
        elif reset:
            self._task_read_branch = ""
        if reset:
            self._reset_task_state()
            self._invalidate_task_reads()
        self._task_view = view
        self._note_task_facts(self._task_tools(view))
        self._render_task_tree(view)
        self._maybe_read_task_rows(view)

    @staticmethod
    def _task_tools(view) -> tuple:
        """这一帧的工具行（`tools_all` 优先：历史页可能把当页之外的行也带上）。"""
        return tuple(getattr(view, "tools_all", ()) or getattr(view, "tools", ()) or ())

    def _reset_task_state(self) -> None:
        """换会话 / 换分支：这一座坞里的行与原父身份都属于**上一个会话/分支的回合**，一个也不留。"""
        self._task_rows = {}
        self._task_canonical = {}
        self._child_parents = {}
        self._task_lists = {}
        self._task_turn_ids = {}
        self._task_fact_seq = {}
        self._task_fact_last = {}
        self._task_read_seen = {}
        self._drop_task_tree()

    def _drop_task_list_state(self) -> None:
        """换连线 / 换引擎：旧连接给出的列表答案与由它派生的状态一条也不许再画。

        清的是"从列表来"的那几层（快照 / 结构化缓存 / 显示行 / 出生身份 / 轮转记账）；
        **这一帧的工具事实（`fold`）不属于任何连接**，所以清完立刻按上一帧重画：派出的
        那几行当拍回来，不需要等新的列表答案——这不是"清空一切再闪一下"。只有"上一次
        列表才认识、这一帧的工具事实里没有"的行会真的消失，直到新连接给出答案：那是
        旧连接的事实，新连接没有证实之前不该继续画。
        """
        self._task_lists = {}
        self._task_canonical = {}
        self._task_rows = {}
        self._child_parents = {}
        self._task_turn_ids = {}
        self._task_read_seen = {}
        view = self._task_view
        if view is not None:
            self._render_task_tree(view)

    def _render_task_tree(self, view) -> None:
        """GUI 线程：把"这一帧的工具事实 + 已知的结构化行"画成一棵树。**零 RPC。**"""
        tools = self._task_tools(view)
        parent_terminal = bool(getattr(view, "is_terminal", False))
        current_turn = wire_turn_id(self.turn)
        parent_turn = str(getattr(view, "turn_id", "") or "") or current_turn
        folded = task_tree_mod.fold(tools, parent_terminal=parent_terminal)
        carried = task_carryover.carried(self._task_rows.values())
        self._prune_task_state(parent_turn, carried, tools)
        canonical = self._task_list_rows(parent_turn)
        # 后台（`detached`）child 跨回合照旧读：父回合结束之后它不在当前回合那份列表里，
        # 只能按**它自己出生时那个父回合**的身份再问一次（`task.list` 的所有权判据）。
        # 这里读的是后台那次读取留下的答案；读不到就退回已知行：读不到 ≠ 没有子任务。
        extra = self._carried_task_rows(carried, live_turn=parent_turn)
        if extra:
            canonical = task_carryover.merge(canonical, extra)
        if canonical is not None:
            # 这一帧新出现的 child（列表还没轮到它）：它只有摘要事实，先按事实画上；
            # 列表之后说了它的结局再改口。`reconcile` 只把 `previous` 里"列表没提到"的行
            # 接住，所以这里把它们并进 `previous`（不并进 canonical：两份行形状不同）。
            known_rows = tuple(self._task_rows.values())
            listed_ids = {row.task_id for row in canonical if row.task_id}
            fresh_rows = tuple(
                row for row in folded
                if row.task_id and row.task_id not in listed_ids
                and row.task_id not in {known.task_id for known in known_rows})
            # 结构化行说得算，并且它们成为下一次的**缓存**：之后 list 断了也不会把状态交回摘要。
            rows = task_tree_mod.reconcile(
                canonical,
                previous=known_rows + fresh_rows,
                parent_terminal=parent_terminal)
            # 列表答案之后又来过新帧事实的那几条 child：状态取**这一帧的事实**，身份、预算
            # 与后台标记沿用已知行（列表对它们过期了，别的 child 照旧采用列表的结局）。
            rows = task_carryover.apply_facts(
                rows, folded, task_ids=self._stale_task_ids())
            self._task_canonical = {
                row.task_id: row for row in rows if row.task_id}
        elif task_carryover.collapse_allowed(
                self._task_rows.values(), parent_terminal=parent_terminal,
                folded=folded, canonical=self._task_canonical):
            # 终态的、这一帧连一条子任务事实都没有、也问不到 list 的视图：这个回合就是没有
            # 子任务（既有规则：整块收起来，不画空壳）。有结构化缓存、或者还有后台活在跑时
            # 不许这样判——那是我们已经知道存在、只是父回合结束了的 child。
            rows = ()
        else:
            # 摘要只能补结构化行没说过的东西；已知道的状态一个字都不改。
            rows = task_tree_mod.supplement(
                folded,
                previous=tuple(self._task_rows.values()),
                structured=tuple(self._task_canonical.values()),
                parent_terminal=parent_terminal)
        if not rows:
            # 空的**终态**视图才是"这个回合一个子任务都没有"，那样整块收起来、不留空壳；
            # 非终态的空帧只是新回合的第一帧（T2 刚接手、事实还没到），这时把 T1 的块摘掉
            # 会让用户永远点不到 T1 那一行（T1-R2）。
            if bool(getattr(view, "is_terminal", False)) or not self._task_rows:
                self._task_rows = {}
                self._task_canonical = {}
                self._child_parents = {}
                self._drop_task_tree()
            return
        parent_turn = str(getattr(view, "turn_id", "") or "") or current_turn
        # 一条 child 的**原父回合**只能从它自己那条 `task.spawn` 读出来：切到 T2 之后还要
        # 读 T1 的 child，拿当前回合去读必然被服务端按所有权拒（`-32042`）。只从列表里
        # 认识的那几条（重启前派的 / 批量派出没有逐项摘要）：记它**出现在哪个回合那份列表**
        # 里——那也是它出生的父回合，不许拿当前视图的回合去顶。
        spawn_turns = self._spawn_turns(tools)
        listed_turns: dict = {}
        for turn_id, snapshot in self._task_lists.items():
            for row in snapshot.rows:
                if row.task_id:
                    listed_turns[row.task_id] = turn_id
        for row in rows:
            key = row.task_id or f"{parent_turn}:{row.order}"
            self._task_rows[key] = row
            if row.task_id:
                original = (spawn_turns.get(row.task_id) or listed_turns.get(row.task_id)
                            or parent_turn)
                self._child_parents[row.task_id] = self._child_parent(
                    row.task_id, original, view=view)

        panel = self._task_tree
        if panel is None:
            panel = task_tree_view_mod.SubtaskPanel(
                self.panel.activity_dock,
                on_cancel=self._child_cancel_channel,
                reader=self._read_tool_output,
                child_reader=self._child_read_channel,
                child_live=self._subscribe_child_live,
                on_cancel_note=self._on_child_cancel_note,
                on_resume=self._child_resume_channel,
                resume_verdict=self._resume_verdict,
                on_resume_note=self._on_child_resume_note)
            panel.stopAllResolved.connect(self._on_stop_all_note)
            panel.resultDropped.connect(self._on_child_result_dropped)
            self.panel.activity_dock.set_widget("subtasks", panel)
            self._task_tree = panel
        refs = {}
        for row in tools:
            name = str(getattr(row, "tool_name", "") or "")
            if name not in (task_tree_mod.SPAWN_TOOL, task_tree_mod.READ_TOOL):
                continue
            turn_id = str(getattr(row, "turn_id", "") or "")
            operation = str(getattr(row, "operation_id", "") or "")
            ref = dict(getattr(row, "output_ref", {}) or {})
            if ref.get("digest"):
                refs[task_tree_mod._key(row) if turn_id else operation] = ref
        panel.bind_reader(self._read_tool_output)
        panel.bind_child_reader(self._child_read_channel)
        panel.bind_child_live(self._subscribe_child_live)
        panel.bind_canceller(self._child_cancel_channel)
        panel.bind_resumer(self._child_resume_channel)
        panel.bind_task_names(tools)
        panel.show_rows(tuple(self._task_rows.values()), refs=refs,
                        parent_terminal=bool(getattr(view, "is_terminal", False)))

    @staticmethod
    def _spawn_turns(tools) -> dict:
        """`task id -> 那条 task.spawn 所在的回合`（原父回合的唯一来源）。"""
        turns: dict = {}
        for row in tools:
            if str(task_tree_mod._field(row, "tool_name") or "") != task_tree_mod.SPAWN_TOOL:
                continue
            match = task_tree_mod.SPAWN_LINE.match(
                str(task_tree_mod._field(row, "summary") or ""))
            turn_id = str(task_tree_mod._field(row, "turn_id") or "")
            if match is None or not turn_id:
                continue
            turns.setdefault(match.group("task"), turn_id)
        return turns

    def _child_parent(self, task_id: str, original: str, *, view=None):
        """一条 child 的读身份：原父回合不随新回合变，已记下的身份不被空值覆盖。

        `identity` 必须是 **`original` 那个回合自己的身份**：当前的活回合可能是另一轮
        （旧 view / 迟到帧），拿它的身份给这条 child 当出生身份，服务端会按所有权拒。
        """
        identity = self._task_read_identity(original, view=view)
        return task_carryover.parent_of(
            self._child_parents.get(task_id), original, identity, original)

    def _task_read_identity(self, turn_id: str, *, view=None):
        """一个回合的读身份（`SessionIdentity` / 服务端给的等价物）；不知道就是 `None`。

        来源按可信度排：① 已经记下的不可覆盖映射；② 活回合自己的身份；③ 已经落地过的
        列表答案（那份答案就是用它问出来的）；④ 历史视图自己那一回合：按 view 的
        session/branch 向接线要一份。**绝不**拿当前活回合的身份给别的回合顶。
        """
        turn_id = str(turn_id or "")
        if not turn_id:
            return None
        known = self._task_turn_ids.get(turn_id)
        if known is not None:
            return known
        identity, live = self._child_task_identity()
        if identity is not None and live == turn_id:
            self._task_turn_ids[turn_id] = identity
            return identity
        snapshot = self._task_lists.get(turn_id)
        if snapshot is not None and snapshot.identity is not None:
            self._task_turn_ids[turn_id] = snapshot.identity
            return snapshot.identity
        if view is not None and str(getattr(view, "turn_id", "") or "") == turn_id:
            derived = self._derived_view_identity(view)
            if derived is not None:
                self._task_turn_ids[turn_id] = derived
            return derived
        return None

    def _derived_view_identity(self, view):
        """按 view **自己**的 session/branch 要一份身份；接线答不出就是 `None`（不猜）。

        历史帧显式的 main 也要原样保留，不能用在线当前头或撤回登记覆盖。
        """
        session = str(getattr(view, "session_id", "") or "")
        if not session or self._closed or self._assistant is None:
            return None
        client = gui_identity.existing_client(self._assistant, self._connection)
        return self._local_owner(session, client=client, branch_id=getattr(view, 'branch_id', ''))

    def _child_task_identity(self):
        """活回合的读/停/续身份；旧回合的动作由原父映射回答（见 `_child_read_basis`）。

        只认回执带回的线上 `harness_turn_id`；回执未到时返回 `(None, "")`（不可用），
        绝不把产品侧的提交标签 `turn_id` 送进 `SessionIdentity.turnId`。身份所属分支必须
        仍是该会话的 selected branch，撤回 fork 后的旧回合不得再当活身份使用。
        """
        turn = self.turn
        identity = getattr(turn, "identity", None) if turn is not None else None
        turn_id = wire_turn_id(turn)
        if identity is None or not turn_id:
            return None, ""
        current = self._task_visible_session()
        if current:
            try:
                if session_mod.session_token(identity.session_id) != current:
                    return None, ""
            except Exception:  # noqa: BLE001
                return None, ""
        verifier = getattr(self, "_selected_branch", None)
        if callable(verifier):
            try:
                selected = verifier(str(getattr(identity, "session_id", "") or ""))
            except Exception:  # noqa: BLE001 - 取不到配置的轻量宿主沿用活回合身份
                selected = ""
            if selected and str(getattr(identity, "branch_id", "") or "") != selected:
                return None, ""
        return identity, turn_id

    def _task_list_rows(self, parent_turn: str):
        """这一回合已知的 `task.list` 行（**缓存**）；从没读到过就是 `None`。

        读取本身由 `_maybe_read_task_rows` 在后台派发，这里一次 RPC 都不发。"读到过、但
        一行都没有"返回空列表——那才是"这个回合没有子任务"；`None` 是"还不知道"，调用方
        据此保留已知行（读不到 ≠ 没有 child）。
        """
        snapshot = self._task_lists.get(str(parent_turn or ""))
        if snapshot is None:
            return None
        return list(snapshot.fresh(self._task_fact_seq))

    def _carried_task_rows(self, rows, *, live_turn: str):
        """跨回合行（**缓存读取**）：原父回合的列表，以及"列表先回来、还没被 carried 认出来"的在跑行。

        身份与回合都取它自己出生时那一份（`_child_parents`），拿当前回合去问会被服务端按
        所有权拒（`-32042`）。问出口在 `_maybe_read_task_rows`；这里只按已经读到的答案合并。
        """
        wanted = task_carryover.parents(rows, self._child_parents, live_turn=live_turn)
        turns = list(wanted)
        for turn_id, snapshot in self._task_lists.items():
            if turn_id == str(live_turn or "") or turn_id in turns:
                continue
            if any(getattr(row, "is_live", False) or getattr(row, "is_queued", False)
                   for row in snapshot.fresh(self._task_fact_seq)):
                turns.append(turn_id)
        extra: list = []
        for turn_id in turns:
            snapshot = self._task_lists.get(turn_id)
            if snapshot is not None:
                extra.extend(snapshot.fresh(self._task_fact_seq))
        return tuple(extra)

    # ------------------------------------------------------------ 列表读取（后台）
    def _note_task_facts(self, tools) -> None:
        """这一帧带来**新事实**的 child：它的帧事实代次 +1（同一行重投不算新事实）。

        为什么逐 child 记：一份列表答案只对"读它时已经知道的那几条事实"说得上话。某条
        child 在读取在飞期间又来了新事实，那一条由**当前帧**说得算；同一次读取里别条
        child 的结局照旧采用列表（整份作废会把它们一起丢掉）。
        """
        for row in tools:
            name = str(task_tree_mod._field(row, "tool_name") or "")
            if name not in (task_tree_mod.SPAWN_TOOL, task_tree_mod.READ_TOOL,
                            task_tree_mod.CANCEL_TOOL):
                continue
            summary = str(task_tree_mod._field(row, "summary") or "")
            task_id = self._task_fact_id(name, summary)
            if not task_id:
                continue
            # 同一行在后续每一帧都会重投一遍：按 `operationId`（没有就按摘要）去重。
            key = str(task_tree_mod._field(row, "operation_id") or "") or summary
            if self._task_fact_last.get(task_id) == key:
                continue
            self._task_fact_last[task_id] = key
            self._task_fact_seq[task_id] = int(self._task_fact_seq.get(task_id, 0)) + 1
            self._task_fact_clock += 1
            self._task_read_dirty = True

    @staticmethod
    def _task_fact_id(name: str, summary: str) -> str:
        """这一行 `task.*` 说的是哪个 child（看不出就是空串，不猜）。"""
        if name == task_tree_mod.SPAWN_TOOL:
            match = (task_tree_mod.SPAWN_LINE.match(summary)
                     or task_tree_mod.QUEUED_SPAWN_LINE.match(summary))
        else:
            match = task_tree_mod.TASK_LINE.match(summary)
        return match.group("task") if match is not None else ""

    def _stale_task_ids(self) -> tuple:
        """读过之后又来过新帧事实的 child id：列表对它们不再有发言权。"""
        out: list = []
        for snapshot in self._task_lists.values():
            out.extend(snapshot.stale(self._task_fact_seq))
        return tuple(dict.fromkeys(out))

    def _prune_task_state(self, live_turn: str, carried, tools=()) -> None:
        """缓存跟着"现在还看得见谁"走：当前视图回合、原父回合、还有在跑行的回合。

        不这么做的话，长会话里每个被派过子的回合都会留一份列表答案（有界读取的另一半）。
        """
        keep = {str(live_turn or "")}
        keep.update(task_carryover.parents(carried, self._child_parents, live_turn=live_turn))
        for turn_id, snapshot in self._task_lists.items():
            if any(getattr(row, "is_live", False) or getattr(row, "is_queued", False)
                   for row in snapshot.fresh(self._task_fact_seq)):
                keep.add(turn_id)
        self._task_lists = {turn_id: snapshot
                            for turn_id, snapshot in self._task_lists.items()
                            if turn_id in keep}
        known = {row.task_id for row in self._task_rows.values() if row.task_id}
        known.update(task_id for task_id in self._child_parents if task_id)
        for snapshot in self._task_lists.values():
            known.update(str(getattr(row, "task_id", "") or "") for row in snapshot.rows)
        # 这一帧刚来的事实也要算"还认识"：第一帧 prune 时 `_task_rows` 还是空的，
        # 否则刚记下的代次会被自己抹掉（下一帧把它当成新事实，白丢一份列表答案）。
        for row in tools:
            name = str(task_tree_mod._field(row, "tool_name") or "")
            if name in (task_tree_mod.SPAWN_TOOL, task_tree_mod.READ_TOOL,
                        task_tree_mod.CANCEL_TOOL):
                known.add(self._task_fact_id(
                    name, str(task_tree_mod._field(row, "summary") or "")))
        known.discard("")
        self._task_fact_last = {key: value for key, value in self._task_fact_last.items()
                                if key in known}
        self._task_fact_seq = {key: value for key, value in self._task_fact_seq.items()
                               if key in known}
        self._task_read_seen = {turn_id: stamp
                                for turn_id, stamp in self._task_read_seen.items()
                                if turn_id in keep}

    def _task_read_turns(self, view, parent_turn: str) -> tuple:
        """这一帧要问哪几个回合（`(turnId, identity)`，有界；最久没读过的优先）。

        两个来源：**这一帧自己那个回合**（身份取它自己那一回合的，绝不拿当前活回合顶——
        历史/迟到视图里活回合可能已经是下一轮了），以及还得继续跟的后台 child 的原父回合。
        超出 `TASK_LIST_MAX_TURNS` 的那几个下一轮再问——按"最久没读过"排，不会有谁被永远跳过。
        """
        turns: list = []
        parent_turn = str(parent_turn or "")
        identity = self._task_read_identity(parent_turn, view=view) if parent_turn else None
        if identity is not None:
            turns.append((parent_turn, identity))
        wanted = task_carryover.parents(
            task_carryover.carried(self._task_rows.values()),
            self._child_parents, live_turn=parent_turn)
        ranked = sorted(wanted.items(), key=lambda item: self._task_read_seen.get(item[0], 0.0))
        room = max(0, int(TASK_LIST_MAX_TURNS) - len(turns))
        for turn_id, parent_identity in ranked[:room]:
            if turn_id not in {turn for turn, _identity in turns}:
                turns.append((turn_id, parent_identity))
        return tuple(turns)

    def _maybe_read_task_rows(self, view) -> None:
        """为这一帧派一次后台 `task.list`：同一时刻至多一条在飞，**没有定时器**。

        什么时候派：这一帧带来了新的 `task.*` 事实、换了回合、要问的回合集合变了，或者
        还有"在跑/排队"的行且离上一次派发已经过了合并窗。没有这些就不问——"每一帧都问"
        正是这条改动要收掉的东西（GUI 线程不等它，答案回来才重画）。
        """
        if self._closed:
            return
        parent_turn = str(getattr(view, "turn_id", "") or "") or wire_turn_id(self.turn)
        turns = self._task_read_turns(view, parent_turn)
        if not turns:
            return
        now = time.monotonic()
        signature = tuple(turn_id for turn_id, _identity in turns)
        fresh = (self._task_read_dirty or signature != self._task_read_signature
                 or parent_turn != self._task_read_live_turn)
        tracked = any(getattr(row, "is_live", False) or getattr(row, "is_queued", False)
                      for row in self._task_rows.values())
        if not (fresh or tracked or self._task_read_retry):
            return
        if self._task_read_busy:
            return                       # 一次在飞就够：这一帧用已知行，不叠请求
        if not fresh and (now - self._task_read_at) < float(self._task_read_interval):
            return                       # 合并窗：同一批事实只换一次读取
        assistant = self.assistant()
        if assistant is None:
            self._task_read_retry = True
            return
        try:
            client = assistant.client()
        except Exception:  # noqa: BLE001 - 拿不到客户端＝没有连上，下一帧再试
            log.info("子任务列表读取拿不到客户端（按未连接处理）", exc_info=True)
            self._task_read_retry = True
            return
        readings = tuple((turn_id, identity, client) for turn_id, identity in turns)
        self._task_read_busy = True
        self._task_read_dirty = False
        self._task_read_retry = False
        self._task_read_at = now
        self._task_read_signature = signature
        self._task_read_live_turn = parent_turn
        for turn_id, _identity in turns:
            self._task_read_seen[turn_id] = now
        self._task_read_surface().start(
            partial(_task_rows_offthread, self._task_read_epoch,
                    self._task_fact_clock, readings))

    def _task_read_surface(self):
        """列表读取的结局落点（GUI 线程懒建；worker 只拿它的投递口，不持有本对象）。

        宿主不一定是 QWidget（无界面宿主 / 替身）：挂不上父对象时不挂——那种宿主本来就
        没有面板生命周期可跟。
        """
        call = self._task_read_call
        if call is None:
            call = OffThreadCall(self.panel if isinstance(self.panel, QObject) else None)
            call.settled.connect(self._on_task_rows_read)
            self._task_read_call = call
        return call

    def _on_task_rows_read(self, payload, error: str, _token: int) -> None:
        """GUI 线程：一次后台 `task.list` 的结局（载荷只有纯数据）。"""
        self._task_read_busy = False
        if self._closed:
            return
        if error:
            log.info("子任务列表读取失败（%s）：保留已知行", error)
            self._task_read_retry = True
            return
        try:
            epoch, clock, results = payload
        except (TypeError, ValueError):
            return
        if int(epoch) != int(self._task_read_epoch):
            return                       # 切会话/换引擎/关窗之前派出去的那一次：作废
        failed = False
        for turn_id, identity, children, failure in results:
            if children is None:
                failed = True
                log.info("子任务列表读不到（回合 %s：%s）：保留已知行", turn_id, failure)
                continue
            self._task_lists[str(turn_id)] = task_carryover.Snapshot(
                children, clock=int(clock), identity=identity)
        self._task_read_retry = failed
        view = self._task_view
        if view is not None:
            self._render_task_tree(view)
            if self._task_read_dirty:
                # 读取在飞期间又来了新事实：这一份答案对那条 child 已经过期，补一次。
                # 这是事件级补读（有新事实才补），不是轮询。
                self._maybe_read_task_rows(view)

    def _invalidate_task_reads(self) -> None:
        """在飞的那次列表读取作废（切会话 / 换引擎 / 关窗）：迟到的答案按代次丢掉。"""
        self._task_read_epoch += 1
        self._task_read_busy = False
        self._task_read_retry = False
        self._task_read_dirty = True
        self._task_read_signature = ()
        self._task_read_live_turn = ""
        call, self._task_read_call = self._task_read_call, None
        if call is not None:
            try:
                call.cancel()
                call.deleteLater()
            except RuntimeError:     # C++ 已经销毁（面板先走一步）：这一次本来也没有接收方
                log.debug("子任务列表读取的落点已经销毁，不用再作废", exc_info=True)

    def _child_client(self):
        """这一条 child RPC 要用的客户端（**GUI 线程**调用；拿不到就是 `None`）。

        以前这三条 RPC 各自在工作线程里 `self.assistant()`：那条路顺带把本对象（→ 面板
        控件）带进了线程帧。现在客户端在**派发那一刻**定格，线程帧里只剩它。
        """
        try:
            assistant = self.assistant()
            return assistant.client() if assistant is not None else None
        except Exception:  # noqa: BLE001 - 拿不到客户端＝没有连上，不是崩溃
            log.info("子任务 RPC 拿不到客户端（按未连接处理）", exc_info=True)
            return None

    def _task_visible_session(self) -> str:
        """当前可见的线上会话；轻量测试宿主没有面板会话面时返回空串（跳过比对）。"""
        try:
            return str(self.harness_session_id() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _child_read_basis(self, task_id: str):
        """一条 child 的读/停/续身份：原父回合优先，其次是活回合（三条动作共用这一处规则）。"""
        stored_identity, stored_turn = self._child_parents.get(task_id, (None, ""))
        current = self._task_visible_session()
        if stored_identity is not None and current:
            try:
                stored_token = session_mod.session_token(stored_identity.session_id)
            except Exception:  # noqa: BLE001
                stored_token = ""
            if stored_token != current:
                stored_identity, stored_turn = None, ""
        recalled = getattr(self, "_recalled_branch", ())
        if stored_identity is not None and recalled and len(recalled) == 3:
            try:
                stored_token = session_mod.session_token(stored_identity.session_id)
                recalled_token = session_mod.session_token(recalled[0])
            except Exception:  # noqa: BLE001 - 身份核不准就不采信旧原父
                stored_token = recalled_token = ""
            if (stored_token and stored_token == recalled_token
                    and str(recalled[2] or "") != str(stored_identity.branch_id or "")):
                stored_identity, stored_turn = None, ""
        live_identity, live_turn = self._child_task_identity()
        identity = stored_identity if stored_identity is not None else live_identity
        return identity, stored_turn or live_turn

    def _child_read_plan(self, task_id: str):
        """GUI 线程：把一次 `task.read` 做成"模块级函数 + 纯数据"（工作线程只拿它）。"""
        identity, turn_id = self._child_read_basis(task_id)
        client = self._child_client() if identity is not None and turn_id else None
        return partial(_child_read_offthread, client, identity, turn_id, task_id)

    def _child_cancel_plan(self, task_id: str):
        """GUI 线程：把一次 `task.cancel` 做成"模块级函数 + 纯数据"。

        原父回合身份优先（与读共用 `_child_read_basis`）：detached child 在父回合结束
        或进入下一回合之后仍要按它出生那个父回合的身份去停，服务端按该回合核对所有权。
        """
        identity, turn_id = self._child_read_basis(task_id)
        client = self._child_client() if identity is not None and turn_id else None
        return partial(_child_cancel_offthread, client, identity, turn_id, task_id)

    def _child_resume_plan(self, task_id: str):
        """GUI 线程：把一次 `task.resume` 做成"模块级函数 + 纯数据"。"""
        identity, parent_turn = self._child_read_basis(task_id)
        _, live_turn = self._child_task_identity()
        key = str(task_id or "").strip()
        client = (self._child_client()
                  if key and identity is not None and live_turn and parent_turn == live_turn
                  else None)
        return partial(_child_resume_offthread, client, identity, parent_turn,
                       live_turn, self._resume_flight, task_id)

    def _read_child_task(self, task_id: str):
        """同步读一条 child（测试与同步调用方）；worker 走 `_child_read_plan` 那份计划。"""
        return self._child_read_plan(task_id)()

    def _subscribe_child_live(self, view, on_text):
        """按 child **自己**的 (sessionId, branchId) 订阅它的实时进度；同步返回退订函数。

        为什么必须用 child 自己的身份：服务端只把事件推给这两个维度都匹配的订阅者
        （`pet-rpc/src/server.rs` 的 `Fanout::durable`），拿父回合的身份订只会收到父的帧。
        只在用户展开一行时订一次；收起/换 child/销毁时由视图调退订。没有身份（老服务端）
        就返回 `None`——界面据此不显示实时行，而不是拿父回合的输出冒充它。连接只用已经
        握上的那一份（不懒建）；`attach` / `detach` 在 worker 里跑，收起早于 attach 完成
        时由 `_ChildLiveState` 代次收口，在工作线程退订并 detach，不留悬挂订阅。
        """
        identity = getattr(view, "child_identity", None)
        if not identity:
            return None
        try:
            session_id, branch_id = identity
        except Exception:  # noqa: BLE001 - 身份形状不对就不订
            return None
        # 只借已经握上的连接：实时订阅不得为一行展开去懒建连接/进程。
        client = gui_identity.existing_client(self._assistant, self._connection)
        if client is None:
            return None
        try:
            child_identity = SessionIdentity(
                profile_id=client.profile_id,
                backend_id=client.backend_id,
                session_id=str(session_id),
                branch_id=str(branch_id))
        except Exception as error:  # noqa: BLE001 - 身份不完整就不订
            log.info("订阅子任务实时进度失败（%s）", error, exc_info=True)
            return None
        state = _ChildLiveState()
        threading.Thread(
            target=_child_live_attach_offthread,
            args=(client, child_identity, on_text, state),
            name="assistant-subtask-live",
            daemon=True).start()

        def teardown() -> None:
            current = state.retire()
            if current is None:
                return
            unsubscribe, subscription = current
            if callable(unsubscribe):
                try:
                    unsubscribe()
                except Exception:  # noqa: BLE001 - 退订失败不许冒到界面
                    pass
            if subscription:
                threading.Thread(
                    target=_child_live_detach_offthread,
                    args=(client, subscription),
                    name="assistant-subtask-live-detach",
                    daemon=True).start()

        return teardown

    def _on_child_cancel(self, task_id: str):
        """同步停一条 child（测试与同步调用方）；worker 走 `_child_cancel_plan` 那份计划。

        **不**在这里碰回合：只发 `task.cancel`，身份取这条 child 的原父回合
        （`_child_read_basis`）；而"停回合"是另一颗按钮的事，不许混成一个。
        """
        return self._child_cancel_plan(task_id)()

    def _on_child_cancel_note(self, outcome) -> None:
        """行上的结局再往状态行写一句（用户可以没看见那一行）。"""
        try:
            text = outcome.row_text
        except AttributeError:  # pragma: no cover - 结局形状不对时不要炸界面
            return
        kind = STATE_FAILED if getattr(outcome, "refused", False) else STATE_BUSY
        if getattr(outcome, "accepted", False) and getattr(outcome, "settled", False):
            kind = STATE_DONE
        self.panel._set_state(text, kind=kind)

    def _resume_verdict(self, row):
        """这一行能不能续：相位与角色是行自己的事实，父回合还开不开是**这一段接线**的状态。"""
        task_id = str(getattr(row, "task_id", "") or "")
        _identity, parent_turn = self._child_read_basis(task_id)
        _, live_turn = self._child_task_identity()
        return task_resume_mod.verdict(
            row, parent_turn_live=bool(live_turn) and bool(parent_turn)
            and parent_turn == live_turn)

    def _on_child_resume(self, task_id: str):
        """同步续跑一条 child（测试与同步调用方）；worker 走 `_child_resume_plan` 那份计划。

        这里只提供三件接线层才知道的事实：这一行的身份、它出生的父回合、此刻还开着的回合。
        判据、单飞、信封翻译与那句中文全在 `task_resume.run`（一处实现，失败不可能被改写成
        成功）；服务端的拒绝原样交给它翻。
        """
        return self._child_resume_plan(task_id)()

    def _on_child_resume_note(self, outcome) -> None:
        """续跑的结局往状态行再写一句（受理与拒绝都用同一套颜色规矩）。"""
        try:
            text = outcome.row_text
        except AttributeError:  # pragma: no cover - 结局形状不对时不要炸界面
            return
        kind = STATE_DONE if getattr(outcome, "running", False) else STATE_BUSY
        self.panel._set_state(text, kind=kind)

    def _on_child_result_dropped(self, text: str) -> None:
        """一次结局回来时那一行已经不在了：往状态行如实说一句（不是静默吞掉）。"""
        self.panel._set_state(str(text or ""), kind=STATE_BUSY)

    def _on_stop_all_note(self, text: str, all_stopped: bool) -> None:
        """「全部停止」的汇总往状态行写一句（面板底那一行会被收起，状态行不会）。"""
        self.panel._set_state(str(text or ""), kind=STATE_DONE if all_stopped else STATE_BUSY)

    def _drop_task_tree(self) -> None:
        panel, self._task_tree = self._task_tree, None
        if panel is None:
            return
        # 先退订阅，再从坞里摘槽：控件销毁时才清理是不可靠的（PySide 会先断开它自己的槽），
        # 而坞的显隐只看槽上那一格，摘掉之后坞自己收（消息流一个像素都不动）。
        panel.release_live()
        self.panel.activity_dock.remove_widget("subtasks")
        panel.setParent(None)
        panel.deleteLater()

    # ------------------------------------------------------------ 后台服务（L1 产品侧）
    @property
    def _background_busy(self) -> bool:
        """有没有一次后台列表读取在飞（`_background_ticket` 的只读投影）。"""
        return self._background_ticket is not None

    def _background_session_now(self) -> str:
        try:
            return str(self.harness_session_id() or "")
        except Exception:  # noqa: BLE001 - 读不到会话 token 时不能拿空上下文核对
            log.info("后台服务身份暂时无法核对", exc_info=True)
            return ""

    def _background_local_identity(self, session, *, client=None):
        """只复用本地已知身份（共享 `gui_identity` 的 selected-branch 校验）；不在这里发在线查询。"""
        session = str(session or "")
        if not session:
            return None
        known = gui_identity.lane_known_identity(self, session, client=client)
        if known is not None:
            return known
        # 旧 turn/pager 已被 selected branch 否决（或没有可复用身份）时，只认本地分支
        # 登记/撤回 fork 记下的新分支；没有本地登记就返回 None，由工作线程走在线解析。
        branch = ""
        recalled = getattr(self, "_recalled_branch", ())
        if len(recalled) == 3 and recalled[0] == session and recalled[2]:
            branch = str(recalled[2])
        config = getattr(self.panel, "config", None)
        if not branch and config is not None:
            try:
                from . import message_recall

                branch = str(message_recall.current_branch(config, session) or "")
            except Exception:  # noqa: BLE001 - 分支登记不可读就不拿默认分支顶替
                branch = ""
        branch = gui_identity.normalize_branch(branch)
        if not branch:
            return None
        return gui_identity.local_identity(
            self._assistant, session, branch_id=branch, client=client, config=config)

    def _background_retire_stale(self, session, identity) -> None:
        owner = self._background_owner
        if owner is None:
            return
        if (self._background_owner_session and session
                and self._background_owner_session != session):
            self._drop_background_panel()
            return
        if identity is not None and _background_context(identity) != _background_context(owner):
            self._drop_background_panel()

    def _start_background_refresh(self, client, assistant, session, identity) -> None:
        self._background_generation += 1
        generation = self._background_generation
        self._background_ticket = (generation, identity, session)
        self._background_hop().request_refresh(partial(
            _background_refresh_offthread, client, assistant, session, identity, generation))

    def refresh_background_services(self) -> bool:
        """读一次后台服务并画到输入栏上方那座活动坞里（**零模型请求**；没有服务就整块收起）。

        什么时候调（四个既有事件，一个常驻定时器都没有）：回合事件帧带来新的 `exec.start`
        时（`_note_background_hint`）、回合结束时、打开/回到助手页时、用户点完保留/停止
        之后。**不轮询**——定时器是这条设计明确排除的东西。

        每次读取带 `(generation, session, branch)` 票据；同归属在飞时不堆请求，
        切到另一归属时只记一次「待刷新」并在旧回音收口后为当前归属补发。
        返回 :data:`True` ＝ 这次读取已派出/已排待刷新（或本来就没必要读）；
        :data:`False` ＝ 同归属已有一次在飞，这一帧让给它。
        """
        if self._closed:
            return True
        assistant = self.assistant()
        if assistant is None and self._connection is not None and self._connection.pending():
            self._drop_background_panel()
            return False
        try:
            client = assistant.client() if assistant is not None else None
        except Exception as exc:  # noqa: BLE001 - 无法核对在线身份
            self._drop_background_panel()
            self._background_apply(None, str(exc) or type(exc).__name__)
            return True
        session = self._background_session_now()
        identity = (self._background_local_identity(session, client=client)
                    if session and client is not None else None)
        self._background_retire_stale(session, identity)
        if assistant is None or client is None or not session:
            self._drop_background_panel()
            self._background_apply(None, "无法核对当前会话或分支")
            return True
        ticket = self._background_ticket
        if ticket is not None:
            if ticket[2] and session and ticket[2] != session:
                return True
            if identity is not None and ticket[1] is not None:
                return _background_context(identity) != _background_context(ticket[1])
            return False
        self._start_background_refresh(client, assistant, session, identity)
        return True

    def _background_hop(self):
        if self._background_bridge is None:
            # 父宿主同 `_hop_instance`（应用对象）：bridge↔ResultPort 是引用环，
            # C++ 生命不能交给 GC；关窗时 `_retire_relays` 把它收回。
            bridge = background_mod.BackgroundBridge(_qt_host())
            bridge.refreshed.connect(self._on_background_refreshed)
            bridge.acted.connect(self._on_background_acted)
            self._background_bridge = bridge
        return self._background_bridge

    def _on_background_refreshed(self, result, error) -> None:
        """回音只落当前归属；旧会话回音丢弃并为当前归属补发刷新。"""
        if not isinstance(result, _BackgroundRefreshOutcome):
            ticket, self._background_ticket = self._background_ticket, None
            if self._closed:
                return
            if ticket is not None and ticket[0] != self._background_generation:
                return
            self._background_apply(result, error)
            return
        outcome = result
        ticket, self._background_ticket = self._background_ticket, None
        if self._closed:
            return
        if ticket is not None and ticket[0] != self._background_generation:
            return
        if outcome.generation != self._background_generation:
            return
        session = self._background_session_now()
        ticket_session = ticket[2] if ticket is not None else ""
        if ticket_session and session and ticket_session != session:
            self.refresh_background_services()
            return
        identity = outcome.identity if _background_identity_ready(outcome.identity) else None
        if identity is None:
            self._drop_background_panel()
            self._background_apply(None, outcome.error or error or "无法核对当前会话或分支")
            return
        known = self._background_local_identity(session) if session else None
        if known is not None and _background_context(known) != _background_context(identity):
            self._drop_background_panel()
            self.refresh_background_services()
            return
        if (self._background_owner is not None
                and _background_context(self._background_owner) != _background_context(identity)):
            self._drop_background_panel()
        self._background_apply(outcome.result, outcome.error or error, identity=identity,
                               session=ticket_session or session)

    def _background_apply(self, result, error, *, identity=None, session=None) -> None:
        if self._closed:
            return
        if error:
            log.info("后台服务列表读失败（%s）", error, exc_info=False)
            if self._background_panel is not None:
                header = self._background_panel.header
                header.set_title(f"{background_mod.HEADER_TITLE} · 状态未更新")
                header.setAccessibleName(header.title_text())
            elif hasattr(self.panel, "_set_problem"):
                self.panel._set_problem(
                    PROBLEM_BACKGROUND_REFRESH, "后台服务状态未更新，暂时无法确认有哪些服务在运行。")
            return
        if hasattr(self.panel, "_clear_problem"):
            self.panel._clear_problem(PROBLEM_BACKGROUND_REFRESH)
        services = tuple(getattr(result, "processes", ()) or ())
        if not services:
            self._drop_background_panel()
            return
        panel = self._background_panel
        if panel is None:
            panel = background_mod.BackgroundServicesPanel(self.panel.activity_dock)
            panel.retainRequested.connect(self._on_background_retain)
            panel.stopRequested.connect(self._on_background_stop)
            self.panel.activity_dock.set_widget("background", panel)
            self._background_panel = panel
        if identity is not None:
            self._background_owner = identity
            self._background_owner_session = str(session or "")
        panel.header.set_title(background_mod.HEADER_TITLE)
        panel.show_services(services, quiescent=getattr(result, "quiescent", None))

    def _on_background_retain(self, task_id: str, revision: int) -> None:
        """用户点「保留运行」：把归属从回合提到会话（失败要说出来，不假装保留）。"""
        self._background_action("retain", task_id, revision)

    def _on_background_stop(self, task_id: str, revision: int) -> None:
        """用户点「停止」：只停这一个服务，不动回合。"""
        self._background_action("stop", task_id, revision)

    def _background_action(self, action: str, task_id: str, revision: int) -> None:
        if self._closed or self._background_owner is None:
            return
        owner = self._background_owner
        session = self._background_session_now()
        if not session or (self._background_owner_session
                           and self._background_owner_session != session):
            self._drop_background_panel()
            return
        known = self._background_local_identity(session)
        if known is not None and _background_context(known) != _background_context(owner):
            self._drop_background_panel()
            return
        assistant = self.assistant()
        try:
            client = assistant.client() if assistant is not None else None
        except Exception:  # noqa: BLE001 - 无法核对在线身份
            self._drop_background_panel()
            self._background_apply(None, "执行引擎无法连接")
            return
        if client is None:
            self._drop_background_panel()
            self._background_apply(None, "执行引擎无法连接")
            return
        identity = (known if known is not None
                    and _background_context(known) == _background_context(owner) else None)
        expected = int(revision) if revision else None
        ticket = (self._background_generation, owner)
        self._background_hop().request_action(action, task_id, partial(
            _background_action_offthread, client, assistant, session, ticket,
            identity, action, task_id, expected))

    def _on_background_acted(self, action: str, task_id: str, result, error: str) -> None:
        """保留/停止的结局只落到原归属的行上。"""
        if self._closed or self._background_owner is None:
            return
        if error:
            log.info('后台服务动作回执不可核对：%s', error)
            return
        try:
            generation, source, verified, control, error = result
        except (TypeError, ValueError):
            return
        if generation != self._background_generation or source != self._background_owner:
            return
        session = self._background_session_now()
        if session != self._background_owner_session:
            return
        if not verified:
            if error:
                log.info('后台服务动作身份无法核对：%s', error)
            self._drop_background_panel()
            return
        known = self._background_local_identity(session) if session else None
        if known is not None and _background_context(known) != _background_context(source):
            self._drop_background_panel()
            return
        if error:
            self._note_background(task_id, f"没做成：{error}", failed=True)
            return
        duplicate = bool(getattr(control, "duplicate", False))
        if action == "retain":
            note = "已经保留过（状态没变）" if duplicate else "已保留：回合结束也不会停它"
        else:
            note = "已经停过（状态没变）" if duplicate else "已停止这一个服务"
        self._note_background(task_id, note, failed=False)
        self.refresh_background_services()

    def _note_background(self, task_id: str, text: str, *, failed: bool) -> None:
        panel = self._background_panel
        if panel is not None:
            panel.set_row_note(task_id, text, failed=failed)

    def _drop_background_panel(self) -> None:
        panel, self._background_panel = self._background_panel, None
        self._background_owner = None
        self._background_owner_session = ""
        if panel is None:
            return
        panel.retainRequested.disconnect(self._on_background_retain)
        panel.stopRequested.disconnect(self._on_background_stop)
        self.panel.activity_dock.remove_widget("background")
        panel.setParent(None)
        panel.deleteLater()

    def _on_approval_answered(self, request_id: str, decision: str) -> None:
        """卡上点了允许/不允许 → 后台 worker 发 `approval.respond`，回执按票据落卡。

        卡片先进入 pending（按钮锁住，重复点击不会发第二次）；只有服务端回执确认之后
        才把卡写成"已允许/已拒绝"。迟到的旧票据（requestId / 回合 / 代次对不上）不许
        覆盖新卡或新回合。回执卡不在这里销毁，留给 `_sync_approval_card` 当证据。
        """
        card = self._approval_card
        if (card is None or card.request_id() != request_id or card.is_resolved()
                or card.is_pending()):
            return
        if not card.show_pending(decision):
            return
        # 这一条已经被点过：快捷键先撤，Esc / 重复点击不许再发一次。
        self._clear_approval_shortcut()
        turn = self.turn
        job = getattr(self.panel, "_undo_job", None)
        sink = job.get("sink") if job is not None else None
        self._approval_generation += 1
        ticket = (self._approval_generation, request_id, decision, card, turn, sink)
        self._approval_ticket = ticket

        def on_done(token, result, error):
            self._on_approval_result(ticket, result, error)

        if isinstance(turn, session_mod.HarnessTurn):
            try:
                request = turn.prepare_approval(request_id)
            except Exception as exc:  # noqa: BLE001 - 没有可应答的请求：如实落未确认
                self._apply_approval_verdict(ticket, session_mod.approval_ack(exc))
                return
            client = turn.client
            work = partial(_approval_respond_offthread, client, request, decision)
        elif turn is None and isinstance(sink, rewind_mod.ExecutionRewind):
            work = partial(_rewind_approval_offthread, sink, request_id, decision)
        elif turn is not None:
            work = partial(_approval_turn_offthread, turn, request_id, decision)
        else:
            verdict = session_mod.ApprovalAck(
                session_mod.APPROVAL_ACK_UNCONFIRMED, "这一轮已经结束，没有可应答的回合")
            self._apply_approval_verdict(ticket, verdict)
            return
        token = self._start_async_rpc(work, on_done, "审批答复")
        if not token:
            self._apply_approval_verdict(ticket, session_mod.ApprovalAck(
                session_mod.APPROVAL_ACK_DISCONNECTED, "后台投递口不可用"))

    def _on_approval_result(self, ticket, result, error) -> None:
        if self._approval_ticket is not ticket:
            return
        _, request_id, decision, card, turn, sink = ticket
        if isinstance(turn, session_mod.HarnessTurn) and error is None:
            try:
                turn.forget_approval(request_id)
            except Exception:  # noqa: BLE001 - 清理旁路不许打断回执
                log.info("审批本地登记清理失败（已忽略）", exc_info=True)
        if error is not None:
            verdict = session_mod.approval_ack(error)
        else:
            verdict = session_mod.approval_result_ack(result)
        self._apply_approval_verdict(ticket, verdict)

    def _apply_approval_verdict(self, ticket, verdict) -> None:
        if self._approval_ticket is not ticket:
            return
        self._approval_ticket = None
        _, request_id, decision, card, turn, sink = ticket
        if self._closed or self._panel_destroyed():
            return
        if self._approval_card is not card or card.request_id() != request_id:
            return
        if turn is not None and self.turn is not turn:
            return
        if turn is None and sink is not None:
            job = getattr(self.panel, "_undo_job", None)
            if job is None or job.get("sink") is not sink:
                return
        note = verdict.note(decision)
        card.resolve(note)
        self._clear_approval_shortcut()
        if not verdict.confirmed:
            self.panel._set_state(note, kind=STATE_FAILED)
            self.panel._set_problem(
                PROBLEM_APPROVAL, note, detail=verdict.detail)
        else:
            self.panel._clear_problem(PROBLEM_APPROVAL)
        self._clear_need_confirm()

    def pending_approvals(self) -> tuple:
        turn = self.turn
        return turn.pending_approvals() if turn is not None else ()

    def answer_detail(self, request_id: str, decision: str):
        """审批第二跳的**回执**（allow/deny）：五档分开，不把失败说成批完了。

        缺省 revision/digest 取自那条请求自身（`HarnessTurn.approve`）。
        """
        turn = self.turn
        job = self.panel._undo_job
        sink = job.get("sink") if job is not None else None
        if turn is None and isinstance(sink, rewind_mod.ExecutionRewind):
            try:
                result = sink.approve(request_id, decision)
            except Exception as exc:  # noqa: BLE001 - do not claim confirmation without a receipt
                return session_mod.approval_ack(exc)
            return session_mod.approval_result_ack(result)
        if turn is None:
            return session_mod.ApprovalAck(
                session_mod.APPROVAL_ACK_UNCONFIRMED, "这一轮已经结束，没有可应答的回合")
        try:
            result = turn.approve(request_id, decision)
        except Exception as exc:  # noqa: BLE001 - 迟到/过期/断链都是回执，不是崩溃
            log.warning("Harness 审批应答失败（按契约码分流）", exc_info=True)
            return session_mod.approval_ack(exc)
        return session_mod.approval_result_ack(result)

    def answer(self, request_id: str, decision: str) -> bool:
        """`answer_detail` 的布尔形态（只有服务端确认才算成功）。"""
        return bool(self.answer_detail(request_id, decision).confirmed)

    def _decision_dock(self):
        """决策宿主（`AssistantPanel.decision_dock`）；拿不到就返回 ``None``。"""
        return getattr(self.panel, "decision_dock", None)

    def _decision_holder(self, key: str):
        dock = self._decision_dock()
        return dock.holder(key) if dock is not None else self.panel.conversation_body

    def _mount_decision(self, key: str, card) -> None:
        """把一张决策卡挂进宿主；没有宿主时退回审批容器（老替身面板仍能跑）。"""
        dock = self._decision_dock()
        if dock is not None:
            dock.mount(key, card)
            return
        layout = getattr(self.panel, "_approval_panel_layout", None)
        if layout is not None:
            layout.addWidget(card)
        container = getattr(self.panel, "_approval_panel_container", None)
        if container is not None:
            container.show()

    def _unmount_decision(self, key: str, card) -> None:
        """从宿主摘掉一张决策卡（只收这一格，绝不动别的槽位）。"""
        dock = self._decision_dock()
        if dock is not None:
            dock.unmount(key, card)
            return
        layout = getattr(self.panel, "_approval_panel_layout", None)
        if layout is not None:
            layout.removeWidget(card)
        card.hide()

    def _drop_approval_card(self) -> None:
        card, self._approval_card = self._approval_card, None
        self._approval_ticket = None
        self._clear_approval_shortcut()
        if card is None:
            return
        self._unmount_decision("approval", card)
        card.deleteLater()
        self.panel._sync_empty_state()

    # ------------------------------------------------------------ 提问（question.request）
    def question_surface(self):
        """提问卡的宿主（懒建；答复 RPC 交给 worker，回执按卡令牌回 GUI）。"""
        if self._question_host is None:
            self._question_host = question_mod.QuestionCardHost(
                self._send_question, dispatch=self._dispatch_question,
                on_settled=self._after_question_settled)
        return self._question_host

    def _send_question_dispatch_override(self):
        send = self._send_question
        return getattr(send, "__func__", None) is not type(self)._send_question

    def _dispatch_question(self, method, params, done, *, origin=None) -> None:
        """GUI 线程：把一次 `question.respond` 做成纯数据后放进 worker。"""
        if method != question_mod.METHOD_RESPOND:
            done(None, ValueError(f"unexpected question method {method!r}"))
            return
        params = dict(params or {})
        question_id = str(params.get("questionId") or "")
        if question_id:
            if origin is not None and origin.source == "input":
                self._question_input_marks[question_id] = origin
            else:
                self._question_input_marks.pop(question_id, None)
        if self._send_question_dispatch_override():
            work = partial(_question_send_offthread, self._send_question, method, params)
        else:
            client = self._question_client()
            if client is None:
                self._question_input_marks.pop(question_id, None)
                done(None, session_mod.HarnessUnavailable(
                    "这一轮的连接已经收了，这一问现在答不了"))
                return
            turn = self.turn
            wire_turn = turn_identity(turn)[1] if turn is not None else ""
            identity = dict(params.get("identity") or {})
            wanted = str(identity.get("turnId") or "")
            if wanted and wire_turn and wanted != wire_turn:
                self._question_input_marks.pop(question_id, None)
                done(None, session_mod.HarnessUnavailable(
                    "这一问属于另一轮，当前回合没有它"))
                return
            work = partial(_question_respond_offthread, client, method, params)
        token = self._start_async_rpc(work, lambda _token, result, error: done(result, error),
                                      "提问答复")
        if not token:
            self._question_input_marks.pop(question_id, None)
            done(None, RuntimeError("后台投递口不可用"))

    def _after_question_settled(self, question_id: str, status: str, answer: str) -> None:
        """成功答复之后清掉仍是提交现场的输入框（失败/迟到/现场已变保留输入）。"""
        mark = self._question_input_marks.pop(question_id, None)
        if status != question_mod.STATUS_ANSWERED or mark is None:
            return
        if self._closed or self._panel_destroyed():
            return
        clear = getattr(self.panel, "_clear_answered_question_input", None)
        if callable(clear):
            try:
                clear(mark)
            except RuntimeError:
                pass

    def watch_questions(self, client) -> None:
        """订阅这条连接上的 `question.request`（读线程 → 排队信号 → GUI 线程建卡）。

        为什么订阅而不是等视图变化：提问不在投影里（Rust 侧它是控制帧，权威是两条
        durable 事件），一个正在等回答的回合没有任何别的"有事发生"能把它带上屏。
        订阅回调只在读线程上做一件便宜的事——认类型、排队；控件全部在槽里建。
        """
        current = self._question_watch
        if current is not None and current[0] is client:
            return
        self.unwatch_questions()
        hop = self._question_hop_instance()
        subscribe = getattr(client, "subscribe", None)
        if subscribe is None:
            return

        post_asked = qt_delivery.channel(hop, "asked")

        def route(item) -> None:
            if isinstance(item, harness_client_mod.QuestionRequest):
                post_asked((client, item))

        self._question_watch = (client, subscribe(route))

    def unwatch_questions(self) -> None:
        current, self._question_watch = self._question_watch, None
        if current is None:
            return
        try:
            current[1]()
        except Exception:  # noqa: BLE001 - 退订失败不影响收口
            log.info("提问订阅退不掉（连接可能已经关了）", exc_info=True)

    def _question_hop_instance(self):
        if self._question_hop is None:
            hop = _QuestionHop(self.panel)
            hop.asked.connect(self._deliver_question, Qt.ConnectionType.QueuedConnection)
            self._question_hop = hop
        return self._question_hop

    def _deliver_question(self, delivery) -> None:
        client, request = delivery
        if self._question_watch is None or self._question_watch[0] is not client:
            return
        turn = self.turn
        if turn is None:
            dispatch = self._active_dispatch
            pending_turn = getattr(dispatch, "turn", None)
            if pending_turn is not None and pending_turn.client is client:
                self._early_questions.append((client, request))
            return
        if (turn.client is client and turn.harness_turn_id
                and request.route_identity.turn_id == turn.harness_turn_id):
            self.on_question(request)

    def _flush_early_questions(self, turn) -> None:
        pending, self._early_questions = self._early_questions, []
        for client, request in pending:
            if (client is turn.client and turn.harness_turn_id
                    and request.route_identity.turn_id == turn.harness_turn_id):
                self.on_question(request)

    def _question_client(self):
        """现在能发 `question.respond` 的那条连接；没有就 `None`（答复如实失败）。

        只认**这一轮**的客户端：回合已经收口时那一问在服务端也已经不在 pending 里，
        另起一条连接去答只是把"-32043 已经不 pending"换个看不出来的形态。
        """
        turn = self.turn
        client = getattr(turn, "client", None) if turn is not None else None
        if client is None or getattr(client, "failure", None) is not None:
            return None
        return client

    def _send_question(self, method, params):
        """卡上的答复 → `question.respond`（同步一跳；与审批卡同一条时机）。"""
        if method != question_mod.METHOD_RESPOND:
            raise ValueError(f"unexpected question method {method!r}")
        client = self._question_client()
        if client is None:
            raise session_mod.HarnessUnavailable(
                "这一轮的连接已经收了，这一问现在答不了"
            )
        return client.respond_question(dict(params or {}))

    def on_question(self, request) -> None:
        """一条 `question.request` → 一张卡（同一个 `questionId` 复用同一张）。

        在 GUI 线程被调用。卡不持票、不等、不收口（见 `pet/chat/question_card.py`）：
        点选只发 `question.respond`，谁在等、什么时候结束都由服务端判。

        状态行只标记在等回答；相对时限在卡内，用消息流已有更新刷新。
        """
        if request is None or self._panel_destroyed() or not self._question_belongs_here(request):
            return
        card = self.question_surface().card_for(
            dict(request.raw or {}), parent=self._decision_holder("harness-question"))
        if card is None:
            # 画不成卡就是画不成：编一张空问题出来等于替模型提问。
            log.warning("这一条 question.request 画不成卡（形状不对）")
            return
        if card.question_id in self._question_cards:
            return
        panel = self.panel
        self._mount_decision("harness-question", card)
        self._question_cards[card.question_id] = card
        panel._sync_empty_state()
        panel._scroll_to_bottom(force=False)
        self._note_question_wait()

    def pending_question(self):
        """现在**真的**有一问在等用户回答（真源是卡 + 它自己声明的截止时间）。

        「卡还挂着」不等于「还在等」：截止时间已经过点的那一问，模型按它自己声明的
        默认继续了，这时候状态行还写"等你回答 · 最多 N 秒"就是撒谎（N 甚至会是 0）。
        """
        for card in self._question_cards.values():
            try:
                if card.is_pending:
                    return card
                if not card.can_answer:
                    continue
                left = card.wait_seconds()
            except RuntimeError:      # C++ 对象已被销毁
                continue
            if left is not None and left <= 0:
                continue
            return card
        return None

    def _note_question_wait(self) -> None:
        """在既有消息流更新时刷新卡内提示，输入区只显示等待状态。"""
        for card in self._question_cards.values():
            left = card.wait_seconds()
            if card.can_answer and left is not None and left <= 0:
                card.conclude(question_mod.STATUS_EXPIRED)
            else:
                card.refresh_wait_hint()
        card = self.pending_question()
        if card is not None:
            # 可见文字仍是空（那一格窄：长句会折成两行把卡片挤歪，渲染自查抓到过）。
            # 预定答案与期限进**悬停提示**，卡上那句也照留——同一个事实两处都在。
            preset = str(getattr(card.prompt, "default_answer", "") or "")
            _, tip = state_row_mod.waiting_answer_state(card.wait_seconds(), preset)
            self.panel._set_state("", kind=STATE_BUSY, tooltip=tip)

    def _question_belongs_here(self, request) -> bool:
        """共享连接上别的会话的提问：本面板**不画也不答**（它已经在那一侧）。"""
        turn = self.turn
        identity = getattr(turn, "identity", None) if turn is not None else None
        if identity is None:
            return True
        route = request.route_identity
        return (
            str(route.session_id) == str(identity.session_id)
            and str(route.branch_id) == str(identity.branch_id)
        )

    def _conclude_question_cards(self) -> None:
        """这一轮结束了：还挂着的提问卡收口成"不用再答"（按钮立刻点不动）。

        与审批卡同一条纪律：留一个还能点的按钮，等于让用户对着一轮已经结束的回合说话。
        收口的说法是**事实**（这一轮停了），不是"失败"。

        **索引不动**：`self._question_cards` 记的是"已经挂上屏的那几张"，清掉它会让
        一条迟到的重投被当成新卡（同一张控件插两遍）。收口只改显示，摘卡是
        `_drop_question_cards` 的事（下一轮开始 / 面板释放）。卡现在挂在底部决策宿主里
        （`panel.decision_dock.holder("harness-question")`），不占消息流一格。
        """
        for card in self._question_cards.values():
            try:
                # 已经答过的卡保持它那句「已回答」：收口是**服务端**的决定，这一层只
                # 负责"还挂着的那些"不再可点（`conclude` 换状态会改写已显示的事实）。
                if card.can_answer or card.is_pending:
                    card.conclude(question_mod.STATUS_CANCELLED)
            except RuntimeError:  # C++ 对象已经销毁
                continue

    def _drop_question_cards(self) -> None:
        self._early_questions.clear()
        cards, self._question_cards = self._question_cards, {}
        host, self._question_host = self._question_host, None
        self._question_input_marks.clear()
        if host is not None:
            try:
                host.close()
            except Exception:  # noqa: BLE001 - 收口路径不许抛
                pass
        for card in cards.values():
            self._unmount_decision("harness-question", card)
            card.setParent(None)
            card.deleteLater()
        if cards:
            self.panel._sync_empty_state()

    # ------------------------------------------------------------ 需要确认（F12）
    def need_confirm_bar(self):
        """会话页顶部那条常显的「需要确认」（懒建；建不出来返回 ``None``）。"""
        bar = self._need_confirm
        if bar is not None:
            try:
                bar.isVisible()
                return bar
            except RuntimeError:      # C++ 对象已被销毁：重建一条
                self._need_confirm = None
        page = getattr(self.panel, "conversation_page", None)
        if page is None:
            return None
        try:
            bar = NeedConfirmBar(page)
            layout = page.layout()
            if layout is not None:
                layout.insertWidget(0, bar)
            bar.jump_requested.connect(self._jump_to_confirm_card)
            bar.reconnect_requested.connect(self.reconnect)
        except Exception:  # noqa: BLE001 - 顶部带建不出来不该拦住审批
            log.warning("「需要确认」常显带建不起来（已忽略）", exc_info=True)
            return None
        self._need_confirm = bar
        return bar

    def _show_need_confirm(self, text: str, *, reconnect: bool = False) -> None:
        bar = self.need_confirm_bar()
        if bar is None:
            return
        bar.show_text("需要确认 · " + str(text or "").strip() if text else "",
                      reconnect=reconnect)

    def _clear_need_confirm(self) -> None:
        bar = self._need_confirm
        if bar is None:
            return
        try:
            bar.show_text("")
        except RuntimeError:      # C++ 对象已销毁
            self._need_confirm = None

    def _jump_to_confirm_card(self) -> None:
        """顶部带的跳转：把**那一张**卡滚进视野（按 `reveal` 的布局结算时序）。

        这里刻意不 `_scroll_to_bottom()`：那一张卡就是目标，用户的阅读位置不该被
        一次"跳到底部"改写（H0-F12 的正题）。
        """
        card = self._approval_card or self._reconcile_card or self._recovery_card
        if card is None:
            self._clear_need_confirm()
            return
        try:
            self.panel._stick_to_bottom = False
            reveal = getattr(self.panel, "reveal", None)
            if reveal is not None:
                reveal.reveal([card], 0)
            else:
                self.panel.conversation.ensureWidgetVisible(card, 0, 12)
        except Exception:  # noqa: BLE001 - 定位是旁路，算不出来就别动滚动
            log.info("跳到待确认卡失败（已忽略）", exc_info=True)

    # ------------------------------------------------------------ 故障出口（F06）
    def on_fault(self, fault, *, text: str = "") -> None:
        """连接/消费故障 → GUI（**不是**终态，也不是失败）。

        修前消费线程把异常写进 `turn.error` 就完了，界面拿不到任何信号：断链之后
        状态行继续"正在处理…"、任务中心继续"运行中"，用户只能看着它卡住。

        三条纪律：

        1. 显示「连接中断，执行结果尚未确认」——**未知**就写未知；
        2. 不伪造 Harness 终态（不 `_settle_turn_job("failed")`、不动气泡结论）；
        3. 不给"自动重发"：未知副作用重发正是明令禁止的那件事，只给「重新连接」。
        """
        self._maybe_retire_relays(None)
        if fault is None or self._panel_destroyed():
            return
        self.fault = fault
        panel = self.panel
        text = text or str(getattr(fault, "text", "") or FAULT_NOTICE)
        detail = str(getattr(fault, "detail", "") or "")
        # 清 busy 会安排队列和已批准计划的自动派发，必须先撤掉这两个触发条件。
        panel.hold_queue()
        panel._drop_pending_plan_start(fault=True)
        panel._set_busy(False)
        # 这一档**不是** `failed`：`failed` 在状态行右端摆一枚「重试」，而重发一条副作用
        # 未知的回合正是上面第 3 条纪律明令禁止的事。断网这一档一个动作都不给（
        # `terminal_report` 对未登记的 kind 返回空措辞，控件不出现），唯一的动作是
        # 顶部那条常显带上的「重新连接」。
        panel._set_state(text, kind=STATE_UNCONFIRMED, tooltip=detail)
        panel._set_problem(
            PROBLEM_FAULT, text,
            detail=(detail + "\n" if detail else "") +
            "可以点「重新连接」按游标接上（只补事件，不重放任何调用）；"
            "也可以先看这一轮记录里写下的那几步，再决定要不要重做。",
            action=("看这一轮记录", self.open_task_log_for_turn))
        panel._mark_turn_job_unconfirmed(text, error=detail)
        self._show_need_confirm(text, reconnect=True)
        # 可选接线：`goal_autocontinue` 是本轮新加的，任何 panel 替身/旧面板都可能没有它。
        # 缺了就跳过——一条收尾旁路不该让整条故障处理路径抛 AttributeError。
        autocontinue = getattr(panel, "goal_autocontinue", None)
        if autocontinue is not None:
            autocontinue.fault()
        panel._scroll_to_bottom(force=False)

    def can_reconnect(self) -> bool:
        """有故障、接线可用，保留的回合仍属于当前选中的线上会话。"""
        if self.fault is None:
            return False
        assistant = self.assistant()
        if assistant is None or not assistant.available():
            return False
        current = self.harness_session_id()
        return bool(current) and (self.turn is None or turn_identity(self.turn)[0] == current)

    def reconnect(self) -> bool:
        """重新连接：以当前高水位为游标 attach，**只补事件不重放调用**。

        接上之后这一轮的终态（如果服务端已经有）会照常走 `on_terminal`；接不上就
        保持"结果未确认"，绝不自己编一个结局。
        """
        if not self.can_reconnect():
            return False
        assistant = self.assistant()
        if assistant is None:
            return False
        hop = self._hop_instance()
        turn = self.turn
        if turn is not None:
            try:
                turn.close()
            except Exception:  # noqa: BLE001 - 收口路径不许抛
                log.info("重连前收口旧回合失败（已忽略）", exc_info=True)
        try:
            if turn is None or not turn.harness_turn_id:
                raise ValueError("缺少原回合身份，无法确认执行结果")
            renewed = assistant.attach_turn(
                turn.identity.session_id,
                resume_identity=turn.identity,
                before_attach=self.watch_questions,
                harness_turn_id=turn.harness_turn_id,
                turn_id=turn.turn_id,
                on_view=qt_delivery.channel(hop, "changed"),
                on_terminal=qt_delivery.channel(hop, "finished"),
                on_fault=qt_delivery.channel(hop, "fault"),
            )
            try:
                renewed.start()
            except Exception:
                renewed.close()
                raise
        except Exception as exc:  # noqa: BLE001 - 接不上要说，不许假装接上了
            log.warning("重新连接 Harness 失败：%s", exc)
            self.panel._set_problem(
                PROBLEM_FAULT, FAULT_NOTICE,
                detail=f"重新连接没有成功：{exc}")
            return False
        self.turn = renewed
        self.panel._set_busy(True)
        self.fault = None
        self.panel._clear_problem(PROBLEM_FAULT)
        self._clear_need_confirm()
        self.panel._set_state("已重新连接 · 正在补齐这一轮的事件", kind=STATE_BUSY)
        return True

    # ------------------------------------------------------------ 失败后的入口
    def _show_recovery_card(self, view) -> None:
        """终态之后的两张卡：先核对，再继续/重试。

        有**还没人核对**的未知操作时，第一件事是把它们摆出来并要一条人的说明
        （`_show_reconcile_card`）；核对干净之后才谈「继续 / 重试」。顺序不能反：
        先给「继续」等于把"要不要重放未知副作用"这个决定藏在一次点击后面。

        H0-F05：这一档该说什么**由投影决定**（`view.recovery_offer()`），不再由这里
        写死「这一轮没有做成」——修前每个终态都展示这张卡，正常收口的一轮也会被说成
        "没做成"，与同一屏的状态行直接相反。
        """
        if self._show_reconcile_card(view):
            return
        # 预算耗尽这一档有自己的入口（D3）：页内那张"再给这一轮 N 次请求/N 分钟"。
        # 它比恢复卡更具体（恢复卡里的继续是"新开一轮"），所以先摆它；两者不互斥——
        # 追加那张卡自己带着"不加预算，新开一轮"的第二条出口。
        self._show_budget_top_up_card(view)
        offer = view.recovery_offer()
        can_retry = bool(getattr(offer, "can_retry", False)) and bool(self._last)
        can_continue = bool(getattr(offer, "can_continue", False)) and bool(self._last)
        if not getattr(offer, "show", False) or not (can_retry or can_continue):
            self._drop_recovery_card()
            return
        # 复用面板**同一张**「继续 / 重试」卡（延迟 import：panel 已经被导入了）。
        from .recovery_card import _RecoveryCard as card_factory
        self._drop_recovery_card()
        token = self._context_token()
        card = card_factory(
            self.panel.conversation_body,
            title=offer.title,
            detail=offer.detail,
            can_continue=can_continue,
            can_retry=can_retry,
            on_continue=self._bound_action(self.continue_turn, token),
            on_retry=self._bound_action(self.retry_turn, token),
            on_abandon=self._bound_action(self._drop_recovery_card, token),
        )
        self.panel.conversation_layout.insertWidget(
            self.panel.conversation_layout.count() - 1, card)
        self._recovery_card = card
        self.panel._sync_empty_state()
        # F12：终态之后也不强拽用户（他可能正在读刚刚这一轮的正文）。
        self.panel._scroll_to_bottom(force=False)

    def open_task_log_for_turn(self) -> None:
        """「看这一轮记录」：跳到任务记录并只看这一条会话（P2 附项 A-⑤）。

        语义边界：它只是**看证据**的入口，不改任何结论、不代替核对、不重放调用。
        """
        opener = getattr(self.panel, "open_task_log_for_session", None)
        sid = str(self.session_id or "") or str(self.harness_session_id() or "")
        if callable(opener):
            opener(sid)

    def _show_reconcile_card(self, view) -> bool:
        """列出待核对的 operation，收一条人的说明；返回是否显示了这张卡。"""
        pending = tuple(getattr(view, "reconcile_pending", ()) or ())
        if not pending:
            self._drop_reconcile_card()
            return False
        from .reconcile_card import ReconcileCard
        self._drop_recovery_card()
        self._drop_reconcile_card()
        detail = ""
        if view.terminal_state:
            detail = f"上一轮终态：{view.terminal_state}"
            if view.reason_codes:
                detail += " · " + "、".join(view.reason_codes)
        token = self._context_token()

        def confirm(item, state, note):
            if self._reconcile_card is not card_ref() or self.last_view is not view:
                return False
            return self.confirm_reconcile(item, state, note)

        card = ReconcileCard(
            self.panel.conversation_body,
            pending=pending,
            detail=detail,
            on_reconcile=self._bound_action(confirm, token),
            on_dismiss=self._bound_action(self._drop_reconcile_card, token),
            on_open_log=self._bound_action(self.open_task_log_for_turn, token),
        )
        card_ref = weakref.ref(card)
        self.panel.conversation_layout.insertWidget(
            self.panel.conversation_layout.count() - 1, card)
        self._reconcile_card = card
        self.panel._sync_empty_state()
        self._show_need_confirm("有调用的结果还没核对")
        # F12：核对卡同样不许把正在读历史的用户拽回底部。
        self.panel._scroll_to_bottom(force=False)
        return True

    def confirm_reconcile(self, item, resolved_state: str, note: str) -> bool:
        """把一条人的核对写进去（`operation.reconcile`），然后刷新这张卡。

        这里**不**提交新回合、不重放原 operation：核对只记录事实。写完之后按同一份
        投影重算待核对项，卡里只剩"解冻结果 + 仍未知"，「继续」才变可用。
        """
        view = self.last_view
        operation_id = str((item or {}).get("operationId") or "")
        turn_id = str((item or {}).get("turnId") or "")
        view_turn = str(getattr(view, 'turn_id', '') or '')
        if not operation_id or self._reconciling or self._closed or view is None:
            return False
        if turn_id and view_turn and turn_id != view_turn:
            return False
        turn_id = turn_id or view_turn
        if not turn_id:
            return False
        from . import harness_digest

        token = self._context_token()
        session = getattr(view, 'session_id', '') or token[1]
        card = self._reconcile_card
        client = gui_identity.existing_client(self._assistant, self._connection)
        identity = self._local_owner(session, client=client, branch_id=getattr(view, 'branch_id', ''))
        if identity is not None and identity.session_id in self._clearing_sessions:
            return False

        def current():
            return (not self._closed and not self._panel_destroyed() and self._context_matches(token)
                    and session_mod.session_token(session) == token[1]
                    and self.last_view is view and self._reconcile_card is card
                    and (card is None or isValid(card))
                    and gui_identity.existing_client(self._assistant, self._connection) is client)

        self._reconciling = True
        try:
            if client is None or identity is None:
                raise RuntimeError("执行引擎无法连接或无法核对会话身份")
            refreshed = harness_digest._run_off_gui(partial(
                self._write_reconcile, client, identity, turn_id, operation_id, resolved_state, note))
        except Exception as exc:  # noqa: BLE001 - 核对的失败要说给用户听
            log.warning("人工核对没有记下来", exc_info=True)
            if current():
                text = human_error.text(exc, hint="这一轮不用重来")
                if card is not None:
                    card.detail_label.setText(text)
                self.panel._set_state(text, kind=STATE_FAILED)
            return False
        finally:
            self._reconciling = False
        if not current():
            return True
        if refreshed is None:
            if card is not None:
                card.show_result('核对已记录，请重新打开会话查看结果。')
            return True
        pending = tuple(getattr(refreshed, "reconcile_pending", ()) or ())
        if card is not None:
            if pending:
                # 还有别的没核对：换成"剩几件"的说法，让用户接着核。
                self._drop_reconcile_card()
                self._show_reconcile_card(refreshed)
            else:
                card.show_result(self._unfreeze_text(refreshed, operation_id))
        self.last_view = refreshed
        self._set_state_after_unfreeze(refreshed)
        return True

    @staticmethod
    def _write_reconcile(client, identity, turn_id, operation_id, resolved_state, note):
        client.reconcile_operation(identity, turn_id=turn_id, operation_id=operation_id,
                                   resolved_state=resolved_state, note=note)
        HarnessLane._catch_up(client, identity)
        return HarnessLane._refresh_projection(client, identity, turn_id)

    @staticmethod
    def _catch_up(client, identity) -> None:
        """把投影补到当前高水位（核对写下的是新事件，不补就看不见自己刚记的东西）。"""
        try:
            projection = client.projection(identity)
            from_sequence = int(getattr(projection, "applied_sequence", 0) or 0) + 1
            client.repair_history(identity, from_sequence=from_sequence, max_pages=20)
        except Exception:  # noqa: BLE001 - 补不上不影响记录已落库，重开会话还能读到
            log.info("核对后补历史失败（记录本身已落库）", exc_info=True)

    @staticmethod
    def _refresh_projection(client, identity, turn_id):
        """按同一份 canonical 重算视图（核对之后卡/状态行都读它）。"""
        try:
            view = projection_mod.HarnessProjection(client.projection(identity)).snapshot()
            if (view.session_id, view.branch_id, view.turn_id) != (
                    identity.session_id, identity.branch_id, turn_id):
                return None
            return view
        except Exception:  # noqa: BLE001 - 重算不出来就保持原样，不许伪造视图
            log.info("核对后重算视图失败", exc_info=True)
            return None

    def _unfreeze_text(self, view, operation_id: str) -> str:
        """解冻结果那句：记了什么、还有哪些事实仍然未知、现在能不能继续。"""
        records = tuple(getattr(view, "reconcile_records", ()) or ())
        mine = next(
            (record for record in records
             if str(record.get("operationId") or "") == operation_id),
            None,
        )
        state = str((mine or {}).get("resolvedState") or "")
        words = {
            "committed": "已提交",
            "not_executed": "未执行",
            "unknown": "仍未知",
        }.get(state, "已记录")
        if str((mine or {}).get("attestation") or "") == "user_attested":
            by = "（用户自述，产品未验证）"
        else:
            # 机器证据不会是这张卡的产物，但真出现了也必须写清是谁给的结论。
            by = "（机器只读核验，不是用户自述）"
        parts = [f"已记录你对 {operation_id} 的核对：{words}{by}。"]
        unknown = tuple(getattr(view, "unknown_facts", ()) or ())
        if unknown:
            parts.append("仍然未知的事实：" + "、".join(str(item) for item in unknown) + "。")
        if bool(getattr(view, "can_continue", False)):
            parts.append("这一轮没有别的待核对项，可以继续（不会重放上面这些调用）。")
        else:
            parts.append("还有没核对完的调用，核完再继续。")
        return "".join(parts)

    def _set_state_after_unfreeze(self, view) -> None:
        """状态行跟着变：核对过之后不再说"结果未知"，但也不说"已完成"。"""
        if not bool(getattr(view, "can_continue", False)):
            return
        self.panel._set_state(
            "核对已记录 · 可以继续这一轮（不会重放结果未知的调用）", kind="")

    def _drop_reconcile_card(self) -> None:
        card, self._reconcile_card = self._reconcile_card, None
        if card is None:
            return
        try:
            self.panel.conversation_layout.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        except Exception:  # noqa: BLE001 - C++ 对象已销毁时收口不许炸
            log.info("核对卡回收失败（已忽略）", exc_info=True)
        self.panel._sync_empty_state()

    def _drop_recovery_card(self) -> None:
        card, self._recovery_card = self._recovery_card, None
        if card is None:
            return
        self.panel.conversation_layout.removeWidget(card)
        card.setParent(None)
        card.deleteLater()
        self.panel._sync_empty_state()

    # ------------------------------------------------------------ 动作
    def cancel(self, *, expected_turn=None) -> bool:
        """按停止：`turn.cancel` 放 worker，界面先显示「正在停止…」再等回执。

        回执不是终态（终态由投影判定）；同一回合已经有一次取消在飞时重复点击不再发第二次。
        回执按令牌 / 原回合归属：旧回合的迟到回执不许改新回合的状态行。
        """
        turn = self.turn
        if turn is None:
            ticket = getattr(self, "_active_dispatch", None)
            if ticket is not None and not ticket.settled and expected_turn is None:
                if ticket.cancel_token is not None:
                    return True
                ticket.request_cancel("stop")
                if not self._panel_destroyed():
                    try:
                        self.panel._note_turn_job("正在停止…")
                        self.panel._set_state("正在停止…", kind=STATE_BUSY)
                    except Exception:  # noqa: BLE001
                        pass
                return True
            return False
        if expected_turn is not None and turn is not expected_turn:
            return False
        if expected_turn is not None and not turn.harness_turn_id:
            return False
        self.panel._note_turn_job("正在停止…")
        self.panel._set_state("正在停止…", kind=STATE_BUSY)
        if self._cancel_token is not None and self._cancel_turn is turn:
            return True
        try:
            work = self._cancel_work(turn)
        except Exception:  # noqa: BLE001 - 准备取消就失败：如实说停不下来
            log.warning("Harness 取消准备失败", exc_info=True)
            self.panel._set_state("取消失败：这一轮还停不下来", kind=STATE_FAILED)
            return False
        token = self._start_async_rpc(
            work, lambda tok, result, error: self._on_cancel_ack(tok, turn, result, error),
            "回合停止")
        if not token:
            self._cancel_work_failed(turn)
            self.panel._set_state("取消失败：这一轮还停不下来", kind=STATE_FAILED)
            return False
        self._cancel_token = token
        self._cancel_turn = turn
        # 取消已经交给引擎：那份「等收口再派发」的批准不再自动开始（终态到达时
        # `_set_busy(False)` 会先看这个槽位）。停止路径统一走同一个出口。
        drop = getattr(self.panel, "_drop_pending_plan_start", None)
        if drop is not None:
            drop()
        return True

    def _cancel_work(self, turn):
        """GUI 线程准备纯数据取消计划；RPC 本体在 worker 上跑。"""
        if isinstance(turn, session_mod.HarnessTurn):
            client, identity, reason, turn_id = turn.cancel_basis(reason="user_stop")
            return partial(_turn_cancel_offthread, client, identity, reason, turn_id)
        cancel = getattr(turn, "cancel", None)
        if not callable(cancel):
            raise session_mod.HarnessUnavailable("这一轮没有可用的取消入口")
        return cancel

    @staticmethod
    def _cancel_work_failed(turn) -> None:
        if isinstance(turn, session_mod.HarnessTurn):
            try:
                turn.cancel_failed()
            except Exception:  # noqa: BLE001 - 回滚旁路不许抛
                pass

    def _on_cancel_ack(self, token, turn, result, error) -> None:
        closing = self._close_cancel_token == token
        current = self._cancel_token == token
        if current:
            self._cancel_token = None
            self._cancel_turn = None
        if not closing and not current:
            return
        requested = error is None and (
            result is None or bool(getattr(result, "cancel_requested", True)))
        if error is None and not requested:
            error = session_mod.HarnessUnavailable("引擎没有受理这次取消请求")
        if error is not None:
            self._cancel_work_failed(turn)
            log.warning("Harness 取消失败（仍等终态）", exc_info=error)
        if closing:
            self._finish_close_cancel(turn, error)
            return
        if self._closed or self._panel_destroyed() or self.turn is not turn:
            return
        if self.fault is not None:
            # 断链后的未确认状态优先于迟到的取消请求回执：不许改回「正在停止」。
            return
        if error is not None:
            self.panel._set_state("取消失败：这一轮还停不下来", kind=STATE_FAILED)
        else:
            self.panel._set_state("正在停止…", kind=STATE_BUSY)

    def offer_steering(self) -> bool:
        """忙时插话 = 带 `intentKind=steering` 的提交（不另起回合，不排队）。"""
        panel = self.panel
        text = panel.input_text().strip()
        names = [path.name for path in panel.attachments.send_snapshot()]
        if not text and not names:
            return False
        if not text:
            panel._flash_attachment_notice("本轮只收文字插话，附件这一轮带不进去")
            return False
        turn = self.turn
        if turn is None:
            panel._flash_attachment_notice("这一轮已经结束了，这句话没有插进去")
            return False
        if self._recovery_submit_blocked():
            return False
        # 转向 = **改写计划**：先把这一刻在用的计划记下来。受理之后才有义务（引擎没受理
        # 就等于没转向）；终态那一拍 `_settle_steer_plan` 才判得出旧步骤有没有被作废。
        mark = self._steer_plan_mark()
        try:
            result = turn.steer(text)
        except Exception as exc:  # noqa: BLE001 - 插话失败要说，不许静默丢
            log.warning("Harness 转向提交失败", exc_info=True)
            # 引擎明确报"没送到"（P1-03：`turnId` 已经叫不上名字，回合结束了/换轮了）
            # 时，那条 `undelivered` 回执就是结论：留痕 + 常显问题行；输入与附件原样
            # 留着。已写出但回执未确认（超时/写后断连）走与普通提交同一份 pending；
            # 写前失败与明确拒绝没有这一格，照旧只提示一句。
            delivery = steer_plan_mod.delivery_status(getattr(exc, "data", None))
            if delivery.void:
                self._record_steer_delivery(delivery)
                panel._set_state(
                    "这一轮已经结束了，这句话没有送进去（输入还在）", kind=STATE_FAILED)
                return False
            submission = getattr(turn, "steer_submission", None)
            if submission is not None and _submission_outcome_uncertain(exc):
                # 已写出但 ACK 丢失：与普通提交共用同一份 pending 语义（按原
                # submissionId 等 durable user_intent / 未送达 steering_receipt 核对），
                # 输入原样保留、不建转向义务。
                message = self._note_pending_submission(
                    submission, subject="插话", kind=PENDING_KIND_STEERING,
                    target_turn_id=str(getattr(turn, "harness_turn_id", "") or ""))
                panel._set_state(message, kind=STATE_FAILED)
                return False
            panel._flash_attachment_notice("这句话没有插进去（执行引擎未受理）")
            return False
        # 送达不是"接口没抛异常"就成立：引擎在回执上自己报（Astra §4）。缺这一格 =
        # 老引擎，按旧语义 accepted 降级（屏上不多一格，也不因此报成功）。
        receipt = getattr(result, "receipt", None)
        delivery = steer_plan_mod.delivery_status(receipt)
        self.note_plan_revision(receipt)
        if delivery.void:
            # 引擎明说没送到：**这一次操作无效**。输入与附件原样留着（用户还能重发），
            # 屏上只留一条显眼的痕（`✗` 回执行 + 常显问题行）——**不加插话气泡**：
            # 那句话没有进这一轮，画成用户消息就是伪造一条消息。
            self._record_steer_delivery(delivery)
            panel._set_state("这句话没有送进这一轮（引擎报了未送达）", kind=STATE_FAILED)
            return False
        # 基线**钉在本轮第一次转向之前**（2026-12-11 审查 P）：同一轮里第二次转向不改它。
        # 第一次转向之后模型可能已经把计划改掉一半，拿那时的计划当对照，终态再读到同一份
        # 就判成"计划原样没动"——第一次转向的成果被自己洗掉。第一次读不成（`steps is
        # None`）时没有可用基线，才接受后面读到的那一份：判据要求"旧步骤真的消失"才给
        # 回执，所以它最多漏报，不会凭空造出一条回执。
        if self._steer_mark is None or self._steer_mark.steps is None:
            self._steer_mark = mark
        # 插话排在**回答之前**（与旧引擎那条路 `panel._offer_steering` 同一份要求）：
        # `_active_bubble()` 是"这一轮的回答"的唯一读法（`_add_bubble` 的契约），把补充
        # 追加到末尾等于让它去收流式正文与终态——整轮会卡在"正在写回答"（实测）。
        steering_bubble = panel._add_bubble(
            ROLE_USER, text, before=panel._answer_bubble())
        # 插话也上屏成 role=user 气泡，但它**不是这一轮的 canonical 用户消息**（复审 P1-2）：
        # 标成 non-canonical，撤回入口既不显示、也不许占掉 canonical 顺序里的位置。
        from . import recall_action as recall_action_mod

        recall_action_mod.mark_non_canonical(
            steering_bubble, "插话不参与撤回（它不是这一轮发出的那条消息）")
        # 送达回执排在**插话气泡之后**：它描述的是"这句话怎么了"，不是一句话本身。
        # 老回执（没有 `deliveryStatus`）在这里一个字都不多——旧行为逐字不变。
        self._record_steer_delivery(delivery)
        panel.set_input_text("")
        panel._stash_draft()
        panel._set_state("已插进这一轮", kind=STATE_BUSY)
        return True

    # ------------------------------------------------------------ 转向 = 改写计划
    def _steer_plan_mark(self):
        """转向这一刻**在用的计划**（`plan.update` 那份快照的步骤文本）。

        读不出来是可能的（投影给了原因），而"这一份计划读不成"与"这一轮本来没有计划"
        是两件事：前者没有可比对的证据，后者就是"从零开始"。两者在这里用 ``None`` 与
        空元组分开，`harness_steer_plan.judge` 只对后者说话（没有证据就不指控）。
        这条路**不挂问题行**：计划读不出来这件事在 `plan_snapshot()` 那一格说得更准，
        插话不该顺手替它报一次。
        """
        try:
            snapshot, error = self._plan_snapshot_checked()
        except Exception:  # noqa: BLE001 - 旁路：读不成只是没有证据，不阻断插话
            log.warning("转向前读计划失败（这一次不判定改写）", exc_info=True)
            return steer_plan_mod.SteerMark(None)
        if error:
            return steer_plan_mod.SteerMark(None)
        revision = self.plan_revision()
        return steer_plan_mod.SteerMark(
            steer_plan_mod.step_texts(snapshot), steer_plan_mod.step_ids(snapshot),
            int(getattr(revision, "revision", 0) or 0))

    def _steer_receipt_row(self, text: str, detail: str = ""):
        """建一条留痕行（`StepBar(action_receipt=True)`：不计工具调用、不可撤回）。"""
        from .cards import StepBar

        row = StepBar(self.panel.conversation_body, step_lines=1, action_receipt=True)
        row.add_line(text)
        if detail:
            row.setToolTip(detail)
        return row

    def _insert_steer_receipt(self, row, *, at=None) -> None:
        """把留痕行排进消息流：默认在**插话气泡之后**（回答之前）。"""
        layout = self.panel.conversation_layout
        if at is None:
            answer = self.panel._answer_bubble()
            at = layout.indexOf(answer) if answer is not None else layout.count() - 1
        layout.insertWidget(max(0, at), row)

    def _note_steer_problem(self, delivery, detail: str) -> None:
        """未送达/读不懂 → 常显问题行；已送达/排队 → 收掉自己那一条（排队不是失败）。"""
        if delivery.void or delivery.status == steer_plan_mod.DELIVERY_UNKNOWN:
            self.panel._set_problem(
                problem_notice.PROBLEM_STEER_DELIVERY,
                steer_plan_mod.delivery_text(delivery).lstrip("✗ "), detail=detail)
        else:
            self.panel._clear_problem(problem_notice.PROBLEM_STEER_DELIVERY)

    def _record_steer_delivery(self, delivery) -> None:
        """转向的送达状态上屏（「你的操作 · …」那条回执行，StepBar 的 `action_receipt`）。

        三件事各自独立：**一行留痕**（不管送达没送达都留；老回执没有这一格，一个字都
        不多）、**常显问题行**（只有"未送达/读不懂"才挂——用户得自己动手重发）、
        状态行（由调用方按同一次提交写）。这条行**不是**消息、**不是**工具调用：
        `StepBar(action_receipt=True)` 的 `tool_call_count()` 恒为 0，撤回/计数都不认它。

        `deferred`（排队）这一档还要**记进 `_queued_steers`**：排队是过程中的一拍，
        回合收尾时由 :meth:`_settle_steer_deliveries` 落成已送达/未送达。
        """
        text = steer_plan_mod.delivery_text(delivery)
        if not text:
            return None   # 老引擎（没有 `deliveryStatus`）：旧行为，屏上不多一格
        detail = steer_plan_mod.delivery_detail(delivery)
        row = self._steer_receipt_row(text, detail)
        self._insert_steer_receipt(row)
        self._steer_receipts.append(row)
        self._note_steer_problem(delivery, detail)
        if delivery.queued:
            self._queued_steers.append({"row": row, "delivery": delivery})
        return row

    def _replace_steer_receipt(self, row, delivery) -> None:
        """把一条留痕**原地**换成新的结论（排队 → 已送达/未送达）；行的位置不动。"""
        text = steer_plan_mod.delivery_text(delivery)
        if not text:
            return
        detail = steer_plan_mod.delivery_detail(delivery)
        replacement = self._steer_receipt_row(text, detail)
        layout = self.panel.conversation_layout
        index = layout.indexOf(row) if row is not None else -1
        if index < 0:
            self._insert_steer_receipt(replacement)
        else:
            layout.insertWidget(index, replacement)
            row.setParent(None)
            row.deleteLater()
        try:
            position = self._steer_receipts.index(row)
        except ValueError:
            self._steer_receipts.append(replacement)
        else:
            self._steer_receipts[position] = replacement
        self._note_steer_problem(delivery, detail)

    def _settle_queued_steers(self, codes=()) -> None:
        """把还挂着"排队"的插话落成已送达/未送达（**绝不停在排队**）。

        证据只有引擎的终态原因码（`steering_drained` / `steering_undelivered`，见
        `harness_steer_plan.settle_queued`）；两样都没有时按"未确认 ⇒ 未送达"收口，
        并把"没拿到确认"写进那一行——用户要重发的那句话宁可多说一次，也不能悄悄消失。
        """
        queued, self._queued_steers = self._queued_steers, []
        for entry in queued:
            settled = steer_plan_mod.settle_queued(entry["delivery"], codes=codes)
            self._replace_steer_receipt(entry["row"], settled)

    def _settle_steer_deliveries(self, view) -> None:
        """终态那一拍的对账：引擎在原因码里报的那两格就是证据（产品不猜）。

        这条函数**永不抛**（跑在 `on_terminal` 尾部）：原因码读不懂就按"没有证据"结账
        （落成未送达，用户能看见），也不许把终态收口一起打断。
        """
        try:
            codes = {str(code or "") for code in (getattr(view, "reason_codes", ()) or ())}
            codes |= {str(dict(entry).get("code") or "")
                      for entry in (getattr(view, "harness_reason_codes", ()) or ())}
        except Exception:  # noqa: BLE001 - 原因码旁路：读不懂就当没有结论
            log.warning("终态原因码读不出来（送达对账按没有证据结账）", exc_info=True)
            codes = set()
        try:
            self._settle_queued_steers(codes)
        except Exception:  # noqa: BLE001 - 对账失败不许打断终态收口
            log.warning("转向送达对账失败（这一次没有结账）", exc_info=True)

    def _retire_previous_turn(self) -> None:
        """放弃跟踪和重连，不向结果未知的旧回合发送取消。"""
        stale, self.turn = self.turn, None
        if stale is not None:
            try:
                stale.close()
            except Exception:  # noqa: BLE001 - 收口旧回合失败不影响新的一轮
                log.info("收口上一轮失败（已忽略）", exc_info=True)
        if self.fault is not None:
            self.fault = None
            self._clear_need_confirm()
            self.unwatch_questions()
            self._drop_approval_card()
        self._drop_question_cards()

    def clear_turn_context(self) -> None:
        """换会话 / 新建 / 清空 / 重读之前：收掉上一上下文的终态卡与可重放现场。

        恢复卡、预算卡是直接挂在面板消息流里的；面板 `_clear_bubbles` 清气泡时若
        不把它们连同 `_last` / `last_view` / `_top_up` 一起作废，旧卡按钮就能拿上一
        会话的原话往当前会话派发（Astra P1-01）。代次同时 +1，已排队的旧回调即使
        在 `deleteLater` 生效前跑起来，也会被 `_context_matches` 与 `_dispatch` 挡住。
        """
        self._context_epoch += 1
        # 切离会话 / 新建 / 清空：旧任务读取立即作废，旧行、原父身份与实时订阅一起摘掉。
        self._task_view = None
        self._task_read_session = ""
        self._task_read_branch = ""
        self._reset_task_state()
        self._invalidate_task_reads()
        self._memory_turn = memory_page_mod.TurnContext()
        self._memory_finished = ("", "")
        if hasattr(self.panel, "_pending_rewind_turn"):
            self.panel._pending_rewind_turn = ""
        self._cancel_turn_usage()
        self._drop_background_panel()
        if self.fault is not None:
            self._retire_previous_turn()
            self.panel._active_request_id = None
            self.panel._clear_problem(PROBLEM_FAULT)
        self._last = None
        self._last_origin = None
        self.last_view = None
        self._top_up = None
        self._steer_mark = None
        self._drop_question_cards()
        self._drop_recovery_card()
        self._drop_budget_top_up_card()
        self._drop_reconcile_card()

    def _context_token(self) -> tuple[int, str]:
        """当前回合现场的身份：上下文代次 + 当前选中的 Harness 会话 id。"""
        try:
            session = self.harness_session_id()
        except Exception:  # noqa: BLE001 - 读不到身份按空串记账（只会拒绝得更严）
            session = ""
        return (self._context_epoch, session)

    def _context_matches(self, token) -> bool:
        return token is not None and tuple(token) == self._context_token()

    def _recovery_action_matches(self, token) -> bool:
        """旧回合恢复/预算/续作动作：导航正在切走时也不许借等待空窗提交。"""
        return not session_navigation.in_flight(self) and self._context_matches(token)

    def _bound_action(self, handler, token):
        """把卡片动作绑到创建它时的上下文：旧卡排队的回调过不了身份核对。"""
        def run(*args, **kwargs):
            if not self._recovery_action_matches(token):
                return False
            return handler(*args, **kwargs)

        return run

    def clear_steer_receipts(self) -> None:
        """摘掉转向的送达留痕行（换会话/重读时与气泡同一拍）。

        它们不是消息（`StepBar(action_receipt=True)`，不计工具调用、不可撤回），
        面板 `_clear_bubbles` 只清气泡，所以这条清理必须显式接上，否则旧会话那几行
        会留在新会话的消息流里。
        """
        for row in self._steer_receipts:
            row.setParent(None)
            row.deleteLater()
        self._steer_receipts.clear()
        self._queued_steers.clear()

    def note_plan_revision(self, receipt) -> None:
        """记下回执里的计划版本（`planRevision`；老引擎没有这一格 → 不动）。

        只认**结构化**那一份：产品不自己数 `plan.update` 次数、也不比较文本。
        乱序回执不许把版本号读回退（`newer_revision`），换会话时旧版本号不成立。
        """
        try:
            revision = steer_plan_mod.plan_revision(receipt)
        except Exception:  # noqa: BLE001 - 旁路：读不懂只是没有这条证据
            log.warning("回执里的 planRevision 读不出来（这一次不记版本）", exc_info=True)
            return
        if revision is None:
            return
        self._plan_revision = steer_plan_mod.newer_revision(self._plan_revision, revision)
        try:
            self._plan_revision_session = self.harness_session_id()
        except Exception:  # noqa: BLE001 - 会话还没建好：版本先留着，下面读取时按会话核
            self._plan_revision_session = ""

    def plan_revision(self):
        """当前会话**引擎报过**的计划版本（`PlanRevision`；没报过/换会话 → ``None``）。

        面板「当前进度」用它说"这是 plan 的哪一版"；条目的完成数仍来自日志里那份
        canonical 计划（`plan.update` 的输出），两者不是一套数字——版本不冒充进度。
        """
        revision = self._plan_revision
        if revision is None:
            return None
        try:
            current = self.harness_session_id()
        except Exception:  # noqa: BLE001 - 读不到会话 id 就当没报过（不猜）
            return None
        if not self._plan_revision_session or not current:
            # 归属判不出来（记的时候没有会话 / 现在没有会话）：不拿旧会话的版本张冠李戴。
            return None
        if self._plan_revision_session != current:
            return None
        return revision

    def _settle_steer_plan(self, view) -> None:
        """终态那一拍结算"转向之后计划被改写了没有"（F2 `expects_plan` 同一种形状）。

        三态，互不冒充：

        * 这一轮**没有被转向过** → 把上一轮那条回执/问题行收起来（它说的是上一轮的事，
          常驻在屏上就是"常显问题行"说完自己那句话之后还在说）；
        * 转向过、旧步骤**真的有条目离开了计划** → 回执：哪几步不再在计划里（被作废/
          替换）、哪几步新进来；
        * 转向过、旧步骤**一条不少**（原样没动，或只在末尾多了几步） → 常显问题行，
          措辞按终态自己的证据分几种说法（`harness_steer_plan.judge`），**不许**说成已
          改写——"计划变长"不是改写（判据只有 `harness_steer_plan.judge` 一份）。

        判据的**第一来源**是回执上的 `planRevision`（引擎算好的 diff）；没有那一格
        （老引擎 / 老 store）才落回"步骤文本序列"这套旧判据——见 `judge` 的文档。

        这条函数**永不抛**：它跑在 `on_terminal` 的尾部，一次读盘异常不许把终态收口一起
        打断（`_adopt_harness_plan` 同一条纪律）。
        """
        mark, self._steer_mark = self._steer_mark, None
        panel = self.panel
        if mark is None:
            panel._clear_problem(problem_notice.PROBLEM_PLAN_STEER)
            return
        after = self._steer_plan_mark().steps
        try:
            verdict = steer_plan_mod.judge(
                mark, after, wrote_plan=self._turn_wrote_plan(view),
                revision=steer_plan_mod.revision_since(
                    self.plan_revision(), mark.revision))
        except Exception:  # noqa: BLE001 - 旁路：判定失败不许打断终态收口
            log.warning("转向计划判定失败（这一次不给回执也不指控）", exc_info=True)
            return
        if verdict is None:
            # 任一次读不成：没有可比对的证据，既不指控也不邀功。
            panel._clear_problem(problem_notice.PROBLEM_PLAN_STEER)
            return
        panel._set_problem(problem_notice.PROBLEM_PLAN_STEER, verdict.text,
                           detail=verdict.detail)

    def _note_pending_submission(
        self, submission, *, subject: str, kind: str = PENDING_KIND_SUBMISSION,
        target_turn_id: str = "",
    ) -> str:
        """写后回执未确认：按原 `submissionId` 记入 pending，并返回状态行文案。

        普通提交、追加预算与插话共用这一份记录；核对入口是 `_submit_blocked` /
        `reconcile_pending_submission`，不另造第二套状态机。记录携带 pending 类型与
        插话目标回合，旧字符串记录仍按普通提交兼容读取。
        """
        panel = self.panel
        pending = vars(panel).setdefault('_pending_submissions', {})
        pending[submission.identity] = PendingSubmission(
            submission.submission_id, kind=kind, target_turn_id=target_turn_id)
        panel._harness_submit_uncertain = True
        return PendingStatus(f'{subject}回执未确认，请重新打开会话核对，勿直接重发。',
                             [(submission.identity, pending[submission.identity])])

    def _local_owner(self, session, *, client, branch_id=''):
        # 撤回后原回合和 pager 都可能指向旧分支。新回合受理前以撤回写入的本地登记为准。
        recalled = self._recalled_branch and self._recalled_branch[0] == session
        return gui_identity.local_identity(
            self._assistant, session, branch_id=branch_id, client=client, config=self.panel.config,
            lane=self if client is not None and not recalled else None)

    def _pending_owner(self, session):
        client = gui_identity.existing_client(self._assistant, self._connection)
        return self._local_owner(session, client=client)

    def _refresh_submit_uncertain(self, *, notice='', kind='', page=None) -> bool:
        panel = self.panel
        pending = getattr(panel, '_pending_submissions', None) or {}
        blocked = {}
        if pending:
            session = self.harness_session_id()
            key = self._pending_owner(session)
            if key is None:
                # 分支登记不可读时仅对本会话保守拒发，不凭猜测核销回执。
                blocked = {k: v for k, v in pending.items() if k.session_id == session}
            elif key in pending:
                if page is not None and page.identity == key and page.is_current():
                    return self.reconcile_pending_submission(key, page.events, notice=notice)
                blocked = {key: pending[key]}
        panel._harness_submit_uncertain = bool(blocked)
        if blocked and notice:
            panel._set_state(PendingStatus(notice, blocked.items()), kind=kind)
        return bool(blocked)

    def reconcile_pending_submission(self, identity, events, *, notice='') -> bool:
        """单一 pending 核对实现：按 pending 类型核对已验证归属的历史事件。

        * 普通提交（含旧字符串记录）：同会话/分支、原 `submissionId` 的 durable
          `user_intent` 即解锁；
        * 插话额外接受终局未送达回执：同会话/分支、原 `submissionId`、原目标回合
          `targetTurnId` 且 `status=undelivered` 的 durable `steering_receipt`；过程态
          （accepted/deferred/drained）、错目标、错分支、缺目标都不解锁。解锁后显示
          未送达并保留输入，不自动补发。

        只核对调用方给出且**已验证归属**的历史事件（`page.is_current()` 或
        HistoryPager 的 generation/revision + 连接状态校验）；本函数不替调用方判断
        那一页是不是当前历史。返回核对后是否仍处于 pending 拦截态。
        """
        panel = self.panel
        pending = getattr(panel, '_pending_submissions', None)
        matched_receipt = None
        if pending and identity in pending:
            record = pending_submission_record(pending[identity])
            if any(event.category == 'user_intent' and event.identity.session() == identity
                   and isinstance(event.payload, dict)
                   and event.payload.get('submissionId') == str(record)
                   for event in events):
                del pending[identity]
            else:
                matched_receipt = next(
                    (event for event in events
                     if _is_matching_steering_undelivered(identity, record, event)),
                    None)
                if matched_receipt is not None:
                    del pending[identity]
            shown = getattr(panel, '_pending_status', None)
            if shown and (identity, record) in shown.entries and not shown.unresolved(panel):
                panel._set_state('')
        if matched_receipt is not None:
            reason = str((matched_receipt.payload or {}).get("reason") or "").strip()
            delivery = steer_plan_mod.Delivery(
                steer_plan_mod.DELIVERY_UNDELIVERED, reason)
            self._record_steer_delivery(delivery)
            if not panel.state_text():
                panel._set_state(
                    "这句话没有送进这一轮（引擎报了未送达）", kind=STATE_FAILED)
        return self._refresh_submit_uncertain(notice=notice)

    def check_clear_pending(self, session_id: str) -> str:
        panel = self.panel

        def affected():
            return [key for key in getattr(panel, '_pending_submissions', {})
                    if key.session_id == session_id]

        if not affected():
            return ''
        context = panel._composer_context()
        try:
            assistant = self.assistant()
            sessions_mod.prefetch_read_path()
            page = panel._run_on_worker(
                lambda: sessions_mod.open_transcript(assistant, session_id)).payload
            if panel._busy or context != panel._composer_context() or self._closed:
                return '会话状态已变化，这次没有清空。'
            if (isinstance(page, sessions_mod.TranscriptPage) and page.client is not None
                    and page.identity in affected() and page.is_current()):
                self.reconcile_pending_submission(page.identity, page.events)
        except Exception:  # noqa: BLE001 - 无法核实的提交仍留在待核对表中
            log.warning('清空前无法核对提交回执', exc_info=True)
        if remaining := affected():
            return PendingStatus('原提交仍待核对，这次没有清空。请重新打开会话或载入更早的消息。',
                                 [(key, panel._pending_submissions[key]) for key in remaining])
        return ''

    def _submit_blocked(self, page=None):
        notice = _PENDING_HISTORY_STATUS if page is not None else ''
        return self._refresh_submit_uncertain(notice=notice, page=page)

    def _selected_session_id(self, *, bind: bool = False) -> str:
        """面板未切换时沿用已打开的 Harness 会话，切换后使用新产品会话。"""
        current = self.panel._current_session_id()
        session_id = current
        if self.session_id and self._bound_panel_session_id == current:
            session_id = self.session_id
        if bind:
            self.session_id = session_id
            self._bound_panel_session_id = current
        return session_id

    def invalidate_history(self, session_id, mode) -> bool:
        from . import harness_digest

        if mode != 'clear':
            return harness_digest.invalidate(self.assistant(), session_id, mode)
        target = session_mod.session_token(session_id)
        if target in self._clearing_sessions:
            return False
        # 等待清空回执时 Qt 仍会派发旧卡按钮。失败时还要保留原卡和上下文。
        self._clearing_sessions.add(target)
        try:
            return harness_digest.invalidate(self.assistant(), session_id, mode)
        finally:
            self._clearing_sessions.discard(target)

    def harness_session_id(self) -> str:
        """当前会话在 **Harness 侧**的 id（提交键是产品会话 id，索引/重接用这个）。"""
        return session_mod.session_token(self._selected_session_id())

    def visible_row_id(self) -> str:
        """侧栏当前真正可见的行：显式打开的线上会话，否则是面板本地承载会话。"""
        local = str(self.panel._current_session_id() or "")
        if self._online_visible and self._bound_panel_session_id == local:
            return self._online_visible
        return local

    def leave_online_view(self) -> None:
        """选回本地会话/新建：侧栏与提交目标回到本地面板会话，不再借用线上会话。"""
        self._online_visible = ""
        self._bound_panel_session_id = None

    def local_source_mismatch(self) -> bool:
        """当前可见线上会话是否借用了另一条本地会话（与面板本地 P 不同源）。"""
        try:
            local = str(self.panel._current_session_id() or "")
            if not local:
                return False
            current = self.harness_session_id()
            return bool(current) and current != session_mod.session_token(local)
        except Exception:  # noqa: BLE001 - 读不到身份时不误判为不同源
            return False

    # ------------------------------------------------------------ 侧栏 / 关窗钩子
    def session_metas(self) -> list:
        """侧栏要列的 Harness 会话：**以 `session.list` 为发现来源**。

        本地 `sessions.json` 只提供显示名缓存（提交/导入/关窗保留时记下），索引丢了、
        进程重启了都不影响"列出已有会话"；发现失败才退回缓存（下一次刷新再试）。
        """
        if self._connected_rail is not None:
            return list(self._connected_rail)
        try:
            assistant = self.assistant()
            if assistant is None and self._connection is not None and self._connection.pending():
                self._refresh_rail_on_connection = True
            config = self.panel.config
            if assistant is None or not assistant.available():
                return list(sessions_mod.discover(config, assistant))
            client = getattr(assistant, "_client", None)
            if (self.fault is not None
                    or (client is not None and getattr(client, "failure", None) is not None)):
                # 故障/断链期间侧栏只读发现不得顺手换一条新连接（「重新连接」由用户显式触发）。
                return list(sessions_mod.list_sessions(config))
            return list(self._run_off_gui(
                lambda: sessions_mod.discover(config, assistant),
                name="assistant-session-list"))
        except Exception:  # noqa: BLE001 - 发现是旁路：失败就退回缓存，不炸界面
            log.warning("Harness 会话发现失败（退回本地索引）", exc_info=True)
            return []

    def _run_off_gui(self, work, *, name: str):
        """把 lane 发起的阻塞 RPC 放 worker；记录嵌套等待深度供历史刷新延后。"""
        self._nested_rpc_depth = int(getattr(self, "_nested_rpc_depth", 0)) + 1
        try:
            return off_gui.run(work, name=name)
        finally:
            self._nested_rpc_depth = max(
                0, int(getattr(self, "_nested_rpc_depth", 1)) - 1)
            self._resume_deferred_queue()

    def defer_queue_dispatch(self) -> bool:
        """嵌套 RPC 等待期间到达的自动派发先让位，等最外层返回再重新检查队列。"""
        if int(getattr(self, "_nested_rpc_depth", 0)) <= 0:
            return False
        self._queue_after_rpc = True
        return True

    def _resume_deferred_queue(self) -> None:
        if not getattr(self, "_queue_after_rpc", False):
            return
        if int(getattr(self, "_nested_rpc_depth", 0)) > 0 or not off_gui.on_gui_thread():
            return
        self._queue_after_rpc = False
        if self._closed or self._panel_destroyed():
            return
        resume = getattr(self.panel, "_queue_after_turn", None)
        if callable(resume):
            resume()

    def owns_session(self, session_id, *, on_failure=None, ticket=None) -> bool:
        """以实时列表验权；搜索可以接收不认领的原因，而不是把它当作不存在。"""
        if ticket is None:
            ticket = getattr(self, "_owns_session_ticket", None)
        if not str(session_id or "").startswith("session:"):
            return False
        config = self.panel.config
        assistant = self.assistant()
        try:
            if assistant is None or not assistant.available():
                metas = sessions_mod.discover(config, assistant, fallback=False)
            else:
                metas = self._run_off_gui(
                    lambda: sessions_mod.discover(config, assistant, fallback=False),
                    name="assistant-owns-session")
            owned = any(meta.session_id == session_id for meta in metas)
        except session_mod.HarnessUnavailable as exc:
            reason = str(exc)
        except Exception as exc:  # noqa: BLE001 - 无回执不能把会话判成已删除
            log.warning("Harness 会话存在性检查失败", exc_info=True)
            if isinstance(exc, (HarnessConnectError, HarnessTransportClosed)):
                reason = "执行引擎连接中断，暂时无法确认会话；重新连接后再试。"
            else:
                reason = "无法确认这条会话是否仍在；" + human_error.text(exc, hint="稍后再试")
        else:
            if ticket is not None and not session_navigation.still_valid(
                    ticket, self, self.panel):
                session_navigation.abort_preserving_draft(ticket, self, self.panel)
                return False
            if owned:
                return True
            reason = "会话可能已删除，或已不在当前执行引擎中。"
        if ticket is not None and not session_navigation.still_valid(ticket, self, self.panel):
            session_navigation.abort_preserving_draft(ticket, self, self.panel)
            return False
        if on_failure is not None:
            on_failure(reason)
        return False

    def open_if_owned(self, session_id, *, message_id: str = "", on_failure=None) -> bool | None:
        """非 Harness 会话返回 None；认领后返回是否确实打开。"""
        with session_navigation.navigating(self):
            return self._open_if_owned(session_id, message_id=message_id,
                                       on_failure=on_failure)

    def _open_if_owned(self, session_id, *, message_id: str = "", on_failure=None) -> bool | None:
        if (str(session_id or '').startswith('session:') and self.assistant() is None
                and self._connection_pending()):
            return self._show_connection_pending(on_failure)
        ticket = session_navigation.begin(self, self.panel, session_id, message_id=message_id)
        if not session_navigation.still_valid(ticket, self, self.panel):
            return False
        previous_ticket = getattr(self, "_owns_session_ticket", None)
        self._owns_session_ticket = ticket
        try:
            owned = self.owns_session(session_id, on_failure=on_failure)
        finally:
            self._owns_session_ticket = previous_ticket
        if not session_navigation.still_valid(ticket, self, self.panel):
            log.info("会话验权返回时会话上下文已切换/编辑已变化：这次打开作废")
            session_navigation.abort_preserving_draft(ticket, self, self.panel)
            return False
        if not owned:
            return None
        # 终审 F2：线上切换与新建/本地切换同一条纪律——当前草稿存不下来就**不切**，保留
        # 原 owner、正文与附件；失败回执交给 on_failure（不能只停在状态行提示里）。
        if (not self.panel._stash_draft()
                and (self.panel.input_text() or self.panel.attachment_paths)):
            reason = "草稿没能保存，先不切换会话（避免丢字）。"
            if on_failure is not None:
                on_failure(reason)
            else:
                self.panel._set_state(reason, kind=STATE_FAILED)
            return False
        ticket.draft_handed = True
        self.panel._cancel_attachment_prepare("会话已经切换")
        kwargs = {"message_id": message_id} if message_id else {}
        if on_failure is not None:
            kwargs["on_failure"] = on_failure
        kwargs["_ticket"] = ticket
        if not self.open_session(session_id, **kwargs):
            return False
        self.panel._rebuild_session_rows()
        self.panel.back_to_conversation(restore=False)
        return True

    def can_keep_running_on_close(self) -> bool:
        return self.turn is not None and self.keep_running_on_close()

    def on_close(self, *, confirmed: bool = False) -> bool:
        """保留在途回合时交接草稿；返回是否适用隐藏续跑策略。

        `confirmed` = 用户在关窗确认条上**真的点了确认**（不是"窗口本来就隐藏、没人可
        问"的那一趟）。确认过就顺手交回这一轮的 schedule 授权，入口是回合自己的
        `HarnessTurn.withdraw_schedule`：屏上已经挂出来的卡跟着撤，关窗之后才到的定向
        帧既不挂卡也不提交——回合、连接与订阅一律照旧，不停、不 detach、不还共享连接
        的占用。
        """
        if not self.can_keep_running_on_close():
            return False
        self.panel._stash_draft()
        if confirmed:
            self.turn.withdraw_schedule()
        return True

    # ------------------------------------------------------------ 历史会话（侧栏）
    def _history_surface(self):
        if self._history_pager is None:
            self._history_pager = history_ui.HistoryPager(self)
        return self._history_pager

    def retire_history_ui(self, projection):
        self._drop_reconcile_card()
        self._last = None
        active = self.turn
        if active is None:
            self.last_view = None
            self._rewind_session = self.rewind_turn = ''
            self._memory_turn = memory_page_mod.TurnContext()
            return
        if projection.permits_ephemeral(turn_identity(active)[1]):
            return
        self._drop_approval_card()
        self._drop_question_cards()
        for bubble in list(self.panel._bubbles):
            self.panel._bubbles.remove(bubble)
            bubble.setParent(None)
            bubble.deleteLater()

    def _permits_history_view(self, view):
        pager = self._history_pager
        if pager is None or pager.client is None or pager.identity is None:
            return True
        return pager.client.projection(pager.identity).permits_ephemeral(getattr(view, 'turn_id', ''))

    def clear_history_pager(self) -> None:
        if self._history_pager is not None:
            self._history_pager.clear()
        self.history = ()

    def open_session(self, session_id: str, *, message_id: str = "", on_failure=None,
                     _ticket=None) -> bool:
        """只读打开末轮或包含搜索锚点的历史页。"""
        with session_navigation.navigating(self):
            return self._open_session(session_id, message_id=message_id,
                                      on_failure=on_failure, _ticket=_ticket)

    def _open_session(self, session_id: str, *, message_id: str = "", on_failure=None,
                      _ticket=None) -> bool:
        ticket = _ticket or session_navigation.begin(
            self, self.panel, session_id, message_id=message_id)

        def fail(reason: str) -> bool:
            if not session_navigation.still_valid(ticket, self, self.panel):
                session_navigation.abort_preserving_draft(ticket, self, self.panel)
                return False
            if on_failure is None:
                self.panel._set_state(f"打不开这条会话：{reason}", kind=STATE_FAILED)
            else:
                on_failure(reason)
            return False

        assistant = self.assistant()
        if assistant is None and self._connection_pending():
            return self._show_connection_pending(on_failure)
        reason = assistant.unavailable_reason() if assistant is not None else "执行引擎无法连接"
        if reason:
            return fail(reason)
        kwargs = {"message_id": message_id} if message_id else {}
        try:
            page = self._run_off_gui(
                lambda: sessions_mod.open_transcript(assistant, session_id, **kwargs),
                name="assistant-open-transcript")
        except sessions_mod.TranscriptAnchorUnavailable as exc:
            return fail(str(exc))
        except (HarnessConnectError, HarnessTransportClosed) as exc:
            log.warning("Harness 会话读回时连接中断：%s", exc)
            return fail("执行引擎连接中断，请重新连接后再试。")
        except Exception as exc:  # noqa: BLE001 - 打不开就说原因，不假装空会话
            log.warning("Harness 会话读回失败：%s", exc)
            return fail(human_error.text(exc, hint="再点一次这条会话"))
        if not session_navigation.still_valid(ticket, self, self.panel):
            log.info("历史读回返回时会话上下文/编辑已变化：这次打开作废")
            session_navigation.abort_preserving_draft(ticket, self, self.panel)
            return False
        if not session_navigation.hand_over_draft(ticket, self.panel):
            return fail("草稿没能保存，先不切换会话（避免丢字）。")
        if not session_navigation.still_valid(ticket, self, self.panel):
            session_navigation.abort_preserving_draft(ticket, self, self.panel)
            return False
        self.panel._clear_bubbles()
        self._drop_reconcile_card()
        self.session_id = str(session_id)
        self._bound_panel_session_id = self.panel._current_session_id()
        self._online_visible = str(session_id)
        self.panel._composer_epoch += 1
        self.panel._session_generation = getattr(self.panel, "_session_generation", 0) + 1
        # 历史页由 attach_turn 解析线上当前头。外部撤回后，本地分支登记可能仍是旧值。
        if page.is_current() and _is_harness_assistant(assistant):
            assistant._adopt_accepted_head(page.identity)
        self.panel._restore_draft()
        if self.panel.queue_count():
            self.panel._sync_queue_strip()
        self.source = "import" if sessions_mod.is_known(
            self.panel.config, session_id) else "panel"
        pager = self._history_surface()
        pager.clear()
        pager.message_id = message_id
        if pager.start(page):
            self.accept_history_page(page, message_id=message_id)
        else:
            pager.reread(page.client, page.identity, message_id=message_id)
        return True

    def accept_history_page(self, page, *, message_id=''):
        turns, view = page.turns, page.view
        # 2026-11-24 用户口径（原话）：「我点新对话后还有状态显示图片 6」，那张图上是
        # 「已读回轮末（虎牙 5）· 已答复，未独立核验。」——两句都不该出现在这里：
        #   * 「已读回末轮（序号 N）」是**历史分页的内部游标**（读到第几轮），属于排查信息；
        #   * 后半是 `view.summary`，也就是第五终态那句「已答复，未独立核验」，同一句
        #     标签从状态行再复现一次（气泡与状态行两处都贴，正是用户说的"底下也有个这坨"）。
        # 按 Kimi Code 参考 §3.2（助手正文就是字、没有状态行）与 §3.6（状态只报进行中）：
        # 有内容的会话**静默**——消息本身就在屏幕上，用不着再报一遍"我读回了"。
        status = "" if turns else "这条会话还没有消息"
        self.panel._set_state(status, kind="")
        self._submit_blocked(page)
        if not message_id:
            self.panel._scroll_to_bottom_soon()
        # 历史打开也要精确选中**那一回合**：id 取 durable 历史里这一轮自己的 `turnId`
        # （不是"最近一条审计"）。这条会话还没有回合时记成"没有可核对的回合"，页面照实说。
        last_turn = next(
            (item.turn_id for item in reversed(tuple(turns))
             if str(getattr(item, "turn_id", "") or "")),
            "")
        self._rewind_session, self.rewind_turn = self.harness_session_id(), last_turn
        self._memory_turn = memory_page_mod.TurnContext.of(
            self.harness_session_id(), last_turn)
        # 重启/重开之后最要紧的那件事：上一次有没有结果未知的调用还没核对。
        # 没有这张卡，用户只会看到"历史"，然后拿一句新消息把旧事实盖过去。
        if view is not None:
            self.last_view = view
            self._show_reconcile_card(view)

    # ------------------------------------------------------------ 收口
    def close(self) -> None:
        """面板释放：默认**停掉并关闭**；用户显式开启"关窗继续跑"时只 detach。

        默认（`assistant_keep_running_on_close` 关）：在途回合被取消（终态由投影判定），
        客户端与（我们自己的）服务一起收口——不在后台偷偷常驻。
        开启时：只 `detach` 订阅，回合继续跑、服务保留；下次打开面板会重接
        （`open_session` / `reattach`），索引里那一条标记成 running。

        **一进门就把"收口了"钉住**（`_closed`）：这条路径上取消出来的终态会在
        `close_lane` 之后才送到，迟到的帧不许再把连接建回来（见 `assistant`）。
        """
        self._closed = True
        self._context_epoch += 1
        session_navigation.invalidate(self)
        self._cancel_turn_usage()
        self._background_ticket = None
        # 关窗：在飞的列表读取作废（worker 还在跑也不等它，答案回来按代次丢掉）。
        self._invalidate_task_reads()
        self._task_view = None
        if self._connection is not None:
            self._connection.retire_pending()
        self._drop_approval_card()
        self._drop_recovery_card()
        self._drop_reconcile_card()
        self._drop_budget_top_up_card()
        self.unwatch_questions()
        if self._history_pager is not None:
            self._history_pager.stop_watching()
        self._drop_question_cards()
        turn, self.turn = self.turn, None
        # 迟到终态仍按原回合认领。取消 ACK 后消费者也可能直接退出，没有最后一帧。
        self._retire_turn_id = turn_identity(turn)[1] if turn is not None else ""
        keep = self.keep_running_on_close()
        if turn is not None and keep:
            self._detach_and_keep(turn)
            return
        pending_ticket = getattr(self, "_active_dispatch", None)
        if pending_ticket is not None and pending_ticket.settled:
            pending_ticket = None
        if pending_ticket is not None:
            pending_ticket.request_cancel("close")
        assistant, self._assistant = self._assistant, None
        if turn is None:
            if pending_ticket is not None:
                # 派发还没收口：连接与跳板留到票据结算（成功回执→真实取消 / 未写→关闭），
                # 迟到回调只经票据收口，不碰已关闭/销毁的面板。
                self._closing_assistant = assistant
                if pending_ticket.cancel_token is not None:
                    self._close_cancel_token = pending_ticket.cancel_token
                    self._cancel_token = None
                    self._cancel_turn = None
                    self._retire_wanted = True
                else:
                    self._hop_instance()
                return
            if assistant is not None:
                try:
                    assistant.close()
                except Exception:  # noqa: BLE001
                    log.warning("Harness 客户端关闭失败（已忽略）", exc_info=True)
            # 没有在途回合：之后不会再有帧了，跳板与后台桥现在就交回 GUI 线程销毁。
            self._retire_relays()
            return
        # 有关窗取消要发：取消 RPC 放 worker，turn.close / assistant.close 的唯一状态
        # 留到回执回来再收（提前收会把还在路上的 turn.cancel 一起掐断，也收不到末帧）。
        self._hop_instance()
        self._closing_assistant = assistant
        if self._cancel_token is not None and self._cancel_turn is turn:
            self._close_cancel_token = self._cancel_token
            self._cancel_token = None
            self._cancel_turn = None
        else:
            try:
                work = self._cancel_work(turn)
            except Exception:  # noqa: BLE001 - 收口路径不许抛
                log.warning("关窗时准备取消 Harness 回合失败（已忽略）", exc_info=True)
                work = None
            if work is not None:
                token = self._start_async_rpc(
                    work,
                    lambda tok, result, error: self._on_cancel_ack(tok, turn, result, error),
                    "关窗取消")
                if token:
                    self._close_cancel_token = token
        if self._close_cancel_token is None:
            self._finish_close_cancel(turn, None)

    def _finish_close_cancel(self, turn, error) -> None:
        """关窗取消回执到齐（或没发出去）：此时才收口回合、登记退出通知并释放客户端。"""
        self._close_cancel_token = None
        self._cancel_token = None
        self._cancel_turn = None
        if error is not None:
            log.warning("关窗时取消 Harness 回合失败（已忽略）", exc_info=error)
        # 与修前同一条顺序：取消回执之后才 turn.close → 登记退出通知 → 关客户端。
        try:
            turn.close()
            if isinstance(turn, session_mod.HarnessTurn) and self._hop is not None:
                turn.on_exit_without_terminal(qt_delivery.channel(self._hop, "consumer_exited"))
                if turn._thread is None:
                    self._retire_relays()
        except Exception:  # noqa: BLE001
            log.warning("Harness 回合收口失败（已忽略）", exc_info=True)
        assistant, self._closing_assistant = self._closing_assistant, None
        if assistant is not None:
            try:
                assistant.close()
            except Exception:  # noqa: BLE001
                log.warning("Harness 客户端关闭失败（已忽略）", exc_info=True)
        if self._retire_wanted or not isinstance(turn, session_mod.HarnessTurn):
            self._retire_relays()

    def _retire_relays(self) -> None:
        """这一条接线不会再收到帧了：把跳板与后台桥交回 GUI 线程销毁。

        `deleteLater()` 由对象自己的线程（GUI）执行 `~QObject`，所以 worker 手里那份
        投递闭包（`qt_delivery.channel` 的属主引用）不再是析构的决定者。两者都挂在
        `QApplication` 下（`_qt_host`），即使这一步被漏掉，最坏也只是陪应用活到收尾。

        关窗取消还在飞时先记下"该收了"：此时收走跳板会丢掉取消回执与迟到的末帧，
        所以等 `_finish_close_cancel` 回来再收（不提前销毁唯一状态）。
        """
        if self._close_cancel_token is not None:
            self._retire_wanted = True
            return
        self._retire_wanted = False
        self._rpc_callbacks.clear()
        hop, self._hop = self._hop, None
        if hop is not None and isValid(hop):
            hop.deleteLater()
        bridge, self._background_bridge = self._background_bridge, None
        if bridge is not None and isValid(bridge):
            bridge.deleteLater()

    def _maybe_retire_relays(self, view) -> None:
        """关窗（或面板已销毁）之后第一条属于在途回合的终态/故障 = 最后一帧。

        只认那一轮的 id：换会话/重接留下的旧终态不是收口帧，跳板还要等真正那一帧。
        """
        destroyed = self._panel_destroyed()
        if not (self._closed or destroyed):
            return
        if view is not None and not destroyed:
            terminal_id = _terminal_turn_id(view)
            if self._retire_turn_id and terminal_id and terminal_id != self._retire_turn_id:
                return
        self._retire_relays()

    def keep_running_on_close(self) -> bool:
        """用户是否显式开启"关窗后任务继续跑"（默认关：关窗即停，不偷偷常驻）。"""
        return bool(session_mod._get(  # noqa: SLF001 - 同一个配置读取点
            self.panel.config, "assistant_keep_running_on_close", False))

    def _detach_and_keep(self, turn) -> None:
        """关窗保留：回合继续、服务保留；索引记 running 以便重接。

        **stdio 形态不 detach**：那条传输是"一个连接 = 一个进程"，把唯一订阅放掉会让
        服务端结束会话（R1 的 `serve --stdio` 就是单连接循环）。pipe 形态才真的
        `detach`（服务是独立进程，订阅放开它照样活着）。两种都只是"不再跟"，
        回合本身继续跑。
        """
        assistant = self._assistant
        transport = str(getattr(getattr(assistant, "_client", None), "transport", "")
                        or "")
        transport_kind = str(getattr(transport, "kind", "") or getattr(assistant, "transport", ""))
        if transport_kind != "stdio":
            try:
                if assistant is not None:
                    assistant.detach_all()
            except Exception:  # noqa: BLE001 - detach 失败也要把"还在跑"记下来
                log.warning("关窗 detach 失败（回合仍在跑）", exc_info=True)
        session_id, _ = turn_identity(turn, self.session_id or self._selected_session_id())
        sessions_mod.note_session(
            self.panel.config, session_id,
            state=sessions_mod.STATE_RUNNING, source=self.source or "panel",
            workspace=str(getattr(assistant, "workspace", "") or ""))
        # 把这条接线挂到进程级登记处：下一次打开面板接着看，不新开第二条连接。
        sessions_mod.keep(self.panel.config, session_id, assistant)
        self._assistant = None
        turn.close()
