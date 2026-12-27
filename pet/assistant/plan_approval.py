from __future__ import annotations

import logging
from dataclasses import dataclass

from . import heavy_imports
from .cards import STATE_FAILED

harness_lane_mod = heavy_imports.lazy_module("pet.assistant.harness_lane")
plan_mode_mod = heavy_imports.lazy_module("pet.assistant.plan_mode")
turn_mod = heavy_imports.lazy_module("pet.assistant.turn")
log = logging.getLogger(__name__)

#: 计划已批准、但这一轮还在跑：派发被排到收口之后（`_start_pending_plan`）。
PENDING_PLAN_START = "pending"

#: 用户停掉这一轮时，那份待派发的批准作废成一句可见说明。计划本身**不动**：批准仍有效，
#: 版本号也没有被改写——只是「自动开始」在这次停止里被撤掉了。
PENDING_PLAN_STOPPED = "已批准的计划这次没有自动开始；要执行它，发一句「继续」。"
PENDING_PLAN_STOPPED_DETAIL = (
    "你按了停止：原本排在收口之后的自动派发被撤掉。"
    "批准仍然有效，计划版本没有被改写。")


#: 计划批准之后自动派发的那条**用户可见指令**（4.5.0 P0-3）。
#:
#: 为什么是一句"用户说的话"而不是一条伪造的助手回答：批准之后要真的开一个回合，而
#: 回合的输入天然属于用户——它是用户点「开始执行」这一下的语义。写成用户消息，历史、
#: 落盘、`U0,A0` 顺序、记忆提炼（`memory_text` 同一条字符串）全都自动正确；写成助手
#: 正文则是把"没发生过的一段回答"塞进档案，那是最难被用户发现的一类造假。
#: 计划正文不必在这里重复：`plan_mode` 的 `executing` 注入段已经把它带进 system 提示。
APPROVED_PLAN_INSTRUCTION = "按已批准计划开始执行。"


def failure_text(prefix: str, exc: BaseException) -> str:
    """One visible line for a failed approve/dispatch, keeping the original diagnosis.

    The broad ``except Exception`` at the dispatch sites also catches ``TypeError`` — a
    call-signature drift in this very module, not a model or engine failure. Swallowing it
    into a bare "派发失败" hides which keyword changed and sends the reader looking at the
    model. The exception's type and its own words are therefore always kept; a ``TypeError``
    says what it is.
    """
    detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    if isinstance(exc, TypeError):
        return f"{prefix}（接线签名不一致：{detail}）"
    return f"{prefix}（{detail}）"


#: 待派发的批准换到了另一个会话 / 分支 / 上下文代次：静默作废，不往新上下文里发。
_PLAN_CONTEXT_CHANGED = "计划批准所属的会话或分支已切换"


@dataclass(frozen=True)
class _PlanBinding:
    """一份已批准计划的派发归属：本地会话、版本、当时的有效 owner 与上下文代次。"""

    session_id: str
    revision: int
    owner: object
    context: tuple

    @property
    def key(self) -> tuple:
        return (self.session_id, self.revision)


def _guard_plan_state(original):
    """面板 `plan_state` 的 owner 守卫：executing 只属于批准落实的那条线上 owner。"""

    def plan_state(self):
        state = original(self)
        if str(state or "") != plan_mode_mod.STATE_EXECUTING:
            return state
        try:
            snapshot = self._plan_snapshot()
            owner = self._plan_owner()
        except Exception:  # noqa: BLE001 - 归属算不出按未批准读，不放执行说明
            return plan_mode_mod.STATE_OFF
        if snapshot is None or not plan_mode_mod.approval_matches(snapshot, owner=owner):
            return plan_mode_mod.STATE_OFF
        return state

    plan_state._plan_owner_guarded = True
    plan_state.__name__ = getattr(original, "__name__", "plan_state")
    plan_state.__doc__ = getattr(original, "__doc__", None)
    return plan_state


def _guard_plan_snapshot(original):
    """面板 `_plan_snapshot` 的同一守卫：换 owner 后不再把 P 的批准卡/派发快照借出去。"""

    def _plan_snapshot(self):
        snapshot = original(self)
        if snapshot is None or not plan_mode_mod.can_execute_plan(snapshot):
            return snapshot
        try:
            owner = self._plan_owner()
        except Exception:  # noqa: BLE001 - 归属算不出按未批准读
            return None
        if not plan_mode_mod.approval_matches(snapshot, owner=owner):
            return None
        return snapshot

    _plan_snapshot._plan_owner_guarded = True
    _plan_snapshot.__name__ = getattr(original, "__name__", "_plan_snapshot")
    _plan_snapshot.__doc__ = getattr(original, "__doc__", None)
    return _plan_snapshot


class PlanApprovalMixin:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        state_method = cls.__dict__.get("plan_state")
        if callable(state_method) and not getattr(state_method, "_plan_owner_guarded", False):
            cls.plan_state = _guard_plan_state(state_method)
        snapshot_method = cls.__dict__.get("_plan_snapshot")
        if (callable(snapshot_method)
                and not getattr(snapshot_method, "_plan_owner_guarded", False)):
            cls._plan_snapshot = _guard_plan_snapshot(snapshot_method)

    def _plan_owner(self):
        """此刻输入区 / 队列共用的有效 owner（Harness = 线上会话 + 分支）。"""
        resolve = getattr(self, "_composer_owner", None)
        if callable(resolve):
            try:
                return resolve()
            except Exception:  # noqa: BLE001 - 算不出归属就按本地会话兜底（更严）
                log.info("计划批准归属解析失败", exc_info=True)
        from .turn_queue import ComposerOwner

        current = getattr(self, "_current_session_id", None)
        return ComposerOwner(str(current() or "") if callable(current) else "")

    def _plan_context(self) -> tuple:
        """上下文代次 `(lane 代次, 输入代次, 线上会话)`；换上下文任一项变化即失效。"""
        lane = getattr(self, "_harness_lane", None)
        epoch = 0
        online = None
        if lane is not None:
            try:
                epoch = int(getattr(lane, "_context_epoch", 0) or 0)
            except (TypeError, ValueError):
                epoch = -1
            resolve = getattr(lane, "harness_session_id", None)
            if callable(resolve):
                try:
                    online = str(resolve() or "")
                except Exception:  # noqa: BLE001 - 读不到线上 id 按未知记账
                    online = None
        try:
            composer = int(getattr(self, "_composer_epoch", 0) or 0)
        except (TypeError, ValueError):
            composer = -1
        return (epoch, composer, online)

    def _plan_context_matches(self, saved) -> bool:
        current = self._plan_context()
        if tuple(saved[:2]) != current[:2]:
            return False
        # 批准时还没有 lane：线上会话这一格按未绑定处理；代次仍逐项核对。
        return saved[2] is None or saved[2] == current[2]

    def _plan_binding_matches(self, binding) -> bool:
        if not isinstance(binding, _PlanBinding):
            return False
        if str(self._current_session_id() or "") != binding.session_id:
            return False
        if self._plan_owner() != binding.owner:
            return False
        return self._plan_context_matches(binding.context)

    def _pending_plan_slot(self):
        slot = self.__dict__.get("_pending_plan_binding")
        if slot is None:
            return None
        if not self._plan_binding_matches(slot):
            self.__dict__["_pending_plan_binding"] = None
            return None
        return slot

    @property
    def _pending_plan_start(self):
        slot = self._pending_plan_slot()
        return None if slot is None else slot.key

    @_pending_plan_start.setter
    def _pending_plan_start(self, value):
        if value is None:
            self.__dict__["_pending_plan_binding"] = None
            return
        if isinstance(value, _PlanBinding):
            self.__dict__["_pending_plan_binding"] = value
            return
        try:
            session_id, revision = value
        except (TypeError, ValueError):
            self.__dict__["_pending_plan_binding"] = None
            return
        self.__dict__["_pending_plan_binding"] = _PlanBinding(
            str(session_id or ""), int(revision or 0), self._plan_owner(), self._plan_context())

    def approve_plan(self, *, expect_revision: int | None = None) -> str:
        """批准卡面版本；忙时仅延后派发，不延后批准。"""
        session_id = self._current_session_id()
        try:
            snapshot = plan_mode_mod.approve(
                self.config, session_id, expect_revision=expect_revision,
                approval=self._plan_owner())
        except plan_mode_mod.PlanModeError as exc:
            self._refresh_plan_ui()
            self._set_state(str(exc), kind=STATE_FAILED)
            return str(exc)
        self._refresh_plan_ui()
        # 新的一次批准替换掉上一份计划留下的"没有自动开始"（那条说的是旧版本）。
        from .problem_notice import PROBLEM_PLAN_START

        self._clear_problem(PROBLEM_PLAN_START)
        started, reason = self._start_approved_plan(snapshot)
        if started:
            return "计划已批准，执行回合已启动。"
        if reason == PENDING_PLAN_START:
            said = "计划已批准：这一轮还在跑，等它收口就自动按计划开始执行。"
            self._set_state(
                said, kind="busy",
                tooltip="批准已经落盘（工具闸门已放行）。这一轮收口之后会立刻派发执行回合，"
                        "不用再点一次。")
            return said
        said = (f"计划已批准，但这一轮没有启动：{reason}。"
                "计划仍在「执行中」——直接发一句「继续」就会按计划开始。")
        self._set_state(
            said, kind=STATE_FAILED,
            tooltip="批准已经落盘（工具闸门已放行），只是新回合没派出去；"
                    "再发一句话就会按这份已批准的计划执行。")
        return said

    def _on_plan_approve_clicked(self, revision: int) -> None:
        if self.sender() is self.plan_card():
            self.approve_plan(expect_revision=revision)

    def _start_approved_plan(self, snapshot, *, binding=None) -> tuple[bool, str]:
        """在同一会话、同一 owner、同一上下文只派发一次该批准版本。"""
        if snapshot is None or not plan_mode_mod.can_execute_plan(snapshot):
            return False, "这份计划没有被批准"
        session_id = str(self._current_session_id() or "")
        key = (session_id, int(getattr(snapshot, "revision", 0) or 0))
        if binding is None:
            binding = _PlanBinding(key[0], key[1], self._plan_owner(), self._plan_context())
        elif not self._plan_binding_matches(binding):
            return False, _PLAN_CONTEXT_CHANGED
        if not plan_mode_mod.approval_matches(
                snapshot, owner=binding.owner, revision=binding.revision):
            return False, _PLAN_CONTEXT_CHANGED
        if key == self._approved_plan_turn:
            return False, "这一份计划已经在执行了"
        if self._busy:
            self._pending_plan_start = binding
            return False, PENDING_PLAN_START
        lane, refusal = harness_lane_mod.send_lane(self)
        if refusal:
            # 引擎开着却拿不到接线：这一轮**不派发**，也不回退旧引擎（同一句话交给另一个
            # 引擎，就是"批准执行"被两套东西各跑一遍的入口）。
            self._set_state(refusal, kind=STATE_FAILED)
            return False, refusal
        if not self._plan_binding_matches(binding):
            return False, _PLAN_CONTEXT_CHANGED
        if lane is None:
            started, reason = self._dispatch_legacy_approved_plan(binding=binding)
        else:
            try:
                self._ensure_exec_runtime()
                started = lane.send_text(
                    APPROVED_PLAN_INSTRUCTION, approved_plan=snapshot,
                    queue_owner=binding.owner)
                reason = self.state_text().rstrip("。") or "执行引擎未受理"
            except Exception as exc:  # noqa: BLE001 - 不回退到另一个执行引擎
                log.exception("Harness 批准后执行回合派发失败")
                return False, failure_text("派发失败", exc)
        if started:
            self._approved_plan_turn = key
            self._stash_draft()
            from .problem_notice import PROBLEM_PLAN_START

            self._clear_problem(PROBLEM_PLAN_START)
        return started, "" if started else reason

    def _drop_pending_plan_start(self, *, fault: bool = False) -> bool:
        """停止或故障时撤掉「等收口再派发」的那份批准，并留下可见说明。

        只清槽位。计划产物、批准状态与版本号一个字都不动——用户停的是这一轮的自动
        派发，不是那份计划；下一次真实点击「继续」仍按同一个版本执行。
        """
        if self._pending_plan_slot() is None:
            self.__dict__["_pending_plan_binding"] = None
            return False
        self.__dict__["_pending_plan_binding"] = None
        from .problem_notice import PROBLEM_PLAN_START

        if fault:
            self._set_problem(PROBLEM_PLAN_START, "已批准的计划没有自动开始，请先核对这一轮。",
                              detail="这一轮结果尚未确认。批准仍然有效，核对后可以发一句「继续」。")
        else:
            self._set_problem(PROBLEM_PLAN_START, PENDING_PLAN_STOPPED,
                              detail=PENDING_PLAN_STOPPED_DETAIL)
        return True

    def _dispatch_legacy_approved_plan(self, *, binding=None) -> tuple[bool, str]:
        from ..agent_link import assistant_mirror

        if binding is not None and not self._plan_binding_matches(binding):
            return False, _PLAN_CONTEXT_CHANGED

        # 与 `_send_text` 同一条接线：`ask_user` 的呈现器每回合新建一个（工具在别的线程上问，
        # 只能把问题投递回这里）。装配成功才登记，失败不留一个指向死回合的桥。
        ask_bridge = self._make_ask_bridge()
        write_bridge = self._make_write_bridge()
        try:
            plan = turn_mod.prepare_turn(
                self.config, user_text=APPROVED_PLAN_INSTRUCTION,
                session=self.session, memory_extract_text=APPROVED_PLAN_INSTRUCTION,
                ask_user=ask_bridge,
                # 写授权：批准后真的会动手，需要确认的那一步必须能问出来。
                write_confirmer=write_bridge,
            )
        except Exception as exc:  # noqa: BLE001 - 装配失败要如实显示，不静默
            log.exception("批准后执行回合装配失败")
            return False, failure_text("装配失败", exc)
        if binding is not None and not self._plan_binding_matches(binding):
            return False, _PLAN_CONTEXT_CHANGED
        self._ask_bridge = ask_bridge
        self._write_bridge = write_bridge
        self._set_busy(True)
        self._set_state("正在处理… · 按已批准计划执行", kind="busy")
        # 与 `_send_text` 同一条接线：真派发之前发一条"桌宠在干活"。
        self._mirror_publish(assistant_mirror.STATE_WORKING)
        try:
            self._dispatch_turn(plan)
        except Exception as exc:  # noqa: BLE001 - 派发炸了：如实说，不假装在跑
            log.exception("批准后执行回合派发失败")
            self._set_busy(False)
            self._mirror_publish(assistant_mirror.STATE_FAILED)
            return False, failure_text("派发失败", exc)
        return True, ""

    def _start_pending_plan(self) -> None:
        """这一轮收口了：把"等空下来再开始执行"的那份计划真的开出去（**只做一次**）。

        调用点只有一个（`_set_busy(False)` 排的 `singleShot(0)`），所以它总在回合收口的
        尾巴上跑——迟到的补充已经决定完、落盘也做完了。复核按顺序，任何一条不成立
        就**什么都不做**：

        * 没有待办 → 返回；
        * 换了本地会话、线上会话、分支或上下文代次 → 撤槽，这一份批准不属于现在；
        * 这份计划已经不可执行（被「改一改」收回 / 已作废）→ 不执行；
        * 计划版本变了 → 不拿旧批准去执行新计划。
        """
        slot = self.__dict__.get("_pending_plan_binding")
        if slot is None:
            return
        self.__dict__["_pending_plan_binding"] = None
        if not self._plan_binding_matches(slot):
            return
        revision = slot.key[1]
        snapshot = self._plan_snapshot()
        if snapshot is None or not plan_mode_mod.can_execute_plan(snapshot):
            return
        if int(getattr(snapshot, "revision", 0) or 0) != revision:
            return
        started, reason = self._start_approved_plan(snapshot, binding=slot)
        if started or reason == PENDING_PLAN_START:
            # 又被另一轮占住了（迟到补充刚开了后续回合）：这一个槽位会等下一次收口。
            return
        if reason == _PLAN_CONTEXT_CHANGED:
            return
        self._set_state(
            f"计划已批准，但这一轮没有启动：{reason}。发一句「继续」就会按计划执行。",
            kind=STATE_FAILED,
            tooltip="批准已经落盘（工具闸门已放行），只是新回合没派出去。")
