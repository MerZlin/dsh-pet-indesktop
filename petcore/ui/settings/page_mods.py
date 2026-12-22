from __future__ import annotations

import threading
import time
from pathlib import Path

from PySide6.QtCore import QThread, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from ... import paths
from ...dlc import installers as dlc_installers
from ...dlc import model as dlc_model
from ...mods.feature import CORE_FEATURE_IDS
from ...net import aboutme_repo
from ...net.github_mirrors import read_mirror_config
from ..download_progress import DownloadPanel
from ..external_links import WATT_TOOLKIT_URL
from .base import SettingsPage, make_button, make_checkbox
from .dlc_install_dialog import prompt_dlc_install_location

#: 下载/安装线程不能挂在页面上：用户关窗时线程可能还在跑。
_ACTIVE_URL_JOBS: set = set()
_PROGRESS_INTERVAL_S = 0.1


class _CancellableUrlJob(QThread):
    def __init__(self) -> None:
        super().__init__()
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()
        self.requestInterruption()

    def cancelled(self) -> bool:
        return self._cancel.is_set() or self.isInterruptionRequested()


class _UrlOneStopJob(_CancellableUrlJob):
    multi_progress = Signal(int, int, object, float, str)
    phase = Signal(str)
    done = Signal(bool, str, str, str)

    def __init__(
        self,
        url: str,
        root: Path,
        *,
        install_base_dir: Path,
        all_actions: bool = False,
        mirror_policy: str = "auto",
        custom_mirror_prefix: str = "",
    ) -> None:
        super().__init__()
        self.url = str(url)
        self.root = Path(root)
        self.install_base_dir = Path(install_base_dir)
        self.all_actions = bool(all_actions)
        self.mirror_policy = str(mirror_policy or "auto")
        self.custom_mirror_prefix = str(custom_mirror_prefix or "")
        self._last_emit = 0.0

    def _on_bytes(
        self, done_items: int, total_items: int, done_bytes: int, frac: float, label: str
    ) -> None:
        now = time.monotonic()
        if frac < 1.0 and now - self._last_emit < _PROGRESS_INTERVAL_S and done_items == 0:
            return
        self._last_emit = now
        if not self.cancelled():
            self.multi_progress.emit(
                int(done_items), int(total_items), int(done_bytes), float(frac), str(label)
            )

    def run(self) -> None:
        from ...mods import url_install

        temp_path: Path | None = None
        try:
            temp_path, preview = url_install.fetch_tree(
                self.url,
                root=self.root,
                byte_progress=self._on_bytes,
                cancel=self.cancelled,
                all_actions=self.all_actions,
                mirror_policy=self.mirror_policy,
                custom_mirror_prefix=self.custom_mirror_prefix,
            )
            if self.cancelled():
                return
            target = self.install_base_dir / preview.package_id
            self.phase.emit(f"正在生成角色包并安装到 {target}…")
            ok, message = url_install.install_tree(
                temp_path,
                root=self.root,
                preview=preview,
                mods_dir=self.install_base_dir,
            )
            char_id = preview.package_id.removeprefix("character.")
            self.done.emit(bool(ok), str(message), char_id, str(target) if ok else "")
        except url_install.UrlInstallError as exc:
            self.done.emit(False, str(exc), "", "")
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, f"{type(exc).__name__}: {exc}", "", "")
        finally:
            url_install.discard(temp_path)


class _UrlPreviewJob(_CancellableUrlJob):
    ready = Signal(object, str)
    failed = Signal(str, str)
    progress = Signal(int, int, str)
    zip_progress = Signal(object, object)

    def __init__(
        self,
        url: str,
        root: Path,
        all_actions: bool = False,
        *,
        mirror_policy: str = "auto",
        custom_mirror_prefix: str = "",
    ) -> None:
        super().__init__()
        self.url = str(url)
        self.root = Path(root)
        self.all_actions = bool(all_actions)
        self.mirror_policy = str(mirror_policy or "auto")
        self.custom_mirror_prefix = str(custom_mirror_prefix or "")

    def run(self) -> None:
        from ...mods import url_install

        path = None
        try:
            if url_install.is_tree_url(self.url):
                path, preview = url_install.fetch_tree(
                    self.url,
                    root=self.root,
                    progress=self.progress.emit,
                    cancel=self.cancelled,
                    all_actions=self.all_actions,
                    mirror_policy=self.mirror_policy,
                    custom_mirror_prefix=self.custom_mirror_prefix,
                )
            else:
                path = url_install.fetch_zip(
                    self.url,
                    root=self.root,
                    progress=self.zip_progress.emit,
                    cancel=self.cancelled,
                )
                preview = url_install.preview_zip(path, source=self.url)
        except url_install.UrlInstallError as exc:
            url_install.discard(path)
            self.failed.emit(exc.reason, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - 线程里不能把异常抛给 Qt
            url_install.discard(path)
            self.failed.emit("unavailable", f"{type(exc).__name__}: {exc}")
            return
        if not self.cancelled():
            self.ready.emit(preview, str(path))
        else:
            url_install.discard(path)


class _UrlInstallJob(_CancellableUrlJob):
    done = Signal(bool, str, str, str)

    def __init__(
        self,
        path: str,
        root: Path,
        preview,
        allow_feature: bool,
        *,
        mods_dir: Path | None = None,
    ) -> None:
        super().__init__()
        self.path = str(path)
        self.root = Path(root)
        self.preview = preview
        self.allow_feature = bool(allow_feature)
        self.mods_dir = Path(mods_dir) if mods_dir is not None else None

    def run(self) -> None:
        from ...mods import url_install

        try:
            source = Path(self.path)
            if source.is_dir():
                ok, message = url_install.install_tree(
                    source, root=self.root, preview=self.preview, mods_dir=self.mods_dir
                )
            else:
                ok, message = url_install.install_zip(
                    source,
                    root=self.root,
                    preview=self.preview,
                    allow_feature=self.allow_feature,
                    mods_dir=self.mods_dir,
                )
        except Exception as exc:  # noqa: BLE001 - 线程里不能把异常抛给 Qt
            ok, message = False, f"{type(exc).__name__}: {exc}"
        char_id = (
            self.preview.package_id.removeprefix("character.")
            if getattr(self.preview, "kind", "") == "sprite"
            else ""
        )
        base = self.mods_dir if self.mods_dir is not None else (self.root / "mods")
        install_dir = str(base / self.preview.package_id) if ok else ""
        self.done.emit(bool(ok), str(message), char_id, install_dir)

FILTER_ALL = "all"
FILTER_BASE = "base"
FILTER_ADDON = "addon"
FILTERS = (
    ("全部扩展", FILTER_ALL),
    ("基础扩展", FILTER_BASE),
    ("加装扩展", FILTER_ADDON),
)


class ModsPage(SettingsPage):
    title = "扩展管理"

    def __init__(self, host, parent=None):
        super().__init__(host, parent)
        installer, mod_state = self._load_api()
        self._supported = installer is not None and mod_state is not None
        self._mod_states: dict[str, bool] = {}
        self._trusted_ids: set[str] = set()
        self._read_only_ids: set[str] = set()
        self._core_ids: set[str] = set()
        self._url_job = None
        self._url_zip = ""
        self._url_preview = None
        self._last_url_char_id = ""
        self._last_url_install_dir = ""
        self._pending_url_activate = False
        self._disposed = False

        if not self._supported:
            self.add_note("扩展 API 不可用，无法管理扩展。请检查 petcore 安装是否完整。")

        feature_card = self.section("功能扩展")
        self.feature_check = make_checkbox(self)
        config = getattr(host, "config", None)
        self._initial_feature = bool(config.get("allow_feature_mods")) if config is not None else False
        self.feature_check.setChecked(self._initial_feature)
        self.feature_check.toggled.connect(self._on_feature_toggled)
        feature_card.add_row(
            "允许功能扩展",
            self.feature_check,
            "仅从用户数据目录加载 feature 包；保存后点「重新加载扩展」生效。",
            expand=True,
        )
        self.open_mod_prompts_button = make_button("获取 AI 制作提示词", self)
        self.open_mod_prompts_button.setObjectName("openModPromptsButton")
        self.open_mod_prompts_button.clicked.connect(self._open_mod_prompts)
        feature_card.add_row(
            "自己做 Mod",
            self.open_mod_prompts_button,
            "不会写代码也能做：按 Mod 类型复制前置提示词给任意 AI，写下想法即可生成可安装扩展。",
            search_keys=("做 Mod", "自制 Mod", "AI 提示词", "小白"),
            expand=True,
        )

        card = self.section("已安装的扩展")
        self.filter_combo = QComboBox(self)
        self.filter_combo.setObjectName("modsFilter")
        self.filter_combo.setAccessibleName("扩展筛选")
        for label, value in FILTERS:
            self.filter_combo.addItem(label, value)
        self.filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        card.add_row(
            "显示范围",
            self.filter_combo,
            "「基础扩展」随程序内置（其中已并入 Core 的会标注出来）；"
            "「加装扩展」来自安装向导勾选投放或手动导入。",
            expand=True,
        )
        self.mods_list = QListWidget(self)
        self.mods_list.setObjectName("modsList")
        self.mods_list.setAccessibleName("已安装的扩展")
        self.mods_list.setMinimumHeight(190)
        self.mods_list.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        card.add_widget(self.mods_list)

        self.enable_button = make_button("启用", self)
        self.enable_button.clicked.connect(lambda: self._set_enabled(True))
        self.disable_button = make_button("停用", self)
        self.disable_button.clicked.connect(lambda: self._set_enabled(False))
        self.import_zip_button = make_button("导入 ZIP", self)
        self.import_zip_button.setToolTip("从 .zip 扩展包安装")
        self.import_zip_button.clicked.connect(self._import_zip)
        self.import_dir_button = make_button("导入目录", self)
        self.import_dir_button.setToolTip("从本地目录安装扩展")
        self.import_dir_button.clicked.connect(self._import_dir)
        self.remove_button = make_button("卸载", self)
        self.remove_button.clicked.connect(self._remove)
        self.reload_button = make_button("重新加载扩展", self)
        self.reload_button.clicked.connect(self._reload)
        # 竖向导航把内容区压窄了：按钮按语义分三行两列，窄窗口也不会被挤出可视区。
        card.add_buttons([self.enable_button, self.disable_button])
        card.add_buttons([self.import_zip_button, self.import_dir_button])
        card.add_buttons([self.remove_button, self.reload_button])

        self.status_label = QLabel("", self)
        self.status_label.setObjectName("settingHint")
        self.status_label.setWordWrap(True)
        card.add_widget(self.status_label)

        self.detail_label = QLabel("", self)
        self.detail_label.setObjectName("settingHint")
        self.detail_label.setWordWrap(True)
        card.add_widget(self.detail_label)

        url_card = self.section("从链接安装")
        self.aboutme_combo = QComboBox(self)
        # The combo's native frame and QSS padding count towards the minimum.
        # Let the embedded page shrink without truncating the popup's model.
        self.aboutme_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.aboutme_combo.setMinimumContentsLength(6)
        self.aboutme_combo.setAccessibleName("aboutme 角色包")
        for folder, name in aboutme_repo.PACKS:
            self.aboutme_combo.addItem(name, folder)
        self.aboutme_url = QLineEdit(self)
        self.aboutme_url.setReadOnly(True)
        self.aboutme_url.setObjectName("aboutmePackUrl")
        self.aboutme_url.setAccessibleName("aboutme 角色包目录链接")
        self.aboutme_open_button = make_button("打开", self)
        self.aboutme_open_button.setToolTip("在浏览器打开该角色包的 GitHub 素材目录")
        self.aboutme_open_button.clicked.connect(self._open_aboutme_url)
        self.aboutme_fill_button = make_button("填入输入框", self)
        self.aboutme_fill_button.setToolTip("把目录链接填进下面的输入框")
        self.aboutme_fill_button.clicked.connect(self._fill_aboutme_url)
        self.aboutme_quick_install_button = make_button("一键下载并安装", self, primary=True)
        self.aboutme_quick_install_button.setObjectName("aboutmeQuickInstallButton")
        self.aboutme_quick_install_button.setToolTip(
            "选择安装位置后直接下载并自动切换为当前角色"
        )
        self.aboutme_quick_install_button.clicked.connect(self._quick_install_aboutme)
        aboutme_row = QWidget(self)
        aboutme_layout = QVBoxLayout(aboutme_row)
        aboutme_layout.setContentsMargins(0, 0, 0, 0)
        aboutme_layout.setSpacing(6)
        aboutme_layout.addWidget(self.aboutme_combo)
        aboutme_layout.addWidget(self.aboutme_url)
        aboutme_actions = QWidget(aboutme_row)
        actions_layout = QVBoxLayout(aboutme_actions)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(6)
        actions_top = QWidget(aboutme_actions)
        top_layout = QHBoxLayout(actions_top)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(8)
        top_layout.addWidget(self.aboutme_open_button)
        top_layout.addWidget(self.aboutme_fill_button)
        top_layout.addStretch(1)
        actions_bottom = QWidget(aboutme_actions)
        bottom_layout = QHBoxLayout(actions_bottom)
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        bottom_layout.setSpacing(8)
        bottom_layout.addWidget(self.aboutme_quick_install_button)
        bottom_layout.addStretch(1)
        actions_layout.addWidget(actions_top)
        actions_layout.addWidget(actions_bottom)
        aboutme_layout.addWidget(aboutme_actions)
        url_card.add_row(
            "aboutme 角色包",
            aboutme_row,
            "选好角色可直接点「一键下载并安装」，也可以点「填入输入框」后手工调整 URL。"
            "素材许可 CC BY-NC-SA 4.0，二创须署名。",
            expand=True,
        )
        self.aboutme_all = make_checkbox(self)
        url_card.add_row(
            "下载全部动作",
            self.aboutme_all,
            "默认只取待机/移动/点击/拖拽/工作 + 2 个随机动作（≤8 张精灵表，几秒即用）；"
            "勾选后整包下载，可能上百张、上百 MB。",
            expand=True,
        )
        self.aboutme_combo.currentIndexChanged.connect(self._sync_aboutme_url)
        self._sync_aboutme_url()

        self.url_input = QLineEdit(self)
        self.url_input.setObjectName("modsUrlInput")
        self.url_input.setAccessibleName("扩展包或角色包链接")
        self.url_input.setPlaceholderText("https://…/pack.zip 或 …/tree/main/pets/gpt")
        url_card.add_row(
            "zip / 目录链接",
            self.url_input,
            "支持功能扩展、内容扩展、aboutme 单角色包（zip）与 GitHub 角色目录；"
            "只接受 http/https，aboutme 目录支持选位置并装完即用。",
            expand=True,
        )
        self.url_install_button = make_button("下载并安装", self)
        self.url_install_button.clicked.connect(self._install_from_url)
        self.url_switch_button = make_button("切换为当前角色", self)
        self.url_switch_button.setEnabled(False)
        self.url_switch_button.clicked.connect(self._switch_last_url_character)
        self.url_open_dir_button = make_button("打开安装目录", self)
        self.url_open_dir_button.setEnabled(False)
        self.url_open_dir_button.clicked.connect(self._open_last_url_dir)
        url_card.add_buttons([self.url_install_button])
        url_card.add_buttons([self.url_switch_button])
        url_card.add_buttons([self.url_open_dir_button])
        self.watt_toolkit_button = make_button("Watt Toolkit", self)
        self.watt_toolkit_button.setObjectName("modsWattToolkitButton")
        self.watt_toolkit_button.setToolTip(
            "开源免费工具 Watt Toolkit（原 Steam++），在「网络加速」勾选 GitHub 即可加速拉取角色目录与扩展包"
        )
        self.watt_toolkit_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(WATT_TOOLKIT_URL))
        )
        watt_box = QWidget(self)
        watt_layout = QHBoxLayout(watt_box)
        watt_layout.setContentsMargins(0, 0, 0, 0)
        watt_layout.setSpacing(8)
        watt_layout.addWidget(self.watt_toolkit_button)
        watt_layout.addStretch(1)
        url_card.add_row(
            "GitHub 加速",
            watt_box,
            "从 GitHub 下载 aboutme 角色包或扩展链接超时时，推荐安装 Watt Toolkit（原 Steam++）并勾选 GitHub 一键加速。",
            search_keys=("Watt Toolkit", "Steam++", "GitHub 加速", "下载加速"),
            expand=True,
        )
        self.url_progress = DownloadPanel(
            self,
            with_cancel=True,
            object_name="urlInstallProgress",
            accessible_name="链接安装进度",
        )
        self.url_progress.cancel_requested.connect(self._cancel_url_job)
        url_card.add_widget(self.url_progress)
        self.url_status = QLabel("", self)
        self.url_status.setObjectName("settingHint")
        self.url_status.setWordWrap(True)
        self.url_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        url_card.add_widget(self.url_status)

        diagnostics_card = self.section("诊断信息")
        self.diagnostics_view = QPlainTextEdit(self)
        self.diagnostics_view.setReadOnly(True)
        self.diagnostics_view.setAccessibleName("诊断信息")
        self.diagnostics_view.setMinimumHeight(110)
        diagnostics_card.add_widget(self.diagnostics_view)

        self.mods_list.currentRowChanged.connect(self._update_buttons)
        self._refresh()
        if not self._supported:
            self._set_controls_enabled(False)

    def _load_api(self):
        try:
            from ...mods import install as installer
            from ...mods import state as mod_state
        except Exception:
            return None, None
        return installer, mod_state

    def _root(self) -> Path:
        return Path(str(getattr(self.host, "root", Path.cwd())))

    def _mods(self) -> tuple:
        result = getattr(self.host, "load_result", None)
        return tuple(getattr(result, "mods", ()) or ())

    def _refresh(self) -> None:
        self._refresh_list()
        self._refresh_diagnostics()

    def _on_filter_changed(self, _index: int) -> None:
        self._refresh_list()

    def _current_filter(self) -> str:
        data = self.filter_combo.currentData()
        return str(data) if data else FILTER_ALL

    def _classify(self, mod) -> str:
        manifest = getattr(mod, "manifest", None)
        mod_id = str(getattr(mod, "id", "") or getattr(manifest, "id", "") or "")
        if mod_id in CORE_FEATURE_IDS:
            return FILTER_BASE
        path = getattr(mod, "path", None)
        if self._in_builtin(path):
            return FILTER_BASE
        # 安装器投放的 `.trusted` 包与用户导入都算「加装」：它们不是 Core 的一部分。
        return FILTER_ADDON

    def _in_builtin(self, path) -> bool:
        if path is None:
            return False
        try:
            from ... import paths

            root = paths.builtin_features_dir().parent.resolve()
            candidate = Path(path).resolve()
        except (OSError, RuntimeError):
            return False
        try:
            candidate.relative_to(root)
        except ValueError:
            return False
        return True

    def _refresh_list(self) -> None:
        selected = self._selected_mod()
        self.mods_list.blockSignals(True)
        self.mods_list.clear()
        self._mod_states = {}
        self._trusted_ids = set()
        self._read_only_ids.clear()
        self._core_ids = set()
        current_filter = self._current_filter()
        for mod in self._mods():
            manifest = getattr(mod, "manifest", None)
            mod_id = str(getattr(mod, "id", "") or getattr(manifest, "id", "") or "")
            if not mod_id:
                continue
            if current_filter != FILTER_ALL and self._classify(mod) != current_filter:
                continue
            name_zh = str(getattr(manifest, "name_zh", "") or "")
            name = str(getattr(manifest, "name", "") or "")
            display = name_zh or name or mod_id
            version = str(getattr(manifest, "version", "") or "")
            enabled = bool(getattr(mod, "enabled", False))
            status = "已启用" if enabled else "已停用"
            text = f"{display} · {mod_id}"
            if version:
                text += f" · v{version}"
            text += f" · {status}"
            core = mod_id in CORE_FEATURE_IDS
            if core:
                text += " · 已并入 Core"
                self._core_ids.add(mod_id)
            path = getattr(mod, "path", None)
            if path is not None and paths.is_read_only_bundle_path(path):
                self._read_only_ids.add(mod_id)
            trusted = self._is_trusted(path)
            if trusted:
                text += " · 随安装包"
                self._trusted_ids.add(mod_id)
            item = QListWidgetItem(text, self.mods_list)
            item.setData(Qt.ItemDataRole.UserRole, mod_id)
            if core:
                item.setToolTip("已并入 Core：设置见对应 Core 设置页")
            elif mod_id in self._read_only_ids:
                item.setToolTip("随应用提供，可停用或重新启用，个人数据保留")
            elif trusted:
                item.setToolTip("随安装程序投放；可在此卸载，个人数据保留")
            self._mod_states[mod_id] = enabled
        if self.mods_list.count() == 0:
            placeholder = QListWidgetItem(self._empty_text(current_filter), self.mods_list)
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
        self.mods_list.blockSignals(False)
        if selected is not None:
            for row in range(self.mods_list.count()):
                if self.mods_list.item(row).data(Qt.ItemDataRole.UserRole) == selected:
                    self.mods_list.setCurrentRow(row)
                    break
        self._update_buttons(self.mods_list.currentRow())

    def _empty_text(self, current_filter: str) -> str:
        if not self._supported:
            return "（扩展 API 不可用）"
        if current_filter != FILTER_ALL:
            return "（该分类暂无扩展）"
        return "（未安装扩展）"

    def _is_trusted(self, path) -> bool:
        if path is None:
            return False
        try:
            from ...mods import trust as mod_trust
        except Exception:
            return False
        try:
            return mod_trust.is_trusted(path)
        except Exception:
            return False

    def _update_details(self, mod_id: str | None) -> None:
        if mod_id is None:
            self.detail_label.setText("")
            return
        for mod in self._mods():
            manifest = getattr(mod, "manifest", None)
            if str(getattr(mod, "id", "") or "") != mod_id:
                continue
            name_zh = str(getattr(manifest, "name_zh", "") or "")
            name = str(getattr(manifest, "name", "") or "")
            display = name_zh or name or mod_id
            kind = str(getattr(manifest, "kind", "") or "")
            version = str(getattr(manifest, "version", "") or "")
            path = getattr(mod, "path", None)
            parts = [f"{display} · {kind or '未知类型'}" + (f" · v{version}" if version else "")]
            identity = f"ID：{mod_id}"
            if name and name != display:
                identity += f" · 英文名：{name}"
            parts.append(identity)
            core = mod_id in self._core_ids
            trusted = self._is_trusted(path)
            if path is not None:
                parts.append(f"位置：{path}")
                source = self._source_of(path, trusted=trusted)
                if source:
                    parts.append(f"来源：{source}")
            if core:
                parts.append("状态：已并入 Core，不再作为扩展启用/停用；设置见对应 Core 设置页")
            elif mod_id in self._read_only_ids:
                parts.append("状态：随应用提供，可停用或重新启用，个人数据保留")
            elif trusted:
                parts.append("状态：随安装程序投放；可在此卸载，个人数据保留")
            if kind == "feature" and not core:
                if trusted:
                    status = "已启用" if self._mod_states.get(mod_id) else "已停用"
                    parts.append(f"授权：随安装包投放，{status}")
                elif self._feature_allowed():
                    parts.append("授权：按「允许功能扩展」启用")
                else:
                    parts.append("授权：未授权，功能不会加载")
            self.detail_label.setText("\n".join(parts))
            return
        self.detail_label.setText("")

    def _source_of(self, path, *, trusted: bool = False) -> str:
        """扩展来自哪儿：安装目录（随安装器投放）/ 用户数据目录 / 源码树。

        用户报过「初始没装却在加装扩展里看到旧扩展」——那批是用户数据目录里的旧副本
        （安装目录那份随旧安装一起删了）。把来源写在详情里，下次一眼能分清是谁装的。
        判据用 ``trust.is_trusted()``（标记 + 位置），和「授权」那一行同源，不另造口径。
        """
        if trusted:
            return "安装目录（随安装器投放）"
        try:
            target = Path(str(path)).resolve()
        except OSError:
            return ""
        try:
            user_base = (self._root() / "mods").resolve()
        except OSError:
            user_base = None
        if user_base is not None and (target == user_base or user_base in target.parents):
            return "用户数据目录（导入或资源中心安装）"
        return "源码树（开发环境）"

    def _feature_allowed(self) -> bool:
        config = getattr(self.host, "config", None)
        getter = getattr(config, "get", None)
        if not callable(getter):
            return False
        try:
            return bool(getter("allow_feature_mods"))
        except Exception:
            return False

    def _refresh_diagnostics(self) -> None:
        diagnostics = [str(item) for item in (getattr(self.host, "diagnostics", None) or [])]
        self.diagnostics_view.setPlainText("\n".join(diagnostics) if diagnostics else "（无诊断信息）")

    def _selected_mod(self) -> str | None:
        item = self.mods_list.currentItem()
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return str(data) if data is not None else None

    def _set_controls_enabled(self, enabled: bool) -> None:
        for widget in (
            self.filter_combo,
            self.mods_list,
            self.enable_button,
            self.disable_button,
            self.import_zip_button,
            self.import_dir_button,
            self.remove_button,
        ):
            widget.setEnabled(enabled)

    def _update_buttons(self, _row: int = -1) -> None:
        if not self._supported:
            self._set_controls_enabled(False)
            self._update_details(None)
            return
        mod_id = self._selected_mod()
        enabled = self._mod_states.get(mod_id) if mod_id is not None else None
        core = mod_id is not None and mod_id in self._core_ids
        self.enable_button.setEnabled(enabled is False and not core)
        self.disable_button.setEnabled(enabled is True and not core)
        self.remove_button.setEnabled(mod_id is not None and not core and mod_id not in self._read_only_ids)
        self._update_details(mod_id)

    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)

    def _reload(self) -> None:
        reload_mods = getattr(self.host, "reload_mods", None)
        if callable(reload_mods):
            try:
                reload_mods()
            except Exception as exc:
                self._set_status(f"重新加载扩展失败：{exc}")
        self._refresh()
        parent = self.parentWidget()
        while parent is not None:
            sync_fn = getattr(parent, "sync_contributions", None)
            if callable(sync_fn):
                try:
                    sync_fn()
                except RuntimeError:
                    pass
                break
            parent = parent.parentWidget()

    def sync_feature_flag(self) -> None:
        """外部（如 DLC 安装弹窗）改动 ``allow_feature_mods`` 时静默同步勾选框基线。"""
        config = getattr(self.host, "config", None)
        if config is None:
            return
        value = bool(config.get("allow_feature_mods"))
        self._initial_feature = value
        self.feature_check.blockSignals(True)
        try:
            self.feature_check.setChecked(value)
        finally:
            self.feature_check.blockSignals(False)

    def select_mod(self, mod_id: str) -> bool:
        """在已安装扩展列表中高亮选中指定 ``mod_id``。"""
        target = str(mod_id or "").strip()
        if not target:
            return False
        for row in range(self.mods_list.count()):
            item = self.mods_list.item(row)
            if item is not None and str(item.data(Qt.ItemDataRole.UserRole) or "") == target:
                self.mods_list.setCurrentRow(row)
                self.mods_list.scrollToItem(item)
                return True
        return False

    def _set_enabled(self, enabled: bool) -> None:
        mod_id = self._selected_mod()
        _, mod_state = self._load_api()
        if mod_id is None or mod_state is None:
            return
        try:
            mod_state.set_enabled(self._root(), mod_id, enabled)
        except Exception as exc:
            self._set_status(f"操作失败：{exc}")
            return
        self._set_status(f"已{'启用' if enabled else '停用'} {mod_id}")
        self._reload()

    def _import_zip(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(self, "选择扩展包", "", "扩展包 (*.zip);;所有文件 (*)")
        if path:
            self._install(Path(path))

    def _import_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择扩展目录")
        if path:
            self._install(Path(path))

    # ------------------------------------------------------------ 从链接安装
    def _set_url_status(self, text: str) -> None:
        self.url_status.setText(str(text or ""))

    def _current_aboutme_url(self) -> str:
        folder = str(self.aboutme_combo.currentData() or "")
        return aboutme_repo.tree_url(folder) if folder else aboutme_repo.REPO_URL

    def _sync_aboutme_url(self, *_args) -> None:
        new_url = self._current_aboutme_url()
        if hasattr(self, "aboutme_url"):
            self.aboutme_url.setText(new_url)
        if hasattr(self, "url_input"):
            current = self.url_input.text().strip()
            if current and aboutme_repo.is_tree_url(current):
                self.url_input.setText(new_url)

    def _open_aboutme_url(self) -> None:
        QDesktopServices.openUrl(QUrl(self._current_aboutme_url()))

    def _fill_aboutme_url(self) -> None:
        url = self._current_aboutme_url()
        self.url_input.setText(url)
        self.url_input.setFocus()
        self._set_url_status("已填入角色目录链接；点「下载并安装」开始逐个取回精灵表。")

    def _quick_install_aboutme(self) -> None:
        url = self._current_aboutme_url()
        if hasattr(self, "url_input"):
            self.url_input.setText(url)
        self._start_aboutme_one_stop(url)

    def _set_url_busy(self, busy: bool) -> None:
        self.url_install_button.setEnabled(not busy)
        if hasattr(self, "aboutme_quick_install_button"):
            self.aboutme_quick_install_button.setEnabled(not busy)

    def _settings_dialog(self):
        parent = self.parentWidget()
        while parent is not None:
            if hasattr(parent, "commit_external_key"):
                return parent
            parent = parent.parentWidget()
        return None

    def _default_dlc_dir(self) -> Path:
        config = getattr(self.host, "config", None)
        configured = str(config.get("dlc_install_dir") or "").strip() if config else ""
        return dlc_installers.default_install_base_dir(
            self._root(),
            dlc_model.KIND_CHARACTER_PACK,
            dlc_install_dir=configured,
        )

    def _remember_dlc_install_dir(self, base_dir: Path) -> None:
        value = str(Path(base_dir))
        config = getattr(self.host, "config", None)
        if config is not None:
            config.set("dlc_install_dir", value)
        dialog = self._settings_dialog()
        if dialog is not None:
            commit_key = getattr(dialog, "commit_external_key", None)
            if callable(commit_key):
                commit_key("dlc_install_dir", value)
            page_for = getattr(dialog, "page_for_key", None)
            dlc_page = page_for("dlc") if callable(page_for) else None
            if dlc_page is not None and hasattr(dlc_page, "dlc_install_dir_edit"):
                dlc_page.dlc_install_dir_edit.setText(value)
                dlc_page._initial_dlc_install_dir = value

    def _cancel_url_job(self) -> None:
        if self._url_job is not None:
            cancel = getattr(self._url_job, "cancel", None)
            if callable(cancel):
                cancel()

    def _start_aboutme_one_stop(
        self,
        url: str,
        *,
        install_base_dir: Path | None = None,
        activate_after_install: bool | None = None,
    ) -> None:
        if self._url_job is not None and self._url_job.isRunning():
            self._set_url_status("上一个下载还没结束。")
            return
        parsed = aboutme_repo.parse_tree_url(url)
        folder = parsed[3].rstrip("/").rsplit("/", 1)[-1] if parsed else "character"
        label = aboutme_repo.pack_name(folder) if parsed else folder
        config = getattr(self.host, "config", None)
        if install_base_dir is None:
            font_size = int(config.get("ui_font_size") or 13) if config else 13
            choice = prompt_dlc_install_location(
                self,
                title="选择角色包安装位置",
                item_name=label,
                kind_label="aboutme 角色包",
                default_dir=self._default_dlc_dir(),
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
                self._remember_dlc_install_dir(chosen_base)
        else:
            chosen_base = Path(install_base_dir)
            activate_char = (
                True if activate_after_install is None else bool(activate_after_install)
            )

        self._pending_url_activate = bool(activate_char)
        self._set_url_busy(True)
        self.url_progress.begin(0, show_connections=False)
        target_preview = chosen_base / f"character.{folder}"
        self.url_progress.set_status(f"正在下载「{label}」→ 安装目标：{target_preview}")
        self._set_url_status(f"正在下载「{label}」…")
        policy, custom_prefix = read_mirror_config(config)
        job = _UrlOneStopJob(
            url,
            self._root(),
            install_base_dir=chosen_base,
            all_actions=self.aboutme_all.isChecked(),
            mirror_policy=policy,
            custom_mirror_prefix=custom_prefix,
        )
        _ACTIVE_URL_JOBS.add(job)

        def _finished() -> None:
            _ACTIVE_URL_JOBS.discard(job)
            cancelled_now = (
                self._url_job is job and job.cancelled() and not self._disposed
            )
            if self._url_job is job:
                self._url_job = None
            try:
                job.deleteLater()
            except RuntimeError:
                pass
            if cancelled_now:
                self._set_url_busy(False)
                self.url_progress.fail("已取消下载。")
                self._set_url_status("已取消下载。")

        job.finished.connect(_finished)
        job.multi_progress.connect(self.url_progress.update_multi_progress)
        job.phase.connect(self.url_progress.set_installing)
        job.done.connect(self._on_one_stop_done)
        self._url_job = job
        job.start()

    def _on_one_stop_done(
        self, ok: bool, message: str, character_id: str, install_dir: str
    ) -> None:
        if self._disposed:
            return
        self._url_job = None
        self._set_url_busy(False)
        activate = self._pending_url_activate
        self._pending_url_activate = False
        if ok:
            self._last_url_char_id = character_id
            self._last_url_install_dir = install_dir
            self.url_open_dir_button.setEnabled(bool(install_dir) and Path(install_dir).exists())
            self.url_switch_button.setEnabled(bool(character_id))
            reload_async = getattr(self.host, "reload_mods_async", None)
            if callable(reload_async):
                self._set_url_busy(True)
                self.url_switch_button.setEnabled(False)
                self.url_progress.set_installing("已安装，正在刷新角色…")

                def ready(error):
                    if self._disposed:
                        return
                    self._set_url_busy(False)
                    self.url_switch_button.setEnabled(bool(character_id))
                    result = message
                    if error:
                        result += f"（热加载失败：{error}）"
                        self.url_progress.fail(result)
                    else:
                        if activate and self.host.select_loaded_character(character_id):
                            result += "（已立即切换为当前角色）"
                        else:
                            self.host.refresh_character_names()
                        self.url_progress.finish(result)
                    self._set_url_status(result)

                reload_async(ready, content_only=True)
                return
            final_msg = message
            if activate and character_id and self._activate_character(character_id):
                final_msg = f"{message}（已立即切换为当前角色，可在右键「切换角色」中使用）"
            else:
                self._reload()
                refresh_chars = getattr(self.host, "refresh_character_names", None)
                if callable(refresh_chars):
                    refresh_chars()
            self.url_progress.finish(final_msg)
            self._set_url_status(final_msg)
        else:
            self.url_progress.fail(message)
            self._set_url_status(message)

    def _activate_character(self, character_id: str) -> bool:
        activator = getattr(self.host, "activate_installed_character", None)
        if callable(activator):
            ok = bool(activator(character_id))
            self._refresh()
            return ok
        self._reload()
        refresh_chars = getattr(self.host, "refresh_character_names", None)
        if callable(refresh_chars):
            refresh_chars()
        return True

    def _switch_last_url_character(self) -> None:
        if not self._last_url_char_id:
            return
        if self._activate_character(self._last_url_char_id):
            self._set_url_status(f"已切换当前角色为 {self._last_url_char_id}")

    def _open_last_url_dir(self) -> None:
        if self._last_url_install_dir and Path(self._last_url_install_dir).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._last_url_install_dir))

    def _on_url_progress(self, done: int, total: int, label: str) -> None:
        if self._disposed:
            return
        total = max(1, int(total or 1))
        self._set_url_status(f"正在下载素材 {int(done)}/{total}：{label}")

    def _on_zip_progress(self, done: int, total: int) -> None:
        if self._disposed:
            return
        self.url_progress.update_progress(done, total)

    def _install_from_url(self) -> None:
        from ...mods import url_install

        raw = self.url_input.text().strip()
        try:
            url = url_install.normalize_url(raw)
        except url_install.UrlInstallError as exc:
            self._set_url_status(str(exc))
            return
        if self._url_job is not None and self._url_job.isRunning():
            self._set_url_status("上一个下载还没结束。")
            return
        if url_install.is_tree_url(url):
            self._start_aboutme_one_stop(url)
            return
        self._set_url_busy(True)
        self.url_progress.begin(0, show_connections=False)
        self.url_progress.set_status("正在下载扩展压缩包…")
        self._set_url_status("正在下载…")
        policy, custom_prefix = read_mirror_config(getattr(self.host, "config", None))
        job = _UrlPreviewJob(
            url,
            self._root(),
            self.aboutme_all.isChecked(),
            mirror_policy=policy,
            custom_mirror_prefix=custom_prefix,
        )
        _ACTIVE_URL_JOBS.add(job)
        job.finished.connect(lambda: _ACTIVE_URL_JOBS.discard(job))
        job.finished.connect(job.deleteLater)
        job.ready.connect(self._on_url_preview)
        job.failed.connect(self._on_url_failed)
        job.progress.connect(self._on_url_progress)
        job.zip_progress.connect(self._on_zip_progress)
        self._url_job = job
        job.start()

    def _on_url_failed(self, reason: str, message: str) -> None:
        from ...mods.url_install import discard

        if self._disposed:
            return
        self._url_job = None
        self._set_url_busy(False)
        labels = {
            "cancelled": "已取消下载",
            "invalid_url": "链接无效",
            "not_zip": "链接内容不是 zip",
            "network": "网络不可达",
            "timeout": "下载超时",
            "rate_limit": "请求过于频繁",
            "protocol": "包结构无法识别",
            "unsupported": "不是可安装的包",
        }
        status_text = labels.get(reason, "下载失败") if reason == "cancelled" else f"{labels.get(reason, '下载失败')}：{message}"
        self.url_progress.fail(status_text)
        self._set_url_status(status_text)
        discard(getattr(self, "_url_zip", "") or None)
        self._url_zip = ""
        self._url_preview = None

    def _on_url_preview(self, preview, path: str) -> None:
        from ...mods.url_install import discard

        if self._disposed:
            discard(path)
            return
        self._url_job = None
        self._set_url_busy(False)
        self._url_zip = str(path)
        self._url_preview = preview
        detail = preview.label
        if preview.version:
            detail += f" · v{preview.version}"
        if preview.source:
            detail += f"\n来源：{preview.source}"
        detail += "\n\n只从你信任的来源安装。功能扩展需要先允许功能扩展。"
        answer = QMessageBox.question(
            self,
            "确认安装",
            f"要安装「{preview.name}」吗？\n\n{detail}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            discard(self._url_zip)
            self._url_zip = ""
            self._url_preview = None
            self.url_progress.fail("已取消，未安装。")
            self._set_url_status("已取消，未安装。")
            return
        self._start_url_install()

    def _start_url_install(self) -> None:
        if not self._url_zip or self._url_preview is None:
            return
        allow_feature = bool(
            getattr(self.host, "config", None).get("allow_feature_mods")
            if getattr(self.host, "config", None) is not None
            else False
        )
        self._set_url_busy(True)
        self.url_progress.set_installing("正在解压并安装…")
        self._set_url_status("正在安装…")
        job = _UrlInstallJob(
            self._url_zip, self._root(), self._url_preview, allow_feature
        )
        _ACTIVE_URL_JOBS.add(job)
        job.finished.connect(lambda: _ACTIVE_URL_JOBS.discard(job))
        job.finished.connect(job.deleteLater)
        job.done.connect(self._on_url_installed)
        self._url_job = job
        job.start()

    def _on_url_installed(
        self, ok: bool, message: str, char_id: str = "", install_dir: str = ""
    ) -> None:
        from ...mods.url_install import discard

        if self._disposed:
            discard(self._url_zip)
            return
        self._url_job = None
        self._set_url_busy(False)
        discard(self._url_zip)
        self._url_zip = ""
        self._url_preview = None
        self._set_url_status(message)
        if ok:
            self.url_progress.finish(message)
            if char_id:
                self._last_url_char_id = char_id
                self._last_url_install_dir = install_dir
                self.url_switch_button.setEnabled(True)
            self.url_open_dir_button.setEnabled(bool(install_dir) and Path(install_dir).exists())
            self._reload()
            refresh_chars = getattr(self.host, "refresh_character_names", None)
            if callable(refresh_chars):
                refresh_chars()
            QMessageBox.information(self, "安装完成", message)
        else:
            self.url_progress.fail(message)
            QMessageBox.warning(self, "安装失败", message)

    def dispose(self) -> None:
        self._disposed = True
        if self._url_job is not None:
            cancel = getattr(self._url_job, "cancel", None)
            if callable(cancel):
                cancel()
        self._url_job = None
        super().dispose()

    def _install(self, source: Path) -> None:
        installer, _ = self._load_api()
        if installer is None:
            return
        try:
            ok, message = installer.install(source, self._root())
        except Exception as exc:
            ok, message = False, f"安装失败：{exc}"
        self._set_status(message)
        if ok:
            self._reload()

    def _remove(self) -> None:
        mod_id = self._selected_mod()
        installer, _ = self._load_api()
        if mod_id is None or installer is None:
            return
        trusted = mod_id in self._trusted_ids
        extra = (
            "\n\n该扩展随安装程序投放；卸载后如需恢复，请重新运行安装向导或导入 ZIP。"
            if trusted
            else ""
        )
        answer = QMessageBox.question(
            self,
            "卸载扩展",
            f"确定要卸载扩展「{mod_id}」吗？\n\n"
            "只会删除扩展程序文件；扩展的个人数据（缓存、记录、设置）都会保留。"
            f"{extra}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            handler = getattr(self.parent(), "uninstall_mod", None)
            if callable(handler):
                ok, message = handler(mod_id)
            else:
                uninstall = getattr(self.host, "uninstall_mod", None)
                if callable(uninstall):
                    ok, message = uninstall(mod_id)
                else:
                    ok, message = installer.remove(self._root(), mod_id)
        except Exception as exc:
            ok, message = False, f"卸载失败：{exc}"
        self._set_status(message)
        if ok:
            self._refresh()

    def _on_feature_toggled(self, checked: bool) -> None:
        config = getattr(self.host, "config", None)
        if config is not None:
            config.set("allow_feature_mods", bool(checked))
        self._set_status("功能扩展开关已改变；保存后点「重新加载扩展」生效。")
        self.changed.emit()

    def _open_mod_prompts(self) -> None:
        parent = self.parentWidget()
        while parent is not None:
            select_page = getattr(parent, "select_page", None)
            if callable(select_page):
                select_page("manual#做 Mod")
                return
            parent = parent.parentWidget()
        nav = getattr(self.host, "navigate_settings", None)
        if callable(nav):
            nav("manual#做 Mod")

    def dirty(self) -> bool:
        return self.feature_check.isChecked() != self._initial_feature

    def confirm_save(self) -> None:
        config = getattr(self.host, "config", None)
        if config is not None:
            config.set("allow_feature_mods", self.feature_check.isChecked())
        self._initial_feature = self.feature_check.isChecked()

    def discard_changes(self) -> None:
        self.feature_check.blockSignals(True)
        self.feature_check.setChecked(self._initial_feature)
        self.feature_check.blockSignals(False)
        config = getattr(self.host, "config", None)
        if config is not None:
            config.set("allow_feature_mods", self._initial_feature)
        self.changed.emit()

    def keywords(self) -> list[str]:
        return [
            "扩展",
            "模组",
            "mod",
            "插件",
            "安装",
            "卸载",
            "启用",
            "停用",
            "诊断",
            "基础扩展",
            "加装扩展",
            "已并入 Core",
            "链接",
            "URL",
            "zip",
            "下载安装",
            "Watt Toolkit",
            "Steam++",
            "GitHub 加速",
            "install",
            "remove",
        ]
