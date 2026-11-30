# -*- coding: utf-8 -*-
"""连接保活：服务端的空闲窗口与断链原因都必须被客户端当真（真实 `pet-harness serve`）。

两个缺陷是同一个现场里量出来的（`evidence/45/d4-packaging-real/P1-EVIDENCE-PACK.md`
与 `D4-PACKAGING-REAL-2026-11-13.md` §14）：

1. **客户端静默超过服务端的 `partialFrameTimeoutMs`（30 000 ms）会被断链。**
   `session.submit` 之后 30.04 s 收到 `{"id": null, "error": {"code": -32032,
   "data": {"framingCode": "framing_incomplete"}}}`：回合里"只收事件、不发请求"的
   那半分钟在服务端看来就是 F8 的空闲窗口。契约 H11 把 `limits` 定为服务端权威，
   所以客户端只能自己别沉默——心跳（`HEARTBEAT_INTERVAL_S`）。
2. **那条断链原因以前被当成"迟到应答"丢掉。** `id: null` 挂不到在飞请求上，客户端
   直接 `return`，于是调用方既看不到原因、也等不到 EOF（对端还开着管道），只能挂到
   自己的外层超时——冻结包产品路径的 32 s 失败就是这样被静默吞掉的。

两个用例都起真进程、真走 NDJSON；没有替身。
"""
from __future__ import annotations

import time

import pytest

from pet.harness_client import HarnessClient, HarnessTransportClosed

from tests.test_harness_client_support import (
    child_env,
    harness_binary,
    isolated,
    write_script,
)

pytestmark = pytest.mark.skipif(
    harness_binary() is None, reason="pet-harness is not built on this machine"
)


def _open(tmp_path, **kwargs) -> HarnessClient:
    script = str(write_script(tmp_path, []))
    return HarnessClient.open_stdio(
        str(tmp_path / "root"), env=child_env(tmp_path), script=script, **kwargs
    )


def test_the_closing_fault_reaches_the_caller_instead_of_a_silent_wait(tmp_path):
    """断链错误帧（`id: null`）必须变成一次可读的失败，而不是被 F10 丢掉。"""
    with isolated(tmp_path):
        client = _open(tmp_path)
        try:
            assert client.hello is not None
            # F7：一行非法 JSON ⇒ 一条 `-32700`（`id: null`）后断链。stdin 故意不关，
            # 这才是"服务端先走"的现场（客户端还开着它那一端管道）。
            client.transport.write(b"{not json\n")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and client.failure is None:
                time.sleep(0.02)
            failure = client.failure
            assert failure is not None, (
                "the server said why it closed the connection and the client dropped it: "
                "the caller is left waiting for an EOF the peer is not going to send"
            )
            assert isinstance(failure, HarnessTransportClosed), f"{failure!r}"
            text = str(failure)
            assert "the harness closed the connection" in text, text
            # 原因也要带过来：只有"连接关了"这句等于让用户自己去猜。
            assert "framing" in text or "parse" in text.lower(), text
        finally:
            client.close()


def test_an_idle_connection_outlives_the_servers_partial_frame_window(tmp_path):
    """只收不发的连接必须活过服务端的空闲窗口（30 s），且之后仍可用。

    这就是产品路径那次失败的正向形态：回合里客户端在等模型，三十秒没有说话。
    """
    window = 30.0  # 契约 §9.1 `partialFrameTimeoutMs = 30 000`，服务端权威
    with isolated(tmp_path):
        client = _open(tmp_path, heartbeat_interval=5.0)
        try:
            assert client.hello is not None
            assert client.failure is None
            deadline = time.monotonic() + window + 2.0
            while time.monotonic() < deadline:
                assert client.failure is None, (
                    f"the idle connection was reaped inside the server's window: {client.failure}"
                )
                time.sleep(0.25)
            assert client.failure is None, f"{client.failure}"
            pong = client.ping("after-the-window")
            assert pong.get("kind") == "ping", pong
            assert pong.get("nonce") == "after-the-window", pong
        finally:
            client.close()
