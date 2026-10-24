# -*- coding: utf-8 -*-
"""分包**携带动作音效**（issue #344 发行侧）的安装契约回归。

音效随 core 分件下发（与 ``manifest.json`` / ``text_clips.json`` 同侧），走与
帧序列**同一笔安装事务**：解包预算 → 结构校验 → 逐文件摘要 → 落地（``__old__``
备份）→ 合并进 ``character.json`` 的 ``sounds``。不新增第二套包格式、不新增
第二套安装器、不新增第二个清单真相。

测试用 44 字节最小合法 WAV 头（0 帧）作为音频 fixture：仓库没有官方音效素材，
这些字节只验证"契约把文件校验、落地并被扫描到"，不是可供试听的音效。
"""
from __future__ import annotations

import hashlib
import json
import struct
import zipfile
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from pet import action_sound
from pet import character_pack as cp
from pet import frameseq_provision
from pet import pack_download as pd

FRAMES = 2


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _wav_bytes() -> bytes:
    header = b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
    return header + b"data" + struct.pack("<I", 0)


def _make_clip(base: Path, name: str, category: str = "idle") -> dict:
    d = base / "anim" / category / name
    d.mkdir(parents=True, exist_ok=True)
    for i in range(FRAMES):
        img = QImage(32, 24, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        assert img.save(str(d / f"f_{i + 1:04d}.webp"), "webp", 100)
    (d / "meta.json").write_text(json.dumps({
        "fps": 24.0, "frames": FRAMES, "encoder": frameseq_provision.ENCODER_DESC,
    }, ensure_ascii=False), encoding="utf-8")
    return {"name": name, "category": category, "dir": f"anim/{category}/{name}",
            "frames": FRAMES, "key_every": 12, "part": "core",
            "content_sha": pd.frame_digest(d),
            "bytes": sum(p.stat().st_size for p in d.glob("f_*.webp"))}


def _build(tmp_path: Path, *, sounds: list[dict] | None, extra_files=None,
           name: str = "shenshen-2.0.0-base-32x24.core.zip") -> Path:
    clips = [_make_clip(tmp_path, "待机"), _make_clip(tmp_path, "涮火锅", "random")]
    doc = {
        "schema": cp.SCHEMA, "id": "shenshen", "name": "深深",
        "canvas": [32, 24], "fps": 24.0,
        "pipeline": frameseq_provision.UNBLEND_MARK, "format": "lossless-frame-v1",
        "parts": ["core"], "clips": clips,
    }
    if sounds is not None:
        doc["sounds"] = sounds
    zpath = tmp_path / name
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("part.json", json.dumps(doc, ensure_ascii=False, indent=1))
        for clip in clips:
            src = tmp_path / clip["dir"]
            for p in sorted(src.iterdir()):
                zf.write(p, f"{clip['dir']}/{p.name}")
        for rel, data in (extra_files or {}).items():
            zf.writestr(rel, data)
    return zpath


def _sound_entry(name: str, payload: bytes, *, rel: str | None = None) -> dict:
    rel = rel or f"sounds/{name}.wav"
    return {"name": name, "file": rel, "sha256": _sha(payload), "bytes": len(payload)}


def test_install_places_and_indexes_sounds(tmp_path):
    payload = _wav_bytes()
    zpath = _build(tmp_path, sounds=[_sound_entry("涮火锅", payload)],
                   extra_files={"sounds/涮火锅.wav": payload})
    target = tmp_path / "chars" / "shenshen" / "2.0.0-base-32x24"
    info = pd.install_part(zpath, target)
    assert info["clips"] == 2
    assert (target / "sounds" / "涮火锅.wav").read_bytes() == payload
    doc = json.loads((target / "character.json").read_text(encoding="utf-8"))
    assert [s["name"] for s in doc["sounds"]] == ["涮火锅"]
    # 与帧序列共用一套 manifest：扫描器直接从安装结果里取到它
    index = action_sound.load_sound_index(target)
    assert index.path_for("涮火锅") == target / "sounds" / "涮火锅.wav"


def test_install_rejects_sound_with_wrong_sha(tmp_path):
    payload = _wav_bytes()
    bad = dict(_sound_entry("涮火锅", payload), sha256="a" * 64)
    zpath = _build(tmp_path, sounds=[bad],
                   extra_files={"sounds/涮火锅.wav": payload})
    target = tmp_path / "target"
    with pytest.raises(pd.DownloadError) as exc:
        pd.install_part(zpath, target)
    assert "音效校验失败" in str(exc.value)
    assert not (target / "sounds" / "涮火锅.wav").exists(), "校验不过不许落地"


def test_install_rejects_sound_path_escape(tmp_path):
    payload = _wav_bytes()
    entry = dict(_sound_entry("坏", payload), file="../evil.wav")
    zpath = _build(tmp_path, sounds=[entry], extra_files={"evil.wav": payload})
    with pytest.raises(pd.DownloadError) as exc:
        pd.install_part(zpath, tmp_path / "target")
    assert "音效" in str(exc.value)


def test_install_rejects_missing_sound_file(tmp_path):
    payload = _wav_bytes()
    zpath = _build(tmp_path, sounds=[_sound_entry("涮火锅", payload)])   # 声明了但没放文件
    with pytest.raises(pd.DownloadError) as exc:
        pd.install_part(zpath, tmp_path / "target")
    assert "音效" in str(exc.value)


def test_zip_whitelist_allows_wav_but_not_other_binaries(tmp_path):
    payload = _wav_bytes()
    good = _build(tmp_path, sounds=[_sound_entry("涮火锅", payload)],
                  extra_files={"sounds/涮火锅.wav": payload}, name="ok.zip")
    pd.install_part(good, tmp_path / "ok")      # 不抛

    evil = _build(tmp_path, sounds=None, extra_files={"sounds/evil.exe": b"MZ"},
                  name="evil.zip")
    with pytest.raises(pd.DownloadError) as exc:
        pd.install_part(evil, tmp_path / "evil")
    assert "不允许的文件类型" in str(exc.value)


def test_reinstall_same_sound_name_different_content_is_refused(tmp_path):
    """发行目录不可变：同名音效换了内容 = 必须抬版本号。"""
    payload = _wav_bytes()
    target = tmp_path / "chars" / "shenshen" / "2.0.0-base-32x24"
    first = _build(tmp_path, sounds=[_sound_entry("涮火锅", payload)],
                   extra_files={"sounds/涮火锅.wav": payload}, name="a.zip")
    pd.install_part(first, target)

    other = payload + b"\x00\x00"
    second = _build(tmp_path, sounds=[_sound_entry("涮火锅", other)],
                    extra_files={"sounds/涮火锅.wav": other}, name="b.zip")
    with pytest.raises(pd.DownloadError) as exc:
        pd.install_part(second, target)
    assert "音效" in str(exc.value)
    assert (target / "sounds" / "涮火锅.wav").read_bytes() == payload, "旧内容不许被换掉"


def test_part_without_sounds_keeps_index_clean(tmp_path):
    """老包（无 sounds 字段）照旧可装，索引里不凭空出现 sounds。"""
    zpath = _build(tmp_path, sounds=None)
    target = tmp_path / "target"
    pd.install_part(zpath, target)
    doc = json.loads((target / "character.json").read_text(encoding="utf-8"))
    assert "sounds" not in doc
    assert len(action_sound.load_sound_index(target)) == 0


# ------------------------------------------------------- 发行侧（打包脚本纯函数）
def _load_builder():
    import importlib.util
    import sys as _sys

    spec = importlib.util.spec_from_file_location(
        "build_character_pack_under_test",
        Path(__file__).resolve().parent.parent / "scripts" / "build_character_pack.py")
    module = importlib.util.module_from_spec(spec)
    _sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_collect_sounds_reads_named_wavs(tmp_path):
    builder = _load_builder()
    char_dir = tmp_path / "shenshen"
    payload = _wav_bytes()
    (char_dir / "sounds").mkdir(parents=True)
    (char_dir / "sounds" / "涮火锅.wav").write_bytes(payload)
    sounds = builder.collect_sounds(char_dir)
    assert sounds == [{"name": "涮火锅", "file": "sounds/涮火锅.wav",
                       "sha256": _sha(payload), "bytes": len(payload)}]


def test_collect_sounds_empty_when_no_material(tmp_path):
    """仓库当前没有官方音效素材：没有 sounds/ 就是空清单，不伪造。"""
    builder = _load_builder()
    assert builder.collect_sounds(tmp_path / "shenshen") == []


def test_collect_sounds_rejects_empty_file(tmp_path):
    builder = _load_builder()
    char_dir = tmp_path / "shenshen"
    (char_dir / "sounds").mkdir(parents=True)
    (char_dir / "sounds" / "空.wav").write_bytes(b"")
    with pytest.raises(SystemExit) as exc:
        builder.collect_sounds(char_dir)
    assert "空" in str(exc.value)


def _char_dir(tmp_path: Path) -> Path:
    """造一个可打包的角色目录骨架（videos/manifest.json 是打包脚本的硬依赖）。"""
    char_dir = tmp_path / "shenshen"
    (char_dir / "videos").mkdir(parents=True, exist_ok=True)
    (char_dir / "videos" / "manifest.json").write_text(
        json.dumps({"display_name": "深深"}, ensure_ascii=False), encoding="utf-8")
    return char_dir


def test_built_part_carries_sounds_end_to_end(tmp_path):
    """打包 → 真装一遍 → 音效在索引里可用（发行侧与安装侧同一契约）。"""
    builder = _load_builder()
    char_dir = _char_dir(tmp_path)
    (char_dir / "sounds").mkdir(parents=True)
    payload = _wav_bytes()
    (char_dir / "sounds" / "涮火锅.wav").write_bytes(payload)
    sounds = builder.collect_sounds(char_dir)

    clips = [_make_clip(char_dir, "待机")]
    clips[0]["src_dir"] = char_dir / clips[0]["dir"]
    zpath = tmp_path / "built.core.zip"
    info = builder.write_part(char_dir, clips, "core", zpath,
                              ident={"id": "shenshen", "name": "深深",
                                     "canvas": [32, 24], "fps": 24.0,
                                     "pipeline": frameseq_provision.UNBLEND_MARK,
                                     "format": "lossless-frame-v1"},
                              sounds=sounds)
    assert info["name"] == "core"

    target = tmp_path / "installed"
    pd.install_part(zpath, target)
    index = action_sound.load_sound_index(target)
    assert index.path_for("涮火锅") == target / "sounds" / "涮火锅.wav"


def test_extra_part_gets_no_sounds(tmp_path):
    """音效只随 core 走：extra-only 安装不该凭空造出"半个角色"的音效。"""
    builder = _load_builder()
    char_dir = _char_dir(tmp_path)
    (char_dir / "sounds").mkdir(parents=True)
    (char_dir / "sounds" / "涮火锅.wav").write_bytes(_wav_bytes())
    sounds = builder.collect_sounds(char_dir)
    clips = [_make_clip(char_dir, "随机段", "random")]
    clips[0]["src_dir"] = char_dir / clips[0]["dir"]
    clips[0]["part"] = "extra1"
    zpath = tmp_path / "built.extra1.zip"
    builder.write_part(char_dir, clips, "extra1", zpath,
                       ident={"id": "shenshen", "name": "深深", "canvas": [32, 24],
                              "fps": 24.0, "pipeline": frameseq_provision.UNBLEND_MARK,
                              "format": "lossless-frame-v1"},
                       sounds=sounds)
    with zipfile.ZipFile(zpath) as zf:
        assert not [n for n in zf.namelist() if n.startswith("sounds/")]
        doc = json.loads(zf.read("part.json"))
        assert "sounds" not in doc
