# -*- coding: utf-8 -*-
"""写文件的**页内**确认条（助手面板的写授权确认面，2026-10-31；2026-11 改成页内形态）。

`pet/chat/agent_write.WriteAuthorizer` 只定义契约：``confirmer(tool, kind) -> bool``，
``True`` 才写；``None`` 等于**没有确认面**（需要确认的那一次 fail-closed 拒）。真面
在这里，它是助手面板每回合新建的一个对象（`AssistantPanel._make_write_bridge`）。

用户口径（原话）：**不要额外弹出什么弹窗处理东西，一切都应该在「肥鱼助手」这个页面里
显示、完成。** 所以"允许肥鱼覆盖「归档清单.md」吗？"这一步不再是 `QDialog`，而是复用
`inline_surface.InlineConfirmStrip` 的一条确认条。**2026-11-21 起它站在输入框上方的
决策宿主里**（`panel.decision_dock.holder("write-confirm")`），与审批卡 / 提问卡同一
张纸、同一套动作次序；不再插进正文消息流。拿不到宿主时才退回旧的会话区落点。

五条硬契约（缺一条都会变成"写了但没人同意"或"界面卡死"）：

1. **只投递**：``__call__`` 在**工具线程**上被调用，它只发一个 queued signal 就返回，
   建条、画字、等点击全在 GUI 线程的槽里（`_on_asked`）。跨线程只认 Qt 排队信号。
2. **QObject 必须在 GUI 线程建**：桥的线程亲和性决定 queued 槽由谁跑。面板只在自己
   的线程（GUI）上构造它；万一有人在别的线程构造，本模块**不建条、不挂死**，直接
   回答"不允许"（fail-closed，而不是等一个永远不会到的点击）。
3. **工具线程阻塞等待，但有界**：等到用户点、或者
   :data:`WRITE_CONFIRM_TIMEOUT_S` 秒。超时 / 条子被摘掉 / 条子建不出来 / 面板正在收尾，
   一律回答 ``False``——**没有第二个答案**：本模块不提供"以后都允许"，也不缓存上一次
   的选择（授权档位是设置页的事，这里只回答这一次）。
4. **默认方向是不许**：焦点初始在「不允许」，直接回车和 Esc 均拒绝。允许须在按钮内完成
   左键点击，或明确聚焦允许键后按回车或空格。程序化 `click()` 不产生授权。
5. **取消要能打断等待**：面板停止/关窗时调 :meth:`WriteConfirmBridge.cancel`，等待方
   立刻拿到 ``False``（不用等满超时），条子同时收掉。

**失面即拒绝**：拿不到宿主面板、或宿主把条子建不出来时，这一次按既有的 ``no_surface``
语义**拒绝写**并如实记原因——**不许退回弹窗**（多出来的那扇窗正是这条验收要去掉的东西）。

**条子自己会走**：点完（允许 / 不允许 / `Esc` / 回车）、超时、停止、撤权之后，这条必须
离开屏幕（`removeWidget` + `deleteLater`）。留在屏上的确认条是一个"还能点、但点了不算"
的陷阱。

风格与其余页内面一致（`inline_surface` 的浅底细线 + 1px 描边），**没有动画、没有常驻
定时器/线程**：一次提问一条 `WriteConfirmStrip`，收掉即销毁。

条上只有三段（小类目 / 问句 / 目标路径）+ 一句提示：问句与审批卡同一句式（"允许肥鱼
新建「归档清单.md」吗？"，文件名一律直角引号），中间那段是**等宽字体**的工作区相对路径，
提示那一句先说档位、再把**两颗按钮的原话**（「不允许」/「只允许这一次」）各做哪一件事
讲清。**工具名（`fs_write`）这类开发者读数不上屏**——用户得先知道写的是哪个文件，
才谈得上「只允许这一次」。
"""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field

from PySide6.QtCore import QEvent, QObject, Qt, QThread, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QSizePolicy, QWidget

from .inline_surface import InlineConfirmStrip
from . import theme
from .. import qt_delivery
from ..scheduler.model import USER_CONFIRM_TIMEOUT_S
from .decision_dock import HEAD_GLYPH_PX
from .status_glyph import STATE_PENDING, StatusGlyph
from .theme import mono_family

log = logging.getLogger(__name__)

__all__ = [
    "ALLOW_TEXT",
    "DENY_TEXT",
    "WRITE_CONFIRM_TIMEOUT_S",
    "WRITE_KIND_VERBS",
    "WriteConfirmBridge",
    "WriteConfirmStrip",
    "mount",
    "write_confirm_copy",
]

#: 一次确认最多等多久（秒）：与定时任务创建/取消卡**同一份**预算
#: （`pet.scheduler.model.USER_CONFIRM_TIMEOUT_S`），两处不各写一个字面量。到点按
#: "不允许"处理：界面宁可让用户重说一次，也不许把一个回合无限期挂在"等你点一下"上
#: （那条等待是在工具线程里的）。这个长度也正好是一个 RPC 等得起的
#: （`pet.harness_client.client.DEFAULT_REQUEST_TIMEOUT_MS` = 它 + 5 s 传输余量）。
WRITE_CONFIRM_TIMEOUT_S = float(USER_CONFIRM_TIMEOUT_S)

#: 危险类 → 标题里那个动词（"要让肥鱼**新建** 归档清单.md 吗？"）。与
#: `agent_write._WRITE_KIND_TEXT` 同一个意思，但这里只留动词：主语是用户能看懂的文件名，
#: 不是工具名（`fs_write` 这类开发者读数一律不上屏）。
WRITE_KIND_VERBS = {
    "create": "新建",
    "overwrite": "覆盖",
    "move": "移走",
}

#: 两个出口的措辞（安全侧在左，主动作在右）。
#: 「只」字是说给"这一次"用的：这条授权一次就到期，与审批卡那句「允许并记住 30 分钟」
#: 是两个不同范围，不许共用一个"允许"（用户点完得知道自己同意了多大一片）。
ALLOW_TEXT = "只允许这一次"
DENY_TEXT = "不允许"

#: 档位 → 一句人话（为什么现在会问你）。与 `exec_trust.WRITE_TIER_COPY` 同源措辞，
#: "这一次点哪颗按钮会怎样"那一句在 `write_confirm_copy` 里统一拼（三档共用同一句，
#: 不各写一遍）。**这里只写"为什么问你"，不复述档位标签本身的含义**：改前是
#: 「每次写都问：每一次写都会先问你」——把标签翻译一遍，而卡上只有这一行提示，于是
#: "两颗按钮各做什么"（用户真正要判断的那件事）反倒没有地方写。
_TIER_WHY = {
    "confirm": "当前档位是「每次写都问」",
    "workspace": "当前档位是「覆盖、移动才问」",
    "always": "当前档位是「都不问」，这张卡只在记录写失败时出现",
}

#: QSS 里认的几个 objectName（样式住在 `assistant_styles.qss` 的「写文件确认」段，
#: 与审批卡同一套色值与圆角；测试按它们找控件，不靠私有属性）。
STRIP_OBJECT = "assistant-write-confirm"
KICKER_OBJECT = "assistant-write-kicker"
#: 小类目那一格的字（"这一条是什么"）：与审批卡的「需要授权」同一个位置与字级，
#: 也同一套词——决策坞四张卡的小类目一律「需要 X」（「写文件确认」是这件事的名字，
#: 不是"要你做什么"）。
KICKER_TEXT = "需要确认"
#: 小类目那一行与它左边那枚状态图形（"图形 + 类目词"这一列四张决策卡共用）。
KICKER_ROW_OBJECT = "assistant-write-kicker-row"
KICKER_GLYPH_OBJECT = "assistant-write-kicker-glyph"
TITLE_OBJECT = "assistant-write-title"
PATH_OBJECT = "assistant-write-path"
WHY_OBJECT = "assistant-write-why"

#: 这张卡的 1px 发丝边（QSS `QWidget#assistant-write-confirm`）。
#:
#: 为什么要把它写进内距：另外三张决策卡是 `QFrame`，Qt 的样式盒模型把那条边框算进
#: `contentsRect()`，于是它们的正文比卡框缩进 16+1；本卡是普通 `QWidget`（键盘契约住在
#: `InlineSurface` 上），边框**只画不算**，同样的 16 内距会让正文比那三张多出 1px——实测
#: 问句左缘 460 对 461、类目词 482 对 483、动作区右缘 1188 对 1187。自己补上这 1px，
#: 四张卡的行首列与右缘才逐像素同一条线。
CARD_BORDER_PX = 1


def _target_name(path: str) -> str:
    """问句里那个文件名（路径末段；给不出路径就是空串）。"""
    text = str(path or "").strip()
    if not text:
        return ""
    return text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _mono_font() -> QFont:
    """等宽族（与面板代码块同一支）：路径要一眼看出是"位置"，不挤成一句话。"""
    font = QFont(mono_family())
    font.setPixelSize(13)
    return font


def write_confirm_copy(kind: str, *, tier: str = "", path: str = "") -> tuple[str, str, str]:
    """这张卡上的三段话：``(问句, 目标路径, 提示一句)``。纯文本、无 Markdown。

    问句与审批卡同一句式（``允许肥鱼写入「项目笔记.md」吗？``）：四张决策卡说的是同一件
    事——"等你点头"，所以"谁、做什么、哪个文件"三件事在同一句里，文件名一律直角引号
    （改前是 ``要让肥鱼新建 归档清单.md 吗？``：没有引号的文件名夹在句子里读成一个词，
    而且它与审批卡的句式不同，两张写着同一件事的卡像出自两个人）。**工具名不上屏**：
    用户在不知道写哪个文件的时候点「只允许这一次」等于闭着眼睛授权。``path`` 是相对
    执行工作区的路径，没有单一目标（`fs_patch` / `fs_batch`）时是空串 ⇒ 问句退成
    "允许肥鱼覆盖文件吗？"，中间那段不出现（不编一个假路径，也不留一行空壳）。

    提示那一句承担**两颗按钮的原话**：否定用 :data:`DENY_TEXT`，肯定用 :data:`ALLOW_TEXT`，
    与按钮上印的字逐字相同——卡面说「允许」而按钮写「只允许这一次」时，用户点完才发现
    自己同意的范围比读到的更大。默认方向（超时 / 关掉这条）明确写在**否定**那一侧。
    """
    verb = WRITE_KIND_VERBS.get(str(kind or ""), "改动")
    name = _target_name(path)
    title = f"允许肥鱼{verb}「{name}」吗？" if name else f"允许肥鱼{verb}文件吗？"
    why = _TIER_WHY.get(str(tier or ""), "")
    if not why:
        why = "这一步执行前需要你确认一次"
    return title, str(path or "").strip(), (
        f"{why}；点「{DENY_TEXT}」就不写（超时、关掉也一样），"
        f"要写才点「{ALLOW_TEXT}」。")


@dataclass
class _Pending:
    """一次提问的簿记（工具线程与 GUI 线程之间唯一共享的可变结构）。

    **纯 Python**：一个 QWidget 都不许挂。工具线程正阻塞在 `ask()` 上，这份载荷就活在那
    根线程的帧里；条子另存在 `WriteConfirmBridge._surfaces`（GUI 线程侧按 `token` 找回）。
    条子一旦进了这里，工具线程的帧就是它的最后持有者之一：最后一次 Python 释放落在工具
    线程上，QWidget 的 C++ 析构就随之落在那里（`pet/qt_delivery.py` 记的那族）。
    """

    token: str
    tool: str
    kind: str
    path: str = ""
    done: threading.Event = field(default_factory=threading.Event)
    answer: bool = False
    reason: str = ""


class WriteConfirmStrip(InlineConfirmStrip):
    """一次写的页内确认条。**每次提问新建一条**，没有任何跨请求状态。

    默认方向是「不允许」：焦点落在它上面，`Esc` 与直接回车都落到它上面。「只允许这一次」
    不是默认按钮，但**键盘够得到**（`Tab` 过去再按 Enter / 空格，2026-11-23 起；改前是
    `NoFocus`，只用键盘的人在最小心的一档永远无法允许），而且要一次真实输入：判据与执行
    确认卡同一个（`MouseButtonPress` 或"焦点真的在这颗上"的按键之后才算），程序化
    `click()` 不产生授权。
    """

    #: 用户给了回答：``(允许?, 原因码)``——只在**第一次**结算时发一次。
    settled = Signal(bool, str)
    #: 这条离开了页面（被摘掉的，且没有人回答过 ⇒ 等于不允许）。
    taken_down = Signal(str)

    def __init__(self, copy, *, confirm_text: str = ALLOW_TEXT, parent=None) -> None:
        super().__init__(parent, confirm_text=str(confirm_text))
        title_text, path_text, why_text = copy
        self.setObjectName(STRIP_OBJECT)
        self.setAccessibleName(KICKER_TEXT)
        # 自定义 `QWidget` 子类要显式打开这个属性，QSS 的底色与描边才画得出来。
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._path = str(path_text or "")
        self._reason = ""
        self._settled = False
        self._gone = False
        self._allow_pressed = False
        self._host_layout = None
        self._dock = None

        layout = self.layout()
        # 决策面**同一副骨架的同一份几何**（2026-11-22）：16/12 内距 + 8 行距，与
        # `decision_dock.DecisionCard` 逐像素同一套令牌。改前这里是 16/14/16/12，同一排
        # 卡片里这一条的每一行都比别人高半格（ops5.5 复核 P0②）。边框那 1px 见
        # :data:`CARD_BORDER_PX`（`QFrame` 会替自己扣掉，普通 `QWidget` 不会）。
        pad_x = theme.ACTIVITY_PAD_X + CARD_BORDER_PX
        pad_y = theme.ACTIVITY_PAD_Y + CARD_BORDER_PX
        layout.setContentsMargins(pad_x, pad_y, pad_x, pad_y)
        layout.setSpacing(theme.ACTIVITY_GAP)

        # 第一段就是标题（基类的正文标签）：问的是什么、写的是哪个文件。
        self.title_label = self.text_label
        self.title_label.setObjectName(TITLE_OBJECT)
        self.title_label.setWordWrap(True)
        # 骨架字级在 Python 侧落地（QSS 只管颜色）：没有样式表的宿主也不会退回 9pt。
        self.title_label.setFont(theme.sans_font(16, QFont.Weight.Medium))
        # 小类目：与审批卡的「需要授权」同一格（12/500，琥珀）。
        # 那一格是"图形 + 类目词"：四张决策卡（审批 / 提问 / ask / 写确认）的小类目必须
        # 同列，改前这一张少一枚图形，于是它比另外两张左移 19px（ops5.5 复核 ⑧）。
        self.kicker_glyph = StatusGlyph(STATE_PENDING, self)
        self.kicker_glyph.setObjectName(KICKER_GLYPH_OBJECT)
        # 图形格与骨架定宽一致（`decision_dock.HEAD_GLYPH_PX`）：这一条不走 `DecisionCard`
        # （键盘契约住在 `InlineSurface` 上），但卡头那一列必须与那三张逐像素同列——
        # 按状态图形自己的 14px 排，类目词就比「需要授权」左 2px。
        self.kicker_glyph.setFixedWidth(HEAD_GLYPH_PX)
        self.kicker_label = QLabel(KICKER_TEXT, self)
        self.kicker_label.setObjectName(KICKER_OBJECT)
        self.kicker_label.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.Medium))
        kicker_row = QWidget(self)
        kicker_row.setObjectName(KICKER_ROW_OBJECT)
        kicker_layout = QHBoxLayout(kicker_row)
        kicker_layout.setContentsMargins(0, 0, 0, 0)
        # 与 `DecisionCard` 的小类目那一行同一个间距（8px）：间距一样，列才对得齐。
        kicker_layout.setSpacing(8)
        kicker_layout.addWidget(self.kicker_glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        kicker_layout.addWidget(self.kicker_label, 0, Qt.AlignmentFlag.AlignVCenter)
        kicker_layout.addStretch(1)
        layout.insertWidget(0, kicker_row)

        # 哪**一个**文件：等宽字体的那一段。没有单一目标时这一段整个不出现（不留空壳）。
        self.path_label = None
        if self._path:
            self.path_label = QLabel(self._path, self)
            self.path_label.setObjectName(PATH_OBJECT)
            self.path_label.setTextFormat(Qt.TextFormat.PlainText)
            self.path_label.setFont(_mono_font())
            self.path_label.setWordWrap(True)
            self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            # 一段没有空格可断的路径在 `wordWrap` 下仍会报到 `minimumSizeHint`，把页面
            # 撑宽；横向策略取 `Ignored`：正文按**页面给的宽度**折行，不决定页面多宽。
            self.path_label.setSizePolicy(
                QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            # 0 = 小类目，1 = 问句（基类的正文标签），2 = 路径：次序不能靠"恰好插对了"。
            layout.insertWidget(2, self.path_label)

        self.why_label = QLabel(str(why_text or ""), self)
        self.why_label.setObjectName(WHY_OBJECT)
        self.why_label.setTextFormat(Qt.TextFormat.PlainText)
        self.why_label.setWordWrap(True)
        self.why_label.setFont(theme.sans_font(theme.AUX_PX))
        self.why_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.insertWidget(layout.count() - 1, self.why_label)

        self.cancel_button.setText(DENY_TEXT)
        self.cancel_button.setToolTip("Esc 与直接回车都是这个：这一次不写盘")
        self.confirm_button.setText(str(confirm_text))
        self.confirm_button.setToolTip("只对这一次有效：写的就是上面那个文件（Tab 到这里再按空格或回车）")
        # 键盘要够得到（2026-11-23）：安全侧仍然拿**默认焦点**（`Esc` 与直接回车都是
        # 「不允许」），但 Tab 能走到「允许」，在它上面按 Enter / 空格算一次真实授权。
        # 改前是 `NoFocus`：只用键盘的人在这一档（最小心的一档）**永远无法允许**写入，
        # 而审批卡上同一类按钮一直是键盘可达的——同一件事两套做法。
        self.confirm_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.confirm_button.installEventFilter(self)
        self.setTabOrder(self.cancel_button, self.confirm_button)

        self.ask(str(title_text or ""))

    # ---- 防伪造 ----------------------------------------------------------

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt 的钩子名
        """记下「只允许这一次」有没有被**真实鼠标按下**过。

        为什么认 `MouseButtonPress` 而不认 `pressed` 信号：Qt 的 ``QAbstractButton.click()``
        会**依次发出** `pressed` / `released` / `clicked`（实测：只挂 `pressed` 时
        `button.click()` 就能骗过判据）。`MouseButtonPress` 只有真实输入才会走到，
        `click()` 不会——所以判据收在这里。
        """
        if obj is self.confirm_button:
            if event.type() == QEvent.Type.MouseButtonPress:
                self._allow_pressed = (event.button() == Qt.MouseButton.LeftButton
                                       and obj.rect().contains(event.position().toPoint()))
            elif event.type() == QEvent.Type.MouseButtonRelease:
                pressed, self._allow_pressed = self._allow_pressed, False
                if (pressed and obj.isDown() and event.button() == Qt.MouseButton.LeftButton
                        and obj.rect().contains(event.position().toPoint()) and self._on_page()):
                    self._settle(True, "allowed")
                    return True
            elif event.type() in (QEvent.Type.Hide, QEvent.Type.UngrabMouse):
                self._allow_pressed = False
            elif event.type() == QEvent.Type.KeyPress and event.key() in (
                    Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                # 键盘路径同一条判据：只有**焦点真的在这一颗上**时的按键才算，程序化
                # `click()`（不经过事件）仍然骗不过去。按键在这里**消费掉**：否则回车会
                # 继续冒泡到条子上，被当成"安全侧"的快捷键答成不允许。
                if obj.hasFocus() and self._on_page() and not event.isAutoRepeat():
                    self._settle(True, "allowed")
                return True
        return False

    def _on_page(self) -> bool:
        """这条此刻真的在页上吗：收起来/已经摘掉的条上的点击一律不作数。"""
        return bool(self.is_open() and self.isVisible())

    # ---- 两个出口 --------------------------------------------------------

    def confirm(self) -> None:
        """基类的 clicked 也会由程序发出。只有 eventFilter 的完整输入手势可以授权。"""

    def cancel(self) -> None:
        """「不允许」/ `Esc` / 直接回车：一律回答不允许（默认方向永远是它）。"""
        self._settle(False, self._reason or "denied")

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        # 只记"这是哪个键"，判定仍走基类那一条：`Esc` / 回车都落到 `cancel()`。
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self._reason = "escape"
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._reason = "enter"
        super().keyPressEvent(event)

    # ---- 摆上 / 摘掉 -----------------------------------------------------

    def attach_to(self, layout) -> None:
        """插进宿主布局（末尾那条 stretch 之前 = 消息流最底部），并记住它在哪儿。"""
        self._host_layout = layout
        layout.insertWidget(max(0, layout.count() - 1), self)

    def take_down(self, reason: str = "closed") -> None:
        """把这条从页里摘掉（幂等）。**没有回答过的一次摘除 = 不允许**。

        不许多出一条"没人回答"的等待：等待方停在 `Event.wait` 上，只有这个信号能把它
        立刻放回来（否则它要挂满超时）。
        """
        if self._gone:
            return
        self._detach()
        if not self._settled:
            self._settled = True
            self.taken_down.emit(str(reason or "closed"))

    # ---- 内部 ------------------------------------------------------------

    def _settle(self, allow: bool, reason: str) -> None:
        """结算一次回答（幂等）：先离开屏幕，再回执（等待方立刻醒）。"""
        if self._settled:
            return
        self._settled = True
        self._detach()
        self.settled.emit(bool(allow), str(reason))

    def _detach(self) -> None:
        """只碰控件：收起 + 从会话区摘下 + 排队销毁（不重复发信号）。"""
        if self._gone:
            return
        self._gone = True
        if self._dock is not None:
            self._dock.unmount("write-confirm", self)
            self._dock = None
        self.dismiss()
        layout = self._host_layout
        if layout is not None:
            try:
                layout.removeWidget(self)
            except RuntimeError:      # 宿主已经销毁（关窗收尾）：控件跟着它一起没了
                pass
        self.deleteLater()


def _resync(panel) -> None:
    """重算一次"这一页有没有内容"：条子在等回答也算内容，走了之后欢迎面要回来。"""
    sync = getattr(panel, "_sync_empty_state", None)
    if callable(sync):
        sync()


def mount(panel, copy, confirm_text, on_decision, on_dismiss):
    """把一条写确认条摆进面板的会话区（`show_inline_write_confirm` 的全部内容）。

    位置：输入框上方的决策宿主（`panel.decision_dock`）；没有宿主的老面板才退回会话区
    最底部。宿主给不出任何位置就**抛**：调用方（确认面）据此按 ``no_surface`` 拒绝写，
    而不是退回一扇新窗口。
    """
    dock = getattr(panel, "decision_dock", None)
    if dock is not None:
        layout = dock.layout_for("write-confirm")
        body = dock.holder("write-confirm")
    else:
        layout = getattr(panel, "conversation_layout", None)
        body = getattr(panel, "conversation_body", None)
    if layout is None or body is None:
        raise RuntimeError("面板没有会话区：写确认条摆不出来")
    # `QEvent.ChildAdded` 只发给**新子对象的父对象**，而这条长在会话区里（不是面板的
    # 直接子对象）：桌宠那只守卫要在这里补装同一个过滤器，否则"又冒出一条待批"那句会
    # 悄悄不见。
    watch_host = getattr(getattr(panel, "_pet_voice_watch", None), "watch_host", None)
    if callable(watch_host):
        watch_host(body)
    previous_focus = body.window().focusWidget()
    strip = WriteConfirmStrip(copy, confirm_text=confirm_text, parent=body)

    def decided(allow, reason):
        on_decision(bool(allow), str(reason))
        _resync(panel)

    def gone(reason):
        on_dismiss(str(reason))
        _resync(panel)

    strip.settled.connect(decided)
    strip.taken_down.connect(gone)
    if dock is None:
        strip.attach_to(layout)
    else:
        strip._dock = dock
        # 决策宿主：条子站在输入框上方那一格（屏上永远看得见，不用把消息流拽到底）。
        # 建条时它已经 `ask()` 过了（`_open=True`），所以这里按"它现在开没开"同步，
        # 而不是硬把它藏起来——硬藏会让 `_on_page()` 判成"不在页上"，真实点击也不算数。
        dock.mount("write-confirm", strip, show=strip.is_open())
        # ask() 在构造期间聚焦了取消键。新条被折叠时，焦点留在原来的可见操作上。
        if not strip.isVisible() and previous_focus is not None and previous_focus.isVisible():
            previous_focus.setFocus()
    _resync(panel)
    if dock is None:
        # 老路径（会话区最底部）：不滚过去，用户就看不见"有一条在等你点头"。
        scroll_to_bottom = getattr(panel, "_scroll_to_bottom", None)
        if callable(scroll_to_bottom):
            scroll_to_bottom()
    return strip


class WriteConfirmBridge(QObject):
    """写授权的确认面：工具线程 ``ask`` → GUI 线程摆条 → 工具线程等回答。

    构造必须发生在 **GUI 线程**（面板的 `_make_write_bridge`）；在别的线程构造时本对象
    仍然安全，但会拒绝摆条并按"不允许"回答（`surface_available()` 为 False）。
    """

    #: 内部：工具线程 → GUI 线程（摆条）。载荷是 `_Pending`（签名写 object，跨线程排队
    #: 时最安全：写具体类型会在 PySide 那边被当成元类型去解析）。
    asked = Signal(object)
    #: 内部：GUI 线程 → GUI 线程（收条）。超时/取消时由本模块发；排队执行，避免在
    #: 工具线程里碰任何 Qt 控件。
    dismissed = Signal(object)

    def __init__(self, parent=None, *, parent_provider=None,
                 tier_provider=None, timeout_s: float | None = None,
                 policy_provider=None) -> None:
        super().__init__(parent)
        self._parent_provider = parent_provider
        self._tier_provider = tier_provider
        #: 写能力复查（读**已落盘**的写开关）：条子是几秒前摆的，这期间设置页可能把写
        #: 能力关掉。返回 False = 这一次点击作废（`policy_changed`），条子同时收掉。
        self._policy_provider = policy_provider
        self._timeout_s = float(WRITE_CONFIRM_TIMEOUT_S if timeout_s is None else timeout_s)
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}
        self._closed = False
        self._last_reason = ""
        self._asked_count = 0
        #: 这一次摆出来的条（GUI 线程侧唯一的持有者，键是 `_Pending.token`）。
        self._surfaces = qt_delivery.SurfaceRegistry("write-confirm")
        self._surface_token = ""
        # 线程亲和性：只有 GUI 线程上的实例才摆得出条（见模块文档第 2 条）。
        app = QApplication.instance()
        self._usable = bool(app is not None and app.thread() is QThread.currentThread())
        if not self._usable:
            log.warning("写确认面不是在 GUI 线程构造的：本次不摆条，需要确认的写会被拒")
        self.asked.connect(self._on_asked, Qt.ConnectionType.QueuedConnection)
        self.dismissed.connect(self._on_dismissed, Qt.ConnectionType.QueuedConnection)

    # ---- 契约（工具线程调用） --------------------------------------------

    def __call__(self, tool, kind, path="") -> bool:
        """确认面本体：``True`` = 用户同意这一次；其它一切情况都是 ``False``。"""
        return self.ask(tool, kind, path)

    def ask(self, tool, kind, path="") -> bool:
        """阻塞等一次回答（**有界**）。任何异常都回落"不允许"。

        ``path`` 是**相对执行工作区**的目标路径（授权层负责算相对路径；没有单一目标时
        是空串），只用于让条子说清"写的是哪个文件"。它不参与判定、不缓存、也不进日志：
        少一个入参只是条子说不清是哪个文件，绝不会让一次不该写的写通过。
        """
        tool_name = str(tool or "")
        kind_name = str(kind or "")
        if not self._usable or QApplication.instance() is None:
            self._last_reason = "no_surface"
            return False
        with self._lock:
            if self._closed:
                self._last_reason = "closed"
                return False
            pending = _Pending(token=uuid.uuid4().hex, tool=tool_name, kind=kind_name,
                               path=str(path or ""))
            self._pending[pending.token] = pending
            self._asked_count += 1
        try:
            self.asked.emit(pending)
            if not pending.done.wait(self._timeout_s):
                pending.reason = pending.reason or "timeout"
                self._finish(pending, False, pending.reason)
                self.dismissed.emit(pending)
            return bool(pending.answer)
        except Exception:  # noqa: BLE001 - 确认面坏掉 = 没答上来：按不允许处理
            log.warning("写确认面出错（按不允许处理）", exc_info=True)
            self._finish(pending, False, "error")
            return False
        finally:
            with self._lock:
                self._pending.pop(pending.token, None)
            self._last_reason = pending.reason or self._last_reason

    # ---- 面板侧（GUI 线程） ----------------------------------------------

    def surface_available(self) -> bool:
        """这条能不能摆出来（没有 QApplication / 不在 GUI 线程 → False）。"""
        return bool(self._usable and QApplication.instance() is not None)

    def pending_count(self) -> int:
        """还在等回答的请求数（诊断/测试读）。"""
        with self._lock:
            return len(self._pending)

    def dialog(self):
        """正在展示的确认面（页内条；没有就是 None；测试与探针读它）。

        名字沿用改前那一版（`dialog()`）：对外只是"这一次的确认面在哪"，形制换成页内条
        之后调用点的语义没变。条子被销毁后 `destroyed` 会自动摘登记，这里拿到 `None`。
        """
        return self._surfaces.get(self._surface_token)

    def last_reason(self) -> str:
        """上一次回答的原因码（``allowed`` / ``denied`` / ``escape`` / ``timeout`` / …）。"""
        return self._last_reason

    def asked_count(self) -> int:
        """累计问过几次（测试读；正常一次写只问一次）。"""
        return self._asked_count

    def cancel(self, reason: str = "closed") -> int:
        """取消所有还在等回答的请求（停止/关窗）：等待方立刻拿到 ``False``。

        返回被打断的请求数。这里**不**碰控件：条由 :meth:`_on_dismissed` 在 GUI 线程收，
        所以从任何线程调都安全。
        """
        text = str(reason or "closed")
        with self._lock:
            self._closed = True
            waiting = list(self._pending.values())
        for pending in waiting:
            pending.reason = pending.reason or text
            self._finish(pending, False, pending.reason)
            try:
                self.dismissed.emit(pending)
            except Exception:  # noqa: BLE001 - 收条失败不影响"已经回答不允许"
                log.warning("写确认条收不回来（不影响判定）", exc_info=True)
        # 收口之后这张桥再也不接受提问（`_closed=True`），把两个**指向面板**的
        # 可调用对象也断开：否则工具注册表/回合对象还活着时，`tier_provider` 的
        # bound method 会把 QWidget 的 Python wrapper 钉住（close_reopen 的生命周期
        # 用例会红）。这里只清引用，不碰控件、不改变已返回的判定。
        self._parent_provider = None
        self._tier_provider = None
        self._policy_provider = None
        return len(waiting)

    # ---- GUI 线程槽 ------------------------------------------------------

    def _on_asked(self, pending: _Pending) -> None:
        """GUI 线程：摆条（工具线程此刻正阻塞在 `pending.done` 上）。

        没有宿主面板 / 宿主摆不出来 ⇒ ``no_surface``（**不许**退回一扇新窗口）。
        """
        if pending.done.is_set():
            return  # 已经超时/被取消：不摆条
        panel = None
        provider = self._parent_provider
        if provider is not None:
            try:
                panel = provider()
            except Exception:  # noqa: BLE001 - 宿主取不到 = 没有确认面
                log.warning("写确认条的宿主面板取用失败（按不允许处理）", exc_info=True)
                panel = None
        show = getattr(panel, "show_inline_write_confirm", None)
        if panel is None or not callable(show):
            log.warning("写确认条没有宿主面板（按不允许处理）")
            self._finish(pending, False, "no_surface")
            return
        tier = ""
        if self._tier_provider is not None:
            try:
                tier = str(self._tier_provider() or "")
            except Exception:  # noqa: BLE001 - 档位只影响说明文字
                tier = ""
        try:
            strip = show(
                write_confirm_copy(pending.kind, tier=tier, path=pending.path),
                ALLOW_TEXT,
                on_decision=lambda allow, reason: self._on_decided(pending, allow, reason),
                on_dismiss=lambda reason: self._on_gone(pending, reason),
            )
        except Exception:  # noqa: BLE001 - 建条失败：按没有确认面处理（不许放行）
            log.warning("写确认条建不出来（按不允许处理）", exc_info=True)
            self._finish(pending, False, "no_surface")
            return
        # 条只在 GUI 线程手里（`_surfaces`）；工具线程那份 `_Pending` 里一个引用都不留。
        self._surfaces.track(pending.token, strip)
        self._surface_token = pending.token

    def _on_decided(self, pending: _Pending, allow: bool, reason: str) -> None:
        if allow and not self._policy_allows():
            # 条子摆着的时候写能力被撤掉了：这一次点击**不许**变成允许（零写承诺）。
            self._finish(pending, False, "policy_changed")
            try:
                self.dismissed.emit(pending)      # 失效的条子当场收掉（排队回 GUI 线程）
            except Exception:  # noqa: BLE001 - 收条失败不影响"已经回答不允许"
                log.warning("撤权之后收条失败（不影响判定）", exc_info=True)
            return
        self._finish(pending, bool(allow), str(reason or ("allowed" if allow else "denied")))
        self._forget_surface(pending)

    def _policy_allows(self) -> bool:
        """写能力现在还允许写吗？（没有复查面 = 允许；复查自己坏掉 = 不允许）。"""
        provider = self._policy_provider
        if provider is None:
            return True
        try:
            return bool(provider())
        except Exception:  # noqa: BLE001 - 读不到写能力就按没有能力处理（fail-closed）
            log.warning("写能力复查失败（按不允许处理）", exc_info=True)
            return False

    def _on_gone(self, pending: _Pending, reason: str) -> None:
        """条子在没有回答的情况下离开了页面（关窗/换页/被摘掉）：按不允许收口。"""
        self._finish(pending, False, pending.reason or str(reason) or "closed")
        self._forget_surface(pending)

    def _on_dismissed(self, pending: _Pending) -> None:
        strip = self._surfaces.get(pending.token)
        if strip is not None:
            try:
                strip.take_down(pending.reason or "closed")
            except Exception:  # noqa: BLE001 - 已经销毁/已摘掉
                pass
        self._forget_surface(pending)

    def _forget_surface(self, pending: _Pending) -> None:
        """只摘"当前展示"这一格；登记本身由条子的 `destroyed` 摘（GUI 线程）。"""
        if self._surface_token == pending.token:
            self._surface_token = ""

    # ---- 内部 ------------------------------------------------------------

    @staticmethod
    def _finish(pending: _Pending, allow: bool, reason: str) -> None:
        """结算一次提问（幂等）：先落答案与原因，再放等待方。"""
        pending.reason = pending.reason or str(reason)
        if not pending.done.is_set():
            pending.answer = bool(allow)
            pending.done.set()
