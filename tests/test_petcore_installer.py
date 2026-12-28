from __future__ import annotations

import sys
from pathlib import Path

from petcore import paths
from petcore.mods.loader import load_mods
from tests import petcore_mod_entries as mod_entries


ROOT = Path(__file__).resolve().parents[1]
ISS = ROOT / "packaging" / "petcore" / "petcore.iss"


def _iss_text() -> str:
    return ISS.read_text(encoding="utf-8-sig")


def test_installer_resolves_the_private_distribution_and_its_siblings() -> None:
    build = (ROOT / "scripts" / "build_petcore.ps1").read_text(encoding="utf-8-sig")
    assert ISS.relative_to(ROOT).as_posix() in build
    text = _iss_text().replace("\\", "/")
    assert '#define MySourceDist "../../dist-petcore/dsh-pet-core"' in text
    assert '#define MyOutputDir "../../dist-petcore"' in text
    assert 'Source: "../../examples/petcore-mods/fun.divination/*"' in text
    for filename in ("ChineseSimplified.isl", "trust_marker.txt"):
        assert f'"{filename}"' in text
        assert (ISS.parent / filename).is_file()


def test_setup_carries_the_whale_icon() -> None:
    text = _iss_text()
    assert "SetupIconFile=..\\..\\assets\\icon.ico" in text
    assert "UninstallDisplayIcon={app}\\dsh-pet-core.exe" in text


def test_setup_always_shows_the_directory_page_and_reuses_the_previous_path() -> None:
    text = _iss_text()
    assert "DisableDirPage=no" in text
    assert "UsePreviousAppDir=yes" in text
    assert "InstallLocation" in text
    assert "GetDefaultDir" in text
    assert "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\" in text


def test_build_script_bundles_the_menu_templates() -> None:
    script = (Path(__file__).resolve().parent.parent / "scripts" / "build_petcore.ps1").read_text(
        encoding="utf-8"
    )
    assert "petcore/menu_templates;petcore/menu_templates" in script


def test_bundled_mods_install_under_the_app_directory() -> None:
    text = _iss_text()
    assert "{userappdata}" not in text
    assert text.count("{app}\\mods\\") >= 5
    for mod_id in (
        "fun.divination",
        "fun.festival",
        "reminder.todo",
        "voice.chime",
        "media.music",
        "ai.chat",
        "tool.weather",
        "tool.file-reader",
    ):
        assert f"{{app}}\\mods\\{mod_id}" in text


def test_official_feature_tasks_are_opt_in() -> None:
    """随附扩展默认不勾选，只有已有副本自动同步。"""
    lines = _iss_text().splitlines()
    task_lines = {
        mod_id: next(line for line in lines if f'Name: "mod_{suffix}"' in line)
        for mod_id, suffix in (
            ("fun.divination", "divination"),
            ("fun.festival", "festival"),
            ("reminder.todo", "todo"),
            ("voice.chime", "chime"),
            ("media.music", "music"),
            ("ai.chat", "aichat"),
            ("tool.ocr", "ocr"),
            ("tool.weather", "weather"),
            ("tool.file-reader", "filereader"),
            ("ai.agent", "agent"),
        )
    }
    assert all("Flags: unchecked" in line for line in task_lines.values())


def test_install_mods_dir_is_only_used_when_frozen(tmp_path: Path, monkeypatch) -> None:
    assert paths.install_mods_dir() is None
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "install" / "dsh-pet-core.exe"))
    assert paths.install_mods_dir() == tmp_path / "install" / "mods"
    dirs = paths.user_mods_dirs(tmp_path / "data")
    assert dirs == (tmp_path / "data" / "mods", tmp_path / "install" / "mods")
    assert tmp_path / "install" / "mods" in paths.mods_dirs(tmp_path / "data")


def test_trusted_install_mod_loads_without_the_global_switch(
    tmp_path: Path, monkeypatch
) -> None:
    import json

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    install = tmp_path / "install"
    monkeypatch.setattr(sys, "executable", str(install / "dsh-pet-core.exe"))
    pack = install / "mods" / "tool.bundled"
    pack.mkdir(parents=True)
    (pack / "mod.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": "tool.bundled",
                "kind": "feature",
                "name": "Bundled tool",
                "name_zh": "随包工具",
                "version": "1.0.0",
                "api_version": "1",
                "execution": "host-only",
                "entrypoint": mod_entries.FACTORY_CREATE_HOST,
            }
        ),
        encoding="utf-8",
    )
    (pack / ".trusted").write_text("", encoding="utf-8")

    root = tmp_path / "data"
    result = load_mods(root, allow_feature_mods=False)

    mod = next(item for item in result.mods if item.manifest.id == "tool.bundled")
    assert mod.enabled is True
    assert mod.manifest.name_zh == "随包工具"


def test_build_collects_dynamic_festival_calendar_dependency():
    script = (Path(__file__).resolve().parent.parent / 'scripts' / 'build_petcore.ps1').read_text(encoding='utf-8')
    assert '"--collect-submodules", "lunar_python"' in script
    from lunar_python import Solar
    assert Solar.fromYmd(2032, 2, 29).getLunar().getSolar().toYmd() == '2032-02-29'


def test_every_bundled_mod_entry_is_gated_by_a_task() -> None:
    """每条 mod `[Files]` 行都必须带 `Tasks:`，否则「不勾选也写盘」（AUD-39）。"""
    text = _iss_text()
    offenders: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("Source:"):
            continue
        if "mods\\" not in stripped and "mods/" not in stripped:
            continue
        if 'DestDir: "{tmp}\\refresh\\' in stripped:
            assert "uninsneveruninstall" in stripped and ".trusted" in stripped
            continue
        if "Tasks:" not in stripped or "Check: NewMod(" not in stripped:
            offenders.append(stripped)
    assert not offenders, offenders
