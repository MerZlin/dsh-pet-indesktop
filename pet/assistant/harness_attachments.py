# -*- coding: utf-8 -*-
"""把这一轮用户选的附件**按回合复制进工作区**（`<工作区>/.dsh-attachments/<turn>/`）。

**为什么要复制**：Harness 引擎的工具在它自己的工作区里跑，而附件取材链只把正文摘录
拼进请求（`.docx` 解出文字、再长也只是一段文本）。于是"把报告改成两页"这类任务里
模型**看不到那份文件本身**——它既打不开、也改不了，只能说"我看到了正文"。这里把
用户选的原始文件按回合复制进工作区，正文里再明确列出**工作区相对路径**，模型才真的
能按路径读/改这一份文件。

四条纪律：

1. **字节就是证据**：复制时边读边算 sha256，落盘后再算一次目标文件的指纹，两者不等
   就是复制失败（不是"警告一下继续"）。同时比对源文件复制前后的 `size`/`mtime_ns`
   ——复制期间被别的程序改了，这一份也不再是用户选的那一份，按失败处理。
2. **失败可见、绝不静默降级**：任何一个文件没复制成功、超预算、建不了目录，整轮
   返回 `ok=False` + 人话原因；调用方据此**不发送**这一句（否则正文里写的路径指向
   一份不存在的文件，比不带附件更坏）。已经写下的半份副本当场收回。
3. **路径逃逸与同名冲突都在这里挡住**：回合目录名与文件名都过白名单（字母数字/中文/
   `-`/`_`），目录创建后 `resolve()` 必须仍在工作区根之下；同一轮里同名文件各自去重
   （`报告.docx` / `报告 (2).docx`），不许一份盖掉另一份。
4. **有界**：单轮总字节有上限（与"用户一次能附多少"同一量级，但它是**复制预算**，
   不是附件接受面），回合目录最多留 `MAX_STAGED_TURNS` 个——否则工作区会为每一次发送
   永久长一截。收只发生在我们自己建的那个目录里，符号链接与外部条目一律不碰。
   预算在**复制循环里**按块扣（H0-B08）：复制前的 `st_size` 只是一个快路径，复制期间
   还在变大的源一旦跨过剩余预算就当场中止并删掉 `.dsh-part`，取消与 deadline 同样在
   循环里生效——否则"读到一个 EOF 才回头算账"就等于没有上界。
5. **清理只删"确认是没被改过的输入副本"**（H0-B01）。正文要求模型按工作区路径改文件，
   所以被改过的副本就是**用户要的交付物**：`_prune()` 先按目录 mtime/条数选候选，再看
   它自己的副本身份记录（`<附件根>/.stage-state.json`）——被改过/多出/少了文件的目录
   转为产物保留，**没有身份记录的目录一律不删**（别的版本、别的进程、被搬过来的树都
   可能在那儿），被 `pin()` 的回合目录也不删。pin 记着**声明者**（哪本账声明的），
   撤销只撤自己声明过的那几条：同一个工作区里另一个会话的副本不归本会话管。删不掉时如实进 `PruneOutcome.problems`，
   不再用 `ignore_errors=True` 冒充"上界已经成立"。
6. **名字的比较键跟着目标文件系统走**（H0-B02）。Windows 上 `A.csv` 与 `a.csv` 是同一个
   文件，所以去重按 `_name_key()`（`normcase` + casefold）比；返回前再把每一份的
   path/size/digest 与磁盘现状核一遍，核不上就整轮判失败——两个 `digest` 只对一个文件
   成立那种状态不许被当成成功发出去。

**纯逻辑**：不碰 Qt、不弹窗、不发请求。唯一的副作用是复制文件与它自己的目录整理。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import threading
import time
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path

from .. import platform_facts
from .. import video_input as video_mod
from ..attachment_mime import guess_mime

log = logging.getLogger(__name__)
_WORKSPACE_LOCKS = tuple(threading.RLock() for _ in range(32))


def _workspace_operation(operation):
    @wraps(operation)
    def locked(*args, **kwargs):
        workspace = args[0] if args else kwargs.get('workspace', kwargs.get('root'))
        key = os.path.normcase(os.path.realpath(os.fspath(workspace or "")))
        with _WORKSPACE_LOCKS[hash(key) % len(_WORKSPACE_LOCKS)]:
            return operation(*args, **kwargs)
    return locked

#: 工作区里的附件目录名（隐藏目录：不属于用户的工程结构）。
ATTACHMENTS_DIR_NAME = ".dsh-attachments"
#: 最多留多少个回合目录（更旧的连同副本一起收回）。
MAX_STAGED_TURNS = 8
#: 一轮附件复制预算。用户一次能附 10 个文件（图片 10MB / Word 20MB / 文档 40MB 上限），
#: 所以这是"复制这件事"的上界，不是附件接受面的第二道闸：超过它这一轮不发并说明，
#: 而不是让 GUI 线程在几百 MB 上停好几秒。
MAX_STAGE_BYTES = 64 * 1024 * 1024
#: 分块大小：20MB 的文件也只占这一块内存。
CHUNK_BYTES = 1024 * 1024
#: 复制中的临时后缀（先写它，校验通过再 `os.replace` 到位）。
PART_SUFFIX = ".dsh-part"
#: 附件根下那份"副本身份"记录（哪个回合目录里原本有哪几份字节）。它只描述**我们自己
#: 写下的**副本：清理拿它判"这份副本有没有被改过"，读不懂就等于没有身份。
STATE_FILE_NAME = ".stage-state.json"
_STATE_VERSION = 1

#: 文件名/目录名白名单之外一律丢掉（`str.isalnum()` 覆盖中文）。
_ALLOWED_PUNCTUATION = "-_"
_COMPONENT_MAX_CHARS = 64
_NAME_MAX_CHARS = 120
#: `pin_owner` 那一格的上限（账本键 = 会话 id，只拿来比较，不进路径也不进正文）。
_OWNER_MAX_CHARS = 128


#: 副本里哪些后缀算"图片"（**只用来挑候选**，真正的格式由 Rust 侧按魔数判定）。
#: 与旧链的 `image_payloads_for` 用同一个判据口径（mimetypes 的 image/*），这里用后缀
#: 是因为它只在"要不要把这份副本交给 Harness 当图片"这一步用，判定权不在产品侧。
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def image_candidates(files) -> tuple:
    """副本里看上去是图片的那几份（`StagedFile` 序列）→ 元组。

    **不猜格式**：这里只挑候选，Rust 侧读字节后按魔数定 mime，认不出就按名字拒发。
    所以一个改了后缀的文本文件不会变成"已发送的图片"，它会在那一轮被点名拒绝。
    """
    return tuple(
        staged for staged in (files or ())
        if str(getattr(staged, "name", "") or "").lower().endswith(IMAGE_SUFFIXES)
    )


@dataclass(frozen=True)
class StagedFile:
    """一份已经复制进工作区的附件（`relative` 是正文里要明写的那条路径）。"""

    name: str
    source: str
    path: str
    relative: str
    size: int
    digest: str


@dataclass(frozen=True)
class PruneOutcome:
    """一次"按条数收回旧回合目录"的结论（**可见结果**，不许再被静默忽略）。

    `kept` 是 `(回合目录名, 为什么留)`：留着本身不是错（`pin`、产物、认不出身份），
    但删不掉是——`problems` 非空时 `ok=False`，调用方必须显示。
    """

    ok: bool = True
    removed: tuple = ()
    freed_bytes: int = 0
    kept: tuple = ()
    problems: tuple = ()

    @property
    def removed_count(self) -> int:
        return len(self.removed)


@dataclass(frozen=True)
class StageResult:
    """一次复制的结论：`ok=False` 时 `problems` 必须被调用方**显示**出来。"""

    ok: bool
    turn_dir: str = ""
    files: tuple = ()
    problems: tuple = ()
    #: 复制时用的**工作区根**（绝对路径）。账本要记下它：删会话时才知道去哪个工作区收
    #: 副本（用户之后可能改过 `chat_agent_write_root`，那时不能拿当前配置去猜旧回合）。
    root: str = ""
    #: 这一次顺带做的清理结果（删了哪些旧回合目录、为什么留着别的、哪几个删不掉）。
    #: 清理失败不让这一轮发不出去，但**必须**有地方看得到——问题就在这里。
    prune: PruneOutcome = field(default_factory=PruneOutcome)

    def relative_paths(self) -> tuple:
        return tuple(staged.relative for staged in self.files)

    def text_block(self) -> str:
        """正文里那一段：**明确列出工作区相对路径**（没有附件时是空串）。"""
        if not self.files:
            return ""
        lines = [
            "【附件已放进工作区】",
            "用户这一轮附上的原始文件已经复制进工作区，路径相对工作区根，可以直接打开：",
        ]
        for staged in self.files:
            lines.append(f"- {staged.relative}（{staged.size} 字节）")
        lines.append(
            "要改的就是这些路径下的文件本身；下面的正文摘录只是预览，不是文件本体。")
        return "\n".join(lines)


def _safe_component(raw, *, fallback: str = "turn") -> str:
    """一段路径成分（回合 id / 文件名主干）→ 只含白名单字符的安全名字。"""
    text = "".join(
        char for char in str(raw or "")
        if char.isalnum() or char in _ALLOWED_PUNCTUATION
    )
    return text[:_COMPONENT_MAX_CHARS] or fallback


def _safe_name(raw) -> str:
    """文件名 → 安全文件名（**保留原名的样子**：点、空格、中文都不动，只去掉路径语义）。

    用户看到的工作区文件名应当就是他附上的那个文件：所以这里只做一件必要的事——
    确保这个名字**没有路径含义**（不含 `/`、`\\`、NUL，也不是 `.` / `..`），并把后缀
    限制在字母数字与点。名字里合法的中点（`v1.2报告.docx`）原样保留。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    path = Path(text)
    stem = "".join(char for char in path.stem if char.isalnum() or char in "-_. ")
    stem = stem.rstrip(" .")[:_COMPONENT_MAX_CHARS]
    if not stem or not stem.strip("."):
        return ""
    suffix = "".join(char for char in path.suffix if char.isalnum() or char == ".")
    if suffix in (".", ".."):
        suffix = ""
    name = f"{stem}{suffix}"[:_NAME_MAX_CHARS]
    return name


def _name_key(name) -> str:
    """名字的**比较键**：目标文件系统认为"同一个文件"的两个名字，键必须相等。

    Windows（`normcase` 会把大小写折平）上 `A.csv` 与 `a.csv` 是同一个文件，所以那
    两个名字必须当成撞名处理（H0-B02）；macOS 的默认卷同样不分大小写，所以那里也折。
    别的平台按 `normcase` 的原样（POSIX 上就是恒等），再靠 `_verify_staged()` 的
    落地核验兜住"卷其实不分大小写"这类猜不到的情形。
    """
    text = os.path.normcase(str(name or ""))
    if platform_facts.is_windows() or platform_facts.is_macos():
        return text.casefold()
    return text


def _unique_name(taken: set, name: str) -> str:
    """同一轮里的同名文件各自去重：`报告.docx` / `报告 (2).docx` / …

    `taken` 里放的是 `_name_key()` 的键（不是原样名字）：Windows 上 `A.csv` 与
    `a.csv` 落到同一个文件，这里必须算撞名，否则后一份会盖掉前一份。
    """
    if _name_key(name) not in taken:
        return name
    path = Path(name)
    stem, suffix = path.stem, path.suffix
    for index in range(2, 1000):
        candidate = f"{stem} ({index}){suffix}"
        if _name_key(candidate) not in taken:
            return candidate
    return f"{stem} ({len(taken) + 1}){suffix}"


def _digest_of(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


class _CopyError(Exception):
    """一份文件没复制成（原因已经是人话，直接进 `problems`）。"""


def _copy_verified(source: Path, target: Path, *, budget: int | None = None,
                   cancel=None, deadline: float | None = None) -> tuple[int, str]:
    """复制一份并核对字节 → `(字节数, sha256)`；任何不一致都抛 `_CopyError`。

    先写 `<name>.dsh-part`，核对通过才 `os.replace` 到正式名字：中途失败不会在正式
    名字下留一份**看起来能用**的半截文件。

    上界在**循环里**算（H0-B08），不是复制完再回头比对：`budget` 是"这一份还能占多少
    字节"，每读一块就扣；`cancel()` 为真或 `deadline`（`time.monotonic()` 的绝对值）
    已过就当场中止。三条出口都删掉 `.dsh-part`——"读到 EOF 才检查"等于没有上界。
    """
    part = target.with_name(target.name + PART_SUFFIX)
    hasher = hashlib.sha256()
    written = 0
    try:
        with source.open("rb") as src, part.open("wb") as dst:
            while True:
                if cancel is not None and cancel():
                    raise _CopyError("复制被取消（这一份没有放进工作区）")
                if deadline is not None and time.monotonic() > deadline:
                    raise _CopyError("复制超时（这一份没有放进工作区）")
                chunk = src.read(CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if budget is not None and written > budget:
                    raise _CopyError(
                        f"复制时超过了这一轮 {MAX_STAGE_BYTES // (1024 * 1024)}MB 的"
                        "复制预算（源文件在复制期间还在变大），已中止并删除半份副本")
                hasher.update(chunk)
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        copied = _digest_of(part)
        if copied != hasher.hexdigest():
            raise _CopyError("复制出来的字节与读到的源文件不一致")
        os.replace(part, target)
    except _CopyError:
        _discard(part)
        raise
    except OSError as exc:
        _discard(part)
        raise _CopyError(f"写不进工作区（{exc.strerror or type(exc).__name__}）") from exc
    return written, hasher.hexdigest()



@dataclass(frozen=True)
class DiscardOutcome:
    """一次"收走若干回合的 staged 副本"的结论：删了什么、释放多少、哪几条没删掉。"""

    ok: bool
    removed: tuple = ()
    freed_bytes: int = 0
    problems: tuple = ()

    @property
    def removed_count(self) -> int:
        return len(self.removed)


def is_link(path) -> bool:
    """这条路径本身是不是一条链接（symlink **或** Windows junction/其他重解析点）。

    `os.path.islink()` 对 `mklink /J` 造出来的 junction 返回 **False**，只看它就会
    把一条通往工作区之外的重解析点当成普通目录，然后 `rmtree` 跟进去删掉别人的字节。
    所以这里再看一次 `st_file_attributes` 的重解析位（不跟随）。
    """
    text = str(path or "")
    if not text:
        return False
    try:
        if os.path.islink(text):
            return True
    except OSError:
        return False
    try:
        info = os.stat(text, follow_symlinks=False)
    except OSError:
        return False
    attributes = int(getattr(info, "st_file_attributes", 0) or 0)
    reparse = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400) or 0)
    return bool(attributes & reparse)


def tree_size(path) -> tuple[int, int]:
    """→ ``(文件数, 字节数)``。**不跟随链接**：链接本身不算进大小，也不会被走进去。

    采样与"释放了多少字节"用的是同一个函数，所以报告里的数字与磁盘上的一致。
    """
    files = 0
    total = 0
    try:
        root = Path(str(path))
    except (OSError, ValueError):
        return 0, 0
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [name for name in dirnames
                       if not os.path.islink(os.path.join(directory, name))]
        for name in filenames:
            full = os.path.join(directory, name)
            try:
                if os.path.islink(full):
                    continue
                total += max(0, int(os.stat(full).st_size))
                files += 1
            except OSError:
                continue
    return files, total


@_workspace_operation
def discard(root, turn_ids) -> DiscardOutcome:
    """收走 ``root/.dsh-attachments/<turn>``（只这几个回合、只在这个根下）。

    四条纪律：

    * **只动点名的回合**：名字先过白名单（与写侧同一个 `_safe_component`），所以
      `../` 之类的名字解析不到任何东西；
    * **不跟链接**：回合目录本身是链接（symlink/junction）时**不删**，并留一条人话
      问题——follow 一次就等于删掉工作区之外的字节；
    * **幂等**：不存在的回合直接跳过（第二次调用删 0 个、0 问题）；
    * **不静默**：任何删不掉的情形都进 `problems`，调用方必须显示。
    """
    text = str(root or "").strip()
    if not text:
        return DiscardOutcome(True)
    base = Path(text).expanduser() / ATTACHMENTS_DIR_NAME
    try:
        if not base.is_dir():
            return DiscardOutcome(True)
        resolved_base = base.resolve()
    except OSError:
        return DiscardOutcome(True)
    removed: list = []
    problems: list = []
    freed = 0
    gone: list = []
    for turn_id in turn_ids or ():
        # **只动点名的回合**：白名单之后什么都不剩的名字（空串/全是符号）不是回合，
        # 不许拿 `_safe_component()` 的 fallback 去撞一个叫 `turn` 的目录。
        name = _turn_name(turn_id)
        if not name:
            continue
        target = base / name
        try:
            if not target.exists() and not target.is_symlink():
                gone.append(name)
                continue
        except OSError:
            continue
        try:
            if is_link(target):
                problems.append(f"{name}：回合目录是一条链接（junction/symlink），没有跟随删除")
                continue
            resolved = target.resolve()
            if resolved.parent != resolved_base:
                problems.append(f"{name}：回合目录解析到了附件根之外，没有删除")
                continue
            _files, bytes_here = tree_size(target)
        except OSError as exc:
            problems.append(f"{name}：读不出这一轮的副本（{exc.strerror or '读不到'}）")
            continue
        try:
            shutil.rmtree(target)
        except OSError as exc:
            problems.append(f"{name}：副本没能删掉（{exc.strerror or '删不掉'}）")
            continue
        removed.append(str(target))
        freed += bytes_here
        gone.append(name)
    # 副本已经点名收走了，身份记录跟着走：留着它只会让"这个回合还有什么"分叉。
    if gone:
        _forget(base, gone)
    return DiscardOutcome(not problems, tuple(removed), freed, tuple(problems))



def _discard(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _inside(path: Path, root: Path) -> bool:
    """`path` 解析之后是否仍在 `root` 之下（符号链接也要挡住）。"""
    try:
        return path.resolve().parent == root.resolve() or root.resolve() in path.resolve().parents
    except (OSError, RuntimeError):
        return False


def stage_dir(workspace, turn_id) -> Path | None:
    """→ 这一轮在工作区里的目录（工作区不可用时 ``None``）。"""
    text = str(workspace or "").strip()
    if not text:
        return None
    return Path(text).expanduser() / ATTACHMENTS_DIR_NAME / _safe_component(turn_id)


@_workspace_operation
def stage(workspace, turn_id, paths, *, cancel=None,
          deadline: float | None = None, protect=False, collect=True,
          pin_owner: str = "") -> StageResult:
    """把 `paths` 复制进 `<工作区>/.dsh-attachments/<turn>/`（**这一轮**的一份）。

    没有附件时返回 `ok=True` 的空结果（纯文字轮不建目录）。工作区不可用、目录建不出来、
    任一份复制失败或超预算、返回前核验不上 → `ok=False` + `problems`，调用方必须据此
    **不发送**。`cancel`/`deadline` 透传到复制循环（长复制要能被取消，H0-B08）。

    `protect=True` 把这一轮当场 pin 上（`pin()` 的同一条声明）；`pin_owner` 是那条声明
    的**声明者**（见 `pin()`）——不传就落成一条认不出归属的 pin，清理时照样保留，但
    只能由 `discard()` 这类点名动作收回。
    """
    sources = [Path(str(path)) for path in (paths or ()) if str(path or "").strip()]
    if not sources:
        return StageResult(True)
    root_text = str(workspace or "").strip()
    if not root_text:
        return StageResult(False, problems=("没有可用的工作区：附件没法放进模型能打开的地方",))
    root = Path(root_text).expanduser()
    try:
        if not root.is_dir():
            return StageResult(
                False, problems=(f"工作区不是目录（{root}）：附件没法放进去",))
    except OSError:
        return StageResult(False, problems=(f"工作区读不了（{root}）：附件没法放进去",))
    turn = _safe_component(turn_id)
    base = root / ATTACHMENTS_DIR_NAME
    turn_dir = base / turn
    try:
        turn_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return StageResult(
            False,
            problems=(f"没能在工作区里建附件目录（{turn_dir}："
                      f"{exc.strerror or type(exc).__name__}）",))
    if not _inside(turn_dir, root):
        return StageResult(
            False, problems=(f"附件目录解析到了工作区之外（{turn_dir}）：没有复制任何文件",))

    budget = MAX_STAGE_BYTES
    try:
        # 比较键跟目标文件系统走：Windows 上 `A.csv` 与 `a.csv` 是同一个文件（H0-B02）。
        taken: set = {_name_key(entry.name) for entry in os.scandir(turn_dir)}
    except OSError:
        taken = set()
    staged: list = []
    problems: list = []
    created: list = []
    for source in sources:
        try:
            before = source.stat()
        except OSError as exc:
            problems.append(f"{source.name}：读不到源文件（{exc.strerror or '不存在'}）")
            continue
        if before.st_size > budget:
            problems.append(
                f"{source.name}：超过这一轮 {MAX_STAGE_BYTES // (1024 * 1024)}MB 的"
                "复制预算，没有复制（减少附件再发一次）")
            continue
        name = _unique_name(taken, _safe_name(source.name) or _safe_component("附件"))
        taken.add(_name_key(name))
        target = turn_dir / name
        if target.is_symlink() or target.with_name(target.name + PART_SUFFIX).is_symlink():
            problems.append(f"{source.name}：工作区里那个名字是一条链接（{name}）")
            continue
        try:
            # 剩余预算传进循环：复制前的 size 只是快路径，源在复制期间长大要当场中止。
            size, digest = _copy_verified(source, target, budget=budget,
                                          cancel=cancel, deadline=deadline)
        except _CopyError as exc:
            problems.append(f"{source.name}：{exc}")
            continue
        created.append(target)
        try:
            after = source.stat()
        except OSError:
            after = None
        if after is None or after.st_size != before.st_size \
                or after.st_mtime_ns != before.st_mtime_ns:
            problems.append(f"{source.name}：复制期间源文件被改动，这一份不能当作原来那份")
            continue
        budget -= size
        staged.append(StagedFile(
            name=name,
            source=str(source),
            path=str(target),
            relative=target.relative_to(root).as_posix(),
            size=size,
            digest=digest,
        ))
    if not problems:
        # 返回前把每一份的 path/size/digest 与磁盘现状核一遍：去重失败（或卷其实不分
        # 大小写）时第二份会盖掉第一份，那样"两个 digest 只对一个文件成立"（H0-B02）。
        problems.extend(_verify_staged(staged))
    if problems:
        # 这一轮不发：把**这一次**写下的副本收回去（同回合 id 里别人留下的不动）。
        for path in created:
            _discard(path)
        _drop_if_empty(turn_dir)
        return StageResult(False, turn_dir=str(turn_dir), problems=tuple(problems))
    known = _record_staged(base, turn, staged, protect=protect, pin_owner=pin_owner)
    outcome = (_prune(base, keep=turn) if known and collect else
               PruneOutcome(known, problems=() if known else ("附件副本身份未确认，本次不清理。",)))
    if protect and not known:
        for item in staged:
            _discard(Path(item.path))
        _drop_if_empty(turn_dir)
        return StageResult(False, problems=outcome.problems)
    return StageResult(True, turn_dir=str(turn_dir), files=tuple(staged),
                       root=str(root), prune=outcome)


def _drop_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


# ---------------------------------------------------------------- 副本身份（H0-B01）
def _state_path(base: Path) -> Path:
    return Path(base) / STATE_FILE_NAME


def _read_state(base: Path) -> dict:
    """→ `{回合名: 记录}`。读不懂/版本不认识 → 空表 = **没有任何可核对的副本身份**。

    空表意味着清理什么都不删（见 `_prune_verdict`）：删错一份用户交付物比多留几个
    目录贵得多，所以这里坏了只会让上界暂时不成立，不会误删。
    """
    path = _state_path(base)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError):
        log.warning("附件的副本身份记录读不出来（%s）：这一轮不清理任何旧副本", path,
                    exc_info=True)
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        log.warning("附件的副本身份记录解不开（%s）：这一轮不清理任何旧副本", path)
        return {}
    if not isinstance(data, dict) or int(data.get("version") or 0) != _STATE_VERSION:
        log.warning("附件的副本身份记录版本不认识（%s）：这一轮不清理任何旧副本", path)
        return {}
    turns = data.get("turns")
    return turns if isinstance(turns, dict) else {}


def _write_state(base: Path, turns: dict) -> bool:
    """原子写下身份记录 → 是否写成功。**写不下就如实记警告**（下一次清理会更保守）。"""
    base = Path(base)
    path = _state_path(base)
    if is_link(path):
        log.warning("附件的副本身份记录那个名字是一条链接（%s）：没有改写它", path)
        return False
    body = json.dumps({"version": _STATE_VERSION, "turns": turns},
                      ensure_ascii=False, sort_keys=True)
    part = path.with_name(path.name + PART_SUFFIX)
    try:
        with part.open("w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part, path)
        return True
    except OSError as exc:
        log.warning("附件的副本身份没能记下（%s：%s）：下一次清理会保守到一份都不删",
                    path, exc.strerror or type(exc).__name__)
        _discard(part)
        return False


def _record_staged(base: Path, turn: str, staged, *, protect=False,
                   pin_owner: str = "") -> bool:
    """把这一轮**我们写下的**那些副本记成身份（同一回合再发一次就接着累加）。"""
    if not staged:
        return True
    turns = _read_state(base)
    if not turns and _state_path(base).exists():
        try:
            raw = json.loads(_state_path(base).read_text(encoding="utf-8"))
            if raw.get("version") != _STATE_VERSION or raw.get("turns") != {}:
                return False
        except (OSError, ValueError, AttributeError):
            return False
    record = turns.get(turn)
    record = dict(record) if isinstance(record, dict) else {}
    files = [item for item in (record.get("files") or []) if isinstance(item, dict)]
    known = {_name_key(item.get("name")) for item in files}
    for item in staged:
        if _name_key(item.name) in known:
            continue
        files.append({"name": item.name, "size": int(item.size), "digest": str(item.digest)})
        known.add(_name_key(item.name))
    record.update({"files": files, "staged_at": time.time()})
    record.setdefault("product", False)
    record.setdefault("pinned", False)
    if protect:
        record['pinned'] = True
        owner = _owner_name(pin_owner)
        if owner:               # 空串 = 没说是谁的：不覆盖已有的声明者
            record['pin_owner'] = owner
    turns[turn] = record
    return _write_state(base, turns)


def _forget(base: Path, turn_names) -> None:
    """把某几个回合的身份记录丢掉（副本已经被**点名**收走了）。"""
    turns = _read_state(base)
    wanted = {str(name) for name in (turn_names or ()) if str(name)}
    left = {name: record for name, record in turns.items() if name not in wanted}
    if len(left) != len(turns):
        _write_state(base, left)


def _owner_name(raw) -> str:
    """一条 pin 的**声明者**（那本附件账的键 = 会话 id）→ 归一后的名字（空串 = 认不出）。

    与 `_turn_name()` 不同，这里**不做**白名单：它只用来比较"是不是同一本账声明的"，
    不进路径、不进正文，也不需要兜底——去掉首尾空白再截断就够了。
    """
    return str(raw or "").strip()[:_OWNER_MAX_CHARS]


def _turn_name(raw) -> str:
    """回合名（与写侧同一个白名单），**空/全是非法字符 → 空串**（调用方据此跳过）。

    与 `_safe_component()` 的差别只在"没有 fallback"：目录命名时兜一个 `turn` 是对的，
    但"pin 一个空回合名"必须失败，否则会凭空造出一条 `turn` 的记录。
    """
    text = "".join(
        char for char in str(raw or "")
        if char.isalnum() or char in _ALLOWED_PUNCTUATION
    )
    return text[:_COMPONENT_MAX_CHARS]


@_workspace_operation
def pin(workspace, turn_id, *, owner: str = "", reason: str = "") -> bool:
    """宣告"这一轮的副本仍被引用"：清理时**永不**收它 → 是否记下了。

    这是本模块对"引用关系"的显式入口：知道某个回合还活着（用户正在看它、账本里还有
    它、产物待交付）的一方应当 pin 它。`discard()`（点名收走）会顺带取消 pin。

    `owner` 是**声明者**（那本附件账的键 = 会话 id）。同一个工作区里可以同时开着好几个
    会话，而 pin 只有工作区一份，所以"这一条是谁声明的"必须记下来：`release_stale_pins()`
    只撤**自己**声明过的那几条。旧记录没有这一格（读成认不出），按"宁可多留"处理——
    认不出归属的 pin 谁也不撤，但下一次同一条被本账 re-pin 时自然补上 owner。
    """
    base = _base_of(workspace)
    name = _turn_name(turn_id)
    if base is None or not name:
        return False
    turns = _read_state(base)
    record = turns.get(name)
    record = dict(record) if isinstance(record, dict) else {"files": []}
    record["pinned"] = True
    record["pin_owner"] = _owner_name(owner)
    record["pin_reason"] = str(reason or "")[:200]
    turns[name] = record
    return _write_state(base, turns)


@_workspace_operation
def release_stale_pins(workspace, live_turns, *,
                       owner: str = "") -> tuple[tuple[str, ...], tuple[str, ...]]:
    """按账本重算 pin：账本**已经不要**的回合撤掉 pin → `(撤掉的, 撤不掉的说明)`。

    为什么必须有这一步：`pin` 的语义是"这一轮仍被引用"，而账本是那个说"引用还在"的人。
    只加不撤，账本淘汰掉的回合就永远 pin 着，它那份副本也就永远收不回来（修前面板那条
    路径就是这样，`test_a_pin_the_ledger_no_longer_holds_is_released` 钉的就是它）。
    读不出已 pin 的清单时**只补不撤**（宁可多留一份，也不撤一个可能还在用的）。

    `owner` 是**声明者**（账本键 = 会话 id），这里**只撤 `owner` 自己声明过的那几条**。
    同一个工作区里的另一个会话有它自己的一本账，它 pin 的回合是它自己的引用声明：本会话
    既读不到那本账、也不该替它决定。修前这里是"工作区 pin 集合 − 本会话 live"，于是 A
    跑一次清理就把 B 还引用着的副本全撤了，再过 `MAX_STAGED_TURNS` 轮 B 的副本就被当
    旧副本收走（`test_a_pruning_session_keeps_the_other_sessions_pinned_turn` 钉它）。
    没有声明者身份（`owner` 为空）时一条都不撤：说不清是谁的，就不动。
    认不出声明者的旧 pin 同样不撤——下一次本账 re-pin 同一条时会把 owner 补上。
    """
    me = _owner_name(owner)
    if not me:
        return (), ()
    live = {name for name in (_turn_name(turn) for turn in (live_turns or ())) if name}
    base = _base_of(workspace)
    if base is None:
        return (), ()
    try:
        turns = _read_state(base)
    except Exception:  # noqa: BLE001 - 读不出清单就只补不撤
        log.warning("已 pin 的回合读不出来（这一次只补不撤）", exc_info=True)
        return (), ()
    mine = sorted(
        name for name, record in turns.items()
        if isinstance(record, dict) and record.get("pinned")
        and _owner_name(record.get("pin_owner")) == me)
    released: list[str] = []
    problems: list[str] = []
    for name in mine:
        if name in live:
            continue
        try:
            if unpin(workspace, name):
                released.append(name)
            else:
                problems.append(f"附件回合 {name} 的旧引用没能撤销（副本会多留一份）")
        except Exception:  # noqa: BLE001 - 撤不掉只会多留一份，不拦这一轮
            log.warning("附件副本的旧引用没能撤销（%s）", name, exc_info=True)
            problems.append(f"附件回合 {name} 的旧引用没能撤销（副本会多留一份）")
    return tuple(released), tuple(problems)


def unpin(workspace, turn_id) -> bool:
    """取消上面那条声明 → 是否记下了（没有 pin 过也算成功：幂等）。"""
    base = _base_of(workspace)
    name = _turn_name(turn_id)
    if base is None or not name:
        return False
    turns = _read_state(base)
    record = turns.get(name)
    if isinstance(record, dict) and record.get("pinned"):
        record = dict(record)
        record["pinned"] = False
        record["pin_reason"] = ""
        turns[name] = record
        return _write_state(base, turns)
    return True


@_workspace_operation
def pinned_turns(workspace) -> tuple:
    """→ 这个工作区里被 pin 的回合名（读不懂记录就是空：清理会因此更保守）。"""
    base = _base_of(workspace)
    if base is None:
        return ()
    turns = _read_state(base)
    return tuple(sorted(
        name for name, record in turns.items()
        if isinstance(record, dict) and record.get("pinned")))


def _base_of(workspace) -> Path | None:
    text = str(workspace or "").strip()
    if not text:
        return None
    return Path(text).expanduser() / ATTACHMENTS_DIR_NAME


def _verify_staged(staged) -> list:
    """返回前核验每一份副本：→ 问题清单（空 = 全部对得上）。

    核的是**磁盘现状**：path 还在、不是链接、size 与 digest 与刚复制出来的一致，并且
    没有两份落在同一个名字上（按目标文件系统的比较键算）。
    """
    problems: list = []
    seen: dict = {}
    for item in staged:
        key = _name_key(item.name)
        if key in seen:
            problems.append(
                f"{item.name}：与 {seen[key]} 在工作区里是同一个文件（大小写/规范化后同名），"
                "后一份把前一份盖掉了")
            continue
        seen[key] = item.name
        path = Path(item.path)
        if is_link(path):
            problems.append(f"{item.name}：工作区里那一份是一条链接，不能当作副本")
            continue
        try:
            size = path.stat().st_size
        except OSError as exc:
            problems.append(f"{item.name}：工作区里的副本不在了（{exc.strerror or '读不到'}）")
            continue
        if size != item.size:
            problems.append(
                f"{item.name}：工作区里那一份是 {size} 字节，与刚复制的 {item.size} 字节不符")
            continue
        try:
            digest = _digest_of(path)
        except OSError as exc:
            problems.append(f"{item.name}：工作区里的副本读不出来（{exc.strerror or '读不到'}）")
            continue
        if digest != item.digest:
            problems.append(f"{item.name}：工作区里那一份的字节与刚复制的不是同一份")
    return problems


def _prune_verdict(path: Path, record) -> tuple:
    """→ `(判据, 说明)`：`unmodified` / `modified` / `unknown`。

    * `unknown`：没有身份记录（别的版本、别的进程、被搬过来的树）或记录不成形
      ——**不许删**；
    * `modified`：记录里任何一份在磁盘上没了/大小不符/digest 不符，或者目录里多出
      没记录的文件——模型照正文改过的交付物、用户自己放的草稿都算，转为产物保留；
    * `unmodified`：每一份都还是当初复制出来的那些字节 ⇒ 只是纯输入副本，可以收回。
    """
    if not isinstance(record, dict):
        return "unknown", "没有可核对的副本身份记录（不是本版本写下的），保留"
    files = [item for item in (record.get("files") or []) if isinstance(item, dict)]
    if not files:
        return "unknown", "身份记录里没有文件，无法确认这份副本没被改过"
    try:
        present = {_name_key(entry.name): entry for entry in os.scandir(path)}
    except OSError as exc:
        return "unknown", f"读不出这一轮的副本（{exc.strerror or '读不到'}）"
    expected = set()
    for item in files:
        name = str(item.get("name") or "")
        if not name:
            return "unknown", "身份记录里有一条没有名字，无法确认"
        key = _name_key(name)
        expected.add(key)
        entry = present.get(key)
        if entry is None:
            return "modified", "副本里的文件已经不在了（可能被改成了别的交付物）"
        if entry.is_symlink():
            return "modified", "副本里那条路径变成了链接，不按原字节处理"
        full = Path(entry.path)
        try:
            if int(entry.stat().st_size) != int(item.get("size") or -1):
                return "modified", "副本里的文件大小变了（被改过）"
            if _digest_of(full) != str(item.get("digest") or ""):
                return "modified", "副本里的字节变了（被改过）"
        except OSError as exc:
            return "unknown", f"读不出副本里的文件（{exc.strerror or '读不到'}）"
    extra = [entry.name for key, entry in present.items() if key not in expected]
    if extra:
        return "modified", f"目录里多出了没有记录的文件（{extra[0]}）"
    return "unmodified", ""


@_workspace_operation
def prune(workspace, *, keep=(), live_turns=()) -> PruneOutcome:
    """按条数收回旧回合目录 → 删了什么、留着什么、哪几个删不掉。

    `keep` / `live_turns` 是"调用方知道它们还活着"的回合名：与 `pin()` 一样，这一类
    目录永不被收。所有判断都在 `_prune_verdict` 里，删不掉的情形全部进 `problems`。
    """
    base = _base_of(workspace)
    if base is None:
        return PruneOutcome(True)
    return _prune(base, keep="", live_turns=tuple(keep or ()) + tuple(live_turns or ()))


def _prune(base: Path, *, keep: str, live_turns=()) -> PruneOutcome:
    """只留最近 `MAX_STAGED_TURNS` 个回合目录，且只收**确认没被改过、也没被引用**的。

    与旧实现的差别就是"上界不许靠删用户的东西换"：候选之外还要过副本身份与 pin 两道
    判据；删不掉如实进 `problems`，不再 `ignore_errors=True`。
    """
    try:
        if not base.is_dir():
            return PruneOutcome(True)
        root = base.resolve()
        entries = []
        for entry in os.scandir(base):
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if Path(entry.path).resolve().parent != root:
                    continue
                entries.append((entry.stat().st_mtime_ns, entry.name, entry.path))
            except OSError:
                continue
    except OSError as exc:
        return PruneOutcome(
            False, problems=(f"读不出附件根（{base}：{exc.strerror or '读不到'}）："
                             "旧副本这一轮没有清理",))
    state = _read_state(base)
    entries.sort(reverse=True)      # 最新的在前
    present_names = {name for _mtime, name, _path in entries}
    stale = [name for name in state if name not in present_names]
    for name in stale:              # 目录已经不在盘上（用户手删/别的工具搬走）→ 记录也不留
        state.pop(name, None)
    keep_names = {name for _mtime, name, _path in entries[:MAX_STAGED_TURNS]}
    keep_names.add(keep)
    keep_names.update(
        name for name in (_turn_name(item) for item in (live_turns or ())) if name)
    keep_names.update(
        name for name, record in state.items()
        if isinstance(record, dict) and (record.get("pinned") or record.get("product")))
    removed: list = []
    kept: list = []
    problems: list = []
    freed = 0
    dirty = bool(stale)
    for _mtime, name, path in entries:
        if name in keep_names:
            continue
        verdict, why = _prune_verdict(Path(path), state.get(name))
        if verdict != "unmodified":
            if verdict == "modified":
                record = dict(state.get(name) or {})
                if not record.get("product"):
                    record["product"] = True
                    state[name] = record
                    dirty = True
            kept.append((name, why))
            continue
        _files_here, bytes_here = tree_size(path)
        try:
            shutil.rmtree(path)
        except OSError as exc:
            problems.append(
                f"{name}：旧副本没能收回（{exc.strerror or '删不掉'}），"
                f"它仍占着 {bytes_here} 字节")
            kept.append((name, "删除失败"))
            continue
        removed.append(str(path))
        freed += bytes_here
        state.pop(name, None)
        dirty = True
    if dirty and not _write_state(base, state):
        problems.append("副本身份记录没能更新：下一次清理会更保守（宁可多留几个目录）")
    return PruneOutcome(not problems, tuple(removed), freed, tuple(kept), tuple(problems))


# ---------------------------------------------------------------- 图片能不能收（台账 F2）
#: 换模型的提示。按钮悬停 / 选择器提示 / 拒收那行
#: 拼的是同一句，所以用户从哪个入口进来照着走的路都一样。
IMAGE_PICK_NEXT_STEP = "请换一个支持图片的模型"

IMAGE_PICK_SUPPORTED = "supported"
IMAGE_PICK_UNKNOWN = "unknown"
IMAGE_PICK_UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class ImagePickGate:
    """这个模型「能看图吗」→ 附件入口**当场**该怎么做。

    三态一个都不许合并（与 `model_caps.state_name()` 同一口径）：

    * `supported`：照旧，屏上不多一句话；
    * `unknown`：图片照收，但**收下的那一刻**就说"没声明过、发出去会被当成附件说明文字"；
    * `unsupported`：图片这一档**不收**（选择器里没有它、绕过选择器进来的也当场退回），
      原因与下一步当场写在屏上——既不静默丢，也不等到发出去之后才解释。

    `button_hint` / `picker_notice` / 两句 `*_notice()` 都是产品文案，接在这里而不是散在
    三处拼接：`state` 是判据，文案是判据的投影。

    `video`（G6）挂在这里是**有意的**：附件托盘只有一个注入点（`self.image_gate`），
    而宿主那一行（`panel.py`）的行数余量是 0——所以"视频这一档怎么判定"跟着同一个
    可调用一起交过去，而不是让宿主再写一行。视频的判定自成一套（本版永远不收，理由
    与三态有关），见 `pet/video_input.py`。
    """

    state: str
    images_allowed: bool
    button_hint: str
    picker_notice: str
    video: "video_mod.VideoPickGate" = field(default_factory=video_mod.video_pick_gate)

    def refusal_notice(self, count: int) -> str:
        """绕开选择器进来的那几份图片：为什么没被收下 + 下一步（空串 = 这一档不收不算问题）。"""
        if self.images_allowed or count <= 0:
            return ""
        return (f"这 {count} 份图片没有收：这个模型声明了「不能看图」，"
                f"收下也一个字节都到不了模型那边。要发图：{IMAGE_PICK_NEXT_STEP}")

    def accepted_notice(self, count: int) -> str:
        """收下了、但模型没声明过能不能看图：那句得在**收下的那一刻**说。"""
        if self.state != IMAGE_PICK_UNKNOWN or count <= 0:
            return ""
        return (f"这 {count} 份图片收下了，但这个模型没声明过能不能看图："
                f"发出去会被当成附件说明文字（不是原生图片）。"
                f"要它真的看图：{IMAGE_PICK_NEXT_STEP}")

    def filter_for(self, filters: str) -> str:
        """选择器过滤串按这一档处理（`unsupported` 时摘掉图片那一组，其余一个字不动）。"""
        return picker_filter_for(filters, allow_images=self.images_allowed)


def image_pick_gate(declared: bool | None, *, video_declared: bool | None = None) -> ImagePickGate:
    """三态 → 选择器该怎么做（纯函数：同一个输入永远同一个答案）。

    `video_declared` 是**同一条模型**的「视频输入」三态（G6）：它不改变图片那一档，
    只决定视频被递进来时那句拒收点不点名"模型被声明过支持视频"。
    """
    video = video_mod.video_pick_gate(video_declared)
    if declared is True:
        return ImagePickGate(IMAGE_PICK_SUPPORTED, True, "添加文件", "", video)
    if declared is False:
        return ImagePickGate(
            IMAGE_PICK_UNSUPPORTED,
            False,
            f"添加文件（这个模型声明了「不能看图」，图片不可选）。要发图：{IMAGE_PICK_NEXT_STEP}",
            "这个模型声明了「不能看图」，所以图片这一档不进选择器"
            "（文本、Word、表格、幻灯片、PDF、压缩包照旧）。"
            f"要发图：{IMAGE_PICK_NEXT_STEP}",
            video,
        )
    return ImagePickGate(
        IMAGE_PICK_UNKNOWN,
        True,
        "添加文件（这个模型没声明过能不能看图：图片可以选，发出去会被当成附件说明文字）",
        "",
        video,
    )


def image_pick_gate_for(config) -> ImagePickGate:
    """读「这条连接现在那个模型能不能看图」→ 附件入口该怎么做。

    判据与起进程那份 `--capabilities` **同源**（`harness_session.image_input_declared`
    → `model_caps` 读的是同一份 `harness.connections` 文档），所以"选择器这一刻"
    「真正声明的」「事后那句通知」三处不可能各说一套。读不出来按**未声明**处理
    ——"没配好"推不出"这个模型不行"。

    「视频输入」那一档（G6）**同一次读**：`video_input_declared` 读的是同一条模型的
    `facts.inputVideo`，所以页面上写的与附件入口那句拒收说的也是同一份。
    """
    from .harness_session import image_input_declared, video_input_declared

    try:
        settings = config.chat_settings()
        provider = getattr(settings, "active_config", None)
        return image_pick_gate(
            image_input_declared(provider, config=config),
            video_declared=video_input_declared(provider, config=config))
    except Exception:  # noqa: BLE001 - 读不出设置 = 未声明（与发送侧那句同一口径）
        return image_pick_gate(None)


def publish_image_pick_gate(config, button=None) -> ImagePickGate:
    """算出这一档，顺手把附件按钮的悬停/无障碍名写成**可操作的下一步**。

    `button` 是鸭子类型的（只用到 `setToolTip` / `setAccessibleName`），所以面板那边
    只剩一行钩子；按钮还没建出来时传 ``None``，只算不写。
    """
    gate = image_pick_gate_for(config)
    if button is not None:
        button.setToolTip(gate.button_hint)
        button.setAccessibleName(gate.button_hint)
    return gate


def picker_filter_for(filters: str, *, allow_images: bool) -> str:
    """选择器过滤串 → 按"这个模型能不能收图片"摘掉图片那一档，其余一个字不动。

    判据与接受面同一条规则（`guess_mime` 的 `image/*`，也就是
    `pet.chat.attachments._suffix_is_image` 用的那条），所以这里不可能与"真正会被
    拒绝的文件"分叉，也就不需要第二份图片后缀清单。`allow_images=True` 时原样返回。
    """
    text = str(filters or "")
    if allow_images or not text:
        return text
    groups = text.split(";;")
    label, separator, rest = groups[0].partition(" (")
    if not separator or not rest.endswith(")"):
        return text
    kept = [token for token in rest[:-1].split() if not _is_image_pattern(token)]
    return ";;".join([f"{label} ({' '.join(kept)})", *groups[1:]])


def _is_image_pattern(token: str) -> bool:
    suffix = token[1:] if token.startswith("*") else token
    return guess_mime("probe" + suffix).startswith("image/")


__all__ = [
    "ATTACHMENTS_DIR_NAME",
    "CHUNK_BYTES",
    "IMAGE_PICK_NEXT_STEP",
    "IMAGE_PICK_SUPPORTED",
    "IMAGE_PICK_UNKNOWN",
    "IMAGE_PICK_UNSUPPORTED",
    "MAX_STAGED_TURNS",
    "MAX_STAGE_BYTES",
    "PART_SUFFIX",
    "STATE_FILE_NAME",
    "DiscardOutcome",
    "ImagePickGate",
    "PruneOutcome",
    "StageResult",
    "StagedFile",
    "discard",
    "image_pick_gate",
    "image_pick_gate_for",
    "is_link",
    "picker_filter_for",
    "pin",
    "pinned_turns",
    "prune",
    "stage",
    "stage_dir",
    "tree_size",
    "unpin",
]

