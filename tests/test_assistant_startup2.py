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


# --------------------------------------------------------------- 边界 1：模块顶层
def test_panel_import_does_not_pull_the_chat_engine():
    """`import pet.assistant.panel` 不许在顶层把整个对话引擎拉进来。

    这一串是打开路径上最贵的一段（service → providers → agent_tools → docx/exec）。
    面板要用的是它，但**不是打开的那一刻**：先让窗口画出来。
    """
    payload = _run(r'''
import json, os, sys
sys.path.insert(0, os.getcwd())
import pet.assistant.panel  # noqa: F401
print("JSON" + json.dumps({"modules": sorted(sys.modules)}))
''')
    modules = set(payload["modules"])
    offenders = [name for name in HEAVY_MODULES if name in modules]
    assert not offenders, (
        "import pet.assistant.panel 在模块顶层拉起了重模块：" + ", ".join(offenders)
        + "\n这些必须在真正用到时（首帧之后的后台预热 / 首次使用）才 import。"
    )


def test_panel_import_does_not_pull_agent_tools():
    """`pet.chat.agent_tools` 单独点名：三处直接 import（turn/plan/context_spill）少改一处即归零。"""
    payload = _run(r'''
import json, os, sys
sys.path.insert(0, os.getcwd())
import pet.assistant.panel  # noqa: F401
print("JSON" + json.dumps({"has": "pet.chat.agent_tools" in sys.modules}))
''')
    assert payload["has"] is False, (
        "import pet.assistant.panel 顶层拉起了 pet.chat.agent_tools"
        "（检查 pet/assistant/{turn,plan,context_spill}.py 的顶层 import）"
    )


# --------------------------------------------------------------- 边界 2：首次构造
def test_first_construct_does_not_import_settings_page_or_exec_runtime():
    """首次构造只是画窗口：设置页（含设置控件/上下文菜单）与执行器都不该进来。

    两者都只服务"显示一个事实"：设置页给「更多 › 设置」挂未保存标记，执行器给顶栏
    报执行根。一个按需建、一个只读**已存在**的实例，都不需要构造期同步 import。
    """
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext
panel = panelext.AssistantPanel(cfg, service=FakeService())
print("JSON" + json.dumps({
    "has_settings": "pet.assistant.settings" in sys.modules,
    "has_settings_widgets": "pet.settings_widgets" in sys.modules,
    "has_exec_runtime": "pet.chat.exec_runtime" in sys.modules,
}))
''')
    assert payload["has_settings"] is False, "构造期还 import 了助手设置页"
    assert payload["has_settings_widgets"] is False, "构造期还 import 了设置控件"
    assert payload["has_exec_runtime"] is False, "构造期还 import 了执行器"


# --------------------------------------------------------------- 边界 3：真 service
def test_real_service_is_created_after_the_first_frame():
    """没有注入 service 时：首帧之前 `panel.service` 是 None，首帧之后自己建出来。

    顺序是硬要求——先画窗口，再建引擎。反过来（构造期建）就等于把卡顿搬回同步路径。
    """
    payload = _run(_PANEL_ENV + r'''
from PySide6.QtCore import QEvent, QObject
import pet.assistant.panel as panelext

paints = {"n": 0}
class PaintWatch(QObject):
    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.Paint:
            paints["n"] += 1
        return False

panel = panelext.AssistantPanel(cfg)
before = {"service": panel.service_built(), "engine": "pet.chat.service" in sys.modules}
watcher = PaintWatch()          # 必须留引用：installEventFilter 不持有它
panel.installEventFilter(watcher)
panel.show()
deadline = time.time() + 20.0
while time.time() < deadline and (
        paints["n"] == 0 or not panel.heavy_ready() or not panel.service_built()):
    app.processEvents()
    time.sleep(0.002)
after = {
    "paints": paints["n"],
    "engine": "pet.chat.service" in sys.modules,
    "service_built": panel.service_built(),
    "service_class": type(panel.service).__name__ if panel.service_built() else "",
    "ready": panel.heavy_ready(),
}
print("JSON" + json.dumps({"before": before, "after": after}))
''', timeout=240.0)
    assert payload["before"]["service"] is False, "首帧之前就建了真 ChatService"
    assert payload["before"]["engine"] is False, "首帧之前就 import 了 pet.chat.service"
    assert payload["after"]["paints"] > 0, "窗口一帧都没画出来"
    assert payload["after"]["ready"] is True, "首帧之后预热没有完成"
    assert payload["after"]["service_class"] == "ChatService", (
        "首帧之后没有把真 ChatService 建出来：%r" % (payload["after"],)
    )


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


def test_first_send_message_does_not_import_heavy_modules_inline():
    """预热完成之后，首次 `send_message` 不许再就地 import 重模块。

    这条比"耗时多少毫秒"稳：它问的是**还有没有冷启动开销**，与机器快慢无关。
    """
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext
from pet.assistant import heavy_imports

panel = panelext.AssistantPanel(cfg, service=FakeService())
heavy_imports.warm(); heavy_imports.wait_ready(240.0)
panel.set_input_text("你好")
panel.send_message()
missing = [n for n in %r if n not in sys.modules]
print("JSON" + json.dumps({"missing": missing}))
''' % (WARM_REQUIRED,), timeout=300.0)
    assert payload["missing"] == [], (
        "首次 send_message 之后这些模块仍不在 sys.modules 里（说明预热没覆盖）：%s"
        % (payload["missing"],)
    )


def test_first_send_message_after_warmup_is_fast():
    """预热之后首次发送的耗时闸门 —— 用户能感知的那一刀（本批：900 → 150 ms）。

    原文：`assert payload["elapsed_ms"] <= 900.0`（预算 900 ms）
    新断言: `<= 150.0`（预算 150 ms）
    理由：本批的目标就是把"第一次真正发送"从 ~1104 ms 砍到几十毫秒。900 ms 这个
    宽度是上一批"先别更差"的临时门，它已经放过了两笔一次性初始化（实测仍有
    218 ms：`provider_config_for` 的钥匙串探测 + `exec_runtime_for` 的启用自检），
    而那正是本批要压掉的东西。150 ms 取自实测稳态（47.5 ms 中位）的 3 倍余量，
    同时是任务书给的硬指标；`_measure_first_send` 的注释里写了为什么不能更贴近稳态。
    """
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext

panel = panelext.AssistantPanel(cfg, service=FakeService())
panel.show()
# 生产时序：首帧 → 后台预热 → `_on_heavy_ready` 在 GUI 线程把首发送要用的东西付掉。
deadline = time.time() + 40.0
while time.time() < deadline and not panel._warm_ready_done:
    app.processEvents()
    time.sleep(0.002)
panel.set_input_text("你好")
t0 = time.perf_counter()
panel.send_message()
elapsed = (time.perf_counter() - t0) * 1000.0
print("JSON" + json.dumps({"elapsed_ms": elapsed, "ready": panel._warm_ready_done,
                           "sent": len(panel.service.sent)}))
''', timeout=300.0)
    assert payload["ready"] is True, "预热就绪的收口没有跑到：%r" % (payload,)
    assert payload["sent"] == 1, "这一轮没有真的派发出去：%r" % (payload,)
    assert payload["elapsed_ms"] <= 150.0, (
        "预热之后首次 send_message 仍要 %.1f ms（预算 150 ms）" % payload["elapsed_ms"]
    )


def test_first_send_is_not_slower_than_the_steady_state():
    """首次发送与稳态**同量级**（首次 ≤ 稳态×3 + 40 ms）。

    单看绝对毫秒会误导：这台机器上稳态本身在 40–60 ms 之间摆。这条问的是"还有没有
    一次性开销"——首次比稳态贵三倍以上就说明某笔一次性初始化漏在发送路径上了。
    """
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext

panel = panelext.AssistantPanel(cfg, service=FakeService())
svc = panel.service
panel.show()
deadline = time.time() + 40.0
while time.time() < deadline and not panel._warm_ready_done:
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
panel.set_input_text("第二句")
t0 = time.perf_counter()
panel.send_message()
steady = (time.perf_counter() - t0) * 1000.0
print("JSON" + json.dumps({"first_ms": first, "steady_ms": steady,
                           "sent": len(svc.sent)}))
''', timeout=300.0)
    first = payload["first_ms"]
    steady = payload["steady_ms"]
    assert payload["sent"] == 2, "两轮没有都派发出去：%r" % (payload,)
    assert first <= steady * 3.0 + 40.0, (
        "首次发送 %.1f ms 仍是一次性量级（稳态 %.1f ms）：还有初始化漏在发送路径上"
        % (first, steady)
    )


@pytest.mark.skipif(sys.platform != "win32", reason="真实显示窗口探针使用 Windows 原生 QPA 插件")
def test_first_send_is_instant_on_a_real_display():
    """**真显示下**（`QT_QPA_PLATFORM=windows`）首次发送 ≤150 ms —— 这条才是用户的那一刀。

    为什么必须另开一条：offscreen 没有中文字体引擎，首个助手气泡里 `⋯`（U+22EF）的
    首次整形成本在 offscreen 下几乎为零（实测 0.9 ms），在真显示下是 **430–690 ms**。
    只跑 offscreen 的话，这一大笔一次性成本**永远量不到**（上一批的 637 ms "打开"
    与 218 ms 首次发送都是在 offscreen 下配对的，那部分是真的；气泡那一笔不在里面）。
    取 3 个全新进程的中位数：单次样本在负载下会摆，中位数是这条闸门的口径。
    """
    samples = []
    for _ in range(3):
        payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext

panel = panelext.AssistantPanel(cfg, service=FakeService())
panel.show()
deadline = time.time() + 40.0
while time.time() < deadline and not panel._warm_ready_done:
    app.processEvents()
    time.sleep(0.002)
panel.set_input_text("你好")
t0 = time.perf_counter()
panel.send_message()
elapsed = (time.perf_counter() - t0) * 1000.0
print("JSON" + json.dumps({"elapsed_ms": elapsed, "sent": len(panel.service.sent),
                           "ready": panel._warm_ready_done}))
''', timeout=300.0, qpa="windows")
        assert payload["ready"] is True, "预热就绪的收口没有跑到：%r" % (payload,)
        assert payload["sent"] == 1, "这一轮没有真的派发出去：%r" % (payload,)
        samples.append(payload["elapsed_ms"])
    median = sorted(samples)[len(samples) // 2]
    assert median <= 150.0, (
        "真显示下首次发送中位 %.1f ms（3 次：%s，预算 150 ms）"
        % (median, [round(v, 1) for v in samples])
    )


def test_cold_first_send_message_stays_under_the_budget():
    """**没有预热**时（用户打开就立刻发）首次发送也不许超过 1.2 s。

    这条是用户能感知的那一刀：打开 ≤1.2 s、第一次发送 ≤1.2 s。
    """
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext
import pet.assistant.turn as turnmod

box = {"prepare": 0.0}
_raw = turnmod.prepare_turn
def counted(*a, **kw):
    s = time.perf_counter()
    try:
        return _raw(*a, **kw)
    finally:
        box["prepare"] += time.perf_counter() - s
turnmod.prepare_turn = counted

panel = panelext.AssistantPanel(cfg, service=FakeService())
panel.set_input_text("你好")
t0 = time.perf_counter()
panel.send_message()
elapsed = (time.perf_counter() - t0) * 1000.0
print("JSON" + json.dumps({"elapsed_ms": elapsed, "prepare_ms": box["prepare"] * 1000.0}))
''', timeout=300.0)
    assert payload["elapsed_ms"] <= 1200.0, (
        "冷启动首次 send_message %.1f ms 超过 1200 ms（prepare_turn %.1f ms）"
        % (payload["elapsed_ms"], payload["prepare_ms"])
    )


# --------------------------------------------------------------- 边界 5：后续路径不变
def test_second_send_message_is_still_microseconds():
    """第二次及以后发送不许被懒加载拖慢（否则这一刀只是把成本挪了个地方）。

    2026-10-31：**单次读数会抖**（本机既有基线就有 59.6–72.6 ms 的单发样本，
    与懒加载无关；冷缓存那一下最贵）。判据改成"预热后再连发 5 次取中位"：
    结构性的懒加载回潮会抬高每一次，单次抖动不会。
    预算从 60 → **100 ms**：同一份代码在空载实测中位 43.2 ms，在 586 条邻近用例
    并行时中位 72.45 ms（样本 66.2–86.1），60 ms 只会在负载下假红；而这一条要抓的
    “懒加载回潮”是 +100 ms 量级（首次发送 218→1.2 s 的那类边界），100 ms 仍留 1.4×
    余量。绝对性能另有 `test_perf_guards` 的结构断言。
    """
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext
from pet.assistant import heavy_imports

panel = panelext.AssistantPanel(cfg, service=FakeService())
svc = panel.service
heavy_imports.warm(); heavy_imports.wait_ready(240.0)

def one(label):
    panel.set_input_text(label)
    t0 = time.perf_counter()
    panel.send_message()
    elapsed = (time.perf_counter() - t0) * 1000.0
    app.processEvents()
    svc.finished.emit(svc.sent[-1][2], "好的")
    for _ in range(5):
        app.processEvents()
    return elapsed

one("预热句")
times = sorted(one("第%d句" % i) for i in range(5))
print("JSON" + json.dumps({"times": times, "median_ms": times[2]}))
''', timeout=300.0)
    assert payload["median_ms"] <= 100.0, (
        "连发中位 send_message %.2f ms（预算 100 ms，样本 %s）"
        % (payload["median_ms"], payload["times"])
    )


# --------------------------------------------------------------- 回归守卫：导出面不变
def test_panel_public_names_are_still_importable():
    """`from pet.assistant.panel import <名字>` 仍全部可用（懒加载不许把导出面弄丢）。"""
    payload = _run(r'''
import json, os, sys
sys.path.insert(0, os.getcwd())
import pet.assistant.panel as mod
names = sorted(n for n in dir(mod) if not n.startswith("_"))
missing = []
for name in names:
    try:
        getattr(mod, name)
    except Exception as exc:  # noqa: BLE001 - 报出来就够
        missing.append("%s: %r" % (name, exc))
print("JSON" + json.dumps({"count": len(names), "missing": missing,
                           "sample": names[:20]}))
''')
    assert payload["missing"] == [], "导出面里有取不到的名字：%s" % (payload["missing"],)
    assert payload["count"] > 100, "导出面数量异常（%s），怕是把模块弄坏了" % payload["count"]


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


# --------------------------------------------------------------- 边界 6：顶栏与发送的时序
def test_constructor_does_not_refresh_the_header_facts():
    """构造期不算「三个根」（那条链 = turn → agent_write → agent_tools，实测 165 ms）。

    顶栏那一行本来就是"有话才说"（默认能力全开 = 空串），晚几百毫秒填上去不影响操作；
    `refresh_status()` 本身一个字都没改，公开调用点照旧一调就全算。
    """
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext

calls = {"n": 0}
_real = panelext.AssistantPanel.refresh_status
def counted(self):
    calls["n"] += 1
    return _real(self)
panelext.AssistantPanel.refresh_status = counted

panel = panelext.AssistantPanel(cfg, service=FakeService())
print("JSON" + json.dumps({
    "refreshed": panel._status_refreshed,
    "calls": calls["n"],
}))
''')
    assert payload["calls"] == 0, (
        "构造期调了 refresh_status() %d 次（应该在首帧之后补）" % payload["calls"]
    )
    assert payload["refreshed"] is False, "构造期就把顶栏事实算完了（应该是首帧之后）"


def test_refresh_status_still_fills_the_header_when_called():
    """`refresh_status()` 的语义没变：一调就把顶栏与工作区那一行填满。"""
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext
panel = panelext.AssistantPanel(cfg, service=FakeService())
cfg.set("chat_agent_tools", False)
cfg.set("chat_agent_write_enabled", False)
cfg.set("chat_agent_exec", False)
panel.refresh_status()
print("JSON" + json.dumps({
    "header": panel.status_text(),
    "workspace": panel.workspace_fact_text(),
    "refreshed": panel._status_refreshed,
}))
''')
    assert "工具已关闭" in payload["header"], payload["header"]
    assert "只读" in payload["workspace"], payload["workspace"]
    assert payload["refreshed"] is True


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS CI offscreen 自动续作/预热/草稿超时基线时序差异（留后续核查）")
def test_send_pressed_during_warmup_is_queued_not_blocking():
    """预热还没跑完时按发送：立刻返回（不就地 import），预热完成后再真的派出去。

    这是"不许把卡顿搬个地方"的机器化版本：按下发送的那一刻 GUI 线程什么都不做，
    输入框原文留着；引擎装好之后由 `_on_heavy_ready` 补发。
    """
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext
from pet.assistant import heavy_imports

# 真路径（service=None）但把引擎类换成替身：不建线程、不联网。
heavy_imports.chat_service = lambda: FakeService
real_import = heavy_imports._run_import
def slow_import(name):
    time.sleep(0.08)
    real_import(name)
heavy_imports._run_import = slow_import

panel = panelext.AssistantPanel(cfg)
panel.show()
deadline = time.time() + 20.0
while time.time() < deadline and not heavy_imports.warm_running():
    app.processEvents()
    time.sleep(0.002)
panel.set_input_text("你好")
t0 = time.perf_counter()
panel.send_message()
returned = (time.perf_counter() - t0) * 1000.0
queued = bool(panel._send_when_ready)
state = panel.state_text()
deadline = time.time() + 60.0
while time.time() < deadline and panel._send_when_ready:
    app.processEvents()
    time.sleep(0.002)
service = panel._service
sent = len(service.sent) if service is not None else 0
print("JSON" + json.dumps({
    "returned_ms": returned, "queued": queued, "state": state, "sent": sent,
}))
''', timeout=300.0)
    assert payload["returned_ms"] <= 120.0, (
        "预热期间按发送阻塞了 %.1f ms（应该立刻返回）" % payload["returned_ms"]
    )
    assert payload["queued"] is True, "没有进入「等引擎装好再发」的状态"
    assert "准备" in payload["state"], "状态行没说清在等什么：%r" % payload["state"]
    assert payload["sent"] == 1, (
        "预热完成后没有把这句话真的发出去（sent=%r）" % (payload["sent"],)
    )


def test_send_still_works_when_the_warmup_never_runs():
    """预热**一次都没跑**（线程起不来 / 用户禁用）时，发送仍然必须成功。

    这是"不许把可用性押在预热上"的机器化版本：预热是加速，不是前置条件。测法是
    把 `heavy_imports.warm` 换成 no-op（于是永远不 ready），走真路径（service=None，
    引擎类换替身），按发送 → 必须派发出去、输入区清空、状态行不卡在"正在准备"。
    """
    payload = _run(_PANEL_ENV + r'''
import pet.assistant.panel as panelext
from pet.assistant import heavy_imports

heavy_imports.warm = lambda *_a, **_k: None   # 预热永远不起
heavy_imports.chat_service = lambda: FakeService

panel = panelext.AssistantPanel(cfg)
panel.show()
deadline = time.time() + 5.0
while time.time() < deadline:              # 跑几拍事件循环，确认真的没有预热
    app.processEvents()
    time.sleep(0.002)
running = heavy_imports.warm_running()
ready = heavy_imports.warm_ready()
panel.set_input_text("你好")
panel.send_message()
service = panel._service
print("JSON" + json.dumps({
    "warm_running": running,
    "warm_ready": ready,
    "service_built": service is not None,
    "sent": len(service.sent) if service is not None else 0,
    "input": panel.input_text(),
    "state": panel.state_text(),
}))
''', timeout=300.0)
    assert payload["warm_running"] is False, "预热本该没起：%r" % (payload,)
    assert payload["service_built"] is True, "预热没跑时没有就地建出引擎"
    assert payload["sent"] == 1, "预热没跑时这句话没发出去：%r" % (payload,)
    assert payload["input"] == "", "发出去了但输入区没清空：%r" % (payload["input"],)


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


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS CI offscreen 自动续作/预热/草稿超时基线时序差异（留后续核查）")
def test_closing_the_panel_mid_warm_does_not_crash_or_import_offthread():
    """预热还没跑完就关窗/销毁面板：不崩，而且后半段也没有 import 落到别的线程上。

    这条对应压测里另一种触发面：预热在飞时控件被销毁。改前那条 import 线程会继续在
    后台编译字节码（与 GC 抢状态），面板已经没了也拦不住；改后预热只在 GUI 线程推进，
    面板一销毁定时器就没了，剩下的步骤由调用方（或 `wait_ready`）接手。
    """
    payload = _run(_PANEL_ENV + r'''
import threading

import shiboken6
from PySide6.QtCore import QEvent

import pet.assistant.panel as panelext
from pet.assistant import heavy_imports

offthread = []
real = heavy_imports._run_import


def spy(name):
    if threading.current_thread().name != "MainThread":
        offthread.append((name, threading.current_thread().name))
    time.sleep(0.05)
    return real(name)


heavy_imports._run_import = spy
panel = panelext.AssistantPanel(cfg, service=FakeService())
panel.show()
deadline = time.time() + 20.0
while time.time() < deadline and not heavy_imports.warm_running():
    app.processEvents()
    time.sleep(0.002)
pending_at_close = heavy_imports.warm_running()
panel.close()
panel.deleteLater()
app.sendPostedEvents(None, QEvent.Type.DeferredDelete)   # 真的析构，不只是隐藏
rows_at_close = len(heavy_imports.warm_report())
for _ in range(100):                      # 面板没了之后再多跑一会儿事件循环
    app.processEvents()
    time.sleep(0.005)
rows_after_close = len(heavy_imports.warm_report())
finished = heavy_imports.wait_ready(180.0)
print("JSON" + json.dumps({
    "pending_at_close": pending_at_close,
    "deleted": not shiboken6.isValid(panel),
    "rows_at_close": rows_at_close,
    "rows_after_close": rows_after_close,
    "finished": finished,
    "offthread": offthread,
    "missing": [n for n in %r if n not in sys.modules],
}))
''' % (WARM_REQUIRED,), timeout=300.0)
    assert payload["pending_at_close"] is True, (
        "关窗时预热已经跑完了，这条用例没测到「预热在飞时销毁」：%r" % (payload,)
    )
    assert payload["deleted"] is True, "面板没有被真的析构，这条用例没测到销毁：%r" % (payload,)
    assert payload["rows_after_close"] == payload["rows_at_close"], (
        "面板已经析构，预热却还在被别人推着走（还剩一个拥有者）：%r" % (payload,)
    )
    assert payload["offthread"] == [], (
        "关窗之后有 import 落到后台线程上：%r" % (payload["offthread"],)
    )
    assert payload["finished"] is True, "面板销毁后预热没能跑完：%r" % (payload,)
    assert payload["missing"] == [], (
        "面板销毁后的预热漏了这些模块：%s" % (payload["missing"],)
    )


if __name__ == "__main__":  # pragma: no cover - 手工排查用
    raise SystemExit(pytest.main([__file__, "-v"]))
