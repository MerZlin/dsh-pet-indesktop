# -*- coding: utf-8 -*-
"""Modern settings AI 设置页 _AiSettingsPage。

从 modern_settings_dialog.py 纯机械搬移。现位于 pet/chat/ 下，原 `from .chat.xxx`
相对导入改为 `from .xxx`（级别变化）。
"""
from __future__ import annotations

import threading
from datetime import datetime
from functools import partial
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import ROLEPLAY_CAST_MAX_CHARS, ROLEPLAY_SCENE_MAX_CHARS
from ..assistant import offthread
from ..settings_widgets import (
    ModernSelect,
    _line_edit,
    BrowserSpinBox,
    ToggleSwitch,
    ResourcePathPicker,
    ResponsiveActionRow,
    SettingsSection,
    SettingRow,
    SettingsCard,
)
from .memory import LAYERS, ChatMemory, layer_of, memory_path
from . import memory_binding
from .memory_dream import DISPLAY_CONFLICT_TOP
from .memory_recall import LAYER_LABELS, PAIRWISE_SCAN_PER_LAYER, is_archived
from .themes import CHAT_UI_STYLE_LABELS, CHAT_UI_VIEW_ASPECT, theme_names
from .utils import probe_offthread


#: 旧数值设置一次性提示的"已读"旁车文件（配置目录内，不新增配置键、不参与 reset）。
_LEGACY_NOTICE_FILE = ".legacy-numeric-notice"
_LEGACY_NOTICE_SEEN: set[str] = set()
_LEGACY_NOTICE_LOCK = threading.Lock()


def _legacy_notice_text(raw) -> str:
    """有"盘上旧值已不再生效"时给一句可见说明；没有则空串。"""
    from .models import legacy_numeric_settings

    items = legacy_numeric_settings(raw)
    if not items:
        return ""
    parts = []
    for kind, label, disk, product in items:
        if kind == "temperature":
            parts.append(f"「{label}」的 Temperature 旧值 {disk:g}（现在固定 {product:g}）")
        else:
            parts.append(f"每次搜索结果数旧值 {disk:g}（现在固定 {product:g}）")
    return (
        "旧版设置已不再影响普通对话：" + "；".join(parts)
        + "。盘上的这些值会原样保留，不会因为保存设置被改写。"
    )


def _claim_legacy_notice(config) -> bool:
    """只放行一次：配置目录里留一个旁车标记；写不了就退化为进程内一次。"""
    base = getattr(config, "dir", None)
    if base is None:
        return True
    path = Path(base) / _LEGACY_NOTICE_FILE
    key = str(path)
    with _LEGACY_NOTICE_LOCK:
        if key in _LEGACY_NOTICE_SEEN:
            return False
        try:
            # 独占创建：两个设置窗同时打开时也只有一个能拿到"首次"。
            with open(path, "x", encoding="utf-8") as marker:
                marker.write("1")
        except FileExistsError:
            _LEGACY_NOTICE_SEEN.add(key)
            return False
        except OSError:
            pass
        _LEGACY_NOTICE_SEEN.add(key)
        return True


class _AiSettingsPage(QWidget):
    test_done = Signal(bool, str)

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.setObjectName("aiSettingsContent")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        # No-chat bundles exclude pet.chat and never construct this optional page.
        from .models import (
            HARNESS_PROTOCOL_LABELS,
            HARNESS_PROTOCOLS,
            ProviderConfig,
            SecretStore,
            WEB_SEARCH_KEYED_ENGINES,
        )
        from .providers import test_connection

        self.config = config
        self._provider_config_type = ProviderConfig
        self._secret_store_type = SecretStore
        self._test_connection = test_connection
        self.settings = config.chat_settings()
        provider = self.settings.active_config
        self._test_thread = None
        self._provider_drafts: dict[str, dict] = {}
        self._deleted_provider_ids: set[str] = set()
        self._loading_provider = False
        self.test_done.connect(self._on_test_done)
        #: 连接测试的结局落点：线程里只有它的记号句柄，本页面的强引用在
        #: `offthread._REACH`（`destroyed` 时摘掉），所以"页面先死、线程后收口"
        #: 时最后一次释放仍在 GUI 线程。
        self._test_port = offthread.ResultPort(self)
        self._test_port.posted.connect(self._on_test_posted)

        self.provider_combo = ModernSelect(self, width=230)
        self.add_provider_btn = QPushButton("添加", self)
        self.delete_provider_btn = QPushButton("删除", self)
        for pid, provider_item in self.settings.providers.items():
            self.provider_combo.addItem(self._provider_label(provider_item), pid)
        self.provider_combo.setCurrentData(self.settings.active_provider)

        self.name = _line_edit(provider.name)
        self.url = _line_edit(provider.base_url)
        self.model = _line_edit(provider.model)
        # 协议（N05）：决定 Harness 拿到哪个 `--provider`。取值与显示名同源于 models，
        # 本页不另写协议字面量；顺序即下拉顺序。
        self.protocol = ModernSelect(self, width=230)
        for protocol_id in HARNESS_PROTOCOLS:
            self.protocol.addItem(HARNESS_PROTOCOL_LABELS[protocol_id], protocol_id)
        # 自绘文本区不带省略号：按最长项算宽（``suggestedWidth``），手算固定值会把末字裁掉。
        self.protocol.setFixedWidth(max(230, self.protocol.suggestedWidth()))
        self.protocol.setCurrentData(provider.protocol)
        self.key = _line_edit(password=True)
        self.prompt = QPlainTextEdit(self.settings.default_system_prompt)
        self.prompt.setMinimumSize(240, 80)
        self.timeout = BrowserSpinBox()
        self.timeout.setRange(1, 600)
        self.timeout.setSuffix(" 秒")
        self.timeout.setValue(int(provider.timeout))
        # Temperature 曾经是这一页的一行（逐服务商）。2026-11-30 起温度是产品固定值
        # （`pet/chat/models.CHAT_TEMPERATURE`）：读口已经收在模型层，摆一个改了也不生效
        # 的输入框就是假旋钮，所以控件与行一起删掉。
        # Compatibility-only preference: keep existing per-provider values intact without
        # exposing a model-output limit control to ordinary users.
        self._max_tokens_preference = int(provider.max_tokens)
        # 模型能力（事实，不是偏好）：0 = 没声明 → 交给服务商接口自动发现。
        # 用 0 + specialValueText 表达"留空"：QSpinBox 装不下空串，而 0 个 token 的
        # 窗口本身不存在，所以这个取值不可能有第二种含义。
        # 宽度 116 而不是同类控件的 92：这两个数的量级到 7 位（如 1000000），92px 的
        # 自绘区放不下 7 位数字（实测字宽 84px + 箭头位），用户会看不见自己填的值。
        self.context_window = ModernSelect(self, width=180)
        self.context_window.addItem("自动识别", "auto")
        for value, label in ((1_000_000, "1M tokens"), (700_000, "700k tokens"),
                             (500_000, "500k tokens"), (256_000, "256k tokens")):
            self.context_window.addItem(label, value)
        self.context_window.addItem("自定义…", "custom")
        self.context_window_custom = _line_edit()
        self.context_window_custom.setValidator(QIntValidator(1, 2_000_000, self))
        self.context_window_custom.setPlaceholderText("输入上下文窗口 tokens")
        self.context_window_custom.setFixedWidth(180)
        self.context_window_custom.setVisible(False)
        self.context_window.currentIndexChanged.connect(self._update_context_window_custom)
        self.context_window_custom.textChanged.connect(self._update_context_window_custom)
        self._set_context_window_value(provider.context_window)
        self.skip_ssl = ToggleSwitch()
        self.skip_ssl.setChecked(not provider.verify_ssl)
        # 深度思考（按 provider 保存）
        self.thinking_mode = ModernSelect(self, width=230)
        self.thinking_mode.addItem("跟随模型默认", "auto")
        self.thinking_mode.addItem("开启深度思考", "enabled")
        self.thinking_mode.addItem("关闭深度思考", "disabled")
        self.thinking_mode.setCurrentData(provider.thinking)
        self.reasoning_effort = ModernSelect(self, width=230)
        self.reasoning_effort.addItem("低（更快）", "low")
        self.reasoning_effort.addItem("高（默认）", "high")
        self.reasoning_effort.addItem("最大（最慢、最深入）", "max")
        self.reasoning_effort.setCurrentData(provider.reasoning_effort)
        # 联网搜索（全局，所有 provider 共用）
        self._web_keyed_engines = WEB_SEARCH_KEYED_ENGINES
        web = self.settings.web_search
        self.web_search_enabled = ToggleSwitch()
        self.web_search_enabled.setChecked(bool(web.enabled))
        self.web_search_engine = ModernSelect(self, width=230)
        # 引擎名单**只有一份**（`pet/assistant/settings_sections.search_source_items`）：
        # 常规面 4 项（自动 / 百度 / DuckDuckGo / Bing），配置里残留被移除的引擎时补一项
        # 合成项并选中它（`已配置：<引擎名>`，data 就是原值，不动用户存着的东西）。
        # 这一页与助手设置页那一行因此不会再各说一份名单——两份一定会漂。
        from pet.assistant.settings_sections import fill_search_sources

        fill_search_sources(self.web_search_engine, web.engine)
        self.web_search_key = _line_edit(password=True)
        self.web_search_key.setPlaceholderText("已保存则留空；输入新值将覆盖")
        # 「每次搜索结果数」那一行/控件已删（2026-11-30）：条数是产品固定值
        # （`pet/chat/models.WEB_SEARCH_RESULT_LIMIT`），两条搜索链都读它。
        self.web_search_fetch = ToggleSwitch()
        self.web_search_fetch.setChecked(bool(web.fetch_pages))
        # 助手回复朗读（全局，默认关）：复用语音报时那条音频通道，只念对话不念歌词。
        self.chat_reply_voice = ToggleSwitch()
        self.chat_reply_voice.setChecked(bool(config.get("chat_reply_voice_enabled", False)))
        # 对话全局记忆（档 A 手动钉）：批 10C W4 起**设置页不再有任何记忆入口**
        # （总开关 / 自动提炼 / 提炼频率 / 记忆管理 / dream 四键 / 立即整理全部撤掉，
        # 纯静默：读、写、提炼、整理照常按配置运行，用户不需要也不被要求调它们）。
        # 控件对象**必须保留**：`save()` 靠它们把旧配置原样写回（见 save 里的
        # `chat_memory_*` 几行）——删控件就等于把"以前关过记忆"的用户静默改回默认值。
        # 它们不进任何布局、不可见、也没有 row，因此不会成为可点入口。
        self.chat_memory_enabled = ToggleSwitch()
        self.chat_memory_enabled.setChecked(bool(config.get("chat_memory_enabled", True)))
        # 档 B 自动提炼（默认开：被动形成；文案如实写明会多用模型调用）。
        self.chat_memory_auto_extract = ToggleSwitch()
        self.chat_memory_auto_extract.setChecked(bool(config.get("chat_memory_auto_extract", True)))
        self.chat_memory_extract_interval = QSpinBox()
        self.chat_memory_extract_interval.setRange(1, 20)
        self.chat_memory_extract_interval.setValue(int(config.get("chat_memory_extract_interval", 5) or 5))
        # 对话自动压缩（全局，默认开）：只改「发给模型的那一份」，会话原文不动。
        self.chat_auto_compact = ToggleSwitch()
        self.chat_auto_compact.setChecked(bool(config.get("chat_auto_compact", True)))
        # dream 整理（SPEC-v2c-dream §13.1；Q1：首发默认**关**——不让后台自动改写
        # 用户数据默认发生）。四个键的运行时闸门在 memory_dream/service_dream，
        # 设置页只负责把用户先前选过的值原样写回；入口本批已撤。
        self.chat_memory_dream_enabled = ToggleSwitch()
        self.chat_memory_dream_enabled.setChecked(
            bool(config.get("chat_memory_dream_enabled", False)))
        self.chat_memory_dream_idle_hours = QSpinBox()
        self.chat_memory_dream_idle_hours.setRange(1, 24)
        self.chat_memory_dream_idle_hours.setValue(
            int(config.get("chat_memory_dream_idle_hours", 3) or 3))
        self.chat_memory_dream_min_interval_hours = QSpinBox()
        self.chat_memory_dream_min_interval_hours.setRange(6, 168)
        self.chat_memory_dream_min_interval_hours.setValue(
            int(config.get("chat_memory_dream_min_interval_hours", 24) or 24))
        self.chat_memory_dream_fact_archive_days = QSpinBox()
        self.chat_memory_dream_fact_archive_days.setRange(30, 730)
        self.chat_memory_dream_fact_archive_days.setValue(
            int(config.get("chat_memory_dream_fact_archive_days", 120) or 120))
        self.system_notify_check = ToggleSwitch()
        # 系统通知键：构造期快照无条件回写会把打开期间外部（老聊天设置即存入口
        # ``settings_dialog.py::ChatSettingsDialog.save``）对该键的改动静默回滚，所以只在用户实际拨动过
        # （脏标记）时才写；toggled 连接晚于这里的 setChecked，构造期不会误标。
        self._system_notify_dirty = False
        self.system_notify_check.setChecked(bool(config.get("system_notifications_enabled", True)))
        self.chat_ui_style = ModernSelect(self, width=190)
        # 展示名与顺序（modern 在前 classic 在后）都取自 themes 的单一来源
        for style_id, style_label in CHAT_UI_STYLE_LABELS.items():
            self.chat_ui_style.addItem(style_label, style_id)
        self.chat_ui_style.setCurrentData(str(config.get("chat_ui_style", "modern")))
        self.vision_same = ToggleSwitch()
        self.vision_same.setChecked(bool(provider.vision_same_as_chat))
        self.vision_model = _line_edit(provider.vision_model)
        self.vision_url = _line_edit(provider.vision_base_url)
        self.vision_key = _line_edit(password=True)
        # 场景扮演（每宠键）：人设决定「它是谁」，场景卡决定「在哪演」，两组互独立。
        # 真值走 config.get/set 的每宠路由，不塞进 chat 全局段。
        self.roleplay_enabled = ToggleSwitch()
        self.roleplay_enabled.setChecked(bool(config.get("roleplay_enabled", False)))
        self._roleplay_scene = str(config.get("roleplay_scene") or "")
        self._roleplay_cast = str(config.get("roleplay_cast") or "")
        self.roleplay_scene_btn = QPushButton("场景卡…", self)
        self.roleplay_scene_btn.clicked.connect(self._edit_roleplay_scene)

        self._background_themes = list(theme_names())
        self._background_values = {
            "classic": str(config.get("chat_background", "") or ""),
            "modern": str(config.get("modern_chat_background", "") or ""),
        }
        self._background_display = {
            "classic": {
                "opacity": int(config.get("chat_background_opacity", 100) or 100),
                "fill": str(config.get("chat_background_fill", "cover") or "cover"),
            },
            "modern": {
                "opacity": int(config.get("modern_chat_background_opacity", 100) or 100),
                "fill": str(config.get("modern_chat_background_fill", "cover") or "cover"),
            },
        }
        self._background_style = str(self.chat_ui_style.currentData() or "modern")
        self.background_select = ModernSelect(self, width=180)
        self.background_picker = ResourcePathPicker(
            "",
            parent=self,
        )
        self.background_opacity = BrowserSpinBox(self)
        self.background_opacity.setRange(10, 100)
        self.background_opacity.setSuffix(" %")
        self.message_card_opacity = BrowserSpinBox(self)
        self.message_card_opacity.setRange(10, 100)
        self.message_card_opacity.setSuffix(" %")
        self.message_card_opacity.setValue(
            int(config.get("modern_chat_card_opacity", 84) or 84)
        )
        self.background_fill = ModernSelect(self, width=160)
        self.background_fill.addItem("填充裁剪", "cover")
        self.background_fill.addItem("完整适应", "contain")
        self.background_fill.addItem("拉伸铺满", "stretch")
        # 裁切取景：编辑器结果按背景值记成编辑集（值为 None = 重置删除），save()
        # 时读磁盘最新配置后只合并编辑过的背景——整字典快照回写会把主设置窗打开
        # 期间外部（老聊天设置即存入口）对其他背景的裁切改动静默回滚。本页风格键
        # 的落盘粒度只到"按风格脏标记"（见下），裁切这一路才是按背景值合并。
        self._bg_crop_edits: dict[str, list | None] = {}
        # 背景风格键（两种对话风格各自的图片/不透明度/填充）同理：构造期快照无条件
        # 回写会把打开期间外部对另一风格的即存改动静默回滚，所以按风格脏标记只回写
        # 本窗口实际编辑过的风格；组内三键仍是整组回写，不承诺按键粒度。
        # _loading_background 挡住程序化赋值的误标。
        self._bg_edited_styles: set[str] = set()
        self._loading_background = False
        self.background_crop_btn = QPushButton("裁切取景…", self)
        self.background_crop_btn.clicked.connect(self._crop_background)
        self._populate_background_options(self._background_style)
        self.chat_ui_style.currentIndexChanged.connect(self._on_chat_ui_style_changed)
        self.background_select.currentIndexChanged.connect(self._on_background_edited)
        self.background_picker.edit.textChanged.connect(self._on_background_edited)
        # 路径变化要重新评估裁切按钮可用性：禁用后修好路径必须恢复可点
        self.background_picker.edit.textChanged.connect(self._update_background_visibility)
        self.background_opacity.valueChanged.connect(self._on_background_edited)
        self.background_fill.currentIndexChanged.connect(self._on_background_edited)
        # 填充方式改动要重估裁切行可见性：contain/stretch 下取景框不生效（themes.py 的 fill 语义）
        self.background_fill.currentIndexChanged.connect(self._update_background_visibility)
        self.test_button = QPushButton("测试连接")
        self.test_button.clicked.connect(self._run_test)
        self.test_result = QLabel("验证当前 Provider、API 地址和凭据是否可用。")
        self.test_result.setWordWrap(True)
        # 旧温度 / 旧搜索条数：读侧已收口为产品值，盘上旧值原样保留。只在第一次打开
        # 设置时说明一次（旁车标记），避免每次保存或每次开页都重复打扰。
        self.legacy_numeric_notice = QLabel(self)
        self.legacy_numeric_notice.setObjectName("legacyNumericNotice")
        self.legacy_numeric_notice.setWordWrap(True)
        self.legacy_numeric_notice.hide()
        note = _legacy_notice_text(config.get("chat") or {})
        if note and _claim_legacy_notice(config):
            self.legacy_numeric_notice.setText(note)
            self.legacy_numeric_notice.show()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(18)
        root.addWidget(self.legacy_numeric_notice)
        provider_row = ResponsiveActionRow(
            self.provider_combo,
            [self.add_provider_btn, self.delete_provider_btn],
        )
        root.addWidget(SettingsSection("API 列表", [
            SettingRow(
                "provider_list", "API 列表",
                "选择要编辑/切换的模型服务；保存后当前选中项会作为 active_provider 生效。",
                provider_row,
            ),
        ], self))
        root.addWidget(SettingsSection("模型与连接", [
            SettingRow("provider_name", "Provider 名称", "用于区分当前使用的模型服务。", self.name),
            SettingRow("api_url", "API 地址", "OpenAI Chat Completions 兼容服务地址。", self.url),
            SettingRow(
                "provider_protocol", "协议",
                "协议决定助手（Harness）用哪套线格式发请求；它只作用于助手那一路，对话窗自己"
                "仍按 API 地址里的路径（如 /v1/chat/completions）走。两边不一致不会被拦下，"
                "照常保存。",
                self.protocol,
            ),
            SettingRow("model", "模型", "发送请求时使用的模型标识。", self.model),
            SettingRow("api_key", "API Key", "凭据优先保存到系统钥匙串。", self.key),
            SettingRow("system_prompt", "System Prompt", "定义桌宠对话时的身份、语气和行为。", self.prompt, stacked=True),
            SettingRow("connection_test", "连接测试", self.test_result.text(), self.test_button),
        ], self))
        root.addWidget(SettingsSection("场景扮演", [
            SettingRow(
                "roleplay_enabled", "场景扮演",
                "开启后 AI 会演这个场景：动作 + 台词，并且自己带出环境细节、在场其他人的动静和"
                "场景推进，不再只是你一句我一句。场景卡约定在哪演、现场有谁；人设决定它是谁，"
                "两组互不影响。",
                self.roleplay_enabled,
            ),
            SettingRow(
                "roleplay_scene", "场景卡",
                "留空则只开启扮演格式，不约束设定。",
                self.roleplay_scene_btn,
            ),
        ], self))
        thinking_web_rows = [
            SettingRow(
                "thinking_mode", "深度思考",
                "DeepSeek V4 等思考模型会先推理再回答，开启后思考过程显示在回复上方（可折叠）。"
                "「跟随模型默认」不额外发送参数。",
                self.thinking_mode,
            ),
            SettingRow("reasoning_effort", "思考强度", "仅在「开启深度思考」时发送；强度越高越慢、越耗 Token。", self.reasoning_effort),
            SettingRow(
                "web_search_enabled", "联网搜索",
                "回答前先由模型判断是否需要查资料，需要时自动搜索并阅读网页，再结合结果回答；闲聊不会触发搜索。",
                self.web_search_enabled,
            ),
            SettingRow(
                "web_search_engine", "搜索引擎",
                "百度适合国内直连，DuckDuckGo 通常需要代理，两者互为备用；免 Key 引擎搜索过于频繁会被要求人机验证。需要稳定联网请选博查或 Tavily（付费 API）。",
                self.web_search_engine,
            ),
            SettingRow("web_search_key", "搜索 API Key", "博查 / Tavily 的 API Key，优先保存到系统钥匙串。", self.web_search_key),
            SettingRow("web_search_fetch_pages", "允许阅读网页正文", "搜索摘要不够时，允许模型打开网页读取正文（更准，但更慢）。", self.web_search_fetch),
        ]
        root.addWidget(SettingsSection("深度思考与联网", thinking_web_rows, self))
        self._reasoning_effort_row = thinking_web_rows[1]
        self._web_detail_rows = thinking_web_rows[3:]
        self._web_key_row = thinking_web_rows[4]
        self.thinking_mode.currentIndexChanged.connect(self._update_thinking_web_visibility)
        self.web_search_enabled.toggled.connect(self._update_thinking_web_visibility)
        self.web_search_engine.currentIndexChanged.connect(self._update_thinking_web_visibility)
        self._update_thinking_web_visibility()
        root.addWidget(SettingsSection("系统通知", [
            SettingRow(
                "system_notifications_enabled", "系统通知",
                "对话完成 / 生成失败时，即使切走窗口也会在桌面右下角提醒。",
                self.system_notify_check,
            ),
        ], self))
        root.addWidget(SettingsSection("助手回复朗读", [
            SettingRow(
                "chat_reply_voice_enabled", "念出回复",
                "AI 回复到达后按句念出来（含识图提问的回答）。与语音报时共用同一条"
                "音频通道，因此不会叠音；只念对话内容，不念歌词与代码。默认关闭。",
                self.chat_reply_voice,
            ),
        ], self))
        root.addWidget(SettingsSection("对话历史", [
            SettingRow(
                "chat_auto_compact", "对话自动压缩",
                "聊得久了，把较早的历史合并成一段前情提要再发给模型：聊天记录本身一字不少地"
                "留在本机、照旧完整显示，只有发给模型的那一份变短，回复更快也更省。"
                "默认开启；关闭后每次都发送完整历史。",
                self.chat_auto_compact,
            ),
        ], self))
        # 批 10C W4：整组「记忆」入口从普通设置里撤掉（纯静默）。控件对象还在
        # （见 __init__），`save()` 照旧写回 `chat_memory_*` —— 之前关过记忆的
        # 用户继续被尊重，配置键与默认值一个都没删、没改。
        # 4.5.0 助手分离：「工具（Agent）」整组搬到**肥鱼助手**的设置抽屉
        # （`pet/assistant/settings.py`）。AI 对话不再是 Agent 工具消费者，
        # 留着这六行只会变成"改了不生效"的假开关；键名与读取点不变
        # （`chat_agent_*` 是历史命名债，见设计稿 §7.4）。
        vision_rows = [
            SettingRow(
                "vision_same", "视觉模型复用聊天模型",
                "开启后自动选择兼容的视觉模型，用于“看看屏幕”。关掉复用后，对话里让它看屏幕时，"
                "截图会先发到这个独立的视觉服务；聊天模型不会收到图片。",
                self.vision_same, parent=self,
            ),
            SettingRow("vision_model", "视觉模型", "关闭复用后使用的多模态模型标识；留空则自动推导。", self.vision_model, parent=self),
            SettingRow("vision_url", "视觉 API 地址", "留空复用聊天服务地址。", self.vision_url, parent=self),
            SettingRow("vision_key", "视觉 API Key", "留空复用聊天服务凭据。", self.vision_key, parent=self),
        ]
        root.addWidget(SettingsSection("视觉能力", vision_rows, self))
        self._vision_override_rows = vision_rows[1:]
        self.vision_same.toggled.connect(self._update_vision_visibility)
        self._update_vision_visibility(self.vision_same.isChecked())
        # 用户拨动系统通知开关才置脏；连接晚于构造期 setChecked，程序化赋值不置脏。
        self.system_notify_check.toggled.connect(self._on_system_notify_edited)
        self._test_row = self.findChild(SettingRow, "settingRow_connection_test")
        if self._test_row is not None:
            self.test_result = self._test_row.hint_label
        context_window_row = SettingRow(
            "context_window", "上下文窗口覆盖",
            "通常自动识别即可。只有识别不准时才选择覆盖值；支持 1M、700k、500k、256k 或自定义。",
            self._context_window_controls(), parent=self,
        )
        root.addWidget(SettingsSection("生成参数（高级）", [
            SettingRow("timeout", "请求超时", "等待模型服务响应的最长时间。", self.timeout),
            context_window_row,
            SettingRow("skip_ssl", "跳过 SSL 证书验证", "仅用于本地网关或自签名证书。", self.skip_ssl),
        ], self, advanced=True))
        self._context_window_row = context_window_row
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        self.add_provider_btn.clicked.connect(self._add_provider)
        self.delete_provider_btn.clicked.connect(self._delete_provider)
        self._update_provider_buttons()
        root.addStretch(1)

    def appearance_rows(self) -> list[SettingRow]:
        """Controls visually owned by the Appearance page, persisted with AI settings.

        行建在 ``_AiSettingsPage`` 上（``parent=self``）：下面那句
        ``_update_background_visibility`` 在返回之前就按当前背景值决定详情行显隐——
        无父控件的 ``setVisible(True)`` 会当场开出一个顶层窗口（用户看到的无标题
        小窗），进卡片之前无人回收。
        """
        rows = [
            SettingRow(
                "chat_ui_style", "对话窗口",
                "肥鱼版 DeepSeek 提供宽屏现代体验；肥鱼牌小手机保留紧凑经典体验。",
                self.chat_ui_style,
                parent=self,
            ),
            SettingRow(
                "chat_background", "对话背景",
                "肥鱼版 DeepSeek 与肥鱼牌小手机均支持纯色、内置主题或自定义图片。",
                self.background_select,
                parent=self,
            ),
            SettingRow("chat_background_file", "自定义背景图片", "支持常见图片格式，使用绝对路径。", self.background_picker, parent=self),
            SettingRow("chat_background_opacity", "图片不透明度", "调节背景图可见强度；消息卡片会独立保证正文可读。", self.background_opacity, parent=self),
            SettingRow("chat_background_fill", "填充方式", "选择裁剪铺满、完整显示或拉伸铺满窗口；仅「填充裁剪」支持自定义取景。", self.background_fill, parent=self),
            SettingRow("chat_bg_crops", "裁切取景", "拖拽移动 + 滚轮缩放选区，决定背景取哪一块；不裁则按主题默认主体取景。", self.background_crop_btn, parent=self),
            SettingRow(
                "modern_chat_card_opacity", "消息卡片不透明度",
                "调节肥鱼版 DeepSeek 消息卡片透出背景的程度。",
                self.message_card_opacity,
                parent=self,
            ),
        ]
        self._background_file_row = rows[-5]
        self._background_detail_rows = rows[-4:-1]
        self._background_crop_row = self._background_detail_rows[-1]
        self._message_card_opacity_row = rows[-1]
        self.background_select.currentIndexChanged.connect(self._update_background_visibility)
        self._update_background_visibility()
        return rows

    def _current_background_value(self) -> str:
        value = self.background_select.currentData()
        return self.background_picker.text() if value == "custom" else str(value or "")

    def _capture_background_value(self) -> None:
        self._background_values[self._background_style] = self._current_background_value()
        self._background_display[self._background_style] = {
            "opacity": self.background_opacity.value(),
            "fill": str(self.background_fill.currentData() or "cover"),
        }

    def _populate_background_options(self, style: str) -> None:
        self._loading_background = True  # 程序化赋值不得误标脏
        try:
            self.background_select.clear()
            self.background_select.addItem("纯色背景", "")
            # 内置主题两种对话窗口风格都可用（肥鱼版 DeepSeek 与肥鱼牌小手机一致）
            for key, label in self._background_themes:
                self.background_select.addItem(label, f"builtin:{key}")
            self.background_select.addItem("自定义图片", "custom")
            value = str(self._background_values.get(style, "") or "")
            if value.startswith("builtin:") and self.background_select.findData(value) >= 0:
                self.background_select.setCurrentData(value)
                self.background_picker.setText("")
            elif value:
                self.background_select.setCurrentData("custom")
                self.background_picker.setText(value)
            else:
                self.background_select.setCurrentData("")
                self.background_picker.setText("")
            display = self._background_display.get(style, {})
            self.background_opacity.setValue(int(display.get("opacity", 100)))
            self.background_fill.setCurrentData(str(display.get("fill", "cover")))
        finally:
            self._loading_background = False
        self._update_background_visibility()

    def _on_background_edited(self, *_args) -> None:
        """用户在当前风格上动了背景控件 → 该风格落盘脏标记（程序化赋值除外）。"""
        if not self._loading_background:
            self._bg_edited_styles.add(self._background_style)

    def _on_system_notify_edited(self, _checked: bool = False) -> None:
        """用户拨动系统通知开关 → 该键落盘脏标记（未拨动则保留外部即存值）。"""
        self._system_notify_dirty = True

    def _on_chat_ui_style_changed(self, _index: int = -1) -> None:
        self._capture_background_value()
        self._background_style = str(self.chat_ui_style.currentData() or "modern")
        self._populate_background_options(self._background_style)

    def _update_thinking_web_visibility(self, *_args) -> None:
        self._reasoning_effort_row.setVisible(self.thinking_mode.currentData() == "enabled")
        web_on = self.web_search_enabled.isChecked()
        for row in self._web_detail_rows:
            row.setVisible(web_on)
        self._web_key_row.setVisible(web_on and self.web_search_engine.currentData() in self._web_keyed_engines)
        card = self._reasoning_effort_row.parentWidget()
        if isinstance(card, SettingsCard):
            card.refresh_separators()

    def _update_vision_visibility(self, reuse_chat_model: bool) -> None:
        for row in self._vision_override_rows:
            row.setVisible(not reuse_chat_model)
        card = self._vision_override_rows[0].parentWidget() if self._vision_override_rows else None
        if isinstance(card, SettingsCard):
            card.refresh_separators()

    def _background_style_label(self) -> str:
        """当前对话窗口风格的展示名（裁切行标签、编辑器标题共用）。"""
        return CHAT_UI_STYLE_LABELS.get(self._background_style, self._background_style)

    def _background_fill_mode(self) -> str:
        return str(self.background_fill.currentData() or "cover")

    def _update_background_visibility(self, _index: int = -1) -> None:
        crop_row = getattr(self, "_background_crop_row", None)
        row = getattr(self, "_background_file_row", None)
        if row is not None:
            row.setVisible(self.background_select.currentData() == "custom")
            has_image = bool(self.background_select.currentData())
            for detail_row in getattr(self, "_background_detail_rows", []):
                detail_row.setVisible(has_image)
            # contain/stretch 下取景框被渲染路径整体忽略（见 themes.py 的 fill 语义），
            # 裁切入口一并隐藏，免得用户存下一个不生效的框。
            if crop_row is not None:
                crop_row.setVisible(has_image and self._background_fill_mode() == "cover")
            card = row.parentWidget()
            if isinstance(card, SettingsCard):
                card.refresh_separators()
        card_opacity_row = getattr(self, "_message_card_opacity_row", None)
        if card_opacity_row is not None:
            card_opacity_row.setVisible(self._background_style == "modern")
        if crop_row is not None:
            title = f"裁切取景（{self._background_style_label()}）"
            if crop_row.label.text() != title:
                crop_row.label.setText(title)
                crop_row.control.setAccessibleName(title)
        if getattr(self, "background_crop_btn", None) is not None:
            self.background_crop_btn.setText("裁切取景…")
            self.background_crop_btn.setEnabled(True)

    def _crop_background(self) -> None:
        """打开裁切取景编辑器：结果记入 _bg_crop_edits，save() 时按背景值合并落盘。"""
        from .crop_dialog import CropDialog
        from .themes import get_theme
        from .widgets import resolve_bg_pixmap

        self.config.reload()  # 打开期间外部可能即存改动：初始框必须读磁盘最新
        value = self._current_background_value()
        pix = resolve_bg_pixmap(value) if value else None
        if pix is None:
            self.background_crop_btn.setText("无可裁背景")
            self.background_crop_btn.setEnabled(False)
            return
        _unset = object()
        initial = self._bg_crop_edits.get(value, _unset)
        if initial is _unset:  # 会话编辑集里没有才读配置（上面已 reload 到磁盘最新）
            initial = (self.config.get('chat_bg_crops', {}) or {}).get(value)
        if initial is None and value.startswith("builtin:"):
            theme = get_theme(value[8:])
            initial = tuple(theme["focus"]) if theme else None
        aspect = CHAT_UI_VIEW_ASPECT.get(self._background_style, CHAT_UI_VIEW_ASPECT["classic"])
        dlg = CropDialog(pix, initial, self, self._background_style_label(), aspect)
        accepted = dlg.exec()
        reset, box = dlg.result_box() if accepted else (False, None)
        dlg.deleteLater()  # 延迟析构：对话框持有整张背景 QPixmap，不随使用次数累积
        if accepted:
            self._bg_crop_edits[value] = None if reset else [round(float(v), 4) for v in box]

    # ------------------------------------------------------------ API 列表管理
    def _context_window_controls(self) -> QWidget:
        row = QWidget(self)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self.context_window)
        layout.addWidget(self.context_window_custom)
        layout.addStretch(1)
        return row

    def _set_context_window_value(self, value) -> None:
        value = int(value or 0)
        preset = self.context_window.findData(value)
        if value and preset >= 0:
            self.context_window.setCurrentIndex(preset)
            self.context_window_custom.clear()
        elif value:
            self.context_window.setCurrentData("custom")
            self.context_window_custom.setText(str(value))
        else:
            self.context_window.setCurrentData("auto")
            self.context_window_custom.clear()
        self._update_context_window_custom()

    def _context_window_value(self) -> int | None:
        selected = self.context_window.currentData()
        if selected == "auto":
            return None
        if selected == "custom":
            from ..assistant.model_caps import declared_limit

            return declared_limit(self.context_window_custom.text())
        return int(selected) if isinstance(selected, int) else None

    def set_context_window_override(self, value: int | None) -> None:
        self._set_context_window_value(value)

    def _update_context_window_custom(self, *_args) -> None:
        custom = self.context_window.currentData() == "custom"
        self.context_window_custom.setVisible(custom)

    @staticmethod
    def _provider_label(p) -> str:
        name = str(p.name or p.provider_id)
        model = str(p.model or '').strip()
        return f"{name} · {model}" if model else name

    def _capture_current_draft(self) -> None:
        pid = self.settings.active_provider
        if not pid or pid not in self.settings.providers:
            return
        existing = self._provider_drafts.get(pid, {})
        key_text = self.key.text()
        vkey_text = self.vision_key.text()
        window_value = self._context_window_value()
        if self.context_window.currentData() == "custom" and window_value is None:
            window_value = existing.get("context_window")
        self._provider_drafts[pid] = {
            "name": self.name.text().strip(),
            "base_url": self.url.text().strip(),
            "model": self.model.text().strip(),
            "protocol": str(self.protocol.currentData() or "openai"),
            # 输入框为空表示“不修改/不覆盖”，保留草稿里已录入但尚未保存的 Key；
            # 否则 _load_provider_ui() 清空输入框后会把草稿 Key 覆盖成空。
            "key": key_text if key_text else existing.get("key", ""),
            "timeout": float(self.timeout.value()),
            "max_tokens": existing.get("max_tokens", self.settings.providers[pid].max_tokens),
            # 0/空 = 未声明：草稿里存 None（不是 0），与配置语义一致。
            "context_window": window_value,
            "max_output_tokens": existing.get("max_output_tokens"),
            "vision_model": self.vision_model.text().strip(),
            "vision_same_as_chat": self.vision_same.isChecked(),
            "vision_base_url": self.vision_url.text().strip(),
            "vision_key": vkey_text if vkey_text else existing.get("vision_key", ""),
            "verify_ssl": not self.skip_ssl.isChecked(),
            "thinking": str(self.thinking_mode.currentData() or "auto"),
            "reasoning_effort": str(self.reasoning_effort.currentData() or "high"),
        }

    def _load_provider_ui(self, provider_id: str) -> None:
        p = self.settings.providers.get(provider_id)
        if p is None:
            return
        draft = self._provider_drafts.get(provider_id, {})
        self.settings.active_provider = provider_id
        self.name.setText(draft.get("name") if draft.get("name") is not None else p.name)
        self.url.setText(draft.get("base_url") if draft.get("base_url") is not None else p.base_url)
        self.model.setText(draft.get("model") if draft.get("model") is not None else p.model)
        self.protocol.setCurrentData(draft.get("protocol", p.protocol))
        self.key.clear()
        self.timeout.setValue(int(draft.get("timeout", p.timeout)))
        self._max_tokens_preference = int(draft.get("max_tokens", p.max_tokens))
        self._set_context_window_value(draft.get("context_window", p.context_window))
        self.vision_model.setText(draft.get("vision_model", p.vision_model))
        self.vision_same.setChecked(bool(draft.get("vision_same_as_chat", p.vision_same_as_chat)))
        self.vision_url.setText(draft.get("vision_base_url", p.vision_base_url))
        self.vision_key.clear()
        self.skip_ssl.setChecked(not bool(draft.get("verify_ssl", p.verify_ssl)))
        self.thinking_mode.setCurrentData(draft.get("thinking", p.thinking))
        self.reasoning_effort.setCurrentData(draft.get("reasoning_effort", p.reasoning_effort))
        self._update_thinking_web_visibility()
        self._update_provider_buttons()

    def _on_provider_changed(self, _index: int = -1) -> None:
        if self._loading_provider:
            return
        self._capture_current_draft()
        pid = self.provider_combo.currentData()
        if pid and pid in self.settings.providers:
            self._load_provider_ui(pid)

    def _new_provider_id(self) -> str:
        # 避免复用已删除的 provider_id：否则保存合并时新建项会被删除集合过滤掉。
        used = set(self.settings.providers) | set(self._deleted_provider_ids)
        i = len(self.settings.providers) + 1
        while f"api-{i}" in used:
            i += 1
        return f"api-{i}"

    def _add_provider(self) -> None:
        self._capture_current_draft()
        base = self.settings.active_config
        new_id = self._new_provider_id()
        new = self._provider_config_type(
            new_id,
            name=f"{base.name} 副本",
            base_url=base.base_url,
            chat_path=base.chat_path,
            model=base.model,
            protocol=base.protocol,
            api_key_ref=f"provider/{new_id}",
            timeout=base.timeout,
            temperature=base.temperature,
            max_tokens=base.max_tokens,
            context_window=base.context_window,
            max_output_tokens=base.max_output_tokens,
            vision_model=base.vision_model,
            vision_same_as_chat=base.vision_same_as_chat,
            vision_base_url=base.vision_base_url,
            vision_api_key_ref=f"provider/{new_id}/vision",
            verify_ssl=base.verify_ssl,
            thinking=base.thinking,
            reasoning_effort=base.reasoning_effort,
        )
        self.settings.providers[new_id] = new
        # 「添加」= 复制当前表单：模型事实取**刚捕获的草稿**（`base` 对象里还只是上次
        # 保存的值），否则用户刚填的两个数字会在点「添加」之后从眼前消失。
        base_draft = self._provider_drafts.get(base.provider_id, {})
        self._provider_drafts[new_id] = {
            "name": new.name,
            "base_url": new.base_url,
            "model": new.model,
            "protocol": base_draft.get("protocol", new.protocol),
            "key": "",
            "timeout": new.timeout,
            "max_tokens": base_draft.get("max_tokens", new.max_tokens),
            "context_window": base_draft.get("context_window", new.context_window),
            "max_output_tokens": base_draft.get("max_output_tokens", new.max_output_tokens),
            "vision_model": new.vision_model,
            "vision_same_as_chat": new.vision_same_as_chat,
            "vision_base_url": new.vision_base_url,
            "vision_key": "",
            "verify_ssl": new.verify_ssl,
            "thinking": new.thinking,
            "reasoning_effort": new.reasoning_effort,
        }
        self._loading_provider = True
        try:
            self.provider_combo.addItem(self._provider_label(new), new_id)
            self.provider_combo.setCurrentIndex(self.provider_combo.count() - 1)
        finally:
            self._loading_provider = False
        self.settings.active_provider = new_id
        self._load_provider_ui(new_id)
        self._update_provider_buttons()

    def _delete_provider(self) -> None:
        if len(self.settings.providers) <= 1:
            return
        pid = self.provider_combo.currentData()
        if not pid or pid not in self.settings.providers:
            return
        self.settings.providers.pop(pid, None)
        self._provider_drafts.pop(pid, None)
        self._deleted_provider_ids.add(pid)
        self._loading_provider = True
        try:
            self.provider_combo.clear()
            for p in self.settings.providers.values():
                self.provider_combo.addItem(self._provider_label(p), p.provider_id)
            self.settings.active_provider = next(iter(self.settings.providers))
            self.provider_combo.setCurrentData(self.settings.active_provider)
        finally:
            self._loading_provider = False
        self._load_provider_ui(self.settings.active_provider)
        self._update_provider_buttons()

    def _update_provider_buttons(self) -> None:
        self.delete_provider_btn.setEnabled(len(self.settings.providers) > 1)

    def _apply_draft_to_provider(self, provider_id: str) -> None:
        p = self.settings.providers.get(provider_id)
        draft = self._provider_drafts.get(provider_id)
        if p is None or not draft:
            return
        if draft.get("name"):
            p.name = draft["name"]
        p.base_url = draft.get("base_url") or p.base_url
        p.model = draft.get("model") or p.model
        p.protocol = str(draft.get("protocol", p.protocol) or "openai")
        p.timeout = float(draft.get("timeout", p.timeout))
        p.max_tokens = int(draft.get("max_tokens", p.max_tokens))
        # 模型能力：草稿里存 None 就是"用户清空了"——写回 None，不保留旧值。
        p.context_window = draft.get("context_window", p.context_window) or None
        p.max_output_tokens = draft.get("max_output_tokens", p.max_output_tokens) or None
        p.vision_model = draft.get("vision_model", p.vision_model)
        p.vision_same_as_chat = bool(draft.get("vision_same_as_chat", p.vision_same_as_chat))
        p.vision_base_url = draft.get("vision_base_url", p.vision_base_url)
        p.verify_ssl = bool(draft.get("verify_ssl", p.verify_ssl))
        p.thinking = str(draft.get("thinking", p.thinking) or "auto")
        p.reasoning_effort = str(draft.get("reasoning_effort", p.reasoning_effort) or "high")
        key = str(draft.get("key") or "")
        if key:
            p.api_key_ref = p.api_key_ref or f"provider/{provider_id}"
            if not self._secret_store_type().set(p.api_key_ref, key):
                p.api_key = key
                QMessageBox.warning(self, "安全存储不可用", "无法使用系统安全存储，Key 仅本次运行保留，重启需重输。")
        vkey = str(draft.get("vision_key") or "")
        if vkey:
            p.vision_api_key_ref = p.vision_api_key_ref or f"provider/{provider_id}/vision"
            if not self._secret_store_type().set(p.vision_api_key_ref, vkey):
                p.vision_api_key = vkey
                QMessageBox.warning(self, "安全存储不可用", "无法使用系统安全存储，Key 仅本次运行保留，重启需重输。")

    def _apply_web_search_settings(self) -> None:
        web = self.settings.web_search
        web.enabled = self.web_search_enabled.isChecked()
        web.engine = str(self.web_search_engine.currentData() or "baidu")
        # 结果条数不在这里写：它是产品固定值（`pet/chat/models.WEB_SEARCH_RESULT_LIMIT`），
        # 这一页没有控件，也就不该有任何一条把它从表单搬进配置的路径。
        web.fetch_pages = self.web_search_fetch.isChecked()
        key = self.web_search_key.text().strip()
        if key:
            web.api_key_ref = web.api_key_ref or "websearch/api"
            if self._secret_store_type().set(web.api_key_ref, key):
                web.api_key = ""
            else:
                web.api_key = key
                QMessageBox.warning(self, "安全存储不可用", "无法使用系统安全存储，搜索 API Key 仅本次运行保留，重启需重输。")
            self.web_search_key.clear()
        self.settings.attach_runtime()

    def provisional_config(self):
        provider = self.settings.active_config
        return self._provider_config_type(
            provider.provider_id,
            self.name.text().strip() or provider.name,
            self.url.text().strip(),
            provider.chat_path,
            self.model.text().strip(),
            provider.api_key_ref,
            # 表单未填时回退钥匙串：凭据默认存系统钥匙串，直接读 api_key 为空
            self.key.text() or provider.api_key or self._secret_store_type().get(provider.api_key_ref),
            float(self.timeout.value()),
            provider.temperature,          # 产品固定值（`models.CHAT_TEMPERATURE`），无控件
            self._max_tokens_preference,
            context_window=self._context_window_value(),
            max_output_tokens=provider.max_output_tokens,
            # 临时配置是这张表单的完整投影：协议与"将来存下去的那份"不一致的话，
            # 测通的端点和保存后助手真正用的那一套就是两回事。
            protocol=str(self.protocol.currentData() or "openai"),
            verify_ssl=not self.skip_ssl.isChecked(),
            thinking=str(self.thinking_mode.currentData() or "auto"),
            reasoning_effort=str(self.reasoning_effort.currentData() or "high"),
        )

    def _run_test(self) -> None:
        if self._test_thread is not None and self._test_thread.is_alive():
            return
        self.test_button.setEnabled(False)
        self.test_button.setText("测试中…")
        self.test_result.setText("正在连接模型服务…")
        # 临时配置在 GUI 线程读（它在读表单），线程里只跑模块级函数 + 纯数据；
        # 结局落到 `ResultPort` 的记号句柄上，页面被销毁时那一投直接丢弃并记一句。
        call = partial(self._test_connection, self.provisional_config(), timeout=10.0)
        self._test_thread = threading.Thread(
            target=partial(probe_offthread, call, self._test_port.port()),
            daemon=True,
            name="pet-modern-settings-connection-test",
        )
        self._test_thread.start()

    def _on_test_posted(self, payload) -> None:
        """GUI 线程：连接测试的结局到了（载荷只有纯数据）。"""
        try:
            ok, message = payload
        except (TypeError, ValueError):
            return
        self.test_done.emit(bool(ok), str(message))

    def _on_test_done(self, ok: bool, message: str) -> None:
        self.test_button.setEnabled(True)
        self.test_button.setText("测试连接")
        self.test_result.setText(message)
        self.test_result.setStyleSheet("color: #16843b;" if ok else "color: #c9362b;")
        self._test_thread = None

    def _edit_roleplay_scene(self) -> None:
        """打开场景卡编辑窗；结果先留在本页，随宿主的 save() 一起按每宠键落盘。"""
        dialog = RoleplaySceneDialog(self._roleplay_scene, self._roleplay_cast, self)
        accepted = dialog.exec()
        if accepted == QDialog.DialogCode.Accepted:
            self._roleplay_scene, self._roleplay_cast = dialog.values()
        dialog.deleteLater()

    def save(self) -> None:
        # 保存前基于磁盘最新配置重取快照：另一个设置窗口（AI 设置/桌宠设置 AI 页）
        # 可能在本窗口打开期间改过 Provider 结构；先保留本窗口的 provider 草稿/
        # 新增/删除，再与磁盘快照合并，避免覆盖其它窗口新增的结构。
        old_settings = self.settings
        self._capture_current_draft()
        self.settings = self.config.chat_settings()
        for pid in list(self.settings.providers):
            if pid in self._deleted_provider_ids:
                self.settings.providers.pop(pid, None)
        for pid, provider in old_settings.providers.items():
            if pid not in self.settings.providers and pid not in self._deleted_provider_ids:
                self.settings.providers[pid] = provider
        active_pid = self.provider_combo.currentData()
        if active_pid in self.settings.providers:
            self.settings.active_provider = active_pid
        elif self.settings.providers:
            self.settings.active_provider = next(iter(self.settings.providers))
        for pid in list(self.settings.providers):
            self._apply_draft_to_provider(pid)
        self.settings.default_system_prompt = self.prompt.toPlainText().strip()
        # 场景扮演三键是每宠键：SlotRoutedConfig 会把它们写进这只宠的 slot 档案。
        self.config.set("roleplay_enabled", self.roleplay_enabled.isChecked())
        self.config.set("roleplay_scene", self._roleplay_scene)
        self.config.set("roleplay_cast", self._roleplay_cast)
        self._apply_web_search_settings()
        self.config.set("chat_ui_style", self.chat_ui_style.currentData())
        self._capture_background_value()
        # 按风格脏标记合并：只回写本窗口编辑过的风格，未触风格保持磁盘最新值
        # （宿主 save 前已 reload），打开期间外部对它们的即存改动不被快照回滚。
        # 粒度是风格而非按键：动过某风格即整组写回该风格的三个键。
        if "classic" in self._bg_edited_styles:
            self.config.set("chat_background", self._background_values["classic"])
            self.config.set("chat_background_opacity", self._background_display["classic"]["opacity"])
            self.config.set("chat_background_fill", self._background_display["classic"]["fill"])
        if "modern" in self._bg_edited_styles:
            self.config.set("modern_chat_background", self._background_values["modern"])
            self.config.set("modern_chat_background_opacity", self._background_display["modern"]["opacity"])
            self.config.set("modern_chat_background_fill", self._background_display["modern"]["fill"])
        if self._bg_crop_edits:
            # save() 跑在宿主 config.reload() 之后，这里读到的是磁盘最新：只覆盖
            # 本窗口编辑/重置过的键，外部对其他背景的即存改动原样保留。
            # 注意：此处绝不能再 reload()——本页 save 之前宿主已写入其它页的键，
            # reload 会把它们全部冲掉。
            crops = dict(self.config.get("chat_bg_crops", {}) or {})
            for key, box in self._bg_crop_edits.items():
                if box is None:
                    crops.pop(key, None)
                else:
                    crops[key] = box
            self.config.set("chat_bg_crops", crops)
            self._bg_crop_edits.clear()  # 落盘后编辑集失效：页面若复用，None 删除标记不得再次删外部新写入
        self.config.set("modern_chat_card_opacity", self.message_card_opacity.value())
        # 系统通知按脏标记合并：未拨动开关保持磁盘最新值（宿主 save 前已 reload），
        # 打开期间外部（老聊天设置即存）对该键的改动不被构造期快照回滚。
        if self._system_notify_dirty:
            self.config.set("system_notifications_enabled", self.system_notify_check.isChecked())
        self.config.set("chat_reply_voice_enabled", self.chat_reply_voice.isChecked())
        self.config.set("chat_auto_compact", self.chat_auto_compact.isChecked())
        # 批 10C W4：记忆七键**照旧写回**（页面上没有入口，但控件在构造期读的是
        # 盘上值，所以这里写回的是"用户以前选的"而不是默认值）。删掉这几行就等于
        # 把曾经关掉记忆的用户静默改回默认——那正是本批的禁止项。
        self.config.set("chat_memory_enabled", self.chat_memory_enabled.isChecked())
        self.config.set("chat_memory_auto_extract", self.chat_memory_auto_extract.isChecked())
        self.config.set("chat_memory_extract_interval", int(self.chat_memory_extract_interval.value()))
        # 六项 chat_agent_* 已搬到助手设置（4.5.0 助手分离）：这里**不再写回**，
        # 否则每次保存 AI 设置都会用页面构造期的旧快照覆盖助手的设置。
        self.config.set("chat_memory_dream_enabled", self.chat_memory_dream_enabled.isChecked())
        self.config.set("chat_memory_dream_idle_hours", int(self.chat_memory_dream_idle_hours.value()))
        self.config.set("chat_memory_dream_min_interval_hours",
                        int(self.chat_memory_dream_min_interval_hours.value()))
        self.config.set("chat_memory_dream_fact_archive_days",
                        int(self.chat_memory_dream_fact_archive_days.value()))
        self.config.set_chat_settings(self.settings)

    def _chat_memory(self) -> ChatMemory:
        """当前角色的对话全局记忆（与聊天窗同一份文件；设置页常是独立进程，
        跨进程互斥在 ChatMemory 的 QLockFile 层）。"""
        character = str(self.config.get("character") or "")
        return ChatMemory(
            memory_path(self.config.dir, getattr(self.config, "instance_id", ""), character),
            service=memory_binding.current(),
            persona_id=memory_binding.persona_scope(character),
        )

    def _open_memory_manager(self, *, dream_tab: bool = False):
        """记忆管理窗工厂（单条改层/删除/恢复已归档/清空/整理页签）。

        批 10C W4 撤掉了设置页里的两个入口按钮，所以本版普通设置里**没有**打开
        这个窗的可见入口；工厂保留是因为它是 ``ChatMemoryDialog`` 唯一的装配点
        （``_config`` 注入 + ``dream_tab`` 选项卡定位），冷存/归档条目的"可恢复"
        承诺要靠它，测试也从这里进。**不要**在没有新入口设计的情况下把它删掉。
        """
        dialog = ChatMemoryDialog(self._chat_memory(), self)
        dialog._config = self.config
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        if dream_tab:
            dialog.tabs.setCurrentIndex(1)
        dialog.show()
        return dialog

class RoleplaySceneDialog(QDialog):
    """场景卡编辑窗：场景描述多行 + 在场人物多行（每行一个「名字：描述」）。"""

    SCENE_PLACEHOLDER = "示例：雨夜的便利店，灯管忽明忽暗，货架上只剩最后一盒草莓牛奶。"
    CAST_PLACEHOLDER = "示例：店员阿澈：总在擦同一个杯子，说话前先叹口气。"

    def __init__(self, scene: str = "", cast: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("roleplay-scene-dialog")
        self.setWindowTitle("场景卡")
        self.setMinimumWidth(520)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(10)

        intro = QLabel(
            "场景卡决定「在哪演」，人设决定「它是谁」，两组互不影响。"
            "留空则只开启扮演格式，不约束设定。",
            self,
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        scene_label = QLabel(f"场景描述（时间 / 地点 / 氛围，≤{ROLEPLAY_SCENE_MAX_CHARS} 字）", self)
        root.addWidget(scene_label)
        self.scene_edit = QPlainTextEdit(self)
        self.scene_edit.setPlaceholderText(self.SCENE_PLACEHOLDER)
        self.scene_edit.setPlainText(str(scene or ""))
        self.scene_edit.setMinimumHeight(100)
        root.addWidget(self.scene_edit)
        self.scene_counter = QLabel(self)
        self.scene_counter.setObjectName("roleplay-scene-counter")
        root.addWidget(self.scene_counter)

        cast_label = QLabel(
            f"在场人物（每行一个「名字：一句辨识度描述」，≤{ROLEPLAY_CAST_MAX_CHARS} 字）",
            self,
        )
        root.addWidget(cast_label)
        self.cast_edit = QPlainTextEdit(self)
        self.cast_edit.setPlaceholderText(self.CAST_PLACEHOLDER)
        self.cast_edit.setPlainText(str(cast or ""))
        self.cast_edit.setMinimumHeight(120)
        root.addWidget(self.cast_edit)
        self.cast_counter = QLabel(self)
        self.cast_counter.setObjectName("roleplay-cast-counter")
        root.addWidget(self.cast_counter)

        self.truncation_hint = QLabel(self)
        self.truncation_hint.setObjectName("roleplay-truncation-hint")
        self.truncation_hint.setWordWrap(True)
        self.truncation_hint.setStyleSheet("color: #c9362b;")
        self.truncation_hint.hide()
        root.addWidget(self.truncation_hint)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        self.save_button.setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._on_save_clicked)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._truncated = False       # 本次 values() 是否发生了截断（防御分支用）
        self.scene_edit.textChanged.connect(self._on_edited)
        self.cast_edit.textChanged.connect(self._on_edited)
        self._update_counters()

    @staticmethod
    def _truncate_scene(text: str) -> tuple[str, bool]:
        """场景按字符截断，保留末尾 ``…``（总长仍不超过上限）。"""
        if len(text) <= ROLEPLAY_SCENE_MAX_CHARS:
            return text, False
        return text[: ROLEPLAY_SCENE_MAX_CHARS - 1] + "…", True

    @staticmethod
    def _truncate_cast(text: str) -> tuple[str, bool]:
        """人物按整行截断：放不下的整行直接不要，绝不从某一行中间切断。"""
        kept: list[str] = []
        used = 0
        for line in text.split("\n"):
            extra = len(line) + (1 if kept else 0)
            if used + extra > ROLEPLAY_CAST_MAX_CHARS:
                return "\n".join(kept), True
            kept.append(line)
            used += extra
        return text, False

    @staticmethod
    def _set_counter(label: QLabel, length: int, limit: int) -> bool:
        label.setText(f"{length}/{limit}")
        over = length > limit
        label.setStyleSheet("color: #c9362b;" if over else "color: rgba(128,128,128,0.9);")
        return over

    def _update_counters(self) -> None:
        # 计数与禁用判据必须和 values() 的落盘口径一致：先 strip 再算长度。
        # 否则尾随空行会让计数超限、保存按钮被锁死，而 values() 实际存的是合规内容。
        scene_over = self._set_counter(
            self.scene_counter, len(self.scene_edit.toPlainText().strip()),
            ROLEPLAY_SCENE_MAX_CHARS)
        cast_over = self._set_counter(
            self.cast_counter, len(self.cast_edit.toPlainText().strip()),
            ROLEPLAY_CAST_MAX_CHARS)
        over = scene_over or cast_over
        if over:
            # 超限就不让保存：用户看得见红计数与这句话，自己删到范围内。
            # 不做「保存时静默截断」——那是把用户写的内容无声丢掉。
            self.truncation_hint.setText("超出上限，请删减到上限以内再保存（不会自动截断）")
            self.truncation_hint.show()
        else:
            self.truncation_hint.hide()
        self.save_button.setEnabled(not over)

    def _on_edited(self) -> None:
        self._update_counters()

    def _show_truncation(self, scene_cut: bool, cast_cut: bool) -> None:
        parts: list[str] = []
        if scene_cut:
            parts.append(f"场景描述超出 {ROLEPLAY_SCENE_MAX_CHARS} 字，已截断并补「…」。")
        if cast_cut:
            parts.append(
                f"在场人物超出 {ROLEPLAY_CAST_MAX_CHARS} 字，已按整行截断（没有切断某一行）。")
        self.truncation_hint.setText(" ".join(parts))
        self.truncation_hint.show()

    def _on_save_clicked(self) -> None:
        """保存。内容超限时保存按钮是禁用的（见 ``_update_counters``），点不动。

        下面这条 ``_truncated`` 分支只是防御：万一外部代码绕开按钮直接 accept，
        也不会把截断后的内容当成用户原样内容静默存下去。
        """
        self.values()
        if self._truncated:
            return
        self.accept()

    def values(self) -> tuple[str, str]:
        """返回 (场景描述, 在场人物)，多行内部换行原样保留。

        正常路径（用户在对话框里操作）不会走到截断：超限时保存按钮禁用，用户必须先删。
        这里的截断只是**防御性兜底**（外部代码直接调 values 时），场景按字符截断并补
        ``…``、人物按整行截断，一旦发生就把提示摆出来。
        """
        scene_raw = self.scene_edit.toPlainText().strip()
        cast_raw = self.cast_edit.toPlainText().strip()
        scene, scene_cut = self._truncate_scene(scene_raw)
        cast, cast_cut = self._truncate_cast(cast_raw)
        self._truncated = scene_cut or cast_cut
        if self._truncated:
            self._show_truncation(scene_cut, cast_cut)
        return scene, cast


#: 整理页签的三句「互不替代」的文案（SPEC-v2c-dream §13.3 / E11 / E12）。
#: ① 没有发现冲突；② 本次只检查了 N/M 条；③ 本次未能检查（计算失败）。
DREAM_TEXT_NO_CONFLICT = "没有发现冲突"
DREAM_TEXT_SCAN_FAILED = "本次未能检查冲突（计算失败）"
DREAM_TEXT_COVERAGE = "本次只检查了每层最近活跃的 {per_layer} 条（{detail}）"
DREAM_TEXT_OVER_LIMIT = (
    "上次整理（{when}）时记忆 {before} 条，超过上限 {max_entries}；那次没有删除任何条目")
DREAM_TEXT_HINT_WINDOW_NOTE = "每轮整理会接着看下一批候选，处理过或忽略过的不再出现"
DREAM_TEXT_MANUAL_NOTE = (
    "整理想动你的手动记忆时只会合并进它自己或加提示，不会改写原文")
#: 状态/按钮文案
DREAM_TEXT_LAST_RUN = "上次整理：{when} · 合并 {merged} · 封存 {archived}（事实 {fact}/{topic}）"
DREAM_TEXT_NEVER_RUN = "还没有整理过"
DREAM_TEXT_UNFINISHED = "⚠ 上次整理未完成，盘上仍是整理前的内容"
#: 手动路径的结果文案（与自动触发共用同一套事务，但说法必须不同）
DREAM_TEXT_HINT_ONLY_DONE = "已更新建议合并候选（本轮 {count} 组），正文没有改动"
DREAM_TEXT_STALE_HINT = "记忆已变化，这条候选不再适用，请重新整理后再试"
DREAM_TEXT_BUSINESS_BUSY = "正在回复或正在提炼记忆，稍后再试"
DREAM_BUTTON_PREVIEW = "立即整理…"
DREAM_BUTTON_EXECUTE = "执行"
DREAM_BUTTON_UNDO = "撤销上次整理"


class ChatMemoryDialog(QDialog):
    """「记忆管理」对话框：四层分组 / 单条改层 / 删除 / 归档 topic 恢复 / 全部清空。

    每次操作后从 ChatMemory 重读重排：本对话框（可能在独立设置进程）与主进程
    聊天窗的「记住：……」/「钉为记忆」写同一个 memory.json，展示以盘上为准。
    """

    def __init__(self, memory: ChatMemory, parent=None):
        super().__init__(parent)
        self.memory = memory
        self._rows: list[QWidget] = []  # 只数条目行（组标题不计），兼容旧测试口径
        self.setObjectName("chat-memory-dialog")
        self.setWindowTitle("记忆管理")
        self.setMinimumWidth(480)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        # 两个页签：「记忆」（四层分组）与「整理」（dream 的预览/裁决/撤销）。
        # 整理页签把「先算计划、再等用户确认、再执行」的顺序放在界面上，
        # 自动调度默认关（Q1），所以这里是功能的可达入口（§6.5 门控矩阵）。
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("chat-memory-tabs")
        memory_page = QWidget(self.tabs)
        memory_layout = QVBoxLayout(memory_page)
        memory_layout.setContentsMargins(0, 0, 0, 0)
        memory_layout.setSpacing(8)
        self.tabs.addTab(memory_page, "记忆")
        self.dream_page = QWidget(self.tabs)
        self.dream_layout = QVBoxLayout(self.dream_page)
        self.dream_layout.setContentsMargins(0, 0, 0, 0)
        self.dream_layout.setSpacing(8)
        self.tabs.addTab(self.dream_page, "整理")
        root.addWidget(self.tabs, 1)

        self.scroll = QScrollArea(memory_page)
        self.scroll.setWidgetResizable(True)
        self.scroll.setMinimumHeight(180)
        self.scroll.setMaximumHeight(380)
        self.host = QWidget()
        self.host_layout = QVBoxLayout(self.host)
        self.host_layout.setContentsMargins(0, 0, 0, 0)
        self.host_layout.setSpacing(6)
        self.scroll.setWidget(self.host)
        memory_layout.addWidget(self.scroll, 1)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        self.count_label = QLabel(self)
        self.count_label.setObjectName("chat-memory-count")
        footer.addWidget(self.count_label)
        footer.addStretch(1)
        self.clear_btn = QPushButton("全部清空…", self)
        self.clear_btn.setProperty("variant", "ghost")
        self.clear_btn.clicked.connect(self._clear_all)
        footer.addWidget(self.clear_btn)
        close_btn = QPushButton("关闭", self)
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        memory_layout.addLayout(footer)
        self._pending_plan = None
        #: 配置来源（手动整理的阈值与门控用）；独立使用对话框时为空 dict。
        self._config = None
        self._reload()
        self._reload_dream()

    def _row_count(self) -> int:
        return len(self._rows)

    def _reload(self) -> None:
        # 清空所有布局项（含上一次的 stretch），避免反复改层/恢复后残留 spacer。
        while self.host_layout.count():
            item = self.host_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._rows = []
        groups = self.memory.load_grouped()
        now = datetime.now().astimezone()
        total = sum(len(entries) for entries in groups.values())
        if not total:
            empty = QLabel(
                "还没有记忆。在对话里说「记住：……」「记住偏好：……」「记住教训：……」"
                "「记住话题：……」，或点消息气泡上的图钉添加。",
                self.host,
            )
            empty.setWordWrap(True)
            self.host_layout.addWidget(empty)
            self._rows.append(empty)
        for layer in LAYERS:
            entries = groups[layer]
            if not entries:
                continue
            header = QLabel(f"{LAYER_LABELS[layer]}（{len(entries)}）", self.host)
            header.setObjectName(f"chat-memory-group-{layer}")
            header.setStyleSheet(
                "font-weight: 600; color: rgba(160,160,160,0.95); margin-top: 4px;")
            self.host_layout.addWidget(header)
            for entry in entries:
                row = self._entry_row(entry, layer, now)
                self.host_layout.addWidget(row)
                self._rows.append(row)
        self.host_layout.addStretch(1)
        self.count_label.setText(
            f"共 {total} 条（上限 100 条 / 4000 字）" if total else "")
        self.clear_btn.setEnabled(total > 0)

    def _entry_row(self, entry: dict, layer: str, now: datetime) -> QWidget:
        row = QWidget(self.host)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        # 来源标记：manual = 手动钉（档 A），auto = 回复后自动提炼（档 B）
        source_badge = QLabel("自动" if str(entry.get("source")) == "auto" else "手动", row)
        source_badge.setObjectName("chat-memory-source")
        source_badge.setStyleSheet(
            "color: rgba(128,128,128,0.9); font-size: 11px;"
            "border: 1px solid rgba(128,128,128,0.35); border-radius: 4px; padding: 0 4px;")
        layout.addWidget(source_badge, 0, Qt.AlignmentFlag.AlignTop)
        # 已封存 = 显式 archived（含 dream 的 fact 软封存）或隐式超期的 topic；
        # 判定只走 is_archived 这一处（旧写法 `layer == "topic" and …` 让被封存的
        # fact 既没有「恢复」按钮、又留着改层下拉——封存的事实于是无从恢复）。
        archived = is_archived(entry, now)
        text = QLabel(str(entry.get("text", "")), row)
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if archived:
            text.setStyleSheet("color: rgba(128,128,128,0.6);")
        layout.addWidget(text, 1)
        entry_id = str(entry.get("id", ""))
        if not archived:
            # 单条改层：四层下拉（改层立即落盘并重排）。归档行不渲染层下拉
            # （v2b E：`update_layer` 会清 archived，等于第二条静默恢复通道），
            # 只保留「恢复」按钮。
            layer_combo = QComboBox(row)
            layer_combo.setObjectName(f"chat-memory-layer-{entry_id}")
            layer_combo.setFixedWidth(92)
            for name in LAYERS:
                layer_combo.addItem(LAYER_LABELS[name], name)
            layer_combo.setCurrentIndex(LAYERS.index(layer_of(entry)))
            layer_combo.currentIndexChanged.connect(
                lambda _index, eid=entry_id, combo=layer_combo: self._change_layer(
                    eid, str(combo.currentData())))
            layout.addWidget(layer_combo, 0, Qt.AlignmentFlag.AlignTop)
        if archived:
            restore_btn = QPushButton("恢复", row)
            restore_btn.setObjectName(f"chat-memory-restore-{entry_id}")
            restore_btn.setProperty("variant", "ghost")
            restore_btn.clicked.connect(
                lambda _checked=False, eid=entry_id: self._restore_entry(eid))
            layout.addWidget(restore_btn, 0, Qt.AlignmentFlag.AlignTop)
        delete_btn = QPushButton("删除", row)
        delete_btn.setObjectName(f"chat-memory-delete-{entry_id}")
        delete_btn.setProperty("variant", "ghost")
        delete_btn.clicked.connect(lambda _checked=False, eid=entry_id: self._delete_entry(eid))
        layout.addWidget(delete_btn)
        return row

    def _change_layer(self, entry_id: str, layer: str) -> None:
        if not self.memory.update_layer(entry_id, layer):
            QMessageBox.warning(self, "改层失败", "记忆文件正被占用，请稍后再试。")
        self._reload()

    def _restore_entry(self, entry_id: str) -> None:
        """恢复一条已封存的记忆（fact 软封存与 topic 归档同一入口）。

        ``set_archived(False)`` 对所有层生效：清 ``archived`` 族并刷新
        ``last_hit_at``/``updated_at``（§11.1.1 的活跃时间维护表——恢复即视为
        "刚被用到"，避免下一轮立刻又被封）。
        """
        if not self.memory.set_archived(entry_id, False):
            QMessageBox.warning(self, "恢复失败", "记忆文件正被占用，请稍后再试。")
        self._reload()

    def _entry_text(self, entry_id: str) -> str:
        """按 id 取那一条记忆的正文（确认框要把**要删的东西**原样给用户看）。"""
        for entry in self.memory.load() or ():
            if str(entry.get("id", "")) == str(entry_id):
                return str(entry.get("text", ""))
        return ""

    def _delete_entry(self, entry_id: str) -> None:
        """删掉一条记忆（先过二次确认：`memory.remove` 是**真删**，没有撤销）。

        `remove` 直接改写 ``memory.json``，那一行就没了；`undo_dream` 撤不回来——它只
        撤一次整理，而且整理之后有任何新增/修改/删除就拒绝（``status="diverged"``）。
        所以确认之前什么都不动：取消 / Esc / 关框之后一条都不许少。文案与同一页的
        「全部清空…」各说各的——这里删的是**这一条**，并把正文原样写进框里（列表里的
        那一行旁边就写着它，用户核对的是同一句话）。
        """
        text = self._entry_text(entry_id)
        answer = QMessageBox.question(
            self,
            "删除这条记忆",
            f"确定删除这条记忆吗？此操作不可撤销。\n\n「{text}」",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if not self.memory.remove(entry_id):
            QMessageBox.warning(self, "删除失败", "记忆文件正被占用，请稍后再试。")
        self._reload()

    # ------------------------------------------------------------ 整理页签
    def _dream_action_available(self) -> tuple[bool, str]:
        """手动入口的门控（§6.5 矩阵）：只看记忆开关 / 模块 / 在飞，不看 dream 开关。"""
        from .memory_dream import manual_gate

        try:
            from .service import any_inflight
            inflight_chat = any_inflight()
        except Exception:  # noqa: BLE001
            inflight_chat = False
        try:
            from .memory_extract import is_extracting
            inflight_extract = is_extracting(self.memory.path)
        except Exception:  # noqa: BLE001
            inflight_extract = False
        config = getattr(self, "_config", None)
        if config is None:
            return True, ""
        try:
            return manual_gate(config, now=datetime.now().astimezone(),
                               inflight_chat=inflight_chat,
                               inflight_extract=inflight_extract)
        except Exception:  # noqa: BLE001 - 门控不可用时不要挡住手动入口
            return True, ""

    def _clear_layout(self, layout) -> None:
        """清空布局：**先摘掉父子关系**再 deleteLater。

        ``deleteLater`` 只是排队销毁，旧控件在事件循环跑到之前仍留在 QObject 树上
        ——``findChildren``/``count`` 会读到上一次重建的残留（重建后出现两份
        「已封存（N）」）。``setParent(None)`` 立即断开，读数才与界面一致。
        """
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
            else:
                child = item.layout()
                if child is not None:
                    self._clear_layout(child)

    def _scan(self):
        """用**一次** entries 快照现算冲突（列表与覆盖统计必须同源，§13.3）。

        返回 ``(scan, raw, decisions)``：``raw`` 是这次扫描用的那份原始盘面，调用
        方必须用它渲染其余部分（候选状态校验、已封存计数）——同一个页签里再读
        一次盘就会与冲突列表/already-封存数不同源。
        """
        from .memory_recall import detect_conflicts

        raw = self.memory.load_raw() or []
        decisions = self.memory.load_decisions()
        return detect_conflicts(raw, dismissed=decisions.dismissed), raw, decisions

    @staticmethod
    def _coverage_text(coverage) -> str:
        detail = "、".join(
            f"{LAYER_LABELS.get(layer, layer)} {scanned}/{total}"
            for layer, (scanned, total) in coverage.per_layer.items() if total)
        return DREAM_TEXT_COVERAGE.format(
            per_layer=PAIRWISE_SCAN_PER_LAYER, detail=detail)

    def _reload_dream(self) -> None:
        """重建「整理」页签：状态摘要 + 候选合并窗口 + 现算冲突 + 操作按钮。"""
        layout = self.dream_layout
        self._clear_layout(layout)
        state = self.memory.read_state()
        summary = QLabel(self._last_run_text(state), self.dream_page)
        summary.setObjectName("chat-memory-dream-summary")
        summary.setWordWrap(True)
        layout.addWidget(summary)

        condition = QLabel(
            "下次条件：离开 3h 且没有在进行的对话；距上次 ≥24h", self.dream_page)
        condition.setObjectName("chat-memory-dream-condition")
        condition.setWordWrap(True)
        condition.setStyleSheet("color: rgba(140,140,140,0.95); font-size: 11px;")
        layout.addWidget(condition)

        if state.raw.get("over_limit"):
            over = state.raw["over_limit"]
            history = QLabel(
                DREAM_TEXT_OVER_LIMIT.format(
                    when=str(over.get("at", ""))[:16].replace("T", " "),
                    before=over.get("before", 0),
                    max_entries=over.get("max_entries", 0)),
                self.dream_page)
            history.setObjectName("chat-memory-dream-over-limit")
            history.setWordWrap(True)
            layout.addWidget(history)

        # 冲突：现算（列表 + 覆盖文案同源）；三句话互不替代
        scan = None
        scan_error = False
        raw: list[dict] = []
        decisions = None
        try:
            scan, raw, decisions = self._scan()
        except Exception:  # noqa: BLE001 - 冲突只是显示层，算不出来不影响整理
            scan_error = True
            try:
                raw = self.memory.load_raw() or []
            except Exception:  # noqa: BLE001
                raw = []
        coverage_label = None
        if scan_error:
            coverage_label = QLabel(DREAM_TEXT_SCAN_FAILED, self.dream_page)
            coverage_label.setObjectName("chat-memory-dream-scan-failed")
        elif scan.coverage.truncated:
            coverage_label = QLabel(self._coverage_text(scan.coverage), self.dream_page)
            coverage_label.setObjectName("chat-memory-dream-coverage")
        if coverage_label is not None:
            coverage_label.setWordWrap(True)
            layout.addWidget(coverage_label)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        allowed, _reason = self._dream_action_available()
        self.dream_preview_btn = QPushButton(DREAM_BUTTON_PREVIEW, self.dream_page)
        self.dream_preview_btn.clicked.connect(self._preview_dream)
        self.dream_preview_btn.setEnabled(allowed)
        actions.addWidget(self.dream_preview_btn)
        self.dream_execute_btn = QPushButton(DREAM_BUTTON_EXECUTE, self.dream_page)
        self.dream_execute_btn.setEnabled(False)
        self.dream_execute_btn.clicked.connect(self._execute_dream)
        actions.addWidget(self.dream_execute_btn)
        self.dream_undo_btn = QPushButton(DREAM_BUTTON_UNDO, self.dream_page)
        self.dream_undo_btn.setProperty("variant", "ghost")
        self.dream_undo_btn.setEnabled((self.memory.dream_dir / "pre-dream.json").exists())
        self.dream_undo_btn.clicked.connect(self._undo_dream)
        actions.addWidget(self.dream_undo_btn)
        actions.addStretch(1)
        layout.addLayout(actions)

        self.dream_plan_label = QLabel("", self.dream_page)
        self.dream_plan_label.setObjectName("chat-memory-dream-plan")
        self.dream_plan_label.setWordWrap(True)
        layout.addWidget(self.dream_plan_label)

        entries = raw
        by_id = {str(entry.get("id", "")): entry for entry in entries}

        # 候选提示：state 里存的是**上一次 run 的窗口**，但显示前必须按当前盘面
        # 再校验一遍（§10.2-S2 / §7.4 末条）——否则「点过忽略的建议还在」「已被
        # 改过的候选还能点合并」。判据与提交时同一个 ``hint_current``。
        suggestions = self.memory.current_suggestions(
            list(state.suggestions), entries, decisions)
        title = QLabel(f"建议合并（本轮 {len(suggestions)} 组）", self.dream_page)
        title.setObjectName("chat-memory-dream-hints-title")
        title.setStyleSheet("font-weight: 600; margin-top: 6px;")
        layout.addWidget(title)
        for row in suggestions:
            layout.addWidget(self._hint_row(row))
        note = QLabel(DREAM_TEXT_HINT_WINDOW_NOTE, self.dream_page)
        note.setObjectName("chat-memory-dream-hints-note")
        note.setWordWrap(True)
        note.setStyleSheet("color: rgba(140,140,140,0.95); font-size: 11px;")
        layout.addWidget(note)

        pairs = list(scan.pairs) if scan is not None and not scan_error else []
        conflict_title = QLabel(
            f"疑似冲突（{len(pairs)} 组）" if pairs else "疑似冲突", self.dream_page)
        conflict_title.setObjectName("chat-memory-dream-conflicts-title")
        conflict_title.setStyleSheet("font-weight: 600; margin-top: 6px;")
        layout.addWidget(conflict_title)
        shown = pairs[:DISPLAY_CONFLICT_TOP]
        for pair in shown:
            layout.addWidget(self._conflict_row(pair, by_id))
        if len(pairs) > len(shown):
            more = QLabel(f"还有 {len(pairs) - len(shown)} 组", self.dream_page)
            more.setObjectName("chat-memory-dream-conflicts-more")
            layout.addWidget(more)
        truncated = scan is not None and not scan_error and scan.coverage.truncated
        if not pairs and not scan_error and not truncated:
            # 只有「扫描范围完整且结果为空」才允许说这句
            none_label = QLabel(DREAM_TEXT_NO_CONFLICT, self.dream_page)
            none_label.setObjectName("chat-memory-dream-no-conflict")
            layout.addWidget(none_label)
        manual_note = QLabel(DREAM_TEXT_MANUAL_NOTE, self.dream_page)
        manual_note.setObjectName("chat-memory-dream-manual-note")
        manual_note.setWordWrap(True)
        manual_note.setStyleSheet("color: rgba(140,140,140,0.95); font-size: 11px;")
        layout.addWidget(manual_note)
        archived_count = sum(1 for entry in entries if is_archived(entry))
        archived_note = QLabel(f"已封存（{archived_count}）—— 在「记忆」页签里可恢复",
                               self.dream_page)
        archived_note.setObjectName("chat-memory-dream-archived")
        layout.addWidget(archived_note)
        layout.addStretch(1)

    def _last_run_text(self, state) -> str:
        if state.last_run_at is None:
            return DREAM_TEXT_NEVER_RUN
        result = state.raw.get("last_result") or {}
        committed = result.get("committed") or {}
        when = state.last_run_at.strftime("%m-%d %H:%M")
        return DREAM_TEXT_LAST_RUN.format(
            when=when,
            merged=committed.get("merge", 0),
            archived=int(committed.get("archive_fact", 0))
            + int(committed.get("archive_topic", 0)),
            fact=committed.get("archive_fact", 0),
            topic=committed.get("archive_topic", 0),
        )

    def _hint_row(self, row: dict) -> QWidget:
        box = QWidget(self.dream_page)
        layout = QHBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        text = QLabel(f"「{row.get('text_a', '')}」 / 「{row.get('text_b', '')}」", box)
        text.setWordWrap(True)
        layout.addWidget(text, 1)
        score = QLabel(f"相似 {float(row.get('score', 0) or 0):.2f}", box)
        score.setStyleSheet("color: rgba(140,140,140,0.95); font-size: 11px;")
        layout.addWidget(score, 0)
        merge_btn = QPushButton("合并", box)
        merge_btn.setObjectName(f"chat-memory-dream-merge-{row.get('key', '')}")
        merge_btn.clicked.connect(
            lambda _checked=False, item=dict(row): self._merge_hint(item))
        layout.addWidget(merge_btn)
        ignore_btn = QPushButton("忽略", box)
        ignore_btn.setObjectName(f"chat-memory-dream-ignore-{row.get('key', '')}")
        ignore_btn.setProperty("variant", "ghost")
        ignore_btn.clicked.connect(
            lambda _checked=False, item=dict(row): self._ignore_hint(item))
        layout.addWidget(ignore_btn)
        return box

    def _conflict_row(self, pair, by_id) -> QWidget:
        box = QWidget(self.dream_page)
        layout = QHBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        left = by_id.get(pair.a, {})
        right = by_id.get(pair.b, {})
        text = QLabel(
            f"⚠「{str(left.get('text', ''))[:40]}」 / "
            f"「{str(right.get('text', ''))[:40]}」", box)
        text.setWordWrap(True)
        layout.addWidget(text, 1)
        for label, keep, drop in (("保留左", pair.a, pair.b), ("保留右", pair.b, pair.a)):
            button = QPushButton(label, box)
            button.setObjectName(f"chat-memory-dream-keep-{keep}-{drop}")
            button.setProperty("variant", "ghost")
            button.clicked.connect(
                lambda _checked=False, drop_id=drop: self._keep_side(drop_id))
            layout.addWidget(button)
        dismiss = QPushButton("都留着", box)
        dismiss.setObjectName(f"chat-memory-dream-dismiss-{pair.key}")
        dismiss.setProperty("variant", "ghost")
        dismiss.clicked.connect(
            lambda _checked=False, item=pair: self._dismiss_conflict(item, by_id))
        layout.addWidget(dismiss)
        return box

    # ------------------------------------------------------------ 整理动作
    def _preview_dream(self) -> None:
        """dry-run：只算计划、显示计数，一个字节都不写（E4）。"""
        from .memory_dream import preview

        try:
            plan = preview(self.memory, config=getattr(self, "_config", None) or {},
                           now=datetime.now().astimezone())
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "整理失败", f"计算整理计划失败：{exc}")
            return
        self._pending_plan = plan
        summary = plan.summary()
        text = (f"计划 {len(plan.merges)} 项合并 · {len(plan.archives)} 项封存"
                f"（本轮还有 {summary['hints']} 组合并建议）")
        if plan.remaining_merges:
            text += f"，另有 {plan.remaining_merges} 组留到下次"
        self.dream_plan_label.setText(text)
        # 只有候选（没有 merge/archive）也是一次**有效执行**：它落 state 里的本轮
        # 候选窗口并推进轮换账本（§20.2 空计划路径）。旧实现按 is_empty() 禁用，
        # 于是"库里只有候选"时手动整理永远走不通——预览又不写 state，候选列表
        # 只读 state，用户点了两次仍然什么都看不到。
        self.dream_execute_btn.setEnabled(not plan.is_empty() or bool(plan.hints))

    def _execute_dream(self) -> None:
        from .memory_dream import apply_manual

        plan = self._pending_plan
        if plan is None:
            return
        # 执行前**重新**过一遍手动门控（§6.5）：预览是几秒/几分钟前的事，
        # 期间对话可能已经在飞（正在回复/正在提炼）——那时不该去读改写记忆。
        allowed, reason = self._dream_action_available()
        if not allowed:
            detail = (DREAM_TEXT_BUSINESS_BUSY if reason in (
                "inflight_chat", "inflight_extract") else f"原因：{reason}")
            QMessageBox.warning(self, "整理未执行", detail)
            return
        result = apply_manual(self.memory, plan, now=datetime.now().astimezone())
        skipped = sum(result.skipped.values())
        if result.reason == "ok":
            message = f"已整理：合并 {result.committed.get('merge', 0)} 项"
            if skipped:
                message += f"，因记忆在此期间被修改跳过 {skipped} 项"
            QMessageBox.information(self, "整理完成", message)
        elif result.reason == "inflight_dream":
            QMessageBox.warning(self, "整理未执行", "正在整理记忆，请稍后再试。")
        elif result.reason == "noop" and result.suggestions:
            # 只有候选的那一轮：正文没变，但本轮窗口已经提交（不是"没有内容"）
            QMessageBox.information(
                self, "整理完成",
                DREAM_TEXT_HINT_ONLY_DONE.format(count=len(result.suggestions)))
        elif result.reason == "noop":
            QMessageBox.information(self, "没有可整理的内容", "本次没有需要改动的内容。")
        else:
            QMessageBox.warning(self, "整理未完成",
                                f"原因：{result.reason}；记忆文件可能正被占用。")
        self._pending_plan = None
        #: 配置来源（手动整理的阈值与门控用）；独立使用对话框时为空 dict。
        self._config = None
        self._reload()
        self._reload_dream()

    def _undo_dream(self) -> None:
        result = self.memory.undo_dream()
        status = result.get("status")
        if status == "ok":
            QMessageBox.information(self, "已撤销", "已恢复整理前的内容。")
        elif status == "noop":
            QMessageBox.information(self, "无需撤销", result.get("detail", ""))
        elif status == "no_snapshot":
            QMessageBox.information(self, "没有可撤销的整理", "当前没有整理快照。")
        else:
            QMessageBox.warning(self, "撤销被拒绝", result.get("detail", ""))
        self._reload()
        self._reload_dream()

    def _merge_hint(self, row: dict) -> None:
        """用户确认的合并：走同一条 apply_dream（origin=user_confirmed）。

        三步都必须在**当前盘面**上重算，一条都不能省：
        ① 候选行本身（``hint_current``：id 还在、digest 还对得上、没被忽略、
           资格仍成立）；
        ② 展示期 digest **随动作进锁**（``hint_digests``），存储层两段各核一次
           ——从"用户看到"到"点下去"之间内容被改过，就不许拿旧候选删新内容；
        ③ winner 按 §7.6-3 的同一规则现算（表二异态取活跃方）。

        与「执行」同一个手动门控（§6.5）：候选行是页签渲染时算的，点下去时对话
        可能已经在飞（正在回复 / 正在提炼），那时不该去读改写记忆。
        """
        from .memory_dream import (
            MergeOp, apply_manual, build_plan, entry_ref, hint_current, hint_from_row,
        )

        allowed, reason = self._dream_action_available()
        if not allowed:
            detail = (DREAM_TEXT_BUSINESS_BUSY if reason in (
                "inflight_chat", "inflight_extract") else f"原因：{reason}")
            QMessageBox.warning(self, "合并未执行", detail)
            return
        raw = self.memory.load_raw() or []
        index = {str(entry.get("id", "")): entry for entry in raw}
        decisions = self.memory.load_decisions()
        hint = hint_from_row(row)
        if hint is None or hint_current(
                hint, index, ignored=decisions.ignored) is not None:
            QMessageBox.information(self, "记忆已变化", DREAM_TEXT_STALE_HINT)
            self._reload_dream()
            return
        left = index[hint.a]
        right = index[hint.b]
        winner, loser = self._pick_hint_winner(left, right)
        op = MergeOp(
            winner=str(winner.get("id", "")),
            losers=(str(loser.get("id", "")),),
            origin="user_confirmed",
            score=float(row.get("score", 0) or 0),
            pair_key=str(row.get("key", "")),
            expect=(entry_ref(left), entry_ref(right)),
            hint_digests=((hint.a, hint.a_digest), (hint.b, hint.b_digest)),
        )
        plan = build_plan(raw, now=datetime.now().astimezone(),
                          config=getattr(self, "_config", None) or {},
                          decisions=decisions)
        plan.merges = [op]
        plan.archives = []
        result = apply_manual(self.memory, plan, now=datetime.now().astimezone())
        if result.reason != "ok":
            # 成功不弹窗（单条动作，列表刷新本身就是反馈）；失败必须说清是
            # "内容变了"还是别的（不允许静默什么都不做）
            detail = DREAM_TEXT_STALE_HINT if result.skipped else f"原因：{result.reason}"
            QMessageBox.warning(self, "合并未完成", detail)
        self._reload()
        self._reload_dream()

    @staticmethod
    def _pick_hint_winner(left: dict, right: dict) -> tuple[dict, dict]:
        """候选对的 winner：归档态异态时取活跃方，否则 manual → hits → 更新。"""
        from .memory_dream import pick_winner

        chosen = pick_winner([left, right])
        if chosen is None or str(left.get("id", "")) == chosen:
            return left, right
        return right, left

    def _ignore_hint(self, row: dict) -> None:
        pair = {"a": row.get("a", ""), "b": row.get("b", ""),
                "a_digest": row.get("a_digest", ""), "b_digest": row.get("b_digest", "")}
        self.memory.record_decision("ignored", str(row.get("key", "")), pair=pair)
        self._reload_dream()

    def _dismiss_conflict(self, pair, by_id) -> None:
        from .memory_recall import text_digest

        left = by_id.get(pair.a, {})
        right = by_id.get(pair.b, {})
        self.memory.record_decision(
            "dismissed", pair.key,
            pair={"a": pair.a, "b": pair.b,
                  "a_digest": text_digest(left.get("text", "")),
                  "b_digest": text_digest(right.get("text", ""))})
        self._reload_dream()

    def _keep_side(self, drop_id: str) -> None:
        """「保留左/右」= 删掉另一条（走 remove，不写裁决，§7.5.3 末条）。

        删掉的那条同样**不可撤销**（同 `_delete_entry`：`remove` 真删、`undo_dream`
        撤不回来），而且候选行只显示 40 字截断——所以先确认，并把要删的那一条**完整**
        写进框里：凭半句话决定删哪条不算知情。文案说的是「保留另一条、删掉这一条」，
        与列表行的「删除这条记忆」不是同一句话。
        """
        text = self._entry_text(drop_id)
        answer = QMessageBox.question(
            self,
            "删除另一条记忆",
            f"保留的那一条会留着，这一条会被删掉，删了找不回来。\n\n「{text}」",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if not self.memory.remove(drop_id):
            QMessageBox.warning(self, "删除失败", "记忆文件正被占用，请稍后再试。")
        self._reload()
        self._reload_dream()

    def _clear_all(self) -> None:
        entries = self.memory.load()
        if not entries:
            return
        answer = QMessageBox.question(
            self,
            "清空全部记忆",
            f"确定删除全部 {len(entries)} 条记忆吗？此操作不可撤销。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        # clear() 返回本次是否真的清空：拿不到跨进程锁（主进程正在写）= 这次没清，
        # 必须如实提示，不能无条件报"已清空"（同 proactive_memory 设置页口径）。
        # 失败原因分两种（拿不到锁 / .dream/ 残留），必须原样报出来——把它们混成
        # 一句"文件正被占用"会让用户以为重试就行，而残留的那次重试也没用。
        if not self.memory.clear():
            detail = self.memory.last_clear_detail or "记忆文件正被占用，请稍后再试。"
            QMessageBox.warning(self, "记忆清空失败", detail)
        self._reload()
        self._reload_dream()
