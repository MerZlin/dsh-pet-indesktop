# -*- coding: utf-8 -*-
"""配置读取与持久化；兼容旧版平铺 chat_* 字段的迁移。"""

from __future__ import annotations

import copy
import errno
import functools
import json
import logging
import math
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import catalog
from . import platform_facts
from .island import segments as island_segments
from .music import players as music_players


#: 助手自定义人设的硬上限（字）。与 `pet/assistant/persona.py` 的 `PERSONA_MAX_CHARS`
#: 必须一致：纯函数层（persona/prompt）不许反向 import 配置层，所以两份各有常量，
#: 由 `tests/test_assistant_persona.py` 钉住相等。
ASSISTANT_PERSONA_MAX_CHARS = 4000

#: 受控写工作区的**旧**默认目录名（4.4.0 及以前是 `<桌面>/肥鱼工作区`）。
#: 4.5.0 起默认工作区就是桌面根目录本身，这个名字只剩一个用途：在加载旧配置时认出
#: 「还没迁过的旧默认」，把它挪到桌面并把旧默认关着的写/执行一起打开（见
#: `Config._migrate_agent_write_defaults`）。与 `pet/chat/agent_write.LEGACY_WORKSPACE_DIR_NAME`
#: 同值，由 `tests/test_assistant_defaults.py` 钉住相等——config 不能 import chat：
#: 无 chat 变体里 `pet/chat` 整个不在包内。
LEGACY_AGENT_WORKSPACE_DIR_NAME = "肥鱼工作区"


def _desktop_candidates() -> list[Path]:
    """桌面目录候选：OneDrive 重定向优先，`~/Desktop` 兜底；只留存在的那些。

    取不到任何存在的桌面时保留 `~/Desktop` 一项（首次写入时才建目录，这里不探测
    也不创建）。OneDrive 重定向用环境变量兜底——这条规则是既有行为，别按平台改写。
    """
    desktops: list[Path] = []
    for key in ("OneDrive", "OneDriveCommercial"):
        root = os.environ.get(key)
        if root:
            desktops.append(Path(root) / "Desktop")
    desktops.append(Path.home() / "Desktop")
    existing: list[Path] = []
    for desktop in desktops:
        try:
            if desktop.is_dir():
                existing.append(desktop)
        except OSError:
            continue
    return existing or [desktops[-1]]


def default_agent_write_root() -> str:
    """Personal Agent 的唯一写工作区默认根：**桌面根目录**（4.5.0 起）。

    只计算路径、不建目录（首次写入时才创建）。这里**不能 import Qt**：
    ``pet/pet_profiles.py`` 之类的纯逻辑入口会取 Config 默认值，必须能在
    无 Qt/无 keyring 的进程里导入。OneDrive 重定向用环境变量兜底，取不到
    已存在的 Desktop 时回落 ``~/Desktop``。结果按进程缓存。
    """
    return _default_agent_write_root_cached()


@functools.lru_cache(maxsize=1)
def _default_agent_write_root_cached() -> str:
    return str(_desktop_candidates()[0])


def legacy_agent_write_roots() -> tuple[str, ...]:
    """旧默认工作区（`<桌面>/肥鱼工作区`）的全部候选路径，含 OneDrive 重定向的桌面。"""
    return tuple(
        str(Path(desktop) / LEGACY_AGENT_WORKSPACE_DIR_NAME)
        for desktop in _desktop_candidates()
    )


def _is_legacy_agent_write_root(raw) -> bool:
    """配置里的工作区根是不是**旧默认**那个目录（`<桌面>/肥鱼工作区`）。

    只做路径比对（realpath + normcase，Windows 大小写不敏感、尾斜杠与 `..` 都归一到
    同一份），不要求目录存在——旧工作区可能从来没被创建过。
    """
    if not isinstance(raw, str):
        return False
    text = raw.strip().strip('"\'')
    if not text:
        return False
    try:
        resolved = os.path.normcase(str(Path(os.path.realpath(
            Path(os.path.expandvars(text)).expanduser()))))
    except (OSError, ValueError):
        return False
    for candidate in legacy_agent_write_roots():
        if os.path.normcase(str(Path(os.path.realpath(candidate)))) == resolved:
            return True
    return False


DEFAULT_ANIMATION_GAP_SECONDS = 0.0
DEFAULT_SELF_TALK_MIN_INTERVAL = 20.0
DEFAULT_SELF_TALK_MAX_INTERVAL = 60.0
DEFAULT_SELF_TALK_DURATION_SECONDS = 3.2
DEFAULT_SELF_TALK_TEXTS = [
    "\u597d\u5973\u5b69\u2026\u2026",
    "\u597d\u6a21\u578b\u2026\u2026",
    "\u6b27\u9cb8\u9cb8\u2026\u2026",
    "\u4eca\u5929\u4e5f\u8981\u8ba4\u771f\u5de5\u4f5c\u5440\u3002",
    "\u518d\u966a\u4f60\u4e00\u4f1a\u513f\u3002",
]
DEFAULT_SELF_TALK_BUBBLE_STYLE = "classic_top"
# 自言自语出图概率（百分比 0~100）：先决定"这次出图还是出文本"，再在对应池里等权
# 抽一条。默认 30%——图片目录常有几十张图，若与文本等权随机会让图片彻底压过文本
# （实测某配置 24 图 + 5 句 → 出图 82.8%，点击几乎总是弹图）。
DEFAULT_SELF_TALK_IMAGE_CHANCE = 30
# 免打扰（issue #208）时长档位（分钟）：右键菜单四档与设置页「默认时长」共用这
# 一份列表——**唯一来源**，两处各抄一份迟早漂移。
QUIET_MINUTE_CHOICES = (15, 30, 60, 120)
DEFAULT_QUIET_MINUTES = 30
DEFAULT_QUIET_ALSO_ON_FULLSCREEN = True
# 免打扰暂存队列上限：溢出丢最旧（规格硬要求）。
QUIET_QUEUE_LIMIT = 20
# 场景卡字段上限（spec：场景描述 ≤500 字符、在场人物 ≤600 字符）。
# 配置清洗与设置页编辑窗共用这一份，避免两处各写一个数字。
ROLEPLAY_SCENE_MAX_CHARS = 500
ROLEPLAY_CAST_MAX_CHARS = 600


def normalize_quiet_minutes(value) -> int:
    """把任意输入归一到一个合法档位（手改 config / 陈旧值都不至于让菜单空掉）。

    非法值回落默认档；合法整数取**最近的档**（60 → 60，45 → 30/60 取近者），
    保证消费方（菜单/设置页/倒计时）永远拿到 ``QUIET_MINUTE_CHOICES`` 里的值。
    OverflowError 与 ``_float_or_default`` 同规：json 里 400 位数字串会解析成
    Python 大整数，``float()`` 直接抛——不接住就是 Config() 构造失败、启动崩。
    """
    try:
        minutes = float(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_QUIET_MINUTES
    if minutes != minutes or minutes <= 0:  # NaN / 非正数
        return DEFAULT_QUIET_MINUTES
    return int(min(QUIET_MINUTE_CHOICES, key=lambda choice: (abs(choice - minutes), choice)))


DEFAULT_DIALOGUE_PHRASES = {}
DEFAULT_COLLISION_SETTINGS = {
    "collision_enabled": True,
    "collision_restitution": 0.82,
    "collision_friction": 0.08,
    "collision_mass_scale": 1.0,
    "collision_impulse_cap": 9000.0,
    "collision_sound_enabled": True,
    "collision_sound_volume": 0.70,
}
SELF_TALK_BUBBLE_STYLES = {
    "classic_top",
    "paper_left",
    "glass_right",
    "soft_blue_top",
    "breath_bubble",
}
DEFAULT_CONTEXT_MENU_APPEARANCE = {
    "theme": "system",
    "density": "standard",
    "corner_radius": 12,
    "ui_font": "system",
    "ui_font_size": 13,
    "translucent": True,
    "opacity": 0.94,
    "light_background": "#ffffff",
    "light_foreground": "#171717",
    "light_hover": "#eeeeee",
    "dark_background": "#252525",
    "dark_foreground": "#f3f3f3",
    "dark_hover": "#3a3a3a",
}
DEFAULT_MENU_EASTER_EGG = {
    "enabled": True,
    "title": "厉害了我的鲸",
    "hint": "请点击",
    "avatar": "assets/big_blue_fat_fish/ojingjing.jpg",
    "image_dir": "assets/big_blue_fat_fish",
}
DEFAULT_QUICK_LAUNCH_APPS = [
    {"name": "默认浏览器", "path": "", "kind": "default_browser"},
]


# 2026-09-23：右键菜单去掉「鼠标穿透」（该开关的唯一入口收敛到桌宠设置 + 托盘菜单），
# 用户旧布局里残留的该节点在此一次性剔除——否则菜单编辑器会把它一直回存成「此平台
# 不可用」，旧入口就没有干净去向（docs/SETTINGS-CHANGE-GATES.md「旧 key/旧入口有去向」）。
# 同名 action id 若将来重新引入，删掉这里即可。
_MENU_LAYOUT_DROPPED_ACTIONS = frozenset({"mouse_through"})


def _drop_removed_menu_actions(nodes):
    kept = []
    for node in nodes:
        if not isinstance(node, dict):
            kept.append(node)
            continue
        if (node.get("type") == "action"
                and str(node.get("id") or "") in _MENU_LAYOUT_DROPPED_ACTIONS):
            continue
        children = node.get("children")
        if isinstance(children, list):
            node["children"] = _drop_removed_menu_actions(children)
        kept.append(node)
    return kept


def _clean_menu_layout_override(value):
    if not isinstance(value, dict):
        return None
    cleaned = copy.deepcopy(value)
    nodes = cleaned.get("nodes")
    if isinstance(nodes, list):
        cleaned["nodes"] = _drop_removed_menu_actions(nodes)
    return cleaned


def _clean_color(value, default):
    value = str(value or "").strip()
    if len(value) == 7 and value.startswith("#"):
        try:
            int(value[1:], 16)
            return value.lower()
        except ValueError:
            pass
    return default


def _clean_menu_appearance(value):
    value = value if isinstance(value, dict) else {}
    defaults = DEFAULT_CONTEXT_MENU_APPEARANCE
    theme = str(value.get("theme", "system"))
    density = str(value.get("density", "standard"))
    # 整数键统一走 _float_or_default 再取整：手写 int() 只接 TypeError/ValueError，
    # 而 Infinity/NaN 撞 int() 抛 OverflowError（一整个启动路径就此断掉）。
    radius = int(_float_or_default(value.get("corner_radius"), 12.0, 6.0, 18.0))
    font_size = int(_float_or_default(value.get("ui_font_size"), 13.0, 10.0, 18.0))
    result = {
        "theme": theme if theme in {"system", "light", "dark"} else "system",
        "density": density if density in {"compact", "standard", "spacious"} else "standard",
        "corner_radius": radius,
        "ui_font": str(value.get("ui_font") or "system")[:80],
        "ui_font_size": font_size,
        "translucent": bool(value.get("translucent", True)),
        "opacity": _float_or_default(value.get("opacity"), 0.94, 0.72, 1.0),
    }
    for key in (
        "light_background",
        "light_foreground",
        "light_hover",
        "dark_background",
        "dark_foreground",
        "dark_hover",
    ):
        result[key] = _clean_color(value.get(key), defaults[key])
    return result


def _normalize_fun_asset_path(candidate: str, default: str) -> str:
    """绝对路径若指向应用内置 assets 目录，归一化为相对路径。

    旧版设置对话框会把默认相对路径固化成安装目录绝对路径；portable
    目录一移动/自更新即失效。此处在加载时统一还原为 assets/... 相对值。
    """
    candidate = str(candidate or "").strip()
    if not candidate:
        return default
    path = Path(candidate).expanduser()
    if not path.is_absolute():
        return candidate
    assets_root = Path(__file__).resolve().parents[1] / "assets"
    try:
        rel = path.resolve().relative_to(assets_root.resolve())
        # 统一正斜杠：配置值与 legacy 迁移比较、跨平台一致
        return str(Path("assets") / rel).replace("\\", "/")
    except ValueError:
        return candidate


def _clean_menu_easter_egg(value):
    value = value if isinstance(value, dict) else {}
    defaults = DEFAULT_MENU_EASTER_EGG
    avatar = _normalize_fun_asset_path(str(value.get("avatar") or defaults["avatar"]).strip()[:500], defaults["avatar"])
    image_dir = _normalize_fun_asset_path(str(value.get("image_dir") or defaults["image_dir"]).strip()[:500], defaults["image_dir"])
    return {
        "enabled": bool(value.get("enabled", defaults["enabled"])),
        "title": str(value.get("title") or defaults["title"]).strip()[:40],
        "hint": str(value.get("hint") or defaults["hint"]).strip()[:20],
        "avatar": avatar,
        "image_dir": image_dir,
    }


def _clean_quick_launch_apps(value):
    if not isinstance(value, list):
        return [dict(item) for item in DEFAULT_QUICK_LAUNCH_APPS]
    cleaned = []
    for item in value[:20]:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "application")
        path = str(item.get("path") or "").strip()
        name = str(item.get("name") or "").strip()[:60]
        if kind == "default_browser":
            cleaned.append({"name": name or "默认浏览器", "path": "", "kind": "default_browser"})
        elif path and name:
            cleaned.append({"name": name, "path": path, "kind": "application"})
    return cleaned


def _default_proactive_screen_data() -> dict:
    return {
        "enabled": False,
        "dry_run": False,
        "preset": "balanced",
        "allow_when_mouse_through": True,
        "whitelist": [],
        "dwell_seconds": 45,
        "require_idle": False,
        "min_idle_seconds": 30,
        "cooldown_minutes": 5,
        "daily_cap": 15,
        "min_request_interval_seconds": 60,
        "change_threshold": 8,
        "prefer_free_provider": True,
        "pre_cue": True,
    }


def _default_agent_link_data() -> dict:
    return {
        "dsh": False,
        "claude": False,
        "cursor": False,
        "opencode": False,
        # 自定义联动 Agent（协议见 docs/AGENT_LINK_PROTOCOL.md §4）：只读监听
        # 用户指定的事件文件，不写外部配置、无需授权弹窗，默认空
        "custom_agents": [],
        # 音效配置
        "sound_enabled": False,
        "sound_start_path": "builtin:agent-start",
        "sound_done_path": "builtin:agent-done",
        "sound_error_path": "builtin:agent-error",
        "sound_volume": 0.65,
        "sound_cooldown_seconds": 2.0,
        "sound_start_enabled": True,
        "sound_done_enabled": True,
        "sound_error_enabled": True,
    }


def _default_click_sound_pack() -> dict:
    return {"kind": "builtin", "id": "default", "path": ""}


def _clean_click_sound_pack(value: Any) -> dict:
    defaults = _default_click_sound_pack()
    if not isinstance(value, dict):
        return dict(defaults)
    kind = str(value.get("kind") or "builtin").strip().lower()
    if kind not in {"builtin", "file", "folder"}:
        return dict(defaults)
    pack_id = str(value.get("id") or ("default" if kind == "builtin" else "custom")).strip()
    if kind == "builtin" and pack_id not in {"default", "duck"}:
        pack_id = "default"
    path = str(value.get("path") or "").strip()[:500]
    return {
        "kind": kind,
        "id": pack_id,
        "path": path,
    }


# 内置联动 Agent 键：custom_agents 的 key 不得与之重复。
# **只有这四路内置**（DSH / Claude Code / Cursor / OpenCode）：4.5 曾短暂加过第五路
# `external`（快照 + hook 安装链），已按范围复审整条撤出——那个名字因此重新空出来，
# 用户自己那条 key=external 的只读 JSONL 条目（`custom_agents`）照旧有效。
_AGENT_LINK_BUILTIN_KEYS = ("dsh", "claude", "cursor", "opencode")
# 自定义联动 Agent 条目上限（防配置文件被塞爆）
_CUSTOM_AGENT_MAX = 8

# DSH 联动线减法（2026-10）退役的 agent_link 子键：事件汇报概率门
# （report_gates 及旧布尔/百分比前身）、卡住检测、行为模式检测、探索看门狗。
# 读入即丢弃，不再写回。
_AGENT_LINK_REMOVED_KEYS = (
    "report_gates",
    "notify_state", "notify_activity", "notify_approval", "notify_done",
    "notify_exec_failed", "report_probability",
    "stuck_detect", "stuck_worried_threshold", "stuck_intervene_threshold",
    "stuck_window_seconds", "stuck_cooldown_seconds", "stuck_reminder_text",
    "pattern_detect", "pattern_w6_control", "pattern_w10_warn",
    "pattern_w10_control", "pattern_macro_w6_explore", "pattern_macro_w6_action",
    "pattern_macro_w10_explore", "pattern_macro_w10_action",
    "pattern_min_steps_between", "pattern_cooldown_seconds",
    "exploration_watchdog_enabled", "exploration_watchdog_warning_threshold",
    "exploration_watchdog_control_threshold", "exploration_watchdog_cooldown_steps",
    "exploration_watchdog_early_grace_minutes", "exploration_watchdog_long_run_minutes",
    "exploration_watchdog_long_think_seconds",
)


def _clean_custom_agents(raw: Any) -> list[dict]:
    """清洗自定义联动 Agent 列表（agent_link.custom_agents）。

    条目 {key, name, path}：key 为小写标识（不得与内置键/其他条目重复），
    name 为显示名（缺省用 key），path 为事件文件路径（支持 ~，允许暂不存在）。
    非法条目直接丢弃，超出上限截断。"""
    if not isinstance(raw, list):
        return []
    result: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if len(result) >= _CUSTOM_AGENT_MAX:
            break
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", key):
            continue
        if key in _AGENT_LINK_BUILTIN_KEYS or key in seen:
            continue
        path = str(item.get("path") or "").strip()[:500]
        if not path:
            continue
        name = str(item.get("name") or "").strip()[:50] or key
        seen.add(key)
        result.append({"key": key, "name": name, "path": path})
    return result


def _clean_agent_link_data(raw: Any) -> dict:
    defaults = _default_agent_link_data()
    if not isinstance(raw, dict):
        return dict(defaults)
    result = dict(defaults)
    # 保留传入的额外合法键（例如 thinking_text, thinking_texts 等）
    result.update(raw)
    result["custom_agents"] = _clean_custom_agents(raw.get("custom_agents"))
    for key in (
        "dsh",
        "claude",
        "cursor",
        "opencode",
        "sound_enabled",
        "sound_start_enabled",
        "sound_done_enabled",
        "sound_error_enabled",
    ):
        if key in raw:
            result[key] = bool(raw[key])
    for key in ("sound_start_path", "sound_done_path", "sound_error_path"):
        if key in raw:
            val = str(raw[key] or "").strip()[:500]
            result[key] = val or defaults[key]
    if "sound_volume" in raw:
        result["sound_volume"] = _float_or_default(raw.get("sound_volume"), defaults["sound_volume"], 0.0, 1.0)
    if "sound_cooldown_seconds" in raw:
        result["sound_cooldown_seconds"] = _float_or_default(raw.get("sound_cooldown_seconds"), defaults["sound_cooldown_seconds"], 0.0, 30.0)
    # 减法后退役的键（概率门 / 卡住检测 / 行为模式 / 探索看门狗，含它们的旧
    # 布尔/百分比前身）：读入即丢弃，保存时不再写回，配置里不留死键。
    for dead_key in _AGENT_LINK_REMOVED_KEYS:
        result.pop(dead_key, None)
    return result


def _merge_proactive_screen_data(raw: Any) -> dict:
    result = _default_proactive_screen_data()
    if isinstance(raw, dict):
        result.update(raw)
    return result


def _merge_agent_link_data(raw: Any) -> dict:
    return _clean_agent_link_data(raw)


def _default_file_interpret_data() -> dict:
    """拖文件解读（file_interpret）默认值；消费方 pet/file_interpret/__init__.py。"""
    return {
        # 拖文件后提供「解读」确认气泡；关闭则拖放只有吃动画，不询问
        "enabled": True,
        # 进度汇报间隔（秒），产品区间 [5,120]；PR3 增加 progress_mode（heartbeat/chunked）
        "progress_interval_seconds": 15.0,
        # v1-beta：解读完成后把文件名 + 摘要回写主对话会话（默认开；关掉只在解读会话里看）
        "sync_digest_to_chat": True,
    }


def _merge_file_interpret_data(raw: Any) -> dict:
    result = _default_file_interpret_data()
    if isinstance(raw, dict):
        result.update(raw)
    return result


def _default_chat_data():
    return {
        "enabled": True,
        "active_provider": "openai-main",
        "default_system_prompt": "\u4f60\u662f\u4e00\u53ea\u53ef\u7231\u7684\u684c\u9762\u5ba0\u7269\uff0c\u8bf7\u7528\u81ea\u7136\u3001\u53cb\u5584\u7684\u4e2d\u6587\u548c\u7528\u6237\u4ea4\u6d41\u3002",
        "history_message_limit": 40,
        "history_char_limit": 24000,
        "providers": {
            "openai-main": {
                "name": "DeepSeek",
                "base_url": "https://api.deepseek.com",
                "chat_path": "/v1/chat/completions",
                "model": "deepseek-v4-flash",
                "api_key_ref": "provider/openai-main",
                "api_key": "",
                "timeout": 60.0,
                # 温度自 2026-11-30 起是**产品固定值**（`pet/chat/models.CHAT_TEMPERATURE`）：
                # 两处 Temperature 设置行都删了，`ProviderConfig.from_dict` 也不再读它。
                # 留在这里只为不丢旧用户盘上那个数。
                "temperature": 0.7,
                # 旧引擎的出厂回答长度（`ProviderConfig` 的默认值）。这一格**不是**用户
                # 偏好：`ProviderConfig.from_dict` 只在值与出厂值不同时才算"用户设过"，
                # Harness 因此不会因为这里带着 2048 就收到 `--max-tokens`（见
                # `pet/chat/models.py` 的 `DEFAULT_MAX_TOKENS` 与 `max_tokens_explicit`）。
                "max_tokens": 2048,
            }
        },
        # 联网搜索全局默认值（与 pet/chat/models.py 的 WebSearchSettings 数据类保持一致；
        # 默认值快照比对按这里的字面量走，不要再抄进 settings_default_marks）。
        # 不写 api_key：保存路径会做密钥卫生（pop 掉 api_key），写了反而让
        # 「重置→保存→重载」与出厂初始数据产生结构性差异。
        # `max_results` 自 2026-11-30 起是**产品固定值**（`models.WEB_SEARCH_RESULT_LIMIT`）：
        # 设置页那一行删了，`WebSearchSettings.from_dict` 也不再读它。这里保留 5 只为不丢
        # 旧用户盘上那个数（键登记纪律同 `allow_cross_screen_mixed_dpr`）。
        "web_search": {
            "enabled": False,
            "engine": "baidu",
            "api_key_ref": "websearch/api",
            "max_results": 5,
            "fetch_pages": True,
        },
    }


def _merge_chat_data(raw):
    result = _default_chat_data()
    raw = raw if isinstance(raw, dict) else {}
    result.update({k: v for k, v in raw.items() if k != "providers"})
    incoming = raw.get("providers")
    if isinstance(incoming, dict) and incoming:
        providers = {}
        for provider_id, provider in incoming.items():
            if isinstance(provider, dict):
                base = dict(_default_chat_data()["providers"].get("openai-main", {}))
                base.update(provider)
                # 非 openai-main provider 未显式写 api_key_ref 时按自身归位，
                # 避免沿用 openai-main 的钥匙串条目（密钥串用/查错 key）。
                # 必须看用户原始输入：base 已被 openai-main 默认值预填，判 base 永远非空。
                # 显式写了空引用 = 这份配置不引用钥匙串（自带明文或本来就没有 key），
                # 保留空引用，不把它改写成钥匙串引用。
                if not str(provider.get("api_key_ref") or "").strip():
                    if "api_key_ref" in provider:
                        base["api_key_ref"] = ""
                    else:
                        base["api_key_ref"] = f"provider/{provider_id}"
                # 历史 bug 迁移：旧版本曾把 openai-main 的钥匙串引用继承给自定义 provider，
                # UI 从不暴露该字段，非主 provider 挂着主引用一定是继承错的。
                if provider_id != "openai-main" and base.get("api_key_ref") == "provider/openai-main":
                    base["api_key_ref"] = f"provider/{provider_id}"
                providers[str(provider_id)] = base
    else:
        providers = dict(result["providers"])
    result["providers"] = providers or _default_chat_data()["providers"]
    active = str(result.get("active_provider") or "")
    result["active_provider"] = active if active in result["providers"] else next(iter(result["providers"]))
    return result


#: chat 域里的密钥类字段（provider 级）——「恢复默认设置」唯一保留的项。
#:
#: 为什么保留：API Key 是用户最难重配的一项（要回服务商后台重新申请/翻记录），
#: 且 keyring 不可用时 ``_redacted_data`` 不落盘、明文只存在内存里，重置一并清掉
#: 会让用户当场失去凭据。``api_key_ref``/``vision_api_key_ref`` 是指向系统钥匙串
#: 的引用，属于同一份凭据的一半，必须与明文一起保留，否则钥匙串里有 key 也取不回来。
#: 其余 chat 键（服务商地址/模型/提示词/历史长度）与其它域一律回默认。
CHAT_SECRET_FIELDS = ("api_key", "api_key_ref", "vision_api_key", "vision_api_key_ref")


def chat_secret_carryover(chat: Any) -> dict[str, dict]:
    """提取 chat.providers 下各 provider 的密钥类字段 + 识别用的显示名。

    返回 ``{provider_id: {字段: 值}}``（凭据字段 + 可选的 ``name``），只收集非空值；
    返回空 dict = 没有凭据要保留。只读，不改传入数据（重置换掉 ``self.data`` 时旧值
    已不在原处，必须先取出来）。

    ``name`` 不是凭据，但重置后要给非默认 provider 重建一个凭据容器，光有 provider_id
    用户认不出那是哪个服务商（id 多为 ``api-2`` 这类自动名）；它只在重建时用来当骨架名，
    已存在的 provider 只回填凭据、不覆盖名字（名字属于"其余配置"，按重置口径回默认）。
    """
    providers = chat.get("providers") if isinstance(chat, dict) else None
    if not isinstance(providers, dict):
        return {}
    carried: dict[str, dict] = {}
    for provider_id, provider in providers.items():
        if not isinstance(provider, dict):
            continue
        kept = {
            field: provider[field]
            for field in CHAT_SECRET_FIELDS
            if str(provider.get(field) or "").strip()
        }
        if not kept:
            continue
        name = str(provider.get("name") or "").strip()
        if name:
            kept["name"] = name[:60]
        carried[str(provider_id)] = kept
    return carried


def _default_base():
    if platform_facts.is_windows():
        return Path(os.environ.get("APPDATA") or Path.home())
    if platform_facts.is_macos():
        return Path.home() / "Library" / "Application Support"
    return Path.home() / ".config"


def _app_dir_name() -> str:
    """打包变体的独立数据目录名；源码运行时回退到共享目录。

    构建脚本（scripts/build_onedir.ps1）会在打包前生成
    packaging/build_variant.py（VARIANT = "webm-chat" 等），
    使 Chat / 无 Chat 等变体各自使用独立的配置目录、会话与自启项。
    """
    try:
        from build_variant import VARIANT  # 仅打包产物中存在

        name = str(VARIANT).strip()
        if name:
            return f"dsh-pet-standalone-{name}"
    except Exception:
        pass
    return "dsh-pet-standalone"


APP_DIR_NAME = _app_dir_name()


def _float_or_default(value, default, minimum, maximum):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError：json.loads 会把超长整数字面量解析成 Python int，
        # float(10**400) 直接抛——不接住就是 Config() 构造失败、启动崩。
        return default
    if number != number:  # NaN
        # NaN 与任何数比较都为假，max/min 的结果取决于参数顺序（实测回落到区间
        # **上限**），是夹取夹不出来的脏值——与 net_monitor.clamp_interval /
        # speech_bubble_text.clamp_bubble_text_scale 同规：回默认。
        return default
    return max(minimum, min(maximum, number))


#: 跨屏尺寸策略的合法取值（设置页分段选择只有这两项）
CROSS_SCREEN_SIZE_MODE_KEEP = "keep"
CROSS_SCREEN_SIZE_MODE_FOLLOW = "follow"
CROSS_SCREEN_SIZE_MODES = (CROSS_SCREEN_SIZE_MODE_KEEP, CROSS_SCREEN_SIZE_MODE_FOLLOW)


def _size_mode_or_default(value, default: str = CROSS_SCREEN_SIZE_MODE_KEEP) -> str:
    """尺寸策略清洗：只认两个合法值，其余（缺失/脏值/旧类型）取出厂默认。

    与布尔键同一纪律（``_bool_or_default``）：脏值不抛、不猜，落回默认；字符串
    大小写与首尾空白归一，方便手改 config.json 的用户。
    """
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in CROSS_SCREEN_SIZE_MODES:
            return normalized
    return default


def _bool_or_default(value, default):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    return bool(default)


def floor_line_enabled(config) -> bool:
    return config is not None and config.get("floor_line_enabled") is True


def _clean_roleplay_text(value, maximum: int) -> str:
    """场景卡文本：只收字符串、去首尾空白、按字段上限截断。

    多行内容（在场人物每行一个）的**内部换行原样保留**——只裁掉整体首尾，
    不在行级做任何归一，否则「原样透传」就无从谈起。
    """
    if not isinstance(value, str):
        return ""
    return value.strip()[:maximum]


def _clean_music_player_paths(value) -> dict:
    """手动指定的播放器可执行文件路径 {播放器键: 路径}。

    键只认 music_players 的注册表 ``PLAYERS``（网易云/QQ音乐/酷狗/汽水；其余键
    丢弃，避免手改配置塞进任何多余东西），键集与右键菜单、设置页同源——新增播放器
    只改注册表一处，这里不再抄一份固定键表。值必须是字符串路径，空串/非字符串一律
    丢弃。限长与其它路径键同规（500 字符），只做配置面清洗，不碰文件系统——路径
    是否存在由消费方判定。
    """
    if not isinstance(value, dict):
        return {}
    cleaned = {}
    for key in music_players.PLAYERS:
        raw = value.get(key)
        if not isinstance(raw, str):
            continue
        path = raw.strip()
        if path:
            cleaned[key] = path[:500]
    return cleaned


def _clean_self_talk_texts(value):
    if not isinstance(value, list):
        return list(DEFAULT_SELF_TALK_TEXTS)
    texts = []
    for item in value:
        text = str(item).strip()
        if text and text not in texts:
            texts.append(text[:120])
    return texts or list(DEFAULT_SELF_TALK_TEXTS)


def _default_dynamic_island_data() -> dict:
    """灵动岛默认配置：默认开启常驻，位置留空由首次显示时自动定位。"""
    return {
        "enabled": True,
        "show_icon": True,
        "show_name": True,
        "show_info": True,
        "info_mode": "time",  # time / balance_tier / balance / custom
        "custom_text": "",
        "show_status": True,
        "style": "dark",  # dark / light / glass
        "opacity": 1.0,  # 背景不透明度 0.4~1.0
        "accent": "blue",  # 主题色：blue / green / purple / pink / orange
        # 图标：auto=鱼本体头像图片（默认，不碰 emoji 字体栈）；img:<路径>=自定义
        # 图片；其余字符串=文字/emoji（用户主动选择，愿意付首次绘制的一次性税额）
        "icon": "auto",
        "click_action": "expand",  # expand（展开卡片）/ toggle_pet（切换显隐，旧行为）
        "hidden_chat": True,  # 桌宠隐藏时：单击岛弹对话气泡；AI 回复到达时岛上弹预览
        "event_effects": True,  # 事件动效：AI 回复/余额刷新/峰谷切换弹跳
        "edge_dock": True,  # 拖到屏幕边缘收成细条，鼠标靠近滑出
        "dock_edge": "none",  # none / top / bottom / left / right（拖拽落点写入）
        "collision_enabled": True,  # 果冻墙：岛注册为静态碰撞体，肥鱼撞到会弹开
        "x": None,
        "y": None,
    }


#: 灵动岛坐标（x/y）的合法绝对值上限：真实屏幕坐标远小于此，超界即为脏数据
#: （手改配置 / 跨版本回滚 / 外部工具写盘）。消费方 ``QPoint(int(x), int(y))``
#: 对 10**100 这类合法 JSON 大整数抛 OverflowError、对 nan/inf 抛
#: ValueError/OverflowError——上限与有限性一起在清洗层收口。
_ISLAND_POS_LIMIT = 100000


def _clean_island_coordinate(value):
    """灵动岛 x/y 归一化：有限 int/float 且在 ±``_ISLAND_POS_LIMIT`` 内则原样返回，否则 None。

    None = 未定位（``dynamic_island._apply_position`` 走自动定位分支）。bool 是
    int 的子类，不算坐标。消费方复用本函数做第二道闸（同一个「合法坐标」判据，
    不再抄一份），因为 ``math.isfinite(10**100)`` 为真但 ``int()`` 仍会溢出——
    只看有限性挡不住大整数。

    两次判定顺序是有意的：**先在整数域比上限**，再对浮点判有限性。反过来写
    （``math.isfinite(10**400)``）会在大整数上先抛 OverflowError——那正是
    "合法 JSON 脏值阻断启动"的一族（10**400 是 json 接受的数字字面量）。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if abs(value) > _ISLAND_POS_LIMIT:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


#: 灵动岛 ``icon`` 取值里视为路径分隔符的字符（Windows 反斜杠与 POSIX 正斜杠都算）。
_ISLAND_ICON_PATH_SEPS = ("/", "\\")

#: 灵动岛 ``icon`` 裸值里能靠扩展名认出的图片文件（无分隔符时靠它认出文件名）。
_ISLAND_ICON_IMAGE_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff",
)


def island_icon_looks_like_path(value: str) -> bool:
    """``icon`` 取值是否形如本地图片路径（issue #400：允许省掉 ``img:`` 前缀）。

    **判据只有这一份**（本模块 Qt-free，岛侧 ``dynamic_island`` 反向 import 它）：
    归一化与岛侧"这是图片规格吗"不能各写一套，否则会出现"配置层认了、岛侧不认"
    → 路径落进文字模式被截 8 字符画成字母头像。

    认四种形状：盘符绝对形式（``X:\\`` / ``X:/``）、UNC（``\\\\`` / ``//``）、以
    分隔符开头、任意位置含分隔符，以及**扩展名像图片**的裸文件名（``island-icon.png``，
    相对 ``assets/`` 口径可解析）。文字/emoji 模式的取值（emoji、短文本、``auto``）
    四种都不命中，既有用户的选择不会被卷进图片模式。
    """
    if not value or value == "auto":
        return False
    if len(value) >= 3 and value[0].isalpha() and value[1] == ":" and value[2] in _ISLAND_ICON_PATH_SEPS:
        return True
    if value.startswith(("\\\\", "//", "/", "\\")):
        return True
    if any(sep in value for sep in _ISLAND_ICON_PATH_SEPS):
        return True
    return value.lower().endswith(_ISLAND_ICON_IMAGE_SUFFIXES)


def _clean_dynamic_island_data(value) -> dict:
    defaults = _default_dynamic_island_data()
    if not isinstance(value, dict):
        return defaults
    result = dict(defaults)
    result.update({k: v for k, v in value.items() if k in defaults})
    result["enabled"] = bool(result["enabled"])
    result["show_icon"] = bool(result["show_icon"])
    result["show_name"] = bool(result["show_name"])
    result["show_info"] = bool(result["show_info"])
    result["show_status"] = bool(result["show_status"])
    mode = str(result.get("info_mode") or "time").strip()
    result["info_mode"] = mode if mode in {"time", "balance_tier", "balance", "custom"} else "time"
    result["custom_text"] = str(result.get("custom_text") or "")[:80]
    style = str(result.get("style") or "dark").strip()
    result["style"] = style if style in {"dark", "light", "glass"} else "dark"
    # 同族脏值统一走 _float_or_default：手写 float() 只接 TypeError/ValueError，
    # 而 10**400 抛 OverflowError（json 接受的数字字面量），NaN/±inf 也会被
    # max/min 静默留下（两个方向的比较都假，结果取决于参数顺序）。
    result["opacity"] = _float_or_default(result.get("opacity"), 1.0, 0.4, 1.0)
    accent = str(result.get("accent") or "blue").strip()
    result["accent"] = accent if accent in {"blue", "green", "purple", "pink", "orange"} else "blue"
    # 图标归一化：auto 原样；img:<路径> 与**像路径的裸值**按路径保留（限长 260，
    # 判据是 island_icon_looks_like_path，与岛侧同一份）；其余当文字/emoji 截到
    # 8 字符；空值回 "auto"（默认走头像图片，不回退 emoji——首次 emoji 绘制
    # 会触发 DirectWrite 彩色字体栈加载，实测定案一次性 +33.6MB 私有内存）
    icon = str(result.get("icon") or "auto").strip()
    if icon == "auto":
        result["icon"] = "auto"
    elif icon.startswith("img:"):
        result["icon"] = icon[:260]
    elif island_icon_looks_like_path(icon):
        result["icon"] = icon[:260]
    else:
        result["icon"] = icon[:8] or "auto"
    click_action = str(result.get("click_action") or "expand").strip()
    result["click_action"] = click_action if click_action in {"expand", "toggle_pet"} else "expand"
    # 布尔键必须用 _bool_or_default：bool("false") is True，字符串/None
    # 会被误翻（同文件既有规则）；int 0/1 是旧配置的合法布尔编码，先归一
    for _key in ("event_effects", "edge_dock", "collision_enabled", "hidden_chat"):
        _v = result[_key]
        if isinstance(_v, int) and not isinstance(_v, bool):
            _v = bool(_v)
        result[_key] = _bool_or_default(_v, defaults[_key])
    edge = str(result.get("dock_edge") or "none").strip()
    result["dock_edge"] = edge if edge in {"none", "top", "bottom", "left", "right"} else "none"
    for _axis in ("x", "y"):
        result[_axis] = _clean_island_coordinate(result.get(_axis))
    # 至少保留一个组件：全部关闭时强制显示信息槽，避免空胶囊。
    if not (result["show_icon"] or result["show_name"] or result["show_info"] or result["show_status"]):
        result["show_info"] = True
    return result


#: 灵动岛附加指标的合法 id（P1 三员 + P3 的 GPU + 游戏帧率的 FPS）。唯一来源是
#: ``island_segments`` 的常量——这里再抄一份字面量迟早与段注册表漂移。第三方组件的 id **不在这里**：
#: 它们来自由 ``pet/island/extension_host.py`` 读出的**声明清单**（见
#: :func:`_clean_island_metrics`），那是主进程与设置进程读的同一份静态 metadata。
_ISLAND_METRIC_IDS = frozenset({
    island_segments.NETWORK, island_segments.CPU, island_segments.MEM,
    island_segments.GPU, island_segments.FPS,
})


def _clean_island_metrics(value) -> list:
    """``island_metrics`` 归一化：非 list → ``[]``；非 str 丢弃；去重保首次序；未知 id 丢弃。

    **合法成员 = 内置段 ∪ 已声明的第三方组件**（``island_extension_host.allowed_metric_ids``）：
    组件的准入由**声明清单**决定，而不是"谁在运行期注册过谁就自动合法"——后者会让
    这份配置的合法性取决于进程内的注册顺序，主进程与设置进程可能各存一份结果。
    声明清单是标准库 JSON（设置进程只读静态 metadata，不执行组件代码），两个进程
    因此读的是同一份真值。

    组件**暂缺**（清单在、provider 文件不在）时 id **照旧合法**：用户的偏好留着，
    只是不采样、不在岛上呈现（见 ``dynamic_island`` 的不可用段机制）。卸载 = 清单
    消失 = 下一次归一化把 id 过滤掉（不留第二真值）。

    **不设上限**（产品决策）：段数不设上限，超出屏宽的由布局层收缩流水线兜
    （``island_segments`` 的折叠契约），这里截断只会把用户的选择悄悄吃掉。
    返回**新列表**：迁移会就地追加 network，别名共享会改到调用方的对象。
    """
    if not isinstance(value, list):
        return []
    # 清单扫描失败不能连累配置加载（读目录/解析是外部输入面）：拿不到就只认内置段，
    # 已声明组件的 id 会在下一次（扫描恢复后）重新被接受——宁可这一拍收紧，不炸启动。
    try:
        from .island import extension_host as island_extension_host

        allowed = island_extension_host.allowed_metric_ids()
    except Exception:  # pragma: no cover - 目录不可读等极端环境
        logging.getLogger(__name__).warning(
            "灵动岛组件声明清单不可读，本次只认内置段 id", exc_info=True)
        allowed = _ISLAND_METRIC_IDS
    cleaned: list[str] = []
    for item in value:
        # bool/int 不是 str（isinstance 天然把 True 挡在外面，不做字符串化）
        if not isinstance(item, str) or item not in allowed:
            continue
        if item not in cleaned:  # 去重保首次序 = 保用户优先级
            cleaned.append(item)
    return cleaned


#: 游戏帧率段（``island_metrics`` 的 fps 成员）的采集目标模式：``foreground`` = 跟随
#: 前台程序（默认），``process`` = 只认 ``game_fps_process`` 里那个程序名。两种都是
#: **偏好**，不是"当前前台是谁"——运行期的目标解析（含切换去抖）归采集链路，配置层
#: 只存用户的选择。
GAME_FPS_TARGET_MODES = ("foreground", "process")
GAME_FPS_DEFAULT_TARGET_MODE = "foreground"
#: 指定程序名的字符上限（进程镜像名的实际长度远小于它，限长只是护栏）。
GAME_FPS_PROCESS_MAX_CHARS = 120
#: 进程镜像名里允许出现的标点（字母数字走 :meth:`str.isalnum`，非 ASCII 名字照收）。
#: 这张表是"这个值永不当命令行用"的**机器化落点**——路径分隔符 ``\ /``、引号、
#: 控制字符与命令元字符 ``; & | $ ` < > ^ % * ? :`` 全都不在表内（也不 isalnum），
#: 所以归一化后的值不可能是命令、不可能是路径、不可能带参数。
_GAME_FPS_PROCESS_PUNCT = "._-+()[]#@!~"
#: 名字**内部**允许的空格：``My Game.exe`` 是合法的 Windows 进程镜像名，而 argv 是
#: list 传、``shell=False``，没有任何地方按空白切它。首尾空间与连续空格由
#: :func:`_clean_game_fps_process` 收掉。
_GAME_FPS_PROCESS_SPACE = " "


def _game_fps_name_char(char: str) -> bool:
    """该字符能不能出现在进程镜像名里（归一化的**唯一判据**，测试直接对账这条）。"""
    return (char.isalnum() or char in _GAME_FPS_PROCESS_PUNCT
            or char == _GAME_FPS_PROCESS_SPACE)


def _clean_game_fps_target_mode(value) -> str:
    """``game_fps_target_mode`` 归一化：枚举外的值一律回落 ``foreground``。

    ``str()`` 必须在前（同 ``chat_ui_style`` 的写法）：json 合法脏值可以是 list/dict，
    直接 ``value in {...}`` 抛 ``TypeError: unhashable type`` —— 那会让 ``Config()``
    构造失败，启动直接崩、连独立设置页都进不去。
    """
    mode = str(value or "").strip()
    return mode if mode in GAME_FPS_TARGET_MODES else GAME_FPS_DEFAULT_TARGET_MODE


#: 受控执行的**授权档位**（2026-10-25）：``confirm`` = 每次执行都弹确认框（出厂默认），
#: ``always`` = 免确认执行（用户显式打开，带二次确认）。这是**授权**键，不是能力键：
#: ``chat_agent_exec`` 决定"能不能执行"，本键只决定"执行前要不要问一句"——关掉它
#: 不等于关掉执行，打开 ``always`` 也不等于绕过预算/账本/围栏/审计链。
EXEC_TRUST_MODES = frozenset({"confirm", "always"})
DEFAULT_EXEC_TRUST_MODE = "confirm"

#: Harness 执行档（2026-11-20）：出厂默认是 `workspace`（工作区协作），用户可降级到 `read-only`，
#: 或升级到 `host-auto`（本机自动执行）。不存在这个键 → 出厂默认；读到的值不是三档之一 → 只读。
HARNESS_EXEC_TIER_MODES = frozenset({"read-only", "workspace", "host-auto"})
DEFAULT_HARNESS_EXEC_TIER_MODE = "workspace"
STRICTEST_HARNESS_EXEC_TIER_MODE = "read-only"

#: Harness 审批档（2026-11-20）：出厂默认是 `ask`（逐条问），`allow`（不再问）或 `deny`（一律拒）。
#: 不存在这个键 → 出厂默认；读到的值不是三档之一 → 拒。
HARNESS_APPROVAL_MODES = frozenset({"ask", "allow", "deny"})
DEFAULT_HARNESS_APPROVAL_MODE = "ask"
STRICTEST_HARNESS_APPROVAL_MODE = "deny"


def _clean_harness_approval(value) -> str:
    """``assistant_harness_approval`` 归一化：**只认三个精确档位名**，其余落最严档。

    ``str()`` 必须在前（同 ``_clean_exec_trust_mode``）：json 合法脏值可以是 list/dict，
    直接 ``value in {...}`` 抛 ``TypeError: unhashable type``。去空白 + 小写后仅有
    ``ask`` / ``allow`` / ``deny`` 三个词命中；其他一律取 ``deny``。
    """
    mode = str(value if value is not None else "").strip().lower()
    return mode if mode in HARNESS_APPROVAL_MODES else STRICTEST_HARNESS_APPROVAL_MODE


def _clean_harness_exec_tier(value) -> str:
    """``assistant_harness_exec_tier`` 归一化：**只认三个精确档位名**，其余落最严档。

    ``str()`` 必须在前：json 合法脏值可以是 list/dict，直接成员判断会抛 ``TypeError``。
    去空白 + 小写后仅有 ``read-only`` / ``workspace`` / ``host-auto`` 三个词命中；其他一律取
    ``read-only``。
    """
    mode = str(value if value is not None else "").strip().lower()
    return mode if mode in HARNESS_EXEC_TIER_MODES else STRICTEST_HARNESS_EXEC_TIER_MODE


def _clean_exec_trust_mode(value) -> str:
    """``chat_agent_exec_trust_mode`` 归一化：**只有精确的 ``always`` 才开门**。

    判据刻意收得比"真值"窄得多：本键一旦被当成布尔语义（``bool("false") is True``、
    ``str(True).lower() == "true"``），手写的脏配置、旧版本写入、或是某个调用方顺手
    传进来的 ``True`` 就会把免确认执行打开。因此这里不认任何"看起来像真值"的形态：

    - ``str()`` 在前（同 ``_clean_game_fps_target_mode``）：json 合法脏值可以是 list/dict，
      直接成员判断会抛 ``TypeError: unhashable type``，那会让 ``Config()`` 构造失败；
    - ``True`` / ``1`` / ``"true"`` / ``"on"`` / ``"yes"`` / ``["always"]`` / ``{...}`` /
      ``""`` / ``None`` → 全部回落 ``confirm``（``str(True) == "True"`` 不在闭集里，
      ``str(["always"]) == "['always']"`` 也不在，所以"包一层"骗不过去）；
    - 只有去空白后**恰好等于** ``"always"`` 才是 ``always``（``"ALWAYS"`` / ``" always "``
      由 ``strip().lower()`` 收敛，用户手写大小写不该被当成脏值丢掉）。

    幂等：把输出再喂一次得到同一个值。
    """
    mode = str(value if value is not None else "").strip().lower()
    return mode if mode in EXEC_TRUST_MODES else DEFAULT_EXEC_TRUST_MODE


#: **写文件**的授权档位（2026-10-31，P7 第二批）：``confirm`` = 每一次写都先问；
#: ``workspace`` = 工作区内新建不问、覆盖/移动要问；``always`` = 都不问。
#: 与执行授权**不是同一个键**：执行只有两档，写有三档，任何互相派生都会改掉已经存在的
#: 那一群用户的行为（见 `pet/chat/exec_trust.py` 的模块文档）。
WRITE_TRUST_MODES = frozenset({"confirm", "workspace", "always"})
#: 出厂默认必须是 ``always``：它等于**引入写授权之前**的逐调用行为。把默认设成更严的档
#: 不是安全加固，是给默认用户把 `fs_edit` / `fs_patch` 全拒掉（那是把功能关掉）。
DEFAULT_WRITE_TRUST_MODE = "always"
#: 脏值兜底：**最严**那一档。与默认值是两个不同的东西——"不认识的值"一律按要确认处理，
#: "根本没有这个键"才是出厂默认。把两者混成一个常量，等于让一次脏写把默认用户全拒。
STRICTEST_WRITE_TRUST_MODE = "confirm"


def _clean_write_trust_mode(value) -> str:
    """``chat_agent_write_trust_mode`` 归一化：**只认三个精确档位名**，其余落最严档。

    判据与 :func:`_clean_exec_trust_mode` 同源（``str()`` 在前，免得 json 合法脏值
    list/dict 直接成员判断抛 ``TypeError`` 让 ``Config()`` 构造失败；首尾空白与大小写
    由 ``strip().lower()`` 收敛），区别只在兜底值：写这边兜最严的 ``confirm``。

    ``True`` / ``1`` / ``"true"`` / ``"on"`` / ``"yes"`` / ``["always"]`` / ``{...}`` /
    ``""`` / ``None`` 一律不是授权。幂等。
    """
    mode = str(value if value is not None else "").strip().lower()
    return mode if mode in WRITE_TRUST_MODES else STRICTEST_WRITE_TRUST_MODE


#: **授权键 → (归一化函数, 出厂默认)**（唯一真值）。快照与白名单都按这张表取 cleaner：
#: 把执行的两档 cleaner 套到写档位上会把 ``workspace`` 读成 ``confirm``（功能悄悄降级），
#: 反过来更糟——所以"`_AUTHORIZATION_KEYS` 里有哪些键""每个键怎么清洗""缺键是什么"
#: 必须一起声明。
#:
#: **缺键 ≠ 脏值**（这条是 2026-10-31 才显形的一处真区别）：盘上根本没有这个键 = 用户
#: 从没选过 → 取**出厂默认**（写这边就是 ``always``，与引入写授权之前逐调用一致，也是
#: 每一个升级过来的用户当下的真实体验）；键在、值不认识 → 取**最严档**。执行那一侧两者
#: 同为 ``confirm``，所以这个区别以前看不出来。
_AUTHORIZATION_RULES = {
    "chat_agent_exec_trust_mode": (_clean_exec_trust_mode, DEFAULT_EXEC_TRUST_MODE),
    "chat_agent_write_trust_mode": (_clean_write_trust_mode, DEFAULT_WRITE_TRUST_MODE),
    "assistant_harness_approval": (_clean_harness_approval, DEFAULT_HARNESS_APPROVAL_MODE),
    "assistant_harness_exec_tier": (_clean_harness_exec_tier, DEFAULT_HARNESS_EXEC_TIER_MODE),
}


def _clean_authorization(key, value):
    """按 key 取对应 cleaner 归一化一个**存在的**授权值；未知键落最严档（绝不放行）。"""
    rule = _AUTHORIZATION_RULES.get(str(key or ""))
    return (rule[0](value) if rule is not None else STRICTEST_WRITE_TRUST_MODE)


def _default_authorization(key) -> str:
    """那个键**根本不存在**时代表什么（出厂默认）；未知键落最严档。"""
    rule = _AUTHORIZATION_RULES.get(str(key or ""))
    return (rule[1] if rule is not None else STRICTEST_WRITE_TRUST_MODE)


def _authorization_from(source, key) -> str:
    """从一份配置 dict 里读一个授权键：缺键 → 出厂默认，存在（含 null/脏值）→ cleaner。"""
    if not isinstance(source, dict) or key not in source:
        return _default_authorization(key)
    return _clean_authorization(key, source.get(key))


def _clean_game_fps_process(value) -> str:
    """``game_fps_process`` 归一化：只留**一个纯 exe 名**（路径/引号/参数/元字符剥掉）。

    "纯 exe 名"是**安全契约**而不是排版洁癖：这个值只被拿去和进程的镜像名比对，
    永不拼进命令行、永不 shell、永不作为程序启动。归一化四步（**幂等**：把输出再喂
    一次得到同一个值，所以"存进去的值每次加载都被收敛"不会滚雪球）：

    ① **取最后一段路径**（``C:\\Games\\My Game\\game.exe`` → ``game.exe``）——用户直接
       粘整条路径（含带空格的目录名）是常态，不是错误；
    ② **剥首尾引号**（``"My Game.exe"`` → ``My Game.exe``）；
    ③ **明显参数串整段丢掉**：从第一个以 ``-`` 开头的空白段起（含它）全部不要
       （``game.exe --fullscreen`` → ``game.exe``、``My Game.exe -windowed`` →
       ``My Game.exe``）。**只有这一条**按空白分段，而且只按**普通空格**分——制表符/
       换行是控制字符，走第 ④ 步截断，不许被"合并成一个空格"粘进名字里；名字内部的
       空格是真名字的一部分，留着（连续空格收敛成一个）；
    ④ **从第一个非法字符处截断**（``game.exe; calc.exe`` → ``game.exe``、
       ``$(whoami).exe`` → ``""``）——截断而不是"删掉非法字符"，免得拼出一个既不是
       用户输入、也不对应任何进程的缝合名字；最后按 :data:`GAME_FPS_PROCESS_MAX_CHARS`
       限长（截断后再剥一次首尾空格，否则截在空格上会让归一化不幂等）。

    **为什么不按空白切 token**：这个值永不当命令行用（argv 是 list、``shell=False``），
    而 Windows 的进程镜像名**允许空格**——分空白会把合法名字 ``My Game.exe`` 截成
    ``My``（曾经如此），那是对用户输入的破坏，不是收紧。

    非 str / 空 / 截断后不含任何字母数字 → ``""``：**空 = 没有指定**，不是"随便挑一个
    帧率最高的程序"（不猜目标是产品口径，见设置页文案）。

    **已知边界**：参数在前、名字在后（``-windowed My Game.exe``）会被整条拒成 ``""``
    ——没有引号语法可用时，前导连字符段只能是参数；宁可让用户重填，也不把参数留在值里。
    带非 ASCII 字母的名字（``游戏.exe``）照收（判据是 isalnum，不是 ASCII 表）。
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    for separator in ("/", "\\"):
        text = text.rsplit(separator, 1)[-1]
    text = text.strip().strip("\"'")
    kept: list[str] = []
    for token in text.split(_GAME_FPS_PROCESS_SPACE):
        if not token:
            continue
        if token.startswith("-"):
            break
        kept.append(token)
    text = _GAME_FPS_PROCESS_SPACE.join(kept)
    cleaned = ""
    for char in text:
        if not _game_fps_name_char(char):
            break
        cleaned += char
    cleaned = cleaned[:GAME_FPS_PROCESS_MAX_CHARS].strip()
    if not any(char.isalnum() for char in cleaned):
        return ""
    return cleaned


def _clean_character_profiles(value) -> dict:
    """角色档案：当前先承载 click_talk_bindings，后续可扩展头像/人设字段。"""
    if not isinstance(value, dict):
        return {}
    cleaned = {}
    for character_id, profile in value.items():
        if not isinstance(profile, dict):
            continue
        bindings_raw = profile.get("click_talk_bindings")
        bindings = {}
        if isinstance(bindings_raw, dict):
            for action_id, texts in bindings_raw.items():
                if not isinstance(texts, list):
                    continue
                items = []
                for item in texts:
                    text = str(item).strip()
                    if text and text not in items:
                        items.append(text[:120])
                if items:
                    bindings[str(action_id)] = items
        entry = dict(profile)
        entry["click_talk_bindings"] = bindings
        cleaned[str(character_id)] = entry
    return cleaned


def _clean_collision_data(value: dict) -> dict:
    """归一化碰撞设置：collision_* 一组 7 键。

    从 Config._normalize_pet_settings 原样上提为模块级纯函数；清洗逻辑本体一行未改。
    """
    result = dict(value)
    result["collision_enabled"] = _bool_or_default(value.get("collision_enabled"), True)
    result["collision_restitution"] = _float_or_default(value.get("collision_restitution"), 0.82, 0.0, 1.0)
    result["collision_friction"] = _float_or_default(value.get("collision_friction"), 0.08, 0.0, 0.30)
    result["collision_mass_scale"] = _float_or_default(value.get("collision_mass_scale"), 1.0, 0.5, 2.0)
    result["collision_impulse_cap"] = _float_or_default(value.get("collision_impulse_cap"), 9000.0, 1000.0, 12000.0)
    result["collision_sound_enabled"] = bool(value.get("collision_sound_enabled", True))
    result["collision_sound_volume"] = _float_or_default(value.get("collision_sound_volume"), 0.70, 0.0, 1.0)
    return result


#: os.replace 的瞬时共享冲突判定用 WinError：ERROR_ACCESS_DENIED(5) 与
#: ERROR_SHARING_VIOLATION(32)。Windows 上 MSVCRT ``_wopen`` 的共享模式是
#: _SH_DENYNO（FILE_SHARE_READ|WRITE，**不含** FILE_SHARE_DELETE），所以
#: read_text 的读句柄还开着时 ``os.replace`` 覆盖同一文件即 WinError 5；
#: 杀软/索引服务扫描刚落盘的文件同样是 5/32。两者都会很快自行消失。
_REPLACE_CONFLICT_WINERRORS = (5, 32)
_REPLACE_RETRY_BASE_DELAY = 0.02   # 20ms 起步
_REPLACE_RETRY_MAX_DELAY = 0.2     # 封顶 200ms


def _is_replace_conflict(exc: OSError) -> bool:
    """该 OSError 是否属"马上重试就能过"的瞬时共享冲突。"""
    if isinstance(exc, PermissionError):
        return True
    return (getattr(exc, "winerror", None) in _REPLACE_CONFLICT_WINERRORS
            or exc.errno in (errno.EACCES, errno.EPERM))


def atomic_replace_with_retry(temp, target, attempts: int = 5) -> None:
    """``os.replace(temp, target)``，遇瞬时共享冲突时有界退避重试。

    实机背景（Windows，独立设置进程的「保存并退出」报"配置未能写入磁盘"）：
    主进程 3s 轮询 / 目录 watcher 触发的瞬时 ``read_text()`` 与设置进程
    ``os.replace(temp, config.json)`` 撞在同一配置文件上 → PermissionError
    (WinError 5) → ``Config.save`` 返回 False → 用户"什么都没调也关不了设置"。

    只重试共享冲突（PermissionError / WinError 5、32 / EACCES、EPERM）：这类
    失败重试代价仅秒级且会自愈；其它 OSError（ENOENT、ENOSPC、跨设备……）是
    真实错误，立即上抛交给调用方诚实上报，不做无谓等待。重试耗尽后最后一次
    异常照常上抛（调用方的失败分支不变）。
    """
    delay = _REPLACE_RETRY_BASE_DELAY
    limit = max(1, int(attempts))
    for attempt in range(1, limit + 1):
        try:
            os.replace(temp, target)
            return
        except OSError as exc:
            if attempt >= limit or not _is_replace_conflict(exc):
                raise
            time.sleep(delay)
            delay = min(delay * 2, _REPLACE_RETRY_MAX_DELAY)


#: ``reload()`` 里**采纳盘上显式 null** 的键白名单（缺陷 15）。
#:
#: 背景：设置页「恢复默认」是靠写 ``null`` 表达"撤掉覆写"（modern_settings_dialog
#: 保存菜单编排时，用户布局等于内置默认就写 None）。旧实现把显式 null 与"键缺失"
#: 一视同仁（``raw[key] is not None``），主进程 reload 拿不到 None，之后任何一次
#: ``save()``（整体写内存视图）又把旧覆写写回磁盘——"恢复默认"静默回滚。
#:
#: 只把**把 None 当合法取值（= 用内置默认）**的键放进来：``context_menu_layout``
#: 的消费者是 ``_clean_menu_layout_override`` 与菜单渲染层，None 就是"没有覆写"。
#: 白名单外的键维持旧口径（null 视为"未提供"，保留内存现值）——它们大多是数值/
#: 字符串键，消费者直接 ``float()``/``int()``/``str()`` 强转或区间夹取，采纳 None
#: 会在运行期抛异常（"修一个键顺手炸一片"）。新增键前先确认其全部消费者吃 None。
#:
#: 2026-10-07 加入位置三键（issue #220 M10）：``reset_to_defaults`` 把 rx/ry/
#: screen_name 写成 null 表达"没有位置记忆"（新装/重置后应落默认角落）。消费者本来
#: 就是这个口径：``window_placement.restore_position`` 见 None 即 ``_default_corner_
#: pos``，``overlay_shell._restore_position``/``_spawn_sprite_pos`` 同样按 None 分支，
#: ``window_placement.screen_available(host, None)`` 回落当前屏。不采纳则运行期内存里
#: 一直留着**重置前**的位置：之后任何一次 ``restore_position``（换屏/副屏上线）都会
#: 把桌宠送回旧位置，与刚写下的默认值自相矛盾。
_NULL_ACCEPTING_KEYS = frozenset({"context_menu_layout", "rx", "ry", "screen_name",
                                  # feature_activation 显式 null = 撤成「未判定」，
                                  # 下次启动重新走一次性迁移判定
                                  "feature_activation"})


_MISSING = object()


@dataclass(frozen=True)
class WriteIntent:
    """某键在**这次操作之前**的待写意图快照（见 :meth:`Config.capture_write_intent`）。

    ``explicit`` = 该键此前已被调用方点名要写（``Config._explicit_keys``）；
    ``pending`` / ``pending_value`` = 路由层（``SlotRoutedConfig._pending_main`` /
    ``_pending_slot``）此前是否登记过这一键、登记的是什么值。普通 ``Config`` 没有这一
    层，那两项恒为 ``(False, None)``。

    为什么要快照而不是"回滚时一律清空"：回滚只该撤掉**这次操作**产生的写意图。操作前
    就存在的合法意图（另一个入口已经点名要写这一键、表单里还有别的草稿）不是这次失败
    的一部分，删掉它等于替用户放弃一次他没放弃的提交。

    ``present`` / ``value`` = 该键在这份配置**内存里**此前是否存在、是什么值。回滚必须
    还原**操作前的内存值**，而不是"已提交的那一份"：两者可能不同（窄刷新只更新已提交
    快照、不动内存与编辑基线），拿已提交值回填会在内存里造出一份相对基线的普通差异，
    于是下一次**无关**保存照样把它写出去——那还是"失败的关闭变成以后每次都重新打开"，
    只是绕开了显式提交这条路（astra 五审）。
    """

    explicit: bool
    pending: bool = False
    pending_value: object = None
    present: bool = True
    value: object = None


#: **授权键**：运行态输入（确认面每次 ``ask()`` 现读），所以"已经落盘的是哪一档"必须
#: 单独记一份已提交快照，不能复用 :attr:`Config._save_baseline`。基线的职责是回答
#: "本地改了什么"（三方合并的对照面），``save()`` 成功后它会被内存那份覆盖——而那份
#: 内存可能还带着**别的进程已经改掉**的旧授权值（复审第二轮 P0-1）。
#:
#: 集合**由规则表推出**（2026-10-31）：两张表分开维护就会出现"进了快照却没进白名单"或
#: "键在表里、清洗器还是别人那一个"——后者会把 ``workspace`` 读成 ``confirm``。
#: 今天两个键：执行（`confirm` / `always`）与写文件（`confirm` / `workspace` / `always`）。
_AUTHORIZATION_KEYS = frozenset(_AUTHORIZATION_RULES)


def _keep_config_deletions(baseline: dict, local: dict, normalized: dict) -> None:
    for key in baseline.keys() | normalized.keys():
        if key not in local:
            normalized.pop(key, None)
        elif (isinstance(baseline.get(key), dict) and isinstance(local[key], dict)
              and isinstance(normalized.get(key), dict)):
            _keep_config_deletions(baseline[key], local[key], normalized[key])


def _merge_config_changes(baseline: dict, local: dict, latest: dict,
                          explicit=frozenset()) -> dict:
    """三方合并：``latest``（盘上）为底，只提交 ``local`` 相对 ``baseline`` 的差异。

    ``explicit`` = **显式提交**过的顶层键（``Config.set()`` 的调用方点名要写的键，
    见 ``Config._explicit_keys``）。这类键即使 ``local`` 等于 ``baseline`` 也要以本地
    提交值为准：基线回答的是"本地改了什么"，而"用户刚刚又提交了同一档"不是"没改"——
    另一个写者已经把盘上那份改掉时（本进程没 reload，基线还停在旧值），把显式提交
    当成"没动过"就是**保存成功却没生效**：用户点了开关、界面答应了、磁盘与运行态都
    还是另一档（复审三审 P1-1）。

    只对**标量/叶子**生效：显式提交的是 dict 时仍走下面的递归合并（``local`` 与
     ``baseline`` 相同的子键继续按"未改动"处理），否则整字典提交会把同字典里**别的
    进程刚改掉的兄弟叶**按本进程旧快照盖回去——那是复审第二轮盯过的丢更新。
    """
    result = copy.deepcopy(latest)
    for key in baseline.keys() | local.keys():
        before = baseline.get(key, _MISSING)
        after = local.get(key, _MISSING)
        if after is _MISSING:
            result.pop(key, None)
        elif before == after and key not in explicit:
            continue
        elif isinstance(after, dict) and (isinstance(before, dict) or before is _MISSING):
            disk = result.get(key)
            result[key] = _merge_config_changes(
                before if isinstance(before, dict) else {}, after,
                disk if isinstance(disk, dict) else {})
        else:
            result[key] = copy.deepcopy(after)
    return result


def _pet_profile_version(raw: dict) -> int:
    try:
        return int(raw.get("version", 1) or 1)
    except (TypeError, ValueError, OverflowError):
        return 1


def _has_click_sound_pack(raw: dict) -> bool:
    pack = raw.get("click_sound_pack")
    return (isinstance(pack, dict)
            and str(pack.get("kind") or "").strip().lower() in {"builtin", "file", "folder"})


def _migrate_pet_profile_values(data: dict, raw: dict) -> None:
    if _pet_profile_version(raw) < 2:
        data["scale"] = catalog.DEFAULT_SCALE
    if not _has_click_sound_pack(raw):
        old_path = str(raw.get("click_sound_path") or "").strip()
        data["click_sound_pack"] = (
            {"kind": "file", "id": "custom", "path": old_path}
            if old_path else _default_click_sound_pack())


def _normalize_pet_profile_values(data: dict) -> None:
    from . import physics as physics_mod

    data["scale"] = _float_or_default(data.get("scale"), catalog.DEFAULT_SCALE, 0.1, 4.0)
    data["playback_speed"] = _float_or_default(data.get("playback_speed"), 1.0, 0.1, 8.0)
    minimum = _float_or_default(data.get("self_talk_min_interval"), DEFAULT_SELF_TALK_MIN_INTERVAL, 5.0, 3600.0)
    maximum = _float_or_default(data.get("self_talk_max_interval"), DEFAULT_SELF_TALK_MAX_INTERVAL, 5.0, 3600.0)
    data["self_talk_min_interval"] = min(minimum, maximum)
    data["self_talk_max_interval"] = max(minimum, maximum)
    data["self_talk_duration_seconds"] = _float_or_default(
        data.get("self_talk_duration_seconds"), DEFAULT_SELF_TALK_DURATION_SECONDS, 1.0, 300.0)
    data["self_talk_image_dir"] = str(data.get("self_talk_image_dir") or "").strip()[:500]
    data["self_talk_image_scale"] = int(_float_or_default(data.get("self_talk_image_scale"), 100.0, 50.0, 300.0))
    data["self_talk_image_chance"] = int(_float_or_default(data.get("self_talk_image_chance"), float(DEFAULT_SELF_TALK_IMAGE_CHANCE), 0.0, 100.0))
    data["bubble_text_scale"] = int(_float_or_default(data.get("bubble_text_scale"), 100.0, 50.0, 300.0))
    data["self_talk_enabled"] = bool(data.get("self_talk_enabled", False))
    data["self_talk_speak_enabled"] = _bool_or_default(data.get("self_talk_speak_enabled"), False)
    data["self_talk_periodic_speak"] = _bool_or_default(data.get("self_talk_periodic_speak"), False)
    data["self_talk_texts"] = _clean_self_talk_texts(data.get("self_talk_texts"))
    bubble_style = str(data.get("self_talk_bubble_style") or "")
    data["self_talk_bubble_style"] = bubble_style if bubble_style in SELF_TALK_BUBBLE_STYLES else DEFAULT_SELF_TALK_BUBBLE_STYLE
    data["click_sound_enabled"] = bool(data.get("click_sound_enabled", True))
    data["click_sound_pack"] = _clean_click_sound_pack(data.get("click_sound_pack"))
    data["click_sound_volume"] = _float_or_default(data.get("click_sound_volume"), 0.70, 0.0, 1.0)
    data["roleplay_enabled"] = _bool_or_default(data.get("roleplay_enabled"), False)
    data["roleplay_scene"] = _clean_roleplay_text(
        data.get("roleplay_scene"), ROLEPLAY_SCENE_MAX_CHARS)
    data["roleplay_cast"] = _clean_roleplay_text(
        data.get("roleplay_cast"), ROLEPLAY_CAST_MAX_CHARS)
    data["throw_strength"] = physics_mod.normalize_throw_strength(str(data.get("throw_strength") or "standard"))
    data["drop_gravity"] = _bool_or_default(data.get("drop_gravity"), False)
    collision = _clean_collision_data(data)
    for key in ("collision_enabled", "collision_sound_enabled", "collision_sound_volume"):
        data[key] = collision[key]
    recycle = _float_or_default(data.get("ffmpeg_recycle_minutes"), 10, 0, 120)
    data["ffmpeg_recycle_minutes"] = 0 if recycle <= 0 else int(max(2.0, recycle))


def normalize_pet_profile_snapshot(raw: Any) -> dict:
    """纯每宠快照迁移与清洗；返回独立数据，不读盘、不构造 Config。"""
    from .pet_profiles import PER_PET_KEYS

    raw = raw if isinstance(raw, dict) else {}
    defaults = Config._initial_data()
    data = {key: defaults[key] for key in PER_PET_KEYS}
    data.update({key: copy.deepcopy(value) for key, value in raw.items()
                 if key in PER_PET_KEYS and (value is not None or key in _NULL_ACCEPTING_KEYS)})
    _migrate_pet_profile_values(data, raw)
    _normalize_pet_profile_values(data)
    return data


class Config:
    def __init__(self, base=None, instance_id: str | None = None):
        base = Path(base) if isinstance(base, str) else (base or _default_base())
        self.dir = base / APP_DIR_NAME
        # 多开隔离：--instance <id> 或 DSH_PET_INSTANCE 时使用独立配置文件，
        # 位置/大小/朝向等不再互相覆盖；不传时完全保持原行为。
        self.instance_id = (os.environ.get("DSH_PET_INSTANCE", "") if instance_id is None else instance_id).strip()
        self.path = self.dir / f"config-{self.instance_id}.json" if self.instance_id else self.dir / "config.json"
        self._migrate_legacy_config(base)
        # 副槽"整表落种"（把主配置整份复制成 config-slot-N.json）已随规范 §五 退役：
        # 每宠键的真值只经 ``pet_profiles.write_profile_settings`` 落进档案，生成子宠
        # 时的落种在 ``overlay_shell._build_slot_sprite`` / ``app.py`` 的 spawn 路径上
        # （``tests/test_single_process_spawn.py`` 锁"整表落种入口不再使用"）。
        self.data = self._initial_data()
        self._save_baseline = copy.deepcopy(self.data)
        # 授权键的**已提交快照**（见 `_AUTHORIZATION_KEYS` / `persisted_get`）：只在
        # `reload()` 拿到可信快照、`save()` 真的写完 payload、以及显式刷新时更新。
        self._persisted_auth: dict = {}
        # 本次编辑里**显式提交**过的键（`set()` 的调用方要求这一键以本地值为准，见
        # `_merge_config_changes`）。成功落盘后清空；失败保留，草稿下一次一起重试。
        self._explicit_keys: set[str] = set()
        self._reset_generation = None
        self._full_reset = False
        self.reload()
        self._normalize_pet_settings()

    @staticmethod
    def _initial_data() -> dict:
        """构造出厂默认配置数据（唯一来源）。

        ``__init__`` 与 :meth:`reset_to_defaults` 共用本方法：默认值只此一份，
        重置设置必须与首次启动落在同一组值上（两份字面量迟早会漂移）。
        """
        return {
            "version": 4,
            # 功能模块激活集合（SPEC：.scratch/feature-modules/SPEC.md）：
            # None = 未判定（一次性迁移判定的信号，由 pet/feature_activation.
            # decide_and_freeze 在启动早期写回）；判定后为
            # {"version": 2, "enabled": [...]}。合法空列表 = 用户明确选择纯核心。
            # 结构版本由 pet/feature_activation.CURRENT_VERSION 决定（v1 已判定的
            # 老配置在读取时经 _migrate_v1_to_v2 补齐新增模块，见该模块 docstring）。
            "feature_activation": None,
            "rx": None,
            "ry": None,
            "screen_name": None,
            "facing": "left",
            "scale": catalog.DEFAULT_SCALE,
            "spawn_inherit_size": True,  # 生小肥鱼继承主肥鱼大小（False 用 spawn_scale）
            "spawn_scale": catalog.DEFAULT_SCALE,  # 关闭继承时生小肥鱼使用的尺寸
            "spawn_inherit_dynamic_island": False,  # 生小肥鱼继承主肥鱼灵动岛（默认关=不开灵动岛）
            "user_customized": False,  # 批 C：仅当用户在该子肥鱼自己的设置界面保存过才置真
            "on_top": True,
            "show_dock_icon": True,
            "no_move": False,
            "floor_line_enabled": False,
            "character": catalog.DEFAULT_CHARACTER,
            "playback_speed": 1.0,
            "animation_gap_seconds": DEFAULT_ANIMATION_GAP_SECONDS,
            "self_talk_enabled": False,
            "self_talk_min_interval": DEFAULT_SELF_TALK_MIN_INTERVAL,
            "self_talk_max_interval": DEFAULT_SELF_TALK_MAX_INTERVAL,
            "self_talk_duration_seconds": DEFAULT_SELF_TALK_DURATION_SECONDS,
            "self_talk_image_scale": 100,  # 气泡配图显示尺寸百分比（50~300，100 = 默认）
            "self_talk_image_chance": DEFAULT_SELF_TALK_IMAGE_CHANCE,  # 出图概率百分比（0~100）
            "bubble_text_scale": 100,  # 气泡文字显示尺寸百分比（50~300，100 = 默认；气泡与字号一起放大）
            # 气泡独立鼠标穿透（issue #367）：默认**关** = 与加这一项之前逐调用一致
            # （气泡那块矩形照旧吃掉点击）。只有 Windows 有真的实现（WS_EX_TRANSPARENT），
            # 其它平台记着这个偏好但不生效——设置页那边置灰 + 说明原因。
            # 全局键（不进 PER_PET_SETTING_KEYS）：穿透能力是窗口级的，一只宠一套值
            # 只会让"点了能不能穿过去"变成猜谜。
            "bubble_click_through": False,
            "self_talk_texts": list(DEFAULT_SELF_TALK_TEXTS),
            "self_talk_image_dir": "assets/big_blue_fat_fish",
            "self_talk_bubble_style": DEFAULT_SELF_TALK_BUBBLE_STYLE,
            # Existing event wording: legacy is deliberately the default.
            "dialogue_mode": "legacy",
            "dialogue_phrases": dict(DEFAULT_DIALOGUE_PHRASES),
            "dialogue_last_scope": "",  # 台词编辑上次打开的层（""=全局；设置页专属文案入口记忆）
            # 场景扮演（每宠键：角色级场景卡；默认关 = 行为与旧版逐位一致）
            "roleplay_enabled": False,
            "roleplay_scene": "",
            "roleplay_cast": "",
            "mouse_through": False,
            "cursor_hidden_passthrough": True,
            "drag_physics": False,
            "drop_gravity": False,  # 静止放手下落：低速松手零初速受重力落地（#219，默认关=旧行为）
            "lock_position": False,  # 锁定位置：桌宠不可拖动（点击仍有效）
            "shift_drag": False,  # 按住 SHIFT+左键才能拖动
            "pet_opacity": 100,  # 桌宠窗口不透明度 10-100
            "context_menu_layout": None,
            "context_menu_appearance": dict(DEFAULT_CONTEXT_MENU_APPEARANCE),
            "menu_easter_egg": dict(DEFAULT_MENU_EASTER_EGG),
            # 动画菜单连播（#221）：默认 False = 点一个动作就把整条菜单链收起，
            # 菜单不再挡住桌宠。想连点多个动作连播的用户手改成 true（菜单行为类
            # 偏好，与 mem_* 同口径：不进设置页，config.json 里改）。
            "anim_menu_stay_open": False,
            "quick_launch_apps": [dict(item) for item in DEFAULT_QUICK_LAUNCH_APPS],
            "auto_hide_fullscreen": True,  # 全屏应用自动隐藏（Windows）
            # 允许桌宠跨屏（全局键、重启级）：开启后每块有桌宠的屏各一张合成窗，
            # 拖动可以跨显示器；关闭时全部桌宠只留在启动时那块屏。默认关 =
            # 单显示器用户与旧行为逐位相同（见 overlay_shell._cross_screen_allowed）。
            "allow_cross_screen": False,
            # 混合 DPI 跨屏（**试验**开关、重启级、默认关）：多块屏缩放不一致时
            # 是否允许桌宠离开自己那块屏。默认关 = 与 4.5.0 之前逐位相同——本机
            # 没有混合缩放的物理双屏，真实可见/可点无法验证，不可验证的路径不许
            # 变成默认（契约见 docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md）。
            "allow_cross_screen_mixed_dpr": False,
            # 跨屏**尺寸策略**（4.5 小项，全局键、重启级）：
            # ``keep`` = 保持大小（跨屏前后**实际显示的物理像素尺寸**不变，目标
            # scale 按 旧DPR/新DPR 换算）；``follow`` = 跟随缩放（沿用 4.5.0 之前
            # 的行为：scale 不动，物理尺寸随目标屏 DPR 变）。
            # 出厂默认 ``keep``（新装）；**升级用户的缺键迁移为 ``follow``**，
            # 见 ``_migrate_cross_screen_size_mode``——不静默改变老用户。
            "cross_screen_size_mode": CROSS_SCREEN_SIZE_MODE_KEEP,
            # 免打扰（issue #208）：右键菜单四档时长的默认档 + 全屏应用时自动等效
            # 免打扰。二者只描述**偏好**，当前是否在免打扰是运行态、不落盘。
            "quiet_minutes_default": DEFAULT_QUIET_MINUTES,
            "quiet_also_on_fullscreen": DEFAULT_QUIET_ALSO_ON_FULLSCREEN,
            "click_sound_enabled": True,  # 点击 Q 弹音效
            "click_sound_pack": _default_click_sound_pack(),
            "click_sound_volume": 0.70,
            # 动作专属音效（issue #344）：随角色包下发/自定义覆盖，默认**关**
            # （没有素材时它就是空态；有素材也要用户显式打开才出声）
            "action_sound_enabled": False,
            "action_sound_volume": 0.70,
            "slingshot_enabled": True,  # 弹弓弹射
            "throw_strength": "standard",  # gentle / standard / strong / crazy
            "idle_low_fps_enabled": False,  # 闲置降帧（灰度默认关）：长时间无交互时动画隔帧呈现
            "idle_low_fps_threshold": 30.0,  # 闲置阈值（秒）：超过该时长无交互且窗口可见才降帧
            "click_show_balance": False,  # 点击显示 DeepSeek 余额
            "click_show_self_talk": False,  # 点击随机显示自定义自言自语
            "self_talk_speak_enabled": False,  # 点击自言自语同句朗读（复用语音报时音频通道，默认关）
            # 周期气泡同句朗读（issue #347）。与点击朗读**分开**：周期气泡 20–60 秒一拍，
            # 默认开等于持续打扰。每宠键（台词与音量归属见 PER_PET_SETTING_KEYS）。
            "self_talk_periodic_speak": False,
            "self_talk_voice_precache_enabled": False,  # 台词/点击绑定本地语音预缓存（需本机 TTS 服务，默认关）
            "balance_refresh_minutes": 0,  # DeepSeek 余额自动刷新间隔（分钟，0=关闭）
            "balance_tier_labels_mode": "default",  # 峰谷提示文案：default / liangwen / custom
            "balance_tier_label_peak": "",  # 自定义“高峰”文本（custom 模式）
            "balance_tier_label_idle": "",  # 自定义“空闲”文本（custom 模式）
            "balance_tier_color_enabled": True,  # 峰谷提示颜色：高峰红/低谷绿
            "music_sing_enabled": False,  # 检测到后台播放音乐时自动播放唱歌动画
            "music_sing_grace_seconds": 6.0,  # 持续静音多久才判定音乐停止（避开间奏）
            "music_lyric_enabled": False,  # 在气泡里显示当前播放歌曲的歌词（Windows SMTC）
            "music_lyric_lead_seconds": 1.0,  # 歌词提前量（秒）：正值=歌词抢先于音频
            "music_lyric_cache_limit": 2000,  # 歌词缓存条数上限，超出按最旧淘汰
            # 浏览器媒体会话参与歌词/唱歌：默认关——浏览器把网页视频也上报成
            # 音乐类型（2026-10 实测 Edge/Chromium 播 B 站视频恒为 MUSIC），
            # 不否决就会对着视频显示「我在唱《视频标题》」。网页版音乐平台
            # 需要用户显式打开。
            "music_browser_media_enabled": False,
            # foobar2000 歌词（issue #228）：foobar 默认不注册 SMTC，这里改用它的
            # 主窗口标题当补充源。**默认关**：窗口标题分辨不出播放状态（foobar
            # 开着没在播时可能读到上一首），且只在 SMTC 没有在播会话时才生效。
            "foobar_lyrics_enabled": False,
            # foobar 窗口标题的 titleformat 串（「显示 → 默认用户界面 → 窗口标题」）。
            # 空 = 自动：不猜歌名/歌手顺序（见 pet/music/title.py）。出厂默认值随
            # 版本与主题变化，没有稳定契约，所以做成可配置而不是硬编码一份。
            "foobar_title_format": "",
            # 手动指定播放器路径 {播放器键（网易云/QQ音乐/酷狗/汽水）: exe 路径}：自动搜索找不到时的
            # 逃生口，也能在「设置 → 桌宠 → 播放器路径（高级）」里改（
            # settings_music.build_music_player_rows），空 = 走自动搜索。
            "music_player_paths": {},
            "agent_cost_enabled": False,  # Agent 本轮结束时显示消费金额（用余额差值估算）
            "golden_spin_on_click": False,  # 点击回应动画结束后自动接一段黄金回旋
            "golden_spin_direct": False,  # 点击触发黄金回旋时跳过点击动画，直接回旋并逐圈加速
            "edge_probe_enabled": False,  # 拖到屏幕左右边缘后自动进入探头姿态
            # 「回收内存」菜单动作（#210）：只作用于**别的**进程（自己/前台/自己
            # 的子进程/系统关键进程一律不碰，见 pet/memory_trim.py）。菜单动作类
            # 功能不进设置页，这两个键只存在于 config.json。
            "mem_skip_foreground": True,  # 跳过当前前台进程（不抖用户正在用的窗口）
            "mem_min_size_mb": 50.0,  # 工作集小于该值(MB)的进程不折腾
            "autostart_wanted": False,  # 用户曾开启过开机自启（用于启动自检：被安全软件清理时提醒）
            "harness_autostart": False,  # 随桌宠启动自动拉起（auto/service/web 目标=只起服务不开浏览器；桌面端目标=打开界面）
            # 自启目标：auto=只拉起 dsh 服务（不开浏览器、不开界面），与 service 同义；
            # service 显式写「只起服务」、web/desktop 是显式要界面的选择。
            # **只作用于「随桌宠启动」**：右键菜单/托盘的启动入口是显式选择，不受它影响；
            # 「重启/停止服务」始终只作用于 dsh web 服务进程。
            "harness_launch_target": "auto",
            "stream_capture_mode": False,  # 直播捕获兼容模式（Windows：Tool 窗口直播姬/OBS 枚举不到）
            "chat_background": "",  # 肥鱼牌小手机背景：空=纯色；builtin:* = 内置主题；否则为图片路径
            "modern_chat_background": "",  # 肥鱼版 DeepSeek 背景：空=纯色；否则为自定义图片路径
            "chat_background_opacity": 100,
            "chat_background_fill": "cover",
            "modern_chat_background_opacity": 100,
            "modern_chat_background_fill": "cover",
            "modern_chat_card_opacity": 84,
            "chat_bg_crops": {},  # 每个背景的用户自定义取景框 {背景标识: [x,y,w,h] 归一化}
            "character_aliases": {},  # 角色显示名别名 {角色id: 自定义名}，空名=恢复默认
            "character_profiles": {},  # 角色档案：{角色id: {click_talk_bindings: {动画id: [台词]}}}
            "chat_always_on_top": False,  # 聊天窗置顶
            "dynamic_island": _default_dynamic_island_data(),
            # —— 灵动岛附加指标（P1 Slice C）——
            # 岛胶囊上附加指标段的**有序列表**（段 id 字符串）。**列表序 = 用户
            # 优先级 = 收缩时尾部先被折叠**；合法 id = 内置段（network / cpu /
            # mem / gpu / fps，见 ``island_segments.BUILTIN_SEGMENT_IDS``）∪ 声明清单
            # 里的组件（``_clean_island_metrics`` 是准入口径；这里刻意不写死个数——
            # 每加一个内置段就要改一遍注释的那种计数迟早变假）。常量在
            # island_segments，不在这里写第二份字面量。默认空 = 只要主信息，
            # 升级用户不会突然多出指标。
            "island_metrics": [],
            # —— 游戏帧率段（island_metrics 的 fps 成员，默认关）——
            # 采集目标：foreground（默认）= 跟随前台程序；process = 只认下面那个程序名。
            # 只存用户的**偏好**：当前前台是谁由采集链路自己解析（含切换去抖），
            # 配置层不记录"现在正在采谁"——那是运行状态，不是设置。
            "game_fps_target_mode": GAME_FPS_DEFAULT_TARGET_MODE,
            # 指定程序名（仅 process 模式消费）：**纯 exe 名**（如 game.exe）。归一化会
            # 剥掉路径 / 参数 / 引号并按镜像名合法字符收紧（见 _clean_game_fps_process），
            # 它永远只用来比对进程镜像名，**不会被执行**（不拼命令行、不 shell、不启动）。
            # 空 = 没有指定（process 模式下等于"没有目标"，不是"随便挑一个"）。
            "game_fps_process": "",
            # —— 网络信息（issue #172）——
            # 灵动岛信息槽改显「延迟 + 上下行网速」。默认关：延迟探测每秒要发一次
            # 小包（单次往返在网约 160 字节，含 IP/UDP 头），属"要花流量"的能力，
            # 必须用户显式开启；网速读网卡计数器本身零流量，但它和延迟同槽展示，
            # 故同一个开关。
            # **已废弃为写入来源**（P1 Slice C）：真值搬到 island_metrics 的 network
            # 成员，本键只在**归一化阶段单向迁移**一次（判真 → 追加 network，然后
            # 自己置回 False；加载与 set() 都会跑归一化）。保留键名只为降级读取
            # 不炸档：旧版仍按它判断。
            "island_network_enabled": False,
            # 延迟探测间隔（秒），由 net_monitor.clamp_interval 夹到 [0.5, 60]。
            "network_probe_interval_seconds": 1.0,
            # 右键菜单「网络信息」入口显隐（弹窗只在打开时取一次数据，不轮询）。
            "network_info_menu_enabled": True,
            "proactive_screen": _default_proactive_screen_data(),
            "agent_link": _default_agent_link_data(),
            "file_interpret": _default_file_interpret_data(),
            "chat_ui_style": "modern",  # modern / classic（仅聊天窗口保留双实现）
            "chat_follow_pet": False,  # 聊天窗口是否跟随桌宠移动
            "system_notifications_enabled": True,  # 对话完成/失败时弹桌面系统通知
            "todo_reminder_enabled": True,  # 待办提醒总开关
            "todo_reminder_lead_minutes": 5,  # 待办提前提醒分钟数（0~60，0=不提前）
            # 待办语音播报：复用语音报时服务的音频通道（音色/语速/音调/音量同报时），
            # 故不新增独立的语音参数键。默认关闭（主动打扰型能力）。
            "todo_reminder_speak": False,  # 待办提醒是否语音播报
            # Personal Agent v3 定时任务调度器：默认关闭（D15，主动打扰型能力，
            # 2026-09-19 起由用户显式开启；开关在任务面板而不是设置页）。
            "scheduler_enabled": False,
            # 语音报时（edge-tts 在线 TTS + 台词/歌词每天整套换新、日内顺序轮换）
            "voice_chime_enabled": False,  # 语音报时总开关（默认关闭：主动打扰型功能，用户显式开启）
            "voice_chime_schedule": "hourly",  # hourly / every_30 / every_15 / every_5 / every_minute / custom
            "voice_chime_custom_times": "",  # 自定义时间点（HH:MM 逗号分隔，custom 模式生效）
            "voice_chime_voice": "zh-CN-XiaoxiaoNeural",  # edge-tts 音色
            "voice_chime_rate": 0,  # 语速偏移（%），-100~100
            "voice_chime_pitch": 0,  # 音调偏移（Hz），-50~50
            "voice_chime_volume": 80,  # 播放音量（0~100）
            "voice_chime_show_bubble": True,  # 报时气泡开关
            "voice_chime_show_quote": True,  # 台词/歌词开关
            "voice_chime_custom_quotes_zh": "",  # 自定义中文台词/歌词（一行一条，留空回退内置库）
            "voice_chime_custom_quotes_en": "",  # 自定义英文台词/歌词（一行一条，留空回退内置库）
            "chat_reply_voice_enabled": False,  # 助手回复朗读（默认关：主动打扰型；复用报时服务的音频通道）
            # 肥鱼助手（4.5.0 助手分离）：**唯一**新增的助手键。默认空 = 回退内置简版
            # 大肥鱼助手（`pet/assistant/persona.py`）；非空 = 用户自定义，应用前
            # strip 并截到 ASSISTANT_PERSONA_MAX_CHARS 字。助手不新增权限键——六项能力
            # 继续复用 chat_agent_*（历史命名债，见设计稿 §7.4）。
            "assistant_persona": "",
            # Harness 引擎开关（`pet/assistant/module.toml` 声明的那几项）。**这里必须有
            # 默认值**：`reload()` 只收出厂表里存在的键，配置文件里的未知键一律丢——
            # 少了这几行，开关就是死的（2026-11-13 D4 打包实测：把
            # `assistant_harness_args: ["--allow-interpreters"]` 写进 config.json，子进程
            # argv 里一个都没有，headless 的 `exec.run python …` 永远 Ask、工具
            # `not_started`）。默认值与 `harness_session` 的兜底逐字一致，所以补上它们的
            # 行为与"从未设置"完全相同；守卫：
            # tests/test_assistant_harness_wiring.py::test_the_harness_switches_survive_a_config_file_round_trip
            "assistant_harness_engine": "",       # 空 = 环境变量或 pipe 默认
            "assistant_harness_args": [],         # 原样交给 `pet-harness serve`
            "assistant_harness_root": "",         # 空 = <配置目录>/harness
            "assistant_harness_script": "",       # 空 = 用设置里的真实 provider
            "assistant_harness_approval": "ask",  # 与 APPROVAL_DEFAULT 同一取值
            # 运行时零读点：产品侧没有默认回合墙钟/空闲超时（只有显式配置或传输失联才
            # 收口），这个值不参与任何判定。键与默认值留着只为不丢旧用户盘上的值。
            # 守卫：tests/test_assistant_harness_timeout_is_not_consumed.py——任何模块把它
            # 当参数/下标读走都会红；别把它接回生产路径。
            "assistant_harness_timeout": 1800.0,
            # 关窗是否保留当前 Harness 回合；模块已声明，出厂表也必须收，否则 reload 丢键。
            "assistant_keep_running_on_close": False,
            "assistant_goal_autocontinue": True,
            # 助手的界面偏好的取值真源是 `pet/assistant/ui_prefs.py`：
            # 步骤展开态（`assistant_steps_expanded`）仍是偏好，出厂收起。
            # 2026-11-30（设置瘦身第一批）：`assistant_step_density` 不再是偏好——折叠行数
            # 固定 4 行（`ui_prefs.STEP_LINES`），卡片直接取常量、零读点。键与默认值留在这里
            # 只为不丢旧用户盘上那个值（登记在 `pet/features.py` 的 `legacy_config_keys`），
            # 与 `allow_cross_screen_mixed_dpr` 同一条纪律：撤掉可见承诺，不删数据。
            # 同批 A5 删掉「忙时按回车」那一档与它的键 `assistant_busy_send`：Enter 恒
            # 排队、Ctrl+Enter 恒插话是口径不是偏好，留一个没人读的键就是死开关。
            "assistant_step_density": "compact",
            "assistant_steps_expanded": False,
            # 思考面板的展开偏好（`harness_session.set_reasoning_preference` 写它）。它一直
            # 被写进盘却没进白名单 ⇒ 重启后读不回来，"用户设过"就成了一句假话；本批把
            # 它与步骤那一键一起收进来，两处折叠态的持久化因此对称。
            "assistant_reasoning_expanded": False,
            # W30-N07（2026-11-17，裁决 §4）：这一行先被写成"空 = 这一轮没有独立验证"
            # （假话），后又被改成"空 = 产物档"（当时是真的，现在也不是了）。产品侧已
            # **删掉"缺省就补一份产物 spec"这条默认**：`harness_session
            # .verification_default()` 对空串返回 `None` —— 这一轮**不声明独立判据**，
            # Harness 按第五终态 `delivered_unverified` 收口（答复照常交付、界面静默标签），
            # 答复照常交付。为什么不替用户补：补出来的 artifacts 与用户自己声明的
            # artifacts 在提交里长得一模一样，那个区别就再也找不回来。
            # 显式写 off / none / false / 0 / no 是**另一件事**：用户明说不要判据，读数
            # 同样是 `None`，但界面说的那句话不同（`settings.verify_mode_facts` 两档分开
            # 写）。畸形写法在提交前可见拒绝，不许静默退回"没有判据"。
            # W58（2026-11-17）：同一项也是产物档的唯一落点——写 `artifacts` 或
            # `{"mode": "artifacts"}` 就是"按产物校验"，序列化仍在
            # `harness_session.verification_spec` 一处（没有第二个键）。
            # 守卫：`tests/test_assistant_settings_engine.py::
            # test_the_verify_default_comment_matches_verification_default`
            # 与 `tests/test_assistant_artifacts_verify_config.py`。
            "assistant_harness_verify": "",       # 空 = 不声明独立判据（不替用户补判据）
            # W9-EXEC-TIER（2026-11-15）：**可见执行档**。Astra 的裁决
            # （`HARNESS-V2-CAPABILITY-PLAN` F 节第 3 行）把解释器授权从藏在 argv 里的
            # `--allow-interpreters` 改成用户能看见的三档：
            # `read-only`（只读：不写、零 spawn）/ `workspace`（工作区协作：可写当前工作区，
            # 可跑 Python/Node/测试）/ `host-auto`（本机自动执行：无人值守也跑，连拆不开的
            # 命令写法也执行）。**缺键取出厂默认，脏值取最严（只读）**——与两个授权键同一
            # 口径，理由见 `harness_session.exec_tier`。
            # 它不是沙箱开关：三档都只是"这台机器上的普通进程用你的用户权限跑"，文案里
            # 不许写"沙箱"。守卫：tests/test_assistant_harness_exec_tier.py
            "assistant_harness_exec_tier": "workspace",
            "chat_memory_enabled": True,  # 对话全局记忆注入总开关（档 A 手动钉；关 = system 不附「关于用户的记忆」段）
            "chat_memory_auto_extract": True,  # 档 B：回复后静默自动提炼记忆（默认开：被动形成；关 = 只手动钉）
            "chat_memory_extract_interval": 5,  # 提炼频率：每 N 轮回复提炼一次（1=每轮；共创者定稿 5）
            # Personal Agent v0（2026-10-21）：对话里可调工具的总开关 + 工具循环轮数上限 +
            # 本地只读白名单的**追加**目录（分号分隔；默认桌面/文档/下载恒在，写错的项丢弃）。
            # 属于 chat 模块内的子开关，不单独成 feature 模块。
            "chat_agent_tools": True,
            # P0：默认 10 轮（旧 5 轮跑不完一次「读多文件→改→测→读失败→再改→复测」）；
            # 硬上限由 `pet/chat/agent_tools.py::MAX_ROUNDS_LIMIT`（16）夹取。
            "chat_agent_tool_rounds": 10,
            "chat_agent_fs_roots": "",
            # Personal Agent（4.5.0 UX 返工：用户反馈"安全划太死"）：受控写与受控执行
            # **默认开启**——助手默认就能干活，工作区根唯一且与只读白名单分离，默认就是
            # 桌面根目录。执行每���仍然弹确认框（`pet/chat/exec_confirm`），默认开不新增
            # 任何免确认通道。旧配置的旧默认在 reload 里一次性迁移（见
            # `_migrate_agent_write_defaults`）。
            "chat_agent_write_enabled": True,
            "chat_agent_write_root": default_agent_write_root(),
            # 对话自动压缩（滚动摘要，发送侧生效）：较早历史换成一段滚动摘要，
            # 原文仍全量留在会话 JSON / UI。阈值按**未被摘要覆盖**的消息计。
            "chat_auto_compact": True,  # 总开关；关 = 不调度、不注入旧摘要（已落盘 summary 保留）
            # 思考档位：**进程级**启动意图（`--reasoning-effort none|low|medium|high`），
            # 空串 = 自动（不传这个参数，端点用它自己的默认）。改档位下一轮起生效。
            "chat_reasoning_effort": "",
            "chat_compact_trigger_messages": 40,  # 未覆盖消息条数达到即触发（与发送窗口默认 40 对齐）
            "chat_compact_trigger_chars": 24000,  # 未覆盖消息总字符数达到即触发（与 history_char_limit 对齐）
            "chat_compact_keep_recent": 12,  # 尾部保留不摘要的最近消息条数（范围 4-100）
            # dream 整理（SPEC-v2c-dream §13.1；Q1 定「首发默认关」：不让后台**自动**
            # 改写用户数据默认发生，手动入口不受此键限制）
            "chat_memory_dream_enabled": False,  # 空闲时自动整理记忆（合并重复/封存过时/提示矛盾）
            "chat_memory_dream_idle_hours": 3,  # 离开多久算空闲（1–24；还要求无在飞任务）
            "chat_memory_dream_min_interval_hours": 24,  # 两次自动整理的最小间隔（6–168）
            "chat_memory_dream_fact_archive_days": 120,  # 多久没被用到的事实算过时（30–730，封存不删除）
            # 受控执行 v2（SPEC-v2-controlled-exec §1.15）：4.5.0 UX 返工起**默认开**
            # （用户反馈"安全划太死"），依赖 `chat_agent_tools` 开。默认开的是**能力**，
            # 不是授权：每次执行仍要过一次确认框，确认只覆盖那一次。预算/超时是代码
            # 常量，不做成配置键（避免用户调大预算绕过产品约束）；禁用 latch 独立于
            # 本开关，拨开关清不掉（§2.5.6）。
            "chat_agent_exec": True,
            # 授权档位（2026-10-25）：`confirm` = 每次执行都弹确认框（默认），
            # `always` = 免确认执行（用户显式打开，UI 走二次确认）。**能力 ≠ 授权**：
            # 上一行的 `chat_agent_exec` 决定"能不能执行"，本键只决定"执行前问不问"。
            # **授权 ≠ 无约束**：`always` 下预算/单槽/指纹账本/围栏/审计链一个字都不变，
            # 被 latch 时照样零执行；它是**持久**选择（不随重启复位、不自动过期）。
            "chat_agent_exec_trust_mode": "confirm",
            # 写文件授权档位（2026-10-31，P7 第二批）：`confirm` 逐条确认 / `workspace`
            # 工作区内新建不问、覆盖与移动要问 / `always` 都不问。
            # **出厂默认是 `always`**，它就是"引入写授权之前"的逐调用行为——默认用户
            # 一个字节的体验都不变；要更严由用户在助手设置里显式选（即时写盘）。
            # 这个键是**授权**键：进 `_AUTHORIZATION_CLEANERS`，只认落盘的那一份。
            "chat_agent_write_trust_mode": "always",
            # 合成后端：edge（edge-tts，免 Key）/ mimo（小米 MiMo TTS，OpenAI 兼容接口，
            # API Key 存系统钥匙串）/ sapi（Windows 本地语音）/ doubao（豆包 2.0）；
            # 主后端失败时按 fallback 自动回退另一个。
            # 默认 edge（2026-10-13 改，原为 mimo）：面向公众发包时，陌生人装上就要能听见
            # 声音——mimo / doubao 都要用户自备 API Key，拿它们当默认等于新装即静音；
            # edge 不需要任何凭据，且失败照走既有自动回退。只改仓库默认值，不动任何人
            # 本机 config.json 里的显式取值。
            "voice_chime_tts_backend": "edge",  # edge / mimo / sapi / doubao
            "voice_chime_tts_fallback": True,  # 主后端失败自动回退 edge
            "voice_chime_mimo_model": "mimo-v2.5-tts",  # 或 mimo-v2.5-tts-voicedesign
            "voice_chime_mimo_voice": "冰糖",  # 内置音色 id（中文名即 id）
            "voice_chime_mimo_style": "",  # 风格指令（自然语言，留空用模型默认）
            "voice_chime_sapi_voice": "",  # SAPI5 本地音色（留空＝自动挑中文音色）
            "voice_chime_sapi_rate": 0,  # SAPI5 语速 −10..10（0 为系统默认）
            "voice_chime_doubao_speaker": "zh_female_peiqi_uranus_bigtts",  # 豆包 2.0 音色
            "voice_chime_doubao_pitch": 15,  # 豆包本地变调百分比（0–30）
            # W10：DeepSeek 语音（`pet/tts/deepseek.py`）的音色。后端 id 走上面的
            # `voice_chime_tts_backend`（值为 "deepseek"）；API Key 只存系统钥匙串
            # （`tts/deepseek_api_key`），**没有**配置键——与豆包同一口径。
            # 这个键在出厂表与 reload 白名单里都有：漏一边，改音色就要重启。
            "voice_chime_deepseek_voice": "stella",  # stella（女声）/ tide（男声）
            # W10：抓取备选后端（本机抓不到时把 URL 交给 DeepSeek 的 fetch 接口）。
            # **默认 False**：关着时交给 Harness 的声明与环境与接线前逐字节一致，
            # `web.fetch` 行为不变。开它等于同意「这一档会把 URL 发给第三方去抓」。
            "assistant_web_fetch_fallback": False,
            # 节日提醒（农历/24 节气/西方节日；命中当日用气泡告知并附氛围匹配文案）。
            # 总开关默认关闭：属"主动打扰"型功能，升级后不应突然冒出来，由用户显式开启。
            "festival_reminder_enabled": False,  # 节日提醒总开关
            "festival_reminder_cn": True,  # 中国节日
            "festival_reminder_solar_terms": True,  # 24 节气
            "festival_reminder_west": True,  # 西方节日
            "festival_reminder_mode": "times",  # times（按次数）/ custom（自定义时间点）
            "festival_reminder_count": 2,  # times 模式提醒次数（1~6，均匀铺在 09:00–21:00）
            "festival_reminder_times": "09:00",  # custom 模式时间点（HH:MM 逗号分隔）
            "festival_reminder_show_quote": True,  # 是否附诗词/引文
            # 节日语音播报：复用语音报时服务的音频通道（音色/语速/音调/音量同报时），
            # 故不新增独立的语音参数键。默认关闭。开启后同一分钟由节日让报时让位。
            "festival_reminder_speak": False,  # 节日提醒是否语音播报
            # 以下两键是**配置兼容键**（4.5.0 死开关收口）：无运行时读点、无设置行/控件。
            # 历史上它们是"有控件、零读点"的死开关（节日动画 / 我的生日），本批撤掉可见
            # 承诺但保留键与默认值——旧用户的值原样留在盘上。要恢复就得先有真实实现
            # （节日 → 动作名映射表 / 生日提醒路径），不要只把控件加回来。
            "festival_reminder_animation": True,  # （保留）节日提醒是否播匹配动画
            "festival_birthday": "",              # （保留）旧生日值，页面不再读写
            "festival_custom_quotes_cn": "",  # 自定义中文文案（一行一条，追加到内置库）
            "festival_custom_quotes_west": "",  # 自定义西文文案（一行一条，追加到内置库）
            # 每日一签（设置页在「互动 · 趣味」标签）。**纯日期驱动、零个人信息**：签只跟
            # 日期有关，不碰生日/坐标这类字段，因此不需要隐私守卫（见 DEV-HANDOVER 的隐私铁律）。
            # 总开关**默认开**：与报时/节日不同，它是用户主动拉取的（不点不出声、
            # 不主动冒泡），默认关只会让第一次点击撞上一句"功能已关闭"（天气同口径）。
            "divination_enabled": True,
            "divination_speak": False,  # 抽签时念解曰（复用报时服务的音频通道）
            "divination_hint": True,  # 当天没看时，第一次点桌宠冒一行提示
            # 运行时状态：今天抽到几号 / 本轮抽过哪些 / 签册。放一个键里，
            # 免得为"今天抽了什么"新增四个顶层键。
            "divination_state": {},
            # 天气（右键菜单「查看天气」/「天气城市」，issue #209）。**默认开**：
            # 与报时/节日不同，它是纯拉取型——不点不发请求、不主动冒泡，默认关掉
            # 只会让第一次点击撞上一句"功能已关闭"。默认**不猜城市**：气泡永远会
            # 把城市名报出来，与其猜一个大概率不对的城市，不如给一句可执行的引导
            # （"还没选天气城市：右键菜单 → 天气城市 → 添加城市…"）。
            # 全局快捷键（进程级，不随每宠不同）：空串 = 未绑定。
            # 三个动作见 pet/hotkeys.py 的 ACTIONS；写进来时按 hotkey_spec 收成
            # 规范形式，不认识的一律清空（配置里不存脏值）。
            "hotkey_open_chat": "",
            "hotkey_look_screen": "",
            "hotkey_screen_capture": "",
            "weather_enabled": True,  # 天气功能总开关
            "weather_city": "",  # 当前城市（空 = 还没选，菜单会引导去添加）
            "weather_city_list": [],  # 城市清单（全局，上限 12，见 weather.MAX_CITIES）
            # 城市 → 中国天气网地区码。存在的意义是**同名城市**（朝阳 北京 / 辽宁）
            # 的身份：只有名字时每次查询都会命中检索接口的第一条，用户选了第二项
            # 也白选。机器维护（添加城市时写入），手改无害。
            "weather_city_codes": {},
            **DEFAULT_COLLISION_SETTINGS,
            "media_prewarm": "balanced",  # full / balanced / minimal 素材首帧预热力度
            # 批10-A3：默认 32→8MB。预测式预热（批10-A1）落地后，首帧 LRU 只需
            # 装「瞬时交互核 pinned（click/turn/drag）+ 1-2 个预测位」；idle/move
            # 由预测机制与 LRU 热度自然覆盖，不再常驻。
            "first_frame_cache_max_mb": 8,  # 首帧缓存全局预算（MB），低配机可调小
            # 批10-A1 预测式接力预热：当前动画墙钟剩余 ≤ 该提前量（毫秒）时，
            # 帧驱动提前掷骰决定下一动画并在后台预解码其首帧进 LRU（Phase 1）。
            "predict_prewarm_lead_ms": 350,  # 提前量（ms），范围 200-600
            # 批11-B1：ffmpeg 圈边界定期回收阈值（分钟）。长寿循环 reader 在圈
            # 边界驻留时按进程存活时长评估回收：达到该值 → 不 park/re-arm，正常
            # 退出杀进程、下一次 start() 自然 fresh spawn（把 47→64MB 的 ffmpeg
            # 内部累积周期性清零）。0 = 关闭回收（回退保险）；否则范围 [2, 120]。
            "ffmpeg_recycle_minutes": 10,
            # 批5.3：同角色共享解码链（进程内帧扇出）开关，默认开。多宠恒为
            # 进程内多窗/多 sprite（`experimental_single_process_spawn` 键已随
            # 4.4b 退役删除），关掉即回每窗独立解码。
            "experimental_shared_decode": True,
            # 设置页进程隔离：默认开 = 设置页拉到独立进程（--settings），关窗即
            # 进程退出，OS 连锅端走首开留下的字体/样式/模块高水位（无卸载 API）；
            # False = 完全回退进程内对话框旧路径（排障/回退保险，不新增控件）。
            "settings_process_isolation": True,
            "chat": _default_chat_data(),
        }

    def _migrate_legacy_config(self, base) -> None:
        """旧版各变体共用 %APPDATA%/dsh-pet-standalone；升级后首次运行时
        把该目录的 config.json 与 sessions/ 一次性复制到变体独立目录，
        避免用户设置与聊天会话“消失”。仅在新目录尚不存在时执行。"""
        if self.instance_id:
            return  # 多开实例不参与旧版迁移，避免把单开配置复制给每个实例
        if APP_DIR_NAME == "dsh-pet-standalone" or self.path.exists():
            return
        legacy = base / "dsh-pet-standalone"
        if not (legacy / "config.json").is_file():
            return
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy / "config.json", self.path)
            src_sessions = legacy / "sessions"
            if src_sessions.is_dir():
                shutil.copytree(src_sessions, self.dir / "sessions", dirs_exist_ok=True)
        except OSError:
            pass

    def reload(self) -> bool:
        """从磁盘重读一份可信快照进内存；返回**这次有没有真的拿到**。

        ``False`` = 没拿到（目录锁抢不到 / 文件读不到 / 内容不可信 / 明确不是对象），
        内存保持原样。返回值的两个用处：:meth:`discard_unsaved_drafts` 据此如实告诉
        用户"退回基线后有没有与磁盘核对过"；`AppShell` 的 watcher 据此**不把这次**
        **变更记成已应用**（否则读不出来的那一份会被去重门当成已经应用过）。

        **读不到就必须撤权（复审三审 P0-1）**：授权档位是运行态输入，而"读不出来"绝
        不等于"还有授权"。所以每条失败出口都先 :meth:`_withdraw_persisted_authorization`
        ——运行态回落到逐条确认，直到下一次真的读到可信快照。
        """
        if not self.path.is_file():
            # 盘上还没有这份配置：没有可核对的快照，内存里那份就是基线（不是失败）。
            # 授权键照旧要有一个已提交值，而盘上**一个都没有** = 未授权（fail-closed）。
            self._record_persisted_authorization(None)
            return True
        from . import config_write_lock as cwl

        try:
            with cwl.config_write_lock(self.dir):
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                generation = self._read_reset_generation()
                if (self._reset_generation is not None
                        and generation != self._reset_generation
                        and self.data != self._save_baseline):
                    raise cwl.JsonStateError("reset 前的未保存草稿不能绑定到新代次")
        except cwl.ConfigWriteError as exc:
            logging.warning("重读配置未取得可信快照: %s (%s)", self.path, exc)
            self._withdraw_persisted_authorization(f"重读配置失败（{exc}）")
            return False
        except (OSError, ValueError):
            from . import slot_manager as slot_manager_mod

            slot_manager_mod.backup_corrupt_config(self.path)
            self._withdraw_persisted_authorization("配置不可读")
            return False
        if not isinstance(raw, dict):
            from . import slot_manager as slot_manager_mod

            slot_manager_mod.backup_corrupt_config(self.path)
            self._withdraw_persisted_authorization("配置不是 JSON 对象")
            return False
        old_version = _pet_profile_version(raw)
        chat = raw.get("chat") if isinstance(raw.get("chat"), dict) else {}
        legacy = {}
        if "chat_enabled" in raw:
            legacy["enabled"] = raw["chat_enabled"]
        if "chat_system_prompt" in raw:
            legacy["default_system_prompt"] = raw["chat_system_prompt"]
        legacy_provider = {}
        if raw.get("chat_api_url"):
            legacy_provider["base_url"] = raw["chat_api_url"]
        if raw.get("chat_model"):
            legacy_provider["model"] = raw["chat_model"]
        if raw.get("chat_api_key"):
            legacy_provider["api_key"] = raw["chat_api_key"]
        if legacy_provider:
            legacy["providers"] = {"openai-main": legacy_provider}
        merged = dict(legacy)
        merged.update(chat)
        # secret 只进不出：磁盘重载不得冲掉内存中的 key。
        # _redacted_data() 写盘时会剔除 chat.providers 下的明文 api_key /
        # vision_api_key（keyring 不可用时 key 只存内存 self.data），因此磁盘文件
        # 里没有这两项。这里若某 provider 在磁盘数据里缺 api_key/vision_api_key
        # 但合入前的内存里有，则保留内存值，避免设置对话框重开（自 config.reload()
        # 从磁盘重载）把用户未重启就丢掉的 key 覆盖成空。新旧两套设置对话框都走
        # 这条 reload() 路径，一处修复全覆盖。
        previous_chat = self.data.get("chat")
        previous_providers = previous_chat.get("providers") if isinstance(previous_chat, dict) else None
        merged_chat = _merge_chat_data(merged)
        self.data["chat"] = merged_chat
        if isinstance(previous_providers, dict):
            raw_providers = merged.get("providers")
            raw_providers = raw_providers if isinstance(raw_providers, dict) else {}
            merged_providers = merged_chat.get("providers")
            if isinstance(merged_providers, dict):
                for provider_id, merged_provider in merged_providers.items():
                    if not isinstance(merged_provider, dict):
                        continue
                    previous_provider = previous_providers.get(provider_id)
                    if not isinstance(previous_provider, dict):
                        continue
                    raw_provider = raw_providers.get(provider_id)
                    raw_provider = raw_provider if isinstance(raw_provider, dict) else {}
                    if "api_key" not in raw_provider and previous_provider.get("api_key"):
                        merged_provider["api_key"] = previous_provider["api_key"]
                    if "vision_api_key" not in raw_provider and previous_provider.get("vision_api_key"):
                        merged_provider["vision_api_key"] = previous_provider["vision_api_key"]
        for key in (
            "rx",
            "ry",
            "screen_name",
            "facing",
            "scale",
            "on_top",
            "show_dock_icon",
            "no_move",
            "floor_line_enabled",
            "character",
            "spawn_inherit_size",
            "spawn_scale",
            "spawn_inherit_dynamic_island",
            "user_customized",
            "playback_speed",
            "animation_gap_seconds",
            "self_talk_enabled",
            "self_talk_min_interval",
            "self_talk_max_interval",
            "self_talk_texts",
            "self_talk_duration_seconds",
            "self_talk_image_dir",
            "self_talk_image_scale",
            "self_talk_image_chance",
            "bubble_text_scale",
            # 2026-10-31 issue #367：气泡独立鼠标穿透（新键；别的进程改了之后要跟得上）
            "bubble_click_through",
            "self_talk_bubble_style",
            "mouse_through",
            "cursor_hidden_passthrough",
            "drag_physics",
            "drop_gravity",
            "dialogue_mode",
            "dialogue_phrases",
            "dialogue_last_scope",
            "roleplay_enabled",
            "roleplay_scene",
            "roleplay_cast",
            "context_menu_layout",
            "lock_position",
            "shift_drag",
            "pet_opacity",
            "context_menu_appearance",
            "quick_launch_apps",
            "menu_easter_egg",
            "anim_menu_stay_open",
            "auto_hide_fullscreen",
            "quiet_minutes_default",
            "quiet_also_on_fullscreen",
            "click_sound_enabled",
            "click_sound_pack",
            "click_sound_volume",
            "action_sound_enabled",
            "action_sound_volume",
            "slingshot_enabled",
            "throw_strength",
            "idle_low_fps_enabled",
            "idle_low_fps_threshold",
            "click_show_balance",
            "click_show_self_talk",
            "self_talk_speak_enabled",
            "self_talk_periodic_speak",
            "self_talk_voice_precache_enabled",
            "balance_refresh_minutes",
            "autostart_wanted",
            "harness_autostart",
            "harness_launch_target",
            "stream_capture_mode",
            "allow_cross_screen",
            "allow_cross_screen_mixed_dpr",
            "cross_screen_size_mode",
            "music_sing_enabled",
            "music_sing_grace_seconds",
            "music_lyric_enabled",
            "music_lyric_cache_limit",
            "music_lyric_lead_seconds",
            "music_browser_media_enabled",
            "foobar_lyrics_enabled",
            "foobar_title_format",
            "music_player_paths",
            "agent_cost_enabled",
            "golden_spin_on_click",
            "golden_spin_direct",
            "edge_probe_enabled",
            "mem_skip_foreground",
            "mem_min_size_mb",
            "balance_tier_labels_mode",
            "balance_tier_label_peak",
            "balance_tier_label_idle",
            "balance_tier_color_enabled",
            "chat_background",
            "modern_chat_background",
            "chat_background_opacity",
            "chat_background_fill",
            "modern_chat_background_opacity",
            "modern_chat_background_fill",
            "modern_chat_card_opacity",
            "chat_bg_crops",
            "chat_ui_style",
            "chat_follow_pet",
            "system_notifications_enabled",
            "todo_reminder_enabled",
            "todo_reminder_lead_minutes",
            "todo_reminder_speak",
            "scheduler_enabled",
            "voice_chime_enabled",
            "chat_reply_voice_enabled",
            "assistant_persona",
            # Harness 引擎开关：配置文件里这几个键必须能被读回来，否则
            # `pet/assistant/module.toml` 声明的开关整条是死的（2026-11-13 D4 打包实测：
            # `assistant_harness_args: ["--allow-interpreters"]` 写了但 reload 丢掉，
            # headless 的 `exec.run python …` 永远 Ask ⇒ 工具 `not_started`）。
            # 守卫：tests/test_assistant_harness_wiring.py
            # ::test_the_harness_switches_survive_a_config_file_round_trip
            "assistant_harness_engine",
            "assistant_harness_args",
            "assistant_harness_root",
            "assistant_harness_script",
            "assistant_harness_approval",
            "assistant_harness_timeout",
            "assistant_harness_verify",
            "assistant_keep_running_on_close",
            "assistant_goal_autocontinue",
            # 界面偏好两键 + 思考展开态（同一个 `ui_prefs` 家族）：写盘却读不回来 = 死
            # 开关，重启后回落默认而用户以为自己设过（同 `assistant_harness_args` 的教训）。
            # `assistant_step_density` 已经零读点（2026-11-30 固定 4 行），仍留在白名单里，
            # 理由与 `assistant_harness_timeout` / `allow_cross_screen_mixed_dpr` 相同：
            # 不进白名单，旧用户盘上那个值下一次 reload 就被当未知键丢掉。
            "assistant_step_density",
            "assistant_steps_expanded",
            "assistant_reasoning_expanded",
            # W9-EXEC-TIER：可见执行档必须能被读回来；漏掉它这一档就是死开关（同下面那句
            # 关于 `assistant_harness_args` 的教训）。
            "assistant_harness_exec_tier",
            "chat_memory_enabled",
            "chat_memory_auto_extract",
            "chat_memory_extract_interval",
            "chat_agent_tools",
            "chat_agent_tool_rounds",
            "chat_agent_fs_roots",
            "chat_agent_write_enabled",
            "chat_agent_write_root",
            "chat_auto_compact",
            # 思考档位：进程级启动意图（`--reasoning-effort`）。不在这张白名单里就等于
            # 一个**写盘却读不回来**的死开关——重启后回落自动档，用户以为设过。
            "chat_reasoning_effort",
            "chat_compact_trigger_messages",
            "chat_compact_trigger_chars",
            "chat_compact_keep_recent",
            "chat_memory_dream_enabled",
            "chat_memory_dream_idle_hours",
            "chat_memory_dream_min_interval_hours",
            "chat_memory_dream_fact_archive_days",
            "chat_agent_exec",
            # 2026-10-25 授权档位：设置进程写盘后主进程必须能读到（缺这一行则改档位要重启）
            "chat_agent_exec_trust_mode",
            # 2026-10-31 写文件授权档位（同上：不进白名单则改档位要重启）
            "chat_agent_write_trust_mode",
            "voice_chime_schedule",
            "voice_chime_custom_times",
            "voice_chime_voice",
            "voice_chime_rate",
            "voice_chime_pitch",
            "voice_chime_volume",
            "voice_chime_show_bubble",
            "voice_chime_show_quote",
            "voice_chime_custom_quotes_zh",
            "voice_chime_custom_quotes_en",
            "voice_chime_tts_backend",
            "voice_chime_tts_fallback",
            "voice_chime_mimo_model",
            "voice_chime_mimo_voice",
            "voice_chime_mimo_style",
            "voice_chime_sapi_voice",
            "voice_chime_sapi_rate",
            "voice_chime_doubao_speaker",
            "voice_chime_doubao_pitch",
            # W10：DeepSeek 语音音色 / 抓取备选开关（不进白名单则改了要重启）
            "voice_chime_deepseek_voice",
            "assistant_web_fetch_fallback",
            "festival_reminder_enabled",
            "festival_reminder_cn",
            "festival_reminder_solar_terms",
            "festival_reminder_west",
            "festival_reminder_mode",
            "festival_reminder_count",
            "festival_reminder_times",
            "festival_reminder_show_quote",
            "festival_reminder_speak",
            "festival_reminder_animation",
            "festival_birthday",
            "festival_custom_quotes_cn",
            "festival_custom_quotes_west",
            "divination_enabled",
            "divination_speak",
            "divination_hint",
            "divination_state",
            "weather_enabled",
            "weather_city",
            "weather_city_list",
            "weather_city_codes",
            "character_aliases",
            "character_profiles",
            "chat_always_on_top",
            "dynamic_island",
            "island_metrics",
            "game_fps_target_mode",
            "game_fps_process",
            "island_network_enabled",
            "network_probe_interval_seconds",
            "network_info_menu_enabled",
            "collision_enabled",
            "collision_restitution",
            "collision_friction",
            "collision_mass_scale",
            "collision_impulse_cap",
            "collision_sound_enabled",
            "collision_sound_volume",
            "media_prewarm",
            "first_frame_cache_max_mb",
            "predict_prewarm_lead_ms",
            "ffmpeg_recycle_minutes",
            "experimental_shared_decode",
            "settings_process_isolation",
            "hotkey_open_chat",
            "hotkey_look_screen",
            "hotkey_screen_capture",
            "feature_activation",
        ):
            if key not in raw:
                continue
            value = raw[key]
            if value is None and key not in _NULL_ACCEPTING_KEYS:
                # 「键缺失」= 磁盘没提供（保留内存现值）；「显式 null」= 该键被撤成
                # 默认（只对 _NULL_ACCEPTING_KEYS 生效，口径见该常量）。
                continue
            self.data[key] = value
        if "proactive_screen" in raw:
            self.data["proactive_screen"] = _merge_proactive_screen_data(raw["proactive_screen"])
        if "agent_link" in raw:
            self.data["agent_link"] = _merge_agent_link_data(raw["agent_link"])
        if "file_interpret" in raw:
            self.data["file_interpret"] = _merge_file_interpret_data(raw["file_interpret"])
        # **授权键单独一刀（复审 P1-4，fail-closed）**：普通键的「缺失 = 保留内存现值」
        # 规则对授权键是 fail-open 的——另一个进程把 `chat_agent_exec_trust_mode` 删掉或
        # 写成 null 之后，本进程会一直拿着旧的 `always` 直到重启，而界面与文档都说
        # "关掉立刻恢复逐条确认"。所以授权键在这里**逐个重读一遍**：缺键与 null 都按
        # 各自的 cleaner 收回最严档（脏值同样回落）。写文件那一档同理（2026-10-31）：
        # 删掉写档位不能等于"回到免确认"。
        # 它们仍然留在上面的白名单里：写盘的那份值是同一个真值，只是判据更严。
        # **缺键取出厂默认、脏值取最严**（`_authorization_from`）：升级上来的用户盘上
        # 没有写档位这一行，那不是"用户要逐条确认"，而是"从没选过"。
        for _key in _AUTHORIZATION_KEYS:
            self.data[_key] = _authorization_from(raw, _key)
        self._migrate_click_sound_config(raw)
        self._migrate_decode_broker_config(raw)
        self._migrate_menu_template_config(raw)
        self._migrate_cross_screen_size_mode(raw)
        # 旧默认工作区/开关的一次性迁移：必须在基线快照之前调用，这样「撤销改动」
        # 不会把用户退回迁移前那份（旧目录 + 两个 false）。
        migrated = self._migrate_agent_write_defaults()
        self.data["version"] = 4
        self._migrate_plaintext_keys_to_keyring()
        self._save_baseline = copy.deepcopy(self.data)
        # 授权键的已提交快照来自**本次读到的 raw**（不是内存副本，也不复用基线）。
        self._record_persisted_authorization(raw)
        for key in migrated:
            # 迁移改的是「本地」与「基线」两份，不摘基线就永远写不动：`save()` 只提交
            # 「本地 vs 基线」的差异，差异为零 = 盘上那份旧值一直留着，于是每次启动都
            # 重新迁一遍（用户显式关掉的开关会被反复抬起来）。摘掉 = 「盘上这一项还是
            # 旧默认」，下一次 save() 把新值写过去——与 `old_version < 2` 摘 `scale`
            # 是同一条做法。
            self._save_baseline.pop(key, None)
        if legacy:
            self._save_baseline["chat"] = copy.deepcopy(chat)
        else:
            raw_providers = chat.get("providers")
            if isinstance(raw_providers, dict):
                for provider_id, provider in raw_providers.items():
                    base_provider = self._save_baseline["chat"]["providers"].get(provider_id)
                    if not isinstance(provider, dict) or not isinstance(base_provider, dict):
                        continue
                    for ref in ("api_key_ref", "vision_api_key_ref"):
                        if base_provider.get(ref) != provider.get(ref):
                            if ref in provider:
                                base_provider[ref] = provider[ref]
                            else:
                                base_provider.pop(ref, None)
        if old_version < 2:
            self._save_baseline.pop("scale", None)
        if raw.get("click_sound_path") and not _has_click_sound_pack(raw):
            self._save_baseline.pop("click_sound_pack", None)
        self._reset_generation = generation
        return True

    def _record_persisted_authorization(self, source: dict | None) -> None:
        """把本次**成功提交/读取**的授权值记成运行态快照（复审第二轮 P0-1）。

        ``source`` 只有两个合法来源：``reload()`` 读到的 ``raw`` 与 ``save()`` 真正写出去
        的 ``payload``。``None`` = 盘上什么都没有（每个键取**出厂默认**：那是"用户从没
        选过"，不是"用户选了最严那一档"——写文件档位的出厂默认是 ``always``，与引入写
        授权之前逐调用一致）。

        为什么不复用 `_save_baseline`：基线是**编辑差异**的对照面，`save()` 成功后它被
        内存那份覆盖，而内存可能还带着别的进程已经改掉的旧授权值（三方合并保住了磁盘上
        的 `confirm`，基线却把 `always` 复制回去）。基线的答案始终是"本地改了什么"，
        授权要问的是"磁盘上现在是哪一档"——所以它单独一份。
        """
        if not isinstance(source, dict):
            self._persisted_auth = {
                key: _default_authorization(key) for key in _AUTHORIZATION_KEYS}
            return
        self._persisted_auth = {
            key: _authorization_from(source, key) for key in _AUTHORIZATION_KEYS}

    def _withdraw_persisted_authorization(self, reason: str) -> None:
        """读不到可信授权 → 把运行态授权**撤销**成最严档（复审三审 P0-1）。

        这里换掉的是"读不出来就当没授权"，不是新增一档状态：确认面只回答"此刻免不免
        确认"，而"读不出来"不构成授权——与 ``reload()`` 缺键、显式 ``null`` 是同一条
        fail-closed 口径。留着上一次的 ``always`` 是最坏的一种"借用"：磁盘已经被外部
        改成 ``confirm``，本进程刷新撞上锁超时，于是运行态继续免确认执行，而这一档再也
        不会自己回来（下一次读到的值与"已提交"相同，没人会再动它）。

        **每个键各撤到自己的最严档**（2026-10-31）：执行撤到 ``confirm``，写文件也撤到
        ``confirm``（三档里最严那一档）——写这边撤到"出厂默认 ``always``"就等于把撤权做成了
        放行，那正是这条路径要防的事。

        下一次成功读盘/写盘由 :meth:`_record_persisted_authorization` 覆盖回去；
        ``reason`` 只进日志，界面读的是 ``persisted_get``（因此天然显示"关"）。
        """
        self._persisted_auth = {
            key: _clean_authorization(key, None) for key in _AUTHORIZATION_KEYS}
        logging.warning("授权状态读不到可信快照，运行态回落逐条确认: %s", reason)
    def refresh_persisted_authorization(self) -> bool:
        """只把授权键的已提交快照更新成**磁盘上那一份**；草稿与编辑基线一个字节不动。

        为什么需要这条窄口（复审第二轮 P1-2）：设置面是 ``SlotRoutedConfig``，主配置有
        未保存草稿时它的 ``reload()`` 跳过 ``_main.reload()``（保住编辑基线，这是对的），
        于是**撤权**也被"还有别的未保存草稿"挡住——外部入口已经关掉免确认，本进程的
        broker 仍按旧快照自动批准、徽标继续亮着。授权是运行态输入，它的发布必须独立于
        表单草稿同步：这里只读一次盘、只更新授权快照。

        返回是否拿到一份可信快照：盘上没有这份配置（含被删）按**撤销**处理（照
        ``reload()`` 缺键的口径收回 `confirm`，那是 fail-closed 方向）；锁抢不到/内容
        损坏 → 先撤权（:meth:`_withdraw_persisted_authorization`，运行态断然按逐条确认）
        再返回 ``False``，调用方据此**不得**把这次刷新当成已生效（复审三审 P0-1：
        "读不出来"既不是"仍有授权"，也不是可以悄悄留用的上一次值）。
        """
        if not self.path.is_file():
            self._record_persisted_authorization(None)
            return True
        from . import config_write_lock as cwl

        try:
            with cwl.config_write_lock(self.dir):
                raw, status = cwl.read_json_dict(self.path)
        except (OSError, ValueError, cwl.ConfigWriteError) as exc:
            logging.warning("刷新已落盘授权快照失败: %s (%s)", self.path, exc)
            self._withdraw_persisted_authorization(f"刷新授权快照失败（{exc}）")
            return False
        if status == "missing":
            self._record_persisted_authorization(None)
            return True
        if status != "ok" or not isinstance(raw, dict):
            logging.warning("刷新已落盘授权快照时配置不可信: %s (%s)", self.path, status)
            self._withdraw_persisted_authorization(f"刷新授权快照时配置不可信（{status}）")
            return False
        self._record_persisted_authorization(raw)
        return True

    def persisted_get(self, key, default=None):
        """读**上一次成功提交**的那一份，不读未保存的草稿。

        为什么需要它（复审 P0-1）：授权档位是**运行态**输入（确认面每次 `ask()` 现读）。
        `set()` 改的是共享内存，`save()` 才落盘——如果运行态也跟着 `get()` 走，那么
        「set 完成 → 写盘还在等锁」这段窗口里 worker 已经能免确认执行了。授权只认**已经
        落盘**的那一份，所以写盘失败、写盘进行中、以及任何"只改了内存"的状态，
        `persisted_get` 都还是磁盘上那份。

        授权键（``_AUTHORIZATION_KEYS``）读**独立的已提交快照**（复审第二轮 P0-1）：基线
        只回答"本地改了什么"，`save()` 成功后它被内存覆盖，于是刚写出 confirm 的文件与
        运行态的 `always` 自相矛盾。其余键维持旧口径（取基线），与
        :attr:`has_local_changes` 同源；两条路上缺键都返回 ``default``（授权键因此天然
        fail-closed 到 `confirm`）。
        """
        if key in _AUTHORIZATION_KEYS:
            committed = getattr(self, "_persisted_auth", None)
            if isinstance(committed, dict) and key in committed:
                return committed[key]
        baseline = getattr(self, "_save_baseline", None)
        if not isinstance(baseline, dict):
            return default
        return baseline.get(key, default)

    @property
    def has_local_changes(self) -> bool:
        """内存是否偏离"最后一次成功保存/读取"的基线 = 这份内存里有本视图自己的未写差异。

        只给"要不要动这份内存"的只读判断用（``SlotRoutedConfig.absorb_persisted_globals``）：
        脏的时候任何 reload / 整值重放都会破坏编辑基线——reload 会把基线换成盘上那份，
        于是本地差异只能靠"整值重放"恢复，而整值重放会把**没碰过的同字典兄弟叶**按旧快照
        盖回内存，下一次 ``save()`` 的递归合并就把兄弟叶当成"本地差异"提交，另一份视图刚
        写成功的那个叶被静默覆盖。判据与 ``reload`` / ``save`` 内部那句
        ``self.data != self._save_baseline`` 同源，不另立第二份脏判据。
        """
        return self.data != self._save_baseline

    def discard_unsaved_drafts(self) -> tuple[bool, str]:
        """放弃内存里还没成功落盘的草稿：退回最后一次成功保存/读取的那一份，**不写盘**。

        只有一处调用方：设置窗里用户明确选了「放弃未保存的改动并关闭」。为什么不能
        只清调用方的待写区——``set()`` 改的就是**这份内存**（``data``），而 ``save()``
        失败时只保证"磁盘没被改坏"（它把 ``data`` 还原成进入本次保存前的那一份，而
        那一份已经带着用户的草稿）。草稿留在 ``data`` 里，下一次**无关**的保存就会把它
        当成"本地差异"按叶键合并落盘（实机审查 CF01：明确放弃过的尺寸改动被后续速度
        保存重新提交）。

        四件不做的事：不写盘、不推进/回滚代次侧车、不回滚磁盘上已经写成功的值、不新增
        keyring 写入（``reload()`` 里那条既有的"磁盘明文 key 迁进 keyring"是它自己的老
        行为，不是这里新加的）。做法是先退回 ``_save_baseline``（"最后一次成功"的那份，失败
        时它就是唯一可信的落点），再按磁盘重读核对一次：读到就用磁盘上那份（外部写者的
        新值顺带吸收进来），读不到就停在基线上——两条路上"被放弃的值不会再被写回"都
        成立（基线与草稿的差异已经归零）。

        **显式写集合一起作废**：被放弃的草稿里那些"点名要写"的键不能活着等到下一次
        无关保存（那正是"明确放弃过的改动被后续保存重新提交"的同一条毛病）。

        返回 ``(是否与磁盘核对过, 没能核对时的配置文件路径)``：``False`` 时调用方必须
        把"草稿作废了、但没能核对磁盘"如实告诉用户，不许假称放弃完全成功。
        """
        self.data = copy.deepcopy(self._save_baseline)
        self._explicit_keys.clear()
        if self.reload():
            return True, ""
        return False, str(self.path)

    def reset_to_defaults(self) -> bool:
        """把全部设置恢复出厂默认，仅保留 chat 域密钥类字段（见 ``CHAT_SECRET_FIELDS``）。

        铁律：
        - 默认值走 ``_initial_data``（与首次启动同一份字面量），不另建第二份默认；
        - 落盘走 :meth:`save` 的既有原子写路径（临时文件 + ``atomic_replace_with_retry``，
          脱敏也在同一处），因此与设置页「批量改配置 + 一次性落盘」范式一致：主进程的
          config watcher 看到的要么是重置前、要么是重置后的完整文件，没有中间态；
        - 落盘失败整体回滚内存（返回 False），不留"内存已是默认、磁盘还是旧值"的错位。

        保留集的落点（缺一即"文案承诺保留密钥、行为却丢密钥"）：
        - 默认集里已有的 provider（``openai-main``）：只回填凭据字段，名字/地址/模型等
          其余字段按重置口径回默认；
        - 默认集里没有的 provider（用户自建/中转站）：重建一个**只装凭据**的最小条目
          （显示名 + 凭据），否则凭据无处安放——keyring 不可用时明文只存在内存里，
          条目一没了明文就永久丢失。骨架之外一律不留（地址/模型回默认模板），所以它
          不是"看起来配好了"的服务商，只是钥匙的容器，也不会被自动选中
          （``active_provider`` 回默认那个）。
        本方法从不触碰 ``SecretStore``：keyring 条目是外部状态，删它才是数据丢失。
        """
        carried = chat_secret_carryover(self.data.get("chat"))
        previous = self.data
        self.data = self._initial_data()
        providers = self.data["chat"]["providers"]
        for provider_id, kept in carried.items():
            kept = dict(kept)
            name = kept.pop("name", None)
            provider = providers.get(provider_id)
            if not isinstance(provider, dict):
                provider = {"name": name or provider_id}
                providers[provider_id] = provider
            provider.update(kept)
        self._full_reset = True
        try:
            if not self.save():
                self.data = previous
                return False
            return True
        finally:
            self._full_reset = False

    def _migrate_plaintext_keys_to_keyring(self) -> None:
        """加载时把磁盘遗留的明文 API Key 迁移进 keyring。

        v4.0.4/4.0.5 起 _redacted_data() 写盘时剔除 chat.providers 下的明文
        api_key/vision_api_key，但 SecretStore.set 只在设置对话框保存时调用——
        老版本（≤v4.0.0）磁盘上的明文 key 从未进过 keyring，升级后首次写盘即被剔除，
        重启后 resolve_api_key 拿不到任何值，聊天/视觉 401 静默失效。
        此处补迁移：keyring 已有值不覆盖（与 resolve_api_key 的 keyring 优先序一致），
        仅丢弃明文；set 失败（keyring 不可用）保留内存明文，维持原兜底行为。
        幂等：迁移成功后内存/磁盘均无明文，重复 reload 无副作用；不主动 save()，
        写盘剔除交给下次正常保存。
        """
        chat = self.data.get("chat")
        providers = chat.get("providers") if isinstance(chat, dict) else None
        if not isinstance(providers, dict):
            return
        try:
            from .chat.models import SecretStore, credential_store_usable  # 惰性导入，且只实例化一次
        except ModuleNotFoundError as exc:
            # 无聊天功能的独立打包会明确排除 pet.chat；配置仍可被
            # 通用入口加载，因此不能让一次迁移检查阻止桌宠启动。
            if exc.name == "pet.chat" or str(exc.name or "").startswith("pet.chat."):
                return
            raise
        store = None  # 惰性：盘上没有明文 Key 时连它都不建——SecretStore 构造即 import keyring
        for provider_id, provider in providers.items():
            if not isinstance(provider, dict):
                continue
            for key_field, ref_field, default_ref in (
                ("api_key", "api_key_ref", f"provider/{provider_id}"),
                ("vision_api_key", "vision_api_key_ref", f"provider/{provider_id}/vision"),
            ):
                plaintext = str(provider.get(key_field) or "")
                if not plaintext.strip():
                    continue
                ref = str(provider.get(ref_field) or "").strip()
                if not ref and ref_field in provider:
                    # 显式空引用 + 明文 = 配置自带的明文凭据：不迁移、不构造
                    # SecretStore（无凭据后端也能直接用这把明文）。
                    continue
                if store is None:
                    # 只在真的要迁移时才付这笔钱（本机实测 import keyring ≈320ms）。
                    # 升级后绝大多数用户的盘上早已没有明文 Key，拿不到节省的开销
                    # 却落在每一次 Config() 上——主宠启动与设置窗开窗都要等它。
                    store = SecretStore()
                if not credential_store_usable(store):
                    # 后端不可用时保留内存明文，也不写入一个并未真正存进钥匙串的引用。
                    continue
                target_ref = ref or default_ref
                if store.get(target_ref) or store.set(target_ref, plaintext):
                    if not ref:
                        provider[ref_field] = target_ref
                    provider.pop(key_field, None)

    def _migrate_agent_write_defaults(self) -> tuple[str, ...]:
        """4.5.0 UX 返工：旧默认工作区 + 旧默认开关的一次性迁移。

        背景：4.4.0 的出厂值是「工作区 = `<桌面>/肥鱼工作区`，写关、执行关」。用户
        反馈这套默认"安全划太死"，工作区还多套了一层目录。新出厂值是「工作区 = 桌面
        根目录，写开、执行开（执行仍每次确认）」。

        迁移判据**只有一个**：盘上读进来的工作区根仍然是那个旧目录（realpath +
        normcase 比对，含 OneDrive 重定向桌面）。成立时做两件事：

        - 工作区根 → `default_agent_write_root()`（桌面根目录）；
        - 写/执行两个开关里**还是 false** 的那个 → true。

        返回被改写的键（`reload` 据此把它们从基线里摘掉，让下一次 `save()` 把新值
        真正写进盘——见那里的注释）。

        为什么这样就够了、也不需要新的内部标记键：

        - 用户自己改过目录（或改过开关后保存过）→ 盘上的根已经不是旧目录 → 一个字
          都不碰。保存写的是整份 `self.data`，所以「迁过一次 → 用户关掉某开关 → 保存」
          之后盘上是「桌面根 + false」，下次启动判据不成立，显式关闭稳定保留；
        - 从来没保存过的旧配置 → 每次启动重跑同一条迁移，结果幂等；
        - 旧版本没写过任何标记，新加的标记也认不出"这次是有意关的还是旧默认"，所以
          标记键在这里不增加信息量——它只会多一个配置键和一条迁移债。
        """
        raw_root = self.data.get("chat_agent_write_root")
        if not _is_legacy_agent_write_root(raw_root):
            return ()
        self.data["chat_agent_write_root"] = default_agent_write_root()
        changed = ["chat_agent_write_root"]
        for key in ("chat_agent_write_enabled", "chat_agent_exec"):
            if not _bool_or_default(self.data.get(key), False):
                self.data[key] = True
                changed.append(key)
        logging.getLogger(__name__).info(
            "旧默认工作区已迁移到桌面根：%s（一并打开的开关：%s）",
            self.data["chat_agent_write_root"],
            "、".join(changed[1:]) or "无")
        return tuple(changed)

    def _migrate_click_sound_config(self, raw: dict) -> None:
        """旧版 click_sound_path 迁移为 click_sound_pack。"""
        _migrate_pet_profile_values(self.data, raw)

    def _migrate_decode_broker_config(self, raw: dict) -> None:
        """批5.3：decode_broker_enabled 退役（shm broker 下线，共享解码改由
        进程内 DecodeFanoutHub 承担）。迁移语义（SETTINGS-CHANGE-GATES）：读旧值
        → 记一次 info → 忽略（键从 defaults/白名单移除，不再归一/进入 self.data）。"""
        if getattr(self, "_decode_broker_migrated", False):
            return
        if "decode_broker_enabled" in raw:
            old = raw.get("decode_broker_enabled")
            logging.getLogger(__name__).info("配置键 decode_broker_enabled 已退役（批5.3 共享解码改为进程内 fan-out），忽略旧值 %r", old)
            raw.pop("decode_broker_enabled", None)
        self._decode_broker_migrated = True

    def _migrate_cross_screen_size_mode(self, raw: dict) -> None:
        """4.5 小项：跨屏尺寸策略的**缺键迁移**（老用户保持"跟随缩放"）。

        语义边界（SETTINGS-CHANGE-GATES「旧 key 有明确去向」的镜像：这次是"新 key
        在有老配置时取老行为"）：

        - **盘上已有配置**（``raw`` 非空且没有本键）⇒ 老用户：写 ``follow``，
          即"跨屏前后 scale 不动、物理尺寸随目标屏 DPR 变"——与 4.5.0 之前逐位
          相同，不让一次升级悄悄换掉观感；
        - **全新安装**（没有任何配置文件 / ``raw`` 为空）⇒ 保留出厂默认 ``keep``；
        - 键已存在（用户或旧版本写过）⇒ 一律不动。

        幂等：迁移只改内存与基线（把该键从 ``_save_baseline`` 摘掉），下一次自然
        save 才落盘；重复调用不会把用户后来选的 ``keep`` 改回 ``follow``——判据是
        "**盘上这一份**缺不缺这个键"，缺才迁。
        """
        if "cross_screen_size_mode" in raw:
            return
        if not raw:
            return                          # 全新安装：出厂默认就是 keep
        self.data["cross_screen_size_mode"] = CROSS_SCREEN_SIZE_MODE_FOLLOW
        # 与 `_migrate_agent_write_defaults` 同一手法：把"盘上这一项缺失"记成一次
        # 显式写意图，下一次 save 一定带它落盘（否则差异算法可能把它当默认值略过）。
        explicit = getattr(self, "_explicit_keys", None)
        if isinstance(explicit, set):
            explicit.add("cross_screen_size_mode")
        # 摘基线 = "盘上这一项还是缺失"，下一次 save 才会写过去（同
        # `_migrate_agent_write_defaults` 的做法）；不摘则差异为零、永远写不动。
        baseline = getattr(self, "_save_baseline", None)
        if isinstance(baseline, dict):
            baseline.pop("cross_screen_size_mode", None)

    def _migrate_menu_template_config(self, raw: dict) -> None:
        """2026-10-08：右键菜单模板键退役（旧版扁平菜单全量删除，只剩现代树）。

        迁移语义（SETTINGS-CHANGE-GATES「旧 key 有明确去向」）：读旧值 → 记一次
        info → 丢弃。**不报错、不回退、不写回**——旧存档里不论写着 ``legacy``、
        ``modern`` 还是脏值，表现都是"什么都没发生"：菜单永远是现代树，键在下一次
        save()（落盘的是 ``self.data``，键已不在其中）时从文件里消失。

        主配置与每个 slot 配置各走一次本方法（所有实例都是同一条构造路径），因此
        子肥鱼那份 ``config-slot-N.json`` 同样被清。

        幂等且可重复调用：``save`` 落盘前对**盘上那份**再跑一次同一实现（合并以盘
        上内容为底，不清就写回）。日志只记一次（``_menu_template_migrated``）。
        """
        if "context_menu_template" in raw:
            if not getattr(self, "_menu_template_migrated", False):
                logging.getLogger(__name__).info(
                    "配置键 context_menu_template 已退役（旧版右键菜单全量删除，"
                    "菜单恒为现代树），忽略旧值 %r", raw.get("context_menu_template"))
            raw.pop("context_menu_template", None)
        self._menu_template_migrated = True

    @staticmethod
    def _clean_phrase_events(events) -> dict:
        """清洗单层 dialogue 事件映射 {event: list[str] | str}（值上限 8 条/240 字符）。"""
        if not isinstance(events, dict):
            return {}
        cleaned = {}
        for key, value in events.items():
            if not str(key).strip():
                continue
            if isinstance(value, list):
                items = [item.strip()[:240] for item in value if isinstance(item, str) and item.strip()]
                if not items:
                    continue
                cleaned[str(key)] = items[:8]
            elif isinstance(value, str) and value.strip():
                cleaned[str(key)] = value.strip()[:240]
        return cleaned

    # dialogue 文案占位符迁移表：旧字段名（链路语义曾错位/曾与协议保留字段撞名）
    # → 新字段名。加载时幂等替换（新文案不含旧占位符即 no-op），只在用户
    # 自定义 dialogue_phrases 上执行；内置 preset JSON 直接改源文件。
    _DIALOGUE_PLACEHOLDER_MIGRATIONS = (
        ("{source}", "{failureType}"),
        ("{errorText}", "{errorMessage}"),
    )

    # 事件键改名表：旧事件键（曾按状态码命名）→ 新语义键。内置 preset JSON 直接
    # 改源文件；用户自定义 dialogue_phrases 里的旧键在加载时迁移一次（幂等）。
    # 新键已存在时以新配置为准，丢弃旧键（不合并、不留别名）。
    _DIALOGUE_EVENT_KEY_MIGRATIONS = (
        ("rate_limit.one", "model_access.one"),
        ("rate_limit.many", "model_access.many"),
    )

    @classmethod
    def _migrate_dialogue_phrase_fields(cls, phrases) -> None:
        """迁移 dialogue_phrases（global/agents 各层文案）里的旧事件键与旧占位符。

        先按 ``_DIALOGUE_EVENT_KEY_MIGRATIONS`` 改键，再把 list/str 值里的旧占位符
        替换为新名（``_DIALOGUE_PLACEHOLDER_MIGRATIONS``）。原地修改；对新配置
        （无旧键、无旧占位符）幂等无副作用。
        """
        if not isinstance(phrases, dict):
            return
        stack = [phrases]
        while stack:
            node = stack.pop()
            if not isinstance(node, dict):
                continue
            for old_key, new_key in cls._DIALOGUE_EVENT_KEY_MIGRATIONS:
                if old_key not in node:
                    continue
                if new_key in node:
                    node.pop(old_key)  # 新配置优先：同名新键已在，丢弃旧键
                else:
                    node[new_key] = node.pop(old_key)
            for key, value in node.items():
                if isinstance(value, str):
                    replaced = value
                    for old, new in cls._DIALOGUE_PLACEHOLDER_MIGRATIONS:
                        replaced = replaced.replace(old, new)
                    if replaced != value:
                        node[key] = replaced
                elif isinstance(value, list):
                    for i, item in enumerate(value):
                        if not isinstance(item, str):
                            continue
                        replaced = item
                        for old, new in cls._DIALOGUE_PLACEHOLDER_MIGRATIONS:
                            replaced = replaced.replace(old, new)
                        if replaced != item:
                            value[i] = replaced
                elif isinstance(value, dict):
                    stack.append(value)

    def _normalize_pet_settings(self):
        target = str(self.data.get("harness_launch_target") or "auto").strip().lower()
        self.data["harness_launch_target"] = target if target in ("auto", "service", "web", "desktop") else "auto"
        dialogue_mode = str(self.data.get("dialogue_mode") or "legacy").lower()
        self.data["dialogue_mode"] = dialogue_mode if dialogue_mode in {"legacy", "whale_maid", "custom"} else "legacy"
        raw_phrases = self.data.get("dialogue_phrases")
        if isinstance(raw_phrases, dict) and ("global" in raw_phrases or "agents" in raw_phrases):
            # 统一预设双层 {global: events, agents: {agent_key: events}}
            preset = {}
            global_events = raw_phrases.get("global")
            preset["global"] = self._clean_phrase_events(global_events)
            agents = {}
            raw_agents = raw_phrases.get("agents")
            if isinstance(raw_agents, dict):
                for agent_key, events in raw_agents.items():
                    agent_cleaned = self._clean_phrase_events(events)
                    if str(agent_key).strip() and agent_cleaned:
                        agents[str(agent_key)] = agent_cleaned
            preset["agents"] = agents
            self.data["dialogue_phrases"] = preset
        else:
            # 旧单层 {event: [...]}：视为 global
            self.data["dialogue_phrases"] = self._clean_phrase_events(raw_phrases)
        # 旧占位符迁移（{source}→{failureType} 等；新配置幂等 no-op）
        self._migrate_dialogue_phrase_fields(self.data.get("dialogue_phrases"))
        _normalize_pet_profile_values(self.data)
        self.data["animation_gap_seconds"] = _float_or_default(self.data.get("animation_gap_seconds"), DEFAULT_ANIMATION_GAP_SECONDS, 0.0, 3600.0)
        self.data["self_talk_voice_precache_enabled"] = _bool_or_default(self.data.get("self_talk_voice_precache_enabled"), False)
        self.data["cursor_hidden_passthrough"] = _bool_or_default(self.data.get("cursor_hidden_passthrough"), True)
        self.data["floor_line_enabled"] = floor_line_enabled(self.data)
        self.data["allow_cross_screen"] = _bool_or_default(self.data.get("allow_cross_screen"), False)
        self.data["allow_cross_screen_mixed_dpr"] = _bool_or_default(
            self.data.get("allow_cross_screen_mixed_dpr"), False)
        self.data["cross_screen_size_mode"] = _size_mode_or_default(
            self.data.get("cross_screen_size_mode"))
        self.data["spawn_inherit_size"] = _bool_or_default(self.data.get("spawn_inherit_size"), True)
        self.data["spawn_scale"] = _float_or_default(self.data.get("spawn_scale"), catalog.DEFAULT_SCALE, 0.1, 4.0)
        self.data["spawn_inherit_dynamic_island"] = _bool_or_default(self.data.get("spawn_inherit_dynamic_island"), False)
        self.data["show_dock_icon"] = bool(self.data.get("show_dock_icon", True))
        self.data["context_menu_layout"] = _clean_menu_layout_override(self.data.get("context_menu_layout"))
        self.data["context_menu_appearance"] = _clean_menu_appearance(self.data.get("context_menu_appearance"))
        self.data["menu_easter_egg"] = _clean_menu_easter_egg(self.data.get("menu_easter_egg"))
        # 动画菜单连播（#221）：布尔走 _bool_or_default（防手写 "false" 被当开）
        self.data["anim_menu_stay_open"] = _bool_or_default(
            self.data.get("anim_menu_stay_open"), False)
        self.data["quick_launch_apps"] = _clean_quick_launch_apps(self.data.get("quick_launch_apps"))
        # 全局快捷键：收成规范形式（顺序/大小写统一），不认识/残缺 → 空串。
        # 归一化放在这里而不是只靠设置页，是因为配置文件可能被手改。
        from . import hotkey_spec as _hotkey_spec
        for _hotkey_key in ("hotkey_open_chat", "hotkey_look_screen",
                            "hotkey_screen_capture"):
            self.data[_hotkey_key] = _hotkey_spec.normalize(self.data.get(_hotkey_key))
        # 枚举键必须先 str() 再判成员：直接 `x not in {...}` 遇到 list/dict 抛
        # TypeError: unhashable type（json 合法脏值），Config() 构造失败 → 启动崩、
        # 连独立设置页都进不去。同族写法一律抄这一行。
        ui_style = str(self.data.get("chat_ui_style") or "")
        self.data["chat_ui_style"] = ui_style if ui_style in {"modern", "classic"} else "modern"
        self.data["character_profiles"] = _clean_character_profiles(self.data.get("character_profiles"))
        self.data["chat_always_on_top"] = bool(self.data.get("chat_always_on_top", False))
        self.data["dynamic_island"] = _clean_dynamic_island_data(self.data.get("dynamic_island"))
        # 网络信息（issue #172）三键：布尔同规防字符串布尔误开；探测间隔走
        # net_monitor 的区间口径（0.5~60 秒）——真值与消费方共用一处实现，
        # 不在这里另写一份 0.5/60 字面量（两份迟早漂移）。
        from . import net_monitor as net_monitor_mod

        self.data["island_network_enabled"] = _bool_or_default(
            self.data.get("island_network_enabled"), False)
        self.data["network_probe_interval_seconds"] = net_monitor_mod.clamp_interval(
            self.data.get("network_probe_interval_seconds"))
        self.data["network_info_menu_enabled"] = _bool_or_default(
            self.data.get("network_info_menu_enabled"), True)
        # 灵动岛附加指标（P1 Slice C）：列表归一化 + 旧键 island_network_enabled
        # 的**单向迁移**。迁移只在旧键判真时发生一次（把 network 追加到尾部，列表序
        # 是用户优先级，不插队），随后旧键置回 False——列表成为唯一真值，旧键不再是
        # 第二写入来源；判假时列表原样（新用户与已迁移用户零影响）。
        metrics = _clean_island_metrics(self.data.get("island_metrics"))
        if self.data["island_network_enabled"]:
            if island_segments.NETWORK not in metrics:
                metrics.append(island_segments.NETWORK)
            self.data["island_network_enabled"] = False
        self.data["island_metrics"] = metrics
        # 游戏帧率段（island_metrics 的 fps 成员）两键：枚举键同 chat_ui_style 的写法
        # （先 str() 再判成员，list/dict 脏值不抛），程序名走"纯 exe 名"归一化
        # （路径/参数/引号剥掉，见 _clean_game_fps_process）。
        self.data["game_fps_target_mode"] = _clean_game_fps_target_mode(
            self.data.get("game_fps_target_mode"))
        self.data["game_fps_process"] = _clean_game_fps_process(
            self.data.get("game_fps_process"))
        for prefix in ("chat_background", "modern_chat_background"):
            opacity_key = f"{prefix}_opacity"
            fill_key = f"{prefix}_fill"
            # 不透明度 [10,100]：整数键统一走 _float_or_default 再取整——手写
            # int() 只接 TypeError/ValueError，Infinity/NaN 抛 OverflowError（启动崩）。
            self.data[opacity_key] = int(_float_or_default(
                self.data.get(opacity_key), 100.0, 10.0, 100.0))
            fill = str(self.data.get(fill_key, "cover") or "cover")
            self.data[fill_key] = fill if fill in {"cover", "contain", "stretch"} else "cover"
        self.data["modern_chat_card_opacity"] = int(_float_or_default(
            self.data.get("modern_chat_card_opacity"), 84.0, 10.0, 100.0))

        self.data["slingshot_enabled"] = bool(self.data.get("slingshot_enabled", True))
        # 闲置降帧（性能调研 §4.3）：开关默认关（灰度）；阈值夹到 [1, 3600] 秒
        # 终审 P1-3：必须用 _bool_or_default——bool("false") is True，字符串
        # 布尔（外部手改配置/旧版导出）会被误开；与其它布尔键同规。
        self.data["idle_low_fps_enabled"] = _bool_or_default(self.data.get("idle_low_fps_enabled"), False)
        self.data["idle_low_fps_threshold"] = _float_or_default(self.data.get("idle_low_fps_threshold"), 30.0, 1.0, 3600.0)
        # 上游 #60 系统通知开关：同规防字符串布尔误开（bool("false") is True）。
        self.data["system_notifications_enabled"] = _bool_or_default(self.data.get("system_notifications_enabled"), True)
        # 对话自动压缩（滚动摘要）：布尔同规防字符串布尔误开；三个数值键按
        # 【与 pet/chat/compaction.py 的区间常量一致】夹取，非法值回默认。
        self.data["chat_auto_compact"] = _bool_or_default(self.data.get("chat_auto_compact"), True)
        self.data["chat_compact_trigger_messages"] = int(_float_or_default(
            self.data.get("chat_compact_trigger_messages"), 40.0, 20.0, 500.0))
        self.data["chat_compact_trigger_chars"] = int(_float_or_default(
            self.data.get("chat_compact_trigger_chars"), 24000.0, 4000.0, 200000.0))
        self.data["chat_compact_keep_recent"] = int(_float_or_default(
            self.data.get("chat_compact_keep_recent"), 12.0, 4.0, 100.0))
        # 待办提醒：开关同规防字符串布尔误开；提前量钳到 [0, 60] 分钟（0=不提前）。
        self.data["todo_reminder_enabled"] = _bool_or_default(self.data.get("todo_reminder_enabled"), True)
        self.data["todo_reminder_lead_minutes"] = int(_float_or_default(self.data.get("todo_reminder_lead_minutes"), 5.0, 0.0, 60.0))
        self.data["todo_reminder_speak"] = _bool_or_default(self.data.get("todo_reminder_speak"), False)
        # 定时任务调度器：同族布尔归一（手写 "false" 不许被误开）。
        self.data["scheduler_enabled"] = _bool_or_default(
            self.data.get("scheduler_enabled"), False)
        # Personal Agent：写/执行开关走同族布尔归一（防手写 "false" 被误开）。
        # 4.5.0 UX 返工起两者默认 **True**（助手默认能干活；执行仍每次确认）。
        # 工作区根只收非空字符串，脏值/空串回落默认根（桌面根目录）。系统目录的
        # 拒绝与回落在装配时由 agent_write.resolve_workspace_root 做（config 不 import chat）。
        self.data["chat_agent_write_enabled"] = _bool_or_default(
            self.data.get("chat_agent_write_enabled"), True)
        # 受控执行 v2：同族布尔归一（手写 "false" 不许被误开；默认开）。
        self.data["chat_agent_exec"] = _bool_or_default(self.data.get("chat_agent_exec"), True)
        # 授权档位（2026-10-25）：两档精确白名单，**只有精确的 always 才开门**。
        # 这里刻意不走 `_bool_or_default`：布尔归一认 "true"/"on"/"yes"，那几种写法
        # 一旦被当成授权就等于「手改配置即可免确认执行」（见 `_clean_exec_trust_mode`）。
        self.data["chat_agent_exec_trust_mode"] = _clean_exec_trust_mode(
            self.data.get("chat_agent_exec_trust_mode"))
        # 写文件授权档位（2026-10-31）：三档精确白名单，脏值落**最严**的 confirm
        # （三档与执行的 cleaner 不同，不许互相套用：`workspace` 在执行的闭集里不存在，
        # 套错就是把它读成 confirm，功能悄悄降级；缺键才落出厂默认 always）。
        self.data["chat_agent_write_trust_mode"] = _clean_write_trust_mode(
            self.data.get("chat_agent_write_trust_mode"))
        # 肥鱼助手人设：非字符串（手改配置/旧版本写入）按字符串归一；strip 后截到上限。
        # 上限与 `pet/assistant/persona.py` 的 PERSONA_MAX_CHARS 必须一致——纯函数层不许
        # 反向 import 配置层，两份由 tests/test_assistant_persona.py 钉住相等。
        raw_persona = self.data.get("assistant_persona")
        persona_text = raw_persona if isinstance(raw_persona, str) else (
            "" if raw_persona is None else str(raw_persona))
        self.data["assistant_persona"] = persona_text.strip()[:ASSISTANT_PERSONA_MAX_CHARS]
        raw_write_root = self.data.get("chat_agent_write_root")
        if isinstance(raw_write_root, str) and raw_write_root.strip():
            self.data["chat_agent_write_root"] = raw_write_root.strip()[:500]
        else:
            self.data["chat_agent_write_root"] = default_agent_write_root()
        # 免打扰（issue #208）：默认时长归一到一个合法档位（手改成 7 分钟不该让
        # 菜单里一个勾选项都对不上）；布尔键同族同规，防手改字符串布尔误开。
        self.data["quiet_minutes_default"] = normalize_quiet_minutes(
            self.data.get("quiet_minutes_default", DEFAULT_QUIET_MINUTES)
        )
        self.data["quiet_also_on_fullscreen"] = _bool_or_default(
            self.data.get("quiet_also_on_fullscreen"), DEFAULT_QUIET_ALSO_ON_FULLSCREEN
        )
        # 动作专属音效（issue #344）：两键都是**全局**偏好（音效素材随角色包下发，
        # 不按宠各存一份）：布尔同规防手写 "false" 误开，音量夹到 [0, 1]。
        self.data["action_sound_enabled"] = _bool_or_default(
            self.data.get("action_sound_enabled"), False)
        # 气泡独立鼠标穿透（issue #367）：布尔同规——手写字符串 "false" 不许被
        # bool() 误开（那等于手改配置就能让气泡吞点击），缺键取默认关。
        self.data["bubble_click_through"] = _bool_or_default(
            self.data.get("bubble_click_through"), False)
        self.data["action_sound_volume"] = _float_or_default(
            self.data.get("action_sound_volume"), 0.70, 0.0, 1.0)
        # 黄金回旋 / 边缘探头：与其它布尔键同规，防手改字符串布尔误开。
        self.data["golden_spin_on_click"] = _bool_or_default(self.data.get("golden_spin_on_click"), False)
        self.data["golden_spin_direct"] = _bool_or_default(self.data.get("golden_spin_direct"), False)
        self.data["edge_probe_enabled"] = _bool_or_default(self.data.get("edge_probe_enabled"), False)
        # 「回收内存」(#210)：布尔走 _bool_or_default 防字符串布尔误开；阈值夹到
        # [0, 8192]（上限与 pet/memory_trim.py::MIN_SIZE_MB_MAX 同值，由
        # test_memory_trim 的漂移断言钉住）——脏值直接打死 worker 线程不可接受，
        # 负值则会退化成"连 0 字节进程都要折腾"。
        self.data["mem_skip_foreground"] = _bool_or_default(self.data.get("mem_skip_foreground"), True)
        self.data["mem_min_size_mb"] = _float_or_default(self.data.get("mem_min_size_mb"), 50.0, 0.0, 8192.0)
        # 天气四键（issue #209 + 终审 M1）：布尔走 _bool_or_default（防字符串
        # "false" 被 bool() 误开）；城市名/清单只做**幂等**的存储归一化（宽窄字符、
        # 空白、长度），**不剥行政区后缀**——剥离不幂等，每次保存别的设置都会再剥
        # 一层（景德镇市 → 景德镇 → 景德），「新乡」「景德镇」这类真名也会被裁掉。
        # 后缀容错只在查询侧做（weather.city_name_variants）。
        from .weather import (
            normalize_city_codes,
            normalize_city_list,
            normalize_city_name,
        )

        self.data["weather_enabled"] = _bool_or_default(self.data.get("weather_enabled"), True)
        self.data["weather_city"] = normalize_city_name(self.data.get("weather_city"))
        self.data["weather_city_list"] = normalize_city_list(self.data.get("weather_city_list"))
        self.data["weather_city_codes"] = normalize_city_codes(self.data.get("weather_city_codes"))
        self.data["agent_link"] = _clean_agent_link_data(self.data.get("agent_link"))
        # 音乐关联 / 消费统计（#129 新增的 5 键）：此前只在默认值与 reload 白名单
        # 里登记、没进归一化——手改成脏值后数值键会让设置页构造直接抛
        # ValueError（float('abc') 打死整个设置页），字符串布尔键被 bool() 误开
        # （bool('false') is True，歌词功能自己打开）。布尔走 _bool_or_default、
        # 数值夹回消费端可用区间，与其它键同规。
        self.data["music_lyric_enabled"] = _bool_or_default(self.data.get("music_lyric_enabled"), False)
        self.data["agent_cost_enabled"] = _bool_or_default(self.data.get("agent_cost_enabled"), False)
        # 唱歌动画检测开关：同族漏网的第六个键（交付前审查 P2-b）——字符串
        # "false" 被 bool() 判真，用户明确关掉的开关会自己打开，与上面两键同规。
        self.data["music_sing_enabled"] = _bool_or_default(self.data.get("music_sing_enabled"), False)
        # 浏览器媒体会话开关：同族第七个键，同样走 _bool_or_default——
        # 字符串 "false" 被 bool() 判真会让用户明确关掉的否决自己失效。
        self.data["music_browser_media_enabled"] = _bool_or_default(
            self.data.get("music_browser_media_enabled"), False
        )
        # foobar2000 歌词（#228）两个键：布尔同规走 _bool_or_default；格式串非
        # 字符串一律回落"自动"，并截到 music_title 的长度上限——手改配置写进超长
        # 串会让每次窗口标题匹配都跑一遍长正则（采样是 1s 一拍）。
        self.data["foobar_lyrics_enabled"] = _bool_or_default(
            self.data.get("foobar_lyrics_enabled"), False
        )
        from .music.title import FOOBAR_FORMAT_MAX_CHARS

        raw_format = self.data.get("foobar_title_format")
        self.data["foobar_title_format"] = (
            raw_format.strip()[:FOOBAR_FORMAT_MAX_CHARS]
            if isinstance(raw_format, str)
            else ""
        )
        # 持续静音判定时长：下限 1s（低于它就退回"瞬时静音即退出"的老问题），
        # 上限必须有——否则手改 1e9 会让唱歌状态永不退出。
        self.data["music_sing_grace_seconds"] = _float_or_default(
            self.data.get("music_sing_grace_seconds"), 6.0, 1.0, 3600.0
        )
        # 歌词提前量与控制器/设置页共用 Qt-free 常量，配置归一化不引入 Qt。
        from .music.lyric import (
            LEAD_MAX_SECONDS,
            LEAD_MIN_SECONDS,
            LYRIC_LEAD_SECONDS,
        )
        self.data["music_lyric_lead_seconds"] = _float_or_default(
            self.data.get("music_lyric_lead_seconds"),
            LYRIC_LEAD_SECONDS,
            LEAD_MIN_SECONDS,
            LEAD_MAX_SECONDS,
        )
        # 歌词缓存条数上限：非数值回落默认（music_lyric.CACHE_LIMIT），
        # 负数/0 无意义，夹到至少 1 条。消费方是 music_lyric_controller 的取词
        # 线程（fetch_lyrics(cache_limit=...) → _prune_cache），不是摆设。
        self.data["music_lyric_cache_limit"] = int(
            _float_or_default(self.data.get("music_lyric_cache_limit"), 2000.0, 1.0, 100000.0)
        )
        # 手动播放器路径：此前只有消费方读、没有 schema 登记，手改 config.json 会
        # 被 reload() 静默丢弃（交付前审查 P1-3）。清洗成 {注册表里的播放器键: 路径}。
        self.data["music_player_paths"] = _clean_music_player_paths(self.data.get("music_player_paths"))
        prewarm = str(self.data.get("media_prewarm", "balanced") or "balanced").strip().lower()
        self.data["media_prewarm"] = prewarm if prewarm in {"full", "balanced", "minimal"} else "balanced"
        # 批10-A3：默认 32→8（预测式预热使能）；32 是批9 引入仅一天的旧默认，
        # 视为遗留值一并迁移（想调大可设 16/64 等非 32 值，32 本身被保留为迁移哨兵）。
        _ffb = _float_or_default(self.data.get("first_frame_cache_max_mb"), 8, 4, 64)
        self.data["first_frame_cache_max_mb"] = 8 if int(_ffb) == 32 else int(_ffb)
        # 批10-A1 预测式预热提前量：夹到 [200, 600] 毫秒（默认 350）。
        self.data["predict_prewarm_lead_ms"] = int(_float_or_default(self.data.get("predict_prewarm_lead_ms"), 350, 200, 600))
        # 批5.3 共享解码链开关：同规防字符串布尔误开（默认开）。
        self.data["experimental_shared_decode"] = _bool_or_default(self.data.get("experimental_shared_decode"), True)
        # 设置页进程隔离：同规防字符串布尔误开；默认开（关掉 = 回退进程内设置页）。
        self.data["settings_process_isolation"] = _bool_or_default(self.data.get("settings_process_isolation"), True)
        # 拖文件解读（file_interpret）：嵌套键归一化（布尔/秒数钳制），
        # 未认识的键随 _merge_file_interpret_data 保留（对齐 agent_link 宽容策略）
        fi = self.data.get("file_interpret")
        if isinstance(fi, dict):
            fi["enabled"] = _bool_or_default(fi.get("enabled", True), True)
            fi["progress_interval_seconds"] = _float_or_default(
                fi.get("progress_interval_seconds"), 15.0, 5.0, 120.0
            )
            fi["sync_digest_to_chat"] = _bool_or_default(
                fi.get("sync_digest_to_chat", True), True
            )
        self.data.update(_clean_collision_data(self.data))

    def get(self, key, default=None):
        return self.data.get(key, default)

    def character_alias(self, character_id: str) -> str:
        """用户自定义的角色显示名；未设置返回空串。"""
        aliases = self.data.get("character_aliases")
        if isinstance(aliases, dict):
            return str(aliases.get(character_id, "") or "").strip()
        return ""

    def set_character_alias(self, character_id: str, name: str) -> None:
        """设置角色显示名别名（最长 24 字符）；空名表示恢复默认。"""
        aliases = self.data.setdefault("character_aliases", {})
        if not isinstance(aliases, dict):
            aliases = {}
            self.data["character_aliases"] = aliases
        name = (name or "").strip()[:24]
        if name:
            aliases[character_id] = name
        else:
            aliases.pop(character_id, None)
        self.save()

    def character_display_name(self, character_id: str) -> str:
        """角色显示名：用户别名优先，未设置回退目录显示名（manifest name/角色 id）。

        展示给用户或注入 AI 提示（如识屏自我识别）的场合一律走本方法，
        不要直取 catalog.character_display_name 而绕过用户重命名。
        """
        return self.character_alias(character_id) or catalog.character_display_name(character_id)

    def character_profile(self, character_id: str) -> dict:
        """返回角色档案；不存在时返回空档案。"""
        profiles = self.data.get("character_profiles")
        if isinstance(profiles, dict):
            profile = profiles.get(str(character_id))
            if isinstance(profile, dict):
                return profile
        return {}

    def click_talk_bindings(self, character_id: str) -> dict:
        """返回某角色的点击动画台词绑定：{动画id: [台词, ...]}。"""
        profile = self.character_profile(character_id)
        bindings = profile.get("click_talk_bindings")
        return bindings if isinstance(bindings, dict) else {}

    def click_talk_texts_for(self, character_id: str, action_id: str) -> list[str]:
        """返回某点击动画绑定的台词；未绑定返回空列表。"""
        bindings = self.click_talk_bindings(character_id)
        texts = bindings.get(str(action_id))
        return texts if isinstance(texts, list) else []

    def set_click_talk_bindings(self, character_id: str, bindings: dict) -> None:
        """保存某角色的点击动画台词绑定并立即落盘。"""
        profiles = self.data.setdefault("character_profiles", {})
        if not isinstance(profiles, dict):
            profiles = {}
            self.data["character_profiles"] = profiles
        profile = profiles.setdefault(str(character_id), {})
        if not isinstance(profile, dict):
            profile = {}
            profiles[str(character_id)] = profile
        profile["click_talk_bindings"] = bindings
        self.data["character_profiles"] = _clean_character_profiles(profiles)
        self.save()

    def set(self, key, value):
        self._store(key, value)
        # 调用方**点名要写**这一键（与"内存碰巧等于基线"是两回事）：合并时以本地提交值
        # 为准，见 `_merge_config_changes` 的 ``explicit``。
        self._explicit_keys.add(key)

    def capture_write_intent(self, key) -> "WriteIntent":
        """快照某键此刻的**待写意图**与**内存原值**，供失败回滚原样还原。"""
        present = key in self.data
        return WriteIntent(
            explicit=key in self._explicit_keys,
            present=present,
            value=copy.deepcopy(self.data.get(key)) if present else None,
        )

    def restore_without_intent(self, key, value, intent: "WriteIntent | None" = None) -> None:
        """把一键退回**操作前**的样子，且不产生新的写意图（保存失败回滚专用）。

        为什么不能拿 `set()` 回滚（astra 四审阻断项）：`set()` 的语义是"调用方点名要写
        这一键"，它顺手登记的显式提交会在**下一次**保存时以本地值强覆盖磁盘——哪怕那次
        保存与这一键毫无关系，也没有任何确认框。一次失败的关闭于是变成"以后每次保存都
        把授权重新打开"。回滚要的是"这次操作没发生过"，不是"再提交一次旧值"。

        ``intent`` 是操作前的快照（:meth:`capture_write_intent`）：操作前就存在显式提交
        意图时按原样保留，没有就撤掉；不传按"操作前没有意图"处理。

        **回填的是操作前的内存原值，不是调用方给的那个"已提交档位"**（astra 五审）：
        两者在窄刷新之后会分叉（已提交快照更新、内存与编辑基线不动），拿已提交值回填会
        在内存里留下一份相对基线的普通差异，下一次无关保存照样把它写出去。快照里有原值
        就用原值；操作前根本不存在这个键就把它撤掉；没有快照（老调用方）才用 `value`。
        """
        if intent is not None:
            if not intent.present:
                self.data.pop(key, None)
            else:
                self._store(key, copy.deepcopy(intent.value))
        else:
            self._store(key, value)
        if intent is not None and intent.explicit:
            self._explicit_keys.add(key)
            return
        self._explicit_keys.discard(key)

    def _store(self, key, value):
        self.data[key] = value
        before_normalize = copy.deepcopy(self.data)
        if key in {
            "playback_speed",
            "animation_gap_seconds",
            "self_talk_enabled",
            "self_talk_min_interval",
            "self_talk_max_interval",
            "self_talk_texts",
            "self_talk_duration_seconds",
            "self_talk_image_dir",
            "self_talk_image_scale",
            "self_talk_image_chance",
            "bubble_text_scale",
            # 2026-10-31 issue #367：气泡独立鼠标穿透（set() 之后立刻归一，脏值不留内存）
            "bubble_click_through",
            "self_talk_bubble_style",
            "self_talk_voice_precache_enabled",
            "context_menu_appearance",
            "context_menu_layout",
            "quick_launch_apps",
            "menu_easter_egg",
            "anim_menu_stay_open",
            "click_sound_enabled",
            "click_sound_pack",
            "click_sound_volume",
            "collision_sound_enabled",
            "collision_sound_volume",
            "slingshot_enabled",
            "throw_strength",
            "drop_gravity",
            "floor_line_enabled",
            "agent_link",
            "file_interpret",
            "idle_low_fps_enabled",
            "idle_low_fps_threshold",
            "media_prewarm",
            "first_frame_cache_max_mb",
            "predict_prewarm_lead_ms",
            "ffmpeg_recycle_minutes",
            "spawn_inherit_size",
            "spawn_scale",
            "spawn_inherit_dynamic_island",
            "todo_reminder_enabled",
            "todo_reminder_lead_minutes",
            "todo_reminder_speak",
            "scheduler_enabled",
            "quiet_minutes_default",
            "quiet_also_on_fullscreen",
            "music_sing_enabled",
            "music_sing_grace_seconds",
            "music_lyric_enabled",
            "music_lyric_lead_seconds",
            "music_lyric_cache_limit",
            "music_browser_media_enabled",
            "foobar_lyrics_enabled",
            "foobar_title_format",
            "agent_cost_enabled",
            "music_player_paths",
            "mem_skip_foreground",
            "mem_min_size_mb",
            "character_profiles",
            "chat_always_on_top",
            "chat_auto_compact",
            "chat_compact_trigger_messages",
            "chat_compact_trigger_chars",
            "chat_compact_keep_recent",
            "dynamic_island",
            "weather_enabled",
            "weather_city",
            "weather_city_list",
            "weather_city_codes",
            "island_metrics",
            "game_fps_target_mode",
            "game_fps_process",
            "island_network_enabled",
            "network_probe_interval_seconds",
            "network_info_menu_enabled",
            "chat_agent_write_enabled",
            "chat_agent_write_root",
            "chat_agent_exec",
            # 2026-10-25 授权档位：set() 之后必须重新归一（脏值不许留在内存里）
            "chat_agent_exec_trust_mode",
            # 2026-10-31 写文件授权档位：同一条口径（三档各用各的 cleaner）
            "chat_agent_write_trust_mode",
            # 助手人设：写入即 strip + 截断（上限见 ASSISTANT_PERSONA_MAX_CHARS）
            "assistant_persona",
        }:
            self._normalize_pet_settings()
            # 本次显式赋的键是**整值替换**，不是"用户删了里面的子键"：把它的规范化
            # 结果放回 local 再比对，否则 `set("dynamic_island", {"enabled": True})`
            # 这类部分 dict 会被当成删键，规范化刚补上的默认子键被整片摘掉（内存态
            # 丢 icon/style…，写盘即固化）。其它键的删除语义照旧保留。
            staged = dict(before_normalize)
            staged[key] = self.data.get(key)
            _keep_config_deletions(self._save_baseline, staged, self.data)

    def chat_settings(self):
        from .chat.models import ChatSettings

        settings = ChatSettings.from_dict(self.data.get("chat", {}))
        # K2：会话装配口只拿得到 ChatSettings，拿不到 Config；把“自动压缩开关”
        # 作为**运行期注记**挂上去（不落盘、不改变 ChatSettings.to_dict 的形状），
        # 让 pet/chat/prompt.py 能在关掉总开关时保持旧窗口行为。
        try:
            settings.auto_compact = bool(self.get("chat_auto_compact", True))
        except Exception:  # noqa: BLE001 - 配置替身/损坏按默认开处理
            settings.auto_compact = True
        return settings

    def set_chat_settings(self, settings):
        self.data["chat"] = settings.to_dict(include_secrets=True)

    def resolve_api_key(self, provider):
        from .chat.models import resolve_api_key_value

        return resolve_api_key_value(
            getattr(provider, "api_key_ref", ""),
            getattr(provider, "api_key", ""),
        )

    def _redacted_data(self) -> dict:
        """深拷贝待写盘数据，并剔除 chat.providers 下的明文 API Key。

        keyring 不可用时（SecretStore.set 返回 False）设置对话框会把 key 放进
        provider.api_key / vision_api_key 供本次运行使用；写盘时必须剔除，
        避免明文落盘——key 只保留在内存（self.data），重启需重输。
        """
        write_data = copy.deepcopy(self.data)
        chat = write_data.get("chat")
        if isinstance(chat, dict):
            providers = chat.get("providers")
            if isinstance(providers, dict):
                for provider in providers.values():
                    if isinstance(provider, dict):
                        provider.pop("api_key", None)
                        provider.pop("vision_api_key", None)
            web_search = chat.get("web_search")
            if isinstance(web_search, dict):
                web_search.pop("api_key", None)
        return write_data

    def _read_reset_generations(self) -> dict:
        from . import config_write_lock as cwl

        path = self.dir / ".config-reset-generations.json"
        data, status = cwl.read_json_dict(path)
        if status == "missing":
            return {}
        if (status != "ok" or type(data.get("version")) is not int
                or data["version"] not in (1, 2)
                or not isinstance(data.get("generations"), dict)):
            raise cwl.JsonStateError(f"配置 reset 代次不可信: {path}")
        result = {}
        for name, value in data["generations"].items():
            if (not isinstance(name, str) or not name.startswith("config")
                    or not name.endswith(".json") or "/" in name or "\\" in name):
                raise cwl.JsonStateError(f"配置 reset 文件名不可信: {path}")
            if data["version"] == 1:
                if not (isinstance(value, str) or type(value) is int and value >= 0):
                    raise cwl.JsonStateError(f"配置 reset 旧代次不可信: {path}")
                result[name] = {"token": str(value), "pending": False}
            elif (isinstance(value, dict) and set(value) == {"token", "pending"}
                  and isinstance(value["token"], str) and value["token"]
                  and type(value["pending"]) is bool):
                result[name] = dict(value)
            else:
                raise cwl.JsonStateError(f"配置 reset 状态不可信: {path}")
        return result

    def _read_reset_generation(self) -> str:
        from . import config_write_lock as cwl

        state = self._read_reset_generations().get(self.path.name)
        if state and state["pending"]:
            raise cwl.JsonStateError("配置 reset 尚未完成，拒绝普通读取/保存")
        return state["token"] if state else ""

    def _write_save_payload(self, path: Path, payload: dict) -> None:
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                            encoding="utf-8")
            atomic_replace_with_retry(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    def save(self) -> bool:
        """目录锁内重读并递归合并真实变更；失败保留草稿与成功基线。

        dict 按叶键合并，list/标量整值提交，同键最后成功提交者优先。
        reset 是显式全量写，先推进小型代次侧车阻挡旧快照；第二步失败
        返回 False（可能已推进代次），重试 reset 可收敛，不声称跨文件事务。
        """
        from . import config_write_lock as cwl

        if self.instance_id.startswith("slot-"):
            logging.warning("raw slot Config 禁止整表写；使用 SlotRoutedConfig: %s", self.path)
            return False
        original = copy.deepcopy(self.data)
        try:
            self._normalize_pet_settings()
            if not self._full_reset:
                _keep_config_deletions(self._save_baseline, original, self.data)
            with cwl.config_write_lock(self.dir):
                latest, status = cwl.read_json_dict(self.path)
                if status not in ("ok", "missing"):
                    raise cwl.JsonStateError(f"拒绝覆盖不可信配置（{status}）: {self.path}")
                # 盘上还残留的退役键在这里按**同一条**读入即弃规则清掉（迁移实现只有
                # 一份，避免"又一个消费方读它"）：合并会以盘上那份为底，不清就写回。
                if isinstance(latest, dict):
                    self._migrate_menu_template_config(latest)
                generation = self._reset_generation
                if not self._full_reset:
                    generation = self._read_reset_generation()
                    if generation != (self._reset_generation or ""):
                        raise cwl.JsonStateError("配置快照早于 reset，需 reload 后重新编辑")
                local = self._redacted_data()
                if self._full_reset or status == "missing":
                    payload = local
                else:
                    previous = self.data
                    self.data = self._save_baseline
                    try:
                        baseline = self._redacted_data()
                    finally:
                        self.data = previous
                    payload = _merge_config_changes(baseline, local, latest,
                                                    self._explicit_keys)
                if not self.instance_id:
                    from . import pet_profiles

                    target = pet_profiles.slot_profile_path(self.dir, 0)
                    if not target.exists() and not self._full_reset:
                        migration = pet_profiles.migrate_slot0_profile(self.dir)
                        if not migration.ok:
                            # 内部说法进日志、给用户的是能照做的那句（issue #455 收尾）：
                            # 启动路径（AppShell / OverlayShell）早就贴
                            # ``user_message()``，保存路径却把 ``Slot0Migration(...)``
                            # 的 repr 当异常文本。三处同一份措辞、同一个来源；
                            # 保存失败照旧（save() 返回 False），不覆盖、不自动修复。
                            logging.error("保存：slot0 迁移失败（%s）：%s",
                                          migration.status, migration.reason)
                            raise cwl.JsonStateError(migration.user_message())
                        if not target.exists():
                            values = normalize_pet_profile_snapshot(original)
                            result = pet_profiles.write_profile_settings(
                                self.dir, 0, {key: values[key] for key in pet_profiles.PER_PET_KEYS})
                            if not result.ok:
                                raise cwl.JsonStateError(str(result))
                    for key in pet_profiles.PER_PET_KEYS | pet_profiles.SLOT_LOCAL_KEYS:
                        payload.pop(key, None)
                payload["version"] = 4
                for retired in ("chat_api_key", "chat_enabled", "chat_system_prompt",
                                "chat_api_url", "chat_model", "click_sound_path",
                                "decode_broker_enabled"):
                    payload.pop(retired, None)
                agent_link = payload.get("agent_link")
                if isinstance(agent_link, dict):
                    for retired in _AGENT_LINK_REMOVED_KEYS:
                        agent_link.pop(retired, None)
                previous = self.data
                self.data = payload
                try:
                    payload = self._redacted_data()
                finally:
                    self.data = previous
                if self._full_reset:
                    import uuid

                    generations = self._read_reset_generations()
                    generation = uuid.uuid4().hex
                    generations[self.path.name] = {"token": generation, "pending": True}
                    cwl.atomic_write_json(
                        self.dir / ".config-reset-generations.json",
                        {"version": 2, "generations": generations})
                self._write_save_payload(self.path, payload)
                # 授权键的已提交快照来自**这次真的写出去的 payload**（复审第二轮 P0-1），
                # 而且必须在**主配置原子替换成功的那一刻**就更新（复审三审 P0-2）：reset
                # 之后的收尾（写代次侧车 pending=False）可能失败，那时磁盘上已经是默认
                # `confirm`，而旧内存里还是 `always` —— 把授权快照拖在侧车后面，就等于
                # "盘上撤权了、运行态仍按免确认执行"，且 `reset_to_defaults` 回滚内存后
                # 没人再纠正它。侧车失败照旧如实返回 False（reset 未完全完成）。
                self._record_persisted_authorization(payload)
                if self._full_reset:
                    generations[self.path.name]["pending"] = False
                    cwl.atomic_write_json(
                        self.dir / ".config-reset-generations.json",
                        {"version": 2, "generations": generations})
                self._save_baseline = copy.deepcopy(self.data)
                self._reset_generation = generation
                # 这次提交成功：显式写集合已经兑现，不能留到下一次保存去重放（那会把
                # 用户这次的选择当成"以后每次都要写的东西"）。
                self._explicit_keys.clear()
        except (OSError, ValueError, TypeError, cwl.ConfigWriteError) as exc:
            self.data = original
            logging.warning("保存配置失败: %s (%s)", self.path, exc)
            return False
        return True
