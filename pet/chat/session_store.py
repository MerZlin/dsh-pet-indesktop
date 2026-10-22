# -*- coding: utf-8 -*-
"""聊天会话持久化：读穿 pending 的异步写盘（B8 进程内版）。

设计要点（复审档案 _plan/REVIEW_B8*.md 的全部教训）：
- 写盘（json 落盘 + fsync + atomic replace）在串行后台 worker 线程执行，
  GUI 线程只负责把 session 序列化成字节快照并提交——worker 绝不触碰可变 session 对象；
- 同一路径的连续写合并（流式 delta 只落最终快照）；
- **读穿 pending**：load()/list() 先看未落盘的快照，read-your-writes 语义与旧同步版一致，
  既有调用方（保存后立刻 load/list）无需改动；
- flush() 诚实：有未上报的写失败/超时一律返回 False（失败被下一次 flush 上报后清零，
  保证每个失败至少被上报一次）；save()/delete() 在 writer 关闭后返回 False（拒绝可观测）；
- close() 幂等且粘滞：先 flush 再停线程，重复 close 不覆盖第一次的结果；
- 崩溃安全与旧版一致（tmp + fsync + os.replace）；进程被 kill -9 时未落盘快照丢失
  （窗口 ≈毫秒级，worker 连续消费无人工延迟）——已知权衡，写在这里；
- 不做任何跨进程协调（多实例靠 instance_id 分目录隔离，那是既有机制）。
- 共享 writer 注册表与永久关闭屏障收编进 `_WriterRegistry`（N2a）：模块级
  函数只是委托给模块底部单例 `_registry` 的薄壳，公开重置接口
  `reset_writers_for_tests()` 供测试隔离（conftest 不再触碰 `_shutdown` 私有）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from .models import ChatSession, utc_now

log = logging.getLogger("dsh-pet-standalone")


class _AsyncWriter:
    """每个会话目录一个串行写盘 worker（同目录的多个 SessionStore 共享）。"""

    def __init__(
        self, root: Path, *, write: Callable[[Path, bytes], None] | None = None,
    ) -> None:
        """write = 落盘实现（默认 `_atomic_write`），构造时注入。

        为什么要有这个参数：worker 一旦被唤醒就**立刻**落盘，没有批延迟。
        因此「先提交、后替换模块全局 `_atomic_write`」的测试写法本身有竞态——
        高负载下 worker 可能先用原函数写完并清空待写项，测试再也等不到自己
        那一次写盘（CI 上表现为「卡住的写盘未在时限内开始」）。构造时注入
        则保证 worker 的**第一次**写盘就是注入的那一次，无时序假设。
        """
        self.root = root
        self._write = write or _atomic_write
        self._cond = threading.Condition()
        self._pending: OrderedDict[Path, bytes | None] = OrderedDict()  # None = 删除
        #: 每个待写路径的提交序号（递增）：同一路径的合并提交也会推高它。
        #: 字典的键顺序不反映"最后提交"（A→B→A 更新已有键不移动位置），读侧
        #: 需要有序语义时按本表排序，不要逆序遍历 ``_pending``。
        self._pending_seq: dict[Path, int] = {}
        #: 每个待写路径的**提交时刻**（wall clock，与磁盘 ``st_mtime`` 同口径）。
        #: 读侧要把「还没落盘的」和「已落盘的」会话拼成一条活动时间线，必须有一个
        #: 可比较的统一量纲：序号只在本进程内有意义，比值给已落盘文件毫无意义
        #: （复核 R2 P3：旧实现给 pending 项 ``inf``，于是一条更旧的待写 B 永远排在
        #: 刚写完的较新 A 前面）。
        self._pending_time: dict[Path, float] = {}
        #: 已落盘快照的活动键（``路径 -> (落盘那份 payload 的提交时刻, 提交序号)``）：
        #: 与待写项同一时钟，读侧混排时不用磁盘 mtime（Windows 文件时间戳按系统时钟
        #: 刻度走，最长可陈旧 ~15.6 ms，足以让更旧的待写项压过刚落盘的较新会话）。
        #: 序号必须一起记（复核 R3 阻断项）：固定时钟下同刻提交可以撞成同一个时刻，
        #: 只记时刻的读侧只能退回 session_id 定序，磁盘候选于是排在 pending 候选的
        #: 另一头——排空前选对、排空后改选旧会话。
        self._written_activity: dict[Path, tuple[float, int]] = {}
        self._submit_seq = 0
        self._submitted = 0
        self._processed = 0
        self._unreported_failures = 0
        self._closing = False
        self._close_result: bool | None = None  # 粘滞：第一次 close 的真实结果
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name=f"session-writer-{root.name}",
        )
        self._thread.start()

    # ---------------- 提交侧（任意线程，主要是 GUI） ----------------

    def submit(self, path: Path, payload: bytes | None) -> bool:
        """提交写/删除。返回 False = writer 已关闭，拒绝被调用方可观测。"""
        with self._cond:
            if self._closing:
                log.warning("会话写盘 worker 已关闭，拒绝提交: %s", path.name)
                return False
            # 同路径合并：替换 payload；已合并的提交不产生新的待处理操作，
            # 否则 flush 的目标计数会把合并掉的提交也算进去（永远等不到）。
            if path not in self._pending:
                self._submitted += 1
            self._pending[path] = payload
            self._submit_seq += 1
            self._pending_seq[path] = self._submit_seq
            self._pending_time[path] = time.time()
            self._cond.notify_all()
            return True

    def pending_for_dir(self, folder: Path) -> dict[Path, bytes | None]:
        with self._cond:
            return {p: v for p, v in self._pending.items() if p.parent == folder}

    def pending_activity(self, folder: Path) -> list[tuple[float, int, Path, bytes | None]]:
        """``(提交时刻, 提交序号, 路径, payload)`` 快照，按提交先后升序。

        读侧要的是"最近活动优先"，且必须能把待写项**与已落盘文件混排**：所以第一
        分量是 wall clock 的提交时刻（已落盘一侧取 ``written_activity`` 记的同一
        时钟时刻，兜底才是 ``st_mtime``），序号只在同一时刻内定序（Windows 的
        ``time.time()`` 分辨率是 ~1 ms，连续提交可以撞在同一个刻度上）。给它 ``inf``
        就等于宣称"没落盘的一定比落盘的新"——A→B→A 之后 A 落盘、旧的 B 还 pending
        时这条假设直接错（复核 R2 P3）。序号必须和已落盘一侧的 ``(时刻, 序号)``
        同一个口径，否则同刻提交在排空前后会排出相反的顺序（复核 R3 阻断项）。
        """
        with self._cond:
            return sorted(
                ((self._pending_time.get(p, 0.0), self._pending_seq.get(p, 0), p, v)
                 for p, v in self._pending.items() if p.parent == folder),
                key=lambda item: (item[0], item[1]),
            )

    def pending_snapshot(self, folder: Path) -> list[tuple[int, Path, bytes | None]]:
        """``(提交序号, 路径, payload)`` 快照，按**提交序号**升序。

        契约是「按提交序号升序」，与 wall clock 无关：时钟回拨（2000→1999）不能把
        后提交的那条排到前面。所以这里单独按 ``_pending_seq`` 排序，不投影
        ``pending_activity`` 的时刻排序结果（复核 R3 边界 2：投影后回拨时钟会返回
        ``[2, 1]``）。为什么还要按序号而不是字典位置：同一路径被多次提交时只有一条
        待写项，靠字典位置判断谁最后提交会错（A→B→A 时 B 的键位置反而更靠后）。
        生产读侧（``agent_sync`` 选主会话）用的是 ``pending_activity``，走时刻口径；
        本方法保留给按提交先后消费/校验的调用方。
        """
        with self._cond:
            return sorted(
                ((self._pending_seq.get(p, 0), p, v)
                 for p, v in self._pending.items() if p.parent == folder),
                key=lambda item: item[0],
            )

    def written_activity(self, folder: Path) -> dict[Path, tuple[float, int]]:
        """本 worker 已落盘会话的**活动键**（``路径 -> (那份快照的提交时刻, 提交序号)``）。

        为什么要这张表，不直接读磁盘 ``st_mtime``：Windows 的文件时间戳取自系统时钟
        刻度（默认 ~15.6 ms 一跳），刚写完的文件 mtime 可能比真实的写盘时刻早小半个
        刻度；而 ``time.time()`` 是高精度时钟。两个量纲混排时，这条缝足以让「更旧的
        待写项」压过「刚落盘的较新快照」——正是复核 R2 P3 要消掉的现象。这里记的是
        **落盘那份 payload 被提交的时刻**，与待写项的提交时刻同一个时钟。

        序号必须一起记（复核 R3 阻断项）：只记时刻的话，固定时钟下同刻提交的两条
        会话在磁盘侧只能靠 session_id 定序，而 pending 侧靠序号——同一个排序键在
        「排空前」与「排空后」得到相反的顺序。表里没有的路径（别的进程/上一次运行
        写的、或记录被顶掉）由调用方退回 ``st_mtime`` + 序号 0。
        条目数 = 本 worker 写过的会话数，删除会话时同步移除。
        """
        with self._cond:
            return {p: key for p, key in self._written_activity.items() if p.parent == folder}

    # ---------------- 等待/关闭 ----------------

    def flush(self, timeout: float = 10.0) -> bool:
        """等待所有已提交操作落盘。任一失败或超时返回 False（绝不虚假成功）。

        失败上报语义：_unreported_failures 被本次 flush 清零——每个失败
        至少被一次 flush 观测到，不会被静默吞掉。
        """
        deadline = time.monotonic() + timeout
        with self._cond:
            target = self._submitted
            while self._processed < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.warning("会话写盘 flush 超时（%s/%s 已处理）", self._processed, target)
                    self._unreported_failures = 0
                    return False
                self._cond.wait(remaining)
            ok = self._unreported_failures == 0
            if not ok:
                log.warning("会话写盘存在失败操作（flush 返回 False）")
            self._unreported_failures = 0
            return ok

    def close(self, timeout: float = 10.0) -> bool:
        """幂等关闭：先关提交入口再排空已接受的提交。返回第一次 close 的真实结果（粘滞）。

        顺序必须是 closing → flush：先 flush 再关入口会让「flush 目标捕获之后、
        closing 之前」被接受的提交脱离本次关闭的保证范围（复审档案 R2 的教训）。

        timeout 是本次 close 的总上界（P2）：flush 与 thread join 共用同一
        deadline——flush 耗尽整个 timeout 后 join 不得再额外阻塞（旧实现固定
        join(5.0)，close(10) 实际可阻塞约 15s，close_all 多 root 逐个关闭时
        继续累加，异常 writer 会明显拖慢退出路径）。
        """
        deadline = time.monotonic() + timeout
        with self._cond:
            if self._close_result is not None:
                return self._close_result
            self._closing = True  # 先关提交入口：此后 submit 一律拒绝
            self._cond.notify_all()
        ok = self.flush(timeout=max(0.0, deadline - time.monotonic()))
        self._thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if self._thread.is_alive():
            # daemon 线程会随进程退出；标记结果但绝不无限等待（B9 的教训：
            # 无界 join 会冻结 GUI/退出路径；join 上界已计入本次 close 的
            # 同一 deadline）
            log.warning("会话写盘 worker 退出超时（仍有未落盘数据风险）")
            ok = False
        with self._cond:
            if self._close_result is None:
                self._close_result = ok
            return self._close_result

    # ---------------- worker 线程 ----------------

    def _loop(self) -> None:
        # peek 而非 pop：写入期间条目保留在 _pending 里，读侧（load/list）
        # 全程可见最新已提交快照——否则"正在写"的窗口期里 load 会穿透到
        # 磁盘旧文件甚至报 FileNotFoundError，把会话误判成不存在。
        while True:
            with self._cond:
                while not self._pending and not self._closing:
                    self._cond.wait()
                if not self._pending:
                    return  # closing 且无积压
                # 按**提交序号升序**消费，不是字典键顺序（复核 R2 P3）。字典序是
                # 首次提交顺序：A→B→A 时字典里 A 仍在 B 前，于是 worker 先写 A
                # 的新快照、后写 B 的旧快照，磁盘上的顺序于是宣称"B 比 A 新"——
                # 而最后提交的明明是 A。按序号升序消费保证「最终落盘顺序 == 最后
                # 提交顺序」，读完磁盘文件的实现（mtime 兜底路径）才排得对。
                path = min(self._pending, key=lambda p: self._pending_seq.get(p, 0))
                payload = self._pending[path]
                # 时刻与序号必须和 payload **在同一把锁里**取同一份快照：写入期间
                # 又来的新提交会推高这两个表项，写完后再去读就成了别人的账（复核
                # R3 阻断项——只记时刻时同刻提交无序号可分，读侧退回 session_id 定序，
                # 排空前后选中的会话相反）。
                submitted = self._pending_time.get(path, 0.0)
                submitted_seq = self._pending_seq.get(path, 0)
            ok = True
            try:
                if payload is None:
                    path.unlink(missing_ok=True)
                    _fsync_dir(path.parent)
                else:
                    self._write(path, payload)
            except Exception:
                ok = False
                log.exception("会话写盘失败: %s", path)
                with self._cond:
                    self._unreported_failures += 1
            with self._cond:
                # 落盘成功：把「磁盘上这份快照的活动键」记成它的 (提交时刻, 提交序号)
                # ——与待写项同一时钟同一序号空间，混排比较既不会被文件时间戳的刻度
                # 误差带偏，同刻提交也仍然分得清先后。
                if ok:
                    if payload is None:
                        self._written_activity.pop(path, None)  # 删除：磁盘上已没有它
                    else:
                        self._written_activity[path] = (submitted, submitted_seq)
                # 写完后只有内容没被更新过才移除；写入期间来了新快照则
                # 保留条目，下一轮用最新 payload 重写（最终一致）。
                current = self._pending.get(path)
                if current is payload or path not in self._pending:
                    self._pending.pop(path, None)
                    self._pending_seq.pop(path, None)
                    self._pending_time.pop(path, None)
                    self._processed += 1
                self._cond.notify_all()


def _atomic_write(path: Path, payload: bytes) -> None:
    """与旧同步版一致的崩溃安全写：tmp + fsync + os.replace + 父目录 fsync。

    tmp 名带进程+线程标识：异常场景下若存在多个写者（如退出边缘重建的
    writer），至少不会同时写同一个临时文件把内容写串。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".json.tmp-{os.getpid()}-{threading.get_ident():x}")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(payload.decode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(temp, path)
    finally:
        temp.unlink(missing_ok=True)  # 异常路径清掉半成品 tmp
    _fsync_dir(path.parent)


# Windows 上杀软/索引服务会短暂占用刚落盘的文件（WinError 5/32 →
# PermissionError，CI windows-latest 实录），属可自愈的瞬时错误。
_REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)


def _replace_with_retry(temp: Path, path: Path) -> None:
    """os.replace 带界退避重试：骑过目标文件的瞬时占用窗口。

    只重试 PermissionError（真实权限错误多试几次代价仅秒级）；重试耗尽后
    最后一次调用不捕获，真实失败照常上抛给 writer 线程诚实上报。
    """
    for delay in _REPLACE_RETRY_DELAYS:
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            time.sleep(delay)
    os.replace(temp, path)


def _fsync_dir(folder: Path) -> None:
    """保证 rename/unlink 的目录项持久化。失败必须让调用方知道（往上抛）。"""
    if os.name == "nt":
        return  # Windows 无目录 fsync 语义
    fd = os.open(str(folder), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _WriterRegistry:
    """同目录共享 writer 的注册表 + 永久关闭屏障（N2a 模块级状态收编）。

    收编原模块级 `_writers` / `_writers_lock` / `_shutdown` 三个可变全局；
    模块级 `_writer_for` / `close_all_writers` 变薄壳委托到模块底部单例
    `_registry`。

    语义与既有设计逐条一致（一丝不变）：
    - 同一 root 只有一个写盘线程（串行即一致）；
    - 永久关闭屏障（应用退出）：置位后 `writer_for` 不再创建新 writer，
      杜绝「注册表已清空但旧 writer 未关完时，迟到提交又建第二个同目录
      writer」（双 writer 会同时写同一个 tmp 文件/互相 os.replace，破坏
      串行前提）；
    - `close_all` 先关提交入口再排空（closing → flush），返回第一次 close
      的真实结果（粘滞）。

    线程归属：注册表字典与屏障由 `_lock` 保护，任意线程经锁访问；
    实际落盘仍由 `_AsyncWriter` 的串行 worker 线程执行。
    """

    def __init__(
        self, writer_factory: Callable[[Path], _AsyncWriter] | None = None,
    ) -> None:
        """writer_factory = writer 构造器（默认 `_AsyncWriter`，即生产路径）。

        留这个参数是为了让测试**构造期**注入写盘实现（见 `_AsyncWriter.__init__`
        的 write 参数）：注册表是 per-root 共享 writer 的唯一入口，只有在这里
        注入才能保证「第一次写盘就是被控制的那一次」，避免事后替换模块全局
        带来的时序竞态。生产默认值不变。
        """
        self._writer_factory = writer_factory or _AsyncWriter
        self._writers: dict[Path, _AsyncWriter] = {}
        self._lock = threading.Lock()
        self._shutdown = False
        # 「关闭中」标志（全审 P3-5 硬化）：close_all/reset_for_tests 逐个
        # 关闭旧 writer 的窗口期内拒绝新 writer_for，杜绝「清表后、旧 writer
        # 关完前」并发 save() 看到空注册表、新建同 root writer 与旧 writer
        # 并发写同一 tmp/互相 os.replace——破坏「同一 root 单写盘线程」前提。
        self._closing = False
        # 批5.2 P1-7：per-root 关闭屏障——close_root 只把正在关闭的 root 加入
        # _closing_roots，该 root 的 writer_for 被拒绝，其它窗的 writer 照常
        # 可建（旧实现用全局 _closing，关 A 窗 writer 期间 B 窗 save 也被拒）。
        self._closing_roots: set[Path] = set()
        # 重叠 close_all 防护（B9 复审 P2）：_closing 是布尔，两个线程重叠
        # 进入 close_all 时，后进入者在自己的 finally 里复位标志会提前放行
        # 新 writer（第一个仍在锁外关闭旧 writer）。用关闭深度计数：最后一个
        # 关闭者完成前屏障绝不复位。仅 _lock 保护。
        self._closing_depth = 0
        # 永久关闭并发防护（B9 R2 复审 P1）：_shutdown 是「应用退出」的永久
        # 屏障，权威规则 = 永久关闭优先于并发测试重置——reset_for_tests 只在
        # 与 permanent close 完全无交错时才允许复位 _shutdown：
        #   - _permanent_closers：正在执行中的 permanent close 计数（锁内
        #     进入 +1、锁外关闭完成后 -1），reset 开始时 >0 说明重叠在飞；
        #   - _permanent_epoch：永久关闭发起代次（每次发起 +1），reset 期间
        #     前进说明有新的 permanent close 与之交错。
        # 二者都在 _lock 保护下读写。
        self._permanent_closers = 0
        self._permanent_epoch = 0

    def writer_for(self, root: Path) -> _AsyncWriter | None:
        """返回 root 的共享 writer；全局或该 root 关闭中返回 None（调用方按拒绝处理）。

        批5.2 P1-7：全局关闭（_shutdown/_closing，来自 close_all）拒绝全部；
        per-root 关闭（_closing_roots，来自 close_root）只拒绝该 root——
        关 A 窗 writer 期间 B 窗的 save() 不被拒（与文档承诺"不影响其它窗"一致）。
        """
        with self._lock:
            if self._shutdown or self._closing:
                return None
            if root in self._closing_roots:
                return None
            w = self._writers.get(root)
            # 不复活正在关闭的 writer：让 submit 走「拒绝可观测」路径；
            # 测试/重开场景先 close_all() 清注册表，下一次提交自然建新实例。
            if w is None:
                w = self._writer_factory(root)
                self._writers[root] = w
            return w

    def get_writer(self, root: Path) -> _AsyncWriter | None:
        """只读访问：返回 root 当前已注册的 writer；不存在返回 None（不创建）。"""
        with self._lock:
            return self._writers.get(root)

    def close_all(self, timeout: float = 10.0, *, permanent: bool = False) -> bool:
        """落盘并关闭全部 writer。返回是否全部干净关闭。

        permanent=True（应用退出）：永久关闭提交入口，之后不再创建新 writer。
        permanent=False（测试隔离）：允许后续提交重建 writer。

        顺序（全审 P3-5）：锁内**先置「关闭中」标志再清表**，锁外逐个 close。
        旧实现先 clear 再逐个 close——清表后、旧 writer 关完前的窗口期里
        并发 save() 会看到空注册表并新建同 root writer，与旧 writer 并发
        落盘（双 writer 竞态）。置标志后该窗口期的新提交被明确拒绝；
        close 全部完成后复位标志，后续提交自然重建新 writer。

        重叠防护（B9 复审 P2）：两个线程重叠进入 close_all 时，后进入者
        不能在自己的 finally 里提前复位 _closing（第一个可能仍在锁外关闭
        旧 writer）。用 _closing_depth 计数：每个进入者 +1、finally -1，
        仅当深度归零（最后一个关闭者完成）才复位 _closing。第二个调用拿
        到的注册表为空时直接返回 True（实际关闭由第一个完成，幂等）。

        永久语义（B9 R2 复审 P1 权威规则）：permanent=True 置位 _shutdown
        的同时登记永久关闭在飞计数与发起代次——供 reset_for_tests 判断
        是否与本关闭交错，避免并发测试重置把退出屏障清掉。
        """
        with self._lock:
            if permanent:
                self._shutdown = True
                self._permanent_closers += 1
                self._permanent_epoch += 1
            self._closing_depth += 1
            self._closing = True
            writers = list(self._writers.values())
            self._writers.clear()
        ok = True
        try:
            for w in writers:
                if not w.close(timeout=timeout):
                    ok = False
        finally:
            with self._lock:
                if permanent:
                    self._permanent_closers -= 1
                self._closing_depth -= 1
                if self._closing_depth <= 0:
                    self._closing_depth = 0
                    self._closing = False
        return ok

    def close_root(self, root: Path, timeout: float = 10.0) -> bool:
        """落盘并关闭指定 root 的 writer（批5.2「退出这只」窗级收口），
        不置永久屏障——其它窗的 writer 保持不变。

        批5.2 P1-7：关闭屏障改为 per-root（_closing_roots 只含目标 root），
        关 A 窗 writer 期间 B 窗 save() 不被拒（旧实现用全局 _closing 会跨窗
        拒绝，与 docstring「不影响其它窗」承诺相悖）。仍与 close_all 共用
        关闭深度计数：重叠关窗期间全局 _closing 保持为真直到全部关闭者结束。
        只 pop 目标 root，其它窗的 writer 原样保留。
        """
        with self._lock:
            self._closing_roots.add(root)
            self._closing_depth += 1
            w = self._writers.pop(root, None)
        ok = True
        try:
            if w is not None and not w.close(timeout=timeout):
                ok = False
        finally:
            with self._lock:
                self._closing_roots.discard(root)
                self._closing_depth -= 1
                if self._closing_depth <= 0:
                    self._closing_depth = 0
                    self._closing = False
        return ok

    def reset_for_tests(self) -> None:
        """公开测试重置接口：关闭全部 writer 并复位永久关闭屏障。

        等价于旧 conftest 的「close_all_writers() + _shutdown = False」
        两步，供测试隔离使用；conftest/用例不再直接触碰 `_shutdown`
        私有状态。幂等：注册表已空/屏障已复位时是无操作。
        与 close_all 一致使用关闭深度计数：与重叠的 close_all 并发时，
        屏障由最后一个关闭者统一复位（B9 复审 P2）。

        永久语义（B9 R2 复审 P1 权威规则）：**永久关闭优先于并发测试重置**。
        `_shutdown` 是应用退出屏障（生产路径只有 permanent=True 的退出
        close_all，从不调用本接口）；本接口只在测试串行 teardown 里复位
        屏障。因此仅在「本 reset 与 permanent close 完全无交错」时允许
        复位 `_shutdown`：
        - 开始时无永久关闭在飞（_permanent_closers == 0）；
        - 期间无新的永久关闭发起（_permanent_epoch 未前进）。
        一旦与 permanent close 交错，保留屏障（测试用例应自行先等永久
        关闭完成，或显式再 reset 一次做串行复位）。
        """
        with self._lock:
            perm_closers_at_start = self._permanent_closers
            perm_epoch_at_start = self._permanent_epoch
            writers = list(self._writers.values())
            self._writers.clear()
            self._closing_depth += 1
            self._closing = True  # 与 close_all 一致：关闭窗口期拒绝新 writer
        try:
            for w in writers:
                w.close(timeout=10.0)
        finally:
            with self._lock:
                if (perm_closers_at_start == 0
                        and self._permanent_epoch == perm_epoch_at_start):
                    self._shutdown = False
                else:
                    log.warning(
                        "reset_for_tests 与永久关闭交错，保留退出屏障"
                        "（_shutdown 不复位）"
                    )
                self._closing_depth -= 1
                if self._closing_depth <= 0:
                    self._closing_depth = 0
                    self._closing = False
                self._closing_roots.clear()


# 模块级单例：共享 writer 注册表与永久关闭屏障的唯一所有权对象。
_registry = _WriterRegistry()

# 同进程跨实例（多前端各自建 SessionStore）的「读-改-写」原子锁：
# 按会话根目录分锁。跨进程无需协调——多开按 slot 分目录（审查 R3 P1）。
_store_io_locks: dict[str, threading.Lock] = {}
_store_io_locks_guard = threading.Lock()


def _io_lock_for(root: Path) -> threading.Lock:
    key = str(root)
    with _store_io_locks_guard:
        lock = _store_io_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _store_io_locks[key] = lock
        return lock


def _writer_for(root: Path) -> _AsyncWriter | None:
    """返回 root 的共享 writer；全局或局部关闭中返回 None（调用方按拒绝处理）。"""
    return _registry.writer_for(root)


def close_all_writers(timeout: float = 10.0, *, permanent: bool = False) -> bool:
    """落盘并关闭全部 writer。返回是否全部干净关闭。

    permanent=True（应用退出）：永久关闭提交入口，之后不再创建新 writer。
    permanent=False（测试隔离）：允许后续提交重建 writer。
    """
    return _registry.close_all(timeout=timeout, permanent=permanent)


def close_writer_for_root(root: Path, timeout: float = 10.0) -> bool:
    """落盘并关闭指定会话根目录的 writer（批5.2「退出这只」窗级收口），
    不置永久屏障、不影响其它窗。返回是否干净关闭。"""
    return _registry.close_root(Path(root), timeout=timeout)


def reset_writers_for_tests() -> None:
    """公开测试重置接口：关闭全部 writer 并复位永久关闭屏障。

    conftest/测试隔离用；等价于 close_all_writers() 后复位 _shutdown。
    """
    _registry.reset_for_tests()


class SessionStore:
    def __init__(self, config_dir, instance_id=''):
        # 多开隔离：带实例 ID 时使用独立会话目录，避免多实例互覆同一会话；
        # 不传实例 ID 时保持原目录，历史会话无缝沿用。
        identity = str(instance_id or '').strip()
        suffix = f'-{identity}' if identity and identity != 'slot-0' else ''
        self.root = Path(config_dir) / f'sessions{suffix}'

    def _path(self, character_id, session_id):
        return self.root / character_id / f'{session_id}.json'

    def create(self, character_id, provider_id, system_prompt):
        return ChatSession.create(character_id, provider_id, system_prompt)

    def save(self, session) -> bool:
        """序列化（调用线程）+ 提交异步落盘。返回 False = writer 已关闭被拒绝。"""
        session.updated_at = utc_now()
        payload = json.dumps(session.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
        w = _writer_for(self.root)
        if w is None:
            log.warning("会话保存被拒绝（写盘已全局关闭）: %s", session.session_id)
            return False
        return w.submit(self._path(session.character_id, session.session_id), payload)

    def append_message(self, session, message):
        """单消息便捷封装，语义见 append_messages。"""
        return self.append_messages(session, [message])

    def append_messages(self, session, messages):
        """原子「读 → 追加 → 提交」（审查 R3 P1：M7 修复的硬版本）。

        多前端（modern/legacy/QuickChat）共享同一会话目录且各持内存快照：
        「先 load 对齐再 append/save」在 load 与 save 之间仍有被另一前端
        插入写入的窗口。本方法在同进程全局 io 锁内完成读-改-写提交
        （pending 层的 read-your-writes 保证另一实例的写入立即可见），
        并发发送互不覆盖。跨进程无需协调：多开按 slot 分目录。

        返回 (更新后会话, 是否吸收了外部新消息)；会话已被删返回 (None, False)。
        """
        with _io_lock_for(self.root):
            fresh = self.load(session.session_id, session.character_id)
            if fresh is None:
                return None, False
            absorbed = str(fresh.updated_at) > str(session.updated_at)
            fresh.messages.extend(messages)
            if not self.save(fresh):
                # writer 已永久关闭（退出窗口期）：追加只留在内存——
                # 「拒绝可观测」语义在 append 路径同样保持（R3 复审）
                log.warning("会话追加未落盘（写盘已关闭）: %s", session.session_id)
            return fresh, absorbed

    def save_absorbing(self, session) -> tuple[bool, int]:
        """整会话保存前先吸收外部追加，返回 ``(是否被接受, 吸收的消息条数)``。

        ``save`` 用调用方的内存快照覆盖整个文件：本窗生成中（busy）时别的前端
        落盘的写入——典型是文件识别摘要经 ``append_to_main_session`` 写进会话
        ——会在下一次整会话 save 时被旧快照抹掉（v1-beta 复核 F2：busy→摘要落盘
        →生成失败→重试，摘要消失）。这里在与 ``append_messages`` 同一把 io 锁内
        读最新快照，把内存里没有的（按 ``message_id`` 判定）外部消息按原顺序补进
        ``session.messages`` 再保存。

        只增不减：内存里已有的消息（含"会话被并发删除后本地兜底"只在内存的那几条）
        一条都不会因为这次保存消失。
        """
        with _io_lock_for(self.root):
            fresh = self.load(session.session_id, session.character_id)
            absorbed = _absorb_messages(session, fresh) if fresh is not None else 0
            return self.save(session), absorbed

    def flush(self, timeout: float = 10.0) -> bool:
        """等待本目录所有已提交写盘完成；有失败/超时返回 False。"""
        w = _registry.get_writer(self.root)
        if w is None:
            return True  # 从未写过，无事可等
        return w.flush(timeout=timeout)

    def _parse(self, raw: bytes):
        try:
            return ChatSession.from_dict(json.loads(raw.decode("utf-8")))
        except (ValueError, KeyError, TypeError):
            return None

    def load(self, session_id, character_id=None):
        # pending 优先：未落盘快照/删除立即生效（read-your-writes）。
        # character_id 缺省时磁盘 glob 找不到未落盘的新会话，也必须查 pending。
        found, payload = _pending_for_session(self.root, session_id, character_id)
        if found:
            return None if payload is None else self._parse(payload)
        paths = [self._path(character_id, session_id)] if character_id \
            else list(self.root.glob(f'*/{session_id}.json'))
        if not paths:
            return None
        path = paths[0]
        try:
            return ChatSession.from_dict(json.loads(path.read_text(encoding='utf-8')))
        except (OSError, ValueError, KeyError, TypeError):
            try:
                os.replace(path, path.with_name(f'{path.stem}.corrupt-{int(time.time())}{path.suffix}'))
            except OSError:
                pass
            return None

    def list(self, character_id):
        folder = self.root / character_id
        pending = _pending_for_dir(self.root, folder)
        result = {}
        if folder.is_dir():
            for path in folder.glob('*.json'):
                if path.name == 'memory.json':
                    # 对话全局记忆（pet/chat/memory.py）与会话文件同目录但不是会话：
                    # 放进来会被 load() 当损坏会话改名（.corrupt-<ts>），记忆文件就没了。
                    continue
                result[path.stem] = path
        for path, payload in pending.items():
            if payload is None:
                result.pop(path.stem, None)  # 未落盘的删除：列表里直接移除
            else:
                x = self._parse(payload)
                if x:
                    result[path.stem] = x
                continue
        sessions = []
        for key, item in result.items():
            if isinstance(item, Path):
                x = self.load(item.stem, character_id)
                if x:
                    sessions.append(x)
            else:
                sessions.append(item)
        return sorted(sessions, key=lambda x: x.updated_at, reverse=True)

    def delete(self, session) -> bool:
        w = _writer_for(self.root)
        if w is None:
            log.warning("会话删除被拒绝（写盘已全局关闭）: %s", session.session_id)
            return False
        return w.submit(
            self._path(session.character_id, session.session_id), None)

    def clear(self, session):
        session.messages.clear()
        self.save(session)
        return session


def _pending_for_session(root: Path, session_id: str, character_id) -> tuple[bool, bytes | None]:
    """在共享 writer 的 pending 里按 session_id（可选限定角色目录）找未落盘操作。"""
    w = _registry.get_writer(root)
    if w is None:
        return False, None
    with w._cond:
        for path, payload in w._pending.items():
            if path.stem != session_id:
                continue
            if character_id and path.parent.name != str(character_id):
                continue
            return True, payload
    return False, None


def _pending_for_dir(root: Path, folder: Path) -> dict[Path, bytes | None]:
    w = _registry.get_writer(root)
    if w is None:
        return {}
    return w.pending_for_dir(folder)


def _pending_snapshot_for_dir(root: Path, folder: Path) -> list[tuple[int, Path, bytes | None]]:
    """按**提交先后**升序的待写快照（``(序号, 路径, payload)``）；无 writer 时为空。"""
    w = _registry.get_writer(root)
    if w is None:
        return []
    return w.pending_snapshot(folder)


def _pending_activity_for_dir(root: Path, folder: Path) -> list[tuple[float, int, Path, bytes | None]]:
    """按提交先后升序的待写项 ``(提交时刻, 序号, 路径, payload)``；无 writer 时为空。

    提交时刻与磁盘 ``st_mtime`` 同量纲，供 :mod:`pet.chat.agent_sync` 把两类来源
    混排成一条活动时间线（序号只在同一时刻内定序）。
    """
    w = _registry.get_writer(root)
    if w is None:
        return []
    return w.pending_activity(folder)


def _written_activity_for_dir(root: Path, folder: Path) -> dict[Path, tuple[float, int]]:
    """本进程已落盘会话的 ``路径 -> (活动时刻, 提交序号)``；无 writer 时为 ``{}``（调用方退回 mtime）。"""
    w = _registry.get_writer(root)
    if w is None:
        return {}
    return w.written_activity(folder)


def _absorb_messages(session, fresh) -> int:
    """把 ``fresh`` 里内存快照没有的消息按原顺序补进 ``session.messages``。

    判定用 ``message_id``（每条消息落盘都带，跨前端稳定）。返回补了几条：
    0 表示内存已经是最新（不需要重绘/额外提示）。

    ``known`` 在吸收过程中同步扩充：外部批次里同一条消息出现两次时，第二份也
    得被认成"已有"，否则同一 id 会被吸收两遍（复核 R2 P3）。
    """
    known = {message.message_id for message in session.messages}
    missing = []
    for message in fresh.messages:
        if message.message_id in known:
            continue
        known.add(message.message_id)
        missing.append(message)
    if not missing:
        return 0
    session.messages.extend(missing)
    return len(missing)
