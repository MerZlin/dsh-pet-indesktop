# -*- coding: utf-8 -*-
"""肥鱼助手面板（S4）：一个能真正对话、能干活的独立窗口。

**不复用 `ChatWindow`**（设计稿 §11-1）：聊天窗那两千多行里有会话多选、历史分页、
跟随桌宠、背景主题、无边框缩放、滚动贴底欠账——助手要的是任务型的一格（结论 +
步骤 + 思考折叠 + 执行卡片）。能复用的**叶子**照旧复用：Markdown 渲染、
`ThinkingPanel`、`ExecTaskCard`、执行卡片总线，以及**唯一的授权面**（确认卡在
`exec_runtime` → `exec_confirm`，本面板不碰授权）。

视觉是第二版（`Deep-Sea Workbench / 深蓝工作台`，见 `theme.py`）：**深色侧轨 +
暖纸主区**的编辑式构图，一块面只做一件事——

1. 侧轨 220px 深蓝一整列：字体印记（不是图片 logo）、新对话、会话列表、底部
   「设置 / 任务记录」两个语义矢量图标导航项；
2. 主区 64px 细头：当前会话标题 + 右侧模型名与状态小圆点（**没有**常驻的
   「命令需确认」chip——确认机制放在设置说明与真实确认卡里）；
3. 空态是视觉主角：kicker → 大字导语 → 一行说明 → 三条**编号意图行**（点击只
   填入输入框），右侧一块极低对比的抽象装饰；
4. 消息：用户右对齐（强调色块面白字、上限 500），助手左对齐（小字印 + 左侧 2px
   发丝线 + 正文、上限 620），步骤是竖线时间线；
5. 输入区是工作台命令行（56px 外壳 + 左侧「指令」小字 + 36px 深色圆形发送键）。

四条硬要求（§7.2，仍成立）：顶部是**轻量事实**而不是警句墙；中间是消息区 +
真正的空态；reasoning 折叠标题中性、正文过 `safe_reasoning` 的凭据闸；失败/被拒
**照实显示**（原因码原样上屏），不卖萌遮盖、不把没做到的显示成完成。

生命周期（与聊天窗同一条）：每窗一个 `ChatService`；关窗走
`release_window_when_idle`——**在飞 worker 未退出前不销毁**（QThread 运行中被销毁
会让进程直接崩），退出后再删。窗口是无边框的，外面是一张浮起来的圆角卡片
（`QFrame#assistant-shell`：14px 圆角 + 1px 描边 + 外侧阴影，窗口本体透明，四边留
`theme.SHELL_MARGIN` 给阴影），拖动区在侧轨与细头上，右上是最小化/关闭，右下是自绘
的 resize 提示，所以**关闭按钮也走同一条 `closeEvent → release_window_when_idle`**，
不另开一条收口路径。
"""

from __future__ import annotations

import logging
import sys
import uuid
from datetime import datetime, timezone

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..application_icon import load_application_icon
from ..chat import agent_progress
from ..chat.activity_view import ExecCardPresenter
from ..chat.attachment_tray import AttachmentTextEdit, AttachmentTray
from ..chat.lifecycle import release_window_when_idle
from ..chat.models import ChatMessage
from ..chat.service import ChatService
from . import cards as cards_mod
from . import live_panels
from . import notes as notes_mod
from . import session as session_view
from . import theme
from . import turn as turn_mod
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
    GROUP_ROLE,
    HOVER_ROW_PROPERTY,
    TIME_ROLE,
    PetAvatar,
    RailItemDelegate,
    RailRenameEdit,
    ResizeGrip,
    StatusDot,
    format_relative_time,
    rail_row_actions,
    tinted_icon,
)
from .persona import resolve_persona

log = logging.getLogger(__name__)

#: 布局令牌（与 `assistant_styles.qss` / `theme.py` 同值）。
HEADER_HEIGHT = theme.HEADER_HEIGHT
SIDEBAR_WIDTH = theme.RAIL_WIDTH
DRAWER_WIDTH = theme.DRAWER_WIDTH
#: 窄窗（<900）时侧轨与抽屉各收一档：侧轨 200、抽屉 380（复审 P1）。
COMPACT_RAIL_WIDTH = theme.RAIL_WIDTH_COMPACT
COMPACT_DRAWER_WIDTH = theme.DRAWER_WIDTH_COMPACT
COMPACT_BREAKPOINT = 900

#: 会话列表里一条的标题长度上限（长标题会把侧轨挤宽）。
TITLE_CHARS = 28
#: 就地改名能接受的最长标题（存储侧只裁剪首尾空白，超长在这里收口）。
SESSION_TITLE_MAX_CHARS = 80

#: 失败/停止终态的**正文标记**：一屏与落盘同源，重开会话一眼看出这轮没做完。
TERMINAL_FAILED_MARK = "（本轮失败，未完成）"
TERMINAL_STOPPED_MARK = "（本轮已按用户要求停下，未完成）"

#: 侧轨「设置」按钮上的未保存标记（复审 P1-3）：抽屉收起之后，这是用户唯一能看见的
#: "还有改动没保存"。草稿还在抽屉控件里，重新打开就能接着改或点保存。
SETTINGS_LABEL = "设置"
UNSAVED_SETTINGS_LABEL = "设置 · 未保存"
UNSAVED_SETTINGS_TIP = "助手设置（有未保存的改动：关掉面板也不会丢，重新打开可以接着改）"
SETTINGS_TIP = "助手设置"


def terminal_state_of(text: str) -> str:
    """从（落盘或屏上）正文认出终态：失败/停止 → 消息格状态，正常回复 → 空串。"""
    value = str(text or "")
    if TERMINAL_FAILED_MARK in value:
        return STATE_FAILED
    if TERMINAL_STOPPED_MARK in value:
        return STATE_STOPPED
    return ""


def accent_for(config) -> str:
    """沿用现有主题的强调色（取色实现只有一处：`theme.accent_for`）。"""
    return theme.accent_for(config)


def load_stylesheet(config) -> str:
    """读 `assistant_styles.qss` 模板并替换令牌（实现只有一处：`theme.stylesheet`）。"""
    return theme.stylesheet(config)


class _TrustBadge(QPushButton):
    """细头里的「免确认执行」徽标（只在完全授权 + 执行开着时出现）。

    它不是警句墙（`chip_visible()` 那条既有裁决不变）：只在**用户自己打开了完全授权**
    时出现，说的是一个事实——接下来那些执行不会再问——并给一个回到设置页的入口。
    默认态整个控件隐藏，细头的排版与第二版逐位一致。

    B4 起它是**16px 盾形矢量图标 + 文字**（`pet/context_menus/icons.py` 的 `shield`
    语义名，包内不新增位图）：形状本身就说"这是授权"，文字只补一句"授的是什么"。
    高度钉 22（药丸半径 = 半高），与卡头状态签同一把尺。
    """

    def __init__(self, parent=None) -> None:
        super().__init__("免确认执行", parent)
        self.setObjectName("assistantExecTrustBadge")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        # 细头不是键盘导航区（旧版这个位置是一个不可聚焦的 QLabel）：保持同一条路径，
        # 键盘用户走侧轨「设置」进抽屉，入口不变。
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setIcon(tinted_icon(self, "shield", theme.FAIL_TEXT, theme.BADGE_ICON))
        self.setIconSize(QSize(theme.BADGE_ICON, theme.BADGE_ICON))
        self.setFixedHeight(theme.TAG_HEIGHT)
        self.setToolTip(
            "助手跑内置配方不再弹确认框（完全授权）。每次执行都有记录，"
            "可在「配方与执行状态」查看；点这里打开助手设置。")
        self.setAccessibleName("免确认执行（完全授权）")
        self.setAccessibleDescription(self.toolTip())
        self.hide()


def _right_rounded_rect(rect, radius: float):
    """右侧两角圆角、左侧两角直角的裁剪路径。

    主区贴着外框的右缘，右上的两个角就是外壳的圆弧；左侧与侧轨相接，是卡片内部的
    直边。用它给覆盖层（遮罩）做裁剪，方角才不会盖到外框圆角外面去。
    """
    from PySide6.QtGui import QPainterPath

    span = max(0.0, min(radius, rect.width() / 2.0, rect.height() / 2.0))
    path = QPainterPath()
    left, top = rect.left(), rect.top()
    right, bottom = rect.right(), rect.bottom()
    path.moveTo(left, top)
    path.lineTo(right - span, top)
    path.quadTo(right, top, right, top + span)
    path.lineTo(right, bottom - span)
    path.quadTo(right, bottom, right - span, bottom)
    path.lineTo(left, bottom)
    path.closeSubpath()
    return path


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
    from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath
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


class _Scrim(QWidget):
    """抽屉的遮罩：盖住主区，8% 深蓝，点一下就收起抽屉。

    为什么不是一整块不通明的灰：侧轨仍然是活的（会话可以换），被盖住的只有主区——
    遮罩只需要说清"这一块现在被抽屉压着"，不需要把整屏变暗。
    """

    clicked = Signal()

    #: 右缘淡出带宽度：抽屉左缘往左这么宽的一段，主区文字逐渐淡到画布色
    FADE_WIDTH = 190

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-scrim")
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        #: 抽屉左缘的 x（主区坐标）：淡出带的终点。由 `_layout_overlay()` 更新。
        self._fade_edge = 0

    def set_fade_edge(self, x: int) -> None:
        x = int(x)
        if x == self._fade_edge:
            return
        self._fade_edge = x
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QColor as _QColor
        from PySide6.QtGui import QLinearGradient, QPainter

        painter = QPainter(self)
        # 遮罩盖的是主区：主区右上的角就是外框的圆弧，遮罩自己的方角必须跟着收进去，
        # 否则抽屉打开时卡片圆角外面会露出一块方形深色。
        painter.setClipPath(_right_rounded_rect(
            QRectF(self.rect()), float(theme.RADIUS_WINDOW_INNER)))
        # 用正文墨色而不是主蓝：蓝色 40% 会把整块画面染成紫蓝，中性深色才读作"压暗"
        color = _QColor(theme.INK)
        # 复审 P1-1：8% 太浅——抽屉左缘被切开的副标题仍然清晰可读，像布局坏了。
        # 加深到约 40%，被抽屉压住的主区整体退成背景，不再和被切断的文字抢注意力。
        color.setAlpha(102)  # ≈40%
        painter.fillRect(self.rect(), color)
        # 抽屉左缘再补一段"淡出到主区底色（纯白）"的渐变：只压暗的话，被抽屉切开的半行
        # 文字依旧是深墨色（对比度不降反升，实测 6:1 仍清晰可读）；这里让那一段真正溶进底色。
        edge = int(self._fade_edge)
        if 0 < edge <= self.width():
            start = max(0, edge - self.FADE_WIDTH)
            gradient = QLinearGradient(float(start), 0.0, float(edge), 0.0)
            canvas = _QColor(theme.SURFACE)
            canvas.setAlpha(0)
            gradient.setColorAt(0.0, canvas)
            canvas_end = _QColor(theme.SURFACE)
            canvas_end.setAlpha(235)
            gradient.setColorAt(1.0, canvas_end)
            painter.fillRect(QRectF(start, 0.0, edge - start, float(self.height())), gradient)
        painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class AssistantPanel(QDialog):
    """助手主面板（非模态；关闭即销毁）。"""

    #: 后台滚动摘要完成 → GUI 线程刷新内存快照：(session_id, summary, updated_at)
    compaction_applied = Signal(str, dict, str)

    def __init__(self, config, parent=None, *, pet_window=None, service=None) -> None:
        super().__init__(parent)
        self.config = config
        self.pet_window = pet_window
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
        self.setMinimumSize(*theme.WINDOW_MINIMUM)
        self.resize(*theme.WINDOW_SIZE)
        # 整个面板区域都算投放区（用户原话：「不能拖文件进来」）：指针下的子控件
        # 不接 drops 时，Qt 沿父链上溯到**窗口**，由下面的 dragEnter/dropEvent 接住。
        self.setAcceptDrops(True)
        # 关闭即销毁（与聊天窗同一条）：销毁时机由 lifecycle 判定，不挂 WA_DeleteOnClose
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self._release_scheduled = False
        self._move_zones: list[QWidget] = []
        self._accent = theme.accent_for(config)

        self.settings = config.chat_settings()
        self.store = session_view.store(config)
        self.session = self._get_session()
        self.service = service if service is not None else ChatService(parent=self)
        # 助手任务正文**不进**进程级「回复完成」广播（4.5.0 终审阻断 B）：那条广播的
        # 消费者是 AI 回复朗读与灵动岛的 AI 预览/动效，两者都以"这是一条 AI 对话回复"
        # 为前提。助手沿用同一个 ChatService 实现（不复制第二套网络层），只在构造后
        # 关掉广播；自己的 finished 信号、会话落盘、档 B 提炼都不受影响。
        _mute = getattr(self.service, "set_broadcast_finished", None)
        if callable(_mute):
            _mute(False)
        # 档 B 静默记忆提炼（4.5.0）：与 AI 对话同一套实现、同一套护栏，只有两点不同——
        # 记忆文件是助手自己的 `sessions[-inst]/assistant/memory.json`，模块闸读
        # `feature_id="assistant"`（关掉助手就不提炼）。
        self.service.memory_extract_hook = self._schedule_memory_extract
        self._bubbles: list[AssistantBubble] = []
        self._active_request_id: str | None = None
        #: 本轮 agent 运行环境（关闭时要拿它的执行协调器发布回合失效）
        self._active_runtime = None
        self._busy = False
        #: 视图是否"贴在底部"（用户往上翻就停跟；有新内容/自己滚到底就恢复）
        self._stick_to_bottom = True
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

        self._build()
        self._style()
        self._connect()
        # 配置发布（外部 reload / 本窗保存）之后要能通知到**已存在**的面板只刷状态
        # （复审 P1-2）：登记进进程级弱集合，关闭后自动消失。
        live_panels.register(self)
        # 上一次关窗留下的设置草稿（本次运行内）：抽屉是懒建的，侧轨先把它报出来，
        # 否则重开助手看到的仍是干干净净的「设置」，草稿等于被藏起来了（复审 P1-3）。
        self._sync_settings_rail()
        self.refresh_status()
        self.refresh_sessions()
        self._load_session()

    # ------------------------------------------------------------ 数据
    def _get_session(self):
        latest = self.store.latest(session_view.character_id())
        if latest is not None:
            return latest
        return session_view.new_session(
            self.config,
            provider_id=self.settings.active_provider,
            system_prompt=resolve_persona(self._persona_raw()),
        )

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
        self.rail = self._build_rail()
        body.addWidget(self.rail)

        # 主区是外框里最亮的一块（纯白）：细头 + 消息/空态 + 状态行 + 工作台输入区。
        # 层级靠"侧栏冰蓝 / 主区纯白"的底色差 + 1px 结构线，不靠阴影与圆角卡片阵。
        self.main_frame = QFrame(self)
        self.main_frame.setObjectName("assistant-main")
        self.main_frame.setMinimumWidth(theme.MAIN_MIN_WIDTH)
        body.addWidget(self.main_frame, 1)
        main = QVBoxLayout(self.main_frame)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)

        main.addWidget(self._build_header())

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
        # 内容轴（§1.3）：主区左右内边距统一 32，消息、状态行、输入区、细头共用同一条
        self.conversation_layout.setContentsMargins(
            theme.CONTENT_AXIS, 18, theme.CONTENT_AXIS, 12)
        self.conversation_layout.setSpacing(16)
        self.conversation_layout.addStretch(1)
        self.conversation.setWidget(self.conversation_body)

        self.empty_state = AssistantEmptyState(
            self, pet_window=self.pet_window, config=self.config)
        self.empty_state.suggestion_picked.connect(self._on_suggestion)
        # 空态放在一个透明滚动区里：860×580 时三张竖排意图卡会比视口高，宁可让它滚，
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
        main.addWidget(self.conversation_stack, 1)

        bottom = QWidget(self.main_frame)
        bottom.setObjectName("assistant-bottom")
        bottom_layout = QVBoxLayout(bottom)
        bottom_layout.setContentsMargins(
            theme.CONTENT_AXIS, 4, theme.CONTENT_AXIS, 16)
        bottom_layout.setSpacing(6)
        main.addWidget(bottom)

        # 一轮的状态行（就绪 / 正在处理… / 完成 / 失败：原因原文）：贴着输入区上方。
        # 失败原因可能很长，所以它占整行宽度、可换行——不做省略号。
        state_row = QHBoxLayout()
        state_row.setContentsMargins(0, 0, 0, 0)
        state_row.setSpacing(8)
        self.state_label = QLabel("就绪", bottom)
        self.state_label.setObjectName("assistant-state")
        self.state_label.setWordWrap(True)
        self.state_label.setTextFormat(Qt.TextFormat.PlainText)
        self.state_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        state_row.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        state_row.addWidget(self.state_label, 1)
        bottom_layout.addLayout(state_row)

        # 附件（2026-10 实机反馈第三条）：拖进来的文件 / 粘进来的图挂在状态行与输入区
        # 之间——空的时候整条不占位。托盘是**聊天窗同一份**实现
        # （`pet/chat/attachment_tray.py`），上限/校验/取材口径不会两处漂移。
        self.attachment_notice = QLabel("", bottom)
        self.attachment_notice.setObjectName("assistant-attachment-notice")
        self.attachment_notice.setWordWrap(True)
        self.attachment_notice.setTextFormat(Qt.TextFormat.PlainText)
        self.attachment_notice.hide()
        bottom_layout.addWidget(self.attachment_notice)
        self.attachments = AttachmentTray(bottom, object_name="assistant-attachments")
        bottom_layout.addWidget(self.attachments)

        bottom_layout.addWidget(self._build_composer(bottom))

        # 右侧抽屉是**覆盖层**（复审 P0-1）：侧轨始终在，主区不被压窄。它和遮罩都是
        # `main_frame` 的直接子控件，位置在 `_layout_overlay()` 里按窗口宽度摆。
        self.drawer = None
        self.drawer_stack = None
        self.drawer_title = None
        self.drawer_footer = None
        self.settings_drawer = None
        self.task_log_drawer = None
        self.scrim = _Scrim(self.main_frame)
        self.scrim.hide()
        self.scrim.clicked.connect(self.close_drawer)

        # 窗口控件（最小化 / 关闭）与 resize 提示是**外壳层**的浮层：抽屉覆盖主区时它们
        # 仍然在右上角，不会被盖住（复审 P0-1 的"窗口按钮固定在右上角不动"）。
        self._build_window_controls()
        self.resize_grip = ResizeGrip(self.shell)
        self.resize_grip.raise_()
        self._sync_empty_state()
        self._layout_overlay()
        # 主区自己的尺寸变化也要重摆覆盖层（面板的 resizeEvent 早于子布局算完，
        # 用它那次宽度摆抽屉会差一条侧轨的宽度）。装在这里：上面的覆盖层与浮层
        # 此时都已建好，事件里不会摸到半成品。
        self.main_frame.installEventFilter(self)

    def _build_rail(self) -> QFrame:
        """220px 深色侧轨：字体印记 + wordmark + kicker、新对话、会话、底部导航。"""
        rail = QFrame(self)
        rail.setObjectName("assistant-rail")
        rail.setFixedWidth(SIDEBAR_WIDTH)
        layout = QVBoxLayout(rail)
        layout.setContentsMargins(18, 18, 18, 14)
        layout.setSpacing(14)

        brand = QWidget(rail)
        brand.setObjectName("assistant-brand")
        brand_layout = QHBoxLayout(brand)
        brand_layout.setContentsMargins(0, 0, 0, 0)
        brand_layout.setSpacing(11)
        self.brand_mark = PetAvatar(
            theme.AVATAR_BRAND, brand, pet_window=self.pet_window, config=self.config)
        titles = QVBoxLayout()
        titles.setContentsMargins(0, 0, 0, 0)
        titles.setSpacing(2)
        self.wordmark = QLabel("肥鱼助手", brand)
        self.wordmark.setObjectName("assistant-wordmark")
        self.brand_subtitle = QLabel("随时待命", brand)
        self.brand_subtitle.setObjectName("assistant-brand-subtitle")
        titles.addWidget(self.wordmark)
        titles.addWidget(self.brand_subtitle)
        brand_layout.addWidget(self.brand_mark, 0, Qt.AlignmentFlag.AlignVCenter)
        brand_layout.addLayout(titles, 1)
        brand_layout.addStretch(1)
        layout.addWidget(brand)
        layout.addSpacing(4)

        self.new_session_button = QPushButton("新对话", rail)
        self.new_session_button.setObjectName("assistant-new-session")
        self.new_session_button.setIcon(
            tinted_icon(self.new_session_button, "add", theme.SURFACE, 14))
        self.new_session_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_session_button.setAutoDefault(False)
        self.new_session_button.setAccessibleName("新对话")
        layout.addWidget(self.new_session_button)

        # 会话搜索：一行输入，只过滤**显示**（标题 + 首条用户消息），不碰任何数据
        self.session_search = QLineEdit(rail)
        self.session_search.setObjectName("assistant-session-search")
        self.session_search.setPlaceholderText("搜索会话")
        self.session_search.setClearButtonEnabled(True)
        self.session_search.setMaxLength(64)
        self.session_search.addAction(
            tinted_icon(self.session_search, "search", theme.INK_MUTED, 14),
            QLineEdit.ActionPosition.LeadingPosition)
        self.session_search.setAccessibleName("搜索会话")
        layout.addWidget(self.session_search)

        # 搜索非空时的「找到 N 条」（分组标题由列表自己画，见 `RailItemDelegate`）：
        # 没有搜索时这一行整块收掉，不占位。
        self.recent_label = QLabel("", rail)
        self.recent_label.setObjectName("assistant-rail-label")
        self.recent_label.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
        self.recent_label.hide()
        layout.addWidget(self.recent_label)

        self.session_list = QListWidget(rail)
        self.session_list.setObjectName("assistant-session-list")
        self.session_list.setFrameShape(QFrame.Shape.NoFrame)
        # 会话标题是单行：过长就省略，不要在侧轨里长出一条横向滚动条
        self.session_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.session_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.session_list.setWordWrap(False)
        # 选中/悬停的高亮条由委托自绘（QSS 的 ::item 画不出左轨竖条与圆角）
        self.session_list.setItemDelegate(RailItemDelegate(self.session_list))
        self.session_list.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.session_list.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.session_list.setMouseTracking(True)
        self.session_list.setProperty(HOVER_ROW_PROPERTY, -1)
        layout.addWidget(self.session_list, 1)
        # 没有会话时给一句安静的提示（不是一片黑）
        self.rail_empty = QLabel("还没有会话", self.session_list.viewport())
        self.rail_empty.setObjectName("assistant-rail-empty")
        self.rail_empty.move(14, 6)
        self.rail_empty.hide()

        # 底部导航与上面的会话列表之间一条发丝线：两块功能不靠空白去猜边界
        rule = QFrame(rail)
        rule.setObjectName("assistant-rail-rule")
        rule.setFixedHeight(1)
        layout.addWidget(rule)

        nav = QVBoxLayout()
        nav.setContentsMargins(0, 0, 0, 0)
        nav.setSpacing(2)
        self.settings_button = QPushButton("设置", rail)
        self.settings_button.setObjectName("assistant-open-settings")
        self.settings_button.setIcon(
            tinted_icon(self.settings_button, "settings", theme.INK_MUTED, 16))
        self.task_log_button = QPushButton("任务记录", rail)
        self.task_log_button.setObjectName("assistant-open-tasklog")
        self.task_log_button.setIcon(
            tinted_icon(self.task_log_button, "todo", theme.INK_MUTED, 16))
        for button in (self.settings_button, self.task_log_button):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAutoDefault(False)
            button.setIconSize(QSize(16, 16))
            nav.addWidget(button)
        nav.addSpacing(2)
        layout.addLayout(nav)
        return rail

    def _build_header(self) -> QFrame:
        """64px 细头：左边当前会话标题，右边模型名 + 状态点 + 两个窗口按钮。"""
        header = QFrame(self)
        header.setObjectName("assistant-header")
        header.setFixedHeight(HEADER_HEIGHT)
        row = QHBoxLayout(header)
        # 右侧留出浮层窗口按钮的位置（24 + 28 + 28 + 间距）；左边贴内容轴
        row.setContentsMargins(theme.CONTENT_AXIS, 0, 108, 0)
        row.setSpacing(12)

        self.title_label = QLabel("工作台", header)
        self.title_label.setObjectName("assistant-title")
        row.addWidget(self.title_label, 1)

        self.status_label = QLabel("", header)
        self.status_label.setObjectName("assistant-status")
        row.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        # 免确认执行的红色小徽标：默认隐藏，由 `refresh_status()` 按档位显隐
        self.exec_trust_badge = _TrustBadge(header)
        self.exec_trust_badge.clicked.connect(self.open_settings)
        row.insertWidget(row.indexOf(self.status_label), self.exec_trust_badge, 0,
                         Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.header = header
        return header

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
        self.close_button.setToolTip("关闭（结束本轮并释放窗口）")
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
        layout.setContentsMargins(16, 6, 8, 6)
        layout.setSpacing(10)
        self.input = AttachmentTextEdit(composer)
        self.input.setObjectName("assistant-input")
        self.input.setPlaceholderText("要肥鱼帮你做什么？Enter 发送 / Shift+Enter 换行")
        self.input.setFrameShape(QFrame.Shape.NoFrame)
        self.send_button = QPushButton(composer)
        self.send_button.setObjectName("assistant-send")
        self.send_button.setFixedSize(36, 36)
        self.send_button.setIcon(
            tinted_icon(self.send_button, "send", theme.SURFACE, 16,
                        disabled_color=theme.INK_MUTED))
        self.send_button.setIconSize(QSize(16, 16))
        self.send_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_button.setToolTip("发送（Enter）")
        self.send_button.setAccessibleName("发送")
        self.send_button.setAutoDefault(False)
        self.send_button.setDefault(False)
        # 运行态：发送键原位换成红色描边的圆形停止键（复审 P1：不再是一个弱权重小按钮）
        self.stop_button = QPushButton(composer)
        self.stop_button.setObjectName("assistant-stop")
        self.stop_button.setFixedSize(36, 36)
        self.stop_button.setIcon(
            tinted_icon(self.stop_button, "stop", theme.FAIL, 16))
        self.stop_button.setIconSize(QSize(16, 16))
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.setToolTip("停止这一轮")
        self.stop_button.setAccessibleName("停止")
        self.stop_button.setAutoDefault(False)
        self.stop_button.hide()
        layout.addWidget(self.input, 1)
        layout.addWidget(self.stop_button, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.send_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.composer = composer
        return composer

    def _style(self) -> None:
        self.setStyleSheet(load_stylesheet(self.config))
        for zone in (self.rail, self.header):
            self._install_move_zone(zone)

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
        """把一块区域变成拖动区（侧轨品牌块与主区细头）。"""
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
        self.stop_button.clicked.connect(self.stop_message)
        self.new_session_button.clicked.connect(self.new_session)
        self.session_list.currentRowChanged.connect(self._on_session_row_changed)
        # 会话列表的悬停/点按/双击自己接：行内按钮的命中框由 `rail_row_actions`
        # 算，和委托画出来的那一份是同一处几何。
        self.session_list.viewport().installEventFilter(self)
        self.session_search.textChanged.connect(self._on_session_query_changed)
        self._spin_timer.timeout.connect(self._advance_spin)
        self.settings_button.clicked.connect(self.open_settings)
        self.task_log_button.clicked.connect(self.open_task_log)
        self.minimize_button.clicked.connect(self.showMinimized)
        self.close_button.clicked.connect(self.close)
        self.compaction_applied.connect(self._on_compaction_applied)
        self.input.installEventFilter(self)
        self.input.textChanged.connect(self._sync_send_enabled)
        # 附件：输入框的拖放/粘贴入口 → 托盘；被拒的原因与"能不能发"都回到本窗。
        self.attachments.bind_input(self.input)
        self.attachments.notice.connect(self._flash_attachment_notice)
        self.attachments.changed.connect(self._sync_send_enabled)
        # 输入焦点用属性驱动（QSS 的容器 :focus-within 在 Qt 上不可靠）
        self.composer.setProperty("focused", False)
        # 消息区的可用宽度会随窗口与抽屉变化：视口一变就把气泡的宽度上限重算一遍。
        self.conversation.viewport().installEventFilter(self)
        bar = self.conversation.verticalScrollBar()
        bar.rangeChanged.connect(self._on_scroll_range_changed)
        bar.valueChanged.connect(self._on_scroll_value_changed)
        self._sync_send_enabled()
        self.service.started.connect(self._on_started)
        self.service.delta.connect(self._on_delta)
        self.service.activity.connect(self._on_activity)
        self.service.finished.connect(self._on_finished)
        self.service.error.connect(self._on_error)
        self.service.stopped.connect(self._on_stopped)
        # 执行卡片：归属过滤 + 100ms 节流都在既有 Presenter 里，本窗只给它两个读数
        self.exec_cards = ExecCardPresenter(
            session_id_provider=self._current_session_id,
            bubble_provider=self._active_bubble,
            parent=self,
        )
        self.exec_cards.attach()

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

    def eventFilter(self, obj, event):  # noqa: N802 (Qt 命名)
        if obj is self.input and event.type() == QEvent.Type.FocusIn:
            self._set_composer_focused(True)
        elif obj is self.input and event.type() == QEvent.Type.FocusOut:
            self._set_composer_focused(False)
        if obj is self.input and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                    self.send_message()
                    return True
        elif obj is self.conversation.viewport() and event.type() == QEvent.Type.Resize:
            self._sync_bubble_widths()
        elif obj is self.main_frame and event.type() == QEvent.Type.Resize:
            self._layout_overlay()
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
        return turn_mod.status_summary(self.config)

    def refresh_status(self) -> None:
        self.settings = self.config.chat_settings()
        self.status_label.setText(self.status_text())
        # 「执行每次都要确认」这件事留在**设置说明 + 真实确认卡**里；细头只在悬停时
        # 说一句，不常驻一枚警句 chip（用户反馈：一屏安全提示太丑）。
        # 复审 P2：顶栏只留「工作区」——模型名对普通用户没有价值，但也没扔：
        # 它挂在同一行的 tooltip 里（想查的人悬停就能看到），和执行说明拼成一句。
        model = str(self.settings.active_config.model or "")
        parts = [f"模型 {model}"] if model else []
        if turn_mod.auto_exec_confirmed(self.config):
            parts.append("执行已开启：助手跑内置配方不再弹确认框（完全授权），每次执行都有记录。")
        elif turn_mod.needs_confirmation(self.config):
            parts.append("执行已开启：每条命令都会先弹一次确认框。")
        self.status_label.setToolTip("\n".join(parts))
        self._sync_exec_trust_badge()

    def _sync_exec_trust_badge(self) -> None:
        """徽标只在「完全授权 + 执行能力开着」时出现（缺一个就是在说一件做不到的事）。"""
        badge = getattr(self, "exec_trust_badge", None)
        if badge is None:
            return
        badge.setVisible(turn_mod.auto_exec_confirmed(self.config))

    def chip_visible(self) -> bool:
        """细头还有没有「命令需确认」chip：视觉第二版把它去掉了，恒为 ``False``。

        保留这个方法给"顶部不该出现警句"的回归用例读——它现在是一条**永假**断言，
        写进测试里比删掉更能防回潮。
        """
        return False

    def state_text(self) -> str:
        return self.state_label.text()

    def _set_state(self, text: str, *, kind: str = "", tooltip: str = "") -> None:
        self.state_label.setToolTip(str(tooltip or ""))
        self.state_label.setText(str(text))
        if not kind:
            self.state_label.setToolTip("")
        self.state_label.setProperty("state", kind)
        style = self.state_label.style()
        if style is not None:
            style.unpolish(self.state_label)
            style.polish(self.state_label)
        dot_kind = {"failed": "failed", "stopped": "stopped", "busy": "busy"}.get(
            str(kind), "idle")
        self.status_dot.set_kind(dot_kind, accent=self._accent)

    # ------------------------------------------------------------ 抽屉与只读对话框
    def _ensure_drawer(self, page: int):
        """按需建抽屉（两页共用同一个抽屉容器；page: 0=设置 1=任务记录）。"""
        if self.drawer is None:
            from .settings import AssistantSettingsDrawer
            from .task_log import TaskLogDrawer

            self.drawer = QFrame(self.main_frame)
            self.drawer.setObjectName("assistant-drawer")
            self.drawer.setFixedWidth(self._drawer_width())
            # 左缘一道极淡的投影：覆盖层要能看出"浮在主区之上"，但不能是一块阴影板
            # 复审 P1：左缘的蓝色光晕过饱和，换成中性的扩散阴影
            # `0 0 24px rgba(20, 40, 90, .12)`
            shadow = QGraphicsDropShadowEffect(self.drawer)
            shadow.setBlurRadius(24.0)
            shadow.setOffset(0.0, 0.0)
            shadow.setColor(QColor(20, 40, 90, 31))
            self.drawer.setGraphicsEffect(shadow)
            drawer_layout = QVBoxLayout(self.drawer)
            drawer_layout.setContentsMargins(0, 0, 0, 0)
            drawer_layout.setSpacing(0)

            # 抽屉自己的页头：一行「设置 / 任务记录」+ 关闭按钮。侧轨打开抽屉时会
            # 收起让位，所以关闭入口必须在这里，不能只挂在侧轨的导航项上。
            header = QFrame(self.drawer)
            header.setObjectName("assistant-drawer-header")
            header.setFixedHeight(60)
            header_layout = QHBoxLayout(header)
            header_layout.setContentsMargins(20, 14, 96, 12)
            header_layout.setSpacing(8)
            self.drawer_title = QLabel("助手设置", header)
            self.drawer_title.setObjectName("assistant-drawer-title")
            self.drawer_title.setFont(theme.sans_font(17, QFont.Weight.DemiBold))
            self.drawer_close = QPushButton("收起", header)
            self.drawer_close.setObjectName("assistant-drawer-close")
            self.drawer_close.setProperty("variant", "ghost")
            self.drawer_close.setCursor(Qt.CursorShape.PointingHandCursor)
            self.drawer_close.setToolTip("收起抽屉（Esc 也可以）")
            self.drawer_close.setAccessibleName("收起抽屉")
            self.drawer_close.setAutoDefault(False)
            self.drawer_close.clicked.connect(self.close_drawer)
            header_layout.addWidget(self.drawer_title)
            header_layout.addStretch(1)
            header_layout.addWidget(self.drawer_close)
            drawer_layout.addWidget(header)

            self.settings_drawer = AssistantSettingsDrawer(self.config, self.drawer)
            self.task_log_drawer = TaskLogDrawer(self.config, self.drawer)
            self.drawer_stack = QStackedWidget(self.drawer)
            self.drawer_stack.setObjectName("assistant-drawer-stack")

            def _scroll_page(page: QWidget) -> QScrollArea:
                """抽屉页必须能滚：九条权限/人设的说明都长，硬塞进一屏会把行压扁。"""
                scroll = QScrollArea(self.drawer)
                scroll.setObjectName("assistant-drawer-scroll")
                scroll.setWidgetResizable(True)
                scroll.setFrameShape(QFrame.Shape.NoFrame)
                scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                scroll.setWidget(page)
                return scroll

            self.drawer_stack.addWidget(_scroll_page(self.settings_drawer))
            self.drawer_stack.addWidget(_scroll_page(self.task_log_drawer))
            drawer_layout.addWidget(self.drawer_stack, 1)

            # 保存 / 撤销**粘在抽屉底部**：滚动到哪都够得着（第三版要求，别淹没在滚动里）
            self.drawer_footer = QFrame(self.drawer)
            self.drawer_footer.setObjectName("assistant-drawer-footer")
            footer_layout = QVBoxLayout(self.drawer_footer)
            footer_layout.setContentsMargins(0, 0, 0, 0)
            footer_layout.setSpacing(0)
            if self.settings_drawer.actions_bar is not None:
                footer_layout.addWidget(self.settings_drawer.actions_bar)
            drawer_layout.addWidget(self.drawer_footer)
            self.drawer.hide()
            self.drawer.raise_()
            self.drawer_footer.setVisible(False)
            # 抽屉内的入口按钮：设置页 ↔ 任务记录页
            self.settings_drawer.settings_saved.connect(self._on_settings_saved)
            self.settings_drawer.exec_status_requested.connect(self.open_exec_status)
            self.settings_drawer.task_log_requested.connect(self.open_task_log)
            # 有未保存的改动时侧轨要看得见（抽屉收起之后唯一可见的提示）
            self.settings_drawer.unsaved_changed.connect(self._on_settings_unsaved)
            # 抽屉构造时就可能接住上一次关窗留下的草稿（那时信号还没接上）：先对齐一次
            self._sync_settings_rail()
        return self.drawer_stack

    def _show_drawer(self, page: int, title: str) -> None:
        self.drawer_title.setText(title)
        self.drawer_stack.setCurrentIndex(page)
        # 页脚只属于设置页（任务记录是只读列表，底部不放操作）
        if self.drawer_footer is not None:
            self.drawer_footer.setVisible(page == 0)
        # 覆盖层：侧轨不动、主区不重排；遮罩盖住主区提示"点这里收起"。
        self._layout_overlay()
        self.scrim.show()
        self.scrim.raise_()
        self.drawer.show()
        self.drawer.raise_()
        self._raise_floating()

    def _drawer_width(self) -> int:
        """抽屉宽度按窗口宽度收一档（940 → 400，窄窗 → 380）。"""
        return DRAWER_WIDTH if self.width() >= COMPACT_BREAKPOINT else COMPACT_DRAWER_WIDTH

    def _layout_overlay(self) -> None:
        """把遮罩、抽屉、窗口按钮浮层、resize 提示摆到位（覆盖层+浮层，都靠手摆）。"""
        frame = getattr(self, "main_frame", None)
        if frame is None:
            return
        if self.scrim is not None:
            self.scrim.setGeometry(frame.rect())
            if self.drawer is not None:
                self.scrim.set_fade_edge(self.drawer.x())
        if self.drawer is not None:
            # 抽屉是**浮起来的白卡**：四边留 DRAWER_INSET 的呼吸间隙（右侧也不贴窗口边），
            # 圆角/描边/阴影由 QSS 与 QGraphicsDropShadowEffect 给。
            inset = theme.DRAWER_INSET
            width = self._drawer_width()
            self.drawer.setFixedWidth(width)
            self.drawer.setGeometry(
                frame.width() - width - inset, inset,
                width, max(0, frame.height() - inset * 2))
        self._raise_floating()

    def _raise_floating(self) -> None:
        """窗口按钮与 resize 提示永远压在最上层（抽屉覆盖主区时也不许被盖住）。"""
        for widget in (getattr(self, "window_controls", None),
                       getattr(self, "resize_grip", None)):
            if widget is not None:
                widget.raise_()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        compact = self.width() < COMPACT_BREAKPOINT
        self.rail.setFixedWidth(COMPACT_RAIL_WIDTH if compact else SIDEBAR_WIDTH)
        # 两个浮层现在装在外壳里（坐标相对外壳，不含窗口四边的阴影边距）。
        shell = getattr(self, "shell", None)
        if shell is not None:
            if hasattr(self, "window_controls"):
                controls = self.window_controls
                controls.move(shell.width() - controls.width() - 14,
                              max(4, (HEADER_HEIGHT - controls.height()) // 2))
            if hasattr(self, "resize_grip"):
                grip = self.resize_grip
                grip.move(shell.width() - grip.width() - 8,
                          shell.height() - grip.height() - 8)
        self._layout_overlay()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.key() == Qt.Key.Key_Escape and self.drawer_page():
            self.close_drawer()
            event.accept()
            return
        super().keyPressEvent(event)

    def open_settings(self) -> None:
        """打开右侧「设置」抽屉（再点一次收起）。"""
        stack = self._ensure_drawer(0)
        # 用 isHidden 而不是 isVisible：面板本身没 show 过时子控件 isVisible 恒 False，
        # 那会让"再点一次收起"永远失效（也让测试读不到抽屉状态）。
        if not self.drawer.isHidden() and stack.currentIndex() == 0:
            self.close_drawer()
            return
        # **不重填表单**（复审 P1-3）：用户还没保存的草稿归控件所有，重开抽屉不许替他
        # 撤销。`activate()` 在没有草稿时才按配置回读（外部改过配置就跟着更新）。
        self.settings_drawer.activate()
        self._show_drawer(0, "助手设置")

    def open_task_log(self) -> None:
        """打开右侧「任务记录」抽屉并刷新一次（只读、不轮询）。"""
        self._ensure_drawer(1)
        self.task_log_drawer.refresh()
        self._show_drawer(1, "任务记录")

    def close_drawer(self) -> None:
        """收起抽屉（遮罩点击 / Esc / 「收起」按钮三条入口共用这一条路径）。

        收起**不是放弃**：草稿留在控件里，这里只按当前值重算状态行与侧轨标记，让"还没
        保存"这件事在抽屉收起之后仍然看得见（复审 P1-3）。
        """
        drawer = getattr(self, "settings_drawer", None)
        if drawer is not None:
            drawer.sync_pending()
        if self.drawer is not None:
            self.drawer.hide()
        if self.scrim is not None:
            self.scrim.hide()

    def _on_settings_unsaved(self, dirty: bool) -> None:
        """抽屉报告"还有没有未保存的改动"：侧轨「设置」按钮上挂个看得见的标记。"""
        dirty = bool(dirty)
        self.settings_button.setText(UNSAVED_SETTINGS_LABEL if dirty else SETTINGS_LABEL)
        self.settings_button.setToolTip(UNSAVED_SETTINGS_TIP if dirty else SETTINGS_TIP)

    def _sync_settings_rail(self) -> bool:
        """对齐侧轨的未保存标记，返回此刻是否有草稿。

        抽屉是**按需**建的，所以"上一次关窗留下的草稿"要在没有抽屉时也能报出来——
        不然用户重开助手看到的还是干干净净的「设置」，那条草稿就等于悄悄藏起来了。
        """
        drawer = getattr(self, "settings_drawer", None)
        if drawer is not None:
            dirty = bool(drawer.is_dirty())
        else:
            from .settings import has_stashed_draft

            dirty = has_stashed_draft(self.config)
        self._on_settings_unsaved(dirty)
        return dirty

    def rail_visible(self) -> bool:
        """侧轨现在看得见吗（覆盖层方案下它**恒为真**，用来防回潮）。"""
        return not self.rail.isHidden()

    def drawer_page(self) -> str:
        """当前抽屉页（测试/面板状态用）：``""`` / ``"settings"`` / ``"task_log"``。"""
        if self.drawer is None or self.drawer.isHidden():
            return ""
        return "settings" if self.drawer_stack.currentIndex() == 0 else "task_log"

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

    # ------------------------------------------------------------ 附件
    @property
    def attachment_paths(self) -> list:
        """输入区现在挂着的附件路径（真值在托盘里，这里只读）。"""
        return self.attachments.attachment_paths

    def add_attachments(self, paths) -> list:
        """加附件（与聊天窗同名同义）：返回真正被接收的路径。"""
        return self.attachments.add_attachments(paths)

    def attachment_notice_text(self) -> str:
        """最近一次"被拒/超限"的可见原因（空串 = 没有提示）。"""
        return self.attachment_notice.text()

    def _flash_attachment_notice(self, message: str) -> None:
        """被拒/超限的原因贴 5 秒：失败要看得见（不静默吞掉，也不弹模态框）。"""
        text = str(message or "").strip()
        if not text:
            return
        self.attachment_notice.setText(text)
        self.attachment_notice.show()
        # 带上下文对象：面板销毁时定时器自动取消，不回调到已删控件
        QTimer.singleShot(5000, self.attachment_notice, self._clear_attachment_notice)

    def _clear_attachment_notice(self) -> None:
        self.attachment_notice.setText("")
        self.attachment_notice.hide()

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt API
        """面板级投放：本地文件或位图才算我们接得住的东西。"""
        if self.attachments.accepts_mime(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self.dragEnterEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self.attachments.drop_mime(event.mimeData()):
            event.acceptProposedAction()
            return
        # 网页链接/纯文本：不硬造成附件，交回 Qt（与聊天窗既有的落空口径一致）
        super().dropEvent(event)

    def input_enabled(self) -> bool:
        """现在还能不能发下一句（忙的时候不能）。"""
        return not self._busy and self.input.isEnabled()

    def send_enabled(self) -> bool:
        """发送键是不是活的：空输入 / 忙的时候都禁用（空输入按下去只会什么都不发生）。"""
        return self.send_button.isEnabled()

    def _sync_send_enabled(self) -> None:
        # 只有附件没有文字也能发（与聊天窗同一条口径）
        self.send_button.setEnabled(
            not self._busy
            and (bool(self.input_text().strip()) or bool(self.attachment_paths)))

    def _set_busy(self, busy: bool) -> None:
        changed = self._busy != bool(busy)
        self._busy = bool(busy)
        # 原位互换：运行态露红色圆形停止键、藏发送键；空闲反过来
        self.stop_button.setVisible(self._busy)
        self.send_button.setVisible(not self._busy)
        self._sync_send_enabled()
        # 在跑的那一行要立刻出现/收掉活动标记（删除键同时消失/回来）
        if changed:
            self.refresh_sessions()

    # ------------------------------------------------------------ 空态
    def empty_state_visible(self) -> bool:
        """消息区现在显示的是空态（欢迎面）吗。"""
        return self.conversation_stack.currentWidget() is self.empty_page

    def _sync_empty_state(self) -> None:
        """有消息就看消息区，没消息就看欢迎面。"""
        self.conversation_stack.setCurrentWidget(
            self.conversation if self._bubbles else self.empty_page)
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

    def header_title(self) -> str:
        """细头那一行：空态写「工作台」，有消息时写当前会话标题（不重复同一句话）。"""
        if self._bubbles:
            return self.session_title()
        return "工作台"

    def _sync_header_title(self) -> None:
        if hasattr(self, "title_label"):
            self.title_label.setText(self.header_title())

    def session_title(self) -> str:
        """细头里那一行当前会话标题（自定义标题 → 首条用户消息 → 「新对话」）。"""
        custom = str(getattr(self.session, "custom_title", "") or "").strip()
        if custom:
            return custom[:TITLE_CHARS]
        for message in getattr(self.session, "messages", ()) or ():
            if message.role == ROLE_USER:
                first = str(message.content or "").strip().splitlines()
                if first and first[0].strip():
                    return first[0].strip()[:TITLE_CHARS]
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
        self._session_metas = list(self.store.list_meta(session_view.character_id()))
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
            self.session_list.clear()
            row = 0
            if show_headers:
                for name, members in groups:
                    header = QListWidgetItem(name)
                    header.setData(GROUP_ROLE, name)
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
        self._sync_rail_empty(bool(metas))
        self._sync_search_count(len(metas))
        self._sync_spin_timer()
        self._sync_header_title()

    def _add_session_item(self, meta, row: int, *, current: str, running: str) -> None:
        item = QListWidgetItem(self._session_title(meta))
        item.setData(Qt.ItemDataRole.UserRole, meta.session_id)
        item.setData(TIME_ROLE, format_relative_time(meta.updated_at))
        item.setData(BUSY_ROLE, meta.session_id == running)
        self.session_list.addItem(item)
        if meta.session_id == current:
            self.session_list.setCurrentRow(row)

    @staticmethod
    def _session_group(updated_at: str, today) -> str:
        """一条会话属于哪一组：``今天`` / ``更早``（时间读不出来的一律算更早）。"""
        try:
            stamp = datetime.fromisoformat(str(updated_at or ""))
        except ValueError:
            return "更早"
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        try:
            local = stamp.astimezone()
        except (ValueError, OSError):
            return "更早"
        return "今天" if local.date() == today else "更早"

    def _group_sessions(self, metas) -> list[tuple[str, list]]:
        """按「今天 → 更早」分组（顺序跟着列表原有的 updated_at 倒序走）。"""
        today = datetime.now().astimezone().date()
        buckets: dict[str, list] = {"今天": [], "更早": []}
        for meta in metas:
            buckets[self._session_group(getattr(meta, "updated_at", ""), today)].append(meta)
        return [(name, members) for name, members in buckets.items() if members]

    def _sync_search_count(self, count: int) -> None:
        """搜索非空时把命中条数写在列表上方；清空搜索就把这一行收掉。"""
        if not hasattr(self, "recent_label"):
            return
        if not self._query_key():
            self.recent_label.setText("")
            self.recent_label.hide()
            return
        self.recent_label.setText(f"找到 {count} 条")
        self.recent_label.show()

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
        session = self.store.load(session_id, session_view.character_id())
        if session is None:
            return
        self.session = session
        self._load_session()
        self.refresh_sessions()

    def new_session(self) -> None:
        if self._busy:
            return
        self.session = session_view.new_session(
            self.config,
            provider_id=self.settings.active_provider,
            system_prompt=resolve_persona(self._persona_raw()),
        )
        self._load_session()
        self.refresh_sessions()

    # ---- 搜索 ------------------------------------------------------------
    def _on_session_query_changed(self, _text: str) -> None:
        """搜索只过滤显示：不读盘、不改任何会话数据。"""
        self._rebuild_session_rows()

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
        visible = row == self.session_list.currentRow() or row == self._rail_hover_row
        if not visible:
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
        """只有在跑的那一行存在时才转圈（空闲时停表，不做无意义的重画）。"""
        visible = self.session_list.count() > 0 and bool(self._running_session_id())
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
        if session_id == self._current_session_id():
            session = self.session
        else:
            session = self.store.load(session_id, session_view.character_id())
        if session is None:
            return False
        session.custom_title = text
        if not self.store.save(session):
            return False
        self.refresh_sessions()
        return True

    # ---- 删除 ------------------------------------------------------------
    def delete_session(self, session_id: str) -> bool:
        """删一条会话（真删：会话文件与 sidecar 一起删，不做回收站）。

        正在跑的那一条**不给删**——菜单里已置灰，直调这里也一律拒绝（别硬抢）。
        删掉当前正在看的那条会切到列表里的下一条，没有下一条就回到空态。
        """
        if not session_id or session_id == self._running_session_id():
            return False
        # 先确认这条会话还在：不存在的 id 不该先弹一个确认框再报失败
        session = self.store.load(session_id, session_view.character_id())
        if session is None:
            self.refresh_sessions()
            return False
        if not self._confirm_delete_session(self._title_of_session(session_id)):
            return False
        was_current = session_id == self._current_session_id()
        row = self._row_of_session(session_id)
        if not self.store.delete(session):
            return False
        if was_current:
            self._select_after_delete(row, session_id)
        else:
            self.refresh_sessions()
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

    def _build_delete_dialog(self, title: str) -> QMessageBox:
        """删除确认框：**默认按钮是取消**，Esc 也落到取消。"""
        box = QMessageBox(self)
        box.setObjectName("assistant-delete-confirm")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("删除会话")
        box.setText(f"删除会话「{title or '新对话'}」？")
        box.setInformativeText("会话文件会从磁盘删掉，\n删了不能恢复。")
        delete_button = box.addButton("删除", QMessageBox.ButtonRole.DestructiveRole)
        delete_button.setObjectName("assistant-delete-confirm-yes")
        cancel_button = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        cancel_button.setObjectName("assistant-delete-confirm-cancel")
        box.setDefaultButton(cancel_button)
        box.setEscapeButton(cancel_button)
        # `addButton()` 建出来的按钮，样式在**创建那一刻**就按当时的（空）objectName 定下了：
        # 之后改名不会重新匹配 `#assistant-delete-confirm-yes` 这类 ID 规则（实测：同一条
        # 规则写在面板样式表里完全不生效，写在确认框自己的样式表里就生效）。把同一份样式
        # 表再挂到这个框上，强制整棵子树重新 polish 一次——颜色仍然只有一个来源（.qss）。
        box.setStyleSheet(self.styleSheet())
        box._delete_button = delete_button
        return box

    def _confirm_delete_session(self, title: str) -> bool:
        box = self._build_delete_dialog(title)
        try:
            box.exec()
            clicked = box.clickedButton()
        finally:
            box.deleteLater()
        return clicked is not None and clicked is box._delete_button

    # ---- 菜单 ------------------------------------------------------------
    def build_session_menu(self, session_id: str) -> QMenu:
        """会话行的操作菜单：复制路径（有文件才有）/ 重命名 / 删除会话。"""
        menu = QMenu(self)
        menu.setObjectName("assistant-session-menu")
        menu.setToolTipsVisible(True)
        # 圆角菜单要靠逐像素 alpha：Windows QPA 只在"没有原生边框"时才给带 alpha 的
        # 表面挂 WS_EX_LAYERED，少了这两行，圆角外那几像素会被画成不透明白角。
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        if sys.platform == "win32":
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

    # ------------------------------------------------------------ 消息格
    def _active_bubble(self):
        return self._bubbles[-1] if self._bubbles else None

    def _clear_bubbles(self) -> None:
        for bubble in self._bubbles:
            bubble.setParent(None)
            bubble.deleteLater()
        self._bubbles = []
        self._sync_empty_state()

    def _add_bubble(self, role: str, text: str = "") -> AssistantBubble:
        bubble = AssistantBubble(
            role, text, self.conversation_body,
            pet_window=self.pet_window, config=self.config,
            # 当前步右侧的「取消」就是这一轮的停止入口（同一个 stop_message）
            on_cancel=self.stop_message,
            # 卡头 `⋯` 里的「打开记录」= 同一张任务记录抽屉（没有第二套历史面）
            on_open_log=self.open_task_log)
        bubble.retry_requested.connect(self.retry_last_turn)
        self.conversation_layout.insertWidget(self.conversation_layout.count() - 1, bubble)
        self._bubbles.append(bubble)
        self._sync_empty_state()
        self._sync_bubble_widths()
        self._scroll_to_bottom()
        return bubble

    def _sync_bubble_widths(self) -> None:
        """把消息区的可用宽度发给每一格（内容宽度 + 角色上限 + 可用宽度三者取小）。

        这一步是必需的：富文本自动换行的 `QLabel` 自己报的首选宽度很小，不夹一遍的
        话气泡会被布局挤成一条窄柱（真机截图里正是这样）。可用宽度要扣掉消息区
        自己的左右留白，否则最后一列会被视口裁掉；860 档同时把交付单标签列收到 48。
        """
        margins = self.conversation_layout.contentsMargins()
        available = max(
            0,
            self.conversation.viewport().width() - margins.left() - margins.right() - 8)
        compact = self.width() < COMPACT_BREAKPOINT
        for bubble in self._bubbles:
            bubble.apply_available_width(available, compact=compact)

    def _load_session(self) -> None:
        self._clear_bubbles()
        for message in getattr(self.session, "messages", ()):
            bubble = self._add_bubble(message.role, message.content)
            if message.role != ROLE_ASSISTANT:
                continue
            reasoning, steps, activity = self._split_activity(message.activity)
            if reasoning or activity:
                bubble.thinking.restore(reasoning, activity)
            # 落盘的终态要恢复成终态：重开时"这轮失败了/被停下了"仍看得见，
            # 不会被画成一条正常完成的回复。成功那条没有标记（它只由 `_on_finished`
            # 写出），所以"没有标记"= 做完了，这是证据而不是猜测。
            state = terminal_state_of(message.content) or STATE_DONE
            bubble.set_state(state)
            self._restore_turn_records(bubble, message.content, steps)
        self._sync_header_title()
        self._scroll_to_bottom()

    @staticmethod
    def _split_activity(activity) -> tuple[str, list, list]:
        """把落盘的 `activity` 分回**步骤行**与**思考面板的进度行**。

        助手这一侧只有一条写入口（`_bubble_records`）：思考面板的进度 + `steps_text()`
        的行一起进 `activity`。重开时按行判：认得出是步骤播报的（`cards.line_is_step`）
        进步骤条，其余的还回思考面板——两类行都不丢，也不互相污染。
        """
        steps: list = []
        others: list = []
        for line in activity or ():
            text = str(line or "")
            if cards_mod.line_is_step(text):
                steps.append(text)
            elif text.strip():
                others.append(text)
        return "", steps, others

    def _restore_turn_records(self, bubble, content: str, steps: list) -> None:
        """重开的那张卡要有**工作单**：步骤/水线/交付语，失败时连原因行一起回来。"""
        if steps:
            bubble.restore_steps(steps)
        state = bubble.state()
        if state == STATE_FAILED:
            reason = self._terminal_reason(content, TERMINAL_FAILED_MARK)
            prior = bubble.steps.lines()[:-1] if bubble.steps is not None else []
            bubble.set_conclusion(
                cards_mod.failure_headline(reason or content), reason,
                cards_mod.file_fact(prior) if prior else "")
        elif state == STATE_STOPPED:
            bubble.set_conclusion("已按你的要求停下，这一轮没有做完。", "")
        elif steps and not bubble.file_fact():
            bubble.set_conclusion(
                "", "", cards_mod.file_fact(bubble.steps.lines()))
        if steps:
            bubble.sync_facts()

    @staticmethod
    def _terminal_reason(content: str, mark: str) -> str:
        """从落盘正文里把"（本轮失败，未完成）原因：xxx"的原因摘出来（没有就是空串）。"""
        for line in reversed(str(content or "").splitlines()):
            text = line.strip()
            if not text.startswith(mark):
                continue
            rest = text[len(mark):].strip()
            if rest.startswith("原因："):
                return rest[len("原因："):].strip()
            return ""
        return ""

    def _scroll_to_bottom(self) -> None:
        """贴底：用户没往上翻的时候，内容长高多少就跟到多底。

        只 `setValue(maximum())` 是不够的——此刻布局还没算完，`maximum()` 是**旧**
        范围（失败原因、步骤行都会让这一格瞬间长高）。所以真正负责跟底的是
        `rangeChanged`：范围一变就跳到底，除非用户自己往上滚了（`_stick_to_bottom`
        在 `valueChanged` 里按"是否还在底部"重算）。
        """
        self._stick_to_bottom = True
        bar = self.conversation.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _scroll_to_bottom_soon(self) -> None:
        """等这一轮的布局算完再滚一次（贴底标志先立上，范围变化会自己跟上去）。"""
        self._stick_to_bottom = True
        QTimer.singleShot(0, self._scroll_to_bottom)

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        if self._stick_to_bottom:
            bar = self.conversation.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _on_scroll_value_changed(self, value: int) -> None:
        bar = self.conversation.verticalScrollBar()
        self._stick_to_bottom = value >= bar.maximum() - 4

    # ------------------------------------------------------------ 发送
    def last_user_text(self) -> str:
        """上一条用户消息的原文（「重试」据此重发同一句话）。"""
        for bubble in reversed(self._bubbles):
            if bubble.role == ROLE_USER:
                text = bubble.text().strip()
                if text:
                    return text
        for message in reversed(getattr(self.session, "messages", ()) or ()):
            if message.role == ROLE_USER and str(message.content or "").strip():
                return str(message.content).strip()
        return ""

    def retry_last_turn(self) -> bool:
        """「重试」：把上一条用户消息按现有回合逻辑**重发一次**。

        不新增网络层、不改确认闸：与用户手打同一句话再按发送完全同一条路径；
        忙的时候直接拒绝（避免两条回合交叉）。返回是否真的发出去了。
        """
        if self._busy:
            return False
        text = self.last_user_text()
        if not text:
            return False
        self._send_text(text)
        return True

    def send_message(self) -> None:
        if self._busy:
            return
        text = self.input_text().strip()
        if not text and not self.attachment_paths:
            return
        self._send_text(text, clear_input=True)

    def _send_text(self, text: str, *, clear_input: bool = False) -> None:
        """一条回合的发送主体（手打与「重试」共用）。

        附件是**本条消息的一部分**（与 AI 对话同一条口径，`pet/chat/widgets.py:2057`）：

        - 喂给模型的那段（`request_text`）带文本附件内容；图片走既有的 image_url 段；
        - 落盘/上屏那句（`display_text`）只写用户看得懂的话 + 附件名，所以消息里
          永远看得出这条发过什么文件；
        - 发送后托盘清空（只回收我们自己的剪贴板临时文件，原文件一个字节都不动）。
        """
        text = str(text or "").strip()
        attachment_names = [path.name for path in self.attachment_paths]
        if not text and not attachment_names:
            return
        self.refresh_status()
        if self._handle_remember(text):
            return
        attachment_context = self.attachments.attachment_prompt()
        image_payloads = self.attachments.image_payloads()
        display_text = text or "请查看附件"
        if attachment_names:
            display_text += "\n\n附件：" + "、".join(attachment_names)
        request_text = text or "请分析这些附件。"
        if attachment_context:
            request_text += "\n\n" + attachment_context
        try:
            plan = turn_mod.prepare_turn(
                self.config, user_text=request_text, session=self.session,
                display_text=display_text, image_payloads=image_payloads,
            )
        except Exception as exc:  # noqa: BLE001 - 装配失败要如实显示，不能静默
            log.exception("助手回合装配失败")
            self._set_state("失败", kind=STATE_FAILED, tooltip=f"失败：{exc}")
            return

        self.session = plan.session
        # 先落盘再发：装配/网络任何一步挂掉，用户的问题都还在。
        # `append_messages` 对"还没落盘的新会话"返回 (None, False)（那是并发删除路径的
        # 语义），所以新会话要走本地追加 + save 的兜底——与聊天窗同一条。
        synced, _absorbed = self.store.append_messages(self.session, [plan.user_message])
        if synced is None:
            self.session.messages.append(plan.user_message)
            self.store.save(self.session)
        else:
            self.session = synced
        self._add_bubble(ROLE_USER, plan.user_message.content)
        self._add_bubble(ROLE_ASSISTANT).set_state(STATE_STREAMING)
        if clear_input:
            self.set_input_text("")
        self.attachments.clear_attachments()
        self._set_state("正在处理…", kind="busy")
        self._set_busy(True)
        self._sync_header_title()

        request_id = uuid.uuid4().hex
        self._active_request_id = request_id
        self._active_runtime = plan.runtime
        self.service.send(plan.messages, plan.provider_config, request_id=request_id)
        # 发送侧滚动摘要（与 AI 对话同一条纪律：只改发给模型的那一份，原文不动）。
        # 助手没有扮演状态 → roleplay_active=False，不抽取扮演字段。
        try:
            turn_mod.schedule_compaction_for(
                self.config, plan, store=self.store, provider=self.service.provider,
                on_summary=self.compaction_applied.emit,
            )
        except Exception:  # noqa: BLE001 - 压缩是旁路，坏了不许影响对话
            log.exception("助手摘要调度失败（已跳过）")

    def _handle_remember(self, text: str) -> bool:
        """「记住：…」是**本地指令**，不发给模型（与 AI 对话同一口径）。

        返回 True 表示这条输入已经被指令吃掉（不再走回合装配）。
        """
        from ..chat.memory import parse_remember_command

        command = parse_remember_command(text)
        if command is None:
            return False
        reply = notes_mod.remember(session_view.memory(self.config), str(command))
        self._add_bubble(ROLE_USER, text)
        self._add_bubble(ROLE_ASSISTANT, reply)
        self._append_turn_to_session(text, reply)
        self._set_state("已记下" if "记住" in reply else "没记下")
        self.set_input_text("")
        # 指令是本地操作、不发给模型：挂着的附件随之清空（与聊天窗同一口径）
        self.attachments.clear_attachments()
        return True

    def _append_turn_to_session(self, user_text: str, reply: str) -> None:
        """把一问一答写进助手会话（本地指令也要在历史里看得见）。"""
        messages = [ChatMessage(ROLE_USER, user_text), ChatMessage(ROLE_ASSISTANT, reply)]
        synced, _absorbed = self.store.append_messages(self.session, messages)
        if synced is None:
            self.session.messages.extend(messages)
            self.store.save(self.session)
        else:
            self.session = synced
        self.refresh_sessions()

    def pin_last_reply(self) -> bool:
        """「钉为记忆」：把最近一条**助手回复**钉进助手记忆。

        返回是否真的写成功（含"已经有了"也算成功——幂等）。
        """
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
        """
        if not self._busy:
            return
        self._cancel_current_turn_executions()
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
        bubble.thinking.finish()
        self._scroll_to_bottom()

    def _on_activity(self, request_id: str, kind: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        if bubble is None:
            return
        if kind == "reasoning":
            bubble.thinking.append_reasoning(text)
        else:
            bubble.add_step(text)
        self._scroll_to_bottom()

    def _on_finished(self, request_id: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        reasoning, activity = "", []
        if bubble is not None:
            bubble.finish(text)
            reasoning, activity = self._bubble_records(bubble)
        self._persist_assistant_message(text, reasoning, activity)
        self._active_request_id = None
        self._active_runtime = None
        self._set_busy(False)
        self._set_state("完成")
        self.refresh_sessions()
        self._scroll_to_bottom_soon()

    def _on_error(self, request_id: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        # 失败原因会**落盘**（正文 + 步骤行 activity），下一轮还会作为历史进模型上下文：
        # 先过既有的凭据闸（服务端错误正文常把请求内容原样回显，包括 key）。闸只替换
        # 命中凭据的那段文字，失败事实与"未完成"结构一个字都不改。
        reason = agent_progress.safe_error_text(text) or text
        bubble = self._active_bubble()
        reasoning, activity = "", []
        if bubble is not None:
            bubble.fail(reason)
            reasoning, activity = self._bubble_records(bubble)
        # 失败也是会话的一部分：落盘一条**明确标着未完成**的助手消息。只留在当前窗口
        # 的话，重开会话就只剩用户那句问题，用户会以为回复丢了（或做完了）。
        self._persist_assistant_message(
            self._terminal_content(bubble, TERMINAL_FAILED_MARK, reason), reasoning, activity)
        self._active_request_id = None
        self._active_runtime = None
        self._set_busy(False)
        # 状态行只留一句短状态：完整原因已经在消息格与落盘正文里，再在底部重复
        # 一大段会把输入区顶得发花。完整原文放 tooltip，键盘/读屏仍可拿到。
        self._set_state(
            "上一轮失败 · 可重试", kind=STATE_FAILED, tooltip=str(reason))
        self.refresh_sessions()
        # 原因原文可能很长：滚到底，别让它被裁在视口下面
        self._scroll_to_bottom_soon()

    def _on_stopped(self, request_id: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        reasoning, activity = "", []
        if bubble is not None:
            bubble.stopped()
            reasoning, activity = self._bubble_records(bubble)
        # 停下同理：落盘并标成"未完成"，不把半截正文当成一条完整回复。
        self._persist_assistant_message(
            self._terminal_content(bubble, TERMINAL_STOPPED_MARK), reasoning, activity)
        self._active_request_id = None
        self._active_runtime = None
        self._set_busy(False)
        self._set_state("已停下", kind="stopped", tooltip="已按用户要求停下，这一轮没有做完。")
        self.refresh_sessions()
        self._scroll_to_bottom_soon()

    @staticmethod
    def _bubble_records(bubble) -> tuple[str, list]:
        """本格可见的证据（思考记录 + 状态行）：成功与失败/停止落盘同源。"""
        reasoning, activity = bubble.thinking.record
        return reasoning, list(activity) + [line for line in bubble.steps_text().splitlines()]

    @staticmethod
    def _terminal_content(bubble, mark: str, reason: str = "") -> str:
        """终态正文：已经流出来的半截正文照留，后面接一句"这轮没做完"的标记。

        标记一屏与落盘同源，`terminal_state_of` 靠它把重开的历史画回失败/停止态。
        """
        partial = str(bubble.text() if bubble is not None else "").strip()
        note = f"{mark}原因：{reason}" if str(reason or "").strip() else mark
        return f"{partial}\n\n{note}" if partial else note

    def _on_compaction_applied(self, session_id: str, summary: dict, _updated_at: str) -> None:
        """后台压缩成功：把内存快照对齐到盘上那份（摘要 + 可能被并发的消息）。"""
        if session_id != self._current_session_id():
            return
        fresh = self.store.load(session_id, session_view.character_id())
        if fresh is None:
            return
        self.session = fresh

    def _persist_assistant_message(self, text: str, reasoning: str, activity: list) -> None:
        message = ChatMessage(
            ROLE_ASSISTANT, str(text or ""), reasoning=str(reasoning or ""),
            activity=[str(line) for line in (activity or ())],
        )
        synced, _absorbed = self.store.append_messages(self.session, [message])
        if synced is None:
            # 会话文件不在（新会话尚未落盘 / 被并发删除）：本地追加 + 整份保存
            self.session.messages.append(message)
            self.store.save(self.session)
        else:
            self.session = synced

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

    def _release(self) -> None:
        """关窗收口：先把草稿交出去，再停，最后交给 lifecycle 判"现在删还是等 worker 退"。

        幂等（`_release_scheduled` 在 lifecycle 里钉一次），所以 `done()`、
        `closeEvent()` 与自绘的关闭按钮都调它是安全的。

        **草稿不许静默丢**（复审 P1-3）：关窗会连抽屉控件一起销毁，所以先把"还没保存的
        控件值"交给进程级暂存（`AssistantSettingsDrawer.stash_pending`）——同一个进程里
        下一次打开助手时，抽屉把它填回控件并继续显示「有未保存的改动」。它不写盘、不带
        进配置，生命周期就是"本次运行"。
        """
        live_panels.unregister(self)
        self._stash_settings_draft()
        self._supersede_in_flight_turn()
        try:
            self.service.stop()
        except Exception:  # noqa: BLE001 - 停止失败不许拦住关窗
            log.exception("助手关窗停止失败")
        release_window_when_idle(self, self.service)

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
        self._release()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        # 隐藏窗口也会收到 closeEvent；`closeEvent → reject → done()` 只在可见时发生，
        # 所以这里自己收口一次，保证"没 show 过就关"也不会漏掉销毁。
        self._release()
        super().closeEvent(event)
