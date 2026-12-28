"""T08：候选打包入口的契约（隔离输出、可指定解释器、不删未知目录）。

PowerShell 构建真正跑起来要 PyInstaller + Inno；这里用脚本文本锁定参数语义，
真实构建与签名结果写在交付报告里，不由单测冒充。
"""

from __future__ import annotations

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_petcore.ps1"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_petcore_build_selects_the_mixed_animation_set():
    from collections import Counter

    from scripts.prepare_petcore_assets import selected_clips

    videos = SCRIPT.parents[1] / "assets/characters/shenshen/videos"
    selected = selected_clips(videos)
    assert len(set(selected)) == 38
    assert len(set(videos.rglob("*.webm")) - set(selected)) == 68
    assert Counter(p.relative_to(videos).parts[0] for p in selected) == {
        "idle": 1, "drag": 1, "turn": 1, "move": 3, "click": 5, "events": 6, "random": 21,
    }
    assert {"写代码", "原地小憩沉眠", "三球抛接"} <= {p.stem for p in selected}
    script = _text()
    assert "scripts.prepare_petcore_assets" in script
    assert '"$stagedAssets;assets"' in script
    assert "backends.frameseq" in script and "backends.webm" in script


def test_petcore_verifies_presentmon_before_conversion_and_in_the_bundle():
    script = _text()
    source = "& $python -m scripts.verify_petcore_presentmon $root"
    packaged = "& $python -m scripts.verify_petcore_presentmon $internal"
    assert script.index(source) < script.index("-m scripts.prepare_petcore_assets")
    assert script.index("& $python @pyiArgs") < script.index(packaged) < script.index("Sign-Artifact $exe")
    assert "scripts/verify_presentmon.py" not in script
    for command in (source, packaged):
        assert script.split(command, 1)[1].lstrip().startswith("if ($LASTEXITCODE -ne 0) { throw")


def test_presentmon_checks_a_real_backend_without_legacy_imports(tmp_path):
    import shutil
    import subprocess
    import sys

    from petcore.platform import fps

    source = SCRIPT.parents[1]
    for relative in ("scripts/verify_presentmon.py", "scripts/verify_petcore_presentmon.py",
                     "petcore/__init__.py", "petcore/platform/__init__.py", "petcore/platform/fps.py"):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / relative, target)

    def verify(root):
        return subprocess.run(
            [sys.executable, "-E", "-S", "-X", "utf8", "-m", "scripts.verify_petcore_presentmon", str(root)],
            cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=30,
        )

    ok = verify(source)
    assert ok.returncode == 0 and fps.REQUIRED_SHA256 in ok.stdout and "x86-64" in ok.stdout, ok.stderr
    bundle = tmp_path / "real bundle" / "_internal"
    backend = Path(*fps.BACKEND_RELATIVE_DIR, fps.BACKEND_EXE_NAME)
    (bundle / backend).parent.mkdir(parents=True)
    assert verify(bundle).returncode == 1
    (bundle / backend).write_bytes(b"truncated")
    corrupt = verify(bundle)
    assert corrupt.returncode == 1 and "sha256" in corrupt.stderr
    shutil.copyfile(source / backend, bundle / backend)
    assert verify(bundle).returncode == 0


def test_petcore_stages_only_current_selected_generations(tmp_path):
    import json

    from scripts.check_frameseq_bundle import ENCODER_DESC, UNBLEND_MARK, clip_generation_dir, source_sha256
    from scripts.prepare_petcore_assets import stage_clip

    videos = tmp_path / "videos"
    videos.mkdir()
    source = videos / "demo.webm"
    source.write_bytes(b"source identity")
    digest = source_sha256(source)
    cache = tmp_path / "frameseq"
    generation = clip_generation_dir(source, videos, cache, digest)
    generation.mkdir(parents=True)
    meta = dict(source_sha256=digest, frames=1, encoder=ENCODER_DESC, unblend=UNBLEND_MARK)
    (generation / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (generation / "f_0001.webp").write_bytes(b"cached frame")
    (generation / "other.txt").write_text("private", encoding="utf-8")
    dest = tmp_path / "staged"
    stage_clip(source, videos, cache, dest)
    assert {p.name for p in (dest / generation.name).iterdir()} == {"meta.json", "f_0001.webp"}
    assert (generation / "other.txt").exists()


def test_staging_skips_legacy_build_outputs_without_touching_source(tmp_path, monkeypatch):
    import json
    import sys

    from scripts import prepare_petcore_assets as stage
    from scripts.check_frameseq_bundle import ENCODER_DESC, UNBLEND_MARK, clip_generation_dir, source_sha256

    assets = tmp_path / "assets"
    character = assets / "characters/shenshen"
    videos = character / "videos"
    videos.mkdir(parents=True)
    (assets / "icon-preview.png").write_bytes(b"build preview")
    legacy_skill = assets / "skills/demo/SKILL.md"
    legacy_skill.parent.mkdir(parents=True)
    legacy_skill.write_bytes(b"legacy assistant only")
    (assets / "local-only.txt").write_bytes(b"local file")
    (assets / "icon.ico").write_bytes(b"app icon")
    (videos / "icon-preview.png").write_bytes(b"part of the character")
    selected = tmp_path / "petcore-webp.txt"
    selected.write_text("\n".join(f"{i}.webm" for i in range(38)), encoding="utf-8")
    cache = character / "frameseq"
    for i in range(106):
        source = videos / f"{i}.webm"
        source.write_bytes(str(i).encode())
        if i < 38:
            digest = source_sha256(source)
            generation = clip_generation_dir(source, videos, cache, digest)
            generation.mkdir(parents=True)
            meta = dict(source_sha256=digest, frames=1, encoder=ENCODER_DESC, unblend=UNBLEND_MARK)
            (generation / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            (generation / "f_0001.webp").write_bytes(b"cached frame")
    (cache / "unselected").write_bytes(b"local cache")
    dest = tmp_path / "stage"
    monkeypatch.setattr(stage, "ROOT", tmp_path)
    monkeypatch.setattr(stage, "SELECTION", selected)
    monkeypatch.setattr(sys, "argv", ["prepare_petcore_assets", str(dest)])
    stage.main()

    assert not (dest / "icon-preview.png").exists()
    assert not (dest / "skills").exists()
    assert not (dest / "local-only.txt").exists()
    assert legacy_skill.read_bytes() == b"legacy assistant only"
    assert (assets / "icon-preview.png").read_bytes() == b"build preview"
    assert (dest / "icon.ico").read_bytes() == b"app icon"
    assert (dest / "characters/shenshen/videos/icon-preview.png").read_bytes() == b"part of the character"
    assert len(list((dest / "characters/shenshen/frameseq").iterdir())) == 38
    assert (cache / "unselected").is_file()


def test_build_script_exposes_isolated_output_and_python_path():
    text = _text()

    assert "[string]$OutputRoot" in text
    assert "[string]$PythonPath" in text
    assert "$distRoot = if ($OutputRoot)" in text


def test_build_script_wires_dist_work_and_spec_paths():
    text = _text()

    for flag in ('"--distpath", $distRoot', '"--workpath", $workRoot', '"--specpath", $specRoot'):
        assert flag in text, flag
    assert "dsh-pet-core/dsh-pet-core.exe" in text
    assert 'Join-Path $distRoot "check.json"' in text


def test_installer_output_and_source_follow_the_output_root():
    text = _text()

    assert '"/DMySourceDist=$distRoot\\dsh-pet-core"' in text
    assert '"/DMyOutputDir=$distRoot"' in text
    assert 'Join-Path $distRoot "dsh-pet-core-setup.exe"' in text


def test_installer_script_accepts_source_and_output_overrides():
    iss = (Path(__file__).resolve().parents[1] / "packaging" / "petcore" / "petcore.iss").read_text(
        encoding="utf-8"
    )

    assert "#ifndef MySourceDist" in iss
    assert "#define MySourceDist" in iss
    assert "#ifndef MyOutputDir" in iss
    assert "OutputDir={#MyOutputDir}" in iss
    assert 'Source: "{#MySourceDist}\\*"' in iss


def test_output_root_guards_against_root_and_existing_installer():
    text = _text()

    assert "OutputRoot must not be the repository root" in text
    assert "OutputRoot already contains an installer" in text


def test_clean_switch_never_deletes_directories():
    text = _text()

    assert '"--clean"' in text
    for destructive in ("Remove-Item", "rd /s", "rmdir /s"):
        assert destructive not in text, destructive


def _pwsh() -> str | None:
    import shutil

    return shutil.which("pwsh")


def test_dry_run_resolves_relative_output_root_under_the_repo() -> None:
    """相对路径必须相对仓库根解析（AUD-37）：`GetFullPath` 用的是进程 CWD。"""
    import subprocess
    from pathlib import Path

    pwsh = _pwsh()
    if pwsh is None:
        import pytest

        pytest.skip("pwsh 不可用")
    script = Path(__file__).resolve().parents[1] / "scripts" / "build_petcore.ps1"
    result = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-DryRun", "-OutputRoot", "rel-candidate"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    repo = str(Path(__file__).resolve().parents[1])
    dist_line = next(line for line in result.stdout.splitlines() if line.startswith("dist:"))
    assert "rel-candidate" in dist_line
    assert repo.lower() in dist_line.lower()


def test_dry_run_rejects_the_repository_root_even_with_a_trailing_separator() -> None:
    import subprocess
    from pathlib import Path

    pwsh = _pwsh()
    if pwsh is None:
        import pytest

        pytest.skip("pwsh 不可用")
    script = Path(__file__).resolve().parents[1] / "scripts" / "build_petcore.ps1"
    repo = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-DryRun", "-OutputRoot", f"{repo}\\"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode != 0
    assert "must not be the repository root" in (result.stdout + result.stderr)


def test_smoke_consumes_check_json_and_requires_strict_mode() -> None:
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "scripts" / "build_petcore.ps1").read_text(encoding="utf-8")
    assert "--check --strict" in text
    assert "ConvertFrom-Json" in text
    assert "menu_template" in text


def test_smoke_waits_for_the_windowed_exe() -> None:
    """``-Windowed`` 产物是 GUI 子系统：``& $exe`` 立刻返回，必须 Start-Process -Wait。

    实测（本机 2026-10-26）``& $exe --check --strict --out …`` 52ms 就返回、
    ``$LASTEXITCODE`` 为空、``check.json`` 尚未落盘，冒烟步骤随后抛「路径不存在」，
    整个构建在 dist 已生成的情况下失败。这条断言把「必须等待」钉在脚本里。
    """
    text = _text()
    assert "Start-Process -FilePath $exe" in text
    assert "-Wait -PassThru" in text
    assert "& $exe --check" not in text


def test_media_and_asset_builder_are_independent_of_legacy_python(tmp_path):
    import subprocess
    import sys

    probe = """
import sys
sys.modules['pet'] = None
from scripts import prepare_petcore_assets
from scripts.check_frameseq_bundle import ENCODER_DESC, UNBLEND_MARK
from petcore.media.codecs import frameseq_provision as provision
from pathlib import Path
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
from petcore.media import create_clip
from tests.test_petcore_animated_image import _ANIMATED_GIF

app = QApplication([])
gif = Path(sys.argv[1]) / "tiny.gif"
gif.write_bytes(_ANIMATED_GIF)
clip = create_clip(gif, "tiny")
assert clip.frame_count == 2 and clip.jump_to_frame(1)
assert clip.current_image().pixelColor(0, 0).blue() == 255
clip.close()
video = next(Path("assets/characters/shenshen/videos/idle").glob("*.webm"))
clip = create_clip(video, "idle")
loop = QEventLoop()
errors = []
clip.on_error(errors.append)
clip.on_frame(lambda _: loop.quit())
try:
    assert clip.start()
    if clip.current_image() is None:
        QTimer.singleShot(30000, loop.quit)
        loop.exec()
    image = clip.current_image()
    assert not errors and image is not None and not image.isNull(), errors
finally:
    clip.close()
assert prepare_petcore_assets.convert_clip is provision.convert_clip
assert (provision.ENCODER_DESC, provision.UNBLEND_MARK) == (ENCODER_DESC, UNBLEND_MARK)
"""
    subprocess.run([sys.executable, "-c", probe, str(tmp_path)], cwd=SCRIPT.parents[1], check=True, timeout=90)


def test_dsh_source_and_frozen_payloads_are_separate_from_legacy(tmp_path, monkeypatch):
    import sys
    from petcore.platform.dsh_install import plugin_root

    root = SCRIPT.parents[1] / "petcore" / "integrations"
    assert plugin_root() == root
    assert (root / "dsh-pet-bridge" / "channel.js").is_file()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    (tmp_path / "integrations").mkdir()
    assert plugin_root() is None
    bundled = tmp_path / "petcore" / "integrations"
    bundled.mkdir(parents=True)
    assert plugin_root() == bundled


def test_default_output_is_separate_from_legacy_and_stable_dist(tmp_path):
    import subprocess

    pwsh = _pwsh()
    if pwsh is None:
        import pytest

        pytest.skip("pwsh 不可用")
    command = [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT), "-DryRun"]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=120, check=True)
    paths = dict(line.split(":", 1) for line in result.stdout.splitlines() if ":" in line)
    output = SCRIPT.parents[1] / "dist-petcore"
    assert Path(paths["dist"].strip()) == Path(paths["spec"].strip()) == output
    assert Path(paths["work"].strip()) == output / ".work"
    assert Path(paths["check"].strip()) == output / "check.json"
    for reserved in ("dist-onedir", "dist-onedir/nested", "dist"):
        rejected = subprocess.run([*command, "-OutputRoot", reserved], cwd=tmp_path,
                                  capture_output=True, encoding="utf-8", timeout=120)
        assert rejected.returncode != 0
        assert "reserved" in rejected.stderr


def test_petcore_gate_runs_both_bridges_and_an_independent_python_suite():
    workflow = (SCRIPT.parents[1] / ".github/workflows/pr-test.yml").read_text(encoding="utf-8")
    assert "node petcore/integrations/dsh-pet-bridge/verify_import.mjs" in workflow
    assert "node integrations/dsh-pet-bridge/verify_import.mjs" in workflow
    assert "node --test tests/test_petcore_bridge_*.js" in workflow
    assert "--noconftest -p tests.petcore_pytest tests/test_petcore_*.py" in workflow
    isolated = workflow.split("- name: PetCore bridge and isolated tests", 1)[1].split("- name:", 1)[0]
    assert "continue-on-error" not in isolated and "||" not in isolated
    # 分片进程独享过滤条件，不能通过 GITHUB_ENV 改动其它步骤的收集范围。
    main = workflow.split("- name: Pytest (main suite)", 1)[1].split("- name:", 1)[0]
    assert workflow.index(isolated) < workflow.index(main)
    assert "GITHUB_ENV" not in isolated
    assert "run: python scripts/ci_shards.py" in main
    assert "PYTEST_ADDOPTS: --ignore-glob=tests/test_petcore_*.py" in main
    assert workflow.count("PYTEST_ADDOPTS") == 1
