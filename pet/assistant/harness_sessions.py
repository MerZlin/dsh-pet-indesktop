# -*- coding: utf-8 -*-
"""Harness 会话的**导航索引**与历史读回（R2 最后一段接线，Qt-free）。

两件事，都刻意不做第二份会话真相：

1. **索引**（`<config.dir>/harness/sessions.json`）：只记"有哪些 Harness 会话、显示名、
   最后活动时间、最后一次终态摘要、是不是关窗后仍在跑"。它**不含消息、不含事件、不含正文**
   —— 侧栏要的只是"能列出、能点开"，正文永远从投影读回来。
2. **读回**：首屏使用 `live_only` attach 的高水位与有界 `event.fetch`，用 canonical
   投影恢复末轮；往前翻只读历史，不把旧证据送进当前回合的实时投影。用户正文通过
   `blob.read` 读回，导航发现走 `session.list`。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ..harness_client.errors import HarnessProtocolError
from ..harness_client.history import content_ref_digest, content_ref_preview

log = logging.getLogger(__name__)

INDEX_NAME = "sessions.json"
INDEX_VERSION = 1
#: 索引上限（一个用户能记住的会话数远小于它；超出先丢最久没动的）。
MAX_SESSIONS = 200
#: 显示名上限（侧栏一行放不下更长的话）。
TITLE_MAX_CHARS = 60

STATE_RUNNING = "running"
STATE_IDLE = "idle"

_LOCK = threading.RLock()


@dataclass(frozen=True)
class HarnessSessionMeta:
    """侧栏要的一行：**鸭子类型**对齐 `chat.session_store.SessionMeta`。

    侧栏的读法只碰这几个字段（`session_id` / `updated_at` / `custom_title` / `preview`
    / `pinned`），所以这里按同样的名字给出——不要求面板为"另一类会话"写第二套渲染。
    """

    session_id: str
    title: str = ""
    updated_at: str = ""
    state: str = STATE_IDLE
    turns: int = 0
    terminal: str = ""
    source: str = ""
    workspace: str = ""

    @property
    def custom_title(self) -> str:
        """侧栏优先读它（Harness 会话没有改名入口，恒为空）。"""
        return ""

    @property
    def preview(self) -> str:
        """首句预览（Harness 侧栏用索引里的显示名）。"""
        return self.title

    @property
    def pinned(self) -> bool:
        return False

    @property
    def message_count(self) -> int:
        return int(self.turns or 0)

    @property
    def character_id(self) -> str:
        return ""

    @property
    def created_at(self) -> str:
        return ""

    @property
    def running(self) -> bool:
        return self.state == STATE_RUNNING

    def as_dict(self) -> dict:
        data = {
            "sessionId": self.session_id,
            "title": self.title,
            "updatedAt": self.updated_at,
            "state": self.state,
            "turns": self.turns,
            "terminal": self.terminal,
            "source": self.source,
        }
        if self.workspace:
            data["workspace"] = self.workspace
        return data


# ---------------------------------------------------------------- 索引落点
def index_path(config) -> Path:
    base = str(getattr(config, "dir", "") or "").strip()
    root = Path(base) / "harness" if base else Path.cwd() / "harness"
    return root / INDEX_NAME


def _load(config) -> dict:
    path = index_path(config)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": INDEX_VERSION, "sessions": {}}
    sessions = raw.get("sessions")
    if not isinstance(sessions, dict):
        sessions = {}
    return {"version": INDEX_VERSION, "sessions": sessions}


def _store(config, data: dict) -> bool:
    path = index_path(config)
    rows = data.get("sessions") or {}
    if len(rows) > MAX_SESSIONS:
        ordered = sorted(rows.items(), key=lambda item: str(item[1].get("updatedAt") or ""))
        data = {"version": INDEX_VERSION,
                "sessions": dict(ordered[len(ordered) - MAX_SESSIONS:])}
    payload = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:  # noqa: BLE001 - 索引是旁路：写不进去不该弄坏回合
        log.warning("Harness 会话索引写不进去（侧栏这一条会缺）", exc_info=True)
        return False


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _title(text) -> str:
    line = ""
    for row in str(text or "").splitlines():
        if row.strip():
            line = row.strip()
            break
    return line[:TITLE_MAX_CHARS]


# ---------------------------------------------------------------- 登记
def note_session(config, session_id, *, title: str = "", terminal: str = "",
                 state: str = STATE_IDLE, turns: int = 0, source: str = "",
                 workspace: str = "") -> None:
    """登记/更新一条（幂等：同一 id 只更新字段，不新增行）。"""
    key = str(session_id or "").strip()
    if not key:
        return
    with _LOCK:
        data = _load(config)
        rows = data["sessions"]
        row = dict(rows.get(key) or {})
        row["sessionId"] = key
        if title:
            row["title"] = _title(title)
        elif not row.get("title"):
            row["title"] = key
        if terminal:
            row["terminal"] = str(terminal)
        if state:
            row["state"] = str(state)
        if turns:
            row["turns"] = int(turns)
        if source:
            row["source"] = str(source)
        if workspace:
            row["workspace"] = str(workspace)
        row.setdefault("turns", 0)
        row.setdefault("terminal", "")
        row.setdefault("source", "")
        row["updatedAt"] = _now()
        rows[key] = row
        _store(config, data)


def mark_state(config, session_id, state: str) -> None:
    note_session(config, session_id, state=state)


def list_sessions(config) -> tuple[HarnessSessionMeta, ...]:
    """侧栏可列的 Harness 会话（最近活动的在前）。"""
    with _LOCK:
        rows = (_load(config).get("sessions") or {}).values()
        metas = [
            HarnessSessionMeta(
                session_id=str(row.get("sessionId") or ""),
                title=str(row.get("title") or ""),
                updated_at=str(row.get("updatedAt") or ""),
                state=str(row.get("state") or STATE_IDLE),
                turns=int(row.get("turns") or 0),
                terminal=str(row.get("terminal") or ""),
                source=str(row.get("source") or ""),
                workspace=str(row.get("workspace") or ""),
            )
            for row in rows
            if str(row.get("sessionId") or "").strip()
        ]
    metas.sort(key=lambda meta: meta.updated_at, reverse=True)
    return tuple(metas)


def note_discovered(config, session_id, *, updated_at: str = "", terminal: str = "",
                    title: str = "", workspace: str = "") -> None:
    """把 `session.list` 发现到的事实写回缓存（**只写显示名/终态/时间**，不写正文）。

    与 `note_session` 的差别只有一处：`updatedAt` 用**服务端给的**那个，而不是"现在"，
    否则每次刷新都会把顺序改成"刚刷新过的最新"。
    """
    key = str(session_id or "").strip()
    if not key:
        return
    with _LOCK:
        data = _load(config)
        rows = data["sessions"]
        row = dict(rows.get(key) or {})
        row["sessionId"] = key
        if title:
            row["title"] = _title(title)
        # 发现本身不带标题：**不**拿 id 冒充显示名（等打开历史时由 blob 正文补上）。
        if terminal:
            row["terminal"] = str(terminal)
        if workspace:
            row["workspace"] = str(workspace)
        row.setdefault("state", STATE_IDLE)
        row.setdefault("turns", 0)
        row.setdefault("terminal", "")
        row.setdefault("source", "")
        row["updatedAt"] = str(updated_at or row.get("updatedAt") or _now())
        rows[key] = row
        _store(config, data)


def discover(config, assistant=None, *, page_limit: int = 50,
             timeout: float = 5.0) -> tuple[HarnessSessionMeta, ...]:
    """**以 `session.list` 为发现来源**；本地 `sessions.json` 只提供显示名缓存。

    索引丢失、换进程重启、甚至从没登记过——只要 Harness 的 store 里还有事件，这里就能
    列出来（标题为空时侧栏显示 id）。调用失败（老版本/服务不可用）才退回缓存，并在
    日志里留一条：绝不"因为本地没有就当作不存在"。
    """
    cached = {meta.session_id: meta for meta in list_sessions(config)}
    if assistant is None:
        return tuple(cached.values())
    if not assistant.available():
        return tuple(cached.values())
    try:
        client = assistant.client()
        summaries = client.list_all_sessions(
            backend_id=getattr(assistant, "backend_id", "") or None,
            page_limit=page_limit, timeout=timeout)
    except Exception:  # noqa: BLE001 - 发现失败 = 退回缓存，不编造
        log.warning("session.list 不可用（退回本地索引）", exc_info=True)
        return tuple(cached.values())
    metas = []
    for row in summaries:
        known = cached.get(row.session_id)
        metas.append(HarnessSessionMeta(
            session_id=row.session_id,
            title=known.title if known is not None else "",
            updated_at=row.updated_at or (known.updated_at if known is not None else ""),
            state=known.state if known is not None else STATE_IDLE,
            turns=row.event_count or (known.turns if known is not None else 0),
            terminal=row.terminal_state or (known.terminal if known is not None else ""),
            source=known.source if known is not None else "harness",
            workspace=known.workspace if known is not None else "",
        ))
        if (known is None or known.terminal != row.terminal_state
                or known.updated_at != row.updated_at):
            note_discovered(config, row.session_id, updated_at=row.updated_at,
                            terminal=row.terminal_state)
    return tuple(metas)


def is_known(config, session_id) -> bool:
    key = str(session_id or "").strip()
    if not key:
        return False
    with _LOCK:
        return key in (_load(config).get("sessions") or {})


def running_sessions(config) -> tuple[HarnessSessionMeta, ...]:
    """关窗后仍在跑的会话（重开面板要接着看的那一条）。"""
    return tuple(meta for meta in list_sessions(config) if meta.running)


# ---------------------------------------------------------------- 关窗继续跑
#: 进程级的"还活着的接线"登记处：关窗只 detach 时把 `HarnessAssistant` 挂在这里，
#: 下次打开面板接着用同一条连接（不新开第二条，也不重起服务）。**不落盘**：进程退出
#: 就一起没了——这正是"不偷偷常驻"的另一半。
#:
#: 键 = 那条会话的**线上 id**（`session:<…>`，由产品会话 id 推出），条目里另存这份登记
#: 属于哪个配置目录（`index_path`）。所以"接回"只发生在同一个 profile/工作区里的同一条
#: 会话上：A 面板的连接不会被接给 B 面板，换一棵配置目录更不会（跨进程也接不到，
#: 这张表本来就不落盘）。
_KEPT: dict[str, tuple] = {}
#: 一次接回前的探活上限（复用连接自己的 heartbeat 那条 `ping`，一次、有界）。
PROBE_TIMEOUT_S = 3.0
#: 登记表上限。正常情况下它只有 0~1 条（关窗那一刻才登记），超过这个数只说明有人的登记
#: 一次都没被接回（会话被删了 / 重开面板落到了别的会话上）——那就先关掉最旧的那条，
#: 别让"活连接"无限攒着。
MAX_KEPT = 8
_ATEXIT_HOOKED = False

#: 探不通时页面上那句话（**页内常显**，不是弹窗）：用户得知道这一次是新建的，
#: 上一轮的结果要去侧栏那条会话里读。
DEAD_NOTICE = (
    "关窗时留下的那条连接已经没有回音（服务端没应答），这次按新连接打开；"
    "上一轮的结果可以在侧栏那条会话里读到。")


@dataclass(frozen=True)
class Kept:
    """一次"接回"的结果。

    `assistant` 非 None = 复查通过，可以接着用同一条连接；否则 `notice` 说清为什么没
    接回（空串 = 压根没有登记，页面上什么都不用说——那不是需要用户知道的事）。
    """

    assistant: object = None
    notice: str = ""

    def __bool__(self) -> bool:
        return self.assistant is not None


def keep(config, session_id: str, assistant) -> None:
    """挂上一条还活着的接线（关窗继续跑用；进程退出即失效）。"""
    key = str(session_id or "").strip()
    if not key or assistant is None:
        return
    _hook_exit_cleanup()
    evicted: list = []
    with _LOCK:
        _KEPT[key] = (assistant, index_path(config))
        while len(_KEPT) > MAX_KEPT:
            oldest = next(iter(_KEPT))
            if oldest == key:
                break
            evicted.append(_KEPT.pop(oldest)[0])
    # 淘汰在锁外收口：`close()` 会等线程（stdio 还要等子进程），持锁做这件事等于让
    # 另一个线程的"接回"跟着一起卡在这里。
    for stale in evicted:
        log.info("关窗保留的接线超过 %d 条：先关掉最旧的那条", MAX_KEPT)
        _close_quietly(stale)


def _close_quietly(assistant) -> None:
    try:
        assistant.close()
    except Exception:  # noqa: BLE001 - 收口路径不许抛（对象可能已经被关过）
        log.debug("关窗保留的接线收口失败（已忽略）", exc_info=True)


def _hook_exit_cleanup() -> None:
    """进程退出时把没人接回的连接统一关掉（不新增定时器、不新增线程）。"""
    global _ATEXIT_HOOKED
    if _ATEXIT_HOOKED:
        return
    _ATEXIT_HOOKED = True
    try:
        import atexit

        atexit.register(close_kept)
    except Exception:  # noqa: BLE001 - 挂不上就是少一次收口，不许影响关窗
        log.warning("关窗保留接线的退出收口没挂上（退出时不会统一关闭）", exc_info=True)


def close_kept() -> None:
    """放掉**全部**登记并收口那些连接（进程退出的统一出口，也供测试用）。"""
    with _LOCK:
        assistants = [pair[0] for pair in _KEPT.values()]
        _KEPT.clear()
    for assistant in assistants:
        _close_quietly(assistant)


def _probe(assistant, timeout: float) -> str:
    """一次**有界**探活；返回空串 = 那条连接还活着。

    只碰**已经开着的那条连接**（`_client` + 一次 `ping`）：绝不调
    `HarnessAssistant.client()`——那条路在连接失效时会先关旧连接、再新起一个
    `pet-harness`，拿它探活等于用"新开一条"冒充"这条还活着"。
    """
    client = getattr(assistant, "_client", None)
    if client is None:
        return "关窗时那条连接已经不在了"
    failure = getattr(client, "failure", None)
    if failure is not None:
        return str(failure)
    try:
        client.ping(nonce="kept", timeout=timeout)
    except TypeError:
        # 老客户端没有可选超时：换一次没有超时参数的探活就是**无界**等待，宁可判死。
        return "这条连接不支持有界探活"
    except Exception as exc:  # noqa: BLE001 - 探不通就是探不通，原因只进日志
        return str(exc) or exc.__class__.__name__
    return ""


def take(config, session_id: str, *, timeout: float = PROBE_TIMEOUT_S) -> Kept:
    """取回还能用的接线（同一条连接）；取不到返回 ``Kept()``。

    三种"取不到"要分开：没有登记（什么都不说）／登记在但那条连接已经死了（丢弃 +
    `notice`，页面如实说）／登记在但配置目录或会话对不上（丢弃，没什么可对用户说的）。
    取到就**弹掉**这条登记：一条连接只归一个面板。
    """
    key = str(session_id or "").strip()
    if not key:
        return Kept()
    with _LOCK:
        # 先**占住**（弹掉）再探活：一条连接只归一个面板，两个面板同时开也不会共用同一份。
        entry = _KEPT.pop(key, None)
    if entry is None:
        return Kept()
    assistant, path = entry
    if path != index_path(config) or getattr(assistant, "_closed", False):
        return Kept()
    problem = _probe(assistant, timeout)
    if problem:
        log.warning("关窗保留的那条连接探不通（不接回，按新建走）：%s", problem)
        _close_quietly(assistant)
        return Kept(notice=DEAD_NOTICE)
    return Kept(assistant=assistant)


def drop_kept(session_id: str = "") -> None:
    """放掉登记（测试与收口用；空串 = 全放）。**不关**那些连接。"""
    with _LOCK:
        if not session_id:
            _KEPT.clear()
            return
        _KEPT.pop(str(session_id).strip(), None)


def kept_ids() -> tuple:
    """此刻还挂着、没被接回的会话 id（诊断与测试读它；不探活、不改表）。"""
    with _LOCK:
        return tuple(_KEPT.keys())


# ---------------------------------------------------------------- 读回
@dataclass(frozen=True)
class TranscriptTurn:
    """读回的一段（只读；按 `turnId` 归组，`view` 仍是同一份投影快照）。"""

    turn_id: str = ""
    user_text: str = ""
    assistant_text: str = ""
    reasoning: str = ""
    tools: tuple = ()
    terminal_state: str = ""
    reason_codes: tuple = ()

    @property
    def title(self) -> str:
        """这一段的显示名（用户那句话的第一行；没有正文就退回工具行）。"""
        line = _title(self.user_text)
        if line:
            return line
        if self.tools:
            return f"{self.tools[0][0]} · {self.tools[0][1]}"
        return _title(self.assistant_text)


# 实测 2,000 条首屏 p95 已达 1.69 s（6.45 MB），靠近 2 s 上限；取其十分之一，
# 为长事件留下余量。首屏仍只解码末轮的用户正文，不为窗口中的其他回合逐个读 blob。
RECENT_HISTORY_EVENTS = 200
# 显式翻页才恢复多轮正文：测试夹具每轮 4 条，64 条约 16 轮，限制串行 blob 请求量。
OLDER_HISTORY_EVENTS = 64


def _split_request(text: str) -> str:
    """从提交正文里取回**用户原话**（摊平布局的 `【本轮请求】` 段之后的部分）。

    为什么要这一步：`payload.text` 是"模型看到的那一份"（人设/记忆/历史 + 本轮请求，
    见 `harness_context.flatten`），而用户在界面上说的是最后那一段。历史读回要显示的是
    用户那句话，不是整段提示词。没有这个段头（导入的旧束、别的客户端写的 payload）时
    原样返回整份正文——不猜、不截断。
    """
    from .harness_context import HEAD_REQUEST

    marker = chr(10) * 2 + HEAD_REQUEST + chr(10) * 2
    index = text.rfind(marker)
    if index < 0:
        return text
    return text[index + len(marker):].strip()


def _user_text(client, payload, *, strict=False) -> tuple:
    """`user_intent.payload` → `(正文, 来源)`；正文优先 `contentRef` + `blob.read`。

    三种情况都要说清楚（不许拿标题冒充正文）：
    * 有 `contentRef.digest` → `blob.read` 分页读回**逐字**正文（`blob.read`）；
    * 没有引用 → 载荷里若有 `text` 就用它（部分实现会内联）；
    * 都没有 → 退回 `contentRef.preview` 并标记来源为 `preview`（侧栏/对话页会注明）。
    """
    digest = content_ref_digest(payload)
    if digest and client is not None:
        try:
            return _split_request(client.read_blob_text(digest)), "blob"
        except Exception:  # noqa: BLE001 - 首屏仍可退化到预览；翻页由用户重试
            if strict:
                raise
            log.warning("user_intent 正文读回失败（退回 preview）", exc_info=True)
    inline = str((payload or {}).get("text") or "")
    if inline:
        return inline, "payload"
    preview = content_ref_preview(payload)
    return preview, ("preview" if preview else "missing")


def transcript(assistant, session_id, *, timeout: float = 30.0) -> tuple:
    page = open_transcript(assistant, session_id, timeout=timeout)
    return page.turns, page.view, page.high_watermark


@dataclass(frozen=True)
class TranscriptPage:
    events: tuple
    turns: tuple
    view: object
    high_watermark: int
    client: object
    identity: object


def open_transcript(assistant, session_id, *, timeout: float = 30.0) -> TranscriptPage:
    turn = assistant.attach_turn(session_id, timeout=timeout, recent_events=RECENT_HISTORY_EVENTS)
    canonical = turn.canonical()
    events = canonical.recent_events(RECENT_HISTORY_EVENTS)
    turns = _transcript_turns(turn.client, events)
    if turns and turns[-1].user_text and not any(
        meta.title and meta.title != session_id for meta in list_sessions(assistant.config)
        if meta.session_id == session_id
    ):
        note_discovered(assistant.config, session_id, title=turns[-1].user_text)
    return TranscriptPage(events, turns, turn.view(), canonical.high_watermark,
                          turn.client, turn.identity)


def older_transcript(client, identity, visible: tuple) -> tuple:
    last = visible[0].sequence - 1
    first = max(1, last - OLDER_HISTORY_EVENTS + 1)
    events = client.fetch_range(identity, first, last)
    if events and events[-1].sequence != last:
        raise HarnessProtocolError("older history did not reach the displayed page")
    if not events:
        return (), ()
    boundary_turn = visible[0].identity.turn_id
    if boundary_turn and events[-1].identity.turn_id == boundary_turn:
        # A page boundary can split a turn. Re-fold only the adjoining displayed turn.
        end = next((i for i, event in enumerate(visible)
                    if event.identity.turn_id != boundary_turn), len(visible))
        joined = events + visible[:end]
    else:
        joined = events
    return events, _transcript_turns(client, joined, strict=True)


def _transcript_turns(client, events, *, strict=False) -> tuple:
    order: list[str] = []
    buckets: dict[str, dict] = {}

    def bucket(turn_id: str) -> dict:
        key = str(turn_id or "")
        slot = buckets.get(key)
        if slot is None:
            slot = {"turn_id": key, "user_text": "", "assistant_text": "",
                    "reasoning": "", "tools": [], "terminal_state": "",
                    "reason_codes": ()}
            buckets[key] = slot
            order.append(key)
        return slot

    for event in events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        turn_id = str(getattr(event.identity, "turn_id", "") or "")
        slot = bucket(turn_id)
        if event.category == "user_intent":
            if not slot["user_text"]:
                slot["user_text"], _source = _user_text(client, payload, strict=strict)
        elif event.category == "model_message":
            text = _blocks_text(payload, "text")
            thinking = _blocks_text(payload, "reasoning_text")
            if text:
                slot["assistant_text"] = text
            if thinking:
                slot["reasoning"] = thinking
        elif event.category == "tool_call":
            operation_id = str(payload.get("operationId") or "")
            if operation_id:
                # 内部行多带一列 operationId（第 4 列），**公开的三元组形状不变**：
                # 收口时 `tools = ((row[0], row[1], row[2]), ...)`。没有这一列，结果就只能
                # 按"第一个空行"猜归属（改前正是如此：同 turn 两次调用的结果会互串）。
                row = [str(payload.get("toolName") or ""),
                       str(payload.get("effectClass") or ""), "", operation_id]
                slot.setdefault("tool_by_op", {})[operation_id] = row
                slot["tools"].append(row)
                # 结果先到、调用后到（页边界/重投都可能）：把等待中的那份补上。
                pending = slot.setdefault("tool_result_pending", {})
                if operation_id in pending:
                    outcome, summary = pending.pop(operation_id)
                    row[1] = outcome or row[1]
                    row[2] = summary
        elif event.category == "tool_result":
            operation_id = str(payload.get("operationId") or "")
            outcome = str(payload.get("outcome") or "")
            summary = str(payload.get("summary") or "")
            row = slot.setdefault("tool_by_op", {}).get(operation_id)
            if row is None:
                # 这一页里没有那条调用：**宁可空着，也不许挪给别的行**。同 turn 之后
                # 才出现的调用会从 `tool_result_pending` 里把它取走。
                slot.setdefault("tool_result_pending", {})[operation_id] = (outcome, summary)
            else:
                # 同一个 operation 的重复结果只更新它自己（后到的那份为准）。
                row[1] = outcome or row[1]
                row[2] = summary
        elif event.category == "turn_terminal":
            state = str(payload.get("terminalState") or "")
            if state:
                slot["terminal_state"] = state
            codes = payload.get("reasonCodes") or ()
            slot["reason_codes"] = tuple(
                str(entry.get("code") or "") for entry in codes if isinstance(entry, dict))

    turns = []
    for key in order:
        slot = buckets[key]
        # 公开形状仍是 (name, effect, summary) 三元组；第 4 列只在本函数内部用完即弃。
        tools = tuple((row[0], row[1], row[2]) for row in slot["tools"] if row[0])
        if not (slot["user_text"] or slot["assistant_text"] or tools
                or slot["terminal_state"]):
            continue
        turns.append(TranscriptTurn(
            turn_id=slot["turn_id"],
            user_text=slot["user_text"],
            assistant_text=slot["assistant_text"],
            reasoning=slot["reasoning"],
            tools=tools,
            terminal_state=slot["terminal_state"],
            reason_codes=slot["reason_codes"],
        ))
    return tuple(turns)


def _blocks_text(payload, kind: str) -> str:
    parts = []
    for block in payload.get("blocks") or ():
        if isinstance(block, dict) and block.get("kind") == kind:
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts)
