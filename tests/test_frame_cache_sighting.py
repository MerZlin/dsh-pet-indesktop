# -*- coding: utf-8 -*-
"""关闸期的复用目击（``SIGHT_RING``）：证据必须过期、必须被锁住、而且不能把
"重复但不稳定"读成"稳定复用"。

## 为什么

D3.1b 修自锁时给 DORMANT 期加了一张"只存键"的环表：同一键在 ≤``SIGHT_RING``
次解码内再出现 = 一次"复用目击"，攒够 ``OPEN_GROW_HITS`` 次就重开闸门并**一步**
把额度放大到 48 MiB。自锁确实没了，但目击有两条口子（Astra 终审）：

1. **证据不过期、不按解码距离淘汰**：``_sight_hits`` 只增不减，累计到阈值就放大
   额度。于是"重复但不稳定"的轨迹——几段短促重复，中间夹着几百次无关解码——
   攒一会儿也能把 48 MiB 撑开，而那时根本没有可服务的复用。
2. **环表与计数没有锁**：``_sight_touch`` 在多个预取线程/预热线程下同时动
   ``deque`` + ``set`` + 计数，三者可能互相不一致（环里有、集合里没有）。

## 契约（逐条一个用例）

1. 稳定复用（两只宠同素材、错开几帧）⇒ 攒够目击 ⇒ 额度放大到 48 MiB；
2. 重复但不稳定（每段重复之间夹大段无关解码）⇒ 目击随解码距离过期 ⇒ 额度**不动**；
3. 目击证据本身按解码距离过期：``SIGHT_WINDOW`` 个解码没再重复就清零；
4. 目击环确实被锁保护（别的线程持锁时它必须等）；
5. 并发下环与集合始终一致，且任何时刻 ``bytes <= max_bytes``（上界仍 ≤ 48 MiB）。
"""
from __future__ import annotations

import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QImage

from pet import frame_cache as fc

PM = QImage.Format.Format_ARGB32_Premultiplied
OPEN_BUDGET = 48 * 1024 * 1024


def _frame() -> QImage:
    img = QImage(640, 360, PM)
    img.fill(0x80123456)
    return img


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(fc, "ENABLED", True)
    monkeypatch.setattr(fc, "ADAPTIVE", True)
    fc.configure(max_entries=64, max_bytes=OPEN_BUDGET)
    fc.clear()
    fc.reset_stats()
    yield
    fc.configure(max_entries=64, max_bytes=OPEN_BUDGET)
    fc.clear()
    fc.reset_stats()


def _key(material: str, index: int):
    return (f"/material/{material}_f{index:04d}.webp", 0)


def _decode(material: str, index: int) -> None:
    """一次"真解码"：关闸期只有 ``store`` 会走目击路径（``lookup`` 完全绕过）。"""
    fc.store(*_key(material, index), _frame())


def _close_gate() -> None:
    """把闸门关掉（连续未命中到 ``DISABLE_AFTER_MISSES``）。"""
    for i in range(fc.DISABLE_AFTER_MISSES + 2):
        fc.lookup(*_key("churn", i))
        _decode("churn", i)
    assert fc.stats()["gated"] is True, "前置：闸门必须已关"


def test_stable_reuse_across_pets_opens_the_budget():
    """正例：两只宠错开两帧播同一段素材 ⇒ 每次解码都是短距目击 ⇒ 额度放大。

    这是 48 MiB 档存在的理由（8 宠实测命中率 41.4% → 57.2%），所以"稳定复用不
    该被新判据挡掉"必须是一条可执行断言，而不是注释里的承诺。
    """
    _close_gate()
    for _cycle in range(8):
        for i in range(12):
            _decode("idle", i)          # 宠 A 解这一帧
            _decode("idle", i)          # 宠 B 两拍后回来要同一帧
        assert fc.stats()["bytes"] <= fc.stats()["max_bytes"]

    stats = fc.stats()
    assert stats["gate_opens"] >= 1, f"稳定复用必须重开闸门：{stats}"
    assert stats["max_bytes"] == OPEN_BUDGET, (
        f"攒够目击后额度应放大到 {OPEN_BUDGET}，实际 {stats['max_bytes']}")
    assert stats["bytes"] <= stats["max_bytes"]
    assert stats["max_bytes"] <= OPEN_BUDGET


def test_repeated_but_unstable_reuse_must_not_raise_the_budget():
    """反例：短促重复 + 大段无关解码 ⇒ 目击过期 ⇒ 额度**不放大**。

    轨迹：每轮「16 帧解两遍（16 次短距目击）+ 200 次无关解码」，跑 8 轮。
    总目击 128 次 > ``OPEN_GROW_HITS``，但任何 ``SIGHT_WINDOW`` 窗口内都不够——
    这正是"重复但不稳定"：每一段重复都发生在很久以前，中间没有可服务的复用。
    旧实现按 lifetime 累加，第 4 轮就把额度撑开。
    """
    _close_gate()
    for _cycle in range(8):
        for i in range(16):
            _decode("burst", i)
        for i in range(16):
            _decode("burst", i)         # 短距重复：16 次目击
        for i in range(200):
            _decode(f"unrelated{_cycle}", i)
        assert fc.stats()["bytes"] <= fc.stats()["max_bytes"]

    stats = fc.stats()
    assert stats["max_bytes"] == fc.BUDGET_DORMANT_BYTES, (
        f"偶发重复不得放大额度，实际 {stats['max_bytes']}（gated={stats['gated']}，"
        f"sight_hits={stats['sight_hits']}）")
    assert stats["bytes"] <= stats["max_bytes"]


def test_sighting_evidence_expires_by_decode_distance():
    """证据按解码距离过期：``SIGHT_WINDOW`` 个解码内没再重复 ⇒ 清零。"""
    _close_gate()
    for i in range(16):
        _decode("burst", i)
    for i in range(16):
        _decode("burst", i)
    seen = fc.stats()["sight_hits"]
    assert seen == 16, f"一次整圈重复应记 16 次目击，实际 {seen}"

    for i in range(fc.SIGHT_WINDOW + 8):
        _decode("drift", i)
    assert fc.stats()["sight_hits"] == 0, (
        "超过 SIGHT_WINDOW 次解码没有复现，目击证据必须过期")


def test_sight_ring_is_guarded_by_a_lock():
    """目击环与计数必须被一把锁保护：别的线程持锁时 ``_sight_touch`` 必须等。

    直接证明"它拿了锁"，而不是靠并发压测碰运气：持锁期间工作线程的写入不能落地，
    放锁后必须落地。
    """
    lock = getattr(fc, "_SIGHT_LOCK", None)
    assert lock is not None, "目击环没有锁（deque/set/计数三者会被并发写坏）"
    _close_gate()

    started = threading.Event()
    done = threading.Event()

    def worker() -> None:
        started.set()
        fc._sight_touch(*_key("locked", 0))
        done.set()

    thread = threading.Thread(target=worker, daemon=True)
    with lock:
        thread.start()
        assert started.wait(5.0), "工作线程没有起来"
        blocked = not done.wait(0.2)
    thread.join(5.0)
    assert blocked, "持锁期间 _sight_touch 竟然写进去了：它没有拿锁"
    assert done.is_set(), "放锁后 _sight_touch 必须完成（不能死锁）"


def test_ring_and_set_stay_consistent_under_concurrency():
    """并发下环与集合始终一致，且环长不超过 ``SIGHT_RING``。"""
    _close_gate()
    errors: list[BaseException] = []

    def worker(worker_id: int) -> None:
        try:
            for i in range(400):
                _decode(f"t{worker_id}", i)
                # 混入重复键：让"命中记数"和"入环/淘汰"两条分支同时被压到
                _decode(f"t{worker_id}", i // 2)
        except BaseException as exc:       # noqa: BLE001 - 线程里的异常要带回主线程
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30.0)
    assert not errors, errors
    assert len(fc._SIGHT_RING) == len(fc._SIGHT_SET), (
        f"环与集合不一致：ring={len(fc._SIGHT_RING)} set={len(fc._SIGHT_SET)}")
    assert len(fc._SIGHT_RING) <= fc.SIGHT_RING
    stats = fc.stats()
    assert stats["bytes"] <= stats["max_bytes"]
    assert stats["max_bytes"] <= OPEN_BUDGET
