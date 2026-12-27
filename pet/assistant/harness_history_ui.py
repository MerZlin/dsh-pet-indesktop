"""In-conversation history paging; historical reads never mutate the live projection."""
from __future__ import annotations

import logging
import threading
import weakref
from functools import partial

from PySide6.QtCore import QElapsedTimer, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtWidgets import QPushButton
from shiboken6 import isValid

from ..harness_client.client import ConnectionDisconnected
from ..harness_client.projection import ServerNotice

from ..chat import terminal_reason as reason
from . import harness_projection, harness_sessions, history_notice_queue, terminal_report
from . import recall_action as recall_action_mod
from .cards import ROLE_ASSISTANT, ROLE_USER
from .reveal import SETTLE_MS, WINDOW_MS

log = logging.getLogger(__name__)


def _product_code(raw_codes) -> str:
    """历史里的原因是 **Harness 原始码** → 产品码（映射只有投影那一份，不另开表）。

    投影对"一个码都认不出"的诚实兜底是 `turn_state_unknown`；那一档在本函数里返回空串，
    由调用方按**现状**收口（原始码进 detail，可查），别把"认不出"说成一个产品结论。
    """
    mapped = harness_projection.product_reason_codes(raw_codes)
    primary = mapped[0] if mapped else ""
    return "" if primary == reason.REASON_STATE_UNKNOWN else primary


def _neutral(bubble, turn) -> None:
    """中性档（答复照常交付、没有任何独立判据）：正文照常摆好，**不许**画成失败。

    「没人判过」（`verification_inconclusive`）与第五态（`delivered_unverified`）共用
    这一个落点：两句措辞、一个画法，历史里不再有第二套"已交付但被画红"的讲法。
    """
    bubble.finish(turn.assistant_text)
    bubble.set_conclusion(terminal_report.DELIVERED_UNVERIFIED_STATE,
                          terminal_report.DELIVERED_UNVERIFIED_DETAIL)


def _conclude(bubble, turn, code, specific: str) -> None:
    """历史气泡从 Harness 投影取具体原因，其余沿用通用产品文案。"""
    terminal = str(turn.terminal_state or "")
    if specific:
        details = "\n".join(harness_projection.terminal_reason_details(turn.reason_codes))
        if terminal == harness_projection.TERMINAL_CANCELLED:
            bubble.stopped()
            bubble.set_conclusion(specific, details)
        else:
            bubble.conclude(specific, details)
        return
    if terminal == harness_projection.TERMINAL_CANCELLED:
        bubble.stopped()
        return
    if terminal == harness_projection.TERMINAL_DELIVERED_UNVERIFIED:
        _neutral(bubble, turn)
        return
    if terminal in (harness_projection.TERMINAL_FAILED, harness_projection.TERMINAL_BUDGET):
        if terminal_report.is_inconclusive(code):
            _neutral(bubble, turn)
        elif terminal_report.is_failure_code(code):
            # 喂进去的是**状态行那一句**（「输出被截断」「网络那头没响应」），不是一串原始
            # 码、也不是「这一轮没做成」——与实时那一轮交给 `fail()` 的是同一份措辞，真原因
            # 因此原样进 detail（结论行那句由 `fail()` 自己的归类给，两边同一套规则）。
            bubble.fail(terminal_report.state_text_for(code))
        elif code:
            # 中性档：表里一行那句（与状态行/通知/任务卡同字面）。不再经过
            # `failure_headline`——那一句才是用户已经在通知和状态行上读到的话。
            bubble.conclude(terminal_report.conclusion_for(code))
        else:
            # 认不出的码 / 没有码：按现状收口（原始码进 detail，可查），绝不冒充做成。
            raw = (str(entry.get("code") or "") for entry in turn.reason_codes)
            bubble.fail(", ".join(raw) or "这一轮没做成")
        return
    bubble.finish(turn.assistant_text)


def shows_user_text(turn, history) -> bool:
    """这一轮要不要把 `user_text` 摆成用户消息。

    自动续作的回合没有用户原话（`userIntent` 上没有 `userTextRef`），`user_text` 是产品
    注入的续作提示词。引擎在那一轮上留了 durable 证据——`automatic_goal_number` 由
    `harness_sessions.recorded_automatic_turns` 用 `acceptances` + `goal-start` 事件核过
    ——所以**先认它**；认不出（手动「继续」只有本地收据这一份）才退回本地 sidecar。
    换机器 / 清配置之后，这一条仍然成立，注入的提示词不会冒充用户原话。
    """
    if getattr(turn, "automatic_goal_number", 0):
        return False
    return not history.is_continuation(turn.turn_id)


def render_turn(panel, turn, *, before=None, recall=None, show_user=True):
    """画一轮历史消息。

    ``recall`` 是 `recall_action.history_context(...)` 给出的**那一页的撤回上下文**：给了就
    在用户那一格上绑好 (会话/分支, turn, 锚点) —— 历史轮因此与当前轮共用同一条
    `RecallAction` / `message_recall`，只是身份来自**那一页**而不是"最新一轮"。
    """
    add = partial(panel._add_bubble, before=before, follow=before is None)
    bubbles = []
    if show_user and turn.user_text:
        user_bubble = add(ROLE_USER, turn.user_text)
        # 没有记下用户事件的历史轮（旧记录、或这一轮只有投影）没有可跳转的消息 id：
        # 宁可这一格不带 id，也不要让整页历史因为一个可选字段画不出来。
        if turn.user_event is not None:
            user_bubble.setProperty(
                "harnessMessageId", harness_sessions.event_message_id(turn.user_event))
        bubbles.append(user_bubble)
        if recall is not None:
            # 核不准（正文与锚点对不上）就不绑：`bind` 会记下原因，界面据此不给入口。
            recall.bind(user_bubble, turn)
    code = _product_code(turn.reason_codes)
    # `verification_status` 是 `TranscriptTurn` 上后加的字段：历史页、旧记录，以及测试里的
    # 轻量替身都可能没有它。缺了就按「没有核验信息」处理——一个可选字段缺值不该让整页历史
    # 画不出来（同一个坑 `user_event` 已经踩过一次）。
    specific = harness_projection.specific_terminal_summary(
        turn.terminal_state, code, turn.reason_codes,
        getattr(turn, "verification_status", ""),
        body="" if getattr(turn, "delivery_body_empty", False) else turn.assistant_text)
    if (turn.assistant_text or turn.tools or specific
            or code == reason.REASON_PARENT_BUDGET_EXHAUSTED):
        bubble = add(ROLE_ASSISTANT, turn.assistant_text)
        bubble.setProperty("harnessMessageId", harness_sessions.event_message_id(turn.assistant_event))
        bubbles.append(bubble)
        if turn.reasoning:
            bubble.thinking.append_reasoning(turn.reasoning)
        for tool, outcome, summary in turn.tools:
            line = f"{tool or '工具'} · {outcome or '已调用'}"
            bubble.add_step(f"{line} · {summary[:80]}" if summary else line)
        _conclude(bubble, turn, code, specific)
    return tuple(bubbles)


class HistoryPager(QObject):
    _loaded = Signal(object, object, object, str)
    _lineage_loaded = Signal(object, object)
    _changed = Signal(object, object)
    _refreshed = Signal(object, object, str)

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
        self._lineage_loaded.connect(self._apply_lineage, Qt.ConnectionType.QueuedConnection)
        self._changed.connect(self._authoritative_change, Qt.ConnectionType.QueuedConnection)
        self._refreshed.connect(self._apply_refresh, Qt.ConnectionType.QueuedConnection)
        self._watch = []
        # The destroyed slot owns only the unsubscribe handle, not the pager.
        watch = self._watch
        self.destroyed.connect(lambda *_: watch.pop()[1]() if watch else None)
        self.scroll = panel.conversation.verticalScrollBar()
        self.scroll.rangeChanged.connect(self._restore_anchor)
        self.scroll.actionTriggered.connect(self._release_anchor)
        self.window = QElapsedTimer()
        self.quiet = QElapsedTimer()
        self._anchor_timer = QTimer(self)
        self._anchor_timer.setInterval(25)
        self._anchor_timer.timeout.connect(self._check_anchor)
        self.clear()

    def clear(self):
        self.generation += 1
        self._refresh = None
        self.message_id = ""
        self.client = self.identity = None
        self.events = ()
        self.lineage = False
        self.next_before = None
        self.widgets = {}
        self.anchor = None
        self._anchor_timer.stop()
        self.button.hide()

    def retry_ticket(self):
        client, identity = self.client, self.identity
        if client is None or identity is None or getattr(client, 'failure', None) is not None:
            return None
        return self.generation, client, identity, client.projection(identity).history_revision, self._refresh

    def watch(self, client):
        if self._watch and self._watch[0][0] is client:
            return
        self.stop_watching()
        subscribe = getattr(client, 'subscribe', None)
        if subscribe is None:
            return
        receiver = weakref.ref(self)

        def route(item):
            if isinstance(item, ConnectionDisconnected):
                change = item
            elif isinstance(item, ServerNotice) and item.kind in ('history_invalidated', 'fact_authority_unknown'):
                change = item.params if item.kind == 'history_invalidated' else dict(item.params, mode='fact_reread')
            else:
                return
            pager = receiver()
            if pager is not None and isValid(pager):
                try:
                    pager._changed.emit(client, change)
                except RuntimeError:
                    pass

        remove = subscribe(route)
        self._watch.append((client, remove))

    def watch_turn(self, client, identity):
        self.client, self.identity = client, identity
        self.watch(client)

    def stop_watching(self):
        if self._watch:
            self._watch.pop()[1]()

    def _wire_scope(self, client):
        return self.identity.to_wire(
            instance_id=client.instance_id, instance_epoch=client.instance_epoch)

    def _notice_in_scope(self, client, params) -> bool:
        if not isinstance(params, dict):
            return False
        identity = self.identity
        if identity is None:
            return False
        wire = params.get("identity")
        if not isinstance(wire, dict):
            return False
        scope = self._wire_scope(client)
        return all(wire.get(key) == value for key, value in scope.items())

    @staticmethod
    def _notice_kind(params) -> str:
        if isinstance(params, ConnectionDisconnected):
            return "disconnect"
        mode = str(params.get("mode") or "") if isinstance(params, dict) else ""
        return "fact" if mode in history_notice_queue.FACT_MODES else "boundary"

    def _apply_change(self, client, params, *, kind, modes, through):
        if self.lane._closed or self.client is not client or self.identity is None:
            return
        identity = self.identity
        if kind == "disconnect":
            if isinstance(params, ConnectionDisconnected):
                if (self.lane.turn is None and
                        (params.instance_id, params.instance_epoch)
                        == (client.instance_id, client.instance_epoch)):
                    self.reread(client, identity, message_id=self.message_id)
            return
        if "delete" in modes:
            self.panel.goal_conversation_card.history_deleted(identity.session_id)
        if kind == "fact":
            self.lane._refresh_memory_page(facts_changed=True)
            return
        if self.lane.turn is not None and self.lane.turn.client is client:
            self.clear()
            self.lane.history = ()
            self.lane.retire_history_ui(client.projection(identity))
        floor = None if "recall" in modes else through
        self.reread(client, identity, floor=floor, message_id=self.message_id)

    def _authoritative_change(self, client, params, *, from_deferred=False):
        if self.lane._closed or self.client is not client or self.identity is None:
            return
        kind = self._notice_kind(params)
        if kind == "disconnect":
            scope_key = None
            mode = ""
        else:
            if not self._notice_in_scope(client, params):
                return
            scope_key = tuple(sorted(self._wire_scope(client).items()))
            mode = str(params.get("mode") or "")
        if not from_deferred:
            if not self.lane._history_can_flush():
                self.lane._defer_history(
                    self, client, params, generation=self.generation,
                    scope_key=scope_key, kind=kind)
                return
            self._apply_change(
                client, params, kind=kind,
                modes={mode} if mode else set(),
                through=params.get("throughSequence") if kind == "boundary" else None)

    def _apply_deferred_entry(self, entry):
        if self.lane._closed or not isValid(self):
            return
        client = entry.get("client")
        if self.client is not client or self.identity is None:
            return
        kind = entry.get("kind", "boundary")
        if kind != "disconnect":
            scope_key = tuple(sorted(self._wire_scope(client).items()))
            if entry.get("scope_key") != scope_key:
                return
        if kind != "fact" and int(entry.get("generation", -1)) != int(self.generation):
            return
        self._apply_change(
            client, entry.get("params"), kind=kind,
            modes=set(entry.get("modes") or ()),
            through=entry.get("through"))

    def reread(self, client, identity, *, floor=None, message_id=''):
        if self.lane._closed or not isValid(self):
            return
        if message_id or getattr(client, 'failure', None) is not None:
            floor = None
        key = (self.generation, client, identity, floor, message_id)
        if self._refresh is not None and self._refresh[0] == key:
            return
        if self.lane.turn is None:
            self.panel._clear_bubbles()
            self.lane.history = ()
            self.lane.retire_history_ui(client.projection(identity))
            self.panel._set_state('历史状态待确认，正在重新读取…', kind='unconfirmed')
        self.client, self.identity = client, identity
        self.message_id = message_id
        ticket = ((self.generation, client, identity, floor, message_id), object())
        self._refresh = ticket
        self.panel._sync_empty_state()
        assistant = self.lane._assistant
        root = getattr(assistant, 'root', '')
        receiver = weakref.ref(self)
        harness_sessions.prefetch_read_path()   # GUI 线程：worker 里只剩缓存命中

        def work():
            page, anchor_error = None, ''
            try:
                page = (harness_sessions.open_transcript(assistant, identity.session_id, message_id=message_id)
                        if floor is None
                        else harness_sessions.refresh_transcript(client, identity, floor, root=root))
            except harness_sessions.TranscriptAnchorUnavailable as exc:
                anchor_error = str(exc)
            except Exception:  # noqa: BLE001 - keep invalidated history off the page
                log.warning('Harness history reread failed', exc_info=True)
            pager = receiver()
            if pager is not None and isValid(pager):
                try:
                    pager._refreshed.emit(ticket, page, anchor_error)
                except RuntimeError:
                    pass

        threading.Thread(target=work, name='assistant-history-refresh', daemon=True).start()

    def _apply_refresh(self, ticket, page, anchor_error):
        if self._refresh is not ticket:
            return
        self._refresh = None
        (generation, client, _, _, message_id), _ = ticket
        if (generation != self.generation or self.lane._closed or self.lane.turn is not None
                or self.client is not client):
            return
        if anchor_error:
            self.panel._set_state(f'打不开这条会话：{anchor_error}', kind='failed')
            return
        if page is None:
            self.panel._set_state('历史状态待确认，暂时无法读取。', kind='unconfirmed')
            return
        if not self.start(page):
            self.reread(page.client, page.identity, message_id=message_id)
            return
        self.lane.accept_history_page(page, message_id=message_id)
        if message_id:
            self.panel._reveal_message(message_id)

    def start(self, page) -> bool:
        self.client, self.identity = page.client, page.identity
        self.watch(page.client)
        if not page.is_current():
            return False
        self.events = page.events
        self.lineage = page.lineage
        self.next_before = page.next_before
        self.lane.history = page.turns
        context = recall_action_mod.history_context(page.identity, page.events)
        history = self.panel.goal_action_history
        history.load(history.wire_scope(page.identity))
        self.widgets = {turn.turn_id: self._render_turn(turn, recall=context) for turn in page.turns}
        history.restore(self.widgets, first_index=1, automatic_turns=page.turns)
        self.button.setText("载入更早的消息")
        self.button.setToolTip("")
        self.button.setEnabled(True)
        self.button.setVisible(self._has_older())
        self.panel._sync_empty_state()
        return True

    def _render_turn(self, turn, **kwargs):
        show_user = shows_user_text(turn, self.panel.goal_action_history)
        return render_turn(self.panel, turn, show_user=show_user, **kwargs)

    def _has_older(self):
        if self.lineage:
            return self.next_before is not None
        return bool(self.events and self.events[0].sequence > 1)

    def _load(self):
        if not self._has_older() or not self.button.isEnabled():
            return
        self.button.setText("正在载入更早的消息…")
        self.button.setEnabled(False)
        client, identity, visible = self.client, self.identity, self.events
        projection = client.projection(identity)
        generation = self.generation, projection.history_revision
        before = self.next_before
        root = getattr(self.lane._assistant, "root", "")
        harness_sessions.prefetch_read_path()   # GUI 线程：worker 里只剩缓存命中

        def work():
            events, turns, error = (), (), ""
            try:
                if before is not None:
                    page = harness_sessions.older_lineage_page(client, identity, visible, before, root=root)
                    self._lineage_loaded.emit(generation, page)
                    return
                events, turns = harness_sessions.older_transcript(client, identity, visible, root=root)
            except Exception as exc:  # noqa: BLE001 - keep the existing page and let the user retry
                log.warning("载入更早的 Harness 历史失败", exc_info=True)
                error = str(exc) or type(exc).__name__
            try:
                self._loaded.emit(generation, events, turns, error)
            except RuntimeError:  # panel destroyed during the read
                return

        threading.Thread(target=work, name="assistant-history-page", daemon=True).start()

    def _apply_lineage(self, generation, page):
        if (self.client is not page.client or self.identity != page.identity
                or generation[1] != page.history_revision or not page.is_current()):
            return
        self._apply(generation, page.events, page.turns, '', next_before=page.next_before)

    def _apply(self, generation, events, turns, error, *, next_before=None):
        if self.lane._closed or self.client is None or self.identity is None:
            return
        if generation != (self.generation, self.client.projection(self.identity).history_revision):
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
            new = self._render_turn(turn, before=previous[0] if previous else before,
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
        # 合并后的早页已通过 generation + history_revision 校验（与 page.is_current 同一
        # 归属口径）；连接失败时不拿旧页核对当前 pending。
        if getattr(self.client, "failure", None) is None:
            self.lane.reconcile_pending_submission(self.identity, self.events)
        panel.goal_action_history.restore(self.widgets, first_index=1, automatic_turns=self.lane.history)
        self.next_before = next_before
        self.button.setVisible(self._has_older())
        panel._stick_to_bottom = False
        panel._sync_empty_state()
        if anchor is not None:
            self.anchor = anchor, offset
            self.window.start()
            self.quiet.start()
            self._anchor_timer.start()
        else:
            self._anchor_timer.stop()
        panel.conversation_layout.activate()
        self._restore_anchor()

    def _release_anchor(self, *_args):
        self.anchor = None
        self._anchor_timer.stop()

    def _check_anchor(self):
        """二次布局校验：总高度没变时 rangeChanged 不会响，但锚点像素偏移不能漂。"""
        if self.anchor is None:
            self._anchor_timer.stop()
            return
        if self.window.elapsed() > WINDOW_MS or self.quiet.elapsed() > SETTLE_MS:
            self._release_anchor()
            return
        bubble, offset = self.anchor
        if bubble not in self.panel._bubbles or not isValid(bubble):
            self._release_anchor()
            return
        try:
            viewport = self.panel.conversation.viewport()
            current = bubble.mapTo(viewport, QPoint()).y()
        except RuntimeError:
            self._release_anchor()
            return
        if abs(current - offset) <= 1:
            return
        self.quiet.restart()
        self._restore_anchor()

    def _restore_anchor(self, *_args):
        if self.anchor is None:
            return
        if self.window.elapsed() > WINDOW_MS or self.quiet.elapsed() > SETTLE_MS:
            self._release_anchor()
            return
        bubble, offset = self.anchor
        if bubble not in self.panel._bubbles or not isValid(bubble):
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
