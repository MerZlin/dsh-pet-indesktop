from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

from PySide6.QtCore import QThread, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from ...config import MAX_PETS
from ...content.sprite_pack import character_id_for
from ...dlc import installers as dlc_installers
from ...dlc import model as dlc_model
from ...engine.geometry import SCALE_MAX, SCALE_MIN
from ...mods import url_install
from ...net import aboutme_repo
from ...net.github_mirrors import read_mirror_config
from ...storage import social_scripts as social_store
from ..download_progress import DownloadPanel
from ..social_generator import SocialScriptGenerateJob
from .base import SettingsPage, make_button, make_checkbox, make_slider, make_spin, register_search_terms
from .dlc_install_dialog import prompt_dlc_install_location

#: 下载线程不能挂在设置页上：用户关窗时线程可能还在跑，父对象销毁会崩。
_ACTIVE_DOWNLOADS: set = set()
_ACTIVE_SOCIAL_JOBS: set = set()
_PROGRESS_INTERVAL_S = 0.1


def _percent(scale: float) -> int:
    return int(round(max(SCALE_MIN, min(SCALE_MAX, float(scale))) * 100))


class _AboutmeDownloadJob(QThread):
    progress = Signal(int, int, str)
    multi_progress = Signal(int, int, object, float, str)
    phase = Signal(str)
    done = Signal(bool, str, str)

    def __init__(
        self,
        pack_id: str,
        dest: Path,
        parent=None,
        *,
        root: Path | None = None,
        mirror_policy: str = "auto",
        custom_mirror_prefix: str = "",
        use_tree: bool = False,
    ) -> None:
        super().__init__(parent)
        self.pack_id = pack_id
        self.dest = Path(dest)
        self.root = Path(root) if root is not None else self.dest.parent
        self.mirror_policy = str(mirror_policy or "auto")
        self.custom_mirror_prefix = str(custom_mirror_prefix or "")
        self.use_tree = bool(use_tree)
        self._cancel = threading.Event()
        self._last_emit = 0.0

    def cancel(self) -> None:
        self._cancel.set()
        self.requestInterruption()

    def cancelled(self) -> bool:
        return self._cancel.is_set() or self.isInterruptionRequested()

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
        if self.use_tree:
            try:
                path, _preview = url_install.fetch_tree(
                    aboutme_repo.tree_url(self.pack_id),
                    root=self.root,
                    byte_progress=self._on_bytes,
                    cancel=self.cancelled,
                    mirror_policy=self.mirror_policy,
                    custom_mirror_prefix=self.custom_mirror_prefix,
                )
                self.done.emit(
                    True,
                    f"已下载 {aboutme_repo.pack_name(self.pack_id)}",
                    str(path),
                )
            except url_install.UrlInstallError as exc:
                self.done.emit(False, str(exc), "")
            except Exception as exc:  # noqa: BLE001
                self.done.emit(False, str(exc) or type(exc).__name__, "")
            return

        from ...net.aboutme_packs import download_pack

        ok, message, path = download_pack(
            self.pack_id,
            self.dest,
            progress=lambda done, total, label: self.progress.emit(
                int(done), int(total), str(label)
            ),
            byte_progress=self._on_bytes,
            cancel=self.cancelled,
            mirror_policy=self.mirror_policy,
            custom_mirror_prefix=self.custom_mirror_prefix,
        )
        self.done.emit(bool(ok), str(message), str(path or ""))


class PetsPage(SettingsPage):
    title = "多宠"

    def __init__(self, host, parent=None):
        super().__init__(host, parent)
        self._initial = self._snapshot()

        manage_card = self.section("生成与收回")
        self.list_widget = QListWidget(self)
        self.list_widget.setObjectName("petsList")
        self.list_widget.setAccessibleName("当前桌宠")
        self.list_widget.setMinimumHeight(150)
        manage_card.add_widget(self.list_widget)

        spawn_button = make_button("生成子宠", self)
        register_search_terms(spawn_button, "生小肥鱼")
        spawn_button.clicked.connect(self._spawn)
        remove_button = make_button("收回选中", self)
        remove_button.clicked.connect(self._remove_selected)
        clear_button = make_button("收回所有子宠", self)
        register_search_terms(clear_button, "退出子肥鱼")
        clear_button.clicked.connect(self._clear_secondary)
        manage_card.add_buttons([spawn_button, remove_button, clear_button])

        self.status_label = QLabel("", self)
        self.status_label.setObjectName("settingHint")
        self.status_label.setWordWrap(True)
        manage_card.add_widget(self.status_label)

        size_card = self.section("子宠大小")
        self.inherit_size = make_checkbox(self)
        self.inherit_size.setChecked(bool(self.config().get("spawn_inherit_size", True)))
        self.inherit_size.toggled.connect(self._on_size_changed)
        size_card.add_row(
            "继承主宠大小",
            self.inherit_size,
            "关闭后，新生成的子宠使用下面的独立大小。",
        )
        scale_row = QWidget(self)
        scale_layout = QHBoxLayout(scale_row)
        scale_layout.setContentsMargins(0, 0, 0, 0)
        scale_layout.setSpacing(12)
        self.scale_slider = make_slider(scale_row)
        self.scale_spin = make_spin(scale_row)
        self.scale_slider.setRange(_percent(SCALE_MIN), _percent(SCALE_MAX))
        self.scale_spin.setRange(_percent(SCALE_MIN), _percent(SCALE_MAX))
        self.scale_spin.setSuffix(" %")
        value = _percent(float(self.config().get("spawn_scale") or 0.72))
        self.scale_slider.setValue(value)
        self.scale_spin.setValue(value)
        self.scale_slider.valueChanged.connect(self._on_size_changed)
        self.scale_spin.valueChanged.connect(self._on_size_changed)
        scale_layout.addWidget(self.scale_slider, 1)
        scale_layout.addWidget(self.scale_spin)
        size_card.add_row("子宠大小", scale_row, "10%–300%；仅在不继承主宠大小时使用。", expand=True)

        social_card = self.section("互动与神秘仪式")
        self.social_enabled = make_checkbox(self)
        self.social_enabled.setChecked(bool(self.config().get("pet_social_enabled", True)))
        self.social_enabled.setAccessibleName("桌宠靠近自动互聊")
        self.social_enabled.toggled.connect(self._on_social_changed)
        social_card.add_row(
            "桌宠靠近自动互聊",
            self.social_enabled,
            "多只桌宠靠得较近时会主动走近并冒气泡聊天，按语义播放吃东西、捂嘴笑等动画。",
        )
        self.cursor_chase_enabled = make_checkbox(self)
        self.cursor_chase_enabled.setChecked(
            bool(self.config().get("cursor_chase_enabled", True))
        )
        self.cursor_chase_enabled.setAccessibleName("偶尔追逐鼠标")
        self.cursor_chase_enabled.toggled.connect(self._on_social_changed)
        social_card.add_row(
            "偶尔追逐鼠标",
            self.cursor_chase_enabled,
            "空闲桌宠会偶尔成群朝鼠标光标跑去；多宠在光标旁汇聚相撞时会触发抢鼠标斗嘴。",
        )
        chase_row = QWidget(self)
        chase_layout = QHBoxLayout(chase_row)
        chase_layout.setContentsMargins(0, 0, 0, 0)
        chase_layout.setSpacing(8)
        self.chase_min_spin = make_spin(chase_row)
        self.chase_min_spin.setRange(5, 600)
        self.chase_min_spin.setSuffix(" 秒")
        self.chase_min_spin.setAccessibleName("追鼠标最短间隔")
        self.chase_min_spin.setValue(
            int(round(float(self.config().get("cursor_chase_min_interval", 25.0))))
        )
        self.chase_max_spin = make_spin(chase_row)
        self.chase_max_spin.setRange(5, 600)
        self.chase_max_spin.setSuffix(" 秒")
        self.chase_max_spin.setAccessibleName("追鼠标最长间隔")
        self.chase_max_spin.setValue(
            int(round(float(self.config().get("cursor_chase_max_interval", 45.0))))
        )
        self.chase_min_spin.valueChanged.connect(self._on_social_changed)
        self.chase_max_spin.valueChanged.connect(self._on_social_changed)
        chase_layout.addWidget(QLabel("最短", chase_row))
        chase_layout.addWidget(self.chase_min_spin)
        chase_layout.addWidget(QLabel("最长", chase_row))
        chase_layout.addWidget(self.chase_max_spin)
        chase_layout.addStretch(1)
        social_card.add_row(
            "追鼠标间隔",
            chase_row,
            "每次追鼠标结束后的随机等待区间（5–600 秒）。",
            expand=True,
        )

        bicker_row = QWidget(self)
        bicker_layout = QHBoxLayout(bicker_row)
        bicker_layout.setContentsMargins(0, 0, 0, 0)
        bicker_layout.setSpacing(8)
        self.bicker_low_spin = make_spin(bicker_row)
        self.bicker_low_spin.setRange(0, 100)
        self.bicker_low_spin.setSuffix(" %")
        self.bicker_low_spin.setAccessibleName("轻碰斗嘴概率")
        self.bicker_low_spin.setValue(
            int(round(float(self.config().get("collision_low_bicker_prob", 15))))
        )
        self.bicker_high_spin = make_spin(bicker_row)
        self.bicker_high_spin.setRange(0, 100)
        self.bicker_high_spin.setSuffix(" %")
        self.bicker_high_spin.setAccessibleName("猛撞斗嘴概率")
        self.bicker_high_spin.setValue(
            int(round(float(self.config().get("collision_high_bicker_prob", 85))))
        )
        self.bicker_chase_spin = make_spin(bicker_row)
        self.bicker_chase_spin.setRange(0, 100)
        self.bicker_chase_spin.setSuffix(" %")
        self.bicker_chase_spin.setAccessibleName("追鼠标碰撞斗嘴概率")
        self.bicker_chase_spin.setValue(
            int(round(float(self.config().get("collision_chase_bicker_prob", 100))))
        )
        self.bicker_low_spin.valueChanged.connect(self._on_social_changed)
        self.bicker_high_spin.valueChanged.connect(self._on_social_changed)
        self.bicker_chase_spin.valueChanged.connect(self._on_social_changed)
        bicker_layout.addWidget(QLabel("轻碰", bicker_row))
        bicker_layout.addWidget(self.bicker_low_spin)
        bicker_layout.addWidget(QLabel("猛撞", bicker_row))
        bicker_layout.addWidget(self.bicker_high_spin)
        bicker_layout.addWidget(QLabel("追鼠标", bicker_row))
        bicker_layout.addWidget(self.bicker_chase_spin)
        bicker_layout.addStretch(1)
        social_card.add_row(
            "碰撞斗嘴概率",
            bicker_row,
            "按撞击速度线性过渡；其余概率自动触发温柔贴贴对白。",
            expand=True,
        )
        self.ritual_random_btn = make_button("随机神秘仪式", self, primary=True)
        self.ritual_random_btn.clicked.connect(lambda: self._start_ritual("random"))
        self.ritual_eat_btn = make_button("全员干饭祭典", self)
        self.ritual_eat_btn.clicked.connect(lambda: self._start_ritual("eat"))
        self.ritual_slam_btn = make_button("全员敲桌召唤", self)
        self.ritual_slam_btn.clicked.connect(lambda: self._start_ritual("slam"))
        self.ritual_stop_btn = make_button("结束仪式", self)
        self.ritual_stop_btn.clicked.connect(self._stop_ritual)
        ritual_btns = QWidget(self)
        ritual_layout = QVBoxLayout(ritual_btns)
        ritual_layout.setContentsMargins(0, 0, 0, 0)
        ritual_layout.setSpacing(8)
        for row_btns in (
            (self.ritual_random_btn, self.ritual_stop_btn),
            (self.ritual_eat_btn, self.ritual_slam_btn),
        ):
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            for btn in row_btns:
                row.addWidget(btn)
            row.addStretch(1)
            ritual_layout.addLayout(row)
        social_card.add_row(
            "聚众神秘仪式",
            ritual_btns,
            "所有桌宠移动围成一圈，集体播放吃东西或敲击桌面动画，约 15 秒后自然散场。",
            expand=True,
        )
        self.social_pool_status = QLabel("", self)
        self.social_pool_status.setObjectName("settingHint")
        self.social_pool_status.setWordWrap(True)
        self.social_gen_btn = make_button("AI 批量生成扩充…", self)
        self.social_gen_btn.clicked.connect(self._toggle_generate_social_scripts)
        self.social_clear_btn = make_button("恢复内置词库", self)
        self.social_clear_btn.clicked.connect(self._clear_custom_social_scripts)
        pool_btns = QWidget(self)
        pool_layout = QHBoxLayout(pool_btns)
        pool_layout.setContentsMargins(0, 0, 0, 0)
        pool_layout.setSpacing(8)
        pool_layout.addWidget(self.social_gen_btn)
        pool_layout.addWidget(self.social_clear_btn)
        pool_layout.addStretch(1)
        social_card.add_row(
            "预制聊天词库",
            pool_btns,
            "随包内置多轮对话可离线即用；也可调用已配置 API 一次性批量生成追加到本地词库。",
            expand=True,
        )
        social_card.add_widget(self.social_pool_status)
        self._social_job: SocialScriptGenerateJob | None = None
        self._refresh_social_pool_status()

        note = self.add_note(
            "子宠的设置从主宠播种；右键菜单只作用于被点击的那只桌宠。"
        )
        note.setObjectName("settingHint")
        pack_card = self.section("角色素材包")
        self.pack_status = QLabel(
            "支持 aboutme-pets 的 WebP 精灵表；素材按非商业/署名条款分发，"
            "不随安装包分发。",
            self,
        )
        self.pack_status.setObjectName("settingHint")
        self.pack_status.setWordWrap(True)
        self.pack_status.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.import_pack_button = make_button("导入 WebP 精灵表…", self)
        self.import_pack_button.clicked.connect(self._import_sprite_pack)
        self.download_pack_button = make_button("下载 aboutme 角色…", self, primary=True)
        self.download_pack_button.clicked.connect(self._show_download_menu)
        self.source_button = make_button("素材来源", self)
        self.source_button.setToolTip("打开 aboutme-pets 素材仓库")
        self.source_button.clicked.connect(self._open_sprite_source)
        self.spawn_character_button = make_button("用新角色生成子宠", self)
        self.spawn_character_button.setEnabled(False)
        self.spawn_character_button.clicked.connect(self._spawn_last_character)
        self.switch_pack_button = make_button("切换为当前角色", self)
        self.switch_pack_button.setEnabled(False)
        self.switch_pack_button.clicked.connect(self._switch_last_character)
        self.open_pack_dir_button = make_button("打开安装目录", self)
        self.open_pack_dir_button.setEnabled(False)
        self.open_pack_dir_button.clicked.connect(self._open_last_pack_dir)
        pack_card.add_buttons(
            [
                self.import_pack_button,
                self.download_pack_button,
            ]
        )
        pack_card.add_buttons(
            [
                self.switch_pack_button,
                self.open_pack_dir_button,
            ]
        )
        pack_card.add_buttons(
            [
                self.source_button,
                self.spawn_character_button,
            ]
        )
        self.pack_progress = DownloadPanel(
            self,
            with_cancel=True,
            object_name="petsPackProgress",
            accessible_name="角色包下载进度",
        )
        self.pack_progress.cancel_requested.connect(self._cancel_download)
        pack_card.add_widget(self.pack_progress)
        pack_card.add_widget(self.pack_status)
        self._last_character_id = ""
        self._last_pack_dir = ""
        self._pending_pack_id = ""
        self._pending_pack_name = ""
        self._pending_mods_dir: Path | None = None
        self._pending_activate = False
        self._download_job = None
        self._disposed = False
        self._refresh()

    def config(self):
        return self.host.config

    def _snapshot(self) -> dict:
        return {
            "inherit": bool(self.config().get("spawn_inherit_size", True)),
            "scale": _percent(float(self.config().get("spawn_scale") or 0.72)),
            "social": bool(self.config().get("pet_social_enabled", True)),
            "cursor_chase": bool(self.config().get("cursor_chase_enabled", True)),
            "chase_min": int(
                round(float(self.config().get("cursor_chase_min_interval", 25.0)))
            ),
            "chase_max": int(
                round(float(self.config().get("cursor_chase_max_interval", 45.0)))
            ),
            "bicker_low": int(
                round(float(self.config().get("collision_low_bicker_prob", 15)))
            ),
            "bicker_high": int(
                round(float(self.config().get("collision_high_bicker_prob", 85)))
            ),
            "bicker_chase": int(
                round(float(self.config().get("collision_chase_bicker_prob", 100)))
            ),
        }

    def _on_social_changed(self, *_args) -> None:
        lo = int(self.chase_min_spin.value())
        hi = int(self.chase_max_spin.value())
        if hi < lo:
            hi = lo
            self.chase_max_spin.blockSignals(True)
            self.chase_max_spin.setValue(hi)
            self.chase_max_spin.blockSignals(False)
        self.config().set("pet_social_enabled", self.social_enabled.isChecked())
        self.config().set("cursor_chase_enabled", self.cursor_chase_enabled.isChecked())
        self.config().set("cursor_chase_min_interval", float(lo))
        self.config().set("cursor_chase_max_interval", float(hi))
        self.config().set("collision_low_bicker_prob", int(self.bicker_low_spin.value()))
        self.config().set("collision_high_bicker_prob", int(self.bicker_high_spin.value()))
        self.config().set("collision_chase_bicker_prob", int(self.bicker_chase_spin.value()))
        social = getattr(getattr(self.host, "pets", None), "social", None)
        notify = getattr(social, "on_config_changed", None)
        if callable(notify):
            notify()
        self.changed.emit()

    def _start_ritual(self, mode: str) -> None:
        manager = getattr(self.host, "pets", None)
        social = getattr(manager, "social", None)
        starter = getattr(social, "start_ritual", None)
        if not callable(starter):
            self.status_label.setText("多宠管理器不可用。")
            return
        ok = bool(starter(mode, anchor_window=getattr(manager, "primary", None)))
        if ok:
            label = {"eat": "全员干饭祭典", "slam": "全员敲桌召唤"}.get(mode, "随机神秘仪式")
            self.status_label.setText(f"已发起「{label}」，所有桌宠正在围圈集合。")
        else:
            self.status_label.setText("至少需要 2 只可见桌宠才能聚众举行神秘仪式。")

    def _stop_ritual(self) -> None:
        manager = getattr(self.host, "pets", None)
        social = getattr(manager, "social", None)
        stopper = getattr(social, "stop_ritual", None)
        if callable(stopper) and stopper(completed=False):
            self.status_label.setText("已提前结束神秘仪式。")
        else:
            self.status_label.setText("当前没有进行中的神秘仪式。")

    def _social_root(self) -> Path:
        root = getattr(self.host, "root", None)
        if root is not None:
            return Path(root)
        return Path(self.config().root)

    def _refresh_social_pool_status(self, message: str = "") -> None:
        builtin_n = len(social_store.load_builtin_scripts())
        custom_n = len(social_store.load_custom_scripts(self._social_root()))
        self.social_clear_btn.setEnabled(custom_n > 0 and self._social_job is None)
        base = f"当前词库：内置 {builtin_n} 组 + 自定义 {custom_n} 组"
        self.social_pool_status.setText(f"{base} · {message}" if message else base)

    def _toggle_generate_social_scripts(self) -> None:
        if self._social_job is not None:
            self._social_job.cancel()
            self.social_gen_btn.setEnabled(False)
            self._refresh_social_pool_status("正在取消…")
            return
        job = SocialScriptGenerateJob(self.host, self._social_root(), count=12, parent=None)
        self._social_job = job
        _ACTIVE_SOCIAL_JOBS.add(job)
        self.social_gen_btn.setText("取消生成")
        self.social_clear_btn.setEnabled(False)
        self._refresh_social_pool_status("正在调用已配置 API 批量生成预制对话…")
        job.finished_result.connect(self._on_social_gen_done)
        job.finished.connect(lambda j=job: _ACTIVE_SOCIAL_JOBS.discard(j))
        job.start()

    def _on_social_gen_done(self, ok: bool, added: int, total_custom: int, message: str) -> None:
        self._social_job = None
        if self._disposed:
            return
        self.social_gen_btn.setText("AI 批量生成扩充…")
        self.social_gen_btn.setEnabled(True)
        self._refresh_social_pool_status(message)

    def _clear_custom_social_scripts(self) -> None:
        if self._social_job is not None:
            return
        answer = QMessageBox.question(
            self,
            "恢复内置词库",
            "确定清空本地 AI 扩充的双宠聊天词库，仅保留随包内置词库吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        social_store.clear_custom_scripts(self._social_root())
        self._refresh_social_pool_status("已清空自定义词库，仅使用内置词库。")

    def _on_size_changed(self, *_args) -> None:
        value = int(self.scale_spin.value())
        if self.scale_slider.value() != value:
            self.scale_slider.blockSignals(True)
            self.scale_slider.setValue(value)
            self.scale_slider.blockSignals(False)
        if self.scale_spin.value() != value:
            self.scale_spin.blockSignals(True)
            self.scale_spin.setValue(value)
            self.scale_spin.blockSignals(False)
        self.config().set("spawn_inherit_size", self.inherit_size.isChecked())
        self.config().set("spawn_scale", value / 100.0)
        self.changed.emit()

    def _refresh(self) -> None:
        manager = getattr(self.host, "pets", None)
        self.list_widget.clear()
        if manager is None:
            self.status_label.setText("多宠管理器不可用。")
            return
        for window in manager.each():
            text = f"slot {window.slot}"
            if window.is_primary:
                text += " · 主宠"
            else:
                text += " · 子宠"
            text += f" · {window.character_id or '未加载'} · {_percent(window.state.scale)}%"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, window.slot)
            self.list_widget.addItem(item)
        count = len(manager.each())
        self.status_label.setText(
            f"当前 {count} 只（最多 {MAX_PETS} 只）。生小肥鱼会沿用主宠设置生成新的子宠。"
        )

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh()

    def _spawn(self) -> None:
        manager = getattr(self.host, "pets", None)
        if manager is None:
            return
        window = manager.spawn()
        self.status_label.setText("已生成子宠。" if window is not None else "无法生成子宠（已达上限或没有空闲身份）。")
        self._refresh()

    def _selected_slot(self) -> int | None:
        item = self.list_widget.currentItem()
        if item is None:
            return None
        value = item.data(Qt.ItemDataRole.UserRole)
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _remove_selected(self) -> None:
        manager = getattr(self.host, "pets", None)
        slot = self._selected_slot()
        if manager is None or slot is None:
            return
        manager.close_slot(slot)
        self._refresh()

    def _clear_secondary(self) -> None:
        manager = getattr(self.host, "pets", None)
        if manager is None:
            return
        manager.close_secondary()
        self._refresh()

    def dirty(self) -> bool:
        return self._initial != {
            "inherit": self.inherit_size.isChecked(),
            "scale": int(self.scale_spin.value()),
            "social": self.social_enabled.isChecked(),
        }

    def confirm_save(self) -> None:
        self._on_size_changed()
        self._on_social_changed()
        self._initial = self._snapshot()

    def discard_changes(self) -> None:
        for widget in (self.scale_slider, self.scale_spin):
            widget.blockSignals(True)
        self.scale_slider.setValue(self._initial["scale"])
        self.scale_spin.setValue(self._initial["scale"])
        for widget in (self.scale_slider, self.scale_spin):
            widget.blockSignals(False)
        self.inherit_size.blockSignals(True)
        self.inherit_size.setChecked(self._initial["inherit"])
        self.inherit_size.blockSignals(False)
        self.social_enabled.blockSignals(True)
        self.social_enabled.setChecked(self._initial["social"])
        self.social_enabled.blockSignals(False)
        for widget, key in (
            (self.cursor_chase_enabled, "cursor_chase"),
        ):
            widget.blockSignals(True)
            widget.setChecked(self._initial[key])
            widget.blockSignals(False)
        for widget, key in (
            (self.chase_min_spin, "chase_min"),
            (self.chase_max_spin, "chase_max"),
            (self.bicker_low_spin, "bicker_low"),
            (self.bicker_high_spin, "bicker_high"),
            (self.bicker_chase_spin, "bicker_chase"),
        ):
            widget.blockSignals(True)
            widget.setValue(self._initial[key])
            widget.blockSignals(False)
        self.config().set("spawn_inherit_size", self._initial["inherit"])
        self.config().set("spawn_scale", self._initial["scale"] / 100.0)
        self.config().set("pet_social_enabled", self._initial["social"])
        self.config().set("cursor_chase_enabled", self._initial["cursor_chase"])
        self.config().set("cursor_chase_min_interval", float(self._initial["chase_min"]))
        self.config().set("cursor_chase_max_interval", float(self._initial["chase_max"]))
        self.config().set("collision_low_bicker_prob", int(self._initial["bicker_low"]))
        self.config().set("collision_high_bicker_prob", int(self._initial["bicker_high"]))
        self.config().set("collision_chase_bicker_prob", int(self._initial["bicker_chase"]))
        social = getattr(getattr(self.host, "pets", None), "social", None)
        notify = getattr(social, "on_config_changed", None)
        if callable(notify):
            notify()
        self.changed.emit()

    # ------------------------------------------------------------ 角色素材包
    def _set_pack_status(self, text: str) -> None:
        self.pack_status.setText(str(text))

    def _import_sprite_pack(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "选择 aboutme-pets 单角色目录",
            str(Path.home()),
        )
        if folder:
            self._install_sprite_pack(Path(folder))

    def _install_sprite_pack(
        self,
        source: Path,
        *,
        mods_dir: Path | None = None,
        character_id: str | None = None,
        display_name: str | None = None,
        source_url: str = "",
        activate: bool = False,
    ) -> None:
        source = Path(source)
        try:
            manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
            raw_id = str(
                character_id
                or character_id_for(str(manifest.get("id") or source.name))
                or ""
            ).strip()
        except (OSError, ValueError):
            QMessageBox.warning(
                self,
                "导入角色包",
                "这个目录不像 aboutme-pets 角色包：缺少可读的 manifest.json。",
            )
            return
        if not raw_id:
            QMessageBox.warning(self, "导入角色包", "manifest.json 里的角色 id 不合法。")
            return
        resolved_name = (
            str(display_name or manifest.get("name") or raw_id).strip() or raw_id
        )
        target_mods_root = Path(mods_dir) if mods_dir is not None else (Path(self.host.root) / "mods")
        preview = url_install.PackagePreview(
            kind="sprite",
            package_id=f"character.{raw_id}",
            name=resolved_name,
            version=str(manifest.get("version") or "1.0.0"),
            mod_kind="content",
            source=source_url,
        )
        self.pack_progress.set_installing(
            f"正在生成角色包并安装到 {target_mods_root / preview.package_id}…"
        )
        ok, message = url_install.install_tree(
            source,
            root=Path(self.host.root),
            preview=preview,
            mods_dir=target_mods_root,
        )
        if not ok:
            self.pack_progress.fail(message)
            QMessageBox.warning(self, "导入角色包", message)
            self._set_pack_status(message)
            return
        target_dir = target_mods_root / preview.package_id
        self._last_character_id = raw_id
        self._last_pack_dir = str(target_dir)
        self.spawn_character_button.setEnabled(True)
        self.switch_pack_button.setEnabled(True)
        self.open_pack_dir_button.setEnabled(target_dir.exists())

        switched = False
        if activate:
            activator = getattr(self.host, "activate_installed_character", None)
            if callable(activator):
                switched = bool(activator(raw_id))
        if not switched:
            reload_mods = getattr(self.host, "reload_mods", None)
            if callable(reload_mods):
                reload_mods()
            refresh_chars = getattr(self.host, "refresh_character_names", None)
            if callable(refresh_chars):
                try:
                    refresh_chars(selected=raw_id if activate else None, advance_baseline=activate)
                except TypeError:
                    refresh_chars()
        final_msg = (
            f"{message}（已立即切换为当前角色，也可在「常规 → 角色」或右键「切换角色」里选择）"
            if switched
            else f"{message}。可在「常规 → 角色」或右键「切换角色」里选择；也可以点「切换为当前角色」或「用新角色生成子宠」。"
        )
        self.pack_progress.finish(final_msg)
        self._set_pack_status(final_msg)

    def _open_sprite_source(self) -> None:
        QDesktopServices.openUrl(QUrl("https://github.com/hunmer/aboutme-pets"))

    def _show_download_menu(self) -> None:
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        for folder, label in aboutme_repo.PACKS:
            action = menu.addAction(label)
            action.setToolTip(aboutme_repo.tree_url(folder))
            action.triggered.connect(
                lambda _checked=False, pid=folder: self._confirm_download(pid)
            )
        menu.exec(
            self.download_pack_button.mapToGlobal(
                self.download_pack_button.rect().bottomLeft()
            )
        )

    def _settings_dialog(self):
        parent = self.parentWidget()
        while parent is not None:
            if hasattr(parent, "commit_external_key"):
                return parent
            parent = parent.parentWidget()
        return None

    def _default_dlc_dir(self) -> Path:
        configured = str(self.config().get("dlc_install_dir") or "").strip()
        return dlc_installers.default_install_base_dir(
            Path(self.host.root),
            dlc_model.KIND_CHARACTER_PACK,
            dlc_install_dir=configured,
        )

    def _remember_dlc_dir(self, chosen: Path) -> None:
        value = str(Path(chosen))
        self.config().set("dlc_install_dir", value)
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

    def _confirm_download(self, pack_id: str) -> None:
        from ...net.aboutme_packs import pack_for

        curated = pack_for(pack_id)
        size = (
            sum(int(item.get("size") or 0) for item in curated.get("files") or [])
            if curated is not None
            else 0
        )
        label = aboutme_repo.pack_name(pack_id)
        font_size = int(self.config().get("ui_font_size") or 13)
        choice = prompt_dlc_install_location(
            self,
            title="选择角色包安装位置",
            item_name=label,
            kind_label="aboutme 角色包",
            default_dir=self._default_dlc_dir(),
            subdir=f"character.{pack_id}",
            size_bytes=size,
            license_note=(
                "许可：CC BY-NC-SA 4.0 / 禁止商用，二创须署名；只下载常用动作，不随安装包分发。\n"
                f"来源：{aboutme_repo.tree_url(pack_id)}"
            ),
            show_activate_option=True,
            default_activate=True,
            remember_label="将此目录设为 DLC 默认安装目录",
            font_size=font_size,
        )
        if not choice.accepted:
            return
        if choice.remember_default:
            self._remember_dlc_dir(choice.base_dir)
        self._start_download(
            pack_id,
            mods_dir=choice.base_dir,
            activate=choice.activate_after_install,
            use_tree=(curated is None),
        )

    def _start_download(
        self,
        pack_id: str,
        *,
        mods_dir: Path | None = None,
        activate: bool = True,
        use_tree: bool = False,
    ) -> None:
        if self._download_job is not None and self._download_job.isRunning():
            return
        dest = Path(self.host.root) / "downloads" / "aboutme" / pack_id
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        self._pending_pack_id = pack_id
        self._pending_pack_name = aboutme_repo.pack_name(pack_id)
        self._pending_mods_dir = Path(mods_dir) if mods_dir is not None else self._default_dlc_dir()
        self._pending_activate = bool(activate)
        self.download_pack_button.setEnabled(False)
        self.pack_progress.begin(0, show_connections=False)
        self.pack_progress.set_status(
            f"正在下载「{self._pending_pack_name}」→ 安装目标：{self._pending_mods_dir / f'character.{pack_id}'}"
        )
        self._set_pack_status(f"正在下载「{self._pending_pack_name}」…")
        policy, custom_prefix = read_mirror_config(self.config())
        job = _AboutmeDownloadJob(
            pack_id,
            dest,
            None,
            root=Path(self.host.root),
            mirror_policy=policy,
            custom_mirror_prefix=custom_prefix,
            use_tree=use_tree,
        )
        _ACTIVE_DOWNLOADS.add(job)
        job.finished.connect(lambda: _ACTIVE_DOWNLOADS.discard(job))
        job.finished.connect(job.deleteLater)
        job.progress.connect(self._on_download_progress)
        job.multi_progress.connect(self.pack_progress.update_multi_progress)
        job.phase.connect(self.pack_progress.set_installing)
        job.done.connect(self._on_download_done)
        self._download_job = job
        job.start()

    def _cancel_download(self) -> None:
        if self._download_job is not None:
            self._download_job.cancel()

    def _on_download_progress(self, done: int, total: int, label: str) -> None:
        if self._disposed:
            return
        total = max(1, int(total or 1))
        self._set_pack_status(
            f"下载 {label} · {done / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB"
        )

    def _on_download_done(self, ok: bool, message: str, path: str) -> None:
        if self._disposed:
            # 设置在下载途中被关掉：线程仍由 _ACTIVE_DOWNLOADS 持有，回调不许碰
            # 已销毁的页面（QMessageBox 的嵌套事件循环会触发 deleteLater 崩溃）。
            if path:
                url_install.discard(Path(path))
                shutil.rmtree(Path(path), ignore_errors=True)
            return
        self.download_pack_button.setEnabled(True)
        job = self._download_job
        self._download_job = None
        if job is not None:
            _ACTIVE_DOWNLOADS.discard(job)
        if not ok:
            self.pack_progress.fail(message)
            self._set_pack_status(message)
            if "取消" not in message:
                QMessageBox.warning(self, "下载角色包", message)
            return
        try:
            self._install_sprite_pack(
                Path(path),
                mods_dir=self._pending_mods_dir,
                character_id=self._pending_pack_id or None,
                display_name=self._pending_pack_name or None,
                source_url=(
                    aboutme_repo.tree_url(self._pending_pack_id)
                    if self._pending_pack_id
                    else ""
                ),
                activate=self._pending_activate,
            )
        finally:
            if path:
                url_install.discard(Path(path))
                shutil.rmtree(Path(path), ignore_errors=True)

    def _switch_last_character(self) -> None:
        if not self._last_character_id:
            return
        activator = getattr(self.host, "activate_installed_character", None)
        if callable(activator) and activator(self._last_character_id):
            self._set_pack_status(
                f"已切换当前角色为 {self._last_character_id}（位置：{self._last_pack_dir}）"
            )

    def _open_last_pack_dir(self) -> None:
        if self._last_pack_dir and Path(self._last_pack_dir).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._last_pack_dir))

    def _spawn_last_character(self) -> None:
        manager = getattr(self.host, "pets", None)
        if manager is None or not self._last_character_id:
            return
        window = manager.spawn(character_id=self._last_character_id)
        if window is None:
            self._set_pack_status("生成子宠失败：可能已达上限。")
            return
        config = getattr(window, "config", None)
        if config is not None:
            try:
                config.set("character", self._last_character_id)
                config.save()
            except OSError:
                pass
        self._refresh()
        self._set_pack_status(
            f"已生成子宠：{self._last_character_id}；下次启动会保留这个角色。"
        )

    def dispose(self) -> None:
        # 线程由 _ACTIVE_DOWNLOADS / _ACTIVE_SOCIAL_JOBS 持有；页面先走，信号自然断开。
        self._disposed = True
        if self._download_job is not None:
            cancel = getattr(self._download_job, "cancel", None)
            if callable(cancel):
                cancel()
        self._download_job = None
        if self._social_job is not None:
            self._social_job.cancel()
        self._social_job = None
        super().dispose()

    def keywords(self) -> list[str]:
        return [
            "多宠",
            "子宠",
            "生小肥鱼",
            "生成",
            "收回",
            "大小",
            "继承",
            "spawn",
            "pets",
            "multi",
            "互聊",
            "聊天",
            "神秘仪式",
            "聚众",
            "干饭",
            "敲桌",
            "预制台词",
            "批量生成",
            "WebP",
            "精灵表",
            "aboutme",
            "角色包",
            "下载",
            "来源",
            "仓库",
        ]
