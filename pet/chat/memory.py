# -*- coding: utf-8 -*-
"""AI 对话全局记忆（档 A 手动钉 + v2a 四层）— ChatMemory。

设计稿：`.scratch/feature-modules/CHAT-GLOBAL-MEMORY.md`（档 A 先行，零 LLM 成本）
与 `.scratch/memory-v2/SPEC-v2a.md`（四层 / 按需命中）。

- 存储文件：`<config_dir>/sessions[-实例]/<character_id>/memory.json`（**按角色**——
  不同角色记不同人格事实；多实例经 SessionStore 的实例后缀目录天然隔离）；
- 结构：`{version, entries: [{id, text, source, layer, keywords, created_at,
  updated_at, hits}]}`；老条目缺 `layer` 读取即 `fact`、缺 `keywords` 现场 bigram
  兜底（**不迁移、不改写老文件**）；新条目在头部；上限 100 条 / 4000 字符，
  超限按 hits 少 + 最老淘汰；
- 四层：`user` 恒定注入；`fact/lesson/topic` 第二轮起按需命中；topic 连续 14 天
  未命中自动归档（`archived`，不参与命中，UI 可恢复）；
- 两个入口：对话里「记住[偏好/教训/话题]：……」（指令解析，
  `parse_remember_command`）与消息气泡「钉为记忆」；重复钉同一文本按文本去重
  （updated_at 刷新 + hits+1）；
- 注入：`injection_text` 只返回 user 快照（硬字符上限，不再暂存条目）；
  聊天窗改用 `memory_payload` 生成的显式 `MemoryPayload`（user 快照 + 全量
  条目 + 会话命名空间），`PromptBuilder.build_messages` 用真实用户消息补上
  fact/lesson/topic 命中段。旧调用方仍可用 `injection_text` / `memory_text`。
  `chat_memory_enabled` 关 = 注入段为空，零成本。
- 命中记录：`note_recalled` 只更新进程内 `last_hit_at` 缓存并入队，磁盘写
  由单飞 daemon 线程完成（同一 topic ≥60s 去抖），GUI 线程零磁盘写。
- 凭据闸（v2d B7）：全部**新增文本**只有两个收口——`add`（手动钉 / 「记住：」/
  模型 `memory_remember`）与 `apply_ops`（后台提炼）；两处都先过 `credential_kind`
  的高置信形态表（sk-…/AKIA…/ghp_…/xox…/AIza…/JWT/Bearer/`password=`/中文
  「密码是…」等），命中即**拒写**：盘上零字节改动、日志只写模式名不写原文、
  拒绝代码留在 `last_reject`。`FORGET` 不受限（删掉含凭据的旧条目必须能执行），
  `apply_dream` 也不挡（合并不产生新文本，在那里丢条目等于替用户删数据）。
- FORGET 可逆（v2d P2-4）：`apply_ops` 的 FORGET 不再物理删除，而是落成
  `archived=True` + `archived_at` + `archived_reason="user_forget"`（与 dream 的
  `stale_fact`/`stale_topic` 同为 `archived` 三字段，不新开存储通道）。注入与召回
  默认看不到它，正文一个字没改，设置页既有的「恢复」能原样救回来；重复 forget
  幂等、同一批 ADD+FORGET 视为撤回。旧的 `remove()`（设置页显式删除）保持物理删除。

记忆服务的客户端（W15-D5A）：`ChatMemory` 的公共 API、四层、提炼与检索算法**一个字
都没变**，变的只是持久落点——给了 `service=`（`pet/chat/memory_client.py` 的端口实现）
之后读写都走那个客户端，GUI / 角色聊天 / Harness / headless 因此共用同一个写者
（`pet-store` 的单写者线程 + 一次修改一个事务）。三条口径：① **读面共享、写面私有**
（读用 `scope=None + persona_id`，看到"共享的用户偏好 + 这个角色私有的事实"；写仍只写
persona 域，角色里的观察不许自己变成"用户的真实经历"）；② **拒绝是一条答复**
（`credential` / `authorization_claim` / `automatic_promotion` 进 `last_reject`，
`reject_notice()` 各给一句话，它们都不是"没记住"）；③ **命中次数不落服务**
（`hits`/`last_hit_at` 是本地排序启发式，服务模式下只在进程内 `_hits_local`，重启从头
计数——权威存"事实"，不存"读过几次"，这是已知差异不是遗漏）。

并发口径（v2d 复核，**不改线程模型**）：`last_reject` / `last_clear_detail` 都是
实例属性，不是线程局部状态。同一个 `ChatMemory` 被多个线程同时写时，A 线程的拒绝码
理论上可能被 B 线程读到——所以它只能当**提示**用（决定说哪句话），不能当**事实**用
（不能据此改数据、不能据此判定"一定有凭据"）。真正的数据保护在锁与闸本身：闸在读盘
之前返回，谁先谁后都写不进去。要精确归因应各自 `new ChatMemory(...)`（`agent_tools`、
设置页、UI 各持一个实例，实际路径上并不共享）。

存储纪律照抄 `pet/proactive/memory.py`（三层锁，直接复用它的进程内锁表与
锁文件约定，不新造轮子）：
  ① 跨进程：旁路 `<name>.lock` 的 QLockFile，包住 add/remove/clear 的 读→改→写；
  ② 同进程写者：按路径共享的可重入宽锁（`proactive_memory._lock_for`）；
  ③ 本地文件 I/O：按路径共享的窄锁（`proactive_memory._io_lock_for`），只在真正
     碰文件的那一瞬间持有，退避睡眠不占锁；读路径只拿 ③。

「读不到」与「没有条目」同样是两个事实（`_read_entries_strict`）：纯读（load）
可降级空列表展示，但降级结果绝不进读改写链——add/remove 在"读失败"时放弃本次
修改，而不是把只含新条目的快照盖到盘上旧记忆头上。

为什么需要跨进程锁（与 proactive_memory 同款的真实产品路径）：默认「独立设置页」
是另一个进程（`python -m pet --settings`），其「记忆管理」的清空/删除与主进程
聊天窗的「记住：……」/「钉为记忆」写同一个 memory.json；没有跨进程互斥时两边
各自 读→改→写，后写的把前一条挤掉，clear 也可能被 in-flight 的旧快照复活。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from PySide6.QtCore import QLockFile

from ..config import _is_replace_conflict, atomic_replace_with_retry
from ..proactive.memory import (
    DEFAULT_LOCK_TIMEOUT_MS,
    _io_lock_for,
    _lock_for,
    _qlock_file,
    _resolved,
    lock_path_for,
)
from .credential_shapes import credential_kind
from .memory_client import (
    kind_for_layer,
    OP_ARCHIVE,
    OP_PURGE,
    OP_RESTORE,
    ORIGIN_EXPLICIT_USER,
    ORIGIN_EXTRACTED,
    SCOPE_PERSONA,
    MemoryDraft,
    MemoryService,
    MemoryServiceError,
    legacy_source_ref,
    records_to_legacy_entries,
)
from .memory_digest import DIGEST_REFRESH_SECONDS, DigestStore, render_digest_block
from .memory_recall import (
    DEFAULT_LAYER,
    LAYERS,
    MAX_KEYWORDS,
    USER_CHAR_LIMIT,
    archive_stale_topics,
    conflict_penalties,
    entries_digest,
    entry_weight,
    extract_keywords,
    is_archived,
    layer_of,
    normalize_layer,
    recall,
    render_user_snapshot,
)
from .memory_tiers import (
    eviction_key,
    # 判据的唯一归属：淘汰档位与四因子权重都在 ``memory_tiers`` 里，这里只保留
    # 私有名导入，既有调用点与用例的导入路径（``pet.chat.memory._is_priority_protected``）
    # 一字不变。
    is_priority_protected as _is_priority_protected,
)
from .session_store import SessionStore

log = logging.getLogger(__name__)

#: dream 旁路文件的审计轮转口径（append-only，超 400 行留 200 行，§10.1）。
AUDIT_ROTATE_AT = 400
AUDIT_KEEP_LINES = 200
#: 旁路文件名（与 ``memory_dream`` 的同名常量保持一致，此处复制一份避免顶部 import）。
DREAM_DIRNAME = ".dream"
SNAPSHOT_NAME = "pre-dream.json"
AUDIT_NAME = "dream-audit.jsonl"
STATE_NAME = "dream-state.json"
DECISIONS_NAME = "dream-decisions.json"
HINTS_NAME = "dream-hints.json"
DREAM_FILES = (SNAPSHOT_NAME, AUDIT_NAME, STATE_NAME, DECISIONS_NAME, HINTS_NAME)

_DREAM_MODULE: Any = None


def _dream() -> Any:
    """惰性 import ``memory_dream``（SPEC §20.4：memory.py 顶部不 import 它）。

    ``memory_dream`` 只依赖 ``memory_recall`` 与标准库，所以这里其实没有环；
    保持惰性是为了让「谁依赖谁」在代码上唯一可见（§5.3 的模块依赖方向）。
    """
    global _DREAM_MODULE
    if _DREAM_MODULE is None:
        from . import memory_dream as module
        _DREAM_MODULE = module
    return _DREAM_MODULE


class _AuditWriteError(RuntimeError):
    """审计写失败（内部信号：整理结果照常，只把 ``audit_failed`` 置真）。"""


#: 条目数 / 总字符 / 单条字符上限（设计稿 §3：超限按 hits 少 + 最老淘汰）。
MAX_ENTRIES = 100
MAX_TOTAL_CHARS = 4000
MAX_ENTRY_CHARS = 500
#: 注入段的硬字符上限（设计稿 §4：条列，带字符上限，超出按 hits/时间截）。
INJECT_CHAR_LIMIT = 1200

# ---------------------------------------------------------------- 凭据闸（v2d B7）
#: 高置信凭据形态表已下沉到 :mod:`pet.chat.credential_shapes`（2026-10-24，扮演状态
#: v1+v2）：同一份判定现在有三个消费者（记忆落库闸 / 播报闸 / 扮演状态块），而
#: ``roleplay_state`` 是零 Qt 的纯函数层，不能经由本模块间接拉进 PySide6。
#: 顶部 re-export 的是**同一个函数对象**，公开 API 与口径都没变（不是第二套口径）。
#: 凭据闸拒绝时写进 ``ChatMemory.last_reject`` 的代码（UI/工具据此说人话）。
REJECT_CREDENTIAL = "credential"
REJECT_SERVICE_UNAVAILABLE = "memory_service_unavailable"
SERVICE_UNAVAILABLE_NOTICE = "记忆服务暂不可用，本次未确认保存，请在重连后查看或重试。"



#: 凭据闸拒写时给**用户**看的一句话（不含原文，也不含任何片段）。锁冲突等其它
#: 失败仍走各自原文案——把"含凭据所以不写"说成"文件被占用"会让人一直重试。
CREDENTIAL_REJECT_NOTICE = "这条里有像密码或密钥的内容，我没写进记忆（凭据不该长期保存）。"


#: 服务端拒绝码的两个新成员（与 Rust `MemoryRefusal` 逐字对齐）。
REJECT_AUTHORIZATION = "authorization_claim"
REJECT_AUTOMATIC_PROMOTION = "automatic_promotion"
#: 「这条是在说授权」的那句话：记忆不记权限，说一声也不改变它（§15.2）。
AUTHORIZATION_REJECT_NOTICE = (
    "这条像是在说「以后都允许 / 不用再问了」。记忆不记授权——能不能做某件事只由执行策略决定，"
    "跟我说一声也不改变它。"
)
AUTOMATIC_PROMOTION_REJECT_NOTICE = (
    "这条是自动整理出来的，不能直接变成「你的真实经历」。你确认过之后我再记成共享偏好。"
)


#: 服务端拒绝码 → 本地拒绝码（说人话那一层只认这三个常量）。
_REJECT_CODES = {
    "credential": REJECT_CREDENTIAL,
    "authorization_claim": REJECT_AUTHORIZATION,
    "automatic_promotion": REJECT_AUTOMATIC_PROMOTION,
}


def _reject_code(reason: str) -> str:
    """把权威侧的拒绝原因翻成本地拒绝码；认不出来就原样保留模式名（别静默成空）。"""
    key = str(reason or "")
    return _REJECT_CODES.get(key, key)


def reject_notice(last_reject: str, *, fallback: str) -> str:
    """拒绝码 → 用户可见文案；没有对应文案就原样回 ``fallback``。

    v2d B7 的**说人话**开关：``add``/``apply_ops`` 只负责把拒绝码放进
    ``last_reject``，文案在各 UI 出口现拼（四个调用点共用这一句，避免各写一版）。
    """
    code = str(last_reject or "")
    if code == REJECT_CREDENTIAL:
        return CREDENTIAL_REJECT_NOTICE
    if code == REJECT_AUTHORIZATION:
        return AUTHORIZATION_REJECT_NOTICE
    if code == REJECT_AUTOMATIC_PROMOTION:
        return AUTOMATIC_PROMOTION_REJECT_NOTICE
    if code == REJECT_SERVICE_UNAVAILABLE:
        return SERVICE_UNAVAILABLE_NOTICE
    return fallback


#: FORGET 的软封存原因。与 dream 的 ``stale_fact`` / ``stale_topic`` 共用
#: ``archived``/``archived_at``/``archived_reason`` 三个字段，只是取值不同——
#: 不新开存储通道，设置页既有的「恢复」就能把它救回来。
FORGET_ARCHIVE_REASON = "user_forget"


def _soft_archive_forgotten(entry: dict[str, Any], moment: datetime) -> bool:
    """把一条 FORGET 目标改成**可逆软封存**；返回这条有没有真的被改动。

    - 已封存且原因已是 ``user_forget`` → False（重复 forget 幂等，不重复写盘）；
    - 已封存但是别的原因（dream 的 ``stale_fact``/``stale_topic``，或 UI 只写了
      ``archived=True``）→ 改写成 ``user_forget``：用户/模型明确要求忘掉比后台
      判定更强，理由字段不该继续说是后台归档的；
    - 隐式超期（``is_archived`` 为真但没有 ``archived`` 字段）→ 落成显式封存。

    **不动** ``text``/``hits``/``updated_at``/``last_hit_at``：正文一个字都不改，
    恢复后仍是原来那条（软封存的全部意义就在这里）。
    """
    if bool(entry.get("archived")) and str(
            entry.get("archived_reason", "") or "") == FORGET_ARCHIVE_REASON:
        return False
    entry["archived"] = True
    entry["archived_at"] = moment.isoformat()
    entry["archived_reason"] = FORGET_ARCHIVE_REASON
    return True


#: 手动钉四前缀（中英文冒号都认；长前缀在前，避免被「记住：」抢匹配）。
_REMEMBER_LAYERS = (
    ("记住偏好：", "user"),
    ("记住偏好:", "user"),
    ("记住教训：", "lesson"),
    ("记住教训:", "lesson"),
    ("记住话题：", "topic"),
    ("记住话题:", "topic"),
    ("记住：", "fact"),
    ("记住:", "fact"),
)
REMEMBER_PREFIXES = tuple(prefix for prefix, _layer in _REMEMBER_LAYERS)


class RememberCommand(str):
    """「记住…：」解析结果：字符串本体 + ``layer``，兼容只读正文的老调用方。"""

    layer: str

    def __new__(cls, value: str, layer: str) -> RememberCommand:
        instance = super().__new__(cls, value)
        instance.layer = normalize_layer(layer)
        return instance

#: 注入段头：说明这是用户事实清单，防止模型逐字复述。
_INJECT_HEADER = (
    "【关于用户的记忆】以下是你记住的关于用户的事，回答时自然地参考这些偏好与事实；"
    "不要在回复里逐字复述这份清单。"
)

#: 本地 I/O 重试口径同 proactive_memory：只重试瞬时共享冲突（WinError 5/32、
#: EACCES、EPERM），其它 OSError 立即如实上报。读重试少（GUI 线程上的注入读），
#: 删文件重试多（撞上读者手柄只能等它关掉）。
_RETRY_BASE_DELAY = 0.02
_RETRY_MAX_DELAY = 0.2
_READ_ATTEMPTS = 3
_UNLINK_ATTEMPTS = 5
_REPLACE_ATTEMPTS = 5

#: 命中记录落盘去抖：同一 topic 两次写盘至少隔 60s（内存缓存立即可见）。
HIT_WRITE_DEBOUNCE_SECONDS = 60.0
#: 命中写盘失败后的退避：1s→2s→4s…上限 30s（锁超时 / 磁盘错误时立即重试会
#: 烧满 CPU）；连续失败达到 MAX_HIT_WRITE_ATTEMPTS 次后放弃本批并只记一条 warning。
_FAIL_RETRY_SECONDS = 1.0
_FAIL_RETRY_MAX_SECONDS = 30.0
MAX_HIT_WRITE_ATTEMPTS = 5
#: v2f N3：自动来源要新建条目时，与已归档条目的关键词 Jaccard 达到该比例，
#: 视为同义改写（换说法绕过归档），丢弃这次新增。
ARCHIVE_DUP_RATIO = 0.6
#: 归档巡检最小间隔：无 topic 命中的轮次只做内存判断，不每轮读盘。
ARCHIVE_SWEEP_SECONDS = 60.0
#: 进程内 last_hit_at 缓存上限（按条目 id，超限丢最老的写入记录）。
_HIT_CACHE_LIMIT = 512


def memory_path(config_dir, instance_id: str, character_id: str) -> Path:
    """记忆文件路径：`<config_dir>/sessions[-实例]/<character_id>/memory.json`。

    与会话文件同目录（SessionStore 的实例后缀规则原样继承），不同角色、不同
    实例各记各的。
    """
    root = SessionStore(config_dir, instance_id).root
    return root / str(character_id) / "memory.json"


def parse_remember_command(text: str) -> str | None:
    """「记住[偏好/教训/话题]：…」开头 → 指令正文；非指令 → None。

    返回的是 ``RememberCommand``（str 子类，额外带 ``layer``）：老调用方继续把
    它当正文传给 ``ChatMemory.add``，层信息不会在调用链上丢失。空串与 None 必须
    区分：空串是"指令到了但没说要记什么"，None 是"这根本不是记忆指令"。
    """
    stripped = str(text or "").strip()
    for prefix, layer in _REMEMBER_LAYERS:
        if stripped.startswith(prefix):
            return RememberCommand(stripped[len(prefix):].strip(), layer)
    return None


def render_injection(
    entries: list[dict[str, Any]],
    char_limit: int = INJECT_CHAR_LIMIT,
    *,
    include_archived: bool = False,
) -> str:
    """把记忆条目渲染成 system 末尾的「关于用户的记忆」段；无条目 → 空串。

    选取优先级：``entry_weight`` 高者在前（批 10C W3：来源权威 × 稳定性 ×
    使用价值 × 分层衰减，见 ``memory_recall.entry_weight``；旧版是裸 hits）；
    段长有硬上限（`char_limit`），第一条放不下的条目处截断（"超出按权重/时间截"，
    不跳着拣短条目——顺序就是优先级）。上限本身没有放宽。
    v2b：默认**排除归档 topic**（后台提炼不再把归档条目喂回模型而静默复活）；
    显式 ``include_archived=True`` 才包含。
    v2d 边界：本函数是**旧注入段 / 后台提炼 prompt** 的渲染入口，v2d B5 的
    「另有 N 条未展开」只加在 ``memory_recall._render_entries``（每轮真正进对话的
    两条路）——在这里加提示会挤掉那条"预算只够一条"的既有语义，故留原样。
    """
    if not entries:
        return ""
    limit = max(200, int(char_limit))
    moment = datetime.now().astimezone()

    def _key(entry: dict[str, Any]) -> tuple:
        return (-entry_weight(entry, moment)[0], -_iso_sort_key(entry.get("updated_at")))

    section = _INJECT_HEADER
    for entry in sorted(entries, key=_key):
        if not include_archived and is_archived(entry, moment):
            continue
        text = str(entry.get("text", "")).strip()
        if not text:
            continue
        candidate = f"{section}\n- {text}"
        if len(candidate) > limit:
            break
        section = candidate
    return section


def _iso_sort_key(value) -> float:
    """ISO 时间戳 → 可比较的时间值；解析失败按 0（最老）。"""
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _clean_keyword_list(value: Any) -> list[str]:
    """ops / 条目里的 keywords → 去重、小写、≤MAX_KEYWORDS 的字符串列表。"""
    if not isinstance(value, list):
        return []
    cleaned: list[str] = []
    for item in value:
        token = str(item or "").strip().lower()
        if token and token not in cleaned:
            cleaned.append(token)
        if len(cleaned) >= MAX_KEYWORDS:
            break
    return cleaned


def _keyword_jaccard(left: str, right: str) -> float:
    """两条文本的关键词 Jaccard（与 ``extract_keywords`` 同一口径）。"""
    left_keywords = set(extract_keywords(left))
    right_keywords = set(extract_keywords(right))
    if not left_keywords or not right_keywords:
        return 0.0
    return len(left_keywords & right_keywords) / len(left_keywords | right_keywords)


def _duplicates_archived(
    text: str,
    entries: list[dict[str, Any]],
    moment: datetime,
) -> bool:
    """自动来源新增前检查：是否与某条已归档记忆是同义改写（v2f N3）。"""
    return any(
        is_archived(entry, moment)
        and _keyword_jaccard(text, str(entry.get("text", ""))) >= ARCHIVE_DUP_RATIO
        for entry in entries
    )


def _normalized_entry(
    entry: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """纯读副本：补 layer / keywords，并把超期 topic 标成 archived（不写盘）。"""
    item = dict(entry)
    item["layer"] = layer_of(item)
    keywords = _clean_keyword_list(item.get("keywords"))
    item["keywords"] = keywords or extract_keywords(item.get("text", ""))
    if item["layer"] == "topic" and not item.get("archived") and is_archived(item, now):
        item["archived"] = True
    return item


def injection_text(
    enabled: bool,
    config_dir,
    instance_id: str,
    character_id: str,
    *,
    user_text: str | None = None,
    turn_index: int = 2,
    seen: frozenset[str] | set[str] | None = None,
    now: datetime | None = None,
) -> str:
    """生成注入段的总入口：`chat_memory_enabled` 关 / 无记忆 / 读不到 → 空串。

    默认只返回 user 快照；**不再暂存条目**（v2b：暂存会把 A 会话的记忆串进
    同一线程上 B 会话的注入）。需要按需命中的调用方改用
    ``memory_payload`` + ``build_messages(memory_payload=...)``。
    显式传 ``user_text`` 时直接返回「user 快照 + 命中」两段，便于测试/其它
    调用方一次拿全（旧签名继续可用）。

    纯读（只拿本地 I/O 窄锁，不碰写者的宽锁与跨进程锁）：读者要么看到旧快照、
    要么看到新快照，永远不会看到半截文件（写入走原子替换）。
    """
    if not enabled:
        return ""
    from . import memory_binding

    memory = ChatMemory(
        memory_path(config_dir, instance_id, character_id),
        service=memory_binding.current(),
        persona_id=memory_binding.persona_scope(character_id),
    )
    entries = memory.load()
    dismissed = memory.load_decisions().dismissed
    user_section = render_user_snapshot(entries, now=now, dismissed=dismissed)
    if user_text is None:
        return user_section
    result = recall(entries, str(user_text), seen=seen, now=now, turn_index=turn_index,
                    dismissed=dismissed)
    return "\n\n".join(part for part in (user_section, result.text) if part)


@dataclass
class MemoryPayload:
    """一轮对话要注入的记忆快照（显式传参，替代已删除的线程暂存）。

    ``text`` 是 system 末尾的 user 层快照；``entries`` 是全量条目（按需命中用）；
    ``session_key`` 是 ``_SEEN`` 的命名空间（记忆文件路径）；``note_hits`` 是
    命中回写回调（通常是 ``ChatMemory.note_recalled``）。

    ``dismissed`` 是「都留着」的裁决集合（``conflict_key`` 集合）：它在
    ``memory_payload()`` 里**读一次**，一路传到 ``recall`` 的命中段渲染
    （user 段的提示在 ``memory_payload()`` 内渲染 ``text`` 时就已用同一份）。
    """

    text: str = ""
    entries: list[dict[str, Any]] = field(default_factory=list)
    session_key: str = ""
    note_hits: Callable[[list[str]], Any] | None = None
    dismissed: frozenset[str] = frozenset()
    #: 温层里那一段近期纪要（日/周/月）的渲染文本；没有纪要时是空串。它**已经**
    #: 拼进 ``text`` 的尾部（否则没人会去读第二个字段），单独留一份是为了让调用方
    #: 与用例能分别量"热段"和"纪要段"各自占了多少预算。
    digest_text: str = ""


def memory_payload(
    memory: "ChatMemory",
    enabled: bool,
    *,
    char_limit: int = USER_CHAR_LIMIT,
) -> MemoryPayload:
    """纯读地生成一轮注入快照：不暂存、不写盘。

    Q4 的**唯一**读盘点（§7.5.4，P1-a ①）：先 ``load_decisions()`` 读一次，再把
    同一份 ``dismissed`` 分发给两条路——
    （a）``render_user_snapshot(..., dismissed=)`` 生成 ``payload.text``；
    （b）``MemoryPayload.dismissed`` → ``build_messages → augment_for_turn →
    recall``（命中段）。**只给 recall 传、不传 user 段**会让用户的「都留着」在
    恒定注入段永远不生效，而且不报错。

    本批追加（三层存储）：温层里的**近期日/周/月纪要**拼在 ``text`` 尾部。它只在
    纪要目录真的存在（也就是真的聊过天并被后台刷新过）时才出现，所以没有纪要的
    用户目录里 ``payload.text`` 与本批之前逐字节相同（用例
    ``test_digest_store_absent_keeps_payload_byte_identical`` 钉着）。两段各有
    自己的硬上限（``HOT_CHAR_LIMIT`` / ``WARM_DIGEST_CHAR_LIMIT``），总量
    ``memory_tiers.INJECT_TOTAL_CHAR_LIMIT`` 不随历史增长。
    """
    if not enabled:
        return MemoryPayload()
    entries = memory.load()
    if not entries:
        return MemoryPayload(session_key=str(memory.path))
    dismissed = memory.load_decisions().dismissed
    hot_text = render_user_snapshot(
        entries, char_limit=char_limit, dismissed=dismissed)
    digest_text = _warm_digest_block(memory)
    text = "\n\n".join(part for part in (hot_text, digest_text) if part)
    return MemoryPayload(
        text=text,
        entries=entries,
        session_key=str(memory.path),
        note_hits=memory.note_recalled,
        dismissed=dismissed,
        digest_text=digest_text,
    )


def _warm_digest_block(memory: "ChatMemory") -> str:
    """温层纪要段（纯读、有界、失败静默）。

    读一次 ``.memory-digest/digests.json``（mtime+size 缓存），挑在近期窗口内的
    那几条渲染成一段。任何异常都只是"这一段没有"，绝不打断对话路径。
    """
    try:
        records = DigestStore(memory.path.parent).warm()
    except Exception:  # noqa: BLE001 - 纪要段是旁路，读失败就当没有
        log.warning("记忆纪要读取失败（本轮不注入纪要段）: %s", memory.path.parent)
        return ""
    if not records:
        return ""
    return render_digest_block(records)


def _fail_retry_delay(failures: int) -> float:
    """连续失败次数 → 退避秒数（1s→2s→4s…，上限 30s）。"""
    exponent = max(1, int(failures)) - 1
    return min(_FAIL_RETRY_SECONDS * (2 ** exponent), _FAIL_RETRY_MAX_SECONDS)


class _HitWriteQueue:
    """按记忆文件路径共享的命中写盘队列：GUI 线程只入队，daemon 线程单飞落盘。

    合并去重：同一 topic 在排队期间被多次命中只保留最新时间；同一 topic 两次
    落盘至少间隔 ``HIT_WRITE_DEBOUNCE_SECONDS``（内存缓存立即更新）。
    归档巡检（超期 topic 写 ``archived=True``）由 ``sweep_archive`` / 低频巡检
    触发，是一次性变更，不受命中去抖限制。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._cond = threading.Condition()
        self._pending: dict[str, datetime] = {}
        self._cache: dict[str, datetime] = {}
        self._last_write: dict[str, float] = {}
        self._last_sweep: float | None = None
        self._sweep_moment: datetime | None = None
        self._force = False
        self._forced_batch = False
        self._thread: threading.Thread | None = None
        self._failures = 0
        self._last_digest_refresh: float | None = None
        self._clock: Callable[[], datetime] = lambda: datetime.now().astimezone()

    # ------------------------------------------------------------ 入队 / 查询
    def record(
        self,
        ids: set[str],
        moment: datetime,
        clock: Callable[[], datetime],
    ) -> None:
        with self._cond:
            self._clock = clock
            for entry_id in ids:
                self._pending[entry_id] = moment
                self._cache.pop(entry_id, None)
                self._cache[entry_id] = moment
            while len(self._cache) > _HIT_CACHE_LIMIT:
                self._cache.pop(next(iter(self._cache)))
            # 首轮巡检立即到期（不依赖进程 uptime 是否已过 60s）；之后低频。
            if (self._last_sweep is None
                    or time.monotonic() - self._last_sweep >= ARCHIVE_SWEEP_SECONDS):
                self._sweep_moment = moment
            if not self._pending and self._sweep_moment is None:
                return  # 空命中且不在巡检窗口：不启动线程
            self._ensure_thread_locked()
            self._cond.notify_all()

    def request_sweep(self, moment: datetime) -> None:
        with self._cond:
            self._sweep_moment = moment
            self._ensure_thread_locked()
            self._cond.notify_all()

    def cached_hits(self) -> dict[str, datetime]:
        with self._cond:
            return dict(self._cache)

    def flush(self, timeout: float = 5.0) -> bool:
        """强制忽略去抖把排队命中/巡检写盘，并等到 worker 退出（测试用）。"""
        with self._cond:
            self._force = True
            self._ensure_thread_locked()
            self._cond.notify_all()
            deadline = time.monotonic() + max(0.0, float(timeout))
            while self._thread is not None and self._thread.is_alive():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    # ------------------------------------------------------------ worker
    def _ensure_thread_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="chat-memory-hit-write")
        self._thread.start()

    def _run(self) -> None:
        while True:
            with self._cond:
                work = self._collect_locked()
                if work is None:
                    self._thread = None
                    self._cond.notify_all()
                    return
            succeeded = None
            try:
                succeeded = self._write_batch(*work)
            except Exception:  # noqa: BLE001 - 命中记录失败只记日志
                # v2f L1：失败不在这里打完整 traceback；退避重试，连续失败到
                # MAX_HIT_WRITE_ATTEMPTS 次后由下面统一记一条 warning 并放弃本批。
                succeeded = None
            forced = self._forced_batch
            with self._cond:
                now = time.monotonic()
                if succeeded is True:
                    # L1：只有真正落盘才进入 60s 去抖窗口。
                    for entry_id in work[0]:
                        self._last_write[entry_id] = now
                if succeeded is not None:
                    # 巡检已处理（含"无变化"）：同样进入 60s 低频窗口。
                    if work[1] is not None:
                        self._last_sweep = now
                    self._failures = 0
                else:
                    # 失败不置 _last_write（否则该命中 60s 内不再重试）；
                    # ``False``（条目已不存在/巡检无变化）是"无需写盘"，不是失败。
                    self._failures += 1
                    if self._failures >= MAX_HIT_WRITE_ATTEMPTS:
                        log.warning(
                            "对话记忆命中记录连续 %d 次写盘失败，放弃本批: %s",
                            self._failures, self.path)
                        self._failures = 0
                    else:
                        for entry_id, moment in work[0].items():
                            self._pending.setdefault(entry_id, moment)
                        if work[1] is not None and (
                                self._sweep_moment is None
                                or work[1] > self._sweep_moment):
                            self._sweep_moment = work[1]
                        self._cond.wait(
                            timeout=_fail_retry_delay(self._failures))
                self._cond.notify_all()
            if succeeded is True and not forced:
                # 日/周/月纪要的**唯一**刷新点：同一条 daemon 线程、真正的后台
                # （GUI 线程零磁盘写这条纪律不破），且每 ``DIGEST_REFRESH_SECONDS``
                # 才真的跑一次。强制冲刷（``flush()``：测试与退出收口）不额外做
                # 派生工作——那条路径上多写一份文件只会把退出拖长。
                self._maybe_refresh_digests()

    def _maybe_refresh_digests(self) -> None:
        """低频刷新近期会话的日/周/月纪要（失败只记日志，绝不抛出）。"""
        now = time.monotonic()
        if (self._last_digest_refresh is not None
                and now - self._last_digest_refresh < DIGEST_REFRESH_SECONDS):
            return
        self._last_digest_refresh = now
        try:
            DigestStore(self.path.parent).refresh()
        except Exception:  # noqa: BLE001 - 摘要是派生数据，失败下一轮自愈
            log.exception("记忆纪要刷新失败（已静默）: %s", self.path.parent)

    def _collect_locked(self) -> tuple[dict[str, datetime], datetime | None] | None:
        while True:
            now = time.monotonic()
            if self._force:
                ids = dict(self._pending)
                self._pending.clear()
                sweep = self._sweep_moment
                self._sweep_moment = None
                self._force = False
                self._forced_batch = True
                return (ids, sweep) if (ids or sweep is not None) else None
            self._forced_batch = False
            ready: dict[str, datetime] = {}
            wait_for: float | None = None
            for entry_id, moment in self._pending.items():
                last = self._last_write.get(entry_id)
                if last is None or now - last >= HIT_WRITE_DEBOUNCE_SECONDS:
                    ready[entry_id] = moment
                else:
                    remain = HIT_WRITE_DEBOUNCE_SECONDS - (now - last)
                    wait_for = remain if wait_for is None else min(wait_for, remain)
            if ready or self._sweep_moment is not None:
                for entry_id in ready:
                    self._pending.pop(entry_id, None)
                sweep = self._sweep_moment
                self._sweep_moment = None
                return ready, sweep
            if not self._pending:
                return None
            self._cond.wait(timeout=wait_for if wait_for is not None else 1.0)

    def _write_batch(
        self,
        ids: dict[str, datetime],
        sweep_moment: datetime | None,
    ) -> bool | None:
        from . import memory_binding

        # 命中计数是本地排序启发式（服务模式只在进程内记），构造点仍要走同一个绑定：
        # 命中写回不该悄悄回到文件模式。
        memory = ChatMemory(
            self.path, clock=self._clock, service=memory_binding.current())
        return memory._apply_hit_batch(ids, sweep_moment)


_HIT_QUEUES: dict[Path, _HitWriteQueue] = {}
_HIT_QUEUES_LOCK = threading.Lock()


def _hit_queue_for(path: Path | str) -> _HitWriteQueue:
    key = _resolved(path)
    with _HIT_QUEUES_LOCK:
        queue = _HIT_QUEUES.get(key)
        if queue is None:
            queue = _HitWriteQueue(key)
            _HIT_QUEUES[key] = queue
        return queue


def _cached_hits(path: Path) -> dict[str, datetime]:
    key = _resolved(path)
    with _HIT_QUEUES_LOCK:
        queue = _HIT_QUEUES.get(key)
    return queue.cached_hits() if queue is not None else {}


def flush_pending_hits(timeout: float = 2.0) -> int:
    """退出收口：冲刷本进程所有记忆文件的命中/归档队列。

    ``timeout`` 是全部队列共享的总预算；超时/单队列异常只记日志、绝不抛出
    （退出收尾必须尽力而为）。返回干净收口的队列数。生产调用点是
    ``pet/app.py`` 的 aboutToQuit 收口（L2：否则去抖窗口内的命中随 daemon
    线程一起丢弃）。
    """
    with _HIT_QUEUES_LOCK:
        queues = list(_HIT_QUEUES.values())
    if not queues:
        return 0
    deadline = time.monotonic() + max(0.0, float(timeout))
    clean = 0
    for queue in queues:
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0.0:
            log.warning("对话记忆命中队列退出前预算耗尽: %s", queue.path)
            continue
        try:
            if queue.flush(remaining):
                clean += 1
            else:
                log.warning("对话记忆命中队列退出前未写完: %s", queue.path)
        except Exception:  # noqa: BLE001 - 退出路径只记日志
            log.exception("对话记忆命中队列退出前冲刷失败: %s", queue.path)
    return clean


class ChatMemory:
    """按角色的对话全局记忆管理器（存储纪律见模块 docstring，照抄 proactive_memory）。"""

    def __init__(
        self,
        path: Path | str,
        *,
        clock: Callable[[], datetime] | None = None,
        max_entries: int = MAX_ENTRIES,
        max_total_chars: int = MAX_TOTAL_CHARS,
        lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
        service: "MemoryService | None" = None,
        persona_id: str = "",
        legacy_stopped: bool = False,
    ) -> None:
        self.path = _resolved(path)
        #: 服务在场时是唯一持久读写通道。没有服务时，仅未绑定、未迁移的根可用旧文件。
        self._service = service
        #: 角色私有作用域的身份（服务端按 scope=persona + 这个 id 隔离）。
        #: 缺省取 `<角色目录>/memory.json` 的目录名；显式给就以显式给的为准。
        self.persona_id = str(persona_id or "")
        if service is not None and not self.persona_id:
            self.persona_id = self.path.parent.name
        #: 命中时间在服务模式下的进程内缓存：命中次数是**本地排序启发式**，
        #: 不是权威事实，所以它不落服务（见 `note_recalled`）。
        self._hits_local: dict[str, datetime] = {}
        self._legacy_stopped = bool(legacy_stopped)
        self._clock = clock or (lambda: datetime.now().astimezone())
        self.max_entries = max(1, int(max_entries))
        self.max_total_chars = max(MAX_ENTRY_CHARS, int(max_total_chars))
        self._lock_timeout_ms = max(1, int(lock_timeout_ms))
        self._lock = _lock_for(self.path)
        self._io_lock = _io_lock_for(self.path)
        self._lock_file = lock_path_for(self.path)
        #: 上次 ``clear()`` 的失败说明（空串 = 全清）。UI 用它区分「拿不到锁」与
        #: 「``.dream/`` 残留」，不许把两者混成一句「已清空」（§9.4）。
        self.last_clear_detail = ""
        #: 上次写入的拒绝代码（v2d B7）：``""`` = 没被拒 / ``REJECT_CREDENTIAL`` = 命中
        #: 凭据闸。``add`` / ``apply_ops`` 每次进来先清空，调用方在拿到 ``None`` /
        #: ``False`` 之后读它，才能把「有凭据所以不写」与「文件被占用」分开说。
        #: **只当提示用**：它是实例属性而非线程局部状态，多线程共享同一实例时可能
        #: 读到别的写者的码（模块 docstring「并发口径」）。别据此改数据。
        self.last_reject = ""

    def _legacy_blocked(self) -> bool:
        from . import memory_binding

        return self._legacy_stopped or memory_binding.legacy_blocked(self.path)

    # ------------------------------------------------------------ 读
    def _retry_with_narrow_lock(self, step: Callable[[], Any], *, attempts: int) -> Any:
        """窄锁内只做一次 ``step``；瞬时共享冲突在**锁外**退避重试（口径与
        proactive_memory._retry_with_narrow_lock 相同：退避期间没有文件操作，
        把锁一起睡掉只是让 GUI 读者陪睡）。"""
        delay = _RETRY_BASE_DELAY
        for attempt in range(1, attempts + 1):
            with self._io_lock:
                try:
                    return step()
                except OSError as exc:
                    if attempt >= attempts or not _is_replace_conflict(exc):
                        raise
            time.sleep(delay)
            delay = min(delay * 2, _RETRY_MAX_DELAY)
        raise AssertionError(f"重试循环不可达（attempts={attempts}）")

    # ------------------------------------------------------------ 记忆服务（单写者）
    #
    # 服务模式下的两个唯一端口：读走 `_service_entries_strict`，写走 `_write` 的
    # 服务分支。其余方法（add / apply_ops / update_layer / set_archived / remove /
    # clear …）**一行都不用改语义**：它们照旧在那个端口上做"读→改→写"，
    # 只是落点从一份 JSON 变成服务端的一次次 mutation（每次一个事务、单一写者）。
    def _service_kwargs(self) -> dict[str, Any]:
        return {"scope": SCOPE_PERSONA, "persona_id": self.persona_id}

    def _service_entries_strict(self) -> list[dict[str, Any]] | None:
        """服务端读；**读失败返回 None**（与 `_read_entries_strict` 同一口径）。"""
        service = self._service
        if service is None:
            return []
        try:
            # 读面**不**限定 scope：`scope=None` + `persona_id` 让服务端按可见性规则
            # 返回"共享的用户偏好 + 这个角色私有的事实"（§15.2：userProfile 共享、
            # 人设 personaId 私有）。写面仍只写 persona 域——一条角色里的观察不许
            # 自己变成"用户的真实经历"。
            page = service.query(
                limit=max(1, int(self.max_entries) * 2),
                include_archived=True,
                persona_id=self.persona_id,
            )
        except MemoryServiceError as exc:
            log.warning("对话记忆服务读取失败: %s (%s)", self.path, exc)
            return None
        return records_to_legacy_entries(page.entries)

    def _service_add_entry(
        self,
        entry: dict[str, Any],
        *,
        origin: str,
    ) -> bool:
        """把一条（本地形状的）条目写进服务。返回是否真的写成功。"""
        service = self._service
        if service is None:
            return False
        text = str(entry.get("text") or "")
        if not text:
            return False
        draft = MemoryDraft(
            scope=SCOPE_PERSONA,
            scope_id=self.persona_id,
            kind=kind_for_layer(entry.get("layer")),
            text=text,
            origin=origin,
            source_refs=[legacy_source_ref("chat", digest=str(entry.get("source_digest") or ""))],
            pinned=bool(entry.get("pinned")),
            observed_at=str(entry.get("observed_at") or ""),
            source_digest=str(entry.get("source_digest") or ""),
            source_path=str(entry.get("source_path") or ""),
        )
        try:
            reply = service.mutate(operation="add", draft=draft)
        except MemoryServiceError as exc:
            log.warning("对话记忆写入失败（服务不可用）: %s (%s)", self.path, exc)
            return False
        if reply.outcome == "refused":
            self.last_reject = _reject_code(reply.reason)
            log.warning(
                "记忆写入被服务端拒绝（未落盘、未回显原文）: reason=%s detail=%s path=%s",
                reply.reason, reply.detail, self.path)
            return False
        if reply.outcome == "conflict":
            # 同一个 id 的 CAS 失配：这是调用方的错，不是"写成功"。
            log.warning("对话记忆写入冲突（revision 已变）: %s", self.path)
            return False
        if entry.get("archived") and reply.entry is not None:
            # 旧 API 允许"直接写一条已归档的条目"（dream 归档走这条路）。
            return self._service_mutate(
                OP_ARCHIVE, entry_id=reply.entry.id, expected=reply.entry.revision)
        return True

    def _service_mutate(
        self,
        operation: str,
        *,
        entry_id: str,
        expected: int | None = None,
    ) -> bool:
        service = self._service
        if service is None:
            return False
        try:
            reply = service.mutate(
                operation=operation,
                entry_id=entry_id,
                expected_revision=expected,
            )
        except MemoryServiceError as exc:
            log.warning("对话记忆服务写入失败: %s (%s)", self.path, exc)
            return False
        if reply.outcome == "refused":
            self.last_reject = _reject_code(reply.reason)
            log.warning("记忆操作被服务端拒绝: reason=%s path=%s", reply.reason, self.path)
            return False
        return reply.outcome in ("applied", "replayed")

    def _service_add(
        self,
        text: str,
        *,
        keywords: list[str],
        explicit_layer: str | None,
        source: str,
    ) -> tuple[dict[str, Any], bool] | None:
        """`add()` 的服务分支：一次 mutation 就够，不走本地读改写。"""
        service = self._service
        if service is None:
            return None
        layer = explicit_layer or DEFAULT_LAYER
        entry = {
            "id": "",
            "text": text,
            "source": str(source or "manual"),
            "layer": layer,
            "keywords": keywords,
            "created_at": self._clock().isoformat(),
            "updated_at": self._clock().isoformat(),
            "hits": 1,
        }
        origin = ORIGIN_EXTRACTED if str(source or "") == "auto" else ORIGIN_EXPLICIT_USER
        draft = MemoryDraft(
            scope=SCOPE_PERSONA,
            scope_id=self.persona_id,
            kind=kind_for_layer(layer),
            text=text,
            origin=origin,
            source_refs=[legacy_source_ref("chat")],
        )
        try:
            reply = service.mutate(operation="add", draft=draft)
        except MemoryServiceError as exc:
            self.last_reject = REJECT_SERVICE_UNAVAILABLE
            log.warning("对话记忆写入失败（服务不可用）: %s (%s)", self.path, exc)
            return None
        if reply.outcome == "refused":
            self.last_reject = _reject_code(reply.reason)
            log.warning(
                "记忆写入被服务端拒绝（未落盘、未回显原文）: reason=%s detail=%s source=%s path=%s",
                reply.reason, reply.detail, str(source or "manual"), self.path)
            return None
        if reply.outcome == "conflict":
            log.warning("对话记忆写入冲突（revision 已变）: %s", self.path)
            return None
        if reply.entry is None:
            log.warning("对话记忆写入回执缺少条目: %s", self.path)
            return None
        entry["id"] = reply.entry.id
        entry["revision"] = reply.entry.revision
        entry["created_at"] = reply.entry.created_at or entry["created_at"]
        entry["updated_at"] = reply.entry.updated_at or entry["updated_at"]
        created = reply.outcome == "applied"
        if layer == "topic":
            entry["last_hit_at"] = entry["updated_at"]
        return entry, created

    def _service_remove(self, entry_id: str) -> bool:
        """`remove()` 的服务分支：显式删除 = 彻底删除（留墓碑，正文清空）。"""
        return self._service_mutate(OP_PURGE, entry_id=str(entry_id))

    def _service_clear(self) -> bool:
        """`clear()` 的服务分支：把这个角色域内每一条都彻底删除，再清整理旁路目录。"""
        service = self._service
        if service is None:
            return False
        entries = self._service_entries_strict()
        if entries is None:
            self.last_clear_detail = "记忆服务读不到，本次没有清空"
            return False
        ok = True
        for entry in entries:
            ok &= self._service_mutate(
                OP_PURGE, entry_id=str(entry.get("id")), expected=entry.get("revision"))
        dream_gone, detail = self._remove_dream_dir()
        problems = []
        if not ok:
            problems.append("有记忆条目没能删除（服务端拒绝）")
        if not dream_gone:
            problems.append(detail or "整理记录未能完全删除")
        self.last_clear_detail = "；".join(problems)
        return bool(ok and dream_gone)

    def _write_via_service(self, entries: list[dict[str, Any]]) -> bool:
        """把"读→改→写"算出来的新列表翻成服务端操作（按文本对齐，不认本地 id）。

        为什么按文本对齐：本地条目 id 由本进程 `uuid4` 生成，服务端 id 是它自己算的
        （`mem:<digest>`）。两者的**共同身份就是那条文本**（同 scope 同 kind 同文本
        就是同一条记忆，去重规则本来如此），所以整表写入用文本对齐才不会把
        "同一条记忆"当成两条。
        """
        service = self._service
        if service is None:
            return False
        before = self._service_entries_strict()
        if before is None:
            return False
        old_by_text = {str(item.get("text") or ""): item for item in before}
        new_texts = {str(item.get("text") or "") for item in entries}
        ok = True
        # ① 封存 / 复活：只看匹配上的条目（文本没变，状态变了）
        for entry in entries:
            old = old_by_text.get(str(entry.get("text") or ""))
            if old is None:
                continue
            if bool(entry.get("archived")) == bool(old.get("archived")):
                continue
            ok &= self._service_mutate(
                OP_ARCHIVE if entry.get("archived") else OP_RESTORE,
                entry_id=str(old.get("id")),
                expected=old.get("revision"),
            )
        # ①b 换层（fact↔lesson↔topic）：文本没变、种类变了，是一条 revise 而不是新条目
        for entry in entries:
            old = old_by_text.get(str(entry.get("text") or ""))
            if old is None or layer_of(entry) == layer_of(old):
                continue
            draft = MemoryDraft(
                scope=SCOPE_PERSONA,
                scope_id=self.persona_id,
                kind=kind_for_layer(entry.get("layer")),
                text=str(entry.get("text") or ""),
                origin=ORIGIN_EXPLICIT_USER,
                source_refs=[legacy_source_ref("chat")],
                pinned=bool(entry.get("pinned")),
            )
            try:
                reply = service.mutate(
                    operation="revise",
                    draft=draft,
                    entry_id=str(old.get("id")),
                    expected_revision=old.get("revision"),
                )
            except MemoryServiceError as exc:
                log.warning("对话记忆换层失败: %s (%s)", self.path, exc)
                ok = False
                continue
            if reply.outcome not in ("applied", "replayed"):
                log.warning("对话记忆换层被拒绝: outcome=%s path=%s", reply.outcome, self.path)
                ok = False
        # ② 新增（自动提炼走这里：origin=extracted，落 persona 域，不是"用户的真实经历"）
        for entry in entries:
            if str(entry.get("text") or "") in old_by_text:
                continue
            origin = ORIGIN_EXTRACTED if str(entry.get("source") or "") == "auto" else ORIGIN_EXPLICIT_USER
            ok &= self._service_add_entry(entry, origin=origin)
        # ③ 彻底删除（旧 `remove()` 的语义就是真删）
        for text, old in old_by_text.items():
            if text in new_texts:
                continue
            ok &= self._service_mutate(
                OP_PURGE, entry_id=str(old.get("id")), expected=old.get("revision"))
        return ok

    def _read_entries_strict(self) -> list[dict[str, Any]] | None:
        """读当前记忆列表；**"读失败"与"不存在/合法空/损坏"严格区分**。

        - 返回 list：文件不存在、内容合法（含空 entries）、或内容损坏——损坏是
          "盘上就是这个内容"，按既有口径回退空列表、不重试；
        - 返回 None：**读取失败**（瞬时共享冲突重试耗尽 / 真 OSError）——读改写链
          （add/remove）据此知道"盘上有没有旧记忆"是未知的，必须放弃本次修改；
          纯读路径（load）把 None 降级成空列表展示，降级结果绝不进读改写链。
        """
        if self._service is not None:
            return self._service_entries_strict()
        if self._legacy_blocked():
            log.warning("对话记忆以 Harness 为准，旧 %s 不再作为读写来源", self.path)
            return None
        try:
            if not self.path.is_file():
                return []
        except OSError as exc:
            # 探测失败（stat 报 EACCES/EIO/WinError 5/32…）不是"没有记忆"而是"读不到"。
            log.warning("对话记忆存在性探测失败: %s (%s)", self.path, exc)
            return None
        try:
            text = self._retry_with_narrow_lock(
                lambda: self.path.read_text(encoding="utf-8"), attempts=_READ_ATTEMPTS)
        except FileNotFoundError:
            return []  # 读之前被清空：目标状态就是"没有记忆"
        except OSError as exc:
            log.warning("对话记忆读取失败: %s (%s)", self.path, exc)
            return None
        except ValueError:
            return []  # UnicodeDecodeError ⊂ ValueError：文件在但不是合法 utf-8
        try:
            raw = json.loads(text)
        except ValueError:
            return []
        if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
            return [item for item in raw["entries"] if isinstance(item, dict)]
        return []

    def load(self) -> list[dict[str, Any]]:
        """读取记忆列表（新条目在前）。纯读，只与"本地正在写盘"互斥一瞬间。

        老条目在返回的副本上补 ``layer=fact`` 与现场 bigram ``keywords``；
        **不写盘**，盘上文件保持原样（无迁移）。进程内已记录、尚未落盘的命中
        （``note_recalled`` 去抖窗口内的 ``last_hit_at``）在副本上先行生效。
        """
        entries = self._read_entries_strict()
        moment = self._clock()
        # 服务模式下命中时间只在进程内（`note_recalled` 不落服务），本地文件那套缓存
        # 不属于这条路径，混用会把"上一次运行的文件命中"当成这一轮的。
        cached = dict(self._hits_local) if self._service is not None else _cached_hits(self.path)
        loaded: list[dict[str, Any]] = []
        for entry in entries or []:
            item = dict(entry)
            hit = cached.get(str(item.get("id", "")))
            # P5（§3）：去抖窗口内的命中在副本上也对所有层生效，否则 GUI 侧
            # 看到的活跃时间与盘上不一致（fact 封存判定会拿旧值）。
            if hit is not None:
                item["last_hit_at"] = hit.isoformat()
            loaded.append(_normalized_entry(item, now=moment))
        return loaded

    def load_raw(self) -> "list[dict[str, Any]] | None":
        """严格读**原始盘面**（不补 layer/keywords、不标超期归档）。

        dream 的快照必须基于这一份：``load()`` 会补字段并把超期 topic 标成
        archived，用归一化副本当快照会把没写盘的东西写进快照（§9.1）。
        返回 ``None`` = 读失败；``[]`` = 不存在/空/损坏（四种情况不可区分）。
        """
        return self._read_entries_strict()

    def load_grouped(self) -> dict[str, list[dict[str, Any]]]:
        """按四层分组读取；组内按 updated_at 倒序，四个键恒存在。"""
        groups: dict[str, list[dict[str, Any]]] = {layer: [] for layer in LAYERS}
        for entry in self.load():
            groups[layer_of(entry)].append(entry)
        for items in groups.values():
            items.sort(
                key=lambda entry: (
                    _iso_sort_key(entry.get("updated_at")),
                    str(entry.get("id", "")),
                ),
                reverse=True,
            )
        return groups

    # ------------------------------------------------------------ 跨进程锁
    def _try_file_lock(self, qlock: QLockFile) -> bool:
        """尝试取跨进程锁；取不到只告警并返回 False，调用方必须放弃本次修改。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("对话记忆锁目录创建失败: %s (%s)", self.path.parent, exc)
            return False
        if qlock.tryLock(self._lock_timeout_ms):
            return True
        log.warning("对话记忆跨进程锁获取超时（%dms），本次不修改记忆: %s",
                    self._lock_timeout_ms, self.path)
        return False

    # ------------------------------------------------------------ 写
    def add(
        self,
        text: str,
        source: str = "manual",
        *,
        layer: str | None = None,
    ) -> tuple[dict[str, Any], bool] | None:
        """新增/刷新一条记忆（读→改→写整体跨进程互斥）。

        ``layer`` 缺省时从 ``RememberCommand`` 或完整「记住…：」文本里取；再缺省
        按 ``fact``。返回 ``(entry, created)``：``created=False`` 表示同一文本已
        在记忆里（去重：updated_at 刷新 + hits+1，不新增条目）。返回 None：文本
        为空、被拒绝，或无法确认写入（包括服务不可用、读写失败或锁冲突）。

        v2d B7：``credential_kind(raw)`` 命中即拒写，并把模式名留在日志里（不含
        原文）、把 ``last_reject`` 置成 ``REJECT_CREDENTIAL``；调用方据此说人话，
        而不是把它混成「记忆文件正被占用」。
        """
        self.last_reject = ""
        layer_hint = layer or getattr(text, "layer", None)
        raw = str(text or "").strip()
        if not layer_hint:
            parsed = parse_remember_command(raw)
            if parsed is not None:
                layer_hint = getattr(parsed, "layer", None)
                raw = str(parsed).strip()
        raw = raw[:MAX_ENTRY_CHARS]
        if not raw:
            return None
        kind = credential_kind(raw)
        if kind is not None:
            self.last_reject = REJECT_CREDENTIAL
            log.warning(
                "记忆写入被凭据闸拒绝（未落盘、未回显原文）: pattern=%s source=%s path=%s",
                kind, str(source or "manual"), self.path)
            return None
        if self._service is None and self._legacy_blocked():
            self.last_reject = REJECT_SERVICE_UNAVAILABLE
            return None
        explicit_layer = normalize_layer(layer_hint) if layer_hint else None
        keywords = extract_keywords(raw)
        if self._service is not None:
            return self._service_add(
                raw, keywords=keywords, explicit_layer=explicit_layer, source=source)
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return None
            try:
                entries = self._read_entries_strict()
                if entries is None:
                    if self._legacy_blocked():
                        self.last_reject = REJECT_SERVICE_UNAVAILABLE
                    log.warning("对话记忆读取失败，本次不修改记忆: %s", self.path)
                    return None
                now = self._clock().isoformat()
                for entry in entries:
                    if str(entry.get("text", "")) == raw:
                        entry["updated_at"] = now
                        entry["hits"] = int(entry.get("hits", 0) or 0) + 1
                        # P1（SPEC-v2c-dream §3）：``add`` 是唯一的手动通道
                        # （``apply_ops`` 从不调用它，提炼只走 ``apply_ops``），
                        # 所以「用户又钉了一遍」必须让条目真的变成 manual——
                        # 否则一条自动提炼出来的 auto 条目重钉后仍是 auto，
                        # dream 会把它当自动条目合并/吸收，用户以为钉住了却没有。
                        entry["source"] = "manual"
                        if explicit_layer is not None:
                            entry["layer"] = explicit_layer
                        else:
                            entry["layer"] = layer_of(entry)
                        entry["keywords"] = (
                            _clean_keyword_list(entry.get("keywords")) or keywords
                        )
                        # P4（§3）：手动重钉 = 复活。手动通道的任何重钉都清软封存，
                        # 不区分有没有显式 layer——否则「没有 layer 的普通 fact」
                        # 重钉一条已封存条目时 archived 标记会保留，用户「重新说了
                        # 一遍」这个显式动作就失效了。``is_archived`` 对**显式**
                        # archived 的尊重不受影响（这里改的是"用户主动重钉"这条通道）。
                        entry.pop("archived", None)
                        entry.pop("archived_at", None)
                        entry.pop("archived_reason", None)
                        if layer_of(entry) == "topic":
                            # topic 仍顺带刷活跃时间（既有语义，§3-P4 保留那三行）
                            entry["last_hit_at"] = now
                        entries.remove(entry)
                        entries.insert(0, entry)
                        # v2f L5：去重刷新也要走限额，否则盘上超预算的老条目
                        # 会一直停在超限状态（旧实现直接 return 跳过了淘汰）。
                        self._enforce_limits(entries, protected=(entry,))
                        return (entry, False) if self._write(entries) else None
                entry_layer = explicit_layer or DEFAULT_LAYER
                entry = {
                    "id": uuid.uuid4().hex,
                    "text": raw,
                    "source": str(source or "manual"),
                    "layer": entry_layer,
                    "keywords": keywords,
                    "created_at": now,
                    "updated_at": now,
                    "hits": 1,
                }
                if entry_layer == "topic":
                    entry["last_hit_at"] = now
                entries.insert(0, entry)
                self._enforce_limits(entries, protected=(entry,))
                return (entry, True) if self._write(entries) else None
            finally:
                qlock.unlock()

    def apply_ops(self, ops: list[dict[str, Any]], source: str = "auto") -> bool:
        """合并一批记忆操作（档 B 自动提炼；读→改→写整体跨进程互斥，一次落盘）。

        逐条按序应用：
        - ADD：按文本归一去重（与 add() 同源）——命中 hits+1 + updated_at 刷新
          （source 保持原值：手动钉过的条目被自动提炼再提到，仍是 manual）；
        - UPDATE：命中 = 同 ADD 命中（重申）；未命中按 ADD；
        - FORGET：按文本命中**软封存**（v2d P2-4，见下）；未命中忽略。

        v2a：ops 可带 ``layer``（fact/lesson/topic，缺省 fact）与 ``keywords``
        （≤6，缺省现场 bigram 兜底）。老格式无这两个字段，按 fact + 现场提取兼容；
        自动提炼重申已有条目时不覆盖原层（发版终审起对自动来源恒成立，避免把
        user 偏好降级成 fact）。

        v2c：``source != "manual"`` 时，已归档或隐式超期的条目只 +hits，不改层、
        不刷 updated_at/last_hit_at、不改关键词（FORGET 仍可删除）；手动重申
        保留「改层 + 恢复」语义。自动通道一律走本方法，不得改走 ``add()``。

        v2f N1：自动来源对**所有**条目都不写 ``last_hit_at`` / ``updated_at``，
        只 +hits——否则后台提炼每 13 天重申一次就让 topic 永不到期；活跃时间
        只由真实召回（``note_recalled``）与手动钉刷新。
        v2f N3：自动来源要新建条目时，先与已归档条目算关键词 Jaccard；达到
        ``ARCHIVE_DUP_RATIO`` 视为换说法绕过归档，丢弃这次新增（手动来源不受限）。
        v2f L4：整批没有任何实际变更（如 FORGET 未命中）时不写盘并返回 False。

        发版终审：自动来源对已有条目**永不改层**（ops 显式带 layer 也不生效）——
        提炼按内容分类，会把手动钉的 user 偏好降级成 fact 而丢失恒定注入。

        v2d B7（凭据闸）：ADD/UPDATE 的正文命中 ``credential_kind`` 时**整条丢弃**，
        并只把模式名记进日志（不含原文）；``FORGET`` 不受限——用户/模型要求删掉一条
        含凭据的记忆是应该被执行的，闸不能拿"安全"当借口拒绝清理。整批都被闸挡掉时
        返回 False 且盘上零写。

        v2d P2-4（FORGET 可逆）：命中不再 ``entries.remove``，而是落成
        ``archived=True`` + ``archived_at`` + ``archived_reason="user_forget"``
        （``_soft_archive_forgotten``）。效果：注入/召回默认看不到它，盘上的正文一个
        字都没改，设置页既有的「恢复」能把原样的一条救回来。四个边界：
        ① 同一批里先 ADD 后 FORGET 同一文本 = 回到原状（这条本来就不在盘上，不留
        墓碑，净效果为零则不写盘）；② 重复 FORGET 幂等（第二次返回 False，零写）；
        ③ 已被 dream 封存的条目被 FORGET 时把理由改写成 ``user_forget``（明确要求
        强于后台判定）；④ 普通来源与手动来源一视同仁——FORGET 表达的是"这条别再用"，
        与是谁提炼进来的无关。

        返回本次有没有真的落盘（空操作 / 全部被闸挡 / 净效果为零 / 读失败 /
        拿不到跨进程锁 = False，后三种情况盘上一个字节都没动）。
        """
        self.last_reject = ""
        normalized = []
        rejected: list[str] = []
        for item in ops or []:
            if not isinstance(item, dict):
                continue
            op = str(item.get("op", "")).strip().upper()
            text = str(item.get("text", "")).strip()[:MAX_ENTRY_CHARS]
            if op not in ("ADD", "UPDATE", "FORGET") or not text:
                continue
            if op != "FORGET":
                kind = credential_kind(text)
                if kind is not None:
                    rejected.append(kind)
                    continue
            explicit_layer = (
                normalize_layer(item.get("layer")) if item.get("layer") else None
            )
            keywords = _clean_keyword_list(item.get("keywords"))
            normalized.append((op, text, explicit_layer, keywords))
        if rejected:
            self.last_reject = REJECT_CREDENTIAL
            log.warning(
                "记忆整理被凭据闸丢弃 %d 条（未落盘、未回显原文）: patterns=%s source=%s path=%s",
                len(rejected), ",".join(sorted(set(rejected))), str(source or "auto"),
                self.path)
        if not normalized:
            return False
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return False
            try:
                entries = self._read_entries_strict()
                if entries is None:
                    log.warning("对话记忆读取失败，本次不合并提炼操作: %s", self.path)
                    return False
                moment = self._clock()
                now = moment.isoformat()
                before_digest = entries_digest(entries)
                added: list[dict[str, Any]] = []
                manual = str(source or "").strip().lower() == "manual"
                changed = False
                for op, text, explicit_layer, keywords in normalized:
                    found = next((e for e in entries if str(e.get("text", "")) == text), None)
                    if op == "FORGET":
                        if found is None:
                            continue
                        # v2d P2-4：删除改成**可逆软封存**（正文/hits/时间一个不动，
                        # 只落 archived + archived_at + archived_reason）。
                        if found in added:
                            # 同一批里刚 ADD 进来的条目：盘上本来就没有它，撤回即可。
                            # 留一条墓碑反而会让设置页多出一条"从没存在过"的归档行。
                            added.remove(found)
                            entries.remove(found)
                            changed = True
                        elif _soft_archive_forgotten(found, moment):
                            changed = True
                        continue
                    # ADD / UPDATE 未命中按 ADD；UPDATE 命中 = 重申
                    if found is not None:
                        # v2c M1/M3：自动来源对「已归档 / 隐式超期」条目只允许
                        # 重申计数（+hits），不改层、不刷 updated_at/last_hit_at、
                        # 不改关键词——否则后台提炼一重申就把归档 topic 静默复活。
                        # 显式归档与 is_archived 的隐式口径必须同源（M3）。
                        if not manual and is_archived(found, moment):
                            found["hits"] = int(found.get("hits", 0) or 0) + 1
                            # §11.2：fact 的**精确重申**（逐字相同）清软封存并刷新
                            # 活跃时间——这是 dream 封存唯一可逆通道；只 +hits 会让
                            # 一条被误封的事实永远停在封存态（用户明明又说了同一句）。
                            # 只认逐字相等（不是 text_key、不是 0.6 相似）：那样会把
                            # 「全角/半角差异」「同义改写」也当成复活，边界模糊。
                            # v2d P2-4：``user_forget`` 的封存**不走**复活通道——
                            # 用户/模型明确说"别再用这条"，后台提炼逐字重申不该把它
                            # 偷偷救回来（同一类错误 v2c M1 已经修过一次）。
                            if (layer_of(found) == "fact"
                                    and str(found.get("text", "")) == text
                                    and str(found.get("archived_reason", "") or "")
                                    != FORGET_ARCHIVE_REASON):
                                found.pop("archived", None)
                                found.pop("archived_at", None)
                                found.pop("archived_reason", None)
                                # 只刷 updated_at：``last_hit_at`` 的唯一含义是
                                # "被真实召回"（P5），提炼重申不是召回。
                                found["updated_at"] = now
                            changed = True
                            continue
                        found["hits"] = int(found.get("hits", 0) or 0) + 1
                        # v2f N1：只有手动钉能刷新活跃/更新时间；自动重申只累计
                        # hits（否则提炼的周期性复述会让 topic 的 14 天归档永不触发）。
                        if manual:
                            found["updated_at"] = now
                        # v2b：手动来源（手动钉）可以改层并解除归档；自动来源
                        # 永不改已有条目的层（发版终审：提炼提示词按内容分类，
                        # 带 layer 的自动重申会把手动钉的 user 偏好降级成 fact，
                        # 此后不再恒定注入）。
                        restored = manual and explicit_layer is not None
                        if explicit_layer is not None and manual:
                            found["layer"] = explicit_layer
                            found.pop("archived", None)
                        else:
                            found["layer"] = layer_of(found)
                        found["keywords"] = (
                            keywords
                            or _clean_keyword_list(found.get("keywords"))
                            or extract_keywords(text)
                        )
                        if manual and layer_of(found) == "topic" and (
                                restored or not is_archived(found, moment)):
                            found["last_hit_at"] = now
                        entries.remove(found)
                        entries.insert(0, found)
                        changed = True
                        continue
                    # v2f N3：自动新增前先查已归档条目的同义改写；命中则丢弃。
                    if not manual and _duplicates_archived(text, entries, moment):
                        continue
                    entry_layer = explicit_layer or DEFAULT_LAYER
                    entry = {
                        "id": uuid.uuid4().hex,
                        "text": text,
                        "source": str(source or "auto"),
                        "layer": entry_layer,
                        "keywords": keywords or extract_keywords(text),
                        "created_at": now,
                        "updated_at": now,
                        "hits": 1,
                    }
                    if entry_layer == "topic":
                        entry["last_hit_at"] = now
                    entries.insert(0, entry)
                    added.append(entry)
                    changed = True
                # v2f L4：空操作（FORGET 未命中 / 全部被归档去重丢弃）不写盘。
                if not changed:
                    return False
                self._enforce_limits(entries, protected=tuple(added))
                # v2d P2-4：净效果为零也不写盘——同一批 ADD 后又 FORGET 撤回，
                # 或重复 FORGET 一条已 ``user_forget`` 的条目，都会走到这里。
                if entries_digest(entries) == before_digest:
                    return False
                return self._write(entries)
            finally:
                qlock.unlock()

    def update_layer(self, entry_id: str, layer: str) -> bool:
        """单条改层（UI 下拉）；目标不存在 = 已达成 → True。"""
        target = normalize_layer(layer)
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return False
            try:
                entries = self._read_entries_strict()
                if entries is None:
                    log.warning("对话记忆读取失败，本次不改层: %s", self.path)
                    return False
                found = next(
                    (e for e in entries if str(e.get("id")) == str(entry_id)), None)
                if found is None:
                    return True
                now = self._clock().isoformat()
                found["layer"] = target
                found["updated_at"] = now
                # 只在「改到别的层」时丢掉归档标记（话题已不是话题，标记无意义）；
                # 仍在 topic 层就把归档态留着，避免这里成为第二条静默恢复通道。
                if target != "topic":
                    found.pop("archived", None)
                if target == "topic":
                    found["last_hit_at"] = now
                return self._write(entries)
            finally:
                qlock.unlock()

    def set_archived(self, entry_id: str, archived: bool) -> bool:
        """封存 / 恢复一条记忆（对所有层生效；恢复时刷新活跃时间，避免立刻又被自动归档）。

        恢复 = ``archived`` 置回 ``False`` 并清掉 ``archived_at``/``archived_reason``
        （与 ``apply_ops`` 里手动重钉的清理口径同源）：理由与时间只在"当前是封存态"
        时有意义，留着会让记忆管理继续显示一条已经失效的"用户要求忘掉 / 后台判定
        过期"（v2d P2-4 起 FORGET 也写这三个字段，所以这条更重要了）。
        """
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return False
            try:
                entries = self._read_entries_strict()
                if entries is None:
                    log.warning("对话记忆读取失败，本次不改归档态: %s", self.path)
                    return False
                found = next(
                    (e for e in entries if str(e.get("id")) == str(entry_id)), None)
                if found is None:
                    return True
                found["archived"] = bool(archived)
                if not archived:
                    # 理由/时间只在封存态有意义：恢复时一并清掉，否则记忆管理会继续
                    # 显示一条已经失效的"用户要求忘掉 / 后台判定过期"。
                    found.pop("archived_at", None)
                    found.pop("archived_reason", None)
                    now = self._clock().isoformat()
                    found["last_hit_at"] = now
                    found["updated_at"] = now
                return self._write(entries)
            finally:
                qlock.unlock()

    def restore_topic(self, entry_id: str) -> bool:
        """恢复归档 topic（UI「恢复」按钮）。"""
        return self.set_archived(entry_id, False)

    def note_recalled(
        self,
        entry_ids: list[str],
        *,
        now: datetime | None = None,
    ) -> None:
        """记录一次命中（v2b：GUI 线程只更新内存缓存并入队，不碰磁盘）。

        真正的 ``last_hit_at`` 落盘与超期 topic 归档在按路径单飞的 daemon 线程
        里完成；同一 topic 两次落盘 ≥60s 去抖，排队期间合并去重。任何写盘异常
        只写日志。空 ``entry_ids`` 也会触发一次低频归档巡检（≥60s 一次）。
        """
        ids = {str(item) for item in (entry_ids or [])}
        moment = now or self._clock()
        if self._service is not None:
            # 命中次数是本地排序启发式，不是权威事实：服务模式不落盘、不落服务，
            # 只在进程内让"刚被召回"的条目排在前面（重启后从头开始计数）。
            for entry_id in ids:
                self._hits_local[entry_id] = moment
            return
        _hit_queue_for(self.path).record(ids, moment, self._clock)

    def sweep_archive(self, *, now: datetime | None = None) -> None:
        """主动安排一次超期 topic 归档巡检（异步；测试可随后 ``flush_hits``）。"""
        _hit_queue_for(self.path).request_sweep(now or self._clock())

    def flush_hits(self, timeout: float = 5.0) -> bool:
        """等本路径所有排队中的命中/归档写盘完成（测试与退出前的等待点）。"""
        return _hit_queue_for(self.path).flush(timeout)

    def _apply_hit_batch(
        self,
        hits: dict[str, datetime],
        sweep_moment: datetime | None,
    ) -> bool | None:
        """worker 专用：一次读改写落盘命中时间 + 超期 topic 归档。

        ``True`` = 已写盘；``False`` = 无需写盘（条目已不存在/巡检无变化）；
        ``None`` = 写盘失败（拿不到锁 / 读失败 / 写失败），调用方保留批次重试。
        """
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return None
            try:
                entries = self._read_entries_strict()
                if entries is None:
                    log.warning("对话记忆读取失败，本次不记录命中: %s", self.path)
                    return None
                changed = False
                redirected: dict[tuple[str, str], int] = {}
                dropped: list[str] = []
                by_id = {str(entry.get("id")): entry for entry in entries
                         if entry.get("id")}
                for entry_id, moment in hits.items():
                    target = by_id.get(entry_id)
                    if target is None:
                        # H8（§11.4）：loser 被合并删掉后，排队中的命中要按
                        # ``merged_from`` 重定向到幸存者；解析不到就如实丢弃。
                        survivor = next(
                            (entry for entry in entries
                             if entry_id in _merged_from_ids(entry)), None)
                        if survivor is None:
                            dropped.append(entry_id)
                            continue
                        survivor_id = str(survivor.get("id"))
                        target = survivor
                        redirected[(entry_id, survivor_id)] = (
                            redirected.get((entry_id, survivor_id), 0) + 1)
                    # v2f L6：命中不只刷新 last_hit_at，还要累加 hits——淘汰与
                    # 注入排序都看 hits，旧实现让真实命中永远停在 1。
                    target["hits"] = int(target.get("hits", 0) or 0) + 1
                    # P5（SPEC-v2c-dream §3）：``last_hit_at`` 扩到**所有层**——
                    # fact 的软封存唯一依赖「最近活跃时间」，基线只给 topic 写
                    # 它会让「创建 130 天、昨天刚被真实召回」的 fact 被误封。
                    target["last_hit_at"] = moment.isoformat()
                    changed = True
                if redirected:
                    # 即时写（R7）：跨进程的设置进程没有地方攒计数，攒了也会随
                    # 进程退出丢失；写失败只 warning，不影响命中落盘。
                    for (from_id, to_id), count in redirected.items():
                        self._append_audit_safe({
                            "t": "redirect", "at": datetime.now().astimezone().isoformat(),
                            "from": from_id, "to": to_id, "count": count,
                        })
                if dropped:
                    self._append_audit_safe({
                        "t": "hit_dropped", "at": datetime.now().astimezone().isoformat(),
                        "count": len(dropped), "ids": sorted(dropped),
                    })
                if sweep_moment is not None:
                    changed = archive_stale_topics(entries, sweep_moment) or changed
                if not changed:
                    return False
                return True if self._write(entries) else None
            finally:
                qlock.unlock()

    def _enforce_limits(self, entries: list[dict[str, Any]], *, protected: tuple = ()) -> None:
        """条目数 / 总字符超限：按 ``entry_weight`` 升序淘汰；刚加入的条目受保护
        （单条已截到 MAX_ENTRY_CHARS，必然能在预算内存活，循环必然终止）。

        P3（SPEC-v2c-dream §3）：淘汰键前加一个「受保护」分量——manual 与
        lesson 条目排**最后**，当且仅当非保护候选为空（全库只剩受保护条目）时
        才淘汰受保护条目并记一条 ``log.warning``。口径是**优先保留**，不是
        「永不删除」：预算必须仍然硬生效，不能因为保护而让库无界增长。

        批 10C W3：淘汰键的中间分量从「hits 少」换成**多维权重**，并在权重之前
        插入一个「冷条目」分量。

        本批（三层存储）：挑谁先走的判据整体下沉到
        ``memory_tiers.eviction_key``，档位是四档而不是两档——

        1. 冷档（已归档 / 未决冲突落败方）先走：它们本来就不参与任何注入；
        2. 一次性内容（非手钉的 ``topic``）次之：设计寿命就是会过时；
        3. 普通事实（非手钉的 ``fact``）再次；
        4. 受保护（manual / lesson / user 层）最后，当且仅当候选里只剩受保护条目
           时才动它并记一条 ``log.warning``。

        **淘汰权重不看创建时间年龄**：``memory_tiers.eviction_weight`` 用
        ``last_hit_at``（没有才退到写入时间）算衰减，所以"旧"本身不是删除理由——
        一条半年前说的过敏事实排在一条昨天的一次性话题之后。上限口径（条数 /
        总字符）一个字都没动，只是"挑谁"换了判据。
        """
        protected_ids = {id(e) for e in protected}

        def over() -> bool:
            return (len(entries) > self.max_entries
                    or sum(len(str(e.get("text", ""))) for e in entries) > self.max_total_chars)

        # 未超限就**什么都不算**（绝大多数 add 走这条路）：既不去问时钟（测试里的
        # 可注入时钟是有限序列），也不做两两冲突扫描。
        if not over():
            return
        moment = self._clock()
        # 冲突扫描每次淘汰只做一次（条目正文此时不会变，落败方集合对本轮有效）：
        # 放进 while 里会让"超限 50 条"变成 50 次两两扫描。
        # Astra P1：必须带上用户“都留着”的裁决；否则已裁决的冲突仍被当成
        # 未决冷条先删，等于用户决定被容量逻辑推翻。
        dismissed = self.load_decisions().dismissed
        penalized = conflict_penalties(entries, now=moment, dismissed=dismissed)

        def victim_key(entry: dict[str, Any]) -> tuple:
            return eviction_key(
                entry, moment,
                conflict=str(entry.get("id", "") or "") in penalized)

        warned = False
        while over():
            candidates = [e for e in entries if id(e) not in protected_ids]
            if not candidates:
                break
            victim = min(candidates, key=victim_key)
            if _is_priority_protected(victim) and not warned:
                warned = True
                log.warning(
                    "记忆超限且非受保护候选已空，淘汰受保护条目（优先保留而非永不删除）: %s",
                    self.path)
            entries.remove(victim)

    def remove(self, entry_id: str) -> bool:
        """按 id 删除一条（跨进程互斥）；目标不存在 = 已达成 → True。"""
        if self._service is not None:
            return self._service_remove(entry_id)
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return False
            try:
                entries = self._read_entries_strict()
                if entries is None:
                    log.warning("对话记忆读取失败，本次不删除: %s", self.path)
                    return False
                kept = [e for e in entries if str(e.get("id")) != str(entry_id)]
                if len(kept) == len(entries):
                    return True
                if not kept:
                    return self._unlink()
                return self._write(kept)
            finally:
                qlock.unlock()

    def _write(self, entries: list[dict[str, Any]]) -> bool:
        """写入记忆。服务模式下一次次 mutation；否则同目录唯一临时文件 + fsync + 原子替换。"""
        if self._service is not None:
            return self._write_via_service(entries)
        if self._legacy_blocked():
            self.last_reject = REJECT_SERVICE_UNAVAILABLE
            log.warning("对话记忆以 Harness 为准，本次不写旧 %s", self.path)
            return False
        payload = json.dumps({"version": 1, "entries": entries}, ensure_ascii=False, indent=2)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=self.path.name + ".", suffix=".tmp")
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                # 只有碰数据文件的那一下才拿窄锁；替换的退避重试在锁外。
                self._retry_with_narrow_lock(
                    lambda: atomic_replace_with_retry(tmp_path, self.path, attempts=1),
                    attempts=_REPLACE_ATTEMPTS)
            finally:
                tmp_path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("对话记忆写入失败: %s (%s)", self.path, exc)
            return False
        return True

    def _unlink(self) -> bool:
        """窄锁内、有界重试地删除数据文件；返回"文件是否已不存在"。"""
        try:
            if not self.path.is_file():
                return True
        except OSError as exc:
            log.warning("对话记忆清空失败（存在性探测失败）: %s (%s)", self.path, exc)
            return False

        def remove_file() -> None:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass  # 另一个进程刚删完：目标状态已达成

        try:
            self._retry_with_narrow_lock(remove_file, attempts=_UNLINK_ATTEMPTS)
        except OSError as exc:
            log.warning("对话记忆清空失败（重试 %d 次后仍失败）: %s (%s)",
                        _UNLINK_ATTEMPTS, self.path, exc)
            return False
        return True

    def clear(self) -> bool:
        """清空记忆（跨进程互斥，等 in-flight 的写入落盘后再删），返回这次是否真的清空。

        dream（SPEC-v2c-dream §9.4 / M5）：同一把锁内还要删整个 ``.dream/``
        （快照、审计、state、裁决、轮换账本一起走），并且**两次删除都必须可观测**
        ——旧实现 ``rmtree(ignore_errors=True)`` 把"删失败"吞掉后仍返回 True，
        于是「清空成功」的提示与"快照还在、仍可撤销"的事实相反。返回语义写死：
        **``memory.json`` 与 ``.dream/`` 都真的不存在才 True**；失败原因进
        ``last_clear_detail`` 供 UI 区分「拿不到锁」与「``.dream/`` 残留」。
        """
        self.last_clear_detail = ""
        if self._service is not None:
            return self._service_clear()
        if self._legacy_blocked():
            self.last_clear_detail = SERVICE_UNAVAILABLE_NOTICE
            return False
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                self.last_clear_detail = "记忆文件正被占用，请稍后再试"
                return False
            try:
                memory_gone = self._unlink()
                dream_gone, detail = self._remove_dream_dir()
                problems = []
                if not memory_gone:
                    problems.append("记忆文件未能删除（仍被占用）")
                if not dream_gone:
                    problems.append(detail or "整理记录未能完全删除")
                self.last_clear_detail = "；".join(problems)
                return bool(memory_gone and dream_gone)
            finally:
                qlock.unlock()

    # ------------------------------------------------------------ dream 旁路目录
    @property
    def dream_dir(self) -> Path:
        """整理旁路目录：``<角色目录>/.dream/``（**子目录**：同级 json 会被
        ``SessionStore.list()`` 当会话枚举、解析失败还会改名 ``.corrupt-<ts>``）。"""
        return self.path.parent / DREAM_DIRNAME

    def _sidecar(self, name: str) -> Path:
        return self.dream_dir / name

    def _read_sidecar_text(self, name: str) -> str:
        """读一个旁路文件（异常原样抛出，由调用方按类型分三路裁决）。

        单独抽一个方法是为了给「账本被占用」留一个可注入的缝（B35⑥）。
        """
        return self._sidecar(name).read_text(encoding="utf-8")

    def _write_sidecar(self, name: str, payload: Any) -> bool:
        """旁路文件的原子替写（同目录 tmp + fsync + 原子替换；失败只 warning）。"""
        target = self._sidecar(name)
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        failed = False
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=target.name + ".", suffix=".tmp")
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
                atomic_replace_with_retry(tmp_path, target, attempts=_REPLACE_ATTEMPTS)
            finally:
                tmp_path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("记忆整理状态写入失败: %s (%s)", target, exc)
            failed = True
        return not failed

    def _append_audit(self, event: dict[str, Any]) -> None:
        """审计追加一行（append-only）；**失败绝不让整理失败**（只 warning）。"""
        try:
            path = self._sidecar(AUDIT_NAME)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(_dream().audit_event_line(event) + "\n")
            self._rotate_audit(path)
        except OSError as exc:
            log.warning("记忆整理审计写入失败: %s (%s)", self.dream_dir, exc)
            raise _AuditWriteError(str(exc)) from exc

    def _rotate_audit(self, path: Path) -> None:
        """审计轮转：超过 ``AUDIT_ROTATE_AT`` 行就只留最后 ``AUDIT_KEEP_LINES`` 行。"""
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(lines) <= AUDIT_ROTATE_AT:
            return
        kept = lines[-AUDIT_KEEP_LINES:]
        try:
            path.write_text("\n".join(kept) + "\n", encoding="utf-8", newline="\n")
        except OSError as exc:
            log.warning("记忆整理审计轮转失败: %s (%s)", path, exc)

    def _append_audit_safe(self, event: dict[str, Any]) -> bool:
        """审计的"不抛"包装；返回是否写成功（供 ``audit_failed`` 上报）。

        审计写失败**不能**让整理失败（§10.1）：抛异常只记 warning、结果照常。
        """
        try:
            self._append_audit(event)
            return True
        except Exception as exc:  # noqa: BLE001 - 审计是旁路，绝不影响主结果
            log.warning("记忆整理审计写入失败（结果照常）: %s (%s)", self.dream_dir, exc)
            return False

    def _remove_dream_dir(self) -> tuple[bool, str]:
        """删整个 ``.dream/``；返回 ``(是否真的不存在, 说明)``。

        失败路径必须可观测（不许 ``ignore_errors=True`` 之后报成功）：逐文件兜底
        删除 + 记 warning + 把残留清单交给 UI。
        """
        if not self.dream_dir.exists():
            return True, ""
        try:
            shutil.rmtree(self.dream_dir)
            return (not self.dream_dir.exists()), ""
        except OSError as exc:
            leftovers: list[str] = []
            for name in DREAM_FILES:
                try:
                    (self.dream_dir / name).unlink(missing_ok=True)
                except OSError:
                    leftovers.append(name)
            try:
                self.dream_dir.rmdir()
            except OSError:
                leftovers.append("<dir>")
            log.warning("记忆整理目录清空失败（残留 %s）: %s (%s)",
                        leftovers or "未知", self.dream_dir, exc)
            return False, "整理记录未能完全删除（仍有文件被占用），撤销可能仍可用"

    # ------------------------------------------------------------ 裁决集合（§7.5.3）
    def load_decisions(self) -> Any:
        """读裁决集合（``dismissed`` / ``ignored`` 两份 frozenset），带 mtime+size 缓存。

        文件不存在/损坏 → 一律当空集合 + 一条 warning。空集合的行为是「全部照常
        提示」，**失败方向取"多提醒一次"，不取"永久闭嘴"**。
        """
        return _dream().decisions_of(self.load_decision_rows())

    def load_decision_rows(self) -> list[Any]:
        """读裁决行（读路径用；**写路径用 ``_read_decision_rows_strict``**）。"""
        path = self._sidecar(DECISIONS_NAME)
        try:
            stat = path.stat()
        except OSError:
            _cache_decisions(str(path), None, None, [])
            return []
        stamp = (stat.st_mtime_ns, stat.st_size)
        cached = _cached_decision_rows(str(path), stamp)
        if cached is not None:
            return list(cached)
        rows = self._read_decision_rows_strict()
        _cache_decisions(str(path), stamp[0], stamp[1], rows)
        return rows

    def _read_decision_rows_strict(self) -> list[Any]:
        """读裁决行**并绕开缓存**（锁内读改写用，§7.5.3 写入路径）。

        写路径必须拿盘上的真值：mtime+size 缓存对"同一秒内同尺寸改写"没有分辨
        能力，而这里读到的东西会被整份写回去，读旧了就是覆盖掉别人的裁决。
        """
        path = self._sidecar(DECISIONS_NAME)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as exc:
            log.warning("记忆裁决读取失败: %s (%s)", path, exc)
            return []
        try:
            raw = json.loads(text)
        except ValueError:
            log.warning("记忆裁决文件损坏，按空集合处理: %s", path)
            return []
        return _dream().parse_decision_rows(raw)

    def record_decision(
        self,
        kind: str,
        key: str,
        *,
        pair: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """写一条用户裁决（``"dismissed"`` = 都留着 / ``"ignored"`` = 候选忽略）。

        与 ``add`` / ``remove`` / ``apply_dream`` 同一把跨进程锁；锁内 RMW + 一次
        原子写 + **追加一行 ``decision`` 审计**。``pair`` 必须带
        ``a`` / ``b`` / ``a_digest`` / ``b_digest``（GC 只能靠它们**证明**失效）。
        同 kind 同 key 已存在 → 不动（幂等，不刷新 ``at``、不改变位置）。

        **读 → 幂等判断 → GC → 写全部在锁内**（含跨进程锁）：旧实现把读旧裁决与
        GC 放在锁外，两个进程/实例各自"读到 A 写的旧集合"再各自覆盖写，后写者的
        文件里就没有对方那条（裁决是用户意图，丢了等于用户白点一下）。
        ``entries`` 快照（GC 档 A 的输入）**也在锁内重读**：锁外那份看不见"别的
        实例在这两步之间刚加的条目"，拿它单独判 ``id_gone`` 会把对方刚写的有效
        裁决当成失效删掉。两份快照取并集（``_gc_entries_union``），锁内那份是
        权威，锁外那份只让删除更保守。
        """
        kind = str(kind or "").strip()
        key = str(key or "").strip()
        if kind not in ("dismissed", "ignored") or not key:
            return False
        moment = now or self._clock()
        module = _dream()
        row = module.decision_row(kind, key, pair=pair or {}, now=moment)
        # 锁外预读快照：**不作删除依据**，只在锁内那一份之上"多留一条"。
        prefetched = self._trusted_entries_map()
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return False
            try:
                rows = self._read_decision_rows_strict()
                existing = [item for item in rows if item.kind == kind]
                if any(item.key == key for item in existing):
                    return True             # 幂等：不动盘、不再记审计
                # 两个集合各自有界（dismissed / ignored 各 500）：GC 只看同一个 kind 的行
                trusted = _gc_entries_union(prefetched, self._trusted_entries_map())
                kept, stats = module.gc_decisions([*existing, row], trusted)
                payload = module.decisions_payload(
                    [item for item in rows if item.kind != kind] + kept)
                written = self._write_sidecar(DECISIONS_NAME, payload)
                if written:
                    _invalidate_decision_cache(str(self._sidecar(DECISIONS_NAME)))
                    self._append_audit_safe({
                        "t": "decision",
                        "at": moment.isoformat(),
                        "kind": kind,
                        "key": key,
                        "a": row.a,
                        "b": row.b,
                        "count": 1,
                        "gc": {
                            "tier_a_deleted": stats.tier_a_deleted,
                            "tier_a_skipped_reason": stats.tier_a_skipped_reason,
                            "tier_d_deleted": stats.tier_d_deleted,
                        },
                    })
                return written
            finally:
                qlock.unlock()

    def _trusted_entries_map(self) -> "dict[str, dict[str, Any]] | None":
        """GC 档 A 的输入：**只接受结构可信的非空读**（§7.5.3 的读取状态契约）。

        ``_read_entries_strict()`` 把「文件不存在 / 读中被清空 / 内容损坏 / 真的
        空库」四种情况折叠成 ``[]``，而 ``[]`` 恰好是「全库消失」的形状——拿它跑
        档 A 会一次删光用户全部裁决。所以 ``[]`` 与 ``None`` 都返回 ``None``
        （调用方据此只走档 D）。
        """
        entries = self._read_entries_strict()
        if not entries:
            return None
        return {str(entry.get("id")): entry for entry in entries if entry.get("id")}

    # ------------------------------------------------------------ 轮换账本（§7.4/§9.1-10）
    def load_rotation(self) -> Any:
        """计划期读账本（锁外、只决定本轮窗口，**不写盘**）。

        ``unreadable`` 也当空账本：不写盘 ⟹ 最坏后果只是"重复窗口"，比让本轮
        没有候选便宜（§10.2 的两个读者语义不同）。
        """
        status, rotation = self._read_rotation_strict()
        if status != "ok":
            log.warning("记忆整理轮换账本不可用（%s），本轮按空账本处理: %s",
                        status, self._sidecar(HINTS_NAME))
        return rotation

    def _read_rotation_strict(self) -> tuple[str, Any]:
        """锁内/计划期共用的账本读，返回 ``(status, rotation)``。

        status ∈ ``{"ok", "missing_or_invalid", "unreadable"}``。**``FileNotFoundError``
        ⊂ ``OSError``，必须先判它**再兜 ``OSError``——一把抓会把"被占用"当成
        "缺失"、把 ``round`` 打回 1 并抹掉别人的 ``shown``（§9.1-10 a）。

        ``ValueError`` 覆盖两层"读到字节但内容不合法"：``json.loads`` 的解析失败
        **以及 ``read_text`` 的解码失败**（``UnicodeDecodeError ⊂ ValueError``）。
        解码失败不走 ``OSError`` 分支是必须的：它属于"盘上没有可信内容可保"，
        该按空账本提交；落进 ``unreadable`` 会把它错判成"被占用、放弃提交"，
        于是坏字节永远留在盘上、轮次永远不推进。
        """
        module = _dream()
        try:
            text = self._read_sidecar_text(HINTS_NAME)
        except FileNotFoundError:
            return "missing_or_invalid", module.HintRotation()
        except OSError as exc:
            log.warning("记忆整理轮换账本读取失败（放弃本次提交）: %s (%s)",
                        self._sidecar(HINTS_NAME), exc)
            return "unreadable", module.HintRotation()
        except ValueError as exc:
            log.warning("记忆整理轮换账本不可解码，按内容不合法处理: %s (%s)",
                        self._sidecar(HINTS_NAME), exc)
            return "missing_or_invalid", module.HintRotation()
        try:
            raw = json.loads(text)
        except ValueError:
            return "missing_or_invalid", module.HintRotation()
        rotation = module.parse_rotation(raw)
        if rotation is None:
            return "missing_or_invalid", module.HintRotation()
        return "ok", rotation

    def _commit_rotation(self, keys: list[str], *, now: datetime | None = None) -> bool:
        """**锁内读改写**账本（调用方必须已持跨进程锁，§9.1-10）。

        ``round_no`` 取锁内读到的最新值 + 1（永不取计划期的 ``rotation_after``）；
        mark 是增量合并；mark 的对象是**本轮实际进 state.suggestions 的 key**。
        读抛 ``OSError``（占用/权限/共享冲突）→ **放弃本次提交**，盘上账本一字
        不动（能读到的东西没被读到，提交就等于用它没有的信息覆盖别人的历史）。
        """
        module = _dream()
        status, latest = self._read_rotation_strict()
        if status == "unreadable":
            log.warning("记忆整理轮换账本被占用，本次不推进轮次（下一轮再提示同一批）")
            return False
        if status == "missing_or_invalid":
            # 缺失 / 内容不合法 → **按空账本提交**（round 从 1 起），不只 warning：
            # 盘上没有可保的历史，重建它才是这一轮该做的事（§9.1-10 三路之一）。
            log.warning("记忆整理轮换账本缺失或内容不合法，按空账本提交（round 从 1 起）: %s",
                        self._sidecar(HINTS_NAME))
            latest = module.HintRotation(round=0, shown={})
        round_no = int(latest.round) + 1
        after = latest.mark(list(keys), round_no=round_no)
        ok = self._write_sidecar(HINTS_NAME, module.rotation_payload(after))
        if not ok:
            log.warning("记忆整理轮换账本写入失败（下一轮再提示同一批）")
        return ok

    # ------------------------------------------------------------ 快照与撤销（§9.3）
    def _snapshot_path(self) -> Path:
        return self._sidecar(SNAPSHOT_NAME)

    def undo_dream(self, *, now: datetime | None = None) -> dict[str, Any]:
        """撤销上一次整理：三态判定（``ok`` / ``noop`` / ``diverged`` / ``no_snapshot``）。

        只有「当前内容仍等于该次整理结果」时才允许写回；等于整理前算无事可做；
        都不是则拒绝并如实说明（整理之后又有新增/修改/删除，撤销会一起抹掉）。
        """
        moment = now or self._clock()
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return {"status": "locked", "detail": "记忆文件正被占用，请稍后再试"}
            try:
                snapshot = self._read_snapshot()
                if snapshot is None:
                    return {"status": "no_snapshot", "detail": "没有可撤销的整理记录"}
                entries = self._read_entries_strict()
                if entries is None:
                    return {"status": "read_failed", "detail": "记忆读取失败，未做任何修改"}
                current = entries_digest(entries)
                after = str(snapshot.get("after_digest", ""))
                before = str(snapshot.get("before_digest", ""))
                snapshot_entries = snapshot.get("entries")
                if current == after:
                    if not isinstance(snapshot_entries, list) or not self._write(
                            [dict(entry) for entry in snapshot_entries
                             if isinstance(entry, dict)]):
                        return {"status": "write_failed", "detail": "写回整理前内容失败"}
                    self._snapshot_path().unlink(missing_ok=True)
                    self._append_audit_safe({
                        "t": "undo",
                        "run_id": str(snapshot.get("run_id", "")),
                        "at": moment.isoformat(),
                        "status": "ok",
                        "restored": len(snapshot_entries),
                    })
                    return {"status": "ok", "detail": "已撤销上次整理",
                            "restored": len(snapshot_entries)}
                if current == before:
                    self._snapshot_path().unlink(missing_ok=True)
                    self._append_audit_safe({
                        "t": "undo",
                        "run_id": str(snapshot.get("run_id", "")),
                        "at": moment.isoformat(),
                        "status": "noop",
                        "restored": 0,
                    })
                    return {"status": "noop", "detail": "上次整理没有落到盘上，无需撤销"}
                return {
                    "status": "diverged",
                    "detail": "整理之后记忆又有变化（新增/修改/删除），撤销会把它们一起抹掉，"
                              "已拒绝",
                    "current_entries": len(entries),
                    "snapshot_after_entries": len(snapshot_entries)
                    if isinstance(snapshot_entries, list) else 0,
                }
            finally:
                qlock.unlock()

    def _read_snapshot(self) -> "dict[str, Any] | None":
        path = self._snapshot_path()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    # ------------------------------------------------------------ state（§10.2）
    def read_state(self) -> Any:
        """读 ``dream-state.json``（纯读；缺/坏一律空 state，不抛）。"""
        module = _dream()
        try:
            raw = json.loads(self._sidecar(STATE_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return module.DreamState()
        return module.parse_state(raw)

    def _over_limits(self, entries: list[dict[str, Any]]) -> bool:
        """进入事务前的库是否已超限（超限则 dream **不替用户清理**，§9.1-4c）。"""
        return (len(entries) > self.max_entries
                or sum(len(str(entry.get("text", ""))) for entry in entries)
                > self.max_total_chars)

    def _validated_suggestions(
        self,
        hints: "list[Any]",
        entries_by_id: dict[str, dict[str, Any]],
        decisions: Any,
    ) -> list[dict[str, Any]]:
        """§10.2-S2 的现状校验：只保留**通过**的候选，并落成 state 行。

        判据只有一个 ``hint_current``（= S2 四条 + §7.4 资格）：展示（UI）、
        提交（这里的 ``suggestions``）、记账（``_commit_rotation`` 的 key 集合）
        三处共用它，所以"写进 state 的行"与"记进轮换账本的 key"**恒为同一组**
        （§10.2-S4 ①）。被筛掉的对这一轮**不算提示过**（不记轮次，下一轮仍是最
        优先的那一批）。
        """
        module = _dream()
        rows: list[dict[str, Any]] = []
        for hint in hints:
            if module.hint_current(
                    hint, entries_by_id, ignored=decisions.ignored) is not None:
                continue
            rows.append(module.hint_state_row(hint))
        return rows

    def current_suggestions(
        self,
        rows: "list[dict[str, Any]] | None" = None,
        entries: "list[dict[str, Any]] | None" = None,
        decisions: Any = None,
    ) -> list[dict[str, Any]]:
        """``state.suggestions`` 在**当前盘面**上的有效视图（展示与执行共用）。

        参数可传调用方手上那份快照（UI 一次读取只读一遍盘，§13.3"同一快照"），
        不传则现读。判据与提交时完全相同（``hint_current``），所以"用户点下去
        执行"与"界面显示"看到的是同一组对——不会出现"显示着但点了报错"或
        "点了却删掉已经改过内容的那条"。
        """
        module = _dream()
        rows = [row for row in (rows or []) if isinstance(row, dict)]
        if not rows:
            return []
        if entries is None:
            entries = self._read_entries_strict() or []
        if decisions is None:
            decisions = self.load_decisions()
        index = {str(entry.get("id")): entry for entry in entries
                 if isinstance(entry, dict) and entry.get("id")}
        valid: list[dict[str, Any]] = []
        for row in rows:
            hint = module.hint_from_row(row)
            if hint is None:
                continue
            if module.hint_current(hint, index, ignored=decisions.ignored) is not None:
                continue
            valid.append(row)
        return valid

    def _write_state(
        self,
        *,
        now: datetime,
        run_id: str,
        run_ok: bool,
        before: int,
        after: int,
        committed: dict[str, int],
        skipped: dict[str, int],
        remaining_merges: "int | None",
        suggestions: list[dict[str, Any]],
        coverage: Any,
        over_limit: bool,
        audit_failed: bool = False,
        failures: int = 0,
        advance_last_run: bool = False,
    ) -> bool:
        """写 ``dream-state.json``（两条路径共用；含本轮窗口与覆盖统计）。"""
        previous = self.read_state()
        last_run = (
            now.isoformat() if advance_last_run
            else (previous.last_run_at.isoformat() if previous.last_run_at else "")
        )
        payload = {
            "version": 1,
            "last_run_at": last_run,
            "last_run_id": run_id if advance_last_run else str(
                previous.raw.get("last_run_id", "")),
            "last_scan_at": now.isoformat(),
            "last_result": {
                "committed": dict(committed),
                "skipped": dict(skipped),
                "before": int(before),
                "after": int(after),
                "ok": bool(run_ok),
                "audit_failed": bool(audit_failed),
            },
            "remaining_merges": remaining_merges,
            "over_cap": coverage.to_state_dict(
                run_id=run_id, at=now.isoformat())
            if coverage is not None and coverage.truncated else None,
            "over_limit": {
                "before": int(before),
                "max_entries": int(self.max_entries),
                "max_total_chars": int(self.max_total_chars),
                "skipped": True,
                "run_id": run_id,
                "at": now.isoformat(),
            } if over_limit else None,
            "suggestions": suggestions,
            "failures": int(failures),
        }
        return self._write_sidecar(STATE_NAME, payload)

    # ------------------------------------------------------------ 事务（§9.1）
    def apply_dream(
        self,
        plan: Any,
        *,
        run_id: str = "",
        now: datetime | None = None,
        trigger: str = "idle",
    ) -> Any:
        """一次事务（**步骤顺序即规格**，§9.1）：

        存在性探针 → 严格读 → 第一段（外部变化与裁决态，全部动作一次跑完）→
        **出口①**（external 全挂 → noop 零写）→ 第二段（逐动作语义前提，在内存
        副本上应用并收集 `will_apply`）→ **出口②**（`will_apply` 空 → noop，
        在 `_enforce_limits`/快照/写盘/state 之前返回）→ `_enforce_limits`
        （事务前库已超限 → 跳过并记 `over_limit`）→ 快照 → 一次 `_write` →
        审计 → state → **轮换账本**（`_commit_rotation` 锁内读改写）。

        裁决文件不在这里写（只由用户动作写）；`plan.rotation_after` 不落盘。

        v2d B7：本事务**不是**新增文本的入口——``apply_merge`` 绝不生成新文本
        （赢家的 ``id``/``text``/``layer``/``source`` 原样保留），合并后的正文一定是
        库里已经有的字符串，所以凭据闸不需要（也不该）在这里再挡一次：在这里丢条目
        等于替用户删老数据。凭据闸的两个收口是 ``add``（手动/模型）与 ``apply_ops``
        （自动提炼），见 ``credential_kind``。
        """
        module = _dream()
        moment = now or self._clock()
        run_id = str(run_id or module.new_run_id())
        plan_id = plan.plan_id()
        started = time.monotonic()
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return module.DreamResult(ok=False, reason="locked", run_id=run_id,
                                          plan_id=plan_id)
            try:
                # 0) 存在性探针：memory.json 不存在 ⟹ 已被 clear，零写、不建 .dream/
                try:
                    exists = self.path.is_file()
                except OSError:
                    exists = False
                if not exists:
                    return module.DreamResult(ok=False, reason="cleared",
                                              run_id=run_id, plan_id=plan_id)
                # 1) 严格读
                entries = self._read_entries_strict()
                if entries is None:
                    return module.DreamResult(ok=False, reason="read_failed",
                                              run_id=run_id, plan_id=plan_id)
                decisions = self.load_decisions()
                original_index = {
                    str(entry.get("id")): entry for entry in entries if entry.get("id")}
                ops = [*plan.merges, *plan.archives]
                external_ok: list[Any] = []
                skips: list[tuple[str, str, str]] = []
                for op in ops:
                    why = module.verify_external(op, original_index, decisions=decisions)
                    if why is None:
                        external_ok.append(op)
                    else:
                        skips.append((_op_label(op, module), "external", why))
                # 3) 出口①：外部变化全挂 → noop，**零写**（§9.1-3：不写快照、
                #    不写 memory.json、不写 state）。审计也在这里不写：``_append_audit``
                #    会 ``mkdir`` ``.dream/``，那等于"一次什么都没做的 run 顺手建了
                #    一个带记忆摘要的旁路目录"（隐私边界，§9.1 末条 / 12.2）。
                if not external_ok:
                    return module.DreamResult(
                        ok=False, reason="noop", before=len(entries),
                        after=len(entries), run_id=run_id, plan_id=plan_id,
                        skipped=_skip_counts(skips))
                # 4a) 第二段：在内存副本上按 merges → archives 顺序应用
                working = [dict(entry) for entry in entries]
                will_apply: list[Any] = []
                for op in external_ok:
                    working_index = {
                        str(entry.get("id")): entry
                        for entry in working if entry.get("id")}
                    why = module.verify_semantic(op, working_index)
                    if why is not None:
                        skips.append((_op_label(op, module), "semantic", why))
                        continue
                    if isinstance(op, module.MergeOp):
                        module.apply_merge(working, op, now=moment)
                    else:
                        module.apply_archive(working, op, now=moment)
                    will_apply.append(op)
                # 4b) 出口②：一条都不剩 → noop，在任何持久化之前返回
                if not will_apply:
                    if self.dream_dir.exists():
                        self._append_audit_safe({
                            "t": "abort", "run_id": run_id, "at": moment.isoformat(),
                            "why": "noop", "plan_id": plan_id, "phase": "semantic",
                        })
                    return module.DreamResult(
                        ok=False, reason="noop", before=len(entries),
                        after=len(entries), run_id=run_id, plan_id=plan_id,
                        skipped=_skip_counts(skips))
                # 4c) 超限库不代用户清理
                over_limit = self._over_limits(entries)
                if not over_limit:
                    self._enforce_limits(working, protected=())
                # 5) 两个 digest
                before_digest = entries_digest(entries)
                after_digest = entries_digest(working)
                # 6) 快照（此处才 mkdir；失败 → 不写 memory.json）
                snapshot = {
                    "version": 1,
                    "run_id": run_id,
                    "taken_at": moment.isoformat(),
                    "plan_id": plan_id,
                    "before_digest": before_digest,
                    "after_digest": after_digest,
                    "entries": [dict(entry) for entry in entries],
                }
                if not self._write_sidecar(SNAPSHOT_NAME, snapshot):
                    self._append_audit_safe({
                        "t": "abort", "run_id": run_id, "at": moment.isoformat(),
                        "why": "snapshot_failed", "plan_id": plan_id,
                    })
                    return module.DreamResult(
                        ok=False, reason="snapshot_failed", before=len(entries),
                        after=len(entries), run_id=run_id, plan_id=plan_id,
                        skipped=_skip_counts(skips))
                # 7) 一次原子写
                if not self._write(working):
                    self._snapshot_path().unlink(missing_ok=True)
                    self._append_audit_safe({
                        "t": "abort", "run_id": run_id, "at": moment.isoformat(),
                        "why": "write_failed", "plan_id": plan_id,
                    })
                    return module.DreamResult(
                        ok=False, reason="write_failed", before=len(entries),
                        after=len(entries), run_id=run_id, plan_id=plan_id,
                        skipped=_skip_counts(skips))
                # 8) 审计：按**实际提交**的动作（字段取应用后副本）
                audit_ok = self._audit_committed(
                    run_id=run_id, moment=moment, plan_id=plan_id,
                    trigger=trigger, started=started, before=len(entries),
                    after=len(working), will_apply=will_apply, skips=skips,
                    coverage=plan.coverage, over_limit=over_limit,
                )
                # 9) state（含 S2 现状校验后的窗口）
                working_index = {
                    str(entry.get("id")): entry for entry in working if entry.get("id")}
                suggestions = self._validated_suggestions(
                    plan.hints, working_index, decisions)
                dropped = [why for _label, _phase, why in skips
                           if _label.startswith("merge")]
                remaining = module.remaining_for(plan.remaining_merges, dropped)
                committed = _committed_counts(will_apply, module)
                state_ok = self._write_state(
                    now=moment, run_id=run_id, run_ok=True,
                    before=len(entries), after=len(working),
                    committed=committed, skipped=_skip_counts(skips),
                    remaining_merges=remaining, suggestions=suggestions,
                    coverage=plan.coverage, over_limit=over_limit,
                    audit_failed=not audit_ok, failures=0, advance_last_run=True,
                )
                # 10) 轮换账本：锁内读改写，只标本轮实际进 suggestions 的 key
                if state_ok:
                    self._commit_rotation(
                        [row["key"] for row in suggestions], now=moment)
                return module.DreamResult(
                    ok=True, reason="ok", before=len(entries), after=len(working),
                    committed=committed, skipped=_skip_counts(skips),
                    remaining_merges=remaining, audit_failed=not audit_ok,
                    run_id=run_id, plan_id=plan_id, suggestions=suggestions,
                )
            finally:
                qlock.unlock()

    def _audit_committed(
        self,
        *,
        run_id: str,
        moment: datetime,
        plan_id: str,
        trigger: str,
        started: float,
        before: int,
        after: int,
        will_apply: list[Any],
        skips: list[tuple[str, str, str]],
        coverage: Any,
        over_limit: bool,
    ) -> bool:
        """写动作行 + skip 行 + run 摘要（+ ``over_cap`` / ``over_limit``）。"""
        module = _dream()
        ok = True
        entries = self._read_entries_strict() or []
        index = {str(entry.get("id")): entry for entry in entries if entry.get("id")}
        for op in will_apply:
            if isinstance(op, module.MergeOp):
                winner = index.get(op.winner, {})
                ok = self._append_audit_safe({
                    "t": "merge", "run_id": run_id, "at": moment.isoformat(),
                    "layer": layer_of(winner) if winner else "",
                    "winner": op.winner, "losers": list(op.losers),
                    "origin": op.origin,
                    "hits": str(winner.get("hits", "")) if winner else "",
                    "last_hit_at": str(winner.get("last_hit_at", "") or ""),
                    "text": module.truncate_text(winner.get("text", "")),
                    "merged_from": module.merged_from_of(winner),
                }) and ok
            else:
                target = index.get(op.entry_id, {})
                ok = self._append_audit_safe({
                    "t": "archive", "run_id": run_id, "at": moment.isoformat(),
                    "layer": op.layer, "id": op.entry_id, "reason": op.reason,
                    "age_days": op.age_days,
                    "hits": int(target.get("hits", 0) or 0) if target else 0,
                    "active_at": str(target.get("last_hit_at", "") or "") if target else "",
                    "text": module.truncate_text(target.get("text", "")),
                }) and ok
        for label, phase, why in skips:
            ok = self._append_audit_safe({
                "t": "skip", "run_id": run_id, "at": moment.isoformat(),
                "op": label, "phase": phase, "why": why,
            }) and ok
        if coverage is not None and coverage.truncated:
            ok = self._append_audit_safe({
                "t": "over_cap", "run_id": run_id, "at": moment.isoformat(),
                **coverage.to_state_dict(run_id=run_id, at=moment.isoformat()),
            }) and ok
        if over_limit:
            ok = self._append_audit_safe({
                "t": "over_limit", "run_id": run_id, "at": moment.isoformat(),
                "before": before, "max_entries": int(self.max_entries),
                "max_total_chars": int(self.max_total_chars), "skipped": True,
            }) and ok
        ok = self._append_audit_safe({
            "t": "run", "run_id": run_id, "at": moment.isoformat(),
            "trigger": trigger, "started_at": moment.isoformat(),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "before": before, "after": after,
            "committed": _committed_counts(will_apply, module),
            "skipped": _skip_counts(skips),
            "ok": True, "plan_id": plan_id,
        }) and ok
        return ok

    def touch_dream_state(
        self,
        plan: Any,
        *,
        now: datetime | None = None,
        run_id: str = "",
    ) -> str:
        """空计划（或只有候选）的一次**短临界区**：写 state + 轮换账本，不碰正文。

        返回原因码：``"noop"``（写好了）/ ``"cleared"`` / ``"read_failed"`` /
        ``"locked"``。锁内先做存在性探针（§10.2 S0）——已清空的库不该被重建出
        一个带摘要的目录。
        """
        module = _dream()
        moment = now or self._clock()
        run_id = str(run_id or module.new_run_id())
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return "locked"
            try:
                try:
                    exists = self.path.is_file()
                except OSError:
                    exists = False
                if not exists:
                    return "cleared"
                entries = self._read_entries_strict()
                if entries is None:
                    return "read_failed"
                decisions = self.load_decisions()
                index = {
                    str(entry.get("id")): entry for entry in entries if entry.get("id")}
                suggestions = self._validated_suggestions(plan.hints, index, decisions)
                written = self._write_state(
                    now=moment, run_id=run_id, run_ok=False,
                    before=len(entries), after=len(entries),
                    committed={}, skipped={},
                    remaining_merges=int(plan.remaining_merges),
                    suggestions=suggestions, coverage=plan.coverage,
                    over_limit=False, failures=0, advance_last_run=False,
                )
                if not written:
                    return "read_failed"
                self._commit_rotation(
                    [row["key"] for row in suggestions], now=moment)
                return "noop"
            finally:
                qlock.unlock()

    def record_dream_failure(
        self,
        reason: str,
        *,
        now: datetime | None = None,
        run_id: str = "",
    ) -> bool:
        """把一次失败计入 ``dream-state.json`` 的 ``failures``（§10.3）。

        这是"连续失败 ≥3 次 → 退避 7 天"（§10.2 末条）**唯一的写入点**：不落盘
        就等于退避分支永远读不到非零计数。只 bump 计数 + 记 ``last_failure_at`` /
        原因，保留上一轮 state 的其余字段；**不碰 memory.json、不写轮换账本**。
        已清空的库（``memory.json`` 不存在）不写——那会重建一个带摘要的
        ``.dream/``（§10.2-S0 的隐私边界）。存在性探针必须在**拿到跨进程锁之后**
        重查：锁外查完到真正写之间，另一个进程可能刚 ``clear()`` 过，照旧写下去
        就是"清空之后又长出一个 .dream/"。拿不到锁/写失败只返回 False。
        """
        moment = now or self._clock()
        with self._lock:
            qlock = _qlock_file(self._lock_file)
            if not self._try_file_lock(qlock):
                return False
            try:
                try:
                    exists = self.path.is_file()
                except OSError:
                    exists = False
                if not exists:
                    return False
                previous = self.read_state()
                payload = (dict(previous.raw)
                           if isinstance(previous.raw, dict) else {})
                payload["version"] = 1
                payload["failures"] = int(previous.failures) + 1
                payload["last_failure_at"] = moment.isoformat()
                payload["last_failure_reason"] = str(reason or "")
                payload["last_failure_run_id"] = str(run_id or "")
                return self._write_sidecar(STATE_NAME, payload)
            finally:
                qlock.unlock()



# ================================================================ dream 小助手
#: 裁决文件的 mtime+size 缓存（``memory_payload()`` 每轮对话都会读一次，§15.3）。
_DECISION_CACHE: dict[str, tuple[int, int, list]] = {}
_DECISION_CACHE_LOCK = threading.Lock()


def _cached_decision_rows(path: str, stamp: tuple[int, int]) -> "list | None":
    with _DECISION_CACHE_LOCK:
        item = _DECISION_CACHE.get(path)
    if item is None or (item[0], item[1]) != stamp:
        return None
    return item[2]


def _cache_decisions(path: str, mtime_ns, size, rows: list) -> None:
    if mtime_ns is None or size is None:
        return
    with _DECISION_CACHE_LOCK:
        _DECISION_CACHE[path] = (int(mtime_ns), int(size), list(rows))


def _invalidate_decision_cache(path: str) -> None:
    with _DECISION_CACHE_LOCK:
        _DECISION_CACHE.pop(path, None)


def _merged_from_ids(entry: dict[str, Any]) -> set[str]:
    """条目的 ``merged_from``（命中重定向的索引；缺失/非法一律空集）。"""
    raw = entry.get("merged_from")
    if not isinstance(raw, list):
        return set()
    return {str(item) for item in raw if str(item)}


def _gc_entries_union(
    stale: "dict[str, Any] | None",
    current: "dict[str, Any] | None",
) -> "dict[str, Any] | None":
    """GC 档 A 的两份 entries 快照取并集（**锁内那份是权威**）。

    锁外预读看不见"别的进程/实例在这两步之间刚加的条目"，单独拿它判 ``id_gone``
    就会把对方刚写的有效裁决删掉。锁内快照覆盖了进入临界区那一刻的全部条目
    （同一把跨进程锁下没有并发写者），并集因此只会让删除更保守——失败方向仍是
    §7.5.3 的"宁可少删"。

    锁内读不可信（``None``）⟹ 直接返回 ``None``（整档跳过）。这里**不许**退回
    旧快照：旧快照缺的正是"刚加的条目"，拿它当依据就是把误删重新引进来。
    """
    if current is None:
        return None
    if stale is None:
        return current
    merged = dict(stale)
    merged.update(current)
    return merged


def _op_label(op: Any, module: Any) -> str:
    """审计 ``skip`` 行的 ``op`` 字段（"merge" / "archive:fact" 这类短标签）。"""
    if isinstance(op, module.MergeOp):
        return "merge"
    return f"archive:{getattr(op, 'layer', '')}"


def _skip_counts(skips: list[tuple[str, str, str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for _label, _phase, why in skips:
        counts[why] = counts.get(why, 0) + 1
    return counts


def _committed_counts(will_apply: list[Any], module: Any) -> dict[str, int]:
    merge = 0
    archive_fact = 0
    archive_topic = 0
    for op in will_apply:
        if isinstance(op, module.MergeOp):
            merge += 1
        elif getattr(op, "layer", "") == "fact":
            archive_fact += 1
        else:
            archive_topic += 1
    return {"merge": merge, "archive_fact": archive_fact,
            "archive_topic": archive_topic}
