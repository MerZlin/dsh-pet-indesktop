# -*- coding: utf-8 -*-
"""B1b 草稿存储：**每会话一份**的「输入区里还没发出去的东西」。

**要解决的问题**：切会话、关窗、发送失败之后，输入区里打了一半的字和挂着的附件
凭空消失。用户没有"撤销"，也没有任何地方能找回来——这是本功能之前最贵的静默丢数据。

本模块只做**存储**（纯逻辑，无 Qt 依赖）：

- 位置：`sessions[-<inst>]/assistant/drafts/<session_id>.json`。路径校验**复用**
  `turn_journal.journal_dir`（命名空间 / 会话 id 形状 / config 目录三重门都在那儿），
  这里只取它的兄弟目录，不另立一套路径规则；别的会话读不到也串不进来。
- 归属索引：分支哈希键（`session_id != owner_session_id` 或 `branch_id` 非空）写盘成功后
  登记到 `drafts/.owners/<sha256(owner_session_id)>.json`，删除线上会话时按索引清理该
  会话全部分支草稿；每条 `(owner, branch)` 都必须等于 `ComposerOwner.draft_key`，错属、
  空分支或合法/非法混排时整份索引不可信，零删除并保留原索引作证据。索引缺失/损坏时不扫
  目录、不猜哈希；损坏/不支持的索引写入 fail-closed（不覆盖原文件），草稿正文照常保存并
  在 `notes` 里明确区分“正文已保存”与“归属索引未更新”。旧引擎本地键
  （`key == owner_session_id` 且无分支）仍按本地键直接清，不额外写盘。
- 写盘：**复用** `turn_journal._supplement_write`（同一条 tmp + `os.replace` 原子替换，
  单文件上限同一个数），不新造第二套。
- 内容：`{version, session_id, text, cursor_pos, attachments, updated_at, truncated}`；
  `attachments` 直接用 B1a 的 `AttachmentRef.to_dict()/from_dict()`，指纹口径不漂。
- 读不懂就**报出来**（`READ_CORRUPT` / `READ_UNSUPPORTED` + 一句人话），绝不当成
  "空草稿"——把它当空草稿，下一次保存就把用户的字踩实了。写盘可以替换坏文件
  （否则这一会话从此再也存不了草稿），但替换前先留一份 `<name>.corrupt` 底，
  不是静默覆盖。
- 失败**可见但不阻断**：`write` 返回 `ok=False` + 原因，调用方照常打字、照常发送。
- 有界：正文 `MAX_DRAFT_TEXT_BYTES`（UTF-8 字节），附件 `MAX_DRAFT_ATTACHMENTS` 条，
  整份文件不超过 `MAX_DRAFT_FILE_BYTES`。超了**看得见**地截断，不静默丢。

**为什么这里存正文**（与 `turn_journal` "只记事实、不复制正文"的纪律不冲突）：
journal 是事件流水，要能被单独拿出来诊断；草稿就是输入本身，没有正文就没有草稿
可恢复。这与 `SupplementStore` 按原样保存 `display_text` / `request_text` 同一口径。

**为什么不复制附件的快照**（与附件账本不同）：账本记的是"已经发出去的一轮"，那轮的
剪贴板临时文件发完就收回，所以必须自己留一份；草稿是**还没发**的输入，源文件此刻
就在原地，多复制一份只是把 20MiB 级的副本挂在磁盘上。代价是：源文件在恢复之前被删/
被改，那个附件就恢复不了——这正是我们要如实告诉用户的事（`resolve` → 丢弃 + 提示），
而不是拿一份旧副本假装还是原样。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import attachment_ref, turn_journal
from .namespace import ASSISTANT_NAMESPACE
from .turn_queue import ComposerOwner

log = logging.getLogger(__name__)

#: 目录名（与 `journal` / `attachments` / `supplements` 平级）。
DRAFTS_DIR_NAME = "drafts"
#: 归属索引目录名（与草稿文件同在 `drafts/` 下；按 owner session id 分文件）。
OWNERS_DIR_NAME = ".owners"
#: 归属索引格式版本。
OWNER_INDEX_VERSION = 1
#: 整份草稿文件上限：与补充存储同一条（`_supplement_write` 用同一个数拒绝）。
MAX_DRAFT_FILE_BYTES = turn_journal.MAX_SUPPLEMENT_FILE_BYTES
#: 正文预算（UTF-8 字节）。留 128KiB 余量给 JSON 骨架与附件引用，
#: 保证正文在预算内时整份文件一定塞得进 `MAX_DRAFT_FILE_BYTES`。
MAX_DRAFT_TEXT_BYTES = 128 * 1024
#: 一份草稿最多记多少个附件（与附件托盘的 10 个上限相比留足余量，只是防御性上限）。
MAX_DRAFT_ATTACHMENTS = 32
#: 坏文件留底的后缀：`<session_id>.corrupt`（只保留最近一份）。
CORRUPT_BACKUP_SUFFIX = ".corrupt"

READ_OK = "ok"
READ_MISSING = "missing"
READ_CORRUPT = "corrupt"
READ_UNSUPPORTED = "unsupported"
READ_DISABLED = "disabled"

#: 同一进程里多个 store 可能同时登记/清理归属索引：读改写必须串行。
_OWNER_INDEX_LOCK = threading.RLock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 路径
def drafts_dir(config, session_id, *, character_id=ASSISTANT_NAMESPACE) -> Path | None:
    """→ 该会话的草稿目录；非助手命名空间 / 非法会话 id / 没有配置目录 → ``None``。"""
    folder = turn_journal.journal_dir(config, session_id, character_id=character_id)
    if folder is None:
        return None
    return folder.parent.parent / DRAFTS_DIR_NAME


def draft_path(config, session_id, *, character_id=ASSISTANT_NAMESPACE) -> Path | None:
    folder = drafts_dir(config, session_id, character_id=character_id)
    if folder is None:
        return None
    return folder / f"{session_id}.json"


def _owner_index_path_in(folder: Path, owner_session_id: str) -> Path:
    owner = str(owner_session_id or "")
    digest = hashlib.sha256(owner.encode("utf-8")).hexdigest()
    return folder / OWNERS_DIR_NAME / f"{digest}.json"


def owner_index_path(config, owner_session_id, *,
                     character_id=ASSISTANT_NAMESPACE) -> Path | None:
    """→ 某个会话的草稿归属索引路径；没有可用助手目录 / 非法 id → ``None``。

    索引按 **owner session id** 分文件（文件名是它的 sha256），所以清理一个线上会话
    不需要扫描 `drafts/`，也不需要从哈希草稿键反推它属于哪个会话/分支。
    """
    folder = drafts_dir(config, owner_session_id, character_id=character_id)
    if folder is None:
        return None
    return _owner_index_path_in(folder, owner_session_id)


# ---------------------------------------------------------------- 数据形状
@dataclass(frozen=True)
class Draft:
    """一份草稿：文字 + 光标 + 附件引用 + 落盘时间 + 是否被截断过。"""

    text: str = ""
    cursor_pos: int = 0
    refs: tuple = ()
    updated_at: str = ""
    truncated: bool = False

    def has_content(self) -> bool:
        """有没有东西值得恢复（只有附件没有文字也算）。"""
        return bool(self.text) or bool(self.refs)


@dataclass(frozen=True)
class DraftRead:
    """一次读取：`state` 是结论，`draft` 只在 `READ_OK` 时非空。"""

    state: str
    draft: Draft | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.state == READ_OK and self.draft is not None


@dataclass(frozen=True)
class DraftWrite:
    """一次写入：`ok` 只表示**落盘成功**；`saved=False` = 输入区是空的，草稿被清掉。

    ``reason`` 是**原因从句**（"为什么没存下来"），**不自带状态词、不带冒号**：那句
    「草稿没能保存」与它后面那个冒号由 `terminal_report.draft_failed_text` 拼一次。
    本模块再说一遍就会让用户看到两次「草稿没能保存」+ 两个冒号
    （`tests/test_assistant_draft_store.py::test_every_write_failure_reason_is_a_clause_and_never_repeats_the_state_word`）。
    """

    ok: bool
    code: str = ""
    reason: str = ""
    saved: bool = False
    truncated: bool = False
    cursor_pos: int = 0
    #: 落盘成功但有意留痕的事（例如"上一份坏文件已留底""正文太长被截断"）。
    notes: tuple = ()


@dataclass(frozen=True)
class SessionDraftClear:
    """按归属清理一个会话的全部草稿：删了哪些键、哪些没删成、索引状态。"""

    ok: bool
    removed: int = 0
    removed_keys: tuple = ()
    failed_keys: tuple = ()
    index_state: str = READ_OK
    reason: str = ""


def utf16_length(text: str) -> int:
    """Qt 光标 / 文档位置的单位：UTF-16 code units（BMP 1，代理对 2）。"""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in str(text or ""))


def utf16_clamp_cursor(value, text: str) -> int:
    """把光标夹进 `[0, utf16_length(text)]` 并落在字符边界上。

    落点是 Qt 的 UTF-16 下标；代理对中间（`甲🐟` 的 2）不是合法光标位，
    退到该字符起点，绝不把光标留在代理对里。
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 0
    number = max(0, number)
    units = 0
    for ch in str(text or ""):
        width = 2 if ord(ch) > 0xFFFF else 1
        if number < units + width:
            return units
        units += width
    return units


def _as_cursor(value, text: str) -> int:
    """光标夹进这份文字的 UTF-16 范围，落盘的位置永远指向**这份文字里**的一个边界。"""
    return utf16_clamp_cursor(value, text)


def _ref_payload(refs) -> list:
    """→ 可落盘的引用列表（只认 `AttachmentRef` 形状，旧形状按兼容读处理）。"""
    payload = []
    for raw in list(refs or ())[:MAX_DRAFT_ATTACHMENTS]:
        if isinstance(raw, attachment_ref.AttachmentRef):
            payload.append(raw.to_dict())
        else:
            payload.append(attachment_ref.AttachmentRef.from_dict(raw).to_dict())
    return payload


def _parse_refs(raw_refs) -> tuple:
    if not isinstance(raw_refs, list):
        return ()
    return tuple(
        attachment_ref.AttachmentRef.from_dict(item)
        for item in raw_refs[:MAX_DRAFT_ATTACHMENTS])


def _prefix_by_bytes(text: str, limit: int) -> str:
    """按 UTF-8 字节截前缀，且**不切断多字节字符**（不截半个代理对或半个码点）。"""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    raw = raw[:max(0, int(limit))]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return raw[:exc.start].decode("utf-8")


def _body(text: str, cursor_pos: int, refs_payload: list, truncated: bool,
          session_id: str) -> dict:
    return {
        "version": 1,
        "session_id": session_id,
        "text": text,
        "cursor_pos": cursor_pos,
        "attachments": list(refs_payload),
        "updated_at": _now(),
        "truncated": bool(truncated),
    }


def _body_size(body: dict) -> int:
    try:
        return len((json.dumps(body, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
    except (TypeError, ValueError):  # pragma: no cover - 形状由本模块保证
        return MAX_DRAFT_FILE_BYTES + 1


def _read_file(path: Path) -> tuple[dict | None, str, str]:
    """→ (原始对象 | None, 状态, 一句人话原因)。**绝不**用空对象冒充"没有草稿"。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, READ_MISSING, ""
    except (OSError, ValueError, TypeError) as exc:
        log.warning("草稿读取失败（保留原文件）：%s (%s)", path, type(exc).__name__)
        return None, READ_CORRUPT, "草稿文件读不出来（路径或读写权限有问题），原文件已保留"
    try:
        data = json.loads(raw)
    except ValueError:
        return None, READ_CORRUPT, "草稿文件损坏（不是一个完整的 JSON），原文件已保留"
    if not isinstance(data, dict):
        return None, READ_CORRUPT, "草稿文件损坏（内容不是一个对象），原文件已保留"
    if data.get("version") != 1:
        return None, READ_UNSUPPORTED, "草稿文件是别的版本写的，读不懂（原文件已保留）"
    return data, READ_OK, ""


def _validate_owner_entries(owner_session_id: str, raw_entries: dict) -> tuple[dict | None, str, str]:
    """逐条核对 `(owner, branch) -> ComposerOwner.draft_key`；任一条不可信就整份无效。"""
    owner = str(owner_session_id or "")
    entries = {}
    for branch, key in raw_entries.items():
        if (not isinstance(branch, str) or not branch.strip()
                or not isinstance(key, str) or not key):
            return None, READ_CORRUPT, "草稿归属索引损坏（条目形状不对），原文件已保留"
        if key != ComposerOwner(owner, branch).draft_key:
            return None, READ_CORRUPT, "草稿归属索引损坏（条目的归属对不上），原文件已保留"
        entries[branch] = key
    return entries, READ_OK, ""


def _read_owner_index(path: Path, owner_session_id: str) -> tuple[dict | None, str, str]:
    """→ (branch→draft_key | None, 状态, 原因)。索引坏了/条目错属时**绝不**当空索引。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, READ_MISSING, ""
    except (OSError, ValueError, TypeError) as exc:
        log.warning("草稿归属索引读取失败（保留原文件）：%s (%s)", path, type(exc).__name__)
        return None, READ_CORRUPT, "草稿归属索引读不出来，原文件已保留"
    try:
        data = json.loads(raw)
    except ValueError:
        return None, READ_CORRUPT, "草稿归属索引损坏（不是一个完整的 JSON），原文件已保留"
    if not isinstance(data, dict) or data.get("version") != OWNER_INDEX_VERSION:
        return None, READ_UNSUPPORTED, "草稿归属索引版本读不懂，原文件已保留"
    if str(data.get("owner_session_id") or "") != str(owner_session_id or ""):
        return None, READ_UNSUPPORTED, "草稿归属索引记录的会话对不上，原文件已保留"
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, dict):
        return None, READ_CORRUPT, "草稿归属索引损坏（条目不是对象），原文件已保留"
    return _validate_owner_entries(owner_session_id, raw_entries)


def _write_owner_index(path: Path, owner_session_id: str, entries: dict) -> bool:
    body = {
        "version": OWNER_INDEX_VERSION,
        "owner_session_id": str(owner_session_id or ""),
        "entries": {branch: entries[branch] for branch in sorted(entries)},
    }
    return turn_journal._supplement_write(path, body)


def _unlink_draft_file(path: Path) -> tuple[bool, str]:
    try:
        path.unlink()
    except FileNotFoundError:
        return True, ""
    except OSError as exc:
        log.warning("草稿删除失败：%s (%s)", path, type(exc).__name__)
        return False, str(exc)
    return True, ""


class DraftStore:
    """一个会话的草稿（读写都是**这个会话自己的**那份文件）。

    ``session_id`` 是**存储键**（文件名 / 草稿内 ``session_id``）：旧引擎是本地会话 id，
    Harness 分支是 ``sha256(线上 session + NUL + branch)``。``owner_session_id`` /
    ``branch_id`` 是**明确归属**：写盘成功后登记到 ``drafts/.owners/<owner hash>.json``，
    让删除会话时能按归属清掉该线上会话的全部分支草稿，而不扫目录、不猜哈希。
    """

    def __init__(self, config, session_id, *, character_id=ASSISTANT_NAMESPACE,
                 owner_session_id="", branch_id=""):
        self.session_id = str(session_id or "")
        self.owner_session_id = str(owner_session_id or self.session_id)
        self.branch_id = str(branch_id or "")
        self.character_id = str(character_id or ASSISTANT_NAMESPACE)
        self.path = draft_path(config, self.session_id, character_id=self.character_id)
        self.enabled = self.path is not None
        #: 上一次**本对象**成功写出的 `(size, mtime_ns)`。盘上还是那一份时就不必再打开
        #: 它去判"要不要给坏文件留底"——刚 `os.replace` 完立刻重读同一个文件，Windows
        #: 上 64KB 要多花 ~14ms（实测，见 B1b 报告），而它 100% 是我们自己写的合法内容。
        self._last_written: tuple | None = None

    # ------------------------------------------------------------ 读
    def backup_path(self) -> Path | None:
        """坏文件留底的路径（`<session_id>.corrupt`）。"""
        if self.path is None:
            return None
        return self.path.with_suffix(CORRUPT_BACKUP_SUFFIX)

    def read(self) -> DraftRead:
        """→ 这个会话的草稿。读不懂/不是本会话的，一律 `draft=None` + 原因。"""
        if self.path is None:
            return DraftRead(
                READ_DISABLED, None,
                "没有可用的助手目录：草稿通道不可用（关窗后输入区不会留下）")
        data, state, reason = _read_file(self.path)
        if data is None:
            return DraftRead(state, None, reason)
        owner = str(data.get("session_id") or "")
        if owner != self.session_id:
            # 被复制/合并进来的草稿不认：跨会话串字的入口就在这里。
            return DraftRead(
                READ_UNSUPPORTED, None,
                "这份草稿记的不是本会话，读不懂（原文件已保留，不会被使用）")
        draft = Draft(
            text=str(data.get("text") or ""),
            cursor_pos=_as_cursor(data.get("cursor_pos"), str(data.get("text") or "")),
            refs=_parse_refs(data.get("attachments")),
            updated_at=str(data.get("updated_at") or ""),
            truncated=bool(data.get("truncated")),
        )
        return DraftRead(READ_OK, draft, "")

    # ------------------------------------------------------------ 写
    def write(self, text, *, cursor_pos=0, refs=()) -> DraftWrite:
        """把输入区此刻的样子原子落盘。空输入区 = 清掉这份草稿。

        `ok=False` 只说明"这次没存下来"，不代表输入区丢了：面板照常打字、照常发送，
        再把原因贴成持续可见的提示。
        """
        if self.path is None:
            return DraftWrite(
                False, READ_DISABLED, "没有可用的助手目录")
        raw_text = str(text or "")
        refs_payload = _ref_payload(refs)
        if not raw_text and not refs_payload:
            return self.clear()
        notes: list = []
        self._preserve_corrupt(notes)
        body, truncated = self._fit(raw_text, cursor_pos, refs_payload)
        try:
            written = turn_journal._supplement_write(self.path, body)
        except OSError as exc:  # pragma: no cover - `_supplement_write` 自己已兜一层
            log.warning("草稿写入异常：%s (%s)", self.path, type(exc).__name__)
            written = False
        if not written:
            return DraftWrite(
                False, "draft_write_failed",
                "助手目录不可写或超出上限", truncated=truncated)
        self._last_written = self._stat_sig()
        self._register_owner_entry(notes)
        if truncated:
            notes.append(
                f"输入区太长，草稿只保存了前 {len(body['text'])} 个字（共 {len(raw_text)} 字）")
        return DraftWrite(True, saved=True, truncated=truncated,
                          cursor_pos=int(body["cursor_pos"]), notes=tuple(notes))

    def clear(self) -> DraftWrite:
        """删掉这个会话的草稿（发送成功 / 输入区已空）。幂等。"""
        if self.path is None:
            return DraftWrite(False, READ_DISABLED, "没有可用的助手目录：没有草稿可清")
        self._last_written = None
        ok, _why = _unlink_draft_file(self.path)
        if not ok:
            return DraftWrite(
                False, "draft_clear_failed",
                "旧草稿删不掉（助手目录不可写），下次恢复可能把已经发出去的字填回输入区")
        self._unregister_owner_entry()
        return DraftWrite(True)

    # ------------------------------------------------------------ 内部
    def _owner_index_path(self) -> Path | None:
        if self.path is None:
            return None
        if not self.branch_id and self.session_id == self.owner_session_id:
            return None  # 旧引擎本地键可按本地 id 直接清，不需要额外索引/写盘
        return _owner_index_path_in(self.path.parent, self.owner_session_id)

    def _register_owner_entry(self, notes: list) -> None:
        index_path = self._owner_index_path()
        if index_path is None:
            return
        with _OWNER_INDEX_LOCK:
            entries, state, reason = _read_owner_index(index_path, self.owner_session_id)
            if state == READ_MISSING:
                entries = {}
            elif state != READ_OK:
                log.warning("草稿归属索引不可读，本次不覆盖（保留原文件）：%s（%s）",
                            index_path, reason)
                notes.append(f"草稿正文已保存，但{reason}，删会话时可能清不掉这份草稿")
                return
            if entries.get(self.branch_id) == self.session_id:
                return
            entries[self.branch_id] = self.session_id
            if not _write_owner_index(index_path, self.owner_session_id, entries):
                log.warning("草稿归属索引写不进去：%s", index_path)
                notes.append("草稿正文已保存，但归属索引没写下去，删会话时可能清不掉这份草稿")

    def _unregister_owner_entry(self) -> None:
        index_path = self._owner_index_path()
        if index_path is None:
            return
        with _OWNER_INDEX_LOCK:
            entries, state, reason = _read_owner_index(index_path, self.owner_session_id)
            if state != READ_OK:
                if state in (READ_CORRUPT, READ_UNSUPPORTED):
                    log.warning("草稿归属索引不可读，未移除条目（保留原文件）：%s（%s）",
                                index_path, reason)
                return
            if entries.get(self.branch_id) != self.session_id:
                return
            entries.pop(self.branch_id, None)
            if not entries:
                try:
                    index_path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    log.warning("草稿归属索引删除失败：%s", index_path)
                return
            if not _write_owner_index(index_path, self.owner_session_id, entries):
                log.warning("草稿归属索引写不进去：%s", index_path)

    def _stat_sig(self) -> tuple | None:
        """→ 盘上那份的 `(size, mtime_ns)`；读不到给 None。"""
        if self.path is None:
            return None
        try:
            info = self.path.stat()
        except OSError:
            return None
        return (info.st_size, info.st_mtime_ns)

    def _preserve_corrupt(self, notes: list) -> None:
        """坏文件在**被替换之前**留一份底（`<name>.corrupt`），不是静默覆盖。

        盘上就是本对象刚写出的那一份时直接跳过：那一份 100% 合法，而"刚 `os.replace`
        完立刻重读同一个文件"在 Windows 上 64KB 要 ~14ms（实测），没有理由付。
        """
        if self.path is None:
            return
        sig = self._stat_sig()
        if sig is None:
            return  # 还没有文件：没有可留底的
        if sig == self._last_written:
            return  # 盘上就是我们刚写的那一份，合法
        _data, state, _reason = _read_file(self.path)
        if state not in (READ_CORRUPT, READ_UNSUPPORTED):
            return
        backup = self.backup_path()
        if backup is None:
            return
        try:
            body = self.path.read_bytes()
        except OSError:
            notes.append("上一份草稿文件损坏了，但没能读出来留底")
            return
        try:
            backup.write_bytes(body)
        except OSError:
            notes.append("上一份草稿文件损坏了，但没能留底（目录不可写）")
            return
        notes.append(f"上一份草稿文件损坏了，已留底到 {backup.name}")

    def _fit(self, text: str, cursor_pos, refs_payload: list) -> tuple[dict, bool]:
        """→ (放得下的落盘对象, 是否截断过)。正文超预算时留**原文前缀**。"""
        truncated = False
        if len(text.encode("utf-8")) > MAX_DRAFT_TEXT_BYTES:
            text = _prefix_by_bytes(text, MAX_DRAFT_TEXT_BYTES)
            truncated = True
        cursor = _as_cursor(cursor_pos, text)
        for _attempt in range(8):
            body = _body(text, cursor, refs_payload, truncated, self.session_id)
            if _body_size(body) <= MAX_DRAFT_FILE_BYTES:
                return body, truncated
            # 转义/骨架把 JSON 撑过上限（例如大量控制字符）：按前缀再收一半（码点边界）。
            text = text[: len(text) // 2]
            cursor = _as_cursor(cursor, text)
            truncated = True
        body = _body("", 0, refs_payload, True, self.session_id)
        return body, True


def clear_session_drafts(config, owner_session_id, *,
                         character_id=ASSISTANT_NAMESPACE) -> SessionDraftClear:
    """按归属索引清掉某个会话（通常是线上 Harness session）登记过的全部草稿。

    只删除**这个 owner 的索引里明确列出、且逐条通过归属校验**的草稿键：每个
    `(owner, branch)` 必须等于 `ComposerOwner.draft_key`，任一条错属/空分支/混排都会
    让整批零删除并保留索引文件。不扫 `drafts/`、不从哈希反推 session/branch，因此：
    * 别的会话 / 别的分支 / 旧引擎按本地 P 存的草稿都不动；
    * 索引缺失（老数据或没有写过新草稿）→ 安全返回 ``ok=True, removed=0``；
    * 索引损坏 / 版本或 owner 对不上 / 条目归属对不上 → ``ok=False``，一个字节都不删
      且保留索引文件。
    重复调用幂等：第一次删完连索引文件一起移除，第二次是 `READ_MISSING`。
    """
    owner = str(owner_session_id or "")
    index_path = owner_index_path(config, owner, character_id=character_id)
    if index_path is None:
        return SessionDraftClear(False, index_state=READ_DISABLED,
                                 reason="没有可用的助手目录")
    with _OWNER_INDEX_LOCK:
        entries, state, reason = _read_owner_index(index_path, owner)
        if state == READ_MISSING:
            return SessionDraftClear(True, index_state=READ_MISSING)
        if state != READ_OK:
            return SessionDraftClear(False, index_state=state, reason=reason)
        entries, check_state, check_reason = _validate_owner_entries(owner, entries)
        if check_state != READ_OK:
            return SessionDraftClear(False, index_state=check_state, reason=check_reason)
        removed_keys = []
        failed_keys = []
        remaining = {}
        for branch, key in entries.items():
            target = draft_path(config, key, character_id=character_id)
            if target is None:
                failed_keys.append(branch)
                remaining[branch] = key
                continue
            ok, _why = _unlink_draft_file(target)
            if ok:
                removed_keys.append(key)
            else:
                failed_keys.append(branch)
                remaining[branch] = key
        index_ok = True
        if not remaining:
            try:
                index_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                log.warning("草稿归属索引删除失败：%s", index_path)
                index_ok = False
        elif not _write_owner_index(index_path, owner, remaining):
            log.warning("草稿归属索引写不进去：%s", index_path)
            index_ok = False
        return SessionDraftClear(
            index_ok and not failed_keys,
            removed=len(removed_keys),
            removed_keys=tuple(removed_keys),
            failed_keys=tuple(failed_keys),
            index_state=READ_OK,
            reason="" if index_ok and not failed_keys else "部分草稿未能清理")


__all__ = [
    "CORRUPT_BACKUP_SUFFIX",
    "DRAFTS_DIR_NAME",
    "Draft",
    "DraftRead",
    "DraftStore",
    "DraftWrite",
    "MAX_DRAFT_ATTACHMENTS",
    "MAX_DRAFT_FILE_BYTES",
    "MAX_DRAFT_TEXT_BYTES",
    "READ_CORRUPT",
    "READ_DISABLED",
    "READ_MISSING",
    "READ_OK",
    "READ_UNSUPPORTED",
    "SessionDraftClear",
    "clear_session_drafts",
    "draft_path",
    "drafts_dir",
    "owner_index_path",
    "utf16_clamp_cursor",
    "utf16_length",
]
