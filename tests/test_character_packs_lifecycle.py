# -*- coding: utf-8 -*-
"""B4：下载任务的关窗生命周期——真取消、有界等待、``timed_out`` 如实记账。

现象（改前）：下载跑在 daemon 线程里，关掉设置窗既不取消也没人等它——worker 继续
往 ``.part`` 写，下完还会 ``install_part`` 并 emit 到已经析构的卡片上（``RuntimeError``
被吞掉），用户看到的是"关窗之后素材自己变了"。设置进程退出时更是直接砍在写盘/改名
中间。

这里用**真 socket 上的慢速服务端**证明三件事：关窗真的会把下载停掉（半成品保留）、
等待是有界的、到点没停下来的任务被记成 ``timed_out`` 而不是"已完成"。
"""

from __future__ import annotations

import hashlib
import http.server
import json
import logging
import threading
import time

import pytest
from PySide6.QtCore import QObject, Signal

from pet import character_packs_page as page
from pet import pack_download as pd

_TOTAL = 8 * 1024 * 1024          # 声明 4 MiB，服务端慢慢喂
_SHA = hashlib.sha256(b"x").hexdigest()


# ---------------------------------------------------------------- 慢速服务端

class _Slow(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    sent: int = 0
    stop: threading.Event | None = None
    enough: threading.Event | None = None
    hits: int = 0

    def do_GET(self):  # noqa: N802
        type(self).hits += 1
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(_TOTAL))
        self.end_headers()
        block = b"\0" * (64 * 1024)
        try:
            while type(self).sent < _TOTAL:
                if type(self).stop is not None and type(self).stop.is_set():
                    return
                self.wfile.write(block)
                self.wfile.flush()
                type(self).sent += len(block)
                if type(self).enough is not None and type(self).sent >= 1536 * 1024:
                    type(self).enough.set()
                time.sleep(0.02)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def log_message(self, *args):
        return


class _SlowServer:
    def __init__(self) -> None:
        _Slow.sent = 0
        _Slow.hits = 0
        _Slow.stop = threading.Event()
        _Slow.enough = threading.Event()
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Slow)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/core.zip"

    def wait_for_traffic(self, timeout: float = 10.0) -> bool:
        return _Slow.enough.wait(timeout)

    @property
    def hits(self) -> int:
        return _Slow.hits

    def stop(self) -> None:
        _Slow.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5.0)


@pytest.fixture
def slow_server():
    server = _SlowServer()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    return app


def _part(server) -> pd.Part:
    return pd.Part(name="core", urls=(server.url(),), bytes=_TOTAL, sha256=_SHA)


# ---------------------------------------------------------------- 台账本身

def test_shutdown_cancels_and_wait_is_bounded():
    jobs = page._DownloadJobs()
    flag = threading.Event()
    released = threading.Event()

    def stubborn():
        # 故意不理会 cancel：模拟"卡在写盘/校验里"的任务
        released.wait(5.0)

    thread = threading.Thread(target=stubborn, daemon=True, name="stubborn")
    thread.start()
    jobs.track("stubborn", thread, flag.set)
    try:
        report = jobs.shutdown(timeout=0.2)
    finally:
        released.set()
        thread.join(5.0)
    assert flag.is_set() is True, "shutdown 必须先发取消信号"
    assert report["total"] == 1, report
    assert report["cancelled"] == 1, report
    assert report["finished"] == 0, report
    assert report["timed_out"] == 1, report
    assert jobs.report == report, "台账必须留在对象上（关窗后还能读到）"
    assert jobs.shutdown(timeout=0.2) == report, "重复收口返回同一份台账"


def test_shutdown_records_a_warning_when_a_job_times_out(caplog):
    jobs = page._DownloadJobs()
    released = threading.Event()
    thread = threading.Thread(target=lambda: released.wait(5.0), daemon=True)
    thread.start()
    jobs.track("slow", thread, lambda: None)
    try:
        with caplog.at_level(logging.WARNING, logger=page.__name__):
            report = jobs.shutdown(timeout=0.1)
    finally:
        released.set()
        thread.join(5.0)
    assert report["timed_out"] == 1, report
    messages = [record.getMessage() for record in caplog.records]
    assert any("timed_out" in message for message in messages), messages


def test_shutdown_waits_for_a_cooperative_job():
    jobs = page._DownloadJobs()
    done = threading.Event()
    thread = threading.Thread(target=done.wait, daemon=True)
    thread.start()

    def cancel():
        done.set()

    jobs.track("cooperative", thread, cancel)
    report = jobs.shutdown(timeout=2.0)
    assert report == {"total": 1, "cancelled": 1, "finished": 1,
                      "timed_out": 0, "timeout": 2.0}, report
    assert jobs.active() == (), "收尾完成的任务必须从台账里摘掉"


# ---------------------------------------------------------------- 关窗真的会停

def test_closing_the_window_cancels_the_download_and_keeps_the_partial(
        qapp, tmp_path, slow_server):
    """真 socket：慢速下载进行中关窗 → 取消、有界等待、半成品保留、不假装完成。"""
    jobs = page._DownloadJobs()
    target = tmp_path / "packs"
    target.mkdir()
    downloader = page._Downloader(_part(slow_server), target, None, jobs=jobs)
    finished_signals: list = []
    downloader.done.connect(lambda text, ok: finished_signals.append((text, ok)))
    try:
        downloader._start()
        assert slow_server.wait_for_traffic(10.0), "服务端没看到下载流量"
        worker = downloader._thread
        assert worker is not None and worker.is_alive()
        report = jobs.shutdown(timeout=3.0)
        assert report["total"] == 1, report
        assert report["finished"] == 1, report
        assert report["timed_out"] == 0, report
        assert not worker.is_alive(), "取消之后 worker 必须真的退出"
        partial = target / "core.part"
        assert partial.is_file(), "取消后必须保留半成品（下次续传）"
        assert 0 < partial.stat().st_size < _TOTAL, partial.stat().st_size
        assert not (target / "core").exists(), "取消不许产出正式文件"
        qapp.processEvents()
        assert all(ok is False for _text, ok in finished_signals), finished_signals
        assert not any(ok for _text, ok in finished_signals), "取消不许被当成完成"
    finally:
        downloader.wait(5.0)


def test_the_wait_is_bounded_when_a_job_ignores_cancel(qapp, tmp_path, monkeypatch,
                                                       slow_server):
    """任务卡在 socket 读里时：等待有界、如实记 timed_out，不静默等待也不假完成。"""
    jobs = page._DownloadJobs()
    target = tmp_path / "packs"
    target.mkdir()
    downloader = page._Downloader(_part(slow_server), target, None, jobs=jobs)
    # 真实下载要读满 1 MiB 才看一次取消；这里把"检查取消"这一步钉成永远看不到
    # 取消（等价于用户关窗时 worker 正卡在一次阻塞读里），证明等待是有界的。
    monkeypatch.setattr(page._Downloader, "cancel", lambda self: None)
    try:
        downloader._start()
        assert slow_server.wait_for_traffic(10.0), "服务端没看到下载流量"
        started = time.monotonic()
        report = jobs.shutdown(timeout=0.3)
        elapsed = time.monotonic() - started
        assert elapsed < 3.0, elapsed
        assert report["timed_out"] == 1, report
        assert report["finished"] == 0, report
        assert jobs.active() == ("pack-dl-core",), jobs.active()
    finally:
        downloader._cancel = True          # monkeypatch 在用例结束时自动还原
        downloader.wait(10.0)


# ---------------------------------------------------------------- 接线

class _Dialog(QObject):
    finished = Signal(int)

    def __init__(self):
        super().__init__()
        self.config = None


def test_the_page_binds_its_downloads_to_the_window_close(qapp, tmp_path, monkeypatch):
    """页面装配时把台账接到对话框的 ``finished``（accept/reject/X/Esc 都会走它）。"""
    monkeypatch.setenv("PET_PACK_DIR", str(tmp_path))
    monkeypatch.setattr(page, "_registry_parts", lambda url: [])
    dialog = _Dialog()
    widget = page.build_content(dialog)
    try:
        jobs = widget.download_jobs
        assert isinstance(jobs, page._DownloadJobs)
        assert jobs.report is None, "还没关窗就不该有收口台账"
        dialog.finished.emit(0)
        assert jobs.report is not None, "关窗必须收口下载任务"
        assert jobs.report["total"] == 0, jobs.report
    finally:
        widget.deleteLater()
        qapp.processEvents()


def test_without_a_dialog_the_page_still_has_a_registry(qapp, tmp_path, monkeypatch):
    """``build_section()``（没有对话框句柄）也必须有台账：退到 ``destroyed`` 收口。"""
    monkeypatch.setenv("PET_PACK_DIR", str(tmp_path))
    monkeypatch.setattr(page, "_registry_parts", lambda url: [])
    widget = page.build_content(None)
    try:
        assert isinstance(widget.download_jobs, page._DownloadJobs)
    finally:
        widget.deleteLater()
        qapp.processEvents()
