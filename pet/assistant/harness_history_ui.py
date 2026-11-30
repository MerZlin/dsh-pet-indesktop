"""In-conversation history paging; historical reads never mutate the live projection."""
from __future__ import annotations

import logging
import threading
from functools import partial

from PySide6.QtCore import QElapsedTimer, QObject, QPoint, Qt, Signal
from PySide6.QtWidgets import QPushButton

from . import harness_sessions, terminal_report
from . import recall_action as recall_action_mod
from .cards import ROLE_ASSISTANT, ROLE_USER
from .reveal import SETTLE_MS, WINDOW_MS

log = logging.getLogger(__name__)


def render_turn(panel, turn, *, before=None, recall=None):
    """画一轮历史消息。

    ``recall`` 是 `recall_action.history_context(...)` 给出的**那一页的撤回上下文**：给了就
    在用户那一格上绑好 (会话/分支, turn, 锚点) —— 历史轮因此与当前轮共用同一条
    `RecallAction` / `message_recall`，只是身份来自**那一页**而不是"最新一轮"。
    """
    add = partial(panel._add_bubble, before=before, follow=before is None)
    bubbles = []
    if turn.user_text:
        user_bubble = add(ROLE_USER, turn.user_text)
        bubbles.append(user_bubble)
        if recall is not None:
            # 核不准（正文与锚点对不上）就不绑：`bind` 会记下原因，界面据此不给入口。
            recall.bind(user_bubble, turn)
    if turn.assistant_text or turn.tools:
        bubble = add(ROLE_ASSISTANT, turn.assistant_text)
        bubbles.append(bubble)
        if turn.reasoning:
            bubble.thinking.append_reasoning(turn.reasoning)
        for tool, outcome, summary in turn.tools:
            line = f"{tool or '工具'} · {outcome or '已调用'}"
            bubble.add_step(f"{line} · {summary[:80]}" if summary else line)
        if turn.terminal_state == "cancelled":
            bubble.stopped()
        elif turn.terminal_state == "delivered_unverified":
            bubble.finish(turn.assistant_text)
            bubble.set_conclusion(terminal_report.DELIVERED_UNVERIFIED_STATE,
                                  terminal_report.DELIVERED_UNVERIFIED_DETAIL)
        elif turn.terminal_state in ("failed", "budget_exhausted"):
            bubble.fail(", ".join(turn.reason_codes) or "这一轮没做成")
        else:
            bubble.finish(turn.assistant_text)
    return tuple(bubbles)


class HistoryPager(QObject):
    _loaded = Signal(int, object, object, str)

    def __init__(self, lane):
        panel = lane.panel
        super().__init__(panel)
        self.lane = lane
        self.panel = panel
        self.generation = 0
        self.button = QPushButton("载入更早的消息", panel.conversation_body)
        self.button.setObjectName("asstLoadOlderHistory")
        self.button.setProperty("variant", "ghost")
        self.button.setAccessibleDescription("向上翻阅当前会话的历史消息")
        self.button.clicked.connect(self._load)
        panel.conversation_layout.insertWidget(0, self.button, 0, Qt.AlignmentFlag.AlignHCenter)
        self._loaded.connect(self._apply, Qt.ConnectionType.QueuedConnection)
        self.scroll = panel.conversation.verticalScrollBar()
        self.scroll.rangeChanged.connect(self._restore_anchor)
        self.scroll.actionTriggered.connect(self._release_anchor)
        self.window = QElapsedTimer()
        self.quiet = QElapsedTimer()
        self.clear()

    def clear(self):
        self.generation += 1
        self.client = self.identity = None
        self.events = ()
        self.widgets = {}
        self.anchor = None
        self.button.hide()

    def start(self, page):
        self.events = page.events
        self.client, self.identity = page.client, page.identity
        self.lane.history = page.turns
        context = recall_action_mod.history_context(page.identity, page.events)
        self.widgets = {turn.turn_id: render_turn(self.panel, turn, recall=context)
                        for turn in page.turns}
        self.button.setText("载入更早的消息")
        self.button.setToolTip("")
        self.button.setEnabled(True)
        self.button.setVisible(bool(self.events and self.events[0].sequence > 1))
        self.panel._sync_empty_state()

    def _load(self):
        if not self.events or self.events[0].sequence <= 1 or not self.button.isEnabled():
            return
        self.button.setText("正在载入更早的消息…")
        self.button.setEnabled(False)
        generation = self.generation
        client, identity, visible = self.client, self.identity, self.events

        def work():
            events, turns, error = (), (), ""
            try:
                events, turns = harness_sessions.older_transcript(client, identity, visible)
            except Exception as exc:  # noqa: BLE001 - keep the existing page and let the user retry
                log.warning("载入更早的 Harness 历史失败", exc_info=True)
                error = str(exc) or type(exc).__name__
            try:
                self._loaded.emit(generation, events, turns, error)
            except RuntimeError:  # panel destroyed during the read
                return

        threading.Thread(target=work, name="assistant-history-page", daemon=True).start()

    def _apply(self, generation, events, turns, error):
        if generation != self.generation or self.lane._closed:
            return
        self.button.setEnabled(True)
        if error:
            self.button.setText("载入失败 · 重试")
            self.button.setToolTip(error)
            return
        self.button.setToolTip("")
        self.button.setText("载入更早的消息")
        if not events:
            self.button.setText("已到最早保留的消息")
            self.button.setEnabled(False)
            return
        panel = self.panel
        viewport = panel.conversation.viewport()
        anchor = next((w for w in panel._bubbles
                       if w.mapTo(viewport, QPoint(0, w.height())).y() > 0), None)
        offset = anchor.mapTo(viewport, QPoint()).y() if anchor is not None else 0
        self._release_anchor()
        panel._stick_to_bottom = False
        panel._scroll_pin_timer.cancel()
        before = panel._bubbles[0] if panel._bubbles else None
        existing = {turn.turn_id: turn for turn in self.lane.history}
        loaded_ids = {turn.turn_id for turn in turns}
        context = recall_action_mod.history_context(self.identity, events)
        for turn in turns:
            if existing.get(turn.turn_id) == turn:
                continue
            previous = self.widgets.get(turn.turn_id, ())
            new = render_turn(panel, turn, before=previous[0] if previous else before,
                              recall=context)
            for bubble in previous:
                if bubble is anchor:
                    anchor = next((w for w in new if w.role == bubble.role), None)
                if bubble is before:
                    before = new[0] if new else None
                panel._bubbles.remove(bubble)
                bubble.setParent(None)
                bubble.deleteLater()
            self.widgets[turn.turn_id] = new
        self.events = events + self.events
        self.lane.history = turns + tuple(turn for turn in self.lane.history
                                          if turn.turn_id not in loaded_ids)
        self.button.setVisible(self.events[0].sequence > 1)
        panel._stick_to_bottom = False
        panel._sync_empty_state()
        if anchor is not None:
            self.anchor = anchor, offset
            self.window.start()
            self.quiet.start()
        panel.conversation_layout.activate()
        self._restore_anchor()

    def _release_anchor(self, *_args):
        self.anchor = None

    def _restore_anchor(self, *_args):
        if self.anchor is None:
            return
        if self.window.elapsed() > WINDOW_MS or self.quiet.elapsed() > SETTLE_MS:
            self._release_anchor()
            return
        bubble, offset = self.anchor
        if bubble not in self.panel._bubbles:
            self._release_anchor()
            return
        self.quiet.restart()
        viewport = self.panel.conversation.viewport()
        self.panel._auto_scrolling = True
        try:
            self.scroll.setValue(self.scroll.value() + bubble.mapTo(viewport, QPoint()).y() - offset)
            self.panel._last_scroll_value = self.scroll.value()
        finally:
            self.panel._auto_scrolling = False
