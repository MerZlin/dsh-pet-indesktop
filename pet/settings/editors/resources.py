# -*- coding: utf-8 -*-
"""资源类编辑器：路径选择、目录内图片预览抽屉、点击音效包选择。

三者共用「选一条资源路径」的交互（文本框 + 原生选择框），只由设置页装配，不持有配置
读写——写盘仍由调用方负责。
"""
from __future__ import annotations

from pathlib import Path

import shiboken6

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QImageReader
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...context_menus.icons import CUSTOM_ICON_SUFFIXES, vector_widget_icon
from ..primitives import MasonryFlow
from ..popup import ModernSelect


IMAGE_NAME_FILTER = "图片文件 (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.tif *.tiff)"

AUDIO_NAME_FILTER = "音频文件 (*.wav *.mp3 *.ogg *.flac *.m4a)"

class ClickSoundPackPicker(QWidget):
    """点击音效包选择器（内置默认/小黄鸭/自定义单文件/自定义文件夹）。"""

    changed = Signal()

    def __init__(self, pack: dict | None = None, parent=None):
        super().__init__(parent)
        self.mode_select = ModernSelect(self, width=170)
        self.mode_select.addItem("默认包", "builtin:default")
        self.mode_select.addItem("小黄鸭包", "builtin:duck")
        self.mode_select.addItem("自定义单文件", "file")
        self.mode_select.addItem("自定义文件夹（随机）", "folder")

        self.file_picker = ResourcePathPicker("", name_filter=AUDIO_NAME_FILTER, parent=self)
        self.folder_picker = ResourcePathPicker("", directory=True, parent=self)

        self.stack = QStackedWidget(self)
        empty_page = QWidget(self)
        self.stack.addWidget(empty_page)         # 0: builtin (hidden)
        self.stack.addWidget(self.file_picker)    # 1: file
        self.stack.addWidget(self.folder_picker)  # 2: folder

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(self.mode_select)
        layout.addWidget(self.stack)

        self.mode_select.currentIndexChanged.connect(self._on_mode_changed)
        self.file_picker.edit.textChanged.connect(lambda: self.changed.emit())
        self.folder_picker.edit.textChanged.connect(lambda: self.changed.emit())

        self.set_pack(pack or {})

    def _on_mode_changed(self, index: int) -> None:
        data = self.mode_select.currentData()
        if data == "file":
            self.stack.setCurrentIndex(1)
            self.stack.show()
        elif data == "folder":
            self.stack.setCurrentIndex(2)
            self.stack.show()
        else:
            self.stack.setCurrentIndex(0)
            self.stack.hide()
        self.changed.emit()

    def value(self) -> dict:
        data = str(self.mode_select.currentData() or "builtin:default")
        if data.startswith("builtin:"):
            bid = data.split(":", 1)[1]
            return {"kind": "builtin", "id": bid, "path": ""}
        if data == "file":
            return {"kind": "file", "id": "custom", "path": self.file_picker.text()}
        if data == "folder":
            return {"kind": "folder", "id": "custom", "path": self.folder_picker.text()}
        return {"kind": "builtin", "id": "default", "path": ""}

    def set_pack(self, pack: dict) -> None:
        pack = pack if isinstance(pack, dict) else {}
        kind = str(pack.get("kind") or "builtin").strip().lower()
        pack_id = str(pack.get("id") or "default").strip()
        path = str(pack.get("path") or "")

        if kind == "builtin":
            if pack_id == "duck":
                self.mode_select.setCurrentData("builtin:duck")
            else:
                self.mode_select.setCurrentData("builtin:default")
            self.stack.setCurrentIndex(0)
            self.stack.hide()
        elif kind == "file":
            self.file_picker.setText(path)
            self.mode_select.setCurrentData("file")
            self.stack.setCurrentIndex(1)
            self.stack.show()
        elif kind == "folder":
            self.folder_picker.setText(path)
            self.mode_select.setCurrentData("folder")
            self.stack.setCurrentIndex(2)
            self.stack.show()
        else:
            self.mode_select.setCurrentData("builtin:default")
            self.stack.setCurrentIndex(0)
            self.stack.hide()

class ImagePreviewDrawer(QFrame):
    """Right-side on-demand image browser; decoding is deferred until opening."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("imagePreviewDrawer")
        self.setProperty("surface", "drawer")
        self.title_label = QLabel("图片预览", self)
        self.title_label.setObjectName("imagePreviewTitle")
        self.count_label = QLabel("0 张图片", self)
        self.count_label.setObjectName("imagePreviewCount")
        self.close_button = QPushButton(self)
        self.close_button.setObjectName("imagePreviewClose")
        self.close_button.setFixedSize(28, 28)
        self.close_button.setIcon(vector_widget_icon(self.close_button, "exit", 14))
        self.close_button.setAccessibleName("关闭图片预览")
        self.close_button.clicked.connect(self.hide)
        header = QHBoxLayout()
        header.addWidget(self.title_label)
        header.addWidget(self.count_label)
        header.addStretch(1)
        header.addWidget(self.close_button)
        self.path_label = QLabel(self)
        self.path_label.setObjectName("imagePreviewPath")
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.path_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.path_label.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("imagePreviewScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.flow = MasonryFlow(column_count=3)
        self.scroll.setWidget(self.flow)
        self.empty_label = QLabel("这个目录中没有可预览的图片", self)
        self.empty_label.setObjectName("imagePreviewEmpty")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)
        root.addLayout(header)
        root.addWidget(self.path_label)
        root.addWidget(self.scroll, 1)
        root.addWidget(self.empty_label, 1)
        parent.installEventFilter(self)
        # 抽屉销毁时移除事件过滤器，杜绝宿主持悬空 QObject*（崩溃点漂移根因之一）。
        self.destroyed.connect(self._release_host_filter)
        self.hide()

    def _sync_geometry(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        width = min(480, max(360, round(parent.width() * 0.46)))
        self.setGeometry(parent.width() - width, 0, width, parent.height())

    def _sync_flow_height(self) -> None:
        """0ms 定时回调：flow 高度同步（isValid 守卫，避免延迟回调撞上已销毁对象）。"""
        flow = self.flow
        if shiboken6.isValid(flow):
            flow._sync_height()

    def _release_host_filter(self, _obj=None) -> None:
        """抽屉销毁时从宿主移除事件过滤器，杜绝宿主持悬空 QObject*。

        用 parentWidget() 而非实例属性取值：teardown 期间 Shiboken 可能重包装
        C++ 对象（Python 侧实例属性丢失），parentWidget() 是 C++ 方法、始终可用。
        """
        host = self.parentWidget()
        if host is None:
            return
        try:
            if shiboken6.isValid(host):
                host.removeEventFilter(self)
        except RuntimeError:
            pass  # 宿主已随 Qt C++ 侧销毁：无需再移除

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.parentWidget() and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self._sync_geometry()
        return super().eventFilter(watched, event)

    def open_directory(self, value: str) -> None:
        directory = Path(str(value or "")).expanduser()
        paths: list[Path] = []
        if directory.is_dir():
            try:
                candidates = sorted(
                    path for path in directory.iterdir()
                    if path.is_file() and path.suffix.lower() in CUSTOM_ICON_SUFFIXES
                )
                paths = [path for path in candidates if QImageReader(str(path)).canRead()]
            except OSError:
                paths = []
        self.path_label.setText(str(directory))
        self.path_label.setToolTip(str(directory))
        self.count_label.setText(f"{len(paths)} 张图片")
        self.flow.set_paths(paths)
        self.scroll.setVisible(bool(paths))
        self.empty_label.setVisible(not paths)
        self._sync_geometry()
        self.show()
        self.raise_()
        # 以 self 为 context 的 singleShot：抽屉销毁时 Qt 自动取消，不再在已删对象上回调。
        QTimer.singleShot(0, self, self._sync_flow_height)

class ResourcePathPicker(QWidget):
    """Absolute-path field with a native file or directory chooser."""

    def __init__(
        self, value: str, *, directory: bool = False,
        name_filter: str = IMAGE_NAME_FILTER, image_preview: bool = False,
        dialog_title: str | None = None, parent=None,
    ):
        super().__init__(parent)
        self.directory = bool(directory)
        self.name_filter = name_filter
        # 选择对话框标题：默认沿用图片语义（既有调用方不变），非图片用途可覆盖
        # （例如「音乐播放器程序」选 .exe 时不该写「选择图片」）。
        self.dialog_title = str(
            dialog_title or ("选择图片目录" if self.directory else "选择图片")
        )
        self.edit = QLineEdit(self)
        self.edit.setMinimumWidth(250)
        self.edit.setText(str(value))
        self.button = QPushButton("选择…", self)
        self.button.setFixedWidth(66)
        self.button.clicked.connect(self.choose)
        path_row = QHBoxLayout()
        path_row.setContentsMargins(0, 0, 0, 0)
        path_row.setSpacing(6)
        path_row.addWidget(self.edit, 1)
        self.preview_button = (
            QPushButton("预览", self) if self.directory and image_preview else None
        )
        if self.preview_button is not None:
            self.preview_button.setIcon(vector_widget_icon(self.preview_button, "screen", 14))
            self.preview_button.clicked.connect(self._open_preview)
            path_row.addWidget(self.preview_button)
        path_row.addWidget(self.button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addLayout(path_row)
        self.image_preview = None

    def text(self) -> str:
        return self.edit.text().strip()

    def setText(self, value: str) -> None:  # noqa: N802
        self.edit.setText(str(value))

    def choose(self) -> None:
        current = self.text()
        start = current if current else str(Path.home())
        if self.directory:
            selected = QFileDialog.getExistingDirectory(self, self.dialog_title, start)
        else:
            selected, _ = QFileDialog.getOpenFileName(self, self.dialog_title, start, self.name_filter)
        if selected:
            self.setText(str(Path(selected).expanduser().resolve()))

    def _open_preview(self) -> None:
        host = self.window()
        drawer = host.findChild(ImagePreviewDrawer, "imagePreviewDrawer")
        if drawer is None:
            drawer = ImagePreviewDrawer(host)
        drawer.open_directory(self.text())
