# -*- coding: utf-8 -*-
"""附件芯片在窄托盘里认不出谁是谁（2026-11-17 H0-W39）。

现场：一份附件的名字只剩约 31px 可画时，`ElideMiddle` 把 `报告 副本(2).txt` 与
`报告 副本(3).txt` 都画成 `报告 …txt` —— 屏上两份附件一模一样，用户只能悬停一个个认。
出路不是把字压小（已经 10px），而是**托盘不许把名字压到认不出**：名字有下限，装不下就
横向滚动；滚动条只在自己的高度里出现，绝不把宿主（发送按钮那一行）撑宽。

本文件钉住三条不变量：

1. **扩展名永远留在屏上**（省略只许吃掉中间，不许裁尾）；
2. **六份附件的屏上文本两两不同**（`副本(2)` 这类区分尾缀要活着）；
3. **托盘宽度不随附件变多而涨**（宿主多窄它就多窄），滚动不把发送按钮挤出视口。

另加一条 B5（台账 §B）的不变量：**聊天窗与助手面板用同一个开关、同一个值**——芯片上的
移除位常显（见第 4、5 组），所以第 3 条那套宽度算术要在常显之后重新验一遍。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget  # noqa: E402

from pet.chat.attachment_tray import AttachmentChip, AttachmentTray  # noqa: E402

#: 六份只差「副本(N)」的附件——就是用户"另存为"五次之后的真实样子。
SIX_NAMES = ["报告.txt", "报告 副本.txt"] + [f"报告 副本({index}).txt" for index in range(2, 6)]

#: 窄托盘的三档宽度：单份附件名在今天落到 ~31px 的那一档及其邻居。
NARROW_WIDTHS = (200, 260, 320, 380)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _six_files(root: Path) -> list[Path]:
    paths = []
    for name in SIX_NAMES:
        path = root / name
        path.write_text(name, encoding="utf-8")
        paths.append(path)
    return paths


def _chips(tray: AttachmentTray) -> list[AttachmentChip]:
    """托盘布局里**当前**的芯片（`refresh()` 的旧芯片只是 deleteLater，别扫全树）。"""
    layout = tray.attachment_layout
    widgets = (layout.itemAt(index).widget() for index in range(layout.count()))
    return [widget for widget in widgets if isinstance(widget, AttachmentChip)]


def _tray_in_host(root: Path, width: int) -> tuple[QWidget, AttachmentTray]:
    """把托盘放进一个固定宽度的宿主里（宿主 = 输入区那一列的上游）。"""
    _app()
    host = QWidget()
    host.resize(width, 240)
    column = QVBoxLayout(host)
    tray = AttachmentTray(host)
    column.addWidget(tray)
    column.addStretch(1)
    tray.add_attachments(_six_files(root))
    host.show()
    _app().processEvents()
    return host, tray


# ------------------------------------------------- 1. 屏上认得出谁是谁、扩展名还在
def test_six_copy_suffixed_names_stay_distinguishable_in_a_narrow_tray(tmp_path):
    last_report = {}
    for width in NARROW_WIDTHS:
        host, tray = _tray_in_host(tmp_path, width)
        try:
            chips = _chips(tray)
            assert len(chips) == len(SIX_NAMES)
            shown = [chip.name_label.text() for chip in chips]
            assert all(text.endswith(".txt") for text in shown), (width, shown)
            assert len(set(shown)) == len(shown), (
                f"宿主 {width}px 时屏上有两份附件写成同一段文字：{shown}")
            last_report[width] = shown
        finally:
            host.hide()
            host.deleteLater()
            _app().processEvents()
    assert last_report


# ------------------------------------------------- 2. 装不下就滚动，不拿名字顶缸
def test_a_narrow_tray_scrolls_instead_of_squeezing_names(tmp_path):
    host, tray = _tray_in_host(tmp_path, 260)
    try:
        # 宿主多窄，托盘就多窄（不许反过来要求更宽——那就是"把发送按钮挤出去"）
        assert tray.minimumSizeHint().width() <= 260, (
            f"托盘要求 {tray.minimumSizeHint().width()}px 宽，宿主只有 260px")

        bar = tray.scroll.horizontalScrollBar()
        assert bar.maximum() > 0, "六份附件装不下时没有可横向滚动的余量"

        # 每份名字都不低于"保得住尾缀"的下限（判据在 `_ElidedNameLabel.readable_width`）
        for chip in _chips(tray):
            assert chip.name_label.width() >= chip.name_label.readable_width()

        # 滚到最右，最后一份附件真的能被看见（横向滚动是有出口的，不是死路）
        bar.setValue(bar.maximum())
        _app().processEvents()
        last = _chips(tray)[-1]
        spot = last.mapTo(tray.scroll.viewport(), last.rect().topLeft())
        assert 0 <= spot.x() < tray.scroll.viewport().width()
    finally:
        host.hide()
        host.deleteLater()
        _app().processEvents()


# ------------------------------------------------- 3. 真宿主：发送按钮还在视口里
def test_a_narrow_composer_keeps_the_send_button_inside_the_viewport(tmp_path):
    from pet.chat.widgets import ChatComposer

    _app()
    composer = ChatComposer()
    try:
        composer.add_attachments(_six_files(tmp_path))
        assert composer.minimumSizeHint().width() <= 360, (
            f"六个附件把输入区撑到至少 {composer.minimumSizeHint().width()}px 宽")
        composer.resize(360, 220)
        composer.show()
        _app().processEvents()
        assert composer.width() == 360
        send = composer.send
        assert send.isVisible() is True
        assert send.visibleRegion().isEmpty() is False, (
            f"发送按钮落在视口外：{send.geometry()} / 视口 {composer.rect()}")
        assert send.geometry().right() <= composer.width()
    finally:
        composer.hide()
        composer.deleteLater()
        _app().processEvents()

# ------------------------------------------------- 4. 聊天窗与助手同一套：删除位常显
def test_the_chat_window_chip_shows_its_remove_slot_without_a_hover(tmp_path):
    """台账 §B5：同一产品不许有两套行为。

    D3.3 只把**助手**那侧改成了常显（那是文件卡），聊天窗仍是"悬停才出现"——同一枚
    芯片、同一个开关（`AttachmentTray(always_show_remove=...)`），两个入口给了两个值。
    这里钉的是聊天窗这一侧：没有鼠标进入过，删除位也得在；鼠标进出不再改变它（常显
    不是悬停菜单）；点它仍然只从列表里去掉，磁盘上的原文件不动。
    """
    from pet.chat.widgets import ChatComposer

    _app()
    path = tmp_path / "报告.txt"
    path.write_text("x", encoding="utf-8")
    composer = ChatComposer()
    try:
        composer.add_attachments([path])
        chip = composer.attachment_strip.findChild(AttachmentChip)
        assert chip is not None
        # ① 一次 enterEvent 都没发生，删除位就在屏上
        assert chip.remove_button.isHidden() is False, "聊天窗的附件芯片上必须有看得见的删除位"
        # ② 悬停/离开不再改变它
        chip.enterEvent(None)
        assert chip.remove_button.isHidden() is False
        chip.leaveEvent(None)
        assert chip.remove_button.isHidden() is False, "常显的删除位不跟着鼠标消失"
        # ③ 点掉只从列表里去掉
        chip.remove_button.click()
        assert composer.attachment_paths == []
        assert path.is_file(), "移除附件不许动磁盘上的原文件"
    finally:
        composer.hide()
        composer.deleteLater()
        _app().processEvents()


# ------------------------------------------------- 5. 常显之后：行宽 / 滚动 / 发送键
def test_an_always_visible_remove_slot_leaves_the_send_button_inside_the_viewport(tmp_path):
    """每枚芯片多出那 20px 删除位（+6px 间距）之后，有余量的档位仍不该开始滚动。

    判据分两层，因为"不出现横向滚动"只在**一行装得下**的宿主上成立：

    1. **520/700 两档装 1–2 份时一行放得下** ⇒ `hbar.maximum() == 0`（这里余量
       148/328px，即使名字按"反正要滚"档画全也还装得下，所以这条断言不赌布局时机）；
    2. **每一档、每一份数**：托盘宽度只取宿主给的那份（它不许反过来撑宽上游），输入区
       的最小宽不许超过窗口，发送键的可见区域非空且右边界在窗口内。

    窄窗（360/420）装 2 份以上今天就要滚动（改前实测 68/8px，改后 120/60px）：每枚
    芯片固定多 26px，滚动条住在托盘自己的高度里（H0-W39 的兜底），发送键在所有档位
    都没有移动过一格——第 2 层才是不许让步的那一层。
    """
    from pet.chat.widgets import ChatComposer

    _app()
    names = ["报告.txt", "会议纪要 副本.txt", "data.csv", "voices.py", "截图说明.md",
             "很长的附件名字用来撑宽这一行 副本(2).txt"]
    roomy = (520, 700)
    for width in (360, 420, 520, 700):
        for count in (1, 2, 3, 6):
            paths = []
            for name in names[:count]:
                path = tmp_path / f"{width}-{count}-{name}"
                path.write_text("x", encoding="utf-8")
                paths.append(path)
            composer = ChatComposer()
            try:
                composer.add_attachments(paths)
                composer.resize(width, 220)
                composer.show()
                _app().processEvents()
                tray = composer.attachment_strip
                chips = _chips(tray)
                assert len(chips) == count
                send = composer.send
                assert send.visibleRegion().isEmpty() is False, (
                    f"{width}px/{count} 份：发送键落在视口外 {send.geometry()}")
                assert send.geometry().right() <= composer.width(), (
                    f"{width}px/{count} 份：发送键右边界 {send.geometry().right()} 越界")
                # 托盘不撑宽上游：它自己永远不比宿主给的那一列宽
                assert tray.width() <= composer.width()
                assert composer.minimumSizeHint().width() <= width, (
                    f"{width}px/{count} 份：输入区要求至少 "
                    f"{composer.minimumSizeHint().width()}px")
                # 常显的删除位真的在每枚芯片上（不是只有第一枚走了新路）
                assert all(not chip.remove_button.isHidden() for chip in chips)
                if width in roomy and count <= 2:
                    assert tray.scroll.horizontalScrollBar().maximum() == 0, (
                        f"{width}px/{count} 份：还有余量却出现了横向滚动")
            finally:
                composer.hide()
                composer.deleteLater()
                _app().processEvents()
