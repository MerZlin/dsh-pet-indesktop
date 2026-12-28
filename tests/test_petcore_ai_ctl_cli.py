# -*- coding: utf-8 -*-
"""统一 AI 控制面（ai / catalog / anim-groups / settings 增强 / cli 安全路由）端到端测试。"""

from __future__ import annotations

import json
from pathlib import Path

from petcore.cli import main as root_cli_main
from petcore.config import Config
from petcore.settings_cli import main as settings_main
from petcore.settings_schema import spec_for


def _run_root(capsys, *args: str) -> tuple[int, dict]:
    code = root_cli_main(list(args))
    text = capsys.readouterr().out.strip()
    return code, json.loads(text) if text else {}


def _run_settings(capsys, *args: str) -> tuple[int, dict]:
    code = settings_main(list(args))
    text = capsys.readouterr().out.strip()
    return code, json.loads(text) if text else {}


def test_ai_surface_paths_status_and_export(capsys, tmp_path: Path) -> None:
    code, payload = _run_root(capsys, "ai", "surface", "--root", str(tmp_path))
    assert code == 0 and payload["ok"] is True
    domains = {item["domain"] for item in payload["domains"]}
    assert {"ai", "settings", "catalog", "anim-groups", "menu", "mods", "autostart"} <= domains
    assert payload["read_only_boundaries"]

    code, single = _run_root(
        capsys, "ai", "surface", "--domain", "anim-groups", "--root", str(tmp_path)
    )
    assert code == 0 and len(single["domains"]) == 1

    code, bad = _run_root(
        capsys, "ai", "surface", "--domain", "nope", "--root", str(tmp_path)
    )
    assert code == 1 and bad["ok"] is False

    code, paths_res = _run_root(capsys, "ai", "paths", "--root", str(tmp_path))
    assert code == 0 and paths_res["paths"]["animation_groups"].endswith("animation-groups.json")

    code, status_res = _run_root(capsys, "ai", "status", "--root", str(tmp_path))
    assert code == 0 and status_res["ok"] is True and status_res["character_count"] >= 1

    export_file = tmp_path / "exported-surface.json"
    code, exp_res = _run_root(
        capsys, "ai", "export", str(export_file), "--root", str(tmp_path)
    )
    assert code == 0 and exp_res["ok"] is True and export_file.is_file()
    exported = json.loads(export_file.read_text(encoding="utf-8"))
    assert exported["schema"] == 1


def test_catalog_and_anim_groups_full_cli_round_trip(capsys, tmp_path: Path) -> None:
    code, chars = _run_root(capsys, "catalog", "characters", "--root", str(tmp_path))
    assert code == 0 and chars["count"] >= 1
    first_char = chars["characters"][0]["id"]

    code, anims = _run_root(
        capsys, "catalog", "animations", "--character", first_char, "--root", str(tmp_path)
    )
    assert code == 0 and anims["ok"] is True
    sample_anim = anims["animations"][0]["name"] if anims["animations"] else "demo_anim"
    sample_cat = anims["animations"][0]["menu_category"] if anims["animations"] else "random"

    # schema 可读
    code, schema = _run_root(capsys, "anim-groups", "schema", "--root", str(tmp_path))
    assert code == 0 and schema["schema_version"] == 1

    # dry-run 不落盘
    code, dry = _run_root(
        capsys,
        "anim-groups",
        "upsert-group",
        sample_cat,
        "fav_group",
        "--label",
        "精选分组",
        "--items",
        sample_anim,
        "--character",
        first_char,
        "--dry-run",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and dry["dry_run"] is True
    assert not (tmp_path / "animation-groups.json").exists()

    # 正式写入分组与别名 + 置顶分组
    code, applied = _run_root(
        capsys,
        "anim-groups",
        "upsert-group",
        sample_cat,
        "fav_group",
        "--label",
        "精选分组",
        "--items",
        sample_anim,
        "--character",
        first_char,
        "--root",
        str(tmp_path),
    )
    assert code == 0 and applied["summary"]["group_count"] == 1

    code, aliased = _run_root(
        capsys,
        "anim-groups",
        "set-alias",
        sample_anim,
        "我的专属动作名",
        "--character",
        first_char,
        "--root",
        str(tmp_path),
    )
    assert code == 0 and aliased["summary"]["alias_count"] == 1

    code, pinned = _run_root(
        capsys,
        "anim-groups",
        "pin-group",
        "top_fav",
        "--label",
        "置顶收藏",
        "--items",
        sample_anim,
        "--character",
        first_char,
        "--root",
        str(tmp_path),
    )
    assert code == 0 and pinned["summary"]["pinned_count"] == 1

    # catalog animations 反映最新别名与实际菜单路径
    code, anims2 = _run_root(
        capsys,
        "catalog",
        "animations",
        "--character",
        first_char,
        "--query",
        "我的专属动作名",
        "--root",
        str(tmp_path),
    )
    assert code == 0
    if anims["animations"]:
        assert anims2["count"] >= 1
        assert anims2["animations"][0]["display_label"] == "我的专属动作名"
        assert any("置顶收藏 / 我的专属动作名" in p for p in anims2["animations"][0]["effective_menu_paths"])

    # --out 输出到文件（Windows --windowed 冻结包模式必用路径）
    out_file = tmp_path / "preview.json"
    code = root_cli_main(
        ["--root", str(tmp_path), "catalog", "menu-preview", "--character", first_char, "--out", str(out_file)]
    )
    _ = capsys.readouterr()
    assert code == 0 and out_file.is_file()
    preview_data = json.loads(out_file.read_text(encoding="utf-8"))
    assert preview_data["ok"] is True

    # export + reset + import 闭环
    exp_path = tmp_path / "share-plan.json"
    code, _ = _run_root(
        capsys, "anim-groups", "export", str(exp_path), "--character", first_char, "--root", str(tmp_path)
    )
    assert code == 0 and exp_path.is_file()

    code, rst = _run_root(
        capsys, "anim-groups", "reset", "--character", first_char, "--root", str(tmp_path)
    )
    assert code == 0 and rst["cleared"] is True

    code, imp = _run_root(
        capsys, "anim-groups", "import", "--file", str(exp_path), "--character", first_char, "--root", str(tmp_path)
    )
    assert code == 0 and imp["summary"]["group_count"] == 1 and imp["summary"]["alias_count"] == 1


def test_first_positional_routing_avoids_option_value_collisions(capsys, tmp_path: Path) -> None:
    """`petcore settings list --query menu` 绝不能被误路由到 `menu` 子命令。"""
    code, payload = _run_root(
        capsys, "settings", "list", "--query", "menu", "--root", str(tmp_path)
    )
    assert code == 0 and "settings" in payload
    assert any(item["key"] == "menu_layout" for item in payload["settings"])

    # `petcore menu rename ai_hub ai` 绝不能被误路由到 `ai` 子命令
    code, payload = _run_root(
        capsys, "menu", "rename", "ai_hub", "ai", "--dry-run", "--root", str(tmp_path)
    )
    assert code == 0 and payload["node_id"] == "ai_hub" and payload["alias"] == "ai"


def test_settings_enhancements_value_file_dry_run_managed_by_and_batch_rollback(
    capsys, tmp_path: Path
) -> None:
    # managed_by & value_hint 元数据
    menu_spec = spec_for("menu_layout")
    assert menu_spec is not None and menu_spec.managed_by == "petcore menu"
    facing_spec = spec_for("anim_facing_groups")
    assert facing_spec is not None and facing_spec.value_hint

    # 尝试 settings set menu_layout 给出专用命令指引
    code, err_payload = _run_settings(
        capsys, "set", "menu_layout", "{}", "--root", str(tmp_path)
    )
    assert code == 1 and "petcore menu" in err_payload["error"]

    # --value-file + --dry-run
    lines_file = tmp_path / "lines.json"
    lines_file.write_text(json.dumps(["你好呀", "今天也要开心"], ensure_ascii=False), encoding="utf-8")
    code, dry_res = _run_settings(
        capsys,
        "set",
        "click_talk_texts",
        "--value-file",
        str(lines_file),
        "--dry-run",
        "--root",
        str(tmp_path),
    )
    assert code == 0 and dry_res["dry_run"] is True
    assert not (tmp_path / "config.json").exists()

    code, set_res = _run_settings(
        capsys,
        "set",
        "click_talk_texts",
        "--value-file",
        str(lines_file),
        "--root",
        str(tmp_path),
    )
    assert code == 0 and set_res["applied"] == ["你好呀", "今天也要开心"]

    # settings batch 含任一非法键时整批回滚不写盘
    bad_batch = {
        "changes": [
            {"key": "scale", "value": 1.5},
            {"key": "no_such_key", "value": 1},
        ]
    }
    code, fail_batch = _run_settings(
        capsys, "batch", "--payload", json.dumps(bad_batch), "--root", str(tmp_path)
    )
    assert code == 1 and fail_batch["ok"] is False and len(fail_batch["errors"]) == 1
    assert Config.load(tmp_path, persist=False).get("scale") != 1.5

    # settings batch 正常多槽位原子提交
    ok_batch = {
        "changes": [
            {"key": "scale", "value": 1.4, "slot": 0},
            {"key": "drag_lean_strength", "value": 45, "slot": 1},
            {"key": "chat_layout", "value": "phone", "slot": 1},
        ]
    }
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(ok_batch), encoding="utf-8")
    code, ok_res = _run_settings(
        capsys, "batch", "--file", str(batch_file), "--root", str(tmp_path)
    )
    assert code == 0 and ok_res["count"] == 3
    assert Config.load(tmp_path, persist=False).get("scale") == 1.4
    assert Config.load(tmp_path, persist=False).get("chat_layout") == "phone"
    assert Config.load(tmp_path, filename="config-pet-1.json", persist=False).get("drag_lean_strength") == 45
