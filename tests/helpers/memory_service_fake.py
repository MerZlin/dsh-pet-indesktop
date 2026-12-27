# -*- coding: utf-8 -*-
"""测试替身：一个按契约回答的**内存**记忆服务（不是第二个权威）。

写它的理由只有一个：`ChatMemory` 与迁移链的**客户端接缝**要能在没有
`pet-harness` 二进制的机器上被钉住（改一行客户端代码不该要求先构建 Rust）。

它**不**假装自己是权威：凭据闸、授权类拒绝、CAS、去重、导入幂等这些规则的真身
在 `crates/pet-store/tests/memory.rs`（19 例）与 `crates/pet-harness/tests/memory_rpc.rs`
（10 例真进程）。这里只复刻客户端需要看到的那部分形状，而且每一条都写明"这条规则
的权威在哪"——替身跑绿不等于权威跑绿。
"""
from __future__ import annotations

import hashlib
from typing import Any, Mapping, Sequence

from pet.chat import memory_client as mc
from pet.chat.credential_shapes import credential_kind


def _normalize(text: str) -> str:
    """与 Rust `normalize_memory_text` 同口径：只折叠空白，不折叠内容。"""
    return " ".join(str(text or "").split())


def _authorization_claim(text: str) -> str | None:
    """与 Rust `authorization_claim_kind` 同口径的最小子集（只覆盖测试用到的形状）。"""
    if "不用再问" in text or "approval granted" in text.lower():
        return "approval_grant"
    if ("允许" in text or "批准" in text or "授权" in text) and any(
        word in text for word in ("以后", "永远", "所有", "全部")
    ):
        return "standing_permission"
    if "预算" in text and any(word in text for word in ("不设上限", "无上限", "无限", "不限")):
        return "budget_override"
    return None


class FakeMemoryService:
    """够真的替身：作用域可见性、去重、CAS、拒绝、导入幂等、待复核。"""

    def __init__(self, *, user_profile_id: str = "profile:test") -> None:
        self.user_profile_id = user_profile_id
        self.rows: dict[str, dict[str, Any]] = {}
        self.changes: list[dict[str, Any]] = []
        self.imports: dict[str, dict[str, Any]] = {}
        self.mutations: list[str] = []
        self.offline = False
        self.calls: list[tuple[str, dict[str, Any]]] = []

    # ------------------------------------------------------------------ 工具
    def _check_online(self, method: str) -> None:
        if self.offline:
            raise mc.MemoryServiceUnavailable(f"{method} 连不上记忆服务：替身被置为离线")

    def _visible(self, *, scope, user_profile_id, workspace_id, persona_id, session_id):
        visible: list[str] = []
        if scope is None or scope == mc.SCOPE_USER:
            visible.append(mc.SCOPE_USER)
        if (scope is None or scope == mc.SCOPE_WORKSPACE) and workspace_id:
            visible.append(mc.SCOPE_WORKSPACE)
        if (scope is None or scope == mc.SCOPE_PERSONA) and persona_id:
            visible.append(mc.SCOPE_PERSONA)
        if (scope is None or scope == mc.SCOPE_SESSION) and session_id:
            visible.append(mc.SCOPE_SESSION)
        return visible

    def _scope_id_for(self, scope: str, **kwargs) -> str | None:
        if scope == mc.SCOPE_USER:
            return self.user_profile_id
        return {
            mc.SCOPE_WORKSPACE: kwargs.get("workspace_id"),
            mc.SCOPE_PERSONA: kwargs.get("persona_id"),
            mc.SCOPE_SESSION: kwargs.get("session_id"),
        }.get(scope)

    def _record(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        return mc.MemoryRecord.from_wire(dict(entry))

    # ------------------------------------------------------------------ 读
    def query(
        self,
        *,
        scope: str | None = None,
        workspace_id: str | None = None,
        persona_id: str | None = None,
        session_id: str | None = None,
        text: str | None = None,
        limit: int = mc.DEFAULT_QUERY_LIMIT,
        include_archived: bool = False,
    ) -> mc.MemoryQueryPage:
        self._check_online("memory.query")
        self.calls.append(
            (
                "memory.query",
                {
                    "scope": scope,
                    "workspaceId": workspace_id,
                    "personaId": persona_id,
                    "sessionId": session_id,
                    "text": text,
                    "limit": limit,
                    "includeArchived": include_archived,
                },
            )
        )
        scopes = self._visible(
            scope=scope,
            user_profile_id=self.user_profile_id,
            workspace_id=workspace_id,
            persona_id=persona_id,
            session_id=session_id,
        )
        allowed_status = {"active", "conflicted"}
        if include_archived:
            allowed_status |= {"archived"}
        picked: list[dict[str, Any]] = []
        for entry in self.rows.values():
            if entry["scope"] not in scopes:
                continue
            expected = self._scope_id_for(
                entry["scope"],
                workspace_id=workspace_id,
                persona_id=persona_id,
                session_id=session_id,
            )
            if entry["scopeId"] != expected:
                continue
            if entry["status"] not in allowed_status:
                continue
            if text and str(text).lower() not in entry["text"].lower():
                continue
            picked.append(entry)
        picked.sort(key=lambda entry: (entry["status"] == "archived", entry["updatedAt"]), reverse=False)
        truncated = max(0, len(picked) - max(1, int(limit)))
        return mc.MemoryQueryPage(
            entries=tuple(self._record(entry) for entry in picked[: max(1, int(limit))]),
            truncated=truncated,
            scopes=tuple(scopes),
        )

    def read(self, entry_id: str) -> mc.MemoryRecord | None:
        self._check_online("memory.read")
        entry = self.rows.get(str(entry_id))
        return self._record(entry) if entry else None

    # ------------------------------------------------------------------ 写
    def mutate(
        self,
        *,
        operation: str,
        draft: mc.MemoryDraft | None = None,
        entry_id: str | None = None,
        expected_revision: int | None = None,
        mutation_id: str | None = None,
    ) -> mc.MemoryMutationReply:
        self._check_online("memory.mutate")
        mutation_id = mutation_id or mc.new_mutation_id()
        self.calls.append(
            (
                "memory.mutate",
                {
                    "mutationId": mutation_id,
                    "operation": operation,
                    "entryId": entry_id,
                    "expectedRevision": expected_revision,
                    "draft": draft.to_wire() if draft is not None else None,
                },
            )
        )
        if mutation_id in self.mutations:
            for entry in self.rows.values():
                if any(
                    change["mutationId"] == mutation_id and change["entryId"] == entry["id"]
                    for change in self.changes
                ):
                    return mc.MemoryMutationReply(outcome="replayed", entry=self._record(entry))
        self.mutations.append(mutation_id)

        if operation == mc.OP_ADD:
            assert draft is not None
            scope_id = (
                self.user_profile_id if draft.scope == mc.SCOPE_USER else draft.scope_id
            )
            text = _normalize(draft.text)
            if not text:
                return mc.MemoryMutationReply(outcome="refused", reason="empty_text")
            pattern = credential_kind(text)
            if pattern:
                return mc.MemoryMutationReply(
                    outcome="refused", reason="credential", detail=f"credential pattern {pattern}"
                )
            claim = _authorization_claim(text)
            if claim:
                return mc.MemoryMutationReply(
                    outcome="refused", reason="authorization_claim", detail=f"authorization claim pattern {claim}"
                )
            if draft.scope == mc.SCOPE_USER and draft.origin in ("extracted", "observed_tool"):
                return mc.MemoryMutationReply(
                    outcome="refused",
                    reason="automatic_promotion",
                    detail="a extracted line cannot land in the shared user profile",
                )
            for entry in self.rows.values():
                if (
                    entry["scope"] == draft.scope
                    and entry["scopeId"] == scope_id
                    and entry["kind"] == draft.kind
                    and entry["normalizedHash"] == hashlib.sha256(text.encode()).hexdigest()
                    and entry["status"] in ("active", "conflicted")
                ):
                    entry["revision"] += 1
                    entry["updatedAt"] = "2026-11-16T00:00:01.000Z"
                    entry["sourceRefs"] = list(entry["sourceRefs"]) + [
                        ref for ref in draft.source_refs if ref not in entry["sourceRefs"]
                    ]
                    self.changes.append(
                        {"mutationId": mutation_id, "entryId": entry["id"], "operation": "add"}
                    )
                    return mc.MemoryMutationReply(
                        outcome="merged", entry=self._record(entry), added_source=True
                    )
            entry_id_new = "mem:" + hashlib.sha256(
                f"{self.user_profile_id}|{draft.scope}|{scope_id}|{text}".encode()
            ).hexdigest()[:24]
            entry = {
                "id": entry_id_new,
                "userProfileId": self.user_profile_id,
                "scope": draft.scope,
                "scopeId": scope_id,
                "kind": draft.kind,
                "text": text,
                "normalizedHash": hashlib.sha256(text.encode()).hexdigest(),
                "origin": draft.origin,
                "sourceRefs": list(draft.source_refs),
                "revision": 1,
                "status": "archived" if draft.scope == mc.SCOPE_PERSONA and False else "active",
                "pinned": bool(draft.pinned),
                "review": "fresh",
                "observedAt": draft.observed_at,
                "sourceDigest": draft.source_digest,
                "sourcePath": draft.source_path,
                "subjectKey": draft.subject_key,
                "predicateKey": draft.predicate_key,
                "createdAt": "2026-11-16T00:00:00.000Z",
                "updatedAt": "2026-11-16T00:00:00.000Z",
            }
            self.rows[entry_id_new] = entry
            self.changes.append(
                {"mutationId": mutation_id, "entryId": entry_id_new, "operation": "add"}
            )
            return mc.MemoryMutationReply(outcome="applied", entry=self._record(entry))

        entry = self.rows.get(str(entry_id))
        if entry is None:
            return mc.MemoryMutationReply(outcome="conflict", current_revision=0)
        if expected_revision is not None and int(expected_revision) != entry["revision"]:
            return mc.MemoryMutationReply(
                outcome="conflict",
                current_revision=entry["revision"],
                entry=self._record(entry),
            )
        if operation == mc.OP_REVISE:
            assert draft is not None
            text = _normalize(draft.text)
            pattern = credential_kind(text)
            if pattern:
                return mc.MemoryMutationReply(
                    outcome="refused", reason="credential", detail=f"credential pattern {pattern}"
                )
            entry["text"] = text
            entry["kind"] = draft.kind
            entry["normalizedHash"] = hashlib.sha256(text.encode()).hexdigest()
            # 与 `crates/pet-store/src/memory.rs::apply_mutation` 的 Revise 分支同口径：
            # 草稿带了来源那两格才覆盖（`None` = 原样留着），并且一次改正把复核清回 fresh。
            if draft.source_digest:
                entry["sourceDigest"] = draft.source_digest
            if draft.source_path:
                entry["sourcePath"] = draft.source_path
            if draft.observed_at:
                entry["observedAt"] = draft.observed_at
            entry["review"] = mc.REVIEW_FRESH
            entry.pop("reviewReason", None)
        elif operation == mc.OP_ARCHIVE:
            entry["status"] = "archived"
        elif operation == mc.OP_FORGET:
            entry["status"] = "archived"
            entry["retainUntil"] = "2026-12-16T00:00:00.000Z"
        elif operation == mc.OP_RESTORE:
            entry["status"] = "active"
            entry.pop("retainUntil", None)
        elif operation == mc.OP_PURGE:
            entry["status"] = "deleted"
            entry["text"] = ""
        entry["revision"] += 1
        entry["updatedAt"] = "2026-11-16T00:00:02.000Z"
        self.changes.append(
            {"mutationId": mutation_id, "entryId": entry["id"], "operation": operation}
        )
        return mc.MemoryMutationReply(outcome="applied", entry=self._record(entry))

    # ------------------------------------------------------------------ 迁移 / 复核
    def import_batch(self, batch: Mapping[str, Any]) -> Mapping[str, Any]:
        self._check_online("memory.import")
        batch = dict(batch)
        batch_id = str(batch.get("batchId") or "")
        self.calls.append(("memory.import", batch))
        if batch_id in self.imports:
            receipt = dict(self.imports[batch_id])
            return {
                "kind": "memoryImport",
                "outcome": "replayed",
                "imported": receipt["imported"],
                "merged": receipt["merged"],
                "skipped": receipt["skipped"],
                "receipt": receipt,
            }
        imported = merged = skipped = 0
        diagnostics = list(batch.get("diagnostics") or [])
        for item in batch.get("entries") or []:
            draft_wire = dict(item.get("draft") or {})
            import_key = (
                f"{batch.get('sourceNamespace')}#{item.get('legacyId')}#{batch.get('importVersion')}"
            )
            if any(entry.get("importKey") == import_key for entry in self.rows.values()):
                skipped += 1
                continue
            draft = mc.MemoryDraft(
                scope=draft_wire.get("scope", mc.SCOPE_PERSONA),
                scope_id=draft_wire.get("scopeId", ""),
                kind=draft_wire.get("kind", mc.KIND_FACT),
                text=draft_wire.get("text", ""),
                origin=mc.ORIGIN_LEGACY_IMPORT,
                source_refs=list(draft_wire.get("sourceRefs") or []),
                pinned=bool(item.get("pinned")),
            )
            reply = self.mutate(operation=mc.OP_ADD, draft=draft)
            if reply.outcome == "refused":
                skipped += 1
                diagnostics.append(
                    {
                        "legacyId": item.get("legacyId"),
                        "reason": reply.reason,
                        "detail": {"detail": reply.detail},
                    }
                )
                continue
            entry = self.rows[reply.entry.id]
            entry["importKey"] = import_key
            entry["legacyHits"] = int(item.get("hits") or 0)
            if item.get("archived"):
                entry["status"] = "archived"
            imported += 1
        receipt = {
            "batchId": batch_id,
            "sourceNamespace": batch.get("sourceNamespace"),
            "sourceDigest": batch.get("sourceDigest"),
            "importVersion": batch.get("importVersion"),
            "imported": imported,
            "merged": merged,
            "skipped": skipped,
            "diagnostics": diagnostics,
        }
        self.imports[batch_id] = receipt
        return {
            "kind": "memoryImport",
            "outcome": "applied",
            "imported": imported,
            "merged": merged,
            "skipped": skipped,
            "receipt": receipt,
        }

    def observe_files(self, observations: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
        self._check_online("memory.observeFiles")
        marked: list[str] = []
        for observation in observations:
            for entry in self.rows.values():
                if entry["scope"] != mc.SCOPE_WORKSPACE:
                    continue
                if entry["scopeId"] != observation.get("workspaceId"):
                    continue
                if entry["sourceDigest"] in ("", None):
                    continue
                if entry["sourceDigest"] == observation.get("digest"):
                    continue
                if entry.get("sourcePath") and entry["sourcePath"] != observation.get("path"):
                    continue
                entry["review"] = mc.REVIEW_STALE
                entry["reviewReason"] = "source-changed"
                entry["revision"] += 1
                marked.append(entry["id"])
        return {"kind": "memoryObserve", "marked": len(marked), "entries": marked}
