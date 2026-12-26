# -*- coding: utf-8 -*-
"""模型切换的单一核心（零 Qt）：两个入口共用目录读取、解析、CAS 重试与真实结果。

`/model`（`ai_settings_entry.command_model`）与顶栏模型菜单（`model_switcher.switch_model`）
以前各写一份 load/patch/save：一个只查当前连接、不剥引号、冲突不重读，成功时还拿旧草稿
拼文档；另一个有重读与真实回执。这里把"目标解析、跨连接唯一性、CAS 冲突重读、提交后的
真实文档"收成一份实现；Qt 控件与刷新留在各自调用层。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Mapping

from .ai_settings_client import AiSettingsClient, Draft, PAGE_MODELS

#: CAS 冲突重读次数（与顶栏菜单原先的"冲突自己收"口径一致）。
SWITCH_ATTEMPTS = 2
#: 回执丢失时按同一 mutationId 重发的次数（`AiSettingsClient` 的既有语义）。
RECEIPT_ATTEMPTS = 2

STATUS_OK = "ok"
STATUS_COMMITTED = "committed"
STATUS_UNKNOWN = "unknown"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_CONFLICT = "conflict"

UNKNOWN_EXPLICIT_MESSAGE = "这个模型已不在连接目录里；模型菜单里已经没有了"
UNKNOWN_COMMAND_MESSAGE = "这个模型没有登记在任何连接里；请先在连接表单添加模型"
CONFLICT_MESSAGE = "模型没有切换：另一个窗口连着改了几次，稍后再选一次"


def connection_label(connection: Mapping[str, Any] | None) -> str:
    """一条连接在菜单/提示里的名字（文档里的 `label`；没有就退回 id，不编名字）。"""
    row = connection or {}
    return str(row.get("label") or row.get("name") or row.get("connectionId") or "")


def models_of(connection: Mapping[str, Any] | None) -> tuple[str, ...]:
    """一条连接目录里登记过的模型 id（保持文档顺序，去空）。"""
    rows = (connection or {}).get("models") or []
    return tuple(
        str(row.get("id") or "")
        for row in rows
        if isinstance(row, Mapping) and str(row.get("id") or "")
    )


def parse_model_argument(argument: Any) -> str:
    """`/model` 的参数：与斜杠命令共用引号切词，不把引号算进模型名。"""
    from .commands import split_arguments

    raw = str(argument or "").strip()
    if not raw:
        return ""
    tokens = split_arguments(raw)
    if not tokens:
        return ""
    if len(tokens) == 1:
        return tokens[0]
    return raw


@dataclass
class ModelCatalog:
    """一次读到的 `harness.connections` 文档及其 revision。"""

    document: dict[str, Any]
    revision: int = 0

    @property
    def connections(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(
            row for row in self.document.get("connections") or []
            if isinstance(row, Mapping)
        )

    @property
    def reference(self) -> Mapping[str, Any]:
        row = self.document.get("assistantModelRef")
        return row if isinstance(row, Mapping) else {}

    @property
    def current_model_id(self) -> str:
        return str(self.reference.get("modelId") or "")

    @property
    def current_connection_id(self) -> str:
        return str(self.reference.get("connectionId") or "")

    def available_models(self, *, prefer_connection_id: str = "") -> tuple[str, ...]:
        """全部连接的模型 id（去重）；当前连接排前，单连接时顺序不变。"""
        rows = list(self.connections)
        if prefer_connection_id:
            rows.sort(key=lambda row: 0 if str(row.get("connectionId") or "") == prefer_connection_id else 1)
        seen: set[str] = set()
        ordered: list[str] = []
        for row in rows:
            for model_id in models_of(row):
                if model_id not in seen:
                    seen.add(model_id)
                    ordered.append(model_id)
        return tuple(ordered)


@dataclass(frozen=True)
class Resolution:
    status: str
    connection: Mapping[str, Any] | None = None
    candidates: tuple[Mapping[str, Any], ...] = ()
    model_id: str = ""
    connection_id: str = ""


def resolve_model(document: Mapping[str, Any], model_id: str, *,
                  connection_id: str | None = None,
                  preferred_connection_id: str = "") -> Resolution:
    """在一个连接目录里解析目标模型。

    * 给了 `connection_id`（顶栏菜单）：只认那条连接里的模型。
    * 没给（`/model`）：跨连接找；唯一命中就用它；多条连接都有时，如果当前连接也有
      就留在当前连接（与旧 `/model` 一致），否则如实报歧义，不替用户猜。
    """
    model = str(model_id or "")
    connections = [
        row for row in (document.get("connections") or [])
        if isinstance(row, Mapping)
    ]
    if connection_id is not None:
        wanted = str(connection_id)
        selected = next(
            (row for row in connections if str(row.get("connectionId") or "") == wanted),
            None,
        )
        if selected is not None and model in models_of(selected):
            return Resolution(STATUS_OK, selected, (), model, wanted)
        return Resolution(STATUS_UNKNOWN, None, (), model, wanted)
    matches = tuple(row for row in connections if model in models_of(row))
    if not matches:
        return Resolution(STATUS_UNKNOWN, None, (), model, "")
    if len(matches) == 1:
        row = matches[0]
        return Resolution(STATUS_OK, row, matches, model, str(row.get("connectionId") or ""))
    if preferred_connection_id:
        for row in matches:
            if str(row.get("connectionId") or "") == str(preferred_connection_id):
                return Resolution(STATUS_OK, row, matches, model, str(preferred_connection_id))
    return Resolution(STATUS_AMBIGUOUS, None, matches, model, "")


@dataclass
class SwitchOutcome:
    status: str
    model_id: str = ""
    connection_id: str = ""
    protocol: str = ""
    document: dict[str, Any] = field(default_factory=dict)
    message: str = ""
    attempts: int = 0
    candidates: tuple[str, ...] = ()

    @property
    def committed(self) -> bool:
        return self.status == STATUS_COMMITTED


class ModelSwitchService:
    """两个入口共用的模型切换执行器（Qt-free）。"""

    def __init__(self, connection: Any, *, config: Any = None, client: Any = None):
        self._client = client if client is not None else AiSettingsClient(connection, config=config)

    @property
    def client(self):
        return self._client

    def load(self) -> ModelCatalog:
        draft = self._client.load(PAGE_MODELS)
        return ModelCatalog(document=dict(draft.document or {}),
                            revision=int(draft.revision or 0))

    def switch(self, model_id: str, *, connection_id: str | None = None,
               attempts: int = SWITCH_ATTEMPTS) -> SwitchOutcome:
        """切换默认模型。

        每次尝试都从最新目录解析目标并校验模型仍在目录里；第一次 CAS 冲突后重读赢家的
        revision 再提交一次，仍冲突就如实返回失败。提交成功时返回服务端回执里的文档。
        """
        model = str(model_id or "")
        cycles = max(1, int(attempts))
        if not model:
            return SwitchOutcome(STATUS_UNKNOWN, model_id=model,
                                 message=UNKNOWN_COMMAND_MESSAGE)
        for attempt in range(1, cycles + 1):
            catalog = self.load()
            resolution = resolve_model(
                catalog.document, model,
                connection_id=connection_id,
                preferred_connection_id=(
                    catalog.current_connection_id if connection_id is None else ""),
            )
            if resolution.status == STATUS_UNKNOWN:
                message = (UNKNOWN_EXPLICIT_MESSAGE if connection_id is not None
                           else UNKNOWN_COMMAND_MESSAGE)
                return SwitchOutcome(STATUS_UNKNOWN, model_id=model,
                                     connection_id=str(connection_id or ""),
                                     message=message, attempts=attempt)
            if resolution.status == STATUS_AMBIGUOUS:
                labels = tuple(
                    label for label in (connection_label(row) for row in resolution.candidates)
                    if label
                )
                joined = "、".join(labels)
                return SwitchOutcome(
                    STATUS_AMBIGUOUS, model_id=model,
                    message=f"多条连接都有这个模型（{joined}）；请从顶栏模型菜单选择",
                    attempts=attempt, candidates=labels,
                )
            selected = resolution.connection or {}
            target_connection = str(selected.get("connectionId") or resolution.connection_id or "")
            protocol = str(selected.get("protocol") or "")
            patch = {"assistantModelRef": {
                "connectionId": target_connection,
                "modelId": model,
                "protocol": protocol,
            }}
            candidate = Draft(PAGE_MODELS, patch, catalog.revision)
            result = self._client.save_with_receipt_retry(
                candidate, attempts=RECEIPT_ATTEMPTS)
            if result.committed:
                document = dict(result.document or {})
                if not document:
                    document = dict(catalog.document)
                    document["assistantModelRef"] = copy.deepcopy(patch["assistantModelRef"])
                return SwitchOutcome(
                    STATUS_COMMITTED, model_id=model, connection_id=target_connection,
                    protocol=protocol, document=document, attempts=attempt,
                )
        return SwitchOutcome(STATUS_CONFLICT, model_id=model,
                             connection_id=str(connection_id or ""),
                             message=CONFLICT_MESSAGE, attempts=cycles)


def command_help_text(catalog: ModelCatalog) -> str:
    """`/model` 不带参数时的那一句：当前模型 + 可选模型。"""
    current = catalog.current_model_id or "未配置"
    available = catalog.available_models(
        prefer_connection_id=catalog.current_connection_id)
    return (f"当前模型：{current}；"
            f"可选：{'、'.join(available)}。用 /model 模型ID 切换")
