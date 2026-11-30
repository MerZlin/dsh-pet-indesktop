# -*- coding: utf-8 -*-
"""写授权三档的**实测**性能探针（2026-10-31，P7 第三批）。

只测三件报告里必须给数字的事，不改任何产品代码、不联网：

1. **一次授权判定的成本**：`write_kind_and_target` + `WriteAuthorizer.check`
   （默认档 `always`，也就是每一个写工具每次写都要付的那一份），以及其中"现读已落盘
   档位"那一跳单独多少钱；
2. **确认卡的成本**：建一张卡（构造 + 上屏 + 收掉）要多久；跨线程一次问答
   （工具线程发信号 → GUI 建卡 → 用户决定）在**没有真人**时的最小往返是多少；
3. **设置页/面板构造的影响**：整张抽屉构造成本，以及新增那一行（三态选择 + 已生效
   标签 + 一行 SettingRow）自己占多少；顺带核对"没有新增常驻定时器/线程"。

用法：

    QT_QPA_PLATFORM=windows python tools/write_trust_perf.py [--n 2000]

输出是一份可粘进报告的表格（指标 / 样本量 / 中位 / p95 / 单位）。
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "windows")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget  # noqa: E402

from pet.assistant import write_confirm as wc  # noqa: E402
from pet.assistant.panel import AssistantPanel  # noqa: E402
from pet.assistant.settings import (  # noqa: E402
    AssistantSettingsDrawer,
    WriteTrustPicker,
    WRITE_STATE_TEXT,
    WRITE_TRUST_ROW_KEY,
)
from pet.chat import agent_write as aw  # noqa: E402
from pet.chat import exec_trust as et  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])


def _stats(samples: list[float], unit: str) -> dict:
    samples = sorted(samples)
    count = len(samples)
    return {
        "n": count,
        "median": round(statistics.median(samples), 3),
        "p95": round(samples[min(count - 1, int(count * 0.95))], 3),
        "max": round(samples[-1], 3),
        "unit": unit,
    }


def _time(fn, n: int) -> list[float]:
    out = []
    for _ in range(n):
        started = time.perf_counter()
        fn()
        out.append((time.perf_counter() - started) * 1e6)  # µs
    return out


def bench_decision(tmp: Path, n: int) -> list[dict]:
    workspace = tmp / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_text("原始\n", encoding="utf-8")
    cfg = Config(base=tmp / "cfg")
    cfg.set("chat_agent_write_trust_mode", "always")
    cfg.save()
    authorizer = aw.WriteAuthorizer(trust=lambda: "always", confirmer=None, record_dir="")
    args = {"path": "notes.txt", "content": "改过\n"}

    rows = []
    rows.append({
        "metric": "写授权判定：write_kind_and_target + check（always 档，含一次 stat）",
        **_stats(_time(lambda: aw.write_kind_and_target(
            "fs_write", args, workspace) or authorizer.check(
                "fs_write", et.WRITE_KIND_OVERWRITE), n), "µs"),
    })
    rows.append({
        "metric": "写授权判定：check 本身（静态危险类，查表 + 档位现读）",
        **_stats(_time(lambda: authorizer.check("fs_edit", et.WRITE_KIND_OVERWRITE), n),
                 "µs"),
    })
    rows.append({
        "metric": "档位现读：exec_trust.write_trust_persisted(config)（每次写一跳）",
        **_stats(_time(lambda: et.write_trust_persisted(cfg), n), "µs"),
    })
    return rows


def bench_end_to_end(tmp: Path, n: int) -> list[dict]:
    """一次真写的总成本 vs 其中授权层那一份（差额 = 授权 + 注册表派发）。"""
    from pet.chat import agent_tools as agent_tools_mod

    workspace = tmp / "e2e-ws"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_text("原始\n", encoding="utf-8")
    args = {"path": "notes.txt", "content": "改过\n"}
    wired = agent_tools_mod.ToolRegistry(
        aw.write_tools(workspace, (), trust=lambda: "always"),
        destructive_confirmed=True)

    def through_registry():
        outcome = wired.run("fs_write", dict(args))
        assert outcome.ok, outcome.text

    def raw_handler():
        aw.fs_write(dict(args), workspace)

    wired_samples = _time(through_registry, n)
    raw_samples = _time(raw_handler, n)
    delta = sorted(wired_samples)[len(wired_samples) // 2] - sorted(raw_samples)[len(raw_samples) // 2]
    return [
        {"metric": "一次真实 fs_write（经注册表 + 写授权层，always 档，含备份与 fsync）",
         **_stats(wired_samples, "µs")},
        {"metric": "同一次写的 handler 本体（不经注册表、不过授权层）",
         **_stats(raw_samples, "µs")},
        {"metric": "其中授权层 + 注册表派发的增量（中位差）",
         "n": n, "median": round(delta, 3), "p95": "-", "max": "-", "unit": "µs"},
    ]


def bench_confirm(n: int) -> list[dict]:
    rows = []
    rows.append({
        "metric": "确认条：构造 + 摆进会话区 + 摘掉（一条一次，无动画/无定时器）",
        **_stats(_time(lambda: _one_strip(), n), "µs"),
    })
    rows.append({
        "metric": "确认面：建桥（每回合一个 QObject + 两条 queued 连接）",
        **_stats(_time(lambda: wc.WriteConfirmBridge(parent_provider=None), n), "µs"),
    })
    rows.append({
        "metric": "跨线程一次问答的最小往返（工具线程 ask → GUI 摆条 → 立刻不允许）",
        **_stats(_ask_round_trip(n), "µs"),
    })
    return rows


class _StripHost(QWidget):
    """写确认条的最小宿主：真的会话区布局 + 面板那一个方法（量的是机制成本）。

    产品侧的宿主是 `AssistantPanel`（会话区 + 页内确认条），这里只要够得着
    `write_confirm.mount` 的那两个属性，所以不付整个面板的构造成本。
    """

    def __init__(self) -> None:
        super().__init__()
        self.conversation_body = QWidget(self)
        self.conversation_layout = QVBoxLayout(self.conversation_body)
        self.conversation_layout.addStretch(1)
        layout = QVBoxLayout(self)
        layout.addWidget(self.conversation_body)

    def show_inline_write_confirm(self, copy, confirm_text, on_decision, on_dismiss):
        return wc.mount(self, copy, confirm_text, on_decision, on_dismiss)


def _one_strip() -> None:
    host = _StripHost()
    strip = wc.mount(host, wc.write_confirm_copy("create", tier="confirm"),
                     wc.ALLOW_TEXT, lambda *_a: None, lambda *_a: None)
    app.processEvents()
    strip.take_down()
    host.deleteLater()
    app.processEvents()


def _ask_round_trip(n: int) -> list[float]:
    """一问一答的最小时延：条子一出现就立刻否定（真人点击另算，这里测的是机制成本）。"""
    samples = []
    for _ in range(n):
        host = _StripHost()
        bridge = wc.WriteConfirmBridge(
            host, parent_provider=lambda host=host: host, timeout_s=5.0)
        holder: dict = {}
        started = time.perf_counter()

        def worker():
            holder["answer"] = bridge.ask("fs_write", "create")

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            app.processEvents()
            strip = bridge.dialog()
            if strip is not None:
                strip.cancel_button.click()
                break
        thread.join(5.0)
        host.deleteLater()
        app.processEvents()
        samples.append((time.perf_counter() - started) * 1e6)
    return samples


def bench_ui(tmp: Path, n: int) -> list[dict]:
    cfg = Config(base=tmp / "ui-cfg")
    cfg.save()
    rows = []
    rows.append({
        "metric": "助手设置抽屉：完整构造（含新增那一行）+ refresh()",
        **_stats(_time(lambda: _one_drawer(cfg), n), "µs"),
    })

    def build_row_only():
        drawer = _lazy_drawer(cfg)
        picker = WriteTrustPicker()
        label = drawer._row(  # noqa: SLF001 - 量的是这一行自己的成本
            WRITE_TRUST_ROW_KEY, "写文件确认",
            "新建/覆盖/移动文件之前要不要先问你。默认完全免确认（与以前一样）。",
            picker)
        label.deleteLater()
        picker.deleteLater()

    rows.append({
        "metric": "新增那一行单独的成本（三态选择 + 一条 SettingRow）",
        **_stats(_time(build_row_only, n), "µs"),
    })
    rows.append({
        "metric": "三态选择控件构造（WriteTrustPicker，3 枚分段按钮）",
        **_stats(_time(lambda: WriteTrustPicker(), n), "µs"),
    })
    return rows


_DRAWER = {}


def _lazy_drawer(cfg):
    drawer = _DRAWER.get("drawer")
    if drawer is None:
        drawer = AssistantSettingsDrawer(cfg)
        _DRAWER["drawer"] = drawer
    return drawer


def _one_drawer(cfg) -> None:
    drawer = AssistantSettingsDrawer(cfg)
    drawer.deleteLater()
    app.processEvents()


def bench_residency(tmp: Path) -> dict:
    """稳态事实：设置页与面板各自新增了几个常驻定时器 / 线程。"""
    cfg = Config(base=tmp / "res-cfg")
    cfg.save()
    drawer = AssistantSettingsDrawer(cfg)
    drawer_timers = len(drawer.findChildren(QTimer))
    picker = drawer.rows[WRITE_TRUST_ROW_KEY]
    picker_timers = len(picker.findChildren(QTimer)) if picker is not None else -1
    strip = wc.WriteConfirmStrip(wc.write_confirm_copy("create", tier="confirm"))
    strip_timers = len(strip.findChildren(QTimer))
    strip.take_down()
    drawer.deleteLater()

    before_threads = threading.active_count()
    panel = AssistantPanel(cfg)
    panel.deleteLater()
    app.processEvents()
    after_threads = threading.active_count()
    return {
        "settings_drawer_qtimers": drawer_timers,
        "write_trust_picker_qtimers": picker_timers,
        "write_confirm_strip_qtimers": strip_timers,
        "threads_before_panel": before_threads,
        "threads_after_panel": after_threads,
        "write_state_text": WRITE_STATE_TEXT,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=2000)
    parser.add_argument("--out", default="")
    options = parser.parse_args(argv[1:])
    tmp = Path(tempfile.mkdtemp(prefix="wt-perf-"))

    rows = []
    rows.extend(bench_decision(tmp, options.n))
    rows.extend(bench_end_to_end(tmp, max(50, options.n // 10)))
    rows.extend(bench_confirm(max(20, options.n // 20)))
    rows.extend(bench_ui(tmp, max(20, options.n // 20)))
    residency = bench_residency(tmp)

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "qt_qpa_platform": os.environ.get("QT_QPA_PLATFORM"),
        "n_default": options.n,
        "rows": rows,
        "residency": residency,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if options.out:
        Path(options.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
