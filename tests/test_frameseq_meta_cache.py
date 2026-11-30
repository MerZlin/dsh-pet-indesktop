# -*- coding: utf-8 -*-
"""D3.1e 回归：``meta.json`` 进程级缓存（``PET_CLIP_META_CACHE``）。

实机依据（``d31d-tail-fix.md`` §1.2）：``FrameSeqClip.__init__`` 的一次性成本里
**53% 是同步读 meta**（0.172 ms / 0.326 ms，n=40）。8 只同角色宠各有一份库、各自
懒建 clip，同一个 ``meta.json`` 会被解析 8 次，而该文件一经转换器写出就不再变。

本文件的三条验收：
1. **等价**：缓存开/关对同一目录返回**逐位相同**的 ``(fps, frames)``，构造出的 clip
   的 ``frameCount()`` / ``duration()`` / fps 也逐个相同（缺失/损坏照旧退回默认值）；
2. **真省**：同一目录第二次读不再解析（解析函数只调一次）；
3. **会失效**：文件被改写（mtime/size 变）后必须重新解析，绝不返回陈旧值。
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from pet import frameseq_clip
from pet.frameseq_clip import DEFAULT_FPS, FrameSeqClip
from tests.test_frameseq_clip import _make_frames

app = QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _clear_cache():
    frameseq_clip._META_CACHE.clear()
    yield
    frameseq_clip._META_CACHE.clear()


def _meta_dir(tmp_path: Path, *, fps: float = 24.0, frames: int = 5) -> Path:
    d = tmp_path / "clip"
    _make_frames(d, count=frames)
    (d / "meta.json").write_text(
        json.dumps({"fps": fps, "source": "x.webm", "frames": frames,
                    "encoder": frameseq_clip.frame_cache  # 占位，随后覆盖为真实值
                    and __import__("pet.frameseq_provision", fromlist=["x"]).ENCODER_DESC}),
        encoding="utf-8")
    return d


def test_cached_and_uncached_reads_are_identical(tmp_path, monkeypatch):
    """缓存开/关：``(fps, frames)`` 逐位相同，clip 元信息也相同。"""
    d = _meta_dir(tmp_path, fps=24.0, frames=5)
    monkeypatch.setattr(frameseq_clip, "META_CACHE_ENABLED", False)
    plain = frameseq_clip._read_meta(d)
    monkeypatch.setattr(frameseq_clip, "META_CACHE_ENABLED", True)
    cached = frameseq_clip._read_meta(d)
    assert cached == plain == (24.0, 5)

    monkeypatch.setattr(frameseq_clip, "META_CACHE_ENABLED", False)
    clip_plain = FrameSeqClip(d)
    monkeypatch.setattr(frameseq_clip, "META_CACHE_ENABLED", True)
    clip_cached = FrameSeqClip(d)
    try:
        assert clip_cached.frameCount() == clip_plain.frameCount()
        assert clip_cached.duration() == clip_plain.duration()
        assert clip_cached._fps == clip_plain._fps
        assert clip_cached._meta_count == clip_plain._meta_count
    finally:
        clip_plain.close()
        clip_cached.close()


def test_missing_or_broken_meta_falls_back_the_same_way(tmp_path, monkeypatch):
    """缺失/损坏 meta：两条路径都退回 ``(DEFAULT_FPS, None)``（不因缓存而不同）。"""
    d = tmp_path / "clip"
    d.mkdir()
    for enabled in (False, True):
        monkeypatch.setattr(frameseq_clip, "META_CACHE_ENABLED", enabled)
        assert frameseq_clip._read_meta(d) == (DEFAULT_FPS, None)
        (d / "meta.json").write_text("{ not json", encoding="utf-8")
        frameseq_clip._META_CACHE.clear()
        assert frameseq_clip._read_meta(d) == (DEFAULT_FPS, None)
        (d / "meta.json").unlink()


def test_second_read_does_not_parse_again(tmp_path, monkeypatch):
    """同一目录第二次读不再解析（省掉 GUI 线程上的同步文件读）。"""
    d = _meta_dir(tmp_path)
    calls: list[Path] = []
    real = frameseq_clip._parse_meta

    def spy(path):
        calls.append(path)
        return real(path)

    monkeypatch.setattr(frameseq_clip, "_parse_meta", spy)
    monkeypatch.setattr(frameseq_clip, "META_CACHE_ENABLED", True)
    first = frameseq_clip._read_meta(d)
    second = frameseq_clip._read_meta(d)
    assert first == second
    assert len(calls) == 1


def test_cache_invalidates_when_meta_is_rewritten(tmp_path, monkeypatch):
    """文件被改写（mtime/size 变）→ 必须重新解析，绝不返回陈旧帧数。"""
    d = _meta_dir(tmp_path, frames=5)
    monkeypatch.setattr(frameseq_clip, "META_CACHE_ENABLED", True)
    assert frameseq_clip._read_meta(d) == (24.0, 5)

    _make_frames(d, count=7)          # 重写素材与 meta（帧数变化 + mtime 前进）
    (d / "meta.json").write_text(
        json.dumps({"fps": 12.0, "source": "x.webm", "frames": 7,
                    "encoder": __import__(
                        "pet.frameseq_provision", fromlist=["x"]).ENCODER_DESC}),
        encoding="utf-8")
    assert frameseq_clip._read_meta(d) == (12.0, 7)


def test_cache_is_bounded(tmp_path, monkeypatch):
    """条目上限：塞满就整表清空，绝不无界增长。"""
    monkeypatch.setattr(frameseq_clip, "META_CACHE_ENABLED", True)
    monkeypatch.setattr(frameseq_clip, "META_CACHE_MAX", 4)
    for i in range(10):
        d = tmp_path / f"c{i}"
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"fps": 24.0, "frames": i + 1}),
                                     encoding="utf-8")
        assert frameseq_clip._read_meta(d) == (24.0, i + 1)
        assert len(frameseq_clip._META_CACHE) <= 4


def test_cache_invalidates_when_a_new_file_carries_the_old_stamp(tmp_path, monkeypatch):
    """同戳替换（新文件 + 还原 mtime + 同字节数）也必须失效，不能读陈旧帧数。

    ``(mtime_ns, size)`` 只够挡住"就地改写"（改写必然推进 mtime）。产品里 meta.json
    的另一条落盘路径是**换文件**：转换器写进临时世代目录再整目录 ``os.rename``，
    角色包安装走 ``zipfile.extractall``——后者把文件时间戳设成 **zip 条目里的
    2 秒戳**，不是"此刻"。于是"内容变、size 相同、mtime 相同"在解包路径上不是
    想象中的不可达：mtime 由包内条目决定，size 由字段长度决定（``encoder`` 档位串、
    ``source_sha256`` 都是定长）。

    本用例把那条路径的最小形状摆出来：新的 meta.json 用**新文件**顶旧戳落位
    （``os.replace``，与安装/原子替换同形），内容变、字节数不变、mtime 被还原。
    判据必须能发现"这是另一个文件"。
    """
    d = _meta_dir(tmp_path, fps=24.0, frames=5)
    meta = d / "meta.json"
    monkeypatch.setattr(frameseq_clip, "META_CACHE_ENABLED", True)
    assert frameseq_clip._read_meta(d) == (24.0, 5)

    before = meta.stat()
    old_text = meta.read_bytes()
    new_text = old_text.replace(b'"frames": 5', b'"frames": 6')
    assert len(new_text) == len(old_text), "同戳替换的前提：字节数不变"
    staging = d / "meta.json.from-pack"
    staging.write_bytes(new_text)
    os.utime(staging, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(staging, meta)                     # 新文件顶着旧戳落位
    after = meta.stat()
    assert (after.st_mtime_ns, after.st_size) == (
        before.st_mtime_ns, before.st_size), "前提：mtime 与 size 必须逐位相同"

    assert frameseq_clip._read_meta(d) == (24.0, 6), (
        "同一个 (mtime_ns, size) 换了一个文件，缓存必须失效——否则帧数会一直读旧值")
