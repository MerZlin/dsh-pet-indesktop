"""``petcore ai``：统一 AI 控制面的自发现清单、路径总览与状态摘要（零 Qt）。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from .. import __version__, paths
from ..api.store import ApiStore
from ..engine.animation_groups import (
    ANIMATION_GROUPS_SCHEMA_VERSION,
    STANDARD_CATEGORIES,
    VALID_CATEGORY_MODES,
    VALID_UNGROUPED_MODES,
)
from ..engine.menu_catalog import BUILTIN_ICON_NAMES, SYSTEM_PROTECTED_IDS
from ..interop.memory import MemoryStore
from ..mods import meme_images
from ..settings_schema import SETTINGS
from ..storage.animation_groups import animation_groups_path, store_for
from ..storage.menu_catalog import load_effective_menu_catalog, menu_catalog_path
from ..storage.personas import PersonaStore
from ..storage.todos import peek_state as peek_todo_state
from . import common

SURFACE_SCHEMA_VERSION = 1

READ_ONLY_BOUNDARIES: tuple[dict[str, str], ...] = (
    {
        "area": "credentials_keyring",
        "reason": "API Key、B 站 SESSDATA、QQ Token 等凭据只存系统钥匙串，绝不经 CLI 读写或回显。",
    },
    {
        "area": "runtime_window_state",
        "reason": "active_pets、positions、rx/ry/body_rx/body_ry/pos_x/pos_y/island_x/island_y 为运行态几何与窗口状态，保持只读。",
    },
    {
        "area": "packaged_media_files",
        "reason": "不修改角色包原始视频/WebP 文件名、GraphType 语义或随包只读目录（内置人格预设与内置彩蛋图）；用户自定义分别落在 animation-groups.json、personas/ 与 meme-overrides.json。",
    },
)

LIVE_RELOAD_POLICY: dict[str, str] = {
    "config_json": "应用每 2 秒自动检测 config.json / config-pet-N.json 外部变更并热生效；设置窗口打开期间延后，关闭后生效。",
    "menu_layout": "通过 petcore menu 修改后随 config.json 2 秒内热重载，下次右键打开菜单即刻体现。",
    "animation_groups": "写入 animation-groups.json 后按文件签名懒加载，下次右键打开「播放动画」即时生效（无需重启）。",
    "personas": "ai.chat 按用户人格卡目录与文件签名缓存，下一轮对话即时生效；包内预设永不被修改。",
    "todos": "reminder.todo 按文件签名热刷新 todo-slot-N-v2.json，下次提醒轮询（≤15s）或打开待办面板即时生效。",
    "memory": "MemoryStore 每次检索/渲染均直读最新 card.json，CLI 写入后下一轮对话即时可见。",
    "memes": "ai.chat 按 manifest 与 meme-overrides.json 文件签名缓存，打标后下一轮表情包对话即时生效。",
    "api_services": "ApiStore 纳入应用 2 秒外部配置检测，修改 api.json 后 2 秒内热重载并清空余额缓存（设置窗打开时延后）。",
    "restart_required_keys": "settings describe 中 restart_required=true 的键需重启桌宠后生效。",
}


def domain_specs() -> list[dict[str, Any]]:
    """当前可用控制面域的机器可读描述（Phase 1 + Phase 2 全域闭环）。"""
    return [
        {
            "domain": "ai",
            "status": "available",
            "summary": "控制面自发现入口：列出所有可用接口、数据路径、运行摘要与导出清单。",
            "commands": [
                {"name": "petcore ai surface", "args": "[--domain <name>] [--out <file>]", "mutates": False},
                {"name": "petcore ai paths", "args": "[--out <file>]", "mutates": False},
                {"name": "petcore ai status", "args": "[--out <file>]", "mutates": False},
                {"name": "petcore ai export", "args": "[path] [--out <file>]", "mutates": True},
            ],
        },
        {
            "domain": "settings",
            "status": "available",
            "summary": "读写 config.json / config-pet-N.json 中的全部用户偏好键（支持单键、文件传参、干跑与多键原子批改）。",
            "key_count": len(SETTINGS),
            "commands": [
                {"name": "petcore settings list", "args": "[--scope global|pet] [--query <text>] [--writable] [--json] [--out <file>]", "mutates": False},
                {"name": "petcore settings describe", "args": "<key> [--out <file>]", "mutates": False},
                {"name": "petcore settings get", "args": "<key> [--slot <N>] [--out <file>]", "mutates": False},
                {"name": "petcore settings set", "args": "<key> [<value> | --value-file <path>] [--slot <N>] [--force] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore settings batch", "args": "(--file <json> | --payload <json>) [--slot <N>] [--force] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore settings export", "args": "[path] [--out <file>]", "mutates": True},
                {"name": "petcore settings path", "args": "[--out <file>]", "mutates": False},
            ],
        },
        {
            "domain": "catalog",
            "status": "available",
            "summary": "只读查询已安装角色、完整动画清单（含策略开关与实际菜单路径）及「播放动画」最终菜单预览。",
            "commands": [
                {"name": "petcore catalog characters", "args": "[--out <file>]", "mutates": False},
                {"name": "petcore catalog animations", "args": "[--character <id> | --slot <N>] [--category <cat>] [--query <text>] [--out <file>]", "mutates": False},
                {"name": "petcore catalog menu-preview", "args": "[--character <id> | --slot <N>] [--out <file>]", "mutates": False},
            ],
        },
        {
            "domain": "anim-groups",
            "status": "available",
            "summary": "按角色 ID 自定义「播放动画」菜单分组（含随机动作子菜单分类、显示别名、置顶收藏分组、分类排序/重命名/隐藏），不改原始素材文件名。",
            "storage": "animation-groups.json",
            "schema_version": ANIMATION_GROUPS_SCHEMA_VERSION,
            "modes": list(VALID_CATEGORY_MODES),
            "ungrouped_modes": list(VALID_UNGROUPED_MODES),
            "standard_categories": [
                {"id": cid, "label": label} for cid, label in STANDARD_CATEGORIES
            ],
            "commands": [
                {"name": "petcore anim-groups get", "args": "[--character <id> | --slot <N>] [--with-preview] [--out <file>]", "mutates": False},
                {"name": "petcore anim-groups schema", "args": "[--out <file>]", "mutates": False},
                {"name": "petcore anim-groups validate", "args": "(--file <json> | --payload <json>) [--character <id> | --slot <N>] [--out <file>]", "mutates": False},
                {"name": "petcore anim-groups set", "args": "(--file <json> | --payload <json>) [--character <id> | --slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups set-category", "args": "<category> --mode <auto|flat|prefix|custom> [--ungrouped <other|flat|auto_prefix|hide>] [--ungrouped-label <str>] [--character <id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups upsert-group", "args": "<category> <group_id> --label <str> [--items <csv_or_json> | --items-file <path>] [--prefixes <csv>] [--keywords <csv>] [--position <int>] [--character <id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups remove-group", "args": "<category> <group_id> [--character <id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups set-alias", "args": "<anim_name> <display_label> [--character <id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups pin-group", "args": "<group_id> --label <str> [--items <csv_or_json> | --items-file <path>] [--position <int>] [--character <id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups unpin-group", "args": "<group_id> [--character <id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups set-category-meta", "args": "<category> [--label <str>] [--hidden true|false] [--character <id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups set-category-order", "args": "<csv_or_json> [--character <id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups export", "args": "[--character <id> | --slot <N>] [--out <file>]", "mutates": False},
                {"name": "petcore anim-groups import", "args": "--file <json> [--character <id> | --slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore anim-groups reset", "args": "[--character <id> | --slot <N> | --all] [--dry-run] [--out <file>]", "mutates": True},
            ],
        },
        {
            "domain": "menu",
            "status": "available",
            "summary": "右键菜单自定义编排：查询已注册核心/扩展菜单项与合法图标、校验布局树、支持高阶原子操作与整树替换（默认保护桌宠设置与退出项）。",
            "storage": "config.json::menu_layout",
            "protected_ids": sorted(SYSTEM_PROTECTED_IDS),
            "builtin_icons": list(BUILTIN_ICON_NAMES),
            "commands": [
                {"name": "petcore menu items", "args": "[--owner <id>] [--query <text>] [--out <file>]", "mutates": False},
                {"name": "petcore menu get", "args": "[--resolved] [--include-hidden] [--out <file>]", "mutates": False},
                {"name": "petcore menu validate", "args": "(--file <json> | --payload <json>) [--allow-hide-system] [--out <file>]", "mutates": False},
                {"name": "petcore menu set", "args": "(--file <json> | --payload <json>) [--allow-hide-system] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore menu set-visible", "args": "<node_id> <true|false> [--allow-hide-system] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore menu rename", "args": "<node_id> <alias> [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore menu set-icon", "args": "<node_id> <icon_spec> [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore menu add-submenu", "args": "<label> [--id <id>] [--icon <spec>] [--after <node_id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore menu add-separator", "args": "[--parent <root|submenu_id>] [--after <node_id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore menu remove-node", "args": "<node_id> [--no-evacuate] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore menu move", "args": "<node_id> [--parent <root|submenu_id>] [--index <int> | --before <id> | --after <id>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore menu reset", "args": "[--dry-run] [--out <file>]", "mutates": True},
            ],
        },
        {
            "domain": "persona",
            "status": "available",
            "summary": "管理 AI 人格卡：查询内置与用户人格、新建/编辑/覆盖内置预设、还原默认、删除及切换 ai_persona（绝不修改随包只读预设）。",
            "storage": "feature-data/ai.chat/personas/*.json",
            "commands": [
                {"name": "petcore persona list", "args": "[--source all|builtin|user|overridden] [--query <text>] [--include-prompt] [--out <file>]", "mutates": False},
                {"name": "petcore persona get", "args": "<id> [--out <file>]", "mutates": False},
                {"name": "petcore persona create", "args": "[--id <id>] --name <str> (--prompt <str> | --prompt-file <path> | --file <json>) [--description <str>] [--activate] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore persona update", "args": "<id> [--name <str>] [--description <str>] [--prompt <str> | --prompt-file <path> | --file <json>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore persona delete", "args": "<id> [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore persona reset", "args": "<id> [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore persona activate", "args": "<id> [--dry-run] [--out <file>]", "mutates": True},
            ],
        },
        {
            "domain": "todo",
            "status": "available",
            "summary": "按宠 slot 管理 v2 待办事项与一次性/每日定时提醒（含下次提醒预览、归档与开关）。",
            "storage": "feature-data/reminder.todo/todo-slot-N-v2.json",
            "commands": [
                {"name": "petcore todo list", "args": "[--slot <N>] [--include-archived] [--enabled-only] [--out <file>]", "mutates": False},
                {"name": "petcore todo add", "args": "[<title>] [--kind none|once|daily] [--date YYYY-MM-DD] [--time HH:MM] [--disabled] [--file <json>] [--slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore todo update", "args": "<id> [--title <str>] [--kind none|once|daily] [--date YYYY-MM-DD] [--time HH:MM] [--enabled true|false] [--archived true|false] [--slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore todo toggle", "args": "<id> [--enabled true|false] [--slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore todo archive", "args": "<id> [--unarchive] [--slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore todo delete", "args": "<id> [--slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore todo next", "args": "[--slot <N>] [--lead-minutes <int>] [--out <file>]", "mutates": False},
            ],
        },
        {
            "domain": "memory",
            "status": "available",
            "summary": "管理按角色隔离的 AI 长期记忆卡（只读检索、新增、编辑、软删除/恢复、保守整理与导出，严格拒收密钥）。",
            "storage": "interop/memory/<character>/card.json",
            "commands": [
                {"name": "petcore memory list", "args": "[--character <id> | --slot <N>] [--scope pet|dsh|qq|shared] [--limit <N>] [--include-superseded] [--include-replies] [--out <file>]", "mutates": False},
                {"name": "petcore memory search", "args": "<query> [--character <id> | --slot <N>] [--scope pet|dsh|qq|shared] [--limit <N>] [--out <file>]", "mutates": False},
                {"name": "petcore memory add", "args": "[<text> | --text-file <path>] [--scope pet|dsh|qq|shared] [--importance 1..100] [--pinned true|false] [--character <id> | --slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore memory update", "args": "<entry_id> [--text <str> | --text-file <path>] [--importance 1..100] [--pinned true|false] [--scope <scope>] [--character <id> | --slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore memory delete", "args": "<entry_id> [--character <id> | --slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore memory restore", "args": "<entry_id> [--character <id> | --slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore memory tidy", "args": "[--character <id> | --slot <N>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore memory stats", "args": "[--character <id> | --slot <N>] [--out <file>]", "mutates": False},
                {"name": "petcore memory export", "args": "[--character <id> | --slot <N>] [--out <file>]", "mutates": False},
            ],
        },
        {
            "domain": "meme",
            "status": "available",
            "summary": "为彩蛋/表情包图库批量设置 caption/tags/keywords 元数据（内置图库写侧边覆盖文件 meme-overrides.json，绝不改图片文件）。",
            "storage": "meme-overrides.json 或 <easter_egg_image_dir>/meme-manifest.json",
            "commands": [
                {"name": "petcore meme list", "args": "[--dir <path>] [--query <text>] [--untagged-only] [--limit <N>] [--out <file>]", "mutates": False},
                {"name": "petcore meme set-meta", "args": "<file> [--caption <str>] [--tags <csv_or_json>] [--keywords <csv_or_json>] [--dir <path>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore meme batch-meta", "args": "(--file <json> | --payload <json>) [--dir <path>] [--replace] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore meme remove-meta", "args": "<file> [--dir <path>] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore meme validate", "args": "[--file <json> | --payload <json>] [--dir <path>] [--out <file>]", "mutates": False},
            ],
        },
        {
            "domain": "api-service",
            "status": "available",
            "summary": "管理 api.json 中的非密钥 API 服务规格与预设（严禁接收/存储/回显 API Key，仅报告布尔值 has_key）。",
            "storage": "api.json",
            "commands": [
                {"name": "petcore api-service presets", "args": "[--out <file>]", "mutates": False},
                {"name": "petcore api-service list", "args": "[--out <file>]", "mutates": False},
                {"name": "petcore api-service get", "args": "<service_id> [--out <file>]", "mutates": False},
                {"name": "petcore api-service upsert", "args": "<service_id> [--preset <id>] [--name <str>] [--base-url <url>] [--model <str>] [--vision-model <str>] [--timeout <int>] [--file <json>] [--activate] [--dry-run] [--out <file>]", "mutates": True},
                {"name": "petcore api-service delete", "args": "<service_id> [--dry-run] [--out <file>]", "mutates": True},
            ],
        },
        {
            "domain": "pets",
            "status": "available",
            "summary": "多宠 slot 只读视图与单宠配置/待办/记忆/分组状态汇总（窗口增减仍由桌宠主程序控制）。",
            "commands": [
                {"name": "petcore pets list", "args": "[--include-inactive] [--out <file>]", "mutates": False},
                {"name": "petcore pets info", "args": "[--slot <N>] [--out <file>]", "mutates": False},
            ],
        },
        {
            "domain": "mods",
            "status": "available",
            "summary": "扩展包发现、校验、启停、安装与卸载（已有 CLI）。",
            "commands": [
                {"name": "petcore mods list", "args": "[--root <dir>]", "mutates": False},
                {"name": "petcore mods validate", "args": "<pack_dir>", "mutates": False},
                {"name": "petcore mods enable", "args": "<mod_id> [--root <dir>]", "mutates": True},
                {"name": "petcore mods disable", "args": "<mod_id> [--root <dir>]", "mutates": True},
                {"name": "petcore mods install", "args": "<pack_dir_or_zip> [--root <dir>]", "mutates": True},
                {"name": "petcore mods remove", "args": "<mod_id> [--root <dir>]", "mutates": True},
                {"name": "petcore mods doctor", "args": "[--root <dir>]", "mutates": False},
            ],
        },
        {
            "domain": "autostart",
            "status": "available",
            "summary": "查询与切换系统开机自启（全局生效）。",
            "commands": [
                {"name": "petcore autostart status", "args": "[--root <dir>]", "mutates": False},
                {"name": "petcore autostart on", "args": "[--root <dir>]", "mutates": True},
                {"name": "petcore autostart off", "args": "[--root <dir>]", "mutates": True},
            ],
        },
        {
            "domain": "mcp",
            "status": "available",
            "summary": "基于 surface 注册表自动映射的薄封装 stdio MCP Server（零 Qt、零端口，供 Claude Desktop / Cursor / Antigravity 免 Shell 调用全部控制面工具）。",
            "commands": [
                {"name": "petcore mcp", "args": "[--root <dir>] [--read-only]", "mutates": False},
                {"name": "petcore mcp --describe", "args": "[--root <dir>] [--read-only] [--out <file>]", "mutates": False},
            ],
        },
    ]


PLANNED_DOMAINS: tuple[dict[str, str], ...] = ()


def data_paths_payload(root: Path) -> dict[str, str]:
    root = Path(root)
    return {
        "data_root": str(root),
        "cache_root": str(paths.cache_root() or root),
        "config": str(root / "config.json"),
        "pet_configs": str(root / "config-pet-N.json"),
        "settings_schema": str(root / "settings-schema.json"),
        "ai_surface": str(root / "ai-surface.json"),
        "animation_groups": str(animation_groups_path(root)),
        "menu_catalog": str(menu_catalog_path(root)),
        "api_services": str(root / "api.json"),
        "meme_overrides": str(meme_images.overrides_path(root)),
        "mods_dir": str(root / "mods"),
        "personas_dir": str(paths.feature_data_dir(root, "ai.chat") / "personas"),
        "memory_dir": str(root / "interop" / "memory"),
        "todos_dir": str(paths.feature_data_dir(root, "reminder.todo")),
    }


def build_surface_payload(
    root: Path,
    *,
    domain_filter: str | None = None,
) -> dict[str, Any]:
    domains = domain_specs()
    if domain_filter:
        key = str(domain_filter).strip().lower()
        domains = [item for item in domains if item["domain"] == key]
    return {
        "ok": True,
        "schema": SURFACE_SCHEMA_VERSION,
        "app_version": __version__,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "conventions": {
            "global_flags": ["--root <dir>", "--portable", "--instance <name>", "--out <file>"],
            "file_input": "复杂 JSON 或中文列表优先使用 --file <path> 或 --value-file <path>，避免命令行引号转义问题。",
            "dry_run": "写操作支持 --dry-run，只校验并输出预览结果，不写磁盘。",
            "windowed_exe_note": "Windows 打包版（dsh-pet-core.exe）无控制台 stdout，请始终带 --out <file> 读取 JSON 输出。",
        },
        "paths": data_paths_payload(root),
        "live_reload": dict(LIVE_RELOAD_POLICY),
        "read_only_boundaries": list(READ_ONLY_BOUNDARIES),
        "domains": domains,
        "planned_domains": list(PLANNED_DOMAINS),
    }


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore ai",
        description="petcore 统一 AI 控制面自发现入口。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    surf = sub.add_parser("surface", help="输出全部可用控制面接口与规范", parents=[base])
    surf.add_argument("--domain", default=None)

    sub.add_parser("paths", help="输出数据根目录与全部关键文件路径", parents=[base])
    sub.add_parser("status", help="输出桌宠角色、菜单与素材分组的只读全景摘要", parents=[base])

    exp = sub.add_parser("export", help="导出 ai-surface.json 能力清单", parents=[base])
    exp.add_argument("path", nargs="?")
    return parser


def _cmd_surface(args: argparse.Namespace, root: Path) -> int:
    payload = build_surface_payload(root, domain_filter=getattr(args, "domain", None))
    if getattr(args, "domain", None) and not payload["domains"]:
        return common.fail(f"未知域：{args.domain}", args)
    return common.emit(payload, args)


def _cmd_paths(args: argparse.Namespace, root: Path) -> int:
    return common.emit({"ok": True, "paths": data_paths_payload(root)}, args)


def _cmd_status(args: argparse.Namespace, root: Path) -> int:
    global_cfg = common.load_config(root, 0, persist=False)
    specs, diagnostics = common.load_all_characters(
        root, global_cfg, common.extra_mod_dirs(args)
    )
    slot_chars = common.active_slots_and_characters(root, global_cfg)
    group_store = store_for(root)
    saved_layout = global_cfg.get("menu_layout")
    menu_items, menu_meta = load_effective_menu_catalog(
        root,
        saved_layout=saved_layout if isinstance(saved_layout, dict) else None,
    )
    pets = [
        {
            "slot": slot,
            "character": char_id,
            "character_alias": global_cfg.character_alias(char_id),
            "config_file": str(common.config_file_path(root, slot)),
        }
        for slot, char_id in sorted(slot_chars.items())
    ]
    persona_store = PersonaStore.for_data_root(root, extra_mod_dirs=common.extra_mod_dirs(args))
    api_store = ApiStore(root)
    active_char = slot_chars.get(0, "") or "default"
    mem_stats = MemoryStore(root / "interop" / "memory", active_char).stats()
    try:
        todo_state, todo_v2 = peek_todo_state(
            paths.feature_data_dir(root, "reminder.todo"),
            0,
            legacy=global_cfg.get("todo_items") or [],
        )
        todo_items = todo_state.get("items") or []
    except (OSError, ValueError, TypeError):
        todo_items, todo_v2 = [], False
    meme_dir = meme_images.directory(global_cfg.get("easter_egg_image_dir", ""))
    meme_files = meme_images.scan_image_files(meme_dir)
    meme_meta = meme_images.read_metadata_map(
        meme_dir, override_path=meme_images.overrides_path(root)
    )
    payload = {
        "ok": True,
        "schema": SURFACE_SCHEMA_VERSION,
        "app_version": __version__,
        "data_root": str(root),
        "pets": pets,
        "character_count": len(specs),
        "animation_groups": {
            "path": str(animation_groups_path(root)),
            "customized_characters": group_store.customized_characters(),
            "active_character_summary": group_store.summary_for(slot_chars.get(0, "")),
        },
        "menu": {
            "customized": isinstance(saved_layout, dict),
            "item_count": len(menu_items),
            **menu_meta,
        },
        "personas": {
            "active": str(global_cfg.get("ai_persona") or ""),
            "total": len(persona_store.load_all()),
            "user_count": len(persona_store.user_presets()),
        },
        "todos_slot0": {
            "v2_exists": todo_v2,
            "total": len(todo_items),
            "active": sum(1 for x in todo_items if not x.get("archived")),
        },
        "memory_active": {
            "character": active_char,
            "entries": mem_stats["entries"],
            "active": mem_stats["active"],
            "pinned": mem_stats["pinned"],
        },
        "memes": {
            "directory": str(meme_dir),
            "is_bundled": meme_images.is_bundled_dir(meme_dir),
            "total_images": len(meme_files),
            "tagged_images": sum(
                1 for path in meme_files if path.name.casefold() in meme_meta
            ),
        },
        "api_services": {
            "active": str(global_cfg.get("ai_service") or ""),
            "count": len(api_store.services()),
        },
        "diagnostics": list(diagnostics[:20]),
    }
    return common.emit(payload, args)


def _cmd_export(args: argparse.Namespace, root: Path) -> int:
    payload = build_surface_payload(root)
    target = Path(args.path) if args.path else Path(root) / "ai-surface.json"
    if target.is_dir():
        target = target / "ai-surface.json"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        return common.fail(f"导出失败：{type(exc).__name__}", args)
    return common.emit(
        {
            "ok": True,
            "path": str(target),
            "domain_count": len(payload["domains"]),
        },
        args,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code or 0)
    root = common.resolve_root(args)
    handlers = {
        "surface": _cmd_surface,
        "paths": _cmd_paths,
        "status": _cmd_status,
        "export": _cmd_export,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = [
    "LIVE_RELOAD_POLICY",
    "PLANNED_DOMAINS",
    "READ_ONLY_BOUNDARIES",
    "SURFACE_SCHEMA_VERSION",
    "build_surface_payload",
    "data_paths_payload",
    "domain_specs",
    "main",
]
