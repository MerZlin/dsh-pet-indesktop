"""官方资源与 DLC 统一清单模型（纯解析与状态评估，零 Qt、零网络库）。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .. import __version__ as CORE_VERSION
from ..mods.manifest import requirement_valid, version_satisfies

DLC_SCHEMA = 1

KIND_CHARACTER_PACK = "character_pack"
KIND_LOCAL_LLM_RUNTIME = "local_llm_runtime"
KIND_LOCAL_LLM_MODEL = "local_llm_model"
KIND_FEATURE_MOD = "feature_mod"
KIND_STANDALONE_DLC = "standalone_dlc"
KIND_CONTENT_MOD = "content_mod"

KNOWN_KINDS = (
    KIND_CHARACTER_PACK,
    KIND_LOCAL_LLM_RUNTIME,
    KIND_LOCAL_LLM_MODEL,
    KIND_FEATURE_MOD,
    KIND_STANDALONE_DLC,
    KIND_CONTENT_MOD,
)

KIND_LABELS = {
    KIND_CHARACTER_PACK: "角色素材",
    KIND_LOCAL_LLM_RUNTIME: "本地模型运行时",
    KIND_LOCAL_LLM_MODEL: "本地模型",
    KIND_FEATURE_MOD: "功能扩展",
    KIND_STANDALONE_DLC: "小游戏与工具",
    KIND_CONTENT_MOD: "内容包",
}

CATEGORY_LABELS = {
    "": "全部",
    "character_pack": "角色素材",
    "local_llm": "本地模型",
    "feature_mod": "功能扩展",
    "standalone_dlc": "小游戏与工具",
    "content_mod": "内容包",
}

STATE_NEW = "new"
STATE_AVAILABLE = "available"
STATE_INSTALLED = "installed"
STATE_UPDATE = "update-available"
STATE_INCOMPATIBLE = "incompatible"
STATE_UNSUPPORTED = "unsupported"
STATE_BLOCKED = "blocked"

STATE_LABELS = {
    STATE_NEW: "新上架",
    STATE_AVAILABLE: "未安装",
    STATE_INSTALLED: "已安装",
    STATE_UPDATE: "可更新",
    STATE_INCOMPATIBLE: "需更新桌宠",
    STATE_UNSUPPORTED: "当前平台不支持",
    STATE_BLOCKED: "暂不可用",
}

_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}\Z")
_SHA256_RE = re.compile(r"\A[0-9a-fA-F]{64}\Z")
_FILENAME_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_DIRECTORY_NAMES = frozenset({".", ".."})
_PLATFORM_ALIASES = {
    "windows": "win32",
    "win": "win32",
    "win32": "win32",
    "macos": "darwin",
    "mac": "darwin",
    "osx": "darwin",
    "darwin": "darwin",
    "linux": "linux",
}
_VERSION_TOKENS_RE = re.compile(r"\d+")

UrlValidator = Callable[[str, str], bool]


def _default_url_validator(url: str, _kind: str) -> bool:
    text = str(url or "").strip().lower()
    return text.startswith("https://")


def normalize_platform(value: str) -> str:
    text = str(value or "").strip().lower()
    return _PLATFORM_ALIASES.get(text, text)


def safe_filename(name: object) -> bool:
    text = name if isinstance(name, str) else ""
    return bool(_FILENAME_RE.match(text)) and text not in _DIRECTORY_NAMES


def compare_versions(installed: str, latest: str) -> int:
    """比较版本号：``-1`` 表示可更新（``installed < latest``），``0`` 相等，``1`` 已是更新。

    支持 ``1.2.3``、``1``/``2``、``b12397`` 等官方发布常见写法；若格式不同但文本不等，
    按「可更新」处理以免漏掉跨格式升级。
    """
    left = str(installed or "").strip()
    right = str(latest or "").strip()
    if left == right:
        return 0
    if not left:
        return -1
    if not right:
        return 1
    left_nums = [int(item) for item in _VERSION_TOKENS_RE.findall(left)]
    right_nums = [int(item) for item in _VERSION_TOKENS_RE.findall(right)]
    if left_nums and right_nums:
        width = max(len(left_nums), len(right_nums))
        padded_left = left_nums + [0] * (width - len(left_nums))
        padded_right = right_nums + [0] * (width - len(right_nums))
        if padded_left < padded_right:
            return -1
        if padded_left > padded_right:
            return 1
        return 0
    return -1


@dataclass(frozen=True, slots=True)
class DlcPart:
    filename: str
    size: int
    sha256: str
    urls: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DlcFile:
    filename: str
    size: int
    sha256: str
    urls: tuple[str, ...]
    parts: tuple[DlcPart, ...] = ()
    prefer_parts: bool = False


@dataclass(frozen=True, slots=True)
class DlcItem:
    id: str
    kind: str
    name: str
    version: str
    files: tuple[DlcFile, ...]
    summary: str = ""
    released_at: str = ""
    min_core_version: str = ""
    platforms: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    links: Mapping[str, str] = field(default_factory=dict)
    meta: Mapping[str, Any] = field(default_factory=dict)
    blocked: bool = False
    blocked_reason: str = ""
    known_kind: bool = True

    @property
    def total_size(self) -> int:
        return sum(max(0, int(item.size)) for item in self.files)

    @property
    def primary_file(self) -> DlcFile | None:
        return self.files[0] if self.files else None

    @property
    def category_group(self) -> str:
        if self.kind in (KIND_LOCAL_LLM_RUNTIME, KIND_LOCAL_LLM_MODEL):
            return "local_llm"
        return self.kind

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)


@dataclass(frozen=True, slots=True)
class DlcIndex:
    schema: int
    items: tuple[DlcItem, ...]
    generated_at: str = ""
    diagnostics: tuple[str, ...] = ()
    from_legacy_packs: bool = False

    def by_id(self, item_id: str) -> DlcItem | None:
        wanted = str(item_id or "")
        for item in self.items:
            if item.id == wanted:
                return item
        return None


@dataclass(frozen=True, slots=True)
class DlcItemState:
    state: str
    reason: str = ""
    installed_version: str = ""
    latest_version: str = ""
    is_new: bool = False

    @property
    def label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)

    @property
    def downloadable(self) -> bool:
        return self.state in (STATE_NEW, STATE_AVAILABLE, STATE_UPDATE)


def _load_mapping(payload: bytes | str | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(payload, Mapping):
        return payload
    if isinstance(payload, (bytes, bytearray)):
        text = bytes(payload).decode("utf-8")
    elif isinstance(payload, str):
        text = payload
    else:
        raise ValueError("DLC 清单类型不支持")
    raw = json.loads(text)
    if not isinstance(raw, Mapping):
        raise ValueError("DLC 清单顶层必须是 JSON 对象")
    return raw


def _parse_parts(
    raw: object,
    *,
    kind: str,
    expected_size: int,
    validator: UrlValidator,
) -> tuple[tuple[DlcPart, ...], str]:
    if raw is None:
        return (), ""
    if not isinstance(raw, (list, tuple)) or not raw:
        return (), "parts 必须是非空数组"
    parts: list[DlcPart] = []
    seen: set[str] = set()
    for pos, item in enumerate(raw, 1):
        if not isinstance(item, Mapping):
            return (), f"分片 {pos} 不是对象"
        filename = item.get("filename")
        if not safe_filename(filename):
            return (), f"分片 {pos} filename 不合法"
        if filename in seen:
            return (), f"分片 {pos} filename 重复"
        seen.add(str(filename))
        size = item.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            return (), f"分片 {pos} size 必须是正整数"
        sha256 = item.get("sha256")
        if not isinstance(sha256, str) or _SHA256_RE.match(sha256.strip()) is None:
            return (), f"分片 {pos} sha256 不合法"
        urls = _parse_urls(item.get("urls"), kind=kind, validator=validator)
        if not urls:
            return (), f"分片 {pos} urls 缺失或不合法"
        parts.append(
            DlcPart(
                filename=str(filename),
                size=int(size),
                sha256=sha256.strip().lower(),
                urls=urls,
            )
        )
    total = sum(part.size for part in parts)
    if total != expected_size:
        return (), f"分片大小合计 {total} 与整包 {expected_size} 不一致"
    return tuple(parts), ""


def _parse_urls(raw: object, *, kind: str, validator: UrlValidator) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)) or not raw:
        return ()
    urls: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        candidate = item.strip()
        if not validator(candidate, kind):
            return ()
        if candidate not in urls:
            urls.append(candidate)
    return tuple(urls)


def _parse_file_entry(
    raw: Mapping[str, Any],
    *,
    kind: str,
    validator: UrlValidator,
) -> tuple[DlcFile | None, str]:
    filename = raw.get("filename")
    if not safe_filename(filename):
        return None, "filename 缺失或含非法字符"
    size = raw.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return None, f"{filename}: size 必须是正整数"
    sha256 = raw.get("sha256")
    if not isinstance(sha256, str) or _SHA256_RE.match(sha256.strip()) is None:
        return None, f"{filename}: sha256 缺失或不是 64 位十六进制"
    urls = _parse_urls(raw.get("urls"), kind=kind, validator=validator)
    parts, parts_problem = _parse_parts(
        raw.get("parts"), kind=kind, expected_size=int(size), validator=validator
    )
    if parts_problem:
        return None, f"{filename}: {parts_problem}"
    if not urls and not parts:
        return None, f"{filename}: urls 与 parts 不能同时为空"
    prefer_parts = raw.get("prefer_parts", False)
    if not isinstance(prefer_parts, bool):
        return None, f"{filename}: prefer_parts 必须是布尔"
    return (
        DlcFile(
            filename=str(filename),
            size=int(size),
            sha256=sha256.strip().lower(),
            urls=urls,
            parts=parts,
            prefer_parts=prefer_parts,
        ),
        "",
    )


def _clean_string_dict(raw: object) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(key, str) and isinstance(value, str) and value.strip():
            out[key] = value.strip()
    return out


def _clean_tags(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    values = [str(item).strip() for item in raw if isinstance(item, str) and item.strip()]
    return tuple(dict.fromkeys(values))


def _clean_platforms(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    values = [
        normalize_platform(item)
        for item in raw
        if isinstance(item, str) and item.strip()
    ]
    return tuple(dict.fromkeys(v for v in values if v))


def _parse_item(
    raw: object,
    position: int,
    *,
    validator: UrlValidator,
) -> tuple[DlcItem | None, str]:
    if not isinstance(raw, Mapping):
        return None, f"第 {position} 条不是对象"
    item_id = raw.get("id")
    if not isinstance(item_id, str) or _ID_RE.match(item_id) is None:
        return None, f"第 {position} 条 id 不合法"

    def reject(reason: str) -> tuple[None, str]:
        return None, f"{item_id}: {reason}"

    kind = raw.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        return reject("kind 为空")
    kind = kind.strip()
    known_kind = kind in KNOWN_KINDS

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return reject("name 为空")
    version = raw.get("version")
    if not isinstance(version, str) or not version.strip():
        return reject("version 为空")

    min_core = raw.get("min_core_version") or raw.get("core_requires") or ""
    if not isinstance(min_core, str):
        return reject("min_core_version 必须是字符串")
    min_core = min_core.strip()
    if min_core and not requirement_valid(min_core):
        # 允许纯 X.Y.Z 写法自动视作 >=X.Y.Z
        if re.match(r"^\d+\.\d+\.\d+$", min_core):
            min_core = f">={min_core}"
        else:
            return reject(f"min_core_version 格式无效：{min_core!r}")

    files: list[DlcFile] = []
    raw_files = raw.get("files")
    if raw_files is not None:
        if not isinstance(raw_files, (list, tuple)) or not raw_files:
            return reject("files 必须是非空数组")
        seen_names: set[str] = set()
        for entry_raw in raw_files:
            if not isinstance(entry_raw, Mapping):
                return reject("files 条目必须是对象")
            parsed_file, problem = _parse_file_entry(
                entry_raw, kind=kind, validator=validator
            )
            if parsed_file is None:
                return reject(problem)
            if parsed_file.filename in seen_names:
                return reject(f"重复文件名：{parsed_file.filename}")
            seen_names.add(parsed_file.filename)
            files.append(parsed_file)
    else:
        parsed_file, problem = _parse_file_entry(raw, kind=kind, validator=validator)
        if parsed_file is None:
            return reject(problem)
        files.append(parsed_file)

    meta = dict(raw.get("meta")) if isinstance(raw.get("meta"), Mapping) else {}
    if kind == KIND_CHARACTER_PACK and not meta.get("character"):
        character = raw.get("character")
        if isinstance(character, str) and character.strip():
            meta["character"] = character.strip()
        else:
            meta["character"] = item_id

    summary = raw.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        summary = raw.get("notes") if isinstance(raw.get("notes"), str) else ""

    blocked = raw.get("blocked", False)
    if not isinstance(blocked, bool):
        blocked = False
    blocked_reason = raw.get("blocked_reason")
    if not isinstance(blocked_reason, str):
        blocked_reason = ""

    return (
        DlcItem(
            id=item_id,
            kind=kind,
            name=name.strip(),
            version=version.strip(),
            files=tuple(files),
            summary=str(summary or "").strip(),
            released_at=str(raw.get("released_at") or "").strip()
            if isinstance(raw.get("released_at"), str)
            else "",
            min_core_version=min_core,
            platforms=_clean_platforms(raw.get("platforms")),
            tags=_clean_tags(raw.get("tags")),
            links=_clean_string_dict(raw.get("links")),
            meta=meta,
            blocked=blocked,
            blocked_reason=blocked_reason.strip(),
            known_kind=known_kind,
        ),
        "",
    )


def _adapt_legacy_pack(raw: object) -> dict[str, Any] | object:
    if not isinstance(raw, Mapping):
        return raw
    adapted = dict(raw)
    adapted.setdefault("kind", KIND_CHARACTER_PACK)
    if "summary" not in adapted and isinstance(adapted.get("notes"), str):
        adapted["summary"] = adapted["notes"]
    meta = dict(adapted.get("meta")) if isinstance(adapted.get("meta"), Mapping) else {}
    if isinstance(adapted.get("character"), str) and adapted["character"].strip():
        meta.setdefault("character", adapted["character"].strip())
    adapted["meta"] = meta
    return adapted


def parse_dlc_index(
    payload: bytes | str | Mapping[str, Any],
    *,
    url_validator: UrlValidator | None = None,
) -> DlcIndex:
    """解析统一 ``dlc-index.json``；自动兼容旧版 ``packs-index.json``（``packs[]``）。"""
    validator = url_validator or _default_url_validator
    raw = _load_mapping(payload)
    schema = raw.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != DLC_SCHEMA:
        raise ValueError(f"不支持的 DLC 清单版本：{schema!r}")

    from_legacy = False
    if isinstance(raw.get("items"), list):
        raw_items = raw["items"]
    elif isinstance(raw.get("packs"), list):
        from_legacy = True
        raw_items = [_adapt_legacy_pack(entry) for entry in raw["packs"]]
    else:
        raise ValueError("DLC 清单缺少 items 列表")

    items: list[DlcItem] = []
    seen_ids: set[str] = set()
    diagnostics: list[str] = []
    for pos, entry in enumerate(raw_items, 1):
        parsed, reason = _parse_item(entry, pos, validator=validator)
        if parsed is None:
            diagnostics.append(reason)
            continue
        if parsed.id in seen_ids:
            diagnostics.append(f"{parsed.id}: 重复 id，已跳过")
            continue
        seen_ids.add(parsed.id)
        items.append(parsed)

    if diagnostics and not items and raw_items:
        raise ValueError("DLC 清单没有可用条目：" + "；".join(diagnostics[:5]))

    return DlcIndex(
        schema=schema,
        items=tuple(items),
        generated_at=str(raw.get("generated_at") or "").strip()
        if isinstance(raw.get("generated_at"), str)
        else "",
        diagnostics=tuple(diagnostics),
        from_legacy_packs=from_legacy,
    )


def evaluate_item_state(
    item: DlcItem,
    installed_record: Mapping[str, Any] | None,
    *,
    seen_ids: set[str] | frozenset[str] = frozenset(),
    core_version: str = CORE_VERSION,
    platform: str = "win32",
) -> DlcItemState:
    installed_ver = (
        str(installed_record.get("version") or "").strip()
        if isinstance(installed_record, Mapping)
        else ""
    )

    if item.blocked:
        return DlcItemState(
            STATE_BLOCKED,
            item.blocked_reason or "官方暂未开放该资源",
            installed_version=installed_ver,
            latest_version=item.version,
        )

    if not item.known_kind:
        return DlcItemState(
            STATE_INCOMPATIBLE,
            f"需要更新桌宠本体后才支持类型「{item.kind}」",
            installed_version=installed_ver,
            latest_version=item.version,
        )

    current_plat = normalize_platform(platform)
    if item.platforms and current_plat not in item.platforms:
        return DlcItemState(
            STATE_UNSUPPORTED,
            f"当前平台（{current_plat}）不支持",
            installed_version=installed_ver,
            latest_version=item.version,
        )

    if item.min_core_version and not version_satisfies(item.min_core_version, core_version):
        return DlcItemState(
            STATE_INCOMPATIBLE,
            f"需要桌宠本体 {item.min_core_version}（当前 {core_version}）",
            installed_version=installed_ver,
            latest_version=item.version,
        )

    if installed_ver:
        if compare_versions(installed_ver, item.version) < 0:
            return DlcItemState(
                STATE_UPDATE,
                f"可从 v{installed_ver} 更新到 v{item.version}",
                installed_version=installed_ver,
                latest_version=item.version,
            )
        return DlcItemState(
            STATE_INSTALLED,
            installed_version=installed_ver,
            latest_version=item.version,
        )

    if item.id not in seen_ids:
        return DlcItemState(
            STATE_NEW,
            "新上架",
            installed_version="",
            latest_version=item.version,
            is_new=True,
        )

    return DlcItemState(
        STATE_AVAILABLE,
        installed_version="",
        latest_version=item.version,
    )


def count_badge(
    index: DlcIndex,
    installed_map: Mapping[str, Mapping[str, Any]],
    seen_ids: set[str] | frozenset[str],
    *,
    core_version: str = CORE_VERSION,
    platform: str = "win32",
) -> tuple[int, int]:
    """统计 ``(未读新上架数, 可更新数)``，用于侧栏角标展示。"""
    new_count = 0
    update_count = 0
    for item in index.items:
        state = evaluate_item_state(
            item,
            installed_map.get(item.id),
            seen_ids=seen_ids,
            core_version=core_version,
            platform=platform,
        )
        if state.state == STATE_NEW:
            new_count += 1
        elif state.state == STATE_UPDATE:
            update_count += 1
    return new_count, update_count
