# -*- coding: utf-8 -*-
"""`/btw` 旁路问答的线缆结果（Qt-free，`session.sideQuestion` 的响应形状）。

`SideQuestionResult` 是 `pet.harness_client` 的公开结构：既给调用方按属性读，也实现
`Mapping`（键与线上 camelCase 字段逐字相同），所以界面侧现有的
`side_question_ui.SideQuestionResult.from_value` 可以直接消费同一份结果，不需要再编
一个转换层。

服务端返回的结构化结果只有三种终态（`completed` / `failed` / `cancelled`）；失败时
没有 `answer`，本模块绝不从错误里拼一个回答出来。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import HarnessProtocolError

STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUSES = (STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED)
_STATUS_SET = frozenset(STATUSES)

_WIRE_FIELDS = (
    "sideQuestionId",
    "status",
    "question",
    "answer",
    "error",
    "usage",
    "cache",
    "sideSessionId",
    "sideBranchId",
    "history",
)


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise HarnessProtocolError(f"sideQuestion.{field_name} must be a string")
    return value


def _optional_text(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    return _require_text(value, field_name)


def _optional_count(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HarnessProtocolError(
            f"sideQuestion.{field_name} must be a non-negative integer or null"
        )
    return value


@dataclass(frozen=True)
class SideQuestionResult(Mapping):
    """一次旁路问答的结果：成功给 answer，失败/取消只给 error，不伪造回答。"""

    side_question_id: str
    status: str
    question: str
    answer: str = ""
    error: str = ""
    usage: Mapping[str, Any] = field(default_factory=dict)
    cache: Mapping[str, Any] = field(default_factory=dict)
    side_session_id: str = ""
    side_branch_id: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not isinstance(self.side_question_id, str) or not self.side_question_id:
            raise HarnessProtocolError("sideQuestionId must be a non-empty string")
        if self.status not in _STATUS_SET:
            raise HarnessProtocolError(
                f"sideQuestion.status {self.status!r} is not one of {list(STATUSES)}"
            )
        if not isinstance(self.question, str):
            raise HarnessProtocolError("sideQuestion.question must be a string")
        if not isinstance(self.answer, str) or not isinstance(self.error, str):
            raise HarnessProtocolError("sideQuestion.answer/error must be strings")
        if not isinstance(self.usage, Mapping):
            raise HarnessProtocolError("sideQuestion.usage must be an object")
        if not isinstance(self.cache, Mapping):
            raise HarnessProtocolError("sideQuestion.cache must be an object")
        if "usedSnapshot" in self.cache and not isinstance(self.cache["usedSnapshot"], bool):
            raise HarnessProtocolError("sideQuestion.cache.usedSnapshot must be a boolean")
        for key in ("sourceTurnId",):
            if key in self.cache and self.cache[key] is not None:
                if not isinstance(self.cache[key], str):
                    raise HarnessProtocolError(f"sideQuestion.cache.{key} must be a string or null")
        for key in ("cacheReadTokens", "cacheWriteTokens"):
            if key in self.cache:
                _optional_count(self.cache[key], f"cache.{key}")
        for key in ("inputTokens", "outputTokens"):
            if key in self.usage:
                _optional_count(self.usage[key], f"usage.{key}")
        if not isinstance(self.side_session_id, str) or not isinstance(self.side_branch_id, str):
            raise HarnessProtocolError("sideQuestion sideSessionId/sideBranchId must be strings")
        if not isinstance(self.history, list):
            raise HarnessProtocolError("sideQuestion.history must be an array")
        for row in self.history:
            if not isinstance(row, Mapping):
                raise HarnessProtocolError("sideQuestion.history entries must be objects")
            if not isinstance(row.get("question"), str):
                raise HarnessProtocolError("sideQuestion.history question must be a string")
            if row.get("status") not in _STATUS_SET:
                raise HarnessProtocolError("sideQuestion.history has an invalid status")
            for key in ("answer", "error"):
                if key in row and not isinstance(row[key], str):
                    raise HarnessProtocolError(f"sideQuestion.history {key} must be a string")
        object.__setattr__(self, "usage", dict(self.usage))
        object.__setattr__(self, "cache", dict(self.cache))
        object.__setattr__(self, "history", [dict(row) for row in self.history])

    @classmethod
    def from_wire(cls, value: Any) -> "SideQuestionResult":
        """把 `session.sideQuestion` 的响应对象校验并转成结构化结果。"""
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise HarnessProtocolError("session.sideQuestion result must be an object")
        kind = value.get("kind")
        if kind is not None and kind != "sideQuestion":
            raise HarnessProtocolError(
                f"session.sideQuestion result kind must be sideQuestion, got {kind!r}"
            )
        for key in ("sideQuestionId", "status", "question"):
            if key not in value:
                raise HarnessProtocolError(f"session.sideQuestion result is missing {key}")
        side_question_id = value["sideQuestionId"]
        if not isinstance(side_question_id, str) or not side_question_id:
            raise HarnessProtocolError("sideQuestionId must be a non-empty string")
        status = value["status"]
        if not isinstance(status, str) or status not in _STATUS_SET:
            raise HarnessProtocolError(
                f"sideQuestion.status {status!r} is not one of {list(STATUSES)}"
            )
        question = _require_text(value["question"], "question")
        answer = _optional_text(value.get("answer"), "answer")
        error = _optional_text(value.get("error"), "error")
        raw_usage = value.get("usage")
        if raw_usage is None:
            usage: dict[str, Any] = {}
        elif isinstance(raw_usage, Mapping):
            usage = dict(raw_usage)
        else:
            raise HarnessProtocolError("sideQuestion.usage must be an object or null")
        raw_cache = value.get("cache")
        if raw_cache is None:
            cache: dict[str, Any] = {"usedSnapshot": False}
        elif isinstance(raw_cache, Mapping):
            cache = dict(raw_cache)
        else:
            raise HarnessProtocolError("sideQuestion.cache must be an object or null")
        if not isinstance(cache.get("usedSnapshot", False), bool):
            raise HarnessProtocolError("sideQuestion.cache.usedSnapshot must be a boolean")
        return cls(
            side_question_id=side_question_id,
            status=status,
            question=question,
            answer=answer,
            error=error,
            usage=usage,
            cache=cache,
            side_session_id=_optional_text(value.get("sideSessionId"), "sideSessionId"),
            side_branch_id=_optional_text(value.get("sideBranchId"), "sideBranchId"),
            history=value.get("history", []),
        )

    def to_mapping(self) -> dict[str, Any]:
        """线缆字段名（camelCase）的普通字典；界面侧 `from_value` 直接消费。"""
        value = {
            "sideQuestionId": self.side_question_id,
            "status": self.status,
            "question": self.question,
            "answer": self.answer,
            "error": self.error,
            "usage": dict(self.usage),
            "cache": dict(self.cache),
        }
        if self.side_session_id:
            value["sideSessionId"] = self.side_session_id
        if self.side_branch_id:
            value["sideBranchId"] = self.side_branch_id
        if self.history:
            value["history"] = [dict(row) for row in self.history]
        return value

    # -- Mapping：键与线上 camelCase 字段逐字相同 -----------------------------
    def __getitem__(self, key: str) -> Any:
        if key not in _WIRE_FIELDS:
            raise KeyError(key)
        return self.to_mapping()[key]

    def __iter__(self):
        return iter(self.to_mapping())

    def __len__(self) -> int:
        return len(self.to_mapping())


CANCEL_STATUS_REQUESTED = "cancel_requested"
CANCEL_STATUS_ALREADY_FINISHED = "already_finished"
CANCEL_STATUS_NOT_FOUND = "not_found"
CANCEL_STATUSES = (
    CANCEL_STATUS_REQUESTED,
    CANCEL_STATUS_ALREADY_FINISHED,
    CANCEL_STATUS_NOT_FOUND,
)
_CANCEL_STATUS_SET = frozenset(CANCEL_STATUSES)


@dataclass(frozen=True)
class SideQuestionCancelResult:
    """`session.sideQuestionCancel` 的结构化业务结果（Qt-free）。"""

    session_id: str
    side_question_id: str
    branch_id: str = ""
    status: str = ""
    cancel_requested: bool = False
    already_requested: bool = False
    final_status: str = ""

    @classmethod
    def from_wire(cls, value: Any) -> "SideQuestionCancelResult":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise HarnessProtocolError("session.sideQuestionCancel result must be an object")
        kind = value.get("kind")
        if kind is not None and kind != "sideQuestionCancel":
            raise HarnessProtocolError(
                f"session.sideQuestionCancel result kind must be sideQuestionCancel, got {kind!r}"
            )
        for key in ("sessionId", "sideQuestionId", "status"):
            if key not in value:
                raise HarnessProtocolError(f"session.sideQuestionCancel result is missing {key}")
        session_id = value["sessionId"]
        side_question_id = value["sideQuestionId"]
        status = value["status"]
        if not isinstance(session_id, str) or not session_id:
            raise HarnessProtocolError("sideQuestionCancel.sessionId must be a non-empty string")
        if not isinstance(side_question_id, str) or not side_question_id:
            raise HarnessProtocolError(
                "sideQuestionCancel.sideQuestionId must be a non-empty string"
            )
        if not isinstance(status, str) or status not in _CANCEL_STATUS_SET:
            raise HarnessProtocolError(
                f"sideQuestionCancel.status {status!r} is not one of {list(CANCEL_STATUSES)}"
            )
        cancel_requested = value.get("cancelRequested")
        if not isinstance(cancel_requested, bool):
            raise HarnessProtocolError(
                "sideQuestionCancel.cancelRequested must be a boolean"
            )
        already_requested = value.get("alreadyRequested", False)
        if not isinstance(already_requested, bool):
            raise HarnessProtocolError(
                "sideQuestionCancel.alreadyRequested must be a boolean"
            )
        raw_branch = value.get("branchId")
        if raw_branch is None:
            branch_id = ""
        elif isinstance(raw_branch, str):
            branch_id = raw_branch
        else:
            raise HarnessProtocolError("sideQuestionCancel.branchId must be a string or null")
        raw_final = value.get("finalStatus")
        if raw_final is None:
            final_status = ""
        elif isinstance(raw_final, str) and raw_final in _STATUS_SET:
            final_status = raw_final
        else:
            raise HarnessProtocolError(
                f"sideQuestionCancel.finalStatus {raw_final!r} is not one of {list(STATUSES)}"
            )
        return cls(
            session_id=session_id,
            side_question_id=side_question_id,
            branch_id=branch_id,
            status=status,
            cancel_requested=cancel_requested,
            already_requested=already_requested,
            final_status=final_status,
        )


__all__ = [
    "SideQuestionResult",
    "SideQuestionCancelResult",
    "CANCEL_STATUS_REQUESTED",
    "CANCEL_STATUS_ALREADY_FINISHED",
    "CANCEL_STATUS_NOT_FOUND",
    "CANCEL_STATUSES",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_CANCELLED",
    "STATUSES",
]
