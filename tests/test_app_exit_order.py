"""Run real app exit in fresh Qt processes (the writer exit latch is permanent)."""
from __future__ import annotations

import importlib.abc
import os
import site
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("topology", ["legacy", "overlay"])
@pytest.mark.parametrize("variant", ["slow", "queued", "deleted", "no-chat", "assistant"])
def test_real_qt_exit_order(tmp_path, topology, variant):
    result = subprocess.run(
        [sys.executable, "-m", "tests.test_app_exit_order", str(tmp_path), topology, variant],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen",
             "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
             "APPDATA": str(tmp_path), "LOCALAPPDATA": str(tmp_path),
             "XDG_CONFIG_HOME": str(tmp_path), "PET_RENDER_TOPOLOGY": topology,
             "PYTHONPATH": os.pathsep.join([str(ROOT), site.getusersitepackages()])},
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=35,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout.strip())
