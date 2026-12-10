"""``petcore api-service``：管理 ``api.json`` 中的非密钥 API 服务规格（零 Qt、零网络）。

安全红线：
- 严禁通过 CLI 接收、存储、回显或记录 API Key、Token、Cookie 等任何凭据；
- 查询输出仅返回布尔值 ``has_key``（由钥匙串只读探测）与 ``keyring_available``；
- 所有写入都经过 ``ApiService.validate()``（端点白名单 + ``SECRET_HEADERS`` 拦截）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .. import paths
from ..api.credentials import KeyringCredentials
from ..api.presets import PRESETS, PRESET_BY_ID, service_from_preset
from ..api.spec import ApiService
from ..api.store import ApiStore
from ..config import Config
from ..storage.config_lock import config_write_lock
from . import common

_FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "api-key",
        "key",
        "secret",
        "token",
        "access_token",
        "password",
        "passwd",
        "authorization",
        "cookie",
        "sessdata",
        "credentials",
        "api_key_ref",
    }
)


def _check_no_secrets(doc: dict[str, Any]) -> str | None:
    for raw_key in doc:
        if str(raw_key or "").strip().lower() in _FORBIDDEN_SECRET_KEYS:
            return (
                f"严禁通过 CLI 传入凭据字段 '{raw_key}'；"
                "API Key 只存系统钥匙串，请在「设置 → API 与账户」中手动填写"
            )
    return None


def _has_key_lookup() -> tuple[bool, Any]:
    creds = KeyringCredentials()
    try:
        available = bool(creds.available())
    except Exception:  # noqa: BLE001 - 探测异常按不可用处理
        available = False

    def has_key(service_id: str) -> bool:
        if not available:
            return False
        try:
            return bool(creds.persisted("core.api", service_id))
        except Exception:  # noqa: BLE001
            return False

    return available, has_key


def _service_payload(
    service: ApiService,
    *,
    active_id: str,
    has_key: bool,
) -> dict[str, Any]:
    return {
        "service_id": service.service_id,
        **service.as_dict(),
        "active": service.service_id == active_id,
        "has_key": bool(has_key),
    }


def _cmd_presets(args: argparse.Namespace, _root: Path) -> int:
    items = [
        {
            "id": item.id,
            "name": item.name,
            "base_url": item.base_url,
            "chat_path": item.chat_path,
            "models_path": item.models_path,
            "model": item.model,
            "vision_model": item.vision_model,
            "balance_protocol": item.balance_protocol,
            "extra_headers": dict(item.extra_headers),
            "allow_lan_http": bool(item.allow_lan_http),
            "note": item.note,
        }
        for item in PRESETS
    ]
    return common.emit({"ok": True, "count": len(items), "presets": items}, args)


def _cmd_list(args: argparse.Namespace, root: Path) -> int:
    store = ApiStore(root)
    cfg = common.load_config(root, 0, persist=False)
    active_id = str(cfg.get("ai_service") or "").strip()
    keyring_available, has_key_fn = _has_key_lookup()
    items = [
        _service_payload(
            service,
            active_id=active_id,
            has_key=has_key_fn(service.service_id),
        )
        for service in store.services()
    ]
    return common.emit(
        {
            "ok": True,
            "path": str(store.path),
            "version": store.version(),
            "active_ai_service": active_id,
            "keyring_available": keyring_available,
            "count": len(items),
            "services": items,
        },
        args,
    )


def _cmd_get(args: argparse.Namespace, root: Path) -> int:
    service_id = str(args.service_id or "").strip()
    store = ApiStore(root)
    service = store.get(service_id)
    if service is None:
        return common.fail(f"未找到 API 服务：{service_id}", args)
    cfg = common.load_config(root, 0, persist=False)
    active_id = str(cfg.get("ai_service") or "").strip()
    keyring_available, has_key_fn = _has_key_lookup()
    return common.emit(
        {
            "ok": True,
            "keyring_available": keyring_available,
            "service": _service_payload(
                service,
                active_id=active_id,
                has_key=has_key_fn(service.service_id),
            ),
        },
        args,
    )


def _parse_extra_headers(raw: str | None) -> tuple[bool, dict[str, str] | None, str]:
    if raw is None:
        return True, None, ""
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        return False, None, f"--extra-headers 必须是合法 JSON 对象：{type(exc).__name__}"
    if not isinstance(parsed, dict):
        return False, None, "--extra-headers 必须是 JSON 对象"
    return True, {str(k): str(v) for k, v in parsed.items()}, ""


def _cmd_upsert(args: argparse.Namespace, root: Path) -> int:
    file_path = getattr(args, "file", None)
    payload_str = getattr(args, "payload", None)
    doc: dict[str, Any] = {}
    if file_path or payload_str is not None:
        ok_j, raw, err = common.read_json_input(
            file_path=file_path, inline_json=payload_str
        )
        if not ok_j:
            return common.fail(err, args)
        if not isinstance(raw, dict):
            return common.fail("API 服务规格 JSON 必须是对象", args)
        secret_err = _check_no_secrets(raw)
        if secret_err:
            return common.fail(secret_err, args)
        doc = raw

    service_id = str(args.service_id or doc.get("service_id") or "").strip()
    if not service_id:
        return common.fail("缺少 service_id", args)

    store = ApiStore(root)
    existing = store.get(service_id)

    preset_id = str(args.preset or doc.get("preset") or "").strip()
    base: dict[str, Any] = {}
    if existing is not None:
        base = existing.as_dict()
    if preset_id:
        preset = PRESET_BY_ID.get(preset_id)
        if preset is None:
            return common.fail(
                f"未知预设 '{preset_id}'（可用：{', '.join(sorted(PRESET_BY_ID))}）",
                args,
            )
        seeded = service_from_preset(preset, service_id=service_id).as_dict()
        if existing is None:
            base = seeded
        else:
            for k, v in seeded.items():
                base.setdefault(k, v)
            base["preset"] = preset.id

    for field_name in (
        "name",
        "base_url",
        "chat_path",
        "models_path",
        "model",
        "vision_model",
        "verify_ssl",
        "timeout",
        "balance_protocol",
        "extra_headers",
        "allow_lan_http",
        "preset",
    ):
        if field_name in doc:
            base[field_name] = doc[field_name]

    if args.name is not None:
        base["name"] = args.name
    if args.base_url is not None:
        base["base_url"] = args.base_url
    if args.chat_path is not None:
        base["chat_path"] = args.chat_path
    if args.models_path is not None:
        base["models_path"] = args.models_path
    if args.model is not None:
        base["model"] = args.model
    if args.vision_model is not None:
        base["vision_model"] = args.vision_model
    if args.timeout is not None:
        base["timeout"] = int(args.timeout)
    if args.balance_protocol is not None:
        base["balance_protocol"] = args.balance_protocol
    if args.verify_ssl is not None:
        ok_b, val_b = common.parse_bool_flag(args.verify_ssl)
        if not ok_b:
            return common.fail(f"无效布尔值 --verify-ssl={args.verify_ssl}", args)
        base["verify_ssl"] = val_b
    if args.allow_lan_http is not None:
        ok_b, val_b = common.parse_bool_flag(args.allow_lan_http)
        if not ok_b:
            return common.fail(
                f"无效布尔值 --allow-lan-http={args.allow_lan_http}", args
            )
        base["allow_lan_http"] = val_b

    ok_h, cli_headers, err = _parse_extra_headers(getattr(args, "extra_headers", None))
    if not ok_h:
        return common.fail(err, args)
    if cli_headers is not None:
        base["extra_headers"] = cli_headers

    if not base.get("name"):
        base["name"] = service_id

    try:
        candidate = ApiService.from_dict(service_id, base).validate()
    except ValueError as exc:
        return common.fail(f"API 服务规格校验失败：{exc}", args, code=str(exc))

    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        try:
            candidate = store.upsert(candidate)
        except (OSError, ValueError) as exc:
            return common.fail(str(exc), args)

    activation: dict[str, Any] | None = None
    if bool(getattr(args, "activate", False)):
        with config_write_lock(root):
            cfg = Config.load(root, persist=False)
            prev_service = str(cfg.get("ai_service") or "")
            if not dry_run:
                cfg.set("ai_service", candidate.service_id)
                cfg.save()
        activation = {
            "previous_ai_service": prev_service,
            "active_ai_service": candidate.service_id,
            "config_path": str(paths.config_path(root)),
        }

    cfg_read = common.load_config(root, 0, persist=False)
    active_id = (
        candidate.service_id
        if activation is not None
        else str(cfg_read.get("ai_service") or "").strip()
    )
    keyring_available, has_key_fn = _has_key_lookup()
    result: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "written": not dry_run,
        "created": existing is None,
        "path": str(store.path),
        "keyring_available": keyring_available,
        "service": _service_payload(
            candidate,
            active_id=active_id,
            has_key=has_key_fn(candidate.service_id),
        ),
        "note": "API Key 不会经 CLI 写入；如需鉴权请在「设置 → API 与账户」中填入系统钥匙串。",
    }
    if activation is not None:
        result["activation"] = activation
    return common.emit(result, args)


def _cmd_delete(args: argparse.Namespace, root: Path) -> int:
    service_id = str(args.service_id or "").strip()
    store = ApiStore(root)
    existing = store.get(service_id)
    if existing is None:
        return common.fail(f"未找到 API 服务：{service_id}", args)
    dry_run = bool(getattr(args, "dry_run", False))
    removed = True
    if not dry_run:
        removed = store.remove(service_id)
    cfg = common.load_config(root, 0, persist=False)
    was_active = str(cfg.get("ai_service") or "").strip() == service_id
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "deleted": removed and not dry_run,
            "service_id": service_id,
            "was_active": was_active,
            "keyring_untouched": True,
        },
        args,
    )


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore api-service",
        description="管理 api.json 中的非密钥 API 服务规格（绝不接收或回显 API Key）。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("presets", help="列出内置 API 服务预设", parents=[base])
    sub.add_parser("list", help="列出已配置的 API 服务规格（不含密钥）", parents=[base])

    p_get = sub.add_parser("get", help="查看单个 API 服务规格", parents=[base])
    p_get.add_argument("service_id")

    p_up = sub.add_parser("upsert", help="新增或更新 API 服务规格", parents=[base])
    p_up.add_argument("service_id", nargs="?", default=None)
    p_up.add_argument("--preset", default=None)
    p_up.add_argument("--name", default=None)
    p_up.add_argument("--base-url", default=None)
    p_up.add_argument("--chat-path", default=None)
    p_up.add_argument("--models-path", default=None)
    p_up.add_argument("--model", default=None)
    p_up.add_argument("--vision-model", default=None)
    p_up.add_argument("--timeout", type=int, default=None)
    p_up.add_argument("--verify-ssl", default=None)
    p_up.add_argument("--allow-lan-http", default=None)
    p_up.add_argument("--balance-protocol", choices=("none", "deepseek"), default=None)
    p_up.add_argument("--extra-headers", default=None)
    p_up.add_argument("--file", default=None)
    p_up.add_argument("--payload", default=None)
    p_up.add_argument("--activate", action="store_true")
    p_up.add_argument("--dry-run", action="store_true")

    p_del = sub.add_parser("delete", help="删除 api.json 中的服务规格（不碰钥匙串）", parents=[base])
    p_del.add_argument("service_id")
    p_del.add_argument("--dry-run", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code or 0)
    root = common.resolve_root(args)
    handlers = {
        "presets": _cmd_presets,
        "list": _cmd_list,
        "get": _cmd_get,
        "upsert": _cmd_upsert,
        "delete": _cmd_delete,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = ["main"]
