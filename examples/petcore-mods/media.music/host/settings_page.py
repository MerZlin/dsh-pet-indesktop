"""音乐设置页：音乐信息、唱歌动画、歌词与四个播放器的路径（Qt 允许）。

改动实时写进 config（全局键），保存只负责落盘；取消/关闭时 ``discard_changes()``
把配置与控件一起回滚到打开设置时的快照（与其它扩展设置页同一口径）。

运行时只读配置，所以「歌词对齐」调出来的偏移是**本次运行**的会话状态；本页只显示
配置里的初值 ``music_lyric_offset_seconds``。
"""

from __future__ import annotations

import sys
import threading
import weakref
from pathlib import Path

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QWidget,
)

from petcore.ui.settings.base import SettingsPage, make_checkbox

from . import audio_sessions, diagnostics, now_playing, players, recognizer, sampling
from .worker_admission import try_start_worker
from .runtime import (
    CONTROL_BUSY,
    CONTROL_TIMEOUT,
    CONTROL_UNAVAILABLE,
    CONTROL_WORKER,
    DEFAULTS,
    control_message,
)

#: 「识别诊断」共用的一条有界 SMTC 读取线程。
#: 每次点击都新建 reader 的话，在媒体服务卡死的机器上每点一次就漏一条卡在 COM
#: 里的 daemon 线程（类文档只承诺"每次生命周期最多 1 条"）；共用一条就没有累积。
def _detect_reader() -> "now_playing.SmtcReader":
    return now_playing.detect_reader()


#: 「识别诊断」给音频会话 / 窗口枚举两源的单次预算（秒）。音频会话里有 5 处同步
#: COM 调用，卡住时用户最多等这么久就能看到"哪个源超时"，而不是永久停在
#: 「正在采样…」（那一版的唯一恢复办法是重建设置页）。
_DETECT_SOURCE_TIMEOUT = 8.0


def _diagnostics_text(sample, *, allowed, title_format: str, label: str) -> str:
    """一次采样 → 完整诊断文本；渲染本身出意外也不许吞掉三个来源的章节。

    用户报障时贴的就是这段文本：把整段替换成一句"采样失败"等于把排障线索全丢了。
    """
    header = f"输出设备：{label}\n"
    try:
        decision = recognizer.decide(
            sample,
            allowed_ids=allowed,
            title_format=title_format,
        )
        return header + diagnostics.render(sample, decision)
    except Exception:
        return header + (
            "SMTC：本节不可用（判定/渲染出错）\n"
            "音频会话：本节不可用（判定/渲染出错）\n"
            "播放器窗口标题：本节不可用（判定/渲染出错）\n"
            "\n判定：读取失败（保留上一次状态） · 来源=无\n"
            "理由：\n  · 采样中断：诊断渲染时出了意外，请稍后重试。"
        )


class MusicPage(SettingsPage):
    title = "音乐"
    detect_done = Signal(str)
    diagnose_done = Signal(str)
    transport_done = Signal(int, str)
    #: 采样线程的 ``finally`` 一定发它：按钮的启用/禁用只能在 GUI 线程碰，后台线程
    #: 通过这条排队信号收回按钮，任何退出路径都不会把「检测当前播放」永久 disable。
    detect_finished = Signal()
    #: 设备枚举在短命线程里跑，结果用 Qt 排队信号回 GUI（不跨线程碰控件）。
    devices_loaded = Signal(object)

    def __init__(self, host, parent=None):
        super().__init__(host, parent)
        self._control_generation = CONTROL_WORKER.generation
        config = self.config()
        self.group_heading("音乐")

        # -------------------------------------------------------- 音乐信息
        card = self.section("播放与唱歌", level=3)
        self.enabled = make_checkbox(self)
        self.enabled.setChecked(bool(config.get("music_enabled", DEFAULTS["music_enabled"])))
        self.enabled.toggled.connect(lambda _checked=False: self._write("music_enabled", self.enabled.isChecked()))
        card.add_row(
            "启用音乐",
            self.enabled,
            {"linux": "通过桌面 MPRIS 读取曲目，请先在支持 MPRIS 的播放器中播放。",
             "darwin": "支持音乐和 Spotify。首次控制时请在系统设置 → 隐私与安全性 → 自动化中允许访问。"}.get(
                sys.platform, "读取系统当前播放的曲目（SMTC）；关闭后不轮询、不发任何请求。"),
        )

        self.sing = make_checkbox(self)
        self.sing.setChecked(bool(config.get("music_sing_enabled", DEFAULTS["music_sing_enabled"])))
        self.sing.toggled.connect(
            lambda _checked=False: self._write("music_sing_enabled", self.sing.isChecked())
        )
        card.add_row(
            "唱歌动画",
            self.sing,
            "播放音乐时循环播放「悠闲哼歌」；纯音乐不唱。",
        )

        self.buddy_wine = make_checkbox(self)
        self.buddy_wine.setChecked(
            bool(config.get("music_buddy_wine_mode", DEFAULTS["music_buddy_wine_mode"]))
        )
        self.buddy_wine.toggled.connect(
            lambda _checked=False: self._write(
                "music_buddy_wine_mode", self.buddy_wine.isChecked()
            )
        )
        card.add_row(
            "朋友的酒模式",
            self.buddy_wine,
            "识别到音乐时按下面的节奏压缩回弹；暂停或停止播放即停。",
        )

        self.buddy_wine_bpm = QSpinBox(self)
        self.buddy_wine_bpm.setRange(60, 200)
        self.buddy_wine_bpm.setSuffix(" BPM")
        self.buddy_wine_bpm.setValue(
            int(
                float(
                    config.get(
                        "music_buddy_wine_bpm", DEFAULTS["music_buddy_wine_bpm"]
                    )
                )
            )
        )
        self.buddy_wine_bpm.valueChanged.connect(
            lambda value: self._write("music_buddy_wine_bpm", int(value))
        )
        card.add_row(
            "弹跳节奏",
            self.buddy_wine_bpm,
            "土味 DJ 常见 128–140 BPM；默认 132（约 0.45 秒一次）。",
        )

        self.grace = QSpinBox(self)
        self.grace.setRange(0, 120)
        self.grace.setSuffix(" 秒")
        self.grace.setValue(int(float(config.get("music_sing_grace_seconds", DEFAULTS["music_sing_grace_seconds"]))))
        self.grace.valueChanged.connect(
            lambda value: self._write("music_sing_grace_seconds", int(value))
        )
        card.add_row(
            "停止后保持",
            self.grace,
            "没声音（切歌抖动、播放器被关掉）超过这个时间才停止唱歌动画；暂停会立即停唱，歌与歌之间的空隙不会打断。",
        )

        # -------------------------------------------------------- 识别诊断
        diagnose_card = self.section("识别诊断", level=3)
        buttons = QWidget(self)
        button_layout = QHBoxLayout(buttons)
        button_layout.setContentsMargins(0, 0, 0, 0)
        button_layout.setSpacing(8)
        self.detect_button = QPushButton("检测当前播放", buttons)
        self.detect_button.clicked.connect(self._detect)
        self.copy_button = QPushButton("复制诊断", buttons)
        self.copy_button.clicked.connect(self._copy_diagnostics)
        self.copy_button.setEnabled(False)
        button_layout.addWidget(self.detect_button)
        button_layout.addWidget(self.copy_button)
        button_layout.addStretch(1)
        diagnose_card.add_row(
            "识别诊断",
            buttons,
            "只在你点它时采一次：系统媒体会话、音频会话、播放器窗口标题各看到了什么，"
            "以及最终判定为什么这么下。不联网、不录音。",
            expand=True,
        )

        self.detect_status = QLabel("", self)
        self.detect_status.setObjectName("settingHint")
        self.detect_status.setWordWrap(True)
        diagnose_card.add_row("检测结果", self.detect_status, "", expand=True)

        self.diagnose_view = QPlainTextEdit(self)
        self.diagnose_view.setReadOnly(True)
        self.diagnose_view.setObjectName("musicDiagnostics")
        self.diagnose_view.setMinimumHeight(150)
        self.diagnose_view.setPlaceholderText("点「检测当前播放」后，这里会列出三个来源的采样与判定。")
        diagnose_card.add_row("详细诊断", self.diagnose_view, "", expand=True)

        # -------------------------------------------------------- 歌词
        lyric_card = self.section("歌词显示", level=3)
        self.lyric = make_checkbox(self)
        self.lyric.setChecked(bool(config.get("music_lyric_enabled", DEFAULTS["music_lyric_enabled"])))
        self.lyric.toggled.connect(
            lambda _checked=False: self._write("music_lyric_enabled", self.lyric.isChecked())
        )
        lyric_card.add_row(
            "显示歌词",
            self.lyric,
            "每首歌在后台取一次歌词，之后按播放位置更新气泡；失败不重试。",
        )

        self.lead = QDoubleSpinBox(self)
        self.lead.setRange(-2.0, 3.0)
        self.lead.setDecimals(1)
        self.lead.setSingleStep(0.1)
        self.lead.setSuffix(" 秒")
        self.lead.setValue(float(config.get("music_lyric_lead_seconds", DEFAULTS["music_lyric_lead_seconds"])))
        self.lead.valueChanged.connect(
            lambda value: self._write("music_lyric_lead_seconds", round(float(value), 1))
        )
        lyric_card.add_row(
            "歌词提前量",
            self.lead,
            "正数让歌词提前出现（人耳对「歌词晚了」更敏感）。",
        )

        self.cache = QSpinBox(self)
        self.cache.setRange(10, 2000)
        self.cache.setSingleStep(10)
        self.cache.setSuffix(" 首")
        self.cache.setValue(int(float(config.get("music_lyric_cache_limit", DEFAULTS["music_lyric_cache_limit"]))))
        self.cache.valueChanged.connect(
            lambda value: self._write("music_lyric_cache_limit", int(value))
        )
        lyric_card.add_row(
            "歌词缓存上限",
            self.cache,
            "超出后按写入时间淘汰最旧的；缓存里只有歌词文本。",
        )

        self.offset_value = float(
            config.get("music_lyric_offset_seconds", DEFAULTS["music_lyric_offset_seconds"]) or 0.0
        )
        self.offset_label = QLabel(f"{self.offset_value:+.1f} 秒", self)
        self.offset_label.setObjectName("settingHint")
        lyric_card.add_row(
            "歌词偏移",
            self.offset_label,
            "右键菜单「音乐 → 歌词对齐」每次 +0.5 秒（本次运行有效）；这里是配置里的初值。",
        )

        self.browser = make_checkbox(self)
        self.browser.setChecked(
            bool(config.get("music_browser_media_enabled", DEFAULTS["music_browser_media_enabled"]))
        )
        self.browser.toggled.connect(
            lambda _checked=False: self._write("music_browser_media_enabled", self.browser.isChecked())
        )
        lyric_card.add_row(
            "浏览器媒体会话",
            self.browser,
            "浏览器会把网页视频也报成音乐；默认不参与歌词与唱歌。",
        )

        # -------------------------------------------------------- 识别范围
        filter_card = self.section("识别范围", level=3)
        self.filter_enabled = make_checkbox(self)
        self.filter_enabled.setChecked(
            bool(config.get("music_filter_enabled", DEFAULTS["music_filter_enabled"]))
        )
        self.filter_enabled.toggled.connect(
            lambda _checked=False: self._write(
                "music_filter_enabled", self.filter_enabled.isChecked()
            )
        )
        filter_card.add_row(
            "只识别指定播放器",
            self.filter_enabled,
            "开启后只认下面填了路径的播放器（以及下面的额外识别名）；"
            "其它播放器即使正在播也不会唱歌/出歌词。",
        )

        self.filter_extra = QLineEdit(
            str(config.get("music_filter_extra_ids", DEFAULTS["music_filter_extra_ids"]) or ""),
            self,
        )
        self.filter_extra.setPlaceholderText("多个用逗号分隔，例如：汽水音乐")
        self.filter_extra.editingFinished.connect(
            lambda: self._write(
                "music_filter_extra_ids", self.filter_extra.text().strip()
            )
        )
        filter_card.add_row(
            "额外识别名",
            self.filter_extra,
            "播放器上报的系统识别名不一定等于 exe 名；「检测当前播放」会显示识别名。",
            expand=True,
        )

        self.title_format = QLineEdit(
            str(config.get("music_title_format", DEFAULTS["music_title_format"]) or ""),
            self,
        )
        self.title_format.setPlaceholderText("留空 = 自动（不猜谁在前面）")
        self.title_format.setMaxLength(120)
        self.title_format.editingFinished.connect(
            lambda: self._write("music_title_format", self.title_format.text().strip())
        )
        filter_card.add_row(
            "播放器标题格式（高级）",
            self.title_format,
            "只有「不注册系统媒体、只能读窗口标题」的播放器（如 foobar2000）用得到。"
            "通常留空；对不上时把播放器「窗口标题」设置里那串格式表达式原样贴进来，"
            "例如 %artist% - %title%。",
            expand=True,
        )

        # -------------------------------------------------------- 输出设备
        device_card = self.section("音频输出设备", level=3)
        device_row = QWidget(self)
        device_layout = QHBoxLayout(device_row)
        device_layout.setContentsMargins(0, 0, 0, 0)
        device_layout.setSpacing(8)
        self.audio_device = QComboBox(device_row)
        self.audio_device.setMinimumWidth(220)
        current_device = str(config.get("music_audio_device", "") or "").strip()
        current_name = str(config.get("music_audio_device_name", "") or "").strip()
        self.audio_device.addItem("跟随系统默认", "")
        if current_device:
            self.audio_device.addItem(current_name or current_device, current_device)
            self.audio_device.setCurrentIndex(1)
        self.audio_device.currentIndexChanged.connect(self._on_audio_device_changed)
        device_layout.addWidget(self.audio_device, 1)
        self.audio_refresh = QPushButton("刷新设备", device_row)
        self.audio_refresh.clicked.connect(self._load_audio_devices)
        device_layout.addWidget(self.audio_refresh)
        device_card.add_row(
            "识别用的输出设备",
            device_row,
            "默认跟随系统默认设备；插拔耳机后会自动切换。手动选设备后，"
            "设备被拔掉会回退默认并记一条诊断。只影响「谁在出声」的判定。",
            expand=True,
        )
        self.audio_device_status = QLabel("", self)
        self.audio_device_status.setObjectName("settingHint")
        self.audio_device_status.setWordWrap(True)
        device_card.add_row("设备状态", self.audio_device_status, "", expand=True)
        self.devices_loaded.connect(self._apply_audio_devices)
        self._load_audio_devices()

        # -------------------------------------------------------- 切歌
        transport_card = self.section("切歌与播放控制", level=3)
        buttons = QWidget(self)
        button_layout = QHBoxLayout(buttons)
        button_layout.setContentsMargins(0, 0, 0, 0)
        button_layout.setSpacing(8)
        for label, action in (
            ("播放 / 暂停", "pause"),
            ("上一首", "prev"),
            ("下一首", "next"),
            ("停止", "stop"),
        ):
            button = QPushButton(label, buttons)
            button.clicked.connect(
                lambda _checked=False, command=action: self._transport(command)
            )
            button_layout.addWidget(button)
        button_layout.addStretch(1)
        transport_card.add_row(
            "播放控制",
            buttons,
            "与右键菜单的「音乐」命令是同一套实现；结果会以气泡提示。",
            expand=True,
        )

        # -------------------------------------------------------- 播放器
        player_card = self.section("播放器", level=3)
        self.player = QComboBox(self)
        self.player.setMinimumWidth(180)
        self.player.addItem("（不指定）", "")
        for key in players.player_keys():
            self.player.addItem(players.player_label(key), key)
        index = self.player.findData(str(config.get("music_player", DEFAULTS["music_player"]) or ""))
        self.player.setCurrentIndex(index if index >= 0 else 0)
        self.player.currentIndexChanged.connect(
            lambda _index=0: self._write("music_player", str(self.player.currentData() or ""))
        )
        player_card.add_row(
            "默认播放器",
            self.player,
            "多个会话同时播放时优先跟随它；留空则跟随正在播放的那个。",
        )

        self.path_edits: dict[str, QLineEdit] = {}
        configured = config.get("music_player_paths", DEFAULTS["music_player_paths"])
        configured = configured if isinstance(configured, dict) else {}
        for key in players.player_keys():
            player_card.add_row(
                f"{players.player_label(key)}路径",
                self._path_row(key, str(configured.get(key) or "")),
                "留空 = 不启动；菜单「打开 …」只用这里配置的路径，不扫盘。",
                expand=True,
            )

        self.add_note(
            ("系统媒体会话提供曲目信息，音频会话和窗口标题用于辅助判断。" if sys.platform == "win32" else
             "仅使用播放器提供的曲目信息。无法提供曲目或进度时，跟唱和歌词同步会受限。")
            + "全程不录音、不做听声识曲。"
            "隐私与网络：歌词只从公开接口取文本（网易云 / 酷狗 / lrclib，单次预算 8 秒、"
            "响应上限 2 MB），不下载音频、不记录收听历史；同一首要失败冷却后才会重试。"
        )

        self.detect_done.connect(self._on_detect_done)
        self.diagnose_done.connect(self._on_diagnose_done)
        self.detect_finished.connect(self._on_detect_finished)
        self._control_seq = 0
        self._control_timer = QTimer(self)
        self._control_timer.setSingleShot(True)
        self._control_timer.timeout.connect(lambda: self._on_transport_done(CONTROL_TIMEOUT))
        self.transport_done.connect(self._finish_control)
        self._initial = self._snapshot()

    # ---------------------------------------------------------------- 配置

    def config(self):
        return self.host.config

    def _write(self, key: str, value) -> None:
        self.config().set(key, value)
        self.changed.emit()

    def _load_audio_devices(self) -> None:
        """设备枚举走短命线程：COM 首次 Activate 会让 GUI 卡住几十毫秒。"""
        if getattr(self, "_audio_loading", False):
            return
        self._audio_loading = True
        self.audio_device_status.setText("正在读取输出设备…")
        self.audio_refresh.setEnabled(False)

        def work() -> None:
            try:
                devices = audio_sessions.list_endpoints()
            except Exception:
                devices = ()
            try:
                self.devices_loaded.emit(devices)
            except RuntimeError:
                # 页面在读取期间被销毁。
                pass

        try:
            thread = try_start_worker(
                f"{__package__}:music-audio-device-list", work, name="music-audio-device-list"
            )
        except RuntimeError:
            thread = None
        if thread is None:
            self._apply_audio_devices(())

    def _apply_audio_devices(self, devices) -> None:
        self._audio_loading = False
        self.audio_refresh.setEnabled(True)
        current = str(self.audio_device.currentData() or self.config().get(
            "music_audio_device", ""
        ) or "").strip()
        self.audio_device.blockSignals(True)
        self.audio_device.clear()
        self.audio_device.addItem("跟随系统默认", "")
        seen: set[str] = set()
        for device_id, name in tuple(devices or ()):
            device_id = str(device_id or "").strip()
            if not device_id or device_id in seen:
                continue
            seen.add(device_id)
            self.audio_device.addItem(str(name or device_id), device_id)
        if current and current not in seen:
            saved_name = str(
                self.config().get("music_audio_device_name", "") or ""
            ).strip()
            self.audio_device.addItem(saved_name or current, current)
        index = self.audio_device.findData(current)
        self.audio_device.setCurrentIndex(index if index >= 0 else 0)
        self.audio_device.blockSignals(False)
        if devices:
            self.audio_device_status.setText(f"读到 {len(seen)} 个输出设备。")
        else:
            self.audio_device_status.setText(
                "没有读到输出设备（音频服务未启动或本平台不支持）；当前按系统默认采样。"
            )

    def _on_audio_device_changed(self, _index: int) -> None:
        device_id = str(self.audio_device.currentData() or "").strip()
        name = str(self.audio_device.currentText() or "").strip()
        if not device_id:
            name = ""
        self._write("music_audio_device", device_id)
        self._write("music_audio_device_name", name)

    def _paths(self) -> dict[str, str]:
        raw = self.config().get("music_player_paths", {})
        return dict(raw) if isinstance(raw, dict) else {}

    def _snapshot(self) -> dict:
        """当前控件状态（取消时按它整组回滚）。

        用字典而不是位置元组：元组一旦插字段，``confirm_save`` / ``discard_changes``
        里的下标就会静默错位（这一页已经被插过好几轮键）。
        """
        return {
            "music_enabled": bool(self.enabled.isChecked()),
            "music_sing_enabled": bool(self.sing.isChecked()),
            "music_buddy_wine_mode": bool(self.buddy_wine.isChecked()),
            "music_buddy_wine_bpm": int(self.buddy_wine_bpm.value()),
            "music_sing_grace_seconds": int(self.grace.value()),
            "music_lyric_enabled": bool(self.lyric.isChecked()),
            "music_lyric_lead_seconds": round(float(self.lead.value()), 1),
            "music_lyric_cache_limit": int(self.cache.value()),
            "music_browser_media_enabled": bool(self.browser.isChecked()),
            "music_player": str(self.player.currentData() or ""),
            "music_player_paths": {
                key: edit.text().strip()
                for key, edit in self.path_edits.items()
                if edit.text().strip()
            },
            "music_filter_enabled": bool(self.filter_enabled.isChecked()),
            "music_filter_extra_ids": str(self.filter_extra.text().strip()),
            "music_title_format": str(self.title_format.text().strip()),
            "music_audio_device": str(self.audio_device.currentData() or ""),
            "music_audio_device_name": (
                ""
                if not str(self.audio_device.currentData() or "")
                else str(self.audio_device.currentText() or "")
            ),
        }

    def dirty(self) -> bool:
        return self._snapshot() != self._initial

    def confirm_save(self) -> None:
        config = self.config()
        for key, value in self._snapshot().items():
            config.set(key, value)
        self._initial = self._snapshot()

    def discard_changes(self) -> None:
        values = self._initial
        config = self.config()
        for key, value in values.items():
            config.set(key, value)

        for widget, key in (
            (self.enabled, "music_enabled"),
            (self.sing, "music_sing_enabled"),
            (self.buddy_wine, "music_buddy_wine_mode"),
            (self.lyric, "music_lyric_enabled"),
            (self.browser, "music_browser_media_enabled"),
            (self.filter_enabled, "music_filter_enabled"),
        ):
            widget.blockSignals(True)
            widget.setChecked(bool(values.get(key)))
            widget.blockSignals(False)
        for widget, key in (
            (self.grace, "music_sing_grace_seconds"),
            (self.buddy_wine_bpm, "music_buddy_wine_bpm"),
            (self.cache, "music_lyric_cache_limit"),
        ):
            widget.blockSignals(True)
            widget.setValue(int(values.get(key) or 0))
            widget.blockSignals(False)
        self.lead.blockSignals(True)
        self.lead.setValue(float(values.get("music_lyric_lead_seconds") or 0.0))
        self.lead.blockSignals(False)
        self.player.blockSignals(True)
        index = self.player.findData(str(values.get("music_player") or ""))
        self.player.setCurrentIndex(index if index >= 0 else 0)
        self.player.blockSignals(False)
        self.audio_device.blockSignals(True)
        index = self.audio_device.findData(
            str(values.get("music_audio_device") or "")
        )
        self.audio_device.setCurrentIndex(index if index >= 0 else 0)
        self.audio_device.blockSignals(False)
        paths = values.get("music_player_paths") or {}
        for key, edit in self.path_edits.items():
            edit.blockSignals(True)
            edit.setText(str(paths.get(key) or ""))
            edit.blockSignals(False)
        for edit, key in (
            (self.filter_extra, "music_filter_extra_ids"),
            (self.title_format, "music_title_format"),
        ):
            edit.blockSignals(True)
            edit.setText(str(values.get(key) or ""))
            edit.blockSignals(False)
        self.detect_status.setText("")
        self.diagnose_view.clear()
        self.copy_button.setEnabled(False)
        self.changed.emit()

    def keywords(self) -> list[str]:
        return [
            "音乐",
            "播放",
            "暂停",
            "上一首",
            "下一首",
            "歌词",
            "唱歌",
            "朋友的酒",
            "BPM",
            "弹跳频率",
            "Q弹",
            "压缩",
            "回弹",
            "识别",
            "切歌",
            "播放控制",
            "网易云",
            "QQ音乐",
            "酷狗",
            "汽水",
            "诊断",
            "识别诊断",
            "窗口标题",
            "foobar",
            "aimp",
            "音频会话",
            "音频输出",
            "输出设备",
            "耳机",
            "扬声器",
            "music",
            "lyric",
        ]

    # ---------------------------------------------------------------- 控件

    def _path_row(self, key: str, value: str) -> QWidget:
        row = QWidget(self)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        edit = QLineEdit(value, row)
        edit.setPlaceholderText(f"{players.player_exe(key)} 的完整路径")
        edit.setMinimumWidth(260)
        edit.editingFinished.connect(lambda key=key: self._on_path_changed(key))
        browse = QPushButton("浏览…", row)
        browse.clicked.connect(lambda _checked=False, key=key: self._browse(key))
        layout.addWidget(edit, 1)
        layout.addWidget(browse)
        self.path_edits[key] = edit
        return row

    def _on_path_changed(self, key: str) -> None:
        edit = self.path_edits.get(key)
        if edit is None:
            return
        text = edit.text().strip()
        paths = self._paths()
        if text:
            paths[key] = text
        else:
            paths.pop(key, None)
        self._write("music_player_paths", paths)

    def _browse(self, key: str) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self,
            f"选择{players.player_label(key)}的程序",
            str(Path.home()),
            "程序 (*.exe);;所有文件 (*)",
        )
        if not path:
            return
        edit = self.path_edits.get(key)
        if edit is not None:
            edit.setText(path)
        self._on_path_changed(key)

    def _allowed_ids_from_ui(self) -> frozenset[str]:
        """按当前控件状态算识别范围；开关关着就是空集合（不过滤）。"""
        if not self.filter_enabled.isChecked():
            return frozenset()
        paths = {
            key: edit.text().strip()
            for key, edit in self.path_edits.items()
            if edit.text().strip()
        }
        return now_playing.allowed_app_ids(
            paths, extras=self.filter_extra.text().strip()
        )

    def _detect(self) -> None:
        """采一次三源并渲染诊断（后台线程；结果经信号回 GUI 线程）。"""
        self.detect_button.setEnabled(False)
        self.copy_button.setEnabled(False)
        self.detect_status.setText("正在采样：系统媒体会话 / 音频会话 / 播放器窗口标题…")
        browser_media = bool(self.browser.isChecked())
        allowed = self._allowed_ids_from_ui()
        targets = players.recognition_targets(self._paths(), self.filter_extra.text().strip())
        title_format = self.title_format.text().strip()
        device_id = str(self.config().get("music_audio_device", "") or "").strip()
        device_name = str(
            self.config().get("music_audio_device_name", "") or ""
        ).strip()
        label = "跟随系统默认" if not device_id else (device_name or device_id)

        def work() -> None:
            # SMTC 走有界读取线程：系统媒体服务卡死时，诊断按钮不许永远转圈。
            # reader 是本模块共用的（一次性线程里新建会在卡死机器上累积泄漏）。
            reader = _detect_reader()
            # 用户显式点检测 = 一次显式重试：清掉「已停止重试」的降级状态，否则
            # 两次卡死退役后这里永远只会读到一句"已停止重试"。
            try:
                reader.reset()
            except Exception:
                pass
            try:
                try:
                    sample = sampling.collect(
                        browser_media_enabled=browser_media,
                        allowed_ids=allowed or None,
                        targets=targets,
                        smtc=reader.read,
                        # 诊断必须看用户手选的那台设备，不能退回无参默认端点。
                        audio=lambda: audio_sessions.snapshot(device_id),
                        # 音频会话（5 处同步 COM）与窗口枚举都必须有界：它们一卡，
                        # 整次采集就再也不返回，用户只能看到"正在采样…"。
                        source_timeout=_DETECT_SOURCE_TIMEOUT,
                    )
                except Exception:
                    # 采样编排本身出意外：退化成"这一拍没读到"，三节照常渲染。
                    sample = sampling.Sample(
                        smtc_error=True,
                        smtc_reason="采样中断：读取某一层时出了意外，请稍后重试。",
                    )
                text = _diagnostics_text(
                    sample,
                    allowed=allowed,
                    title_format=title_format,
                    label=label,
                )
            finally:
                # 音频会话读取跑在 sampling 的常驻线程上（COM 线程亲和），这里只
                # 清本线程可能残留的状态；配对收尾仍是 cheap 且幂等的。
                audio_sessions.close()
                # 按钮只能在 GUI 线程碰：用排队信号收回（任何路径都必须恢复）。
                try:
                    self.detect_finished.emit()
                except RuntimeError:
                    # 设置窗口在采样期间被销毁：信号对象已失效，丢弃结果即可。
                    return
            try:
                self.diagnose_done.emit(text)
            except RuntimeError:
                pass

        threading.Thread(target=work, name="music-detect", daemon=True).start()

    def _on_detect_finished(self) -> None:
        """采样线程收尾：把「检测当前播放」与「复制诊断」恢复可用。

        以前只靠 ``diagnose_done`` 恢复：采样线程在发结果之前异常退出，按钮就永久
        disabled，用户唯一的恢复办法是重建设置页。
        """
        self.detect_button.setEnabled(True)
        self.copy_button.setEnabled(bool(self.diagnose_view.toPlainText().strip()))

    def _on_diagnose_done(self, text: str) -> None:
        self.diagnose_view.setPlainText(text)
        self.copy_button.setEnabled(bool(text.strip()))
        self.detect_button.setEnabled(True)
        self._on_detect_done(self._summary_line(text))

    def _summary_line(self, text: str) -> str:
        for line in str(text or "").splitlines():
            if line.startswith("判定："):
                return line[len("判定：") :]
        for line in str(text or "").splitlines():
            if line.strip():
                return line.strip()
        return "没有采样结果。"

    def _copy_diagnostics(self) -> None:
        text = self.diagnose_view.toPlainText().strip()
        if not text:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)
        self.detect_status.setText("诊断已复制到剪贴板。")

    def _on_detect_done(self, text: str) -> None:
        self.detect_status.setText(text)
        self.detect_button.setEnabled(True)

    def dispose(self) -> None:
        self._control_generation = -1
        self._control_timer.stop()
        super().dispose()

    def _transport(self, action: str) -> None:
        if self._control_generation != CONTROL_WORKER.generation:
            return
        if self._control_timer.isActive():
            self._on_transport_done(CONTROL_BUSY)
            return
        allowed = self._allowed_ids_from_ui()
        self._control_seq += 1
        seq = self._control_seq
        page_ref = weakref.ref(self)

        def post(text: str) -> None:
            page = page_ref()
            if page is None:
                return
            try:
                page.transport_done.emit(seq, text)
            except RuntimeError:
                pass  # Qt 已经销毁了设置页。

        try:
            accepted = CONTROL_WORKER.submit(
                lambda: control_message(now_playing.transport, action, allowed_ids=allowed or None),
                post,
                generation=self._control_generation,
            )
        except Exception:
            self._on_transport_done(CONTROL_UNAVAILABLE)
            return
        if accepted:
            self._control_timer.start(int(now_playing.CALL_TIMEOUT * 1000))
        else:
            self._on_transport_done(CONTROL_BUSY)

    def _finish_control(self, seq: int, text: str) -> None:
        if seq == self._control_seq and self._control_timer.isActive():
            self._control_timer.stop()
            self._on_transport_done(text)

    def _on_transport_done(self, text: str) -> None:
        if self._control_generation != CONTROL_WORKER.generation:
            return
        self.detect_status.setText(text)
        port_factory = getattr(self.host, "presentation_port", None)
        if not callable(port_factory):
            return
        try:
            port_factory().say(text, force=True)
        except Exception:
            return
