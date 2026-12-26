# -*- coding: utf-8 -*-
"""回合级 rewind：一个回合里被工具改动的文件，**改前**留一份可恢复的副本（内核层）。

**要解决的问题**：现在能撤回的只有一个文件（``pet/chat/agent_write.fs_undo``：按
``.feiyu-backup`` 恢复"这一条路径最近一次动作"）。用户真正想说的是"撤回这一轮"——
一轮里 agent 可能新增一个文件、改掉两个、删掉一个，逐个 ``fs_undo`` 既要点名路径，
也不知道到底动了哪些。对标第一梯队 harness 的 checkpointing，这里的缺口是**回合级**
的。

本模块因此只做三件事，都不碰 UI、不加偏好键：

1. **改前副本**：``snapshot_turn`` 在工具动手**之前**把目标文件的字节抄一份到磁盘
   （**目录**则抄一棵树的清单与字节）；``settle_turn`` 在工具动手**之后**记下
   "改成了什么样"（摘要 + 大小 + 身份 / 整棵树的指纹），用来判断"这个文件（这棵树）
   后来被别人改过没有"。
2. **有界**：所有占用按**写死的常量**封顶（单文件 / 单回合 / 全会话总字节 / 回合数），
   超了按**最旧优先**淘汰——先删字节（条目留下，明确标"不可恢复"），再删整轮
   （留一份 tombstone，``list_changes``/``restore_turn`` 仍给出明确原因）。
   落盘而不是常驻内存：字节只以 256 KB 的分块在内存里过一遍。
3. **可恢复 API**：``restore_turn`` / ``restore_file``，幂等、可重复调用；恢复前先
   核对"当前内容是不是仍然是这一轮写出来的"，不是就**拒绝**并说明原因——绝不覆盖
   用户在回合之后自己改的内容。

三条边界，后面所有代码都按它实现：

- **不造第二套真源**：位置、会话 id 校验、实例隔离全部经
  :func:`pet.assistant.turn_journal.rewind_dir`（``<assistant_root>/rewind/<session>/<turn>/``，
  与 ``journal/`` 同级同口径）。journal 文件本身**一个字节都不写**：快照是它的旁路，
  不是它的字段，所以旧 journal（v1/v2，乃至没有本模块时写的）照旧能读，不需要迁移。
- **普通文件与目录树两种条目**：文件留"字节副本 + 一个 blob"；**目录留"一棵树的清单
  + 多个 blob"**（`pet/assistant/rewind_tree.py`，有界、不跟随链接、逐条记下没进副本
  的那几块）。链接、特殊文件、超限的内容仍然只留"条目 + 原因"，恢复时说清"这一项
  不可恢复"（目录里被跳过的部分更细：逐条报"部分不可恢复"并点出路径）。
- **不静默**：捕获失败、被淘汰、被外部改动、目录不可写，每一种都有稳定原因码
  （``rewind_*``）与一句中文原因，报告里逐条列出。本模块**不抛**业务异常给对话层。

下一批（UI 接线）需要动的地方写在 ``docs/PR-REPORT-TURN-REWIND-2026-10-31.md``；
目录那一半（创建 / 删除 / 移动 / 递归覆盖的上限、判据与成本）写在
``docs/PR-REPORT-REWIND-DIRS-2026-10-31.md``。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import rewind_tree
from . import turn_journal as _journal
from .namespace import ASSISTANT_NAMESPACE

log = logging.getLogger(__name__)

#: 快照文件格式版本（``turn.json`` / 每条 pre/post 记录都用它）。
VERSION = 1

TURN_FILE_NAME = "turn.json"
PRE_DIR_NAME = "pre"
POST_DIR_NAME = "post"
EVICTED_DIR_NAME = ".evicted"

# ---------------------------------------------------------------- 硬上限（写死，实测值见 PR 报告）
#: 单文件快照上限：超过就不抄副本（只记条目与原因）。8 MiB 覆盖常见源码/文档，
#: 又不至于让"一个 200 MB 的日志"把整轮预算吃光。
MAX_FILE_BYTES = 8 * 1024 * 1024
#: 单回合所有副本的总字节上限。
MAX_TURN_BYTES = 24 * 1024 * 1024
#: 一个会话里所有回合副本的总字节上限（超了最旧的那一轮先丢副本）。
MAX_TOTAL_BYTES = 96 * 1024 * 1024
#: 一个会话保留多少个回合的快照（超了最旧的一轮整轮淘汰，留 tombstone）。
MAX_TURNS = 12
#: 单回合最多记多少条改动（防止畸形调用把目录写爆）。
MAX_CHANGES_PER_TURN = 1024
#: 淘汰后保留多少个 tombstone（再多就把最旧的 tombstone 也删掉，仍然有界）。
MAX_TOMBSTONES = 32
#: 校验（算 sha256）的最大文件：再大就不做内容核对，宁可拒绝恢复也不猜。
MAX_HASH_BYTES = 64 * 1024 * 1024
#: 内存里一次最多过多少字节（唯一的缓冲）。
CHUNK_BYTES = 256 * 1024

# ---------------------------------------------------------------- 目录树的上限
#
# 一个目录可能有几万文件，所以"目录一个条目"必须是**有界**的：数字只有一份来源
# （`pet.assistant.rewind_tree`），这里只做转出，report / 界面 / 用例都读这里。
#: 一棵树最多进快照多少个文件（超出的部分**明确报不可恢复**，不是静默放弃）。
MAX_DIR_FILES = rewind_tree.MAX_FILES
#: 一棵树最多进快照多少个目录。
MAX_DIR_DIRS = rewind_tree.MAX_DIRS
#: 一棵树进快照的字节总量上限。
MAX_DIR_BYTES = rewind_tree.MAX_BYTES
#: 遍历深度上限。
MAX_DIR_DEPTH = rewind_tree.MAX_DEPTH

# ---------------------------------------------------------------- 文件状态
STATE_ABSENT = "absent"
STATE_FILE = "file"
#: 一棵目录树（一个条目、多个 blob）：`tree` 字段里是清单与指纹。
STATE_DIR = "dir"
STATE_TOO_LARGE = "too_large"
STATE_UNSUPPORTED = "unsupported"
STATE_FAILED = "failed"
STATE_EVICTED = "evicted"

# ---------------------------------------------------------------- 改动种类
KIND_CREATE = "create"
KIND_OVERWRITE = "overwrite"
KIND_DELETE = "delete"
KIND_NOOP = "noop"
KIND_UNKNOWN = "unknown"
KIND_TURN_EVICTED = "turn_evicted"

# ---------------------------------------------------------------- 恢复结论
STATUS_RESTORED = "restored"
STATUS_ALREADY = "already"
STATUS_REFUSED = "refused"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

# ---------------------------------------------------------------- 原因码（稳定字符串）
CODE_EVICTED = "rewind_evicted"
CODE_TOO_LARGE = "rewind_too_large"
CODE_UNSUPPORTED = "rewind_unsupported"
CODE_UNVERIFIED = "rewind_unverified"
CODE_TARGET_CHANGED = "rewind_target_changed"
CODE_DIR_UNWRITABLE = "rewind_dir_unwritable"
CODE_WRITE_FAILED = "rewind_write_failed"
CODE_NO_SNAPSHOT = "rewind_no_snapshot"
CODE_DISABLED = "rewind_disabled"
CODE_TURN_FULL = "rewind_turn_full"
CODE_CAPTURE_FAILED = "rewind_capture_failed"
CODE_BLOB_MISSING = "rewind_blob_missing"
CODE_SETTLE_MISSING = "rewind_settle_missing"
#: 目录树快照里**没有进副本**的那一部分（超限/链接/特殊文件/读不出来）。这些条目
#: 恢复时逐条报"部分不可恢复"并点出路径——不许汇总成一句"有几个没救回来"。
CODE_DIR_TOO_LARGE = rewind_tree.SKIP_TOO_LARGE
CODE_DIR_TRUNCATED = rewind_tree.SKIP_TRUNCATED
CODE_DIR_LINK_SKIPPED = rewind_tree.SKIP_LINK
CODE_DIR_SPECIAL = rewind_tree.SKIP_SPECIAL
CODE_DIR_UNREADABLE = rewind_tree.SKIP_READ_FAILED
#: 撤"创建"时要删掉副本，这一项删不掉（只读属性 / 被占用）——它还留在原处。
CODE_DIR_REMOVE_FAILED = "rewind_dir_remove_failed"

#: 原因码 → 一句中文原因（界面/报告/测试都按它显示，别在别处另写一套）。
REASONS = {
    CODE_EVICTED: "这一轮的快照已经被淘汰（快照占用有硬上限，最旧的先丢），不可恢复",
    CODE_TOO_LARGE: "文件超过单文件快照上限，没有留副本，不可恢复",
    CODE_UNSUPPORTED: "这不是普通文件（链接/特殊文件），没有留副本，不可恢复",
    CODE_UNVERIFIED: (
        "这一轮没有记下改后状态（回合没收口），无法判断文件之后有没有被改过，"
        "所以没有恢复"),
    CODE_TARGET_CHANGED: "文件在这一轮之后又被改过，内容和快照对不上，没有覆盖",
    CODE_DIR_UNWRITABLE: "原文件所在的目录建不出来（被占用或没有权限），没有放回",
    CODE_WRITE_FAILED: "写回文件失败（可能被占用或没有权限）",
    CODE_NO_SNAPSHOT: "这一轮没有可恢复的快照",
    CODE_DISABLED: "不是助手会话，这一轮没有快照",
    CODE_TURN_FULL: "这一轮的改动条数已到上限，后面的文件没有留副本",
    CODE_CAPTURE_FAILED: "读取原文件失败，没有留副本",
    CODE_BLOB_MISSING: "这一轮的副本文件不在了，不可恢复",
    CODE_SETTLE_MISSING: "这一轮没有记下改后状态",
    CODE_DIR_TOO_LARGE: (
        "目录里这个文件超过单文件快照上限，没有留副本，恢复后这里会是空的"
        "（部分不可恢复）"),
    CODE_DIR_TRUNCATED: (
        "目录里的内容超出了快照上限（文件数 / 总量 / 层数），从这里开始的条目没有留"
        "副本，恢复后这些位置会是空的（部分不可恢复）"),
    CODE_DIR_LINK_SKIPPED: (
        "目录里这是一个链接（符号链接/目录联接），目录快照不跟随链接，恢复后这里不会"
        "有它（部分不可恢复）"),
    CODE_DIR_SPECIAL: (
        "目录里这不是普通文件（设备/管道），没有留副本，恢复后这里不会有它"
        "（部分不可恢复）"),
    CODE_DIR_UNREADABLE: (
        "目录里这一项读不出来（没有权限或被占用），没有留副本，恢复后这里会是空的"
        "（部分不可恢复）"),
    CODE_DIR_REMOVE_FAILED: (
        "删除这一项失败（只读属性或被别的程序占用），它还留在原处"),
}

#: 进程内串行：捕获/收口/淘汰/恢复都动同一棵目录树。
_LOCK = threading.RLock()


# ---------------------------------------------------------------- 时间与路径
def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _canonical(path) -> str:
    """调用方给的路径 → 规范化的绝对真实路径（``..``/链接都展开）。"""
    text = str(path or "").strip()
    if not text:
        return ""
    return os.path.realpath(os.path.expanduser(text))


def _key(canonical: str) -> str:
    """一条路径在快照目录里的键：定长、无路径字符、不含原文（避免文件名泄漏路径）。"""
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _key_of(name: str) -> str:
    """目录名（``<key>.json`` / ``<key>.bin``）→ ``<key>``。"""
    stem = str(name or "")
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]
    return stem


def _reason(code: str) -> str:
    return REASONS.get(str(code or ""), "")


# ---------------------------------------------------------------- 原子写
def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _write_json(path: Path, data) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(
            path,
            (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
                "utf-8"))
        return True
    except (OSError, TypeError, ValueError):
        log.warning("快照记录写入失败：%s", path)
        return False


def _read_json(path):
    """读一个小 JSON（**用内建 ``open`` 读字节**）。

    不用 ``Path.read_text``：本机实测同一个小文件 1.52 ms vs 0.12 ms（12×，见 PR 报告
    的性能分析）。一条改动要读 1–2 个小文件，回合数一多这个差价就是秒级。
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- 单个文件的事实
def _file_state(path: str) -> tuple:
    """→ ``(state, size, mtime_ns)``；不跟随链接、不猜。

    ``STATE_DIR`` 是 4.5.0 加的第四种状态：目录现在也有改前副本（一棵树一个条目，
    见 :mod:`pet.assistant.rewind_tree`）。判据顺序是"先链接后目录"——Windows 的
    junction 在 ``lstat`` 里就是目录，但它指向别处，跟着它进快照等于把工作区外面的
    东西抄进来。
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return STATE_ABSENT, 0, 0
    except OSError:
        return STATE_ABSENT, 0, 0
    if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0)):
        return STATE_UNSUPPORTED, int(info.st_size), int(info.st_mtime_ns)
    if stat.S_ISDIR(info.st_mode):
        return STATE_DIR, int(info.st_size), int(info.st_mtime_ns)
    if not stat.S_ISREG(info.st_mode):
        return STATE_UNSUPPORTED, int(info.st_size), int(info.st_mtime_ns)
    return STATE_FILE, int(info.st_size), int(info.st_mtime_ns)


def _digest_file(path: str, limit: int = MAX_HASH_BYTES) -> str:
    """流式计算 sha256（内存里只过一个 CHUNK）；读不了/超上限 → 空串（= 不可核对）。"""
    try:
        size = os.lstat(path).st_size
    except OSError:
        return ""
    if size > int(limit):
        return ""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _copy_to_blob(source: str, target: Path) -> tuple:
    """把 ``source`` 抄到 ``target``：→ ``(bytes, sha256)``；失败抛 ``OSError``。

    内存里只过一个 ``CHUNK_BYTES``，绝不 ``read()`` 整个文件。
    """
    digest = hashlib.sha256()
    total = 0
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(source, "rb") as reader, open(tmp, "wb") as writer:
            while True:
                chunk = reader.read(CHUNK_BYTES)
                if not chunk:
                    break
                writer.write(chunk)
                digest.update(chunk)
                total += len(chunk)
            writer.flush()
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return total, digest.hexdigest()


def _restore_bytes(blob: Path, target: str, *, mtime_ns: int = 0) -> str:
    """把副本写回 ``target``：→ 成功空串 / 失败原因码。

    同目录临时文件 + ``os.replace``（与 ``agent_write`` 的提交同一条语义：读侧要么
    看到旧文件、要么看到完整新文件）。父目录不存在就建。
    """
    parent = Path(target).parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return CODE_DIR_UNWRITABLE
    if not parent.is_dir():
        return CODE_DIR_UNWRITABLE
    tmp = parent / f".{Path(target).name}.rewind.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(blob, "rb") as reader, open(tmp, "wb") as writer:
            while True:
                chunk = reader.read(CHUNK_BYTES)
                if not chunk:
                    break
                writer.write(chunk)
            writer.flush()
        os.replace(tmp, target)
    except OSError:
        log.warning("快照恢复写回失败：%s", target)
        try:
            tmp.unlink()
        except OSError:
            pass
        return CODE_WRITE_FAILED
    if mtime_ns:
        try:
            os.utime(target, ns=(mtime_ns, mtime_ns))
        except OSError:
            pass
    return ""


# ---------------------------------------------------------------- 结果类型
@dataclass(frozen=True)
class FileChange:
    """一个回合里的一处改动（``list_changes`` 的元素）。"""

    path: str = ""
    given_path: str = ""
    kind: str = KIND_UNKNOWN
    before: str = ""
    after: str = ""
    bytes_before: int = 0
    bytes_after: int = 0
    restorable: bool = False
    code: str = ""
    reason: str = ""
    captured_at: str = ""
    seq: int = 0


@dataclass(frozen=True)
class SnapshotReport:
    """一次 ``snapshot_turn`` / ``settle_turn`` 的结果。"""

    ok: bool = False
    captured: int = 0
    existing: int = 0
    settled: int = 0
    failed: int = 0
    bytes_stored: int = 0
    code: str = ""
    reason: str = ""
    changes: tuple = ()


@dataclass(frozen=True)
class RestoreResult:
    """一处改动的恢复结论。"""

    path: str = ""
    status: str = STATUS_SKIPPED
    code: str = ""
    reason: str = ""
    bytes: int = 0
    kind: str = KIND_UNKNOWN


@dataclass(frozen=True)
class RestoreReport:
    """``restore_turn`` / ``restore_file`` 的整份结论（``ok`` 只在**没有**拒绝/失败时为真）。"""

    ok: bool = False
    results: tuple = ()
    restored: int = 0
    already: int = 0
    refused: int = 0
    failed: int = 0
    skipped: int = 0
    code: str = ""
    reason: str = ""

    @property
    def changed(self) -> int:
        """真正写了磁盘的项数（界面只需这一个数说话）。"""
        return int(self.restored)


# ---------------------------------------------------------------- 存储
def _session_turns(session_dir: Path) -> list:
    """→ ``[(created_at, mtime, name, path)]`` 按"最旧在前"排好。

    排序以 ``turn.json`` 的 ``created_at`` 为主、目录 mtime 为兜底（损坏的回合也
    必须能被淘汰，否则一个畸形目录会永久占住预算）。
    """
    found = []
    try:
        with os.scandir(session_dir) as scan:
            for entry in scan:
                try:
                    if not entry.is_dir() or entry.name.startswith("."):
                        continue
                    mtime = float(entry.stat().st_mtime)
                    data = _read_json(Path(entry.path) / TURN_FILE_NAME) or {}
                    created = str(data.get("created_at") or "")
                    found.append((created, mtime, entry.name, Path(entry.path)))
                except OSError:
                    continue
    except OSError:
        return []
    found.sort(key=lambda item: (item[0], item[1], item[2]))
    return found


def _blob_bytes(turn_dir: Path) -> int:
    total = 0
    try:
        with os.scandir(turn_dir / PRE_DIR_NAME) as scan:
            for entry in scan:
                try:
                    if entry.is_file() and entry.name.endswith(".bin"):
                        total += int(entry.stat().st_size)
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _mark_evicted(turn_dir: Path) -> int:
    """丢掉这一轮的副本字节，条目留着并标成"不可恢复"：→ 释放的字节数。"""
    freed = 0
    pre_dir = turn_dir / PRE_DIR_NAME
    try:
        with os.scandir(pre_dir) as scan:
            names = [entry.name for entry in scan if entry.is_file()]
    except OSError:
        return 0
    for name in names:
        path = pre_dir / name
        if name.endswith(".bin"):
            try:
                freed += int(path.stat().st_size)
                path.unlink()
            except OSError:
                continue
            continue
        if not name.endswith(".json"):
            continue
        data = _read_json(path)
        if not isinstance(data, dict):
            continue
        tree = data.get("tree")
        if isinstance(tree, dict):
            # 目录树的副本是**多个** .bin（上面已经全删了）：条目的 blob 引用一并清空，
            # 否则 `_restorable` 会以为副本还在、恢复时才发现读不出字节。
            for item in tree.get("files") or []:
                if isinstance(item, dict):
                    item["blob"] = ""
            data["blob_evicted"] = True
            _write_json(path, data)
            continue
        if not data.get("blob"):
            continue
        data["blob"] = ""
        data["blob_evicted"] = True
        _write_json(path, data)
    return freed


def _write_tombstone(session_dir: Path, name: str, info: dict) -> None:
    bucket = session_dir / EVICTED_DIR_NAME
    _write_json(bucket / f"{name}.json", {
        "version": VERSION,
        "turn_id": str(name),
        "evicted_at": _now(),
        "reason": CODE_EVICTED,
        "files": int(info.get("files") or 0),
        "bytes": int(info.get("bytes") or 0),
    })
    # tombstone 自身也要有界：只留最近 MAX_TOMBSTONES 份（按文件 mtime）。
    try:
        entries = sorted(
            (entry for entry in os.scandir(bucket)
             if entry.is_file() and entry.name.endswith(".json")),
            key=lambda entry: entry.stat().st_mtime)
    except OSError:
        return
    for entry in entries[:-int(MAX_TOMBSTONES)]:
        try:
            Path(entry.path).unlink()
        except OSError:
            continue


def _enforce_bounds(session_dir: Path, *, protect: str = "") -> None:
    """把占用按写死的上限收回来：先丢最旧的副本字节，再整轮淘汰（都最旧优先）。"""
    with _LOCK:
        turns = _session_turns(session_dir)
        # ① 回合数：最旧的一轮整轮淘汰（留 tombstone，仍然答得出"不可恢复"）。
        while len([item for item in turns if item[2] != protect]) > int(MAX_TURNS):
            victim = next((item for item in turns if item[2] != protect), None)
            if victim is None:
                break
            _created, _mtime, name, path = victim
            info = {"files": 0, "bytes": _blob_bytes(path)}
            try:
                count = 0
                with os.scandir(path / PRE_DIR_NAME) as scan:
                    for entry in scan:
                        if entry.is_file() and entry.name.endswith(".json"):
                            count += 1
                info["files"] = count
            except OSError:
                pass
            shutil.rmtree(path, ignore_errors=True)
            _write_tombstone(session_dir, name, info)
            turns = [item for item in turns if item[2] != name]
        # ② 总字节：从最旧的一轮开始丢副本（条目留下，标成不可恢复）。
        total = 0
        for item in turns:
            total += _blob_bytes(item[3])
        if total <= int(MAX_TOTAL_BYTES):
            return
        for _created, _mtime, name, path in turns:
            if total <= int(MAX_TOTAL_BYTES):
                break
            if name == protect:
                continue
            freed = _mark_evicted(path)
            total = max(0, total - freed)


class _Store:
    """一个回合的快照目录（``<assistant_root>/rewind/<session>/<turn>/``）。"""

    def __init__(self, config, session_id, turn_id, *, character_id=ASSISTANT_NAMESPACE):
        self.session_id = str(session_id or "")
        self.turn_id = str(turn_id or "")
        self.character_id = str(character_id or "")
        self.session_dir = _journal.rewind_dir(
            config, self.session_id, character_id=self.character_id)
        self.dir = _journal.rewind_dir(
            config, self.session_id, self.turn_id, character_id=self.character_id)
        self.enabled = bool(self.session_dir is not None and self.dir is not None)

    # ------------------------------------------------------------ 目录
    def _tombstone_path(self) -> Path | None:
        if not self.enabled:
            return None
        return self.session_dir / EVICTED_DIR_NAME / f"{self.turn_id}.json"

    def _tombstone(self) -> dict | None:
        path = self._tombstone_path()
        if path is None:
            return None
        return _read_json(path)

    def _ensure(self) -> dict | None:
        """建目录 + 写 ``turn.json``（已有就复用）；同时收紧会话占用。"""
        if not self.enabled:
            return None
        data = _read_json(self.dir / TURN_FILE_NAME)
        if isinstance(data, dict) and data.get("turn_id") == self.turn_id:
            if data.get("evicted"):
                return None
            return data
        with _LOCK:
            _enforce_bounds(self.session_dir, protect=self.turn_id)
            try:
                (self.dir / PRE_DIR_NAME).mkdir(parents=True, exist_ok=True)
                (self.dir / POST_DIR_NAME).mkdir(parents=True, exist_ok=True)
            except OSError:
                log.warning("回合快照目录建不出来：%s", self.dir)
                return None
            data = {
                "version": VERSION,
                "session_id": self.session_id,
                "turn_id": self.turn_id,
                "character_id": self.character_id,
                "created_at": _now(),
                "closed_at": "",
                "changes": 0,
                "bytes": 0,
            }
            if not _write_json(self.dir / TURN_FILE_NAME, data):
                return None
            return data

    # ------------------------------------------------------------ 捕获 / 收口
    def capture(self, paths) -> SnapshotReport:
        if not self.enabled:
            return SnapshotReport(ok=False, code=CODE_DISABLED,
                                  reason=_reason(CODE_DISABLED))
        captured = existing = failed = 0
        stored = 0
        items = []
        codes = []
        full = False
        with _LOCK:
            data = self._ensure()
        if data is None:
            return SnapshotReport(ok=False, code=CODE_DISABLED,
                                  reason=_reason(CODE_DISABLED))
        try:
            for raw in paths or ():
                with _LOCK:
                    entry, state = self._capture_one(data, raw)
                if state == "existing":
                    existing += 1
                    items.append(_change_of(entry, None, at_capture=True))
                    continue
                if state == "full" or entry is None:
                    # 到上限了：这一项连条目都没有，必须在报告里说出来（不静默）。
                    failed += 1
                    full = True
                    continue
                captured += 1
                stored += int(entry.get("bytes") or 0)
                items.append(_change_of(entry, None, at_capture=True))
                if entry.get("code"):
                    # 条目留下了、但**没有副本**（目录/超限/读不出来）：这不算快照成功。
                    failed += 1
                    if entry["code"] not in codes:
                        codes.append(entry["code"])
        finally:
            # 计数器（改动条数 / 已用字节）每批只落一次盘：一条改动少 2 次小文件写，
            # 崩溃最多丢掉"这一批还没收口的计数"（条目本身逐条已落盘）。
            with _LOCK:
                _write_json(self.dir / TURN_FILE_NAME, data)
        code = CODE_TURN_FULL if full else (codes[0] if codes else "")
        return SnapshotReport(
            ok=failed == 0, captured=captured, existing=existing, failed=failed,
            bytes_stored=stored, code=code, reason=_reason(code),
            changes=tuple(items))

    def _capture_one(self, data: dict, raw) -> tuple:
        canonical = _canonical(raw)
        if not canonical:
            return None, "full"
        key = _key(canonical)
        pre_json = self.dir / PRE_DIR_NAME / f"{key}.json"
        found = _read_json(pre_json)
        if isinstance(found, dict) and found.get("path") == canonical:
            # 同一回合里再次捕获同一条路径：**改前**只能是第一次那份。
            return found, "existing"
        seq = int(data.get("changes") or 0)
        if seq >= int(MAX_CHANGES_PER_TURN):
            return None, "full"
        entry = {
            "version": VERSION,
            "key": key,
            "path": canonical,
            "given_path": str(raw or ""),
            "state": STATE_ABSENT,
            "bytes": 0,
            "sha256": "",
            "blob": "",
            "mtime_ns": 0,
            "captured_at": _now(),
            "seq": seq,
            "code": "",
        }
        state, size, mtime_ns = _file_state(canonical)
        entry["mtime_ns"] = int(mtime_ns)
        if state == STATE_FILE:
            if size > int(MAX_FILE_BYTES):
                entry["state"] = STATE_TOO_LARGE
                entry["bytes"] = int(size)
                entry["code"] = CODE_TOO_LARGE
            elif int(data.get("bytes") or 0) + int(size) > int(MAX_TURN_BYTES):
                entry["state"] = STATE_TOO_LARGE
                entry["bytes"] = int(size)
                entry["code"] = CODE_TURN_FULL
            else:
                blob_name = f"{key}.bin"
                try:
                    written, digest = _copy_to_blob(
                        canonical, self.dir / PRE_DIR_NAME / blob_name)
                except OSError:
                    entry["state"] = STATE_FAILED
                    entry["code"] = CODE_CAPTURE_FAILED
                else:
                    entry["state"] = STATE_FILE
                    entry["bytes"] = int(written)
                    entry["sha256"] = digest
                    entry["blob"] = blob_name
                    data["bytes"] = int(data.get("bytes") or 0) + int(written)
        elif state == STATE_UNSUPPORTED:
            entry["state"] = STATE_UNSUPPORTED
            entry["code"] = CODE_UNSUPPORTED
        elif state == STATE_DIR:
            self._capture_dir(data, entry, canonical)
        # STATE_ABSENT：这一轮之前不存在（新增），不留副本。
        data["changes"] = seq + 1
        if not _write_json(pre_json, entry):
            return None, "full"
        return entry, "captured"

    def _capture_dir(self, data: dict, entry: dict, canonical: str) -> None:
        """一棵目录树：一次有界遍历 + 按清单抄字节（受本回合剩余预算约束）。

        没有 `code` 就是"条目 + 副本"都成了：`restorable` 由 `_restorable` 按"有没有
        副本"判，**不按"有没有跳过某几条"**——一个 5 万文件的目录里跳过 4.9 万个，
        剩下那 1000 个仍然值得救回来，跳过的那些在恢复时逐条报"部分不可恢复"。
        """
        tree = rewind_tree.scan(
            canonical,
            max_files=MAX_DIR_FILES, max_dirs=MAX_DIR_DIRS,
            max_bytes=MAX_DIR_BYTES, max_file_bytes=MAX_FILE_BYTES,
            max_depth=MAX_DIR_DEPTH)
        if tree is None:
            entry["state"] = STATE_FAILED
            entry["code"] = CODE_CAPTURE_FAILED
            return
        budget = int(MAX_TURN_BYTES) - int(data.get("bytes") or 0)
        meta, stored = rewind_tree.store(
            canonical, tree, self.dir / PRE_DIR_NAME, entry["key"],
            budget=max(0, budget))
        entry["state"] = STATE_DIR
        entry["bytes"] = int(stored)
        entry["mtime_ns"] = 0
        entry["tree"] = meta
        data["bytes"] = int(data.get("bytes") or 0) + int(stored)

    def settle(self, paths=None, *, close=False) -> SnapshotReport:
        if not self.enabled:
            return SnapshotReport(ok=False, code=CODE_DISABLED,
                                  reason=_reason(CODE_DISABLED))
        if not self.dir.is_dir():
            return SnapshotReport(ok=False, code=CODE_NO_SNAPSHOT,
                                  reason=_reason(CODE_NO_SNAPSHOT))
        wanted = None
        if paths:
            wanted = {_key(_canonical(item)) for item in paths}
        settled = existing = 0
        with _LOCK:
            data = _read_json(self.dir / TURN_FILE_NAME) or {}
            # 一次只解析一条：1000 条改动不会在内存里堆成一张表。
            for name in self._pre_names():
                key = _key_of(name)
                if wanted is not None and key not in wanted:
                    continue
                post_json = self.dir / POST_DIR_NAME / f"{key}.json"
                if os.path.isfile(post_json):
                    if not close:
                        existing += 1
                        continue
                    # 收口时**重记目录**的改后状态。目录是可变容器：同一回合里"先建目录、
                    # 再往里写文件"（或搬走又搬回）会让那一刻记下的 post 过时，撤回时就会
                    # 把本回合自己写进去的东西当成"被别人改过"而拒绝。判据看 post 自己
                    # 是不是目录（改前可能压根不存在，那条 pre 上是 absent）。
                    current = _read_json(post_json) or {}
                    if str(current.get("state") or "") != STATE_DIR:
                        existing += 1
                        continue
                    entry = self._load_pre(name)
                    if entry is None or not _write_json(post_json, self._post_of(entry)):
                        existing += 1
                    else:
                        settled += 1
                    continue
                entry = self._load_pre(name)
                if entry is None:
                    continue
                post = self._post_of(entry)
                if _write_json(post_json, post):
                    settled += 1
            if close:
                data["closed_at"] = _now()
                _write_json(self.dir / TURN_FILE_NAME, data)
                _enforce_bounds(self.session_dir, protect=self.turn_id)
        return SnapshotReport(ok=True, settled=settled, existing=existing)

    def _post_of(self, entry: dict) -> dict:
        """"这一轮把它改成了什么样"——只记摘要与状态，**不抄新内容**（盘上就有）。

        目录记的是**整棵树的指纹**（:attr:`rewind_tree.TreeScan.signature`）：恢复前
        拿盘上那棵树重算一次，相等才算"还是这一轮写出来的"。
        """
        canonical = str(entry.get("path") or "")
        state, size, mtime_ns = _file_state(canonical)
        digest = ""
        truncated = False
        if state == STATE_FILE:
            digest = _digest_file(canonical)
        elif state == STATE_DIR:
            tree = rewind_tree.scan(
                canonical,
                max_files=MAX_DIR_FILES, max_dirs=MAX_DIR_DIRS,
                max_bytes=MAX_DIR_BYTES, max_file_bytes=MAX_FILE_BYTES,
                max_depth=MAX_DIR_DEPTH)
            if tree is not None:
                digest = tree.signature
                size = tree.size
                truncated = bool(tree.truncated)
        return {
            "version": VERSION,
            "key": str(entry.get("key") or ""),
            "state": state,
            "bytes": int(size),
            "sha256": digest,
            "mtime_ns": int(mtime_ns),
            "truncated": bool(truncated),
            "settled_at": _now(),
        }

    # ------------------------------------------------------------ 读
    #
    # 一条改动的两个文件都以 `key`（路径摘要）命名，所以"这一轮有没有捕获过这条路径"
    # 是一次 stat（幂等、不扫目录）。显示/恢复顺序按**捕获时写下的 mtime** 排：
    # 排序不需要解析任何 JSON，1000 条改动因此不会被一次性读进内存（见
    # `tests/test_assistant_turn_rewind.py::test_a_thousand_small_snapshots_do_not_stay_in_memory`）。
    def _pre_names(self) -> list:
        if not self.enabled:
            return []
        found = []
        try:
            with os.scandir(self.dir / PRE_DIR_NAME) as scan:
                for entry in scan:
                    try:
                        if entry.is_file() and entry.name.endswith(".json"):
                            found.append((entry.stat().st_mtime_ns, entry.name))
                    except OSError:
                        continue
        except OSError:
            return []
        found.sort()
        return [name for _mtime, name in found]

    def _load_pre(self, name: str):
        data = _read_json(self.dir / PRE_DIR_NAME / name)
        return data if isinstance(data, dict) and data.get("path") else None

    def _load_post(self, key: str):
        data = _read_json(self.dir / POST_DIR_NAME / f"{key}.json")
        return data if isinstance(data, dict) else None

    def changes(self) -> tuple:
        if not self.enabled:
            return ()
        if not self.dir.is_dir():
            if self._tombstone() is not None:
                return (FileChange(kind=KIND_TURN_EVICTED, restorable=False,
                                   code=CODE_EVICTED, reason=_reason(CODE_EVICTED)),)
            return ()
        out = []
        for name in self._pre_names():
            entry = self._load_pre(name)
            if entry is None:
                continue
            out.append(_change_of(entry, self._load_post(_key_of(name))))
        return tuple(out)

    # ------------------------------------------------------------ 恢复
    def restore(self, paths=None) -> RestoreReport:
        if not self.enabled:
            return RestoreReport(ok=False, code=CODE_DISABLED,
                                 reason=_reason(CODE_DISABLED))
        if not self.dir.is_dir():
            tomb = self._tombstone()
            return RestoreReport(ok=False, code=CODE_EVICTED if tomb else CODE_NO_SNAPSHOT,
                                 reason=_reason(CODE_EVICTED if tomb else CODE_NO_SNAPSHOT))
        wanted = None
        if paths is not None:
            wanted = {_canonical(item) for item in paths}
        results = []
        matched = 0
        with _LOCK:
            for name in self._pre_names():
                entry = self._load_pre(name)
                if entry is None:
                    continue
                if wanted is not None and str(entry.get("path") or "") not in wanted:
                    continue
                matched += 1
                results.extend(_restore_entry(
                    self.dir, entry, self._load_post(_key_of(name))))
        if not matched:
            if wanted is not None and paths:
                given = next(iter(paths), "")
                return RestoreReport(
                    ok=False, results=(RestoreResult(
                        path=str(given or ""), status=STATUS_SKIPPED,
                        code=CODE_NO_SNAPSHOT, reason=_reason(CODE_NO_SNAPSHOT)),),
                    skipped=1, code=CODE_NO_SNAPSHOT,
                    reason=_reason(CODE_NO_SNAPSHOT))
            return RestoreReport(ok=False, code=CODE_NO_SNAPSHOT,
                                 reason=_reason(CODE_NO_SNAPSHOT))
        return _summarise(results)


def _first_code(items) -> str:
    for item in items:
        if item.code:
            return item.code
    return ""


def _first_reason(items) -> str:
    for item in items:
        if item.reason:
            return item.reason
    return ""


# ---------------------------------------------------------------- 事实 → 视图
def _change_kind(pre_state: str, post_state: str) -> str:
    if pre_state == STATE_ABSENT and post_state in (STATE_FILE, STATE_DIR):
        return KIND_CREATE
    if pre_state in (STATE_FILE, STATE_DIR) and post_state == STATE_ABSENT:
        return KIND_DELETE
    if pre_state == STATE_FILE and post_state == STATE_FILE:
        return KIND_OVERWRITE
    if pre_state == STATE_DIR and post_state == STATE_DIR:
        return KIND_OVERWRITE
    if pre_state == STATE_ABSENT and post_state == STATE_ABSENT:
        return KIND_NOOP
    return KIND_UNKNOWN


def _change_of(entry: dict, post, *, at_capture: bool = False) -> FileChange:
    """一条改动的展示视图。

    ``at_capture=True`` 表示这是**捕获那一刻**的报告：改后状态本来就还不知道，所以
    "能不能恢复"不该在这里判成"不可恢复"（那会让人误以为快照失败了）。
    """
    before = str(entry.get("state") or STATE_UNSUPPORTED)
    after = str(post.get("state") or "") if isinstance(post, dict) else ""
    if at_capture:
        restorable = not entry.get("code")
        code = str(entry.get("code") or "")
    else:
        restorable, code = _restorable(entry, post)
    return FileChange(
        path=str(entry.get("path") or ""),
        given_path=str(entry.get("given_path") or ""),
        kind=_change_kind(before, after) if after else KIND_UNKNOWN,
        before=before,
        after=after or KIND_UNKNOWN,
        bytes_before=int(entry.get("bytes") or 0),
        bytes_after=int(post.get("bytes") or 0) if isinstance(post, dict) else 0,
        restorable=restorable,
        code=code,
        reason=_reason(code),
        captured_at=str(entry.get("captured_at") or ""),
        seq=int(entry.get("seq") or 0),
    )


def _restorable(entry: dict, post) -> tuple:
    """→ ``(能否恢复, 不能恢复的原因码)``：不确定就说不确定，不猜。"""
    state = str(entry.get("state") or "")
    if entry.get("blob_evicted"):
        return False, CODE_EVICTED
    if state == STATE_FILE:
        blob = str(entry.get("blob") or "")
        if not blob:
            return False, str(entry.get("code") or CODE_TOO_LARGE)
        if not post:
            return False, CODE_UNVERIFIED
        return True, ""
    if state == STATE_ABSENT:
        if not post:
            return False, CODE_UNVERIFIED
        return True, ""
    if state == STATE_DIR:
        tree = entry.get("tree")
        if not isinstance(tree, dict):
            return False, str(entry.get("code") or CODE_CAPTURE_FAILED)
        if not post:
            return False, CODE_UNVERIFIED
        return True, ""
    if state == STATE_TOO_LARGE:
        return False, str(entry.get("code") or CODE_TOO_LARGE)
    if state == STATE_UNSUPPORTED:
        return False, CODE_UNSUPPORTED
    return False, str(entry.get("code") or CODE_CAPTURE_FAILED)


def _dir_snapshot(target: str):
    """盘上 ``target`` 这棵树现在的 :class:`rewind_tree.TreeScan`（非目录 → ``None``）。"""
    return rewind_tree.scan(
        target,
        max_files=MAX_DIR_FILES, max_dirs=MAX_DIR_DIRS,
        max_bytes=MAX_DIR_BYTES, max_file_bytes=MAX_FILE_BYTES,
        max_depth=MAX_DIR_DEPTH)


def _dir_refused(canonical: str, code: str, kind: str, reason: str = "") -> RestoreResult:
    return RestoreResult(path=canonical, status=STATUS_REFUSED, code=code,
                         reason=reason or _reason(code), kind=kind)


def _map_tree_results(items, *, kind: str) -> list:
    """`rewind_tree` 的单步结论 → 账本的 ``RestoreResult``（中文文案只在这里翻）。"""
    out: list = []
    for item in items or ():
        path = str(item.get("path") or "")
        step = str(item.get("code") or "")
        size = int(item.get("bytes") or 0)
        if step == rewind_tree.RESULT_OK:
            out.append(RestoreResult(path=path, status=STATUS_RESTORED,
                                     bytes=size, kind=kind))
        elif step == rewind_tree.RESULT_ALREADY:
            out.append(RestoreResult(path=path, status=STATUS_ALREADY,
                                     bytes=size, kind=kind))
        elif step == rewind_tree.RESULT_ABSENT:
            out.append(RestoreResult(path=path, status=STATUS_ALREADY, kind=kind))
        elif step == rewind_tree.RESULT_BLOB_MISSING:
            out.append(_dir_refused(path, CODE_BLOB_MISSING, kind))
        elif step == rewind_tree.RESULT_CHANGED:
            out.append(_dir_refused(path, CODE_TARGET_CHANGED, kind,
                                    "这一项在这一轮之后又被改过（大小或修改时间变了），"
                                    "内容和快照对不上，没有覆盖"))
        elif step == rewind_tree.RESULT_DIR_FAILED:
            out.append(RestoreResult(path=path, status=STATUS_FAILED,
                                     code=CODE_DIR_UNWRITABLE,
                                     reason=_reason(CODE_DIR_UNWRITABLE), kind=kind))
        elif step == rewind_tree.RESULT_REMOVE_FAILED:
            out.append(RestoreResult(path=path, status=STATUS_FAILED,
                                     code=CODE_DIR_REMOVE_FAILED,
                                     reason=_reason(CODE_DIR_REMOVE_FAILED), kind=kind))
        else:
            out.append(RestoreResult(path=path, status=STATUS_FAILED,
                                     code=CODE_WRITE_FAILED,
                                     reason=_reason(CODE_WRITE_FAILED), kind=kind))
    return out


def _dir_skipped_results(canonical: str, tree: dict, kind: str) -> list:
    """快照里**没有副本**的那几块：逐条报"部分不可恢复"，点出路径与原因。"""
    out: list = []
    root = Path(canonical)
    for item in tree.get("skipped") or []:
        rel = str(item.get("rel") or "")
        code = str(item.get("code") or CODE_DIR_TRUNCATED)
        path = str(root / rel) if rel else canonical
        out.append(RestoreResult(path=path, status=STATUS_REFUSED, code=code,
                                 reason=_reason(code), kind=kind))
    if int(tree.get("skipped_more") or 0) > 0:
        out.append(RestoreResult(
            path=canonical, status=STATUS_REFUSED, code=CODE_DIR_TRUNCATED,
            reason=(f"{_reason(CODE_DIR_TRUNCATED)}；"
                    f"另外还有 {int(tree.get('skipped_more') or 0)} 项没有逐条列出"),
            kind=kind))
    return out


def _dir_matches_pre(scan, tree: dict) -> bool:
    """盘上这棵树是不是**改前那棵的子集**（每一项都能在改前清单里对上）。

    用途只有一个：恢复被打断后再来一次（"父目录先被重建"这类嵌套顺序）。盘上多出
    任何一项、或者某一项的大小/修改时间对不上，就返回 ``False``——那时是别人动过，
    不许覆盖。
    """
    dirs = set(tree.get("dirs") or [])
    files = {str(item.get("rel") or ""): (int(item.get("size") or 0),
                                          int(item.get("mtime_ns") or 0))
             for item in tree.get("files") or []}
    for node in scan.nodes:
        if node.kind == rewind_tree.KIND_DIR:
            if node.rel and node.rel not in dirs:
                return False
            continue
        if node.kind != rewind_tree.KIND_FILE:
            return False
        recorded = files.get(node.rel)
        if recorded is None:
            return False
        if recorded != (int(node.size), int(node.mtime_ns)):
            return False
    return True


def _restore_dir(turn_dir: Path, entry: dict, post) -> list:
    """目录树的恢复：**创建 / 删除 / 递归覆盖**三种，各有各的判据。

    判据统一是"指纹对不对"（:attr:`rewind_tree.TreeScan.signature`）：

    * 盘上这棵树 == 改前那棵 → 已经是改前状态（幂等，`already`）；
    * 盘上这棵树 == 改后那棵 → 这一轮之后没人动过它，可以动手；
    * 其它 → 有人动过，**一个字都不碰**，如实说 `rewind_target_changed`。

    三种情形：
    1. 改前不存在、改后是目录（**创建**）→ 撤掉整棵树（逐项再核一次 size/mtime）；
    2. 改前是目录、改后不存在（**删除/搬走**）→ 按副本重建（父目录按需创建）；
    3. 改前改后都是目录（**递归覆盖**）→ 撤掉这一轮新建的那些，再把改前那份写回去。
       快照不完整时**只写不删**：没进快照的那几块是用户原来就有的，删掉等于毁数据。
    """
    canonical = str(entry.get("path") or "")
    tree = entry.get("tree") if isinstance(entry.get("tree"), dict) else {}
    before = str(entry.get("state") or "")
    restorable, code = _restorable(entry, post)
    blob_dir = turn_dir / PRE_DIR_NAME
    now_state, _size, _mtime = _file_state(canonical)
    scan = _dir_snapshot(canonical) if now_state == STATE_DIR else None
    live_sig = scan.signature if scan is not None else ""
    pre_sig = str(tree.get("signature") or "")
    post_state = str(post.get("state") or "") if isinstance(post, dict) else ""
    post_sig = str(post.get("sha256") or "")
    post_truncated = bool(post.get("truncated")) if isinstance(post, dict) else False

    if before == STATE_DIR and post_state not in (STATE_DIR, STATE_ABSENT):
        # 这一轮把一个目录换成了别的东西（文件/链接）：我们没有"把它变回去"的副本语义，
        # 如实拒绝，绝不猜测着删。
        return [_dir_refused(
            canonical, CODE_TARGET_CHANGED, KIND_OVERWRITE,
            "这个路径上的目录在这一轮之后被换成了别的东西，状态对不上，没有动它")]

    if before == STATE_ABSENT:
        kind = KIND_CREATE
        if now_state == STATE_ABSENT:
            return [RestoreResult(path=canonical, status=STATUS_ALREADY, kind=kind)]
        if not restorable:
            return [_dir_refused(canonical, code, kind)]
        if now_state != STATE_DIR:
            return [_dir_refused(
                canonical, CODE_TARGET_CHANGED, kind,
                "这个位置现在不是当初建出来的那个目录，没有删除")]
        if not post_sig or live_sig != post_sig or post_truncated or scan.truncated:
            return [_dir_refused(
                canonical, CODE_TARGET_CHANGED, kind,
                "这个目录在这一轮之后又被改过（里面多了或少了东西），"
                "撤掉整个目录会把新内容一起删掉，所以没有动它")]
        results = _map_tree_results(
            rewind_tree.clear(canonical, scan.nodes), kind=kind)
        return results or [RestoreResult(path=canonical, status=STATUS_RESTORED,
                                         kind=kind)]

    if not isinstance(post, dict):
        return [_dir_refused(canonical, CODE_UNVERIFIED, KIND_UNKNOWN)]

    if post_state == STATE_ABSENT:
        kind = KIND_DELETE
        if not restorable:
            # 没有副本（被淘汰 / 采集失败）就没有可还原的东西：不许"重建"出一个空壳
            # 再说成功——那会让用户以为内容回来了。
            return [_dir_refused(canonical, code, kind)]
        if now_state == STATE_ABSENT:
            written = _map_tree_results(
                rewind_tree.write(canonical, tree, blob_dir), kind=kind)
            if not written:
                written = [RestoreResult(path=canonical, status=STATUS_RESTORED,
                                         kind=kind)]
            return written + _dir_skipped_results(canonical, tree, kind)
        if now_state == STATE_DIR and pre_sig and live_sig == pre_sig:
            return [RestoreResult(path=canonical, status=STATUS_ALREADY, kind=kind)]
        if pre_sig and scan is not None and _dir_matches_pre(scan, tree):
            # 嵌套恢复的中间态（父目录先被重建）：补齐缺的那些，别把已有的当"别人的"。
            written = _map_tree_results(
                rewind_tree.write(canonical, tree, blob_dir), kind=kind)
            return written + _dir_skipped_results(canonical, tree, kind)
        return [_dir_refused(
            canonical, CODE_TARGET_CHANGED, kind,
            "这个位置在这一轮之后又出现了内容（不是当初删掉的那一份），没有覆盖")]

    # 改前改后都是目录：递归覆盖。
    kind = KIND_OVERWRITE
    if pre_sig and live_sig == pre_sig:
        return [RestoreResult(path=canonical, status=STATUS_ALREADY, kind=kind)]
    if not restorable:
        return [_dir_refused(canonical, code, kind)]
    if not post_sig or live_sig != post_sig:
        return [_dir_refused(canonical, CODE_TARGET_CHANGED, kind)]
    complete = not (tree.get("skipped") or tree.get("truncated")
                    or int(tree.get("skipped_more") or 0))
    results: list = []
    if complete and not post_truncated and scan is not None and not scan.truncated:
        known = set(tree.get("dirs") or []) | {
            str(item.get("rel") or "") for item in tree.get("files") or []}
        extra = [node for node in scan.nodes if node.rel and node.rel not in known]
        results.extend(_map_tree_results(
            rewind_tree.clear(canonical, extra, remove_root=False), kind=kind))
    results.extend(_map_tree_results(
        rewind_tree.write(canonical, tree, blob_dir), kind=kind))
    results.extend(_dir_skipped_results(canonical, tree, kind))
    return results or [RestoreResult(path=canonical, status=STATUS_ALREADY, kind=kind)]


def _restore_entry(turn_dir: Path, entry: dict, post) -> list:
    """一条改动的恢复：文件 → 一条结论；目录树 → 多条（逐文件 / 逐块没救回来的）。"""
    before = str(entry.get("state") or "")
    after = str(post.get("state") or "") if isinstance(post, dict) else ""
    # 只有"改前就是目录"与"改前不存在、改后是目录"这两种属于目录树语义。改前是文件、
    # 改后成了目录那种错位交给文件那条路（它会如实拒绝），不在这里删一棵树。
    if before == STATE_DIR or (before == STATE_ABSENT and after == STATE_DIR):
        return _restore_dir(turn_dir, entry, post)
    return [_restore_one(turn_dir, entry, post)]


def _restore_one(turn_dir: Path, entry: dict, post) -> RestoreResult:
    canonical = str(entry.get("path") or "")
    before = str(entry.get("state") or "")
    restorable, code = _restorable(entry, post)
    pre_digest = str(entry.get("sha256") or "")
    now_state, _now_size, _mtime = _file_state(canonical)

    if before == STATE_ABSENT:
        # 这一轮**新建**了它：恢复 = 撤掉。当前已经不在 → 已经是改前状态。
        if now_state == STATE_ABSENT:
            return RestoreResult(path=canonical, status=STATUS_ALREADY,
                                 kind=KIND_CREATE)
        if not restorable:
            return RestoreResult(path=canonical, status=STATUS_REFUSED, code=code,
                                 reason=_reason(code), kind=KIND_CREATE)
        if now_state != STATE_FILE:
            return RestoreResult(path=canonical, status=STATUS_REFUSED,
                                 code=CODE_TARGET_CHANGED,
                                 reason="这个位置现在不是当初写出来的那个普通文件，没有删除",
                                 kind=KIND_CREATE)
        if _digest_file(canonical) != str(post.get("sha256") or ""):
            return RestoreResult(path=canonical, status=STATUS_REFUSED,
                                 code=CODE_TARGET_CHANGED,
                                 reason=_reason(CODE_TARGET_CHANGED),
                                 kind=KIND_CREATE)
        try:
            os.unlink(canonical)
        except OSError:
            return RestoreResult(path=canonical, status=STATUS_FAILED,
                                 code=CODE_WRITE_FAILED,
                                 reason=_reason(CODE_WRITE_FAILED),
                                 kind=KIND_CREATE)
        return RestoreResult(path=canonical, status=STATUS_RESTORED,
                             bytes=int(post.get("bytes") or 0), kind=KIND_CREATE)

    if before != STATE_FILE:
        # 目录/链接/超限/读不出来：这一项**没有副本**，所以答案是"不能恢复"，
        # 而不是"跳过"——静默跳过会让人以为撤销成功了。
        return RestoreResult(path=canonical, status=STATUS_REFUSED,
                             code=code or CODE_UNSUPPORTED,
                             reason=_reason(code or CODE_UNSUPPORTED),
                             kind=_change_kind(before, ""))

    # 有副本：把改前那份放回去。
    if now_state == STATE_FILE and pre_digest and _digest_file(canonical) == pre_digest:
        return RestoreResult(path=canonical, status=STATUS_ALREADY, kind=KIND_DELETE
                             if isinstance(post, dict)
                             and post.get("state") == STATE_ABSENT else KIND_OVERWRITE)
    if not restorable:
        return RestoreResult(path=canonical, status=STATUS_REFUSED, code=code,
                             reason=_reason(code), kind=KIND_OVERWRITE)
    if now_state != STATE_ABSENT:
        expected = str(post.get("sha256") or "") if isinstance(post, dict) else ""
        if now_state != STATE_FILE or not expected or _digest_file(canonical) != expected:
            return RestoreResult(path=canonical, status=STATUS_REFUSED,
                                 code=CODE_TARGET_CHANGED,
                                 reason=_reason(CODE_TARGET_CHANGED),
                                 kind=KIND_OVERWRITE)
    blob = turn_dir / PRE_DIR_NAME / str(entry.get("blob") or "")
    if not blob.is_file():
        return RestoreResult(path=canonical, status=STATUS_REFUSED,
                             code=CODE_BLOB_MISSING, reason=_reason(CODE_BLOB_MISSING),
                             kind=KIND_OVERWRITE)
    failed = _restore_bytes(blob, canonical, mtime_ns=int(entry.get("mtime_ns") or 0))
    if failed:
        return RestoreResult(path=canonical, status=STATUS_FAILED, code=failed,
                             reason=_reason(failed), kind=KIND_OVERWRITE)
    return RestoreResult(path=canonical, status=STATUS_RESTORED,
                         bytes=int(entry.get("bytes") or 0),
                         kind=KIND_DELETE if isinstance(post, dict)
                         and post.get("state") == STATE_ABSENT else KIND_OVERWRITE)


def _summarise(results) -> RestoreReport:
    counts = {STATUS_RESTORED: 0, STATUS_ALREADY: 0, STATUS_REFUSED: 0,
              STATUS_FAILED: 0, STATUS_SKIPPED: 0}
    for item in results:
        counts[item.status] = counts.get(item.status, 0) + 1
    blocking = [item for item in results
                if item.status in (STATUS_REFUSED, STATUS_FAILED)]
    code = blocking[0].code if blocking else ""
    reason = blocking[0].reason if blocking else ""
    return RestoreReport(
        ok=not blocking,
        results=tuple(results),
        restored=counts[STATUS_RESTORED],
        already=counts[STATUS_ALREADY],
        refused=counts[STATUS_REFUSED],
        failed=counts[STATUS_FAILED],
        skipped=counts[STATUS_SKIPPED],
        code=code, reason=reason)


# ---------------------------------------------------------------- 公开 API
def snapshot_turn(config, session_id, turn_id, paths=(), *,
                  character_id=ASSISTANT_NAMESPACE, close=False) -> SnapshotReport:
    """在工具动手**之前**给 ``paths`` 各留一份改前副本（同一回合内幂等，先到先得）。

    ``close=True`` 等价于再调一次 :func:`settle_turn` 并收口：把"改成了什么样"记下来，
    之后 ``restore_*`` 才能判断文件有没有被外部改过。写失败不抛，结论在报告里。
    """
    store = _Store(config, session_id, turn_id, character_id=character_id)
    report = store.capture(paths)
    if close:
        settled = store.settle(close=True)
        report = SnapshotReport(
            ok=bool(report.ok and settled.ok),
            captured=report.captured, existing=report.existing,
            settled=settled.settled, failed=report.failed,
            bytes_stored=report.bytes_stored,
            code=report.code or settled.code,
            reason=report.reason or settled.reason,
            changes=report.changes)
    return report


def settle_turn(config, session_id, turn_id, paths=None, *,
                character_id=ASSISTANT_NAMESPACE, close=True) -> SnapshotReport:
    """记下"这一轮把它们改成了什么样"（幂等）。``paths`` 省略 = 本回合全部条目。"""
    store = _Store(config, session_id, turn_id, character_id=character_id)
    return store.settle(paths, close=close)


def list_changes(config, session_id, turn_id, *,
                 character_id=ASSISTANT_NAMESPACE) -> tuple:
    """这一轮改了哪些文件、每个文件改前/改后状态、能不能恢复（**永不抛**）。"""
    return _Store(config, session_id, turn_id,
                  character_id=character_id).changes()


def turn_dir(config, session_id, turn_id, *, character_id=ASSISTANT_NAMESPACE):
    """→ 这一回合的快照目录（不存在也返回路径；诊断/界面/清点用）。"""
    return _journal.rewind_dir(config, session_id, turn_id, character_id=character_id)


def restore_turn(config, session_id, turn_id, *, character_id=ASSISTANT_NAMESPACE,
                 paths=None) -> RestoreReport:
    """把这一轮的改动整体撤回（``paths`` 给出时只撤列出的那些）；幂等、可重复调用。"""
    return _Store(config, session_id, turn_id,
                  character_id=character_id).restore(paths)


def restore_file(config, session_id, turn_id, path, *,
                 character_id=ASSISTANT_NAMESPACE) -> RestoreReport:
    """只撤回这一轮对 ``path`` 的那处改动。"""
    return restore_turn(config, session_id, turn_id,
                        character_id=character_id, paths=[path])


def forget_turn(config, session_id, turn_id, *,
                character_id=ASSISTANT_NAMESPACE) -> bool:
    """丢掉一个回合的快照（会话被删、或用户明确"这条记录不要了"）。"""
    store = _Store(config, session_id, turn_id, character_id=character_id)
    if not store.enabled:
        return False
    removed = False
    with _LOCK:
        if store.dir.is_dir():
            shutil.rmtree(store.dir, ignore_errors=True)
            removed = True
        tomb = store._tombstone_path()
        if tomb is not None:
            try:
                tomb.unlink()
                removed = True
            except OSError:
                pass
    return removed


class TurnRewind:
    """一个回合的快照**边界**（绑定 ``config`` + 会话 + 回合），给写盘原语用。

    与 ``turn_journal.TurnJournal`` 完全同形：``turn.prepare_turn`` 造一个、挂在
    ``AgentRuntime.rewind`` 上，``ToolRegistry`` 在每次工具调用前后经
    ``pet.chat.rewind_scope`` 调到这里的 :meth:`capture` / :meth:`settle`。写盘原语
    （``agent_write`` 的五个落盘点、以及所有最终走到它们的工具）因此**不需要知道**
    这一轮是谁、快照放哪。

    **它不抛**：快照是旁路，任何失败只意味着"这一轮撤不回来"，绝不允许变成
    "文件写不进去"。所以每个公开方法都把异常收成一份 ``ok=False`` 的报告。

    三个方法与内核的关系是**一对一**的（不另造语义）：
    ``capture`` → :func:`snapshot_turn`，``settle`` → :func:`settle_turn`，
    ``restore`` → :func:`restore_turn`。
    """

    def __init__(self, config, session_id, turn_id, *,
                 character_id=ASSISTANT_NAMESPACE):
        self.config = config
        self.session_id = str(session_id or "")
        self.turn_id = str(turn_id or "")
        self.character_id = str(character_id or ASSISTANT_NAMESPACE)
        self._store = _Store(
            config, self.session_id, self.turn_id, character_id=self.character_id)

    # ------------------------------------------------------------ 事实
    @property
    def enabled(self) -> bool:
        """这一轮**有没有**快照落点（非助手命名空间 / 非法 id / 没有配置目录 → 否）。"""
        return bool(self._store.enabled)

    @property
    def directory(self):
        """快照目录（诊断/清点用；不存在也返回路径，不可用返回 ``None``）。"""
        return self._store.dir if self._store.enabled else None

    # ------------------------------------------------------------ 捕获 / 收口
    def capture(self, paths) -> SnapshotReport:
        """给 ``paths`` 拍改前副本（同一回合内幂等：先到的那份就是"改前"）。"""
        if not self.enabled:
            return SnapshotReport(ok=False, code=CODE_DISABLED,
                                  reason=_reason(CODE_DISABLED))
        try:
            return self._store.capture(paths)
        except Exception:  # noqa: BLE001 - 旁路：捕获失败只让这一条不可回退
            log.warning("回合快照捕获异常：%s", self.turn_id, exc_info=True)
            return SnapshotReport(ok=False, code=CODE_CAPTURE_FAILED,
                                  reason=_reason(CODE_CAPTURE_FAILED))

    def settle(self, paths=None, *, close: bool = False) -> SnapshotReport:
        """记下"改成了什么样"；``close=True`` 还顺手把这一轮定稿。"""
        if not self.enabled:
            return SnapshotReport(ok=False, code=CODE_DISABLED,
                                  reason=_reason(CODE_DISABLED))
        try:
            return self._store.settle(paths, close=bool(close))
        except Exception:  # noqa: BLE001 - 旁路：收口失败只让这一轮不可回退
            log.warning("回合快照收口异常：%s", self.turn_id, exc_info=True)
            return SnapshotReport(ok=False, code=CODE_SETTLE_MISSING,
                                  reason=_reason(CODE_SETTLE_MISSING))

    def close(self) -> SnapshotReport:
        """回合收口：把本回合每条条目的"改后状态"补齐并定稿（幂等）。"""
        return self.settle(None, close=True)

    # ------------------------------------------------------------ 读 / 恢复
    def changes(self) -> tuple:
        """这一轮改了哪些文件（**永不抛**）。"""
        try:
            return self._store.changes()
        except Exception:  # noqa: BLE001 - 读侧同样不许炸
            log.warning("回合改动列举异常：%s", self.turn_id, exc_info=True)
            return ()

    def restore(self, paths=None) -> RestoreReport:
        """把这一轮的改动撤回（幂等；``paths`` 给出时只撤列出的那些）。"""
        if not self.enabled:
            return RestoreReport(ok=False, code=CODE_DISABLED,
                                 reason=_reason(CODE_DISABLED))
        try:
            return self._store.restore(paths)
        except Exception:  # noqa: BLE001 - 恢复失败必须收成一份报告，不许炸界面
            log.warning("回合恢复异常：%s", self.turn_id, exc_info=True)
            return RestoreReport(ok=False, code=CODE_WRITE_FAILED,
                                 reason=_reason(CODE_WRITE_FAILED))


__all__ = [
    "CHUNK_BYTES", "CODE_BLOB_MISSING", "CODE_CAPTURE_FAILED", "CODE_DIR_LINK_SKIPPED",
    "CODE_DIR_REMOVE_FAILED", "CODE_DIR_SPECIAL", "CODE_DIR_TOO_LARGE",
    "CODE_DIR_TRUNCATED", "CODE_DIR_UNREADABLE", "CODE_DIR_UNWRITABLE",
    "CODE_DISABLED", "CODE_EVICTED", "CODE_NO_SNAPSHOT", "CODE_SETTLE_MISSING",
    "CODE_TARGET_CHANGED", "CODE_TOO_LARGE", "CODE_TURN_FULL", "CODE_UNSUPPORTED",
    "CODE_UNVERIFIED", "CODE_WRITE_FAILED",
    "EVICTED_DIR_NAME", "FileChange", "KIND_CREATE", "KIND_DELETE", "KIND_NOOP",
    "KIND_OVERWRITE", "KIND_TURN_EVICTED", "KIND_UNKNOWN",
    "MAX_CHANGES_PER_TURN", "MAX_DIR_BYTES", "MAX_DIR_DIRS", "MAX_DIR_DEPTH",
    "MAX_DIR_FILES", "MAX_FILE_BYTES", "MAX_HASH_BYTES", "MAX_TOMBSTONES",
    "MAX_TOTAL_BYTES", "MAX_TURNS", "MAX_TURN_BYTES",
    "POST_DIR_NAME", "PRE_DIR_NAME", "REASONS", "RestoreReport", "RestoreResult",
    "STATUS_ALREADY", "STATUS_FAILED", "STATUS_REFUSED", "STATUS_RESTORED",
    "STATUS_SKIPPED", "STATE_ABSENT", "STATE_DIR", "STATE_EVICTED", "STATE_FAILED",
    "STATE_FILE", "STATE_TOO_LARGE", "STATE_UNSUPPORTED", "SnapshotReport",
    "TurnRewind", "TURN_FILE_NAME", "VERSION",
    "forget_turn", "list_changes", "restore_file", "restore_turn", "settle_turn",
    "snapshot_turn", "turn_dir",
]
