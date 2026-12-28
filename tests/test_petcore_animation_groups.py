# -*- coding: utf-8 -*-
"""自定义素材菜单分组引擎、原子持久化存储、右键菜单消费与设置页轻量入口回归。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

from petcore.config import Config
from petcore.contracts.content import AnimationSpec
from petcore.contracts.enums import AnimatType, GraphType
from petcore.engine import animation_groups as ag
from petcore.engine.animation_policy import policy_from_values
from petcore.engine.catalog import GraphCatalog
from petcore.storage.animation_groups import AnimationGroupStore, store_for
from petcore.ui.menu_actions import _populate_animations
from petcore.ui.menu_model import MenuModel
from petcore.ui.settings.pages_core import MenuPage


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _spec(name: str, graph: GraphType = GraphType.DEFAULT, *, locate: str = "ground", event_group: str = "") -> AnimationSpec:
    return AnimationSpec(
        name=name,
        graph=graph,
        animat=AnimatType.SINGLE,
        locate=locate,
        event_group=event_group,
    )


def _sample_catalog() -> GraphCatalog:
    specs = [
        _spec("idle_a", GraphType.IDEL),
        _spec("turn_a", GraphType.MOVE, locate="in_place"),
        _spec("walk_a", GraphType.MOVE, locate="ground"),
        _spec("touch_a", GraphType.TOUCH_BODY),
        _spec("吃泡面", GraphType.DEFAULT),
        _spec("吃西瓜", GraphType.DEFAULT),
        _spec("喝奶茶", GraphType.DEFAULT),
        _spec("工作-打字", GraphType.DEFAULT),
        _spec("工作-摸鱼", GraphType.DEFAULT),
        _spec("发呆", GraphType.DEFAULT),
        _spec("余额查询", GraphType.EVENT, event_group="balance"),
    ]
    return GraphCatalog(specs)


def test_default_resolve_preserves_legacy_categories_and_order() -> None:
    catalog = _sample_catalog()
    resolved = ag.resolve_animation_menu(catalog)
    assert [sec.label for sec in resolved.sections] == [
        "待机",
        "转向",
        "移动",
        "点击回应",
        "随机动作",
        "事件·余额",
    ]
    random_sec = next(sec for sec in resolved.sections if sec.id == "random")
    assert all(isinstance(entry, ag.ResolvedActionEntry) for entry in random_sec.entries)


def test_custom_grouping_with_items_prefixes_keywords_aliases_and_ungrouped_modes() -> None:
    catalog = _sample_catalog()
    plan = {
        "aliases": {"吃泡面": "深夜嗦面", "idle_a": "乖巧待机"},
        "pinned_groups": [
            {"id": "fav", "label": "最爱动作", "items": ["吃泡面", "idle_a", "不存在的动作"]}
        ],
        "category_order": ["random", "idle"],
        "category_labels": {"random": "日常整活"},
        "hidden_categories": ["turn"],
        "categories": {
            "random": {
                "mode": "custom",
                "ungrouped": "other",
                "ungrouped_label": "未分类",
                "groups": [
                    {
                        "id": "food",
                        "label": "干饭时刻",
                        "items": ["吃泡面"],
                        "match_prefixes": ["吃", "喝"],
                    },
                    {
                        "id": "work",
                        "label": "摸鱼与工作",
                        "items": [],
                        "match_keywords": ["工作"],
                    },
                ],
            }
        },
    }

    validation = ag.validate_character_plan(
        plan, available_names={s.name for s in catalog.animations}
    )
    assert validation.ok is True
    assert any("不存在的动作" in w for w in validation.warnings)

    resolved = ag.resolve_animation_menu(catalog, plan=plan)
    assert [sec.label for sec in resolved.sections[:3]] == ["最爱动作", "日常整活", "待机"]
    assert all(sec.id != "turn" for sec in resolved.sections)

    pinned = resolved.sections[0]
    assert [(e.name, e.label) for e in pinned.entries] == [
        ("吃泡面", "深夜嗦面"),
        ("idle_a", "乖巧待机"),
    ]

    random_sec = resolved.sections[1]
    subgroups = {e.label: [(item.name, item.label) for item in e.items] for e in random_sec.entries}
    assert subgroups == {
        "干饭时刻": [("吃泡面", "深夜嗦面"), ("吃西瓜", "吃西瓜"), ("喝奶茶", "喝奶茶")],
        "摸鱼与工作": [("工作-打字", "工作-打字"), ("工作-摸鱼", "工作-摸鱼")],
        "未分类": [("发呆", "发呆")],
    }

    paths = resolved.effective_paths()
    assert "日常整活 / 干饭时刻 / 深夜嗦面" in paths["吃泡面"]
    assert "最爱动作 / 深夜嗦面" in paths["吃泡面"]

    # ungrouped=hide 隐藏未归组项
    plan_hide = ag.set_category_rule(plan, "random", mode="custom", ungrouped="hide")
    resolved_hide = ag.resolve_animation_menu(catalog, plan=plan_hide)
    random_hide = next(sec for sec in resolved_hide.sections if sec.id == "random")
    assert [e.label for e in random_hide.entries] == ["干饭时刻", "摸鱼与工作"]

    # ungrouped=flat 直接平铺未归组项
    plan_flat_rest = ag.set_category_rule(plan, "random", mode="custom", ungrouped="flat")
    resolved_flat = ag.resolve_animation_menu(catalog, plan=plan_flat_rest)
    random_flat = next(sec for sec in resolved_flat.sections if sec.id == "random")
    assert isinstance(random_flat.entries[-1], ag.ResolvedActionEntry)
    assert random_flat.entries[-1].name == "发呆"


def test_blocked_animations_cannot_be_exposed_by_custom_or_pinned_groups() -> None:
    catalog = _sample_catalog()
    policy = policy_from_values(blocked=["吃泡面", "idle_a"])
    plan = {
        "pinned_groups": [{"id": "fav", "label": "收藏", "items": ["吃泡面", "idle_a", "吃西瓜"]}],
        "categories": {
            "random": {
                "mode": "custom",
                "ungrouped": "hide",
                "groups": [{"id": "food", "label": "干饭", "items": ["吃泡面", "吃西瓜"]}],
            }
        },
    }
    resolved = ag.resolve_animation_menu(catalog, policy=policy, plan=plan)
    paths = resolved.effective_paths()
    assert "吃泡面" not in paths
    assert "idle_a" not in paths
    assert "吃西瓜" in paths


def test_flat_mode_disables_prefix_grouping_for_large_random_list() -> None:
    specs = [_spec(f"wave_{i}", GraphType.DEFAULT) for i in range(12)] + [
        _spec(f"dance_{i}", GraphType.DEFAULT) for i in range(12)
    ]
    catalog = GraphCatalog(specs)
    # 默认 auto 会按前缀折成 wave/dance 两个子菜单
    auto_random = ag.resolve_animation_menu(catalog).sections[0]
    assert all(isinstance(e, ag.ResolvedSubgroupEntry) for e in auto_random.entries)
    # 设为 flat 后全部平铺
    plan = ag.set_category_rule(None, "random", mode="flat")
    flat_random = ag.resolve_animation_menu(catalog, plan=plan).sections[0]
    assert len(flat_random.entries) == 24
    assert all(isinstance(e, ag.ResolvedActionEntry) for e in flat_random.entries)


def test_animation_group_store_persistence_cache_and_corrupt_quarantine(tmp_path: Path) -> None:
    store = AnimationGroupStore(tmp_path)
    assert store.plan_for("shenshen") is None
    assert store.summary_for("shenshen")["customized"] is False

    plan = ag.upsert_group(None, "random", "eat", label="干饭", items=["吃泡面", "吃西瓜"])
    plan = ag.set_alias(plan, "吃泡面", "嗦面")
    store.save_character("shenshen", plan)

    assert store.path.is_file()
    loaded = store.plan_for("shenshen")
    assert loaded is not None
    assert loaded["aliases"]["吃泡面"] == "嗦面"
    assert store.summary_for("shenshen")["group_count"] == 1
    assert store.summary_for("shenshen")["alias_count"] == 1

    # 外部进程覆写文件后，同实例的 mtime 缓存必须立即感知
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    raw["characters"]["shenshen"]["aliases"]["吃泡面"] = "深夜干饭"
    store.path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    assert store.plan_for("shenshen")["aliases"]["吃泡面"] == "深夜干饭"

    # 坏文件隔离到 .bak 且不覆盖已有 .bak
    store.path.write_text("{corrupt", encoding="utf-8")
    assert store.plan_for("shenshen") is None
    assert store.backup_path.is_file()
    assert store.backup_path.read_text(encoding="utf-8") == "{corrupt"

    store.path.write_text("{corrupt-second", encoding="utf-8")
    assert store.plan_for("shenshen") is None
    assert store.backup_path.read_text(encoding="utf-8") == "{corrupt"

    # 重置
    store.save_character("shenshen", plan)
    assert store.reset_character("shenshen") is True
    assert store.plan_for("shenshen") is None


def test_runtime_animation_menu_renders_custom_groups_and_triggers_canonical_name(
    qapp, tmp_path: Path
) -> None:
    catalog = _sample_catalog()
    plan = ag.upsert_group(None, "random", "food", label="干饭时刻", items=["吃泡面", "吃西瓜"])
    plan = ag.set_alias(plan, "吃泡面", "深夜嗦面")
    store_for(tmp_path).save_character("shenshen", plan)

    played: list[str] = []
    window = SimpleNamespace(
        root=tmp_path,
        character_id="shenshen",
        catalog=catalog,
        config=Config(tmp_path),
        play_animation=lambda name: played.append(name),
    )
    menu = QMenu()
    _populate_animations(window, menu)
    random_menu = next(a.menu() for a in menu.actions() if a.text() == "随机动作")
    random_menu.aboutToShow.emit()

    sub_labels = [a.text() for a in random_menu.actions()]
    assert "干饭时刻" in sub_labels
    assert "其他" in sub_labels

    food_menu = next(a.menu() for a in random_menu.actions() if a.text() == "干饭时刻")
    assert [a.text() for a in food_menu.actions()] == ["深夜嗦面", "吃西瓜"]

    # 点击别名动作必须用原始动画名调用 play_animation
    food_menu.actions()[0].trigger()
    assert played == ["吃泡面"]


def test_menu_page_animation_groups_preview_copy_and_reset(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    cfg = Config(tmp_path)
    cfg.set("character", "shenshen")
    catalog = _sample_catalog()
    win = SimpleNamespace(character_id="shenshen", catalog=catalog)
    host = SimpleNamespace(
        root=tmp_path,
        config=cfg,
        menu_model=MenuModel(),
        window=win,
        character_display_name=lambda cid: "沉沉" if cid == "shenshen" else cid,
    )

    page = MenuPage(host)
    try:
        assert page.dirty() is False
        assert "默认自动分组" in page.anim_groups_status.text()
        assert page.anim_groups_reset_button.isEnabled() is False

        # 写入自定义分组后刷新状态
        plan = ag.upsert_group(None, "random", "eat", label="干饭", items=["吃泡面"])
        plan = ag.set_alias(plan, "吃泡面", "嗦面")
        store_for(tmp_path).save_character("shenshen", plan)
        page._refresh_animation_groups_status()
        assert "已自定义" in page.anim_groups_status.text()
        assert page.anim_groups_reset_button.isEnabled() is True

        # 复制提示词到剪贴板
        page._copy_anim_groups_prompt()
        clip = QApplication.clipboard().text()
        assert "shenshen" in clip
        assert "petcore anim-groups" in clip

        # 打开只读预览窗（非模态）
        page._show_animation_groups_preview()
        dlg = page._anim_groups_preview_dialog
        assert dlg is not None and dlg.isModal() is False
        dlg.close()

        # 确认重置恢复默认
        monkeypatch.setattr(
            QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes
        )
        page._reset_animation_groups()
        assert store_for(tmp_path).plan_for("shenshen") is None
        assert "默认自动分组" in page.anim_groups_status.text()
        assert page.anim_groups_reset_button.isEnabled() is False
        assert page.dirty() is False
    finally:
        page.deleteLater()
