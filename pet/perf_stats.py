# -*- coding: utf-8 -*-
"""帧管线可观测计数器（C0）：默认关闭，关闭时**零分配零调用**。

与 ``pet/perfstats.py`` 的分工（两个模块刻意不合并，见批 10A 报告第 6 项）：
``perfstats`` 走 ``{动态名字: {count, total}}`` 账本，服务 webm/rebuild/paint
的**计时**打点（名字由调用点字符串给出，账本无界但名字集合固定）；本模块是
帧管线专用的**定长 int 槽位 + 有界 (path, frame) 表**，服务的是"每帧都会发生、
必须逐类分开数"的计数，且必须能证明关闭态零分配。两者互不导入。

为什么不是"多写几个 perfstats.note(name)"：``note(name)`` 的 ``name`` 是字符串，
每次打点都要走一次 dict 查找，而 ``decode_same_path_frame`` 的键是
``(path, frame_index)``（动态、数千个），必须配一张**有界**表——否则观测本身
就是一次无界内存增长（违反 CPU 计划的硬约束 2）。

零开销论证（``ENABLED=False``，默认）：
- 产品代码每个打点都写成 ``if perf_stats.ENABLED:`` 的形式：关闭时只付
  **一次模块属性读取 + 一次条件跳转**，不调用任何函数、不取 ``perf_counter()``、
  不构造元组/字典/字符串（``tests/test_perf_stats.py::
  test_disabled_calls_allocate_nothing`` 用 ``tracemalloc`` 峰值差 == 0 断言，
  阈值依据写在该用例里）；
- 每个 ``note_*`` 函数自己的首行也是同一个守卫（防御直接调用），因此"忘了在
  调用点加守卫"的写法同样不会记账。

开启后（``enable()`` / 进程启动前设 ``PET_FRAME_STATS``）：一次 ``_LOCK``
临界区 + 若干个 ``int += 1``。计数本身无界风险为零（固定槽位），唯一的有界表
是 ``_decode_keys``（≤ ``MAX_DECODE_KEYS`` 个 key，满了按固定策略停记并计
``decode_key_overflow``）。

线程：打点来自 GUI 线程（paint/rebuild/命中/直读解码）与预取 worker 线程
（``decode_path`` 的 prefetch）以及 decode_fanout 的 reader 线程，全部经
``_LOCK`` 串行化，杜绝"丢一次累加"式的软错误。关闭态永远不碰这把锁。
"""
from __future__ import annotations

import os
import threading

ENABLED = False

#: 单条 ``(path, frame_index)`` key 表的硬上限（合同 O1.2：≤ 512；
#: 满了**停记新 key**、已记的 key 继续累加，另计 overflow——绝不无界增长）。
MAX_DECODE_KEYS = 512

# 解码来源标签（合同 O1.3 的三分类；调用点用常量，不做字符串拼接）
SOURCE_PREFETCH = 0        # frameseq_clip._PrefetchWorker.prefetch（后台预取）
SOURCE_SYNC_FALLBACK = 1   # frameseq_clip._check_prefetch_watchdog 的同步兜底直读
SOURCE_DIRECT = 2          # frameseq_clip.jumpToFrame / warm_first_frame（前台直读）

# ---- 计数字段（模块级 int；快照经 snapshot() 浅拷贝出去）--------------------
decode_prefetch = 0
decode_sync_fallback = 0
decode_direct = 0
#: ``decode_direct`` 的**子集**：warm_first_frame 那一路（后台预热线程直读）。
#: 单独记是因为"预热解码"与"拖拽/复位跳帧"是同一条记法、完全不同的频次来源；
#: 报告里相加时**不要**把它再加一遍。
decode_warm = 0
#: 表内已有的 key 再解一次（= 重复解码命中次数）
decode_repeat = 0
#: 新 key 入表次数（≤ MAX_DECODE_KEYS）
decode_new_key = 0
#: 表满后因停记而丢掉的 key 次数
decode_key_overflow = 0
#: frameseq 到期帧未就绪（``_advance`` 走"等待预取"分支）的 tick 次数
frame_due_missing = 0
#: ``_hit_image`` 深拷贝次数（C1 开关打开后应为 0）
hit_copy = 0
#: ``_hit_image`` 直接持有帧图像（不拷贝）次数
hit_alias = 0
paint_calls = 0
#: 上报给 overlay 的脏矩形并集面积之和（像素；重复上报按次计，属**上界**）
paint_dirty_px = 0
#: 实际绘制的像素数（pixmap 物理像素面积之和；对应真实 drawPixmap 成本）
paint_px = 0
frame_rebuild = 0
scale_calls = 0
mirror_calls = 0
#: decode_fanout：源 reader 线程每解出一帧扇出一次
fanout_publish = 0
#: decode_fanout：向订阅者环形缓冲实际投递次数（每帧 × 每订阅者）
fanout_deliver = 0
#: decode_fanout：环形缓冲满而丢最旧帧的次数
fanout_drop = 0
#: decode_fanout：订阅者 poll 拿到帧 / 拿到空 / 拿到 end|abort 的次数
fanout_feed_frame = 0
fanout_feed_none = 0
fanout_feed_end = 0
# ---- C2 解码帧复用层（``pet/frame_cache.py``）：命中/未命中/逐出/占用 ----------
#: 复用层命中次数（= 省掉的 ``QImage(路径)`` 解码次数）
frame_cache_hit = 0
#: 复用层未命中次数（= 真发生的解码次数）
frame_cache_miss = 0
#: 因上限（条目数/字节数）被逐出的条目数
frame_cache_evict = 0
#: 复用层当前条目数（**gauge**，每次入表/逐出/清空后刷新；不是累计量）
frame_cache_entries = 0
#: 复用层当前占用字节（**gauge**，``QImage.sizeInBytes()`` 之和）
frame_cache_bytes = 0

_LOCK = threading.Lock()
#: ``{(path, frame_index): 解码次数}``——有界（≤ MAX_DECODE_KEYS），满了停记。
_decode_keys: dict[tuple[str, int], int] = {}

_INT_FIELDS = (
    "decode_prefetch", "decode_sync_fallback", "decode_direct", "decode_warm",
    "decode_repeat", "decode_new_key", "decode_key_overflow",
    "frame_due_missing", "hit_copy", "hit_alias",
    "paint_calls", "paint_dirty_px", "paint_px",
    "frame_rebuild", "scale_calls", "mirror_calls",
    "fanout_publish", "fanout_deliver", "fanout_drop",
    "fanout_feed_frame", "fanout_feed_none", "fanout_feed_end",
    "frame_cache_hit", "frame_cache_miss", "frame_cache_evict",
    "frame_cache_entries", "frame_cache_bytes",
)


# --------------------------------------------------------------------- 开关
def enable() -> None:
    """开启记账（幂等）。下一帧起生效。"""
    global ENABLED
    ENABLED = True


def disable() -> None:
    """关闭记账（幂等）：之后每个打点只付一次布尔判断。"""
    global ENABLED
    ENABLED = False


def reset() -> None:
    """清空全部计数与 key 表（保留开关状态）。"""
    global decode_prefetch, decode_sync_fallback, decode_direct, decode_warm
    global decode_repeat, decode_new_key, decode_key_overflow
    global frame_due_missing, hit_copy, hit_alias
    global paint_calls, paint_dirty_px, paint_px
    global frame_rebuild, scale_calls, mirror_calls
    global fanout_publish, fanout_deliver, fanout_drop
    global fanout_feed_frame, fanout_feed_none, fanout_feed_end
    global frame_cache_hit, frame_cache_miss, frame_cache_evict
    global frame_cache_entries, frame_cache_bytes
    with _LOCK:
        decode_prefetch = 0
        decode_sync_fallback = 0
        decode_direct = 0
        decode_warm = 0
        decode_repeat = 0
        decode_new_key = 0
        decode_key_overflow = 0
        frame_due_missing = 0
        hit_copy = 0
        hit_alias = 0
        paint_calls = 0
        paint_dirty_px = 0
        paint_px = 0
        frame_rebuild = 0
        scale_calls = 0
        mirror_calls = 0
        fanout_publish = 0
        fanout_deliver = 0
        fanout_drop = 0
        fanout_feed_frame = 0
        fanout_feed_none = 0
        fanout_feed_end = 0
        frame_cache_hit = 0
        frame_cache_miss = 0
        frame_cache_evict = 0
        frame_cache_entries = 0
        frame_cache_bytes = 0
        _decode_keys.clear()


# --------------------------------------------------------------------- 快照
def snapshot() -> dict:
    """全部计数的一份**浅拷贝** int 快照（改返回值不影响内部状态）。

    额外给两个派生量：``decode_total`` = prefetch+sync_fallback+direct
    （三分类互斥，warm 是 direct 的子集、**不**计入），``decode_key_count``
    = 当前 key 表大小；``frame_cache_total`` = 命中+未命中（复用层被查的总次数）
    与 ``frame_cache_hit_rate``（0.0–1.0，一次都没查过时为 0.0）。
    """
    with _LOCK:
        snap = {name: globals()[name] for name in _INT_FIELDS}
        snap["decode_key_count"] = len(_decode_keys)
    snap["decode_total"] = (snap["decode_prefetch"] + snap["decode_sync_fallback"]
                            + snap["decode_direct"])
    cache_total = snap["frame_cache_hit"] + snap["frame_cache_miss"]
    snap["frame_cache_total"] = cache_total
    snap["frame_cache_hit_rate"] = (
        round(snap["frame_cache_hit"] / cache_total, 4) if cache_total else 0.0)
    return snap


def decode_table() -> list:
    """``(path, frame_index, count)`` 按次数降序（报告/诊断用，允许分配）。"""
    with _LOCK:
        return sorted(((p, f, c) for (p, f), c in _decode_keys.items()),
                      key=lambda item: (-item[2], item[0], item[1]))


# --------------------------------------------------------------------- 打点
def note_decode_prefetch(path, frame_index) -> None:
    """后台预取解码（``_PrefetchWorker.prefetch``）。"""
    global decode_prefetch
    if not ENABLED:
        return
    with _LOCK:
        decode_prefetch += 1
        _record_key(path, frame_index)


def note_decode_sync_fallback(path, frame_index) -> None:
    """预取看门狗的同步兜底直读（worker 挂死时的降级路径）。"""
    global decode_sync_fallback
    if not ENABLED:
        return
    with _LOCK:
        decode_sync_fallback += 1
        _record_key(path, frame_index)


def note_decode_direct(path, frame_index) -> None:
    """前台同步直读（``jumpToFrame``：拖拽/复位跳帧）。"""
    global decode_direct
    if not ENABLED:
        return
    with _LOCK:
        decode_direct += 1
        _record_key(path, frame_index)


def note_decode_warm(path, frame_index) -> None:
    """``warm_first_frame`` 的预热直读；同时记入 ``decode_direct``（子集关系）。"""
    global decode_direct, decode_warm
    if not ENABLED:
        return
    with _LOCK:
        decode_direct += 1
        decode_warm += 1
        _record_key(path, frame_index)


def note_frame_due_missing() -> None:
    """frameseq 到期帧未就绪（``_advance`` 的等待分支）。"""
    global frame_due_missing
    if not ENABLED:
        return
    with _LOCK:
        frame_due_missing += 1


def note_hit_copy() -> None:
    """``_hit_image`` 深拷贝发生一次。"""
    global hit_copy
    if not ENABLED:
        return
    with _LOCK:
        hit_copy += 1


def note_hit_alias() -> None:
    """``_hit_image`` 直接持有帧图像（C1 不拷贝路径）。"""
    global hit_alias
    if not ENABLED:
        return
    with _LOCK:
        hit_alias += 1


def note_paint() -> None:
    """sprite 绘制调用一次。"""
    global paint_calls
    if not ENABLED:
        return
    with _LOCK:
        paint_calls += 1


def note_dirty_px(pixels: int) -> None:
    """上报一次脏区（像素数）。"""
    global paint_dirty_px
    if not ENABLED:
        return
    with _LOCK:
        paint_dirty_px += pixels


def note_paint_px(pixels: int) -> None:
    """实际绘制像素数（pixmap 物理像素面积）。"""
    global paint_px
    if not ENABLED:
        return
    with _LOCK:
        paint_px += pixels


def note_frame_rebuild() -> None:
    """帧重建真正发生一次（签名变化且重建成功）。"""
    global frame_rebuild
    if not ENABLED:
        return
    with _LOCK:
        frame_rebuild += 1


def note_scale() -> None:
    """Smooth 缩放实际执行一次。"""
    global scale_calls
    if not ENABLED:
        return
    with _LOCK:
        scale_calls += 1


def note_mirror() -> None:
    """左右镜像实际执行一次。"""
    global mirror_calls
    if not ENABLED:
        return
    with _LOCK:
        mirror_calls += 1


def note_fanout_publish() -> None:
    """decode_fanout：源 reader 解出一帧。"""
    global fanout_publish
    if not ENABLED:
        return
    with _LOCK:
        fanout_publish += 1


def note_fanout_deliver(count: int) -> None:
    """decode_fanout：向订阅者投递 ``count`` 帧。"""
    global fanout_deliver
    if not ENABLED:
        return
    with _LOCK:
        fanout_deliver += count


def note_fanout_drop() -> None:
    """decode_fanout：环形缓冲满丢一帧。"""
    global fanout_drop
    if not ENABLED:
        return
    with _LOCK:
        fanout_drop += 1


def note_fanout_feed(kind: str) -> None:
    """decode_fanout：订阅者 poll 结果（``'frame'`` / ``'none'`` / ``'end'``）。

    只在开启态调用，故这里的字符串比较不影响关闭态开销。
    """
    global fanout_feed_frame, fanout_feed_none, fanout_feed_end
    if not ENABLED:
        return
    with _LOCK:
        if kind == "frame":
            fanout_feed_frame += 1
        elif kind == "none":
            fanout_feed_none += 1
        else:
            fanout_feed_end += 1


# ------------------------------------------- C2 解码帧复用层（pet/frame_cache.py）
def note_frame_cache_hit() -> None:
    """复用层命中一次（= 省掉一次 ``QImage(路径)`` 解码）。"""
    global frame_cache_hit
    if not ENABLED:
        return
    with _LOCK:
        frame_cache_hit += 1


def note_frame_cache_miss() -> None:
    """复用层未命中一次（这一次必然真解码）。"""
    global frame_cache_miss
    if not ENABLED:
        return
    with _LOCK:
        frame_cache_miss += 1


def note_frame_cache_evict(count: int) -> None:
    """因上限逐出 ``count`` 个条目。"""
    global frame_cache_evict
    if not ENABLED:
        return
    with _LOCK:
        frame_cache_evict += count


def note_frame_cache_occupancy(entries: int, used_bytes: int) -> None:
    """刷新复用层当前占用（**gauge**：覆盖写，不是累加）。

    只有入表/逐出/清空/改上限会调它（命中不改占用），因此每次都是"最新真值"。
    """
    global frame_cache_entries, frame_cache_bytes
    if not ENABLED:
        return
    with _LOCK:
        frame_cache_entries = entries
        frame_cache_bytes = used_bytes


# --------------------------------------------------------------------- 内部
def _record_key(path, frame_index) -> None:
    """记一次 ``(path, frame_index)`` 解码（**调用方已持锁**）。

    表满后的固定策略：新 key **停记**并 ``decode_key_overflow += 1``；已在表内
    的 key 继续累加（热点的重复率仍然测得到，只是新增 key 不再扩表）。
    """
    global decode_repeat, decode_new_key, decode_key_overflow
    key = (os.fspath(path), int(frame_index))
    count = _decode_keys.get(key)
    if count is not None:
        _decode_keys[key] = count + 1
        decode_repeat += 1
        return
    if len(_decode_keys) >= MAX_DECODE_KEYS:
        decode_key_overflow += 1
        return
    _decode_keys[key] = 1
    decode_new_key += 1


def _configure_from_env() -> None:
    """进程启动时按 ``PET_FRAME_STATS`` 初始化（导入时一次）。测试不设它。"""
    if os.environ.get("PET_FRAME_STATS"):
        enable()


_configure_from_env()
