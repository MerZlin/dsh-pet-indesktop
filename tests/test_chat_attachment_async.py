# -*- coding: utf-8 -*-
"""4.5.0：普通 AI 对话窗的附件取材搬出 GUI 线程。

**缺陷原状**：`pet/chat/widgets.py` 修前在 GUI 线程上同步调
`self.composer.attachment_prompt()` / `self.composer.image_payloads()`
（`pet/chat/attachment_tray.py` 的取材段会真的读文本、解 ZIP/OOXML、解析 PDF、
base64 编码图片），按下发送的那一下整个应用——对话窗、桌宠动画、重绘——一起停住。
助手面板在 4.5.0 P0-2 已经改成"快照 + 短命 worker + 排队信号 + `QEventLoop` 等待"，
普通 AI 对话窗（同一份托盘、同一批纯函数）当时不在允许清单里，这条路径因此留着。

**现在的结构**（与助手面板同一条纪律，同一个取材入口 `attachment_tray` 的纯函数）：

1. GUI 线程只拿一份**快照**（`AttachmentTray.send_snapshot()`：纯路径元组，不 stat、
   不打开文件）；
2. 校验 + 取材整段在一条短命 daemon 线程上做完（`attachment_prepare.chat_send_payload`）；
3. 结果经排队信号回到 GUI 线程（不跨线程建 Qt 对象）；
4. 等待期间**真的在事件循环里睡**（`QEventLoop.exec()`），不是 `while: processEvents`。

本文件用两颗尺子量第 4 条：一颗 20 ms 心跳定时器（慢解析 350 ms 期间心跳照常跳、
最长间隔 20 ms 量级）+ 一次 `process_time` 对照（等待期间不空转）。把实现换回同步
（提交前就是这么写的）时心跳一次都不跳、慢解析跑在 `MainThread` 上——这就是红。

另外钉住：单飞（重复点击只派发一次且不起第二条线程）、关窗收口（迟到结果丢掉）、
失败原因可读且输入与附件都留着、快照语义（等待期间新加的附件属于下一轮）、
不新增常驻线程/定时器/偏好键，以及**经典聊天窗为什么不用改**（它没有附件托盘）。
"""

from __future__ import annotations

import os
import threading
import time
import zipfile
from pathlib import Path

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.helpers.chat_transport import record_requests, send_and_wait, wait_until

from pet.chat import attachment_tray as tray_mod  # noqa: E402
from pet.chat.attachments import MAX_TEXT_TOTAL_CHARS  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 假解析的时长：足够长到"如果它跑在 GUI 线程上，心跳一次都跳不了"。
SLOW_SECONDS = 0.35

#: 本批新增的那条短命线程的名字（测试/探针靠它确认"跑在 worker 上"）。
PREPARE_THREAD = "chat-attach-prepare"


# ------------------------------------------------------------------ 夹具
def _docx(path: Path, paragraphs) -> None:
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{namespace}"><w:body>{body}</w:body></w:document>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)


def _slow_docx(monkeypatch, *, seconds=SLOW_SECONDS, threads=None, calls=None):
    """把 `.docx` 解析换成"慢解析"（模拟大 OOXML / PDF）。

    只替换 `attachment_tray` 命名空间里的那个名字：取材函数的正文就是它，所以这条慢
    路径走的是**产品代码**（`attachment_prompt_for` → worker），不是测试另写一遍。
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


def _watch_validation(monkeypatch, threads) -> None:
    """记录"发送前校验"跑在哪个线程上（它也必须离开 GUI 线程）。"""
    from pet.chat import attachment_prepare as prepare_mod

    real = prepare_mod.validation_problems_for

    def watched(paths):
        threads.append(threading.current_thread().name)
        return real(paths)

    monkeypatch.setattr(prepare_mod, "validation_problems_for", watched)


def _window(tmp_path, monkeypatch, *, sent=None):
    """真对话窗与 worker；只在 provider 端口记录实际请求。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    monkeypatch.setattr("pet.chat.models.SecretStore.available", True)
    monkeypatch.setattr("pet.chat.models.SecretStore.get", lambda self, ref: "test-chat-key")
    window = ChatWindow(Config(tmp_path), "shenshen")
    sent = [] if sent is None else sent
    record_requests(monkeypatch, window, lambda *args: sent.append(args))
    return window, sent


def _retire(window) -> None:
    if shiboken6.isValid(window):
        window.close()
        window.deleteLater()
    app.processEvents()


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


def _pump(seconds: float) -> None:
    """泵真实事件循环（让迟到信号真的被投递，再断言它被丢掉）。"""
    loop = QEventLoop()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        loop.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 10)


def _warm(window, sent) -> None:
    """先把**既有的一次性成本**付掉（第一句的提示词/记忆/压缩闸门），再量附件窗口。

    那些成本与本批无关，却会把心跳的最大间隔拉长，让这条用例读不出"附件解析有没有
    占住 GUI"。纯文字轮：不读任何附件（旧路径的成本就是 0）。
    """
    window.input.setPlainText("先热身一句")
    send_and_wait(window, window.send_message)
    assert len(sent) == 1, "热身那一轮没有派发出去"


def _last_user_content(sent) -> str:
    """一次派发的 messages 里本轮 user 正文（无图片时是 str）。"""
    content = sent[-1][0][-1]["content"]
    if isinstance(content, str):
        return content
    return "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))


# ------------------------------------------------------------------ 1. 心跳
def test_a_slow_attachment_parse_does_not_block_the_gui_thread(tmp_path, monkeypatch):
    window, sent = _window(tmp_path, monkeypatch)
    try:
        document = tmp_path / "简历.docx"
        _docx(document, ("盛一峰",))
        _warm(window, sent)
        window.composer.add_attachments([document])
        assert [path.name for path in window.composer.attachment_paths] == ["简历.docx"]

        threads: list = []
        _slow_docx(monkeypatch, threads=threads)
        checked: list = []
        _watch_validation(monkeypatch, checked)

        timer, ticks = _heartbeat(20)
        seen: list = []
        # 等待那一刻屏上写着什么（用户看得见的反馈，不是"窗口没反应"）
        QTimer.singleShot(120, window, lambda: seen.append(window.status.text()))
        window.input.setPlainText("看看这份简历")
        started = time.perf_counter()
        window.send_message()
        elapsed = time.perf_counter() - started
        timer.stop()
        assert wait_until(lambda: window._active_request_id is None)

        # 这一轮确实把慢解析等完了（否则下面的心跳断言会因为"根本没等"而空转）
        assert elapsed >= SLOW_SECONDS * 0.8, f"没有等到慢解析结束：{elapsed:.3f}s"
        assert len(sent) == 2, "等完之后必须真的派发出去"
        assert "盛一峰" in _last_user_content(sent), "取到的正文没有进请求"

        # 解析**不在** GUI 线程上跑
        main_thread = threading.current_thread().name
        assert threads, "慢解析一次都没被调用：用例失去意义"
        assert threads[0] != main_thread
        assert threads[0] == PREPARE_THREAD, threads[0]
        # 发送前的**校验**同样在 worker 上（不是只有读正文那一步搬走了）
        assert checked, "发送前校验没有被调用：用例失去意义"
        assert checked[0] == PREPARE_THREAD, checked[0]

        # 事件循环在慢解析期间照常跑：350 ms / 20 ms 心跳至少 8 次
        assert len(ticks) >= 8, f"解析期间事件循环被挡住了：只跳了 {len(ticks)} 次"
        # 上限留的是"慢 runner"的余量：同步实现会连续占住 SLOW_SECONDS（350 ms），
        # 本机实测最长间隔 20–22 ms——阈值取 0.7 倍仍能明确区分这两种实现。
        longest = max(_gaps(ticks))
        assert longest < SLOW_SECONDS * 0.7, (
            f"GUI 线程最长一次没回到事件循环：{longest * 1000:.0f} ms")
        assert not window.attachments_preparing(), "准备任务没有收尾"
        # 等待期间用户看得见一句话（不是"窗口没反应"）
        assert seen and "正在准备附件" in seen[0], f"等待期间状态栏说的是：{seen}"
        # 附件与输入在派发之后才交出去：这一轮的内容确实被消费了
        assert window.composer.attachment_paths == []
        assert window.input.toPlainText() == ""
    finally:
        _retire(window)


def test_waiting_for_a_slow_parse_does_not_burn_cpu(tmp_path, monkeypatch):
    """等待期间**不空转**：`process_time` 不随等待时长线性增长。

    这一条挡住一种很容易写出来的退化实现：`while not done: processEvents(...)`
    （队列空时 `processEvents` 立刻返回，那个形状会把一个核烧满）。助手面板实测过
    300 ms 的等待烧掉 281 ms CPU；桌面宠物不能为了等一份附件把一个核烧掉。
    """
    window, sent = _window(tmp_path, monkeypatch)
    try:
        document = tmp_path / "简历.docx"
        _warm(window, sent)
        _docx(document, ("盛一峰",))
        window.composer.add_attachments([document])
        _slow_docx(monkeypatch, seconds=0.5)

        window.input.setPlainText("看看这份简历")
        cpu_before, wall_before = time.process_time(), time.perf_counter()
        window.send_message()
        cpu = time.process_time() - cpu_before
        wall = time.perf_counter() - wall_before
        assert wait_until(lambda: window._active_request_id is None)

        assert len(sent) == 2, "这一轮要真的发出去"
        assert wall >= 0.45, f"没有等到慢解析结束：{wall:.3f}s"
        assert cpu < wall * 0.5, f"等待期间空转了：cpu={cpu:.3f}s wall={wall:.3f}s"
    finally:
        _retire(window)


# ------------------------------------------------------------------ 2. 单飞
def test_a_second_send_while_preparing_starts_nothing_extra(tmp_path, monkeypatch):
    """准备期间再点一次发送：不许起第二条解析，也不许派发第二个回合。"""
    window, sent = _window(tmp_path, monkeypatch)
    try:
        document = tmp_path / "简历.docx"
        _warm(window, sent)
        _docx(document, ("盛一峰",))
        window.composer.add_attachments([document])
        calls: list = []
        _slow_docx(monkeypatch, calls=calls)

        window.input.setPlainText("看看这份简历")
        # 准备进行中再按一次发送（QTimer 会在嵌套的等待循环里真的触发）
        QTimer.singleShot(80, window, window.send_message)
        send_and_wait(window, window.send_message)

        assert len(calls) == 1, f"同一份附件被解析了 {len(calls)} 次（单飞闸没生效）"
        assert len(sent) == 2, f"派发了 {len(sent) - 1} 个回合，只允许一个"
        assert "还在读" in window.composer.hint.text(), (
            f"第二次点击没有如实说原因：{window.composer.hint.text()!r}")
        assert not window.attachments_preparing()
    finally:
        _retire(window)


# ------------------------------------------------------------------ 3. 关窗收口
def test_closing_the_window_while_preparing_drops_the_late_result(tmp_path, monkeypatch):
    """关窗时还在等附件：立刻收手，**迟到的结果一个字都不投**。"""
    window, sent = _window(tmp_path, monkeypatch)
    try:
        document = tmp_path / "简历.docx"
        _warm(window, sent)
        _docx(document, ("盛一峰",))
        window.composer.add_attachments([document])
        calls: list = []
        _slow_docx(monkeypatch, calls=calls)

        window.show()
        app.processEvents()
        window.input.setPlainText("看看这份简历")
        QTimer.singleShot(80, window, window.close)
        send_and_wait(window, window.send_message)

        assert len(sent) == 1, "关窗之后不许再派发"
        assert calls, "慢解析没有真的跑起来：这条用例失去意义"
        # 让 worker 把活干完，再泵一轮事件循环：迟到的排队信号必须被丢掉
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and any(
                thread.name == PREPARE_THREAD for thread in threading.enumerate()):
            time.sleep(0.01)
        _pump(0.3)
        assert len(sent) == 1, "迟到的取材结果被投进了一个已经不要它的回合"
    finally:
        _retire(window)


# ------------------------------------------------------------------ 4. 失败可读
def test_a_deleted_attachment_blocks_the_turn_and_keeps_everything(tmp_path, monkeypatch):
    """校验在 worker 上做：文件被删掉 → 本地拒绝发送，原因看得见，输入与附件都留着。"""
    window, sent = _window(tmp_path, monkeypatch)
    try:
        document = tmp_path / "简历.docx"
        _warm(window, sent)
        _docx(document, ("盛一峰",))
        window.composer.add_attachments([document])
        document.unlink()

        window.input.setPlainText("看看这份简历")
        send_and_wait(window, window.send_message)

        assert len(sent) == 1, "附件没了不许发出去"
        assert "附件已不存在" in window.composer.hint.text(), (
            f"原因没有上屏：{window.composer.hint.text()!r}")
        assert window.input.toPlainText() == "看看这份简历"
        assert [path.name for path in window.composer.attachment_paths] == ["简历.docx"]
        assert not window.attachments_preparing()
    finally:
        _retire(window)


def test_a_real_broken_docx_is_reported_by_the_worker_path(tmp_path, monkeypatch):
    """真的把 `.docx` 改坏（不 monkeypatch 任何东西）：worker 侧给出原因，且不发。"""
    window, sent = _window(tmp_path, monkeypatch)
    try:
        document = tmp_path / "简历.docx"
        _warm(window, sent)
        _docx(document, ("盛一峰",))
        window.composer.add_attachments([document])
        document.write_bytes(b"not a zip")

        window.input.setPlainText("看看这份简历")
        send_and_wait(window, window.send_message)

        assert len(sent) == 1
        assert "读不了" in window.composer.hint.text(), window.composer.hint.text()
        assert window.input.toPlainText() == "看看这份简历"
        assert [path.name for path in window.composer.attachment_paths] == ["简历.docx"]
    finally:
        _retire(window)


# ------------------------------------------------------------------ 5. 快照语义
def test_attachments_added_while_preparing_belong_to_the_next_turn(tmp_path, monkeypatch):
    """等待期间新加的附件**不属于**这一轮：它留在托盘里，等下一句。

    快照是刻意的（`send_snapshot`）：worker 拿到的是"用户按下发送那一刻的附件集合"。
    这条也钉住"发送成功只把这一轮真正交出去的那些附件从托盘里摘掉"——旧实现是
    `clear_attachments()` 一刀清空，等待期间新加的文件会被静默吞掉。
    """
    window, sent = _window(tmp_path, monkeypatch)
    try:
        document = tmp_path / "简历.docx"
        _warm(window, sent)
        _docx(document, ("盛一峰",))
        window.composer.add_attachments([document])
        _slow_docx(monkeypatch, seconds=0.3)

        late = tmp_path / "late.txt"
        late.write_text("这一句之后才加进来的", encoding="utf-8")
        QTimer.singleShot(80, window, lambda: window.composer.add_attachments([late]))

        window.input.setPlainText("看看这份简历")
        send_and_wait(window, window.send_message)

        assert len(sent) == 2, "这一轮要真的发出去"
        body = _last_user_content(sent)
        assert "盛一峰" in body
        assert "这一句之后才加进来的" not in body, "等待期间新加的附件混进了这一轮"
        assert [path.name for path in window.composer.attachment_paths] == ["late.txt"], (
            "托盘里应当只剩下一句要用的那份附件")
    finally:
        _retire(window)


# ------------------------------------------------------------------ 6. 旧口径不变
def test_an_oversized_text_attachment_still_sends_with_a_truncation_note(tmp_path, monkeypatch):
    """**超预算不等于失败**：一份 20 万字符以上的日志照旧"收下 + 截断说明"发出去。

    添加口对"单独一份就超预算"的文件是**收下并说明会截断**（拒绝会让用户一个字都发不
    出去），所以发送口也不许把它变成硬失败。这条钉住普通 AI 对话窗沿用的是**非严格**
    取材口径：`attachment_prompt_for(strict=False)`。
    """
    window, sent = _window(tmp_path, monkeypatch)
    try:
        big = tmp_path / "大日志.txt"
        _warm(window, sent)
        big.write_text("x" * (MAX_TEXT_TOTAL_CHARS + 10), encoding="utf-8")
        window.composer.add_attachments([big])
        assert [path.name for path in window.composer.attachment_paths] == ["大日志.txt"]

        window.input.setPlainText("读一下这份日志")
        send_and_wait(window, window.send_message)

        assert len(sent) == 2, "超预算的文本附件不许被拦成硬失败"
        body = _last_user_content(sent)
        assert "x" * 1000 in body, "正文没有进请求"
        assert "已截断" in body, "截断没有说明（旧口径是把原因写进正文）"
    finally:
        _retire(window)


# ------------------------------------------------------------------ 7. 不新增常驻物
def test_a_send_adds_no_resident_thread_timer_or_preference(tmp_path, monkeypatch):
    """发一次带附件的消息：准备线程收干净、配置键不多一个、不留常驻定时器。"""
    window, sent = _window(tmp_path, monkeypatch)
    try:
        _warm(window, sent)
        document = tmp_path / "笔记.txt"
        document.write_text("内容", encoding="utf-8")
        window.composer.add_attachments([document])

        keys_before = set(window.config.data)
        window.input.setPlainText("读一下")
        send_and_wait(window, window.send_message)
        _pump(0.05)

        assert len(sent) == 2, "这一轮要真的发出去"
        assert set(window.config.data) == keys_before, "发送路径写入了新的偏好键"
        assert not window.attachments_preparing()
        leftovers = [thread for thread in threading.enumerate()
                     if thread.name == PREPARE_THREAD]
        assert leftovers == [], f"准备线程没有退干净：{leftovers}"
        # 超时兜底是**一次性**定时器（每次发送一个、跑完就停），不是常驻定时器
        known = {window._typewriter_timer, window._follow_reposition_timer}
        resident = [timer for timer in window.findChildren(QTimer)
                    if timer.isActive() and timer not in known]
        assert resident == [], f"窗口上留下了常驻定时器：{resident}"
    finally:
        _retire(window)


# ------------------------------------------------------------------ 8. 取材是纯数据
_QT_TOKENS = ("QWidget", "QPixmap", "QImage", "Signal(", "QTimer", "QObject",
              "QApplication", "QEventLoop")


def test_the_chat_capture_path_is_plain_data_with_a_measured_elapsed(tmp_path):
    """跨线程回来的是纯数据（没有一个 Qt 对象），并且带真实耗时。"""
    from pet.chat import attachment_prepare

    document = tmp_path / "简历.docx"
    _docx(document, ("盛一峰", "自动化测试"))
    payload = attachment_prepare.chat_send_payload([document])

    assert payload.ok is True
    assert "盛一峰" in payload.prompt
    assert payload.images == ()
    assert payload.notices == ()
    assert payload.elapsed > 0.0, "耗时没有测（性能证据要用它）"
    assert isinstance(payload.paths, tuple)
    assert all(isinstance(path, Path) for path in payload.paths), (
        "取材快照必须是 pathlib 路径（不是 Qt 包装类型）")


def test_the_capture_function_has_no_qt_in_it():
    """取材函数一个 Qt 符号都不许有：跨线程建 Qt 对象的路从这里封死。"""
    import inspect

    from pet.chat import attachment_prepare

    source = inspect.getsource(attachment_prepare.chat_send_payload)
    for token in _QT_TOKENS:
        assert token not in source, f"chat_send_payload 里出现了 {token}"


def test_the_window_never_reads_attachments_on_the_gui_thread():
    """结构性守卫：`widgets.py` 的发送路径里不再有"GUI 线程直接取材"的调用。"""
    source = (Path(__file__).resolve().parents[1] / "pet" / "chat" / "widgets.py").read_text(
        encoding="utf-8")
    for forbidden in ("self.composer.attachment_prompt(", "self.composer.image_payloads("):
        assert forbidden not in source, (
            f"GUI 线程又在同步取材了：{forbidden} —— 取材必须走 attachment_prepare 的 worker")


# ------------------------------------------------------------------ 9. 为什么只改一条
def test_the_classic_window_has_no_attachment_capture_path():
    """经典聊天窗（`legacy_widgets.py`）**没有附件托盘**，所以它没有这条同步取材路径。

    它的 composer 只有输入框 + 发送键；`send_message` 里 `text` 就是请求正文，没有
    `attachment_prompt()` / `image_payloads()` 可调。这不是"漏改另一条路径"，而是
    那条路径上根本没有附件可读——本用例把它钉成事实，免得以后有人只看文件名就以为
    本批少改了一处。
    """
    import inspect

    from pet.chat import legacy_widgets

    composer = legacy_widgets.ChatComposer()
    try:
        assert not hasattr(composer, "attachment_paths")
        assert not hasattr(composer, "add_attachments")
        assert not hasattr(composer, "attachment_prompt")
        assert not hasattr(composer, "image_payloads")
        source = inspect.getsource(legacy_widgets.ChatWindow.send_message)
        for forbidden in ("attachment_prompt", "image_payloads", "attachment_paths"):
            assert forbidden not in source
    finally:
        composer.deleteLater()

    # 现代窗的那两条转发方法还在（既有调用点/测试直接用它们），但窗口不再走它们
    from pet.chat.widgets import ChatComposer

    assert hasattr(ChatComposer, "attachment_prompt")
    assert hasattr(ChatComposer, "image_payloads")
