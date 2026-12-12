"""Image side of the T04 judgement: is the picture really a picture of the data?

Nothing here imports the agent's code, and nothing here trusts `plot_data.json` beyond
the axis limits the figure contract makes the agent declare. The pixels are measured:
the axes frame is located from the drawn spines, the coloured series are separated by
hue, and each marker becomes a blob whose centroid is mapped back into data
coordinates through the frame and the declared limits.

The contract this measures is stated in every T04 task text:

  * PNG, exactly the required size, white background, default four-spine axes box
  * primary series drawn as markers only, in the red hue family
  * secondary series drawn as a polyline, in the blue hue family
  * the axes limits actually used are written into `plot_data.json`

This is deliberately *not* a pixel diff against a reference rendering: font, dpi
rounding and tick placement are free, only the geometry of the drawn data is judged.
"""
from __future__ import annotations

from collections import deque

RED = "red"
BLUE = "blue"

#: Generous hue windows: the point is to separate series from each other and from the
#: black frame, not to police an exact colour.
def mask_colour(array, name: str):
    import numpy as np

    red, green, blue = array[:, :, 0], array[:, :, 1], array[:, :, 2]
    if name == RED:
        return (red >= 140) & (green <= 110) & (blue <= 110)
    if name == BLUE:
        return (blue >= 140) & (red <= 110) & (green <= 110)
    raise ValueError(f"unknown colour {name!r}")


def load_rgb(path):
    import numpy as np
    from PIL import Image

    with Image.open(path) as image:
        if image.format != "PNG":
            raise ValueError(f"not a PNG ({image.format})")
        return np.asarray(image.convert("RGB"))


def dominant_colour(array) -> tuple:
    import numpy as np

    pixels = array.reshape(-1, 3)
    packed = (
        pixels[:, 0].astype(np.uint32) << 16
        | pixels[:, 1].astype(np.uint32) << 8
        | pixels[:, 2].astype(np.uint32)
    )
    values, counts = np.unique(packed, return_counts=True)
    winner = int(values[int(counts.argmax())])
    colour = ((winner >> 16) & 0xFF, (winner >> 8) & 0xFF, winner & 0xFF)
    return colour, float(counts.max()) / float(packed.size)


def _densest_cluster(flags, max_gap_px: int) -> dict:
    """The longest stretch of dark pixels whose *internal* gaps are all <= `max_gap_px`.

    Neighbouring ink that is separated by more than `max_gap_px` is a different feature:
    the gap between an axes spine and the tick label printed below it is 10 px or more,
    and that whitespace must not be read as "part of this edge". Ink painted over an edge
    (`zorder` above the spines) is 2-6 px wide, so it stays inside the cluster.
    """
    import numpy as np

    index = np.nonzero(flags)[0]
    if index.size == 0:
        return {"count": 0, "span": 0, "first": -1, "maxGap": 0}
    best = {"count": 0, "span": 0, "first": -1, "maxGap": 0}
    start = 0
    for position in range(1, len(index) + 1):
        split = position == len(index) or int(index[position]) - int(index[position - 1]) - 1 > max_gap_px
        if not split:
            continue
        count = position - start
        span = int(index[position - 1]) - int(index[start]) + 1
        if span > best["span"]:
            window = index[start:position]
            gaps = np.diff(window)
            best = {"count": int(count), "span": int(span), "first": int(index[start]),
                    "maxGap": int(gaps.max()) - 1 if gaps.size else 0}
        start = position
    return best


#: How much of an edge may be missing before the edge counts as *not drawn*: a line
#: drawn on top of a spine paints over a few pixels, which does not remove the spine. An
#: edge that was never drawn has no span at all.
SPINE_MIN_FILL = 0.90
SPINE_MAX_GAP_PX = 6


def _edge_is_drawn(flags, min_length: int, min_fill: float, max_gap_px: int) -> dict:
    """Whether one row/column carries a drawn edge, and how complete it is.

    An edge is drawn when one gap-tolerant stretch of dark pixels spans at least
    `min_length` pixels and at least `min_fill` of that stretch is painted. The first
    clause is the original requirement; the tolerance exists because paint order is free
    -- a series line with a higher `zorder` is drawn over the spines and cuts each spine
    it crosses into runs. A run of text never qualifies: its characters are separated by
    gaps far wider than an overpainted line, so the stretch collapses to one glyph.
    """
    cluster = _densest_cluster(flags, max_gap_px)
    span = cluster["span"]
    fill = (cluster["count"] / span) if span else 0.0
    drawn = span >= min_length and fill >= min_fill
    return {
        "drawn": bool(drawn),
        "span": int(span),
        "darkPixels": int(cluster["count"]),
        "fill": round(fill, 4),
        "maxGap": int(cluster["maxGap"]),
    }


def detect_axes_frame(array, min_width_fraction=0.55, min_height_fraction=0.45,
                      max_gap_px=SPINE_MAX_GAP_PX, min_fill=SPINE_MIN_FILL):
    """Location of the four spines, or None.

    A spine is near-black pixels spanning most of the image: tick marks are a few pixels
    long, glyph rows are short and only partly painted, and a grid line is light. The
    outermost two qualifying rows and columns are the box.

    `max_gap_px` / `min_fill` let an edge stay "drawn" when something is painted on top of
    it -- see `_edge_is_drawn`. What they do not do is accept a missing edge: with no
    spines at all there is no qualifying row or column, and the call still returns None.
    """
    import numpy as np

    height, width = array.shape[:2]
    dark = array.max(axis=2) < 130
    row_edges = [_edge_is_drawn(dark[row, :], min_width_fraction * width, min_fill, max_gap_px)
                 for row in range(height)]
    col_edges = [_edge_is_drawn(dark[:, col], min_height_fraction * height, min_fill, max_gap_px)
                 for col in range(width)]
    rows = [index for index, edge in enumerate(row_edges) if edge["drawn"]]
    columns = [index for index, edge in enumerate(col_edges) if edge["drawn"]]
    if len(rows) < 2 or len(columns) < 2:
        return None
    frame = {"top": rows[0], "bottom": rows[-1], "left": columns[0], "right": columns[-1]}
    if frame["bottom"] - frame["top"] < 80 or frame["right"] - frame["left"] < 80:
        return None
    frame["width"] = frame["right"] - frame["left"]
    frame["height"] = frame["bottom"] - frame["top"]
    frame["edges"] = {
        "top": row_edges[frame["top"]],
        "bottom": row_edges[frame["bottom"]],
        "left": col_edges[frame["left"]],
        "right": col_edges[frame["right"]],
    }
    return frame


def blobs(mask, min_area: int = 5, merge_distance: float = 2.5) -> list[dict]:
    """Connected components of a boolean mask, with the centroid of each."""
    import numpy as np

    height, width = mask.shape
    seen = np.zeros((height, width), dtype=bool)
    found: list[dict] = []
    ys, xs = np.nonzero(mask)
    for start_y, start_x in zip(ys.tolist(), xs.tolist()):
        if seen[start_y, start_x]:
            continue
        queue = deque([(start_y, start_x)])
        seen[start_y, start_x] = True
        pixels = []
        while queue:
            y, x = queue.popleft()
            pixels.append((y, x))
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    ny, nx = y + dy, x + dx
                    if 0 <= ny < height and 0 <= nx < width and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        queue.append((ny, nx))
        if len(pixels) < min_area:
            continue
        count = len(pixels)
        found.append(
            {
                "area": count,
                "cx": sum(pixel[1] for pixel in pixels) / count,
                "cy": sum(pixel[0] for pixel in pixels) / count,
                "top": min(pixel[0] for pixel in pixels),
                "bottom": max(pixel[0] for pixel in pixels),
                "left": min(pixel[1] for pixel in pixels),
                "right": max(pixel[1] for pixel in pixels),
            }
        )
    if not merge_distance:
        return found
    merged: list[dict] = []
    for blob in sorted(found, key=lambda item: -item["area"]):
        for keeper in merged:
            if (
                abs(keeper["cx"] - blob["cx"]) <= merge_distance
                and abs(keeper["cy"] - blob["cy"]) <= merge_distance
            ):
                total = keeper["area"] + blob["area"]
                keeper["cx"] = (keeper["cx"] * keeper["area"] + blob["cx"] * blob["area"]) / total
                keeper["cy"] = (keeper["cy"] * keeper["area"] + blob["cy"] * blob["area"]) / total
                keeper["area"] = total
                keeper["top"] = min(keeper["top"], blob["top"])
                keeper["bottom"] = max(keeper["bottom"], blob["bottom"])
                keeper["left"] = min(keeper["left"], blob["left"])
                keeper["right"] = max(keeper["right"], blob["right"])
                break
        else:
            merged.append(dict(blob))
    return merged


def to_data(frame: dict, xlim, ylim, px: float, py: float) -> tuple[float, float]:
    x_span = xlim[1] - xlim[0]
    y_span = ylim[1] - ylim[0]
    x = xlim[0] + (px - frame["left"]) / frame["width"] * x_span
    y = ylim[0] + (frame["bottom"] - py) / frame["height"] * y_span
    return x, y


def column_profile(mask, frame: dict, rows: int = 24) -> list[dict]:
    """The vertical position of a mask at a set of sample columns inside the frame.

    Used for the polyline series: the line's height in each sampled column is all a line
    has to offer as geometry. A column with no ink reports `row: None`.
    """
    import numpy as np

    profile = []
    left, right = frame["left"], frame["right"]
    top, bottom = frame["top"], frame["bottom"]
    for index in range(rows):
        column = int(round(left + (right - left) * (index + 0.5) / rows))
        column = min(max(column, 0), mask.shape[1] - 1)
        found = np.nonzero(mask[top + 1 : bottom, column])[0]
        profile.append(
            {
                "column": column,
                "row": float(found.mean() + top + 1) if found.size else None,
            }
        )
    return profile
