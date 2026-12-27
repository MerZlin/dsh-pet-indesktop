# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QElapsedTimer, QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .theme import C, MONO_FONT, icon
from ...token_scale import compact_tokens

ROOT = Path(__file__).resolve().parent
AVATAR_DIR = ROOT / "assets" / "avatar"
WHALE_PNG = ROOT / "assets" / "brand" / "ds_whale.png"

_RING_COLORS = {
    "idle": "#CFD9EE",
    "thinking": "#7CC4F2",
    "working": C["accent"],
    "done": C["ok"],
    "failed": C["danger"],
    "fish": C["accent"],
    "waiting": "#C58A2B",
}

_PIX_CACHE: dict[str, QPixmap] = {}
_WHALE_CACHE: dict[tuple[int, str], QPixmap] = {}
_DRAW_PIX_CACHE: dict[tuple[int, int, int], QPixmap] = {}
AVATAR_FADE_MS = 160


def load_state_pixmap(state: str, full_body: bool = False) -> QPixmap:
    key = f"{state}-{'full' if full_body else 'bust'}"
    if key not in _PIX_CACHE:
        p = QPixmap(str(AVATAR_DIR / f"{key}.png"))
        if p.isNull():
            p = QPixmap(str(AVATAR_DIR / "idle-full.png" if full_body else "idle-bust.png"))
        _PIX_CACHE[key] = p
    return _PIX_CACHE[key]


def whale_pixmap(size: int, color: str = C["accent"]) -> QPixmap:
    key = (size, color)
    if key not in _WHALE_CACHE:
        base = QPixmap(str(WHALE_PNG))
        out = QPixmap(size * 2, size * 2)
        out.fill(Qt.GlobalColor.transparent)
        out.setDevicePixelRatio(2.0)
        p = QPainter(out)
        p.drawPixmap(QRectF(0, 0, size, size), base, QRectF(base.rect()))
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        p.fillRect(QRectF(0, 0, size, size), QColor(color))
        p.end()
        _WHALE_CACHE[key] = out
    return QPixmap(_WHALE_CACHE[key])


class WhaleAvatar(QWidget):
    def __init__(
        self,
        state: str = "idle",
        size: int = 32,
        full_body: bool = False,
        brand_gold: bool = False,
        reduced_motion: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self._size = size
        self._full = full_body
        self._state = state
        self._pix = load_state_pixmap(state, full_body)
        self._old_pix: QPixmap | None = None
        self._blend = 1.0
        self._reduced = reduced_motion
        self.brand_gold = brand_gold
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._step_fade)
        self._fade_clock = QElapsedTimer()

    def state(self) -> str:
        return self._state

    def has_pixmap(self) -> bool:
        return not self._pix.isNull()

    def set_reduced_motion(self, value: bool):
        self._reduced = value
        if value and self._timer.isActive():
            self._timer.stop()
            self._blend = 1.0
            self._old_pix = None
            self.update()

    def set_state(self, state: str):
        if state == self._state:
            return
        self._old_pix = self._pix
        self._state = state
        self._pix = load_state_pixmap(state, self._full)
        self._timer.stop()
        if self._reduced or self._old_pix is None:
            self._blend = 1.0
            self._old_pix = None
        else:
            self._blend = 0.0
            self._fade_clock.start()
            self._timer.start()
        self.update()

    def _step_fade(self):
        if not self._fade_clock.isValid():
            self._fade_clock.start()
        t = min(1.0, self._fade_clock.elapsed() / float(AVATAR_FADE_MS))
        self._blend = 1.0 - (1.0 - t) ** 3
        if t >= 1.0:
            self._blend = 1.0
            self._timer.stop()
            self._old_pix = None
            self._fade_clock.invalidate()
        self.update()

    def _draw_pix(self, p: QPainter, pix: QPixmap, box: QRectF, opacity: float):
        if pix.isNull() or opacity <= 0:
            return
        key = (int(pix.cacheKey()), int(round(box.width() * 2)), int(round(box.height() * 2)))
        scaled = _DRAW_PIX_CACHE.get(key)
        if scaled is None:
            scaled = pix.scaled(
                key[1], key[2],
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            scaled.setDevicePixelRatio(2.0)
            if len(_DRAW_PIX_CACHE) > 96:
                _DRAW_PIX_CACHE.clear()
            _DRAW_PIX_CACHE[key] = scaled
        p.save()
        p.setOpacity(opacity)
        x = box.left() + (box.width() - scaled.width() / 2.0) / 2.0
        y = box.top() + (box.height() - scaled.height() / 2.0) / 2.0
        p.drawPixmap(QPointF(x, y), scaled)
        p.restore()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        s = float(self._size)
        pad = 2.0 if self.brand_gold else 1.0
        box = QRectF(pad, pad, s - 2 * pad, s - 2 * pad)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#F2F5FC"))
        p.drawEllipse(box)
        clip = QPainterPath()
        clip.addEllipse(box)
        p.save()
        p.setClipPath(clip)
        if self._old_pix is not None and self._blend < 1.0:
            self._draw_pix(p, self._old_pix, box, 1.0 - self._blend)
        self._draw_pix(p, self._pix, box, self._blend)
        p.restore()
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(_RING_COLORS.get(self._state, "#CFD9EE")), 1.0))
        p.drawEllipse(box)
        if self.brand_gold:
            gx, gy = s - 4.0, s - 4.0
            p.setPen(QPen(QColor("#FFFFFF"), 1.4))
            p.setBrush(QColor("#C9A24B"))
            p.drawEllipse(QPointF_local(gx, gy), 3.0, 3.0)
        p.end()


def QPointF_local(x, y):
    from PySide6.QtCore import QPointF

    return QPointF(x, y)


# ---------------------------------------------------------------- context ring (五态与两笔账)

STATE_MEASURED = "measured"
STATE_ESTIMATED = "estimated"
STATE_NO_DATA = "no_data"
STATE_WINDOW_PENDING = "window_pending"
STATE_OVERFLOW = "overflow"


@dataclass(frozen=True)
class ContextSnapshot:
    window: int | None = None
    system: int | None = None
    tools: int | None = None
    history: int | None = None
    tail: int | None = None
    estimated: bool = False
    remaining: int | None = None
    cumulative_tokens: int = 0

    def segments(self) -> list[int | None]:
        return [self.system, self.tools, self.history, self.tail]

    def known_used(self) -> int:
        return sum(v for v in self.segments() if v is not None)

    def has_missing(self) -> bool:
        return any(v is None for v in self.segments())


def context_state(snap: ContextSnapshot | None) -> str:
    if snap is None or (snap.known_used() == 0 and all(v is None for v in snap.segments())):
        return STATE_NO_DATA
    used = snap.known_used()
    if not snap.window:
        return STATE_WINDOW_PENDING
    if used > snap.window:
        return STATE_OVERFLOW
    return STATE_ESTIMATED if (snap.estimated or snap.has_missing()) else STATE_MEASURED


def context_fraction(snap: ContextSnapshot | None) -> float | None:
    st = context_state(snap)
    if st in (STATE_NO_DATA, STATE_WINDOW_PENDING) or snap is None or not snap.window:
        return None
    if st == STATE_OVERFLOW:
        return 1.0
    return snap.known_used() / snap.window


class _CompBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(7)
        self._parts: list[tuple[float, str]] = []

    def set_parts(self, parts):
        self._parts = parts
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        total = sum(max(0.0, v) for v, _ in self._parts) or 1.0
        x = 0.0
        avail = self.width() - 4.0 * max(0, len(self._parts) - 1)
        for val, col in self._parts:
            w = max(1.5, avail * max(0.0, val) / total) if val > 0 else 0.0
            if w > 0:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(col))
                p.drawRoundedRect(QRectF(x, 0, w, 7), 2, 2)
            x += w + 4.0
        p.end()


class WhaleContextButton(QPushButton):
    compactRequested = Signal()

    COLORS = ("#3F62D8", "#7CC4F2", "#247D63", "#94A3B8")

    def __init__(self, snapshot: ContextSnapshot | None = None, parent=None):
        super().__init__(parent)
        self.setObjectName("contextRingBtn")
        self.setStyleSheet(
            "QPushButton#contextRingBtn { background: transparent; border: 1px solid transparent; border-radius: 7px; padding: 0px; text-align: left; }"
            "QPushButton#contextRingBtn:hover { background: #F2F5FB; border-color: #DDE4F2; }"
        )
        self.setFixedSize(114, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._snap = snapshot or ContextSnapshot()
        self._display_frac = context_fraction(self._snap) or 0.0
        self._frac_from = self._display_frac
        self._tween_t = 1.0
        self._reduced = False
        self._plan_mode = False
        self._compact_enabled = True
        self.compact_btn: QPushButton | None = None
        self._popover: QFrame | None = None
        self._tween_timer = QTimer(self)
        self._tween_timer.setInterval(16)
        self._tween_timer.timeout.connect(self._tween_step)
        self.clicked.connect(self.open_popup)
        self._sync_visibility_tooltip()

    def snapshot(self) -> ContextSnapshot:
        return self._snap

    def set_reduced_motion(self, value: bool):
        self._reduced = value
        if value:
            self._tween_timer.stop()
            self._display_frac = context_fraction(self._snap) or 0.0
            self.update()

    def set_plan_mode(self, value: bool):
        self._plan_mode = value
        self.update()

    def set_compact_enabled(self, enabled: bool):
        self._compact_enabled = bool(enabled)
        if self.compact_btn is not None:
            self.compact_btn.setEnabled(self._compact_enabled)
            self.compact_btn.setToolTip("压缩当前会话上下文（/compact）" if enabled else "当前任务运行中，结束或停止后才能压缩上下文")

    def set_snapshot(self, snap: ContextSnapshot | None, animate: bool = True):
        self._snap = snap or ContextSnapshot(None, None, None, None, None)
        self._sync_visibility_tooltip()
        target = context_fraction(self._snap)
        if target is None or self._reduced or not animate:
            self._tween_timer.stop()
            self._display_frac = target or 0.0
        else:
            self._frac_from = self._display_frac
            self._tween_t = 0.0
            self._tween_timer.start()
        self.update()

    def _sync_visibility_tooltip(self):
        st = context_state(self._snap)
        if st == STATE_NO_DATA:
            self.hide()
        else:
            self.setVisible(True)
            f = context_fraction(self._snap)
            if st == STATE_WINDOW_PENDING or f is None:
                tip = "上下文：模型窗口尚未回报"
            else:
                pct = round(self._snap.known_used() / self._snap.window * 100)
                prefix = "至少 " if self._snap.has_missing() else ""
                extra = "（估算）" if st == STATE_ESTIMATED else ""
                tip = f"上下文窗口占用 {prefix}{pct}%{extra}"
            self.setToolTip(tip)

    def _tween_step(self):
        self._tween_t = min(1.0, self._tween_t + 0.085)
        ease = 1.0 - (1.0 - self._tween_t) ** 3
        target = context_fraction(self._snap) or 0.0
        self._display_frac = self._frac_from + (target - self._frac_from) * ease
        self.update()
        if self._tween_t >= 1.0:
            self._tween_timer.stop()

    def paintEvent(self, event):
        super().paintEvent(event)
        st = context_state(self._snap)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(4.0, 5.0, 18.0, 18.0)
        dash = st in (STATE_ESTIMATED, STATE_WINDOW_PENDING)
        pen_track = QPen(QColor(C["line2"]), 2.2)
        if dash:
            pen_track.setStyle(Qt.PenStyle.DashLine)
        p.setPen(pen_track)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect)
        frac = self._display_frac if st != STATE_OVERFLOW else 1.0
        if st in (STATE_MEASURED, STATE_ESTIMATED, STATE_OVERFLOW) and frac > 0.003:
            arc_col = C["accent"] if st in (STATE_MEASURED, STATE_OVERFLOW) else "#5B687E"
            pen = QPen(QColor(arc_col), 2.4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            span_f = min(1.0, frac)
            p.drawArc(rect, 90 * 16, -int(span_f * 360 * 16))
            import math

            ang = math.radians(90 - span_f * 360)
            ex = rect.center().x() + (rect.width() / 2) * math.cos(ang)
            ey = rect.center().y() - (rect.height() / 2) * math.sin(ang)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#FFFFFF"))
            p.drawEllipse(QPointF(ex, ey), 1.6, 1.6)
        if st == STATE_OVERFLOW:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#B7791F"))
            p.drawEllipse(QPointF_local(13.0, 6.0), 2.6, 2.6)

        f_label = QFont("Microsoft YaHei UI")
        f_label.setPixelSize(11.5)
        p.setFont(f_label)
        p.setPen(QColor("#475569"))
        p.drawText(28, 19, "上下文")
        x2 = 28 + QFontMetrics(f_label).horizontalAdvance("上下文") + 3
        f_num = QFont(MONO_FONT)
        f_num.setPixelSize(11.5)
        f_num.setWeight(QFont.Weight.DemiBold)
        p.setFont(f_num)
        if st == STATE_WINDOW_PENDING or self._snap.window is None:
            txt = "待定"
        else:
            pct = round(self._snap.known_used() / self._snap.window * 100)
            txt = f"{pct}%" if not self._plan_mode else f"{pct}%·计"
        p.setPen(QColor("#B7791F" if st == STATE_OVERFLOW else "#1F2A46"))
        p.drawText(x2, 19, txt)
        p.end()

    def close_popover(self):
        if self._popover is not None:
            self._popover.hide()

    def is_popover_open(self) -> bool:
        return self._popover is not None and self._popover.isVisible()

    def open_popup(self):
        if self.is_popover_open():
            self.close_popover()
            return
        if self._popover is None:
            self._build_popover()
        self._fill_popover()
        host = self.window().body_host
        self._popover.setParent(host)
        self._popover.adjustSize()
        bw, bh = self._popover.width(), self._popover.height()
        pos_btn = self.mapTo(host, QPoint(0, 0))
        pos_comp = self.window().composer.mapTo(host, QPoint(0, 0))
        x = max(12, min(host.width() - bw - 12, pos_btn.x() - 88))
        y = composer_y(pos_comp) - bh - 8
        self._popover.setGeometry(x, max(8, y), bw, bh)
        self._popover.raise_()
        self._popover.show()

    def _build_popover(self):
        pop = QFrame(self.window().body_host)
        pop.setObjectName("contextRingSheet")
        pop.setFixedWidth(316)
        pop.setStyleSheet(
            f"QFrame#contextRingSheet {{ background: #FFFFFF; border: 1px solid {C['line2']}; border-radius: 12px; }}"
            "QLabel { background: transparent; border: none; }"
        )
        lay = QVBoxLayout(pop)
        lay.setContentsMargins(16, 13, 16, 12)
        lay.setSpacing(7)
        self._sheet_title = QLabel()
        self._sheet_title.setStyleSheet(f"font-weight: 600; font-size: 13px; color: {C['ink']}; background: transparent;")
        lay.addWidget(self._sheet_title)
        mid = QHBoxLayout()
        self._sheet_pct = QLabel()
        self._sheet_pct.setStyleSheet(f"font-family: 'Cascadia Mono'; font-size: 22px; font-weight: 600; color: {C['ink']}; background: transparent;")
        self._sheet_used = QLabel()
        self._sheet_used.setStyleSheet(f"font-family: 'Cascadia Mono'; font-size: 12px; color: {C['muted']}; background: transparent;")
        mid.addWidget(self._sheet_pct)
        mid.addStretch(1)
        mid.addWidget(self._sheet_used)
        lay.addLayout(mid)
        self._sheet_bar = _CompBar()
        lay.addWidget(self._sheet_bar)
        self._rows_lay = QVBoxLayout()
        self._rows_lay.setSpacing(3)
        lay.addLayout(self._rows_lay)
        self._sheet_foot = QLabel()
        self._sheet_foot.setWordWrap(True)
        self._sheet_foot.setStyleSheet(f"font-size: 12px; color: {C['muted']}; line-height: 1.45; background: transparent;")
        lay.addWidget(self._sheet_foot)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        btns.addStretch(1)
        close_b = QPushButton("关闭")
        close_b.setObjectName("outlineBtn")
        close_b.setFixedHeight(28)
        close_b.clicked.connect(self.close_popover)
        compact_b = QPushButton("压缩上下文 (/compact)")
        compact_b.setObjectName("primarySmall")
        compact_b.setFixedHeight(28)
        compact_b.setEnabled(self._compact_enabled)
        compact_b.clicked.connect(lambda: (self.close_popover(), self.compactRequested.emit()) if self._compact_enabled else None)
        self.compact_btn = compact_b
        btns.addWidget(close_b)
        btns.addWidget(compact_b)
        lay.addLayout(btns)
        pop.hide()
        self._popover = pop

    def _fill_popover(self):
        s = self._snap
        st = context_state(s)
        state_label = {
            STATE_MEASURED: "实测",
            STATE_ESTIMATED: "估算",
            STATE_WINDOW_PENDING: "窗口待补全",
            STATE_OVERFLOW: "已超窗",
            STATE_NO_DATA: "无读数",
        }[st]
        self._sheet_title.setText(f"上下文窗口  ·  {state_label}")
        while self._rows_lay.count():
            it = self._rows_lay.takeAt(0)
            sub = it.layout()
            if sub is not None:
                while sub.count():
                    w = sub.takeAt(0).widget()
                    if w is not None:
                        w.hide()
                        w.deleteLater()
        names = ("系统", "工具", "历史", "动态尾")
        vals = s.segments()
        known = s.known_used()
        win = s.window
        bar_parts = []
        for val, col in zip(vals, self.COLORS):
            bar_parts.append((float(val or 0), col))
        if win and known < win:
            bar_parts.append((float(win - known), "#EDF1F7"))
        self._sheet_bar.set_parts(bar_parts)

        for name, val, col in zip(names, vals, self.COLORS):
            row = QHBoxLayout()
            dot = QFrame()
            dot.setFixedSize(8, 8)
            dot.setStyleSheet(f"background: {col}; border-radius: 2px;")
            lab = QLabel(f"{name}    {compact_tokens(val) if val is not None else '未回报'}")
            lab.setStyleSheet(f"font-size: 12px; color: {C['ink2']}; background: transparent;")
            row.addWidget(dot)
            row.addWidget(lab)
            row.addStretch(1)
            self._rows_lay.addLayout(row)

        if st in (STATE_MEASURED, STATE_ESTIMATED, STATE_OVERFLOW) and win:
            pct = round(known / win * 100)
            prefix = "至少 " if s.has_missing() else ""
            self._sheet_pct.setText(f"{prefix}{pct}%")
            self._sheet_used.setText(f"{compact_tokens(known)} / {compact_tokens(win)}")
            remain_txt = compact_tokens(s.remaining) if s.remaining is not None else "未知"
        else:
            self._sheet_pct.setText("—" if st == STATE_WINDOW_PENDING else "")
            self._sheet_used.setText(f"窗口：{compact_tokens(win) if win else '未知'}")
            remain_txt = compact_tokens(s.remaining) if s.remaining is not None else "未知"

        remain_line = f"剩余约 {remain_txt} · 不含预留输出" if s.remaining is not None else "剩余窗口未知 · 不含预留输出"
        lines = [remain_line]
        if s.cumulative_tokens:
            lines.append(f"累计消耗 {compact_tokens(s.cumulative_tokens)} tokens（单独记账）")
        lines.append("拆项含估算或未回报分项，按当前已知下限计" if (s.estimated or s.has_missing()) else "四段构成来自本轮真实装配用量")
        self._sheet_foot.setText("\n".join(lines))
        self.set_compact_enabled(self._compact_enabled)
        self._popover.adjustSize()


def composer_y(point: QPoint) -> int:
    return point.y()


class ApprovalDock(QFrame):
    decided = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("approvalDock")
        self._decision: str | None = None
        self._request_id = ""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(8)

        self.pending = QWidget()
        p = QVBoxLayout(self.pending)
        p.setContentsMargins(0, 0, 0, 0)
        p.setSpacing(7)
        kicker = QHBoxLayout()
        ic = QLabel()
        ic.setPixmap(icon("shield", "#7A5B22", 14).pixmap(14, 14))
        kicker.addWidget(ic)
        self._default_kicker = "需要授权"
        self._default_title = ""
        self._default_action = ""
        self._default_target = ""
        self._default_diff = ""
        self._default_scope = "本次会话 30 分钟内，同一个工具同一版本对同一目标免询问"

        kl = QLabel(self._default_kicker)
        kl.setStyleSheet(f"color: {C['warn_text']}; font-size: 12px; font-weight: 600; background: transparent;")
        kicker.addWidget(kl)
        self.kicker_lab = kl
        kicker.addStretch(1)
        esc_hint = QLabel("Esc 拒绝")
        esc_hint.setStyleSheet(f"color: {C['muted']}; font-size: 12px; background: transparent;")
        kicker.addWidget(esc_hint)
        p.addLayout(kicker)

        self.risk_banner = QFrame(self.pending)
        self.risk_banner.setObjectName("approvalRiskBanner")
        rb_lay = QHBoxLayout(self.risk_banner)
        rb_lay.setContentsMargins(10, 6, 10, 6)
        rb_lay.setSpacing(6)
        self.risk_label = QLabel("", self.risk_banner)
        self.risk_label.setWordWrap(True)
        rb_lay.addWidget(self.risk_label, 1)
        self.risk_banner.hide()
        p.addWidget(self.risk_banner)

        q = QLabel(self._default_title)
        q.setStyleSheet(f"font-size: 15px; font-weight: 600; color: {C['ink']}; background: transparent;")
        self.title_lab = q
        p.addWidget(q)

        preview = QFrame()
        preview.setObjectName("approvalPreview")
        pv = QVBoxLayout(preview)
        pv.setContentsMargins(10, 7, 10, 8)
        pv.setSpacing(2)
        l1 = QLabel(self._default_action)
        l1.setStyleSheet(f"font-family: '{MONO_FONT}', Consolas, monospace; font-weight: 500; font-size: 12px; color: {C['ink']}; background: transparent;")
        l1.setWordWrap(True)
        l2 = QLabel(self._default_target)
        l2.setStyleSheet(f"font-size: 12px; color: {C['muted']}; background: transparent;")
        l2.setWordWrap(True)
        self.action_lab = l1
        self.target_lab = l2
        pv.addWidget(l1)
        pv.addWidget(l2)
        p.addWidget(preview)

        self.diff_box = QLabel(self._default_diff)
        self.diff_box.setObjectName("monoOut")
        self.diff_box.setStyleSheet(f"background: {C['sink']}; border: 1px solid {C['line']}; border-radius: 8px; padding: 8px; font-size: 12px; color: {C['ink']};")
        self.diff_box.setWordWrap(True)
        self.diff_box.setVisible(False)
        p.addWidget(self.diff_box)

        scope_row = QHBoxLayout()
        scope = QLabel(self._default_scope)
        scope.setObjectName("scopeHint")
        scope.setProperty("mutedText", True)
        scope.setStyleSheet(f"color: {C['muted']}; font-size: 12px; background: transparent;")
        scope.setWordWrap(True)
        self.scope_lab = scope
        scope_row.addWidget(scope, 1)
        self.diff_btn = QPushButton("查看原文")
        self.diff_btn.setObjectName("ghostAction")
        self.diff_btn.clicked.connect(self.toggle_diff)
        scope_row.addWidget(self.diff_btn)
        p.addLayout(scope_row)

        acts = QHBoxLayout()
        acts.setSpacing(8)
        acts.addStretch(1)
        self.deny_btn = QPushButton("不允许")
        self.deny_btn.setObjectName("outlineBtn")
        self.deny_btn.setAutoDefault(False)
        self.deny_btn.clicked.connect(lambda: self.choose("deny"))
        self.once_btn = QPushButton("只允许这一次")
        self.once_btn.setObjectName("outlineBtn")
        self.once_btn.clicked.connect(lambda: self.choose("once"))
        self.once_btn.hide()
        self.remember_btn = QPushButton("允许并记住 30 分钟")
        self.remember_btn.setObjectName("primarySmall")
        self.remember_btn.setToolTip("本次会话 30 分钟内，同一个工具同一版本对同一目标免询问")
        self.remember_btn.clicked.connect(lambda: self.choose("remember"))
        self._last_choice_key = ""
        for b in (self.deny_btn, self.once_btn, self.remember_btn):
            b.setFixedHeight(38)
            b.setAutoDefault(False)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            acts.addWidget(b)
        self._button_labels = tuple(b.text() for b in (self.deny_btn, self.once_btn, self.remember_btn))
        p.addLayout(acts)
        lay.addWidget(self.pending)

        self.receipt = QWidget()
        r = QHBoxLayout(self.receipt)
        r.setContentsMargins(0, 0, 0, 0)
        r.setSpacing(8)
        from .theme import StatusGlyph

        self.receipt_glyph = StatusGlyph("done", 16)
        r.addWidget(self.receipt_glyph)
        self.receipt_lab = QLabel()
        self.receipt_lab.setStyleSheet(f"font-size: 13px; color: {C['ink']}; font-weight: 500; background: transparent;")
        r.addWidget(self.receipt_lab, 1)
        self.receipt.setVisible(False)
        lay.addWidget(self.receipt)
        self.setVisible(False)

    def has_pending(self) -> bool:
        return self.isVisible() and self._decision is None

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            buttons = [b for b in (self.deny_btn, self.once_btn, self.remember_btn)
                       if b.isVisibleTo(self.pending) and b.isEnabled()]
            fw = self.focusWidget() or self.window().focusWidget()
            if fw in buttons and buttons:
                idx = buttons.index(fw)
                step = -1 if key == Qt.Key.Key_Left else 1
                target = buttons[(idx + step) % len(buttons)]
                target.setFocus(Qt.FocusReason.TabFocusReason)
                event.accept()
                return
        super().keyPressEvent(event)

    def toggle_diff(self):
        self.diff_box.setVisible(not self.diff_box.isVisible())
        self.diff_btn.setText("收起原文" if self.diff_box.isVisible() else "查看原文")

    def present(self, *, request_id: str = "", kicker: str | None = None, title: str,
                action_desc: str = "", target_desc: str = "",
                diff_text: str = "", scope_text: str | None = None,
                risk_text: str | None = None, can_remember: bool = True):
        self._decision = None
        self._last_choice_key = ""
        self._restore_button_labels()
        self._request_id = str(request_id or "")
        self.kicker_lab.setText(kicker or self._default_kicker)
        self.title_lab.setText(str(title or ""))
        self.action_lab.setText(str(action_desc or ""))
        self.target_lab.setText(str(target_desc or ""))
        self.action_lab.setVisible(bool(action_desc))
        self.target_lab.setVisible(bool(target_desc))
        self.diff_box.setText(str(diff_text or ""))
        self.diff_btn.setVisible(bool(diff_text))
        self.diff_box.setVisible(False)
        self.diff_btn.setText("查看原文")
        self.scope_lab.setText(scope_text or self._default_scope)
        self.risk_label.setText(risk_text or "")
        self.risk_banner.setVisible(bool(risk_text))
        self.deny_btn.setEnabled(True)
        self.once_btn.setEnabled(True)
        self.remember_btn.setEnabled(True)
        self.remember_btn.setToolTip(
            "本次会话 30 分钟内，同一个工具同一版本对同一目标免询问"
            if can_remember else "同一工具及版本对同一目标免询问（以引擎授权账本为准）"
        )
        self.pending.setVisible(True)
        self.receipt.setVisible(False)
        self.setVisible(True)
        if self.window() is not None:
            self.window().activateWindow()
        self.deny_btn.setFocus(Qt.FocusReason.TabFocusReason)

    def _restore_button_labels(self):
        for b, text in zip((self.deny_btn, self.once_btn, self.remember_btn), self._button_labels):
            b.setText(text)

    def show_submitting(self):
        self.deny_btn.setEnabled(False)
        self.once_btn.setEnabled(False)
        self.remember_btn.setEnabled(False)
        target = {
            "deny": self.deny_btn,
            "once": self.once_btn,
            "remember": self.remember_btn,
        }.get(self._last_choice_key, self.remember_btn)
        target.setText("提交中…")

    def mark_failed(self, text: str):
        self.deny_btn.setEnabled(True)
        self.once_btn.setEnabled(True)
        self.remember_btn.setEnabled(True)
        self._restore_button_labels()
        self._decision = None
        self.scope_lab.setText(str(text or "提交未生效，请重试"))
        self.pending.setVisible(True)
        self.receipt.setVisible(False)
        self.setVisible(True)

    def reset(self):
        self._decision = None
        self._last_choice_key = ""
        self._request_id = ""
        self.deny_btn.setEnabled(True)
        self.once_btn.setEnabled(True)
        self.remember_btn.setEnabled(True)
        self._restore_button_labels()
        self.hide()
        self.pending.hide()
        self.receipt.hide()

    def choose(self, key: str):
        if self._decision is not None:
            return
        self._decision = key
        self._last_choice_key = str(key or "")
        self.decided.emit(key)

    def show_receipt(self, text: str, allowed: bool):
        if self._decision is None:
            self._decision = "resolved"
        self.pending.setVisible(False)
        self.receipt_lab.setText(text)
        self.receipt_glyph.set_state("done" if allowed else "queued")
        self.receipt.setVisible(True)
        self.setVisible(True)
