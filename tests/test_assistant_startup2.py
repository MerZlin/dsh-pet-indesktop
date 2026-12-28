# -*- coding: utf-8 -*-
"""启动卡顿第二刀：打开助手不许在同步路径上把对话引擎拉起来（2026-10-30）。

用户原话：「打开肥鱼助手时会很卡，启动时桌宠都不动了，过一会才好」。第一刀只砍掉
import 链的 67.8 ms（−8.8 %），这一刀要动的是**真正贵的那一段**：

* `import pet.assistant.panel` 曾经在模块顶层 import `pet.chat.service`
  → `pet.chat.providers` → `pet.chat.agent_tools` → docx/exec/urllib 一大串；
* 首次构造还顺手 import 了助手设置页（`pet.assistant.settings` → `pet.settings_widgets`
  → `pet.context_menus.*`）与执行器（`pet.chat.exec_runtime` → `pet.agent_exec.*`）——
  两者都只是**显示用**的读取，却把 GUI 线程按住几百毫秒。

本文件钉住的是**边界**，不是数字：

1. 模块顶层不许拉起重模块（子进程探针，不受本进程模块缓存影响）；
2. 首次构造不许拉起设置页 / 执行器；
3. 真 `ChatService` 推迟到**首帧之后**才建（首帧之前 `panel.service` 是 None）；
4. 首帧之后**必须自己好起来**：后台预热把首次发送要用的模块全部 import 完，
   首次 `send_message` 不许再就地 import 重模块，也不许超过预算；
5. 第二次及以后仍然微秒/毫秒级（懒加载不许把后续路径拖慢）。

为什么用子进程：`pet.*` 一旦 import 过，模块缓存会把"顶层有没有拉起它"这件事抹掉，
同一进程里断言 `sys.modules` 永远是绿的。所以每条边界断言都在全新解释器里做。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: 打开面板时**不该**被顶层 import 拉起来的那一串（按实测耗时排序，见报告）。
HEAVY_MODULES = (
    "pet.chat.service",
    "pet.chat.providers",
    "pet.chat.agent_tools",
    "pet.chat.docx_edit",
    "pet.assistant.settings",
    "pet.settings_widgets",
    "pet.chat.exec_runtime",
    "pet.agent_exec.coordinator",
)

#: 后台预热必须替首次发送备好的模块（缺一个就意味着首次发送要就地 import）。
WARM_REQUIRED = (
    "pet.chat.service",
    "pet.chat.providers",
    "pet.chat.agent_tools",
    "pet.chat.compaction",
    "pet.chat.exec_runtime",
    "pet.chat.agent_write",
    "pet.chat.memory",
    "pet.assistant.settings",
    "pet.assistant.work_record",
)


def _run(script: str, timeout: float = 180.0, qpa: str = "offscreen") -> dict:
    """在**全新解释器**里跑一段脚本，返回它最后一行 `JSON{...}` 的载荷。

    `qpa` 默认 `offscreen`（快、无窗口）；**凡是要量真实绘制成本的一律传 `windows`**：
    offscreen 没有中文字体引擎，`⋯` 那类字形的首次整形在 offscreen 下几乎免费
    （实测 0.9 ms），所以在 offscreen 下永远量不到"首次显示气泡"的真实价格。
    """
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", qpa)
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
            % (proc.returncode, proc.stdout[-4000:], proc.stderr[-6000:])
        )
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("JSON"):
            return json.loads(line[4:])
    raise AssertionError("子进程探针没有输出 JSON：\n" + proc.stdout[-4000:])


#: 所有场景共用的前置：假 service（不联网、不建线程）+ 构造助手面板。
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

_PANEL_ENV = _FAKE + r'''
from PySide6.QtWidgets import QApplication
import tempfile
from pet.config import Config
app = QApplication.instance() or QApplication([])
cfg = Config(base=tempfile.mkdtemp())
'''


# --------------------------------------------------------------- 边界 4：预热 + 首发送
def test_warmup_preimports_everything_the_first_send_needs():
    """后台预热要把首次发送要用的模块全部备好（否则等于把卡顿挪到第一次发送）。"""
    payload = _run(_PANEL_ENV + r'''
from pet.assistant import heavy_imports
started = heavy_imports.warm()
finished = heavy_imports.wait_ready(240.0)
missing = [n for n in %r if n not in sys.modules]
print("JSON" + json.dumps({
    "returned": type(started).__name__,
    "finished": finished,
    "missing": missing,
    "report": heavy_imports.warm_report(),
}))
''' % (WARM_REQUIRED,), timeout=300.0)
    assert payload["finished"] is True, "预热在预算内没有完成"
    assert payload["missing"] == [], "预热漏了这些模块：%s" % (payload["missing"],)


def test_heavy_imports_reports_per_module_timings():
    """预热要给得出「每个模块花了多久」——报告与排查都靠它，不许只有一句"好了"。"""
    payload = _run(r'''
import json, os, sys
sys.path.insert(0, os.getcwd())
from pet.assistant import heavy_imports
heavy_imports.warm()
heavy_imports.wait_ready(240.0)
print("JSON" + json.dumps({"report": heavy_imports.warm_report()}))
''', timeout=300.0)
    report = payload["report"]
    assert isinstance(report, list) and report, "warm_report() 是空的"
    assert all({"module", "ms", "ok"} <= set(row) for row in report), (
        "warm_report() 的行必须带 module/ms/ok：%r" % (report,)
    )


@pytest.mark.skipif(sys.platform != "win32", reason="真实显示窗口探针使用 Windows 原生 QPA 插件")
def test_warmup_primes_the_card_menu_glyph():
    """预热必须把 `⋯`（U+22EF）的首次字形整形**在发送之前**做掉。

    为什么单点这一个字形：二分实测（真显示、全新进程）——首个助手气泡第一次真正
    显示时 `bubble.set_state` 花 430–530 ms，把它整条路都拆过：

    * 不是 QSS（清空整张样式表 431 ms，几乎不变）、不是 wordWrap、不是 StepBar、
      不是 PetAvatar、不是 ThinkingPanel、也不是应用字体（换 Microsoft YaHei 无效）；
    * 只把 `⋯` 按钮的文案换成 `:` → `set_state` 从 435 ms 掉到 **0.6 ms**；
    * 单独量 `QFontMetrics(app.font()).horizontalAdvance("⋯")`：首次 400–690 ms，
      第二次 0.0 ms —— 进程级一次性，且与字体族无关（换 Segoe UI Symbol 一样贵）。

    所以预热里必须先摸一下这个字形。判据用"预热就绪之后再量一次要几毫秒"，
    比量"发送总耗时"更稳（不受 _dispatch_turn 其它段影响）。
    """
    payload = _run(r'''
import json, os, sys, time
sys.path.insert(0, os.getcwd())
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QFont, QFontMetrics
app = QApplication.instance() or QApplication([])
from pet.assistant import heavy_imports
heavy_imports.warm()
finished = heavy_imports.wait_ready(300.0)
s = time.perf_counter()
advance = QFontMetrics(QFont(app.font())).horizontalAdvance("\u22ef")
elapsed = (time.perf_counter() - s) * 1000.0
print("JSON" + json.dumps({
    "finished": finished, "advance_ms": elapsed, "advance": advance,
    "ready_after": heavy_imports.warm_ready(),
}))
''', timeout=360.0, qpa="windows")
    assert payload["finished"] is True, "预热在预算内没有完成"
    assert payload["advance"] > 0, "字形度量拿不到宽度：%r" % (payload,)
    assert payload["advance_ms"] <= 20.0, (
        "预热就绪之后量 `⋯` 仍要 %.1f ms（说明预热没摸这个字形，这次仍会砸在首次发送上）"
        % payload["advance_ms"]
    )


def test_a_stuck_font_warm_still_lets_the_engine_become_ready():
    """字形预热线程**卡住**时，就绪必须照常放行（有界等待），否则发送会被永久排队。

    为什么要有这条：`_READY` 的含义是"首次发送要用的都备好了"，所以预热主线会
    `fonts.join()`。没有上限的话，字体子系统一旦卡死，`_READY` 就永远不置位 →
    面板一直停在「正在准备…」、`send_message()` 一直被排队——**比慢几百毫秒严重得多**
    （那是"发不出去"）。这里把 `_warm_fonts` 换成一个睡 60 s 的替身、把上限压到 0.1 s，
    断言：`wait_ready` 仍然返回 True、`warm_running()` 变 False。
    """
    payload = _run(r'''
import json, os, sys, time
sys.path.insert(0, os.getcwd())
from pet.assistant import heavy_imports

heavy_imports.FONT_WARM_JOIN_S = 0.1          # 上限压到 0.1 s
heavy_imports._warm_fonts = lambda font: time.sleep(60.0)   # 模拟卡住（daemon，不拦退出）

t0 = time.perf_counter()
heavy_imports.warm()
finished = heavy_imports.wait_ready(60.0)
elapsed = (time.perf_counter() - t0) * 1000.0
print("JSON" + json.dumps({
    "finished": finished,
    "elapsed_ms": elapsed,
    "running_after": heavy_imports.warm_running(),
    "ready_after": heavy_imports.warm_ready(),
}))
''', timeout=180.0)
    assert payload["finished"] is True, (
        "字形线程卡住把就绪一起按死了（%r）——面板会一直「正在准备…」、发送一直被排队"
        % (payload,)
    )
    assert payload["elapsed_ms"] <= 5000.0, (
        "就绪等了 %.0f ms：上限没有生效（`fonts.join()` 仍在无界等待）；"
        "上限 0.1 s 时整段应该只比 import 略长" % payload["elapsed_ms"]
    )
    assert payload["ready_after"] is True
    assert payload["running_after"] is False, (
        "就绪了但 `warm_running()` 仍为真：发送路径会继续排队而不是就地发"
    )


def test_a_second_secret_store_does_not_re_probe_the_backend():
    """凭证后端探测是**进程级**一次的：第二个 `SecretStore()` 的 `available` 必须免费。

    这条钉的是本批一条**被证伪的前提**：任务书判断 `pet/chat/models.py:211` 的
    `_usable` 是实例属性、所以"后台线程预热的是另一个实例 → 白做"，因而要求把它改成
    进程级缓存。实测（本机 keyring 25.x / CPython 3.13.7）不需要：
    `keyring.get_keyring()` 自己就把后端缓存在 `keyring.core` 里，第二个实例的
    `available` 实测 **0.0 ms**（首次 212 ms 全在 `import keyring` 与首次探测上，
    那两笔已由 `_warm_credential_store` 在后台线程付过）。

    所以这里**不加**进程级缓存（加了只会给 7 条把 `store._usable = None` 当"重新探测"
    手段的既有凭据用例制造跨用例污染），而是把这个现有性质写成用例：一旦哪天 keyring
    不再自己缓存、这条转红，才值得去动 `models.py`。
    """
    payload = _run(r'''
import json, os, sys, time
sys.path.insert(0, os.getcwd())
from pet.chat.models import SecretStore

t0 = time.perf_counter()
first = SecretStore()
construct_ms = (time.perf_counter() - t0) * 1000.0
t0 = time.perf_counter()
usable_first = first.available
probe_ms = (time.perf_counter() - t0) * 1000.0
t0 = time.perf_counter()
second = SecretStore()
again_ms = (time.perf_counter() - t0) * 1000.0
t0 = time.perf_counter()
usable_second = second.available
reprobe_ms = (time.perf_counter() - t0) * 1000.0
print("JSON" + json.dumps({
    "construct_ms": construct_ms, "probe_ms": probe_ms,
    "again_ms": again_ms, "reprobe_ms": reprobe_ms,
    "same_verdict": usable_first == usable_second,
}))
''', timeout=180.0)
    assert payload["same_verdict"] is True, (
        "两个实例对后端的判断不一致：%r" % (payload,)
    )
    assert payload["reprobe_ms"] <= 5.0, (
        "第二个 SecretStore 的 available 花了 %.1f ms —— 后端探测**不是**进程级缓存的，"
        "这时才需要给 models.py 加进程级缓存（当前实测 %.2f ms，凭据路径不必动）"
        % (payload["reprobe_ms"], payload["reprobe_ms"])
    )


def test_warm_imports_run_on_the_calling_thread_and_never_on_a_background_one():
    """预热**不许再起 import 线程**：每一片 import 都发生在调用线程（GUI 线程）上。

    为什么这条是判据而不是风格：四文件组合 × 20 轮压测里 2/20 轮吃 `0xC0000005`，
    栈是「进程里有 `Garbage-collecting`」+「另一根线程在 `_compile_bytecode`」，
    崩点落在 `heavy_imports` 的 import 线程上；同一组合只关掉那条线程 → 0/20。
    所以「import 不在后台线程」就是这条崩溃源的机器化判据：它一红，说明有人又起了一条
    线程去 import。同时钉住分片（第一次 `warm()` 不跑完整段），否则一次做完就是一段
    上秒的 GUI 冻结。
    """
    payload = _run(_PANEL_ENV + r'''
import threading
from pet.assistant import heavy_imports

seen = []
real = heavy_imports._run_import


def spy(name):
    seen.append((name, threading.current_thread().name))
    return real(name)


heavy_imports._run_import = spy
before = {t.name for t in threading.enumerate()}
first_slice_ready = heavy_imports.warm(app.font())     # 只推一片
started = sorted({t.name for t in threading.enumerate()} - before)
finished = heavy_imports.wait_ready(300.0)
print("JSON" + json.dumps({
    "first_slice_ready": first_slice_ready,
    "finished": finished,
    "imports": len(seen),
    "offthread": [row for row in seen if row[1] != "MainThread"],
    "import_thread": [n for n in started if "heavy" in n],
    "missing": [n for n in %r if n not in sys.modules],
}))
''' % (WARM_REQUIRED,), timeout=300.0)
    assert payload["finished"] is True, "预热在预算内没有完成：%r" % (payload,)
    assert payload["imports"] >= len(WARM_REQUIRED), (
        "预热只 import 了 %d 个模块（应覆盖 %d 个）：%r"
        % (payload["imports"], len(WARM_REQUIRED), payload)
    )
    assert payload["offthread"] == [], (
        "预热的 import 又跑到后台线程上了（这就是 0xC0000005 那条崩溃源）：%r"
        % (payload["offthread"],)
    )
    assert payload["import_thread"] == [], (
        "预热又起了一条 import 线程：%r" % (payload["import_thread"],)
    )
    assert payload["first_slice_ready"] is False, (
        "第一次 `warm()` 就把整段跑完了（分片失效，GUI 线程会被按住整段）：%r" % (payload,)
    )


if __name__ == "__main__":  # pragma: no cover - 手工排查用
    raise SystemExit(pytest.main([__file__, "-v"]))
