# -*- coding: utf-8 -*-
"""目录/常量完整性测试（无需 GUI）。"""

from pet import catalog


def test_catalog_reload_and_real_character_assets():
    import importlib

    importlib.reload(catalog)
    asset_dir = catalog.resolve_character_video_dir(catalog.DEFAULT_CHARACTER)
    assert asset_dir.is_dir()
    names = {p.stem for pattern in ("*.webm", "*.gif") for p in asset_dir.rglob(pattern)}
    assert names
    assert catalog.build_categories(names)["clicks"]
    assert catalog.FRAME_MS > 0
