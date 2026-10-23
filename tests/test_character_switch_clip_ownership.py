# -*- coding: utf-8 -*-
"""issue #358：换角色换库时，sprite 必须先摘下旧库的 clip。

崩溃链条（可复现，见 docs/PR-REPORT-ISSUE358-HOTSWAP-2026-10-24.md）：

1. ``OverlayShell.switch_character`` 把 ``sprite.library`` 换成新库，随后
   ``_shutdown_library(old_lib)``，旧库再没人引用即被回收；
2. clip 是库的 **C++ 子对象**（``MovieLibrary.movie`` 里
   ``FrameSeqClip/WebMClip(..., parent=self)``），库一销毁，旧 clip 的 C++ 侧
   全没了；
3. 但 sprite 的 ``_clip`` 还指着它。下一拍 ``bind_clip`` 先 ``stop()`` 旧 clip
   （``QTimer.stop()``）——打到已销毁的 C++ 对象上：
   ``RuntimeError: Internal C++ object (QTimer) already deleted``；
   同一条悬空指针换到别的调用点/别的 PySide 状态就是原生访问违例
   （issue 报告里的 ``shiboken6.abi3.dll / 0xc0000005``，无 traceback）。

两条所有权契约（本文件锁它们）：
1. 换库返回时 sprite 手上不得再有旧库的 clip（``_clip is None``）；
2. 旧库销毁后，后续绑定不得触碰已销毁的 clip。

"旧库销毁"用 ``shiboken6.delete`` 确定性复现——生产里这一步由 GC 做
（库只被窗/壳持有，壳换库后即无人引用），测试不赌 GC 时机。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shiboken6
from PySide6.QtWidgets import QApplication

from pet import catalog
from tests.test_library_shared_media import _make_pack, _make_real_shell, _teardown

app = QApplication.instance() or QApplication([])

OTHER = "other-character"


def _bind_name(library) -> str:
    """取一个"当前库一定给得出"的动画名（优先交互核，退到全量清单）。"""
    high, _low = library._priority_names()
    return (high or library.names())[0]


def test_main_switch_releases_sprite_clip_from_replaced_library(tmp_path):
    """主宠换角色：换库返回时 sprite 不得再持旧库的 clip。"""
    videos_a = _make_pack(tmp_path / "a")
    videos_b = _make_pack(tmp_path / "b")
    shell, instance = _make_real_shell(
        tmp_path, {catalog.DEFAULT_CHARACTER: videos_a, OTHER: videos_b})
    try:
        assert shell.sprite.bind_clip(_bind_name(shell.lib))
        assert shell.sprite._clip is not None
        old_lib = shell.lib

        shell.switch_character(OTHER)

        assert shell.lib is not old_lib
        assert shell.sprite.library is shell.lib
        assert shell.sprite._clip is None, (
            "换角色后 sprite 仍持旧库的 clip：旧库随后销毁即悬空")
    finally:
        _teardown(shell)


def test_main_switch_bind_after_old_library_destroyed(tmp_path):
    """旧库销毁后换绑：不得打到已销毁的 clip（修复前 stop() 抛 RuntimeError）。"""
    videos_a = _make_pack(tmp_path / "a")
    videos_b = _make_pack(tmp_path / "b")
    shell, instance = _make_real_shell(
        tmp_path, {catalog.DEFAULT_CHARACTER: videos_a, OTHER: videos_b})
    try:
        name = _bind_name(shell.lib)
        assert shell.sprite.bind_clip(name)
        old_clip = shell.sprite._clip
        old_lib = shell.lib

        shell.switch_character(OTHER)

        # 旧库确定性销毁（= 生产里旧库丢引用后被 GC 回收的那一步），
        # 子 clip 的 C++ 侧随之消失。
        shiboken6.delete(old_lib)
        assert not shiboken6.isValid(old_clip), "旧 clip 的 C++ 侧应随旧库销毁"

        # 换绑走新库：修复前这里先 stop() 旧 clip → RuntimeError（悬空访问）
        assert shell.sprite.bind_clip(name) is True
        assert shell.sprite._clip is not None
        assert shell.sprite._clip is not old_clip
    finally:
        _teardown(shell)


def test_child_switch_releases_child_sprite_clip_from_replaced_library(tmp_path):
    """子宠换角色走另一条收口（``_switch_child_character``），契约相同。"""
    videos_a = _make_pack(tmp_path / "a")
    videos_b = _make_pack(tmp_path / "b")
    shell, instance = _make_real_shell(
        tmp_path, {catalog.DEFAULT_CHARACTER: videos_a, OTHER: videos_b})
    try:
        shell.spawn_pet()
        child = shell._spawned[0]
        child_lib = shell._spawned_libs[child]
        name = _bind_name(child.library)
        assert child.bind_clip(name)
        old_clip = child._clip
        assert old_clip is not None

        shell.switch_character(OTHER, child)

        assert shell._spawned_libs[child] is not child_lib
        assert child.library is shell._spawned_libs[child]
        assert child._clip is None, (
            "子宠换角色后仍持旧库的 clip：旧库随后销毁即悬空")

        shiboken6.delete(child_lib)
        assert not shiboken6.isValid(old_clip)
        assert child.bind_clip(name) is True
        assert child._clip is not None
        assert child._clip is not old_clip
    finally:
        _teardown(shell)


def test_webm_backend_same_contract(tmp_path):
    """webm 后端（无帧序列素材的角色包）同样适用：换库后不得再持旧 clip。

    实机报告里的外部角色目录（``<id>/videos/<分类>/*.webm``）就是这条形态；
    clip 是 ``WebMClip(path, parent=lib)``，父库销毁时子 clip 的 C++ 侧同样消失，
    悬空访问点同样是 ``stop()`` 里的 ``QTimer.stop()``。
    """
    from tests.test_library_shared_media import _make_real_webm_pack

    videos = _make_real_webm_pack(tmp_path / "w")
    shell, instance = _make_real_shell(
        tmp_path, {catalog.DEFAULT_CHARACTER: videos, OTHER: videos})
    try:
        name = _bind_name(shell.lib)
        assert shell.sprite.bind_clip(name)
        old_clip = shell.sprite._clip
        old_lib = shell.lib

        shell.switch_character(OTHER)

        assert shell.sprite._clip is None
        shiboken6.delete(old_lib)
        assert not shiboken6.isValid(old_clip)
        assert shell.sprite.bind_clip(name) is True
        assert shell.sprite._clip is not old_clip
    finally:
        _teardown(shell)
