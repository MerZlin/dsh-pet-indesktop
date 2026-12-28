from __future__ import annotations

import hashlib
import json
from threading import Lock

from ..harness_client.errors import HarnessClientError
from . import actions, engine, model, timeline


def digest(*values) -> str:
    body = json.dumps(values, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def request_for(task, key, planned):
    owner = task.get("host_owner")
    source = task.get("host_source")
    action = task.get("action")
    task_id = task.get("task_id")
    if not all(isinstance(value, dict) for value in (owner, source, action)):
        return None
    owner_keys = ("profile_id", "backend_id", "product_id", "store_id", "workspace_id")
    source_keys = ("session_id", "branch_id", "turn_id", "operation_id")
    if not all(isinstance(row.get(field), str) and row[field]
               for row, fields in ((owner, owner_keys), (source, source_keys)) for field in fields):
        return None
    text = action.get("text")
    if (task.get("kind") not in (timeline.KIND_AT, timeline.KIND_AFTER)
            or not isinstance(text, str) or not text or text != model.clean_text(text, limit=model.CARD_PARAM_CHARS)
            or action != {"class": model.ACTION_HARNESS_MEMORY, "scope": "workspace", "kind": "fact", "text": text}
            or source.get("text_digest") != digest(text) or not task_id or not key
            or not planned or (task.get("schedule") or {}).get("at_utc") != planned
            or key != timeline.occurrence_key(task_id, planned)):
        return None
    identity = [*(owner[field] for field in owner_keys), *(source[field] for field in source_keys)]
    return {
        "mutationId": "schedule-memory:" + digest("schedule-memory-v1", identity, task_id, key),
        "draft": {"scope": "workspace", "scopeId": owner["workspace_id"], "kind": "fact",
                  "text": text, "origin": "extracted", "observedAt": planned,
                  "sourceRefs": [{"engine": "schedule-user-confirmed", "sessionId": source["session_id"],
                                  "turnId": source["turn_id"], "eventId": source["operation_id"],
                                  "sourceDigest": digest(source["branch_id"], source["text_digest"])}]},
    }


class DispatchPermit:
    def __init__(self):
        self._lock = Lock()
        self._open = True

    def close(self):
        with self._lock:
            self._open = False

    def claim(self):
        with self._lock:
            allowed, self._open = self._open, False
            return allowed


class HarnessMemoryAction:
    def __init__(self, lease_for, *, spawn=None):
        self._lease_for = lease_for
        self._spawn = spawn or actions._spawn

    def dispatch(self, task, key, planned, *, permit, on_done):
        request = request_for(task, key, planned)
        if request is None or not task.get("host_receipt_token"):
            on_done(actions.ActionReport(engine.END_FAILED, "memory_binding_invalid"))
            return

        def run():
            if permit is None:
                on_done(self._lookup(task, request))
                return
            attempted = False
            try:
                with self._lease_for(task) as client:
                    token = task["host_receipt_token"]
                    binding = client.call("scheduleHost.publishReceipt", {
                        "receiptToken": token, "receipt": task.get("memory_binding_event"),
                    })
                    if not isinstance(binding, dict) or binding.get("outcome") not in ("accepted", "replayed"):
                        on_done(actions.ActionReport(engine.END_FAILED, "memory_refused"))
                        return
                    if not permit.claim():
                        report = actions.ActionReport(engine.END_SKIPPED, "memory_dispatch_revoked")
                    else:
                        attempted = True
                        reply = client.call("memory.mutate", request | {"operation": "add", "scheduleBinding": {
                            "receiptToken": token, "taskId": task["task_id"],
                        }})
                        report = self._report(reply, request, profile=task["host_owner"]["profile_id"])
                        if report.status == engine.END_UNKNOWN:
                            report = self._lookup(task, request, client=client)
            except (HarnessClientError, OSError, ValueError) as exc:
                report = (self._lookup(task, request) if attempted else
                          actions.ActionReport(engine.END_FAILED, "memory_authority_unavailable",
                                               detail=f"{type(exc).__name__}: {exc}"[:200]))
            on_done(report)

        self._spawn("scheduler-memory", run)

    def _lookup(self, task, request, *, client=None):
        try:
            if client is None:
                with self._lease_for(task) as reopened:
                    return self._lookup(task, request, client=reopened)
            return self._report(client.call("memory.lookupScheduled", request), request, lookup=True)
        except (HarnessClientError, OSError, ValueError):
            return actions.ActionReport(engine.END_UNKNOWN, "memory_outcome_unknown", request_id=request["mutationId"])

    @staticmethod
    def _report(reply, request, *, lookup=False, profile=None):
        reply = reply if isinstance(reply, dict) else {}
        outcome = reply.get("outcome")
        mutation_id = request["mutationId"]
        kind = "scheduledMemoryLookup" if lookup else "memoryMutation"
        if reply.get("kind") == kind:
            if outcome in ("conflict", "refused"):
                return actions.ActionReport(engine.END_FAILED, "memory_" + outcome, request_id=mutation_id)
            workspace = request["draft"]["scopeId"]
            entry = reply.get("entry") or {}
            if (lookup and outcome == "replayed" and reply.get("workspaceId") == workspace
                    and reply.get("entryId") and type(reply.get("revision")) is int):
                return actions.ActionReport(engine.END_EXECUTED, "ok", request_id=mutation_id)
            if (not lookup and outcome in ("applied", "merged", "replayed") and isinstance(entry, dict)
                    and entry.get("scope") == "workspace" and entry.get("scopeId") == workspace
                    and entry.get("userProfileId") == profile and entry.get("kind") == "fact"
                    and entry.get("id") and type(entry.get("revision")) is int):
                return actions.ActionReport(engine.END_EXECUTED, "ok", request_id=mutation_id)
        return actions.ActionReport(engine.END_UNKNOWN, "memory_outcome_unknown", request_id=mutation_id)
