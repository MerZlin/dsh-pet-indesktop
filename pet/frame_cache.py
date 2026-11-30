# -*- coding: utf-8 -*-
"""字节预算 + LRU 的通用小缓存（ByteBudgetLru）+ C2 解码帧复用层。

两件事同住一个模块，因为它们共用同一套「字节预算 + LRU」语义：

1. ``ByteBudgetLru``（2026-10 起）：供 webm_clip 等「字节预算 + LRU」的进程内
   小缓存使用。纯 Python 实现，不 import Qt。
2. 解码帧复用层（C2，本文件下半部）：按 ``(素材, 帧号)`` 复用**已解码的
   QImage**，把 ``frameseq_clip`` 三个解码点的重复解码压下去。它把
   ``ByteBudgetLru`` 当存储引擎（字节记账/逐出语义完全复用），自己加**条目数
   上限**、线程锁、规范化键、命中/未命中/逐出计数与 ``QImage.sizeInBytes()``
   精确记账。同样不 import Qt（只对传进来的图调 ``sizeInBytes()``/``isNull()``）。
"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict, deque
from typing import Any

from . import perf_stats


class ByteBudgetLru:
    """通用「字节预算 + LRU」缓存。

    - 字节预算为硬上界：put/``__setitem__`` 后超限逐出最久未用（LRU），
      任何时刻 ``total_bytes() <= max_bytes()``（len>1 守卫防止逐空）；
    - 单条超预算不入缓存（防大条目独占预算造成小条目插入后立即被逐出的
      抖动）；
    - get() 命中刷新 LRU 序；key/value 可为任意可哈希对象与值；
    - 缺省字节按 ``len(key) + 128`` 保守估算（key 需支持 len()，为 str
      键场景设计；其它键请显式传 byte_size）。

    线程：记账不加锁（GIL 下 OrderedDict 读写近似原子）；跨线程使用者
    按需自行加锁。
    """

    _OVERHEAD_ESTIMATE = 128

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(1, int(max_bytes))
        # key -> (value, byte_size)：逐条记账，替换/逐出时按各自字节扣减
        self._data: OrderedDict[Any, tuple[Any, int]] = OrderedDict()
        self._bytes = 0

    def get(self, key):
        """取条目并刷新 LRU 序；未命中返回 None。"""
        entry = self._data.get(key)
        if entry is None:
            return None
        self._data.move_to_end(key)
        return entry[0]

    def put(self, key, value, byte_size: int | None = None) -> None:
        """插入/替换条目（等价 ``cache[key] = value``，可显式给字节数）。

        缺省按 ``len(key) + 128`` 保守估算。单条超预算不入缓存（防御性
        移除同 key 旧条目，绝不留下按旧记账的陈旧条目）；超限后逐出
        最久未用，预算为硬上界。
        """
        if byte_size is None:
            byte_size = len(key) + self._OVERHEAD_ESTIMATE
        byte_size = max(1, int(byte_size))
        old = self._data.pop(key, None)
        if old is not None:
            self._bytes -= old[1]
        if byte_size > self._max_bytes:
            return  # 超预算条目不缓存（同 key 旧条目已在上面移除）
        self._data[key] = (value, byte_size)
        self._bytes += byte_size
        while self._bytes > self._max_bytes and len(self._data) > 1:
            _, victim = self._data.popitem(last=False)
            self._bytes -= victim[1]

    def __setitem__(self, key, value) -> None:
        self.put(key, value)

    def pop(self, key, default=None):
        """移除条目并返回其值；不存在返回 default。"""
        entry = self._data.pop(key, None)
        if entry is None:
            return default
        self._bytes -= entry[1]
        return entry[0]

    def clear(self) -> None:
        self._data.clear()
        self._bytes = 0

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key) -> bool:
        return key in self._data

    def __iter__(self):
        """迭代 key（dict 兼容；审计/调试用）。"""
        return iter(self._data)

    def keys(self):
        return self._data.keys()

    def total_bytes(self) -> int:
        return self._bytes

    def max_bytes(self) -> int:
        return self._max_bytes


# ============================================================================
# C2 解码帧复用层：按素材的有界解码帧复用
#
# **为什么需要它**（C0 实测，稳态 3 宠同一 idle clip）：30 秒内
# ``QImage(帧路径)`` 共 723 次，其中 482 次是同一 ``(素材, 帧号)`` 的重解
# （66.7%）——3 只宠各自把同一批 241 帧从头解一遍。单次解码实测
# ~1.75-2.07ms，重复部分是稳态 CPU 里唯一可归因的**数量级**项
# （``docs/CPU-PERFORMANCE-PLAN-2026-10-26.md`` §C2）。
#
# **它是什么**：一张进程级的 ``{(素材绝对路径规范化串, frame_index): QImage}``
# 表，供 ``pet/frameseq_clip.py`` 的三个解码点（预取 worker / ``jumpToFrame`` /
# ``warm_first_frame``）先查后解。命中即把**同一个** QImage 交给调用方（Qt 隐式
# 共享，零拷贝），未命中才真解码，解出的图按上限决定是否入表。
#
# **它不是什么**：不是 ``DecodeFanoutHub`` 那套"reader 线程持续发布 + 订阅者环形
# 缓冲"（那条链对帧序列 clip 从未生效，模型也不匹配，见 C2 合同前提事实 3）。
# 这里没有线程、没有定时器、没有发布/订阅，只有一张有界表。
#
# 只读所有权契约（与 C1 的 ``HIT_IMAGE_TAKE_OWNERSHIP`` 开关天然一致）
# --------------------------------------------------------------------
# 1. **入表的图永远不被写**。本模块不调用任何 QImage 原地写接口
#    （``bits()``/``scanLine()``/``setPixel*()``/``fill()``/``QPainter``）——只存
#    指针、读 ``sizeInBytes()``/``isNull()``。
# 2. 消费侧只能**读**，或自己 ``copy()`` 之后再改：``QImage.copy()`` 在 Qt 里是
#    写时复制，改副本不会碰到表里那一份。任何需要"原地改图"的代码路径都不许
#    拿到表里的对象（要改就先 copy）。
# 3. 与 ``pet/frameseq_clip.py`` 的解码侧约定一致：那里"只替换整张图、绝不往
#    已交付的缓冲里写"（``tests/test_perf_stats.py::
#    test_decode_side_never_writes_images_in_place`` 用 AST 钉住）。表里因此存
#    的是不可变图，共享给多个 clip/线程是安全的（Qt 引用计数是原子的）。
#
# 有界（内存红线）
# ----------------
# 两条硬上限，达到任一条即按 LRU 逐出，**逐出只会让占用下降**：
# ``MAX_ENTRIES``（条目数）与 ``MAX_BYTES``（``sizeInBytes()`` 之和，由
# ``ByteBudgetLru`` 保证 ``total_bytes() <= max_bytes()``）。单张图本身就超过
# ``MAX_BYTES`` 时不入表（否则"入表即越界"）。默认 3MiB ≈ 3 帧（一帧 640×360
# ARGB32 = 921 600 字节）：稳态 A/B 实测 3 帧档 private/ws 与基线持平，4 帧档
# private +2.3MiB（超红线），命中率却并不更高——见 ``MAX_BYTES`` 的注释与
# ``.scratch/assistant-45-completion/C2-DS-REPORT.md``。
#
# 线程
# ----
# 一把 ``_LOCK`` 保护存储引擎与计数，**临界区内不构造/解码 QImage**（大小在锁外
# 算好、逐出只做 popitem）——否则所有解码会被这把锁串行化，等于把并发解码换成
# 排队。GUI 线程（``jumpToFrame``）、共享预取线程、后台预热线程都会调这里。
#
# 开关
# ----
# ``ENABLED``（模块级，默认 **开**：纯收益层）——关掉时 ``lookup``/``store`` 首行
# 早退，产品代码与接入前逐调用等价（``PET_FRAME_CACHE=0`` 可让 A/B 在同一进程里
# 跑"关闭"档；不新增设置项、不读写配置文件）。
# ============================================================================

#: 复用层总开关（模块级默认开；A/B 或测试可关，关闭态 = 接入前行为）。
ENABLED = True

# ============================================================================
# 命中率自适应闸门（CPU 第四刀，2026-10-31）
#
# **为什么需要**（本批实测，``docs/PR-REPORT-CPU-CACHE-4-2026-10-31.md``）：
# ``store`` 单价 5.20 µs、``lookup`` 3.13 µs（累计 ≥1.2 s CPU 的微基准；成对背靠背
# 每帧合计 **6.20 µs**），而 **1 宠待机稳态命中率实测 0.0%**（20 s / 474 次查、
# 0 命中）——那段帧序列一圈
# 241 帧，复用距离 241 远大于容量 3 帧，所以"先查再存"每帧 6.20 µs 是纯开销
# （关闸之后实测 **0.803 µs/帧，−87.1%**）。
# 3 宠同素材时会真的命中（实测 7%–30%，逐素材 0%–37.5%），所以**不能一刀切关掉
# 复用层**：闸门必须按命中率自己判，而且要在"重新对齐"之后自己开回来。
#
# **经济学**（决策的唯一依据，不是感觉）：一次命中省下的是 ``QImage(path)``
# 2036–2271 µs，一次入表要付 5.20 µs ⇒ 命中率只要 > **0.24%** 就该继续入表。
# ``DISABLE_AFTER_MISSES = 512`` 次连续未命中意味着命中率 < 0.2%，正好落在盈亏
# 平衡点下方；512 次也覆盖 241 帧一圈的两倍，不会被一段长序列的抖动误判。
#
# **状态机**（三个状态，全部只碰标量与那张表，零线程零定时器）：
#
#   OPEN   —— 正常入表（产品默认起点，逐调用等于接入闸门之前）。
#            连续未命中攒到 ``DISABLE_AFTER_MISSES`` ⇒ 关闸：清空表、进 DORMANT。
#   DORMANT——``lookup`` **连键都不规范化**就返回 None（3.13 µs → 0.2 µs），
#            ``store`` 首行早退。每攒够 ``PROBE_EVERY`` 次查询武装一次试存。
#   PROBE  ——一次试存真的入表，随后 ``PROBE_WINDOW`` 次查询照常查表（够别的
#            clip 在同一帧上回来要）。命中 ⇒ 回 OPEN；否则丢条目回 DORMANT。
#
# **DORMANT 期的"看门"（2026-11-11，D3.1b 修自锁）**：上面那条"试存 + 16 次
# 查询"重开路径是**按 3 MiB（3 帧）容量**设计的，只能发现距离 ≤3 次的复用。
# 而预算是可以长到 48 MiB（≈52 帧）的——两条判据的尺度不一致，于是出现
# **自锁**：真复用存在但距离在 4–52 帧之间时，试存窗口永远抓不到，闸门永久
# 关死，48 MiB 档在生产路径上不可达（实测 8 宠：命中 2128 次后关闸，此后
# ``gate_opens=0``，整进程再没有一次命中）。
#
# 修法**不碰任何一张图**：DORMANT 期维护一张**只存键**的环形表
# （``SIGHT_RING`` 条 ``(路径串, 帧号)``，几十 KB），每次真解码落一条；同一键
# 在 ≤``SIGHT_RING`` 次解码内再次出现 = 一次"复用目击"。攒够
# ``OPEN_GROW_HITS`` 次目击 ⇒ 闸门重开**并一步放大到 48 MiB**（尺度和判据
# 对齐了：目击范围 64 帧 ≥ 48 MiB 折合的 52 帧）。
#
# 为什么目击要攒够 ``OPEN_GROW_HITS`` 而不是一次就放大：与开闸后放大的理由
# 同源（见该常量注释）——单宠的偶发复用攒不到，额度就一直是 3 MiB。
# 单宠的复用距离是**一整圈 241 帧**（实测 p50=482 帧、墙钟 20 s），远大于
# 环形表，所以单宠链路一条目击都攒不到、闸门保持休眠 —— 这正是设计要的
# （3 MiB / 0 命中，而不是 48 MiB / 0 命中）。
#
# **目击证据会过期，且整张环受一把锁保护**（2026-11-12，终审 D）。原来计数只增
# 不减：几段短促重复（每段之间夹着几百次无关解码）累计到阈值也能把额度撑到
# 48 MiB，而那些"重复"早已不可服务——重复是真的，稳定不是。现在目击按**解码
# 距离**记（``_SIGHT_SEQ``），早于 ``SIGHT_WINDOW`` 的在这里淘汰，所以偶发重用
# 永远攒不到阈值。环、集合、证据三者同处 ``_SIGHT_LOCK`` 下：它们由三个线程
# （GUI 跳帧 / 共享预取 / 后台预热）并发调用，原来的无锁写法可以留下"环里有、
# 集合里没有"的残局。守卫 ``tests/test_frame_cache_sighting.py``。
#
# 为什么探测必须"真存一张"：命中率只能靠命中来测，而命中要求表里真有那一帧。
# 试存成本摊到 ``PROBE_EVERY = 128`` 次查询上是 0.039 µs/次，探测期真查的成本
# 摊到同一分母上是 0.39 µs/次——合计 ≈0.83 µs（实测成对 0.803 µs），
# 仍比 OPEN 态的 6.20 µs 低 87%。
#
# 边界：``ENABLED = False`` 时闸门完全不参与（关闭态逐调用仍与接入前等价）；
# ``ADAPTIVE = False`` 时逐调用等于"永远入表"的老行为（A/B 与回退用）；
# ``clear()`` / ``reset_stats()`` / ``configure()`` 是口径边界，一律把闸门回 OPEN。
# ============================================================================

#: 自适应闸门总开关（默认开；A/B 与测试可关，关闭 = 接入闸门之前的行为）。
ADAPTIVE = True
#: 连续未命中多少次后停止入表（= 命中率跌破 0.2%，见上面的经济学）。
DISABLE_AFTER_MISSES = 512
#: 休眠期每隔多少次 ``lookup`` 武装一次试存。
PROBE_EVERY = 128
#: 试存之后允许真查多少次（够同一帧上的其它 clip 回来）。
PROBE_WINDOW = 16
#: 重开后攒够多少次命中才把额度放大到 48 MiB。
#:
#: 为什么不能"一次命中就放大"：单宠场景里同一帧偶尔会被连着要两次（预热/切 clip），
#: 一次命中就足以重开闸门，于是 48 MiB 被慢慢填满——实测单宠命中率 0.02% 却占满
#: 47.5 MiB（私有内存 95 → 141 MiB）。真复用（多宠同素材）每秒几十次命中，64 次
#: 不到 2 秒就攒够；单宠的偶发命中攒不到，额度就一直是 3 MiB。
OPEN_GROW_HITS = 64

#: 关闸期"只存键"的观察窗长度（次解码）。存键不存图 ⇒ 内存 ≈ 64 × ~100 B。
#:
#: 尺度必须 ≥ 48 MiB 档折合的帧数（≈52 帧），否则目击判据又会比它要判的容量小
#: ——那正是被修掉的自锁。取 64（与 ``OPEN_GROW_HITS``/``MAX_ENTRIES`` 同量级）。
#: 单宠复用距离是一整圈 241 帧，远大于本窗口 ⇒ 单宠攒不到目击，闸门保持休眠。
SIGHT_RING = 64

#: 目击证据的存活窗口（次真解码）。证据按**解码距离**过期，不是只增不减。
#:
#: 为什么必须有它（终审 D）：``_sight_hits`` 原来只累加，于是"几段短促重复 + 中间
#: 夹着几百次无关解码"的轨迹也能把累计值顶到 ``OPEN_GROW_HITS``，额度一步放到
#: 48 MiB，而那一刻根本没有可继续服务的复用——重复是真的，稳定不是。
#: 取值与闸门自己的耐心同量级（``DISABLE_AFTER_MISSES`` = 512）：闸门会因为 512 次
#: 连续未命中关掉，那么"512 次解码之前的复用"同样不该再当作现存证据。
SIGHT_WINDOW = 512

#: 闸门是否已关（True = 停止入表；休眠/探测两态共用这一个布尔 + ``_probe_live``）。
_gated = False
#: 开闸后已攒到的命中数（够 ``OPEN_GROW_HITS`` 才放大额度）
_open_hits = 0
#: 自上次命中以来的未命中数（OPEN 态用它判关闸）。
_misses_since_hit = 0
#: 休眠期已积累的查询数（到 ``PROBE_EVERY`` 武装一次试存）。
_dormant_lookups = 0
#: 下一次 ``store`` 是否当作试存（武装标志）。
_probe_armed = False
#: 试存之后还剩几次"照常查表"的额度（0 = 已回休眠）。
_probe_live = 0

# 闸门计数（``stats()`` 读，``reset_stats()`` 归零；报告用）
gate_closes = 0
gate_opens = 0
#: 休眠期被**完全绕过**（连键都没规范化）的 ``lookup`` 次数。
bypass_lookups = 0
#: 真正执行的试存次数。
probe_stores = 0

# 关闸期"只看键"的复用目击（见模块头 DORMANT 期的看门）
#: 已经过了多少次真解码：目击证据的"距离"坐标（只增，用于过期判定）。
_SIGHT_SEQ = 0
#: 环表：``(路径串, 帧号)``，最旧在前。成员判定用 ``_SIGHT_SET``（key -> 最近一次
#: 出现的 seq），两张表在 ``_SIGHT_LOCK`` 下同步增删，任何时刻键集合相等。
_SIGHT_RING: deque = deque()
_SIGHT_SET: dict = {}
#: 已发生的目击时刻（seq 递增；早于 ``SIGHT_WINDOW`` 的在这里就淘汰）。
_SIGHT_HITS: deque = deque()
#: 保护上面三样与目击计数的锁。**临界区内只做 O(1) 的容器操作**：不解码、不分配
#: 图、不调 ``_LOCK``（那把锁的身份见模块头「线程」段），因此不会把解码串行化。
_SIGHT_LOCK = threading.Lock()

#: 字节上限（按 ``QImage.sizeInBytes()`` 累加）。一帧 640×360 ARGB32 = 921 600 B。
#:
#: **R3 起 3 → 48 MiB（8 宠真机的实测结论，2026-11-10）**。历史取值 3 帧来自
#: 1–3 宠的 A/B（"容量不是命中率的瓶颈，只涨内存"），但那组样本的并发帧集太小；
#: R3 在**真机 8 宠**上重测（`evidence/45/r3-desktop-report.md` §6.8）：
#:
#: - 3 MiB（3 帧）：8 宠稳态命中率 **41.4%**、整树 CPU 均值 103.7%、p95 19.05 ms；
#: - 48 MiB（≈52 帧）：同场景命中率 **57.2%**、CPU 99.1%、p95 19.31 ms；
#:   叠加上"自驱运动 16 ms"的 tick 节奏后 CPU **83.9%**、p95 **18.81 ms**；
#: - 媒体增量私有内存：8 宠 166.7 MiB − 1 宠 96.6 MiB ≈ **70 MiB**，仍在 B13 的
#:   「≤128 MiB」判据内（余量 ≈58 MiB）。
#:
#: 为什么不是更大：重复解码的间隔中位 **225 ms**（独立探针 `decode_probe.py`），
#: 覆盖它需要 ≈36 MiB；再往上（覆盖整段 idle 素材 ≈212 MiB）直接撞 B13 的内存
#: 判据，且命中率增长趋于平坦（57.2% → 65.6% 是 tick 变化带来的，不是容量）。
BUDGET_OPEN_BYTES = 48 * 1024 * 1024
#: 休眠态容量：命中率跌破盈亏点后只留这么点（= 改前的 3 帧档）。
#:
#: 为什么必须跟着闸门缩：**单宠**场景里一段素材的回放距离是整圈（241 帧 ≫ 容量），
#: 实测命中率 0%，闸门会关；此时若仍保留 48 MiB 上限，试存/偶发命中会让表慢慢
#: 填满——单宠私有内存实测从 95.1 涨到 141.8 MiB，换来 0% 命中。容量只在
#: "命中真的发生"（闸门重开）时才放大，这是 B13 媒体内存预算的实际用法。
BUDGET_DORMANT_BYTES = 3 * 1024 * 1024
#: 当前生效的字节上限（统计口径读它）。
#:
#: **起步就是小额度**：进程刚起来时没有任何"复用存在"的证据，直接按 48 MiB 起步
#: 会让单宠场景（命中率 0.02%）先把表填满——实测私有内存 95 → 141 MiB。命中攒够
#: ``OPEN_GROW_HITS`` 次才放大（多宠同素材 <2 s 就到；单宠永远到不了）。
MAX_BYTES = BUDGET_DORMANT_BYTES
#: 条目数上限（与字节上限同时生效，取先到者）。字节上限管内存，条目数管"帧很小
#: 时不许无界扩条目"。48 MiB 折合约 52 张 640×360 帧，留 25% 余量取 64。
MAX_ENTRIES = 64

_LOCK = threading.Lock()
#: 存储引擎：字节记账与"超预算即逐出最久未用"完全复用 ByteBudgetLru。
_LRU = ByteBudgetLru(MAX_BYTES)

# 计数（进程级累计；``stats()`` 读，``reset_stats()`` 归零）
hits = 0
misses = 0
evictions = 0
admitted = 0


def normalize(path) -> str | None:
    """素材路径的规范化键（Windows 大小写不敏感必须归一）。

    绝对化 + ``normcase``：同一素材写成相对/绝对、大小写不同、分隔符不同，都
    落到**同一个** key。失败（空路径/类型不对）返回 ``None``——调用方按"不进
    复用层"处理，绝不让一个坏路径抛到预取线程上。

    ``realpath`` 刻意不用：它会为每次调用打一次文件系统（Windows 上还要查
    重解析点），而帧路径是产品自己拼出来的，没有软链接参与；素材目录改名换代
    时路径本身就变了，键自然分开。
    """
    try:
        text = os.fspath(path)
    except TypeError:
        return None
    if not text:
        return None
    try:
        return os.path.normcase(os.path.abspath(text))
    except (OSError, ValueError):
        return None


def _key(path, frame_index) -> tuple[str, int] | None:
    norm = normalize(path)
    if norm is None:
        return None
    try:
        return (norm, int(frame_index))
    except (TypeError, ValueError):
        return None


def _image_bytes(img) -> int:
    """这张图的字节数（非 QImage/已毁包装一律 0 = 不入表）。"""
    try:
        return int(img.sizeInBytes())
    except (AttributeError, RuntimeError, TypeError):
        return 0


def lookup(path, frame_index):
    """查复用层：命中返回**共享的** QImage（不得原地写），未命中返回 ``None``。

    三态（见模块头「命中率自适应闸门」）：OPEN 正常查；DORMANT 连键都不规范化
    就返回 ``None``（并在这里攒 ``PROBE_EVERY`` 武装下一次试存）；PROBE 照常查
    （试存的那一条可能就是这一帧）。
    """
    if not ENABLED:
        return None
    if ADAPTIVE and _gated and _probe_live <= 0 and not _probe_armed:
        _note_dormant_lookup()
        return None
    key = _key(path, frame_index)
    if key is None:
        return None
    global hits, misses
    gauge_reset = False
    with _LOCK:
        img = _LRU.get(key)
        if img is None:
            misses += 1
            hit = False
        else:
            hits += 1
            hit = True
        if ADAPTIVE:
            gauge_reset = _adapt_on_lookup_locked(hit)
    # 计数器镜像到 C0 观测通道（在锁外做，临界区只碰字典）
    if perf_stats.ENABLED:
        if hit:
            perf_stats.note_frame_cache_hit()
        else:
            perf_stats.note_frame_cache_miss()
        if gauge_reset:
            perf_stats.note_frame_cache_occupancy(0, 0)
    return img


def store(path, frame_index, img) -> bool:
    """按上限决定是否把刚解出的图入表；返回是否真的入表。

    ``img`` 为空/坏帧、单张超 ``MAX_BYTES``、或键不可规范化时一律不入表（这类
    条目要么没价值，要么会顶掉所有别的条目）。入表后这张图**归复用层与调用方
    共享**：谁都不许原地写它。

    闸门关着（``_gated``）且没武装试存时，首行就返回 ``False``——这条早退就是
    本刀"0 命中场景不付钱"的落点（实测每帧 lookup+store 合计 0.803 µs vs 改前
    6.202 µs）。
    """
    global evictions, admitted, _probe_armed, _probe_live, probe_stores
    if not ENABLED or img is None:
        return False
    if ADAPTIVE and _gated and not _probe_armed:
        # 关闸期：不存图，但用"只存键"的环形表看真复用是否还在（见模块头）。
        # 这一步是自锁的修复点：它是 DORMANT 期唯一能重开闸门的证据来源。
        _sight_touch(path, frame_index)
        return False
    try:
        if img.isNull():
            return False
    except (AttributeError, RuntimeError, TypeError):
        return False
    size = _image_bytes(img)
    if size <= 0 or size > MAX_BYTES:
        return False
    key = _key(path, frame_index)
    if key is None:
        return False
    with _LOCK:
        probing = ADAPTIVE and _gated and _probe_armed
        had_entry = key in _LRU
        before = len(_LRU)
        _LRU.put(key, img, size)
        stored = key in _LRU
        if stored:
            _trim_entries_locked()          # 条目数上限（字节上限由存储引擎自己逐出）
        # 逐出计数按条目数差额算：两种上限共用这一个口径（不重复计）
        evicted = max(0, before + (0 if had_entry else 1) - len(_LRU)) if stored else 0
        if stored:
            admitted += 1
        evictions += evicted
        if probing:
            # 试存落地：解除武装，给后面的查询开一个"照常查表"的窗口（抓命中）；
            # 序列号口径（``_dormant_lookups``）归零，下次再攒 PROBE_EVERY 次。
            _probe_armed = False
            probe_stores += 1
            if stored:
                _probe_live = PROBE_WINDOW
        used_bytes, used_entries = _LRU.total_bytes(), len(_LRU)
    if perf_stats.ENABLED:
        if evicted:
            perf_stats.note_frame_cache_evict(evicted)
        perf_stats.note_frame_cache_occupancy(used_entries, used_bytes)
    return stored


# --------------------------------------------------------------------- 闸门内部
def _note_dormant_lookup() -> None:
    """休眠期一次查询：只做三个整数比较，够 ``PROBE_EVERY`` 次就武装试存。

    计数**不加锁**：这些计数器只决定"下一次试存什么时候发生"，跨线程偶尔多算
    或少算一次不改变任何正确性（表本身仍由 ``_LOCK`` 保护）。这里刻意不进临界区
    ——休眠期省下的就是这把锁 + 一次键规范化。
    """
    global _dormant_lookups, _probe_armed, bypass_lookups
    bypass_lookups += 1
    _dormant_lookups += 1
    if _dormant_lookups >= PROBE_EVERY:
        _dormant_lookups = 0
        _probe_armed = True


def _sight_touch(path, frame_index) -> None:
    """关闸期一次真解码：往"只存键"的环形表里记一条，攒复用目击。

    **只碰键，不碰图**：这里既不做 ``sizeInBytes()`` 也不留 QImage 引用，所以
    无论攒到多少次目击都不会多占一帧的内存（环表上限 ``SIGHT_RING`` 条元组）。

    键用 ``os.fspath`` 的原始路径串而不是 ``normalize()`` 的 abspath+normcase：
    后者每次要打一次 ``os.path.abspath``（~1-2 µs），而已知单帧的总预算只有
    ~0.8 µs。目击判据只要求**同一次运行内自洽**（产品拼帧路径的方式是确定的），
    不需要跨大小写/相对路径归一，所以便宜的键就够。

    攒够 ``OPEN_GROW_HITS`` 次目击 ⇒ ``_open_from_sighting()``：闸门重开并一步
    放大到 ``BUDGET_OPEN_BYTES``。

    **证据会过期**（终审 D）：目击记的是 seq，超过 ``SIGHT_WINDOW`` 次解码还没
    复现的那些在这里就淘汰，所以"短促重复 + 大段无关解码"永远攒不到阈值。
    **环、集合、证据三者同一把锁**：原来的无锁写法让 deque/set/计数可能互不
    一致（环里有、集合里没有），而调用方是三个线程（GUI 跳帧/共享预取/后台预热）。
    """
    global _SIGHT_SEQ
    try:
        key = (os.fspath(path), int(frame_index))
    except (TypeError, ValueError):
        return
    opened = False
    with _SIGHT_LOCK:
        _SIGHT_SEQ += 1
        seq = _SIGHT_SEQ
        if key in _SIGHT_SET:
            _SIGHT_HITS.append(seq)
            _prune_sight_locked(seq)
            opened = len(_SIGHT_HITS) >= OPEN_GROW_HITS
        else:
            _SIGHT_RING.append(key)
            _SIGHT_SET[key] = seq
            while len(_SIGHT_RING) > SIGHT_RING:
                _SIGHT_SET.pop(_SIGHT_RING.popleft(), None)
            _prune_sight_locked(seq)
    if opened:
        # 放锁再开闸：``_open_from_sighting`` 要拿 ``_LOCK``（再拿 ``_SIGHT_LOCK``），
        # 在本锁内调用就是锁序倒置。
        _open_from_sighting()


def _prune_sight_locked(seq: int) -> None:
    """淘汰过期的目击证据（**调用方持 ``_SIGHT_LOCK``**）。"""
    horizon = seq - SIGHT_WINDOW
    while _SIGHT_HITS and _SIGHT_HITS[0] <= horizon:
        _SIGHT_HITS.popleft()


def _sight_reset() -> None:
    """清掉目击证据（口径边界：``clear``/``reset_stats``/``configure``/重开）。

    素材代次变了之后，"上一代存在复用"对新素材不成立，不能拿旧目击把闸门顶开。
    """
    with _SIGHT_LOCK:
        _SIGHT_RING.clear()
        _SIGHT_SET.clear()
        _SIGHT_HITS.clear()


def _open_from_sighting() -> None:
    """攒够复用目击 ⇒ 重开闸门并把额度一步放大到 ``BUDGET_OPEN_BYTES``。

    与"命中一次只开闸、不放大"的那条路径分开，因为证据强度不同：一次命中可能
    是预热/切 clip 的偶发重复（见 ``OPEN_GROW_HITS`` 注释），而这里已经是
    ``OPEN_GROW_HITS`` 次、且每次都在 ``SIGHT_RING`` 次解码以内 —— 正是 48 MiB
    档能装下的复用距离。分两级走会让 3 帧容量先接住一段必然命中不了的流量。

    内存仍由 ``ByteBudgetLru`` 硬上界兜住（放大后 ≤ ``BUDGET_OPEN_BYTES``）；若
    放大后复用并不存在，``DISABLE_AFTER_MISSES`` 次连续未命中会重新关闸并按
    ``BUDGET_DORMANT_BYTES`` 逐出——状态机仍然可逆。
    """
    global _gated, _probe_live, _probe_armed, gate_opens, _open_hits
    global _misses_since_hit, _dormant_lookups
    with _LOCK:
        _gated = False
        _probe_live = 0
        _probe_armed = False
        _open_hits = 0
        _misses_since_hit = 0
        _dormant_lookups = 0
        gate_opens += 1
        _shrink_budget_locked(BUDGET_OPEN_BYTES)
        used_bytes, used_entries = _LRU.total_bytes(), len(_LRU)
    _sight_reset()
    if perf_stats.ENABLED:
        perf_stats.note_frame_cache_occupancy(used_entries, used_bytes)


def _adapt_on_lookup_locked(hit: bool) -> bool:
    """闸门记账（**调用方已持 ``_LOCK``**，不做任何 QImage/分配工作）。

    返回是否顺带把表清空了（调用方据此在锁外把占用 gauge 归零）。
    """
    global _misses_since_hit, _probe_live, _gated, gate_closes, gate_opens
    global _open_hits
    if hit:
        _misses_since_hit = 0
        if _gated:
            _gated = False
            _probe_live = 0
            gate_opens += 1
            _open_hits = 0
            # 一次命中只证明"曾经复用"，还不足以付 48 MiB：先保持小额度，
            # 攒够 ``OPEN_GROW_HITS`` 次命中再放大（见该常量注释）
            _shrink_budget_locked(BUDGET_DORMANT_BYTES)
        else:
            _open_hits += 1
            if _open_hits >= OPEN_GROW_HITS:
                _shrink_budget_locked(BUDGET_OPEN_BYTES)   # 复用被反复证明 → 放大
        return False
    _misses_since_hit += 1
    if _gated:
        if _probe_live > 0:
            _probe_live -= 1
            if _probe_live == 0:
                # 试存窗口没人回来要：丢掉那条（免得一直挂着旧素材的图）
                had = len(_LRU) > 0
                _LRU.clear()
                return had
        return False
    if _misses_since_hit >= DISABLE_AFTER_MISSES:
        _gated = True
        _probe_live = 0
        _misses_since_hit = 0
        gate_closes += 1
        had = len(_LRU) > 0
        _shrink_budget_locked(BUDGET_DORMANT_BYTES)   # 0 命中场景不再占 48 MiB
        return had
    return False


def _shrink_budget_locked(budget: int) -> int:
    """把生效预算切成 ``budget``（**调用方持 ``_LOCK``**）；返回被丢掉的条目数。

    缩小：立即按新上限逐出（调用后占用单调不涨）。
    放大：**条目按 LRU 序搬过去**。改前放大等于换一个空表，于是"额度刚够用就被
    清空"——一路攒到放大那一刻的条目全部重解一遍（8 宠实测：放大前后各一次
    逐出/重解突发）。放大不搬家的原注释假设"开闸前的表已被清空"，但开闸路径
    有两处（命中开闸、目击开闸）都不清表，假设不成立。
    """
    global MAX_BYTES, _LRU
    budget = max(1, int(budget))
    if budget == MAX_BYTES:
        return 0
    old = _LRU
    old_entries = len(old)
    MAX_BYTES = budget
    rebuilt = ByteBudgetLru(budget)
    if budget > old.max_bytes():
        for key in list(old):                 # 迭代序 = LRU 序（最久 → 最新）
            img = old.get(key)
            rebuilt.put(key, img, _image_bytes(img))
    _LRU = rebuilt
    return old_entries - len(rebuilt)


def _reset_gate() -> None:
    """把闸门回 OPEN 并清掉闸门计数（口径边界：``clear``/``reset_stats``/
    ``configure``）。``bypass_lookups`` 等累计量归 ``reset_stats`` 管。"""
    global _gated, _misses_since_hit, _dormant_lookups, _probe_armed, _probe_live
    global _open_hits
    _gated = False
    _open_hits = 0
    _misses_since_hit = 0
    _dormant_lookups = 0
    _probe_armed = False
    _probe_live = 0
    _sight_reset()


def _trim_entries_locked() -> int:
    """条目数上限（**调用方已持锁**）：从最久未用端逐出，返回逐出条目数。"""
    evicted = 0
    while len(_LRU) > MAX_ENTRIES:
        oldest = next(iter(_LRU), None)
        if oldest is None:
            break
        _LRU.pop(oldest)
        evicted += 1
    return evicted


def clear() -> None:
    """丢掉全部条目（占用归零），并把自适应闸门复位到"开"。

    调用点：角色切换/窗口关闭这类"素材代次"边界，以及测试与 A/B 的口径隔离。
    累计计数（hits/misses/evictions）不清（它们是 lifetime 数字，要看单次口径
    用 ``reset_stats()``）。

    闸门复位是必须的：``clear()`` 意味着**素材代次变了**（换角色/换动画/重建
    窗口），上一代攒下的"一直不命中"结论对新素材没有意义——不复位就会拿着旧
    结论把新素材的复用一起关掉。复位只碰几个标量（零成本）。
    """
    with _LOCK:
        _LRU.clear()
    _reset_gate()
    if perf_stats.ENABLED:
        perf_stats.note_frame_cache_occupancy(0, 0)


def reset_stats() -> None:
    """清零累计计数（含闸门计数）与占用（只给测量/测试用；产品路径不调用）。"""
    global hits, misses, evictions, admitted
    global gate_closes, gate_opens, bypass_lookups, probe_stores
    with _LOCK:
        hits = 0
        misses = 0
        evictions = 0
        admitted = 0
        gate_closes = 0
        gate_opens = 0
        bypass_lookups = 0
        probe_stores = 0
    clear()


def configure(max_entries: int | None = None, max_bytes: int | None = None) -> None:
    """改上限（测试与测量脚本用：同一份代码跑不同容量档）。

    字节上限变了就换一个同预算的存储引擎，按 LRU 序把幸存条目搬过去（顺序保留
    → 逐出顺序不变）；改小立即按新上限逐出，因此调用后占用单调不涨。
    改上限同时把自适应闸门复位（容量变了，"一直不命中"的旧结论不再成立）。
    """
    global MAX_ENTRIES, MAX_BYTES, _LRU, evictions, BUDGET_OPEN_BYTES
    if max_bytes is not None:
        BUDGET_OPEN_BYTES = max(1, int(max_bytes))
    if max_entries is not None:
        MAX_ENTRIES = max(1, int(max_entries))
    evicted = 0
    with _LOCK:
        if max_bytes is not None and int(max_bytes) != MAX_BYTES:
            MAX_BYTES = max(1, int(max_bytes))
            survivors = [(key, _LRU.get(key)) for key in list(_LRU)]
            rebuilt = ByteBudgetLru(MAX_BYTES)
            for key, img in survivors:            # 迭代序 = LRU 序（最久 → 最新）
                rebuilt.put(key, img, _image_bytes(img))
            _LRU = rebuilt
        evicted = _trim_entries_locked()
        evictions += evicted
        used_bytes, used_entries = _LRU.total_bytes(), len(_LRU)
    _reset_gate()
    if perf_stats.ENABLED:
        if evicted:
            perf_stats.note_frame_cache_evict(evicted)
        perf_stats.note_frame_cache_occupancy(used_entries, used_bytes)


def stats() -> dict:
    """当前占用 + 累计命中/未命中 + 闸门状态（报告与测量用；允许分配）。

    闸门字段（CPU 第四刀）：``adaptive``（闸门开关）/ ``gated``（当前是否停止
    入表）/ ``gate_closes`` / ``gate_opens`` / ``bypass_lookups``（休眠期被完全
    绕过的查询次数）/ ``probe_stores``（真发生的试存次数）/
    ``misses_since_hit``（OPEN 态攒了多少次未命中）。
    """
    with _LOCK:
        entries = len(_LRU)
        used = _LRU.total_bytes()
        hit_count, miss_count = hits, misses
        evicted, admitted_count = evictions, admitted
        gated = _gated
        closes, opens = gate_closes, gate_opens
        bypassed, probes = bypass_lookups, probe_stores
        since_hit = _misses_since_hit
        # 环长与证据条数各是一次 len()（GIL 下原子）；``_SIGHT_LOCK`` 只护写入的
        # 一致性，读侧不需要为一次长度查询进临界区。
        sightings = len(_SIGHT_HITS)
    total = hit_count + miss_count
    return {
        "enabled": ENABLED,
        "adaptive": ADAPTIVE,
        "gated": gated,
        "gate_closes": closes,
        "gate_opens": opens,
        "bypass_lookups": bypassed,
        "probe_stores": probes,
        "sight_hits": sightings,
        "sight_ring": len(_SIGHT_RING),
        "misses_since_hit": since_hit,
        "entries": entries,
        "bytes": used,
        "hits": hit_count,
        "misses": miss_count,
        "hit_rate": round(hit_count / total, 4) if total else 0.0,
        "evictions": evicted,
        "admitted": admitted_count,
        "max_entries": MAX_ENTRIES,
        "max_bytes": MAX_BYTES,
    }


def _configure_from_env() -> None:
    """``PET_FRAME_CACHE=0`` 关闭复用层、``PET_FRAME_CACHE_ADAPTIVE=0`` 关掉自适应
    闸门（A/B 用；导入时一次，同 ``PET_FRAME_STATS`` 的先例）。**不是**设置项：
    不写配置、不出现在设置页、不影响产品默认。"""
    value = os.environ.get("PET_FRAME_CACHE")
    if value is not None and value.strip().lower() in {"0", "false", "off", "no"}:
        global ENABLED
        ENABLED = False
    adaptive = os.environ.get("PET_FRAME_CACHE_ADAPTIVE")
    if adaptive is not None and adaptive.strip().lower() in {"0", "false", "off", "no"}:
        global ADAPTIVE
        ADAPTIVE = False


_configure_from_env()
