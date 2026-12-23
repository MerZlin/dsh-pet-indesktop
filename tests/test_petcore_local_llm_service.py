"""``petcore/dlc/llm_service.py`` 命令行拼装、真实回环探测与托管生命周期测试。"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from petcore.config import Config
from petcore.dlc import installers, llm_service
from petcore.net.local_llm import pick_free_port, probe_health


def test_command_builder_and_autostart_default_false(tmp_path: Path) -> None:
    cfg = Config.load(tmp_path)
    assert cfg.get("local_llm_autostart") is False

    cmd = llm_service.build_llama_server_command(
        Path("llama-server.exe"),
        Path("E:/models/gemma.gguf"),
        alias="gemma-4",
        port=9931,
        context_size=8192,
        threads=6,
        reasoning_off=True,
        mmproj_path="E:/models/mmproj.gguf",
    )
    assert "--jinja" in cmd
    idx = cmd.index("--reasoning")
    assert cmd[idx + 1] == "off"
    assert cmd[cmd.index("--alias") + 1] == "gemma-4"
    assert cmd[cmd.index("--port") + 1] == "9931"
    assert cmd[cmd.index("--mmproj") + 1] == "E:/models/mmproj.gguf"


def test_managed_service_real_subprocess_health_api_and_shutdown(
    tmp_path: Path, monkeypatch, request
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    gguf = tmp_path / "tiny.gguf"
    gguf.write_bytes(b"GGUF-DATA")
    bound = installers.bind_local_gguf(root, gguf, name="Tiny Test", alias="tiny-test")
    assert bound.ok is True

    fake_bin = root / "llama-server.exe"
    fake_bin.write_bytes(b"placeholder")
    args_dump = tmp_path / "argv.json"
    server_py = tmp_path / "fake_llama.py"
    server_py.write_text(
        """
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer
class LoopbackServer(HTTPServer):
    # This test needs a local health endpoint, never a reverse DNS lookup
    # of the runner's hostname during HTTPServer.server_bind().
    def server_bind(self):
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address
argv = sys.argv[1:]
port = int(argv[argv.index("--port") + 1])
open(sys.argv[1].replace("__DUMP__", ""), "w") if False else None
with open(r"__ARGS_DUMP__", "w", encoding="utf-8") as f:
    json.dump(argv, f)
calls = 0
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        global calls
        if self.path == "/health":
            calls += 1
            if calls == 1:
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"Loading model"}}')
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
            return
        self.send_response(404)
        self.end_headers()
LoopbackServer(("127.0.0.1", port), Handler).serve_forever()
""".replace("__ARGS_DUMP__", str(args_dump)),
        encoding="utf-8",
    )

    real_builder = llm_service.build_llama_server_command
    monkeypatch.setattr(
        llm_service,
        "build_llama_server_command",
        lambda binary_path, gguf_path, **kw: [
            sys.executable,
            str(server_py),
            *real_builder(binary_path, gguf_path, **kw)[1:],
        ],
    )

    cfg = Config.load(root)
    cfg.set("local_llm_active_model_id", bound.item_id)

    upserts: list[tuple[dict, bool]] = []
    ready_event = threading.Event()
    stopped_event = threading.Event()
    seen_states: list[str] = []

    svc = llm_service.LocalLlmService(
        root,
        config=cfg,
        port_picker=pick_free_port,
        health_probe=probe_health,
        api_upsert=lambda spec, sel: upserts.append((spec, sel)),
        ready_timeout=45.0,
        poll_interval=0.1,
    )

    def _on_status(st: llm_service.LlmStatus) -> None:
        seen_states.append(st.state)
        if st.state in {"running", "error"}:
            ready_event.set()
        elif st.state == "stopped":
            stopped_event.set()

    request.addfinalizer(svc.shutdown)
    svc.subscribe(_on_status)
    initial = svc.start(
        bound.item_id,
        binary_path=fake_bin,
        auto_configure_api=True,
        select_as_chat=True,
    )
    assert initial.state == "starting"
    assert ready_event.wait(timeout=50.0), f"未就绪，已见状态={seen_states}, 日志={svc.log_path().read_text(encoding='utf-8', errors='replace') if svc.log_path().exists() else ''}"

    current = svc.status()
    assert current.state == "running"
    assert current.port > 0
    assert upserts and upserts[-1][1] is True
    assert upserts[-1][0]["service_id"] == llm_service.MANAGED_SERVICE_ID
    assert upserts[-1][0]["model"] == "tiny-test"
    argv = json.loads(args_dump.read_text(encoding="utf-8"))
    assert "--jinja" in argv and "--reasoning" in argv

    stopped_event.clear()
    svc.shutdown()
    assert stopped_event.wait(timeout=5.0)
    assert svc.status().state == "stopped"


def test_crash_during_startup_reports_error_and_missing_model_fails(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"
    root.mkdir()
    svc = llm_service.LocalLlmService(
        root,
        port_picker=pick_free_port,
        health_probe=probe_health,
        ready_timeout=5.0,
        poll_interval=0.05,
    )
    missing = svc.start("does-not-exist")
    assert missing.state == "error"

    gguf = tmp_path / "crash.gguf"
    gguf.write_bytes(b"x")
    bound = installers.bind_local_gguf(root, gguf)
    crash_py = tmp_path / "crash.py"
    crash_py.write_text("import sys; print('boom!'); sys.exit(2)\n", encoding="utf-8")
    fake_bin = root / "llama-server.exe"
    fake_bin.write_bytes(b"bin")
    real_builder = llm_service.build_llama_server_command
    monkeypatch.setattr(
        llm_service,
        "build_llama_server_command",
        lambda binary_path, gguf_path, **kw: [
            sys.executable,
            str(crash_py),
            *real_builder(binary_path, gguf_path, **kw)[1:],
        ],
    )
    err_event = threading.Event()
    svc.subscribe(lambda st: err_event.set() if st.state == "error" else None)
    svc.start(bound.item_id, binary_path=fake_bin)
    assert err_event.wait(timeout=8.0)
    assert "意外退出" in svc.status().error


def _controlled_service(root, monkeypatch, **kwargs):
    model = root / "model.gguf"
    model.write_bytes(b"test")
    bound = installers.bind_local_gguf(root, model)
    assert bound.ok
    monkeypatch.setattr(
        llm_service, "build_llama_server_command",
        lambda *a, **kw: [sys.executable, "-c", "import threading; threading.Event().wait(60)"],
    )
    return llm_service.LocalLlmService(root, **kwargs), bound.item_id


def test_shutdown_invalidates_launch_before_spawn(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def port_picker(port):
        entered.set()
        release.wait(15)
        return port

    svc, model = _controlled_service(tmp_path, monkeypatch, port_picker=port_picker)
    states = []
    svc.subscribe(lambda s: states.append(s.state))
    t = threading.Thread(target=svc.start, args=(model,), kwargs={"binary_path": Path(sys.executable)})
    t.start()
    try:
        assert entered.wait(5)
        svc.shutdown()
        release.set()
        t.join(5)
        assert not t.is_alive()
        assert "starting" not in states
        assert svc.status().state == "stopped"
        assert not svc.log_path().exists()
    finally:
        release.set()
        svc.shutdown()


def test_late_health_cannot_publish_over_replacement(tmp_path, monkeypatch):
    entered, release, ready = threading.Event(), threading.Event(), threading.Event()
    ports = iter([9001, 9002])
    addresses = []

    def probe(port):
        if port == 9001:
            entered.set()
            release.wait(15)
        return True, "ok"

    svc, model = _controlled_service(
        tmp_path, monkeypatch, health_probe=probe, port_picker=lambda _: next(ports),
        api_upsert=lambda spec, _: addresses.append(spec["base_url"]),
    )
    svc.subscribe(lambda s: ready.set() if s.state == "running" and s.port == 9002 else None)
    try:
        svc.start(model, binary_path=Path(sys.executable))
        assert entered.wait(5)
        old = svc._monitor_thread
        replacement = svc.start(model, binary_path=Path(sys.executable))
        assert ready.wait(5)
        release.set()
        old.join(5)
        assert not old.is_alive()
        assert addresses == ["http://127.0.0.1:9002"]
        assert svc.status().pid == replacement.pid
    finally:
        release.set()
        svc.shutdown()


def test_invalid_replacement_does_not_orphan_starting_process(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def probe(port):
        entered.set()
        release.wait(15)
        return True, "ok"

    svc, model = _controlled_service(tmp_path, monkeypatch, health_probe=probe)
    try:
        current = svc.start(model, binary_path=Path(sys.executable))
        assert entered.wait(5)
        monitor = svc._monitor_thread
        assert svc.start("missing").state == "error"
        release.set()
        monitor.join(5)
        assert not monitor.is_alive()
        assert svc.status().state == "running"
        assert svc.status().pid == current.pid
    finally:
        release.set()
        svc.shutdown()
