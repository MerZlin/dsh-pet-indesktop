# -*- coding: utf-8 -*-
"""肥鱼助手面板（S4）：一个能真正对话、能干活的独立窗口。

**不复用 `ChatWindow`**（设计稿 §11-1）：聊天窗那两千多行里有会话多选、历史分页、
跟随桌宠、背景主题、无边框缩放、滚动贴底欠账——助手要的是任务型的一格（结论 +
步骤 + 思考折叠 + 执行卡片）。能复用的**叶子**照旧复用：Markdown 渲染、
`ThinkingPanel`、`ExecTaskCard`、执行卡片总线，以及**唯一的授权面**（确认卡在
`exec_runtime` → `exec_confirm`，本面板不碰授权）。

视觉是第四版（图标原生灰蓝，见 `theme.py` 与 `.scratch/assistant-redesign/SPEC.md`）：

1. 常驻侧栏 208px（860–1099 收 200）一整列：软件图标 + 「肥鱼助手」、新对话、搜索、
   会话列表、底部「设置 / 任务记录」两个语义矢量图标导航项；侧栏自己的表面与几何在
   `pet/assistant/sidebar.py`（骨架文件只留接线）；
2. 主区 56px 细头：当前会话标题 + 工作区那一格（点开是可复制的路径）+ 能力事实；
3. 空态是轻量入口：64px 桌宠图标 + 20px 标题 + 三行纵向紧凑建议（点击只
   填入输入框），不是三张营销卡片；
4. 消息：用户**右对齐软气泡**（浅雾蓝底、四角 12px、宽度上限由内容列推导）；助手是
   头像 28 + 普通正文（上限 = 内容列 − 头像 − 间隙），没有每轮工作单白卡；步骤在
   真有工具时以安静的内联轨迹出现；
5. 输入区是视觉主角，而且**所有状态都贴页底**：可多行增高（52–120px）、明确附件入口、
   拖放反馈、36px 圆形发送/停止键。

四条硬要求（§7.2，仍成立）：顶部是**轻量事实**而不是警句墙；中间是消息区 +
真正的空态；reasoning 折叠标题中性、正文过 `safe_reasoning` 的凭据闸；失败/被拒
**照实显示**（原因码原样上屏），不卖萌遮盖、不把没做到的显示成完成。

生命周期：每窗一个 `ChatService`；**busy 关窗只 hide，模型流、工具与 worker 继续，
重开复用同一面板；idle 关窗才走 `release_window_when_idle`**。隐藏中的回合彻底终态并
完成持久化后才排延迟释放，重开由 guard 取消；任何路径都不在在飞 worker 退出前销毁
（QThread 运行中被销毁会让进程直接崩）。窗口是无边框的，外面是一张浮起来的圆角卡片
（`QFrame#assistant-shell`：14px 圆角 + 1px 描边 + 外侧阴影，窗口本体透明，四边留
`theme.SHELL_MARGIN` 给阴影），拖动区在侧栏与细头上，右上是最小化/关闭，右下是自绘
的 resize 提示，所以**关闭按钮、Esc 与 `closeEvent` 都走同一套 busy/idle 判定**，
不另开一条绕过续跑或延迟释放的收口路径。

忙时插话（K6A，`pet/chat/steering.py`）：回合在跑时输入框、发送键、停止键**同时可用**，
按发送 = 把这句话（可带附件）作为补充插进这一轮。落盘顺序是唯一的硬约束——**已随本轮
请求发出**的补充先于回答（`U0,S1,A0`），迟到的补充在回答之后（`U0,A0,S1`）并合成
**一个**后续回合；屏上的气泡顺序跟着同一份顺序走（必要时整块挪到回答之后），所以重开
会话看到的历史与刚才看到的一致。停止优先：队列在停模型流之前收口，没发出去的补充
保留但不重发。哪条算"已发出"一律由队列状态决定（claim→commit 两阶段），不看面板收到过
哪些事件；终态结算因此不会因为事件丢失而丢消息或错记位置。
"""

from __future__ import annotations

import functools
import logging
import sys
import uuid
from pathlib import Path
from dataclasses import dataclass, replace

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..application_icon import load_application_icon
from ..chat import steering as steering_mod
from ..chat import attachments as attachments_mod
from ..chat.attachment_tray import (
    AttachmentSendPayload,
    AttachmentTextEdit,
    AttachmentTray,
    prepare_send_payload,
    send_snapshot,
)
from ..chat.lifecycle import release_window_when_idle
from ..chat.models import ChatMessage
from ..chat.scroll_pin import ScrollPin
from . import activity_lines
from . import attachment_ref as attachment_ref_mod
from . import cards as cards_mod
from . import compaction_retry
from . import commands as commands_mod
from . import deferred_release as deferred_release_mod
from . import draft_store as draft_store_mod
from . import harness_attachments as attach_stage_mod
from . import heavy_imports
from . import live_panels
from . import notify as notify_mod
from .. import platform_facts
from . import reveal as reveal_mod
from . import send_prep as send_prep_mod
from . import session as session_view
from . import slash_palette as slash_palette_mod
from . import slash_trigger as slash_trigger_mod
from . import status_facts as status_facts_mod
from . import theme
from . import workspace_menu
from . import write_confirm as write_confirm_mod
from .undo_ui import UNDO_RUNNING_TEXT as _UNDO_RUNNING_TEXT, UndoUIMixin
from .send_prep import PREPARE_CONTEXT_SWITCHED, PREPARE_STATE_TEXT
# 启动第二刀：这几个兄弟模块只在**回合装配 / 续跑 / 用量 / 账本**路径上用到，打开
# 助手时一个都不需要。用 `LazyModule` 挡住顶层 import —— 调用点一个字都不用改
# （`turn_mod.workspace_facts(...)` 照旧），第一次属性访问时才真的 import。
# 逐个的理由见 `heavy_imports` 的模块 docstring 与 docs/PR-REPORT-STARTUP-2。
context_spill_mod = heavy_imports.lazy_module("pet.assistant.context_spill")
journal_mod = heavy_imports.lazy_module("pet.assistant.turn_journal")
plan_mod = heavy_imports.lazy_module("pet.assistant.plan")
# P1-2：计划模式的界面层（态标 + 计划卡）与它的内核。与 `plan_mod` 同一条口径——
# 打开助手时不需要它们，构造期那一次"这个会话有没有计划"才真的 import（几毫秒）。
# 而且内核**不 import Qt**，界面件只 import `theme` + 内核，所以这条依赖是单向的。
plan_card_mod = heavy_imports.lazy_module("pet.assistant.plan_card")
plan_mode_mod = heavy_imports.lazy_module("pet.assistant.plan_mode")
#: P6：任务账本的**只读清单**（`todo_write` 写的账本 → 底栏上那张清单）。清单的排版与
#: 三态判断全在那个模块里，面板只建一次 + 挂上去一次。同样是懒加载：打开助手时不需要它。
plan_view_mod = heavy_imports.lazy_module("pet.assistant.plan_view")
#: D3 接线（任务中心）：注册表内核 + 活动任务区。两者都是"打开助手时不需要"的模块
#: ——注册表要读配置目录、活动区要建控件，第一处访问都发生在真正有回合在跑之后。
jobs_mod = heavy_imports.lazy_module("pet.assistant.jobs")
jobs_ui_mod = heavy_imports.lazy_module("pet.assistant.jobs_ui")
#: R2-Wiring：Harness 引擎的接线层（懒加载：引擎关着时打开助手不 import 它）。
harness_lane_mod = heavy_imports.lazy_module("pet.assistant.harness_lane")
#: R2：Harness 会话的导航索引（侧栏列出/打开 Harness 会话；正文仍从投影读）。
harness_sessions_mod = heavy_imports.lazy_module("pet.assistant.harness_sessions")
#: D12 接线（会话全文检索）：内核 + 界面件。内核是 Qt-free 的纯数据层，界面件建在
#: 侧栏的会话列表下面；两者都在"用户第一次在搜索框里打字"时才真的 import。
session_search_mod = heavy_imports.lazy_module("pet.assistant.session_search")
search_ui_mod = heavy_imports.lazy_module("pet.assistant.search_ui")
#: `ask_user` 的界面件（问题卡 + 原因码人话）。与 `plan_card_mod` 同一条口径：打开
#: 助手时不需要它，第一次真的有人提问（或第一条带 ask 码的播报行）才 import。
ask_card_mod = heavy_imports.lazy_module("pet.assistant.ask_card")
terminal_report = heavy_imports.lazy_module("pet.assistant.terminal_report")
turn_mod = heavy_imports.lazy_module("pet.assistant.turn")
usage_mod = heavy_imports.lazy_module("pet.assistant.usage")
#: 全对话真实用量（Task C）：只在**刷这一格**时才 import（含鱼群探账）。
conversation_usage_mod = heavy_imports.lazy_module(
    "pet.assistant.conversation_usage")
work_record_mod = heavy_imports.lazy_module("pet.assistant.work_record")
from .cards import (
    ROLE_ASSISTANT,
    ROLE_USER,
    STATE_DONE,
    STATE_FAILED,
    STATE_STOPPED,
    STATE_STREAMING,
    AssistantBubble,
    AssistantEmptyState,
)
from .chrome import (
    ACTION_DELETE,
    ACTION_MENU,
    BUSY_ROLE,
    GROUP_PATH_ROLE,
    GROUP_ROLE,
    HOVER_ROW_PROPERTY,
    TIME_ROLE,
    RailRenameEdit,
    ResizeGrip,
    StatusDot,
    apply_model_gate,
    fit_header_title,
    format_relative_time,
    rail_actions_shown,
    rail_row_actions,
    rail_row_tip,
    tinted_icon,
)
from .persona import resolve_persona
from . import attachment_lifecycle
from . import session_delete_confirm
from . import ui_prefs
from .close_confirm import attach_close_confirm, close_window
from .problem_notice import (
    NOTICE_KIND_ATTACHMENT,
    NOTICE_KIND_PROBLEM,
    PROBLEM_DRAFT,
    PROBLEM_RECOVERY,
    PROBLEM_REWIND,
    PROBLEM_SAVE,
    PROBLEM_SUPPLEMENTS,
    ProblemNoticeMixin,
)
from .mode_chip import ModeChipMixin
from .queue_strip import TurnQueueMixin
from .sidebar import AssistantSidebar, group_sessions_for_rail
from .state_row import attach_state_action, fit_state_text, waiting_answer_state

log = logging.getLogger(__name__)

#: 布局令牌（与 `assistant_styles.qss` / `theme.py` 同值）。
HEADER_HEIGHT = theme.HEADER_HEIGHT
PAGE_HEAD_HEIGHT = theme.PAGE_HEAD_HEIGHT
#: 辅助页的键（`current_page()` 的返回值，也是 `page_stack` 的页序）。
#: 2026-11-01 结构回接：**没有历史页**——会话列表在常驻侧栏里，整页历史是重复的一屏。
PAGE_CONVERSATION = "conversation"
PAGE_SETTINGS = "settings"
PAGE_TASK_LOG = "task_log"
#: 旧数据迁移（R2-Final A）：一次性维护动作，正文归 `pet/assistant/migrate_ui.py`。
PAGE_MIGRATION = "migration"
_PAGE_ORDER = (PAGE_CONVERSATION, PAGE_SETTINGS, PAGE_TASK_LOG, PAGE_MIGRATION)
#: 辅助页的页头标题。
PAGE_TITLES = {
    PAGE_SETTINGS: "助手设置",
    PAGE_TASK_LOG: "任务记录",
    PAGE_MIGRATION: "旧数据迁移",
}
#: 辅助页唯一的出口：回到对话（**不是**第二个关闭控件）。
PAGE_BACK_TEXT = "返回对话"
#: 忙时那一行：说清"这一轮还在跑"，同时把返回路径摆在眼前（停止键就在旁边）。
PAGE_BUSY_TEXT = "仍在运行"
PAGE_STOP_TEXT = "停止"
#: 忙时「新对话」为什么点不动（禁用必须说原因，不能只是变灰）。
#: 文案的**唯一真源**在内核（`commands.BUSY_NEW_SESSION_REASON_COPY`）：`/new` 的候选行
#: 灰掉时显示的就是这一句，两处各写一句会漂（2026-10-31 SLASH-3）。
BUSY_NEW_SESSION_REASON = commands_mod.BUSY_NEW_SESSION_REASON_COPY
#: 细头那颗「工作区」小按钮弹出的小面板里，那行路径的上标签。
WORKSPACE_LABEL = "位置"

#: 会话列表里一条的标题长度上限（长标题会把侧轨挤宽；**只管列表**，细头标题拿完整
#: 原文自己按宽度省略，见 `chrome.fit_header_title` 与 `header_title()`）。
TITLE_CHARS = 28
#: 就地改名能接受的最长标题（存储侧只裁剪首尾空白，超长在这里收口）。
SESSION_TITLE_MAX_CHARS = 80
#: 输入区自动增高时最多量多少字符（超过上限后高度恒为上限，不必量完整篇长文）。
_COMPOSER_MEASURE_CHARS = 4000

#: `/clear` 确认卡的等待上限（秒）。与执行确认卡同一个窗口大小：它问的不是"要不要执行
#: 一条命令"，而是"要不要把这段对话丢掉"，超时一律**不清**（fail-closed）。
_CLEAR_CONFIRM_TIMEOUT_S = 60.0

#: 失败/停止终态的正文标记与它的读侧（`terminal_state_of` / `terminal_reason_in`）都在
#: `terminal_report`：写进去与读回来必须是同一个口径，隔着几千行就会只改到一边。

#: 侧栏底部那颗「设置」上的未保存标记（复审 P1-3）：切走设置页之后，这是用户还能
#: 看见的"还有改动没保存"。草稿仍在设置页控件里，重新进去就能接着改或点保存。
SETTINGS_LABEL = "设置"
UNSAVED_SETTINGS_LABEL = "设置 · 未保存"
UNSAVED_SETTINGS_TIP = "助手设置（有未保存的改动：关掉面板也不会丢，重新打开可以接着改）"
SETTINGS_TIP = "助手设置"
#: 侧栏「新对话」空闲时的说明（忙时换成 `BUSY_NEW_SESSION_REASON`）。
NEW_SESSION_TIP = "以一个新会话重新开始"

# 提示行的控件、两条规则（普通提示 5 秒 / 问题行常显）与全部键表都在
# `pet/assistant/problem_notice.py`（本文件只按名字用它们；行数预算见
# `tests/test_architecture.py`）。会话/对话删掉之后的附件清理编排同理由
# `pet/assistant/attachment_lifecycle.py` 承担。

#: 拖放经过输入区时状态行临时说的话。离开时只按这句"是不是我写的"决定要不要还原，
#: 免得把拖放期间已经变化的回合事实（`_set_state` 写的新文案）用旧字盖回去。
DROP_HINT = "松开以添加文件"

#: `QWidget.setMaximumHeight` 的"没有上限"值（Qt 的 QWIDGETSIZE_MAX）。
_UNBOUNDED_HEIGHT = 16777215


#: 同一个 meter 的差额最多重试几次（收口后由 `_settle_usage` 触发，不多试）。
USAGE_FLUSH_RETRY_LIMIT = 3

#: 压缩状态最多盯多少个 300ms 轮（≈120 秒；后台摘要受 provider 超时约束，默认 60 秒）。
_COMPACTION_POLL_TICKS = 400


_compact_chars = compaction_retry.compact_chars  # 文案实现只有一处（见该模块）


_compaction_display = compaction_retry.display  # 文案层的唯一实现（见该模块）


def accent_for(config) -> str:
    """沿用现有主题的强调色（取色实现只有一处：`theme.accent_for`）。"""
    return theme.accent_for(config)


def load_stylesheet(config) -> str:
    """读 `assistant_styles.qss` 模板并替换令牌（实现只有一处：`theme.stylesheet`）。"""
    return theme.stylesheet(config)


def workspace_logical_size(widget) -> QSize | None:
    """这个窗口落下去那块屏还剩多少**逻辑**空间（可用区，已扣任务栏）；查不到给 None。

    A1：窗口尺寸不能再按 100% 大屏无条件写死。逻辑工作区 = 物理分辨率 ÷ 缩放 −
    任务栏：1366×768 屏在 125% 只剩 582 高、在 150% 只剩 512 高，而设计下限是 580 ——
    窗口会比屏幕还高，输入区被推出下沿。所以最小高度与首开尺寸都要按实际工作区夹一次
    （算术在 `theme.fit_window_to_workspace`，这里只负责"这块屏还剩多少"）。

    读的是**这块屏**（`QWidget.screen()`，无边框面板跟随它的父窗口/上次位置），
    不是主屏：多屏下窗口可能落在副屏上。任何异常都退回 None（= 按设计尺寸开窗），
    屏幕查询失败不该拦住面板。
    """
    try:
        screen = widget.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return None
        available = screen.availableGeometry()
    except Exception:  # noqa: BLE001 - 屏幕查询失败只影响开窗尺寸
        log.debug("屏幕可用几何查询失败（按设计尺寸开窗）", exc_info=True)
        return None
    if available.width() <= 0 or available.height() <= 0:
        return None
    return available.size()


class _TrustBadge(QPushButton):
    """细头里的权限档徽标（宽档时出现；名字取自 `mode_chip.MODE_LABELS`）。

    它不是警句墙（`chip_visible()` 那条既有裁决不变）：只在**用户自己打开了完全授权**
    时出现，说的是一个事实——接下来那些执行不会再问——并给一个回到设置页的入口。
    默认态整个控件隐藏，细头的排版与第二版逐位一致。

    B4 起它是**16px 盾形矢量图标 + 文字**（`pet/context_menus/icons.py` 的 `shield`
    语义名，包内不新增位图）：形状本身就说"这是授权"，文字只补一句"授的是什么"。
    高度钉 `theme.BADGE_HEIGHT`（28px 顶栏药丸，半径 = 半高 14）——顶上那三枚
    （工作区 / 状态 / 这枚）同一把尺；22px 的 `TAG_*` 一族不在这里用。
    """

    def __init__(self, parent=None) -> None:
        from .mode_chip import mode_label   # 唯一词表：构造期就上屏/被读屏念到，不许留旧名

        super().__init__(mode_label("host-auto"), parent)
        self.setObjectName("assistantExecTrustBadge")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        # 细头不是键盘导航区（旧版这个位置是一个不可聚焦的 QLabel）：保持同一条路径，
        # 键盘用户走侧栏底部「设置」进那一页，入口不变。
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # 初值是宽档的语义色（琥珀）；严格档的灰由 `mode_chip.refresh_mode_chip` 换掉。
        self.setIcon(tinted_icon(self, "shield", theme.WARN_TEXT, theme.BADGE_ICON))
        self.setIconSize(QSize(theme.BADGE_ICON, theme.BADGE_ICON))
        self.setFixedHeight(theme.BADGE_HEIGHT)
        self.setToolTip(
            "助手跑内置配方不再弹确认框（完全授权）。每次执行都有记录，"
            "可在「配方与执行状态」查看；点这里打开助手设置。")
        self.setAccessibleName(f"{self.text()}（完全授权）")
        self.setAccessibleDescription(self.toolTip())
        self.hide()


def _shell_shadow_pixmap(size, ratio: float = 1.0) -> QPixmap:
    """离屏渲染一张「圆角卡片 + 中性外侧阴影」，供面板 `paintEvent` 贴到卡片四周。

    为什么阴影不是挂在外壳上的 `QGraphicsDropShadowEffect`：那会让**任何子控件重绘**
    （输入框光标闪一下、一次 hover）都把整棵子树重新渲染进离屏图再模糊——实测 940×680
    面板上"输入区外壳 repaint() 一次"从 0.26 ms 涨到 7.2 ms（28 倍），滚动/悬停全压
    在这条路径上。垫一层和卡片等大的空面片去投影也救不了（重绘区域里每一层都要重画，
    5.6 ms）。所以只在尺寸变化时渲染一次，之后子控件重绘只多一次按裁剪区域的贴图。

    ``ratio`` 是屏幕缩放比：高分屏上按物理像素渲染再把 dpr 记回图里，阴影不会被放大成
    一团糊边（这一条与跨屏/混合 DPI 的项目约束同向）。
    """
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QImage, QPainter, QPainterPath
    from PySide6.QtWidgets import (
        QGraphicsDropShadowEffect,
        QGraphicsPixmapItem,
        QGraphicsScene,
    )

    scale = max(1.0, float(ratio))
    width = max(1, int(round(size.width() * scale)))
    height = max(1, int(round(size.height() * scale)))
    pad = max(1, int(round(theme.SHELL_MARGIN * scale)))
    radius = float(theme.RADIUS_WINDOW) * scale

    card = QPixmap(width, height)
    card.fill(Qt.GlobalColor.transparent)
    painter = QPainter(card)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(theme.SURFACE))
    shape = QPainterPath()
    shape.addRoundedRect(QRectF(0.0, 0.0, float(width), float(height)), radius, radius)
    painter.drawPath(shape)
    painter.end()

    item = QGraphicsPixmapItem(card)
    effect = QGraphicsDropShadowEffect()
    effect.setBlurRadius(theme.SHELL_SHADOW_BLUR * scale)
    effect.setOffset(0.0, theme.SHELL_SHADOW_DY * scale)
    red, green, blue, alpha = theme.SHELL_SHADOW_RGBA
    effect.setColor(QColor(red, green, blue, alpha))
    item.setGraphicsEffect(effect)
    scene = QGraphicsScene()
    scene.addItem(item)

    image = QImage(width + pad * 2, height + pad * 2,
                   QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    scene.render(
        painter,
        QRectF(0.0, 0.0, float(width + pad * 2), float(height + pad * 2)),
        QRectF(float(-pad), float(-pad), float(width + pad * 2), float(height + pad * 2)))
    painter.end()
    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(scale)
    return pixmap


class _ConfirmHop(QObject):
    """把后台线程上 `QtConfirmBroker.ask()` 的结论送回 GUI 线程。

    `ask()` 的契约是"在**协调器线程**上阻塞，GUI 线程建窗"（`pet/agent_exec/confirm.py`）。
    面板就是 GUI 线程，直接调它会把事件循环一起等死（窗口永远建不出来），所以危险命令
    （`/clear`、`/undo`）的这次确认走一条短命 worker 线程；跨线程只认 Qt 的排队信号，
    因此这里只需要一个带 `signal` 的 QObject——它不持有面板，也不做任何判断（决定在
    `AssistantPanel._on_command_confirmation_decided` 里）。
    """

    decided = Signal(str)


class _PrepareHop(QObject):
    """把 worker 线程上的「附件取材做完了」投到 GUI 线程（4.5.0 P0-2）。

    与 `_UndoHop` / `_ConfirmHop` 同一形态：**只投递、不判断、不持有面板**。载荷是
    `(AttachmentSendPayload, token)`——两个都写成 `object`（令牌比较归接收槽，签名里
    写 `int` 在跨线程排队时是最难查的一类错）。

    为什么需要它：发送前的附件取材（文本 / ZIP / OOXML / PDF / 图片 base64）原先整段
    跑在 GUI 线程上，拖一份大 PDF 进来按发送，面板与桌宠一起停住。现在它在一条短命
    worker 线程上跑，跨线程只认 Qt 的排队信号。
    """

    finished = Signal(object, object)


#: 发送前附件取材的**等待上限**（秒）。到点就这一轮不发、如实说原因：界面宁可让用户
#: 重按一次发送，也不许把他关在一个没有反馈的等待里（这条等待是嵌套在发送路径里的）。
ATTACHMENT_PREPARE_TIMEOUT = 30.0
#: 四种**自己造成的**中断原因（用户在等附件的时候动了手：停止 / 关窗 / 超时 / 切会话）。
PREPARE_STOPPED = "已停止"
PREPARE_CLOSED = "窗口关掉了"
PREPARE_TIMEOUT = "附件准备超时"
#: 准备期间会话被切走 / 等附件那句话，都在 `send_prep` 里（快照身份的唯一一份判断）。
#: 计划已批准、但这一轮还在跑：派发被排到收口之后（`_start_pending_plan`）。
PENDING_PLAN_START = "pending"


@dataclass(frozen=True)
class _PrepareOutcome:
    """一次发送准备的结果：`payload` 为 None = 没成功，`reason` 是给用户看的那句话。"""

    payload: object = None
    reason: str = ""
    #: 状态行的 kind（`stopped` / `failed` / 空串 = 还原成准备之前那句）
    kind: str = ""
    #: 结果回来时**它已经不属于眼前这份输入**（会话/输入代次换了）：调用方必须原样收手
    #: ——不派发、不上屏、不碰现在的输入区与草稿（那是另一条会话的东西）。
    stale: bool = False


class _AskUserBridge(QObject):
    """把**工具线程**上的「有人问了一句」投到 GUI 线程（`ask_user` 的呈现器）。

    契约照抄 `pet.chat.agent_ask` 的模块文档：呈现器在**工具线程**上被调用，只能
    「投递 + 立刻返回」，绝不许在里面等用户（那会把工具线程与 GUI 线程一起卡住）。
    所以这里只做一件事——`asked.emit(question, ticket)`；建卡、等用户点、`ticket.answer()`
    全部发生在 GUI 线程的槽里（`AssistantPanel._on_ask_question`）。

    跨线程只认 Qt 的**排队**信号（`Qt.QueuedConnection`，显式指定而不是靠 auto 推断：
    呈现器也允许在 GUI 线程被同步调用——那时排队仍然成立，界面不会在工具调用的中途
    重入）。它不持有面板、不做任何判断，与 `_ConfirmHop` 同一形态。

    票据**不在这里收口**：面板在回合终态 / 关窗 / 停止时统一关门（见
    `_close_ask_surface`）。即使一条都没关，内核也会自己超时或被取消收口——不会挂死。
    """

    asked = Signal(object, object)

    def present(self, question, ticket) -> None:
        """呈现器本体（工具线程调用）：只投递，立刻返回。"""
        self.asked.emit(question, ticket)

    def __call__(self, question, ticket) -> None:
        self.present(question, ticket)


# ---------------------------------------------------------------- 助手状态镜像（P2）
# 桌宠镜像（`pet/agent_link/assistant_mirror.py`：映射表 + 去重/限速/静默降级）上一批
# 就交付了，但全仓 0 处调用；这一节只做**接线**——真正的"状态长什么样"一个字都不复制。
# 状态名逐字对齐内核的 `MIRROR_STATES`（`tests/test_assistant_mirror_wiring.py` 把这层
# 对齐钉成断言）：助手侧若换词，必须先改内核那张表，否则桌宠那边按 `unknown_state`
# 静默拒收，用户只会看到"没反应"。
#
# **刻意不在模块顶层 import 那个内核**：它是 `pet.agent_link` 包的下属模块，import 会
# 先执行父包的 `__init__.py`（Qt + 四个监视器 + 桥目录读方），那笔成本不该出现在打开
# 助手的路径上（`tests/test_perf_guards.py` 守着模块面）——所以这里只有字符串字面量。
_MIRROR_WORKING = "working"
_MIRROR_AWAITING_ANSWER = "awaiting_answer"
_MIRROR_AWAITING_PLAN = "awaiting_plan"
_MIRROR_DONE = "done"
_MIRROR_FAILED = "failed"
_MIRROR_STOPPED = "stopped"

#: 本模块**会**发布的全部镜像状态（六个发布点：干活 / 等你回答 / 等你批准 / 完成 /
#: 失败 / 停止）。测试读它钉「面板与内核只有一套词」，也防止有人加了发布点却忘了
#: 在这张表里回答"桌宠怎么表现"。
MIRROR_PUBLISHED_STATES: tuple[str, ...] = (
    _MIRROR_WORKING,
    _MIRROR_AWAITING_ANSWER,
    _MIRROR_AWAITING_PLAN,
    _MIRROR_DONE,
    _MIRROR_FAILED,
    _MIRROR_STOPPED,
)

#: 计划批准之后自动派发的那条**用户可见指令**（4.5.0 P0-3）。
#:
#: 为什么是一句"用户说的话"而不是一条伪造的助手回答：批准之后要真的开一个回合，而
#: 回合的输入天然属于用户——它是用户点「开始执行」这一下的语义。写成用户消息，历史、
#: 落盘、`U0,A0` 顺序、记忆提炼（`memory_text` 同一条字符串）全都自动正确；写成助手
#: 正文则是把"没发生过的一段回答"塞进档案，那是最难被用户发现的一类造假。
#: 计划正文不必在这里重复：`plan_mode` 的 `executing` 注入段已经把它带进 system 提示。
APPROVED_PLAN_INSTRUCTION = "按已批准计划开始执行。"


def assistant_mirror_manager(host):
    """面板手里的桌宠宿主 → 接收助手状态的管理器；拿不到返回 ``None``。

    两条渲染拓扑各有一条路，都只读属性（`AGENTS.md`：两个拓扑、一份语义）：

    - **legacy**：`_chat_host()` 就是 `PetWindow`，管理器挂在自己的
      ``agent_link_manager`` 上；
    - **overlay**：`_chat_host()` 是 `app._OverlayChatHost`（只有 ``_shell`` 一个槽），
      管理器在它持有的 `OverlayShell.agent_link_manager` 上。

    单进程多宠时管理器自己的 ``win`` 是 `MultiWindowProxy`（扇出到每只可见宠），
    面板不需要知道这件事——它只认 ``publish_assistant_state`` 这一个入口。

    读不到（独立进程 / 宿主是替身 / 联动模块停用 / 管理器已经 shutdown）一律
    ``None``：这正是"静默降级"的意思，调用方不必判空崩溃，也不必弹窗。
    """
    if host is None:
        return None
    for carrier in (host, getattr(host, "_shell", None)):
        if carrier is None:
            continue
        manager = getattr(carrier, "agent_link_manager", None)
        if callable(getattr(manager, "publish_assistant_state", None)):
            return manager
    return None


class _RecoveryCard(QFrame):
    """「上次这一轮没做完」：真实计数 + 继续 / 重试 / 放弃三个显式动作。

    为什么是一张卡而不是一条状态行：这一轮的信息（完成几个、几个结果未知、是否曾
    停止）是**用户做决定要看的证据**，而三个动作是**新的用户授权**（继续/重试会发
    模型请求，放弃只标终态）。塞进状态行会把"证据"和"提示"混成一句，也放不下三个入口。

    文案纪律：只说事实（`turn_journal.recovery_card_text` 给的计数与原因码），不劝、
    不猜、不承诺"能恢复成功"。写不进去的那一轮（`degraded`）不给「继续」——记录
    不完整时不宣称可恢复。
    """

    def __init__(self, parent, *, title: str, detail: str, can_continue: bool,
                 on_continue, on_retry, on_abandon, can_retry: bool = True,
                 on_retrieve=None, has_supplements: bool = False) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-recovery")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("assistant-recovery-title")
        self.title_label.setFont(theme.sans_font(theme.BODY_PX, QFont.Weight.DemiBold))
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.title_label)

        self.detail_label = QLabel(detail, self)
        self.detail_label.setObjectName("assistant-recovery-detail")
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.detail_label)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.continue_button = self._action(
            "继续这一轮", on_continue, "assistant-recovery-continue",
            "带着上一轮的折叠事实开一个新回合：先核对真实产物，不重放旧动作")
        self.retry_button = self._action(
            "重试", on_retry, "assistant-recovery-retry",
            "用原来那句话重新开一个回合（上一轮保持未完成的历史）")
        self.abandon_button = self._action(
            "放弃", on_abandon, "assistant-recovery-abandon",
            "只在这里标成放弃：不发请求、不动任何文件")
        self.retrieve_button = None
        if on_retrieve is not None and has_supplements:
            self.retrieve_button = self._action(
                "取回补充", on_retrieve, "assistant-recovery-retrieve",
                "把保存下来的补充原话与附件放回输入区（不会自动发送）")
        self.continue_button.setEnabled(bool(can_continue))
        if not can_continue:
            self.continue_button.setToolTip(
                "这一轮的事件记录不完整或不可读，无法据此准确继续；可以重试或放弃。")
        self.retry_button.setEnabled(bool(can_retry))
        if not can_retry:
            self.retry_button.setToolTip(
                "这条会话里已经找不到那一轮的原始用户输入；不能拿另一句话冒充重试，"
                "只能放弃或重开会话。")
        row.addWidget(self.continue_button)
        row.addWidget(self.retry_button)
        if self.retrieve_button is not None:
            row.addWidget(self.retrieve_button)
        row.addWidget(self.abandon_button)
        row.addStretch(1)
        layout.addLayout(row)

    def _action(self, text: str, handler, name: str, tip: str) -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAutoDefault(False)
        button.setDefault(False)
        button.setToolTip(tip)
        button.setAccessibleName(text)
        button.setAccessibleDescription(tip)
        button.clicked.connect(lambda _checked=False, fn=handler: fn())
        return button

    def text(self) -> str:
        """卡上两行字的合并视图（测试与证据脚本按它读事实，不读控件内部）。"""
        return f"{self.title_label.text()}\n{self.detail_label.text()}"


class AssistantPanel(
    UndoUIMixin,
    ProblemNoticeMixin,
    TurnQueueMixin,
    ModeChipMixin,
    notify_mod.DeliveryNoticeMixin,
    QDialog,
):
    """助手主面板（非模态；关闭即销毁）。

    提示行（普通提示 5 秒 / 问题行常显、一行多条独立事实）的实现与键表在
    `pet/assistant/problem_notice.py`，运行模式位在 `pet/assistant/mode_chip.py`，
    后台交付通知在 `pet/assistant/notify.py`；
    本类只通过 mixin 拿到同一份方法名。
    """

    #: 后台滚动摘要完成 → GUI 线程刷新内存快照：(session_id, summary, updated_at)
    compaction_applied = Signal(str, dict, str)

    def __init__(self, config, parent=None, *, pet_window=None, service=None,
                 notifier=None, reveal_session=None) -> None:
        super().__init__(parent)
        self.config = config
        self.pet_window = pet_window
        self._bind_delivery_notice(notifier, reveal_session)
        self.setObjectName("assistant-window")
        self.setWindowTitle("肥鱼助手")
        #: 卡片阴影图的缓存：(外壳尺寸, 屏幕缩放比, QPixmap)。
        self._shadow_cache: tuple[QSize, float, QPixmap] | None = None
        #: 拖拽改尺寸时先拉伸旧阴影顶着，停手后再重算（一次重算在高分屏上 39 ms）。
        self._shadow_settle = QTimer(self)
        self._shadow_settle.setSingleShot(True)
        self._shadow_settle.setInterval(120)
        self._shadow_settle.timeout.connect(self._settle_shadow)
        # 与托盘/任务栏/安装包同一个软件图标；无边框后任务栏仍读这一份。
        self.setWindowIcon(load_application_icon())
        # 无边框：顶部自定义拖动区 + 右上最小化/关闭 + 右下 QSizeGrip。关窗仍然走
        # `closeEvent → release_window_when_idle`（见模块 docstring），不另开收口路径。
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        # 窗口本体**透明**：外框是里面那层浮起来的圆角卡片（`QFrame#assistant-shell`，
        # 圆角 + 1px 描边 + 外侧阴影），四边各留 `theme.SHELL_MARGIN` 让阴影落下去。
        # 之前整窗是一块不透明直角矩形贴死窗口边界，所以看起来"板直"。
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        # A1：最小高度与首开尺寸按**这块屏剩下的逻辑空间**夹一次。设计下限是
        # 860×580，但 1366×768 屏 @150% 只有 911×512 的逻辑工作区 —— 无条件用它就是
        # "窗口比屏幕高、输入区被推出下沿"。屏幕够大时这里一个像素都不改
        # （`fit_window_to_workspace` 只在工作区更小时才收）。
        minimum, size = theme.fit_window_to_workspace(
            theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, workspace_logical_size(self))
        self.setMinimumSize(*minimum)
        self.resize(*size)

        # 整个面板区域都算投放区（用户原话：「不能拖文件进来」）：指针下的子控件
        # 不接 drops 时，Qt 沿父链上溯到**窗口**，由下面的 dragEnter/dropEvent 接住。
        self.setAcceptDrops(True)
        # K6B2：**忙时关窗只隐藏**——这一轮还在跑的时候不许销毁窗口/服务/worker，
        # 也不许 stop（关窗 ≠ 应用退出）。隐藏之后等到彻底终态、回复与补充都落盘，
        # 才排一次延迟释放；用户在那之前重开就取消它。
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self._release_scheduled = False
        self._release_committed = False
        self._deferred_release = False
        self._release_notified = False
        #: 这次隐藏是"忙时关窗"：等终态后要在持久化完成之后延迟释放
        self._hidden_while_busy = False
        #: 释放策略（宽限期/写盘复查/取消）在责任模块里；这里只留可观察标记。
        self._release_ctl = deferred_release_mod.DeferredRelease(self)
        # 交付确认与自动释放共用的非阻塞写盘屏障；失败时保留窗口和内存副本。
        self._delivery_barriers: dict[str, dict] = {}
        self._unwritten_turn_messages: dict[str, ChatMessage] = {}
        self._persistence_rejected = False
        self._delivery_save_failed = False
        self._move_zones: list[QWidget] = []
        self._accent = theme.accent_for(config)

        self.settings = config.chat_settings()
        self.store = session_view.store(config)
        self.session = self._get_session()
        # 启动第二刀：`ChatService` 是**引擎**，不是窗口的一部分。没有注入 service 时
        # 这里只留空槽（`self._service is None`），等首帧画出来之后由后台预热把它备好、
        # 再在 GUI 线程建出来（见 `_start_heavy_warmup` / `_on_heavy_ready`）。任何
        # 提前碰 `self.service` 的路径（`service` 属性）会就地建——行为与改动前一致，
        # 只是那一次付全价，不会悄悄坏掉。
        self._service = None
        self._service_wired = False
        self._warm_kicked = False
        #: 预热完成后的那一次收口已经做过了（幂等；`_poll_heavy_ready` 会反复问）
        self._warm_ready_done = False
        #: 首次发送要用的两条只读查询（provider 配置 / 执行器装配）已经付过了
        #: （幂等；见 `_ensure_lookup_warm`）
        self._lookup_warmed = False
        #: 盯着预热的 80 ms 定时器（只在预热的几百毫秒里跑，就绪即停）
        self._warm_timer: QTimer | None = None
        #: 执行卡片 Presenter（首帧之后随 `_attach_service` 一起建，见 `_attach_exec_cards`）
        self.exec_cards = None
        self._bubbles: list[AssistantBubble] = []
        self._active_request_id: str | None = None
        self._active_run_id: str | None = None   # B1：本回合的 runId（落盘盖章按它查分支）
        #: 本轮 agent 运行环境（关闭时要拿它的执行协调器发布回合失效）
        self._active_runtime = None
        self._busy = False
        #: 4.5.0 P0-2：**在途的发送准备任务**（附件取材在 worker 线程上跑时的那一份）。
        #: 它是单飞闸（同一时刻只允许一个）、也是关窗/停止时的取消凭据。None = 没有在跑。
        #: 内容：token / payload / cancelled / hop。
        self._prepare_job: dict | None = None
        #: 等待期间用户动了手（停止 / 关窗）时的原因；`_send_text` 收尾按它决定"不发"。
        self._prepare_interrupt = ""
        #: 准备任务的自增令牌（迟到结果按它比对，不认"第几个"只认"是不是同一个"）
        self._prepare_seq = 0
        #: **输入代次**：每换一次会话（`_load_session`：新建 / 侧栏选中 / 重开 / 删除后
        #: 重建）就 +1。准备任务带着按下发送那一刻的 `(会话 id, 代次)`，回来时这一对
        #: 必须还是当前那一对——否则说明用户已经走开，结果一律作废（Astra 2026-11-01 P1：
        #: 旧实现只认"有没有任务"，A 的正文与附件就跟着当前会话发到了 B）。
        #: 光比会话 id 不够：A→B→A 三个来回之后 id 又相等了，而输入区早已被替换过。
        self._composer_epoch = 0
        #: K6A 本轮补充队列（`pet/chat/steering.py`；`prepare_turn` 装配，忙时按发送键用它）
        self._steering = None
        #: 队列绑定的回合 id（= 本轮用户消息 id）：拿错回合/会话的 offer 一律被拒
        self._steering_turn_id = ""
        #: K6B1 本回合的事件流水（`pet/assistant/turn_journal.py`；`prepare_turn` 装配）。
        #: 面板只做三件事：派发时记 turn_started、offer 记一笔、停止记一笔；
        #: 模型/工具/steering 注入/终态全在生成线程写（不占 GUI 线程）。
        self._journal = None
        #: K7 本回合的用量计量器（`pet/assistant/usage.py`；`prepare_turn` 装配）。
        #: 面板只读它（本轮/累计），收口与写盘都在生成线程。
        self._usage = None
        #: K7 压缩可见性：正在压缩的会话 id 与一个非阻塞轮询（读的是
        #: `compaction.compaction_state` 真源，不新增状态、不新增线程）
        self._compaction_session = ""
        self._compaction_ticks = 0
        self._compaction_timer = QTimer(self)
        self._compaction_timer.setInterval(300)
        self._compaction_timer.timeout.connect(self._poll_compaction)
        #: 恢复卡（崩溃后重开才出现）与它对应的折叠结果
        self.recovery_card = None
        self._recovery_view = None
        self._recovery_context: dict = {}
        #: P1-2 消息流里的**计划卡**（等批准 / 执行中才有；None = 现在没有）。
        #: 「有没有」只由磁盘上那份计划产物决定（`_refresh_plan_card` 每次按快照重算），
        #: 所以换会话、重开面板、点完动作之后看到的是同一份事实。
        self._plan_card = None
        #: P2 接线：上一次**发布过**的计划态（`off` / `planning` / `awaiting_approval` /
        #: `executing`）。`_refresh_plan_ui` 每回合收口、每次配置发布、每次状态行刷新
        #: 都会被叫一次，照原样发就是每帧一条；这一枚闩把发布压成"该变的那一刻一次"。
        self._mirror_plan_state = ""
        #: P0-3：已经**因为批准而开过执行回合**的那一份计划 `(会话 id, 版本)`。它与状态机
        #: 互为第二道闸：`executing` 再点「开始执行」本来就被 `transition` 拒掉，这一枚
        #: 记忆挡住的是"重复信号 / 迟到重复点击"那一类在状态已经写盘之后才到的第二次。
        self._approved_plan_turn: tuple | None = None
        #: P0-3：批准发生在这一轮还在跑的时候 —— 派发排到一个**只有一个槽位**的待办上，
        #: 由 `_set_busy(False)` 在收口后兑现（`_start_pending_plan`）。None = 没有待办。
        self._pending_plan_start: tuple | None = None
        #: `ask_user`（问一句）的三件接线物：
        #: ① `_ask_bridge` 是本回合**呈现器**（`turn.prepare_turn(ask_user=...)`）；
        #: ② `_ask_ticket` 是那一问的唯一把手（回答/关门都走它，None = 现在没人等）；
        #: ③ `_ask_card` 是消息流里那张卡（票没了它也该收，见 `_close_ask_surface`）。
        #: 截止时间是**一个单发定时器**（`_ask_timer`），不是轮询：等 120 秒也只有一次
        #: 唤醒，等待本身挂在工具的 `threading.Event` 上。
        self._ask_bridge = None
        self._ask_ticket = None
        self._ask_card = None
        #: 写授权（2026-10-31）：本回合的**写确认面**（`pet.assistant.write_confirm`）。
        #: 每回合新建一个并交给 `turn.prepare_turn(write_confirmer=...)`；工具线程在它上面
        #: 阻塞等一次点击，建卡发生在 GUI 线程（桥自己的 queued 槽）。停止 / 关窗 /
        #: 回合收口都要 `cancel()` 它，否则那个工具线程会一直等到超时。
        self._write_bridge = None
        self._ask_timer = QTimer(self)
        self._ask_timer.setSingleShot(True)
        self._ask_timer.timeout.connect(self._on_ask_deadline)
        #: A6：忙时扫不了恢复记录——**这件事不许被忘掉**，本轮收口后要补扫一次，
        #: 否则"这一轮没做完"的入口要一直等到换会话/重开才出现。
        self._recovery_deferred = False
        #: D3 接线：任务注册表（懒建；None = 还没用到）。**一个面板一份**：侧车根跟着
        #: 配置目录走，关窗之后磁盘上那份还在（重开的面板读得回）。
        self._job_registry = None
        #: 本回合的 job 把手：``{"session_id", "job_id", "owner"}``。None = 这一轮没有
        #: 登记成 job（没注册表 / 注册被拒）。结算只认这一份，所以"终态只结算一次"是
        #: 结构性的——`_settle_turn_job` 先把它摘掉再结算。
        self._turn_job: dict | None = None
        #: 回合代次（每次真派发 +1）：交付屏障与镜像发布都按它认「这是哪一轮」，
        #: 旧轮的慢写盘结算时不许把新回合的 working 盖成终态。
        self._turn_serial = 0
        #: D12 接线：会话全文检索的**唯一**一个检索器（懒建；每次重建 = 每次付冷态）
        #: 与它的控制器（worker/令牌/去抖都在 `search_ui` 里）。
        self._session_searcher = None
        self._search_controller = None
        #: 最近一次**完整**的检索报告（测试与探针读它；None = 还没有过）。
        self._search_report = None
        #: 已 offer、**还没落盘**的补充：id → 消息对象（steering 事件到达时按它落盘）
        self._steering_pending: dict[str, ChatMessage] = {}
        #: 同上，id → 屏上的气泡（落盘顺序与屏上顺序要一致，必要时整块挪到回答之后）
        self._steering_bubbles: dict[str, object] = {}
        #: 视图是否"贴在底部"（用户往上翻就停跟；有新内容/自己滚到底就恢复）
        self._stick_to_bottom = True
        self._scroll_pin_timer = ScrollPin(self, self._follow_bottom)  # chat/scroll_pin
        #: 程序正在自己贴底（这期间的 valueChanged 不算用户意图）
        self._auto_scrolling = False
        #: 上一次的滚动值：判断"这一步是往上还是往下"用**方向**，不用离底多远
        #: （细粒度滚轮一步只走 1–3px，拿距离判会把整段手势读成"还在底部"）
        self._last_scroll_value = 0
        #: 会话列表：最近一次读到的元信息（搜索只过滤这份快照，不再读盘）
        self._session_metas: list = []
        #: 鼠标停在会话列表的第几行（-1 = 没停在任何一行）；行内按钮据此显示
        self._rail_hover_row = -1
        #: 就地改名的编辑器与它正在改的那条会话
        self._rename_editor = None
        self._rename_session_id = ""
        #: 在跑那一行的活动标记转角（只有一行，90ms 推进一次）
        self._spin_angle = 0
        self._spin_timer = QTimer(self)
        self._spin_timer.setInterval(90)
        #: 当前打开着的会话菜单（没有它就被 Python 回收掉了）
        self._session_menu: QMenu | None = None
        #: 首次显示时把键盘焦点放到输入区（而不是侧栏第一个按钮）
        self._initial_focus_done = False
        #: 拖放进入时暂存状态行（原文, 是否可见），离开/投放后按它还原
        self._drop_restore_state: tuple | None = None
        #: 输入法**组合态**里有没有待上屏的拼音（A2：组合态下 Enter 不发送）
        self._ime_composing = False
        #: C2：斜杠命令面（声明表 + 回调）。候选面板控件在 `_build` 里建，`bind` 现在做：
        #: 回调只认方法（不依赖任何控件），所以装配可以早于建窗。
        self._commands = commands_mod.CommandRegistry()
        self._bind_command_handlers()
        #: 候选面板现在"开着"没有。**真源是这个布尔**，不是控件的 `isVisible()`：面板
        #: 没 show 时子控件也报不可见，键盘拦截不该因此失效（离屏用例与探针同理）。
        self._palette_open = False
        #: 上一次因"刚补全"压住的文本：补全之后那一格不该立刻又把候选弹回来。
        self._palette_muted_for = ""
        #: 当前这一屏候选的**全量**（不是被 `max_rows` 收窄后的那几条）：输入区挪位置之后
        #: 要按新的可用高度重新收一遍，靠它重算（不能让面板自己记住一份裁剪结果）。
        self._palette_candidates: tuple = ()
        #: 正在等的那张**危险命令确认**（broker / hop / request_id / 解析结果）。收尾要能
        #: 关掉它，所以它是一个整体：关窗、取消、决定回来之后都只走
        #: `_confirm_pending = None`。（`/clear` 与 `/undo` 共用这一张卡，不许各造一套。）
        self._confirm_pending: dict | None = None
        #: 卡上「撤回这一轮」点的是**哪一轮**：确认卡会跨一次事件循环回来，所以这枚
        #: 待办回合要活到第二次 invoke 为止（`undo_turn` 读完就清）。
        self._pending_rewind_turn = ""
        #: 正在后台跑的那一次撤回（None = 没有）。它同时是**单飞闸**：第二次 `/undo` 在
        #: 预检里就被它挡下。为什么不靠内核 `turn_rewind._LOCK` 去串行——那把锁被
        #: `restore()` **整段**持有，在 GUI 线程上等它，冻结只是换个时刻发生。
        self._undo_job: dict | None = None
        #: 撤回的代（每起手 +1，关窗/隐藏再 +1）。迟到的排队信号靠它**作废**，而不是
        #: 打到新状态上。
        self._undo_seq = 0
        #: 撤回期间结束的回合收口（"欠一次"）：那一刻 `settle()` 会在 GUI 线程上等同一把
        #: 锁，所以先记在这儿，等后台那次撤回做完再补跑（`_flush_rewind_owed`）。
        self._rewind_owed: list = []

        self._build()
        self._style()
        self._connect()
        # 配置发布（外部 reload / 本窗保存）之后要能通知到**已存在**的面板只刷状态
        # （复审 P1-2）：登记进进程级弱集合，关闭后自动消失。
        live_panels.register(self)
        # 上一次关窗留下的设置草稿（本次运行内）：设置页是懒建的，先把它报到
        # 侧栏那颗「设置」上，否则重开助手看到的仍是干干净净的「设置」，草稿等于被藏起来了
        # （复审 P1-3）。
        self._sync_settings_flag()
        # 启动第二刀：`refresh_status()` 不在构造期跑。它要算"这一轮生效的三个根"，
        # 而那条链（`turn` → `agent_write` → `agent_tools`）实测 165 ms，全都只是为
        # 了顶栏那一行文字与一个悬停明细。首帧之后由 `_on_heavy_ready` 补一次
        # （那时预热已经把模块备好，剩 ~20 ms）；在那之前顶栏状态行是空的、
        # 「免确认执行」徽标不亮——两个都只是事实陈述，晚几百毫秒出现不影响操作。
        self._status_refreshed = False
        #: 预热还没跑完时按下发送：等引擎装好再派（见 `send_message` / `_on_heavy_ready`）
        self._send_when_ready = False
        self.refresh_sessions()
        self._load_session()
        # 调用方注入了 service（测试替身、或复用既有引擎的宿主）：立刻接上，语义与
        # 改动前逐位一致——注入的那一刻它就是可用的。但**顶栏事实仍然排到事件循环的
        # 第一拍**：那条链（turn → agent_write → agent_tools）实测 165 ms，全是为了首帧
        # 之上的一行文字，构造期付它就是让开窗变慢。排一发而不是直接调，任何跑起事件
        # 循环的宿主都会拿到同一份事实（`_on_heavy_ready` 那条路也在做同一件事，幂等）。
        if service is not None:
            self._attach_service(service)
            QTimer.singleShot(0, self, self.refresh_status)

    # ------------------------------------------------------ 引擎（启动第二刀）
    @property
    def service(self):
        """本窗的 `ChatService`。没有就**现在**建一个（懒槽，见 `__init__` 的说明）。

        为什么是属性而不是普通属性：面板里 20 处 `self.service.xxx` 全都是"用到才需要"，
        让它们各自触发建实例，比在每个调用点加一句 `if self._service is None` 稳——
        漏一处就是 `AttributeError: 'NoneType'` 砸在用户脸上。
        """
        return self._ensure_service()

    @service.setter
    def service(self, value) -> None:
        self._service = value

    def service_built(self) -> bool:
        """真 `ChatService` 已经建出来了没有（探针与测试读这个，不触发创建）。"""
        return self._service is not None

    def heavy_ready(self) -> bool:
        """首帧之后的预热是否已经跑完（`entry` 与探针读这个，不触发创建）。"""
        return heavy_imports.warm_ready()

    def _ensure_service(self):
        if self._service is None:
            self._attach_service(heavy_imports.chat_service()(parent=self))
        return self._service

    def _attach_service(self, service) -> None:
        """把一个 `ChatService`（真的或替身）接上本面板：关广播 + 挂提炼 hook + 接线。

        启动第二刀把这段从 `__init__` 里搬出来的唯一原因是**时机**：真 service 要等
        首帧之后才建，而接线必须跟着建的那一刻发生（替身注入时则立刻发生）。
        """
        self._service = service
        # 助手任务正文**不进**进程级「回复完成」广播（4.5.0 终审阻断 B）：那条广播的
        # 消费者是 AI 回复朗读与灵动岛的 AI 预览/动效，两者都以"这是一条 AI 对话回复"
        # 为前提。助手沿用同一个 ChatService 实现（不复制第二套网络层），只在构造后
        # 关掉广播；自己的 finished 信号、会话落盘、档 B 提炼都不受影响。
        _mute = getattr(service, "set_broadcast_finished", None)
        if callable(_mute):
            _mute(False)
        # 档 B 静默记忆提炼（4.5.0）：与 AI 对话同一套实现、同一套护栏，只有两点不同——
        # 记忆文件是助手自己的 `sessions[-inst]/assistant/memory.json`，模块闸读
        # `feature_id="assistant"`（关掉助手就不提炼）。
        service.memory_extract_hook = self._schedule_memory_extract
        self._connect_service(service)
        self._attach_exec_cards()

    def _connect_service(self, service) -> None:
        """service → 面板的六个信号（幂等：重复接同一份只接一次）。"""
        if self._service_wired:
            return
        pairs = (
            ("started", self._on_started),
            ("delta", self._on_delta),
            ("activity", self._on_activity),
            ("finished", self._on_finished),
            ("error", self._on_error),
            ("stopped", self._on_stopped),
        )
        for name, slot in pairs:
            signal = getattr(service, name, None)
            if signal is not None:
                signal.connect(slot)
        self._service_wired = True

    def _kick_heavy_warmup(self) -> None:
        """第一次显示之后才起后台预热（启动第二刀）。

        为什么不在 `__init__` 里起：预热会抢 CPU 与 GIL，构造期起它等于和"把窗口画
        出来"抢同一段时间。这里用 `singleShot(0)` 再退一步，让这一帧先把 paint 处理完，
        再让预热线程开始 import——窗口已经在屏上了，桌宠动画照常跑。
        """
        if self._warm_kicked:
            return
        self._warm_kicked = True
        QTimer.singleShot(0, self, self._start_heavy_warmup)

    def _start_heavy_warmup(self) -> None:
        """起后台预热，并用一个很轻的轮询把"就绪"接回 GUI 线程。

        为什么轮询而不是跨线程信号：预热只做 import 与一次字体度量，没有"进度事件"
        可发；一条 80 ms 的定时器在整段预热（≈0.6 s）里只跑七八拍，代价可以忽略，
        却省掉一整个"回调对象可能已经被销毁"的失败面（预览脚本里就真撞过一次
        `Signal source has been deleted`）。定时器只做一件事：`warm_ready()` 一真就收摊。

        `self.font()` 在这里取（GUI 线程），交给预热线程去做 `⋯` 的字形整形：那一步
        必须用**本面板的字体**（气泡继承它），而拿控件字体这件事只能在 GUI 线程做。
        """
        if heavy_imports.warm_ready():
            self._on_heavy_ready()
            return
        heavy_imports.warm(self.font())
        if self._warm_timer is None:
            self._warm_timer = QTimer(self)
            self._warm_timer.setInterval(80)
            self._warm_timer.timeout.connect(self._poll_heavy_ready)
        self._warm_timer.start()

    def _poll_heavy_ready(self) -> None:
        if not heavy_imports.warm_ready():
            return
        if self._warm_timer is not None:
            self._warm_timer.stop()
        self._on_heavy_ready()

    def _ensure_lookup_warm(self) -> None:
        """把"首次发送时才算得出来"的两条只读查询在 GUI 线程先跑一遍（幂等）。

        两笔都是**进程内一次性**，而且都必须在本线程做：

        * `turn.provider_config_for` —— 钥匙串后端探测与凭据读取（`SecretStore`）；
        * `exec_runtime_for` —— 启用自检（真跑一次子进程）+ `ExeRegistry.build` +
          确认面 broker。**必须 GUI 线程**：broker 是 QObject（`exec_runtime.py:342`），
          后台线程里造它就是跨线程建 Qt 对象。

        实测（本树，模块已预热）：`provider_config_for` 1.9 ms（钥匙串那 337 ms 已由
        `_warm_credential_store` 在后台线程付掉），`exec_runtime_for` 冷 **182.4 ms**、
        热 5.1 ms。后者就是这一条要吃掉的东西。

        为什么调用点有两处（`_on_heavy_ready` 与 `_send_text` 开头）：预热完成与"用户
        按下发送"之间隔着一次 80 ms 轮询，用户可能正好抢在那条缝里发送。放在
        `_send_text` 开头保证**任何**一条发送路径都先过这里；幂等标记让第二次之后
        只是一个布尔判断。失败只记不抛：算不出来时发送路径自己会再试（慢一点，但可用）。
        """
        if self._lookup_warmed:
            return
        self._lookup_warmed = True
        try:
            turn_mod.provider_config_for(self.config)
        except Exception:  # noqa: BLE001 - 只读查询：失败时发送路径会自己再算一次
            log.warning("预热 provider 配置失败（首次发送时会重算）", exc_info=True)
        try:
            from ..chat.exec_runtime import exec_runtime_for

            exec_runtime_for(self.config)
        except Exception:  # noqa: BLE001 - 执行器可关可缺：失败时发送路径会自己再算
            log.warning("预热执行器装配失败（首次发送时会重算）", exc_info=True)

    def _on_heavy_ready(self) -> None:
        """预热完成（或本来就不需要）：在 GUI 线程把真 `ChatService` 建出来并接线。

        只在**还没建**的时候建：用户可能已经在预热完成之前点了发送，那一轮就地建过
        实例了，这里不能换成第二个（会丢掉正在跑的 worker 的接线）。
        """
        if self._warm_ready_done:
            return
        self._warm_ready_done = True
        # 首次发送要用的两条只读查询先在这里付掉（≈180 ms，见 `_ensure_lookup_warm`）：
        # 放在"这一轮真的派出去"之前，用户按下发送时就不用再等它们。
        self._ensure_lookup_warm()
        # D3 接线：任务注册表也在这里建（实测 import + 构造 ≈ 28 ms）。它必须在
        # "真正派发"那一刻已经可用，而那条路径的预算只有 150 ms——把这一笔留在
        # 首次发送里会把实测顶到 177 ms（`test_first_send_is_instant_on_a_real_display`
        # 当场红）。放在首帧之后、用户按下发送之前，是这件事唯一不亏的位置。
        self._ensure_job_registry()
        # 设置页的未保存标记要读暂存，而暂存住在助手设置页那个模块里；那个模块是
        # 预热的目标之一，所以这一句放到预热完成之后（见 `_sync_settings_flag`）。
        try:
            self._sync_settings_flag()
        except Exception:  # noqa: BLE001 - 只是标签：读不到就保持现状
            log.debug("预热完成后对齐设置草稿标记失败（已忽略）", exc_info=True)
        if self._service is None:
            self._ensure_service()
        # 顶栏能力事实（三个根 + 徽标 + 空态建议）：模块已经备好，这里只花十几毫秒。
        if not self._status_refreshed:
            try:
                self.refresh_status()
            except Exception:  # noqa: BLE001 - 顶栏是事实陈述，读不到就保持空行
                log.warning("首帧之后刷新顶栏状态失败（已忽略）", exc_info=True)
        # 预热期间按下的发送：屏上已经说了"正在准备"，现在真的把它派出去。
        if self._send_when_ready:
            self._send_when_ready = False
            self.send_message()


    # ------------------------------------------------------------ 数据
    def _get_session(self):
        latest = self.store.latest(session_view.character_id())
        if latest is not None:
            return latest
        return self._unwritten_session()

    def _unwritten_session(self):
        session = session_view.new_session(
            self.config,
            provider_id=self.settings.active_provider,
            system_prompt=resolve_persona(self._persona_raw()),
            workspace=self._current_workspace_path(),
        )

        self._unwritten_id = session.session_id
        return session

    def _ensure_session_created(self):
        if getattr(self, "_unwritten_id", None) != self.session.session_id:
            return True
        if not self.store.save(self.session):
            return False
        self._unwritten_id = None
        return True

    def _persona_raw(self) -> str:
        value = self.config.get("assistant_persona", "")
        return value if isinstance(value, str) else ""

    # ------------------------------------------------------------ 构建
    def _build(self) -> None:
        # 窗口四边留出外壳阴影的透明边距：外层布局的边距 = SHELL_MARGIN，里面那张
        # `assistant-shell` 才是看得见的外框（圆角 + 1px 描边 + 外侧阴影）。
        margin = theme.SHELL_MARGIN
        outer = QVBoxLayout(self)
        outer.setContentsMargins(margin, margin, margin, margin)
        outer.setSpacing(0)

        self.shell = QFrame(self)
        self.shell.setObjectName("assistant-shell")
        outer.addWidget(self.shell)
        shell_layout = QVBoxLayout(self.shell)
        # 内容贴着描边内侧排：`assistant-shell` 的 QSS 1px 描边本身就占掉一层
        # （Qt 把样式表的 border 记进布局的内容矩形），这里再给边距就会变成 2px，
        # 与"内圆角 = 外圆角 − 描边宽"的算术对不上。
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        shell_layout.addLayout(body, 1)
        self._body_layout = body

        # 状态点是细头与底部状态行共用的同一枚（同一份"这轮在干嘛"的真值）
        self.status_dot = StatusDot(self)

        # 2026-11-01 结构回接（ops5.5 评审唯一一刀）：**常驻侧栏回来了**。品牌、新对话、
        # 会话搜索、会话列表、底部的设置与任务记录都在这一列里（208 / 窄端 200），
        # 主区是它右边那张白纸。侧栏自己的构造与几何全在 `pet/assistant/sidebar.py`
        # （骨架文件有行数预算，而且"侧栏有哪些块"本来就是另一件事）。
        self.sidebar = AssistantSidebar(
            self, pet_window=self.pet_window, config=self.config)
        # 点组头 = 切工作区；提交口与接线都在 `workspace_menu`（见 `attach_rail` 的理由）。
        workspace_menu.attach_rail(self)
        body.addWidget(self.sidebar)
        # 面板对外仍按老名字读这几个控件：它们是**同一份**控件（不复制第二份数据），
        # 只是现在住在侧栏里。
        self.session_search = self.sidebar.session_search
        self.session_list = self.sidebar.session_list
        self.sessions_heading = self.sidebar.sessions_heading
        self.recent_label = self.sidebar.recent_label
        self.rail_empty = self.sidebar.rail_empty
        self.new_session_button = self.sidebar.new_session_button

        self.main_frame = QFrame(self)
        self.main_frame.setObjectName("assistant-main")
        self.main_frame.setMinimumWidth(theme.MAIN_MIN_WIDTH)
        body.addWidget(self.main_frame, 1)
        main = QVBoxLayout(self.main_frame)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)

        main.addWidget(self._build_header())
        # W66-B1：运行中点关闭先问一句（页内确认条，挂在页栈之外所以换页也看得见）。
        self.close_confirm = attach_close_confirm(self.main_frame, main, self)
        # W69-F3：会话删除先问一句，同样是页内确认条（同一个位置，紧跟上面那一条）。
        self.session_delete_confirm = session_delete_confirm.attach(
            self.main_frame, main, self)

        # 主区自己是一个栈：一页对话 + 两张辅助页。隐藏页**不 setEnabled(False)**
        # （那会停掉后台更新），靠"不可见"让 Qt 焦点链自然跳过它们。
        self.page_stack = QStackedWidget(self.main_frame)
        self.page_stack.setObjectName("assistant-pages")
        main.addWidget(self.page_stack, 1)
        self._current_page = PAGE_CONVERSATION
        #: 进辅助页时记下的现场（触发控件 / 滚动值 / 输入文字与光标）
        self._page_return: dict = {}
        #: 辅助页显示期间被暂停的视觉 timer（脉冲 / 转圈）
        self._visual_paused = False

        # 消息区与空态共用一个栈：没有消息时是真正的欢迎面。
        self.conversation = QScrollArea(self)
        self.conversation.setObjectName("assistant-conversation")
        self.conversation.setWidgetResizable(True)
        self.conversation.setFrameShape(QFrame.Shape.NoFrame)
        # 竖着滚就好：气泡自己会换行，横向滚动条只会是一条永远不该出现的干扰线。
        self.conversation.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.conversation_body = QWidget(self.conversation)
        self.conversation_body.setObjectName("assistant-conversation-body")
        self.conversation_layout = QVBoxLayout(self.conversation_body)
        # 内容轴（A1）：列宽 = min(760, 可用 − 48)，剩下的左右留白就是内容轴。
        # 具体数值由 `content_axis()` 在 resizeEvent / 进页 / 返回时算一次（这里给初值）。
        self.conversation_layout.setContentsMargins(
            theme.CONTENT_AXIS, 18, theme.CONTENT_AXIS, 12)
        self.conversation_layout.setSpacing(16)
        self.conversation_layout.addStretch(1)
        self.conversation.setWidget(self.conversation_body)
        # 检索结果 → 命中项定位：等这次会话的布局结算完再算（见 `reveal.py` 的时序）。
        self.reveal = reveal_mod.MessageReveal(self.conversation, self)

        self.empty_state = AssistantEmptyState(
            self, pet_window=self.pet_window, config=self.config)
        self.empty_state.suggestion_picked.connect(self._on_suggestion)
        # 空态放在一个透明滚动区里：极窄或极矮时宁可让内容滚，
        # 也不要把窗口的最小高度顶上去（真机首轮就是被顶到 597）。
        self.empty_page = QScrollArea(self)
        self.empty_page.setObjectName("assistant-empty-scroll")
        self.empty_page.setWidgetResizable(True)
        self.empty_page.setFrameShape(QFrame.Shape.NoFrame)
        self.empty_page.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.empty_page.setWidget(self.empty_state)
        self.conversation_stack = QStackedWidget(self)
        self.conversation_stack.setObjectName("assistant-conversation-stack")
        self.conversation_stack.addWidget(self.empty_page)
        self.conversation_stack.addWidget(self.conversation)

        # 对话页 = 消息/空态栈 + 底部输入区（两者原来直接挂在主区布局里，A1 收进一页）。
        # **输入区永远贴底，两种状态同一个位置**（2026-11-01 结构回接）：旧版在空态把
        # "欢迎块 + 输入区"整组抬到光学中心，于是发出第一条消息时输入框会往上跳一次。
        # 现在页里只有两格，栈页吃掉全部余量、输入区按内容贴在页底；欢迎块在**它自己
        # 那片空间里**居中（`AssistantEmptyState` 的上下弹性）。不重挂父级（重挂会丢
        # 焦点与输入法组合态），也不复制第二份输入框。
        self.conversation_page = QWidget(self.page_stack)
        self.conversation_page.setObjectName("assistant-page-conversation")
        conversation_page_layout = QVBoxLayout(self.conversation_page)
        conversation_page_layout.setContentsMargins(0, 0, 0, 0)
        conversation_page_layout.setSpacing(0)
        conversation_page_layout.addWidget(self.conversation_stack, 1)

        bottom = QWidget(self.main_frame)
        bottom.setObjectName("assistant-bottom")
        bottom_layout = QVBoxLayout(bottom)
        # 输入区与正文共用同一条内容轴（`_apply_axis()` 会重设左右）。
        bottom_layout.setContentsMargins(
            theme.CONTENT_AXIS, 4, theme.CONTENT_AXIS, 16)
        bottom_layout.setSpacing(6)
        self._bottom_layout = bottom_layout
        conversation_page_layout.addWidget(bottom)

        # 待办、子任务与后台服务是运行事实，不是对话内容；统一收进输入栏上方的活动坞。
        from .activity_dock import ActivityDock

        self.activity_dock = ActivityDock(bottom)
        bottom_layout.addWidget(self.activity_dock)

        # 一轮的状态行（正在处理… / 完成 / 失败：原因原文）：贴着输入区上方。
        # 失败原因可能很长，所以它占整行宽度、可换行——不做省略号。
        # A2：**空闲不再常驻「就绪」**——没有事实可说的时候整行（连同小圆点）收起，
        # 只在这一行真要说什么的时候才占位（`_set_state` 与拖放提示负责显隐）。
        state_row = QHBoxLayout()
        state_row.setContentsMargins(0, 0, 0, 0)
        state_row.setSpacing(8)
        self.state_label = QLabel("", bottom)
        self.state_label.setObjectName("assistant-state")
        self.state_label.setWordWrap(True)
        self.state_label.setTextFormat(Qt.TextFormat.PlainText)
        self.state_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.state_label.hide()
        self.status_dot.hide()
        state_row.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        # B4（W66）+ 第二轮评审：状态文字**贴身还是铺满整行**由它自己的最大宽度决定
        # （`state_row.fit_state_text`，每次换字后调用）。
        # 分量 8:1 而不是 1:1：行尾那条弹性只为右对齐两格读数存在（它们宽度固定、都很短），
        # 状态文字才是这行的主体。1:1 时两边平分余量，420 宽的行里长句只拿到 176px、仍要
        # 折成四行；8:1 实测同一句拿到 313px、右侧只剩 39px 空。短句不受影响——它的上限
        # 是自身单行宽度（86px），谁都抢不走，重试仍旧紧跟文字。
        state_row.addWidget(self.state_label, 8)
        # D3.3（评审第二节 2/3）：重试从消息中间上移到这一行——底栏那句「上一轮失败 ·
        # 可重试」过去点不动。措辞与显隐规则在 `state_row`，这里只有一行钩子。
        self.state_action = attach_state_action(state_row, self, label=self.state_label)
        state_row.addStretch(1)
        # K7：压缩读数贴状态行右端；用量那一格在**输入框下方**（Task C），此处只创建。
        self.usage_label = QLabel("", bottom)
        self.usage_label.setObjectName("assistant-usage")
        self.usage_label.setTextFormat(Qt.TextFormat.PlainText)
        self.usage_label.setFont(theme.sans_font(theme.AUX_PX))
        # 右对齐 + 横向 `Ignored`：文案再长也不撑宽这一列（窄窗不挤输入框），明细在 tooltip。
        self.usage_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.usage_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.compaction_label = QLabel("", bottom)
        self.compaction_label.setObjectName("assistant-compaction")
        self.compaction_label.setTextFormat(Qt.TextFormat.PlainText)
        self.compaction_label.setFont(theme.sans_font(theme.AUX_PX))
        state_row.addWidget(self.compaction_label, 0, Qt.AlignmentFlag.AlignVCenter)
        bottom_layout.addLayout(state_row)

        # P6：任务账本（`todo_write`）的只读清单，与子任务/后台服务共用活动坞。
        self.todo_view = plan_view_mod.PlanTodoView(self.activity_dock)
        self.activity_dock.set_widget("todo", self.todo_view)
        # 打开面板本身就是一次"按磁盘重算"：重开会话时账本早就在了，不该等下一次刷新。
        self._refresh_todo_view()

        # 附件（2026-10 实机反馈第三条）：拖进来的文件 / 粘进来的图挂在状态行与输入区
        # 之间——空的时候整条不占位。托盘是**聊天窗同一份**实现
        # （`pet/chat/attachment_tray.py`），上限/校验/取材口径不会两处漂移。
        #
        # A2：提示条多一枚**显式关闭**。问题提示不会自己消失（自动消失的失败提示等于
        # 没说），所以必须给用户一个关掉它的手段——"移除附件 / 补齐文件 / 自己点掉"
        # 三条路都留在用户手里。
        self._build_problem_notice_row(bottom, bottom_layout)
        # D3.3 助手这一侧是文件卡（常显删除位）；B5 起聊天窗同一个值，两个入口必须一致。
        self.attachments = AttachmentTray(
            bottom, object_name="assistant-attachments", always_show_remove=True)
        bottom_layout.addWidget(self.attachments)
        # F2：图片能不能收由"这个模型能看图吗"当场决定（给的是可调用，不是快照）。
        self.attachments.image_gate = lambda: attach_stage_mod.image_pick_gate_for(self.config)
        #: B1b 上一次**成功落盘**的草稿签名 `(session_id, text, cursor_pos, 附件路径)`。
        #: 只在六个明确时机存草稿；签名没变就一次盘都不碰（打字过程零磁盘写）。
        self._draft_sig: tuple | None = None
        #: 上一次草稿**没存下来**的原因（空串 = 没有未解决的问题）。它跨会话成立，
        #: 所以换会话之后还要接着说（见 `_report_leftover_draft_problem`）。
        self._draft_problem = ""
        #: 本会话复用的 `DraftStore`（换会话才换对象，见 `_draft_store`）。
        self._draft_store_cache = None
        # W9-UX：回合进行中提交的消息进**队列**而不是打断这一轮（Kimi Code 的既有交互）。
        # 控件与状态机在 `pet/assistant/queue_strip.py`，这里只有"建一次 + 挂上去"。
        self._build_queue_strip(bottom, bottom_layout)
        # 决策面唯一宿主（审批 / Harness 提问 / 旧 ask / 写确认）：输入框正上方那一格。
        # 四个槽位固定顺序、各自管自己的显隐——摘掉审批不会把别的待答卡一起藏掉。
        from .decision_dock import DecisionDock, decision_budget

        self.decision_dock = DecisionDock(bottom)
        # 预算由**读数**给（不是快照）：坞每次排高前现读对话页与输入区，于是"窗口没变但
        # 内容变了"（挂卡/展开预览）也算得对；排过版前读到的 0 = 不封顶。
        self.decision_dock.set_budget_provider(lambda: decision_budget(
            self.conversation_page.height(), self.composer.height()))
        bottom_layout.insertWidget(bottom_layout.count(), self.decision_dock)
        # 审批的兼容容器 = 宿主第一格：`_approval_panel_container` / `_approval_panel_layout`
        # 这两个名字仍指向真实控件与真实布局，既有应答路径一个字都不用改。
        self._approval_panel_container = self.decision_dock.holder("approval")
        self._approval_panel_container.setObjectName('assistant-approval-panel-container')
        self._approval_panel_layout = self.decision_dock.layout_for("approval")
        bottom_layout.addWidget(self._build_composer(bottom))
        # 用量读数在输入框下方右侧：同一格、同一份数据；隐藏时布局跳过它 ⇒ 零高。
        bottom_layout.addWidget(self.usage_label, 0)

        # C2：命令候选面板**浮在输入框上方**，是对话页的子控件而不是布局项。为什么不全
        # 塞进 `bottom_layout`：插进去就等于每打一个 "/" 把消息区顶掉半屏（A2 好不容易
        # 才让输入区不跳），而且 "浮层" 本来就是候选该有的空间关系——它盖在正文上，
        # 关掉就消失，正文一格都没动。位置由 `_position_slash_palette` 按输入框几何算。
        self._slash_palette = slash_palette_mod.SlashPalette(self.conversation_page)
        self._slash_palette.activated.connect(self._on_palette_activated)
        self._slash_palette.hide()

        self.page_stack.addWidget(self.conversation_page)

        # 正文检索的结果区：挂在**侧栏会话列表下面**（面板建它，侧栏只给位置）。
        # 懒模块，第一次真正搜正文才 import；没有查询时它自己 `hide()`，一格都不占。
        self.fulltext_results = search_ui_mod.SessionSearchResults(self.sidebar)
        self.fulltext_results.activated.connect(self._on_search_hit_activated)
        self.sidebar.attach_search_results(self.fulltext_results)

        # 两张辅助页：设置 / 任务记录。**整页接管主区**（不是浮层、不压窄侧栏），
        # 页内只有一个「返回对话」出口。内容仍是既有的 `AssistantSettingsDrawer` /
        # `TaskLogDrawer` 实例（懒建、复用、不重建），免得"每次进页 28 个控件"变成常态
        # 开销。历史页没有了：会话列表就在左边那一列里，整页历史是同一份数据的第二屏。
        self._aux_chrome: dict[str, dict] = {}
        self.settings_page, self.settings_shell = self._build_aux_page(PAGE_SETTINGS)
        self.task_log_page, self.task_log_shell = self._build_aux_page(PAGE_TASK_LOG)
        self.migration_page, self.migration_shell = self._build_aux_page(PAGE_MIGRATION)
        self.page_stack.addWidget(self.settings_page)
        self.page_stack.addWidget(self.task_log_page)
        self.page_stack.addWidget(self.migration_page)
        #: 设置 / 任务记录页的内容控件（首次进页才建）
        self.settings_drawer = None
        self.task_log_drawer = None
        self._page_built = dict.fromkeys(
            (PAGE_SETTINGS, PAGE_TASK_LOG, PAGE_MIGRATION), False)

        # 窗口控件（最小化 / 关闭）与 resize 提示是**外壳层**的浮层：整页接管主区之后
        # 它们仍然贴在右上角 / 右下角，任何一页都盖不住。
        self._build_window_controls()
        self.resize_grip = ResizeGrip(self.shell)
        self.resize_grip.raise_()
        self._sync_sidebar_width()
        self._sync_empty_state()
        self._sync_header_actions()
        self._apply_axis()
        self._layout_floating()
        # 主区自己的尺寸变化也要重算内容轴（面板的 resizeEvent 早于子布局算完）。
        self.main_frame.installEventFilter(self)

    # ------------------------------------------------------------ 辅助页
    def _build_aux_page(self, key: str) -> tuple[QWidget, QWidget]:
        """辅助页骨架：页头（标题 + 忙时那一行 + 停止 + 返回对话）+ 可滚正文 + 页脚。

        页头**不含**第二个关闭控件：窗口 −/× 始终只在外壳顶栏；这里唯一的出口是
        「返回对话」（同一个栈切回对话页）。

        **页头只有这一份实现，三张辅助页逐像素同一套**（2026-11-26）：设置页曾经在这里
        被特殊化成"标题藏起来、页头压到 32px"，因为它的正文宿主（`settings_host`）把
        标题与「返回对话」搬进了自己那一行。结果是同一颗按钮在设置页与任务记录页横向差
        71px、纵向差 9px、字号 13 对 12，分隔线一个有、一个没有，设置页里「模型」还出现
        两次（左列选中项 + 页内标题）。现在正文宿主不碰页头，这里也不许按页分叉。
        """
        page = QWidget(self.page_stack)
        page.setObjectName(f"assistant-page-{key.replace('_', '-')}")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        head = QFrame(page)
        head.setObjectName("assistant-page-header")
        head.setFixedHeight(PAGE_HEAD_HEIGHT)
        row = QHBoxLayout(head)
        row.setContentsMargins(theme.CONTENT_AXIS, 0, theme.CONTENT_AXIS, 0)
        row.setSpacing(10)
        title = QLabel(PAGE_TITLES[key], head)
        title.setObjectName("assistant-page-title")
        # 2026-11-21 设置批：页标题 16/500（空态 H1 才是 20/22）——层级靠字号不靠字重。
        title.setFont(theme.sans_font(16, QFont.Weight.Medium))
        row.addWidget(title, 1)

        # 忙时那一行：只在真的有回合在跑时出现。停止与返回都在这一行里——
        # 辅助页接管主区之后，「停止」也不能因此够不着。
        busy = QWidget(head)
        busy.setObjectName("assistant-page-busy")
        busy_row = QHBoxLayout(busy)
        busy_row.setContentsMargins(0, 0, 0, 0)
        busy_row.setSpacing(8)
        busy_label = QLabel(PAGE_BUSY_TEXT, busy)
        busy_label.setObjectName("assistant-page-busy-text")
        busy_label.setFont(theme.sans_font(theme.AUX_PX))
        busy_label.setTextFormat(Qt.TextFormat.PlainText)
        stop = QPushButton(PAGE_STOP_TEXT, busy)
        stop.setObjectName("assistant-page-stop")
        stop.setCursor(Qt.CursorShape.PointingHandCursor)
        stop.setAutoDefault(False)
        stop.setDefault(False)
        stop.setAccessibleName("停止这一轮")
        stop.setToolTip("停止这一轮（与对话页的停止键同一条路径）")
        stop.clicked.connect(self.stop_message)
        busy_row.addWidget(busy_label, 0, Qt.AlignmentFlag.AlignVCenter)
        busy_row.addWidget(stop, 0, Qt.AlignmentFlag.AlignVCenter)
        busy.hide()
        row.addWidget(busy, 0, Qt.AlignmentFlag.AlignVCenter)

        back = QPushButton(PAGE_BACK_TEXT, head)
        back.setObjectName("assistant-page-back")
        back.setCursor(Qt.CursorShape.PointingHandCursor)
        back.setAutoDefault(False)
        back.setDefault(False)
        back.setAccessibleName(PAGE_BACK_TEXT)
        back.setToolTip("回到对话（Esc 也可以）")
        back.clicked.connect(lambda *_a: self.back_to_conversation())
        row.addWidget(back, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(head)

        scroll = QScrollArea(page)
        scroll.setObjectName("assistant-page-scroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("assistant-page-content")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(
            theme.CONTENT_AXIS, 12, theme.CONTENT_AXIS, 16)
        content_layout.setSpacing(0)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        shell = content
        self._aux_chrome[key] = {
            "page": page, "head": head, "row": row, "title": title,
            "busy": busy, "busy_label": busy_label, "stop": stop, "back": back,
            "scroll": scroll, "content": content, "layout": content_layout,
        }
        return page, shell

    def _ensure_page_built(self, key: str) -> None:
        """首次进页才把内容控件建出来（懒建；之后再进页复用同一份实例）。"""
        if self._page_built.get(key):
            return
        chrome = self._aux_chrome[key]
        content_layout = chrome["layout"]
        if key == PAGE_SETTINGS:
            from .settings import AssistantSettingsDrawer
            from .settings_host import SettingsHost

            self.settings_drawer = AssistantSettingsDrawer(
                self.config, chrome["content"])
            chrome["page"].layout().removeWidget(chrome["scroll"])
            self.settings_host = SettingsHost(
                self.config, drawer=self.settings_drawer, body=chrome["scroll"],
                parent=chrome["page"], rail=self.sidebar)
            chrome["page"].layout().insertWidget(1, self.settings_host)
            self.settings_drawer.settings_saved.connect(self._on_settings_saved)
            self.settings_drawer.exec_status_requested.connect(self.open_exec_status)
            self.settings_drawer.task_log_requested.connect(self.open_task_log)
            # D3.3：迁移入口从侧栏搬进设置页（高级一层），页与正文都不变
            self.settings_drawer.migration_requested.connect(self.open_migration)
            # W63：抽屉「高级」那一行不再开窗，只把同一页切到「模型与连接」那一类
            self.settings_drawer.ai_pages_requested.connect(
                lambda: self.settings_host.open_category("skills"))
            # 有未保存的改动时侧栏那颗「设置」要看得见（切走之后唯一可见的提示）
            self.settings_drawer.unsaved_changed.connect(self._on_settings_unsaved)
            self._sync_settings_flag()
        elif key == PAGE_MIGRATION:
            from .migrate_ui import MigrationSurface

            # 迁移的正文字面归 `migrate_ui`（骨架只留这一处钩子）：入口只有一个——
            # `harness_import.run`；页面自己不折叠、不建束、不写库。
            self.migration_surface = MigrationSurface(
                self.config, chrome["content"],
                lane=lambda: getattr(self, "_harness_lane", None),
                busy_probe=self.has_live_work)
            content_layout.addWidget(self.migration_surface)
        elif key == PAGE_TASK_LOG:
            from .task_log import TaskLogDrawer

            # D3 接线：活动任务区从**面板**拿数据与停止入口——那一页不认识注册表，
            # 也就不可能顺手显示别人的任务；停止仍走 `stop_message` 这一条唯一入口。
            self.task_log_drawer = TaskLogDrawer(
                self.config, chrome["content"],
                jobs_provider=self.active_jobs, stop_job=self._stop_job_by_id,
                unconfirmed_provider=self.unconfirmed_jobs,
                resolve_job=self._resolve_unconfirmed_job)
            content_layout.addWidget(self.task_log_drawer)
        self._page_built[key] = True

    def _build_header(self) -> QFrame:
        """细头：用户给这条会话起的名字 + 工作区那一格（+ 能力事实 / 态标 / 徽标）。

        2026-11-01 结构回接之后品牌与三个入口都搬走了：品牌在侧栏顶，新对话/设置/任务
        记录在侧栏里，历史页没有（会话列表常驻）。2026-11-11 D3.3 起细头**不再复述用户
        首句**（见 `header_title`）：它只写"我给这条会话起的名字"，没起过就空着。标题允许
        省略一行，但**不许挤掉关闭按钮**（位置由顶栏右端的固定留白保证，见 `_header_row`）。
        """
        header = QFrame(self)
        header.setObjectName("assistant-header")
        header.setFixedHeight(HEADER_HEIGHT)
        row = QHBoxLayout(header)
        # 右侧留出浮层窗口按钮的位置（28 + 28 + 间距 + 边距）；左边贴内容轴。
        self._header_controls_gutter = 108
        row.setContentsMargins(
            theme.CONTENT_AXIS, 0, self._header_controls_gutter, 0)
        row.setSpacing(10)
        self._header_row = row

        self.title_label = QLabel("", header)
        self.title_label.setObjectName("assistant-title")
        # 标题的**首选宽度不参与排版**：太长时由 `_elide_header_title()` 省略，
        # 而不是把右边的入口和窗口按钮往外推。
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_label.setMinimumWidth(0)
        self.title_label.installEventFilter(self)
        row.addWidget(self.title_label, 1)
        #: 省略前的完整标题（tooltip 给全文）；空串 = 空会话没有名字可写
        self._header_title_text = ""

        # 工作区（10-26 骨架里细头右端那一格"工作区 桌面"）：一行小字按钮，点开是
        # **可复制**的路径 + 一句按需出现的事实。它不重复能力事实行（那行只说工具状态），
        # 也不占侧栏——目录信息属于"我现在在哪儿"，与"这是哪个会话"同一行。
        self.workspace_button = QPushButton("", header)
        self.workspace_button.setObjectName("assistant-workspace")
        self.workspace_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.workspace_button.setAutoDefault(False)
        self.workspace_button.setDefault(False)
        # 顶栏三枚状态徽标是 28px 药丸：高度必须由这里钉，否则按钮自然长成 23，圆角被裁。
        self.workspace_button.setFixedHeight(theme.BADGE_HEIGHT)
        self.workspace_button.setAccessibleName("工作区（点击查看可复制的路径）")
        # 构造期先收起：`refresh_status()` 是首帧之后才跑的（启动第二刀，见 `__init__`），
        # 在那之前这里没有路径可写；一个只有下拉箭头、没有字的按钮读起来像坏掉了。
        self.workspace_button.hide()
        row.addWidget(self.workspace_button, 0, Qt.AlignmentFlag.AlignVCenter)

        from . import model_switcher as model_switcher_mod

        self.status_label = QPushButton("", header)
        self.status_label.setObjectName("assistant-status")
        self.status_label.setFixedWidth(200)
        self.status_label.setFixedHeight(theme.BADGE_HEIGHT)
        self.status_label.setFlat(True)
        self.status_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.status_label.setAccessibleName("当前模型（点击切换）")
        self.model_menu = model_switcher_mod.build(self, header)
        self.status_label.setMenu(self.model_menu)
        row.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        # P1-2 计划模式态标：**一行字 + 一个可点切换**（`off` 时整个控件收起）。
        # 它排在能力事实之后、免确认徽标之前：状态先于档位，而且它是用户自己开的东西。
        self.plan_badge_button = plan_card_mod.PlanStateBadge(header)
        self.plan_badge_button.activated.connect(self._on_plan_badge_clicked)
        row.addWidget(self.plan_badge_button, 0, Qt.AlignmentFlag.AlignVCenter)
        # 权限的唯一常驻入口：三档都从这里切换，输入区不再重复一枚模式 chip。
        self.exec_trust_badge = _TrustBadge(header)
        self.exec_trust_badge.clicked.connect(self.toggle_mode_menu)
        row.addWidget(self.exec_trust_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.workspace_menu = self._build_workspace_menu(header)
        self.workspace_button.setMenu(self.workspace_menu)

        self.header = header
        return header

    def _build_workspace_menu(self, parent) -> QMenu:
        """工作区选择器由独立模块承载；面板只保留既有控件别名。"""
        from . import workspace_menu as workspace_menu_mod

        return workspace_menu_mod.build(self, parent)

    def _build_window_controls(self) -> None:
        """右上角的窗口控件浮层（最小化 / 关闭）：装在外壳里，永远压在最上面。"""
        controls = QWidget(self.shell)
        controls.setObjectName("assistant-window-controls")
        layout = QHBoxLayout(controls)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.minimize_button = QPushButton(controls)
        self.minimize_button.setObjectName("assistant-window-minimize")
        self.minimize_button.setFixedSize(28, 28)
        self.minimize_button.setIcon(
            tinted_icon(self.minimize_button, "minimize", theme.INK_MUTED, 14))
        self.minimize_button.setToolTip("最小化")
        self.minimize_button.setAccessibleName("最小化")
        self.close_button = QPushButton(controls)
        self.close_button.setObjectName("assistant-window-close")
        self.close_button.setFixedSize(28, 28)
        self.close_button.setIcon(
            tinted_icon(self.close_button, "exit", theme.INK_MUTED, 14))
        self.close_button.setToolTip("关闭并释放窗口")
        self.close_button.setAccessibleName("关闭")
        for button in (self.minimize_button, self.close_button):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAutoDefault(False)
            button.setFlat(True)
            layout.addWidget(button)
        controls.adjustSize()
        self.window_controls = controls
        controls.raise_()

    def _build_composer(self, parent) -> QFrame:
        """工作台命令行：56px 外壳 + 左侧「指令」小字 + 36px 深色圆形发送键。

        输入框用**聊天窗同一个** `AttachmentTextEdit`（`pet/chat/attachment_tray.py`）：
        拖本地文件、Ctrl+V 粘图/粘文件的两条入口与 AI 对话逐字一致，不是另写一套。
        """
        composer = QFrame(parent)
        composer.setObjectName("assistant-composer")
        composer.setFixedHeight(theme.COMPOSER_HEIGHT)
        layout = QHBoxLayout(composer)
        # v3：输入区是内容轴的一部分；两个 32×32 控件同底距 12、底部锚定，
        # 中心线 = H − 28，与行数/DPI 无关（不再是"旗标对了但盒子 30 vs 36"）。
        # 2026-11-21：输入卡是 24px 大圆角表面（`theme.RADIUS_COMPOSER`），左右内距
        # 跟活动卡一样取 16，两张纸的边缘才对得上一条线。
        layout.setContentsMargins(16, 10, 16, 12)
        layout.setSpacing(8)
        self.attach_button = QPushButton(composer)
        self.attach_button.setObjectName("assistant-attach")
        self.attach_button.setFixedSize(32, 32)
        self.attach_button.setIcon(tinted_icon(
            self.attach_button, "attach", theme.INK_MUTED, 16))
        self.attach_button.setIconSize(QSize(16, 16))
        self.attach_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.attach_button.setToolTip("添加文件")
        self.attach_button.setAccessibleName("添加文件")
        self.attach_button.setAutoDefault(False)
        self.attach_button.setFlat(True)
        layout.addWidget(self.attach_button, 0, Qt.AlignmentFlag.AlignBottom)
        self.input = AttachmentTextEdit(composer)
        self.input.setObjectName("assistant-input")
        self.input.setPlaceholderText(cards_mod.COMPOSER_IDLE_HINT)
        self.input.setToolTip("Enter 发送，Shift+Enter 换行")
        self.input.setFrameShape(QFrame.Shape.NoFrame)
        self.input.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.send_button = QPushButton(composer)
        self.send_button.setObjectName("assistant-send")
        self.send_button.setFixedSize(32, 32)
        self.send_button.setIcon(
            tinted_icon(self.send_button, "send", theme.SURFACE, 16,
                        disabled_color=theme.INK_MUTED))
        self.send_button.setIconSize(QSize(16, 16))
        self.send_button.setCursor(Qt.CursorShape.PointingHandCursor)
        # 首帧那句与忙时那句同一个出处（`cards.composer_send_tooltip` 的常量）：写死一份
        # 字面量就是第二个真相，档位一翻两处就会各说一套。
        self.send_button.setToolTip(cards_mod.COMPOSER_SEND_TIP)
        self.send_button.setAccessibleName("发送")
        self.send_button.setAutoDefault(False)
        self.send_button.setDefault(False)
        # 运行态：发送键原位换成红色描边的圆形停止键（复审 P1：不再是一个弱权重小按钮）
        self.stop_button = QPushButton(composer)
        self.stop_button.setObjectName("assistant-stop")
        self.stop_button.setFixedSize(32, 32)
        self.stop_button.setIcon(
            tinted_icon(self.stop_button, "stop", theme.FAIL, 16))
        self.stop_button.setIconSize(QSize(16, 16))
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.setToolTip("停止这一轮")
        self.stop_button.setAccessibleName("停止")
        self.stop_button.setAutoDefault(False)
        self.stop_button.hide()
        layout.addWidget(self.input, 1)
        # 权限菜单仍复用同一实现，但唯一可见入口是顶栏权限钮。
        self._build_mode_chip(composer).hide()
        layout.addWidget(self.stop_button, 0, Qt.AlignmentFlag.AlignBottom)
        layout.addWidget(self.send_button, 0, Qt.AlignmentFlag.AlignBottom)
        self.composer = composer
        # hover 一态由面板接管（`:hover` 在子控件盖住的区域里不传递，见
        # `_set_composer_hovered` 的说明）。
        composer.installEventFilter(self)
        return composer

    def _style(self) -> None:
        self.setStyleSheet(load_stylesheet(self.config))
        theme.attach_hot_reload(self)   # 用户覆盖层：改 theme.json 即重套（幂等）
        # 拖动区：细头（侧栏自己也接住了空白处按住 = 拖窗，见 `sidebar.AssistantSidebar`）。
        self._install_move_zone(self.header)

    def _shell_shadow(self) -> QPixmap | None:
        """当前可用的阴影图；尺寸/缩放比刚变过时返回拉伸后的旧图（见 `_ensure_shadow`）。"""
        cached = self._shadow_cache
        return None if cached is None else cached[2]

    def _refresh_shadow(self) -> QPixmap:
        size = self.shell.size()
        ratio = max(1.0, float(self.devicePixelRatioF()))
        pixmap = _shell_shadow_pixmap(size, ratio)
        self._shadow_cache = (QSize(size), ratio, pixmap)
        return pixmap

    def _settle_shadow(self) -> None:
        """尺寸停手后重算一张精确的阴影图（拖拽过程中先用旧图拉伸顶着）。"""
        self._shadow_cache = None
        self.update()

    def _ensure_shadow(self) -> None:
        size = self.shell.size()
        ratio = max(1.0, float(self.devicePixelRatioF()))
        cached = self._shadow_cache
        if cached is None:
            self._refresh_shadow()
            return
        if cached[0] != size or cached[1] != ratio:
            # 一次重算实测 8.6 ms（dpr 1）/ 39 ms（dpr 2），不能挂在每一个 resize 事件上：
            # 拖拽时先用旧图拉伸，停手 120 ms 后再出一张精确的。
            self._shadow_settle.start()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        """窗口是透明的：这里只贴一层卡片阴影，卡片本身由 `assistant-shell` 画。"""
        super().paintEvent(event)
        shell = getattr(self, "shell", None)
        if shell is None:
            return
        from PySide6.QtGui import QPainter

        self._ensure_shadow()
        pixmap = self._shell_shadow()
        if pixmap is None:
            return
        pad = theme.SHELL_MARGIN
        area = shell.geometry()
        painter = QPainter(self)
        painter.drawPixmap(
            QRect(area.left() - pad, area.top() - pad,
                  area.width() + pad * 2, area.height() + pad * 2),
            pixmap)
        painter.end()

    # ------------------------------------------------------------ 无边框窗
    def _install_move_zone(self, widget: QWidget) -> None:
        """把一块区域变成拖动区（主区细头；侧栏在 `sidebar` 里接同一条路）。"""
        if widget is None or widget in self._move_zones:
            return
        widget.installEventFilter(self)
        self._move_zones.append(widget)

    def move_zones(self) -> list[QWidget]:
        """现在是拖动区的控件（窗口拖动用例读它）。"""
        return list(self._move_zones)

    def _start_window_move(self) -> bool:
        """交给窗口系统拖动（`startSystemMove` 是原生移动循环，带系统吸附）。"""
        handle = self.windowHandle()
        if handle is None:
            return False
        try:
            return bool(handle.startSystemMove())
        except Exception:  # noqa: BLE001 - 拖动失败不许影响其它交互
            log.debug("窗口系统移动不可用", exc_info=True)
            return False

    def _connect(self) -> None:
        self.send_button.clicked.connect(self.send_message)
        # W9-UX §4：`Ctrl+Enter` = **与 Enter 相反**的那一档（出厂 = 显式插话，Enter 排队）；
        # 快捷键与队列同住一处。
        self.install_flip_send_shortcut(self)
        self.stop_button.clicked.connect(self.stop_message)
        self.attach_button.clicked.connect(self.choose_attachments)
        # 侧栏三个入口：新对话 / 设置 / 任务记录。侧栏自己不认识"页"，只发动作。
        self.sidebar.new_session_requested.connect(self.new_session)
        self.sidebar.settings_requested.connect(lambda *_a: self.open_settings())
        self.sidebar.task_log_requested.connect(lambda *_a: self.open_task_log())
        self.session_list.currentRowChanged.connect(self._on_session_row_changed)
        # 会话列表的悬停/点按/双击自己接：行内按钮的命中框由 `rail_row_actions`
        # 算，和委托画出来的那一份是同一处几何。
        self.session_list.viewport().installEventFilter(self)
        self.session_search.textChanged.connect(self._on_session_query_changed)
        self._spin_timer.timeout.connect(self._advance_spin)
        self.minimize_button.clicked.connect(self.showMinimized)
        self.close_button.clicked.connect(self.close)
        self.compaction_applied.connect(self._on_compaction_applied)
        self.input.installEventFilter(self)
        self.input.viewport().installEventFilter(self)
        # C2：候选面板贴在输入框上方，而输入框**会移动**（空态把输入区抬到光学中心、
        # 消息区高度变化、窗口缩放）；它一挪面板就得跟着重贴，否则面板会盖住输入框——
        # 这个缺陷是截图自审抓到的（860/940 档空态下候选面板正好压在输入区上面）。
        self.composer.installEventFilter(self)
        self.input.textChanged.connect(self._sync_send_enabled)
        self.input.textChanged.connect(self._sync_composer_height)
        # C2：候选面板只在"输入以斜杠开头"时才干活（C1 实测一次过滤 12–20 µs，
        # 每个普通字符都付就是白烧）；判断在 `_sync_slash_palette` 的第一行。
        self.input.textChanged.connect(self._sync_slash_palette)
        # 附件：输入框的拖放/粘贴入口 → 托盘；被拒的原因与"能不能发"都回到本窗。
        self.attachments.bind_input(self.input)
        self.input.drop_active.connect(self._set_drop_active)
        # A2：托盘说"这个文件我收不了"是**附件错误**，不是一句可以 5 秒后消失的客套话。
        self.attachments.notice.connect(self._on_attachment_rejected)
        self.attachments.changed.connect(self._sync_send_enabled)
        # 用户移除/补齐附件 = 上一条"附件有问题"不再成立
        self.attachments.changed.connect(self._on_attachments_changed)
        self.notice_close.clicked.connect(self._dismiss_attachment_notice)
        # 输入焦点用属性驱动（QSS 的容器 :focus-within 在 Qt 上不可靠）
        self.composer.setProperty("focused", False)
        # 消息区的可用宽度会随窗口与抽屉变化：视口一变就把气泡的宽度上限重算一遍。
        self.conversation.viewport().installEventFilter(self)
        bar = self.conversation.verticalScrollBar()
        bar.rangeChanged.connect(self._on_scroll_range_changed)
        bar.valueChanged.connect(self._on_scroll_value_changed)
        self._sync_send_enabled()
        self._sync_composer_height()
        # 启动第二刀：service 的六个信号与执行快照总线都不在 `_connect` 里接——真
        # `ChatService` 是首帧之后才建的，接线跟着 `_attach_service` 走（替身注入时
        # 那一刻就发生）。两条接线都只在**有回合在跑**时才有意义，而回合跑起来必然
        # 已经过了 `_attach_service`，所以时序上没有任何空窗。

    def _attach_exec_cards(self) -> None:
        """把执行卡片与「等授权」状态接到进程级快照总线（启动第二刀：首帧之后才接）。

        为什么可以晚接：`ExecCardPresenter` 只消费**本会话**在途回合的执行快照，而
        在途回合必须先有引擎（`_attach_service`）；这里与 `_attach_service` 同一个
        时机，所以晚接不会漏掉任何一张卡片。收益是 `pet.chat.exec_card` →
        `pet.agent_exec_tool` → `pet.chat.agent_tools`（连带 docx / exec / urllib）
        一整串不再落在打开助手的同步路径上（实测约 190 ms）。
        """
        if getattr(self, "exec_cards", None) is not None:
            return
        # 启动第二刀：`pet.chat.activity_view` 只在这里用到，函数级 import。
        from ..chat.activity_view import ExecCardPresenter

        # 执行卡片：归属过滤 + 100ms 节流都在既有 Presenter 里，本窗只给它两个读数
        self.exec_cards = ExecCardPresenter(
            session_id_provider=self._current_session_id,
            bubble_provider=self._active_bubble,
            parent=self,
        )
        self.exec_cards.attach()
        # A3：同一条执行快照总线上的第二个消费者——只读 `status`，用来回答
        # "有没有一步正在等用户授权"。Presenter 负责把卡片画出来，这里不重复渲染
        # （那次 `_render` 有 100ms 节流与归属过滤，本处只做一次字符串比较）。
        try:
            from ..chat.exec_card import card_bus

            card_bus().signal.connect(
                self._on_exec_card_state, Qt.ConnectionType.QueuedConnection)
        except Exception:  # noqa: BLE001 - 只是展示层：接线失败不影响对话与执行
            log.debug("执行快照总线接线失败（等授权步骤的可见性退回默认）", exc_info=True)

    def _set_composer_hovered(self, hovered: bool) -> None:
        """输入卡 hover 一态：只换线的颜色（`[hovered="true"]` 见 QSS）。

        为什么不用 `QFrame:hover` 伪状态：Qt 的 `:hover` 在子控件（输入框、按钮）
        盖住的区域里不传递——鼠标停在输入框上时外壳收不到 hover，线永远不亮。
        所以由面板装事件过滤器，在外壳自己的 Enter/Leave 上写属性。
        """
        composer = getattr(self, "composer", None)
        if composer is None:
            return
        if bool(composer.property("hovered")) == bool(hovered):
            return
        composer.setProperty("hovered", bool(hovered))
        style = composer.style()
        if style is not None:
            style.unpolish(composer)
            style.polish(composer)
        composer.update()

    def _set_composer_focused(self, focused: bool) -> None:
        composer = getattr(self, "composer", None)
        if composer is None:
            return
        composer.setProperty("focused", bool(focused))
        style = composer.style()
        if style is not None:
            style.unpolish(composer)
            style.polish(composer)
        composer.update()

    def composer_focused(self) -> bool:
        composer = getattr(self, "composer", None)
        return bool(composer is not None and composer.property("focused"))

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        # 启动第二刀：第一次显示之后起后台预热（见 `_kick_heavy_warmup` 的说明）。
        self._kick_heavy_warmup()
        # K6B2：重开 = 撤销"隐藏待释放"。真正的保护在 lifecycle 的 guard 上，
        # 这里把标记清掉，保证之后还能按正常路径关窗。
        self._cancel_deferred_release()
        if not self._initial_focus_done:
            self._initial_focus_done = True
            # 重开时停在哪一页就在哪一页：辅助页上的首次焦点归「返回对话」，不是输入区。
            if self.current_page() == PAGE_CONVERSATION:
                QTimer.singleShot(
                    0, lambda: self.input.setFocus(Qt.FocusReason.OtherFocusReason))
            else:
                QTimer.singleShot(0, self._focus_page)
        # 打开助手窗也是"打开助手页"（藏在对话页上重开时走不到 `_show_page`）：后台服务
        # 那一栏要按此刻的真值上屏。仍然是事件驱动、不是定时器；连接在面板构造时就已按
        # `session.list` 建过（`refresh_sessions` → `lane.session_metas`），所以这里不多开一条。
        self._refresh_background_services()

    def eventFilter(self, obj, event):  # noqa: N802 (Qt 命名)
        # 输入卡的**悬停**一态（上游 Antigravity / Kimi 的"会呼吸的线"同一形态）：
        # 常态发丝线、hover 加深、聚焦主色。几何一个像素都不动，只有线的颜色。
        if obj is getattr(self, "composer", None) and event.type() in (
                QEvent.Type.Enter, QEvent.Type.Leave):
            self._set_composer_hovered(event.type() == QEvent.Type.Enter)
        if obj is self.input and event.type() == QEvent.Type.FocusIn:
            self._set_composer_focused(True)
        elif obj is self.input and event.type() == QEvent.Type.FocusOut:
            self._set_composer_focused(False)
        if obj is self.input and event.type() == QEvent.Type.InputMethod:
            # A2：输入法组合态。preedit 非空 = 用户正在选词/组词，此刻的 Enter 属于
            # 输入法（选词上屏），不属于"发送"。这条是 Windows QPA 把 WM_IME_* 翻成
            # `QInputMethodEvent` 之后唯一的可见信号，不靠猜 keyEvent 的修饰键。
            self._ime_composing = bool(str(event.preeditString() or ""))
        if obj is self.input and event.type() == QEvent.Type.KeyPress:
            # C2：候选面板开口期间，Up/Down/Enter/Esc/Tab 归面板。**组合态一律不抢**：
            # 那几秒里这些键全是输入法的（翻候选词、上屏），抢一次就把用户半个词吃掉
            # （A2 修过发送键上的同一口坑，这里是它的第二层）。面板不吃普通字符。
            if self._palette_handle_key(event):
                return True
            if slash_trigger_mod.claims_slash_key(
                    event, composing=self._ime_composing, text=self.input_text()):
                # W75-G5 第 2 项：空输入区按 `/` 就是"我要挑命令"，框里落半角斜杠。
                # 中文标点模式下输入法会把它映射成 `、`，面板因此永远开不出来。
                self.set_input_text("/")
                self._set_composer_cursor(1)
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                    if self._ime_composing:
                        # 组合态：交回输入法处理（它会用这次 Enter 上屏候选）
                        return False
                    self.send_message()
                    return True
        elif obj is self.conversation.viewport() and event.type() == QEvent.Type.Resize:
            self._sync_bubble_widths()
        elif obj is self.conversation.viewport() and event.type() == QEvent.Type.Wheel:
            # A3：**像素增量**滚轮（触控板一类只给 `pixelDelta` 的事件）在
            # `QScrollArea` 里是空操作——它只认 `angleDelta`，于是这类设备上"往上滚"
            # 完全没有效果，而流式又把视口按在底部。这里按像素补一次滚动；
            # 走 `setValue` 之后 `valueChanged` 会把用户意图记下来（方向判据）。
            pixel = event.pixelDelta()
            if event.angleDelta().isNull() and not pixel.isNull():
                bar = self.conversation.verticalScrollBar()
                bar.setValue(bar.value() - pixel.y())
                event.accept()
                return True
        elif obj is self.input.viewport() and event.type() == QEvent.Type.Resize:
            self._sync_composer_height()
        elif obj is self.composer and event.type() in (QEvent.Type.Move, QEvent.Type.Resize):
            # C2：输入框挪了/变了尺寸 → 候选面板重新贴一次（它不在布局里，没人替它挪）。
            self._refit_slash_palette()
        elif obj is self.main_frame and event.type() == QEvent.Type.Resize:
            self._apply_axis()
        elif obj is self.title_label and event.type() == QEvent.Type.Resize:
            self._elide_header_title()
        elif obj is self.session_list.viewport():
            if self._handle_rail_event(event):
                return True
        elif obj in self._move_zones:
            if (event.type() == QEvent.Type.MouseButtonPress
                    and event.button() == Qt.MouseButton.LeftButton):
                if self._start_window_move():
                    return True
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------ 顶部摘要
    def status_text(self) -> str:
        """细头那一行**能力事实**的原文（工作区由细头那颗按钮单独说，这里不重复）。"""
        return self.status_label.text()

    def refresh_status(self) -> None:
        self.settings = self.config.chat_settings()
        # B2：三个根只算一次，状态行与 tooltip 共用同一份事实（顶栏重画不重复解析）。
        facts = self.workspace_facts_now()
        # 这一行该说什么（模型前缀 / 能力回顾 / 悬停依据 / 执行提示）由 `status_facts`
        # 决定：工作区**不重复**（它在细头那颗按钮的浮层里），这里只把取值挂上控件。
        line = status_facts_mod.status_line(
            self.config, settings=self.settings, facts=facts)
        self.status_label.setText(line.text)
        self.status_label.setToolTip(line.tooltip)
        self.header.layout().activate()
        self._sync_workspace_row(facts)
        self.refresh_mode_chip()
        # P1-2：计划模式的态标与计划卡跟着**同一次**刷新走（它读的是磁盘上那份计划
        # 产物，与本行其余事实同源）。`off` 时两处都一次控件操作都不做。
        self._refresh_plan_ui()
        # B3：空态建议按**真实能力**重算（工具/写/执行关掉时不再建议做不到的事）。
        # 只读 `chat_agent_*` 三个键：不联网、不探测 provider；建议没变就不重建控件。
        if hasattr(self, "empty_state"):
            self.empty_state.apply_capabilities(self.config)
            # A2：建议行数可能变了（能力关掉就少一条），欢迎块高度跟着变 → 重算上限。
            # 模型是刚保存的那一项时，输入区要当场跟上（不能等下一次按键才诈尸）。
            self._sync_send_enabled()
        # F2：模型换了/「能看图吗」改了，附件入口的判定当场跟上（不等发出去之后再解释）。
        attach_stage_mod.publish_image_pick_gate(self.config, getattr(self, "attach_button", None))
        # 首帧之后第一次真正把顶栏填满（`_on_heavy_ready` 靠这个标记只补一次）。
        self._status_refreshed = True

    # ------------------------------------------------------------ K7 计量与压缩读数
    def usage_text(self) -> str:
        """状态行右端的用量读数（``本轮 … · 累计 …``；没有读数时是空串）。"""
        return self.usage_label.text()

    def refresh_usage(self) -> None:
        """按**当前会话**重读用量（派发新回合 / 面板打开 / 换会话 / 回合结束都走这里）。

        P1：写盘失败时 ``unflushed`` 非空，这里会把它写进行文案（``未保存 N``）与
        tooltip——旧累计之外还有一笔没保存，绝不能静默。

        Harness 引擎下这一格说的是**整个对话的真实用量**（主脑 + 鱼群角色合计，Task C）：
        旧引擎那本侧车账在 Harness 会话里没有生产者，读它只会显示"看着有、其实是 0"。
        聚合与措辞都在 `conversation_usage`（本方法只留一行钩子）。
        """
        if conversation_usage_mod.engine_is_harness(self):
            conversation_usage_mod.apply_label(
                self.usage_label, *conversation_usage_mod.refresh(self))
            return
        try:
            turn, cumulative, unflushed = usage_mod.usage_for_panel(
                self.config, self._current_session_id(), self._usage)
        except Exception:  # noqa: BLE001 - 读数是旁路，读不到就不显示，不装 0
            log.warning("用量读数读取失败（已跳过）", exc_info=True)
            turn, cumulative, unflushed = None, None, None
        text = usage_mod.usage_line(turn, cumulative, unflushed)
        conversation_usage_mod.apply_label(
            self.usage_label, text, usage_mod.usage_detail(turn, cumulative, unflushed),
            unflushed=unflushed)

    def _settle_usage(self) -> None:
        """回合收口：先**有界重试**上次没写成的差额，再刷读数（P1）。

        重试是幂等的（`finish()` 成功才扣待提交差额），所以这里只做定界：同一个
        meter 最多试 `USAGE_FLUSH_RETRY_LIMIT` 次，失败就照实显示「未保存」，并把
        差额留在 meter 里交给下一回合（`_dispatch_turn` 里的 `adopt`）。
        """
        meter = self._usage
        if meter is not None and getattr(meter, "flush_failed", False):
            attempts = int(getattr(meter, "flush_attempts", 0) or 0)
            if attempts < USAGE_FLUSH_RETRY_LIMIT:
                try:
                    meter.finish()
                except Exception:  # noqa: BLE001 - 重试失败只记日志，界面照实说未保存
                    log.warning("用量差额重试失败（保留待下次收口）", exc_info=True)
        self.refresh_usage()

    def _adopt_unflushed_usage(self, previous, meter) -> None:
        """上一回合没写成的差额交给新回合：跨回合仍会恰好一次入账（P1）。"""
        if previous is None or meter is None or previous is meter:
            return
        try:
            delta = previous.take_pending()
            meter.adopt(delta)
        except Exception:  # noqa: BLE001 - 交接失败只记日志（界面仍会显示未保存）
            log.warning("用量差额交接失败（已跳过）", exc_info=True)

    def compaction_text(self) -> str:
        """状态行右端的压缩读数（没有发生过/不相关时是空串）。"""
        return self.compaction_label.text()

    def compaction_tooltip(self) -> str:
        return self.compaction_label.toolTip()

    def _set_compaction_text(self, text: str, *, tooltip: str = "", kind: str = "") -> None:
        self.compaction_label.setText(str(text or ""))
        self.compaction_label.setToolTip(str(tooltip or ""))
        self.compaction_label.setProperty("state", str(kind or ""))
        style = self.compaction_label.style()
        if style is not None:
            style.unpolish(self.compaction_label)
            style.polish(self.compaction_label)
        self.compaction_label.setVisible(bool(str(text or "").strip()))

    def refresh_compaction(self, session_id: str | None = None) -> None:
        """读**某个会话**的真实压缩状态（默认当前会话）并如实显示。

        P2-5 返工：状态是 `inflight` 时**重新启动轮询**（切会话/重建面板之后原来会
        永久停表，成功或失败就再也不更新了）；开始阶段就用状态里已知的省略量渲染，
        不再是一句没有数字的"正在压缩"。
        """
        self._compaction_timer.stop()
        self._compaction_session = str(session_id or self._current_session_id() or "")
        if not self._compaction_session:
            self._set_compaction_text("")
            return
        try:
            from ..chat.compaction import compaction_state

            state = compaction_state(self._compaction_session)
        except Exception:  # noqa: BLE001 - 状态读不到就不显示，不猜
            log.warning("压缩状态读取失败（已跳过）", exc_info=True)
            self._set_compaction_text("")
            return
        text, tooltip, kind = _compaction_display(state)
        self._set_compaction_text(text, tooltip=tooltip, kind=kind)
        compaction_retry.note_state(self, self._compaction_session, state)
        if state.state == "inflight":
            self._compaction_ticks = 0
            self._compaction_timer.start()

    def _note_compaction_started(self, session_id: str) -> None:
        """派发时 `schedule_compaction_for` 返回 True：这一次真的开始了。

        直接读真实状态渲染（里面有派发时就算好的省略量），再启动轮询；状态读不到
        时退回一句不带数字的"正在压缩"（不编数字）。
        """
        self._compaction_session = str(session_id or "")
        self._compaction_ticks = 0
        if not self._compaction_session:
            return
        self.refresh_compaction(self._compaction_session)
        if not self.compaction_label.text():
            self._set_compaction_text(
                "正在压缩较早的对话…",
                tooltip="后台正在把较早的对话收成一段摘要，不影响这一轮的回答。")
            self._compaction_timer.start()

    def _poll_compaction(self) -> None:
        """非阻塞轮询：状态离开 `inflight` 就收口（成功/失败的省略量与原因）。

        有界：后台摘要受 provider 超时约束（默认 60 秒），这里最多盯 ~120 秒；到点
        就停表（不常驻轮询）。**A6：停表时必须按真源再说一次**——旧版到点直接
        return，屏上还挂着「正在压缩较早的对话…」，而真源早已是 `failed`／`已暂停`，
        于是压缩这一类异常没有落点（一句话过期的在途文案把它顶掉了）。
        """
        sid = self._compaction_session
        if not sid:
            self._compaction_timer.stop()
            return
        self._compaction_ticks += 1
        if self._compaction_ticks > _COMPACTION_POLL_TICKS:
            self._compaction_timer.stop()
            self._render_compaction_after_giving_up(sid)
            return
        try:
            from ..chat.compaction import compaction_state

            state = compaction_state(sid)
        except Exception:  # noqa: BLE001 - 轮询失败按"还没结果"继续，最多一个回合格
            return
        if state.state == "inflight":
            return
        self._compaction_timer.stop()
        text, tooltip, kind = _compaction_display(state)
        self._set_compaction_text(text, tooltip=tooltip, kind=kind)
        compaction_retry.note_state(self, self._compaction_session, state)

    def _render_compaction_after_giving_up(self, session_id: str) -> None:
        """轮询到点停表：按真源把读数再画一次（不重启轮询，避免又盯一整轮）。

        真源仍是 `inflight` 时什么都不改——"正在压缩"在那时仍然是事实；只有它已经离开
        `inflight`（失败 / 已暂停 / 成功）才覆盖，免得一句过期的在途文案盖住真正的结果。
        """
        try:
            from ..chat.compaction import compaction_state

            state = compaction_state(session_id)
        except Exception:  # noqa: BLE001 - 读不到就维持现状（不猜）
            return
        if str(getattr(state, "state", "") or "") == "inflight":
            return
        text, tooltip, kind = _compaction_display(state)
        self._set_compaction_text(text, tooltip=tooltip, kind=kind)
        compaction_retry.note_state(self, self._compaction_session, state)

    def chip_visible(self) -> bool:
        """细头还有没有「命令需确认」chip：视觉第二版把它去掉了，恒为 ``False``。

        保留这个方法给"顶部不该出现警句"的回归用例读——它现在是一条**永假**断言，
        写进测试里比删掉更能防回潮。
        """
        return False

    # ------------------------------------------------------------ 计划模式（P1-2）
    # 内核在 `pet/assistant/plan_mode.py`（四态 + 计划产物 + 只读闸，本批一行没改它的
    # 状态机），两个界面件在 `pet/assistant/plan_card.py`（态标 + 计划卡）。这一节
    # 只做**接线**，而且只接四件事：
    # ① 入口：`/plan` 命令与细头上那枚态标（同一个 `toggle_plan_mode()`）；
    # ② 可见：态标三态 + 消息流里的计划卡（每次按**磁盘上的快照**重算，不留影子副本）；
    # ③ 三个动作：开始执行 / 改一改 / 放弃，全部落到 `plan_mode.approve/revise/void`；
    # ④ 只读期的反馈：被拦下的那一步在对话流里说一句人话（`plan_mode.readable_step`）。
    # **没有**偏好在、没有设置项、没有新线程/定时器/网络：状态只存在那一个 JSON 里。
    def plan_badge(self):
        """细头上那枚计划模式态标（测试与探针读它；没有就是 None）。"""
        return getattr(self, "plan_badge_button", None)

    def plan_badge_text(self) -> str:
        """态标此刻屏上的那行字；收起着时是空串。"""
        badge = self.plan_badge()
        if badge is None or badge.isHidden():
            return ""
        return badge.text()

    def plan_card(self):
        """消息流里的计划卡（等批准 / 执行中才有；没有就是 None）。"""
        return self._plan_card

    def plan_state(self) -> str:
        """当前会话此刻的计划模式状态（`off` = 没开）。

        读的是 `plan_mode.state_of`（**轻量**那一条：只取 state/status，不洗正文），
        与工具闸门用的是同一份磁盘事实。
        """
        session_id = self._current_session_id()
        if not session_id:
            return plan_mode_mod.STATE_OFF
        try:
            return plan_mode_mod.state_of(self.config, session_id)
        except Exception:  # noqa: BLE001 - 读不到就当没开（界面不许因为读盘失败而炸）
            log.warning("计划模式状态读取失败（按关闭处理）", exc_info=True)
            return plan_mode_mod.STATE_OFF

    def _plan_snapshot(self):
        """当前会话的计划快照；读不到 / 没有会话时返回 None（= 没有计划模式）。"""
        session_id = self._current_session_id()
        if not session_id:
            return None
        try:
            return plan_mode_mod.snapshot(self.config, session_id)
        except Exception:  # noqa: BLE001 - 快照是旁路，畸形/IO 都不得阻断界面
            log.warning("计划模式快照读取失败（界面按没有计划模式显示）", exc_info=True)
            return None

    def toggle_plan_mode(self) -> str:
        """`/plan` 与态标共用的**唯一**入口：开着就退出，关着就进入。

        **只有用户能开**（模型侧没有 `enter` 工具，这是刻意的）：计划模式是一个承诺
        ——"先给方案，你点头我再动手"，不接受模型自己替用户下这个决定。

        忙时（这一轮还在跑）拒绝切换：这一轮的闸门在派发时就已经建好了，此刻改状态只会
        让"界面说的"和"这一轮真正在用的"变成两件事。
        """
        session_id = self._current_session_id()
        if not session_id:
            return "还没有会话，先发一句话再来（计划模式按会话记）"
        if self._busy:
            return "这一轮还在跑，等它结束再切计划模式"
        state = self.plan_state()
        try:
            if state == plan_mode_mod.STATE_OFF:
                plan_mode_mod.enter(self.config, session_id)
                said = (
                    "进入计划模式：助手先只调研（读文件、列目录、搜索），写好计划交上来"
                    "等你批准；批准之前不会写文件、不会执行命令。")
            else:
                plan_mode_mod.leave(self.config, session_id)
                said = "退出计划模式：工具回到你自己的开关（这一轮的计划不再管着动手）。"
        except plan_mode_mod.PlanModeError as exc:
            self._refresh_plan_ui()
            self._set_state(str(exc), kind=STATE_FAILED)
            return str(exc)
        self._refresh_plan_ui()
        return said

    def _on_plan_badge_clicked(self) -> None:
        """态标被点：与 `/plan` 走**同一条**路径（不复制第二份判断）。"""
        self._set_state(self.toggle_plan_mode())

    def approve_plan(self) -> str:
        """计划卡上的「开始执行」：批准 **并且真的开一个执行回合**（4.5.0 P0-3）。

        原文是「走 `plan_mode.approve` + 上行说一句『现在按计划执行』」——闸门确实开了，
        但**没有任何回合被派发**：模型从来没有收到"开始执行"这件事，用户看到的是
        "按计划执行"而盘上什么都没发生（P0-3）。现在批准之后立刻派发一个后续回合，
        它的用户消息就是一条看得见的指令（`APPROVED_PLAN_INSTRUCTION`）。

        **批准本身从不被推迟**（计划卡可能出现在这一轮还在跑的时候：模型刚 `submit_plan`
        完就继续说话）。忙时不能去抢正在跑的那一轮（那会把它的正文扔掉），所以回合的
        派发被排到"这一轮收口之后"（一个槽位的待办，见 `_start_pending_plan`）。

        幂等靠三层：状态机（`executing` 再批准是非法转换，`approve` 直接抛）、
        `(会话, 计划版本)` 记忆（同一份计划只开一次回合）、以及那个只有一个槽位的待办。
        批准失败 / 计划被改回规划态 / 已作废都不会派发任何东西。
        """
        session_id = self._current_session_id()
        try:
            snapshot = plan_mode_mod.approve(self.config, session_id)
        except plan_mode_mod.PlanModeError as exc:
            self._refresh_plan_ui()
            self._set_state(str(exc), kind=STATE_FAILED)
            return str(exc)
        self._refresh_plan_ui()
        started, reason = self._start_approved_plan(snapshot)
        if started:
            return "计划已批准：现在按计划执行，写文件 / 执行命令都会真的落地。"
        if reason == PENDING_PLAN_START:
            said = "计划已批准：这一轮还在跑，等它收口就自动按计划开始执行。"
            self._set_state(
                said, kind="busy",
                tooltip="批准已经落盘（工具闸门已放行）。这一轮收口之后会立刻派发执行回合，"
                        "不用再点一次。")
            return said
        said = (f"计划已批准，但这一轮没有启动：{reason}。"
                "计划仍在「执行中」——直接发一句「继续」就会按计划开始。")
        self._set_state(
            said, kind=STATE_FAILED,
            tooltip="批准已经落盘（工具闸门已放行），只是新回合没派出去；"
                    "再发一句话就会按这份已批准的计划执行。")
        return said

    def _start_approved_plan(self, snapshot) -> tuple[bool, str]:
        """批准之后**真的开一个后续回合**去执行。→ (开出去了没有, 没开的原因)

        新回合的输入是一条**用户看得见的指令**（`APPROVED_PLAN_INSTRUCTION`，落成一条
        用户消息），**不伪造助手回答**：助手气泡照旧挂在流式态，正文由真正的模型回复
        填。计划的正文不必塞进这句话——`plan_mode` 的 `executing` 注入段已经把它带进
        system 提示了（同一条事实只有一个出处）。

        三条闸门按顺序：

        1. 这份计划**真的已被批准**（`can_execute_plan` = `executing` + `approved`）：
           批准被拒、被改回规划态、已作废时一个回合都不许派发；
        2. **同一份计划只开一次**（`(会话 id, 计划版本)` 记忆）；状态机本身是第二道闸
           （`executing` 再点「开始执行」是非法转换）；
        3. 这一轮不忙。忙时**不抢**（返回 `PENDING_PLAN_START`），把这件事记进只有一个
           槽位的待办，由 `_set_busy(False)` 在收口后兑现——见 `_start_pending_plan`。
        """
        if snapshot is None or not plan_mode_mod.can_execute_plan(snapshot):
            return False, "这份计划没有被批准"
        key = (str(self._current_session_id() or ""),
               int(getattr(snapshot, "revision", 0) or 0))
        if key == self._approved_plan_turn:
            return False, "这一份计划已经在执行了"
        if self._busy:
            self._pending_plan_start = key
            return False, PENDING_PLAN_START
        # 与 `_send_text` 同一条接线：`ask_user` 的呈现器每回合新建一个（工具在别的线程上问，
        # 只能把问题投递回这里）。装配成功才登记，失败不留一个指向死回合的桥。
        ask_bridge = self._make_ask_bridge()
        write_bridge = self._make_write_bridge()
        try:
            plan = turn_mod.prepare_turn(
                self.config, user_text=APPROVED_PLAN_INSTRUCTION,
                session=self.session, memory_extract_text=APPROVED_PLAN_INSTRUCTION,
                ask_user=ask_bridge,
                # 写授权：批准后真的会动手，需要确认的那一步必须能问出来。
                write_confirmer=write_bridge,
            )
        except Exception as exc:  # noqa: BLE001 - 装配失败要如实显示，不静默
            log.exception("批准后执行回合装配失败")
            return False, f"装配失败（{exc}）"
        self._ask_bridge = ask_bridge
        self._write_bridge = write_bridge
        self._set_busy(True)
        self._set_state("正在处理… · 按已批准计划执行", kind="busy")
        # 与 `_send_text` 同一条接线：真派发之前发一条"桌宠在干活"。
        self._mirror_publish(_MIRROR_WORKING)
        try:
            self._dispatch_turn(plan)
        except Exception as exc:  # noqa: BLE001 - 派发炸了：如实说，不假装在跑
            log.exception("批准后执行回合派发失败")
            self._set_busy(False)
            self._mirror_publish(_MIRROR_FAILED)
            return False, f"派发失败（{exc}）"
        self._approved_plan_turn = key
        self._stash_draft()
        return True, ""

    def _start_pending_plan(self) -> None:
        """这一轮收口了：把"等空下来再开始执行"的那份计划真的开出去（**只做一次**）。

        调用点只有一个（`_set_busy(False)` 排的 `singleShot(0)`），所以它总在回合收口的
        尾巴上跑——迟到的补充已经决定完、落盘也做完了。四条复核按顺序，任何一条不成立
        就**什么都不做**：

        * 没有待办 → 返回；
        * 换了会话 → 这一份计划不属于现在这个会话；
        * 这份计划已经不可执行（被「改一改」收回 / 已作废）→ 不执行；
        * 计划版本变了 → 不拿旧批准去执行新计划。
        """
        key = self._pending_plan_start
        if key is None:
            return
        self._pending_plan_start = None
        session_id, revision = key
        if session_id != str(self._current_session_id() or ""):
            return
        snapshot = self._plan_snapshot()
        if snapshot is None or not plan_mode_mod.can_execute_plan(snapshot):
            return
        if (session_id, int(getattr(snapshot, "revision", 0) or 0)) != (session_id, revision):
            return
        started, reason = self._start_approved_plan(snapshot)
        if started or reason == PENDING_PLAN_START:
            # 又被另一轮占住了（迟到补充刚开了后续回合）：这一个槽位会等下一次收口。
            return
        self._set_state(
            f"计划已批准，但这一轮没有启动：{reason}。发一句「继续」就会按计划执行。",
            kind=STATE_FAILED,
            tooltip="批准已经落盘（工具闸门已放行），只是新回合没派出去。")

    def revise_plan(self) -> str:
        """计划卡上的「改一改」：回到规划态（批准一起收回），计划正文放回输入框。

        输入框里已经有内容时**不覆盖**（那是用户正在写的字）：卡上仍然列着全部步骤，
        用户改完发一句就是新的计划。
        """
        session_id = self._current_session_id()
        try:
            snapshot = plan_mode_mod.revise(self.config, session_id)
        except plan_mode_mod.PlanModeError as exc:
            self._refresh_plan_ui()
            self._set_state(str(exc), kind=STATE_FAILED)
            return str(exc)
        body = plan_card_mod.plan_lines(snapshot)
        kept = bool(self.input_text().strip())
        if body and not kept:
            self.set_input_text(body)
        self._refresh_plan_ui()
        said = ("回到规划：批准状态已收回，改完发一句就行。"
                if not kept else
                "回到规划：批准状态已收回；输入框里已有你的字，没有覆盖（计划仍列在上面）。")
        self._set_state(said)
        return said

    def void_plan(self) -> str:
        """计划卡上的「放弃」：作废这份计划（留在记录里，**再也不能被执行**）。"""
        session_id = self._current_session_id()
        try:
            plan_mode_mod.void(self.config, session_id)
        except plan_mode_mod.PlanModeError as exc:
            self._refresh_plan_ui()
            self._set_state(str(exc), kind=STATE_FAILED)
            return str(exc)
        self._refresh_plan_ui()
        said = "计划已放弃：这份计划不会再被执行；要重新规划就打 /plan。"
        self._set_state(said)
        return said

    def _refresh_plan_ui(self) -> None:
        """态标 + 计划卡一起按磁盘事实重算（幂等：没变就一次控件操作都不做）。

        **一次读盘喂两个件**：态标要的 `state` 与计划卡要的整份快照来自同一个文件，
        分两次读会在高频路径（每回合收口 + 每次配置发布）上白付一次 stat + 解析
        （实测 `state_of` 中位 0.33 ms）。
        """
        snapshot = self._plan_snapshot()
        state = str(getattr(snapshot, "state", plan_mode_mod.STATE_OFF)
                    or plan_mode_mod.STATE_OFF)
        self._refresh_plan_badge(state)
        self._refresh_plan_card(snapshot)
        # P2 接线（awaiting_plan）：计划态是磁盘事实，这里顺带把它镜像给桌宠——
        # **只在它真的变了**的时候（见 `_mirror_plan_state_changed`）。
        self._mirror_plan_state_changed(state)
        # P6：同一个时机把**任务账本**也重算一次。它是另一份磁盘事实（另一个文件），
        # 所以不做合并读盘——两者互不依赖，合并只会把两个失败面绑在一起。
        self._refresh_todo_view()

    def _refresh_todo_view(self) -> None:
        """按**当前引擎的事实源**重算待办清单（X12）。

        两个引擎各只有一份事实，这里按引擎选，不按"哪份读得到"选——按后者选就是
        两套事实源并存：Harness 下模型写的是分支日志，磁盘账本还是旧引擎那一份，
        谁不为空谁就上屏，而它们说的是两件事。

        * Harness：本分支日志里最后一次 `plan.update` 的输出
          （`HarnessLane.plan_items` → `HarnessProjection.plan_snapshot`）；
        * 旧引擎：`todo_write` 写下的磁盘账本。

        幂等且失败安静：`PlanTodoView.apply()` 先比签名，没变就一次控件操作都不做；
        读不到 / 损坏 / 没有会话一律当"空账本"（整个控件收起）——待办是旁路，
        读失败只许让清单消失，不许挡住对话，也不许在界面上编一个"暂无待办"。
        """
        view = getattr(self, "todo_view", None)
        if view is None:
            return
        items: list = []
        session_id = self._current_session_id()
        lane = getattr(self, "_harness_lane", None)
        if lane is not None and session_id:
            try:
                items = lane.plan_items() or []
            except Exception:  # noqa: BLE001 - 计划是旁路：任何异常都只让清单收起
                log.warning("分支日志里的计划读不出来（清单按空处理）", exc_info=True)
                items = []
        elif session_id:
            try:
                items = plan_mod.load_items(self.config, session_id)
            except Exception:  # noqa: BLE001 - 账本是旁路：任何异常都只让清单收起
                log.warning("任务账本读取失败（清单按空处理）", exc_info=True)
                items = []
        view.apply(items)

    def _mirror_plan_state_changed(self, state: str) -> None:
        """计划态**变了**才发布一次（`awaiting_approval` → 桌宠的 `awaiting_plan`）。

        `_refresh_plan_ui` 会被每回合收口、每次配置发布、每次状态行刷新各叫一次；
        照原样发就是每帧一条，正在播的动作会被反复顶掉（内核的 3 秒窗口只是第二道
        保险，第一道必须在这里：状态没变就一条都不发）。

        两套词的**唯一**对齐点：助手侧的真源是 `plan_mode.STATE_AWAITING_APPROVAL`
        （"等你批准"），桌宠侧的词是 `awaiting_plan`（PET-MIRROR 报告 §八.5 明确要求
        接线这一批自己对齐，不许在助手侧再起第三套说法）。其余三态在桌宠身上**没有**
        对应表现——不是"还没接"：`planning`/`executing` 本来就在干活那条链路里，
        `off` 什么都不该发生。
        """
        changed = state != self._mirror_plan_state
        self._mirror_plan_state = state
        if changed and state == plan_mode_mod.STATE_AWAITING_APPROVAL:
            self._mirror_publish(_MIRROR_AWAITING_PLAN)

    def _mirror_publish(self, state: str) -> bool:
        """把一个助手状态发布给桌宠（六个发布点共用这一个出口）。

        返回是否真的交给了管理器（拿不到管理器 → ``False``；管理器按去重/限速判它
        不该发 → 也是 ``False``，那不是错误）。**任何异常都不许穿出去**：桌宠侧坏掉
        不能反过来炸掉助手回合——内核自己已经"静默降级"，这里只是外面再多一层
        （取对象、调方法、管理器自己坏掉都可能抛）。
        """
        try:
            manager = assistant_mirror_manager(getattr(self, "pet_window", None))
            if manager is None:
                return False
            return bool(manager.publish_assistant_state(state))
        except Exception:  # noqa: BLE001 - 桌宠侧的任何失败都不许影响助手回合
            log.debug("助手状态镜像发布失败（已忽略） state=%s", state, exc_info=True)
            return False

    def _publish_turn_result(self, serial: int, verdict) -> bool:
        """交付裁决落地（状态行改成最终那句 + 桌宠收终态）；只认它自己那一轮（代次），
        且等批准的计划压过镜像（限速窗口发不出"先庆祝再补发"）。"""
        if serial != self._turn_serial:
            return False
        if self._mirror_plan_state == plan_mode_mod.STATE_AWAITING_APPROVAL:
            return False
        return self._mirror_publish(_MIRROR_DONE if verdict.ok else _MIRROR_FAILED)

    def _refresh_plan_badge(self, state=None) -> None:
        """态标只读**状态**（不读正文）：它每回合、每次配置发布都会被问一次。

        `state` 给定时就用它（调用方刚读过同一份快照，不再多读一次盘）；不传则自己读。
        """
        badge = self.plan_badge()
        if badge is None:
            return
        value = self.plan_state() if state is None else str(
            state or plan_mode_mod.STATE_OFF)
        if badge.apply_state(value):
            # 宽度变了（一行字出现/消失）就要把顶栏重新排一次；`_elide_header_title`
            # 负责在窄窗里把会话名省略掉，而不是把窗口按钮挤出去。
            self._elide_header_title()

    def _refresh_plan_card(self, snapshot=None) -> None:
        """消息流里的计划卡：没有就不建，有就按快照重画（签名没变就什么都不做）。"""
        if not hasattr(self, "conversation_layout"):
            return
        if snapshot is None:
            # 调用方没给快照（探针/测试直接调它）：自己读一次。
            snapshot = self._plan_snapshot()
        if not plan_card_mod.card_visible(snapshot):
            self._drop_plan_card()
            return
        created = self._plan_card is None
        if created:
            card = plan_card_mod.PlanCard(self.conversation_body)
            card.approve_requested.connect(self._on_plan_approve_clicked)
            card.revise_requested.connect(self._on_plan_revise_clicked)
            card.void_requested.connect(self._on_plan_void_clicked)
            # 与恢复卡同一条位置规则：插在末尾那条 stretch 之前（= 消息流最底部）。
            self.conversation_layout.insertWidget(
                self.conversation_layout.count() - 1, card)
            self._plan_card = card
        changed = self._plan_card.render(snapshot)
        if created or changed:
            self._sync_empty_state()
            self._sync_bubble_widths()
            if created:
                self._scroll_to_bottom()

    def _drop_plan_card(self) -> None:
        """把计划卡摘掉（幂等）：没有可做的动作时它不该继续占着消息流。"""
        card = self._plan_card
        self._plan_card = None
        if card is None:
            return
        self.conversation_layout.removeWidget(card)
        card.setParent(None)
        card.deleteLater()
        self._sync_empty_state()

    def _on_plan_approve_clicked(self) -> None:
        self.approve_plan()

    def _on_plan_revise_clicked(self) -> None:
        self.revise_plan()

    def _on_plan_void_clicked(self) -> None:
        self.void_plan()

    def _command_plan(self, _call):
        """`/plan`：进 / 出计划模式（入口只有命令与那枚态标，不加偏好键、不加设置项）。"""
        return self.toggle_plan_mode()

    # ==================================================== ask_user（问一句，接界面）
    # 内核与工具在上一批就交付了（`pet/chat/agent_ask.py` + `agent_tools.ask_tool`），
    # 但**没有任何装配点注入呈现器**，所以工具每次都返回 `ask_no_surface`。这一节只做
    # 四件事，一个偏好键都不加：
    # ① **注入**：`_send_text` 每回合建一个 `_AskUserBridge` 交给
    #    `turn.prepare_turn(ask_user=...)`（工具线程 → GUI 线程只走排队信号）；
    # ② **上屏**：`_on_ask_question` 把问题画成一张卡（`ask_card.AskUserCard`），
    #    选项可点、也可以直接在下输入框回答（`send_message` 先认这一条）；
    # ③ **等待态**：状态行写"等你回答（最多 N 秒）"，停止键保持可用——它就是取消入口；
    # ④ **收口**：答了 / 「算了」/ 停止 / 回合结束 / 换会话 / 关窗都**关门**（票据的
    #    存活期与回合一致）；**超时那一条只改界面事实、不关门**——关门会让内核把结论从
    #    `ask_timeout` 记成 `ask_surface_closed`（见 `_on_ask_deadline`）。
    #    原因码一律**只以中文上屏**（`_on_activity` 里换掉）。
    def ask_presenter(self):
        """本回合的**呈现器**（测试与探针读它；没有回合时是 None）。

        没有它 = 工具永远返回 `ask_no_surface`（聊天窗与角色扮演走的就是这条路：它们
        不经过这里的装配点，所以拿不到呈现器，这正是要求 4 的形状）。
        """
        return self._ask_bridge

    def ask_card(self):
        """消息流里的问题卡（没人问时为 None）。"""
        return self._ask_card

    def ask_pending(self) -> bool:
        """现在是不是有一问在等用户回答（真源是票据，不是控件可见性）。"""
        ticket = self._ask_ticket
        return ticket is not None and not ticket.closed

    def _make_ask_bridge(self):
        """每回合一个新的呈现器（旧的不会被回收进新回合：票据跟着回合走）。"""
        bridge = _AskUserBridge(self)
        # 显式排队：呈现器**在工具线程**上被调用，建卡必须回到 GUI 线程；
        # 就算有一天它在 GUI 线程被同步调用，排队也保证界面不会在工具调用中途重入。
        bridge.asked.connect(self._on_ask_question, Qt.ConnectionType.QueuedConnection)
        return bridge

    # ================================================ 写授权（写文件确认面）
    # 内核与拒绝语义上一批就交付了（`pet/chat/exec_trust` 的三档 +
    # `agent_write.WriteAuthorizer`），但**没有确认面**：需要确认的那一次只能
    # `no_surface` 拒。这一节只做三件事，一个偏好键都不加（档位在设置页）：
    # ① **注入**：`_send_text` / 计划批准每回合建一个 `WriteConfirmBridge`，经
    #    `turn.prepare_turn(write_confirmer=...)` 一路到 `AgentRuntime.write_confirmer`
    #    → `build_registry` → 五族写工具；
    # ② **上屏**：确认面是一条**页内确认条**（用户口径：一切都在这一页里完成），由桥在
    #    GUI 线程经 :meth:`show_inline_write_confirm` 摆进会话区（工具线程只发排队信号，
    #    然后等一个 Event）；没有宿主面板 = `no_surface` 拒，不许退回弹窗；
    # ③ **收口**：停止 / 关窗 / 回合终态都 `cancel()`——等待方立刻拿到"不允许"，
    #    不用等满 120 秒，也不会在回合结束之后还留着一条能点"允许"的条子。
    def write_confirmer(self):
        """本回合的写确认面（测试与探针读它；没有回合时是 None）。

        没有它 = 需要确认的那一次写被 `no_surface` 拒（聊天窗、角色扮演、定时任务走的
        就是这条路：它们不经过这里的装配点）。
        """
        return self._write_bridge

    def show_inline_write_confirm(self, copy, confirm_text, on_decision, on_dismiss):
        """会话区里摆一条页内写确认条（建条 / 插进消息流 / 接两个出口 / 决策后自己摘掉）。

        整条职责住在 `write_confirm.mount`：面板这一侧只留这一行钩子，摆在哪里、怎么摘、
        桌宠那句守卫装在哪，都不在这个 8000 行的骨架里。
        """
        return write_confirm_mod.mount(self, copy, confirm_text, on_decision, on_dismiss)

    def _make_write_bridge(self):
        """每回合一个新的确认面：条子跟着回合走，旧桥不许把点击送进新回合。"""
        bridge = write_confirm_mod.WriteConfirmBridge(
            self,
            parent_provider=lambda: self,
            # 档位只用于条子上那句"为什么现在会问你"；判定本身在授权层。
            tier_provider=self._write_tier,
            # 条子摆着的时候用户可能把写能力关掉：点"允许"之前再复查一次**已落盘**的开关
            # （读不到 = 没有能力，`WriteConfirmBridge._policy_allows` 已经 fail-closed）。
            policy_provider=lambda: bool(
                self.config.persisted_get("chat_agent_write_enabled", False)),
        )
        return bridge

    def _write_tier(self) -> str:
        """当前写授权档位（读**已落盘**那一份，与授权层同一份真值）。"""
        try:
            from ..chat.exec_trust import write_trust_persisted

            return write_trust_persisted(self.config)
        except Exception:  # noqa: BLE001 - 只影响说明文字
            return ""

    def _close_write_surface(self, reason: str) -> bool:
        """取消本回合所有还在等回答的写确认（幂等；没有桥时返回 False）。"""
        bridge = self._write_bridge
        if bridge is None:
            return False
        try:
            return bool(bridge.cancel(reason))
        except Exception:  # noqa: BLE001 - 收口路径不许抛
            log.exception("写确认面取消失败（不影响回合收口）")
            return False

    def _on_ask_question(self, question, ticket) -> None:
        """GUI 线程：把这一问画上屏，并把"这一轮在等你"写进状态行。"""
        if question is None or ticket is None:
            return
        if not self._busy:
            # 回合已经结束（排队信号晚到）：立刻关门，别留一张对着空气的卡。
            ticket.close('这一轮已经结束')
            return
        # 上一问还在等（理论上并发上限内可能有两问）：先收掉，界面上永远只有一张卡。
        self._close_ask_surface('新的问题来了', kind=ask_card_mod.KIND_CLOSED)
        self._ask_ticket = ticket
        card = self._ensure_ask_card()
        card.show_question(question)
        seconds = float(getattr(question, "timeout_s", 0) or 0)
        self._ask_timer.start(max(1, int(round(seconds * 1000.0))))
        shown, tip = waiting_answer_state(seconds)
        self._set_state(shown, kind="busy", tooltip=tip)
        # P2 接线（awaiting_answer）：问题已经上屏，这一轮**真的**在等你回答。
        # 排在两条早退之后——回合已经结束的那一问、以及根本没人问的情况都不发；
        # 上一问被新问题顶掉时这里是"又一条"，内核的 3 秒窗口会把它压掉。
        self._mirror_publish(_MIRROR_AWAITING_ANSWER)
        self._sync_empty_state()
        self._sync_bubble_widths()
        self._scroll_to_bottom()

    def _ensure_ask_card(self):
        """问题卡：没有就建一张，挂进底部决策宿主的 `ask` 槽（不再冒充消息）。"""
        dock = getattr(self, "decision_dock", None)
        if dock is None:
            return None
        if self._ask_card is not None:
            return self._ask_card
        card = ask_card_mod.AskUserCard(dock.holder("ask"))
        card.answered.connect(self._on_ask_option_clicked)
        card.dismissed.connect(self._on_ask_dismissed)
        dock.mount("ask", card)
        self._ask_card = card
        return card

    def _drop_ask_card(self) -> None:
        """把问题卡摘掉（幂等）：票没了它就不该继续占着消息流，输入区提示同一刻回到原档。"""
        card = self._ask_card
        self._ask_card = None
        cards_mod.sync_composer_hint(self, self._busy)
        if card is None:
            return
        dock = getattr(self, "decision_dock", None)
        if dock is not None:
            dock.unmount("ask", card)
        card.setParent(None)
        card.deleteLater()
        self._sync_empty_state()

    def _on_ask_option_clicked(self, text: str) -> None:
        """用户点了一个选项：把那句原文交回工具（选项只是建议，一字不改）。"""
        self._answer_ask(text)

    def _on_ask_dismissed(self) -> None:
        """「算了」：只撤这一问（`ask_surface_closed`），回合继续。"""
        ticket = self._ask_ticket
        self._ask_ticket = None
        self._ask_timer.stop()
        if ticket is not None:
            ticket.close('用户点了「算了」')
        self._resolve_ask_card(ask_card_mod.KIND_DISMISSED)
        self._set_state(
            "这一问跳过了 · 助手按最合理的理解继续", kind="busy",
            tooltip="只撤下这一问，不是停这一轮：模型会继续做，并把需要你确认的点写进回复。")

    def _answer_ask(self, text) -> bool:
        """把用户的回答交给内核。返回是否真的交上去了（票据已经收尾 → False）。"""
        ticket = self._ask_ticket
        value = str(text or "").strip()
        if ticket is None:
            return False
        if not value:
            self._set_state(
                "回答是空的 · 要么写一句，要么点「算了」", kind="busy",
                tooltip="空回答不会替你猜一个：写一句，或者点卡上的「算了」跳过这一问。")
            return False
        if not ticket.answer(value):
            # 已经收尾（超时/被取消）：这句话**没有**送出去，不许假装答上了。
            self._ask_ticket = None
            self._ask_timer.stop()
            self._resolve_ask_card(ask_card_mod.KIND_CLOSED,
                                   note="这一问已经结束了，这句话没有送出去")
            return False
        self._ask_ticket = None
        self._ask_timer.stop()
        clipped = value if len(value) <= 60 else value[:59] + "…"
        self._resolve_ask_card(ask_card_mod.KIND_ANSWERED, note=f"你答：{clipped}")
        self._set_state("正在处理…", kind="busy")
        return True

    def _on_ask_deadline(self) -> None:
        """自己等超时：卡与状态行都明说「没等到回答」（不猜答案、不静默）。

        **不关门**：内核的预算到点后会自己收口成 `ask_timeout`（真的关门会让原因码变成
        「卡片被撤下」）。这里只负责把界面上那张还在"等你"的卡改成事实——按钮一律
        点不动，用户不会再对着一个已经到期的问题作答。
        """
        if self._ask_ticket is None:
            return
        self._ask_ticket = None
        self._resolve_ask_card(ask_card_mod.KIND_EXPIRED)
        self._set_state(
            "没等到回答 · 按最合理的理解继续", kind="busy",
            tooltip="这一问的时间到了，助手没有一直等下去：它会按最合理的理解往下做，"
                    "并把需要你确认的点写进回复。")

    def _resolve_ask_card(self, kind, note: str = "") -> None:
        """把卡改成一句事实（只读化）；不销毁——用户回头看要能读到"那一问怎么了"。"""
        card = self._ask_card
        if card is not None:
            card.resolve(kind, note)

    def _interrupt_ask(self, reason: str) -> int:
        """中断正在等的那一问（**0 延迟**通道：停止按钮走这里）。

        两条通道都用上：`cancel_pending` 按**取消事件的身份**关掉属于这一回合的全部
        提问（内核文档点名的 0 延迟入口），`ticket.cancel` 兜住"没有执行作用域、票据
        上没挂 cancel_event"的那些装配点。返回关掉的数量（幂等，没人在等就是 0）。
        """
        ticket = self._ask_ticket
        self._ask_timer.stop()
        self._ask_ticket = None
        if ticket is None:
            return 0
        from ..chat import agent_ask

        closed = 0
        event = getattr(ticket, "cancel_event", None)
        if event is not None:
            closed += agent_ask.cancel_pending(event, reason=reason)
        if ticket.cancel(reason):
            closed += 1
        return closed

    def _close_ask_surface(self, reason: str, *, kind: str = "") -> bool:
        """收掉问题面（回合终态 / 换会话 / 关窗）：**先关门**，再摘卡。

        不关门也不会挂死（内核自己会超时或被取消收口），但屏幕上会留一张已经无效的卡，
        而且工具要多等满预算——所以每条收口路径都走这里。
        """
        self._ask_timer.stop()
        ticket = self._ask_ticket
        self._ask_ticket = None
        closed = False
        if ticket is not None:
            closed = bool(ticket.close(reason))
            if kind:
                self._resolve_ask_card(kind)
        self._drop_ask_card()
        return closed

    def state_text(self) -> str:
        return self.state_label.text()

    def _set_state(self, text: str, *, kind: str = "", tooltip: str = "") -> None:
        self.state_label.setToolTip(str(tooltip or ""))
        self.state_label.setText(str(text))
        # 换字之后重算"贴身还是铺满整行"：上限跟着这段文字自己的单行宽度走。
        fit_state_text(self.state_label)
        if not kind:
            self.state_label.setToolTip("")
        self.state_label.setProperty("state", kind)
        # A2：空闲不再常驻一个「就绪」。没有事实可说的时候整行（连同小圆点）收起，
        # 把高度还给内容；有事实就照旧出现（失败/停止/正在处理…）。
        visible = bool(str(text))
        self.state_label.setVisible(visible)
        self.status_dot.setVisible(visible)
        style = self.state_label.style()
        if style is not None:
            style.unpolish(self.state_label)
            style.polish(self.state_label)
        dot_kind = {"failed": "failed", "stopped": "stopped", "busy": "busy",
                    "inconclusive": "inconclusive"}.get(str(kind), "idle")
        self.status_dot.set_kind(dot_kind, accent=self._accent)
        # 状态行动作位见 `state_row.StateAction.sync`；输入区提示同一刻跟着重算（等回答那一档在这里进出）
        self.state_action.sync(kind)
        cards_mod.sync_composer_hint(self, self._busy)
        # A6：状态行换了字就得重算问题行——刚刚被它顶着的那些事实，此刻该回到屏上了；
        # 反过来，它现在说的这一句就不许在问题行里再说一遍。
        self._render_problems()

    # ------------------------------------------------------------ 主区整页（A1）
    def _page_index(self, key: str) -> int:
        return _PAGE_ORDER.index(key)

    def current_page(self) -> str:
        """主区现在显示的是哪一页：``conversation`` / ``history`` / ``settings`` / ``task_log``。"""
        return self._current_page

    def rail_visible(self) -> bool:
        """会话列表现在看得见吗——对**控件本身**的真实查询，不是一个常量。

        侧栏常驻，但**设置页例外**：进页收起它、离页放回（`settings_host._set_rail_hidden`）；
        探针名沿用"会话列表 / 侧轨"这一处的既有名字。
        """
        rail = getattr(self, "sidebar", None)
        if rail is None:
            return False
        return bool(not rail.isHidden() and not rail.session_list.isHidden())

    def page_back_button(self) -> QPushButton | None:
        """当前辅助页的「返回对话」按钮（对话页上返回 None）。"""
        chrome = self._aux_chrome.get(self.current_page())
        return None if chrome is None else chrome["back"]

    def page_stop_button(self) -> QPushButton | None:
        """当前辅助页那一行里的「停止」按钮（对话页上返回 None）。"""
        chrome = self._aux_chrome.get(self.current_page())
        return None if chrome is None else chrome["stop"]

    def page_busy_text(self) -> str:
        """当前辅助页上方那条「仍在运行 · 返回对话」的原文（没有这一行时为空串）。"""
        chrome = self._aux_chrome.get(self.current_page())
        if chrome is None or chrome["busy"].isHidden():
            return ""
        return chrome["busy_label"].text()

    def page_head_margins(self) -> tuple[int, int]:
        """当前页页头（对话页没有页头时给细头的）左右留白：用来验"同一条轴"。"""
        chrome = self._aux_chrome.get(self.current_page())
        if chrome is None:
            margins = self._header_row.contentsMargins()
        else:
            margins = chrome["row"].contentsMargins()
        return (margins.left(), margins.right())

    def page_return_trigger(self):
        """进辅助页那一刻拿着焦点的控件（返回时的现场之一）。"""
        return self._page_return.get("trigger")

    def settings_draft_owner(self):
        """设置草稿的**唯一持有者**（就是那个控件本身，面板不存第二份）。"""
        return self.settings_drawer

    # ---- 导航 ------------------------------------------------------------
    def open_history(self) -> None:
        """会话搜索这一条**活路径**：刷新列表并把焦点放进侧栏的搜索框。

        2026-11-01 结构回接之后**没有历史页**——会话列表常驻在左边那一列里，切一整页
        去看一个输入框才是多余的那一步。方法名与语义保留，是因为它一直是"去搜会话"
        这个动作的公开入口（`/history`、测试、探针都按它调）。
        """
        self.refresh_sessions()
        if self.current_page() != PAGE_CONVERSATION:
            self.back_to_conversation()
        self.session_search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.session_search.selectAll()

    def open_settings(self) -> None:
        """打开「设置」页（再点一次回到对话）。

        **不重填表单**（复审 P1-3）：用户还没保存的草稿归控件所有，重开这一页不许替他
        撤销。`activate()` 在没有草稿时才按配置回读（外部改过配置就跟着更新）。
        """
        if self.current_page() == PAGE_SETTINGS:
            self.back_to_conversation()
            return
        self._ensure_page_built(PAGE_SETTINGS)
        self.settings_drawer.activate()
        self._show_page(PAGE_SETTINGS)

    def open_task_log(self) -> None:
        """打开「任务记录」页并刷新一次（只读、不轮询）。"""
        self._ensure_page_built(PAGE_TASK_LOG)
        if self.task_log_drawer is not None:
            self.task_log_drawer.clear_focus()
            self.task_log_drawer.refresh()
        self._show_page(PAGE_TASK_LOG)

    def open_task_log_for_session(self, session_id: str = "") -> bool:
        """打开任务记录并**只看这一条会话**（P2 附项 A-⑤ 的落点）。

        核对卡与"结果尚未确认"的问题行都从这里进：用户点了之后看到的就是这一轮所在的
        那几条记录，不用自己在整页里找。判据是任务自带的 `session_id`，不猜"最近一条"。
        """
        sid = str(session_id or "") or str(self._current_session_id() or "")
        self._ensure_page_built(PAGE_TASK_LOG)
        drawer = self.task_log_drawer
        if drawer is None:
            return False
        opened = bool(drawer.focus_session(sid)) if sid else False
        if not opened:
            drawer.refresh()
        self._show_page(PAGE_TASK_LOG)
        return opened

    def open_migration(self) -> None:
        """打开「旧数据迁移」页：先把事实与门禁刷新一遍（只读），再切过去。

        页内是**两步**：预览（dry-run，一个字节都不写）→ 明确点两次才导入；服务在跑时
        导入键禁用并写出原因。这里不替用户决定，也不做任何预演之外的写入。
        """
        self._ensure_page_built(PAGE_MIGRATION)
        surface = getattr(self, "migration_surface", None)
        if surface is not None:
            surface.activate()
        self._show_page(PAGE_MIGRATION)

    # ------------------------------------------------------------ 任务中心（D3）
    def _create_job_registry(self):
        """建注册表（一次）：没有配置目录 → ``None``；import 失败只记日志。

        `sink` 刻意**不给**：这一轮结束时的唯一一条通知是 B4 的后台交付通知
        （`_notify_delivery`），再挂一个 jobs 级的出口就是同一件事弹两次。

        `on_change` 用**弱引用**转一手：`JobRegistry` 是纯 Python 常驻对象，直接塞
        `self._on_job_change` 会形成 `panel → registry → bound method → panel` 的环；
        shiboken wrapper 在 C++ 已删除后不属于普通可回收环，弱引用是断环点
        （`test_assistant_close_reopen` 的“反复开关必须回收”用例咬住这一条）。
        """
        try:
            return jobs_mod.registry_for(
                self.config,
                on_change=jobs_mod.weak_callback(self, "_on_job_change"))
        except Exception:  # noqa: BLE001 - 任务中心是旁路：建不出来就当没有它
            log.warning("任务注册表不可用（任务中心关闭）", exc_info=True)
            return None

    def _ensure_job_registry(self):
        """幂等：有就返回，没有就建。**首帧之后**与**派发之前**是两个调用点。"""
        if self._job_registry is None:
            self._job_registry = self._create_job_registry()
        return self._job_registry

    def job_registry(self):
        """本面板的 job 注册表（懒建；没有配置目录时 ``None``）。

        **一个面板一份**：侧车根跟着配置目录走，关窗只释放内存里的桶，磁盘上那份还在
        （重开面板 / 新进程都读得回）。`on_change` 是活动任务区的数据源——注册表每次
        状态变化都推一份快照过来，界面因此不需要任何轮询。
        """
        return self._ensure_job_registry()

    def active_jobs(self) -> tuple:
        """当前会话 + 当前属主的**活动**任务（排队中 / 运行中）。

        属主隔离是结构性的：查询本身就带 `owner=`，所以另一回合或另一会话的任务根本
        不会被读出来（更不会被显示、被停止）。
        """
        record = self._turn_job
        registry = self._job_registry
        if record is None or registry is None:
            return ()
        listed = registry.jobs(record["session_id"], owner=record["owner"])
        return tuple(
            job for job in listed
            if job.status in (jobs_mod.STATUS_QUEUED, jobs_mod.STATUS_RUNNING))

    def current_turn_job(self):
        """这一轮登记出来的那条 job 的最新快照（终态之后返回 ``None``）。"""
        record = self._turn_job
        registry = self._job_registry
        if record is None or registry is None:
            return None
        job = registry.get(record["session_id"], record["job_id"], owner=record["owner"])
        if job is None or job.is_terminal:
            return None
        return job

    def unconfirmed_jobs(self) -> tuple:
        """当前会话 + 当前属主里**结果未知**的那些任务（H0-W5b④）。

        与 `active_jobs()` 分开：那一块的标题是「正在跑」，而「未确认」没在跑（H0-F06）。
        属主隔离照旧是结构性的：查询自带 `owner=`，别人的任务根本不会被读出来。
        """
        record = self._turn_job
        registry = self._job_registry
        if record is None or registry is None:
            return ()
        listed = registry.jobs(record["session_id"], owner=record["owner"])
        return tuple(
            job for job in listed if job.status == jobs_mod.STATUS_UNCONFIRMED)

    def _resolve_unconfirmed_job(self, job_id: str, verdict: str) -> bool:
        """「需要你核对」那四个动作 → 是否真的做了一件事（H0-W5b④）。

        只认**当前这一轮**的那一条（与 `_stop_job_by_id` 同一条纪律：看不见的任务不给
        处置），且：

        * `reconnect` **不判任何结局**：接上之后由真实终态照常结算（
          `HarnessLane.on_terminal` → `_settle_turn_job`）。接不上就是没做成这件事；
        * 其余三个走 `jobs.resolve_unconfirmed`（闭集），判决写进记录并标明是人工判的。
        """
        record = self._turn_job
        if record is None or str(job_id or "") != str(record["job_id"]):
            return False
        if str(verdict or "") == "reconnect":
            lane = getattr(self, "_harness_lane", None)
            if lane is None or not lane.can_reconnect():
                return False
            return bool(lane.reconnect())
        settled = jobs_mod.resolve_unconfirmed(self._job_registry, record, verdict)
        if not settled:
            return False
        self._turn_job = None
        # 用户已经对这件事动过手了：那条"结果尚未确认"的常显问题不再成立
        # （它说的正是"还没人核对过"）。
        try:
            from .problem_notice import PROBLEM_FAULT

            self._clear_problem(PROBLEM_FAULT)
        except Exception:  # noqa: BLE001 - 问题行是旁路，撤不掉不许拦住处置
            log.warning("撤掉故障问题行失败（已忽略）", exc_info=True)
        lane = getattr(self, "_harness_lane", None)
        if lane is not None:
            try:
                lane._clear_need_confirm()
            except Exception:  # noqa: BLE001 - 同上
                log.warning("收起「需要确认」带失败（已忽略）", exc_info=True)
        self._refresh_jobs_ui()
        return True

    def _register_turn_job(self, plan):
        """在**真正派发之前**登记这一轮；返回快照或 ``None``（登记不了就不登记，不拦派发）。

        """
        # 上一轮的把手还挂着（理论上不该：终态结算会先摘掉它）：先收口，别留孤儿。
        self._settle_turn_job("cancelled")
        try:
            registry = self.job_registry()
        except Exception:  # noqa: BLE001 - 旁路：建不出来就当没有任务中心
            log.warning("任务注册表不可用（这一轮不登记）", exc_info=True)
            return None
        job, record = jobs_mod.register_turn(registry, plan)
        if record is not None:
            self._turn_job = record
        return job

    def _note_turn_job(self, text: str) -> None:
        """把当前步骤推到任务的进度说明上（总数未知，所以**不编百分比**）。"""
        jobs_mod.note_turn(self._job_registry, self._turn_job, text)

    def _mark_turn_job_unconfirmed(self, text: str, *, error: str = "") -> bool:
        """把这一轮的 job 标成「未确认」（连接断了，执行结果未知）→ 是否真标了。

        与 `_settle_turn_job` 的区别就是这一档存在的理由：`failed` / `cancelled` 都
        是替未知下结论，继续留在 `running` 则是假忙（任务中心一直说"运行中 · 连接
        中断…"）。把手（`_turn_job`）**不摘**：接上之后终态照常由 `_settle_turn_job`
        结算，那才是这一个 job 真正的结局。
        """
        marked = jobs_mod.mark_unconfirmed(
            self._job_registry, self._turn_job, text, error=error)
        if marked:
            self._refresh_jobs_ui()
        return marked

    def _settle_turn_job(self, outcome: str, *, summary: str = "",
                         error: str = "", record=None) -> bool:
        """结算这一轮的 job（``done`` / ``failed`` / ``cancelled``），返回是否真结算了。

        **终态只结算一次**：把手（`_turn_job`）先摘掉再结算，所以第二次调用连入口都
        找不到（内核自己也会拒绝终态之后的任何变化）。

        `record` 给定时结算**那一条**：交付屏障结算走这条——这一轮的句柄早已摘下，
        `_turn_job` 那时可能已经是自动 follow-up 的新回合（不许顶掉它）。
        """
        record = self._turn_job if record is None else record
        if record is not None and record is self._turn_job:
            self._turn_job = None
        if not jobs_mod.settle_turn(self._job_registry, record, outcome,
                                    summary=summary, error=error):
            return False
        self._refresh_jobs_ui()
        return True

    def _stop_job_by_id(self, job_id: str) -> bool:
        """活动任务区的「停止」：只认**当前这一轮**的那一条，然后走既有停止入口。

        不直接碰注册表、不碰执行器：`stop_message` 才是这一轮唯一的一条停止路径
        （停模型流 + 按 `(origin, turn_uid)` 精确停执行）。
        """
        record = self._turn_job
        if record is None or str(job_id or "") != record["job_id"]:
            return False
        if not self._busy:
            return False
        self.stop_message()
        return True

    def _on_job_change(self, job) -> None:
        """注册表的每次变化（锁外回调，调用方就是本面板的 GUI 线程）。"""
        try:
            self._refresh_jobs_ui(job)
        except Exception:  # noqa: BLE001 - 界面刷新坏了不许改任务状态
            log.warning("活动任务区刷新失败（已忽略）", exc_info=True)

    def _refresh_jobs_ui(self, job=None) -> None:
        """重画活动任务区；**终态**时再按既有历史刷新一次记录页。

        两次都在"状态真的变了"的那一刻发生：活动区是纯控件更新；历史那一半是一次
        `load_day` 读盘（几十毫秒），推到本帧末尾（`singleShot(0)`）执行，收口路径
        不替它等。
        """
        drawer = getattr(self, "task_log_drawer", None)
        if drawer is None:
            return
        drawer.refresh_jobs()
        if job is not None and getattr(job, "is_terminal", False) \
                and self.current_page() == PAGE_TASK_LOG:
            QTimer.singleShot(0, self, drawer.refresh)

    def _shutdown_jobs(self) -> None:
        """面板释放：把这一会话的活动任务结算成「已取消（关窗）」并放开内存。

        关窗继续跑的回合走的是**隐藏**（不释放），所以走到这里时通常已经没有活动任务；
        真有一条（进程要退出了）时也不许把它留在"运行中"——下次载入会被当成孤儿。
        """
        record = self._turn_job
        self._settle_turn_job("cancelled")
        registry = self._job_registry
        if registry is None:
            return
        session_id = (record or {}).get("session_id") or self._current_session_id()
        try:
            registry.close_session(session_id)
        except Exception:  # noqa: BLE001 - 收口路径不许抛
            log.warning("关闭任务会话失败（已忽略）", exc_info=True)

    def _show_page(self, key: str) -> None:
        """切到某一页：记现场 → 切栈页 → 应用内容轴 → 摆一次浮层 → 停视觉 timer。"""
        if key not in _PAGE_ORDER:
            raise ValueError(key)
        if key == PAGE_CONVERSATION:
            self.back_to_conversation()
            return
        if self._current_page == PAGE_CONVERSATION:
            self._remember_page_state()
        # C2：候选面板挂在对话页上，离开这一页就收起（标记与控件一起收，否则键盘拦截
        # 会在别的页上继续生效——输入框那时根本不在焦点里，收掉才是诚实的状态）。
        self._close_slash_palette()
        self._current_page = key
        self.page_stack.setCurrentIndex(self._page_index(key))
        # 底部入口按当前页点亮（ops5.5 终审 P1 顺带）：路由入口不标出"你在哪"就只是两颗灰按钮
        self.sidebar.sync_active_page(key)
        self._sync_aux_busy()
        # 细头标题的语义跟着页走：辅助页上没有"我在哪个会话里"这个答案（见 `header_title`）
        self._sync_header_title()
        self._apply_axis()
        self._layout_floating()
        self._pause_visual_timers()
        self._focus_page()
        # L1 产品侧：翻到助手页时读一次后台服务（不轮询；刷新只在既有事件上发生）。
        self._refresh_background_services()

    def back_to_conversation(self, *, restore: bool = True) -> None:
        """回到对话页（「返回对话」/ Esc / 选中会话 / 新建会话共用这一条路径）。

        ``restore=True``（用户手动返回）时把现场还原：对话滚动值、输入区文字与光标，
        焦点回输入区。``restore=False`` 是"刚换了会话/新建了会话"那两条路径——那时现场
        是**新会话自己的**（`_load_session` 刚把草稿与滚动摆好），拿旧现场回去就是覆盖它。

        收起**不是放弃**：设置草稿留在控件里，这里只按当前值重算"还有没有未保存"，
        让它在切走之后仍然看得见（复审 P1-3）。
        """
        was_aux = self._current_page != PAGE_CONVERSATION
        if was_aux and self.settings_drawer is not None:
            self.settings_drawer.sync_pending()
        self._current_page = PAGE_CONVERSATION
        self.page_stack.setCurrentIndex(self._page_index(PAGE_CONVERSATION))
        # 回到对话页：两条入口都不亮（对话页没有入口，亮着任何一条都是假消息）
        self.sidebar.sync_active_page(PAGE_CONVERSATION)
        self._sync_aux_busy()
        self._sync_header_title()
        self._apply_axis()
        self._layout_floating()
        self._resume_visual_timers()
        if was_aux and restore:
            self._restore_page_state()
        # 回到对话页也是"打开助手页"的一种：回合进行中新起的后台服务要在这里上屏
        # （终态那次刷新已经太晚——内核会先停掉 turn-owned 的进程）。
        self._refresh_background_services()

    def _refresh_background_services(self) -> None:
        """读一次后台服务那一栏（只在既有事件上：翻开/回到助手页、窗口显示）。

        零轮询的实现住在 `harness_lane`（一次在飞就够、失败只记日志）；面板这一层只决定
        "哪个既有事件算一次"，并且刷新失败绝不拦住翻页。
        """
        lane = getattr(self, "_harness_lane", None)
        if lane is None:
            return
        try:
            lane.refresh_background_services()
        except Exception:  # noqa: BLE001 - 刷新失败不许影响翻页
            log.info("刷新后台服务栏失败", exc_info=True)

    def _focus_page(self) -> None:
        """进辅助页：把焦点交给那一页的「返回对话」（键盘用户立刻有出口）。"""
        back = self.page_back_button()
        if back is not None and not back.isHidden():
            back.setFocus(Qt.FocusReason.OtherFocusReason)

    def _remember_page_state(self) -> None:
        """记下离开对话页之前的现场（触发控件 / 滚动值 / 输入文字与光标）。"""
        trigger = QApplication.focusWidget()
        if trigger is not None and not self.isAncestorOf(trigger):
            trigger = None
        self._page_return = {
            "trigger": trigger,
            "scroll": self.conversation.verticalScrollBar().value(),
            "stick": self._stick_to_bottom,
            "text": self.input_text(),
            "cursor": self.input.textCursor().position(),
        }

    def _restore_page_state(self) -> None:
        """还原现场：先文字与光标，再滚动值，最后把焦点给回输入区。"""
        state = self._page_return or {}
        text = state.get("text")
        if isinstance(text, str) and text != self.input_text():
            self.set_input_text(text)
        cursor = state.get("cursor")
        if isinstance(cursor, int):
            editor = self.input.textCursor()
            editor.setPosition(max(0, min(cursor, len(self.input_text()))))
            self.input.setTextCursor(editor)
        # 只有用户当时是往上翻的（没在贴底）才还原滚动：贴底那一份仍由
        # `_stick_to_bottom` 负责，一次进页返回不许改写它。
        scroll = state.get("scroll")
        bar = self.conversation.verticalScrollBar()
        if isinstance(scroll, int) and not state.get("stick"):
            self._auto_scrolling = True
            try:
                bar.setValue(max(0, min(scroll, bar.maximum())))
                self._last_scroll_value = bar.value()
            finally:
                self._auto_scrolling = False
            self._stick_to_bottom = bar.value() >= bar.maximum() - 4
        self.input.setFocus(Qt.FocusReason.OtherFocusReason)

    def _sync_aux_busy(self) -> None:
        """忙时那一行（「仍在运行 · 返回对话」+ 停止）只在真的忙时出现。"""
        busy = bool(self._busy)
        for chrome in self._aux_chrome.values():
            chrome["busy"].setVisible(busy)
            chrome["stop"].setEnabled(busy)

    # ---- 内容轴（内容列 760 / 窄端 24）-----------------------------------
    def _available_width(self) -> int:
        """内容列的可用宽度：主区（页栈）的宽度。"""
        stack = getattr(self, "page_stack", None)
        if stack is not None and stack.width() > 0:
            return stack.width()
        frame = getattr(self, "main_frame", None)
        return 0 if frame is None else frame.width()

    def content_axis(self) -> int:
        """内容轴：``列 = min(760, 可用 − 48)`` 之后两侧各留多少。

        宽窗时列封顶 760、剩下的宽度对半分给两侧（列居中在轴里，不是整窗推公式）；
        窄端列就是"可用 − 48"，两侧各 24。奇数宽度时左右差 1px（见 `_axis_margins`）。
        """
        return self._axis_margins()[0]

    def _axis_margins(self) -> tuple[int, int]:
        """左右留白：宽窗时对半分，保证列宽正好是 `min(760, 可用 − 48)`。"""
        available = self._available_width()
        if available <= 0:
            return (theme.CONTENT_AXIS, theme.CONTENT_AXIS)
        column = min(theme.CONTENT_COLUMN_MAX,
                     max(0, available - 2 * theme.CONTENT_AXIS_MIN))
        left = max(theme.CONTENT_AXIS_MIN, (available - column) // 2)
        right = max(theme.CONTENT_AXIS_MIN, available - column - left)
        return (left, right)

    def _apply_axis(self) -> None:
        """把内容轴写进每一处"共用同一条边缘"的布局（只在宽度/页变化时调一次）。"""
        left, right = self._axis_margins()
        if getattr(self, "_axis_value", None) == (left, right):
            return
        self._axis_value = (left, right)
        header_row = getattr(self, "_header_row", None)
        if header_row is not None:
            # 细头右端固定留出浮层窗口按钮（−/×）的位置（**不跟内容轴走**）：那两枚是
            # 外壳层的浮层，任何一页都压在同一个角落，标题只吃剩下的宽度——长标题要
            # 省略的只是标题自己。
            header_row.setContentsMargins(
                left, 0, max(right, self._header_controls_gutter), 0)
        self.conversation_layout.setContentsMargins(left, 18, right, 12)
        self._bottom_layout.setContentsMargins(left, 4, right, 16)
        empty_layout = self.empty_state.layout()
        if empty_layout is not None:
            margins = empty_layout.contentsMargins()
            empty_layout.setContentsMargins(left, margins.top(), right, margins.bottom())
        for key, chrome in self._aux_chrome.items():
            chrome["row"].setContentsMargins(left, 0, right, 0)
            if key == PAGE_SETTINGS:
                continue
            chrome["layout"].setContentsMargins(left, 12, right, 16)
        self._sync_bubble_widths()
        # A2：宽度一变，空态欢迎块要重新度量（提示行会换行），栈页上限跟着重算。

    # ---- 视觉 timer（辅助页显示时为 0）-----------------------------------
    def _visual_timers(self) -> list:
        """装饰性视觉 timer：会话行的活动标记 + 步骤节点的脉冲（业务节流不在内）。"""
        timers = []
        spin = getattr(self, "_spin_timer", None)
        if spin is not None:
            timers.append(spin)
        for bubble in self._bubbles:
            steps = getattr(bubble, "steps", None)
            timer = getattr(steps, "_pulse_timer", None)
            if timer is not None:
                timers.append(timer)
        return timers

    def _pause_visual_timers(self) -> None:
        """辅助页接管主区：装饰性动画没有观众，一枚都不许继续走。"""
        self._visual_paused = True
        for timer in self._visual_timers():
            if timer.isActive():
                timer.stop()

    def _resume_visual_timers(self) -> None:
        """回到对话页：按**真状态**重算（该转的接着转，结束的不许再起来）。"""
        self._visual_paused = False
        self._sync_spin_timer()
        for bubble in self._bubbles:
            steps = getattr(bubble, "steps", None)
            sync = getattr(steps, "_sync_pulse", None)
            if callable(sync):
                sync()

    def _enforce_visual_pause(self) -> None:
        """后台播报到达时再压一次：新到的步骤会把脉冲点起来，辅助页里要立刻按回去。"""
        if self._visual_paused:
            self._pause_visual_timers()

    # ---- 细头那颗工作区按钮与它的浮层 ------------------------------------
    def live_harness_workspace(self) -> str:
        """既有 Harness 实例此刻真正在用的执行根（取不到就是空串）。

        只读 `lane._assistant.workspace`，**不碰** `lane.assistant`：后者是懒建的属性，
        顶栏重画去碰它就会为一行事实起服务、spawn 进程、探针端点——用户只是想让那行
        字对上。没有 lane / 实例还没建 / 字段读不到，一律空串，交给 `workspace_facts`
        走 `_resolve_exec_root` 那条旧路。
        """
        try:
            lane = getattr(self, "_harness_lane", None)
            assistant = getattr(lane, "_assistant", None)
            return str(getattr(assistant, "workspace", "") or "")
        except Exception:  # noqa: BLE001 - 读不到 = 没有 live 根（退回旧读法，不猜）
            return ""

    def workspace_facts_now(self):
        """这一格此刻该信的工作区事实（顶栏与「保存工作区」共用**同一份**）。

        两条路径各判一次就会互相打脸（顶栏说已切换、浮层说重启后生效）：判断"执行在
        哪个根上"只能有一份，这里把它收成一处。
        """
        return turn_mod.workspace_facts(
            self.config, harness_workspace=self.live_harness_workspace() or None)

    def workspace_path_text(self) -> str:
        """工作区浮层里那行可复制文本（没有写权限时是那句真话）。"""
        return self.workspace_path_edit.text() if hasattr(
            self, "workspace_path_edit") else ""

    def workspace_fact_text(self) -> str:
        """位置下面那句事实（写根 / 执行根 / 可读根 / 重启后生效）。"""
        return self.workspace_fact_label.text() if hasattr(
            self, "workspace_fact_label") else ""

    def _sync_workspace_row(self, facts) -> None:
        """工作区那一格与浮层此刻该显示什么（事实在 `status_facts`，这里只上屏）。

        哪个控件拿哪段字、什么时候藏、路径行要不要撑宽：`status_facts.workspace_row`
        一处决定。这里只把那个控件的字体度量交出去（排版宽度归控件，事实层不碰字体）。
        """
        edit = getattr(self, "workspace_path_edit", None)
        fact = getattr(self, "workspace_fact_label", None)
        if edit is None or fact is None:
            return
        row = status_facts_mod.workspace_row(
            self.config, facts=facts,
            advance=edit.fontMetrics().horizontalAdvance(
                str(getattr(facts, "write_root", "") or "")))
        row.apply_to(edit=edit, fact=fact,
                     button=getattr(self, "workspace_button", None))

    def _on_settings_unsaved(self, dirty: bool) -> None:
        """设置页报告"还有没有未保存的改动"：侧栏那颗设置入口上挂个看得见的标记。"""
        sidebar = getattr(self, "sidebar", None)
        if sidebar is None:
            return
        sidebar.set_settings_unsaved(
            bool(dirty), label=SETTINGS_LABEL, tip=SETTINGS_TIP,
            dirty_label=UNSAVED_SETTINGS_LABEL, dirty_tip=UNSAVED_SETTINGS_TIP)

    def _sync_settings_flag(self) -> bool:
        """对齐侧栏那颗「设置」上的未保存标记，返回此刻是否有草稿。

        设置页是**按需**建的，所以"上一次关窗留下的草稿"要在没有那一页时也能报出来——
        不然用户重开助手看到的还是干干净净的「设置」，那条草稿就等于悄悄藏起来了。

        启动第二刀：`pet.assistant.settings` 会连带 `pet.settings_widgets` /
        `pet.context_menus.*` / `pet.harness_launcher` 一整串，实测约 180 ms——而这里
        要的只是「暂存里有没有这一份草稿」。暂存注册表（`_UNSETTLED_DRAFTS`）**就住在
        那个模块里**，唯一的写入方是那个模块的抽屉（`stash_draft`），所以：模块没被
        import 过 = 本次运行还没有任何抽屉 = 暂存必然为空，结论与调
        `has_stashed_draft()` 逐位一致（`sys.modules` 就是"有没有那个注册表"的真源）。
        抽屉建过之后模块就在了，下面的分支照旧走真函数。
        """
        drawer = getattr(self, "settings_drawer", None)
        if drawer is not None:
            dirty = bool(drawer.is_dirty())
        elif "pet.assistant.settings" not in sys.modules:
            dirty = False
        else:
            from .settings import has_stashed_draft

            dirty = has_stashed_draft(self.config)
        self._on_settings_unsaved(dirty)
        return dirty

    # ------------------------------------------------------------ 浮层与窗口
    def _layout_floating(self) -> None:
        """摆一次**窗口浮层**（最小化/关闭、resize 提示）。

        整页接管之后已经没有覆盖层要手摆了：普通对话、滚动、流式增量都回到布局管理器，
        这里只在 resize / 进页 / 返回时各调一次。
        """
        shell = getattr(self, "shell", None)
        if shell is None:
            return
        controls = getattr(self, "window_controls", None)
        if controls is not None:
            controls.move(shell.width() - controls.width() - 14,
                          max(4, (HEADER_HEIGHT - controls.height()) // 2))
        grip = getattr(self, "resize_grip", None)
        if grip is not None:
            grip.move(shell.width() - grip.width() - 8,
                      shell.height() - grip.height() - 8)
        self._raise_floating()

    def _raise_floating(self) -> None:
        """窗口按钮与 resize 提示永远压在最上层（任何一页都盖不住它们）。"""
        for widget in (getattr(self, "window_controls", None),
                       getattr(self, "resize_grip", None)):
            if widget is not None:
                widget.raise_()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        # 侧栏宽度按窗口宽度取 208 / 200；它一变主区可用宽度就变，所以先收侧栏再算轴。
        self._sync_sidebar_width()
        # 宽度变了：内容轴与窗口浮层各算一次（不挂在滚动/重绘路径上）
        self._apply_axis()
        # `_apply_axis` 只在轴变了才干活；输入区的位置还依赖这一档的实际可用宽度，
        # 所以尺寸一变就再对一次（幂等：值没变不发布局请求）。
        self._layout_floating()
        # C2：候选面板是浮层（不在布局里），窗口一变就得重新贴一次输入框上方
        self._refit_slash_palette()
        # 决策区（审批/提问/ask/写确认）的可用高度按**这一档**的实际几何重算：
        # 三张卡同时在场且窗口矮时由它自己内部滚动，不压卡、不挤消息区、不改窗口。
        self._sync_decision_dock_budget()

    def _sync_decision_dock_budget(self) -> None:
        """窗口/输入区换高后按当前预算重排决策区（超出部分由它内部滚动，不压卡）。"""
        dock = getattr(self, "decision_dock", None)
        if dock is not None:
            dock.refresh_height()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        # Esc 先关菜单（QMenu 自己吃掉），再把当前辅助页退回对话；对话页保持原语义。
        if event.key() == Qt.Key.Key_Escape and self.current_page() != PAGE_CONVERSATION:
            self.back_to_conversation()
            event.accept()
            return
        super().keyPressEvent(event)

    # ------------------------------------------------------------ 细头标题与入口
    def _sync_header_actions(self) -> None:
        """侧栏的「新对话」忙时禁用并**说明原因**；设置/任务记录忙时保持可用。"""
        rail = getattr(self, "sidebar", None)
        if rail is None:
            return
        rail.sync_new_session(
            busy=bool(self._busy),
            reason=BUSY_NEW_SESSION_REASON if self._busy else "",
            tip=NEW_SESSION_TIP)

    def _sync_sidebar_width(self) -> None:
        """侧栏宽度跟着窗口走（208 / 窄端 200），并让主区重新量一次内容轴。"""
        rail = getattr(self, "sidebar", None)
        if rail is None:
            return
        if rail.apply_width(self.width()) != getattr(self, "_rail_width", None):
            self._rail_width = rail.width()
            # 侧栏变宽/变窄会让主区换一个可用宽度：内容轴必须当场重算，否则气泡要等到
            # 下一次 resize 才回到正确的列宽（`_apply_axis` 自己会短路重复值）。
            self._axis_value = None
            self._apply_axis()

    def new_session_disabled_reason(self) -> str:
        """「新对话」为什么点不动（空串 = 现在点得动）。"""
        if not self._busy:
            return ""
        return BUSY_NEW_SESSION_REASON

    def _elide_header_title(self) -> None:
        """细头标题：有名字就按可用宽度省略成一行，没名字就把文字写空（`chrome.fit_header_title`）。"""
        fit_header_title(self)

    def _on_settings_saved(self) -> None:
        """设置保存后刷新顶部摘要（权限/模型可能都变了），并通知别的助手面板。

        本窗口那次 `refresh_status()` 与"配置发布后统一通知"是同一件事：别的窗口/别的
        桌宠的助手面板也读同一份配置，它们的顶部事实同样要跟上（复审 P1-2）。只刷状态，
        不碰任何面板的设置抽屉（未保存的草稿不许被吞）。
        """
        self.refresh_status()
        live_panels.refresh_all()

    def open_exec_status(self) -> None:
        """「可用配方与执行状态」：只读（复用 AI 侧那个对话框，不新造）。"""
        from ..chat.exec_status_dialog import ExecStatusDialog

        dialog = ExecStatusDialog(self.config, parent=self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.show()
        return dialog

    def open_agent_timeline(self) -> None:
        """「任务记录」的独立窗口版（与抽屉同源：只要 assistant 的条目）。"""
        from ..chat.agent_timeline_dialog import AgentTimelineDialog

        dialog = AgentTimelineDialog(
            self.config.dir,
            getattr(self.config, "instance_id", "") or "",
            session_view.character_id(),
            parent=self,
            # 严格归属：助手不继承角色的匿名老审计行（见 `agent_timeline.load_day`）。
            strict_ownership=True,
        )
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.show()
        return dialog

    # ------------------------------------------------------------ 输入
    def set_input_text(self, text: str) -> None:
        self.input.setPlainText(str(text or ""))

    def input_text(self) -> str:
        return self.input.toPlainText()

    def _set_composer_cursor(self, position) -> None:
        """把光标放到指定位置（夹进当前文字的范围内）。

        `setPlainText` 会把光标打回行首，所以"把字还回输入区"之后要单独补这一步，
        否则用户接着打字的落点就跑到开头去了（B1b：草稿连光标一起存/一起还）。
        """
        try:
            target = int(position)
        except (TypeError, ValueError):
            target = 0
        cursor = self.input.textCursor()
        cursor.setPosition(max(0, min(target, len(self.input_text()))))
        self.input.setTextCursor(cursor)

    def _sync_composer_height(self) -> None:
        """输入框随内容自然增高到上限；超过上限后在框内滚动。

        用 `QFontMetrics.boundingRect` 按**当前视口宽度**量自动换行后的高度，
        所以长段文字即使没有手打换行也会撑高。量的是**屏幕上那份**（折叠粘贴只算它那
        一行，见 `chat/paste_fold.py`），且只量前 4000 字符：超过上限就是上限。
        """
        composer = getattr(self, "composer", None)
        if composer is None:
            return
        text = self.input.display_text()[:_COMPOSER_MEASURE_CHARS] or " "
        width = max(80, self.input.viewport().width() - 6)
        rect = self.input.fontMetrics().boundingRect(
            QRect(0, 0, width, 10000),
            int(Qt.TextFlag.TextWordWrap | Qt.TextFlag.TextExpandTabs),
            text)
        height = max(1, rect.height()) + 20
        height = max(theme.COMPOSER_HEIGHT, min(theme.COMPOSER_MAX_HEIGHT, height))
        if composer.height() != height:
            composer.setFixedHeight(height)

    # ------------------------------------------------------------ 附件
    @property
    def attachment_paths(self) -> list:
        """输入区现在挂着的附件路径（真值在托盘里，这里只读）。"""
        return self.attachments.attachment_paths

    def choose_attachments(self) -> None:
        """明确的文件入口；拖放和 Ctrl+V 仍然照旧可用。

        过滤串来自 `pet.chat.attachments.dialog_filter()`——**与接受面同一份清单**：
        这里再抄一遍字面量，用户迟早会遇到"选择器里看不到 xlsx，拖进来却能收"。

        台账 F2：这个模型声明了「不能看图」时，图片那一档**不进选择器**，并在回来那一刻
        就说清原因与下一步——不是等发出去之后再解释。
        """
        gate = self.attachments.image_gate()
        paths, _selected = QFileDialog.getOpenFileNames(
            self,
            "选择附件",
            "",
            gate.filter_for(attachments_mod.dialog_filter()),
        )
        if not gate.images_allowed:
            self._flash_attachment_notice(gate.picker_notice)
        if paths:
            self.add_attachments(paths)

    def add_attachments(self, paths) -> list:
        """加附件（与聊天窗同名同义）：返回真正被接收的路径。"""
        return self.attachments.add_attachments(paths)

    def _set_drop_active(self, active: bool) -> None:
        """拖放进入时给输入区一个明确的可投放状态（不是静默接受）。

        A2：空闲时状态行整行收起（不再常驻「就绪」），所以这句提示要自己把行与小圆点
        显出来；离开时按**进来之前的真实样子**收回去。拖放期间如果回合事实已经变了
        （`_set_state` 写过新文案），就不拿旧文案把新事实盖回去。
        """
        active = bool(active)
        self.composer.setProperty("dropActive", active)
        style = self.composer.style()
        if style is not None:
            style.unpolish(self.composer)
            style.polish(self.composer)
        self.composer.update()
        if active:
            if self._drop_restore_state is None:
                self._drop_restore_state = (self.state_label.text(),
                                            not self.state_label.isHidden())
            self.state_label.setText(DROP_HINT)
            self.state_label.show()
            self.status_dot.show()
        elif self._drop_restore_state is not None:
            text, visible = self._drop_restore_state
            # 拖放期间如果回合状态已经变了，就不拿旧文案把新事实盖回去。
            if self.state_label.text() == DROP_HINT:
                self.state_label.setText(text)
                self.state_label.setVisible(visible)
                self.status_dot.setVisible(visible)
            self._drop_restore_state = None

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt API
        """面板级投放：本地文件或位图才算我们接得住的东西。"""
        if self.attachments.accepts_mime(event.mimeData()):
            self._set_drop_active(True)
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self.dragEnterEvent(event)

    def dragLeaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._set_drop_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._set_drop_active(False)
        if self.attachments.drop_mime(event.mimeData()):
            event.acceptProposedAction()
            return
        # 网页链接/纯文本：不硬造成附件，交回 Qt（与聊天窗既有的落空口径一致）
        super().dropEvent(event)

    def input_enabled(self) -> bool:
        """现在还能不能打字。**忙的时候也能**（K6A）：忙时按发送键 = 插话。"""
        return self.input.isEnabled()

    def send_enabled(self) -> bool:
        """发送键是不是活的：只看有没有内容（忙时它是插话入口，照样可用）。"""
        return self.send_button.isEnabled()

    def _sync_send_enabled(self) -> None:
        # 只有附件没有文字也能发（与聊天窗同一条口径）；忙时不清空、不禁用（K6A）
        # 没连上模型时整格**如实**（`chrome.apply_model_gate`）：这一步发不出去，就不摆邀请。
        self.send_button.setEnabled(
            apply_model_gate(self)
            and (bool(self.input_text().strip()) or bool(self.attachment_paths)))
        cards_mod.sync_composer_hint(self, self._busy)

    def _set_busy(self, busy: bool) -> None:
        # 写盘屏障独立于生成 busy：界面不被慢写卡住；has_live_work 与自动释放
        # 仍会等屏障完成，失败时保留窗口。新回合/新会话由各自的 turn_id 隔离。
        changed = self._busy != bool(busy)
        self._busy = bool(busy)
        # K6A：运行态**同时**留着发送键——它是"插一句话进这一轮"的入口；停止键另占一格。
        self.stop_button.setVisible(self._busy)
        self.send_button.setVisible(True)
        # W9-UX §4：忙时 Enter 走用户选的那一档（出厂 = **排队**），Ctrl+Enter 走另一档；
        # 两档的措辞与输入区占位符同一个出处，两句由 `_sync_send_enabled` 那一拍成对写
        # （`cards.sync_composer_hint`）——这里不再单独写一次悬停说明，否则又变成两个写口。
        self.send_button.setAccessibleName("发送")
        # K6B2：关闭键的文案必须说清"关掉之后这一轮会怎样"（忙时是继续跑完，不是结束）。
        self.close_button.setToolTip(
            "关闭窗口（这一轮会继续跑完，重开还在）" if self._busy
            else "关闭并释放窗口")
        self._sync_send_enabled()
        # 顶栏「新对话」忙时禁用并说明原因；辅助页那一行（仍在运行 · 返回对话）跟着出现
        self._sync_header_actions()
        self._sync_aux_busy()
        # 在跑的那一行要立刻出现/收掉活动标记（删除键同时消失/回来）
        if changed:
            self.refresh_sessions()
        if changed and not self._busy:
            # W9-UX：这一轮收口了 → 把队列里的第一条推出去（**先于**下面那次"终态后释放"：
            # 队列里还有话要发时，窗口不能被当成空闲关掉）。
            self._queue_after_turn()
            # K6B2：隐藏中的回合走到终态之后，才允许排一次"终态后释放"。
            # 用 singleShot 推到本帧末尾：此刻迟到 follow-up 的决定已经做完，
            # 回复/补充/work_record/journal 也都落盘了。
            QTimer.singleShot(0, self, self._maybe_schedule_deferred_release)
            # A6：忙时欠下的那次恢复扫描在收口之后补上（写盘屏障还没清空时它会自己让路，
            # 由 `_poll_delivery_barrier` / `_fail_delivery_barrier` 再叫一次）。
            self._maybe_refresh_recovery()
            # P1-2：这一轮里助手可能刚用 `submit_plan` 交了计划——收口时按磁盘重算一次
            # 态标与计划卡（两个都是"读盘即真相"，这里只把刷新时机钉在回合终态：
            # 生成中途弹卡会让用户一边看流式正文一边点批准，那是没有意义的时机）。
            self._refresh_plan_ui()
            # P0-3：批准发生在这一轮还在跑的时候，派发就排在收口的尾巴上（推到本帧末尾：
            # 此刻迟到补充的 follow-up 决定已经做完，不会再和它抢同一个回合槽）。
            if self._pending_plan_start is not None:
                QTimer.singleShot(0, self, self._start_pending_plan)
            # ask_user：**票跟着回合走**。终态到了还在等回答的（理论上不会，但失败/
            # 取消路径上可能），一律关门并摘卡——屏幕上不许留一张对着死回合的卡。
            self._close_ask_surface('这一轮已经结束了')
            self._ask_bridge = None
            # 写授权：回合都结束了，还在等的写确认一律取消（等待方拿到"不允许"，
            # 屏幕上也不许留一张对着死回合、还能点"允许"的卡）。
            self._close_write_surface('这一轮已经结束了')
            self._write_bridge = None

    # ------------------------------------------------------------ 空态
    def empty_state_visible(self) -> bool:
        """消息区现在显示的是空态（欢迎面）吗。"""
        return self.conversation_stack.currentWidget() is self.empty_page

    def has_write_confirm(self) -> bool:
        """是不是摆着一条**还在等回答**的写确认条（页内形态，不是窗口）。

        2026-11-21 起它站在底部决策宿主里（不再进消息流），但"它在等"这件事仍然算
        "有内容"：被欢迎面盖住就等于"工具在那边等回答、用户屏幕上什么都没有"。
        两处都扫：宿主的槽位（现役）与会话区（历史挂载点，兼容旧调用）。
        """
        candidates = []
        dock = getattr(self, "decision_dock", None)
        if dock is not None:
            candidates.extend(dock.cards("write-confirm"))
        for index in range(self.conversation_layout.count()):
            item = self.conversation_layout.itemAt(index)
            widget = item.widget() if item is not None else None
            if widget is not None:
                candidates.append(widget)
        for widget in candidates:
            if isinstance(widget, write_confirm_mod.WriteConfirmStrip) and widget.is_open():
                return True
        return False

    def _sync_empty_state(self) -> None:
        """有消息就看消息区，没消息就看欢迎面；同时把输入区挪到该在的位置。

        P1-2：计划卡也算"有内容"——一条消息都还没有、但磁盘上有一份等批准的计划时
        （重开面板的常见情形），卡必须看得见，不能被欢迎面盖住。
        `ask_user` 的问题卡同理：它是"这一轮在等你"的唯一证据，一旦被欢迎面盖住，
        用户就只看到窗口一片空白、而工具在那边等着。
        """
        has_content = (bool(self._bubbles) or self.recovery_card is not None
                       or self._plan_card is not None or self._ask_card is not None
                       or self.has_write_confirm()
                       or harness_lane_mod.has_history_pager(self))
        self.conversation_stack.setCurrentWidget(
            self.conversation if has_content else self.empty_page)
        self._sync_header_title()

    def suggestion_texts(self) -> list[str]:
        return self.empty_state.suggestion_texts()

    def pick_suggestion(self, text: str) -> None:
        """点一条意图行：**只填进输入框并聚焦**，绝不替用户按发送。"""
        self.set_input_text(str(text))
        self.input.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_suggestion(self, text: str) -> None:
        self.pick_suggestion(text)

    # ------------------------------------------------------------ 会话
    def _current_session_id(self) -> str:
        return str(getattr(self.session, "session_id", "") or "")

    def current_session_id(self) -> str:
        """当前打开的会话 id（对外只读）。

        B4 的回跳路径要**核对**这件事：`select_session` 在面板忙时直接早退、会话
        读不到时也早退，两种都不报错——调用方（`entry.reveal_session`）必须能问
        "现在到底是哪条会话"，才不至于把"没有切换"当成切过去了。
        """
        return self._current_session_id()

    def header_title(self) -> str:
        """细头那一行：只写**用户给这条会话起的名字**（没起过就整行留空）。

        空态写过「工作台」→「新对话」→「未开始」：前两个与侧栏那颗按钮撞字，第三个读起来
        像项目管理状态 ⇒ 空会话不写名字（只把文字写空，标题位不动，见
        `chrome.fit_header_title`）。

        2026-11-01 ops5.5 复审尾巴：① 辅助页（设置 / 任务记录）上**没有**"我在哪个会话里"
        这个答案，细头就不写标题——否则一条会话名压在「任务记录」页头之上，读起来像这份
        记录属于那个任务，而同为辅助页的设置页又什么都没有，同一种页两种语义；② 返回完整
        原文，28 字硬截撤掉（省略只由 `chrome.fit_header_title` 按真实宽度做一次）。

        2026-11-11 D3.3 第 6 条（评审第三节 6）：**不再复述用户首句**——没有自定义标题时
        标题退回"首条用户消息"，细头一截就成了残句，还与下面那条气泡逐字重复；"我在哪条
        会话里"由常驻侧栏的高亮回答。所以只写用户自己起的名字，其余一律空串。
        """
        if self._current_page != PAGE_CONVERSATION:
            return ""
        if self._bubbles:
            return str(getattr(self.session, "custom_title", "") or "").strip()
        return ""

    def _sync_header_title(self) -> None:
        if not hasattr(self, "title_label"):
            return
        self._header_title_text = self.header_title()
        self._elide_header_title()

    def session_title(self) -> str:
        """当前会话标题（自定义标题 → 首条用户消息 → 「新对话」），**不截断**。

        2026-11-11 D3.3 起**细头不再用它**（细头只写自定义标题，见 `header_title`）：
        这里的"首条用户消息"回退只服务会话列表与 tooltip；列表另有 `TITLE_CHARS` 上限。
        """
        custom = str(getattr(self.session, "custom_title", "") or "").strip()
        if custom:
            return custom
        for message in session_view.visible_messages(self.config, self.session):
            if message.role == ROLE_USER:
                first = str(message.content or "").strip().splitlines()
                if first and first[0].strip():
                    return first[0].strip()
        return "新对话"

    # ---- 列表：读盘 / 过滤 / 空态 ----------------------------------------
    def _session_title(self, meta) -> str:
        return (meta.custom_title or meta.preview or "新对话")[:TITLE_CHARS]

    def session_query(self) -> str:
        """搜索框里的原始文本（空 = 不过滤）。"""
        return self.session_search.text() if hasattr(self, "session_search") else ""

    def _query_key(self) -> str:
        return self.session_query().strip().casefold()

    @staticmethod
    def _session_haystack(meta) -> str:
        """一条会话能被我搜到的文本：标题 + 首条用户消息（sidecar 的 `preview`）。

        `preview` 就是「第一条非空 user 消息」的原文（`_meta_from_session`），所以
        搜索不必为了首条消息去反序列化任何消息体。
        """
        return "\n".join(part for part in (
            str(meta.custom_title or ""), str(meta.preview or ""), "新对话") if part)

    def _visible_session_metas(self) -> list:
        key = self._query_key()
        if not key:
            return list(self._session_metas)
        return [meta for meta in self._session_metas if key in self._session_haystack(meta).casefold()]

    def refresh_sessions(self) -> None:
        """重新读盘并重建列表（改名/删除/落盘之后都走这里）。"""
        self._close_session_rename()
        self._session_metas = list(session_view.list_meta(self.config))
        lane = harness_lane_mod.lane_for(self)   # R2：Harness 会话进同一个列表（只读索引）
        if lane is not None:
            self._session_metas.extend(lane.session_metas())
        self._rebuild_session_rows()

    def _rebuild_session_rows(self) -> None:
        """只用内存里的元信息快照重建行（搜索输入走这条，不重复读盘）。

        分组（§3 侧轨）：按「今天 / 更早」插入组头行——**只有两组都在时**才插，
        只有一组时那两个字只是多一层壳。搜索时改为在 `recent_label` 说「找到 N 条」，
        此时不摆组头（结果不是按时间读的）。
        """
        metas = self._visible_session_metas()
        current = self._current_session_id()
        running = self._running_session_id()
        groups = self._group_sessions(metas) if not self._query_key() else []
        show_headers = len(groups) > 1
        self.session_list.blockSignals(True)
        try:
            # 整表清空不用 clear()：QListModel::clear() 是「beginResetModel + C++ 侧
            # 逐个 delete item + endResetModel」，删 Python 包装过的 item 时在本仓留有
            # 同一线原生崩溃实录；takeItem 把所有权随取随行交回 Python 同步回收（尾部摘，O(1)/步）。
            for row in range(self.session_list.count() - 1, -1, -1):
                self.session_list.takeItem(row)
            row = 0
            if show_headers:
                for name, members in groups:
                    header = QListWidgetItem(name)
                    header.setData(GROUP_ROLE, name)
                    # 组头点一下就切到那个工作区：路径从**成员**身上取（组名是显示名，
                    # 可能被消歧成「父目录/名」、空工作区会并成「其他对话」）。
                    header.setData(
                        GROUP_PATH_ROLE,
                        str(getattr(members[0], "workspace", "") or "").strip())
                    header.setFlags(Qt.ItemFlag.NoItemFlags)
                    self.session_list.addItem(header)
                    row += 1
                    for meta in members:
                        self._add_session_item(meta, row, current=current, running=running)
                        row += 1
            else:
                for meta in metas:
                    self._add_session_item(meta, row, current=current, running=running)
                    row += 1
        finally:
            self.session_list.blockSignals(False)
        self._track_rail_hover(None)
        # 列表让位给正文结果（只有**查询非空且列表一条都没有**时）：两块竖直并排在
        # 同一页里，空的那一半白占半屏、还把结果挤到页面下沿（真实截图自审发现）。
        # 没有查询时列表恒在场——空态的「还没有会话」仍由它自己说。
        self.session_list.setVisible(bool(metas) or not self._query_key())
        self._sync_list_height(len(metas))
        self._sync_rail_empty(bool(metas))
        self._sync_search_count(len(metas))
        self._sync_spin_timer()
        self._sync_header_title()

    def _sync_list_height(self, rows: int) -> None:
        """查询非空时把列表高度**收到内容高度**：它和正文结果同屏，白占半屏就是
        一段谁也说不出理由的空白（真实截图自审发现：一条标题命中 + 两条正文命中时，
        列表占掉上半页、结果被推到页面下沿）。

        没有查询时不受任何限制（`_UNBOUNDED_HEIGHT`）：那一屏的列表本来就要吃满。
        """
        if not self._query_key():
            self.session_list.setMaximumHeight(_UNBOUNDED_HEIGHT)
            return
        hint = int(self.session_list.sizeHintForRow(0)) if rows else 0
        if rows <= 0 or hint <= 0:
            self.session_list.setMaximumHeight(_UNBOUNDED_HEIGHT)
            return
        self.session_list.setMaximumHeight(hint * int(rows) + 4)

    def _add_session_item(self, meta, row: int, *, current: str, running: str) -> None:
        item = QListWidgetItem(self._session_title(meta))
        item.setData(Qt.ItemDataRole.UserRole, meta.session_id)
        item.setData(TIME_ROLE, format_relative_time(meta.updated_at))
        item.setData(BUSY_ROLE, meta.session_id == running)
        item.setToolTip(rail_row_tip(item))   # B2：那一格不再画时间，时间与完整标题进提示
        self.session_list.addItem(item)
        if meta.session_id == current:
            self.session_list.setCurrentRow(row)

    def _current_workspace_path(self) -> str:
        facts = self.workspace_facts_now()
        return str(facts.write_root if facts.writable else (facts.exec_root or ""))

    def _group_sessions(self, metas) -> list[tuple[str, list]]:
        """有工作区信息时按工作区分区，否则退回「今天 → 更早」。"""
        return group_sessions_for_rail(metas, current_workspace=self._current_workspace_path())

    def _sync_search_count(self, count: int) -> None:
        """搜索非空时把命中条数写在列表上方；清空搜索就把这一行收掉。

        **列表一条都没有时不显示这一行**：查询非空时正文结果区就在下面，两行摆在一起
        读起来像两句互相打脸的结论（"找到 0 条" / "正文命中 1 条"）。文字仍然照旧写
        进去——查询、读屏与用例都还能拿到它，收起来的只是"重复的那一行"。
        """
        if not hasattr(self, "recent_label"):
            return
        if not self._query_key():
            self.recent_label.setText("")
            self.recent_label.hide()
            return
        self.recent_label.setText(f"找到 {count} 条")
        self.recent_label.setVisible(not (count == 0 and bool(self._query_key())))

    def _sync_rail_empty(self, has_rows: bool) -> None:
        if not hasattr(self, "rail_empty"):
            return
        if has_rows:
            self.rail_empty.hide()
            return
        self.rail_empty.setText("没有找到会话" if self._query_key() else "还没有会话")
        self.rail_empty.show()

    def _running_session_id(self) -> str:
        """正在跑的那条会话（只有当前会话会跑回合；空闲时为空的）。"""
        return self._current_session_id() if self._busy else ""

    def _row_of_session(self, session_id: str) -> int:
        for row in range(self.session_list.count()):
            item = self.session_list.item(row)
            if item is not None and str(item.data(Qt.ItemDataRole.UserRole) or "") == session_id:
                return row
        return -1

    def _row_rect(self, row: int) -> QRect:
        item = self.session_list.item(row)
        if item is None:
            return QRect()
        return self.session_list.visualItemRect(item)

    def _on_session_row_changed(self, row: int) -> None:
        if row < 0:
            return
        item = self.session_list.item(row)
        if item is None:
            return
        session_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not session_id or session_id == self._current_session_id():
            return
        self.select_session(session_id)

    def select_session(self, session_id: str) -> None:
        if self._busy:
            return
        lane = getattr(self, "_harness_lane", None)   # R2：Harness 会话只读打开（同一投影）
        if lane is not None and lane.open_if_owned(session_id):
            return
        session = self.store.load(session_id, session_view.character_id())
        if session is None:
            return
        # Astra P1：附件还在后台准备时切走 = 那一句的**收件人已经没了**。取消在途的
        # 准备（等待方立刻收手、结果按 stale 丢掉），位置在 `_stash_draft` 之前：
        # 这一句的正文与附件要先按**原会话**存成草稿，再换 `self.session`。
        self._cancel_attachment_prepare(PREPARE_CONTEXT_SWITCHED)
        # B1b 时机 1：**切走之前**先存当前会话的输入区。位置在 `self.session = session`
        # 之前——`_stash_draft` 认的是 `self.session`，换过之后就写到下一条会话去了。
        self._stash_draft()
        self.session = session
        self._load_session()
        self.refresh_sessions()
        # 侧栏里选中一条就回到对话看它（侧栏不切页，但主区可能停在辅助页上）。
        # 不还原旧现场——滚动与草稿已经是**这条会话**自己的了。
        self.back_to_conversation(restore=False)

    def new_session(self) -> None:
        if self._busy:
            return
        # Astra P1：与 `select_session` 同一条纪律（新建会话也是切走）。
        self._cancel_attachment_prepare(PREPARE_CONTEXT_SWITCHED)
        # B1b 时机 2：新建会话也是"切走"——同样在换 `self.session` 之前存。
        self._stash_draft()
        self.session = self._unwritten_session()
        self._load_session()
        self.refresh_sessions()
        self.back_to_conversation(restore=False)
        # ops5.5 终审 P1：这颗按钮是**鼠标点**出来的（键盘 Ctrl+N 也走这里）——焦点留在
        # 按钮上时用户接着打字一个字都进不了输入框，而按钮又正顶着 `:focus` 的描边，
        # 看着像"选中了一个东西"。新建会话的落点永远是输入框。
        self.input.setFocus(Qt.FocusReason.OtherFocusReason)

    # ---- 搜索 ------------------------------------------------------------
    def _on_session_query_changed(self, _text: str) -> None:
        """搜索：**先**过滤列表（同步、零成本），**再**把全文查询交给 worker。

        两件事是分开的，理由写在 `_build_history_page` 那一段：标题/首条消息命中是
        免费的，正文命中要等一次可取消的后台查询。旧行为（只用标题过滤）一个字没改
        ——`_rebuild_session_rows()` 照旧在同一个位置被调。
        """
        self._rebuild_session_rows()
        self._start_session_search(self.session_query())

    def search_results(self):
        """全文检索结果区（只读：测试、探针与截图脚本读它）。"""
        return getattr(self, "fulltext_results", None)

    def search_report(self):
        """最近一次**完整**的检索报告（None = 还没有过；取消/失败都不留半张表）。"""
        return self._search_report

    def search_controller(self):
        """检索控制器（懒建；还没搜过就是 None——"没有查询 = 没有 worker"）。"""
        return self._search_controller

    def set_session_searcher(self, searcher) -> None:
        """注入一个检索器（测试与探针的接缝：生产路径由 `_session_searcher_for_use` 建）。"""
        self._session_searcher = searcher

    def _session_searcher_for_use(self):
        """本面板**唯一**的检索器（懒建；每次重建 = 每次付一遍冷态解析）。

        角色档（排序第 5 级）在这里注入：`cards.py` 那两个角色常量是唯一来源，
        内核不写字符串（它必须 import 零 Qt）。
        """
        if self._session_searcher is None:
            self._session_searcher = session_search_mod.SessionSearcher.for_config(
                self.config,
                role_priority={ROLE_USER: 3, ROLE_ASSISTANT: 2},
            )
        return self._session_searcher

    def _ensure_search_controller(self):
        if self._search_controller is None:
            self._search_controller = search_ui_mod.SessionSearchController(
                self._session_searcher_for_use, self)
            self._search_controller.ready.connect(self._on_search_ready)
            self._search_controller.failed.connect(self._on_search_failed)
            # 冷态成本（解析会话正文）先付在 worker 上：第一次查询就只剩热态开销。
            self._search_controller.warm()
        return self._search_controller

    def _start_session_search(self, text) -> None:
        """查询非空 → 起一次（去抖 + 可取消）；空 → 取消在途查询并收起结果区。"""
        results = self.search_results()
        if results is None:
            return
        if not str(text or "").strip():
            controller = self._search_controller
            if controller is not None:
                controller.cancel()      # 取消不发布任何结果
            self._search_report = None
            results.clear_results()
            return
        self._ensure_search_controller().query(str(text))
        results.show_searching()

    def _on_search_ready(self, report) -> None:
        """一份**完整**报告到了（GUI 线程；迟到结果已经被控制器按令牌丢掉）。"""
        self._search_report = report
        results = self.search_results()
        if results is None:
            return
        results.apply_report(
            report, titles_matched=bool(self._visible_session_metas()))
        # 结果区换了内容，那行「找到 N 条」也要按同一份事实重算一次
        self._sync_search_count(len(self._visible_session_metas()))

    def _on_search_failed(self, text: str) -> None:
        """失败：一句人话（带异常类型名）。面板照常可用，列表照旧按标题过滤。"""
        self._search_report = None
        results = self.search_results()
        if results is None:
            return
        results.show_error(text)
        self._sync_search_count(len(self._visible_session_metas()))

    def _on_search_hit_activated(self, session_id: str, message_index: int) -> None:
        self.open_search_hit(session_id, message_index)

    def open_search_hit(self, session_id: str, message_index: int = 0) -> bool:
        """打开一条命中所在的会话（并尽量把那条消息滚进视野）。

        返回**是否真的切过去了**：`select_session` 在忙时/会话不在时静默早退，所以这里
        必须自己核对 `current_session_id()`——不许把"没有切换"报成"打开了"。
        """
        target = str(session_id or "")
        if not target:
            return False
        if target != self._current_session_id():
            self.select_session(target)
        if self._current_session_id() != target:
            return False
        self._reveal_message(int(message_index or 0))
        return True

    def _reveal_message(self, index: int) -> None:
        """把第 N 条消息滚到视野里（实现在 `pet/assistant/reveal.py`）。

        会话格与落盘消息**一一对应**（`_load_session` 每条消息建一格），所以序号直接
        可用。定位要跟着布局结算反复重算（一次算在中间态上就会停在视口外），那套时序
        归 `reveal.MessageReveal`；这里只把当前气泡表交出去。

        **定位期间贴底逻辑让位**（2026-11-01 修）：刚切过去的会话 `_stick_to_bottom` 是
        True，而布局每结算一步都会发 `rangeChanged` → `_on_scroll_range_changed` 把视口
        按回底部，于是 `MessageReveal` 那一次重算刚滚到的命中格立刻被丢掉（实测命中格
        停在 y=-1176，视口停在最底）。这一行的语义是"这一屏的滚动位置归定位所有"——
        定位算完，`_on_scroll_value_changed` 会按真实位置把贴底状态重新算一遍。
        """
        self._stick_to_bottom = False
        self.reveal.reveal(getattr(self, "_bubbles", ()), index)

    # ---- 悬停 / 点按 / 双击 ----------------------------------------------
    def rail_hover_row(self) -> int:
        """鼠标当下停在会话列表的第几行（-1 = 没停在任何一行）。"""
        return self._rail_hover_row

    def _track_rail_hover(self, point: QPoint | None) -> None:
        row = -1
        if point is not None:
            row = self.session_list.indexAt(point).row()
        if row == self._rail_hover_row:
            return
        self._rail_hover_row = row
        self.session_list.setProperty(HOVER_ROW_PROPERTY, row)
        self.session_list.viewport().update()

    def _handle_rail_event(self, event) -> bool:
        """会话列表视口的鼠标事件：悬停追踪 + 行内按钮命中 + 右键菜单。

        返回 True 表示这条事件已被消费（按钮上不改变选中行：点删除不该顺带切过去）。
        """
        kind = event.type()
        if kind == QEvent.Type.MouseMove:
            self._track_rail_hover(event.position().toPoint())
            return False
        if kind == QEvent.Type.Leave:
            self._track_rail_hover(None)
            return False
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            position = event.position().toPoint()
            row = self.session_list.indexAt(position).row()
            if row < 0:
                return False
            session_id = self._session_id_at(row)
            if kind == QEvent.Type.MouseButtonDblClick:
                return self._start_rename_at(position)
            if event.button() == Qt.MouseButton.RightButton:
                self._open_session_menu(session_id, self.session_list.viewport().mapToGlobal(position))
                return True
            if event.button() != Qt.MouseButton.LeftButton:
                return False
            return self._press_rail_action(row, position)
        return False

    def _session_id_at(self, row: int) -> str:
        item = self.session_list.item(row)
        return "" if item is None else str(item.data(Qt.ItemDataRole.UserRole) or "")

    def _press_rail_action(self, row: int, position: QPoint) -> bool:
        """点在行内按钮上吗？是 → 执行并吞掉事件（选中行不变）。"""
        # W66-B2：与委托的 `paint` 读同一个判定（`rail_actions_shown`）——按钮常显 ⇒ 常可点。
        if not rail_actions_shown(selected=row == self.session_list.currentRow(),
                                  hovered=row == self._rail_hover_row):
            return False
        item = self.session_list.item(row)
        busy = bool(item.data(BUSY_ROLE)) if item is not None else False
        for kind, box in rail_row_actions(self._row_rect(row), busy=busy):
            if not box.contains(QPointF(position)):
                continue
            if kind == ACTION_MENU:
                self._open_session_menu(
                    self._session_id_at(row),
                    self.session_list.viewport().mapToGlobal(box.center().toPoint()))
                return True
            if kind == ACTION_DELETE:
                self.delete_session(self._session_id_at(row))
                return True
            return True  # 活动标记：不接点击，但也不让事件漏给列表
        return False

    def _advance_spin(self) -> None:
        """推进在跑那一行的活动标记（只重画那一行，代价可忽略）。"""
        self._spin_angle = (self._spin_angle + 30) % 360
        delegate = self.session_list.itemDelegate()
        setter = getattr(delegate, "set_spin_angle", None)
        if callable(setter):
            setter(self._spin_angle)
        viewport = self.session_list.viewport()
        rect = self._row_rect(self._row_of_session(self._running_session_id()))
        if rect.isValid() and not rect.isEmpty():
            viewport.update(rect)
        else:
            viewport.update()

    def _sync_spin_timer(self) -> None:
        """只有在跑的那一行**看得见**时才转圈（空闲/离页都停表，不做无意义的重画）。

        第二道闸是**系统动画开关**（`theme.motion_ms()`）：系统要求减少动画时表不转，
        角度回到 0——那仍是"加载中的缺口环"，不会被读成已完成（与"没有观众"是两件事，
        分开判，否则去一次设置页回来就会永久哑掉）。
        """
        if getattr(self, "_visual_paused", False):
            visible = False
        else:
            visible = self.session_list.count() > 0 and bool(self._running_session_id())
        if visible and theme.motion_ms(theme.MOTION_ENTER_MS) <= 0:
            if self._spin_timer.isActive():
                self._spin_timer.stop()
            if self._spin_angle:
                self._spin_angle = 0
                setter = getattr(self.session_list.itemDelegate(), "set_spin_angle", None)
                if callable(setter):
                    setter(0)
            return
        if visible and not self._spin_timer.isActive():
            self._spin_timer.start()
        elif not visible and self._spin_timer.isActive():
            self._spin_timer.stop()

    # ---- 重命名 ----------------------------------------------------------
    def session_rename_editor(self):
        """正在用的就地改名编辑器（没有 → None）。"""
        return self._rename_editor

    def _start_rename_at(self, position: QPoint) -> bool:
        """双击落在某一行上 → 就地改名（落在按钮上则不抢）。"""
        row = self.session_list.indexAt(position).row()
        if row < 0:
            return False
        item = self.session_list.item(row)
        busy = bool(item.data(BUSY_ROLE)) if item is not None else False
        for _kind, box in rail_row_actions(self._row_rect(row), busy=busy):
            if box.contains(QPointF(position)):
                return False  # 双击落在按钮上：交给按钮自己
        return self.begin_session_rename(self._session_id_at(row))

    def begin_session_rename(self, session_id: str) -> bool:
        """在那一行上就地改名：回车确认、Esc 取消。"""
        row = self._row_of_session(session_id)
        if row < 0 or not session_id:
            return False
        self._close_session_rename()
        rect = self._row_rect(row)
        viewport = self.session_list.viewport()
        editor = RailRenameEdit(viewport)
        editor.setObjectName("assistant-session-rename")
        editor.setMaxLength(SESSION_TITLE_MAX_CHARS)
        editor.setFont(QFont(self.session_list.font()))
        item = self.session_list.item(row)
        editor.setText("" if item is None else item.text())
        editor.selectAll()
        area = rect.adjusted(4, 3, -6, -3)
        if area.width() <= 0 or area.height() <= 0:
            area = QRect(4, 3, max(0, viewport.width() - 10), max(0, viewport.height() - 6))
        editor.setGeometry(area)
        editor.returnPressed.connect(self._commit_session_rename)
        editor.escapePressed.connect(self._close_session_rename)
        editor.editingFinished.connect(self._commit_session_rename)
        editor.show()
        editor.raise_()
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        self._rename_editor = editor
        self._rename_session_id = session_id
        return True

    def _commit_session_rename(self) -> None:
        editor = self._rename_editor
        if editor is None:
            return
        session_id = self._rename_session_id
        text = editor.text()
        self._close_session_rename()
        self.rename_session(session_id, text)

    def _close_session_rename(self) -> None:
        """收掉编辑器（不落盘）。信号先断掉：收控件本身会触发 focus-out。"""
        editor = self._rename_editor
        self._rename_editor = None
        self._rename_session_id = ""
        if editor is None:
            return
        try:
            editor.blockSignals(True)
            editor.hide()
            editor.setParent(None)
            editor.deleteLater()
        except RuntimeError:  # 控件已经被 Qt 销毁（关窗顺序）
            log.debug("改名编辑器已不存在", exc_info=True)

    def rename_session(self, session_id: str, title: str) -> bool:
        """改一条会话的标题。

        空标题（或只有空白）**清掉自定义标题**，行上退回默认标题（首条用户消息 →
        「新对话」）——绝不落一条空标题，也不许出现空行。重名允许：行按 id 区分。
        """
        text = str(title or "").strip()[:SESSION_TITLE_MAX_CHARS]
        if not session_id:
            return False
        current = session_id == self._current_session_id()
        if current and not self._ensure_session_created():
            return False
        session = self.store.update_session_labels(session_id, session_view.character_id(), title=text)
        if session is None:
            return False
        if current:
            self.session = session
        self.refresh_sessions()
        return True

    # ---- 删除 ------------------------------------------------------------
    def delete_session(self, session_id: str) -> bool:
        """删一条会话（真删：会话文件与 sidecar 一起删，不做回收站）。

        正在跑的那一条**不给删**——菜单里已置灰，直调这里也一律拒绝（别硬抢）。
        删掉当前正在看的那条会切到列表里的下一条，没有下一条就回到空态。

        返回值 = "这一次调用真的删掉了吗"：摆出页内确认条那一次返回 `False`（此刻一个
        字节都没删），用户在条上点「删除」之后才由 `_delete_session_now` 真删。
        """
        if self._deletable_session(session_id) is None:
            return False
        # 确认条只管问，不认得任何业务对象：删哪一条记在这里，等条上那一下回来取。
        self._pending_delete_session = session_id
        if not self._confirm_delete_session(self._title_of_session(session_id)):
            return False
        return self._delete_session_now(session_id)

    def _has_running_background_services(self) -> bool:
        """这一会话现在有没有**在跑的**后台服务（读页面已经拿到的那份事实）。

        为什么读缓存而不是现打一次 RPC：删会话这条路径不许同步等一个 20 秒的 RPC。
        缓存可能是旧的，所以读不准时**宁可拒绝也不放行**——放行的代价是留下没有入口的进程。
        """
        lane = getattr(self, "_harness_lane", None)
        panel = getattr(lane, "_background_panel", None) if lane is not None else None
        if panel is None:
            return False
        try:
            return any(service.is_running for service in panel.services())
        except Exception:  # noqa: BLE001 - 判不出来按"有"处理（fail-closed）
            return True

    def _deletable_session(self, session_id: str):
        """这条会话现在能不能删；能删就把它读出来（正在跑 / 不存在都返回 None）。

        不存在的 id 不该先摆一条确认再报失败：这种情况把清单刷回真值就结束。
        """
        if not session_id or session_id == self._running_session_id():
            return None
        session = self.store.load(session_id, session_view.character_id())
        if session is None:
            self.refresh_sessions()
        return session

    def _delete_session_now(self, session_id: str) -> bool:
        """用户已经在页内条上点了「删除」（或测试注入了"问过"）：从这里开始才是真删。

        重新判一次能不能删：摆条与点确认之间隔着用户的一次思考，那期间这条会话可能
        被别的入口删掉、或者自己跑了起来——判不出来就什么都不做。
        """
        session = self._deletable_session(session_id)
        if session is None:
            return False
        # L1：这一条会话还有**在跑的**后台服务时先不删。服务是按会话归属的（服务端只让
        # 页面停自己会话的服务），删掉会话之后那些进程既没有入口可看、也没有人能停，
        # 要一直活到退出产品——那不是"删干净了"。所以这里**拒绝**并说清下一步，
        # 不替用户顺手杀进程（那会把"删会话"变成"顺手停掉别人的服务"）。
        if session_id == self._current_session_id() and self._has_running_background_services():
            self._set_state(
                "这一条会话还有后台服务在跑：先在上面「后台服务」那一栏把它们停掉，再删会话。"
                "（现在删掉的话，那些进程会一直留到你退出产品）",
                kind=STATE_FAILED)
            return False
        was_current = session_id == self._current_session_id()
        row = self._row_of_session(session_id)
        if not self.store.delete(session):
            return False
        # 会话删了，它的工作记录也必须一起走；失败只记日志（会话删除已经发生，
        # 不让一个辅助文件把成功路径变成半失败）。删除目标严格按该会话 id。
        work_record_mod.delete_records(self.config, session_id)
        # K3：任务账本同理——它属于这条会话，会话没了就没有"继续做"这回事。
        plan_mod.delete_plan(self.config, session_id)
        # K6B1：事件流水同理（不跟着走的话，重建同名会话会捡到别人那一轮的恢复卡）。
        journal_mod.delete_journal(self.config, session_id)
        # K7：计量侧车也只删当前会话那一份，其他会话的累计保持不动。
        usage_mod.delete_session_usage(self.config, session_id)
        # B1b：草稿属于这条会话，会话没了草稿也不该留——否则下次出现同名会话
        # （id 复用/手工拷贝）时会把别人的字填回输入区。清不掉只记日志，不让一个
        # 辅助文件把"会话已删除"变成半失败。
        try:
            draft_store_mod.DraftStore(self.config, session_id).clear()
        except Exception:  # noqa: BLE001 - 辅助目录清理失败不影响"会话已删除"
            log.warning("草稿清理失败（会话已删除）", exc_info=True)
        # 9A2a：本会话的溢出记录同理——只清这一条会话的 context，其他会话/实例不动。
        try:
            context_spill_mod.delete_session_context(self.config, session_id)
        except Exception:  # noqa: BLE001 - 辅助目录清理失败不影响"会话已删除"
            log.warning("溢出记录清理失败（会话已删除）", exc_info=True)
        # D4.5-A11：工作区里这一轮的 staged 副本 + 附件账本 + 剪贴板快照一起走
        # （不跟的话删掉的会话仍占着工作区字节，同名会话还可能捡到别人的残骸）。
        discarded = self._discard_session_attachments(session_id)
        if was_current:
            # 删掉的就是眼前这条会话：它已经不存在了，输入区里那份草稿也必须走
            # （先清场再切——切会话的保存时机不许给一条已删会话重建草稿文件）。
            self._detach_composer()
            self._select_after_delete(row, session_id)
        else:
            self.refresh_sessions()
        notice = attachment_lifecycle.session_discard_notice(discarded)
        if notice:
            self._set_state(notice, tooltip=attachment_lifecycle.DISCARD_TOOLTIP)
        return True

    def _title_of_session(self, session_id: str) -> str:
        for meta in self._session_metas:
            if meta.session_id == session_id:
                return self._session_title(meta)
        return ""

    def _select_after_delete(self, row: int, deleted_id: str) -> None:
        """删掉当前会话之后选中列表里的下一条（没有 → 空态）。"""
        self.refresh_sessions()
        count = self.session_list.count()
        target = ""
        if count:
            index = row if 0 <= row < count else count - 1
            target = self._session_id_at(index)
        if target and target != deleted_id:
            self.select_session(target)
            return
        self.new_session()

    def _confirm_delete_session(self, title: str) -> bool:
        """删会话的第一步：**页内确认条**（不是窗口、不是 QMessageBox）。

        这一次调用只摆条、不删任何东西，所以它回答"用户此刻已经确认了吗"永远是"没有"
        ——真删由条上的「删除」走 `_delete_session_now`（见 `session_delete_confirm`）。
        """
        return session_delete_confirm.request(self, title)

    # ---- 菜单 ------------------------------------------------------------
    def build_session_menu(self, session_id: str) -> QMenu:
        """会话行的操作菜单：复制路径（有文件才有）/ 重命名 / 删除会话。"""
        menu = QMenu(self)
        menu.setObjectName("assistant-session-menu")
        menu.setToolTipsVisible(True)
        # 圆角菜单要靠逐像素 alpha：Windows QPA 只在"没有原生边框"时才给带 alpha 的
        # 表面挂 WS_EX_LAYERED，少了这两行，圆角外那几像素会被画成不透明白角。
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        if platform_facts.is_windows():
            menu.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        if session_view.has_session_file(self.config, session_id):
            copy_action = menu.addAction(
                tinted_icon(menu, "copy", theme.INK_MUTED, 15), "复制路径")
            copy_action.triggered.connect(
                lambda _checked=False, sid=session_id: self.copy_session_path(sid))
        rename_action = menu.addAction(
            tinted_icon(menu, "rename", theme.INK_MUTED, 15), "重命名")
        rename_action.setEnabled(self._row_of_session(session_id) >= 0)
        rename_action.triggered.connect(
            lambda _checked=False, sid=session_id: self.begin_session_rename(sid))
        menu.addSeparator()
        delete_action = menu.addAction(
            tinted_icon(menu, "remove", theme.FAIL, 15, disabled_color=theme.INK_MUTED),
            "删除会话")
        delete_action.triggered.connect(
            lambda _checked=False, sid=session_id: self.delete_session(sid))
        if session_id == self._running_session_id():
            delete_action.setEnabled(False)
            delete_action.setToolTip("这一轮还在跑，等它停下才能删除。")
        return menu

    def _open_session_menu(self, session_id: str, global_pos: QPoint) -> None:
        if not session_id:
            return
        menu = self.build_session_menu(session_id)
        self._session_menu = menu
        menu.aboutToHide.connect(lambda m=menu: self._release_session_menu(m))
        menu.exec(global_pos)

    def _release_session_menu(self, menu: QMenu) -> None:
        if self._session_menu is menu:
            self._session_menu = None
        menu.deleteLater()

    def copy_session_path(self, session_id: str) -> bool:
        """把会话文件路径写进剪贴板（没有文件时什么都不做，不编假路径）。"""
        if not session_view.has_session_file(self.config, session_id):
            return False
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return False
        clipboard.setText(str(session_view.session_path(self.config, session_id)))
        return True

    # ------------------------------------------------------------ 恢复（K6B1）
    def _drop_recovery_card(self) -> None:
        """把恢复卡摘掉（幂等）。"""
        card = self.recovery_card
        self.recovery_card = None
        self._recovery_view = None
        self._recovery_context = {}
        if card is not None:
            self.conversation_layout.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
            self._sync_empty_state()

    def _recovery_store(self, session_id: str):
        try:
            return journal_mod.SupplementStore(self.config, session_id)
        except Exception:  # noqa: BLE001 - 补充存储是旁路
            log.exception("补充存储打开失败")
            return None

    def _refresh_recovery_card(self) -> None:
        """会话加载/切换时按磁盘流水决定要不要弹恢复卡（只读，零请求零执行）。

        A6 补两条落点：
        * 忙时扫不了 → 记下"欠一次"，本轮收口后由 `_maybe_refresh_recovery()` 补扫，
          否则"这一轮没做完"的入口要一直等到换会话/重开才出现；
        * 扫不动（恢复记录读不出来 / 目录读不了）→ 在持久问题行上说一句"这一次判断
          不了"。旧版只 `log.exception` 就返回，窗口看起来完全正常。
        """
        self._drop_recovery_card()
        if self._busy:
            self._recovery_deferred = True
            return
        self._recovery_deferred = False
        session_id = self._current_session_id()
        if not session_id:
            return
        try:
            scan = journal_mod.load_recovery(
                self.config, session_id,
                workspace_id=turn_mod.workspace_id_now(self.config))
        except Exception as exc:  # noqa: BLE001 - 恢复是旁路：读不到不拦面板，但**不许沉默**
            log.exception("读取待恢复回合失败（本次不弹恢复卡）")
            self._set_problem(
                PROBLEM_RECOVERY, terminal_report.RECOVERY_CHECK_FAILED_STATE,
                detail=terminal_report.RECOVERY_CHECK_FAILED_DETAIL
                       + f"\n（{type(exc).__name__}）")
            return
        # 这一次真的读到了（有没有待恢复回合都不影响）：上一条"判断不了"不再成立。
        self._clear_problem(PROBLEM_RECOVERY)
        if not scan.views:
            return
        view = scan.views[-1]
        title, detail, can_continue = journal_mod.recovery_card_text(view)
        store = self._recovery_store(session_id)
        saved = ()
        if store is not None:
            try:
                saved = store.items(view.turn_id)
            except Exception:  # noqa: BLE001
                log.exception("读取待取补充失败")
                saved = ()
        if saved:
            detail += f" · {len(saved)} 条补充原话已保存（可点「取回补充」放回输入区）"
        retry_text = self._original_user_text(view)
        if not retry_text:
            detail += " · 找不到这一轮的原始输入，重试不可用"
            can_retry = False
        else:
            can_retry = True
        if scan.truncated or scan.unresolved_total > len(scan.views):
            detail += f" · 另有至少 {max(scan.truncated, scan.unresolved_total - len(scan.views))} 条未完成记录未显示"
        card = _RecoveryCard(
            self.conversation_body, title=title, detail=detail,
            can_continue=can_continue, can_retry=can_retry,
            on_continue=self.continue_recovery,
            on_retry=self.retry_recovery,
            on_abandon=self.abandon_recovery,
            on_retrieve=self.retrieve_recovery_supplements,
            has_supplements=bool(saved))
        self.conversation_layout.insertWidget(
            self.conversation_layout.count() - 1, card)
        self.recovery_card = card
        self._recovery_view = view
        self._recovery_context = {
            "view": view, "store": store, "saved": tuple(saved),
            "retry_text": retry_text,
        }
        self._sync_empty_state()
        self._scroll_to_bottom()

    def _maybe_refresh_recovery(self) -> None:
        """忙时欠下的那一次恢复扫描，等真的能扫了再补上（不打断在跑的回合）。

        三个条件缺一不可：面板不忙、写盘屏障已经清空（否则会把"还没交付确认"的当前
        回合当成"没做完的回合"弹一张卡）、以及确实欠过一次。
        """
        if not self._recovery_deferred:
            return
        if self._busy or self._delivery_barriers:
            return
        self._refresh_recovery_card()

    def retrieve_recovery_supplements(self) -> int:
        """把保存的补充原话/附件放回输入区；**不发送**，也不自动重放。"""
        from pathlib import Path

        context = dict(self._recovery_context or {})
        saved = list(context.get("saved") or ())
        if not saved:
            return 0
        parts = []
        attachments = []
        for item in saved:
            text = str(item.get("display_text") or item.get("request_text") or "").strip()
            if text:
                parts.append(text)
            for ref in item.get("attachments") or ():
                path = str(ref.get("path") or "")
                if path and Path(path).is_file():
                    attachments.append(path)
        current = self.input_text().strip()
        body = "\n\n".join(parts)
        self.set_input_text(f"{current}\n\n{body}".strip() if current else body)
        if attachments:
            try:
                # 恢复用户挂过的附件（不是"用户又选了一遍"）：这一刻不走能力判定。
                self.attachments.add_attachments(attachments, user_initiated=False)
            except Exception:  # noqa: BLE001 - 附件回填失败也要把正文还回去
                log.exception("取回补充附件失败")
                self._flash_attachment_notice("补充正文已放回；部分附件已不在，未放回")
        self._set_state(
            f"已取回 {len(saved)} 条补充（还没有发送）", kind="",
            tooltip="这些是上一轮已经保存下来的补充原话；是否发送由你决定。")
        return len(saved)

    def _begin_recovery(self, view, action: str, *, new_turn_id: str = ""):
        """prepared 阶段：返回 recovery_id；失败返回空串（卡保留）。"""
        journal = self._recovery_journal_for(view)
        if journal is None:
            return ""
        # 崩溃留下的同一动作 prepared 要复用它的 recovery_id（不能另造一个把
        # 另一个已加载 writer 的 prepared 覆盖掉）；new_turn_id 会随本次派发更新。
        recovery_id = uuid.uuid4().hex
        if (getattr(view, "recovery_prepared", "") == action
                and getattr(view, "recovery_id", "")):
            recovery_id = str(view.recovery_id)
        try:
            ok = journal.begin_recovery(
                action, recovery_id, new_turn_id=new_turn_id)
        except Exception:  # noqa: BLE001 - 恢复旁路
            log.exception("恢复动作 prepared 写入失败")
            return ""
        return recovery_id if ok else ""

    def _recovery_journal_for(self, view):
        try:
            return journal_mod.TurnJournal(
                self.config, session_id=view.session_id, turn_id=view.turn_id,
                workspace_id=getattr(view, "workspace_id", "") or "")
        except Exception:  # noqa: BLE001
            log.exception("恢复动作的流水打开失败")
            return None

    def _settle_old_recovery_supplements(self, view, disposition: str) -> int:
        store = self._recovery_store(view.session_id)
        if store is None:
            return 0
        try:
            return store.settle_turn(view.turn_id, disposition=disposition)
        except Exception:  # noqa: BLE001 - 旁路
            log.exception("旧回合补充结算失败")
            return 0

    def continue_recovery(self) -> bool:
        """「继续」：开**一个**新回合，把折叠事实与未知调用清单交进去。

        顺序：装配 → prepared → 持久 dispatch intent → 启动新回合 → 提交旧卡。
        任何一步失败都保留旧卡，不把"没发生"写成已处理；旧回合保持未完成的历史。
        """
        if self._busy or self._recovery_view is None:
            return False
        view = self._recovery_view
        if not getattr(view, "can_continue", True):
            self._set_state(
                "这一轮的记录不完整，不能继续", kind=STATE_FAILED,
                tooltip="恢复记录损坏/超限或事实不完整；只能重试或放弃。")
            return False
        block = journal_mod.recovery_text(view)
        text = "继续上次没做完的那一轮"
        # 写授权：恢复/重试/后续这三条同样是**真的派发一个回合**，也要能问（不然用户
        # 在 `confirm` 档下会遇到"重发会问、重试不问就拒"这种自相矛盾）。
        write_bridge = self._make_write_bridge()
        try:
            plan = turn_mod.prepare_turn(
                self.config, user_text=text, session=self.session,
                display_text="（继续上一轮：先核对真实产物，不重放旧动作）",
                # P0-1：提炼只认用户看得见的那句（恢复段是本地渲染的工具事实，不进记忆）。
                memory_extract_text=text,
                recovery_text=block,
                write_confirmer=write_bridge,
            )
        except Exception as exc:  # noqa: BLE001 - 装配失败要如实显示
            log.exception("继续回合装配失败")
            self._set_state("失败", kind=STATE_FAILED, tooltip=f"继续失败：{exc}")
            return False
        self._write_bridge = write_bridge
        recovery_id = self._begin_recovery(
            view, journal_mod.ACTION_CONTINUE,
            new_turn_id=str(plan.user_message.message_id or ""))
        if not recovery_id:
            self._set_state(
                "继续没能记下", kind=STATE_FAILED,
                tooltip="还没消费上一张恢复卡；可以再试一次。")
            return False

        def _busy():
            self._set_state("正在处理… · 继续上一轮", kind="busy")
            self._set_busy(True)

        try:
            self._dispatch_turn(
                plan, before_send=_busy,
                recovery=(self._recovery_journal_for(view), recovery_id, view))
        except Exception:  # noqa: BLE001 - 派发炸了：卡还回去，如实说没启动
            log.exception("继续回合派发失败")
            self._set_busy(False)
            self._refresh_recovery_card()
            self._set_state("失败", kind=STATE_FAILED, tooltip="继续没能启动，卡已放回")
            return False
        return True

    def retry_recovery(self) -> bool:
        """「重试」：严格取**绑定 ID** 的原始用户输入开新回合。

        找不到原文就禁用重试（不退回 last_user_text，不拿另一句话冒充）；
        旧回合只有在新回合真的派发之后才变成 abandoned。返回是否真的发出去了。
        """
        if self._busy or self._recovery_view is None:
            return False
        view = self._recovery_view
        text = self._original_user_text(view)
        if not text:
            self._set_state(
                "找不到上一轮的原话", kind=STATE_FAILED,
                tooltip="这条会话里已经没有绑定 ID 的那条用户消息；不能拿另一句话冒充重试，"
                        "只能放弃或重开会话。")
            self._refresh_recovery_card()
            return False
        write_bridge = self._make_write_bridge()
        try:
            plan = turn_mod.prepare_turn(
                self.config, user_text=text, session=self.session, memory_extract_text=text,
                write_confirmer=write_bridge)
        except Exception as exc:  # noqa: BLE001
            log.exception("重试回合装配失败")
            self._set_state("失败", kind=STATE_FAILED, tooltip=f"重试失败：{exc}")
            return False
        self._write_bridge = write_bridge
        recovery_id = self._begin_recovery(
            view, journal_mod.ACTION_RETRY,
            new_turn_id=str(plan.user_message.message_id or ""))
        if not recovery_id:
            self._set_state(
                "重试没能记下", kind=STATE_FAILED,
                tooltip="还没消费上一张恢复卡；可以再试一次。")
            return False

        def _busy():
            self._set_busy(True)

        try:
            self._dispatch_turn(
                plan, before_send=_busy,
                recovery=(self._recovery_journal_for(view), recovery_id, view))
        except Exception:  # noqa: BLE001
            log.exception("重试回合派发失败")
            self._set_busy(False)
            self._refresh_recovery_card()
            self._set_state("失败", kind=STATE_FAILED, tooltip="重试没有派发，卡已放回")
            return False
        return True

    def abandon_recovery(self) -> bool:
        """「放弃」：只标终态——不发请求、不动工作区、不改会话正文。"""
        if self._busy or self._recovery_view is None:
            return False
        view = self._recovery_view
        recovery_id = self._begin_recovery(view, journal_mod.ACTION_ABANDON)
        if not recovery_id:
            self._set_state(
                "放弃没能记下", kind=STATE_FAILED,
                tooltip="恢复记录写不进去，卡片保留；可以再试一次。")
            return False
        journal = self._recovery_journal_for(view)
        try:
            committed = journal is not None and journal.commit_recovery(recovery_id)
        except Exception:  # noqa: BLE001
            log.exception("放弃动作 committed 写入失败")
            committed = False
        if not committed:
            self._set_state(
                "放弃没能记下", kind=STATE_FAILED,
                tooltip="恢复记录写不进去，卡片保留；可以再试一次。")
            return False
        self._drop_recovery_card()
        self._settle_old_recovery_supplements(view, "recovery_abandon")
        self._set_state(
            "已放弃上一轮", kind="",
            tooltip="只在本机把那一轮标成放弃：没有发请求，也没有动任何文件。")
        return True

    def _original_user_text(self, view) -> str:
        """被中断那一轮的用户原话：**严格按绑定 ID** 查，找不到就返回空串。"""
        target = str(getattr(view, "turn_id", "") or "")
        if not target:
            return ""
        for message in reversed(session_view.visible_messages(self.config, self.session)):
            if message.role == ROLE_USER and str(message.message_id or "") == target:
                return str(message.content or "").strip()
        return ""

    # ------------------------------------------------------------ 消息格
    def _active_bubble(self):
        return self._bubbles[-1] if self._bubbles else None

    def _clear_bubbles(self) -> None:
        lane = getattr(self, "_harness_lane", None)
        if lane is not None:
            lane.clear_history_pager()
        # 恢复卡是上一轮的证据：换会话/重读时连同它一起摘掉（稍后按新的会话重算）。
        self._drop_recovery_card()
        # P1-2 的计划卡同理：它属于**上一个会话**的那份计划（`_load_session` 会按新
        # 会话重算，没有就一张都不留）。
        self._drop_plan_card()
        # ask_user 的问题卡属于**上一回合**：换会话/重读时连同它的票据一起收掉
        # （不关门也不会挂死，但那张卡会一直对着一个已经没人看的会话）。
        self._close_ask_surface('会话切走了')
        # 上一回合的流水引用也一起丢：换会话之后 stop_message 不许再往旧流水写。
        self._journal = None
        for bubble in self._bubbles:
            bubble.setParent(None)
            bubble.deleteLater()
        self._bubbles = []
        # 屏上那几格没了，补充的落盘账本也就无处安放：换会话/重读时一起清空
        # （忙时不允许换会话，所以正常路径到这里时它本来就是空的）。
        self._steering_pending.clear()
        self._steering_bubbles.clear()
        self._sync_empty_state()

    def _add_bubble(self, role: str, text: str = "", *, before=None, follow=True,
                    enter: bool = False) -> AssistantBubble:
        """加一格消息。`before` 给出时插在那一格**之前**（忙时补充用：它必须排在
        正在生成的回答之前——回答确实会看到它，而且 `_active_bubble()` 仍指向回答）。

        ``enter=True`` 只给"用户刚发出"的那一条：一次 120ms 的 opacity 入场（实现在
        `motion.py`）。历史加载、助手气泡、流式增量一律不传——它们每帧都在重排，
        入场动画会被下一次增量覆盖（见该模块 docstring）。"""
        bubble = AssistantBubble(
            role, text, self.conversation_body,
            pet_window=self.pet_window, config=self.config,
            # 卡头 `⋯` 里的「打开记录」= 同一张任务记录抽屉（没有第二套历史面）
            on_open_log=self.open_task_log)
        bubble.retry_requested.connect(self.retry_last_turn)
        # 卡上的「撤回这一轮」与 `/undo` 走**同一条**确认与恢复路径（只是把"哪一轮"
        # 一起带过来：点的是旧卡就不许撤最近那一轮）。
        bubble.rewind_requested.connect(self._on_rewind_requested)
        if before is not None and before in self._bubbles:
            self._bubbles.insert(self._bubbles.index(before), bubble)
            self.conversation_layout.insertWidget(
                self.conversation_layout.indexOf(before), bubble)
        else:
            self.conversation_layout.insertWidget(
                self.conversation_layout.count() - 1, bubble)
            self._bubbles.append(bubble)
        self._sync_empty_state()
        self._sync_bubble_widths()
        if follow:
            self._scroll_to_bottom()
        if enter:
            bubble.enter()
        return bubble

    def _answer_bubble(self):
        """当前这一轮的回答气泡（最后一个助手格）。"""
        for bubble in reversed(self._bubbles):
            if bubble.role == ROLE_ASSISTANT:
                return bubble
        return None

    def _move_bubbles_after(self, anchor, bubbles) -> None:
        """把几格补充气泡整块挪到 `anchor` 之后（屏上顺序与落盘顺序同源）。

        为什么必须挪：补充一旦**迟到**（最终回答已经开始），它就不是"回答之前那句话"，
        落盘顺序是 `U0,A0,S1`；屏上若还留在回答前面，重开会话时消息会自己跳位置，
        用户看到的历史与刚才看到的不一样。
        """
        if anchor is None:
            return
        moving = [bubble for bubble in bubbles
                  if bubble is not None and bubble in self._bubbles]
        if not moving:
            return
        cursor = anchor
        for bubble in moving:
            self._bubbles.remove(bubble)
            self._bubbles.insert(self._bubbles.index(cursor) + 1, bubble)
            self.conversation_layout.removeWidget(bubble)
            self.conversation_layout.insertWidget(
                self.conversation_layout.indexOf(cursor) + 1, bubble)
            cursor = bubble

    def _sync_bubble_widths(self) -> None:
        """把消息区的可用宽度发给每一格（内容宽度 + 角色上限 + 可用宽度三者取小）。

        这一步是必需的：富文本自动换行的 `QLabel` 自己报的首选宽度很小，不夹一遍的
        话气泡会被布局挤成一条窄柱（真机截图里正是这样）。可用宽度要扣掉消息区
        自己的左右留白，否则最后一列会被视口裁掉。
        """
        margins = self.conversation_layout.contentsMargins()
        available = max(
            0,
            self.conversation.viewport().width() - margins.left() - margins.right() - 8)
        for bubble in self._bubbles:
            bubble.apply_available_width(available)

    def _load_session(self) -> None:
        # Astra P1：输入代次在这里 +1（新建 / 侧栏选中 / 重开 / 删除后重建都经过这里）。
        # 在途的发送准备任务带着旧代次，回来时对不上就一律不派发。
        self._composer_epoch += 1
        self._clear_bubbles()
        # 附件提示说的是**上一个会话**的事实（哪个文件变了、哪条记录没落盘）：
        # 换会话就撤掉，别让它在别人家的屏上继续挂着。
        self._reset_attachment_notice()
        for message in session_view.visible_messages(self.config, self.session):
            bubble = self._add_bubble(message.role, message.content)
            if message.role != ROLE_ASSISTANT:
                continue
            steps, activity = activity_lines.split(message.activity)
            # 思考正文在**独立字段**里（`ChatMessage.reasoning`，成功/失败/停止三路写侧
            # 都写它，`_persist_assistant_message` 那一个入口），不在 `activity` 里：
            # 读侧必须自己取那个字段。曾经这里用 `split()` 恒为空的第一格恢复思考面板，
            # 于是重开的每一轮都把已经落盘的思考正文丢掉了。
            if message.reasoning or activity:
                bubble.thinking.restore(message.reasoning, activity)
            # 落盘的终态要恢复成终态：重开时"这轮失败了/被停下了"仍看得见，
            # 不会被画成一条正常完成的回复。成功那条没有标记（它只由 `_on_finished`
            # 写出），所以"没有标记"= 做完了，这是证据而不是猜测。
            state = terminal_report.terminal_state_of(message.content) or STATE_DONE
            bubble.set_state(state)
            self._restore_turn_records(bubble, message.content, steps)
        # K6B1：重置之后按**磁盘上的事件流水**判断要不要弹恢复卡（只读，零请求零执行）。
        self._refresh_recovery_card()
        # P1-2：计划卡也按磁盘事实回来（换会话/重开面板都要看见"这一份在等批准"）。
        self._refresh_plan_ui()
        self._sync_header_title()
        # K7：换会话/重开面板时，用量与压缩读数都要按**这个会话**重读（累计来自侧车，
        # 所以重启之后仍然看得见）；本轮读数属于上一轮，换会话就不再声称是"本轮"。
        self._usage = None
        self.refresh_usage()
        self.refresh_compaction()
        self._scroll_to_bottom()
        # B1b 时机 3：载入**之后**把本会话的草稿填回输入区。必须排在
        # `_reset_attachment_notice()` 之后（恢复附件失败的提示不能被它撤掉），也排在
        # 一切按会话重读的读数之后（草稿恢复只是输入区的事，不参与只读刷新）。
        self._restore_draft()

    def _restore_turn_records(self, bubble, content: str, steps: list) -> None:
        """重开的那一轮要有**真实记录**：步骤摘要，失败时连原因行一起回来。"""
        if steps:
            bubble.restore_steps(steps)
        state = bubble.state()
        if state == STATE_FAILED:
            reason = terminal_report.terminal_reason_in(
                content, terminal_report.TERMINAL_FAILED_MARK)
            prior = bubble.steps.lines()[:-1] if bubble.steps is not None else []
            bubble.set_conclusion(
                cards_mod.failure_headline(reason or content), reason,
                cards_mod.file_fact(prior) if prior else "")
        elif state == STATE_STOPPED:
            bubble.set_conclusion("已按你的要求停下，这一轮没有做完。", "")
        elif steps and not bubble.file_fact():
            bubble.set_conclusion(
                "", "", cards_mod.file_fact(bubble.steps.lines()))

    def _scroll_to_bottom(self, *, force: bool = True) -> None:
        """贴底：用户没往上翻的时候，内容长高多少就跟到多底。

        ``force=True`` 只给「用户自己刚发了一条消息 / 刚切到另一个会话 / 新建了
        一格消息」这类**他本来就该看到最新内容**的时刻：显式恢复跟随不会抢走他的
        滚动。流式增量（思考过程、正文、步骤行）一律走 ``force=False``——**只在用户
        本来就贴着底部时才跟**；他往上翻着看历史时，内容再长也不把他拽回底部。

        只 `setValue(maximum())` 是不够的——此刻布局还没算完，`maximum()` 是**旧**
        范围（失败原因、步骤行都会让这一格瞬间长高）。所以真正负责跟底的是
        `rangeChanged`：范围一变就再贴一次，前提是 `_stick_to_bottom` 还立着。
        """
        if force:
            self._stick_to_bottom = True
        if not self._stick_to_bottom:
            return
        bar = self.conversation.verticalScrollBar()
        # 程序自己贴底也会发 valueChanged；不置位的话 `_on_scroll_value_changed`
        # 会把它当成用户动作参与重算（贴到旧 maximum 时就可能把跟随误判成 False）。
        self._auto_scrolling = True
        try:
            bar.setValue(bar.maximum())
            self._last_scroll_value = bar.value()
        finally:
            self._auto_scrolling = False

    def _scroll_to_bottom_soon(self) -> None:
        """等这一轮布局算完再跟一次（与两个聊天窗共用同一个可取消贴底拍）。"""
        self._scroll_pin_timer.request()

    def _follow_bottom(self) -> None:
        self._scroll_to_bottom(force=False)

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        if self._stick_to_bottom:
            self._scroll_to_bottom(force=False)

    def _on_scroll_value_changed(self, value: int) -> None:
        """滚动值变了：判断"用户是往上读，还是回到了底部"。

        判据必须看**方向**而不是"离底多远"（A3 的根因）：细粒度滚轮 / 触控板 / 把一格
        拆成小增量的驱动一步只走 1–3px，旧判据（`value >= max - 4` 才算贴底）会把这
        每一步都读成"还在底部"，于是下一条流式增量（≤80ms 一批）又把人按回底部——
        整段手势净位移 0px。现在只要出现一次向上的移动，跟随立刻解除。

        唯一的例外是**内容变短导致的回夹**（最大值下降 → Qt 把 value 夹下来）：
        那一步的 `value` 一定正好等于新的 `maximum()`，不是用户往上滚。
        """
        if self._auto_scrolling:
            return  # 程序贴底不算用户意图
        previous = self._last_scroll_value
        self._last_scroll_value = value
        bar = self.conversation.verticalScrollBar()
        maximum = bar.maximum()
        if value < previous and value < maximum:
            self._stick_to_bottom = False       # 往上读了，哪怕只走 1px
            return
        self._stick_to_bottom = value >= maximum - 4

    # ------------------------------------------------------------ 发送
    def last_user_text(self) -> str:
        """上一条用户消息的原文（「重试」据此重发同一句话）。"""
        for bubble in reversed(self._bubbles):
            if bubble.role == ROLE_USER:
                text = bubble.text().strip()
                if text:
                    return text
        for message in reversed(session_view.visible_messages(self.config, self.session)):
            if message.role == ROLE_USER and str(message.content or "").strip():
                return str(message.content).strip()
        return ""

    def retry_last_turn(self) -> bool:
        """「重试」：把上一条用户消息按现有回合逻辑**重发一次**。

        B1a 起「重发一次」包含附件：带附件的那一轮先过**附件闸门**——

        - 每个引用都 `OK_ORIGINAL`（源文件/快照在，且内容指纹一致）→ 用原文件重发
          同一件事，并明说「沿用原附件」；
        - 任一 `CHANGED` / `MISSING` / `UNVERIFIABLE` → **一个请求都不发**，持续可见
          地说清是哪个附件、为什么。用户重试是想**重做同一件事**，不是想换输入；
        - 没有附件记录（纯文字轮，或本功能之前留下的旧轮次）→ 与今天逐字节一致。

        不新增网络层、不改确认闸：与用户手打同一句话再按发送完全同一条路径；
        忙的时候直接拒绝（避免两条回合交叉）。返回是否真的发出去了。
        """
        if self._busy:
            return False
        text = self.last_user_text()
        if not text:
            return False
        turn, refusal = self._retry_attachment_turn(text)
        if refusal:
            self._show_attachment_problem(refusal)
            return False
        if turn is None:
            # 纯文字轮：老路径，一个字节都不改（包括不写账本）。
            # `parse_commands=False`：重试是"把上一句再发一次"，不是"再执行一次命令"。
            return self._send_text(text, parse_commands=False)
        return self._retry_with_original_attachments(turn)

    # ------------------------------------------------------------ 回合回退（收口 + 入口）
    def _finish_turn_rewind(self, bubble, *, turn_id: str = "", journal=None) -> int:
        """**回合收口**：把这一轮改动的"改后状态"定稿，并决定要不要给撤回入口。

        返回这一轮改了几个文件（0 = 没有入口）。为什么必须在终态做：不收口的一轮在
        `/undo` 眼里是"没有记下改后状态，不敢猜是不是这一轮写的"——用户看到的是
        「撤不回来」，而不是「撤回来了」。

        三件事，顺序固定：
        1. `close()`：补齐每条条目的改后状态并定稿（幂等，写工具那边已经逐条收过口）；
        2. 有**撤不回来**的条目（超限/目录/淘汰）就登记进持久问题行，别等用户点了
           `/undo` 才发现；
        3. 有一个可恢复的条目才在卡上给入口（没改文件就不摆一个注定没用的按钮）。

        **撤回在后台跑时这一步要欠一次**：`close()` → `settle()` 拿的是 `restore()` 整段
        持有的那把内核锁（`turn_rewind._LOCK`），此刻在 GUI 线程上做它，冻结点只是从
        `/undo` 挪到回合收口。所以先记进 `_rewind_owed`，等撤回做完由
        `_flush_rewind_owed` 补跑——代价是卡上那个入口晚出现（最多等于一次撤回的时长），
        不是不出现。
        """
        if self._undo_job is not None:
            self._rewind_owed.append(
                {"bubble": bubble, "turn_id": turn_id, "journal": journal})
            return 0
        turn = (str(turn_id or "").strip()
                or str(getattr(journal, "turn_id", "") or "")
                or self.last_turn_id())
        sink = self._rewind_for(turn)
        if sink is None:
            return 0
        sink.close()
        changes = sink.changes()
        blocked = [change for change in changes
                   if not change.restorable and change.reason]
        if blocked:
            self._set_problem(
                PROBLEM_REWIND,
                f"这一轮有 {len(blocked)} 个改动撤不回来：{blocked[0].reason}",
                detail="\n".join(f"{change.path}：{change.reason}"
                                 for change in blocked if change.reason))
        elif changes:
            self._clear_problem(PROBLEM_REWIND)
        count = len([change for change in changes if change.restorable])
        if bubble is not None:
            bubble.set_rewind_available(turn, count)
        return count

    def _flush_rewind_owed(self) -> None:
        """把撤回期间**欠下**的回合收口补跑一次（撤回做完时调，没有撤回在跑就立刻跑）。

        触发器是撤回自己的完成信号，不是定时器：`restore()` 一返回，那把内核锁就放开了
        （`turn_rewind.py` 的 `with _LOCK:` 结束），此刻 `settle()` 拿锁是零等待的。
        """
        if self._undo_job is not None:
            return
        owed = self._rewind_owed
        self._rewind_owed = []
        for item in owed:
            self._finish_turn_rewind(
                item["bubble"], turn_id=item["turn_id"], journal=item["journal"])

    def _on_rewind_requested(self, turn_id: str) -> None:
        """回合卡上的「撤回这一轮」：记下**是哪一轮**，再走与 `/undo` 同一条命令路径。

        为什么不直接调 `undo_turn`：危险动作的确认闸只有一个入口（
        `CommandRegistry.invoke` → `exec_confirm` 那张卡）。绕过去自己调回调等于把它
        拆成两份，而两条路的判据迟早会分叉。
        """
        self._pending_rewind_turn = str(turn_id or "").strip()
        self._handle_command_text("/undo")

    # ------------------------------------------------------------ B1a 附件账本
    def _attachment_ledger(self):
        """本会话的附件账本（**每会话一份**，别的会话读不到）。没有可用目录 → None。"""
        session_id = self._current_session_id()
        if not session_id:
            return None
        # 启动第二刀：账本只在**真的有附件/真的要记账**时才需要，函数级 import。
        from . import attachment_store as attachment_store_mod

        return attachment_store_mod.AttachmentLedger(
            self.config, session_id,
            character_id=str(getattr(self.session, "character_id", "")
                             or session_view.character_id()))

    def _retry_attachment_turn(self, text: str):
        """→ (这一轮的附件记录 | None, 拒绝原因 | "")。

        三种结果必须分开：**没有记录**（纯文字轮 → 老路径）、**读不懂记录**（不能
        假装没有附件，否则重试会静默丢掉附件）、**有记录**（走附件闸门）。
        """
        ledger = self._attachment_ledger()
        if ledger is None or not ledger.enabled:
            return None, ""
        try:
            turn, state = ledger.lookup(display_text=text)
        except Exception:  # noqa: BLE001 - 读账本失败不许猜
            log.exception("附件账本读取失败")
            return None, ("附件记录读不出来，没法确认这一轮用的是哪份附件；"
                          "请重新附上文件后再发一次")
        # 启动第二刀：`attachment_store_mod` 移出模块顶层（只在真记账/重试时才需要）。
        from . import attachment_store as attachment_store_mod

        if state in (attachment_store_mod.READ_CORRUPT,
                     attachment_store_mod.READ_UNSUPPORTED):
            return None, ("附件记录读不出来（文件损坏或被改过），没法确认这一轮用的是哪份"
                          "附件；请重新附上文件后再发一次")
        return turn, ""

    def _retry_with_original_attachments(self, turn) -> bool:
        """全部引用都还是原来那份 → 把原文件重新挂回输入区，走同一条发送路径。"""
        problems = []
        for ref in turn.refs:
            result = attachment_ref_mod.resolve(ref)
            if not result.ok:
                problems.append(result.reason)
        if problems:
            self._show_attachment_problem(
                "这一轮不能重试：附件已经不是发送时那一份。\n"
                + "\n".join(f"· {reason}" for reason in problems)
                + "\n重新附上这些文件，或去掉附件后再发一次。")
            return False
        if self.attachment_paths:
            # 输入区还挂着别的附件：既不猜也不合并，让用户自己决定。
            names = "、".join(str(path.name) for path in self.attachment_paths)
            self._show_attachment_problem(
                f"输入区还挂着附件：{names}。重试会带上这一轮**原来的**附件，"
                "先把这些取下来再重试。")
            return False
        paths = [ref.retry_path() for ref in turn.refs]
        added = self.add_attachments([path for path in paths if path])
        if len(added) != len([path for path in paths if path]):
            # 有文件已经不满足当前上限（变大/改坏）：不许拿"少一半"的附件去重试。
            self.attachments.clear_attachments()
            self._show_attachment_problem(
                "这一轮不能重试：原附件已经不满足当前附件上限（具体原因见提示条）。"
                "请重新附上文件后再发一次。")
            return False
        # 走到这里说明这一次重试的条件都成立了：上一句"不能重试"不再成立，先撤掉它，
        # 再贴这一条（普通提示不许盖问题提示，见 `_flash_attachment_notice`）。
        # A6：只撤"重试被拒"这一条（`NOTICE_KIND_PROBLEM`），保存失败/补充未生效那些
        # 是别的事实，不许被一次重试顺手抹掉。
        self._clear_problem(NOTICE_KIND_PROBLEM)
        self._flash_attachment_notice("沿用原附件：" + "、".join(turn.names()))
        # 同 `retry_last_turn`：重试入口**不解析命令**（重跑 /new 是另一种语义）。
        return self._send_text(turn.text, parse_commands=False)

    def _release_sent_attachments(self, snapshot) -> None:
        """收走**这一轮真的发出去的那几份**附件（判据在 `send_prep.release_sent`）。

        为什么不是无条件 `clear_attachments()`：准备（读 PDF / Word）是嵌套事件循环，
        用户在这几百毫秒里拖进来的新文件没进请求，不许被这次收尾一起清掉。
        """
        send_prep_mod.release_sent(self.attachments, snapshot)

    def _record_turn_attachments(self, turn_id: str, text: str, display_text: str,
                                 paths=None, staged=None) -> None:
        """把这一轮的附件落成 `AttachmentRef` 账本（失败只报不拦）。

        ``paths`` 是**这一轮的发送快照**（`AttachmentTray.send_snapshot()`）：不传时才
        读此刻的托盘（既有调用方）。两者必须分得开——准备期间托盘是会变的。
        """
        live = list(self.attachment_paths if paths is None else paths)
        if not live:
            return  # 纯文字轮：不建账本文件（老路径逐字节不变）
        ledger = self._attachment_ledger()
        if ledger is None or not ledger.enabled:
            self._show_attachment_problem(
                "附件记录没能保存（没有可用的助手目录）：这一轮照常发送，"
                "但重试时无法沿用原附件")
            return
        try:
            result = ledger.record(
                turn_id=turn_id, text=text, display_text=display_text,
                paths=list(live), staged=staged)
        except Exception:  # noqa: BLE001 - 记账是旁路，炸了也不许吞掉这一轮
            log.exception("附件记账失败")
            from . import attachment_store as attachment_store_mod

            result = attachment_store_mod.RecordResult(
                False, "ledger_error",
                reason="附件记录时出现意外错误：这一轮照常发送，但重试时无法沿用原附件")
        if not result.accepted:
            self._show_attachment_problem(
                result.reason or "附件记录没能保存：这一轮照常发送，但重试时无法沿用原附件")
            return
        if result.notes:
            self._show_attachment_problem("；".join(result.notes))
        elif self._notice_persistent:
            # 这一轮已经记下了：上一条"附件不能被确认"的问题不再成立（只撤这一条）。
            self._clear_problem(NOTICE_KIND_PROBLEM)

    # ------------------------------------------------------- A11 附件生命周期
    def _discard_session_attachments(
        self, session_id: str, *, conversation: bool = False
    ) -> object:
        """会话/对话没了 → staged 副本、附件账本、剪贴板快照一起走（D4.5-A11）。

        编排与措辞在 `pet/assistant/attachment_lifecycle.py`（不认 Qt、不认面板状态）：
        失败挂成**持续可见**的问题行（不是 5 秒消失那种），异常一律吞掉——会话文件
        已经删掉了，辅助面失败不许把"已删除"变成半失败。这里只负责把结果留在面板上，
        供读数的人（面板/测试/诊断）查看。
        """
        worker = (
            attachment_lifecycle.discard_conversation
            if conversation else attachment_lifecycle.discard_session
        )
        result = worker(
            self.config, session_id, on_problem=self._show_attachment_problem)
        if result is not None:
            self._last_attachment_discard = result
        return result

    def attachment_discard_report(self):
        """最近一次附件清理的结果（没有就 ``None``）。读数的人只认这一份。"""
        return getattr(self, "_last_attachment_discard", None)

    def attachment_provenance(self) -> list:
        """本会话的附件 provenance（源 + staged 副本各自的 digest/mime/size/引用）。"""
        return attachment_lifecycle.provenance(self.config, self._current_session_id())

    # ------------------------------------------------------------ B1b 草稿
    def _draft_store(self):
        """本会话的草稿存储（**每会话一份**）。没有会话 id / 没有可用目录 → None。

        同一个会话**复用同一个对象**：`DraftStore` 记着"盘上那份就是我刚写的"的
        stat 签名，复用它才能省掉"写完之后为了判坏文件又重读一次"（Windows 上 64KB
        要多花 ~14ms）。换会话就换对象，签名不会串到别人的文件上。
        """
        session_id = self._current_session_id()
        if not session_id:
            return None
        cached = self._draft_store_cache
        if cached is not None and cached.session_id == session_id:
            return cached
        store = draft_store_mod.DraftStore(
            self.config, session_id,
            character_id=str(getattr(self.session, "character_id", "")
                             or session_view.character_id()))
        self._draft_store_cache = store
        return store

    def _composer_state(self) -> tuple:
        """输入区此刻的样子（文字 / 光标 / 附件路径）：存草稿与去重都用这一份。"""
        return (self.input_text(), self.input.textCursor().position(),
                tuple(str(path) for path in self.attachment_paths))

    def _show_draft_problem(self, message: str, *, detail: str = "") -> None:
        """草稿问题也是**持续可见**的那一类（自动消失的失败提示等于没说）。

        与附件问题共用状态行上那一条提示条：它们说的是同一件事——"你眼前这份输入
        有问题，得你自己动手"。键 `PROBLEM_DRAFT` 让"草稿存好了"能把自己那一条撤掉，
        又不会顺手撤掉别人的问题（保存失败、补充未生效都挂在同一行上）。
        """
        self._set_problem(PROBLEM_DRAFT, message, detail=detail)

    def _stash_draft(self) -> bool:
        """把输入区此刻的样子存成本会话草稿。返回"这份草稿确实在盘上"。

        **只在明确时机调用**（切会话之前 / 新建会话 / 关窗 / 隐藏 / 延迟释放 /
        发送失败），这里既没有定时器也没有 `textChanged` 钩子：用户打字期间一次盘
        都不碰。同一个签名重复调也只写一次（`_draft_sig`），所以"隐藏 + 关窗"这类
        连着的时机不会写两遍。

        "发送成功"也走这条：那时输入区已经清空，写一份空草稿就等于把本会话草稿清掉
        （重试路径不清输入区，那份剩下的字仍然是草稿）——两种结果都由输入区此刻的
        真值决定，不靠猜。
        """
        store = self._draft_store()
        if store is None:
            return False
        try:
            text, cursor_pos, paths = self._composer_state()
            sig = (store.session_id, text, cursor_pos, paths)
            if sig == self._draft_sig:
                return True
            refs = [attachment_ref_mod.make_ref(path) for path in paths]
            result = store.write(text, cursor_pos=cursor_pos, refs=refs)
        except Exception:  # noqa: BLE001 - 存草稿是旁路：炸了不许影响打字与发送
            log.exception("草稿保存失败")
            self._draft_sig = None
            self._draft_problem = "存草稿时出现意外错误"
            message, detail = terminal_report.draft_failed_unexpected_text()
            self._show_draft_problem(message, detail=detail)
            return False
        if not result.ok:
            self._draft_sig = None
            self._draft_problem = result.reason or terminal_report.DRAFT_FAILED_STATE
            message, detail = terminal_report.draft_failed_text(result.reason)
            self._show_draft_problem(message, detail=detail)
            return False
        if result.saved:
            # 首轮只有草稿时也要留下会话身份，否则重开会另起 ID，草稿在盘上却不可达。
            if not self._ensure_session_created():
                self._draft_sig = None
                message, detail = terminal_report.draft_session_failed_text()
                self._show_draft_problem(message, detail=detail)
                return False
        self._draft_sig = sig
        self._draft_problem = ""
        if result.notes:
            self._show_draft_problem("；".join(result.notes))
        else:
            # 这次存下来了：上一条"草稿没能保存"的问题不再成立（别人的问题不许跟着走）。
            self._clear_problem(PROBLEM_DRAFT)
        return True

    def _restore_draft(self) -> None:
        """把**这个会话**的草稿填回输入区（文字 + 光标 + 真能用的附件）。

        顺序是硬的：先逐个 `resolve` 确认附件，`OK_ORIGINAL` 才挂回托盘；再有话
        说话。恢复不了的附件一律**丢弃**并持续可见地说清是哪几个、为什么——绝不
        把变了的文件静默挂上去（那等于偷偷换掉用户的输入）。文字与附件互不牵连：
        附件全丢也要把字恢复回来。
        """
        store = self._draft_store()
        if store is None:
            return
        try:
            read = store.read()
        except Exception:  # noqa: BLE001 - 读草稿不许挡住换会话
            log.exception("草稿读取失败")
            self._detach_composer()
            self._show_draft_problem("草稿读不出来（意外错误）：这次没能恢复输入区")
            return
        if read.state == draft_store_mod.READ_DISABLED:
            # 没有草稿通道：不碰输入区（保存侧会如实报"草稿没能保存"）。
            return
        self._detach_composer()
        if read.state == draft_store_mod.READ_MISSING:
            self._report_leftover_draft_problem()
            return
        if read.draft is None:
            self._show_draft_problem(
                f"草稿读不出来：{read.reason}" if read.reason else "草稿读不出来")
            return
        draft = read.draft
        self.set_input_text(draft.text)
        if draft.text:
            self._set_composer_cursor(draft.cursor_pos)
        kept, dropped = [], []
        for ref in draft.refs:
            try:
                result = attachment_ref_mod.resolve(ref)
            except Exception:  # noqa: BLE001 - 一个附件判定失败不许拖垮整份草稿
                log.exception("草稿附件判定失败")
                dropped.append(f"{ref.name or '附件'}：没法确认还是原来那份")
                continue
            if result.ok and result.path:
                kept.append(result.path)
            else:
                dropped.append(result.reason or f"{ref.name or '附件'}：没法再用这一份")
        if kept:
            added = self.add_attachments(kept)
            if len(added) != len(kept):
                dropped.extend(
                    f"{Path(path).name}：挂不回来（见状态行的原因）"
                    for path in kept[len(added):])
        notes = []
        if dropped:
            notes.append(
                "草稿里的这些附件没法恢复，已经去掉：\n"
                + "\n".join(f"· {reason}" for reason in dropped)
                + "\n需要的话重新附上它们再发。")
        if draft.truncated:
            # 保存那一刻就因为太长被截过：重开的人只看到半份，必须知道为什么。
            notes.append(
                f"这份草稿太长，当时只保存了前 {len(draft.text)} 个字（后面的没能留下）。")
        if notes:
            self._show_draft_problem("\n".join(notes))
        if not dropped:
            # 输入区此刻与盘上那份**一模一样**（没有丢附件）：记下签名，下次到点不必再写。
            # 有附件被丢时故意不记——下次到点会照实重写，把"这个附件已经不在草稿里"落定，
            # 用户就不会每次切回来都被同一条提示再说一遍。
            self._draft_sig = (store.session_id,) + self._composer_state()
        self._report_leftover_draft_problem()

    def _report_leftover_draft_problem(self) -> None:
        """上一条会话的草稿**没存下来**：这事换了一条会话仍然成立，必须接着说。

        `_load_session` 会撤掉上一条会话的提示（那是别人的事实），而"这台机器现在
        存不了草稿"不是哪条会话的事实——撤掉它等于把刚刚丢掉的字彻底咽下去。
        A6：它现在和别的问题**并排**显示（一行多条事实），不再因为"屏上已经有一条
        提示"就整句咽掉。
        """
        if not self._draft_problem:
            return
        message, detail = terminal_report.draft_failed_leftover_text(self._draft_problem)
        self._show_draft_problem(message, detail=detail)

    def _detach_composer(self) -> None:
        """换会话/恢复草稿前清场：文字 + 附件芯片都摘掉。

        与 `clear_attachments()` 只差一件事：**不回收**粘贴产生的临时文件。刚存下的
        那份草稿还引用着它们，用户切回来时 `resolve` 要靠它确认"还是原来那份"；
        发送成功那条路仍然走 `clear_attachments()`（那份草稿已经作废，该收就收）。
        残留的临时文件由附件链既有的按年龄懒清扫收走。
        """
        if self.input_text():
            self.set_input_text("")
        if not self.attachment_paths:
            return
        self.attachments.attachment_paths.clear()
        self.attachments.refresh()
        self.attachments.changed.emit()

    def send_message(self, *, steer: bool = False, queue: bool = False) -> None:
        """按发送键。`steer=True` 是**显式插话**、`queue=True` 是**显式排队**（两者互斥）。

        W9-UX §4：忙时的出厂动作是入队（插话是打断，默认只由 `Ctrl+Enter` 送来）；用户把
        那一档改成「立即插话」之后 Enter 就照那一档走、`Ctrl+Enter` 反过来变成排队。

        **两条发送路由（Enter 与 Ctrl+Enter）都从这里走**：命令、待答问题、联网确认三条
        前置分流在下面、先于忙时分支，`steer`/`queue` 只决定忙时做哪一件。任何"直接调
        `queue_message()`"的捷径都会绕过那三条——`Ctrl+Enter` 曾经就是那样：忙时输入
        `/stop` 会被当成一句话排进队列，命令不执行、这一轮也停不下来。
        """
        text = self.input_text().strip()
        # C2：命令先于"忙时插话"判定——`/stop` 恰恰在**忙的时候**最有用，落到插话分支
        # 就会被当成一句话塞进正在跑的那一轮（那是错的行为，不是分支顺序的小事）。
        # 命令本身不产生回合，所以这里清掉输入并直接返回，不走 `_send_text`。
        if text and self._handle_command_text(text):
            return
        # ask_user：有一问在等回答时，这句话**就是那句回答**（不是新回合，也不是忙时
        # 插话）。排在命令之后：等回答的时候 `/stop` 仍然是命令，不能被当成回答送出去。
        if text and self._answer_ask(text):
            self.set_input_text("")
            self.attachments.clear_attachments()
            self._stash_draft()
            return
        if self._offer_web_search(text):
            self._stash_draft()
            return
        # W9-UX：忙时按发送 = 用户选的那一档（出厂是**入队**）；`Ctrl+Enter` 走另一档（K6A）。
        # `queue=True` 优先：同一个键不会同时要两件事，写在这里是让优先级有定义。
        if self._busy:
            if queue:
                self.queue_message(text)
            elif steer or ui_prefs.busy_send_steers(self.config):
                self._offer_steering()
            else:
                self.queue_message(text)
            return
        if not text and not self.attachment_paths:
            return
        # 启动第二刀：预热还在跑（只有真引擎、首帧之后那一小段窗口）时**不就地 import**。
        # 就地 import 会把"打开时的卡顿"原封不动搬到第一次发送上——那正是用户会更恼火
        # 的位置。这里改成：输入原样留在输入框、状态行说清在等什么，预热一完成
        # （`_on_heavy_ready`）就把这句话真的派出去。等待上限就是预热的剩余时间
        # （本机实测整段预热 ≈0.55 s，见报告）。
        if self._service is None and heavy_imports.warm_running():
            self._send_when_ready = True
            self._set_state(
                "正在准备… · 装好引擎就发出去", kind="busy",
                tooltip="首次打开要几百毫秒把助手引擎装上；这句话没有丢，"
                        "装好之后会自动发出去（输入框里还是原文）。")
            return
        self._send_text(text, clear_input=True)

    # ------------------------------------------------------------ 发送准备（P0-2）
    def preparing_attachments(self) -> bool:
        """有没有一个"发送准备"任务在跑（测试/探针读它；只回答问题，不触发动作）。"""
        return self._prepare_job is not None

    def _prepare_attachments(self, paths) -> _PrepareOutcome:
        """把附件取材（校验 + 文本/ZIP/OOXML/PDF/图片 base64）交给 worker 做完。

        **为什么不是"按下发送就直接读"**：`attachment_prompt(strict=True)` /
        `image_payloads(strict=True)` 会同步读文本、解 ZIP/OOXML、解析 PDF、base64
        编码图片（`attachment_tray` 的取材段，单份 `.docx`/PDF 就是几十毫秒到几秒）。
        整段跑在 GUI 线程上，按下发送的那一下面板与会桌宠一起停住。

        现在：GUI 线程只拿一份 `send_snapshot`（纯路径元组，不 stat、不打开文件），
        真正的读取在一条**短命 worker 线程**上（`prepare_send_payload`），结果经
        `_PrepareHop` 的排队信号回到 GUI 线程。

        **等待也是在事件循环里等**（`QEventLoop.exec()`）：控制权交回 Qt，重绘、输入、
        既有定时器（桌宠心跳/思考面板节流）照常跑，CPU 也不会占着。这不是"换一种方式
        卡住"——`tests/test_assistant_p0_attachment_async.py` 用心跳定时器与
        `process_time` 两把尺量它：慢解析 300 ms 期间心跳照常跳、最长一次不看界面在
        20 ms 量级、CPU 不随时间线性增长。

        三条纪律：

        * **单飞**：同一时刻只允许一个准备任务（第二个请求直接拒绝，不起第二条线程）；
        * **可中断**：关窗/停止/切会话都把 `_prepare_interrupt` 立起来，等待立刻收手，
          迟到的结果按令牌丢掉——绝不投递进一个已经不要它的回合；
        * **可超时**：超过 `ATTACHMENT_PREPARE_TIMEOUT` 就这一句不发并如实说原因，
          输入与附件都留着。

        第四条（Astra 2026-11-01 P1）：任务**绑定会话与输入代次**。等待是嵌套事件循环，
        期间用户可以点侧栏另一条会话或按「新对话」；结果回来时先核对
        `(会话 id, 输入代次)` 还是不是按下发送那一刻的那一对，不是就返回
        `stale=True`——调用方据此原样收手（不派发、不清输入、不写草稿）。
        """
        if self._prepare_job is not None:
            return _PrepareOutcome(reason="上一句的附件还在读，等它读完再发这一句",
                                   kind="busy")
        snapshot = send_snapshot(paths)
        if not snapshot:
            # 纯文字也过单飞闸口，放行后无需启动取材线程。
            return _PrepareOutcome(payload=AttachmentSendPayload())
        self._prepare_interrupt = ""
        self._prepare_seq += 1
        token = self._prepare_seq
        hop = _PrepareHop()
        hop.finished.connect(
            self._on_attachments_prepared, Qt.ConnectionType.QueuedConnection)
        job = {"token": token, "payload": None, "hop": hop,
               "context": self._prepare_context()}
        self._prepare_job = job
        previous = (self.state_text(), str(self.state_label.property("state") or ""))
        self._set_state(
            PREPARE_STATE_TEXT, kind="busy",
            tooltip="正在读附件（大文件 / PDF / Word 要一两秒）；界面照常能用。")

        def work() -> None:
            try:
                payload = prepare_send_payload(snapshot)
            except Exception as exc:  # noqa: BLE001 - worker 里任何异常都变成一句人话
                payload = AttachmentSendPayload(
                    error=f"附件没能读完（{type(exc).__name__}）", paths=snapshot)
            hop.finished.emit(payload, token)

        import threading  # 与 `undo_turn` / `_begin_command_confirmation` 同一口径

        threading.Thread(
            target=work, name="assistant-attach-prepare", daemon=True).start()
        payload = self._await_prepared(job)
        self._prepare_job = None
        if not send_prep_mod.context_matches(job.get("context"), self._prepare_context()):
            # 会话已经被切走（新建 / 侧栏选中 / 重开）：这一句不属于眼前这份输入，
            # 结果到没到都一样不派发（材料随 worker 线程结束释放，输入区与草稿不动）。
            return self._stale_outcome(previous)
        if payload is None:
            reason = self._prepare_interrupt or PREPARE_TIMEOUT
            # 关窗之后状态行没人看，但把 kind 交给调用方仍然一致地与它说的那件事相符。
            return _PrepareOutcome(
                reason=reason,
                kind=STATE_FAILED if reason == PREPARE_TIMEOUT else "stopped")
        # 取材成功：状态行还原成准备之前那一句（随后派发会写成「正在处理…」）。
        self._set_state(previous[0], kind=previous[1])
        return _PrepareOutcome(payload=payload)

    def _prepare_context(self) -> tuple:
        """这一份输入的**身份**：哪条会话 + 第几代输入区（见 `_composer_epoch`）。"""
        return send_prep_mod.context_of(
            self._current_session_id(), self._composer_epoch)

    def _stale_outcome(self, previous) -> _PrepareOutcome:
        """结果作废（会话已切走）：顺手把状态行还给**现在**这条会话。

        只在状态行仍然是准备那一句时还原：切页 / 刷新 / 别的失败已经把话换掉的时候，
        这里绝不覆盖别人已经说过的事实（"谁最后写谁负责"）。
        """
        if self.state_text() == PREPARE_STATE_TEXT:
            self._set_state(previous[0], kind=previous[1])
        return _PrepareOutcome(
            reason=PREPARE_CONTEXT_SWITCHED, kind="stopped", stale=True)

    def _await_prepared(self, job):
        """在事件循环里等这一个准备任务回来；→ payload 或 None（被中断/超时）。

        等待是**真的在事件循环里睡**，不是空转：`QEventLoop.exec()` 把控制权交给 Qt
        （重绘 / 输入 / 桌宠心跳照常跑，CPU 不涨），worker 的排队信号一到就 `quit()`。
        超时由一个**一次性**定时器兜底（每次发送一个、跑完就停，不是常驻定时器）。

        别把它写成 `while ...: processEvents(...)`：队列空的时候 `processEvents` 立刻
        返回，那个形状是**空转**（实测：300 ms 的等待烧掉 281 ms CPU）。这条注释就是
        为了不让下一个人把它改回去。
        """
        from PySide6.QtCore import QEventLoop, QTimer

        if job["payload"] is not None or self._prepare_interrupt:
            return job["payload"]
        loop = QEventLoop()
        job["loop"] = loop
        guard = QTimer(self)
        guard.setSingleShot(True)
        guard.setInterval(int(ATTACHMENT_PREPARE_TIMEOUT * 1000))
        guard.timeout.connect(self._on_prepare_deadline)
        guard.start()
        try:
            loop.exec()
        finally:
            guard.stop()
            guard.deleteLater()
            job.pop("loop", None)
        return job["payload"]

    @staticmethod
    def _release_prepare_loop(job) -> None:
        """把等在这一个任务上的事件循环叫醒（结果到了 / 被取消 / 超时，都走这里）。"""
        loop = job.get("loop") if isinstance(job, dict) else None
        if loop is not None:
            loop.quit()

    def _on_prepare_deadline(self) -> None:
        """等待超时：这一句不发，并让等待立刻收手（原因由调用方如实上屏）。"""
        self._prepare_interrupt = PREPARE_TIMEOUT
        self._release_prepare_loop(self._prepare_job)

    def _on_attachments_prepared(self, payload, token) -> None:
        """worker 做完了（GUI 线程）：把结果放进**当前那一个**任务，别的什么都不做。"""
        job = self._prepare_job
        if job is None or job.get("token") != token or self._prepare_interrupt:
            # 关窗/停止/超时之后迟到的结果：一个字都不投（这就是"不投进已死回合"）。
            return
        if not send_prep_mod.context_matches(job.get("context"), self._prepare_context()):
            # 会话已经换过（切走那一步本该立 interrupt，这里是第二道闸）：结果不投，
            # 等待方**立刻**收手（否则它要把 30 秒超时坐满），按 stale 结算。
            self._release_prepare_loop(job)
            return
        job["payload"] = payload
        self._release_prepare_loop(job)

    def _cancel_attachment_prepare(self, reason: str) -> bool:
        """把在途的发送准备作废（关窗 / 停止）。返回是否真的取消了一个。"""
        job = self._prepare_job
        if job is None:
            return False
        self._prepare_interrupt = str(reason or PREPARE_STOPPED)
        # 令牌与任务都不动：等待方看见 interrupt 立刻收手，之后由它把任务清掉；
        # 迟到的结果在 `_on_attachments_prepared` 里按 interrupt 丢掉。
        self._release_prepare_loop(job)
        return True

    def _report_prepare_abort(self, outcome) -> None:
        """准备没成功：一句人话说清"这一句没发出去"，并且说明输入/附件都还在。"""
        reason = str(getattr(outcome, "reason", "") or "")
        if not reason:
            return
        self._set_state(
            f"这一句没有发出去：{reason}（输入与附件都还在）",
            kind=str(getattr(outcome, "kind", "") or STATE_FAILED),
            tooltip="这一轮没有派发，可按上面的提示处理后再发送。")

    def _settle_prepare_release(self) -> None:
        """准备收尾：**隐藏中等释放**的面板此刻可能已经彻底终态，补一次释放判定。

        隐藏发生在准备进行中时（关窗 = 只隐藏），`_hide_while_busy` 排的那次释放会被
        "还有准备任务"挡住；准备结束之后必须再问一次，否则那个窗口会一直挂在内存里。
        """
        if self._prepare_job is not None:
            return
        if not getattr(self, "_hidden_while_busy", False):
            return
        QTimer.singleShot(0, self, self._maybe_schedule_deferred_release)

    # ------------------------------------------------------------ 忙时插话（K6A）
    def steering_pending(self) -> int:
        """这一轮还排着几条补充（0 = 没有；状态行与证据脚本读这个数）。"""
        queue = self._steering
        return 0 if queue is None else queue.pending_count

    def _offer_steering(self) -> bool:
        """忙时按下发送：把这句话（可带附件）插进**正在跑的这一轮**。

        顺序是硬要求：先把该拒的都拒掉（附件坏了 / 超限 / 这一轮已经结束），再说
        界面——被拒时输入与附件托盘**原样留着**、屏上不多一格，原因贴在提示条上。
        接受之后才清空输入、才上屏，而且气泡排在回答**之前**（回答确实会看到它）。
        """
        lane = getattr(self, "_harness_lane", None)   # R2-Wiring：steering 提交
        if lane is not None and lane.turn is not None:
            return lane.offer_steering()
        queue = self._steering
        if queue is None or queue.closed:
            self._flash_attachment_notice("这一轮已经结束了，这句话没有插进去")
            return False
        text = self.input_text().strip()
        # P0-2：与 `_send_text` 同一条纪律——GUI 线程只拿快照，取材在 worker 上做。
        attachment_paths = self.attachments.send_snapshot()
        attachment_names = [path.name for path in attachment_paths]
        if not text and not attachment_names:
            return False
        outcome = self._prepare_attachments(attachment_paths)
        if outcome.payload is None:
            if outcome.stale:
                # Astra P1：准备期间会话被切走——这一句作废，且不碰这条会话的输入区。
                self._settle_prepare_release()
                return False
            # 取材没成功（被停止/关窗/超时/单飞）：保留输入与附件，不入队。
            self._report_prepare_abort(outcome)
            self._settle_prepare_release()
            return False
        payload = outcome.payload
        if payload.problems:
            self._show_attachment_problem(
                "；".join(payload.problems), kind=NOTICE_KIND_ATTACHMENT)
            return False
        if payload.error:
            # 取材失败：保留输入、不入队（不把失败描述当成用户说的话送进请求）。
            self._show_attachment_problem(str(payload.error), kind=NOTICE_KIND_ATTACHMENT)
            return False
        display_text = text or "请查看附件"
        if attachment_names:
            display_text += "\n\n附件：" + "、".join(attachment_names)
        request_text = text or "请分析这些附件。"
        if payload.prompt:
            request_text += "\n\n" + payload.prompt

        message = ChatMessage(ROLE_USER, display_text)
        # K6B1 P1-1：**先持久保存**正文与受控附件，成功之后才允许清空输入/上屏。
        store = getattr(self._journal, "supplements", None)
        if store is None:
            self._flash_attachment_notice(
                "补充的本地保存不可用，这句话没有加入（输入与附件原样保留）")
            return False
        try:
            saved = store.offer(
                display_text=display_text,
                request_text=request_text,
                message_id=message.message_id,
                turn_id=self._steering_turn_id,
                attachments=list(attachment_paths),
            )
        except Exception:  # noqa: BLE001 - 存储失败必须保留输入
            log.exception("补充持久保存失败")
            self._flash_attachment_notice(
                "补充没能安全保存，这句话与附件都留在输入区")
            return False
        if not saved.accepted:
            self._flash_attachment_notice(
                saved.reason or "补充没能安全保存，这句话留在输入区")
            return False
        result = queue.offer(
            display_text=display_text,
            request_text=request_text,
            images=tuple(payload.images),
            message_id=message.message_id,
            turn_id=self._steering_turn_id,
            session_id=self._current_session_id(),
        )
        if not result.accepted:
            # 队列拒绝（极少数：身份/上限在两次校验之间变化）：撤掉刚写的保存。
            try:
                store.settle(message.message_id, disposition="rejected")
            except Exception:  # noqa: BLE001
                log.exception("撤掉未入队的补充保存失败")
            self._flash_attachment_notice(result.reason)
            return False

        self._steering_pending[message.message_id] = message
        self._steering_bubbles[message.message_id] = self._add_bubble(
            ROLE_USER, display_text, before=self._answer_bubble())
        if self._journal is not None:
            # K6B1：offer 也是事实——最终没注入的那条，恢复侧要能说清"有几条没生效"。
            self._journal.note_steering(
                journal_mod.STEERING_OFFERED, message.message_id)
        if self.input_text().strip() == text:
            self.set_input_text("")
        # Astra P1：与 `_send_text` 同一条快照纪律（收走的是**这一条补充**带的附件）。
        self._release_sent_attachments(attachment_paths)
        # B1b：插话成功 = 这句话已经进了这一轮，本会话草稿随之作废（写空草稿 = 清掉）。
        self._stash_draft()
        self._set_state(
            f"正在处理… · 补充已排队（{self.steering_pending()}）", kind="busy",
            tooltip="这句会在下一次模型请求前插进这一轮；如果回答已经开始，它会在答完后"
                    "作为一个后续回合处理。")
        return True

    def _on_steering_sent(self, message_id: str) -> None:
        """provider 提交成功（这条补充**已随本轮请求发出**）：立刻落盘，顺序 `U0,S1`。

        「已发出」不等于「模型已经看到」——请求可能失败、响应可能未知，所以状态行只说
        "已随本轮请求发出"。事件只带 message id，正文在本窗的账本里；重复事件按
        "已经落过盘"处理，不重复 append。
        """
        key = str(message_id or "")
        message = self._steering_pending.get(key)
        if message is None:
            return
        if not self._persist_message(message):
            return   # 被 writer 拒写：账本与待取副本原样留着（不算已处理）
        self._steering_pending.pop(key, None)
        self._steering_bubbles.pop(key, None)
        self._set_state(
            "正在处理… · 补充已随本轮请求发出", kind="busy",
            tooltip="这句已经并进本轮请求（响应还没回来时，不代表模型已经读过）。")

    def _settle_steering(self) -> tuple[list, list]:
        """向队列**结算**补充：→ (已随本轮请求发出的, 还没发出的)。

        面板自己的账本只保存"还没落盘的消息对象"；哪条算发出、哪条算没发，一律问队列
        （`state_of`）：事件可能因为消费端被关闭（GeneratorExit）而永远送不到，终态不能
        靠"我收到过哪些事件"猜。
        """
        queue = self._steering
        entries = list(self._steering_pending.items())
        if not entries:
            return [], []
        if queue is None:
            return [], entries
        sent: list = []
        unsent: list = []
        for message_id, message in entries:
            target = sent if queue.state_of(message_id) == "sent" else unsent
            target.append((message_id, message))
        return sent, unsent

    def _persist_steering_entries(self, entries, *, collect_bubbles: bool = False) -> list:
        """按给定顺序落盘这些补充；**只**把真的落盘了的那些从账本里摘掉（被存储层拒绝
        的留在待发账本与待取存储里：没进会话就不算"已处理"，也不能当已发出的正文）。
        """
        bubbles = []
        for message_id, message in entries:
            if not self._persist_message(message):
                continue
            self._steering_pending.pop(message_id, None)
            bubble = self._steering_bubbles.pop(message_id, None)
            if collect_bubbles and bubble is not None:
                bubbles.append(bubble)
        return bubbles

    def _retain_messages(self, entries) -> int:
        """未发出的补充：落盘保留（在旧回答之后）并把气泡挪到回答之后。返回条数。"""
        entries = list(entries)
        if not entries:
            return 0
        bubbles = self._persist_steering_entries(entries, collect_bubbles=True)
        self._move_bubbles_after(self._answer_bubble(), bubbles)
        return len(entries)

    def _cancel_steering(self):
        """停止优先：先把队列收口（未注入的再也不许生效），再停模型流。"""
        queue = self._steering
        if queue is None:
            return ()
        try:
            return queue.cancel()
        except Exception:  # noqa: BLE001 - 收口失败按已收口处理，不许拦住停止
            log.exception("补充队列收口失败（按已收口处理）")
            return ()

    def _after_answer_supplements(self, unsent, *, blocked: bool = False) -> tuple[str, int]:
        """旧回答落盘之后处理还没发出的补充 → `(outcome, count)`。

        三种结果必须分得开（P2-2）：`none` 本来就没有；`followup` 已经开出去了；
        `retained` 队列已被收口（停止先到）所以保留、不重发；`failed` 后续回合**启动
        失败**——补充已保留，必须如实说，不许被"完成"盖过去。

        `blocked`（这一轮已被存储层拒写）时只原样保留补充，绝不拿它去开后续回合。
        """
        unsent = list(unsent)
        if not unsent:
            return "none", 0
        if blocked:
            return "retained", self._retain_messages(unsent)
        queue = self._steering
        try:
            batch = queue.take_followup() if queue is not None else ()
        except Exception:  # noqa: BLE001 - 取不到按"保留"处理，不许把补充丢了
            log.exception("取后续补充失败（按保留处理）")
            return "retained", self._retain_messages(unsent)
        if not batch:
            # 队列已经收口（典型：completed 已排队、GUI 还没处理时用户按了停止）：
            # 保留在旧回答之后（U0,A0,S1），但**不**自动开后续回合。
            return "retained", self._retain_messages(unsent)
        if self._start_followup_turn(batch):
            return "followup", len(batch)
        return "failed", len(batch)

    def _start_followup_turn(self, batch) -> bool:
        """把迟到的补充变成**一个**后续回合（多条合并成一回）。返回是否真的开出去了。"""
        entries = [
            (item.message_id,
             self._steering_pending.get(item.message_id)
             or ChatMessage(ROLE_USER, item.display_text))
            for item in batch
        ]
        messages = [message for _message_id, message in entries]
        request_text = "\n\n".join(item.request_text for item in batch)
        display_text = "\n\n".join(item.display_text for item in batch)
        images = [image for item in batch for image in item.images]
        try:
            # 装配发生在迟到消息落盘**之前**：这样它们不会在请求正文里重复出现一遍。
            write_bridge = self._make_write_bridge()
            plan = turn_mod.prepare_turn(
                self.config, user_text=request_text, session=self.session,
                display_text=display_text, image_payloads=images or None,
                # P0-1：提炼输入是这些补充**上屏的那句**（`request_text` 里带附件正文）。
                memory_extract_text=display_text,
                user_message=messages[0],
                write_confirmer=write_bridge,
            )
        except Exception:  # noqa: BLE001 - 装配失败要如实显示，不能静默
            log.exception("后续回合装配失败（保留补充，不自动重试）")
            self._retain_messages(entries)
            return False
        self._write_bridge = write_bridge

        # 落盘顺序 `U0,A0,S1,S2`：回答已经在上一步落过，这里按 offer 顺序补上迟到的
        # 用户消息，然后用**既有的**消息身份开一个新回合（不 append 第二遍）。
        assistant_bubble = self._answer_bubble()
        bubbles = self._persist_steering_entries(entries, collect_bubbles=True)
        self._move_bubbles_after(assistant_bubble, bubbles)
        if self._persistence_rejected:
            # 补充自己没落盘：不派发（否则后续回合挂在一条不进会话的问句上），拒绝事实
            # 由 `_on_finished` 并进旧轮的写盘屏障（那才是这一轮的交付结论）。
            return False
        # P2-1：摘要调度改用**落盘之后**的会话快照——本次批次让历史跨过压缩阈值时，
        # 按旧快照判断会漏触发或切错 keep-recent 位置；请求正文仍是 plan.messages。
        schedule_plan = replace(plan, session=self.session)

        self._set_busy(True)
        self._set_state(
            "正在处理… · 补充已转入后续回合", kind="busy",
            tooltip=f"有 {len(batch)} 条补充在回答开始之后才到，已经作为后续回合接着处理。")
        try:
            self._dispatch_turn(
                plan, persist_user_message=False, reset_session=False,
                schedule_plan=schedule_plan)
        except Exception:  # noqa: BLE001 - 派发炸了：补充已经落盘，如实报"没启动"
            log.exception("后续回合派发失败（补充已保留）")
            self._set_busy(False)
            return False
        return True

    def _dispatch_turn(self, plan, *, persist_user_message: bool = True,
                       reset_session: bool = True, before_send=None,
                       schedule_plan=None, recovery=None) -> str:
        """把装好的回合真正发出去（手打、「重试」、迟到后续共用这一段）。

        K6B1 P2-7：在清输入/启动 worker **之前**先落一个很小的 pending-turn 标记
        （session 内的 dispatch intent）。它不复制正文，只回答"这条用户提交已经进入
        派发"；provider 的 `turn_started` 是随后在生成线程写的完整 journal。两者
        之间崩溃也能恢复，且 GUI 不必等完整 journal 的磁盘成本。

        `recovery=(old_journal, recovery_id, view)` 时：新回合真的派出去了才提交旧卡；
        提交失败会停下新回合，旧卡保留（不假装成功）。
        """
        self._active_run_id = plan.run_id        # B1：先于任何落盘登记（用户消息紧跟着就落盘）
        if reset_session:
            self.session = plan.session
        self._unwritten_turn_messages.clear()
        self._persistence_rejected = False
        self._delivery_save_failed = False
        if persist_user_message:
            # writer 必须先接受用户消息；被拒绝就不启动 worker，也不清空输入。
            if not self._persist_messages([plan.user_message], run_id=plan.run_id):
                raise RuntimeError("session save rejected")
        # P2-7：dispatch intent 必须先于"清空输入"与 worker 启动；写失败就不启动。
        if plan.journal is not None:
            if not plan.journal.record_dispatch_intent():
                raise RuntimeError("pending-turn intent write failed")
        if persist_user_message:
            self._add_bubble(ROLE_USER, plan.user_message.content, enter=True)
        self._add_bubble(ROLE_ASSISTANT).set_state(STATE_STREAMING)
        # K6A：本回合的补充队列（`prepare_turn` 装配；工具关闭时也存在）。
        self._steering = plan.steering
        self._steering_turn_id = str(plan.user_message.message_id or "")
        # K6B1：本回合的事件流水。**首笔完整写在生成线程**（provider 在首个请求前落
        # `turn_started`）；GUI 只先落上面那个很小的 dispatch intent。
        self._journal = plan.journal
        if before_send is not None:
            before_send()

        # K7：本回合的用量计量器（`prepare_turn` 装配；provider 在生成线程上报）。
        # P1：上一轮没写进侧车的差额先接管过来（跨回合仍然恰好一次入账）。
        self._adopt_unflushed_usage(self._usage, plan.usage)
        self._usage = plan.usage
        # P2-4：**派发即换账**。上一轮的"本轮"读数到此为止——新回合的 meter 还是空的，
        # 立刻刷成「本轮 未提供 · 累计 …」，不能让它顶着上一轮的数字过一整轮
        # （自动 follow-up 也走这条路径）。
        self.refresh_usage()
        request_id = uuid.uuid4().hex
        self._active_request_id = request_id
        self._turn_serial += 1
        self._active_runtime = plan.runtime
        # D3 接线：**真派发之前**把这一轮登记成 job（任务中心与关窗回看都靠它）。
        # 位置就在 `service.send` 前一行：提交意图与 journal 都已经落盘，所以"登记"与
        # "真的开始跑"之间没有可观察的空档；反过来说，登记失败也不拦这一轮（旁路）。
        self._register_turn_job(plan)
        try:
            self.service.send(plan.messages, plan.provider_config, request_id=request_id)
        except Exception:
            # 没有 worker 真正接手：撤掉 dispatch intent，避免重开时多出一条幽灵回合；
            # 旧恢复卡（如果有）保持不动。
            # 任务也一样：派发失败必须当场结算，绝不留一条永远"运行中"的记录。
            self._settle_turn_job("failed", error="这一轮没有启动（派发失败）")
            if plan.journal is not None:
                try:
                    journal_mod.clear_dispatch_intent(
                        self.config, plan.journal.session_id, plan.journal.turn_id)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if recovery is not None:
            old_journal, recovery_id, view = recovery
            committed = False
            try:
                committed = bool(old_journal is not None
                                 and old_journal.commit_recovery(recovery_id))
            except Exception:  # noqa: BLE001 - 恢复提交失败不假装成功
                log.exception("恢复动作 committed 写入失败")
                committed = False
            if not committed:
                # 新回合已经派出去了，但旧卡没消费成功：停下新回合，旧卡保留。
                try:
                    self.service.stop()
                except Exception:  # noqa: BLE001
                    log.exception("恢复提交失败后停止新回合失败")
                if plan.journal is not None:
                    plan.journal.note_cancel(source="recovery")
                raise RuntimeError("recovery commit failed")
            self._drop_recovery_card()
            self._settle_old_recovery_supplements(view, "recovery_committed")
        # 发送侧滚动摘要（与 AI 对话同一条纪律：只改发给模型的那一份，原文不动）。
        # 助手没有扮演状态 → roleplay_active=False，不抽取扮演字段。
        try:
            scheduled = turn_mod.schedule_compaction_for(
                self.config, plan if schedule_plan is None else schedule_plan,
                store=self.store, provider=self.service.provider,
                on_summary=self.compaction_applied.emit,
            )
        except Exception:  # noqa: BLE001 - 压缩是旁路，坏了不许影响对话
            log.exception("助手摘要调度失败（已跳过）")
            scheduled = False
        # K7：真的安排上了才说"正在压缩"，之后由 `_poll_compaction` 读真实状态收口。
        if scheduled:
            self._note_compaction_started(plan.session.session_id)
        return request_id

    def _send_text(self, text: str, *, clear_input: bool = False,
                   parse_commands: bool = True, attachment_paths=None) -> bool:
        """一条回合的发送主体（手打与「重试」共用）。返回这一轮是否真的派出去了。

        附件是**本条消息的一部分**（与 AI 对话同一条口径，`pet/chat/widgets.py::ChatComposer`）：

        - 喂给模型的那段（`request_text`）带文本附件内容；图片走既有的 image_url 段；
        - 落盘/上屏那句（`display_text`）只写用户看得懂的话 + 附件名，所以消息里
          永远看得出这条发过什么文件；
        - 发送后托盘清空（只回收我们自己的剪贴板临时文件，原文件一个字节都不动）；
        - 派发之前先把附件落成有界引用（B1a），失败只报不拦。

        B1b：这条函数的**每一个出口**都顺手把草稿对齐到输入区此刻的真值——
        失败路径（下面五处 `return False`）时用户那半句话还在，于是草稿也还在；
        成功路径时输入区已经清空，于是本会话草稿被清掉（重试不清输入区，那份剩下
        的字仍然算草稿）。不靠"记住我发过什么"，只靠输入区本身。

        4.5.0 P0-2：**附件取材不在 GUI 线程上做**。这里只拿一份快照
        （`AttachmentTray.send_snapshot()`：纯路径元组，不 stat、不打开文件），
        然后把校验 + 文本/ZIP/OOXML/PDF/图片 base64 整段交给 worker
        （`_prepare_attachments`）；等待期间事件循环照常跑。取回来的是纯数据
        （`AttachmentSendPayload`），装配与派发仍在 GUI 线程——不跨线程建 Qt 对象。
        """
        text = str(text or "").strip()
        # 快照就是这一轮的附件集合：之后用户往托盘里加/减文件不会改变这一句的内容。
        # `attachment_paths` 给的是**队列派发**那一次带进来的那一份（托盘早已空着）。
        attachment_paths = (tuple(attachment_paths) if attachment_paths is not None
                            else self.attachments.send_snapshot())
        attachment_names = [path.name for path in attachment_paths]
        if not text and not attachment_names:
            return False
        # C2：斜杠命令在 `_handle_remember` **之前**分叉——两者都是"本地指令不进模型"
        # 的同一条通道，命令排在前面是因为它是**界面动词**（开新对话/进历史/停止），
        # 不该被记忆指令的 `记住：` 前缀规则抢先判一次。这一步在附件校验之前：
        # 一个坏附件不该把 `/stop` 挡下来（它跟附件没有任何关系）。
        # `parse_commands=False` 是重试入口用的：重跑上一句是"再来一次对话"，
        # 不是"再执行一次命令"（重跑 /new 是另一种语义，绝不许在这里发生）。
        if parse_commands and self._handle_command_text(text):
            return False
        # 校验 + 取材**一次做完**（旧实现在这里先 `validation_problems()` 再
        # `attachment_prompt/image_payloads`，三笔全是 GUI 线程上的文件 IO）：
        # 顺序不变（校验先于取材、都先于"记住："），只是搬到了 worker 上。
        outcome = self._prepare_attachments(attachment_paths)
        if outcome.payload is None:
            if outcome.stale:
                # Astra P1：准备期间会话被切走——这一句作废，但**不许**动眼前这条会话的
                # 输入区与草稿（它的草稿是它自己的事实，不是这里失败收尾的垃圾场）。
                self._settle_prepare_release()
                return False
            self._report_prepare_abort(outcome)
            self._settle_prepare_release()
            self._stash_draft()  # B1b 时机 6：没发出去的这一句，草稿必须还在
            return False
        payload = outcome.payload
        if payload.problems:
            # 添加后被删除/改坏/变大：本地明确拒绝发送，不让模型点评一份没读到的东西。
            self._show_attachment_problem(
                "；".join(payload.problems), kind=NOTICE_KIND_ATTACHMENT)
            self._stash_draft()  # B1b 时机 6：被拒的这一次也要把草稿留住
            return False
        if payload.error:
            # 校验之后、取材之前文件又变了：本地停下，不把失败描述当正文送给模型。
            self._show_attachment_problem(str(payload.error), kind=NOTICE_KIND_ATTACHMENT)
            self._stash_draft()  # B1b 时机 6
            return False
        self.refresh_status()
        # 首次发送要用的两条只读查询（provider 配置 / 执行器装配）在这里兜一次：
        # 预热完成与用户按下发送之间隔着一次 80 ms 轮询，可能正好被抢在缝里。幂等。
        self._ensure_lookup_warm()
        if self._handle_remember(text):
            # 这句话已经变成一条记忆指令（输入区已清空）：这份草稿作废。
            self._stash_draft()
            return False
        display_text = text or "请查看附件"
        if attachment_names:
            display_text += "\n\n附件：" + "、".join(attachment_names)
        request_text = text or "请分析这些附件。"
        if payload.prompt:
            request_text += "\n\n" + payload.prompt
        # ask_user：本回合的**呈现器**（工具在别的线程上问，只能把问题投递回这里）。
        # R2-Wiring：换引擎就换整条发送路径。位置在命令分叉 / `记住：` / 附件取材**之后**：
        # 前两者是本地动词（换引擎也要照旧），后者给出的文本附件正文与图片清单正是 Harness
        # 上下文要映射的东西（图片没法用线缆表达，接线层会当面说，不静默丢）。
        lane = harness_lane_mod.dispatch_lane_for(self)
        if lane is not None:
            # 交原话：附件正文由接线层追加一次（两处都拼会重复注入同一段文件内容）；
            # 快照也一起交过去：附件进工作区、记账、成功后清场认的都是**这一份**。
            return lane.send_text(text, display_text=display_text,
                                  attachment=payload, clear_input=clear_input,
                                  attachment_paths=attachment_paths)
        # 每回合新建一个：票据跟着回合走，旧回合的桥接对象不许把问题送进新回合。
        ask_bridge = self._make_ask_bridge()
        write_bridge = self._make_write_bridge()
        try:
            plan = turn_mod.prepare_turn(
                self.config, user_text=request_text, session=self.session,
                display_text=display_text, image_payloads=list(payload.images) or None,
                # P0-1：档 B 提炼只认用户**看得见的那句话**（附件正文/图片 base64 不进记忆）
                memory_extract_text=text,
                ask_user=ask_bridge,
                # 写授权：本回合的写确认面（档位是 `confirm` / `workspace` 覆盖写时才会真的问到）。
                write_confirmer=write_bridge,
            )
        except Exception as exc:  # noqa: BLE001 - 装配失败要如实显示，不能静默
            log.exception("助手回合装配失败")
            self._set_state("失败", kind=STATE_FAILED, tooltip=f"失败：{exc}")
            self._stash_draft()  # B1b 时机 6
            return False
        # 装配成功才把它们登记成"本回合的呈现器/确认面"：装配失败时不留下指向死回合的桥。
        self._ask_bridge = ask_bridge
        self._write_bridge = write_bridge
        # B1a：这一轮的附件落成**有界引用**（每会话一份账本）。必须在清空前读托盘
        # ——剪贴板临时文件会在 `_prepare_composer` 里被收回。记账是旁路：失败只报
        # 不拦，对话照常发出去（重试时无法沿用原附件这件事会被说出来）。
        # Astra P1：记的是**按下发送那一刻的快照**（`attachment_paths`），不是此刻的
        # 托盘——准备期间用户还能往托盘里再加文件，那些没进这一轮的请求。
        self._record_turn_attachments(
            turn_id=str(plan.user_message.message_id or ""),
            text=text, display_text=display_text, paths=attachment_paths)

        def _prepare_composer() -> None:
            # Astra P1：清场也认同一份快照。准备期间用户可能又打了字、又拖了文件；
            # 这里只收走**这一轮真的发出去的那一份**，剩下的原样留给用户。
            if clear_input and self.input_text().strip() == text:
                self.set_input_text("")
            self._release_sent_attachments(attachment_paths)
            self._set_state("正在处理…", kind="busy")
            self._set_busy(True)
            self._sync_header_title()

        attachment_refs = list(self.attachment_paths)
        # B1b：派发失败要把字还回输入区，连光标一起还（`setPlainText` 会把它打回行首）。
        composer_cursor = self.input.textCursor().position()
        # P2 接线（working）：**真派发之前**发一条"桌宠在干活"。放在这里而不是"按下
        # 发送"那一层，是因为本方法是三个入口（手打 / 重试 / 预热就绪补发）共用的唯一
        # 真派发点，而忙时插话根本走不到这里（`send_message` 先分叉给 steering）——
        # "同一回合不重发 working"因此是结构性的，不靠调用方记性。
        self._mirror_publish(_MIRROR_WORKING)
        try:
            self._dispatch_turn(plan, before_send=_prepare_composer)
        except Exception as exc:  # noqa: BLE001 - 派发失败必须保留用户输入
            log.exception("助手回合派发失败")
            self._set_busy(False)
            if not self.input_text().strip():
                self.set_input_text(text)
                self._set_composer_cursor(composer_cursor)
            missing = [str(path) for path in attachment_refs if Path(path).is_file()]
            if missing and not self.attachment_paths:
                try:
                    # 派发失败后的恢复：把用户原来挂着的那几份放回去，不走能力判定。
                    self.attachments.add_attachments(missing, user_initiated=False)
                except Exception:  # noqa: BLE001
                    log.exception("派发失败后恢复附件失败")
            self._set_state(
                "失败", kind=STATE_FAILED,
                tooltip=f"这一轮没有启动：{exc}；输入与附件已保留")
            # 桌宠侧已经收到"在干活"，而这一轮根本没派出去：必须收口成失败，
            # 否则它会一直忙到下一次状态覆盖（面板这一侧说的是「失败」，两边要一致）。
            self._mirror_publish(_MIRROR_FAILED)
            self._stash_draft()  # B1b 时机 6：派发失败，草稿必须还在
            return False
        # B1b：这一轮真的派出去了——输入区已清空 → 写空草稿 = 清掉本会话草稿；
        # 若输入区还有内容（重试路径不清输入），那份内容仍然是草稿。
        self._stash_draft()
        return True

    def _handle_remember(self, text: str, *, shown: str = "") -> bool:
        """「记住：…」是**本地指令**，不发给模型（与 AI 对话同一口径）。

        返回 True 表示这条输入已经被指令吃掉（不再走回合装配）。

        ``shown`` 只改**显示**：`/remember x` 走同一条内核，但气泡与会话里留的是用户
        打的那一行（`/remember x`），不是合成出来的 `记住：x`。语义、落盘、凭据闸、
        去重全在下面这一份里，一个字都没复制。
        """
        from ..chat.memory import parse_remember_command
        # 启动第二刀：记忆指令/钉记忆是**用户动作**才走的路径，两个入口各自函数级 import
        # （`pet.assistant.notes` 会带进 `pet.chat.memory` → `pet.proactive`）。
        from . import notes as notes_mod

        command = parse_remember_command(text)
        if command is None:
            return False
        display = shown or text
        reply = notes_mod.remember(session_view.memory(self.config), str(command))
        self._add_bubble(ROLE_USER, display)
        self._add_bubble(ROLE_ASSISTANT, reply)
        self._append_turn_to_session(display, reply)
        self._set_state("已记下" if "记住" in reply else "没记下")
        self.set_input_text("")
        # 指令是本地操作、不发给模型：挂着的附件随之清空（与聊天窗同一口径）
        self.attachments.clear_attachments()
        return True

    def _append_turn_to_session(self, user_text: str, reply: str) -> None:
        """把一问一答写进助手会话（本地指令也要在历史里看得见；不属于某一轮，盖当前活动分支）。"""
        messages = [ChatMessage(ROLE_USER, user_text), ChatMessage(ROLE_ASSISTANT, reply)]
        if not self._persist_messages(messages, run_id=""):
            self._note_save_failure()
            return
        self.refresh_sessions()

    def pin_last_reply(self) -> bool:
        """「钉为记忆」：把最近一条**助手回复**钉进助手记忆。

        返回是否真的写成功（含"已经有了"也算成功——幂等）。
        """
        from . import notes as notes_mod

        for bubble in reversed(self._bubbles):
            if bubble.role != ROLE_ASSISTANT:
                continue
            text = bubble.text().strip()
            if not text:
                continue
            reply = notes_mod.pin(session_view.memory(self.config), text)
            self._set_state("已钉为记忆" if "已钉" in reply else reply[:40])
            return "已钉" in reply
        return False

    def stop_message(self) -> None:
        """「停止这一轮」：停模型流 **并且**把这一回合已经在跑的执行一起停掉。

        复审 P0-4：以前只调 `service.stop()`——那停的是模型流；`exec_shell` 正同步阻塞在
        协调器里，命令照跑。停执行**只能**走协调器的取消入口，而且必须按
        `(origin=user, turn_uid)` 精确挑：调度器与其他窗口的任务一条都不许碰。

        复审二轮 P0-B：入口是**一个**原子调用（`cancel_turn`）而不是"先枚举、再作废"两步。
        两步之间进入运行的那条请求，旧实现既枚举不到、又受 T20 保护，于是照跑；而第二步
        发布的是"切换 user 来源的当前回合"，会把另一个窗口的确认框一起关掉。

        界面纪律：取消是异步的（终态由协调器线程产生，慢配方还要收尾清理），所以这里
        只说「正在停止」；`_on_stopped` / `_on_finished` / `_on_error` 到了才说结果。
        P0-2：按停止时如果还在等附件取材，那一句**不发出去**（`_prepare_interrupt`
        立起来，等待方立刻收手），已经派发出去的回合才走下面这套取消。
        """
        # W9-UX：停止优先于队列——队列保留，但不再自动派发（用户的消息一个字都不丢）。
        self.hold_queue()
        if self._undo_job and (stop_undo := getattr(self._undo_job.get("sink"), "cancel", None)):
            stop_undo()
            return
        if self._prepare_job is not None:
            self._cancel_attachment_prepare(PREPARE_STOPPED)
        lane = getattr(self, "_harness_lane", None)   # R2-Wiring：Harness 的停止
        if lane is not None and lane.turn is not None:
            lane.cancel()
            return
        if not self._busy:
            return
        # D3 接线：**停止**在任务中心里当场看得出来——但这里只改「当前步骤」那一行，
        # 不提前写死终态：按下停止不是终态（回答可能已经在飞回来的路上），而注册表的
        # 终态不可变，写早了就会出现「任务已取消 + 桌宠庆祝」同屏。终态由
        # `_on_stopped` / `_on_finished` 统一结算。
        self._note_turn_job("正在停止…")
        # K6B1：**停止入口**记这一笔（"是否曾停止"只能由这里落定；崩溃后恢复卡要读它）。
        if self._journal is not None:
            self._journal.note_cancel(source="user")
        # K6A 停止优先：队列先收口，再停执行与模型流。顺序不能反——队列一旦先关闭，
        # 生成线程之后的任何 drain 都取不到东西（未注入的补充永远不会生效），而在这个
        # 时刻之前已经 drain 过的那条仍算"已注入事实"（`_on_stopped` 里如实落盘）。
        self._cancel_steering()
        self._cancel_current_turn_executions()
        # ask_user：这一问正在等用户，而用户按了停止——**0 延迟**中断那个等待
        # （`agent_ask.cancel_pending`，内核文档点名的入口）。不接也能收口（退避重检
        # 最迟 250ms），差别是：接了立刻返回，而且模型读到的是"这一轮停了"而不是
        # "卡片被撤下"。卡上同时把那一句说清楚。
        closed = self._interrupt_ask('用户按了停止')
        if closed:
            self._resolve_ask_card(ask_card_mod.KIND_CANCELLED)
        # 写授权：停止 = 那一步不写了。等待方立刻拿到"不允许"（不用等满 120 秒），
        # 卡片当场收掉——停止之后屏幕上不许还留着一张能点"允许"的卡。
        self._close_write_surface('用户按了停止')
        try:
            self.service.stop()
        except Exception:  # noqa: BLE001 - 停止失败不许炸窗口
            log.exception("助手停止失败")
        self._set_state(
            "正在停止…", kind="busy",
            tooltip="正在取消这一轮（包括已经在跑的配方），等它收尾。")

    def _cancel_current_turn_executions(self) -> tuple[str, ...]:
        """撤销本回合的执行（返回被登记取消意图的 request_id）。

        只做一件事：把本窗口自己的 `turn_uid` 交给协调器的**原子**入口。那个入口在同一把
        锁内先永久拒绝本回合的新提交、再登记现有请求的取消意图，所以"停止与 `submit()`
        交错"的两种顺序都被覆盖：

        - 提交还没登记进协调器（正卡在配方解析/建替身里）→ 它随后进闸门时看见"回合已撤销"，
          `turn_superseded` 硬拒、零执行；
        - 已经在跑 → 取消意图 + 执行器停止，终态由协调器线程收尾。
        """
        runtime = getattr(self, "_active_runtime", None)
        coordinator = getattr(runtime, "exec_coordinator", None)
        turn_uid = str(getattr(runtime, "turn_uid", "") or "")
        if coordinator is None or not turn_uid:
            return ()
        from ..chat import exec_runtime as exec_runtime_mod

        try:
            return exec_runtime_mod.cancel_turn_executions(coordinator, turn_uid)
        except Exception:  # noqa: BLE001 - 停止执行失败不许拦住"停模型流"
            log.exception("取消失败（本轮执行可能还在跑）")
            return ()

    def _is_current(self, request_id: str) -> bool:
        return self._active_request_id is not None and request_id == self._active_request_id

    # ------------------------------------------------------------ 服务信号
    def _on_started(self, request_id: str) -> None:
        if not self._is_current(request_id):
            return
        self._set_state("正在处理…", kind="busy")

    def _on_delta(self, request_id: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        if bubble is None:
            return
        bubble.append_text(text)
        # A3：正文开始流式时思考收成一行摘要；**用户亲手展开过的那一块不收**
        # （`settle_thinking` 会把展开状态还回去，见 cards 里的说明）。
        bubble.settle_thinking()
        # 流式增量只跟随、不强制：用户上翻读历史时不许把他拽回底部。
        self._scroll_to_bottom(force=False)

    def _on_exec_card_state(self, snapshot) -> None:
        """执行快照里「等待确认」那一条 → 「等待授权」的步骤默认可见（A3）。

        只读 `status`：卡片怎么画是 `ExecCardPresenter` 的事（它有归属过滤与 100ms
        节流），这里只回答"当前这一格执行是不是在等用户点允许"，用来阻止系统的
        自动折叠把那一行收走。别的会话的快照一律不管（卡片不串窗，步骤也不串）。
        """
        bubble = self._active_bubble()
        if bubble is None:
            return
        owner = str(getattr(snapshot, "session_id", "") or "")
        if owner and owner != self._current_session_id():
            return
        awaiting = (
            str(getattr(snapshot, "status", "") or "") == cards_mod.AWAITING_AUTHORIZATION)
        bubble.mark_awaiting_authorization(awaiting)

    def _on_activity(self, request_id: str, kind: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        if kind == steering_mod.STEERING_EVENT_KIND:
            # K6A：provider 提交成功后才发这条（`text` 是 message id，不是正文）。
            # 先落盘再谈界面；不往步骤行里塞一行字。
            self._on_steering_sent(text)
            return
        bubble = self._active_bubble()
        if bubble is None:
            return
        if kind == "reasoning":
            bubble.thinking.append_reasoning(text)
        else:
            # P1-2：计划模式拦住执行侧工具时，旁白行里带的是原因码
            # （`plan_mode_readonly`）。在**上屏与落盘之前**换成人话——用户看到的是一句
            # 原因，不是一串内部标识；行首 glyph 与工具名保持原样，所以它仍是步骤行。
            # ask_user 同理（`ask_no_surface` / `ask_timeout` / …十个原因码）：播报层对
            # 未登记的码会原样附上，所以这一层是"英文码不上屏"的唯一落点。
            line = plan_mode_mod.readable_step(text)
            bubble.add_step(ask_card_mod.readable_step(line))
            # D3 接线：同一条播报行顺手推进任务的"当前步骤"（总数未知 → 不编百分比）。
            # 复用这一处而不是新开一条事件通道：任务中心看到的就是用户此刻看到的那一行。
            self._note_turn_job(line)
            # P1：同一条播报行顺手回写**底部状态行**——长任务里用户的视线停在"最新
            # 一行"与状态行两处，只让一处跟着走，就得滚回去找"卡在哪一步"。截断与
            # 账本同一个口径（`plan.clip_detail_item`），全文留给 tooltip；不编进度
            # 百分比（总数未知），也不碰滚动跟随（评审 §2.1 实测那一片是对的）。
            step_text = cards_mod.step_display_text(line)
            step_shown, step_cut = plan_mod.clip_detail_item(step_text)
            self._set_state(f"正在处理… · {step_shown}", kind="busy",
                            tooltip=step_text if step_cut else "")
            # P6：`todo_write` 的播报行一到，账本就已经写完了（工具 handler 里先落盘、
            # 播报层拿到的才是结果行）。这里按**同一条既有播报通道**重算一次清单，
            # 不新造事件总线；重算幂等，签名没变就一次控件操作都不做。
            self._refresh_todo_view()
            # 新到的步骤会把600ms 脉冲点起来：辅助页接管主区时立刻按回去（视觉 timer 为 0）
            self._enforce_visual_pause()
        # 思考过程是最密的增量（每 80ms 一批）；这里强制贴底就是用户报的那个 bug。
        self._scroll_to_bottom(force=False)

    def _on_finished(self, request_id: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        reasoning, activity = "", []
        if bubble is not None:
            bubble.finish(text)
            reasoning, activity = activity_lines.records(bubble)
        # K6A-FIX：先向队列**结算**（哪些已经随本轮请求发出），再按顺序落盘：
        # 已发出的补充(U0,S1) → 旧回答(A0) → 剩下的（转后续回合 / 原样保留）。
        # 这样"completed 已经排队、GUI 还没处理时用户按了停止"也不会把补充弄丢。
        sent, unsent = self._settle_steering()
        self._persist_steering_entries(sent)
        journal = self._journal
        # 回合收口（回退快照）：这一轮改过的文件到此定稿，卡上给出「撤回这一轮」入口。
        # 放在落盘回复**之前**：写盘屏障失败也不影响"文件已经改成什么样"这条事实。
        self._finish_turn_rewind(bubble, journal=journal)
        reply = self._persist_assistant_message(text, reasoning, activity)
        self._active_request_id = None
        self._active_runtime = None
        # D3/P2（终态）：句柄、折叠事实与**拒绝事实**先摘下——自动 follow-up 的派发会
        # 把 `_persistence_rejected` 清零，读晚一步就等于"回复没落盘"整件事消失。
        job, self._turn_job = self._turn_job, None
        folded = self._fold_now(journal)
        rejected = self._persistence_rejected
        claim = getattr(self.service, "claim_finished", None)
        publish = claim(request_id) if claim is not None and not rejected else None
        outcome, count = self._after_answer_supplements(unsent, blocked=bool(rejected))
        # P1-4：回复与补充都提交后进入非阻塞写盘屏障；真正成功才确认并结算补充。
        # 保存被拒这件事 `_confirm_delivery` 会自己写一句「保存失败 · 窗口已保留」，
        # 而它会把标记消费掉——先在调用前记下来，终态那一步不许把它盖掉。
        settle = terminal_report.settle_for(
            folded, job, jobs_mod.summary_line(text), pending=count if outcome == "retained" else 0,
            settle_job=self._settle_turn_job,
            publish=(None if outcome == "followup"
                     else functools.partial(self._publish_turn_result, self._turn_serial)))
        # 拒绝事实取两处之并：冻结的那一份 + 补充结算里新发生的（后续 user 消息被拒写）。
        settle_state = {"publish_reply": publish}
        # **这一行为什么长这样，要跟着交付屏障一起走。** 屏障记的 `outcome` 是**回合**
        # 的（通常是 `completed`），而"后续回合没启动"是**补充结算**的失败；写盘完成后
        # 那一次重写主结论如果只看回合 outcome，就会把这一行洗成「完成 · 后续回合没启动」
        # 且丢掉 tooltip —— P2-2 禁止的正是这个（
        # `test_assistant_steering_panel::test_fix_a_failed_followup_start_keeps_the_
        # supplement_and_says_so`）。
        settle_state["noted_failure"] = outcome == "failed"
        delivered = self._confirm_delivery(
            journal, "completed", reply_message_id=str(reply.message_id or ""),
            settle=settle, rejected=rejected or self._persistence_rejected,
            state=settle_state)
        if outcome == "followup":
            self.refresh_sessions()
            self._scroll_to_bottom_soon()
            return
        # 本回合结束：队列与流水一起摘掉（下一回合 `prepare_turn` 会给新的一个）。
        self._steering = None
        self._steering_turn_id = ""
        self._journal = None
        # K7：本轮的用量读数在生成线程的 finally 里已经收口（meter 已 closed），
        # 这里只把结果画到状态行——累计含这一次，本轮停在这一轮的数上。
        # P1：收口时写失败过的差额在这里**有界重试**一次，仍失败就照实说「未保存」。
        self._settle_usage()
        # P2（done）：桌宠终态在交付屏障结算时发（`_publish_turn_result`），不在这里；
        # 等批准的计划仍然压过它——那一帧才是最后一帧。
        self._set_busy(False)
        self._show_terminal(bubble, settle, outcome=outcome, count=count,
                            delivered=delivered, persistence_rejected=bool(rejected),
                            journal=journal, verdict=settle_state.get("verdict"))
        self.refresh_sessions()
        self._scroll_to_bottom_soon()

    def _show_terminal(self, bubble, settle, *, outcome: str, count: int, delivered,
                       persistence_rejected: bool = False, journal=None,
                       verdict=None) -> None:
        """把这一轮的终态画出来：**结论来自流水的事实**，不再是"没失败就报完成"。

        `outcome`/`count`/`delivered` 是面板**叠加**的两条事实（补充结算、交付确认），
        它们与终态原因正交：终态说"这一轮怎么结束的"，这两条说"补充怎么办的"和
        "恢复记录写没写进去"。所有措辞都从 `terminal_report` 的同一份表取，
        面板不再各自造词（R0 §4 那九组的收敛点在那一份表里）。

        写盘已经明确失败时（存储层拒绝 / 写盘屏障判失败）状态行**不许被覆盖**：
        那两句「保存失败 · 窗口已保留」是唯一说清"回复没落盘"的地方，而这里一旦写成
        「回复已保存」就是假话。只补消息格的结论行。

        结论与任务终态用的是**同一份**折叠事实（`settle.report`，一次 fold 一处派生）。
        """
        report = settle.report
        notes: list[str] = []
        details: list[str] = []
        # 补充那条事实：一句话（`terminal_report.supplements_retained_state`），而且
        # **登记进持久问题行**——下一轮说「完成」时它还留在屏上。报告已经按同一份事实
        # 说过（`REASON_AWAITING_USER`）就只登记、不重复写进状态行。
        if outcome in ("retained", "failed") and count:
            sentence = terminal_report.supplements_retained_state(count)
            self._set_problem(
                PROBLEM_SUPPLEMENTS, sentence,
                detail=terminal_report.SUPPLEMENTS_RETAINED_DETAIL)
            if outcome == "failed":
                # 差异只在"为什么没发"：句子还是同一句，原因单独一句短话（不是第二种说法）。
                notes.append(sentence)
                notes.append("后续回合没启动")
                details.append("自动后续回合没能启动（装配失败），补充已原样保留在会话里。")
            elif report.code != journal_mod.REASON_AWAITING_USER:
                notes.append(sentence)
                details.append(terminal_report.SUPPLEMENTS_RETAINED_DETAIL)
        if delivered is False:
            # 交付确认没写进恢复记录：**不**以「完成」开头（R0 §4 I-4——
            # 「完成 · 恢复记录未确认」是最危险的一句：读起来像做成了）。
            notes.append(terminal_report.UNCONFIRMED_DELIVERY_STATE)
            details.append("回复已经落盘，但这一轮的交付确认没能写进恢复记录；"
                           "下次重开可能仍会提示交付未确认。")
        head = (verdict.state_text if (verdict is not None and not verdict.ok
                                        and verdict.claimed_text) else report.state_text)
        if delivered is None and report.code == journal_mod.REASON_NORMAL_END:
            # 写盘还没回来：只说"回复已生成 · 正在保存"，"完成"要等磁盘确认。
            head = terminal_report.SAVING_STATE
        if not settle.known:
            # 没有流水 = 没有证据：只说得住的那一句（回复已经落盘），绝不说"完成"。
            head = "回复已保存"
            details.insert(0, terminal_report.NO_EVIDENCE_STATE)
        elif delivered is False and report.code == journal_mod.REASON_NORMAL_END:
            # 常态成功 + 交付没确认 ≠ 完成：换成"已保存"这个**能验证**的事实。
            head = "回复已保存"
        # 段规则（空白段不占位）与失败/停止共用一套：`terminal_report.join_*_parts`。
        state_text = terminal_report.join_state_parts(head, *notes)
        tooltip = terminal_report.join_detail_parts(report.detail, *details)
        kind = report.kind
        if outcome == "failed" and not kind:
            # 后续回合没能启动是一条**失败事实**（R0 A3 归「工具受限或失败」）：
            # 配色与 tooltip 都要跟着它走（`_set_state` 在 kind 为空时会清掉 tooltip）。
            kind = STATE_FAILED
        save_failed = bool(
            self._delivery_save_failed or (persistence_rejected and journal is None))
        if save_failed:
            # 状态行**不许**被这里覆盖（上面那句「保存失败 · 窗口已保留」是唯一说清
            # "回复没落盘"的地方）；只把这条事实再登记一次，让它跟着会话留着。
            self._note_save_failure()
        else:
            self._set_state(state_text, kind=kind, tooltip=tooltip)
        if bubble is not None and terminal_report.is_inconclusive(report.code):
            # 「没人判过」按它自己那一档收口：节点说「未判定」，结论行**只写这一次**
            # （C3 评审批 B P3；四值仍是 failed，没有第五个终态）。
            bubble.inconclusive(report.headline or report.state_text, report.detail,
                                state=report.state_text)
        elif bubble is not None and report.headline:
            # 消息格自己的结论行：只说这一轮怎么结束的（技术细节折叠在下面）。
            bubble.set_conclusion(report.headline, report.detail)

    def _fold_now(self, journal):
        """当前回合的折叠事实（读不到就 `None`：派生函数按"只知道是 completed"处理）。"""
        fold = getattr(journal, "fold", None)
        if not callable(fold):
            return None
        try:
            return fold()
        except Exception:  # noqa: BLE001 - 只读派生，坏了就等于"没有事实"
            log.warning("回合流水折叠失败（终态按无事实处理）", exc_info=True)
            return None

    def _on_error(self, request_id: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        # 失败原因会**落盘**（正文 + 步骤行 activity），下一轮还会作为历史进模型上下文：
        # 先过既有的凭据闸（服务端错误正文常把请求内容原样回显，包括 key）。闸只替换
        # 命中凭据的那段文字，失败事实与"未完成"结构一个字都不改。
        # 启动第二刀：`agent_progress` 只在**收到错误**时才需要，函数级 import。
        from ..chat import agent_progress

        reason = agent_progress.safe_error_text(text) or text
        # 停止优先的同一条纪律：失败也不许把没注入的补充塞进这个已经结束的回合。
        self._cancel_steering()
        bubble = self._active_bubble()
        reasoning, activity = "", []
        if bubble is not None:
            bubble.fail(reason)
            reasoning, activity = activity_lines.records(bubble)
        # K6A-FIX：先结算——已经随本轮请求发出的那些按 U0,S1 落在终态之前。
        sent, unsent = self._settle_steering()
        self._persist_steering_entries(sent)
        journal = self._journal
        # 失败的一轮照样收口：失败前写下的文件正是用户最想撤掉的那一批。
        self._finish_turn_rewind(bubble, journal=journal)
        # 失败也是会话的一部分：落盘一条**明确标着未完成**的助手消息。只留在当前窗口
        # 的话，重开会话就只剩用户那句问题，用户会以为回复丢了（或做完了）。
        reply = self._persist_assistant_message(
            terminal_report.terminal_body(
                "" if bubble is None else bubble.text(),
                terminal_report.TERMINAL_FAILED_MARK, reason),
            reasoning, activity)
        # 未发出的补充在终态**之后**保留（U0,A0,S1）；但**不**自动重试。
        retained = self._retain_messages(unsent)
        delivered = self._confirm_delivery(
            journal, "failed", reply_message_id=str(reply.message_id or ""))
        self._active_request_id = None
        self._active_runtime = None
        # D3 接线（failed）：失败也是终态的一种，任务中心说「失败」并带上原因。
        self._settle_turn_job("failed", error=str(reason or ""))
        self._steering = None
        self._steering_turn_id = ""
        self._journal = None
        # K7：失败回合的用量同样如实显示（有就显示数，没有就「未提供」）。
        self._settle_usage()
        # P2 接线（failed）：与成功路径同一条顺序纪律（终态先发，`_set_busy(False)` 里
        # 的计划态刷新后发），理由见 `_on_finished` 那一处。
        self._mirror_publish(_MIRROR_FAILED)
        self._set_busy(False)
        # A6：补充那条用**同一句**（`supplements_retained_state`），并登记进持久问题
        # 行——旧版这里写的是第三种说法「N 条补充已保留」，而且下一轮就没了。
        retained_state = terminal_report.supplements_retained_state(retained)
        if retained_state:
            self._set_problem(
                PROBLEM_SUPPLEMENTS, retained_state,
                detail=terminal_report.SUPPLEMENTS_RETAINED_DETAIL)
        # 状态行只留短话、原因原文只进 tooltip：理由与段的顺序在 `failed_state_line`
        # 那一处（失败与停止的差别也并排写在那里）。
        state_line, tip = terminal_report.failed_state_line(
            reason, supplements=retained_state, unconfirmed=delivered is False)
        if delivered is False:
            self._note_save_failure()
        self._set_state(state_line, kind=STATE_FAILED, tooltip=tip)
        self.refresh_sessions()
        # 原因原文可能很长：滚到底，别让它被裁在视口下面
        self._scroll_to_bottom_soon()

    def _on_stopped(self, request_id: str) -> None:
        if not self._is_current(request_id):
            return
        # 停止优先：先收口队列（未注入的再也不许生效），再收尾界面。
        # W9-UX：回合队列同样"停止优先"——保留、但不许自动派发下一条。
        self.hold_queue()
        self._cancel_steering()
        bubble = self._active_bubble()
        reasoning, activity = "", []
        if bubble is not None:
            bubble.stopped()
            reasoning, activity = activity_lines.records(bubble)
        # K6A-FIX：先结算——已经随本轮请求发出的那些按 U0,S1 落在终态之前。
        sent, unsent = self._settle_steering()
        self._persist_steering_entries(sent)
        journal = self._journal
        # 停下同理：这一轮已经写下去的文件也要能撤回（用户按停止往往正是这个理由）。
        self._finish_turn_rewind(bubble, journal=journal)
        # 停下同理：落盘并标成"未完成"，不把半截正文当成一条完整回复。
        reply = self._persist_assistant_message(
            terminal_report.terminal_body(
                "" if bubble is None else bubble.text(),
                terminal_report.TERMINAL_STOPPED_MARK),
            reasoning, activity)
        # 未发出的补充保留在终态**之后**（U0,A0,S1），但不自动开后续回合。
        retained = self._retain_messages(unsent)
        delivered = self._confirm_delivery(
            journal, "stopped", reply_message_id=str(reply.message_id or ""))
        self._active_request_id = None
        self._active_runtime = None
        # D3 接线（stopped）：用户在任务中心或对话页按的停止，落到同一个终态。
        # `stop_message` 已经结算过一次时这里返回 False（终态只结算一次）。
        self._settle_turn_job("cancelled")
        self._steering = None
        self._steering_turn_id = ""
        self._journal = None
        # K7：停下也一样——已经发生的用量照实显示，不因为没答完就抹掉。
        self._settle_usage()
        # P2 接线（stopped）：停止 = 回待机（不庆祝也不垂头），同一条顺序纪律。
        self._mirror_publish(_MIRROR_STOPPED)
        self._set_busy(False)
        # A6：停止路径与失败路径说**同一句**补充事实，并登记进持久问题行。
        retained_state = terminal_report.supplements_retained_state(retained)
        if retained_state:
            self._set_problem(
                PROBLEM_SUPPLEMENTS, retained_state,
                detail=terminal_report.SUPPLEMENTS_RETAINED_DETAIL)
        # 与失败那条同形不同话：停止的 tooltip 第一段是固定那句结论，不是原因原文
        # （差别与理由并排写在 `stopped_state_line` / `failed_state_line` 那一处）。
        state_line, tip = terminal_report.stopped_state_line(
            supplements=retained_state, unconfirmed=delivered is False)
        self._set_state(state_line, kind=STATE_STOPPED, tooltip=tip)
        self.refresh_sessions()
        self._scroll_to_bottom_soon()

    def _on_compaction_applied(self, session_id: str, summary: dict, _updated_at: str) -> None:
        """后台压缩成功：把内存快照对齐到盘上那份（摘要 + 可能被并发的消息）。"""
        if session_id != self._current_session_id():
            return
        fresh = self.store.load(session_id, session_view.character_id())
        if fresh is None:
            return
        self.session = fresh

    def _persist_message(self, message) -> bool:
        """提交在途回合的消息；磁盘完成由后面的非阻塞屏障判定。"""
        return self._persist_messages(
            [message], run_id=self._active_run_id, user_anchor=self._steering_turn_id or None)

    def _persist_messages(self, messages, *, run_id, user_anchor=None):
        if not getattr(self.session, "workspace", "") and not self.session.messages:
            self.session.workspace = self._current_workspace_path()
        session_view.stamp_for_write(self.config, self.session, messages, run_id=run_id)
        accepted = self._ensure_session_created()
        if accepted:
            self.session, accepted = session_view.append_panel_messages(
                self.store, self.session, messages, user_anchor=user_anchor,
                unwritten=self._unwritten_turn_messages)
        if not accepted:
            self._persistence_rejected = True
        return bool(accepted)

    def _persist_assistant_message(self, text: str, reasoning: str, activity: list):
        message = ChatMessage(
            ROLE_ASSISTANT, str(text or ""), reasoning=str(reasoning or ""),
            activity=[str(line) for line in (activity or ())],
        )
        self._persist_message(message)
        return message

    def _note_save_failure(self, reason: str = "") -> None:
        """A6：写盘失败这件事**记在持久问题行上**（措辞与理由在 `terminal_report` 那一侧）。

        为什么必须有这一步：状态行那句下一轮派发就会被换词（`_delivery_save_failed` 也在
        `_dispatch_turn` 里清零），不登记就"上一轮的回答没落盘"整屏再也找不到。
        """
        state, detail = terminal_report.save_failure_text(reason)
        self._set_problem(PROBLEM_SAVE, state, detail=detail)
        self._set_state(state, kind=STATE_FAILED, tooltip=detail)

    def _note_generation_terminal(self, journal, outcome: str) -> None:
        """GUI 收到生成终态时补记流水（provider 自己写过就幂等跳过）。

        `note_generation_terminal` 是"每种终态只记一条"的：内置 provider 在生成线程
        `finally` 里已经写过，这里什么都不做。但 provider 是注入面（测试替身、未来
        的自定义实现）时可能不写流水——那一轮就会因为 `generation_terminal` 缺失被
        判成「交付未确认」，尽管回复已经完整落盘。GUI 在 `_on_finished` / `_on_error`
        / `_on_stopped` 上的这三个回调本身就是生成终态的事实，所以由这里兜底；
        写失败仍是旁路，不许拦住交付。
        """
        if journal is None:
            return
        try:
            journal.note_generation_terminal(outcome)
        except Exception:  # noqa: BLE001 - 流水旁路，交付照旧按写盘结果结算
            log.warning("生成终态补记失败（已忽略）", exc_info=True)

    def _confirm_delivery(self, journal, outcome: str, *, reply_message_id: str = "",
                          code: str = "", settle=None, rejected=None,
                          state=None) -> bool | None:
        """排入非阻塞写盘屏障；只有磁盘成功后才确认 delivery，失败保留窗口。

        True=已确认，None=仍在写（正常中间态），False=明确失败。生成 busy 与写盘
        屏障分离；界面可先收口，has_live_work 和自动释放仍等屏障完成。
        `settle` 是这一轮的终态裁决（`terminal_report.TurnSettle`）：写盘的成败是它的
        最后一个事实，所以它**只**在屏障结算时落地（成功/失败两条路各一次）。
        `rejected` 由调用方**冻结**后传入；没有 journal 时同样要等写盘（落盘是独立事实）。
        """
        # provider 可能是注入面（替身/自定义实现），不写流水时由 GUI 这次回调兜底；
        # 内置 provider 已写过则是幂等空操作，不会把它的失败原因码冲掉。
        self._note_generation_terminal(journal, outcome)
        if rejected is None:
            rejected = self._persistence_rejected
        self._persistence_rejected = False
        turn_id = (str(journal.turn_id) if journal is not None
                   else f"reply:{reply_message_id}")
        entry = {} if state is None else state
        ticket_reader = getattr(self.store, "delivery_ticket", None)
        entry.update({
            "ticket": ticket_reader() if callable(ticket_reader) else None,
            "journal": journal, "outcome": outcome, "code": code, "settle": settle,
            "reply_message_id": reply_message_id, "rejected": rejected, "attempts": 0,
            "session_id": self._current_session_id(),
        })
        self._delivery_barriers[turn_id] = entry
        # 已经写完的常见路径同步结算，保持原有低延迟；只有真正慢写才排 QTimer。
        self._poll_delivery_barrier(turn_id)
        if turn_id in self._delivery_barriers:
            return None
        return not self._delivery_save_failed

    def _delivery_status(self, state) -> str:
        """→ ``pending`` / ``ok`` / ``failed``：**这一轮自己那张票**说话。

        票据按提交水印算（`SessionStore.delivery_ticket`）：别人的失败算不到这张票上，
        自己的失败也不会被别人的成功、或任何一次 flush 洗白。没有票据的替身/旧存储
        退回老口径（pending + flush），行为与从前一致。
        """
        ticket = state.get("ticket")
        reader = getattr(self.store, "ticket_state", None)
        if ticket is not None and callable(reader):
            try:
                return str(reader(ticket))
            except Exception:  # noqa: BLE001 - 读不到就按失败处理（不假装已交付）
                log.exception("交付票据读取失败")
                return "failed"
        try:
            if self.store.has_pending_writes():
                return "pending"
            return "ok" if self.store.flush(timeout=0.0) else "failed"
        except Exception:  # noqa: BLE001 - 状态不可知时保守等待，最终以失败保留
            log.exception("会话写盘状态读取失败")
            return "pending"

    def _poll_delivery_barrier(self, turn_id: str) -> None:
        state = self._delivery_barriers.get(turn_id)
        if state is None:
            return
        if state["rejected"]:
            self._fail_delivery_barrier(turn_id, "会话写入被存储层拒绝")
            return
        status = self._delivery_status(state)
        if status == "pending" and state["attempts"] < 1000:  # 10ms × 1000 = 10s
            state["attempts"] += 1
            QTimer.singleShot(10, self, lambda: self._poll_delivery_barrier(turn_id))
            return
        if status != "ok":
            reason = "会话写盘超时" if status == "pending" else "会话写盘失败"
            self._fail_delivery_barrier(turn_id, reason)
            return

        if not session_view.has_reply(self.store, state["session_id"], state["reply_message_id"]):
            self._fail_delivery_barrier(turn_id, "会话或回复已不在历史中")
            return
        journal = state["journal"]
        resolved, resolved_code = "", ""
        if journal is None:
            # 没有流水：没有"交付确认"可写，但写盘本身同样要确认（上面的 pending/flush）。
            written = True
        else:
            try:
                resolved, resolved_code, written = journal.confirm_delivery(
                    state["outcome"], code=state["code"],
                    reply_message_id=state["reply_message_id"])
                if written:
                    journal.settle_supplements(disposition=state["outcome"])
            except Exception:  # noqa: BLE001 - 交付确认失败也保留现场
                log.exception("交付确认写入失败（这一轮保持交付未确认）")
                written = False
        if not written:
            self._fail_delivery_barrier(turn_id, "恢复记录的交付确认写失败")
            return

        self._delivery_barriers.pop(turn_id, None)
        # D3/P2：写盘与交付确认**都**成功之后才结算这一轮的终态（任务 + 桌宠镜像同源）。
        # `resolved`/`resolved_code` 是交付判定自己的结论，一并参与裁决。
        state["verdict"] = terminal_report.finish_settle(
            state.get("settle"), failed=False, resolved=resolved, code=resolved_code)
        # B4：写盘与交付确认**都**成功之后的**唯一**发射点（放在 `_on_finished` 里
        # 就是"写盘还没确认就报成功"）。通知是旁路：抛了也只记日志，交付结果照旧。
        publish = state.pop("publish_reply", None)
        if publish is not None:
            publish()
        self._notify_delivery(turn_id, state)
        if self._active_request_id is None and not self._delivery_barriers:
            self._set_busy(False)
            if state["session_id"] == self._current_session_id():
                verdict = state.get("verdict")
                # 主结论换成最终那条（"正在保存"或报告那句"完成"），附加事实原样留着。
                rewritten = terminal_report.rewrite_head(self.state_text(), verdict)
                if rewritten:
                    # **改写主结论不许抹掉理由。** 这一拍发生在写盘/交付确认成功之后，
                    # 它改的是这一行的第一句；`kind` 与 tooltip 是这一行为什么长这样
                    # 的证据，不属于被改写的那部分。修前这里不带 tooltip 且 `kind` 只看
                    # `verdict.ok`，于是「后续回合没启动」这种失败事实被换成了「完成」、
                    # 理由被清空——正是 P2-2 要禁的那件事（
                    # `test_assistant_steering_panel::test_fix_a_failed_followup_start_
                    # keeps_the_supplement_and_says_so` 钉着它）。
                    failed_settlement = bool(state.get("noted_failure"))
                    self._set_state(
                        rewritten,
                        kind="" if (verdict.ok and not failed_settlement) else STATE_FAILED,
                        tooltip=self.state_label.toolTip(),
                    )
                text = self.state_text()
                if terminal_report.UNCONFIRMED_DELIVERY_STATE in text:
                    outcome = state["outcome"]
                    kind = (STATE_FAILED if outcome == "failed"
                            else "stopped" if outcome == "stopped" else "")
                    self._set_state(
                        text.replace(
                            " · " + terminal_report.UNCONFIRMED_DELIVERY_STATE, ""),
                        kind=kind, tooltip=self.state_label.toolTip())
            self._maybe_schedule_deferred_release()
            self._maybe_refresh_recovery()

    def _fail_delivery_barrier(self, turn_id: str, reason: str) -> None:
        state = self._delivery_barriers.pop(turn_id, None) or {}
        self._delivery_save_failed = True
        # 交付失败就是**失败**：任务终态只能在这里落地（注册表终态不可变，晚一步改不回来）。
        state["verdict"] = terminal_report.finish_settle(state.get("settle"), failed=True)
        if self._active_request_id is None and not self._delivery_barriers:
            self._set_busy(False)
            if state.get("session_id") == self._current_session_id():
                self._note_save_failure(str(reason or ""))
        self._maybe_refresh_recovery()

    def _schedule_memory_extract(self, user_text: str, reply_text: str, provider,
                                 provider_config) -> None:
        """档 B：回复完成后的静默记忆提炼（护栏/后台线程都在 `memory_extract` 里）。

        `ChatService` 只给两样东西：本轮**用户原文**与**助手最终可见正文**——
        工具 stdout / 文件正文 / 附件 / 审计行 / 步骤播报都不在这条链上，所以提炼
        永远不会把"工具看到的东西"当成对话记下来。这里**不额外读** `activity`。

        静默是硬要求：任何异常只写日志，绝不影响对话与落盘。
        """
        try:
            from ..chat.memory_extract import schedule_extraction

            schedule_extraction(
                config=self.config,
                memory_path=session_view.memory_path_for(self.config),
                user_text=user_text,
                reply_text=reply_text,
                provider=provider,
                provider_config=provider_config,
                feature_id="assistant",
            )
        except Exception:  # noqa: BLE001 - 提炼是旁路，坏了不许影响对话
            log.exception("助手记忆提炼调度失败（已静默）")

    # ------------------------------------------------------------ 收口
    def _supersede_in_flight_turn(self) -> None:
        """关窗收口：撤销本窗口这一回合的执行，迟到的提交不许再跑。

        两个调用点，语义完全相同（"用户不要这一轮了"）：

        - **关窗**：关掉面板之后迟到的确认/提交不许继续执行；
        - **停止**（复审 P0-4）：见 :meth:`_cancel_current_turn_executions`。

        复审二轮 P0-B：以前这里发布的是"切换 user 来源的当前回合"（`closed-<uuid>`）。那是
        **另一个**回合的操作——同一进程里另一个窗口（或调度器接管的 user 回合）的当前回合
        会被一起作废、连它的待确认框一起关掉。现在改成与停止同一个原子入口，目标只有本窗口
        自己的 `(origin=user, turn_uid)`；认不出回合（没有活动回合）时什么都不做。
        没有执行器（默认关）时是空操作。
        """
        runtime = getattr(self, "_active_runtime", None)
        if runtime is not None:
            try:
                self._cancel_current_turn_executions()
            except Exception:  # noqa: BLE001 - 收口路径不许抛
                log.exception("助手关窗时撤销回合失败（不影响关窗）")
        self._active_runtime = None
        # ask_user：关窗等于"没人能回答了"——票据必须当场关门，否则工具会白等满预算。
        self._close_ask_surface('窗口关掉了')
        self._ask_bridge = None
        # 写授权：关窗等于"没人能点允许了"——等待方立刻拿到"不允许"，一个字节都不写。
        self._close_write_surface('窗口关掉了')
        self._write_bridge = None

    # ------------------------------------------------------------ 关窗收口（K6B2）
    def has_live_work(self) -> bool:
        """回合、补充、写盘屏障、worker 或**发送准备**任一未完，都不能把关窗当成销毁。

        读的是**原始槽位**（`self._service`）而不是 `service` 属性：为了回答"有没有东西
        在跑"去建一个引擎实例是荒谬的——没建过就没有 worker，与 `getattr(None, ...)`
        取不到判据同义。

        4.5.0 P0-2：附件取材那条 worker 线程也算"活儿"。准备是在发送路径里**同步等**的
        （等待期间事件循环照常在跑），所以关窗可能正好落在它中间；这一刻把窗口销毁会
        让等待方踩到已删除的对象——按既有纪律"忙时关窗 = 只隐藏"处理。
        """
        if self._busy or self._steering_pending or self._delivery_barriers:
            return True
        if self._prepare_job is not None:
            return True
        lane = getattr(self, "_harness_lane", None)   # R2：Harness 回合也算活儿
        return bool(lane is not None and lane.turn is not None)

        check = getattr(self._service, "has_running_workers", None)
        if callable(check):
            try:
                return bool(check())
            except RuntimeError:
                return False
        return False

    def _hide_while_busy(self) -> None:
        """忙时关窗：只隐藏。不 stop、不 supersede、不摘线、不排删除。"""
        self._hidden_while_busy = True
        # B1b 时机 4：隐藏也是"用户把手从键盘上拿开"的信号，输入区里那半句话必须
        # 先落到盘上（窗口随后可能被延迟释放，那时 `_finalize_release` 会再兜一次；
        # 同一份内容只写一次，见 `_draft_sig`）。
        self._stash_draft()
        try:
            self.hide()
        except RuntimeError:
            pass
        # 终态可能刚在可见时处理完，只剩 worker 收尾；hide 后也补一次检查，
        # 让 lifecycle 接上 worker.finished，而不是永久留在隐藏状态。
        QTimer.singleShot(0, self, self._maybe_schedule_deferred_release)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        """面板隐藏（包括 `_hide_while_busy` 与任何别的隐藏路径）：先存草稿再隐藏。

        这是时机 4 的**总入口**：只要面板从屏上消失，那半句话就不该只活在内存里。
        P0-2：正在等附件取材的那一句**不再发出去**——窗口已经不见了，往一个没人看的
        窗口里派发回合是"把结果投进一个已经不要它的回合"。
        """
        self._cancel_attachment_prepare(PREPARE_CLOSED)
        try:
            self._stash_draft()
        except Exception:  # noqa: BLE001 - 隐藏路径不许因为存草稿失败而抛
            log.exception("面板隐藏时保存草稿失败（已忽略）")
        # C2：候选面板与"等你确认要不要清空"的那张卡都不许跟着一个收起的窗继续挂着
        self._close_slash_palette()
        self._cancel_command_confirmation()
        super().hideEvent(event)

    def hide_approval_card(self):
        if hasattr(self, '_approval_panel_container') and self._approval_panel_container.isVisible():
            self._approval_panel_container.hide()

    def _cancel_deferred_release(self) -> None:
        """用户重开：取消尚未执行的释放（策略见 `deferred_release`）。"""
        self._release_ctl.cancel()

    def _maybe_schedule_deferred_release(self) -> None:
        """隐藏且彻底终态、写盘清空后才排释放（策略见 `deferred_release`）。"""
        self._release_ctl.maybe_schedule()

    def _release_service_links(self) -> None:
        """真正释放时断掉 service → 面板的记忆提炼回指；取消释放不得提前调用。

        读原始槽位（`self._service`）：为了摘一条回指去建一个引擎实例毫无意义。
        """
        service = self._service
        hook = getattr(self, "_schedule_memory_extract", None)
        if service is None or hook is None:
            return
        try:
            if getattr(service, "memory_extract_hook", None) == hook:
                service.memory_extract_hook = None
        except RuntimeError:
            pass

    def _finalize_release(self) -> None:
        """deleteLater 前统一交接草稿、注销并摘链；自动隐藏释放还要清 entry 槽。"""
        live_panels.unregister(self)
        # 启动第二刀：销毁已提交 = 预热轮询定时器跟着死，那句"等引擎装好再发"再没有
        # 第二次机会。它不是用户的输入（输入原文由下面的 `_stash_draft` 交给草稿账本），
        # 所以这里只把标志清掉，不留一个永远不会兑现的 True。
        self._send_when_ready = False
        self._stash_settings_draft()
        # B1b 时机 5：销毁已经提交，输入区里的东西再没有第二次机会——这里是
        # `_release()`（关窗）与延迟释放（隐藏后 end-of-turn）共同经过的那一点。
        self._stash_draft()
        self._release_service_links()
        if self._deferred_release and not self._release_notified:
            self._release_notified = True
            # busy hide 本身不发 finished；现在真正销毁才发，entry 同步清槽。
            self.finished.emit(0)

    def _release(self) -> None:
        """关窗收口：先把草稿交出去，再停，最后交给 lifecycle 判"现在删还是等 worker 退"。

        幂等（`_release_scheduled` 在 lifecycle 里钉一次），所以 `done()`、
        `closeEvent()` 与自绘的关闭按钮都调它是安全的。

        **草稿不许静默丢**（复审 P1-3）：关窗会连抽屉控件一起销毁，所以先把"还没保存的
        控件值"交给进程级暂存（`AssistantSettingsDrawer.stash_pending`）——同一个进程里
        下一次打开助手时，抽屉把它填回控件并继续显示「有未保存的改动」。它不写盘、不带
        进配置，生命周期就是"本次运行"。

        **在途附件取材时不销毁**（W70）：关窗可以从取材的嵌套事件循环里进来（等附件的
        时候用户点了关闭并确认），那一刻当场销毁会把已删除的对象留给还没返回的等待方；
        销毁改由既有的「隐藏后延迟释放」接着做。
        """
        self._hidden_while_busy = False
        self._deferred_release = False
        self._finalize_release()
        # D12 接线：关窗就取消在途查询（worker 是 daemon，迟到的结果按令牌丢掉）。
        if self._search_controller is not None:
            try:
                self._search_controller.shutdown()
            except Exception:  # noqa: BLE001 - 收口路径不许抛
                log.warning("关闭会话检索失败（已忽略）", exc_info=True)
        # D3 接线：关窗把这一会话的活动任务结算成「已取消（关窗）」并放开内存
        # （磁盘上那份仍在——重开的面板读得回）。
        self._shutdown_jobs()
        if getattr(self, "_harness_lane", None) is not None:   # 没开引擎就不 import 它
            harness_lane_mod.close_lane(self)
        # K6A：关窗也要先收口补充队列——迟到的 drain 不许再把补充送进已经没人看的回合。
        # （关窗后"未注入的补充怎么重绑"属于 K6B 的 Turn Journal，本批不做。）
        self._cancel_steering()
        self._supersede_in_flight_turn()
        if self._service is not None:
            try:
                self._service.stop()
            except Exception:  # noqa: BLE001 - 停止失败不许拦住关窗
                log.exception("助手关窗停止失败")
        if self._prepare_job is not None:
            # 在途附件取材的等待方还压在这层事件循环里（关窗可以从它的嵌套循环里进来：
            # 等附件的时候用户点了关闭并确认）。这一刻 `release_window_when_idle` 会当场
            # `deleteLater`，而等待方回来还要碰这个面板——那就成了对着已删除对象调方法。
            # 先藏起来（草稿与 `finished` 照旧），销毁交给既有的「隐藏后延迟释放」：
            # `_settle_prepare_release` 在取材收尾之后再判一次。
            self._hide_while_busy()
            return
        release_window_when_idle(self, self._service)

    def _stash_settings_draft(self) -> None:
        """把设置抽屉里还没保存的草稿交给进程级暂存（关窗路径专用，不许抛）。"""
        drawer = getattr(self, "settings_drawer", None)
        stash = getattr(drawer, "stash_pending", None)
        if not callable(stash):
            return
        try:
            stash()
        except Exception:  # noqa: BLE001 - 收口路径不许抛
            log.exception("助手关窗时保存设置草稿失败（已忽略）")

    def done(self, result: int) -> None:  # noqa: N802 (Qt 命名)
        # Esc / reject 也是"关窗"手势：忙时同样只隐藏（关窗不等于停下这一轮）。
        if self.has_live_work():
            self._hide_while_busy()
            return
        self._release()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        # 关窗的**顺序**是契约（W70）：看得见的忙窗先问一句、**零副作用**；问完（或问不到
        # 人）才取消在途的附件取材 / 搬队列回输入区 / 收掉危险命令卡，然后收口。
        # 编排整条住在 `close_confirm.close_window`（先问后收口的四步见那里的文档）。
        close_window(self, event, PREPARE_CLOSED)

    # ============================================================ 斜杠命令（C2）
    # 内核在 `pet/assistant/commands.py`（声明表 / 解析 / 候选 / 派发），候选面板在
    # `pet/assistant/slash_palette.py`（只负责画和选中）。这一节是**接线**：
    # ① 输入事件（`eventFilter` → `_palette_handle_key`）；
    # ② 候选数据源（`textChanged` → `_sync_slash_palette`）；
    # ③ 派发（`_send_text` / `send_message` → `_handle_command_text` → `invoke`）。
    # 三条都不重复解析规则：解析只在 `_handle_command_text` 里做一次。
    def command_registry(self):
        """本窗的命令面（只读：测试与探针据此读声明表与接线状态）。"""
        return self._commands

    def slash_palette(self):
        """候选面板控件（只读：测试与截屏脚本用它读行、选中项与几何）。"""
        return self._slash_palette

    def slash_palette_open(self) -> bool:
        """候选面板现在开着没有（真源是这个标记，不是控件的 `isVisible`）。"""
        return bool(self._palette_open)

    def pending_confirmation_dialog(self):
        """正在展示的**危险命令确认卡**（没有就是 None；测试与探针读它）。

        `/clear` 与 `/undo` 共用这一张（`pet/chat/exec_confirm`），所以这里不再按命令
        取名——`clear_confirmation_dialog()` 保留成别名，旧用例与探针照旧能读。
        """
        pending = self._confirm_pending
        if pending is None:
            return None
        return pending["broker"].dialog_for(pending["request_id"])

    def clear_confirmation_dialog(self):
        """`/clear` 的那张确认卡（= :meth:`pending_confirmation_dialog`，历史别名）。"""
        return self.pending_confirmation_dialog()

    # ---- 装配 ------------------------------------------------------------
    def _bind_command_handlers(self) -> None:
        """全部命令 → 既有方法（一行一条，回调只认方法，不认控件）。

        没在这里出现的命令会被 `CommandRegistry.unbound()` 如实报出来，界面说"还不能用"
        而不是装作执行成功（`tests/test_assistant_slash_ui.py` 的
        `test_every_declared_command_has_a_handler` 盯着这一点）。
        （2026-10-31 改写：原文写「十一条」，`/plan` 进场后是十二条——这份接线表与
        声明表必须一起长，否则 `unbound()` 会把新命令报成"还不能用"。
        同日第二次改写（SLASH-3）：`/remember` `/workspace` 进场，这里**不再写条数**
        ——计数型注释已经漂过一次，写了就得有人记得改；判据换成上面那条用例。）

        `_confirm_prechecks` 是**进确认卡之前**的事实预检：能办就返回空串（照旧弹卡），
        办不成直接把那句话上屏。它存在的理由只有一个——"没有可撤的东西"不该先问一句
        "确定要撤吗"再告诉用户其实没得撤（用户明确不喜欢动不动弹确认框）。
        `/clear` 的空对话/忙时两条判据原本写在弹卡函数里，现在搬到这里，行为逐字不变。

        与 `CommandSpec.available`（"灰不灰"）的分工见 `_command_state` 的说明。
        """
        for name, handler in (
            ("new", self._command_new),
            ("clear", self._command_clear),
            ("history", self._command_history),
            ("settings", self._command_settings),
            ("task", self._command_task),
            ("attach", self._command_attach),
            ("stop", self._command_stop),
            ("retry", self._command_retry),
            ("model", self._command_model),
            ("undo", self._command_undo),
            ("plan", self._command_plan),
            ("remember", self._command_remember),
            ("workspace", self._command_workspace),
            ("help", self._command_help),
        ):
            self._commands.bind(name, handler)
        self._confirm_prechecks = {
            "clear": self._precheck_clear,
            "undo": self._precheck_undo,
        }

    def _command_state(self):
        """斜杠命令「现在能不能用」的**全部事实**（`commands.CommandState`，这里填、内核读）。

        只收面板常数时间算得出来的东西：**`busy` 一个字段**。判"办不办得成"（空对话？
        没有可撤的快照？）要读盘、要花钱，那是 `_confirm_prechecks` 的活，只能在用户真
        动手时跑——两条边界见 `commands.CommandState` 的 docstring。

        每字符调一次（候选面板开着时）：只有一次单字段 dataclass 构造（实测 0.80 µs），
        不读盘、不建控件、不碰配置——`suggest` 的性能预算见报告 §四。
        """
        return commands_mod.CommandState(busy=bool(self._busy))

    # ---- 全部命令的真实绑定 -----------------------------------------------
    def _command_new(self, _call):
        reason = self.new_session_disabled_reason()
        if reason:
            return reason
        self.new_session()
        return "开了新对话（上一段还在历史里）"

    def _command_clear(self, _call):
        return self.clear_current_conversation()

    def _command_history(self, _call):
        self.open_history()
        return "历史对话"

    def _command_settings(self, _call):
        self.open_settings()
        return "助手设置"

    def _command_task(self, _call):
        self.open_task_log()
        return "任务记录"

    def _command_attach(self, call):
        """挂文件走**托盘**（与拖放/粘贴同一道闸），本命令不读任何文件内容。"""
        paths = [str(item) for item in call.arguments if str(item).strip()]
        if not paths:
            before = len(self.attachment_paths)
            self.choose_attachments()
            added = len(self.attachment_paths) - before
            return f"挂上了 {added} 个文件" if added else "没有选文件"
        accepted = self.add_attachments(paths)
        if len(accepted) == len(paths):
            return f"挂上了 {len(paths)} 个文件"
        if not accepted:
            return "一个都没挂上（附件规则没通过，原因见提示条）"
        return f"只挂上了 {len(accepted)} 个（其余的不符合附件规则，原因见提示条）"

    def _command_stop(self, _call):
        if not self._busy and self._prepare_job is None:
            return "这一轮没在跑，没有可停的"
        self.stop_message()
        if not self._busy:
            # P0-2：还没派发，只是在等附件——停的是"这一句别发了"。
            return "这一句不发了（附件还没读完）"
        return "正在停止这一轮…"

    def _command_retry(self, _call):
        if self._busy:
            return "这一轮还在跑，等它结束再重试"
        if not self.last_user_text():
            return "还没有可以重发的上一句"
        return "又发了一次" if self.retry_last_turn() else "这次没发出去（原因见提示条）"

    def _command_model(self, call):
        from .ai_settings_entry import command_model

        return command_model(self, call.argument)

    def _command_undo(self, _call):
        """`/undo`：撤回**当前这一轮**改过的文件（改回改之前）。

        语义边界（与内核 `pet.assistant.turn_rewind` 同一套）：
        * 只撤**这一轮**（`last_turn_id()` 或卡上传来的那一轮），别的回合改的文件
          一个字节都不动；
        * 文件在这一轮之后被外部改过 → **拒绝**并且不覆盖（判据是内容摘要）；
        * 快照被淘汰 / 这一轮没记下改后状态 → 说清是哪一种，不猜、不崩。

        返回一句给用户看的话（`_handle_command_text` 把它上屏）。
        """
        return self.undo_turn()

    def _precheck_undo(self) -> str:
        """`/undo` 进确认卡之前的预检（见 `_bind_command_handlers` 的说明）。

        上一次撤回还在后台跑 → 这里就挡住，**不弹一张注定要取消的卡**。不排队的原因：
        内核的第二次 `restore()` 是幂等的（每条都"已经是改前状态"），排队只会让用户多等
        一个撤回的时间换一句废话；而"挡在卡之前"这条裁決与 `rewind_precheck` 的 docstring
        是同一个理由（用户不喜欢动不动弹确认框）。
        """
        if self._undo_job is not None:
            # 待办回合也清掉：这一下既然办不成，那枚 id 不该被下一句用户自己敲的 `/undo`
            # 继承过去（它会撤到卡上那一轮，而不是"最近一轮"）。
            self._pending_rewind_turn = ""
            return _UNDO_RUNNING_TEXT
        return self.rewind_precheck(self._undo_target_turn())

    def _undo_target_turn(self) -> str:
        """卡片指定的回合优先，其次是当前会话的最近一轮。"""
        lane = getattr(self, "_harness_lane", None)
        latest = getattr(lane, "latest_rewind_turn", None)
        harness_turn = latest() if latest else getattr(lane, "rewind_turn", "")
        return str(self._pending_rewind_turn or "").strip() or harness_turn or self.last_turn_id()

    def last_turn_id(self) -> str:
        """最近一条用户消息的 id——回合的身份（`/undo`、快照目录、卡上的撤回都用它）。"""
        for message in reversed(session_view.visible_messages(self.config, self.session)):
            if message.role == ROLE_USER and str(message.message_id or ""):
                return str(message.message_id)
        return ""

    def _rewind_for(self, turn_id):
        """→ 绑定这一回合的快照边界；这一窗没有可用落点就 ``None``（不造目录）。"""
        turn = str(turn_id or "").strip()
        session_id = self._current_session_id()
        if not turn or not session_id:
            return None
        lane = getattr(self, "_harness_lane", None)
        execution_rewind = getattr(lane, "rewind_for", None)
        if execution_rewind and turn.startswith("turn:"):
            return execution_rewind(turn)

        from . import turn_rewind

        try:
            # character_id 取**当前会话**的：回退是助手命名空间的能力，角色扮演/普通 AI
            # 的会话在这里就该得到 `enabled=False`（而不是"建一个永远空的落点"）。
            sink = turn_rewind.TurnRewind(
                self.config, session_id, turn,
                character_id=str(getattr(self.session, "character_id", "")
                                 or session_view.character_id()))
        except Exception:  # noqa: BLE001 - 装配失败=这一轮没有回退入口
            log.warning("回合回退装配失败", exc_info=True)
            return None
        return sink if sink.enabled else None

    def rewind_precheck(self, turn_id: str) -> str:
        """能不能撤：能 → 空串（继续走确认卡）；不能 → 直接上屏的那句话。

        「没有改动」与「有改动但一个都不可恢复」都**不弹卡**：先问一句"确定要撤吗"
        再告诉用户其实没得撤，是把确认框当装饰（用户明确不喜欢动不动弹确认框）。
        """
        if self._busy:
            return "这一轮还在跑，先按停止再撤回"
        sink = self._rewind_for(turn_id)
        if sink is None:
            return "还没有可以撤回的一轮"
        changes = sink.changes()
        if not changes:
            return "这一轮没有改动过文件，没有可撤回的"
        if not any(change.restorable for change in changes):
            reason = next((change.reason for change in changes if change.reason), "")
            detail = "；".join(sorted({change.reason for change in changes if change.reason}))
            text = f"没撤回：{reason or '这一轮没有可恢复的快照'}"
            self._set_problem(PROBLEM_REWIND, text, detail=detail)
            return text
        return ""

    def undo_last_turn(self) -> str:
        """撤回最近一轮（`/undo` 与卡上入口的共同语义）。"""
        return self.undo_turn(self.last_turn_id())

    def _command_remember(self, call):
        """`/remember`：与「记住：…」**同一个内核**，只是显式命令形态（不发给模型）。

        不复制一份 notes 逻辑（`_handle_remember` 里已有凭据闸、去重、上限、会话落盘）：
        这条命令的全部工作就是"把参数交回那条既有路径"。`shown=` 让气泡与会话里留的是
        用户打的那一行，而不是合成出来的「记住：…」——回看历史时两者不该长得不一样。
        """
        text = str(call.argument or "").strip()
        if not text:
            return "要记什么？写成 /remember 你的偏好，比如 /remember 我的周报都放桌面"
        self._handle_remember(f"记住：{text}", shown=f"/remember {text}")
        return "已记下（本地，没有发给模型）"

    def _command_workspace(self, call):
        """`/workspace`：只回答"现在这些闸门是什么"，**一个配置键都不写**。

        为什么不给"跳到设置页那一行"：设置页只有 `activate()` 与 `section_titles()`
        （`pet/assistant/settings.py`），**没有**按行定位的入口；造一个深链是新机制，
        还会在"抽屉懒建 / 草稿未保存"两个既有语义上开新口子。所以这里降级成一句
        只读回执：说清写文件落在哪、去哪儿改，**不假装跳转**。

        「能读哪些目录」「免确认档位」两句先不加：它们要读 `exec_trust` + 额外可读目录
        列表（`agent_write.py` 两千多行），为一句回执把重模块拉进构造期不划算。
        """
        root = str(self.config.get("chat_agent_write_root", "") or "").strip()
        shown = root or "（没设过：写文件会先问你要目录）"
        return f"写文件落在：{shown}。改它去 /settings（位置 › 写入目录）。"

    def _command_help(self, call):
        text = commands_mod.render_help(self._commands, name=call.argument or "")
        # 帮助是**给眼睛看的内容**（全部命令 + 说明，今天十四行），塞进 12px 状态行会挤成一团：
        # 上一条助手气泡，用户还能往上翻。只上屏、不写进会话——它不是对话内容，
        # 写进去会让「重试」把 "/help" 当成一句话发给模型。
        self._add_bubble(ROLE_ASSISTANT, text)
        return "帮助"

    # ---- 派发 -------------------------------------------------------------
    def _handle_command_text(self, text: str) -> bool:
        """文本若走命令通道就处理掉它（返回 True = 已被吃掉，不许再发给模型）。

        **唯一的解析入口**：`_send_text`（三条发送路径的共同出口）与 `send_message`
        （忙时的插话分支也要认得出 `/stop`）各调一次，规则只有这一份。

        输入区的处理：命令一旦被认出就**先清空输入区再执行**——不是执行完再清。差别在
        `/history`/`/settings`/`/task`：进页时 `_remember_page_state` 会把输入区此刻的
        文字记进现场，执行完再清就等于"记住的是 /settings"，返回对话时那串字又冒回来。
        """
        parsed = self._commands.parse(text)
        if not parsed.is_command:
            return False
        self._close_slash_palette()
        owns_input = (parsed.kind == commands_mod.KIND_COMMAND
                      and self.input_text().strip() == text.strip())
        if owns_input:
            self.set_input_text("")

        outcome = self._commands.invoke(
            parsed, confirm_destructive=False, state=self._command_state())
        if outcome.status == commands_mod.STATUS_INCOMPLETE:
            # 只打了斜杠：弹候选、不执行、原文留着（用户还在打字）
            self._sync_slash_palette(force=True)
            self._set_state("挑一条命令：↑↓ 选，回车执行，Tab 补全，Esc 关掉")
            return True
        if outcome.status == commands_mod.STATUS_UNKNOWN:
            # 认不出就不猜：不执行、原文逐字留着（好在上面改），给一句能照着改的提示
            self._set_state(f"没执行：{outcome.message}")
            self._stash_draft()
            return True
        if outcome.status == commands_mod.STATUS_UNAVAILABLE:
            # 声明式可用性说"现在用不了"：**只把那句原因上屏**，一个字都不许改（`/new`
            # 忙时这一行与细头按钮的 tooltip 是同一句话），回调一次都没跑。
            self._set_state(outcome.message)
            self._stash_draft()
            return True
        if outcome.status == commands_mod.STATUS_NEEDS_CONFIRM:
            blocked = self._confirm_precheck(parsed)
            if blocked:
                # 事实预检说"办不成"：先把那句话上屏，不弹一张注定要取消的卡。
                cards_mod.show_command_precheck(self, parsed, blocked)
                self._stash_draft()
                return True
            self._begin_command_confirmation(parsed, outcome.message)
            self._stash_draft()
            return True
        said = outcome.value if isinstance(outcome.value, str) else ""
        self._set_state(str(said or outcome.message or "已执行"))
        self._stash_draft()
        return True

    # ---- 候选面板 ---------------------------------------------------------
    @staticmethod
    def _slash_query(text: str):
        """"现在在挑命令名吗"——判据在 `slash_trigger.trigger_query`（含中文输入法标点）。"""
        return slash_trigger_mod.trigger_query(text)

    def _sync_slash_palette(self, *_args, force: bool = False) -> None:
        """输入变了 → 决定候选面板开不开（普通文本在第一行就退出）。"""
        # 输入法把 `/` 打成了 `、` 就换回半角再判（框里那个字要与将要执行的命令对得上）
        text = slash_trigger_mod.apply_canonical(self)
        query = self._slash_query(text)
        if query is None:
            self._close_slash_palette()
            return
        if not force and text == self._palette_muted_for:
            # 刚 Tab 补全成 "/new"：那一格不该立刻又浮起来（看着像没补上）
            self._close_slash_palette()
            return
        candidates = self._commands.suggest(query, state=self._command_state())
        if not candidates:
            self._close_slash_palette()
            return
        self._open_slash_palette(candidates)

    def _open_slash_palette(self, candidates) -> None:
        palette = self._slash_palette
        self._palette_candidates = tuple(candidates)
        palette.set_candidates(self._palette_candidates, max_rows=self._palette_max_rows())
        self._palette_open = True
        self._position_slash_palette()
        if palette.isHidden():
            palette.show()
        palette.raise_()

    def _refit_slash_palette(self) -> None:
        """输入框动了（空态抬到光学中心 / 窗口缩放）→ 面板重贴一次并按新高度重新收行。

        不做这件事的后果是**面板把输入框盖住**：空态时输入区被抬到页面中间，而面板还
        停在按"输入区在底部"算出来的位置——两者正好重叠（C2 截图自审抓到的真实缺陷，
        860/940 两档都复现）。所以行数也要按新可用高度重算，不能只挪位置。
        """
        if not self._palette_open or not self._palette_candidates:
            return
        self._slash_palette.set_candidates(
            self._palette_candidates, max_rows=self._palette_max_rows())
        self._position_slash_palette()

    def _close_slash_palette(self) -> None:
        self._palette_open = False
        palette = getattr(self, "_slash_palette", None)
        if palette is not None and not palette.isHidden():
            palette.hide()

    def _palette_space(self) -> int:
        """输入框上方"量得到"的可用高度；量不到（还没布过版）返回 0。

        离屏用例、探针、还没 `show()` 的窗口：控件的几何都还是 Qt 的默认值（100×30），
        那时 `mapTo` 能算出 5px 这种数——**那不是"窗口矮"，是"布局还没跑过"**。判据用
        "够不够两个行高"：真窗口的最小高度是 580，输入框上方至少还有 400px，永远够。
        按"5px 只放得下一行"去收，会得出一个只有一行的候选面板（C2 第一版的真实缺陷）。
        """
        corner = self.composer.mapTo(self.conversation_page, QPoint(0, 0))
        space = int(corner.y()) - slash_palette_mod.PANEL_GAP - 4
        return space if space >= slash_palette_mod.ROW_HEIGHT * 2 else 0

    def _palette_max_rows(self) -> int:
        """这一窗高度下最多放几行（装不下就少放，页脚如实说"还有 N 条"）。"""
        space = self._palette_space()
        if space <= 0:
            return slash_palette_mod.MAX_ROWS
        rows = (space - 12 - 22) // (slash_palette_mod.ROW_HEIGHT + 1)
        return max(1, min(slash_palette_mod.MAX_ROWS, int(rows)))

    def _position_slash_palette(self) -> None:
        """把面板贴到输入框正上方（左边缘与宽度都与输入框一致 = 同一条内容轴）。"""
        palette = getattr(self, "_slash_palette", None)
        if palette is None:
            return
        corner = self.composer.mapTo(self.conversation_page, QPoint(0, 0))
        width = max(160, int(self.composer.width()) or slash_palette_mod.MIN_WIDTH)
        height = palette.preferred_height()
        space = self._palette_space()
        if space > 0:
            # 装得下就贴着输入框上沿，装不下就让它更矮（行数已由 `_palette_max_rows` 收过）
            height = min(height, space)
            y = max(0, int(corner.y()) - slash_palette_mod.PANEL_GAP - height)
        else:
            y = 0
        palette.setGeometry(int(corner.x()), y, width, height)

    def _palette_handle_key(self, event) -> bool:
        """候选面板开口期间的按键；返回 True = 这条按键已被消费。

        **组合态一律不抢**（`_ime_composing`）：那几秒里 Up/Down/Enter/Tab 全是输入法的
        （翻候选词、上屏），抢一次就把用户半个词吃掉。
        """
        if not self._palette_open or self._ime_composing:
            return False
        key = event.key()
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self._slash_palette.move(-1 if key == Qt.Key.Key_Up else 1)
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                return False  # Shift+Enter 一直是换行
            self._activate_palette_selection()
            return True
        if key == Qt.Key.Key_Tab:
            self._complete_palette_selection()
            return True
        if key == Qt.Key.Key_Escape:
            self._close_slash_palette()
            return True
        return False

    def _complete_palette_selection(self) -> None:
        """Tab：只补全（`/new`、吃参数的命令补成 `/attach `），**不执行**。"""
        candidate = self._slash_palette.current()
        if candidate is None:
            self._close_slash_palette()
            return
        spec = candidate.spec
        target = spec.label + (" " if spec.takes_argument else "")
        self._palette_muted_for = target  # 先压住，再改文本（改文本会立刻触发同步）
        self.set_input_text(target)
        self._set_composer_cursor(len(target))
        self._close_slash_palette()

    def _activate_palette_selection(self) -> None:
        """回车 / 点击：先补全成命令名，再走**同一条**命令通道（语义只有一份）。"""
        candidate = self._slash_palette.current()
        self._close_slash_palette()
        if candidate is None:
            return
        label = candidate.spec.label
        self._palette_muted_for = label
        self.set_input_text(label)
        self._set_composer_cursor(len(label))
        self.send_message()

    def _on_palette_activated(self, _name: str) -> None:
        """候选行被鼠标点了一下（选中项已由面板挪到那一行）。"""
        self._activate_palette_selection()

    # ---- /clear 的二次确认 ------------------------------------------------
    def clear_current_conversation(self) -> str:
        """把**当前这一段**对话清空（消息清掉；会话本身与它自己的其它记录留着）。

        写盘没成功就**回滚**：把消息原样放回去，绝不出现"屏上空的、盘上还在"的半拉子。
        返回一句给人看的话（调用方直接上状态行）。
        """
        if self._busy:
            return "这一轮还在跑，先按停止再清空"
        session = self.session
        messages = list(getattr(session, "messages", ()) or ())
        if not messages:
            return "这段对话本来就是空的，没有可清的内容"
        try:
            cleared = self.store.clear(session)
        except Exception:  # noqa: BLE001 - 保存异常按"没写成"处理（下面回滚）
            log.exception("清空对话时保存会话失败")
            cleared = None
        if cleared is None:
            return "清空没写成（会话没保存成功），这段对话还在"
        self.session = cleared
        # D4.5-A11：消息没了 → 那些轮次的附件副本与账本记录也不再有对应内容，一起收。
        discarded = self._discard_session_attachments(
            str(getattr(session, "session_id", "") or ""), conversation=True)
        self._load_session()
        self.refresh_sessions()
        return attachment_lifecycle.cleared_sentence(discarded)

    def _begin_command_confirmation(self, parsed, question: str) -> None:
        """**危险命令**的二次确认：走 `pet/chat/exec_confirm` 那张卡，**不另造一套**。

        与 `/clear` 时期相比只多了一件事：标题/补充说明/状态行那句话按**命令**取
        （`commands_mod.CONFIRM_PRESENTATION`），因为这张卡现在也被 `/undo` 用。判据、
        nonce、60s 期限、真实按下全在 `exec_confirm` 里，这里一个字都没改。

        `ask()` 的契约是"在协调器线程上阻塞等待、GUI 线程建窗"
        （`pet/agent_exec/confirm.py`），而面板本身就是 GUI 线程：直接调它会把事件循环
        一起等死（窗口永远建不出来，最后按"没有可用界面"拒绝——一个假的"用户没点"）。
        所以这里起一条短命 worker 线程去等，用排队信号把结论送回 GUI 线程。线程只活到
        用户答完/超时，daemon 属性保证关窗不会把进程吊住。
        """
        import threading

        title, extra, _denied = commands_mod.confirm_presentation(parsed.name)
        # 函数级 import（启动第二刀的口径）：确认卡只在真要动手时才需要，打开助手的
        # 同步路径上不该为它付 import 钱（`test_first_construct_does_not_import_...`
        # 也盯着执行器那一串）。
        from ..agent_exec.confirm import ConfirmDeadline, ConfirmPresentation
        from ..chat.exec_confirm import QtConfirmBroker

        request_id = f"assistant-{parsed.name}-{uuid.uuid4().hex}"
        presentation = ConfirmPresentation(
            request_id=request_id,
            recipe_id=f"assistant_{parsed.name}_command",
            effective_tier=2,
            argv_display=(parsed.label or "/",),
            cwd_role="assistant_session",
            timeout_s=int(_CLEAR_CONFIRM_TIMEOUT_S),
            title=title,
            risk_lines=tuple(part for part in (question, extra) if part),
        )
        broker = QtConfirmBroker(parent_provider=lambda: self)
        hop = _ConfirmHop()
        hop.decided.connect(
            self._on_command_confirmation_decided, Qt.ConnectionType.QueuedConnection)
        self._confirm_pending = {
            "broker": broker, "hop": hop, "request_id": request_id, "parsed": parsed,
            "name": parsed.name,
        }
        self._set_state(
            f"等你确认要不要{'撤回' if parsed.name == 'undo' else '清空'}…", kind="busy")

        def wait_for_answer() -> None:
            try:
                decision = broker.ask(
                    presentation,
                    request_digest=request_id,
                    window=ConfirmDeadline(_CLEAR_CONFIRM_TIMEOUT_S),
                    on_shown=lambda: None,
                )
                answer = decision.decision
            except Exception:  # noqa: BLE001 - 确认面炸了按"没做"处理，不许穿进 GUI
                log.exception("命令确认卡没有正常结束：%s", parsed.name)
                answer = ""
            hop.decided.emit(answer)

        threading.Thread(
            target=wait_for_answer, name=f"assistant-{parsed.name}-confirm",
            daemon=True).start()

    def _confirm_precheck(self, parsed) -> str:
        """进确认卡之前的**事实预检**：返回非空 = 别弹卡，直接把这句话上屏。

        只有登记过预检的命令才有这一层（`/clear` 的忙时与空对话、`/undo` 的"没得撤"）
        ——它回答的是"这事现在办得成吗"，不是"用户想不想办"。
        """
        checker = getattr(self, "_confirm_prechecks", {}).get(str(parsed.name or ""))
        if checker is None:
            return ""
        try:
            return str(checker() or "")
        except Exception:  # noqa: BLE001 - 预检失败按"没有结论"处理，照旧弹卡
            log.warning("命令预检失败：%s", parsed.name, exc_info=True)
            return ""

    def _precheck_clear(self) -> str:
        """`/clear` 能不能清（原文案逐字保留：忙时 / 本来就是空的）。"""
        if self._busy:
            return "这一轮还在跑，先按停止再清空"
        if not list(getattr(self.session, "messages", ()) or ()):
            return "这段对话本来就是空的，没有可清的内容"
        return ""

    def _on_command_confirmation_decided(self, decision: str) -> None:
        """确认卡的结论落到界面上（允许才真的动手，其余一律"没动"）。"""
        from ..agent_exec.confirm import (
            DECISION_ALLOW,
            DECISION_CANCELLED,
            DECISION_DENY,
            DECISION_EXPIRED,
        )

        pending = self._confirm_pending
        self._confirm_pending = None
        if pending is None:
            return
        parsed = pending["parsed"]
        _title, _extra, denied = commands_mod.confirm_presentation(parsed.name)
        if decision == DECISION_ALLOW:
            # 二次确认通过之后重跑**同一条**命令（`confirm_destructive=True`）：
            # 危险闸只有一个入口，绕过去自己调回调就等于把它拆成两份。
            outcome = self._commands.invoke(
                parsed, confirm_destructive=True, state=self._command_state())
            said = outcome.value if isinstance(outcome.value, str) else ""
            self._set_state(str(said or outcome.message or "已执行"))
        elif decision in (DECISION_DENY, DECISION_CANCELLED, DECISION_EXPIRED):
            self._pending_rewind_turn = ""
            self._set_state(denied)
        else:
            # no_surface / superseded：没有可展示的表面，不是"用户点了拒绝"
            self._pending_rewind_turn = ""
            self._set_state("确认框没能弹出来，这次没有动")
        self._stash_draft()

    def _cancel_command_confirmation(self) -> None:
        """关窗/隐藏时收掉还没答的危险命令确认（否则那张卡会跟着一个收起的窗挂着）。

        同一次收尾也让**后台那次撤回过期**（`_undo_seq += 1` + `_undo_job = None`）：
        迟到的报告靠令牌被丢掉，一个字都不上屏。**不 join 那条线程**——`restore()` 是内核
        动作，半路杀掉会留下"删了一半的目录"，比"多跑一会儿"坏得多；它是 daemon，进程
        退出时随之结束（与 `_ConfirmHop` 的 worker 同一口径）。
        """
        pending = self._confirm_pending
        self._confirm_pending = None
        self._pending_rewind_turn = ""
        self._undo_seq += 1
        self._undo_job = None
        self.stop_button.setVisible(self._busy)
        # 窗口已经收了：欠下的收口要碰的卡片也跟着销毁了，这份账单没有下一个现场可以交。
        # 那条快照就留在"未收口"，由下一次 `/undo` 如实说「未收口」（不猜、不假装收过）。
        self._rewind_owed = []
        if pending is None:
            return
        try:
            pending["broker"].close(pending["request_id"], "cancelled")
        except Exception:  # noqa: BLE001 - 收尾失败不许挡住关窗
            log.debug("关闭命令确认卡失败", exc_info=True)
