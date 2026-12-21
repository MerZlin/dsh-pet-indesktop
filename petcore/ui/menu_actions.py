from __future__ import annotations

from .menu_dispatch import connect_action

import logging

from PySide6.QtGui import QActionGroup, QGuiApplication, QIcon
from PySide6.QtWidgets import QMenu

from ..engine.animation_groups import (
    DEFAULT_PREFIX_MAX_LEN as GROUP_PREFIX_MAX,
    DEFAULT_PREFIX_MIN_ITEMS as GROUP_MIN_ITEMS,
    DEFAULT_PREFIX_MIN_LEN as GROUP_PREFIX_MIN,
    DEFAULT_PREFIX_THRESHOLD as RANDOM_GROUP_THRESHOLD,  # noqa: F401 - 兼容导出
    ResolvedActionEntry,
    ResolvedSubgroupEntry,
    group_names_by_prefix,
    name_prefix,
    resolve_animation_menu,
)
from ..engine.animation_policy import AnimationPolicy, policy_from_values
from ..engine.enums import AnimatType
from ..engine.geometry import SCALE_STEPS
from ..platform import autostart as autostart_mod
from ..storage.animation_groups import store_for
from .menu_model import MenuItem, MenuModel, add_submenu

logger = logging.getLogger("petcore.ui.menu_actions")

_placeholder_icon: QIcon | None = None


def _toggle_autostart() -> None:
    if autostart_mod.is_enabled():
        autostart_mod.disable()
    else:
        autostart_mod.enable()


def _multi_screen() -> bool:
    return len(QGuiApplication.screens() or ()) > 1


def _action_icon() -> QIcon:
    """动画占位图标（真实缩略图到位前先给个播放符号）。"""
    global _placeholder_icon
    if _placeholder_icon is None:
        try:
            from .icons import icon

            _placeholder_icon = icon("play")
        except Exception:
            _placeholder_icon = QIcon()
    return _placeholder_icon


def _unique_names(names) -> list[str]:
    seen: set[str] = set()
    return [name for name in names if not (name in seen or seen.add(name))]


def _window_policy(window) -> AnimationPolicy:
    config = getattr(window, "config", None)
    if config is None:
        return AnimationPolicy()
    try:
        return policy_from_values(
            auto_off=config.get("anim_auto_off") or (),
            blocked=config.get("anim_blocked") or (),
            random_auto=config.get("anim_random_auto", True),
        )
    except Exception:
        return AnimationPolicy()


def _visible_names(window, names) -> list[str]:
    """菜单只列「允许播放」的动画；名单按名字匹配当前角色的素材。"""
    catalog = getattr(window, "catalog", None)
    if catalog is None:
        return list(names)
    policy = _window_policy(window)
    spec_names: dict[str, list] = {}
    for spec in getattr(catalog, "animations", ()) or ():
        spec_names.setdefault(spec.name, []).append(spec)
    visible: list[str] = []
    for name in names:
        specs = spec_names.get(name)
        if not specs or any(policy.manual_allowed(spec) for spec in specs):
            visible.append(name)
    return visible


def _name_prefix(name: str) -> str | None:
    """取第一个 ``-``/``_``/空格前的 2–6 字前缀；没有分隔符就不分组。"""
    return name_prefix(name, prefix_min=GROUP_PREFIX_MIN, prefix_max=GROUP_PREFIX_MAX)


def _group_names(names) -> list[tuple[str, list[str] | None]]:
    """按前缀分组；凑不够数量或前缀不合规的项保持平铺。"""
    return group_names_by_prefix(
        list(names),
        min_items=GROUP_MIN_ITEMS,
        prefix_min=GROUP_PREFIX_MIN,
        prefix_max=GROUP_PREFIX_MAX,
    )


def _animation_icons_enabled(window) -> bool:
    config = getattr(window, "config", None)
    if config is None:
        return True
    try:
        value = config.get("menu_animation_icons", True)
    except Exception:
        return True
    return True if value is None else bool(value)


def _spec_for(window, name: str):
    catalog = getattr(window, "catalog", None)
    if catalog is None:
        return None
    find = getattr(catalog, "find", None)
    if callable(find):
        try:
            spec = find(name, AnimatType.SINGLE)
        except Exception:
            spec = None
        if spec is not None:
            return spec
    for spec in getattr(catalog, "animations", ()) or ():
        if getattr(spec, "name", None) == name:
            return spec
    return None


def _apply_thumbnail(action, icon: QIcon) -> None:
    if icon is None or icon.isNull():
        return
    try:
        action.setIcon(icon)
    except RuntimeError:  # 菜单已销毁
        pass


def _request_thumbnail(window, action, name: str) -> None:
    if not _animation_icons_enabled(window):
        return
    spec = _spec_for(window, name)
    if spec is None:
        return
    try:
        from ..media.images import physical_side, sanitize_dpr, screen_dpr
        from ..media.thumbnails import THUMBNAIL_MAX_SIDE, ThumbnailCache
        from .icons import MENU_ICON_SIZE, fitted_icon

        ratio = sanitize_dpr(screen_dpr(window))
        # 按物理像素解码：菜单里显示的是 THUMBNAIL_MAX_SIDE 逻辑像素的小图，
        # 150%/200% 屏上不预放大就会糊。
        limit = physical_side(THUMBNAIL_MAX_SIDE, ratio)

        def apply(pixmap, target=action, dpr=ratio):
            # 动画帧是整块视频画布，直接当图标用会让角色在 18px 槽位里只剩几个
            # 像素（主分支同款问题）；必须裁透明留白后再适配槽位。
            _apply_thumbnail(target, fitted_icon(pixmap, MENU_ICON_SIZE, dpr=dpr))

        ThumbnailCache.instance().request(spec, apply, max_side=limit)
    except Exception:
        logger.debug("thumbnail request failed for %s", name, exc_info=True)


def _add_actions(submenu: QMenu, window, items) -> None:
    icon = _action_icon()
    for item in items:
        if isinstance(item, ResolvedActionEntry):
            name = item.name
            label = item.label
        else:
            name = str(item)
            label = name
        action = submenu.addAction(icon, label)
        connect_action(
            action,
            lambda _checked=False, value=name: window.play_animation(value),
        )
        _request_thumbnail(window, action, name)


def _populate_resolved_section(submenu: QMenu, window, entries) -> None:
    """首次展开时填充一个解析后的动画分类（同一子菜单只填一次）。"""
    if bool(getattr(submenu, "_petcore_populated", False)):
        return
    submenu._petcore_populated = True
    for entry in entries:
        if isinstance(entry, ResolvedSubgroupEntry):
            _add_actions(add_submenu(submenu, entry.label), window, entry.items)
        else:
            _add_actions(submenu, window, (entry,))


def _window_animation_plan(window):
    root = getattr(window, "root", None)
    if root is None:
        config = getattr(window, "config", None)
        root = getattr(config, "root", None)
    character_id = str(getattr(window, "character_id", "") or "").strip()
    if root is None or not character_id:
        return None
    try:
        return store_for(root).plan_for(character_id)
    except Exception:
        logger.debug("failed to load custom animation groups", exc_info=True)
        return None


def _populate_animations(window, menu: QMenu) -> None:
    catalog = getattr(window, "catalog", None)
    if catalog is None:
        return
    policy = _window_policy(window)
    plan = _window_animation_plan(window)
    resolved = resolve_animation_menu(catalog, policy, plan)
    for section in resolved.sections:
        submenu = add_submenu(menu, section.label)
        submenu.aboutToShow.connect(
            lambda sub=submenu, items=section.entries: _populate_resolved_section(
                sub, window, items
            )
        )
    if not resolved.sections:
        empty = menu.addAction("（无可用动画）")
        empty.setEnabled(False)


def _populate_speed(window, menu: QMenu) -> None:
    group = QActionGroup(menu)
    group.setExclusive(True)
    current = float(window.config.get("playback_speed") or 1.0)
    for index in range(10, 21):
        value = index / 10.0
        action = menu.addAction(f"{value:.1f}x")
        action.setCheckable(True)
        action.setChecked(abs(current - value) < 0.01)
        group.addAction(action)
        connect_action(action, lambda _checked=False, speed=value: window.set_playback_speed(speed))


def populate_pet_states(window, menu: QMenu) -> None:
    options = getattr(window, "pet_state_options", lambda: [])()
    current = getattr(window, "pet_state", "")
    if not options and not current:
        menu.addAction("当前角色暂无可用状态").setEnabled(False)
        return
    group = QActionGroup(menu)
    for name, label in [("", "恢复自动"), *options]:
        action = menu.addAction(label)
        action.setCheckable(True)
        action.setChecked(current == name)
        group.addAction(action)
        connect_action(action, lambda _checked=False, key=name: window.set_pet_state(key))
        if not name and options:
            menu.addSeparator()


def _populate_golden_spin(window, menu: QMenu) -> None:
    action = menu.addAction("立即回旋")
    connect_action(action, window.trigger_golden_spin)
    direct = menu.addAction("点击触发回旋")
    direct.setCheckable(True)
    direct.setChecked(bool(window.config.get("golden_spin_on_click")))
    connect_action(direct,
        lambda checked=False: window.set_config_flag("golden_spin_on_click", bool(checked))
    )
    skip = menu.addAction("点击时跳过点击动画")
    skip.setCheckable(True)
    skip.setChecked(bool(window.config.get("golden_spin_direct")))
    connect_action(skip,
        lambda checked=False: window.set_config_flag("golden_spin_direct", bool(checked))
    )


def _build_easter_egg(menu: QMenu, window) -> None:
    # 延迟 import：彩蛋行要 QWidget 相关样式，菜单模块本身保持轻量。
    from .easter_egg_entry import build_easter_egg_entry

    build_easter_egg_entry(menu, window)


def core_items(window) -> dict[str, MenuItem]:
    def populate_characters(menu: QMenu) -> None:
        group = QActionGroup(menu)
        group.setExclusive(True)
        for character in window.available_characters():
            action = menu.addAction(character.name)
            action.setCheckable(True)
            action.setChecked(character.id == window.character_id)
            group.addAction(action)
            connect_action(action,
                lambda _checked=False, cid=character.id: window.set_character(cid)
            )
        # 重命名挂在「切换角色」里面，不新增菜单项 id：菜单模板与菜单/设置
        # 一一对应的账（coverage.py）都不用动。
        menu.addSeparator()
        rename = menu.addAction("重命名当前角色…")
        connect_action(rename, lambda _checked=False: window.rename_character())

    def populate_scale(menu: QMenu) -> None:
        group = QActionGroup(menu)
        group.setExclusive(True)
        for step in SCALE_STEPS:
            action = menu.addAction(f"{round(step * 100)}%")
            action.setCheckable(True)
            action.setChecked(abs(window.state.scale - step) < 0.001)
            group.addAction(action)
            connect_action(action, lambda _checked=False, s=step: window.set_scale(s))
        menu.addSeparator()
        custom = menu.addAction("自定义大小…")
        connect_action(custom, lambda: window.open_settings("appearance"))

    def populate_animations(menu: QMenu) -> None:
        _populate_animations(window, menu)

    def populate_speed(menu: QMenu) -> None:
        _populate_speed(window, menu)

    def populate_spin(menu: QMenu) -> None:
        _populate_golden_spin(window, menu)

    def populate_ritual(menu: QMenu) -> None:
        starter = getattr(window, "start_mysterious_ritual", None)
        stopper = getattr(window, "stop_mysterious_ritual", None)
        active = bool(getattr(window, "ritual_active", lambda: False)())
        for label, mode in (
            ("随机神秘仪式", "random"),
            ("全员干饭祭典（吃东西）", "eat"),
            ("全员敲桌召唤（锤桌面）", "slam"),
        ):
            action = menu.addAction(label)
            if callable(starter):
                connect_action(action, lambda _checked=False, m=mode: starter(m))
        if active and callable(stopper):
            menu.addSeparator()
            stop_action = menu.addAction("结束神秘仪式")
            connect_action(stop_action, lambda _checked=False: stopper())

    items = {
        "animations_hub": MenuItem(
            "animations_hub", "播放动画", populate=populate_animations, icon="play", order=5
        ),
        "character": MenuItem(
            "character", "切换角色", populate=populate_characters, icon="character", order=10
        ),
        "playback_speed": MenuItem(
            "playback_speed", "播放速率", populate=populate_speed, icon="speed", order=15
        ),
        "size": MenuItem("size", "大小", populate=populate_scale, icon="size", order=20),
        # AI 对话 / 看看屏幕 / 截图提问 是 ai.chat 扩展注册的菜单项
        # （`ai.chat:open` / `ai.chat:look_screen` / `ai.chat:screen_capture`），
        # 没装扩展就不会出现；默认布局按这三个 id 把它们摆在「播放动画」下面。
        "pet_state": MenuItem(
            "pet_state", "设置状态", populate=lambda menu: populate_pet_states(window, menu),
            icon="sparkles", order=24,
        ),
        "drag_physics": MenuItem(
            "drag_physics",
            "拖动物理",
            checked=lambda: bool(window.config.get("drag_physics_enabled")),
            callback=lambda: window.toggle_config_flag("drag_physics_enabled"),
            icon="physics",
            order=25,
        ),
        "no_move": MenuItem(
            "no_move",
            "不自动移动",
            checked=lambda: bool(window.config.get("no_move")),
            callback=lambda: window.toggle_config_flag("no_move"),
            icon="pause",
            order=28,
        ),
        "keyboard_move": MenuItem(
            "keyboard_move",
            "控制移动",
            checked=lambda: bool(getattr(window, "keyboard_drive_active", False)),
            callback=lambda: window.toggle_keyboard_drive(),
            icon="pointer",
            order=29,
        ),
        "hide_pet": MenuItem(
            "hide_pet", "隐藏桌宠", callback=window.toggle_hidden, icon="hide", order=30
        ),
        "on_top": MenuItem(
            "on_top",
            "窗口置顶",
            checked=lambda: window.always_on_top,
            callback=window.toggle_always_on_top,
            icon="pin",
            order=40,
        ),
        "autostart": MenuItem(
            "autostart",
            "开机自启",
            checked=autostart_mod.is_enabled,
            callback=_toggle_autostart,
            icon="autostart",
            order=60,
        ),
        "edge_probe": MenuItem(
            "edge_probe",
            "边缘探头",
            checked=lambda: bool(window.config.get("edge_probe_enabled")),
            callback=window.toggle_edge_probe,
            icon="pointer",
            order=55,
        ),
        "return_corner": MenuItem(
            "return_corner",
            "回到右下角",
            callback=window.return_corner,
            icon="corner",
            order=70,
        ),
        "spawn_pet": MenuItem(
            "spawn_pet",
            "生小肥鱼",
            callback=getattr(window, "spawn_pet", None),
            icon="spawn",
            order=72,
        ),
        "clear_spawned_pets": MenuItem(
            "clear_spawned_pets",
            "退出子肥鱼",
            callback=getattr(window, "clear_spawned_pets", None),
            icon="clear",
            order=74,
        ),
        "mysterious_ritual": MenuItem(
            "mysterious_ritual",
            "聚众神秘仪式",
            populate=populate_ritual,
            icon="play",
            order=75,
        ),
        "golden_spin": MenuItem(
            "golden_spin", "黄金回旋", populate=populate_spin, icon="play", order=76
        ),
        "move_to_primary": MenuItem(
            "move_to_primary",
            "移到主屏",
            callback=window.move_to_primary,
            icon="screen",
            order=80,
        ),
        "dynamic_island": MenuItem(
            "dynamic_island",
            "灵动岛",
            checked=lambda: bool(window.config.get("island_enabled")),
            callback=lambda: window.toggle_dynamic_island(),
            icon="pin",
            order=27,
        ),
        "reload_mods": MenuItem(
            "reload_mods",
            "重新加载扩展",
            callback=window.reload_mods,
            icon="refresh",
            order=90,
        ),
        "api_settings": MenuItem(
            "api_settings",
            "API 与账户",
            callback=lambda: window.open_settings("api"),
            icon="network",
            order=95,
        ),
        "show_balance": MenuItem(
            "show_balance",
            "显示余额",
            callback=lambda: getattr(getattr(window, "host", None), "request_balance", lambda *_args, **_kwargs: None)(getattr(window, "slot", 0), force=True),
            icon="network",
            order=97,
        ),
        "check_update": MenuItem(
            "check_update",
            "检查更新",
            callback=lambda: getattr(getattr(window, "host", None), "check_for_updates", lambda: None)(),
            icon="refresh",
            order=98,
        ),
        "easter_egg": MenuItem(
            "easter_egg",
            "彩蛋图片",
            callback=getattr(window, "show_easter_egg", None),
            icon="play",
            order=96,
            builder=lambda menu: _build_easter_egg(menu, window),
        ),
        "open_data": MenuItem(
            "open_data", "打开数据目录", callback=window.open_data_dir, icon="folder", order=100
        ),
        "extensions_hub": MenuItem("extensions_hub", "扩展", icon="application", order=110),
        "modern_settings": MenuItem(
            "modern_settings", "桌宠设置", callback=window.open_settings, icon="settings", order=120
        ),
        "quit": MenuItem(
            "quit",
            "退出这只" if int(getattr(window, "slot", 0) or 0) else "退出",
            callback=getattr(window, "quit_from_menu", None)
            or getattr(window, "quit_app", None),
            icon="quit",
            order=140,
        ),
    }
    return items


def availability(window) -> dict[str, bool]:
    manager = getattr(getattr(window, "host", None), "pets", None)
    return {
        "autostart": autostart_mod.supported(),
        "move_to_primary": _multi_screen(),
        "spawn_pet": manager is not None,
        "clear_spawned_pets": manager is not None,
        "mysterious_ritual": manager is not None,
        "easter_egg": callable(getattr(window, "show_easter_egg", None)),
    }


def install_core_menu(model: MenuModel, window) -> tuple[set[str], set[str]]:
    items = core_items(window)
    for item in items.values():
        model.register(item)
    flags = availability(window)
    model.set_availability({item_id: flags.get(item_id, True) for item_id in items})
    registered = set(items)
    available = {item_id for item_id in items if flags.get(item_id, True)}
    return registered, available
