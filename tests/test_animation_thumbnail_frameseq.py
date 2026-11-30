# -*- coding: utf-8 -*-
"""issue #403：素材包角色（无源视频、只有帧序列）的动画菜单缩略图。

现象（v4.4.0 安装版，shenshen 2.0.0 素材包，106 段、无任何 webm 源）：
右键 → 播放动画，每个动作左侧只有一个 loading 空心圆，永不变成代表帧；
动作本身能播，换内置 webm 角色则正常。

根因两层，都在缩略图入口上：
1. ``MovieLibrary.clip_path()`` 只取**源文件**路径。无源素材包的 ``_paths`` 是
   空的（``_load_all`` 明确跳过索引内的 clip），于是它恒返回 ``None`` ——
   缩略图解码拿不到任何素材位置；
2. ``animation_thumbnail`` 只认 ``.gif`` / ``.webm``，没有帧序列目录分支，
   即使把帧序列目录传进来也解不出图。

断言按菜单 worker 的真实调用顺序走（``pet/sprite_menu_facade.py::animation_icon_image``
与 ``pet/window.py::animation_icon_image`` 都是 ``clip_path()`` →
``decode_representative_frame()``），不 mock 解码器。

同时钉住三条不许回退的相邻行为：
- 有源文件的角色仍从**源文件**取图（内置 webm / GIF 素材路径逐位不变）；
- 帧序列取的是**代表帧**（``REPRESENTATIVE_FRACTION`` 那一帧），不是首帧；
- 解码失败**不得**留下永久失败缓存（issue 证据里磁盘缓存 3 天 0 新增）。
"""
from __future__ import annotations

import base64
import json
import os
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet import animation_thumbnail as thumbnail
from pet import character_pack as cp
from pet import frameseq_provision
from pet import pack_download
from pet.library import MovieLibrary

app = QApplication.instance() or QApplication([])

FRAME_COUNT = 6
#: 逐帧只差红通道：帧号可由像素颜色反推（webp 有损，取最接近的那个）。
FRAME_REDS = [i * 30 for i in range(FRAME_COUNT)]
#: 1×1 透明 GIF（真实解码路径，不走 mock）
TINY_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


@pytest.fixture(autouse=True)
def _isolated_thumbnail_cache(monkeypatch, tmp_path):
    """缩略图缓存目录/内存表按测试隔离（别写用户 %TEMP%，也别跨用例串帧）。"""
    monkeypatch.setattr(thumbnail, "_DISK_CACHE_DIR", tmp_path / "thumbs")
    thumbnail._image_cache.clear()
    thumbnail._inflight.clear()
    yield
    thumbnail._image_cache.clear()
    thumbnail._inflight.clear()


# --------------------------------------------------------------------- 素材构造
def _make_frames(dir_path: Path, *, count: int = FRAME_COUNT,
                 size: tuple[int, int] = (32, 24)) -> None:
    """写一段帧序列（``f_%04d.webp`` + ``meta.json``），帧数/身份与索引一致。

    编码用 Qt 的默认 webp 档（有损 VP8）：本机 PySide6 6.11 的 webp **写入器**在
    quality=100 时产出 VP8L 无损文件，而同一个 Qt 的解码器读不了它（生产素材由
    ffmpeg/libwebp 写 VP8L，可正常读）。缩略图回归要的是"真解码出像素"，所以
    这里写本环境确实能读回来的那一档。
    """
    dir_path.mkdir(parents=True, exist_ok=True)
    w, h = size
    for i in range(count):
        image = QImage(w, h, QImage.Format.Format_ARGB32)
        image.fill((0xFF << 24) | (FRAME_REDS[i] << 16))
        assert image.save(str(dir_path / f"f_{i + 1:04d}.webp"), "webp")
    (dir_path / "meta.json").write_text(
        json.dumps({"fps": 24.0, "frames": count,
                    "encoder": frameseq_provision.ENCODER_DESC,
                    "content_sha": pack_download.frame_digest(dir_path)}),
        encoding="utf-8")


def _sourceless_pack(root: Path) -> Path:
    """``<char>/character.json`` + ``<char>/anim/idle/待机/``，**没有任何 webm/gif**。"""
    clip_dir = root / "anim" / "idle" / "待机"
    _make_frames(clip_dir)
    index = {
        "schema": 1, "id": "shenshen", "name": "深深",
        "canvas": [640, 360], "fps": 24.0,
        "pipeline": "unblend-white-v6", "format": "lossless-frame-v1",
        "parts": ["core", "extra"],
        "clips": [{
            "name": "待机", "category": "idle", "dir": "anim/idle/待机",
            "frames": FRAME_COUNT, "key_every": 12, "part": "core",
            "content_sha": pack_download.frame_digest(clip_dir), "bytes": 100,
        }],
    }
    (root / cp.INDEX_NAME).write_text(
        json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return root


def _library(asset_dir: Path, character_id: str = "shenshen") -> MovieLibrary:
    return MovieLibrary(character_id=character_id, asset_dir=asset_dir,
                        prewarm_enabled=False)


def _close_all(lib: MovieLibrary) -> None:
    for movie in lib.movies().values():
        for name in ("close", "cleanup", "stop"):
            fn = getattr(movie, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                break


def _frame_of(image: QImage) -> int:
    """图像中心像素 → 帧号（逐帧只差红通道，取最接近者）。"""
    assert not image.isNull(), "缩略图为空"
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    red = color.red()
    return min(range(len(FRAME_REDS)), key=lambda i: abs(FRAME_REDS[i] - red))


def _representative_path() -> Path:
    return Path("assets") / "characters" / "shenshen" / "videos"


# ------------------------------------------------------------------- #403 本体
def test_sourceless_pack_clip_path_points_at_frame_sequence(tmp_path):
    """无源素材包：缩略图入口必须拿到帧序列目录，而不是 None。

    旧实现 ``clip_path()`` 恒返回 None（``_paths`` 为空），菜单 worker 直接拿到
    空 QImage → 占位 loading 圆点永不替换。
    """
    library = _library(_sourceless_pack(tmp_path / "chars" / "shenshen") / "videos")
    try:
        assert library.media_type == "frameseq"
        assert library._paths == {}, "前提：无源包没有任何源文件"
        source = library.clip_path("待机")
        assert source is not None, "无源包的 clip 必须给缩略图入口一个素材位置"
        assert Path(source).is_dir(), "帧序列的素材位置就是那个帧目录"
        assert Path(source) == library._frameseq_dirs["待机"]
    finally:
        _close_all(library)


def test_menu_thumbnail_decodes_representative_frame_from_frame_sequence(tmp_path):
    """菜单 worker 的两步调用（clip_path → decode）必须产出代表帧缩略图。

    代表帧口径与既有策略一致（``REPRESENTATIVE_FRACTION`` 处的帧），不是首帧：
    帧序列开场几帧往往几乎同形，首帧在 18px 图标里认不出动作。
    """
    library = _library(_sourceless_pack(tmp_path / "chars" / "shenshen") / "videos")
    try:
        source = library.clip_path("待机")
        assert source is not None, "无源包的 clip 必须给缩略图入口一个素材位置（#403）"
        image = thumbnail.decode_representative_frame(source)
        assert not image.isNull(), "素材包角色的缩略图不得是空图（= 空心 loading 圆）"
        assert max(image.width(), image.height()) <= thumbnail._THUMBNAIL_MAX_SIDE
        expected = thumbnail.representative_frame_index(FRAME_COUNT)
        assert expected == 3, "前提：这一段的代表帧不是第 0 帧"
        assert _frame_of(image) == expected
    finally:
        _close_all(library)


def test_frame_sequence_decode_failure_leaves_no_permanent_cache(tmp_path):
    """解码失败不得写成永久失败（issue 证据：磁盘缓存 3 天 0 新增，重装后仍空）。

    会话卡在「解码一次性失败 → 从此永远不重试」正是 issue 的观感：用户重启、
    反复开菜单都没用。这里先让帧文件坏掉拿到空图，再修好，**不清任何缓存**地
    第二次调用必须出图。
    """
    root = _sourceless_pack(tmp_path / "chars" / "shenshen")
    library = _library(root / "videos")
    try:
        clip_dir = library._frameseq_dirs["待机"]
        frames = sorted(clip_dir.glob("f_*.webp"))
        originals = {path: path.read_bytes() for path in frames}
        for path in frames:
            path.write_bytes(b"not a webp frame")

        assert thumbnail.decode_representative_frame(clip_dir).isNull()
        assert list((tmp_path / "thumbs").glob("*.png")) == [], "失败不落盘"

        for path, payload in originals.items():
            path.write_bytes(payload)
        repaired = thumbnail.decode_representative_frame(clip_dir)
        assert not repaired.isNull(), "修好素材后必须重试成功（无永久失败缓存）"
        assert _frame_of(repaired) == thumbnail.representative_frame_index(FRAME_COUNT)
    finally:
        _close_all(library)


# ------------------------------------------------------- 相邻路径不许回退
def test_webm_source_still_thumbnails_from_the_video_file(tmp_path):
    """内置 webm 角色：素材位置仍是 .webm 文件，缩略图仍从视频取帧。"""
    pytest.importorskip("imageio_ffmpeg")
    shipped = sorted(_representative_path().glob("random/*.webm"))
    if not shipped:  # pragma: no cover - 素材树缺失的环境
        pytest.skip("内置素材树不含 webm")
    source_video = shipped[0]
    assets = tmp_path / "char" / "videos"
    clip_dir = assets / "random"
    clip_dir.mkdir(parents=True)
    (clip_dir / "动作.webm").write_bytes(source_video.read_bytes())
    library = _library(assets, character_id="webm-char")
    try:
        source = library.clip_path("动作")
        assert Path(source).is_file(), "有源文件时素材位置必须还是源文件"
        assert Path(source).suffix.lower() == ".webm"
        assert not thumbnail.decode_representative_frame(source).isNull()
    finally:
        _close_all(library)


def test_gif_source_still_thumbnails_from_the_gif_file(tmp_path):
    """GIF 路线：代表帧仍从 .gif 取（帧序列分支不得截走它）。"""
    assets = tmp_path / "char" / "videos"
    assets.mkdir(parents=True)
    (assets / "动作.gif").write_bytes(TINY_GIF)
    library = _library(assets, character_id="gif-char")
    try:
        assert library.media_type == "gif"
        source = library.clip_path("动作")
        assert Path(source).suffix.lower() == ".gif"
        assert not thumbnail.decode_representative_frame(source).isNull()
    finally:
        _close_all(library)


def test_packaged_layout_resolves_without_working_directory(tmp_path, monkeypatch):
    """打包后的目录布局（exe 旁边的 ``_internal/characters/<id>/<ver>``）。

    PyInstaller 版本里素材根不再是仓库内的路径，也没有 ``cwd`` 关系：
    素材位置必须完全由库自己解析出来，缩略图才可能出图。
    """
    root = _sourceless_pack(
        tmp_path / "_internal" / "characters" / "shenshen" / "2.0.0-base-640x360")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    library = _library(root / "videos")
    try:
        source = library.clip_path("待机")
        assert source is not None and Path(source).is_absolute()
        assert not thumbnail.decode_representative_frame(source).isNull()
    finally:
        _close_all(library)


def test_non_file_path_degrades_to_empty_image_without_raising(tmp_path):
    """非文件路径（打成包后缺失的素材）只能降级为空图，不许抛、也不许记成永久失败。"""
    missing_dir = tmp_path / "gone"
    missing = missing_dir / "待机.webm"
    assert thumbnail.decode_representative_frame(str(missing)).isNull()
    assert thumbnail.decode_representative_frame(missing).isNull()
    assert list((tmp_path / "thumbs").glob("*.png")) == []

    missing_dir.mkdir(parents=True)
    (missing_dir / "待机.gif").write_bytes(TINY_GIF)
    assert not thumbnail.decode_representative_frame(
        missing_dir / "待机.gif").isNull()


def test_real_pack_material_frame_sequence_decodes():
    """真实生产素材（ffmpeg/libwebp 写的 VP8L 无损帧）同样要能出图。

    仓库自带的 shenshen 帧序列就是生产档产物；素材树不在的环境跳过。
    这条钉住"合成素材能读、真素材读不出"这类只在某一侧通过的分叉。
    """
    shipped = sorted(
        (Path(__file__).resolve().parents[1]
         / "assets" / "characters" / "shenshen" / "frameseq").rglob("f_0001.webp"))
    if not shipped:
        pytest.skip("仓库不含帧序列素材")
    image = thumbnail.decode_representative_frame(shipped[0].parent)
    assert not image.isNull()
    assert max(image.width(), image.height()) <= thumbnail._THUMBNAIL_MAX_SIDE


# ------------------------------------------------------------ 菜单面端到端
class _MenuPet:
    """动画菜单建造器的最小 pet 面 + **真实**缩略图加载（库 → 解码器，不 mock）。"""

    def __init__(self, library: MovieLibrary) -> None:
        self.library = library
        self.threads: list[str] = []
        self.cfg = {"anim_menu_stay_open": False}
        self.idles = ["待机"]
        self.turns: list[str] = []
        self.moves: list[str] = []
        self.clicks: list[str] = []
        self.acts: list[str] = []

    def switch_clip(self, name: str) -> None:  # pragma: no cover - 本用例不点动作
        raise AssertionError(f"不应触发播放: {name}")

    def trigger_move(self, name: str) -> bool:  # pragma: no cover - 同上
        raise AssertionError(f"不应触发移动: {name}")

    def animation_icon_cached_image(self, name: str) -> QImage:
        return QImage()

    def animation_icon_image(self, name: str) -> QImage:
        # 与 pet/sprite_menu_facade.py::animation_icon_image 同序的两步
        self.threads.append(threading.current_thread().name)
        source = self.library.clip_path(name)
        return (thumbnail.decode_representative_frame(source)
                if source is not None else QImage())


def test_animation_menu_replaces_loading_glyph_for_pack_character(tmp_path):
    """issue #403 的用户可见结论：菜单里的 loading 空心圆必须被代表帧替换。

    走真实菜单建造器（``build_animation_categories(..., leaf_role_icons=True)``，
    与 ``context_menus/registry.py`` 同参数）+ 真实 QThreadPool worker，不 mock
    建造器与解码器；顺带钉住"解码不在 GUI 线程上跑"（菜单弹出不许被解码拖住）。
    """
    import time

    from PySide6.QtWidgets import QMenu

    from pet.context_menus.shared import build_animation_categories

    library = _library(_sourceless_pack(tmp_path / "chars" / "shenshen") / "videos")
    menu = QMenu()
    try:
        pet = _MenuPet(library)
        build_animation_categories(menu, pet, icons=True, leaf_role_icons=True)
        submenu = next(action.menu() for action in menu.actions()
                       if action.text() == "待机")
        submenu.aboutToShow.emit()          # 用户展开这一族：占位图标 + 起解码
        action = submenu.actions()[0]
        loading_key = action.icon().cacheKey()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and action.icon().cacheKey() == loading_key:
            app.processEvents()
            time.sleep(0.01)
        assert action.icon().cacheKey() != loading_key, \
            "素材包角色的动作图标仍停在 loading 空心圆（issue #403）"
        assert pet.threads, "缩略图必须经 animation_icon_image 解码"
        assert pet.threads[0] != threading.main_thread().name, \
            "解码必须在后台线程（菜单弹出不得同步解码）"
    finally:
        _close_all(library)
        menu.deleteLater()
        app.processEvents()
