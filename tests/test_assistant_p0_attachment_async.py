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

from pet.assistant import panel as asst_panel  # noqa: E402
from pet.chat import attachment_tray as tray_mod  # noqa: E402
from pet.chat.attachments import MAX_TEXT_TOTAL_CHARS  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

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


# ------------------------------------------------------------------ 1. 心跳
def test_a_slow_attachment_parse_does_not_block_the_gui_thread(tmp_path, monkeypatch):
    panel, service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        threads: list = []
        _slow_docx(monkeypatch, threads=threads)

        timer, ticks = _heartbeat(20)
        seen: list = []
        # 等待那一刻屏上写着什么（用户看得见的反馈，不是"看起来像卡住了"）
        QTimer.singleShot(120, panel, lambda: seen.append(panel.state_text()))
        panel.set_input_text("看看这份简历")
        started = time.perf_counter()
        panel.send_message()
        elapsed = time.perf_counter() - started
        timer.stop()

        # 这一轮确实把慢解析等完了（否则下面的心跳断言会因为"根本没等"而空转）
        assert elapsed >= SLOW_SECONDS * 0.8, f"没有等到慢解析结束：{elapsed:.3f}s"
        assert service.sent, "等完之后必须真的派发出去"
        content = str(service.sent[-1][0][-1]["content"])
        assert "盛一峰" in content, "取到的正文没有进请求"

        # 解析**不在** GUI 线程上跑
        main_thread = threading.current_thread().name
        assert threads, "慢解析一次都没被调用：用例失去意义"
        assert threads[0] != main_thread
        assert threads[0].startswith("assistant-attach-prepare"), threads[0]

        # 事件循环在慢解析期间照常跑：350 ms / 20 ms 心跳至少 8 次
        assert len(ticks) >= 8, f"解析期间事件循环被挡住了：只跳了 {len(ticks)} 次"
        longest = max(_gaps(ticks))
        assert longest < 0.20, f"GUI 线程最长一次没回到事件循环：{longest * 1000:.0f} ms"
        assert panel.preparing_attachments() is False, "准备任务没有收尾"
        # 等待期间用户看得见一句话（不是"窗口没反应"）
        assert seen and "正在准备附件" in seen[0], f"等待期间状态行说的是：{seen}"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 2. 单飞
def test_a_second_send_while_preparing_starts_nothing_extra(tmp_path, monkeypatch):
    """准备期间再点一次发送：不许起第二条解析，也不许派发第二个回合。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        calls: list = []
        _slow_docx(monkeypatch, calls=calls)

        panel.set_input_text("看看这份简历")
        # 准备进行中再按一次发送（QT 定时器会在等待循环里真的触发）
        QTimer.singleShot(80, panel, panel.send_message)
        panel.send_message()

        assert len(calls) == 1, f"同一份附件被解析了 {len(calls)} 次（单飞闸没生效）"
        assert len(service.sent) == 1, f"派发了 {len(service.sent)} 个回合，只允许一个"
        assert not panel.preparing_attachments()
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 3. 可中断
def test_stopping_while_preparing_drops_the_turn_and_keeps_the_input(tmp_path, monkeypatch):
    """等附件的时候按停止：这一句不发，输入与附件原样留着。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        _slow_docx(monkeypatch)

        panel.set_input_text("看看这份简历")
        QTimer.singleShot(80, panel, panel.stop_message)
        panel.send_message()

        assert service.sent == [], "停止之后不许再派发"
        assert panel.input_text() == "看看这份简历", "输入必须保留"
        assert [path.name for path in panel.attachment_paths] == ["简历.docx"], (
            "附件必须保留")
        assert not panel.preparing_attachments()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_closing_the_window_while_preparing_drops_the_turn(tmp_path, monkeypatch):
    """关窗（确认「停并关闭」）时还在等附件：不把结果投递进一个已经不要它的回合。

    W70：关窗现在**先问一句**（页内确认条，`close_confirm`），所以在等附件的时候点关闭
    只是把条摆在屏上——这里补上用户真的点「停并关闭」那一下，其余判据一条不动。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        panel.show()
        app.processEvents()
        _warm(panel)
        _slow_docx(monkeypatch)

        panel.set_input_text("看看这份简历")

        asked: list = []

        def close_and_confirm() -> None:
            panel.close()
            asked.append(panel.close_confirm.is_open())
            panel.close_confirm.confirm_button.click()

        QTimer.singleShot(80, panel, close_and_confirm)
        panel.send_message()

        assert asked == [True], "忙时点关闭必须先问一句（页内确认条）"
        assert service.sent == [], "关窗之后不许再派发"
        assert panel.isVisible() is False
        assert not panel.preparing_attachments()
    finally:
        if shiboken6.isValid(panel):
            panel.deleteLater()
            _pump_deferred()


# ------------------------------------------------------------------ 4. 失败可读
def test_a_deleted_attachment_blocks_the_turn_and_keeps_everything(tmp_path, monkeypatch):
    """校验之后文件被删掉：本地拒绝发送，原因看得见，输入与附件都还在（worker 侧判据）。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        document.unlink()

        panel.set_input_text("看看这份简历")
        panel.send_message()

        assert service.sent == []
        assert "附件已不存在" in panel.attachment_notice_text()
        assert panel.attachment_notice_is_persistent() is True
        assert panel.input_text() == "看看这份简历"
        assert [path.name for path in panel.attachment_paths] == ["简历.docx"]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_real_broken_docx_is_reported_by_the_worker_path(tmp_path):
    """真的把 `.docx` 改坏（不 monkeypatch 任何东西）：worker 侧的校验给出原因。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        document.write_bytes(b"not a zip")

        panel.set_input_text("看看这份简历")
        panel.send_message()

        assert service.sent == []
        assert "读不了" in panel.attachment_notice_text(), panel.attachment_notice_text()
        assert panel.input_text() == "看看这份简历"
    finally:
        panel.deleteLater()
        _pump_deferred()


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


# ------------------------------------------------------------------ 6. 不新增常驻物
def test_a_send_adds_no_resident_thread_or_preference(tmp_path):
    """发一次带附件的消息：准备线程收干净、配置键不多一个。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        document = tmp_path / "笔记.txt"
        document.write_text("内容", encoding="utf-8")
        panel.add_attachments([document])
        _warm(panel)

        keys_before = set(cfg.data)
        panel.set_input_text("读一下")
        panel.send_message()
        _pump_deferred()

        assert service.sent, "这一轮要真的发出去"
        assert set(cfg.data) == keys_before, "发送路径写入了新的偏好键"
        assert not panel.preparing_attachments()
        import time as _time

        # preparing_attachments() 变 False 到 Python threading 注销线程之间有极短收尾窗口
        deadline = _time.monotonic() + 5.0
        while True:
            leftovers = [thread for thread in threading.enumerate()
                         if thread.name.startswith("assistant-attach-prepare")]
            if not leftovers or _time.monotonic() >= deadline:
                break
            _time.sleep(0.02)
        assert leftovers == [], f"准备线程没有退干净：{leftovers}"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_waiting_for_a_slow_parse_does_not_burn_cpu(tmp_path, monkeypatch):
    """等待期间**不空转**：`process_time` 不随等待时长线性增长。

    这一条是"不新增常驻定时器 / 不占着 CPU 转"的机器判据，也挡住一种很容易写出来的
    退化实现：`while not done: processEvents(...)`（队列空时 `processEvents` 立刻返回，
    那个形状会把一个核烧满——实测 300 ms 的等待烧掉 281 ms CPU）。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        panel.add_attachments([document])
        _warm(panel)
        _slow_docx(monkeypatch, seconds=0.5)

        panel.set_input_text("看看这份简历")
        cpu_before, wall_before = time.process_time(), time.perf_counter()
        panel.send_message()
        cpu = time.process_time() - cpu_before
        wall = time.perf_counter() - wall_before

        assert service.sent, "这一轮要真的发出去"
        assert wall >= 0.45, f"没有等到慢解析结束：{wall:.3f}s"
        # 桌面宠物不能为了等一份附件把一个核烧掉：等待的大头必须是"睡着"。
        assert cpu < wall * 0.5, f"等待期间空转了：cpu={cpu:.3f}s wall={wall:.3f}s"
    finally:
        panel.deleteLater()
        _pump_deferred()
