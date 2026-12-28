"""DLC / 角色素材包下载前的「选择安装位置」确认窗口。"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..download_progress import format_bytes
from .base import make_button, make_checkbox
from .style import is_dark, stylesheet


@dataclass(frozen=True, slots=True)
class DlcInstallChoice:
    accepted: bool
    base_dir: Path
    remember_default: bool = False
    activate_after_install: bool = False


def _nearest_free_bytes(path: Path) -> int | None:
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return None


class DlcInstallLocationDialog(QDialog):
    """确认安装目录、查看目标路径与磁盘余量，并可选装完立即切换角色。"""

    def __init__(
        self,
        parent=None,
        *,
        title: str = "选择安装位置",
        item_name: str,
        kind_label: str,
        default_dir: Path,
        subdir: str = "",
        size_bytes: int = 0,
        version: str = "",
        license_note: str = "",
        show_activate_option: bool = False,
        default_activate: bool = True,
        activate_label: str = "安装完成后立即切换为当前角色",
        activate_note: str = "",
        remember_label: str = "将此目录设为默认安装位置",
        font_size: int = 13,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("dlcInstallDialog")
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(500)
        self.setStyleSheet(stylesheet(is_dark(), font_size))

        self._subdir = str(subdir or "").strip().strip("/\\")
        self._size_bytes = max(0, int(size_bytes or 0))
        self._default_dir = Path(default_dir)
        self._show_activate_option = bool(show_activate_option)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        meta_parts = [kind_label]
        if version:
            ver_text = version if str(version)[:1].lower() in ("v", "b") else f"v{version}"
            meta_parts.append(ver_text)
        if self._size_bytes > 0:
            meta_parts.append(f"约 {format_bytes(self._size_bytes)}")
        self.summary_label = QLabel(
            f"即将下载并安装「{item_name}」（{' · '.join(meta_parts)}）",
            self,
        )
        self.summary_label.setObjectName("sectionTitle")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        self.license_label: QLabel | None = None
        if license_note:
            self.license_label = QLabel(str(license_note), self)
            self.license_label.setObjectName("settingHint")
            self.license_label.setWordWrap(True)
            root.addWidget(self.license_label)

        dir_caption = QLabel("安装到目录（其下会建立独立的包文件夹）", self)
        dir_caption.setObjectName("settingLabel")
        root.addWidget(dir_caption)

        path_row = QWidget(self)
        path_layout = QHBoxLayout(path_row)
        path_layout.setContentsMargins(0, 0, 0, 0)
        path_layout.setSpacing(8)
        self.path_edit = QLineEdit(str(self._default_dir), path_row)
        self.path_edit.setObjectName("dlcInstallPathEdit")
        self.path_edit.setAccessibleName("安装目录")
        self.path_edit.setMinimumWidth(200)
        self.path_edit.textChanged.connect(self._update_preview)
        self.browse_button = make_button("浏览…", path_row)
        self.browse_button.setObjectName("dlcBrowseInstallDir")
        self.browse_button.clicked.connect(self._browse)
        path_layout.addWidget(self.path_edit, 1)
        path_layout.addWidget(self.browse_button)
        root.addWidget(path_row)

        self.preview_label = QLabel("", self)
        self.preview_label.setObjectName("settingHint")
        self.preview_label.setWordWrap(True)
        self.preview_label.setTextInteractionFlags(
            self.preview_label.textInteractionFlags()
            | dir_caption.textInteractionFlags()
        )
        self.preview_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        root.addWidget(self.preview_label)

        self.remember_check = make_checkbox(self)
        self.remember_check.setText(remember_label)
        self.remember_check.setChecked(False)
        root.addWidget(self.remember_check)

        self.activate_check = make_checkbox(self)
        self.activate_check.setText(str(activate_label or "安装完成后立即切换为当前角色"))
        self.activate_check.setChecked(bool(default_activate))
        self.activate_check.setVisible(bool(show_activate_option))
        root.addWidget(self.activate_check)

        self.activate_note_label: QLabel | None = None
        if show_activate_option and str(activate_note or "").strip():
            self.activate_note_label = QLabel(str(activate_note).strip(), self)
            self.activate_note_label.setObjectName("settingHint")
            self.activate_note_label.setWordWrap(True)
            root.addWidget(self.activate_note_label)

        buttons_row = QWidget(self)
        btn_layout = QHBoxLayout(buttons_row)
        btn_layout.setContentsMargins(0, 4, 0, 0)
        btn_layout.setSpacing(8)
        btn_layout.addStretch(1)
        self.cancel_button = make_button("取消", buttons_row)
        self.cancel_button.clicked.connect(self.reject)
        self.confirm_button = make_button("开始下载并安装", buttons_row, primary=True)
        self.confirm_button.setObjectName("dlcConfirmInstallButton")
        self.confirm_button.setDefault(True)
        self.confirm_button.clicked.connect(self.accept)
        btn_layout.addWidget(self.cancel_button)
        btn_layout.addWidget(self.confirm_button)
        root.addWidget(buttons_row)

        self._update_preview()
        self.adjustSize()
        self.resize(max(540, self.sizeHint().width()), max(self.sizeHint().height(), 280))

    def _browse(self) -> None:
        current = self.path_edit.text().strip() or str(self._default_dir)
        start = Path(current)
        while not start.exists() and start.parent != start:
            start = start.parent
        chosen = QFileDialog.getExistingDirectory(
            self, "选择安装位置", str(start if start.exists() else Path.home())
        )
        if chosen:
            self.path_edit.setText(str(Path(chosen)))

    def _update_preview(self) -> None:
        raw = self.path_edit.text().strip()
        if not raw:
            self.preview_label.setText("请选择有效的安装目录。")
            self.confirm_button.setEnabled(False)
            return
        base = Path(raw)
        if base.exists() and not base.is_dir():
            self.preview_label.setText(f"路径无效（不是文件夹）：{base}")
            self.confirm_button.setEnabled(False)
            return
        final_target = (base / self._subdir) if self._subdir else base
        free = _nearest_free_bytes(base)
        lines = [f"最终安装位置：{final_target}"]
        enough = True
        if free is not None:
            lines.append(f"目标磁盘可用空间：{format_bytes(free)}")
            required = int(self._size_bytes * 1.15) if self._size_bytes > 0 else 0
            if required > 0 and free < required:
                lines.append(
                    f"磁盘空间不足：至少需要约 {format_bytes(required)}，请换一个磁盘或清理空间。"
                )
                enough = False
        self.preview_label.setText("\n".join(lines))
        self.confirm_button.setEnabled(enough)

    def choice(self) -> DlcInstallChoice:
        raw = self.path_edit.text().strip()
        base = Path(raw) if raw else self._default_dir
        return DlcInstallChoice(
            accepted=self.result() == QDialog.DialogCode.Accepted,
            base_dir=base,
            remember_default=self.remember_check.isChecked(),
            activate_after_install=(
                self._show_activate_option and self.activate_check.isChecked()
            ),
        )


def prompt_dlc_install_location(
    parent=None,
    *,
    title: str = "选择安装位置",
    item_name: str,
    kind_label: str,
    default_dir: Path,
    subdir: str = "",
    size_bytes: int = 0,
    version: str = "",
    license_note: str = "",
    show_activate_option: bool = False,
    default_activate: bool = True,
    activate_label: str = "安装完成后立即切换为当前角色",
    activate_note: str = "",
    remember_label: str = "将此目录设为默认安装位置",
    font_size: int = 13,
) -> DlcInstallChoice:
    dialog = DlcInstallLocationDialog(
        parent,
        title=title,
        item_name=item_name,
        kind_label=kind_label,
        default_dir=default_dir,
        subdir=subdir,
        size_bytes=size_bytes,
        version=version,
        license_note=license_note,
        show_activate_option=show_activate_option,
        default_activate=default_activate,
        activate_label=activate_label,
        activate_note=activate_note,
        remember_label=remember_label,
        font_size=font_size,
    )
    dialog.exec()
    result = dialog.choice()
    dialog.deleteLater()
    return result
