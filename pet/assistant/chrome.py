# -*- coding: utf-8 -*-
"""助手面板的自绘零件（蓝白工作台，第三版）。

这里只放 **QSS 说不清** 的东西：软件图标、意图卡箭头、状态点、侧栏条目委托、
右下角的 resize 提示。两条纪律：

1. **品牌直接复用桌宠软件图标**：左上角、消息里的助手头像、空态大图，三处都是
   `pet.application_icon.load_application_icon()` 的同一份图标（圆裁切）——不从当前帧
   或动画里现取、不在构造时解码 webm；图标加载失败才退回一枚简洁占位圆。
2. **图标走共享矢量 provider**：`pet/context_menus/icons.py` 的语义单色线稿是既有图标
   语言（`add/send/stop/settings/todo/minimize/exit/search/file/todo`），本模块只把它们
   按面板的蓝灰重新覆色（`tinted_icon`），不新画一套图标。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QLineEdit, QStyle, QStyledItemDelegate, QWidget

from ..context_menus.icons import vector_widget_icon
from . import theme

log = logging.getLogger(__name__)

#: 侧栏会话条目的行高。
RAIL_ROW_HEIGHT = 34

#: 会话条目右侧相对时间的数据角色（`QListWidgetItem.setData`）。
TIME_ROLE = Qt.ItemDataRole.UserRole + 1

#: 这一行是不是**正在跑**的那条会话（布尔）：在跑的行画活动标记、没有删除键。
BUSY_ROLE = Qt.ItemDataRole.UserRole + 2

#: 分组标题行（「今天 / 更早」）：值是组名的字符串；会话行的这个角色是空。
#: 组头是**列表里的一行**，不是会话——它不接点击、不挂行内按钮。
GROUP_ROLE = Qt.ItemDataRole.UserRole + 3

#: 组头行高（比会话行 34 矮一档，读起来是标题而不是会话）。
GROUP_HEADER_HEIGHT = 28

#: 行内操作按钮的种类（`rail_row_actions` 的返回值）。
ACTION_MENU = "menu"
ACTION_DELETE = "delete"
ACTION_RUNNING = "running"

#: 行内操作按钮的边长、间距、离行右缘的留白（悬停/选中时才出现）。
RAIL_ACTION_SIZE = 20
RAIL_ACTION_GAP = 2
RAIL_ACTION_INSET = 4
#: 标题左侧内缩与右侧让位后的间隙（与旧版单行标题的留白同值）。
RAIL_TITLE_INSET = 12.0
RAIL_TITLE_GAP = 6.0

#: 侧栏视图上「鼠标停在第几行」的属性名：委托画按钮与面板判命中用**同一处**真值，
#: 否则会出现"画了按钮却点不动"或反过来的错位。
HOVER_ROW_PROPERTY = "railHoverRow"


def rail_row_actions(row_rect, *, busy: bool = False) -> list[tuple[str, QRectF]]:
    """行内操作按钮的命中框（自右向左：`菜单` + `删除`）。

    `busy` 的行没有删除键——正在跑的会话不给删，按钮干脆不画，免得点下去才发现被拒；
    那个位置换成活动标记（`ACTION_RUNNING`，同样不接点击）。几何只由行矩形决定，
    因此"画在哪"与"点在哪"用的是同一份返回值。
    """
    rect = QRectF(row_rect)
    size = float(RAIL_ACTION_SIZE)
    top = rect.center().y() - size / 2.0
    right = rect.right() - RAIL_ACTION_INSET - size
    actions = [(ACTION_MENU, QRectF(right, top, size, size))]
    right -= size + RAIL_ACTION_GAP
    actions.append((ACTION_RUNNING if busy else ACTION_DELETE, QRectF(right, top, size, size)))
    return actions


def rail_hover_row(view) -> int:
    """视图上「鼠标停在第几行」（没有 → -1）；委托与命中判定共用这一个读法。"""
    if view is None:
        return -1
    value = view.property(HOVER_ROW_PROPERTY)
    if value is None:
        return -1
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


class RailRenameEdit(QLineEdit):
    """侧栏行内的改名编辑器：回车确认、Esc 取消（Esc 单独发信号，不靠焦点变化猜）。

    改名是个短命的覆盖控件：它只贴在某一行的位置上，回车/Esc 任一发生就收掉。
    焦点自然离开（点到别处）按"确认"处理——用户已经把字打完了，丢掉比留下更糟。
    """

    escapePressed = Signal()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self.escapePressed.emit()
            return
        super().keyPressEvent(event)

#: 软件图标缓存：键是目标边长。三处头像共用同一份 QPixmap，不重复解码。
_ICON_CACHE: dict[int, QPixmap] = {}


def _rgba(value: str, alpha: int) -> QColor:
    color = QColor(value)
    color.setAlpha(max(0, min(255, int(alpha))))
    return color


def format_relative_time(value, *, now: datetime | None = None) -> str:
    """把 ISO 时间串/时间对象说成「刚刚 / 12 分钟前 / 昨天 / 10-22」。"""
    stamp: datetime | None
    if isinstance(value, datetime):
        stamp = value
    else:
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            stamp = datetime.fromisoformat(text)
        except ValueError:
            return ""
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    reference = now or datetime.now().astimezone()
    if reference.tzinfo is None:
        reference = reference.astimezone()
    try:
        local = stamp.astimezone(reference.tzinfo)
    except (ValueError, OSError):
        local = stamp
    seconds = (reference - local).total_seconds()
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400 and local.date() == reference.date():
        return f"{int(seconds // 3600)} 小时前"
    if (reference.date() - local.date()).days == 1:
        return "昨天"
    return local.strftime("%m-%d")


def app_icon_pixmap(size: int) -> QPixmap:
    """**软件图标**（`assets/icon.ico`，托盘/任务栏同一个文件）。

    直接复用 `load_application_icon()`，不再从当前桌宠帧或动画里现取：图标是产品的
    固定身份，和窗口/托盘一致；也不在面板构造时解码 webm。加载失败返回空 QPixmap，
    由 `PetAvatar` 画占位圆。
    """
    side = max(1, int(size))
    cached = _ICON_CACHE.get(side)
    if cached is not None:
        return cached
    pixmap = QPixmap()
    try:
        from ..application_icon import load_application_icon

        icon = load_application_icon()
        if not icon.isNull():
            candidate = icon.pixmap(max(side * 2, 64))
            if candidate is not None and not candidate.isNull():
                pixmap = candidate
    except Exception:  # noqa: BLE001 - 取不到就退回占位圆，不许变成故障点
        log.debug("助手取软件图标失败（用占位圆）", exc_info=True)
    _ICON_CACHE[side] = pixmap
    return pixmap


def pet_thumbnail(
    size: int,
    *,
    pet_window=None,
    config=None,
    character_id: str = "",
    allow_idle_fallback: bool | None = None,
) -> QPixmap:
    """兼容旧调用点：现在一律返回**软件图标**。

    保留这些关键字是为了不破坏既有构造点的签名；`pet_window`/`config`/`character_id`
    不再参与取图（用户明确要求直接复用桌宠软件图标）。
    """
    return app_icon_pixmap(size)


def tinted_icon(
    host: QWidget,
    name: str,
    color: str,
    size: int = 16,
    *,
    disabled_color: str | None = None,
) -> QIcon:
    """取共享矢量线稿，按面板的墨色覆色成 QIcon（形状与抗锯齿边缘原样保留）。"""
    base = vector_widget_icon(host, name, size)
    icon = QIcon()
    for scale in (1.0, 1.25, 1.5, 2.0):
        pixel = max(1, round(size * scale))
        pixmap = base.pixmap(QSize(pixel, pixel))
        icon.addPixmap(_recolor(pixmap, color))
    if disabled_color:
        disabled = base.pixmap(QSize(max(1, round(size * 2)), max(1, round(size * 2))))
        icon.addPixmap(_recolor(disabled, disabled_color), QIcon.Mode.Disabled)
    return icon


def _recolor(source: QPixmap, color: str) -> QPixmap:
    image = source.toImage().convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(image)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(image.rect(), QColor(color))
    painter.end()
    return QPixmap.fromImage(image)


class PetAvatar(QWidget):
    """桌宠软件图标头像（圆裁切，可选淡蓝光环）。

    三处复用同一个类：侧栏品牌（36）、消息里（28）、空态大图（88）。取的是
    `load_application_icon()`——与托盘/任务栏/安装包同一个文件；**取不到时画一枚简洁
    占位圆**（浅主蓝底 + 一圈淡主色描边），不是字、不是图、不是故障点。
    """

    def __init__(
        self,
        size: int = 36,
        parent: QWidget | None = None,
        *,
        pet_window=None,
        config=None,
        character_id: str = "",
        halo: bool = False,
        source: QPixmap | None = None,
        allow_idle_fallback: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-pet-avatar")
        self._size = int(size)
        self.setFixedSize(self._size, self._size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._halo = bool(halo)
        self._circle = QPainterPath()
        self._circle.addEllipse(QRectF(0.0, 0.0, float(self._size), float(self._size)))
        if source is None:
            pixmap = pet_thumbnail(
                self._size, pet_window=pet_window, config=config,
                character_id=character_id, allow_idle_fallback=allow_idle_fallback)
        else:
            pixmap = source
        self._pixmap = self._scaled(pixmap)

    def _scaled(self, source: QPixmap) -> QPixmap:
        if source is None or source.isNull():
            return QPixmap()
        side = self._size * 2
        scaled = source.scaled(
            side, side,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation)
        canvas = QPixmap(side, side)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        circle = QPainterPath()
        circle.addEllipse(QRectF(0.0, 0.0, float(side), float(side)))
        painter.setClipPath(circle)
        painter.drawPixmap(
            int((side - scaled.width()) / 2), int((side - scaled.height()) / 2), scaled)
        painter.end()
        canvas.setDevicePixelRatio(2.0)
        return canvas

    # ---- 自审/测试读的口子 ----------------------------------------------
    def has_pixmap(self) -> bool:
        return not self._pixmap.isNull()

    def pixmap(self) -> QPixmap:
        return QPixmap(self._pixmap)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(self._size, self._size)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.0, 0.0, float(self._size), float(self._size))
        if self._halo:
            ring = QColor(theme.PRIMARY)
            ring.setAlpha(40)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(ring)
            painter.drawEllipse(rect.adjusted(-5.0, -5.0, 5.0, 5.0))
        if self._pixmap.isNull():
            painter.setPen(QPen(_rgba(theme.PRIMARY, 70), 1.0))
            painter.setBrush(QColor(theme.PRIMARY_SOFT))
            painter.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        else:
            painter.setClipPath(self._circle)
            painter.drawPixmap(0, 0, self._pixmap)
            painter.setClipping(False)
            painter.setPen(QPen(QColor(theme.CARD_BORDER), 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        painter.end()


class Chevron(QWidget):
    """细线右箭头（意图卡右上角的"进这一条"暗示，不是 emoji）。"""

    def __init__(
        self,
        size: int = 16,
        parent: QWidget | None = None,
        *,
        color: str = theme.INK_MUTED,
        weight: float = 1.4,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-chevron")
        self.setFixedSize(int(size), int(size))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._color = QColor(color)
        self._weight = float(weight)

    def set_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(self._color, self._weight)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        width, height = float(self.width()), float(self.height())
        mid = height / 2.0
        left = width * 0.22
        right = width * 0.76
        painter.drawLine(QPointF(left, mid), QPointF(right, mid))
        painter.drawLine(QPointF(right - width * 0.26, mid - height * 0.24),
                         QPointF(right, mid))
        painter.drawLine(QPointF(right - width * 0.26, mid + height * 0.24),
                         QPointF(right, mid))
        painter.end()


class StatusDot(QWidget):
    """状态小圆点（7px）：就绪 / 处理中 / 失败 / 停下。

    颜色只借"两种蓝 + 一种红"：进行中 = 主蓝、失败 = 红、就绪/停下 = 灰；停下的区别
    由文字（`已停下`）说清，不单靠颜色。
    """

    SIZE = 7

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-status-dot")
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setProperty("kind", "idle")
        self._kind = "idle"
        self._color = QColor(theme.INK_MUTED)

    def kind(self) -> str:
        return self._kind

    def set_kind(self, kind: str, *, accent: str = theme.PRIMARY) -> None:
        value = str(kind or "idle")
        self._kind = value
        self._color = {
            "idle": QColor(theme.INK_MUTED),
            "busy": QColor(accent),
            "failed": QColor(theme.FAIL),
            "stopped": QColor(theme.INK_MUTED),
        }.get(value, QColor(theme.INK_MUTED))
        self.setProperty("kind", value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color)
        painter.drawEllipse(QRectF(0.0, 0.0, float(self.SIZE), float(self.SIZE)))
        painter.end()


class RailItemDelegate(QStyledItemDelegate):
    """侧栏会话条目：选中/悬停 = 浅主蓝底，右侧一枚相对时间或两个行内操作按钮。

    浅色侧栏里 QSS 的 `::item` 仍画不出"圆角 + 右侧小字时间 + 行内按钮"，所以这一格
    交给委托自绘；列表本身还是普通 `QListWidget`（选中语义、键盘导航、`currentRowChanged`
    照旧）。

    三条纪律：

    1. **按钮只在悬停或选中时出现**，出现时占用相对时间的位置（时间不挤标题：行宽
       200px 里再塞两个按钮和一串时间，标题就只剩三四个字）；
    2. 画与点共用 `rail_row_actions()`：按钮矩形只有一份来源，不会错位；
    3. 在跑的那一行用活动标记代替删除键（`BUSY_ROLE`），转角由面板的定时器推进
       （`set_spin_angle`），本类不自带计时器。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._text = QColor(theme.INK_MUTED)
        self._text_on = QColor(theme.PRIMARY_DEEP)
        self._time = QColor(theme.INK_MUTED)
        self._group = QColor(theme.INK_MUTED)
        self._selected_bg = QColor(theme.PRIMARY_SOFT)
        self._hover_bg = _rgba(theme.PRIMARY, 18)
        self._spin = 0
        self._action_icons: dict[tuple[str, str], QIcon] = {}

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 - Qt API
        if index.data(GROUP_ROLE):
            # 组头（今天 / 更早）比会话行矮一档，读起来是"分组标题"而不是一条会话
            return QSize(option.rect.width(), GROUP_HEADER_HEIGHT)
        return QSize(option.rect.width(), RAIL_ROW_HEIGHT)

    # ---- 圆角：Python 侧的同一把尺（QSS 守卫看不到这里，所以收进 theme）-----
    def highlight_radius(self) -> float:
        """选中/悬停底的圆角（§1.4 的四档之一，不再是 9.0 这个散值）。"""
        return float(theme.RADIUS_RAIL_ROW)

    def action_radius(self) -> float:
        """行内小按钮的圆角（与行高亮同一档）。"""
        return float(theme.RADIUS_RAIL_ACTION)

    def set_spin_angle(self, degrees: int) -> None:
        """活动标记的转角（面板推进它；同时在跑的只有一行，重画代价可忽略）。"""
        self._spin = int(degrees) % 360

    # ---- 几何：画与点共用 -------------------------------------------------
    def title_font(self, base: QFont) -> QFont:
        """行标题的字体（§3 侧轨：标题 **13/500**，与 12px 的时间分出主次）。"""
        font = QFont(base)
        font.setPixelSize(theme.BODY_PX)
        font.setWeight(QFont.Weight.Medium)
        return font

    def time_font(self, base: QFont) -> QFont:
        """相对时间的字体（辅助 12，与标题同一族、轻一档）。"""
        font = QFont(base)
        font.setPixelSize(theme.AUX_PX)
        return font

    def group_font(self, base: QFont) -> QFont:
        """组头（今天 / 更早）的字体：辅助 12 / 600 的小字标题。"""
        font = QFont(base)
        font.setPixelSize(theme.AUX_PX)
        font.setWeight(QFont.Weight.DemiBold)
        return font

    def title_rect(self, row_rect, *, actions_visible: bool, time_width: float = 0.0) -> QRectF:
        """标题的可画区域：左侧固定内缩，右侧让给相对时间或行内按钮。"""
        rect = QRectF(row_rect)
        if actions_visible:
            reserve = (
                RAIL_ACTION_INSET + RAIL_ACTION_SIZE * 2 + RAIL_ACTION_GAP + RAIL_TITLE_GAP
            )
        else:
            reserve = 10.0 + time_width + RAIL_TITLE_GAP
        width = max(0.0, rect.width() - RAIL_TITLE_INSET - reserve)
        return QRectF(rect.left() + RAIL_TITLE_INSET, rect.top(), width, rect.height())

    def elided_title(
        self,
        text,
        row_rect,
        base_font: QFont,
        *,
        actions_visible: bool,
        time_width: float = 0.0,
    ) -> str:
        """标题按可画区域省略（超宽 → 省略号，绝不横向溢出侧轨）。"""
        area = self.title_rect(
            row_rect, actions_visible=actions_visible, time_width=time_width)
        metrics = QFontMetrics(self.title_font(base_font))
        return metrics.elidedText(
            str(text or ""), Qt.TextElideMode.ElideRight, max(0, int(area.width())))

    # ---- 画 ---------------------------------------------------------------
    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802 - Qt API
        # 组头（今天 / 更早）：一行小字标题，不选中、不悬停、不挂按钮
        group = str(index.data(GROUP_ROLE) or "")
        if group:
            self._paint_group(painter, QRectF(option.rect), group, option.font)
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(option.rect).adjusted(0.0, 2.0, 0.0, -2.0)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = index.row() == rail_hover_row(self.parent())
        if selected or hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._selected_bg if selected else self._hover_bg)
            radius = self.highlight_radius()
            painter.drawRoundedRect(rect, radius, radius)

        busy = bool(index.data(BUSY_ROLE))
        actions_visible = selected or hovered
        ink = theme.PRIMARY_DEEP if selected else theme.INK_MUTED
        time_width = 0.0
        if actions_visible:
            self._paint_actions(painter, rect, busy=busy, color=ink)
        elif busy:
            # 在跑的行：相对时间让给**脉冲点**（同一时刻只有一行在跑，重画代价可忽略）。
            # 它在时间那一格里，所以标题的让位量与有时间时相同。
            time_font = self.time_font(option.font)
            time_width = float(QFontMetrics(time_font).horizontalAdvance("00 分钟前"))
            box = QRectF(rect.right() - RAIL_ACTION_SIZE - 4.0, rect.top(),
                         float(RAIL_ACTION_SIZE), rect.height())
            self._paint_pulse(painter, box, QColor(theme.PRIMARY_DEEP))
        else:
            stamp = str(index.data(TIME_ROLE) or "")
            if stamp:
                time_font = self.time_font(option.font)
                metrics = QFontMetrics(time_font)
                time_width = float(metrics.horizontalAdvance(stamp)) + 2.0
                painter.setPen(self._time)
                painter.setFont(time_font)
                painter.drawText(
                    QRectF(rect.right() - time_width - 10.0, rect.top(),
                           time_width, rect.height()),
                    int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), stamp)

        painter.setPen(self._text_on if selected else self._text)
        font = self.title_font(option.font)
        painter.setFont(font)
        area = self.title_rect(rect, actions_visible=actions_visible, time_width=time_width)
        text = self.elided_title(
            index.data(Qt.ItemDataRole.DisplayRole), rect, option.font,
            actions_visible=actions_visible, time_width=time_width)
        painter.drawText(
            area, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), text)
        painter.restore()

    def _paint_actions(self, painter: QPainter, rect: QRectF, *, busy: bool, color: str) -> None:
        for kind, box in rail_row_actions(rect, busy=busy):
            if kind == ACTION_RUNNING:
                # 活动标记是**状态**不是按钮：不画底、不描边，免得看起来能点
                self._paint_running(painter, box, QColor(color))
                continue
            # 可点的两个是按钮：圆角 + 1px 描边 + SURFACE 底（与面板其它字段同一套语言）
            painter.setPen(QPen(QColor(theme.BORDER), 1.0))
            painter.setBrush(QColor(theme.SURFACE))
            radius = self.action_radius()
            painter.drawRoundedRect(box.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
            self._paint_icon(painter, box, "remove" if kind == ACTION_DELETE else "more", color)

    def _paint_icon(self, painter: QPainter, box: QRectF, name: str, color: str) -> None:
        icon = self._action_icon(name, color)
        if icon.isNull():
            return
        side = int(RAIL_ACTION_SIZE - 8)
        pixmap = icon.pixmap(QSize(side, side))
        if pixmap is None or pixmap.isNull():
            return
        painter.drawPixmap(
            QRectF(box.center().x() - side / 2.0, box.center().y() - side / 2.0,
                   float(side), float(side)).toRect(),
            pixmap)

    def _paint_group(self, painter: QPainter, rect: QRectF, name: str,
                     base_font: QFont) -> None:
        """组头：一行 12/600 的 `INK_MUTED` 小字（与会话标题 13/500 分得开）。"""
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(self._group))
        painter.setFont(self.group_font(base_font))
        painter.drawText(
            QRectF(rect.left() + RAIL_TITLE_INSET, rect.top(),
                   max(0.0, rect.width() - RAIL_TITLE_INSET * 2), rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom), str(name))
        painter.restore()

    def _paint_pulse(self, painter: QPainter, box: QRectF, color: QColor) -> None:
        """在跑的那一行：时间那一格换成一枚随呼吸放大/缩小的实心点。

        用点不用旋转弧：旋转弧是"菜单键那个位置"的活动标记（悬停/选中时才出现），
        这里要的是一个**始终可见**的状态，所以它安静地占据时间的位置。
        """
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        phase = abs(1.0 - (self._spin % 360) / 180.0)      # 0..1 的三角波
        radius = 3.0 + 1.6 * phase
        dot = QColor(color)
        dot.setAlpha(int(150 + 105 * phase))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(dot)
        painter.drawEllipse(box.center(), radius, radius)
        painter.restore()

    def _paint_running(self, painter: QPainter, box: QRectF, color: QColor) -> None:
        """活动标记：一段开口的圆弧（面板的定时器推着它转）。"""
        painter.save()
        pen = QPen(color, 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        inner = box.adjusted(4.5, 4.5, -4.5, -4.5)
        painter.drawArc(inner, int((90 - self._spin) * 16), int(260 * 16))
        painter.restore()

    def _action_icon(self, name: str, color: str) -> QIcon:
        key = (name, color)
        cached = self._action_icons.get(key)
        if cached is not None:
            return cached
        host = self.parent()
        if host is None:
            return QIcon()
        icon = tinted_icon(host, name, color, 14)
        self._action_icons[key] = icon
        return icon


class ResizeGrip(QWidget):
    """右下角的**自绘** resize 提示：三道浅蓝斜线，按住可以把窗口拖大拖小。

    换掉原生 `QSizeGrip` 的 `.:`（无边框窗里那个原生角既显眼又不属于这套线条语言）。
    行为与原生的等价（按住拖动改变窗口大小，遵守最小尺寸）。
    """

    SIZE = 16

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-resize-grip")
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self.setToolTip("拖动调整窗口大小")
        self._origin = None
        self._size = None

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(_rgba(theme.INK_MUTED, 150), 1.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        span = float(self.SIZE)
        for index in (1, 2, 3):
            offset = span * index / 3.4
            painter.drawLine(QPointF(span - offset, span - 1.0),
                             QPointF(span - 1.0, span - offset))
        painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            self._origin = event.globalPosition().toPoint()
            self._size = self.window().size()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._origin is None or self._size is None:
            super().mouseMoveEvent(event)
            return
        delta = event.globalPosition().toPoint() - self._origin
        window = self.window()
        minimum = window.minimumSize()
        window.resize(
            max(minimum.width(), self._size.width() + delta.x()),
            max(minimum.height(), self._size.height() + delta.y()))
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._origin = None
        self._size = None
        super().mouseReleaseEvent(event)
