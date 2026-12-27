# -*- coding: utf-8 -*-
"""「额外可读目录」的页内编辑（P2 附项 A-2）。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` 附项 A ②）：设置页原来只写一句
「额外可读目录：N 个（只在配置文件里设置）」——把一件普通用户用得上的事交给手改配置文件。

这一层只做三件事，**不新开第二条配置真相**：

* 读/写仍然是那个既有键 `chat_agent_fs_roots`（分号分隔；与
  `agent_tools.fs_roots_from_config` 的分隔规则同一份），写盘走 `settings_sections.
  save_local_values`（与设置页其它行同一个 writer，失败按原值回滚）；
* 权限语义不变：这里加的是**只读**根（`fs_roots_from_config` 那一侧就是只读白名单），
  写入范围与工作区围栏一行都没动；`engine_applies` 标明它只对旧引擎（及沿用它工具面的
  定时任务）适用，设置页只在旧引擎下展示它；
* 界面只有一个目录选择器 + 每条一枚移除：选目录本来就是系统的活（`QFileDialog`），
  我们不再教用户"去配置文件里用分号分隔"；长路径折行可选中、悬停看全，不撑出横向滚动条。
"""

from __future__ import annotations

import re

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import theme

#: 那个**既有**配置键（唯一真相；本模块不新增任何键）。
ROOTS_KEY = "chat_agent_fs_roots"
#: 分隔符：分号或换行（与 `agent_tools.fs_roots_from_config` / `settings_diagnostics` 同源）。
SPLIT = re.compile(r"[;\n]")


def engine_applies(config) -> bool:
    """额外可读目录只对旧引擎（以及沿用它工具面的定时任务）生效。

    内置引擎的工作区与可读范围由顶栏权限档与工作区决定，不由这份白名单决定；设置页因此
    只在旧引擎下展示这个编辑器。
    """
    try:
        from .settings_diagnostics import uses_legacy_engine

        return bool(uses_legacy_engine(config))
    except Exception:  # noqa: BLE001 - 读不出引擎时按旧引擎的可用性处理
        return True


def read_roots(config) -> list[str]:
    """配置里现在写着的额外可读目录（保序、去空）。"""
    try:
        raw = str(config.get(ROOTS_KEY, "") or "")
    except Exception:  # noqa: BLE001 - 读不到就是没有
        return []
    return [chunk.strip() for chunk in SPLIT.split(raw) if chunk.strip()]


def write_roots(config, roots) -> str:
    """把目录表写回**同一个键**；返回错误句（空串 = 成功）。

    值用分号连接（既有读侧的规则），失败按原值回滚（`save_local_values` 的既有行为），
    所以不会出现"页面显示加了、盘上没加"。
    """
    from .settings_sections import save_local_values

    text = ";".join(str(root) for root in roots if str(root).strip())
    return save_local_values(config, {ROOTS_KEY: text})


class ExtraReadDirsEditor(QWidget):
    """一条目录一行 + 「添加文件夹…」。没有新设置项、没有新配置键。"""

    changed = Signal()

    def __init__(self, config, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.setObjectName("assistantExtraReadDirs")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)
        self._rows = QWidget(self)
        self._rows_layout = QVBoxLayout(self._rows)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(4)
        outer.addWidget(self._rows)
        self.add_button = QPushButton("添加文件夹…", self)
        self.add_button.setObjectName("assistantExtraReadDirsAdd")
        self.add_button.setAutoDefault(False)
        self.add_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_button.clicked.connect(self.pick_and_add)
        outer.addWidget(self.add_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.note = QLabel("", self)
        self.note.setObjectName("assistant-settings-help")
        self.note.setWordWrap(True)
        self.note.hide()
        outer.addWidget(self.note)
        self._sync()

    # ------------------------------------------------------------------ 读
    def roots(self) -> list[str]:
        return read_roots(self.config)

    def row_labels(self) -> list[str]:
        return [label.text() for label in self._rows.findChildren(QLabel)]

    # ------------------------------------------------------------------ 写
    def add_root(self, path: str) -> bool:
        target = str(path or "").strip()
        if not target:
            return False
        roots = self.roots()
        if target in roots:
            self._say("这个文件夹已经在列表里了")
            return False
        error = write_roots(self.config, [*roots, target])
        self._say(error or "")
        self._sync()
        if not error:
            self.changed.emit()
        return not error

    def remove_root(self, path: str) -> bool:
        target = str(path or "").strip()
        roots = [root for root in self.roots() if root != target]
        error = write_roots(self.config, roots)
        self._say(error or "")
        self._sync()
        if not error:
            self.changed.emit()
        return not error

    def pick_and_add(self) -> None:
        """系统目录选择器（与技能导入那条同一个 `QFileDialog` 入口口径）。"""
        folder = QFileDialog.getExistingDirectory(self, "选一个额外可读的文件夹")
        if folder:
            self.add_root(folder)

    # ------------------------------------------------------------ 内部
    def _say(self, text: str) -> None:
        self.note.setText(text)
        self.note.setVisible(bool(text))

    def _sync(self) -> None:
        from .settings_rows import sync_height

        while self._rows_layout.count():
            item = self._rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        roots = self.roots()
        if not roots:
            empty = QLabel("还没有额外可读的文件夹（工作区本身一直可读）", self._rows)
            empty.setObjectName("assistantExtraReadDirsEmpty")
            empty.setFont(theme.sans_font(theme.AUX_PX))
            empty.setWordWrap(True)
            self._rows_layout.addWidget(empty)
            if self.parentWidget() is not None:
                sync_height(self)
            return
        for root in roots:
            row = QWidget(self._rows)
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(8)
            label = QLabel(root, row)
            label.setObjectName("assistantExtraReadDirsPath")
            label.setWordWrap(True)
            # 路径没有空格可断行：横向策略设为 Ignored 并保留 wordWrap 自带的
            # heightForWidth，长目录才会在窄窗里折行，而不是把整页顶出横向滚动条。
            policy = label.sizePolicy()
            policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
            label.setSizePolicy(policy)
            label.setMinimumWidth(0)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setToolTip(root)
            line.addWidget(label, 1)
            remove = QPushButton("移除", row)
            remove.setObjectName("assistantExtraReadDirsRemove")
            remove.setAutoDefault(False)
            remove.setCursor(Qt.CursorShape.PointingHandCursor)
            remove.setAccessibleName(f"移除 {root}")
            remove.clicked.connect(lambda _checked=False, path=root: self.remove_root(path))
            line.addWidget(remove, 0)
            self._rows_layout.addWidget(row)
        if self.parentWidget() is not None:
            sync_height(self)


__all__ = [
    "ExtraReadDirsEditor",
    "ROOTS_KEY",
    "engine_applies",
    "read_roots",
    "write_roots",
]
