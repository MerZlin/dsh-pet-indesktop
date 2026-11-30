# -*- coding: utf-8 -*-
"""这一轮**到底给了模型哪几条记忆**——只读 `storeRoot/harness.sqlite3` 的那一行审计。

## 为什么是"读已有审计"，不是新造一份清单

Harness 每回合把当轮注入的快照写进 store 的审计日志（`crates/pet-loop/src/lib.rs::
record_memory_injection`，`kind='memory_injected'`，`detail` 是
`{turnId, sessionId, refs, omitted, scopes}`）。它是**既有事实**，不是本模块的推断。
设计 §16.2 的口径是"记进当前 turn，不靠事后重算猜模型看过什么"——所以这里既不重算
（排序/预算在 `memory_inject.rs`，复算必错），也不另存一份清单（那就是第二个真相）。

因此本模块**零契约变更**：不加 RPC、不建表、不迁移、不写库。只读一次，读到什么说什么。

## 四条不许含糊的地方

① **精确匹配 `sessionId` + `turnId`，绝不"取最近一条"。** 桌面单用户上"最近一条"看着
   像"这一轮"，但迟到事件、另一扇窗、嵌套子任务都会让它变成**别人的**那一轮；那时候
   页面会把别的回合的注入摆成"这一轮用过这些"，而这一条正是要防的假话。拿不到这两个
   身份就说"还没有可核对的位置"（:data:`STATE_UNBOUND`），不猜。

② **查不到 ≠ 零注入。** 空注入（`refs` 空且 `omitted == 0`）时 Harness **直接不写审计**
   （`record_memory_injection` 的第一行 `return`），写审计失败也只发一条 warning
   （`pet-loop` 的 `control.display.diagnostic`）。所以"没有记录"只能读成
   **暂无可核验记录**（:data:`STATE_ABSENT`），不能反推"本轮没有记忆"。

③ **只给历史版本引用，不拿现在的正文冒充当时那一版。** `refs` 是 `id@revision`
   （`memory_inject.rs` 的 `format!("{}@{}", entry.id, entry.revision)`）。审计里**没有
   正文**，`memory.read` 也只能回当前那一条；所以「本轮用的是第 N 版」是一个**引用**，
   正文只在这一页恰好读到同一版时才对得上（:func:`InjectedRefs.row_note` 逐行说清）。

④ **读不到要降级成一句人话，不是空表。** 缺库、旧库缺表、被锁、文件不是 SQLite、
   某几行 `detail` 不是合法 JSON——五种都有各自的说法（:func:`_degraded`），页面上照实
   写。SQL 只有这一处适配器（:data:`AUDIT_SQL` + :func:`read_audit_rows`），要改查询只改
   这里。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

#: store 的库文件名（`storeRoot/harness.sqlite3`，与 `harness_session._connection_launch_facts`
#: 读 `config_documents` 用的是同一个文件）。
STORE_FILE = "harness.sqlite3"

#: 审计表与它那一列（`crates/pet-store/src/recovery.rs::record_audit`）。
AUDIT_TABLE = "recovery_audit"

#: 注入快照的种类名（`pet-loop` 里那一个写死的字面量）。
AUDIT_KIND = "memory_injected"

#: 一次最多回看多少行审计（有界扫描；找不到就是"没找到"，不是"没有"。）
MAX_SCAN = 4000

#: 读侧超时（秒）。写者在写时读者会等这么久就放弃并降级成一句"正忙"。
READ_TIMEOUT_S = 1.0

#: 唯一的 SQL。`audit_id DESC` 与 store 自己的 `read_audit` 同一口径（新的在前）。
AUDIT_SQL = (
    f"SELECT at, detail FROM {AUDIT_TABLE} WHERE kind = ? ORDER BY audit_id DESC LIMIT ?"
)

#: 四种状态。`found` 之外的三种都**不是**"零注入"。
STATE_FOUND = "found"
STATE_ABSENT = "absent"
STATE_UNAVAILABLE = "unavailable"
STATE_UNBOUND = "unbound"

#: 服务端给"来源与记录不同"的那一个原因码（与 `pet-store` 写死的字面量同一个词）。
REVIEW_REASON_SOURCE_CHANGED = "source-changed"


@dataclass(frozen=True)
class TurnRef:
    """一条注入引用：`id@revision`（审计里**没有**正文）。"""

    entry_id: str
    revision: int
    raw: str = ""

    @classmethod
    def parse(cls, value: Any) -> "TurnRef | None":
        """`"mem:abc@3"` → :class:`TurnRef`；认不出返回 `None`（不猜版本号）。"""
        text = str(value or "").strip()
        if "@" not in text:
            return None
        entry_id, _, tail = text.rpartition("@")
        entry_id = entry_id.strip()
        if not entry_id:
            return None
        try:
            revision = int(tail.strip())
        except (TypeError, ValueError):
            return None
        return cls(entry_id=entry_id, revision=revision, raw=text)


@dataclass(frozen=True)
class InjectedRefs:
    """这一轮的注入快照（读不到时只有 `state` 与 `note` 两格有意义）。"""

    state: str
    #: 审计行自己的时间戳（store 写的 `at`，不是客户端算的）。
    at: str = ""
    refs: tuple[TurnRef, ...] = ()
    omitted: int = 0
    scopes: tuple[str, ...] = ()
    #: 降级/说明那一句人话（只有 `found` 才可能为空）。
    note: str = ""
    #: 这一趟看了多少行审计（0 = 一行都没读，例如库里没有这种记录）。
    scanned: int = 0
    #: 看了但解析不了的审计行数（`detail` 不是 JSON 对象 / 字段形状不对）。
    unparsed: int = 0
    #: 调用方点名的那两个身份（回显用：页面据此说"查的是哪一轮"）。
    session_id: str = ""
    turn_id: str = ""

    @property
    def found(self) -> bool:
        return self.state == STATE_FOUND

    def ref_for(self, entry_id: Any) -> TurnRef | None:
        """这一条记忆在这一轮里被用过吗（按 id，不看版本）。"""
        wanted = str(entry_id or "")
        if not wanted:
            return None
        for ref in self.refs:
            if ref.entry_id == wanted:
                return ref
        return None

    def row_note(self, entry_id: Any, revision: Any) -> str:
        """某一行在"本轮注入"这件事上的**一句**说明（空串 = 本轮没给它）。

        版本不同时**只说引用**：审计里没有正文，拿现在的正文当"当时那一版"就是冒充。
        """
        ref = self.ref_for(entry_id)
        if ref is None:
            return ""
        try:
            current = int(revision)
        except (TypeError, ValueError):
            return f"本轮用过（当时第 {ref.revision} 版）"
        if ref.revision == current:
            return f"本轮用过（第 {ref.revision} 版）"
        return f"本轮用的是第 {ref.revision} 版（现在是第 {current} 版）"

    def unlisted(self, known_ids: Iterable[Any]) -> tuple[TurnRef, ...]:
        """本轮用过、但**不在**这一页读数里的那些引用（只给引用，不给正文）。"""
        known = {str(item or "") for item in known_ids}
        return tuple(ref for ref in self.refs if ref.entry_id not in known)

    def describe(self) -> str:
        """页面顶上那一句（读不到时就是降级的原因）。"""
        if self.state != STATE_FOUND:
            return self.note
        parts = [f"本轮注入了 {len(self.refs)} 条记忆"]
        if self.omitted:
            parts.append(f"因预算或条数上限还有 {self.omitted} 条没有给")
        if self.scopes:
            parts.append("作用域：" + "、".join(self.scopes))
        if self.at:
            parts.append(f"记录于 {self.at}")
        text = "；".join(parts) + "（这一行是当轮审计快照，不是现在的记忆状态）。"
        if self.unparsed:
            text += f"另有 {self.unparsed} 条注入记录解析不了，已跳过。"
        return text


def _degraded(state: str, note: str, **kwargs: Any) -> InjectedRefs:
    return InjectedRefs(state=state, note=note, **kwargs)


def open_readonly(store_root: Any) -> tuple[sqlite3.Connection | None, str]:
    """以 `mode=ro` 打开库；`(连接, 失败原因)`，**绝不创建、绝不迁移**。

    这是全模块唯一打开库的地方（SQL 也只在上面的 :data:`AUDIT_SQL`）。读不到时把原因
    分类成一句人话，由调用方原样显示——**不**返回空结果冒充"没有记录"。
    """
    root_text = str(store_root or "").strip()
    if not root_text:
        return None, "这条连接还没有报出 store 根目录（`hello` 的 `storeRoot`），没有可读的审计库。"
    database = Path(root_text) / STORE_FILE
    try:
        if not database.is_file():
            return None, f"store 里还没有 {STORE_FILE}（这个引擎还没写过库），没有可读的审计。"
    except OSError as error:
        return None, f"读不到 {STORE_FILE} 的信息：{error}。"
    try:
        connection = sqlite3.connect(
            database.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=READ_TIMEOUT_S,
        )
    except sqlite3.Error as error:
        return None, f"打不开 {STORE_FILE}（只读）：{error}。"
    return connection, ""


def read_audit_rows(connection: sqlite3.Connection, limit: int = MAX_SCAN) -> list[tuple[str, str]]:
    """只读一次审计（`(at, detail)`），新的在前。**唯一**的 SQL 调用点。"""
    cursor = connection.execute(AUDIT_SQL, (AUDIT_KIND, max(1, int(limit))))
    rows = cursor.fetchall()
    result: list[tuple[str, str]] = []
    for row in rows:
        at = "" if row[0] is None else str(row[0])
        detail = "" if row[1] is None else str(row[1])
        result.append((at, detail))
    return result


def read_injected(
    store_root: Any,
    *,
    session_id: Any = "",
    turn_id: Any = "",
    limit: int = MAX_SCAN,
) -> InjectedRefs:
    """这一轮（`sessionId` + `turnId` 精确匹配）的注入快照。

    四个身份/存储前提任何一个不成立都降级成一句人话，**不**拿"最近一条"顶替。
    """
    session = str(session_id or "").strip()
    turn = str(turn_id or "").strip()
    if not session or not turn:
        return _degraded(
            STATE_UNBOUND,
            "这一轮到底给了模型哪几条记忆，还没有可核对的位置：这一页还没拿到"
            "当前会话与回合。",
            session_id=session,
            turn_id=turn,
        )
    connection, problem = open_readonly(store_root)
    if connection is None:
        return _degraded(STATE_UNAVAILABLE, problem, session_id=session, turn_id=turn)
    try:
        rows = read_audit_rows(connection, limit)
    except sqlite3.OperationalError as error:
        text = str(error).lower()
        if "no such table" in text:
            note = ("这个库里没有 recovery_audit 表（旧库或还没写过审计），"
                    "拿不到本轮的注入记录。")
        elif "locked" in text or "busy" in text:
            note = "审计库这会儿被占用（引擎正在写），读不到本轮的注入记录。"
        else:
            note = f"读审计失败了：{error}。"
        return _degraded(STATE_UNAVAILABLE, note, session_id=session, turn_id=turn)
    except sqlite3.DatabaseError as error:
        return _degraded(
            STATE_UNAVAILABLE,
            f"审计库读不了（文件不是有效的 SQLite 或已损坏）：{error}。",
            session_id=session,
            turn_id=turn,
        )
    finally:
        connection.close()

    unparsed = 0
    scanned = 0
    for at, detail in rows:
        scanned += 1
        try:
            payload = json.loads(detail)
        except (TypeError, ValueError):
            unparsed += 1
            continue
        if not isinstance(payload, Mapping):
            unparsed += 1
            continue
        if (str(payload.get("sessionId") or "").strip() != session
                or str(payload.get("turnId") or "").strip() != turn):
            continue
        refs: list[TurnRef] = []
        raw_refs = payload.get("refs")
        for item in raw_refs if isinstance(raw_refs, (list, tuple)) else ():
            ref = TurnRef.parse(item)
            if ref is None:
                unparsed += 1
                continue
            refs.append(ref)
        scopes_raw = payload.get("scopes")
        scopes = tuple(str(item) for item in scopes_raw) if isinstance(scopes_raw, (list, tuple)) else ()
        try:
            omitted = int(payload.get("omitted") or 0)
        except (TypeError, ValueError):
            omitted = 0
        return InjectedRefs(
            state=STATE_FOUND,
            at=at,
            refs=tuple(refs),
            omitted=omitted,
            scopes=scopes,
            scanned=scanned,
            unparsed=unparsed,
            session_id=session,
            turn_id=turn,
        )

    note = ("暂无可核验记录：这个库里没有找到这一轮的记忆使用记录。"
            "空注入本来就不写审计、写审计失败也只记一条 warning，所以**这不等于本轮"
            "没有注入记忆**。")
    if unparsed:
        note += f"另外这 {unparsed} 行注入记录的 detail 解析不了，已跳过。"
    if scanned >= max(1, int(limit)):
        note += f"（这一趟最多回看 {int(limit)} 行审计，更早的没有看。）"
    return InjectedRefs(
        state=STATE_ABSENT,
        note=note,
        scanned=scanned,
        unparsed=unparsed,
        session_id=session,
        turn_id=turn,
    )


def store_root_of(connection: Any) -> str:
    """连接自己报的 store 根（`hello.instance_facts.storeRoot`）；报不出就是空串。

    生产这条连接是 `HarnessConfigLink`（`ai_settings_entry.connection_for`），实例事实在
    `link.client()` 那一层——所以先读本层的属性，再**一次**有界 unwrap 到 `client()`。
    拿不到（没连、抛异常、形状不对）就是空串：**不许**退回配置默认路径或 cwd，那会把
    "读不到"变成"查到别处的库"。
    """
    def _facts_root(target: Any) -> str:
        facts = getattr(target, "instance_facts", None)
        root = getattr(facts, "store_root", "") if facts is not None else ""
        if root:
            return str(root)
        for name in ("store_root", "storeRoot"):
            value = getattr(target, name, "")
            if value:
                return str(value)
        return ""

    root = _facts_root(connection)
    if root:
        return root
    unwrap = getattr(connection, "client", None)
    if callable(unwrap):
        try:
            return _facts_root(unwrap())
        except Exception:  # noqa: BLE001 - 拿不到连接 = 没有根（不猜）
            return ""
    return ""


#: 复核原因码的人话（只认服务端真的写过的那一个；别的原样念出来）。
REVIEW_REASON_TEXT = {
    REVIEW_REASON_SOURCE_CHANGED: (
        "来源文件与记录时不同（服务端只记了这一种原因，分不清是改过还是不见了）"
    ),
}


def review_reason_text(reason: Any) -> str:
    """`reviewReason` → 一句人话（空 = 没有原因码）。**不**把 `source-changed` 读成"改过"。"""
    code = str(reason or "").strip()
    if not code:
        return ""
    return REVIEW_REASON_TEXT.get(code, f"服务端给的原因是 {code}")


@dataclass(frozen=True)
class TurnContext:
    """这一面板**此刻**的回合（只读内存；页面按归属去问，不订阅任何全局广播）。

    `finished` 是"这一轮已经有终态了"这一个事实：页面据此在**下次画**时重读注入快照
    （终态那一刻 Harness 才把 `memory_injected` 审计写完）。它**不**等于"页面该被作废"
    ——作废只发生在"本页的上下文真的变了"。
    """

    session_id: str = ""
    turn_id: str = ""
    finished: bool = False

    @property
    def bound(self) -> bool:
        return bool(self.session_id and self.turn_id)

    @classmethod
    def of(cls, session_id: Any, turn_id: Any) -> "TurnContext":
        return cls(str(session_id or "").strip(), str(turn_id or "").strip())
