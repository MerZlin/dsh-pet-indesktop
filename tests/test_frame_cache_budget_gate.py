# -*- coding: utf-8 -*-
"""解码缓存预算跟着命中率走：没用的时候只留 3 MiB，证明有复用才放大到 48 MiB。

## 为什么

R3 实测（`evidence/45/r3-desktop-report.md` §6.8.3）：把字节上限从 3 MiB 提到 48 MiB
后，**8 宠**稳态命中率 41.4% → 57.2%、整树 CPU 103.7% → 100.1%，值得付这笔内存；
但**单宠**场景的复用距离是整圈素材（241 帧 ≫ 容量），实测命中率 0%，48 MiB 上限
会让表慢慢填满——单宠私有内存 95.1 → 141.8 MiB，换来 0% 命中。所以容量必须跟
自适应闸门联动：**命中真的发生**（闸门重开）才放大。

## 契约（逐条一个用例）

1. 连续未命中让闸门关闭后：表被清空，且生效上限降到休眠额度（3 MiB）；
2. 休眠期再来一次命中：上限回到开闸额度（48 MiB），此后才允许填大；
3. `configure(max_bytes=X)` 把"开闸额度"设成 X（休眠额度不变），且立即生效；
4. 任何时刻 `bytes <= max_bytes`（硬上界不会被放大/缩小打破）；
5. 休眠期试存只留 1 条，不会因为"曾经开过闸"把 48 MiB 慢慢填满。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QImage

from pet import frame_cache as fc

PM = QImage.Format.Format_ARGB32_Premultiplied


def _frame() -> QImage:
    img = QImage(640, 360, PM)
    img.fill(0x80123456)
    return img


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(fc, "ENABLED", True)
    monkeypatch.setattr(fc, "ADAPTIVE", True)
    fc.configure(max_entries=64, max_bytes=48 * 1024 * 1024)
    fc.clear()
    fc.reset_stats()
    yield
    fc.configure(max_entries=fc.MAX_ENTRIES, max_bytes=fc.BUDGET_OPEN_BYTES)
    fc.clear()
    fc.reset_stats()


def _miss_key(i: int):
    return (f"/material/frame_{i}.webp", 0)


def test_gate_close_shrinks_budget_and_clears():
    """0 命中到闸门关闭：清表 + 上限降到休眠额度。"""
    for i in range(fc.DISABLE_AFTER_MISSES + 2):
        fc.lookup(*_miss_key(i))
        fc.store(*_miss_key(i), _frame())

    stats = fc.stats()
    assert stats["gated"] is True
    assert stats["entries"] == 0, "闸门关闭必须清表"
    assert stats["max_bytes"] == fc.BUDGET_DORMANT_BYTES, (
        f"休眠态上限应为 {fc.BUDGET_DORMANT_BYTES}，实际 {stats['max_bytes']}")
    assert stats["bytes"] <= stats["max_bytes"]


def test_gate_reopen_restores_open_budget():
    """命中**攒够** ``OPEN_GROW_HITS`` 次之后才把额度放大回开闸值。

    一次偶发命中（单宠预热/切 clip 常见）只证明"曾经复用"，不足以付 48 MiB——
    实测单宠命中率 0.02% 却把表填满到 47.5 MiB。所以重开后先保持休眠额度，
    命中攒够才放大。
    """
    for i in range(fc.DISABLE_AFTER_MISSES + 2):
        fc.lookup(*_miss_key(i))
        fc.store(*_miss_key(i), _frame())
    assert fc.stats()["gated"] is True

    # 休眠期整圈再回来看同一帧：先攒够 PROBE_EVERY 次查询武装试存，再存那张，
    # 然后在 PROBE_WINDOW 内命中它 → 闸门重开
    key = _miss_key(0)
    for i in range(fc.PROBE_EVERY):
        fc.lookup(*_miss_key(1000 + i))
    fc.store(*key, _frame())
    hit = fc.lookup(*key)
    assert hit is not None, "试存后同一个键必须能查到（PROBE 窗口内）"

    stats = fc.stats()
    assert stats["gated"] is False, "命中后闸门必须重开"
    assert stats["max_bytes"] == fc.BUDGET_DORMANT_BYTES, (
        "一次命中还不足以放大额度")

    # 继续命中到 OPEN_GROW_HITS：额度才放大
    for _ in range(fc.OPEN_GROW_HITS + 1):
        fc.lookup(*key)
    stats = fc.stats()
    assert stats["max_bytes"] == 48 * 1024 * 1024, (
        f"攒够命中后额度应放大，实际 {stats['max_bytes']}")
    assert stats["bytes"] <= stats["max_bytes"]


def test_configure_sets_open_budget_only():
    """``configure(max_bytes=X)`` 改的是开闸额度，休眠额度不动。"""
    fc.configure(max_entries=8, max_bytes=16 * 1024 * 1024)
    assert fc.BUDGET_OPEN_BYTES == 16 * 1024 * 1024
    assert fc.BUDGET_DORMANT_BYTES == 3 * 1024 * 1024
    assert fc.stats()["max_bytes"] == 16 * 1024 * 1024


def test_bytes_never_exceed_max_bytes_under_churn():
    """连续写入大量不同帧：占用始终 ≤ 上限（硬上界）。"""
    for i in range(200):
        fc.lookup(*_miss_key(i))
        fc.store(*_miss_key(i), _frame())
        stats = fc.stats()
        assert stats["bytes"] <= stats["max_bytes"], stats
        assert stats["entries"] <= stats["max_entries"]


def test_dormant_probe_keeps_at_most_one_entry():
    """休眠期试存只挂一条，不会把 48 MiB 慢慢填满。"""
    for i in range(fc.DISABLE_AFTER_MISSES + 2):
        fc.lookup(*_miss_key(i))
        fc.store(*_miss_key(i), _frame())
    assert fc.stats()["gated"] is True

    for cycle in range(5):
        for i in range(fc.PROBE_EVERY):
            fc.lookup(*_miss_key(10_000 + cycle * 1000 + i))
        fc.store(*_miss_key(50_000 + cycle), _frame())
        assert fc.stats()["entries"] <= 1, fc.stats()
