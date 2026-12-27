"""Host-side receipts for accepted goal-strip gestures, separate from model messages."""

import hashlib
import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..config_write_lock import ConfigWriteError, config_write_lock, locked_update_json, read_json_dict
from .goal_attest import CONFIRMED_CAPTION

PROBLEM_KEY = "goal_action_history"
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class GoalAction:
    action: str
    goal_id: str
    revision: int
    objective: str
    turn_id: str
    criterion_id: str = ""
    statement: str = ""
    note: str = ""
    basis_turn_id: str = ""
    recorded_at: str = ""
    display_text: str = ""

    def text(self) -> str:
        if self.display_text:
            return self.display_text
        if self.action == "attest":
            return (f"你的操作 · {CONFIRMED_CAPTION}：「{self.statement}」；"
                    f"核对说明：「{self.note}」")
        verb = "暂停" if self.action == "stop" else "继续"
        return f"你的操作 · 你{verb}了目标：「{self.objective}」"

    def key(self) -> str:
        return json.dumps((self.action, self.goal_id, self.revision,
                           self.turn_id if self.action == "resume" else self.criterion_id))

    @classmethod
    def of(cls, method, goal, args, turn_id, *, display_text=""):
        if method == "attest":
            criterion_id, note = args
            criterion = next((row for row in goal.criteria() if row.get("id") == criterion_id), {})
            return cls(method, goal.goal_id, goal.revision, goal.objective, turn_id,
                       criterion_id, str(criterion.get("statement") or criterion_id), note.strip(),
                       str(criterion.get("turnId") or ""))
        return cls(method, goal.goal_id, goal.revision, goal.objective, turn_id,
                   display_text=display_text)


@dataclass(frozen=True)
class _RecordedAction:
    identity: dict
    action: GoalAction
    saved: bool


def _session_key(session_id):
    return hashlib.sha256(session_id.encode()).hexdigest()


def _scope_key(identity):
    scope = tuple(identity.get(field) for field in ("profileId", "backendId", "sessionId", "branchId"))
    if all(isinstance(value, str) and value for value in scope):
        return scope
    return None


def _scope_path(root, identity):
    """留痕落盘的位置；身份不齐（任何一格不是非空字符串）就没有位置，不猜。"""
    scope = _scope_key(identity)
    if scope is None:
        return None
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    return root / f"{_session_key(identity['sessionId'])}-{key}.json"


def _record_action(root, identity, action) -> bool:
    """把一次已受理的操作写进会话留痕（**只认 root 与纯数据**，不认面板）。

    为什么单独一个函数：这条记录在 worker 线程上跑（`bind` 交出去的那次动作），而
    `GoalActionHistory` 握着面板。闭包捕获 `self` 就等于把控件交给 worker 线程——
    面板销毁之后 wrapper 的最后一次释放会落在那里（`pet/qt_delivery.py` 记的那族）。
    """
    path = _scope_path(root, identity)
    if path is None:
        return False

    def append(data):
        row = asdict(action)
        row["recorded_at"] = datetime.now(timezone.utc).isoformat()
        data.setdefault(action.key(), row)

    try:
        locked_update_json(path, append)
    except (ConfigWriteError, OSError):
        log.warning("目标动作已受理，但会话留痕写入失败", exc_info=True)
        return False
    return True


class GoalActionHistory:
    def __init__(self, panel):
        self.panel = panel
        self._root = Path(panel.config.dir) / "harness" / "goal-actions"
        self.widgets = []
        self._actions = {}

    def bind(self, call, identity, method, goal, args):
        if goal is None:
            return call
        lane = getattr(self.panel, "_harness_lane", None)
        turn_id = self._turn_anchor(identity, lane)
        if lane is not None and not turn_id and not self.panel._ensure_session_created():
            self.panel._set_problem(PROBLEM_KEY, "这条会话无法保存，尚未发送目标操作。")
            return lambda: False
        action = GoalAction.of(method, goal, args, turn_id)
        root = self._root

        def run():
            # 只闭包 root（Path）、身份与这次动作：worker 帧里没有面板，也没有本对象。
            if not call():
                return False
            return _RecordedAction(identity, action, _record_action(root, identity, action))

        return run

    @staticmethod
    def _turn_anchor(identity, lane):
        if lane is None:
            return ""
        if lane.turn is not None:
            return lane.turn.harness_turn_id
        view = lane.last_view
        if view is not None and view.session_id == identity.get("sessionId"):
            return view.turn_id
        return ""

    def finish(self, result):
        if not isinstance(result, _RecordedAction):
            return result
        if result.saved:
            self.publish(result.identity, result.action)
        else:
            self.show_write_failure(result.identity)
        return True

    def _path(self, identity):
        return _scope_path(self._root, identity)

    def discard(self, session_id):
        from .harness_session import session_token

        if not self._root.is_dir():
            return
        key = _session_key(session_token(session_id))
        try:
            with config_write_lock(self._root):
                for path in self._root.glob(f"{key}-*.json"):
                    path.unlink(missing_ok=True)
        except (ConfigWriteError, OSError):
            log.warning("目标操作记录未能删除", exc_info=True)

    def _local_scope(self):
        """GUI 只用既有身份。在线调用 assistant.identity 会同步等待 history.memorySources。"""
        lane = getattr(self.panel, "_harness_lane", None)
        assistant = getattr(lane, "_assistant", None)
        if assistant is None:
            return None
        session = lane.harness_session_id()
        client = getattr(assistant, "_client", None)
        if client is None:
            # 显式走离线解析，避免检查连接之后、取身份之前发生换连。
            identity = assistant._history_identity(session, client=None)
        else:
            source = lane.turn or lane._history_pager
            if (source is None or source.client is not client or client.failure is not None
                    or getattr(source, "_refresh", None) is not None):
                return None
            identity = source.identity
            if lane.turn is not None and lane._selected_branch(session) != identity.branch_id:
                return None
        scope = self.wire_scope(identity)
        if scope.get("sessionId") != session or _scope_key(scope) is None:
            return None
        return scope

    def _is_current(self, identity):
        try:
            current = self._local_scope()
            return bool(current) and all(identity.get(key) == value for key, value in current.items())
        except Exception:  # noqa: BLE001 - 不能确认归属的回执不上屏
            log.warning("目标操作回执归属无法核对，已跳过显示", exc_info=True)
            return False

    def publish(self, identity, action, *, before=None):
        if self._is_current(identity):
            if action.key() in self._actions:
                return
            self._actions[action.key()] = action
            self.show(action, before=before)
            self.panel._sync_empty_state()
            self.panel._scroll_to_bottom_soon()

    def accept(self, identity, action, *, before=None):
        if self.record(identity, action):
            self.publish(identity, action, before=before)
        else:
            self.show_write_failure(identity)

    def show_write_failure(self, identity):
        if self._is_current(identity):
            self.panel._set_problem(PROBLEM_KEY, "引擎已接受目标操作，但会话记录没有写入磁盘。")

    @staticmethod
    def wire_scope(identity):
        if identity is None:
            return {}
        return {"profileId": identity.profile_id, "backendId": identity.backend_id,
                "sessionId": identity.session_id, "branchId": identity.branch_id}

    def record(self, identity, action):
        return _record_action(self._root, identity, action)

    def load(self, identity):
        self._actions = {action.key(): action for action in self._read(identity)}

    def _read(self, identity):
        path = self._path(identity)
        if path is None:
            return ()
        data, status = read_json_dict(path)
        if status != "ok":
            if status != "missing":
                log.warning("目标操作记录读不到：%s", status)
            return ()
        receipts = []
        for row in data.values():
            try:
                action = GoalAction(**row)
            except TypeError:
                continue
            if action.action in ("attest", "stop", "resume"):
                receipts.append(action)
        return tuple(receipts)

    def show(self, action, *, before=None, at=None):
        from .cards import StepBar

        panel = self.panel
        row = StepBar(panel.conversation_body, step_lines=1, action_receipt=True)
        row.add_line(action.text())
        row.setToolTip(f"目标：{action.goal_id}" + (
            f" · 判据：{action.criterion_id}" if action.criterion_id else ""))
        layout = panel.conversation_layout
        index = layout.indexOf(before) if before is not None else layout.count() - 1
        layout.insertWidget(index if at is None else at, row)
        self.widgets.append(row)
        return row

    def clear(self):
        self._clear_widgets()
        self._actions.clear()
        if PROBLEM_KEY in getattr(self.panel, "_problems", {}):
            self.panel._clear_problem(PROBLEM_KEY)

    def restore_local(self):
        try:
            scope = self._local_scope()
            if scope is not None:
                self.load(scope)
                self.restore({}, first_index=0)
                return
            if getattr(self.panel, "_harness_lane", None) is not None:
                log.info("目标操作留痕暂未载入，等待引擎确认会话分支")
        except Exception:  # noqa: BLE001 - 可选留痕不能中断后续的会话和草稿装载
            log.warning("目标操作留痕恢复失败，已跳过", exc_info=True)
        self._actions.clear()
        self._clear_widgets()

    def _clear_widgets(self):
        for row in self.widgets:
            row.setParent(None)
            row.deleteLater()
        self.widgets.clear()

    def restore(self, turn_widgets, *, first_index, automatic_turns=()):
        from .goal_continue import automatic_display

        self._clear_widgets()
        layout = self.panel.conversation_layout
        after = {}
        auto = {turn.turn_id: GoalAction("resume", "", 0, "", turn.turn_id,
                                        display_text=automatic_display(turn.automatic_goal_number))
                for turn in automatic_turns if getattr(turn, "automatic_goal_number", 0)}
        actions = [action for action in self._actions.values()
                   if action.action != "resume" or action.turn_id not in auto]
        for action in (*actions, *auto.values()):
            turn = turn_widgets.get(action.turn_id, ())
            if turn:
                if action.action == "resume":
                    self.show(action, before=turn[0])
                else:
                    anchor = after.get(action.turn_id, turn[-1])
                    after[action.turn_id] = self.show(action, at=layout.indexOf(anchor) + 1)
            else:
                self.show(action, at=first_index)
                first_index += 1
        self.panel._sync_empty_state()

    def is_continuation(self, turn_id):
        return any(action.action == "resume" and action.turn_id == turn_id
                   for action in self._actions.values())
