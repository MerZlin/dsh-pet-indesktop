"""官方 ``dlc-index.json`` 发布清单生成器与校验工具。

支持将角色素材包、本地大模型运行时/模型、官方扩展、独立小游戏 DLC 与内容包写入
统一清单 ``dlc-index.json``（schema 1），自动计算本地包的 SHA-256 与字节大小，
校验 schema 后原子落盘，并可同步导出旧版客户端兼容的 ``packs-index.json``。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from petcore.dlc.model import (  # noqa: E402
    DLC_SCHEMA,
    KIND_CHARACTER_PACK,
    KIND_CONTENT_MOD,
    KIND_FEATURE_MOD,
    KIND_LOCAL_LLM_MODEL,
    KIND_LOCAL_LLM_RUNTIME,
    KIND_STANDALONE_DLC,
    parse_dlc_index,
)
from petcore.net.dlc import is_allowed_dlc_url  # noqa: E402

_CHUNK = 4 * 1024 * 1024


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while True:
            block = stream.read(_CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _load_or_init_index(path: Path) -> dict[str, Any]:
    if path.is_file():
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and payload.get("schema") == DLC_SCHEMA:
            items = [item for item in payload.get("items", []) if isinstance(item, dict)]
            payload["items"] = items
            return payload
    return {
        "schema": DLC_SCHEMA,
        "generated_at": _now_iso(),
        "items": [],
    }


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(body, encoding="utf-8", newline="\n")
    os.replace(temp, path)


def _parse_kv_pairs(raw: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in raw or ():
        if "=" not in item:
            continue
        key, val = item.split("=", 1)
        key = key.strip()
        val = val.strip()
        if key and val:
            out[key] = val
    return out


def _build_file_entry(
    *,
    file_path: Path | None,
    filename: str,
    size: int | None,
    sha256: str,
    urls: list[str],
    base_url: str,
    parts_json: Path | None = None,
    prefer_parts: bool = False,
) -> dict[str, Any]:
    resolved_name = str(filename or "").strip()
    if file_path is not None:
        p = Path(file_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"找不到包文件：{p}")
        resolved_name = resolved_name or p.name
        resolved_size = int(p.stat().st_size)
        resolved_sha = str(sha256 or sha256_file(p)).strip().lower()
    else:
        if not resolved_name:
            raise ValueError("未传 --file 时必须提供 --filename")
        if size is None or int(size) <= 0:
            raise ValueError("未传 --file 时必须提供正整数 --size")
        if not sha256.strip():
            raise ValueError("未传 --file 时必须提供 --sha256")
        resolved_size = int(size)
        resolved_sha = sha256.strip().lower()

    resolved_urls = [u.strip() for u in urls if u and u.strip()]
    if not resolved_urls and base_url.strip():
        resolved_urls = [base_url.rstrip("/") + "/" + resolved_name]
    entry: dict[str, Any] = {
        "filename": resolved_name,
        "size": resolved_size,
        "sha256": resolved_sha,
        "urls": resolved_urls,
    }
    if parts_json is not None:
        parts = json.loads(Path(parts_json).read_text(encoding="utf-8"))
        if not isinstance(parts, list) or not parts:
            raise ValueError(f"parts-json 必须是非空数组：{parts_json}")
        entry["parts"] = parts
        entry["prefer_parts"] = bool(prefer_parts)
    return entry


def _upsert_item(payload: dict[str, Any], entry: dict[str, Any]) -> None:
    items = [item for item in payload.get("items", []) if item.get("id") != entry["id"]]
    items.append(entry)
    payload["schema"] = DLC_SCHEMA
    payload["generated_at"] = _now_iso()
    payload["items"] = items


def export_legacy_packs(payload: dict[str, Any], target: Path) -> dict[str, Any]:
    """把 ``character_pack`` 项同步导出为旧版 ``packs-index.json``。"""
    packs: list[dict[str, Any]] = []
    for item in payload.get("items", []):
        if item.get("kind") != KIND_CHARACTER_PACK:
            continue
        files = item.get("files") if isinstance(item.get("files"), list) else []
        primary = files[0] if files else item
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        pack = {
            "id": item["id"],
            "name": item["name"],
            "version": item["version"],
            "filename": primary["filename"],
            "size": primary["size"],
            "sha256": primary["sha256"],
            "character": meta.get("character") or item["id"],
            "urls": list(primary.get("urls") or ()),
            "links": dict(item.get("links") or {}),
            "notes": str(item.get("summary") or ""),
        }
        if primary.get("parts"):
            pack["parts"] = primary["parts"]
            pack["prefer_parts"] = bool(primary.get("prefer_parts", False))
        packs.append(pack)
    legacy = {"schema": 1, "packs": packs}
    _write_atomic_json(target, legacy)
    return legacy


def validate_index(path: Path, *, allow_diagnostics: bool = False) -> tuple[int, tuple[str, ...]]:
    raw = path.read_bytes()
    index = parse_dlc_index(
        raw,
        url_validator=lambda url, kind: is_allowed_dlc_url(url, kind, allow_file=False),
    )
    if index.diagnostics and not allow_diagnostics:
        raise ValueError("清单校验发现问题：" + "；".join(index.diagnostics))
    return len(index.items), index.diagnostics


def _add_common_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--index", type=Path, required=True, help="dlc-index.json 输出路径")
    sub.add_argument("--id", required=True, help="唯一 DLC ID")
    sub.add_argument("--name", required=True, help="展示名称")
    sub.add_argument("--version", required=True, help="版本号")
    sub.add_argument("--file", type=Path, default=None, help="本地包路径（自动算 SHA-256 与大小）")
    sub.add_argument("--filename", default="", help="远端文件名（未传 --file 时必填）")
    sub.add_argument("--size", type=int, default=None, help="字节大小（未传 --file 时必填）")
    sub.add_argument("--sha256", default="", help="64 位 SHA-256（未传 --file 时必填）")
    sub.add_argument("--url", action="append", default=[], help="下载地址（可多次指定）")
    sub.add_argument("--base-url", default="", help="下载地址前缀，与文件名拼接")
    sub.add_argument("--summary", default="", help="简介")
    sub.add_argument("--min-core", default="", help="最低本体版本（如 >=0.5.0）")
    sub.add_argument("--platform", action="append", default=[], help="限制平台（可多次）")
    sub.add_argument("--tag", action="append", default=[], help="标签（可多次）")
    sub.add_argument("--link", action="append", default=[], help="外链键值对 key=url")
    sub.add_argument("--export-legacy-packs", type=Path, default=None, help="同步导出 packs-index.json")


def _common_item(args: argparse.Namespace, *, kind: str, meta: dict[str, Any], files: list[dict[str, Any]]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": args.id,
        "kind": kind,
        "name": args.name,
        "version": str(args.version),
        "summary": args.summary,
        "released_at": _now_iso(),
        "files": files,
    }
    if args.min_core:
        item["min_core_version"] = args.min_core
    if args.platform:
        item["platforms"] = list(args.platform)
    if args.tag:
        item["tags"] = list(args.tag)
    links = _parse_kv_pairs(args.link)
    if links:
        item["links"] = links
    if meta:
        item["meta"] = meta
    return item


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="build_dlc_index")
    subparsers = parser.add_subparsers(dest="cmd", required=True)

    p_char = subparsers.add_parser("add-character", help="添加或更新角色素材包")
    _add_common_args(p_char)
    p_char.add_argument("--character", default="", help="角色 ID（默认等于 --id）")
    p_char.add_argument("--parts-json", type=Path, default=None, help="分片 JSON 数组文件")
    p_char.add_argument("--prefer-parts", action="store_true")

    p_rt = subparsers.add_parser("add-runtime", help="添加或更新本地推理运行时")
    _add_common_args(p_rt)
    p_rt.add_argument("--binary", default="llama-server.exe", help="压缩包内可执行文件相对路径")

    p_model = subparsers.add_parser("add-model", help="添加或更新本地大模型")
    _add_common_args(p_model)
    p_model.add_argument("--entry-file", default="", help="模型主 GGUF 文件名")
    p_model.add_argument("--alias", default="", help="API 服务 model 字段名")
    p_model.add_argument("--mmproj-file", default="", help="可选多模态 mmproj 文件名")
    p_model.add_argument("--mmproj-url", action="append", default=[], help="mmproj 下载地址")
    p_model.add_argument("--mmproj-size", type=int, default=0)
    p_model.add_argument("--mmproj-sha256", default="")
    p_model.add_argument("--ram-gb-min", type=int, default=6)
    p_model.add_argument("--context-size", type=int, default=8192)
    p_model.add_argument("--reasoning-off", dest="reasoning_off", action="store_true", default=True)
    p_model.add_argument("--no-reasoning-off", dest="reasoning_off", action="store_false")

    p_mod = subparsers.add_parser("add-mod", help="添加或更新官方扩展 / 内容包")
    _add_common_args(p_mod)
    p_mod.add_argument("--kind", choices=(KIND_FEATURE_MOD, KIND_CONTENT_MOD), default=KIND_FEATURE_MOD)
    p_mod.add_argument("--mod-id", default="", help="压缩包 mod.json 声明的 id")

    p_game = subparsers.add_parser("add-standalone", help="添加或更新独立小游戏 / 工具 DLC")
    _add_common_args(p_game)
    p_game.add_argument("--launch-exe", default="", help="相对安装目录的启动程序路径")
    p_game.add_argument("--launch-arg", action="append", default=[], help="附加启动参数")
    p_game.add_argument("--preserve-path", action="append", default=[], help="更新时保留的相对路径")

    p_val = subparsers.add_parser("validate", help="校验 dlc-index.json 格式与白名单")
    p_val.add_argument("--index", type=Path, required=True)
    p_val.add_argument("--allow-diagnostics", action="store_true")
    p_val.add_argument("--export-legacy-packs", type=Path, default=None)

    args = parser.parse_args(argv)

    if args.cmd == "validate":
        count, diags = validate_index(args.index, allow_diagnostics=args.allow_diagnostics)
        if args.export_legacy_packs is not None:
            payload = json.loads(args.index.read_text(encoding="utf-8"))
            export_legacy_packs(payload, args.export_legacy_packs)
        print(f"OK: {count} items, {len(diags)} diagnostics")
        return 0

    payload = _load_or_init_index(args.index)
    primary = _build_file_entry(
        file_path=args.file,
        filename=args.filename,
        size=args.size,
        sha256=args.sha256,
        urls=args.url,
        base_url=args.base_url,
        parts_json=getattr(args, "parts_json", None),
        prefer_parts=bool(getattr(args, "prefer_parts", False)),
    )
    files = [primary]

    if args.cmd == "add-character":
        kind = KIND_CHARACTER_PACK
        meta = {"character": str(args.character or args.id).strip()}
    elif args.cmd == "add-runtime":
        kind = KIND_LOCAL_LLM_RUNTIME
        meta = {"binary": str(args.binary or "llama-server.exe").strip()}
    elif args.cmd == "add-model":
        kind = KIND_LOCAL_LLM_MODEL
        entry_file = str(args.entry_file or primary["filename"]).strip()
        meta = {
            "entry_file": entry_file,
            "alias": str(args.alias or args.id).strip(),
            "ram_gb_min": int(args.ram_gb_min),
            "context_size": int(args.context_size),
            "reasoning_off": bool(args.reasoning_off),
        }
        if args.mmproj_file:
            meta["mmproj_file"] = args.mmproj_file.strip()
            if args.mmproj_url and args.mmproj_size > 0 and args.mmproj_sha256:
                files.append(
                    _build_file_entry(
                        file_path=None,
                        filename=args.mmproj_file.strip(),
                        size=args.mmproj_size,
                        sha256=args.mmproj_sha256,
                        urls=args.mmproj_url,
                        base_url="",
                    )
                )
    elif args.cmd == "add-mod":
        kind = args.kind
        meta = {"mod_id": str(args.mod_id or args.id).strip()}
    elif args.cmd == "add-standalone":
        kind = KIND_STANDALONE_DLC
        meta = {}
        if args.launch_exe.strip():
            meta["launch_exe"] = args.launch_exe.strip()
        if args.launch_arg:
            meta["launch_args"] = list(args.launch_arg)
        if args.preserve_path:
            meta["preserve_paths"] = list(args.preserve_path)
    else:
        raise AssertionError(args.cmd)

    entry = _common_item(args, kind=kind, meta=meta, files=files)
    _upsert_item(payload, entry)
    _write_atomic_json(args.index, payload)
    count, diags = validate_index(args.index)
    if args.export_legacy_packs is not None:
        export_legacy_packs(payload, args.export_legacy_packs)
    print(f"已写入 {args.index}：{entry['id']} v{entry['version']}（共 {count} 项，诊断 {len(diags)} 条）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
