# -*- coding: utf-8 -*-
"""C4（CPU 第四刀）：frame_cache 的**命中率自适应闸门**回归测试。

背景与判据（实测数字见 ``docs/PR-REPORT-CPU-CACHE-4-2026-10-31.md``）：
``store`` 单价 4.96 µs、命中省下的 ``QImage(path)`` 单价 2036 µs，所以命中率
只要 > 0.24% 就该继续入表；而**1 宠待机稳态命中率实测 0.0%（20 s / 474 次查，
0 命中）**——这时每帧先查再存（7.93 µs）是纯开销。3 宠同素材时会命中
（实测 7%–30%，取决于当时是不是同一段素材），所以**不能一刀切关掉复用层**：
闸门必须按命中率自己判。

本文件的用例就是该闸门的合同（每条都是先红后绿的那个"红"）：

1. 连续未命中到达预算 → **停止入表**（``store`` 恒 False，不再付记账/逐出/锁）；
2. 停止入表之后 LRU 被清空（占用归零，0 命中场景不再白占 2.7 MiB）+ 休眠期
   ``lookup`` **连键都不规范化**（``_key`` 一次都不调）；
3. 休眠期按 ``PROBE_EVERY`` 试存一张；试存之后只要命中一次，闸门**立刻重开**
   （3 宠场景的"重新对齐"必须被认出来，否则白丢 2 ms 解码）；
4. 命中率高的负载（3 宠同素材）**永远不被关**——这条是"3 宠不被拖慢"的守卫；
5. ``ADAPTIVE = False`` 时逐调用等于老行为（A/B 与回退用）；
6. 关闭态（``ENABLED = False``）与闸门互不影响。
"""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet import frame_cache
from pet import perf_stats

app = QApplication.instance() or QApplication([])

FRAME_W, FRAME_H = 32, 24


def _patterned(seed: int = 0) -> QImage:
    img = QImage(FRAME_W, FRAME_H, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    for y in range(4):
        for x in range(4):
            img.setPixel(x, y, (0xFF << 24) | ((seed * 40) << 16) | 0x3366)
    return img


@pytest.fixture(autouse=True)
def _gate_state():
    """每个用例前后：开关/上限/闸门都回默认，表清空、计数归零。

    ``PET_TEST_FRAME_CACHE_ADAPTIVE=0`` 把闸门钉成"关"（= 接入闸门之前的行为），
    用来做**反向自检**：那几条闸门用例必须在老行为下变红，否则它们测的是空气。
    """
    forced = os.environ.get("PET_TEST_FRAME_CACHE_ADAPTIVE", "")
    adaptive = forced.strip().lower() not in {"0", "false", "off", "no"}
    saved = (frame_cache.ENABLED, frame_cache.ADAPTIVE,
             frame_cache.MAX_ENTRIES, frame_cache.MAX_BYTES)
    frame_cache.ENABLED = True
    frame_cache.ADAPTIVE = adaptive
    frame_cache.configure(max_entries=8, max_bytes=4 * 1024 * 1024)
    frame_cache.reset_stats()
    perf_stats.disable()
    perf_stats.reset()
    yield
    perf_stats.disable()
    perf_stats.reset()
    (frame_cache.ENABLED, frame_cache.ADAPTIVE,
     entries, nbytes) = saved
    frame_cache.configure(max_entries=entries, max_bytes=nbytes)
    frame_cache.clear()
    frame_cache.reset_stats()


def _drive_misses(tmp_path: Path, count: int) -> None:
    """制造 count 次**必然未命中**的查询（每个 key 都是新的、从没入过表）。"""
    for i in range(count):
        assert frame_cache.lookup(tmp_path / f"miss_{i}.webp", 0) is None


def _store(key_path: Path, index: int = 0, seed: int = 0) -> bool:
    return frame_cache.store(key_path, index, _patterned(seed))


# ============================================== 1. 连续未命中 → 停止入表
def test_zero_hit_workload_stops_storing_after_budget(tmp_path):
    """0 命中负载跑满预算后，``store`` 不再做任何事（返回 False、不入表）。"""
    assert frame_cache.DISABLE_AFTER_MISSES > 0, "预算必须是正数"
    _drive_misses(tmp_path, frame_cache.DISABLE_AFTER_MISSES - 1)
    # 预算没跑满：照常入表
    assert _store(tmp_path / "a.webp") is True, "预算没跑满前不该提前停表"
    assert frame_cache.stats()["entries"] == 1

    _drive_misses(tmp_path, frame_cache.DISABLE_AFTER_MISSES)
    stat = frame_cache.stats()
    assert stat["gated"] is True, f"连续未命中跑满预算后闸门该关上：{stat}"
    assert stat["entries"] == 0, "关闸要顺带把表清空（0 命中场景不白占内存）"
    admitted_before = stat["admitted"]

    # 关闸之后不付"每帧入表"的钱：连续 8 次 store 最多放行 1 次（试存），其余全省。
    # 为什么不是"恒 False"：休眠期按 PROBE_EVERY 武装的那一次试存必须真入表，
    # 否则永远测不出"命中又回来了"（见模块头状态机）。
    results = [_store(tmp_path / f"b{i}.webp") for i in range(8)]
    assert sum(results) <= 1, f"关闸后只有试存能入表，实测放行了 {sum(results)} 次"
    assert results[-1] is False and results[-2] is False, "后两次必须是早退（False）"
    stat = frame_cache.stats()
    assert stat["admitted"] - admitted_before <= 1, "关闸后 admittances 必须停在试存级别"
    assert stat["entries"] <= 1, f"关闸后表里最多留试存那一条：{stat}"


def test_gated_lookup_does_not_even_normalize_the_key(tmp_path, monkeypatch):
    """休眠期 lookup 连键都不规范化（这是"不付钱"的关键：2.98 µs → 0.2 µs）。"""
    _drive_misses(tmp_path, frame_cache.DISABLE_AFTER_MISSES)
    assert frame_cache.stats()["gated"] is True

    calls = {"n": 0}
    real_key = frame_cache._key

    def counting_key(path, index):
        calls["n"] += 1
        return real_key(path, index)

    monkeypatch.setattr(frame_cache, "_key", counting_key)
    for i in range(frame_cache.PROBE_EVERY - 1):
        assert frame_cache.lookup(tmp_path / f"dormant_{i}.webp", 0) is None
    assert calls["n"] == 0, f"休眠期不该规范化键（调了 {calls['n']} 次）"
    assert frame_cache.stats()["bypass_lookups"] >= frame_cache.PROBE_EVERY - 1


# ============================================== 2. 试存 → 命中 → 闸门重开
def test_probe_store_that_hits_reopens_the_gate(tmp_path):
    """休眠期按 ``PROBE_EVERY`` 试存一张；同键再来一次（命中）→ 闸门重开。"""
    _drive_misses(tmp_path, frame_cache.DISABLE_AFTER_MISSES)
    assert frame_cache.stats()["gated"] is True

    # 休眠 PROBE_EVERY 次 → 下一次 store 变"试存"
    for i in range(frame_cache.PROBE_EVERY):
        frame_cache.lookup(tmp_path / f"dormant_{i}.webp", 0)
    probe_path = tmp_path / "probe.webp"
    assert _store(probe_path) is True, "试存必须真的入表（否则永远测不到命中）"
    assert frame_cache.stats()["gated"] is True, "试存本身不该重开闸门"

    # 同键再来一次 = 命中 → 重开
    img = frame_cache.lookup(probe_path, 0)
    assert img is not None, "试存的条目必须能被查到（否则命中永远测不出来）"
    stat = frame_cache.stats()
    assert stat["gated"] is False, f"命中一次就该重开闸门：{stat}"
    assert stat["gate_opens"] >= 1
    # 重开之后恢复"正常入表"
    assert _store(tmp_path / "after.webp") is True


def test_probe_that_never_hits_goes_back_to_dormant(tmp_path):
    """试存之后 PROBE_WINDOW 次都没人回来看 → 回到休眠（不长期挂着热路径）。"""
    _drive_misses(tmp_path, frame_cache.DISABLE_AFTER_MISSES)
    for i in range(frame_cache.PROBE_EVERY):
        frame_cache.lookup(tmp_path / f"d{i}.webp", 0)
    assert _store(tmp_path / "probe.webp") is True
    # 试存之后连续未命中 PROBE_WINDOW 次 → 条目被丢掉、回到休眠
    for i in range(frame_cache.PROBE_WINDOW):
        assert frame_cache.lookup(tmp_path / f"p{i}.webp", 0) is None
    stat = frame_cache.stats()
    assert stat["gated"] is True
    assert stat["entries"] == 0, f"试存窗口过期后条目该丢：{stat}"


# ============================================== 3. 有命中的负载永不被关（3 宠守卫）
def test_hit_heavy_workload_is_never_gated(tmp_path):
    """3 宠同素材那种"一直有命中"的负载：跑再多轮也不许关闸。

    这条是"3 宠场景不被拖慢"的机器守卫：一轮 = 存一次 + 查两次（一次命中、
    一次别的键未命中），未命中数永远攒不到预算。
    """
    path = tmp_path / "shared.webp"
    assert _store(path) is True
    rounds = (frame_cache.DISABLE_AFTER_MISSES // 3) + 200
    for i in range(rounds):
        assert frame_cache.lookup(path, 0) is not None, f"第 {i} 轮该命中"
        assert frame_cache.lookup(tmp_path / f"other_{i}.webp", 0) is None
        assert _store(path, 0, i % 4) is True, f"第 {i} 轮必须还能入表"
        stat = frame_cache.stats()
        assert stat["gated"] is False, f"第 {i} 轮不该关闸：{stat}"
        assert stat["gate_closes"] == 0


def test_gate_does_not_change_hit_rate_semantics(tmp_path):
    """闸门只改"要不要入表"，绝不改"命中返回什么"：命中仍是同一张图。"""
    path = tmp_path / "same.webp"
    img = _patterned(3)
    assert frame_cache.store(path, 0, img) is True
    got = frame_cache.lookup(path, 0)
    assert got is not None
    assert bytes(got.constBits()) == bytes(img.constBits())


# ============================================== 4. 开关 / A-B
def test_adaptive_off_restores_always_store(tmp_path):
    """``ADAPTIVE = False``：0 命中负载照旧入表（= 接入闸门之前的行为）。"""
    frame_cache.ADAPTIVE = False
    _drive_misses(tmp_path, frame_cache.DISABLE_AFTER_MISSES * 2)
    assert frame_cache.stats()["gated"] is False
    assert _store(tmp_path / "still.webp") is True
    assert frame_cache.stats()["entries"] == 1


def test_disabled_cache_ignores_gate(tmp_path):
    """``ENABLED = False`` 时闸门完全不参与（两个开关互不影响）。"""
    frame_cache.ENABLED = False
    _drive_misses(tmp_path, frame_cache.DISABLE_AFTER_MISSES * 2)
    stat = frame_cache.stats()
    assert stat["gated"] is False, "关闭态不该记闸门状态"
    assert stat["hits"] == 0 and stat["misses"] == 0
    assert _store(tmp_path / "x.webp") is False


def test_reset_and_configure_reopen_the_gate(tmp_path):
    """``reset_stats()`` / ``configure()`` 是口径边界：闸门必须回到"开"。"""
    _drive_misses(tmp_path, frame_cache.DISABLE_AFTER_MISSES)
    assert frame_cache.stats()["gated"] is True
    frame_cache.reset_stats()
    assert frame_cache.stats()["gated"] is False
    _drive_misses(tmp_path, frame_cache.DISABLE_AFTER_MISSES)
    assert frame_cache.stats()["gated"] is True
    frame_cache.configure(max_entries=8, max_bytes=4 * 1024 * 1024)
    assert frame_cache.stats()["gated"] is False
    assert _store(tmp_path / "y.webp") is True


def test_gate_adds_no_threads_and_no_new_modules():
    """闸门不许引入线程/定时器/Qt 依赖（复用层仍是纯表 + 一把锁）。"""
    import threading

    before = threading.active_count()
    source = (Path(__file__).resolve().parents[1] / "pet/frame_cache.py").read_text(
        encoding="utf-8")
    for forbidden in ("QThread", "QTimer", "threading.Thread", "QObject", "Signal"):
        assert forbidden not in source, f"复用层不得引入 {forbidden}"
    assert threading.active_count() == before
