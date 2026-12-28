# -*- coding: utf-8 -*-
"""`petcore menu` CLI、核心目录守卫、运行期快照与外部配置热重载回归。"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from petcore.config import Config
from petcore.ctl.menu_cli import main as menu_main
from petcore.engine.menu_catalog import (
    BUILTIN_ICON_NAMES,
    BUILTIN_ICON_SET,
    CORE_MENU_ITEM_MAP,
)
from petcore.storage.menu_catalog import (
    load_effective_menu_catalog,
    menu_catalog_path,
    write_menu_catalog_snapshot,
)
from petcore.ui.app import CoreHost
from petcore.ui.menu_actions import core_items


def _run(capsys, *args: str) -> tuple[int, dict]:
    code = menu_main(list(args))
    out = capsys.readouterr().out.strip()
    return code, json.loads(out) if out else {}


def test_core_menu_catalog_matches_runtime_core_items(tmp_path: Path) -> None:
    """无头静态真值 CORE_MENU_ITEMS 必须与运行时 menu_actions.core_items() 键集 1:1 对齐。"""
    dummy_window = SimpleNamespace(
        config=Config(tmp_path),
        state=SimpleNamespace(scale=1.0),
        always_on_top=False,
        character_id="shenshen",
        slot=0,
        available_characters=lambda: (),
        set_character=lambda _cid: None,
        rename_character=lambda: None,
        set_scale=lambda _s: None,
        open_settings=lambda *_a: None,
        toggle_config_flag=lambda _k: None,
        toggle_keyboard_drive=lambda: None,
        toggle_hidden=lambda: None,
        toggle_always_on_top=lambda: None,
        toggle_edge_probe=lambda: None,
        return_corner=lambda: None,
        spawn_pet=lambda: None,
        clear_spawned_pets=lambda: None,
        move_to_primary=lambda: None,
        toggle_dynamic_island=lambda: None,
        reload_mods=lambda: None,
        show_easter_egg=lambda: None,
        open_data_dir=lambda: None,
        quit_app=lambda: None,
        trigger_golden_spin=lambda: None,
        set_playback_speed=lambda _v: None,
        set_config_flag=lambda _k, _v: None,
    )
    runtime_ids = set(core_items(dummy_window).keys())
    assert set(CORE_MENU_ITEM_MAP.keys()) == runtime_ids


def test_builtin_icon_names_match_icons_py_draw_branches() -> None:
    """BUILTIN_ICON_NAMES 必须覆盖 petcore/ui/icons.py::_draw 的全部字形分支。"""
    icons_path = Path(__file__).resolve().parents[1] / "petcore" / "ui" / "icons.py"
    tree = ast.parse(icons_path.read_text(encoding="utf-8"))
    draw_fn = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_draw"
    )
    drawn_names: set[str] = set()
    for node in ast.walk(draw_fn):
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == "name"
            and len(node.comparators) == 1
            and isinstance(node.comparators[0], ast.Constant)
            and isinstance(node.comparators[0].value, str)
        ):
            drawn_names.add(node.comparators[0].value)
    assert drawn_names == BUILTIN_ICON_SET
    assert len(BUILTIN_ICON_NAMES) == len(BUILTIN_ICON_SET)


def test_menu_catalog_snapshot_dedupes_writes_and_merges_mods(tmp_path: Path) -> None:
    entries = [
        {"id": "modern_settings", "label": "桌宠设置", "owner": "core", "icon": "settings", "order": 120},
        {"id": "my.custom:ping", "label": "自定义打招呼", "owner": "my.custom", "owner_label": "我的扩展", "icon": "sparkles", "order": 85},
    ]
    assert write_menu_catalog_snapshot(tmp_path, entries) is True
    assert menu_catalog_path(tmp_path).is_file()
    # 未变时不重复落盘（稳态 0 I/O）
    assert write_menu_catalog_snapshot(tmp_path, entries) is False

    items, meta = load_effective_menu_catalog(tmp_path)
    assert meta["snapshot_present"] is True
    by_id = {item["id"]: item for item in items}
    assert "modern_settings" in by_id
    assert "my.custom:ping" in by_id
    assert by_id["my.custom:ping"]["source"] == "runtime-snapshot"
    assert by_id["my.custom:ping"]["owner_label"] == "我的扩展"


def test_menu_cli_items_get_validate_and_system_protection(capsys, tmp_path: Path) -> None:
    write_menu_catalog_snapshot(
        tmp_path,
        [{"id": "ai.chat:open", "label": "AI 对话", "owner": "ai.chat", "owner_label": "AI 对话", "icon": "chat", "order": 20}],
    )
    code, payload = _run(capsys, "items", "--root", str(tmp_path))
    assert code == 0 and payload["ok"] is True
    ids = {item["id"] for item in payload["items"]}
    assert {"animations_hub", "modern_settings", "quit", "ai.chat:open"} <= ids
    assert "sparkles" in payload["builtin_icons"]

    code, payload = _run(capsys, "get", "--root", str(tmp_path))
    assert code == 0 and payload["source"] == "default" and payload["customized"] is False

    # 默认禁止隐藏受保护系统项
    code, payload = _run(capsys, "set-visible", "quit", "false", "--root", str(tmp_path))
    assert code == 1 and payload["ok"] is False and "受保护" in payload["error"]

    # 显式 --allow-hide-system 放行（dry-run 不落盘）
    code, payload = _run(
        capsys, "set-visible", "quit", "false", "--allow-hide-system", "--dry-run", "--root", str(tmp_path)
    )
    assert code == 0 and payload["dry_run"] is True
    assert Config.load(tmp_path, persist=False).get("menu_layout") is None

    # 拒绝 2 层子菜单与重复 action
    bad_depth = {
        "schema_version": 1,
        "layout_id": "petcore-default-v1",
        "nodes": [
            {
                "type": "submenu",
                "id": "outer",
                "label": "外层",
                "children": [{"type": "submenu", "id": "inner", "label": "内层", "children": []}],
            },
            {"type": "action", "id": "modern_settings", "visible": True},
            {"type": "action", "id": "quit", "visible": True},
        ],
    }
    code, payload = _run(
        capsys, "validate", "--payload", json.dumps(bad_depth), "--root", str(tmp_path)
    )
    assert code == 1 and any("嵌套" in err for err in payload["errors"])

    bad_dup = {
        "schema_version": 1,
        "layout_id": "petcore-default-v1",
        "nodes": [
            {"type": "action", "id": "modern_settings", "visible": True},
            {"type": "action", "id": "modern_settings", "visible": True},
            {"type": "action", "id": "quit", "visible": True},
        ],
    }
    code, payload = _run(
        capsys, "validate", "--payload", json.dumps(bad_dup), "--root", str(tmp_path)
    )
    assert code == 1 and any("重复" in err for err in payload["errors"])


def test_menu_cli_atomic_editing_workflow_and_reset(capsys, tmp_path: Path) -> None:
    # 新建顶层子菜单
    code, payload = _run(
        capsys, "add-submenu", "常用快捷", "--id", "user.fav", "--icon", "sparkles", "--after", "animations_hub", "--root", str(tmp_path)
    )
    assert code == 0 and payload["created_submenu_id"] == "user.fav"

    # 把 character 移进新建子菜单并重命名、换图标
    code, payload = _run(
        capsys, "move", "character", "--parent", "user.fav", "--root", str(tmp_path)
    )
    assert code == 0
    code, payload = _run(
        capsys, "rename", "character", "换皮肤", "--root", str(tmp_path)
    )
    assert code == 0
    code, payload = _run(
        capsys, "set-icon", "user.fav", "pet", "--root", str(tmp_path)
    )
    assert code == 0

    # 不能把子菜单移入另一个子菜单
    code, payload = _run(
        capsys, "move", "pet_controls", "--parent", "user.fav", "--root", str(tmp_path)
    )
    assert code == 1 and "最多一层" in payload["error"]

    # 插入分割线
    code, payload = _run(
        capsys, "add-separator", "--parent", "user.fav", "--root", str(tmp_path)
    )
    assert code == 0 and payload["created_separator_id"]

    # 动作节点不可删除
    code, payload = _run(capsys, "remove-node", "character", "--root", str(tmp_path))
    assert code == 1 and "不可删除" in payload["error"]

    # 删除自定义子菜单默认把子动作安全放回顶层
    code, payload = _run(capsys, "remove-node", "user.fav", "--root", str(tmp_path))
    assert code == 0 and "character" in payload["evacuated_actions"]

    # 复读验证仍可解析
    code, payload = _run(
        capsys, "get", "--resolved", "--include-hidden", "--root", str(tmp_path)
    )
    assert code == 0 and payload["customized"] is True
    assert payload["resolved"]["source"] == "user"

    # 重置恢复出厂默认
    code, payload = _run(capsys, "reset", "--root", str(tmp_path))
    assert code == 0
    assert Config.load(tmp_path, persist=False).get("menu_layout") is None


def test_external_menu_edit_triggers_host_menu_and_tray_reload(capsys, tmp_path: Path) -> None:
    """经 petcore menu 改完 config.json 后，CoreHost._check_external_config 自动重刷菜单与托盘。"""
    class _FakeHost:
        _config_signature = CoreHost._config_signature
        _check_external_config = CoreHost._check_external_config

        def __init__(self, root: Path) -> None:
            self.root = root
            self.config = Config(root)
            self.config.save()
            self.pets = None
            self.window = None
            self.settings_dialog = None
            self.menu_reloads = 0
            self.tray_refreshes = 0
            self.tray = SimpleNamespace(refresh=self._tray_refresh)

        def _tray_refresh(self) -> None:
            self.tray_refreshes += 1

        def apply_live_settings(self) -> None:
            pass

        def reload_menu(self) -> None:
            self.menu_reloads += 1

    host = _FakeHost(tmp_path)
    host._config_watch_sig = host._config_signature()

    code, _payload = _run(capsys, "rename", "animations_hub", "动作库", "--root", str(tmp_path))
    assert code == 0

    host._check_external_config()
    assert host.menu_reloads == 1
    assert host.tray_refreshes == 1
    assert isinstance(host.config.get("menu_layout"), dict)
