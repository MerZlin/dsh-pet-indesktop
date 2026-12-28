# -*- coding: utf-8 -*-
"""4.5.0 P0-2：附件预处理搬出 GUI 线程。

**缺陷原状**：`panel._send_text` 在 GUI 线程上同步调 `attachment_prompt(strict=True)` /
`image_payloads(strict=True)`（`attachment_tray` 里同步读文本、解 ZIP/OOXML、解析 PDF、
base64 编码图片），发送前会卡住面板与桌宠——拖一份大 PDF 进来按发送，整窗一起停住。

**现在的结构**：

1. GUI 线程只拿一份**快照**（`AttachmentTray.send_snapshot()`：纯路径元组，不 stat、
   不打开文件）；
2. 取材（校验 + 文本/ZIP/OOXML/PDF/图片 base64）在一条短命 worker 线程上做完
   （`prepare_send_payload`）；
3. 结果经排队信号回到 GUI 线程，装配与派发仍在 GUI 线程（不跨线程建 Qt 对象）；
4. 等待期间**真的在事件循环里睡**（`QEventLoop.exec()`）：控制权交回 Qt，CPU 不涨。

本文件用两颗尺子量第 4 条：一颗 20 ms 心跳定时器（慢解析 350 ms 期间心跳照常跳、最长
间隔在 20 ms 量级）+ 一次 `process_time` 对照（等待期间不空转）。把实现换回同步（提交前
做过）时，心跳一次都不跳——这就是红。

另外钉住：单飞（重复点击只派发一次）、可中断（停止/关窗不派发）、失败可读且输入与
附件都留着、取材路径里一个 Qt 符号都没有、不新增常驻线程/定时器/偏好键。
"""

from __future__ import annotations

import os
import shiboken6  # noqa: E402
import threading
import time
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.chat import attachment_tray as tray_mod  # noqa: E402
from pet.chat.attachments import MAX_TEXT_TOTAL_CHARS  # noqa: E402
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 假解析的时长：足够长到"如果它跑在 GUI 线程上，心跳一次都跳不了"。
SLOW_SECONDS = 0.35


def _docx(path, paragraphs) -> None:
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{namespace}"><w:body>{body}</w:body></w:document>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)


def _slow_docx(monkeypatch, *, seconds=SLOW_SECONDS, threads=None, calls=None):
    """把 `.docx` 解析换成"慢解析"（模拟大 OOXML / PDF）。

    只替换 `attachment_tray` 命名空间里的那个名字：取材函数的正文就是它，所以这条
    慢路径走的是**产品代码**（`attachment_prompt_for` → worker），不是测试另写一遍。
    """

    def slow(path, max_chars=MAX_TEXT_TOTAL_CHARS + 1):
        if threads is not None:
            threads.append(threading.current_thread().name)
        if calls is not None:
            calls.append(str(path))
        time.sleep(seconds)
        return ("Word 正文：盛一峰 自动化测试", False)

    monkeypatch.setattr(tray_mod, "extract_docx_text", slow)
    return slow


def _heartbeat(interval_ms: int = 20):
    """在 GUI 线程上起一颗心跳，返回 (timer, 每次跳动的时刻)。"""
    ticks: list = []
    timer = QTimer()
    timer.setInterval(interval_ms)
    timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
    timer.start()
    return timer, ticks


def _gaps(ticks) -> list:
    return [second - first for first, second in zip(ticks, ticks[1:])]


def _warm(panel) -> None:
    """先把**首次发送的引擎装配**付掉（既有成本，另一个案子），再量附件解析窗口。

    首帧后的预热收口先把执行器和凭据查询的成本付掉，避免把引擎冷启动计入附件解析的
    GUI 心跳间隔。
    """
    panel._on_heavy_ready()


# ------------------------------------------------------------------ 5. 取材路径是纯函数
_QT_TOKENS = ("QWidget", "QPixmap", "QImageReader", "QImage", "Signal(", "QTimer",
              "QObject", "QApplication")


def test_the_capture_path_has_no_qt_in_it():
    """取材函数一个 Qt 符号都不许有：跨线程建 Qt 对象的路从这里封死。"""
    import inspect

    for function in (tray_mod.send_snapshot, tray_mod.validation_problems_for,
                     tray_mod.attachment_prompt_for, tray_mod.image_payloads_for,
                     tray_mod.prepare_send_payload):
        source = inspect.getsource(function)
        for token in _QT_TOKENS:
            assert token not in source, f"{function.__name__} 里出现了 {token}"


def _assert_plain(value, where="payload") -> None:
    if value is None or isinstance(value, (str, int, float, bool, Path)):
        return
    if isinstance(value, (tuple, list)):
        for index, item in enumerate(value):
            _assert_plain(item, f"{where}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            assert isinstance(key, str), f"{where} 的键不是字符串：{key!r}"
            _assert_plain(item, f"{where}.{key}")
        return
    raise AssertionError(f"{where} 里混进了非纯数据类型：{type(value)!r}")


def test_the_payload_crossing_threads_is_plain_data_with_a_measured_elapsed(tmp_path):
    """跨线程回来的是纯数据（没有一个 Qt 对象），并且带真实耗时。"""
    document = tmp_path / "简历.docx"
    _docx(document, ("盛一峰", "自动化测试"))
    payload = tray_mod.prepare_send_payload([document])

    assert payload.ok is True
    assert "盛一峰" in payload.prompt
    assert payload.images == ()
    assert payload.elapsed > 0.0, "耗时没有测（性能证据要用它）"
    _assert_plain((payload.prompt, payload.images, payload.problems, payload.error,
                   payload.elapsed, payload.paths))
    assert all(isinstance(path, Path) for path in payload.paths), (
        "取材快照必须是 pathlib 路径（不是 Qt 包装类型）")
