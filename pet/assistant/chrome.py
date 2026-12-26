# -*- coding: utf-8 -*-
"""助手面板的自绘零件（蓝白工作台，第三版）。

这里只放 **QSS 说不清** 的东西：软件图标、建议行箭头、状态点、侧栏条目委托、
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
import re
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
RAIL_ROW_HEIGHT = theme.SESSION_ROW_HEIGHT

#: 会话条目右侧相对时间的数据角色（`QListWidgetItem.setData`）。
TIME_ROLE = Qt.ItemDataRole.UserRole + 1

#: 这一行是不是**正在跑**的那条会话（布尔）：在跑的行画活动标记、没有删除键。
BUSY_ROLE = Qt.ItemDataRole.UserRole + 2

#: 分组标题行（「今天 / 更早」）：值是组名的字符串；会话行的这个角色是空。
#: 组头是**列表里的一行**，不是会话——它不接点击、不挂行内按钮。
GROUP_ROLE = Qt.ItemDataRole.UserRole + 3
#: 组头那一行背后**真的**工作区路径。为什么要单独一格：组名为了同名消歧会被改写成
#: 「父目录/名」，空工作区还会并成「其他对话」——拿组名反查路径必然错，所以路径只从
#: 成员身上取、存在成员数据里（2026-11-25：点组头切工作区）。
GROUP_PATH_ROLE = Qt.ItemDataRole.UserRole + 4

#: 组头行高（比会话行 34 矮一档，读起来是标题而不是会话）。
GROUP_HEADER_HEIGHT = 28

#: 行内操作按钮的种类（`rail_row_actions` 的返回值）。
ACTION_MENU = "menu"
ACTION_DELETE = "delete"
ACTION_RUNNING = "running"

#: 行内操作按钮的边长、间距、离行右缘的留白（命中框不小于 24px）。
RAIL_ACTION_SIZE = 24
RAIL_ACTION_GAP = 2
RAIL_ACTION_INSET = theme.SPACE_4
RAIL_TITLE_INSET = theme.SPACE_8
RAIL_TITLE_GAP = theme.SPACE_4

#: 侧栏视图上「鼠标停在第几行」的属性名：委托画按钮与面板判命中用**同一处**真值，
#: 否则会出现"画了按钮却点不动"或反过来的错位。
HOVER_ROW_PROPERTY = "railHoverRow"

#: 没连上模型时的那两句（标题 + 输入区占位）。成对放在一起，两句话不许漂。
#: 第二轮复审 P2：没连模型时标题仍在问「要我做点什么？」，而输入框既能打字也能发送——
#: 三处说法互相矛盾，用户按下去只会得到一句失败。真能做的只有"去填一次模型"，
#: 所以标题如实说状态（`MODEL_MISSING_TITLE`）、输入区禁用并说明这一步缺什么。
#: 2026-11-25：**缺密钥**与缺模型名是同一档（都发不出去），三句话一个字都不用分叉
#: ——它们指向的是同一页上的两格（模型名与密钥），"去填一次"对两格都成立。
#: 常态的两句（占位与 "Enter 发送"）不在这里复制一份：`apply_model_gate` 第一次见面时
#: 从控件本身记下来，连上模型后原样还回去。
MODEL_MISSING_TITLE = "还没连上模型"
MODEL_MISSING_PLACEHOLDER = "先连上一个模型，才能交给肥鱼做事"
MODEL_MISSING_TIP = "还没连上模型：点「先连上一个模型」去填一次，回来就能用了。"


def fit_header_title(panel) -> None:
    """细头标题：有名字就**按可用宽度省略一行**，没名字就把文字写空。

    空会话没有名字可写（旧写法摆过「未开始」，复审说它读起来像项目管理状态）。
    2026-11-01 结构回接之后品牌搬进侧栏顶，细头里只剩这一格标题加右边的工作区/事实/
    态标，所以空态不需要再收"品牌竖线"之类的装饰——**只有文字变空，控件本身不动**。

    **标题位必须留着并且可见**（2026-10-31 第三轮复审必修 #1）：`panel.py` 用
    `row.addWidget(self.title_label, 1)` 让标题吃掉细头的多余宽度。隐藏标题位等于把那份
    stretch 交还给布局，它会被平摊到右边那几格之间，于是同一条细头在空会话与有标题时
    是两套间距（940 档实测 400/539/677 → 609/680/738，最远差 209px）——"开个新对话"
    这一下，右边就跳了。守卫
    `tests/test_assistant_panel.py::test_the_header_widgets_do_not_move_when_the_title_appears`。

    传进来的标题是**完整原文**（`panel.header_title()` 不再做 28 字硬截）：首选宽度不参与
    排版，宽度不够就 `ElideRight`，完整标题进 tooltip——省略是这里唯一的一处实现。
    """
    label = getattr(panel, "title_label", None)
    if label is None:
        return
    full = str(getattr(panel, "_header_title_text", "") or "")
    if label.isHidden():
        label.setVisible(True)
    if not full:
        if label.text() != "":
            label.setText("")
        label.setToolTip("")
        return
    width = max(0, label.width() - 2)
    metrics = QFontMetrics(label.font())
    shown = full if metrics.horizontalAdvance(full) <= width else metrics.elidedText(
        full, Qt.TextElideMode.ElideRight, width)
    if shown != label.text():
        label.setText(shown)
    label.setToolTip("" if shown == full else full)
    if label.accessibleName() != full:
        label.setAccessibleName(full)


def apply_model_gate(panel) -> bool:
    """发不出去时整格**如实**：发不出去就说发不出去，标题也不许再邀请。

    只动启用/显隐与两句文案，**不碰**内容：禁用前打的字留在框里，配好模型回来还在
    （用户没做错事，不该清掉他打的字）。判据只有一条、且是 `cards.chat_ready`
    ——**第二级**判据（能选模型 ∧ 这条凭据没被拒过）。第一级 `model_configured` 只回
    答"能不能选模型"，而缺密钥时第一句必定失败；这里守的是"发得出去"。两级共用同一段
    字段检查（`cards._provider_configured`），所以不存在"设置页说能选、输入区说没配"。

    为什么收在一个函数里：面板那一侧只有"发送键还能不能按"这一个问题，
    三处文案（空态标题 / 占位 / 悬停）一起变才不至于出现"标题说没连模型、输入框还在邀请"。
    返回 `configured`，调用方直接把它与"有没有内容"一起算。
    """
    from . import cards  # 局部导入：`cards` 顶层 import 本模块，反向依赖会成环

    config = getattr(panel, "config", None)
    configured = cards.chat_ready(config)
    state = getattr(panel, "empty_state", None)
    title = getattr(state, "title", None)
    if title is not None:
        wanted = cards.EMPTY_TITLE if configured else MODEL_MISSING_TITLE
        if title.text() != wanted:
            title.setText(wanted)
    editor = getattr(panel, "input", None)
    if editor is None:
        return configured
    # 只在**状态切换那一次**换文案，正常态一个字都不动：常态的占位与 tooltip 归面板自己管
    # （忙时那句"补充一句…"就是它换的），这一层要是每次按键都按记下来的旧值覆盖回去，
    # 键盘上的每一次输入都会把忙时提示擦掉。
    if not configured:
        if not editor.property("modelMissing"):
            editor.setProperty("modelMissing", True)
            editor.setProperty("composerPlaceholder", editor.placeholderText())
            editor.setProperty("composerTip", editor.toolTip())
        editor.setPlaceholderText(MODEL_MISSING_PLACEHOLDER)
        editor.setToolTip(MODEL_MISSING_TIP)
        editor.setAccessibleDescription(MODEL_MISSING_TIP)
    elif editor.property("modelMissing"):
        editor.setProperty("modelMissing", False)
        editor.setPlaceholderText(editor.property("composerPlaceholder") or "")
        editor.setToolTip(editor.property("composerTip") or "")
        editor.setAccessibleDescription(editor.property("composerTip") or "")
    for widget in (editor, getattr(panel, "attach_button", None)):
        if widget is not None and widget.isEnabled() != configured:
            widget.setEnabled(configured)
    return configured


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


def rail_actions_shown(*, selected: bool = False, hovered: bool = False,
                       focused: bool = False) -> bool:
    """行内「删除」槽**该不该露出 / 该不该可点**（绘制、命中与文字预算共用）。

    常态只露出一枚「更多」；选中、悬停或键盘焦点落在这行时才露出删除键。运行中的
    行在同一个槽位换成活动标记（`ACTION_RUNNING`），状态常显。面板的
    `_press_rail_action` 与委托的 `paint`、标题宽度都从这里取判据，不各判一份。
    """
    return bool(selected or hovered or focused)


def rail_action_slots(*, busy: bool = False, selected: bool = False,
                      hovered: bool = False, focused: bool = False) -> tuple[str, ...]:
    """更多常显，第二槽只在显示删除键或运行标记时占宽。"""
    if busy:
        return (ACTION_MENU, ACTION_RUNNING)
    return (ACTION_MENU, ACTION_DELETE) if rail_actions_shown(
        selected=selected, hovered=hovered, focused=focused) else (ACTION_MENU,)


def rail_visible_actions(row_rect, *, busy: bool = False, selected: bool = False,
                         hovered: bool = False, focused: bool = False) -> list[tuple[str, QRectF]]:
    """`rail_row_actions` 中此刻真的画在屏上、真的可命中的那一组。"""
    slots = rail_action_slots(busy=busy, selected=selected, hovered=hovered,
                              focused=focused)
    return [(kind, box) for kind, box in rail_row_actions(row_rect, busy=busy)
            if kind in slots]


def rail_action_reserve(action_count: int) -> float:
    """标题右侧要为 `action_count` 枚动作槽留出的宽度（绘制与标题预算同一把尺）。"""
    count = max(1, int(action_count))
    return (RAIL_ACTION_INSET + RAIL_ACTION_SIZE * count
            + RAIL_ACTION_GAP * max(0, count - 1) + RAIL_TITLE_GAP)


def rail_row_tip(item) -> str:
    """会话行的悬停提示：**完整标题 + 相对时间**（W66-B2 之后那一格不再画时间）。

    时间仍是用户关心的事实（"这条是刚才那条吗"），所以它搬进悬停提示，连同**未省略**
    的完整标题——行宽 200px 时标题本来就会被省略号收口。读的是同一个 `TIME_ROLE`，
    没有第二份"这条会话什么时候更新过"的真值。
    """
    if item is None:
        return ""
    title = str(item.data(Qt.ItemDataRole.DisplayRole) or "")
    stamp = str(item.data(TIME_ROLE) or "")
    return f"{title} · {stamp}" if stamp else title


def _common_prefix(first: str, second: str) -> int:
    limit = min(len(first), len(second))
    index = 0
    while index < limit and first[index] == second[index]:
        index += 1
    return index


def rail_distinguishing_title(text, peers, width: int, metrics) -> str:
    """同前缀行优先露出能区分彼此的末段（窄侧栏下仍能分辨）。

    单行默认仍按右侧省略；当右省略会与同列表里的另一条撞成同一串时，改用左侧
    省略（保留不同结尾）；仍撞时退到最长公共前缀之后的差异段。宽到放得下的
    完整标题原样返回，原文仍由 Qt 的 DisplayRole/提示/可访问名称保留。
    """
    value = str(text or "")
    others = [str(peer or "") for peer in (peers or ())
              if str(peer or "") and str(peer or "") != value]
    width = max(0, int(width))
    if not value or width <= 0:
        return ""
    if metrics.horizontalAdvance(value) <= width:
        return value
    right = metrics.elidedText(value, Qt.TextElideMode.ElideRight, width)
    if not others:
        return right
    shared = max((_common_prefix(value, peer) for peer in others), default=0)
    left = metrics.elidedText(value, Qt.TextElideMode.ElideLeft, width)
    if shared >= 6 and left not in {metrics.elidedText(peer, Qt.TextElideMode.ElideLeft, width)
                                    for peer in others}:
        # 同前缀成组出现时优先露出能区分的末段（即使右省略恰好还没撞串）。
        return left
    if right not in {metrics.elidedText(peer, Qt.TextElideMode.ElideRight, width)
                     for peer in others}:
        return right
    if left not in {metrics.elidedText(peer, Qt.TextElideMode.ElideLeft, width)
                    for peer in others}:
        return left
    if 0 < shared < len(value):
        tail = value[shared:].lstrip() or value[shared:]
        candidate = "…" + tail
        if metrics.horizontalAdvance(candidate) <= width:
            return candidate
        return metrics.elidedText(candidate, Qt.TextElideMode.ElideRight, width)
    return right


def rail_item_accessible_text(item) -> str:
    """会话行完整的可访问读法：完整标题 + 相对时间（与提示同一份事实）。"""
    if item is None:
        return ""
    title = str(item.data(Qt.ItemDataRole.DisplayRole) or "")
    stamp = str(item.data(TIME_ROLE) or "")
    return f"{title}，{stamp}" if stamp else title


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

_RGB_FUNC = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})"
    r"(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)$")
READABLE_FALLBACKS = ("INK", "INK_2", "INK_3")
MUTED_FALLBACKS = ("INK_3", "INK_2", "INK")
DANGER_FALLBACKS = ("FAIL_TEXT", "DANGER", "INK")


def _parse_color(value) -> QColor:
    if isinstance(value, QColor):
        return QColor(value)
    text = str(value or "").strip()
    if not text:
        return QColor()
    color = QColor(text)
    if color.isValid():
        return color
    match = _RGB_FUNC.fullmatch(text)
    if match is None:
        return QColor()
    channels = [max(0, min(255, int(match.group(index)))) for index in (1, 2, 3)]
    raw_alpha = match.group(4)
    alpha = 255 if raw_alpha is None else max(0, min(255, round(float(raw_alpha) * 255)))
    return QColor(*channels, alpha)


def _with_alpha(color: QColor, alpha: int) -> QColor:
    result = QColor(color)
    result.setAlpha(max(0, min(255, int(alpha))))
    return result


def theme_tokens(config=None) -> dict[str, str]:
    """当前生效的颜色令牌（出厂 TOKENS + 用户 theme.json 覆盖）。

    自绘零件不能直接读 `theme.INK_MUTED` 这类亮色常量：用户主题热替换后常量不会变。
    这里直接复用 `theme.stylesheet_values` 的生效值，不另存文件签名快照——QSS 与自绘
    因此在任何时刻、包括同签名等长色值替换之后，都取到同一版令牌。
    """
    try:
        return dict(theme.stylesheet_values(config))
    except Exception:  # noqa: BLE001 - 读值失败时退回出厂值，自绘不因此不画
        return dict(theme.TOKENS)


def widget_config(widget):
    """沿控件父链找宿主 `config`（独立控件构造时也能跟随面板配置热替换）。"""
    current = widget
    while current is not None:
        config = getattr(current, "config", None)
        if config is not None:
            return config
        current = current.parentWidget() if hasattr(current, "parentWidget") else None
    return None


def token_colour(name: str, tokens: dict[str, str] | None = None, config=None) -> QColor:
    values = tokens if tokens is not None else theme_tokens(config)
    color = _parse_color(values.get(name, theme.TOKENS.get(name, "")))
    if not color.isValid():
        color = _parse_color(theme.TOKENS.get(name, ""))
    return color


def token_hex(name: str, tokens: dict[str, str] | None = None, config=None) -> str:
    return token_colour(name, tokens, config).name().upper()


def stop_icon_ink(
    tokens: dict[str, str] | None = None,
    *,
    config=None,
    failed: bool = False,
) -> str:
    """停止图标的墨色：静息中性（INK_MUTED），只有真失败才用危险色。"""
    values = tokens if tokens is not None else theme_tokens(config)
    surface = token_colour("SURFACE", values)
    if failed:
        return readable_hex(
            "FAIL", surface, tokens=values, minimum=4.5, fallbacks=DANGER_FALLBACKS)
    return readable_hex(
        "INK_MUTED", surface, tokens=values, minimum=4.5, fallbacks=MUTED_FALLBACKS)


def blend_colour(over: QColor, under: QColor) -> QColor:
    """把带透明度的前景叠到底色上，得到屏上的合成色。"""
    if over.alpha() >= 255:
        return QColor(over)
    ratio = over.alphaF()
    red = round(over.red() * ratio + under.red() * (1.0 - ratio))
    green = round(over.green() * ratio + under.green() * (1.0 - ratio))
    blue = round(over.blue() * ratio + under.blue() * (1.0 - ratio))
    return QColor(red, green, blue, under.alpha())


def contrast_ratio(first: QColor, second: QColor) -> float:
    if first.alpha() < 255:
        first = blend_colour(first, second)
    return theme.contrast_ratio(first.name(), second.name())


def readable_colour(
    preferred: str,
    background: QColor,
    *,
    tokens: dict[str, str] | None = None,
    config=None,
    minimum: float = 4.5,
    fallbacks: tuple[str, ...] = READABLE_FALLBACKS,
) -> QColor:
    """选一个在给定底色上达到对比度门槛的现有语义令牌（首选不合线才换后备）。"""
    values = tokens if tokens is not None else theme_tokens(config)
    if background.alpha() < 255:
        under = token_colour("SURFACE", values)
        background = blend_colour(background, under)
    candidate = token_colour(preferred, values)
    if contrast_ratio(candidate, background) >= minimum:
        return candidate
    for name in fallbacks:
        candidate = token_colour(name, values)
        if contrast_ratio(candidate, background) >= minimum:
            return candidate
    return token_colour(preferred, values)


def readable_hex(
    preferred: str,
    background: QColor,
    *,
    tokens: dict[str, str] | None = None,
    config=None,
    minimum: float = 4.5,
    fallbacks: tuple[str, ...] = READABLE_FALLBACKS,
) -> str:
    return readable_colour(
        preferred, background, tokens=tokens, config=config,
        minimum=minimum, fallbacks=fallbacks).name().upper()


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
        self._config = config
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

    def halo_enabled(self) -> bool:
        """这一枚头像要不要画外圈（自审/测试读；屏幕上的事实只有这一处）。

        外圈画在控件矩形**之外**（`rect.adjusted(-5, -5, 5, 5)`），而本控件是
        `setFixedSize(size)` 的正方形——外圈被自己的边界裁掉之后只剩四条边上的
        弧形残片，屏上读起来就是一块圆角浅灰蓝方块（ops5.5 评审 P0）。
        """
        return self._halo

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(self._size, self._size)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.0, 0.0, float(self._size), float(self._size))
        tokens = theme_tokens(self._config or widget_config(self))
        primary = token_colour("PRIMARY", tokens)
        if self._halo:
            ring = _with_alpha(primary, 40)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(ring)
            painter.drawEllipse(rect.adjusted(-5.0, -5.0, 5.0, 5.0))
        if self._pixmap.isNull():
            painter.setPen(QPen(_with_alpha(primary, 70), 1.0))
            painter.setBrush(token_colour("PRIMARY_SOFT", tokens))
            painter.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        else:
            painter.setClipPath(self._circle)
            painter.drawPixmap(0, 0, self._pixmap)
            painter.setClipping(False)
            painter.setPen(QPen(token_colour("CARD_BORDER", tokens), 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        painter.end()


class Chevron(QWidget):
    """细线箭头 / 折角（建议行末端的"进这一条"暗示，不是 emoji）。

    ``angle`` 是这支箭头的朝向（角度，顺时针）：0 = 朝右（默认，侧栏/建议行用它），
    90 = 朝下、270 = 朝上（设置页行尾那枚"展开/收起"的 `#settingMore` 用它）。
    改前设置页那一枚是 `⌄` 这个**文字字符**——形状和基线由字体决定，和这里画出来的
    不是同一支笔（ops5.5 UI 评审 P2）。旋转在 `paintEvent` 里做，尺寸不变。

    ``stem=False`` 画的是**没有杆**的折角（"v" 形）：带杆的那一支读作"往那边走"的箭头，
    折角才读作"可以展开"。设置页行尾用的是折角——一行末尾一个朝下的小箭头会被当成
    "往下/下载"，而 `⌄` 原本就是折角。
    """

    def __init__(
        self,
        size: int = 16,
        parent: QWidget | None = None,
        *,
        color: str | None = None,
        weight: float = 1.4,
        angle: int = 0,
        stem: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-chevron")
        self.setFixedSize(int(size), int(size))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._color = QColor(color) if color else None
        self._weight = float(weight)
        self._angle = int(angle) % 360
        self._stem = bool(stem)

    def set_color(self, color: str | None) -> None:
        self._color = QColor(color) if color else None
        self.update()

    def angle(self) -> int:
        """箭头朝向（0 = 朝右，90 = 朝下，270 = 朝上）。"""
        return self._angle

    def is_stem(self) -> bool:
        """这一枚是**带杆箭头**（True）还是**折角**（False）——形状即语义，用例读它。"""
        return self._stem

    def set_angle(self, angle: int) -> None:
        angle = int(angle) % 360
        if angle == self._angle:
            return
        self._angle = angle
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._angle:
            # 绕控件中心旋转：几何与尺寸都不变，只是这支笔换个方向落笔
            painter.translate(self.width() / 2.0, self.height() / 2.0)
            painter.rotate(self._angle)
            painter.translate(-self.width() / 2.0, -self.height() / 2.0)
        color = self._color
        if color is None:
            tokens = theme_tokens(widget_config(self))
            color = token_colour("INK_MUTED", tokens)
        pen = QPen(color, self._weight)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        width, height = float(self.width()), float(self.height())
        mid = height / 2.0
        if not self._stem:
            # 折角：两条斜线在右端交汇，没有横杆
            inset_x = width * 0.18
            inset_y = height * 0.26
            apex_x = width - inset_x
            painter.drawLine(QPointF(inset_x, mid - inset_y), QPointF(apex_x, mid))
            painter.drawLine(QPointF(inset_x, mid + inset_y), QPointF(apex_x, mid))
            painter.end()
            return
        left = width * 0.22
        right = width * 0.76
        painter.drawLine(QPointF(left, mid), QPointF(right, mid))
        painter.drawLine(QPointF(right - width * 0.26, mid - height * 0.24),
                         QPointF(right, mid))
        painter.drawLine(QPointF(right - width * 0.26, mid + height * 0.24),
                         QPointF(right, mid))
        painter.end()


class StatusDot(QWidget):
    """状态行那一枚形状标记：**四态四种形状**（2026-11-11 D3.3 评审第三节 5）。

    旧版四态共用一个圆点，只靠颜色与文字区分——余光扫过去「完成 / 进行中 / 失败 / 已停下」
    长得一样（评审：「三态共用同一个 `●`，只靠颜色与文字区分」）。现在形状本身就是语义：

    - 完成（常态）：**实心点**——事情有结论了；
    - 进行中：**空心环**——还没合上；
    - 失败：**叉**；
    - 已停下：**方杠**——一道闸门，与"停"的形状同族。

    颜色仍是第二重线索（进行中 = 主蓝、失败 = 红、完成/停下 = 灰），不再当唯一线索。
    为什么**不**做脉动：这一行随每次活动播报重刷，为了一枚 8px 的点养一只常驻定时器不
    划算（本包既有纪律：能不加 timer 就不加）；环本身已经和实心点区分开了。
    """

    SIZE = 8

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-status-dot")
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setProperty("kind", "idle")
        self._kind = "idle"
        self._accent: str | None = None

    def kind(self) -> str:
        return self._kind

    def set_kind(self, kind: str, *, accent: str | None = None) -> None:
        value = str(kind or "idle")
        self._kind = value
        self._accent = accent
        self.setProperty("kind", value)
        self.update()

    def color(self) -> str:
        return self._colour().name().upper()

    def _colour(self) -> QColor:
        tokens = theme_tokens(widget_config(self))
        surface = token_colour("SURFACE", tokens)
        if self._kind == "busy":
            if self._accent:
                return QColor(self._accent)
            return readable_colour(
                "PRIMARY", surface, tokens=tokens, minimum=3.0,
                fallbacks=("PRIMARY_DEEP", "INK"))
        if self._kind == "failed":
            return readable_colour(
                "FAIL", surface, tokens=tokens, minimum=3.0,
                fallbacks=DANGER_FALLBACKS)
        # 「没人判过」（W9-UX §3.10）：**中性灰**的空心环——事情有交付，但没有判据
        # 把它合上。既不是失败（叉）、也不是完成（实心点）。
        return readable_colour(
            "INK_MUTED", surface, tokens=tokens, minimum=3.0,
            fallbacks=MUTED_FALLBACKS)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        size = float(self.SIZE)
        full = QRectF(0.0, 0.0, size, size)
        color = self._colour()
        if self._kind in ("busy", "inconclusive"):
            # 空心环：还没合上（描边圆，不填充）
            pen = QPen(color, 1.6)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(full.adjusted(0.9, 0.9, -0.9, -0.9))
        elif self._kind == "failed":
            # 叉：两条圆头斜线
            pen = QPen(color, 1.6)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            low, high = size * 0.16, size * 0.84
            painter.drawLine(QPointF(low, low), QPointF(high, high))
            painter.drawLine(QPointF(high, low), QPointF(low, high))
        elif self._kind == "stopped":
            # 方杠：一道闸门（横着的圆角短杠），与实心点、环、叉都不撞形
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(
                QRectF(size * 0.04, size * 0.30, size * 0.92, size * 0.40), 0.9, 0.9)
        else:
            # 完成 / 常态：实心点
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(full)
        painter.end()


class RailItemDelegate(QStyledItemDelegate):
    """侧栏会话条目：选中/悬停 = 浅主蓝底，右侧按可见动作留位。

    浅色侧栏里 QSS 的 `::item` 仍画不出"圆角 + 行内按钮"，所以这一格交给委托自绘；
    列表本身还是普通 `QListWidget`（选中语义、键盘导航、`currentRowChanged` 照旧）。

    三条纪律：

    1. 更多常显，删除按需露出；时间与完整标题由行的悬停提示交代；
    2. 画与点共用 `rail_row_actions()` 与 `rail_actions_shown()`：按钮矩形与"该不该
       出现"各只有一份来源，不会出现"画了却点不动"或反过来；
    3. 在跑的那一行用活动标记代替删除键（`BUSY_ROLE`），转角由面板的定时器推进
       （`set_spin_angle`），本类不自带计时器。
    """

    def __init__(self, parent=None, *, config=None) -> None:
        super().__init__(parent)
        self._config = config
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
        """行标题的字体（侧轨：标题 **13/500**，与 12px 的时间分出主次）。"""
        font = QFont(base)
        font.setPixelSize(theme.RAIL_TITLE_PX)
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

    def title_rect(self, row_rect, *, actions_visible: bool = True, time_width: float = 0.0,
                   action_count: int | None = None) -> QRectF:
        """标题的可画区域：左侧固定内缩，右侧让给实际显示的按钮槽或相对时间。"""
        rect = QRectF(row_rect)
        if action_count is not None:
            reserve = rail_action_reserve(action_count)
        elif actions_visible:
            reserve = rail_action_reserve(2)
        else:
            reserve = 10.0 + time_width + RAIL_TITLE_GAP
        width = max(0.0, rect.width() - RAIL_TITLE_INSET - reserve)
        return QRectF(rect.left() + RAIL_TITLE_INSET, rect.top(), width, rect.height())

    def row_action_slots(self, view, row: int) -> tuple[str, ...]:
        """这一行此刻该显示的动作槽（与绘制、命中共用 `rail_action_slots`）。"""
        if view is None:
            return (ACTION_MENU,)
        item = view.item(row)
        if item is None or item.data(GROUP_ROLE):
            return ()
        busy = bool(item.data(BUSY_ROLE))
        is_current = row == view.currentRow()
        hovered = row == rail_hover_row(view)
        focused = bool(view.hasFocus() and is_current)
        return rail_action_slots(busy=busy, selected=is_current, hovered=hovered,
                                 focused=focused)

    def elided_title(
        self,
        text,
        row_rect,
        base_font: QFont,
        *,
        actions_visible: bool = True,
        time_width: float = 0.0,
        action_count: int | None = None,
        peers=(),
    ) -> str:
        """标题按可画区域省略；给了同列表标题时，同前缀行改露可区分的末段。"""
        area = self.title_rect(
            row_rect, actions_visible=actions_visible, time_width=time_width,
            action_count=action_count)
        metrics = QFontMetrics(self.title_font(base_font))
        width = max(0, int(area.width()))
        if peers:
            return rail_distinguishing_title(text, peers, width, metrics)
        return metrics.elidedText(
            str(text or ""), Qt.TextElideMode.ElideRight, width)

    def row_title_text(self, view, row: int, *, actions_visible: bool | None = None) -> str:
        """这一行在屏上实际画出的标题（委托 paint / 测试 / 截图共用同一处）。"""
        if view is None:
            return ""
        item = view.item(row)
        if item is None:
            return ""
        if item.data(GROUP_ROLE):
            return str(item.data(GROUP_ROLE) or "")
        rect = view.visualItemRect(item)
        area = self.title_rect(rect, action_count=len(self.row_action_slots(view, row)))
        peers = self._peer_titles(view, row)
        metrics = QFontMetrics(self.title_font(view.font()))
        return rail_distinguishing_title(
            item.data(Qt.ItemDataRole.DisplayRole), peers,
            max(0, int(area.width())), metrics)

    @staticmethod
    def _peer_titles(view, row: int) -> list[str]:
        model = view.model() if view is not None else None
        if model is None:
            return []
        titles: list[str] = []
        for index in range(model.rowCount()):
            model_index = model.index(index, 0)
            if model_index.data(GROUP_ROLE):
                continue
            if index == row:
                continue
            titles.append(str(model_index.data(Qt.ItemDataRole.DisplayRole) or ""))
        return titles

    # ---- 画 ---------------------------------------------------------------
    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802 - Qt API
        # 组头（今天 / 更早）：一行小字标题，不选中、不悬停、不挂按钮
        group = str(index.data(GROUP_ROLE) or "")
        if group:
            self._paint_group(painter, QRectF(option.rect), group, option.font)
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        tokens = theme_tokens(self._config or widget_config(self.parent()))
        canvas = token_colour("CANVAS", tokens)
        primary = token_colour("PRIMARY", tokens)
        surface = token_colour("SURFACE", tokens)
        selected_bg = blend_colour(token_colour("PRIMARY_SOFT", tokens), canvas)
        hover_bg = _with_alpha(primary, 18)
        pressed_bg = _with_alpha(primary, 30)
        row_text = readable_colour(
            "INK_MUTED", canvas, tokens=tokens, minimum=4.5,
            fallbacks=MUTED_FALLBACKS)
        selected_text = readable_colour(
            "PRIMARY_DEEP", selected_bg, tokens=tokens, minimum=4.5,
            fallbacks=READABLE_FALLBACKS)
        rect = QRectF(option.rect).adjusted(0.0, 2.0, 0.0, -2.0)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = index.row() == rail_hover_row(self.parent())
        pressed = bool(option.state & QStyle.StateFlag.State_Sunken)
        action_ink = readable_colour(
            "PRIMARY_DEEP" if selected else "INK_MUTED", surface, tokens=tokens,
            minimum=4.5, fallbacks=READABLE_FALLBACKS)
        if selected or hovered or pressed:
            painter.setPen(Qt.PenStyle.NoPen)
            if selected:
                painter.setBrush(token_colour("PRIMARY_SOFT", tokens))
            elif pressed:
                painter.setBrush(pressed_bg)
            else:
                painter.setBrush(hover_bg)
            radius = self.highlight_radius()
            painter.drawRoundedRect(rect, radius, radius)
        if bool(option.state & QStyle.StateFlag.State_HasFocus):
            # 键盘焦点单独用主色描边（qss 的 list focus 只做 outline:none），
            # 与选中浅底、悬停弱底都可区分。
            painter.setPen(QPen(primary, 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            radius = self.highlight_radius()
            painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

        busy = bool(index.data(BUSY_ROLE))
        view = self.parent()
        is_current = bool(view is not None and index.row() == view.currentRow())
        focused = bool(option.state & QStyle.StateFlag.State_HasFocus) or bool(
            view is not None and view.hasFocus() and is_current)
        revealed = bool(selected or hovered or is_current or focused)
        slots = rail_action_slots(
            busy=busy, selected=bool(selected or is_current), hovered=hovered,
            focused=focused)
        self._paint_actions(
            painter, rect, busy=busy, slots=slots, color=action_ink.name().upper(),
            border=token_colour("BORDER", tokens), surface=surface, revealed=revealed)

        painter.setPen(selected_text if selected else row_text)
        font = self.title_font(option.font)
        painter.setFont(font)
        area = self.title_rect(rect, action_count=len(slots))
        peers = self._peer_titles(self.parent(), index.row())
        metrics = QFontMetrics(font)
        text = rail_distinguishing_title(
            index.data(Qt.ItemDataRole.DisplayRole), peers,
            max(0, int(area.width())), metrics)
        painter.drawText(
            area, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), text)
        painter.restore()

    def _paint_actions(self, painter: QPainter, rect: QRectF, *, busy: bool, slots,
                       color: str, border: QColor, surface: QColor,
                       revealed: bool = False) -> None:
        visible = [(kind, box) for kind, box in rail_row_actions(rect, busy=busy)
                   if kind in slots]
        boxed = revealed or busy
        for kind, box in visible:
            if kind == ACTION_RUNNING:
                # 活动标记是**状态**不是按钮：不画底、不描边，免得看起来能点
                self._paint_running(painter, box, QColor(color))
                continue
            if kind == ACTION_DELETE or boxed:
                # 可点的两个是按钮：圆角 + 1px 描边 + SURFACE 底（与面板其它字段同一套语言）
                painter.setPen(QPen(border, 1.0))
                painter.setBrush(surface)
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
        tokens = theme_tokens(self._config or widget_config(self.parent()))
        canvas = token_colour("CANVAS", tokens)
        group_text = readable_colour(
            "INK_MUTED", canvas, tokens=tokens, minimum=4.5,
            fallbacks=MUTED_FALLBACKS)
        painter.setPen(QPen(group_text))
        painter.setFont(self.group_font(base_font))
        painter.drawText(
            QRectF(rect.left() + RAIL_TITLE_INSET, rect.top(),
                   max(0.0, rect.width() - RAIL_TITLE_INSET * 2), rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom), str(name))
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
        tokens = theme_tokens(widget_config(self))
        surface = token_colour("SURFACE", tokens)
        ink = readable_colour(
            "INK_MUTED", surface, tokens=tokens, minimum=3.0,
            fallbacks=MUTED_FALLBACKS)
        pen = QPen(_with_alpha(ink, 150), 1.0)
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
