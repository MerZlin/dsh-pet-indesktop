# -*- coding: utf-8 -*-
"""消息撤回的**用户面入口**（R3）：用户消息卡上的一枚轻动作 + 一次点击的编排。

## 一句话

用户那一格消息在 hover / 键盘焦点进入时露出一枚 24px 的行内动作——运行中是
「停止并编辑」，结束之后是「编辑后重发」。点它做什么、能不能做、做完怎么说，全部在
这一个模块里；`cards.AssistantBubble` 只留一个把手（`self.recall_action`）。

## 为什么不做常驻大按钮

撤回是**偶发的修正**，不是每轮都要按的主操作。常驻按钮会把消息流变成工具栏，
而且用户消息本来就窄（右侧软气泡）——所以它和「复制」同一条纪律：只在 hover /
焦点进入时出现，高度 24px，右侧对齐，不新增一行常驻界面。

## 两条引擎、两个入口（不在这里拼停止/等静止）

| 引擎 | 入口 | turn 身份 |
|---|---|---|
| 旧引擎（进程内 provider） | `message_recall.recall_old_engine` | 产品消息 id（气泡与**可见消息**一一对应，序号 + 正文双校验） |
| Harness（默认引擎） | `message_recall.recall_message` | `lane.recall_turn_id()`（`turn:…`） |

"先停、等真实终态、未静止不 fork"全部住在 `message_recall` 里，这里只负责**选对入口**
并把结论说清楚。文件改动的 rewind 是另一件事（`/undo`），这里一次都不做。

## 每一格 Harness 用户气泡都能撤（多轮 + 历史分页）

身份来自**可恢复的真实身份**，不靠"最新一轮"这种位置假定：

* **当前多轮**：投影里的 `user_intent`（按事件顺序）与屏上的用户气泡**从末尾对齐**；
  正文给得出就逐字核，给不出（长消息没有 preview）就看提交时记下的 `气泡 → turn:…`；
* **历史分页**：那一页渲染时就把 (会话, 分支, `turn:…`, 锚点) 绑在气泡上，与当前轮共用
  同一条 `RecallAction` / `message_recall`；
* **插话（steering）**：它也上屏成 role=user 气泡，但**不是**这一轮发出的那条 canonical
  消息——标成 non-canonical：没有入口，也不占序号。

## 正文证据到什么程度（`pet-store/blob.rs` 的既有契约）

`user_intent.userTextRef.preview` 只在内容 ≤ 512 字节时存在，而且被 `chars().take(200)`
截断；更大的消息**没有 preview**。所以：

| 投影里的正文 | 怎么用 |
|---|---|
| 短于 200 字 | **逐字相等**才算这一条 |
| 恰好 200 字（可能被截断） | 只核**前缀**（截断点之后无从核对） |
| 空（长消息 / 读不到） | 正文不是证据：只认**提交时记下的 turn 身份**；没有身份就隐藏 |

任何一档拿不准都隐藏入口，并且**零请求**。

## 拿不准就不给入口

旧引擎按"第 N 个用户气泡 ↔ 第 N 条可见用户消息 + 正文逐字相同"定位；任何一步对不上
（历史里有别的写入者、气泡被移动过）就把动作藏起来——**绝不猜一条消息去撤回**。
"""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QPushButton

from . import message_recall as recall
from .theme import ACTION_ROW_HEIGHT

#: 没有入口（这一格不显示动作）。
MODE_HIDDEN = ""
#: 这一轮还在跑：点了先停再撤。
MODE_RUNNING = "running"
#: 这一轮已经结束：点了直接撤。
MODE_COMPLETED = "completed"

LABEL_RUNNING = "停止并编辑"
LABEL_COMPLETED = "编辑后重发"
#: 点击之后、worker 还没回来的那一小段：卡片先进入 pending，按钮暂时不可再点。
LABEL_PENDING = "正在撤回…"

#: 同一 `(引擎, turn)` 正在撤回时第二次点击的结论（单飞）。
STATUS_BUSY = recall.STATUS_BUSY

#: 这一条撤回不了时挂的持续问题行行键（同一键覆盖自己，不动别人的那几条）。
PROBLEM_RECALL = "recall"

#: 可见期间的重算间隔（毫秒）：只为让"这一轮刚开始/刚结束"这件事在一秒内反映到标签上。
TICK_MS = 1000

ENGINE_OLD = "old"
ENGINE_HARNESS = "harness"

#: 单飞：同一 `(引擎, turn)` 正在撤回时第二次点击直接回 BUSY（等待里 GUI 会重入）。
_IN_FLIGHT: set = set()


def reset_in_flight() -> None:
    """测试用：清空单飞表。"""
    _IN_FLIGHT.clear()


def _panel_for(bubble):
    """这一格所在的助手面板（沿 parent 链找；找不到就是 None）。

    **绝不抛**：这条链是在面板的既有布局入口里跑的（`_sync_action_row` ←
    `apply_available_width`），而窗口可能已经在销毁——一个已删的 C++ 对象连
    `hasattr` 都会抛 `RuntimeError`。撤回入口坏掉可以没有，面板的收口路径不许坏。
    """
    try:
        node = bubble.parent()
        while node is not None:
            if (hasattr(node, "session") and hasattr(node, "config")
                    and hasattr(node, "_bubbles")):
                return node
            node = node.parent()
    except RuntimeError:
        return None
    return None


def _engine_of(panel) -> str:
    """这一窗此刻用哪条引擎（配置读数，不建 lane、不联网）。"""
    from .harness_session import ENGINE_OFF, engine_mode

    try:
        return ENGINE_OLD if engine_mode(panel.config) == ENGINE_OFF else ENGINE_HARNESS
    except Exception:  # noqa: BLE001 - 读不到配置就按旧引擎（那是唯一不依赖外部进程的路）
        return ENGINE_OLD


@dataclass(frozen=True)
class Target:
    """这一格用户气泡对应的撤回身份（引擎 + turn + 锚点 + 会话/分支）。"""

    engine: str = ""
    turn_id: str = ""
    anchor_event_id: str = ""
    session_id: str = ""
    branch_id: str = ""
    text: str = ""
    #: 没有入口时**为什么**（诊断与界面 tooltip 用；空串 = 绑上了）。
    reason: str = ""
    intent: recall.Intent | None = None
    expected_branch: str = ''

    def ok(self) -> bool:
        return bool(self.engine and self.turn_id and not self.reason)


def _target_or_reason(engine="", turn_id="", **kwargs) -> Target:
    if not engine or not turn_id:
        return Target(engine=engine, turn_id=turn_id,
                      reason=kwargs.pop("reason", "") or "拿不到这一轮的撤回身份")
    return Target(engine=engine, turn_id=turn_id, **kwargs)


def target(panel, bubble) -> Target:
    """这一格用户气泡对应的撤回身份；**拿不准就带 reason 返回**（= 不给入口，绝不猜）。

    Harness：投影里的 `user_intent` 按事件顺序排，屏上的用户气泡也按加入顺序排，
    两边**从末尾对齐**（历史分页会把更早的轮插在开头），再按**正文逐字**核一遍；
    旧引擎：气泡 ↔ 可见消息一一对应（同一个读取器），序号 + 正文双校验。
    """
    if panel is None or bubble is None:
        return Target(reason="没有宿主面板")
    bound = getattr(bubble, "recall_action_bound", None)
    if bound is not None:                    # 历史分页：渲染那一刻就绑好了身份
        return bound
    engine = _engine_of(panel)
    if engine == ENGINE_HARNESS:
        return _harness_target(panel, bubble)
    return _old_engine_target(panel, bubble)


#: `pet-store/blob.rs`：`preview` 只在 ≤512 字节时才有，而且是 `chars().take(200)`。
#: 到 200 字的 preview 可能是**截断**的，所以只核前缀。
PREVIEW_FULL_CHARS = 200


def text_evidence(preview, text) -> bool:
    """投影里的正文与屏上那格正文能不能算"同一条"（空正文**不是**证据）。"""
    if not preview or not text:
        return False
    if len(preview) < PREVIEW_FULL_CHARS:
        return preview == text
    return text.startswith(preview)


def _bound_evidence(intent, text) -> bool:
    if text_evidence(intent.text, text):
        return True
    if not intent.original_digest:
        return False
    from .attachment_ref import DISPLAY_ATTACHMENT_PREFIX

    # 只有按 turn 绑定过的气泡可以扣除展示层附加的文件名。
    words = intent.text.strip()
    if len(intent.text) >= PREVIEW_FULL_CHARS:
        return text.startswith(words)
    return text == words or text.startswith(words + DISPLAY_ATTACHMENT_PREFIX)


def _canonical_user_bubbles(panel) -> list:
    """canonical 用户气泡（插话与"核不准"的那些不算：它们不占撤回的序号）。"""
    out = []
    for item in (getattr(panel, "_bubbles", ()) or ()):
        if str(getattr(item, "role", "")) != "user":
            continue
        bound = getattr(item, "recall_action_bound", None)
        if bound is not None and not bound.ok():
            continue
        out.append(item)
    return out


def _harness_target(panel, bubble) -> Target:
    lane = getattr(panel, "_harness_lane", None)
    getter = getattr(lane, "recall_intents", None)
    if not callable(getter):
        return Target(reason="这一窗没有 Harness 接线")
    try:
        intents = tuple(getter() or ())
    except Exception:                        # noqa: BLE001 - 读不到就是没有
        intents = ()
    session_id = ""
    id_getter = getattr(lane, "harness_session_id", None)
    if callable(id_getter):
        try:
            session_id = str(id_getter() or "")
        except Exception:                    # noqa: BLE001
            session_id = ""
    text = str(bubble.text() or "")

    # ① 提交时记下的真实身份（长消息没有 preview 时**唯一**的证据）
    record: tuple = ()
    recorder = getattr(lane, "recall_turn_record", None)
    if callable(recorder):
        try:
            record = tuple(recorder(bubble) or ())
        except Exception:                    # noqa: BLE001
            record = ()
    recorded = ""
    turn_getter = getattr(lane, "recall_turn_for", None)
    if record and callable(turn_getter):
        try:
            recorded = str(turn_getter(bubble) or "")
        except Exception:                    # noqa: BLE001
            recorded = ""
        if not recorded:
            # 有登记、但登记里的 (会话, 分支) 与现在不符（或核不出来）：**不绑**。
            # 这一类格子可能还挂在屏上（切会话的瞬间、queued/stale），但绝不许拿旧 turn
            # 去解释当前投影（复审 P1）。
            return Target(reason="这一格属于另一个会话/分支（切换之后它不能再用）")
    if recorded:
        intent = next((item for item in intents if item.turn_id == recorded), None)
        if intent is None:
            return Target(reason="投影里还没有这一轮的记录（等它的 user_intent 到齐）")
        if intent.text and text and not _bound_evidence(intent, text):
            return Target(reason="正文对不上（提交记录说的一轮与这一格的正文不符）")
        return Target(engine=ENGINE_HARNESS, turn_id=recorded,
                      anchor_event_id=intent.event_id, session_id=session_id,
                      text=intent.text or text, expected_branch=record[1])

    # ② 没有提交记录：只能靠"从末尾对齐 + 正文证据"
    if not intents:
        return Target(reason="还没读到这一分支的回合记录（连上之后才有入口）")
    bubbles = _canonical_user_bubbles(panel)
    try:
        index = bubbles.index(bubble)
    except ValueError:
        return Target(reason="这一格不是可撤回的用户消息（插话/核不准的那一格）")
    offset = len(bubbles) - len(intents)     # 历史分页插在开头，所以**从末尾对齐**
    position = index - offset
    if position < 0 or position >= len(intents):
        return Target(reason="这一格比投影里的回合还早（翻页读回来的轮次按那一页的身份走）")
    intent = intents[position]
    if not text_evidence(intent.text, text):
        return Target(reason="缺少可核的正文证据（长消息要看提交记录；空正文不猜）")
    return Target(engine=ENGINE_HARNESS, turn_id=intent.turn_id,
                  anchor_event_id=intent.event_id, session_id=session_id,
                  text=intent.text or text)


def _old_engine_target(panel, bubble) -> Target:
    """旧引擎：第 N 个用户气泡 ↔ 第 N 条**可见**用户消息（正文还要逐字相同）。"""
    from . import session as session_view

    try:
        visible = session_view.visible_messages(panel.config, panel.session)
    except Exception:  # noqa: BLE001 - 读不出历史就不给入口
        return Target(reason="读不到这一条会话的历史")
    users = [message for message in visible if str(getattr(message, "role", "")) == "user"]
    bubbles = [item for item in (getattr(panel, "_bubbles", ()) or ())
               if str(getattr(item, "role", "")) == "user"]
    try:
        index = bubbles.index(bubble)
    except ValueError:
        return Target(reason="这一格不在消息区里")
    if index >= len(users):
        return Target(reason="这一格还没有对应的落盘消息")
    message = users[index]
    if str(getattr(message, "content", "") or "") != str(bubble.text() or ""):
        return Target(reason="正文对不上（序号蒙对也不算）")
    turn = str(getattr(message, "message_id", "") or "")
    if not turn:
        return Target(reason="这一条消息没有 id")
    return Target(engine=ENGINE_OLD, turn_id=turn, text=str(message.content or ""))


def _is_running(panel, bubble, target: Target) -> bool:
    """"停止并编辑"与"编辑后重发"只差在这个判据上：**这一格那一轮**在跑才叫运行中。

    修前旧引擎那一支写的是 `bubbles[-1] is 最后一条用户气泡`（左右恒等），于是一个在飞
    请求会把屏幕上**每一格**用户消息都标成「停止并编辑」（复审 P1-A）。
    """
    if not target.ok():
        return False
    if getattr(panel, "_active_request_id", None) is None:
        return False
    if target.engine == ENGINE_HARNESS:
        lane = getattr(panel, "_harness_lane", None)
        getter = getattr(lane, "recall_turn_id", None)
        try:
            return callable(getter) and str(getter() or "") == target.turn_id
        except Exception:                    # noqa: BLE001
            return False
    # 旧引擎：面板一次只有一个在飞回合，它就是**最后那一格** canonical 用户消息
    bubbles = _canonical_user_bubbles(panel)
    return bool(bubbles) and bubbles[-1] is bubble


def mark_non_canonical(bubble, reason: str) -> None:
    """把一格用户气泡标成**不参与撤回**（插话等）：入口不显示、也不占 canonical 序号。

    标记就是一条"绑不上"的 `Target`（带原因）：`mode()` 因此恒为隐藏，`hidden_reason()`
    说得出为什么；`_canonical_user_bubbles` 也不把它算进序号（复审 P1-2）。
    """
    if bubble is None:
        return
    bubble.recall_action_bound = Target(reason=str(reason or "这不是可撤回的用户消息"))
    action = getattr(bubble, "recall_action", None)
    if action is not None:
        try:
            action.sync()
        except RuntimeError:                 # 控件已随面板销毁
            pass


# ---------------------------------------------------------------- 历史分页的绑定
class HistoryRecall:
    """历史分页那一页的撤回上下文：把 (身份, 锚点) 交给每一格用户消息。"""

    def __init__(self, identity, events) -> None:
        self.identity = identity
        self.anchors = {item.turn_id: item for item in recall.intents(events)}

    def bind(self, bubble, turn) -> None:
        """把这一格绑到那一轮上；核不准就**不绑**（并记下原因，界面据此不给入口）。"""
        action = getattr(bubble, "recall_action", None)
        if action is None:
            return
        turn_id = str(getattr(turn, "turn_id", "") or "")
        text = str(getattr(turn, "user_text", "") or "")
        intent = self.anchors.get(turn_id)
        if intent is None:
            bubble.recall_action_bound = Target(reason="这一轮在投影里没有 user_intent 锚点")
        elif intent.text and text and not _bound_evidence(intent, text):
            # 身份是显式的（turn id 来自这一页），正文只是**附加证据**：对不上就不绑。
            # 长消息的 preview 是截断的，按前缀核（`text_evidence`），否则会误伤长历史轮。
            bubble.recall_action_bound = Target(reason="正文对不上（这一页的锚点不属于它）")
        else:
            bubble.recall_action_bound = Target(
                engine=ENGINE_HARNESS, turn_id=turn_id, anchor_event_id=intent.event_id,
                session_id=str(getattr(self.identity, "session_id", "") or ""),
                branch_id=str(getattr(self.identity, "branch_id", "") or ""),
                text=text, intent=intent)
        action.sync()


def history_context(identity, events) -> HistoryRecall:
    """历史分页读回一页之后的撤回上下文（同一份 `RecallAction` 与 `message_recall`）。"""
    return HistoryRecall(identity, events)


class RecallAction(QObject):
    """绑在**一格用户消息**上的撤回入口（动作行 + 一次点击的编排）。"""

    #: 点了（测试与诊断用；真正的动作在 `perform` 里同步做完）。
    requested = Signal()

    def __init__(self, bubble) -> None:
        super().__init__(bubble)
        self.bubble = bubble
        # 先不挂父控件：`attach_to` 会把它放进气泡既有的动作行（加入布局时由 Qt 认父）
        self.button = QPushButton(LABEL_COMPLETED)
        # 视觉**沿用**既有 hover 动作（同一份 QSS 规则：透明底 / 12px / 焦点环）：
        # 不新增常驻按钮，也不新增一套配色，更不新增第二种动效。
        self.button.setObjectName("assistant-turn-action")
        self.button.setFlat(True)
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.setAutoDefault(False)
        self.button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.button.setFixedHeight(ACTION_ROW_HEIGHT)
        self.button.setAccessibleName(LABEL_COMPLETED + "（撤回这一条消息）")
        self.button.clicked.connect(self.perform)
        # Enter / Return 也要能按下去（`QPushButton` 只在对话框里才有默认键行为）
        self.button.installEventFilter(self)
        self.button.hide()
        self._tick = QTimer(self)
        self._tick.setInterval(TICK_MS)
        self._tick.timeout.connect(self._on_tick)
        #: 点击之后、worker 还没回来的那一小段：卡片处于 pending（按钮不可再点）。
        self._pending = False

    def _on_tick(self) -> None:
        """可见期间每秒重算一次：这一轮开始/结束会把标签从「编辑后重发」换成「停止并编辑」。

        为什么不是挂服务信号：`panel.service` 是**懒属性**，碰它可能就地造一个真的
        `ChatService`（那是面板的接线时机，不该由一个消息格来决定）；而且撤回入口是
        旁路，绝不该影响面板的终态路径。只在"用户正看着这一枚动作"时刷新，成本为零。
        """
        try:
            if self.button.isVisible():
                self.sync()
            else:
                self._tick.stop()
        except RuntimeError:
            self._tick.stop()

    @property
    def bar(self):
        """这一枚动作所在的那一行（与「复制」**同一行**：一次 hover 只出一行）。"""
        return getattr(self.bubble, "action_row", None)

    def attach_to(self, layout) -> None:
        """把按钮放进气泡既有的 hover 动作行（`cards` 建好那一行之后调一次）。

        位置在最前：hover 时那一行是「编辑后重发 · 复制」——撤回排在复制左边，它是这一格
        更常用的那个动作（复制一条自己刚发的消息不常见）。
        """
        if layout is None:
            return
        layout.insertWidget(0, self.button)

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        """Enter / Return 也要能按下去：`QPushButton` 只在对话框里才有默认键行为。"""
        if obj is self.button and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.button.click()
                return True
        return super().eventFilter(obj, event)

    # ---- 显示 -----------------------------------------------------------
    def resolved(self) -> Target:
        """这一格此刻的撤回身份（绑定过的历史轮直接用它，否则现算）。"""
        return target(_panel_for(self.bubble), self.bubble)

    def hidden_reason(self) -> str:
        """没有入口时**为什么**（空串 = 有入口）。诊断与 tooltip 都读它。"""
        resolved = self.resolved()
        return "" if resolved.ok() else (resolved.reason or "拿不到这一轮的撤回身份")

    def mode(self) -> str:
        """现在这一格该显示什么动作（空串 = 不显示）。"""
        panel = _panel_for(self.bubble)
        if panel is None:
            return MODE_HIDDEN
        resolved = self.resolved()
        if not resolved.ok():
            return MODE_HIDDEN
        return MODE_RUNNING if _is_running(panel, self.bubble, resolved) else MODE_COMPLETED

    def sync(self) -> None:
        """按"hover / 焦点 / 这一轮的状态"重算这一枚动作（`cards` 的既有入口调它）。

        **绝不抛**：它在面板收口/销毁的路径上被调用，一个坏掉的撤回入口不能把整轮
        收口带下去（`_on_finished` 里再抛一次，"这一轮没有收口"就是真的收不了口）。
        """
        try:
            visible_here = bool(getattr(self.bubble, "_hovered", False)) or bool(
                self.bubble._focus_inside())
        except (AttributeError, RuntimeError):
            return
        if self._pending:
            # 撤回请求已经发出、worker 还没回来：卡片保持 pending，按钮不可再点。
            try:
                if self.button.text() != LABEL_PENDING:
                    self.button.setText(LABEL_PENDING)
                self.button.setEnabled(False)
                self.button.show()
            except RuntimeError:
                return
            return
        try:
            self.button.setEnabled(True)
        except RuntimeError:
            pass
        if not visible_here:
            self.button.hide()
            self._tick.stop()
            return
        try:
            panel = _panel_for(self.bubble)
            resolved = target(panel, self.bubble)
            if not resolved.ok():
                if resolved.reason and self.button.isVisible():
                    self.bubble.setToolTip(resolved.reason)
                self.button.hide()
                self._tick.stop()
                return
            label = LABEL_RUNNING if _is_running(panel, self.bubble, resolved) else LABEL_COMPLETED
            if self.button.text() != label:
                self.button.setText(label)
                self.button.setAccessibleName(label + "（撤回这一条消息）")
            self.button.show()
            if not self._tick.isActive():
                self._tick.start()
        except RuntimeError:          # 控件已随面板销毁
            return

    # ---- 动作 -----------------------------------------------------------
    def perform(self):
        """点下去：选对入口 → 撤回 → 把结论说清楚。返回 `RecallOutcome`。"""
        panel = _panel_for(self.bubble)
        if panel is None:
            return recall.RecallOutcome(recall.STATUS_UNSUPPORTED, reason="找不到宿主窗口，撤不回")
        resolved = self.resolved()
        if not resolved.ok():
            reason = resolved.reason or "这一条现在没有可用的撤回入口"
            self._report(recall.RecallOutcome(recall.STATUS_UNSUPPORTED, reason=reason))
            return recall.RecallOutcome(recall.STATUS_UNSUPPORTED, reason=reason)
        engine, turn = resolved.engine, resolved.turn_id
        key = (engine, turn)
        if key in _IN_FLIGHT:
            return recall.RecallOutcome(recall.STATUS_BUSY, turn_id=turn,
                                        reason="这一条正在撤回，等它出结果")
        _IN_FLIGHT.add(key)
        self._set_pending(True)
        try:
            if engine == ENGINE_HARNESS:
                outcome = recall.recall_message(
                    panel, turn_id=turn, anchor_event_id=resolved.anchor_event_id,
                    session_id=resolved.session_id, branch_id=resolved.branch_id,
                    bound_intent=resolved.intent, expected_branch=resolved.expected_branch)
            else:
                outcome = recall.recall_old_engine(panel, turn_id=turn)
        except Exception as exc:  # noqa: BLE001 - 撤回失败必须如实说，不许吞
            outcome = recall.RecallOutcome(recall.STATUS_FAILED, turn_id=turn,
                                           reason=f"撤回没有完成：{exc}；输入区没有改动")
        finally:
            self._set_pending(False)
            _IN_FLIGHT.discard(key)
        self.requested.emit()
        self._report(outcome)
        try:
            self.sync()
        except RuntimeError:          # 撤回成功后气泡可能已经被重建（旧控件已删）
            pass
        return outcome

    def _set_pending(self, flag: bool) -> None:
        """点击后的 pending 态：按钮改成「正在撤回…」并暂时不可再点（收口时恢复）。

        worker 在后台做网络（身份/撤回/原话），GUI 线程用嵌套事件循环等它——这一小段里
        卡片先显示 pending，用户看得见"点了、正在做"，而不是以为没反应又点一次。
        """
        self._pending = bool(flag)
        try:
            self.button.setEnabled(not flag)
            if flag:
                self.button.setText(LABEL_PENDING)
                self.button.show()
        except RuntimeError:          # 控件已随面板销毁
            pass

    def _report(self, outcome) -> None:
        """把结论摆到屏上。成功/未落盘那两句由 `message_recall._announce` 说过，这里不重复。"""
        if outcome.status in (recall.STATUS_OK, recall.STATUS_RESTORED_UNSAVED):
            return
        panel = _panel_for(self.bubble)
        if panel is None:
            return
        text = str(getattr(outcome, "reason", "") or "").strip() or "撤回没有完成"
        missing = tuple(getattr(outcome, "missing", ()) or ())
        if missing:
            text += "\n" + "\n".join(f"· {item}" for item in missing)
        show = getattr(panel, "_set_problem", None) or getattr(panel, "_show_attachment_problem", None)
        if callable(show):
            try:
                show(PROBLEM_RECALL, text)
            except TypeError:         # 别名是 `_show_attachment_problem(message, kind=...)`
                show(text, kind=PROBLEM_RECALL)


def attach(bubble):
    """给**用户**那一格装上撤回入口；助手那一格返回 None（它没有这个动作）。"""
    if str(getattr(bubble, "role", "")) != "user":
        return None
    return RecallAction(bubble)


def perform(bubble):
    """点这一格上的动作（测试与"更多"菜单共用同一个落点）。"""
    action = getattr(bubble, "recall_action", None)
    if action is None:
        return recall.RecallOutcome(recall.STATUS_UNSUPPORTED, reason="这一格没有撤回入口")
    return action.perform()


__all__ = [
    "ENGINE_HARNESS",
    "ENGINE_OLD",
    "LABEL_COMPLETED",
    "LABEL_RUNNING",
    "MODE_COMPLETED",
    "MODE_HIDDEN",
    "MODE_RUNNING",
    "PROBLEM_RECALL",
    "STATUS_BUSY",
    "RecallAction",
    "attach",
    "mark_non_canonical",
    "perform",
    "reset_in_flight",
    "text_evidence",
    "target",
]
