# -*- coding: utf-8 -*-
"""FrameSeqClip：无损 WebP 帧序列播放器（帧序列化 B 档，热集专用）。

与 WebMClip/GifClip 同一播放器接口（frameChanged/finished/errorOccurred
+ start/stop/jumpToFrame/currentImage/currentPixmap/frameCount/duration/
set_playback_speed/...），供 MovieLibrary 在存在帧序列素材时替换
WebMClip——热路径（idle/move/turn/click/drag ≈95% 播放时长）从此没有
ffmpeg 子进程、spawn 冷启动（60-166ms）、管道/背压/看门狗/关机残留。

素材形态（转换器 tools/convert_frameseq.py 产出）：
    assets/characters/<id>/frameseq/<folder>/<stem>/
        meta.json      {"fps": 24.0, "frames": 239, "source": "idle/x.webm", ...}
        f_0001.webp ...（libvpx 解码 + bgra 直通的无损帧，视觉 bit-exact）

帧表去物化（M1 内存口径，2026-09-28）：构造阶段不列目录，只读 meta 的
fps/frames；frameCount/duration/currentTimeSeconds 走 meta 的帧数（O(1)，零系统
调用），**播放路径也不物化帧表**——素材是转换器写出的连续 ``f_%04d.webp``，路径
按编号现推、用完即弃。R1 那版"首次真播放 glob 一次并常驻 ~239 个 Path"实测在
106 段 × 3 宠下多出 ≈110MB RSS 且永不释放（``library.release_idle_frames`` 只回收
队列/显示槽，碰不到帧表），而帧数本来就以 meta 为权威。glob 只保留为 meta
缺失/非法（旧产物、转换中断）时的兜底——那才是唯一真"列帧表"的路径。

播放模型与现架构一致（链式一次性播放）：start() 从第 0 帧起按 fps 推进，
末帧后停表并发 finished()，循环由上层状态机重启 clip 承接。

线程模型（实测驱动，2026-09-23 A/B）：逐帧 QImage 加载 ~2.5ms 若放在
GUI 定时器里，3 宠待机循环时 GUI 线程被吃掉 ~18%/核——直接顶撞
"高刷不卡顿"硬指标。因此解码全部在预取 worker 线程：GUI 定时器只消费
已到货的帧（pending 映射），未到货则等待不跳帧（同 WebMClip 语义）；
worker 常驻下一帧预取。内存只驻留当前帧 + 1~2 帧预取（+OS 页缓存），
无 reader 线程级队列。jumpToFrame/warm_first_frame 这类低频同步路径
允许一次 ~2.5ms 的同步加载（调用方期望立即生效）。

解码帧复用（C2，``pet/frame_cache.py``）：三个解码点（``prefetch`` /
``jumpToFrame`` / ``warm_first_frame``）都是"先查复用层、未命中才解码并按上限
入表"。稳态实测同一 ``(素材, 帧号)`` 会被 3 只宠各解一遍（30 秒 723 次解码里
482 次是重复），复用层让后来者直接共享**同一个不可变 QImage**（Qt 隐式共享，
零拷贝、零解码）。所有权契约：表里的图永不被写，消费侧要么只读、要么自己
``copy()`` 后再改——与 C1 的 ``HIT_IMAGE_TAKE_OWNERSHIP`` 天然一致。
``frame_cache.ENABLED`` 关掉时三个点与接入前逐调用等价（只多一次早退调用）。

显示槽只存 QImage：QPixmap 由 ``currentPixmap()`` 的消费者（托盘/灵动岛
图标、legacy 窗口）惰性构建并按帧缓存。overlay 渲染链（PetSprite →
``library.clip_current_image``）只读 ``currentImage()``，每帧 QPixmap 是纯
浪费；预热跑在后台线程，在那里构建 QPixmap 本身也不合法（Qt 要求 GUI 线程）。

预取看门狗（"画面经常卡住不动"的用户实测根因）：worker 所在共享线程失能
时，``_request`` 的 queued 调用永远不被处理，``_advance`` 会停在 ``_awaiting``
上无限等待。``_advance`` 每 tick 复查等待时长：超 ``PREFETCH_STALL_MS``
重发请求 + WARNING（含目录名/帧号/wanted/pending 大小），连续
``PREFETCH_STALL_LIMIT`` 次仍无帧则同步加载兜底（播放链不断）；线程已死
则重建共享线程并换挂新 worker。到货即清零，恢复后静默。
"""
from __future__ import annotations

import atexit
import itertools
import json
import logging
import os
import threading
import time
import weakref
from pathlib import Path

import shiboken6
from PySide6.QtCore import (
    QCoreApplication,
    QMetaObject,
    QObject,
    Qt,
    Q_ARG,
    QThread,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QImage, QPixmap

from . import clip_protocol
from . import frame_cache, perf_stats
from .clip_interval import IntervalPacing, IntervalState

logger = logging.getLogger(__name__)

DEFAULT_FPS = 24.0

#: 预取看门狗阈值（ms）：播放位置停在 ``_awaiting`` 上超过它即判定预取失能
#: （worker/共享线程事件循环停摆），重发请求并记 WARNING。
PREFETCH_STALL_MS = 500.0
#: 连续超时次数达到它 → 降级同步加载兜底（保证播放链不断，不跳帧不冻结）。
PREFETCH_STALL_LIMIT = 3


def _lookahead_from_env(default: int = 3) -> int:
    """预取前瞻帧数（``PET_FRAMESEQ_LOOKAHEAD``，1 = 接线前的链式单帧预取）。

    为什么有前瞻：链式单帧预取的余量只有一拍多一点（一拍 41.7ms 时单帧解码
    ~2.03ms，余量 ≈39ms，见 evidence/45/d31b-frame-cache.md §1.3）——GUI 线程
    任何一次超预算的拍都会让 worker 的交付晚于下一拍到货，记一次「到期帧未
    就绪」。铺开到 N 帧后余量 ≈ N 拍，单次 13ms 级尖峰不再把帧饿死。

    内存上界（为什么要夹到 8）：一帧 640×360 ARGB32 = 921 600 B ≈ 0.879 MiB，
    在途 + 已到货帧数 ≤ N，故每个在播 clip 的预取驻留 ≤ N × 0.879 MiB
    （新增 = (N−1) × 0.879 MiB；8 只宠各播一段 ≈ +2.6 MiB @N=3、+6.2 MiB @N=8）。
    """
    raw = os.environ.get("PET_FRAMESEQ_LOOKAHEAD")
    try:
        return max(1, min(8, int(raw)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


#: 预取前瞻帧数（在途帧上限）。1 = 旧行为（链式单帧），见 ``_lookahead_from_env``。
PREFETCH_LOOKAHEAD = _lookahead_from_env()

#: ``meta.json`` 解析结果进程级缓存开关（``PET_CLIP_META_CACHE=0`` 关 = 接线前口径）。
#: 为什么：``FrameSeqClip.__init__`` 的一次性成本里 **53% 是同步读 meta**
#: （实测 0.172ms / 0.326ms，n=40）。8 只同角色宠各有一份库、每个库各自懒建
#: clip，于是同一个 ``meta.json`` 被解析 8 次；而该文件一经转换器写出就不再变，
#: 按 ``(路径, mtime_ns, size)`` 记忆即可，语义与每次现读完全相同（文件变了
#: 戳就变，自动失效）。
META_CACHE_ENABLED = os.environ.get("PET_CLIP_META_CACHE", "1") not in ("0", "", "false", "False")

#: 缓存条目上限（只兜"素材被反复替换"的病态场景；正常一角色几十段）。
META_CACHE_MAX = 512

#: dir(str) -> ((mtime_ns, size, inode), (fps, frames))
_META_CACHE: dict[str, tuple[tuple[int, int, int], tuple[float, int | None]]] = {}


def _parse_meta(directory: Path) -> tuple[float, int | None]:
    """直接解析 ``meta.json`` → ``(fps, frames)``；缺失/损坏 = ``(DEFAULT_FPS, None)``。

    与接线前的口径逐字一致：fps 取 ``meta["fps"]``（缺省 ``DEFAULT_FPS``），
    frames 必须是**正整数**才有效（转换器 ``_write_meta`` 就是这么写的）。
    """
    fps = DEFAULT_FPS
    frames: int | None = None
    try:
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        fps = float(meta.get("fps") or DEFAULT_FPS)
        meta_count = meta.get("frames")
        if type(meta_count) is int and meta_count > 0:
            frames = meta_count
    except (OSError, ValueError):
        pass  # 缺 meta 按默认 fps（与包内素材 24fps 一致）
    if fps <= 0:
        fps = DEFAULT_FPS
    return fps, frames


def _read_meta(directory: Path) -> tuple[float, int | None]:
    """读 ``(fps, frames)``：缓存开启时按 ``(mtime_ns, size, inode)`` 记忆，否则每次现读。

    失效判据只用 ``stat`` 的字段（一次 ``stat`` ≈ 现读一个 1KB json 的 1/50，三个
    字段来自同一次调用）：``mtime_ns``/``size`` 挡住就地改写，``st_ino`` 挡住"换了
    一个文件、却顶着旧戳"的替换——角色包安装走 ``zipfile.extractall``，文件时间戳
    取的是 **zip 条目里的 2 秒戳**而不是此刻，两个包版本的 ``meta.json`` 完全可以
    size 相同、mtime 相同而内容不同。``stat`` 失败（目录被删/权限）退回现读，于是
    "文件不存在"的分支与接线前一样得到 ``(DEFAULT_FPS, None)``。
    """
    if not META_CACHE_ENABLED:
        return _parse_meta(directory)
    key = str(directory)
    try:
        st = (directory / "meta.json").stat()
        # st_ino：NTFS 上是文件索引；不支持 inode 的卷（FAT/部分网络盘）读到 0，
        # 此时判据退化成改前的两字段口径——不假装更强。
        stamp = (int(st.st_mtime_ns), int(st.st_size), int(getattr(st, "st_ino", 0)))
    except OSError:
        _META_CACHE.pop(key, None)
        return _parse_meta(directory)

    hit = _META_CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    value = _parse_meta(directory)
    if len(_META_CACHE) >= META_CACHE_MAX:
        _META_CACHE.clear()      # 病态场景：整表重来，绝不无界增长
    _META_CACHE[key] = (stamp, value)
    return value


def _now() -> float:
    """看门狗时钟（模块属性可替换：测试注入假钟，不 sleep 赌时序）。"""
    return time.monotonic()


# 预取线程进程级共享（每 clip 一个 QThread 的方案被实机否决：clip 销毁时
# 运行中的 QThread 触发 access violation——tests/test_move_sync.py 实崩）。
#: 预取线程池大小。**为什么不是 1**：多只宠同时播放时，所有帧解码排在一条线程上，
#: 实测 8 只同时在线会出现上千次「到期帧未就绪」（缺帧）；3 条线程能把排队摊开。
#: 这是唯一保留的性能改动（其余调优实测无效，已回退）。
PREFETCH_THREADS = 3
_shared_threads: "list[QThread]" = []
_shared_rr = [0]


def _shutdown_shared_prefetch() -> None:
    """进程/应用退出收口：停掉共享预取线程。

    不收口则解释器退出时 QApplication 先于运行中的 QThread 销毁，
    Windows 上直接 0xC0000409 fail-fast（pytest 进程尾崩实测）。幂等：
    收口后可由 _shared_prefetch_thread() 重建（测试反复建 QApplication）。
    顺序（三线程后终审）：先**全部** quit，再**逐个** wait——逐条 quit+wait
    串行会把最坏等待从 2s 拉到 2s×N（慢解码正堵在一条上时，后面的线程
    连 quit 都没收到）；wait 失败记日志，不再静默吞掉。
    """
    threads, _shared_threads[:] = list(_shared_threads), []
    for thread in threads:
        if thread is not None and thread.isRunning():
            thread.quit()
    for thread in threads:
        if thread is not None and thread.isRunning() and not thread.wait(2000):
            logging.getLogger(__name__).warning(
                'frameseq 预取线程退出超时（%s），按既有纪律不硬杀', thread.objectName())


class _PrefetchLifecycle(QObject):
    """共享预取线程的 ``aboutToQuit`` 出口（issue #408）。

    ``Qt.ConnectionType.UniqueConnection`` 只认 QObject 成员函数指针。连普通函数
    时 Qt 打一条 ``QObject::connect(...): unique connections require a pointer
    to member function of a QObject subclass`` 警告，**并丢弃整条连接**——本机
    实测 ``receivers()==0``、``emit()`` 零次调用，即「退出收口」这条生产路径从未
    在 aboutToQuit 上跑过，只剩 atexit 兜底（atexit 跑在 Qt 拆解之后，正是下面
    ``_shutdown_shared_prefetch`` 文档里那条 0xC0000409 的窗口）。本类是收到
    aboutToQuit 的载体，接线单点收在 ``_hook_about_to_quit``；槽本身只转发，
    行为与契约不变（幂等）。
    """

    def shutdown(self) -> None:
        _shutdown_shared_prefetch()


#: 建池 + 退出钩子接线的唯一互斥（issue #408）：并发"首次"建池时，恰好
#: ``PREFETCH_THREADS`` 条线程与恰好 1 个 aboutToQuit 接收者必须同时成立。
#: 生产里这条路径是并发的：``MovieLibrary._warm_objects`` 用 ``threading.Thread``
#: 并发预热，预热 worker 经 ``movie()`` 建 clip 就会走到 ``_shared_prefetch_thread()``。
_pool_lock = threading.Lock()
_lifecycle: "list[_PrefetchLifecycle]" = []
#: 已接过线的 QApplication（**弱引用**：不许拦住 QApplication 析构，测试里反复生灭），
#: 换 app 要重接，同一个 app 只接一次
_hooked_app: "list" = [None]
#: atexit 兜底只注册一次（原写法在建线程循环里注册了 3 次——issue #408 附带项）
_atexit_registered = [False]


def _prefetch_lifecycle() -> _PrefetchLifecycle:
    """懒建进程级 aboutToQuit 接收者（调用方须持 ``_pool_lock``，理由见那里的注释）。"""
    if not _lifecycle:
        _lifecycle.append(_PrefetchLifecycle())
    return _lifecycle[0]


def _hook_about_to_quit(app) -> None:
    """把退出收口接到 ``app.aboutToQuit`` 上，**恰好一次**（调用方须持 ``_pool_lock``）。

    三件事缺一条，退出收口就又是死的：

    - **接线形态**：接收者是 QObject 成员函数（``_PrefetchLifecycle.shutdown``），
      不再触发 ``unique connections require a pointer to member function``；
    - **去重**：这里按"已接过的那个 app"显式去重，不借 ``UniqueConnection``——
      PySide6 的 ``Qt.ConnectionType`` 不能与 ``DirectConnection`` 按位或，而下面
      那条比去重更要紧；
    - **投递线程**：接收者可能建在预热 worker 线程上（普通 ``threading.Thread``，
      没有 Qt 事件循环）。那种情况下 auto 连接退化成 queued，``emit()`` 之后槽
      永远不跑——本机实测：``receivers()==1`` 但 emit 后 3 条线程全部 running。
      ``DirectConnection`` 让槽在 emit 线程（GUI 线程）同步执行，与"接收者本就在
      GUI 线程时的 auto 连接"逐位相同，也正是退出收口要的时机。
    """
    ref = _hooked_app[0]
    if ref is not None and ref() is app:
        return
    app.aboutToQuit.connect(
        _prefetch_lifecycle().shutdown, Qt.ConnectionType.DirectConnection)
    _hooked_app[0] = weakref.ref(app)


def _shared_prefetch_thread() -> QThread:
    """懒建进程级预取线程（clip 只挂 worker，不拥有线程）。"""
    with _pool_lock:
        live = [th for th in _shared_threads if th is not None and th.isRunning()]
        if len(live) != len(_shared_threads):
            _shared_threads[:] = live          # 已被退出收口：按懒建语义重建
        while len(_shared_threads) < PREFETCH_THREADS:
            thread = QThread()
            thread.setObjectName(f"frameseq-prefetch-{len(_shared_threads)}")
            thread.start()
            _shared_threads.append(thread)
        app = QCoreApplication.instance()
        if app is not None:
            # 生产路径：exec() 退出时 aboutToQuit 收口（见 _hook_about_to_quit）
            _hook_about_to_quit(app)
        if not _atexit_registered[0]:
            # 兜底：无 exec() 的上下文（pytest/脚本——QApplication 析构不发
            # aboutToQuit），atexit 在模块拆除前收口（幂等，注册一次即安）
            atexit.register(_shutdown_shared_prefetch)
            _atexit_registered[0] = True
        _shared_rr[0] = (_shared_rr[0] + 1) % len(_shared_threads)
        return _shared_threads[_shared_rr[0]]


class _FramePaths:
    """帧路径序列：按编号现推，不物化 Path 列表（M1 内存口径）。

    素材命名是转换器写出的连续 ``f_%04d.webp``、帧数以 meta.json 的 ``frames`` 为
    权威，因此路径可以按编号现推：``seq[i]`` = ``dir/f_{i+1:04d}.webp``（一个临时
    Path，用完即弃，不常驻）。改前这里是首次播放 glob 出来的 ~241 个 Path 的常驻
    列表（106 段 × 3 宠实测 ≈110MB RSS，且 ``library.release_idle_frames`` 碰不到）。

    meta 缺失/非法（旧产物、转换中断）才 glob 一次兜底——那才是唯一真"列帧表"的
    路径，此时 ``listed`` 非 None。``len()``/``seq[i]`` 的语义与旧列表逐位相同
    （预取 worker 与播放层只用这两个），实例身份恒定（worker 持有的同一引用自动
    可见）；锁只护"glob 一次"（预热跑在后台线程，GUI 线程可能同时在播放）。
    """

    def __init__(self, frames_dir: Path, meta_count: int | None) -> None:
        self._dir = frames_dir
        self._meta_count = meta_count
        self._lock = threading.Lock()
        #: glob 兜底产物（仅 meta 缺失/非法时为非 None）；常态 None = 零物化
        self.listed: list[Path] | None = None

    def __len__(self) -> int:
        if self._meta_count is not None:
            return self._meta_count
        return len(self._resolve())

    def __getitem__(self, index: int) -> Path:
        if self._meta_count is None:
            return self._resolve()[index]
        if index < 0:                      # 与列表同语义（调用方理论上只传非负）
            index += self._meta_count
        if not 0 <= index < self._meta_count:
            raise IndexError(index)
        return self._dir / f"f_{index + 1:04d}.webp"

    def _resolve(self) -> list[Path]:
        """glob 兜底：只列一次（meta 缺失/非法时才会走到）。"""
        if self.listed is None:
            with self._lock:
                if self.listed is None:
                    self.listed = sorted(self._dir.glob("f_*.webp"))
        return self.listed


#: 进程级 worker 强钉表（见 ``_PrefetchWorker.__init__`` 注释）：clip 被丢弃而
#: 未 close 的路径上，在途 queued 交付不得命中死包装。收口路径会摘条目——
#: 见 ``reap_retired_objects``（钉住已销毁的包装对象没有保护价值，只剩内存占用）。
_LIVE_WORKERS: list = []

#: worker 身份令牌发号器（``retired`` 信号带着它回 clip，见 ``retired`` 注释）。
_WORKER_TOKENS = itertools.count(1)

#: 进程级 clip 强钉表（见 ``FrameSeqClip.__init__`` 注释）：在途 ``loaded``
#: 交付命中析构中的 clip = UAF。生产里 clip 本就被库缓存常驻，钉表零增量；
#: 收口（``close()`` 排空确认）与"C++ 侧已随库销毁"两条路径都会摘条目。
_LIVE_CLIPS: list = []


def _pin_alive(obj) -> bool:
    """包装对象是否还指向活的 C++ 对象（钉表摘除判据的唯一口径）。

    ``shiboken6.isValid`` 只在 C++ 侧真销毁后为 False；查询异常（测试替身、
    非 PySide 对象）一律按"活着"处理——本判据只用来**放行摘除**，不确定就留。
    """
    try:
        return bool(shiboken6.isValid(obj))
    except Exception:
        return True


def _post_retire_request(worker: _PrefetchWorker) -> bool:
    """把退役槽排进 worker 所属线程（幂等）；返回是否排上。

    queued 投递不阻塞、不等待：GUI 线程在收口（切角色、批量 shutdown）里绝不为
    每个 clip 付一次等待预算；线程已死时队列永远不会被处理 → 确认不到 → 钉表
    条目保留（安全方向，见 ``close()``）。
    """
    if getattr(worker, "_retire_posted", False):
        return False
    try:
        worker._retire_posted = True
        if worker.thread() is QThread.currentThread():
            worker.retire()        # 同线程（异常路径）：当场跑，销毁仍由本线程事件循环落地
        else:
            QMetaObject.invokeMethod(worker, "retire",
                                     Qt.ConnectionType.QueuedConnection)
    except RuntimeError:
        return False               # C++ 侧已销毁/线程对象已失效：交 reaper 收拾
    return True


def _schedule_reap() -> None:
    """把一次钉表回收排到下一轮事件循环。

    两个理由：① 绝不在"投给某对象的交付"里丢掉它的最后一个引用（那等于让自己在
    派发中途析构）；② worker 的销毁是异步的（``deleteLater`` 由它自己的线程处理），
    排一轮正好等它落地。
    """
    try:
        QTimer.singleShot(0, reap_retired_objects)
    except Exception:
        pass                       # 无 QCoreApplication/解释器已在收尾：交给进程退出


def reap_retired_objects() -> int:
    """摘掉钉表里"钉住已无保护价值"的条目（返回摘掉数）。幂等、廉价。

    两条摘除判据——两条都要求"此后不可能再有投给它的在途交付"：

    - **C++ 侧已销毁**（``_pin_alive`` False）：Qt 在 ``~QObject`` 里丢弃投给该
      接收者的排队事件，此时钉住包装对象不再保护任何东西，却让每 clip 一份
      显示 QImage/帧表（``_img``/``_pm``）随包装对象常驻。切角色就是这条路：
      旧库随旧窗被丢弃（不走 ``lib.shutdown()``）→ 子 clip 在 C++ 侧随库销毁，
      包装对象却留在钉表里。
    - **已收口且交付排空**（``_drained``，见 ``FrameSeqClip._on_worker_retired``）：
      ``close()`` 的屏障协议证明此后不再有投给它的交付。

    C++ 侧已销毁的 clip 若还留下仍活着的 worker（worker 不是库的子对象，不随库
    销毁），摘除前补排一次退役——否则它永远等不到 ``close()`` 排的那一次，钉表
    条目也就永远摘不掉；补排之后再排一轮回收，让它在自己线程上销毁后可被摘除。

    **调用点必须在该对象所属线程**：摘掉最后一个引用可能当场销毁包装对象（C++ 侧
    随之析构），必须发生在它自己的线程上。现有调用点：``FrameSeqClip.close()``、
    排空确认落地后、库销毁后（均为主线程/该 clip 所属线程）。
    """
    reaped = 0
    salvaged = False
    for obj in list(_LIVE_CLIPS):
        if _pin_alive(obj) and not getattr(obj, "_drained", False):
            continue
        salvaged = _salvage_orphan_workers(obj) or salvaged
        try:
            _LIVE_CLIPS.remove(obj)
        except ValueError:
            continue
        reaped += 1
    for obj in list(_LIVE_WORKERS):
        if _pin_alive(obj):
            continue
        try:
            _LIVE_WORKERS.remove(obj)
        except ValueError:
            continue
        reaped += 1
    if salvaged:
        _schedule_reap()           # 补排的退役到位后再扫一次，把 worker 条目摘掉
    return reaped


def _salvage_orphan_workers(clip) -> bool:
    """给"C++ 侧已销毁、从未 close"的 clip 留下的 worker 补排退役；返回是否排上。

    读的是 Python 属性（失效包装对象的属性读写仍然可用，只有 C++ 调用会
    ``RuntimeError``）：拿不到就什么都不做——钉表条目交给进程退出收口。
    """
    posted = False
    for worker in (getattr(clip, "_worker", None),
                   *getattr(clip, "_retired_workers", ())):
        if worker is None or not _pin_alive(worker):
            continue
        posted = _post_retire_request(worker) or posted
    return posted


class _PrefetchWorker(QObject):
    """后台预取：按路径加载帧（~2.5ms/帧）移出 GUI 线程。

    常驻独立 QThread；交付经 queued 信号传 QImage（隐式共享 + 文件加载
    即独立缓冲，clip 侧无需再拷贝，无跨线程别名）。
    """

    loaded = Signal(int, QImage)
    #: 退役确认（内部）：``retire`` 槽在**本 worker 所属线程**跑完后发出。clip 侧
    #: 经 queued 连接收到它，就等于"此前投递的 ``loaded`` 都已进入本 clip 的事件
    #: 队列"（同一目标线程 FIFO），因此它的落地顺序必定晚于最后一帧交付——钉表
    #: 注销协议（``FrameSeqClip._on_worker_retired``）就靠这一点。
    #:
    #: 参数是本 worker 的**身份令牌**（构造时取号的 int，不是对象指针）：``retire``
    #: 发完这条就 ``deleteLater()``，等 queued 交付在 clip 线程落地时，发信人可能
    #: 已经在自己线程上销毁了。用 ``QObject::sender()`` 回读身份就是读一个悬垂
    #: 指针（Windows 实测 0xC0000005 → 进程 fail-fast，见
    #: evidence/45/d4c2-library-failfast.md）；令牌是值拷贝，与对象生死无关。
    retired = Signal(int)

    def __init__(self, frames: _FramePaths, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._frames = frames
        #: 退役确认用的身份令牌（见 ``retired`` 的注释）：进程内单调取号。
        self._itoken = next(_WORKER_TOKENS)
        #: 退役只排一次（``close()`` 与"C++ 侧已销毁的 clip 补排"可能各来一次）
        self._retire_posted = False
        # 强钉入进程级存活表：worker 的 prefetch 是 Python 槽，排队交付执行时
        # 需要 Python 包装对象活着。clip 被丢弃而未 close 时包装随 GC 析构，
        # 在途交付命中死包装 = 共享线程上 0x8 段错误（mac CI 原生栈实锤：
        # QThread::exec → sendPostedEvents → qtPythonMetacall）。 worker 是
        # 无父小对象，进程级钉住有界（每 clip 一个），且收口路径会摘（见
        # reap_retired_objects）。
        _LIVE_WORKERS.append(self)

    @Slot(int)
    def prefetch(self, idx: int) -> None:
        if 0 <= idx < len(self._frames):
            path = self._frames[idx]
            # C2 复用层：同 (素材, 帧号) 已被别的 clip/上一圈解过就直接共享那一份
            # （稳态实测 67% 的解码是这种重复，见 ``pet/frame_cache.py`` 模块注释）
            img = frame_cache.lookup(path, idx)
            if img is None:
                # C0 计数点（关闭时 = 一次属性读取 + 一次跳转，零分配）；只数真解码
                if perf_stats.ENABLED:
                    perf_stats.note_decode_prefetch(path, idx)
                img = QImage(str(path))
                frame_cache.store(path, idx, img)
            self.loaded.emit(idx, img)

    @Slot()
    def retire(self) -> None:
        """队列屏障 + 所属线程销毁：**只能在 worker 自己的线程执行**（queued 投递）。

        本槽排在全部在途 ``prefetch`` 之后（同一目标线程的事件队列 FIFO），执行到
        它就意味着那些请求都处理完了、它们的 ``loaded`` 也早已投递出去（投递发生在
        ``emit`` 内，与 ``prefetch`` 同线程顺序执行）。随后 ``deleteLater()`` 把销毁
        交给**本线程**的事件循环：绝不跨线程销毁（:84-92 的 AV 前科、2026-10-03
        "deleteLater 落在死线程队列"3/17 崩的实测），也绝不把销毁丢给随机线程的 GC。
        帧表引用一并交还内存。本槽只由活着的线程执行——线程已死时它永远不跑，
        钉表条目照旧保留（安全方向）。
        """
        self._frames = None
        self.retired.emit(self._itoken)
        self.deleteLater()


class FrameSeqClip(IntervalPacing, QObject):
    """与 WebMClip 接口兼容的帧序列 clip（链式一次性播放）。"""

    frameChanged = Signal(int)
    finished = Signal()
    errorOccurred = Signal(str)
    #: 内部：后台预热解出的帧 0 → 显示槽提交（跨线程队列投递，见
    #: ``warm_first_frame``）。用信号而不是 QMetaObject.invokeMethod：信号
    #: 的参数类型在类创建时就绑定了，不受模块级 ``QImage`` 被测试替身替换
    #: 的影响（``Q_ARG(QImage, ...)`` 会在运行期读那个名字）。
    _warm_frame_ready = Signal(QImage)

    #: 帧 0 预热的**重复代价可忽略**：冷解码 ~1.2ms，且 ``start()`` 本就异步
    #: 交付首帧（未到货时继续显示旧帧，不阻塞 GUI）——同角色兄弟库因此不重复
    #: 预热这一帧（见 ``MovieLibrary._warm_objects`` 的 _warm_peer 分支）。
    #: WebMClip 故意没有这个标记：它的首帧冷路径要 spawn 一个 ffmpeg（60~166ms），
    #: 兄弟库必须覆盖，那笔重复由 ``webm_clip`` 的跨库首帧共享表消掉。
    FIRST_FRAME_WARM_TRIVIAL = True

    def __init__(self, frames_dir: Path | str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        # 强钉入进程级存活表（与 ``_LIVE_WORKERS`` 同族防线）：worker 经 queued
        # 信号交付 ``loaded`` 到本 clip 的 ``_on_loaded``（Python 槽）；clip 被
        # 丢弃而未 close 时，GUI 线程析构撞上共享线程的在途交付 = UAF 段错误。
        # 生产里 clip 本就由库缓存常驻，钉表只兜"丢弃未收口"路径；收口路径
        # （close 的排空确认 / C++ 侧随库销毁）会摘掉条目，见 reap_retired_objects。
        _LIVE_CLIPS.append(self)
        self._dir = Path(frames_dir)
        self._fps = DEFAULT_FPS
        #: meta.json 里的整数帧数（>0 才有效；缺失/非法 = None，计数走列目录兜底）
        self._meta_count: int | None = None
        self._fps, self._meta_count = _read_meta(self._dir)
        #: 帧表（M1 去物化）：按编号现推路径、帧数以 meta 为权威——构造阶段绝不
        #: glob，播放路径也不物化 Path 列表（改前每 clip 常驻 ~239 个 Path，见
        #: ``_FramePaths``）。实例身份恒定，worker 持有的同一引用自动可见。
        self._frames = _FramePaths(self._dir, self._meta_count)
        self._cur = 0
        self._img: QImage | None = None
        #: 显示槽里那张 QImage 对应的帧号（-1 = 无图）。与 _cur 的区别只在
        #: warm_first_frame（后台预热装载帧 0 但不动播放位置）——start() 靠它
        #: 判断"显示槽已经就是第 0 帧"，避免又让 worker 解一遍（O1）。
        self._img_frame = -1
        self._pm: QPixmap | None = None
        self.playback_speed = 1.0
        self._running = False
        # 播放节拍暂停（O3）：隐藏/挂起期为 True——定时器停摆（不推进、不预取
        # 下一帧），播放位置/在途帧/显示图原地保留，恢复时从暂停处续播。
        self._paused = False
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._advance)
        # 待落地的帧表间隔（三方法见 pet/clip_interval.py 的 IntervalPacing）：
        # 运行中真变速排到下一次 _advance 落地，避免重设 QTimer 截断当拍倒计时
        self._interval_state = IntervalState()
        # 解码节流除数（1 = 不节流）：省电模式（闲置降帧）经 set_decode_throttle
        # 推入，上层每 tick 复推、这里幂等；1 与"从未调用"逐位相同
        self._decode_throttle_divisor = 1
        # 节拍是否由外部接管（置位后省电执行器不再二次改写本 clip 的除数）
        self._decode_pace_external = False
        # 圈边界回收阈值（秒，0 = 关闭）与上次回收时刻（见 set_recycle_minutes）
        self._recycle_seconds = 0.0
        self._recycled_at = _now()
        # 异步预取（GUI 零解码）：pending = 已到货未上屏，inflight = 在途请求
        # （前瞻窗口内的全部帧号，见 PREFETCH_LOOKAHEAD），awaiting = 播放位置
        # 在等的帧号（到货即上屏）；线程进程级共享，clip 只挂 worker（退役 =
        # close() 排队列屏障 + worker 在自己线程上销毁，见 close() 的回收协议）
        self._pending: dict[int, QImage] = {}
        self._inflight: set[int] = set()
        self._awaiting = -1
        # 预取看门狗状态：awaiting 起点（monotonic；None = 不在等）+ 连续超时次数
        self._awaiting_since: float | None = None
        self._stall_count = 0
        # 已退役 worker（收口退役见 ``close()``：销毁由 worker 自己的线程接手；共享
        # 线程死亡后换新 worker 时，旧对象的线程亲和性留在**死**线程上——那种既
        # 不能 deleteLater（没人处理那个队列），也不能交给随机线程的 GC）
        self._retired_workers: list[_PrefetchWorker] = []
        self._worker = _PrefetchWorker(self._frames)
        #: close() 幂等标志（worker 退役只许一次：重复断信号/重复入列无意义）
        self._closed = False
        #: 收口锁：护"已关闭"与"后台预热线程正在投递"之间的竞态（见
        #: ``warm_first_frame``）——close() 拿走锁之后预热线程就不再投递，排空
        #: 确认因此覆盖得到全部投递。
        self._retire_lock = threading.Lock()
        #: 交付是否已排空（``_on_worker_retired`` 落地后为 True）：钉表摘除判据
        self._drained = False
        # 预热帧的提交走 clip 自身线程（QueuedConnection 队列投递）：后台预热
        # 线程只解码，不在 GUI 侧状态（_img/_img_frame/_pending）上并发写。
        self._warm_frame_ready.connect(
            self._commit_warm_first_frame, Qt.ConnectionType.QueuedConnection)
        self._prefetch_thread = _shared_prefetch_thread()
        self._worker.moveToThread(self._prefetch_thread)
        self._worker.loaded.connect(self._on_loaded,
                                    Qt.ConnectionType.QueuedConnection)
        self._worker.retired.connect(self._on_worker_retired,
                                     Qt.ConnectionType.QueuedConnection)
        # 契约自检：播放器在造出来的这一刻校验共同会话契约——任何后端改签名/
        # 删成员都会在此带类名炸掉，而不是留到某条冷路径上静默退化。
        clip_protocol.assert_clip(self)

    # ---------------------------------------------------------------- 元信息
    def frameCount(self) -> int:
        return max(1, self._frame_count())

    def duration(self) -> float:
        return self._frame_count() / self._fps / self.playback_speed

    def currentFrameNumber(self) -> int:
        return self._cur

    def currentTimeSeconds(self) -> float:
        frames = self._frame_count()
        if frames <= 0:
            return 0.0
        return self._cur * (self.duration() / frames)

    # ---------------------------------------------------------------- 当前帧
    def currentImage(self) -> QImage | None:
        return self._img

    def displayedFrameNumber(self) -> int:
        """**显示槽里**那张源帧的帧号（``-1`` = 槽里没有帧）。

        与 ``currentFrameNumber()``（播放位置 ``_cur``）是两件事：``start()``
        先把位置归 0，而它的 else 分支刻意**保留显示槽**（清掉会让桌宠在真帧
        到货前画透明）——于是有一小段窗口「位置是 0、槽里还是上一圈/上一次切走
        时的末帧」。上屏方（``PetSprite._rebuild_pixmap``）的帧签名靠本方法区分
        「帧号 0」与「帧 0 这张图」，显示槽闸门也靠它（#373/#378）。

        只读一个 int，不动解码/预取/显示槽任何状态。
        """
        return self._img_frame

    def currentPixmap(self) -> QPixmap | None:
        """当前帧的 QPixmap（惰性构建、按帧缓存；无帧返回 ``None``）。

        接口语义与改前逐位一致：返回值仍是**当前显示帧**那一张、非空；只是
        构建时机从"每帧上屏时"挪到"消费者第一次要"（托盘/灵动岛图标、
        legacy 窗口）。同一帧重复请求复用同一对象，新帧到货即失效。
        """
        if self._img is None:
            return None
        if self._pm is None:
            self._pm = QPixmap.fromImage(self._img)
        return self._pm

    def clear_display_frame(self) -> None:
        """清显示槽（``MovieLibrary.release_idle_frames`` 回收残留帧的入口）。

        pinned clip 也清（2026-09-27 真机 A/B 撤回 O1 的 pinned 保留）：保留
        每 pinned clip 1 帧在三宠下实测多占私有内存 ~17.5MB（7 段 × 3 库 ×
        0.88MB，`.scratch/windows-parity-20260926-a/opt-ab-20260927-b/`），换来的
        只是一次 ~1.2ms 的帧 0 解码——与 WebMClip 不同，帧序列冷解码本来就快，
        不值得常驻。惰性 pixmap 同样丢掉（下个消费者按需重建）。
        """
        self._pm = None
        self._img = None
        self._img_frame = -1
        self._pending.clear()

    # --------------------------------------------------- 池级回收面（契约面）
    def activity(self) -> clip_protocol.ClipActivity:
        """播放器活动快照：``MovieLibrary.release_idle_frames`` 的唯一判据。

        本播放器**没有**专属 reader 线程：帧由进程级共享预取线程上的 worker 解出、
        经 queued 信号交付（``_on_loaded``）。停播后的迟到交付要么落在前瞻窗口内
        （有界，至多一个窗口深度）、要么被丢弃——不存在"缓冲会被无限续写"的
        reader，所以 ``reader_alive`` 恒 False。本播放器也没有圈末驻留（``stop()``
        就是停表），``parked`` 恒 False。
        """
        return clip_protocol.ClipActivity(
            playing=self._running, reader_alive=False, parked=False)

    def drain_buffered_frames(self) -> int:
        """本播放器的"缓冲"就是 ``_pending``，由 ``clear_display_frame()`` 一并清掉。

        没有独立可数的字节（QImage 的释放由 Qt 管理），因此报 0：字节账属于
        ffmpeg 队列那一路（见 ``WebMClip.drain_buffered_frames``）。
        """
        return 0

    # ---------------------------------------------------------------- 播放控制
    def start(self) -> bool:
        """从第 0 帧起播（链式模型：播完发 finished，循环由上层重启）。

        首帧异步交付（~2.5ms 后到，frameChanged 通知——与 WebMClip 的
        冷路径语义一致，只是从 60-166ms 缩到 ~2.5ms）。

        帧 0 已到手时不重复解码（O1）：预热（``warm_first_frame``）解出的帧 0
        直接寄存 ``_pending[0]``、显示槽已是帧 0（``jumpToFrame(0)`` 起播、
        上一圈停在帧 0）则原地复用——两种情况都省掉 worker 的第二次帧 0 解码
        与一次线程往返（实测单帧解码 ~1.2ms，见证据目录 BENCH-frame-path.txt
        「帧 0 解码」列：改前 2 次/改后 1 次，每次起播都付）。
        """
        if not self._frames:               # 帧表按 meta 现推；0 帧 = 空素材目录
            self.errorOccurred.emit(f"frameseq: 空素材目录 {self._dir}")
            return False
        self._timer.stop()
        self._cur = 0
        self._clear_awaiting()
        # 上一圈的在途请求由下面各分支的 ``_prefetch_window`` 收进新窗口：窗口外的
        # 旧标记（例如停在第 5 帧时第 9 帧还在解）在那里被淘汰，否则它们会和刚铺的
        # 新窗口叠成 2L 帧在途（实机形态：停播→再起播，峰值 L+1…2L）；仍在窗口内的
        # 帧（含帧 0）保留标记，不对同一帧重复解码。迟到交付由 ``_on_loaded`` 的
        # 窗口判据丢弃。
        img = self._pending.pop(0, None)
        if img is not None:
            self._apply(img, 0)
            self.frameChanged.emit(0)
            # 预热/上一圈留下的帧 0 直接上屏，但**下一帧必须现在就取**：缺这一步
            # 时起播后第一个 tick（41.7ms 后）才在等待分支里发请求，那一拍必然
            # 记一次「到期帧未就绪」（实测 8 宠 75s 里 46 次缺帧 **全部**落在
            # 起播后 42ms、且在途请求数为 0——见 d31d-tail-fix.md §2.1）。
            # 这里与下面「显示槽已是帧 0」分支同口径：不预取就会白等一拍。
            self._prefetch_window()
        elif self._img is not None and self._img_frame == 0:
            # 显示槽已是帧 0（预热装载/jumpToFrame(0) 起播/上一圈停在帧 0）：
            # 直接起播并补发帧 0 通知，零解码
            self.frameChanged.emit(0)
            # 预取链深度与旧路径保持一致（旧路径帧 0 一到货就取下一帧）：
            # 不预取下一帧会让起播后第一个 tick 停在等待上（不跳帧但白等一拍）。
            # 窗口一次铺满前瞻帧数，起播后不必再等链式补帧（锚点 = 帧 0 + 节流
            # 除数，省电档每拍前进除数帧，见 set_decode_throttle）。
            self._prefetch_window()
        else:
            # 帧 0 尚未到货：**不清显示槽**——保留预热帧/上一圈末帧直到新帧
            # 交付（与 WebMClip edecd57 的语义对齐）。清空会让 sprite.paint
            # 在帧 0 到货前取不到帧直接 return，sprite 区域画透明 = 桌宠闪
            # 消失一瞬（每次切动画都触发）。新帧到货自然覆盖。
            self._set_awaiting(0)
            self._prefetch_window()
        self._running = True
        if not self._paused:
            self._set_interval_now(self._interval_ms())
            self._timer.start()
        return True

    def stop(self) -> None:
        self._running = False
        self._timer.stop()
        # 在途到货帧只对"这一圈播放"有意义，停播后留着就是每 clip 1 帧的
        # 常驻浪费（pinned 例外：预热帧 0 寄存在 _pending 里供 start() 复用）。
        # ``_inflight`` 是"请求在途"标记，照旧保留——真到货时会按 _awaiting
        # 匹配上屏，误清反而会让 _request 去重拦掉本该发出的请求。
        if not getattr(self, "_ffr_pinned", False):
            self._pending.clear()

    def pause(self) -> None:
        """暂停播放节拍（O3：隐藏/挂起期零帧推进、零预取）。

        只停自身的 QTimer：播放位置 ``_cur``、在途/已到货帧 ``_pending``、
        等待态 ``_awaiting`` 与显示图 ``_img`` 全部原地保留（``stop()`` 会清
        ``_pending`` 并置 ``_running=False``，语义不同，绝不能拿来当暂停用）。
        恢复走 ``resume()``，从暂停处续播——绝不 ``jumpToFrame(0)``。
        """
        if self._paused:
            return
        self._paused = True
        self._timer.stop()

    def resume(self) -> None:
        """恢复播放节拍（从暂停处续播）。已停播（``_running=False``）时只清标记。"""
        if not self._paused:
            return
        self._paused = False
        if self._running:
            self._set_interval_now(self._interval_ms())
            self._timer.start()

    def close(self) -> None:
        """停止播放、退役预取 worker，并在交付排空后注销进程级强引用。幂等。

        回收协议（缺一步就是 UAF 窗口，见 ``_LIVE_WORKERS``/``_LIVE_CLIPS`` 的注释）：

        ① **停止接收**：置 ``_closed``（``_request`` / 预热投递 / 交付提交全部
           早退）+ 断 ``loaded`` 连接——此后不再有新的 queued 交付被投递；
        ② **队列屏障**：把 ``retire`` 排进 worker **所属线程**的事件队列（见
           ``_PrefetchWorker.retire``）——它排在全部在途 ``prefetch`` 之后；
        ③ **所属线程销毁**：同一个槽里 ``deleteLater()``，销毁交给 worker 自己
           线程的事件循环（跨线程销毁才是 :84-92 那条 AV 路的真风险）；
        ④ **注销强引用**：``retired`` 确认按 FIFO 排在更早投递的全部交付之后，
           落地时 ``_on_worker_retired`` 摘掉 ``_LIVE_CLIPS`` 里的本对象；worker
           等 C++ 侧真销毁后由 ``reap_retired_objects`` 从 ``_LIVE_WORKERS``
           摘除（销毁未完成就摘 = 让 GC 在随机线程析构它）。

        线程已死 / 事件循环不再轮转时确认永远不会到：钉表条目照旧保留（回落到
        改前行为——宁可多留引用，绝不制造 UAF）。显示槽与惰性 pixmap 随收口当场
        交还内存：close 之后没有播放路径再读它们，而它们正是钉表遗留里最重的那
        部分（每 clip 一份解码帧 + 一份 pixmap）。
        """
        if self._closed:
            return
        with self._retire_lock:
            self._closed = True
            self.stop()
            self._img = None
            self._pm = None
            self._img_frame = -1
            self._pending.clear()
            # 在途标记一并交还：收口后不会再有交付被消费（``_on_loaded`` 早退），
            # 留着只是让"驻留"这笔账在取消/关闭之后还挂着几帧。
            self._inflight.clear()
            old = self._worker
            try:
                old.loaded.disconnect(self._on_loaded)
            except (RuntimeError, TypeError):
                pass  # 未连接过/对象已毁：忽略（与 _revive_prefetch_worker 同口径）
            # 已销毁的退役对象不再留引用（有界：只留还指着 C++ 对象的那些）
            self._retired_workers = [
                w for w in self._retired_workers if _pin_alive(w)] + [old]
        _post_retire_request(old)
        reap_retired_objects()

    @Slot(int)
    def _on_worker_retired(self, token: int = -1) -> None:
        """排空确认落地（本 clip 所属线程）：注销钉表里的本对象（协议第④步）。

        ``retired`` 是 queued 到本 clip 的，与 ``loaded`` 交付同一事件队列，且
        worker 在发它之前已处理完全部 ``prefetch`` → 它到这里时，更早投递的交付
        （``loaded``、后台预热提交）都已落地，此后不可能再有新的（close 已停止
        接收）。此时注销强引用不再有 UAF 窗口。

        发信人身份从**信号参数里的令牌**读，绝不回读 ``self.sender()``：发完这条
        确认 worker 就 ``deleteLater()``，它可能已经在自己线程上销毁，而
        ``sender()`` 回读的正是那条连接上的对象指针（悬垂 → 进程 fail-fast）。

        摘除本身排到下一轮事件循环（``singleShot``）：绝不在"投给本对象的交付"里
        丢掉最后一个引用、让自己在派发中途析构。
        """
        current = self._worker
        if current is not None and token != getattr(current, "_itoken", token):
            return                       # 非当前 worker 的确认：不动钉表
        self._drained = True
        try:
            self._worker.retired.disconnect(self._on_worker_retired)
        except (RuntimeError, TypeError):
            pass
        _schedule_reap()

    def jumpToFrame(self, frame_index: int) -> bool:
        if not self._frames:
            return False
        frame_index = max(0, min(int(frame_index), len(self._frames) - 1))
        # 低频同步路径（拖拽/复位）：一次 ~2.5ms 同步加载换立即生效
        path = self._frames[frame_index]
        img = frame_cache.lookup(path, frame_index)   # C2：命中即零解码
        if img is None:
            if perf_stats.ENABLED:        # C0 计数点（关闭态零分配）；只数真解码
                perf_stats.note_decode_direct(path, frame_index)
            img = QImage(str(path))
            frame_cache.store(path, frame_index, img)
        if not img.isNull():
            self._cur = frame_index
            self._clear_awaiting()
            self._apply(img, frame_index)
        self.frameChanged.emit(frame_index)
        return True

    def set_playback_speed(self, speed: float) -> None:
        """写入播放速率（用户速率 × 飞行倍率）。

        运行中的帧表按 ``IntervalPacing._apply_interval``（pet/clip_interval.py）落地
        新间隔：同值不碰 QTimer、真变速排到下一次 ``_advance`` 落地——对运行中的
        QTimer ``start(ms)`` 会重开倒计时，飞行期每 ~4 tick 的写入会把帧交付一路
        推迟（实机"上下飞帧数上不去"，见 tests/test_flight_frame_pacing.py）。
        """
        self.playback_speed = max(0.1, float(speed))
        if self._running and not self._paused:
            self._apply_interval(self._interval_ms())

    # ---------------------------------------------------------------- 解码层兼容（本实现无 webm 解码层语义，全为良性 no-op）
    def warm_meta(self) -> None:
        return

    def warm_first_frame(self) -> None:
        """预热帧 0（幂等：显示槽已有帧即返回）。

        解出的帧 0 同时寄存 ``_pending[0]``：``start()`` 起播时直接弹出来上屏
        （``frameChanged(0)`` 同步发出），不再让 prefetch worker 又解一遍
        （每段动画每次起播省一次帧解码 + 一次线程往返）。

        本方法跑在**后台预热线程**（library._warm_objects 的 worker），因此
        只做解码（QImage 加载，IO），提交回显示槽经 ``_warm_frame_ready`` 队列
        投递到 clip 所属线程（``_commit_warm_first_frame``）：显示槽是播放状态
        （``_img``/``_img_frame``/``_pending``），GUI 起播/跳帧/池级回收都在
        并发写它，后台直写会把新提交的帧倒写成帧 0（图与帧号不一致），或把
        ``release_idle_frames`` 刚清空的槽重新填回。同线程调用（GUI 侧预热）
        保持原有的同步语义。

        收口竞态：投递前在 ``_retire_lock`` 下复查 ``_closed``——close() 拿走锁
        之后本方法就不再投递，因此"排空确认"（``_on_worker_retired``）覆盖得到
        全部投递（否则收口后可能还有一次预热提交排在确认之后，那正是钉表要防的
        UAF）。解码与复查之间隔着 ~1.2ms IO，这个窗口必须由锁兜住。
        """
        if self._closed or self._img is not None or not self._frames:
            return
        path = self._frames[0]
        img = frame_cache.lookup(path, 0)          # C2：命中即零解码
        if img is None:
            if perf_stats.ENABLED:        # C0 计数点（warm 是 decode_direct 的子集）
                perf_stats.note_decode_warm(path, 0)
            img = QImage(str(path))
            frame_cache.store(path, 0, img)
        if img.isNull():
            return
        try:
            if self.thread() is QThread.currentThread():
                self._commit_warm_first_frame(img)
                return
            with self._retire_lock:
                if self._closed:
                    return  # 收口赢了竞态：这一帧不再投递
                self._warm_frame_ready.emit(img)
        except RuntimeError:
            pass  # clip 半销毁（C++ 侧已删）：安静降级，等下一次起播同步解码

    def _commit_warm_first_frame(self, img: QImage) -> None:
        """把后台预热解出的帧 0 提交进显示槽（只在 clip 所属线程执行）。

        复核与解码之间隔着一次跨线程排队，所以这里必须重新判空：期间前台
        已经提交过新帧（起播/跳帧）就不动它——预热帧只值一次 ~1.2ms 解码，
        绝不能倒写显示槽。收口后同样不动（``_closed``）：显示槽已交还内存，
        迟到的提交会把帧填回去（钉表遗留里最重的那部分）。
        """
        if self._closed or self._img is not None or self._running:
            return
        self._apply(img, 0)
        self._pending[0] = img

    def cancel_first_frame_warm(self) -> None:
        return

    @property
    def decode_throttle_divisor(self) -> int:
        """当前解码节流除数（1 = 不节流）。

        与 WebMClip 同形的只读属性——window/decode_fanout 与 overlay 省电执行器
        都**按属性读**（普通方法会在该路径 TypeError，4.4b 评审实测 484~546 次/45s）。
        """
        return self._decode_throttle_divisor

    @property
    def decode_pace_external(self) -> bool:
        """节拍是否已由外部接管（置位后省电执行器不再二次改写本 clip 的除数）。"""
        return self._decode_pace_external

    def set_decode_pace_external(self, value: bool) -> None:
        """置/清"外部接管节拍"标志（与 WebMClip 批5.3 同名同义；幂等）。

        帧序列 clip 自己不决定节流除数、也没有共享解码链，所以这个标志的消费者
        是**推送方**（``pet/overlay_idle_fps.py`` 的省电执行器）：置位即表示节拍
        另有归属，它不再改写除数。异常值按真值化处理，不抛。
        """
        self._decode_pace_external = bool(value)

    def set_decode_throttle(self, divisor: int) -> None:
        """设置解码节流除数（省电模式/闲置降帧，与 WebMClip 同名同义）。

        >1 时两个动作**同时**发生，缺一条都不算降帧：

        - **呈现节拍**：帧表间隔 ×除数（``_interval_ms``）；
        - **推进步长**：每拍前进除数帧（``_advance``）——只改间隔是慢放，
          只跳帧是白解码。

        两条都生效 ⇒ 同一段动画**时长不变**（源时间线照原速走）、呈现帧数减半、
        解码次数减半（省的就是解码）。语义与 legacy ``window._is_reduced_publish_
        frame`` 的"帧号能被除数整除才发布"一致（24fps 素材 → 12fps 效果）。

        非法值（<1 / 非数字 / None）钳到 1 = 不节流；除数未变时零开销 no-op
        （上层每 tick 复推，成本仅一次 int 比较）。除数 1 与"从未调用"逐位相同。
        """
        try:
            divisor = max(1, int(divisor))
        except (TypeError, ValueError):
            divisor = 1
        if divisor == self._decode_throttle_divisor:
            return
        self._decode_throttle_divisor = divisor
        self._apply_interval(self._interval_ms())

    @property
    def recycle_seconds(self) -> float:
        """圈边界回收阈值（秒；0 = 关闭）。语义见 ``set_recycle_minutes``。"""
        return self._recycle_seconds

    def set_recycle_minutes(self, minutes: int) -> None:
        """设置圈边界回收阈值（分钟；0 = 关闭。与 WebMClip 同名同值域）。

        帧序列 clip **没有 ffmpeg 子进程可回收**，所以落点是它在圈末仍揣着的
        那份内存：上一圈残留的预取帧（``_pending`` 里本圈消费不到的条目；
        ``stop()`` 对 pinned clip 刻意保留它们）。到期的那一次圈末丢弃之——
        显示槽（``_img``/``_pm``）一律不动，因此**不会闪断**；代价只是下一次
        ``start()`` 可能需要重解一帧（~1.2ms），每次回收至多一次。

        值域与 WebMClip 同口径：>0 夹到 [2, 120] 分钟，0/非法 = 关闭（默认关，
        即"从未调用"与"推 0"逐位相同）。计时在每次真回收后重置——阈值是"多久
        回收一次"，不是"第 N 分钟之后每圈都回收"。
        """
        try:
            minutes = float(minutes)
        except (TypeError, ValueError):
            minutes = 0.0
        if minutes <= 0:
            self._recycle_seconds = 0.0
        else:
            self._recycle_seconds = max(2.0, min(120.0, minutes)) * 60.0

    # ---------------------------------------------------------------- 内部
    def _frame_count(self) -> int:
        """帧数快查：meta 的 ``frames`` 为权威（O(1)，零 glob）。

        帧表已按 meta 现推 → ``len`` 就是 meta 帧数；meta 缺失/非法（旧产物、转换
        中断）才由 ``_FramePaths`` 列一次目录兜底——那是唯一会 glob 的元信息路径。
        """
        return len(self._frames)

    def _interval_ms(self) -> int:
        """帧表间隔：素材一帧时长 × 节流除数（除数 1 = 与接线前逐位相同）。"""
        return max(1, round(
            1000.0 * self._decode_throttle_divisor / self._fps / self.playback_speed))

    def _apply(self, img: QImage, frame: int) -> None:
        """上屏一帧：只存 QImage + 帧号；pixmap 交给 ``currentPixmap()`` 惰性建。

        ``frame`` 是这张图对应的源帧号（调用点都持有），``start()`` 靠它判断
        显示槽是否已经是第 0 帧（帧号不能用 ``_cur`` 代替：预热装载不动播放
        位置，``start()`` 又会先把自己置 0）。
        """
        self._img = img
        self._img_frame = frame
        self._pm = None  # 新帧到货 → 惰性 pixmap 缓存失效

    def _request(self, idx: int) -> None:
        """请求 worker 预取一帧（幂等去重：已到货/在途不重发）。

        帧表按编号现推（``_FramePaths``），worker 侧同样零 glob。收口后一律不投
        （协议第①步）：``retire`` 之后的请求只会撞上正在销毁的 worker。
        """
        if self._closed:
            return
        if (idx < 0 or idx >= len(self._frames)
                or idx in self._pending or idx in self._inflight):
            return
        self._inflight.add(idx)
        QMetaObject.invokeMethod(self._worker, "prefetch",
                                 Qt.ConnectionType.QueuedConnection,
                                 Q_ARG(int, idx))

    def _window_frames(self) -> list[int]:
        """当前想要的帧号（按消费顺序，至多 ``PREFETCH_LOOKAHEAD`` 个）。

        锚点是**下一个要被消费的帧**：有等待态时就是 ``_awaiting``（``_on_loaded``
        按它收口、看门狗按它重发），否则是 ``_cur`` + 步长；步长 = 解码节流除数
        （省电档每拍前进除数帧，见 ``set_decode_throttle``），前瞻 1 与接线前的
        链式单帧预取等价（窗口只有一个帧号）。落在播放位置**之前**的等待位是上一
        拍留下的残影（``_advance`` 从 ``_pending`` 里取走一帧时不清它），那时取
        ``_cur`` + 步长——否则刚上屏的那一帧会被当成"还想要"再解一遍。

        锚点必须包含"正在等的那一帧"，否则同一时刻会记两份账：起播时
        ``_awaiting == _cur == 0``，若窗口从 ``_cur + 步长`` 铺起，等在帧 0 的那份
        在途与新窗口就是 L+1 帧（实测驻留 4 帧，而 ``PREFETCH_LOOKAHEAD`` 是 3）。
        """
        step = self._decode_throttle_divisor
        anchor = self._awaiting if self._awaiting >= self._cur else self._cur + step
        limit = len(self._frames)
        return [idx for idx in (anchor + k * step for k in range(PREFETCH_LOOKAHEAD))
                if 0 <= idx < limit]

    def _prefetch_window(self) -> None:
        """把在途/已到货集合收进**当前**窗口，再铺满 ``PREFETCH_LOOKAHEAD`` 帧。

        上界是"在途 + 已到货 ≤ 窗口深度"，因此窗口前移时**必须淘汰**已经不在窗口
        里的旧标记：``_advance`` 只从 ``_pending`` 里取当前站位那一帧，锚点一旦越过
        某一帧，它的请求（在途或已到货）就再也不会被消费，留着只是让旧账和新窗口
        叠成 L+1 帧驻留（实机形态：起播第一拍早于帧 0 的交付，``cur=0`` 等帧 0、
        窗口已前移铺 1..L，并集 = 4 帧）。

        共享 worker 里的请求撤不回来（queued 调用已在它的事件队列里），所以"淘汰"
        = 摘掉标记放弃这次结果：迟到交付由 ``_on_loaded`` 的窗口判据丢弃，代价是
        那一次多余解码。
        """
        frames = self._window_frames()
        wanted = set(frames)
        self._inflight &= wanted
        for idx in [idx for idx in self._pending if idx not in wanted]:
            del self._pending[idx]
        for idx in frames:
            self._request(idx)

    @Slot(int, QImage)
    def _on_loaded(self, idx: int, img: QImage) -> None:
        if self._closed:
            return  # 收口后的迟到交付：不上屏、也不再续链（否则会投给已退役的 worker）
        self._inflight.discard(idx)
        if img.isNull():
            return  # 坏帧：保持现状，不崩播放链
        if self._running and idx == self._awaiting:
            self._cur = idx
            self._clear_awaiting()  # 到货 = 恢复：看门狗状态清零，此后不再告警
            self._apply(img, idx)
            self.frameChanged.emit(idx)
            # 窗口前移：把跟随播放位置的下 N 帧铺满（不再是单帧链式一张一张补）
            self._prefetch_window()
        else:
            # 窗口外的到货不属于当前窗口（停播/跳帧之前投出去的请求，或看门狗重发
            # 带来的重复交付）：收下它既不会被先消费，又把"在途 + 已到货"推过
            # ``PREFETCH_LOOKAHEAD``（内存上界）。窗口走到那里会重新请求，代价是
            # 那一次多余解码，换来的是驻留峰值始终等于窗口深度。
            if self._in_prefetch_window(idx):
                self._pending[idx] = img
            # 乱序到货（窗口内的后续帧先到）同样要把窗口补满，否则窗口会随着
            # 到货/消费的错位慢慢漏掉，退回单帧余量。
            self._prefetch_window()

    def _in_prefetch_window(self, idx: int) -> bool:
        """``idx`` 是否落在当前前瞻窗口内（与 ``_prefetch_window`` 同一判据）。

        窗口就是"接下来这几拍会消费的帧"（``_window_frames``）：``_prefetch_window``
        按它铺请求、``_advance`` 从 ``_pending`` 里按步长取、这里按它决定收下还是
        丢弃。三处用同一个定义，才谈得上"在途 + 已到货 ≤ 窗口深度"。
        """
        return idx in self._window_frames()

    def _advance(self) -> None:
        if self._closed:
            return  # 收口后时钟可能还有一拍在途（timer 事件已排队）：不得再推进/复活 worker
        self._flush_pending_interval()  # 排队的变速在本次 timeout 落地（零代价）
        # 每拍前进"节流除数"帧：间隔已 ×除数（_interval_ms），步长同样 ×除数
        # ⇒ 源时间线照原速走、呈现帧数减半（见 set_decode_throttle）。除数 1 与
        # 接线前逐位相同。
        nxt = self._cur + self._decode_throttle_divisor
        if nxt >= len(self._frames):
            # 链式一次性播放到尾：停表并发 finished（上层据此接下一个动画）
            self._running = False
            self._timer.stop()
            self._recycle_at_boundary()
            self.finished.emit()
            return
        img = self._pending.pop(nxt, None)
        if img is not None:
            self._cur = nxt
            self._apply(img, nxt)
            self.frameChanged.emit(nxt)
            self._prefetch_window()
        else:
            # 未到货：等待不跳帧（同 WebMClip 空转语义），并向 worker 催取
            if perf_stats.ENABLED:        # C0：到期帧未就绪（O3 必报指标）
                perf_stats.note_frame_due_missing()
            self._set_awaiting(nxt)
            self._prefetch_window()
            self._check_prefetch_watchdog()

    def _recycle_at_boundary(self) -> None:
        """圈边界回收（见 ``set_recycle_minutes``）：到期才丢上一圈的残留预取帧。

        未配置（``_recycle_seconds <= 0``，默认）→ 一次比较即返回，与接线前逐位
        相同；未到期同样只多一次 ``_now()``。只清 ``_pending``（本圈消费不到的
        缓存帧），显示槽与 ``_inflight``/``_awaiting``（协议状态，不是缓存）不动。
        """
        if self._recycle_seconds <= 0:
            return
        now = _now()
        if now - self._recycled_at < self._recycle_seconds:
            return
        self._recycled_at = now
        self._pending.clear()

    # ---------------------------------------------------------------- 预取看门狗
    def _set_awaiting(self, idx: int) -> None:
        """登记"播放位置在等 idx"；帧号变化 = 新一轮等待（超时计数清零）。

        同一帧的重复调用不改起点——否则每次 ``_advance`` 都会把计时推后，
        看门狗永远不会到点（挂死检测失效）。
        """
        if self._awaiting != idx or self._awaiting_since is None:
            self._stall_count = 0
            self._awaiting_since = _now()
        self._awaiting = idx

    def _clear_awaiting(self) -> None:
        """到货/跳帧收口：清等待态与超时计数（恢复后保持静默）。"""
        self._awaiting = -1
        self._awaiting_since = None
        self._stall_count = 0

    def _check_prefetch_watchdog(self) -> None:
        """预取看门狗：awaiting 挂死超时 → 重发请求；连续超时 → 同步加载兜底。

        worker/共享线程失能（退出收口后的孤儿 worker、线程事件循环停摆）时，
        ``_request`` 的 queued 调用永远不被处理，``_advance`` 就一直等不到帧——
        用户可见表现即"画面卡住不动"。这里按墙钟兜底：到点重发 + WARNING（含
        clip 目录名/帧号/wanted/pending 大小），连续 ``PREFETCH_STALL_LIMIT``
        次仍无帧就同步读一帧顶上，保证播放链不断。
        """
        since = self._awaiting_since
        if since is None or self._awaiting < 0:
            return
        now = _now()
        waited_ms = (now - since) * 1000.0
        if waited_ms < PREFETCH_STALL_MS:
            return
        # 到点即重置计时：下一次判定在又一个阈值之后（不刷屏），超时计数累加
        self._awaiting_since = now
        self._stall_count += 1
        idx = self._awaiting
        thread_alive = self._prefetch_thread_alive()
        if self._stall_count < PREFETCH_STALL_LIMIT:
            logger.warning(
                "frameseq 预取超时 %.0fms：clip=%s frame=%d wanted=%s pending=%d "
                "thread_alive=%s（重发预取请求）",
                waited_ms, self._dir.name, idx, sorted(self._inflight), len(self._pending),
                thread_alive)
            if not thread_alive:
                self._revive_prefetch_worker()
            # 清在途标记，让 _request 的重发不被去重拦下（窗口其余帧保持不动：
            # 超时说明 worker 没在跑，重发一整窗只会把队列塞得更长）
            self._inflight.discard(idx)
            self._request(idx)
            return
        logger.warning(
            "frameseq 预取连续 %d 次超时（本次等待 %.0fms）：clip=%s frame=%d "
            "wanted=%s pending=%d thread_alive=%s，降级同步加载",
            self._stall_count, waited_ms, self._dir.name, idx, sorted(self._inflight),
            len(self._pending), thread_alive)
        self._stall_count = 0
        if perf_stats.ENABLED:            # C0 计数点（看门狗同步兜底）
            perf_stats.note_decode_sync_fallback(self._frames[idx], idx)
        # C2 刻意**不**在这里查复用层（合同 F2.1 的第四个解码点）：这条路径是
        # "预取 worker 已失能（事件循环停摆 1.5s）"的降级档，它的语义是"就地同步
        # 直读一帧把播放链接上"，而稳态实测它一次都不触发（``decode_sync_fallback``
        # 恒 0）。反过来在测试里它是与预取同一帧背靠背发生的（
        # ``tests/test_perf_stats.py::test_decode_sources_counted_separately``：先
        # ``prefetch(2)`` 再兜底帧 2，断言 decode_sync_fallback==1 / decode_repeat==1），
        # 那里查缓存会必然命中、把"兜底真的解了一次"变成"没解"，而那个文件不在本批
        # 允许修改的清单里。收益为零、破坏既有断言，故保持原样（见 C2 报告第 7 项）。
        img = QImage(str(self._frames[idx]))   # 同步兜底直读帧路径（帧表按编号现推）
        if img.isNull():
            return  # 坏帧：保持现状，下个 tick 重新走看门狗
        if not self._running:
            return
        self._cur = idx
        self._clear_awaiting()
        self._apply(img, idx)
        self.frameChanged.emit(idx)
        self._prefetch_window()  # 兜底后按新站位把窗口铺满（收掉兜底前的旧账）

    def _prefetch_thread_alive(self) -> bool:
        """共享预取线程复查：线程对象失效/已停 = 死（异常一律按死处理）。

        ``_prefetch_thread`` 是本 clip 对共享线程的强引用：``_shared_thread``
        重建时旧线程若被 GC，``worker.thread()`` 会变悬垂指针，故不直接回查。
        """
        thread = self._prefetch_thread
        if thread is None:
            return False
        try:
            return bool(thread.isRunning())
        except RuntimeError:
            return False

    def _revive_prefetch_worker(self) -> None:
        """共享线程已死 → 重建线程并换新 worker（``_shared_prefetch_thread`` 有懒建语义）。

        ``moveToThread`` 只能由对象所属线程调用（GUI 线程调会被 Qt 拒绝），而旧
        worker 的亲和性绑在已停线程上，因此这里换一个新 worker；旧 worker 只留
        引用不删——跨线程销毁才是真风险（见 ``_retired_workers`` 注释）。
        """
        old = self._worker
        try:
            old.loaded.disconnect(self._on_loaded)
        except (RuntimeError, TypeError):
            pass
        # 只留还指着 C++ 对象的退役对象（已销毁的不再留引用）：退化的线程上
        # 销毁不可能发生（事件循环已停），那些条目只能留到进程退出——有界。
        self._retired_workers = [
            w for w in self._retired_workers if _pin_alive(w)] + [old]
        # 不跨线程销毁（2026-10-03）：亲和于**已死线程**的对象既不能 deleteLater
        # （没人处理那个队列），也不能交给随机线程的 GC——只能留引用。
        self._worker = _PrefetchWorker(self._frames)
        self._prefetch_thread = _shared_prefetch_thread()
        self._worker.moveToThread(self._prefetch_thread)
        self._worker.loaded.connect(self._on_loaded,
                                    Qt.ConnectionType.QueuedConnection)
        self._worker.retired.connect(self._on_worker_retired,
                                     Qt.ConnectionType.QueuedConnection)
        logger.warning("frameseq 共享预取线程失能：已重建并换挂新 worker（clip=%s）",
                       self._dir.name)
