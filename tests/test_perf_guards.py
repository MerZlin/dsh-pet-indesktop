# -*- coding: utf-8 -*-
"""性能回归守卫：把已经落地的优化钉成**可重复跑**的阈值（2026-10-31）。

34 批优化（启动 import、首发送预热、记录页渲染复用池、记忆三层注入、斜杠命令解析…）
此前都只有**报告**在说"快了"，没有任何机器判据能阻止后续批次把它们改回去。
本文件只做两件事：**量**，然后**断言不超过阈值**。不碰实现、不改产品行为。

阈值从哪来（每一条用例的 docstring 里也写了它自己那一份）：

======================================  ============================  ==============
守卫                                    依据（哪份报告哪次实测）        本机标定
======================================  ============================  ==============
`import pet.assistant.panel` 的模块面     STARTUP-IMPORT 报告 §3        子进程实测
打开助手（构造）耗时                      STARTUP-2 报告 §4.1（155 ms） 228 ms 中位
预热后首发送 ÷ 稳态倍数                   STARTUP-2 §4.1（218.6 / 40.8） 5.74 倍
任务记录页单次渲染 p95                    A5-TAIL §2 / A5-TAIL2 §1      3.24 ms
记忆注入总量 1500 字 + 10 与 1000 条等长  MEMORY-TIERS §2               逐字符相等
斜杠命令解析一次                          SLASH-COMMANDS §2.1           2.0–3.3 µs
======================================  ============================  ==============

**本机标定**（`2026-10-31`，脚本 `.scratch/perf-guards/calibrate.py`，同一台机上主树
正在跑全量 pytest ⇒ 下面这些数字是**高负载侧**的读数，阈值按它们留余量）::

    import pet.assistant.panel        499 ms（不断言的参考值）
    构造 AssistantPanel               233.1 / 210.9 / 228.2 ms（3 次全新解释器，中位 228.2）
    首发送 / 稳态                     5.94 / 5.74 / 5.52 倍（first 304 / 300 / 281 ms，
                                      steady 中位 51.2 / 52.3 / 50.9 ms）
    任务记录页 refresh                median 1.41 / p95 3.24 / max 3.72 ms（n=20）
    parse_input                       /new 2.04、/model+arg 3.30、正文 1.33、未知 1.62、
                                      空 1.13 µs/次（n=5000）

阈值的取法：**留 ≥2.5× 余量 + 挡在"改回去"那一侧**。例：预热后的首发送曾经是稳态的
12.7 倍（STARTUP-2 改前 545 / 43 ms），现在是 5.4–5.9 倍，所以卡在 10 倍——
既不会因为机器抖动天天红，也能把"冷 import 整段回到发送路径"那一档打红。

**但计时闸门只挡数量级，别指望它挡 100 ms 级的回归**：变异检验（报告 §4.3，7 条，
副本树里做的，工作树零写入）里有 2 条变异**没被本文件的计时闸门咬住**——构造期搬回三笔
import（228 → 312–365 ms，仍 < 700）、预热清单被清空（比值 6.6–7.3，仍 < 10）。
这两档由 `tests/test_assistant_startup2.py` 的**结构断言**咬住（同一批变异实测把它打红）。
**结构断言与计时闸门必须一起留着**：删掉任一侧就留下盲区。

为什么计时类用例一律取自**中位数**：单次样本在负载下会翻倍（本机实测同一段代码在
高负载时刻能到 3 倍），中位数是这类闸门唯一稳定的口径。
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: 打开助手时**不该**出现在模块面的重模块（子进程探针，不受本进程模块缓存影响）。
#: 依据：`docs/PR-REPORT-STARTUP-IMPORT-2026-10-30.md` §3 的深度 1 明细——
#: `pet.chat.service`（→ providers → agent_tools → docx/exec）与
#: `pet.chat.exec_runtime`（→ `pet.agent_exec.*`）是打开路径上最贵的两段。
ENGINE_MODULES = (
    "pet.chat.agent_tools",
    "pet.chat.service",
    "pet.chat.providers",
    "pet.chat.exec_runtime",
    "pet.agent_exec.coordinator",
)


def _run(script: str, *, timeout: float = 300.0, qpa: str = "offscreen") -> dict:
    """在**全新解释器**里跑一段脚本，返回它最后一行 `JSON{...}` 的载荷。

    为什么要子进程：`pet.*` 一旦在本进程 import 过，模块缓存会把"打开时有没有拉起它"
    这件事永久抹掉；计时也必须从冷解释器起步才有意义。
    """
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = qpa
    env.pop("PYTHONPROFILEIMPORTTIME", None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env, timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "子进程探针失败（退出码 %s）\n--- stdout ---\n%s\n--- stderr ---\n%s"
            % (proc.returncode, proc.stdout[-3000:], proc.stderr[-6000:])
        )
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("JSON"):
            return json.loads(line[4:])
    raise AssertionError("子进程探针没有输出 JSON：\n" + proc.stdout[-3000:])


#: 与 `tests/test_assistant_startup2.py` 同构的假 service（不联网、不建线程）：
#: 本文件量的都是**助手自己的**开销，不该把真 provider / 真 keyring 算进来。
_FAKE = r'''
import json, os, sys, time
sys.path.insert(0, os.getcwd())
from PySide6.QtCore import QObject, Signal

class FakeWorker(QObject):
    finished = Signal()
    def isRunning(self): return False
    def wait(self, _ms=0): return True

class FakeService(QObject):
    started = Signal(str); delta = Signal(str, str); finished = Signal(str, str)
    error = Signal(str, str); stopped = Signal(str); activity = Signal(str, str, str)
    def __init__(self, parent=None):
        super().__init__(parent)
        self.sent = []; self.worker = FakeWorker(); self._workers = [self.worker]
    def send(self, messages, config, request_id=None):
        self.sent.append((list(messages), config, request_id)); return request_id
    def stop(self): pass
    def detach(self): pass
    def has_running_workers(self): return False
    def shutdown(self): return True
'''

_ENV = _FAKE + r'''
from PySide6.QtWidgets import QApplication
import tempfile
from pet.config import Config
app = QApplication.instance() or QApplication([])
cfg = Config(base=tempfile.mkdtemp())
'''


# ============================================================ 守卫 1：模块面
def test_panel_import_does_not_reach_the_chat_engine():
    """`import pet.assistant.panel` 不许在模块顶层把对话引擎 / 执行器拉起来。

    依据：`docs/PR-REPORT-STARTUP-IMPORT-2026-10-30.md` §3 与
    `docs/PR-REPORT-STARTUP-2-2026-10-30.md`（改前 `pet.chat.service` 累计 163.9 ms、
    `exec_runtime` 78.1 ms）。这两条链一旦回到顶层，打开助手就等于把整个引擎读进内存，
    而且是在 GUI 线程上读——用户看到的就是"桌宠不动了"。

    判据是**模块面**不是毫秒：机器快慢不影响这个事实，所以它永远不会抖。
    """
    payload = _run(r'''
import json, os, sys
sys.path.insert(0, os.getcwd())
import pet.assistant.panel  # noqa: F401
print("JSON" + json.dumps({"loaded": sorted(sys.modules)}))
''')
    loaded = set(payload["loaded"])
    offenders = [name for name in ENGINE_MODULES if name in loaded]
    assert not offenders, (
        "import pet.assistant.panel 在模块顶层拉起了重模块：%s\n"
        "（各自耗时见 STARTUP-IMPORT 报告 §3；它们必须推迟到首帧之后的预热或首次使用）"
        % ", ".join(offenders)
    )


# ============================================================ 守卫 2：构造
_CONSTRUCT = _ENV + r'''
import pet.assistant.panel as panelext
t0 = time.perf_counter()
panel = panelext.AssistantPanel(cfg, service=FakeService())
print("JSON" + json.dumps({"construct_ms": (time.perf_counter() - t0) * 1000.0}))
'''

#: 构造 AssistantPanel 的中位数上限（ms）。
#:
#: 依据与余量：`docs/PR-REPORT-STARTUP-2-2026-10-30.md` §4.1 配对中位 **155.0 ms**
#: （改前 180.3）、§4.2 冷口径 **341.8 ms**；本机今天在高负载下 3 次实测
#: 233.1 / 210.9 / 228.2，**中位 228.2**。取 700 ms = 本机中位的 3.1×、报告值的 4.5×。
#:
#: **这是一条数量级闸门，不是精确闸门**——这一点用变异检验量过（报告 §4.3 的 M2）：
#: 把"设置页 import + 执行器 import + `refresh_status()`"搬回 `__init__` 之后，构造只从
#: 228 涨到 **312–365 ms**（同级模块被别的路径备好了，那三笔并不相加），**700 不会红**。
#: 精确那一侧由 `tests/test_assistant_startup2.py::test_first_construct_does_not_import_settings_page_or_exec_runtime`
#: settings_page_or_exec_runtime` 的结构断言守（同一条变异实测把它打红）。
#: 所以这里宽一点是**故意的**：它挡的是"构造期去做一次几百毫秒的傻事"
#: （冷缓存已经 341.8 ms、真机上再叠一次网络/keyring 就会破 700），不假装能挡 100 ms 级的回归。
CONSTRUCT_BUDGET_MS = 700.0


def test_opening_the_assistant_stays_under_the_construct_budget():
    """打开助手（构造 `AssistantPanel`）中位数 ≤ 700 ms（数量级闸门）。

    改前改后是同一把尺子：3 个**全新解释器**各构造一次，取中位数（单次样本在负载下能到
    1.5 倍，中位数才是稳定口径）。**精确**那一档回归（构造期搬回几笔 import）本闸门不负责，
    由 `tests/test_assistant_startup2.py` 的结构断言负责——报告 §4.3 有两条红证据。
    """
    samples = []
    for _ in range(3):
        samples.append(_run(_CONSTRUCT)["construct_ms"])
    median = statistics.median(samples)
    assert median <= CONSTRUCT_BUDGET_MS, (
        "构造 AssistantPanel 中位 %.1f ms（3 次：%s，预算 %.0f ms）。"
        "先查有没有把引擎/设置页/执行器搬回构造期——各自成本见 STARTUP-2 报告 §4.3。"
        % (median, [round(v, 1) for v in samples], CONSTRUCT_BUDGET_MS)
    )


# ============================================================ 守卫 3：首发送
_FIRST_SEND = _ENV + r'''
import pet.assistant.panel as panelext
panel = panelext.AssistantPanel(cfg, service=FakeService())
svc = panel.service
panel.show()
deadline = time.time() + 60.0
while time.time() < deadline and not panel.heavy_ready():
    app.processEvents()
    time.sleep(0.002)
panel.set_input_text("第一句")
t0 = time.perf_counter()
panel.send_message()
first = (time.perf_counter() - t0) * 1000.0
for _ in range(10):
    app.processEvents()
svc.finished.emit(svc.sent[-1][2], "好的")
for _ in range(10):
    app.processEvents()
steady = []
for _ in range(5):
    panel.set_input_text("后面的一句")
    t0 = time.perf_counter()
    panel.send_message()
    steady.append((time.perf_counter() - t0) * 1000.0)
    for _ in range(10):
        app.processEvents()
    svc.finished.emit(svc.sent[-1][2], "好")
    for _ in range(10):
        app.processEvents()
print("JSON" + json.dumps({"first_ms": first, "steady_ms": steady,
                           "ready": panel.heavy_ready(), "sent": len(svc.sent)}))
'''

#: 预热就绪后「首次发送 ÷ 稳态」的倍数上限。
#:
#: 依据与余量：`docs/PR-REPORT-STARTUP-2-2026-10-30.md` §4.1 配对读数 218.6 / 40.8 ms
#: ⇒ **5.4 倍**；本机今天 3 次实测 5.94 / 5.74 / 5.52 ⇒ **中位 5.74 倍**。
#: 改前（重模块还在发送路径上冷 import）是 545 / 43 ms ⇒ **12.7 倍**。
#: 卡 10 倍的理由：离现在 1.74×，离"改回去"1.27×——它是一条真的绊线，不是装饰。
#: **不写魔法毫秒**：稳态本身在这台机器上就在 40–70 ms 之间摆，绝对值只留作 §兜底。
#:
#: **已知盲区（变异检验量过，报告 §4.3 的 M3）**：把 `heavy_imports.WARM_TARGETS` 清空
#: （预热不再备好首发送要的模块）比值只涨到 **6.6–7.3**，**这条不会红**——因为首帧之后的
#: `_on_heavy_ready` 已经把大部分模块备好了，预热清单的边际价值在探针形态下很小。
#: 那一档由 `tests/test_assistant_startup2.py::test_warmup_preimports_everything_the_first_send_needs`
#: 的结构断言守（同一条变异实测把它打红）。这条闸门负责的是"冷 import 整段回到发送路径"
#: （改前那 12.7 倍）。
FIRST_SEND_RATIO_BUDGET = 10.0
#: 绝对上限只作兜底（防止稳态也一起烂掉时比值看不出问题）：900 ms。
#: 依据：STARTUP-2 的 `test_first_send_message_after_warmup_is_fast` 用 150 ms 卡正常态，
#: 这里放宽到 900 是为了在 CI 抖动下只红在真回归上（实测首发送 281–304 ms）。
FIRST_SEND_ABSOLUTE_BUDGET_MS = 900.0


def test_first_send_after_warmup_is_a_small_multiple_of_the_steady_state():
    """预热就绪后，首次发送 ≤ 稳态 × 10（且绝对值 ≤ 900 ms）。

    为什么用倍数而不是绝对毫秒：`send_message` 的稳态成本本身随机器摆在 40–70 ms，
    写死绝对值的闸门要么放过回归、要么天天红。倍数问的是"还有没有一次性开销"。
    """
    ratios = []
    firsts = []
    for _ in range(3):
        payload = _run(_FIRST_SEND)
        assert payload["ready"] is True, "预热就绪没跑到：%r" % (payload,)
        assert payload["sent"] == 6, "两轮没有都派发出去：%r" % (payload,)
        steady = statistics.median(payload["steady_ms"])
        ratios.append(payload["first_ms"] / steady)
        firsts.append(payload["first_ms"])
    median_ratio = statistics.median(ratios)
    assert median_ratio <= FIRST_SEND_RATIO_BUDGET, (
        "首次发送是稳态的 %.2f 倍（3 次：%s，预算 %.1f）。首次 %s ms。"
        "先查预热是否覆盖了发送路径要用的模块（heavy_imports.WARM_TARGETS）。"
        % (median_ratio, [round(v, 2) for v in ratios], FIRST_SEND_RATIO_BUDGET,
           [round(v, 1) for v in firsts])
    )
    assert statistics.median(firsts) <= FIRST_SEND_ABSOLUTE_BUDGET_MS, (
        "首次发送中位 %.1f ms 超过 %.0f ms 兜底上限（稳态也一起烂了？）"
        % (statistics.median(firsts), FIRST_SEND_ABSOLUTE_BUDGET_MS)
    )


# ============================================================ 守卫 4：记录页渲染
#: 任务记录页单次 `refresh()` 的 p95 上限（ms）。
#:
#: 依据与余量：`docs/PR-REPORT-ASSISTANT-UI-A5-TAIL-2026-10-30.md` 三档 p95
#: **2.93–3.44 ms**；`docs/PR-REPORT-ASSISTANT-UI-A5-TAIL2-2026-10-31.md`
#: `tasklog_render` 1.49 / 1.62 / 1.63 ms；本机今天 n=20 实测 median 1.41 / p95 3.24。
#: 取 12 ms：本机 p95 的 3.7×，仍是项目自定的 30 ms 渲染预算的 0.4 倍。
#: 改前（每次重建 30 行 × 6 控件）是 **61.7–63.0 ms** ⇒ 这条闸门当初就会红。
TASKLOG_RENDER_P95_BUDGET_MS = 12.0
#: 一次渲染的形状：与 A5 验收同口径（30 条任务 / 60 步），n=20 一批，3 批取中位。
TASKLOG_RENDER_SAMPLES = 20
TASKLOG_TASK_COUNT = 30


def _tasklog_samples(app, page, now, rounds: int = 3) -> list[list[float]]:
    out = []
    for _ in range(rounds):
        batch = []
        for _ in range(TASKLOG_RENDER_SAMPLES):
            start = time.perf_counter()
            page.refresh(now=now)
            app.processEvents()
            batch.append((time.perf_counter() - start) * 1000.0)
        out.append(batch)
    return out


def test_task_log_render_p95_stays_under_budget(tmp_path):
    """任务记录页单次渲染 p95 ≤ 12 ms（3 批 × 20 次，取三批 p95 的中位）。

    形状与 A5 验收完全一致（`a5-perf.py` 的口径）：30 条任务、一页 60 步、页面已建好、
    只量 `refresh()` 本身。复用的是行/组头池——把池子拿掉（每次重建 30 行 × 6 控件）
    就是 61.7–63.0 ms，回归会被这条当场挡住。
    """
    from PySide6.QtCore import QCoreApplication, QEvent

    from tests.test_assistant_panel import _panel, app as qapp

    def pump(times: int = 3) -> None:
        for _ in range(times):
            qapp.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    from pet.assistant import task_log as task_log_mod
    from pet.chat.agent_timeline import TimelineDay, TimelineTask, TimelineTool

    now = datetime.now().astimezone()

    def _task(index: int) -> TimelineTask:
        return TimelineTask(
            kind="turn",
            started=now - timedelta(minutes=5 * index),
            title="整理第 %d 个文件夹里的截图" % index,
            tools=(
                TimelineTool(name="fs_list", ok=True, duration_ms=8.0 + index,
                             duration_provided=True),
                TimelineTool(name="fs_write", ok=True, duration_ms=3.0,
                             duration_provided=True),
            ),
            total_ms=11.0 + index,
            total_provided=True,
        )

    tasks = tuple(_task(index) for index in range(TASKLOG_TASK_COUNT))
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *args, **kwargs: TimelineDay(day=now.date(),
                                                                tasks=tasks)
    panel = None
    try:
        panel, _service, _cfg = _panel(tmp_path)
        panel.resize(940, 680)
        panel.show()
        pump()
        panel.open_task_log()
        pump(1)
        page = panel.task_log_drawer
        for _ in range(3):          # 池子的首次创建是固定成本，与"单次渲染"无关
            page.refresh(now=now)
            qapp.processEvents()
        batches = _tasklog_samples(qapp, page, now)
    finally:
        task_log_mod.load_day = original
        if panel is not None:
            panel.close()
            panel.deleteLater()
            pump()

    def _p95(values: list[float]) -> float:
        ordered = sorted(values)
        index = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
        return ordered[index]

    p95s = [_p95(batch) for batch in batches]
    median_p95 = statistics.median(p95s)
    assert median_p95 <= TASKLOG_RENDER_P95_BUDGET_MS, (
        "任务记录页 refresh p95 %.3f ms（三批：%s，预算 %.0f ms）。"
        "先查行/组头是否又变成每次重建（A5-TAIL 报告 §2 的归因表）。"
        % (median_p95, [round(v, 3) for v in p95s], TASKLOG_RENDER_P95_BUDGET_MS)
    )


# ============================================================ 守卫 5：记忆注入
#: 一次对话的记忆注入总量上限（字符）。**字面量**，不是从常量推的：
#: 依据 `docs/PR-REPORT-MEMORY-TIERS-2026-10-30.md` 的三段预算表
#: （热层 600 + 近期纪要 300 + 温层命中 600）。常量被抬高时这条会先红，
#: 逼着改的人把"为什么放宽注入预算"写进报告。
MEMORY_INJECT_TOTAL_CHARS = 1500


def _memory_entry(text: str, *, layer: str, hits: int, entry_id: str) -> dict:
    stamp = datetime.now().astimezone().isoformat()
    return {
        "id": entry_id,
        "text": text,
        "source": "auto",
        "layer": layer,
        "keywords": [],
        "created_at": stamp,
        "updated_at": stamp,
        "hits": hits,
    }


def _seed_memory(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "entries": entries}, ensure_ascii=False),
                    encoding="utf-8")


def test_memory_injection_total_is_capped_at_1500_chars(tmp_path):
    """一次对话的记忆注入 ≤ 1500 字，且这个上限**就是**三段之和。

    两件事一起钉：① `INJECT_TOTAL_CHAR_LIMIT` 等于字面量 1500（有人放宽预算会红）；
    ② 端到端跑一遍真读盘点 `memory_payload` + `recall`，总长不超过它。
    依据 `docs/PR-REPORT-MEMORY-TIERS-2026-10-30.md`。
    """
    from pet.chat import memory_tiers as tiers
    from pet.chat.memory import ChatMemory, memory_payload
    from pet.chat.memory_recall import recall

    assert tiers.INJECT_TOTAL_CHAR_LIMIT == MEMORY_INJECT_TOTAL_CHARS, (
        "注入总量上限从 %d 变成了 %d。放宽注入预算必须带理由进报告。"
        % (MEMORY_INJECT_TOTAL_CHARS, tiers.INJECT_TOTAL_CHAR_LIMIT))
    assert tiers.INJECT_TOTAL_CHAR_LIMIT == (
        tiers.HOT_CHAR_LIMIT + tiers.DIGEST_WARM_CHAR_LIMIT + tiers.WARM_CHAR_LIMIT)

    memory = ChatMemory(tmp_path / "memory.json")
    entries = [
        _memory_entry("我" + "很在意这件事" * 8 + "第%d条" % index, layer="user",
                      hits=900 - index, entry_id="u%d" % index)
        for index in range(40)
    ] + [
        _memory_entry("去医院复查的安排" + "细节" * 20, layer="fact",
                      hits=index, entry_id="f%d" % index)
        for index in range(960)
    ]
    _seed_memory(memory.path, entries)
    payload = memory_payload(memory, True)
    recalled = recall(payload.entries, "去医院复查带着安排")
    total = len(payload.text) + len(recalled.text)
    assert total <= MEMORY_INJECT_TOTAL_CHARS, (
        "一次对话注入 %d 字（上限 %d）：热层 %d + 命中 %d"
        % (total, MEMORY_INJECT_TOTAL_CHARS, len(payload.text), len(recalled.text))
    )


def test_memory_injection_length_does_not_grow_from_10_to_1000_entries(tmp_path):
    """10 条库与 1000 条库的注入段**等长**（预算不随历史增长）。

    依据：`docs/PR-REPORT-MEMORY-TIERS-2026-10-30.md`（三层预算按权重/时间排序后截断，
    不是"有多少塞多少"）。这条挡的是"改成按库大小拼所有命中"那一类回归——
    它不会让任何单条用例变红，只会让用户的每次对话悄悄变贵。
    """
    from pet.chat.memory import ChatMemory, memory_payload

    def _build(count: int, base: Path) -> int:
        memory = ChatMemory(base / "memory.json")
        entries = [
            _memory_entry("我习惯把第%d件事记在便签上" % index, layer="user",
                          hits=30 - index, entry_id="u%d" % index)
            for index in range(min(count, 10))
        ]
        entries += [
            _memory_entry("去医院复查要带病历与上次的化验单（第%d条）" % index,
                          layer="fact", hits=index, entry_id="f%d" % index)
            for index in range(max(0, count - 10))
        ]
        _seed_memory(memory.path, entries)
        return len(memory_payload(memory, True).text)

    small = _build(10, tmp_path / "small")
    large = _build(1000, tmp_path / "large")
    assert large == small, (
        "注入段随库增长：10 条库 %d 字、1000 条库 %d 字（应当等长）。"
        % (small, large)
    )
    assert large <= MEMORY_INJECT_TOTAL_CHARS


# ============================================================ 守卫 6：斜杠解析
#: `parse_input` 单次调用的耗时上限（µs）。
#:
#: 依据与余量：`docs/PR-REPORT-SLASH-COMMANDS-2026-10-31.md` §2.1 实测 2.024（`/new`）、
#: 3.336（`/model gpt-5-mini` 带引号切分）、1.293（正文含斜杠）、1.675（未知）、
#: 1.244（空）；本机今天复测 2.04 / 3.30 / 1.33 / 1.62 / 1.13 µs。取 **100 µs**：
#: 最慢那一条的 30 倍。它挡的是"给解析加一次磁盘读 / 一次正则编译 / 一次注册表重建"
#: 这类改动（那会把它推到百微秒–毫秒级），不会因为 CPU 抖动红。
SLASH_PARSE_BUDGET_US = 100.0


def test_slash_parse_one_call_stays_microseconds():
    """`commands.parse_input` 单次 ≤ 100 µs（5 种输入里最慢的那条）。

    解析器在每次回车（命令）与每次 `textChanged` 的判定上都会被调用，
    所以它必须是纯内存的微秒级函数。5 种输入各跑 5000 次取均值，`timeit` 的口径。
    """
    from pet.assistant import commands

    cases = {
        "/new": "/new",
        "/model gpt-5-mini": "/model gpt-5-mini",
        "正文含斜杠": "帮我看看 D:/proj/a/b 这个文件",
        "未知命令": "/zzz",
        "空输入": "",
    }
    measured = {}
    for label, text in cases.items():
        iterations = 5000
        total = time.perf_counter()
        for _ in range(iterations):
            commands.parse_input(text)
        measured[label] = (time.perf_counter() - total) / iterations * 1e6
    slowest_label = max(measured, key=measured.get)
    slowest = measured[slowest_label]
    assert slowest <= SLASH_PARSE_BUDGET_US, (
        "parse_input(%r) 单次 %.2f µs（预算 %.0f µs）。全部：%s"
        % (slowest_label, slowest, SLASH_PARSE_BUDGET_US,
           {k: round(v, 2) for k, v in measured.items()})
    )
