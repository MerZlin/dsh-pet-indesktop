# -*- coding: utf-8 -*-
"""Thread-safe representative-frame decoding for animation menu thumbnails."""
from __future__ import annotations

import threading
import hashlib
import json
import os
import tempfile
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QImageReader

from . import catalog

try:
    import imageio_ffmpeg
    from .ffmpeg_hide import install as _install_ffmpeg_hide

    _install_ffmpeg_hide()
except Exception:  # pragma: no cover - optional dependency in GIF-only installs
    imageio_ffmpeg = None


REPRESENTATIVE_FRACTION = 0.62
_CACHE_LIMIT = 128
_DISK_CACHE_LIMIT = 256
# 缓存只存 128px 缩略图：菜单图标槽位 ~18 逻辑像素（HiDPI ×2~3 也够），
# 原尺寸（640×390+ RGBA ≈1MB/张）整帧缓存 106 段动画就是 100MB+ 常驻
# （实机：右键逛动画菜单 90→231MB 且不回落）。视觉无损，内存两个量级。
_THUMBNAIL_MAX_SIDE = 128
_DISK_CACHE_DIR = Path(tempfile.gettempdir()) / "dsh-pet-thumbs"
#: 无源素材包的帧序列目录：``f_%04d.webp`` + ``meta.json``（帧数的权威来源）
_FRAMESEQ_GLOB = "f_*.webp"
_FRAMESEQ_META = "meta.json"
_DECODE_SEMAPHORE = threading.BoundedSemaphore(2)
_cache_lock = threading.Lock()
_image_cache: dict[tuple[str, int, int], QImage] = {}
_inflight: dict[tuple[str, int, int], threading.Event] = {}


def _as_thumbnail(image: QImage) -> QImage:
    """把任意来源的代表帧收进 128px 缩略图（含旧版磁盘缓存里的全尺寸条目）。"""
    if image.isNull() or max(image.width(), image.height()) <= _THUMBNAIL_MAX_SIDE:
        return image
    return image.scaled(
        _THUMBNAIL_MAX_SIDE, _THUMBNAIL_MAX_SIDE,
        Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
    )


def representative_frame_index(frame_count: int, fraction: float = REPRESENTATIVE_FRACTION) -> int:
    """Choose a recognisable later-middle frame instead of near-identical intros."""
    count = max(1, int(frame_count or 1))
    return max(0, min(count - 1, int((count - 1) * float(fraction))))


def _decode_gif(path: Path) -> QImage:
    reader = QImageReader(str(path))
    count = max(1, reader.imageCount())
    target = representative_frame_index(count)
    if target and not reader.jumpToImage(target):
        reader = QImageReader(str(path))
        image = QImage()
        for _index in range(target + 1):
            image = reader.read()
            if image.isNull():
                break
        return image
    return reader.read()


def _decode_webm(path: Path) -> QImage:
    if imageio_ffmpeg is None:
        return QImage()
    generator = None
    try:
        generator = imageio_ffmpeg.read_frames(
            str(path),
            pix_fmt="rgba",
            bits_per_pixel=32,
            input_params=["-c:v", "libvpx-vp9"],
        )
        meta = next(generator)
        fps = float(meta.get("fps") or 24.0)
        duration = float(meta.get("duration") or 0.0)
        count = max(1, int(round(fps * duration)))
        target = representative_frame_index(count)
        size = meta.get("size") or meta.get("source_size") or (catalog.CANVAS_W, catalog.CANVAS_H)
        width, height = int(size[0]), int(size[1])
        expected = width * height * 4
        for index, frame in enumerate(generator):
            if index < target:
                continue
            if len(frame) != expected:
                return QImage()
            return QImage(
                frame, width, height, width * 4, QImage.Format.Format_RGBA8888,
            ).copy()
    except Exception:
        return QImage()
    finally:
        if generator is not None:
            try:
                generator.close()
            except Exception:
                pass
    return QImage()


def _decode_frameseq(directory: Path) -> QImage:
    """从帧序列目录取代表帧（无源素材包的缩略图来源，issue #403）。

    帧命名是转换器写出的连续 ``f_%04d.webp``，帧数以 ``meta.json`` 的 ``frames``
    为权威（与 ``frameseq_clip`` 同口径；meta 缺失/非法才数一次磁盘）。只读
    **一帧**：菜单图标槽位 ~18 逻辑像素，读一帧后由 ``_as_thumbnail`` 收到 128px，
    不解码整段动画（否则 106 段素材的菜单又是一次解码风暴）。

    取代表帧而非首帧：开场几帧往往几乎同形，首帧在图标里认不出是哪个动作
    （与 webm/gif 路线共用 ``representative_frame_index``）。
    """
    count = _frameseq_frame_count(directory)
    if count <= 0:
        return QImage()
    tried: set[int] = set()
    for index in (representative_frame_index(count), 0):
        if index in tried:
            continue
        tried.add(index)
        frame = _frameseq_frame_path(directory, index)
        if frame is None:
            continue
        image = QImage(str(frame))
        if not image.isNull():
            return image
    return QImage()


def _frameseq_frame_count(directory: Path) -> int:
    """帧序列目录的帧数：``meta.json.frames`` 优先，缺失/非法才数盘（一次 glob）。"""
    try:
        meta = json.loads((directory / _FRAMESEQ_META).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = None
    if isinstance(meta, dict):
        frames = meta.get("frames")
        if isinstance(frames, int) and not isinstance(frames, bool) and frames > 0:
            return frames
    try:
        return len(list(directory.glob(_FRAMESEQ_GLOB)))
    except OSError:
        return 0


def _frameseq_frame_path(directory: Path, index: int) -> Path | None:
    """按编号现推帧路径；该文件不在盘上时退回帧表里最接近的一帧（或 None）。

    现推是常态（连续命名、不物化帧表）；退回帧表只在半拷贝/丢帧的目录上发生，
    那正是"给张能看的图总比空图标好"的场景——解码失败仍由调用方按失败处理。
    """
    candidate = directory / f"f_{index + 1:04d}.webp"
    if candidate.is_file():
        return candidate
    try:
        listed = sorted(directory.glob(_FRAMESEQ_GLOB))
    except OSError:
        return None
    if not listed:
        return None
    return listed[min(index, len(listed) - 1)]


def _disk_cache_path(key: tuple[str, int, int]) -> Path:
    digest = hashlib.sha1("|".join(map(str, key)).encode("utf-8")).hexdigest()
    return _DISK_CACHE_DIR / f"{digest}.png"


def _read_disk_cache(key: tuple[str, int, int]) -> QImage:
    cache_path = _disk_cache_path(key)
    try:
        image = QImage(str(cache_path))
        if image.isNull():
            return QImage()
        return image
    except Exception:
        return QImage()


def _trim_disk_cache() -> None:
    try:
        entries = [path for path in _DISK_CACHE_DIR.glob("*.png") if path.is_file()]
        if len(entries) <= _DISK_CACHE_LIMIT:
            return
        entries.sort(key=lambda path: path.stat().st_mtime_ns)
        for path in entries[:-_DISK_CACHE_LIMIT]:
            try:
                path.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _write_disk_cache(key: tuple[str, int, int], image: QImage) -> None:
    cache_path = _disk_cache_path(key)
    tmp_path = cache_path.with_name(
        f".{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        _DISK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        if image.save(str(tmp_path), "PNG"):
            os.replace(tmp_path, cache_path)
            _trim_disk_cache()
    except Exception:
        pass
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


def _decode_representative_frame(path: Path) -> QImage:
    if path.is_dir():
        # 无源素材包：素材位置就是帧序列目录（issue #403）
        return _decode_frameseq(path)
    if not path.is_file():
        return QImage()
    if path.suffix.lower() == ".gif":
        return _decode_gif(path)
    return _decode_webm(path)


def decode_representative_frame(path: str | Path) -> QImage:
    """Decode once per file version and share the result across pet windows.

    ``path`` 可以是视频/GIF 文件，也可以是帧序列目录（无源素材包，见
    ``_decode_frameseq``）。失败**绝不**入内存/磁盘缓存：同一位置下一次调用
    会重新解码（半拷贝、正在安装的素材因此能自愈，而不是永久停在空图标）。
    """
    path = Path(path)
    try:
        stat = path.stat()
    except OSError:
        return QImage()
    key = (str(path.resolve()), int(stat.st_mtime_ns), int(stat.st_size))

    with _cache_lock:
        cached = _image_cache.get(key)
        if cached is not None:
            return QImage(cached)
        disk_cached = _as_thumbnail(_read_disk_cache(key))
        if not disk_cached.isNull():
            _image_cache[key] = QImage(disk_cached)
            return disk_cached
        event = _inflight.get(key)
        owner = event is None
        if owner:
            event = threading.Event()
            _inflight[key] = event

    if not owner:
        event.wait()
        with _cache_lock:
            return QImage(_image_cache.get(key, QImage()))

    try:
        with _DECODE_SEMAPHORE:
            image = _as_thumbnail(_decode_representative_frame(path))
        if not image.isNull():
            with _cache_lock:
                if len(_image_cache) >= _CACHE_LIMIT:
                    _image_cache.pop(next(iter(_image_cache)))
                _image_cache[key] = QImage(image)
            _write_disk_cache(key, image)
        return image
    finally:
        with _cache_lock:
            event = _inflight.pop(key, None)
            if event is not None:
                event.set()
