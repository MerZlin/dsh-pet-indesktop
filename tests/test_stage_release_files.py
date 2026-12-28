# -*- coding: utf-8 -*-
from pathlib import Path

from scripts.stage_release_files import SOURCE_TO_RELEASE, project_version, stage


def test_stage_maps_all_eight_names_and_skips_unrelated(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for name in SOURCE_TO_RELEASE:
        (src / name).write_bytes(b"x")
    (src / "dsh-pet-standalone-gif-setup.exe").write_bytes(b"gif")
    out = tmp_path / "out"
    staged = stage(src, out, "4.5.0")
    assert len(staged) == 8
    names = sorted(p.name for p in out.iterdir())
    assert names == sorted(p.format(version="4.5.0") for p in SOURCE_TO_RELEASE.values())
    assert "dsh-pet-4.5.0-windows-x64-setup.exe" in names
    assert "dsh-pet-4.5.0-windows-x64-pet-only-setup.exe" in names
    assert all("webm" not in n for n in names)


def test_project_version_reads_single_source(tmp_path):
    pkg = tmp_path / "pet"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("__version__ = '4.5.0'\n", encoding="utf-8")
    assert project_version(tmp_path) == "4.5.0"
