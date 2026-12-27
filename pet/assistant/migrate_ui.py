# -*- coding: utf-8 -*-
"""面板里的**旧数据迁移入口**（R2-Final 任务 A）：预览 → 明确两步 → 导入，进度/结果/拒绝项都在页内。

L2 阅读顺序：先说来源、只读预览与动作，再给结果/拒绝项；三条完整目录（旧数据目录、导入束目录、
执行引擎数据库）默认收在可展开的「路径明细」里，展开后逐条可选中、可复制完整路径。

S 批次返回：从「设置 · 高级」进入时页首有「返回高级」（Esc 亦可），回到高级页后诊断组保持
展开、焦点落回迁移入口；键盘 Tab 只在迁移页可见控件与页头返回按钮间循环，Enter/Space 可激活。

为什么是独立模块：`panel.py` 的骨架预算（`test_architecture.ASSISTANT_PANEL_PY_LINE_BUDGET`）
只允许面板留几行钩子；"迁移这一页长什么样、按钮什么时候能点、结果怎么排"是**新职责**。

三条不变量（对应任务要求，也对应 `harness_import` 的四条纪律）：

1. **只有一套迁移逻辑**：本模块**不** import `harness_migration`，也不自己折叠/建束/校验；
   它只调 `harness_import.run(...)` 并显示它给的 `MigrationReport`。拒绝项、计数、`bundleId`
   全部来自那一份报告——界面不重算，也就不可能与真判定不一致。
2. **默认只预览**：进页面先看事实；`预览（dry-run）` 只读旧数据、一个字节都不写。
   `开始导入` 要**两次明确点击**（第一次把按钮换成"确认导入"），且导入成功后不再自动重跑。
3. **服务在跑就拒绝**：`harness_import.service_running()` 非空时，导入按钮直接禁用并写出
   原因（要用户先停掉正在跑的会话）；点了也只得到同一句话——不杀进程、不排队、不降级。

线程模型：迁移是阻塞 IO（读旧树 + 建束 + 起 `pet-harness import` 子进程），一律放到工作线程，
结果经 Qt 信号排队回 GUI 线程；页面被关掉/重建后**迟到结果不落地**（`_token` 自增）。
worker 侧只有 `qt_delivery.live_signal` 造的两个投递口（weakref，**不持有**本页）：
页面先被销毁时那一次结局记一句丢弃，线程里不会出现 `RuntimeError`。
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .. import qt_delivery
from . import harness_import
from . import theme
from .settings_host import (
    KeyboardScope,
    _collect_focusables,
    _is_tab_target,
    _scroll_into_view,
)

log = logging.getLogger(__name__)

#: 页内四个阶段的显示名（与 `harness_import.STEPS` 一一对应，顺序即执行顺序）。
STEP_LABELS = {
    harness_import.STEP_PLAN: "读取旧数据",
    harness_import.STEP_BUILD: "建立导入束",
    harness_import.STEP_VERIFY: "校验导入束",
    harness_import.STEP_IMPORT: "写入执行引擎",
}
STEP_ORDER = tuple(harness_import.STEPS)

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"

STATUS_IDLE = "还没有开始：预览只读旧数据，不写任何东西。"
STATUS_PREVIEWING = "正在读取旧数据（dry-run，不写任何东西）…"
STATUS_APPLYING = "正在导入（建束 → 校验 → 写入会话库）…"
STATUS_NOT_APPLY_CANDIDATE = "先预览一次：没看过清单就不许写。"

#: 二次确认的措辞（第一次点击之后按钮就长这样）。
APPLY_LABEL = "开始导入"
APPLY_ARMED_LABEL = "确认导入（会写入执行引擎 数据）"
PREVIEW_LABEL = "预览（dry-run）"
CANCEL_LABEL = "取消"
BACK_LABEL = "返回高级"
BACK_ACCESSIBLE = "返回高级设置"
BACK_HINT = "回到设置 · 高级（Esc 也可以；迁移结果与拒绝项会保留）"

#: 来源摘要与路径明细的措辞：读取顺序先说来源/只读/下一步，三条完整目录收在明细里。
INTRO_TEXT = (
    "把旧版助手留下的会话、回合账本与任务记录，一次性导入 会话库。"
    "旧数据只读：导入读的是副本，原文件一个字节都不动。"
    "先预览看清清单，再明确点击导入。")
SOURCE_SUMMARY_TEXT = (
    "旧版助手数据（只读）：会话、回合账本与任务记录；预览不写任何东西。")
PATHS_TOGGLE_CLOSED = "展开路径明细"
PATHS_TOGGLE_OPEN = "收起路径明细"
PATHS_TOGGLE_HINT = (
    "展开查看旧数据目录、导入束目录与执行引擎数据库的完整路径，可逐条复制")
COPY_LABEL = "复制"
COPY_NOTE_TEMPLATE = "已复制完整路径（{}）"
FACT_TITLES = (
    ("source", "旧数据目录"),
    ("bundle", "导入束目录"),
    ("store", "执行引擎数据库"),
)
_SOURCE_CARD_STYLE = (
    f"QFrame#assistant-migrate-source {{ background: {theme.SIDEBAR_SOFT}; "
    f"border: 1px solid {theme.BORDER}; "
    f"border-radius: {theme.RADIUS_FIELD}px; }}")


def _allow_wrap(label: QLabel) -> QLabel:
    """长路径/长结果要按可用宽折行，不许把页面撑出横向滚动条。"""
    label.setWordWrap(True)
    label.setMinimumWidth(0)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


def _owns_service_process(assistant) -> bool:
    """这条 profile 上的 执行引擎是不是**本进程**起的（只有这种才能为导入停下它）。

    判据取 supervisor 自己的簿记（`_owned`：pid → 子进程），而不是 lease 的 `owned_process`
    属性——同一个进程里第二次取连接拿到的是 `mode="shared"`，那个属性会说"不归我"，
    但进程确实是本进程 spawn 的。取不到任何证据时按"不归我"处理（fail-closed）。
    """
    profile = str(getattr(assistant, "profile_id", "") or "")
    supervisor = getattr(assistant, "_supervisor", None)
    owned = getattr(supervisor, "_owned", None)
    if not profile or not isinstance(owned, dict):
        return False
    root = getattr(assistant, "root", None)
    wanted_root = None
    if root is not None:
        try:
            from ..harness_client.transport import canonical_store_root

            wanted_root = canonical_store_root(root)
        except Exception:  # noqa: BLE001 - 比不出根时只按 profile 找
            wanted_root = None
    candidates = []
    for key, value in owned.items():
        if isinstance(key, tuple):
            if key[0] != profile:
                continue
            if wanted_root is not None and key[1] and key[1] != wanted_root:
                continue
            candidates.append(value)
        elif key == profile:
            candidates.append(value)
    if not candidates:
        return False
    for process in candidates:
        alive = getattr(process, "alive", None)
        try:
            if (bool(alive()) if callable(alive) else True):
                return True
        except Exception:  # noqa: BLE001 - 问不出来就当不归我
            return True
    return False


class _Signals(QObject):
    """工作线程 → GUI 线程的两条通道（只投递，不判断）。

    `finished` 带上本次运行的令牌：令牌的比较放到 GUI 线程做（`_on_finished`），
    worker 帧里因此连 `self._token` 都不用读——页面先死时它只记一句丢弃。
    """

    progressed = Signal(str)
    finished = Signal(object, int)


class MigrationSurface(QWidget):
    """旧数据迁移页的正文字面（整页由面板的辅助页骨架托管）。"""

    def __init__(self, config, parent: QWidget | None = None, *,
                 runner=None, service_probe=None, lane=None, busy_probe=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-migrate")
        self.config = config
        #: 迁移入口只有一个（`harness_import.run`）；测试可替换它，但**替换的仍是同一个入口**。
        self._runner = runner if runner is not None else harness_import.run
        self._service_probe = (service_probe if service_probe is not None
                               else harness_import.service_running)
        #: 面板自己的 Harness 接线（惰性取：`lane()` 返回 `HarnessLane` 或 None）。
        #: 为什么需要它：默认引擎是 pipe，**面板一列出会话就会起一个服务**——不带这条，
        #: "服务在跑"这条门禁会被产品自己永远踩住，迁移入口等于不可用。
        self._lane = lane
        #: 有没有回合在跑（有的话不许为了迁移去停服务）。
        self._busy_probe = busy_probe
        self._own_note = ""
        self._signals = _Signals(self)
        self._signals.progressed.connect(self._on_progress)
        self._signals.finished.connect(self._on_finished)
        self._token = 0
        self._busy = False
        self._armed = False
        self._report = None
        self._steps: dict[str, str] = {step: PENDING for step in STEP_ORDER}
        self._refusal = ""
        self._apply_assistant = None
        self._status = STATUS_IDLE
        self._started_at = 0.0
        self._started_apply = False
        self._errors: list[str] = []
        self._rejects: list[dict] = []
        self._paths_open = False
        self.copy_buttons: dict[str, QPushButton] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self.back_button = self._button(BACK_LABEL, "assistant-migrate-back")
        self.back_button.setProperty("variant", "small")
        self.back_button.setAccessibleName(BACK_ACCESSIBLE)
        self.back_button.setToolTip(BACK_HINT)
        self.back_button.setAccessibleDescription(BACK_HINT)
        self.back_button.clicked.connect(self._on_back_clicked)
        layout.addWidget(self.back_button, 0, Qt.AlignmentFlag.AlignLeft)

        intro = QLabel(INTRO_TEXT, self)
        intro.setObjectName("assistant-migrate-intro")
        intro.setFont(theme.sans_font(theme.BODY_PX))
        _allow_wrap(intro)
        layout.addWidget(intro)

        self.source_card = QFrame(self)
        self.source_card.setObjectName("assistant-migrate-source")
        self.source_card.setStyleSheet(_SOURCE_CARD_STYLE)
        source_layout = QVBoxLayout(self.source_card)
        source_layout.setContentsMargins(12, 10, 12, 10)
        source_layout.setSpacing(4)
        source_caption = QLabel("来源", self.source_card)
        source_caption.setObjectName("assistant-migrate-fact-caption")
        source_caption.setFont(theme.sans_font(theme.AUX_PX))
        source_layout.addWidget(source_caption)
        self.source_summary = QLabel(SOURCE_SUMMARY_TEXT, self.source_card)
        self.source_summary.setObjectName("assistant-migrate-source-summary")
        self.source_summary.setFont(theme.sans_font(theme.AUX_PX))
        _allow_wrap(self.source_summary)
        source_layout.addWidget(self.source_summary)
        layout.addWidget(self.source_card)

        self.actions_row = QWidget(self)
        row = QHBoxLayout(self.actions_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.preview_button = self._button(PREVIEW_LABEL, "assistant-migrate-preview")
        self.preview_button.clicked.connect(self.run_preview)
        self.apply_button = self._button(APPLY_LABEL, "assistant-migrate-apply")
        self.apply_button.clicked.connect(self.run_apply)
        self.cancel_button = self._button(CANCEL_LABEL, "assistant-migrate-cancel")
        self.cancel_button.clicked.connect(self.disarm)
        self.refresh_button = self._button("重新检查", "assistant-migrate-refresh")
        self.refresh_button.clicked.connect(self.activate)
        row.addWidget(self.preview_button)
        row.addWidget(self.apply_button)
        row.addWidget(self.cancel_button)
        row.addWidget(self.refresh_button)
        row.addStretch(1)
        layout.addWidget(self.actions_row)

        self.status_label = QLabel(STATUS_IDLE, self)
        self.status_label.setObjectName("assistant-migrate-status")
        self.status_label.setFont(theme.sans_font(theme.AUX_PX))
        _allow_wrap(self.status_label)
        layout.addWidget(self.status_label)

        self.steps_row = QWidget(self)
        steps_layout = QHBoxLayout(self.steps_row)
        steps_layout.setContentsMargins(0, 0, 0, 0)
        steps_layout.setSpacing(8)
        self.step_labels: dict[str, QLabel] = {}
        for step in STEP_ORDER:
            chip = QLabel(f"{STEP_LABELS[step]}·待", self.steps_row)
            chip.setObjectName("assistant-migrate-step")
            chip.setFont(theme.sans_font(theme.AUX_PX))
            self.step_labels[step] = chip
            steps_layout.addWidget(chip)
        steps_layout.addStretch(1)
        layout.addWidget(self.steps_row)

        self.result_label = QLabel("", self)
        self.result_label.setObjectName("assistant-migrate-result")
        self.result_label.setTextFormat(Qt.TextFormat.PlainText)
        self.result_label.setFont(theme.sans_font(theme.BODY_PX))
        _allow_wrap(self.result_label)
        self.result_label.hide()
        layout.addWidget(self.result_label)

        self.rejects_caption = QLabel("", self)
        self.rejects_caption.setObjectName("assistant-migrate-rejects-caption")
        self.rejects_caption.setFont(theme.sans_font(theme.AUX_PX))
        _allow_wrap(self.rejects_caption)
        self.rejects_caption.hide()
        layout.addWidget(self.rejects_caption)

        self.rejects_scroll = QScrollArea(self)
        self.rejects_scroll.setObjectName("assistant-migrate-rejects")
        self.rejects_scroll.setWidgetResizable(True)
        self.rejects_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.rejects_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.rejects_body = QWidget()
        self.rejects_layout = QVBoxLayout(self.rejects_body)
        self.rejects_layout.setContentsMargins(0, 0, 0, 0)
        self.rejects_layout.setSpacing(4)
        self.rejects_layout.addStretch(1)
        self.rejects_scroll.setWidget(self.rejects_body)
        self.rejects_scroll.setMaximumHeight(190)
        self.rejects_scroll.hide()
        layout.addWidget(self.rejects_scroll)
        self._reject_labels: list[QLabel] = []

        self.paths_toggle = QPushButton(PATHS_TOGGLE_CLOSED, self)
        self.paths_toggle.setObjectName("assistant-migrate-paths-toggle")
        self.paths_toggle.setProperty("variant", "small")
        self.paths_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.paths_toggle.setAutoDefault(False)
        self.paths_toggle.setDefault(False)
        self.paths_toggle.setCheckable(True)
        self.paths_toggle.setAccessibleName(PATHS_TOGGLE_CLOSED)
        self.paths_toggle.setAccessibleDescription(PATHS_TOGGLE_HINT)
        self.paths_toggle.setToolTip(PATHS_TOGGLE_HINT)
        self.paths_toggle.toggled.connect(self.set_paths_open)
        layout.addWidget(self.paths_toggle, 0, Qt.AlignmentFlag.AlignLeft)

        self.facts = QFrame(self)
        self.facts.setObjectName("assistant-migrate-facts")
        facts_layout = QGridLayout(self.facts)
        facts_layout.setContentsMargins(12, 10, 12, 10)
        facts_layout.setHorizontalSpacing(10)
        facts_layout.setVerticalSpacing(6)
        facts_layout.setColumnStretch(1, 1)
        self.source_value = self._fact_row(facts_layout, 0, "source", "旧数据目录")
        self.bundle_value = self._fact_row(facts_layout, 1, "bundle", "导入束目录")
        self.store_value = self._fact_row(facts_layout, 2, "store", "执行引擎数据库")
        self.facts.hide()
        layout.addWidget(self.facts)

        self.copy_note = QLabel("", self)
        self.copy_note.setObjectName("assistant-migrate-copy-note")
        self.copy_note.setFont(theme.sans_font(theme.AUX_PX))
        _allow_wrap(self.copy_note)
        self.copy_note.hide()
        layout.addWidget(self.copy_note)

        layout.addStretch(1)
        self._keyboard_scope = KeyboardScope(
            self, contains=self._key_contains, order=self._key_order,
            escape=self._key_escape)
        self.activate()

    # ------------------------------------------------------------ 键盘范围与返回
    def _settings_home(self):
        """从面板页栈找到设置宿主（迁移入口开在设置·高级里时才有）。"""
        node = self.parentWidget()
        while node is not None:
            if callable(getattr(node, "open_settings", None)):
                host = getattr(node, "settings_host", None)
                if host is not None:
                    return node, host
                return None
            node = node.parentWidget()
        return None

    def _panel_back_button(self):
        node = self.parentWidget()
        while node is not None:
            getter = getattr(node, "page_back_button", None)
            if callable(getter):
                try:
                    return getter()
                except Exception:  # noqa: BLE001
                    return None
            node = node.parentWidget()
        return None

    def _refresh_back_button(self) -> None:
        self.back_button.setVisible(self._settings_home() is not None)

    def _bind_page_scroll(self) -> None:
        node = self.parentWidget()
        while node is not None:
            if isinstance(node, QScrollArea) and node.objectName() == "assistant-page-scroll":
                node.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                node.viewport().setFocusPolicy(Qt.FocusPolicy.NoFocus)
                break
            node = node.parentWidget()

    def _key_contains(self, watched: QWidget) -> bool:
        if watched is self or self.isAncestorOf(watched):
            return True
        back = self._panel_back_button()
        return bool(back is not None and watched is back and back.isVisible())

    def _key_order(self) -> list[QWidget]:
        targets: list[QWidget] = []
        seen: set[int] = set()

        def add(widget, *, scope):
            if widget is None or id(widget) in seen:
                return
            if not _is_tab_target(widget, scope=scope):
                return
            seen.add(id(widget))
            targets.append(widget)

        add(self._panel_back_button(), scope=None)
        for widget in _collect_focusables(self, scope=self):
            add(widget, scope=self)
        return targets

    def _key_escape(self, watched: QWidget) -> bool:
        if self._settings_home() is not None:
            return self.return_to_settings()
        return False

    def _on_back_clicked(self, _checked: bool = False) -> None:
        self.return_to_settings()

    def return_to_settings(self) -> bool:
        """回到「设置 · 高级」并把焦点放回迁移入口；迁移结果与拒绝项不动。"""
        home = self._settings_home()
        if home is None:
            return False
        panel, host = home
        try:
            if panel.current_page() != "settings":
                panel.open_settings()
            host.select("drawer")
            drawer = getattr(panel, "settings_drawer", None)
            if drawer is not None:
                groups = getattr(drawer, "groups", ())
                if len(groups) > 2 and not groups[2].detail_open():
                    groups[2].set_detail_open(True)
                button = drawer.findChild(QPushButton, "assistantMigrationBtn")
                if button is not None:
                    button.setFocus(Qt.FocusReason.OtherFocusReason)
                    _scroll_into_view(button)
                    QTimer.singleShot(
                        0, button, lambda widget=button: _scroll_into_view(widget))
            return True
        except Exception:  # noqa: BLE001 - 返回失败按未处理，交给面板默认出口
            log.info("迁移页返回高级失败（忽略）", exc_info=True)
            return False

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._refresh_back_button()
        self._bind_page_scroll()

    # ------------------------------------------------------------ 版面小件
    def _fact_row(self, grid: QGridLayout, row: int, key: str, title: str) -> QLabel:
        caption = QLabel(title, self.facts)
        caption.setObjectName("assistant-migrate-fact-caption")
        caption.setFont(theme.sans_font(theme.AUX_PX))
        value = QLabel("", self.facts)
        value.setObjectName("assistant-migrate-fact-value")
        value.setFont(theme.sans_font(theme.AUX_PX))
        value.setTextFormat(Qt.TextFormat.PlainText)
        value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        value.setWordWrap(True)
        value.setMinimumWidth(0)
        value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        copy = QPushButton(COPY_LABEL, self.facts)
        copy.setObjectName(f"assistant-migrate-copy-{key}")
        copy.setProperty("variant", "small")
        copy.setCursor(Qt.CursorShape.PointingHandCursor)
        copy.setAutoDefault(False)
        copy.setDefault(False)
        copy.setAccessibleName(f"复制{title}完整路径")
        copy.setAccessibleDescription(f"把{title}的完整路径复制到剪贴板")
        copy.clicked.connect(lambda _checked=False, k=key: self.copy_path(k))
        self.copy_buttons[key] = copy
        grid.addWidget(caption, row, 0, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(value, row, 1)
        grid.addWidget(copy, row, 2, Qt.AlignmentFlag.AlignTop)
        return value

    def _button(self, text: str, name: str) -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAutoDefault(False)
        button.setDefault(False)
        button.setAccessibleName(text)
        return button

    def _path_label(self, key: str) -> QLabel:
        if key == "source":
            return self.source_value
        if key == "bundle":
            return self.bundle_value
        if key == "store":
            return self.store_value
        raise KeyError(key)

    def _path_title(self, key: str) -> str:
        for candidate, title in FACT_TITLES:
            if candidate == key:
                return title
        raise KeyError(key)

    def paths_open(self) -> bool:
        return bool(self._paths_open)

    def set_paths_open(self, open: bool) -> None:
        open = bool(open)
        self._paths_open = open
        if self.paths_toggle.isChecked() != open:
            self.paths_toggle.blockSignals(True)
            self.paths_toggle.setChecked(open)
            self.paths_toggle.blockSignals(False)
        text = PATHS_TOGGLE_OPEN if open else PATHS_TOGGLE_CLOSED
        self.paths_toggle.setText(text)
        self.paths_toggle.setAccessibleName(text)
        self.facts.setVisible(open)
        if not open:
            self.copy_note.hide()

    def copy_path(self, key: str) -> bool:
        label = self._path_label(key)
        text = label.text()
        if not text:
            return False
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return False
        clipboard.setText(text)
        self.copy_note.setText(COPY_NOTE_TEMPLATE.format(self._path_title(key)))
        self.copy_note.show()
        return True

    # ------------------------------------------------------------ 事实与门禁
    def activate(self) -> None:
        """刷新三处路径与"服务在跑"这条门禁（幂等；进页面/点「重新检查」都走这里）。"""
        self.source_value.setText(str(harness_import.default_source(self.config)))
        self.bundle_value.setText(str(harness_import.default_bundle(self.config)))
        self.store_value.setText(str(harness_import.harness_store(self.config)))
        for label in (self.source_value, self.bundle_value, self.store_value):
            label.setToolTip(label.text())
        if self.copy_note.isVisible():
            self.copy_note.hide()
        self._refresh_gate()
        if self._refusal:
            self.status_label.setText(self._refusal)
        elif self._own_note:
            self.status_label.setText(self._own_note)
        elif self._status in ("", STATUS_IDLE):
            self.status_label.setText(STATUS_IDLE)
        self._sync_buttons()
        self._refresh_back_button()

    def _refresh_gate(self) -> None:
        """算这一次能不能导入：自己的服务（空闲时）可以先停，别人的服务一律拒绝。"""
        self._own_note = ""
        own = self._own_assistant()
        if own is not None:
            live = bool(self._busy_probe is not None and self._busy_probe())
            self._refusal = ("这一轮还在跑：等它结束（或先停下）再迁移——导入要独占同一个 store"
                             if live else "")
            if not live:
                self._own_note = ("面板自己起的 执行引擎会在导入时先停下（导入需要同一个"
                                  " store 的单写者），下次发送会重新起。")
            return
        self._refusal = self._probe_service()

    def _own_assistant(self):
        """面板**自己**那份接线（只认同一个 store 上的那一份；其余一律当"别人的服务"）。"""
        if self._lane is None:
            return None
        try:
            lane = self._lane()
        except Exception:  # noqa: BLE001 - 取不到就是没有
            return None
        try:
            # 直接取属性（不用 `getattr(lane, "…")`）：助手包内这条字符串只许
            # `namespace.py` 写一处，属性名也不借道它（`tests/test_assistant_guards.py`）。
            assistant = lane.assistant
        except AttributeError:
            return None
        if callable(assistant):
            # `HarnessLane.assistant` 是**方法**（惰性建那一份接线，不碰进程）。
            try:
                assistant = assistant()
            except Exception:  # noqa: BLE001 - 建不出来就当没有
                return None
        if assistant is None:
            return None
        try:
            root = Path(str(getattr(assistant, "root", "") or ""))
            store = Path(str(harness_import.harness_store(self.config)))
        except (TypeError, ValueError):
            return None
        if not str(root) or root.resolve() != store.resolve():
            return None
        if not _owns_service_process(assistant):
            # attached / shared：服务是**别人**起的（另一个窗口、headless、用户自己的桌宠），
            # 不是我们能停的 —— 一律当"别人的服务"拒绝，绝不抢别人的单写者。
            return None
        return assistant


    def _probe_service(self) -> str:
        try:
            return str(self._service_probe(self.config) or "")
        except Exception as exc:  # noqa: BLE001 - 探测失败按"可能有服务"处理（fail-closed）
            log.warning("探测 执行引擎是否在跑失败", exc_info=True)
            return f"探测不到 执行引擎的状态（按服务在跑处理）：{exc}"

    def _sync_buttons(self) -> None:
        previewable = not self._busy
        self.preview_button.setEnabled(previewable)
        self.refresh_button.setEnabled(not self._busy)
        # 导入需要：不忙 + 预览过且可导入 + 没有服务在跑。
        candidate = (not self._busy and self._report is not None
                     and bool(getattr(self._report, "ok", False))
                     and not getattr(self._report, "applied", False))
        self.apply_button.setEnabled(bool(candidate and not self._refusal))
        self.apply_button.setText(APPLY_ARMED_LABEL if self._armed else APPLY_LABEL)
        self.apply_button.setProperty("armed", bool(self._armed))
        style = self.apply_button.style()
        if style is not None:
            style.unpolish(self.apply_button)
            style.polish(self.apply_button)
        self.cancel_button.setVisible(self._armed)
        self.cancel_button.setEnabled(self._armed and not self._busy)
        if self._refusal:
            self.apply_button.setToolTip(self._refusal)
            self.apply_button.setAccessibleDescription(self._refusal)
        else:
            self.apply_button.setToolTip("" if candidate else STATUS_NOT_APPLY_CANDIDATE)
            self.apply_button.setAccessibleDescription(
                "" if candidate else STATUS_NOT_APPLY_CANDIDATE)

    # ------------------------------------------------------------ 动作
    def run_preview(self) -> bool:
        """只读预览（dry-run）。返回是否真的发起了。"""
        if self._busy:
            return False
        return self._start(apply=False)

    def arm_apply(self) -> bool:
        """第一次点「开始导入」：把按钮换成确认态，**不写任何东西**。"""
        if self._busy or self._refusal or self._report is None:
            return False
        if not getattr(self._report, "ok", False) or getattr(self._report, "applied", False):
            return False
        self._armed = True
        self.status_label.setText(
            "导入会把这批旧数据写进 会话库（旧文件不动）。"
            "确认之后再点一次「确认导入」。")
        self._sync_buttons()
        return True

    def disarm(self) -> None:
        if not self._armed:
            return
        self._armed = False
        self.status_label.setText("已取消：什么也没写。")
        self._sync_buttons()

    def run_apply(self) -> bool:
        """导入：第一次点击只**武装**，第二次才真跑；有服务在跑一律拒绝。

        被拒的时候**先说原因**（不论这次是第几次点击）：服务在跑这件事可能是在页面打开
        之后才发生的，所以每次点击都重新探测一次端点。
        """
        if self._busy:
            return False
        self._refresh_gate()
        if self._refusal:
            self._armed = False
            self.status_label.setText(self._refusal)
            self._sync_buttons()
            return False
        if not self._armed:
            self.arm_apply()
            return False
        self._armed = False
        return self._start(apply=True)

    def _start(self, *, apply: bool) -> bool:
        self._busy = True
        self._started_apply = bool(apply)
        self._apply_assistant = self._own_assistant() if apply else None
        self._token += 1
        token = self._token
        self._started_at = time.monotonic()
        self._errors = []
        self._rejects = []
        if apply:
            self._steps = {step: PENDING for step in STEP_ORDER}
            self._status = STATUS_APPLYING
        else:
            self._steps = {step: PENDING for step in STEP_ORDER}
            self._status = STATUS_PREVIEWING
        self.status_label.setText(self._status)
        self._render_steps()
        self.result_label.hide()
        self._clear_rejects()
        self._sync_buttons()
        self._spawn(apply=apply, token=token)
        return True

    def _spawn(self, *, apply: bool, token: int) -> None:
        # worker 帧里只有投递口与纯数据：投递口是 weakref 句柄（不持有 `_Signals`，
        # 更不持有本页），`_Signals` 随页面销毁时这一次结局由投递口记一句丢弃。
        post_progress = qt_delivery.live_signal(
            self._signals, "progressed", what="旧数据迁移·进度")
        post_finished = qt_delivery.live_signal(
            self._signals, "finished", what="旧数据迁移·结局")
        runner = self._runner
        config = self.config
        assistant = self._apply_assistant

        def progress(step: str) -> None:
            post_progress(str(step))

        def work() -> None:
            try:
                report = runner(config, apply=apply, progress=progress,
                                assistant=assistant)
            except Exception as exc:  # noqa: BLE001 - 迁移失败必须变成一条可见结果
                report = harness_import.MigrationReport(
                    ok=False, applied=False,
                    errors=(f"{type(exc).__name__}: {exc}",))
            post_finished(report, token)

        thread = threading.Thread(target=work, name="assistant-migrate", daemon=True)
        thread.start()

    # ------------------------------------------------------------ 回调（GUI 线程）
    def _on_progress(self, step: str) -> None:
        if step in self._steps:
            self._steps[step] = DONE
        self._render_steps()
        self.status_label.setText(
            f"{self._status}（已用时 {time.monotonic() - self._started_at:.1f}s）")

    def _on_finished(self, report, token: int) -> None:
        if token != self._token:
            # 上一次运行的迟到结局（页面没重建、但已经又点了一次）：丢掉并留一句。
            log.info("旧数据迁移：第 %s 次运行的结果已不是当前这一次，结果丢弃", token)
            return
        if report is None:
            return
        self._busy = False
        self._report = report
        self._steps = self._steps_from_report(report)
        self._rejects = [dict(item) for item in (getattr(report, "rejects", ()) or ())]
        self._errors = [str(item) for item in (getattr(report, "errors", ()) or ())]
        elapsed = float(getattr(report, "elapsed_ms", 0) or 0) / 1000.0
        if getattr(report, "ok", False):
            verb = ("导入完成" if getattr(report, "applied", False) else "预览完成")
        else:
            verb = "导入失败" if self._started_apply else "预览失败"
        self._status = f"{verb}（{elapsed:.1f}s）"
        self.status_label.setText(self._status)
        self._render_steps()
        self._render_result(report)
        self._render_rejects()
        self._sync_buttons()

    # ------------------------------------------------------------ 渲染
    def _steps_from_report(self, report) -> dict[str, str]:
        done = tuple(getattr(report, "steps", ()) or ())
        states = {step: PENDING for step in STEP_ORDER}
        for step in done:
            states[step] = DONE
        if not getattr(report, "ok", False):
            # 失败落在"下一个没走到的阶段"上：这是"走到哪一步停的"的唯一说法。
            for step in STEP_ORDER:
                if states[step] is PENDING:
                    states[step] = FAILED
                    break
        return states

    def _render_steps(self) -> None:
        marks = {PENDING: "待", RUNNING: "进行中", DONE: "完成", FAILED: "失败"}
        for step in STEP_ORDER:
            state = self._steps.get(step, PENDING)
            label = self.step_labels.get(step)
            if label is None:
                continue
            label.setText(f"{STEP_LABELS[step]}·{marks.get(state, state)}")
            previous = label.property("state")
            if previous != state:
                label.setProperty("state", state)
                style = label.style()
                if style is not None:
                    style.unpolish(label)
                    style.polish(label)

    def _render_result(self, report) -> None:
        lines: list[str] = []
        if getattr(report, "ok", False):
            lines.append("结果：可以导入" if not getattr(report, "applied", False)
                         else "结果：已导入执行引擎")
        else:
            lines.append("结果：没做成")
            for error in self._errors:
                lines.append(f"· {error}")
        plan = dict(getattr(report, "plan", {}) or {})
        counts = dict(plan.get("counts") or {})
        session = dict(counts.get("session") or {})
        journal = dict(counts.get("journal") or {})
        job = dict(counts.get("job") or {})
        lines.append(
            f"会话 {session.get('imported', 0)}/{session.get('files', 0)} 个文件；"
            f"消息 {session.get('messages', 0)} 条；"
            f"回合 {journal.get('imported', 0)}/{journal.get('turns', 0)}（事件 "
            f"{journal.get('events', 0)}）；"
            f"任务 {job.get('imported', 0)}/{job.get('rows', 0)} 行")
        wire = dict(counts.get("wire") or {})
        lines.append(f"可签发事件 {wire.get('mint', 0)} 条；"
                     f"缺必需字段而只能留原文 {wire.get('blocked', 0)} 条；"
                     f"未映射事实 {counts.get('unmappedFacts', 0)} 条")
        bundle_id = str(getattr(report, "bundle_id", "") or "")
        if bundle_id:
            lines.append(f"导入束 {bundle_id}")
        import_report = dict(getattr(report, "import_report", {}) or {})
        if import_report:
            if import_report.get("alreadyImported"):
                lines.append("这次导入是重复的：执行引擎判定同一份束已经导入过，写入 0 条。")
            elif "eventsInserted" in import_report:
                lines.append(f"Harness 写入事件 {import_report.get('eventsInserted')} 条。")
        self.result_label.setText("\n".join(lines))
        self.result_label.show()

    def _render_rejects(self) -> None:
        self._clear_rejects()
        if not self._rejects:
            return
        self.rejects_caption.setText(
            f"有 {len(self._rejects)} 份输入读不动，已跳过（源文件仍在原地，没有被改动）：")
        self.rejects_caption.show()
        for item in self._rejects:
            row = QLabel(
                f"{item.get('reason', '')} · {item.get('file', '')}"
                f" — {item.get('detail', '')}", self.rejects_body)
            row.setObjectName("assistant-migrate-reject")
            row.setTextFormat(Qt.TextFormat.PlainText)
            row.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row.setFont(theme.sans_font(theme.AUX_PX))
            _allow_wrap(row)
            self.rejects_layout.insertWidget(self.rejects_layout.count() - 1, row)
            self._reject_labels.append(row)
        self.rejects_scroll.show()

    def _clear_rejects(self) -> None:
        for label in self._reject_labels:
            self.rejects_layout.removeWidget(label)
            label.deleteLater()
        self._reject_labels = []
        self.rejects_scroll.hide()
        self.rejects_caption.hide()

    # ------------------------------------------------------------ 只读接缝（测试/探针）
    def busy(self) -> bool:
        return bool(self._busy)

    def armed(self) -> bool:
        return bool(self._armed)

    def status_text(self) -> str:
        return self.status_label.text()

    def steps_state(self) -> dict:
        return dict(self._steps)

    def result_text(self) -> str:
        return self.result_label.text()

    def reject_rows(self) -> list[dict]:
        return list(self._rejects)

    def refusal_text(self) -> str:
        return self._refusal

    def own_service_note(self) -> str:
        return self._own_note

    def report(self):
        return self._report

    def apply_enabled(self) -> bool:
        return self.apply_button.isEnabled()

    def preview_enabled(self) -> bool:
        return self.preview_button.isEnabled()
