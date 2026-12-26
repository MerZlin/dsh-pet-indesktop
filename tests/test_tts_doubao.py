# -*- coding: utf-8 -*-
"""豆包 provider 的硬约束：

① 变调调 ffmpeg 时**必须隐藏控制台窗口**（CREATE_NO_WINDOW）——机主对"又弹一个窗口"是红线；
② 音调为 0 时**不能起子进程**（直接写原音）；
③ 资源号按音色前缀选（issue #374）：公开音色 ``seed-tts-2.0``、声音复刻音色
   （``S_`` / ``ICL_`` 开头）``seed-icl-2.0``，选出来的值必须真的出现在发给服务端的
   header 上，且公开音色的行为逐字不变。
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

from pet.tts import doubao


def test_pitch_shift_hides_console_window(monkeypatch, tmp_path) -> None:
    """变调必须带 CREATE_NO_WINDOW——这是机主明说的红线，别退回去。"""
    captured: list[dict] = []

    def fake_run(args, **kwargs):
        captured.append(kwargs)
        Path(args[-1]).write_bytes(b"ID3shifted")

    monkeypatch.setattr(doubao.subprocess, "run", fake_run)
    monkeypatch.setattr(doubao, "_ffmpeg", lambda: "ffmpeg")
    out = tmp_path / "out.mp3"
    doubao._write_with_pitch(b"ID3raw", 15, out)

    assert captured, "变调没有起子进程"
    kwargs = captured[0]
    if sys.platform == "win32":
        assert kwargs.get("creationflags") == subprocess.CREATE_NO_WINDOW, (
            "变调子进程会弹控制台窗口：必须带 CREATE_NO_WINDOW"
        )
    assert out.read_bytes() == b"ID3shifted"


def test_zero_pitch_never_spawns_a_process(monkeypatch, tmp_path) -> None:
    """音调 0 时直接写原音，不应有任何子进程（避免无意义的窗口/开销）。"""
    called = []
    monkeypatch.setattr(doubao.subprocess, "run", lambda *a, **k: called.append(a))
    out = tmp_path / "raw.mp3"
    doubao._write_with_pitch(b"ID3raw", 0, out)
    # _write_with_pitch 只在 pitch>0 时被调用；直接调它传 0 也应走"无变调"分支
    assert out.read_bytes() == b"ID3raw"
    assert not called


def test_provider_contract_basics() -> None:
    provider = doubao.PROVIDER
    assert provider.id == "doubao"
    assert provider.availability({"api_key": ""}) == doubao.AVAILABILITY_CODE
    assert provider.availability({"api_key": "x"}) == ""
    values = {"voice": "zh_female_peiqi_uranus_bigtts", "pitch": 15, "api_key": "x"}
    assert provider.flavor(values) == "doubao|zh_female_peiqi_uranus_bigtts|15"
    plan = provider.plan(values)
    assert plan["ext"] == "mp3" and plan["pitch"] == 15
    assert "x" not in provider.flavor(values), "凭据绝不许进缓存键（flavor）"


@pytest.mark.parametrize("pitch", [0, 30, 99, -5])
def test_plan_clamps_pitch(pitch: int) -> None:
    plan = doubao.PROVIDER.plan({"voice": "v", "pitch": pitch, "api_key": "x"})
    assert 0 <= plan["pitch"] <= 30


# ---------------------------------------------------------------- 资源号（issue #374）
class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def read(self) -> bytes:
        return self._payload


def _capture_requests(monkeypatch, payload: bytes = b"") -> list:
    """只替换网络边界，返回真正交给 ``opener.open`` 的 Request（发给服务端的那一份）。"""
    seen: list = []

    class _Opener:
        def open(self, request, timeout=None):
            seen.append(request)
            return _FakeResponse(payload)

    monkeypatch.setattr(doubao.urllib.request, "build_opener", lambda *a, **k: _Opener())
    return seen


def _sent_headers(request) -> dict:
    return {name.lower(): value for name, value in request.header_items()}


def _audio_payload() -> bytes:
    frame = {"data": base64.b64encode(b"ID3audio").decode("ascii")}
    return ("data: " + json.dumps(frame) + "\n").encode("utf-8")


@pytest.mark.parametrize("speaker", [
    "zh_female_peiqi_uranus_bigtts",
    "zh_female_vv_uranus_bigtts",
    "zh_male_tiancaitongsheng_uranus_bigtts",
    "",            # 空音色：plan() 会兜底成默认公开音色，选资源号这一步也不许偏
    "   ",
    None,
])
def test_public_speakers_keep_the_public_resource(speaker) -> None:
    assert doubao._resource_for(speaker) == doubao.RESOURCE_ID == "seed-tts-2.0"


@pytest.mark.parametrize("speaker", [
    "S_jlD0Of1j2",
    "ICL_abcXYZ",
    " S_jlD0Of1j2 ",     # 首尾空白
    "s_jlD0Of1j2",       # 小写前缀
    "icl_abcxyz",
])
def test_clone_speakers_select_the_clone_resource(speaker) -> None:
    assert doubao._resource_for(speaker) == doubao.CLONE_RESOURCE_ID == "seed-icl-2.0"


@pytest.mark.parametrize(("speaker", "expected"), [
    ("zh_female_peiqi_uranus_bigtts", "seed-tts-2.0"),
    ("S_jlD0Of1j2", "seed-icl-2.0"),
    ("ICL_abcXYZ", "seed-icl-2.0"),
    ("", "seed-tts-2.0"),
])
def test_fetch_sends_the_selected_resource_header(monkeypatch, speaker, expected) -> None:
    seen = _capture_requests(monkeypatch, _audio_payload())
    doubao._fetch("key-abc", "你好", speaker)
    assert len(seen) == 1
    assert _sent_headers(seen[0])["x-api-resource-id"] == expected


def test_fetch_keeps_the_speaker_verbatim_in_the_body(monkeypatch) -> None:
    """只有选资源号时归一，请求体里的音色必须原样发出去。"""
    seen = _capture_requests(monkeypatch, _audio_payload())
    doubao._fetch("key-abc", "你好", "S_jlD0Of1j2")
    body = json.loads(seen[0].data.decode("utf-8"))
    assert body["req_params"]["speaker"] == "S_jlD0Of1j2"


def test_synth_with_clone_speaker_sends_the_clone_resource(monkeypatch, tmp_path) -> None:
    """plan() → synth() → _fetch() 整条链上，复刻音色带出去的是 seed-icl-2.0。"""
    seen = _capture_requests(monkeypatch, _audio_payload())
    provider = doubao.PROVIDER
    plan = provider.plan({"voice": "S_jlD0Of1j2", "pitch": 0, "api_key": "key-abc"})
    out = tmp_path / "out.mp3"
    provider.synth("你好", plan, out)
    assert _sent_headers(seen[0])["x-api-resource-id"] == "seed-icl-2.0"
    assert out.read_bytes() == b"ID3audio"


def test_server_rejection_is_not_reported_as_a_missing_key(monkeypatch) -> None:
    """55000000 是「音色与资源号不匹配」，不许记成「缺 Key」把排查方向带偏。"""
    payload = json.dumps({
        "code": 55000000,
        "message": "resource ID is mismatched with speaker related resource",
    }).encode("utf-8")
    _capture_requests(monkeypatch, payload)
    with pytest.raises(doubao.TtsUnavailable) as caught:
        doubao._fetch("key-abc", "你好", "S_jlD0Of1j2")
    text = str(caught.value)
    assert "55000000" in text
    assert "resource ID is mismatched" in text
    assert caught.value.code != doubao.AVAILABILITY_CODE
    assert "key-abc" not in text, "错误文案里不许出现 API Key"


def test_transport_failure_is_not_labelled_key_missing(monkeypatch, tmp_path) -> None:
    class _Opener:
        def open(self, request, timeout=None):
            raise urllib.error.URLError("boom")

    monkeypatch.setattr(doubao.urllib.request, "build_opener", lambda *a, **k: _Opener())
    plan = doubao.PROVIDER.plan({"voice": "S_jlD0Of1j2", "pitch": 0, "api_key": "key-secret"})
    with pytest.raises(doubao.TtsUnavailable) as caught:
        doubao.PROVIDER.synth("你好", plan, tmp_path / "out.mp3")
    assert caught.value.code != doubao.AVAILABILITY_CODE
    assert "key-secret" not in str(caught.value), "错误文案里不许出现 API Key"


def test_missing_key_still_reports_the_key_code(tmp_path) -> None:
    """真的没配 Key 时仍报缺 Key：这条语义不能被上面的修正吃掉。"""
    plan = doubao.PROVIDER.plan({"voice": "S_jlD0Of1j2", "pitch": 0, "api_key": ""})
    with pytest.raises(doubao.TtsUnavailable) as caught:
        doubao.PROVIDER.synth("你好", plan, tmp_path / "out.mp3")
    assert caught.value.code == doubao.AVAILABILITY_CODE
