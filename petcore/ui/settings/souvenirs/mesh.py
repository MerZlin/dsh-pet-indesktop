"""Generate interleaved position, normal, UV and surface index in object space."""

from __future__ import annotations

from array import array
from functools import lru_cache
from math import cos, pi, sin, tau

from .art import Item

FLOATS = 9


@lru_cache(maxsize=4)
def geometry(item: Item) -> bytes:
    data = array("f")
    w, h, d = item.width / 2, item.height / 2, item.thickness / 2
    scale = item.extent

    def vertex(x, y, z, nx, ny, nz, face=2):
        u = 0.5 + (-x if face == 1 else x) / (2 * w)
        return (x / scale, y / scale, z / scale, nx, ny, nz, u, 0.5 - y / (2 * h), face)

    def connect(row, other):
        for i in range(len(row)):
            a, b, c, e = row[i - 1], row[i], other[i], other[i - 1]
            data.extend(a + b + c + c + e + a)

    def fan(center, row):
        for i in range(len(row)):
            data.extend(center + row[i - 1] + row[i])

    if item.model != "dome":
        r = item.radius
        outline = []
        for quadrant, (sx, sy) in enumerate(((1, 1), (-1, 1), (-1, -1), (1, -1))):
            for k in range(11):
                angle = (quadrant + k / 10) * pi / 2
                x, y = cos(angle), sin(angle)
                outline.append((sx * (w - r) + r * x, sy * (h - r) + r * y, x, y))
        edges = []
        for face, sign in enumerate((1, -1)):
            fan(
                vertex(0, 0, d * sign, 0, 0, sign, face),
                [vertex(x, y, d * sign, 0, 0, sign, face) for x, y, _, _ in outline],
            )
            edges.append([vertex(x, y, d * sign, nx, ny, 0) for x, y, nx, ny in outline])
        connect(*edges)
    else:
        circle = [(cos(tau * i / 112), sin(tau * i / 112)) for i in range(112)]

        def ring(radius, z, slope, nz, face=2):
            return [vertex(radius * x, radius * y, z, slope * x, slope * y, nz, face) for x, y in circle]

        # Slightly convex print, rolled lip, recessed steel plate.
        last = None
        for k in range(1, 17):
            t = k / 16
            row = ring(t * w * 0.967, d - 2 * t * t, 0.17 * t + 0.35 * t**8, 1, 0)
            if last is None:
                fan(vertex(0, 0, d, 0, 0, 1, 0), row)
            else:
                connect(last, row)
            last = row
        last = ring(w * 0.967, d - 2, 0.65, 0.85)
        for radius, z, slope, nz in (
            (w, 0, 1, 0.1),
            (w, -d + 0.6, 1, -0.25),
            (w - 0.6, -d, 0.25, -1),
            (w - 1.6, -d, -0.6, -0.8),
            (w - 2, -d + 0.8, -1, 0),
        ):
            row = ring(radius, z, slope, nz)
            connect(last, row)
            last = row
        fan(vertex(0, 0, -d + 0.8, 0, 0, -1, 1), ring(w - 2, -d + 0.8, 0, -1, 1))

        # Safety pin, spring coil and clasp, swept circular cross-sections.
        def wire(start, end, radius):
            rows = []
            for x in (start, end):
                rows.append([vertex(x, radius * y, -d - 1.2 + radius * z, 0, y, z) for y, z in circle[::7]])
            connect(*rows)
            for side, x in enumerate((start, end)):
                fan(vertex(x, 0, -d - 1.2, 2 * side - 1, 0, 0), rows[side])

        wire(-18, 18, 0.52)
        wire(-20, -16.5, 2.4)
        wire(16, 17, 2.2)
        wire(17.4, 18.4, 2.2)
        wire(18.8, 19.8, 2.2)
    return data.tobytes()
