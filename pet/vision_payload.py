# -*- coding: utf-8 -*-
"""Image → model payload: the mechanical tail that every screenshot path repeats.

Four product paths hand an image to a vision model — the agent's inline image
(``pet/chat/agent_screen.py``), the selection Q&A window
(``pet/screen_capture/vision_bridge.py``), the one-shot "look at the screen"
(``pet/vision.py``) and proactive screen watching (``pet/proactive``). Two of the
decisions in that chain belong to each caller and stay there: **which codec**
(PNG keeps recognised text lossless for the agent, JPEG keeps the request small
for full-screen grabs) and **what the caps are** (768 px / quality 70 for the
full-screen JPEG, 1568 px for the agent's inline PNG). Everything else is the
same mechanical work — fit the image inside a longest-edge cap without touching
its aspect ratio, run it through the codec, wrap the bytes in a data URI — and
that work lives here exactly once. A change to the mechanism (a different
resampler, stripping alpha, a new cap that also has to be honoured by a new
path) is therefore a one-place change instead of a four-place sweep.

Two backends, on purpose. The Qt paths start from a ``QImage`` grabbed on the GUI
thread; the PIL paths start from ``ImageGrab`` frames (the whole virtual desktop
in one call, which Qt cannot do). Crossing that boundary costs a full pixel
buffer copy — ≈6 MB for 1920×1080, on a path users wait for — so each family is
scaled and encoded by the library that produced the frame.

Both families follow one rule: cap the longest edge, never upscale, keep the
aspect ratio, never collapse a side below one pixel. They do **not** agree to the
last pixel, and that is left alone: Qt computes the target size inside
``QImage.scaled`` (integer arithmetic, which truncates), PIL rounds
``width * max_edge / longest`` here. A 1366×768 grab capped at 768 px is
(768, 431) through Qt and (768, 432) through PIL. Making them agree would change
the pixels one shipped path already sends, so ``tests/test_vision_payload.py``
pins the *rule* plus a one-pixel tolerance and records this divergence as a known
fact instead of pretending the two backends are interchangeable.

No third-party import at module level: ``pet/vision.py`` is on the chat window's
startup path and deliberately keeps PIL out of it (see its module docstring),
while ``pet/chat/agent_screen.py`` must stay Qt-free. Both import this module, so
this module may not drag either dependency in at import time.
"""

from __future__ import annotations

import base64
import io
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only, see the module docstring
    from PIL.Image import Image as PilImage
    from PySide6.QtGui import QImage

__all__ = [
    "PayloadEncodeError",
    "data_uri",
    "encode_pil_jpeg",
    "encode_qt_image",
    "scale_pil_image",
    "scale_qt_image",
]


class PayloadEncodeError(RuntimeError):
    """An image could not be turned into model bytes (empty, or the codec refused).

    Subclasses ``RuntimeError`` because every call site on this chain used to
    raise ``RuntimeError`` (or a subclass of it, such as ``ScreenCaptureError``)
    for exactly these failures; callers keep their existing ``except`` clauses.
    """


def data_uri(payload: bytes, media_type: str) -> str:
    """``b"..."`` → ``"data:image/png;base64,..."``, the URL of an ``image_url`` part.

    The media type is a parameter rather than something sniffed from the payload:
    it has to agree with whichever codec the caller chose, and that choice is the
    caller's product decision (see the module docstring), not a fact about bytes.
    """
    return f"data:{media_type};base64,{base64.b64encode(payload).decode('ascii')}"


def scale_qt_image(image: QImage, max_edge: int) -> QImage:
    """``QImage`` → longest edge ≤ ``max_edge`` (aspect kept, never upscaled).

    ``max_edge <= 0`` disables the cap and returns the image untouched. Images
    that already fit are returned as the same object: re-encoding a screenshot
    that needs no scaling must stay byte-for-byte what it was before the cap was
    introduced, so there is deliberately no "resize to the same size" step.
    """
    from PySide6.QtCore import Qt

    longest = max(int(image.width()), int(image.height()))
    if max_edge <= 0 or longest <= max_edge:
        return image
    scaled = image.scaled(
        int(max_edge), int(max_edge),
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    if scaled.isNull():
        raise PayloadEncodeError("image scaling produced a null QImage")
    return scaled


def encode_qt_image(image: QImage, image_format: str, quality: int = -1) -> bytes:
    """``QImage`` → encoded bytes in memory (this chain never writes a file).

    ``image_format`` is a Qt codec name (``"PNG"`` / ``"JPEG"``); ``quality`` is
    that codec's knob and defaults to Qt's own default, which is what a lossless
    format wants. Both are passed through verbatim so the produced bytes stay
    identical to the per-site ``QImage.save`` calls this replaced.
    """
    from PySide6.QtCore import QBuffer, QIODevice

    if image is None or image.isNull():
        raise PayloadEncodeError("image is empty; there is nothing to encode")
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise PayloadEncodeError("cannot open an in-memory buffer for encoding")
    try:
        if not image.save(buffer, image_format, int(quality)):
            raise PayloadEncodeError(f"{image_format} encoding failed")
        return bytes(buffer.data())
    finally:
        buffer.close()


def scale_pil_image(image: PilImage, max_edge: int) -> PilImage:
    """``PIL.Image`` → longest edge ≤ ``max_edge`` (aspect kept, never upscaled).

    Same rule as :func:`scale_qt_image`, including "return the original object
    when it already fits". The resampler is PIL's LANCZOS because that is what
    this family has always used; Qt's ``SmoothTransformation`` is not the same
    kernel, which is why the two backends are not merged into one call.
    """
    width, height = image.size
    if max_edge <= 0 or max(width, height) <= max_edge:
        return image
    from PIL import Image

    scale = max_edge / max(width, height, 1)
    return image.resize(
        (max(1, round(width * scale)), max(1, round(height * scale))),
        Image.LANCZOS,
    )


def encode_pil_jpeg(image: PilImage, quality: int) -> bytes:
    """``PIL.Image`` → JPEG bytes in memory.

    ``convert("RGB")`` first: JPEG carries no alpha channel, and an ``RGBA`` or
    palette frame would otherwise fail inside the encoder. This is also exactly
    what the per-site ``save`` calls did inline, so the bytes are unchanged.
    """
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, "JPEG", quality=int(quality))
    return buffer.getvalue()
