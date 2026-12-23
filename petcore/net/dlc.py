"""官方资源与 DLC 清单及多源下载引擎（纯网络层，零 Qt）。

职责：
1. 域名分层白名单（归档包 = GitHub/jsDelivr/Gitee；模型 = 额外放行 ModelScope/HF）。
2. 拉取并缓存 ``dlc-index.json``（ETag/304、6h 缓存、全源失败降级旧缓存、``file://`` 离线）。
3. 按 ``kind`` 执行剩余空间预检、字节上限守卫，以及单文件/分片/多文件断点续传与 SHA-256 校验。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence
from urllib.parse import urlsplit

from .. import paths
from ..contracts.archive import MARKET_ARCHIVE_LIMITS, BudgetExceeded
from ..dlc.model import (
    KIND_FEATURE_MOD,
    KIND_LOCAL_LLM_MODEL,
    DlcFile,
    DlcIndex,
    DlcItem,
    parse_dlc_index,
)
from ..market.errors import TransferCancelled
from . import errors, http, packs
from .github_mirrors import expand_github_urls, normalize_policy
from .stream_download import check_cancelled, file_sha256, reserve_download

logger = logging.getLogger("petcore.net.dlc")

DLC_ARCHIVE_HOSTS: tuple[str, ...] = (*packs.DEFAULT_PACK_HOSTS, "gitee.com")
DLC_MODEL_HOSTS: tuple[str, ...] = (
    *DLC_ARCHIVE_HOSTS,
    "modelscope.cn",
    "www.modelscope.cn",
    "huggingface.co",
    "hf-mirror.com",
    "cdn-lfs.hf.co",
    "cdn-lfs-us-1.hf.co",
    "us.aws.cdn.hf.co",
    "cas-bridge.xethub.hf.co",
)

MAX_INDEX_BYTES = 8 * 1024 * 1024
INDEX_TTL_SECONDS = 6 * 60 * 60
ARCHIVE_MAX_BYTES = 4 * 1024 * 1024 * 1024
MODEL_MAX_BYTES = 64 * 1024 * 1024 * 1024
_COPY_CHUNK = 1024 * 1024
USER_AGENT = packs.USER_AGENT

ProgressCallback = Callable[[int, int], None]
CancelCallback = Callable[[], bool]


@dataclass(frozen=True, slots=True)
class DlcIndexResult:
    index: DlcIndex
    origin: str = ""
    fetched_at: float = 0.0
    stale: bool = False
    problems: tuple[str, ...] = ()

    @property
    def local_file_root(self) -> Path | None:
        parts = urlsplit(str(self.origin))
        if parts.scheme.lower() != "file":
            return None
        return _file_path(str(self.origin)).resolve().parent


def _file_path(url: str) -> Path:
    parts = urlsplit(str(url))
    raw_path = urllib.request.url2pathname(parts.path)
    if parts.netloc and parts.netloc.lower() not in {"", "localhost"}:
        raw_path = f"//{parts.netloc}{raw_path}"
    return Path(raw_path)


def is_allowed_dlc_url(
    url: str,
    kind: str,
    *,
    allow_file: bool = False,
    allow_loopback_http: bool = False,
    extra_hosts: Sequence[str] = (),
) -> bool:
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    scheme = (parts.scheme or "").lower()
    if scheme == "file":
        return bool(allow_file)
    if parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if scheme == "http":
        return bool(allow_loopback_http and host in {"127.0.0.1", "localhost", "::1"})
    if scheme != "https":
        return False
    base = DLC_MODEL_HOSTS if kind == KIND_LOCAL_LLM_MODEL else DLC_ARCHIVE_HOSTS
    allowed = {item.lower() for item in (*base, *extra_hosts)}
    return host in allowed


def _cache_paths(root: Path) -> tuple[Path, Path]:
    base = paths.cache_dir(Path(root), "dlc")
    return base / "dlc-index.json", base / "dlc-index.meta.json"


def _write_atomic(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(body)
    os.replace(tmp, path)


def _read_meta(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _fetch_local_index(url: str, *, validator) -> tuple[DlcIndex, bytes]:
    path = _file_path(url)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise errors.NetworkError(f"读取本地清单失败：{type(exc).__name__}", reason=errors.NETWORK) from exc
    if size > MAX_INDEX_BYTES:
        raise errors.NetworkError("本地清单超过 8 MiB 上限", reason=errors.PROTOCOL)
    body = path.read_bytes()
    index = parse_dlc_index(body, url_validator=validator)
    return index, body


def _fetch_remote_index(
    url: str,
    *,
    etag: str = "",
    timeout: float = 15.0,
) -> tuple[bytes | None, str]:
    target = packs.resolve_github_asset(str(url), timeout=min(12.0, float(timeout)))
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(target, headers=headers)
    routes = (False,) if _is_loopback_http(target) else None
    try:
        response = http.urlopen(request, timeout=timeout, pollute=False, routes=routes)
    except urllib.error.HTTPError as exc:
        if int(getattr(exc, "code", 0) or 0) == 304:
            return None, etag
        raise errors.http_error(exc) from exc
    with response:
        status = int(getattr(response, "status", 200) or 200)
        if status < 200 or status >= 300:
            raise errors.NetworkError(f"DLC 清单返回 {status}", reason=errors.PROTOCOL)
        chunks: list[bytes] = []
        total = 0
        while True:
            block = response.read(256 * 1024)
            if not block:
                break
            total += len(block)
            if total > MAX_INDEX_BYTES:
                raise errors.NetworkError("DLC 清单超过 8 MiB 上限", reason=errors.PROTOCOL)
            chunks.append(block)
        new_etag = ""
        try:
            new_etag = str(response.headers.get("ETag") or "")
        except AttributeError:
            pass
        return b"".join(chunks), new_etag


def fetch_dlc_index(
    urls: Sequence[str],
    root: Path,
    *,
    custom_url: str = "",
    force: bool = False,
    ttl_s: float = INDEX_TTL_SECONDS,
    timeout: float = 15.0,
    cancel: CancelCallback | None = None,
    extra_hosts: Sequence[str] = (),
) -> DlcIndexResult:
    """获取并解析统一 DLC 清单；遵循「清单不走不受控第三方代理」红线。"""
    root = Path(root)
    custom = str(custom_url or "").strip()

    if custom.lower().startswith("file://"):
        if cancel is not None and cancel():
            raise TransferCancelled("cancelled")
        validator = lambda url, kind: is_allowed_dlc_url(  # noqa: E731
            url, kind, allow_file=True, extra_hosts=extra_hosts
        )
        index, _body = _fetch_local_index(custom, validator=validator)
        return DlcIndexResult(
            index=index,
            origin=custom,
            fetched_at=time.time(),
            stale=False,
            problems=index.diagnostics,
        )

    loopback = _is_loopback_http(custom)
    validator = lambda url, kind: is_allowed_dlc_url(  # noqa: E731
        url, kind, allow_file=False, allow_loopback_http=loopback, extra_hosts=extra_hosts
    )
    cache_file, meta_file = _cache_paths(root)
    meta = _read_meta(meta_file)
    now = time.time()

    if not force and cache_file.is_file():
        try:
            age = now - float(meta.get("fetched_at") or cache_file.stat().st_mtime)
            if age < float(ttl_s):
                cached_index = parse_dlc_index(
                    cache_file.read_bytes(), url_validator=validator
                )
                return DlcIndexResult(
                    index=cached_index,
                    origin=str(meta.get("url") or "cache"),
                    fetched_at=float(meta.get("fetched_at") or cache_file.stat().st_mtime),
                    stale=False,
                    problems=cached_index.diagnostics,
                )
        except Exception:  # noqa: BLE001 - 坏缓存继续拉远端
            pass

    candidates: list[str] = []
    if custom:
        if not http.is_https_url(custom) and not _is_loopback_http(custom):
            raise errors.NetworkError(
                "自定义清单地址必须是 https:// 或 file://", reason=errors.PROTOCOL
            )
        candidates.append(custom)
    for item in urls:
        if str(item).strip() and str(item).strip() not in candidates:
            candidates.append(str(item).strip())

    problems: list[str] = []
    for candidate in candidates:
        if cancel is not None and cancel():
            raise TransferCancelled("cancelled")
        host = packs.host_of(candidate) or "-"
        etag = str(meta.get("etag") or "") if meta.get("url") == candidate else ""
        try:
            body, new_etag = _fetch_remote_index(candidate, etag=etag, timeout=timeout)
            if body is None:
                if not cache_file.is_file():
                    problems.append(f"{host}: 304 但没有本地缓存")
                    continue
                body = cache_file.read_bytes()
            index = parse_dlc_index(body, url_validator=validator)
        except TransferCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.info("DLC 清单源失败：host=%s type=%s", host, type(exc).__name__)
            problems.append(f"{host}: {type(exc).__name__}")
            continue

        try:
            _write_atomic(cache_file, body)
            _write_atomic(
                meta_file,
                json.dumps(
                    {
                        "url": candidate,
                        "etag": new_etag,
                        "fetched_at": now,
                        "generated_at": index.generated_at,
                    },
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8"),
            )
        except OSError:
            pass
        return DlcIndexResult(
            index=index,
            origin=candidate,
            fetched_at=now,
            stale=False,
            problems=tuple((*problems, *index.diagnostics)),
        )

    if cache_file.is_file():
        try:
            cached_index = parse_dlc_index(cache_file.read_bytes(), url_validator=validator)
            problems.append("清单可能过期：所有清单源均不可用，正在使用本地缓存")
            return DlcIndexResult(
                index=cached_index,
                origin=str(meta.get("url") or "cache"),
                fetched_at=float(meta.get("fetched_at") or 0.0),
                stale=True,
                problems=tuple(problems),
            )
        except Exception:  # noqa: BLE001
            pass

    raise errors.NetworkError(
        "无法读取 DLC 清单：" + ("；".join(dict.fromkeys(problems)) or "没有可用源"),
        reason=errors.NETWORK,
    )


def _is_loopback_http(url: str) -> bool:
    parts = urlsplit(str(url))
    return (parts.scheme or "").lower() == "http" and (parts.hostname or "").lower() in {
        "127.0.0.1",
        "localhost",
        "::1",
    }


def max_bytes_for_kind(kind: str) -> int:
    if kind == KIND_FEATURE_MOD:
        return MARKET_ARCHIVE_LIMITS.compressed_bytes
    if kind == KIND_LOCAL_LLM_MODEL:
        return MODEL_MAX_BYTES
    return ARCHIVE_MAX_BYTES


def check_disk_space(dest_dir: Path, required_bytes: int) -> None:
    """下载前预检剩余空间；不足时立刻给出可读错误。"""
    probe = Path(dest_dir)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        return
    if free < required_bytes:
        need_gb = required_bytes / (1024**3)
        free_gb = free / (1024**3)
        raise errors.NetworkError(
            f"目标磁盘空间不足：需要约 {need_gb:.2f} GiB，剩余 {free_gb:.2f} GiB",
            reason=errors.INTERNAL,
        )


def _is_within(root: Path, target: Path) -> bool:
    try:
        target.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except (OSError, ValueError):
        return False


def _copy_local_file(
    url: str,
    dest: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    local_file_root: Path | None,
    max_bytes: int,
    progress: ProgressCallback | None = None,
    cancel: CancelCallback | None = None,
) -> Path:
    if local_file_root is None:
        raise errors.NetworkError("file:// 资源缺少本地授权目录", reason=errors.PROTOCOL)
    source = _file_path(url)
    if not _is_within(local_file_root, source):
        raise errors.NetworkError("file:// 资源超出授权目录", reason=errors.PROTOCOL)
    if not source.is_file():
        raise errors.NetworkError("本地资源文件不存在", reason=errors.NETWORK)
    actual_size = source.stat().st_size
    if actual_size > max_bytes:
        raise BudgetExceeded("compressed", max_bytes, actual_size)
    if actual_size != expected_size:
        raise errors.NetworkError(
            f"本地资源大小不符：期望 {expected_size}，实际 {actual_size}",
            reason=errors.PROTOCOL,
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = Path(f"{dest}.part")
    done = 0
    try:
        with source.open("rb") as src, part.open("wb") as out:
            while True:
                if cancel is not None and cancel():
                    raise TransferCancelled("cancelled")
                block = src.read(_COPY_CHUNK)
                if not block:
                    break
                done += len(block)
                out.write(block)
                if progress is not None:
                    progress(done, expected_size)
        digest = file_sha256(part)
        check_cancelled(cancel)
        if expected_sha256 and digest != expected_sha256:
            raise errors.NetworkError("本地资源 SHA-256 不一致", reason=errors.PROTOCOL)
        os.replace(part, dest)
    except Exception:
        part.unlink(missing_ok=True)
        raise
    return dest


def _download_single_file(
    file_spec: DlcFile,
    dest_dir: Path,
    *,
    kind: str,
    connections: int,
    timeout: float,
    mirror_policy: str,
    custom_mirror_prefix: str,
    progress: ProgressCallback | None,
    cancel: CancelCallback | None,
    local_file_root: Path | None,
    max_bytes: int,
) -> Path:
    dest = Path(dest_dir) / file_spec.filename
    if int(file_spec.size) > max_bytes:
        raise BudgetExceeded("compressed", max_bytes, int(file_spec.size))

    if (
        dest.is_file()
        and dest.stat().st_size == int(file_spec.size)
        and file_sha256(dest) == file_spec.sha256
    ):
        if progress is not None:
            progress(int(file_spec.size), int(file_spec.size))
        return dest

    if file_spec.urls and urlsplit(file_spec.urls[0]).scheme.lower() == "file":
        with reserve_download(dest):
            return _copy_local_file(
                file_spec.urls[0],
                dest,
                expected_size=int(file_spec.size),
                expected_sha256=file_spec.sha256,
                local_file_root=local_file_root,
                max_bytes=max_bytes,
                progress=progress,
                cancel=cancel,
            )

    if file_spec.parts or kind != KIND_LOCAL_LLM_MODEL:
        pack_entry = packs.PackEntry(
            id="dlc-file",
            name=file_spec.filename,
            version="1",
            filename=file_spec.filename,
            size=int(file_spec.size),
            sha256=file_spec.sha256,
            character="",
            urls=file_spec.urls,
            links={},
            notes="",
            parts=tuple(
                packs.PackPart(
                    filename=part.filename,
                    size=int(part.size),
                    sha256=part.sha256,
                    urls=part.urls,
                )
                for part in file_spec.parts
            ),
            prefer_parts=file_spec.prefer_parts,
        )
        result = packs.download_pack(
            pack_entry,
            dest_dir,
            connections=connections,
            timeout=timeout,
            progress=progress,
            cancel=cancel,
            max_bytes=max_bytes,
            policy=mirror_policy,
            custom_mirror_prefix=custom_mirror_prefix,
        )
        return result.path

    # 模型多文件/超大单文件：按策略展开 GitHub 地址，保留原始地址（如 ModelScope/HF）
    chosen = normalize_policy(mirror_policy)
    urls = expand_github_urls(file_spec.urls, chosen, custom_prefix=custom_mirror_prefix)
    source = packs._Source(urls, int(file_spec.size), file_spec.sha256)  # noqa: SLF001
    with reserve_download(dest):
        packs._download_source(  # noqa: SLF001
            source,
            dest,
            connections=connections,
            timeout=timeout,
            progress=progress,
            cancel=cancel,
            max_bytes=max_bytes,
        )
    return dest


def download_dlc_item(
    item: DlcItem,
    dest_dir: Path,
    *,
    connections: int = 4,
    timeout: float = 20.0,
    mirror_policy: str = "auto",
    custom_mirror_prefix: str = "",
    progress: ProgressCallback | None = None,
    cancel: CancelCallback | None = None,
    local_file_root: Path | None = None,
) -> Path:
    """下载 ``item`` 的全部文件到 ``dest_dir``；单文件返回文件路径，多文件/模型返回目录。"""
    if not item.files:
        raise errors.NetworkError("DLC 条目没有任何文件", reason=errors.PROTOCOL)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = max_bytes_for_kind(item.kind)
    total_size = item.total_size
    if total_size > max_bytes:
        raise BudgetExceeded("compressed", max_bytes, total_size)

    reserve = (
        total_size + 256 * 1024 * 1024
        if item.kind == KIND_LOCAL_LLM_MODEL
        else int(total_size * 1.15)
    )
    check_disk_space(dest_dir, reserve)

    if len(item.files) == 1 and item.kind != KIND_LOCAL_LLM_MODEL:
        return _download_single_file(
            item.files[0],
            dest_dir,
            kind=item.kind,
            connections=connections,
            timeout=timeout,
            mirror_policy=mirror_policy,
            custom_mirror_prefix=custom_mirror_prefix,
            progress=progress,
            cancel=cancel,
            local_file_root=local_file_root,
            max_bytes=max_bytes,
        )

    completed = 0
    high = 0
    for spec in item.files:
        if cancel is not None and cancel():
            raise TransferCancelled("cancelled")

        def _file_progress(done: int, _file_total: int, base: int = completed, span: int = int(spec.size)) -> None:
            nonlocal high
            if progress is None:
                return
            overall = base + min(max(0, int(done)), span)
            high = max(high, overall)
            progress(high, total_size)

        _download_single_file(
            spec,
            dest_dir,
            kind=item.kind,
            connections=connections,
            timeout=timeout,
            mirror_policy=mirror_policy,
            custom_mirror_prefix=custom_mirror_prefix,
            progress=_file_progress if progress is not None else None,
            cancel=cancel,
            local_file_root=local_file_root,
            max_bytes=max_bytes,
        )
        completed += int(spec.size)
        if progress is not None:
            high = max(high, completed)
            progress(high, total_size)
    return dest_dir
