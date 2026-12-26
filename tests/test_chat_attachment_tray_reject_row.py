# -*- coding: utf-8 -*-
"""一批附件里含被拒项时，附件行塌成 2px 且不恢复（2026-11-17 H0-W61）。

现场（`D:/dsh-pet-4.5/evidence/45/H0-W60-UI-REVIEW-2026-11-17.md` §3 第 1 条）：
已经挂着 3 份附件时再拖进 8 份，其中 1 份被拒（"附件最多 10 个"）——附件行高度从 58
掉到 **2** 并停在那里：那 10 份附件在屏上看不见、也点不到移除位，可发送时照样被带
出去。`resize()` 或删掉一份之后才回到 58，说明"2px"这一份算错了的高度被当成了真值。

根因（两条叠加，都在 `pet/chat/attachment_tray.py`）：

1. `refresh()` 把芯片先建在**托盘**上，再由 `attachment_layout.addWidget()` 过继给
   `strip`。`QWidget.setParent()` 会让控件变回隐藏，Qt 重新 show 它是**延迟到下一轮
   事件循环**的（`_q_showIfNotHidden`）；而 `QBoxLayout.sizeHint()` 会**跳过隐藏项**
   （`QWidgetItem.isEmpty()`）⇒ 那一刻 `strip.sizeHint()` 只剩布局内边距，正好 **2px**；
2. 宿主收到 `notice()`（被拒原因）当场显示提示行 → 布局重排 → `resizeEvent` →
   `apply_name_floor()` → `_sync_strip_height()` 又按同一份 2px 钉了一次固定高度。
   全通过的那一批没有第二次重排，芯片在下一轮事件循环显形后自己回到 58——所以只有
   **含被拒项**的批次烂在屏上。

本文件钉住三件事：

1. 一批刚加进来，行高与芯片**当场**就是对的（不等下一轮事件循环）；
2. 混合批（含被拒项）的行高与全通过批逐像素一致，芯片没有被裁到看不见；
3. 被拒项有**可见的一行说明**——不能只发个信号就让它静默消失。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget  # noqa: E402

from pet.chat.attachment_tray import AttachmentChip, AttachmentTray  # noqa: E402

#: 附件上限（`pet/chat/attachments.py::MAX_ATTACHMENTS`）：第 11 份一定被拒。
CAP = 10


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _settle() -> None:
    """把排队的布局/显隐事件跑完（真桌面上就是"这一帧过去了"）。"""
    for _ in range(3):
        _app().processEvents()


def _files(root: Path, count: int, start: int = 0) -> list[Path]:
    root.mkdir(parents=True, exist_ok=True)
    paths = []
    for index in range(start, start + count):
        path = root / f"file{index}.txt"
        path.write_text("hello", encoding="utf-8")
        paths.append(path)
    return paths


def _chips(tray: AttachmentTray) -> list[AttachmentChip]:
    """托盘布局里**当前**的芯片（`refresh()` 的旧芯片只是 deleteLater，别扫全树）。"""
    layout = tray.attachment_layout
    widgets = (layout.itemAt(index).widget() for index in range(layout.count()))
    return [widget for widget in widgets if isinstance(widget, AttachmentChip)]


def _hosted_tray(width: int = 520) -> tuple[QWidget, AttachmentTray]:
    _app()
    host = QWidget()
    host.resize(width, 280)
    column = QVBoxLayout(host)
    tray = AttachmentTray(host)
    column.addWidget(tray)
    column.addStretch(1)
    host.show()
    _settle()
    return host, tray


def _row_heights(tray: AttachmentTray) -> tuple[int, int]:
    """`(滚动区固定高, 芯片行自己要多高)`——前者塌了这台就看不见芯片了。"""
    return tray.scroll.minimumHeight(), tray.strip.sizeHint().height()


# ------------------------------------------------- 1. 加完当场就对（不等下一轮事件循环）
def test_a_batch_is_measured_the_moment_it_lands_not_one_event_loop_later(tmp_path):
    """`refresh()` 之后**不等** `processEvents()`，行高就必须已经算对。

    这一条钉的是根因本身：芯片经 `setParent()` 过继后会被 Qt 隐藏到下一轮事件循环，
    而 `QBoxLayout.sizeHint()` 跳过隐藏项 ⇒ 那时行高只剩内边距 2px。只要有人在这个
    窗口里读高度（宿主的 `notice` 处理就是），2px 就会被钉成固定高度。
    """
    host, tray = _hosted_tray()
    try:
        tray.add_attachments(_files(tmp_path, 3))
        _settle()
        tray.add_attachments(_files(tmp_path, 3, start=3))  # 不 settle：当场量

        chips = _chips(tray)
        assert len(chips) == 6
        assert [chip.isHidden() for chip in chips] == [False] * 6, (
            "芯片在这一刻还是隐藏的：布局会跳过它们，行高于是只剩内边距")
        scroll_height, strip_height = _row_heights(tray)
        assert strip_height > len(chips), (
            f"六份芯片排成一行却只报 {strip_height}px 高（内边距 2px 的形状）")
        assert scroll_height >= strip_height, (
            f"滚动区固定高 {scroll_height}px 装不下 {strip_height}px 的芯片行")
    finally:
        host.hide()
        host.deleteLater()
        _settle()


# ------------------------------------------------- 2. 混合批的行高与全通过批一致
def test_a_batch_with_a_rejected_item_keeps_the_row_height_of_a_clean_batch(tmp_path):
    """H0-W60 的三组实测：一次加 10 / 3 再加 7 / **3 再加 8（1 项被拒）**。

    前两组 58，第三组 2。这里不写死像素（字体与 QSS 会变），只钉**三者一致**：
    被拒项不许改变"这一行有多高"。宿主用真的助手面板——它的 `notice` 处理会当场
    显示提示行（正是触发第二次重排的那条路）。
    """
    from tests.test_assistant_panel import _panel, _pump_deferred

    rows = {}
    for label, batch in (
        ("one-shot-10", None),      # 一次加 10
        ("3-then-7", 7),            # 3 再加 7（全通过）
        ("3-then-8-1-rejected", 8),  # 3 再加 8（1 项被超限拒收）
    ):
        panel, _service, _cfg = _panel(tmp_path / label)
        try:
            panel.resize(720, 520)
            panel.show()
            _settle()
            tray = panel.attachments
            if batch is None:
                tray.add_attachments(_files(tmp_path / label, CAP))
            else:
                tray.add_attachments(_files(tmp_path / label, 3))
                _settle()
                tray.add_attachments(_files(tmp_path / label, batch, start=3))
            _settle()
            rows[label] = (_row_heights(tray),
                           len(tray.attachment_paths),
                           [chip.isVisible() for chip in _chips(tray)])
        finally:
            panel.deleteLater()
            _pump_deferred()

    clean = rows["3-then-7"]
    mixed = rows["3-then-8-1-rejected"]
    assert clean[0] == rows["one-shot-10"][0], (
        f"全通过的两组行高已经不一致：{clean[0]} vs {rows['one-shot-10'][0]}")
    assert mixed[1] == CAP, f"这批应有 {CAP} 份附件落地，实际 {mixed[1]}"
    assert mixed[0] == clean[0], (
        f"含被拒项那一批的行高 {mixed[0]} 与全通过批 {clean[0]} 不一致"
        f"（滚动区固定高 / 芯片行高）")
    assert all(mixed[2]), f"有芯片在屏上不可见：{mixed[2]}"


# ------------------------------------------------- 3. 说明行不向宿主多要宽度
def test_the_rejection_line_demands_no_width_of_its_own(tmp_path):
    """说明行的**全文**比窄宿主宽得多（500+ px），但它一个像素都不许向宿主多要。

    这一条接着 `tests/test_chat_attachment_tray_width.py` 的纪律：托盘宽度永远只取宿主
    给的那份，否则上游那一行（发送按钮）会被挤出视口。做法是横向 `Ignored` 策略 + 屏上
    按像素省略 + 全文留在 tooltip/accessibleName 里，所以断言三件事：全文确实更宽、
    策略是 `Ignored`、托盘的最小宽仍然是 0。
    """
    from PySide6.QtWidgets import QSizePolicy

    host, tray = _hosted_tray(width=280)
    try:
        tray.add_attachments(_files(tmp_path, 3))
        _settle()
        tray.add_attachments(_files(tmp_path, CAP, start=3))  # 7 收下、3 被拒
        _settle()
        note = tray.rejected_note
        assert note.isVisible() is True
        full = tray.rejected_note_text()
        assert note.fontMetrics().horizontalAdvance(full) > 280, (
            "这一档的说明行全文本来就该比宿主宽，否则这条断言证明不了什么")
        assert note.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Ignored
        assert note.text() != full and note.text().endswith("…"), (
            f"屏上那份没有省略：{note.text()!r}")
        assert tray.minimumSizeHint().width() == 0, (
            f"托盘向宿主要了 {tray.minimumSizeHint().width()}px 的最小宽（只许要 0）")
        assert tray.width() <= 280
    finally:
        host.hide()
        host.deleteLater()
        _settle()


# ------------------------------------------------- 4. 被拒项必须有一行看得见的说明
def test_a_rejected_item_leaves_a_visible_line_instead_of_vanishing(tmp_path):
    """被拒项只发 `notice` 信号是不够的：宿主那条提示会消失，附件行却像"都收下了"。

    托盘自己留一行说明（"1 个附件没有被接收：…"），并把它算进自己的高度里；全通过
    的那一批不许有这一行（否则那行就成了噪音）。
    """
    host, tray = _hosted_tray()
    try:
        tray.add_attachments(_files(tmp_path, 3))
        _settle()
        assert tray.rejected_note.isVisible() is False, "没有项被拒时不该留说明行"

        tray.add_attachments(_files(tmp_path, CAP, start=3))  # 3 已有 + 10 → 7 收下、3 被拒
        _settle()
        note = tray.rejected_note
        assert note.isVisible() is True, "被拒项没有任何可见说明（静默消失）"
        text = tray.rejected_note_text()
        assert text.startswith("3 个附件没有被接收"), (
            f"说明行没有说清有几项没被接收：{text!r}")
        assert note.text(), "说明行是空的"
        assert note.toolTip(), "说明行被省略之后没有留下全文的出处"
        assert len(tray.attachment_paths) == CAP
        # 行高仍然按"有附件"那一档，说明行另算——不许把芯片行压回去
        scroll_height, strip_height = _row_heights(tray)
        assert scroll_height >= strip_height
    finally:
        host.hide()
        host.deleteLater()
        _settle()


def test_the_rejection_line_never_widens_the_tray(tmp_path):
    """说明行与滚动条同一个纪律：住在托盘**自己的**高度里，宽度仍旧只取宿主给的那份。

    托盘一旦开始向宿主多要宽，上游那一行（发送按钮）就会被挤出视口——那是本模块另一条
    已经钉死的边界（`tests/test_chat_attachment_tray_width.py`）。所以这行按托盘宽省略，
    全文留在 tooltip 里。
    """
    host, tray = _hosted_tray(width=280)
    try:
        tray.add_attachments(_files(tmp_path, 3))
        _settle()
        tray.add_attachments(_files(tmp_path, CAP, start=3))  # 7 收下、3 被拒
        _settle()
        assert tray.rejected_note.isVisible() is True
        assert tray.minimumSizeHint().width() <= 280, (
            f"说明行把托盘的最小宽度顶到 {tray.minimumSizeHint().width()}px（宿主 280px）")
        assert tray.width() <= 280
        assert tray.rejected_note.text().endswith("…"), (
            f"窄托盘里的说明行没有省略：{tray.rejected_note.text()!r}")
        assert len(tray.rejected_note.toolTip()) > len(tray.rejected_note.text())
    finally:
        host.hide()
        host.deleteLater()
        _settle()


def test_the_rejection_line_goes_away_with_the_batch_it_belongs_to(tmp_path):
    """清空/换一批之后，那一行说明不许留着骗人。"""
    host, tray = _hosted_tray()
    try:
        tray.add_attachments(_files(tmp_path, CAP))
        _settle()
        tray.add_attachments(_files(tmp_path, 3, start=CAP))  # 全部被拒
        _settle()
        assert tray.rejected_note.isVisible() is True, "全被拒也得说出来"

        tray.clear_attachments()
        _settle()
        assert tray.rejected_note.isVisible() is False
        assert tray.rejected_note_text() == ""
    finally:
        host.hide()
        host.deleteLater()
        _settle()
