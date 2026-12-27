# -*- coding: utf-8 -*-
"""写授权三档的真实 QPA 截图探针：设置页那一行 + 页内写确认条 + （对照）执行确认卡。

用途：给「写文件确认」这一个用户可见入口留视觉证据。只产图片与 `meta.json`，不改产品
代码、不联网、不跑真实模型。

为什么要显式 `QT_QPA_PLATFORM=windows`：`offscreen` 平台拿不到系统中文字体，截图会全是
方块，**不能作为视觉证据**。本文件在 import 任何 Qt 面板代码之前就把平台钉成 windows
（真字体、真 DPI、真绘制），再用 `WA_DontShowOnScreen` 不让窗口真的落到桌面上。

用法：

    QT_QPA_PLATFORM=windows python tools/write_trust_shot.py [输出目录] [宽x高 ...]

默认输出 `.scratch/write-trust-e2e/shots-2026-10-31`，默认三档尺寸 860x580、940x680、
1200x800；文件名 `wt-<状态>-<宽>x<高>.png`。任何一张图没存下来 → 退出码 1。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

# 必须在 import Qt 面板代码之前钉死平台：见模块 docstring。
os.environ["QT_QPA_PLATFORM"] = "windows"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFontDatabase, QFontInfo, QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import PySide6  # noqa: E402

from pet.assistant import theme as asst_theme  # noqa: E402
from pet.assistant import write_confirm as wc  # noqa: E402
from pet.assistant.settings import AssistantSettingsDrawer  # noqa: E402
from tests.test_assistant_panel import _FakeService  # noqa: E402
from pet.chat.exec_confirm import ExecConfirmDialog  # noqa: E402
from pet.agent_exec.confirm import ConfirmPresentation  # noqa: E402
from pet.config import Config  # noqa: E402

DEFAULT_OUT = ROOT / ".scratch" / "write-trust-e2e" / "shots-2026-10-31"
SIZES = ((860, 580), (940, 680), (1200, 800))

app = QApplication.instance() or QApplication([])


def _cfg(tmp: Path, tier: str) -> Config:
    cfg = Config(base=tmp / f"cfg-{tier}")
    cfg.set("chat_agent_write_trust_mode", tier)
    assert cfg.save() is True
    return cfg


def _settle(ms: int = 60) -> None:
    """跑一小段事件循环（让布局/QSS 落定）；不是 sleep 赌时序，图是同步 grab 的。"""
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        app.processEvents()


def _grab(widget, path: Path) -> dict:
    widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    widget.show()
    _settle()
    pixmap = widget.grab()
    path.parent.mkdir(parents=True, exist_ok=True)
    ok = pixmap.save(str(path), "PNG")
    info = {
        "file": str(path),
        "saved": bool(ok),
        "requested": [widget.width(), widget.height()],
        "grabbed": [pixmap.width(), pixmap.height()],
        "dpr": float(widget.devicePixelRatioF()),
    }
    widget.hide()
    widget.deleteLater()
    return info


def shoot_settings(out: Path, sizes) -> list:
    shots = []
    tmp = Path(tempfile.mkdtemp(prefix="wt-shot-"))
    for tier in ("always", "workspace", "confirm"):
        for width, height in sizes:
            drawer = AssistantSettingsDrawer(_cfg(tmp, tier))
            # **高度取内容高度**：抽屉单独截时没有滚动父件，把它硬压到窗口高度会让
            # 布局压到行最小高以下、文字互相压印（那是探针造成的假缺陷，真面板里是
            # 滚动的，见 `wt-panel-settings-*`）。宽度仍按三档给，因为要看的是横向布局。
            drawer.resize(width, max(height, drawer.sizeHint().height()))
            name = f"wt-settings-{tier}-{width}x{height}.png"
            info = _grab(drawer, out / name)
            info["state"] = f"settings/{tier}"
            info["write_state_label"] = getattr(
                drawer, "write_trust_state_label", None) and drawer.write_trust_state_label.text()
            # 那一行是否真的在屏上（不是被折到看不见的地方）
            row = drawer.rows.get("chat_agent_write_trust_mode")
            info["row_visible"] = bool(row is not None and row.isVisibleTo(drawer))
            shots.append(info)
    return shots


def _drawer_scroll(panel):
    """「高级」页**自己**的滚动区（B7c 起正文住在这里）。

    以前滚的是外层整页那一条（`assistant-page-scroll`）：那条今天不再滚，滚它等于原地
    不动——「写文件确认」那一行在首屏之下，于是三张图静默全拍成首屏。
    """
    from PySide6.QtWidgets import QScrollArea

    page = getattr(panel, "settings_page", None)
    if page is None:
        return None
    return page.findChild(QScrollArea, "ai-settings-page-drawer")


def _inside(viewport, widget) -> bool:
    """控件是否整块落在视口里（滚动区裁掉的部分不算）——只看控件的可见性会骗人。"""
    from PySide6.QtCore import QPoint

    if viewport is None or widget is None:
        return False
    return viewport.rect().contains(
        widget.rect().translated(widget.mapTo(viewport, QPoint(0, 0))))


def shoot_panel(out: Path, sizes) -> list:
    """**真实面板**里的设置页（关键差别：抽屉在页内滚动区里，会真的滚动）。

    只抓抽屉本身（`shoot_settings`）看不出"多了一行之后要不要滚"，因为抽屉没被塞进
    滚动区时会被硬压到窗口高度里、文字互相压印（那正是本批第一版截图的现场）。
    """
    from pet.assistant.panel import AssistantPanel

    shots = []
    tmp = Path(tempfile.mkdtemp(prefix="wt-panel-"))
    for width, height in sizes:
        cfg = _cfg(tmp, "confirm")
        panel = AssistantPanel(cfg, service=_FakeService())
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        panel.resize(width, height)
        panel.show()
        panel.resize(width, height)
        _settle(160)
        panel.open_settings()
        # 设置页现在是"一屏一页"：进页默认停在「模型」，抽屉在「高级」里（不切过去就
        # 拍到的是模型页——和滚错容器一样，是一张静默拍错的图）。
        panel.settings_host.select("drawer")
        _settle(200)
        drawer = panel.settings_drawer
        scroll = _drawer_scroll(panel)
        row = None if drawer is None else drawer.rows.get("chat_agent_write_trust_mode")
        # 滚到「写文件确认」那一行（默认档是 confirm，这一行在首屏之下）。滚到底不算
        # "滚到它"：这一页比一屏长得多，滚到底会把它留在上面看不见的地方。
        if scroll is not None and row is not None:
            scroll.ensureWidgetVisible(row, 0, 80)
            _settle(160)
        info = _grab(panel, out / f"wt-panel-settings-confirm-{width}x{height}.png")
        info["state"] = f"panel-settings/{width}x{height}"
        info["page"] = panel.current_page()
        info["scroll_max_px"] = (
            scroll.verticalScrollBar().maximum() if scroll is not None else None)
        # `isVisibleTo` 不看滚动区的裁剪（滚出视口它照样说 True），所以这里量的是
        # "那一行真的落在视口里"——否则这张图又是静默拍错的。
        info["write_row_visible"] = _inside(scroll.viewport(), row) if (
            scroll is not None and row is not None) else False
        shots.append(info)
    return shots


def _strip_host():
    """写确认条的最小宿主：真的会话区布局 + 面板那一个方法（只为截这一条）。"""
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    class Host(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.conversation_body = QWidget(self)
            self.conversation_layout = QVBoxLayout(self.conversation_body)
            self.conversation_layout.addStretch(1)
            layout = QVBoxLayout(self)
            layout.setContentsMargins(24, 24, 24, 24)
            layout.addWidget(self.conversation_body)

        def show_inline_write_confirm(self, copy, confirm_text, on_decision, on_dismiss):
            return wc.mount(self, copy, confirm_text, on_decision, on_dismiss)

    return Host()


def shoot_strips(out: Path) -> list:
    """页内写确认条（2026-11 起写确认不再是一扇窗）：三条真实文案各截一张。"""
    shots = []
    for tool, kind, tier in (
        ("fs_write", "create", "confirm"),
        ("fs_edit", "overwrite", "confirm"),
        ("fs_move", "move", "workspace"),
    ):
        host = _strip_host()
        wc.mount(host, wc.write_confirm_copy(kind, tier=tier, path="笔记/归档清单.md"),
                 wc.ALLOW_TEXT, lambda *_a: None, lambda *_a: None)
        host.resize(760, host.sizeHint().height())
        info = _grab(host, out / f"wt-inline-{tool}-{kind}.png")
        info["state"] = f"write-inline/{tool}/{kind}/{tier}"
        shots.append(info)
    # 对照：执行确认卡（同一套视觉语言，确认"新卡不是另一种东西"）
    presentation = ConfirmPresentation(
        request_id="shot-1",
        recipe_id="pytest_repo",
        effective_tier=2,
        argv_display=("python", "-m", "pytest", "-q"),
        cwd_role="workspace",
        timeout_s=120,
        title="确认执行（L2：效果可枚举）",
        risk_lines=("跑一遍仓库的测试（只读 + 生成缓存）",),
    )
    dialog = ExecConfirmDialog(presentation, digest_hint="shot")
    info = _grab(dialog, out / "wt-exec-dialog-reference.png")
    info["state"] = "exec-dialog/reference"
    shots.append(info)
    return shots


def main(argv: list[str]) -> int:
    out = Path(argv[1]) if len(argv) > 1 else DEFAULT_OUT
    sizes = SIZES
    if len(argv) > 2:
        parsed = []
        for spec in argv[2:]:
            width, _, height = spec.partition("x")
            parsed.append((int(width), int(height)))
        sizes = tuple(parsed)
    out.mkdir(parents=True, exist_ok=True)

    shots = shoot_settings(out, sizes) + shoot_panel(out, sizes) + shoot_strips(out)
    meta = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "qt_qpa_platform": os.environ.get("QT_QPA_PLATFORM"),
        "pyside": PySide6.__version__,
        "screens": [
            {
                "name": screen.name(),
                "size": [screen.size().width(), screen.size().height()],
                "dpr": float(screen.devicePixelRatio()),
            }
            for screen in QGuiApplication.screens()
        ],
        "ui_font": {
            "family": QFontInfo(asst_theme.sans_font(13)).family(),
            "available": bool(QFontDatabase.hasFamily("Microsoft YaHei")),
        },
        "shots": shots,
    }
    (out / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    missing = [item["file"] for item in shots if not item["saved"]]
    if missing:
        print("没存下来的截图：\n" + "\n".join(missing))
        return 1
    print(f"ok: {len(shots)} 张 → {out}")
    for item in shots:
        print(f"  {Path(item['file']).name} {item['grabbed']} dpr={item['dpr']}"
              f" row_visible={item.get('row_visible', '-')}"
              f" state={item.get('write_state_label', '-')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
