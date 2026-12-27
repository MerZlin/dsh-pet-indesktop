from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Mapping

from .identity import SessionIdentity

if TYPE_CHECKING:
    from .client import HarnessClient


FEATURE = "scheduleHost.v1"
REQUEST_METHOD = "scheduleHost.request"
RESPONSE_METHOD = "scheduleHost.respond"


class AdmissionTicket:
    # This lock covers state transitions only, including a group of joined waiters.
    _lock = Lock()

    def __init__(self) -> None:
        self._state = "active"
        self._on_revoke: Callable[[], None] | None = None

    def current(self) -> bool:
        with self._lock:
            return self._state == "active"

    def bind_revocation(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if self._state == "active":
                self._on_revoke = callback
                return
            revoked = self._state == "revoked"
        if revoked:
            callback()

    @classmethod
    def _revoke_all(cls, tickets):
        callbacks = []
        changed = False
        with cls._lock:
            for ticket in tickets:
                if ticket._state == "active":
                    ticket._state = "revoked"
                    changed = True
                    if ticket._on_revoke is not None:
                        callbacks.append(ticket._on_revoke)
                    ticket._on_revoke = None
        return changed, callbacks

    def revoke(self) -> bool:
        changed, callbacks = self._revoke_all((self,))
        for callback in callbacks:
            callback()
        return changed

    @classmethod
    def claim_group(cls, primary, candidates):
        with cls._lock:
            eligible = {ticket for ticket in candidates if ticket is None or ticket._state == "active"}
            if eligible.isdisjoint(primary):
                return set()
            for ticket in eligible - {None}:
                ticket._state = "claimed"
                ticket._on_revoke = None
            return eligible

    @classmethod
    def finish_group(cls, claimed, *, committed):
        with cls._lock:
            for ticket in claimed - {None}:
                ticket._state = "committed" if committed else "revoked"


@dataclass(frozen=True, slots=True)
class ScheduleHostRequest:
    identity: SessionIdentity
    turn_id: str
    operation_id: str
    request_id: str
    correlation_id: str
    workspace_id: str
    verb: str
    arguments: Mapping[str, Any]
    deadline: datetime
    owner: Any
    receipt_token: str = field(default="", repr=False)
    admission_ticket: AdmissionTicket = field(default_factory=AdmissionTicket, repr=False, compare=False)

    def host_arguments(self) -> dict[str, Any]:
        """Return a fresh JSON object for HostOperations.submit or verify."""
        return json.loads(json.dumps(dict(self.arguments), ensure_ascii=False))


class ScheduleHostChannel:
    def __init__(self) -> None:
        self._lock = Lock()
        self._handler: Callable[[ScheduleHostRequest], None] | None = None
        self._sealed = False
        self._turn: tuple[SessionIdentity, str, Any] | None = None
        self._active: dict[str, ScheduleHostRequest] = {}
        self._seen: set[str] = set()

    def _drain(self):
        _, callbacks = AdmissionTicket._revoke_all(item.admission_ticket for item in self._active.values())
        self._active.clear()
        return callbacks

    def seal(self) -> list[Callable[[], None]]:
        """Revoke the group before publishing stop. Callers dispatch the returned hooks unlocked."""
        with self._lock:
            self._sealed = True
            self._handler = None
            self._turn = None
            self._seen.clear()
            return self._drain()

    def set_handler(self, handler: Callable[[ScheduleHostRequest], None] | None) -> None:
        with self._lock:
            if self._sealed:
                return
            if handler is not None and self._handler is not None and handler is not self._handler:
                raise ValueError("schedule host handler already registered")
            self._handler = handler
            if handler is not None:
                return
            self._turn = None
            callbacks = self._drain()
        for callback in callbacks:
            callback()

    def note_submit(self, result: Any, identity: SessionIdentity, owner: Any) -> None:
        if not isinstance(result, Mapping) or result.get("kind") != "submit" or result.get("duplicateOf"):
            return
        receipt = result.get("receipt")
        turn = receipt.get("turnId") if isinstance(receipt, Mapping) else None
        if not isinstance(turn, str) or not turn:
            return
        with self._lock:
            if self._handler is None:
                return
            self._turn = identity, turn, owner
            callbacks = self._drain()
            self._seen.clear()
        for callback in callbacks:
            callback()

    def receive(self, client: HarnessClient, params: Mapping[str, Any]) -> None:
        if client.hello is None or FEATURE not in client.hello.features_accepted:
            return
        if params.keys() - {"receiptToken"} != {"identity", "correlationId", "workspaceId", "verb", "arguments", "deadline"}:
            return
        receipt_token = params.get("receiptToken", "")
        if receipt_token and (params["verb"] != "create" or not isinstance(receipt_token, str)
                              or not re.fullmatch(r"[0-9a-f]{64}", receipt_token)):
            return
        if len(json.dumps(dict(params), ensure_ascii=False).encode("utf-8")) > 4096:
            return
        identity = params["identity"]
        if not isinstance(identity, dict):
            return
        try:
            route = SessionIdentity(*(identity[k] for k in ("profileId", "backendId", "sessionId", "branchId")))
            turn, operation, request = (identity[k] for k in ("turnId", "operationId", "requestId"))
            if route.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch,
                             turn_id=turn, operation_id=operation, request_id=request) != identity:
                return
            deadline = datetime.fromisoformat(params["deadline"])
            workspace = params["workspaceId"]
            facts = client.hello.instance_facts
            if facts is None or workspace != facts.workspace_id:
                return
            if deadline <= datetime.now(timezone.utc) or params["verb"] not in ("create", "list", "cancel"):
                return
            correlation = params["correlationId"]
            if not isinstance(correlation, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", correlation):
                return
            if request != f"request:schedule-{correlation[7:]}":
                return
            arguments = MappingProxyType(params["arguments"])
        except (KeyError, ValueError, TypeError):
            return
        with self._lock:
            if (self._handler is None or self._turn is None or self._turn[:2] != (route, turn)
                    or request in self._seen or len(self._seen) >= 256):
                return
            owner = self._turn[2]
            item = ScheduleHostRequest(route, turn, operation, request, params["correlationId"],
                                       workspace, params["verb"], arguments, deadline, owner, receipt_token)
            self._seen.add(request)
            self._active[request] = item
            handler = self._handler
        if self.current(item):
            handler(item)

    def revoke(self, *, identity: SessionIdentity | None = None, turn: str = "", owner: Any = None) -> None:
        with self._lock:
            if self._turn is None:
                return
            scope, turn_id, submitter = self._turn
            if ((identity is None or identity == scope) and (not turn or turn == turn_id)
                    and (owner is None or owner is submitter)):
                self._turn = None
                callbacks = self._drain()
            else:
                return
        for callback in callbacks:
            callback()

    def current(self, request: ScheduleHostRequest) -> bool:
        with self._lock:
            return self._active.get(request.request_id) is request and request.deadline > datetime.now(timezone.utc)

    def consume(self, request: ScheduleHostRequest) -> bool:
        with self._lock:
            if self._active.get(request.request_id) is not request or request.deadline <= datetime.now(timezone.utc):
                return False
            del self._active[request.request_id]
            return True
