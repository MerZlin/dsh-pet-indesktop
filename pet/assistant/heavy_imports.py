# -*- coding: utf-8 -*-
"""助手「打开」路径上的重模块懒加载槽 + 首帧之后的有界预热（启动第二刀）。

**为什么要这个模块**：`import pet.assistant.panel` 曾经在模块顶层把整个对话引擎
拉进来（`pet.chat.service` → `pet.chat.providers` → `pet.chat.agent_tools` →
docx / exec / urllib 一串），同目录 importtime 实测 164 ms；首次构造还顺手 import 了
助手设置页（`pet.assistant.settings` → `pet.settings_widgets` → `pet.context_menus.*`）
与执行器（`pet.chat.exec_runtime` → `pet.agent_exec.*`），合计又 180 ms 上下。这些
都发生在**用户按下「打开肥鱼助手」的那一帧**，GUI 线程被按住，桌宠跟着不动。

**两条硬要求**

1. **首帧之前不 import 重模块**：先让顶栏 + 空态 + 输入区画出来（见 `panel.py` 的
   `_WarmBridge` 与 `showEvent`）。
2. **首帧之后必须自己好起来，不许把卡顿留给用户的第一次点击/发送**：所以打开之后
   立刻做一次**预热**，按固定顺序 import 上面那一串；面板在预热完成时（GUI 线程）
   把真 `ChatService` 建出来并接线。

**预热在 GUI 线程上做，而且切成有界的小片（2026-12-11 改）**

改前是一条后台线程做 import。四文件组合 × 20 轮压测里 **2/20 轮**吃 `0xC0000005`：
栈是「进程里有一次 `Garbage-collecting`」+「另一根线程正在 `_compile_bytecode`
（`marshal.loads` 一个 `.pyc`）」，其中一轮的帧直接落在 `_warm_once` 起的 import
线程上；同一组合只关掉这条线程 → **0/20**。后台线程在解释器里 import / 编译字节码，
和 GC 抢同一份进程状态——这不是加锁能解决的：崩的时候那条线程**已经**持有 import
锁，栈里就是 `_load_unlocked`。

所以现在 import 一律在调用线程（= GUI 线程）做，并且**每次只做一小片**
（:data:`WARM_SLICE_S`）：面板用一拍 0 ms 的定时器一片一片推进，片与片之间把事件循环
还给界面。懒加载槽（:func:`chat_service` / `LazyModule`）与函数级 import 一个都没动，
预热没跑完就用，就地 import，行为与"没有预热"逐位一致，只是那一次付全价。代价是这
段开销从"完全看不见"变成"首帧之后的若干小片"，单拍最长的就是一次 import（本机实测
`pet.chat.service` 0.3–0.6 s）。

**字形预热仍然留在一条线程上**（:func:`_warm_fonts`）：它只做一次
`QFontMetrics.horizontalAdvance`，**不 import**（`QFont`/`QFontMetrics` 由主线程先取
好再传进去）、不建 QObject、不画东西。所以它与上面那条 import 线程不是同一件事；把
它放到 GUI 线程反而等于在窗口刚出来时插一段 0.4–0.7 s 的冻结。理由与实测见
`_FONT_WARM_GLYPHS`。

**失败只记录不抛**：预热是旁路，真用到时该抛的还会抛。
"""

from __future__ import annotations

import importlib
import logging
import sys
import threading
import time

log = logging.getLogger(__name__)

#: 预热顺序 = 真实使用时的依赖顺序：先引擎（service → providers → agent_tools），
#: 再执行面，再工作记录 / 设置页。顺序本身没有正确性要求（import 会自己拉依赖），
#: 但按"最可能被先用到"排能让预热的中途状态尽早可用。
WARM_TARGETS = (
    "pet.chat.service",
    "pet.chat.agent_tools",
    "pet.chat.compaction",
    "pet.chat.agent_write",
    "pet.chat.exec_runtime",
    "pet.agent_exec.coordinator",
    "pet.chat.memory",
    "pet.assistant.work_record",
    "pet.assistant.settings",
    # 面板自己的 turn 链（compaction / session / prompt / plan / context_spill /
    # usage / turn_journal / work_record）：顶层被 `LazyModule` 挡住了，第一次真正
    # 访问是首帧之后的 `refresh_status()`。
    "pet.assistant.turn",
)


def _warm_credential_store() -> None:
    """预热凭据存储（**不读任何秘密**）。

    首次发送会走 `Config.resolve_api_key` → `pet.chat.models.SecretStore()`；那个
    `__init__` 里 `import keyring`，而 `available` 探测后端时会连带
    `win32ctypes` / `pycparser` / `cffi` / `jaraco` / `more_itertools`。实测这一串
    ≈700 ms（同目录 importtime 口径：`secret_store.py::_keyring_module` 里的 `import keyring` 等两处各 201 ms / 208 ms，
    其余为嵌套），全部只是为了"这台机器有没有钥匙串"——和助手本身毫无关系。

    这里只**构造实例并探测一次后端**，不调 `get()`，所以不读、不打印任何凭据；
    把这笔开销提前到预热里，首次发送就不再付。失败只记（凭据存储坏掉时本来就有
    既有的降级路径）。

    探测结果是进程级的：`keyring.get_keyring()` 自己就把后端缓存在 `keyring.core`
    里，所以后面别的 `SecretStore()` 实例（`resolve_api_key` 每次都新建一个）拿到的
    `available` 是免费的——实测第二个实例 `available` **0.0 ms**，被
    `tests/test_assistant_startup2.py::test_a_second_secret_store_does_not_re_probe_the_backend`
    钉住。这就是为什么 `_usable` 保持实例属性、不加进程级缓存。
    """
    from ..chat.models import SecretStore

    SecretStore().available


#: 首次发送前必须"落地"的字形（进程级一次性整形，见 :func:`_warm_fonts`）。
#:
#: 只有 `⋯`（U+22EF，助手消息格右上角那个"更多"按钮的文案，`cards.py::tool_output_text`）。
#: 二分实测（真显示，全新进程）：首个助手气泡第一次真正显示时 `bubble.set_state`
#: 花 430–530 ms，把整条路径都拆过——不是 QSS、不是 wordWrap、不是 StepBar /
#: PetAvatar / ThinkingPanel，也不是应用字体；**只把这个按钮的文案换成 `:`**，
#: `set_state` 从 435 ms 掉到 0.6 ms。单独量 `horizontalAdvance("⋯")`：首次
#: 400–690 ms、第二次 0.0 ms，且换任何字体族都一样贵 ⇒ 是这一类字形在本进程里
#: 第一次走形（shaping）时的一次性初始化，不是"哪个控件贵"。
#:
#: 不去改那个字形：同一个 `⋯` 也出现在 `pet/assistant/task_log.py`（不属本批），
#: 只改一处会让两个列表的"更多"长得不一样；那是设计决策，不是性能修法。
_FONT_WARM_GLYPHS = ("\u22ef",)

_READY = False
#: 还没做的预热步骤（``("font", font)`` / ``("import", 名字)`` / ``("credential", None)``）；
#: ``None`` = 这一轮预热还没开始。
_PENDING: list[tuple[str, object]] | None = None
_FONT_THREAD: threading.Thread | None = None
#: 主线程取好的 ``(QFont, QFontMetrics)``：字形线程里**不再 import**（见模块 docstring）。
_FONT_QT: tuple | None = None
#: 每个模块一行：``{"module": 名字, "ms": 耗时, "ok": 是否成功}``（失败也留痕）。
_REPORT: list[dict] = []


def chat_service():
    """真 `ChatService` 类（懒加载槽：首帧之后 / 首次真正要用时才 import）。"""
    from ..chat.service import ChatService

    return ChatService


class LazyModule:
    """模块级懒加载代理：第一次属性访问时才 `import`（启动第二刀）。

    为什么需要它：`pet/assistant/panel.py` 顶层 `from . import turn` 一行就会把
    `turn` 及其整条依赖（compaction / models / session / work_record / prompt /
    plan / context_spill / usage / turn_journal）拖进打开路径——实测 74 ms，而构造
    期根本用不到它（第一处访问来自 `refresh_status()`，而那一句已被推迟到首帧之后）。

    用法上它和真模块没有区别（`turn_mod.workspace_facts(...)` 照旧），所以调用点
    不用改一行：这也是选代理而不是给二十处调用点加函数级 import 的原因（漏一处就是
    `NameError` 砸在用户脸上）。代价是 `isinstance`/`is` 这类身份比较拿不到真模块——
    `panel.py` 里没有这种用法，`tests/test_assistant_panel.py` 也不 patch 这些名字。
    """

    __slots__ = ("_dotted", "_module")

    def __init__(self, dotted: str) -> None:
        self._dotted = dotted
        self._module = None

    def _load(self):
        if self._module is None:
            self._module = importlib.import_module(self._dotted)
        return self._module

    def __getattr__(self, name: str):
        return getattr(self._load(), name)

    def __repr__(self) -> str:  # pragma: no cover - 只给排查看的
        state = "loaded" if self._module is not None else "lazy"
        return f"<LazyModule {self._dotted} ({state})>"


def lazy_module(dotted: str) -> LazyModule:
    """→ :class:`LazyModule`（面板顶层用它把重模块挡在打开路径之外）。"""
    return LazyModule(dotted)


#: 一次 `warm()` 最多占用调用线程多久（秒）。一片 = 至少一个步骤，所以真正的最长
#: 阻塞是"一次 import 的耗时"（本机实测 `pet.chat.service` 0.3–0.6 s，其余 ≤0.2 s）。
#: 0.04 的作用是让便宜的步骤（若干小模块、凭据存储的嵌套 import）攒在一拍里做完，
#: 而不是一个模块一拍。
WARM_SLICE_S = 0.04

#: 等字形预热线程的上限（秒）。实测一次 0.69–0.73 s（5 次），给 10 s 余量；
#: 超时照常放行就绪——字体子系统卡住不许把"能不能发送"一起按死。
FONT_WARM_JOIN_S = 10.0


def _font_qt_types():
    """调用线程上的 ``(QFont, QFontMetrics)``（取不到就抛，由预热记一笔）。"""
    from PySide6.QtGui import QFont, QFontMetrics

    return QFont, QFontMetrics


def _warm_fonts(font) -> None:
    """把 `⋯` 的首次字形整形做掉（**不画任何东西**）。

    为什么必须在发送之前做：见 `_FONT_WARM_GLYPHS` 上的实测。这笔钱是进程级一次的，
    但它落在"首个助手气泡第一次真正显示"那一帧上——也就是用户按下发送的那一刻。

    **为什么放后台线程**：这一步只做度量（`QFontMetrics.horizontalAdvance`），不建
    QObject、不碰任何控件、不画任何东西，所以没有 `_default_broker` 那类"跨线程造
    Qt 对象"的风险。反过来说，把它放 GUI 线程就等于在窗口刚出来时插一段 0.4–0.7 s
    的冻结——那正是用户抱怨的那件事，只是换了个时刻。实测后台做完之后 GUI 侧再量
    同一个字形是 1.5–2.2 ms（5/5 次）。

    **这条线程里不许 import**：`QFont` / `QFontMetrics` 由 :func:`_start_font_warm` 在
    主线程取好放进 `_FONT_QT`（`pet.assistant.heavy_imports` 的模块 docstring 记的就是
    "后台线程 import 会在 GC 里吃 0xC0000005" 这件事）。

    `font` 由调用方在 GUI 线程取好（面板的字体，气泡正是继承它）。取不到（没有
    QApplication / 无头环境）就跳过：那时也没有"首次显示"要预热。

    失败只记不抛——预热是旁路，首次发送会照旧自己付这笔钱，行为与没有这一条一致。
    """
    if font is None:
        return
    tick = time.perf_counter()
    ok = True
    try:
        types = _FONT_QT
        if types is None:
            # 主线程没预取过类型就只能就地取——而那就是一次 import，**不许在字形线程里
            # 发生**（产品路径上 `_start_font_warm` 一定先预取过，走到这里说明有人绕过
            # 了它）。宁可这次预热失败（首次发送自己付），也不把 import 放回后台线程。
            if threading.current_thread() is not threading.main_thread():
                raise RuntimeError("字形预热线程没有拿到主线程预取的 QFont 类型")
            types = _font_qt_types()
        font_class, metrics_class = types
        metrics = metrics_class(font_class(font))
        for glyph in _FONT_WARM_GLYPHS:
            metrics.horizontalAdvance(glyph)
    except Exception:  # noqa: BLE001 - 预热是旁路：失败只记，首次发送会自己付
        ok = False
        log.warning("助手预热没能准备卡片菜单字形（首次发送时会再试）", exc_info=True)
    _REPORT.append({
        "module": "QFontMetrics(" + "".join(_FONT_WARM_GLYPHS) + ")",
        "ms": round((time.perf_counter() - tick) * 1000.0, 1),
        "ok": ok,
    })


def _start_font_warm(font) -> threading.Thread | None:
    """另起一条线程做字形预热，让长的那一笔（0.4–0.7 s）与 import 片并行。"""
    global _FONT_QT
    if font is None:
        return None
    try:
        _FONT_QT = _font_qt_types()      # 主线程取好：线程里就只剩度量，没有 import
    except Exception:  # noqa: BLE001 - 没有 Qt：字形线程自己会失败并记一笔
        _FONT_QT = None
    thread = threading.Thread(
        target=_warm_fonts, args=(font,), name="assistant-font-warm", daemon=True)
    thread.start()
    return thread


def _run_import(name: str) -> None:
    tick = time.perf_counter()
    ok = True
    try:
        importlib.import_module(name)
    except Exception:  # noqa: BLE001 - 预热是旁路：失败只记，不打断后面的目标
        ok = False
        log.warning("助手预热没能 import %s（已跳过，真用到时会再试）", name,
                    exc_info=True)
    _REPORT.append({
        "module": name,
        "ms": round((time.perf_counter() - tick) * 1000.0, 1),
        "ok": ok,
    })


def _run_credential() -> None:
    tick = time.perf_counter()
    ok = True
    try:
        _warm_credential_store()
    except Exception:  # noqa: BLE001 - 凭据存储坏掉有既有降级路径，预热不替它抛
        ok = False
        log.warning("助手预热没能准备凭据存储（首次发送时会再试）", exc_info=True)
    _REPORT.append({
        "module": "pet.chat.models.SecretStore",
        "ms": round((time.perf_counter() - tick) * 1000.0, 1),
        "ok": ok,
    })


def _plan(font) -> list[tuple[str, object]]:
    """预热步骤表：先起字形线程（它最长、且与 import 无关），再按依赖顺序 import。"""
    steps: list[tuple[str, object]] = []
    if font is not None:
        steps.append(("font", font))
    steps.extend(("import", name) for name in WARM_TARGETS)
    steps.append(("credential", None))
    return steps


def _finish() -> None:
    """收尾：有界地等字形线程，然后置就绪。"""
    global _READY
    # `_READY` 的含义是"首次发送要用的都备好了"：字形没落地就还不算就绪——否则这次
    # 预热等于把这一笔原封不动留在首次发送上。
    # **有界地等**：字形线程万一卡住（字体子系统异常），不能把"就绪"永远按在这里——
    # 那会让面板一直停在"正在准备…"、按发送一直被排队。超时就照常放行，首次发送自己
    # 付那一笔（与没有这条修法时一致），并留一条 warning。
    thread = _FONT_THREAD
    if thread is not None:
        thread.join(FONT_WARM_JOIN_S)
        if thread.is_alive():
            log.warning("助手字形预热 %.0fs 未完成（就绪照常放行，首次发送会自己付这笔）",
                        FONT_WARM_JOIN_S)
    _READY = True


def warm(font=None) -> bool:
    """在**调用线程**上做（或继续做）一片预热，返回是否已经就绪。

    为什么要分片、为什么不开线程：见模块 docstring（后台线程 import 在 GC 里吃
    `0xC0000005`，20 轮 2 次；去掉后 0/20）。一片最多 :data:`WARM_SLICE_S`，但**至少
    做一个步骤**，所以最长的单拍 = 最长的一次 import。

    调用方有两种：

    * 有事件循环的（面板）：一拍调一次，就绪为止——见 `panel.py` 的
      `_start_heavy_warmup` / `_poll_heavy_ready`；
    * 没事件循环的（探针、脚本）：`warm()` 之后接 :func:`wait_ready`，那里会把剩下的
      步骤一次做完。

    `font`：GUI 线程取好的 `QFont`（面板字体），只在**第一次**调用时有用（之后步骤表
    已经定了）。不传时这里**自己**在调用线程取一次应用字体——忘了传不等于"不做字形
    预热"，否则这一条修法会因为一个漏参数静默失效。连 QApplication 都没有（无头
    测试）时跳过：那时也没有"首次显示"要预热。
    """
    global _PENDING, _FONT_THREAD
    if _READY:
        return True
    if _PENDING is None:
        _PENDING = _plan(font if font is not None else _app_font())
    tick = time.perf_counter()
    while _PENDING:
        kind, arg = _PENDING.pop(0)
        if kind == "font":
            _FONT_THREAD = _start_font_warm(arg)
        elif kind == "import":
            _run_import(str(arg))
        else:
            _run_credential()
        if time.perf_counter() - tick >= WARM_SLICE_S:
            break
    if not _PENDING:
        _finish()
    return _READY


def _app_font():
    """调用线程上的应用字体（没有 QApplication 就 ``None``）。"""
    try:
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            return None
        return QFont(app.font())
    except Exception:  # noqa: BLE001 - 没有 Qt / 没有字体：不预热就是了
        return None


def warm_ready() -> bool:
    """预热是否已经跑完（失败的目标也算"跑完"——它们会在真正用到时重新抛）。"""
    return _READY


def warm_running() -> bool:
    """预热**已经开始、还没跑完**。发送路径据此决定"等一下"还是"就地 import"。"""
    return _PENDING is not None and not _READY


def wait_ready(timeout: float | None = None) -> bool:
    """把预热做完，返回是否真的就绪（给探针与"首次使用要等待"的调用方用）。

    线程没了，所以"等"就是"在这里把剩下的步骤做完"：分片只是为了让 GUI 线程在面板
    那条路径上能插得进重绘，不是为了让别人替它做。`timeout` 只用来限住字形线程那一等
    （见下），其余每一步都是有界的。

    **返回就意味着真的做完了**：`_finish()` 对字形线程只做**有界**的 join（GUI 路径
    不许为字体子系统把"能不能发送"按死），超时也照常置就绪。那条路留给界面；这里的
    契约不同——调用方明确在等，所以还要把那条线程等到真的结束，否则"就绪"之后主线程
    仍会和一条还在整形的线程抢同一拍。等待上限跟着调用方给的 ``timeout`` 走；没给时
    用 :data:`FONT_WARM_JOIN_S`（**不是无界**：这里的等也守着"字体子系统卡住不许把
    调用方一起按死"这条既有纪律）。
    """
    while not _READY:
        warm()
    thread = _FONT_THREAD
    if thread is not None and thread.is_alive():
        thread.join(FONT_WARM_JOIN_S if timeout is None else timeout)
        if thread.is_alive():
            log.warning("助手字形预热 %.0fs 仍未结束（就绪照常放行，首次发送会自己付这笔）",
                        float(timeout if timeout is not None else FONT_WARM_JOIN_S))
    return _READY


def warm_report() -> list[dict]:
    """每个模块一行 ``{"module", "ms", "ok"}``（报告与排查用；未跑完时是当前进度）。"""
    return [dict(row) for row in _REPORT]


def reset_for_tests() -> None:
    """测试用：把预热状态清回"没跑过"（产品代码不调用）。"""
    global _PENDING, _READY, _FONT_THREAD, _FONT_QT
    _PENDING = None
    _READY = False
    _FONT_THREAD = None
    _FONT_QT = None
    _REPORT.clear()


def loaded(names) -> list[str]:
    """这批模块里还有哪些**没**在 `sys.modules`（探针/测试用的只读查询）。"""
    return [name for name in names if name not in sys.modules]
