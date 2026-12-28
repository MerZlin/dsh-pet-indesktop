"""Real offline POSIX release payload, with the same loader as a frozen app."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys

import pytest

from petcore import paths
from petcore.mods.loader import load_mods
from tests.test_petcore_posix_packaging import ROOT, builder

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


@pytest.mark.parametrize('platform', ['linux', 'darwin'])
def test_packaged_official_dlc_set_is_loadable_and_checked(tmp_path, monkeypatch, platform):
    from petcore.platform.bundle import feature_problems

    executable = 'Pet.app/Contents/MacOS/dsh-pet-core' if platform == 'darwin' else 'app/dsh-pet-core'
    monkeypatch.setattr(paths.sys, 'frozen', True, raising=False)
    monkeypatch.setattr(paths.sys, 'executable', str(tmp_path / executable))
    monkeypatch.setattr(paths.sys, 'platform', platform)
    mods = paths.install_mods_dir()
    builder().stage_features(mods)
    root = tmp_path / 'profile'
    result = load_mods(root)
    expected = {file.parent.name for file in (ROOT / 'examples/petcore-mods').glob('*/mod.json')}
    expected.add('fun.bongo-feiyu')
    assert {m.id for m in result.mods if m.enabled} == expected
    assert not result.diagnostics
    assert not list(mods.rglob('*.exe')) and not list(mods.rglob('*.pyc'))
    assert not feature_problems(mods)
    (mods / 'ai.chat/.trusted').unlink()
    assert 'ai.chat' not in {m.id for m in load_mods(root).mods if m.enabled}
    assert any('ai.chat' in e for e in feature_problems(mods))
    (mods / 'fun.travel/host/__init__.py').unlink()
    assert any('fun.travel' in e for e in feature_problems(mods))


def test_feiyu_window_changes_clothes_and_reacts_to_keys(tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    path = ROOT / 'packaging/posix-mods/fun.bongo-feiyu/host/__init__.py'
    spec = importlib.util.spec_from_file_location('_test_feiyu', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        runtime = module.BongoRuntime(tmp_path)
        assert runtime.window is None
        runtime.toggle_bongo()
        win = runtime.window
        assert win.isVisible()
        photos = set()
        try:
            for index in range(9):
                runtime.configure(outfit=index)
                for mode in ('keyboard', 'standard'):
                    runtime.configure(mode=mode)
                    img = win.grab().toImage()
                    assert not img.isNull()
                    photos.add(bytes(img.constBits()))
            assert len(photos) == 18
            before = win.grab().toImage()
            QTest.keyPress(win, Qt.Key.Key_F)
            app.processEvents()
            assert win.grab().toImage() != before
            QTest.keyRelease(win, Qt.Key.Key_F)
            assert runtime.count >= 1
        finally:
            runtime.close()
        assert runtime.window is None
        restored = module.BongoRuntime(tmp_path)
        assert restored.outfit == 8 and restored.count == runtime.count
    finally:
        sys.modules.pop(spec.name, None)

@pytest.mark.parametrize('platform', ['linux', 'darwin'])
def test_bundle_cannot_be_uninstalled_or_overwritten_but_can_be_disabled(tmp_path, monkeypatch, platform):
    from petcore.mods import install, state
    from petcore.platform.bundle import feature_problems

    exe = 'Pet.app/Contents/MacOS/pet' if platform == 'darwin' else 'app/pet'
    monkeypatch.setattr(paths.sys, 'frozen', True, raising=False)
    monkeypatch.setattr(paths.sys, 'executable', str(tmp_path / exe))
    monkeypatch.setattr(paths.sys, 'platform', platform)
    mods = paths.install_mods_dir()
    builder().stage_features(mods)
    root = tmp_path / 'profile'
    owner = 'fun.travel'
    state.set_enabled(root, owner, False)
    assert not next(m for m in load_mods(root).mods if m.id == owner).enabled
    assert not install.remove_at(mods / owner, root=root)[0]
    assert not install.install(ROOT / 'examples/petcore-mods' / owner, root, mods_dir=mods, force=True)[0]
    assert not feature_problems(mods)
    assert owner in state.load_disabled(root)
    state.set_enabled(root, owner, True)
    assert next(m for m in load_mods(root).mods if m.id == owner).enabled


def test_authorized_newer_user_feature_survives_bundle_upgrade(tmp_path, monkeypatch):
    import json
    from petcore.mods import install

    monkeypatch.setattr(paths.sys, 'frozen', True, raising=False)
    monkeypatch.setattr(paths.sys, 'executable', str(tmp_path / 'app/pet'))
    monkeypatch.setattr(paths.sys, 'platform', 'linux')
    mods = paths.install_mods_dir()
    builder().stage_features(mods)
    root = tmp_path / 'profile'
    owner = 'ai.chat'
    assert install.install(mods / owner, root)[0]
    user = root / 'mods' / owner
    manifest = user / 'mod.json'
    data = json.loads(manifest.read_text(encoding='utf-8'))
    data['version'] = '99.1.0'
    manifest.write_text(json.dumps(data), encoding='utf-8')
    assert not (user / '.trusted').exists()
    for allowed, expected in ((False, mods / owner), (True, user)):
        result = load_mods(root, allow_feature_mods=allowed)
        selected = next(m for m in result.mods if m.id == owner)
        assert selected.path == expected and selected.enabled
    assert install.remove_at(user, root=root)[0]
    assert next(m for m in load_mods(root).mods if m.id == owner).path == mods / owner
