# -*- coding: utf-8 -*-
"""动作音效包的**非法文件拒绝**口径（issue #344b）。

用户口径要求「wav 之外的文件**明确拒绝且可读原因**」。两个入口都要合格：

1. **导入入口**（:func:`pet.action_sound_pack.import_sound_pack`）：mp3/ogg/flac
   这类压缩音频、改了后缀的非 RIFF 文件、越界路径、超大文件、重名段、上限超出的
   段落，逐条进 ``rejected`` 并写明原因——**绝不静默跳过**；
2. **运行时扫描入口**（:func:`pet.action_sound.load_sound_index`）：用户直接把
   mp3 拖进 ``sounds/actions/`` 时，它也**不静默**——``problems`` 里点名某个文件
   不会被播放（修前是无声跳过，用户只会看到"放进去了还是没声音"）。

为什么这一版不做 mp3/ogg（结论写在契约 §二与 §八）：动作音效走的是 winmm 直放，
压缩源要拉 ``QAudioDecoder`` 转码链 + 一份转码缓存目录，"音效一响就常驻约 40MB
ffmpeg 后端"是本仓既有的实测教训。所以这里钉的不是"以后也不许支持"，而是
"今天不支持时，用户必须看得见为什么"。
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest


def _wav(path: Path, frames: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"\x00\x00" * frames
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
    header += b"data" + struct.pack("<I", len(data))
    path.write_bytes(header + data)
    return path


def _pack_dir(tmp_path: Path, name: str = "pack") -> Path:
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------- 压缩音频后缀
@pytest.mark.parametrize("suffix", [".mp3", ".ogg", ".flac", ".m4a", ".opus"])
def test_import_rejects_compressed_audio_by_name(tmp_path, suffix):
    """压缩音频逐条拒绝，原因里必须出现它的后缀与"只收 .wav"的判据。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    (src / f"轻轻.{suffix.lstrip('.')}").write_bytes(b"\x00" * 64)
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert [s.clip for s in result.imported] == ["涮火锅"]      # 好的那条照装
    bad = [item for item in result.rejected if f"轻轻{suffix}" in item.name]
    assert len(bad) == 1, result.rejected
    assert suffix in bad[0].reason
    assert ".wav" in bad[0].reason
    assert not (data_dir / "sounds" / "actions" / f"轻轻{suffix}").exists()


def test_import_rejects_wav_suffix_that_is_not_riff(tmp_path):
    """改了后缀的 mp3（``x.wav`` 里没有 RIFF 头）——按"不是可播放的 wav"拒绝。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    (src / "假的.wav").write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 32)
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert not result.imported
    assert len(result.rejected) == 1
    assert "RIFF" in result.rejected[0].reason
    assert not (data_dir / "sounds" / "actions" / "假的.wav").exists()


def test_import_rejects_path_escape_in_manifest_mapping(tmp_path):
    """manifest 指向包外（``../``）的条目：点名拒绝，不跟着写出去。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    (src / "manifest.json").write_text(json.dumps({
        "schema": 1, "mappings": {"逃逸段": "../../etc/passwd.wav"},
    }, ensure_ascii=False), encoding="utf-8")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert any("逃逸段" in item.name for item in result.rejected)
    manifest = json.loads(
        (data_dir / "sounds" / "actions" / "manifest.json").read_text(encoding="utf-8"))
    assert "逃逸段" not in manifest["mappings"]


def test_import_rejects_oversize_file_with_numbers(tmp_path, monkeypatch):
    """单文件上限：原因里给出实际大小与上限（用户要知道差多少）。"""
    from pet import action_sound_pack as sp

    monkeypatch.setattr(sp, "MAX_SOUND_BYTES", 1024)
    src = _pack_dir(tmp_path)
    big = src / "太大.wav"
    _wav(big)
    with big.open("r+b") as fh:
        fh.truncate(4096)
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    reason = result.rejected[0].reason
    assert "4096" in reason and "1024" in reason
    assert not result.imported


def test_import_rejects_duplicate_clip_names(tmp_path):
    """两个文件落在同一个段名上：后一个点名拒绝（先到先得，不静默覆盖）。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "a" / "涮火锅.wav")
    _wav(src / "b" / "涮火锅.wav")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert [s.clip for s in result.imported] == ["涮火锅"]
    assert any("段名重复" in item.reason for item in result.rejected)


def test_import_reports_count_cap_instead_of_silently_dropping(tmp_path, monkeypatch):
    """段数上限：多出来的段落必须点名（拒绝原因里给出上限数字）。"""
    from pet import action_sound_pack as sp

    monkeypatch.setattr(sp, "MAX_SOUND_COUNT", 2)
    src = _pack_dir(tmp_path)
    for name in ("一", "二", "三"):
        _wav(src / f"{name}.wav")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert len(result.imported) == 2
    assert any("上限" in item.reason and "2" in item.reason for item in result.rejected)


def test_import_rejects_mapping_target_missing_from_pack(tmp_path):
    """manifest 声明的目标文件不在包里：拒绝那一条，其余照装。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    (src / "manifest.json").write_text(json.dumps({
        "schema": 1, "mappings": {"不存在的段": "没有这个文件.wav"},
    }, ensure_ascii=False), encoding="utf-8")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert [s.clip for s in result.imported] == ["涮火锅"]
    assert any("没有这个文件.wav" in item.reason for item in result.rejected)


def test_import_lists_ignored_non_audio_files_instead_of_hiding_them(tmp_path):
    """非音频文件进 ``ignored``（可以不理，但结果里看得见，不是黑箱）。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    (src / "README.md").write_text("说明", encoding="utf-8")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert any("README.md" in name for name in result.ignored)


# ------------------------------------------------------- 运行时扫描也要点名
def test_runtime_scan_reports_unsupported_audio_in_custom_dir(tmp_path):
    """用户直接把 mp3 拖进 ``sounds/actions/``：索引 problems 必须点名它。"""
    from pet import action_sound as a

    data_dir = tmp_path / "data"
    target = data_dir / "sounds" / "actions"
    _wav(target / "涮火锅.wav")
    (target / "轻轻.mp3").write_bytes(b"\x00" * 64)

    index = a.load_sound_index(tmp_path / "nowhere", data_dir)

    assert "涮火锅" in index.entries
    assert any("轻轻.mp3" in problem for problem in index.problems), index.problems
    assert any("只收 .wav" in problem for problem in index.problems), index.problems


def test_runtime_scan_reports_unsupported_audio_in_pack_dir(tmp_path):
    """角色包目录里混进 mp3 同样要点名（包作者也可能放错）。"""
    from pet import action_sound as a

    pack = tmp_path / "chars" / "shenshen" / "2.0.0-base-640x360"
    _wav(pack / "sounds" / "涮火锅.wav")
    (pack / "sounds" / "多余.ogg").write_bytes(b"\x00" * 32)

    index = a.load_sound_index(pack)

    assert any("多余.ogg" in problem for problem in index.problems), index.problems


def test_runtime_scan_does_not_report_unrelated_files(tmp_path):
    """README/封面图这类非音频文件不许变成噪音（只认音频后缀）。"""
    from pet import action_sound as a

    data_dir = tmp_path / "data"
    target = data_dir / "sounds" / "actions"
    _wav(target / "涮火锅.wav")
    (target / "README.txt").write_text("说明", encoding="utf-8")
    (target / "cover.jpg").write_bytes(b"\xff\xd8\xff")

    index = a.load_sound_index(tmp_path / "nowhere", data_dir)

    assert not index.problems, index.problems
