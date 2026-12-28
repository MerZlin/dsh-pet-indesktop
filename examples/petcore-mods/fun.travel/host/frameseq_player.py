"""小屋内小肥鱼真实帧序列播放器（仅在 UI 打开且小屋页可见时惰性解码，带 LRU 上限）。"""

from __future__ import annotations

import random
from collections import OrderedDict
from pathlib import Path
from typing import Sequence

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap, QTransform

MAX_CACHED_PIXMAPS = 96
_CATEGORIES = ("idle", "move", "turn", "click", "random")


def discover_frameseq_clips(frameseq_root: Path | None) -> dict[str, list[Path]]:
    """只索引帧文件路径，不解码任何图片。"""
    clips: dict[str, list[Path]] = {}
    if frameseq_root is None or not frameseq_root.is_dir():
        return clips
    for cat in _CATEGORIES:
        cat_dir = frameseq_root / cat
        if not cat_dir.is_dir():
            continue
        for sub in sorted(cat_dir.iterdir()):
            if not sub.is_dir():
                continue
            frames = sorted(sub.glob("f_*.webp"))
            if frames:
                clips[f"{cat}/{sub.name}"] = frames
    return clips


def _crop_alpha_rect(img: QImage) -> QImage:
    """按非透明内容紧裁（保持底部脚线贴地），避免帧序列留白把人物缩得过小。"""
    if img.isNull() or not img.hasAlphaChannel():
        return img
    rgba = img.convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = rgba.width(), rgba.height()
    # 采样每 4px 找紧包盒，速度极快 (<0.2ms)
    ptr = rgba.constBits()
    buf = bytes(ptr)
    stride = rgba.bytesPerLine()
    min_x, max_x = w, -1
    min_y, max_y = h, -1
    for y in range(0, h, 3):
        row_start = y * stride
        for x in range(0, w, 3):
            if buf[row_start + x * 4 + 3] > 24:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < min_x or max_y < min_y:
        return img
    pad = 8
    x0 = max(0, min_x - pad)
    y0 = max(0, min_y - pad)
    x1 = min(w, max_x + pad)
    y1 = min(h, max_y + pad)
    return img.copy(x0, y0, max(1, x1 - x0), max(1, y1 - y0))


class RoomSpritePlayer:
    """按关键词切换真实帧序列并以 ~15fps 步进播放，找不到帧序列时回退静态团子图。"""

    def __init__(
        self,
        frameseq_root: Path | None,
        *,
        fallback_image: Path | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._clips = discover_frameseq_clips(frameseq_root)
        self._fallback_image = fallback_image
        self._rng = rng or random.Random()
        self._current_key: str = ""
        self._current_frames: list[Path] = []
        self._frame_idx: int = 0
        self._last_signature: tuple[str, tuple[str, ...]] = ("", ())
        self._cache: OrderedDict[tuple[str, int, bool], QPixmap] = OrderedDict()
        self.select_by_keywords(("待机呼吸",), fallback_category="idle")

    @property
    def clip_count(self) -> int:
        return len(self._clips)

    @property
    def current_clip_name(self) -> str:
        return self._current_key

    def clear_cache(self) -> None:
        self._cache.clear()

    def select_by_keywords(
        self,
        keywords: Sequence[str],
        *,
        fallback_category: str = "idle",
        force: bool = False,
    ) -> str:
        sig = (str(fallback_category or "idle"), tuple(str(k) for k in keywords))
        if not force and sig == self._last_signature and self._current_frames:
            return self._current_key
        self._last_signature = sig

        if not self._clips:
            self._current_key = ""
            self._current_frames = []
            self._frame_idx = 0
            return ""

        matches: list[str] = []
        for kw in keywords:
            needle = str(kw or "").strip()
            if not needle:
                continue
            for key in self._clips:
                if needle in key and key not in matches:
                    matches.append(key)

        if not matches:
            prefix = f"{fallback_category}/"
            matches = [key for key in self._clips if key.startswith(prefix)]
        if not matches:
            matches = [key for key in self._clips if key.startswith("idle/")] or list(self._clips)

        chosen = self._rng.choice(matches)
        if chosen != self._current_key:
            self._current_key = chosen
            self._current_frames = self._clips[chosen]
            self._frame_idx = 0
        return self._current_key

    def step(self) -> None:
        if not self._current_frames:
            return
        # 原始帧序列大多 24fps (241 帧)，小屋 15fps 步进 2 帧；独立轻量帧包 (~60 帧) 步进 1 帧
        step_by = 2 if len(self._current_frames) > 150 else 1
        self._frame_idx = (self._frame_idx + step_by) % len(self._current_frames)

    def _load_scaled_pixmap(
        self, path: Path, target_height: int, *, flip_x: bool
    ) -> QPixmap | None:
        th = max(32, int(target_height))
        key = (str(path), th, bool(flip_x))
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached

        img = QImage(str(path))
        if img.isNull():
            return None
        cropped = _crop_alpha_rect(img)
        scaled = cropped.scaledToHeight(th, Qt.TransformationMode.SmoothTransformation)
        pm = QPixmap.fromImage(scaled)
        if flip_x and not pm.isNull():
            pm = pm.transformed(
                QTransform().scale(-1.0, 1.0),
                Qt.TransformationMode.SmoothTransformation,
            )
        self._cache[key] = pm
        while len(self._cache) > MAX_CACHED_PIXMAPS:
            self._cache.popitem(last=False)
        return pm

    def current_pixmap(
        self, target_height: int, *, flip_x: bool = False
    ) -> QPixmap | None:
        if self._current_frames:
            path = self._current_frames[self._frame_idx % len(self._current_frames)]
            pm = self._load_scaled_pixmap(path, target_height, flip_x=flip_x)
            if pm is not None and not pm.isNull():
                return pm
        if self._fallback_image is not None and self._fallback_image.is_file():
            return self._load_scaled_pixmap(
                self._fallback_image, target_height, flip_x=flip_x
            )
        return None
