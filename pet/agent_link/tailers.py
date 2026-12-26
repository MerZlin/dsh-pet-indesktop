# -*- coding: utf-8 -*-
"""桥目录 / 单文件的增量 tail 器：读谁、从哪儿接着读、读到什么时候停。

两个类各自带着**读它们的方法的字段**（字段级耦合，不许再拆到两个文件）：

- :class:`ByteOffsetTailer` 拥有文件身份、字节偏移、跨读取边界的半行缓冲、超长行
  丢弃状态与「首次 backfill 已做」标记——游标 ``(路径, 文件身份, 行首偏移)`` 就是
  由这几个字段算出来的，搬走任何一个都会让游标失真（失真 = 摄入去重误判）。
- :class:`DirGlobTailer` 拥有子 tailer 表、扫描节流状态（上次扫描时刻 / 目录
  mtime）、候选集钉住表、以及「已确认写者已死」的文件集合。

写者归属（:mod:`pet.agent_link.writer_scope`）只是**邻近**，不共享这里的任何字段：
``record_owner`` 只读游标元组的前两项，淘汰 helper 只操作传入的映射表。所以它们
不住这里。

**patch 面（重要）**：``_bridge_writer_alive`` 在本模块的全局名里被查找（陈旧文件
清理调用它）。要注入探活结论请 patch ``pet.agent_link.tailers``；patch 包入口
``pet.agent_link`` 只影响仍住在 ``__init__.py`` 里的监视器那条路径。
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import time
from pathlib import Path
from stat import S_ISREG
from typing import Callable

from .. import platform_facts
from .writer_liveness import _bridge_writer_alive

log = logging.getLogger("dsh-pet-standalone")


# 桥目录陈旧文件的清理口径（N1，2026-09-29）：
# - 超龄线 24h：写者只要还在写，mtime 就会变新，超龄即"写者已不活跃"；
# - 单拍最多体检/清理 8 个（从最旧端起步）：升级后首拍面对上百个历史死文件时
#   不砸盘，也避免为全部历史文件每拍各做一次进程探活（一次判定 = 3 次系统调用）；
#   目录 mtime 会因删除而变化 → 下一拍立刻重扫，几拍内自然清空；
# - pid 从桥文件名 ``dsh-<pid>.jsonl``（integrations/dsh-pet-bridge/index.js
#   的 INSTANCE_FILE）解析；旧版单实例 ``dsh.jsonl`` 无 pid 线索，一律保留。
_BRIDGE_STALE_FILE_AGE_S = 24 * 3600.0
_BRIDGE_STALE_CLEANUP_LIMIT = 8
_BRIDGE_INSTANCE_FILE_RE = re.compile(r"^dsh-(\d+)\.jsonl$")

#: 桥目录里**不是桥事件源**的文件名（按名字排除，不是按目录停读）。
#:
#: ``dsh-petcmd-<pid>.jsonl`` 是作者线 v2 通道的明文命令文件：它写在同一目录、名字
#: 也匹配 ``dsh*.jsonl``，于是会被当成桥事件摄入——明文命令正文进了状态路径，而
#: ``pet/command`` 不在直通名单里还会触发「未知桥接事件 → 请更新/重装 bridge」的
#: 用户可见误报；陈旧清理只认 ``^dsh-(\d+)\.jsonl$``，它永远清不掉。
#:
#: 本批把那条通道整条删了（无任何消费者），这里再加一道**消费侧**防线：装了旧副本、
#: 或别的工具写了同名文件，内容也不会进来。排除只按名字，同目录真桥文件照常读。
_BRIDGE_NON_EVENT_FILE_PATTERNS: tuple[str, ...] = ("dsh-petcmd-*.jsonl",)


class DirGlobTailer:
    """目录下按 glob 匹配多个 jsonl 文件的增量 tail（新文件发现 + 淘汰）。

    用于多 DSH 实例各自写入 dsh-{pid}.jsonl 的场景（P0-2 多实例分区写入）。
    每个实例一个文件，桌宠侧读全部 dsh*.jsonl（含旧版单实例的 dsh.jsonl），
    避免 Windows 上多进程并行写同一文件的行交织。

    兼容旧版单文件语义：保留 ``_initial_backfill_done`` 属性（读写代理到所有
    子 tailer），供测试强制关闭 backfill 直接读取已有内容。
    """

    def __init__(self, directory: Path | str, pattern: str = "dsh*.jsonl",
                 scan_interval: float = 5.0, max_files: int = 64,
                 on_scan_error: Callable[[str, BaseException], None] | None = None,
                 exclude_patterns: tuple[str, ...] = ()) -> None:
        self.directory = Path(directory)
        self.pattern = pattern
        #: 匹配 ``pattern`` 但**不是**事件源的文件名（见
        #: :data:`_BRIDGE_NON_EVENT_FILE_PATTERNS`）。按名字排除，不影响同目录
        #: 其它文件；为空时行为与历史完全一致。
        self.exclude_patterns = tuple(exclude_patterns)
        self.scan_interval = scan_interval
        self.max_files = max_files
        # 扫描失败的**可观测出口**（None = 没人接，本层按一次告警兜底）。
        # 为什么必须有这个缝：``_scan`` 的失败原先只有 ``log.debug``，而生产日志
        # （``pet/app.py::_setup_logging``）是 INFO 级——桥目录枚举坏掉时桌宠一条
        # 记录都收不到，日志里却一个字都没有。监视器把它接到 ``_note_read_error``
        # （每代次一条带栈 WARNING、持续失败按次汇总），因此节流口径只写在监视器
        # 那一处，本层不重复实现一份。
        self.on_scan_error = on_scan_error
        self._scan_error_reported = False
        self._last_scan = 0.0
        self._last_directory_mtime_ns: int | None = None
        self._tailers: dict[str, ByteOffsetTailer] = {}
        self._initial_backfill_done: bool = False
        # 本拍被确认「写者已死且已清理」的文件路径（消费者据此退役对应写者 scope）
        self._confirmed_dead: set[str] = set()
        # 本代次**真的写出过新行**的文件（路径 → 最近一次写入的 monotonic）。
        # 它们被钉在候选集里（见 ``_scan_candidates``）：只看 mtime 前 64 个时，
        # 一个还活着但静默了一会儿的写者（比如在等审批）会被上百个陈旧文件的
        # mtime 挤出扫描集合，从此一条事件都读不到。
        self._pinned: dict[str, float] = {}

    @property
    def _initial_backfill_done(self) -> bool:
        """兼容旧测试：返回子 tailer 的 backfill 状态（任一子 tailer 未完成即 False）。"""
        for t in self._tailers.values():
            if not t._initial_backfill_done:
                return False
        return True

    @_initial_backfill_done.setter
    def _initial_backfill_done(self, value: bool) -> None:
        # 新创建的 tailer 也继承此值
        self._cached_backfill_value = value
        for t in self._tailers.values():
            t._initial_backfill_done = value

    def reset(self) -> None:
        self._last_scan = 0.0
        self._last_directory_mtime_ns = None
        self._scan_error_reported = False
        for t in self._tailers.values():
            t.reset()
        self._tailers.clear()
        self._confirmed_dead.clear()
        self._pinned.clear()

    def take_confirmed_dead(self) -> set[str]:
        """取出并清空「已被确认写者已死」的文件路径集合（退役 scope 用）。

        确认口径沿用 :meth:`_cleanup_stale_dead_writers` 的保守三连（超龄 + 文件名
        带 pid + 探活明确返回 False）；判定不了存活的**不进**这个集合——宁可让一个
        死写者的状态多留一拍，也不误退役活写者的 scope。
        """
        dead = self._confirmed_dead
        self._confirmed_dead = set()
        return dead

    def _scan(self, now: float) -> None:
        # F-PERF P3：scan_interval 此前只存不用——每拍全量枚举（最多 64 文件，
        # 每个都要 listdir+匹配）纯浪费。现在两级早退：
        # 1) 距上次扫描不足 scan_interval **且目录 mtime_ns 未变** → 直接返回
        #    缓存的前次结果（本轮不枚举、不新建/淘汰 tailer）；
        # 2) 其余情况（间隔到点 / 目录变了 / mtime 读不到）全量枚举。
        # 目录 mtime 是"文件增删"的即时信号：新文件写入当拍即可发现（既有
        # 语义 test_discovers_new_files_during_scan_throttle_and_keeps_offsets
        # 要求）；分辨粗/拿不到 mtime 的文件系统由上界 scan_interval 兜底，
        # 发现延迟不超过 scan_interval（默认 5s，不擅自加大）。
        if (now - self._last_scan) < self.scan_interval and not self._directory_changed():
            return
        self._last_scan = now
        try:
            if not self.directory.is_dir():
                self._last_directory_mtime_ns = None
                return
            # 与下面的目录枚举同一次 try：目录存在即顺手记下 mtime，供下一拍早退比对
            self._last_directory_mtime_ns = self.directory.stat().st_mtime_ns
            chosen = self._scan_candidates()
        except Exception as exc:
            self._note_scan_error(exc)
            return
        candidates = {str(f) for f in chosen}
        for stale in [k for k in self._tailers if k not in candidates]:
            del self._tailers[stale]
        for fkey in candidates:
            if fkey not in self._tailers:
                t = ByteOffsetTailer(fkey)
                t._initial_backfill_done = getattr(self, "_cached_backfill_value", False)
                self._tailers[fkey] = t

    def _note_scan_error(self, exc: BaseException) -> None:
        """目录枚举失败：交给监视器的可见诊断；没人接时本层只报一次（含栈）。

        调用点仍在 ``except`` 块内，所以交接出去的那次 ``exc_info`` 拿到的是**真实
        栈**。异常不向调用方传播：``_scan`` 失败只意味着"本轮不发现新文件"，已经
        建立起来的 tailer 照旧在 ``read_new_lines_with_cursors`` 里读，监视器其余
        节拍（在线探活、写者存活探活）也不受影响。

        为什么不能退回 ``log.debug``：``_setup_logging`` 配的是 INFO 级，debug 全被
        丢掉——目录枚举坏掉时用户看到的是"联动开着、桌宠一条都不动"，日志里零线索。
        """
        reporter = self.on_scan_error
        if reporter is not None:
            reporter("桥目录扫描异常", exc)
            return
        if self._scan_error_reported:
            return
        self._scan_error_reported = True
        log.warning("桥目录扫描异常", exc_info=True)

    def _scan_candidates(self) -> list[Path]:
        """本轮该轮询的文件：按 **mtime 倒序** 取前 ``max_files``（活跃优先）。

        旧实现按文件名字典序取前 max_files——实机（2026-09-29）桥目录里积了
        172 个陈旧 ``dsh-*.jsonl``（6 个写者还活着，其中最新写入的文件写于 2.5
        小时前），它排在名字序第 74 位，被 64 名的预算挤出扫描集合：那个会话
        的状态事件桌宠一条都读不到（功能缺陷）。文件名的 pid 大小与"哪个会话
        还活着"无关，只有 mtime 能表达活跃度。

        顺手清掉「写者进程已死 **且** 超过 ``_BRIDGE_STALE_FILE_AGE_S`` 未写入」
        的陈旧文件，清理失败的留在磁盘上（只是不再轮询）。

        **钉住本代次见过写入的写者文件**：mtime 前 ``max_files`` 只是"最近谁在写"
        的近似，而静默（在等审批、长工具调用）的活写者会掉出这个窗口。它们在
        ``_note_written`` 里登记过，这里追加到候选集末尾——上限仍是
        ``max_files`` 个（登记的条数本身就被它钉住），总计 ≤ 2×``max_files``。

        枚举用 ``os.scandir`` 而非 ``Path.glob``：Windows 上目录项自带 mtime，
        排序所需的每个文件时间戳零额外系统调用（本机 stat 病态昂贵，见类注释）。
        """
        entries: list[tuple[int, str, str]] = []
        with os.scandir(self.directory) as scan:
            for entry in scan:
                if not fnmatch.fnmatch(entry.name, self.pattern):
                    continue
                if any(fnmatch.fnmatch(entry.name, skip) for skip in self.exclude_patterns):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    mtime_ns = entry.stat().st_mtime_ns
                except OSError:
                    continue  # 枚举期被删/无权限：当拍忽略，下一拍再来
                entries.append((mtime_ns, entry.name, entry.path))
        entries.sort(key=lambda item: item[0])  # 升序：最旧在前（清理从最旧端起）
        dead = self._cleanup_stale_dead_writers(entries)
        if dead:
            # 交接给消费者（DshMonitor）：这些文件的写者已被确认死亡，归属它们的
            # 状态/锁存与常驻交互都要退役。只记录已确认的那部分，不在这里做消费
            # 侧的事（Tailer 不懂状态机）。
            self._confirmed_dead |= dead
            for path in dead:
                self._pinned.pop(path, None)
        live = [path for _mtime_ns, _name, path in entries if path not in dead]
        live.reverse()                          # 翻回 mtime 倒序（活跃优先）
        chosen = live[: self.max_files]
        if self._pinned:
            live_set = set(live)
            chosen_set = set(chosen)
            chosen += [path for path in self._pinned_ordered()
                       if path in live_set and path not in chosen_set]
        return [Path(path) for path in chosen]

    def _pinned_ordered(self) -> list[str]:
        """钉住的文件路径，最近写过新行的在前（纯读，不动状态）。"""
        return [path for path, _seen in sorted(self._pinned.items(), key=lambda item: -item[1])]

    def _note_written(self, path: str) -> None:
        """记下「本代次这个文件真的写出过新行」（候选集钉住它，见 ``_scan_candidates``）。

        上界就是 ``max_files``：超过时淘汰最久没写过的那个。宁可让一个刚活跃过的
        写者暂时掉出候选集，也不让候选集无界增长（每拍都要 stat 每个候选文件）。
        """
        self._pinned[path] = time.monotonic()
        while len(self._pinned) > self.max_files:
            oldest = min(self._pinned, key=lambda key: self._pinned[key])
            self._pinned.pop(oldest, None)

    def _cleanup_stale_dead_writers(self, entries: list[tuple[int, str, str]]) -> set[str]:
        """清理「写者 pid 已死且超龄」的桥文件，返回判定为死的路径集合。

        ``entries`` 按 mtime 升序（最旧在前）。单拍最多体检 ``_BRIDGE_STALE_CLEANUP_LIMIT``
        个，两个理由：① 升级后首拍面对上百个历史死文件时不砸盘（目录 mtime 变化
        会让下一拍立刻重扫，几拍内自然清空）；② 一次存活性判定是三次系统调用
        （OpenProcess + GetExitCodeProcess + CloseHandle），不能对全部历史文件
        每拍各来一次。从**最旧**端起步，被删的空位下一拍自然让位。

        保守三连（任一不成立就保留）：未超过 ``_BRIDGE_STALE_FILE_AGE_S``（活着的
        写者一写入 mtime 就变新，下一拍自动回到候选集）、文件名匹配不上
        ``dsh-<pid>.jsonl``（旧版单实例 ``dsh.jsonl`` 等无 pid 线索）、存活判定
        失败（``None``，见 :func:`_bridge_writer_alive`）——宁可多留一个死文件，
        绝不误删活会话正在写的桥文件。
        """
        now = time.time()
        dead: set[str] = set()
        probes = 0
        for mtime_ns, name, path in entries:
            if probes >= _BRIDGE_STALE_CLEANUP_LIMIT:
                break
            if (now - mtime_ns / 1e9) < _BRIDGE_STALE_FILE_AGE_S:
                break                    # 进入未超龄区间：更"新"的一律不必看
            match = _BRIDGE_INSTANCE_FILE_RE.match(name)
            if match is None:
                continue                 # 无 pid 线索：不探活、不清理
            probes += 1
            if _bridge_writer_alive(int(match.group(1))) is not False:
                continue                 # 活着 / 判定不了存活：一律保留
            dead.add(path)
            try:
                os.remove(path)
            except OSError:
                pass                     # 被写者打开/无权限：留在磁盘上，只是不轮询
        return dead

    def _directory_changed(self) -> bool:
        """目录 mtime_ns 是否变了（读不到 = 视为变了：宁可多扫一次不漏文件）。"""
        try:
            current = self.directory.stat().st_mtime_ns
        except OSError:
            return True
        return current != self._last_directory_mtime_ns

    def read_new_lines(self) -> list[str]:
        """读取本轮新增行（无游标的兼容出口）。"""
        return [line for line, _cursor in self.read_new_lines_with_cursors()]

    def read_new_lines_with_cursors(self) -> list[tuple[str, tuple]]:
        """读取本轮全部子文件的 (行, 读取游标)；游标语义见 :class:`ByteOffsetTailer`。

        多文件（多 DSH 实例分区写入）下同一个逻辑事件可能由两个写者各写一份：
        带源 ID 的事件由身份账本去重，无源 ID 的事件按各自文件的游标区分
        （不同的写者 = 不同的文件身份，不是同一次读取）。
        """
        # 扫描节流的时钟用 monotonic：它是纯间隔比较，墙上时钟被 NTP/手动改时
        # 不能把「多久没扫描」算歪（后拨会让新一轮扫描迟迟不来）。
        now = time.monotonic()
        self._scan(now)
        items: list[tuple[str, tuple]] = []
        for tailer in self._tailers.values():
            produced = tailer.read_new_lines_with_cursors()
            if produced:
                # 这个文件本代次真的写出过新行 → 钉进候选集（见 _scan_candidates）
                self._note_written(str(tailer.file_path))
            items.extend(produced)
        return items


class ByteOffsetTailer:
    """有界 Byte-Offset 文件增量行读取器。

    特性：
    - 记录上次读取的 byte offset；
    - 启动时若 offset 为 0 且文件已有内容，执行 backfill 防护（移动到末尾），防止重放历史事件；
    - 文件截断/轮转（当前大小 < offset）时安全重置到头部；
    - 单次读取最大字节数有界（如 64KB），防止大文件卡顿；
    - 零外部依赖，毫秒级读取。
    """

    def __init__(self, file_path: Path | str, max_chunk_bytes: int = 65536) -> None:
        self.file_path = Path(file_path)
        self.offset: int = 0
        self.max_chunk_bytes = max_chunk_bytes
        self._initial_backfill_done = False
        self._partial: bytes = b""  # 跨读取边界的未完成行缓冲（防止半行被丢弃）
        self._discard_until_newline = False  # 超长行丢弃模式：跳到下一个换行再恢复
        self._file_id: tuple[int, ...] | None = None  # 文件身份（Win: ino+ctime_ns / POSIX: dev+ino），识别同路径轮转新文件

    def reset(self) -> None:
        self.offset = 0
        self._initial_backfill_done = False
        self._partial = b""
        self._discard_until_newline = False
        self._file_id = None

    def read_new_lines(self) -> list[str]:
        """读取文件自上次 offset 以来的全部完整新增行（无游标的兼容出口）。"""
        return [line for line, _cursor in self.read_new_lines_with_cursors()]

    def take_confirmed_dead(self) -> set[str]:
        """单文件 tail 没有"写者已死"的判定（那是 ``DirGlobTailer`` 的分区清理
        才有的事）：恒返回空集，让消费方可以无差别调用。"""
        return set()

    def read_new_lines_with_cursors(self) -> list[tuple[str, tuple]]:
        """读取新增完整行，每行带上**读取游标** ``(文件路径, 文件身份, 行首字节偏移)``。

        游标是摄入去重所需的**进程内身份**（G2 事件标识）：同一文件、同一文件
        身份、同一字节位置的字节被第二次投递（写者截断后把同一段内容写回、
        备份还原、copy-rotate）可据此判定为同一次读取；文件轮转/替换后
        ``file_id`` 变化，同一路径的 offset=0 **不会**与旧文件的 offset=0 碰撞。
        **这不是上游给的 ID**，只是我们自己的摄入口径——文档与日志都如实标注，
        不冒称"上游给了 ID"。

        半行处理：若读取末尾不是换行符（行被 chunk 截断或写入方尚未写完），
        未完成部分存入 _partial，下次读取时拼回——绝不把半行当整行解析。

        F-PERF P3：``is_file()`` 与紧随的 ``stat()`` 合并成一次 ``stat()``
        （``is_file`` 本身就是一次 stat + S_ISREG 判定）。这条轮询每拍对每个
        tail 文件各做两次系统调用，实机 py-spy 在 GUI 侧抓到 15.6% 时间耗在
        stat 上（本机 stat 病态昂贵）。语义不变：读不到 / 不是普通文件 → 按
        「文件不存在」返回空，绝不抛。
        """
        try:
            st = self.file_path.stat()
            if not S_ISREG(st.st_mode):
                return []
            size = st.st_size
            # 文件身份识别（应对 bridge rename 轮转出同路径新文件）：
            # Windows 用 (ino, ctime_ns)——ctime 是创建时间，追加不变、轮转变化；
            # POSIX 的 ctime 是 inode 变更时间（每次追加都变），只能用 (dev, ino)。
            if platform_facts.is_windows():
                file_id = (st.st_ino, st.st_ctime_ns)
            else:
                file_id = (st.st_dev, st.st_ino)
        except (OSError, AttributeError):
            return []

        # 启动时的首次初始化：若未指定 offset 则跳至当前末尾（backfill 防护）
        if not self._initial_backfill_done:
            self._initial_backfill_done = True
            self.offset = size
            self._file_id = file_id
            self._partial = b""
            return []

        # 文件被截断，或被轮换成同路径的新文件（bridge rename 后新文件可能
        # 在下次轮询前就长到不小于旧 offset，只看 size 会永久跳过新文件前部）
        if size < self.offset or (self._file_id is not None and file_id != self._file_id):
            self.offset = 0
            self._partial = b""
            self._discard_until_newline = False  # 旧文件的超长行丢弃状态不得泄漏进新文件
        self._file_id = file_id

        if size == self.offset:
            return []

        bytes_to_read = min(size - self.offset, self.max_chunk_bytes)
        read_start = self.offset          # 本次读的起点（文件内绝对偏移）
        try:
            with open(self.file_path, "rb") as f:
                f.seek(self.offset)
                chunk = f.read(bytes_to_read)
                self.offset = f.tell()
        except OSError as exc:
            log.warning("读取 tail 文件失败 %s: %s", self.file_path, exc)
            return []

        partial_len = len(self._partial)
        chunk = self._partial + chunk
        # chunk 首字节在文件中的绝对偏移：上次遗留的半行正好紧挨在本次读的起点之前
        chunk_start = read_start - partial_len

        # 超长行丢弃模式：上个 chunk 已确认某行超过上限，跳到下一个换行再恢复
        if self._discard_until_newline:
            idx = chunk.find(b"\n")
            if idx == -1:
                return []
            chunk = chunk[idx + 1:]
            chunk_start += idx + 1
            self._discard_until_newline = False

        if chunk and not chunk.endswith(b"\n"):
            # 末尾是不完整的半行：留到下次拼接
            idx = chunk.rfind(b"\n")
            if idx == -1:
                self._partial = chunk
                chunk = b""
            else:
                self._partial = chunk[idx + 1:]
                chunk = chunk[: idx + 1]
            # 防呆：单行超过上限时进入丢弃模式（跳过该超长行剩余部分，
            # 避免把它的"后半截"误当成一条新事件解析）
            if len(self._partial) > self.max_chunk_bytes:
                log.warning("tail 行超过 %d 字节上限，丢弃该超长行: %s", self.max_chunk_bytes, self.file_path)
                self._partial = b""
                self._discard_until_newline = True
        else:
            self._partial = b""

        # 按**字节**切行再逐行解码，而不是先整体 decode 再 splitlines()：
        # 每行的行首字节偏移要准，解码后倒推字节位置会被多字节字符算歪（游标是
        # 去重身份的一部分，算歪即误判）。utf-8-sig 兼容 PowerShell Add-Content
        # -Encoding UTF8 在文件首行写入的 BOM（逐行解码时只对首行有实际影响）。
        result: list[tuple[str, tuple]] = []
        offset = chunk_start
        parts = chunk.split(b"\n")
        last_index = len(parts) - 1
        for index, raw in enumerate(parts):
            line_offset = offset
            offset += len(raw) + 1
            if index == last_index and not raw:
                continue                  # 末尾换行切出的空段
            line = raw.decode("utf-8-sig", errors="replace").strip()
            if line:
                result.append((line, (str(self.file_path), file_id, line_offset)))
        return result
