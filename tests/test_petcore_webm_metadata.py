"""Cold WebM metadata must not keep a GUI object alive on a Python worker."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("scenario", ["release", "closed", "live"])
def test_cold_metadata_probe_obeys_clip_ownership(tmp_path, scenario):
    # Keep a native Qt lock failure and the process-wide media caches inside this test.
    result = subprocess.run(
        [sys.executable, "-m", "tests.test_petcore_webm_metadata", scenario, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, encoding="utf-8", timeout=120,
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1",
                 TEMP=str(tmp_path), TMP=str(tmp_path), TMPDIR=str(tmp_path)),
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _exercise(scenario: str, root: Path) -> None:
    import gc
    import shutil
    import threading
    import weakref

    import imageio_ffmpeg
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from petcore.media.codecs.webm_clip import WebMClip

    app = QApplication([])
    gui = threading.get_ident()
    source = min(Path("assets/characters/shenshen/videos").rglob("*.webm"),
                 key=lambda path: path.stat().st_size)
    path = shutil.copyfile(source, root / "cold.webm")
    entered = threading.Event()
    release = threading.Event()
    workers = []
    destroyed = []
    writes = []
    measured = []
    count = imageio_ffmpeg.count_frames_and_secs

    def probe(filename):
        # Hold the OS boundary so the owner can close the clip during the real probe.
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(45)
        measured.append(count(filename))
        return measured[-1]

    class ObservedClip(WebMClip):
        def __setattr__(self, name, value):
            if name == "_frame_count_exact" and value:
                writes.append(threading.get_ident())
            super().__setattr__(name, value)

    imageio_ffmpeg.count_frames_and_secs = probe
    clip = ObservedClip(path)
    clip.destroyed.connect(lambda: destroyed.append(threading.get_ident()), Qt.ConnectionType.DirectConnection)
    try:
        assert clip.duration() == 0.0
        assert entered.wait(30)
        assert len(workers) == 1 and workers[0].ident != gui
        if scenario in ("release", "closed"):
            clip.cleanup()
        if scenario == "release":
            ref = weakref.ref(clip)
            del clip
            gc.collect()
            assert ref() is None and destroyed == [gui], (ref(), destroyed)
    finally:
        release.set()
        for worker in workers:
            worker.join(45)
            assert not worker.is_alive()
    app.processEvents()
    assert len(measured) == 1
    if scenario == "live":
        assert writes == [gui], (gui, writes)
        assert (clip.frameCount(), clip.duration()) == measured[0]
        clip.cleanup()
    elif scenario == "closed":
        assert writes == [] and not destroyed
    else:
        assert writes == [] and destroyed == [gui]
    # A second clip should benefit from the finished probe even if the first closed.
    other = WebMClip(path)
    assert (other.frameCount(), other.duration()) == measured[0]
    assert len(workers) == 1
    other.cleanup()


if __name__ == "__main__":
    _exercise(sys.argv[1], Path(sys.argv[2]))
