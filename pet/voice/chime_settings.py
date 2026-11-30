# -*- coding: utf-8 -*-
"""语音报时设置页（现代设置对话框侧栏页）。

配置键（config.py 顶层平铺键）：
    voice_chime_enabled / voice_chime_schedule / voice_chime_custom_times /
    voice_chime_volume / voice_chime_show_bubble / voice_chime_show_quote /
    voice_chime_custom_quotes_zh / voice_chime_custom_quotes_en /
    voice_chime_tts_backend / voice_chime_tts_fallback
    + 各合成后端的字段键（见 ``pet/tts/*.py`` 的 ``fields[].key``）

**合成后端是 provider 驱动的**：本页不写死任何后端——「语音引擎」下拉与每个后端的
参数行都由 ``pet/tts`` 注册表里的 ``TtsProvider.fields`` 生成（控件类型、标题、提示、
依赖隐藏全在 provider 里声明）。接入新 TTS 只需新增 provider 模块，本文件不用改。

**参数区按后端折叠**（2026-10-13 整理）：当前后端的字段平铺在最上面，其余后端各占一个
可展开的折叠头（标题＝后端短名＋「（未启用）」，默认收起）。行序与显隐的编排在
``pet/voice/chime_tts_panel.py``——它在「语音」域把行搬进平卡之后仍然成立（详见该模块文档）。

密码类字段（``kind="secret"``）单独进「要你自己去拿的凭据」组：值只写系统钥匙串
（``pet/tts_secrets`` → 共用 SecretStore），**不落 config.json**；行提示区分「已保存 / 还没设置 /
仅本进程内存 / 无法读取状态」，存放位置由组标题那句统一交代。钥匙串写失败时
除了行状态还要弹一次提示：设置页默认跑在独立进程里，进程内存兜底对主程序（真正
合成的那个进程）等于没存，不许说成「已保存」或「本次运行有效」。

自含 QWidget 页，
提供 apply_to_config，
由 modern_settings_dialog.py 注册为侧边栏「语音」总域下的「语音报时」分组并参与
_write_config 保存。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import tts, tts_secrets
from ..modern_settings_dialog import (
    BrowserSpinBox,
    SettingRow,
    SettingsSection,
    ToggleSwitch,
)
from ..settings_widgets import ModernSelect
from .chime import (
    DEFAULT_BACKEND,
    DEFAULT_SHOW_BUBBLE,
    DEFAULT_SHOW_QUOTE,
    DEFAULT_TTS_FALLBACK,
    DEFAULT_VOLUME,
    SCHEDULE_KEYS,
    SCHEDULE_LABELS,
    clean_backend,
    clean_flag,
    clean_schedule,
    clean_volume,
)
from .chime_tts_panel import (
    CREDENTIAL_HINT,
    CREDENTIAL_TITLE,
    TtsBackendPanel,
    notice_row,
)

# 设置窗构造期是否把「凭据状态」的读取推迟到窗口显示之后。
#
# 读状态走 ``tts_secrets.get`` → 惰性 ``import keyring``（Windows 上连带
# win32ctypes）；本模块构造期读它 = 每次开窗先等这段导入，而这几行提示只是
# 「已保存 / 还没设置」的展示细节，晚一拍补齐没有任何功能影响。
# :func:`build_deferred_page` 打开这个开关造页，对话框 ``showEvent`` 里调
# :meth:`VoiceChimeSettingsPage.refresh_secrets_after_show` 补读；
# 直接 ``VoiceChimeSettingsPage(...)``（测试、其它入口）默认 False，
# 行为与改动前逐位一致。
_DEFER_SECRET_HINTS = False


def set_defer_secret_hints(defer: bool) -> None:
    """打开/关闭构造期的凭据状态延迟读取（见 ``_DEFER_SECRET_HINTS``）。"""
    global _DEFER_SECRET_HINTS
    _DEFER_SECRET_HINTS = bool(defer)


def build_deferred_page(config, parent: QWidget | None = None) -> "VoiceChimeSettingsPage":
    """构造语音报时设置页，并把凭据状态读取推迟到窗口显示之后。

    只给设置对话框构造期用（它拿到窗口后会在 ``showEvent`` 里补读）；单独构造
    本页的地方仍走 ``VoiceChimeSettingsPage(...)``，构造完行里立刻有状态。
    """
    set_defer_secret_hints(True)
    try:
        return VoiceChimeSettingsPage(config, parent)
    finally:
        set_defer_secret_hints(False)


class VoiceChimeSettingsPage(QWidget):
    """自含语音报时设置页（后端参数行由 provider 声明生成）。"""

    # 用户点击「试听」时发出（payload: 当前试听文案，空串表示按当前时间组装）
    preview_requested = Signal(str)

    def __init__(self, config, parent: QWidget | None = None):
        super().__init__(parent)
        self.config = config
        # 凭据状态要读系统钥匙串（惰性 import keyring，Windows 上连带
        # win32ctypes）。设置窗构造期可以先不读、等窗口显示后再补
        # （对话框用 build_deferred_page + refresh_secrets_after_show 走这条路）；
        # 单独构造本页时默认就是改动前的行为：构造完行里立刻有状态。
        self._secret_hints_ready = not _DEFER_SECRET_HINTS

        # 字段控件/行：按 (provider_id, 字段名) 与配置键索引，供显隐与读写使用
        self._field_widgets: dict[str, QWidget] = {}
        self._secret_edits: dict[str, QLineEdit] = {}
        self._field_rows: dict[tuple[str, str], SettingRow] = {}
        self._secret_cleared: set[str] = set()

        # ---- 基础设置 ----
        self.enabled_check = ToggleSwitch(self)
        self.enabled_check.setChecked(bool(self.config.get("voice_chime_enabled", False)))

        # ---- 调度 ----
        self.schedule_select = ModernSelect(self, width=170)
        for key in SCHEDULE_KEYS:
            self.schedule_select.addItem(SCHEDULE_LABELS[key], key)
        self.schedule_select.setCurrentData(clean_schedule(self.config.get("voice_chime_schedule", "hourly")))

        self.custom_edit = QLineEdit(self)
        self.custom_edit.setText(str(self.config.get("voice_chime_custom_times", "") or ""))
        self.custom_edit.setPlaceholderText("如 08:30, 12:00, 23:59（逗号分隔）")
        self.schedule_select.currentIndexChanged.connect(self._refresh_custom_enabled)

        # ---- 合成后端（provider 驱动）----
        self.backend_select = ModernSelect(self, width=230)
        for provider in tts.providers():
            self.backend_select.addItem(provider.label, provider.id)
        self.backend_select.setCurrentData(
            clean_backend(self.config.get("voice_chime_tts_backend", DEFAULT_BACKEND))
        )
        self.backend_select.currentIndexChanged.connect(self._refresh_backend_controls)

        self.fallback_check = ToggleSwitch(self)
        self.fallback_check.setChecked(
            clean_flag(
                self.config.get("voice_chime_tts_fallback", DEFAULT_TTS_FALLBACK),
                DEFAULT_TTS_FALLBACK,
            )
        )

        provider_rows: list[SettingRow] = []
        # 后端参数行按后端分块交给折叠编排：当前后端平铺在最上面，其余后端各自折叠
        # （行会被「语音」域搬进一张平卡，所以折叠只能落在行上——见 chime_tts_panel）。
        self._tts_panel = TtsBackendPanel()
        for provider in tts.providers():
            provider_rows.append(self._tts_panel.add_provider(provider))
            for spec in provider.fields:
                row = self._build_field_row(provider, spec)
                self._field_rows[(provider.id, spec.name)] = row
                self._tts_panel.add_field_row(
                    provider.id, row, name=spec.name, secret=spec.kind == "secret"
                )
                provider_rows.append(row)
        self.credential_group_row = notice_row(
            "tts_credentials", CREDENTIAL_TITLE, CREDENTIAL_HINT
        )
        self._tts_panel.set_credential_header(self.credential_group_row)
        self._bind_provider_aliases()

        # ---- 语音（与后端无关的部分）----
        # 音量/数字一律走纯逻辑层清洗：config.json 被手改成非法值时回落默认值，
        # 绝不让设置页在构造期抛异常把用户挡在设置界面之外。
        self.volume_spin = BrowserSpinBox(self)
        self.volume_spin.setRange(0, 100)
        self.volume_spin.setSuffix(" %")
        self.volume_spin.setValue(clean_volume(self.config.get("voice_chime_volume", DEFAULT_VOLUME)))

        self.bubble_check = ToggleSwitch(self)
        self.bubble_check.setChecked(bool(self.config.get("voice_chime_show_bubble", DEFAULT_SHOW_BUBBLE)))

        self.quote_check = ToggleSwitch(self)
        self.quote_check.setChecked(bool(self.config.get("voice_chime_show_quote", DEFAULT_SHOW_QUOTE)))

        # ---- 自定义台词/歌词（一行一条；留空回退内置库）----
        self.custom_zh_edit = QPlainTextEdit(self)
        # 高度刻意压扁：一行一条的白名单输入，3~4 行足够看，长内容自己滚。
        # （原来 min 84 / max 180 会把整页撑得很长，用户要往下翻很久。）
        self.custom_zh_edit.setMinimumSize(280, 56)
        self.custom_zh_edit.setMaximumHeight(90)
        self.custom_zh_edit.setPlaceholderText(
            "每行一条，例如：\n又是元气满满的一天～\n该起来喝口水、动一动啦。"
        )
        self.custom_zh_edit.setPlainText(str(self.config.get("voice_chime_custom_quotes_zh", "") or ""))

        self.custom_en_edit = QPlainTextEdit(self)
        self.custom_en_edit.setMinimumSize(280, 56)
        self.custom_en_edit.setMaximumHeight(90)
        self.custom_en_edit.setPlaceholderText(
            "One quote per line, e.g.\nTake a short break and stretch.\nYou've got this!"
        )
        self.custom_en_edit.setPlainText(str(self.config.get("voice_chime_custom_quotes_en", "") or ""))

        self.preview_btn = QPushButton("立即试听", self)
        self.preview_btn.setToolTip("按当前配置立即播报一句报时+台词（无需等待报时点）")
        self.preview_btn.clicked.connect(self._on_preview_clicked)

        # ---- Layout ----
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(18)

        root.addWidget(
            SettingsSection(
                "基础设置",
                [
                    SettingRow("voice_chime_enabled", "启用语音报时", "到点念一句时间。免打扰期间不出声，气泡照旧攒着。", self.enabled_check),
                    SettingRow("voice_chime_schedule", "报时频率", "多久报一次。", self.schedule_select),
                    SettingRow("voice_chime_custom_times", "自定义时间点", "选了「自定义时间点」才生效。", self.custom_edit),
                ],
                self,
            )
        )

        root.addWidget(
            SettingsSection(
                "合成后端",
                [
                    SettingRow(
                        "voice_chime_tts_backend",
                        "语音引擎",
                        "报时用哪套语音，它的参数就在下面。",
                        self.backend_select,
                    ),
                    SettingRow(
                        "voice_chime_tts_fallback",
                        "失败自动回退",
                        "这套不行就换下一套，都不行只出气泡。",
                        self.fallback_check,
                    ),
                    *provider_rows,
                    self.credential_group_row,
                ],
                self,
            )
        )

        root.addWidget(
            SettingsSection(
                "语音",
                [
                    SettingRow("voice_chime_volume", "音量", "报时的声音大小。", self.volume_spin),
                    SettingRow("voice_chime_show_bubble", "报时气泡", "报时时在头顶显示文字。", self.bubble_check),
                    SettingRow("voice_chime_show_quote", "台词/歌词", "顺带念一句台词，每天整套换新。", self.quote_check),
                    SettingRow("voice_chime_preview", "立即试听", "马上按当前配置念一句。", self.preview_btn),
                ],
                self,
            )
        )

        root.addWidget(
            SettingsSection(
                "台词/歌词",
                [
                    SettingRow(
                        "voice_chime_custom_quotes_zh",
                        "自定义台词/歌词（中文）",
                        "每行一条；填了替换内置，中文音色用。",
                        self.custom_zh_edit,
                        stacked=True,
                    ),
                    SettingRow(
                        "voice_chime_custom_quotes_en",
                        "自定义台词/歌词（英文）",
                        "每行一条；填了替换内置，英文音色用。",
                        self.custom_en_edit,
                        stacked=True,
                    ),
                ],
                self,
            )
        )

        self._refresh_custom_enabled()
        self._refresh_backend_controls()

    # ------------------------------------------------------------ provider 字段 → 控件
    def _build_field_row(self, provider, spec: tts.TtsField) -> SettingRow:
        widget = self._build_field_widget(provider, spec)
        self._field_widgets[spec.key] = widget
        # 多行框整行铺开（stacked）：写在右侧一栏里放不下一句话
        return SettingRow(
            spec.key, spec.label, spec.hint, widget, stacked=spec.kind == "multiline"
        )

    def _build_field_widget(self, provider, spec: tts.TtsField) -> QWidget:
        """按字段声明造控件（select / multiline / number / flag / secret / text）。"""
        current = provider.clean(spec, self.config.get(spec.key, spec.default))
        if spec.kind == "select":
            select = ModernSelect(self, width=230)
            for value, label in spec.options:
                select.addItem(label, value)
            if str(current or "") and select.findData(current) < 0 and spec.allow_custom:
                # 配置值不在清单里（手改配置、或清单里那项已被厂家下架）：
                # 明确标出来，别让用户以为它还是有效选项（provider 的提示会说清后果）。
                # 空值不算「不在清单里」：那是「留空＝自动挑」的合法默认（SAPI 本地音色）。
                select.addItem(f"不在清单里：{current}", current)
            select.setCurrentData(current)
            select.currentIndexChanged.connect(self._refresh_backend_controls)
            return select
        if spec.kind == "number":
            spin = BrowserSpinBox(self)
            spin.setRange(spec.minimum, spec.maximum)
            if spec.suffix:
                spin.setSuffix(spec.suffix)
            spin.setValue(int(current))
            if spec.hint:
                spin.setToolTip(spec.hint)
            return spin
        if spec.kind == "flag":
            toggle = ToggleSwitch(self)
            toggle.setChecked(bool(current))
            return toggle
        if spec.kind == "secret":
            # 凭据：只写钥匙串；留空 = 不改动已保存的值。
            edit = QLineEdit(self)
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            edit.setPlaceholderText("粘贴 API Key（留空不变）")
            clear = QPushButton("清除", self)
            # 稳定的对象名：凭据行里还有「改回默认」按钮，按类型 findChild 会先抓到它，
            # 取「清除」必须按名字（否则点到的是另一颗按钮，且失败得无声无息）。
            clear.setObjectName("ttsSecretClear")
            clear.setToolTip("清除已保存的凭据")
            clear.clicked.connect(lambda _=False, s=spec: self._on_secret_clear(s))
            box = QWidget(self)
            layout = QHBoxLayout(box)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(8)
            layout.addWidget(edit)
            layout.addWidget(clear)
            self._secret_edits[spec.key] = edit
            return box
        if spec.kind == "multiline":
            # 整句描述（风格指令、音色描述）用多行框：单行框在设置页里根本看不全
            area = QPlainTextEdit(self)
            area.setMinimumHeight(max(48, int(spec.min_height)))
            area.setMaximumHeight(180)
            if spec.placeholder:
                area.setPlaceholderText(spec.placeholder)
            area.setPlainText(str(current or ""))
            return area
        edit = QLineEdit(self)
        if spec.max_length:
            edit.setMaxLength(spec.max_length)
        if spec.placeholder:
            edit.setPlaceholderText(spec.placeholder)
        edit.setText(str(current or ""))
        return edit

    def _bind_provider_aliases(self) -> None:
        """历史属性名别名（测试与既有调用点按名字取控件）；新代码请用 _field_widgets。"""
        aliases = {
            "voice_select": "voice_chime_voice",
            "rate_spin": "voice_chime_rate",
            "pitch_spin": "voice_chime_pitch",
            "mimo_model_select": "voice_chime_mimo_model",
            "mimo_voice_select": "voice_chime_mimo_voice",
            "mimo_style_edit": "voice_chime_mimo_style",
            "mimo_key_edit": "voice_chime_mimo_api_key",
        }
        for name, key in aliases.items():
            # 密钥类字段的容器是「输入框 + 清除按钮」，别名要指向输入框本身
            widget = self._secret_edits.get(key) or self._field_widgets.get(key)
            if widget is not None:
                setattr(self, name, widget)
        # 行别名：切后端显隐的既有断言按名字取
        for name, (provider_id, field_name) in {
            "edge_voice_row": ("edge", "voice"),
            "edge_rate_row": ("edge", "rate"),
            "edge_pitch_row": ("edge", "pitch"),
            "mimo_model_row": ("mimo", "model"),
            "mimo_voice_row": ("mimo", "voice"),
            "mimo_style_row": ("mimo", "style"),
            "mimo_key_row": ("mimo", "api_key"),
        }.items():
            row = self._field_rows.get((provider_id, field_name))
            if row is not None:
                setattr(self, name, row)

    # ------------------------------------------------------------ 交互
    def _on_preview_clicked(self) -> None:
        # 先落盘当前控件值，再发试听信号（服务端按最新配置合成播放）
        self.apply_to_config()
        self.preview_requested.emit("")

    def _refresh_custom_enabled(self) -> None:
        is_custom = self.schedule_select.currentData() == "custom"
        self.custom_edit.setEnabled(is_custom)

    def _refresh_backend_controls(self) -> None:
        """按当前后端编排参数行：当前后端平铺，其余后端折叠，字段间依赖照旧。"""
        backend = clean_backend(self.backend_select.currentData() or DEFAULT_BACKEND)
        visible: dict[str, dict[str, bool]] = {}
        for provider in tts.providers():
            values = self._current_field_values(provider)
            row_visible: dict[str, bool] = {}
            for spec in provider.fields:
                show = True
                if spec.hidden_when is not None:
                    dep_name, dep_value = spec.hidden_when
                    show = values.get(dep_name) != dep_value
                row_visible[spec.name] = show
            visible[provider.id] = row_visible
        self._tts_panel.apply(backend, visible)
        if self._secret_hints_ready:
            self._refresh_secret_hints()

    def refresh_backend_rows(self, *, with_secrets: bool = True) -> None:
        """行被「语音」域搬进平卡后重新编排一次折叠与行序（域构建完由对话框调用）。

        ``with_secrets=False``：只排布局，不读凭据状态。设置窗构造期走这条——
        读状态要 import keyring，等窗口显示后再补（见
        :meth:`refresh_secrets_after_show`）。
        """
        # 走到这里要么是正常构造（早就 ready），要么是构造期推迟了、现在补读——
        # 补完就不再推迟。
        if with_secrets:
            self._secret_hints_ready = True
        self._refresh_backend_controls()

    def refresh_secrets_after_show(self) -> None:
        """窗口显示后补读一次凭据状态（构造期推迟的那次读取）。

        用零延迟定时器而不是同步调用：``showEvent`` 里同步读钥匙串等于把导入
        时间又压回开窗那一刻。只排一次——``showEvent`` 可能被反复触发。
        定时器带 ``self`` 作 context：窗口在回调前就被销毁时回调自动作废，不必
        指望下面那个 ``except`` 去接「碰到已删控件」。
        """
        if getattr(self, "_secret_hints_scheduled", False):
            return
        self._secret_hints_scheduled = True
        QTimer.singleShot(0, self, self._refresh_secrets_after_show_now)

    def _refresh_secrets_after_show_now(self) -> None:
        """定时器回调：把推迟的那次读取补上（失败不影响开窗）。"""
        self._secret_hints_ready = True
        try:
            self._refresh_secret_hints()
        except Exception:  # noqa: BLE001 —— 提示文案刷新失败不该影响开窗
            logging.exception("语音报时凭据状态延迟刷新失败")

    def _current_field_values(self, provider) -> dict:
        """读当前控件值（已按 provider 规则清洗），供依赖显隐判断。"""
        values: dict = {}
        for spec in provider.fields:
            widget = self._field_widgets.get(spec.key)
            if widget is None:
                continue
            values[spec.name] = provider.clean(spec, self._read_widget(spec, widget))
        return values

    def _read_widget(self, spec: tts.TtsField, widget: QWidget):
        if spec.kind == "flag":
            return widget.isChecked()
        if spec.kind == "number":
            return widget.value()
        if spec.kind == "select":
            return widget.currentData()
        if spec.kind == "secret":
            return self._secret_edits.get(spec.key).text().strip() if spec.key in self._secret_edits else ""
        if spec.kind == "multiline":
            return widget.toPlainText()
        return widget.text()

    def _on_secret_clear(self, spec: tts.TtsField) -> None:
        """清除已保存的凭据；删除失败时保留输入并如实展示存储状态。"""
        if not tts_secrets.clear(spec.secret_ref):
            QMessageBox.warning(
                self,
                "凭据删除失败",
                "系统钥匙串未确认删除，旧凭据仍可能存在并被后续合成读取。请检查系统钥匙串后重试。",
            )
            self._refresh_secret_hints()
            return
        edit = self._secret_edits.get(spec.key)
        if edit is not None:
            edit.clear()
        self._secret_cleared.add(spec.key)
        self._refresh_secret_hints()

    def _refresh_secret_hints(self) -> None:
        """凭据行只说状态：存在哪由凭据组标题那句统一交代，行里不再重复。"""
        for provider in tts.providers():
            for spec in tts.secret_fields(provider):
                row = self._field_rows.get((provider.id, spec.name))
                if row is None:
                    continue
                row.hint_label.setText(f"{spec.hint} · {self._secret_state(spec)}")

    @staticmethod
    def _secret_state(spec: tts.TtsField) -> str:
        state = tts_secrets.status(spec.secret_ref)
        if state == "working":
            return "已保存"
        if state == "missing":
            return "还没设置"
        if state == "memory-only":
            return "没能保存上（只在本进程内存，重启就没了）"
        return "无法读取凭据存储状态"

    # ------------------------------------------------------------ 配置读写
    def apply_to_config(self) -> None:
        """把控件值合并写回 config（含各后端的字段键；凭据只进钥匙串）。"""
        if self.config is None:
            return
        self.config.set("voice_chime_enabled", self.enabled_check.isChecked())
        self.config.set("voice_chime_schedule", self.schedule_select.currentData() or "hourly")
        self.config.set("voice_chime_custom_times", self.custom_edit.text().strip())
        self.config.set("voice_chime_volume", self.volume_spin.value())
        self.config.set("voice_chime_show_bubble", self.bubble_check.isChecked())
        self.config.set("voice_chime_show_quote", self.quote_check.isChecked())
        self.config.set("voice_chime_custom_quotes_zh", self.custom_zh_edit.toPlainText().strip())
        self.config.set("voice_chime_custom_quotes_en", self.custom_en_edit.toPlainText().strip())
        self.config.set("voice_chime_tts_backend", clean_backend(self.backend_select.currentData()))
        self.config.set("voice_chime_tts_fallback", self.fallback_check.isChecked())
        for provider in tts.providers():
            for spec in provider.fields:
                if spec.kind == "secret":
                    self._apply_secret(spec)
                    continue
                widget = self._field_widgets.get(spec.key)
                if widget is None:
                    continue
                self.config.set(spec.key, provider.clean(spec, self._read_widget(spec, widget)))

    def _apply_secret(self, spec: tts.TtsField) -> None:
        """凭据写入口：非空即保存（钥匙串优先），输入框随即清空。

        空输入且没按过「清除」= 不改动已保存的凭据（避免每次保存设置都把凭据抹掉）。

        写失败（``set()`` 返回 False）必须看得见：值只落在当前进程内存里，而设置页
        默认跑在独立进程（``settings_process_isolation``），主程序根本读不到——不提示
        就是让用户以为填好了，收费后端却一直自报「没配 Key」。
        """
        edit = self._secret_edits.get(spec.key)
        if edit is None:
            return
        text = edit.text().strip()
        if text:
            if not tts_secrets.set(spec.secret_ref, text):
                QMessageBox.warning(
                    self,
                    "凭据没能保存上",
                    "这个 Key 未能确认写入系统钥匙串。当前进程可能保留临时副本；重启后能否读取取决于"
                    "钥匙串实际写入结果。若读取状态也无法确认，请检查系统钥匙串后重试。",
                )
            edit.clear()
            self._secret_cleared.discard(spec.key)
        self._refresh_secret_hints()
