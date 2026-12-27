# -*- coding: utf-8 -*-
"""压缩包：列目录 + 取正文，**每一步都有硬上限**。

用户把「资料.zip」拖进来时此前只得到一句"暂不支持 .zip"。本模块把这条路打开，
并且把"压缩炸弹"当成首先要防的东西——它比功能本身更容易出事：

* **成员数**上限 :data:`MAX_ARCHIVE_MEMBERS`：到上限就停止列名单；
* **解压后总大小**上限 :data:`MAX_ARCHIVE_TOTAL_BYTES`：按成员声明的大小先算，
  超了就连正文都不读（1 KB 的 zip 声明出 10 GB 是压缩炸弹的经典形态）；
* **单个成员读取**上限 :data:`MAX_ARCHIVE_MEMBER_BYTES`：读取本身封顶——
  **声明大小可以撒谎**，所以不许"按它说的大小去读"；
* **解压扫描**上限 :data:`MAX_ARCHIVE_SCAN_BYTES`：`.tar.gz` 只能边解边看头部，
  整条解压流有字节预算，超了立刻停（不是解完再看大小）；
* **嵌套层数**上限 :data:`MAX_ARCHIVE_DEPTH` = 1：里层压缩包只列出来，不往里拆。

两条纪律：

1. **添加阶段零解析**：`validate_attachment_additions` 只 `stat` 压缩包的大小，
   一次都不打开（`tests/test_attachment_file_handling.py` 用炸弹钉住）；
2. **只读不落地**：成员名里的 `../` 只当名字显示，任何路径都不会写到磁盘。

不支持的格式（`.7z` / `.rar` / `.bz2` / `.xz`）**明确拒绝并说明原因**——stdlib 读不了，
而本批不引新依赖。
"""

from __future__ import annotations

import gzip
import io
import struct
import tarfile
import zipfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

#: 一次最多看多少个成员（列名单与遍历都受它约束）。
MAX_ARCHIVE_MEMBERS = 2000
#: 所有成员**声明**的解压后总大小上限；超过就不读任何正文（防压缩炸弹）。
MAX_ARCHIVE_TOTAL_BYTES = 128 * 1024 * 1024
#: 单个成员读取的字节上限（读取时封顶，不信头部声明）。
MAX_ARCHIVE_MEMBER_BYTES = 16 * 1024 * 1024
#: `.tar.gz` 这类"必须边解边看"的格式，一次展开最多解压出多少字节。
MAX_ARCHIVE_SCAN_BYTES = 64 * 1024 * 1024
#: 嵌套层数上限：1 = 只读这一层，里层压缩包只列名字。
MAX_ARCHIVE_DEPTH = 1
#: 清单里最多列多少个成员名字（再多就只给数字，避免撑爆上下文）。
MAX_LISTED_MEMBERS = 60

#: 能读的压缩格式（stdlib 自带解压器）。
ZIP_SUFFIXES = frozenset({".zip"})
TAR_SUFFIXES = frozenset({".tar"})
COMPOUND_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz")
GZIP_SUFFIXES = frozenset({".gz"})
ARCHIVE_EXTENSIONS = frozenset(ZIP_SUFFIXES | TAR_SUFFIXES | GZIP_SUFFIXES)
#: 明确的"压缩包但我们读不了"（拒绝时要给出原因，不许含糊）。
UNSUPPORTED_ARCHIVE_SUFFIXES = frozenset({".7z", ".rar", ".bz2", ".xz", ".zst", ".cab", ".iso"})


class ArchiveError(ValueError):
    """压缩包读不出来时的可预期失败（``code`` 给程序读，消息给用户看）。

    单独一个类而不是复用 `fs_structured.StructuredError`：本模块**在 import 期
    只碰 stdlib**，`fs_structured`（连带 `agent_tools`）属于重链，不许进附件的
    import 路径（见 `docs/PR-REPORT-STARTUP-IMPORT-2026-10-30.md`）。两者都是
    ``ValueError``，调用方按 ``ValueError`` 兜得住。
    """

    def __init__(self, message, code: str = "archive_failed"):
        super().__init__(message)
        self.code = str(code or "archive_failed")


@dataclass(frozen=True)
class ArchiveMember:
    """名单里的一个成员。``label`` 是给用户看的类别，``readable`` 表示我们会取它正文。"""

    name: str
    size: int
    label: str
    readable: bool


@dataclass(frozen=True)
class ArchiveListing:
    """一次列名单的结果。``refused`` 非空时**不要**再读正文（炸弹/超限）。"""

    kind: str
    members: tuple = ()
    total: int = 0
    truncated: bool = False
    refused: str = ""
    notes: tuple = field(default_factory=tuple)


def _suffix_of(name: str) -> str:
    """名字的最后一段后缀（小写，含点）；没有后缀返回空串。

    不用 `Path(name).suffix`：列名单时每个成员都要问一次，`pathlib` 的构造与解析
    在 5000 成员的包上是实测 46% 的时间（报告 §2.3 的 profiler 输出）。这里只做一次
    `rfind`，语义与 `Path.suffix` 一致（`.gitignore` 这种"点在最前"的不算后缀）。
    """
    base = str(name or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    dot = base.rfind(".")
    return base[dot:].lower() if dot > 0 else ""


def archive_kind(path) -> str:
    """→ ``"zip"`` / ``"tar"`` / ``"tar.gz"`` / ``"gz"`` / ``"unsupported"`` / ``""``。

    复合后缀（``.tar.gz``）必须先于单后缀判断，否则 ``资料.tar.gz`` 会被当成一份 gz。
    """
    name = str(getattr(path, "name", path) or "").lower()
    for suffix in COMPOUND_ARCHIVE_SUFFIXES:
        if name.endswith(suffix):
            return "tar.gz"
    suffix = _suffix_of(name)
    if suffix in ZIP_SUFFIXES:
        return "zip"
    if suffix in TAR_SUFFIXES:
        return "tar"
    if suffix in GZIP_SUFFIXES:
        return "gz"
    if suffix in UNSUPPORTED_ARCHIVE_SUFFIXES:
        return "unsupported"
    return ""


def unsupported_reason(path) -> str:
    """读不了的压缩格式：一句能照做的解释（不许含糊成"暂不支持"）。"""
    suffix = Path(str(getattr(path, "name", path))).suffix.lower()
    return (f"暂不支持 {suffix} 压缩包：本版本只能读 .zip / .tar / .tar.gz / .tgz / .gz"
            "（7z、RAR、bz2、xz 需要额外的解压库，没有内置）。"
            "可以先用解压软件解出来，再把里面的文件拖进来")


@lru_cache(maxsize=256)
def _label_for(suffix: str, nested: bool) -> tuple[str, bool]:
    """按后缀算类别（**缓存**：5000 成员的包会问 2000 次，`mimetypes` 每次都要跑正则）。

    实测：不缓存时 `list_members` 34.6 ms / 缓存后 19.9 ms（5000 成员包，报告 §2.3）。
    """
    from .attachments import (
        DOCUMENT_EXTENSIONS,
        DOCX_EXTENSIONS,
        TEXT_EXTENSIONS,
        _suffix_is_image,
    )

    if nested:
        return "压缩包（嵌套不拆）", False
    if suffix in TEXT_EXTENSIONS:
        return "文本", True
    if suffix in DOCX_EXTENSIONS:
        return "Word（不在这里读）", False
    if suffix in DOCUMENT_EXTENSIONS:
        return "表格/幻灯片/PDF（不在这里读）", False
    if _suffix_is_image(suffix):
        return "图片（不取正文）", False
    return "其它（不取正文）", False


@lru_cache(maxsize=MAX_ARCHIVE_MEMBERS)
def _member_label(name: str) -> tuple[str, bool]:
    """成员名 → ``(类别, 会不会取正文)``。类别只用于清单，不做安全判断。

    按**成员名**缓存（不只是按后缀）：列一份 2000 成员的名单要问 2000 次，
    两次打开同一份压缩包时第二次是纯命中。
    """
    return _label_for(_suffix_of(name), bool(archive_kind(name)))


def _members_from_zip(path: Path) -> ArchiveListing:
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
    total = len(infos)
    declared = sum(max(0, int(info.file_size)) for info in infos)
    notes = []
    refused = ""
    if declared > MAX_ARCHIVE_TOTAL_BYTES:
        declared_mb = declared / (1024 * 1024)
        limit_mb = MAX_ARCHIVE_TOTAL_BYTES // (1024 * 1024)
        refused = (f"这个压缩包解压后共 {declared_mb:.1f} MB，超过上限 {limit_mb} MB"
                   "（这种大小比例通常是压缩炸弹）：没有展开正文")
    members = []
    for info in infos[:MAX_ARCHIVE_MEMBERS]:
        if info.is_dir():
            continue
        label, readable = _member_label(info.filename)
        if label == "压缩包（嵌套不拆）":
            notes.append(f"{info.filename} 本身是压缩包：嵌套层数上限 "
                         f"{MAX_ARCHIVE_DEPTH}，没有再往里拆")
        members.append(ArchiveMember(
            name=info.filename, size=max(0, int(info.file_size)),
            label=label, readable=readable and not refused))
    return ArchiveListing(
        kind="zip", members=tuple(members), total=total,
        truncated=total > MAX_ARCHIVE_MEMBERS, refused=refused,
        notes=tuple(notes))


class _BoundedStream(io.RawIOBase):
    """有字节预算的只读包装：`.tar.gz` 边解边看，超预算立刻中止。

    为什么要包一层而不是"解完再看大小"：`.tar.gz` 没有随机访问，列名单就得把整条
    解压流走一遍——一个 1 KB 的文件可以解出 10 GB。预算在 `read` 里扣，所以**任何**
    读取路径（tarfile 自己也是）都被同一条线兜住。
    """

    def __init__(self, raw, limit: int):
        self._raw = raw
        self._left = max(0, int(limit))

    def readable(self) -> bool:  # noqa: D401 - io 接口
        return True

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        if self._left <= 0:
            raise ArchiveError(
                f"解压量超过单次上限 {MAX_ARCHIVE_SCAN_BYTES // (1024 * 1024)} MB："
                "停下来没有继续（这种文件可能是压缩炸弹）", code="archive_bomb")
        want = self._left if size is None or size < 0 else min(size, self._left)
        data = self._raw.read(want)
        self._left -= len(data)
        return data


def _members_from_tar(path: Path, *, compressed: bool) -> ArchiveListing:
    notes = []
    members: list[ArchiveMember] = []
    total = 0
    refused = ""
    if compressed:
        raw = gzip.open(path, "rb")
        stream = _BoundedStream(raw, MAX_ARCHIVE_SCAN_BYTES)
        mode = "r|"
    else:
        stream = path.open("rb")
        mode = "r:"
    try:
        with tarfile.open(fileobj=stream, mode=mode) as tar:
            for member in tar:
                if not member.isfile():
                    continue
                total += 1
                if total > MAX_ARCHIVE_MEMBERS:
                    continue
                label, readable = _member_label(member.name)
                if label == "压缩包（嵌套不拆）":
                    notes.append(f"{member.name} 本身是压缩包：嵌套层数上限 "
                                 f"{MAX_ARCHIVE_DEPTH}，没有再往里拆")
                members.append(ArchiveMember(
                    name=member.name, size=max(0, int(member.size)),
                    label=label, readable=readable and not refused))
    except ArchiveError as exc:
        refused = str(exc)
    finally:
        try:
            stream.close()
        except OSError:
            pass
    declared = sum(member.size for member in members)
    if not refused and declared > MAX_ARCHIVE_TOTAL_BYTES:
        declared_mb = declared / (1024 * 1024)
        limit_mb = MAX_ARCHIVE_TOTAL_BYTES // (1024 * 1024)
        refused = (f"这个压缩包解压后共 {declared_mb:.1f} MB，超过上限 {limit_mb} MB"
                   "（这种大小比例通常是压缩炸弹）：没有展开正文")
        members = [ArchiveMember(m.name, m.size, m.label, False) for m in members]
    return ArchiveListing(
        kind="tar.gz" if compressed else "tar", members=tuple(members), total=total,
        truncated=total > MAX_ARCHIVE_MEMBERS, refused=refused, notes=tuple(notes))


def _gzip_declared_size(path: Path) -> int | None:
    """gz 尾部 ISIZE（解压后大小的低 32 位）；读不到就返回 None。

    只用来提前说一句"可能很大"：它是模 2**32 的，不许当成精确值。
    """
    try:
        with path.open("rb") as handle:
            handle.seek(-4, io.SEEK_END)
            payload = handle.read(4)
        if len(payload) != 4:
            return None
        return int(struct.unpack("<I", payload)[0])
    except OSError:
        return None


def _members_from_gz(path: Path) -> ArchiveListing:
    inner = path.name[:-3] if path.name.lower().endswith(".gz") else path.stem
    declared = _gzip_declared_size(path)
    refused = ""
    if declared is not None and declared > MAX_ARCHIVE_TOTAL_BYTES:
        declared_mb = declared / (1024 * 1024)
        limit_mb = MAX_ARCHIVE_TOTAL_BYTES // (1024 * 1024)
        refused = (f"这个 .gz 文件解压后约 {declared_mb:.1f} MB，超过上限 {limit_mb} MB"
                   "（可能是压缩炸弹）：没有展开正文")
    label, readable = _member_label(inner)
    member = ArchiveMember(name=inner, size=-1 if declared is None else declared,
                           label=label, readable=readable and not refused)
    return ArchiveListing(kind="gz", members=(member,), total=1, truncated=False,
                          refused=refused)


def list_members(path) -> ArchiveListing:
    """列出一份压缩包的成员（有界）。读不了抛 :class:`ArchiveError`。"""
    target = Path(str(path))
    kind = archive_kind(target)
    try:
        if kind == "zip":
            return _members_from_zip(target)
        if kind == "tar":
            return _members_from_tar(target, compressed=False)
        if kind == "tar.gz":
            return _members_from_tar(target, compressed=True)
        if kind == "gz":
            return _members_from_gz(target)
    except ArchiveError:
        raise
    except (OSError, EOFError, zipfile.BadZipFile, zipfile.LargeZipFile, tarfile.TarError,
            gzip.BadGzipFile, RuntimeError, NotImplementedError, ValueError) as exc:
        raise ArchiveError("这个压缩包读不出来（可能已损坏或加密）",
                           code="archive_unreadable") from exc
    if kind == "unsupported":
        raise ArchiveError(unsupported_reason(target), code="archive_unsupported")
    raise ArchiveError(f"{target.name} 不是一个压缩包", code="archive_unsupported")


# ---------------------------------------------------------------- 取正文

def _decode_prefix(payload: bytes, *, more_bytes: bool) -> tuple:
    """解一段前缀字节；尾部切在半个字符上时最多回退 3 字节（不替换、不猜编码）。"""
    from .attachments import decode_text_prefix

    return decode_text_prefix(payload, more_bytes=more_bytes)


def _cap_bytes(chars: int) -> int:
    """一个成员最多读多少字节：**自己的上限**，不信压缩包头里声明的大小。"""
    return min(MAX_ARCHIVE_MEMBER_BYTES, max(4, int(chars) * 4 + 4))


def _decode_member(payload: bytes, *, more: bool, chars: int, name: str) -> tuple[str, bool]:
    try:
        text, _meta = _decode_prefix(payload, more_bytes=more)
    except ArchiveError:
        raise
    except ValueError as exc:       # fs_structured / attachments 的解码错误都是 ValueError
        raise ArchiveError(
            f"成员 {name} 不是文本：{exc}", code="archive_member_not_text") from exc
    truncated = more or len(text) > chars
    return text[:chars], truncated


def _collect_bodies_of_zip(target: Path, wanted, *, budget: int) -> list:
    bodies = []
    used = 0
    # **只打开一次**：按成员重新打开等于每读一个成员就把整份中央目录解析一遍
    # （实测 5000 成员包从 1181 ms 降到下面的数字，见报告 §2）。
    with zipfile.ZipFile(target) as archive:
        for name in wanted:
            remaining = budget - used
            if remaining <= 0:
                break
            try:
                info = archive.getinfo(name)
            except KeyError as exc:
                raise ArchiveError(f"压缩包里没有 {name}",
                                   code="archive_no_member") from exc
            with archive.open(info) as stream:
                payload = stream.read(_cap_bytes(remaining) + 1)
            more = len(payload) > _cap_bytes(remaining)
            text, truncated = _decode_member(
                payload[:_cap_bytes(remaining)], more=more, chars=remaining, name=name)
            bodies.append((name, text, truncated))
            used += len(text)
    return bodies


def _collect_bodies_of_tar(target: Path, wanted, *, budget: int,
                           compressed: bool) -> list:
    bodies = []
    used = 0
    order = {name: index for index, name in enumerate(wanted)}
    collected: dict = {}
    if compressed:
        stream = _BoundedStream(gzip.open(target, "rb"), MAX_ARCHIVE_SCAN_BYTES)
        mode = "r|"
    else:
        stream = target.open("rb")
        mode = "r:"
    try:
        with tarfile.open(fileobj=stream, mode=mode) as tar:
            for member in tar:
                if member.name not in order or not member.isfile():
                    continue
                remaining = budget - used
                if remaining <= 0:
                    break
                handle = tar.extractfile(member)
                if handle is None:
                    collected[member.name] = (f"[读取失败：压缩包里的 {member.name} 读不出来]",
                                              False)
                    continue
                cap = _cap_bytes(remaining)
                payload = handle.read(cap + 1)
                text, truncated = _decode_member(
                    payload[:cap], more=len(payload) > cap, chars=remaining,
                    name=member.name)
                collected[member.name] = (text, truncated)
                used += len(text)
    finally:
        try:
            stream.close()
        except OSError:
            pass
    for name in wanted:
        if name in collected:
            text, truncated = collected[name]
            bodies.append((name, text, truncated))
    return bodies


def _collect_bodies_of_gz(target: Path, wanted, *, budget: int) -> list:
    name = wanted[0] if wanted else ""
    if not name:
        return []
    cap = _cap_bytes(budget)
    with gzip.open(target, "rb") as handle:
        payload = handle.read(cap + 1)
    text, truncated = _decode_member(
        payload[:cap], more=len(payload) > cap, chars=budget, name=name)
    return [(name, text, truncated)]


def _collect_bodies(target: Path, kind: str, wanted, *, budget: int) -> list:
    """按 ``wanted`` 顺序取成员正文 → ``[(成员名, 文本, 是否截断)]``，**一次打开/一次遍历**。

    三种格式各自的"一次"：zip 打开一次中央目录；tar 打开一次；tar.gz 只能顺流走一遍
    （它有随机访问代价，逐成员重开会把整条解压流重走 N 遍，那是 O(n²) 的解压量）。
    ``budget`` 是这些正文加起来最多多少字符——放不下就停，调用方拿到的顺序仍是
    ``wanted`` 的顺序。
    """
    if not wanted or budget <= 0:
        return []
    try:
        if kind == "zip":
            return _collect_bodies_of_zip(target, wanted, budget=budget)
        if kind == "tar":
            return _collect_bodies_of_tar(target, wanted, budget=budget, compressed=False)
        if kind == "tar.gz":
            return _collect_bodies_of_tar(target, wanted, budget=budget, compressed=True)
        if kind == "gz":
            return _collect_bodies_of_gz(target, wanted, budget=budget)
    except ArchiveError:
        raise
    except (OSError, EOFError, zipfile.BadZipFile, zipfile.LargeZipFile, tarfile.TarError,
            gzip.BadGzipFile, RuntimeError, NotImplementedError, ValueError) as exc:
        raise ArchiveError("这个压缩包读不出来（可能已损坏或加密）",
                           code="archive_unreadable") from exc
    return []


def extract_member_text(path, name: str, *, max_chars: int = 20000) -> tuple[str, bool]:
    """取压缩包里**某一个**成员的正文 → ``(文本, 是否截断)``。

    读取字节数封顶在 ``min(MAX_ARCHIVE_MEMBER_BYTES, max_chars*4+4)``——**不信头部
    声明的大小**，所以成员声明 10 GB 也只读这一小段。取不到/不是文本都抛
    :class:`ArchiveError`（消息给用户看）。
    """
    target = Path(str(path))
    kind = archive_kind(target)
    if kind not in ("zip", "tar", "tar.gz", "gz"):
        raise ArchiveError(unsupported_reason(target) if kind == "unsupported"
                           else f"{target.name} 不是一个压缩包",
                           code="archive_unsupported")
    chars = max(0, int(max_chars))
    bodies = _collect_bodies(target, kind, [str(name)], budget=chars)
    if not bodies:
        raise ArchiveError(f"压缩包里没有 {name}", code="archive_no_member")
    text, truncated = bodies[0][1], bodies[0][2]
    return text, truncated


# ---------------------------------------------------------------- 附件取材正文

def _size_text(size: int) -> str:
    if size < 0:
        return "大小未知"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def archive_text(path, *, max_chars: int = 20000) -> tuple[str, bool]:
    """一份压缩包附件 → ``(正文, 是否截断)``：先列目录，再按顺序取文本成员正文。

    正文里有三样东西必须出现（用户要能判断自己发的到底是什么）：
    成员清单、每个成员的类别、以及**为什么某些成员没有正文**。撞上任何上限都如实
    写在正文里，不静默截断。
    """
    target = Path(str(path))
    budget = max(0, int(max_chars))
    listing = list_members(target)
    lines: list[str] = []
    truncated = False
    kind_label = {"zip": "ZIP", "tar": "TAR", "tar.gz": "TAR.GZ", "gz": "GZ"}.get(
        listing.kind, listing.kind.upper())
    head = f"压缩包 {target.name}（{kind_label}）：共 {listing.total} 个成员"
    if listing.truncated:
        head += (f"，超过单次 {MAX_ARCHIVE_MEMBERS} 个成员的上限：只看了前 "
                 f"{MAX_ARCHIVE_MEMBERS} 个")
        truncated = True
    if listing.refused:
        head += f"。{listing.refused}"
        truncated = True
    lines.append(head + "。")
    for note in listing.notes:
        lines.append(f"（{note}）")
    listed = list(listing.members)
    if len(listed) > MAX_LISTED_MEMBERS:
        listed = listed[:MAX_LISTED_MEMBERS]
        lines.append(f"（成员清单只列前 {MAX_LISTED_MEMBERS} 个，还有 "
                     f"{len(listing.members) - MAX_LISTED_MEMBERS} 个没有列出）")
    lines.append("成员清单：")
    for index, member in enumerate(listed, start=1):
        lines.append(f"{index}. {member.name} · {_size_text(member.size)} · {member.label}")
    unreadable = [member for member in listed if not member.readable]
    if unreadable:
        labels = "、".join(sorted({member.label for member in unreadable}))
        lines.append(f"（{len(unreadable)} 个成员不取正文：{labels}。"
                     "要在那里读，请先解压出来再单独发）")
    used = len("\n".join(lines))
    if listing.refused:
        return "\n".join(lines), True
    wanted = [member.name for member in listed if member.readable]
    bodies = _collect_bodies(target, listing.kind, wanted, budget=max(0, budget - used))
    for name, body, body_truncated in bodies:
        block = f"【{name}】\n{body}"
        if body_truncated:
            block += "\n（这个成员的正文超出预算，已截断）"
            truncated = True
        lines.append(block)
        used += len(block) + 1
    skipped = len(wanted) - len(bodies)
    if skipped:
        lines.append(f"（上下文字数预算用尽：后面 {skipped} 个成员的正文没有带进来）")
        truncated = True
    return "\n".join(lines), truncated
