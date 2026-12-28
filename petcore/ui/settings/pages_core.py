from __future__ import annotations

import os
import shutil
import sys
import threading
from contextlib import ExitStack
from pathlib import Path

from PySide6.QtCore import (
    QCoreApplication,
    QObject,
    QProcess,
    QRunnable,
    Qt,
    QThreadPool,
    QUrl,
    Signal,
)
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QColorDialog,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from ... import paths
from ...config import ANIM_FACING_GROUPS
from ...engine.geometry import DEFAULT_SCALE, SCALE_MAX, SCALE_MIN, SCALE_STEPS
from ...net.github_mirrors import (
    CUSTOM_MIRROR_POLICY,
    MIRROR_POLICY_OPTIONS,
    normalize_custom_prefix,
    normalize_policy,
)
from ...platform import autostart, hotkey_spec, screens
from ...platform.desktop import capabilities as desktop_capabilities
from ...storage import roots as storage_roots
from ..download_progress import DownloadPanel, format_bytes
from ..external_links import (
    CHARACTER_PACKS_URL,
    QUARK_URL,
    WATT_TOOLKIT_URL,
)
from ..rename_dialog import alias_bubble_text, prompt_alias
from .base import (
    SettingsPage,
    build_embedded_page,
    embedded_page_specs,
    make_button,
    make_checkbox,
    make_slider,
    make_spin,
    register_search_terms,
)
from .roots_job import RootsMoveJob


class _DshInstallSignals(QObject):
    finished = Signal(object)


class _CaptureProbeSignals(QObject):
    finished = Signal(object)


class _CaptureProbeWorker(QRunnable):
    def __init__(self, hwnd: int, signals: _CaptureProbeSignals) -> None:
        super().__init__()
        self.hwnd = int(hwnd)
        self.signals = signals

    def run(self) -> None:
        try:
            from ...platform.capture_probe import probe_window

            report = probe_window(self.hwnd)
        except Exception as exc:  # noqa: BLE001 - 自检失败要回原因
            report = {"supported": False, "reason": type(exc).__name__}
        try:
            self.signals.finished.emit(report)
        except RuntimeError:
            pass


class _DshInstallWorker(QRunnable):
    def __init__(self, signals: _DshInstallSignals) -> None:
        super().__init__()
        self.signals = signals

    def run(self) -> None:
        from ...platform import dsh_install

        try:
            result = dsh_install.install()
        except Exception:  # noqa: BLE001 - 异常不许穿出 QRunnable
            result = dsh_install.InstallResult(False, "internal")
        try:
            self.signals.finished.emit(result)
        except RuntimeError:
            pass


def _clamped_scale(value: float) -> float:
    return max(SCALE_MIN, min(SCALE_MAX, float(value)))


def _percent(scale: float) -> int:
    return int(round(_clamped_scale(scale) * 100))


def _fullscreen_hint():
    if sys.platform == "linux":
        return "Linux 识别 X11 和 XWayland 的全屏窗口。原生 Wayland 窗口可能无法识别，可从托盘手动隐藏。"
    if sys.platform == "darwin":
        return "macOS 根据当前桌面前台窗口的范围判断。"
    return ""


class GeneralPage(SettingsPage):
    import_config_requested = Signal()
    title = "常规"

    def __init__(self, host, parent=None):
        super().__init__(host, parent)
        self._autostart_supported = autostart.supported()
        self._autostart_initial = False
        if self._autostart_supported:
            try:
                self._autostart_initial = bool(autostart.is_enabled())
            except Exception:
                self._autostart_initial = False
        self._draft_character: str | None = None
        self._draft_autostart = self._autostart_initial

        card = self.section("桌宠")
        self.character_combo = QComboBox(self)
        self.character_combo.setMinimumWidth(180)
        self.rename_character_button = make_button("重命名…", self)
        self.rename_character_button.clicked.connect(self._rename_character)
        character_row = QWidget(self)
        character_layout = QHBoxLayout(character_row)
        character_layout.setContentsMargins(0, 0, 0, 0)
        character_layout.setSpacing(8)
        character_layout.addWidget(self.character_combo)
        character_layout.addWidget(self.rename_character_button)
        self._fill_character_combo()
        self._select_character(str(self.config().get("character") or ""))
        self._initial_character = self._current_character()
        self._initial_aliases = self._aliases()
        self.character_combo.currentIndexChanged.connect(self._on_character_changed)
        card.add_row(
            "角色",
            character_row,
            "选择桌宠当前使用的角色；「重命名…」只改显示名，留空恢复默认。",
            search_keys=("切换角色",),
            expand=True,
        )

        self.autostart_check = make_checkbox(self)
        self.autostart_check.setChecked(self._autostart_initial)
        if not self._autostart_supported:
            self.autostart_check.setEnabled(False)
            self.autostart_check.setToolTip("当前平台没有自启后端。")
        hint = "登录系统后自动运行 petcore（当前实例）。" if self._autostart_supported else "当前平台没有自启后端。"
        card.add_row("开机自动启动", self.autostart_check, hint, search_keys=("开机自启",))

        # 全屏自动隐藏：全局键（一个共享 watcher 作用所有宠），勾选即时写配置并
        # 立刻作用到宿主；取消/关闭时由 discard_changes() 回滚到打开时的快照。
        self._fullscreen_hide_supported = desktop_capabilities()["fullscreen_detection"].supported
        self._initial_auto_hide_fullscreen = bool(
            self.config().get("auto_hide_fullscreen", True)
        )
        self.auto_hide_fullscreen_check = make_checkbox(self)
        self.auto_hide_fullscreen_check.setChecked(self._initial_auto_hide_fullscreen)
        if not self._fullscreen_hide_supported:
            self.auto_hide_fullscreen_check.setEnabled(False)
            self.auto_hide_fullscreen_check.setToolTip("当前系统没有可用的全屏检测后端。")
        self.auto_hide_fullscreen_check.toggled.connect(self._on_auto_hide_changed)
        card.add_row(
            "全屏时自动隐藏",
            self.auto_hide_fullscreen_check,
            "全屏游戏或视频期间自动隐藏桌宠。" + _fullscreen_hint(),
        )

        data_card = self.section("数据")
        self._data_root = Path(str(getattr(self.host, "root", "") or Path.cwd()))
        self._cache_root = paths.cache_root() or self._data_root
        self._pointer_path = paths.pointer_path()
        self._roots_job: RootsMoveJob | None = None

        self.import_config_button = make_button("选择文件…", self)
        self.import_config_button.setObjectName("importConfigButton")
        self.import_config_button.clicked.connect(self.import_config_requested)
        data_card.add_row(
            "导入旧配置",
            self.import_config_button,
            "选择旧版 config.json 或单宠配置。只导入仍适用的设置，确认前可查看变更。",
            search_keys=("导入旧配置", "导入设置", "迁移设置", "同步旧设置", "config-slot", "config-pet"),
        )

        self.data_dir_label = self._path_label(self._data_root, data_card)
        self.data_change_button = make_button("更改位置…", self)
        self.data_change_button.clicked.connect(lambda: self._change_root("data"))
        self.data_open_button = make_button("打开", self)
        self.data_open_button.clicked.connect(self._open_data_dir)
        data_card.add_row(
            "数据目录",
            self._path_row(
                self.data_dir_label, self.data_change_button, self.data_open_button
            ),
            "配置、会话、记忆、日志与扩展都保存在这里。改位置会把现有内容复制到新目录，"
            "完成后需要重启；搬迁期间请不要改其它设置。",
            search_keys=("打开数据目录", "数据目录", "数据位置", "搬迁", "移动", "更改"),
            expand=True,
        )

        self.cache_dir_label = self._path_label(self._cache_root, data_card)
        self.cache_change_button = make_button("更改位置…", self)
        self.cache_change_button.clicked.connect(lambda: self._change_root("cache"))
        self.cache_open_button = make_button("打开", self)
        self.cache_open_button.clicked.connect(self._open_cache_dir)
        self.cache_clear_button = make_button("清空缓存", self)
        self.cache_clear_button.clicked.connect(self._clear_cache)
        data_card.add_row(
            "缓存目录",
            self._path_row(
                self.cache_dir_label,
                self.cache_change_button,
                self.cache_open_button,
                self.cache_clear_button,
            ),
            "语音合成、市场下载包与更新包这类可重建的数据放这里；放到大盘可省下 C 盘空间，"
            "清空只删这些缓存，不动会话与配置。",
            search_keys=("缓存目录", "缓存位置", "清空缓存", "搬迁", "移动", "C 盘"),
            expand=True,
        )

        self.roots_panel = DownloadPanel(
            self, with_cancel=True, object_name="rootsProgress", accessible_name="目录搬迁进度"
        )
        self.roots_panel.cancel_requested.connect(self._cancel_root_move)
        data_card.add_widget(self.roots_panel)

        import_button = make_button("导入角色目录", self)
        import_button.clicked.connect(self._import_character)
        import_zip_button = make_button("导入角色 ZIP", self)
        import_zip_button.clicked.connect(self._import_character_zip)
        import_row = QWidget(self)
        import_layout = QHBoxLayout(import_row)
        import_layout.setContentsMargins(0, 0, 0, 0)
        import_layout.setSpacing(8)
        import_layout.addWidget(import_button)
        import_layout.addWidget(import_zip_button)
        self.import_status = QLabel("支持包含 videos/ 和 manifest.json 的角色目录或 ZIP。", self)
        self.import_status.setObjectName("settingHint")
        self.import_status.setWordWrap(True)
        data_card.add_row(
            "角色资源包",
            import_row,
            "选择角色目录或 ZIP 后生成并安装 content mod；不会覆盖已有角色。",
            expand=True,
        )
        data_card.add_widget(self.import_status)

        dlc_row = QWidget(self)
        dlc_layout = QHBoxLayout(dlc_row)
        dlc_layout.setContentsMargins(0, 0, 0, 0)
        dlc_layout.setSpacing(8)
        self.open_dlc_button = make_button("前往「资源与 DLC」", dlc_row, primary=True)
        self.open_dlc_button.setObjectName("openDlcFromGeneralButton")
        self.open_dlc_button.clicked.connect(lambda: self._open_dlc_page("dlc"))
        self.open_packs_github_button = make_button("打开 GitHub", dlc_row)
        self.open_packs_github_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(CHARACTER_PACKS_URL))
        )
        self.open_packs_quark_button = make_button("夸克网盘", dlc_row)
        self.open_packs_quark_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(QUARK_URL))
        )
        dlc_layout.addWidget(self.open_dlc_button)
        dlc_layout.addWidget(self.open_packs_github_button)
        dlc_layout.addWidget(self.open_packs_quark_button)
        dlc_layout.addStretch(1)
        data_card.add_row(
            "在线素材包与 DLC",
            dlc_row,
            "新上架的角色素材包、本地模型与小游戏 DLC 统一在「资源与 DLC」按需下载、更新与管理；"
            "也可在浏览器打开 GitHub 或夸克网盘手动下载后从上方「角色资源包」导入。",
            search_keys=(
                "在线素材包",
                "素材包",
                "DLC",
                "角色素材",
                "动画包",
                "本地模型",
                "夸克网盘",
                "GitHub",
            ),
            expand=True,
        )

        self.mirror_combo = QComboBox(self)
        for label, value in MIRROR_POLICY_OPTIONS:
            self.mirror_combo.addItem(label, value)
        self.mirror_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.mirror_combo.setMinimumContentsLength(18)
        self._initial_mirror = normalize_policy(
            self.config().get("pack_mirror_policy")
        )
        self.mirror_combo.setCurrentIndex(
            max(0, self.mirror_combo.findData(self._initial_mirror))
        )
        self.mirror_combo.currentIndexChanged.connect(self._on_mirror_changed)
        data_card.add_row(
            "下载镜像",
            self.mirror_combo,
            "作用于 GitHub 下载（资源与 DLC、Core 更新包、角色包与角色目录）。"
            "默认「自动」保持 GitHub 签名直链优先 + jsDelivr 分片兜底；"
            "公益镜像与自定义前缀由第三方提供，下载前校验 SHA-256 并在失败时自动回退官方源。",
            search_keys=(
                "下载镜像",
                "镜像",
                "mirror",
                "jsdelivr",
                "gh-proxy",
                "ghfast",
                "ghproxy",
                "公益镜像",
                "自定义镜像",
                "加速",
                "源",
            ),
            expand=True,
        )

        custom_mirror_box = QWidget(self)
        custom_mirror_layout = QVBoxLayout(custom_mirror_box)
        custom_mirror_layout.setContentsMargins(0, 0, 0, 0)
        custom_mirror_layout.setSpacing(4)
        self.custom_mirror_edit = QLineEdit(custom_mirror_box)
        self.custom_mirror_edit.setObjectName("customMirrorPrefix")
        self.custom_mirror_edit.setClearButtonEnabled(True)
        self.custom_mirror_edit.setPlaceholderText(
            "例如 https://gh-proxy.com/（仅支持 https://，留空则回退官方源）"
        )
        self._initial_custom_mirror = normalize_custom_prefix(
            self.config().get("pack_mirror_custom_url")
        )
        self.custom_mirror_edit.setText(self._initial_custom_mirror)
        self.custom_mirror_edit.textChanged.connect(self._on_custom_mirror_changed)
        custom_mirror_layout.addWidget(self.custom_mirror_edit)
        self.custom_mirror_hint = QLabel("", custom_mirror_box)
        self.custom_mirror_hint.setObjectName("settingHint")
        self.custom_mirror_hint.setWordWrap(True)
        self.custom_mirror_hint.hide()
        custom_mirror_layout.addWidget(self.custom_mirror_hint)
        data_card.add_row(
            "自定义镜像前缀",
            custom_mirror_box,
            "只在上方选择「自定义镜像前缀」时启用；填写无凭据的 https:// 代理根地址。",
            search_keys=("自定义镜像", "镜像前缀", "gh-proxy", "ghproxy", "proxy"),
            expand=True,
        )
        self.custom_mirror_edit.setAccessibleName("自定义镜像前缀")
        self._sync_custom_mirror_state()

        self.open_watt_toolkit_button = make_button("下载 Watt Toolkit", self)
        self.open_watt_toolkit_button.setObjectName("openWattToolkitButton")
        self.open_watt_toolkit_button.setToolTip(
            "开源免费的本地网络加速工具（原 Steam++）：开启「网络加速 → GitHub」即可加速下载"
        )
        self.open_watt_toolkit_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(WATT_TOOLKIT_URL))
        )
        data_card.add_row(
            "GitHub 加速工具",
            self.open_watt_toolkit_button,
            "若 GitHub 连接慢、超时或更新/素材包下载失败，推荐安装免费开源工具 Watt Toolkit（原 Steam++）："
            "打开后进入「网络加速」勾选 GitHub 一键加速即可显著改善下载速度。",
            search_keys=(
                "Watt Toolkit",
                "Steam++",
                "GitHub 加速",
                "下载加速",
                "网络加速",
                "加速工具",
            ),
        )

        dsh_card = self.section("DSH 连接")
        dsh_row = QWidget(self)
        dsh_layout = QHBoxLayout(dsh_row)
        dsh_layout.setContentsMargins(0, 0, 0, 0)
        dsh_layout.setSpacing(8)
        self.dsh_install_button = make_button("安装/更新 DSH 通道", self)
        self.dsh_install_button.clicked.connect(self._install_dsh)
        self.dsh_check_button = make_button("检查连接", self)
        self.dsh_check_button.clicked.connect(self._check_dsh)
        dsh_layout.addWidget(self.dsh_install_button)
        dsh_layout.addWidget(self.dsh_check_button)
        dsh_layout.addStretch(1)
        dsh_card.add_row(
            "通道插件",
            dsh_row,
            "把随包 dsh-pet-bridge v2（状态事件 + 聊天通道）写入 ~/.dsh，并注册到 desktop profile；升级时移除旧 dsh-pet-channel；需要重启 DSH 桌面端。",
            expand=True,
        )
        self.dsh_status = QLabel("", self)
        self.dsh_status.setObjectName("settingHint")
        self.dsh_status.setWordWrap(True)
        dsh_card.add_widget(self.dsh_status)
        self._refresh_dsh_status()

        app_card = self.section("应用")
        quit_button = make_button("退出桌宠", self)
        quit_button.clicked.connect(self._quit_app)
        app_card.add_row("退出", quit_button, "关闭桌宠、托盘图标与所有扩展。")

    def config(self):
        return self.host.config

    # ------------------------------------------------------------ 存储位置
    def _path_label(self, path: Path, parent) -> QLineEdit:
        """只读路径框：可选中复制、不会把整行撑宽（QLabel 的长路径没有断点）。"""
        field = QLineEdit(str(path), parent)
        field.setObjectName("settingHint")
        field.setReadOnly(True)
        field.setMinimumWidth(100)
        field.setToolTip(str(path))
        field.setCursorPosition(0)
        return field

    def _path_row(self, label: QWidget, *buttons) -> QWidget:
        row = QWidget(self)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(label, 1)
        for button in buttons:
            layout.addWidget(button)
        return row

    def _open_cache_dir(self) -> None:
        self._cache_root.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._cache_root)))

    def pack_download_dir(self) -> Path:
        """素材包默认落地目录：桌宠目录下的 ``tmp``，不可写才退到数据目录。"""
        candidates = [paths.install_root() / "tmp", self._data_root / "tmp"]
        for candidate in candidates:
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                probe = candidate / f".write-{os.getpid()}"
                probe.write_bytes(b"")
                probe.unlink()
                return candidate
            except OSError:
                continue
        return self._data_root / "tmp"

    def _set_roots_busy(self, busy: bool) -> None:
        for widget in (
            self.import_config_button,
            self.data_change_button,
            self.data_open_button,
            self.cache_change_button,
            self.cache_open_button,
            self.cache_clear_button,
        ):
            widget.setEnabled(not busy)

    def _change_root(self, kind: str) -> None:
        if self._roots_job is not None:
            QMessageBox.information(
                self, "搬迁中", "上一次搬家还在进行，请等它结束或先点进度条下面的「取消」。"
            )
            return
        current = self._data_root if kind == "data" else self._cache_root
        title = "数据目录" if kind == "data" else "缓存目录"
        chosen = QFileDialog.getExistingDirectory(self, f"选择新的{title}", str(current.parent))
        if not chosen:
            return
        target = Path(chosen)
        problem = storage_roots.validate_target(current, target)
        if problem:
            QMessageBox.warning(self, title, f"这个位置不能用：{problem}")
            return
        include = None if kind == "data" else storage_roots.CACHE_PARTS
        plan = storage_roots.plan_move(current, include=include)
        if not plan.items:
            QMessageBox.information(self, title, "这里没有需要搬迁的文件。")
            return
        answer = QMessageBox.question(
            self,
            f"搬迁{title}",
            f"将把 {plan.files} 个文件（{format_bytes(plan.total_bytes)}）复制到\n{target}\n\n"
            "重启后切换到新目录，旧目录会保留为备份。搬迁期间请不要修改设置。继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        pointer = storage_roots.read_pointer(self._pointer_path) or storage_roots.Pointer()
        if kind == "data":
            pointer = storage_roots.Pointer(data_root=target, cache_root=pointer.cache_root)
        else:
            pointer = storage_roots.Pointer(data_root=pointer.data_root, cache_root=target)
        job = RootsMoveJob(
            source=current,
            target=target,
            pointer_path=self._pointer_path,
            pointer_after=pointer,
            kind=kind,
            include=include,
        )
        job.progress.connect(self._on_root_progress)
        job.done.connect(self._on_root_moved)
        job.failed.connect(self._on_root_failed)
        job.cancelled.connect(self._on_root_cancelled)
        self._roots_job = job
        self._set_roots_busy(True)
        self.roots_panel.begin(plan.total_bytes, show_connections=False)
        self.roots_panel.set_status(f"正在复制到 {target}…")
        job.start()

    def _on_root_progress(self, done: int, total: int) -> None:
        job = self._roots_job
        if job is not None and self.sender() is job and not job.is_cancelled():
            self.roots_panel.update_progress(done, total)

    def _cancel_root_move(self) -> None:
        if self._roots_job is None:
            return
        if self._roots_job.cancel():
            self.roots_panel.set_status("正在取消搬迁，请等待后台任务结束…")
        else:
            self.roots_panel.set_status("正在提交搬迁结果，请稍候…")

    def _on_root_moved(self, outcome) -> None:
        if self._roots_job is None or self.sender() is not self._roots_job:
            return
        self._roots_job = None
        self._set_roots_busy(False)
        if outcome.kind == "data":
            self._data_root = Path(outcome.target)
            self.data_dir_label.setText(str(self._data_root))
            label = "数据目录"
        else:
            self._cache_root = Path(outcome.target)
            self.cache_dir_label.setText(str(self._cache_root))
            label = "缓存目录"
        self.roots_panel.finish(
            f"已复制 {outcome.files} 个文件（{format_bytes(outcome.bytes)}）。重启后生效，旧目录保留为备份。"
        )
        box = QMessageBox(self)
        box.setWindowTitle(f"{label}已搬迁")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f"{label}已复制到以下位置，重启后生效。\n{outcome.target}")
        box.setInformativeText(
            f"旧目录会保留为备份。\n{outcome.source}\n\n"
            "建议立即重启。选择「稍后」后，重启前的更改仍写入旧目录，不会自动同步到新目录。"
        )
        restart = box.addButton("立即重启", QMessageBox.ButtonRole.AcceptRole)
        later = box.addButton("稍后", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(later)
        box.exec()
        if box.clickedButton() is restart:
            self._restart_app()

    def _on_root_failed(self, message: str) -> None:
        if self._roots_job is None or self.sender() is not self._roots_job:
            return
        self._roots_job = None
        self._set_roots_busy(False)
        self.roots_panel.fail(f"搬迁失败：{message}（启动目录未切换）")

    def _on_root_cancelled(self) -> None:
        if self._roots_job is None or self.sender() is not self._roots_job:
            return
        self._roots_job = None
        self._set_roots_busy(False)
        self.roots_panel.fail("已取消；已复制的文件留在新目录里。")

    def _restart_app(self) -> None:
        QProcess.startDetached(sys.executable, list(sys.argv[1:]))
        app = QCoreApplication.instance()
        if app is not None:
            app.quit()

    def _clear_cache(self) -> None:
        targets = [
            paths.cache_dir(self._data_root, *part.split("/"))
            for part in storage_roots.CACHE_PARTS
        ]
        existing = [path for path in targets if path.is_dir()]
        if not existing:
            QMessageBox.information(self, "清空缓存", "缓存目录已经是空的。")
            return
        total = 0
        for path in existing:
            for current, _dirs, files in os.walk(path):
                for name in files:
                    try:
                        total += (Path(current) / name).stat().st_size
                    except OSError:
                        continue
        answer = QMessageBox.question(
            self,
            "清空缓存",
            f"将删除语音缓存、市场下载包与更新包（约 {format_bytes(total)}），"
            "会话、记忆与配置不受影响。继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        removed = 0
        for path in existing:
            try:
                shutil.rmtree(path)
                removed += 1
            except OSError:
                continue
        for path in existing:
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError:
                continue
        QMessageBox.information(self, "清空缓存", f"已清空 {removed} 个缓存目录。")

    def _open_dlc_page(self, target: str) -> None:
        parent = self.parentWidget()
        while parent is not None:
            selector = getattr(parent, "select_page", None)
            if callable(selector):
                selector(target)
                return
            parent = parent.parentWidget()
        nav = getattr(self.host, "navigate_settings", None)
        if callable(nav):
            nav(target)

    def dispose(self) -> None:
        job = self._roots_job
        self._roots_job = None
        if job is not None:
            job.dispose()

    def _refresh_dsh_status(self) -> None:
        from ...platform import dsh_install

        state = dsh_install.status()
        if not state.get("profile_exists"):
            text = "未找到 ~/.dsh/profiles/desktop；先安装并启动 DSH 桌面端。"
        elif state.get("installed"):
            text = "已安装到 desktop profile；点「检查连接」测试通道是否在线。"
        else:
            text = "尚未安装。"
        self.dsh_status.setText(text)

    def _install_dsh(self) -> None:
        answer = QMessageBox.question(
            self,
            "安装 DSH 通道",
            "会把随包插件写入 ~/.dsh/local-plugins，并修改 desktop profile 的 package.json（先备份）。\n"
            "需要重启 DSH 桌面端生效。继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.dsh_install_button.setEnabled(False)
        self.dsh_status.setText("正在安装/更新 DSH 通道…")
        signals = _DshInstallSignals()
        signals.finished.connect(self._on_dsh_installed)
        self._dsh_install_signals = signals
        QThreadPool.globalInstance().start(_DshInstallWorker(signals))

    def _on_dsh_installed(self, result) -> None:
        self.dsh_install_button.setEnabled(True)
        if getattr(result, "ok", False):
            message = "已安装；请重启 DSH 桌面端。"
        else:
            reason = str(getattr(result, "reason", "") or "internal")
            message = "安装失败：" + {
                "no_profile": "未找到 ~/.dsh/profiles/desktop",
                "plugins_missing": "安装包缺少 integrations 插件",
                "bad_profile": "profile/package.json 无法解析",
                "backup_failed": "无法备份 package.json",
                "write_failed": "无法写入 profile/package.json",
                "link_failed": "创建 node_modules 联接失败（已回滚 package.json）",
            }.get(reason, reason)
        QMessageBox.information(self, "DSH 通道", message)
        self._refresh_dsh_status()

    def _check_dsh(self) -> None:
        client = getattr(self.host, "dsh", None)
        if client is None:
            self.dsh_status.setText("DSH 客户端未初始化。")
            return
        try:
            info = client.ping()
            self.dsh_status.setText(
                f"通道在线：{info.get('plugin') or 'dsh-pet-bridge'} · v{info.get('version') or '?'}"
            )
        except Exception as exc:  # noqa: BLE001
            reason = str(getattr(exc, "reason", "") or "offline")
            self.dsh_status.setText(f"通道离线（{reason}）；先启动 DSH 或安装/重启插件。")

    def _select_character(self, character_id: str) -> None:
        if self.character_combo.count() == 0:
            return
        index = self.character_combo.findData(character_id)
        self.character_combo.setCurrentIndex(index if index >= 0 else 0)

    def _fill_character_combo(self, selected: str | None = None) -> None:
        """按当前别名重建下拉项（文本是「别名 or 目录名」，data 永远是角色 id）。"""
        if selected is None:
            selected = self._current_character()
        self.character_combo.blockSignals(True)
        try:
            self.character_combo.clear()
            for spec in self.host.characters():
                self.character_combo.addItem(str(spec.name), str(spec.id))
            self._select_character(selected or str(self.config().get("character") or ""))
        finally:
            self.character_combo.blockSignals(False)

    def _aliases(self) -> dict[str, str]:
        raw = self.config().get("character_aliases")
        return dict(raw) if isinstance(raw, dict) else {}

    def refresh_characters(
        self,
        selected: str | None = None,
        *,
        advance_baseline: bool = False,
    ) -> None:
        """别名变化或装完新角色后刷下拉列表；``advance_baseline=True`` 同步推进保存基线。

        装完即切或右键重命名都属于立即生效的用户动作，需要推基线才不会被取消回滚。
        """
        self._fill_character_combo(selected)
        self._initial_aliases = self._aliases()
        if advance_baseline and selected:
            self._initial_character = self._current_character()
            self._draft_character = self._initial_character

    def _character_default_name(self, character_id: str) -> str:
        lookup = getattr(self.host, "character_default_name", None)
        if callable(lookup):
            return str(lookup(character_id) or character_id)
        for spec in self.host.characters():
            if str(spec.id) == character_id:
                return str(spec.name)
        return character_id

    def _rename_character(self) -> None:
        """「重命名…」：与右键同一个输入框，写别名后立即反馈（下拉文本 + 气泡）。

        写法与「开机自启」「全屏自动隐藏」一致：勾/点即写配置，落盘统一等
        confirm_save()，取消/Esc 由 discard_changes() 回到打开时的快照。
        """
        character_id = self._current_character()
        if not character_id:
            return
        default_name = self._character_default_name(character_id)
        result = prompt_alias(
            self,
            default_name=default_name,
            current=self.config().character_alias(character_id) or default_name,
        )
        if not result.accepted:
            return
        self.config().set_character_alias(character_id, result.name)
        self._fill_character_combo(character_id)
        self._say_alias(result, default_name)
        self.changed.emit()

    def _say_alias(self, result, default_name: str) -> None:
        window = getattr(self.host, "window", None)
        say = getattr(window, "say", None)
        if not callable(say):
            return
        try:
            say(alias_bubble_text(result, default_name))
        except Exception:  # noqa: BLE001 - 气泡坏了不许把设置页弄崩
            pass

    def _on_character_changed(self, _index: int) -> None:
        character = self._current_character()
        if character:
            self.config().set("character", character)
        self.changed.emit()

    def _open_data_dir(self) -> None:
        opener = getattr(self.host, "open_data_dir", None)
        if callable(opener):
            opener()

    def _import_character(self) -> None:
        source = QFileDialog.getExistingDirectory(
            self, "选择角色资源目录", str(getattr(self.host, "root", ""))
        )
        if source:
            self._import_character_source(Path(source))

    def _import_character_zip(self) -> None:
        source, _filter = QFileDialog.getOpenFileName(
            self,
            "选择角色 ZIP",
            str(getattr(self.host, "root", "")),
            "角色包 (*.zip)",
        )
        if source:
            self._import_character_source(Path(source))

    def _import_character_source(self, source: Path) -> None:
        try:
            from ...content.importer import install_character_source

            ok, message, character_id = install_character_source(source, self.host.root)
        except Exception as exc:
            ok, message, character_id = False, f"导入失败：{type(exc).__name__}: {exc}", None
        if not ok or not character_id:
            self.import_status.setText(str(message))
            QMessageBox.warning(self, "导入角色", str(message))
            return
        reloader = getattr(self.host, "reload_mods", None)
        if callable(reloader):
            reloader()
        index = self.character_combo.findData(character_id)
        if index < 0:
            for spec in self.host.characters():
                self.character_combo.addItem(str(spec.name), str(spec.id))
            index = self.character_combo.findData(character_id)
        if index >= 0:
            self.character_combo.setCurrentIndex(index)
        self.import_status.setText(f"已导入：{character_id}")

    def _quit_app(self) -> None:
        answer = QMessageBox.question(
            self,
            "退出桌宠",
            "确定要退出桌宠吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        quitter = getattr(self.host, "quit_app", None)
        if callable(quitter):
            quitter()

    def _current_character(self) -> str | None:
        if self.character_combo.count() == 0:
            return None
        data = self.character_combo.currentData()
        return str(data) if data is not None else None

    def _sync_custom_mirror_state(self) -> None:
        is_custom = self.mirror_combo.currentData() == CUSTOM_MIRROR_POLICY
        self.custom_mirror_edit.setEnabled(is_custom)
        raw = self.custom_mirror_edit.text().strip()
        if is_custom and raw and not normalize_custom_prefix(raw):
            self.custom_mirror_hint.setText(
                "需为合法的 https:// 镜像前缀（不含用户名/密码/查询参数），否则将自动回退官方源。"
            )
            self.custom_mirror_hint.show()
        else:
            self.custom_mirror_hint.setText("")
            self.custom_mirror_hint.hide()

    def _on_mirror_changed(self, _index: int) -> None:
        """下载镜像偏好即时生效（下一次下载用新策略），取消时回滚。"""
        value = normalize_policy(self.mirror_combo.currentData())
        self.config().set("pack_mirror_policy", value)
        self._sync_custom_mirror_state()
        self.changed.emit()

    def _on_custom_mirror_changed(self, text: str) -> None:
        """自定义镜像前缀即时校验并写入配置（不合法写空串，不打断输入）。"""
        self.config().set("pack_mirror_custom_url", normalize_custom_prefix(text))
        self._sync_custom_mirror_state()
        self.changed.emit()

    def _on_auto_hide_changed(self, checked: bool) -> None:
        """勾选即时写配置并作用到宿主（与「直播捕获兼容」同一套实时语义）。"""
        self.config().set("auto_hide_fullscreen", bool(checked))
        self._apply_auto_hide(bool(checked))
        self.changed.emit()

    def _apply_auto_hide(self, enabled: bool) -> None:
        apply = getattr(self.host, "apply_fullscreen_hide", None)
        if not callable(apply):
            return
        try:
            apply(bool(enabled))
        except Exception:  # noqa: BLE001 - 开关坏了不许把设置页弄崩
            pass

    def dirty(self) -> bool:
        if self._current_character() != self._initial_character:
            return True
        if self._aliases() != self._initial_aliases:
            return True
        if normalize_policy(self.mirror_combo.currentData()) != self._initial_mirror:
            return True
        if (
            normalize_custom_prefix(self.custom_mirror_edit.text())
            != self._initial_custom_mirror
        ):
            return True
        if (
            self._fullscreen_hide_supported
            and self.auto_hide_fullscreen_check.isChecked()
            != self._initial_auto_hide_fullscreen
        ):
            return True
        return self._autostart_supported and self.autostart_check.isChecked() != self._autostart_initial

    def draft(self) -> None:
        self._draft_character = self._current_character()
        self._draft_autostart = self.autostart_check.isChecked()

    def confirm_save(self) -> None:
        if self._draft_character is not None:
            self.config().set("character", self._draft_character)
        # 别名已经写进配置（点即生效）；这里只把基线推到落盘值，别让同一个名字
        # 在保存之后还挂着 dirty。
        self._initial_aliases = self._aliases()
        self._initial_mirror = normalize_policy(self.mirror_combo.currentData())
        normalized_custom = normalize_custom_prefix(self.custom_mirror_edit.text())
        self.config().set("pack_mirror_policy", self._initial_mirror)
        self.config().set("pack_mirror_custom_url", normalized_custom)
        self._initial_custom_mirror = normalized_custom
        if self.custom_mirror_edit.text() != normalized_custom:
            self.custom_mirror_edit.blockSignals(True)
            self.custom_mirror_edit.setText(normalized_custom)
            self.custom_mirror_edit.blockSignals(False)
        self._sync_custom_mirror_state()
        if (
            self._fullscreen_hide_supported
            and self.auto_hide_fullscreen_check.isChecked()
            != self._initial_auto_hide_fullscreen
        ):
            self.config().set(
                "auto_hide_fullscreen", self.auto_hide_fullscreen_check.isChecked()
            )
        if not self._autostart_supported or self._draft_autostart == self._autostart_initial:
            return
        try:
            changed = autostart.enable() if self._draft_autostart else autostart.disable()
        except Exception:
            changed = False
        if changed:
            self._autostart_initial = self._draft_autostart
            return
        self.autostart_check.setChecked(self._autostart_initial)
        QMessageBox.warning(self, "开机自动启动", "无法写入开机自启设置，请检查系统权限。")

    def discard_changes(self) -> None:
        # 别名与下拉文本一起回到打开设置时的样子（别名是深拷贝的独立快照）。
        self.config().set("character_aliases", dict(self._initial_aliases))
        self._fill_character_combo(self._initial_character or "")
        self.autostart_check.setChecked(self._autostart_initial)
        self.config().set("pack_mirror_policy", self._initial_mirror)
        self.mirror_combo.blockSignals(True)
        self.mirror_combo.setCurrentIndex(
            max(0, self.mirror_combo.findData(self._initial_mirror))
        )
        self.mirror_combo.blockSignals(False)
        self.config().set("pack_mirror_custom_url", self._initial_custom_mirror)
        self.custom_mirror_edit.blockSignals(True)
        self.custom_mirror_edit.setText(self._initial_custom_mirror)
        self.custom_mirror_edit.blockSignals(False)
        self._sync_custom_mirror_state()
        # 勾选是实时生效的，取消必须把配置与宿主状态一起回滚（同 stream_capture）。
        self.config().set("auto_hide_fullscreen", self._initial_auto_hide_fullscreen)
        self.auto_hide_fullscreen_check.blockSignals(True)
        self.auto_hide_fullscreen_check.setChecked(self._initial_auto_hide_fullscreen)
        self.auto_hide_fullscreen_check.blockSignals(False)
        self._apply_auto_hide(self._initial_auto_hide_fullscreen)

    def keywords(self) -> list[str]:
        return [
            "常规",
            "角色",
            "重命名",
            "改名",
            "别名",
            "开机",
            "启动",
            "自启",
            "全屏",
            "自动隐藏",
            "游戏",
            "视频",
            "数据目录",
            "数据位置",
            "缓存目录",
            "缓存位置",
            "清空缓存",
            "搬迁",
            "移动位置",
            "角色资源包",
            "素材包",
            "下载",
            "下载进度",
            "下载镜像",
            "镜像",
            "mirror",
            "jsdelivr",
            "gh-proxy",
            "ghfast",
            "ghproxy",
            "公益镜像",
            "自定义镜像",
            "镜像前缀",
            "网速",
            "高清",
            "网盘",
            "github",
            "Watt Toolkit",
            "Steam++",
            "GitHub 加速",
            "下载加速",
            "ZIP",
            "DSH",
            "dsh",
            "通道",
            "bridge",
            "pet-channel",
            "退出",
            "general",
            "character",
            "autostart",
            "startup",
            "fullscreen",
            "quit",
        ]


class AppearancePage(SettingsPage):
    title = "外观与交互"

    def __init__(self, host, parent=None):
        super().__init__(host, parent)
        self._window = getattr(host, "window", None)
        self._initial_scale = _percent(float(self.config().get("scale") or DEFAULT_SCALE))
        self._initial_always_on_top = bool(self.config().get("always_on_top"))
        self._initial_click_through = bool(self.config().get("click_through"))
        self._initial_multi_screen = bool(self.config().get("multi_screen"))
        self._initial_edge_probe = bool(self.config().get("edge_probe_enabled"))
        self._initial_hotkey = str(self.config().get("hotkey_toggle_pet") or "")
        self._last_hotkey = self._initial_hotkey
        self._initial_keyboard_hotkey = str(
            self.config().get("hotkey_keyboard_move") or ""
        )
        self._last_keyboard_hotkey = self._initial_keyboard_hotkey
        self._initial_ui_font_size = int(self.config().get("ui_font_size") or 13)
        self._initial_bubble_text_scale = int(self.config().get("bubble_text_scale") or 100)
        self._initial_stream_capture = bool(self.config().get("stream_capture_mode"))
        self._initial_stream_keycolor = bool(
            self.config().get("stream_capture_keycolor")
        )
        self._initial_stream_key_color = str(
            self.config().get("stream_key_color") or "#00FF00"
        )
        self._initial_visible = self._window_visible()

        # 这一页的内容已经长到四屏：按主分支的设置页内分页切成四块。
        # 用 ExitStack 而不是缩进整个构造体——分页边界一眼可见，也不用重排
        # 200 行控件代码。搜索跨分页仍可命中（`base.reveal_text` 会自动切页）。
        tabs = ExitStack()
        tabs.enter_context(self.tab("size", "大小与外观"))
        scale_card = self.section("大小")
        scale_row = QWidget(self)
        scale_layout = QHBoxLayout(scale_row)
        scale_layout.setContentsMargins(0, 0, 0, 0)
        scale_layout.setSpacing(12)
        self.scale_slider = make_slider(scale_row)
        self.scale_slider.setRange(_percent(SCALE_MIN), _percent(SCALE_MAX))
        self.scale_spin = make_spin(scale_row)
        self.scale_spin.setRange(_percent(SCALE_MIN), _percent(SCALE_MAX))
        self.scale_spin.setSuffix(" %")
        self.scale_slider.setValue(self._initial_scale)
        self.scale_spin.setValue(self._initial_scale)
        self.scale_slider.valueChanged.connect(self._on_scale_percent)
        self.scale_spin.valueChanged.connect(self._on_scale_percent)
        scale_layout.addWidget(self.scale_slider, 1)
        scale_layout.addWidget(self.scale_spin)
        scale_card.add_row(
            "缩放",
            scale_row,
            f"拖动滑条或直接输入百分比，范围 {_percent(SCALE_MIN)}%–{_percent(SCALE_MAX)}%，实时生效。",
            expand=True,
        )
        preset_buttons = []
        for step in SCALE_STEPS:
            button = make_button(f"{_percent(step)}%", self)
            button.clicked.connect(lambda _checked=False, value=step: self._apply_scale(value))
            preset_buttons.append(button)
        reset_scale = make_button("恢复默认", self)
        reset_scale.clicked.connect(lambda: self._apply_scale(DEFAULT_SCALE))
        preset_buttons.append(reset_scale)
        scale_card.add_buttons(preset_buttons)

        card = self.section("外观")
        self.always_on_top_check = make_checkbox(self)
        self.always_on_top_check.setChecked(self._initial_always_on_top)
        self.always_on_top_check.toggled.connect(self._on_flags_changed)
        card.add_row("窗口置顶", self.always_on_top_check, "让桌宠始终显示在其他窗口之上。")

        self.click_through_check = make_checkbox(self)
        self.click_through_check.setChecked(self._initial_click_through)
        self.click_through_check.toggled.connect(self._on_flags_changed)
        card.add_row(
            "点击穿透",
            self.click_through_check,
            ("仅左键穿透：左键单击点下层，左键长按拖动；右键单击互动、右键长按菜单。"
             if desktop_capabilities()["global_hotkeys"].supported
             else "整窗穿透：鼠标交给下层应用；请通过托盘或恢复窗口关闭穿透。")
            + "关闭后恢复鼠标交互。影响所有桌宠，可从托盘菜单关闭。",
        )

        self.stream_mode = QComboBox(self)
        self.stream_mode.addItem("关闭", "off")
        self.stream_mode.addItem("透明顶层窗口", "window")
        self.stream_mode.addItem("色键窗口（推荐 OBS / 直播姬）", "keycolor")
        mode = (
            "keycolor"
            if self._initial_stream_keycolor
            else ("window" if self._initial_stream_capture else "off")
        )
        self.stream_mode.setCurrentIndex(self.stream_mode.findData(mode))
        self.stream_mode.currentIndexChanged.connect(self._on_stream_mode_changed)
        card.add_row(
            "直播捕获兼容",
            self.stream_mode,
            "影响所有桌宠。透明窗口请选「Windows 10 (1903 及以上)」；"
            "BitBlt 会黑屏时改用色键窗口，在 OBS 加色度键滤镜抠掉底色。",
        )

        stream_color_row = QWidget(self)
        stream_color_layout = QHBoxLayout(stream_color_row)
        stream_color_layout.setContentsMargins(0, 0, 0, 0)
        stream_color_layout.setSpacing(8)
        self.stream_key_color = QLineEdit(
            str(self.config().get("stream_key_color") or "#00FF00"), stream_color_row
        )
        self.stream_key_color.setMaxLength(7)
        self.stream_key_color.setMaximumWidth(110)
        self.stream_key_color.editingFinished.connect(self._on_stream_key_color)
        self.stream_color_button = make_button("选择颜色…", stream_color_row)
        self.stream_color_button.clicked.connect(self._pick_stream_color)
        self.stream_probe_button = make_button("捕获自检", stream_color_row)
        self.stream_probe_button.clicked.connect(self._probe_stream_capture)
        stream_color_layout.addWidget(self.stream_key_color)
        stream_color_layout.addWidget(self.stream_color_button)
        stream_color_layout.addWidget(self.stream_probe_button)
        stream_color_layout.addStretch(1)
        card.add_row(
            "色键颜色 / 自检",
            stream_color_row,
            "色键窗口会用这个颜色铺满窗口底色；OBS 色度键选同一颜色。"
            "「捕获自检」只读当前窗口，报告样式与 PrintWindow/BitBlt 读回占比。",
            expand=True,
        )
        self.stream_status = QLabel("", self)
        self.stream_status.setObjectName("settingHint")
        self.stream_status.setWordWrap(True)
        card.add_row("捕获自检结果", self.stream_status, "", expand=True)

        self.visible_check = make_checkbox(self)
        self.visible_check.setChecked(self._initial_visible)
        self.visible_check.setEnabled(self._window is not None)
        self.visible_check.toggled.connect(self._on_visibility_changed)
        card.add_row("显示桌宠", self.visible_check, "取消勾选后桌宠隐藏；可从托盘或本设置重新显示。")

        self.edge_probe_check = make_checkbox(self)
        self.edge_probe_check.setChecked(self._initial_edge_probe)
        self.edge_probe_check.setEnabled(self._window is not None)
        self.edge_probe_check.toggled.connect(self._on_edge_probe_changed)
        card.add_row(
            "边缘探头",
            self.edge_probe_check,
            "贴到屏幕左/右缘后自动 45° 探头；点击拉直，5 秒后回到探头。",
        )

        self.hotkey_edit = QLineEdit(self)
        self.hotkey_edit.setPlaceholderText("例如 Ctrl+Alt+P（留空 = 不绑定）")
        self.hotkey_edit.setText(self._initial_hotkey)
        self.hotkey_edit.setEnabled(desktop_capabilities()["global_hotkeys"].supported)
        self.hotkey_edit.setToolTip(desktop_capabilities()["global_hotkeys"].reason)
        self.hotkey_edit.setMinimumWidth(220)
        self.hotkey_edit.editingFinished.connect(self._on_hotkey_finished)
        card.add_row(
            "显示/隐藏快捷键",
            self.hotkey_edit,
            desktop_capabilities()["global_hotkeys"].reason or "全局快捷键，至少包含一个修饰键；留空表示不绑定。",
        )

        self.keyboard_hotkey_edit = QLineEdit(self)
        self.keyboard_hotkey_edit.setPlaceholderText("例如 Ctrl+Alt+M（留空 = 不绑定）")
        self.keyboard_hotkey_edit.setText(self._initial_keyboard_hotkey)
        self.keyboard_hotkey_edit.setEnabled(
            desktop_capabilities()["global_hotkeys"].supported
        )
        self.keyboard_hotkey_edit.setToolTip(
            desktop_capabilities()["global_hotkeys"].reason
        )
        self.keyboard_hotkey_edit.setMinimumWidth(220)
        self.keyboard_hotkey_edit.editingFinished.connect(
            self._on_keyboard_hotkey_finished
        )
        card.add_row(
            "键盘控制快捷键",
            self.keyboard_hotkey_edit,
            "开启后 W/A/S/D 或方向键移动桌宠，松手播放收尾；"
            "右键「桌宠控制 → 移动与位置 → 控制移动」也可切换。",
        )

        facing_card = self.section("动画朝向")
        self._initial_facing_default = str(
            self.config().get("anim_facing_default") or "left"
        )
        initial_groups = self.config().get("anim_facing_groups") or {}
        self._initial_facing_groups = dict(initial_groups) if isinstance(initial_groups, dict) else {}
        self.facing_default_combo = QComboBox(self)
        self.facing_default_combo.addItem("朝左（默认）", "left")
        self.facing_default_combo.addItem("朝右", "right")
        default_index = self.facing_default_combo.findData(self._initial_facing_default)
        self.facing_default_combo.setCurrentIndex(max(0, default_index))
        facing_card.add_row(
            "素材默认朝向",
            self.facing_default_combo,
            "角色素材本身朝哪边。自定义角色如果走路方向和朝向相反（左右反了），"
            "把它改成「朝右」即可；只影响镜像，不影响移动方向。",
        )
        group_grid = QWidget(self)
        grid = QGridLayout(group_grid)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        self.facing_group_combos: dict[str, QComboBox] = {}
        for index, (group, label) in enumerate(
            (
                ("idle", "待机"),
                ("move", "移动"),
                ("turn", "转向"),
                ("click", "点击"),
                ("drag", "拖拽"),
                ("act", "其他动作"),
            )
        ):
            if group not in ANIM_FACING_GROUPS:
                continue
            cell = QWidget(group_grid)
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setSpacing(6)
            cell_label = QLabel(label, cell)
            cell_label.setMinimumWidth(56)
            combo = QComboBox(cell)
            combo.addItem("跟随默认", "")
            combo.addItem("朝左", "left")
            combo.addItem("朝右", "right")
            combo.setCurrentIndex(
                max(0, combo.findData(str(self._initial_facing_groups.get(group) or "")))
            )
            cell_layout.addWidget(cell_label)
            cell_layout.addWidget(combo, 1)
            grid.addWidget(cell, index // 2, index % 2)
            self.facing_group_combos[group] = combo
        facing_card.add_row(
            "分组朝向",
            group_grid,
            "只有某一组素材方向和默认不同时才需要改；选「跟随默认」不写配置。",
            expand=True,
        )
        self.facing_default_combo.currentIndexChanged.connect(
            self._on_anim_facing_changed
        )
        for combo in self.facing_group_combos.values():
            combo.currentIndexChanged.connect(self._on_anim_facing_changed)

        tabs.close()
        tabs.enter_context(self.tab("island", "灵动岛"))
        island_card = self.section("灵动岛")
        self.island_enabled_check = make_checkbox(self)
        self.island_enabled_check.setChecked(bool(self.config().get("island_enabled")))
        self.island_enabled_check.toggled.connect(self._on_island_changed)
        island_card.add_row(
            "启用灵动岛",
            self.island_enabled_check,
            "顶部一枚胶囊，显示时间与 CPU / 内存 / 网络读数；点开有详细卡片。默认关闭。",
        )

        self.island_edge_dock_check = make_checkbox(self)
        self.island_edge_dock_check.setChecked(
            bool(self.config().get("island_edge_dock", True))
        )
        self.island_edge_dock_check.toggled.connect(self._on_island_changed)
        island_card.add_row(
            "贴边停靠",
            self.island_edge_dock_check,
            "拖到屏幕边缘约 40px 内松手会收成细条，悬停滑出预览；关闭后按拖动位置停留。",
        )

        self.island_collision_check = make_checkbox(self)
        self.island_collision_check.setChecked(
            bool(self.config().get("island_collision", True))
        )
        self.island_collision_check.toggled.connect(self._on_island_changed)
        island_card.add_row(
            "与桌宠碰撞",
            self.island_collision_check,
            "桌宠撞到胶囊会被弹开，拖着胶囊扫过桌宠会把它顶飞；关闭后胶囊不再阻挡桌宠"
            "（岛也不再自动让位）。默认开启，改完立即生效。",
        )

        toggle_row = QWidget(self)
        toggle_layout = QHBoxLayout(toggle_row)
        toggle_layout.setContentsMargins(0, 0, 0, 0)
        toggle_layout.setSpacing(14)
        self.island_name_check = make_checkbox(toggle_row)
        self.island_name_check.setChecked(bool(self.config().get("island_show_name")))
        self.island_name_check.toggled.connect(self._on_island_changed)
        self.island_status_check = make_checkbox(toggle_row)
        self.island_status_check.setChecked(bool(self.config().get("island_show_status")))
        self.island_status_check.toggled.connect(self._on_island_changed)
        for label, box in (
            ("显示角色名", self.island_name_check),
            ("状态点", self.island_status_check),
        ):
            holder = QWidget(toggle_row)
            holder_layout = QHBoxLayout(holder)
            holder_layout.setContentsMargins(0, 0, 0, 0)
            holder_layout.setSpacing(6)
            holder_layout.addWidget(box)
            holder_layout.addWidget(QLabel(label, holder))
            toggle_layout.addWidget(holder)
        toggle_layout.addStretch(1)
        island_card.add_row(
            "显示元素",
            toggle_row,
            "状态点按最高告警级变色（正常时用强调色）；角色名过长时右省略。",
            expand=True,
        )

        self.island_messages_check = make_checkbox(self)
        self.island_messages_check.setChecked(
            bool(self.config().get("island_show_messages", False))
        )
        self.island_messages_check.toggled.connect(self._on_island_changed)
        island_card.add_row(
            "消息显示",
            self.island_messages_check,
            "开启后展开卡片列出最近 8 条气泡消息，并可一键清除；"
            "关闭时不记录也不显示历史，消息引发的胶囊果冻也一并停掉；读数不受影响。默认关闭。",
        )

        self.island_toggle_button_check = make_checkbox(self)
        self.island_toggle_button_check.setChecked(
            bool(self.config().get("island_show_toggle_button", True))
        )
        self.island_toggle_button_check.toggled.connect(self._on_island_changed)
        island_card.add_row(
            "显隐桌宠按钮",
            self.island_toggle_button_check,
            "展开卡片里加一个「隐藏桌宠 / 显示桌宠」按钮。默认开启；"
            "关掉后只保留刷新余额、设置与清除消息。",
        )

        self.island_fullscreen_check = make_checkbox(self)
        self.island_fullscreen_check.setChecked(
            bool(self.config().get("island_hide_fullscreen", False))
        )
        if not desktop_capabilities()["fullscreen_detection"].supported:
            self.island_fullscreen_check.setEnabled(False)
            self.island_fullscreen_check.setToolTip("当前系统没有可用的全屏检测后端。")
        self.island_fullscreen_check.toggled.connect(self._on_island_changed)
        island_card.add_row(
            "全屏时隐藏",
            self.island_fullscreen_check,
            "全屏游戏或视频期间把灵动岛一起收起来（与桌宠共用同一个探测器）。"
            "默认关闭；关闭时岛照常浮在全屏画面上。" + _fullscreen_hint(),
        )

        info_row = QWidget(self)
        info_layout = QHBoxLayout(info_row)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(10)
        self.island_info_combo = QComboBox(info_row)
        self.island_info_combo.addItem("时间", "time")
        self.island_info_combo.addItem("自定义文字", "custom")
        mode = str(self.config().get("island_info_mode") or "time")
        self.island_info_combo.setCurrentIndex(1 if mode == "custom" else 0)
        self.island_info_combo.currentIndexChanged.connect(self._on_island_changed)
        self.island_info_text = QLineEdit(info_row)
        self.island_info_text.setPlaceholderText("显示在胶囊左侧的文字（≤80 字）")
        self.island_info_text.setText(str(self.config().get("island_custom_text") or ""))
        self.island_info_text.setMinimumWidth(200)
        self.island_info_text.editingFinished.connect(self._on_island_changed)
        info_layout.addWidget(self.island_info_combo)
        info_layout.addWidget(self.island_info_text, 1)
        island_card.add_row(
            "信息位",
            info_row,
            "时间档是 HH:mm 定宽形态（读数不改宽度）；自定义档超出时右省略。",
            expand=True,
        )

        metrics_row = QWidget(self)
        metrics_layout = QHBoxLayout(metrics_row)
        metrics_layout.setContentsMargins(0, 0, 0, 0)
        metrics_layout.setSpacing(14)
        current_metrics = list(self.config().get("island_metrics") or [])
        self.island_metric_boxes = {}
        for metric_id, label in (
            ("network", "网络速率"),
            ("cpu", "CPU"),
            ("mem", "内存"),
            ("disk", "C 盘剩余"),
            ("gpu", "GPU"),
            ("fps", "帧率"),
        ):
            box = make_checkbox(metrics_row)
            box.setChecked(metric_id in current_metrics)
            capability_name = {"gpu": "gpu", "fps": "game_fps"}.get(metric_id)
            if capability_name:
                capability = desktop_capabilities()[capability_name]
                box.setEnabled(capability.supported)
                box.setToolTip(capability.reason)
            box.toggled.connect(self._on_island_changed)
            holder = QWidget(metrics_row)
            holder_layout = QHBoxLayout(holder)
            holder_layout.setContentsMargins(0, 0, 0, 0)
            holder_layout.setSpacing(6)
            holder_layout.addWidget(box)
            holder_layout.addWidget(QLabel(label, holder))
            metrics_layout.addWidget(holder)
            self.island_metric_boxes[metric_id] = box
        metrics_layout.addStretch(1)
        island_card.add_row(
            "指标段",
            metrics_row,
            "勾选项按此顺序排在信息位之后；屏幕放不下时先折进「+N」，折叠即停采样。"
            "C 盘剩余 5 秒采一次（只读容量，不扫盘）；GPU 走 PDH（无需权限）；"
            "帧率要读 ETW，需要一次授权。",
            expand=True,
        )

        fps_perm_row = QWidget(self)
        fps_perm_layout = QHBoxLayout(fps_perm_row)
        fps_perm_layout.setContentsMargins(0, 0, 0, 0)
        fps_perm_layout.setSpacing(10)
        self.fps_permission_label = QLabel("", fps_perm_row)
        self.fps_permission_label.setObjectName("settingHint")
        self.fps_permission_label.setWordWrap(True)
        self.fps_permission_button = make_button("授予帧率权限", fps_perm_row)
        self.fps_permission_button.clicked.connect(self._request_fps_permission)
        fps_perm_layout.addWidget(self.fps_permission_label, 1)
        fps_perm_layout.addWidget(self.fps_permission_button)
        island_card.add_row(
            "游戏帧率权限",
            fps_perm_row,
            "把当前账户加入「Performance Log Users」只在本机生效，需要重新登录后才读数；"
            "没授权时帧率段显示原因、不显示 0。",
            expand=True,
        )
        self._refresh_fps_permission()

        style_row = QWidget(self)
        style_layout = QHBoxLayout(style_row)
        style_layout.setContentsMargins(0, 0, 0, 0)
        style_layout.setSpacing(10)
        self.island_style_combo = QComboBox(style_row)
        for label, value in (("深色", "dark"), ("浅色", "light"), ("玻璃", "glass")):
            self.island_style_combo.addItem(label, value)
        styles = ["dark", "light", "glass"]
        current_style = str(self.config().get("island_style") or "dark")
        self.island_style_combo.setCurrentIndex(
            styles.index(current_style) if current_style in styles else 0
        )
        self.island_style_combo.currentIndexChanged.connect(self._on_island_changed)
        self.island_accent_combo = QComboBox(style_row)
        for label, value in (
            ("蓝", "blue"),
            ("绿", "green"),
            ("紫", "purple"),
            ("粉", "pink"),
            ("橙", "orange"),
        ):
            self.island_accent_combo.addItem(label, value)
        accents = ["blue", "green", "purple", "pink", "orange"]
        current_accent = str(self.config().get("island_accent") or "blue")
        self.island_accent_combo.setCurrentIndex(
            accents.index(current_accent) if current_accent in accents else 0
        )
        self.island_accent_combo.currentIndexChanged.connect(self._on_island_changed)
        style_layout.addWidget(self.island_style_combo)
        style_layout.addWidget(self.island_accent_combo)
        style_layout.addStretch(1)
        island_card.add_row(
            "配色与强调色",
            style_row,
            "胶囊自己决定深浅色，不跟随系统主题；强调色用于状态点与卡片强调。",
            expand=True,
        )

        self.island_opacity_slider = make_slider(self)
        self.island_opacity_slider.setRange(40, 100)
        try:
            opacity = int(round(float(self.config().get("island_opacity") or 1.0) * 100))
        except (TypeError, ValueError):
            opacity = 100
        self.island_opacity_slider.setValue(max(40, min(100, opacity)))
        self.island_opacity_slider.valueChanged.connect(self._on_island_changed)
        island_card.add_row(
            "不透明度",
            self.island_opacity_slider,
            "40%–100%；只影响胶囊底板，文字始终不透明。",
            expand=True,
        )

        self.island_click_combo = QComboBox(self)
        self.island_click_combo.addItem("展开卡片", "expand")
        self.island_click_combo.addItem("显示/隐藏桌宠", "toggle_pet")
        actions = ["expand", "toggle_pet"]
        current_action = str(self.config().get("island_click_action") or "expand")
        self.island_click_combo.setCurrentIndex(
            actions.index(current_action) if current_action in actions else 0
        )
        self.island_click_combo.currentIndexChanged.connect(self._on_island_changed)
        island_card.add_row(
            "单击胶囊",
            self.island_click_combo,
            "默认展开详细卡片；选「显示/隐藏桌宠」时点胶囊等同于切换桌宠可见。",
        )

        tabs.close()
        tabs.enter_context(self.tab("text", "文字与快捷键"))
        ai_card = self.section("AI 快捷键")
        self.hotkey_open_chat = self._ai_hotkey_row(
            ai_card, "AI 对话快捷键", "hotkey_open_chat", "open_chat"
        )
        self.hotkey_look_screen = self._ai_hotkey_row(
            ai_card, "看看屏幕快捷键", "hotkey_look_screen", "look_screen"
        )
        self.hotkey_screen_capture = self._ai_hotkey_row(
            ai_card, "截图提问快捷键", "hotkey_screen_capture", "screen_capture"
        )
        privacy = QLabel("截图只读取当前屏幕并直接发给模型，不写入磁盘。", ai_card)
        privacy.setWordWrap(True)
        privacy.setStyleSheet("color:#8b93a1;")
        ai_card.add_row("截图隐私", privacy, "需要 AI 扩展声明截屏能力，未安装时快捷键会明确提示。")

        text_card = self.section("文字")
        self.ui_font_size_spin = make_spin(self)
        self.ui_font_size_spin.setAccessibleName("界面字号")
        self.ui_font_size_spin.setRange(10, 18)
        self.ui_font_size_spin.setValue(self._initial_ui_font_size)
        self.ui_font_size_spin.valueChanged.connect(self._on_text_sizes_changed)
        text_card.add_row(
            "界面字号",
            self.ui_font_size_spin,
            "全局设置：同步调整设置页与所有桌宠的右键菜单字号。",
        )

        self.bubble_text_scale_spin = make_spin(self)
        self.bubble_text_scale_spin.setAccessibleName("对话气泡字号")
        self.bubble_text_scale_spin.setRange(50, 300)
        self.bubble_text_scale_spin.setSuffix(" %")
        self.bubble_text_scale_spin.setValue(self._initial_bubble_text_scale)
        self.bubble_text_scale_spin.valueChanged.connect(self._on_text_sizes_changed)
        text_card.add_row(
            "对话气泡字号",
            self.bubble_text_scale_spin,
            "气泡与文字一起等比放大。",
        )

        tabs.close()
        tabs.enter_context(self.tab("screen", "屏幕与位置"))
        screen_card = self.section("屏幕与位置")
        self.multi_screen_check = make_checkbox(self)
        self.multi_screen_check.setChecked(self._initial_multi_screen)
        self.multi_screen_check.toggled.connect(self._on_flags_changed)
        screen_card.add_row("允许跨屏", self.multi_screen_check, "允许把桌宠拖到其他显示器；关闭时限制在当前屏幕。")
        self.screen_label = QLabel(self._screen_text(), self)
        self.screen_label.setObjectName("screenInfo")
        self.screen_label.setWordWrap(True)
        screen_card.add_widget(self.screen_label)

        recover = make_button("桌宠复位", self, primary=True)
        callback = getattr(host, "recenter_primary", None)
        recover.setEnabled(callable(callback))
        if callable(callback):
            recover.clicked.connect(callback)
        screen_card.add_row(
            "找回主桌宠", recover, "立即显示主桌宠并移到主屏幕正中央。其他桌宠保持原位。",
            search_keys=("桌宠复位", "主屏居中", "找回桌宠", "屏幕中央"),
        )

        primary_button = make_button("重置到主屏", self)
        register_search_terms(primary_button, "移到主屏")
        primary_button.clicked.connect(self._move_to_primary)
        corner_button = make_button("回到右下角", self)
        corner_button.clicked.connect(self._return_corner)
        reset_button = make_button("重置位置", self)
        reset_button.clicked.connect(self._reset_position)
        screen_card.add_buttons([primary_button, corner_button, reset_button])
        tabs.close()

    def config(self):
        return self.host.config

    def _window_visible(self) -> bool:
        window = self._window
        checker = getattr(window, "isVisible", None)
        return bool(checker()) if callable(checker) else True

    def _sync_scale_widgets(self, percent: int) -> None:
        if self.scale_slider.value() != percent:
            self.scale_slider.blockSignals(True)
            self.scale_slider.setValue(percent)
            self.scale_slider.blockSignals(False)
        if self.scale_spin.value() != percent:
            self.scale_spin.blockSignals(True)
            self.scale_spin.setValue(percent)
            self.scale_spin.blockSignals(False)

    def _apply_scale(self, scale: float) -> None:
        percent = _percent(scale)
        self._sync_scale_widgets(percent)
        self.config().set("scale", percent / 100.0)
        self.changed.emit()

    def _on_scale_percent(self, percent: int) -> None:
        self._apply_scale(percent / 100.0)

    def _refresh_fps_permission(self) -> None:
        label = getattr(self, "fps_permission_label", None)
        button = getattr(self, "fps_permission_button", None)
        if label is None or button is None:
            return
        capability = desktop_capabilities()["game_fps"]
        if not capability.supported:
            label.setText(capability.reason)
            button.setEnabled(False)
            return
        from ...platform import fps_permission

        try:
            state = fps_permission.check()
        except Exception:  # noqa: BLE001 - 探测失败按「不支持」呈现
            state = "unsupported"
        labels = {
            "active": "已授权：帧率读数可用。",
            "pending_relogon": "已加入「Performance Log Users」，重新登录后生效。",
            "missing": "尚未授权：帧率段只会显示原因。",
            "unsupported": "当前平台不支持帧率采集。",
        }
        label.setText(labels.get(str(state), str(state)))
        button.setEnabled(str(state) not in ("active", "pending_relogon", "unsupported"))

    def _request_fps_permission(self) -> None:
        """一次性 UAC 授权（后台线程等，不能让 UAC 阻塞设置窗）。"""
        from ...platform import fps_permission

        label = self.fps_permission_label
        button = self.fps_permission_button
        button.setEnabled(False)
        label.setText("已弹出系统授权窗口，请在 UAC 里确认；确认后需要重新登录才生效。")
        outcomes = {
            "ok": "已加入「Performance Log Users」，重新登录后帧率可用。",
            "cancelled": "已取消授权。",
            "unsupported": "当前平台不支持帧率采集。",
            "unknown": "等待授权超时，请稍后重新查看状态。",
        }

        def worker() -> None:
            try:
                result = fps_permission.request_access()
                text = outcomes.get(str(getattr(result, "outcome", "")), "") or str(
                    getattr(result, "detail", "") or "授权结果未知"
                )
            except Exception:  # noqa: BLE001 - UAC 拉不起来必须可见但不崩设置
                text = "授权失败：请手动把当前账户加入「Performance Log Users」。"

            def apply() -> None:
                label.setText(text)
                self._refresh_fps_permission()
                if label.text().startswith(("已加入", "已授权")):
                    label.setText(text)

            scheduler = getattr(self.host, "scheduler", None)
            if scheduler is not None:
                scheduler.call_later(0, apply)
            else:
                apply()

        threading.Thread(target=worker, name="petcore-fps-grant", daemon=True).start()

    def _island_metrics(self) -> list[str]:
        order = ["network", "cpu", "mem", "disk", "gpu", "fps"]
        return [
            metric_id
            for metric_id in order
            if metric_id in self.island_metric_boxes
            and self.island_metric_boxes[metric_id].isChecked()
        ]

    def _on_island_changed(self, _value=None) -> None:
        config = self.config()
        config.set("island_enabled", self.island_enabled_check.isChecked())
        config.set("island_show_name", self.island_name_check.isChecked())
        config.set("island_show_status", self.island_status_check.isChecked())
        config.set("island_show_messages", self.island_messages_check.isChecked())
        config.set(
            "island_show_toggle_button",
            self.island_toggle_button_check.isChecked(),
        )
        config.set(
            "island_hide_fullscreen",
            self.island_fullscreen_check.isChecked(),
        )
        applier = getattr(self.host, "apply_fullscreen_hide", None)
        if callable(applier):
            try:
                applier()
            except Exception:  # noqa: BLE001 - 探测器坏了不许把设置页弄崩
                pass
        config.set("island_info_mode", self.island_info_combo.currentData() or "time")
        config.set("island_custom_text", self.island_info_text.text().strip())
        config.set("island_metrics", self._island_metrics())
        config.set("island_edge_dock", self.island_edge_dock_check.isChecked())
        config.set("island_collision", self.island_collision_check.isChecked())
        config.set("island_style", self.island_style_combo.currentData() or "dark")
        config.set("island_accent", self.island_accent_combo.currentData() or "blue")
        config.set("island_opacity", round(self.island_opacity_slider.value() / 100.0, 2))
        config.set(
            "island_click_action", self.island_click_combo.currentData() or "expand"
        )
        self.changed.emit()

    def _on_flags_changed(self, _checked: bool = False) -> None:
        config = self.config()
        config.set("always_on_top", self.always_on_top_check.isChecked())
        config.set("click_through", self.click_through_check.isChecked())
        config.set("multi_screen", self.multi_screen_check.isChecked())
        self.changed.emit()

    def _on_visibility_changed(self, visible: bool) -> None:
        window = self._window
        if window is None:
            return
        setter = getattr(window, "set_visible", None)
        if callable(setter):
            setter(bool(visible))
            return
        if bool(window.isVisible()) != bool(visible):
            window.toggle_hidden()

    def _on_edge_probe_changed(self, enabled: bool) -> None:
        window = self._window
        self.config().set("edge_probe_enabled", bool(enabled))
        if window is not None:
            setter = getattr(window, "set_edge_probe_enabled", None)
            if callable(setter):
                setter(bool(enabled), persist=False)
        self.changed.emit()

    def _facing_groups_value(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for group, combo in self.facing_group_combos.items():
            side = str(combo.currentData() or "")
            if side in ("left", "right"):
                result[group] = side
        return result

    def _on_anim_facing_changed(self, _index: int = 0) -> None:
        """朝向写完即时生效：宠物每帧读配置，不需要额外的 apply 通道。"""
        config = self.config()
        config.set(
            "anim_facing_default",
            str(self.facing_default_combo.currentData() or "left"),
        )
        config.set("anim_facing_groups", self._facing_groups_value())
        self.changed.emit()

    def _stream_mode_value(self) -> str:
        return str(self.stream_mode.currentData() or "off")

    def _on_stream_mode_changed(self, _index: int) -> None:
        mode = str(self.stream_mode.currentData() or "off")
        stream = mode in {"window", "keycolor"}
        keycolor = mode == "keycolor"
        # 先关 keycolor，再关 stream：normalize 会在 keycolor=true 时强制
        # stream=true，反序写会把「关闭」翻回去。
        self.config().set("stream_capture_keycolor", keycolor)
        self.config().set("stream_capture_mode", stream)
        self._apply_stream_capture(stream, keycolor)
        self.changed.emit()

    def _on_stream_key_color(self) -> None:
        value = str(self.stream_key_color.text() or "").strip()
        color = QColor(value)
        if not color.isValid():
            color = QColor("#00FF00")
            self.stream_key_color.setText(color.name().upper())
        value = color.name().upper()
        self.config().set("stream_key_color", value)
        self._apply_stream_key_color(value)
        self.changed.emit()

    def _pick_stream_color(self) -> None:
        color = QColorDialog.getColor(
            QColor(self.stream_key_color.text() or "#00FF00"), self
        )
        if color.isValid():
            self.stream_key_color.setText(color.name().upper())
            self._on_stream_key_color()

    def _apply_stream_capture(self, stream: bool, keycolor: bool) -> None:
        pets = getattr(self.host, "pets", None)
        windows = pets.each() if pets is not None else [self._window]
        for window in windows:
            if window is None:
                continue
            setter = getattr(window, "set_stream_capture_mode", None)
            if callable(setter):
                setter(bool(stream), keycolor=bool(keycolor), persist=False)

    def _apply_stream_key_color(self, value: str) -> None:
        pets = getattr(self.host, "pets", None)
        windows = pets.each() if pets is not None else [self._window]
        for window in windows:
            if window is None:
                continue
            setter = getattr(window, "set_stream_key_color", None)
            if callable(setter):
                setter(str(value), persist=False)

    def _probe_stream_capture(self) -> None:
        window = self._window
        if window is None:
            self.stream_status.setText("当前没有可探测的桌宠窗口。")
            return
        try:
            hwnd = int(window.winId())
        except Exception as exc:  # noqa: BLE001 - 自检失败要说原因
            self.stream_status.setText(f"自检失败：{type(exc).__name__}")
            return
        self.stream_probe_button.setEnabled(False)
        self.stream_status.setText("正在读取窗口样式与画面…")
        signals = _CaptureProbeSignals(self)
        self._probe_signals = signals
        signals.finished.connect(self._on_stream_probe_done)
        QThreadPool.globalInstance().start(_CaptureProbeWorker(hwnd, signals))

    def _on_stream_probe_done(self, report) -> None:
        self.stream_probe_button.setEnabled(True)
        if not isinstance(report, dict) or not report.get("supported"):
            reason = ""
            if isinstance(report, dict):
                reason = str(report.get("reason") or "")
            self.stream_status.setText(f"本平台不支持窗口读回自检（{reason or 'unknown'}）。")
            return
        self.stream_status.setText(
            f"可见={report['visible']} · TOOLWINDOW={report['toolwindow']} · "
            f"NOACTIVATE={report['noactivate']} · LAYERED={report['layered']} · "
            f"PrintWindow 非黑={report['printwindow']:.1%} · "
            f"BitBlt 非黑={report['bitblt']:.1%}\n建议：{report['suggested_method']}"
        )

    def _ai_hotkey_row(self, card, label: str, key: str, kind: str):
        edit = QLineEdit(self)
        edit.setPlaceholderText("例如 Ctrl+Alt+K（留空 = 不绑定）")
        edit.setText(str(self.config().get(key) or ""))
        edit.setEnabled(desktop_capabilities()["global_hotkeys"].supported)
        edit.setToolTip(desktop_capabilities()["global_hotkeys"].reason)
        edit.setMinimumWidth(220)
        edit.editingFinished.connect(
            lambda e=edit, k=key, n=kind: self._on_ai_hotkey_finished(e, k, n)
        )
        card.add_row(
            label,
            edit,
            desktop_capabilities()["global_hotkeys"].reason or "全局快捷键，至少包含一个修饰键；留空表示不绑定。",
        )
        return edit

    def _on_ai_hotkey_finished(self, edit: QLineEdit, key: str, kind: str) -> None:
        raw = edit.text().strip()
        normalized = hotkey_spec.normalize(raw)
        if raw and not normalized:
            edit.setText(str(self.config().get(key) or ""))
            QMessageBox.warning(
                self,
                "快捷键",
                "无法识别这个组合键；请使用类似 Ctrl+Alt+K 的写法，至少包含一个修饰键。",
            )
            return
        edit.setText(normalized)
        self.config().set(key, normalized)
        applier = getattr(self.host, "set_hotkey", None)
        if callable(applier):
            try:
                applier(normalized, kind=kind)
            except TypeError:
                pass
        self.changed.emit()

    def _on_hotkey_finished(self) -> None:
        raw = self.hotkey_edit.text().strip()
        normalized = hotkey_spec.normalize(raw)
        if raw and not normalized:
            self.hotkey_edit.setText(self._last_hotkey)
            QMessageBox.warning(
                self,
                "快捷键",
                "无法识别这个组合键；请使用类似 Ctrl+Alt+P 的写法，至少包含一个修饰键。",
            )
            return
        self.hotkey_edit.setText(normalized)
        self._last_hotkey = normalized
        self.config().set("hotkey_toggle_pet", normalized)
        applier = getattr(self.host, "set_hotkey", None)
        if callable(applier):
            applier(normalized)
        self.changed.emit()

    def _on_keyboard_hotkey_finished(self) -> None:
        raw = self.keyboard_hotkey_edit.text().strip()
        normalized = hotkey_spec.normalize(raw)
        if raw and not normalized:
            self.keyboard_hotkey_edit.setText(self._last_keyboard_hotkey)
            QMessageBox.warning(
                self,
                "快捷键",
                "无法识别这个组合键；请使用类似 Ctrl+Alt+M 的写法，至少包含一个修饰键。",
            )
            return
        self.keyboard_hotkey_edit.setText(normalized)
        self._last_keyboard_hotkey = normalized
        self.config().set("hotkey_keyboard_move", normalized)
        applier = getattr(self.host, "set_hotkey", None)
        if callable(applier):
            try:
                result = applier(normalized, kind="keyboard_move")
            except TypeError:
                result = applier(normalized)
            if isinstance(result, tuple) and len(result) >= 2 and not result[0]:
                # 注册失败必须可见；只写日志等于用户以为绑上了。
                QMessageBox.warning(
                    self,
                    "快捷键",
                    f"这个组合键没能注册：{result[1] or '可能已被其它程序占用'}。",
                )
        self.changed.emit()

    def _on_text_sizes_changed(self, _value: int = 0) -> None:
        config = self.config()
        font_size = int(self.ui_font_size_spin.value())
        bubble_scale = int(self.bubble_text_scale_spin.value())
        config.set("ui_font_size", font_size)
        config.set("bubble_text_scale", bubble_scale)
        self._sync_bubble_scale(bubble_scale)
        self.changed.emit()

    def _sync_bubble_scale(self, value: int) -> None:
        """气泡已经显示时立即重排；没有这个接缝就只写配置。"""
        setter = getattr(self._window, "set_text_scale", None)
        if callable(setter):
            setter(int(value), persist=False)

    def _screen_text(self) -> str:
        try:
            layout = screens.snapshot_from_qt()
        except Exception:
            return "当前屏幕：不可用"
        screen = layout.by_name(layout.primary) or (layout.screens[0] if layout.screens else None)
        if screen is None:
            return "当前屏幕：不可用"
        return f"当前屏幕：{screen.name} · {screen.width} × {screen.height} · DPR {screen.dpr:g}"

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.screen_label.setText(self._screen_text())
        self.visible_check.blockSignals(True)
        self.visible_check.setChecked(self._window_visible())
        self.visible_check.blockSignals(False)

    def _move_to_primary(self) -> None:
        window = self._window
        if window is not None:
            window.move_to_primary()

    def _return_corner(self) -> None:
        window = self._window
        if window is not None:
            window.return_corner()

    def _reset_position(self) -> None:
        window = self._window
        if window is not None:
            window.reset_position()

    def _current_percent(self) -> int:
        return int(self.scale_spin.value())

    def dirty(self) -> bool:
        if self._current_percent() != self._initial_scale:
            return True
        if int(self.ui_font_size_spin.value()) != self._initial_ui_font_size:
            return True
        if int(self.bubble_text_scale_spin.value()) != self._initial_bubble_text_scale:
            return True
        return (
            self.always_on_top_check.isChecked() != self._initial_always_on_top
            or self.click_through_check.isChecked() != self._initial_click_through
            or self._stream_mode_value()
            != (
                "keycolor"
                if self._initial_stream_keycolor
                else ("window" if self._initial_stream_capture else "off")
            )
            or self.stream_key_color.text().strip().upper()
            != self._initial_stream_key_color.upper()
            or self.multi_screen_check.isChecked() != self._initial_multi_screen
            or self.edge_probe_check.isChecked() != self._initial_edge_probe
            or self.hotkey_edit.text().strip() != self._initial_hotkey
            or self.keyboard_hotkey_edit.text().strip()
            != self._initial_keyboard_hotkey
            or str(self.facing_default_combo.currentData() or "left")
            != self._initial_facing_default
            or self._facing_groups_value() != self._initial_facing_groups
        )

    def draft(self) -> None:
        return None

    def confirm_save(self) -> None:
        config = self.config()
        config.set("scale", self._current_percent() / 100.0)
        config.set("always_on_top", self.always_on_top_check.isChecked())
        config.set("click_through", self.click_through_check.isChecked())
        config.set("multi_screen", self.multi_screen_check.isChecked())
        stream_mode = self._stream_mode_value()
        # 先关 keycolor 再关 mode：normalize 会在 keycolor=true 时强制 mode=true。
        config.set("stream_capture_keycolor", stream_mode == "keycolor")
        config.set("stream_capture_mode", stream_mode in {"window", "keycolor"})
        config.set("stream_key_color", self.stream_key_color.text().strip().upper())
        config.set("edge_probe_enabled", self.edge_probe_check.isChecked())
        config.set("hotkey_toggle_pet", self.hotkey_edit.text().strip())
        config.set("ui_font_size", int(self.ui_font_size_spin.value()))
        config.set("bubble_text_scale", int(self.bubble_text_scale_spin.value()))

    def discard_changes(self) -> None:
        for widget in (self.scale_slider, self.scale_spin):
            widget.blockSignals(True)
        self.scale_slider.setValue(self._initial_scale)
        self.scale_spin.setValue(self._initial_scale)
        for widget in (self.scale_slider, self.scale_spin):
            widget.blockSignals(False)
        for spin, value in (
            (self.ui_font_size_spin, self._initial_ui_font_size),
            (self.bubble_text_scale_spin, self._initial_bubble_text_scale),
        ):
            spin.blockSignals(True)
            spin.setValue(value)
            spin.blockSignals(False)
        self.config().set("ui_font_size", self._initial_ui_font_size)
        self.config().set("bubble_text_scale", self._initial_bubble_text_scale)
        self.config().set("anim_facing_default", self._initial_facing_default)
        self.config().set(
            "anim_facing_groups", dict(self._initial_facing_groups)
        )
        self.facing_default_combo.blockSignals(True)
        self.facing_default_combo.setCurrentIndex(
            max(0, self.facing_default_combo.findData(self._initial_facing_default))
        )
        self.facing_default_combo.blockSignals(False)
        for group, combo in self.facing_group_combos.items():
            combo.blockSignals(True)
            combo.setCurrentIndex(
                max(
                    0,
                    combo.findData(str(self._initial_facing_groups.get(group) or "")),
                )
            )
            combo.blockSignals(False)
        self.config().set("stream_capture_keycolor", self._initial_stream_keycolor)
        self.config().set("stream_capture_mode", self._initial_stream_capture)
        self.config().set("stream_key_color", self._initial_stream_key_color)
        self._sync_bubble_scale(self._initial_bubble_text_scale)
        for checkbox, value in (
            (self.always_on_top_check, self._initial_always_on_top),
            (self.click_through_check, self._initial_click_through),
            (self.multi_screen_check, self._initial_multi_screen),
            (self.edge_probe_check, self._initial_edge_probe),
            (self.visible_check, self._initial_visible),
        ):
            checkbox.blockSignals(True)
            checkbox.setChecked(value)
            checkbox.blockSignals(False)
        mode = (
            "keycolor"
            if self._initial_stream_keycolor
            else ("window" if self._initial_stream_capture else "off")
        )
        self.stream_mode.blockSignals(True)
        self.stream_mode.setCurrentIndex(self.stream_mode.findData(mode))
        self.stream_mode.blockSignals(False)
        self.stream_key_color.setText(self._initial_stream_key_color)
        self._apply_stream_capture(
            self._initial_stream_capture, self._initial_stream_keycolor
        )
        self.hotkey_edit.setText(self._initial_hotkey)
        self._last_hotkey = self._initial_hotkey
        applier = getattr(self.host, "set_hotkey", None)
        if callable(applier):
            applier(self._initial_hotkey, persist=False)
        self.keyboard_hotkey_edit.setText(self._initial_keyboard_hotkey)
        self._last_keyboard_hotkey = self._initial_keyboard_hotkey
        if callable(applier):
            try:
                applier(self._initial_keyboard_hotkey, persist=False, kind="keyboard_move")
            except TypeError:
                pass
        if self._window is not None:
            setter = getattr(self._window, "set_edge_probe_enabled", None)
            if callable(setter):
                setter(self._initial_edge_probe, persist=False)

    def keywords(self) -> list[str]:
        return [
            "外观",
            "交互",
            "缩放",
            "大小",
            "滑条",
            "百分比",
            "300",
            "置顶",
            "穿透",
            "显示",
            "隐藏",
            "跨屏",
            "屏幕",
            "位置",
            "右下角",
            "边缘",
            "探头",
            "字号",
            "字体",
            "文字",
            "气泡",
            "直播",
            "OBS",
            "捕获",
            "色键",
            "绿幕",
            "直播姬",
            "窗口源",
            "捕获自检",
            "scale",
            "appearance",
            "screen",
            "position",
            "font",
            "bubble",
        ]


class MenuPage(SettingsPage):
    title = "菜单"

    def __init__(self, host, parent=None):
        super().__init__(host, parent)
        self.model = getattr(host, "menu_model", None)
        self.editor = None
        self._initial_animation_icons = self._animation_icons_enabled()
        embedded = []
        for spec in embedded_page_specs(host, "menu"):
            page = build_embedded_page(spec, host)
            if page is not None:
                embedded.append((spec, page))
        if embedded:
            with self.tab("layout", "菜单编排"):
                self._build_animation_section()
                self._build_layout_section()
            for spec, page in embedded:
                self.embed_page(page, str(spec.id), str(spec.title))
        else:
            self._build_animation_section()
            self._build_layout_section()

    def _animation_icons_enabled(self) -> bool:
        config = getattr(self.host, "config", None)
        if config is None:
            return True
        value = config.get("menu_animation_icons", True)
        return True if value is None else bool(value)

    def _build_animation_section(self) -> None:
        card = self.section("播放动画")
        self.animation_icons_check = make_checkbox(self)
        self.animation_icons_check.setChecked(self._initial_animation_icons)
        self.animation_icons_check.toggled.connect(self._on_animation_icons_toggled)
        card.add_row(
            "播放动画显示预览",
            self.animation_icons_check,
            "在「播放动画」子菜单里为每个动作显示缩略图；动画很多时首次展开会稍慢。",
        )

        self._anim_groups_preview_dialog = None
        self._anim_groups_editor_dialog = None
        status_box = QWidget(self)
        status_layout = QVBoxLayout(status_box)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(4)
        self.anim_groups_status = QLabel("", status_box)
        self.anim_groups_status.setObjectName("settingHint")
        self.anim_groups_status.setWordWrap(True)
        status_layout.addWidget(self.anim_groups_status)
        self.anim_groups_feedback = QLabel("", status_box)
        self.anim_groups_feedback.setObjectName("settingHint")
        self.anim_groups_feedback.setWordWrap(True)
        self.anim_groups_feedback.setVisible(False)
        status_layout.addWidget(self.anim_groups_feedback)
        self.anim_groups_edit_button = make_button("整理素材分组…", status_box, primary=True)
        self.anim_groups_edit_button.setObjectName("animGroupsEditButton")
        self.anim_groups_edit_button.setAccessibleDescription(
            "打开可视化拖拽素材分组编辑器，自定义当前角色「播放动画」子菜单分类、别名与置顶收藏。"
        )
        self.anim_groups_edit_button.clicked.connect(self._open_animation_groups_editor)

        self.anim_groups_preview_button = make_button("预览当前分组", status_box)
        self.anim_groups_preview_button.setObjectName("animGroupsPreviewButton")
        self.anim_groups_preview_button.setAccessibleDescription(
            "查看当前角色「播放动画」子菜单的最终分类结构。"
        )
        self.anim_groups_preview_button.clicked.connect(self._show_animation_groups_preview)

        self.anim_groups_ai_button = make_button("复制给 AI 整理", status_box)
        self.anim_groups_ai_button.setObjectName("animGroupsCopyAiButton")
        self.anim_groups_ai_button.setAccessibleDescription(
            "复制包含当前角色和命令的提示词给 AI，让它按你的想法整理动画子菜单分类。"
        )
        self.anim_groups_ai_button.clicked.connect(self._copy_anim_groups_prompt)

        self.anim_groups_reset_button = make_button("恢复默认分组", status_box)
        self.anim_groups_reset_button.setObjectName("animGroupsResetButton")
        self.anim_groups_reset_button.setAccessibleDescription(
            "清除当前角色的自定义素材分组与显示别名，恢复默认自动分组。"
        )
        self.anim_groups_reset_button.clicked.connect(self._reset_animation_groups)

        # 分两排内嵌在同一设置行中，既避免多余分割线又保证 720px 窄窗零裁切。
        anim_actions_box = QWidget(status_box)
        anim_actions_layout = QVBoxLayout(anim_actions_box)
        anim_actions_layout.setContentsMargins(0, 6, 0, 0)
        anim_actions_layout.setSpacing(6)
        row_top = QHBoxLayout()
        row_top.setContentsMargins(0, 0, 0, 0)
        row_top.setSpacing(8)
        row_top.addWidget(self.anim_groups_edit_button)
        row_top.addWidget(self.anim_groups_preview_button)
        row_top.addStretch(1)
        row_bottom = QHBoxLayout()
        row_bottom.setContentsMargins(0, 0, 0, 0)
        row_bottom.setSpacing(8)
        row_bottom.addWidget(self.anim_groups_ai_button)
        row_bottom.addWidget(self.anim_groups_reset_button)
        row_bottom.addStretch(1)
        anim_actions_layout.addLayout(row_top)
        anim_actions_layout.addLayout(row_bottom)
        status_layout.addWidget(anim_actions_box)

        card.add_row(
            "素材菜单分组",
            status_box,
            "按角色保存，不修改原始视频/WebP 文件名；支持可视化拖拽分组、置顶收藏、显示别名，或交给 AI 整理。",
            expand=True,
            search_keys=("素材分组", "动画分组", "随机动作", "子菜单", "拖拽", "别名", "AI"),
        )
        self._refresh_animation_groups_status()

    def _anim_groups_context(self) -> tuple[Path | None, str, str]:
        root_raw = getattr(self.host, "root", None)
        config = getattr(self.host, "config", None)
        if root_raw is None and config is not None:
            root_raw = getattr(config, "root", None)
        root = Path(str(root_raw)) if root_raw is not None else None
        window = getattr(self.host, "window", None)
        char_id = str(getattr(window, "character_id", "") or "").strip()
        if not char_id and config is not None:
            char_id = str(config.get("character") or "").strip()
        display = char_id
        display_fn = getattr(self.host, "character_display_name", None)
        if callable(display_fn) and char_id:
            try:
                display = str(display_fn(char_id) or char_id)
            except Exception:
                display = char_id
        return root, char_id, display

    def _refresh_animation_groups_status(self) -> None:
        from ...storage.animation_groups import store_for

        root, char_id, display = self._anim_groups_context()
        if root is None or not char_id:
            self.anim_groups_status.setText("当前角色：未就绪（默认自动分组）。")
            self.anim_groups_reset_button.setEnabled(False)
            return
        summary = store_for(root).summary_for(char_id)
        if not summary["customized"]:
            self.anim_groups_status.setText(
                f"当前角色「{display}」（{char_id}）：默认自动分组（随机动作按前缀折入子菜单）。"
            )
            self.anim_groups_reset_button.setEnabled(False)
            return
        parts: list[str] = []
        if summary["group_count"]:
            parts.append(f"{summary['group_count']} 个自定义子分组")
        if summary["pinned_count"]:
            parts.append(f"{summary['pinned_count']} 个置顶分组")
        if summary["alias_count"]:
            parts.append(f"{summary['alias_count']} 个显示别名")
        if summary["hidden_categories"]:
            parts.append(f"隐藏 {len(summary['hidden_categories'])} 个分类")
        if summary["custom_order"]:
            parts.append("自定义分类顺序")
        detail = "、".join(parts) if parts else "已启用自定义规则"
        self.anim_groups_status.setText(
            f"当前角色「{display}」（{char_id}）：已自定义（{detail}）。"
        )
        self.anim_groups_reset_button.setEnabled(True)

    def _copy_anim_groups_prompt(self) -> None:
        from PySide6.QtWidgets import QApplication

        from .manual_content import ANIM_GROUPS_PROMPT_TEMPLATE

        root, char_id, display = self._anim_groups_context()
        data_root = str(root) if root is not None else str(Path.cwd())
        prompt = ANIM_GROUPS_PROMPT_TEMPLATE.format(
            character_id=char_id or "shenshen",
            character_name=display or char_id or "当前角色",
            data_root=data_root,
        )
        QApplication.clipboard().setText(prompt)
        self.anim_groups_feedback.setText(
            f"已复制「{display or char_id}」的素材分组提示词（{len(prompt)} 字符），直接发给 AI 即可整理。"
        )
        self.anim_groups_feedback.setVisible(True)

    def _reset_animation_groups(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        from ...storage.animation_groups import store_for

        root, char_id, display = self._anim_groups_context()
        if root is None or not char_id:
            return
        answer = QMessageBox.question(
            self,
            "恢复默认素材分组",
            f"确定清除角色「{display}」（{char_id}）的自定义素材分组与显示别名，并恢复默认自动分组？"
            "\n（不会修改或删除任何原始动画文件。）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            store_for(root).reset_character(char_id)
        except (OSError, TimeoutError) as exc:
            self.anim_groups_feedback.setText(f"恢复默认分组失败：{type(exc).__name__}")
            self.anim_groups_feedback.setVisible(True)
            return
        self._refresh_animation_groups_status()
        self.anim_groups_feedback.setText(
            f"已恢复角色「{display}」为默认自动分组，下次右键「播放动画」立即生效。"
        )
        self.anim_groups_feedback.setVisible(True)

    def _show_animation_groups_preview(self) -> None:
        from PySide6.QtWidgets import (
            QDialog,
            QHBoxLayout,
            QTreeWidget,
            QTreeWidgetItem,
            QVBoxLayout,
        )

        from ...engine.animation_groups import (
            ResolvedSubgroupEntry,
            resolve_animation_menu,
        )
        from ...engine.animation_policy import AnimationPolicy, policy_from_values
        from ...storage.animation_groups import store_for

        root, char_id, display = self._anim_groups_context()
        window = getattr(self.host, "window", None)
        catalog = getattr(window, "catalog", None)
        config = getattr(self.host, "config", None)
        policy = (
            policy_from_values(
                auto_off=config.get("anim_auto_off") or (),
                blocked=config.get("anim_blocked") or (),
                random_auto=config.get("anim_random_auto", True),
            )
            if config is not None
            else AnimationPolicy()
        )

        from .style import is_dark, stylesheet

        dialog = QDialog(self)
        dialog.setObjectName("animGroupsPreviewDialog")
        dialog.setWindowTitle(f"播放动画分组预览 — {display or char_id or '当前角色'}")
        dialog.setModal(False)
        dialog.resize(460, 520)
        font_size = int(config.get("ui_font_size") or 13) if config is not None else 13
        dialog.setStyleSheet(stylesheet(is_dark(), font_size))
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        note = QLabel(
            "只读预览：与右键「播放动画」实际展开结构完全一致；外部 AI 改完后可点「刷新」。",
            dialog,
        )
        note.setObjectName("settingHint")
        note.setWordWrap(True)
        layout.addWidget(note)

        tree = QTreeWidget(dialog)
        tree.setObjectName("animGroupsPreviewTree")
        tree.setHeaderLabels(["菜单项", "原始动画名"])
        tree.setColumnWidth(0, 230)
        layout.addWidget(tree, 1)

        def populate() -> None:
            tree.clear()
            if catalog is None:
                tree.addTopLevelItem(QTreeWidgetItem(["（当前角色暂无动画目录）", ""]))
                return
            latest_plan = (
                store_for(root).plan_for(char_id)
                if (root is not None and char_id)
                else None
            )
            resolved = resolve_animation_menu(catalog, policy, latest_plan)
            if not resolved.sections:
                tree.addTopLevelItem(QTreeWidgetItem(["（无可用动画）", ""]))
                return
            for section in resolved.sections:
                sec_item = QTreeWidgetItem([section.label, section.id])
                tree.addTopLevelItem(sec_item)
                for entry in section.entries:
                    if isinstance(entry, ResolvedSubgroupEntry):
                        sub_item = QTreeWidgetItem([entry.label, f"分组 · {len(entry.items)} 项"])
                        sec_item.addChild(sub_item)
                        for leaf in entry.items:
                            sub_item.addChild(QTreeWidgetItem([leaf.label, leaf.name]))
                    else:
                        sec_item.addChild(QTreeWidgetItem([entry.label, entry.name]))
            tree.expandToDepth(1)
            self._refresh_animation_groups_status()

        populate()

        footer = QHBoxLayout()
        footer.addStretch(1)
        refresh_btn = make_button("刷新", dialog)
        refresh_btn.clicked.connect(populate)
        close_btn = make_button("关闭", dialog, primary=True)
        close_btn.clicked.connect(dialog.close)
        footer.addWidget(refresh_btn)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

        self._anim_groups_preview_dialog = dialog
        dialog.show()

    def _open_animation_groups_editor(self) -> None:
        from ...engine.animation_policy import AnimationPolicy, policy_from_values
        from .anim_groups_editor import AnimationGroupsEditorDialog

        root, char_id, display = self._anim_groups_context()
        if root is None or not char_id:
            self.anim_groups_feedback.setText("当前角色尚未就绪，请先选择角色后再整理素材分组。")
            self.anim_groups_feedback.setVisible(True)
            return
        window = getattr(self.host, "window", None)
        catalog = getattr(window, "catalog", None)
        config = getattr(self.host, "config", None)
        policy = (
            policy_from_values(
                auto_off=config.get("anim_auto_off") or (),
                blocked=config.get("anim_blocked") or (),
                random_auto=config.get("anim_random_auto", True),
            )
            if config is not None
            else AnimationPolicy()
        )
        font_size = int(config.get("ui_font_size") or 13) if config is not None else 13
        dialog = AnimationGroupsEditorDialog(
            root=root,
            character_id=char_id,
            character_display=display,
            catalog=catalog,
            policy=policy,
            font_size=font_size,
            parent=self,
        )

        def _on_saved(_cid: str) -> None:
            self._refresh_animation_groups_status()
            self.anim_groups_feedback.setText(
                f"已保存角色「{display}」的自定义素材分组，下次右键「播放动画」立即生效。"
            )
            self.anim_groups_feedback.setVisible(True)

        dialog.saved.connect(_on_saved)
        self._anim_groups_editor_dialog = dialog
        dialog.show()

    def _on_animation_icons_toggled(self, checked: bool) -> None:
        config = getattr(self.host, "config", None)
        if config is not None:
            config.set("menu_animation_icons", bool(checked))
        self.changed.emit()

    def _build_layout_section(self) -> None:
        if self.model is None:
            self.add_note("菜单模型不可用，无法编辑右键菜单。")
            return
        self.add_note(
            "拖动调整顺序或移入子菜单；勾选控制显示；可插入分割线、新建子菜单、改别名与图标。"
        )
        card = self.section("菜单编排")
        from .menu_editor import MenuEditor

        self.editor = MenuEditor(self.host, self.model, self)
        self.editor.setAccessibleName("菜单编排")
        card.add_widget(self.editor)

    def dirty(self) -> bool:
        if self.animation_icons_check.isChecked() != self._initial_animation_icons:
            return True
        if self.editor is not None and self.editor.is_dirty():
            return True
        return self._embedded_dirty()

    def draft(self) -> None:
        return None

    def confirm_save(self) -> None:
        config = getattr(self.host, "config", None)
        if config is not None:
            config.set("menu_animation_icons", bool(self.animation_icons_check.isChecked()))
        if self.editor is not None and self.editor.is_dirty():
            self.editor.confirm_save()
        self._embedded_confirm_save()

    def discard_changes(self) -> None:
        self.animation_icons_check.blockSignals(True)
        self.animation_icons_check.setChecked(self._initial_animation_icons)
        self.animation_icons_check.blockSignals(False)
        config = getattr(self.host, "config", None)
        if config is not None:
            config.set("menu_animation_icons", self._initial_animation_icons)
        if self.editor is not None:
            self.editor.discard()
        self._embedded_discard()

    def keywords(self) -> list[str]:
        return [
            "菜单",
            "编排",
            "显示",
            "隐藏",
            "排序",
            "子菜单",
            "分割线",
            "图标",
            "右键",
            "快捷启动",
            "启动",
            "应用",
            "播放动画",
            "素材分组",
            "动画分组",
            "随机动作",
            "别名",
            "预览",
            "缩略图",
            "AI",
            "menu",
            "layout",
            "order",
            "animation",
            "thumbnail",
            *self._embedded_keywords(),
        ]
