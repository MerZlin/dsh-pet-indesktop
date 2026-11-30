# -*- coding: utf-8 -*-
"""消息撤回（R2a）：把**一条已经发出去的用户消息**拿回输入框，可改可再发。

## 一件事，三步，一条真相

服务端的 `turn.recall` 一次做完三步（R1B 契约）：

1. 核对身份与所有权（在任何停止/写入之前）；
2. 运行中的回合先走既有 `turn.cancel` 入口停下，再等**真实** `executionQuiescent`；
   窗口内证不出来 ⇒ `status="not_quiescent"`，**一条记录都不写**；
3. 追加一条 `branch` 记录（append-only，旧记录不删），把新分支、切点与锚点返回。

所以本模块**不自己拼** cancel + 分支切换（拼得出来的客户端就能在一条执行还没死的分支上
fork），只负责产品这一侧的四件事：

* **正文**：锚点带的 `contentDigest` → `blob.read` 取回**原文**（不是"我以为的正文"）；
  digest 为空时退回锚点记录自己的 payload；
* **附件**：按**原回合**的附件账（`attachment_store`）逐条核对身份/指纹/所有权，
  核得上的重挂托盘，核不上的**保留文字并逐项说明**；
* **草稿**：正文交给输入区并落成本会话草稿（R0 那本账），关窗/换会话/重启都还在；
  光标优先用 R0 存过的那一个，没有记录就落在句尾（不假装记得）；
* **事实**：文件改动不自动回滚（消息撤回不是文件 `/undo`）、steering 已被消费就照实说、
  冲突/未知副作用沿用既有规则——这些都作为**结果字段**交给调用方，不在这里说半句假话。

## 分支归属

成功后新分支成为**当前会话的分支**：写进 `recall-branches.json`（每会话一条，原子替换），
`harness_session.identity()` 读它，于是"下一轮提问""重新打开这条会话"都在新分支上。
旧分支一条记录都不删——审计面在 store 里，这里只换"往哪儿接着写"。

## 边界（写明，不假装）

* 旧引擎（`assistant_harness_engine=off`）没有这条路：**R2b** 才做，这里直接答"旧引擎还不支持"。
* 目标不在当前会话/身份不对 ⇒ 归不回来（"跨会话不归回当前输入"）。
* 锚点被保留窗口扫掉 ⇒ 服务端答 `anchor_unrecoverable`，这里如实转述，不清输入区。
* 迟到终态：新分支是**另一个 (session, branch)**，投影按这两维分桶，旧分支的迟到事件进不了
  新分支的投影；本模块另把"上一次撤回成功"的会话/分支记下来，供接线层丢弃迟到视图。
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from . import session_branches as branch_mod

log = logging.getLogger(__name__)

#: 分支登记表（每会话一条"现在往哪儿接着写"）：`<配置目录>/assistant/recall-branches.json`。
BRANCHES_FILE = "recall-branches.json"
#: 登记表保留多少条会话（老的按最后写入时间淘汰）。
MAX_BRANCH_ENTRIES = 64

STATUS_OK = "restored"
#: 撤回**已经成立**（服务端 fork 了、原文与附件也回来了），但**分支登记没写进盘**：
#: 本进程内已经切到新分支（内存先登记），重启后那条记录会缺——所以不许报"完全成功"，
#: 要如实说"分支记录未保存"并给重试路径。服务端的 fork 不可回滚，这里也不假装能撤。
STATUS_RESTORED_UNSAVED = "restored_unsaved"
STATUS_BUSY = "busy"
STATUS_REFUSED = "refused"
STATUS_UNSUPPORTED = "unsupported"
STATUS_NOT_FOUND = "not_found"
STATUS_FOREIGN = "foreign"
STATUS_FAILED = "failed"


@dataclass
class RecallOutcome:
    """一次撤回的产品侧结论。**成功与失败互斥**，失败时正文一个字都不动。"""

    status: str
    turn_id: str = ""
    text: str = ""
    cursor: int = 0
    #: 挂回托盘的附件路径（核得上的那些）。
    attachments: tuple = ()
    #: 核不上/挂不回的附件，逐项人话。
    missing: tuple = ()
    branch_id: str = ""
    #: 给用户看的**独立事实**：文件改动没回滚 / steering 已被消费 / 未知副作用。
    facts: tuple = ()
    #: 拒答或失败的原因（人话，空串 = 没有）。
    reason: str = ""
    #: 分支登记落在哪里：``saved``（已写盘）/ ``memory_only``（只有本进程知道）/
    #: ``absent``（没有记录，= 默认分支）。
    branch_record: str = "absent"

    @property
    def ok(self) -> bool:
        """**完全成功**只有一种：撤回成立 **且** 分支记录已落盘。"""
        return self.status == STATUS_OK

    @property
    def restored(self) -> bool:
        """原文与附件是否已经回到输入区（`restored_unsaved` 也算）。"""
        return self.status in (STATUS_OK, STATUS_RESTORED_UNSAVED)


# ---------------------------------------------------------------- 分支登记表
def _branches_path(config) -> Path | None:
    """→ 登记表路径。没有可用配置目录时 ``None``（撤回本身不受影响）。"""
    try:
        from . import turn_journal

        root = turn_journal._assistant_root(config)  # noqa: SLF001 - 同目录既有私有助手根
    except Exception:  # noqa: BLE001 - 读不到目录就没有登记表，不阻断撤回
        return None
    if root is None:
        return None
    return Path(root) / BRANCHES_FILE


def _read_branches(config) -> dict:
    path = _branches_path(config)
    if path is None:
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _branch_key(session_id) -> str:
    """登记表用**线上会话 id** 做键：`identity()` 收到的可能是产品 id 也可能是线上 id，
    两者经 `session_token()` 归一成同一个（否则"撤回过的会话"在两条调用路径上对不上）。"""
    from .harness_session import session_token

    return session_token(session_id)


#: 本进程已经切过去的那些会话（**先登记内存再写盘**）。
#:
#: 为什么必须有这一层：`turn.recall` 已经在服务端 fork 了（**不可回滚**）。如果登记表写盘
#: 失败、而 `current_branch()` 只读盘，那么这一进程的下一轮就会**继续写在旧分支**上——用户
#: 以为撤回了，实际又发进了那条旧历史。内存先赢：写盘失败也不许回到旧分支。
_MEMORY_BRANCHES: dict[str, str] = {}
#: 只在本进程知道、还没写进盘的那些（键 = 归一后的会话 id）。
_UNSAVED: set[str] = set()


def reset_memory() -> None:
    """测试用：模拟"重启"（内存与待写盘队列一起丢；盘上的才留得下）。"""
    _MEMORY_BRANCHES.clear()
    _UNSAVED.clear()


def branch_record_state(config, session_id) -> str:
    """这条会话的分支记录在哪：``saved`` / ``memory_only`` / ``absent``。"""
    key = _branch_key(session_id)
    entry = _read_branches(config).get(key)
    if isinstance(entry, Mapping) and str(entry.get("branchId") or ""):
        return "saved"
    return "memory_only" if _MEMORY_BRANCHES.get(key) else "absent"


def current_branch(config, session_id) -> str:
    """这条会话**现在接着往哪儿写**（新分支）；没撤回过就是空串（= 默认分支）。

    **内存优先**：写盘失败时进程内已经切过去了，绝不回到旧分支（见 `_MEMORY_BRANCHES`）。
    """
    key = _branch_key(session_id)
    remembered = _MEMORY_BRANCHES.get(key)
    if remembered:
        return remembered
    entry = _read_branches(config).get(key)
    if isinstance(entry, Mapping):
        return str(entry.get("branchId") or "")
    return ""


def _write_table(path: Path, table: dict) -> bool:
    """登记表的原子写（临时文件 + `os.replace`）；失败返回 False，不抛。"""
    body = json.dumps(table, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(body, encoding="utf-8")
        temporary.replace(path)
    except OSError:
        log.warning("撤回分支登记写不进去（本进程内仍用新分支；重启前请重试）", exc_info=True)
        return False
    return True


def remember_branch(config, session_id, branch_id) -> bool:
    """把新分支记成这条会话的当前分支：**先内存、再原子写盘**。

    返回值是"**落盘**成功了吗"，不是"切过去了吗"——切过去在函数返回之前就已经成立
    （`_MEMORY_BRANCHES` 先写）。调用方据此决定能不能报"完全成功"。
    """
    path = _branches_path(config)
    session = _branch_key(session_id)
    branch = str(branch_id or "")
    if not session or not branch:
        return False
    # 内存先赢：服务端的 fork 已经发生（不可回滚），回到旧分支会把用户的下一句话写错地方。
    _MEMORY_BRANCHES[session] = branch
    if path is None:
        _UNSAVED.add(session)
        return False
    table = _read_branches(config)
    table[session] = {"branchId": branch, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                              time.gmtime())}
    if len(table) > MAX_BRANCH_ENTRIES:
        ordered = sorted(table.items(),
                         key=lambda kv: str((kv[1] or {}).get("at") or ""), reverse=True)
        table = dict(ordered[:MAX_BRANCH_ENTRIES])
    if not _write_table(path, table):
        _UNSAVED.add(session)
        return False
    _UNSAVED.discard(session)
    return True


def flush_pending(config) -> int:
    """把"只在内存里"的分支记录补写进盘（下一次撤回 / 打开会话时顺手重试）。

    返回这次补写成功了几条。写不进去就原样留着——**绝不**因此把内存里的新分支丢掉。
    """
    if not _UNSAVED:
        return 0
    path = _branches_path(config)
    if path is None:
        return 0
    table = _read_branches(config)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for session in list(_UNSAVED):
        branch = _MEMORY_BRANCHES.get(session)
        if not branch:
            _UNSAVED.discard(session)
            continue
        table[session] = {"branchId": branch, "at": stamp}
    if not _write_table(path, table):
        return 0
    written = len(_UNSAVED)
    _UNSAVED.clear()
    return written


# ---------------------------------------------------------------- 单飞
#: 正在撤回的 `(会话, 回合)`：重复点击不许开第二条路（服务端幂等，但客户端不该发两次）。
_IN_FLIGHT: set = set()


def reset_in_flight() -> None:
    """测试用：清空单飞表。"""
    _IN_FLIGHT.clear()


# ---------------------------------------------------------------- 锚点
@dataclass(frozen=True)
class Intent:
    """一条用户消息的撤回身份：``turn:…`` + 它自己的锚点事件 + 用户原话。

    用户面（`recall_action`）拿它把"屏上这一格用户气泡"绑到**那一轮**上：只有正文逐字
    相同、序号也对得上时才敢绑；对不上就不给入口（绝不猜一条去撤别人的轮）。
    """

    turn_id: str = ""
    event_id: str = ""
    text: str = ""


def intent_text(payload) -> str:
    """一条 `user_intent` 能拿到的正文证据（**可能是截断的**，见下）。

    真实载荷的正文在 `contentRef` 里（`pet-store/blob.rs`）：

    * 内容 ≤ 512 字节才有 `preview`，而且 `preview` 是 `chars().take(200)`；
    * 更大的消息**没有 preview**，正文只在 blob 里。

    所以这里拿到的可能是：完整正文（≤200 字）、200 字前缀（截断）、或者空串（长消息）。
    撤回入口按这个区别决定"能不能核验"，见 `recall_action`。
    """
    text = _text_from_payload(payload)
    if text:
        return text
    reference = payload.get("contentRef") if isinstance(payload, Mapping) else None
    if isinstance(reference, Mapping):
        return str(reference.get("preview") or "")
    return ""


def intents(events) -> tuple:
    """按事件顺序列出这份投影里**每条用户消息**的身份（同一回合只取第一条）。

    **插话不是用户消息**：`steering` 也记成 `user_intent`（`intentKind=steering`，
    pet-context 的既有写法），它既不该有撤回入口，也不许占掉 canonical 顺序里的位置
    （复审 P1-2）。老载荷没有 `intentKind` 时按用户消息处理（零迁移）。
    """
    out: list[Intent] = []
    seen: set[str] = set()
    for event in events or ():
        if str(getattr(event, "category", "") or "") != "user_intent":
            continue
        identity = getattr(event, "identity", None)
        turn_id = str(getattr(identity, "turn_id", "") or "")
        event_id = str(getattr(event, "event_id", "") or "")
        if not turn_id or not event_id or turn_id in seen:
            continue
        payload = getattr(event, "payload", None)
        kind = str(payload.get("intentKind") or "") if isinstance(payload, Mapping) else ""
        if kind and kind != "user_message":
            continue
        seen.add(turn_id)
        out.append(Intent(turn_id=turn_id, event_id=event_id,
                          text=intent_text(payload)))
    return tuple(out)


def anchor_event(events, turn_id) -> dict | None:
    """在这一轮的事件里找**那条用户消息**（`user_intent`）：返回 ``{eventId, sequence, payload}``。

    只认这一轮自己的 `user_intent`（同一轮可能还有补充插话的记录，那是 steering，不是这条
    消息的锚点）。找不到就是找不到——不拿别的回合的记录顶替。
    """
    for event in events or ():
        if str(getattr(event, "category", "") or "") != "user_intent":
            continue
        identity = getattr(event, "identity", None)
        if str(getattr(identity, "turn_id", "") or "") != str(turn_id or ""):
            continue
        payload = getattr(event, "payload", None)
        return {
            "eventId": str(getattr(event, "event_id", "") or ""),
            "sequence": int(getattr(event, "sequence", 0) or 0),
            "payload": payload if isinstance(payload, Mapping) else {},
        }
    return None


def _text_from_payload(payload) -> str:
    """锚点记录自己的正文（`contentDigest` 为空时的退路）。"""
    if not isinstance(payload, Mapping):
        return ""
    preview = payload.get("preview")
    if isinstance(preview, str) and preview.strip():
        return preview
    for key in ("content", "text"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    return ""


# ---------------------------------------------------------------- 撤回
def recall_message(lane_or_panel, *, turn_id, anchor_event_id: str = "",
                   session_id: str = "", branch_id: str = "") -> RecallOutcome:
    """把一条用户消息撤回成可编辑草稿（Harness 引擎）。

    ``lane_or_panel`` 是 `HarnessLane`（或能给出 `panel` / 当前会话的任何东西）。
    ``anchor_event_id`` 空着就自己在这一轮的事件里找那条 `user_intent`；
    ``session_id`` / ``branch_id`` 空着就用面板当前的会话与分支——**历史分页**里读回来的
    那一轮要把**那一页**的身份带进来（可能是更早的分支），不然撤回会作用到别的分支上。
    """
    wiring = _wiring(lane_or_panel, session_id=session_id, branch_id=branch_id)
    if wiring is None:
        return RecallOutcome(STATUS_UNSUPPORTED,
                             turn_id=str(turn_id or ""),
                             reason="旧引擎还不支持消息撤回（R2b）；这一版只在执行引擎下可用")
    panel, assistant, client, identity, session_id = wiring
    turn = str(turn_id or "").strip()
    if not turn:
        return RecallOutcome(STATUS_NOT_FOUND, reason="没有指定要撤回哪一条")
    key = (session_id, turn)
    if key in _IN_FLIGHT:
        return RecallOutcome(STATUS_BUSY, turn_id=turn,
                             reason="这一条正在撤回，等它出结果")
    _IN_FLIGHT.add(key)
    flush_pending(getattr(panel, "config", None))     # 上一次没写进盘的，趁这次补上
    try:
        return _recall(panel, assistant, client, identity, session_id, turn,
                       anchor_event_id=str(anchor_event_id or ""))
    except Exception as exc:  # noqa: BLE001 - 撤回失败必须如实说，不许吞
        log.warning("撤回失败（输入区未改动）", exc_info=True)
        return RecallOutcome(STATUS_FAILED, turn_id=turn,
                             reason=f"撤回没有完成：{exc}；输入区没有改动")
    finally:
        _IN_FLIGHT.discard(key)


# ---------------------------------------------------------------- 旧引擎（B4）
#: 运行中撤回时"等真实终态"的有界窗口（秒）。**到点还没静止就不 fork**。
STOP_WINDOW_S = 5.0
#: 等待期间让出事件循环的间隔（秒）。它只决定"多久看一次"，不参与判定。
POLL_S = 0.02


def turn_is_quiescent(panel) -> bool:
    """这一窗此刻**真的静止**了吗（旧引擎的终态判据，全部读既有事实）。

    五条都要成立：没有在飞的生成请求（`_active_request_id`）、不忙（`_busy`）、
    写盘/交付屏障已收口（`_delivery_barriers` 空）、附件取材跑完了（`_prepare_job`
    为 None）、服务端没有活着的 worker。任何一条读不到都按**没静止**处理
    （fail-closed）：把"看不见"当成"停下了"，就会在一条还活着的回合上开分支。
    """
    if getattr(panel, "_active_request_id", None) is not None:
        return False
    if getattr(panel, "_busy", False):
        return False
    if getattr(panel, "_delivery_barriers", None):
        return False
    if getattr(panel, "_prepare_job", None) is not None:
        return False
    workers = getattr(getattr(panel, "service", None), "has_running_workers", None)
    if callable(workers):
        try:
            if workers():
                return False
        except Exception:  # noqa: BLE001 - 读不到就按没静止（见 docstring）
            log.info("撤回：worker 存活状态读不到（按未静止处理）", exc_info=True)
            return False
    return True


def _event_pump():
    """→ 一个"让排队信号跑一轮"的调用（没有 QApplication 时是空转）。

    为什么必须转事件循环：停止之后到达的终态是**排队信号**（`finished` / `stopped` /
    交付屏障的轮询都是），纯 `sleep` 等多久都等不到它——那样判出来的"没静止"是假的。
    """
    try:
        from PySide6.QtCore import QCoreApplication
    except Exception:  # noqa: BLE001 - 没有 Qt 的宿主（headless 测试）= 空转
        return lambda: None

    def _pump() -> None:
        application = QCoreApplication.instance()
        if application is not None:
            application.processEvents()

    return _pump


def _wait_quiescent(probe, window_s) -> bool:
    """有界等待 `probe()` 成真；窗口是**墙钟**，不是次数。"""
    deadline = time.monotonic() + max(0.0, float(window_s))
    pump = _event_pump()
    while True:
        if probe():
            return True
        if time.monotonic() >= deadline:
            return False
        pump()
        time.sleep(POLL_S)


def _panel_session_id(panel) -> str:
    getter = getattr(panel, "_current_session_id", None)
    if not callable(getter):
        return ""
    try:
        return str(getter() or "")
    except Exception:  # noqa: BLE001 - 取不到就是没有当前会话
        return ""


def _last_user_message_id(messages) -> str:
    for message in reversed(list(messages or ())):
        if str(getattr(message, "role", "")) != "user":
            continue
        token = str(getattr(message, "message_id", "") or "")
        if token:
            return token
    return ""


def _rewind_facts(config, session_id, turn) -> tuple:
    """这一轮改过文件就**照实说**，绝不自动回滚（消息撤回不是文件 `/undo`）。"""
    try:
        from . import turn_rewind

        changes = turn_rewind.list_changes(config, session_id, turn)
    except Exception:  # noqa: BLE001 - 读不到就说读不到（不猜"没改过"）
        log.info("撤回：rewind 账本读不到（无法确认文件改动）", exc_info=True)
        return ()
    if not changes:
        return ()
    return (f"这一轮改过 {len(changes)} 个文件：消息撤回**不会**回滚它们；"
            "要还原请用文件撤销（/undo），那是另一件事",)


def recall_old_engine(panel, *, turn_id="", wait=None,
                      window_s=STOP_WINDOW_S) -> RecallOutcome:
    """把一条用户消息撤回成可编辑草稿（**旧引擎**，进程内 provider）。

    一次调用做完五步：

    1. 定位：``turn_id`` 省略时取当前分支上最后一条用户消息；不在**当前分支的可见面**
       上（别的会话 / 别的分支）⇒ ``FOREIGN``，一条记录都不写；
    2. 停：只有这一轮还在跑时才走既有的 ``panel.stop_message()``；
    3. **有界等真实终态**（``turn_is_quiescent``）：窗口内证不出来 ⇒ ``REFUSED``，
       **零 fork**——绝不在一条还活着的回合上开分支；
    4. 静止之后 ``fork_session()``（切点在当前可见面上数），活动分支就是它；
    5. 复用 R2a 的归还路径：正文 → 附件按原回合账核对后重挂 → 光标 → 落成本会话草稿。
       文件改动**不**自动回滚，只作为事实返回。

    ``wait`` 是等待实现（测试注入），默认 :func:`_wait_quiescent`（转事件循环 + 墙钟窗）。
    重复点击单飞（同一 ``(会话, 回合)`` 返回 ``BUSY``）。
    """
    config = getattr(panel, "config", None)
    session = getattr(panel, "session", None)
    if config is None or session is None:
        return RecallOutcome(STATUS_UNSUPPORTED, turn_id=str(turn_id or ""),
                             reason="这个窗口没有助手会话，撤不回任何东西")
    from .harness_session import ENGINE_OFF, engine_mode

    if engine_mode(config) != ENGINE_OFF:
        return RecallOutcome(
            STATUS_UNSUPPORTED, turn_id=str(turn_id or ""),
            reason="这一轮跑在 Harness 引擎上：用 recall_message(...)（revert 由服务端一步做完）")
    from . import session as session_view

    session_view.flush_branch_records()      # 上一次没写进盘的，趁这次补上
    session_id = _panel_session_id(panel)
    if not session_id:
        return RecallOutcome(STATUS_NOT_FOUND, reason="没有当前会话，撤不回任何东西")
    visible = session_view.visible_messages(config, session)
    turn = str(turn_id or "").strip() or _last_user_message_id(visible)
    index = next((position for position, message in enumerate(visible)
                  if str(getattr(message, "message_id", "")) == turn), None)
    if not turn or index is None:
        return RecallOutcome(STATUS_FOREIGN, turn_id=turn,
                             reason="这条消息不在当前会话的当前分支上：跨会话不归回当前输入")
    if str(getattr(visible[index], "role", "")) != "user":
        # 能撤回的只有**用户发出去的那一条**：把模型的话拿回输入框等于替它重说一遍。
        return RecallOutcome(STATUS_FOREIGN, turn_id=turn,
                             reason="只能撤回自己发出去的那一条（助手回答不能被拿回输入框）")
    key = (session_id, turn)
    if key in _IN_FLIGHT:
        return RecallOutcome(STATUS_BUSY, turn_id=turn,
                             reason="这一条正在撤回，等它出结果")
    _IN_FLIGHT.add(key)
    try:
        return _recall_old_engine(panel, config, session, session_id, visible, turn, index,
                                  wait=wait, window_s=window_s)
    except Exception as exc:  # noqa: BLE001 - 撤回失败必须如实说，不许吞
        log.warning("旧引擎撤回失败（输入区未改动）", exc_info=True)
        return RecallOutcome(STATUS_FAILED, turn_id=turn,
                             reason=f"撤回没有完成：{exc}；输入区没有改动")
    finally:
        _IN_FLIGHT.discard(key)


def _recall_old_engine(panel, config, session, session_id, visible, turn, index, *,
                       wait, window_s) -> RecallOutcome:
    from . import session as session_view

    facts: list = []
    if not turn_is_quiescent(panel):
        stopper = getattr(panel, "stop_message", None)
        if not callable(stopper):
            return RecallOutcome(STATUS_REFUSED, turn_id=turn,
                                 reason="这个窗口没有停止入口，撤不回（先自己停下这一轮再试）")
        stopper()
        started = time.monotonic()
        settled = bool((wait or _wait_quiescent)(lambda: turn_is_quiescent(panel), window_s))
        waited_ms = int((time.monotonic() - started) * 1000)
        if not settled:
            # 未静止 ⇒ **零 fork**：旧历史一个字都没动，用户等它结束后再试一次。
            return RecallOutcome(
                STATUS_REFUSED, turn_id=turn,
                reason=(f"这一轮还没被证明停下来（等了 {waited_ms} ms），所以没有撤回："
                        "等它结束后再试一次"),
                facts=("已经请求停止，但没等到真实终态，所以一条分支记录都没写",))
        facts.append(f"这一轮先被停下了（等了 {waited_ms} ms 等到真实终态）")

    path = session_view.session_path(config, session_id)
    branch, _added = branch_mod.fork_session(
        path, session_id, index, flat_length=len(getattr(session, "messages", ()) or ()))
    # 落盘了吗：三态判据（**内存先赢**，所以活动分支此刻一定已经是它）。写盘失败仍在
    # 本进程内切过去了，因此不许报"完全成功"，但也不许说"还会用旧分支"——那才是不成立的。
    record_state = branch_mod.branch_record_state(path)
    record_saved = record_state == "saved"
    redraw = getattr(panel, "_load_session", None)
    if callable(redraw):
        redraw()                      # 按盘上的 canonical 历史重画：撤回那条立刻下屏
    text = str(getattr(visible[index], "content", "") or "")
    if not text.strip():
        facts.append("这一条没有正文（只带了附件）：正文位置留空，附件照规则核对")
    kept, missing = _attachment_plan(panel, None, session_id, turn)
    cursor = _cursor_for(panel, session_id, text)
    _fill_composer(panel, text, cursor, kept, missing)
    facts.extend(_rewind_facts(config, session_id, turn))
    if not record_saved:
        outcome = RecallOutcome(
            STATUS_RESTORED_UNSAVED, turn_id=turn, text=text, cursor=cursor,
            attachments=tuple(kept), missing=tuple(missing), branch_id=branch,
            facts=tuple(facts) + (
                "这一版已切到新分支，不会再用旧分支（内存里先赢，写路径不会回到旧分支）",
                "分支记录没保存进盘：重启之后这条会话会缺少这一步（如实未知）；"
                "下一次提问、刷新会话列表或再撤回一次都会重试写入"),
            branch_record=record_state,
            reason="已撤回，但分支记录没保存（本进程内已切到新分支；"
                   "下一次提问或刷新会话列表会重试写盘）")
        _announce(panel, outcome,
                  retry_hint="下一次提问或刷新会话列表会自动重试写盘。")
        return outcome
    outcome = RecallOutcome(STATUS_OK, turn_id=turn, text=text, cursor=cursor,
                            attachments=tuple(kept), missing=tuple(missing),
                            branch_id=branch, facts=tuple(facts),
                            branch_record=branch_mod.branch_record_state(path))
    _announce(panel, outcome)
    return outcome


def _wiring(source, *, session_id: str = "", branch_id: str = ""):
    """→ ``(panel, assistant, client, identity, session_id)``；不是 Harness 引擎就 ``None``。"""
    panel = getattr(source, "panel", source)
    lane = getattr(panel, "_harness_lane", None) if hasattr(panel, "_harness_lane") else None
    if lane is None and hasattr(source, "panel"):
        lane = source
    if lane is None:
        return None
    assistant = getattr(lane, "_assistant", None)
    if assistant is None:                      # 没接上引擎：不懒建连接
        return None
    try:
        # 两个 id 各管各的：**草稿/附件账**按产品会话 id 落盘（文件名里不能有冒号），
        # **线上身份**由 `identity()` 自己归一（`session_token`）。混用一个就会出现
        # "撤回成功、草稿却没写下来"这种看不出原因的缺口。
        product = str(session_id or "")
        if not product:
            getter = getattr(panel, "_current_session_id", None)
            if callable(getter):
                product = str(getter() or "")
        session_id = product or str(lane.harness_session_id() or "")
        if not session_id:
            return None
        # 历史分页带进来的分支要**原样**用：撤回作用在钉死的那条分支上，不跟着当前走。
        identity = (assistant.identity(session_id, branch_id=str(branch_id))
                    if branch_id else assistant.identity(session_id))
        return panel, assistant, assistant.client(), identity, session_id
    except Exception:  # noqa: BLE001 - 身份拼不出来 = 这条路不存在
        log.info("撤回：会话身份不可用", exc_info=True)
        return None


def _recall(panel, assistant, client, identity, session_id, turn, *, anchor_event_id) -> RecallOutcome:
    # 1) 锚点：只用**已经读到的**事件（不另开分页读取；找不到就说找不到）。
    events = ()
    try:
        events = tuple(client.projection(identity).events)
    except Exception:  # noqa: BLE001 - 读不到投影 = 没有锚点，不许猜
        log.info("撤回：投影读不出来", exc_info=True)
    found = anchor_event(events, turn)
    anchor = str(anchor_event_id or (found or {}).get("eventId") or "").strip()
    if not anchor:
        return RecallOutcome(STATUS_NOT_FOUND, turn_id=turn,
                             reason="找不到这条消息的锚点（可能已经被保留窗口扫掉）")
    # 2) 服务端三步（停 → 等真实静止 → 追加分支）。
    report = client.recall(identity, anchor_event_id=anchor, turn_id=turn)
    if not report.forked:
        # 拒答就是拒答：输入区一个字都不动，绝不假装"已经拿回来了"。
        reason = report.refusal_detail or report.refusal_reason or report.status
        if report.status == "not_quiescent":
            reason = ("这一轮还没被证明停下来，所以没有撤回（可以等它结束后再试）：" + reason)
        return RecallOutcome(STATUS_REFUSED, turn_id=turn, reason=reason,
                             branch_id="", facts=_quiescence_facts(report))
    # 3) 正文：优先读锚点指向的 blob（原文），拿不到才退回记录里的正文。
    text = ""
    digest = report.anchor_digest
    if digest:
        try:
            text = client.read_blob_text(digest)
        except Exception:  # noqa: BLE001 - blob 读不到要如实说，不许静默空着
            log.warning("撤回：原文 blob 读不出来（%s）", digest, exc_info=True)
    if not text:
        text = _text_from_payload((found or {}).get("payload"))
    facts = list(_quiescence_facts(report))
    if not text:
        facts.append("原文没能读回来（记录里没有正文、blob 也读不到）：请自己重打一遍")
    # 4) 附件：按**原回合**的账逐条核对，核不上的保留文字并逐项说明。
    kept, missing = _attachment_plan(panel, assistant, session_id, turn)
    # 5) 草稿 + 光标 + 落到输入区（不发送）。
    cursor = _cursor_for(panel, session_id, text)
    _fill_composer(panel, text, cursor, kept, missing)
    # 6) 分支成为当前；旧分支留在 store 里可审计。
    config = getattr(panel, "config", None)
    saved = remember_branch(config, session_id, report.branch_id)
    try:
        client.attach(assistant.identity(session_id, branch_id=report.branch_id))
    except Exception:  # noqa: BLE001 - 切不过去不影响"已经撤回"，但要记事实
        log.info("撤回后 attach 新分支失败（下一轮仍会按登记表走新分支）", exc_info=True)
    facts.extend(_side_effect_facts(client, identity, turn, found))
    if not saved:
        # 服务端的 fork **已经发生、不可回滚**；这一进程内也已经切到新分支（内存登记）。
        # 但"分支记录没落盘"是一件用户必须知道的事：重启之后这条会话会缺这条记录，
        # 所以这里**不许**报完全成功，也不许继续用旧分支。
        outcome = RecallOutcome(
            STATUS_RESTORED_UNSAVED, turn_id=turn, text=text, cursor=cursor,
            attachments=tuple(kept), missing=tuple(missing), branch_id=report.branch_id,
            facts=tuple(facts) + (
                "这一版已切到新分支，不会再用旧分支",
                "分支记录没保存进盘：重启之后这条会话可能找不到这一步，"
                "再撤回一次同一条就会重试写入",
            ),
            branch_record=branch_record_state(config, session_id),
            reason="已撤回，但分支记录没保存（本进程内已切到新分支；重启前请再点一次撤回以重试写盘）")
        _announce(panel, outcome)
        return outcome
    outcome = RecallOutcome(
        STATUS_OK, turn_id=turn, text=text, cursor=cursor, attachments=tuple(kept),
        missing=tuple(missing), branch_id=report.branch_id, facts=tuple(facts), reason="",
        branch_record="saved")
    _announce(panel, outcome)
    return outcome


def _quiescence_facts(report) -> tuple:
    """静止三态里值得说的那部分（"已经停下"不是废话，它是撤回能成立的前提）。"""
    facts = []
    if report.cancel_requested:
        facts.append(f"这一轮先被停下了（等了 {report.waited_ms} ms 等到执行静止）")
    return tuple(facts)


def _side_effect_facts(client, identity, turn, found) -> list:
    """文件改动 / steering / 未知副作用：**独立事实**，绝不自动回滚、绝不假装没发生。"""
    facts: list = []
    try:
        rewind = client.read_rewind(identity, turn)
        entries = rewind.get("entries") if isinstance(rewind, Mapping) else None
        if entries:
            facts.append(
                f"这一轮改过 {len(entries)} 个文件：消息撤回**不会**回滚它们；"
                "要还原请用文件撤销（/undo），那是另一件事")
    except Exception:  # noqa: BLE001 - 读不到就说读不到，不猜"没改过"
        log.info("撤回：rewind 账本读不到（无法确认文件改动）", exc_info=True)
    payload = (found or {}).get("payload") if isinstance(found, Mapping) else None
    if isinstance(payload, Mapping):
        steering = payload.get("steering") or payload.get("supplements")
        if steering:
            facts.append("这一轮收到过插话（补充消息）：它们**已经**被模型看到，"
                         "撤回不等于它们没发生")
    return facts


def _attachment_plan(panel, assistant, session_id, turn) -> tuple[list, list]:
    """→ ``(可挂回的路径, 逐项缺失原因)``。账读不到就整批报"核对不了"，不静默少挂。"""
    config = getattr(panel, "config", None)
    try:
        from . import attachment_store, attachment_ref

        ledger = attachment_store.AttachmentLedger(config, session_id)
        record = next((item for item in ledger.turns() if item.turn_id == turn), None)
    except Exception:  # noqa: BLE001 - 账本读不出来：这一轮有没有附件都成了未知
        log.info("撤回：附件账读不出来（%s）", turn, exc_info=True)
        return [], ["这一轮的附件记录读不出来：没法确认带了哪些附件"]
    if record is None:
        return [], []
    kept, missing = attachment_ref.verify_all(record.refs)
    if not kept:
        return [], missing
    tray = getattr(panel, "attachments", None)
    if tray is None:
        return [], list(missing) + [f"{Path(path).name}：没有输入区可挂" for path in kept]
    added = []
    try:
        added = list(tray.add_attachments(kept, user_initiated=False))
    except Exception:  # noqa: BLE001 - 挂回失败也要把文字还回去
        log.warning("撤回：附件挂回托盘失败", exc_info=True)
    for path in kept[len(added):]:
        missing.append(f"{Path(path).name}：挂不回来（见状态行的原因）")
    return added, missing


def _cursor_for(panel, session_id, text) -> int:
    """光标：R0 草稿里有同一句就用它的光标，否则落在句尾（不假装记得）。"""
    config = getattr(panel, "config", None)
    try:
        from . import draft_store

        read = draft_store.DraftStore(config, session_id).read()
    except Exception:  # noqa: BLE001 - 草稿读不出来就按句尾
        read = None
    if read is not None and getattr(read, "ok", False) and read.draft is not None:
        draft = read.draft
        if draft.text == text and 0 <= int(draft.cursor_pos or 0) <= len(text):
            return int(draft.cursor_pos)
    return len(text)


def _fill_composer(panel, text, cursor, kept, missing) -> None:
    """正文 + 光标进输入区，并**立刻落成本会话草稿**（关窗/换会话/重启都还在）。"""
    setter = getattr(panel, "set_input_text", None)
    if callable(setter):
        setter(text)
    mover = getattr(panel, "_set_composer_cursor", None)
    if callable(mover) and text:
        mover(cursor)
    if missing:
        problem = getattr(panel, "_show_attachment_problem", None)
        if callable(problem):
            problem("撤回时这些附件没能一起带回来（正文已经放回输入区）：\n"
                    + "\n".join(f"· {reason}" for reason in missing)
                    + "\n需要的话重新附上它们再发。")
    stash = getattr(panel, "_stash_draft", None)
    if callable(stash):
        stash()


def _announce(panel, outcome: RecallOutcome, *, retry_hint: str = "") -> None:
    """一句回执（R3 才做入口与动效；这里只说事实，三态各自不同）。

    ``retry_hint`` 只换"怎么补写"那半句：两条引擎的补写入口不同（Harness 是"再撤回一次
    同一条"，旧引擎是"下一次提问 / 刷新列表"），说法必须跟着真实入口走。
    """
    flash = getattr(panel, "_flash_attachment_notice", None)
    problem = getattr(panel, "_show_attachment_problem", None)
    if outcome.status == STATUS_RESTORED_UNSAVED:
        # 这一句是**持续可见**的问题行：没补写成功，用户得知道。
        if callable(problem):
            hint = retry_hint or "重启前请再撤回一次同一条，让记录重试写盘。"
            problem("已撤回这一条，但分支记录没保存："
                    "现在这一版已经在新分支上（不会写回旧分支）；" + hint)
        return
    if callable(flash):
        extra = f"（另有 {len(outcome.facts)} 条事实，见 tooltip）" if outcome.facts else ""
        flash(f"已撤回这一条：原文与附件放回输入区，改完再发{extra}")


__all__ = [
    "BRANCHES_FILE",
    "RecallOutcome",
    "STATUS_BUSY",
    "STATUS_FAILED",
    "STATUS_FOREIGN",
    "STATUS_NOT_FOUND",
    "STATUS_OK",
    "STATUS_REFUSED",
    "STATUS_RESTORED_UNSAVED",
    "STATUS_UNSUPPORTED",
    "POLL_S",
    "STOP_WINDOW_S",
    "Intent",
    "anchor_event",
    "branch_record_state",
    "intent_text",
    "intents",
    "flush_pending",
    "current_branch",
    "recall_message",
    "recall_old_engine",
    "remember_branch",
    "reset_in_flight",
    "reset_memory",
    "turn_is_quiescent",
]
