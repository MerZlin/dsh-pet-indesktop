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

* **正文**：按 `userTextRef` 逐字读取原话，附件轮也可按原回合账核对，
  `contentRef` 可能含请求上下文和文件摘录；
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
登记表读取区分 missing / ok / corrupt：损坏或形状不对时拒绝写盘（原文件原样保留，不覆盖
其他会话的条目），内存仍先记住本进程的新分支并如实报告"未保存"。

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
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from ..harness_client.history import user_text_ref_digest
from ..harness_client.identity import is_namespaced_id
from . import session_branches as branch_mod
from .draft_store import READ_CORRUPT, READ_MISSING, READ_OK

log = logging.getLogger(__name__)


# ---------------------------------------------------------------- 线程边界
def _on_gui_thread() -> bool:
    """当前线程是不是 Qt GUI 线程（没有 QApplication 就没有 GUI 线程）。"""
    try:
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication
    except Exception:  # noqa: BLE001 - 没有 Qt 就当没有 GUI 线程
        return False
    application = QApplication.instance()
    return application is not None and QThread.currentThread() == application.thread()


def _run_off_gui(work):
    """在 worker 上跑 ``work``（网络/磁盘），GUI 线程用嵌套事件循环等它收口。

    已在非 GUI 线程、或根本没有 QApplication 时**原地执行**——纯逻辑测试因此不受影响。
    与 ``harness_digest._run_off_gui`` 同一套判据：完成事件是判据，嵌套循环只把控制权交回
    Qt（重绘/输入照常跑），不设墙钟（撤回是一次调用，不是可取消的取材）。
    """
    if not _on_gui_thread():
        return work()
    import threading

    from PySide6.QtWidgets import QApplication

    from .. import prepare_wait

    box: dict = {}
    done = threading.Event()

    def run() -> None:
        try:
            box['value'] = work()
        except BaseException as error:  # noqa: BLE001 - 交回 GUI 线程再决定怎么报
            box['error'] = error
        finally:
            done.set()

    threading.Thread(target=run, name='assistant-recall-fetch', daemon=True).start()
    job = {'done': done, 'progress': None, 'loop': None}
    prepare_wait.await_completion(job, interrupt=lambda: '', stall=None,
                                  owner=QApplication.instance(), on_stall=lambda: None)
    if 'error' in box:
        raise box['error']
    return box.get('value')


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
    #: ``absent``（没有记录，默认分支）/ ``corrupt``（登记损坏，归属未知）。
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


def _read_branches_state(config) -> tuple[dict, str, str]:
    """→ (表, 状态, 原因)。缺失与损坏分开：损坏绝不当空表，供写路径 fail-closed。"""
    path = _branches_path(config)
    if path is None:
        return {}, READ_MISSING, ""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, READ_MISSING, ""
    except (OSError, ValueError, TypeError) as exc:
        log.warning("撤回分支登记读取失败（保留原文件）：%s (%s)", path, type(exc).__name__)
        return {}, READ_CORRUPT, "撤回分支登记读不出来，原文件已保留"
    try:
        data = json.loads(raw)
    except ValueError:
        return {}, READ_CORRUPT, "撤回分支登记损坏（不是一个完整的 JSON），原文件已保留"
    if not isinstance(data, dict):
        return {}, READ_CORRUPT, "撤回分支登记损坏（内容不是一个对象），原文件已保留"
    table = {}
    for key, entry in data.items():
        if (not isinstance(key, str) or not key
                or not isinstance(entry, dict)
                or not isinstance(entry.get("branchId"), str)
                or not entry["branchId"].startswith("branch:")
                or not is_namespaced_id(entry["branchId"])):
            return {}, READ_CORRUPT, "撤回分支登记损坏（条目形状不对），原文件已保留"
        table[key] = entry
    return table, READ_OK, ""


class BranchRegistryError(ValueError):
    """分支未知，不能把损坏的登记表当成默认分支。"""


def _read_branches(config) -> dict:
    table, state, reason = _read_branches_state(config)
    if state == READ_CORRUPT:
        raise BranchRegistryError(reason)
    return table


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
    """内存可用时优先报告其持久化状态，否则区分缺失与损坏。"""
    key = _branch_key(session_id)
    table, state, _reason = _read_branches_state(config)
    saved = table.get(key, {}).get('branchId')
    remembered = _MEMORY_BRANCHES.get(key)
    if remembered and remembered != saved:
        return 'memory_only'
    if state == READ_CORRUPT:
        return state
    return 'saved' if saved else 'absent'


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


def attribution_branch(config, session_id, accepted_branch: str = "") -> str:
    """此刻**界面归属**的分支：已受理回合的线上分支优先，其次本地登记表。

    登记表只是缓存，可能落后于服务端（例如撤回的分支记录没写进盘后重启）。
    已受理回合的分支来自服务端当前头（`history.memorySources`），本地提示落后时
    不许拿它否决引擎已经受理的那条分支。
    """
    accepted = str(accepted_branch or "")
    if is_namespaced_id(accepted):
        return accepted
    return current_branch(config, session_id)


@dataclass
class EditorSubmission:
    panel: object
    identity: object = None
    accepted: bool = False


_editor_submission = ContextVar('editor_submission', default=None)


@contextmanager
def submitting_editor(panel):
    """只在这一层发送调用中暂存未能先落盘的编辑交接。"""
    submission = EditorSubmission(panel)
    token = _editor_submission.set(submission)
    try:
        yield submission
    finally:
        _editor_submission.reset(token)
    identity = submission.identity
    if submission.accepted and identity is not None:
        remember_branch(panel.config, identity.session_id, identity.branch_id)
        panel._restore_draft()
        panel._sync_queue_strip()


def defer_unknown_head(assistant, identity) -> bool:
    submission = _editor_submission.get()
    if submission is None:
        return False
    panel = submission.panel
    lane = getattr(panel, '_harness_lane', None)
    if getattr(lane, '_assistant', None) is not assistant or panel._draft_store_cache is not None:
        return False
    if not (panel.input_text() or panel.attachment_paths):
        return False
    submission.identity = identity
    return True


def editor_handoff_pending(panel) -> bool:
    submission = _editor_submission.get()
    return submission is not None and submission.panel is panel and submission.identity is not None


def resolve_harness_branch(client, identity) -> str:
    wire = identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)
    answer = client.call('history.memorySources', {'identity': wire, 'maxSources': 1})
    authority = answer.get('authority')
    if not isinstance(authority, Mapping) or answer.get('kind') != 'historyMemorySources':
        raise ValueError('Harness did not return history authority')
    if authority.get('deleted') is True:
        raise ValueError('Harness session history has been deleted')
    branch = authority.get('currentBranchId')
    if isinstance(branch, str) and branch.startswith('branch:'):
        return branch
    if authority.get('superseded') is True:
        raise ValueError('Harness replacement history head is unknown')
    if authority.get('available') is not True:
        raise ValueError('Harness history authority is unavailable')
    return identity.branch_id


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
    table, state, reason = _read_branches_state(config)
    if state == READ_CORRUPT:
        log.warning("撤回分支登记不可读，拒绝覆盖（原文件已保留）：%s（%s）", path, reason)
        _UNSAVED.add(session)
        return False
    if state == READ_MISSING:
        table = {}
    elif state != READ_OK:
        log.warning("撤回分支登记状态不可用，拒绝覆盖：%s（%s）", path, state)
        _UNSAVED.add(session)
        return False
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
    table, state, reason = _read_branches_state(config)
    if state == READ_CORRUPT:
        log.warning("撤回分支登记不可读，拒绝覆盖（原文件已保留）：%s（%s）", path, reason)
        return 0
    if state == READ_MISSING:
        table = {}
    elif state != READ_OK:
        log.warning("撤回分支登记状态不可用，拒绝覆盖：%s（%s）", path, state)
        return 0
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
    original_digest: str = ""
    source_anchor: tuple = ()


def intent_text(payload) -> str:
    """一条 `user_intent` 能拿到的正文证据（**可能是截断的**，见下）。

    `userTextRef` 提供原话预览，`contentRef` 的请求层预览不参与绑定。预览限制见 `pet-store/blob.rs`。

    * 内容 ≤ 512 字节才有 `preview`，而且 `preview` 是 `chars().take(200)`；
    * 更大的消息**没有 preview**，正文只在 blob 里。

    所以这里拿到的可能是：完整正文（≤200 字）、200 字前缀（截断）、或者空串（长消息）。
    撤回入口按这个区别决定"能不能核验"，见 `recall_action`。
    """
    if user_text_ref_digest(payload):
        return str(payload['userTextRef'].get('preview') or '')
    if isinstance(payload, Mapping) and ('contentRef' in payload or 'userTextRef' in payload):
        return ''
    return _text_from_payload(payload)


def _event_id(event) -> str:
    """事件的锚点 id：真实 durable 在信封 `eventId`，旧测试替身只有 `event_id` 属性。"""
    envelope = getattr(event, "envelope", None)
    if isinstance(envelope, Mapping):
        value = envelope.get("eventId")
        if value is not None and str(value).strip():
            return str(value).strip()
    return str(getattr(event, "event_id", "") or "")


def _is_user_message(payload) -> bool:
    """老载荷没有 `intentKind` 按用户消息处理；其他 kind（如 steering）与机器注记都不是用户消息。

    `write_note` 的机器提示历史上带过 `intentKind=user_message`，来源事实在
    `applicationSource.machine.subtype`；与 Rust `pet-context` 的 `is_non_user_intent` 同一判据，
    历史持久载荷与旧写法载荷都不许把机器提醒当真人输入（撤回/锚点同理）。
    """
    if not isinstance(payload, Mapping):
        return True
    kind = str(payload.get("intentKind") or "")
    if kind and kind != "user_message":
        return False
    application_source = payload.get("applicationSource")
    if isinstance(application_source, Mapping):
        machine = application_source.get("machine")
        if isinstance(machine, Mapping) and machine.get("subtype"):
            return False
    return True


def intents(events) -> tuple:
    """按事件顺序列出这份投影里**每条用户消息**的身份（同一回合只取第一条）。

    **插话不是用户消息**：`steering` 也记成 `user_intent`（`intentKind=steering`，
    pet-context 的既有写法），它既不该有撤回入口，也不许占掉 canonical 顺序里的位置
    （复审 P1-2）。老载荷没有 `intentKind` 时按用户消息处理（零迁移）。
    """
    from .attachment_store import harness_anchor

    out: list[Intent] = []
    seen: set[str] = set()
    for event in events or ():
        if str(getattr(event, "category", "") or "") != "user_intent":
            continue
        identity = getattr(event, "identity", None)
        turn_id = str(getattr(identity, "turn_id", "") or "")
        event_id = _event_id(event)
        if not turn_id or not event_id or turn_id in seen:
            continue
        payload = getattr(event, "payload", None)
        if not _is_user_message(payload):
            continue
        seen.add(turn_id)
        out.append(Intent(turn_id=turn_id, event_id=event_id, text=intent_text(payload),
                          original_digest=user_text_ref_digest(payload),
                          source_anchor=harness_anchor(identity, turn_id)))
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
        if not _is_user_message(payload):
            continue
        return {
            "eventId": _event_id(event),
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
                   session_id: str = "", branch_id: str = "", bound_intent: Intent | None = None,
                   expected_branch: str = '') -> RecallOutcome:
    """把一条用户消息撤回成可编辑草稿（Harness 引擎）。

    ``lane_or_panel`` 是 `HarnessLane`（或能给出 `panel` / 当前会话的任何东西）。
    ``anchor_event_id`` 空着就自己在这一轮的事件里找那条 `user_intent`；
    ``session_id`` / ``branch_id`` 空着就用面板当前的会话与分支——**历史分页**里读回来的
    那一轮要把**那一页**的身份带进来（可能是更早的分支），不然撤回会作用到别的分支上。

    **线程边界（F-03）**：GUI 线程只解析本地已知事实（面板/会话），不调
    ``assistant.identity``、不发 ``history.memorySources``，也不发 ``turn.recall``/``read_blob``；
    这些在线调用统一进 worker（见 :func:`_run_off_gui`），GUI 只把取回的数据落进输入区。
    """
    wiring = _wiring_gui(lane_or_panel, session_id=session_id)
    if wiring is None:
        return RecallOutcome(STATUS_UNSUPPORTED,
                             turn_id=str(turn_id or ""),
                             reason="旧引擎还不支持消息撤回（R2b）；这一版只在执行引擎下可用")
    panel, assistant, session_id = wiring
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
        return _recall(panel, assistant, session_id, turn,
                       anchor_event_id=str(anchor_event_id or ""), bound_intent=bound_intent,
                       expected_branch=str(expected_branch or ""), branch_id=str(branch_id or ""))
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


def _composer_context_of(panel):
    """点击/回执时读面板的编辑区上下文（线上 owner + epoch）；替身没有就返回 None。"""
    getter = getattr(panel, "_composer_context", None)
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:  # noqa: BLE001 - 读不到上下文就退回只比本地会话
        log.info("撤回：读不到编辑区上下文", exc_info=True)
        return None


def _composer_context_changed(panel, clicked) -> bool:
    """回执时的编辑区上下文是否已不是点击那一份（owner 变了或 epoch 推进）。"""
    current = _composer_context_of(panel)
    if clicked is None and current is None:
        return False
    return current != clicked


def _last_user_message_id(messages) -> str:
    from . import session as session_view

    for message in reversed(list(messages or ())):
        if str(getattr(message, "role", "")) != "user":
            continue
        if session_view.is_command_message(message):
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
    if session_view.is_command_message(visible[index]):
        return RecallOutcome(STATUS_FOREIGN, turn_id=turn,
                             reason="本地命令消息不是模型回合，不能撤回")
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
    kept, missing = _restore_attachments(panel, *_attachment_record(panel.config, None, session_id, turn))
    from .turn_queue import ComposerOwner

    cursor = _cursor_for(panel, ComposerOwner(session_id), text)
    _fill_composer(panel, text, cursor, missing)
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


def _wiring_gui(source, *, session_id: str = ""):
    """GUI 线程只解析 ``(panel, assistant, session_id)``；身份/连接一律留给 worker。

    不是 Harness 引擎就 ``None``。这里**不**调 ``assistant.identity`` / ``assistant.client``
    ——两者都可能同步发 ``history.memorySources``（甚至懒建连接），必须在 worker 上做。
    """
    panel = getattr(source, "panel", source)
    lane = getattr(panel, "_harness_lane", None) if hasattr(panel, "_harness_lane") else None
    if lane is None and hasattr(source, "panel"):
        lane = source
    if lane is None:
        return None
    assistant = getattr(lane, "_assistant", None)
    if assistant is None:                      # 没接上引擎：不懒建连接
        return None
    # 撤回入口可以给产品会话或线上会话。附件账和分支草稿都以归一后的线上身份为准。
    product = str(session_id or "")
    if not product:
        getter = getattr(panel, "_current_session_id", None)
        if callable(getter):
            product = str(getter() or "")
    session_id = product or str(lane.harness_session_id() or "")
    if not session_id:
        return None
    return panel, assistant, session_id


def _original_words(client, payload, digest, record, bound_intent):
    from . import harness_sessions

    original = user_text_ref_digest(payload)
    if not original and bound_intent is not None:
        original = bound_intent.original_digest
    if original:
        source = {'userTextVersion': 1, 'userTextRef': {'digest': original}}
    elif record is not None and record.refs:
        from .attachment_ref import DISPLAY_ATTACHMENT_PREFIX

        if record.display_text.startswith('请查看附件' + DISPLAY_ATTACHMENT_PREFIX):
            return ''
        return record.text if record.text.strip() else None
    elif 'contentRef' in payload or 'userTextRef' in payload or not payload:
        return None
    elif digest:
        # 仅旧式内联事件允许按锚点摘要走转录切分器。
        source = {'contentRef': {'digest': digest}}
    else:
        text = _text_from_payload(payload)
        return text if text.strip() else None
    try:
        text = harness_sessions._user_text(client, source, strict=True)[0]
    except Exception:  # noqa: BLE001 - 预览可能截断，不能冒充原文
        log.warning('撤回原话读取失败', exc_info=True)
        return None
    return text if text and text.strip() else None


def _handoff_failed(panel, turn, report, reason):
    from .recall_action import PROBLEM_RECALL

    message = f'引擎已创建分支，但{reason}。输入区已保留，请刷新会话后核对。'
    problem = getattr(panel, '_show_attachment_problem', None)
    if callable(problem):
        problem(message, kind=PROBLEM_RECALL)
    return RecallOutcome(STATUS_FAILED, turn_id=turn, reason=message,
                         facts=_quiescence_facts(report))


@dataclass
class _RecallFetched:
    """worker 取回、GUI 应用的一次撤回数据（纯数据，无 Qt）。"""

    identity: object
    branch_id: str
    text: str
    record: object
    missing: tuple
    kept: tuple
    facts: tuple
    report: object


@dataclass
class _RecallAborted:
    """服务端已经 fork，但 worker 侧拿不到可用数据（GUI 用 ``_handoff_failed`` 统一报）。"""

    report: object
    reason: str


def _recall_fetch(assistant, session_id, turn, *, anchor_event_id, bound_intent,
                  expected_branch, branch_id, config):
    """worker 侧：解析在线身份（当前头）→ 投影锚点 → 服务端撤回 → 原话/附件 → 切新分支。

    **绝不碰 Qt**：只做网络/磁盘读写，把纯数据交回 GUI。命中「fork 已发生但数据不全」时返回
    :class:`_RecallAborted`（由 GUI 用 ``_handoff_failed`` 报，不改输入区）；更早的失败直接
    返回一个终态 :class:`RecallOutcome`。C09 的「换头拒撤」就在第 1 步的在线复查里。
    """
    client = assistant.client()
    if client is None:
        return RecallOutcome(STATUS_UNSUPPORTED, turn_id=turn,
                             reason="旧引擎还不支持消息撤回（R2b）；这一版只在执行引擎下可用")
    # 1) 身份：显式分支（历史分页带进来的）走 `gui_identity` 的本地已知身份，不查在线；
    #    未指定分支时那次 `assistant.identity` 就是「当前头」在线复查（C09 的换头拒撤）。
    #    两者都在 worker 上做，GUI 线程不碰。
    from . import gui_identity

    if branch_id:
        identity = gui_identity.local_identity(
            assistant, session_id, branch_id=branch_id, client=client)
        if identity is None:
            identity = assistant.identity(session_id, branch_id=branch_id)
    else:
        identity = assistant.identity(session_id)
    if expected_branch and identity.branch_id != expected_branch:
        return RecallOutcome(STATUS_FOREIGN, turn_id=turn, reason='分支已切换，请刷新会话再撤回')
    # 2) 锚点：只用**已经读到的**事件（不另开分页读取；找不到就说找不到）。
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
    if (found and found['eventId'] != anchor) or (bound_intent and (
            bound_intent.turn_id != turn or bound_intent.event_id != anchor)):
        return RecallOutcome(STATUS_FOREIGN, turn_id=turn, reason='消息锚点已变化，请刷新会话')
    # 3) 服务端三步（停 → 等真实静止 → 追加分支）。
    report = client.recall(identity, anchor_event_id=anchor, turn_id=turn)
    if not report.forked:
        # 拒答就是拒答：输入区一个字都不动，绝不假装"已经拿回来了"。
        reason = report.refusal_detail or report.refusal_reason or report.status
        if report.status == "not_quiescent":
            reason = ("这一轮还没被证明停下来，所以没有撤回（可以等它结束后再试）：" + reason)
        return RecallOutcome(STATUS_REFUSED, turn_id=turn, reason=reason,
                             branch_id="", facts=_quiescence_facts(report))
    # 4) 原话与附件（读 blob / 核对账本都留在这里，仍不碰 Qt）。
    record, missing = _attachment_record(config, identity, identity.session_id, turn, bound_intent)
    text = _original_words(client, (found or {}).get('payload', {}), report.anchor_digest,
                           record, bound_intent)
    if text is None:
        return _RecallAborted(report=report, reason='没能读回原文')
    kept: tuple = ()
    if record is not None:
        try:
            from . import attachment_ref

            kept, extra = attachment_ref.verify_all(record.refs)
            missing = list(missing) + list(extra)
        except Exception:  # noqa: BLE001 - 核不上就是核不上（保留文字）
            log.info('撤回：附件核对失败（保留文字）', exc_info=True)
            kept = ()
    # 5) 切到新分支（订阅也是一次 RPC，仍留在 worker）。
    try:
        client.attach(assistant.identity(identity.session_id, branch_id=report.branch_id))
    except Exception:  # noqa: BLE001 - 切不过去不影响"已经撤回"，但要记事实
        log.info("撤回后 attach 新分支失败（下一轮仍会按登记表走新分支）", exc_info=True)
    facts = list(_quiescence_facts(report))
    facts.extend(_side_effect_facts(client, identity, turn, found))
    return _RecallFetched(identity=identity, branch_id=report.branch_id, text=text,
                          record=record, missing=tuple(missing), kept=tuple(kept),
                          facts=tuple(facts), report=report)


def _recall(panel, assistant, session_id, turn, *, anchor_event_id, bound_intent,
            expected_branch, branch_id) -> RecallOutcome:
    """GUI 线程：把 worker 取回的数据落到输入区；取数（网络/磁盘）全在 worker。

    「迟到不覆盖」：点击时记下本地会话 id 与 `_composer_context()`（线上 owner + epoch）；
    worker 回来若任一项已变（切到线上别的会话，或同一 owner 重开导致 epoch 推进），只把
    新分支草稿写进**目标 owner**、不碰当前编辑区（也不清当前 owner 的草稿）。
    """
    config = getattr(panel, "config", None)
    start_session = _panel_session_id(panel)
    start_context = _composer_context_of(panel)
    fetched = _run_off_gui(lambda: _recall_fetch(
        assistant, session_id, turn, anchor_event_id=anchor_event_id,
        bound_intent=bound_intent, expected_branch=expected_branch,
        branch_id=branch_id, config=config))
    if isinstance(fetched, RecallOutcome):
        return fetched
    if isinstance(fetched, _RecallAborted):
        return _handoff_failed(panel, turn, fetched.report, fetched.reason)

    identity = fetched.identity
    owner = _recalled_owner(identity, fetched.branch_id)
    if owner is None:
        return _handoff_failed(panel, turn, fetched.report, '无法确认新分支')
    session_changed = bool(start_session) and _panel_session_id(panel) != start_session
    switched = session_changed or _composer_context_changed(panel, start_context)
    source = _recalled_owner(identity, identity.branch_id)

    if switched:
        # 迟到结果不覆盖当前会话的输入：只把新分支草稿落到目标 owner。
        cursor = _cursor_for(panel, owner, fetched.text, source=source)
        branch_saved = remember_branch(config, session_id, fetched.branch_id)
        _note_recalled_branch(panel, owner, turn)
        draft_saved = _write_recall_draft(panel, owner, fetched, cursor)
        kept, missing = fetched.kept, fetched.missing
    else:
        # 先按当前 owner 保存输入区（失败就一个分支记录都不写、输入区原样），与既有撤回口径一致。
        preserve = getattr(panel, '_stash_before_recall', None)
        if callable(preserve) and not preserve():
            return _handoff_failed(panel, turn, fetched.report, '当前草稿未能完整保存')
        cursor = _cursor_for(panel, owner, fetched.text, source=source)
        branch_saved = remember_branch(config, session_id, fetched.branch_id)
        _note_recalled_branch(panel, owner, turn)
        rebind_for = getattr(panel, '_rebind_draft_for_owner', None)
        rebind = getattr(panel, '_rebind_draft', None)
        if callable(rebind_for):
            rebind_for(owner)
        elif callable(rebind):
            rebind()
        kept, missing = _restore_attachments(panel, fetched.record, list(fetched.missing))
        draft_saved = _fill_composer(
            panel, fetched.text, cursor, missing, owner=owner)

    outcome, notice = _recall_outcome(
        config, session_id, turn, fetched, cursor=cursor, kept=kept, missing=missing,
        branch_saved=branch_saved, draft_saved=draft_saved, switched=switched,
        session_changed=session_changed)
    if switched:
        from .recall_action import PROBLEM_RECALL

        _announce(panel, outcome, notice=notice, persistent=True, kind=PROBLEM_RECALL)
    else:
        _announce(panel, outcome, notice=notice)
    return outcome


def _recall_outcome(config, session_id, turn, fetched, *, cursor, kept, missing,
                    branch_saved: bool, draft_saved: bool,
                    switched: bool, session_changed: bool = True) -> tuple[RecallOutcome, str]:
    """switched 与非 switched 共用同一份结果构造：未落盘不许报完全成功。"""
    facts = list(fetched.facts)
    unsaved_branch = not branch_saved
    unsaved_draft = not draft_saved
    if switched and session_changed:
        left = "当前已切换到别的会话"
        draft_where = "回到原会话可见草稿"
        draft_missing = "回到原会话也看不到这份草稿"
    elif switched:
        left = "当前编辑区已不是点击撤回时的那一份"
        draft_where = "切到目标分支可见草稿"
        draft_missing = "切到目标分支也看不到这份草稿"
    else:
        left = draft_where = draft_missing = ""
    if unsaved_branch or unsaved_draft:
        facts.append("服务端已创建新分支：fork 已经发生、不可回滚")
    if unsaved_branch:
        facts.extend((
            "这一版已切到新分支，不会再用旧分支",
            "分支记录没保存进盘：重启之后这条会话可能找不到这一步，"
            "再撤回一次同一条就会重试写入",
        ))
    if unsaved_draft:
        if switched:
            facts.append(f"新分支草稿没保存进盘：{draft_missing}，"
                         "当前输入没有被覆盖")
        else:
            facts.append("新分支草稿没保存进盘：切换或关闭会话后原文可能丢失，"
                         "请手动保留或重试写入")

    notice = ""
    if switched:
        if not unsaved_branch and not unsaved_draft:
            notice = (f"已撤回这一条（新分支已记录）；{left}，"
                      f"没有覆盖当前输入，{draft_where}。")
        elif unsaved_branch and not unsaved_draft:
            notice = (f"已撤回这一条，但分支记录没保存：服务端已创建新分支、这一步不可回滚；"
                      f"现在这一版已经在新分支上（不会写回旧分支）；{left}，"
                      f"没有覆盖当前输入，{draft_where}；"
                      f"重启前请再撤回一次同一条，让记录重试写盘。")
        elif not unsaved_branch and unsaved_draft:
            notice = (f"已撤回这一条（新分支已记录），但新分支草稿没保存："
                      f"服务端已创建新分支、这一步不可回滚；{left}，"
                      f"没有覆盖当前输入，{draft_missing}。")
        else:
            notice = (f"已撤回这一条，但分支记录和草稿都没保存："
                      f"服务端已创建新分支、这一步不可回滚；现在这一版已经在新分支上"
                      f"（不会写回旧分支）；{left}，没有覆盖当前输入，"
                      f"{draft_missing}；重启前请再撤回一次同一条，让记录重试写盘。")
        facts.append(notice)
    elif unsaved_branch and not unsaved_draft:
        notice = ("已撤回这一条，但分支记录没保存：现在这一版已经在新分支上"
                  "（不会写回旧分支）；重启前请再撤回一次同一条，让记录重试写盘。")
    elif not unsaved_branch and unsaved_draft:
        notice = ("已撤回这一条，但新分支草稿没保存：服务端已创建新分支"
                  "（不会写回旧分支）；原文仍在输入区，但关闭或切换会话后可能丢失，"
                  "请先手动保留，再撤回一次同一条可重试写入。")
    elif unsaved_branch and unsaved_draft:
        notice = ("已撤回这一条，但分支记录和草稿都没保存：服务端已创建新分支"
                  "（不会写回旧分支）；原文仍在输入区，但新分支草稿没保存，"
                  "关闭或切换会话后可能丢失；重启前请再撤回一次同一条，"
                  "让记录重试写盘。")

    if not unsaved_branch and not unsaved_draft:
        reason = ""
        status = STATUS_OK
    else:
        status = STATUS_RESTORED_UNSAVED
        if unsaved_branch and unsaved_draft:
            reason = ("已撤回，但分支记录和草稿都没保存（服务端已创建新分支，"
                      "本进程内已切到新分支；重启前请再点一次撤回以重试写盘）")
        elif unsaved_branch:
            reason = ("已撤回，但分支记录没保存（本进程内已切到新分支；"
                      "重启前请再点一次撤回以重试写盘）")
        else:
            reason = ("已撤回，但新分支草稿没保存（服务端已创建新分支、不可回滚；"
                      "原文请先手动保留，再点一次撤回可重试写入草稿）")
    outcome = RecallOutcome(
        status, turn_id=turn, text=fetched.text, cursor=cursor,
        attachments=tuple(kept), missing=tuple(missing), branch_id=fetched.branch_id,
        facts=tuple(facts), reason=reason,
        branch_record="saved" if branch_saved else branch_record_state(config, session_id))
    return outcome, notice


def _write_recall_draft(panel, owner, fetched, cursor) -> bool:
    """切换会话后把撤回草稿直接落进目标 owner（不经过当前编辑区）；返回是否落盘。"""
    from .composer_draft import store_for_owner

    try:
        from . import attachment_ref

        refs = [attachment_ref.make_ref(path) for path in fetched.kept]
        written = store_for_owner(panel, owner).write(
            fetched.text, cursor_pos=cursor, refs=refs)
    except Exception:  # noqa: BLE001 - 写目标草稿失败也不碰当前输入
        log.info("撤回：切换会话后写目标草稿失败", exc_info=True)
        return False
    return bool(getattr(written, "ok", False) and not getattr(written, "truncated", False))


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


def _attachment_record(config, identity, session_id, turn, intent=None):
    from . import attachment_store

    try:
        ledger = attachment_store.AttachmentLedger(config, session_id)
        if identity is None:
            return next((item for item in ledger.turns() if item.turn_id == turn), None), []
        anchor = attachment_store.harness_anchor(identity, turn)
        if intent and intent.source_anchor:
            anchor = intent.source_anchor if intent.source_anchor[:3] == anchor[:3] else ()
        record, proven = ledger.lookup_harness(anchor)
        if not proven or record is None or not (record.refs or record.harness_empty):
            return None, ['找不到能核对这一轮的附件记录，请检查是否需要重新附上文件']
        return record, []
    except Exception:  # noqa: BLE001 - 账本读不出来：这一轮有没有附件都成了未知
        log.info('撤回：附件账读不出来（%s）', turn, exc_info=True)
        return None, ['这一轮的附件记录读不出来：没法确认带了哪些附件']


def _restore_attachments(panel, record, missing):
    from . import attachment_ref

    if record is None:
        return [], missing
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


def _cursor_for(panel, owner, text, *, source=None) -> int:
    """优先用目标稿，首次 fork 缺稿时才查来源分支。只认逐字相同的正文。"""
    from .composer_draft import store_for_owner

    try:
        read = store_for_owner(panel, owner).read()
        if read.state == READ_MISSING and source is not None and source != owner:
            read = store_for_owner(panel, source).read()
    except Exception:  # noqa: BLE001 - 草稿读不出来就按句尾
        log.info('撤回时无法读取草稿光标', exc_info=True)
        return len(text)
    if read.ok and read.draft.text == text:
        return read.draft.cursor_pos
    return len(text)


def _recalled_owner(identity, branch_id):
    """按线上会话与指定分支解析撤回的来源稿或目标稿。"""
    from .turn_queue import ComposerOwner

    session = str(getattr(identity, "session_id", "") or "")
    branch = str(branch_id or "")
    if not session or not branch:
        return None
    return ComposerOwner(session, branch)


def _note_recalled_branch(panel, owner, turn_id) -> None:
    """把旧回合的编辑归属切到新 fork，避免 `_selected_branch` 仍被旧 turn 压住。"""
    if owner is None:
        return
    lane = getattr(panel, "_harness_lane", None)
    note = getattr(lane, "note_recalled_branch", None)
    if callable(note):
        note(owner.session_id, turn_id, owner.branch_id)


def _fill_composer(panel, text, cursor, missing, *, owner=None) -> bool:
    """正文 + 光标进输入区，并**立刻落成本会话草稿**（关窗/换会话/重启都还在）。"""
    setter = getattr(panel, "set_input_text", None)
    if callable(setter):
        setter(text)
    mover = getattr(panel, "_set_composer_cursor", None)
    if callable(mover) and text:
        mover(cursor)
    problem = getattr(panel, '_show_attachment_problem', None)
    if callable(problem) and missing:
        notes = ['撤回时这些附件没能一起带回来，请核对后重新附上。']
        notes.extend(f'· {reason}' for reason in missing)
        problem('\n'.join(notes))
    stash = getattr(panel, "_stash_draft", None)
    stash_for = getattr(panel, "_stash_draft_for_owner", None)
    if owner is not None and callable(stash_for):
        return stash_for(owner) is not False
    if callable(stash):
        return stash() is not False
    return True


def _show_recall_problem(panel, message: str, *, kind: str = "") -> None:
    problem = getattr(panel, "_show_attachment_problem", None)
    if not callable(problem):
        return
    if kind:
        try:
            problem(message, kind=kind)
            return
        except TypeError:
            pass
    problem(message)


def _announce(panel, outcome: RecallOutcome, *, retry_hint: str = "",
              notice: str = "", persistent: bool = False, kind: str = "") -> None:
    """一句回执（R3 才做入口与动效；这里只说事实，三态各自不同）。

    ``retry_hint`` 只换"怎么补写"那半句：两条引擎的补写入口不同（Harness 是"再撤回一次
    同一条"，旧引擎是"下一次提问 / 刷新列表"），说法必须跟着真实入口走。
    """
    flash = getattr(panel, "_flash_attachment_notice", None)
    if outcome.status == STATUS_RESTORED_UNSAVED:
        # 这一句是**持续可见**的问题行：没补写成功，用户得知道。
        if notice:
            text = notice
        else:
            hint = retry_hint or "重启前请再撤回一次同一条，让记录重试写盘。"
            text = ("已撤回这一条，但分支记录没保存："
                    "现在这一版已经在新分支上（不会写回旧分支）；" + hint)
        _show_recall_problem(panel, text, kind=kind)
        return
    if persistent and notice:
        _show_recall_problem(panel, notice, kind=kind)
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
    "attribution_branch",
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
