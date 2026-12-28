"""交互式小屋大厅画布（15fps 仅在可见且小屋页激活时运转，关闭即停转）。"""

from __future__ import annotations

import math
import random
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from . import catalog as catalog_mod
from . import home_engine
from .frameseq_player import RoomSpritePlayer

FRAME_INTERVAL_MS = 66  # ~15 fps


class TravelRoomCanvas(QWidget):
    """手绘小屋舞台：日夜光影 + 7 点位家具 + 窗台收草 + 坐垫 AI 娘访客 + 动画小肥鱼。"""

    clover_harvested = Signal(int, bool, int)  # slot_idx, is_four_leaf, clovers_gain
    pet_clicked = Signal(str)
    slot_clicked = Signal(str)
    visitor_clicked = Signal(str)
    wall_frame_clicked = Signal()

    def __init__(
        self,
        runtime: Any,
        *,
        slot: int = 0,
        dark: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._slot = int(slot)
        self._dark = bool(dark)
        self._active = False
        self._decorate_mode = False
        self._selected_slot = ""
        self._force_night: bool | None = None
        self._dragging_clover = False
        self._elapsed_s = 0.0
        self._rng = random.Random()

        self._home: dict[str, Any] = {}
        self._is_traveling = False
        self._travel_note = ""
        self._wall_postcard_path: Path | None = None

        self._backdrop_cache: dict[str, QPixmap] = {}
        self._prop_cache: dict[str, QPixmap] = {}
        self._wall_pm_key: str = ""
        self._wall_pm: QPixmap | None = None

        self._particles: list[dict[str, Any]] = []
        self._hit_clovers: list[tuple[int, QRectF]] = []
        self._hit_slots: dict[str, QRectF] = {}
        self._hit_pet = QRectF()
        self._hit_visitor = QRectF()
        self._hit_wall = QRectF()

        self.agent = home_engine.RoomPetAgent()
        fallback = runtime.resolve_resource_image("images/room/visitors/other_fatfish.webp")
        self.sprite_player = RoomSpritePlayer(
            runtime.character_frameseq_root(self._slot),
            fallback_image=fallback,
            rng=self._rng,
        )

        self.setMinimumHeight(250)
        self.setFixedHeight(330)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("小肥鱼的小屋大厅")

        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_INTERVAL_MS)
        self._timer.timeout.connect(self._on_tick)

    # ---------------------------------------------------------------- 生命周期与状态同步

    def is_timer_running(self) -> bool:
        try:
            return bool(self._timer.isActive())
        except RuntimeError:
            return False

    def set_slot(self, slot: int) -> None:
        resolved = int(slot)
        if resolved != self._slot:
            self._slot = resolved
            fallback = self.runtime.resolve_resource_image(
                "images/room/visitors/other_fatfish.webp"
            )
            self.sprite_player.clear_cache()
            self.sprite_player = RoomSpritePlayer(
                self.runtime.character_frameseq_root(self._slot),
                fallback_image=fallback,
                rng=self._rng,
            )

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        if self._active and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            if self._timer.isActive():
                self._timer.stop()

    def set_decorate_mode(self, enabled: bool, selected_slot: str = "") -> None:
        self._decorate_mode = bool(enabled)
        if selected_slot:
            self._selected_slot = selected_slot
        elif not enabled:
            self._selected_slot = ""
        self.update()

    def set_selected_slot(self, slot_id: str) -> None:
        self._selected_slot = str(slot_id or "")
        self.update()

    def set_force_night(self, force_night: bool | None) -> None:
        self._force_night = force_night
        self.update()

    def nudge_pet_to_slot(self, slot_id: str) -> None:
        placed = dict(self._home.get("placed_furniture") or {})
        if self.agent.direct_to_slot(
            slot_id, placed, self.runtime.catalog(), rng=self._rng
        ):
            self.sprite_player.select_by_keywords(
                self.agent.anim_keywords,
                fallback_category=self.agent.anim_category,
            )
            self.update()

    def sync_state(
        self,
        home: dict[str, Any],
        *,
        is_traveling: bool,
        travel_note: str = "",
        wall_postcard_path: Path | None = None,
    ) -> None:
        self._home = dict(home)
        self._is_traveling = bool(is_traveling)
        self._travel_note = str(travel_note or "")
        self._wall_postcard_path = wall_postcard_path
        if self._is_traveling:
            self.agent.state = "away"
        elif self.agent.state == "away":
            self.agent.state = "idle"
            self.agent.state_remaining_s = 1.2
        self.update()

    def shutdown(self) -> None:
        self._active = False
        self._timer.stop()
        self.sprite_player.clear_cache()
        self._backdrop_cache.clear()
        self._prop_cache.clear()
        self._wall_pm = None

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._active and not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        w = max(320, self.width())
        target_h = max(250, min(360, int(round(w * 600.0 / 960.0))))
        if abs(self.height() - target_h) > 4:
            self.setFixedHeight(target_h)

    # ---------------------------------------------------------------- 15fps 步进

    def _on_tick(self) -> None:
        dt = FRAME_INTERVAL_MS / 1000.0
        self._elapsed_s += dt
        placed = self._home.get("placed_furniture") or {}
        self.agent.step(
            dt,
            placed,
            self.runtime.catalog(),
            is_traveling=self._is_traveling,
            rng=self._rng,
        )
        if not self._is_traveling:
            self.sprite_player.select_by_keywords(
                self.agent.anim_keywords,
                fallback_category=self.agent.anim_category,
            )
            self.sprite_player.step()

        # 更新飘字粒子
        alive: list[dict[str, Any]] = []
        for p in self._particles:
            p["age"] += dt
            p["y"] -= 26.0 * dt
            if p["age"] < p["ttl"]:
                alive.append(p)
        self._particles = alive
        self.update()

    def _spawn_particle(self, pos: QPointF, text: str, color: QColor) -> None:
        self._particles.append(
            {
                "x": float(pos.x()),
                "y": float(pos.y()),
                "text": text,
                "color": color,
                "age": 0.0,
                "ttl": 1.25,
            }
        )

    # ---------------------------------------------------------------- 资源缓存

    def _is_night(self) -> bool:
        if self._force_night is not None:
            return bool(self._force_night)
        hour = datetime.now().hour
        return hour < 6 or hour >= 19

    def _backdrop_pixmap(self) -> QPixmap | None:
        key = "night" if self._is_night() else "day"
        pm = self._backdrop_cache.get(key)
        if pm is not None:
            return pm
        rel = f"images/room/room_{key}.webp"
        path = self.runtime.resolve_resource_image(rel)
        if path is None:
            return None
        loaded = QPixmap(str(path))
        if not loaded.isNull():
            self._backdrop_cache[key] = loaded
            return loaded
        return None

    def _prop_pixmap(self, rel_path: str) -> QPixmap | None:
        if not rel_path:
            return None
        pm = self._prop_cache.get(rel_path)
        if pm is not None:
            return pm
        path = self.runtime.resolve_resource_image(rel_path)
        if path is None:
            return None
        loaded = QPixmap(str(path))
        if not loaded.isNull():
            self._prop_cache[rel_path] = loaded
            return loaded
        return None

    def _wall_postcard_pixmap(self) -> QPixmap | None:
        key = str(self._wall_postcard_path) if self._wall_postcard_path else ""
        if key != self._wall_pm_key:
            self._wall_pm_key = key
            self._wall_pm = (
                QPixmap(key)
                if key and Path(key).is_file()
                else None
            )
        return self._wall_pm

    # ---------------------------------------------------------------- 坐标映射

    def _stage_rect(self) -> QRectF:
        """在控件区域内按 16:10 比例居中计算舞台矩形。"""
        w = max(1.0, float(self.width()))
        h = max(1.0, float(self.height()))
        aspect = 960.0 / 600.0
        if w / h > aspect:
            sh = h
            sw = sh * aspect
        else:
            sw = w
            sh = sw / aspect
        return QRectF((w - sw) * 0.5, (h - sh) * 0.5, sw, sh)

    # ---------------------------------------------------------------- 绘制

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        stage = self._stage_rect()
        clip = QPainterPath()
        clip.addRoundedRect(stage, 14.0, 14.0)
        painter.setClipPath(clip)

        # 1. 日夜手绘底图
        bg = self._backdrop_pixmap()
        if bg is not None:
            painter.drawPixmap(stage.toRect(), bg)
        else:
            painter.fillRect(stage, QColor("#efe6d6"))

        cat = self.runtime.catalog()
        placed = self._home.get("placed_furniture") or {}
        self._hit_slots.clear()
        self._hit_clovers.clear()
        self._hit_pet = QRectF()
        self._hit_visitor = QRectF()

        # 2. 墙面挂画（原木相框 / 鎏金相框 + 收藏明信片）
        self._paint_wall_frame(painter, stage, placed.get("wall_frame", ""))

        # 3. 后景家具槽位（窗台、软窝、角落大件、餐桌美食、书桌角）
        for slot_id in ("window_sill", "bed_nook", "corner_decor", "table_food", "desk_corner"):
            self._paint_furniture_slot(painter, stage, slot_id, placed.get(slot_id, ""), cat)

        # 若餐桌开启「桌边留粮」，在餐桌旁画实物便当贴图或胶囊徽标
        bento = self._home.get("table_bento") or {}
        if bool(bento.get("enabled", False)):
            self._paint_table_bento_badge(painter, stage, cat)

        # 4. 窗台三叶草花圃（20 株，支持单点/滑扫收割）
        self._paint_clover_patch(painter, stage)

        # 5. 前景地毯玩具 + 动画小肥鱼（按 y 深度排序）
        rug_item_id = placed.get("rug_toy", "")
        rug_y = home_engine.ROOM_SLOT_LAYOUT["rug_toy"][1]
        pet_behind_rug = (not self._is_traveling) and (self.agent.y < rug_y)
        if pet_behind_rug:
            self._paint_pet(painter, stage)
            self._paint_furniture_slot(painter, stage, "rug_toy", rug_item_id, cat)
        else:
            self._paint_furniture_slot(painter, stage, "rug_toy", rug_item_id, cat)
            self._paint_pet(painter, stage)

        # 6. 门口软垫上的透明底 Q 版团子 AI 娘访客
        self._paint_visitor(painter, stage, cat)

        # 7. 布置模式槽位虚线高亮圈
        if self._decorate_mode:
            self._paint_decorate_hotspots(painter, stage, placed)

        # 8. 气泡层（肥鱼气泡 + 访客气泡 + 外出纸条 + 飘字粒子）
        self._paint_bubbles_and_particles(painter, stage, cat)

        # 精致边框描边
        painter.setClipping(False)
        border_color = QColor("#434957") if self._dark else QColor("#d9cebc")
        painter.setPen(QPen(border_color, 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(stage.adjusted(0.6, 0.6, -0.6, -0.6), 14.0, 14.0)
        painter.end()

    def _paint_wall_frame(
        self, painter: QPainter, stage: QRectF, frame_item_id: str
    ) -> None:
        fx1, fy1, fx2, fy2 = home_engine.WALL_FRAME_RECT
        rect = QRectF(
            stage.left() + stage.width() * fx1,
            stage.top() + stage.height() * fy1,
            stage.width() * (fx2 - fx1),
            stage.height() * (fy2 - fy1),
        )
        self._hit_wall = rect.adjusted(-6, -6, 6, 6)
        self._hit_slots["wall_frame"] = self._hit_wall
        if not frame_item_id:
            return

        is_gold = frame_item_id == "frame_gold_gallery"
        outer = rect.adjusted(-5, -5, 5, 5)
        # 柔和投影
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(40, 26, 14, 48))
        painter.drawRoundedRect(outer.translated(2, 3), 6, 6)

        frame_fill = QColor("#d4a44a") if is_gold else QColor("#8f5f39")
        frame_border = QColor("#8d6119") if is_gold else QColor("#5d3b20")
        painter.setBrush(frame_fill)
        painter.setPen(QPen(frame_border, 1.8))
        painter.drawRoundedRect(outer, 5, 5)

        mat = rect.adjusted(-1, -1, 1, 1)
        painter.fillRect(mat, QColor("#faf6ee"))

        pm = self._wall_postcard_pixmap()
        if pm is not None and not pm.isNull():
            scaled = pm.scaled(
                rect.size().toSize(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            sx = max(0, (scaled.width() - int(rect.width())) // 2)
            sy = max(0, (scaled.height() - int(rect.height())) // 2)
            painter.drawPixmap(
                rect.toRect(),
                scaled,
                QRectF(sx, sy, rect.width(), rect.height()).toRect(),
            )
        else:
            painter.setPen(QColor("#8c7f6f"))
            font = QFont(painter.font())
            font.setPointSize(8)
            painter.setFont(font)
            painter.drawText(
                rect, Qt.AlignmentFlag.AlignCenter, "旅行明信片墙\n点击挂画"
            )

    def _paint_furniture_slot(
        self,
        painter: QPainter,
        stage: QRectF,
        slot_id: str,
        item_id: str,
        cat: catalog_mod.TravelCatalog,
    ) -> None:
        layout = home_engine.ROOM_SLOT_LAYOUT.get(slot_id)
        if layout is None:
            return
        nx, ny, hr, _layer, _px, _py = layout
        cx = stage.left() + stage.width() * nx
        by = stage.top() + stage.height() * ny
        th = max(24.0, stage.height() * hr)

        item = cat.furniture_by_id(item_id) if item_id else None
        if item is None or not item.image_rel:
            self._hit_slots[slot_id] = QRectF(cx - th * 0.55, by - th, th * 1.1, th)
            return

        pm = self._prop_pixmap(item.image_rel)
        if pm is None or pm.isNull():
            self._hit_slots[slot_id] = QRectF(cx - th * 0.55, by - th, th * 1.1, th)
            return

        tw = max(20.0, th * (pm.width() / max(1, pm.height())))
        target = QRectF(cx - tw * 0.5, by - th, tw, th)
        # 落地柔影
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(46, 30, 16, 38))
        painter.drawEllipse(QRectF(cx - tw * 0.38, by - th * 0.12, tw * 0.76, th * 0.18))
        painter.drawPixmap(target.toRect(), pm)
        self._hit_slots[slot_id] = target.adjusted(-4, -4, 4, 4)

    def _paint_table_bento_badge(
        self,
        painter: QPainter,
        stage: QRectF,
        cat: catalog_mod.TravelCatalog | None = None,
    ) -> None:
        bento = self._home.get("table_bento") or {}
        snack_id = str(bento.get("snack_id", "")).strip()
        pm: QPixmap | None = None
        if cat is not None and snack_id:
            item = cat.bag_item_by_id(snack_id)
            if item is not None and item.image_rel:
                pm = self._prop_pixmap(item.image_rel)

        if pm is not None and not pm.isNull():
            bx = stage.left() + stage.width() * 0.282
            by = stage.top() + stage.height() * 0.652
            th = max(24.0, stage.height() * 0.088)
            tw = max(20.0, th * (pm.width() / max(1, pm.height())))
            target = QRectF(bx - tw * 0.5, by - th, tw, th)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(46, 30, 16, 44))
            painter.drawEllipse(QRectF(bx - tw * 0.36, by - th * 0.14, tw * 0.72, th * 0.2))
            painter.drawPixmap(target.toRect(), pm)
            pill = QRectF(bx - 22, by + 1, 44, 15)
            painter.setPen(QPen(QColor("#2d7c62"), 0.9))
            painter.setBrush(QColor(232, 247, 240, 236))
            painter.drawRoundedRect(pill, 7, 7)
            font = QFont(painter.font())
            font.setPointSize(7)
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(QColor("#1f5c48"))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, "已留粮")
            return

        tx = stage.left() + stage.width() * 0.35
        ty = stage.top() + stage.height() * 0.655
        pill = QRectF(tx - 38, ty - 9, 76, 18)
        painter.setPen(QPen(QColor("#2d7c62"), 1.0))
        painter.setBrush(QColor(232, 247, 240, 232))
        painter.drawRoundedRect(pill, 9, 9)
        font = QFont(painter.font())
        font.setPointSize(8)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#1f5c48"))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, "🍱 已留便当")

    def _paint_clover_patch(self, painter: QPainter, stage: QRectF) -> None:
        patch = self._home.get("clover_patch") or []
        for entry in patch:
            if not isinstance(entry, dict) or not bool(entry.get("grown", False)):
                continue
            slot_idx = int(entry.get("slot", -1))
            if not (0 <= slot_idx < len(home_engine.CLOVER_PLANTER_POSITIONS)):
                continue
            nx, ny = home_engine.CLOVER_PLANTER_POSITIONS[slot_idx]
            cx = stage.left() + stage.width() * nx
            cy = stage.top() + stage.height() * ny
            sway = math.sin(self._elapsed_s * 2.4 + slot_idx * 0.7) * 1.4
            is_four = bool(entry.get("four_leaf", False))

            # 茎
            stem_color = QColor("#7c6a1f") if is_four else QColor("#366c3a")
            painter.setPen(QPen(stem_color, 1.4))
            painter.drawLine(QPointF(cx, cy + 5), QPointF(cx + sway, cy - 3))

            # 3 叶或 4 叶草瓣
            leaf_r = 4.2 if is_four else 3.6
            leaf_fill = QColor("#f5c83b") if is_four else QColor("#57b85e")
            leaf_edge = QColor("#9a6d10") if is_four else QColor("#2a6631")
            painter.setPen(QPen(leaf_edge, 0.9))
            painter.setBrush(leaf_fill)
            angles = (0, 90, 180, 270) if is_four else (210, 330, 90)
            for deg in angles:
                rad = math.radians(deg)
                lx = cx + sway + math.cos(rad) * (leaf_r * 0.85)
                ly = cy - 4 + math.sin(rad) * (leaf_r * 0.75)
                painter.drawEllipse(QPointF(lx, ly), leaf_r, leaf_r * 0.85)
            if is_four:
                # 金四叶草微光点
                pulse = 0.55 + 0.45 * math.sin(self._elapsed_s * 4.5 + slot_idx)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(255, 246, 178, int(190 * pulse)))
                painter.drawEllipse(QPointF(cx + sway, cy - 5), 2.3, 2.3)

            self._hit_clovers.append((slot_idx, QRectF(cx - 10, cy - 12, 20, 20)))

    def sprite_mirrored(self) -> bool:
        # 小屋素材原生面向左，坐标向右为正。保持逻辑朝向和命中区域不变。
        return self.agent.facing > 0

    def _paint_pet(self, painter: QPainter, stage: QRectF) -> None:
        if self._is_traveling:
            # 出门旅行时在餐桌右侧放一张小木牌留字
            note = QRectF(
                stage.left() + stage.width() * 0.47,
                stage.top() + stage.height() * 0.69,
                stage.width() * 0.28,
                50,
            )
            painter.setPen(QPen(QColor("#8c6b48"), 1.3))
            painter.setBrush(QColor(253, 249, 238, 236))
            painter.drawRoundedRect(note, 10, 10)
            font = QFont(painter.font())
            font.setPointSize(9)
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(QColor("#4f3e2d"))
            text = self._travel_note or "背上行囊云游中…\n很快寄明信片回来！"
            painter.drawText(note.adjusted(6, 4, -6, -4), Qt.AlignmentFlag.AlignCenter, text)
            return

        th = max(68, int(stage.height() * 0.255))
        pm = self.sprite_player.current_pixmap(th, flip_x=self.sprite_mirrored())
        if pm is None or pm.isNull():
            return
        px = stage.left() + stage.width() * self.agent.x
        py = stage.top() + stage.height() * self.agent.y
        tw, rh = float(pm.width()), float(pm.height())
        rect = QRectF(px - tw * 0.5, py - rh, tw, rh)
        # 脚底柔和投影
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(46, 30, 16, 44))
        painter.drawEllipse(QRectF(px - tw * 0.30, py - 9, tw * 0.60, 13))
        painter.drawPixmap(rect.toRect(), pm)
        self._hit_pet = rect

    def _paint_visitor(
        self, painter: QPainter, stage: QRectF, cat: catalog_mod.TravelCatalog
    ) -> None:
        visitor = self._home.get("visitor")
        if not isinstance(visitor, dict):
            return
        profile = cat.visitor_by_id(str(visitor.get("friend_id", "")))
        if profile is None:
            return
        pm = self._prop_pixmap(profile.sprite_rel)
        if pm is None or pm.isNull():
            return

        vx, vy, hr = home_engine.VISITOR_ANCHOR
        cx = stage.left() + stage.width() * vx
        bob = math.sin(self._elapsed_s * 2.2) * 1.8
        by = stage.top() + stage.height() * vy + bob
        th = max(56.0, stage.height() * hr)
        tw = max(48.0, th * (pm.width() / max(1, pm.height())))
        rect = QRectF(cx - tw * 0.5, by - th, tw, th)

        # 未招待时画一圈温柔邀请微光
        if not bool(visitor.get("fed", False)):
            pulse = 0.5 + 0.5 * math.sin(self._elapsed_s * 3.2)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 224, 130, int(65 + 45 * pulse)))
            painter.drawEllipse(QRectF(cx - tw * 0.45, by - 14, tw * 0.90, 20))

        painter.drawPixmap(rect.toRect(), pm)
        self._hit_visitor = rect

        # 访客名牌小胶囊
        tag_text = (
            f"{profile.name} · 已招待"
            if bool(visitor.get("fed", False))
            else f"{profile.name} · 点我招待"
        )
        font = QFont(painter.font())
        font.setPointSize(8)
        font.setBold(True)
        painter.setFont(font)
        fm = QFontMetrics(font)
        bw = fm.horizontalAdvance(tag_text) + 14
        pill = QRectF(
            max(stage.left() + 6, cx - bw * 0.5),
            min(stage.bottom() - 22, by - 16),
            bw,
            18,
        )
        painter.setPen(QPen(QColor("#c4684b"), 1.0))
        painter.setBrush(QColor(255, 248, 241, 236))
        painter.drawRoundedRect(pill, 9, 9)
        painter.setPen(QColor("#8d3f28"))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, tag_text)

    def _paint_decorate_hotspots(
        self,
        painter: QPainter,
        stage: QRectF,
        placed: dict[str, str],
    ) -> None:
        font = QFont(painter.font())
        font.setPointSize(8)
        font.setBold(True)
        painter.setFont(font)
        for slot_id, label in catalog_mod.FURNITURE_SLOTS:
            rect = self._hit_slots.get(slot_id)
            if rect is None or rect.isEmpty():
                continue
            selected = slot_id == self._selected_slot
            pen_color = QColor("#2d7c62") if selected else QColor("#b86b3a")
            fill_color = (
                QColor(45, 124, 98, 52) if selected else QColor(255, 248, 235, 72)
            )
            pen = QPen(pen_color, 2.0 if selected else 1.4, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.setBrush(fill_color)
            painter.drawRoundedRect(rect, 10, 10)

            badge_text = f"{label}" + ("" if placed.get(slot_id) else " (空)")
            fm = QFontMetrics(font)
            bw = fm.horizontalAdvance(badge_text) + 12
            bx = max(stage.left() + 4, min(stage.right() - bw - 4, rect.center().x() - bw * 0.5))
            by = max(stage.top() + 4, rect.top() - 18)
            pill = QRectF(bx, by, bw, 17)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#2d7c62") if selected else QColor(56, 44, 34, 210))
            painter.drawRoundedRect(pill, 8, 8)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, badge_text)

    def _draw_clamped_bubble(
        self,
        painter: QPainter,
        stage: QRectF,
        anchor: QPointF,
        text: str,
        *,
        accent: QColor,
        min_x_ratio: float = 0.02,
        min_y_ratio: float = 0.04,
        max_w_ratio: float = 0.36,
    ) -> None:
        msg = str(text or "").strip()
        if not msg:
            return
        font = QFont(painter.font())
        font.setPointSize(9)
        painter.setFont(font)
        fm = QFontMetrics(font)
        max_w = max(110, min(195, int(stage.width() * max_w_ratio)))
        bound = fm.boundingRect(
            0, 0, max_w, 80, Qt.TextFlag.TextWordWrap, msg
        )
        bw = bound.width() + 18
        bh = bound.height() + 10
        min_x = stage.left() + stage.width() * min_x_ratio
        max_x = max(min_x, stage.right() - bw - 8)
        bx = max(min_x, min(max_x, anchor.x() - bw * 0.5))
        min_y = stage.top() + stage.height() * min_y_ratio
        max_y = max(min_y, stage.bottom() - bh - 8)
        by = max(min_y, min(max_y, anchor.y() - bh - 8))
        rect = QRectF(bx, by, bw, bh)

        bg_fill = (
            QColor(39, 42, 49, 238) if self._dark else QColor(255, 252, 245, 242)
        )
        fg_text = QColor("#eceef2") if self._dark else QColor("#2b2620")
        painter.setPen(QPen(accent, 1.2))
        painter.setBrush(bg_fill)
        painter.drawRoundedRect(rect, 10, 10)
        painter.setPen(fg_text)
        painter.drawText(
            rect.adjusted(9, 5, -9, -5),
            Qt.AlignmentFlag.AlignLeft
            | Qt.AlignmentFlag.AlignVCenter
            | Qt.TextFlag.TextWordWrap,
            msg,
        )

    def _paint_bubbles_and_particles(
        self, painter: QPainter, stage: QRectF, cat: catalog_mod.TravelCatalog
    ) -> None:
        # 布置模式下不绘制对话气泡，保证 7 个家具槽位标签完全清晰无遮挡
        if not self._decorate_mode:
            pet_speaking = (
                not self._is_traveling
                and bool(self.agent.bubble_text)
                and not self._hit_pet.isEmpty()
            )
            if pet_speaking:
                self._draw_clamped_bubble(
                    painter,
                    stage,
                    QPointF(self._hit_pet.center().x() + 20, self._hit_pet.top() + 4),
                    self.agent.bubble_text,
                    accent=QColor("#3ea483") if self._dark else QColor("#2d7c62"),
                    min_x_ratio=0.44,
                    min_y_ratio=0.06,
                    max_w_ratio=0.38,
                )

            # 访客完整台词已在舞台下方的「小屋访客」卡展示；画布上只画一枚极小巧的提示徽标在访客头顶左上方，绝不遮挡三叶草/餐桌/肥鱼/外出纸条
            visitor = self._home.get("visitor")
            if isinstance(visitor, dict) and not self._hit_visitor.isEmpty():
                badge = "💕" if bool(visitor.get("fed", False)) else "💬"
                bx = max(stage.left() + 8, self._hit_visitor.left() - 2)
                by = max(stage.top() + 8, self._hit_visitor.top() - 2)
                pill = QRectF(bx, by, 24, 20)
                bg_fill = (
                    QColor(39, 42, 49, 238) if self._dark else QColor(255, 252, 245, 242)
                )
                painter.setPen(
                    QPen(QColor("#e28f72") if self._dark else QColor("#c4684b"), 1.1)
                )
                painter.setBrush(bg_fill)
                painter.drawRoundedRect(pill, 9, 9)
                font = QFont(painter.font())
                font.setPointSize(9)
                painter.setFont(font)
                painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, badge)

        # 飘字粒子
        if self._particles:
            font = QFont(painter.font())
            font.setPointSize(10)
            font.setBold(True)
            painter.setFont(font)
            for p in self._particles:
                alpha = max(0, min(255, int(255 * (1.0 - p["age"] / p["ttl"]))))
                c = QColor(p["color"])
                c.setAlpha(alpha)
                painter.setPen(c)
                painter.drawText(QPointF(p["x"] - 18, p["y"]), p["text"])

    # ---------------------------------------------------------------- 鼠标交互

    def _try_harvest_at(self, pos: QPointF) -> bool:
        for slot_idx, rect in list(self._hit_clovers):
            if rect.contains(pos):
                res = self.runtime.harvest_clover(slot_idx)
                if res.get("harvested", 0) > 0:
                    is_four = bool(res.get("four_leaf", 0))
                    gain = int(res.get("clovers", 0))
                    text = f"+{gain}🍀 +1✨四叶草" if is_four else f"+{gain}🍀"
                    color = QColor("#d99a12") if is_four else QColor("#2d7c62")
                    self._spawn_particle(rect.center(), text, color)
                    self.clover_harvested.emit(slot_idx, is_four, gain)
                    return True
        return False

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.position()

        # 1. 布置模式下优先点击槽位
        if self._decorate_mode:
            for slot_id, rect in self._hit_slots.items():
                if rect.contains(pos):
                    self._selected_slot = slot_id
                    self.slot_clicked.emit(slot_id)
                    self.update()
                    return

        # 2. 窗台收割三叶草（支持按下后拖拽连收）
        if self._try_harvest_at(pos):
            self._dragging_clover = True
            return

        # 3. 点访客打开招待面板
        if not self._hit_visitor.isEmpty() and self._hit_visitor.contains(pos):
            visitor = self._home.get("visitor") or {}
            fid = str(visitor.get("friend_id", ""))
            if fid:
                self.visitor_clicked.emit(fid)
                return

        # 4. 点小肥鱼触发真实点击回应动画
        if not self._is_traveling and not self._hit_pet.isEmpty() and self._hit_pet.contains(pos):
            msg = self.agent.on_pet_clicked(rng=self._rng)
            self.sprite_player.select_by_keywords(
                self.agent.anim_keywords,
                fallback_category=self.agent.anim_category,
                force=True,
            )
            self.pet_clicked.emit(msg)
            self.update()
            return

        # 5. 点墙面相框快速选明信片挂画
        if not self._hit_wall.isEmpty() and self._hit_wall.contains(pos):
            self.wall_frame_clicked.emit()
            return

        # 6. 点击已摆放的互动家具，召唤肥鱼跑过去玩！
        for slot_id in ("rug_toy", "table_food", "desk_corner", "bed_nook", "window_sill", "corner_decor"):
            rect = self._hit_slots.get(slot_id)
            if rect is not None and rect.contains(pos):
                if (self._home.get("placed_furniture") or {}).get(slot_id):
                    self.nudge_pet_to_slot(slot_id)
                    return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging_clover and (event.buttons() & Qt.MouseButton.LeftButton):
            self._try_harvest_at(event.position())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._dragging_clover = False
        super().mouseReleaseEvent(event)
