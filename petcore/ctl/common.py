"""统一控制面 CLI 的公共工具（路径解析、JSON 输入/输出、角色与配置加载）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .. import paths
from ..config import Config
from ..content.collect import collect_characters
from ..contracts.content import CharacterSpec
from ..engine.animation_policy import AnimationPolicy, policy_from_values


def common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--root", default=argparse.SUPPRESS)
    parser.add_argument("--portable", action="store_true", default=argparse.SUPPRESS)
    parser.add_argument("--instance", default=argparse.SUPPRESS)
    parser.add_argument("--mods-dir", action="append", default=argparse.SUPPRESS)
    parser.add_argument("--out", default=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return parser


def resolve_root(args: argparse.Namespace) -> Path:
    explicit = None
    raw = getattr(args, "root", None)
    if raw is not None and str(raw).strip():
        explicit = Path(str(raw).strip())
    roots = paths.resolve_roots(
        portable=bool(getattr(args, "portable", False)),
        instance=getattr(args, "instance", None),
        explicit=explicit,
    )
    paths.set_cache_root(roots.cache_root, data_root=roots.data_root)
    return roots.data_root


def resolve_slot(args: argparse.Namespace) -> int:
    try:
        return max(0, int(getattr(args, "slot", 0) or 0))
    except (TypeError, ValueError):
        return 0


def extra_mod_dirs(args: argparse.Namespace) -> tuple[Path, ...]:
    raw = getattr(args, "mods_dir", None) or ()
    return tuple(Path(str(item)) for item in raw if str(item).strip())


def load_config(root: Path, slot: int = 0, *, persist: bool = False) -> Config:
    if slot <= 0:
        return Config.load(root, persist=persist)
    return Config.load(root, filename=f"config-pet-{slot}.json", persist=persist)


def config_file_path(root: Path, slot: int = 0) -> Path:
    return Path(root) / ("config.json" if slot <= 0 else f"config-pet-{slot}.json")


def emit(payload: Any, args: argparse.Namespace, *, exit_code: int = 0) -> int:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 虚拟流/测试捕获流不支持 reconfigure
            pass
    out = getattr(args, "out", None)
    if out and str(out) != "-":
        path = Path(str(out))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
        print(str(path))
    else:
        print(text)
    return exit_code


def fail(message: str, args: argparse.Namespace, **extra: Any) -> int:
    payload = {"ok": False, "error": str(message)}
    payload.update(extra)
    return emit(payload, args, exit_code=1)


def parse_bool_flag(raw: Any) -> tuple[bool, bool]:
    lowered = str(raw or "").strip().lower()
    if lowered in {"1", "true", "yes", "on", "是", "开"}:
        return True, True
    if lowered in {"0", "false", "no", "off", "否", "关"}:
        return True, False
    return False, False


def read_json_input(
    *,
    file_path: str | None = None,
    inline_json: str | None = None,
) -> tuple[bool, Any, str]:
    has_file = bool(file_path and str(file_path).strip())
    has_inline = inline_json is not None and str(inline_json).strip() != ""
    if has_file and has_inline:
        return False, None, "--file 与 --json 只能二选一"
    if not has_file and not has_inline:
        return False, None, "请提供 --file <json路径> 或 --json <JSON字符串>"
    try:
        if has_file:
            target = str(file_path).strip()
            if target == "-":
                text = sys.stdin.read()
            else:
                text = Path(target).read_text(encoding="utf-8")
        else:
            text = str(inline_json)
        return True, json.loads(text), ""
    except (OSError, ValueError) as exc:
        return False, None, f"无法读取/解析 JSON：{type(exc).__name__}: {exc}"


def parse_name_list(
    raw: str | None = None,
    *,
    file_path: str | None = None,
) -> tuple[bool, list[str], str]:
    """解析动画名列表：支持 JSON 数组、逗号/换行分隔文本或文件输入。"""
    if file_path and str(file_path).strip():
        try:
            text = Path(str(file_path).strip()).read_text(encoding="utf-8").strip()
        except OSError as exc:
            return False, [], f"无法读取文件：{type(exc).__name__}"
    else:
        text = str(raw or "").strip()
    if not text:
        return True, [], ""
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            return False, [], f"JSON 数组无法解析：{type(exc).__name__}"
        if not isinstance(parsed, list):
            return False, [], "需要 JSON 字符串数组"
        return True, [str(item).strip() for item in parsed if str(item or "").strip()], ""
    normalized = text.replace("，", ",").replace("\r\n", "\n")
    items: list[str] = []
    for line in normalized.split("\n"):
        for part in line.split(","):
            token = part.strip()
            if token:
                items.append(token)
    return True, items, ""


def load_all_characters(
    root: Path,
    global_config: Config,
    extra_dirs: tuple[Path, ...] = (),
) -> tuple[list[CharacterSpec], tuple[str, ...]]:
    mod_dirs = paths.mods_dirs(root, extra_dirs)
    # 控制面只查角色与动画元数据，不播放视频：frameseq_mode="off" 避免传递导入
    # 旧壳 pet.frameseq_provision（及其引出的 PySide6），保证 CLI 运行期零 Qt 且启动减半。
    specs, result = collect_characters(
        root=root,
        mod_dirs=mod_dirs,
        frameseq_mode="off",
        allow_feature_mods=bool(global_config.get("allow_feature_mods", False)),
    )
    return specs, result.diagnostics


def active_slots_and_characters(root: Path, global_config: Config) -> dict[int, str]:
    raw_slots = global_config.get("active_pets") or [0]
    slots: list[int] = []
    for item in raw_slots:
        try:
            value = int(item)
        except (TypeError, ValueError):
            continue
        if value >= 0 and value not in slots:
            slots.append(value)
    if 0 not in slots:
        slots.insert(0, 0)
    mapping: dict[int, str] = {}
    for slot in slots:
        cfg = global_config if slot == 0 else load_config(root, slot, persist=False)
        mapping[slot] = str(cfg.get("character") or "")
    return mapping


def resolve_character_spec(
    root: Path,
    args: argparse.Namespace,
) -> tuple[CharacterSpec | None, str, Config, Config, str]:
    """按 ``--character`` 或 ``--slot`` 解析目标角色（返回 spec, char_id, global_cfg, pet_cfg, err）。"""
    global_cfg = load_config(root, 0, persist=False)
    slot = resolve_slot(args)
    pet_cfg = global_cfg if slot == 0 else load_config(root, slot, persist=False)
    requested = str(getattr(args, "character", None) or "").strip()
    specs, _diagnostics = load_all_characters(root, global_cfg, extra_mod_dirs(args))
    by_id = {spec.id: spec for spec in specs}

    if requested:
        spec = by_id.get(requested)
        if spec is None:
            return (
                None,
                requested,
                global_cfg,
                pet_cfg,
                f"未找到角色：{requested}（可用：{', '.join(sorted(by_id))}）",
            )
        return spec, spec.id, global_cfg, pet_cfg, ""

    active_id = str(pet_cfg.get("character") or "").strip()
    if active_id and active_id in by_id:
        return by_id[active_id], active_id, global_cfg, pet_cfg, ""
    if specs:
        return specs[0], specs[0].id, global_cfg, pet_cfg, ""
    return None, active_id, global_cfg, pet_cfg, "当前环境没有任何可用角色"


def policy_for_config(pet_config: Config) -> AnimationPolicy:
    return policy_from_values(
        auto_off=pet_config.get("anim_auto_off") or (),
        blocked=pet_config.get("anim_blocked") or (),
        random_auto=pet_config.get("anim_random_auto", True),
    )


__all__ = [
    "active_slots_and_characters",
    "common_parser",
    "config_file_path",
    "emit",
    "extra_mod_dirs",
    "fail",
    "load_all_characters",
    "load_config",
    "parse_bool_flag",
    "parse_name_list",
    "policy_for_config",
    "read_json_input",
    "resolve_character_spec",
    "resolve_root",
    "resolve_slot",
]
