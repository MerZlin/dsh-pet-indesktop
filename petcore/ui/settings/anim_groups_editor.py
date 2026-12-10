"""设置页可视化素材菜单分组编辑器（Phase 3A）。

与 ``petcore anim-groups`` CLI 共用 ``petcore.engine.animation_groups`` 与
``petcore.storage.animation_groups`` 同一真值，写入 ``<data_root>/animation-groups.json``，
绝不修改原始动画文件名，也不新增 ``config.json`` 键。
"""

from __future__ import annotations

import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...engine import animation_groups as ag
from ...engine.animation_policy import AnimationPolicy
from ...engine.catalog import GraphCatalog
from ...storage.animation_groups import store_for
from .base import make_button, make_checkbox
from .style import is_dark, stylesheet

ITEM_ROLE = Qt.ItemDataRole.UserRole

_MODE_LABELS: tuple[tuple[str, str], ...] = (
    ("auto", "默认自动"),
    ("custom", "自定义分组（支持拖拽）"),
    ("prefix", "按前缀自动分组"),
    ("flat", "全部平铺"),
)

_UNGROUPED_LABELS: tuple[tuple[str, str], ...] = (
    ("other", "归入「其他」"),
    ("flat", "直接平铺"),
    ("auto_prefix", "剩余按前缀分组"),
    ("hide", "在菜单中隐藏"),
)


def _slugify_group_id(label: str, existing: set[str], prefix: str = "group") -> str:
    ascii_part = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(label or "").strip().lower()).strip("-_")
    base = ascii_part[:28] if ascii_part else prefix
    candidate = base
    idx = 1
    while candidate in existing or not candidate:
        candidate = f"{base}-{idx}"
        idx += 1
    return candidate[: ag.MAX_GROUP_ID_LEN]


class _AnimGroupTree(QTreeWidget):
    """支持一层拖拽分组的动画分组树（分组顶层可排序，动作可在分组与未分组池间拖放）。"""

    structureChanged = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("animGroupsEditorTree")
        self.setHeaderLabels(["分组 / 动作", "说明 / 原名"])
        self.setIndentation(18)
        self.setRootIsDecorated(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setColumnWidth(0, 210)
        self.header().setStretchLastSection(True)
        self.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.setMinimumHeight(64)

    def dropEvent(self, event) -> None:
        super().dropEvent(event)
        self.normalize_tree()
        self.structureChanged.emit()

    def _find_unassigned_item(self) -> QTreeWidgetItem | None:
        for i in range(self.topLevelItemCount()):
            top = self.topLevelItem(i)
            data = dict(top.data(0, ITEM_ROLE) or {})
            if data.get("kind") == "unassigned":
                return top
        return None

    def normalize_tree(self) -> None:
        """强制保证单层结构：分组仅在顶层、动作仅在分组/未分组池下、未分组池永远垫底。"""
        unassigned = self._find_unassigned_item()

        # 1. 把误落到子节点的 group 提回顶层；把误挂在 anim 下的子节点提回其父容器。
        def collect_misplaced_groups(parent: QTreeWidgetItem) -> list[QTreeWidgetItem]:
            found: list[QTreeWidgetItem] = []
            idx = 0
            while idx < parent.childCount():
                child = parent.child(idx)
                cdata = dict(child.data(0, ITEM_ROLE) or {})
                if cdata.get("kind") == "group":
                    found.append(parent.takeChild(idx))
                    continue
                # anim 不允许有子节点
                while child.childCount():
                    grand = child.takeChild(0)
                    gdata = dict(grand.data(0, ITEM_ROLE) or {})
                    if gdata.get("kind") == "group":
                        found.append(grand)
                    else:
                        parent.insertChild(idx + 1, grand)
                idx += 1
            return found

        promoted_groups: list[QTreeWidgetItem] = []
        top_anims: list[QTreeWidgetItem] = []
        idx = 0
        while idx < self.topLevelItemCount():
            top = self.topLevelItem(idx)
            tdata = dict(top.data(0, ITEM_ROLE) or {})
            kind = tdata.get("kind")
            if kind == "anim":
                # 顶层不允许散落动作，先抽出来塞回未分组池
                while top.childCount():
                    sub = top.takeChild(0)
                    sdata = dict(sub.data(0, ITEM_ROLE) or {})
                    if sdata.get("kind") == "group":
                        promoted_groups.append(sub)
                    else:
                        top_anims.append(sub)
                top_anims.append(self.takeTopLevelItem(idx))
                continue
            promoted_groups.extend(collect_misplaced_groups(top))
            idx += 1

        for grp in promoted_groups:
            self.addTopLevelItem(grp)

        # 2. 确保未分组池排在最末尾
        unassigned = self._find_unassigned_item()
        if unassigned is not None:
            u_idx = self.indexOfTopLevelItem(unassigned)
            if u_idx >= 0 and u_idx != self.topLevelItemCount() - 1:
                taken = self.takeTopLevelItem(u_idx)
                self.addTopLevelItem(taken)
                unassigned = taken
            for anim in top_anims:
                unassigned.addChild(anim)
        else:
            # 防御：极端情况未分组节点缺失时保持不丢项
            for anim in top_anims:
                self.addTopLevelItem(anim)

        # 3. 刷新各分组计数与展开态
        for i in range(self.topLevelItemCount()):
            top = self.topLevelItem(i)
            tdata = dict(top.data(0, ITEM_ROLE) or {})
            kind = tdata.get("kind")
            if kind == "group":
                top.setText(1, self._group_meta_text(tdata, top.childCount()))
            elif kind == "unassigned":
                top.setText(1, f"未归组 · {top.childCount()} 项")

    @staticmethod
    def _group_meta_text(data: dict[str, Any], count: int) -> str:
        parts = [f"{count} 项"]
        prefixes = data.get("match_prefixes") or ()
        keywords = data.get("match_keywords") or ()
        if prefixes:
            parts.append(f"前缀:{'/'.join(prefixes[:3])}")
        if keywords:
            parts.append(f"关键词:{'/'.join(keywords[:3])}")
        return " · ".join(parts)


class _PickAnimationsDialog(QDialog):
    """多选动画弹窗（用于向置顶收藏分组添加动作）。"""

    def __init__(
        self,
        *,
        all_names: Sequence[str],
        aliases: dict[str, str],
        preselected: set[str],
        font_size: int = 13,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("animGroupsEditorDialog")
        self.setWindowTitle("选择要加入置顶分组的动画")
        self.setModal(True)
        self.resize(420, 440)
        self.setStyleSheet(stylesheet(is_dark(), font_size))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        self.search = QLineEdit(self)
        self.search.setObjectName("animEditorSearch")
        self.search.setPlaceholderText("搜索动画名或别名…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        layout.addWidget(self.search)

        self.list_widget = QListWidget(self)
        self.list_widget.setObjectName("animEditorPickList")
        self.list_widget.setAccessibleName("可选动画列表")
        for name in all_names:
            alias = aliases.get(name, "")
            text = f"{alias}（{name}）" if alias else name
            item = QListWidgetItem(text)
            item.setData(ITEM_ROLE, name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked if name in preselected else Qt.CheckState.Unchecked
            )
            self.list_widget.addItem(item)
        layout.addWidget(self.list_widget, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if ok_btn is not None:
            ok_btn.setText("确定")
        if cancel_btn is not None:
            cancel_btn.setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _filter(self, text: str) -> None:
        needle = text.strip().casefold()
        for idx in range(self.list_widget.count()):
            item = self.list_widget.item(idx)
            haystack = (item.text() + " " + str(item.data(ITEM_ROLE) or "")).casefold()
            item.setHidden(bool(needle) and needle not in haystack)

    def selected_names(self) -> list[str]:
        out: list[str] = []
        for idx in range(self.list_widget.count()):
            item = self.list_widget.item(idx)
            if item.checkState() == Qt.CheckState.Checked:
                out.append(str(item.data(ITEM_ROLE) or ""))
        return out


class AnimationGroupsEditorDialog(QDialog):
    """按角色可视化拖拽编辑「播放动画」菜单分组、规则与别名的非模态弹窗。"""

    saved = Signal(str)

    def __init__(
        self,
        *,
        root: Path,
        character_id: str,
        character_display: str,
        catalog: GraphCatalog | None,
        policy: AnimationPolicy | None = None,
        font_size: int = 13,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._root = Path(root)
        self._character_id = str(character_id or "").strip()
        self._character_display = str(character_display or self._character_id or "当前角色")
        self._catalog = catalog
        self._policy = policy if policy is not None else AnimationPolicy()
        self._font_size = int(font_size or 13)
        self._syncing_ui = False

        loaded = (
            store_for(self._root).plan_for(self._character_id)
            if self._character_id
            else None
        )
        self._plan: dict[str, Any] = ag.normalize_character_plan(loaded)
        self._initial_plan: dict[str, Any] = deepcopy(self._plan)

        # 从目录计算每个分类下实际可见（未被 anim_blocked 禁用）的动画清单
        self._category_buckets: list[tuple[str, str, list[str]]] = self._collect_buckets()
        self._all_visible_names: list[str] = self._collect_all_visible()

        self.setObjectName("animGroupsEditorDialog")
        self.setWindowTitle(
            f"整理素材菜单分组 — {self._character_display}"
            + (f"（{self._character_id}）" if self._character_id else "")
        )
        self.setModal(False)
        self.setMinimumSize(640, 520)
        self.resize(960, 650)
        self.setStyleSheet(stylesheet(is_dark(), self._font_size))

        self._build_ui()
        self._populate_categories()
        self._refresh_category_controls()
        self._populate_group_tree()
        self._populate_pinned_tree()
        self._refresh_live_preview()
        self._refresh_status()

    # ---------------------------------------------------------------- 数据准备
    def _collect_buckets(self) -> list[tuple[str, str, list[str]]]:
        if self._catalog is None:
            return [(cid, label, []) for cid, label in ag.STANDARD_CATEGORIES]
        by_name: dict[str, list[Any]] = {}
        for spec in getattr(self._catalog, "animations", ()) or ():
            by_name.setdefault(spec.name, []).append(spec)
        allowed = {
            name
            for name, specs in by_name.items()
            if any(self._policy.manual_allowed(spec) for spec in specs)
        }
        buckets: list[tuple[str, str, list[str]]] = []
        seen: set[str] = set()
        for cat_id, default_label, raw_names in ag.raw_category_buckets(self._catalog):
            visible = [name for name in raw_names if name in allowed]
            if visible or cat_id == "random":
                buckets.append((cat_id, default_label, visible))
                seen.add(cat_id)
        if not buckets:
            for cid, label in ag.STANDARD_CATEGORIES:
                buckets.append((cid, label, []))
        return buckets

    def _collect_all_visible(self) -> list[str]:
        seen: set[str] = set()
        names: list[str] = []
        for _cid, _label, items in self._category_buckets:
            for name in items:
                if name not in seen:
                    seen.add(name)
                    names.append(name)
        return names

    def _bucket_for(self, cat_id: str) -> tuple[str, str, list[str]]:
        for bucket in self._category_buckets:
            if bucket[0] == cat_id:
                return bucket
        return (cat_id, ag.STANDARD_CATEGORY_LABELS.get(cat_id, cat_id), [])

    def _current_category_id(self) -> str:
        data = self.category_combo.currentData()
        return str(data or "random")

    # ---------------------------------------------------------------- 构建界面
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(10)

        intro = QLabel(
            f"当前角色「{self._character_display}」"
            + (f"（{self._character_id}）" if self._character_id else "")
            + "：可拖拽动作到自定义分组、设置显示别名或置顶收藏，绝不修改原始动画文件名。",
            self,
        )
        intro.setObjectName("settingHint")
        intro.setWordWrap(True)
        outer.addWidget(intro)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setObjectName("animEditorSplitter")
        self.splitter.setChildrenCollapsible(False)

        # ---- 左侧：两页编辑区（分类与分组 / 置顶收藏）
        self.tabs = QTabWidget(self.splitter)
        self.tabs.setObjectName("animEditorTabs")

        self._build_category_tab()
        self._build_pinned_tab()
        self.splitter.addWidget(self.tabs)

        # ---- 右侧：右键菜单实时预览
        preview_box = QWidget(self.splitter)
        self._preview_layout = QVBoxLayout(preview_box)
        self._preview_layout.setContentsMargins(8, 0, 0, 0)
        self._preview_layout.setSpacing(6)
        preview_title = QLabel("右键「播放动画」实时预览", preview_box)
        preview_title.setObjectName("sectionTitle")
        self._preview_layout.addWidget(preview_title)
        self._preview_hint = QLabel(
            "与真实右键菜单解析引擎完全一致（尊重禁用动画策略与别名）。",
            preview_box,
        )
        self._preview_hint.setObjectName("settingHint")
        self._preview_hint.setWordWrap(True)
        self._preview_layout.addWidget(self._preview_hint)

        self.preview_tree = QTreeWidget(preview_box)
        self.preview_tree.setObjectName("animGroupsLivePreviewTree")
        self.preview_tree.setAccessibleName("播放动画实时预览")
        self.preview_tree.setHeaderLabels(["菜单项", "原名 / 数量"])
        self.preview_tree.setMinimumHeight(72)
        self.preview_tree.header().setStretchLastSection(True)
        self.preview_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.preview_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.preview_tree.setColumnWidth(1, 130)
        self._preview_layout.addWidget(self.preview_tree, 1)

        self.splitter.addWidget(preview_box)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([560, 360])
        outer.addWidget(self.splitter, 1)

        # ---- 底部状态与动作栏
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("settingHint")
        self.status_label.setWordWrap(True)
        footer.addWidget(self.status_label, 1)

        self.reset_all_btn = make_button("恢复默认分组", self)
        self.reset_all_btn.setObjectName("animEditorResetButton")
        self.reset_all_btn.clicked.connect(self._on_reset_draft)
        self.cancel_btn = make_button("取消", self)
        self.cancel_btn.setObjectName("animEditorCancelButton")
        self.cancel_btn.clicked.connect(self.reject)
        self.save_btn = make_button("保存并生效", self, primary=True)
        self.save_btn.setObjectName("animEditorSaveButton")
        self.save_btn.clicked.connect(self._on_save_clicked)

        footer.addWidget(self.reset_all_btn)
        footer.addWidget(self.cancel_btn)
        footer.addWidget(self.save_btn)
        outer.addLayout(footer)

    def _build_category_tab(self) -> None:
        tab = QWidget(self.tabs)
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # 第一条：分类 + 分组模式 + 未分组落位
        row1 = QHBoxLayout()
        row1.setSpacing(6)
        cat_lbl = QLabel("分类", tab)
        cat_lbl.setObjectName("settingLabel")
        self.category_combo = QComboBox(tab)
        self.category_combo.setObjectName("animEditorCategoryCombo")
        self.category_combo.setAccessibleName("动画分类")
        self.category_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.category_combo.setMinimumContentsLength(8)
        self.category_combo.currentIndexChanged.connect(self._on_category_selected)

        mode_lbl = QLabel("模式", tab)
        mode_lbl.setObjectName("settingLabel")
        self.mode_combo = QComboBox(tab)
        self.mode_combo.setObjectName("animEditorModeCombo")
        self.mode_combo.setAccessibleName("分组模式")
        self.mode_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.mode_combo.setMinimumContentsLength(10)
        for val, label in _MODE_LABELS:
            self.mode_combo.addItem(label, val)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)

        ung_lbl = QLabel("未分组", tab)
        ung_lbl.setObjectName("settingLabel")
        self.ungrouped_combo = QComboBox(tab)
        self.ungrouped_combo.setObjectName("animEditorUngroupedCombo")
        self.ungrouped_combo.setAccessibleName("未分组动作处理方式")
        self.ungrouped_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.ungrouped_combo.setMinimumContentsLength(6)
        for val, label in _UNGROUPED_LABELS:
            self.ungrouped_combo.addItem(label, val)
        self.ungrouped_combo.currentIndexChanged.connect(self._on_ungrouped_changed)

        row1.addWidget(cat_lbl)
        row1.addWidget(self.category_combo, 3)
        row1.addWidget(mode_lbl)
        row1.addWidget(self.mode_combo, 5)
        row1.addWidget(ung_lbl)
        row1.addWidget(self.ungrouped_combo, 2)
        layout.addLayout(row1)

        # 第二条：分类别名 + 隐藏分类 + 搜索筛选
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.category_label_edit = QLineEdit(tab)
        self.category_label_edit.setObjectName("animEditorCategoryLabel")
        self.category_label_edit.setAccessibleName("分类显示名称")
        self.category_label_edit.setMaxLength(ag.MAX_LABEL_LEN)
        self.category_label_edit.setPlaceholderText("分类自定义显示名（留空用默认）")
        self.category_label_edit.editingFinished.connect(self._on_category_label_changed)

        self.category_hidden_check = make_checkbox(tab)
        self.category_hidden_check.setText("隐藏该分类")
        self.category_hidden_check.setAccessibleName("在播放动画菜单隐藏该分类")
        self.category_hidden_check.toggled.connect(self._on_category_hidden_toggled)

        self.search_edit = QLineEdit(tab)
        self.search_edit.setObjectName("animEditorSearch")
        self.search_edit.setAccessibleName("搜索动画")
        self.search_edit.setPlaceholderText("搜索动画名或别名…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._apply_tree_filter)

        row2.addWidget(self.category_label_edit, 1)
        row2.addWidget(self.category_hidden_check)
        row2.addWidget(self.search_edit, 1)
        layout.addLayout(row2)

        self.mode_hint_label = QLabel("", tab)
        self.mode_hint_label.setObjectName("settingHint")
        self.mode_hint_label.setWordWrap(True)
        layout.addWidget(self.mode_hint_label)

        # 分组树（可拖拽）
        self.group_tree = _AnimGroupTree(tab)
        self.group_tree.setAccessibleName("素材分组树")
        self.group_tree.setAccessibleDescription(
            "拖拽动画节点到任意自定义分组中或未分组池内，也可使用下方按钮调整顺序与分组。"
        )
        self.group_tree.structureChanged.connect(self._on_tree_reordered)
        self.group_tree.currentItemChanged.connect(lambda *_: self._sync_group_buttons())
        self.group_tree.itemDoubleClicked.connect(lambda *_: self._on_rename_selected())
        layout.addWidget(self.group_tree, 1)

        # 两排紧凑工具栏（720px 下不会裁切）
        bar1 = QHBoxLayout()
        bar1.setSpacing(6)
        self.add_group_btn = make_button("新建分组", tab)
        self.add_group_btn.setObjectName("animEditorAddGroupButton")
        self.add_group_btn.clicked.connect(self._on_add_group_clicked)

        self.rename_btn = make_button("改名 / 别名", tab)
        self.rename_btn.setObjectName("animEditorRenameButton")
        self.rename_btn.clicked.connect(self._on_rename_selected)

        self.rules_btn = make_button("匹配规则…", tab)
        self.rules_btn.setObjectName("animEditorRulesButton")
        self.rules_btn.setToolTip("为选中的自定义分组设置前缀或关键词自动吸收规则")
        self.rules_btn.clicked.connect(self._on_edit_rules_clicked)

        self.move_to_group_btn = make_button("移到分组…", tab)
        self.move_to_group_btn.setObjectName("animEditorMoveToGroupButton")
        self.move_to_group_btn.setToolTip("不用鼠标拖拽，直接把选中的动画移入指定分组或未分组")
        self.move_to_group_btn.clicked.connect(self._on_move_to_group_clicked)

        bar1.addWidget(self.add_group_btn)
        bar1.addWidget(self.rename_btn)
        bar1.addWidget(self.rules_btn)
        bar1.addWidget(self.move_to_group_btn)
        bar1.addStretch(1)
        layout.addLayout(bar1)

        bar2 = QHBoxLayout()
        bar2.setSpacing(6)
        self.up_btn = make_button("上移", tab)
        self.up_btn.clicked.connect(lambda: self._move_tree_item(-1))
        self.down_btn = make_button("下移", tab)
        self.down_btn.clicked.connect(lambda: self._move_tree_item(1))
        self.delete_group_btn = make_button("删除分组", tab)
        self.delete_group_btn.setObjectName("animEditorDeleteGroupButton")
        self.delete_group_btn.clicked.connect(self._on_delete_group_clicked)
        self.seed_prefix_btn = make_button("从默认前缀生成分组", tab)
        self.seed_prefix_btn.setObjectName("animEditorSeedPrefixButton")
        self.seed_prefix_btn.setToolTip(
            "把当前分类按默认前缀切出的子菜单一键转成可编辑的自定义分组，方便在此基础上合并或改名"
        )
        self.seed_prefix_btn.clicked.connect(self._on_seed_from_prefix_clicked)

        bar2.addWidget(self.up_btn)
        bar2.addWidget(self.down_btn)
        bar2.addWidget(self.delete_group_btn)
        bar2.addWidget(self.seed_prefix_btn)
        bar2.addStretch(1)
        layout.addLayout(bar2)

        self.tabs.addTab(tab, "分类与分组")

    def _build_pinned_tab(self) -> None:
        tab = QWidget(self.tabs)
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        hint = QLabel(
            "置顶分组显示在「播放动画」最上方，可跨分类收藏常用动作（原分类中的位置保持不变）。",
            tab,
        )
        hint.setObjectName("settingHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.pinned_tree = QTreeWidget(tab)
        self.pinned_tree.setObjectName("animGroupsPinnedTree")
        self.pinned_tree.setAccessibleName("置顶收藏分组列表")
        self.pinned_tree.setHeaderLabels(["置顶分组 / 动作", "说明 / 原名"])
        self.pinned_tree.setColumnWidth(0, 210)
        self.pinned_tree.header().setStretchLastSection(True)
        self.pinned_tree.currentItemChanged.connect(lambda *_: self._sync_pinned_buttons())
        layout.addWidget(self.pinned_tree, 1)

        pbar = QHBoxLayout()
        pbar.setSpacing(6)
        self.add_pinned_btn = make_button("新建置顶分组", tab)
        self.add_pinned_btn.setObjectName("animEditorAddPinnedButton")
        self.add_pinned_btn.clicked.connect(self._on_add_pinned_clicked)
        self.edit_pinned_items_btn = make_button("挑选动作…", tab)
        self.edit_pinned_items_btn.clicked.connect(self._on_edit_pinned_items_clicked)
        self.rename_pinned_btn = make_button("改名", tab)
        self.rename_pinned_btn.clicked.connect(self._on_rename_pinned_clicked)
        self.remove_pinned_btn = make_button("删除", tab)
        self.remove_pinned_btn.clicked.connect(self._on_remove_pinned_clicked)

        pbar.addWidget(self.add_pinned_btn)
        pbar.addWidget(self.edit_pinned_items_btn)
        pbar.addWidget(self.rename_pinned_btn)
        pbar.addWidget(self.remove_pinned_btn)
        pbar.addStretch(1)
        layout.addLayout(pbar)

        self.tabs.addTab(tab, "置顶收藏")

    # ---------------------------------------------------------------- 响应式
    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        vertical = self.width() < 740
        desired = Qt.Orientation.Vertical if vertical else Qt.Orientation.Horizontal
        if self.splitter.orientation() != desired:
            self.splitter.setOrientation(desired)
            if vertical:
                self._preview_layout.setContentsMargins(0, 8, 0, 0)
                self._preview_hint.setVisible(False)
                self.mode_hint_label.setVisible(False)
                self.splitter.setSizes([max(290, int(self.height() * 0.66)), max(110, int(self.height() * 0.28))])
            else:
                self._preview_layout.setContentsMargins(8, 0, 0, 0)
                self._preview_hint.setVisible(True)
                self.mode_hint_label.setVisible(True)
                self.splitter.setSizes([max(480, int(self.width() * 0.58)), max(300, int(self.width() * 0.38))])

    # ---------------------------------------------------------------- 填充与同步
    def _populate_categories(self) -> None:
        self._syncing_ui = True
        try:
            self.category_combo.clear()
            default_idx = 0
            for idx, (cat_id, default_label, items) in enumerate(self._category_buckets):
                custom_lbl = self._plan["category_labels"].get(cat_id)
                display = custom_lbl or default_label
                self.category_combo.addItem(f"{display}（{len(items)}）", cat_id)
                if cat_id == "random":
                    default_idx = idx
            self.category_combo.setCurrentIndex(default_idx)
        finally:
            self._syncing_ui = False

    def _category_rule(self, cat_id: str) -> dict[str, Any]:
        rule = self._plan["categories"].get(cat_id)
        return dict(rule) if isinstance(rule, dict) else {"mode": "auto"}

    def _refresh_category_controls(self) -> None:
        cat_id = self._current_category_id()
        rule = self._category_rule(cat_id)
        mode = str(rule.get("mode") or "auto")
        ungrouped = str(rule.get("ungrouped") or "other")
        self._syncing_ui = True
        try:
            self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(mode)))
            self.ungrouped_combo.setCurrentIndex(
                max(0, self.ungrouped_combo.findData(ungrouped))
            )
            self.ungrouped_combo.setEnabled(mode == "custom")
            self.category_label_edit.setText(
                str(self._plan["category_labels"].get(cat_id) or "")
            )
            self.category_hidden_check.setChecked(
                cat_id in self._plan["hidden_categories"]
            )
            if mode == "custom":
                self.mode_hint_label.setText(
                    "自定义分组模式：直接拖拽动作到任意分组，或点「新建分组 / 移到分组 / 改名」整理。"
                )
            elif mode == "auto":
                self.mode_hint_label.setText(
                    "当前为「默认自动」模式；新建分组、从默认前缀导入或拖拽动作后会自动切换为自定义分组。"
                )
            elif mode == "prefix":
                self.mode_hint_label.setText(
                    "当前按文件名前缀自动折入子菜单；如需手工拖拽编排，请切换为「自定义分组」或点击下方导入。"
                )
            else:
                self.mode_hint_label.setText(
                    "当前为「全部平铺」模式，本分类下的所有动作直接平铺显示，不折入子菜单。"
                )
        finally:
            self._syncing_ui = False

    def _anim_display_text(self, name: str) -> str:
        alias = self._plan["aliases"].get(name, "")
        return f"{alias}（{name}）" if alias else name

    def _populate_group_tree(self) -> None:
        cat_id = self._current_category_id()
        _cid, _lbl, visible = self._bucket_for(cat_id)
        rule = self._category_rule(cat_id)
        groups = list(rule.get("groups") or ()) if rule.get("mode") == "custom" else []

        self.group_tree.blockSignals(True)
        self.group_tree.clear()

        assigned: set[str] = set()
        visible_set = set(visible)

        for grp in groups:
            gid = str(grp.get("id") or "")
            glabel = str(grp.get("label") or gid)
            prefixes = list(grp.get("match_prefixes") or ())
            keywords = list(grp.get("match_keywords") or ())
            g_item = QTreeWidgetItem()
            g_item.setText(0, glabel)
            g_item.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
                | Qt.ItemFlag.ItemIsDragEnabled
                | Qt.ItemFlag.ItemIsDropEnabled
            )
            g_data = {
                "kind": "group",
                "id": gid,
                "label": glabel,
                "match_prefixes": prefixes,
                "match_keywords": keywords,
            }
            g_item.setData(0, ITEM_ROLE, g_data)
            self.group_tree.addTopLevelItem(g_item)

            for name in grp.get("items") or ():
                if name in visible_set and name not in assigned:
                    assigned.add(name)
                    g_item.addChild(self._make_anim_item(name))
            g_item.setText(1, _AnimGroupTree._group_meta_text(g_data, g_item.childCount()))

        unassigned_item = QTreeWidgetItem()
        unassigned_item.setText(0, "未分组动作")
        unassigned_item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsDropEnabled
        )
        unassigned_item.setData(0, ITEM_ROLE, {"kind": "unassigned"})
        self.group_tree.addTopLevelItem(unassigned_item)

        for name in visible:
            if name not in assigned:
                unassigned_item.addChild(self._make_anim_item(name))
        unassigned_item.setText(1, f"未归组 · {unassigned_item.childCount()} 项")

        self.group_tree.expandAll()
        self.group_tree.blockSignals(False)
        self._apply_tree_filter(self.search_edit.text())
        self._sync_group_buttons()

    def _make_anim_item(self, name: str) -> QTreeWidgetItem:
        item = QTreeWidgetItem()
        alias = self._plan["aliases"].get(name, "")
        item.setText(0, alias or name)
        item.setText(1, name if alias else "动画")
        item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsDragEnabled
        )
        item.setData(0, ITEM_ROLE, {"kind": "anim", "name": name})
        return item

    def _apply_tree_filter(self, text: str) -> None:
        needle = str(text or "").strip().casefold()
        for i in range(self.group_tree.topLevelItemCount()):
            top = self.group_tree.topLevelItem(i)
            matched_child = False
            for j in range(top.childCount()):
                child = top.child(j)
                cdata = dict(child.data(0, ITEM_ROLE) or {})
                name = str(cdata.get("name") or "")
                hay = f"{child.text(0)} {name}".casefold()
                visible = not needle or needle in hay
                child.setHidden(not visible)
                if visible:
                    matched_child = True
            top_hay = top.text(0).casefold()
            tdata = dict(top.data(0, ITEM_ROLE) or {})
            if not needle:
                top.setHidden(False)
            elif tdata.get("kind") == "unassigned":
                top.setHidden(not matched_child)
            else:
                top.setHidden(not (matched_child or needle in top_hay))

    def _sync_plan_from_group_tree(self, *, force_custom: bool = True) -> None:
        cat_id = self._current_category_id()
        groups: list[dict[str, Any]] = []
        for i in range(self.group_tree.topLevelItemCount()):
            top = self.group_tree.topLevelItem(i)
            tdata = dict(top.data(0, ITEM_ROLE) or {})
            if tdata.get("kind") != "group":
                continue
            items: list[str] = []
            for j in range(top.childCount()):
                child = top.child(j)
                cdata = dict(child.data(0, ITEM_ROLE) or {})
                if cdata.get("kind") == "anim" and cdata.get("name"):
                    items.append(str(cdata["name"]))
            entry: dict[str, Any] = {
                "id": str(tdata["id"]),
                "label": str(tdata["label"]),
                "items": items,
            }
            if tdata.get("match_prefixes"):
                entry["match_prefixes"] = list(tdata["match_prefixes"])
            if tdata.get("match_keywords"):
                entry["match_keywords"] = list(tdata["match_keywords"])
            groups.append(entry)

        existing = self._category_rule(cat_id)
        mode = "custom" if force_custom else str(existing.get("mode") or "auto")
        if mode == "custom":
            self._plan["categories"][cat_id] = {
                "mode": "custom",
                "ungrouped": str(existing.get("ungrouped") or "other"),
                "ungrouped_label": str(existing.get("ungrouped_label") or "其他"),
                "groups": groups,
            }
            self._plan = ag.validate_character_plan(self._plan).normalized

        self._refresh_category_controls()
        self._refresh_live_preview()
        self._refresh_status()
        self._sync_group_buttons()

    def _populate_pinned_tree(self) -> None:
        self.pinned_tree.clear()
        for grp in self._plan["pinned_groups"]:
            g_item = QTreeWidgetItem([grp["label"], f"置顶 · {len(grp['items'])} 项"])
            g_item.setData(
                0,
                ITEM_ROLE,
                {"kind": "pinned_group", "id": grp["id"], "label": grp["label"]},
            )
            self.pinned_tree.addTopLevelItem(g_item)
            for name in grp["items"]:
                alias = self._plan["aliases"].get(name, "")
                c_item = QTreeWidgetItem([alias or name, name if alias else "动画"])
                c_item.setData(
                    0,
                    ITEM_ROLE,
                    {"kind": "pinned_item", "group_id": grp["id"], "name": name},
                )
                g_item.addChild(c_item)
        self.pinned_tree.expandAll()
        self._sync_pinned_buttons()

    def _refresh_live_preview(self) -> None:
        self.preview_tree.clear()
        if self._catalog is None:
            self.preview_tree.addTopLevelItem(
                QTreeWidgetItem(["（当前角色暂无动画目录）", ""])
            )
            return
        resolved = ag.resolve_animation_menu(self._catalog, self._policy, self._plan)
        if not resolved.sections:
            self.preview_tree.addTopLevelItem(QTreeWidgetItem(["（无可用动画）", ""]))
            return
        for section in resolved.sections:
            tag = "置顶" if section.kind == "pinned" else section.id
            sec_item = QTreeWidgetItem([section.label, tag])
            self.preview_tree.addTopLevelItem(sec_item)
            for entry in section.entries:
                if isinstance(entry, ag.ResolvedSubgroupEntry):
                    sub_item = QTreeWidgetItem(
                        [entry.label, f"子分组 · {len(entry.items)} 项"]
                    )
                    sec_item.addChild(sub_item)
                    for leaf in entry.items:
                        sub_item.addChild(QTreeWidgetItem([leaf.label, leaf.name]))
                else:
                    sec_item.addChild(QTreeWidgetItem([entry.label, entry.name]))
        self.preview_tree.expandToDepth(1)

    def _refresh_status(self) -> None:
        summary = ag.plan_summary(self._plan)
        dirty_tag = "已修改（未保存）" if self.is_dirty() else "已与磁盘同步"
        if not summary["customized"]:
            self.status_label.setText(f"{dirty_tag} · 当前为默认自动分组")
        else:
            parts: list[str] = []
            if summary["group_count"]:
                parts.append(f"{summary['group_count']} 个子分组")
            if summary["pinned_count"]:
                parts.append(f"{summary['pinned_count']} 个置顶分组")
            if summary["alias_count"]:
                parts.append(f"{summary['alias_count']} 个别名")
            if summary["hidden_categories"]:
                parts.append(f"隐藏 {len(summary['hidden_categories'])} 个分类")
            detail = "、".join(parts) if parts else "自定义规则"
            self.status_label.setText(f"{dirty_tag} · {detail}")
        self.reset_all_btn.setEnabled(bool(summary["customized"]))

    def _sync_group_buttons(self) -> None:
        item = self.group_tree.currentItem()
        data = dict(item.data(0, ITEM_ROLE) or {}) if item is not None else {}
        kind = data.get("kind")
        self.rename_btn.setEnabled(kind in {"group", "anim"})
        self.rules_btn.setEnabled(kind == "group")
        self.move_to_group_btn.setEnabled(kind == "anim")
        self.delete_group_btn.setEnabled(kind == "group")

        can_up = False
        can_down = False
        if item is not None:
            if kind == "group":
                idx = self.group_tree.indexOfTopLevelItem(item)
                # 最后一个顶层节点是 unassigned，group 不能下移到它下面
                group_count = sum(
                    1
                    for i in range(self.group_tree.topLevelItemCount())
                    if (self.group_tree.topLevelItem(i).data(0, ITEM_ROLE) or {}).get("kind")
                    == "group"
                )
                can_up = idx > 0
                can_down = 0 <= idx < group_count - 1
            elif kind == "anim" and item.parent() is not None:
                parent = item.parent()
                idx = parent.indexOfChild(item)
                can_up = idx > 0
                can_down = 0 <= idx < parent.childCount() - 1
        self.up_btn.setEnabled(can_up)
        self.down_btn.setEnabled(can_down)

    def _sync_pinned_buttons(self) -> None:
        item = self.pinned_tree.currentItem()
        data = dict(item.data(0, ITEM_ROLE) or {}) if item is not None else {}
        kind = data.get("kind")
        self.edit_pinned_items_btn.setEnabled(kind in {"pinned_group", "pinned_item"})
        self.rename_pinned_btn.setEnabled(kind == "pinned_group")
        self.remove_pinned_btn.setEnabled(kind in {"pinned_group", "pinned_item"})

    # ---------------------------------------------------------------- 公共编程接口
    def current_plan(self) -> dict[str, Any]:
        return deepcopy(self._plan)

    def is_dirty(self) -> bool:
        return self._plan != self._initial_plan

    def select_category(self, category_id: str) -> bool:
        idx = self.category_combo.findData(category_id)
        if idx < 0:
            return False
        self.category_combo.setCurrentIndex(idx)
        return True

    def add_group(
        self,
        label: str,
        *,
        group_id: str | None = None,
        items: Sequence[str] = (),
        match_prefixes: Sequence[str] = (),
        match_keywords: Sequence[str] = (),
    ) -> str:
        cat_id = self._current_category_id()
        rule = self._category_rule(cat_id)
        existing_ids = {
            str(g.get("id") or "") for g in (rule.get("groups") or ()) if isinstance(g, dict)
        }
        gid = (
            str(group_id).strip()[: ag.MAX_GROUP_ID_LEN]
            if group_id and str(group_id).strip()
            else _slugify_group_id(label, existing_ids)
        )
        self._plan = ag.upsert_group(
            self._plan,
            cat_id,
            gid,
            label=label,
            items=items,
            match_prefixes=match_prefixes,
            match_keywords=match_keywords,
        )
        self._refresh_category_controls()
        self._populate_group_tree()
        self._refresh_live_preview()
        self._refresh_status()
        return gid

    def rename_group(self, group_id: str, new_label: str) -> bool:
        cat_id = self._current_category_id()
        rule = self._category_rule(cat_id)
        target = next(
            (g for g in (rule.get("groups") or ()) if g.get("id") == group_id), None
        )
        if target is None or not str(new_label or "").strip():
            return False
        self._plan = ag.upsert_group(
            self._plan,
            cat_id,
            group_id,
            label=str(new_label).strip(),
        )
        self._populate_group_tree()
        self._refresh_live_preview()
        self._refresh_status()
        return True

    def delete_group(self, group_id: str) -> bool:
        cat_id = self._current_category_id()
        updated, removed = ag.remove_group(self._plan, cat_id, group_id)
        if not removed:
            return False
        self._plan = updated
        self._populate_group_tree()
        self._refresh_live_preview()
        self._refresh_status()
        return True

    def set_animation_alias(self, anim_name: str, display_label: str) -> None:
        self._plan = ag.set_alias(self._plan, anim_name, display_label)
        self._populate_group_tree()
        self._populate_pinned_tree()
        self._refresh_live_preview()
        self._refresh_status()

    def move_animation_to_group(
        self, anim_name: str, target_group_id: str | None
    ) -> bool:
        cat_id = self._current_category_id()
        _cid, _lbl, visible = self._bucket_for(cat_id)
        if anim_name not in visible:
            return False
        rule = self._category_rule(cat_id)
        if rule.get("mode") != "custom":
            self._plan = ag.set_category_rule(self._plan, cat_id, mode="custom")
            rule = self._category_rule(cat_id)
        groups = [deepcopy(g) for g in (rule.get("groups") or ())]
        if target_group_id is not None and not any(
            g.get("id") == target_group_id for g in groups
        ):
            return False
        for grp in groups:
            grp["items"] = [name for name in grp.get("items") or () if name != anim_name]
            if target_group_id is not None and grp.get("id") == target_group_id:
                grp["items"].append(anim_name)
        rule["mode"] = "custom"
        rule["groups"] = groups
        self._plan["categories"][cat_id] = rule
        self._plan = ag.validate_character_plan(self._plan).normalized
        self._refresh_category_controls()
        self._populate_group_tree()
        self._refresh_live_preview()
        self._refresh_status()
        return True

    def seed_groups_from_prefix(self) -> int:
        """按当前分类的默认前缀算法生成可编辑自定义分组（不丢任何动作）。"""
        cat_id = self._current_category_id()
        _cid, _lbl, visible = self._bucket_for(cat_id)
        if not visible:
            return 0
        # 强制运行前缀分组（忽略阈值下限，只要有 ≥2 项共享前缀即可拆分，方便用户整理）
        grouped = ag.group_names_by_prefix(
            visible,
            min_items=ag.DEFAULT_PREFIX_MIN_ITEMS,
            prefix_min=ag.DEFAULT_PREFIX_MIN_LEN,
            prefix_max=ag.DEFAULT_PREFIX_MAX_LEN,
        )
        prefix_groups = [(label, members) for label, members in grouped if members]
        if not prefix_groups:
            grouped = ag.group_names_by_prefix(
                visible,
                min_items=2,
                prefix_min=1,
                prefix_max=ag.DEFAULT_PREFIX_MAX_LEN,
            )
            prefix_groups = [(label, members) for label, members in grouped if members]
        existing_ids: set[str] = set()
        new_groups: list[dict[str, Any]] = []
        for prefix_label, items in prefix_groups:
            gid = _slugify_group_id(prefix_label, existing_ids, prefix="grp")
            existing_ids.add(gid)
            new_groups.append({"id": gid, "label": prefix_label, "items": list(items)})
        self._plan["categories"][cat_id] = {
            "mode": "custom",
            "ungrouped": "other",
            "ungrouped_label": "其他",
            "groups": new_groups,
        }
        self._plan = ag.validate_character_plan(self._plan).normalized
        self._refresh_category_controls()
        self._populate_group_tree()
        self._refresh_live_preview()
        self._refresh_status()
        return len(new_groups)

    def add_pinned_group(
        self,
        label: str,
        items: Sequence[str],
        *,
        group_id: str | None = None,
    ) -> str:
        existing_ids = {str(g.get("id") or "") for g in self._plan["pinned_groups"]}
        gid = (
            str(group_id).strip()[: ag.MAX_GROUP_ID_LEN]
            if group_id and str(group_id).strip()
            else _slugify_group_id(label, existing_ids, prefix="pin")
        )
        self._plan = ag.upsert_pinned_group(
            self._plan, gid, label=label, items=items
        )
        self._populate_pinned_tree()
        self._refresh_live_preview()
        self._refresh_status()
        return gid

    def remove_pinned_group(self, group_id: str) -> bool:
        updated, removed = ag.remove_pinned_group(self._plan, group_id)
        if not removed:
            return False
        self._plan = updated
        self._populate_pinned_tree()
        self._refresh_live_preview()
        self._refresh_status()
        return True

    def save_changes(self) -> bool:
        if not self._character_id:
            return False
        validation = ag.validate_character_plan(
            self._plan, available_names=set(self._all_visible_names) or None
        )
        if not validation.ok:
            QMessageBox.warning(
                self, "分组校验失败", "\n".join(validation.errors)
            )
            return False
        try:
            store = store_for(self._root)
            if ag.is_empty_plan(validation.normalized):
                store.reset_character(self._character_id)
            else:
                store.save_character(self._character_id, validation.normalized)
        except (OSError, TimeoutError, ValueError) as exc:
            QMessageBox.warning(
                self, "保存失败", f"未能写入 animation-groups.json：{exc}"
            )
            return False
        self._plan = deepcopy(validation.normalized)
        self._initial_plan = deepcopy(self._plan)
        self._refresh_status()
        self.saved.emit(self._character_id)
        return True

    # ---------------------------------------------------------------- UI 槽函数
    def _on_category_selected(self, *_args) -> None:
        if self._syncing_ui:
            return
        self._refresh_category_controls()
        self._populate_group_tree()

    def _on_mode_changed(self, *_args) -> None:
        if self._syncing_ui:
            return
        cat_id = self._current_category_id()
        mode = str(self.mode_combo.currentData() or "auto")
        self._plan = ag.set_category_rule(self._plan, cat_id, mode=mode)
        self._refresh_category_controls()
        self._populate_group_tree()
        self._refresh_live_preview()
        self._refresh_status()

    def _on_ungrouped_changed(self, *_args) -> None:
        if self._syncing_ui:
            return
        cat_id = self._current_category_id()
        ung = str(self.ungrouped_combo.currentData() or "other")
        self._plan = ag.set_category_rule(
            self._plan, cat_id, mode="custom", ungrouped=ung
        )
        self._refresh_live_preview()
        self._refresh_status()

    def _on_category_label_changed(self) -> None:
        if self._syncing_ui:
            return
        cat_id = self._current_category_id()
        text = self.category_label_edit.text().strip()
        self._plan = ag.set_category_meta(self._plan, cat_id, label=text)
        # 刷新下拉框文本
        idx = self.category_combo.currentIndex()
        _cid, default_label, items = self._bucket_for(cat_id)
        self._syncing_ui = True
        try:
            self.category_combo.setItemText(
                idx, f"{text or default_label}（{len(items)}）"
            )
        finally:
            self._syncing_ui = False
        self._refresh_live_preview()
        self._refresh_status()

    def _on_category_hidden_toggled(self, checked: bool) -> None:
        if self._syncing_ui:
            return
        cat_id = self._current_category_id()
        self._plan = ag.set_category_meta(self._plan, cat_id, hidden=bool(checked))
        self._refresh_live_preview()
        self._refresh_status()

    def _on_tree_reordered(self) -> None:
        self._sync_plan_from_group_tree(force_custom=True)

    def _on_add_group_clicked(self) -> None:
        label, ok = QInputDialog.getText(
            self, "新建自定义分组", "分组显示名称（如「干饭时刻」「摸鱼日常」）："
        )
        if not ok or not label.strip():
            return
        self.add_group(label.strip())

    def _on_rename_selected(self) -> None:
        item = self.group_tree.currentItem()
        if item is None:
            return
        data = dict(item.data(0, ITEM_ROLE) or {})
        kind = data.get("kind")
        if kind == "group":
            new_label, ok = QInputDialog.getText(
                self, "重命名分组", "新的分组名称：", text=str(data.get("label") or "")
            )
            if ok and new_label.strip():
                self.rename_group(str(data["id"]), new_label.strip())
        elif kind == "anim":
            name = str(data.get("name") or "")
            cur_alias = self._plan["aliases"].get(name, "")
            new_alias, ok = QInputDialog.getText(
                self,
                "设置动画显示别名",
                f"动画「{name}」的菜单显示名称（留空恢复原名，不改原始文件）：",
                text=cur_alias,
            )
            if ok:
                self.set_animation_alias(name, new_alias.strip())

    def _on_edit_rules_clicked(self) -> None:
        item = self.group_tree.currentItem()
        if item is None:
            return
        data = dict(item.data(0, ITEM_ROLE) or {})
        if data.get("kind") != "group":
            return
        cur_prefixes = ", ".join(data.get("match_prefixes") or ())
        prefixes_text, ok = QInputDialog.getText(
            self,
            "自动匹配前缀",
            f"分组「{data['label']}」的前缀规则（逗号分隔，留空不按前缀自动吸收）：",
            text=cur_prefixes,
        )
        if not ok:
            return
        cur_keywords = ", ".join(data.get("match_keywords") or ())
        keywords_text, ok2 = QInputDialog.getText(
            self,
            "自动匹配关键词",
            f"分组「{data['label']}」的关键词规则（逗号分隔，留空不按关键词自动吸收）：",
            text=cur_keywords,
        )
        if not ok2:
            return
        prefixes = [
            p.strip()
            for p in prefixes_text.replace("，", ",").split(",")
            if p.strip()
        ]
        keywords = [
            k.strip()
            for k in keywords_text.replace("，", ",").split(",")
            if k.strip()
        ]
        self._plan = ag.upsert_group(
            self._plan,
            self._current_category_id(),
            str(data["id"]),
            label=str(data["label"]),
            match_prefixes=prefixes,
            match_keywords=keywords,
        )
        self._populate_group_tree()
        self._refresh_live_preview()
        self._refresh_status()

    def _on_move_to_group_clicked(self) -> None:
        item = self.group_tree.currentItem()
        if item is None:
            return
        data = dict(item.data(0, ITEM_ROLE) or {})
        if data.get("kind") != "anim":
            return
        anim_name = str(data.get("name") or "")
        cat_id = self._current_category_id()
        rule = self._category_rule(cat_id)
        groups = list(rule.get("groups") or ()) if rule.get("mode") == "custom" else []
        if not groups:
            QMessageBox.information(
                self, "移到分组", "当前分类还没有自定义分组，请先点击「新建分组」。"
            )
            return
        choices = [f"{g['label']} ({g['id']})" for g in groups] + ["（移回未分组动作）"]
        chosen, ok = QInputDialog.getItem(
            self, "移到分组", f"将「{anim_name}」移入：", choices, 0, False
        )
        if not ok:
            return
        if chosen == "（移回未分组动作）":
            self.move_animation_to_group(anim_name, None)
        else:
            idx = choices.index(chosen)
            self.move_animation_to_group(anim_name, str(groups[idx]["id"]))

    def _move_tree_item(self, delta: int) -> None:
        item = self.group_tree.currentItem()
        if item is None:
            return
        data = dict(item.data(0, ITEM_ROLE) or {})
        kind = data.get("kind")
        if kind == "group":
            idx = self.group_tree.indexOfTopLevelItem(item)
            group_count = sum(
                1
                for i in range(self.group_tree.topLevelItemCount())
                if (self.group_tree.topLevelItem(i).data(0, ITEM_ROLE) or {}).get("kind")
                == "group"
            )
            target = idx + delta
            if 0 <= target < group_count:
                taken = self.group_tree.takeTopLevelItem(idx)
                self.group_tree.insertTopLevelItem(target, taken)
                self.group_tree.setCurrentItem(taken)
                self._sync_plan_from_group_tree(force_custom=True)
        elif kind == "anim" and item.parent() is not None:
            parent = item.parent()
            idx = parent.indexOfChild(item)
            target = idx + delta
            if 0 <= target < parent.childCount():
                taken = parent.takeChild(idx)
                parent.insertChild(target, taken)
                self.group_tree.setCurrentItem(taken)
                self._sync_plan_from_group_tree(force_custom=True)

    def _on_delete_group_clicked(self) -> None:
        item = self.group_tree.currentItem()
        if item is None:
            return
        data = dict(item.data(0, ITEM_ROLE) or {})
        if data.get("kind") != "group":
            return
        answer = QMessageBox.question(
            self,
            "删除分组",
            f"确定删除自定义分组「{data['label']}」？\n分组内的动作会安全退回「未分组动作」，不会删除任何动画文件。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.delete_group(str(data["id"]))

    def _on_seed_from_prefix_clicked(self) -> None:
        count = self.seed_groups_from_prefix()
        if count == 0:
            QMessageBox.information(
                self, "从默认前缀生成分组", "当前分类没有可按前缀拆分的动作。"
            )

    def _on_add_pinned_clicked(self) -> None:
        label, ok = QInputDialog.getText(
            self, "新建置顶收藏分组", "置顶分组名称（如「常用收藏」）："
        )
        if not ok or not label.strip():
            return
        picker = _PickAnimationsDialog(
            all_names=self._all_visible_names,
            aliases=self._plan["aliases"],
            preselected=set(),
            font_size=self._font_size,
            parent=self,
        )
        if picker.exec() == QDialog.DialogCode.Accepted:
            self.add_pinned_group(label.strip(), picker.selected_names())

    def _selected_pinned_group(self) -> dict[str, Any] | None:
        item = self.pinned_tree.currentItem()
        if item is None:
            return None
        data = dict(item.data(0, ITEM_ROLE) or {})
        gid = data.get("id") if data.get("kind") == "pinned_group" else data.get("group_id")
        if not gid:
            return None
        return next(
            (g for g in self._plan["pinned_groups"] if g.get("id") == gid), None
        )

    def _on_edit_pinned_items_clicked(self) -> None:
        grp = self._selected_pinned_group()
        if grp is None:
            return
        picker = _PickAnimationsDialog(
            all_names=self._all_visible_names,
            aliases=self._plan["aliases"],
            preselected=set(grp.get("items") or ()),
            font_size=self._font_size,
            parent=self,
        )
        if picker.exec() == QDialog.DialogCode.Accepted:
            self._plan = ag.upsert_pinned_group(
                self._plan,
                str(grp["id"]),
                label=str(grp["label"]),
                items=picker.selected_names(),
            )
            self._populate_pinned_tree()
            self._refresh_live_preview()
            self._refresh_status()

    def _on_rename_pinned_clicked(self) -> None:
        grp = self._selected_pinned_group()
        if grp is None:
            return
        new_label, ok = QInputDialog.getText(
            self, "重命名置顶分组", "新的名称：", text=str(grp["label"])
        )
        if ok and new_label.strip():
            self._plan = ag.upsert_pinned_group(
                self._plan,
                str(grp["id"]),
                label=new_label.strip(),
                items=list(grp.get("items") or ()),
            )
            self._populate_pinned_tree()
            self._refresh_live_preview()
            self._refresh_status()

    def _on_remove_pinned_clicked(self) -> None:
        item = self.pinned_tree.currentItem()
        if item is None:
            return
        data = dict(item.data(0, ITEM_ROLE) or {})
        if data.get("kind") == "pinned_item":
            gid = str(data.get("group_id") or "")
            name = str(data.get("name") or "")
            grp = next(
                (g for g in self._plan["pinned_groups"] if g.get("id") == gid), None
            )
            if grp is not None:
                remaining = [n for n in grp.get("items") or () if n != name]
                self._plan = ag.upsert_pinned_group(
                    self._plan, gid, label=str(grp["label"]), items=remaining
                )
                self._populate_pinned_tree()
                self._refresh_live_preview()
                self._refresh_status()
        elif data.get("kind") == "pinned_group":
            self.remove_pinned_group(str(data.get("id") or ""))

    def _on_reset_draft(self) -> None:
        answer = QMessageBox.question(
            self,
            "恢复默认素材分组",
            "将草稿重置为默认自动分组？（点击「保存并生效」后才会写入磁盘，不会改动原始动画文件。）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._plan = ag.empty_character_plan()
        self._populate_categories()
        self._refresh_category_controls()
        self._populate_group_tree()
        self._populate_pinned_tree()
        self._refresh_live_preview()
        self._refresh_status()

    def _on_save_clicked(self) -> None:
        if self.save_changes():
            self.accept()


__all__ = ["AnimationGroupsEditorDialog"]
