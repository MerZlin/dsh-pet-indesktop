"""Qt port of the Feiyu 1.9.4 preview rig. All coordinates are in artwork pixels."""
from __future__ import annotations

import json
from math import asin, atan2, cos, degrees, dist, hypot, sin, sqrt
from pathlib import Path
from zipfile import ZipFile

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPainterPathStroker, QPen

OUTFITS = {
    "": "肥鱼 · 女仆", "feiyu_winter/": "肥鱼 · 鲸鱼毛衣", "gpt/": "GPT · 白龙",
    "gpt_winter/": "GPT · 贝雷帽冬装", "grok/": "Grok · 黑金礼服", "starcat/": "星猫 · 星辉异瞳",
    "marigold/": "橙花 · 礼裙", "feiyu_hat/": "肥鱼 · 鲸鱼礼帽", "nightcat/": "黑猫 · 睡眠眼罩",
}


def _clamp(x, lo=0, hi=1):
    return max(lo, min(hi, x))


def mix(a, b, t):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def _pose(side, p, grip, dy):
    shoulder = (300 + side * 61, 219 + dy)
    rx, ry = side * (p[0] - shoulder[0]), p[1] - 219
    reach = _clamp((hypot(rx, ry) - 52) / 56)
    yaw = (0.61 * atan2(p[0] - 224, p[1] - 215) - 0.025 if grip else
           side * _clamp(0.87 * atan2(rx - 23 + reach * 11, ry - 21), -1.035, 0.88))
    heading = atan2(p[0] - shoulder[0], p[1] - shoulder[1])
    flex = 0.96 - asin(19 * sin(0.96) / max(19, dist(p, shoulder)))
    yaw = _clamp(yaw, heading - flex, heading + flex)
    wrist = (p[0] - 19 * sin(yaw), p[1] - 19 * cos(yaw))
    span = dist(shoulder, wrist)
    chord = atan2(wrist[0] - shoulder[0], wrist[1] - shoulder[1])
    axis = _clamp(chord - side * atan2(13 + _clamp(-rx * 0.16, 0, 12), span), yaw - 0.38, yaw + 0.38)
    q = cos(axis - chord)
    length = span / (q + sqrt(max(0, q * q - 5 / 9)))
    elbow = (wrist[0] - sin(axis) * length, wrist[1] - cos(axis) * length)
    return shoulder, elbow, wrist, yaw


class Rig:
    def __init__(self):
        self.archive = ZipFile(Path(__file__).resolve().parents[1] / 'wardrobe.zip')
        data = json.loads(self.archive.read('rig.json'))
        self.cfg, self.offsets = data['config'], data['sprites']
        self.images = {}

    def close(self):
        self.images.clear()
        self.archive.close()

    def mouse(self, u, v):
        x, y = _clamp(u) * 12, _clamp(v) * 8
        i, j = min(11, int(x)), min(7, int(y))
        offsets = self.cfg['standard']['mouse_offsets']
        n = j * 13 + i
        dx, dy = mix(mix(offsets[n], offsets[n + 1], x - i),
                     mix(offsets[n + 13], offsets[n + 14], x - i), y - j)
        return 196 + dx, 281 + dy

    def _draw(self, painter, key, dy=0, *, origin=None, yaw=0, side=1):
        if key not in self.images:
            img = QImage.fromData(self.archive.read(key + '.png'))
            if img.isNull():
                raise ValueError(key)
            self.images[key] = img
        x, y = self.offsets[key]
        if origin is None:
            painter.drawImage(QPointF(x, y + dy), self.images[key])
            return
        painter.save()
        painter.translate(*origin)
        painter.rotate(-degrees(yaw))
        painter.scale(side / 2, 0.5)
        painter.drawImage(QPointF(x - 64, y - 64), self.images[key])
        painter.restore()

    def _sleeve(self, painter, arm, side, palette):
        a, m, c, yaw = arm
        bend = 0.84 * atan2(side * (c[0] - a[0]), c[1] - a[1])
        frames = [(p, sin(t), cos(t)) for p, t in ((a, 0), (m, bend), (c, side * yaw))]

        def point(i, u, v):
            (x, y), sn, cs = frames[i]
            return x + side * (cs * u + sn * v), y - sn * u + cs * v

        painter.save()
        for n, (_, spec) in enumerate(self.cfg['cloth'], 1):
            coords = [QPointF(*mix(point(i, x, y), point(j, u, v), k)) for i, x, y, j, u, v, k in spec]
            path = QPainterPath(coords[0])
            for ix in range(1, len(coords), 3):
                path.cubicTo(*coords[ix:ix + 3])
            path.closeSubpath()
            painter.fillPath(path, QColor(palette[n]))
            if n == 1:
                edge = path
                painter.setClipPath(edge)
        painter.restore()
        pen = QPen(QColor(palette[0]), 1.52)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.strokePath(edge, pen)

    def draw(self, painter: QPainter, elapsed, options, points, pressed, keys, buttons):
        mode, look = options.mode, tuple(OUTFITS)[options.outfit]
        standard = mode == 'standard'
        theme = 'gpt/' if look.startswith('gpt') else '' if look.startswith('feiyu') else look
        dy = -2 * sin(elapsed * 1.57)
        purple = theme == 'gpt/' and options.purple
        self._draw(painter, look + ('motion/purple' if purple else 'motion/body'), dy)
        phase = elapsed % 4.2
        if options.face:
            face = options.face - 1
            frame = ('01232100', '01232100', '01232321', '01233000')[face][int(elapsed * 6) % 8]
            key = (f'{look}expression/{face}-{frame}' if look else
                   f'{mode}/face/{face}' if frame == '0' else f'motion/face{face}-{frame}')
            self._draw(painter, key, dy)
        elif 1.5 <= phase < 1.68:
            prefix = ('blank' if theme == 'gpt/' and not purple else 'idle')
            self._draw(painter, (look + 'expression/' + prefix if look else 'motion/blink') +
                       ('2' if 1.55 < phase < 1.63 else '1'), dy)
        self._draw(painter, theme + 'motion/' + mode)
        for i, combo in enumerate(self.cfg[mode]['keyboard']):
            if combo and all(k in keys for k in combo):
                self._draw(painter, f'{theme}{mode}/keyboard/{i}')
        painter.translate(0, self.cfg['deskY'])
        arms = [_pose(side, pt, standard and i == 0, dy) for i, (side, pt) in enumerate(zip((-1, 1), points))]
        for i, p in enumerate(points):
            if i == 0 and standard:
                for bit, part in ((0, ''), (1, '_left'), (2, '_right'), (4, '_side')):
                    if bit == 0 or buttons & bit:
                        self._draw(painter, theme + 'rig/mouse' + part, origin=p, yaw=arms[0][3])
            else:
                self._draw(painter, 'rig/shadow', origin=(p[0], p[1] + 16))
        for side, arm in zip((-1, 1), arms):
            self._sleeve(painter, arm, side, self.cfg['palettes'][look])
        for side, (a, m, c, yaw) in zip((-1, 1), arms):
            # Keep the shoulder under the hair, but the moving forearm over the dress.
            opening = mix(m, c, 0.29 if look else 0.2)
            start = mix(a, opening, 30 / max(30, dist(a, opening)))
            line = QPainterPath(QPointF(*start))
            line.lineTo(QPointF(*c))
            stroke = QPainterPathStroker()
            stroke.setWidth(29)
            stroke.setCapStyle(Qt.PenCapStyle.RoundCap)
            clip = QPainterPath()
            clip.addRect(QRectF(0 if side < 0 else 300, 0, 300 if side < 0 else 312, 354))
            painter.save()
            painter.setClipPath(clip.subtracted(stroke.createStroke(line)))
            self._draw(painter, look + 'rig/cover', dy - self.cfg['deskY'])
            painter.restore()
        for i, (_, _, wrist, yaw) in enumerate(arms):
            side = -1 if i == 0 else 1
            art = 'wrist'
            grip = i == 0 and standard
            if not look:
                art = f'grip{buttons & 7}' if grip else 'touch2' if pressed[i] else 'wrist'
            self._draw(painter, look + 'rig/' + art, origin=wrist, yaw=yaw, side=side)
            if look:
                fingers = buttons if grip else 3 if pressed[i] else 0
                for bit, finger in ((1, 'left'), (2, 'right'), (4, 'side')):
                    if fingers & bit:
                        self._draw(painter, 'rig/finger_' + finger, origin=points[i], yaw=yaw, side=side)
