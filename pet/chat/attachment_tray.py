# -*- coding: utf-8 -*-
"""附件托盘：聊天窗与助手面板**共用的那一份**附件控件与发送侧取材。

为什么单独一个模块（4.5.0 助手补齐拖放/粘贴时抽出）：附件这件事有三处语义必须
只有一份实现，否则两个窗口迟早各说一套——

1. **输入框入口**（`AttachmentTextEdit`）：拖本地文件、Ctrl+V 粘图/粘文件、拖内存图。
   内存图先落成临时 PNG 再走统一校验（"附件链只认路径"这条不变量不变）；纯文本的
   长文本折叠在父类 `PasteFoldTextEdit`（`pet/chat/paste_fold.py`），这里不重复实现。
2. **托盘与芯片**（`AttachmentTray` / `AttachmentChip`）：图标 + 文件名 + 类型标签 +
   大小 + 可移除（2026-11-11 D3.3：类型标签说人话、删除位可常显，见 `AttachmentChip`）。
   移除只从列表里去掉，**磁盘上的原文件绝不动**（只回收我们自己落的剪贴板临时文件）。
   名字有一份**认得出谁是谁**的下限（扩展名 + `副本(2)` 这类尾缀必须活在屏上），装不下
   时这一行**横向滚动**而不是继续压名字（2026-11-17 H0-W39，见 `AttachmentTray`）——
   滚动条住在托盘自己的高度里，托盘绝不向宿主多要一个像素宽（那会把发送按钮挤出去）；
3. **发送侧取材**（`attachment_prompt` / `image_payloads`）：文本读进上下文（受
   `pet/chat/attachments.py` 的 `MAX_TEXT_TOTAL_CHARS` 约束，超预算截断并说明），
   图片走既有的 `image_url` data-URI 段（vision 通道），单张超限**明确提示**而不
   静默跳过。上限常量只有 `attachments.py` 一份，这里只消费。

本模块不碰窗口装配、不碰发送流程：谁用它谁决定提示怎么显示（托盘只发 `notice`
信号）与什么时候清空（发送成功后由宿主 `clear_attachments()`）。

**import 纪律（2026-10-30，助手启动卡顿第一刀）**：图标画笔
（`context_menus.icons`）改成函数内延迟 import。此前它在模块顶层，于是
`import pet.chat.attachment_tray` 会连带执行 `pet.context_menus` 包的
`__init__` → `modern` → `registry` → `fun_entry` → `features`，助手面板的
启动 import 链白付 147.8 ms 只为画几个 16px 线稿图标（实测见
`docs/PR-REPORT-STARTUP-IMPORT-2026-10-30.md`）。托盘/芯片/输入框的行为不变，
只有"什么时候加载画笔"变了。
"""

from __future__ import annotations

import base64
import mimetypes
import re
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QImageReader, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .attachments import (
    MAX_IMAGE_BYTES,
    MAX_TEXT_TOTAL_CHARS,
    AttachmentContentError,
    attachment_file_size,
    attachment_is_archive,
    attachment_is_docx,
    attachment_is_document,
    attachment_is_image,
    attachment_is_text,
    attachment_kind_label,
    discard_clipboard_cache,
    extract_archive_text,
    extract_docx_text,
    extract_document_text,
    format_file_size,
    is_clipboard_cache_file,
    looks_like_real_text,
    mime_to_image,
    read_text_attachment,
    save_clipboard_image,
    validate_attachment_additions,
)

from .. import video_input as video_mod
from .paste_fold import PasteFoldTextEdit


def _truncation_note(path: Path, content: str) -> str:
    """截断那一句必须**带上数字**：多大、带了多少。

    只说"已截断"用户没法判断该不该换个方式发（旧文案就是这么含糊）；把文件大小与
    实际带入的字符数写出来，他才知道要不要把文件拆开、或者只要其中一段。
    """
    return (f"\n（已截断：这份文件 {format_file_size(attachment_file_size(path))}，"
            f"只带入了前 {len(content):,} 个字符；其余没有进上下文）")


def _vector_widget_icon(parent, icon_name: str, size: int):
    """共享矢量线稿图标；**函数内** import 画笔（见模块头的 import 纪律）。

    `context_menus.icons` 只在真的要画图标时才加载，import 成本落在第一次构造
    托盘/按钮上，而不是"任何模块 import 本文件"的那一次。
    """
    from ..context_menus.icons import vector_widget_icon

    return vector_widget_icon(parent, icon_name, size)


def tool_button(
    parent, object_name: str, icon_name: str, tooltip: str, dark: bool = False
) -> QToolButton:
    """小图标按钮（共享矢量线稿；`dark=True` = 深底上的浅色图标）。"""
    button = QToolButton(parent)
    button.setObjectName(object_name)
    if dark:
        button.setProperty("modernDark", True)  # 深色/强调色底 → 浅色图标
    button.setIcon(_vector_widget_icon(button, icon_name, 16))
    button.setToolTip(tooltip)
    button.setAccessibleName(tooltip)
    return button


def paths_from_mime(mime) -> list[str]:
    """拖放/粘贴的 mime → 本地路径列表（内存图先落成临时 PNG）。

    本地文件优先；没有本地文件时才看位图（浏览器里直接拖图没有本地 URL）。
    两者都没有（网页链接、纯文本）返回空——调用方按"这不是附件"处理，不硬造。
    """
    if mime is None:
        return []
    if mime.hasUrls():
        paths = [url.toLocalFile() for url in mime.urls()
                 if url.isLocalFile() and url.toLocalFile()]
        if paths:
            return paths
    if mime.hasImage():
        path = save_clipboard_image(mime_to_image(mime))
        if path is not None:
            return [str(path)]
    return []


class AttachmentTextEdit(PasteFoldTextEdit):
    """输入框：文本编辑 + 附件入口 + 长文本粘贴折叠。

    三条进附件的路（2026-10-14 实机反馈补齐后两条）：

    - 拖拽本地文件（一直以来的）；
    - **Ctrl+V 粘贴**：剪贴板里的图（截图工具/复制图片）优先于文本——截图工具
      常同时塞一段占位文本，按文本粘就把图丢了；复制的本地文件同样进附件；
    - **拖拽内存图**（浏览器里直接拖图，没有本地 URL）：与粘贴同一条落盘路。

    内存图没有路径，先落成临时 PNG 再走统一的附件校验——"附件链只认路径"
    这一件事不变。

    纯文本粘贴里"图/文件都不沾"的那一条（`super()` 那一支）现在会经过
    `PasteFoldTextEdit.insertFromMimeData`：超过 `PASTE_FOLD_CHARS` 的字折成一行
    `已粘贴 12,345 字 · 点击展开`，原文随内联对象保存，`toPlainText()` 照旧给全文
    （`pet/chat/paste_fold.py`）。图片与文件这两条入口一位没动。
    """

    files_dropped = Signal(list)
    #: 拖入/离开/投放（直接拖到输入框时父面板也要有可投放反馈）
    drop_active = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    def insertFromMimeData(self, source) -> None:  # noqa: N802 (Qt 命名)
        if source.hasImage():
            # 有图不一定取图：Office 复制单元格/段落时剪贴板同时带真文本+位图渲染，
            # 一律取图会把"粘文字"变成"粘截图"（盲审 M4）。只在文本是空或
            # 文件名占位（截图工具常附带的 "xxx.png" 这类）时才让图赢。
            text = source.text().strip() if source.hasText() else ""
            if not looks_like_real_text(text):
                path = save_clipboard_image(mime_to_image(source))
                if path is not None:
                    self.files_dropped.emit([str(path)])
                    return
        if source.hasUrls():
            paths = [url.toLocalFile() for url in source.urls() if url.isLocalFile()]
            if paths:
                self.files_dropped.emit(paths)
                return
        super().insertFromMimeData(source)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        mime = event.mimeData()
        if mime.hasImage() or (mime.hasUrls() and any(url.isLocalFile() for url in mime.urls())):
            self.drop_active.emit(True)
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self.drop_active.emit(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        self.drop_active.emit(False)
        mime = event.mimeData()
        if mime.hasUrls():
            paths = [url.toLocalFile() for url in mime.urls() if url.isLocalFile()]
            if paths:
                self.files_dropped.emit(paths)
                event.acceptProposedAction()
                return
        if mime.hasImage():
            path = save_clipboard_image(mime_to_image(mime))
            if path is not None:
                self.files_dropped.emit([str(path)])
                event.acceptProposedAction()
                return
        super().dropEvent(event)


#: 名字里"这是哪一份"的那段尾缀：`副本` / `副本(2)` / Windows 另存的 `- 副本`，
#: 以及浏览器/资源管理器重名时补的 `(2)`。它紧挨着扩展名，是区分两份同名文件的唯一线索。
_COPY_MARKER_RE = re.compile(
    r"[ \t_-]*副本[ \t]*(?:[（(][ \t]*\d+[ \t]*[)）])?$|[（(][ \t]*\d+[ \t]*[)）]$")


def name_tail(name: str) -> str:
    """名字里**必须活在屏上**的那一段：扩展名 + `副本(2)` 这类区分尾缀。

    空串 = 这个名字没有可保护的尾缀（没有扩展名也没有重名标记），交给中段省略即可。
    """
    suffix = Path(name).suffix
    stem = name[: len(name) - len(suffix)] if suffix else name
    match = _COPY_MARKER_RE.search(stem)
    return (match.group(0).strip() if match else "") + suffix


class _ElidedNameLabel(QLabel):
    """文件名一行到底：全文留在标签里，画出来的是**中段省略**的那一份。

    为什么必须有这个类（2026-11-14 D4.5-C3 UI 评审 P4）：`QLabel` 不会省略，它直接裁。
    6 份附件挤在一条不换行的托盘里时，屏上是 `2026…` / `附件…`×3 这种"看起来就像文件
    真名"的碎片（实测名字只剩 31px），而 `setMaximumWidth(150)` 只给了上限、没有下限，
    于是用户只能靠悬停 tooltip 一份份认。

    省略只许吃中间：扩展名与 `副本(2)` 这类**区分尾缀**正是"哪一份"的唯一线索，它们要
    活在屏上（所以绝不能用 `ElideRight` 把尾巴连着扩展名一起裁掉）。

    但 Qt 的 `ElideMiddle` 是**按像素对半分**的，它并不认识"尾缀"：2026-11-17（H0-W39）
    实测 `报告 副本(2).txt` 与 `报告 副本(3).txt` 在 96px 处都被画成 `报告 副本…).txt`
    —— `2`/`3` 先被吃掉，两份附件在屏上一模一样。所以省略不再整段外包给它：头由
    `ElideRight` 省略，尾缀（`name_tail`）整段照抄，窄处画成 `报告 …副本(2).txt`。
    """

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(parent)
        self._full_text = str(text)
        self._tail = name_tail(self._full_text)
        self._ellipsis = "…"
        super().setText(self._full_text)

    def full_text(self) -> str:
        """没被省略的那份名字（tooltip / 断言用）。"""
        return self._full_text

    def readable_width(self) -> int:
        """保住尾缀的最小宽度：`…` + 整段尾缀（不另设像素常量，按本控件字体实测）。

        为什么多量一个省略号：`_elided` 在挤压时画的是 `…` + 尾缀，头部那枚省略号也要
        真占地方；只量 `…`+尾缀的话刚好差一枚省略号的宽，Qt 就会为了放它而反吃尾缀。
        """
        if not self._tail:
            return 0
        return self.fontMetrics().horizontalAdvance(
            self._ellipsis * 2 + self._tail)

    def natural_width(self) -> int:
        """画**全名**要的宽（上限是 chip 的事，这里只报数）。"""
        return self.fontMetrics().horizontalAdvance(self._full_text)

    def sizeHint(self):  # noqa: N802 (Qt 命名)
        """尺寸只由**全文**决定。

        上屏的是省略版：拿它当 sizeHint 会让布局每轮再压一点（省略 → 更短 → 更小的
        hint → 更短的省略），名字会一路缩到看不见。
        """
        metrics = self.fontMetrics()
        width = metrics.horizontalAdvance(self._full_text)
        cap = self.maximumWidth()
        if 0 <= cap < width:
            width = cap
        return QSize(width, max(metrics.height(), super().sizeHint().height()))

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self) -> None:
        super().setText(self._elided(max(0, self.contentsRect().width())))

    def _elided(self, width: int) -> str:
        """`width` 这份宽度下该画的文本（尾缀整段保留，只吃掉中间）。"""
        metrics = self.fontMetrics()
        full = self._full_text
        if width <= 0:
            return self._ellipsis if full else ""
        if metrics.horizontalAdvance(full) <= width:
            return full
        tail = self._tail
        if not tail:
            return metrics.elidedText(full, Qt.TextElideMode.ElideMiddle, width)
        head = full[: len(full) - len(tail)]
        budget = width - metrics.horizontalAdvance(self._ellipsis + tail)
        if budget <= 0:
            # 连「省略号 + 尾缀」都放不下（托盘的下限本该挡住这一档，这里是独立使用时的
            # 退路）：从左省略尾缀本身，至少扩展名还在。
            return metrics.elidedText(tail, Qt.TextElideMode.ElideLeft, width)
        return metrics.elidedText(head, Qt.TextElideMode.ElideRight, budget) + tail


class AttachmentChip(QFrame):
    """一枚附件：预览 + 文件名 + 类型/大小 + 移除位。

    2026-11-11 D3.3（评审第一条：误拖一张只能关窗重来）：两处改动。

    1. **移除位可以常显**。`always_show_remove=True` 时那枚移除位是卡片上的固定位置，
       不随鼠标进出消失；`False` 仍是"悬停才出现"。**两个产品入口都传 `True`**
       （2026-11-18 B5：聊天窗与助手面板同一个值，`tests/test_assistant_attachments.py`
       的 `test_the_chat_and_assistant_entries_pass_the_same_always_show_remove` 钉着它），
       所以 `False` 那一支今天只有测试里显式构造才走得到。移除只从列表里去掉，磁盘上的
       原文件不动（本模块的老纪律）。
    2. **元信息说人话**。旧版 `PY · 40 B` 是"后缀 · 字节数"，后缀在文件名里已经写着了；
       现在类型标签写中文类别（`attachment_kind_label`），第二行只留大小。
    """

    remove_requested = Signal(str)

    #: 名字的下限宽 ≈ 8 个中文字。低于这个宽度就只剩两三个字，只能靠 tooltip 认人。
    #: 它**不是**无条件生效的：见 `set_name_floor`。
    MIN_NAME_WIDTH = 96
    #: 名字的最大宽（px）：再长的名字也只占这么宽，多出来的交给省略号。低于
    #: `readable_width()` 时以能保住尾缀的那份为准（`set_name_floor` 里抬起来）。
    MAX_NAME_WIDTH = 150

    def __init__(self, path: Path, parent=None, *, always_show_remove: bool = False):
        super().__init__(parent)
        self.path = Path(path).resolve()
        self.setObjectName("attachment-chip")
        self.setToolTip(str(self.path))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 5, 4)
        layout.setSpacing(6)

        self.preview = QLabel(self)
        self.preview.setObjectName("attachment-preview")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setFixedSize(34, 34)
        # 用 QImageReader 限定解码尺寸（34px 预览），避免 10MB 级大图
        # 整图解码进内存只为显示 34×34 缩略图
        reader = QImageReader(str(self.path))
        reader.setAutoTransform(True)
        reader.setScaledSize(self.preview.size())
        image = reader.read()
        if not image.isNull():
            self.preview.setPixmap(
                QPixmap.fromImage(image).scaled(
                    self.preview.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        else:
            icon_name = "file" if (
                attachment_is_text(self.path) or attachment_is_docx(self.path)
                or attachment_is_document(self.path)) else "attach"
            self.preview.setPixmap(
                _vector_widget_icon(self.preview, icon_name, 18).pixmap(22, 22))
        layout.addWidget(self.preview)

        labels = QVBoxLayout()
        labels.setContentsMargins(0, 0, 0, 0)
        labels.setSpacing(1)
        self.name_label = _ElidedNameLabel(self.path.name, self)
        self.name_label.setObjectName("attachment-name")
        self.name_label.setMaximumWidth(self.MAX_NAME_WIDTH)
        labels.addWidget(self.name_label)
        meta = QHBoxLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(5)
        self.type_label = QLabel(attachment_kind_label(self.path), self)
        self.type_label.setObjectName("attachment-type")
        meta.addWidget(self.type_label, 0, Qt.AlignmentFlag.AlignVCenter)
        try:
            size = self.path.stat().st_size
        except OSError:
            size = 0
        self.meta_label = QLabel(format_file_size(size), self)
        self.meta_label.setObjectName("attachment-meta")
        meta.addWidget(self.meta_label, 0, Qt.AlignmentFlag.AlignVCenter)
        meta.addStretch(1)
        labels.addLayout(meta)
        layout.addLayout(labels, 1)

        # 常显的删除位用浅色细叉（深底徽章在文件卡上像一枚角标，不像"点这里删掉"）
        self.remove_button = tool_button(
            self, "attachment-remove-button", "remove", "移除附件",
            dark=not always_show_remove)
        self.remove_button.setFixedSize(20, 20)
        self.remove_button.clicked.connect(
            lambda: self.remove_requested.emit(str(self.path)))
        self._always_show_remove = bool(always_show_remove)
        self.remove_button.setVisible(self._always_show_remove)
        layout.addWidget(self.remove_button, 0, Qt.AlignmentFlag.AlignVCenter)

    # ------------------------------------------------------------ 名字下限
    def set_name_floor(self, show_full: bool = False) -> None:
        """给名字钉一个**认得出来**的下限：`MIN_NAME_WIDTH` 与 `readable_width()` 取大者。

        为什么不再按托盘宽度分摊预算（2026-11-17 H0-W39）：预算的意义本来是"别越界"，而
        越界现在由托盘的横向滚动兜底（装不下就滚，滚动条住在托盘自己的高度里）。分摊只会
        把名字压到 `….txt`（头全没了）、甚至把 `副本(2)` 与 `副本(3)` 压成同一段文字；
        那比"多滚一下"糟得多。

        `show_full=True` 用在"这一行反正要滚动"的场合：既然已经滚了，就别再省那几十像素，
        让每份都画出全名（滚着看全名，比谁都认不出强）。
        """
        floor = max(self.name_label.readable_width(), self.MIN_NAME_WIDTH)
        if show_full:
            floor = max(floor, min(self.name_label.natural_width(), self.MAX_NAME_WIDTH))
        self.name_label.setMinimumWidth(floor)
        # 长名字的尾缀可能比 MAX_NAME_WIDTH 还宽：上限让位给"认得出来"。
        self.name_label.setMaximumWidth(max(self.MAX_NAME_WIDTH, floor))

    def enterEvent(self, event) -> None:  # noqa: N802
        self.remove_button.show()
        if event is not None:
            super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        # 常显的删除位不跟着鼠标消失：它在这张卡上是**固定位置**，不是悬停菜单。
        if not self._always_show_remove:
            self.remove_button.hide()
        if event is not None:
            super().leaveEvent(event)



def _unreceived_names(candidates, accepted, known) -> list[str]:
    """候选里**没进附件列表**的那些（说人话的文件名）。判据只有路径，不重新扫盘。

    三类不算"没被接收"：已经被接收的、本来就挂在列表里的（重复拖同一份）、以及目录
    整体（展开成文件是另一条路，它的原因由那条路自己说）。反过来，**找不到的路径**算
    ——用户确实递了它，而它没进列表。
    """
    from .attachment_sources import normalize_input_path

    accepted_set = {Path(path) for path in accepted or ()}
    known_set = {Path(path) for path in known or ()}
    names: list[str] = []
    for value in candidates or ():
        path, problem = normalize_input_path(value)
        if path is None:
            if problem:
                name = Path(str(value)).name or str(value)
                if name not in names:
                    names.append(name)
            continue
        if path in accepted_set or path in known_set:
            continue
        try:
            if path.is_dir():
                continue
        except OSError:
            pass
        if path.name not in names:
            names.append(path.name)
    return names


class AttachmentTray(QFrame):
    """输入区上方的附件条：持有路径列表、芯片、以及发送侧的取材口。

    两个信号：

    - `notice(str)`：超限/不支持等**要用户看见**的原因（宿主决定怎么显示）；
    - `changed()`：附件集合变了（宿主据此重算"能不能发"）。

    抠住的一条纪律：路径列表是**唯一真值**，芯片只是它的投影（`refresh()` 重建）。

    结构（2026-11-17 H0-W39）：芯片排在一行里，这一行住进一个只开横向滚动条的
    `QScrollArea`。所以"名字认得出谁是谁"这件事由**滚动**兜底，而不是由继续压名字兜底：

    - 名字的下限不低于 `_ElidedNameLabel.readable_width()`（扩展名 + `副本(2)` 要活着）；
    - 装不下时出现横向滚动条，滚动条占的是托盘**自己的高度**（44 → 58），
      托盘宽度永远只取宿主给的那份 ⇒ 上游那一行的发送按钮不会被挤出去；
    - `attachment_layout` 仍是"芯片往哪儿加"的那一个布局对象（宿主 `chat/widgets.py`
      一直拿着它），只是现在挂在内层 `strip` 上。
    """

    notice = Signal(str)
    changed = Signal()

    def __init__(self, parent: QWidget | None = None, *, object_name: str = "attachment-strip",
                 always_show_remove: bool = False):
        super().__init__(parent)
        self.setObjectName(object_name)
        # 高度贴着自己那一行（44 / 需要滚动时 58）：多出来的竖直空间不该由附件条吸收，
        # 否则芯片会在条里上下漂、滚动条也跟着离开底边。
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        #: 芯片上的移除位是不是常显。**两个产品入口传的都是 True**（助手面板 = 文件卡，
        #: 聊天窗 = 2026-11-18 B5 起同一套；`False` 只剩测试里显式构造的那条路），
        #: 守卫是 `test_the_chat_and_assistant_entries_pass_the_same_always_show_remove`。
        self.always_show_remove = bool(always_show_remove)
        self.attachment_paths: list[Path] = []
        # 芯片一行排开，装不下就**横向滚动**（2026-11-17 H0-W39）。为什么不是"继续压名字"：
        # 名字压到认不出谁是谁（`报告 副本(2).txt` 与 `副本(3)` 画成同一段文字）比装不下更糟；
        # 为什么不是"让托盘跟着长宽"：那会把它上游的整行（发送按钮那一行）一起撑宽，按钮直接
        # 掉出视口。所以滚动条住在托盘自己的高度里，托盘宽度永远只取宿主给的那份。
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName(f"{object_name}-scroll")
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # 宽度一律听宿主的：Ignored 让托盘的 minimumSizeHint 不跟着芯片总宽涨
        self.scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.scroll.viewport().setAutoFillBackground(False)
        self.strip = QWidget(self.scroll)
        self.strip.setObjectName(f"{object_name}-row")
        self.strip.setAutoFillBackground(False)
        self.attachment_layout = QHBoxLayout(self.strip)
        self.attachment_layout.setContentsMargins(0, 0, 0, 2)
        self.attachment_layout.setSpacing(5)
        self.scroll.setWidget(self.strip)
        outer.addWidget(self.scroll)
        # 被拒项的一行说明（2026-11-17 H0-W61）：被拒的那一份不许就这么消失。宿主那条
        # `notice` 提示是它自己的事（聊天窗 5 秒就收），托盘这里留一行**常显的事实**：
        # "N 个附件没有被接收：file10.txt、file11.txt"。宽度仍旧只取宿主给的那份
        # （横向 `Ignored` + 自己按像素省略 + 全文进 tooltip），所以它不会把发送按钮挤出去。
        self.rejected_note = QLabel("", self)
        self.rejected_note.setObjectName(f"{object_name}-rejected")
        self.rejected_note.setTextFormat(Qt.TextFormat.PlainText)
        self.rejected_note.setWordWrap(False)
        self.rejected_note.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.rejected_note.hide()
        outer.addWidget(self.rejected_note)
        #: 说明行的**全文**（屏上那份按托盘宽省略；空串 = 没有项被拒）
        self._rejected_note_text = ""
        #: 宿主注入的「图片能不能收」判定（台账 F2）。值是**可调用**，返回一个
        #: `images_allowed` / `refusal_notice(n)` / `accepted_notice(n)` 三件齐备的对象
        #: （`pet.assistant.harness_attachments.ImagePickGate`）；`None` = 不限制（聊天窗
        #: 就是这一档，行为与改动前一位不变）。做成可调用而不是快照：模型随时能改，
        #: 判定必须发生在"用户真的递过来"的那一刻。
        self.image_gate = None
        self._height_syncing = False
        self.hide()

    # ------------------------------------------------------------ 输入框接线
    def bind_input(self, edit: AttachmentTextEdit) -> None:
        """把 `AttachmentTextEdit` 的拖放/粘贴入口接到本托盘。"""
        edit.files_dropped.connect(self.add_attachments)

    # ------------------------------------------------------------ 集合变更
    def add_attachments(self, paths, *, user_initiated: bool = True) -> list[Path]:
        """校验并追加；返回真正被接收的路径（被拒的在 `notice` 里说原因）。

        2026-11-17 H0-W61：被拒的那几份除了 `notice`（宿主怎么显示是宿主的事），托盘
        自己还要留一行"没被接收"的说明——只发个信号的话，聊天窗那条提示 5 秒就没了，
        屏上最后只剩"都收下了"的样子。

        台账 F2：宿主注入了 `image_gate` 且这个模型声明了「不能看图」时，图片这一档
        **当场退回**（拖放/粘贴/「所有文件」三条入口一视同仁），原因与下一步一起进
        `notice` 与托盘那行说明。`user_initiated=False` 是宿主自己在**恢复**已经挂过的
        附件（草稿回填、派发失败保留输入）——那不是"用户又选了一遍"，这一刻的能力判定
        不该把用户已有的东西退回去。
        """
        candidates = list(paths or ())
        gate = self._image_gate()
        refusing = gate is not None and user_initiated and not gate.images_allowed
        refused = [item for item in candidates if attachment_is_image(Path(item))] if refusing else []
        # 视频（G6）：本版 Harness 没有视频面，所以**永远**不收——但理由按这条模型的
        # 「视频输入」三态说（`pet/video_input.py`）。挂在同一个注入点（`image_gate`）
        # 上，是因为宿主那一行（`panel.py`）没有余量再写第二个注入。
        video_gate = video_mod.video_pick_gate()
        if gate is not None and user_initiated:
            video_gate = getattr(gate, "video", None) or video_gate
        if not user_initiated:
            video_gate = None
        videos = [item for item in candidates if video_mod.attachment_is_video(Path(item))] \
            if video_gate is not None else []
        known = list(self.attachment_paths)
        new_paths, warnings = validate_attachment_additions(
            known, [item for item in candidates if item not in refused
                    and item not in videos])
        if new_paths:
            self.attachment_paths.extend(new_paths)
        if refused:
            for item in refused:
                if is_clipboard_cache_file(Path(item)):
                    discard_clipboard_cache(Path(item))
            warnings.append(gate.refusal_notice(len(refused)))
        if videos:
            for item in videos:
                if is_clipboard_cache_file(Path(item)):
                    discard_clipboard_cache(Path(item))
            warnings.append(video_gate.refusal_notice(
                [Path(item).name for item in videos]))
        self._set_rejected_note(candidates, new_paths, known, warnings)
        if new_paths:
            self.refresh()
            self.changed.emit()
        images_here = sum(1 for item in new_paths if attachment_is_image(item))
        caveat = gate.accepted_notice(images_here) if gate is not None else ""
        if warnings or caveat:
            self.notice.emit("；".join([*warnings, *([caveat] if caveat else [])]))
        return new_paths

    def _image_gate(self):
        """这一刻的图片判定（宿主给的是**可调用**；`None` = 不限制，聊天窗就是这一档）。"""
        provider = self.image_gate
        return provider() if callable(provider) else provider

    def remove_attachment(self, path) -> None:
        target = Path(path)
        self.attachment_paths = [item for item in self.attachment_paths if item != target]
        discard_clipboard_cache(target)
        self.refresh()
        self.changed.emit()

    def clear_attachments(self) -> None:
        """清空（发送成功/换会话）：只回收我们自己的剪贴板临时文件。"""
        for path in self.attachment_paths:
            discard_clipboard_cache(path)
        self.attachment_paths.clear()
        self._set_rejected_note([], [], [])
        self.refresh()
        self.changed.emit()

    def refresh(self) -> None:
        while self.attachment_layout.count():
            item = self.attachment_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for path in self.attachment_paths:
            chip = AttachmentChip(
                path, self, always_show_remove=self.always_show_remove)
            chip.remove_requested.connect(lambda value: self.remove_attachment(Path(value)))
            self.attachment_layout.addWidget(chip)
            # `addWidget()` 只是把芯片过继给 `strip`（`setParent()` 会把它变回隐藏），
            # 而 Qt 重新 show 它是**延迟到下一轮事件循环**的（`_q_showIfNotHidden`）。
            # 布局会跳过隐藏项（`QWidgetItem.isEmpty()`）⇒ 在这一轮里量"这一行多高/多宽"
            # 只看得到内边距，2px 就是这么来的（2026-11-17 H0-W61）。所以显式 show：
            # 芯片一挂上去就该是可量的、可数的那一份。
            chip.show()
        self.attachment_layout.addStretch(1)
        self.setVisible(bool(self.attachment_paths))
        self.apply_name_floor()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(event)
        self.apply_name_floor()
        self._elide_rejected_note()

    def apply_name_floor(self) -> None:
        """给每份 chip 钉名字下限（细则见 `AttachmentChip.set_name_floor`）。"""
        chips = self._chips()
        for chip in chips:
            chip.set_name_floor()
        # 「反正要滚」时不必再省名字：整行滚着看全名，比谁都认不出强（下限已由上面钉住，
        # 所以这一步只会让名字变宽，不会让两份长成同一段文字）。
        if chips:
            self.attachment_layout.activate()
            if self._strip_min_width(chips) > self._row_width():
                for chip in chips:
                    chip.set_name_floor(show_full=True)
        self._sync_strip_height()

    def _chips(self) -> list:
        items = (self.attachment_layout.itemAt(index).widget()
                 for index in range(self.attachment_layout.count()))
        return [item for item in items if isinstance(item, AttachmentChip)]

    def _strip_min_width(self, chips) -> int:
        """这一行至少要多宽（每份 chip 的最小宽 + 间距 + 布局内边距）。"""
        margins = self.attachment_layout.contentsMargins()
        return (sum(chip.minimumSizeHint().width() for chip in chips)
                + self.attachment_layout.spacing() * max(0, len(chips) - 1)
                + margins.left() + margins.right())

    def _row_width(self) -> int:
        """这一行能用的宽 = 托盘自己的宽。

        为什么不读 `self.scroll.viewport().width()`：`resizeEvent` 里子布局还没走到新
        几何，读到的是**上一轮**的宽（第一版就这么把滚动判定算错，滚动条于是永远开着）。
        横向条只吃高度、纵向条关掉、边框 NoFrame，所以视口宽就等于托盘宽。
        """
        return max(0, self.width() - self.scroll.frameWidth() * 2)

    def _row_height(self) -> int:
        """这一行芯片自己要的高度（px）：**与芯片显隐无关**的那一份。

        为什么不只读 `self.strip.sizeHint()`：`QBoxLayout.sizeHint()` 会**跳过隐藏项**
        （`QWidgetItem.isEmpty()`）。芯片在过继/重建的那一瞬间正是隐藏的，那时
        `sizeHint()` 只剩布局内边距（`(0, 0, 0, 2)` 的 2px），拿它当行高就等于把整行
        附件藏起来（2026-11-17 H0-W61 的塌陷就是这个数）。芯片自己的 `sizeHint()` 不
        受显隐影响，所以取两者的大者——谁都不许把"有一行芯片"算成 2px。
        """
        row = self.strip.sizeHint().height()
        chips = self._chips()
        if not chips:
            return row
        margins = self.attachment_layout.contentsMargins()
        chip_height = max(chip.sizeHint().height() for chip in chips)
        return max(row, chip_height + margins.top() + margins.bottom())

    def _sync_strip_height(self) -> None:
        """按"这一行到底要不要横向滚动"给出托盘高度（滚动条不许压到芯片）。"""
        if self._height_syncing:
            return
        self._height_syncing = True
        try:
            self.attachment_layout.activate()
            row = self._row_height()
            if row <= 0:
                return
            # 判定与 `apply_name_floor()` 同一份判据（`_strip_min_width`，按芯片自己量）：
            # `strip.minimumSizeHint()` 同样会跳过隐藏项，芯片刚挂上来那一轮读到的是 0，
            # 于是"要不要滚动条"会被算成"不需要"，行高又差一根滚动条的高度。
            overflowing = self._strip_min_width(self._chips()) > self._row_width()
            height = row + (
                self.scroll.horizontalScrollBar().sizeHint().height() if overflowing else 0)
            if self.scroll.minimumHeight() != height:
                self.scroll.setFixedHeight(height)
        finally:
            self._height_syncing = False

    # ---------------------------------------------------- 被拒项的说明行
    def rejected_note_text(self) -> str:
        """被拒项的说明**全文**（空串 = 这一批没有项被拒）。"""
        return self._rejected_note_text

    def _set_rejected_note(self, candidates, accepted, known, warnings=()) -> None:
        """记下"这一批有几份没被接收"，并把人话留在托盘上；没有就收起这一行。

        判据只看路径：**候选里没进附件列表的那些**（已经挂着的重复项不算、目录整体不算
        ——前者本来就在列表里，后者的原因由展开那一路自己说）。数字它自己算得出，就不
        依赖 `warnings` 里混着的"收下但会截断"那类**不是拒绝**的说明。
        """
        names = _unreceived_names(candidates, accepted, known)
        if not names:
            self._rejected_note_text = ""
            self.rejected_note.setText("")
            self.rejected_note.setToolTip("")
            self.rejected_note.setAccessibleName("")
            self.rejected_note.hide()
            return
        shown = "、".join(names[:3]) + ("…" if len(names) > 3 else "")
        text = f"{len(names)} 个附件没有被接收：{shown}"
        self._rejected_note_text = text
        detail = "；".join(str(item) for item in warnings or () if str(item).strip())
        self.rejected_note.setToolTip(f"{text}\n{detail}" if detail else text)
        self.rejected_note.setAccessibleName(text)
        self._elide_rejected_note()
        self.rejected_note.show()

    def _elide_rejected_note(self) -> None:
        """说明行按托盘实际宽度省略（全文留在 tooltip/accessibleName 里）。"""
        text = self._rejected_note_text
        if not text:
            return
        width = self.width()
        if width <= 0:
            self.rejected_note.setText(text)
            return
        self.rejected_note.setText(self.rejected_note.fontMetrics().elidedText(
            text, Qt.TextElideMode.ElideRight, width))

    # ------------------------------------------------------------ 拖放入口
    def accepts_mime(self, mime) -> bool:
        """这份 mime 值不值得接（本地文件或位图）；窗口级拖入判定用它。"""
        if mime is None:
            return False
        if mime.hasUrls() and any(url.isLocalFile() and url.toLocalFile() for url in mime.urls()):
            return True
        return bool(mime.hasImage())

    def drop_mime(self, mime) -> bool:
        """处理一次拖放：返回是否"由我们处理了"（False = 交回给 Qt/宿主）。"""
        paths = paths_from_mime(mime)
        if not paths:
            return False
        self.add_attachments(paths)
        return True

    def validation_problems(self) -> list[str]:
        """发送前重新校验当前附件（文件被删/改坏/变大都在这里拦下）。

        **只把"这次过不了的附件"算问题**（2026-10-31）：告警里有一类是**已经在添加时
        告知过**、不阻断发送的（比如"这份日志很大，只带前 20 万字符，其余会截断"）。
        以前这里把 `warnings` 整个当问题返回，于是"收下 + 说明截断"的大文件会被这句话
        在发送口**再拒一次**，用户根本发不出去。现在的判据是重新校验后**有没有附件被
        拒**：有才把告警当作阻断原因，没有就一个都不报。

        判据本体在 `validation_problems_for`：助手面板把它整段交给 worker 跑（那里
        会真的读文本/解 `.docx`），本方法留给仍然在 GUI 线程上校验的调用方。
        """
        return validation_problems_for(self.attachment_paths)

    # ------------------------------------------------------------ 发送侧取材
    def send_snapshot(self) -> tuple:
        """**GUI 线程安全**的发送快照：只复制路径元组（不 stat、不打开任何文件）。

        4.5.0 P0-2：发送前的取材（读文本、解 ZIP/OOXML、PDF、图片 base64）统一在
        worker 线程上做（`prepare_send_payload`）。GUI 线程只拿这一份快照——它不碰
        磁盘，所以"用户按下发送的那一瞬间挂着的附件"能原样交给 worker，而界面不会
        为任何一次文件读取停住。
        """
        return send_snapshot(self.attachment_paths)

    def attachment_prompt(self, *, strict: bool = False) -> str:
        """文本/Word/表格/幻灯片/PDF 附件读进上下文（超预算截断并说明），图片只报一行表头。

        `strict=True` 时读取失败直接抛 `AttachmentContentError`，宿主必须终止发送
        并保留输入；默认仍是"把失败写进正文"，供既有聊天窗沿用。

        **截断不等于失败**：表格/幻灯片/PDF 的取材本身有字数与页数上界，撞上界时
        照常带上已取到的部分，并把"为什么只有这些"写进正文（`extract_document_text`）；
        只有"读不出来"（加密/扫描件/损坏）在严格模式下才终止发送。

        取材本体在 `attachment_prompt_for`（纯函数、可以在 worker 线程上调）。
        """
        return attachment_prompt_for(self.attachment_paths, strict=strict)

    def image_payloads(self, *, strict: bool = False) -> list[dict]:
        """图片附件 → 既有的 `image_url` 段（vision 通道）；超限明确提示。

        `strict=True` 时"图片被删/超限/读不出来"直接抛错，由宿主终止发送。
        超限提示由本方法在调用线程上发（`notice` 是界面信号，纯函数不发信号）。
        """
        payloads, notices = image_payloads_for(self.attachment_paths, strict=strict)
        for reason in notices:
            # 不再静默跳过：明确提示用户该图超限
            self.notice.emit(reason)
        return payloads



# ============================================================ 发送侧取材（纯函数）
# 4.5.0 P0-2：**所有**附件取材都在这几个纯函数里（不碰 Qt、不发信号、不读托盘状态），
# 所以它们可以在 worker 线程上跑、再把结果原样带回 GUI 线程。托盘方法只是它们的
# 委托层：聊天窗、助手面板、以及将来的任何宿主用的都是同一份判据与同一套上限。
#
# 这一节**不许**出现任何 Qt 符号（`QWidget` / `QPixmap` / `QImageReader` / `Signal` …）：
# `tests/test_assistant_p0_attachment_async.py` 对这几个函数的源码做静态检查，
# "跨线程建 Qt 对象"这条路因此不是靠自觉。
@dataclass(frozen=True)
class AttachmentSendPayload:
    """一次发送的附件取材结果（**纯数据**：可以跨线程传递，不带任何 Qt 对象）。

    ``problems`` 与 ``error`` 是两种不同的失败，文案沿用各自原来的出处：

    - ``problems``：发送前重新校验被拒（文件被删/改坏/变大）——旧实现里
      `validation_problems()` 那一路，多条用「；」连起来；
    - ``error``：取材本身失败（加密 PDF / 扫描件 / 损坏的 Word / 超预算）——旧实现里
      `attachment_prompt(strict=True)` 抛出的那句话。
    """

    prompt: str = ""
    images: tuple = ()
    problems: tuple = ()
    error: str = ""
    #: worker 上真实花掉的时间（秒）。性能证据用；GUI 线程不据此做任何判断。
    elapsed: float = 0.0
    #: 取材用的是哪一份路径快照（诊断用：能把"哪几个文件"对回用户的附件条）
    paths: tuple = ()

    @property
    def ok(self) -> bool:
        """这一次取材能不能直接拿去装配回合（没有阻断原因）。"""
        return not self.problems and not self.error


def send_snapshot(paths) -> tuple:
    """把附件路径列表复制成**发送快照**（GUI 线程安全：不 stat、不打开文件）。

    快照是刻意的：worker 拿到的是"用户按下发送那一刻的附件集合"，之后用户再往托盘里
    加/减文件都不会改变这一轮的内容。
    """
    return tuple(Path(path) for path in (paths or ()))


def validation_problems_for(paths) -> list[str]:
    """发送前的**重新校验**：→ 阻断原因列表（空 = 都还能用）。

    判据与 `validate_attachment_additions` 同一条：**只把"这次过不了的附件"算问题**。
    已经在添加时告知过的截断告警不阻断发送（"收下 + 说明截断"的大文件不该在发送口
    再被拒一次）。`.docx` 在这里会真的解一次 OOXML（缓存命中/未命中都可能），所以
    助手面板把它整段放进 worker。
    """
    snapshot = list(paths or ())
    if not snapshot:
        return []
    problems = [
        f"附件已不存在：{path.name}" for path in snapshot if not Path(path).is_file()
    ]
    existing = [path for path in snapshot if Path(path).is_file()]
    if existing:
        accepted, warnings = validate_attachment_additions([], existing)
        if len(accepted) != len(existing):
            problems.extend(warnings)
    return problems


def attachment_prompt_for(paths, *, strict: bool = False, on_progress=None) -> str:
    """文本/Word/表格/幻灯片/PDF 附件读进上下文（超预算截断并说明），图片只报一行表头。

    `strict=True` 时读取失败直接抛 `AttachmentContentError`，宿主必须终止发送并保留
    输入；默认仍是"把失败写进正文"，供既有聊天窗沿用。
    **截断不等于失败**：撞上字数/页数上界时照常带上已取到的部分，并把原因写进正文。

    `on_progress` 每**开始读一份**附件调用一次（可选，纯通知，不许在里面做判断）：宿主用
    它把"还在动"告诉那条等待的空闲阈值，免得读完了 9 份、正在读第 10 份时被当成卡死。
    """
    blocks = []
    text_budget = MAX_TEXT_TOTAL_CHARS
    for path in send_snapshot(paths):
        if on_progress is not None:
            # 一份一份地报"还在动"：读第 k 份的这段时间就是这个空闲阈值要覆盖的那一步。
            on_progress()
        header = f"附件：{path.name}（{mimetypes.guess_type(path.name)[0] or 'application/octet-stream'}）"
        if attachment_is_text(path):
            truncated = False
            if text_budget <= 0:
                # 预算已被前面的附件吃光：留文件名 + 一句实话（与文档/压缩包同口径）。
                blocks.append(
                    f"{header}\n（本次上下文的文本预算已经用尽，这份文件的正文"
                    "没有带进来；要它请单独发一次）")
                continue
            try:
                # 读 `预算+1`：刚好等于预算的文件不算截断，多一个字才算（与 Word 同口径）。
                raw, file_truncated = read_text_attachment(path, text_budget + 1)
            except AttachmentContentError as exc:
                if strict:
                    raise AttachmentContentError(f"读不了 {path.name}：{exc}") from exc
                # 读不出来也要说出来（"读取失败：原因"），不许静默空着
                content = f"[读取失败：{exc}]"
            else:
                truncated = file_truncated or len(raw) > text_budget
                if truncated and strict:
                    raise AttachmentContentError(
                        f"{path.name} 超过本次上下文预算，未发送")
                content = raw[:text_budget]
            if truncated:
                content += _truncation_note(path, content)
            text_budget = max(0, text_budget - len(content))
            blocks.append(f"{header}\n```\n{content}\n```")
        elif attachment_is_archive(path):
            if text_budget <= 0:
                blocks.append(
                    f"{header}\n（本次上下文的文本预算已经用尽，这份压缩包"
                    "没有带进来；要它请单独发一次）")
                continue
            try:
                content, _archive_truncated = extract_archive_text(path, text_budget)
            except AttachmentContentError as exc:
                if strict:
                    raise AttachmentContentError(f"读不了 {path.name}：{exc}") from exc
                content = f"[读取失败：{exc}]"
            text_budget = max(0, text_budget - len(content))
            blocks.append(f"{header}\n```\n{content}\n```")
        elif attachment_is_document(path):
            if text_budget <= 0:
                # 预算已被前面的附件吃光：留下文件名 + 一句实话，绝不静默消失。
                blocks.append(
                    f"{header}\n（本次上下文的文本预算已经用尽，这份文件的正文"
                    "没有带进来；要它请单独发一次）")
                continue
            try:
                content, _doc_truncated = extract_document_text(path, text_budget)
            except AttachmentContentError as exc:
                if strict:
                    raise AttachmentContentError(f"读不了 {path.name}：{exc}") from exc
                content = f"[读取失败：{exc}]"
            text_budget = max(0, text_budget - len(content))
            blocks.append(f"{header}\n```\n{content}\n```")
        elif attachment_is_docx(path):
            if text_budget <= 0:
                blocks.append(
                    f"{header}\n（本次上下文的文本预算已经用尽，这份 Word 的正文"
                    "没有带进来；要它请单独发一次）")
                continue
            try:
                # 固定用整份上限取，校验与发送才能命中同一份缓存。
                raw, docx_truncated = extract_docx_text(
                    path, MAX_TEXT_TOTAL_CHARS + 1)
            except AttachmentContentError as exc:
                if strict:
                    raise AttachmentContentError(f"读不了 {path.name}：{exc}") from exc
                content = f"[读取失败：{exc}]"
                truncated = False
            except OSError as exc:
                reason = exc.strerror or exc.__class__.__name__
                if strict:
                    raise AttachmentContentError(f"读不了 {path.name}：{reason}") from exc
                content = f"[读取失败：{reason}]"
                truncated = False
            else:
                truncated = docx_truncated or len(raw) > text_budget
                if truncated and strict:
                    raise AttachmentContentError(
                        f"{path.name} 超过本次上下文预算，未发送")
                content = raw[:text_budget]
            if truncated:
                content += _truncation_note(path, content)
            text_budget = max(0, text_budget - len(content))
            blocks.append(f"{header}\n```\n{content}\n```")
        else:
            blocks.append(header)
    return "\n\n".join(blocks)


def image_payloads_for(paths, *, strict: bool = False, on_progress=None) -> tuple[list[dict], list[str]]:
    """图片附件 → 既有的 `image_url` 段（vision 通道）。

    返回 `(payloads, notices)`：`notices` 是**非严格**模式下"该图超限，未包含在消息中"
    这类要给用户看的原因（纯函数不发信号，宿主自己决定怎么显示）。`strict=True` 时
    "图片被删/超限/读不出来"直接抛 `AttachmentContentError`，`notices` 恒为空。

    `on_progress` 与 `attachment_prompt_for` 同一条口径：每开始读一份就报一次"还在动"。
    """
    payloads = []
    notices = []
    for path in send_snapshot(paths):
        if on_progress is not None:
            on_progress()
        mime = mimetypes.guess_type(path.name)[0] or ""
        if not mime.startswith("image/"):
            continue
        try:
            size = path.stat().st_size
        except OSError as exc:
            if strict:
                raise AttachmentContentError(f"附件已不存在：{path.name}") from exc
            continue
        if size > MAX_IMAGE_BYTES:
            reason = f"图片 {path.name} 超过 10MB，未包含在消息中"
            if strict:
                raise AttachmentContentError(reason)
            notices.append(reason)
            continue
        try:
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        except OSError as exc:
            if strict:
                raise AttachmentContentError(f"读不了图片 {path.name}") from exc
            continue
        payloads.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
    return payloads, notices


def prepare_send_payload(paths, *, on_progress=None) -> AttachmentSendPayload:
    """发送侧取材**一次做完**（校验 + 文本/文档正文 + 图片 base64），返回纯数据。

    这是助手面板交给 worker 线程的唯一入口：GUI 线程拿一份 `send_snapshot` 进来，
    回来的是 `AttachmentSendPayload`（字符串 / 元组 / dict，没有任何 Qt 对象）。

    失败分两类、**都留在返回值里**（不抛）：`problems`（校验被拒）与 `error`（取材
    失败的一句话）。宿主按旧文案分别上屏，输入与附件不许因此丢掉。

    `on_progress` 是给等待方的"还在动"（见 `pet/prepare_wait.Progress`）：校验一次、
    正文每份一次、图片每份一次，都报。它不做判断，也不许抛。
    """
    started = time.perf_counter()
    snapshot = send_snapshot(paths)
    if on_progress is not None:
        on_progress()
    problems = validation_problems_for(snapshot)
    if problems:
        return AttachmentSendPayload(
            problems=tuple(problems), paths=snapshot,
            elapsed=time.perf_counter() - started)
    try:
        prompt = attachment_prompt_for(snapshot, strict=True, on_progress=on_progress)
        images, _notices = image_payloads_for(snapshot, strict=True, on_progress=on_progress)
    except AttachmentContentError as exc:
        return AttachmentSendPayload(
            error=str(exc), paths=snapshot, elapsed=time.perf_counter() - started)
    return AttachmentSendPayload(
        prompt=prompt, images=tuple(images), paths=snapshot,
        elapsed=time.perf_counter() - started)
