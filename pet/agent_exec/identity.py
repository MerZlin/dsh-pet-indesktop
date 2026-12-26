# -*- coding: utf-8 -*-
"""受控执行 v2：文件 / 目录 / 工作区身份（SPEC §2.2.4）。

四样东西，全部是**确认那一刻的快照**，进 `request_digest`，并在 T9 与提交临界区
（9b）各重算一次：

- `content_digest`：**完整** SHA-256，只对显式文件操作数（首版即 `py_run_file`
  的 `script`）。超过 8 MiB 由 schema 层在参数校验时硬拒绝，本模块不采样、不降级。
- `dir_identity`：目录操作数（`py_pytest`）的**条目清单摘要**。枚举顺序确定性
  （深度 1–8 逐层下行，同层按 `normcase(relpath)` 码位升序），累计到 2048 项即停并
  置 `truncated`。它**不是**内容集合摘要，也不冻结递归内容（§2.2.4 的「明确声明」）。
- `workspace_fingerprint`：工作区根目录句柄的 `GetFileInformationByHandle`
  四元组里的一项——`(real_root_normcase, VolumeSerialNumber, root_file_index)`，
  用来检出「同一路径换了实体目录（重命名/替换/换盘）」。
- `file_quad`：exe 身份的四元组 `(规范化真实路径, VolumeSerialNumber+FileIndex,
  size, mtime_ns)`，每次提交前重查（§2.1「任何一项变化 → `denied/exe_changed`」）。

`GetFileInformationByHandle` 只能通过 Win32 句柄拿到，因此本模块属**执行层**（与
`job.py` 同级：允许 ctypes，禁 Qt / 网络）。非 Windows 平台一律抛
`IdentityError("platform_unsupported")`——执行功能本身在不具备该保证的平台上整体
禁用（§2.4.1），这里不静默退化成一个「看起来能用」的摘要。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from hashlib import sha256
from typing import Iterable

from .. import platform_facts
from .policy import canonical_json, normalize_path

__all__ = [
    "DIR_DEPTH_LIMIT",
    "DIR_ENTRY_LIMIT",
    "DirIdentity",
    "FileIdentity",
    "IdentityError",
    "content_digest",
    "dir_identity",
    "file_quad",
    "workspace_fingerprint",
]

#: §2.2.4 的目录枚举上限（深度 8 层、前 2048 项；超出**不硬拒**，可确认 + 标注）。
DIR_DEPTH_LIMIT = 8
DIR_ENTRY_LIMIT = 2048

_GENERIC_READ = 0x80000000
_FILE_READ_ATTRIBUTES = 0x0080
_FILE_SHARE_ALL = 0x00000007
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000


class IdentityError(RuntimeError):
    """身份算不出来。`code` 直接是 §2.7.4 的原因码（当前只用 `platform_unsupported`）。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """一个文件的四元组身份（`exe_identity` 的每一项；换过文件就变）。"""

    real_path: str
    file_id: str
    size: int
    mtime_ns: int

    def as_pairs(self) -> tuple[tuple[str, object], ...]:
        return (
            ("real_path", self.real_path),
            ("file_id", self.file_id),
            ("size", int(self.size)),
            ("mtime_ns", int(self.mtime_ns)),
        )

    def same_as(self, other: "FileIdentity | None") -> bool:
        return other is not None and self == other


@dataclass(frozen=True, slots=True)
class DirIdentity:
    """目录目标身份（§2.2.4）：条目清单摘要，不是内容冻结。"""

    digest: str
    entries: int
    truncated: bool
    depth_limit: int = DIR_DEPTH_LIMIT

    @property
    def note(self) -> str:
        """确认框/审计上要如实标注的一句话（超限时才有内容）。"""
        if not self.truncated:
            return ""
        return f"目录过大／过深，只绑定前 {DIR_ENTRY_LIMIT} 项、深度 {DIR_DEPTH_LIMIT} 层"


# --------------------------------------------------------------------------
# Win32 句柄面（只有这一个函数需要 ctypes）
# --------------------------------------------------------------------------


def _handle_info(path: str) -> tuple[int, int, int, int, int]:
    """打开路径并返回 `(volume_serial, file_index_high, file_index_low, size, mtime_ticks)`。

    目录要用 `FILE_FLAG_BACKUP_SEMANTICS` 才打得开；共享模式给全（只读查询不该因为
    别人正开着而失败）。任何一步失败都抛 `IdentityError`，不吞。
    """
    if not platform_facts.is_windows():
        raise IdentityError("platform_unsupported", "非 Windows 平台不具备 Job/Object 保证")
    import ctypes
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", FILETIME),
            ("ftLastAccessTime", FILETIME),
            ("ftLastWriteTime", FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    create.restype = wintypes.HANDLE
    info = kernel32.GetFileInformationByHandle
    info.argtypes = [wintypes.HANDLE, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
    info.restype = wintypes.BOOL
    close = kernel32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL

    handle = create(
        str(path), _GENERIC_READ | _FILE_READ_ATTRIBUTES, _FILE_SHARE_ALL, None,
        _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle is None or handle == invalid:
        raise IdentityError("identity_unavailable", f"打不开 {path}（err={ctypes.get_last_error()}）")
    try:
        data = BY_HANDLE_FILE_INFORMATION()
        if not info(handle, ctypes.byref(data)):
            raise IdentityError("identity_unavailable", f"GetFileInformationByHandle 失败：{path}")
        size = (int(data.nFileSizeHigh) << 32) | int(data.nFileSizeLow)
        ticks = (int(data.ftLastWriteTime.dwHighDateTime) << 32) | int(data.ftLastWriteTime.dwLowDateTime)
        return (
            int(data.dwVolumeSerialNumber),
            int(data.nFileIndexHigh),
            int(data.nFileIndexLow),
            size,
            ticks,
        )
    finally:
        close(handle)


def _file_id(volume_serial: int, index_high: int, index_low: int) -> str:
    return f"{volume_serial:08x}-{(index_high << 32) | index_low:016x}"


# --------------------------------------------------------------------------
# 对外接口
# --------------------------------------------------------------------------


def file_quad(path: str) -> FileIdentity:
    """`(规范化真实路径, volume+file index, size, mtime_ns)`（§2.1 的 exe 四元组口径）。

    mtime 用 `GetFileInformationByHandle` 的 `ftLastWriteTime`（100ns 刻度 → ns），
    而不是 `os.stat`：同一份身份必须由同一套 API 得出，否则「路径 vs 句柄」两套
    时间精度会在提交临界区里制造假变化。
    """
    real = normalize_path(path)
    volume, index_high, index_low, size, ticks = _handle_info(real)
    return FileIdentity(
        real_path=real,
        file_id=_file_id(volume, index_high, index_low),
        size=int(size),
        mtime_ns=int(ticks) * 100,
    )


def content_digest(path: str, *, chunk_bytes: int = 1024 * 1024) -> str:
    """显式文件操作数的**完整** SHA-256（§2.2.4；大小上限由 schema 层硬拒）。"""
    digest = sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_bytes)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def workspace_fingerprint(workspace_root: str) -> str:
    """§2.2.4 的 `workspace_fingerprint`：取自工作区根目录句柄的两个内核字段。"""
    volume, index_high, index_low, _size, _ticks = _handle_info(workspace_root)
    payload = {
        "real_root_normcase": normalize_path(workspace_root),
        "volume_serial_number": int(volume),
        "root_file_index": (int(index_high) << 32) | int(index_low),
    }
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _entry_kind(path: str) -> str:
    try:
        if os.path.isdir(path):
            return "dir"
        return "file"
    except OSError:
        return "other"


def _entry_meta(path: str) -> tuple[int, int]:
    try:
        stat = os.stat(path)
    except OSError:
        return (0, 0)
    return (int(stat.st_size), int(stat.st_mtime_ns))


def dir_identity(workspace_root: str, target: str) -> DirIdentity:
    """§2.2.4 的 `dir_identity`（目标必须已解析成真实路径）。

    枚举规则**确定性**（禁止赌目录枚举顺序）：深度 1–8 逐层下行，同层内按
    `normcase(relpath)` 的码位升序；累计到 2048 项即停并置 `truncated`。截取位置
    因此唯一（先层后序），与文件系统返回顺序无关。
    """
    root = os.path.realpath(workspace_root)
    target_real = os.path.realpath(target)
    relative = os.path.relpath(target_real, root)
    target_relpath = "" if relative == "." else relative.replace("\\", "/")

    entries: list[tuple[str, str, int, int]] = []
    truncated = False
    level: list[tuple[str, str]] = [(target_real, target_relpath)]
    closed = False
    for _depth in range(1, DIR_DEPTH_LIMIT + 1):
        if not level:
            break
        batch: list[tuple[str, str]] = []
        for parent_real, parent_rel in level:
            try:
                with os.scandir(parent_real) as iterator:
                    names = sorted((entry.name for entry in iterator), key=lambda name: os.path.normcase(name))
            except OSError:
                continue
            for name in names:
                rel = f"{parent_rel}/{name}" if parent_rel else name
                batch.append((os.path.join(parent_real, name), rel))
        # 同层按 `normcase(relpath)` 的码位升序（跨父目录一起排，截取位置才唯一）。
        batch.sort(key=lambda item: os.path.normcase(item[1]))
        next_level: list[tuple[str, str]] = []
        for path, rel in batch:
            if len(entries) >= DIR_ENTRY_LIMIT:
                truncated = True
                closed = True
                break
            kind = _entry_kind(path)
            size, mtime_ns = _entry_meta(path)
            entries.append((rel, kind, size, mtime_ns))
            if kind == "dir":
                next_level.append((path, rel))
        if closed:
            break
        level = next_level
    if level and not closed:
        # 深度到顶但还有下一层：按 §2.2.4 标注「过深」，不硬拒。
        truncated = truncated or bool(level)

    payload = {
        "target_relpath": target_relpath,
        "depth_limit": DIR_DEPTH_LIMIT,
        "entry_limit": DIR_ENTRY_LIMIT,
        "entries": [list(item) for item in entries],
        "truncated": truncated,
    }
    return DirIdentity(
        digest=sha256(canonical_json(payload).encode("utf-8")).hexdigest(),
        entries=len(entries),
        truncated=truncated,
    )


def digests_for(entries: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    """把 `(工作区相对原文, 真实路径)` 逐项算成 `content_digests`（顺序即入参顺序）。"""
    return tuple((relpath, content_digest(real)) for relpath, real in entries)
