"""旅行肥鱼扩展设置页（内嵌于设置 → 扩展管理 → 加装扩展 → 旅行肥鱼）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtWidgets import QLabel, QSpinBox

from petcore.ui.settings.base import SettingsPage, make_button, make_checkbox

from . import catalog as catalog_mod
from . import engine
from . import home_engine
from .store import TravelStore

OWNER = "fun.travel"


class TravelSettingsPage(SettingsPage):
    title = "旅行肥鱼"

    def __init__(self, host: Any, parent=None, *, runtime: Any = None) -> None:
        super().__init__(host, parent)
        self.runtime = runtime
        self.slot = int(getattr(getattr(host, "window", None), "slot", 0) or 0)
        self._store = self._resolve_store(host, runtime)
        self._initial = self._read_current()
        self._draft = dict(self._initial)

        cat_preview = (
            runtime.catalog() if runtime is not None else catalog_mod.load_catalog()
        )
        total_offline = sum(len(d.offline_letters) for d in cat_preview.destinations)

        # 快捷入口卡片
        quick = self.section("旅行手账", level=3)
        self.summary_label = QLabel(self)
        self.summary_label.setObjectName("settingHint")
        self.summary_label.setWordWrap(True)
        quick.add_row(
            "收集进度",
            self.summary_label,
            (
                f"支持小屋大厅与 {len(cat_preview.furniture)} 件家具玩具互动、三叶草收割与福引摇奖、"
                f"{len(cat_preview.friends())} 位 AI 娘单人串门与进屋做客、"
                f"{len(cat_preview.parties())} 场鲸鱼娘/AI 娘聚会组合、"
                f"{len(cat_preview.anecdotes())} 篇 AI 圈趣事笑话与 "
                f"{len(cat_preview.witnesses())} 篇明日方舟旁观见证。"
            ),
            expand=True,
            search_keys=(
                "旅行肥鱼",
                "旅行手账",
                "小屋",
                "大厅",
                "家具",
                "三叶草",
                "商店",
                "抽奖",
                "访客",
                "称号",
                "明信片",
                "串门",
                "聚会",
                "趣事",
                "明日方舟",
            ),
        )
        self.open_btn = make_button("打开旅行手账", self, primary=True)
        self.open_btn.setAccessibleName("打开旅行手账")
        self.open_btn.setEnabled(runtime is not None)
        self.open_btn.clicked.connect(self._open_journal)
        quick.add_buttons([self.open_btn])

        # 偏好设置卡片
        prefs = self.section("出行与互动偏好", level=3)
        self.enabled_cb = make_checkbox(self)
        self.hide_cb = make_checkbox(self)
        self.auto_cb = make_checkbox(self)
        self.auto_interval_spin = QSpinBox(self)
        self.auto_interval_spin.setRange(
            engine.MIN_AUTO_INTERVAL_MIN, engine.MAX_AUTO_INTERVAL_MIN
        )
        self.auto_interval_spin.setSuffix(" 分钟")
        self.auto_interval_spin.setAccessibleName("自主出门间隔")

        self.llm_cb = make_checkbox(self)
        self.memory_cb = make_checkbox(self)
        self.visit_cb = make_checkbox(self)
        self.speak_cb = make_checkbox(self)

        self.duration_spin = QSpinBox(self)
        self.duration_spin.setRange(engine.MIN_DURATION_MIN, engine.MAX_DURATION_MIN)
        self.duration_spin.setSuffix(" 分钟")
        self.duration_spin.setAccessibleName("默认旅行时长")

        rows = (
            (
                "启用旅行肥鱼",
                self.enabled_cb,
                "关闭后暂停出发与定时巡检；已保存的明信片和图鉴保留不动。",
                ("启用", "旅行肥鱼", "开关"),
            ),
            (
                "出门时暂离桌面",
                self.hide_cb,
                "默认关闭（留在桌面挂机云游）；开启后出发 2 秒暂离隐身，归来、召回或停用扩展时自动现身。",
                ("暂离", "隐身", "出门"),
            ),
            (
                "允许自主偶尔出门",
                self.auto_cb,
                "默认关闭；开启后主宠会按间隔自主出门（若已在小屋「桌边留粮」则会优先背走餐桌便当出发）。",
                ("自主出门", "自动旅行", "桌边留粮"),
            ),
            (
                "自主出门间隔",
                self.auto_interval_spin,
                "每隔多少分钟允许主宠自主出门一次（30–720 分钟）。",
                ("间隔", "自主出门"),
            ),
            (
                "优先用 AI 结合人设现写明信片",
                self.llm_cb,
                f"开启后若已配置 API 服务，会按当前桌宠人设现写独一无二的来信；无 API 或超时自动回退内置 {total_offline} 篇离线手写库。",
                ("AI", "LLM", "明信片", "离线"),
            ),
            (
                "将旅行见闻写入桌宠记忆",
                self.memory_cb,
                "归来时向长期记忆写入一句简短见闻，方便之后聊天提起旅途回忆。",
                ("记忆", "memory"),
            ),
            (
                "允许已拜访好友偶尔来桌面回访",
                self.visit_cb,
                "已串门过的 AI 娘与梗伙伴会偶尔在空闲时带插画气泡来桌面打招呼。",
                ("回访", "串门", "AI娘"),
            ),
            (
                "归来时语音念出明信片",
                self.speak_cb,
                "默认关闭；开启后收到明信片时顺便通过核心语音服务朗读正文。",
                ("语音", "朗读"),
            ),
            (
                "默认旅行时长",
                self.duration_spin,
                "打开旅行手账时默认预选的出行时长（1–1440 分钟）。",
                ("时长", "分钟"),
            ),
        )
        for label, control, hint, keys in rows:
            control.setAccessibleName(label)
            prefs.add_row(label, control, hint, search_keys=keys)

        self._apply_to_widgets()
        self._connect_signals()
        self._refresh_summary()

        self.add_note(
            "旅行状态、明信片相册、邮戳与自定义封面均保存在应用数据目录的 "
            "feature-data/fun.travel 下，不会改动插件源目录。"
            "角色二创灵感致敬 ZipZipPipe《大AI和小AI们》、这个刀子真甜及社区开源设定集。"
        )

    def _resolve_store(self, host: Any, runtime: Any) -> TravelStore | None:
        if runtime is not None:
            try:
                return runtime.store()
            except Exception:
                pass
        ports = getattr(host, "ports", None)
        storage = getattr(ports, "storage", None) if ports is not None else None
        if storage is not None:
            try:
                return TravelStore(storage.data_dir(OWNER))
            except Exception:
                pass
        root = getattr(host, "data_root", None)
        if root is not None:
            return TravelStore(Path(root) / "feature-data" / OWNER)
        return None

    def _read_current(self) -> dict[str, Any]:
        if self.runtime is not None:
            try:
                return engine.normalize_preferences(self.runtime.preferences())
            except Exception:
                pass
        if self._store is not None:
            return self._store.preferences()
        return dict(engine.DEFAULT_PREFERENCES)

    def _refresh_summary(self) -> None:
        if self._store is None:
            self.summary_label.setText("暂未初始化数据目录。")
            return
        try:
            cat = self.runtime.catalog() if self.runtime is not None else catalog_mod.load_catalog()
            state = self._store.state()
            home = (
                self.runtime.home_state()
                if self.runtime is not None
                else home_engine.normalize_home_state(
                    state.get("home"),
                    cat,
                    legacy_souvenirs=state.get("souvenirs"),
                    legacy_stamps=state.get("stamps"),
                )
            )
            state["home"] = home
            stats = engine.collection_summary(cat, state)
            cards_count = len(self._store.postcards())
            active_trips = len(state.get("trips") or {})
            trip_note = f" · 当前有 {active_trips} 只在旅途中" if active_trips else ""
            self.summary_label.setText(
                f"🍀 {int(home.get('clovers', 0))} · 🎟️ {int(home.get('tickets', 0))} · "
                f"家具 {stats['furniture_owned']}/{stats['furniture_total']} · "
                f"称号 {stats['titles_unlocked']}/{stats['titles_total']} · "
                f"串门 {stats['friends_visited']}/{stats['friends_total']} · "
                f"聚会 {stats['parties_visited']}/{stats['parties_total']} · "
                f"趣事 {stats['anecdotes_seen']}/{stats['anecdotes_total']} · "
                f"方舟 {stats['witness_seen']}/{stats['witness_total']} · "
                f"明信片 {cards_count} 张{trip_note}"
            )
        except Exception:
            self.summary_label.setText("旅行手账准备就绪。")

    def _apply_to_widgets(self) -> None:
        widgets = (
            self.enabled_cb,
            self.hide_cb,
            self.auto_cb,
            self.auto_interval_spin,
            self.llm_cb,
            self.memory_cb,
            self.visit_cb,
            self.speak_cb,
            self.duration_spin,
        )
        for widget in widgets:
            widget.blockSignals(True)
        self.enabled_cb.setChecked(bool(self._draft["enabled"]))
        self.hide_cb.setChecked(bool(self._draft["hide_pet_while_traveling"]))
        self.auto_cb.setChecked(bool(self._draft["auto_travel_enabled"]))
        self.auto_interval_spin.setValue(int(self._draft["auto_travel_interval_min"]))
        self.llm_cb.setChecked(bool(self._draft["use_llm"]))
        self.memory_cb.setChecked(bool(self._draft["write_memory"]))
        self.visit_cb.setChecked(bool(self._draft["friend_visit_enabled"]))
        self.speak_cb.setChecked(bool(self._draft["speak_postcard"]))
        self.duration_spin.setValue(int(self._draft["default_duration_min"]))
        for widget in widgets:
            widget.blockSignals(False)
        self._sync_enabled_states()

    def _sync_enabled_states(self) -> None:
        on = self.enabled_cb.isChecked()
        for widget in (
            self.hide_cb,
            self.auto_cb,
            self.llm_cb,
            self.memory_cb,
            self.visit_cb,
            self.speak_cb,
            self.duration_spin,
        ):
            widget.setEnabled(on)
        self.auto_interval_spin.setEnabled(on and self.auto_cb.isChecked())

    def _connect_signals(self) -> None:
        for cb in (
            self.enabled_cb,
            self.hide_cb,
            self.auto_cb,
            self.llm_cb,
            self.memory_cb,
            self.visit_cb,
            self.speak_cb,
        ):
            cb.toggled.connect(self._on_widget_changed)
        self.auto_interval_spin.valueChanged.connect(self._on_widget_changed)
        self.duration_spin.valueChanged.connect(self._on_widget_changed)

    def _collect_draft(self) -> dict[str, Any]:
        return engine.normalize_preferences(
            {
                "enabled": self.enabled_cb.isChecked(),
                "hide_pet_while_traveling": self.hide_cb.isChecked(),
                "auto_travel_enabled": self.auto_cb.isChecked(),
                "auto_travel_interval_min": self.auto_interval_spin.value(),
                "use_llm": self.llm_cb.isChecked(),
                "write_memory": self.memory_cb.isChecked(),
                "friend_visit_enabled": self.visit_cb.isChecked(),
                "speak_postcard": self.speak_cb.isChecked(),
                "default_duration_min": self.duration_spin.value(),
            }
        )

    def _on_widget_changed(self, *_args: Any) -> None:
        self._draft = self._collect_draft()
        self._sync_enabled_states()
        if self.runtime is not None:
            self.runtime.apply_preferences(self._draft, persist=False)
        self.changed.emit()

    def _open_journal(self) -> None:
        if self.runtime is not None:
            self.runtime.open_panel(self.slot)

    # ---------------------------------------------------------------- 设置页契约

    def dirty(self) -> bool:
        return self._draft != self._initial

    def confirm_save(self) -> None:
        self._draft = self._collect_draft()
        if self.runtime is not None:
            saved = self.runtime.apply_preferences(self._draft, persist=True)
        elif self._store is not None:
            saved = self._store.save_preferences(self._draft)
        else:
            saved = dict(self._draft)
        self._initial = dict(saved)
        self._draft = dict(saved)
        self._refresh_summary()

    def discard_changes(self) -> None:
        self._draft = dict(self._initial)
        self._apply_to_widgets()
        if self.runtime is not None:
            self.runtime.clear_preferences_override()
        self.changed.emit()

    def keywords(self) -> list[str]:
        return [
            "旅行肥鱼",
            "旅行手账",
            "小屋",
            "大厅",
            "家具",
            "三叶草",
            "商店",
            "抽奖",
            "访客",
            "称号",
            "明信片",
            "串门",
            "AI娘",
            "聚会",
            "组合",
            "趣事",
            "笑话",
            "梁文峰",
            "达里奥",
            "奥特曼",
            "全员",
            "明日方舟",
            "Doro",
            "咕咕嘎嘎",
            "别人家的小肥鱼",
            "邮戳",
            "伴手礼",
            "travel",
        ]
