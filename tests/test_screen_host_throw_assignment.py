# -*- coding: utf-8 -*-
"""抛掷过缝后的屏归属落盘：用户甩到副屏 → 退出 → 重启必须回副屏。

实机缺陷（本文件钉住的回归）：混合 DPI 双屏下把宠**甩**过缝，落点、气泡、投影当场
都对，退出再重启却回到原来那块屏，退出日志里还留一条「几何未落盘」。原因不在换算，
而在归属的记账：

- 拖拽有专门的收尾（``_restore_drag_domain``）会补记归属，所以"拖过去"从来没问题；
- 抛掷没有——它走的是 ``pet/screen_host/geometry.py`` 的每拍兜底交接
  （``_advance_screen_sync`` → ``_place_sprite_in_physical_screen(persist=False)``），
  一句归属都不记。

于是退出时的几何自存（``_save_child_geometry``）看到「承载屏 ＝ 副屏、档案归属 ＝
旧屏」，按「临时承载」整段跳过（一个几何键都不写）；重启自然回旧屏。

本文件钉住两条语义，一红一绿：

1. **用户抛掷完成后记住新屏归属**——甩过去也算换屏（红：旧实现不记）；
2. **拔屏/几何变化等机械搬迁不吃归属**——那些搬迁从不进 ``INTERACTION_THROWN``，
   只搬位置；拔屏再插回来仍回到用户记住的那块屏（两态都必须绿）。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import logging

import pytest
from PySide6.QtCore import QPointF, QRect

pytestmark = pytest.mark.usefixtures("non_macos_overlay_topology")

import tests.test_overlay_hosts_multiscreen as H
import tests.test_screen_host_mixed_cross_screen as M
from pet import pet_profiles
from pet.pet_sprite import INTERACTION_NORMAL, INTERACTION_THROWN


def _profile(config_dir, slot) -> dict:
    return dict(pet_profiles.read_slot_snapshot(config_dir, slot).profile.data)


def _release_throw(sprite, velocity):
    # Feed a deterministic cursor trail through the actual release velocity estimator.
    dt = 0.06
    origin = QPointF(sprite.body_rect().center())
    times = iter((1.0, 1.0 + dt, 1.0 + dt))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sprite, "_clock", lambda: next(times))
        sprite.drag_physics = True
        sprite.on_press(origin)
        sprite.begin_drag()
        end = origin + QPointF(*velocity) * dt
        sprite.on_move(end)
        sprite.on_release(end)
    assert sprite.interaction_state == INTERACTION_THROWN


def _settle(shell, sprite, ticks=900):
    for _ in range(ticks):
        if sprite.interaction_state != INTERACTION_THROWN:
            return
        H._tick(shell)
    pytest.fail("throw did not settle")


def _throw_and_settle(shell, sprite, velocity, *, ticks=900) -> None:
    """真抛一次并跑完（抛掷物理落地静止为止）：返回时这只已不再抛掷。

    ``M._throw`` 的"落到某块屏就停"只够判过缝——过缝之后它还会在两屏之间来回弹，
    停在哪儿取决于奇偶拍。这条链要判的是"甩完之后记住了哪块屏"，所以必须让抛掷
    真的走完（物理自己交还控制权），不能靠第几拍截断。
    """
    _release_throw(sprite, velocity)
    _settle(shell, sprite, ticks)


def _unlogged(caplog) -> list:
    return [record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING and "未落盘" in record.getMessage()]


# ---------------------------------------------------------------- 1. 用户抛掷 = 换屏
def test_thrown_onto_the_secondary_screen_survives_a_restart(
        tmp_path, monkeypatch, caplog):
    """甩到副屏 → 退出落盘 → 重启：必须回到副屏，且退出不留「未落盘」警告。

    红在这一步：``save_position()``（退出路径）被「临时承载」分支整段拒写，
    档案里的 ``screen_name`` 还是旧屏，重启就回旧屏。
    """
    shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(1700.0, 400.0))
        H._hittable(sprite)
        assert shell.host_for_sprite(sprite).screen is a, "前提：起点在主屏"

        _throw_and_settle(shell, sprite, (2400.0, 0.0))
        assert shell._screen_of_sprite(sprite) is b, "前提：抛掷把这只有效地留在了副屏"
        assert sprite.interaction_state == INTERACTION_NORMAL, "前提：抛掷已经收尾"

        with caplog.at_level(logging.INFO):
            shell.save_position()          # 退出/关机路径

        assert not _unlogged(caplog), (
            "抛掷过缝之后归属就得跟着走；退出路径还在按「临时承载」拒写")
        stored = _profile(tmp_path, 0)
        assert stored["screen_name"] == "B", (
            "甩到副屏即换屏：退出落盘的屏归属必须是副屏")
        # 比例必须是**副屏内**的比例（只改屏名不搬位置等于没记住这支甩）
        body = sprite.body_rect()
        rect = QRect(shell._screen_rect(b))
        want = ((body.x() + body.width() / 2.0 - rect.x()) / rect.width(),
                (body.y() + body.height() / 2.0 - rect.y()) / rect.height())
        assert (stored["rx"], stored["ry"]) == pytest.approx(want, abs=0.01)
    finally:
        H._cleanup(shell)

    # 重启：同一份配置目录，屏还是那块副屏
    again, _a, again_b = M._mixed_right(tmp_path, monkeypatch)
    try:
        assert again._screen_of_sprite(again.sprite) is again_b, (
            "重启必须回到用户甩过去的那块屏（旧实现回主屏）")
    finally:
        H._cleanup(again)


# ---------------------------------------------------------------- 2. 机械搬迁不吃归属
def test_unplugging_the_assigned_screen_re_ascribes_nothing(
        tmp_path, monkeypatch, caplog):
    """拔掉归属那块屏：身体被搬到存活屏，归属一个字节都不动。

    反例守卫（两态都必须绿）：拔屏是机械搬迁，不是用户换屏。搬迁之后这只暂住在
    另一块屏上，几何自存照旧按「临时承载」跳过；屏插回来它仍回到原来那块屏。
    """
    shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        shell.spawn_pet()
        child = shell._spawned[0]
        slot = shell._spawned_slots[child]
        shell.save_spawned_positions()
        assert _profile(tmp_path, slot)["screen_name"] == "A", "前提：归属已落盘为主屏"

        # 拔掉 A：成员并到仍在的 B 上（机械搬迁）
        H._install_screens(monkeypatch, b)
        shell.handle_screen_removed(a)

        assert shell._screen_of_sprite(child) is b, "前提：拔屏后身体被搬到存活屏"
        assert not getattr(child, "_pending_screen_assignment", None), (
            "机械搬迁不许写归属（拔屏后的承载屏只是临时的）")
        with caplog.at_level(logging.INFO):
            shell.save_spawned_positions()
        assert _profile(tmp_path, slot)["screen_name"] == "A", (
            "拔屏不得把归属改写成承载屏")
    finally:
        H._cleanup(shell)


def test_a_per_tick_handover_that_is_not_a_throw_records_no_assignment(
        tmp_path, monkeypatch):
    """每拍兜底交接本身也不吃归属：不是抛掷过的位置变化，只搬身体。

    直接盯改动点（``_advance_screen_sync`` 的逐拍交接）：把身体挪到邻屏那侧、
    不进抛掷态，交接会发生，但归属不许被改写。
    """
    shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(1700.0, 400.0))
        H._hittable(sprite)
        assert shell.host_for_sprite(sprite).screen is a

        # 非抛掷地越过缝（等价于几何/外部动作搬动身体）：交接发生，归属不动
        rect_b = next(rect for screen, rect in
                      shell._host_rects_in_frame(shell.host_for_screen(a))
                      if screen is b)
        sprite.set_pos(QPointF(rect_b.x() + 120.0, 400.0))
        H._tick(shell)

        assert shell.host_for_sprite(sprite).screen is b, "前提：逐拍交接真的发生了"
        assert not getattr(sprite, "_pending_screen_assignment", None), (
            "不是用户抛掷的交接不许记归属")
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- 3. 子宠：按自己的槽位记
def test_a_thrown_child_remembers_its_own_slot(tmp_path, monkeypatch, caplog):
    """子宠同样按**自己的**槽位记归属（退出路径是 ``save_spawned_positions``）。

    与主宠那条是同一份语义、不同的落盘口：这里钉住槽位查得到（``_spawned_slots``）、
    退出落盘走的是「子宠几何未落盘」那条链，不再有那条警告。
    """
    shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        shell.spawn_pet()
        child = shell._spawned[0]
        slot = shell._spawned_slots[child]
        H._hittable(child)
        child.set_pos(QPointF(1700.0, 860.0))
        assert shell._screen_of_sprite(child) is a, "前提：子宠起点在主屏"

        # 沿地板往右甩：过缝后不再弹回来（初速再大就会撞到对面的边再弹回老家，
        # 落在哪块屏取决于奇偶拍——这条链要判的是"落地后记住哪块屏"）
        _throw_and_settle(shell, child, (600.0, 0.0))
        assert shell._screen_of_sprite(child) is b, "前提：抛掷把这只留在了副屏"

        with caplog.at_level(logging.INFO):
            shell.save_spawned_positions()      # 退出路径（子宠）
        assert not _unlogged(caplog), "子宠的抛掷过缝同样要落盘"
        assert _profile(tmp_path, slot)["screen_name"] == "B"
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- 4. 守卫复用
def test_the_drag_end_guards_also_bound_the_throw(tmp_path, monkeypatch):
    """复用拖拽收尾那两条守卫：等屏欠账、原归属屏不在线时都不改归属。

    守卫口径必须与 ``OverlayShell._restore_drag_domain`` 一致，否则"等屏期间甩一下"
    或"原屏拔着"就会把归属永久改到临时承载屏上（插回来也回不去）。
    """
    shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        _release_throw(sprite, (600.0, 0.0))

        sprite._awaiting_screen = "B"          # 欠一次等屏恢复
        assert shell._throw_remembers_screen(sprite) is False, "等屏欠账不记归属"
        assert not getattr(sprite, "_pending_screen_assignment", None)
        del sprite._awaiting_screen

        assert shell._throw_remembers_screen(sprite) is True, "守卫都过了才记"
        assert sprite._pending_screen_assignment == "A", (
            "这只此刻仍在主屏上，所以记的就是主屏（本条只验证守卫放行）")

        sprite._pending_screen_assignment = None
        pet_profiles.write_profile_geometry(
            tmp_path, 0, {"rx": 0.5, "ry": 0.5, "screen_name": "GONE"})
        assert shell._throw_remembers_screen(sprite) is False, (
            "原归属那块屏不在线时，抛掷只是临时承载，不记归属")
        assert not getattr(sprite, "_pending_screen_assignment", None)
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- 5. 多宠：各记各的
def test_two_thrown_children_remember_their_own_screens(tmp_path, monkeypatch, caplog):
    """两只子宠分处两块屏：各自按**自己的**槽位落盘，互不串味，重启各回各屏。

    归属记在 sprite 自己身上（``_pending_screen_assignment``）、落盘走各自的
    ``config-slot-N.json``——这一条盯的是"逐只"没有退化成"逐进程"：甩过去的那只
    记副屏，留在原地的另一只记主屏，退出时两份档案各自正确、都没有「未落盘」，
    重启后两只也各自回到自己那块屏。
    """
    shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        shell.spawn_pet()
        shell.spawn_pet()
        first, second = shell._spawned[0], shell._spawned[1]
        slot_first = shell._spawned_slots[first]
        slot_second = shell._spawned_slots[second]
        assert slot_first != slot_second, "前提：两只各占一个槽"

        H._hittable(first)
        H._hittable(second)
        second.set_pos(QPointF(120.0, 700.0))     # 留在主屏左侧，别挡在缝上
        first.set_pos(QPointF(1700.0, 400.0))
        assert shell._screen_of_sprite(first) is a, "前提：起点在主屏"

        _throw_and_settle(shell, first, (600.0, 0.0))
        assert shell._screen_of_sprite(first) is b, "前提：这只被甩到了副屏"
        assert shell._screen_of_sprite(second) is a, "前提：另一只没动"

        with caplog.at_level(logging.INFO):
            shell.save_spawned_positions()
        assert not _unlogged(caplog), "两只都不该出现「几何未落盘」"
        assert _profile(tmp_path, slot_first)["screen_name"] == "B"
        assert _profile(tmp_path, slot_second)["screen_name"] == "A", (
            "另一只的归属不许被这只的抛掷带走")
    finally:
        H._cleanup(shell)

    # 重启：两只各回各的屏（逐只槽位身份，不是"全家跟着主宠走"）
    again, _a, again_b = M._mixed_right(tmp_path, monkeypatch)
    try:
        restored_b = again._sprite_for_slot(slot_first)
        restored_a = again._sprite_for_slot(slot_second)
        assert restored_b is not None and restored_a is not None, "前提：两只都复活了"
        assert again._screen_of_sprite(restored_b) is again_b, (
            "甩到副屏的那只重启后必须回副屏")
        assert again._screen_of_sprite(restored_a) is not again_b, (
            "留在主屏的那只重启后必须仍在主屏")
    finally:
        H._cleanup(again)


# ---------------------------------------------------------------- 6. 甩完再拔屏
def test_unplugging_the_thrown_to_screen_never_rewrites_the_assignment(
        tmp_path, monkeypatch, caplog):
    """甩到副屏后拔掉副屏：机械搬迁**不**改写档案里的屏归属。

    抛掷会补记一笔待写归属（``_throw_remembers_screen``）。这一笔不许在拔屏之后被
    吃成"主屏"——否则「拔屏 → 插回」这条既有契约就被抛掷这条新路径破坏了。

    **同时如实钉住它的边界**（不是缺陷，是取舍）：归属要等一次**成功**的几何自存
    才落盘；在那之前拔屏/退出，这次抛掷的换屏意图只留在内存里，档案仍是上一次
    落盘的值。为什么不在拔屏时补写屏名：临时承载屏上的比例不是归属那块屏的比例，
    "只保住屏名"会让它在重启后出现在归属屏的**错误位置**（见
    ``_save_child_geometry`` 的「临时承载」契约）。拖拽不受此限——它松手就写
    （``_restore_drag_domain`` 里那次原子写）。
    """
    shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        profile = pet_profiles.slot_profile_path(tmp_path, 0)
        sprite.set_pos(QPointF(1700.0, 400.0))
        H._hittable(sprite)
        _throw_and_settle(shell, sprite, (600.0, 0.0))
        assert shell._screen_of_sprite(sprite) is b, "前提：已甩到副屏"
        assert sprite._pending_screen_assignment == "B", "前提：抛掷记下了待写归属"
        before = profile.read_bytes()

        H._install_screens(monkeypatch, a)
        shell.handle_screen_removed(b)
        assert shell._screen_of_sprite(sprite) is a, "前提：副屏没了，身体被搬回主屏"
        assert sprite._pending_screen_assignment == "B", (
            "拔屏是机械搬迁：内存里的归属仍是用户甩过去的那块屏")

        with caplog.at_level(logging.INFO):
            shell.save_position()
        assert profile.read_bytes() == before, (
            "临时承载在主屏时一个几何键都不许写（含屏名）——这次抛掷的归属因此"
            "停在内存里，等下一次成功的几何自存")
        assert _unlogged(caplog), (
            "拒写必须留一条『临时承载』日志（这条日志就是那条契约的凭证）")
    finally:
        H._cleanup(shell)

    # 副屏插回来重启：回到**上一次成功落盘**的归属（= 抛掷前的值），不是副屏
    again, _a, again_b = M._mixed_right(tmp_path, monkeypatch)
    try:
        assert again._screen_of_sprite(again.sprite) is not again_b, (
            "边界如实钉住：抛掷后立刻拔屏退出，这次换屏意图不会落盘（见 docstring）")
    finally:
        H._cleanup(again)


# ---------------------------------------------------------------- 7. 甩回来：最后一次赢
def test_throwing_the_pet_back_records_the_screen_it_comes_home_to(tmp_path, monkeypatch):
    """甩出去再甩回来：归属跟着**最后一次**用户动作走（最后一次赢）。"""
    shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(1700.0, 400.0))
        H._hittable(sprite)
        _throw_and_settle(shell, sprite, (600.0, 0.0))
        assert shell._screen_of_sprite(sprite) is b, "前提：先甩到副屏"
        # 走到缝边再往回甩：一次抛掷的行程有限（摩擦），从中途起步才到得了对岸
        sprite.set_pos(QPointF(120.0, 400.0))
        _throw_and_settle(shell, sprite, (-600.0, 0.0), ticks=1200)
        assert shell._screen_of_sprite(sprite) is a, "前提：再甩回主屏并停稳"

        shell.save_position()
        assert _profile(tmp_path, 0)["screen_name"] == "A", (
            "最后一次抛掷落在主屏，归属就该是主屏")
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- 8. 单合成窗（全 1x 双屏）
# 全 1x 双屏在非 macOS 上就是**一张**覆盖整个虚拟桌面的合成窗（没有"换窗"这回事，
# 见 ``_multi_window``）。抛掷过缝因此走不到多窗那条每拍交接，而归属的记账必须与
# 多窗逐条一致：用户甩过去就算换屏、机械搬迁一律不改。
def _single_window_shell(tmp_path, monkeypatch):
    """全 1x 双屏 + 允许跨屏 = 一张合成窗（与多窗那条链同一份产品代码）。"""
    a, b = H._two_screens()
    H._install_screens(monkeypatch, a, b)
    shell = H._make_shell(tmp_path, a)          # ``allow_cross_screen`` 恒开
    assert len(shell.hosts()) == 1, "前提：全 1x 双屏是单合成窗，不是每屏一窗"
    return shell, a, b


@pytest.mark.parametrize("topology", ["single", "multi"])
def test_a_throw_across_the_seam_records_the_screen_in_both_topologies(
        tmp_path, monkeypatch, caplog, topology):
    """甩到副屏 → 退出落盘 → 重启回副屏：**单窗与多窗同一语义**。

    红在这一步：多窗分支（``_advance_screen_sync`` 的每拍交接）已经补记归属，
    单合成窗那条分支一句都没记 —— 抛掷过缝后 ``_save_child_geometry`` 仍看到
    「承载屏 ＝ 副屏、档案归属 ＝ 旧屏」，按临时承载整段跳过，重启回主屏。
    """
    velocity = (600.0, 0.0) if topology == "single" else (2400.0, 0.0)
    if topology == "single":
        shell, a, b = _single_window_shell(tmp_path, monkeypatch)
    else:
        shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(1700.0, 400.0))
        H._hittable(sprite)
        assert shell._screen_of_sprite(sprite) is a, "前提：起点在主屏"

        _throw_and_settle(shell, sprite, velocity)
        assert shell._screen_of_sprite(sprite) is b, "前提：抛掷把这只有效地留在副屏"

        with caplog.at_level(logging.INFO):
            shell.save_position()
        assert not _unlogged(caplog), "抛掷过缝之后归属就得跟着走（两种拓扑同口径）"
        assert _profile(tmp_path, 0)["screen_name"] == "B", (
            f"{topology}：甩到副屏即换屏，退出落盘的屏归属必须是副屏")
    finally:
        H._cleanup(shell)

    if topology == "single":
        again, _a, again_b = _single_window_shell(tmp_path, monkeypatch)
    else:
        again, _a, again_b = M._mixed_right(tmp_path, monkeypatch)
    try:
        assert again._screen_of_sprite(again.sprite) is again_b, (
            f"{topology}：重启必须回到用户甩过去的那块屏")
    finally:
        H._cleanup(again)


def test_the_single_window_records_no_assignment_for_a_merely_moved_sprite(
        tmp_path, monkeypatch):
    """同一张窗里被**机械**搬到副屏（不进抛掷态）：位置变了，归属一个字节不动。

    反例守卫（改前改后都必须绿）：这条判据要是放宽成"所在屏变了就记"，几何变化、
    拔屏后的临时承载、外部搬动都会把用户记住的屏吃掉。
    """
    shell, a, b = _single_window_shell(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(2500.0, 500.0))      # 直接落在 B 里
        H._hittable(sprite)
        H._tick(shell)
        assert shell._screen_of_sprite(sprite) is b, "前提：身体真的在副屏上"
        assert not getattr(sprite, "_pending_screen_assignment", None), (
            "不是用户抛掷的跨屏不许记归属")
    finally:
        H._cleanup(shell)


def test_unplugging_the_screen_in_the_single_window_rewrites_nothing(
        tmp_path, monkeypatch, caplog):
    """单窗里拔掉归属那块屏：身体被搬到存活屏，档案里的屏归属与比例都不许动。"""
    shell, a, b = _single_window_shell(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        shell.move_sprite_to_screen(sprite, b)      # 有意换屏（显式移屏入口）
        sprite.set_pos(QPointF(2500.0, 500.0))
        shell.save_position()
        assert _profile(tmp_path, 0)["screen_name"] == "B", "前提：归属已落盘为副屏"
        before = pet_profiles.slot_profile_path(tmp_path, 0).read_bytes()

        H._install_screens(monkeypatch, a)
        shell.handle_screen_removed(b)
        H._tick(shell)
        assert shell._screen_of_sprite(sprite) is a, "前提：副屏没了，身体回到主屏"

        with caplog.at_level(logging.INFO):
            shell.save_position()
        assert not getattr(sprite, "_pending_screen_assignment", None), (
            "拔屏是机械搬迁：不许写归属")
        assert pet_profiles.slot_profile_path(tmp_path, 0).read_bytes() == before, (
            "临时承载在主屏时一个几何键都不许写（含屏名）")
    finally:
        H._cleanup(shell)


def test_a_throw_while_cross_screen_is_off_keeps_the_stored_assignment(
        tmp_path, monkeypatch, caplog):
    """关闭跨屏时甩一下**不改**归属：这只只是被临时摆在启动那块屏上。

    反例守卫（对着"只要在抛掷里就记当前屏"那种改法）：关闭态下活动区只剩家那块
    屏，宠根本过不去（``_relax_drag_domain`` 在这条路上连放宽域都不做）；此时翻个
    跟头就把它档案里的屏归属改写成家那块屏，用户重新打开跨屏后回不到原来那块屏。
    """
    a, b = H._two_screens()
    H._install_screens(monkeypatch, a, b)
    shell = H._make_shell(tmp_path, a, {"allow_cross_screen": False})
    try:
        assert len(shell.hosts()) == 1, "前提：关闭跨屏 = 一张合成窗"
        sprite = shell.sprite
        # 档案归属副屏（在线），本进程关闭跨屏 → 只是临时承载在主屏
        pet_profiles.write_profile_geometry(
            tmp_path, 0, {"rx": 0.5, "ry": 0.5, "screen_name": "B"})
        sprite.set_pos(QPointF(700.0, 400.0))
        H._hittable(sprite)

        _throw_and_settle(shell, sprite, (600.0, 0.0), ticks=400)
        assert shell._screen_of_sprite(sprite) is a, "前提：关闭态下甩不出这块屏"
        assert not getattr(sprite, "_pending_screen_assignment", None), (
            "关闭跨屏时的抛掷不是换屏：不许记归属")

        with caplog.at_level(logging.INFO):
            shell.save_position()
        assert _profile(tmp_path, 0)["screen_name"] == "B", (
            "临时承载在家那块屏上不得改写档案里的屏归属")
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- 9. 抛掷期不写盘
def test_the_single_window_throw_reads_the_profile_once_not_every_tick(
        tmp_path, monkeypatch):
    """单窗抛掷每拍不落盘，槽档案也只读一次（不随 tick 线性增长）。

    这条路径在 ``_advance_screen_sync`` 里每拍调用 ``_throw_remembers_screen``：
    当前屏与已记归属相同就该早返回，只有屏真的变了才读一次槽档案判"原归属屏
    是否在线"。旧实现每拍都读——一次真抛掷 300+ 拍就是 300+ 次 JSON 读
    （本机 ``read_slot_profile`` 实测中位 ≈0.19 ms，2000 次，见本轮报告）。
    """
    shell, a, b = _single_window_shell(tmp_path, monkeypatch)
    original = shell._stored_screen_name
    reads = []

    def counting(config_dir, slot):
        reads.append((config_dir, slot))
        return original(config_dir, slot)

    monkeypatch.setattr(shell, "_stored_screen_name", counting)
    try:
        profile = pet_profiles.slot_profile_path(tmp_path, 0)
        sprite = shell.sprite
        sprite.set_pos(QPointF(1700.0, 400.0))
        H._hittable(sprite)
        before = profile.read_bytes()
        reads.clear()

        _release_throw(sprite, (600.0, 0.0))
        for _ in range(900):
            if sprite.interaction_state != INTERACTION_THROWN:
                break
            H._tick(shell)
            assert profile.read_bytes() == before, "抛掷每拍不许写档案"
        assert shell._screen_of_sprite(sprite) is b, "前提：抛掷真的过缝了"
        assert sprite._pending_screen_assignment == "B", "归属只记在内存里"
        assert len(reads) <= 2, (
            f"一次抛掷最多在屏切换时读槽档案；实际读了 {len(reads)} 次"
            "（旧实现每拍一次，300+ 拍 = 300+ 次）")
    finally:
        H._cleanup(shell)


def test_the_throw_itself_writes_no_profile_file(tmp_path, monkeypatch):
    """抛掷过程**一次盘都不写**：只在本只身上记一笔待写归属。

    这条路径跑在每 tick 的兜底交接里，写盘（实测中位 3.4 ms、等锁最长 5 s）会直接
    卡住动画。落盘只发生在退出/下一次几何自存。
    """
    shell, a, b = M._mixed_right(tmp_path, monkeypatch)
    try:
        profile = pet_profiles.slot_profile_path(tmp_path, 0)
        sprite = shell.sprite
        sprite.set_pos(QPointF(1700.0, 400.0))
        H._hittable(sprite)
        before = profile.read_bytes()
        _throw_and_settle(shell, sprite, (600.0, 0.0))
        assert shell._screen_of_sprite(sprite) is b, "前提：抛掷真的过缝了"
        assert sprite._pending_screen_assignment == "B", "归属只记在内存里"
        assert profile.read_bytes() == before, (
            "抛掷期间不许写档案（写盘只许发生在退出/几何自存的边界上）")
    finally:
        H._cleanup(shell)


@pytest.mark.parametrize("mode", ["single", "multi", "disabled"])
def test_solver_flight_keeps_the_previous_geometry_after_restart(tmp_path, monkeypatch, mode):
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((1920, 160, 1280, 780), (1920, 160, 1280, 740),
                     dpr=1.5 if mode == "multi" else 1.0, name="B")

    def boot(enabled):
        shell = M._shell(tmp_path, a, monkeypatch, experimental=True, screens=(b,),
                         values={"allow_cross_screen": enabled})
        if enabled and mode == "multi":
            M._frames(shell, monkeypatch, origins={"A": (0, 0), "B": (1920, 160)},
                      scales={"A": 1.0, "B": 1.5})
        return shell

    enabled = mode != "disabled"
    saved_screen = a if enabled else b
    saved = {"screen_name": saved_screen.name(), "rx": 0.31, "ry": 0.63}
    assert pet_profiles.write_profile_geometry(tmp_path, 0, saved).ok
    assert pet_profiles.write_profile_geometry(
        tmp_path, 1, {"screen_name": "A", "rx": 0.20, "ry": 0.70}).ok
    shell = boot(enabled)
    try:
        victim = shell.sprite
        shell.spawn_pet()
        striker, = shell._spawned
        H._hittable(victim)
        H._hittable(striker)
        target = QPointF(1880, 770)
        victim.set_pos(victim.pos + target - QPointF(victim.body_rect().center()))
        # Slight overlap in collision geometry, with only the striker moving.
        stride = (victim.body_rect().width() + striker.body_rect().width()) / 2 - 5
        striker.set_pos(victim.pos - QPointF(stride, 0))
        striker.set_velocity(QPointF(1250, 0))
        events = []
        world = shell.host_for_sprite(victim).collision
        world.add_collision_listener(events.append)
        assert shell._screen_of_sprite(victim) is a
        assert victim.interaction_state == INTERACTION_NORMAL
        before = pet_profiles.slot_profile_path(tmp_path, 0).read_bytes()

        world.tick([victim, striker], 1 / 60)
        assert any({event.a, event.b} == {victim.collision_id, striker.collision_id}
                   for event in events)
        assert victim.interaction_state == INTERACTION_THROWN and victim.velocity.x() > 0
        _settle(shell, victim)
        assert shell._screen_of_sprite(victim) is (b if enabled else a)
        assert shell._screen_of_sprite(striker) is a
        assert len(shell.hosts()) == (2 if mode == "multi" else 1)
        shell._on_about_to_quit()

        assert {key: _profile(tmp_path, 0)[key] for key in saved} == saved
        assert pet_profiles.slot_profile_path(tmp_path, 0).read_bytes() == before
        assert _profile(tmp_path, 1)["screen_name"] == "A"
    finally:
        H._cleanup(shell)

    again = boot(True)
    try:
        assert again._screen_of_sprite(again.sprite) is saved_screen
        host = again.host_for_sprite(again.sprite)
        body = again.sprite.body_rect()
        area = next(rect for screen, rect in host.activity if screen is saved_screen)
        ratios = ((body.x() + body.width() / 2 - area.x()) / area.width(),
                  (body.y() + body.height() / 2 - area.y()) / area.height())
        assert ratios == pytest.approx((saved["rx"], saved["ry"]), abs=0.01)
        assert again._screen_of_sprite(again._sprite_for_slot(1)) is a
    finally:
        H._cleanup(again)


def test_an_impact_in_the_release_tick_preserves_the_user_throw(tmp_path, monkeypatch):
    shell, a, b = _single_window_shell(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        shell.spawn_pet()
        striker, = shell._spawned
        H._hittable(sprite)
        H._hittable(striker)
        sprite.set_pos(QPointF(1700, 770))
        stride = (sprite.body_rect().width() + striker.body_rect().width()) / 2 - 5
        striker.set_pos(sprite.pos - QPointF(stride, 0))
        striker.set_velocity(QPointF(1250, 0))
        events = []
        shell.collision.add_collision_listener(events.append)

        _release_throw(sprite, (600.0, 0.0))
        shell.collision.tick([sprite, striker], 1 / 60)
        assert any({event.a, event.b} == {sprite.collision_id, striker.collision_id}
                   for event in events)
        _settle(shell, sprite)
        assert shell._screen_of_sprite(sprite) is b
        shell.save_position()
        assert _profile(tmp_path, 0)["screen_name"] == "B"
    finally:
        H._cleanup(shell)
