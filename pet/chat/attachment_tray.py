# -*- coding: utf-8 -*-
"""附件托盘：聊天窗与助手面板**共用的那一份**附件控件与发送侧取材。

为什么单独一个模块（4.5.0 助手补齐拖放/粘贴时抽出）：附件这件事有三处语义必须
只有一份实现，否则两个窗口迟早各说一套——

1. **输入框入口**（`AttachmentTextEdit`）：拖本地文件、Ctrl+V 粘图/粘文件、拖内存图。
   内存图先落成临时 PNG 再走统一校验（"附件链只认路径"这条不变量不变）；
2. **托盘与芯片**（`AttachmentTray` / `AttachmentChip`）：图标 + 文件名 + 大小 +
   可移除。移除只从列表里去掉，**磁盘上的原文件绝不动**（只回收我们自己落的
   剪贴板临时文件）；
3. **发送侧取材**（`attachment_prompt` / `image_payloads`）：文本读进上下文（受
   `pet/chat/attachments.py` 的 `MAX_TEXT_TOTAL_CHARS` 约束，超预算截断并说明），
   图片走既有的 `image_url` data-URI 段（vision 通道），单张超限**明确提示**而不
   静默跳过。上限常量只有 `attachments.py` 一份，这里只消费。

本模块不碰窗口装配、不碰发送流程：谁用它谁决定提示怎么显示（托盘只发 `notice`
信号）与什么时候清空（发送成功后由宿主 `clear_attachments()`）。
"""

from __future__ import annotations

import base64
import mimetypes
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QImageReader, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..context_menus.icons import vector_widget_icon
from .attachments import (
    MAX_IMAGE_BYTES,
    MAX_TEXT_TOTAL_CHARS,
    attachment_is_text,
    discard_clipboard_cache,
    looks_like_real_text,
    mime_to_image,
    save_clipboard_image,
    validate_attachment_additions,
)


def tool_button(
    parent, object_name: str, icon_name: str, tooltip: str, dark: bool = False
) -> QToolButton:
    """小图标按钮（共享矢量线稿；`dark=True` = 深底上的浅色图标）。"""
    button = QToolButton(parent)
    button.setObjectName(object_name)
    if dark:
        button.setProperty("modernDark", True)  # 深色/强调色底 → 浅色图标
    button.setIcon(vector_widget_icon(button, icon_name, 16))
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


class AttachmentTextEdit(QPlainTextEdit):
    """输入框：文本编辑 + 附件入口。

    三条进附件的路（2026-10-14 实机反馈补齐后两条）：

    - 拖拽本地文件（一直以来的）；
    - **Ctrl+V 粘贴**：剪贴板里的图（截图工具/复制图片）优先于文本——截图工具
      常同时塞一段占位文本，按文本粘就把图丢了；复制的本地文件同样进附件；
    - **拖拽内存图**（浏览器里直接拖图，没有本地 URL）：与粘贴同一条落盘路。

    内存图没有路径，先落成临时 PNG 再走统一的附件校验——"附件链只认路径"
    这一件事不变。
    """

    files_dropped = Signal(list)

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
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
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


class AttachmentChip(QFrame):
    """一枚附件：预览 + 文件名 + 类型/大小 + 悬停出现的移除键。"""

    remove_requested = Signal(str)

    def __init__(self, path: Path, parent=None):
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
            self.preview.setPixmap(vector_widget_icon(self.preview, "attach", 18).pixmap(22, 22))
        layout.addWidget(self.preview)

        labels = QVBoxLayout()
        labels.setContentsMargins(0, 0, 0, 0)
        labels.setSpacing(0)
        self.name_label = QLabel(self.path.name, self)
        self.name_label.setObjectName("attachment-name")
        self.name_label.setMaximumWidth(150)
        labels.addWidget(self.name_label)
        suffix = self.path.suffix.lstrip(".").upper() or "文件"
        try:
            size = self.path.stat().st_size
        except OSError:
            size = 0
        self.meta_label = QLabel(f"{suffix} · {size} B", self)
        self.meta_label.setObjectName("attachment-meta")
        labels.addWidget(self.meta_label)
        layout.addLayout(labels)

        self.remove_button = tool_button(
            self, "attachment-remove-button", "exit", "移除附件", dark=True)
        self.remove_button.setFixedSize(20, 20)
        self.remove_button.clicked.connect(lambda: self.remove_requested.emit(str(self.path)))
        self.remove_button.hide()
        layout.addWidget(self.remove_button, 0, Qt.AlignmentFlag.AlignTop)

    def enterEvent(self, event) -> None:  # noqa: N802
        self.remove_button.show()
        if event is not None:
            super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self.remove_button.hide()
        if event is not None:
            super().leaveEvent(event)


class AttachmentTray(QFrame):
    """输入区上方的附件条：持有路径列表、芯片、以及发送侧的取材口。

    两个信号：

    - `notice(str)`：超限/不支持等**要用户看见**的原因（宿主决定怎么显示）；
    - `changed()`：附件集合变了（宿主据此重算"能不能发"）。

    抠住的一条纪律：路径列表是**唯一真值**，芯片只是它的投影（`refresh()` 重建）。
    """

    notice = Signal(str)
    changed = Signal()

    def __init__(self, parent: QWidget | None = None, *, object_name: str = "attachment-strip"):
        super().__init__(parent)
        self.setObjectName(object_name)
        self.attachment_paths: list[Path] = []
        self.attachment_layout = QHBoxLayout(self)
        self.attachment_layout.setContentsMargins(0, 0, 0, 2)
        self.attachment_layout.setSpacing(5)
        self.hide()

    # ------------------------------------------------------------ 输入框接线
    def bind_input(self, edit: AttachmentTextEdit) -> None:
        """把 `AttachmentTextEdit` 的拖放/粘贴入口接到本托盘。"""
        edit.files_dropped.connect(self.add_attachments)

    # ------------------------------------------------------------ 集合变更
    def add_attachments(self, paths) -> list[Path]:
        """校验并追加；返回真正被接收的路径（被拒的在 `notice` 里说原因）。"""
        new_paths, warnings = validate_attachment_additions(self.attachment_paths, paths or [])
        if new_paths:
            self.attachment_paths.extend(new_paths)
            self.refresh()
            self.changed.emit()
        if warnings:
            self.notice.emit("；".join(warnings))
        return new_paths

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
        self.refresh()
        self.changed.emit()

    def refresh(self) -> None:
        while self.attachment_layout.count():
            item = self.attachment_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for path in self.attachment_paths:
            chip = AttachmentChip(path, self)
            chip.remove_requested.connect(lambda value: self.remove_attachment(Path(value)))
            self.attachment_layout.addWidget(chip)
        self.attachment_layout.addStretch(1)
        self.setVisible(bool(self.attachment_paths))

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

    # ------------------------------------------------------------ 发送侧取材
    def attachment_prompt(self) -> str:
        """文本附件读进上下文（超预算截断并说明），图片只报一行表头。"""
        blocks = []
        text_budget = MAX_TEXT_TOTAL_CHARS
        for path in self.attachment_paths:
            header = f"附件：{path.name}（{mimetypes.guess_type(path.name)[0] or 'application/octet-stream'}）"
            if attachment_is_text(path):
                try:
                    content = path.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    # 读完就没了/没权限也要说出来（"读取失败：原因"），不许静默空着
                    content = f"[读取失败：{exc.strerror or exc.__class__.__name__}]"
                if len(content) > text_budget:
                    content = content[:text_budget]
                text_budget = max(0, text_budget - len(content))
                blocks.append(f"{header}\n```\n{content}\n```")
            else:
                blocks.append(header)
        return "\n\n".join(blocks)

    def image_payloads(self) -> list[dict]:
        """图片附件 → 既有的 `image_url` 段（vision 通道）；超限明确提示。"""
        payloads = []
        for path in self.attachment_paths:
            mime = mimetypes.guess_type(path.name)[0] or ""
            if not mime.startswith("image/"):
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue  # 附件已删除
            if size > MAX_IMAGE_BYTES:
                # 不再静默跳过：明确提示用户该图超限
                self.notice.emit(f"图片 {path.name} 超过 10MB，未包含在消息中")
                continue
            try:
                encoded = base64.b64encode(path.read_bytes()).decode("ascii")
            except OSError:
                continue
            payloads.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
        return payloads
