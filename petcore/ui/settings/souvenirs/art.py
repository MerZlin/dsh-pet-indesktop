"""Shared poses, artwork and the painter path for previews and non-GL systems."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import (
    QColor,
    QImage,
    QLinearGradient,
    QMatrix4x4,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
    QTransform,
    QVector3D,
)
from PySide6.QtWidgets import QApplication, QStyle

from petcore.community.store import bundle_dir

ROOT = bundle_dir() / "souvenirs"


@dataclass(frozen=True)
class Item:
    id: str
    name: str
    model: str
    width: int
    height: int
    thickness: float
    radius: float
    front: str
    gloss: float
    back: str = ""
    front_mask: str = ""
    back_mask: str = ""

    def path(self, key: str) -> Path:
        return ROOT / getattr(self, key)

    @property
    def dimensions(self) -> str:
        if self.model == "dome":
            return f"Ø {self.width} mm"
        return f"{self.width} × {self.height} mm"

    @property
    def extent(self) -> float:
        return max(self.width, self.height) / 2


def collection() -> tuple[Item, ...]:
    return tuple(Item(**row) for row in json.loads((ROOT / "collection.json").read_text("utf-8")))


def reduced_motion() -> bool:
    hints = QApplication.styleHints()
    if hasattr(hints, "accessibility"):
        accessibility = hints.accessibility()
        if hasattr(accessibility, "motionPreference"):
            return accessibility.motionPreference().name == "ReducedMotion"
    return QApplication.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration) == 0


@dataclass
class Pose:
    yaw: float = 0
    pitch: float = 0
    roll: float = 0
    zoom: float = 1

    @classmethod
    def initial(cls, item: Item) -> Pose:
        return cls(yaw=180 if item.model == "foil" else 0)

    @property
    def back(self) -> bool:
        return math.cos(math.radians(self.yaw)) * math.cos(math.radians(self.pitch)) < 0

    def tilted(self, dx: float, dy: float) -> Pose:
        # Convert screen-space input back to the rolled object's axes.
        angle = math.radians(self.roll)
        c, s = math.cos(angle), math.sin(angle)
        return replace(self, yaw=self.yaw + c * dx + s * dy, pitch=self.pitch - s * dx + c * dy)

    def rotation(self) -> QMatrix4x4:
        matrix = QMatrix4x4()
        matrix.rotate(-self.roll, 0, 0, 1)
        matrix.rotate(self.pitch, 1, 0, 0)
        matrix.rotate(self.yaw, 0, 1, 0)
        return matrix

    def scale(self, item: Item, rect: QRectF) -> float:
        # Fit in the same space while rotating the long ticket into portrait.
        angle = math.radians(self.roll)
        c, s = abs(math.cos(angle)), abs(math.sin(angle))
        w, h = item.width, item.height
        return self.zoom * item.extent * min(rect.width() / (w * c + h * s), rect.height() / (w * s + h * c))


def _blank_back(item: Item) -> QImage:
    img = QImage(512, round(512 * item.height / item.width), QImage.Format.Format_RGB32)
    img.fill(QColor("#f6f3ea" if item.model == "paper" else "#e1e6f2"))
    if item.model == "dome":
        metal = QLinearGradient(0, 0, 455, 515)
        for pos, color in enumerate(("#64728b", "#ecf3fa", "#9ca9bd", "#e2e5ec", "#657188")):
            metal.setColorAt(pos / 4, QColor(color))
        with QPainter(img) as p:
            p.fillRect(img.rect(), metal)
            p.setPen(QPen(QColor("#707e96"), 7))
            p.drawEllipse(24, 24, 464, 464)
    return img


@lru_cache(maxsize=8)
def texture(item: Item, back: bool) -> QImage:
    """RGB = print, alpha = foil coverage. The silhouette comes from geometry."""
    side = "back" if back else "front"
    img = QImage(str(item.path(side))) if getattr(item, side) else _blank_back(item)
    if img.isNull():
        raise ValueError(f"{item.name}贴图不可用")
    img = img.convertToFormat(QImage.Format.Format_RGBA8888)
    if getattr(item, side + "_mask"):
        mask = QImage(str(item.path(side + "_mask")))
        if mask.isNull() or mask.size() != img.size():
            raise ValueError(f"{item.name}镭射遮罩不可用")
        # Preserve unassociated RGB even where the coating is almost absent.
        gray = mask.convertToFormat(QImage.Format.Format_Grayscale8)
        img.bits()[3::4] = (
            bytes(gray.constBits())
            if gray.bytesPerLine() == gray.width()
            else b"".join(gray.constScanLine(y)[: gray.width()] for y in range(gray.height()))
        )
    return img


def _print_image(item: Item, pose: Pose, *, foil: bool = True) -> QImage:
    source = texture(item, pose.back)
    # Reinterpret alpha as unused, without multiplying the ink colours by the mask.
    img = source.copy()
    img.reinterpretAsFormat(QImage.Format.Format_RGBX8888)
    img.bits()[3::4] = b"\xff" * (img.width() * img.height())
    x = math.sin(math.radians(pose.yaw))
    y = math.sin(math.radians(pose.pitch))
    w, h = img.width(), img.height()
    badge = item.model == "dome" and not pose.back
    if foil and (item.model == "foil" or badge):
        layer = QImage(img.size(), QImage.Format.Format_ARGB32_Premultiplied)
        shift = (0.98 * x + 1.25 * y) * h
        gradient = QLinearGradient(0, shift - 0.04 * h, 0.22 * h, shift + h)
        gradient.setSpread(QLinearGradient.Spread.RepeatSpread)
        for i, rgb in enumerate(
            ("#1449ff", "#00dfff", "#0aff82", "#fff139", "#ff4438", "#ff126a", "#7037ff", "#1449ff")
        ):
            gradient.setColorAt(i / 7, QColor(rgb))
        with QPainter(layer) as p:
            p.fillRect(layer.rect(), gradient)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
            p.drawImage(0, 0, source)
        with QPainter(img) as p:
            p.setOpacity(0.30 if badge else 0.86)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
            p.drawImage(0, 0, layer)
    with QPainter(img) as p:
        if badge and foil:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(QColor(0, 0, 0, 0)))
            # Stable silver flakes. Only the intensity changes as the badge turns.
            for i in range(88):
                theta = 2.4 * i
                distance = 0.31 + 0.16 * ((i * 0.618) % 1)
                cx = w * (0.5 + distance * math.cos(theta))
                cy = h * (0.5 + distance * math.sin(theta))
                glow = max(0.0, math.cos(i * 1.8 + 6 * x + 5 * y)) ** 6
                if glow < 0.16 or source.pixelColor(int(cx), int(cy)).alpha() < 160:
                    continue
                r = w * (0.006 + 0.012 * glow)
                spark = QPainterPath()
                spark.moveTo(cx, cy - r)
                for dx, dy in ((r, 0), (0, r), (-r, 0), (0, -r)):
                    spark.quadTo(cx, cy, cx + dx, cy + dy)
                p.fillPath(spark, QColor(255, 255, 255, round(245 * glow)))
        if item.model == "dome" and pose.back:
            for color, width, offset in (("#515a68", 16, 5), ("#c0c9d9", 12, 0), ("#ffffff", 3, -3)):
                p.setPen(QPen(QColor(color), width))
                p.drawLine(92, 256 + offset, 420, 256 + offset)
                p.drawEllipse(83, 240, 29, 32)
                p.drawEllipse(397, 240, 29, 32)
        sheen = QLinearGradient(0, 0, w, h * 0.26)
        center = 0.28 + 0.36 * x + 0.24 * y
        for k, a in ((-0.18, 0), (0, 255), (0.05, 50), (0.13, 0)):
            sheen.setColorAt(
                max(0, min(1, center + k)),
                QColor(255, 255, 255, round(a * item.gloss * (0.28 if badge else 0.65))),
            )
        p.fillRect(img.rect(), sheen)
    return img


def draw_item(
    p: QPainter, item: Item, pose: Pose, rect: QRectF, preview: QImage | None = None, *, foil: bool = True
) -> None:
    """Project the visible face into the same perspective as the GL camera."""
    scale = pose.scale(item, rect)
    rot = pose.rotation()
    sign = -1 if pose.back else 1
    w, h = item.width, item.height
    src = QPolygonF([QPointF(0, 0), QPointF(w, 0), QPointF(w, h), QPointF(0, h)])
    dst = QPolygonF()
    for pt in src:
        v = rot.map(QVector3D(sign * (pt.x() - w / 2), h / 2 - pt.y(), 0) / item.extent)
        dst.append(rect.center() + QPointF(v.x(), -v.y()) * (scale * 4 / (4 - v.z())))
    transform = QTransform()
    p.save()
    p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
    if abs(rot.mapVector(QVector3D(0, 0, 1)).z()) < 0.006 or not QTransform.quadToQuad(src, dst, transform):
        p.setPen(QPen(QColor("#b3bccc"), max(1.5, item.thickness * scale / item.extent)))
        p.drawPolygon(dst)
    else:
        p.setWorldTransform(transform, True)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, w, h), item.radius, item.radius)
        p.setClipPath(path)
        p.drawImage(
            path.boundingRect(), preview if preview is not None else _print_image(item, pose, foil=foil)
        )
        p.setPen(QPen(QColor(235, 241, 255, 195), 1.4 if item.model == "dome" else 0.35))
        p.drawPath(path)
    p.restore()


def backdrop(p: QPainter, rect: QRectF) -> None:
    light = QRadialGradient(rect.center() - QPointF(0, rect.height() * 0.2), rect.width() * 0.72)
    light.setColorAt(0, QColor("#3a4d76"))
    light.setColorAt(0.65, QColor("#1c2846"))
    light.setColorAt(1, QColor("#10172c"))
    p.fillRect(rect, light)
