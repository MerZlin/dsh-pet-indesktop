# -*- coding: utf-8 -*-
"""动画菜单叶子的缩略图兜底（issue #403「期望」的第二条）。

背景：``.scratch/45-release/fragments/fix-403.md`` 修好的是「素材包角色（只有帧
序列、没有源视频）的叶子拿不到代表帧」，出图来源已闭合。但那里留了一条尾巴：
**没有可用缩略图来源的叶子会退化成 loading 空心圆**，而且不是暂时的 —— 同一个
菜单里真实代表帧与"永远转不完的空心圆"混排，用户会以为还没加载完。

本文件钉两件事：

1. 叶子出不了图（``clip_path()`` 为 None / 解码空图 / loader 抛异常）时，统一换
   成**一枚"无预览"图标**：角色头像优先（issue 原文点名的退化形态，与代表帧同属
   "图片"，一列看过去不会照片/单色描边两种风格混排），头像取不到才退到动画分类
   自己的默认字形（``play``）。loading 空心圆从此只表示"真的在解码"。
2. 索引里声明了但**未被采纳**的段根本不会变成菜单叶子，也就不会产生缩略图请求
   ——#403 第二条期望在本产品里**不适用**。这里把它写成可执行的证据，而不是靠
   注释声称。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu

from pet import catalog, character_pack as cp, frameseq_provision
from pet.context_menus.icons import pet_avatar_menu_icon, vector_menu_icon
from pet.context_menus.shared import _populate_animation_category, release_menu_tree
from pet.library import MovieLibrary

app = QApplication.instance() or QApplication([])

# 宽预算：CI 慢 runner 是新开机的，解码线程调度可能明显慢于本地
# （AGENTS.md §CI cost discipline：事件同步 + 宽预算，不用固定 sleep 猜时序）。
_BUDGET_S = 30.0
_ICON_SIZE = 16


def _wait_until(predicate, *, timeout: float = _BUDGET_S) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        app.processEvents()
        result = predicate()
        if result or time.monotonic() >= deadline:
            return bool(result)
        time.sleep(0.01)


def _glyph(menu: QMenu, name: str) -> QImage:
    """菜单同款矢量字形的位图（与 QAction 上那枚逐像素可比）。"""
    return _image_of(vector_menu_icon(menu, name))


def _image_of(icon: QIcon) -> QImage:
    return icon.pixmap(_ICON_SIZE, _ICON_SIZE).toImage()


def _reopen(submenu: QMenu) -> None:
    """模拟"用户再展开一次"：aboutToShow 是图标刷新的唯一入口。"""
    submenu.aboutToShow.emit()
    app.processEvents()


class _QMenuVisible(QMenu):
    """``isVisible`` 可控的子菜单：钉住"可见时不 setIcon"的几何规矩。"""

    forced_visible = False

    def isVisible(self) -> bool:  # noqa: N802 - Qt 方法名
        return self.forced_visible


class _NoSourcePet:
    """素材面替身：clip 在册，但没有任何可用的缩略图来源。

    与生产同形：``sprite_menu_facade.animation_icon_image`` / ``window.py`` 在
    ``clip_path()`` 返回 None（或解码出空图）时**就是**返回空 QImage。
    """

    def __init__(self) -> None:
        self.calls: list[str] = []

    def animation_icon_cached_image(self, _name: str) -> QImage:
        return QImage()

    def animation_icon_image(self, name: str) -> QImage:
        self.calls.append(name)
        return QImage()


class _AvatarPet(_NoSourcePet):
    """素材面替身 + 可用的角色头像（真实宿主都有 ``icon_pixmap``）。"""

    def __init__(self) -> None:
        super().__init__()
        self.avatar_calls = 0

    def icon_pixmap(self, _size: int = 64):
        self.avatar_calls += 1
        pixmap = QPixmap(32, 32)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.fillRect(8, 8, 16, 16, Qt.GlobalColor.darkMagenta)
        painter.end()
        return pixmap


class _BrokenAvatarPet(_NoSourcePet):
    """头像通道坏掉（宿主替身给了个不可用的东西）：兜底必须降级，不许抛。"""

    def icon_pixmap(self, _size: int = 64):
        raise RuntimeError("avatar unavailable")


class _RaisingPet(_NoSourcePet):
    """素材面替身：解码直接抛（库已销毁 / 素材读到一半被换掉）。"""

    def animation_icon_image(self, name: str) -> QImage:
        self.calls.append(name)
        raise RuntimeError("MovieLibrary already deleted")


class _FramePet(_NoSourcePet):
    """素材面替身：解码成功，出一张可辨认的"代表帧"。"""

    def animation_icon_image(self, name: str) -> QImage:
        self.calls.append(name)
        image = QImage(8, 8, QImage.Format.Format_ARGB32)
        image.fill(0xFF3366FF)
        return image


class _GatePet(_NoSourcePet):
    """素材面替身：解码卡在事件上，用来观察"在途"时的占位图标。"""

    def __init__(self, gate: threading.Event) -> None:
        super().__init__()
        self.gate = gate

    def animation_icon_image(self, name: str) -> QImage:
        self.calls.append(name)
        self.gate.wait(_BUDGET_S)
        return QImage()


def _menu(tmp_path: Path) -> QMenu:
    menu = QMenu()
    menu.setObjectName(f"thumbnail-fallback-{tmp_path.name}")
    return menu


def _actions_by_name(submenu: QMenu) -> dict[str, object]:
    return {action.text(): action for action in submenu.actions()}


# ---------------------------------------------------------------- 1. 兜底呈现
def test_leaf_without_thumbnail_source_shows_the_category_fallback(tmp_path):
    """没有可用来源的叶子必须换成分类默认图标，不许停在 loading 空心圆。

    红：今天 ``_AnimationIconApplier.on_ready`` 只在 ``result`` 非空时 setIcon，
    空图/失败一律什么都不写 ⇒ 叶子永远停在 18px 空心圆，与旁边真实代表帧混排。
    """
    names = ["空来源动作1", "空来源动作2", "空来源动作3"]
    pet = _NoSourcePet()
    menu = _menu(tmp_path)
    submenu = menu.addMenu("随机动作")
    try:
        _populate_animation_category(
            submenu, pet, names, lambda _name: None, True, False)
        assert _wait_until(lambda: len(pet.calls) == len(names)), pet.calls
        assert _wait_until(lambda: not submenu._animation_icon_workers)
        _reopen(submenu)

        fallback = _glyph(submenu, "play")
        loading = _glyph(submenu, "loading")
        actions = _actions_by_name(submenu)
        assert set(actions) == set(names), list(actions)
        for name in names:
            image = _image_of(actions[name].icon())
            assert image != loading, (
                f"{name} 仍停在 loading 空心圆（issue #403 第二条期望）")
            assert image == fallback, (
                f"{name} 必须与动画分类同一枚分类默认图标（play 字形）")
    finally:
        release_menu_tree(menu)


def test_decode_exception_lands_on_the_same_fallback(tmp_path):
    """抛异常与"解出空图"必须落到**同一个**呈现（一致，不按失败形态分叉）。"""
    names = ["坏动作", "好一点的动作"]
    pet = _RaisingPet()
    menu = _menu(tmp_path)
    submenu = menu.addMenu("随机动作")
    try:
        _populate_animation_category(
            submenu, pet, names, lambda _name: None, True, False)
        assert _wait_until(lambda: len(pet.calls) == len(names)), pet.calls
        assert _wait_until(lambda: not submenu._animation_icon_workers)
        _reopen(submenu)

        fallback = _glyph(submenu, "play")
        actions = _actions_by_name(submenu)
        for name in names:
            assert _image_of(actions[name].icon()) == fallback, name
    finally:
        release_menu_tree(menu)


def test_visible_menu_defers_the_fallback_icon(tmp_path):
    """菜单可见时**不** setIcon（几何规矩），收起后下一次展开才换图标。

    ``setIcon`` 会使 QMenu 的动作几何失效；在可见、可滚动的菜单上反复调用会
    弄坏滚动布局并吃掉 hover 事件（``_AnimationIconApplier.on_ready`` 的同一条
    注释）。兜底图标必须守同一条规矩，而不是"失败就立刻写"。
    """
    names = ["空来源动作1", "空来源动作2"]
    pet = _NoSourcePet()
    menu = _menu(tmp_path)
    submenu = _QMenuVisible("随机动作", menu)
    menu.addMenu(submenu)
    loading = _glyph(submenu, "loading")
    fallback = _glyph(submenu, "play")
    try:
        submenu.forced_visible = True
        _populate_animation_category(
            submenu, pet, names, lambda _name: None, True, False)
        assert _wait_until(lambda: len(pet.calls) == len(names)), pet.calls
        assert _wait_until(lambda: not submenu._animation_icon_workers)
        _reopen(submenu)

        actions = _actions_by_name(submenu)
        for name in names:
            assert _image_of(actions[name].icon()) == loading, (
                f"{name} 可见时被写了图标（会在可见菜单上反复 setIcon）")

        submenu.forced_visible = False
        _reopen(submenu)
        for name in names:
            assert _image_of(actions[name].icon()) == fallback, (
                f"{name} 收起后必须落到兜底图标")
    finally:
        release_menu_tree(menu)


def test_no_preview_leaf_uses_the_pet_avatar_when_available(tmp_path):
    """有角色头像时兜底用头像（issue #403 原文点名的退化形态）。

    头像与代表帧同属"图片"，一列看过去不会照片/单色描边两种风格混排；整族只渲染
    一次，95 项全失败也只算一张。
    """
    names = ["空来源动作1", "空来源动作2", "空来源动作3"]
    pet = _AvatarPet()
    menu = _menu(tmp_path)
    submenu = menu.addMenu("随机动作")
    try:
        _populate_animation_category(
            submenu, pet, names, lambda _name: None, True, False)
        assert _wait_until(lambda: len(pet.calls) == len(names)), pet.calls
        assert _wait_until(lambda: not submenu._animation_icon_workers)
        _reopen(submenu)
        assert pet.avatar_calls == 1, (
            f"整族只该渲染一次头像（95 项全失败也只算一张），实际 {pet.avatar_calls} 次")

        avatar = _image_of(pet_avatar_menu_icon(submenu, pet))
        loading = _glyph(submenu, "loading")
        actions = _actions_by_name(submenu)
        for name in names:
            image = _image_of(actions[name].icon())
            assert image != loading, f"{name} 仍停在 loading 空心圆"
            assert image == avatar, f"{name} 的兜底必须是角色头像"
    finally:
        release_menu_tree(menu)


def test_broken_avatar_channel_degrades_to_the_category_glyph(tmp_path):
    """头像取不到时降级为分类默认字形，不许抛、也不许留 loading 圆。"""
    names = ["空来源动作1"]
    pet = _BrokenAvatarPet()
    menu = _menu(tmp_path)
    submenu = menu.addMenu("随机动作")
    try:
        _populate_animation_category(
            submenu, pet, names, lambda _name: None, True, False)
        assert _wait_until(lambda: len(pet.calls) == len(names)), pet.calls
        assert _wait_until(lambda: not submenu._animation_icon_workers)
        _reopen(submenu)
        action = _actions_by_name(submenu)[names[0]]
        assert _image_of(action.icon()) == _glyph(submenu, "play")
    finally:
        release_menu_tree(menu)


# ---------------------------------------------------------------- 2. 对照臂
def test_pending_leaf_keeps_the_loading_glyph_until_it_resolves(tmp_path):
    """在途 ≠ 无来源：解码没回来之前仍要显示 loading（本次不许把它一起改掉）。"""
    names = ["慢动作"]
    gate = threading.Event()
    pet = _GatePet(gate)
    menu = _menu(tmp_path)
    submenu = menu.addMenu("随机动作")
    try:
        _populate_animation_category(
            submenu, pet, names, lambda _name: None, True, False)
        assert _wait_until(lambda: pet.calls == names), pet.calls
        loading = _glyph(submenu, "loading")
        fallback = _glyph(submenu, "play")
        action = _actions_by_name(submenu)[names[0]]
        assert _image_of(action.icon()) == loading, "在途的叶子必须还是 loading"
        assert _image_of(action.icon()) != fallback

        gate.set()
        assert _wait_until(lambda: not submenu._animation_icon_workers)
    finally:
        gate.set()
        release_menu_tree(menu)


def test_decoded_frame_still_wins_over_the_fallback(tmp_path):
    """能出图的叶子照旧显示真实代表帧（兜底不许盖掉正常路径）。"""
    names = ["有图动作1", "有图动作2"]
    pet = _FramePet()
    menu = _menu(tmp_path)
    submenu = menu.addMenu("随机动作")
    try:
        _populate_animation_category(
            submenu, pet, names, lambda _name: None, True, False)
        assert _wait_until(lambda: len(pet.calls) == len(names)), pet.calls
        assert _wait_until(lambda: not submenu._animation_icon_workers)
        _reopen(submenu)

        fallback = _glyph(submenu, "play")
        loading = _glyph(submenu, "loading")
        actions = _actions_by_name(submenu)
        for name in names:
            image = _image_of(actions[name].icon())
            assert image != fallback, f"{name} 的真实代表帧被兜底图标盖掉了"
            assert image != loading
            # 缩放后的代表帧不等于空的参考位图（证明图标真的换了）
            assert not image.isNull()
    finally:
        release_menu_tree(menu)


# ---------------------------------------------------------------- 3. 「不适用」的证据
_SHA_MARK = "c" * 64


def _make_frames(dir_path: Path, count: int = 4, size: tuple[int, int] = (32, 24)) -> None:
    """写一批帧 + meta.json（Qt 默认档；``quality=100`` 在本机是解不出来的 VP8L）。"""
    dir_path.mkdir(parents=True, exist_ok=True)
    width, height = size
    for index in range(count):
        image = QImage(width, height, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        image.setPixel(0, 0, (0xFF << 24) | ((index * 40) << 8) | 0x33)
        assert image.save(str(dir_path / f"f_{index + 1:04d}.webp"), "webp")
    from pet import pack_download as _pd
    (dir_path / "meta.json").write_text(
        json.dumps({"fps": 24.0, "frames": count,
                    "encoder": frameseq_provision.ENCODER_DESC,
                    "content_sha": _pd.frame_digest(dir_path)}),
        encoding="utf-8")


def _pack_with_one_unadopted_clip(tmp_path: Path) -> Path:
    """无源角色包：``待机`` 可采纳，``未采纳动作`` 索引声明的摘要与磁盘不符。"""
    from pet import pack_download as _pd

    root = tmp_path / "chars" / "shenshen"
    adopted_dir = root / "anim" / "idle" / "待机"
    rejected_dir = root / "anim" / "random" / "未采纳动作"
    _make_frames(adopted_dir)
    _make_frames(rejected_dir)
    index = {
        "schema": 1, "id": "shenshen", "name": "深深",
        "canvas": [640, 360], "fps": 24.0,
        "pipeline": "unblend-white-v6", "format": "lossless-frame-v1",
        "parts": ["core", "extra"],
        "clips": [
            {
                "name": "待机", "category": "idle", "dir": "anim/idle/待机",
                "frames": 4, "key_every": 12, "part": "core",
                "content_sha": _pd.frame_digest(adopted_dir), "bytes": 100,
            },
            {
                # 素材齐、目录在，但索引声明的内容摘要不是这批帧 —— 采纳闸门拒收
                "name": "未采纳动作", "category": "random",
                "dir": "anim/random/未采纳动作",
                "frames": 4, "key_every": 12, "part": "extra",
                "content_sha": _SHA_MARK, "bytes": 100,
            },
        ],
    }
    (root / cp.INDEX_NAME).write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return root


def _close_library(lib: MovieLibrary) -> None:
    for clip in lib.movies().values():
        for name in ("close", "cleanup", "stop"):
            fn = getattr(clip, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                break


def test_unadopted_clip_never_becomes_a_menu_leaf(tmp_path):
    """#403 第二条期望（未被采纳的段退化成头像）在本产品里**不适用**的代码证据。

    链路：索引声明 → ``_apply_pack_index`` 铺 ``folder_files`` → ``names()`` 只报
    「声明了 **且** 素材可用」→ ``_prune_to_playable`` 把不可播的段从分类里剔掉 →
    ``catalog.build_categories``（``sprite_behavior._categories`` 与 ``window.py``
    的同一入口）拿到的就是可播集合 ⇒ 该段**没有菜单叶子**，也就没有缩略图请求。
    """
    root = _pack_with_one_unadopted_clip(tmp_path)
    lib = MovieLibrary(character_id="shenshen", asset_dir=root / "videos",
                       prewarm_enabled=False)
    try:
        # 索引层面确实声明了这一段（不是"根本没这一段"）
        declared = [clip.name for clip in lib._pack_index.clips]
        assert declared == ["待机", "未采纳动作"], declared
        # 采纳闸门拒了它：既没有源文件，也没有采纳的帧序列目录
        assert "未采纳动作" not in lib._frameseq_dirs
        assert "未采纳动作" not in lib._paths
        assert lib.clip_path("未采纳动作") is None, "未被采纳的段不许给出缩略图来源"
        # 可播口径与分类池都不含它
        assert lib.names() == ["待机"], lib.names()
        assert "未采纳动作" not in [
            name for names in lib.folder_files.values() for name in names
        ], lib.folder_files

        cats = catalog.build_categories(
            lib.names(), getattr(lib, "manifest", None),
            getattr(lib, "folder_map", None), getattr(lib, "folder_files", None))
        leaves = [
            name
            for key in ("idles", "turns", "moves", "clicks", "acts")
            for name in cats[key]
        ]
        assert "待机" in leaves, leaves
        assert "未采纳动作" not in leaves, (
            f"未被采纳的段进了动作池（会变成菜单叶子并留下永久的无预览图标）：{leaves}")

        # 菜单端到端：叶子集合 = 动作池，未采纳的段连缩略图请求都不会发出
        requested: list[str] = []

        class _MenuPet:
            idles = list(cats["idles"])
            turns = list(cats["turns"])
            moves = list(cats["moves"])
            clicks = list(cats["clicks"])
            acts = list(cats["acts"])

            def animation_icon_cached_image(self, _name: str) -> QImage:
                return QImage()

            def animation_icon_image(self, name: str) -> QImage:
                requested.append(name)
                return QImage()

            def switch_clip(self, _name: str) -> None:
                return None

            def trigger_move(self, _name: str) -> None:
                return None

        menu = QMenu()
        try:
            _populate_animation_category(
                menu, _MenuPet(), list(cats["acts"]), lambda _name: None, True, False)
            assert _wait_until(
                lambda: len(requested) == len(cats["acts"])), requested
            assert "未采纳动作" not in requested, requested
            texts = [action.text() for action in menu.actions()]
            assert "未采纳动作" not in texts, texts
        finally:
            release_menu_tree(menu)
    finally:
        _close_library(lib)


def test_adopted_sourceless_clip_is_the_only_thing_that_asks_for_a_thumbnail(tmp_path):
    """对照臂：同一份素材里被采纳的那一段**确实**在动作池里（不是全被剔掉）。"""
    root = _pack_with_one_unadopted_clip(tmp_path)
    lib = MovieLibrary(character_id="shenshen", asset_dir=root / "videos",
                       prewarm_enabled=False)
    try:
        assert "待机" in lib._frameseq_dirs
        assert lib.clip_path("待机") == lib._frameseq_dirs["待机"]
        assert lib.clip_path("待机").is_dir()
    finally:
        _close_library(lib)
