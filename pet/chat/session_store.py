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
from dataclasses import dataclass
from pathlib import Path

from .models import ChatSession, utc_now

log = logging.getLogger("dsh-pet-standalone")

#: 会话文件里消息数组之前的键就是列表需要的全部元信息（写盘顺序见
#: ``ChatSession.to_dict``：``"messages"`` 恒为最后一键）。
_MESSAGES_FIELD = b'"messages"'
#: 标题预览的扫描预算：在这段字节内解码前几条消息找「第一条非空 user 消息」。
#: 正常会话第一条就是 user 消息（几 KB 内命中），预算只用来给异常文件兜底。
_PREVIEW_SCAN_BYTES = 64 * 1024


@dataclass(frozen=True)
class SessionMeta:
    """会话列表用的轻量元信息（**不含消息体**）。

    字段覆盖列表路径的全部用途（标题 ``_short_title``、时间分组、置顶、
    选中比较），``session_id`` 取文件名（存储键，``load()`` 认的就是它）。

    ``preview`` 是「第一条非空 user 消息」原文：列表在没有自定义标题时靠它
    还原与全量解析完全一样的标题，因此不必为了标题反序列化所有消息。
    """

    session_id: str
    character_id: str
    created_at: str
    updated_at: str
    custom_title: str = ""
    pinned: bool = False
    preview: str = ""

    @property
    def title(self) -> str:
        return self.custom_title


def _skip_space(raw: bytes, pos: int) -> int:
    """从 pos 起跳过 JSON 空白（空格/制表/换行），返回下一个非空白下标。"""
    while pos < len(raw) and raw[pos] in b" \t\r\n":
        pos += 1
    return pos


def _skip_space_back(raw: bytes, pos: int) -> int:
    """从 pos 起向前跳过 JSON 空白，返回上一个非空白下标（可能 -1）。"""
    while pos >= 0 and raw[pos] in b" \t\r\n":
        pos -= 1
    return pos


def _messages_array_is_last(raw: bytes, cut: int) -> bool:
    """``"messages"`` 是否真是最后一键：键后只剩 ``: [ … ]`` 直到文档结尾。

    轻量解析只截到该键之前，键后若还排着别的键（手改文件/旧格式把 ``title``、
    ``pinned`` 写在消息数组之后），那些元信息会被悄悄丢掉。所以要求键后紧跟
    ``:`` 与 ``[``，且文档以 ``]`` + ``}`` 收尾（中间/末尾允许空白）——不满足就
    说明轻量解析不可信，回退整份解析。
    """
    pos = _skip_space(raw, cut + len(_MESSAGES_FIELD))
    if pos >= len(raw) or raw[pos] != ord(":"):
        return False
    pos = _skip_space(raw, pos + 1)
    if pos >= len(raw) or raw[pos] != ord("["):
        return False
    pos = _skip_space_back(raw, len(raw) - 1)
    if pos < 0 or raw[pos] != ord("}"):
        return False
    pos = _skip_space_back(raw, pos - 1)
    return pos >= 0 and raw[pos] == ord("]")


def _meta_from_raw(raw: bytes, session_id: str, character_id: str) -> SessionMeta | None:
    """会话文件字节 → 轻量元信息；不是可读会话返回 None。

    快路径的前提是 ``"messages"`` 在会话文件里是最后一键、且文档完整闭合
    （``to_dict`` 的固定顺序，见 ``_messages_array_is_last``）：截到该键之前
    的字节单独 ``json.loads`` 即可，消息体一个都不进 Python 对象。快路径
    **不可信**（找不到该键 / 键后还有别的键 / 文档尾部没闭合 / 截断后 JSON
    不合法 / 缺 ``updated_at``）或标题预览不可信（撞到扫描预算、非法 UTF-8）
    时，回退整份解析——旧文件、手改文件、损坏文件、消息体里出现 ``"messages"``
    字样的文件都走这条兜底链，列表内容因此与全量解析逐字一致。
    """
    cut = raw.find(_MESSAGES_FIELD)
    if cut >= 0 and _messages_array_is_last(raw, cut):
        head = raw[:cut].rstrip().rstrip(b",")  # 去掉 "messages" 键前的分隔逗号
        try:
            meta = json.loads(head + b"}")
        except (ValueError, UnicodeDecodeError):
            # UnicodeDecodeError 是 ValueError 子类，写全只为读代码时一眼看到
            meta = None
        if isinstance(meta, dict) and "updated_at" in meta:
            preview, truncated = _preview_from_raw(raw, cut)
            if not truncated:  # 预算内已扫完消息数组：预览就是权威结果
                return SessionMeta(
                    session_id=session_id,
                    character_id=str(meta.get("character_id", character_id)),
                    created_at=str(meta.get("created_at", "")),
                    updated_at=str(meta.get("updated_at", "")),
                    custom_title=str(meta.get("title", meta.get("custom_title", "")) or ""),
                    pinned=bool(meta.get("pinned", False)),
                    preview=preview,
                )
    try:
        return _meta_from_session(
            ChatSession.from_dict(json.loads(raw.decode("utf-8"))), session_id)
    except (ValueError, UnicodeDecodeError, KeyError, TypeError):
        return None


def _decode_preview_window(raw: bytes, start: int) -> str:
    """解码预览窗口头部：预算可能切断一个多字节字符，先退到字符边界再严格解码。

    严格解码（不用 ``errors="replace"``）是为了让非法 UTF-8 在这里就抛
    ``UnicodeDecodeError``：宽松解码会把 ``load()`` 根本读不出来的文件当成
    有效会话列出。末尾多砍掉的 1~3 个字节无妨——预览只取数组头部的前几条消息，
    真正的边界情况由「撞到预算就回退整份解析」兜住。
    """
    chunk = raw[start:start + _PREVIEW_SCAN_BYTES]
    end = len(chunk)
    while end > 0 and (chunk[end - 1] & 0xC0) == 0x80:
        end -= 1  # 跳过预算边界上被截断字符的续字节
    if end > 0:
        end -= 1  # 可能是被截断字符的首字节
    return chunk[:end].decode("utf-8")


def _preview_from_raw(raw: bytes, cut: int) -> tuple[str, bool]:
    """(消息数组里第一条非空 user 消息原文, 是否该放弃轻量路径)。

    只在 ``_PREVIEW_SCAN_BYTES`` 预算内解码数组头部：正常会话第一条就是 user
    消息（`bool` 为 False），异常布局撞到预算时返回 True，由调用方回退整份解析，
    保证标题不因预算而悄悄变样。

    取值容错与 ``ChatMessage.from_dict`` 对齐（缺 ``role`` 视为 user，``content``
    一律 ``str()``）：否则旧格式会话在列表里会退化成「新会话 · 时间」，与点开
    这条会话时看到的标题不是一回事。
    """
    start = raw.find(b"[", cut)
    if start < 0:
        return "", False
    try:
        window = _decode_preview_window(raw, start + 1)
    except UnicodeDecodeError:
        return "", True  # 非法 UTF-8：整份解析同样读不出来，交给调用方判定
    pos = 0
    decoder = json.JSONDecoder()
    while pos < len(window):
        while pos < len(window) and window[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(window):
            return "", True  # 预算用完还没扫到数组结尾
        if window[pos] == "]":
            return "", False
        try:
            message, pos = decoder.raw_decode(window, pos)
        except ValueError:
            return "", True  # 预算边界截断了这条消息
        if isinstance(message, dict) and str(message.get("role", "user")) == "user":
            content = str(message.get("content", ""))
            if content.strip():
                return content, False
    return "", True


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
    )


def _isolate_corrupt(path: Path) -> None:
    """把读不通的会话文件改名隔离（``load()`` 与列表路径共用）；失败静默。"""
    try:
        os.replace(path, path.with_name(f'{path.stem}.corrupt-{int(time.time())}{path.suffix}'))
    except OSError:
        pass


def _read_meta(path: Path, character_id: str) -> SessionMeta | None:
    """单个会话文件的轻量元信息；读不到/不是会话返回 None。

    容错链与 ``load()`` 同源（见 ``_meta_from_raw``）；文件读得出来却解析不出
    会话时按 ``load()`` 的老规矩改名隔离（``.corrupt-<ts>``）——旧 ``list()``
    逐个走 ``load()`` 就有这个行为，列表路径不能因为不再反序列化就把它丢掉，
    否则损坏文件会在每次刷新里被反复重读、永远留在磁盘上。
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    meta = _meta_from_raw(raw, path.stem, character_id)
    if meta is None:
        _isolate_corrupt(path)
    return meta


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

        逐文件只解析消息数组之前的元信息 + 数组头部的标题预览（快路径见
        ``_meta_from_raw``）；形状不符的文件回退整份解析，仍读不到就按 ``load()``
        的老规矩改名隔离（``.corrupt-*``）后跳过——旧 ``list()`` 逐个走
        ``load()`` 时就有这个行为，换成轻量解析不该把它丢掉。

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
        found: dict[str, SessionMeta] = {}
        for path, payload in pending.items():
            if payload is None:
                continue  # 未落盘的删除：列表里没有它，也不去读磁盘旧文件
            meta = _meta_from_raw(payload, path.stem, character_id)
            if meta is not None:
                found[path.stem] = meta
        if folder.is_dir():
            for path in folder.glob('*.json'):
                if path.name == 'memory.json':
                    continue  # 对话全局记忆不是会话（同 list()）
                if '.corrupt-' in path.stem:
                    continue  # 已被隔离的损坏文件不是会话
                if path in pending:
                    continue  # pending 已覆盖：磁盘内容是旧的，读它只会读到竞态
                meta = _read_meta(path, character_id)
                if meta is not None:
                    found[path.stem] = meta
        return sorted(found.values(), key=lambda x: x.updated_at, reverse=True)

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
