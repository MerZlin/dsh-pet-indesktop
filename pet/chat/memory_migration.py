# -*- coding: utf-8 -*-
"""旧 `memory.json` → 记忆服务（三张表）的迁移（零 Qt；旧文件**只读**）。

## 为什么迁移要分三步（`FEIYU-T0-AGENT-DESIGN.md` §16.2 迁移）

① **只读导入**：按原角色作用域导入，`importKey = sourceNamespace + legacyId +
   version`，保留来源、`archived`、`pinned`、命中数与导入版本。旧角色事实**不许**
   在这一步被抬成全局用户事实——那是第二步里用户自己决定的事。
② **共享候选**（用户一键确认）：同文不同角色只**合并候选来源**，不强行判为同一
   含义；用户点过才写进 `user` 作用域。
③ **回执 + 切换**：导入事务提交后写回执，读写切到服务，旧 JSON 原样留着只读供回滚。
   **重跑导入增量必须为 0**；服务起不来时只读缓存能看、写入明确失败，**不静默双写**。

## 三条不许松的口径

- **旧文件一个字节都不改。** 本模块只 `read_bytes()`；没有任何写旧 JSON 的路径。
  坏了的值进诊断（`diagnostics`），不覆盖、不"修好"、不删。
- **摘要就是那一份原文的身份。** `sourceDigest` 参与 `batchId`：同一份原文重跑是
  重放（服务端按 batchId 复读回执，增量 0）；原文变了才是新的一批（增量 = 差异）。
- **凭据与授权类内容不进来。** 结构能读的条目照发给服务，由权威侧闸门拒绝并计入
  `skipped` + `diagnostics`；本模块**不**替它猜"这大概可以收"。
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any, Iterable, Mapping, Sequence

from .credential_shapes import credential_kind
from .memory_client import (
    IMPORT_VERSION,
    KIND_FACT,
    MemoryDraft,
    kind_for_layer,
    MemoryRecord,
    MemoryService,
    MemoryServiceError,
    new_mutation_id,
    records_to_legacy_entries,
    source_digest_of_bytes,
)

log = logging.getLogger(__name__)

#: 回执文件名（放在配置目录根，与 `sessions[-实例]/` 平级）。
MIGRATION_FILENAME = "memory-migration.json"
#: 旧记忆文件名（`ChatMemory` 一直在用的那个）。
LEGACY_FILENAME = "memory.json"
#: 导入批的命名空间前缀：一条导入记录的 `sourceRefs[0].engine` 就是它。
NAMESPACE_PREFIX = "chat-memory"
#: 回执版本。改结构才动它。
RECEIPT_VERSION = 1
_connection_import_lock = Lock()

#: 诊断原因（机器码；界面自己翻人话）。
DIAG_NOT_OBJECT = "entry_not_object"
DIAG_MISSING_TEXT = "missing_text"
DIAG_EMPTY_TEXT = "empty_text"
DIAG_TOO_LONG = "too_long"
DIAG_UNKNOWN_LAYER = "unknown_layer"
DIAG_CREDENTIAL = "credential"
DIAG_DUPLICATE_ID = "duplicate_id"
DIAG_UNREADABLE_FILE = "unreadable_file"
DIAG_NOT_JSON = "not_json"


@dataclass
class LegacySource:
    """一份旧 `memory.json` 的只读视图。"""

    namespace: str
    path: Path
    persona_id: str
    digest: str
    entries: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    raw_bytes: int = 0

    @property
    def read_ok(self) -> bool:
        """整份文件能不能用。**只**看结构层面的诊断：单条坏值不算整份失败。"""
        return bool(self.digest) and not any(
            item.get("reason") in (DIAG_UNREADABLE_FILE, DIAG_NOT_JSON)
            for item in self.diagnostics
        )

    def batch_id(self) -> str:
        """同一份原文 → 同一个批次 id（重跑即重放，增量 0）。"""
        token = self.digest.split(":", 1)[-1][:16] or "nodigest"
        return f"import:{self.namespace}:{token}"


#: 旧四层里合法的层名（`user` 是恒常注入的用户偏好，映射见 `memory_client`）。
LEGACY_LAYERS = ("user", "fact", "lesson", "topic")


def _unknown_layer(value: Any) -> bool:
    """旧层名认不出来（`None`/缺省不算——那是老条目兼容的 `fact`）。"""
    if value is None:
        return False
    return str(value).strip().lower() not in LEGACY_LAYERS

def receipt_path(config_dir: Path | str) -> Path:
    return Path(config_dir) / MIGRATION_FILENAME


def read_receipt(config_dir: Path | str) -> dict[str, Any] | None:
    """读回执；读不到/读坏了都返回 None（**不猜**、不重建一个空的当真）。"""
    path = receipt_path(config_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def legacy_read_stopped(config_dir: Path | str) -> bool:
    """迁移是否已经完成到"旧读路径停止"（回执是唯一判据）。"""
    receipt = read_receipt(config_dir)
    if not receipt:
        return False
    return bool(receipt.get("legacyReadStopped"))


def legacy_config_dir(memory_path: Path | str) -> Path | None:
    """从 `<config_dir>/sessions[-实例]/<角色>/memory.json` 反推配置目录。"""
    path = Path(memory_path)
    if path.name != LEGACY_FILENAME or len(path.parents) < 3:
        return None
    sessions = path.parents[1]
    if sessions.name == "sessions" or sessions.name.startswith("sessions-"):
        return sessions.parent
    return None


def legacy_stopped_for(memory_path: Path | str) -> bool:
    """没有迁移回执就不声称旧读路径已停止。"""
    root = legacy_config_dir(memory_path)
    return root is not None and legacy_read_stopped(root)


def _write_json_atomic(path: Path, payload: Any) -> bool:
    """临时文件 + fsync + 原子替换（与记忆文件同一套纪律，不新造写盘路径）。"""
    body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        return True
    except OSError as exc:
        log.warning("记忆迁移回执写入失败: %s (%s)", path, exc)
        try:
            path.with_name(path.name + f".tmp-{os.getpid()}").unlink(missing_ok=True)
        except OSError:
            pass
        return False


# ---------------------------------------------------------------------------
# ① 只读枚举 + 导入
# ---------------------------------------------------------------------------


def discover(config_dir: Path | str) -> list[LegacySource]:
    """枚举所有旧记忆文件（只读）。找不到就是空列表，不是错误。"""
    root = Path(config_dir)
    sources: list[LegacySource] = []
    if not root.is_dir():
        return sources
    for directory in sorted(root.iterdir()):
        if not directory.is_dir() or not directory.name.startswith("sessions"):
            continue
        for character in sorted(directory.iterdir()):
            if not character.is_dir():
                continue
            candidate = character / LEGACY_FILENAME
            if candidate.is_file():
                sources.append(read_source(candidate, config_dir=root))
    return sources


def namespace_for(path: Path, *, config_dir: Path | str) -> str:
    """来源命名空间：`chat-memory:<相对配置目录的 posix 路径>`。"""
    root = Path(config_dir)
    try:
        relative = Path(path).resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        relative = Path(Path(path).name)
    return f"{NAMESPACE_PREFIX}:{relative.as_posix()}"


def read_source(path: Path | str, *, config_dir: Path | str) -> LegacySource:
    """读一份旧记忆并做结构诊断。**结构坏了的值进诊断，不进条目。**"""
    path = Path(path)
    namespace = namespace_for(path, config_dir=config_dir)
    source = LegacySource(
        namespace=namespace,
        path=path,
        persona_id=path.parent.name,
        digest="",
    )
    try:
        data = path.read_bytes()
    except OSError as exc:
        source.diagnostics.append(
            {"legacyId": "", "reason": DIAG_UNREADABLE_FILE, "detail": {"error": str(exc)}}
        )
        return source
    source.raw_bytes = len(data)
    source.digest = source_digest_of_bytes(data)
    try:
        payload = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        source.diagnostics.append(
            {"legacyId": "", "reason": DIAG_NOT_JSON, "detail": {"error": str(exc)}}
        )
        return source
    if not isinstance(payload, Mapping):
        source.diagnostics.append(
            {"legacyId": "", "reason": DIAG_NOT_JSON, "detail": {"type": type(payload).__name__}}
        )
        return source
    entries = payload.get("entries")
    if entries is None:
        return source
    if not isinstance(entries, list):
        source.diagnostics.append(
            {"legacyId": "", "reason": DIAG_NOT_JSON, "detail": {"entries": type(entries).__name__}}
        )
        return source
    seen_ids: set[str] = set()
    for index, item in enumerate(entries):
        if not isinstance(item, Mapping):
            source.diagnostics.append(
                {"legacyId": f"index:{index}", "reason": DIAG_NOT_OBJECT,
                 "detail": {"type": type(item).__name__}}
            )
            continue
        entry = dict(item)
        legacy_id = str(entry.get("id") or f"index:{index}")
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            source.diagnostics.append(
                {"legacyId": legacy_id, "reason": DIAG_MISSING_TEXT,
                 "detail": {"keys": sorted(entry.keys())}}
            )
            continue
        if legacy_id in seen_ids:
            source.diagnostics.append(
                {"legacyId": legacy_id, "reason": DIAG_DUPLICATE_ID, "detail": {}}
            )
            continue
        seen_ids.add(legacy_id)
        layer_hint = entry.get("layer")
        if _unknown_layer(layer_hint):
            source.diagnostics.append(
                {"legacyId": legacy_id, "reason": DIAG_UNKNOWN_LAYER,
                 "detail": {"layer": str(layer_hint), "importedAs": KIND_FACT}}
            )
        pattern = credential_kind(text)
        if pattern is not None:
            # 权威侧也会拒（并且是它说了算），这里只让它可解释：
            # 用户看到的是"这一条为什么没被导入"，而不是一条安静的缺失。
            source.diagnostics.append(
                {"legacyId": legacy_id, "reason": DIAG_CREDENTIAL, "detail": {"pattern": pattern}}
            )
        entry["id"] = legacy_id
        source.entries.append(entry)
    return source


def build_batch(source: LegacySource) -> dict[str, Any]:
    """把一份旧记忆翻成一次导入请求（形状与 `memory.import` 的 params 一致）。"""
    entries: list[dict[str, Any]] = []
    for entry in source.entries:
        text = str(entry.get("text") or "")
        layer = kind_for_layer(entry.get("layer"))
        entries.append(
            {
                "legacyId": str(entry.get("id") or ""),
                "archived": bool(entry.get("archived")),
                "pinned": bool(entry.get("pinned")),
                "hits": int(entry.get("hits") or 0),
                "draft": {
                    "scope": "persona",
                    "scopeId": source.persona_id,
                    "kind": layer,
                    "text": text,
                    "origin": "legacy_import",
                    "sourceRefs": [
                        {
                            "engine": NAMESPACE_PREFIX,
                            "sessionId": None,
                            "turnId": None,
                            "eventId": None,
                            "fileId": None,
                            "sourceDigest": source.digest,
                            "observedAt": str(entry.get("updated_at") or "") or None,
                        }
                    ],
                    "subjectKey": None,
                    "predicateKey": None,
                    "validFrom": None,
                    "validUntil": None,
                    "pinned": bool(entry.get("pinned")),
                    "observedAt": str(entry.get("updated_at") or "") or None,
                    "sourceDigest": source.digest,
                    "sourcePath": source.namespace,
                },
            }
        )
    return {
        "batchId": source.batch_id(),
        "sourceNamespace": source.namespace,
        "sourceDigest": source.digest,
        "importVersion": IMPORT_VERSION,
        "entries": entries,
        "diagnostics": [
            {
                "legacyId": str(item.get("legacyId") or ""),
                "reason": str(item.get("reason") or ""),
                "detail": item.get("detail") or {},
            }
            for item in source.diagnostics
        ],
    }


@dataclass
class MigrationReport:
    """一次迁移的结果（也给回执用）。"""

    sources: list[dict[str, Any]] = field(default_factory=list)
    imported: int = 0
    merged: int = 0
    skipped: int = 0
    problems: list[str] = field(default_factory=list)
    receipt_written: bool = False

    @property
    def ok(self) -> bool:
        return self.receipt_written and not self.problems


def run_import(
    service: MemoryService,
    *,
    config_dir: Path | str,
    sources: Sequence[LegacySource] | None = None,
    stop_legacy_read: bool = True,
) -> MigrationReport:
    """第①③步：逐份来源导入，然后写回执并让旧读路径停止。

    任何一份读不出来 → 记 problem 且**不写回执**（回执是"迁移完成"的唯一证据，
    半成品回执会让下一轮以为已经迁完）。导入失败同理。
    """
    report = MigrationReport()
    todo = list(sources) if sources is not None else discover(config_dir)
    for source in todo:
        if not source.read_ok:
            report.problems.append(f"{source.namespace}: 旧文件读不出来或不是合法 JSON")
            continue
        batch = build_batch(source)
        try:
            reply = service.import_batch(batch)
        except MemoryServiceError as exc:
            report.problems.append(f"{source.namespace}: 导入失败：{exc}")
            continue
        imported = int(reply.get("imported") or 0)
        merged = int(reply.get("merged") or 0)
        skipped = int(reply.get("skipped") or 0)
        outcome = str(reply.get("outcome") or "")
        report.imported += imported
        report.merged += merged
        report.skipped += skipped
        report.sources.append(
            {
                "namespace": source.namespace,
                "path": str(source.path),
                "personaId": source.persona_id,
                "digest": source.digest,
                "batchId": batch["batchId"],
                "outcome": outcome,
                "imported": imported,
                "merged": merged,
                "skipped": skipped,
                "diagnostics": list(reply.get("receipt", {}).get("diagnostics") or [])
                if isinstance(reply.get("receipt"), Mapping)
                else [],
            }
        )
    if report.problems:
        return report
    receipt = {
        "version": RECEIPT_VERSION,
        "legacyReadStopped": bool(stop_legacy_read),
        "importVersion": IMPORT_VERSION,
        "sources": report.sources,
        "totals": {
            "imported": report.imported,
            "merged": report.merged,
            "skipped": report.skipped,
        },
    }
    report.receipt_written = _write_json_atomic(receipt_path(config_dir), receipt)
    if not report.receipt_written:
        report.problems.append("回执写不出去（旧读路径会继续生效，迁移不算完成）")
    return report


def import_on_connect(service: MemoryService, config_dir: Path | str) -> None:
    """新连接用权威端的导入键重放；迁移故障不能拦住对话连接。"""
    with _connection_import_lock:
        try:
            report = run_import(service, config_dir=config_dir)
        except (OSError, ValueError, TypeError, OverflowError):
            log.exception("连接记忆服务后导入旧记忆失败，下次连接可重试: %s", config_dir)
            return
    if report.problems:
        log.warning("旧记忆未完全导入，下次连接可重试: %s", "; ".join(report.problems))


# ---------------------------------------------------------------------------
# ② 共享候选 → 用户确认后提升到 user 作用域
# ---------------------------------------------------------------------------


def shared_candidates(
    service: MemoryService,
    *,
    persona_ids: Iterable[str],
    limit: int = 50,
) -> list[MemoryRecord]:
    """预览"可以共享给所有角色/项目的用户偏好"候选。**只读，不写。**

    只看 `preference` 与 `fact`：人设与口癖（persona 域里的 topic/lesson）不进候选
    ——§15.2 明写它们"不是全局用户事实，禁止自动提炼成用户的真实经历"。
    """
    seen: dict[str, MemoryRecord] = {}
    for persona_id in persona_ids:
        if not persona_id:
            continue
        try:
            page = service.query(scope="persona", persona_id=str(persona_id), limit=limit)
        except MemoryServiceError as exc:
            log.warning("共享候选预览读取失败: persona=%s (%s)", persona_id, exc)
            continue
        for record in page.entries:
            if record.kind not in ("preference", "fact"):
                continue
            if record.status not in ("active",):
                continue
            if record.needs_review:
                continue
            seen.setdefault(record.id, record)
    return list(seen.values())


def promote(
    service: MemoryService,
    records: Sequence[MemoryRecord],
) -> list[Any]:
    """把用户**确认过**的候选提升到 user 作用域（origin=explicit_user）。

    同文不同角色不合并含义：每个被点名的条目各自贡献它的来源引用，服务端按
    "同 scope 同 kind 同规范化文本"去重，来源因此合到一行上——不是靠相似度猜。
    """
    replies = []
    for record in records:
        draft = MemoryDraft(
            scope="user",
            # 权威侧会把 user 域的 scopeId 绑成它自己的 profile id（§16.2：宿主绑定）。
            scope_id="user-profile",
            kind=record.kind,
            text=record.text,
            origin="explicit_user",
            source_refs=[
                {
                    "engine": "chat-memory-promote",
                    "sessionId": None,
                    "turnId": None,
                    "eventId": None,
                    "fileId": None,
                    "sourceDigest": record.source_digest or None,
                    "observedAt": record.observed_at or None,
                }
            ],
            subject_key=record.subject_key,
            predicate_key=record.predicate_key,
            pinned=bool(record.pinned),
            observed_at=record.observed_at,
            source_digest=record.source_digest,
        )
        replies.append(
            service.mutate(
                operation="add",
                draft=draft,
                mutation_id=new_mutation_id("promote"),
            )
        )
    return replies


def legacy_entries_for_display(source: LegacySource) -> list[dict[str, Any]]:
    """旧条目按 `ChatMemory` 的形状回显（诊断页/回滚核对用，**不经服务**）。"""
    return records_to_legacy_entries(
        MemoryRecord(
            id=str(entry.get("id") or ""),
            scope="persona",
            scope_id=source.persona_id,
            kind=kind_for_layer(entry.get("layer")),
            text=str(entry.get("text") or ""),
            status="archived" if entry.get("archived") else "active",
            review="fresh",
            revision=0,
            origin="legacy_import",
            pinned=bool(entry.get("pinned")),
        )
        for entry in source.entries
    )
