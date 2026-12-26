# -*- coding: utf-8 -*-
"""B8 会话异步写盘回归测试。

同步点一律用 flush()/close()（确定性），不用 sleep 猜时序。
每个用例结束 close_all_writers() 清注册表，避免测试间共享 worker。
"""
from __future__ import annotations

import json
import os
import threading
import time

import pytest

from pet.chat import session_store as ss
from pet.chat.models import ChatMessage


@pytest.fixture()
def store(tmp_path):
    yield ss.SessionStore(tmp_path), tmp_path
    ss.close_all_writers()


def _make_session(store, sid="s1", text="你好"):
    session = store.create("shenshen", "p1", "sys")
    session.session_id = sid
    session.messages.append(ChatMessage("user", text))
    return session


def test_save_flush_load_roundtrip(store):
    st, tmp = store
    session = _make_session(st)
    assert st.save(session) is True
    assert st.flush() is True
    path = tmp / "sessions" / "shenshen" / "s1.json"
    assert path.is_file()
    loaded = st.load("s1", "shenshen")
    assert loaded is not None and loaded.session_id == "s1"


def test_read_through_pending_without_flush(store):
    """保存后不 flush 也能 load 到（read-your-writes，对齐旧同步语义）。"""
    st, _ = store
    session = _make_session(st)
    assert st.save(session) is True
    loaded = st.load("s1", "shenshen")
    assert loaded is not None and loaded.session_id == "s1"


def test_coalescing_keeps_latest_snapshot(store):
    """同会话连续保存只落最新快照（流式 delta 合并）。"""
    st, tmp = store
    session = _make_session(st)
    st.save(session)
    session.messages.append(ChatMessage("assistant", "旧"))
    st.save(session)
    session.messages.append(ChatMessage("assistant", "新"))
    st.save(session)
    assert st.flush() is True
    raw = json.loads((tmp / "sessions" / "shenshen" / "s1.json").read_text("utf-8"))
    texts = [m.get("content") for m in raw.get("messages", [])]
    assert "新" in texts


def test_delete_then_save_and_save_then_delete(store):
    st, tmp = store
    path = tmp / "sessions" / "shenshen" / "s1.json"
    session = _make_session(st)
    st.save(session)
    assert st.flush() is True
    assert path.is_file()
    assert st.delete(session) is True
    assert st.flush() is True
    assert not path.exists()
    assert st.load("s1", "shenshen") is None
    # 删除后同 key 再保存：最终状态是存在
    st.save(session)
    assert st.flush() is True
    assert path.is_file()


def test_pending_delete_hides_from_load_and_list(store):
    st, _ = store
    session = _make_session(st)
    st.save(session)
    assert st.flush() is True
    st.delete(session)
    # 未 flush：读穿 pending，删除已生效
    assert st.load("s1", "shenshen") is None
    assert all(x.session_id != "s1" for x in st.list("shenshen"))


def test_pending_save_shows_in_list(store):
    st, _ = store
    session = _make_session(st)
    st.save(session)
    ids = [x.session_id for x in st.list("shenshen")]
    assert "s1" in ids


def test_flush_reports_write_failure_once(store):
    """写失败必须让 flush 返回 False，且失败被上报一次后清零。"""
    st, tmp = store
    blocker = tmp / "sessions" / "shenshen" / "s1.json"
    blocker.mkdir(parents=True)  # 目标路径是目录 → os.replace 必失败
    session = _make_session(st)
    assert st.save(session) is True
    assert st.flush() is False   # 诚实：没写上就是 False
    assert st.flush() is True    # 失败已上报过一次，队列已空
    blocker.rmdir()


def test_transient_replace_lock_is_retried(store, monkeypatch):
    """CI(windows-latest) 实录：刚落盘的目标文件被瞬时占用（Defender/索引
    服务扫描，WinError 5 → PermissionError）时，_atomic_write 必须有界退避
    重试骑过瞬时锁。否则 writer 把失败计入 flush，close 路径误报 False。"""
    st, tmp = store
    session = _make_session(st)
    target = tmp / "sessions" / "shenshen" / "s1.json"
    real_replace = os.replace
    injected = {"n": 0}

    def flaky_replace(src, dst):
        if str(dst) == str(target) and injected["n"] == 0:
            injected["n"] += 1
            raise PermissionError(5, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    assert st.save(session) is True
    assert st.flush() is True              # 瞬时锁被骑过：不算写失败
    assert injected["n"] == 1              # 确实注入过一次瞬时锁
    assert target.is_file()
    assert ss.close_all_writers() is True


def test_close_sticky_and_rejects_late_save(store):
    st, tmp = store
    blocker = tmp / "sessions" / "shenshen" / "s1.json"
    blocker.mkdir(parents=True)
    session = _make_session(st)
    st.save(session)
    assert ss.close_all_writers() is False  # 第一次 close 吃到失败
    blocker.rmdir()
    # close 结果粘滞：同一批 writer 再 close 不会反转成 True
    # （close_all 已清注册表，这里直接验单 writer 的粘滞）
    st2 = ss.SessionStore(tmp)
    session2 = _make_session(st2, sid="s2")
    assert st2.save(session2) is True
    w = ss._registry.get_writer(st2.root)
    assert w.close() is True
    assert w.close() is True          # 幂等
    assert st2.save(session2) is False  # 关闭后拒绝可观测


def test_close_all_then_fresh_writer_works(store):
    st, tmp = store
    session = _make_session(st)
    st.save(session)
    assert ss.close_all_writers() is True
    st2 = ss.SessionStore(tmp)
    session2 = _make_session(st2, sid="s2")
    assert st2.save(session2) is True
    assert st2.flush() is True
    assert (tmp / "sessions" / "shenshen" / "s2.json").is_file()


def test_corrupt_file_still_quarantined(store):
    """既有的损坏文件隔离行为不回归。"""
    st, tmp = store
    bad = tmp / "sessions" / "shenshen"
    bad.mkdir(parents=True)
    (bad / "bad.json").write_text("{oops", encoding="utf-8")
    assert st.load("bad", "shenshen") is None
    assert list(bad.glob("*.corrupt-*.json"))


def test_close_drains_accepted_ops_before_shutdown(store):
    """close 屏障：先关入口再排空——已接受的提交必须全部落盘。"""
    st, tmp = store
    session = _make_session(st)
    assert st.save(session) is True
    assert ss.close_all_writers() is True
    assert (tmp / "sessions" / "shenshen" / "s1.json").is_file()


def test_close_total_blocking_time_bounded_by_timeout(tmp_path, monkeypatch):
    """P2：close(timeout) 的实际上界必须等于 timeout——flush 耗尽 deadline 后
    join 不得再额外阻塞（旧实现固定 join(5.0)，close(0.3) 实际约 5.3s；
    close(10) 约 15s，close_all 多 root 逐个关闭还会继续累加）。

    卡住的写盘必须**构造期注入**（`_WriterRegistry(writer_factory=...)`）：
    worker 被唤醒就立刻落盘、没有批延迟，若先 save 再替换模块全局
    `_atomic_write`，CI 高负载下 worker 可能已用原函数写完并清空待写项，
    本用例就会误报「卡住的写盘未在时限内开始」。构造期注入保证第一次写盘
    就是被卡住的那一次，无时序假设（2026-09-10 用抢占窗口确定性复现过）。
    """
    entered = threading.Event()
    release = threading.Event()
    orig_write = ss._atomic_write

    def stuck_write(path, payload):
        entered.set()
        assert release.wait(timeout=10.0), "测试释放信号未到达"
        return orig_write(path, payload)

    # 独立注册表 + 构造期注入写盘实现：本用例不与其它测试共享 writer
    monkeypatch.setattr(
        ss,
        "_registry",
        ss._WriterRegistry(lambda root: ss._AsyncWriter(root, write=stuck_write)),
    )

    st = ss.SessionStore(tmp_path)
    session = _make_session(st, sid="s-block")
    assert st.save(session) is True
    w = ss._registry.get_writer(st.root)
    assert w is not None

    # 必须等 worker 确实进入卡住的写盘再 close——否则 CI 高负载下 close
    # 可能在 worker 开工前返回 True（竞态，CI macOS 实测踩中）
    assert entered.wait(timeout=5.0), "卡住的写盘未在时限内开始"
    start = time.monotonic()
    ok = w.close(timeout=0.3)
    elapsed = time.monotonic() - start
    assert ok is False, "worker 未在 deadline 内落盘，close 必须诚实返回 False"
    assert elapsed < 1.5, f"close(0.3) 实际阻塞 {elapsed:.2f}s（join 必须计入同一 deadline）"

    # 放行卡住的写盘，让 worker 正常收尾（避免泄漏/teardown 竞态）
    release.set()
    w._thread.join(timeout=5.0)
    assert not w._thread.is_alive()
    # 粘滞语义不变：已关闭的 writer 再 close 返回同一结果、不再阻塞
    start = time.monotonic()
    assert w.close(timeout=0.3) is False
    assert time.monotonic() - start < 0.5


def test_permanent_shutdown_rejects_new_writers(store):
    """permanent 关闭后不再创建新 writer，save 被拒绝且可观测。"""
    st, _ = store
    session = _make_session(st)
    st.save(session)
    assert ss.close_all_writers(permanent=True) is True
    try:
        st2 = ss.SessionStore(_)
        assert st2.save(_make_session(st2, sid="s9")) is False
        assert ss._registry.get_writer(st2.root) is None  # 没有偷偷重建 writer
    finally:
        ss.reset_writers_for_tests()  # 复位全局屏障，不影响后续测试


def test_concurrent_submit_during_close(store):
    """close 进行中迟到的提交被拒绝而不是进入双 writer。"""
    st, _ = store
    session = _make_session(st)
    st.save(session)
    w = ss._registry.get_writer(st.root)
    assert w is not None
    with w._cond:
        w._closing = True  # 模拟关闭屏障已落下
    assert st.save(session) is False


def test_close_all_rejects_new_writers_during_close_window(store):
    """全审 P3-5：close_all 逐个关闭旧 writer 的窗口期内，save 不得新建
    同 root writer（双 writer 竞态）——「关闭中」标志下被拒绝且可观测；
    close 完成后标志复位，后续提交自然重建新 writer。"""
    st, tmp = store
    session = _make_session(st)
    assert st.save(session) is True
    assert ss._registry.get_writer(st.root) is not None
    # 模拟 close_all 已清表、正在逐个 close 旧 writer 的中间窗口态：
    # 锁内 _closing 已置位 + 注册表已清空（等价 close_all 的临界状态）。
    with ss._registry._lock:
        ss._registry._closing = True
        ss._registry._writers.clear()
    try:
        assert st.save(session) is False                       # 拒绝可观测
        assert ss._registry.get_writer(st.root) is None        # 没有偷偷重建
        assert st.flush() is True                              # 无 writer 时 flush 无事可等
    finally:
        with ss._registry._lock:
            ss._registry._closing = False
    # 标志复位（close 完成）后：同 root 可正常重建新 writer
    assert st.save(session) is True
    assert ss._registry.get_writer(st.root) is not None
    # CI 高负载下 writer 收尾可能超过默认 10s（跨测试残留 writer 一并
    # 参与全局关闭）——本断言验证「能干净关闭」而非「10s 内关闭」
    assert ss.close_all_writers(timeout=30.0) is True
    assert (tmp / "sessions" / "shenshen" / "s1.json").is_file()


def test_concurrent_save_during_close_all_is_rejected(store, monkeypatch):
    """全审 P3-5 真实线程竞争：close_all 进行中（旧 writer 未关完）的并发
    save 被拒绝，注册表不重建 writer；close 完成后可正常重建。"""
    st, tmp = store
    session = _make_session(st)
    assert st.save(session) is True
    w = ss._registry.get_writer(st.root)
    assert w is not None

    entered = threading.Event()
    release = threading.Event()
    orig_close = ss._AsyncWriter.close

    def slow_close(self, timeout=10.0):
        entered.set()
        assert release.wait(timeout=5.0), "测试释放信号未到达"
        return orig_close(self, timeout=timeout)

    monkeypatch.setattr(ss._AsyncWriter, "close", slow_close)

    results = {}

    def closer():
        results["close"] = ss.close_all_writers()

    t = threading.Thread(target=closer, name="test-close-all")
    t.start()
    assert entered.wait(timeout=5.0), "close_all 未进入旧 writer 关闭循环"
    # 此刻 close_all 已清表并置 _closing，正在等旧 writer 关完：
    # 并发 save 必须被拒绝，且不得新建同 root writer。
    assert st.save(session) is False
    assert ss._registry.get_writer(st.root) is None
    release.set()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert results["close"] is True
    # 关闭完成后（标志复位）：重建新 writer 正常工作
    assert st.save(session) is True
    assert st.flush() is True
    assert (tmp / "sessions" / "shenshen" / "s1.json").is_file()


def test_overlapping_close_all_keeps_barrier_until_last_closer_finishes(store, monkeypatch):
    """B9 复审 P2：两个 close_all 重叠时，先进入的 close_all 仍在锁外逐个
    关闭旧 writer，后进入的 close_all 不得提前复位「关闭中」屏障——否则
    writer_for 会在旧 writer 未关完时新建同 root writer（双 writer 竞态，
    正是全审 P3-5 要封的窗口）。屏障必须保持到最后一个关闭者完成。"""
    st, tmp = store
    session = _make_session(st)
    assert st.save(session) is True
    w = ss._registry.get_writer(st.root)
    assert w is not None

    entered = threading.Event()
    release = threading.Event()
    orig_close = ss._AsyncWriter.close

    def slow_close(self, timeout=10.0):
        entered.set()
        assert release.wait(timeout=5.0), "测试释放信号未到达"
        return orig_close(self, timeout=timeout)

    monkeypatch.setattr(ss._AsyncWriter, "close", slow_close)

    results = {}

    def closer(tag):
        results[tag] = ss.close_all_writers()

    t1 = threading.Thread(target=closer, args=("c1",), name="test-close-all-1")
    t1.start()
    assert entered.wait(timeout=5.0), "第一个 close_all 未进入关闭循环"
    # 第二个 close_all 重叠进入：注册表已被第一个清空，它很快返回；
    # 但绝不能复位「关闭中」屏障（第一个仍在锁外关闭旧 writer）。
    t2 = threading.Thread(target=closer, args=("c2",), name="test-close-all-2")
    t2.start()
    t2.join(timeout=5.0)
    assert not t2.is_alive()
    # 第一个 close_all 仍未完成：屏障必须依然生效
    assert st.save(session) is False
    assert ss._registry.get_writer(st.root) is None
    assert ss._registry._closing is True
    release.set()
    t1.join(timeout=5.0)
    assert not t1.is_alive()
    assert results == {"c1": True, "c2": True}
    # 全部关闭完成后屏障复位：同 root 可正常重建新 writer
    assert st.save(session) is True
    assert st.flush() is True
    assert (tmp / "sessions" / "shenshen" / "s1.json").is_file()


def test_permanent_close_concurrent_with_reset_keeps_barrier(store, monkeypatch):
    """B9 R2 P1：`reset_for_tests()` 与 permanent close 并发交错时，永久关闭
    屏障（应用退出路径）权威——测试重置不得把 `_shutdown` 清掉。

    竞态窗口：permanent close 线程先把 `_shutdown` 置 True 并在锁外逐个
    关闭旧 writer；若此时 reset 的 finally 无条件 `_shutdown = False`，
    即使永久关闭已经完成，writer_for 也会重新允许创建 writer。"""
    st, tmp = store
    session = _make_session(st)
    assert st.save(session) is True
    w = ss._registry.get_writer(st.root)
    assert w is not None

    entered = threading.Event()
    release = threading.Event()
    orig_close = ss._AsyncWriter.close

    def slow_close(self, timeout=10.0):
        entered.set()
        assert release.wait(timeout=5.0), "测试释放信号未到达"
        return orig_close(self, timeout=timeout)

    monkeypatch.setattr(ss._AsyncWriter, "close", slow_close)

    results = {}

    def closer():
        results["close"] = ss.close_all_writers(permanent=True)

    t = threading.Thread(target=closer, name="test-perm-close")
    t.start()
    assert entered.wait(timeout=5.0), "permanent close 未进入旧 writer 关闭循环"
    # permanent close 已置位 _shutdown 并在锁外关闭旧 writer：
    # 并发 reset 不得清掉退出屏障（即使 permanent close 随后完成）。
    ss.reset_writers_for_tests()
    release.set()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert results["close"] is True
    # 权威规则：与 permanent close 交错的 reset 保留屏障
    assert ss._registry._shutdown is True
    assert ss._registry.get_writer(st.root) is None
    assert st.save(session) is False
    # 顺序复位（测试隔离契约，无并发永久关闭在飞）：显式再 reset 可恢复
    ss.reset_writers_for_tests()
    assert ss._registry._shutdown is False
    assert st.save(session) is True
    assert st.flush() is True
    assert (tmp / "sessions" / "shenshen" / "s1.json").is_file()


def test_permanent_close_started_during_reset_keeps_barrier(store, monkeypatch):
    """B9 R2 P1 变体：reset 进行中（正关闭旧 writer）才发起 permanent close——
    reset 结束时的清理不得清掉随后置位的 `_shutdown`（代次已前进）。"""
    st, tmp = store
    session = _make_session(st)
    assert st.save(session) is True
    w = ss._registry.get_writer(st.root)
    assert w is not None

    entered = threading.Event()
    release = threading.Event()
    orig_close = ss._AsyncWriter.close

    def slow_close(self, timeout=10.0):
        entered.set()
        assert release.wait(timeout=5.0), "测试释放信号未到达"
        return orig_close(self, timeout=timeout)

    monkeypatch.setattr(ss._AsyncWriter, "close", slow_close)

    def resetter():
        ss.reset_writers_for_tests()

    t = threading.Thread(target=resetter, name="test-reset")
    t.start()
    assert entered.wait(timeout=5.0), "reset 未进入旧 writer 关闭循环"
    # reset 在飞（正关闭旧 writer）：此刻发起 permanent close
    assert ss.close_all_writers(permanent=True) is True
    release.set()
    t.join(timeout=5.0)
    assert not t.is_alive()
    # reset 期间发起了 permanent close：屏障必须保留
    assert ss._registry._shutdown is True
    assert ss._registry.get_writer(st.root) is None
    assert st.save(session) is False
    # 顺序复位（测试隔离契约）：显式再 reset 可恢复
    ss.reset_writers_for_tests()
    assert ss._registry._shutdown is False
    assert st.save(session) is True
    assert st.flush() is True
    assert (tmp / "sessions" / "shenshen" / "s1.json").is_file()


def test_pending_snapshot_orders_by_submit_not_dict_position(tmp_path):
    """复核 F3：pending 快照按**提交序号**排序，字典键位置不代表提交先后。

    同一路径再次提交只更新 payload、不移动 ``OrderedDict`` 键位置：A→B→A 的
    提交序下最后提交的是 A，而逆序字典会把 B 当成最新。读侧（``agent_sync``
    选主会话）必须按序号排序，不能猜键位置。
    """
    entered = threading.Event()
    release = threading.Event()

    def stuck_write(path, payload):
        entered.set()
        assert release.wait(timeout=10.0), "测试释放信号未到达"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    # 构造期注入：worker 的第一笔写盘就卡住，三条提交因此同时停在 pending 里
    writer = ss._AsyncWriter(tmp_path, write=stuck_write)
    try:
        path_a = tmp_path / "a.json"
        path_b = tmp_path / "b.json"
        writer.submit(path_a, b"A-v1")
        assert entered.wait(timeout=5.0), "卡住的写盘未在时限内开始"
        writer.submit(path_b, b"B-v1")
        writer.submit(path_a, b"A-v2")  # 再次提交 A：A 才是最新活动

        # 旧口径（逆序字典位置）会把 B 排在 A 前面——这就是缺陷本身
        assert [path.name for path in writer.pending_for_dir(tmp_path)] == ["a.json", "b.json"]

        snapshot = writer.pending_snapshot(tmp_path)
        assert [(path.name, payload) for _seq, path, payload in snapshot] == [
            ("b.json", b"B-v1"), ("a.json", b"A-v2"),
        ]
        assert snapshot[0][0] < snapshot[1][0]
    finally:
        release.set()
        writer.close(timeout=5.0)


def test_writer_consumes_pending_in_submit_order(tmp_path, monkeypatch):
    """复核 R2 P3：worker 按**提交序号升序**消费，最终落盘顺序 == 最后提交顺序。

    字典键顺序是**首次**提交顺序：A→B→A 时 A 的键位置仍在 B 前面，worker 会先写 A
    的新快照、后写 B 的旧快照，磁盘 mtime 于是宣称"B 比 A 新"——而最后提交的明明是
    A。已落盘会话之间只有 mtime 可读（``agent_sync`` 选主会话靠它），所以这个顺序
    必须对得上。
    """
    entered = threading.Event()
    release = threading.Event()
    writes = []

    def write(path, payload):
        writes.append((path.stem, payload))
        if path.stem == "a" and len(writes) == 1:
            entered.set()
            assert release.wait(timeout=10.0), "测试释放信号未到达"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    writer = ss._AsyncWriter(tmp_path, write=write)
    try:
        path_a = tmp_path / "a.json"
        path_b = tmp_path / "b.json"
        writer.submit(path_a, b"A-v1")
        assert entered.wait(timeout=5.0), "卡住的写盘未在时限内开始"
        writer.submit(path_b, b"B-v1")
        writer.submit(path_a, b"A-v2")  # 再次提交 A：A 才是最新活动
        release.set()
        assert writer.flush(timeout=10.0)
    finally:
        release.set()
        assert writer.close(timeout=5.0)

    # 旧口径（字典键顺序）会写成 a,a,b——磁盘上 B 反而最新。
    assert writes == [("a", b"A-v1"), ("b", b"B-v1"), ("a", b"A-v2")]


def test_pending_activity_orders_by_submit_time_not_promoted(tmp_path):
    """复核 R2 P3：待写项带**提交时刻**（与磁盘 mtime 同量纲），升序快照不再给 inf。

    读侧要把待写项和已落盘文件混排成一条活动时间线；``inf`` 等于宣称"没落盘的一定
    更新"，于是更旧的待写项永远压过刚写完的较新会话。
    """
    release = threading.Event()
    entered = threading.Event()

    def stuck_write(path, payload):
        entered.set()
        assert release.wait(timeout=10.0)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    writer = ss._AsyncWriter(tmp_path, write=stuck_write)
    try:
        path_a = tmp_path / "a.json"
        path_b = tmp_path / "b.json"
        writer.submit(path_a, b"A")
        assert entered.wait(timeout=5.0)
        writer.submit(path_b, b"B")
        activity = writer.pending_activity(tmp_path)
        assert [path.name for _at, _seq, path, _payload in activity] == ["a.json", "b.json"]
        times = [at for at, _seq, _path, _payload in activity]
        assert all(isinstance(value, float) and value > 0 for value in times), times
        assert times[0] <= times[1], "提交时刻必须与磁盘 mtime 同量纲且随提交递增"
        # 序号与时刻同序；``pending_snapshot`` 仍是 (序号, 路径, payload) 的老形状。
        assert [seq for _at, seq, _path, _payload in activity] == [1, 2]
        assert writer.pending_snapshot(tmp_path) == [
            (1, path_a, b"A"), (2, path_b, b"B"),
        ]
    finally:
        release.set()
        writer.close(timeout=5.0)


def test_save_absorbing_dedupes_repeated_ids_in_external_batch(tmp_path):
    """复核 R2 P3：外部批次里同一条消息（同 id）出现两次，只吸收一条。

    ``known`` 集合只在开头生成时，同一 id 的两份都被判成"内存里没有"，于是整批
    吸收两遍、会话里留下重复气泡。
    """
    store = ss.SessionStore(tmp_path)
    session = store.create("char", "p", "sys")
    session.messages = [ChatMessage("user", "本窗消息", message_id="1")]
    assert store.save(session)

    # 另一前端把「一问一答」落盘成外部批次，批次里 assistant 那条重复了两遍。
    external = store.load(session.session_id, "char")
    repeated = ChatMessage("assistant", "外部摘要", message_id="2")
    external.messages.extend([repeated, repeated])
    assert store.save(external)
    assert store.flush(timeout=10.0)

    accepted, absorbed = store.save_absorbing(session)

    assert accepted is True
    assert absorbed == 1, "同一 id 被吸收了两遍"
    assert [message.message_id for message in session.messages] == ["1", "2"]


def test_pending_snapshot_keeps_submit_order_across_clock_rollback(tmp_path, monkeypatch):
    """复核 R3 边界 2：``pending_snapshot`` 按**提交序号**升序，时钟回拨不得改序。

    契约写的是「按提交序号升序」。它曾被实现成 ``pending_activity`` 的直接投影——那一
    刻第一分量是 wall clock 提交时刻，时钟回拨（2000→1999）时后提交的那条排到前面，
    返回 ``[2, 1]``：形状对、顺序错，按提交先后消费的调用方会倒着写盘。
    """
    from types import SimpleNamespace

    entered = threading.Event()
    release = threading.Event()
    clock = [2000.0]

    def stuck_write(path, payload):
        entered.set()
        assert release.wait(timeout=10.0), "测试释放信号未到达"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    monkeypatch.setattr(
        ss, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    writer = ss._AsyncWriter(tmp_path, write=stuck_write)
    try:
        path_first = tmp_path / "first.json"
        path_second = tmp_path / "second.json"
        writer.submit(path_first, b"1")
        assert entered.wait(timeout=5.0), "卡住的写盘未在时限内开始"
        clock[0] = 1999.0  # 系统时钟回拨：第二笔提交的时刻反而更小
        writer.submit(path_second, b"2")
        assert writer.pending_snapshot(tmp_path) == [
            (1, path_first, b"1"), (2, path_second, b"2"),
        ], "pending_snapshot 必须按提交序号升序，不能跟着回拨的时钟排"
        # 活动时刻口径如实反映回拨（混排用），但那是另一个口径，不许污染序号口径
        assert [at for at, _seq, _path, _payload in writer.pending_activity(tmp_path)] == [
            1999.0, 2000.0,
        ]
    finally:
        release.set()
        assert writer.close(timeout=5.0)
def test_flush_waits_for_absorbed_item(tmp_path, monkeypatch):
    """吸收（``_detach``）把路径搬进新 work item 时，旧 item 的完成责任必须转给
    接管者——不能让**等待中的 flush 提前成功**（2026-10-22 复核缺陷）。

    确定性交错（全部用 Event/Condition，无 sleep 猜时序）：
    ① list_meta 自愈提交 sidecar item，worker 卡在它的写盘上；
    ② 另一线程 flush() 捕获含该 item 的 target，进入 Condition.wait；
    ③ 主线程 save()，新 item 把旧 sidecar item 的最后一条路径吸收过去。
    修法前 ``_detach`` 立刻 ``_processed += 1``：flush 当场返回 True，而此刻
    自愈 sidecar 与替代 item 一个字节都没落盘（真实写入失败也还没被记录）。
    修法后：释放写盘前 flush 必须仍在等（完成水印未被推进），释放后返回 True
    且对话文件与 sidecar 都真的落盘，内容是最新那一份。
    """
    entered = threading.Event()
    release = threading.Event()
    orig_write = ss._atomic_write
    gate = {"armed": False}

    def gated_write(path, payload):
        if gate["armed"] and ss._is_sidecar(path):
            entered.set()
            assert release.wait(timeout=10.0), "测试释放信号未到达"
        return orig_write(path, payload)

    # 构造期注入写盘实现（同 test_close_total_blocking_time_bounded_by_timeout）：
    # 不与其它测试共享 writer，也不靠「先 save 再换模块全局」的竞态。
    monkeypatch.setattr(
        ss,
        "_registry",
        ss._WriterRegistry(lambda root: ss._AsyncWriter(root, write=gated_write)),
    )
    st = ss.SessionStore(tmp_path)
    session = _make_session(st, sid="s-absorb")
    session.custom_title = "old"
    assert st.save(session) is True
    assert st.flush() is True

    path = tmp_path / "sessions" / "shenshen" / "s-absorb.json"
    sidecar = ss._meta_path(path)
    sidecar.unlink()  # 缺 sidecar → list_meta 走自愈补写（这就是被吸收的 item）
    w = ss._registry.get_writer(st.root)
    assert w is not None

    waiting = threading.Event()
    waited_again = threading.Event()
    returned = threading.Event()
    wait_calls: list[float] = []
    result = []
    orig_wait = w._cond.wait

    def observed_wait(timeout=None):
        if threading.current_thread().name == "test-flush-absorbed":
            wait_calls.append(time.monotonic())
            waiting.set()
            if len(wait_calls) >= 2:
                waited_again.set()
        return orig_wait(timeout)

    def flush_worker():
        result.append(st.flush(timeout=10.0))
        returned.set()

    gate["armed"] = True
    monkeypatch.setattr(w._cond, "wait", observed_wait)
    assert st.list_meta("shenshen")  # ① 自愈补写入队
    assert entered.wait(timeout=5.0), "自愈 sidecar 的写盘未在时限内开始"
    # ② 等待者看到的完成水印（flush 进入时的 _submitted 就是它）
    target = w._submitted

    t = threading.Thread(target=flush_worker, name="test-flush-absorbed")
    try:
        t.start()
        assert waiting.wait(timeout=5.0), "flush 未进入等待"
        assert len(wait_calls) == 1, "flush 在吸收之前就被唤醒过"
        session.custom_title = "new"
        assert st.save(session) is True  # ③ 吸收旧 sidecar item
        # ④ 吸收不得让等待者被满足：旧 item 的序号义务转到了接管者身上，
        #    水印还没有被任何落盘完成结算
        with w._cond:
            assert w._settled < target, "吸收被当成了完成（flush 会提前返回）"
            assert not returned.is_set(), "flush 在落盘前就返回了"
        # 等待者已消费这次通知并重新进入 wait：它没有被吸收放出
        assert waited_again.wait(timeout=5.0), "吸收把等待中的 flush 提前返回了"
        assert result == []
    finally:
        release.set()
        t.join(timeout=15.0)
    assert not t.is_alive(), "flush 在写盘释放后仍未返回"
    assert result == [True]
    # ⑤ 返回时内容真的在盘上，且是接管者那一份（自愈的旧 meta 被覆盖）
    assert json.loads(path.read_text("utf-8"))["title"] == "new"
    assert json.loads(sidecar.read_text("utf-8"))["custom_title"] == "new"
    assert w.close(timeout=15.0) is True


def _wait_until(predicate, timeout=5.0):
    """轮询一个状态直到成立（宽预算，不猜固定时序）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_flush_waits_for_the_absorbing_item_after_an_unrelated_one_lands(
    tmp_path, monkeypatch,
):
    """无关 item 的完成不得替被吸收 item 还债（2026-10-22 终核缺陷）。

    旧实现用一个**总量计数**等待：``flush`` 捕获 ``target = _submitted``，只要
    ``_processed`` 追平 target 就返回。被吸收 item 的完成责任虽然转给了接管者，
    但另一条无关 item 落盘同样会把 ``_processed`` 推上去——两者数量上互相抵消，
    于是等待者被一个和它毫无关系的写盘放行。

    确定性交错（A/B/C，全部 Event + 状态轮询，无 sleep 猜时序）：
    ① 提交 A（形如自愈 sidecar 的单路径 item），worker 卡在它的写盘上；
    ② 另一线程 flush() 捕获水印（调用时已提交的最大序号 = 1，只有 A），进入等待；
    ③ 提交无关的 B；
    ④ 提交 C，C 把 A 的唯一路径吸收过去（C 从此背 A 与自己的两份序号义务）；
    ⑤ 放行 A 的写盘、B 落盘——C 仍卡着。旧实现在 B 落盘这一刻返回 True，而
       A 的新内容与 C 一个字节都还没写下去。
    修法后：flush 只等「序号 ≤ 水印的 item 全部落盘」，被吸收的序号归接管者的
    义务集合，因此必须等 C 落盘才返回。
    """
    root = tmp_path
    absorbed, unrelated, successor = root / "a.meta", root / "b.json", root / "c.json"
    first_blocked = threading.Event()
    release_first = threading.Event()
    successor_blocked = threading.Event()
    release_successor = threading.Event()
    waiting = threading.Event()
    returned = threading.Event()

    def gated_write(path, payload):
        if path == absorbed and payload == b"old":
            first_blocked.set()
            assert release_first.wait(timeout=10.0), "测试释放信号未到达"
        if path == successor:
            successor_blocked.set()
            assert release_successor.wait(timeout=10.0), "测试释放信号未到达"
        ss._atomic_write(path, payload)

    w = ss._AsyncWriter(root, write=gated_write)
    orig_wait = w._cond.wait
    result = []

    def observed_wait(timeout=None):
        if threading.current_thread().name == "test-flush-watermark":
            waiting.set()
        return orig_wait(timeout)

    def flush_worker():
        result.append(w.flush(timeout=10.0))
        returned.set()

    t = threading.Thread(target=flush_worker, name="test-flush-watermark")
    try:
        monkeypatch.setattr(w._cond, "wait", observed_wait)
        assert w.submit(absorbed, b"old") is True
        assert first_blocked.wait(timeout=5.0), "A 的写盘未在时限内开始"
        t.start()
        assert waiting.wait(timeout=5.0), "flush 未进入等待"
        assert w._submitted == 1, "水印应只含 A 这一条操作"
        assert w.submit(unrelated, b"unrelated") is True
        assert w.submit_batch(((successor, b"new"), (absorbed, b"new"))) is True
        release_first.set()
        # 无关的 B 真的落盘并被结算：等它从待写队列消失再断言
        assert _wait_until(
            lambda: not any(set(batch) == {unrelated} for batch in w.pending_batches())
        ), "无关 item B 未在时限内落盘结算"
        assert successor_blocked.wait(timeout=5.0), "C 的写盘未在时限内开始"
        assert not returned.is_set(), "无关 item 落盘替被吸收的 item 还了债（flush 提前返回）"
        assert result == []
        with w._cond:
            taking = next(
                batch.ops[absorbed] for batch in w._pending.values() if absorbed in batch.ops
            )
            assert len(taking.seqs) == 2, "被吸收的操作没有把序号义务带到接管者身上"
            assert 0 in taking.seqs, "被吸收操作的原始序号（A）丢了"
        release_successor.set()
        t.join(timeout=15.0)
    finally:
        release_first.set()
        release_successor.set()
        t.join(timeout=15.0)
    assert not t.is_alive(), "flush 在接管者落盘后仍未返回"
    assert result == [True]
    # 返回时三条提交都真的在盘上，且被吸收的路径写的是接管者的新内容
    assert absorbed.read_bytes() == b"new"
    assert unrelated.read_bytes() == b"unrelated"
    assert successor.read_bytes() == b"new"
    with w._cond:
        assert w._submitted == 4, "序号按操作发放：A/B/C 三条路径 + 被替换的 A 副本"
        assert w._settled == 4, "完成水印没有追上全部已提交序号"
        assert not w._pending
    assert w.close(timeout=15.0) is True


def test_flush_waits_for_a_partially_absorbed_batch(tmp_path, monkeypatch):
    """旧 item 只被**部分**吸收时，留下来的那条路径落盘不得替被搬走的那条还债。

    序号义务必须记在**操作**上（2026-10-22 第四轮复核缺陷）。记在 item 上时：
    ``(D, A)`` 作为一个 item 提交、随后 A 被 C 吸走、D 留在旧 item——D 落盘就把整个
    旧 item（含已经搬去 C 的 A）的义务算作结清，等待中的 flush 当场返回 True，而
    A 一个字节都没写。

    确定性交错（全部 Event，无 sleep 猜时序）：
    ① 提交 Z（单路径），worker 卡在它的写盘上；
    ② 提交 ``(D, A)`` 这一批；
    ③ 另一线程 flush() 捕获水印（此刻已提交 1 + 2 条操作），进入等待；
    ④ 提交 ``(C, A)``：A 被 C 吸走，D 留在旧 item；
    ⑤ 放开 Z —— Z 与 D 都落盘结算，C 仍卡在自己的写盘上，此时 A 还不存在。
    修法后 flush 必须继续等：A 的序号义务在 C 身上，C 不落盘就没人能还。
    """
    z, d, a, c = [tmp_path / name for name in ("z", "d", "a", "c")]
    z_blocked = threading.Event()
    release_z = threading.Event()
    c_blocked = threading.Event()
    release_c = threading.Event()
    waiting = threading.Event()
    returned = threading.Event()
    result = []

    def gated_write(path, payload):
        if path == z:
            z_blocked.set()
            assert release_z.wait(timeout=10.0), "测试释放信号未到达"
        if path == c:
            c_blocked.set()
            assert release_c.wait(timeout=10.0), "测试释放信号未到达"
        ss._atomic_write(path, payload)

    w = ss._AsyncWriter(tmp_path, write=gated_write)
    orig_wait = w._cond.wait

    def observed_wait(timeout=None):
        if threading.current_thread().name == "test-flush-partial-absorb":
            waiting.set()
        return orig_wait(timeout)

    monkeypatch.setattr(w._cond, "wait", observed_wait)

    def flush_worker():
        result.append(w.flush(timeout=10.0))
        returned.set()

    t = threading.Thread(target=flush_worker, name="test-flush-partial-absorb")
    try:
        assert w.submit(z, b"gate") is True
        assert z_blocked.wait(timeout=5.0), "Z 的写盘未在时限内开始"
        assert w.submit_batch(((d, b"old"), (a, b"old"))) is True
        t.start()
        assert waiting.wait(timeout=5.0), "flush 未进入等待"
        assert w.submit_batch(((c, b"new"), (a, b"new"))) is True  # ④ 只吸走 A
        release_z.set()
        assert c_blocked.wait(timeout=5.0), "C 的写盘未在时限内开始"
        assert not returned.is_set(), "D 的落盘替被搬走的 A 还了债（flush 提前返回）"
        assert result == []
        assert d.read_bytes() == b"old"  # 前提：D 真的已经落盘结算了
        assert a.exists() is False  # 而 A 一个字节都还没写
        release_c.set()
        t.join(timeout=15.0)
    finally:
        release_z.set()
        release_c.set()
        t.join(timeout=15.0)
    assert not t.is_alive(), "flush 在 C 落盘后仍未返回"
    assert result == [True]
    # 返回时被吸走的 A 写的是接管者的新内容，D 保留自己那份
    assert a.read_bytes() == b"new"
    assert c.read_bytes() == b"new"
    assert d.read_bytes() == b"old"
    with w._cond:
        assert w._submitted == 5, "序号按操作发放：Z + (D, A) + (C, A)"
        assert w._settled == 5, "完成水印没有追上全部已提交序号"
        assert not w._pending
    assert w.close(timeout=15.0) is True


def test_guarded_delete_rechecks_inside_the_worker(tmp_path):
    """条件删除的复核在 worker 执行点跑：判据不成立就跳过，且照样进序号体系。

    破坏性清理（迁移/孤儿 sidecar）不能只在提交侧判一次：判断与 unlink 之间隔着整趟
    列表逻辑，期间的保存会落在同一条路径上。复核搬进 worker 后与所有写盘串行，窗口
    闭合；被跳过的操作也必须结算序号，否则 flush 会等满超时。
    """
    victim = tmp_path / "x.meta.json"
    w = ss._AsyncWriter(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    try:
        victim.write_bytes(b"sidecar")
        assert w.submit_guarded([(victim, lambda: True, None)]) is True
        assert w.flush(timeout=10.0) is True
        assert victim.exists() is False, "条件删除没有执行"

        victim.write_bytes(b"real session body")  # 路径上现在躺着正文
        def refuses():
            entered.set()
            assert release.wait(timeout=10.0), "测试释放信号未到达"
            return False  # 复核判据：这不是派生物，不许删
        assert w.submit_guarded([(victim, refuses, None)]) is True
        assert entered.wait(timeout=5.0), "复核没有在 worker 里执行"
        release.set()
        assert w.flush(timeout=10.0) is True
        assert victim.exists() is True, "复核不通过仍然删了文件（正文丢失）"
        with w._cond:
            assert w._settled == w._submitted == 2, "条件删除没有进序号体系"
    finally:
        release.set()
        assert w.close(timeout=15.0) is True


def test_guarded_delete_yields_to_a_save_in_flight(tmp_path):
    """路径上已有保存在飞时，条件删除根本不登记（在飞的写盘比它新）。

    否则会先抢走这条路径的归属、把刚提交的正文顶掉再删掉——同一个 TOCTOU 的
    另一半：不抢，是让「更新的内容」赢；复核，是让「已经落盘的内容」赢。
    """
    path = tmp_path / "x.meta.json"
    entered = threading.Event()
    release = threading.Event()

    def gated_write(target, payload):
        if target == path:
            entered.set()
            assert release.wait(timeout=10.0), "测试释放信号未到达"
        ss._atomic_write(target, payload)

    w = ss._AsyncWriter(tmp_path, write=gated_write)
    try:
        assert w.submit_batch(((path, b"session body"),)) is True
        assert entered.wait(timeout=5.0), "保存在飞的状态没有建立"
        assert w.submit_guarded([(path, lambda: True, None)]) is True
        assert w.pending_batches() == [{path: b"session body"}], \
            "条件删除抢走了在飞保存的路径"
        release.set()
        assert w.flush(timeout=10.0) is True
        assert path.read_bytes() == b"session body"
    finally:
        release.set()
        assert w.close(timeout=15.0) is True


# ---------------------------------------------------------------- 交付票据（按提交水印）
def _flaky_writer(tmp_path, *, fail_stem="a", fail_times=1):
    """只在指定的第 N 次写盘失败，其余成功（真实 worker、真实队列）。"""
    seen = {"a": 0}
    writes = []

    def write(path, payload):
        writes.append((path.stem, payload))
        if path.stem == fail_stem:
            seen[fail_stem] += 1
            if seen[fail_stem] <= fail_times:
                raise OSError("磁盘写失败（用例注入）")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    return ss._AsyncWriter(tmp_path, write=write), writes


def test_a_delivery_ticket_reports_its_own_failure_only(tmp_path):
    """票据按**提交水印**算：写失败只算给包含那次提交的票据，别的票据不受影响。"""
    writer, _writes = _flaky_writer(tmp_path)
    try:
        path_a = tmp_path / "a.json"
        path_b = tmp_path / "b.json"

        assert writer.submit(path_a, b"A")
        ticket_a = writer.delivery_ticket()      # 票在提交之后取（面板就是这样用的）
        assert writer.flush(timeout=10.0) is False, "写失败必须如实上报"
        assert writer.ticket_state(ticket_a) == "failed", "这一轮自己的写失败没进它的票据"

        # 另一个消费方（别的回合/别的 flush）把全局计数吃掉了：票据不许跟着被洗白
        assert writer.submit(path_b, b"B")
        ticket_b = writer.delivery_ticket()
        assert writer.flush(timeout=10.0) is True
        assert writer.ticket_state(ticket_b) == "ok"
        assert writer.ticket_state(ticket_a) == "failed", "失败被后一回合的成功洗白了"
    finally:
        assert writer.close(timeout=5.0)


def test_a_ticket_is_pending_until_its_watermark_settles(tmp_path):
    """水印没追平之前，票据只能是 pending（不许提前说 ok）。"""
    release = threading.Event()
    entered = threading.Event()

    def gated_write(path, payload):
        entered.set()
        assert release.wait(timeout=10.0), "测试释放信号未到达"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    writer = ss._AsyncWriter(tmp_path, write=gated_write)
    try:
        assert writer.submit(tmp_path / "c.json", b"C")
        # 票据按**提交之后**的水印取（面板在提交完这一轮的写之后才建屏障）
        ticket = writer.delivery_ticket()
        assert entered.wait(timeout=5.0)
        assert writer.ticket_state(ticket) == "pending", "写盘还在飞，票据不许说 ok"
        release.set()
        assert writer.flush(timeout=10.0)
        assert writer.ticket_state(ticket) == "ok"
    finally:
        release.set()
        assert writer.close(timeout=5.0)


def test_a_ticket_taken_after_the_failure_still_fails(tmp_path):
    """本轮写**先失败、后取票**：票据不许因为"失败已在取票之前"就报 ok。

    旧实现把 floor 取成 ticket 时刻的 `max_failed_seq`，于是自己的失败正好落在忽略
    区间里——一次没落盘的写被当成已交付。
    """
    writer, _writes = _flaky_writer(tmp_path)
    try:
        assert writer.submit(tmp_path / "a.json", b"A")
        assert writer.flush(timeout=10.0) is False, "写失败必须如实上报"
        ticket = writer.delivery_ticket()          # 失败已经发生之后才取票
        assert writer.ticket_state(ticket) == "failed", (
            "失败先发生、后取票，票据却报 ok（自己的失败被当成忽略界限）")
    finally:
        assert writer.close(timeout=5.0)


def test_an_earlier_turns_failure_is_not_counted_into_the_next_ticket(tmp_path):
    """上一轮那次失败不该算到下一张票上（边界 = 上一张票的提交水印）。"""
    writer, _writes = _flaky_writer(tmp_path)
    try:
        assert writer.submit(tmp_path / "a.json", b"A")
        ticket_a = writer.delivery_ticket()
        assert writer.flush(timeout=10.0) is False
        assert writer.ticket_state(ticket_a) == "failed"

        assert writer.submit(tmp_path / "b.json", b"B")
        ticket_b = writer.delivery_ticket()
        assert writer.flush(timeout=10.0) is True
        assert writer.ticket_state(ticket_b) == "ok", "上一轮的失败被算到了这一票上"
        assert writer.ticket_state(ticket_a) == "failed", "旧票的结论不许被后来的成功改写"
    finally:
        assert writer.close(timeout=5.0)
