"""`petcore settings`：给用户/外部 AI 的只读 schema 与受控写入。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import paths
from .config import Config
from .settings_schema import SETTINGS, as_dicts, spec_for
from .storage.config_lock import config_write_lock


def _common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--root", default=argparse.SUPPRESS)
    parser.add_argument("--portable", action="store_true", default=argparse.SUPPRESS)
    parser.add_argument("--instance", default=argparse.SUPPRESS)
    parser.add_argument("--out", default=argparse.SUPPRESS)
    return parser


def _parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore settings",
        description="列出/读取/修改桌宠设置；所有键以 settings list 为准。",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    list_parser = sub.add_parser("list", help="列出全部设置元数据", parents=[common])
    list_parser.add_argument("--scope", choices=("global", "pet"), default=None)
    list_parser.add_argument("--query", default="")
    list_parser.add_argument("--writable", action="store_true")
    # 输出本来就是 JSON；保留 --json 让提示词/脚本不用分两套。
    list_parser.add_argument("--json", action="store_true")

    describe = sub.add_parser("describe", help="查看一个键的元数据", parents=[common])
    describe.add_argument("key")

    get_parser = sub.add_parser("get", help="读取一个键", parents=[common])
    get_parser.add_argument("key")
    get_parser.add_argument("--slot", type=int, default=0)

    set_parser = sub.add_parser("set", help="修改一个键", parents=[common])
    set_parser.add_argument("key")
    set_parser.add_argument("value", nargs="?", default=None)
    set_parser.add_argument("--value-file", default=None, help="从 UTF-8 文件读取值（适合长文本/JSON）")
    set_parser.add_argument("--slot", type=int, default=0)
    set_parser.add_argument("--force", action="store_true")
    set_parser.add_argument("--dry-run", action="store_true")

    batch_parser = sub.add_parser("batch", help="单次持锁事务性批量修改多个键", parents=[common])
    batch_parser.add_argument("--file", default=None, help="JSON 文件路径（- 表示 stdin）")
    batch_parser.add_argument("--payload", default=None, help="内联 JSON 字符串")
    batch_parser.add_argument("--slot", type=int, default=0)
    batch_parser.add_argument("--force", action="store_true")
    batch_parser.add_argument("--dry-run", action="store_true")

    export = sub.add_parser("export", help="导出 schema JSON", parents=[common])
    export.add_argument("path", nargs="?")

    sub.add_parser("path", help="打印数据根与配置文件路径", parents=[common])
    return parser


def _resolve_root(args: argparse.Namespace) -> Path:
    explicit = None
    raw = getattr(args, "root", None)
    if raw is not None and str(raw).strip():
        explicit = Path(str(raw).strip())
    roots = paths.resolve_roots(
        portable=bool(getattr(args, "portable", False)),
        instance=getattr(args, "instance", None),
        explicit=explicit,
    )
    return roots.data_root


def _slot(args: argparse.Namespace) -> int:
    try:
        return max(0, int(getattr(args, "slot", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _config_file(root: Path, slot: int) -> Path:
    return Path(root) / ("config.json" if slot <= 0 else f"config-pet-{slot}.json")


def _load(root: Path, slot: int, *, persist: bool = True) -> Config:
    if slot <= 0:
        return Config.load(root, persist=persist)
    return Config.load(
        root, filename=f"config-pet-{slot}.json", persist=persist
    )


def _emit(payload: Any, args: argparse.Namespace) -> int:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    out = getattr(args, "out", None)
    if out and str(out) != "-":
        path = Path(str(out))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
        print(str(path))
    else:
        print(text)
    return 0


def _parse_value(text: str, spec) -> tuple[bool, Any, str]:
    raw = str(text)
    kind = spec.type
    try:
        if kind == "bool":
            lowered = raw.strip().lower()
            if lowered in {"1", "true", "yes", "on", "是", "开"}:
                return True, True, ""
            if lowered in {"0", "false", "no", "off", "否", "关"}:
                return True, False, ""
            return False, None, "需要 true/false"
        if kind == "int":
            return True, int(raw.strip()), ""
        if kind == "float":
            return True, float(raw.strip()), ""
        if kind == "list":
            value = json.loads(raw)
            if not isinstance(value, list):
                return False, None, "需要 JSON 数组"
            return True, value, ""
        if kind == "dict":
            value = json.loads(raw)
            if not isinstance(value, dict):
                return False, None, "需要 JSON 对象"
            return True, value, ""
        return True, raw, ""
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return False, None, f"值无法解析：{type(exc).__name__}"


def _parse_python_value(raw: Any, spec) -> tuple[bool, Any, str]:
    kind = spec.type
    if isinstance(raw, str):
        return _parse_value(raw, spec)
    try:
        if kind == "bool":
            if isinstance(raw, bool):
                return True, raw, ""
            return False, None, "需要 true/false"
        if kind == "int":
            if isinstance(raw, bool):
                return False, None, "需要整数"
            return True, int(raw), ""
        if kind == "float":
            if isinstance(raw, bool):
                return False, None, "需要数值"
            return True, float(raw), ""
        if kind == "list":
            if not isinstance(raw, list):
                return False, None, "需要 JSON 数组"
            return True, raw, ""
        if kind == "dict":
            if not isinstance(raw, dict):
                return False, None, "需要 JSON 对象"
            return True, raw, ""
        return True, str(raw), ""
    except (TypeError, ValueError) as exc:
        return False, None, f"值无法解析：{type(exc).__name__}"


def _check_value(spec, value: Any, *, force: bool) -> tuple[bool, str]:
    if spec.kind != "preference":
        if getattr(spec, "managed_by", ""):
            return False, f"这是结构/状态键，只读；请改用 `{spec.managed_by}` 操作"
        return False, "这是状态/内部键，只读；请改对应的用户动作"
    if spec.choices and value not in spec.choices:
        return False, f"可选值：{', '.join(spec.choices)}"
    if spec.type in {"int", "float"}:
        number = float(value)
        if spec.min is not None and number < spec.min:
            if not force:
                return False, f"低于最小值 {spec.min}"
        if spec.max is not None and number > spec.max:
            if not force:
                return False, f"高于最大值 {spec.max}"
    return True, ""


def _cmd_list(args: argparse.Namespace, root: Path) -> int:
    query = str(getattr(args, "query", "") or "").strip().lower()
    items = as_dicts(writable_only=bool(getattr(args, "writable", False)))
    scope = getattr(args, "scope", None)
    result = []
    for item in items:
        if scope and item["scope"] != scope:
            continue
        if query:
            haystack = " ".join(
                str(item.get(key) or "")
                for key in ("key", "label_zh", "description", "group")
            ).lower()
            if query not in haystack:
                continue
        result.append(item)
    return _emit({"schema": 1, "count": len(result), "settings": result}, args)


def _cmd_describe(args: argparse.Namespace, root: Path) -> int:
    spec = spec_for(args.key)
    if spec is None:
        return _emit({"ok": False, "error": f"未知键：{args.key}"}, args) or 1
    return _emit({"schema": 1, "setting": spec.as_dict()}, args)


def _cmd_get(args: argparse.Namespace, root: Path) -> int:
    spec = spec_for(args.key)
    if spec is None:
        return _emit({"ok": False, "error": f"未知键：{args.key}"}, args) or 1
    slot = _slot(args)
    config = _load(root, slot, persist=False)
    return _emit(
        {
            "ok": True,
            "key": spec.key,
            "value": config.get(spec.key, spec.default),
            "scope": spec.scope,
            "slot": slot,
            "file": str(_config_file(root, slot if spec.scope == "pet" else 0)),
        },
        args,
    )


def _cmd_set(args: argparse.Namespace, root: Path) -> int:
    spec = spec_for(args.key)
    if spec is None:
        return _emit({"ok": False, "error": f"未知键：{args.key}"}, args) or 1
    value_file = getattr(args, "value_file", None)
    if value_file and args.value is not None:
        return _emit({"ok": False, "key": spec.key, "error": "value 与 --value-file 只能二选一"}, args) or 1
    if value_file:
        try:
            raw_text = sys.stdin.read() if str(value_file).strip() == "-" else Path(str(value_file)).read_text(encoding="utf-8")
        except OSError as exc:
            return _emit({"ok": False, "key": spec.key, "error": f"无法读取值文件：{type(exc).__name__}"}, args) or 1
    elif args.value is not None:
        raw_text = args.value
    else:
        return _emit({"ok": False, "key": spec.key, "error": "请提供 value 或 --value-file"}, args) or 1
    ok, value, error = _parse_value(raw_text, spec)
    if not ok:
        return _emit({"ok": False, "key": spec.key, "error": error}, args) or 1
    ok, error = _check_value(spec, value, force=bool(args.force))
    if not ok:
        return _emit({"ok": False, "key": spec.key, "error": error}, args) or 1
    slot = _slot(args)
    target_slot = 0 if spec.scope == "global" else slot
    target = _config_file(root, target_slot)
    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        config = _load(root, target_slot, persist=False)
        config.set(spec.key, value)
        applied = config.get(spec.key, spec.default)
    else:
        try:
            with config_write_lock(root):
                config = _load(root, target_slot)
                config.set(spec.key, value)
                config.save()
                applied = config.get(spec.key, spec.default)
        except (OSError, TimeoutError) as exc:
            return _emit(
                {"ok": False, "key": spec.key, "error": type(exc).__name__},
                args,
            ) or 1
    return _emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "key": spec.key,
            "requested": value,
            "applied": applied,
            "clamped": applied != value,
            "scope": spec.scope,
            "slot": target_slot,
            "file": str(target),
            "restart_required": spec.restart_required,
        },
        args,
    )


def _cmd_batch(args: argparse.Namespace, root: Path) -> int:
    has_file = bool(getattr(args, "file", None))
    has_payload = bool(getattr(args, "payload", None))
    if has_file == has_payload:
        return _emit({"ok": False, "error": "--file 与 --payload 必须二选一"}, args) or 1
    try:
        if has_file:
            src = str(args.file).strip()
            raw_text = sys.stdin.read() if src == "-" else Path(src).read_text(encoding="utf-8")
        else:
            raw_text = str(args.payload)
        parsed = json.loads(raw_text)
    except (OSError, ValueError) as exc:
        return _emit({"ok": False, "error": f"批量配置无法解析：{type(exc).__name__}"}, args) or 1

    default_slot = _slot(args)
    entries: list[tuple[str, Any, int]] = []
    if isinstance(parsed, dict) and isinstance(parsed.get("changes"), list):
        for item in parsed["changes"]:
            if not isinstance(item, dict) or "key" not in item or "value" not in item:
                return _emit({"ok": False, "error": "changes 每项必须包含 key 与 value"}, args) or 1
            entry_slot = default_slot
            if "slot" in item:
                try:
                    entry_slot = max(0, int(item["slot"]))
                except (TypeError, ValueError):
                    return _emit({"ok": False, "error": f"非法 slot：{item['slot']!r}"}, args) or 1
            entries.append((str(item["key"]), item["value"], entry_slot))
    elif isinstance(parsed, dict):
        for key, value in parsed.items():
            entries.append((str(key), value, default_slot))
    else:
        return _emit({"ok": False, "error": "批量输入必须是 JSON 对象或 {\"changes\": [...]}"}, args) or 1

    if not entries:
        return _emit({"ok": False, "error": "批量修改列表为空"}, args) or 1

    force = bool(args.force)
    validated: list[tuple[Any, Any, int]] = []
    errors: list[dict[str, Any]] = []
    for key, raw_val, entry_slot in entries:
        spec = spec_for(key)
        if spec is None:
            errors.append({"key": key, "error": f"未知键：{key}"})
            continue
        ok, value, err = _parse_python_value(raw_val, spec)
        if not ok:
            errors.append({"key": spec.key, "error": err})
            continue
        ok, err = _check_value(spec, value, force=force)
        if not ok:
            errors.append({"key": spec.key, "error": err})
            continue
        target_slot = 0 if spec.scope == "global" else entry_slot
        validated.append((spec, value, target_slot))

    if errors:
        return _emit(
            {"ok": False, "error": "批量校验失败，未写入任何修改", "errors": errors},
            args,
        ) or 1

    dry_run = bool(getattr(args, "dry_run", False))
    results: list[dict[str, Any]] = []

    def _apply_all() -> None:
        loaded: dict[int, Config] = {}
        for spec, value, target_slot in validated:
            cfg = loaded.get(target_slot)
            if cfg is None:
                cfg = _load(root, target_slot, persist=not dry_run)
                loaded[target_slot] = cfg
            cfg.set(spec.key, value)
        if not dry_run:
            for cfg in loaded.values():
                cfg.save()
        for spec, value, target_slot in validated:
            cfg = loaded[target_slot]
            applied = cfg.get(spec.key, spec.default)
            results.append(
                {
                    "key": spec.key,
                    "requested": value,
                    "applied": applied,
                    "clamped": applied != value,
                    "scope": spec.scope,
                    "slot": target_slot,
                    "file": str(_config_file(root, target_slot)),
                    "restart_required": spec.restart_required,
                }
            )

    if dry_run:
        _apply_all()
    else:
        try:
            with config_write_lock(root):
                _apply_all()
        except (OSError, TimeoutError) as exc:
            return _emit({"ok": False, "error": type(exc).__name__}, args) or 1

    return _emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "count": len(results),
            "results": results,
            "restart_required": any(item["restart_required"] for item in results),
        },
        args,
    )


def _cmd_export(args: argparse.Namespace, root: Path) -> int:
    payload = {
        "schema": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "count": len(SETTINGS),
        "settings": as_dicts(),
    }
    path = Path(args.path) if args.path else Path(root) / "settings-schema.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return _emit({"ok": True, "path": str(path), "count": len(SETTINGS)}, args)


def _cmd_path(args: argparse.Namespace, root: Path) -> int:
    return _emit(
        {
            "data_root": str(root),
            "config": str(root / "config.json"),
            "pet_configs": str(root / "config-pet-N.json"),
            "schema": str(root / "settings-schema.json"),
        },
        args,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code or 0)
    root = _resolve_root(args)
    commands = {
        "list": _cmd_list,
        "describe": _cmd_describe,
        "get": _cmd_get,
        "set": _cmd_set,
        "batch": _cmd_batch,
        "export": _cmd_export,
        "path": _cmd_path,
    }
    handler = commands.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


if __name__ == "__main__":
    raise SystemExit(main())
