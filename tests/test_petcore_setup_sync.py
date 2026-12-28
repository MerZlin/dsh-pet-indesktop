from __future__ import annotations

import json
import shutil
from pathlib import Path

from petcore.dlc import state

ROOT = Path(__file__).resolve().parents[1]


def _pack(parent, key="fun.travel", version="1.0.0"):
    target = parent / key
    target.mkdir(parents=True)
    meta = json.loads((ROOT / "examples/petcore-mods/fun.travel/mod.json").read_text(encoding="utf8"))
    meta.update(id=key, version=version)
    (target / "mod.json").write_text(json.dumps(meta), encoding="utf8")
    (target / "host").mkdir()
    (target / "host/__init__.py").write_text("# " + version)
    return target


def _version(target):
    return json.loads((target / "mod.json").read_text(encoding="utf8"))["version"]


def test_upgrade_all_existing_locations_without_new_install_or_trust(tmp_path):
    from petcore.mods.setup_sync import build_inventory, sync_existing

    payload, app, root = (tmp_path / name for name in ("payload", "app/mods", "data"))
    _pack(payload, version="2.2.0")
    _pack(payload, "fun.festival")
    configured = tmp_path / "自定义目录"
    copies = [_pack(base) for base in (app, root / "mods", configured, tmp_path / "prior")]
    (copies[0] / ".trusted").write_text("ok")
    (copies[1] / "personal.txt").write_text("notes")
    (root / "config.json").write_text(json.dumps({"dlc_install_dir": str(configured)}))
    record = dict(kind="feature_mod", mod_id="fun.travel", install_dir=str(copies[-1]), version="1.0.0", sha256="stale", source="download")
    state.save_state(root, state.DlcLocalState(installed={"travel-item": record}, seen_ids=["keep"]))
    assert not sync_existing(payload, app, root, build_inventory(list(payload.iterdir())))
    for target in copies:
        assert _version(target) == "2.2.0"
        assert (target / "host/__init__.py").read_text() == "# 2.2.0"
        assert (target / ".trusted").exists() == (target == copies[0])
        assert not (target.parent / "fun.festival").exists()
    assert (copies[1] / "personal.txt").read_text() == "notes"
    current = state.load_state(root)
    assert current.seen_ids == ["keep"]
    assert current.installed["travel-item"] == dict(record, version="2.2.0", sha256="")


def test_setup_protects_bongo_settings_and_does_not_rewrite_equal_or_newer(tmp_path):
    from petcore.mods.setup_sync import build_inventory, sync_existing

    payload, app, root = (tmp_path / name for name in ("payload", "app/mods", "data"))
    key = "fun.bongo-feiyu"
    src = _pack(payload, key, "1.10.0")
    dst = _pack(app, key, "1.9.4")
    for folder, mode in ((src, "default"), (dst, "personal")):
        (folder / "runtime").mkdir()
        (folder / "runtime/config.json").write_text(mode)
    (src / "runtime/Bongo Cat Mver.exe").write_bytes(b"new")
    (dst / "runtime/stats.json").write_text("42")
    newer = _pack(root / "mods", key, "2.0.0")
    assert not sync_existing(payload, app, root, build_inventory(list(payload.iterdir())))
    assert _version(dst) == "1.10.0" and _version(newer) == "2.0.0"
    assert (dst / "runtime/config.json").read_text() == "personal"
    assert (dst / "runtime/stats.json").read_text() == "42"
    assert (dst / "runtime/Bongo Cat Mver.exe").read_bytes() == b"new"
    (dst / "host/__init__.py").write_text("local edit")
    assert not sync_existing(payload, app, root, build_inventory(list(payload.iterdir())))
    assert (dst / "host/__init__.py").read_text() == "local edit"
    assert not (root / "dlc-state.json").exists()


def test_setup_does_not_touch_unidentified_or_unrelated_packages(tmp_path):
    from petcore.mods.setup_sync import build_inventory, sync_existing

    payload, app, root = (tmp_path / name for name in ("payload", "app/mods", "data"))
    _pack(payload, version="2.2.0")
    other = _pack(app, "fun.other")
    shutil.copytree(other, app / "fun.travel")
    damaged = _pack(root / "mods")
    (damaged / "mod.json").write_text("{")
    sync_existing(payload, app, root, build_inventory(list(payload.iterdir())))
    assert (damaged / "mod.json").read_text() == "{"
    assert _version(app / "fun.travel") == "1.0.0"
    assert not (app / "fun.travel/.trusted").exists()


def test_setup_stages_every_optional_mod_for_upgrade_and_still_gates_new_installs():
    script = (ROOT / "packaging/petcore/petcore.iss").read_text(encoding="utf-8-sig")
    assert "--sync-setup-mods" in script
    tasks = [line for line in script.splitlines() if line.startswith('Name: "mod_')]
    staged = [line for line in script.splitlines() if 'DestDir: "{tmp}\\refresh\\' in line]
    assert len(tasks) == len(staged) >= 14
    for line in staged:
        name = line.split('DestDir: "{tmp}\\refresh\\')[1].split('"')[0]
        assert f"Check: NewMod('{name}')" in script
        assert "trust_marker" not in line


def test_modified_setup_payload_does_not_replace_trusted_code(tmp_path):
    from petcore.mods.setup_sync import build_inventory, sync_existing

    payload, app, root = (tmp_path / "payload"), (tmp_path / "app/mods"), (tmp_path / "data")
    incoming = _pack(payload, version="2.2.0")
    inventory = build_inventory([incoming])
    (incoming / "host/__init__.py").write_text("unexpected")
    target = _pack(app)
    (target / ".trusted").touch()
    assert sync_existing(payload, app, root, inventory) == [str(target)]
    assert _version(target) == "1.0.0"
    assert (target / ".trusted").exists()
    assert not list(app.glob(".staging-*"))
