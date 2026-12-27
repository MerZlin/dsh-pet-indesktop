# -*- coding: utf-8 -*-
"""rescan 之后「新变可播」的段必须真的回到分类表、随机池与预热名单（P1-03）。

回归背景：``_prune_to_playable`` 的旧实现从**已经裁剪过**的 ``folder_files``
再过滤一次 —— 它只能把名字删掉，永远补不回来。于是"索引声明了、建库时素材还没
到齐"的段在素材后来到齐、``rescan_frameseq`` 把可播集合扩大之后：

* ``folder_files`` 里对应的分类整条是空的历史残余（第一次裁剪就把它删了），
  于是 ``catalog.build_categories`` 拿不到它 → **缺席菜单与随机动作池**
  （消费者：``pet/window.py`` 的菜单分类、``pet/sprite_behavior.py`` 的
  ``_categories`` 池、``pet/overlay_shell.py`` 的同一入口）；
* ``shared.priority`` 是建库那一刻的快照（``_sync_shared_media`` 不刷新），
  于是 ``_priority_names()`` 里也没有它 → **一次都不被预热**。

这不是"只是没预热"：新动作在动作分类里根本不存在，菜单点不到、随机播放也掷不到。
本文件钉住"声明 → 可播集合 → 分类表/随机池/预热名单"这条链在重扫后重新收敛，
并断言消费者（``BehaviorController._categories``）真的看到新段。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

from pet import catalog
from pet import character_pack as cp
from pet.library import MovieLibrary
from pet.sprite_behavior import BehaviorController
from tests.test_library_sourceless import _make_frames

IDLE = "待机"
#: 晚到段的名字刻意**不带**任何关键词（点击/回应/click/拖拽/走/跑…）：否则
#: ``build_categories`` 的关键词兜底会把它捞回来，掩盖"分类表没收敛"这个缺陷。
LATE_CLICK = "挥手致意"
LATE_ACT = "伸懒腰"

FRAMES = 4
#: 缺最后两帧 = 分件未装齐（半成品），采纳闸门按"帧文件不连续或不完整"拒收
MISSING_TAIL = 2


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def _entry(root: Path, clip_dir: Path, category: str) -> dict:
    meta = json.loads((clip_dir / "meta.json").read_text(encoding="utf-8"))
    return {
        "name": clip_dir.name, "category": category,
        "dir": clip_dir.relative_to(root).as_posix(),
        "frames": FRAMES, "key_every": 12, "part": "core",
        "content_sha": meta["content_sha"], "bytes": 100,
    }


def _late_pack(tmp_path: Path) -> tuple[Path, list[tuple[Path, list[tuple[str, bytes]]]]]:
    """索引声明三段，其中两段的素材**还没到齐**（不可播）；返回待恢复的字节。"""
    root = tmp_path / "chars" / "shenshen"
    idle_dir = root / "anim" / "idle" / IDLE
    click_dir = root / "anim" / "click" / LATE_CLICK
    act_dir = root / "anim" / "random" / LATE_ACT
    for d in (idle_dir, click_dir, act_dir):
        _make_frames(d, count=FRAMES)
    index = {
        "schema": 1, "id": "shenshen", "name": "深深",
        "canvas": [640, 360], "fps": 24.0,
        "pipeline": "unblend-white-v6", "format": "lossless-frame-v1",
        "parts": ["core", "extra"],
        "clips": [
            _entry(root, idle_dir, "idle"),
            _entry(root, click_dir, "click"),
            _entry(root, act_dir, "random"),
        ],
    }
    (root / cp.INDEX_NAME).write_text(json.dumps(index, ensure_ascii=False),
                                     encoding="utf-8")
    held: list[tuple[Path, list[tuple[str, bytes]]]] = []
    for d in (click_dir, act_dir):
        files = sorted(d.glob("f_*.webp"))
        tail = [(p.name, p.read_bytes()) for p in files[-MISSING_TAIL:]]
        for p in files[-MISSING_TAIL:]:
            p.unlink()
        held.append((d, tail))
    return root, held


def _restore(held: list[tuple[Path, list[tuple[str, bytes]]]]) -> None:
    for clip_dir, tail in held:
        for name, blob in tail:
            (clip_dir / name).write_bytes(blob)


def _categories_of(lib: MovieLibrary) -> dict:
    """产品菜单/行为层同一入口（``window.py`` / ``sprite_behavior`` 逐位一致）。"""
    return catalog.build_categories(
        lib.names(), lib.manifest, lib.folder_map, lib.folder_files)


def test_rescan_restores_late_clips_into_categories_and_random_pool(tmp_path, app):
    root, held = _late_pack(tmp_path)
    lib = MovieLibrary(character_id="shenshen", asset_dir=root / "videos",
                       prewarm_enabled=False)
    try:
        # ---- 前置：两段「声明了但素材没到齐」在建库时不可播、也不在分类里
        assert lib.names() == [IDLE]
        assert "click" not in lib.folder_files, "建库时该分类整条被裁掉（缺陷起点）"
        assert "random" not in lib.folder_files
        assert LATE_ACT not in lib._priority_names()[1]

        # ---- 素材到齐 + 重扫（生产里这一幕由首跑帧序列供给收尾触发）
        _restore(held)
        lib.rescan_frameseq()
        assert set(lib.names()) == {IDLE, LATE_CLICK, LATE_ACT}

        # ① 声明仍完整保留：重扫是从**声明**重新求交集，不是在旧结果上再裁
        assert lib.folder_files.get("click") == [LATE_CLICK]
        assert lib.folder_files.get("random") == [LATE_ACT]

        # ② 分类表真的出现新动作（菜单/行为层同一入口）
        cats = _categories_of(lib)
        assert cats["clicks"] == [LATE_CLICK], (
            f"新变可播的点击段必须回到 clicks 分类，实际 {cats['clicks']!r}"
            "——缺席分类 = 菜单点不到、预热名单里也没有")
        assert LATE_ACT in cats["acts"], (
            f"新变可播的随机段必须回到随机动作池，实际 {cats['acts']!r}")

        # ③ 预热名单（shared.priority）也随重扫刷新：新段不再"一次都不预热"
        high, low = lib._priority_names()
        assert LATE_CLICK in high, f"高优名单必须含新点击段，实际 {high!r}"
        assert LATE_ACT in low, f"低优名单必须含新随机段，实际 {low!r}"
        assert LATE_CLICK in lib._shared.priority[0], (
            "共享视图的 priority 快照必须一起刷新，否则兄弟库读到旧名单")

        # ④ 真消费者：行为控制器的随机可选集合（按 playable_stamp 失效重建）
        behavior = BehaviorController(QRect(0, 0, 200, 200))
        pool = behavior._categories(lib)
        assert LATE_ACT in pool["acts"], (
            f"随机动作池里必须真的能掷到新段，实际 {pool['acts']!r}")
        assert LATE_CLICK in pool["clicks"]

        # ⑤ 重复重扫幂等：不在上一次的结果上再裁一次
        lib.rescan_frameseq()
        again = _categories_of(lib)
        assert LATE_ACT in again["acts"] and again["clicks"] == [LATE_CLICK]
        assert set(lib._priority_names()[0]) == {LATE_CLICK}

        # ⑥ 兄弟库（同角色第二个库）采用共享视图时必须同时拿到**完整声明**：
        #    否则它下一次重扫从空声明求交集，会把分类表整片裁光。新名单也要一起
        #    看到（priority 是共享视图里的字段，不是各库自己算的）。
        peer = MovieLibrary(character_id="shenshen", asset_dir=root / "videos",
                            prewarm_enabled=False)
        try:
            assert peer.folder_files.get("click") == [LATE_CLICK]
            assert LATE_CLICK in peer._priority_names()[0]
            peer.rescan_frameseq()
            peer_cats = _categories_of(peer)
            assert peer_cats["clicks"] == [LATE_CLICK]
            assert LATE_ACT in peer_cats["acts"]
        finally:
            peer.shutdown()
    finally:
        lib.shutdown()
        app.processEvents()


def test_rescan_pushes_shared_view_to_preexisting_sibling(tmp_path, app):
    """⑦ 重扫**之前**就已建好的兄弟库也必须跟上（P2-03）。

    ⑥ 造的是"重扫之后才建"的兄弟库：它直接采用刷新后的视图，天然最新。生产里
    同角色多宠的实情相反——子宠的库早就在跑，供给轮只会在**一个**库身上收尾重扫
    （``_on_frameseq_provision_finished``）。那个库自己恢复分类之后，兄弟库手里的
    ``folder_files`` / ``declared_folder_files`` / ``folder_map`` 仍是重扫前按对象
    绑定的旧 dict（``_prune_to_playable`` 每次都重新绑定新 dict），``playable_stamp``
    也停在旧值 ⇒ 分类表缺席、行为层分类池缓存不失效（随机池掷不到新段）。
    """
    root, held = _late_pack(tmp_path)
    # 异目录同角色：素材逐位不同 ⇒ 另一份共享视图，绝不能跟着改（共享边界）
    other_root, _other_held = _late_pack(tmp_path / "other")
    lib = MovieLibrary(character_id="shenshen", asset_dir=root / "videos",
                       prewarm_enabled=False)
    peer = MovieLibrary(character_id="shenshen", asset_dir=root / "videos",
                        prewarm_enabled=False)
    stranger = MovieLibrary(character_id="shenshen", asset_dir=other_root / "videos",
                            prewarm_enabled=False)
    try:
        assert peer is not lib and peer._shared is lib._shared, (
            "前置：两库必须共用同一份只读媒体视图（否则测的不是兄弟库路径）")
        assert stranger._shared is not lib._shared, "前置：异素材目录不共享视图"
        assert "click" not in peer.folder_files, "前置：建库时该分类整条被裁掉"
        # 随机池缓存先用**旧**视图填一遍：下面只有 playable_stamp 推进才会失效
        behavior = BehaviorController(QRect(0, 0, 200, 200))
        stale_pool = behavior._categories(peer)
        assert LATE_ACT not in stale_pool["acts"], "前置：旧视图里还没有新段"
        stamp_before = peer.playable_stamp
        stranger_stamp = stranger.playable_stamp

        # 素材到齐，只有**一个**库触发重扫（生产实情：供给轮落在哪个库就哪个扫）
        _restore(held)
        lib.rescan_frameseq()

        # ① 兄弟库的分类表（含完整声明）跟上重扫后的共享视图
        assert peer.folder_files.get("click") == [LATE_CLICK], (
            f"兄弟库的分类表必须跟上，实际 {peer.folder_files!r}")
        assert peer.folder_files.get("random") == [LATE_ACT]
        assert peer.folder_map.get(LATE_CLICK) == "click"
        assert LATE_CLICK in peer._declared_folder_files.get("click", [])
        peer_cats = _categories_of(peer)
        assert peer_cats["clicks"] == [LATE_CLICK], (
            f"兄弟库的分类表缺席新点击段，实际 {peer_cats['clicks']!r}")
        assert LATE_ACT in peer_cats["acts"], (
            f"兄弟库的分类表缺席新随机段，实际 {peer_cats['acts']!r}")

        # ② 版本号推进 ⇒ 行为层缓存失效 ⇒ 兄弟库的随机池真的能掷到新段
        assert peer.playable_stamp > stamp_before, (
            "兄弟库的 playable_stamp 必须推进，否则装配层缓存不会失效")
        pool = behavior._categories(peer)
        assert LATE_ACT in pool["acts"], (
            f"兄弟库的随机动作池掷不到新段，实际 {pool['acts']!r}")
        assert LATE_CLICK in pool["clicks"]

        # ③ 预热名单读共享视图（priority 随共享视图刷新，兄弟库不必自己重算）
        assert LATE_CLICK in peer._priority_names()[0]
        assert LATE_CLICK in peer._shared.priority[0]

        # ④ 异素材目录的库不在同一份共享视图里：既不该被推送，也不该被改
        assert stranger.playable_stamp == stranger_stamp
        assert "click" not in stranger.folder_files

        # ⑤ 已收尾的兄弟库不再被推送：不抛异常、也不把它重新激活
        peer.shutdown()
        lib.rescan_frameseq()
        assert peer._shutdown is True
    finally:
        stranger.shutdown()
        peer.shutdown()
        lib.shutdown()
        app.processEvents()
