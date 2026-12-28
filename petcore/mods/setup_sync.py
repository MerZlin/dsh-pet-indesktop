"""Upgrade existing copies from the Windows installer without granting new trust."""

from __future__ import annotations

import json
from pathlib import Path

from .. import paths
from ..dlc import state
from ..dlc.model import KIND_FEATURE_MOD
from .install import _digest_tree, install
from .manifest import parse_version


def _configured_dir(root: Path) -> Path | None:
    try:
        config = json.loads(paths.config_path(root).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    value = config.get("dlc_install_dir") if isinstance(config, dict) else None
    if isinstance(value, str) and value.strip() and Path(value.strip()).is_absolute():
        return Path(value.strip())
    return None


def _linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def build_inventory(directories: list[Path]) -> dict[str, dict[str, str]]:
    """Build-time inventory of exactly the files staged by Setup."""
    inventory = {}
    for source in directories:
        key, _, kind = state._read_mod_identity(source) or (None, None, None)
        if not key or kind != "feature" or key in inventory:
            raise ValueError(f"Invalid bundled feature: {source}")
        inventory[key] = {
            name: digest for name, digest in _digest_tree(source).items() if "__pycache__" not in name.split("/") and not name.endswith((".pyc", ".trusted"))
        }
    return inventory


def sync_existing(payload: Path, app_mods: Path, root: Path, inventory: dict[str, dict[str, str]]) -> list[str]:
    """Only replace lower versions of matching feature IDs. Return failed targets."""
    local = state.load_state(root)
    records = {}
    for record in local.installed.values():
        if record.get("kind") != KIND_FEATURE_MOD:
            continue
        key = record.get("mod_id") or record.get("id")
        if not isinstance(key, str) or not isinstance(record.get("install_dir", ""), str):
            continue
        target = Path(record.get("install_dir") or root / "mods" / key)
        if target.is_absolute() and target.name == key:
            records.setdefault(target, []).append(record)
    bases = {root / "mods", app_mods}
    configured = _configured_dir(root)
    if configured:
        bases.add(configured)
    errors = []
    dirty = False
    for expected, hashes in inventory.items():
        source = payload / expected
        identity = state._read_mod_identity(source)
        if not identity or identity[0] != expected or identity[2] != "feature":
            errors.append(source.name)
            continue
        key, version, _ = identity
        incoming = parse_version(version)
        targets = {base / key for base in bases}
        targets.update(path for path in records if path.name == key)
        for target in targets:
            try:
                if not target.is_dir():
                    continue
                current = state._read_mod_identity(target)
                if _linked(target) or _linked(target.parent) or not current or current[0] != key or current[2] != "feature":
                    errors.append(str(target))
                    continue
                existing = parse_version(current[1])
                if existing < incoming:
                    ok, _ = install(source, root, force=True, mods_dir=target.parent, setup_files=hashes)
                    if not ok:
                        errors.append(str(target))
                        continue
                # Also repair a stale record if a previous state write failed after the swap.
                actual = version if existing < incoming else current[1]
                for record in records.get(target, ()):
                    if record.get("version") != actual:
                        record.update(version=actual, sha256="")
                        dirty = True
            except (OSError, ValueError):
                errors.append(str(target))
    if dirty:
        state.save_state(root, local)
    return errors


def run(payload: Path) -> int:
    app_mods = paths.install_mods_dir()
    if app_mods is None or not payload.is_absolute() or not payload.is_dir():
        return 2
    try:
        manifest = paths.repo_root() / "setup-mods.json"
        inventory = json.loads(manifest.read_text(encoding="utf-8"))
        failures = sync_existing(payload, app_mods, paths.data_root(), inventory)
        if not failures:
            return 0
    except (ValueError, OSError) as exc:
        failures = [type(exc).__name__]
    (payload.parent / "refresh-errors.txt").write_text("\n".join(failures), encoding="utf-8-sig")
    return 1
