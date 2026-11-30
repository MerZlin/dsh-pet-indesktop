# -*- coding: utf-8 -*-
"""命令行识别探针（``scripts/music_probe.py``）：与设置页共用同一份编排与格式。

这个脚本的全部价值在于"它说的和产品判定的是同一件事"。所以本文件只钉两条：

1. 它走 ``diagnostics.collect`` / ``diagnostics.render``（不是自己拼一份文本）；
2. 默认只在判定变化时打印，``--all`` 每拍都打印，退出码 0。

判定与证据全部用替身：脚本本身不联网、不落盘、不碰 COM。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from pet.music import diagnostics as music_diagnostics

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "music_probe.py"


def _probe_module():
    spec = importlib.util.spec_from_file_location("music_probe_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["music_probe_script"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def probe(monkeypatch):
    module = _probe_module()
    reports = [
        music_diagnostics.Report(
            status="playing", audio_state="audible", session_state="playing",
            reasons=("系统在出声。",), peak=0.4, peak_available=True,
            audio_available=True, window_reason="没有检测到已知播放器进程。",
        ),
        music_diagnostics.Report(
            status="paused", audio_state="silent", session_state="playing",
            reasons=("系统输出没有声音。",), peak=0.0, peak_available=True,
            audio_available=True, window_reason="没有检测到已知播放器进程。",
        ),
    ]
    calls: list[dict] = []

    def fake_collect(**kwargs):
        calls.append(kwargs)
        return reports[min(len(calls), len(reports)) - 1]

    monkeypatch.setattr(music_diagnostics, "collect", fake_collect)
    module.calls = calls
    return module


def test_probe_renders_through_the_shared_renderer(probe, capsys):
    assert probe.main(["--seconds", "0.4", "--interval", "0.2", "--all"]) == 0
    out = capsys.readouterr().out
    assert "识别诊断（只读" in out
    assert "判定：在播" in out and "判定：暂停" in out
    assert probe.calls, "探针没有调用共享编排"


def test_probe_prints_only_on_verdict_changes_by_default(probe, capsys):
    assert probe.main(["--seconds", "0.4", "--interval", "0.2"]) == 0
    out = capsys.readouterr().out
    assert out.count("识别诊断（只读") == 2, "默认应当在判定变化时各打印一次"


def test_probe_forwards_the_title_format(probe):
    assert probe.main(["--seconds", "0.3", "--interval", "0.2"]) == 0
    assert probe.calls[0]["title_format"] == ""

    probe.calls.clear()
    assert probe.main(
        ["--seconds", "0.3", "--interval", "0.2", "--title-format", "%artist% - %title%"]
    ) == 0
    assert probe.calls[0]["title_format"] == "%artist% - %title%"
