# -*- coding: utf-8 -*-
"""Harness 会话的**导航索引**与历史读回（R2 最后一段接线，Qt-free）。

两件事，都刻意不做第二份会话真相：

1. **索引**（`<config.dir>/harness/sessions.json`）：只记"有哪些 Harness 会话、显示名、
   最后活动时间、最后一次终态摘要、是不是关窗后仍在跑"。它**不含消息、不含事件、不含正文**
   —— 侧栏要的只是"能列出、能点开"，正文永远从投影读回来。
2. **读回**：`live_only` attach 的高水位只属于当前分支。跨分支或修订后的历史使用
   引擎的 lineage 游标，往前翻也不把旧证据送进当前回合的实时投影。用户正文通过
   `blob.read` 读回，导航发现走 `session.list`。
"""
from __future__ import annotations

import importlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

from ..harness_client.errors import HarnessProtocolError
from ..harness_client.history import (
    content_ref_digest,
    content_ref_preview,
    user_text_ref_digest,
)
from .namespace import ROLE_ASSISTANT, ROLE_USER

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
    branch_id: str = ""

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
             timeout: float = 5.0, fallback: bool = True, cancel=None, remember=True) -> tuple[HarnessSessionMeta, ...]:
    """**以 `session.list` 为发现来源**；本地 `sessions.json` 只提供显示名缓存。

    索引丢失、换进程重启、甚至从没登记过——只要 Harness 的 store 里还有事件，这里就能
    列出来（标题为空时侧栏显示 id）。调用失败（老版本/服务不可用）才退回缓存，并在
    日志里留一条。`fallback=False` 时无法验权要抛错，不能当作服务端查无此会话。
    """
    cached = {meta.session_id: meta for meta in list_sessions(config)}
    if assistant is None or not assistant.available():
        if fallback:
            return tuple(cached.values())
        from .harness_session import HarnessUnavailable

        reason = assistant.unavailable_reason() if assistant is not None else "执行引擎无法连接"
        raise HarnessUnavailable(reason or "执行引擎无法连接")
    try:
        client = assistant.client()
        options = {} if remember else {"max_pages": None, "cancel": cancel}
        summaries = client.list_all_sessions(
            backend_id=getattr(assistant, "backend_id", "") or None,
            page_limit=page_limit, timeout=timeout, **options)
    except Exception:  # noqa: BLE001 - 发现失败 = 退回缓存，不编造
        if not fallback:
            raise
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
            branch_id=getattr(row, "branch_id", ""),
        ))
        if remember and (known is None or known.terminal != row.terminal_state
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
_KEPT_LOCK = threading.Lock()  # Never queue a GUI registry check behind index disk I/O.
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
    replaced = None
    with _KEPT_LOCK:
        previous = _KEPT.get(key)
        if previous is not None and previous[0] is not assistant:
            replaced = previous[0]
        _KEPT[key] = (assistant, index_path(config))
        while len(_KEPT) > MAX_KEPT:
            oldest = next(iter(_KEPT))
            if oldest == key:
                break
            evicted.append(_KEPT.pop(oldest)[0])
    # 淘汰与替换都在锁外收口：`close()` 会等线程（stdio 还要等子进程），持锁做这件事
    # 等于让另一个线程的"接回"跟着一起卡在这里。
    if replaced is not None:
        log.info("同一会话重复登记关窗保留的接线：先关掉被覆盖的旧的一条（%s）", key)
        _close_quietly(replaced)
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
    with _KEPT_LOCK:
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

    归属先验、再占住：配置目录对不上的登记**只关闭取出的连接**，不能"弹掉就不管"——
    那条连接（以及它上面还在跑的一轮）会随之失去最后一个持有者。
    """
    key = str(session_id or "").strip()
    if not key:
        return Kept()
    mismatch = False
    with _KEPT_LOCK:
        entry = _KEPT.get(key)
        if entry is None:
            return Kept()
        assistant, path = entry
        _KEPT.pop(key, None)
        mismatch = path != index_path(config)
    if mismatch:
        log.info("关窗保留的接线不属于当前配置目录（不接回，关闭）：%s", key)
        _close_quietly(assistant)
        return Kept()
    if getattr(assistant, "_closed", False):
        return Kept()
    problem = _probe(assistant, timeout)
    if problem:
        log.warning("关窗保留的那条连接探不通（不接回，按新建走）：%s", problem)
        _close_quietly(assistant)
        return Kept(notice=DEAD_NOTICE)
    return Kept(assistant=assistant)


def has_kept(config, session_id: str) -> bool:
    """Check the registry without claiming, probing or closing a connection."""
    path = index_path(config)
    with _KEPT_LOCK:
        entry = _KEPT.get(session_id)
        return entry is not None and entry[1] == path


def drop_kept(session_id: str = "") -> None:
    """放掉登记（测试与收口用；空串 = 全放）。**不关**那些连接。"""
    with _KEPT_LOCK:
        if not session_id:
            _KEPT.clear()
            return
        _KEPT.pop(str(session_id).strip(), None)


def kept_ids() -> tuple:
    """此刻还挂着、没被接回的会话 id（诊断与测试读它；不探活、不改表）。"""
    with _KEPT_LOCK:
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
    reason_codes: tuple[dict, ...] = ()
    user_event: object = None
    assistant_event: object = None
    verification_status: str = ""
    delivery_body_empty: bool = False
    tool_durations: tuple[int | None, ...] = ()
    automatic_goal_number: int = 0

    def body_messages(self):
        if self.user_event is not None and self.user_text:
            yield ROLE_USER, self.user_text, self.user_event
        if self.assistant_event is not None and self.assistant_text:
            yield ROLE_ASSISTANT, self.assistant_text, self.assistant_event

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
# 为长事件留下余量。只解码本页内的用户正文。
RECENT_HISTORY_EVENTS = 200
# 显式翻页才恢复多轮正文：测试夹具每轮 4 条，64 条约 16 轮，限制串行 blob 请求量。
OLDER_HISTORY_EVENTS = 64

#: 历史读回这条链上**函数级** import 的模块（`_transcript_turns` 取
#: `goal_continue` / `harness_projection`，锚点窗口取 `harness_search`，
#: `_split_request` 取 `harness_context`）。它们不能提到模块顶层：`harness_search`
#: 反过来 import 本模块，顶层 import 会成环。所以由调用方在**起线程之前**（GUI 线程）
#: 调 :func:`prefetch_read_path` 把它们落地，worker 里只剩缓存命中。
READ_PATH_MODULES = (
    "pet.assistant.goal_continue",
    "pet.assistant.harness_context",
    "pet.assistant.harness_search",
    "pet.assistant.harness_projection",
)


def prefetch_read_path() -> None:
    """调用线程（GUI）：把读回路径的延迟 import 先落地，worker 只读 `sys.modules`。

    为什么要它：历史读回在 worker 上跑（`assistant-history-refresh` /
    `assistant-history-page`），而这条链上的 import 是函数级的。后台线程第一次载入
    一个模块要 `marshal` 它的 `.pyc`，与进程里另一根线程的 GC 撞车会报
    `0xC0000005`；import 锁修不了（崩的时候那条线程已经持锁）——机理见
    `heavy_imports.py` 的模块 docstring。预取放在 GUI 线程，worker 的 `import` 就只是
    一次字典命中（`tests/test_assistant_offthread_imports.py` 钉住这两件事）。

    失败只记：预热是旁路，真读到时该抛的还会抛。
    """
    for name in READ_PATH_MODULES:
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 - 预取失败留给真正的读回去报
            log.warning("历史读回没能预取 %s（真读到时再试）", name, exc_info=True)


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
    """`user_intent.payload` → `(正文, 来源)`；正文优先**用户原话**的 `userTextRef`。

    三种情况都要说清楚（不许拿标题冒充正文）：
    * `userTextRef.digest`（`userTextVersion == 1`）→ 那一份才是用户说的话，逐字读回，
      **不再切分**：`contentRef` 是整份请求内容（人设/记忆/历史摘录 + 本轮请求），
      按段头猜出来的"正文"会把提示词和摘要里的旧话一起当成这一轮的用户消息；
    * 没有 `userTextRef`（旧导入束、goal 自动续作）→ 沿用 `contentRef` +
      `【本轮请求】` 切分；没有引用 → 载荷里的 `text` → `contentRef.preview`；
    * 原话读不回来 → strict 照常抛；非 strict 警告后**退回 `contentRef` 读法**。
    """
    original = user_text_ref_digest(payload)
    if original and client is not None:
        try:
            return client.read_blob_text(original), "blob"
        except Exception:  # noqa: BLE001 - 非 strict 时退回 contentRef 读法
            if strict:
                raise
            log.warning("user_intent 原话读回失败（退回 contentRef 切分）", exc_info=True)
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
    history_revision: tuple[int, int] = (0, -1)
    lineage: bool = False
    next_before: int | None = None

    def is_current(self):
        projection_for = getattr(self.client, 'projection', None)
        return (getattr(self.client, 'failure', None) is None and
                (projection_for is None or
                 getattr(projection_for(self.identity), 'history_revision', (0, -1)) == self.history_revision))


def _recent_history_start(high, floor):
    return max(1, floor + 1, high - RECENT_HISTORY_EVENTS + 1)


def refresh_transcript(client, identity, floor, *, root=''):
    projection = client.projection(identity)
    revision = projection.history_revision
    high = projection.high_watermark
    first = _recent_history_start(high, floor)
    events = client.fetch_range(identity, first, high) if first <= high else ()
    if first > high:
        events = tuple(event for event in client.fetch(identity, first, limit_events=RECENT_HISTORY_EVENTS).events
                       if event.sequence >= first)
    turns = _transcript_turns(client, events, root=root)
    return TranscriptPage(events, turns, None, high, client, identity, revision)


class TranscriptAnchorUnavailable(LookupError):
    """锚点找不到或无法完整显示；异常文本可直接向用户说明。"""


def event_message_id(event) -> str:
    return str((getattr(event, "envelope", None) or {}).get("eventId") or "")


def prepare_history_retry(client, identity, key, anchor, ledgers):
    from . import harness_digest

    original = harness_digest.read_original(client, identity, key)
    if original is None:
        return None, None, "历史回合原话不可核对，不能安全重试。"
    unique = {ledger.path: ledger for ledger in ledgers if ledger is not None}
    candidates = [ledger.lookup_harness(anchor) for ledger in unique.values()]
    records = [record for record, _ in candidates if record is not None]
    if len(records) > 1 or (not records and any(not proven for _, proven in candidates)):
        return None, None, "附件账本缺少可核对的回合归属，不能安全重试。"
    if not records or not (records[0].refs or records[0].harness_empty):
        return None, None, "原回合的附件状态不明确，不能安全重试。"
    return original, records[0], ""


def _uses_lineage(identity, revision):
    from .harness_session import BRANCH_DEFAULT

    return (getattr(identity, 'branch_id', BRANCH_DEFAULT) != BRANCH_DEFAULT
            or revision[0] > 0 or revision[1] > 0)


_MAX_LINEAGE_DEPTH = 64  # pet-store branch::MAX_LINEAGE_DEPTH


def _lineage_anchor(config, identity, message_id, high):
    """Translate the search window using only fork cuts. The RPC decides visibility."""
    from . import harness_search

    branch = identity.branch_id
    cuts = {branch: high}
    with harness_search._read(harness_search._database(config)) as db:
        target = db.execute(
            'SELECT branch_id, sequence FROM visible_history_events WHERE session_id=? AND event_id=?',
            (identity.session_id, message_id)).fetchone()
        if not target:
            raise TranscriptAnchorUnavailable('这条消息已不在当前会话历史中')
        for _ in range(_MAX_LINEAGE_DEPTH):
            row = db.execute(
                "SELECT branch_id, json_extract(envelope,'$.payload.forkedAtSequence') FROM events "
                "WHERE session_id=? AND category='branch' AND published_at IS NOT NULL "
                "AND json_extract(envelope,'$.payload.branchId')=? LIMIT 1",
                (identity.session_id, branch)).fetchone()
            if not row:
                break
            branch, cut = row
            cuts[branch] = cut
        else:
            raise HarnessProtocolError('history lineage too deep')
    owner, sequence = target
    if sequence > cuts.get(owner, 0):
        raise TranscriptAnchorUnavailable('这条消息已不在当前会话历史中')
    offset = 0
    for parent, cut in reversed(cuts.items()):
        if parent == owner:
            break
        offset += cut
    # Leave space after an inherited hit for messages on the child branch.
    _, last = harness_search.anchor_window(config, replace(identity, branch_id=owner), message_id,
                                           sum(cuts.values()) - offset, RECENT_HISTORY_EVENTS)
    return last + offset + 1


def _lineage_window(client, identity, message_id, config, high, timeout):
    before = _lineage_anchor(config, identity, message_id, high) if message_id else None
    limit = max(RECENT_HISTORY_EVENTS, OLDER_HISTORY_EVENTS) if message_id else RECENT_HISTORY_EVENTS
    events, cursor, revision = client.canonical_history_page(
        identity, before, limit_events=limit, timeout=timeout)
    # A frame can end before the requested window. Complete an anchored window only
    # within its original event budget, and never splice two visibility revisions.
    while message_id and cursor is not None and len(events) < limit:
        earlier, cursor, current = client.canonical_history_page(
            identity, cursor, limit_events=limit - len(events), timeout=timeout)
        if current != revision or not earlier:
            raise HarnessProtocolError('history changed while reading the anchored window')
        events = earlier + events
    return events, cursor, revision


def open_transcript(assistant, session_id, *, timeout: float = 30.0,
                    message_id: str = "") -> TranscriptPage:
    turn = assistant.attach_turn(
        session_id, timeout=timeout, recent_events=RECENT_HISTORY_EVENTS)
    canonical = turn.canonical()
    revision = getattr(canonical, "history_revision", (0, -1))
    _, floor = revision
    high = canonical.high_watermark
    lineage = turn.client is not None and _uses_lineage(turn.identity, revision)
    cursor = None
    if lineage:
        events, cursor, revision = _lineage_window(
            turn.client, turn.identity, message_id, assistant.config, high, timeout)
    elif turn.client is None:
        # 离线历史：这一轮**没有可 fetch 的连接**（引擎关了、或只读回放）。这时能给你看的
        # 就是投影已经握着的最近事件——不假装能取更早，也不因为没有 client 把整条只读
        # 历史打不开（修前这里直接 `turn.client.fetch_range` → AttributeError）。
        recent = getattr(canonical, "recent_events", None)
        events = tuple(event for event in (recent(RECENT_HISTORY_EVENTS) if callable(recent) else ())
                       if getattr(event, "sequence", 0) > floor)
    else:
        if message_id:
            from .harness_search import anchor_window

            first, last = anchor_window(assistant.config, turn.identity, message_id,
                                        high, RECENT_HISTORY_EVENTS)
        else:
            first, last = _recent_history_start(high, floor), high
        events = turn.client.fetch_range(turn.identity, first, last, timeout=timeout) if first <= last else ()
        events = tuple(event for event in events if event.sequence > floor)
    turns = _transcript_turns(turn.client, events, root=getattr(assistant, "root", ""))
    if message_id and not any(event_message_id(event) == message_id
                              for item in turns for _, _, event in item.body_messages()):
        raise TranscriptAnchorUnavailable("这条消息已不在当前会话历史中")
    if turns and turns[-1].user_text and not any(
        meta.title and meta.title != session_id for meta in list_sessions(assistant.config)
        if meta.session_id == session_id
    ):
        note_discovered(assistant.config, session_id, title=turns[-1].user_text)
    return TranscriptPage(events, turns, turn.view(), high,
                          turn.client, turn.identity, revision, lineage, cursor)


def older_transcript(client, identity, visible: tuple, *, root="") -> tuple:
    revision = client.projection(identity).history_revision
    if _uses_lineage(identity, revision):
        page = older_lineage_page(client, identity, visible, visible[0].sequence, root=root)
        return page.events, page.turns
    last = visible[0].sequence - 1
    first = max(1, last - OLDER_HISTORY_EVENTS + 1)
    events = client.fetch_range(identity, first, last)
    if events and events[-1].sequence != last:
        raise HarnessProtocolError("older history did not reach the displayed page")
    return events, _older_turns(client, events, visible, root)


def older_lineage_page(client, identity, visible, before, *, root=""):
    events, cursor, lease = canonical_event_page(client, identity, before)
    turns = _older_turns(client, events, visible, root)
    return TranscriptPage(events, turns, None, lease.high_watermark, client, identity,
                          lease.history_revision, True, cursor)


def _older_turns(client, events, visible, root):
    if not events:
        return ()
    boundary_turn = visible[0].identity.turn_id
    if boundary_turn and events[-1].identity.turn_id == boundary_turn:
        # A page boundary can split a turn. Re-fold only the adjoining displayed turn.
        end = next((i for i, event in enumerate(visible)
                    if event.identity.turn_id != boundary_turn), len(visible))
        joined = events + visible[:end]
    else:
        joined = events
    return _transcript_turns(client, joined, strict=True, root=root)


def canonical_event_page(client, identity, before=None, *, timeout=10.0):
    """Records use lineage positions; never seed those into the live projection."""
    events, cursor, revision = client.canonical_history_page(
        identity, before, limit_events=RECENT_HISTORY_EVENTS if before is None else OLDER_HISTORY_EVENTS,
        timeout=timeout)
    lease = TranscriptPage((), (), None, events[-1].sequence if events else 0, client, identity, revision)
    return events, cursor, lease


def _transcript_turns(client, events, *, strict=False, root="") -> tuple:
    from .goal_continue import automatic_submission_number, recorded_automatic_turns
    from .harness_projection import (
        CATEGORY_DELIVERY, CATEGORY_VERIFICATION, TERMINAL_BUDGET, VERIFICATION_VERIFIED,
        delivery_has_empty_body, terminal_independently_verified,
    )

    candidates = [(event, automatic_submission_number(event.payload.get("submissionId")))
                  for event in events if event.category == "user_intent" and isinstance(event.payload, dict)]
    tagged = [(event.identity.turn_id, event_message_id(event), event.payload["submissionId"])
              for event, number in candidates if number]
    admitted = recorded_automatic_turns(root, tagged) if tagged else set()
    automatic = {event_message_id(event): number for event, number in candidates
                 if number and event.identity.turn_id in admitted}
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
            if "user_event" not in slot:
                number = automatic.get(event_message_id(event), 0)
                slot["automatic_goal_number"] = number
                if not number:
                    slot["user_text"], _source = _user_text(client, payload, strict=strict)
                slot["user_event"] = event
        elif event.category == "model_message":
            text = _blocks_text(payload, "text")
            thinking = _blocks_text(payload, "reasoning_text")
            if text:
                slot["assistant_text"] = text
                slot["assistant_event"] = event
            if thinking:
                slot["reasoning"] = thinking
        elif event.category == "tool_call":
            operation_id = str(payload.get("operationId") or "")
            if operation_id:
                # 调用与结果只按 operationId 配对，不猜第一个空行。
                row = [str(payload.get("toolName") or ""),
                       str(payload.get("effectClass") or ""), "", None]
                slot.setdefault("tool_by_op", {})[operation_id] = row
                slot["tools"].append(row)
                # 结果先到、调用后到（页边界/重投都可能）：把等待中的那份补上。
                pending = slot.setdefault("tool_result_pending", {})
                if operation_id in pending:
                    outcome, summary, duration = pending.pop(operation_id)
                    row[1] = outcome or row[1]
                    row[2:] = [summary, duration]
        elif event.category == "tool_result":
            operation_id = str(payload.get("operationId") or "")
            outcome = str(payload.get("outcome") or "")
            summary = str(payload.get("summary") or "")
            duration = payload.get("durationMs")
            if type(duration) is not int or duration < 0:
                duration = None
            row = slot.setdefault("tool_by_op", {}).get(operation_id)
            if row is None:
                # 这一页里没有那条调用：**宁可空着，也不许挪给别的行**。同 turn 之后
                # 才出现的调用会从 `tool_result_pending` 里把它取走。
                slot.setdefault("tool_result_pending", {})[operation_id] = (outcome, summary, duration)
            else:
                # 同一个 operation 的重复结果只更新它自己（后到的那份为准）。
                row[1] = outcome or row[1]
                row[2:] = [summary, duration]
        elif event.category == CATEGORY_DELIVERY:
            slot.setdefault("delivery_events", []).append(event)
        elif event.category == CATEGORY_VERIFICATION:
            slot.setdefault("verification_events", []).append(event)
        elif event.category == "turn_terminal":
            slot["terminal_event"] = event
            state = str(payload.get("terminalState") or "")
            if state:
                slot["terminal_state"] = state
            codes = payload.get("reasonCodes") or ()
            slot["reason_codes"] = tuple(dict(entry) for entry in codes if isinstance(entry, dict))

    turns = []
    for key in order:
        slot = buckets[key]
        # 对话公开三元组不变；记录页从独立字段读取可选耗时。
        tools = tuple((row[0], row[1], row[2]) for row in slot["tools"] if row[0])
        if not (slot["user_text"] or slot.get("automatic_goal_number") or slot["assistant_text"] or tools
                or slot["terminal_state"]):
            continue
        terminal_event = slot.get("terminal_event")
        verified = terminal_event is not None and terminal_independently_verified(
            slot.get("verification_events", ()), key, terminal_event.sequence,
            terminal_event.payload.get("verificationId"),
        )
        turns.append(TranscriptTurn(
            turn_id=slot["turn_id"],
            user_text=slot["user_text"],
            automatic_goal_number=slot.get("automatic_goal_number", 0),
            assistant_text=slot["assistant_text"],
            reasoning=slot["reasoning"],
            tools=tools,
            tool_durations=tuple(row[3] for row in slot["tools"] if row[0]),
            terminal_state=slot["terminal_state"],
            reason_codes=slot["reason_codes"],
            user_event=slot.get("user_event"),
            assistant_event=slot.get("assistant_event"),
            verification_status=VERIFICATION_VERIFIED if verified else "",
            delivery_body_empty=(slot["terminal_state"] == TERMINAL_BUDGET
                                 and terminal_event is not None
                                 and delivery_has_empty_body(
                                     slot.get("delivery_events", ()), key, terminal_event.sequence)),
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
