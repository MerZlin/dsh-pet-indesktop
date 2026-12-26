# -*- coding: utf-8 -*-
"""旧 4.5 助手数据 → Harness 一次性导入束（R2-Migration，Qt-free、只读源）。

要解决的问题：4.5 助手把会话正文、回合事实账本（journal）与后台任务记录写在
`sessions[-<inst>]/assistant/` 下。R2 之后这些事实的权威在 Harness，旧三份数据
如果只留在原地，用户升级后历史就"看不见了"；如果直接搬进 Harness 的 SQLite，产品
就成了**第二个写者**（R1 的单写者 lease 会当场失效）。本模块只做中间那一步：

- **只读源**：只 `open(..., "rb")` 源文件，不改写、不移动、不删除、不 touch；
- **只写调用者指定的新目录**：一次运行产出一份可审计的导入束（manifest + NDJSON +
  内容寻址 blob），束里每个字节都可回溯到源文件的摘要；
- **不碰 Harness**：不 import 任何传输/存储接口，不连管道，不写 SQLite。真正的导入
  是 Harness 侧的一次性动作（契约见 `manifest.importer`）。

三条纪律（每条都有测试钉住）：

1. **不知道就说不知道。** 旧 journal 明确*不记*工具参数、效果类、目标与验证证据
   （见 `turn_journal` 文件头第 1 条）。本模块因此不把旧事实翻译成"看起来合法"的
   Harness 事件：能如实填的写进 `payloadDraft`，只有存储/导入方才能签发的字段列进
   `mint`，必需但填不上（填了就是编）的列进 `missing` 并把整条标成 `blocked`。
2. **重复运行逐字节相同。** 束里没有 `now()`：`generatedAt` 取源文件最大 mtime，
   `bundleId` 由源树与记录摘要算出。同一份源跑两次 → 同一份字节 → 第二次一个字节
   都不写（`changed=False`）。
3. **坏输入不消失。** 读不懂/版本不认识/超限/身份不符的文件进 `rejects.ndjson`，
   原始字节仍以 blob 形式进束（`rawRef`），源文件原地不动。束里没有 manifest 就等于
   没迁移过（manifest 最后落盘）。

束的形状：

```text
<bundle>/
  manifest.json        # 机器可读：计数 / 摘要 / 映射 / 导入契约 / 回滚
  records.ndjson       # 一行一条：session / message / journal_turn / job
  rejects.ndjson       # 一行一条：读不懂的输入（源文件仍在原地）
  blobs/sha256/<hex>   # 内容寻址：源文件原始字节 + 正文/提示词/摘要正文
```

回滚 = **不启用这份束**：旧数据一个字节都没动过，删掉束目录即回到迁移前的状态。

**`manifest.json` 的形状有契约，而且只有一份。** 真源是 Harness 仓库的
`contracts/import-bundle.schema.json`（`cargo run -p xtask -- generate` 从
`crates/pet-types/src/contracts/import_bundle.rs` 生成，导入方把同一份编译进二进制）；
产品侧那份是它的逐字节副本，住在 `pet/assistant/harness_contracts/`
（`scripts/build_harness_bundle.py contracts --write` 生成，三端构建的 `stage` 核对漂移）。
`verify()` 因此**先校验形状、再核对字节**：契约要字符串数组的成员被写成对象、manifest 多
一个成员，都要在 Python 这一步红，而不是等用户在 Rust 侧看到 `manifest_schema_invalid`
（2026-11 的真实缺陷形态）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import import_bundle_schema
from . import jobs as jobs_mod
from . import turn_journal as journal_mod
from .namespace import ASSISTANT_NAMESPACE, ROLE_ASSISTANT, ROLE_USER

# ---------------------------------------------------------------- 束格式
#: 束格式名与版本（manifest 的 `format` / `formatVersion`；导入方必须逐字校验）。
BUNDLE_FORMAT = "dsh-legacy-assistant-migration-bundle"
BUNDLE_VERSION = 1
#: 字段映射表版本：映射规则变了就换一个（导入方据此拒绝旧束）。
MAPPING_VERSION = "dsh-4.5-legacy-v1"

MANIFEST_NAME = "manifest.json"
RECORDS_NAME = "records.ndjson"
REJECTS_NAME = "rejects.ndjson"
BLOBS_DIR_NAME = "blobs"
#: 算法子目录：与 `blobId = blob:sha256:<hex>` 一一对应（导入方不必猜布局）。
BLOB_ALGO_DIR = "sha256"

# ---------------------------------------------------------------- 域与记录种类
DOMAIN_SESSION = "session"
DOMAIN_JOURNAL = "journal"
DOMAIN_JOB = "job"
DOMAINS = (DOMAIN_SESSION, DOMAIN_JOURNAL, DOMAIN_JOB)

KIND_SESSION = "session"
KIND_MESSAGE = "message"
KIND_JOURNAL_TURN = "journal_turn"
KIND_JOB = "job"

# ---------------------------------------------------------------- wire 意图状态
#: 契约必需字段全都能如实填，只剩"存储/导入方按定义签发"的那些 → 可导入。
WIRE_MINT = "mint"
#: 至少有一个契约必需字段填不上 → 不许当事件导入（事实仍完整保留）。
WIRE_BLOCKED = "blocked"

#: 只有 Harness 自己（存储事务 / 连接层）才有的身份与封套字段。
MINT_ENVELOPE = ("eventId", "sequence", "watermark", "identity.instanceId",
                 "identity.instanceEpoch")
#: 时间戳缺失时由导入方在自己的 durable 事务里签发。
MINT_RECORDED_AT = "recordedAt"

# ---------------------------------------------------------------- 身份常量
#: 与 `pet/harness_client` 的既有口径一致（一个 Harness 服务就是一个 profile）。
PROFILE_ID = "profile:local"
BACKEND_ID = "backend:local-harness"
#: 4.5 没有分支概念：所有旧事实都落在主干上，**不**编造分支。
BRANCH_ID = "branch:main"

# ---------------------------------------------------------------- 消息角色
#: 会话文件里的 `ChatMessage.role`。消息角色跟**存储命名空间**是不同概念，但两者
#: 都只许写一处：真源在 `namespace.py`（本包唯一的 Qt-free 常量模块，`cards.py`
#: 也从它取）。这里**不再自己拼字符串**——2026-11-10 R2-Final 收尾把最后一份伪装
#: 去掉了，`tests/test_harness_migration.py` 仍把本模块的常量与 `cards.ROLE_*` 钉死。

SESSION_ID_PREFIX = "session:"
TURN_ID_PREFIX = "turn:"
JOB_ID_PREFIX = "job:"
SUBMISSION_ID_PREFIX = "submission:"
DELIVERY_ID_PREFIX = "delivery:"
OPERATION_ID_PREFIX = "operation:"
REQUEST_ID_PREFIX = "request:"

# ---------------------------------------------------------------- 拒绝码（闭集）
REJECT_UNREADABLE = "unreadable"
REJECT_CORRUPT = "corrupt_json"
REJECT_NOT_OBJECT = "not_an_object"
REJECT_UNSUPPORTED = "unsupported_version"
REJECT_OVERSIZE = "oversize"
REJECT_INVALID_NAME = "invalid_name"
REJECT_IDENTITY_MISMATCH = "identity_mismatch"
REJECT_INVALID_SHAPE = "invalid_shape"
REJECT_INVALID_ROW = "invalid_row"
REJECT_CODES = frozenset({
    REJECT_UNREADABLE, REJECT_CORRUPT, REJECT_NOT_OBJECT, REJECT_UNSUPPORTED,
    REJECT_OVERSIZE, REJECT_INVALID_NAME, REJECT_IDENTITY_MISMATCH,
    REJECT_INVALID_SHAPE, REJECT_INVALID_ROW,
})

# ---------------------------------------------------------------- 源布局
#: 会话/回合文件名（= id）的形状，与 `turn_journal` / `jobs` 同一口径。
_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: Harness namespaced id 的 opaque 段允许的字符（`identity.schema.json`）。
_NAMESPACED_OPAQUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")
#: 原因码形状（`events.schema.json::reasonCode.code`）。
_REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{2,95}$")
#: 会话列表侧车后缀（派生缓存，不迁移）。
_META_SUFFIX = ".meta"
#: 命名空间根下**已知**的条目（用于"未知条目显式报告"，不是白名单拦截）。
_KNOWN_ROOT_ENTRIES = frozenset({
    "journal", "jobs", "drafts", "attachments", "supplements", "work", "plan",
    "usage", "rewind", "memory.json", ".dream",
})
#: 命名空间根下**本批迁移**的条目 → 所属域（导入方不必再猜哪个目录进了束）。
_MIGRATED_ENTRIES = {"journal": DOMAIN_JOURNAL, "jobs": DOMAIN_JOB}
#: 命名空间根下已知但本批**不迁移**的条目 → 理由（导入方与用户都看得见）。
_NOT_MIGRATED = {
    "drafts": "draft_of_unsent_input_not_history",
    "attachments": "attachment_snapshots_are_referenced_by_messages_only",
    "supplements": "steering_bodies_belong_to_a_separate_domain",
    "work": "work_record_is_a_derived_summary",
    "plan": "plan_state_is_a_derived_summary",
    "usage": "usage_counters_are_local_statistics",
    "rewind": "rewind_snapshots_are_turn_scoped_file_copies",
    ".dream": "dream_sidecar_is_a_derived_artifact",
    "memory.json": "memory_domain_not_in_this_batch",
}

# ---------------------------------------------------------------- 已知字段集
_KNOWN_SESSION_KEYS = frozenset({
    "session_id", "character_id", "provider_id", "system_prompt", "created_at",
    "updated_at", "title", "custom_title", "pinned", "messages", "summary", "roleplay",
})
_KNOWN_MESSAGE_KEYS = frozenset({
    "role", "content", "created_at", "message_id", "reasoning", "activity",
})
_KNOWN_SUMMARY_KEYS = frozenset({
    "text", "covered", "updated_at", "scene_rev", "scene_anchor",
})
_KNOWN_JOURNAL_KEYS = frozenset({
    "version", "session_id", "turn_id", "character_id", "workspace_id", "created_at",
    "updated_at", "omitted_events", "compacted_events", "write_failures",
    "checkpoint", "events",
})
_KNOWN_CHECKPOINT_KEYS = frozenset({
    "started", "phase", "generation_terminal", "generation_code", "terminal",
    "terminal_code", "cancel_requested", "model_calls", "tool_calls", "open_calls",
    "completed_tools", "failed_tools", "steering_offered", "steering_injected",
    "recovery_prepared", "recovery_id", "new_turn_id", "recovery_action", "degraded",
    "write_failures", "incomplete", "omitted_events", "compacted_events",
    "omitted_calls", "omitted_open_calls", "delivery_committed", "delivery_message_id",
    "workspace_id", "request_round", "request_provider", "request_model",
    "request_messages", "request_chars",
})
_KNOWN_EVENT_KEYS = frozenset({
    "kind", "phase", "state", "code", "provider", "model", "round", "messages",
    "chars", "source", "at", "call_id", "invocation_id", "provider_call_id", "tool",
    "ok", "message_id", "outcome", "action", "recovery_id", "new_turn_id",
    "operation_id",
})
_KNOWN_JOB_KEYS = frozenset({
    "id", "owner", "turn_id", "kind", "title", "status", "progress", "note",
    "summary", "error", "cancel_reason", "created", "started", "ended",
})
_KNOWN_JOBS_FILE_KEYS = frozenset({"version", "session", "jobs"})

# ---------------------------------------------------------------- 不映射的旧事实
#: 旧事件 → 为什么在 Harness 事件闭集里没有位置（"保留 + 显式报告"，不猜）。
UNMAPPED_REASONS = {
    "turn_started": "harness_has_no_turn_started_event",
    "model_call": "harness_has_no_per_request_event",
    "cancel_requested": "cancel_is_an_rpc_receipt_not_a_durable_event",
    "generation_terminal": "generation_end_is_not_a_delivery_event",
    "turn_terminal": "turn_terminal_is_derived_from_the_fold_not_from_the_event",
    "delivery_committed": "delivery_is_carried_by_the_message_record",
    "recovery_prepared": "legacy_only_recovery_protocol",
    "recovery_action": "legacy_only_recovery_protocol",
    "journal_degraded": "legacy_write_failure_self_report",
    "unknown_kind": "unknown_legacy_event_kind",
}
UNMAPPED_TOOL_CALL = "legacy_journal_never_records_arguments_effect_or_target"
UNMAPPED_STEERING = "steering_body_not_recorded_in_journal"
UNMAPPED_JOB = "legacy_job_is_a_local_notification_record"
UNMAPPED_SESSION_META = "harness_has_no_session_metadata_event"
UNMAPPED_COMPLETED = "completed_without_verification_evidence"
UNMAPPED_ABANDONED = "legacy_outcome_abandoned_has_no_harness_state"
UNMAPPED_NO_DELIVERY = "legacy_turn_never_confirmed_delivery"


class MigrationError(RuntimeError):
    """本模块自己的错误（调用错误或输出目录不安全），带闭集 code。"""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = str(code)
        self.detail = str(detail)
        super().__init__(f"{self.code}: {self.detail}" if self.detail else self.code)


# ---------------------------------------------------------------- 规范 JSON / 摘要
def _canonical_bytes(value) -> bytes:
    """G1-1 口径的规范 JSON：键排序、无多余空白、UTF-8、不转义非 ASCII。"""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest_bytes(data: bytes) -> str:
    return f"sha256:{_sha256_hex(data)}"


def _digest_value(value) -> str:
    return _digest_bytes(_canonical_bytes(value))


def _line_bytes(value) -> bytes:
    """NDJSON 一行的字节（规范 JSON + 换行）。"""
    return _canonical_bytes(value) + b"\n"


def _blob_ref(hex_text: str, total_bytes: int) -> dict:
    return {
        "blobId": f"blob:sha256:{hex_text}",
        "digest": f"sha256:{hex_text}",
        "totalBytes": int(total_bytes),
        "durability": "fsynced",
    }


def _short_id(prefix: str, *parts) -> str:
    """由旧 id 派生的稳定 Harness id（同输入永远同输出）。"""
    material = "\x00".join(str(part) for part in parts).encode("utf-8")
    return f"{prefix}legacy-{_sha256_hex(material)[:24]}"


# ---------------------------------------------------------------- 时间
def _iso_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z")


def _iso_utc(value) -> tuple:
    """→ ``(归一化 UTC ISO | None, 来源)``。

    只有**能证明时区**的值才归一化：没有偏移量的 naive 时间戳一律 ``None``——猜一个
    时区就是把"用户本机时钟"写成"事实"。jobs 的浮点 epoch 是 UTC 秒，可证明。
    """
    if isinstance(value, bool):
        return None, "unusable"
    if isinstance(value, (int, float)):
        try:
            moment = datetime.fromtimestamp(float(value), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None, "unusable_epoch"
        return _iso_text(moment), "legacy_epoch_seconds"
    text = str(value or "").strip()
    if not text:
        return None, "absent"
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, "unparseable"
    if moment.tzinfo is None:
        return None, "naive_without_offset"
    return _iso_text(moment), "legacy_iso_with_offset"


# ---------------------------------------------------------------- ID 映射
def _namespaced(prefix: str, legacy_id) -> tuple:
    """旧 id → Harness namespaced id。→ ``(harness_id | None, 是否改写过)``。

    旧 id 的形状是 ``[A-Za-z0-9_-]{1,64}``；namespaced id 的 opaque 段不含下划线。
    合规的直接拼接（人可读、可逆），不合规的做确定性转义并附内容摘要前缀，
    保证同一个旧 id 永远得到同一个 Harness id（幂等的前提）。
    """
    text = str(legacy_id or "")
    if not text:
        return None, False
    if _NAMESPACED_OPAQUE_RE.match(text):
        return f"{prefix}{text}", False
    escaped = re.sub(r"[^A-Za-z0-9._~-]", "-", text)[:200]
    escaped = re.sub(r"^[^A-Za-z0-9]+", "", escaped) or "x"
    return f"{prefix}{escaped}-{_sha256_hex(text.encode())[:12]}", True


# ---------------------------------------------------------------- blob 写入
class _Blobs:
    """内容寻址 blob 目录。已存在且字节一致 → 跳过；字节不一致 → 拒绝覆盖。"""

    def __init__(self, root: Path, *, dry_run: bool) -> None:
        self.root = root
        self.dry_run = bool(dry_run)
        self.refs: dict = {}
        self.bytes = 0

    def put(self, data: bytes) -> dict:
        hex_text = _sha256_hex(data)
        ref = _blob_ref(hex_text, len(data))
        if hex_text in self.refs:
            return ref
        self.refs[hex_text] = len(data)
        self.bytes += len(data)
        if self.dry_run:
            return ref
        path = self.root / hex_text
        if path.exists():
            if path.stat().st_size != len(data) or _sha256_hex(path.read_bytes()) != hex_text:
                raise MigrationError(
                    "blob_conflict", f"已有 blob 与本次内容不一致，拒绝覆盖：{hex_text}")
            return ref
        _write_atomic(path, data, fsync=True)
        return ref

    def put_text(self, text: str) -> dict:
        return self.put(str(text).encode("utf-8"))


def _write_atomic(path: Path, data: bytes, *, fsync: bool = False) -> None:
    """临时文件 + ``os.replace``：读侧永远看不到半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            if fsync:
                os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- 源扫描
@dataclass(frozen=True)
class _Entry:
    path: Path
    rel: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class _Inventory:
    root: Path
    sessions: tuple = ()
    sidecars: tuple = ()
    journals: tuple = ()
    journal_derived: tuple = ()
    jobs: tuple = ()
    known_not_migrated: tuple = ()
    unknown_entries: tuple = ()

    @property
    def files(self) -> tuple:
        return tuple(
            item for group in (self.sessions, self.sidecars, self.journals,
                               self.journal_derived, self.jobs)
            for item in group)


def _entry(path: Path, root: Path) -> _Entry:
    info = path.stat()
    return _Entry(path, path.relative_to(root).as_posix(), info.st_size, info.st_mtime_ns)


def _scan(root: Path) -> _Inventory:
    """枚举命名空间根：**只读** list/stat，不跟随目录进未知位置，不打开文件。"""
    if not root.is_dir():
        raise MigrationError("source_missing", f"源目录不存在或不是目录：{root}")
    if root.name != ASSISTANT_NAMESPACE:
        raise MigrationError(
            "source_not_namespace",
            f"源目录不是助手命名空间目录（期望名为 {ASSISTANT_NAMESPACE}）：{root.name}")
    sessions: list = []
    sidecars: list = []
    journals: list = []
    journal_derived: list = []
    job_files: list = []
    known: list = []
    unknown: list = []

    for item in sorted(root.iterdir(), key=lambda p: p.name):
        name = item.name
        if item.is_dir():
            if name in _KNOWN_ROOT_ENTRIES:
                known.append((name, item))
            else:
                unknown.append(item)
            continue
        if name.endswith(_META_SUFFIX) and _SESSION_NAME_RE.match(name[: -len(_META_SUFFIX)]):
            sidecars.append(_entry(item, root))
            continue
        if name == "memory.json":
            known.append((name, item))
            continue
        if name.endswith(".json") and _SESSION_NAME_RE.match(name[: -len(".json")]):
            sessions.append(_entry(item, root))
            continue
        unknown.append(item)

    journal_root = root / journal_mod.JOURNAL_DIR_NAME
    if journal_root.is_dir():
        for session_dir in sorted(journal_root.iterdir(), key=lambda p: p.name):
            if not session_dir.is_dir():
                unknown.append(session_dir)
                continue
            for item in sorted(session_dir.iterdir(), key=lambda p: p.name):
                if item.is_dir():
                    unknown.append(item)
                elif item.name.endswith(".json") and not item.name.startswith("."):
                    journals.append(_entry(item, root))
                else:
                    # `.index.json` / `.scan-cursor` / `*.recovery`：派生或旁路状态。
                    journal_derived.append(_entry(item, root))

    jobs_root = root / jobs_mod.JOBS_DIR_NAME
    if jobs_root.is_dir():
        for item in sorted(jobs_root.iterdir(), key=lambda p: p.name):
            if item.is_file() and item.name.endswith(".json"):
                job_files.append(_entry(item, root))
            else:
                unknown.append(item)

    return _Inventory(
        root=root,
        sessions=tuple(sessions),
        sidecars=tuple(sidecars),
        journals=tuple(journals),
        journal_derived=tuple(journal_derived),
        jobs=tuple(job_files),
        known_not_migrated=tuple(
            {"path": name, "kind": "dir" if path.is_dir() else "file",
             "reason": (f"migrated:{_MIGRATED_ENTRIES[name]}"
                        if name in _MIGRATED_ENTRIES
                        else _NOT_MIGRATED.get(name, "not_in_this_batch"))}
            for name, path in known),
        unknown_entries=tuple(
            {"path": path.name, "kind": "dir" if path.is_dir() else "file",
             "bytes": 0 if path.is_dir() else path.stat().st_size}
            for path in unknown),
    )


# ---------------------------------------------------------------- journal 折叠
@dataclass(frozen=True)
class _ConfigShim:
    """只带 `dir` / `instance_id` 两个属性的配置替身（`load_turn` 只用这两个）。"""

    dir: str
    instance_id: str = ""


def _journal_shim(root: Path) -> tuple:
    """→ ``(shim | None, 不可用原因)``。

    `turn_journal.journal_dir` 是公开函数，用它**反向验证**替身能不能把同一棵树算
    回来：算不回来就不调 `load_turn`（宁可没有折叠，也不读错文件）。
    """
    sessions_dir = root.parent
    if sessions_dir.name == "sessions":
        instance = ""
    elif sessions_dir.name.startswith("sessions-"):
        instance = sessions_dir.name[len("sessions-"):]
    else:
        return None, "source_root_not_inside_a_sessions_tree"
    shim = _ConfigShim(str(sessions_dir.parent), instance)
    probe = "probe0"
    try:
        resolved = journal_mod.journal_dir(shim, probe)
    except Exception:  # noqa: BLE001 - 替身不被接受就是没有折叠，绝不猜
        return None, "journal_dir_unavailable"
    if resolved != root / journal_mod.JOURNAL_DIR_NAME / probe:
        return None, "instance_suffix_not_reproducible"
    return shim, ""


def _fold_dict(folded) -> dict:
    """把 TurnFold 收成一份可落盘的摘要（只取事实，不重算判据）。"""
    if folded is None:
        return {}
    return {
        "readState": folded.read_state,
        "readCode": folded.read_code,
        "started": bool(folded.started),
        "phase": str(folded.phase),
        "generationTerminal": str(folded.generation_terminal),
        "generationCode": str(folded.generation_code),
        "terminal": str(folded.terminal),
        "terminalCode": str(folded.terminal_code),
        "cancelRequested": bool(folded.cancel_requested),
        "stoppedByUser": bool(folded.stopped_by_user),
        "modelCalls": [list(item) for item in folded.model_calls],
        "toolCalls": [dict(item) for item in folded.tool_calls],
        "openCalls": list(folded.open_calls),
        "completedTools": int(folded.completed_tools),
        "failedTools": int(folded.failed_tools),
        "steeringOffered": list(folded.steering_offered),
        "steeringInjected": list(folded.steering_injected),
        "recoveryPrepared": str(folded.recovery_prepared),
        "recoveryId": str(folded.recovery_id),
        "recoveryAction": str(folded.recovery_action),
        "degraded": bool(folded.degraded),
        "writeFailures": int(folded.write_failures),
        "incomplete": bool(folded.incomplete),
        "coverageIncomplete": bool(folded.coverage_incomplete),
        "omittedEvents": int(folded.omitted_events),
        "compactedEvents": int(folded.compacted_events),
        "omittedOpenCalls": int(folded.omitted_open_calls),
        "deliveryCommitted": bool(folded.delivery_committed),
        "deliveryMessageId": str(folded.delivery_message_id),
        "needsRecovery": bool(folded.needs_recovery),
        "workspaceChanged": bool(folded.workspace_changed),
        "requestRound": int(folded.request_round),
        "requestProvider": str(folded.request_provider),
        "requestModel": str(folded.request_model),
        "requestMessages": int(folded.request_messages),
        "requestChars": int(folded.request_chars),
    }


# ---------------------------------------------------------------- wire 意图
def _wire(category: str, payload: dict, *, missing=(), unfilled=(), reason="",
          mint=(), legacy=None) -> dict:
    """一条 Harness 事件意图：能填的填，填不了的说清楚缺什么。

    `missing` = 契约**必需**但填不上（填了就是编）→ 整条 `blocked`；
    `unfilled` = 可选、但我们确实没有的事实（只作提示，不降级）。
    """
    gaps = list(missing)
    item = {
        "category": category,
        "status": WIRE_BLOCKED if gaps else WIRE_MINT,
        "payloadDraft": payload,
        "mint": list(MINT_ENVELOPE) + list(mint),
        "missing": gaps,
    }
    if unfilled:
        item["unfilled"] = list(unfilled)
    if reason:
        item["reason"] = reason
    if legacy:
        item["legacy"] = legacy
    return item


def _reason_codes(codes) -> list:
    out = []
    for raw in codes:
        text = str(raw or "").strip()
        if not text:
            continue
        if not _REASON_CODE_RE.match(text):
            text = re.sub(r"[^a-z0-9_]", "_", text.lower()).strip("_") or "legacy_code"
            if not text[0].isalpha():
                text = "legacy_" + text
            text = text[:96]
        out.append({"code": text})
    return out


def _submission_id(session_harness_id: str, message_id: str) -> str:
    """稳定提交号：同一个旧消息重跑得到同一个值（幂等键）。"""
    return _short_id(SUBMISSION_ID_PREFIX, session_harness_id, message_id)


# ---------------------------------------------------------------- 记录构造
def _reject_record(domain: str, entry: _Entry, reason: str, detail: str,
                   *, raw_ref=None, extra=None) -> dict:
    body = {
        "kind": "reject",
        "recordId": f"legacy-reject:{domain}:{_sha256_hex(entry.rel.encode())[:16]}",
        "domain": domain,
        "reason": reason if reason in REJECT_CODES else REJECT_INVALID_SHAPE,
        "detail": str(detail),
        "file": entry.rel,
        "bytes": int(entry.size),
        "preservedInSource": True,
    }
    if raw_ref:
        body["rawRef"] = raw_ref
    if extra:
        body.update(extra)
    return body


def _unknown_keys(mapping, known) -> list:
    if not isinstance(mapping, dict):
        return []
    return sorted(str(key) for key in mapping if key not in known)


class _Builder:
    """一次迁移的构造器：累积记录/拒绝/未知项，产出**确定性**字节。"""

    def __init__(self, source_root: Path, *, profile_id: str,
                 backend_id: str, branch_id: str, blobs: _Blobs) -> None:
        self.root = source_root
        self.profile_id = profile_id
        self.backend_id = backend_id
        self.branch_id = branch_id
        self.blobs = blobs
        self.records: list = []
        self.rejects: list = []
        self.unknowns: list = []
        self.renamed: list = []
        self.counts = {
            DOMAIN_SESSION: {"files": 0, "imported": 0, "rejected": 0, "messages": 0},
            DOMAIN_JOURNAL: {"turns": 0, "imported": 0, "rejected": 0, "events": 0,
                             "foldUnavailable": 0},
            DOMAIN_JOB: {"files": 0, "imported": 0, "rejected": 0, "rows": 0,
                         "rowsSkipped": 0},
            "wire": {WIRE_MINT: 0, WIRE_BLOCKED: 0},
            "unmappedFacts": 0,
        }
        #: 会话 id → `{message_id: recordId}`（供 journal 关联交付确认）。
        self.messages: dict = {}
        #: 会话 id → 会话记录 id（journal / job 关联用）。
        self.session_records: dict = {}

    # ------------------------------------------------------------ 公共小件
    def _identity(self, session_id: str, turn_id: str = "") -> dict:
        harness_session, renamed = _namespaced(SESSION_ID_PREFIX, session_id)
        self._note_rename(SESSION_ID_PREFIX, session_id, harness_session, renamed)
        identity = {
            "profileId": self.profile_id,
            "backendId": self.backend_id,
            "sessionId": harness_session,
            "branchId": self.branch_id,
        }
        if turn_id:
            harness_turn, turn_renamed = _namespaced(TURN_ID_PREFIX, turn_id)
            self._note_rename(TURN_ID_PREFIX, turn_id, harness_turn, turn_renamed)
            identity["turnId"] = harness_turn
        return identity

    def _note_rename(self, prefix: str, legacy, harness, renamed: bool) -> None:
        if renamed:
            self.renamed.append({"prefix": prefix, "legacy": str(legacy),
                                 "harness": str(harness)})

    def _add_wire(self, items: list, item: dict) -> None:
        items.append(item)
        self.counts["wire"][item["status"]] += 1

    def _add_unmapped(self, items: list, legacy_order, kind: str, reason: str,
                      extra: dict | None = None) -> None:
        """记一条"在 Harness 事件闭集里没有位置"的旧事实。

        `origin` 区分两种来源：`event`（旧流水里的一条事件，`legacyOrder` 是它的
        下标）与 `derived`（从折叠派生出来的结论，例如终态无法断言），后者
        `legacyOrder` 为 None。
        """
        row = {"legacyOrder": legacy_order, "kind": str(kind), "reason": reason,
               "origin": "event" if legacy_order is not None else "derived"}
        if extra:
            row.update(extra)
        items.append(row)
        self.counts["unmappedFacts"] += 1

    def record(self, body: dict) -> dict:
        """补上自摘要后入列（摘要覆盖除 `digest` 之外的全部字段）。"""
        row = dict(body)
        row["digest"] = _digest_value(body)
        self.records.append(row)
        return row

    # ------------------------------------------------------------ 会话域
    def session_domain(self, inventory: _Inventory) -> None:
        for entry in inventory.sessions:
            self.counts[DOMAIN_SESSION]["files"] += 1
            self._one_session(entry)

    def _one_session(self, entry: _Entry) -> None:
        session_id = entry.path.name[: -len(".json")]
        raw = self._read(entry, DOMAIN_SESSION)
        if raw is None:
            return
        data, raw_ref = raw
        if not isinstance(data, dict):
            self._reject(entry, DOMAIN_SESSION, data, raw_ref, REJECT_NOT_OBJECT,
                         "会话文件内容不是一个对象")
            return
        owner = str(data.get("session_id") or "")
        if owner != session_id:
            self._reject(entry, DOMAIN_SESSION, data, raw_ref, REJECT_IDENTITY_MISMATCH,
                         f"文件记的会话是 {owner!r}，与文件名 {session_id!r} 不符")
            return
        messages = data.get("messages")
        if not isinstance(messages, list):
            self._reject(entry, DOMAIN_SESSION, data, raw_ref, REJECT_INVALID_SHAPE,
                         "messages 不是列表")
            return

        identity = self._identity(session_id)
        provider_id = str(data.get("provider_id") or "")
        created, created_src = _iso_utc(data.get("created_at"))
        updated, updated_src = _iso_utc(data.get("updated_at"))
        prompt = str(data.get("system_prompt") or "")
        summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
        roleplay = data.get("roleplay") if isinstance(data.get("roleplay"), dict) else {}
        summary_text = str(summary.get("text") or "") if summary else ""
        covered = summary.get("covered") if isinstance(summary, dict) else None
        unknown = _unknown_keys(data, _KNOWN_SESSION_KEYS)
        if summary:
            unknown += [f"summary.{key}"
                        for key in _unknown_keys(summary, _KNOWN_SUMMARY_KEYS)]
        if unknown:
            self.unknowns.append({
                "domain": DOMAIN_SESSION, "file": entry.rel, "where": "top_level",
                "keys": unknown, "disposition": "preserved_in_raw_blob",
            })

        unmapped: list = []
        self._add_unmapped(unmapped, None, "session_metadata", UNMAPPED_SESSION_META)
        record = self.record({
            "kind": KIND_SESSION,
            "recordId": f"legacy-session:{session_id}",
            "identity": identity,
            "legacy": {
                "sessionId": session_id,
                "characterId": str(data.get("character_id") or ""),
                "providerId": provider_id,
                "title": str(data.get("title") or data.get("custom_title") or ""),
                "pinned": bool(data.get("pinned")),
                "createdRaw": str(data.get("created_at") or ""),
                "updatedRaw": str(data.get("updated_at") or ""),
                "messageCount": len(messages),
            },
            "createdAt": created,
            "updatedAt": updated,
            "timestampSource": {"createdAt": created_src, "updatedAt": updated_src},
            "providerId": provider_id,
            "systemPrompt": ({
                "chars": len(prompt),
                "digest": _digest_value(prompt),
                "blob": self.blobs.put_text(prompt),
            } if prompt else None),
            "summary": ({
                "present": True,
                "covered": len(covered) if isinstance(covered, list) else 0,
                "updatedAt": _iso_utc(summary.get("updated_at"))[0],
                "textChars": len(summary_text),
                "textBlob": self.blobs.put_text(summary_text) if summary_text else None,
            } if summary else {"present": False}),
            "roleplay": ({"present": True, "keys": sorted(roleplay)}
                         if roleplay else {"present": False}),
            "unknownKeys": [key for key in unknown if not key.startswith("summary.")],
            "source": self._source(entry, raw_ref),
            "wire": [],
            "unmapped": unmapped,
        })
        self.counts[DOMAIN_SESSION]["imported"] += 1
        self.session_records[session_id] = record["recordId"]
        self.messages[session_id] = {}

        for index, raw_message in enumerate(messages):
            self._one_message(entry, session_id, identity, index, raw_message,
                              provider_id=provider_id, raw_ref=raw_ref)

    def _one_message(self, entry: _Entry, session_id: str, identity: dict, index: int,
                     raw_message, *, provider_id: str, raw_ref: dict) -> None:
        if not isinstance(raw_message, dict):
            self.rejects.append({
                "kind": "reject", "domain": DOMAIN_SESSION,
                "recordId": f"legacy-reject:message:{session_id}:{index}",
                "reason": REJECT_INVALID_SHAPE, "detail": "message 不是对象",
                "file": entry.rel, "row": index, "rawRef": raw_ref,
                "preservedInSource": True,
            })
            return
        role = str(raw_message.get("role") or "")
        content = raw_message.get("content")
        if isinstance(content, str):
            payload_bytes = content.encode("utf-8")
            content_kind = "text"
        else:
            payload_bytes = _canonical_bytes(content)
            content_kind = "non_text"
        content_ref = self.blobs.put(payload_bytes)
        message_id = str(raw_message.get("message_id") or "")
        created, created_src = _iso_utc(raw_message.get("created_at"))
        unknown = _unknown_keys(raw_message, _KNOWN_MESSAGE_KEYS)
        if unknown:
            self.unknowns.append({
                "domain": DOMAIN_SESSION, "file": entry.rel,
                "where": f"messages[{index}]", "keys": unknown,
                "disposition": "preserved_in_raw_blob",
            })
        reasoning = str(raw_message.get("reasoning") or "")
        activity = raw_message.get("activity")
        activity = [str(item) for item in activity] if isinstance(activity, list) else []
        stamp_mint = [MINT_RECORDED_AT] if created is None else []

        wire: list = []
        unmapped: list = []
        if role == ROLE_USER:
            self._add_wire(wire, _wire(
                "user_intent",
                {
                    "submissionId": _submission_id(
                        identity["sessionId"], message_id or f"message{index}"),
                    "intentKind": "user_message",
                    "sourceKind": "ui",
                    "payloadDigest": _digest_value({
                        "canonicalization": "g1-cjson-v1",
                        "contentDigest": content_ref["digest"],
                        "legacyMessageId": message_id,
                        "role": role,
                    }),
                    "canonicalizationVersion": "g1-cjson-v1",
                    "contentRef": content_ref,
                },
                missing=["payload.acceptanceReceiptRef"],
                reason="legacy_message_was_never_accepted_by_harness",
                mint=stamp_mint,
                legacy={"messageId": message_id},
            ))
        elif role == ROLE_ASSISTANT:
            # 交付 = 旧版把这条回复写进了会话（持久成功）。没有验证证据 ⇒ partial。
            self._add_wire(wire, _wire(
                "delivery",
                {
                    "deliveryId": _short_id(DELIVERY_ID_PREFIX, session_id, message_id),
                    "contentRef": content_ref,
                    "contentDigest": content_ref["digest"],
                    "partial": True,
                },
                mint=stamp_mint,
                legacy={"messageId": message_id},
            ))
            # 权威正文事件缺 modelId（旧会话不记每条消息的模型）⇒ 不许伪造。
            # 正文**不在记录里重复一遍**：`contentRef` 指向的那个 blob 就是权威字节
            # （记录里再抄一份只会让束大一倍，而且两份可能漂移）。
            block = {"kind": "text", "text": "", "contentRef": content_ref}
            missing = ["payload.modelId"] + ([] if provider_id else ["payload.providerId"])
            self._add_wire(wire, _wire(
                "model_message",
                {
                    "requestId": _short_id(REQUEST_ID_PREFIX, session_id, message_id),
                    "providerId": provider_id,
                    "modelId": "",
                    "blocks": [block],
                },
                missing=missing,
                reason="legacy_session_records_no_model_id",
                mint=stamp_mint,
                legacy={"messageId": message_id},
            ))
        else:
            self._add_unmapped(unmapped, index, f"role:{role or 'unknown'}",
                               "legacy_message_role_has_no_harness_event")

        record = self.record({
            "kind": KIND_MESSAGE,
            "recordId": f"legacy-message:{session_id}:{index}",
            "sessionRecordId": self.session_records.get(session_id, ""),
            "identity": identity,
            "index": index,
            "role": role,
            "legacy": {
                "sessionId": session_id,
                "messageId": message_id,
                "createdRaw": str(raw_message.get("created_at") or ""),
                "contentKind": content_kind,
                "reasoningChars": len(reasoning),
                "activity": activity,
            },
            "createdAt": created,
            "timestampSource": created_src,
            "contentRef": content_ref,
            "contentDigest": content_ref["digest"],
            "contentChars": len(content) if isinstance(content, str) else 0,
            "reasoningRef": self.blobs.put_text(reasoning) if reasoning else None,
            # 消息没有自己的文件：指向**会话文件**里那个位置（正文在 blob 里）。
            "source": {
                "file": entry.rel,
                "digest": raw_ref["digest"],
                "pointer": f"messages[{index}]",
                "readOnly": True,
            },
            "unknownKeys": unknown,
            "wire": wire,
            "unmapped": unmapped,
        })
        self.counts[DOMAIN_SESSION]["messages"] += 1
        if message_id and message_id not in self.messages.setdefault(session_id, {}):
            self.messages[session_id][message_id] = record["recordId"]

    # ------------------------------------------------------------ journal 域
    def journal_domain(self, inventory: _Inventory, shim, shim_reason: str) -> None:
        for entry in inventory.journals:
            self.counts[DOMAIN_JOURNAL]["turns"] += 1
            self._one_turn(entry, shim, shim_reason)

    def _one_turn(self, entry: _Entry, shim, shim_reason: str) -> None:
        session_id = entry.path.parent.name
        turn_id = entry.path.name[: -len(".json")]
        if not _SESSION_NAME_RE.match(session_id):
            self._simple_reject(entry, DOMAIN_JOURNAL, REJECT_INVALID_NAME,
                                f"会话目录名不合法：{session_id!r}")
            return
        if not _SESSION_NAME_RE.match(turn_id):
            self._simple_reject(entry, DOMAIN_JOURNAL, REJECT_INVALID_NAME,
                                f"回合文件名不合法：{turn_id!r}")
            return
        raw = self._read(entry, DOMAIN_JOURNAL, limit=journal_mod.MAX_FILE_BYTES)
        if raw is None:
            return
        data, raw_ref = raw
        if not isinstance(data, dict):
            self._reject(entry, DOMAIN_JOURNAL, data, raw_ref, REJECT_NOT_OBJECT,
                         "回合流水内容不是一个对象")
            return
        version = data.get("version")
        if version not in (journal_mod.LEGACY_VERSION, journal_mod.VERSION):
            self._reject(entry, DOMAIN_JOURNAL, data, raw_ref, REJECT_UNSUPPORTED,
                         f"流水版本 {version!r} 不认识")
            return
        if str(data.get("session_id") or "") != session_id:
            self._reject(entry, DOMAIN_JOURNAL, data, raw_ref, REJECT_IDENTITY_MISMATCH,
                         "流水记的会话与所在目录不符")
            return
        if str(data.get("turn_id") or "") != turn_id:
            self._reject(entry, DOMAIN_JOURNAL, data, raw_ref, REJECT_IDENTITY_MISMATCH,
                         "流水记的回合与文件名不符")
            return
        events = data.get("events")
        if not isinstance(events, list):
            self._reject(entry, DOMAIN_JOURNAL, data, raw_ref, REJECT_INVALID_SHAPE,
                         "events 不是列表")
            return

        folded = None
        fold_reason = ""
        if shim is None:
            fold_reason = shim_reason
        else:
            try:
                folded = journal_mod.load_turn(shim, session_id, turn_id)
            except Exception:  # noqa: BLE001 - 折叠不可用 ≠ 事实不可保留
                folded = None
                fold_reason = "fold_raised"
        if folded is None and not fold_reason:
            fold_reason = "fold_missing"
        fold = _fold_dict(folded)
        if fold_reason:
            self.counts[DOMAIN_JOURNAL]["foldUnavailable"] += 1

        identity = self._identity(session_id, turn_id)
        unknown = _unknown_keys(data, _KNOWN_JOURNAL_KEYS)
        checkpoint = data.get("checkpoint")
        if isinstance(checkpoint, dict):
            unknown += [f"checkpoint.{key}"
                        for key in _unknown_keys(checkpoint, _KNOWN_CHECKPOINT_KEYS)]
        event_unknown: list = []
        unknown_kinds: dict = {}
        for order, event in enumerate(events):
            if not isinstance(event, dict):
                event_unknown.append({"legacyOrder": order, "kind": "non_object"})
                continue
            kind = str(event.get("kind") or "")
            if kind not in journal_mod.EVENT_KINDS:
                unknown_kinds[kind] = unknown_kinds.get(kind, 0) + 1
            extra = _unknown_keys(event, _KNOWN_EVENT_KEYS)
            if extra:
                event_unknown.append({"legacyOrder": order, "keys": extra})
        if unknown:
            self.unknowns.append({
                "domain": DOMAIN_JOURNAL, "file": entry.rel, "where": "top_level",
                "keys": unknown, "disposition": "preserved_in_record_and_raw_blob",
            })
        if event_unknown:
            self.unknowns.append({
                "domain": DOMAIN_JOURNAL, "file": entry.rel, "where": "events",
                "detail": event_unknown[:32], "disposition": "preserved_in_record",
            })

        created, created_src = _iso_utc(data.get("created_at"))
        updated, updated_src = _iso_utc(data.get("updated_at"))
        wire, unmapped = self._turn_wire(session_id, identity, fold, events)

        self.record({
            "kind": KIND_JOURNAL_TURN,
            "recordId": f"legacy-journal:{session_id}:{turn_id}",
            "sessionRecordId": self.session_records.get(session_id, ""),
            "identity": identity,
            "legacy": {
                "sessionId": session_id,
                "turnId": turn_id,
                "payloadVersion": version,
                "createdRaw": str(data.get("created_at") or ""),
                "updatedRaw": str(data.get("updated_at") or ""),
                "workspaceId": str(data.get("workspace_id") or ""),
                "omittedEvents": int(data.get("omitted_events") or 0),
                "compactedEvents": int(data.get("compacted_events") or 0),
                "writeFailures": int(data.get("write_failures") or 0),
            },
            "createdAt": created,
            "updatedAt": updated,
            "timestampSource": {"createdAt": created_src, "updatedAt": updated_src},
            "readState": fold.get("readState", "unknown") if fold else "unavailable",
            "fold": fold or None,
            "foldUnavailable": fold_reason or None,
            "eventCount": len(events),
            "unknownEventKinds": [{"kind": key, "count": value}
                                  for key, value in sorted(unknown_kinds.items())],
            "checkpoint": checkpoint if isinstance(checkpoint, dict) else None,
            "events": [event if isinstance(event, dict) else {"raw": event}
                       for event in events],
            "unknownKeys": [key for key in unknown if not key.startswith("checkpoint.")],
            "source": self._source(entry, raw_ref),
            "wire": wire,
            "unmapped": unmapped,
        })
        self.counts[DOMAIN_JOURNAL]["imported"] += 1
        self.counts[DOMAIN_JOURNAL]["events"] += len(events)

    def _turn_wire(self, session_id: str, identity: dict, fold: dict,
                   events: list) -> tuple:
        """→ (wire 意图, 未映射事实)。终态只在**有交付确认**时才敢说出口。"""
        wire: list = []
        unmapped: list = []
        for order, event in enumerate(events):
            if not isinstance(event, dict):
                self._add_unmapped(unmapped, order, "non_object",
                                   UNMAPPED_REASONS["unknown_kind"])
                continue
            kind = str(event.get("kind") or "")
            if kind == journal_mod.EVENT_TOOL_CALL:
                self._tool_wire(wire, unmapped, order, event)
                continue
            if kind == journal_mod.EVENT_STEERING:
                message_id = str(event.get("message_id") or f"steering{order}")
                self._add_wire(wire, _wire(
                    "user_intent",
                    {
                        "submissionId": _submission_id(identity["sessionId"], message_id),
                        "intentKind": "steering",
                        "sourceKind": "ui",
                        "payloadDigest": _digest_value({
                            "canonicalization": "g1-cjson-v1",
                            "legacyStage": str(event.get("phase") or ""),
                            "legacyMessageId": message_id,
                        }),
                        "canonicalizationVersion": "g1-cjson-v1",
                    },
                    missing=["payload.acceptanceReceiptRef", "payload.payloadDigest"],
                    unfilled=["payload.contentRef"],
                    reason=UNMAPPED_STEERING,
                    mint=[MINT_RECORDED_AT],
                    legacy={"messageId": message_id,
                            "stage": str(event.get("phase") or "")},
                ))
                continue
            reason = UNMAPPED_REASONS.get(kind) or UNMAPPED_REASONS["unknown_kind"]
            self._add_unmapped(unmapped, order, kind or "unknown", reason)

        if fold:
            terminal_item, terminal_blocked = self._terminal_wire(identity, fold)
            if terminal_item is not None:
                self._add_wire(wire, terminal_item)
            else:
                self._add_unmapped(unmapped, None, "turn_terminal", terminal_blocked)
            delivery_message_id = str(fold.get("deliveryMessageId") or "")
            if fold.get("deliveryCommitted") and delivery_message_id:
                if delivery_message_id not in self.messages.get(session_id, {}):
                    self._add_unmapped(
                        unmapped, None, "delivery_committed",
                        "delivery_confirmed_without_a_session_message",
                        {"messageId": delivery_message_id})
        return wire, unmapped

    def _tool_wire(self, wire: list, unmapped: list, order: int, event: dict) -> None:
        phase = str(event.get("phase") or "")
        call_id = str(event.get("call_id") or f"call{order}")
        operation_id = _short_id(OPERATION_ID_PREFIX, call_id)
        if phase == journal_mod.TOOL_STARTED:
            self._add_wire(wire, _wire(
                "tool_call",
                {
                    "operationId": operation_id,
                    "toolName": str(event.get("tool") or "unknown"),
                    "toolImplementationVersion": "",
                    "argumentsDigest": "",
                    "effectClass": "",
                    "target": {"targetKind": "unknown"},
                },
                missing=["payload.toolImplementationVersion", "payload.argumentsDigest",
                         "payload.effectClass"],
                unfilled=["payload.argumentsRef", "payload.declaredReadOnly"],
                reason=UNMAPPED_TOOL_CALL,
                mint=[MINT_RECORDED_AT],
                legacy={"callId": call_id, "tool": str(event.get("tool") or "")},
            ))
            return
        # 结果侧三个必需字段都能如实填：调用 id、结果、配对状态。
        # 配对状态只能是 unpaired_synthetic —— 因为我们**拒绝**导入那条配不上参数的
        # tool_call；outcome_unknown 时契约要求 pairState=audit_only。
        if "ok" not in event:
            payload = {"operationId": operation_id, "outcome": "outcome_unknown",
                       "pairState": "audit_only"}
        elif bool(event.get("ok")):
            payload = {"operationId": operation_id, "outcome": "succeeded",
                       "pairState": "unpaired_synthetic"}
        else:
            payload = {"operationId": operation_id, "outcome": "failed",
                       "pairState": "unpaired_synthetic", "errorClass": "unknown"}
        self._add_wire(wire, _wire(
            "tool_result", payload,
            unfilled=["payload.outputRef", "payload.summary"],
            reason="legacy_journal_records_no_tool_output_or_error_class",
            mint=[MINT_RECORDED_AT],
            legacy={"callId": call_id, "tool": str(event.get("tool") or ""),
                    "code": str(event.get("code") or "")},
        ))

    def _terminal_wire(self, identity: dict, fold: dict) -> tuple:
        """把一个已交付的旧回合翻成 `turn_terminal`；说不出口就给理由。"""
        terminal = str(fold.get("terminal") or "")
        if not terminal:
            return None, UNMAPPED_NO_DELIVERY
        codes = _reason_codes([fold.get("terminalCode"), fold.get("generationCode")])
        if not codes:
            codes = _reason_codes(["legacy_turn_terminal_code_missing"])
        payload = {
            "turnId": identity.get("turnId", ""),
            "terminalState": "",
            "reasonCodes": codes,
        }
        legacy = {"legacyOutcome": terminal}
        stamp = [MINT_RECORDED_AT]
        if terminal == journal_mod.OUTCOME_COMPLETED:
            return None, UNMAPPED_COMPLETED
        if terminal == journal_mod.OUTCOME_STOPPED:
            payload["terminalState"] = "cancelled"
            payload["finalizationAttempts"] = 0
            return _wire("turn_terminal", payload, mint=stamp, legacy=legacy), ""
        if terminal == journal_mod.OUTCOME_FAILED:
            payload["terminalState"] = "failed"
            return _wire("turn_terminal", payload, mint=stamp, legacy=legacy), ""
        return None, UNMAPPED_ABANDONED

    # ------------------------------------------------------------ job 域
    def job_domain(self, inventory: _Inventory) -> None:
        for entry in inventory.jobs:
            self.counts[DOMAIN_JOB]["files"] += 1
            self._one_jobs_file(entry)

    def _one_jobs_file(self, entry: _Entry) -> None:
        session_id = entry.path.name[: -len(".json")]
        if not _SESSION_NAME_RE.match(session_id):
            self._simple_reject(entry, DOMAIN_JOB, REJECT_INVALID_NAME,
                                f"任务侧车文件名不合法：{entry.path.name!r}")
            return
        raw = self._read(entry, DOMAIN_JOB, limit=jobs_mod.MAX_STORE_BYTES)
        if raw is None:
            return
        data, raw_ref = raw
        if not isinstance(data, dict):
            self._reject(entry, DOMAIN_JOB, data, raw_ref, REJECT_NOT_OBJECT,
                         "任务侧车内容不是一个对象")
            return
        if data.get("version") != jobs_mod.VERSION:
            self._reject(entry, DOMAIN_JOB, data, raw_ref, REJECT_UNSUPPORTED,
                         f"任务侧车版本 {data.get('version')!r} 不认识")
            return
        rows = data.get("jobs")
        if not isinstance(rows, list):
            self._reject(entry, DOMAIN_JOB, data, raw_ref, REJECT_INVALID_SHAPE,
                         "jobs 不是列表")
            return
        owner = data.get("session")
        if owner is not None and str(owner) != session_id:
            self._reject(entry, DOMAIN_JOB, data, raw_ref, REJECT_IDENTITY_MISMATCH,
                         "任务侧车记的会话与文件名不符")
            return
        unknown = _unknown_keys(data, _KNOWN_JOBS_FILE_KEYS)
        if unknown:
            self.unknowns.append({
                "domain": DOMAIN_JOB, "file": entry.rel, "where": "top_level",
                "keys": unknown, "disposition": "preserved_in_raw_blob",
            })
        self.counts[DOMAIN_JOB]["imported"] += 1
        identity = self._identity(session_id)
        for index, row in enumerate(rows):
            self.counts[DOMAIN_JOB]["rows"] += 1
            job_id = row.get("id") if isinstance(row, dict) else None
            if not isinstance(job_id, str) or not job_id or len(job_id) > 64 \
                    or row.get("status") not in jobs_mod.STATUSES:
                self.rejects.append({
                    "kind": "reject", "domain": DOMAIN_JOB,
                    "recordId": f"legacy-reject:job:{session_id}:{index}",
                    "reason": REJECT_INVALID_ROW, "detail": "任务行缺 id 或状态不认识",
                    "file": entry.rel, "row": index, "rawRef": raw_ref,
                    "preservedInSource": True,
                })
                self.counts[DOMAIN_JOB]["rowsSkipped"] += 1
                continue
            self._one_job(entry, session_id, identity, index, row, raw_ref)

    def _one_job(self, entry: _Entry, session_id: str, identity: dict, index: int,
                 row: dict, raw_ref: dict) -> None:
        status = str(row.get("status") or "")
        created, created_src = _iso_utc(row.get("created"))
        started, started_src = _iso_utc(row.get("started"))
        ended, ended_src = _iso_utc(row.get("ended"))
        stale = status not in jobs_mod.TERMINAL_STATUSES
        unknown = _unknown_keys(row, _KNOWN_JOB_KEYS)
        if unknown:
            self.unknowns.append({
                "domain": DOMAIN_JOB, "file": entry.rel, "where": f"jobs[{index}]",
                "keys": unknown, "disposition": "preserved_in_record_and_raw_blob",
            })
        duration = None
        if isinstance(row.get("started"), (int, float)) \
                and isinstance(row.get("ended"), (int, float)):
            duration = round(float(row["ended"]) - float(row["started"]), 6)
        unmapped: list = []
        self._add_unmapped(unmapped, index, "job", UNMAPPED_JOB)
        self.record({
            "kind": KIND_JOB,
            "recordId": f"legacy-job:{session_id}:{row['id']}",
            "sessionRecordId": self.session_records.get(session_id, ""),
            "identity": identity,
            "legacy": dict(row),
            "status": status,
            "terminal": not stale,
            "derived": ({  # 旧读侧（`JobRegistry._read_bucket`）的同一结论
                "statusAfterLoad": jobs_mod.STATUS_CANCELLED,
                "reason": jobs_mod.INTERRUPTED,
                "why": "process_gone_so_it_cannot_still_be_running",
            } if stale else None),
            "timestamps": {
                "createdAt": created, "startedAt": started, "endedAt": ended,
                "source": {"createdAt": created_src, "startedAt": started_src,
                           "endedAt": ended_src},
            },
            "durationSeconds": duration,
            "text": {
                "title": str(row.get("title") or ""),
                "note": str(row.get("note") or ""),
                "summary": str(row.get("summary") or ""),
                "error": str(row.get("error") or ""),
                "cancelReason": str(row.get("cancel_reason") or ""),
            },
            "unknownKeys": unknown,
            "source": self._source(entry, raw_ref),
            "wire": [],
            "unmapped": unmapped,
        })

    # ------------------------------------------------------------ 读取与拒绝
    def _read(self, entry: _Entry, domain: str, *, limit: int | None = None):
        """→ ``(解析后的对象, rawRef)``；读不懂时登记拒绝并返回 ``None``。

        原始字节**先**进 blob（连拒绝记录也有 `rawRef`），然后才解析——所以"读不懂"
        从来不等于"这个文件在我们的束里不存在"。
        """
        if limit is not None and entry.size > limit:
            self._simple_reject(entry, domain, REJECT_OVERSIZE,
                                f"文件 {entry.size} 字节超过上限 {limit}")
            return None
        try:
            data = entry.path.read_bytes()
        except OSError:
            self._simple_reject(entry, domain, REJECT_UNREADABLE, "源文件读不出来")
            return None
        raw_ref = self.blobs.put(data)
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self.rejects.append(_reject_record(
                domain, entry, REJECT_CORRUPT, "不是一个完整的 UTF-8 JSON",
                raw_ref=raw_ref))
            return None
        return parsed, raw_ref

    def _reject(self, entry: _Entry, domain: str, data, raw_ref, reason: str,
                detail: str) -> None:
        extra = None
        if isinstance(data, dict):
            extra = {"declaredVersion": data.get("version")}
        self.rejects.append(_reject_record(domain, entry, reason, detail,
                                           raw_ref=raw_ref, extra=extra))

    def _simple_reject(self, entry: _Entry, domain: str, reason: str,
                       detail: str) -> None:
        self.rejects.append(_reject_record(domain, entry, reason, detail))

    def _source(self, entry: _Entry, raw_ref: dict) -> dict:
        return {
            "file": entry.rel,
            "bytes": int(entry.size),
            "digest": raw_ref["digest"],
            "mtimeNs": int(entry.mtime_ns),
            "rawRef": raw_ref,
            "readOnly": True,
        }


# ---------------------------------------------------------------- 计划 / 结果
@dataclass(frozen=True)
class BundlePlan:
    """一次迁移的结果（dry-run 下没有写任何字节，其余字段照常可读）。"""

    source_root: str
    out_dir: str
    bundle_id: str
    mapping_version: str
    dry_run: bool
    changed: bool
    counts: dict = field(default_factory=dict)
    files: tuple = ()
    blob_bytes: int = 0
    manifest: dict = field(default_factory=dict)
    rejects: tuple = ()

    @property
    def importable(self) -> bool:
        """dry-run 产出的东西不能导入（没有 manifest 落盘）。"""
        return not self.dry_run

    def summary(self) -> dict:
        return {
            "sourceRoot": self.source_root,
            "outDir": self.out_dir,
            "bundleId": self.bundle_id,
            "mappingVersion": self.mapping_version,
            "dryRun": self.dry_run,
            "changed": self.changed,
            "counts": self.counts,
            "files": list(self.files),
            "blobBytes": self.blob_bytes,
            "rejects": list(self.rejects),
        }


@dataclass(frozen=True)
class BundleVerification:
    """导入前的核对结论（导入方第一件事就该跑它）：契约形状 + 逐字节完整性。"""

    ok: bool
    bundle_dir: str
    bundle_id: str
    problems: tuple = ()
    counts: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 公开 API
def plan(source_root, out_dir, *, label: str = "", profile_id: str = PROFILE_ID,
         backend_id: str = BACKEND_ID, branch_id: str = BRANCH_ID) -> BundlePlan:
    """干跑：算完一切，一个字节都不写（输出目录也不会被创建）。"""
    return build(source_root, out_dir, label=label, profile_id=profile_id,
                 backend_id=backend_id, branch_id=branch_id, dry_run=True)


def build(source_root, out_dir, *, label: str = "", profile_id: str = PROFILE_ID,
          backend_id: str = BACKEND_ID, branch_id: str = BRANCH_ID,
          dry_run: bool = False) -> BundlePlan:
    """读源、造束。重复运行同一份源 → 逐字节相同、一个字节都不重写。"""
    root = _safe_path(source_root, "source_root")
    target = _safe_path(out_dir, "out_dir")
    _refuse_unsafe_target(root, target)
    inventory = _scan(root)
    if not dry_run:
        _prepare_target(target)

    blobs = _Blobs(target / BLOBS_DIR_NAME / BLOB_ALGO_DIR, dry_run=dry_run)
    builder = _Builder(root, profile_id=profile_id, backend_id=backend_id,
                       branch_id=branch_id, blobs=blobs)
    shim, shim_reason = _journal_shim(root)
    builder.session_domain(inventory)
    builder.journal_domain(inventory, shim, shim_reason)
    builder.job_domain(inventory)

    records_bytes = b"".join(_line_bytes(row) for row in builder.records)
    rejects_bytes = b"".join(_line_bytes(row) for row in builder.rejects)
    bundle_id = _bundle_id(builder.records, inventory)
    manifest = _manifest(
        builder, inventory, blobs=blobs, label=label, profile_id=profile_id,
        backend_id=backend_id, branch_id=branch_id, bundle_id=bundle_id,
        records_bytes=records_bytes, rejects_bytes=rejects_bytes)
    manifest_bytes = (
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")

    changed = True
    if not dry_run:
        changed = False
        if _write_if_changed(target / RECORDS_NAME, records_bytes):
            changed = True
        if _write_if_changed(target / REJECTS_NAME, rejects_bytes):
            changed = True
        if _write_if_changed(target / MANIFEST_NAME, manifest_bytes):
            changed = True

    return BundlePlan(
        source_root=str(root),
        out_dir=str(target),
        bundle_id=bundle_id,
        mapping_version=MAPPING_VERSION,
        dry_run=bool(dry_run),
        changed=bool(changed),
        counts=_counts(builder),
        files=(RECORDS_NAME, REJECTS_NAME, MANIFEST_NAME),
        blob_bytes=blobs.bytes,
        manifest=manifest,
        rejects=tuple(builder.rejects),
    )


def _tree_digest(inventory: _Inventory) -> str:
    material = "\n".join(
        f"{entry.rel}\t{entry.size}\t{entry.mtime_ns}"
        for entry in inventory.files).encode("utf-8")
    return _digest_bytes(material)


def _bundle_id(records, inventory: _Inventory) -> str:
    """束身份 = 源树摘要 + 全部记录摘要（源变了必定换 id）。"""
    return _bundle_id_from(str(_tree_digest(inventory)),
                           [row.get("digest") for row in records])


def _bundle_id_from(tree_digest: str, digests) -> str:
    material = "\n".join([tree_digest] + sorted(str(item or "") for item in digests))
    return _digest_bytes(material.encode("utf-8"))


def read_manifest(bundle_dir) -> dict:
    """读一份已落盘的束 manifest（不存在/读不懂 → 抛 MigrationError）。"""
    path = _safe_path(bundle_dir, "bundle_dir") / MANIFEST_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise MigrationError("manifest_missing", f"没有 manifest：{path}") from exc
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise MigrationError(
            "manifest_unreadable", f"{type(exc).__name__}：{path}") from exc
    if not isinstance(data, dict) or data.get("format") != BUNDLE_FORMAT:
        raise MigrationError("manifest_format", "不是本模块产出的束")
    if data.get("formatVersion") != BUNDLE_VERSION:
        raise MigrationError(
            "manifest_version", f"束版本 {data.get('formatVersion')!r} 不认识")
    return data


def verify(bundle_dir, *, schema_path=None) -> BundleVerification:
    """核对一份束：契约形状 → manifest/记录/blob 的摘要与计数。

    **形状先于字节**，顺序与 `pet-harness import` 一致：导入方拿编译进二进制的同一份
    `contracts/import-bundle.schema.json` 先校验清单（拒收码 `manifest_schema_invalid`），
    这里用产品侧的生成资产（`pet/assistant/harness_contracts/`）做同一件事，只是**更早**——
    形状不对的束不该活到 Rust 手上。2026-11 的真实缺陷就是这个缺口：`layout` 写成对象、
    契约要字符串数组，逐字节核对全绿，用户点「导入」才被拒。

    `schema_path` 只在测试/排障时给（换一份契约试算）；缺省读随包的那一份。
    """
    path = _safe_path(bundle_dir, "bundle_dir")
    manifest = read_manifest(path)
    problems: list = list(
        import_bundle_schema.problems(manifest, schema_path=schema_path))
    files = manifest.get("files") or {}
    records_raw, record_problems = _read_checked(path, RECORDS_NAME, files)
    problems.extend(record_problems)
    records: list = []
    for line in records_raw.splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line.decode("utf-8")))
        except (UnicodeDecodeError, ValueError):
            problems.append("records_unparseable_line")
            break
    expected_records = int((manifest.get("counts") or {}).get("records") or 0)
    if len(records) != expected_records:
        problems.append("records_count_mismatch")
    for row in records:
        body = {key: value for key, value in row.items() if key != "digest"}
        if _digest_value(body) != row.get("digest"):
            problems.append(f"record_digest_mismatch:{row.get('recordId')}")
    rejects_raw, reject_problems = _read_checked(path, REJECTS_NAME, files)
    problems.extend(reject_problems)
    reject_lines = [line for line in rejects_raw.splitlines() if line.strip()]
    if len(reject_lines) != int((manifest.get("counts") or {}).get("rejects") or 0):
        problems.append("rejects_count_mismatch")
    blobs = manifest.get("blobs") or {}
    blob_dir = path / str(blobs.get("dir") or BLOBS_DIR_NAME)
    for row in blobs.get("items") or ():
        hex_text = str(row.get("hex") or "")
        try:
            data = (blob_dir / hex_text).read_bytes()
        except OSError:
            problems.append(f"blob_missing:{hex_text}")
            continue
        if _sha256_hex(data) != hex_text:
            problems.append(f"blob_digest_mismatch:{hex_text}")
        if "bytes" in row and len(data) != int(row["bytes"]):
            problems.append(f"blob_size_mismatch:{hex_text}")
    tree_digest = str((manifest.get("source") or {}).get("treeDigest") or "")
    if _bundle_id_from(tree_digest, [row.get("digest") for row in records]) != \
            manifest.get("bundleId"):
        problems.append("bundle_id_mismatch")
    return BundleVerification(
        ok=not problems,
        bundle_dir=str(path),
        bundle_id=str(manifest.get("bundleId") or ""),
        problems=tuple(problems),
        counts=dict(manifest.get("counts") or {}),
    )


def _read_checked(root: Path, name: str, files: dict) -> tuple:
    expected = files.get(name) or {}
    try:
        data = (root / name).read_bytes()
    except OSError:
        return b"", [f"{name}_missing"]
    problems = []
    if "bytes" in expected and len(data) != int(expected["bytes"]):
        problems.append(f"{name}_size_mismatch")
    if _digest_bytes(data) != expected.get("digest"):
        problems.append(f"{name}_digest_mismatch")
    return data, problems


# ---------------------------------------------------------------- 输出安全
def _safe_path(value, name: str) -> Path:
    text = str(value or "").strip()
    if not text:
        raise MigrationError(f"{name}_missing", f"{name} 不能为空")
    return Path(text).expanduser().resolve()


def _refuse_unsafe_target(root: Path, target: Path) -> None:
    """输出目录不许落在源树里、也不许把源树包进去（写进用户数据目录是事故）。"""
    if target == root or root in target.parents:
        raise MigrationError("out_inside_source", f"输出目录在源树内：{target}")
    if target in root.parents:
        raise MigrationError("source_inside_out", f"源树在输出目录内：{root}")


def _prepare_target(target: Path) -> None:
    """输出目录：不存在就建；已有本模块的束或空目录继续；有陌生内容就拒绝。"""
    if not target.exists():
        target.mkdir(parents=True)
        return
    if not target.is_dir():
        raise MigrationError("out_not_a_dir", f"输出路径不是目录：{target}")
    entries = {item.name for item in target.iterdir()}
    if not entries:
        return
    allowed = {MANIFEST_NAME, RECORDS_NAME, REJECTS_NAME, BLOBS_DIR_NAME}
    strangers = sorted(entries - allowed)
    if strangers:
        raise MigrationError(
            "out_dir_not_empty",
            f"输出目录里有不认识的内容（拒绝覆盖）：{', '.join(strangers[:5])}")


def _write_if_changed(path: Path, data: bytes) -> bool:
    """内容已一致就不动它（重复运行既不改字节也不改 mtime）。"""
    try:
        if path.is_file() and path.read_bytes() == data:
            return False
    except OSError:
        pass
    _write_atomic(path, data)
    return True


# ---------------------------------------------------------------- manifest
def _counts(builder: _Builder) -> dict:
    """每域计数（BundlePlan 与 manifest 用**同一份**，不许两处各算一次）。"""
    counts = {key: (dict(value) if isinstance(value, dict) else value)
              for key, value in builder.counts.items()}
    counts["records"] = len(builder.records)
    counts["rejects"] = len(builder.rejects)
    #: 每域 `rejected` 从拒绝记录本身数出来（不在十几条返回路径上各记一次）。
    for domain in DOMAINS:
        counts[domain]["rejected"] = sum(
            1 for row in builder.rejects if row.get("domain") == domain)
    kinds: dict = {}
    for row in builder.records:
        kind = str(row.get("kind") or "")
        kinds[kind] = kinds.get(kind, 0) + 1
    counts["recordsByKind"] = dict(sorted(kinds.items()))
    return counts


def _manifest(builder: _Builder, inventory: _Inventory, *, blobs: _Blobs, label: str,
              profile_id: str, backend_id: str, branch_id: str, bundle_id: str,
              records_bytes: bytes, rejects_bytes: bytes) -> dict:
    counts = _counts(builder)
    mtimes = [entry.mtime_ns for entry in inventory.files]
    generated_at, generated_src = None, "no_source_files"
    if mtimes:
        generated_at = _iso_text(
            datetime.fromtimestamp(max(mtimes) / 1_000_000_000, timezone.utc))
        generated_src = "max_source_mtime"
    return {
        "format": BUNDLE_FORMAT,
        "formatVersion": BUNDLE_VERSION,
        "bundleId": bundle_id,
        "mappingVersion": MAPPING_VERSION,
        "label": str(label or ""),
        "generatedAt": generated_at,
        "generatedAtSource": generated_src,
        "source": {
            "name": inventory.root.name,
            "files": len(inventory.files),
            "bytes": sum(entry.size for entry in inventory.files),
            "treeDigest": _tree_digest(inventory),
            "readOnly": True,
            "absolutePathRecorded": False,
        },
        "identity": {
            "profileId": profile_id,
            "backendId": backend_id,
            "branchId": branch_id,
            "instanceId": "minted_by_importer",
            "instanceEpoch": "minted_by_importer",
        },
        "counts": counts,
        "files": {
            RECORDS_NAME: {"bytes": len(records_bytes),
                           "digest": _digest_bytes(records_bytes)},
            REJECTS_NAME: {"bytes": len(rejects_bytes),
                           "digest": _digest_bytes(rejects_bytes)},
        },
        "blobs": {
            "dir": f"{BLOBS_DIR_NAME}/{BLOB_ALGO_DIR}",
            "count": len(blobs.refs),
            "bytes": blobs.bytes,
            "items": [{"hex": hex_text, "bytes": size}
                      for hex_text, size in sorted(blobs.refs.items())],
        },
        "idMap": {"renamed": list(builder.renamed)},
        "unknowns": list(builder.unknowns),
        "layout": {
            # The frozen contract declares these two as plain paths (`array_of(string())` in
            # `crates/pet-types/src/contracts/import_bundle.rs`), and `pet-harness import`
            # rejects a manifest that hands it objects: the importer was never the reader of
            # `kind`/`reason`. What each skip *was* and *why* still travels with the bundle,
            # under the one member `layout` leaves open ("Descriptive; left open"), so
            # conforming to the contract does not mean throwing the detail away.
            "knownNotMigrated": [entry["path"] for entry in inventory.known_not_migrated],
            "unknownEntries": [entry["path"] for entry in inventory.unknown_entries],
            "journalDerived": [
                {"file": entry.rel, "reason": "derived_index_or_recovery_sidecar"}
                for entry in inventory.journal_derived],
            "sidecars": [entry.rel for entry in inventory.sidecars],
            "inventory": {
                "skipped": list(inventory.known_not_migrated),
                "unknown": list(inventory.unknown_entries),
            },
        },
        "mapping": _mapping(profile_id, backend_id, branch_id),
        "importer": _importer_contract(),
        "rollback": {
            "action": "do_not_enable_the_bundle",
            "legacyData": "untouched_read_only_source",
            "bundle": "delete_this_directory",
            "note": "束只是旧数据的副本与映射；不启用即等于没有迁移，旧数据一个字节都没变。",
        },
    }


def _mapping(profile_id: str, backend_id: str, branch_id: str) -> dict:
    return {
        "version": MAPPING_VERSION,
        "constants": {
            "profileId": profile_id,
            "backendId": backend_id,
            "branchId": branch_id,
            "branchNote": "4.5 没有分支概念：旧事实一律落在主干，不编造分支。",
        },
        "idPrefixes": {
            "session": SESSION_ID_PREFIX,
            "turn": TURN_ID_PREFIX,
            "job": JOB_ID_PREFIX,
            "submission": SUBMISSION_ID_PREFIX,
            "delivery": DELIVERY_ID_PREFIX,
            "operation": OPERATION_ID_PREFIX,
            "request": REQUEST_ID_PREFIX,
        },
        "domains": {
            DOMAIN_SESSION: {
                "source": "<session_id>.json",
                "records": [KIND_SESSION, KIND_MESSAGE],
                "harnessCategories": ["user_intent", "delivery", "model_message"],
            },
            DOMAIN_JOURNAL: {
                "source": "journal/<session_id>/<turn_id>.json",
                "records": [KIND_JOURNAL_TURN],
                "harnessCategories": ["turn_terminal", "tool_call", "tool_result",
                                      "user_intent"],
            },
            DOMAIN_JOB: {
                "source": "jobs/<session_id>.json",
                "records": [KIND_JOB],
                "harnessCategories": [],
            },
        },
        "notRepresentable": [
            {"legacy": "model_call", "reason": UNMAPPED_REASONS["model_call"]},
            {"legacy": "turn_started", "reason": UNMAPPED_REASONS["turn_started"]},
            {"legacy": "tool arguments/effect/target", "reason": UNMAPPED_TOOL_CALL},
            {"legacy": "steering body", "reason": UNMAPPED_STEERING},
            {"legacy": "delivery without verification", "reason": UNMAPPED_COMPLETED},
            {"legacy": "outcome=abandoned", "reason": UNMAPPED_ABANDONED},
            {"legacy": "job record", "reason": UNMAPPED_JOB},
        ],
    }


def _importer_contract() -> dict:
    return {
        "preconditions": [
            "verify(bundle_dir).ok 为真（逐字节核对 manifest/records/blob）",
            f"manifest.format == {BUNDLE_FORMAT} 且 formatVersion == {BUNDLE_VERSION}",
            f"manifest.mappingVersion == {MAPPING_VERSION}",
            "Harness 持有单写者 lease（本束从不写库，导入是导入方唯一的一次写）",
        ],
        "idempotencyKey": "bundleId + recordId",
        "repeatImport": "同一个 bundleId 已导入过就整体跳过；部分导入按 recordId 续传",
        "mintedFields": {
            "eventId/sequence/watermark": "由 Harness 存储事务签发（束里没有、也不该有）",
            "identity.instanceId/instanceEpoch": "由连接提供，不由束编造",
            "recordedAt": "记录里 createdAt 为 null 时由导入方在自己的事务里签发",
            "verificationId": "只有真正跑过验证才有；束里没有",
        },
        "wireStatus": {
            WIRE_MINT: "必需字段齐全，导入方可直接翻译成 Harness 事件",
            WIRE_BLOCKED: "缺 missing 里的必需字段：**不许**当事件导入；"
                          "事实在 legacy / events 里完整保留",
        },
        "content": {
            "blobs": "blobId = blob:sha256:<hex>，字节在 blobs/sha256/<hex>，写入时已 fsync",
            "rawSource": "source.rawRef 是源文件**逐字节**副本（含未知字段/损坏内容）",
        },
        "leftToHarness": [
            "user_intent 的 acceptanceReceiptRef 取什么值（旧消息从未被 Harness 受理）",
            "model_message 缺 modelId：是否允许按 provider 回填，或保持 blocked",
            "completed 终态缺 verificationId：是否接受「未验证完成」的导入语义",
            "job 记录是否在 Harness 侧另立本地通知表（当前无对应事件）",
            "steering 正文（supplements 域）是否另行导入：本批不迁移",
        ],
    }


__all__ = [
    "BACKEND_ID",
    "BLOBS_DIR_NAME",
    "BRANCH_ID",
    "BUNDLE_FORMAT",
    "BUNDLE_VERSION",
    "BundlePlan",
    "BundleVerification",
    "DOMAIN_JOB",
    "DOMAIN_JOURNAL",
    "DOMAIN_SESSION",
    "DOMAINS",
    "KIND_JOB",
    "KIND_JOURNAL_TURN",
    "KIND_MESSAGE",
    "KIND_SESSION",
    "MAPPING_VERSION",
    "MANIFEST_NAME",
    "MINT_ENVELOPE",
    "MigrationError",
    "PROFILE_ID",
    "RECORDS_NAME",
    "REJECTS_NAME",
    "REJECT_CODES",
    "ROLE_ASSISTANT",
    "ROLE_USER",
    "UNMAPPED_REASONS",
    "WIRE_BLOCKED",
    "WIRE_MINT",
    "build",
    "plan",
    "read_manifest",
    "verify",
]
