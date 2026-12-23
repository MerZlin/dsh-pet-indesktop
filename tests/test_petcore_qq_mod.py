from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from types import SimpleNamespace


def _runtime_module():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "examples" / "petcore-mods" / "im.qq" / "host" / "runtime.py"
    spec = importlib.util.spec_from_file_location("im_qq_runtime_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _Config:
    def __init__(self, **values):
        self.values = dict(values)

    def get(self, key, default=None):
        return self.values.get(key, default)


class _Credentials:
    def __init__(self):
        self.data = {}

    def get(self, owner, key):
        return self.data.get((owner, key))

    def set(self, owner, key, value):
        self.data[(owner, key)] = value

    def delete(self, owner, key):
        self.data.pop((owner, key), None)

    def persisted(self, owner, key):
        return bool(self.data.get((owner, key)))


class _VolatileCredentials(_Credentials):
    def persisted(self, owner, key):
        return False


class _Webhook:
    def __init__(self):
        self.handler = None
        self.started = []

    def start(self, owner, *, port, path, token, handler):
        self.started.append((owner, port, path, token))
        self.handler = handler
        return SimpleNamespace(stop=lambda: None)


class _Chat:
    def __init__(self):
        self.ingested = []
        self.handlers = {}

    def ingest(self, record, *, owner):
        self.ingested.append((owner, dict(record)))
        return "s1"

    def register_channel(self, channel, on_submit):
        self.handlers[channel] = on_submit
        return lambda: self.handlers.pop(channel, None)


class _Presentation:
    def __init__(self):
        self.said = []

    def say(self, text, *, force=False):
        self.said.append((text, force))


class _Scheduler:
    def call_later(self, delay_ms, callback):
        callback()
        return "h"


class _Http:
    def __init__(self):
        self.requests = []

    def request(self, request):
        self.requests.append(request)
        return SimpleNamespace(status=200, body=b'{"retcode":0}')


class _Api:
    def stream_chat(self, service_id, messages, *, on_delta=None, **kwargs):
        if on_delta:
            on_delta("你好呀")
        return SimpleNamespace(text="你好呀", incomplete=False)


def _runtime(*, credentials=None, **config):
    module = _runtime_module()
    values = {
        "im_qq_enabled": True,
        "im_qq_api_base": "http://127.0.0.1:3000",
        "im_qq_webhook_port": 8790,
        "im_qq_webhook_path": "/onebot",
        "im_qq_reply_mode": "notify",
        "im_qq_notify_bubble": True,
        "im_qq_allowed_groups": ["123"],
        "im_qq_allowed_users": ["42"],
        "ai_service": "svc",
        "ai_model": "m",
        "ai_temperature": 0.7,
        "ai_system_prompt": "",
    }
    values.update(config)
    ports = SimpleNamespace(
        config=_Config(**values),
        credentials=credentials or _Credentials(),
        webhook=_Webhook(),
        chat=_Chat(),
        presentation=_Presentation(),
        scheduler=_Scheduler(),
        http=_Http(),
        api=_Api(),
        memory=None,
    )
    runtime = module.QqRuntime(SimpleNamespace(ports=ports))
    runtime.start()
    return runtime, ports


def test_inbound_group_message_ingests_and_notifies() -> None:
    runtime, ports = _runtime()
    try:
        event = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 123,
            "user_id": 42,
            "self_id": 999,
            "message_id": 77,
            "time": time.time(),
            "sender": {"card": "小明"},
            "message": [
                {"type": "text", "data": {"text": "晚上吃"}},
                {"type": "text", "data": {"text": "什么"}},
            ],
        }
        assert ports.webhook.handler({"body": event}) == {"ok": True}
        assert ports.chat.ingested
        owner, record = ports.chat.ingested[0]
        assert owner == "im.qq"
        assert record["channel"] == "qq"
        assert record["conversation_id"] == "group:123"
        assert record["text"] == "晚上吃什么"
        assert record["external_id"] == "77"
        assert ports.presentation.said
        # 同一 message_id 再投一次不重复入库
        ports.webhook.handler({"body": event})
        assert len(ports.chat.ingested) == 1
    finally:
        runtime.stop()


def test_outbound_submit_sends_onebot_action() -> None:
    runtime, ports = _runtime()
    try:
        handler = ports.chat.handlers["qq"]
        handler("在吗", 0, "private:42")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not ports.http.requests:
            time.sleep(0.01)
        assert ports.http.requests
        request = ports.http.requests[0]
        assert request.url.endswith("/send_private_msg")
        payload = json.loads(request.body)
        assert payload == {"user_id": 42, "message": "在吗"}
    finally:
        runtime.stop()


def test_ai_reply_sends_and_records_assistant() -> None:
    runtime, ports = _runtime(im_qq_reply_mode="ai")
    try:
        event = {
            "post_type": "message",
            "message_type": "private",
            "user_id": 42,
            "self_id": 999,
            "message_id": 88,
            "time": time.time(),
            "sender": {"nickname": "主人"},
            "message": [{"type": "text", "data": {"text": "你好"}}],
        }
        ports.webhook.handler({"body": event})
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and len(ports.chat.ingested) < 2:
            time.sleep(0.01)
        assert any(record["role"] == "assistant" for _owner, record in ports.chat.ingested)
        assert ports.http.requests
    finally:
        runtime.stop()


def _post_json(url: str, body: dict, headers: dict[str, str] | None = None):
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    return urllib.request.urlopen(request, timeout=5)


def _real_webhook(runtime):
    from petcore.net.webhook import WebhookServer

    return WebhookServer(
        owner="im.qq",
        port=0,
        path="/onebot",
        token="secret",
        handler=runtime._on_webhook,
    ).start()


def _group_event(message_id: int, text: str) -> dict:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": 123,
        "user_id": 42,
        "self_id": 999,
        "message_id": message_id,
        "time": time.time(),
        "sender": {"card": "小明"},
        "message": [{"type": "text", "data": {"text": text}}],
    }


def test_real_webhook_accepts_raw_authorization_and_ingests() -> None:
    runtime, ports = _runtime()
    server = _real_webhook(runtime)
    try:
        with _post_json(
            server.url, _group_event(501, "裸头"), {"Authorization": "secret"}
        ) as response:
            assert response.status == 200
            assert json.loads(response.read()) == {"ok": True}
        assert [record["text"] for _owner, record in ports.chat.ingested] == ["裸头"]
    finally:
        server.stop()
        runtime.stop()


def test_real_webhook_accepts_the_query_token_and_ingests() -> None:
    runtime, ports = _runtime()
    server = _real_webhook(runtime)
    try:
        with _post_json(server.url + "?token=secret", _group_event(502, "查询串")) as response:
            assert response.status == 200
        assert [record["text"] for _owner, record in ports.chat.ingested] == ["查询串"]
    finally:
        server.stop()
        runtime.stop()


def test_existing_webhook_token_is_reused() -> None:
    credentials = _Credentials()
    credentials.set("im.qq", "webhook_token", "existing-token")
    runtime, ports = _runtime(credentials=credentials)
    try:
        assert ports.webhook.started[0][3] == "existing-token"
        assert credentials.data[("im.qq", "webhook_token")] == "existing-token"
    finally:
        runtime.stop()


def test_generated_token_warns_when_not_persisted(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="petcore.im.qq")
    runtime, ports = _runtime(credentials=_VolatileCredentials())
    try:
        assert len(ports.webhook.started[0][3]) == 32
        assert any(
            "not persisted" in record.message for record in caplog.records
        ), [record.message for record in caplog.records]
    finally:
        runtime.stop()


def test_empty_whitelist_ignores_everything() -> None:
    runtime, ports = _runtime(im_qq_allowed_groups=[], im_qq_allowed_users=[])
    try:
        event = {
            "post_type": "message",
            "message_type": "private",
            "user_id": 42,
            "self_id": 999,
            "message_id": 99,
            "time": time.time(),
            "message": [{"type": "text", "data": {"text": "你好"}}],
        }
        assert ports.webhook.handler({"body": event}) == {"ok": True}
        assert ports.chat.ingested == []
        assert not any("你好" in text for text, _force in ports.presentation.said)
    finally:
        runtime.stop()


def _private(mid):
    return {"body": {"post_type": "message", "message_type": "private", "user_id": 42,
                     "message_id": mid, "raw_message": "hello"}}


def test_stopped_ai_reply_never_sends_after_restart():
    runtime, ports = _runtime(im_qq_reply_mode="ai")
    entered, release = threading.Event(), threading.Event()
    workers = []

    def stream(*args, **kwargs):
        workers.append(threading.current_thread())
        entered.set()
        release.wait(15)
        return SimpleNamespace(text="late")

    ports.api.stream_chat = stream
    try:
        ports.webhook.handler(_private(1))
        assert entered.wait(5)
        runtime.stop()
        runtime.start()
        release.set()
        workers[0].join(5)
        assert not workers[0].is_alive()
        assert not ports.http.requests
        assert [r["role"] for _, r in ports.chat.ingested] == ["user"]
    finally:
        release.set()
        runtime.stop()


def test_reply_holds_conversation_until_send_returns_and_drops_late_record():
    runtime, ports = _runtime(im_qq_reply_mode="ai")
    entered, release = threading.Event(), threading.Event()
    workers = []

    def send(request):
        workers.append(threading.current_thread())
        entered.set()
        release.wait(15)
        return SimpleNamespace(status=200, body=b'{}')

    ports.http.request = send
    try:
        ports.webhook.handler(_private(1))
        assert entered.wait(5)
        assert "private:42" in runtime._replying
        ports.webhook.handler(_private(2))
        runtime.stop()
        release.set()
        workers[0].join(5)
        assert len(workers) == 1
        assert not any(r["role"] == "assistant" for _, r in ports.chat.ingested)
    finally:
        release.set()
        runtime.stop()


def test_stop_discards_queued_qq_record_and_old_webhook():
    import queue

    runtime, ports = _runtime(im_qq_reply_mode="ai", im_qq_notify_bubble=False)
    pending = queue.Queue()
    ports.scheduler.call_later = lambda ms, work: pending.put(work)
    old = ports.webhook.handler
    try:
        old(_private(30))
        pending.get(timeout=5)()
        record = pending.get(timeout=5)
        runtime.stop()
        runtime.start()
        record()
        assert not old(_private(31))["ok"]
        assert [r["role"] for _, r in ports.chat.ingested] == ["user"]
    finally:
        runtime.stop()
