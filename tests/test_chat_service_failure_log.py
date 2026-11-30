# -*- coding: utf-8 -*-
"""#452 第 3 点唯一守卫：模型请求失败要留下**可查且不含秘密**的一条 WARNING。

报告者的处境：界面说「请求失败」，日志里什么都没有，真实 401 查不到。状态码本身
没有失真（``ProviderError`` 保留真实码、``str(exc)`` 上屏照旧），缺的是失败事实
的落点。本用例钉住三件事：

1. provider 抛错时 ``pet.chat.service`` 恰好留一条 WARNING，含 HTTP 状态码、
   服务商标识与异常类型；
2. 那一行**不含**服务端正文（正文里可能有 key 片段）——脱敏是日志的职责，
   界面文案仍按 ``str(exc)`` 保留真实原因；
3. 用户停止不是失败：取消路径一条失败日志都不许有。

时序纪律：worker 是线程，等的是信号（事件循环轮询 + 宽预算），不猜时序。
"""
from __future__ import annotations

import logging
import time

import pytest
from PySide6.QtWidgets import QApplication

from pet.chat.models import ProviderConfig
from pet.chat.providers import FAILURE_NETWORK, ProviderError
from pet.chat.service import ChatService

#: 假的秘密片段：服务端正文里可能夹带 key 尾巴，日志绝不能把它抄出去。
SECRET = "sk-live-SHOULD-NOT-BE-LOGGED"
CONFIG = ProviderConfig(
    provider_id="test-provider", name="test", base_url="http://invalid", model="test")


def _qapp():
    return QApplication.instance() or QApplication([])


def _pump_until(predicate, timeout: float = 10.0) -> bool:
    app = _qapp()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


class _RaisingProvider:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def stream(self, _messages, _config, _cancel):
        raise self.exc
        yield ""  # 生成器：异常在第一次 next() 时抛出，由 worker 转成 failed 信号


def _service_warnings(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


def _run_failed_request(caplog, exc: Exception) -> str:
    """把一次失败请求跑完，返回 ``failed`` 信号上屏的那段文本。"""
    caplog.set_level(logging.WARNING, logger="pet.chat.service")
    service = ChatService(provider=_RaisingProvider(exc))
    errors: list[str] = []
    service.error.connect(lambda _rid, text: errors.append(text))
    service.send([], CONFIG)
    assert _pump_until(lambda: bool(errors)), "前提：失败信号必须真的投递到前端"
    return errors[0]


def test_a_provider_failure_leaves_one_secret_free_warning(caplog):
    """真实 401：一条 WARNING 说清 status/provider/异常类型，且不抄服务端正文。"""
    _qapp()
    text = _run_failed_request(
        caplog, ProviderError(f"鉴权失败（key={SECRET}）", 401))

    records = _service_warnings(caplog)
    assert len(records) == 1, f"失败事实必须恰好记一条 WARNING（实际 {[r.getMessage() for r in records]}）"
    line = records[0].getMessage()
    assert "HTTP 401" in line, f"日志必须带真实状态码（实际 {line!r}）"
    assert "test-provider" in line, f"日志必须能看出是哪家服务商（实际 {line!r}）"
    assert "ProviderError" in line, f"日志必须带异常类型（实际 {line!r}）"
    assert SECRET not in line, f"日志不许回显服务端正文/凭据片段（实际 {line!r}）"
    assert "550" not in line, "本仓不许合成 550 之类的假错误码"

    # 界面文案照旧：真实状态码与服务端原话都在（只有日志脱敏）。
    assert "401" in text
    assert SECRET in text


def test_a_network_failure_is_logged_as_a_classification_not_a_status(caplog):
    """没有 HTTP 码的失败同样留一条：分类（网络连不上）+ 异常类型，仍然不带正文。"""
    _qapp()
    _run_failed_request(caplog, OSError(f"网络断了 {SECRET}"))

    records = _service_warnings(caplog)
    assert len(records) == 1, f"失败事实必须恰好记一条 WARNING（实际 {len(records)} 条）"
    line = records[0].getMessage()
    assert FAILURE_NETWORK in line, f"日志必须带失败分类（实际 {line!r}）"
    assert "OSError" in line, f"日志必须带异常类型（实际 {line!r}）"
    assert "test-provider" in line
    assert SECRET not in line


def test_a_user_stop_is_not_a_failure_and_logs_nothing(caplog):
    """用户停下不是失败：取消路径不许被写成 provider 失败（否则日志里全是假故障）。"""
    import threading

    _qapp()
    caplog.set_level(logging.WARNING, logger="pet.chat.service")

    class _BlockingProvider:
        def __init__(self) -> None:
            self.started = threading.Event()

        def stream(self, _messages, _config, cancel):
            self.started.set()
            while not cancel.is_set():
                time.sleep(0.01)
            return
            yield ""

    provider = _BlockingProvider()
    service = ChatService(provider=provider)
    stopped: list[str] = []
    service.stopped.connect(lambda rid: stopped.append(rid))
    service.send([], CONFIG)
    assert provider.started.wait(timeout=10), "前提：请求已进入 provider"
    service.stop()
    assert _pump_until(lambda: bool(stopped)), "前提：停止信号必须真的投递到前端"
    assert _service_warnings(caplog) == [], "用户停止不是 provider 失败"
