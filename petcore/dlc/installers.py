"""官方 DLC 统一安装、原子更新、卸载与独立启动器（零 Qt、零网络）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable

from ..contracts.archive import MARKET_ARCHIVE_LIMITS, ArchiveLimits, BudgetExceeded
from ..contracts.capabilities import CAPABILITIES
from ..mods import install as mod_install
from ..mods.manifest import ModManifest, load_manifest, path_within, version_satisfies
from ..mods.trust import TRUST_MARKER
from . import state as dlc_state
from .model import (
    CORE_VERSION,
    KIND_CHARACTER_PACK,
    KIND_CONTENT_MOD,
    KIND_FEATURE_MOD,
    KIND_LOCAL_LLM_MODEL,
    KIND_LOCAL_LLM_RUNTIME,
    KIND_STANDALONE_DLC,
    DlcItem,
)

DLC_MARKER_FILE = ".petcore-dlc.json"

_CHUNK = 1024 * 1024
_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", "clock$"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)
_LOCAL_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
SAC_BLOCKED_WINERRORS = frozenset({4551, 3077})

ReloadCallback = Callable[[], None]
UninstallModCallback = Callable[[str], tuple[bool, str]]


@dataclass(frozen=True, slots=True)
class DlcActionOutcome:
    ok: bool
    message: str
    item_id: str = ""
    version: str = ""
    restart_required: bool = False
    install_dir: str = ""
    mod_id: str = ""


def _unsafe_entry_reason(name: str) -> str | None:
    if ":" in name:
        return "备用数据流（ADS）"
    for part in PurePosixPath(name.replace("\\", "/")).parts:
        stem = part.split(".")[0].strip().lower()
        if stem in _RESERVED_NAMES:
            return f"保留设备名 {part}"
    return None


def _extract_zip_safely(
    archive: Path, dest: Path, *, limits: ArchiveLimits | None = None
) -> Path:
    archive = Path(archive)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as handle:
        infos = handle.infolist()
        if limits is not None:
            if len(infos) > limits.entries:
                raise BudgetExceeded("entries", limits.entries, len(infos))
            declared = sum(max(int(info.file_size), 0) for info in infos)
            if declared > limits.expanded_bytes:
                raise BudgetExceeded("expanded", limits.expanded_bytes, declared)
        dest_root = dest.resolve()
        written = 0
        seen: set[str] = set()
        for info in infos:
            name = str(info.filename or "")
            if not name:
                continue
            windows = PureWindowsPath(name)
            parts = PurePosixPath(name.replace("\\", "/")).parts
            if (
                windows.is_absolute()
                or windows.drive
                or name.startswith(("/", "\\"))
                or ".." in parts
            ):
                raise ValueError(f"压缩包包含不安全路径：{name}")
            reason = _unsafe_entry_reason(name)
            if reason:
                raise ValueError(f"压缩包包含非法文件名：{name}（{reason}）")
            folded = name.replace("\\", "/").rstrip("/").casefold()
            if folded in seen:
                raise ValueError(f"压缩包存在大小写重名文件：{name}")
            seen.add(folded)
            if info.is_dir():
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"压缩包不允许符号链接：{name}")
            target = dest.joinpath(*parts)
            resolved = target.resolve()
            if not path_within(dest_root, resolved):
                raise ValueError(f"压缩包路径越界：{name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with handle.open(info) as src, target.open("wb") as out:
                while True:
                    block = src.read(_CHUNK)
                    if not block:
                        break
                    written += len(block)
                    if limits is not None and written > limits.expanded_bytes:
                        raise BudgetExceeded("expanded", limits.expanded_bytes, written)
                    out.write(block)
    return dest


def _unwrap_single_root(dest: Path, expected_rel: str = "") -> Path:
    if expected_rel and (dest / expected_rel).exists():
        return dest
    children = [child for child in dest.iterdir() if child.is_dir()]
    files = [child for child in dest.iterdir() if child.is_file()]
    if len(children) == 1 and not files:
        if not expected_rel or (children[0] / expected_rel).exists():
            return children[0]
    return dest


def _strip_trusted_marker(pack_dir: Path) -> bool:
    marker = Path(pack_dir) / TRUST_MARKER
    if not marker.exists():
        return False
    marker.unlink(missing_ok=True)
    return True


def _verify_mod_manifest(
    manifest: ModManifest,
    item: DlcItem,
    *,
    core_version: str = CORE_VERSION,
) -> str | None:
    expected_id = str(item.meta.get("mod_id") or item.id)
    expected_kind = "feature" if item.kind == KIND_FEATURE_MOD else "content"
    if manifest.id != expected_id:
        return f"包内 id ({manifest.id}) 与清单 ({expected_id}) 不一致"
    if manifest.kind != expected_kind:
        return f"包内 kind ({manifest.kind}) 与清单 ({expected_kind}) 不一致"
    if manifest.version != item.version:
        return f"包内 version ({manifest.version}) 与清单 ({item.version}) 不一致"
    unknown = [cap for cap in manifest.capabilities if cap not in CAPABILITIES]
    if unknown:
        return f"包内声明了未知能力：{', '.join(sorted(unknown))}"
    declared_caps = item.meta.get("capabilities")
    if isinstance(declared_caps, (list, tuple)):
        allowed_caps = {str(c) for c in declared_caps}
        extra = [cap for cap in manifest.capabilities if cap not in allowed_caps]
        if extra:
            return f"包内能力越权：{', '.join(sorted(extra))}"
    if manifest.core_requires and not version_satisfies(manifest.core_requires, core_version):
        return f"需要桌宠本体 {manifest.core_requires}（当前 {core_version}）"
    return None


def _atomic_swap_dir(staging: Path, target: Path, *, preserve_paths: tuple[str, ...] = ()) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if target.exists():
        for rel in preserve_paths:
            clean_rel = str(rel or "").strip().strip("/\\")
            if not clean_rel or ".." in clean_rel.split("/"):
                continue
            src = target / clean_rel
            dst = staging / clean_rel
            if src.is_dir():
                if dst.exists():
                    shutil.rmtree(dst, ignore_errors=True)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, dst)
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        backup = target.with_name(f".backup-{target.name}-{os.getpid()}")
        shutil.rmtree(backup, ignore_errors=True)
        os.replace(target, backup)
    try:
        os.replace(staging, target)
    except Exception:
        if backup is not None and backup.exists() and not target.exists():
            try:
                os.replace(backup, target)
            except OSError:
                pass
        raise
    finally:
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def default_models_dir(root: Path, cache_root: Path | None = None, configured: str = "") -> Path:
    text = str(configured or "").strip()
    if text:
        return Path(text)
    base = Path(cache_root) if cache_root is not None else Path(root)
    return base / "dlc-models"


def default_install_base_dir(
    root: Path,
    kind: str,
    *,
    cache_root: Path | None = None,
    dlc_install_dir: str = "",
    models_dir: str = "",
) -> Path:
    """解析某类 DLC 的默认安装父目录（先看对应设置项，未填回落到默认子目录）。"""
    root = Path(root)
    if kind == KIND_LOCAL_LLM_MODEL:
        return default_models_dir(root, cache_root=cache_root, configured=models_dir)
    configured_dlc = str(dlc_install_dir or "").strip()
    if configured_dlc:
        return Path(configured_dlc)
    if kind in (KIND_CHARACTER_PACK, KIND_CONTENT_MOD, KIND_FEATURE_MOD):
        return root / "mods"
    if kind == KIND_LOCAL_LLM_RUNTIME:
        return root / "dlc" / "llm-runtime"
    return root / "dlc"


def target_subdir_for_item(item: DlcItem) -> str:
    """计算某一 DLC 在安装父目录下实际落盘的子目录名。"""
    if item.kind == KIND_CHARACTER_PACK:
        char_id = str(item.meta.get("character") or item.id)
        return char_id if char_id.startswith("character.") else f"character.{char_id}"
    if item.kind in (KIND_CONTENT_MOD, KIND_FEATURE_MOD):
        return str(item.meta.get("mod_id") or item.id)
    return str(item.id)


def _write_dlc_marker(target: Path, *, item_id: str, kind: str) -> None:
    payload = {
        "schema": 1,
        "item_id": str(item_id),
        "kind": str(kind),
    }
    (Path(target) / DLC_MARKER_FILE).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _has_matching_dlc_marker(target: Path, item_id: str) -> bool:
    marker = Path(target) / DLC_MARKER_FILE
    if not marker.is_file():
        return False
    try:
        raw = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict) and str(raw.get("item_id") or "") == str(item_id)


def install_dlc_item(
    root: Path,
    item: DlcItem,
    downloaded_path: Path,
    *,
    allow_feature: bool = False,
    models_dir: Path | None = None,
    install_base_dir: Path | None = None,
    reload_mods: ReloadCallback | None = None,
    core_version: str = CORE_VERSION,
) -> DlcActionOutcome:
    """把下载/核对完毕的产物按 ``item.kind`` 安装并更新 ``dlc-state.json``。"""
    root = Path(root)
    downloaded_path = Path(downloaded_path)
    primary = item.primary_file
    sha256 = primary.sha256 if primary is not None else ""

    if not item.known_kind:
        return DlcActionOutcome(
            False,
            f"需要更新桌宠本体后才支持安装类型「{item.kind}」",
            item_id=item.id,
        )

    if item.kind == KIND_CHARACTER_PACK:
        from ..content.importer import install_character_source

        char_id = str(item.meta.get("character") or item.id)
        mods_base = Path(install_base_dir) if install_base_dir is not None else (root / "mods")
        ok, message, installed_char = install_character_source(
            downloaded_path,
            root,
            character_id=char_id,
            name=item.name,
            force=True,
            mods_dir=mods_base,
        )
        if not ok or not installed_char:
            return DlcActionOutcome(False, message, item_id=item.id)
        mod_id = f"character.{installed_char}" if not installed_char.startswith("character.") else installed_char
        target_dir = mods_base / mod_id
        dlc_state.record_installed(
            root,
            item_id=item.id,
            kind=item.kind,
            version=item.version,
            sha256=sha256,
            install_dir=str(target_dir),
            mod_id=mod_id,
            meta=dict(item.meta),
        )
        if callable(reload_mods):
            reload_mods()
        return DlcActionOutcome(
            True,
            f"已安装角色素材「{item.name}」v{item.version} -> {target_dir}",
            item_id=item.id,
            version=item.version,
            install_dir=str(target_dir),
            mod_id=mod_id,
        )

    if item.kind in (KIND_FEATURE_MOD, KIND_CONTENT_MOD):
        if item.kind == KIND_FEATURE_MOD and not allow_feature:
            return DlcActionOutcome(
                False,
                "功能扩展需要先在「扩展管理 → 允许功能扩展」勾选并保存。",
                item_id=item.id,
            )
        limits = MARKET_ARCHIVE_LIMITS if item.kind == KIND_FEATURE_MOD else None
        mods_base = Path(install_base_dir) if install_base_dir is not None else (root / "mods")
        work = root / ".dlc-staging"
        work.mkdir(parents=True, exist_ok=True)
        try:
            with mod_install.open_pack(downloaded_path, work_root=work, limits=limits) as pack:
                _strip_trusted_marker(pack)
                manifest, problems = load_manifest(pack)
                if manifest is None:
                    return DlcActionOutcome(
                        False,
                        f"扩展 manifest 无效：{'；'.join(problems)}",
                        item_id=item.id,
                    )
                problem = _verify_mod_manifest(manifest, item, core_version=core_version)
                if problem:
                    return DlcActionOutcome(False, problem, item_id=item.id)
                ok, message = mod_install.install(
                    pack,
                    root,
                    force=True,
                    keep_trust_marker=False,
                    mods_dir=mods_base,
                )
        except (OSError, BudgetExceeded, mod_install.InstallError) as exc:
            return DlcActionOutcome(False, f"安装扩展失败：{exc}", item_id=item.id)
        finally:
            try:
                work.rmdir()
            except OSError:
                pass
        if not ok:
            return DlcActionOutcome(False, message, item_id=item.id)
        needs_restart = (
            manifest.kind == "feature" and manifest.execution != "host-only"
        )
        target_dir = mods_base / manifest.id
        dlc_state.record_installed(
            root,
            item_id=item.id,
            kind=item.kind,
            version=item.version,
            sha256=sha256,
            install_dir=str(target_dir),
            mod_id=manifest.id,
            meta=dict(item.meta),
        )
        if callable(reload_mods) and not needs_restart:
            reload_mods()
        suffix = "（重启后生效）" if needs_restart else "（已热加载）"
        return DlcActionOutcome(
            True,
            f"已安装「{item.name}」v{item.version}{suffix} -> {target_dir}",
            item_id=item.id,
            version=item.version,
            restart_required=needs_restart,
            install_dir=str(target_dir),
            mod_id=manifest.id,
        )

    if item.kind == KIND_STANDALONE_DLC:
        base = Path(install_base_dir) if install_base_dir is not None else (root / "dlc")
        target = base / item.id
        data_dir = root / "dlc-data" / item.id
        data_dir.mkdir(parents=True, exist_ok=True)
        preserve = tuple(
            str(entry) for entry in (item.meta.get("preserve_paths") or ()) if isinstance(entry, str)
        )
        launch_rel = str(item.meta.get("launch_exe") or "").strip()
        staging_parent = root / ".dlc-staging"
        staging_parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f"{item.id}-", dir=str(staging_parent)))
        try:
            _extract_zip_safely(downloaded_path, staging)
            content_root = _unwrap_single_root(staging, launch_rel)
            if launch_rel:
                exe = (content_root / launch_rel).resolve()
                if not path_within(content_root.resolve(), exe) or not exe.is_file():
                    return DlcActionOutcome(
                        False,
                        f"包内缺少启动目标：{launch_rel}",
                        item_id=item.id,
                    )
            if content_root != staging:
                flat = Path(tempfile.mkdtemp(prefix=f"{item.id}-flat-", dir=str(staging_parent)))
                shutil.copytree(content_root, flat, dirs_exist_ok=True)
                shutil.rmtree(staging, ignore_errors=True)
                staging = flat
            _write_dlc_marker(staging, item_id=item.id, kind=item.kind)
            _atomic_swap_dir(staging, target, preserve_paths=preserve)
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(staging, ignore_errors=True)
            return DlcActionOutcome(False, f"安装失败：{exc}", item_id=item.id)
        finally:
            try:
                staging_parent.rmdir()
            except OSError:
                pass
        dlc_state.record_installed(
            root,
            item_id=item.id,
            kind=item.kind,
            version=item.version,
            sha256=sha256,
            install_dir=str(target),
            meta=dict(item.meta),
        )
        return DlcActionOutcome(
            True,
            f"已安装「{item.name}」v{item.version} -> {target}",
            item_id=item.id,
            version=item.version,
            install_dir=str(target),
        )

    if item.kind == KIND_LOCAL_LLM_RUNTIME:
        base = (
            Path(install_base_dir)
            if install_base_dir is not None
            else (root / "dlc" / "llm-runtime")
        )
        target = base / item.id
        binary_rel = str(item.meta.get("binary") or "llama-server.exe").strip()
        staging_parent = root / ".dlc-staging"
        staging_parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f"{item.id}-", dir=str(staging_parent)))
        try:
            _extract_zip_safely(downloaded_path, staging)
            content_root = _unwrap_single_root(staging, binary_rel)
            exe = (content_root / binary_rel).resolve()
            if not path_within(content_root.resolve(), exe) or not exe.is_file():
                return DlcActionOutcome(
                    False,
                    f"运行时包内缺少 {binary_rel}",
                    item_id=item.id,
                )
            if content_root != staging:
                flat = Path(tempfile.mkdtemp(prefix=f"{item.id}-flat-", dir=str(staging_parent)))
                shutil.copytree(content_root, flat, dirs_exist_ok=True)
                shutil.rmtree(staging, ignore_errors=True)
                staging = flat
            _write_dlc_marker(staging, item_id=item.id, kind=item.kind)
            _atomic_swap_dir(staging, target)
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(staging, ignore_errors=True)
            return DlcActionOutcome(False, f"安装运行时失败：{exc}", item_id=item.id)
        finally:
            try:
                staging_parent.rmdir()
            except OSError:
                pass
        dlc_state.record_installed(
            root,
            item_id=item.id,
            kind=item.kind,
            version=item.version,
            sha256=sha256,
            install_dir=str(target),
            meta=dict(item.meta),
        )
        return DlcActionOutcome(
            True,
            f"已安装推理运行时「{item.name}」{item.version} -> {target}",
            item_id=item.id,
            version=item.version,
            install_dir=str(target),
        )

    if item.kind == KIND_LOCAL_LLM_MODEL:
        base = (
            Path(install_base_dir)
            if install_base_dir is not None
            else Path(models_dir or default_models_dir(root))
        )
        model_dir = Path(downloaded_path) if downloaded_path.is_dir() else (base / item.id)
        entry_file = str(item.meta.get("entry_file") or (primary.filename if primary else "")).strip()
        if not entry_file or not (model_dir / entry_file).is_file():
            return DlcActionOutcome(
                False,
                f"模型目录缺少入口文件：{entry_file or '(未声明)'}",
                item_id=item.id,
            )
        _write_dlc_marker(model_dir, item_id=item.id, kind=item.kind)
        meta = dict(item.meta)
        meta.setdefault("entry_file", entry_file)
        meta.setdefault("alias", item.id)
        meta.setdefault("display_name", item.name)
        dlc_state.record_installed(
            root,
            item_id=item.id,
            kind=item.kind,
            version=item.version,
            sha256=sha256,
            install_dir=str(model_dir),
            meta=meta,
            files=[spec.filename for spec in item.files],
        )
        return DlcActionOutcome(
            True,
            f"模型「{item.name}」已就绪 -> {model_dir}",
            item_id=item.id,
            version=item.version,
            install_dir=str(model_dir),
        )

    return DlcActionOutcome(False, f"不支持的 DLC 类型：{item.kind}", item_id=item.id)


def bind_local_gguf(
    root: Path,
    gguf_path: Path,
    *,
    name: str = "",
    alias: str = "",
    mmproj_path: str = "",
    context_size: int = 8192,
    reasoning_off: bool = True,
) -> DlcActionOutcome:
    """绑定用户本机已有的 ``.gguf`` 模型（只记路径引用，绝不复制或删除原文件）。"""
    root = Path(root)
    source = Path(gguf_path).expanduser()
    if not source.is_file():
        return DlcActionOutcome(False, f"找不到模型文件：{source}")
    if source.suffix.lower() != ".gguf":
        return DlcActionOutcome(False, "请选择 .gguf 格式的本地模型文件")
    resolved = source.resolve()
    raw_slug = _LOCAL_SLUG_RE.sub("-", resolved.stem.lower()).strip("-._") or "model"
    model_id = f"local-{raw_slug[:48]}"
    state = dlc_state.load_state(root)
    # 避免不同目录同名 gguf 冲突
    if model_id in state.local_models and Path(
        str(state.local_models[model_id].get("external_path") or "")
    ) != resolved:
        suffix = abs(hash(str(resolved))) % 10000
        model_id = f"{model_id[:42]}-{suffix}"
    display = str(name or resolved.stem).strip()
    model_alias = str(alias or raw_slug).strip()
    dlc_state.add_local_model(
        root,
        model_id=model_id,
        name=display,
        gguf_path=str(resolved),
        alias=model_alias,
        mmproj_path=str(Path(mmproj_path).resolve()) if str(mmproj_path or "").strip() else "",
        context_size=int(context_size or 8192),
        reasoning_off=bool(reasoning_off),
    )
    return DlcActionOutcome(
        True,
        f"已绑定本地模型：{display}",
        item_id=model_id,
        install_dir=str(resolved.parent),
    )


def uninstall_dlc_item(
    root: Path,
    item_id: str,
    *,
    models_dir: Path | None = None,
    uninstall_mod: UninstallModCallback | None = None,
    reload_mods: ReloadCallback | None = None,
) -> DlcActionOutcome:
    """卸载受管 DLC 或解绑本地模型（本地绑定模型绝不删除外部 ``.gguf``）。"""
    root = Path(root)
    state = dlc_state.load_state(root)
    if item_id in state.local_models:
        dlc_state.remove_local_model(root, item_id)
        return DlcActionOutcome(
            True,
            "已从列表中移除本地模型绑定（未删除磁盘上的原 .gguf 文件）",
            item_id=item_id,
        )

    record = state.installed.get(item_id)
    if not isinstance(record, dict):
        return DlcActionOutcome(False, f"未安装：{item_id}", item_id=item_id)

    kind = str(record.get("kind") or "")
    mod_id = str(record.get("mod_id") or "")
    install_dir = Path(str(record.get("install_dir") or "")) if record.get("install_dir") else None

    if kind in (KIND_CHARACTER_PACK, KIND_FEATURE_MOD, KIND_CONTENT_MOD):
        mod_target: Path | None = None
        if install_dir is not None and (install_dir / "mod.json").is_file():
            mod_target = install_dir
        elif mod_id and (root / "mods" / mod_id / "mod.json").is_file():
            mod_target = root / "mods" / mod_id
        if callable(uninstall_mod) and mod_id and mod_target is not None:
            ok, message = uninstall_mod(mod_id)
            if not ok and mod_target.exists():
                return DlcActionOutcome(False, message, item_id=item_id, mod_id=mod_id)
        elif mod_target is not None:
            ok, message = mod_install.remove_at(mod_target, root=root)
            if not ok:
                return DlcActionOutcome(False, message, item_id=item_id, mod_id=mod_id)
            if callable(reload_mods):
                reload_mods()
        dlc_state.remove_installed(root, item_id)
        return DlcActionOutcome(True, f"已卸载 {item_id}", item_id=item_id, mod_id=mod_id)

    if kind in (KIND_STANDALONE_DLC, KIND_LOCAL_LLM_RUNTIME, KIND_LOCAL_LLM_MODEL):
        if install_dir is not None and install_dir.exists() and str(record.get("source") or "dlc") == "dlc":
            # 仅允许删除受管目录或带匹配 .petcore-dlc.json 的独立子目录，绝不误删外部路径
            resolved_dir = install_dir.resolve()
            allowed_bases = [
                (root / "dlc").resolve(),
                (root / "dlc-models").resolve(),
                default_models_dir(root).resolve(),
            ]
            if models_dir is not None:
                allowed_bases.append(Path(models_dir).resolve())
            within_managed = any(
                path_within(base, resolved_dir) and resolved_dir != base for base in allowed_bases
            )
            marker_owned = (
                resolved_dir != resolved_dir.parent
                and resolved_dir.name == item_id
                and _has_matching_dlc_marker(resolved_dir, item_id)
            )
            if within_managed or marker_owned:
                shutil.rmtree(resolved_dir, ignore_errors=False)
        dlc_state.remove_installed(root, item_id)
        note = "（个人存档保留在 dlc-data 目录）" if kind == KIND_STANDALONE_DLC else ""
        return DlcActionOutcome(True, f"已卸载 {item_id}{note}", item_id=item_id)

    dlc_state.remove_installed(root, item_id)
    return DlcActionOutcome(True, f"已移除记录：{item_id}", item_id=item_id)


def launch_standalone_dlc(root: Path, item_id: str) -> DlcActionOutcome:
    """启动已安装的独立小游戏/工具 DLC（捕获 Windows SAC 拦截）。"""
    root = Path(root)
    state = dlc_state.load_state(root)
    record = state.installed.get(item_id)
    if not isinstance(record, dict) or record.get("kind") != KIND_STANDALONE_DLC:
        return DlcActionOutcome(False, f"未安装独立 DLC：{item_id}", item_id=item_id)
    install_dir = Path(str(record.get("install_dir") or ""))
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    launch_rel = str(meta.get("launch_exe") or "").strip()
    if not launch_rel:
        return DlcActionOutcome(False, "该 DLC 未声明可启动程序，请打开目录查看。", item_id=item_id)
    exe = (install_dir / launch_rel).resolve()
    if not install_dir.is_dir() or not path_within(install_dir.resolve(), exe) or not exe.is_file():
        return DlcActionOutcome(False, f"启动程序缺失：{launch_rel}", item_id=item_id)
    args = [str(a) for a in (meta.get("launch_args") or ()) if isinstance(a, str)]
    data_dir = root / "dlc-data" / item_id
    data_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PETCORE_DLC_DATA_DIR"] = str(data_dir)
    try:
        subprocess.Popen([str(exe), *args], cwd=str(install_dir), env=env)
    except OSError as exc:
        if getattr(exc, "winerror", None) in SAC_BLOCKED_WINERRORS:
            return DlcActionOutcome(
                False,
                f"Windows 智能应用控制（SAC）拦截了该未签名程序（错误码 {exc.winerror}），无法启动。",
                item_id=item_id,
            )
        return DlcActionOutcome(False, f"启动失败：{exc}", item_id=item_id)
    return DlcActionOutcome(True, f"已启动「{item_id}」", item_id=item_id)
