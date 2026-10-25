# -*- coding: utf-8 -*-
"""聊天附件接入：上限口径、纯校验与剪贴板临时物化。

从 `pet/chat/widgets.py` 拆出的唯一归属地（4.5.0 C 线）：

- 预算常量（`MAX_*`）是附件链的**单一**口径——发送侧（`pet/chat/attachment_tray.py`
  的 `AttachmentTray.attachment_prompt` / `image_payloads`，聊天窗与助手面板共用）
  与校验侧共用，不允许各留一份；
- `validate_attachment_additions` 及其判定助手是**纯函数**：只读磁盘元信息，
  不碰任何控件、不弹任何提示（警告文案由调用方决定怎么呈现）；
- 剪贴板缓存（`paste-*.png`）是"附件链只认路径"这条不变量在粘贴入口的落地：
  内存图先落成临时文件，归属纪律只收我们自己的文件。

本模块不 import 任何 Qt 控件类（只用 `QImage` / `QPixmap` 做 mime 形态归一），
所以 attach 之外的纯逻辑可以在没有窗口的环境里断言。
"""

from __future__ import annotations

import logging
import mimetypes
import tempfile
import time
from pathlib import Path

from PySide6.QtGui import QImage, QPixmap

# 附件上限（与发送逻辑共用，超限时明确提示而非静默跳过）
MAX_ATTACHMENTS = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024          # 单张图片 10MB 上限
MAX_IMAGE_TOTAL_BYTES = 20 * 1024 * 1024     # 图片总大小 20MB 上限
MAX_TEXT_TOTAL_CHARS = 200_000               # 文本总长 20 万字符上限
TEXT_EXTENSIONS = {".txt", ".md", ".json", ".csv", ".py", ".log", ".yaml", ".yml", ".xml"}

#: 粘贴/拖拽进来的内存图落盘处（系统临时目录下；附件链只认路径，图必须先有路径）。
CLIPBOARD_IMAGE_DIR = "dsh-pet-chat-clipboard"
#: 剪贴板缓存的懒清扫阈值：超过一天没人引用的 paste-*.png 在下次落盘时清掉。
CLIPBOARD_IMAGE_MAX_AGE_S = 24 * 3600


def attachment_is_image(path: Path) -> bool:
    mime = mimetypes.guess_type(path.name)[0] or ""
    return mime.startswith("image/")


def attachment_is_text(path: Path) -> bool:
    return path.suffix.lower() in TEXT_EXTENSIONS


def attachment_file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def attachment_text_chars(path: Path) -> int:
    """文本附件的字符数；只读前 MAX_TEXT_TOTAL_CHARS+1 字符，超大文件不整读。"""
    if not attachment_is_text(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return len(fh.read(MAX_TEXT_TOTAL_CHARS + 1))
    except OSError:
        return 0


def validate_attachment_additions(current, candidates) -> tuple[list[Path], list[str]]:
    """校验新增附件，返回（应接受的新增路径, 超限警告文案）。

    规则：
    - 附件总量 ≤ MAX_ATTACHMENTS；
    - 必须为图片或文本（attachment_is_image / attachment_is_text 之一），否则拒绝并提示暂不支持；
    - 图片单张 ≤ MAX_IMAGE_BYTES，图片总大小 ≤ MAX_IMAGE_TOTAL_BYTES；
    - 文本总长度 ≤ MAX_TEXT_TOTAL_CHARS；
    - 重复路径 / 非文件直接忽略（不视为超限）。
    """
    accepted: list[Path] = []
    warnings: list[str] = []
    seen = set(current)
    total_count = len(current)
    image_bytes = sum(attachment_file_size(p) for p in current if attachment_is_image(p))
    text_chars = sum(attachment_text_chars(p) for p in current if attachment_is_text(p))

    for value in candidates:
        path = Path(value).expanduser().resolve()
        if path in seen:
            continue
        if not path.is_file():
            continue
        if not (attachment_is_image(path) or attachment_is_text(path)):
            ext = path.suffix.lower() or path.name
            warnings.append(f"暂不支持 {ext} 的文件格式（支持：文本和图片）")
            continue
        if total_count >= MAX_ATTACHMENTS:
            warnings.append(f"附件最多 {MAX_ATTACHMENTS} 个，{path.name} 未添加")
            continue
        if attachment_is_image(path):
            size = attachment_file_size(path)
            if size > MAX_IMAGE_BYTES:
                warnings.append(f"图片 {path.name} 超过 10MB，未添加")
                continue
            if image_bytes + size > MAX_IMAGE_TOTAL_BYTES:
                warnings.append(f"图片总大小超过 20MB，{path.name} 未添加")
                continue
            image_bytes += size
        elif attachment_is_text(path):
            chars = attachment_text_chars(path)
            if text_chars + chars > MAX_TEXT_TOTAL_CHARS:
                warnings.append(f"文本总长超过 20 万字符，{path.name} 未添加")
                continue
            text_chars += chars
        accepted.append(path)
        seen.add(path)
        total_count += 1
    return accepted, warnings


def clipboard_image_dir() -> Path:
    root = Path(tempfile.gettempdir()) / CLIPBOARD_IMAGE_DIR
    root.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - CLIPBOARD_IMAGE_MAX_AGE_S
    for stale in root.glob("paste-*.png"):
        try:
            if stale.stat().st_mtime < cutoff:
                stale.unlink()
        except OSError:
            pass  # 清扫是顺手的事，占用/权限问题不值得中断粘贴
    return root


def mime_to_image(mime) -> QImage:
    """mimeData.imageData() 的两种形态（QImage / QPixmap）归一成 QImage。"""
    data = mime.imageData()
    if isinstance(data, QImage):
        return data
    if isinstance(data, QPixmap):
        return data.toImage()
    return QImage()


def save_clipboard_image(image: QImage) -> Path | None:
    """内存图 → 临时 PNG（附件链只认路径）。失败返回 None（调用方按无图处理）。"""
    if image is None or image.isNull():
        return None
    try:
        path = clipboard_image_dir() / f"paste-{time.time_ns()}.png"
        if image.save(str(path), "PNG"):
            return path
    except OSError:
        logging.getLogger(__name__).exception("剪贴板图片落盘失败")
    return None


def is_clipboard_cache_file(path: Path) -> bool:
    """只认我们自己在剪贴板缓存目录里落盘的文件（用户文件的删除权不在我们）。"""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    return (resolved.name.startswith("paste-") and resolved.suffix == ".png"
            and resolved.parent == (Path(tempfile.gettempdir()) / CLIPBOARD_IMAGE_DIR).resolve())


def discard_clipboard_cache(path) -> None:
    """附件移除/发送完成后，把粘贴产生的临时文件收回（用户文件绝不动）。"""
    try:
        resolved = Path(path).resolve()
    except (OSError, TypeError):
        return
    if not is_clipboard_cache_file(resolved):
        return
    try:
        resolved.unlink(missing_ok=True)
    except OSError:
        pass  # 删除失败只是临时目录里多躺一天，懒清扫会收


def looks_like_real_text(text: str) -> bool:
    """剪贴板文本是"真内容"还是截图工具附带的文件名占位。

    占位形态：单行、不超过 260 字符、长得像图片文件名/路径（"xxx.png"、"
    C:\\tmp\\shot.jpg"）。Office 里复制的文字（多行/自然语言）一律算真内容——
    那时剪贴板里的位图是 Office 顺手渲染的，不是用户想粘的东西（盲审 M4）。
    """
    if not text:
        return False
    if "\n" in text or len(text) > 260:
        return True
    tail = text.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem, dot, ext = tail.rpartition(".")
    return not (dot and stem and ext.lower() in ("png", "jpg", "jpeg", "webp", "gif", "bmp"))
