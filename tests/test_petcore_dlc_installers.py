"""``petcore/dlc/installers.py`` & ``state.py`` 五类 DLC 安装、更新、卸载与本地绑定测试。"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

from petcore.dlc import installers, model, state
from tests import petcore_mod_entries as mod_entries


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_item(
    item_id: str,
    kind: str,
    version: str,
    payload: bytes,
    filename: str = "pkg.zip",
    meta: dict | None = None,
) -> model.DlcItem:
    return model.DlcItem(
        id=item_id,
        kind=kind,
        name=f"测试-{item_id}",
        version=version,
        files=(
            model.DlcFile(
                filename=filename,
                size=len(payload),
                sha256=_sha256(payload),
                urls=(f"https://github.com/MerZlin/Animations/releases/download/v1/{filename}",),
            ),
        ),
        meta=meta or {},
    )


def _zip_bytes(entries: dict[str, bytes | str]) -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_cross_volume_install_and_failed_update(tmp_path: Path, monkeypatch) -> None:
    import errno
    import os

    root, drive = tmp_path / "data", tmp_path / "other-drive"
    replace = os.replace

    def same_drive_only(src, dst):
        if (drive in Path(src).parents) != (drive in Path(dst).parents):
            raise OSError(errno.EXDEV, "WinError 17")
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", same_drive_only)
    for kind in (model.KIND_LOCAL_LLM_RUNTIME, model.KIND_STANDALONE_DLC):
        package = tmp_path / "app.zip"
        raw = _zip_bytes({"nested/llama-server.exe": b"v1"})
        item = _make_item(kind, kind, "1", raw, meta={"launch_exe": "llama-server.exe"})
        package.write_bytes(raw)
        out = installers.install_dlc_item(root, item, package, install_base_dir=drive)
        assert out.ok, out.message
        package.write_bytes(_zip_bytes({"readme.txt": b"bad"}))
        assert not installers.install_dlc_item(root, item, package, install_base_dir=drive).ok
        assert (drive / kind / "llama-server.exe").read_bytes() == b"v1"
        assert not list(drive.glob(".*"))
        assert not (root / ".dlc-staging").exists()


def test_character_pack_install_update_and_uninstall(tmp_path: Path) -> None:
    root = tmp_path / "root"
    z1 = tmp_path / "char1.zip"
    raw1 = _zip_bytes(
        {
            "videos/manifest.json": '{"body_box": [0, 0, 10, 10]}',
            "videos/idle/idle.webm": b"webm-v1",
        }
    )
    z1.write_bytes(raw1)
    item1 = _make_item("hero", model.KIND_CHARACTER_PACK, "1.0.0", raw1, meta={"character": "hero"})
    out1 = installers.install_dlc_item(root, item1, z1)
    assert out1.ok is True
    assert out1.mod_id == "character.hero"
    assert (root / "mods" / "character.hero" / "videos" / "idle" / "idle.webm").read_bytes() == b"webm-v1"

    # 升级 v1 -> v2 原子覆盖
    z2 = tmp_path / "char2.zip"
    raw2 = _zip_bytes(
        {
            "videos/manifest.json": '{"body_box": [0, 0, 20, 20]}',
            "videos/idle/idle.webm": b"webm-v2",
        }
    )
    z2.write_bytes(raw2)
    item2 = _make_item("hero", model.KIND_CHARACTER_PACK, "2.0.0", raw2, meta={"character": "hero"})
    out2 = installers.install_dlc_item(root, item2, z2)
    assert out2.ok is True
    assert (root / "mods" / "character.hero" / "videos" / "idle" / "idle.webm").read_bytes() == b"webm-v2"

    # 外部删掉目录后 sync_with_disk 自动退回未安装
    u = installers.uninstall_dlc_item(root, "hero")
    assert u.ok is True
    assert not (root / "mods" / "character.hero").exists()
    assert "hero" not in state.load_state(root).installed


def test_feature_mod_gate_and_trusted_marker_stripped(tmp_path: Path) -> None:
    root = tmp_path / "root"
    manifest = {
        "schema": 1,
        "id": "fun.demo",
        "kind": "feature",
        "name": "Demo Feature",
        "version": "1.0.0",
        "api_version": "1",
        "core_requires": ">=0.2.0,<2.0.0",
        "author": "official",
        "execution": "host-only",
        "entrypoint": mod_entries.PACKAGE_CREATE,
        "capabilities": ["speech.present"],
    }
    raw = _zip_bytes(
        {
            "mod.json": json.dumps(manifest),
            "host/__init__.py": "def create(h): return None\n",
            ".trusted": "forged",
        }
    )
    z = tmp_path / "mod.zip"
    z.write_bytes(raw)
    item = _make_item("fun.demo", model.KIND_FEATURE_MOD, "1.0.0", raw, meta={"mod_id": "fun.demo"})

    denied = installers.install_dlc_item(root, item, z, allow_feature=False)
    assert denied.ok is False

    allowed = installers.install_dlc_item(root, item, z, allow_feature=True)
    assert allowed.ok is True
    assert not (root / "mods" / "fun.demo" / ".trusted").exists()


def test_standalone_dlc_preserve_paths_and_sac_handling(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"
    raw1 = _zip_bytes(
        {
            "game-root/app.exe": b"exe-v1",
            "game-root/config.json": '{"default": 1}',
        }
    )
    z1 = tmp_path / "g1.zip"
    z1.write_bytes(raw1)
    item1 = _make_item(
        "sanguosha",
        model.KIND_STANDALONE_DLC,
        "1.0.0",
        raw1,
        meta={"launch_exe": "app.exe", "preserve_paths": ["config.json"]},
    )
    res1 = installers.install_dlc_item(root, item1, z1)
    assert res1.ok is True
    target = Path(res1.install_dir)
    # 模拟用户改过配置文件
    (target / "config.json").write_text('{"user": 99}', encoding="utf-8")

    raw2 = _zip_bytes(
        {
            "game-root/app.exe": b"exe-v2",
            "game-root/config.json": '{"default": 2}',
        }
    )
    z2 = tmp_path / "g2.zip"
    z2.write_bytes(raw2)
    item2 = _make_item(
        "sanguosha",
        model.KIND_STANDALONE_DLC,
        "2.0.0",
        raw2,
        meta={"launch_exe": "app.exe", "preserve_paths": ["config.json"]},
    )
    res2 = installers.install_dlc_item(root, item2, z2)
    assert res2.ok is True
    assert (target / "app.exe").read_bytes() == b"exe-v2"
    assert (target / "config.json").read_text(encoding="utf-8") == '{"user": 99}'

    # 模拟 Windows SAC (4551) 拦截
    def _sac_boom(*_a, **_k):
        exc = OSError("blocked")
        exc.winerror = 4551
        raise exc

    monkeypatch.setattr(subprocess, "Popen", _sac_boom)
    launched = installers.launch_standalone_dlc(root, "sanguosha")
    assert launched.ok is False
    assert "4551" in launched.message

    # 卸载保留 dlc-data
    save_file = root / "dlc-data" / "sanguosha" / "save.json"
    save_file.write_text('{"ok": true}', encoding="utf-8")
    uninstalled = installers.uninstall_dlc_item(root, "sanguosha")
    assert uninstalled.ok is True
    assert not target.exists()
    assert save_file.is_file()


def test_bind_local_gguf_and_containment_never_deletes_external_files(tmp_path: Path) -> None:
    root = tmp_path / "root"
    ext_dir = tmp_path / "my-external-models"
    ext_dir.mkdir()
    gguf = ext_dir / "qwen3.5.gguf"
    gguf.write_bytes(b"GGUF-FAKE-MODEL")

    bound = installers.bind_local_gguf(root, gguf)
    assert bound.ok is True
    un = installers.uninstall_dlc_item(root, bound.item_id)
    assert un.ok is True
    assert gguf.is_file(), "解绑本地 GGUF 绝不能删除磁盘上的原文件"

    # 测试：即使 dlc-state.json 被篡改指向外部目录，uninstall_dlc_item 也拒绝 rmtree 外部目录
    custom_models = tmp_path / "custom-models"
    custom_models.mkdir()
    outside_danger = tmp_path / "user-precious-folder"
    outside_danger.mkdir()
    (outside_danger / "keep.txt").write_text("safe", encoding="utf-8")
    state.record_installed(
        root,
        item_id="evil-model",
        kind=model.KIND_LOCAL_LLM_MODEL,
        version="1.0.0",
        install_dir=str(outside_danger),
        meta={"entry_file": "keep.txt"},
    )
    installers.uninstall_dlc_item(root, "evil-model", models_dir=custom_models)
    assert (outside_danger / "keep.txt").is_file(), "绝不允许越界删除外部目录"

    # 运行时 + 模型正常安装与 display_name 记录
    rt_raw = _zip_bytes({"llama/llama-server.exe": b"bin"})
    rt_zip = tmp_path / "rt.zip"
    rt_zip.write_bytes(rt_raw)
    rt_item = _make_item(
        "llama-rt",
        model.KIND_LOCAL_LLM_RUNTIME,
        "b12397",
        rt_raw,
        meta={"binary": "llama-server.exe"},
    )
    rt_res = installers.install_dlc_item(root, rt_item, rt_zip)
    assert rt_res.ok is True
    assert (Path(rt_res.install_dir) / "llama-server.exe").is_file()

    mdl_dir = custom_models / "qwen35-dlc"
    mdl_dir.mkdir(parents=True)
    (mdl_dir / "qwen35.gguf").write_bytes(b"gguf")
    mdl_item = _make_item(
        "qwen35-dlc",
        model.KIND_LOCAL_LLM_MODEL,
        "1.0.0",
        b"gguf",
        filename="qwen35.gguf",
        meta={"entry_file": "qwen35.gguf", "alias": "qwen35"},
    )
    mdl_res = installers.install_dlc_item(root, mdl_item, mdl_dir, models_dir=custom_models)
    assert mdl_res.ok is True
    assert state.load_state(root).installed["qwen35-dlc"]["meta"]["display_name"] == "测试-qwen35-dlc"


def test_custom_install_base_dir_lifecycle_and_safe_marker_uninstall(tmp_path: Path) -> None:
    from petcore.mods import loader as mod_loader

    root = tmp_path / "root"
    custom_base = tmp_path / "D_Drive_DLC"
    custom_base.mkdir()

    # 1. character_pack 安装到自定义目录并重启可发现
    z_char = tmp_path / "char.zip"
    raw_char = _zip_bytes(
        {"videos/manifest.json": '{"body_box": [0, 0, 10, 10]}', "videos/idle/idle.webm": b"webm"}
    )
    z_char.write_bytes(raw_char)
    char_item = _make_item("gpt", model.KIND_CHARACTER_PACK, "1.0.0", raw_char, meta={"character": "gpt"})
    char_res = installers.install_dlc_item(root, char_item, z_char, install_base_dir=custom_base)
    assert char_res.ok is True
    assert Path(char_res.install_dir) == custom_base / "character.gpt"
    assert (custom_base / "character.gpt" / "mod.json").is_file()
    assert str(custom_base / "character.gpt") in char_res.message

    assert custom_base in state.registered_mod_dirs(root)
    loaded = mod_loader.load_mods(root)
    assert "character.gpt" in {m.id for m in loaded.mods if m.enabled}

    # 2. feature_mod 安装到自定义目录：默认禁用；允许功能扩展后启用，且绝不信任外部 .trusted
    feat_manifest = {
        "schema": 1,
        "id": "fun.customdir",
        "kind": "feature",
        "name": "Custom Feature",
        "version": "1.0.0",
        "api_version": "1",
        "core_requires": ">=0.2.0,<2.0.0",
        "author": "official",
        "execution": "host-only",
        "entrypoint": mod_entries.PACKAGE_CREATE,
    }
    raw_feat = _zip_bytes(
        {
            "mod.json": json.dumps(feat_manifest),
            "host/__init__.py": "def create(h): return None\n",
            ".trusted": "forged",
        }
    )
    z_feat = tmp_path / "feat.zip"
    z_feat.write_bytes(raw_feat)
    feat_item = _make_item(
        "fun.customdir", model.KIND_FEATURE_MOD, "1.0.0", raw_feat, meta={"mod_id": "fun.customdir"}
    )
    feat_res = installers.install_dlc_item(
        root, feat_item, z_feat, allow_feature=True, install_base_dir=custom_base
    )
    assert feat_res.ok is True
    assert Path(feat_res.install_dir) == custom_base / "fun.customdir"
    assert not (custom_base / "fun.customdir" / ".trusted").exists()

    loaded_disabled = mod_loader.load_mods(root, allow_feature_mods=False)
    feat_disabled = next(m for m in loaded_disabled.mods if m.id == "fun.customdir")
    assert feat_disabled.enabled is False
    loaded_enabled = mod_loader.load_mods(root, allow_feature_mods=True)
    feat_enabled = next(m for m in loaded_enabled.mods if m.id == "fun.customdir")
    assert feat_enabled.enabled is True

    # 同自定义目录下未通过 dlc-state 登记的 feature mod 即使放 .trusted 也不允许加载
    rogue = custom_base / "evil.rogue"
    rogue.mkdir()
    (rogue / "mod.json").write_text(
        json.dumps({**feat_manifest, "id": "evil.rogue"}), encoding="utf-8"
    )
    (rogue / "host").mkdir()
    (rogue / "host" / "__init__.py").write_text("def create(h): return None\n", encoding="utf-8")
    (rogue / ".trusted").write_text("forged", encoding="utf-8")
    loaded_rogue = mod_loader.load_mods(root, allow_feature_mods=True)
    assert next(m for m in loaded_rogue.mods if m.id == "evil.rogue").enabled is False

    # 3. standalone_dlc / local_llm_runtime 写 .petcore-dlc.json 标记后可安全卸载
    raw_game = _zip_bytes({"app.exe": b"bin"})
    z_game = tmp_path / "game.zip"
    z_game.write_bytes(raw_game)
    game_item = _make_item(
        "mini-game", model.KIND_STANDALONE_DLC, "1.0.0", raw_game, meta={"launch_exe": "app.exe"}
    )
    game_res = installers.install_dlc_item(root, game_item, z_game, install_base_dir=custom_base)
    assert game_res.ok is True
    game_dir = custom_base / "mini-game"
    assert (game_dir / installers.DLC_MARKER_FILE).is_file()
    assert installers.uninstall_dlc_item(root, "mini-game").ok is True
    assert not game_dir.exists()

    # 4. local_llm_runtime 到自定义目录
    raw_rt = _zip_bytes({"llama-server.exe": b"rt"})
    z_rt = tmp_path / "rt2.zip"
    z_rt.write_bytes(raw_rt)
    rt_item = _make_item(
        "llama-custom", model.KIND_LOCAL_LLM_RUNTIME, "b1", raw_rt, meta={"binary": "llama-server.exe"}
    )
    rt_res = installers.install_dlc_item(root, rt_item, z_rt, install_base_dir=custom_base)
    assert rt_res.ok is True
    assert (custom_base / "llama-custom" / installers.DLC_MARKER_FILE).is_file()
    assert installers.uninstall_dlc_item(root, "llama-custom").ok is True
    assert not (custom_base / "llama-custom").exists()

    # 5. default_install_base_dir 优先用配置项
    assert installers.default_install_base_dir(
        root, model.KIND_CHARACTER_PACK, dlc_install_dir=str(custom_base)
    ) == custom_base
    assert installers.default_install_base_dir(root, model.KIND_CHARACTER_PACK) == root / "mods"
    assert installers.default_install_base_dir(root, model.KIND_STANDALONE_DLC) == root / "dlc"


def test_discover_setup_and_local_installed_mods_reflected_in_effective_map_and_badge(
    tmp_path: Path, monkeypatch
) -> None:
    from petcore import paths as pet_paths

    root = tmp_path / "data"
    install_mods = tmp_path / "app" / "mods"
    setup_mod = install_mods / "ai.chat"
    setup_mod.mkdir(parents=True)
    (setup_mod / "mod.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "ai.chat",
                "kind": "feature",
                "name": "AI chat",
                "version": "1.6.0",
                "api_version": "1",
                "core_requires": ">=0.1.0,<1.0.0",
                "author": "official",
                "execution": "host-only",
                "entrypoint": mod_entries.PACKAGE_CREATE,
            }
        ),
        encoding="utf-8",
    )
    (setup_mod / ".trusted").write_text("official\n", encoding="utf-8")

    local_mod = root / "mods" / "fun.travel"
    local_mod.mkdir(parents=True)
    (local_mod / "mod.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "fun.travel",
                "kind": "feature",
                "name": "Travel",
                "version": "2.0.0",
                "api_version": "1",
                "core_requires": ">=0.4.0,<1.0.0",
                "author": "official",
                "execution": "host-only",
                "entrypoint": mod_entries.PACKAGE_CREATE,
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(pet_paths, "install_mods_dir", lambda: install_mods)

    items = (
        _make_item("ai.chat", model.KIND_FEATURE_MOD, "1.6.0", b"z1", meta={"mod_id": "ai.chat"}),
        _make_item("fun.travel", model.KIND_FEATURE_MOD, "2.1.0", b"z2", meta={"mod_id": "fun.travel"}),
        _make_item("tool.ocr", model.KIND_FEATURE_MOD, "1.0.0", b"z3", meta={"mod_id": "tool.ocr"}),
    )
    idx = model.DlcIndex(schema=1, items=items)
    eff = state.effective_installed_map(root, index_items=items)

    assert eff["ai.chat"]["source"] == "setup"
    assert eff["ai.chat"]["version"] == "1.6.0"
    assert eff["fun.travel"]["source"] == "local"
    assert eff["fun.travel"]["version"] == "2.0.0"
    assert "tool.ocr" not in eff

    # ai.chat 随安装包已是最新 → 既不是新上架也不是可更新；
    # fun.travel 本地 2.0.0 < 远端 2.1.0 → 计为可更新；tool.ocr 计为新上架。
    assert model.evaluate_item_state(items[0], eff.get("ai.chat")).state == model.STATE_INSTALLED
    assert model.evaluate_item_state(items[1], eff.get("fun.travel")).state == model.STATE_UPDATE
    assert model.count_badge(idx, eff, set(), platform="win32") == (1, 1)


def test_discover_local_installed_skips_full_content_tree_scan(tmp_path, monkeypatch):
    """本地已装扫描只读 mod.json 元数据，绝不对角色包数千帧执行全树递归扫描。"""
    from petcore import paths as pet_paths
    from petcore.mods import manifest as mod_manifest

    root = tmp_path / "data"
    pack = root / "mods" / "character.shenshen"
    pack.mkdir(parents=True)
    (pack / "mod.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "character.shenshen",
                "kind": "content",
                "name": "Shenshen",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    bad = root / "mods" / "character.broken"
    bad.mkdir(parents=True)
    (bad / "mod.json").write_text("{not-json", encoding="utf-8")

    monkeypatch.setattr(pet_paths, "install_mods_dir", lambda: None)

    def _boom(*_args, **_kwargs):
        raise AssertionError("discover_local_installed must not recursively scan content pack tree")

    monkeypatch.setattr(mod_manifest, "_scan_content_pack", _boom)

    items = (
        _make_item(
            "shenshen",
            model.KIND_CHARACTER_PACK,
            "1.0.0",
            b"z1",
            meta={"character": "shenshen"},
        ),
        _make_item(
            "broken",
            model.KIND_CHARACTER_PACK,
            "1.0.0",
            b"z2",
            meta={"character": "broken"},
        ),
    )
    discovered = state.discover_local_installed(root, index_items=items)
    assert "shenshen" in discovered
    assert discovered["shenshen"]["mod_id"] == "character.shenshen"
    assert discovered["shenshen"]["version"] == "1.0.0"
    assert "broken" not in discovered
