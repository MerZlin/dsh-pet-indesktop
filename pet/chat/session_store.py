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
- 会话旁挂一个机器生成的 sidecar（`<session_id>.meta.json`，与 `.json` 成对提交、
  成对删除）：列表路径只读它，一条消息都不反序列化；缺 sidecar 的旧会话整份解析
  一次并补写（自愈迁移）；sidecar 损坏则同样回退整份解析再补写。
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
from dataclasses import dataclass
from pathlib import Path

from .models import ChatSession, utc_now

log = logging.getLogger("dsh-pet-standalone")

#: sidecar 文件名后缀：会话 ``<session_id>.json`` 旁边的 ``<session_id>.meta.json``。
_META_SUFFIX = ".meta.json"
#: sidecar 的必需字段：本模块全量写出，少一个（或类型不对）就当损坏回退全量解析。
_META_FIELDS = frozenset({
    "session_id", "character_id", "created_at", "updated_at",
    "custom_title", "pinned", "preview", "message_count",
})
#: pending 快照里「这个文件不在待写队列」的哨兵——与「待删（payload 为 None）」区分。
_MISSING = object()


@dataclass(frozen=True)
class SessionMeta:
    """会话列表用的轻量元信息（**不含消息体**）。

    字段覆盖列表路径的全部用途（标题 ``_short_title``、时间分组、置顶、
    选中比较），``session_id`` 取文件名（存储键，``load()`` 认的就是它）。

    ``preview`` 是「第一条非空 user 消息」原文：列表在没有自定义标题时靠它
    还原与全量解析完全一样的标题，因此不必为了标题反序列化所有消息。
    ``message_count`` 是写 sidecar 那一刻的消息条数，列表路径不读它，留给核对/诊断。
    """

    session_id: str
    character_id: str
    created_at: str
    updated_at: str
    custom_title: str = ""
    pinned: bool = False
    preview: str = ""
    message_count: int = 0

    @property
    def title(self) -> str:
        return self.custom_title


def _meta_path(path: Path) -> Path:
    """会话文件 → 旁边的 sidecar 路径（``s1.json`` → ``s1.meta.json``）。"""
    return path.with_name(path.stem + _META_SUFFIX)


def _is_sidecar(path: Path) -> bool:
    """``*.meta.json`` 是 sidecar，不是会话（扫目录列会话时必须跳过）。"""
    return path.name.endswith(_META_SUFFIX)


def _meta_to_dict(meta: SessionMeta) -> dict:
    """sidecar 的落盘形状（字段固定，读侧按 ``_META_FIELDS`` 校验）。"""
    return {
        "session_id": meta.session_id,
        "character_id": meta.character_id,
        "created_at": meta.created_at,
        "updated_at": meta.updated_at,
        "custom_title": meta.custom_title,
        "pinned": bool(meta.pinned),
        "preview": meta.preview,
        "message_count": int(meta.message_count),
    }


def _meta_to_bytes(meta: SessionMeta) -> bytes:
    return json.dumps(_meta_to_dict(meta), ensure_ascii=False, indent=2).encode("utf-8")


def _meta_from_sidecar(raw: bytes, session_id: str) -> SessionMeta | None:
    """sidecar 字节 → 元信息；解析失败/缺字段/字段类型不对一律 None（=损坏）。

    None 就是「这个 sidecar 不可信」，由调用方回退全量解析并补写。机器生成的
    文件正常走不到这里，手改、半截写入、上一版格式才会。
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not _META_FIELDS <= set(data):
        return None
    try:
        message_count = int(data["message_count"] or 0)
    except (TypeError, ValueError):
        return None
    return SessionMeta(
        session_id=session_id,  # 存储键以文件名为准：load() 认的就是它
        character_id=str(data["character_id"]),
        created_at=str(data["created_at"]),
        updated_at=str(data["updated_at"]),
        custom_title=str(data["custom_title"] or ""),
        pinned=bool(data["pinned"]),
        preview=str(data["preview"] or ""),
        message_count=message_count,
    )


def _meta_from_session(session: ChatSession, session_id: str) -> SessionMeta:
    preview = ""
    for message in session.messages:
        if message.role == "user" and str(message.content).strip():
            preview = str(message.content)
            break
    return SessionMeta(
        session_id=session_id,
        character_id=str(session.character_id),
        created_at=str(session.created_at),
        updated_at=str(session.updated_at),
        custom_title=str(session.custom_title or ""),
        pinned=bool(session.pinned),
        preview=preview,
        message_count=len(session.messages),
    )


def _meta_from_payload(raw: bytes, session_id: str) -> SessionMeta | None:
    """会话文件字节 → 元信息；解析不出返回 None（**整份**解析，唯一慢路径）。

    这条慢路径只该在两种情况被走到：旧会话没有 sidecar（迁移一次），或 sidecar
    损坏/缺失字段（补写一次）。容错与 ``load()`` 同源（同一个
    ``ChatSession.from_dict``），所以列表内容与随后的 ``load()`` 一致。
    """
    try:
        session = ChatSession.from_dict(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError, KeyError, TypeError):
        return None
    return _meta_from_session(session, session_id)


def _isolate_corrupt(path: Path) -> None:
    """把读不通的会话文件改名隔离（``load()`` 与列表路径共用）；失败静默。"""
    try:
        os.replace(path, path.with_name(f'{path.stem}.corrupt-{int(time.time())}{path.suffix}'))
    except OSError:
        return  # 会话文件都改不了名，sidecar 也别动，留给下次
    try:
        _meta_path(path).unlink(missing_ok=True)  # 派生物：会话没了，别留孤儿 sidecar
    except OSError:
        pass


def _read_meta(path: Path) -> tuple[SessionMeta | None, bool]:
    """(元信息, 是否需要补写 sidecar)；元信息为 None = 读不出来（已隔离）。

    sidecar 是唯一快路径：读得到就直接用，会话文件一个字节都不碰。缺 sidecar
    （旧版本写下的会话）或它损坏（解析失败/缺字段/字段类型不对）时退回整份解析
    推导 meta，并让调用方补写——迁移每会话只发生一次。由此 **sidecar 是权威源**：
    手改会话 JSON 里的标题/置顶时必须连 sidecar 一起删掉（或改），否则列表仍按
    sidecar 显示旧元信息。

    会话文件读得出来却解析不出会话时，按 ``load()`` 的老规矩改名隔离
    （``.corrupt-*``）：列表路径不能因为不再反序列化就把隔离丢掉，否则损坏文件
    会在每次刷新里被反复重读、永远留在磁盘上。
    """
    try:
        side_raw = _meta_path(path).read_bytes()
    except OSError:
        side_raw = None
    if side_raw is not None:
        meta = _meta_from_sidecar(side_raw, path.stem)
        if meta is not None:
            return meta, False
    try:
        raw = path.read_bytes()
    except OSError:
        return None, False
    meta = _meta_from_payload(raw, path.stem)
    if meta is None:
        _isolate_corrupt(path)
        return None, False
    return meta, True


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
            self._cond.notify_all()
            return True

    def pending_for_dir(self, folder: Path) -> dict[Path, bytes | None]:
        with self._cond:
            return {p: v for p, v in self._pending.items() if p.parent == folder}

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
                path, payload = next(iter(self._pending.items()))
            try:
                if payload is None:
                    _unlink_with_retry(path)
                    _fsync_dir(path.parent)
                else:
                    self._write(path, payload)
            except Exception:
                log.exception("会话写盘失败: %s", path)
                with self._cond:
                    self._unreported_failures += 1
            with self._cond:
                # 写完后只有内容没被更新过才移除；写入期间来了新快照则
                # 保留条目，下一轮用最新 payload 重写（最终一致）。
                current = self._pending.get(path)
                if current is payload or path not in self._pending:
                    self._pending.pop(path, None)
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


def _unlink_with_retry(path: Path) -> None:
    """unlink 带界退避重试：与 ``_replace_with_retry`` 同一类瞬时占用。

    Windows 上只要还有别的进程/线程持有该文件的句柄（跨窗口的列表刷新、
    杀软扫描、索引服务），``unlink`` 就会 PermissionError（WinError 32/13）；
    不重试就等于删除静默丢失——下一次 ``load()`` 把会话复活，列表里删掉的
    对话又回来了。重试耗尽后最后一次调用不捕获，真实失败照常上报。
    """
    for delay in _REPLACE_RETRY_DELAYS:
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(delay)
    path.unlink(missing_ok=True)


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
# 用 RLock：append_messages 已经持有本锁后还要调用 save()（同一线程重入），
# 而「会话文件 + sidecar」必须成对提交、sidecar 补写也必须与保存互斥。
_store_io_locks: dict[str, threading.RLock] = {}
_store_io_locks_guard = threading.Lock()


def _io_lock_for(root: Path) -> threading.RLock:
    key = str(root)
    with _store_io_locks_guard:
        lock = _store_io_locks.get(key)
        if lock is None:
            lock = threading.RLock()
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
        """序列化（调用线程）+ 提交异步落盘。返回 False = writer 已关闭被拒绝。

        会话文件与它的 sidecar 在**同一把 io 锁内**、按顺序提交给同一个串行
        worker：读侧要么两个文件都还没落盘（走 pending），要么都已落盘，不会
        看到「会话是新的、列表标题还是旧的」这种撕裂。
        """
        session.updated_at = utc_now()
        payload = json.dumps(session.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
        meta = _meta_to_bytes(_meta_from_session(session, session.session_id))
        w = _writer_for(self.root)
        if w is None:
            log.warning("会话保存被拒绝（写盘已全局关闭）: %s", session.session_id)
            return False
        path = self._path(session.character_id, session.session_id)
        with _io_lock_for(self.root):
            if not w.submit(path, payload):
                return False
            return w.submit(_meta_path(path), meta)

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
            _isolate_corrupt(path)
            return None

    def list(self, character_id):
        """会话列表（**完整对象，逐会话反序列化消息体**）。

        GUI 列表路径不要用它——列表只需要元信息，走 ``list_meta()``（4.4.1：
        首开对话窗曾因此把该角色所有会话全量解析两遍，40 会话实测 ~470ms /
        3.3MB 峰值）。本方法保留给需要每条会话消息的调用方与对照测试。
        """
        sessions = []
        for meta in self.list_meta(character_id):
            session = self.load(meta.session_id, character_id)
            if session is not None:
                sessions.append(session)
        return sessions

    def list_meta(self, character_id) -> list[SessionMeta]:
        """会话列表（轻量元信息：不反序列化消息体，按 updated_at 倒序）。

        会话旁边有一个机器生成的 sidecar（``<session_id>.meta.json``，写路径见
        ``save()``），列表只读 sidecar：消息体一个字节都不进 Python 对象。只有
        **缺 sidecar** 的旧会话或 sidecar 损坏时才整份解析一次并补写（自愈迁移，
        见 ``_read_meta``/``_heal_meta``），此后每会话都走快路径。读不出会话的
        文件按 ``load()`` 的老规矩改名隔离（``.corrupt-*``）后跳过。

        **先取 pending 快照，再读磁盘，且 pending 已覆盖（保存/删除）的路径一律
        不读磁盘**：先读磁盘后取快照会留下一个窗口——读到的旧文件内容配上「刚
        落盘完成、已从 pending 移除」的快照，两边都看不到新内容，列表给出旧标题
        而 ``load()`` 已是新标题；未落盘的删除还要多一层原因：读线程持有读句柄
        时后台 ``unlink`` 在 Windows 上会撞 PermissionError（WinError 32/13，
        批量删会话时的间歇性失败）。因此 pending 层（未落盘快照/删除）优先，
        read-your-writes 与 ``load()`` 一致。
        """
        folder = self.root / character_id
        pending = _pending_for_dir(self.root, folder)
        pending_json: dict[str, bytes | None] = {}
        pending_meta: dict[str, bytes | None] = {}
        for path, payload in pending.items():
            if _is_sidecar(path):
                pending_meta[path.name[:-len(_META_SUFFIX)]] = payload
            else:
                pending_json[path.stem] = payload

        found: dict[str, SessionMeta] = {}
        # pending 覆盖的会话：未落盘的保存/删除在这里立即生效（不读磁盘）
        for session_id in set(pending_json) | set(pending_meta):
            json_payload = pending_json.get(session_id, _MISSING)
            meta_payload = pending_meta.get(session_id, _MISSING)
            if json_payload is None or meta_payload is None:
                continue  # 未落盘的删除（两个文件一起删）：列表里没有它
            meta = None
            if meta_payload is not _MISSING:
                meta = _meta_from_sidecar(meta_payload, session_id)
            if meta is None and json_payload is not _MISSING:
                # sidecar 还没提交（成对提交之间的瞬间）时，用 pending 的会话
                # 字节推导，别让列表在这条缝里少一个会话或给出旧标题
                meta = _meta_from_payload(json_payload, session_id)
            if meta is not None:
                found[session_id] = meta
        if folder.is_dir():
            for path in folder.glob('*.json'):
                if path.name == 'memory.json':
                    continue  # 对话全局记忆不是会话（同 list()）
                if '.corrupt-' in path.stem:
                    continue  # 已被隔离的损坏文件不是会话
                if _is_sidecar(path):
                    continue  # sidecar 不是会话
                if path.stem in pending_json or path.stem in pending_meta:
                    continue  # pending 已覆盖：磁盘内容是旧的，读它只会读到竞态
                meta, heal = _read_meta(path)
                if meta is None:
                    continue
                found[path.stem] = meta
                if heal:
                    self._heal_meta(path, meta)
        return sorted(found.values(), key=lambda x: x.updated_at, reverse=True)

    def _heal_meta(self, path: Path, meta: SessionMeta) -> None:
        """补写缺失/损坏的 sidecar（自愈迁移）：写盘关闭/失败只是下次再补。

        读侧已经为这个会话整份解析过一次，这里把结果补回去——迁移每会话只发生
        一次。补写前在同一把 io 锁内复查 pending：若这一刻正好有保存落地，它自带
        的 sidecar 才是新的，不能用刚读到的旧内容覆盖。
        """
        with _io_lock_for(self.root):
            covered, _ = _pending_for_session(self.root, path.stem, path.parent.name)
            if covered:
                return
            w = _writer_for(self.root)
            if w is None:
                return
            if not w.submit(_meta_path(path), _meta_to_bytes(meta)):
                log.debug("sidecar 补写被拒绝（写盘已关闭）: %s", path.stem)

    def latest(self, character_id):
        """最近更新的会话（完整对象，含消息体）；没有会话或都读不到返回 None。

        「找最近一条」只需要元信息，命中的那一条才整份加载——首开对话窗不再
        为了挑一条而把该角色所有会话全量反序列化（old: ``list()[0]``）。
        """
        for meta in self.list_meta(character_id):
            session = self.load(meta.session_id, character_id)
            if session is not None:
                return session
        return None

    def delete(self, session) -> bool:
        w = _writer_for(self.root)
        if w is None:
            log.warning("会话删除被拒绝（写盘已全局关闭）: %s", session.session_id)
            return False
        path = self._path(session.character_id, session.session_id)
        with _io_lock_for(self.root):
            removed = w.submit(path, None)
            # sidecar 跟着会话走：漏删就在目录里留下指向已删会话的孤儿文件
            return w.submit(_meta_path(path), None) and removed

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
