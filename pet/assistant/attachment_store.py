# -*- coding: utf-8 -*-
"""B1a 附件账本：**每会话一份**的「这一轮发过哪些附件」的事实存储。

为什么单独一份、而不是塞进 `ChatMessage` 或会话 JSON：附件元数据是**旁证**，不是
对话内容。塞进消息形状会让旧版本读到新形状、也会让"重开会话"多出一条不该有的
持久化面。这里沿用补充存储（`turn_journal.SupplementStore`）已经跑熟的纪律：

- 位置：`sessions[-inst]/assistant/attachments/<session_id>.json`（按会话隔离，
  别的会话读不到也串不进来）；剪贴板图快照在同一目录的 `<session_id>.files/` 下。
- 写入：**复用** `turn_journal._supplement_write`（同一条 tmp + `os.replace` 原子替换，
  文件超 256KiB 直接拒绝），不新造第二套写盘。
- 读不懂就不覆盖：文件损坏/版本不认识时 `record` 拒绝写入并如实报原因——
  把别人的记录踩掉比少一条记录更坏。
- 失败**可见但不阻断**：`record` 返回 `accepted=False` + 人话原因，面板照常发送，
  只是把"重试时无法沿用原附件"这件事说出来。
- 有界：最多 `MAX_TURN_RECORDS` 轮；快照按每轮 20MiB 预算（与补充附件同一口径），
  被淘汰的轮次连同快照一起收掉。

**为什么这里存正文与绝对路径**：`TurnJournal` 的纪律是"只记事实、不复制正文"，
但那是**事件流水**的纪律（它要能被单独拿出来诊断）。这里存的是"重做同一件事"
所必需的输入本身——原话 + 源文件引用；与 `SupplementStore` 按原样保存 `display_text`
/ `request_text` 是同一口径。没有原话就只能猜，而猜出来的重试正是本功能要消灭的
东西。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from . import attachment_ref, turn_journal
from .namespace import ASSISTANT_NAMESPACE

log = logging.getLogger(__name__)

#: 目录名（与 `journal` / `supplements` 平级，都在助手根目录下）。
ATTACHMENTS_DIR_NAME = "attachments"
#: 一个会话最多留多少轮的附件记录（与补充条目同一量级）。
MAX_TURN_RECORDS = 16
#: 单轮剪贴板快照的总预算：与补充附件同一个上限口径，不另立一个数。
MAX_TURN_SNAPSHOT_BYTES = turn_journal.MAX_SUPPLEMENT_ATTACHMENT_BYTES
#: 账本文件上限：与补充存储同一条（`_supplement_write` 会用同一个数拒绝）。
MAX_LEDGER_FILE_BYTES = turn_journal.MAX_SUPPLEMENT_FILE_BYTES

READ_OK = "ok"
READ_MISSING = "missing"
READ_CORRUPT = "corrupt"
READ_UNSUPPORTED = "unsupported"
READ_DISABLED = "disabled"

#: 同一进程里的读改写锁：两个回合可能同时写各自的记录（同一会话同一时刻只有一轮）。
_LOCK = threading.Lock()
_GENERATION_LOCK = threading.Lock()
_GENERATIONS: dict[Path, int] = {}


def _invalidate(path):
    if path is not None:
        with _GENERATION_LOCK:
            _GENERATIONS[path] = _GENERATIONS.get(path, 0) + 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def attachments_dir(config, session_id, *, character_id=ASSISTANT_NAMESPACE) -> Path | None:
    """→ 该会话的附件目录；非助手命名空间 / 非法会话 id / 没有配置目录 → ``None``。

    校验**复用** `turn_journal.journal_dir`（命名空间 + 会话 id 形状 + config 目录
    三重门都在那儿），这里只是取它的兄弟目录，不重新实现一套路径规则。
    """
    folder = turn_journal.journal_dir(config, session_id, character_id=character_id)
    if folder is None:
        return None
    return folder.parent.parent / ATTACHMENTS_DIR_NAME


def ledger_path(config, session_id, *, character_id=ASSISTANT_NAMESPACE) -> Path | None:
    folder = attachments_dir(config, session_id, character_id=character_id)
    if folder is None:
        return None
    return folder / f"{turn_journal.safe_dir_name(session_id)}.json"


def snapshots_root(config, session_id, *, character_id=ASSISTANT_NAMESPACE) -> Path | None:
    folder = attachments_dir(config, session_id, character_id=character_id)
    if folder is None:
        return None
    return folder / f"{turn_journal.safe_dir_name(session_id)}.files"


@dataclass(frozen=True)
class TurnAttachments:
    """一轮的附件记录（`refs` 顺序 = 用户当初附上的顺序）。"""

    turn_id: str = ""
    session_id: str = ""
    text: str = ""
    display_text: str = ""
    refs: tuple = ()
    created_at: str = ""
    harness_anchor: tuple[str, ...] = ()
    harness_empty: bool = False

    def to_dict(self) -> dict:
        return {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "text": self.text,
            "display_text": self.display_text,
            "refs": [ref.to_dict() for ref in self.refs],
            "created_at": self.created_at,
            **({"harness_anchor": list(self.harness_anchor)} if self.harness_anchor else {}),
            **({"harness_empty": True} if self.harness_empty else {}),
        }

    def names(self) -> tuple:
        return tuple(str(ref.name or "") for ref in self.refs)


@dataclass(frozen=True)
class RecordResult:
    """`record` 的结果：`accepted` 只表示**账本落盘成功**，与这一轮能不能发无关。"""

    accepted: bool
    code: str = ""
    reason: str = ""
    count: int = 0
    #: 记账成功但有意留痕的事（例如"剪贴板图没留下副本"），面板要如实显示。
    notes: tuple = ()


def _clean_text(value) -> str:
    return str(value or "")


def _read(path: Path) -> tuple[list | None, str]:
    """→ (原始 turns, 状态)。读不懂一律 (None, 原因)，**绝不**返回空列表冒充"没有记录"。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], READ_MISSING
    except (OSError, ValueError, TypeError) as exc:
        log.warning("附件账本读取失败（保留原文件，不覆盖）：%s (%s)", path, type(exc).__name__)
        return None, READ_CORRUPT
    if not isinstance(data, dict) or data.get("version") != 1:
        return None, READ_UNSUPPORTED
    turns = data.get("turns")
    if not isinstance(turns, list):
        return None, READ_CORRUPT
    return turns, READ_OK


def _norm_path(path) -> str:
    """→ 比较用的路径键（大小写/分隔符无关）；空路径或拿不到就空串。"""
    text = str(path or "")
    if not text:
        return ""
    try:
        return os.path.normcase(os.path.abspath(text))
    except (OSError, ValueError):
        return ""


def _parse_turns(raw_turns, session_id: str) -> tuple:
    """→ 只属于**本会话**、形状说得通的记录（别的会话/孤儿引用直接丢掉）。"""
    clean = []
    for raw in raw_turns or ():
        if not isinstance(raw, dict):
            continue
        turn_id = str(raw.get("turn_id") or "").strip()
        owner = str(raw.get("session_id") or "").strip()
        if not turn_id or owner != session_id:
            # 无属主 / 属主不是本会话：不认（孤儿引用不许串到别的会话）。
            continue
        refs = raw.get("refs")
        if not isinstance(refs, list):
            continue
        anchor = raw.get("harness_anchor")
        if not isinstance(anchor, list) or len(anchor) != 5 or not all(
                isinstance(part, str) and part for part in anchor):
            anchor = ()
        clean.append(TurnAttachments(
            turn_id=turn_id,
            harness_anchor=tuple(anchor),
            harness_empty=raw.get("harness_empty") is True and not refs,
            session_id=owner,
            text=_clean_text(raw.get("text")),
            display_text=_clean_text(raw.get("display_text")),
            refs=tuple(attachment_ref.AttachmentRef.from_dict(ref) for ref in refs),
            created_at=_clean_text(raw.get("created_at")),
        ))
    return tuple(clean)


def harness_anchor(identity, turn_id) -> tuple[str, ...]:
    if identity is None or not turn_id:
        return ()
    scope = tuple(getattr(identity, key, '') for key in (
        'profile_id', 'backend_id', 'session_id', 'branch_id'))
    return (*scope, turn_id) if all(scope) else ()


class AttachmentLedger:
    """一个会话的附件账本（读写都是**这个会话自己的**那份文件）。"""

    def __init__(self, config, session_id, *, character_id=ASSISTANT_NAMESPACE):
        self.session_id = str(session_id or "")
        self.character_id = str(character_id or ASSISTANT_NAMESPACE)
        self.path = ledger_path(config, self.session_id, character_id=self.character_id)
        self.files_root = snapshots_root(config, self.session_id, character_id=self.character_id)
        self.enabled = self.path is not None
        with _GENERATION_LOCK:
            self.generation = _GENERATIONS.get(self.path, 0)

    def is_current(self):
        with _GENERATION_LOCK:
            return self.generation == _GENERATIONS.get(self.path, 0)

    # ------------------------------------------------------------ 读
    @property
    def state_hint(self) -> str:
        return READ_OK if self.enabled else READ_DISABLED

    def turns(self) -> tuple:
        """→ 本会话的记录（按写入顺序，最旧在前）。读不懂时返回空元组。"""
        turns, _state = self._load()
        return turns or ()

    def _load(self) -> tuple[tuple | None, str]:
        if self.path is None:
            return None, READ_DISABLED
        raw, state = _read(self.path)
        if raw is None:
            return None, state
        return _parse_turns(raw, self.session_id), state

    def lookup(self, display_text) -> tuple[TurnAttachments | None, str]:
        """→ (这一轮, 状态)。按 `display_text` 匹配**最近**一条记录。

        为什么按落盘那句匹配：重试的入口是屏上最后一格用户气泡，它保存的就是
        `display_text`；用它当键，纯文字轮永远匹配不到（于是走今天的老路径）。
        """
        turns, state = self._load()
        if turns is None:
            return None, state
        key = str(display_text or "").strip()
        if key:
            for turn in reversed(turns):
                if turn.display_text.strip() == key:
                    return turn, READ_OK
        return None, state

    def latest_for(self, display_text) -> TurnAttachments | None:
        """→ 与这句落盘正文对应的最近一轮（没有/读不懂 → None）。"""
        turn, _state = self.lookup(display_text)
        return turn

    def lookup_harness(self, anchor: tuple[str, ...]) -> tuple[TurnAttachments | None, bool]:
        if len(anchor) != 5 or not all(anchor):
            return None, False
        turns, state = self._load()
        if turns is None or state not in (READ_OK, READ_MISSING):
            return None, False
        matches = [turn for turn in turns if turn.harness_anchor == anchor]
        if len(matches) == 1:
            return matches[0], True
        return None, False

    def bind_harness(self, turn_id: str, anchor: tuple[str, ...], *, confirmed_empty=False) -> bool:
        if self.path is None or len(anchor) != 5 or not all(anchor):
            return False
        with _LOCK:
            if not self.is_current():
                return False
            rows, _ = _read(self.path)
            if rows is None:
                return False
            matches = [row for row in rows if isinstance(row, dict)
                       and row.get("turn_id") == turn_id and row.get("session_id") == self.session_id]
            if not matches and confirmed_empty:
                row = TurnAttachments(turn_id=turn_id, session_id=self.session_id,
                                      harness_anchor=anchor, harness_empty=True, created_at=_now()).to_dict()
                fitted = self._fit([*rows, row])
                return bool(fitted) and turn_journal._supplement_write(
                    self.path, {"version": 1, "turns": fitted})
            if len(matches) != 1 or (confirmed_empty and matches[0].get("refs")):
                return False
            previous = matches[0].get("harness_anchor")
            if previous is not None and previous != list(anchor):
                return False
            matches[0]["harness_anchor"] = list(anchor)
            return turn_journal._supplement_write(self.path, {"version": 1, "turns": rows})

    # ------------------------------------------------------------ 写
    def record(self, *, turn_id: str, text: str, display_text: str, paths,
               staged=None, prior_refs=()) -> RecordResult:
        """把这一轮的附件落成 `AttachmentRef` 列表并**原子**写盘。

        `accepted=False` 只说明"账本没记下"，不代表这一轮不能发：面板照常发送，
        再把原因贴成持续可见的提示（重试时无法沿用原附件）。

        `staged` 是这一轮的 `harness_attachments.StageResult`（D4.5-A11）。给了就把
        "副本那份事实"（工作区相对路径 / 副本 digest / 副本大小 / 当时的工作区根）跟
        源文件那份**一起**记下来；没给（headless、旧调用方）就只记源文件那份，副本字段
        留空 = 未知——**绝不**事后拿磁盘现状补算。

        `prior_refs` 是「重试」时被重做的那一轮的引用：重试后的新回合仍然是**同一份
        附件**，所以粘贴图这类临时物化的附件不能因为这次的路径是快照文件就退化成普通
        文件（身份、`transient`、快照语义都要跟着走）。
        """
        if self.path is None:
            return RecordResult(
                False, READ_DISABLED,
                reason="没有可用的助手目录，附件记录没能保存（重试时无法沿用原附件）")
        wanted = [Path(str(path)) for path in (paths or ()) if str(path or "").strip()]
        if not wanted:
            return RecordResult(True, count=0)
        with _LOCK:
            if not self.is_current():
                return RecordResult(False, "ledger_invalidated", reason="附件准备已被清理作废")
            raw, state = _read(self.path)
            if raw is None:
                return RecordResult(
                    False, state,
                    reason="附件记录读不懂（已保留原文件，没有覆盖）；这一轮照常发送，"
                           "但重试时无法沿用原附件")
            # 磁盘上此刻有效的记录：写失败时按它保留快照，**不许**因为一次失败的写
            # 把已有记录的副本一起收掉。
            on_disk = self._turn_ids(raw)
            items = [item for item in raw
                     if isinstance(item, dict)
                     and str(item.get("turn_id") or "").strip() != str(turn_id or "").strip()]
            refs, notes = self._build_refs(turn_id, wanted, staged=staged, prior=prior_refs)
            items.append(TurnAttachments(
                turn_id=str(turn_id or "").strip(),
                session_id=self.session_id,
                text=_clean_text(text),
                display_text=_clean_text(display_text),
                refs=tuple(refs),
                created_at=_now(),
            ).to_dict())
            fitted = self._fit(items)
            if not fitted:
                self._prune_snapshots(keep=on_disk)
                return RecordResult(
                    False, "ledger_too_large",
                    reason="这一轮的正文太长，附件记录放不进有界账本；这一轮照常发送，"
                           "但重试时无法沿用原附件")
            if not turn_journal._supplement_write(
                    self.path, {"version": 1, "turns": fitted}):
                self._prune_snapshots(keep=on_disk)
                return RecordResult(
                    False, "ledger_write_failed",
                    reason="附件记录写盘失败（目录不可写或文件超限）；这一轮照常发送，"
                           "但重试时无法沿用原附件")
            self._prune_snapshots(keep=self._turn_ids(fitted))
            return RecordResult(True, count=len(refs), notes=tuple(notes))

    @staticmethod
    def _turn_ids(items) -> tuple:
        return tuple(str(item.get("turn_id") or "") for item in items if isinstance(item, dict))

    @staticmethod
    def _fit(items) -> list:
        """→ 放得下的记录。**有界**：先按轮数截断，再按文件大小截断（最旧的先走）。"""
        kept = list(items)[-MAX_TURN_RECORDS:]
        while kept:
            body = json.dumps({"version": 1, "turns": kept}, ensure_ascii=False, indent=1) + "\n"
            if len(body.encode("utf-8")) <= MAX_LEDGER_FILE_BYTES:
                return kept
            kept.pop(0)
        return []

    # ------------------------------------------------------------ 快照
    @staticmethod
    def _staged_index(staged) -> tuple[dict, str]:
        """→ (源路径归一化 → StagedFile, 工作区根)。

        归一化用 `normcase(abspath())`：Windows 上大小写与分隔符不同不该让"这一份就是
        那一份"丢失（丢了的后果是副本 provenance 变成未知）。
        """
        root = str(getattr(staged, "root", "") or "")
        index: dict = {}
        for entry in (getattr(staged, "files", ()) or ()):
            source = str(getattr(entry, "source", "") or "")
            if not source:
                continue
            key = _norm_path(source)
            if not key:
                continue
            index[key] = entry
        return index, root

    @staticmethod
    def _prior_index(prior) -> dict:
        """→ 重试前那一轮的引用，按**它这次被挂回来的路径**建索引。

        路径归一化与 `_staged_index` 同一口径：大小写/分隔符不同不该让"这一份就是
        那一份"丢失（丢了的后果是快照身份退化成普通文件）。
        """
        index: dict = {}
        for ref in prior or ():
            raw = str(getattr(ref, "retry_path", lambda: "")() or "")
            if not raw:
                continue
            key = _norm_path(raw)
            if not key:
                continue
            index[key] = ref
        return index

    def _build_refs(self, turn_id: str, paths, *, staged=None, prior=()) -> tuple[list, list]:
        """→ (refs, notes)。剪贴板图**复制**一份自己的快照，普通文件只存引用。

        D4.5-A11：源文件那份（`make_ref`）与 staged 副本那份（`staged_*`）**各记各的**，
        谁也不冒充谁；副本只在真有那一份时才写。

        `prior`（重试那一轮的引用）只影响**身份**：模板说是临时物化的，这一次照样按
        快照记（`transient=True`、`path=""`），名字/类型/MIME/`file_id` 沿用模板，
        快照落到新回合自己的目录里（旧轮次被淘汰也带不走这一份）。
        """
        try:
            from ..chat.attachments import is_clipboard_cache_file
        except Exception:  # noqa: BLE001 - 精简构建里没有 chat 包：一律按普通文件
            is_clipboard_cache_file = lambda _p: False  # noqa: E731
        turn_dir = None
        if self.files_root is not None:
            # 目录名要过一遍 `safe_dir_name`：回合 id 是 namespaced 的（`turn:<hex>`），
            # 冒号在 Windows 文件名里非法 —— 直接拿它当目录名会让**每一条剪贴板附件的
            # 副本都建不出来**（`mkdir` 抛 OSError → 引用变成"临时副本没有留下"），
            # 于是"撤回/重试时把那张图挂回来"永远失败。`:` 映射成 `~` 与 journal 同一份规则。
            turn_dir = self.files_root / (turn_journal.safe_dir_name(
                str(turn_id or "").strip() or "turn"))
        budget = [MAX_TURN_SNAPSHOT_BYTES]
        staged_index, staged_root = self._staged_index(staged)
        prior_index = self._prior_index(prior)
        refs: list = []
        notes: list = []

        def with_staged(ref, source_path):
            """把副本那份事实贴上去（没有就原样返回：未知，不补算）。"""
            key = _norm_path(source_path)
            entry = staged_index.get(key) if key else None
            if entry is None:
                return ref
            relative = str(getattr(entry, "relative", "") or "")
            digest = str(getattr(entry, "digest", "") or "")
            size = max(0, int(getattr(entry, "size", 0) or 0))
            if not relative and not digest:
                return ref
            return replace(
                ref,
                staged_path=relative,
                staged_digest=digest,
                staged_size=size,
                staged_root=staged_root,
            )

        for index, path in enumerate(paths):
            template = prior_index.get(_norm_path(path))
            transient = bool(getattr(template, "transient", False)) or bool(
                is_clipboard_cache_file(path))
            if not transient:
                refs.append(with_staged(attachment_ref.make_ref(path), path))
                continue
            name = str(getattr(template, "name", "") or path.name)
            kind = str(getattr(template, "kind", "") or attachment_ref.classify(path))
            stored = self._snapshot(path, turn_dir, index, budget) if turn_dir is not None else ""
            if not stored:
                notes.append(f"{name} 没能留下副本，重试时无法沿用")
                refs.append(with_staged(attachment_ref.AttachmentRef(
                    name=name, kind=kind, transient=True, legacy=False), path))
                continue
            refs.append(with_staged(attachment_ref.AttachmentRef(
                name=name,
                kind=kind,
                digest=attachment_ref.digest_of(stored),
                stored_path=str(stored),
                transient=True,
                size=_size_of(stored),
                mime=str(getattr(template, "mime", "") or ""),
                mime_source=str(getattr(template, "mime_source", "") or ""),
                file_id=str(getattr(template, "file_id", "") or ""),
            ), path))
        return refs, notes

    def _snapshot(self, path: Path, turn_dir: Path, index: int, budget: list) -> str:
        """给这一轮留一份**自己的**快照（重试的源是上一轮快照时也要复制一份）。

        `_copy_attachment` 只在源是剪贴板缓存时才复制；重试时源是上一轮自己的快照，
        它原样返回。这一轮要的是自己那份——上一轮被淘汰时不能连带收走别人还在引用的
        文件，所以这里补一次复制，并走同一份预算。
        """
        try:
            made = turn_journal._copy_attachment(path, turn_dir, "", int(index), budget)
        except OSError:
            return ""
        if not made:
            return ""
        try:
            stored = Path(str(made.get("path") or ""))
        except (OSError, ValueError):
            return ""
        if stored == path:
            try:
                size = path.stat().st_size
            except OSError:
                return ""
            if budget[0] <= 0 or size > budget[0]:
                return ""
            try:
                turn_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, turn_dir / path.name)
            except OSError:
                return ""
            budget[0] -= size
            copy = turn_dir / path.name
            return str(copy) if copy.is_file() else ""
        # `_copy_attachment` 会在名字前加序号；快照改回原名，这样重试重新拼出来的
        # `display_text`（"附件：<name>"）与当初那一轮一字不差。
        target = turn_dir / path.name
        if stored != target:
            try:
                os.replace(stored, target)
            except OSError:
                pass  # 改不了名不影响可用性：这个路径本身就是一份有效快照
        for candidate in (target, stored):
            try:
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                continue
        return ""

    def _prune_snapshots(self, *, keep) -> None:
        """收掉被淘汰轮次的快照（尽力而为：只动我们自己目录下、不是链接的子项）。"""
        if self.files_root is None:
            return
        try:
            if not self.files_root.is_dir():
                return
            root = self.files_root.resolve()
        except OSError:
            return
        # keep 集与目录名必须过**同一套**命名规则：快照目录用的是 `safe_dir_name(turn_id)`
        # （冒号在 Windows 文件名里非法），这里若仍拿原始 turn_id 比，每一轮的快照都会
        # 被当成"被淘汰的旧轮次"当场删掉。
        keep_names = {turn_journal.safe_dir_name(str(name)) for name in (keep or ()) if str(name)}
        try:
            entries = list(os.scandir(self.files_root))
        except OSError:
            return
        for entry in entries:
            if entry.name in keep_names:
                continue
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if Path(entry.path).resolve().parent != root:
                    continue
                shutil.rmtree(entry.path, ignore_errors=True)
            except OSError:
                continue


# ---------------------------------------------------------------- 生命周期（D4.5-A11）
@dataclass(frozen=True)
class DiscardResult:
    """一次"把附件连同它的副本一起收掉"的结论（面板/headless 都读这一份）。

    `ok` 只表示**没有删不掉的东西**；`removed_dirs` 是实际删掉的回合目录（绝对路径），
    `freed_bytes` 是这些目录里文件字节之和（与采样用的是同一个 `tree_size`）。
    """

    ok: bool
    removed_dirs: tuple = ()
    freed_bytes: int = 0
    ledger_removed: bool = False
    snapshots_removed: bool = False
    problems: tuple = ()

    @property
    def removed_count(self) -> int:
        return len(self.removed_dirs)


def _human_bytes(count: int) -> str:
    size = float(max(0, int(count)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _named_subject(display_text) -> str:
    """→ 拒绝理由里的附件主语（`甲、乙：`）；上屏没点名附件 → 空串。"""
    names = attachment_ref.display_names(display_text)
    return "、".join(names) + "：" if names else ""


def retry_record(ledgers, display_text) -> tuple:
    """在**这一会话的几本账**里找"这句落盘正文是哪一轮"→ (记录 | None, 拒绝理由 | "")。

    为什么要多本：Harness 回合把账记在 `session:<token>` 名下，更早的进程内回合记在产品
    会话 id 名下——**同一条会话的两个键**（见 `harness_lane.attachment_ledger_keys`）。先当前
    身份那本、再旧写法那本；"读不懂"当场收口，绝不退成"这轮没有附件"（那会让重试静默
    丢掉附件）。

    **上屏点名了附件、账本里却没有**同样是拒绝理由，不是"纯文字轮"：记账失败、账本被
    删掉、换了引擎读不到对方那本账，都不能让一次重试悄悄换成纯文字。
    """
    for ledger in ledgers:
        if not ledger.enabled:
            continue
        try:
            turn, state = ledger.lookup(display_text=display_text)
        except Exception:  # noqa: BLE001 - 读账本失败不许猜
            log.exception("附件账本读取失败")
            return None, (f"{_named_subject(display_text)}附件记录读不出来，没法确认这一轮用的是"
                          "哪份附件；请重新附上文件后再发一次")
        if state in (READ_CORRUPT, READ_UNSUPPORTED):
            return None, (f"{_named_subject(display_text)}附件记录读不出来（文件损坏或被改过），"
                          "没法确认这一轮用的是哪份附件；请重新附上文件后再发一次")
        if turn is not None:
            return turn, ""
    names = attachment_ref.display_names(display_text)
    if names:
        return None, (f"{'、'.join(names)}：这一轮发过附件，但它的附件记录已经找不到；"
                      "不能确认还是原来那一份，请重新附上文件后再发一次")
    return None, ""


def _staged_roots(records) -> dict:
    """→ {工作区根: [回合 id…]}（按记录里的 `staged_root` 分组，不猜当前配置）。"""
    grouped: dict = {}
    for record in records or ():
        for ref in record.refs:
            root = str(getattr(ref, "staged_root", "") or "")
            if not root:
                continue
            bucket = grouped.setdefault(root, [])
            if record.turn_id not in bucket:
                bucket.append(record.turn_id)
    return grouped


def _drop_staged(records) -> tuple[list, int, list]:
    """按记录里的工作区根收副本 → (删掉的目录, 释放字节, 问题)。"""
    from . import harness_attachments as stage_mod

    removed: list = []
    freed = 0
    problems: list = []
    for root, turn_ids in _staged_roots(records).items():
        outcome = stage_mod.discard(root, turn_ids)
        removed.extend(outcome.removed)
        freed += int(outcome.freed_bytes)
        problems.extend(outcome.problems)
    return removed, freed, problems


def discard_turns(config, session_id, turn_ids, *,
                  character_id=ASSISTANT_NAMESPACE) -> DiscardResult:
    _invalidate(ledger_path(config, session_id, character_id=character_id))
    with _LOCK:
        return _discard_turns(config, session_id, turn_ids, character_id=character_id)


def _discard_turns(config, session_id, turn_ids, *, character_id) -> DiscardResult:
    """收走**点名的那几轮**的 staged 副本，并从账本里删掉它们的记录。

    这是"回合没了"的唯一原语：会话删除与清空对话都调它。别的回合、别的会话、账本里
    没记过的目录一律不碰（副本只按账本里记下的工作区根去找，不按当前配置猜）。
    """
    wanted = [str(turn_id or "").strip() for turn_id in (turn_ids or ())]
    wanted = [turn_id for turn_id in wanted if turn_id]
    ledger = AttachmentLedger(config, session_id, character_id=character_id)
    if not wanted:
        return DiscardResult(True)
    raw, state = ledger._load()
    if raw is None:
        # 账本读不懂 = 不知道副本在哪 = 不能猜着删。如实报，保留原文件。
        return DiscardResult(
            False, problems=(f"附件账本读不懂（{state}）：没有删除任何副本，也没有改动账本",))
    targets = [record for record in raw if record.turn_id in wanted]
    removed, freed, problems = _drop_staged(targets)
    remaining = [record for record in raw if record.turn_id not in wanted]
    ledger_removed = False
    if len(remaining) != len(raw):
        items = [record.to_dict() for record in remaining]
        if remaining:
            ok = turn_journal._supplement_write(ledger.path, {"version": 1, "turns": items})
        else:
            ok = _unlink(ledger.path)
        if not ok:
            problems.append("账本没能改写成剩下的记录（原文件保留）")
        ledger_removed = not remaining
        ledger._prune_snapshots(keep=[record.turn_id for record in remaining])
    return DiscardResult(not problems, tuple(removed), freed, ledger_removed, False,
                         tuple(problems))


def invalidate_session(config, session_id, *, character_id=ASSISTANT_NAMESPACE):
    _invalidate(ledger_path(config, session_id, character_id=character_id))


def discard_session(config, session_id, *, character_id=ASSISTANT_NAMESPACE) -> DiscardResult:
    invalidate_session(config, session_id, character_id=character_id)
    with _LOCK:
        return _discard_session(config, session_id, character_id=character_id)


def _discard_session(config, session_id, *, character_id) -> DiscardResult:
    """收走**这个会话**的全部附件副本、账本文件与剪贴板快照。

    幂等：会话本来就没有附件（或已经删过一次）→ `ok=True`、删 0 个、0 问题。
    """
    ledger = AttachmentLedger(config, session_id, character_id=character_id)
    records, state = ledger._load()
    if records is None:
        return DiscardResult(False, problems=(f"附件账本读不懂（{state}）：未删除原文件",))
    removed, freed, problems = _drop_staged(records)
    ledger_removed = False
    if ledger.path is not None and ledger.path.exists():
        ledger_removed = _unlink(ledger.path)
        if not ledger_removed:
            problems.append("附件账本文件没能删掉")
    snapshots_removed = False
    if ledger.files_root is not None and ledger.files_root.exists():
        # 快照也是我们留在盘上的字节：释放量要把它算进去（用户关心的是"总共少了多少"）。
        from . import harness_attachments as stage_mod

        _files, snapshot_bytes = stage_mod.tree_size(ledger.files_root)
        snapshots_removed = _rmtree(ledger.files_root)
        if snapshots_removed:
            freed += int(snapshot_bytes)
        else:
            problems.append("剪贴板快照目录没能删掉")
    return DiscardResult(not problems, tuple(removed), freed, ledger_removed,
                         snapshots_removed, tuple(problems))


def _unlink(path) -> bool:
    try:
        Path(str(path)).unlink()
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _rmtree(path) -> bool:
    try:
        shutil.rmtree(str(path))
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def provenance_report(config, session_id, *, character_id=ASSISTANT_NAMESPACE) -> list:
    """→ 该会话每条附件引用的**只读**事实，按轮次顺序展开（面板与 headless 共用）。

    键名是 wiring 口径（camelCase），与 headless 的 JSON Lines 一致；没有副本那份就留
    空串/0（= 未知），不拿磁盘现状补算。
    """
    rows: list = []
    for record in AttachmentLedger(config, session_id, character_id=character_id).turns():
        for ref in record.refs:
            rows.append({
                "turnId": str(record.turn_id or ""),
                "name": str(ref.name or ""),
                "kind": str(ref.kind or ""),
                "fileId": str(ref.file_id or ""),
                "size": int(ref.size or 0),
                "sourcePath": str(ref.path or ""),
                "sourceDigest": str(ref.digest or ""),
                "stagedPath": str(ref.staged_path or ""),
                "stagedDigest": str(ref.staged_digest or ""),
                "stagedSize": int(ref.staged_size or 0),
                "stagedRoot": str(ref.staged_root or ""),
                "mime": str(ref.mime or ""),
                "mimeSource": str(ref.mime_source or ""),
                "verifiable": bool(ref.verifiable),
            })
    return rows


def _size_of(path) -> int:
    try:
        return max(0, int(Path(str(path)).stat().st_size))
    except (OSError, ValueError):
        return 0


__all__ = [
    "ATTACHMENTS_DIR_NAME",
    "AttachmentLedger",
    "DiscardResult",
    "discard_session",
    "discard_turns",
    "provenance_report",
    "MAX_LEDGER_FILE_BYTES",
    "MAX_TURN_RECORDS",
    "MAX_TURN_SNAPSHOT_BYTES",
    "READ_CORRUPT",
    "READ_DISABLED",
    "READ_MISSING",
    "READ_OK",
    "READ_UNSUPPORTED",
    "RecordResult",
    "TurnAttachments",
    "attachments_dir",
    "ledger_path",
    "snapshots_root",
]
