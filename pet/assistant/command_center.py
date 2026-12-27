# -*- coding: utf-8 -*-
"""命令中心与 `/btw` 旁路问答的 Qt-free 服务层。

这一层只做三件界面不拥有的事：

1. **命令中心接线**（:class:`CommandCenter`）：调用方先用 `CommandRegistry.parse`
   解析、再经 :meth:`CommandCenter.invoke` 派发；这里不复刻解析规则。成功执行的
   斜杠命令把**原始命令文本**（`ParsedInput.text`，例如 `/btw 为什么`，不是展开后的
   prompt）best-effort 记进 input-history 端口，供输入框 `Up` 召回。
2. **输入历史端口**（:class:`InputHistory`）：有界列表 + 写入失败不影响命令响应。
3. **旁路问答服务**（:class:`SideQuestionService`）：`/btw <question>` 的 handler。
   空参数返回本地用法提示且**零模型调用**；非空参数通过已注入的 Harness 连接调用
   `session.sideConversation`，返回结构化 `SideQuestionResult`。连接/模型失败时返回
   `status="failed"` 的结果，绝不伪造回答。

**零 Qt、零面板**：本模块只依赖 `pet.harness_client` 的数据结构（也不 import 它，
仅做鸭子类型兼容与按需解析）与标准库；面板/候选面板由上层接线。
"""
from __future__ import annotations

import logging
import os
import uuid
from collections import deque
from collections.abc import Mapping

from ..harness_client.side_question import (
    CANCEL_STATUS_NOT_FOUND,
    CANCEL_STATUS_REQUESTED,
    SideQuestionCancelResult,
    SideQuestionResult,
)
from . import commands as commands_mod

log = logging.getLogger(__name__)

#: `/btw` 空参数的本地用法提示（与 `btw-side-question.md` 逐字一致）。
USAGE_TEXT = "Usage: /btw <question>"

#: 输入历史默认保留的条数（有界，旧条目自然淘汰）。
DEFAULT_HISTORY_LIMIT = 200


class InputHistory:
    """有界输入历史端口：只记录原始命令文本，写入失败绝不影响命令响应。"""

    def __init__(self, *, limit: int = DEFAULT_HISTORY_LIMIT) -> None:
        self._entries: deque[str] = deque(maxlen=max(1, int(limit)))

    def record(self, text: str) -> bool:
        raw = str(text or "")
        if not raw.strip():
            return False
        self._entries.append(raw)
        return True

    def entries(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self):
        return iter(self._entries)


def record_history(history, text: str) -> None:
    """把原始命令文本写进调用方给的 input-history 端口；任何失败都吞掉。"""
    if history is None:
        return
    try:
        record = getattr(history, "record", None)
        if callable(record):
            record(str(text or ""))
        elif callable(history):
            history(str(text or ""))
    except Exception:  # noqa: BLE001 - 历史写入失败不得影响命令响应
        log.warning("命令历史写入失败（已忽略）", exc_info=True)


class SideQuestionService:
    """`/btw` 的 Qt-free 执行服务。

    ``client_provider`` 返回一个 Harness 连接（`HarnessClient` 或有
    `ask_side_question` 的 `HarnessAssistant`），也可以是连接对象本身；
    ``session_id_provider`` 返回当前会话 id（产品会话 id 或 namespaced 线上 id）。
    """

    def __init__(
        self,
        *,
        client_provider=None,
        session_id_provider=None,
        branch_id_provider=None,
        history=None,
        timeout: float | None = None,
    ) -> None:
        self.client_provider = client_provider
        self.session_id_provider = session_id_provider
        self.branch_id_provider = branch_id_provider
        self.history = history
        self.timeout = timeout
        #: Local pre-start cancel guard: a cancel may arrive before the worker thread
        #: reaches the transport; marking the id keeps that request from starting.
        self._cancelled_ids: set[str] = set()

    def mark_cancelled(self, side_question_id: str) -> None:
        value = str(side_question_id or "").strip()
        if value:
            self._cancelled_ids.add(value)

    def _failed(self, question: str, error: str, *, side_question_id: str = "") -> SideQuestionResult:
        return SideQuestionResult(
            side_question_id=side_question_id or f"side:local-{uuid.uuid4().hex[:12]}",
            status="failed",
            question=question,
            answer="",
            error=str(error or "旁路问答失败"),
            usage={},
            cache={"usedSnapshot": False},
        )

    @staticmethod
    def _local_cancelled(question: str, side_question_id: str) -> SideQuestionResult:
        return SideQuestionResult(
            side_question_id=side_question_id,
            status="cancelled",
            question=question,
            answer="",
            error="cancelled",
            usage={},
            cache={"usedSnapshot": False},
        )

    @staticmethod
    def _resolve(provider):
        if callable(provider):
            return provider()
        return provider

    def ask(
        self, question: str, *, timeout: float | None = None, side_question_id: str = "",
        resume: bool = False,
    ) -> SideQuestionResult:
        """执行一次旁路问答；输入为空抛 `ValueError`，运行失败返回结构化失败结果。"""
        text = str(question or "").strip()
        if not text:
            raise ValueError("side question must not be empty")
        caller_id = str(side_question_id or "").strip()
        if caller_id and caller_id in self._cancelled_ids:
            return self._local_cancelled(text, caller_id)
        selected_timeout = self.timeout if timeout is None else timeout
        try:
            transport = self._resolve(self.client_provider)
            if transport is None:
                return self._failed(text, "旁路问答尚未连接执行引擎", side_question_id=caller_id)
            raw_session = self._resolve(self.session_id_provider)
            session_id = str(raw_session or "").strip()
            if not session_id:
                return self._failed(text, "没有当前会话，无法回答旁路问题", side_question_id=caller_id)
            raw_branch = (
                self._resolve(self.branch_id_provider)
                if self.branch_id_provider is not None
                else None
            )
            branch_id = str(raw_branch or "").strip()
            if hasattr(transport, "side_question"):
                kwargs = {"timeout": selected_timeout}
                if resume:
                    kwargs["resume"] = True
                if branch_id:
                    kwargs["branch_id"] = branch_id
                if caller_id:
                    kwargs["side_question_id"] = caller_id
                result = transport.side_question(session_id, text, **kwargs)
            elif hasattr(transport, "ask_side_question"):
                kwargs = {"session_id": session_id, "timeout": selected_timeout}
                if resume:
                    kwargs["resume"] = True
                if branch_id:
                    kwargs["branch_id"] = branch_id
                if caller_id:
                    kwargs["side_question_id"] = caller_id
                result = transport.ask_side_question(text, **kwargs)
            elif hasattr(transport, "call"):
                params = {"sessionId": session_id, "question": text}
                if resume:
                    params["resume"] = True
                if branch_id:
                    params["branchId"] = branch_id
                if caller_id:
                    params["sideQuestionId"] = caller_id
                wire = transport.call(
                    "session.sideConversation",
                    params,
                    timeout=selected_timeout,
                )
                result = SideQuestionResult.from_wire(wire)
            else:
                return self._failed(
                    text,
                    f"执行引擎连接不支持旁路问答：{type(transport).__name__}",
                    side_question_id=caller_id,
                )
            if isinstance(result, SideQuestionResult):
                return result
            if isinstance(result, Mapping):
                return SideQuestionResult.from_wire(result)
            return self._failed(
                text, f"旁路问答返回了未知结果：{type(result).__name__}"
            )
        except Exception as exc:  # noqa: BLE001 - 失败收成结构化结果，绝不伪造回答
            log.warning("旁路问答失败：%s", exc, exc_info=True)
            return self._failed(text, str(exc) or exc.__class__.__name__, side_question_id=caller_id)

    def cancel(
        self, side_question_id: str, *, timeout: float | None = None
    ) -> SideQuestionCancelResult:
        """真正取消一次在途旁路问答（调用 `session.sideQuestionCancel`）。

        只停这一次旁路的独立 token：不影响主 turn 或其他旁路；返回服务端真实业务状态
        （`cancel_requested` / `already_finished` / `not_found`）。传输/协议失败直接抛错，
        由调用方显示，不伪装成已取消。
        """
        side_id = str(side_question_id or "").strip()
        if not side_id:
            raise ValueError("side question id must not be empty")
        locally_marked = side_id in self._cancelled_ids
        self.mark_cancelled(side_id)
        transport = self._resolve(self.client_provider)
        if transport is None:
            raise RuntimeError("旁路问答尚未连接执行引擎，无法取消")
        raw_session = self._resolve(self.session_id_provider)
        session_id = str(raw_session or "").strip()
        if not session_id:
            raise RuntimeError("没有当前会话，无法取消旁路问答")
        raw_branch = (
            self._resolve(self.branch_id_provider)
            if self.branch_id_provider is not None
            else None
        )
        branch_id = str(raw_branch or "").strip()
        selected_timeout = self.timeout if timeout is None else timeout
        if hasattr(transport, "side_question_cancel"):
            result = transport.side_question_cancel(
                session_id,
                side_id,
                branch_id=branch_id or None,
                timeout=selected_timeout,
            )
        elif hasattr(transport, "cancel_side_question"):
            result = transport.cancel_side_question(
                side_id,
                session_id=session_id,
                branch_id=branch_id,
                timeout=selected_timeout,
            )
        elif hasattr(transport, "call"):
            params = {"sessionId": session_id, "sideQuestionId": side_id}
            if branch_id:
                params["branchId"] = branch_id
            wire = transport.call(
                "session.sideQuestionCancel",
                params,
                timeout=selected_timeout,
            )
            result = SideQuestionCancelResult.from_wire(wire)
        else:
            raise RuntimeError(
                f"执行引擎连接不支持取消旁路问答：{type(transport).__name__}"
            )
        if isinstance(result, SideQuestionCancelResult):
            cancel_result = result
        elif isinstance(result, Mapping):
            cancel_result = SideQuestionCancelResult.from_wire(result)
        else:
            raise RuntimeError(
                f"旁路问答取消返回了未知结果：{type(result).__name__}"
            )
        if cancel_result.status == CANCEL_STATUS_NOT_FOUND and locally_marked:
            # The ask thread was already locally marked cancelled but had not reached
            # the engine yet (for example it is still resolving the branch), so the
            # engine has nothing registered to cancel. It records a bounded pre-cancel
            # tombstone and the ask's own result will be the authoritative
            # `cancelled`; keep the controller waiting for that real terminal result
            # instead of showing a failure and discarding it.
            return SideQuestionCancelResult(
                session_id=cancel_result.session_id,
                side_question_id=cancel_result.side_question_id,
                branch_id=cancel_result.branch_id,
                status=CANCEL_STATUS_REQUESTED,
                cancel_requested=True,
                already_requested=False,
                final_status="",
            )
        return cancel_result

    def command_handler(self, call):
        """`CommandRegistry` 的 `/btw` 回调：空参数本地用法，其余走旁路问答。"""
        record_history(self.history, getattr(call, "text", ""))
        argument = str(getattr(call, "argument", "") or "").strip()
        if not argument:
            return USAGE_TEXT
        return self.ask(argument)

    def bind(self, registry):
        """把 `/btw` 绑到给定 CommandRegistry（返回 registry 方便链式调用）。"""
        registry.bind("btw", self.command_handler)
        return registry


class CommandCenter:
    """`CommandRegistry` 之上的薄接线层：派发成功时记录原始命令文本。

    解析仍然只走 `registry.parse()`；这里不复制任何解析或候选规则。
    """

    def __init__(self, registry=None, *, history=None, side_question=None) -> None:
        if registry is None:
            from . import commands as commands_mod

            registry = commands_mod.CommandRegistry()
        self.registry = registry
        self.history = InputHistory() if history is None else history
        self.side_question = side_question
        if side_question is not None:
            side_question.bind(self.registry)

    def parse(self, text):
        return self.registry.parse(text)

    def suggest(self, query, **kwargs):
        return self.registry.suggest(query, **kwargs)

    def invoke(self, parsed, *, confirm_destructive=False, state=None):
        from . import commands as commands_mod

        outcome = self.registry.invoke(
            parsed, confirm_destructive=confirm_destructive, state=state
        )
        if outcome.status == commands_mod.STATUS_EXECUTED:
            record_history(self.history, parsed.text)
        return outcome


def service_for_assistant(
    assistant, session_id, *, branch_id_provider=None, history=None, timeout=None
):
    """用现有 `HarnessAssistant` 组装一个 `/btw` 服务（不建第二条连接）。"""
    return SideQuestionService(
        client_provider=assistant,
        session_id_provider=session_id,
        branch_id_provider=branch_id_provider,
        history=history,
        timeout=timeout,
    )


#: 命令内核默认 `/btw` 入口使用的服务实例；上层可注入连接与历史端口。
default_history = InputHistory()
default_service = SideQuestionService(history=default_history)


def default_handler(call):
    """`commands.py` 内置 `/btw` 默认回调的委托入口。"""
    return default_service.command_handler(call)


# --------------------------------------------------------------------------- 新命令服务面（Qt-free）

LOCALE_EFFECTIVE = "zh-CN"
LOCALE_SUPPORTED = ("zh-CN",)
_LOCALE_LABELS = {"zh-CN": "简体中文"}


def effective_locale() -> str:
    """当前产品实际生效的界面语言（硬编码中文，没有 i18n 后端）。"""
    return LOCALE_EFFECTIVE


def command_locale(argument) -> str:
    """`/locale`：只报告真实 effective locale，不写任何伪造的语言配置。"""
    raw = str(argument or "").strip()
    label = _LOCALE_LABELS[LOCALE_EFFECTIVE]
    supported = "、".join(LOCALE_SUPPORTED)
    if not raw:
        return (f"当前界面语言：{LOCALE_EFFECTIVE}（{label}）；仅支持：{supported}；"
                "本产品没有可切换的界面语言后端。")
    if raw.casefold() == LOCALE_EFFECTIVE.casefold():
        return (f"当前界面语言：{LOCALE_EFFECTIVE}（{label}）；已是当前有效语言。"
                "本产品没有可切换的界面语言后端，未写入任何配置。")
    return (f"不支持切换界面语言：{raw}；当前实际语言：{LOCALE_EFFECTIVE}；"
            f"本产品仅支持 {supported}（没有完整界面语言后端），配置未改动。")


def _active_provider(panel):
    """本机旧 Chat 配置里的 active provider（读不到返回 ``None``）。"""
    try:
        settings = getattr(panel, "settings", None)
        if settings is None:
            config = getattr(panel, "config", None)
            settings = config.chat_settings() if config is not None else None
        return getattr(settings, "active_config", None) if settings is not None else None
    except Exception:  # noqa: BLE001 - 读不到就用空事实，不猜模型档位
        log.info("/effort 读取本机当前模型失败", exc_info=True)
        return None


def _active_model_fallback(panel) -> tuple[str, str]:
    active = _active_provider(panel)
    if active is None:
        return "", ""
    return (str(getattr(active, "model", "") or ""),
            str(getattr(active, "base_url", "") or ""))


def current_model_protocol(panel) -> str:
    """当前模型的真实连接协议；目录读不到时退回本机 active provider 的短名。"""
    protocol = ""
    try:
        from .ai_settings_entry import connection_for
        from .model_switch_service import ModelSwitchService

        catalog = ModelSwitchService(
            connection_for(panel), config=getattr(panel, "config", None)).load()
        connection_id = str(catalog.reference.get("connectionId") or "")
        for connection in catalog.connections:
            if str(connection.get("connectionId") or "") != connection_id:
                continue
            protocol = str(connection.get("protocol") or "").strip().lower()
            break
        if protocol:
            return protocol
    except Exception:  # noqa: BLE001 - 设置服务不可用时退回本机当前模型
        log.info("/effort 读取连接目录协议失败，退回本机当前模型", exc_info=True)
    active = _active_provider(panel)
    if active is not None:
        protocol = str(getattr(active, "protocol", "") or "").strip().lower()
    return protocol


def current_model_facts(panel) -> tuple[str, str, Mapping | None]:
    """读当前模型的 `(model_id, provider, facts)`；目录读不到时退回本机目录事实。"""
    model_id = ""
    provider = ""
    facts = None
    try:
        from . import model_catalog
        from .ai_settings_entry import connection_for
        from .model_switch_service import ModelSwitchService

        catalog = ModelSwitchService(
            connection_for(panel), config=getattr(panel, "config", None)).load()
        reference = catalog.reference
        model_id = str(reference.get("modelId") or "")
        connection_id = str(reference.get("connectionId") or "")
        for connection in catalog.connections:
            if str(connection.get("connectionId") or "") != connection_id:
                continue
            selected = next((
                row for row in connection.get("models") or []
                if isinstance(row, Mapping) and str(row.get("id") or "") == model_id
            ), None)
            if selected is not None:
                facts = selected.get("facts")
            provider = model_catalog.provider_for_base_url(
                str(connection.get("baseUrl") or ""))
            break
        if model_id:
            return model_id, provider, facts
    except Exception:  # noqa: BLE001 - 设置服务不可用时退回本机当前模型
        log.info("/effort 读取连接目录失败，退回本机当前模型", exc_info=True)
    fallback_model, base_url = _active_model_fallback(panel)
    if not model_id:
        model_id = fallback_model
    fallback_provider = ""
    try:
        from . import model_catalog

        fallback_provider = model_catalog.provider_for_base_url(base_url)
        if facts is None and model_id:
            facts = (model_catalog.facts_for(fallback_provider, model_id)
                     or model_catalog.facts_for_id(model_id))
    except Exception:  # noqa: BLE001 - 没有随包目录就是没有声明
        log.info("/effort 读取随包模型目录失败", exc_info=True)
    return model_id, provider or fallback_provider, facts


def command_effort(panel, argument) -> str:
    """`/effort [list|auto|none|<level>]`：查询/切换当前模型的思考档位（复用既有切换核心）。

    自动（写空串，下一轮不传 ``--reasoning-effort``）、显式合法档、switch 模式的
    开启/关闭（``auto`` / ``none``）都走同一个保存与回滚核心；没有声明档位的模型
    如实说「没有声明可用档位」，不把未声明说成不支持。
    """
    from . import model_caps, model_switcher

    config = getattr(panel, "config", None)
    model_id, provider, facts = current_model_facts(panel)
    efforts = tuple(
        str(level).strip().lower()
        for level in model_caps.effective_efforts(facts, model_id, provider=provider))
    configured = ""
    try:
        from .harness_session import REASONING_EFFORT_CONFIG_KEY

        if config is not None:
            configured = str(config.get(REASONING_EFFORT_CONFIG_KEY, "") or "")
    except Exception:  # noqa: BLE001 - 读不到配置就是没有选过档位
        configured = ""
    model_name = model_id or "未配置"
    protocol = current_model_protocol(panel)
    protocol_state = model_switcher.reasoning_effort_protocol_state(protocol)
    if protocol_state != "supported":
        return _effort_protocol_unavailable_text(model_name, protocol, protocol_state)
    mode = model_caps.thinking_mode(facts, model_id, provider=provider)
    thinking_off = model_caps.state_of(facts, model_caps.THINKING_KEY) is False
    raw = str(argument or "").strip()
    token = raw.casefold()
    auto_words = ("auto", "自动", "默认")
    model_default = str(getattr(model_caps, "EFFORT_MODEL_DEFAULT", "default")).strip().lower()
    if thinking_off:
        return (f"当前模型：{model_name}；模型声明不支持思考，没有可用档位，配置未改动。")
    if mode == "none":
        return (f"当前模型：{model_name}；没有声明可用档位，配置未改动。")
    if mode == "switch":
        current = "none" if configured.strip().lower() == "none" else "auto"
        current_label = "关" if current == "none" else "自动"
        options = "、".join(("auto（自动）", "none（关）"))
        if not raw or token == "list":
            return (f"当前模型：{model_name}；当前思考档位：{current}（{current_label}）；"
                    f"可选：{options}；用 /effort 档位名 切换")
        if token in ("none", "off", "关"):
            write, label = "none", "关"
        elif token in (*auto_words, "on", "开启"):
            write, label = "", "自动"
        else:
            return (f"不支持这个思考档位：{raw}；当前模型：{model_name}；"
                    f"可选：{options}；配置未改动")
        return _effort_switch_result(panel, model_switcher, write, label)
    has_model_default = False
    try:
        has_model_default = bool(model_caps.default_effort_of(facts))
    except Exception:  # noqa: BLE001 - 没有默认档声明就是没有这一项
        has_model_default = False
    legal = ["auto", "none"]
    if has_model_default:
        legal.append(model_default)
    legal.extend(level for level in efforts if level not in ("none", ""))
    options = "、".join(
        f"{key}（{'自动' if key == 'auto' else ('默认' if key == model_default else model_caps.effort_label(key))}）"
        for key in legal)
    current_level = model_switcher.current_effort_level(
        facts, configured, model_id, provider=provider, efforts=efforts)
    current_key = current_level or "auto"
    current_label = "自动" if current_level is None else model_caps.effort_label(current_level)
    if not raw or token == "list":
        return (f"当前模型：{model_name}；当前思考档位：{current_key}（{current_label}）；"
                f"可选：{options}；用 /effort 档位名 切换")
    if token in auto_words:
        write, label = "", "自动"
    elif token == model_default and has_model_default:
        write, label = model_default, "默认"
    elif token == "none":
        write, label = "none", model_caps.effort_label("none")
    elif token in efforts:
        write, label = token, model_caps.effort_label(token)
    else:
        return (f"不支持这个思考档位：{raw}；当前模型：{model_name}；"
                f"可选：{options}；配置未改动")
    return _effort_switch_result(panel, model_switcher, write, label)


def _effort_protocol_unavailable_text(model_name: str, protocol: str, state: str) -> str:
    """本版引擎不发送 effort 的协议：明确说清、配置不动。"""
    shown = str(protocol or "").strip() or "未知协议"
    if state == "unsupported":
        return (f"当前模型：{model_name}；当前协议（{shown}）本版引擎不发送思考档位，"
                "配置未改动。")
    return (f"当前模型：{model_name}；当前协议（{shown}）未确认支持思考档位，"
            "本版引擎不发送，配置未改动。")


def _effort_switch_result(panel, model_switcher, write: str, label: str) -> str:
    """切换核心的失败回执原样带回，成功统一说「下一轮生效」。"""
    if not model_switcher.switch_reasoning_effort(panel, write):
        said = ""
        getter = getattr(panel, "state_text", None)
        if callable(getter):
            try:
                said = str(getter() or "")
            except Exception:  # noqa: BLE001 - 读不到回执就用通用失败文案
                said = ""
        return said or "思考档位没有保存：配置没能写到磁盘"
    return model_switcher.REASONING_EFFORT_WRITTEN.format(label=label)


def command_mode(panel, argument) -> str:
    """`/mode [plan|build|edit|yolo]`：查询/切换运行模式（复用 mode_chip 同一实现）。"""
    from . import mode_chip

    raw = str(argument or "").strip()
    if not raw:
        return mode_chip.command_mode_text(panel)
    tier = mode_chip.command_mode_target(raw)
    if tier is None:
        return mode_chip.command_mode_unknown_text(raw)
    changed = panel.choose_mode(tier, confirmed=True)
    if changed:
        return f"运行模式已改为「{mode_chip.mode_label(tier)}」"
    pending = getattr(panel, "is_mode_pending", None)
    if callable(pending) and pending():
        return mode_chip.MODE_PENDING_TEXT
    note = ""
    getter = getattr(panel, "mode_notice", None)
    if callable(getter):
        try:
            note = str(getter() or "")
        except Exception:  # noqa: BLE001 - 读不到提示就退回当前档说明
            note = ""
    if note:
        return note
    try:
        current = mode_chip.mode_label(panel.current_mode())
    except Exception:  # noqa: BLE001 - 读不到当前档位就如实说没改
        current = "未知"
    return f"运行模式没有改动（当前：{current}）"


def _norm_workspace(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return os.path.normcase(os.path.abspath(text))
    except (OSError, ValueError):
        return text.lower()


def _session_stamp(meta) -> tuple:
    from datetime import datetime, timezone

    raw = str(getattr(meta, "updated_at", "") or "")
    try:
        stamp = datetime.fromisoformat(raw)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (stamp.timestamp(), raw)
    except (ValueError, OSError):
        return (0.0, raw)


def command_resume(panel, argument) -> str:
    """`/resume [sessionId]`：复用现有会话选择/切换，不用新会话冒充。"""
    busy = bool(getattr(panel, "_busy", False))
    checker = getattr(panel, "_runtime_busy", None)
    if callable(checker):
        try:
            busy = busy or bool(checker())
        except Exception:  # noqa: BLE001 - 读不到运行态按调用属性为准
            pass
    if busy:
        return commands_mod.BUSY_RESUME_REASON_COPY
    arg = str(argument or "").strip()
    metas = list(getattr(panel, "_session_metas", ()) or ())
    if not metas:
        try:
            from . import session as session_view

            config = getattr(panel, "config", None)
            if config is not None:
                metas = list(session_view.list_meta(config))
        except Exception:  # noqa: BLE001 - 退回空列表，按没找到处理
            metas = []
    target = ""
    if arg:
        target = arg
    else:
        current = ""
        lane = getattr(panel, "_harness_lane", None)
        visible = getattr(lane, "visible_row_id", None)
        if callable(visible):
            try:
                current = str(visible() or "")
            except Exception:  # noqa: BLE001 - 读不到可见行就用本地会话 id
                current = ""
        if not current:
            getter = (getattr(panel, "current_session_id", None)
                      or getattr(panel, "_current_session_id", None))
            if callable(getter):
                try:
                    current = str(getter() or "")
                except Exception:  # noqa: BLE001 - 没有当前会话时按空串处理
                    current = ""
        workspace = ""
        workspace_getter = getattr(panel, "_current_workspace_path", None)
        if callable(workspace_getter):
            try:
                workspace = str(workspace_getter() or "")
            except Exception:  # noqa: BLE001 - 读不到工作区就不猜
                workspace = ""
        normalized = _norm_workspace(workspace)
        if not normalized:
            return "读不到当前工作区，无法确定要恢复哪条会话；请用 /resume 会话编号"
        candidates = [
            meta for meta in metas
            if str(getattr(meta, "session_id", "") or "") not in ("", current)
            and _norm_workspace(getattr(meta, "workspace", "")) == normalized
        ]
        if not candidates:
            return "当前工作区没有可恢复的其他会话；可用 /resume 会话编号 指定一条"
        target = str(max(candidates, key=_session_stamp).session_id)
    title = ""
    for meta in metas:
        if str(getattr(meta, "session_id", "") or "") == target:
            title = str(getattr(meta, "custom_title", "") or getattr(meta, "preview", "") or "")
            break
    selector = getattr(panel, "select_session", None)
    if not callable(selector):
        return "这个窗口没有会话切换入口，不能恢复会话"
    try:
        opened = bool(selector(target))
    except Exception as exc:  # noqa: BLE001 - 失败如实回执
        return f"没能恢复会话：{target}（{type(exc).__name__}: {exc}）"
    if not opened:
        return f"找不到或打不开会话：{target}（按完整会话编号匹配，未新建会话）"
    return f"已恢复会话：{title or target}"


def _recall_outcome_text(outcome) -> str:
    status = str(getattr(outcome, "status", "") or "")
    reason = str(getattr(outcome, "reason", "") or "").strip()
    branch = str(getattr(outcome, "branch_id", "") or "").strip() or "新分支"
    if status in ("restored", "restored_unsaved"):
        text = (f"已按现有分支召回建新分支：{branch}；原文与附件已放回输入区"
                "（这是分支召回，不是工作区 checkpoint 分叉，文件没有回滚）")
        if status == "restored_unsaved":
            text += "；" + (reason or "分支记录没有保存进盘")
        return text
    return f"没能分叉：{reason or status or '没有可撤回的用户消息'}"


def command_fork(panel, argument) -> str:
    """`/fork [latest|checkpointId]`：无 checkpoint 时接真实的分支召回，不伪造。"""
    raw = str(argument or "").strip()
    token = raw.casefold()
    if token not in ("", "latest"):
        return ("当前产品没有工作区 checkpoint，按 checkpoint id 分叉不可用："
                f"{raw}。可用：/fork latest（按现有分支召回最近一条用户消息）")
    from . import message_recall as recall_mod
    from .harness_session import ENGINE_OFF, engine_mode

    try:
        engine = engine_mode(getattr(panel, "config", None))
    except Exception:  # noqa: BLE001 - 读不到引擎按旧引擎处理
        engine = ENGINE_OFF
    if engine == ENGINE_OFF:
        return _recall_outcome_text(recall_mod.recall_old_engine(panel))
    lane = getattr(panel, "_harness_lane", None)
    getter = getattr(lane, "recall_intents", None)
    if not callable(getter):
        return "当前没有可用的执行引擎会话，无法分叉分支"
    try:
        intents = tuple(getter() or ())
    except Exception:  # noqa: BLE001 - 读不到就是没有（不猜）
        intents = ()
    if not intents:
        return "没有可撤回的用户消息（还没读到这一分支的回合记录），没有建分支"
    intent = intents[-1]
    session_getter = getattr(lane, "harness_session_id", None)
    session_id = ""
    if callable(session_getter):
        try:
            session_id = str(session_getter() or "")
        except Exception:  # noqa: BLE001 - 会话 id 取不到交给撤回层核验
            session_id = ""
    outcome = recall_mod.recall_message(
        panel, turn_id=intent.turn_id, anchor_event_id=intent.event_id,
        session_id=session_id, bound_intent=intent)
    return _recall_outcome_text(outcome)


def command_rewind(panel, argument) -> str:
    """`/rewind [latest|checkpointId]`：无 checkpoint 时只读查看最近一轮撤回记录。"""
    raw = str(argument or "").strip()
    token = raw.casefold()
    if token not in ("", "latest"):
        return ("当前产品没有工作区 checkpoint，按 checkpoint id 回滚不可用："
                f"{raw}。本产品只有按回合的文件撤回记录；要恢复最近一轮改过的文件请用"
                " /undo（会先确认）")
    turn_getter = getattr(panel, "_undo_target_turn", None)
    turn_id = ""
    if callable(turn_getter):
        try:
            turn_id = str(turn_getter() or "")
        except Exception:  # noqa: BLE001 - 读不到回合就按没有记录处理
            turn_id = ""
    if not turn_id:
        return "当前产品没有工作区 checkpoint；现在也没有可查看的最近回合文件撤回记录。"
    rewind_for = getattr(panel, "_rewind_for", None)
    sink = None
    if callable(rewind_for):
        try:
            sink = rewind_for(turn_id)
        except Exception:  # noqa: BLE001 - 装配失败=没有可查看记录
            sink = None
    if sink is None:
        return (f"当前产品没有工作区 checkpoint；最近一轮（{turn_id}）没有可查看的"
                "文件撤回记录。")
    try:
        changes = tuple(sink.changes())
    except Exception as exc:  # noqa: BLE001 - 读取失败如实说
        return f"读取最近一轮（{turn_id}）的文件撤回记录失败：{exc}"
    if not changes:
        return f"当前产品没有工作区 checkpoint；最近一轮（{turn_id}）没有改动过的文件记录。"
    restorable = [
        change for change in changes
        if getattr(change, "restorable", False)
        and str(getattr(change, "path", "") or "").strip()
    ]
    notes = [
        str(getattr(change, "reason", "") or "").strip()
        for change in changes if not getattr(change, "restorable", False)
    ]
    notes = [note for note in dict.fromkeys(notes) if note]
    if restorable:
        names = "、".join(str(getattr(change, "path", "")) for change in restorable[:5])
        more = f" 等 {len(restorable)} 个" if len(restorable) > 5 else ""
        return (f"当前产品没有工作区 checkpoint；最近一轮（{turn_id}）的文件撤回记录："
                f"{names}{more} 可撤回。本命令只读查看，没有改动文件；"
                "要恢复请用 /undo（会先确认）。")
    reason = "；".join(notes) or "没有可撤回的改动"
    return (f"当前产品没有工作区 checkpoint；最近一轮（{turn_id}）：{reason}。"
            "本命令没有改动文件。")


COMPACT_PENDING_TEXT = "正在压缩当前会话…"
COMPACT_RUNNING_TEXT = "上一次压缩还在进行，等它结束再试"
COMPACT_UNSUPPORTED_TEXT = "当前没有执行引擎连接，不能压缩（session.compact 只在执行引擎下可用）"
COMPACT_BUSY_TEXT = commands_mod.BUSY_COMPACT_REASON_COPY
COMPACT_SERVER_BUSY_TEXT = (
    "这一轮还在运行或分支正被占用，不能压缩（没有排队）；等它结束后再试")

_COMPACT_EMPTY_DETAILS = {
    "no conversation history exists for this session/branch":
        "这条会话或分支还没有历史",
    "there is no legal earlier boundary to compact yet":
        "还没有可折叠的边界",
    "every candidate boundary would split a tool call from its result":
        "每个候选切点都会拆开工具调用和结果",
    "no earlier records remain to fold beyond the existing summary":
        "现有摘要之外没有更早的记录可折叠",
}


def compact_error_payload(exc) -> dict:
    """把 compact 的异常收成可跨线程传递的纯数据（不把异常对象交给 worker）。"""
    from ..harness_client.errors import HarnessRpcError

    if isinstance(exc, HarnessRpcError):
        data = exc.data if isinstance(exc.data, Mapping) else {}
        return {"kind": "rpc_error", "code": exc.code, "name": exc.name,
                "message": exc.message, "data": dict(data)}
    return {"kind": "error", "error": f"{type(exc).__name__}: {exc}"}


def compact_outcome(payload) -> tuple[str, str]:
    """`session.compact` 的后台结局 → `(用户回执, 状态行 kind)`。"""
    if not isinstance(payload, Mapping):
        return ("压缩没有完成：后台没有返回结果", "failed")
    kind = str(payload.get("kind") or "")
    if kind == "rpc_error":
        code = payload.get("code")
        name = str(payload.get("name") or "")
        message = str(payload.get("message") or "")
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        reason = str(data.get("reason") or "")
        if (code == -32002 or reason in ("compaction_running", "branch_operation_running")
                or data.get("runningTurnId")):
            return (COMPACT_SERVER_BUSY_TEXT, "failed")
        if code == -32601:
            return ("当前执行引擎不支持会话压缩（需要包含 session.compact 的版本）", "failed")
        if reason == "branch_required":
            return ("这个会话有多个分支，无法确定要压缩哪一条；请先切到明确分支再试", "failed")
        if reason in ("invalid_session_id", "invalid_branch_id"):
            return ("会话或分支编号无效，没有压缩", "failed")
        return (f"压缩没有完成：{message or name or '执行引擎拒绝'}", "failed")
    if kind == "error":
        return (f"压缩没有完成：{payload.get('error') or '未知错误'}", "failed")
    if kind != "result":
        return ("压缩没有完成：后台没有返回结果", "failed")
    result = payload.get("result")
    status = str(getattr(result, "status", "") or "")
    if not status and isinstance(result, Mapping):
        status = str(result.get("status") or "")
    if status == "completed":
        parts = []
        source = str(getattr(result, "summary_source", "") or "")
        if source in ("mechanical", "model"):
            parts.append("机械摘要" if source == "mechanical" else "模型摘要")
        sequence = getattr(result, "sequence", None)
        if isinstance(sequence, int) and not isinstance(sequence, bool):
            parts.append(f"事件序号 {sequence}")
        suffix = f"（{'，'.join(parts)}）" if parts else ""
        return (f"已压缩当前会话{suffix}（只写入了手动压缩记录，没有创建新回合）", "")
    detail = str(getattr(result, "detail", "") or "")
    if status == "empty":
        text = _COMPACT_EMPTY_DETAILS.get(detail, detail) or "没有可折叠的历史"
        return (f"没有可压缩的内容：{text}", "")
    if status == "alreadyRunning":
        return ("这个会话/分支已经在压缩中（没有排队）", "")
    if status == "cancelled":
        return ("压缩已取消，没有写入压缩记录", "")
    return (f"压缩返回了未知状态：{status or '空'}", "failed")


__all__ = [
    "CommandCenter",
    "COMPACT_BUSY_TEXT",
    "COMPACT_PENDING_TEXT",
    "COMPACT_RUNNING_TEXT",
    "COMPACT_SERVER_BUSY_TEXT",
    "COMPACT_UNSUPPORTED_TEXT",
    "DEFAULT_HISTORY_LIMIT",
    "InputHistory",
    "LOCALE_EFFECTIVE",
    "LOCALE_SUPPORTED",
    "SideQuestionService",
    "USAGE_TEXT",
    "command_effort",
    "command_fork",
    "command_locale",
    "command_mode",
    "command_resume",
    "command_rewind",
    "compact_error_payload",
    "compact_outcome",
    "current_model_facts",
    "current_model_protocol",
    "default_handler",
    "default_history",
    "default_service",
    "effective_locale",
    "record_history",
    "service_for_assistant",
]
