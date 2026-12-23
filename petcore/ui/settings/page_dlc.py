"""「资源与 DLC」设置页：统一清单发现、单包下载/更新/卸载与本地模型托管一条龙。"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QRect, QThread, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QWidget,
)

from ... import paths
from ...dlc import installers as dlc_installers
from ...dlc import model as dlc_model
from ...dlc import state as dlc_state
from ...dlc.llm_service import LlmStatus, LocalLlmService
from ...mods import state as mods_state
from ...mods import url_install
from ...net import aboutme_repo
from ...net import dlc as net_dlc
from ...net.github_mirrors import read_mirror_config
from ...net.local_llm import pick_free_port, probe_health
from ...platform.llm_hardware import probe_hardware
from ..download_progress import DownloadPanel, format_bytes
from ..external_links import DLC_INDEX_FALLBACKS, DLC_INDEX_URL, WATT_TOOLKIT_URL
from .base import SettingsPage, make_button, make_checkbox, register_search_terms
from .dlc_install_dialog import prompt_dlc_install_location
from .style import DARK, LIGHT, is_dark

FILTER_ALL = ""
PROGRESS_INTERVAL_S = 0.1
_ORPHAN_JOBS: set[QThread] = set()
_DLC_ROLE_STATE = int(Qt.ItemDataRole.UserRole) + 1
_DLC_ROLE_BADGE = int(Qt.ItemDataRole.UserRole) + 2
_DLC_ROLE_TEXT = int(Qt.ItemDataRole.UserRole) + 3


def _badge_palette(state: str, dark: bool) -> tuple[str, str]:
    colors = DARK if dark else LIGHT
    if state == dlc_model.STATE_INSTALLED:
        return colors["badge_ok_bg"], colors["badge_ok_fg"]
    if state == dlc_model.STATE_AVAILABLE:
        return colors["badge_off_bg"], colors["badge_off_fg"]
    if state == dlc_model.STATE_UPDATE:
        return colors["badge_update_bg"], colors["badge_update_fg"]
    if state == dlc_model.STATE_NEW:
        return colors["badge_new_bg"], colors["badge_new_fg"]
    return colors["badge_neutral_bg"], colors["badge_neutral_fg"]


class _DlcStatusDelegate(QStyledItemDelegate):
    """在列表行左侧绘制淡雅圆角状态徽标，右侧保留资源说明。"""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        state = str(index.data(_DLC_ROLE_STATE) or "")
        badge = str(index.data(_DLC_ROLE_BADGE) or "")
        rest = str(index.data(_DLC_ROLE_TEXT) or "")
        if not state or not badge:
            super().paint(painter, option, index)
            return

        view_opt = QStyleOptionViewItem(option)
        self.initStyleOption(view_opt, index)
        widget = view_opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        painter.save()
        background_opt = QStyleOptionViewItem(view_opt)
        background_opt.text = ""
        style.drawControl(
            QStyle.ControlElement.CE_ItemViewItem, background_opt, painter, widget
        )
        painter.restore()

        dark = is_dark()
        colors = DARK if dark else LIGHT
        bg_hex, fg_hex = _badge_palette(state, dark)
        selected = bool(view_opt.state & QStyle.StateFlag.State_Selected)
        enabled = bool(view_opt.state & QStyle.StateFlag.State_Enabled)
        if not enabled:
            text_color = colors["disabled"]
        elif selected:
            text_color = colors["title"]
        else:
            text_color = colors["label"]

        rect = option.rect.adjusted(10, 0, -10, 0)
        if rect.width() <= 0:
            return
        info_font = QFont(view_opt.font)
        info_metrics = QFontMetrics(info_font)
        badge_font = QFont(info_font)
        badge_font.setWeight(QFont.Weight.DemiBold)
        badge_metrics = QFontMetrics(badge_font)
        badge_height = min(max(16, rect.height() - 4), badge_metrics.height() + 4)
        badge_width = badge_metrics.horizontalAdvance(badge) + 14
        badge_rect = QRect(
            rect.left(),
            rect.top() + max(0, (rect.height() - badge_height) // 2),
            min(badge_width, rect.width()),
            badge_height,
        )

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(bg_hex))
        painter.drawRoundedRect(badge_rect, 6, 6)
        painter.setFont(badge_font)
        painter.setPen(QColor(fg_hex))
        painter.drawText(
            badge_rect.adjusted(0, 0, 0, -1),
            Qt.AlignmentFlag.AlignCenter,
            badge_metrics.elidedText(
                badge, Qt.TextElideMode.ElideRight, badge_rect.width() - 8
            ),
        )

        rest_left = badge_rect.right() + 9
        rest_width = rect.right() - rest_left + 1
        if rest_width > 0:
            painter.setFont(info_font)
            painter.setPen(QColor(text_color))
            painter.drawText(
                QRect(rest_left, rect.top(), rest_width, rect.height()),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                info_metrics.elidedText(rest, Qt.TextElideMode.ElideRight, rest_width),
            )
        painter.restore()


class _CancellableThread(QThread):
    def __init__(self) -> None:
        super().__init__()
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()
        self.requestInterruption()

    def cancelled(self) -> bool:
        return self._cancel.is_set() or self.isInterruptionRequested()


class _DlcIndexJob(_CancellableThread):
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, urls, root: Path, custom_url: str, force: bool, fetcher=None) -> None:
        super().__init__()
        self._urls = tuple(urls)
        self._root = Path(root)
        self._custom_url = str(custom_url or "")
        self._force = bool(force)
        self._fetcher = fetcher

    def run(self) -> None:
        try:
            if callable(self._fetcher):
                result = self._fetcher(
                    self._urls,
                    self._root,
                    custom_url=self._custom_url,
                    force=self._force,
                    cancel=self.cancelled,
                )
            else:
                result = net_dlc.fetch_dlc_index(
                    self._urls,
                    self._root,
                    custom_url=self._custom_url,
                    force=self._force,
                    cancel=self.cancelled,
                )
        except Exception as exc:  # noqa: BLE001
            if not self.cancelled():
                self.failed.emit(str(exc) or type(exc).__name__)
            return
        if not self.cancelled():
            self.done.emit(result)


class _DlcInstallJob(_CancellableThread):
    done = Signal(object)
    progress = Signal(object, object)
    phase = Signal(str)

    def __init__(
        self,
        *,
        root: Path,
        cache_root: Path,
        item: dlc_model.DlcItem,
        models_dir: Path,
        install_base_dir: Path,
        allow_feature: bool,
        connections: int,
        mirror_policy: str,
        custom_mirror_prefix: str,
        local_file_root: Path | None,
        downloader=None,
    ) -> None:
        super().__init__()
        self._root = Path(root)
        self._cache_root = Path(cache_root)
        self._item = item
        self._models_dir = Path(models_dir)
        self._install_base_dir = Path(install_base_dir)
        self._allow_feature = bool(allow_feature)
        self._connections = int(connections)
        self._mirror_policy = str(mirror_policy or "auto")
        self._custom_mirror_prefix = str(custom_mirror_prefix or "")
        self._local_file_root = local_file_root
        self._downloader = downloader
        self._last_emit = 0.0

    def _emit_progress(self, done: int, total: int) -> None:
        now = time.monotonic()
        finished = total > 0 and done >= total
        if not finished and now - self._last_emit < PROGRESS_INTERVAL_S:
            return
        self._last_emit = now
        if not self.cancelled():
            self.progress.emit(int(done), int(total))

    def run(self) -> None:
        try:
            if self._item.kind == dlc_model.KIND_LOCAL_LLM_MODEL:
                dest_dir = self._install_base_dir / self._item.id
            else:
                dest_dir = paths.cache_dir(self._root, "dlc", "downloads", self._item.id)
            if callable(self._downloader):
                downloaded = self._downloader(
                    self._item,
                    dest_dir,
                    connections=self._connections,
                    mirror_policy=self._mirror_policy,
                    custom_mirror_prefix=self._custom_mirror_prefix,
                    progress=self._emit_progress,
                    cancel=self.cancelled,
                    local_file_root=self._local_file_root,
                )
            else:
                downloaded = net_dlc.download_dlc_item(
                    self._item,
                    dest_dir,
                    connections=self._connections,
                    mirror_policy=self._mirror_policy,
                    custom_mirror_prefix=self._custom_mirror_prefix,
                    progress=self._emit_progress,
                    cancel=self.cancelled,
                    local_file_root=self._local_file_root,
                )
            if self.cancelled():
                return
            target_preview = self._install_base_dir / dlc_installers.target_subdir_for_item(self._item)
            self.phase.emit(f"正在校验并安装到 {target_preview}…")
            outcome = dlc_installers.install_dlc_item(
                self._root,
                self._item,
                Path(downloaded),
                allow_feature=self._allow_feature,
                models_dir=self._models_dir,
                install_base_dir=self._install_base_dir,
                reload_mods=None,
            )
        except Exception as exc:  # noqa: BLE001
            outcome = dlc_installers.DlcActionOutcome(
                False, str(exc) or type(exc).__name__, item_id=self._item.id
            )
        if not self.cancelled() or outcome.ok:
            self.done.emit(outcome)


class _AboutmeOneStopJob(_CancellableThread):
    multi_progress = Signal(int, int, object, float, str)
    phase = Signal(str)
    done = Signal(bool, str, str, str)

    def __init__(
        self,
        *,
        url: str,
        root: Path,
        install_base_dir: Path,
        all_actions: bool,
        mirror_policy: str,
        custom_mirror_prefix: str,
    ) -> None:
        super().__init__()
        self._url = str(url)
        self._root = Path(root)
        self._install_base_dir = Path(install_base_dir)
        self._all_actions = bool(all_actions)
        self._mirror_policy = str(mirror_policy or "auto")
        self._custom_mirror_prefix = str(custom_mirror_prefix or "")
        self._last_emit = 0.0

    def _on_bytes(
        self, done_items: int, total_items: int, done_bytes: int, frac: float, label: str
    ) -> None:
        now = time.monotonic()
        if frac < 1.0 and now - self._last_emit < PROGRESS_INTERVAL_S and done_items == 0:
            return
        self._last_emit = now
        if not self.cancelled():
            self.multi_progress.emit(
                int(done_items), int(total_items), int(done_bytes), float(frac), str(label)
            )

    def run(self) -> None:
        temp_path: Path | None = None
        try:
            temp_path, preview = url_install.fetch_tree(
                self._url,
                root=self._root,
                byte_progress=self._on_bytes,
                cancel=self.cancelled,
                all_actions=self._all_actions,
                mirror_policy=self._mirror_policy,
                custom_mirror_prefix=self._custom_mirror_prefix,
            )
            if self.cancelled():
                return
            target = self._install_base_dir / preview.package_id
            self.phase.emit(f"正在生成角色包并安装到 {target}…")
            ok, message = url_install.install_tree(
                temp_path,
                root=self._root,
                preview=preview,
                mods_dir=self._install_base_dir,
            )
            char_id = preview.package_id.removeprefix("character.")
            self.done.emit(bool(ok), str(message), char_id, str(target) if ok else "")
        except url_install.UrlInstallError as exc:
            self.done.emit(False, str(exc), "", "")
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, str(exc) or type(exc).__name__, "", "")
        finally:
            url_install.discard(temp_path)


class DlcPage(SettingsPage):
    title = "资源与 DLC"
    _llm_status_changed = Signal()

    def __init__(
        self,
        host,
        parent=None,
        *,
        index_fetcher=None,
        downloader=None,
        llm_service: LocalLlmService | None = None,
    ) -> None:
        super().__init__(host, parent)
        self._root = Path(str(getattr(host, "root", None) or Path.cwd()))
        self._cache_root = paths.cache_root() or self._root
        self._index_fetcher = index_fetcher or getattr(host, "dlc_fetcher", None)
        self._downloader = downloader or getattr(host, "dlc_downloader", None)
        self._result: net_dlc.DlcIndexResult | None = None
        self._items: list[dlc_model.DlcItem] = []
        self._state = dlc_state.sync_with_disk(self._root)
        self._installed_map: dict[str, dict] = dlc_state.effective_installed_map(
            self._root, self._state, index_items=self._items
        )
        self._jobs: list[QThread] = []
        self._aboutme_job: _AboutmeOneStopJob | None = None
        self._pending_activate_char = False
        self._pending_activate_after = False
        self._pending_activate_item: dlc_model.DlcItem | None = None
        self._pending_grant_feature_permission = False
        self._reloading = False
        self._pending_aboutme_activate = False
        self._aboutme_reloading = False
        self._last_aboutme_char_id = ""
        self._last_aboutme_dir = ""
        self._busy = False
        self._loaded_once = False
        self._disposed = False

        config = self._config()
        self._initial_index_url = str(config.get("dlc_index_url") or "").strip() if config else ""
        self._initial_dlc_install_dir = (
            str(config.get("dlc_install_dir") or "").strip() if config else ""
        )
        self._initial_models_dir = str(config.get("local_llm_models_dir") or "").strip() if config else ""
        self._initial_runtime_path = str(config.get("local_llm_runtime_path") or "").strip() if config else ""
        self._initial_active_model = str(config.get("local_llm_active_model_id") or "").strip() if config else ""
        self._initial_autostart = bool(config.get("local_llm_autostart")) if config else False

        self._llm = llm_service or getattr(host, "local_llm", None) or self._fallback_llm_service()
        self._llm_status_changed.connect(self._refresh_llm_status)
        self._llm_unsub = self._llm.subscribe(self._on_llm_status_signal)

        self.add_note(
            "官方角色素材包、本地大模型、功能扩展与小游戏 DLC 均在这里按需下载、更新与管理。"
            "所有包体都会校验 SHA-256，不会写进初始安装包。"
            "若 GitHub 下载较慢或超时，推荐安装 Watt Toolkit 开启 GitHub 加速，或在「常规 → 下载镜像」切换镜像。"
        )

        # ------------------------------------------------------------ 目录卡片
        catalog_card = self.section("官方资源与 DLC 目录")
        controls = QWidget(self)
        controls_layout = QHBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(8)
        self.search_field = QLineEdit(controls)
        self.search_field.setObjectName("dlcSearch")
        self.search_field.setMinimumWidth(100)
        self.search_field.setPlaceholderText("搜索名称、id 或说明")
        self.search_field.setClearButtonEnabled(True)
        self.search_field.textChanged.connect(lambda _t: self._refresh_list())

        self.category_combo = QComboBox(controls)
        self.category_combo.setObjectName("dlcCategory")
        self.category_combo.setAccessibleName("资源分类")
        self.category_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.category_combo.setMinimumContentsLength(6)
        for key, label in dlc_model.CATEGORY_LABELS.items():
            self.category_combo.addItem(label, key)
        self.category_combo.currentIndexChanged.connect(lambda _i: self._refresh_list())

        self.refresh_button = make_button("刷新", controls)
        self.refresh_button.setObjectName("dlcRefresh")
        self.refresh_button.clicked.connect(lambda: self.refresh(force=True))
        controls_layout.addWidget(self.search_field, 1)
        controls_layout.addWidget(self.category_combo)
        controls_layout.addWidget(self.refresh_button)
        catalog_card.add_row(
            "筛选",
            controls,
            "新上架与可更新的包会优先排在前面；离线时继续保留本地缓存。",
            expand=True,
        )

        self.source_label = QLabel("正在等待读取官方清单…", self)
        self.source_label.setObjectName("settingHint")
        self.source_label.setWordWrap(True)
        self.source_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        catalog_card.add_widget(self.source_label)

        self.dlc_list = QListWidget(self)
        self.dlc_list.setObjectName("dlcList")
        self.dlc_list.setAccessibleName("资源与 DLC 列表")
        self.dlc_list.setMinimumWidth(120)
        self.dlc_list.setMinimumHeight(200)
        self.dlc_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.dlc_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.dlc_list.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.dlc_list.setItemDelegate(_DlcStatusDelegate(self.dlc_list))
        self.dlc_list.currentRowChanged.connect(lambda _r: self._update_detail())
        catalog_card.add_widget(self.dlc_list)

        self.detail_label = QLabel("选择上方资源查看版本、体积、空间要求与操作。", self)
        self.detail_label.setObjectName("settingHint")
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        catalog_card.add_widget(self.detail_label)

        self.primary_button = make_button("下载并安装", self, primary=True)
        self.primary_button.setObjectName("dlcPrimaryButton")
        self.primary_button.clicked.connect(self._on_primary_clicked)

        self.uninstall_button = make_button("卸载", self)
        self.uninstall_button.setObjectName("dlcUninstallButton")
        self.uninstall_button.clicked.connect(self._on_uninstall_clicked)

        self.open_dir_button = make_button("打开目录", self)
        self.open_dir_button.clicked.connect(self._on_open_dir_clicked)

        self.github_link_button = make_button("打开 GitHub", self)
        self.github_link_button.clicked.connect(lambda: self._open_item_link("github"))

        self.quark_link_button = make_button("夸克网盘", self)
        self.quark_link_button.clicked.connect(lambda: self._open_item_link("quark"))

        self.watt_toolkit_button = make_button("下载 Watt Toolkit", self)
        self.watt_toolkit_button.setObjectName("dlcWattToolkitButton")
        self.watt_toolkit_button.setToolTip(
            "推荐：开源免费工具 Watt Toolkit（原 Steam++），在「网络加速」勾选 GitHub 即可加速下载"
        )
        self.watt_toolkit_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(WATT_TOOLKIT_URL))
        )

        catalog_card.add_buttons(
            [
                self.primary_button,
                self.uninstall_button,
                self.open_dir_button,
            ]
        )
        catalog_card.add_buttons(
            [
                self.github_link_button,
                self.quark_link_button,
            ]
        )
        catalog_card.add_row(
            "GitHub 加速",
            self.watt_toolkit_button,
            "若 GitHub 资源清单或包体下载慢/超时，推荐安装免费开源工具 Watt Toolkit（原 Steam++）并勾选 GitHub 一键加速。",
            search_keys=("Watt Toolkit", "Steam++", "GitHub 加速", "下载加速"),
        )

        self.progress_panel = DownloadPanel(
            self, with_cancel=True, object_name="dlcProgress", accessible_name="DLC 下载进度"
        )
        self.progress_panel.cancel_requested.connect(self.cancel_download)
        catalog_card.add_widget(self.progress_panel)

        self.action_status = QLabel("", self)
        self.action_status.setObjectName("settingHint")
        self.action_status.setWordWrap(True)
        self.action_status.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        catalog_card.add_widget(self.action_status)

        dlc_dir_row = QWidget(self)
        dlc_dir_layout = QHBoxLayout(dlc_dir_row)
        dlc_dir_layout.setContentsMargins(0, 0, 0, 0)
        dlc_dir_layout.setSpacing(8)
        self.dlc_install_dir_edit = QLineEdit(dlc_dir_row)
        self.dlc_install_dir_edit.setObjectName("dlcInstallDir")
        self.dlc_install_dir_edit.setMinimumWidth(100)
        self.dlc_install_dir_edit.setReadOnly(True)
        self.dlc_install_dir_edit.setPlaceholderText(
            f"默认（{self._root / 'mods'} / {self._root / 'dlc'}）"
        )
        self.dlc_install_dir_edit.setText(self._initial_dlc_install_dir)
        self.dlc_dir_choose = make_button("更改目录…", dlc_dir_row)
        self.dlc_dir_choose.clicked.connect(self._choose_dlc_install_dir)
        self.dlc_dir_open = make_button("打开", dlc_dir_row)
        self.dlc_dir_open.clicked.connect(self._open_dlc_install_dir)
        self.dlc_dir_reset = make_button("恢复默认", dlc_dir_row)
        self.dlc_dir_reset.clicked.connect(self._reset_dlc_install_dir)
        dlc_dir_layout.addWidget(self.dlc_install_dir_edit, 1)
        dlc_dir_layout.addWidget(self.dlc_dir_choose)
        dlc_dir_layout.addWidget(self.dlc_dir_open)
        dlc_dir_layout.addWidget(self.dlc_dir_reset)
        catalog_card.add_row(
            "DLC 默认安装目录",
            dlc_dir_row,
            "下载 DLC 时弹出位置选择窗口的默认位置；留空则按类型放入数据目录的 mods / dlc。",
            search_keys=("DLC 默认安装目录", "安装位置", "安装目录", "路径"),
            expand=True,
        )

        # ------------------------------------------------------------ aboutme 一条龙
        aboutme_card = self.section("aboutme 角色包（一键下载即用）")
        aboutme_pick_row = QWidget(self)
        ap_layout = QHBoxLayout(aboutme_pick_row)
        ap_layout.setContentsMargins(0, 0, 0, 0)
        ap_layout.setSpacing(8)
        self.aboutme_combo = QComboBox(aboutme_pick_row)
        self.aboutme_combo.setObjectName("dlcAboutmeCombo")
        self.aboutme_combo.setAccessibleName("aboutme 角色包")
        self.aboutme_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.aboutme_combo.setMinimumContentsLength(10)
        self.aboutme_combo.setMinimumWidth(120)
        self.aboutme_combo.currentIndexChanged.connect(lambda _i: self._update_aboutme_buttons())
        self.aboutme_install_button = make_button("下载并安装", aboutme_pick_row, primary=True)
        self.aboutme_install_button.setObjectName("dlcAboutmeInstallButton")
        self.aboutme_install_button.clicked.connect(lambda: self.start_aboutme_install())
        ap_layout.addWidget(self.aboutme_combo, 1)
        ap_layout.addWidget(self.aboutme_install_button)
        aboutme_card.add_row(
            "选择角色",
            aboutme_pick_row,
            "选好角色点「下载并安装」并确认目录即可直接切换使用（支持 GPT / Claude / Gemini / Qwen 等）。"
            "素材许可 CC BY-NC-SA 4.0，二创须署名。",
            search_keys=("aboutme", "GPT 动作包", "角色包", "动作包", "一键下载"),
            expand=True,
        )

        self.aboutme_all_check = make_checkbox(self)
        aboutme_card.add_row(
            "下载全部动作",
            self.aboutme_all_check,
            "默认只下常用动作（待机/移动/点击/拖拽/工作 + 2 个随机，约 8 张精灵表、几秒即用）；勾选后下载整包。",
        )

        self.aboutme_switch_button = make_button("切换为当前角色", self)
        self.aboutme_switch_button.setObjectName("dlcAboutmeSwitchButton")
        self.aboutme_switch_button.clicked.connect(self._switch_aboutme_character)
        self.aboutme_open_dir_button = make_button("打开安装目录", self)
        self.aboutme_open_dir_button.setObjectName("dlcAboutmeOpenDirButton")
        self.aboutme_open_dir_button.clicked.connect(self._open_aboutme_dir)
        self.aboutme_spawn_button = make_button("用该角色生成子宠", self)
        self.aboutme_spawn_button.setObjectName("dlcAboutmeSpawnButton")
        self.aboutme_spawn_button.clicked.connect(self._spawn_aboutme_character)
        aboutme_card.add_buttons(
            [
                self.aboutme_switch_button,
                self.aboutme_spawn_button,
            ]
        )
        aboutme_card.add_buttons([self.aboutme_open_dir_button])

        self.aboutme_progress = DownloadPanel(
            self,
            with_cancel=True,
            object_name="dlcAboutmeProgress",
            accessible_name="aboutme 角色下载进度",
        )
        self.aboutme_progress.cancel_requested.connect(self.cancel_aboutme_download)
        aboutme_card.add_widget(self.aboutme_progress)

        self.aboutme_status = QLabel("", self)
        self.aboutme_status.setObjectName("settingHint")
        self.aboutme_status.setWordWrap(True)
        self.aboutme_status.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        aboutme_card.add_widget(self.aboutme_status)

        # ------------------------------------------------------------ 本地模型一条龙
        llm_card = self.section("本地模型一条龙托管")
        self.hardware_label = QLabel("", self)
        self.hardware_label.setObjectName("settingHint")
        self.hardware_label.setWordWrap(True)
        llm_card.add_row("硬件与磁盘", self.hardware_label, expand=True)

        models_dir_row = QWidget(self)
        mdir_layout = QHBoxLayout(models_dir_row)
        mdir_layout.setContentsMargins(0, 0, 0, 0)
        mdir_layout.setSpacing(8)
        self.models_dir_edit = QLineEdit(models_dir_row)
        self.models_dir_edit.setObjectName("localLlmModelsDir")
        self.models_dir_edit.setMinimumWidth(100)
        self.models_dir_edit.setReadOnly(True)
        self.models_dir_choose = make_button("更改目录…", models_dir_row)
        self.models_dir_choose.clicked.connect(self._choose_models_dir)
        self.models_dir_open = make_button("打开", models_dir_row)
        self.models_dir_open.clicked.connect(self._open_models_dir)
        mdir_layout.addWidget(self.models_dir_edit, 1)
        mdir_layout.addWidget(self.models_dir_choose)
        mdir_layout.addWidget(self.models_dir_open)
        llm_card.add_row(
            "模型目录",
            models_dir_row,
            "清单下载的大模型放这里（默认走缓存盘且不会被「清空缓存」删除）。",
            expand=True,
        )

        runtime_row = QWidget(self)
        rt_layout = QHBoxLayout(runtime_row)
        rt_layout.setContentsMargins(0, 0, 0, 0)
        rt_layout.setSpacing(8)
        self.runtime_label = QLineEdit(runtime_row)
        self.runtime_label.setObjectName("localLlmRuntimePath")
        self.runtime_label.setMinimumWidth(100)
        self.runtime_label.setReadOnly(True)
        self.runtime_label.setPlaceholderText("尚未配置（可在上方列表下载 llama.cpp 运行时，或手动选择）")
        self.runtime_choose = make_button("选择已有运行时…", runtime_row)
        self.runtime_choose.clicked.connect(self._choose_runtime_binary)
        rt_layout.addWidget(self.runtime_label, 1)
        rt_layout.addWidget(self.runtime_choose)
        llm_card.add_row("推理运行时", runtime_row, expand=True)

        model_row = QWidget(self)
        m_layout = QHBoxLayout(model_row)
        m_layout.setContentsMargins(0, 0, 0, 0)
        m_layout.setSpacing(8)
        self.local_model_combo = QComboBox(model_row)
        self.local_model_combo.setObjectName("localLlmModelCombo")
        self.local_model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.local_model_combo.setMinimumContentsLength(10)
        self.local_model_combo.setMinimumWidth(120)
        self.local_model_combo.currentIndexChanged.connect(self._on_active_model_changed)
        self.add_gguf_button = make_button("添加本地 GGUF…", model_row)
        self.add_gguf_button.setObjectName("addLocalGgufButton")
        self.add_gguf_button.clicked.connect(self._bind_local_gguf)
        self.unbind_gguf_button = make_button("移除", model_row)
        self.unbind_gguf_button.clicked.connect(self._remove_selected_local_model)
        m_layout.addWidget(self.local_model_combo, 1)
        m_layout.addWidget(self.add_gguf_button)
        m_layout.addWidget(self.unbind_gguf_button)
        llm_card.add_row(
            "已就绪模型",
            model_row,
            "支持从上方清单下载，或直接绑定电脑上已有的 .gguf 文件（移除只解绑、不删原文件）。",
            expand=True,
        )

        self.auto_select_api_check = make_checkbox(self)
        self.auto_select_api_check.setChecked(True)
        llm_card.add_row(
            "启动后设为对话服务",
            self.auto_select_api_check,
            "服务就绪后自动写入 api.json（http://127.0.0.1:9931）并切换为当前 AI 对话服务。",
        )

        self.autostart_llm_check = make_checkbox(self)
        self.autostart_llm_check.setChecked(self._initial_autostart)
        self.autostart_llm_check.toggled.connect(self._on_autostart_toggled)
        llm_card.add_row(
            "随桌宠自动启动本地模型",
            self.autostart_llm_check,
            "默认关闭；开启后会在启动桌宠时自动拉起上面选中的模型（注意内存占用）。",
        )

        self.llm_status_label = QLabel("", self)
        self.llm_status_label.setObjectName("settingHint")
        self.llm_status_label.setWordWrap(True)
        llm_card.add_widget(self.llm_status_label)

        self.start_llm_button = make_button("启动本地模型", self, primary=True)
        self.start_llm_button.setObjectName("startLocalLlmButton")
        self.start_llm_button.clicked.connect(self._start_llm)
        self.stop_llm_button = make_button("停止", self)
        self.stop_llm_button.setObjectName("stopLocalLlmButton")
        self.stop_llm_button.clicked.connect(self._stop_llm)
        self.open_llm_log_button = make_button("查看运行日志", self)
        self.open_llm_log_button.clicked.connect(self._open_llm_log)
        llm_card.add_buttons(
            [self.start_llm_button, self.stop_llm_button, self.open_llm_log_button]
        )

        # ------------------------------------------------------------ 清单源
        source_card = self.section("清单地址（高级）")
        self.index_url_edit = QLineEdit(self)
        self.index_url_edit.setObjectName("dlcIndexUrl")
        self.index_url_edit.setPlaceholderText("留空使用官方清单")
        self.index_url_edit.setText(self._initial_index_url)
        self.index_url_edit.textChanged.connect(lambda _t: self.changed.emit())
        source_card.add_row(
            "自定义清单地址",
            self.index_url_edit,
            "可填写测试/镜像 dlc-index.json 地址（支持 https:// 或 file://）；留空使用官方清单。",
            expand=True,
        )
        self.reset_index_button = make_button("恢复官方清单", self)
        self.reset_index_button.clicked.connect(self._reset_index_url)
        source_card.add_buttons([self.reset_index_button])

        register_search_terms(
            self.search_field,
            "角色素材",
            "素材包",
            "本地模型",
            "小游戏",
            "DLC",
        )
        self._load_cached_if_present()
        self._refresh_aboutme_ui()
        self._refresh_llm_panel()
        self._update_detail()

    # ------------------------------------------------------------ 内部工具
    def _config(self):
        return getattr(self.host, "config", None)

    def _fallback_llm_service(self) -> LocalLlmService:
        return LocalLlmService(
            self._root,
            config=self._config(),
            port_picker=pick_free_port,
            health_probe=probe_health,
            hardware_probe=probe_hardware,
        )

    def _effective_dlc_install_dir(self, item: dlc_model.DlcItem | None = None) -> Path:
        if item is not None:
            record = self._state.installed.get(item.id)
            if isinstance(record, dict) and record.get("install_dir"):
                existing = Path(str(record["install_dir"]))
                if existing.exists():
                    return existing.parent
            kind = item.kind
        else:
            kind = dlc_model.KIND_STANDALONE_DLC
        configured_dlc = (
            self.dlc_install_dir_edit.text().strip()
            if hasattr(self, "dlc_install_dir_edit")
            else self._initial_dlc_install_dir
        )
        configured_models = (
            self.models_dir_edit.text().strip()
            if hasattr(self, "models_dir_edit")
            else self._initial_models_dir
        )
        return dlc_installers.default_install_base_dir(
            self._root,
            kind,
            cache_root=self._cache_root,
            dlc_install_dir=configured_dlc,
            models_dir=configured_models,
        )

    def _effective_models_dir(self) -> Path:
        configured = self.models_dir_edit.text().strip() if hasattr(self, "models_dir_edit") else self._initial_models_dir
        return dlc_installers.default_models_dir(
            self._root, cache_root=self._cache_root, configured=configured
        )

    def _apply_remembered_dir(self, kind: str, chosen: Path) -> None:
        config = self._config()
        dialog = self._settings_dialog()
        value = str(Path(chosen))
        if kind == dlc_model.KIND_LOCAL_LLM_MODEL:
            self.models_dir_edit.setText(value)
            if config is not None:
                config.set("local_llm_models_dir", value)
            self._initial_models_dir = value
            if dialog is not None and hasattr(dialog, "commit_external_key"):
                dialog.commit_external_key("local_llm_models_dir", value)
            self._refresh_llm_panel()
        else:
            self.dlc_install_dir_edit.setText(value)
            if config is not None:
                config.set("dlc_install_dir", value)
            self._initial_dlc_install_dir = value
            if dialog is not None and hasattr(dialog, "commit_external_key"):
                dialog.commit_external_key("dlc_install_dir", value)
        self.changed.emit()

    def _settings_dialog(self):
        parent = self.parentWidget()
        while parent is not None:
            if hasattr(parent, "commit_external_key"):
                return parent
            parent = parent.parentWidget()
        return None

    def _choose_dlc_install_dir(self) -> None:
        current = self.dlc_install_dir_edit.text().strip() or str(self._root / "mods")
        chosen = QFileDialog.getExistingDirectory(self, "选择 DLC 默认安装目录", current)
        if not chosen:
            return
        value = str(Path(chosen))
        self.dlc_install_dir_edit.setText(value)
        config = self._config()
        if config is not None:
            config.set("dlc_install_dir", value)
        self.changed.emit()

    def _open_dlc_install_dir(self) -> None:
        raw = self.dlc_install_dir_edit.text().strip()
        target = Path(raw) if raw else (self._root / "mods")
        target.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _reset_dlc_install_dir(self) -> None:
        self.dlc_install_dir_edit.setText("")
        config = self._config()
        if config is not None:
            config.set("dlc_install_dir", "")
        self.changed.emit()

    def _local_file_root(self) -> Path | None:
        return self._result.local_file_root if self._result is not None else None

    def _index_urls(self) -> tuple[str, ...]:
        return (DLC_INDEX_URL, *DLC_INDEX_FALLBACKS)

    def _load_cached_if_present(self) -> None:
        cache_dir = paths.cache_dir(self._root, "dlc")
        cache_file = cache_dir / "dlc-index.json"
        if not cache_file.is_file():
            return
        meta = net_dlc._read_meta(cache_dir / "dlc-index.meta.json")  # noqa: SLF001
        loopback = net_dlc._is_loopback_http(str(meta.get("url") or ""))  # noqa: SLF001
        try:
            index = dlc_model.parse_dlc_index(
                cache_file.read_bytes(),
                url_validator=lambda u, k: net_dlc.is_allowed_dlc_url(
                    u, k, allow_file=False, allow_loopback_http=loopback
                ),
            )
            self._items = list(index.items)
            self._refresh_list()
            self.source_label.setText(f"已加载本地缓存清单 · 共 {len(self._items)} 项（可点「刷新」同步远端）")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 生命周期
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._refresh_llm_panel()
        if self._loaded_once:
            return
        self._loaded_once = True
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
        has_custom = bool(self.index_url_edit.text().strip())
        has_injected = (
            self._index_fetcher is not None
            and self._index_fetcher is not getattr(self.host, "dlc_fetcher", None)
        ) or getattr(self.host, "dlc_fetcher", None) is not None
        if not is_offscreen or has_custom or has_injected:
            self.refresh(force=False)

    def dispose(self) -> None:
        self._disposed = True
        if self._llm_unsub is not None:
            try:
                self._llm_unsub()
            except Exception:  # noqa: BLE001
                pass
            self._llm_unsub = None
        for job in [*self._jobs, *([self._aboutme_job] if self._aboutme_job is not None else ())]:
            try:
                cancel = getattr(job, "cancel", None)
                if callable(cancel):
                    cancel()
                for sig_name in ("done", "failed", "progress", "phase", "multi_progress"):
                    sig = getattr(job, sig_name, None)
                    if sig is not None:
                        sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        self._jobs.clear()
        self._aboutme_job = None
        super().dispose()

    def _track(self, job: QThread) -> None:
        self._jobs.append(job)
        _ORPHAN_JOBS.add(job)
        registry = getattr(self.host, "market_jobs", None)
        if registry is not None:
            registry.submit(job)

        def _finished() -> None:
            _ORPHAN_JOBS.discard(job)
            if job in self._jobs:
                self._jobs.remove(job)
            try:
                job.deleteLater()
            except RuntimeError:
                pass
            if not self._jobs and self._busy and not self._disposed and not self._reloading:
                self._busy = False
                self._sync_busy_ui()
                self.progress_panel.fail("已取消；已下载的字节保留，下次续传。")

        job.finished.connect(_finished)

    # ------------------------------------------------------------ 刷新清单
    def refresh(self, *, blocking: bool = False, force: bool = True) -> None:
        if self._disposed or self._busy:
            return
        self._busy = True
        self._sync_busy_ui()
        self.source_label.setText("正在获取官方资源与 DLC 清单…")
        custom = self.index_url_edit.text().strip()
        if blocking:
            try:
                if callable(self._index_fetcher):
                    result = self._index_fetcher(
                        self._index_urls(), self._root, custom_url=custom, force=force
                    )
                else:
                    result = net_dlc.fetch_dlc_index(
                        self._index_urls(), self._root, custom_url=custom, force=force
                    )
            except Exception as exc:  # noqa: BLE001
                self._busy = False
                self._sync_busy_ui()
                self.source_label.setText(
                    f"读取清单失败：{exc}（推荐安装 Watt Toolkit 开启 GitHub 加速，或在「常规 → 下载镜像」切换镜像）"
                )
                return
            self._apply_index_result(result)
            return

        job = _DlcIndexJob(
            self._index_urls(), self._root, custom, force, fetcher=self._index_fetcher
        )
        self._track(job)
        job.done.connect(self._apply_index_result)
        job.failed.connect(self._on_index_failed)
        job.start()

    def _on_index_failed(self, message: str) -> None:
        if self._disposed:
            return
        self._busy = False
        self._sync_busy_ui()
        self.source_label.setText(
            f"读取清单失败：{message}（推荐安装 Watt Toolkit 开启 GitHub 加速，或在「常规 → 下载镜像」切换镜像）"
        )

    def _apply_index_result(self, result: net_dlc.DlcIndexResult) -> None:
        if self._disposed:
            return
        self._busy = False
        self._sync_busy_ui()
        self._result = result
        self._items = list(result.index.items)
        self._state = dlc_state.sync_with_disk(self._root)
        self._installed_map = dlc_state.effective_installed_map(
            self._root, self._state, index_items=self._items
        )
        # 在刷新前先算一次徽标用于提示，再把本次浏览过的条目标为已读。
        new_cnt, upd_cnt = dlc_model.count_badge(
            result.index,
            self._installed_map,
            self._state.seen_set(),
            core_version=dlc_model.CORE_VERSION,
            platform=sys.platform,
        )
        self._refresh_list()
        stamp = (
            time.strftime("%Y-%m-%d %H:%M", time.localtime(result.fetched_at))
            if result.fetched_at
            else "刚刚"
        )
        summary = f"共 {len(self._items)} 项（新上架 {new_cnt} · 可更新 {upd_cnt}）"
        from ...net.packs import host_of

        short_origin = (
            host_of(str(result.origin or ""))
            or Path(str(result.origin or "")).name
            or str(result.origin or "")
        )
        if result.stale:
            self.source_label.setText(f"清单可能过期（离线缓存 · {stamp}）· {summary}")
        else:
            self.source_label.setText(f"清单来源：{short_origin} · 更新于 {stamp} · {summary}")
        tips = [str(result.origin or ""), *result.problems[:6]]
        self.source_label.setToolTip("\n".join(line for line in tips if line))

        # 标记已读并通知侧栏更新角标（保留可更新计数，清掉「新上架」未读）。
        dlc_state.mark_seen(self._root, [item.id for item in self._items])
        self._state = dlc_state.load_state(self._root)
        refresh_badge = getattr(self.host, "refresh_dlc_badge_from_index", None)
        if callable(refresh_badge):
            refresh_badge(result.index)
        self._refresh_llm_panel()

    # ------------------------------------------------------------ 列表与详情
    def _installed_record(self, item_id: str) -> dict | None:
        record = self._installed_map.get(item_id)
        return record if isinstance(record, dict) else None

    def _state_for(self, item: dlc_model.DlcItem) -> dlc_model.DlcItemState:
        return dlc_model.evaluate_item_state(
            item,
            self._installed_record(item.id),
            seen_ids=self._state.seen_set(),
            core_version=dlc_model.CORE_VERSION,
            platform=sys.platform,
        )

    def _visible_items(self) -> list[dlc_model.DlcItem]:
        needle = self.search_field.text().strip().lower()
        cat = str(self.category_combo.currentData() or FILTER_ALL)
        matched: list[tuple[int, dlc_model.DlcItem]] = []
        for item in self._items:
            if cat and item.category_group != cat:
                continue
            if needle:
                hay = " ".join(
                    (item.id, item.name, item.summary, item.kind_label, *item.tags)
                ).lower()
                if needle not in hay:
                    continue
            st = self._state_for(item)
            priority = 0 if st.state == dlc_model.STATE_UPDATE else (1 if st.state == dlc_model.STATE_NEW else 2)
            matched.append((priority, item))
        matched.sort(key=lambda pair: (pair[0], pair[1].id))
        return [pair[1] for pair in matched]

    def selected_item_id(self) -> str:
        row = self.dlc_list.currentItem()
        return str(row.data(Qt.ItemDataRole.UserRole) or "") if row is not None else ""

    def selected_item(self) -> dlc_model.DlcItem | None:
        wanted = self.selected_item_id()
        return next((item for item in self._items if item.id == wanted), None)

    def select_item(self, item_id: str) -> None:
        for idx in range(self.dlc_list.count()):
            row = self.dlc_list.item(idx)
            if str(row.data(Qt.ItemDataRole.UserRole) or "") == item_id:
                self.dlc_list.setCurrentRow(idx)
                break
        self._update_detail()

    def _refresh_list(self) -> None:
        selected = self.selected_item_id()
        self._state = dlc_state.sync_with_disk(self._root)
        self._installed_map = dlc_state.effective_installed_map(
            self._root, self._state, index_items=self._items
        )
        self.dlc_list.blockSignals(True)
        try:
            self.dlc_list.clear()
            for item in self._visible_items():
                st = self._state_for(item)
                size_str = format_bytes(item.total_size)
                badge = st.label
                ver_text = item.version if item.version[:1].lower() in ("v", "b") else f"v{item.version}"
                if st.state == dlc_model.STATE_UPDATE:
                    ver_text = f"v{st.installed_version}→v{st.latest_version}"
                rest = f"{item.name} · {item.kind_label} · {ver_text} · {size_str}"
                row = QListWidgetItem(f"{badge} {rest}", self.dlc_list)
                row.setData(Qt.ItemDataRole.UserRole, item.id)
                row.setData(_DLC_ROLE_STATE, st.state)
                row.setData(_DLC_ROLE_BADGE, badge)
                row.setData(_DLC_ROLE_TEXT, rest)
                if st.reason:
                    row.setToolTip(st.reason)
            if self.dlc_list.count() == 0:
                empty = QListWidgetItem("（暂无可显示的资源：点「刷新」获取最新清单）", self.dlc_list)
                empty.setFlags(Qt.ItemFlag.NoItemFlags)
        finally:
            self.dlc_list.blockSignals(False)

        if selected:
            self.select_item(selected)
        elif self.dlc_list.count() > 0 and self.dlc_list.item(0).data(Qt.ItemDataRole.UserRole):
            self.dlc_list.setCurrentRow(0)
        self._update_detail()

    def _update_detail(self) -> None:
        item = self.selected_item()
        if item is None:
            self.detail_label.setText("选择上方资源查看版本、体积与操作。")
            self.primary_button.setEnabled(False)
            self.uninstall_button.setEnabled(False)
            self.open_dir_button.setEnabled(False)
            self.github_link_button.setEnabled(False)
            self.quark_link_button.setEnabled(False)
            return
        st = self._state_for(item)
        record = self._installed_record(item.id)
        installed = isinstance(record, dict)
        source_kind = str(record.get("source") or "") if installed else ""
        lines = [
            f"{item.name}（{item.id} · {item.kind_label}）",
            f"版本：v{item.version} · 总大小：{format_bytes(item.total_size)} · 状态：{st.label}",
        ]
        if st.reason:
            lines.append(f"说明：{st.reason}")
        if item.summary:
            lines.append(f"简介：{item.summary}")
        if item.primary_file is not None:
            lines.append(f"校验：SHA-256 {item.primary_file.sha256[:16]}…（共 {len(item.files)} 个文件）")
        if item.kind == dlc_model.KIND_LOCAL_LLM_MODEL:
            ram_min = item.meta.get("ram_gb_min")
            if ram_min:
                lines.append(f"硬件建议：至少 {ram_min} GB 可用内存")
        if installed:
            loc = str(record.get("install_dir") or "(受管目录)")
            origin_tag = (
                "（随安装包安装）"
                if source_kind == "setup"
                else ("（本地已安装）" if source_kind == "local" else "")
            )
            lines.append(f"本地位置：{loc}{origin_tag}")
            if item.kind in (dlc_model.KIND_FEATURE_MOD, dlc_model.KIND_CONTENT_MOD):
                mod_id = str(record.get("mod_id") or item.meta.get("mod_id") or item.id)
                hint = self._feature_entry_hint(mod_id)
                if hint:
                    lines.append(f"使用入口：{hint}")
        self.detail_label.setText("\n".join(lines))

        if st.state == dlc_model.STATE_INSTALLED and item.kind == dlc_model.KIND_STANDALONE_DLC:
            self.primary_button.setText("启动")
            self.primary_button.setEnabled(not self._busy)
        elif st.state == dlc_model.STATE_INSTALLED and item.kind == dlc_model.KIND_LOCAL_LLM_MODEL:
            self.primary_button.setText("设为并启动本地对话")
            self.primary_button.setEnabled(not self._busy)
        elif st.state == dlc_model.STATE_INSTALLED and item.kind == dlc_model.KIND_CHARACTER_PACK:
            self.primary_button.setText("切换为当前角色")
            self.primary_button.setEnabled(not self._busy)
        elif st.state == dlc_model.STATE_INSTALLED and item.kind in (
            dlc_model.KIND_FEATURE_MOD,
            dlc_model.KIND_CONTENT_MOD,
        ):
            mod_id = str(record.get("mod_id") or item.meta.get("mod_id") or item.id)
            if not mods_state.is_enabled(self._root, mod_id):
                self.primary_button.setText("立即启用")
            else:
                self.primary_button.setText("前往扩展设置")
            self.primary_button.setEnabled(not self._busy)
        elif st.state == dlc_model.STATE_UPDATE:
            self.primary_button.setText(f"更新到 v{item.version}")
            self.primary_button.setEnabled(not self._busy)
        else:
            verb = "下载并导入" if item.kind == dlc_model.KIND_CHARACTER_PACK else "下载并安装"
            self.primary_button.setText(verb)
            self.primary_button.setEnabled(st.downloadable and not self._busy)

        self.primary_button.setToolTip("")
        self.uninstall_button.setEnabled(installed and not self._busy)
        self.uninstall_button.setToolTip(
            "随安装包投放的扩展：点击可从安装目录卸载（保留个人数据）"
            if source_kind == "setup"
            else ""
        )
        self.open_dir_button.setEnabled(
            installed and bool(record.get("install_dir")) and Path(str(record.get("install_dir"))).exists()
        )
        self.github_link_button.setEnabled(bool(item.links.get("github")))
        self.quark_link_button.setEnabled(bool(item.links.get("quark")))

    def _sync_busy_ui(self) -> None:
        self.refresh_button.setEnabled(not self._busy)
        self.dlc_list.setEnabled(not self._busy)
        self.search_field.setEnabled(not self._busy)
        self._update_detail()

    # ------------------------------------------------------------ 安装 / 更新 / 卸载
    def _feature_entry_hint(self, mod_id: str) -> str:
        """根据已加载扩展实际注册的菜单与设置页贡献生成清晰入口提示。"""
        target = str(mod_id or "").strip()
        if not target:
            return ""
        parts: list[str] = []
        features = getattr(self.host, "features", None)
        if features is not None:
            menu_labels: list[str] = []
            try:
                for feature, contribution in features.menu_contributions():
                    if str(getattr(feature, "owner", "")) == target:
                        label = str(contribution.data.get("label") or contribution.id)
                        if label and label not in menu_labels:
                            menu_labels.append(label)
            except Exception:  # noqa: BLE001
                pass
            if menu_labels:
                parts.append(f"右键桌宠 → 扩展 → {' / '.join(menu_labels[:3])}")
            page_titles: list[str] = []
            try:
                for spec in features.settings_pages():
                    if str(getattr(spec, "owner", "")) == target:
                        title = str(getattr(spec, "title", "") or getattr(spec, "id", ""))
                        if title and title not in page_titles:
                            page_titles.append(title)
            except Exception:  # noqa: BLE001
                pass
            if page_titles:
                parts.append(f"设置 → 扩展管理 → 加装扩展 → {page_titles[0]}")
        if not parts:
            parts.append("设置 → 扩展管理")
        return " · 或 ".join(parts)

    def _navigate_to_mod(self, mod_id: str) -> bool:
        parent = self.parentWidget()
        while parent is not None:
            nav = getattr(parent, "navigate_to_mod", None)
            if callable(nav):
                return bool(nav(mod_id))
            parent = parent.parentWidget()
        return False

    def _commit_dialog_key(self, key: str, value) -> None:
        parent = self.parentWidget()
        while parent is not None:
            commit = getattr(parent, "commit_external_key", None)
            if callable(commit):
                commit(key, value)
                return
            parent = parent.parentWidget()

    def _activate_option_for_item(
        self, item: dlc_model.DlcItem, *, allow_feature: bool
    ) -> tuple[bool, str, bool, str]:
        if item.kind == dlc_model.KIND_CHARACTER_PACK:
            return True, "安装完成后立即切换为当前角色", True, ""
        if item.kind == dlc_model.KIND_CONTENT_MOD:
            return True, "安装完成后立即热加载启用", True, ""
        if item.kind == dlc_model.KIND_FEATURE_MOD:
            if allow_feature:
                return True, "安装完成后立即启用并热加载", True, ""
            custom_index = bool(self.index_url_edit.text().strip())
            note = (
                "当前使用自定义清单地址；请仅在信任该来源时勾选确认开启功能扩展权限。"
                if custom_index
                else "官方清单已校验 SHA-256；下载校验通过后才会自动开启「允许功能扩展」权限并热加载。"
            )
            return (
                True,
                "允许并立即启用此功能扩展（安装成功后开启「允许功能扩展」权限）",
                True,
                note,
            )
        if item.kind == dlc_model.KIND_LOCAL_LLM_MODEL:
            has_runtime = self._llm.resolve_runtime_binary() is not None
            label = (
                "安装完成后设为当前本地模型并立即启动本地对话"
                if has_runtime
                else "安装完成后设为当前本地模型（待安装推理运行时后一键启动）"
            )
            return True, label, True, ""
        if item.kind == dlc_model.KIND_LOCAL_LLM_RUNTIME:
            has_model = bool(self._llm.available_models())
            label = (
                "安装完成后设为本地推理运行时并立即启动当前本地模型"
                if has_model
                else "安装完成后自动设为本地推理运行时"
            )
            return True, label, True, ""
        if item.kind == dlc_model.KIND_STANDALONE_DLC:
            if str(item.meta.get("launch_exe") or "").strip():
                return True, "安装完成后立即启动", True, ""
            return False, "", False, ""
        return False, "", False, ""

    def _on_primary_clicked(self) -> None:
        item = self.selected_item()
        if item is None:
            return
        st = self._state_for(item)
        if st.state == dlc_model.STATE_INSTALLED and item.kind == dlc_model.KIND_STANDALONE_DLC:
            outcome = dlc_installers.launch_standalone_dlc(self._root, item.id)
            self.action_status.setText(outcome.message)
            if not outcome.ok:
                QMessageBox.warning(self, "启动失败", outcome.message)
            return
        if st.state == dlc_model.STATE_INSTALLED and item.kind == dlc_model.KIND_LOCAL_LLM_MODEL:
            idx = self.local_model_combo.findData(item.id)
            if idx >= 0:
                self.local_model_combo.setCurrentIndex(idx)
            self._start_llm()
            return
        if st.state == dlc_model.STATE_INSTALLED and item.kind == dlc_model.KIND_CHARACTER_PACK:
            record = self._installed_record(item.id) or {}
            mod_id = str(record.get("mod_id") or "")
            char_id = mod_id.removeprefix("character.") or str(item.meta.get("character") or item.id)
            if self._activate_character(char_id):
                self.action_status.setText(f"已切换当前角色为「{item.name}」（{char_id}）")
            else:
                self.action_status.setText(f"未找到角色 {char_id}，请先重新加载扩展。")
            return
        if st.state == dlc_model.STATE_INSTALLED and item.kind in (
            dlc_model.KIND_FEATURE_MOD,
            dlc_model.KIND_CONTENT_MOD,
        ):
            record = self._installed_record(item.id) or {}
            mod_id = str(record.get("mod_id") or item.meta.get("mod_id") or item.id)
            if not mods_state.is_enabled(self._root, mod_id):
                config = self._config()
                need_global_perm = (
                    item.kind == dlc_model.KIND_FEATURE_MOD
                    and record.get("source") != "setup"
                    and config is not None
                    and not bool(config.get("allow_feature_mods"))
                )
                if need_global_perm:
                    answer = QMessageBox.question(
                        self,
                        "开启功能扩展权限",
                        f"启用「{item.name}」需要先开启全局「允许功能扩展」权限（同时会放行用户目录中其他已启用的功能扩展）。\n\n确定要开启并启用吗？",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No,
                    )
                    if answer != QMessageBox.StandardButton.Yes:
                        self.action_status.setText("已取消启用：未开启「允许功能扩展」权限。")
                        return
                    config.set("allow_feature_mods", True)
                    try:
                        config.save()
                    except OSError:
                        pass
                    self._commit_dialog_key("allow_feature_mods", True)
                    self.changed.emit()
                mods_state.set_enabled(self._root, mod_id, True)
                reload_mods = getattr(self.host, "reload_mods", None)
                if callable(reload_mods):
                    try:
                        reload_mods()
                    except Exception as exc:  # noqa: BLE001
                        self.action_status.setText(f"已取消停用，但热加载失败：{exc}")
                        self._refresh_list()
                        return
                hint = self._feature_entry_hint(mod_id)
                self.action_status.setText(f"已启用「{item.name}」（入口：{hint}）")
                self._refresh_list()
                return
            if self._navigate_to_mod(mod_id):
                self.action_status.setText(f"已打开「{item.name}」的扩展设置。")
            else:
                hint = self._feature_entry_hint(mod_id)
                self.action_status.setText(f"「{item.name}」已启用；入口：{hint}")
            return
        self.install_selected()

    def _activate_character(self, character_id: str) -> bool:
        activator = getattr(self.host, "activate_installed_character", None)
        if callable(activator):
            try:
                return bool(activator(character_id))
            except Exception:  # noqa: BLE001
                return False
        reloader = getattr(self.host, "reload_mods", None)
        if callable(reloader):
            try:
                reloader()
            except Exception:  # noqa: BLE001
                pass
        window = getattr(self.host, "window", None)
        if window is not None and hasattr(window, "set_character"):
            try:
                window.set_character(character_id, persist=True)
            except Exception:  # noqa: BLE001
                pass
        self._refresh_general_characters(selected=character_id, advance_baseline=True)
        return True

    def install_selected(
        self,
        *,
        blocking: bool = False,
        install_base_dir: Path | None = None,
        activate_after_install: bool | None = None,
    ) -> None:
        item = self.selected_item()
        if item is None or self._busy:
            return
        config = self._config()
        allow_feature = bool(config.get("allow_feature_mods")) if config is not None else True
        show_act, act_label, default_act, act_note = self._activate_option_for_item(
            item, allow_feature=allow_feature
        )

        default_base = self._effective_dlc_install_dir(item)
        if install_base_dir is not None:
            chosen_base = Path(install_base_dir)
            activate_choice = (
                bool(activate_after_install)
                if activate_after_install is not None
                else bool(show_act and default_act)
            )
        elif blocking:
            chosen_base = default_base
            activate_choice = bool(activate_after_install) if activate_after_install is not None else False
        else:
            font_size = int(config.get("ui_font_size") or 13) if config else 13
            remember_label = (
                "将此目录设为默认本地模型目录"
                if item.kind == dlc_model.KIND_LOCAL_LLM_MODEL
                else "将此目录设为 DLC 默认安装目录"
            )
            choice = prompt_dlc_install_location(
                self,
                title="选择 DLC 安装位置",
                item_name=item.name,
                kind_label=item.kind_label,
                default_dir=default_base,
                subdir=dlc_installers.target_subdir_for_item(item),
                size_bytes=item.total_size,
                version=item.version,
                show_activate_option=show_act,
                default_activate=default_act,
                activate_label=act_label,
                activate_note=act_note,
                remember_label=remember_label,
                font_size=font_size,
            )
            if not choice.accepted:
                return
            chosen_base = choice.base_dir
            activate_choice = (
                choice.activate_after_install
                if activate_after_install is None
                else bool(activate_after_install)
            )
            if choice.remember_default:
                self._apply_remembered_dir(item.kind, chosen_base)

        grant_feature_perm = False
        if item.kind == dlc_model.KIND_FEATURE_MOD and not allow_feature:
            if activate_choice and config is not None:
                # 下载与 SHA-256/manifest 校验全部通过后才在 `_on_install_done` 落盘开启全局权限，
                # 避免下载失败或中途取消后残留已打开的全局权限。
                grant_feature_perm = True
                allow_feature = True
            else:
                self.action_status.setText("请先勾选开启「允许功能扩展」权限后再安装功能扩展。")
                return

        connections = int(config.get("market_download_connections") or 4) if config else 4
        connections = max(1, min(8, connections))
        policy, custom_prefix = read_mirror_config(config)
        models_dir = (
            chosen_base
            if item.kind == dlc_model.KIND_LOCAL_LLM_MODEL
            else self._effective_models_dir()
        )
        self._pending_activate_item = item
        self._pending_activate_after = bool(activate_choice)
        self._pending_grant_feature_permission = bool(grant_feature_perm)
        self._pending_activate_char = bool(
            activate_choice and item.kind == dlc_model.KIND_CHARACTER_PACK
        )
        target_preview = chosen_base / dlc_installers.target_subdir_for_item(item)

        self._busy = True
        self._sync_busy_ui()
        self.progress_panel.begin(item.total_size, connections=connections)
        self.progress_panel.set_status(f"正在下载「{item.name}」→ 安装目标：{target_preview}")

        if blocking:
            dest_dir = (
                chosen_base / item.id
                if item.kind == dlc_model.KIND_LOCAL_LLM_MODEL
                else paths.cache_dir(self._root, "dlc", "downloads", item.id)
            )
            try:
                if callable(self._downloader):
                    downloaded = self._downloader(
                        item,
                        dest_dir,
                        connections=connections,
                        mirror_policy=policy,
                        custom_mirror_prefix=custom_prefix,
                        local_file_root=self._local_file_root(),
                    )
                else:
                    downloaded = net_dlc.download_dlc_item(
                        item,
                        dest_dir,
                        connections=connections,
                        mirror_policy=policy,
                        custom_mirror_prefix=custom_prefix,
                        local_file_root=self._local_file_root(),
                    )
                outcome = dlc_installers.install_dlc_item(
                    self._root,
                    item,
                    Path(downloaded),
                    allow_feature=allow_feature,
                    models_dir=models_dir,
                    install_base_dir=chosen_base,
                )
            except Exception as exc:  # noqa: BLE001
                outcome = dlc_installers.DlcActionOutcome(False, str(exc), item_id=item.id)
            self._on_install_done(outcome, blocking=True)
            return

        job = _DlcInstallJob(
            root=self._root,
            cache_root=self._cache_root,
            item=item,
            models_dir=models_dir,
            install_base_dir=chosen_base,
            allow_feature=allow_feature,
            connections=connections,
            mirror_policy=policy,
            custom_mirror_prefix=custom_prefix,
            local_file_root=self._local_file_root(),
            downloader=self._downloader,
        )
        self._track(job)
        job.progress.connect(self.progress_panel.update_progress)
        job.phase.connect(self.progress_panel.set_installing)
        job.done.connect(self._on_install_done)
        job.start()

    def _on_install_done(self, outcome: dlc_installers.DlcActionOutcome, *, blocking=False) -> None:
        if self._disposed:
            return
        self._busy = False
        activate_char = self._pending_activate_char
        activate_after = self._pending_activate_after
        installed_item = self._pending_activate_item
        grant_feature_perm = self._pending_grant_feature_permission
        self._pending_activate_char = False
        self._pending_activate_after = False
        self._pending_activate_item = None
        self._pending_grant_feature_permission = False
        message = outcome.message
        if outcome.ok:
            kind = installed_item.kind if installed_item is not None else ""
            reload_async = None if blocking else getattr(self.host, "reload_mods_async", None)
            if kind == dlc_model.KIND_CHARACTER_PACK and callable(reload_async):
                self._reload_install(outcome, activate_char, is_character=True)
                return
            if activate_char and outcome.mod_id.startswith("character."):
                char_id = outcome.mod_id.removeprefix("character.")
                if self._activate_character(char_id):
                    message = f"{outcome.message}（已立即切换使用）"
            elif kind in (dlc_model.KIND_FEATURE_MOD, dlc_model.KIND_CONTENT_MOD):
                mod_id = outcome.mod_id or (
                    str(installed_item.meta.get("mod_id") or installed_item.id)
                    if installed_item is not None
                    else outcome.item_id
                )
                if grant_feature_perm:
                    config = self._config()
                    if config is not None:
                        config.set("allow_feature_mods", True)
                        try:
                            config.save()
                        except OSError:
                            pass
                        self._commit_dialog_key("allow_feature_mods", True)
                        self.changed.emit()
                if activate_after and mod_id:
                    mods_state.set_enabled(self._root, mod_id, True)
                reload_error = ""
                if activate_after and not outcome.restart_required:
                    if callable(reload_async):
                        self._reload_install(
                            outcome, True, is_character=False,
                            feature_id=mod_id if kind == dlc_model.KIND_FEATURE_MOD else "",
                        )
                        return
                    reload_mods = getattr(self.host, "reload_mods", None)
                    if callable(reload_mods):
                        try:
                            reload_mods()
                        except Exception as exc:  # noqa: BLE001
                            reload_error = str(exc) or type(exc).__name__
                self._refresh_general_characters()
                if activate_after and not outcome.restart_required:
                    if reload_error:
                        message = f"{outcome.message}（已安装，但热加载失败：{reload_error}）"
                    else:
                        hint = self._feature_entry_hint(mod_id)
                        message = f"{outcome.message}（已热加载启用；入口：{hint}，也可点「前往扩展设置」）"
                elif not activate_after:
                    message = f"{outcome.message}（已安装但未立即热加载；可随时在「扩展管理」启用）"
            elif kind == dlc_model.KIND_LOCAL_LLM_MODEL:
                self._refresh_llm_panel()
                if activate_after:
                    config = self._config()
                    if config is not None:
                        config.set("local_llm_active_model_id", outcome.item_id)
                        try:
                            config.save()
                        except OSError:
                            pass
                        self._initial_active_model = outcome.item_id
                        self._commit_dialog_key("local_llm_active_model_id", outcome.item_id)
                    idx = self.local_model_combo.findData(outcome.item_id)
                    if idx >= 0:
                        self.local_model_combo.setCurrentIndex(idx)
                    if self._llm.resolve_runtime_binary() is not None:
                        status = self._start_llm()
                        if status is not None and status.state in ("running", "starting"):
                            message = f"{outcome.message}（已设为当前模型并启动本地对话）"
                        else:
                            err = getattr(status, "error", "") if status is not None else "启动失败"
                            message = f"{outcome.message}（已设为当前模型，自动启动失败：{err}）"
                    else:
                        message = f"{outcome.message}（已设为当前模型；安装上方推理运行时即可一键启动）"
            elif kind == dlc_model.KIND_LOCAL_LLM_RUNTIME:
                if activate_after:
                    # 清除旧的手动运行时路径覆盖，确保新安装的受管运行时真正生效。
                    config = self._config()
                    if config is not None and str(config.get("local_llm_runtime_path") or "").strip():
                        config.set("local_llm_runtime_path", "")
                        try:
                            config.save()
                        except OSError:
                            pass
                        self._initial_runtime_path = ""
                        self._commit_dialog_key("local_llm_runtime_path", "")
                        self.runtime_label.blockSignals(True)
                        self.runtime_label.setText("")
                        self.runtime_label.blockSignals(False)
                self._refresh_llm_panel()
                if (
                    activate_after
                    and self.local_model_combo.count() > 0
                    and self._llm.status().state not in ("running", "starting")
                ):
                    status = self._start_llm()
                    if status is not None and status.state in ("running", "starting"):
                        message = f"{outcome.message}（已自动接管运行时并启动本地对话）"
                    else:
                        err = getattr(status, "error", "") if status is not None else "启动失败"
                        message = f"{outcome.message}（已设为推理运行时，自动启动失败：{err}）"
                elif activate_after:
                    message = f"{outcome.message}（已自动设为本地推理运行时）"
            elif kind == dlc_model.KIND_STANDALONE_DLC:
                launch_rel = (
                    str(installed_item.meta.get("launch_exe") or "").strip()
                    if installed_item is not None
                    else ""
                )
                if activate_after and launch_rel:
                    launched = dlc_installers.launch_standalone_dlc(self._root, outcome.item_id)
                    if launched.ok:
                        message = f"{outcome.message}（已立即启动）"
                    else:
                        message = f"{outcome.message}（自动启动失败：{launched.message}）"
            else:
                reload_mods = getattr(self.host, "reload_mods", None)
                if callable(reload_mods) and not outcome.restart_required:
                    try:
                        reload_mods()
                    except Exception:  # noqa: BLE001
                        pass
                self._refresh_general_characters()
        self._finish_install(outcome.ok, message)

    def _reload_install(self, outcome, activate, *, is_character, feature_id=""):
        self._reloading = self._busy = True
        self.progress_panel.set_installing("已安装，正在刷新扩展和角色…")

        def ready(error):
            if self._disposed:
                return
            self._reloading = self._busy = False
            message = outcome.message
            if error:
                message += f"（热加载失败：{error}）"
            elif is_character and activate:
                char_id = outcome.mod_id.removeprefix("character.")
                if self.host.select_loaded_character(char_id):
                    message += "（已立即切换使用）"
                else:
                    message += "（未找到已安装角色）"
            elif not is_character:
                message += f"（已热加载启用；入口：{self._feature_entry_hint(outcome.mod_id)}）"
            if not feature_id and not (is_character and activate):
                self._refresh_general_characters()
            self._finish_install(not error, message)

        self.host.reload_mods_async(ready, content_only=is_character, feature_id=feature_id)

    def _finish_install(self, ok, message):
        if ok:
            self.progress_panel.finish(message)
        else:
            self.progress_panel.fail(message)
        self.action_status.setText(message)
        self._refresh_list()
        self._refresh_aboutme_ui()
        self._refresh_llm_panel()
        if self._result is not None:
            refresh_badge = getattr(self.host, "refresh_dlc_badge_from_index", None)
            if callable(refresh_badge):
                refresh_badge(self._result.index)
        self._sync_busy_ui()

    def _refresh_general_characters(
        self,
        *,
        selected: str | None = None,
        advance_baseline: bool = False,
    ) -> None:
        refresh_chars = getattr(self.host, "refresh_character_names", None)
        if callable(refresh_chars):
            try:
                refresh_chars(selected=selected, advance_baseline=advance_baseline)
            except TypeError:
                refresh_chars()
            except Exception:  # noqa: BLE001
                pass

    def cancel_download(self) -> None:
        for job in list(self._jobs):
            cancel = getattr(job, "cancel", None)
            if callable(cancel):
                cancel()

    def _on_uninstall_clicked(self) -> None:
        item = self.selected_item()
        if item is None:
            return
        answer = QMessageBox.question(
            self,
            "卸载资源",
            f"确定要卸载「{item.name}」吗？\n（本地存档与个人设置不会被删除）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        record = self._installed_record(item.id)
        if item.id in self._state.installed or item.id in self._state.local_models:
            outcome = dlc_installers.uninstall_dlc_item(
                self._root,
                item.id,
                models_dir=self._effective_models_dir(),
                uninstall_mod=getattr(self.host, "uninstall_mod", None),
                reload_mods=getattr(self.host, "reload_mods", None),
            )
            self.action_status.setText(outcome.message)
        elif isinstance(record, dict) and record.get("mod_id"):
            mod_id = str(record["mod_id"])
            uninstall_mod = getattr(self.host, "uninstall_mod", None)
            if callable(uninstall_mod):
                _ok, msg = uninstall_mod(mod_id)
                self.action_status.setText(msg)
            else:
                from ...mods import install as mod_install

                install_dir = Path(str(record.get("install_dir") or ""))
                if install_dir.is_dir():
                    _ok, msg = mod_install.remove_at(install_dir, root=self._root)
                    self.action_status.setText(msg)
                    reload_mods = getattr(self.host, "reload_mods", None)
                    if callable(reload_mods):
                        reload_mods()
                else:
                    self.action_status.setText(f"未找到本地安装目录：{mod_id}")
        else:
            self.action_status.setText(f"未安装：{item.id}")
        self._refresh_general_characters()
        self._refresh_list()
        self._refresh_llm_panel()

    def _on_open_dir_clicked(self) -> None:
        item = self.selected_item()
        if item is None:
            return
        record = self._installed_record(item.id)
        path = str(record.get("install_dir") or "") if isinstance(record, dict) else ""
        if path and Path(path).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _open_item_link(self, key: str) -> None:
        item = self.selected_item()
        if item is None:
            return
        url = str(item.links.get(key) or "").strip()
        if url:
            QDesktopServices.openUrl(QUrl(url))

    # ------------------------------------------------------------ aboutme 一条龙
    def _installed_character_dir(self, char_id: str) -> Path | None:
        state = dlc_state.sync_with_disk(self._root)
        record = state.installed.get(f"aboutme.{char_id}")
        if isinstance(record, dict) and record.get("install_dir"):
            candidate = Path(str(record["install_dir"]))
            if candidate.is_dir():
                return candidate
        for base in (self._root / "mods", *dlc_state.registered_mod_dirs(self._root)):
            candidate = Path(base) / f"character.{char_id}"
            if (candidate / "mod.json").is_file():
                return candidate
        return None

    def _refresh_aboutme_ui(self) -> None:
        if not hasattr(self, "aboutme_combo"):
            return
        current = str(self.aboutme_combo.currentData() or "")
        self.aboutme_combo.blockSignals(True)
        try:
            self.aboutme_combo.clear()
            for folder, label in aboutme_repo.PACKS:
                installed_dir = self._installed_character_dir(folder)
                title = f"[已安装] {label}" if installed_dir is not None else label
                self.aboutme_combo.addItem(title, folder)
            idx = self.aboutme_combo.findData(current)
            if idx >= 0:
                self.aboutme_combo.setCurrentIndex(idx)
        finally:
            self.aboutme_combo.blockSignals(False)
        self._update_aboutme_buttons()

    def _update_aboutme_buttons(self) -> None:
        if not hasattr(self, "aboutme_combo"):
            return
        folder = str(self.aboutme_combo.currentData() or "")
        running = self._aboutme_reloading or (self._aboutme_job is not None and self._aboutme_job.isRunning())
        installed_dir = self._installed_character_dir(folder) if folder else None
        self.aboutme_install_button.setEnabled(bool(folder) and not running)
        self.aboutme_combo.setEnabled(not running)
        self.aboutme_switch_button.setEnabled(installed_dir is not None and not running)
        self.aboutme_open_dir_button.setEnabled(installed_dir is not None)
        pets = getattr(self.host, "pets", None)
        self.aboutme_spawn_button.setEnabled(
            installed_dir is not None and pets is not None and not running
        )
        if installed_dir is not None and not running:
            if not self.aboutme_status.text() or "已安装角色" not in self.aboutme_status.text():
                self.aboutme_status.setText(f"当前已安装位置：{installed_dir}")

    def start_aboutme_install(
        self,
        *,
        install_base_dir: Path | None = None,
        activate_after_install: bool | None = None,
    ) -> None:
        folder = str(self.aboutme_combo.currentData() or "").strip()
        if not folder:
            return
        if self._aboutme_job is not None and self._aboutme_job.isRunning():
            return
        label = aboutme_repo.pack_name(folder)
        url = aboutme_repo.tree_url(folder)
        default_dir = dlc_installers.default_install_base_dir(
            self._root,
            dlc_model.KIND_CHARACTER_PACK,
            dlc_install_dir=self.dlc_install_dir_edit.text().strip(),
        )
        config = self._config()
        if install_base_dir is None:
            font_size = int(config.get("ui_font_size") or 13) if config else 13
            choice = prompt_dlc_install_location(
                self,
                title="选择角色包安装位置",
                item_name=label,
                kind_label="aboutme 角色包",
                default_dir=default_dir,
                subdir=f"character.{folder}",
                license_note="来源：hunmer/aboutme-pets（CC BY-NC-SA 4.0 / 禁止商用，二创须署名）",
                show_activate_option=True,
                default_activate=True,
                remember_label="将此目录设为 DLC 默认安装目录",
                font_size=font_size,
            )
            if not choice.accepted:
                return
            chosen_base = choice.base_dir
            activate_char = (
                choice.activate_after_install
                if activate_after_install is None
                else bool(activate_after_install)
            )
            if choice.remember_default:
                self._apply_remembered_dir(dlc_model.KIND_CHARACTER_PACK, chosen_base)
        else:
            chosen_base = Path(install_base_dir)
            activate_char = True if activate_after_install is None else bool(activate_after_install)

        self._pending_aboutme_activate = bool(activate_char)
        policy, custom_prefix = read_mirror_config(config)
        self.aboutme_progress.begin(0, show_connections=False)
        self.aboutme_progress.set_status(
            f"正在下载「{label}」→ 安装目标：{chosen_base / f'character.{folder}'}"
        )
        self.aboutme_status.setText(f"正在下载「{label}」…")

        job = _AboutmeOneStopJob(
            url=url,
            root=self._root,
            install_base_dir=chosen_base,
            all_actions=self.aboutme_all_check.isChecked(),
            mirror_policy=policy,
            custom_mirror_prefix=custom_prefix,
        )
        self._aboutme_job = job
        _ORPHAN_JOBS.add(job)
        registry = getattr(self.host, "market_jobs", None)
        if registry is not None:
            registry.submit(job)

        def _finished() -> None:
            _ORPHAN_JOBS.discard(job)
            cancelled_before_done = (
                self._aboutme_job is job and job.cancelled() and not self._disposed
            )
            if self._aboutme_job is job:
                self._aboutme_job = None
            try:
                job.deleteLater()
            except RuntimeError:
                pass
            if cancelled_before_done:
                self.aboutme_progress.fail("已取消下载。")
                self.aboutme_status.setText("已取消下载。")
                self._update_aboutme_buttons()

        job.finished.connect(_finished)
        job.multi_progress.connect(self.aboutme_progress.update_multi_progress)
        job.phase.connect(self.aboutme_progress.set_installing)
        job.done.connect(self._on_aboutme_done)
        self._update_aboutme_buttons()
        job.start()

    def cancel_aboutme_download(self) -> None:
        if self._aboutme_job is not None:
            self._aboutme_job.cancel()

    def _on_aboutme_done(
        self, ok: bool, message: str, character_id: str, install_dir: str
    ) -> None:
        if self._disposed:
            return
        self._aboutme_job = None
        activate = self._pending_aboutme_activate
        self._pending_aboutme_activate = False
        if ok:
            self._last_aboutme_char_id = character_id
            self._last_aboutme_dir = install_dir
            reload_async = getattr(self.host, "reload_mods_async", None)
            if callable(reload_async):
                self._aboutme_reloading = True
                self.aboutme_progress.set_installing("已安装，正在刷新角色…")
                self._update_aboutme_buttons()

                def ready(error):
                    if self._disposed:
                        return
                    self._aboutme_reloading = False
                    result = message
                    if error:
                        result += f"（热加载失败：{error}）"
                        self.aboutme_progress.fail(result)
                    else:
                        if activate and self.host.select_loaded_character(character_id):
                            result += "（已立即切换为当前角色）"
                        else:
                            self._refresh_general_characters()
                        self.aboutme_progress.finish(result)
                    self._refresh_aboutme_ui()
                    self.aboutme_status.setText(result)

                reload_async(ready, content_only=True)
                return
            final_msg = message
            if activate and character_id and self._activate_character(character_id):
                final_msg = f"{message}（已立即切换为当前角色，可在右键「切换角色」中使用）"
            else:
                reloader = getattr(self.host, "reload_mods", None)
                if callable(reloader):
                    try:
                        reloader()
                    except Exception:  # noqa: BLE001
                        pass
                self._refresh_general_characters()
            self.aboutme_progress.finish(final_msg)
            self.aboutme_status.setText(final_msg)
        else:
            self.aboutme_progress.fail(message)
            self.aboutme_status.setText(message)
        self._refresh_aboutme_ui()

    def _switch_aboutme_character(self) -> None:
        folder = str(self.aboutme_combo.currentData() or "").strip()
        if not folder:
            return
        if self._activate_character(folder):
            label = aboutme_repo.pack_name(folder)
            self.aboutme_status.setText(f"已切换当前角色为「{label}」（{folder}）")
        else:
            self.aboutme_status.setText(f"未找到已安装角色 {folder}。")

    def _open_aboutme_dir(self) -> None:
        folder = str(self.aboutme_combo.currentData() or "").strip()
        target = self._installed_character_dir(folder) if folder else None
        if target is None and self._last_aboutme_dir:
            candidate = Path(self._last_aboutme_dir)
            if candidate.exists():
                target = candidate
        if target is not None and target.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _spawn_aboutme_character(self) -> None:
        folder = str(self.aboutme_combo.currentData() or "").strip()
        manager = getattr(self.host, "pets", None)
        if manager is None or not folder:
            return
        reloader = getattr(self.host, "reload_mods", None)
        if callable(reloader):
            reloader()
        window = manager.spawn(character_id=folder)
        if window is None:
            self.aboutme_status.setText("生成子宠失败：可能已达多宠数量上限。")
            return
        self.aboutme_status.setText(f"已用「{aboutme_repo.pack_name(folder)}」生成新子宠。")

    # ------------------------------------------------------------ 本地模型一条龙
    def _refresh_llm_panel(self) -> None:
        models_dir = self._effective_models_dir()
        if not self.models_dir_edit.text():
            self.models_dir_edit.setText(str(models_dir))
        try:
            hw = probe_hardware(models_dir)
            self.hardware_label.setText(hw.summary_text())
        except Exception:  # noqa: BLE001
            self.hardware_label.setText("硬件信息读取失败")

        runtime_bin = self._llm.resolve_runtime_binary()
        config = self._config()
        explicit_runtime = str(config.get("local_llm_runtime_path") or "").strip() if config else ""
        if explicit_runtime:
            self.runtime_label.setText(explicit_runtime)
        elif not self.runtime_label.text().strip():
            self.runtime_label.setPlaceholderText(
                f"已自动检测到受管运行时：{runtime_bin}"
                if runtime_bin is not None
                else "尚未配置（可在上方列表下载 llama.cpp 运行时，或手动选择）"
            )

        models = self._llm.available_models()
        wanted = str(config.get("local_llm_active_model_id") or "") if config else ""
        self.local_model_combo.blockSignals(True)
        try:
            self.local_model_combo.clear()
            for opt in models:
                tag = "本地文件" if opt.source == "local_file" else "DLC"
                missing = "" if opt.available else "（文件缺失）"
                self.local_model_combo.addItem(f"[{tag}] {opt.name}{missing}", opt.id)
            idx = self.local_model_combo.findData(wanted)
            if idx < 0 and self.local_model_combo.count() > 0:
                idx = 0
            if idx >= 0:
                self.local_model_combo.setCurrentIndex(idx)
        finally:
            self.local_model_combo.blockSignals(False)

        self._render_llm_status(self._llm.status())

    def _on_llm_status_signal(self, status: LlmStatus) -> None:
        if self._disposed:
            return
        try:
            self._llm_status_changed.emit()
        except RuntimeError:
            pass

    def _refresh_llm_status(self) -> None:
        # 后台通知只表示状态有变，GUI 消费时才读取最新快照。
        if not self._disposed:
            self._render_llm_status(self._llm.status())

    def _render_llm_status(self, status: LlmStatus) -> None:
        if self._disposed:
            return
        text_map = {
            "stopped": "状态：未运行",
            "starting": f"状态：正在启动 {status.model_name}（端口 {status.port}，首次加载模型可能需要数秒）…",
            "running": f"状态：运行中 · {status.model_name} · {status.base_url}（模型名 {status.alias}）",
            "stopping": "状态：正在停止…",
            "error": f"状态：启动失败 · {status.error}",
        }
        self.llm_status_label.setText(text_map.get(status.state, f"状态：{status.state}"))
        running_or_starting = status.state in ("starting", "running")
        has_model = self.local_model_combo.count() > 0
        self.start_llm_button.setEnabled(has_model and status.state != "starting")
        self.stop_llm_button.setEnabled(running_or_starting)
        selected_id = str(self.local_model_combo.currentData() or "")
        self.unbind_gguf_button.setEnabled(bool(selected_id))

    def _choose_models_dir(self) -> None:
        current = self._effective_models_dir()
        chosen = QFileDialog.getExistingDirectory(self, "选择本地模型存放目录", str(current.parent))
        if not chosen:
            return
        self.models_dir_edit.setText(str(Path(chosen)))
        config = self._config()
        if config is not None:
            config.set("local_llm_models_dir", str(Path(chosen)))
        self._refresh_llm_panel()
        self.changed.emit()

    def _open_models_dir(self) -> None:
        target = self._effective_models_dir()
        target.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _choose_runtime_binary(self) -> None:
        chosen, _flt = QFileDialog.getOpenFileName(
            self,
            "选择 llama-server 可执行文件",
            str(self._root),
            "llama-server (llama-server.exe llama-server);;所有文件 (*.*)",
        )
        if not chosen:
            return
        path = str(Path(chosen).resolve())
        self.runtime_label.setText(path)
        config = self._config()
        if config is not None:
            config.set("local_llm_runtime_path", path)
        self._refresh_llm_panel()
        self.changed.emit()

    def _bind_local_gguf(self) -> None:
        chosen, _flt = QFileDialog.getOpenFileName(
            self,
            "选择本地 GGUF 模型文件",
            str(self._effective_models_dir()),
            "GGUF 模型 (*.gguf);;所有文件 (*.*)",
        )
        if not chosen:
            return
        outcome = dlc_installers.bind_local_gguf(self._root, Path(chosen))
        self.action_status.setText(outcome.message)
        if outcome.ok:
            config = self._config()
            if config is not None:
                config.set("local_llm_active_model_id", outcome.item_id)
            self._refresh_llm_panel()
            idx = self.local_model_combo.findData(outcome.item_id)
            if idx >= 0:
                self.local_model_combo.setCurrentIndex(idx)
            self.changed.emit()

    def _remove_selected_local_model(self) -> None:
        model_id = str(self.local_model_combo.currentData() or "")
        if not model_id:
            return
        outcome = dlc_installers.uninstall_dlc_item(
            self._root,
            model_id,
            models_dir=self._effective_models_dir(),
        )
        self.action_status.setText(outcome.message)
        self._refresh_list()
        self._refresh_llm_panel()

    def _on_active_model_changed(self, _idx: int) -> None:
        model_id = str(self.local_model_combo.currentData() or "")
        config = self._config()
        if config is not None:
            config.set("local_llm_active_model_id", model_id)
        self.changed.emit()

    def _on_autostart_toggled(self, checked: bool) -> None:
        config = self._config()
        if config is not None:
            config.set("local_llm_autostart", bool(checked))
        self.changed.emit()

    def _start_llm(self) -> LlmStatus | None:
        model_id = str(self.local_model_combo.currentData() or "")
        if not model_id:
            self.llm_status_label.setText("请先从清单下载模型，或点「添加本地 GGUF…」绑定本地模型。")
            return None
        runtime_text = self.runtime_label.text().strip()
        binary = Path(runtime_text) if runtime_text else None
        status = self._llm.start(
            model_id,
            binary_path=binary,
            auto_configure_api=True,
            select_as_chat=self.auto_select_api_check.isChecked(),
        )
        self._render_llm_status(status)
        return status

    def _stop_llm(self) -> None:
        status = self._llm.stop()
        self._render_llm_status(status)

    def _open_llm_log(self) -> None:
        log_path = self._llm.log_path()
        if not log_path.exists():
            self.llm_status_label.setText("还没有运行日志；先启动一次本地模型。")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_path)))

    # ------------------------------------------------------------ 设置保存与回滚
    def _reset_index_url(self) -> None:
        self.index_url_edit.setText("")
        self.source_label.setText("已恢复官方清单地址；点「刷新」立即生效。")
        self.changed.emit()

    def dirty(self) -> bool:
        config = self._config()
        if config is None:
            return False
        default_dir = str(
            dlc_installers.default_models_dir(self._root, cache_root=self._cache_root)
        )
        models_val = self.models_dir_edit.text().strip()
        current_models_override = "" if models_val == default_dir else models_val
        default_dlc_dir = self.dlc_install_dir_edit.text().strip()
        return any(
            [
                self.index_url_edit.text().strip() != self._initial_index_url,
                default_dlc_dir != self._initial_dlc_install_dir,
                current_models_override != self._initial_models_dir,
                self.runtime_label.text().strip() != self._initial_runtime_path,
                bool(self.autostart_llm_check.isChecked()) != self._initial_autostart,
            ]
        )

    def confirm_save(self) -> None:
        config = self._config()
        if config is None:
            return
        url_val = self.index_url_edit.text().strip()
        dlc_dir_val = self.dlc_install_dir_edit.text().strip()
        config.set("dlc_index_url", url_val)
        config.set("dlc_install_dir", dlc_dir_val)
        models_val = self.models_dir_edit.text().strip()
        default_dir = str(dlc_installers.default_models_dir(self._root, cache_root=self._cache_root))
        config.set("local_llm_models_dir", "" if models_val == default_dir else models_val)
        config.set("local_llm_runtime_path", self.runtime_label.text().strip())
        config.set("local_llm_active_model_id", str(self.local_model_combo.currentData() or ""))
        config.set("local_llm_autostart", bool(self.autostart_llm_check.isChecked()))
        self._initial_index_url = url_val
        self._initial_dlc_install_dir = dlc_dir_val
        self._initial_models_dir = "" if models_val == default_dir else models_val
        self._initial_runtime_path = self.runtime_label.text().strip()
        self._initial_active_model = str(self.local_model_combo.currentData() or "")
        self._initial_autostart = bool(self.autostart_llm_check.isChecked())

    def discard_changes(self) -> None:
        config = self._config()
        if config is not None:
            config.set("dlc_index_url", self._initial_index_url)
            config.set("dlc_install_dir", self._initial_dlc_install_dir)
            config.set("local_llm_models_dir", self._initial_models_dir)
            config.set("local_llm_runtime_path", self._initial_runtime_path)
            config.set("local_llm_active_model_id", self._initial_active_model)
            config.set("local_llm_autostart", self._initial_autostart)
        self.index_url_edit.blockSignals(True)
        self.index_url_edit.setText(self._initial_index_url)
        self.index_url_edit.blockSignals(False)
        self.dlc_install_dir_edit.blockSignals(True)
        self.dlc_install_dir_edit.setText(self._initial_dlc_install_dir)
        self.dlc_install_dir_edit.blockSignals(False)
        default_dir = str(
            dlc_installers.default_models_dir(self._root, cache_root=self._cache_root)
        )
        self.models_dir_edit.blockSignals(True)
        self.models_dir_edit.setText(self._initial_models_dir or default_dir)
        self.models_dir_edit.blockSignals(False)
        self.runtime_label.blockSignals(True)
        self.runtime_label.setText(self._initial_runtime_path)
        self.runtime_label.blockSignals(False)
        self.autostart_llm_check.blockSignals(True)
        self.autostart_llm_check.setChecked(self._initial_autostart)
        self.autostart_llm_check.blockSignals(False)
        self._refresh_llm_panel()

    def keywords(self) -> list[str]:
        return [
            "资源与 DLC",
            "资源",
            "DLC",
            "dlc",
            "默认安装目录",
            "安装位置",
            "素材包",
            "角色素材",
            "aboutme",
            "GPT",
            "本地模型",
            "GGUF",
            "llama.cpp",
            "llama-server",
            "小游戏",
            "下载",
            "更新",
            "Watt Toolkit",
            "Steam++",
            "GitHub 加速",
            "本地部署",
        ]
