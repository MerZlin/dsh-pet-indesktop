"""By the **real** `pet-harness`: capture the context ring on real `contextComposition` rows.

Dev-only evidence script (no product behaviour). It starts the binary named by
`PET_HARNESS_BIN` (falls back to the build this batch was verified against), drives one
scripted local turn per scenario over real RPC, hands the **real client** to a real
`AssistantPanel` (so `conversation_usage.refresh` does real `projection` / `task.*` /
`usage.query` calls), and captures the panel with the ring.

Nothing here is a fixture: the numbers on the ring come from rows this run read out of the
binary. Provenance (binary path + sha256, turn id, per-row facts) is written next to the
PNGs so a later reader can tell real data from a hand-written fixture.

Scope: `test-scripted` provider only — no network, no real model, no user config (the store
and workspace live in a temp directory that is removed afterwards).
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

#: 当前已验证的构建（v2：finalization 报 `assembly_charge`）。`PET_HARNESS_BIN` 覆盖它。
DEFAULT_BINARY = Path(os.environ.get("PET_HARNESS_BIN") or (
    "D:/dsh-pet-4.5/evidence/45/current-harness-target-v2/debug/pet-harness.exe"))
OUTPUT = Path("D:/dsh-pet-4.5/evidence/45/ui-shots/")
SMALL = (940, 680)
PAPER = "#FBFAF7"


def require(condition, explanation):
    if not condition:
        raise RuntimeError(explanation)


def main() -> int:
    binary = Path(os.environ.get("PET_HARNESS_BIN") or DEFAULT_BINARY)
    os.environ["PET_HARNESS_BIN"] = str(binary)
    require(binary.is_file(), f"真 Harness 二进制不在：{binary}")

    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QImage, QPainter, QPixmap
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QLabel

    app = QApplication.instance() or QApplication([])
    if sys.platform == "win32":
        fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "seguisym.ttf", "consola.ttf"):
            QFontDatabase.addApplicationFont(str(fonts / name))
        app.setFont(QFont("Microsoft YaHei UI", 9))
    require(QFontMetrics(app.font()).inFont("肥"), "offscreen 里没有中文字体")

    from pet.assistant import context_ring as ring_mod
    from pet.assistant import heavy_imports
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from pet.harness_client import locate_pet_harness
    from tests.test_assistant_context_ring_real_harness import Harness
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    heavy_imports.warm = lambda *_args, **_kwargs: None      # 本脚本不需要启动第二刀
    located = Path(locate_pet_harness())
    require(located == binary, f"locate 到的不是 PET_HARNESS_BIN：{located} != {binary}")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    print(f"harness: {binary.as_posix()} sha256:{digest[:16]}…", flush=True)

    OUTPUT.mkdir(parents=True, exist_ok=True)
    marks = {"binary": {"path": binary.as_posix(), "sha256": digest}, "scenes": []}

    def panel_for(turn):
        """真面板 + 真客户端：`refresh_usage()` 里的每一次读都是真 RPC。"""
        base = Path(tempfile.mkdtemp(prefix="ring-real-panel-"))
        config = Config(base=base)
        config.set("assistant_harness_engine", "stdio")
        panel = AssistantPanel(config, service=_FakeService())
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        panel.resize(*SMALL)
        panel.show()
        panel.resize(*SMALL)
        for _ in range(4):
            app.processEvents()
        panel._harness_lane = turn.panel(config=config)._harness_lane
        return panel

    def capture(panel, name, popups=()):
        QTest.qWait(120)
        pixmap = panel.grab()
        require(pixmap.size().width() == SMALL[0] and pixmap.size().height() == SMALL[1],
                f"{name}: {pixmap.size()}")
        canvas = QPixmap(pixmap.size())
        canvas.fill(QColor(PAPER))
        painter = QPainter(canvas)
        painter.drawPixmap(0, 0, pixmap)
        for popup in popups:
            offset = popup.mapToGlobal(QPoint(0, 0)) - panel.mapToGlobal(QPoint(0, 0))
            painter.drawPixmap(offset, popup.grab())
        painter.end()
        image = canvas.toImage().convertToFormat(QImage.Format.Format_RGB32)
        require(image.pixelColor(0, 0).name().upper() == PAPER, f"{name}: 纸色没合成")
        image.setDotsPerMeterX(round(96 / 0.0254))
        image.setDotsPerMeterY(round(96 / 0.0254))
        colors = len(set(image.constBits().cast("I")))
        require(colors > 64, f"{name}: 空白图（{colors} 色）")
        path = OUTPUT / f"{name}.png"
        require(image.save(str(path), "PNG") and path.stat().st_size > 0, f"{name} 存不下")
        print(f"{path.as_posix()}\t{path.stat().st_size} bytes\t{colors} colors", flush=True)
        return path

    def record(scene, turn, ring, **extra):
        block = (turn.query_rows[-1].get("contextComposition") or {}) if turn.query_rows else {}
        marks["scenes"].append({
            "scene": scene,
            "turn_id": turn.terminal.payload.get("turnId") or "",
            "terminal_state": turn.terminal.terminal_state,
            "session": turn.identity.session_id,
            "branch": turn.identity.branch_id,
            "rows": [{"requestKind": row.get("requestKind"),
                      "usageSource": row.get("usageSource"),
                      "inputTokens": row.get("inputTokens"),
                      "contextComposition": row.get("contextComposition")}
                     for row in turn.query_rows],
            "ring": {"state": ring.state(), "used": ring.used(), "window": ring.window(),
                     "fraction": ring.fraction(), "role": ring.role_key()},
            "composition": block,
            **extra,
        })

    # ---- 1) 实测：工具表 attached 的两请求回合（读两条读侧都走真 RPC）----
    turns = [
        {"text": "先读一下材料",
         "toolCalls": [{"name": "fs.read", "arguments": {"path": "notes.txt"}}],
         "finishReason": "tool_use", "inputTokens": 1000, "outputTokens": 40},
        {"text": "读完了。", "finishReason": "stop", "inputTokens": 1200, "outputTokens": 12},
    ]
    with Harness(Path(tempfile.mkdtemp(prefix="ring-real-measured-")), turns=turns) as harness:
        turn = harness.run(session="session:ring-real-shot")
        panel = panel_for(turn)
        try:
            panel.refresh_usage()
            for _ in range(6):
                app.processEvents()
            ring = panel.context_ring
            require(ring.state() == "measured", f"实测场景状态不对：{ring.state()}")
            require(ring.used() == 1200, f"圆环没有按回执报数：{ring.used()}")
            require("本对话" in panel.usage_label.text(), "用量行没同拍刷新")
            require("1,200 / 131,072" in ring.toolTip(), ring.toolTip())
            capture(panel, "chat-context-ring-real-measured-940")
            sheet = ring.open_sheet()
            for _ in range(4):
                app.processEvents()
            require(sheet.width() == 268, sheet.width())
            words = "\n".join(label.text() for label in sheet.findChildren(QLabel)
                              if label.text())
            require(words.count("%") == 1, words)
            require("已用 1,200 / 131,072" in words, words)
            # 每格是独立标签：这里判"剩余未知"与脚注都在（不拼字符串猜边界）
            require("未知" in words, words)
            require(ring_mod.REMAINING_FOOTNOTE in words, words)
            capture(panel, "chat-context-ring-real-sheet-940", popups=(sheet,))
            sheet.close()
            record("measured-attached", turn, ring,
                   usage_line=panel.usage_label.text(), sheet=words)
        finally:
            panel.deleteLater()
            _pump_deferred()

    # ---- 2) assembly_charge：模型声明不会调工具 ----
    with Harness(Path(tempfile.mkdtemp(prefix="ring-real-charge-")),
                 turns=[{"text": "好。", "finishReason": "stop",
                         "inputTokens": 800, "outputTokens": 5}],
                 capabilities={"toolCalling": "unsupported", "thinking": "supported",
                               "imageInput": "unknown"}) as harness:
        turn = harness.run(session="session:ring-real-charge-shot")
        panel = panel_for(turn)
        try:
            panel.refresh_usage()
            for _ in range(6):
                app.processEvents()
            ring = panel.context_ring
            block = turn.query_rows[-1]["contextComposition"]
            require(block["toolSchemaBasis"] == "assembly_charge", block["toolSchemaBasis"])
            require(ring.state() == "measured", ring.state())
            require(ring.composition().tools == int(block["toolSchemaTokens"]),
                    (ring.composition().tools, block["toolSchemaTokens"]))
            capture(panel, "chat-context-ring-real-assembly-charge-940")
            record("assembly-charge", turn, ring)
        finally:
            panel.deleteLater()
            _pump_deferred()

    # ---- 3) 真子任务：角色行与"切到角色" ----
    turns = [
        {"text": "", "toolCalls": [{"name": "task.spawn",
                                    "arguments": {"task": "读一下 notes.txt 并总结一行"}}],
         "finishReason": "tool_use", "inputTokens": 900, "outputTokens": 30},
        {"text": "整理完了。", "finishReason": "stop", "inputTokens": 1000, "outputTokens": 8},
        {"text": "子任务结果：材料一行。", "finishReason": "stop",
         "inputTokens": 700, "outputTokens": 6},
    ]
    with Harness(Path(tempfile.mkdtemp(prefix="ring-real-child-")), turns=turns) as harness:
        turn = harness.run(session="session:ring-real-child-shot", settle_children=2.0)
        panel = panel_for(turn)
        try:
            panel.refresh_usage()
            for _ in range(8):
                app.processEvents()
            ring = panel.context_ring
            rows = ring.role_rows()
            require(len(rows) >= 2, f"没有读到真子任务角色：{rows}")
            require(rows[1][1].find("已用 ") >= 0, rows)
            ring.select_role(rows[1][0])
            for _ in range(4):
                app.processEvents()
            require(ring.composition().role == rows[1][0], ring.composition().role)
            capture(panel, "chat-context-ring-real-child-940")
            sheet = ring.open_sheet()
            for _ in range(4):
                app.processEvents()
            words = "\n".join(label.text() for label in sheet.findChildren(QLabel)
                              if label.text())
            title = next((label for label in sheet.findChildren(QLabel)
                          if label.text().startswith(ring_mod.HEAD_LABEL)), None)
            require(title is not None, words)
            require(title.toolTip().endswith(rows[1][0]), title.toolTip())
            require(title.text().startswith(f"{ring_mod.HEAD_LABEL} · "), title.text())
            require(f"已用 {ring.used():,} /" in words, words)
            capture(panel, "chat-context-ring-real-child-sheet-940", popups=(sheet,))
            sheet.close()
            record("child-role", turn, ring, role_rows=[[key, text] for key, text in rows],
                   sheet=words)
        finally:
            panel.deleteLater()
            _pump_deferred()

    # ---- 4) 回执大于窗口：过载不 clamp ----
    with Harness(Path(tempfile.mkdtemp(prefix="ring-real-overflow-")),
                 turns=[{"text": "好。", "finishReason": "stop",
                         "inputTokens": 140072, "outputTokens": 5}]) as harness:
        turn = harness.run(session="session:ring-real-overflow-shot")
        panel = panel_for(turn)
        try:
            panel.refresh_usage()
            for _ in range(6):
                app.processEvents()
            ring = panel.context_ring
            require(ring.state() == "overflow", ring.state())
            require(ring.fraction() == 1.0 and ring.overflow_marker() is True, ring.fraction())
            require("107%" in ring.toolTip() and "超过窗口" in ring.toolTip(), ring.toolTip())
            capture(panel, "chat-context-ring-real-overflow-940")
            record("overflow-report-larger-than-window", turn, ring)
        finally:
            panel.deleteLater()
            _pump_deferred()

    # ---- 5) 长度收口：finalization 的**装配计费**口径（v2 内核）----
    turns = [
        {"text": "这是一段被截断的回答", "finishReason": "length",
         "inputTokens": 1500, "outputTokens": 800},
        {"text": "续完了。", "finishReason": "stop", "inputTokens": 1600, "outputTokens": 10},
    ]
    with Harness(Path(tempfile.mkdtemp(prefix="ring-real-finalization-")),
                 turns=turns) as harness:
        turn = harness.run(session="session:ring-real-finalization-shot")
        panel = panel_for(turn)
        try:
            panel.refresh_usage()
            for _ in range(6):
                app.processEvents()
            ring = panel.context_ring
            finalizations = [row for row in turn.query_rows
                             if row.get("requestKind") == "finalization"]
            require(finalizations, [row.get("requestKind") for row in turn.query_rows])
            block = finalizations[0]["contextComposition"]
            require(block["toolSchemaBasis"] == "assembly_charge", block["toolSchemaBasis"])
            require(ring.composition().tool_basis == "assembly_charge",
                    ring.composition().tool_basis)
            require(f"工具 {ring.composition().tools:,}（计费）" in ring.toolTip(), ring.toolTip())
            capture(panel, "chat-context-ring-real-finalization-940")
            sheet = ring.open_sheet()
            for _ in range(4):
                app.processEvents()
            words = "\n".join(label.text() for label in sheet.findChildren(QLabel)
                              if label.text())
            require(ring_mod.TOOL_CHARGE_NOTE in words, words)
            capture(panel, "chat-context-ring-real-finalization-sheet-940", popups=(sheet,))
            sheet.close()
            record("finalization-assembly-charge", turn, ring, sheet=words)
        finally:
            panel.deleteLater()
            _pump_deferred()

    provenance = OUTPUT / "chat-context-ring-real-provenance.json"
    provenance.write_text(json.dumps(marks, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"provenance: {provenance.as_posix()} "
          f"({len(marks['scenes'])} scenes)", flush=True)
    return len(marks['scenes']) + 3


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    count = main()
    print(f"Generated {count} real-data PNGs from {DEFAULT_BINARY.name} rows.", flush=True)
