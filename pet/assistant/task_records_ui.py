"""Session selection, record-window paging and single-flight reads for task records."""
from threading import Event

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from . import human_error, theme
from .chrome import Chevron
from .harness_records import RecordWatch
from .offthread import OffThreadCall

RECORD_WINDOW_ROWS = 32

#: 两套分页语义分开命名：已载入记录窗口的翻页 vs 向引擎读取更早的消息。
NEWER_TEXT = "较新的记录"
OLDER_LOADED_TEXT = "较早的记录"
OLDER_FETCH_TEXT = "读取更早的消息"
OLDER_LOADING_TEXT = "正在读取更早消息…"
OLDER_END_TEXT = "已到最早的记录"
NEWER_TIP = "在已载入的记录中翻到较新的一页，不重新读取。"
OLDER_LOADED_TIP = "在已载入的记录中翻到较早的一页，不重新读取。"
OLDER_FETCH_TIP = "从会话历史继续读取更早的消息，找出其中的任务记录。"
OLDER_LOADING_TIP = "正在从会话历史读取更早的消息，找出其中的任务记录。"
OLDER_END_TIP = "已没有更早的记录或消息。"
SESSION_LABEL = "会话"
SELECTOR_MIN_WIDTH = 220
SELECTOR_MAX_WIDTH = 380
SELECTOR_ARROW_SLOT = 22


def _stamp(value):
    """同一条时间线上的时刻：不带时区的按本机时区补齐，两种写法才比得起来。"""
    return value if value.tzinfo is not None else value.astimezone()


def _retire(events, watches):
    for cancel in events:
        cancel.set()
    for watch in watches:
        watch.close()


class TaskRecordsUi(QObject):
    invalidated = Signal(object, str)

    def __init__(self, drawer, provider, mode):
        super().__init__(drawer)
        self.drawer = drawer
        self.provider = provider
        self.mode = mode
        self.current_mode = None
        self.selected = ""
        self.page = None
        self.offset = 0
        self.order = []
        self.rows = {}
        self.events_read = 0
        self.generation = 0
        self.active = self.pending = None
        self.paused = True
        self._style_key = None
        self._restore_anchor = None
        self._pending_nav_focus = None
        self.events = set()
        self.watches = set()
        self.watch = None
        events, watches = self.events, self.watches
        drawer.destroyed.connect(lambda *_: _retire(events, watches))
        self.invalidated.connect(self._invalidated, Qt.ConnectionType.QueuedConnection)
        self.call = OffThreadCall(drawer)
        self.call.settled.connect(self._settled)

        self.session_bar = QWidget(drawer)
        self.session_bar.setObjectName("assistantTaskLogSessionBar")
        session_layout = QHBoxLayout(self.session_bar)
        session_layout.setContentsMargins(0, 0, 0, 0)
        session_layout.setSpacing(8)
        self.session_label = QLabel(SESSION_LABEL, self.session_bar)
        self.session_label.setObjectName("assistant-page-summary")
        session_layout.addWidget(self.session_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.selector = drawer.session_select = QComboBox(self.session_bar)
        self.selector.setObjectName("assistantTaskLogSession")
        self.selector.setAccessibleName("任务记录会话")
        self.selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.selector.setMinimumContentsLength(12)
        self.selector.setMinimumWidth(SELECTOR_MIN_WIDTH)
        self.selector.setMaximumWidth(SELECTOR_MAX_WIDTH)
        self.selector.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.selector.setEnabled(False)
        self.session_label.setBuddy(self.selector)
        self.selector.currentIndexChanged.connect(self._select)
        self._chevron = Chevron(10, self.selector, color=None, angle=90, stem=False)
        self._chevron.setFixedSize(10, 16)
        self.selector.installEventFilter(self)
        session_layout.addWidget(self.selector, 1)
        session_layout.addStretch(1)
        self.session_bar.hide()
        layout = drawer.layout()
        layout.insertWidget(drawer._session_selector_slot, self.session_bar)
        drawer._slack_index += 1

        self.navigation = QWidget(drawer)
        navigation = QHBoxLayout(self.navigation)
        navigation.setContentsMargins(0, 0, drawer._nav_right_margin, 0)
        navigation.setSpacing(8)
        self.summary = drawer.nav_summary = QLabel("", self.navigation)
        self.summary.setObjectName("assistant-page-summary")
        self.summary.setAccessibleName("任务记录分页范围")
        self.summary.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.summary.setMinimumWidth(0)
        navigation.addWidget(self.summary, 1, Qt.AlignmentFlag.AlignVCenter)
        self.newer = drawer.newer_btn = QPushButton(NEWER_TEXT, self.navigation)
        self.older = drawer.older_btn = QPushButton(OLDER_FETCH_TEXT, self.navigation)
        for button, suffix, callback in ((self.newer, "Newer", self._newer),
                                         (self.older, "Older", self._older)):
            button.setObjectName(f"assistantTaskLog{suffix}")
            button.setProperty("variant", "pill")
            button.setAutoDefault(False)
            button.clicked.connect(callback)
            navigation.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.navigation.hide()
        layout.insertWidget(drawer._slack_index, self.navigation)
        drawer._slack_index += 1
        self._place_chevron()
        self.refresh_theme()

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        if obj is self.selector and event.type() in (
                QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.StyleChange):
            self._place_chevron()
        return super().eventFilter(obj, event)

    def _place_chevron(self):
        chevron = getattr(self, "_chevron", None)
        if chevron is None:
            return
        width = self.selector.width()
        height = self.selector.height()
        chevron.move(
            max(0, width - SELECTOR_ARROW_SLOT + (SELECTOR_ARROW_SLOT - chevron.width()) // 2),
            max(0, (height - chevron.height()) // 2))
        chevron.raise_()

    # ------------------------------------------------------------ 主题
    def _button_rules(self, values, names):
        rules = []
        for name in names:
            rules.append(
                f"QPushButton#{name}:disabled {{\n"
                f"    color: {values['INK_MUTED']};\n"
                f"    background: {values['SURFACE_HOVER']};\n"
                f"    border-color: {values['SURFACE_HOVER']};\n"
                f"}}\n"
                f"QPushButton#{name}:focus {{\n"
                f"    border: 1px solid {values['PRIMARY']};\n"
                f"    color: {values['PRIMARY_DEEP']};\n"
                f"}}"
            )
        return "\n".join(rules)

    def refresh_theme(self):
        """按当前主题令牌刷新本页局部样式（只覆盖原生选择器/焦点/禁用态，不另建主题）。"""
        values = theme.stylesheet_values(getattr(self.drawer, "config", None))
        key = (values["SURFACE"], values["PRIMARY"], values["BORDER"],
               values["INK"], values["INK_MUTED"], values["PRIMARY_DEEP"])
        if key == self._style_key:
            return
        self._style_key = key
        radius = values["RADIUS_FIELD"]
        self.selector.setStyleSheet(
            f"QComboBox#assistantTaskLogSession {{\n"
            f"    background: {values['SURFACE']};\n"
            f"    color: {values['INK']};\n"
            f"    border: 1px solid {values['BORDER']};\n"
            f"    border-radius: {radius}px;\n"
            f"    padding: 4px 28px 4px 10px;\n"
            f"    min-height: 24px;\n"
            f"    font-size: 14px;\n"
            f"}}\n"
            f"QComboBox#assistantTaskLogSession:hover {{ border: 1px solid {values['BORDER_STRONG']}; }}\n"
            f"QComboBox#assistantTaskLogSession:focus {{ border: 1px solid {values['PRIMARY']}; }}\n"
            f"QComboBox#assistantTaskLogSession:disabled {{\n"
            f"    color: {values['INK_MUTED']};\n"
            f"    background: {values['SURFACE_HOVER']};\n"
            f"    border-color: {values['SURFACE_RULE']};\n"
            f"}}\n"
            f"QComboBox#assistantTaskLogSession::drop-down {{\n"
            f"    subcontrol-origin: padding;\n"
            f"    subcontrol-position: top right;\n"
            f"    width: {SELECTOR_ARROW_SLOT}px;\n"
            f"    border: none;\n"
            f"    background: transparent;\n"
            f"}}\n"
            f"QComboBox#assistantTaskLogSession::down-arrow {{ image: none; }}\n"
            f"QComboBox#assistantTaskLogSession QAbstractItemView {{\n"
            f"    background: {values['FIELD']};\n"
            f"    color: {values['INK']};\n"
            f"    border: 1px solid {values['BORDER']};\n"
            f"    selection-background-color: {values['PRIMARY_SOFT']};\n"
            f"    selection-color: {values['INK']};\n"
            f"    outline: none;\n"
            f"    font-size: 14px;\n"
            f"}}"
        )
        self.navigation.setStyleSheet(
            self._button_rules(values, ("assistantTaskLogNewer", "assistantTaskLogOlder")))
        retry = getattr(self.drawer, "error_retry", None)
        if retry is not None:
            retry.setStyleSheet(self._button_rules(values, ("assistantTaskLogRetry",)))
        show_all = getattr(self.drawer, "show_all_btn", None)
        if show_all is not None:
            show_all.setStyleSheet(self._button_rules(values, ("assistantTaskLogShowAll",)))

    def sync_mode(self):
        mode = self.mode()
        if mode != self.current_mode:
            self.reset()
            self.current_mode = mode
            with QSignalBlocker(self.selector):
                self.selector.clear()
                self.selector.setEnabled(False)
            self.session_bar.setVisible(mode is not None and self.selector.count() > 0)
            self.drawer.clear_error()
            self._render()
        return mode is not None

    def _cancel(self):
        self.generation += 1
        self.pending = None
        for cancel in self.events:
            cancel.set()

    def _release_watch(self):
        if self.watch is not None:
            self.watch.close()
            self.watches.discard(self.watch)
            self.watch = None

    def _clear(self):
        self.page = None
        self.offset = 0
        self.order = []
        self.rows = {}
        self.events_read = 0
        self._restore_anchor = None
        self.drawer._tasks = ()
        self.drawer.scroll.verticalScrollBar().setValue(0)
        self.newer.setEnabled(False)
        self.older.setEnabled(False)
        self.summary.setText("")
        self.summary.setToolTip("")
        self.navigation.hide()

    def reset(self):
        self._cancel()
        self._release_watch()
        self.selected = ""
        self._clear()

    def pause(self):
        if self.current_mode is None:
            return
        self._cancel()
        self._release_watch()
        self._clear()
        self.paused = True
        self._render()

    def resume(self):
        if self.paused and self.current_mode is not None:
            self.drawer.refresh()

    def _select(self, index):
        sid = self.selector.itemData(index)
        if sid:
            self.drawer._focus = ""
            self.selected = sid
            self.selector.setToolTip(self.selector.currentText())
            self.drawer.refresh()

    def _nav_role(self, widget) -> str:
        if widget is self.newer:
            return "newer"
        if widget is self.older:
            return "older"
        return ""

    def _restore_nav_focus(self, role: str) -> bool:
        """翻页后原按钮被禁用时，把焦点交给另一枚可用按钮（或第一行 / 刷新）。"""
        if not role:
            return False
        preferred = self.older if role == "older" else self.newer
        other = self.newer if role == "older" else self.older
        for target in (preferred, other):
            if target.isEnabled() and target.isVisible():
                target.setFocus(Qt.FocusReason.TabFocusReason)
                return True
        rows = [widget for widget in self.drawer.row_widgets() if widget.isVisible()]
        if rows:
            rows[0].materialize()
            rows[0].setFocus(Qt.FocusReason.TabFocusReason)
            return True
        self.drawer.refresh_btn.setFocus(Qt.FocusReason.TabFocusReason)
        return True

    def _newer(self):
        if self._can_navigate() and self.offset:
            role = self._nav_role(QApplication.focusWidget())
            self._move(max(0, self.offset - RECORD_WINDOW_ROWS))
            if role:
                self._restore_nav_focus(role)

    def _older(self):
        if not self._can_navigate():
            return
        role = self._nav_role(QApplication.focusWidget())
        if self.offset + RECORD_WINDOW_ROWS < len(self.order):
            self._move(self.offset + RECORD_WINDOW_ROWS)
            if role:
                self._restore_nav_focus(role)
        elif self.page is not None and self.page.before is not None:
            self._pending_nav_focus = role or None
            self.refresh(older=True)

    def _can_navigate(self):
        if (not self.sync_mode() or (self.watch is not None and self.watch.stale.is_set())
                or (self.page is not None and not self.page.is_current())):
            self.drawer.refresh()
            return False
        return not self.is_loading()

    def _move(self, offset):
        if self.order:
            offset = max(0, min(int(offset), len(self.order) - 1))
        else:
            offset = 0
        if offset != self.offset:
            self.offset = offset
            self.drawer.scroll.verticalScrollBar().setValue(0)
        self._show_window()

    def _show_window(self):
        self.drawer._tasks = tuple(self.rows[key] for key in self.order[self.offset:self.offset + RECORD_WINDOW_ROWS])
        self._sync_navigation()
        self._render()

    def _set_label(self, widget, text, *, tooltip=None):
        if widget.text() != text:
            widget.setText(text)
        if tooltip is not None and widget.toolTip() != tooltip:
            widget.setToolTip(tooltip)

    def _sync_navigation(self):
        loading = self.is_loading()
        total = len(self.order)
        more_loaded = self.offset + RECORD_WINDOW_ROWS < total
        more = self.page is not None and self.page.before is not None
        self.navigation.setVisible(more or bool(total))
        self.newer.setVisible(True)
        self.newer.setEnabled(bool(self.offset) and not loading)
        self._set_label(self.newer, NEWER_TEXT, tooltip=NEWER_TIP)
        self.newer.setAccessibleName(NEWER_TEXT)
        if loading:
            older_text, older_tip = OLDER_LOADING_TEXT, OLDER_LOADING_TIP
        elif more_loaded:
            older_text, older_tip = OLDER_LOADED_TEXT, OLDER_LOADED_TIP
        elif more:
            older_text, older_tip = OLDER_FETCH_TEXT, OLDER_FETCH_TIP
        else:
            older_text, older_tip = OLDER_END_TEXT, OLDER_END_TIP
        self.older.setEnabled((more_loaded or more) and not loading)
        self._set_label(self.older, older_text, tooltip=older_tip)
        self.older.setAccessibleName(older_text)
        if loading and not total:
            summary = "正在查找更早的消息…" if self.page is not None else "正在读取任务记录…"
        elif total:
            start = self.offset + 1
            end = min(self.offset + RECORD_WINDOW_ROWS, total)
            count_text = f"已载入 {total} 条记录" if more else f"共 {total} 条记录"
            parts = [f"第 {start}–{end} 条", count_text]
            if more:
                parts.append("更早消息未读")
            summary = " · ".join(parts)
        elif more:
            summary = "尚无任务记录 · 还有更早的消息"
        else:
            summary = ""
        self._set_label(self.summary, summary, tooltip=summary)
        self.summary.setAccessibleName(f"任务记录分页范围：{summary}" if summary else "任务记录分页范围")

    def all_rows(self):
        return tuple(self.rows[key] for key in self.order)

    def is_loading(self):
        return self.pending is not None or (self.active is not None and self.active[0] == self.generation)

    def schedule_changed(self):
        if self.current_mode is not None and not self.paused:
            self.refresh()

    def _invalidated(self, watch, sid):
        if watch is self.watch and not self.paused:
            self.selected = sid
            self.drawer.refresh()

    def refresh(self, *, older=False):
        drawer = self.drawer
        self.paused = False
        self._cancel()
        previous = self.page if older else None
        if previous is None:
            self._pending_nav_focus = None
        if previous is None:
            anchor = drawer.capture_focus_anchor() if self.current_mode is not None else None
            self._release_watch()
            self._clear()
            self._restore_anchor = anchor
        drawer.clear_error()
        drawer.subtitle.setText("按会话查看助手在这台电脑上的任务记录。")
        try:
            provider = self.provider()
        except Exception as error:  # noqa: BLE001 - construction may report an unavailable engine
            self._show_error(error, keep_rows=previous is not None)
            return
        if self.watch is None:
            signal = self.invalidated

            def invalidate(watch, sid):
                try:
                    signal.emit(watch, sid)
                except RuntimeError:
                    pass  # The drawer was destroyed before this notice.

            self.watch = RecordWatch(invalidate)
            self.watches.add(self.watch)
        self.pending = self.generation, provider, drawer._focus or self.selected, previous, self.watch
        self._start()
        self._sync_navigation()
        if previous is None:
            self._render()
        else:
            drawer._sync_empty_box()

    def _render(self):
        self.drawer._render_rows()
        self.drawer._sync_sticky_header()

    def _start(self):
        if self.active is not None or self.pending is None:
            return
        ticket, provider, session, previous, watch = self.pending
        self.pending = None
        cancel = Event()
        self.events.add(cancel)
        self.active = ticket, cancel, previous, watch

        def work():
            try:
                return provider(session, previous, cancel, watch), None
            except Exception as error:  # noqa: BLE001 - preserve the original error for the UI
                return None, error

        self.call.start(work)

    def _settled(self, result, failure, _token):
        ticket, cancel, previous, watch = self.active
        self.active = None
        self.events.discard(cancel)
        if ticket != self.generation or cancel.is_set() or watch.stale.is_set():
            self._start()
            return
        batch, error = result if result is not None else (None, RuntimeError(failure))
        if batch is None:
            self._show_error(error, keep_rows=previous is not None)
            return
        self.selected = batch.session_id
        page = batch.page
        if previous is None:
            self._fill_sessions(batch)
        if batch.error is not None:
            self._show_error(batch.error, keep_rows=previous is not None)
            return
        if page is not None and not page.is_current():
            watch.invalidate(batch.session_id)
            return
        self.page = page
        prior_total = len(self.order)
        if page is not None:
            self.events_read += page.event_count
            for row in page.rows:
                if row.turn_id not in self.rows:
                    self.order.append(row.turn_id)
                self.rows[row.turn_id] = row
            if any(key.startswith("schedule:") for key in self.order):
                # 定时回执和普通回合混在同一条时间线上：按同一时刻排序。两边的时刻可能
                # 一个带时区、一个不带（引擎写的事件与回执各按自己的写法），直接比会
                # `TypeError`——先归到同一口径（`astimezone()` 对 naive 取本机时区）。
                self.order.sort(key=lambda key: _stamp(self.rows[key].started), reverse=True)
        offset = self.offset
        if (previous is not None and prior_total > offset
                and offset + RECORD_WINDOW_ROWS < len(self.order)):
            offset += RECORD_WINDOW_ROWS
        self._move(offset)
        anchor, self._restore_anchor = self._restore_anchor, None
        if previous is None and anchor is not None:
            self.drawer.restore_focus_anchor(anchor)
        pending_nav, self._pending_nav_focus = self._pending_nav_focus, None
        if pending_nav:
            self._restore_nav_focus(pending_nav)

    def retry_after_error(self) -> bool:
        """错误旁的「重试」：更早一页失败时沿用当前游标续读，其余返回 False。"""
        if self.page is not None and self.page.before is not None:
            self.refresh(older=True)
            return True
        return False

    def _show_error(self, error, *, keep_rows: bool = False):
        drawer = self.drawer
        if not keep_rows:
            self._clear()
            self._release_watch()
            self._restore_anchor = None
        retained = bool(keep_rows and drawer.row_widgets())
        retained_text = "已保留当前记录" if retained else "没有可保留的记录"
        text = f"没能读取任务记录；{retained_text}；点「重试」重新读取任务记录。"
        drawer.set_error(text, human_error.detail(error))
        pending_nav, self._pending_nav_focus = self._pending_nav_focus, None
        if keep_rows:
            self._sync_navigation()
        self._render()
        if keep_rows and pending_nav and drawer.error_retry.isVisible():
            drawer.error_retry.setFocus(Qt.FocusReason.TabFocusReason)

    def _fill_sessions(self, batch):
        combo = self.selector
        with QSignalBlocker(combo):
            combo.clear()
            for meta in batch.sessions:
                combo.addItem(meta.title or meta.session_id, meta.session_id)
            selected = combo.findData(batch.session_id)
            if selected < 0 and batch.session_id:
                combo.addItem("焦点会话" if self.drawer._focus else "当前会话", batch.session_id)
                selected = combo.count() - 1
            combo.setCurrentIndex(selected)
            combo.setEnabled(combo.count() > 0)
            combo.setToolTip(combo.currentText())
            self.session_bar.setVisible(combo.count() > 0)
