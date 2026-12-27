"""监视器摄入去重：逻辑事件身份与按代次清理的有界内存账本。"""

from __future__ import annotations

import threading
import time


# ----------------------------------------------------------------------
# 事件身份（G2）：同一逻辑事件只允许进入呈现管线一次
# ----------------------------------------------------------------------
#: 记录身份的**源 ID** 字段与别名归一（按优先级）。顺序与桥接自己的交互身份
#: 一致（``integrations/dsh-pet-bridge/index.js`` 的 ``interactionIdentity``：
#: ``requestId || rpcId || approvalId || callId``），保证两条记录只要桥接认为是
#: 同一个交互，我们算出来的身份也相同。**这些字段是桥接真实写出的字段**
#: （逐个核实过），不是我们编造的一套 ID 体系。
_SOURCE_ID_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("request", ("requestId", "request_id")),
    ("rpc", ("rpcId", "rpc_id")),
    ("approval", ("approvalId", "approval_id")),
    ("call", ("callId", "call_id")),
)


class EventIdentityLedger:
    """摄入去重账本：同一逻辑事件只允许**一次**进入呈现管线。

    键 = **来源 + 会话 + 事件名 + 源 ID**（有源 ID 时），否则 **代次 + 读取游标**
    （文件身份 + 行首字节偏移）——见 :func:`record_identity`。
    它挡的是"同一份源事件被投递了两次"（桥接重发 / 多写者各写一份 / 写者截断后
    把同一段内容写回被重读），**不是**性能节流：同文本不同事件（不同 ID、不同
    游标）永远是两条合法事件，所以文本不进键。

    - **有界**：最多 ``max_entries`` 条，超出按插入次序淘汰最老的（FIFO）；
    - **有 TTL**：条目超过 ``ttl_s`` 即视为过期。上游重投递的合理窗口远小于它；
      "过期后可能重放" 是本轮明确的诚实边界——账本只在内存、不跨重启持久化，
      因此**不承诺**崩溃后的 exactly-once，文档与提示文案都不得暗示更强保证。
    - **关监测即清**：``clear()`` 由监视器在启动/停止时调用（旧代次的账本不得
      滞留，否则重启后合法的同 ID/同游标事件会被误当成重复而丢掉）。
    - **线程安全**：写入来自监视器 worker，清理来自主线程（``apply_config`` /
      ``shutdown`` → ``begin_stop``），两侧用一把短锁互斥。
    """

    __slots__ = ("_items", "_lock", "max_entries", "ttl_s")

    def __init__(self, max_entries: int = 512, ttl_s: float = 900.0) -> None:
        self._items: dict[tuple, float] = {}
        # 账本由监视器 worker 线程写、主线程清（apply_config/shutdown → begin_stop），
        # 两侧必须互斥：`next(iter(...))` 与 `clear()` 竞态会抛 StopIteration，
        # 把一条合法记录当成"处理失败"丢掉。
        self._lock = threading.Lock()
        self.max_entries = max(1, int(max_entries))
        self.ttl_s = float(ttl_s)

    def note(self, key: tuple) -> bool:
        """记录该身份；返回 True 表示**之前已经见过**（重复投递，应整条跳过）。"""
        now = time.monotonic()
        with self._lock:
            seen = self._items.get(key)
            if seen is not None and (now - seen) < self.ttl_s:
                return True
            self._purge(now)
            self._items[key] = now
            while len(self._items) > self.max_entries:
                self._items.pop(next(iter(self._items)), None)
            return False

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def _purge(self, now: float) -> None:
        """按插入次序清理过期条目（dict 保序 ≈ 时间序，从最老端起删）。"""
        while self._items:
            key = next(iter(self._items))
            if (now - self._items[key]) < self.ttl_s:
                return
            self._items.pop(key, None)


def record_identity(agent_key: str, gen: int, data: dict,
                    cursor: tuple | None) -> tuple | None:
    """该记录的**逻辑事件身份**（摄入去重账本的键）。返回 None = 无法给出身份。

    规范 §三「去重优先级 = 源 ID 优先」：

    - **有源 ID**（requestId / rpcId / approvalId / callId，都是桥接真实写出的
      字段）→ ``(来源, 会话, 事件名, ID 类型, ID 值)``。事件名进键是必须的：
      ``tool/call`` 与 ``tool/result`` 共用同一个 callId，它们是**两条**逻辑
      事件；会话进键是因为同一 rpcId 可能被畸形/并发传输跨会话复用。
    - **无源 ID**（``AgentStatus``/``turn/*`` 这类只有 sessionId 的记录）→
      ``(来源, 代次, 读取游标)``：游标 = 文件身份 + 行首字节偏移。这是我们
      自己的摄入口径（**不是**上游给的 ID，也不拿文本 hash 造 ID）：同一份
      字节被读了第二次才算重复；文件轮转（file_id 变化）与新代次都不会与
      旧游标碰撞，因此**不会**阻掉合法的下一轮同文本/同状态事件。
    """
    session = str(data.get("sessionId") or data.get("session_id") or "")
    event = str(data.get("event") or data.get("type") or "")
    for kind, names in _SOURCE_ID_FIELDS:
        for name in names:
            value = data.get(name)
            if value not in (None, ""):
                return (agent_key, session, event, kind, str(value))
    if cursor is None:
        return None
    file_key = str(cursor[0])
    return (agent_key, gen, "cursor", file_key, cursor[1], int(cursor[2]))
