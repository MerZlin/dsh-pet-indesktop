# -*- coding: utf-8 -*-
"""回合回退的**目录那一半**：一棵目录树的**有界**快照、签名、写回与清理。

**为什么单独一个模块**：`turn_rewind.py` 是"一个路径一个条目"的账本（``pre/<key>.json``
+ 一个 ``.bin``），目录要的是"一棵树一个条目 + 多个 ``.bin``"；遍历、上限、签名、写回
是另一族职责，混进账本会让那份 1100 行的文件再长一半。这里只放**纯原语**：

* :func:`scan` —— 确定性遍历（广度优先 + 同层按名字排序），到上限就停；
* :class:`TreeScan` —— 结论 + :attr:`TreeScan.signature`（一次遍历一个指纹）；
* :func:`store` —— 按清单把字节抄进 ``pre/`` 的 ``.bin``（受调用方给的预算约束）；
* :func:`write` —— 把条目里记的树写回目标位置（父目录按需创建、mtime 原样还原）；
* :func:`clear` —— 删掉一棵**已被核对过**的树（逐项再核一次 (size, mtime)，不符就不碰）。

三条边界，后面所有代码按它实现：

1. **有界**：文件数 / 目录数 / 单文件 / 总量 / 层数写死上限。撞上限**不是**静默放弃：
   那一条会带上原因码进 ``skipped``，恢复时如实说"这一块没救回来"（部分不可恢复）。
   一个几万文件的目录不会把磁盘写爆，也不会把恢复变成"只回来一半还不说"。
2. **不跟随链接**：符号链接与 Windows 目录联接（junction）只记不跟。跟随会把工作区
   外面的东西抄进快照，恢复时又把它写回一个用户没点名的位置。
3. **不做语义判断**：这里不认 ``restored``/``refused`` 这些结论，也不写中文文案——
   原因码的中文只在 `turn_rewind.REASONS` 里有一份，状态机也在那边。本模块只回答
   "这一项做成了没有、为什么没成"，让账本去翻成人话。

本模块不 import Qt、不起线程、不 import 新依赖。
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------- 硬上限
#: 一棵树最多进快照多少个文件。512 覆盖常见源码/素材目录，也让"一个几万文件的目录"
#: 停在能接受的成本上（实测见 PR 报告 §性能分析）。
MAX_FILES = 512
#: 一棵树最多进快照多少个目录（含根）。
MAX_DIRS = 256
#: 一棵树进快照的字节总量上限（与"单回合总字节"是两道不同的闸）。
MAX_BYTES = 16 * 1024 * 1024
#: 单文件上限（与 `turn_rewind.MAX_FILE_BYTES` 同一个数字，调用方显式传入）。
MAX_FILE_BYTES = 8 * 1024 * 1024
#: 遍历深度上限。
MAX_DEPTH = 24
#: ``skipped`` 列表最多列多少条（再多只报个数，仍然有界）。
MAX_SKIPPED_LISTED = 32
#: 内存里一次过多少字节（唯一的缓冲）。
CHUNK_BYTES = 256 * 1024

# ---------------------------------------------------------------- 条目种类
KIND_DIR = "dir"
KIND_FILE = "file"
KIND_LINK = "link"
KIND_OTHER = "other"

# ---------------------------------------------------------------- 没进快照的原因码
#: 单文件超过上限。
SKIP_TOO_LARGE = "rewind_dir_file_too_large"
#: 撞上文件数 / 目录数 / 总量 / 深度 / 本次预算上限（从这里往后都没抄）。
SKIP_TRUNCATED = "rewind_dir_truncated"
#: 是链接（符号链接 / 目录联接）：不跟随、不抄。
SKIP_LINK = "rewind_dir_link_skipped"
#: 不是普通文件（设备/管道/套接字）。
SKIP_SPECIAL = "rewind_dir_special"
#: 读不出来（权限/占用/正在被换）。
SKIP_READ_FAILED = "rewind_dir_read_failed"

# ---------------------------------------------------------------- 单步结论
RESULT_OK = "ok"
RESULT_ALREADY = "already"
RESULT_ABSENT = "absent"
RESULT_CHANGED = "changed"
RESULT_BLOB_MISSING = "blob_missing"
RESULT_WRITE_FAILED = "write_failed"
RESULT_DIR_FAILED = "dir_failed"
RESULT_REMOVE_FAILED = "remove_failed"


def _link_like(info) -> bool:
    """符号链接**或** Windows 重解析点（junction）：两条都必须在跟随之前拦住。"""
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_reparse_tag", 0))


@dataclass(frozen=True)
class Node:
    """一个被发现的条目：``rel`` 是相对根的 posix 路径（根是空串）。

    ``code`` 非空 = 这一条**没有**进快照（带原因），但它确实存在于改前那棵树里，
    所以它进签名、也进恢复时的"这一块没救回来"清单。
    """

    rel: str = ""
    kind: str = KIND_FILE
    size: int = 0
    mtime_ns: int = 0
    code: str = ""


@dataclass(frozen=True)
class TreeScan:
    """一次遍历的结论（连同它的指纹）。"""

    nodes: tuple = ()
    size: int = 0
    truncated: bool = False

    @property
    def files(self) -> tuple:
        return tuple(node for node in self.nodes if node.kind == KIND_FILE)

    @property
    def dirs(self) -> tuple:
        return tuple(node for node in self.nodes if node.kind == KIND_DIR)

    @property
    def skipped(self) -> tuple:
        return tuple(node for node in self.nodes if node.code)

    @property
    def links(self) -> int:
        return sum(1 for node in self.nodes if node.kind == KIND_LINK)

    @property
    def signature(self) -> str:
        """整棵树的指纹：``(种类, 相对路径, 字节数, mtime)`` 排序后取 sha256。

        用途只有一个——"现在盘上这棵树还是不是当初那棵"。捕获时算一次，收口时算
        一次，恢复前再算一次：相等 = 这一轮之后没人动过它；不等 = 有人动过，不许覆盖。
        **不含目录的 mtime**：目录的 mtime 只要往里写一个文件就会变，把它算进指纹等于
        让指纹永远对不上。
        """
        digest = hashlib.sha256()
        for node in sorted(self.nodes, key=lambda item: item.rel):
            line = (f"{node.kind}\x00{node.rel}\x00{node.size}\x00{node.mtime_ns}\n")
            digest.update(line.encode("utf-8", "surrogatepass"))
        return digest.hexdigest()


def scan(root, *, max_files: int = MAX_FILES, max_dirs: int = MAX_DIRS,
         max_bytes: int = MAX_BYTES, max_file_bytes: int = MAX_FILE_BYTES,
         max_depth: int = MAX_DEPTH):
    """遍历 ``root``（**不跟随链接**）→ :class:`TreeScan`；``root`` 不是普通目录 → ``None``。

    顺序固定为"广度优先 + 同层按名字小写排序"，所以同一棵树两次扫描逐条一致，
    不依赖文件系统的返回顺序（恢复时的指纹比对全靠这一点）。
    """
    try:
        info = os.lstat(str(root))
    except OSError:
        return None
    if _link_like(info) or not stat.S_ISDIR(info.st_mode):
        return None

    nodes: list = [Node(rel="", kind=KIND_DIR)]
    files = 0
    dirs = 1
    total = 0
    truncated = False
    queue: list = [(Path(root), "", 0)]
    while queue:
        base, rel, depth = queue.pop(0)
        try:
            with os.scandir(base) as iterator:
                children = []
                for entry in iterator:
                    try:
                        children.append((entry.name, entry.stat(follow_symlinks=False)))
                    except OSError:
                        children.append((entry.name, None))
        except OSError:
            # 读不了这一层：里面有什么是未知的，所以整棵树都不能算"看清了"。
            truncated = True
            continue
        children.sort(key=lambda item: item[0].lower())
        for name, child in children:
            child_rel = f"{rel}/{name}" if rel else name
            if child is None:
                nodes.append(Node(rel=child_rel, kind=KIND_OTHER, code=SKIP_READ_FAILED))
                truncated = True
                continue
            if _link_like(child):
                nodes.append(Node(rel=child_rel, kind=KIND_LINK, code=SKIP_LINK))
                continue
            if stat.S_ISDIR(child.st_mode):
                if depth + 1 > max_depth or dirs >= max_dirs:
                    nodes.append(Node(rel=child_rel, kind=KIND_DIR, code=SKIP_TRUNCATED))
                    truncated = True
                    continue
                dirs += 1
                nodes.append(Node(rel=child_rel, kind=KIND_DIR))
                queue.append((base / name, child_rel, depth + 1))
                continue
            if not stat.S_ISREG(child.st_mode):
                nodes.append(Node(rel=child_rel, kind=KIND_OTHER, code=SKIP_SPECIAL))
                continue
            size = int(child.st_size)
            mtime_ns = int(child.st_mtime_ns)
            if size > int(max_file_bytes):
                nodes.append(Node(rel=child_rel, kind=KIND_FILE, size=size,
                                  mtime_ns=mtime_ns, code=SKIP_TOO_LARGE))
                continue
            if files >= max_files or total + size > int(max_bytes):
                # 撞上限就停在这里：后面的条目连"发现"都不做（有界不是口头的）。
                nodes.append(Node(rel=child_rel, kind=KIND_FILE, size=size,
                                  mtime_ns=mtime_ns, code=SKIP_TRUNCATED))
                return TreeScan(nodes=tuple(nodes), size=total, truncated=True)
            files += 1
            total += size
            nodes.append(Node(rel=child_rel, kind=KIND_FILE, size=size, mtime_ns=mtime_ns))
    return TreeScan(nodes=tuple(nodes), size=total, truncated=truncated)


def _copy_blob(source: Path, target: Path) -> tuple:
    """把 ``source`` 抄到 ``target``（一次只过 ``CHUNK_BYTES``）→ ``(bytes, sha256)``。"""
    digest = hashlib.sha256()
    written = 0
    with open(source, "rb") as reader, open(target, "wb") as writer:
        while True:
            chunk = reader.read(CHUNK_BYTES)
            if not chunk:
                break
            writer.write(chunk)
            digest.update(chunk)
            written += len(chunk)
        writer.flush()
    return written, digest.hexdigest()


def store(root, tree: TreeScan, blob_dir: Path, key: str, *, budget: int):
    """按清单把字节抄进 ``blob_dir``（``<key>-NNNN.bin``）→ ``(meta, stored_bytes)``。

    ``budget`` 是调用方（回合账本）剩下来的字节预算：抄到这里就停，**没抄的那几条**
    带 :data:`SKIP_TRUNCATED` 进 ``skipped``——不是悄悄少一份，而是"恢复时明说没救
    回来"。``meta`` 是落盘形状（与 ``turn_rewind`` 的 ``pre/<key>.json`` 融在一起）。
    """
    meta = {
        "signature": tree.signature,
        "truncated": bool(tree.truncated),
        "total": int(tree.size),
        "dirs": [node.rel for node in tree.nodes
                 if node.kind == KIND_DIR and not node.code],
        "files": [],
        "skipped": [],
        "skipped_more": 0,
        "bytes": 0,
    }
    skipped = [(node.rel, node.code) for node in tree.nodes if node.code]
    stored = 0
    index = 0
    for node in tree.nodes:
        if node.kind != KIND_FILE or node.code:
            continue
        if stored + int(node.size) > int(budget):
            skipped.append((node.rel, SKIP_TRUNCATED))
            continue
        name = f"{key}-{index:04d}.bin"
        index += 1
        try:
            written, digest = _copy_blob(Path(root) / node.rel, Path(blob_dir) / name)
        except OSError:
            skipped.append((node.rel, SKIP_READ_FAILED))
            continue
        meta["files"].append({
            "rel": node.rel,
            "size": int(written),
            "mtime_ns": int(node.mtime_ns),
            "sha256": digest,
            "blob": name,
        })
        stored += int(written)
    meta["bytes"] = stored
    meta["skipped"] = [{"rel": rel, "code": code}
                       for rel, code in skipped[:int(MAX_SKIPPED_LISTED)]]
    meta["skipped_more"] = max(0, len(skipped) - int(MAX_SKIPPED_LISTED))
    meta["skipped_total"] = len(skipped)
    return meta, stored


def _write_one(blob: Path, target: Path, mtime_ns: int) -> None:
    """同目录临时文件 + ``os.replace``（读侧要么看不见、要么看见完整内容）。"""
    handle = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".rewind-dir.tmp",
                              dir=str(target.parent))
    os.close(handle[0])
    temp = Path(handle[1])
    try:
        with open(blob, "rb") as reader, open(temp, "wb") as writer:
            while True:
                chunk = reader.read(CHUNK_BYTES)
                if not chunk:
                    break
                writer.write(chunk)
            writer.flush()
        os.replace(str(temp), str(target))
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise
    if mtime_ns:
        try:
            os.utime(str(target), ns=(mtime_ns, mtime_ns))
        except OSError:
            pass


def write(root, meta: dict, blob_dir: Path) -> list:
    """把 ``meta`` 记的那棵树写回 ``root``（父目录按需创建，mtime 原样还原）。

    逐项结论：``ok``（写了）/ ``already``（盘上那一份与记录逐项一致，不用动）/
    ``blob_missing`` / ``write_failed`` / ``dir_failed``。**不抛**：一项失败不该让
    整棵树停手——其余的文件仍然值得救回来，失败的会如实出现在结论里。
    """
    results: list = []
    root = Path(root)
    blob_dir = Path(blob_dir)
    try:
        # 根目录本身也要建出来（`dirs` 里的空串只是"根"的记号，不产出结果条目：
        # "撤回了几个文件"要说得准，别把根目录算成一个文件）。
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return [{"path": str(root), "kind": KIND_DIR,
                 "code": RESULT_DIR_FAILED, "bytes": 0}]
    known: set = {str(root)}
    for rel in meta.get("dirs") or []:
        if not rel:
            continue  # 根由上面那一句保证
        path = root / rel
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            results.append({"path": str(path), "kind": KIND_DIR,
                            "code": RESULT_DIR_FAILED, "bytes": 0})
        else:
            known.add(str(path))
            results.append({"path": str(path), "kind": KIND_DIR,
                            "code": RESULT_OK, "bytes": 0})
    for item in meta.get("files") or []:
        rel = str(item.get("rel") or "")
        if not rel:
            continue
        path = root / rel
        size = int(item.get("size") or 0)
        mtime_ns = int(item.get("mtime_ns") or 0)
        try:
            info = os.lstat(str(path))
        except OSError:
            info = None
        if (info is not None and stat.S_ISREG(info.st_mode)
                and int(info.st_size) == size and int(info.st_mtime_ns) == mtime_ns):
            results.append({"path": str(path), "kind": KIND_FILE,
                            "code": RESULT_ALREADY, "bytes": size})
            continue
        name = str(item.get("blob") or "")
        blob = blob_dir / name if name else None
        if blob is None or not blob.is_file():
            results.append({"path": str(path), "kind": KIND_FILE,
                            "code": RESULT_BLOB_MISSING, "bytes": size})
            continue
        try:
            parent = str(path.parent)
            if parent not in known:
                path.parent.mkdir(parents=True, exist_ok=True)
                known.add(parent)
        except OSError:
            results.append({"path": str(path), "kind": KIND_FILE,
                            "code": RESULT_DIR_FAILED, "bytes": size})
            continue
        try:
            _write_one(blob, path, mtime_ns)
        except OSError:
            results.append({"path": str(path), "kind": KIND_FILE,
                            "code": RESULT_WRITE_FAILED, "bytes": size})
            continue
        results.append({"path": str(path), "kind": KIND_FILE,
                        "code": RESULT_OK, "bytes": size})
    return results


def clear(root, nodes, *, remove_root: bool = True) -> list:
    """删掉一棵**已经核对过指纹**的树：文件逐个再核 ``(size, mtime)``，不符就不碰。

    只报**有信息量**的结局：删掉的文件（``ok``）、已经不在的（``absent``）、被改过的
    （``changed``）、删不掉的（``remove_failed``）；目录只在**删不掉**时出声，最后
    一句是根目录自己。全成功时结果里只有文件与根——"撤回了几个文件"因此说得准。
    """
    results: list = []
    root = Path(root)
    for node in [item for item in nodes if item.kind == KIND_FILE]:
        path = root / node.rel
        try:
            info = os.lstat(str(path))
        except OSError:
            results.append({"path": str(path), "kind": KIND_FILE,
                            "code": RESULT_ABSENT, "bytes": 0})
            continue
        if (not stat.S_ISREG(info.st_mode) or int(info.st_size) != node.size
                or int(info.st_mtime_ns) != node.mtime_ns):
            results.append({"path": str(path), "kind": KIND_FILE,
                            "code": RESULT_CHANGED, "bytes": 0})
            continue
        try:
            os.unlink(str(path))
        except OSError:
            results.append({"path": str(path), "kind": KIND_FILE,
                            "code": RESULT_REMOVE_FAILED, "bytes": 0})
            continue
        results.append({"path": str(path), "kind": KIND_FILE,
                        "code": RESULT_OK, "bytes": node.size})
    subdirs = [item for item in nodes if item.kind == KIND_DIR and item.rel]
    for node in sorted(subdirs, key=lambda item: item.rel.count("/"), reverse=True):
        path = root / node.rel
        try:
            os.rmdir(str(path))
        except OSError:
            if os.path.lexists(str(path)):
                results.append({"path": str(path), "kind": KIND_DIR,
                                "code": RESULT_REMOVE_FAILED, "bytes": 0})
    if remove_root and os.path.lexists(str(root)):
        try:
            os.rmdir(str(root))
        except OSError:
            if os.path.lexists(str(root)):
                results.append({"path": str(root), "kind": KIND_DIR,
                                "code": RESULT_REMOVE_FAILED, "bytes": 0})
        else:
            results.append({"path": str(root), "kind": KIND_DIR,
                            "code": RESULT_OK, "bytes": 0})
    return results


__all__ = [
    "CHUNK_BYTES", "KIND_DIR", "KIND_FILE", "KIND_LINK", "KIND_OTHER",
    "MAX_BYTES", "MAX_DIRS", "MAX_DEPTH", "MAX_FILES", "MAX_FILE_BYTES",
    "MAX_SKIPPED_LISTED", "Node", "RESULT_ABSENT", "RESULT_ALREADY",
    "RESULT_BLOB_MISSING", "RESULT_CHANGED", "RESULT_DIR_FAILED", "RESULT_OK",
    "RESULT_REMOVE_FAILED", "RESULT_WRITE_FAILED", "SKIP_LINK", "SKIP_READ_FAILED",
    "SKIP_SPECIAL", "SKIP_TOO_LARGE", "SKIP_TRUNCATED", "TreeScan",
    "clear", "scan", "store", "write",
]
