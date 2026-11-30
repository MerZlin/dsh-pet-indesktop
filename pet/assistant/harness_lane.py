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

线程模型：`HarnessTurn.start()` 的消费线程只发排队信号；本模块的所有方法都在 GUI 线程
被调用（`on_view`/`on_terminal` 也是排队过来的），所以碰控件是安全的。
"""
from __future__ import annotations

import logging
import weakref
import types
import uuid

from PySide6.QtCore import QObject, Qt, QTimer, Signal, QSize
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QTextEdit

from . import budget_top_up as top_up_mod
from . import human_error
from . import background_view as background_mod
from . import harness_attachments as stage_mod
from . import harness_context as context_mod
from . import harness_history_ui as history_ui
from . import harness_projection as projection_mod
from . import harness_rewind as rewind_mod
from . import harness_session as session_mod
from . import harness_sessions as sessions_mod
from . import harness_usage as usage_mod
from . import jobs as jobs_mod
from . import memory_page as memory_page_mod
from . import plan_mode as plan_mode_mod
from . import problem_notice
from . import state_row as state_row_mod
from . import task_tree as task_tree_mod
from . import task_tree_view as task_tree_view_mod
from . import terminal_report as report_mod
from . import ui_prefs
from . import theme
from .chrome import tinted_icon
from .cards import ROLE_ASSISTANT, ROLE_USER, STATE_DONE, STATE_FAILED, STATE_STREAMING
from .decision_dock import DecisionCard, action_button
from ..chat import question_card as question_mod
from ..chat import terminal_reason as reason_mod
from ..harness_client import client as harness_client_mod
from ..harness_client.identity import SessionIdentity

log = logging.getLogger(__name__)

#: "气泡 → turn"记忆的上限（一条会话同时挂在屏上的轮次远小于它；最坏也只是少一个入口）。
MAX_TURN_BUBBLES = 256

#: 行上那句实时摘要最多这么多个字（一行、截断，不把整段输出搬进明细）。
LIVE_TEXT_LIMIT = 120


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

#: 「这一轮没人判过」在问题行上的**唯一**一句（D4.5-A8）。与状态行那句
#: （`terminal_report` 的「无法判定是否做成 · 缺少独立判据」）不是重复：那句说结论，
#: 这句说"你要补什么"，并挂着 Harness 终态自己点名的 `pendingItems` 原文。
INCONCLUSIVE_NOTICE = "这一轮没有独立判据判定过（未判定完成）"

#: 「这一轮明确没做完这些」在问题行上的那一句（H0-F13）。它与上面那句**不合并**：
#: 那句话说的是"没人判过"（结论未知），这句说的是"判过/到点了，还差这些"（已知缺口）。
PENDING_ITEMS_NOTICE = "这一轮还有没做完的项（下面逐条列出，不是「没人判过」）"

#: 桌宠镜像状态名。与 `pet.agent_link.assistant_mirror.MIRROR_STATES` 和
#: `panel._MIRROR_*` 是同一套词（`tests/test_assistant_harness_panel.py` 钉着这层对齐）：
#: 换词必须两边一起改，否则桌宠那边按 `unknown_state` 静默拒收。
MIRROR_WORKING = "working"
MIRROR_DONE = "done"
MIRROR_FAILED = "failed"
MIRROR_STOPPED = "stopped"

#: 面板"控制台状态行"的 kind（与 `panel.STATE_FAILED` 同值）。
STATE_BUSY = "busy"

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
APPROVAL_OPTION_OBJECT = "assistant-inline-action"
#: 卡面上那一行只回答一个用户问题："我点了允许，还会再问我吗"。
#: 完整范围（换工具/换目标/换会话、不写盘、硬守卫例外）不住这里——它在
#: `APPROVAL_ALLOW_SCOPE`，挂在这一行和「允许」按钮的悬浮提示上。
#: 卡面一句话、细则按需展开：一句话说不完的规则，用户看得见的那部分只会变成噪音。
#:
#: 「**同一个工具**的同一目标」这两个限定词缺一不可：grant 的覆盖判据是
#: 工具名 + 实现版本 + 策略代次 + 目标前缀（`crates/pet-permission/src/lib.rs::layer_b`），
#: 只写"同一目标"会让用户以为换一个工具碰同一个路径也不再问——那正好是这条授权
#: 想划清的那条线。
APPROVAL_SCOPE_FACT = "本次会话 30 分钟内，同一个工具的同一目标不再询问"

#: 两个出口的措辞（决策坞四张卡共用一套词）：否定一律「不允许」，肯定按**真实范围**
#: 说清是哪一种——这张卡发的是本会话 30 分钟的 session grant，写文件确认那一次是
#: 一次性的。用同一个"允许"盖住两种范围，用户点完不知道自己刚才同意了多大一片。
APPROVAL_ALLOW_TEXT = "允许并记住 30 分钟"
APPROVAL_DENY_TEXT = "不允许"

#: 完整 diff 折叠区的尺寸带：矮了读不全一行增删，高了会把卡片撑掉整块对话区。
#: 宽度不设限——它跟卡片走（布局里是 Expanding）。
APPROVAL_DIFF_MIN_HEIGHT = 96
APPROVAL_DIFF_MAX_HEIGHT = 220

#: 摘要折叠区的尺寸带：服务端没有真实 diff 时只展开**一行**操作摘要，那是摘要不是
#: diff，所以按内容收紧、用面板的常规 UI 字体（等宽字体 + 96px 灰框会让人以为读的是
#: 完整改动）。`APPROVAL_SUMMARY_LEAD` 是那句诚实标注，跟着摘要一起显示。
APPROVAL_SUMMARY_MIN_HEIGHT = 32
APPROVAL_SUMMARY_MAX_HEIGHT = 56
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
        font-size: 12px;
        padding: 6px 10px;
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
        font-size: 12px;
        padding: 6px 8px;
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
    "允许的范围：本次会话内 30 分钟，同一个工具的同一条目标（目录含它下面的路径）不再询问，"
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
    """终态这一格气泡按哪一档收口：``stopped`` / ``inconclusive`` / ``fail`` / ``finish``。

    为什么把这条判据单独拎出来：`inconclusive`（没人判过）与 `fail`（判过没通过）在
    四值里都是 `failed`，但**画法不许一样**——走 `fail` 就会在节点上写「失败：这一轮
    没做成」，与同一屏状态行的「无法判定是否做成」直接相反（C3 评审批 B P3）。
    四值封闭不变，这里只决定"用哪一种措辞与归属"。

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
    if view.job_view()["status"] == jobs_mod.STATUS_FAILED:
        return "fail"
    return "finish"


class _Hop(QObject):
    """把消费线程上的投影变化投到 GUI 线程。

    与 `panel._PrepareHop` 同一形态：**只投递、不判断、不持有面板**——载荷是一份不可变的
    投影快照（`harness_projection.Projection`），槽里只读它。
    """

    changed = Signal(object)
    finished = Signal(object)
    #: 连接/消费故障（H0-F06）：**独立**于 `finished` 的一路，因为它是"终态没到"，
    #: 把两者合并就等于用一次故障回调伪造一个 Harness 终态。
    fault = Signal(object)
    rewind_approvals = Signal(object, object)


class _QuestionHop(QObject):
    """把读线程上的 `question.request` 投到 GUI 线程。

    提问卡是 `QWidget`，只能在 GUI 线程建；而通知是在客户端读线程上被 `_publish` 出来的。
    这个跳板**只投递**（载荷是一条 `QuestionRequest`，不可变），槽里才碰控件。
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
    """折叠态直接可审批；允许范围与完整条款按需展开。

    **四张决策面共用一副骨架**（2026-11-22）：审批卡、Harness 提问、旧 `ask` 与写确认
    都是 :class:`~pet.assistant.decision_dock.DecisionCard`——小类目一行、16/500 问句、
    正文块、右端动作区，卡面 16/12 内距、行距 8。改前这一张自己拼了四段内距
    （`16/8/16/6`、`16/4/16/4`、`16/0/16/0`、`16/8/16/16`），同一排卡片里审批卡每一行
    都比别人高半格，问句与说明也不在同一条左缘（ops5.5 复核 P0②）。
    盾徽仍然站在"图形"那一格（`replace_glyph`），类目词走骨架的 kicker；`request_id` /
    `resolve` / `note_origin` / 允许·拒绝的 objectName 与回调一个都没动。
    """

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

        # 第三块：一句话范围 + 查看改动（骨架的正文块；左右 16 由卡给一次）
        info_row = QHBoxLayout()
        info_row.setContentsMargins(0, 0, 0, 0)
        info_row.setSpacing(8)
        self.info_label = QLabel("请确认", self)
        self.info_label.setObjectName("assistant-approval-info")
        self.info_label.setWordWrap(True)
        # 卡面一句话，完整规则挂悬浮提示（与「允许」按钮同一份 `APPROVAL_ALLOW_SCOPE`）
        self.info_label.setToolTip(APPROVAL_ALLOW_SCOPE)
        info_row.addWidget(self.info_label)
        self.view_changes = QPushButton("查看改动", self)
        self.view_changes.setObjectName("assistant-approval-view-changes")
        self.view_changes.setFixedSize(100, 24)
        self.view_changes.setCursor(Qt.PointingHandCursor)
        self.view_changes.setStyleSheet(f"""
            QPushButton {{
                background: transparent;
                color: {theme.PRIMARY};
                border: 1px solid {theme.PRIMARY};
                border-radius: 4px;
                font-size: 12px;
                padding: 2px 8px;
            }}
            QPushButton:hover {{
                background: {theme.PRIMARY};
                color: white;
            }}
        """)
        self.view_changes.clicked.connect(self._show_changes)
        info_row.addWidget(self.view_changes)
        self.add_body_layout(info_row)

        # 第四块：改动/摘要展开区（折叠态不占位；"查看改动"/"查看详情"展开）
        # 必须挂在卡片自己的布局里：脱离布局的子控件会停在 (0, 0) 浮在盾徽上。
        self._diff_display = QTextEdit(self)
        self._diff_display.setObjectName("assistant-approval-diff")
        self._diff_display.setReadOnly(True)
        self._diff_display.setVisible(False)
        self._diff_display.setMinimumHeight(APPROVAL_DIFF_MIN_HEIGHT)
        self._diff_display.setMaximumHeight(APPROVAL_DIFF_MAX_HEIGHT)
        self._diff_display.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._diff_display.setMinimumWidth(0)
        self._diff_display.setStyleSheet(_APPROVAL_DIFF_STYLE)
        # 摘要块住在骨架的正文块里：左右 16 由卡给一次（没有第二层外边距），所以它与
        # 问句、说明逐像素同一条左缘，收起时也不留下一截行内距。
        self.add_body(self._diff_display)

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

        # 非必要的内部状态
        self._request_id = ""
        self._request_summary = ""
        self._resolved = ""
        self._request_raw = {}
        self._summary_note = QLabel("", self)
        self._summary_note.hide()
        self._view_changes_obj = self.view_changes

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
    def _extract_target(summary: str, raw: dict | None = None) -> str:
        data = dict(raw or {})
        target = str(data.get("normalizedTarget") or "").strip()
        if target and target != "<unknown target>":
            return target
        text = str(summary or "").strip()
        _, sep, rest = text.partition(": ")
        body = rest if sep else text
        _, on_sep, tail = body.partition(" on ")
        if on_sep:
            cleaned = tail.strip()
            return "" if cleaned == "<unknown target>" else cleaned
        return ""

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
        target = self._extract_target(summary, data)

        # Wire 形态（如 `fs.read: fs.read on C:/work/a.md`）：保留中文真实动词与原始摘要信息
        if target and (" on " in text or ": " in text):
            if action == "exec":
                return f"允许肥鱼执行「{target}」（{text}）吗？"
            if verb:
                shown = target.replace("\\", "/").rsplit("/", 1)[-1] or target
                if shown.lower().endswith(".md"):
                    return f"允许肥鱼{verb}「{shown}」（{text}）吗？"
                return f"允许肥鱼{verb} {target}（{text}）吗？"

        # 中文简短摘要对 .md 文件做书名号包裹，但动词必须按实际动作，绝不把所有 .md 都说成写入
        md_match = re.match(r"^(写入|读取|执行)\s+[\'\"]?([^\s\'\"]+\.md)[\'\"]?$", text)
        if md_match:
            matched_verb, filename = md_match.group(1), md_match.group(2)
            return f"允许肥鱼{verb or matched_verb}「{filename}」吗？"

        return f"允许肥鱼{text}吗？"

    def _option(self, text: str, decision: str, tip: str) -> QPushButton:
        button = background_mod.inline_action(text, APPROVAL_OPTION_OBJECT, self)
        button.setObjectName(f"assistant-approval-{decision}")
        button.setProperty("decision", decision)
        button.setFixedHeight(background_mod.ROW_HEIGHT)
        button.setToolTip(tip)
        button.setAccessibleName(text)
        if decision == "deny":
            self._deny_confirm = background_mod.InlineConfirm(button, lambda: self._clicked(decision))
        else:
            button.clicked.connect(lambda _checked=False: self._clicked(decision))
        return button

    @staticmethod
    def _is_real_diff(raw) -> bool:
        """这一段载荷里到底有没有**统一 diff**（而不是一行操作摘要）。

        判据只看 diff/patch 正文里有没有 `--- ` / `+++ ` / `@@` 这类统一 diff 的行。
        `changeSummary`、或者被塞进 `diff` 字段的一行说明都不算：把它们画进等宽灰框里，
        用户会以为自己看的是完整改动（那是产品不诚实的另一种写法）。
        """
        data = raw or {}
        text = str(
            (data.get("diff") if isinstance(data, dict) else "")
            or (data.get("patch") if isinstance(data, dict) else "")
            or ""
        )
        return any(line.startswith(("--- ", "+++ ", "@@")) for line in text.splitlines())

    def _summary_line(self) -> str:
        """无真实 diff 时那一行：`仅操作摘要 · <目标>：<摘要>`（压成一行，永不冒充 diff）。"""
        raw = dict(self._request_raw or {})
        body = str(raw.get("changeSummary") or "").strip()
        if not body:
            # 服务端把一句说明塞进 diff/patch 时，如实当摘要用——它本来就不是统一 diff
            body = str(raw.get("diff") or raw.get("patch") or "").strip()
        if not body:
            body = str(raw.get("summary") or self._request_summary or "").strip()
        if not body:
            body = str(raw.get("toolName") or "").strip()
        body = " ".join(body.split())
        if body.startswith(("--- ", "+++ ", "@@")):
            # 一行摘要里出现 diff 标记就是假 diff（`_is_real_diff` 已判过，这里只兜底）
            body = ""
        target = self._extract_target(
            str(raw.get("summary") or self._request_summary or ""), raw)
        if target and target not in body:
            body = f"{target}：{body}" if body else target
        limit = 200
        if len(body) > limit:
            body = body[:limit].rstrip() + "…"
        return f"{APPROVAL_SUMMARY_LEAD} · {body}" if body else APPROVAL_SUMMARY_LEAD

    def _changes_payload(self) -> tuple[str, bool]:
        """返回 `(展示文本, 是否是真实 diff)`；没有真实 diff 就只给一行摘要。"""
        raw = dict(self._request_raw or {})
        if self._is_real_diff(raw):
            return str(raw.get("diff") or raw.get("patch") or ""), True
        return self._summary_line(), False

    @staticmethod
    def _view_label(has_diff: bool, *, opened: bool) -> str:
        """「查看改动」只留给真实 diff；一行摘要说的是「查看详情」。"""
        if has_diff:
            return "收起改动" if opened else "查看改动"
        return "收起详情" if opened else "查看详情"

    def _apply_changes_mode(self, has_diff: bool) -> None:
        """把展开区切成这一条请求真正需要的那一档（不继承上一条的模式）。"""
        display = self._diff_display
        if has_diff:
            display.setStyleSheet(_APPROVAL_DIFF_STYLE)
            display.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
            display.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            display.setMinimumHeight(APPROVAL_DIFF_MIN_HEIGHT)
            display.setMaximumHeight(APPROVAL_DIFF_MAX_HEIGHT)
        else:
            display.setStyleSheet(_APPROVAL_SUMMARY_STYLE)
            display.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
            # 一行摘要不该长出一条竖直滚动条（那是"框里还有东西"的假信号）
            display.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            display.setMinimumHeight(APPROVAL_SUMMARY_MIN_HEIGHT)
            display.setMaximumHeight(APPROVAL_SUMMARY_MAX_HEIGHT)

    def _fit_changes_height(self, has_diff: bool) -> None:
        """高度按内容收紧：真实 diff 至少 96px，一行摘要按行高压到 56px 以内。"""
        display = self._diff_display
        floor, cap = (
            (APPROVAL_DIFF_MIN_HEIGHT, APPROVAL_DIFF_MAX_HEIGHT) if has_diff
            else (APPROVAL_SUMMARY_MIN_HEIGHT, APPROVAL_SUMMARY_MAX_HEIGHT)
        )
        document = int(display.document().size().height())
        display.setFixedHeight(max(floor, min(cap, document + 18)))
        # 边框与内边距按**当前样式实测**（不猜）：文档还比视口高就补足那一点，
        # 否则一行摘要会被横向切掉半行字。
        chrome = max(0, display.height() - display.viewport().height())
        display.setFixedHeight(max(floor, min(cap, document + chrome + 2)))

    def _show_changes(self):
        """展开或收起卡片内的只读改动/摘要区。"""
        has_diff = self._is_real_diff(self._request_raw)
        if self._diff_display.isVisible():
            self._diff_display.hide()
            self.view_changes.setText(self._view_label(has_diff, opened=False))
            self._apply_changes_mode(has_diff)
            self._diff_display.setFixedHeight(
                APPROVAL_DIFF_MIN_HEIGHT if has_diff else APPROVAL_SUMMARY_MIN_HEIGHT)
            self.updateGeometry()
            return
        text, has_diff = self._changes_payload()
        self._apply_changes_mode(has_diff)
        self._diff_display.setPlainText(text)
        self._diff_display.verticalScrollBar().setValue(0)
        self._diff_display.setVisible(True)
        self.view_changes.setText(self._view_label(has_diff, opened=True))
        self._fit_changes_height(has_diff)
        self._diff_display.updateGeometry()
        self.updateGeometry()

    def _clicked(self, decision: str) -> None:
        if self._resolved or not self._request_id:
            return
        self.answered.emit(self._request_id, decision)

    def note_origin(self, text: str) -> None:
        """写一句"这条审批是谁问的"（空串 = 没有这一行，父回合自己的审批不写）。"""
        self._origin_text = str(text or "")
        # 立即更新 info_label 显示来源
        self._update_info_label()

    def _update_info_label(self):
        """info_label 只有一句话，完整规则永远在悬浮提示里（与「允许」按钮同一份）。"""
        if getattr(self, "_origin_text", ""):
            self.info_label.setText(self._origin_text)
        else:
            self.info_label.setText(APPROVAL_SCOPE_FACT)
        self.info_label.setToolTip(APPROVAL_ALLOW_SCOPE)
        self.info_label.show()

    def _render_pending_summary(self) -> None:
        # 新设计：不做额外操作，因为问句已经在 show_request 中设置
        pass

    # ---- 读 -------------------------------------------------------------
    def request_id(self) -> str:
        return self._request_id

    def is_resolved(self) -> bool:
        return bool(self._resolved)

    def show_request(self, request) -> None:
        """把一条审批画上去（`ApprovalRequest`：`summary` / `options` / `request_id`）。"""
        request_id = str(getattr(request, "request_id", "") or "")
        changed = request_id != self._request_id
        if changed:
            if hasattr(self, '_deny_confirm'):
                self._deny_confirm.reset()
            # 显示新请求时，隐藏之前的 diff 显示
            if hasattr(self, '_diff_display'):
                self._diff_display.setVisible(False)
        self._request_id = request_id
        self._request_raw = dict(getattr(request, "raw", None) or {})
        summary = str(getattr(request, "summary", "") or "")
        self._request_summary = summary
        # 转换为完整问句（按真实动作与目标）；用骨架的 `set_question`，问句那一行才会
        # 跟着显示出来（直接 `setText` 只改字，不管可见性）
        self._question_text = self._format_question(summary, self._request_raw)
        if self.question_label.text() != self._question_text:
            self.set_question(self._question_text)
        raw = self._request_raw
        has_diff = self._is_real_diff(raw)
        has_summary_fact = bool(
            has_diff
            or raw.get("diff")
            or raw.get("patch")
            or raw.get("changeSummary")
            or raw.get("normalizedTarget")
            or raw.get("toolName")
            or summary
        )
        # 一句话范围（或来源）+ 完整规则的悬浮提示，两个入口都走同一处
        self._update_info_label()
        # v3：一行摘要默认展示（不再把"看清"拆成一次点击）；只有**真实统一 diff**
        # 才保留「查看改动」这颗开关——大段 diff 默认铺开会把审批卡撑掉对话区。
        self.view_changes.setText(self._view_label(has_diff, opened=False))
        if has_diff:
            self.view_changes.show()
            self._diff_display.hide()
        elif has_summary_fact:
            self.view_changes.hide()
            self._diff_display.setVisible(False)
            self._show_changes()
        else:
            self.view_changes.hide()
            self._diff_display.hide()
        options = tuple(getattr(request, "options", ()) or ("allow", "deny"))
        self.allow_button.setVisible("allow" in options)
        self.deny_button.setVisible("deny" in options)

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
        self._resolved = note or "已答复"
        # 禁用并隐藏所有操作按钮（这一问已经有答案了，再点一次只会变成第二次答复）
        for button in (self.allow_button, self.deny_button):
            button.setEnabled(False)
            button.hide()
        # 隐藏 diff 显示
        if hasattr(self, '_diff_display'):
            self._diff_display.setVisible(False)
        self.set_hint(self._resolved)


def lane_for(panel):
    """面板的 Harness 协作对象（懒建；引擎关着时 ``None``）。

    缓存挂在面板自己的 `_harness_lane` 槽上（面板释放时一起消失），这样面板只需要
    一个字段和四行钩子，不必把这条引擎的接线再写进骨架。

    **关过窗的面板不再建新的**：`close_lane` 会在面板上留下一格墓碑，而迟到的终态/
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
        lane = HarnessLane(panel)
    except Exception:  # noqa: BLE001 - 建不出来 = 不可用，界面如实说
        log.warning("Harness 协作对象建不起来（这一轮不会派发）", exc_info=True)
        return None
    panel._harness_lane = lane
    return lane


def dispatch_lane_for(panel):
    if engine_mode(panel.config) == session_mod.ENGINE_OFF:
        return None
    return lane_for(panel)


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
        #: `用户气泡 → (会话, 分支, turn:…)`（提交那一刻记下；长消息在投影里没有 preview
        #: 时靠它绑）。**弱键**：气泡被销毁就自动消失，不替 Qt 拉着控件不放。
        self._turn_bubbles: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
        #: 这份接线已经为用户关窗收口了（`close`）。之后**不再建任何连接**：关窗取消的
        #: 终态是迟到的那一条（收口之后才到），懒建一份新接线就是重新拉起 `pet-harness`。
        self._closed = False
        self._hop = None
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
        #: 读线程 → GUI 线程的跳板（只在 GUI 线程建：它的线程归属决定槽在哪跑）。
        self._question_hop = None
        #: 已经订阅过的连接（`(client, unsubscribe)`）：共享连接换了一条要重新订。
        self._question_watch = None
        #: 「结果没核对」那张卡（与恢复卡分开：它记录事实，不发新回合）。
        self._reconcile_card = None
        #: 已经受理的**追加预算**（D3；`budget_top_up.Granted`，None = 没追加过）。
        #: 它决定两件事：这一条链还愿不愿意给"再追加"的入口，以及状态行上那句
        #: 「本轮已追加 1 次：+N 请求」。只在这一轮真的被受理之后才记。
        self._top_up = None
        #: 页内那张追加预算卡（不是弹窗；预算耗尽的那一轮才有）。
        self._top_up_card = None
        #: 输入栏上方活动坞里的那块**子任务视图**（D1；懒建，一个子任务都没有时整块收起）。
        self._task_tree = None
        #: 同一座坞里的**后台服务一栏**（L1 产品侧；懒建，没有服务时整块收起）。
        self._background_panel = None
        #: `background.*` 异步回音的跳板（只在 GUI 线程建；没有它就得在 GUI 线程等 20 s）。
        self._background_bridge = None
        #: 有没有一次读取在飞（同一时刻只派一次列表读取，避免连点堆请求）。
        self._background_busy = False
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
        self._retry_count = 0
        #: 这一轮"图片这件事"的构造事实（`HarnessContext`）；提交结果与终态到达时
        #: 用同一份重说（H0-F04）。没有图片的轮次是 ``None``。
        self._image_context = None
        #: 「需要确认」那条顶部常显带（懒建；没有待确认时整条收起）。
        self._need_confirm = None
        #: 最近一次连接/消费故障（`harness_session.TurnFault`）；有值说明这一轮的
        #: 结论**未知**——它不是终态，也不是失败。
        self.fault = None
        #: 上一次提交的请求快照：重试要"用原来那句话"，就靠这一份（不进磁盘）。
        self._last: dict | None = None
        #: 这一面板**此刻**的回合（记忆页来问；只读内存，不查库、不广播）。
        #: `session_id` 是线上那个（`session:<…>`），`turn_id` 是**回执里的真实 id**。
        self._memory_turn = memory_page_mod.TurnContext()
        #: 最近一次**属于当前那一轮**的终态（`(sessionId, turnId)`）。旧终态写不进来：
        #: 键对不上就什么都不做——那是"旧终态误作废新一轮"的正解。
        self._memory_finished = ("", "")

        #: 这一轮提交的验证档（`""` = 没有 spec，`command` / `artifacts` 见
        #: `harness_session.verification_default`）。终态那句结论按它说。
        self._verify_mode = ""
        #: 已提交或已打开的 Harness 会话，以及绑定时面板的产品会话 id。
        self.session_id = ""
        self._bound_panel_session_id = None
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
        没有 id 可认——那时宁可**没有**撤回入口，也不猜一条去撤别人的轮。
        """
        live = str(getattr(self.turn, "turn_id", "") or "")
        if live:
            return live
        return str(getattr(self.last_view, "turn_id", "") or "")

    def _remember_turn_bubble(self, bubble, turn) -> None:
        """记下"这一格用户气泡提交时的 `(会话, 分支, turn:…)`"。

        三格都取自**提交那一刻**的 `turn.identity`（真实身份），不是读取时从 lane 反推。
        只记 turn id 是不够的：切会话/换分支之后，旧气泡仍能被问到，而那时的投影已经是
        别人的——拿旧 turn 去解释新投影就是串会话（复审 P1）。
        """
        turn_id = str(getattr(turn, "turn_id", "")
                      or getattr(turn, "harness_turn_id", "") or "")
        if bubble is None or not turn_id:
            return
        identity = getattr(turn, "identity", None)
        session = str(getattr(identity, "session_id", "") or "")
        branch = str(getattr(identity, "branch_id", "") or "")
        self._turn_bubbles[bubble] = (session, branch, turn_id)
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

    def _current_recall_branch(self) -> str:
        """此刻**这一窗**该用的分支（撤回登记表是唯一真源，与 `identity()` 同一条）。"""
        try:
            from . import message_recall as recall_mod

            return str(recall_mod.current_branch(self.panel.config,
                                                 self.harness_session_id()) or "")
        except Exception:                      # noqa: BLE001 - 读不到就当作"核不准"
            return ""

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
        current_branch = self._current_recall_branch() or session_mod.BRANCH_DEFAULT
        if (branch or session_mod.BRANCH_DEFAULT) != current_branch:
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

            identity = assistant.identity(self.harness_session_id())
            return recall_mod.intents(tuple(client.projection(identity).events))
        except Exception:  # noqa: BLE001 - 读不到就是没有（不猜，也不抛到界面）
            log.info("读撤回身份失败（这一格不给入口）", exc_info=True)
            return ()

    def rewind_for(self, turn_id):
        session = self.harness_session_id()
        if not turn_id.startswith("turn:") or not session:
            return None
        assistant = self.assistant()
        if assistant is None:
            return None
        hop = self._hop_instance()
        return rewind_mod.ExecutionRewind(assistant.client(), assistant.identity(session),
                                          turn_id, hop.rewind_approvals.emit)

    def latest_rewind_turn(self):
        return self.rewind_turn if self._rewind_session == self.harness_session_id() else ""

    def _rewind_approvals(self, sink, pending):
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
            return False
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
        assistant, self._assistant = self._assistant, None
        try:
            close = getattr(assistant, "close", None)
            if callable(close):
                close()
        except Exception:  # noqa: BLE001 - 收口失败要说，但不把面板卡住
            log.warning("换引擎时收口旧接线失败（继续）", exc_info=True)
        self.panel._set_state("已切换执行引擎 · 下一条提问起生效（草稿都还在）")
        return True

    def assistant(self):
        """这一面板的那一份接线（懒建）。建不出来返回 ``None``（调用方判失败）。

        **收口之后就不再建**：关窗取消的终态是迟到的那一条（`close` 之后才到），它走的
        仍是既有的 `on_terminal` / `refresh_sessions` 那条路；在这里懒建一份新接线，就
        等于把 `pet-harness` 重新拉起来——stdio 形态下"关窗即停"于是漏了一个生命周期。
        收口之后每条要连接才能做事的路都按"接线不可用"早退（终态本身照常记账，落盘与
        视图都不经过这里）。
        """
        if self._closed:
            return None
        if self._assistant is None:
            self._assistant = self._reuse_kept()
        if self._assistant is None:
            try:
                self._assistant = session_mod.HarnessAssistant(self.panel.config)
            except Exception:  # noqa: BLE001 - 建不出来就是不可用，界面如实说
                log.warning("Harness 接线建不起来（这一轮不会派发）", exc_info=True)
                return None
        return self._assistant

    def _reuse_kept(self):
        """重开面板：先接回关窗时留下的那条连接，接不到才新建。

        用户选了「关窗继续跑」之后，那一轮还在 `pet-harness` 里跑、连接也还在
        （`HarnessLane.close` → `_detach_and_keep` 把它登记进了 `harness_sessions._KEPT`）。
        新建一条连接意味着**另起一个服务**：stdio 形态下第二个实例还会被 store lease
        直接拒，而上一轮的进度就读不回来了。所以懒建的第一件事是去登记处取。

        键是那条会话的线上 id（`harness_session_id` 的口径），条目自己还带配置目录，
        所以只在"同一条会话 + 同一个 profile/工作区"里接回；取到就跳过创建。
        探不通的登记由 `take` 丢弃并给出一句话，这里把它挂到页内提示行（不弹窗）。
        """
        product_session = self._selected_session_id().strip()
        if not product_session:
            return None
        kept = sessions_mod.take(
            self.panel.config, session_mod.session_token(product_session))
        if kept.assistant is not None:
            log.info("接回关窗时留下的那条 Harness 连接（%s）", product_session)
            return kept.assistant
        if kept.notice:
            self._note_kept_notice(kept.notice)
        return None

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
            return "执行引擎无法连接"
        return assistant.unavailable_reason() or assistant.submit_refusal()

    def _payload_extra(self, budget_top_up) -> dict | None:
        """本轮提交里除上下文以外的两个事实：追加预算（D3）与计划模式（H0-W76）。

        计划模式**只在「规划中 / 等批准」两态**声明：`executing` 是用户已经批准，
        闸门必须打开；`off` 一个键都不带，所以没有计划模式的回合载荷逐字节不变
        （`payloadDigest` 也不变）。

        为什么由产品声明而不是产品自己拦：默认引擎的工具在 Rust 进程里跑，产品这边的
        `plan_mode_refusal` 那一道闸**到不了**那边（`H0-W75-G5-LEGACY-14` §3.1 实测
        `fs_write` 直接写了文件）。所以产品只交事实（"这个会话现在在计划模式"），由
        Harness 把它落进**既有的**权限判据（`HG-PLAN-READONLY`，层 A 拒绝），不另造一套。
        """
        extra: dict = {}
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

            readonly = (plan_mode_mod.STATE_PLANNING, plan_mode_mod.STATE_AWAITING_APPROVAL)
            if str(self.panel.plan_state() or "") in readonly:
                extra["planMode"] = True
        except Exception:  # noqa: BLE001 - 读不到状态 = 本轮不声明（旧行为）
            log.warning("计划模式状态读不出来（本轮按没有计划模式提交）", exc_info=True)
        return extra or None

    def _hop_instance(self):
        if self._hop is None:
            hop = _Hop()
            hop.changed.connect(self.on_view, Qt.ConnectionType.QueuedConnection)
            hop.finished.connect(self.on_terminal, Qt.ConnectionType.QueuedConnection)
            hop.fault.connect(self.on_fault, Qt.ConnectionType.QueuedConnection)
            hop.rewind_approvals.connect(self._rewind_approvals, Qt.ConnectionType.QueuedConnection)
            self._hop = hop
        return self._hop

    # ------------------------------------------------------------ 记忆页的回合上下文
    def turn_context(self) -> "memory_page_mod.TurnContext":
        """这一面板此刻的回合（记忆页按归属来问；`finished` 只对当前那一轮成立）。"""
        turn = self._memory_turn
        finished = bool(turn.turn_id) and (
            (turn.session_id, turn.turn_id) == self._memory_finished)
        return memory_page_mod.TurnContext(turn.session_id, turn.turn_id,
                                           finished=finished)

    def _note_memory_terminal(self, view) -> None:
        """终态：只把**产生这份终态的那一轮**标成已结束（不改身份、不碰别的面板）。"""
        key = memory_terminal_key(view)
        if not key or key != self._memory_turn.turn_id:
            return
        self._memory_finished = (self._memory_turn.session_id, key)

    def _refresh_memory_page(self) -> None:
        """一次终态通知：**这一个面板**的记忆页开着才重画（重画才读库）。

        复用已有的对象链（面板 → 页内宿主 → 六页 → 记忆页壳），不走进程级广播：
        别的面板、别的 store 的页面碰不到。页面关着就什么都不做——下次打开时 `load()`
        会自己拉到真值，所以既不是轮询，也不需要常驻订阅。
        """
        host = getattr(self.panel, "settings_host", None)
        window = getattr(host, "_ai_window", None)
        widget = getattr(window, "memory_widget", None)
        freshen = getattr(widget, "refresh_if_visible", None)
        if callable(freshen):
            freshen()

    # ------------------------------------------------------------ 发送
    def send_text(self, text: str, *, display_text: str = "", attachment=None,
                  clear_input: bool = False, attachment_paths=None) -> bool:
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
        shown = str(display_text or "").strip() or body
        assistant = self.assistant()
        refusal = self._unavailable_text(assistant)
        turn_id = uuid.uuid4().hex
        staged = None
        if not refusal:
            # 附件先落进工作区：正文里写的路径必须真的指向一份能与源文件逐字节比对的
            # 文件，所以复制失败时**这一句根本不发**（原因贴在持久问题行上）。
            staged = self._stage_attachments(assistant, turn_id, attachment_paths)
            if staged is None:
                return False
        context = context_mod.build(
            panel.config,
            session=panel.session,
            user_text=body,
            display_text=shown,
            attachment=attachment,
            files_text=staged.text_block() if staged is not None else "",
            files=staged.relative_paths() if staged is not None else (),
            # 图片交给 Harness 按**模型声明**决定发不发（D4.5-A9）。产品只交副本引用，
            # 不在这里判能力，也不读图片字节。
            images=stage_mod.image_candidates(
                staged.files if staged is not None else ()),
            plan=self._plan_for_context(),
            plan_mode_text=plan_mode_mod.harness_instruction(self.panel.plan_state()),
        )
        self._last = {"user_text": body, "display_text": shown}
        panel._mirror_publish(MIRROR_WORKING)
        if clear_input and panel.input_text().strip() == body:
            panel.set_input_text("")
        user_bubble = panel._add_bubble(ROLE_USER, shown)
        bubble = panel._add_bubble(ROLE_ASSISTANT)
        bubble.set_state(STATE_STREAMING)
        # 用户亲手展开/收起思考 → 记住这一偏好（下一轮重建投影时仍是这一档）。
        bubble.thinking_preference.connect(self._remember_reasoning_preference)
        # 工具步骤的展开态与思考**成对**接在这一处：两块折叠区是同一类偏好，只接一个
        # 就会出现"思考记得住、步骤记不住"（`cards.StepBar.expansion_preference`）。
        bubble.steps_preference.connect(self._remember_steps_preference)
        # 交出去之前不写「正在等模型」：这一句此刻还不是事实（P2-2）。受理在同一处
        # `_dispatch` 里换成 `BUSY_STATE_TEXT`。
        panel._set_state(SUBMIT_STATE_TEXT, kind=STATE_BUSY)
        panel._set_busy(True)
        panel._sync_header_title()
        self._drop_recovery_card()
        self._drop_reconcile_card()
        self._report_unmapped(context)
        self._report_image_transport(context, assistant)
        if refusal:
            self._note_image_outcome(submitted=False)
            self._fail(f"执行引擎不可用：{refusal}；这一句没有发出去")
            return False
        return self._dispatch(context, shown, assistant=assistant, turn_id=turn_id,
                              attachment_paths=attachment_paths or (), staged=staged,
                              user_bubble=user_bubble)

    def _unavailable_text(self, assistant) -> str:
        """这一轮派不出去的原因（空串 = 可以派）；**只算一次**，发送口与派发口同源。"""
        if assistant is None:
            return "执行引擎无法连接"
        return assistant.unavailable_reason() or ""

    def _stage_attachments(self, assistant, turn_id, paths):
        """把这一轮的附件复制进工作区 → `StageResult`；失败返回 ``None``（并已说清）。"""
        snapshot = tuple(paths or ())
        if not snapshot:
            return stage_mod.StageResult(True)
        workspace = str(getattr(assistant, "workspace", "") or "")
        # X6：`stage()` 内部会顺手按条数清一次旧回合目录。账本里还引用着的回合是
        # "重试还要用的那一份"——先把它们 pin 上，否则这次清理可能把它当旧副本收走
        # （`prune` 只看 pin 与副本身份，不看界面有没有正在显示）。
        self._pin_ledger_turns(workspace)
        result = stage_mod.stage(workspace, turn_id, snapshot)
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

    def _ledger_turn_ids(self) -> tuple:
        """附件账本里还引用着的回合 id（读不出来就是空：清理会因此更保守）。

        判据只有一处：账本是 `panel._attachment_ledger()` 那一份（每会话一份、与旧引擎
        同一个 `AttachmentLedger`）。这里**不解析磁盘现状**——账本说没有就是没有，
        说读不出来也不拿目录名猜（猜错就是删用户还要用的那份）。
        """
        try:
            ledger = self.panel._attachment_ledger()
        except Exception:  # noqa: BLE001 - 读不出账本 = 没有可引用的回合
            log.warning("附件账本读不出来（这一轮不据它保留副本）", exc_info=True)
            return ()
        if ledger is None or not getattr(ledger, "enabled", False):
            return ()
        try:
            return tuple(str(getattr(turn, "turn_id", "") or "") for turn in ledger.turns())
        except Exception:  # noqa: BLE001 - 同上
            log.warning("附件账本解析不出回合 id（这一轮不据它保留副本）", exc_info=True)
            return ()

    def _pin_ledger_turns(self, workspace) -> None:
        """把账本仍引用着的回合**声明**成活着（清理时永不收），并释放已不再引用的那些。

        **pin 的语义就是"还引用着"**：账本只留最近 `MAX_TURN_RECORDS` 轮，被它淘汰掉的
        回合如果继续 pin 着，那一份副本就再也不会有谁来收——工作区会为一个已经没人记得
        的回合永久留一份附件。所以这里按**当前账本**重算一次引用集合：缺的补上，
        不在集合里的撤掉（`unpin` 幂等；撤掉之后那份副本就回到正常的上界清理里）。
        """
        # 名字必须与 `pin()`/`unpin()` 用的是**同一套**清洗（`_turn_name`），否则撤掉的
        # 是另一个名字：这一对入口的对称性比"不碰别的模块的私有函数"更重要。
        live_names = {name for name in
                      (stage_mod._turn_name(turn) for turn in self._ledger_turn_ids())
                      if name}
        try:
            pinned = set(stage_mod.pinned_turns(workspace))
        except Exception:  # noqa: BLE001 - 读不出已 pin 的清单就只补不撤（宁可多留）
            log.warning("已 pin 的回合读不出来（这一次只补不撤）", exc_info=True)
            pinned = set()
        for name in pinned - live_names:
            try:
                stage_mod.unpin(workspace, name)
            except Exception:  # noqa: BLE001 - 撤不掉只会多留一份，不拦这一轮
                log.warning("附件副本的旧引用没能撤销（%s）", name, exc_info=True)
        for name in self._ledger_turn_ids():
            if not name:
                continue
            try:
                pinned_ok = stage_mod.pin(workspace, name, reason="附件账本仍引用这一轮")
            except Exception:  # noqa: BLE001 - pin 失败本身是一件要看见的事实
                log.warning("附件副本的引用没能记下（%s）", name, exc_info=True)
                pinned_ok = False
            if not pinned_ok:
                self.panel._show_attachment_problem(
                    f"附件副本的引用关系没能记下来（{name}）：下一次清理有可能把它当成"
                    "旧副本收回；重试之前请先确认工作区的 .dsh-attachments 里那份还在。")

    def _prune_staged(self, workspace, *, turn_id: str = "") -> None:
        """按**账本里还活着的回合**清一次旧副本，并把删不掉的如实说出来（X6）。"""
        live = self._ledger_turn_ids()
        if turn_id:
            live = live + (str(turn_id),)
        try:
            outcome = stage_mod.prune(workspace, live_turns=live)
        except Exception as error:  # noqa: BLE001 - 清理失败不许弄坏这一轮
            log.warning("附件副本清理失败（这一轮照常）", exc_info=True)
            self.panel._show_attachment_problem(
                f"旧附件副本没能清理（{type(error).__name__}）：工作区会继续占着磁盘空间。")
            return
        self._report_prune_problems(outcome)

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

    def _report_image_transport(self, context, assistant=None, *, submitted=None,
                                over_budget: bool = False) -> None:
        """图片到底发了没有，**当面说清**（D4.5-A9 / H0-F04）。

        判据与交给 Harness 的那份声明同源（`harness_session.image_input_declared` →
        `chat.agent_screen.vision_route`）。两条纪律（F04 修的就是这两处）：

        1. **声明读真值，不读"参数在不在"**。修前判据是
           `"--capabilities" in " ".join(capability_args(provider))`：另一配视觉端点
           那条路由返回的正是 `{"imageInput": false}`（明确不支持），却因此被当成
           支持，通知随即说"已按你的设置作为图片随请求发送"——一个字节都没发。
        2. **提交之前只说"计划"**。这句话的调用点在 `_dispatch` 之前，那时还不知道
           这一句会不会被受理；`submitted=None` 因此落在「计划」那一档。真的发没发由
           提交结果（`submitted=True/False`）与终态（`over_budget`）决定。

        六分支见 `harness_context.image_transport_state`：支持 / 不支持 / 未声明 /
        坏图 / 超预算 / 提交失败。
        """
        images = list((getattr(context, "structured", {}) or {}).get("attachmentImages") or ())
        if not images:
            self._image_context = None
            return
        # 记下这一轮"图片这件事"的构造事实：提交结果与终态到达时要用同一份重算，
        # 不许在别处再拼一遍。
        self._image_context = context
        count = len(images)
        declared = None
        try:
            from .harness_session import image_input_declared

            settings = self.panel.config.chat_settings()
            provider = getattr(settings, "active_config", None)
            declared = image_input_declared(provider, config=self.panel.config)
        except Exception:  # noqa: BLE001 - 读不出设置就按"未声明"说（不替用户下结论）
            declared = None
        # 坏图那一档：候选里有几份**没能变成** `payload.attachments` 的一项
        # （副本拿不出相对路径或摘要）——那几份确定没送出。
        usable = sum(1 for item in images if str(item.get("sha256") or "").strip())
        refused = max(0, count - usable)
        # H0-W5b①：图片没以原生视觉送出时，模型到底拿到了什么。判据是**真实探针**
        # （本机有没有可用的本地 OCR），不是"参数在不在"——`unavailable` 与
        # `not_wired` 是两句不同的话，用户要做的下一步也不同。
        from . import image_degrade as degrade_mod

        degrade_state, engine_note = degrade_mod.fallback_fact()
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

    def _dispatch(self, context, display_text: str, *, recovery_text: str = "",
                  nonce_suffix: str = "", assistant=None, turn_id: str = "",
                  attachment_paths=(), staged=None, budget_top_up=None,
                  user_bubble=None) -> bool:
        assistant = assistant if assistant is not None else self.assistant()
        reason = self._unavailable_text(assistant)
        if assistant is None or reason:
            self._note_image_outcome(submitted=False)
            self._fail(f"执行引擎不可用：{reason}；这一句没有发出去")
            return False
        panel = self.panel
        # 上一轮要是"跟丢了"（故障后 turn 还在），这里先收口再开新的——否则那条连接
        # 占用与消费线程会留在原地，而面板已经开始下一轮（H0-F06 之后 `_busy` 为
        # False，用户可以直接再发一句）。故障那条问题行**不撤**：上一轮的结果仍未确认
        # 这件事要留着，谁也没核对过。
        stale, self.turn = self.turn, None
        if stale is not None:
            try:
                stale.close()
            except Exception:  # noqa: BLE001 - 收口旧回合失败不影响新的一轮
                log.info("收口上一轮失败（已忽略）", exc_info=True)
        # 上一轮还挂着的提问卡随它一起作废：那一问的等待者已经不在了。
        self._drop_question_cards()
        session_id = self._selected_session_id(bind=True)
        turn_id = str(turn_id or "") or uuid.uuid4().hex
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
        self._register_job(turn_id, display_text)
        try:
            verification = session_mod.verification_default(panel.config, assistant.workspace)
        except session_mod.VerifyConfigError as exc:
            # 写坏了的判据是一条**配置错误**，不是"这一轮没有判据"（W30-N07 裁决 §4/§6）。
            # 交上去会被 Harness 收成中性第五态，等于让那个终态替用户吞掉一个错，
            # 而且表面上"没有判据"的用例全都照样通过。所以在提交之前就停下并说清哪里坏了。
            log.warning("Harness 回合的验证判据写坏了：这一轮不提交", exc_info=True)
            self._fail(str(exc))
            return False
        # 这一轮"怎么算做成"只有一处来源：`assistant_harness_verify`（三态见
        # `verification_default`：显式命令 / 缺省·空白·off → 不声明 / 写坏了 → 被拒）。
        # 档位记下来是为了终态那句结论：产物档要如实说"核对的是产物、没做功能检查"。
        # 没有 `mode` 键的命令 spec 在 Rust 那边就是 command 档（缺省值），这里按同一
        # 口径归一，不另判一套。
        if verification is None:
            self._verify_mode = ""
        else:
            self._verify_mode = str(verification.get("mode") or "command")
        # 账本先记（与旧引擎同一条时机）：提交被拒/进程崩了也能按原附件重试；
        # 清场要等**真的派出去**之后（见下）。
        self._record_attachments(turn_id, context, display_text, attachment_paths,
                                 staged=staged,
                                 workspace=str(getattr(assistant, "workspace", "") or ""))
        hop = self._hop_instance()
        turn = None
        try:
            turn = assistant.submit_turn(
                str(getattr(context, "structured", {}).get("userText", "") or ""),
                session_id=session_id,
                turn_id=turn_id,
                nonce=f"{turn_id}{nonce_suffix}",
                verification=verification,
                context=context,
                recovery_text=recovery_text,
                # 追加预算（D3）走载荷里那一个字段：`payload_extra` 是
                # `harness_context.payload_for` 的既有入口，所以这里只多传一份数据，
                # 不新造第二条提交路径。计划模式（H0-W76）走**同一个**入口，理由相同。
                payload_extra=self._payload_extra(budget_top_up),
                on_view=hop.changed.emit,
                on_terminal=hop.finished.emit,
                on_fault=hop.fault.emit,
            )
            turn.submit()
        except Exception as exc:  # noqa: BLE001 - 提交失败必须当场说，且不留"运行中"
            log.warning("Harness 回合提交失败：%s", exc)
            # 图片那一句此时「提交失败」是确定的事实（H0-F04）。
            self._note_image_outcome(submitted=False)
            if turn is not None:
                # 这一轮已经占住了连接（stdio 共享连接从提交起就占用）：失败也必须还回去，
                # 否则之后每一次提交都会被自己上一轮的残留占用挡掉。
                turn.close()
            if budget_top_up:
                # 追加被拒（D3）：Harness 的理由要**原样**让用户读到——"已经追加过一次"
                # 与"这一轮不是预算停的"是两件不同的事，而两者都要给出下一步。
                sentence = top_up_mod.refusal_text(
                    top_up_mod.refusal_code_from_error(exc))
                self._fail(sentence)
                self.panel._set_state(sentence, kind=STATE_FAILED, tooltip=str(exc))
                return False
            self._fail(human_error.text(exc, hint="点「重试」把这一句再发一次"))
            return False
        self.turn = turn
        # 到这里 `turn.submit()` 已经不带异常返回：Harness 收下了这一轮，所以状态行可以
        # 从「正在提交」换成「正在等模型」——这才是那句话成立的时刻（P2-2）。放在这里而
        # 不是发送口，是因为受理发生在这一格；放在 `turn.start()` 之前，是因为受理与
        # 开始消费是两件事，被拒的那一轮永远走不到下行，也就不该说自己在等模型。
        self.panel._set_state(BUSY_STATE_TEXT, kind=STATE_BUSY)
        # 撤回身份：**提交这一格的那一刻**就知道它是哪个 `turn:…`（不靠正文猜）。
        # 它是长消息（投影里没有 preview）时唯一的绑定证据，见 `recall_action`。
        self._remember_turn_bubble(user_bubble, turn)
        self._rewind_session, self.rewind_turn = turn_identity(turn, session_id)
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
        # 消费启动后才在本轮连接挂提问订阅（读线程只排队，卡在 GUI 线程建）。
        self.watch_questions(turn.client)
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
        return True

    def _record_attachments(self, turn_id: str, context, display_text: str, paths,
                            *, staged=None, workspace=None) -> None:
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
            self.panel._record_turn_attachments(
                turn_id=turn_id,
                text=str(getattr(context, "structured", {}).get("userText", "") or ""),
                display_text=display_text,
                paths=list(paths),
                # D4.5-A11：副本那份事实（工作区相对路径/副本 digest/size/根）一起落账，
                # 否则"模型到底收到哪一份"事后不可查。
                staged=staged,
            )
        except Exception:  # noqa: BLE001 - 记账是旁路，炸了也不许吞掉这一轮
            log.warning("Harness 回合的附件记账失败（这一轮照常发送）", exc_info=True)
            return
        if root:
            self._pin_ledger_turns(root)
            self._prune_staged(root, turn_id=turn_id)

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

    def _fail(self, message: str) -> None:
        panel = self.panel
        bubble = panel._active_bubble()
        if bubble is not None:
            bubble.fail(message)
        panel._settle_turn_job("failed", error=message)
        self.turn = None
        panel._active_request_id = None
        panel._set_busy(False)
        panel._mirror_publish(MIRROR_FAILED)
        panel._set_state("失败", kind=STATE_FAILED, tooltip=message)

    # ------------------------------------------------------------ 重试 / 继续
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
        if self.turn is not None:
            return False      # 还有一轮在跑：不叠第二个回合
        turn, refusal = self.panel._retry_attachment_turn(last["display_text"])
        if refusal:
            self.panel._show_attachment_problem(refusal)
            return False
        self._retry_count += 1
        if turn is not None:
            # 账本里有这份记录：面板那条入口会把原附件重新挂上，并走同一条发送路径
            # （`_send_text` → 本协作对象的 `send_text`），所以复制/记账/清场只有一份实现。
            return self.panel._retry_with_original_attachments(turn)
        context = context_mod.build(
            self.panel.config,
            session=self.panel.session,
            user_text=last["user_text"],
            display_text=last["display_text"],
            plan=self._plan_for_context(),
            plan_mode_text=plan_mode_mod.harness_instruction(self.panel.plan_state()),
        )
        self.panel._add_bubble(ROLE_ASSISTANT).set_state(STATE_STREAMING)
        self.panel._set_state("正在重试…", kind=STATE_BUSY)
        self.panel._set_busy(True)
        self._drop_recovery_card()
        self._drop_reconcile_card()
        return self._dispatch(context, last["display_text"],
                              nonce_suffix=f":retry{self._retry_count}")

    def continue_turn(self) -> bool:
        """「继续」：同一会话/分支上新开一轮，把上一轮的事实带进去（不重放旧动作）。"""
        last = self._last
        view = self.last_view
        if not last or view is None or not view.is_terminal or self.turn is not None:
            return False
        recovery = context_mod.continuation_text(view)
        context = context_mod.build(
            self.panel.config,
            session=self.panel.session,
            user_text=last["user_text"],
            display_text=last["display_text"],
            recovery_text=recovery,
            plan=self._plan_for_context(),
            plan_mode_text=plan_mode_mod.harness_instruction(self.panel.plan_state()),
        )
        self.panel._add_bubble(ROLE_ASSISTANT).set_state(STATE_STREAMING)
        self.panel._set_state("正在接着做…", kind=STATE_BUSY)
        self.panel._set_busy(True)
        self._drop_recovery_card()
        self._drop_reconcile_card()
        return self._dispatch(context, last["display_text"],
                              recovery_text=recovery,
                              nonce_suffix=f":continue{self._retry_count + 1}")

    def _remember_reasoning_preference(self, expanded: bool) -> None:
        """思考展开偏好落进配置（界面状态，不是会话事实）。"""
        session_mod.set_reasoning_preference(self.panel.config, bool(expanded))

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
           的 durable 记录判（一次一轮），产品这边不预判也不吞理由。
        3. **被拒不许记成已追加**。只有 `_dispatch` 返回 True（提交被受理）才记下这次
           追加；被拒时把 Harness 的理由上状态行，并保持"没追加过"。
        """
        offer = self._top_up_offer()
        last = self._last
        if offer is None or not last or self.turn is not None:
            # 没有可追加的一轮 / 上一轮还在跑：一个回合都不提交（叠第二个回合是另一种故障）。
            return False
        recovery = context_mod.continuation_text(self.last_view)
        context = context_mod.build(
            self.panel.config,
            session=self.panel.session,
            user_text=last["user_text"],
            display_text=last["display_text"],
            recovery_text=recovery,
            plan=self._plan_for_context(),
            plan_mode_text=plan_mode_mod.harness_instruction(self.panel.plan_state()),
        )
        self.panel._add_bubble(ROLE_ASSISTANT).set_state(STATE_STREAMING)
        self.panel._set_state("正在接着做…", kind=STATE_BUSY)
        self.panel._set_busy(True)
        self._drop_recovery_card()
        self._drop_reconcile_card()
        accepted = self._dispatch(
            context, last["display_text"],
            recovery_text=recovery,
            nonce_suffix=f":topup{self._retry_count + 1}",
            budget_top_up=top_up_mod.ask_payload(offer),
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
        if current is not None and current.action_button.text() == offer.action_text:
            current.setVisible(True)
            return      # 同一张卡、同一句话：不重建（重建会把焦点与滚动位置抖一下）
        self._drop_budget_top_up_card()
        card = BudgetTopUpCard(
            self.panel.conversation_body,
            offer=offer,
            on_top_up=self.grant_budget_top_up,
            # 「不加预算，新开一轮」走的是既有的「继续」：那条路径从没有变过，
            # 也不该因为多了这一次追加就少掉一个出口。
            on_keep=self.continue_turn,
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
        * 会话相同再看分支：登记表里有撤回记录才比分支。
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
            from . import message_recall

            current = message_recall.current_branch(self.panel.config, session or
                                                    self.harness_session_id())
        except Exception:  # noqa: BLE001 - 读不到登记表 = 没有撤回记录，按原样处理
            return False
        return bool(current) and branch != current

    def on_view(self, view) -> None:
        """投影变化 → 气泡（正文/思考/工具行）、任务进展与审批卡（GUI 线程）。"""
        if view is None:
            return
        if self._view_belongs_elsewhere(view):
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

    def _plan_for_context(self):
        """本分支日志里最后一次 `plan.update` 的输出 → 计划快照（X12）。

        计划只有一份事实：模型写下它那一次工具结果的输出字节。它由投影从 canonical
        事件里折出来（`HarnessProjection.plan_snapshot`），读口是 `blob.read`（作用域由
        服务端判）。所以这里既不读磁盘账本，也不自己判"这一份能不能看"。
        """
        return self.plan_snapshot()

    def on_terminal(self, view) -> None:
        """终态：气泡收口 + 任务结算 + 失败/预算给重试或继续（全部来自同一份投影）。"""
        if view is None:
            return
        if self._view_belongs_elsewhere(view):
            return
        panel = self.panel
        # 真终态到了：此前那条"连接中断/等不到终态"的故障不再成立（H0-F06）。
        self.fault = None
        panel._clear_problem(PROBLEM_FAULT)
        # 这一轮结束了：**只**结束自己那一轮（旧终态不碰新的），再通知本面板那一页
        # 一次——它开着才重画（重画才读库），关着就等下次打开。
        self._note_memory_terminal(view)
        job = view.job_view()
        bubble = panel._active_bubble()
        usage = self._turn_usage(view)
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
            elif verb == "fail":
                bubble.fail(job["error"] or view.summary or "这一轮没有做成")
            else:
                bubble.finish(view.answer_text)
            # 逐请求明细挂在同一格气泡的悬停上：一行汇总在状态行，明细在 hover，
            # 两者都来自刚取的这一回合的账（`usage.query`），不从事件流里另拼一份。
            # 模型额度那段（`notes` 原文 + 真的交给 Harness 的输出额度）接在同一处：
            # 它也是"这一轮的数字到底是多少"的诊断，不该另开一个面。
            detail = "\n\n".join(part for part in (
                usage_mod.tooltip(usage), report_mod.model_limit_detail(limits)) if part)
            if detail:
                bubble.setToolTip(detail)
        if view.terminal_state == "cancelled":
            outcome = "cancelled"
            mirror = MIRROR_STOPPED
            # W9-UX：这一轮是停下来的 → 回合队列保留但**不自动派发**（停止优先于队列）。
            panel.hold_queue()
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
        self._drop_approval_card()
        self._conclude_question_cards()
        self.turn = None
        self.last_view = view
        sessions_mod.note_session(
            self.panel.config, self.harness_session_id(),
            terminal=view.terminal_state, state=sessions_mod.STATE_IDLE,
            turns=max(1, len(view.tools) and 1 or 1),
            workspace=str(getattr(self._assistant, "workspace", "") or self.panel.live_harness_workspace()),
        )
        self.text = ""
        self.reasoning = ""
        panel._active_request_id = None
        # 追加花在哪一轮上：追加之后的第一条视图/终态到达时才拿得到这个 id。
        self._note_top_up_turn(view)
        panel._mirror_publish(mirror)
        panel._set_busy(False)
        # 状态行 = 结论 + 这一回合的用量汇总 + 模型额度被补/被裁的那一句（同一行，
        # 每一项取不到就不加）。用量与额度都是旁路：`_turn_usage` 与
        # `model_limit_state` 永不抛，两样都没有时这一行与改造前逐字相同。
        # 第五终态（`delivered_unverified`）：正文就是答复，这一行**什么都不说**。
        # 不能说「完成」——这一轮没有任何判据；也不能贴「已答复，未独立核验」——那是
        # 内核词汇。用量已经在输入框下面那行小字里（用户口径：`本对话 12k tokens`），
        # 在这里再报一遍就是同一件事说两个地方。整行收起，高度还给内容。
        silent_state = outcome == jobs_mod.STATUS_DELIVERED_UNVERIFIED
        state = "" if silent_state else (conclusion or "完成")
        usage_line = "" if silent_state else usage_mod.summary_line(usage)
        # 额度那一句**留着**：它说的是"你要的输出上限被裁了"，是一条可得可查的事实，
        # 不是对结果的评价。吞掉它就等于让用户以为自己拿到的是满额。
        limit_line = report_mod.model_limit_state(limits)
        # 结论行的依据（tooltip）由投影给（`summary_detail`），目前两种事实会填它：
        # ①"原因码认不出"（D4.5-A8 开口-1，带原始码与"怎么查"）；②第五终态
        # 「已答复，未独立核验」（W30-N07，点明本轮未设置独立判据 + Harness 原话）。
        # W9-UX §3.10：配色档也由投影给（`summary_kind`）——「没人判过」是中性档，
        # 面板不再从原因码自己推一遍（推一遍就是第二个真相）。
        panel._set_state(
            # 追加过就带上「本轮已追加 1 次：+N 请求」（D3 第③条：这一句必须如实出现在
            # 状态行上）。没追加过时 `with_top_up` 原样返回，这一行与改造前逐字相同。
            state_row_mod.with_top_up(
                " · ".join(part for part in (state, usage_line, limit_line) if part),
                self._top_up),
            kind=str(getattr(view, "summary_kind", "") or ""),
            tooltip=str(getattr(view, "summary_detail", "") or ""))
        self._show_recovery_card(view)
        # H0-W76 ④：把 harness 交出来的计划稿交给产品状态机，并刷一次计划 UI——
        # 默认引擎上"计划卡始终不出现"就是从这一格断的（没有 `submit_plan` 工具，
        # 却没有第二条把计划交上去的路）。
        self._adopt_harness_plan()
        panel.refresh_sessions()
        panel._scroll_to_bottom_soon()
        # 记忆页唯一的一次通知：这一轮结束了，**本面板**那一页开着才重画（重画才读库）。
        self._refresh_memory_page()

    def _adopt_harness_plan(self) -> None:
        """把 harness 的 `plan.update` 快照交给产品状态机（**只在规划态**，因此只交一次）。

        为什么需要这一格（H0-W76 ④）：默认引擎的工具面里**没有** `submit_plan`——那是产品
        自己的工具，只在旧引擎上。于是 `/plan` 之后 `plan-mode/<sid>.json` 永远是空稿，
        `plan_card.card_visible` 要求"有步骤"，计划卡自然一次都不出现（W75 §3.1 第 2 点）。

        交法不是"再存一份计划"，而是**喂同一个出口**：`plan_mode.submit` 是"提交计划"
        的唯一函数（旧引擎由 `submit_plan` 工具调它），提交后状态是
        `awaiting_approval`——所以下一次回合不会再提交一遍（判据就是状态本身），用户点
        「开始执行」走的也是同一个 `approve`。计划正文只有一份落点
        （`plan-mode/<sid>.json`），harness 的 `plan.update` 在这台引擎上只是它的喂料。

        失败不阻断任何东西：计划稿采纳是旁路，卡晚一拍出现也不会让文件被写掉。
        """
        try:
            from . import plan_mode as plan_mode_mod

            panel = self.panel
            session_id = panel._current_session_id()
            if not session_id or panel.plan_state() != plan_mode_mod.STATE_PLANNING:
                return
            snapshot = self.plan_snapshot()
            steps = [str(getattr(item, "text", "") or "").strip()
                     for item in (getattr(snapshot, "items", ()) or ())]
            steps = [step for step in steps if step]
            if not steps:
                return
            plan_mode_mod.submit(panel.config, session_id, steps)
        except Exception:  # noqa: BLE001 - 旁路：失败只让计划卡晚一拍出现
            log.warning("Harness 计划稿没有交给状态机（本轮计划卡不出现）", exc_info=True)
        try:
            self.panel._refresh_plan_ui()
        except Exception:  # noqa: BLE001 - 界面刷不动不该影响终态收口
            log.debug("计划 UI 刷新失败（已忽略）", exc_info=True)

    def _note_pending_items(self, view) -> None:
        """终态点名的 `pendingItems` 上屏（D4.5-A8 + H0-F13）。

        修前只认 `verification_inconclusive` 这一档，于是**预算耗尽**与**验证失败**
        的未完成项被主动清掉——那正是用户最需要知道"还差什么"的两种结局。

        现在的判据只有一条：**终态自己点名了 `pendingItems` 就摆出来**。措辞仍分两档
        （结论与"要补什么"不许混成一句）：

        * `verification_inconclusive` / `delivered_without_criteria`（没人判过）→
          `INCONCLUSIVE_NOTICE`；
        * 其余带未完成项的终态（预算耗尽 / 验证失败 / 取消时仍有缺口）→
          `PENDING_ITEMS_NOTICE`，说的是"这一轮明确没有做完这些"，不冒充"没人判过"。

        `pending_items` 已是投影字段（`harness_projection.Projection.pending_items`）；
        这里只负责**让它出现在用户眼前**。

        W30-N07（2026-11-17）：第五态 `delivered_without_criteria` 必须归到第一档。
        修前它落到第二档，于是同一屏的状态行说「已答复，未独立核验」、问题行却说
        「这一轮还有没做完的项（下面逐条列出，**不是**「没人判过」）」——两句话互相
        否定，而事实是这一轮压根没有任何判据。
        """
        # 延迟导入：键表在 `problem_notice`（它自己不带 panel 依赖），而面板是 Qt 面，
        # 本模块在 headless 一侧也要能导入。
        from .problem_notice import PROBLEM_VERIFICATION

        codes = {str(dict(entry).get("code") or "")
                 for entry in (getattr(view, "harness_reason_codes", ()) or ())}
        items = tuple(str(item) for item in (getattr(view, "pending_items", ()) or ()))
        if not items:
            self.panel._clear_problem(PROBLEM_VERIFICATION)
            return
        inconclusive = bool(codes & {"verification_inconclusive",
                                     "delivered_without_criteria"})
        notice = INCONCLUSIVE_NOTICE if inconclusive else PENDING_ITEMS_NOTICE
        detail = (report_mod.delivered_unverified_detail(
                      getattr(view, "harness_reason_codes", ()) or ())
                  if "delivered_without_criteria" in codes
                  else report_mod.pending_items_detail(items))
        self.panel._set_problem(PROBLEM_VERIFICATION, notice, detail=detail)

    def _turn_usage(self, view):
        """这一回合的逐请求用量账（`usage.query`），取不到就 `None`。

        为什么不在投影里顺手从 `turn_terminal` 载荷里读：那条载荷只在这条连接**收到**
        该事件时才有，而面板可能是在回合结束后才接上的（历史会话、重连）。读口必须
        是"按回合问一次服务端"，也就是面板真正用的那条只读面。
        """
        turn_id = str(getattr(view, "turn_id", "") or "")
        if not turn_id:
            return None
        try:
            assistant = self.assistant()
            client = assistant.client()
            identity = assistant.identity(self.harness_session_id())
        except Exception:  # noqa: BLE001 - 没连上就没用量，不是这一轮的失败
            log.info("Harness 用量读取跳过（连接不可用）", exc_info=True)
            return None
        return usage_mod.read_usage(client, identity, turn_id)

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
            if card is not None and card.is_resolved():
                self._clear_need_confirm()
                return
            self._drop_approval_card()
            self._clear_need_confirm()
            return
        request = pending[0]
        request_id = str(getattr(request, "request_id", "") or "")
        if card is None:
            card = ApprovalCard()
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            card.answered.connect(self._on_approval_answered)
            self._mount_decision("approval", card)
            self._approval_card = card
            self.panel._sync_empty_state()
            # 为新卡片设置页面级 Esc 快捷键
            self._setup_approval_shortcut(request_id)
        else:
            # 如果是同一个请求，隐藏之前的 diff 显示
            if request_id == card.request_id() and not card.is_resolved():
                if hasattr(card, '_diff_display'):
                    card._diff_display.setVisible(False)
            else:
                # 新请求（或同一请求服务端仍在挂、本地已收尾）：清理旧卡片并创建新卡
                old_card = card
                self._unmount_decision("approval", old_card)
                old_card.deleteLater()
                # 创建新卡
                card = ApprovalCard()
                card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
                card.answered.connect(self._on_approval_answered)
                self._mount_decision("approval", card)
                self._approval_card = card
                self.panel._sync_empty_state()
                # 为新卡片设置页面级 Esc 快捷键
                self._setup_approval_shortcut(request_id)
        card.show_request(request)
        # 来自子任务的审批与父回合自己的那条长得一样：按"允许"之前得知道是哪个
        # child 在问（同一个应答通道，不是第二套）。
        child_task = str(getattr(request, "child_task", "") or "")
        card.note_origin(f"来自子任务 {child_task}" if child_task else "")
        self.panel._scroll_to_bottom(force=False)

    def _setup_approval_shortcut(self, request_id: str) -> None:
        """设置页面级 Esc 快捷键，只拒绝当前 requestId。"""
        # 先清理已有的快捷键
        self._clear_approval_shortcut()
        from PySide6.QtGui import QShortcut
        from PySide6.QtCore import Qt

        # 创建快捷键，绑定到面板
        shortcut = QShortcut(Qt.Key_Escape, self.panel)
        # 仅当审批卡片可见时激活
        def on_esc():
            if self._approval_card and self._approval_card.request_id() == request_id:
                self._approval_card._clicked("deny")
        shortcut.activated.connect(on_esc)
        self._approval_shortcut = shortcut

    def _clear_approval_shortcut(self) -> None:
        """清理页面级 Esc 快捷键。"""
        if self._approval_shortcut is not None:
            self._approval_shortcut.setEnabled(False)
            self._approval_shortcut.deleteLater()
            self._approval_shortcut = None

    # ------------------------------------------------------------ 子任务（D1）
    def _sync_task_tree(self, view) -> None:
        """子任务行：**结构化行说得算**，durable 工具事实只做兜底与补充。

        每一次视图帧都会走到这里（含重连后的第一帧），所以"订阅/重连后拉同一份 list"不需要
        另开一条路：拉到了就用它对齐，拉不到就保留上一次折出来的行——读不到不是"没有子任务"。
        """
        tools = tuple(getattr(view, "tools_all", ()) or getattr(view, "tools", ()) or ())
        parent_terminal = bool(getattr(view, "is_terminal", False))
        current_turn = str(getattr(self.turn, "turn_id", "") or "")
        parent_turn = str(getattr(view, "turn_id", "") or "") or current_turn
        folded = task_tree_mod.fold(tools, parent_terminal=parent_terminal)
        canonical = self._task_list_rows(parent_turn)
        if canonical is not None:
            # 结构化行说得算，并且它们成为下一次的**缓存**：之后 list 断了也不会把状态交回摘要。
            rows = task_tree_mod.reconcile(
                canonical,
                previous=tuple(self._task_rows.values()),
                parent_terminal=parent_terminal)
            self._task_canonical = {
                row.task_id: row for row in rows if row.task_id}
        elif parent_terminal and not folded and not self._task_canonical:
            # 终态的、这一帧连一条子任务事实都没有、也问不到 list 的视图：这个回合就是没有
            # 子任务（既有规则：整块收起来，不画空壳）。有结构化缓存时不许这样判——那是
            # 我们已经知道存在的 child。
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
        current_identity = getattr(self.turn, "identity", None)
        current_turn = str(getattr(self.turn, "turn_id", "") or "")
        parent_turn = str(getattr(view, "turn_id", "") or "") or current_turn
        # 一条 child 的**原父回合**只能从它自己那条 `task.spawn` 读出来：切到 T2 之后还要
        # 读 T1 的 child，拿当前回合去读必然被服务端按所有权拒（`-32042`）。
        spawn_turns = self._spawn_turns(tools)
        for row in rows:
            key = row.task_id or f"{parent_turn}:{row.order}"
            self._task_rows[key] = row
            if row.task_id:
                original = spawn_turns.get(row.task_id) or parent_turn
                self._child_parents[row.task_id] = self._child_parent(
                    row.task_id, original, current_identity, current_turn)

        panel = self._task_tree
        if panel is None:
            panel = task_tree_view_mod.SubtaskPanel(
                self.panel.activity_dock,
                on_cancel=self._on_child_cancel,
                reader=self._read_tool_output,
                child_reader=self._read_child_task,
                child_live=self._subscribe_child_live,
                on_cancel_note=self._on_child_cancel_note)
            panel.stopAllResolved.connect(self._on_stop_all_note)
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
        panel.bind_child_reader(self._read_child_task)
        panel.bind_child_live(self._subscribe_child_live)
        panel.bind_canceller(self._on_child_cancel)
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

    def _child_parent(self, task_id: str, original: str, current_identity, current_turn: str):
        """一条 child 的读身份：原父回合不随新回合变，已记下的身份不被空值覆盖。"""
        previous = self._child_parents.get(task_id)
        if current_identity is not None and current_turn == original:
            return (current_identity, original)
        if previous is not None and previous[1] == original:
            return previous
        return (None, original)

    def _child_task_identity(self):
        """活回合的读/停身份；历史读由原父映射回答，取消不得借它复活旧回合。"""
        turn = self.turn
        identity = getattr(turn, "identity", None) if turn is not None else None
        turn_id = str(getattr(turn, "turn_id", "") or "")
        if identity is None or not turn_id:
            return None, ""
        return identity, turn_id

    def _task_list_rows(self, parent_turn: str):
        """`task.list` 的结构化行；问不到就返回 `None`。

        只问**当前**回合：老回合没有可用身份（服务端会按所有权拒），而"问不出口"与"没有子
        任务"在界面上是两件事——所以这里返回 `None` 让调用方保留已知的行，不是空列表。
        """
        identity, turn_id = self._child_task_identity()
        if identity is None or not turn_id or turn_id != str(parent_turn or ""):
            return None
        assistant = self.assistant()
        if assistant is None:
            return None
        try:
            listing = assistant.client().list_tasks(identity, turn_id=turn_id)
        except Exception:  # noqa: BLE001 - 读不到 = 保留已知行，下一帧再问
            return None
        return list(listing.children)

    def _read_child_task(self, task_id: str):
        """只读 child；即使父回合已结束，也使用它出生时记录的原父身份。"""
        stored_identity, stored_turn = self._child_parents.get(task_id, (None, ""))
        live_identity, live_turn = self._child_task_identity()
        identity = stored_identity if stored_identity is not None else live_identity
        turn_id = stored_turn or live_turn
        if identity is None or not turn_id:
            raise RuntimeError("这一条子任务没有可核对的原父回合")
        assistant = self.assistant()
        if assistant is None:
            # 关过窗（或引擎不可用）：没有连接就没有只读口，如实说清楚而不是炸在 None 上。
            raise RuntimeError("这一条子任务现在读不到：已断开执行引擎")
        return assistant.client().read_child(identity, task_id, turn_id=turn_id)

    def _subscribe_child_live(self, view, on_text):
        """按 child **自己**的 (sessionId, branchId) 订阅它的实时进度；返回退订函数。

        为什么必须用 child 自己的身份：服务端只把事件推给这两个维度都匹配的订阅者
        （`pet-rpc/src/server.rs` 的 `Fanout::durable`），拿父回合的身份订只会收到父的帧。
        只在用户展开一行时订一次；收起/换 child/销毁时由视图调退订。没有身份（老服务端）
        就返回 `None`——界面据此不显示实时行，而不是拿父回合的输出冒充它。
        """
        identity = getattr(view, "child_identity", None)
        if not identity:
            return None
        try:
            session_id, branch_id = identity
            client = self.assistant().client()
            child_identity = SessionIdentity(
                profile_id=client.profile_id,
                backend_id=client.backend_id,
                session_id=str(session_id),
                branch_id=str(branch_id))
            attached = client.attach(child_identity, want_display=True)

            def on_event(item) -> None:
                text = live_line(item)
                if text:
                    on_text(text)

            unsubscribe = client.subscribe(on_event)
        except Exception as error:  # noqa: BLE001 - 订不上只是没有实时进度，不能把这一行打死
            log.info("订阅子任务实时进度失败（%s）", error, exc_info=True)
            return None

        def teardown() -> None:
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001 - 退订失败不许冒到界面
                pass
            subscription = str(getattr(attached, "subscription_id", "") or "")
            if subscription:
                try:
                    client.detach(subscription, reason="idle")
                except Exception:  # noqa: BLE001 - 连接已经没了：退订本来就无从谈起
                    pass

        return teardown

    def _on_child_cancel(self, task_id: str):
        """行上的「取消这一个」：走 `task.cancel`，只停这一个 child。

        返回结局（受理/拒绝/超时）——视图把它写在这一行上。**不**在这里碰回合：
        跨回合会被服务端拒（`-32042`），而"停回合"是另一颗按钮的事，不许混成一个。
        """
        if not str(task_id or "").strip():
            return task_tree_mod.CancelOutcome(
                task_id="", accepted=False, reason="",
                note="这一行没有 task id（是派出被拒的记录），没有可停的 child")
        identity, turn_id = self._child_task_identity()
        if identity is None:
            return task_tree_mod.CancelOutcome(
                task_id=task_id, accepted=False, reason="",
                note="这一轮已经结束，没有可停止的子任务")
        try:
            assistant = self.assistant()
            result = assistant.client().cancel_child(
                identity, task_id, turn_id=turn_id, reason="user_stop_child")
        except Exception as error:  # noqa: BLE001 - 拒绝原因必须上屏
            log.info("子任务单停被拒（%s）", error, exc_info=True)
            return task_tree_mod.CancelOutcome(
                task_id=task_id, accepted=False, reason="",
                note=_cancel_refusal_text(error))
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
    def refresh_background_services(self) -> bool:
        """读一次后台服务并画到输入栏上方那座活动坞里（**零模型请求**；没有服务就整块收起）。

        什么时候调（四个既有事件，一个常驻定时器都没有）：回合事件帧带来新的 `exec.start`
        时（`_note_background_hint`）、回合结束时、打开/回到助手页时、用户点完保留/停止
        之后。**不轮询**——定时器是这条设计明确排除的东西。

        返回 :data:`True` ＝ 这一次读取已经派出去了（或本来就没必要读）；:data:`False` ＝
        上一次还在飞，这一帧先让给它（调用方下一帧再判）。
        """
        assistant = self.assistant()
        if assistant is None:
            return True                 # 引擎不可用：每帧重试只会把同一件事再记一遍日志
        if self._background_busy:
            return False                # 一次在飞就够，连点不堆请求
        try:
            client = assistant.client()
            identity = assistant.identity(self.harness_session_id())
        except Exception:               # noqa: BLE001 - 引擎没起来时这一栏就不存在
            log.info("后台服务栏跳过（Harness 不可用）", exc_info=True)
            return True
        self._background_busy = True
        self._background_hop().request_refresh(
            lambda: client.background_list(identity))
        return True

    def _background_hop(self):
        if self._background_bridge is None:
            bridge = background_mod.BackgroundBridge()
            bridge.refreshed.connect(self._on_background_refreshed)
            bridge.acted.connect(self._on_background_acted)
            self._background_bridge = bridge
        return self._background_bridge

    def _on_background_refreshed(self, result, error) -> None:
        """列表读回来了：有服务就画，没有就整块收起（不留空壳）。"""
        self._background_busy = False
        if error:
            log.info("后台服务列表读失败（%s）", error, exc_info=False)
            return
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
        panel.show_services(services, quiescent=getattr(result, "quiescent", None))

    def _on_background_retain(self, task_id: str, revision: int) -> None:
        """用户点「保留运行」：把归属从回合提到会话（失败要说出来，不假装保留）。"""
        self._background_action("retain", task_id, revision)

    def _on_background_stop(self, task_id: str, revision: int) -> None:
        """用户点「停止」：只停这一个服务，不动回合。"""
        self._background_action("stop", task_id, revision)

    def _background_action(self, action: str, task_id: str, revision: int) -> None:
        assistant = self.assistant()
        if assistant is None:
            return
        try:
            client = assistant.client()
            identity = assistant.identity(self.harness_session_id())
        except Exception:               # noqa: BLE001 - 拿不到连接就说没做成
            self._note_background(task_id, "没做成：执行引擎无法连接", failed=True)
            return
        expected = int(revision) if revision else None
        if action == "retain":
            def call():
                return client.background_retain(
                    identity, task_id, expected_revision=expected)
        else:
            def call():
                return client.background_stop(
                    identity, task_id, expected_revision=expected)
        self._background_hop().request_action(action, task_id, call)

    def _on_background_acted(self, action: str, task_id: str, control, error: str) -> None:
        """保留/停止的结局：写在那一行上，然后重读一次列表。"""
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
        if panel is None:
            return
        self.panel.activity_dock.remove_widget("background")
        panel.setParent(None)
        panel.deleteLater()

    def _on_approval_answered(self, request_id: str, decision: str) -> None:
        """卡上点了允许/不允许 → 第二跳（`turn.approve`）。

        H0-F11：**只有服务端确认之后**才把卡写成"已允许/已拒绝"。修前是"先拿 `ok`
        再无条件 resolve"——`answer()` 把所有异常合成 `False`，卡却已经被写成"已允许"，
        随后才在状态行补一句"这条审批已经失效"。过期、断链、身份不匹配与"回执认不出"
        四种事实分开说，不替用户重复批准。

        卡**不在这里销毁**：`resolve` 把回执落成卡上那条只读事实行，卡留在坞里当证据，
        直到这一轮结束（`_on_terminal` 的 `_drop_approval_card`）、来了下一条审批（
        `_sync_approval_card` 换卡）或面板收口。改前这里紧接着 `deleteLater()`：控件在
        同一个 tick 里被删掉，那条回执行一次都没被画出来过——审批成功等于零回执。
        """
        verdict = self.answer_detail(request_id, decision)
        note = verdict.note(decision)
        card = self._approval_card
        if card is not None:
            card.resolve(note)
        # 快捷键先撤：卡还在（所以 `_approval_card` 仍有值），但这一条已经答过，
        # Esc 不许再往服务端发一次答复。
        self._clear_approval_shortcut()
        if not verdict.confirmed:
            self.panel._set_state(note, kind=STATE_FAILED)
            # 卡上那句只是回执；"还没确认是否受理"要同时留在问题行上（用户得自己去核对
            # 服务端的审批状态）；下一次审批/终态会按权威状态覆盖它。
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
                sink.approve(request_id, decision)
            except Exception as exc:  # noqa: BLE001 - do not claim confirmation without a receipt
                return session_mod.approval_ack(exc)
            return session_mod.approval_ack(None)
        if turn is None:
            return session_mod.ApprovalAck(
                session_mod.APPROVAL_ACK_UNCONFIRMED, "这一轮已经结束，没有可应答的回合")
        try:
            turn.approve(request_id, decision)
        except Exception as exc:  # noqa: BLE001 - 迟到/过期/断链都是回执，不是崩溃
            log.warning("Harness 审批应答失败（按契约码分流）", exc_info=True)
            return session_mod.approval_ack(exc)
        return session_mod.approval_ack(None)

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
        self._clear_approval_shortcut()
        if card is None:
            return
        self._unmount_decision("approval", card)
        card.deleteLater()
        self.panel._sync_empty_state()

    # ------------------------------------------------------------ 提问（question.request）
    def question_surface(self):
        """提问卡的宿主（懒建；`send` 走当前这一轮的那条连接）。"""
        if self._question_host is None:
            self._question_host = question_mod.QuestionCardHost(self._send_question)
        return self._question_host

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

        def route(item) -> None:
            if isinstance(item, harness_client_mod.QuestionRequest):
                hop.asked.emit(item)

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
            hop = _QuestionHop()
            hop.asked.connect(self.on_question, Qt.ConnectionType.QueuedConnection)
            self._question_hop = hop
        return self._question_hop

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
        if request is None or not self._question_belongs_here(request):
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
                if card.can_answer:
                    card.conclude(question_mod.STATUS_CANCELLED)
            except RuntimeError:  # C++ 对象已经销毁
                continue

    def _drop_question_cards(self) -> None:
        cards, self._question_cards = self._question_cards, {}
        self._question_host = None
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
        if fault is None:
            return
        self.fault = fault
        panel = self.panel
        text = text or str(getattr(fault, "text", "") or FAULT_NOTICE)
        detail = str(getattr(fault, "detail", "") or "")
        # 面板不再"忙"：这一轮的结果不会自己回来了，等的是用户。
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
        panel._scroll_to_bottom(force=False)

    def can_reconnect(self) -> bool:
        """现在能不能按游标接回这一轮（有故障、有会话、接线可用）。"""
        if self.fault is None:
            return False
        assistant = self.assistant()
        if assistant is None or not assistant.available():
            return False
        return bool(self.harness_session_id())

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
            renewed = assistant.attach_turn(
                self.harness_session_id(),
                on_view=hop.changed.emit,
                on_terminal=hop.finished.emit,
                on_fault=hop.fault.emit,
            )
            renewed.start()
        except Exception as exc:  # noqa: BLE001 - 接不上要说，不许假装接上了
            log.warning("重新连接 Harness 失败：%s", exc)
            self.panel._set_problem(
                PROBLEM_FAULT, FAULT_NOTICE,
                detail=f"重新连接没有成功：{exc}")
            return False
        self.turn = renewed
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
        from .panel import _RecoveryCard as card_factory
        self._drop_recovery_card()
        card = card_factory(
            self.panel.conversation_body,
            title=offer.title,
            detail=offer.detail,
            can_continue=can_continue,
            can_retry=can_retry,
            on_continue=self.continue_turn,
            on_retry=self.retry_turn,
            on_abandon=self._drop_recovery_card,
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
        card = ReconcileCard(
            self.panel.conversation_body,
            pending=pending,
            detail=detail,
            on_reconcile=self.confirm_reconcile,
            on_dismiss=self._drop_reconcile_card,
            on_open_log=self.open_task_log_for_turn,
        )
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
        if not operation_id:
            return False
        try:
            assistant = self.assistant()
            if assistant is None:
                raise RuntimeError("执行引擎无法连接")
            client = assistant.client()
            identity = assistant.identity(self.harness_session_id())
            client.reconcile_operation(
                identity,
                turn_id=turn_id or str(getattr(view, "turn_id", "") or ""),
                operation_id=operation_id,
                resolved_state=resolved_state,
                note=note,
            )
            # 记录是新事件：把这份投影补到当前高水位，卡与状态行都按补完的事实说话。
            self._catch_up(assistant, identity, client)
        except Exception as exc:  # noqa: BLE001 - 核对的失败要说给用户听
            log.warning("人工核对没有记下来", exc_info=True)
            card = self._reconcile_card
            if card is not None:
                card.detail_label.setText(
                    human_error.text(exc, hint="这一轮不用重来"))
            self.panel._set_state(human_error.text(exc, hint="这一轮不用重来"),
                                  kind=STATE_FAILED)
            return False
        refreshed = self._refresh_projection()
        pending = tuple(getattr(refreshed, "reconcile_pending", ()) or ()) if refreshed else ()
        card = self._reconcile_card
        if card is not None:
            if pending:
                # 还有别的没核对：换成"剩几件"的说法，让用户接着核。
                self._drop_reconcile_card()
                self._show_reconcile_card(refreshed)
            else:
                card.show_result(self._unfreeze_text(refreshed, operation_id))
        if refreshed is not None:
            self.last_view = refreshed
            self._set_state_after_unfreeze(refreshed)
        return True

    def _catch_up(self, assistant, identity, client) -> None:
        """把投影补到当前高水位（核对写下的是新事件，不补就看不见自己刚记的东西）。"""
        try:
            projection = client.projection(identity)
            from_sequence = int(getattr(projection, "applied_sequence", 0) or 0) + 1
            client.repair_history(identity, from_sequence=from_sequence, max_pages=20)
        except Exception:  # noqa: BLE001 - 补不上不影响记录已落库，重开会话还能读到
            log.info("核对后补历史失败（记录本身已落库）", exc_info=True)

    def _refresh_projection(self):
        """按同一份 canonical 重算视图（核对之后卡/状态行都读它）。"""
        try:
            assistant = self.assistant()
            if assistant is None:
                return None
            client = assistant.client()
            identity = assistant.identity(self.harness_session_id())
            view = projection_mod.HarnessProjection(client.projection(identity)).snapshot()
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
    def cancel(self) -> bool:
        """按停止：只发 `turn.cancel`（回执不是终态，终态由投影判定）。"""
        turn = self.turn
        if turn is None:
            return False
        self.panel._note_turn_job("正在停止…")
        try:
            turn.cancel()
        except Exception:  # noqa: BLE001 - 回执失败也要如实说"没停下来"
            log.warning("Harness 取消失败（仍等终态）", exc_info=True)
            self.panel._set_state("取消失败：这一轮还停不下来", kind=STATE_FAILED)
            return False
        self.panel._set_state("正在停止…", kind=STATE_BUSY)
        return True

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
        try:
            turn.steer(text)
        except Exception:  # noqa: BLE001 - 插话失败要说，不许静默丢
            log.warning("Harness 转向提交失败", exc_info=True)
            panel._flash_attachment_notice("这句话没有插进去（执行引擎未受理）")
            return False
        steering_bubble = panel._add_bubble(ROLE_USER, text)
        # 插话也上屏成 role=user 气泡，但它**不是这一轮的 canonical 用户消息**（复审 P1-2）：
        # 标成 non-canonical，撤回入口既不显示、也不许占掉 canonical 顺序里的位置。
        from . import recall_action as recall_action_mod

        recall_action_mod.mark_non_canonical(
            steering_bubble, "插话不参与撤回（它不是这一轮发出的那条消息）")
        panel.set_input_text("")
        panel._stash_draft()
        panel._set_state("已插进这一轮", kind=STATE_BUSY)
        return True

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

    def harness_session_id(self) -> str:
        """当前会话在 **Harness 侧**的 id（提交键是产品会话 id，索引/重接用这个）。"""
        return session_mod.session_token(self._selected_session_id())

    # ------------------------------------------------------------ 侧栏 / 关窗钩子
    def session_metas(self) -> list:
        """侧栏要列的 Harness 会话：**以 `session.list` 为发现来源**。

        本地 `sessions.json` 只提供显示名缓存（提交/导入/关窗保留时记下），索引丢了、
        进程重启了都不影响"列出已有会话"；发现失败才退回缓存（下一次刷新再试）。
        """
        try:
            return list(sessions_mod.discover(self.panel.config, self.assistant()))
        except Exception:  # noqa: BLE001 - 发现是旁路：失败就退回缓存，不炸界面
            log.warning("Harness 会话发现失败（退回本地索引）", exc_info=True)
            return []

    def owns_session(self, session_id) -> bool:
        """这个 id 是不是一条 Harness 会话（是的话侧栏点击走只读打开）。"""
        try:
            return sessions_mod.is_known(self.panel.config, session_id)
        except Exception:  # noqa: BLE001
            return False

    def open_if_owned(self, session_id) -> bool:
        """侧栏点击：是 Harness 会话就只读打开（保存草稿、回对话页），否则返回 False。"""
        if not self.owns_session(session_id):
            return False
        self.panel._cancel_attachment_prepare("会话已经切换")
        self.panel._stash_draft()
        self.open_session(session_id)
        self.panel._rebuild_session_rows()
        self.panel.back_to_conversation(restore=False)
        return True

    def on_close(self) -> bool:
        """关窗策略：用户开了「关窗继续跑」→ 只 detach 并返回 True（由调用方 accept）。

        默认（没开）返回 False：调用方按既有纪律处理（忙时隐藏 / 空闲销毁），
        而 `close()` 会在销毁路径上取消在途回合并收口客户端——不留常驻服务。
        """
        if self.turn is None or not self.keep_running_on_close():
            return False
        self.panel._stash_draft()
        return True

    # ------------------------------------------------------------ 历史会话（侧栏）
    def clear_history_pager(self) -> None:
        if self._history_pager is not None:
            self._history_pager.clear()
        self.history = ()

    def open_session(self, session_id: str) -> bool:
        """只读打开末轮；更早的消息由页内按钮请求。"""
        assistant = self.assistant()
        reason = assistant.unavailable_reason() if assistant is not None else "执行引擎无法连接"
        if assistant is None or reason:
            self.panel._set_state(f"打不开这条会话：{reason}", kind=STATE_FAILED)
            return False
        try:
            page = sessions_mod.open_transcript(assistant, session_id)
        except Exception as exc:  # noqa: BLE001 - 打不开就说原因，不假装空会话
            log.warning("Harness 会话读回失败：%s", exc)
            self.panel._set_state(human_error.text(exc, hint="再点一次这条会话"),
                                  kind=STATE_FAILED)
            return False
        self.panel._clear_bubbles()
        self._drop_reconcile_card()
        self.session_id = str(session_id)
        self._bound_panel_session_id = self.panel._current_session_id()
        self.source = "import" if sessions_mod.is_known(
            self.panel.config, session_id) else "panel"
        if self._history_pager is None:
            self._history_pager = history_ui.HistoryPager(self)
        self._history_pager.start(page)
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
        return True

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
        self._drop_approval_card()
        self._drop_recovery_card()
        self._drop_reconcile_card()
        self._drop_budget_top_up_card()
        self.unwatch_questions()
        self._drop_question_cards()
        turn, self.turn = self.turn, None
        keep = self.keep_running_on_close()
        if turn is not None and keep:
            self._detach_and_keep(turn)
            return
        if turn is not None:
            try:
                turn.cancel()
            except Exception:  # noqa: BLE001 - 收口路径不许抛
                log.warning("关窗时取消 Harness 回合失败（已忽略）", exc_info=True)
            try:
                turn.close()
            except Exception:  # noqa: BLE001
                log.warning("Harness 回合收口失败（已忽略）", exc_info=True)
        assistant, self._assistant = self._assistant, None
        if assistant is not None:
            try:
                assistant.close()
            except Exception:  # noqa: BLE001
                log.warning("Harness 客户端关闭失败（已忽略）", exc_info=True)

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
