"""Exercise the installed Apple Silicon WebKit backend using a temporary test extension."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def smoke(bundle: Path) -> None:
    from threading import Event, Thread
    from http.server import BaseHTTPRequestHandler
    from socketserver import TCPServer

    requested = Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/probe.html":
                self.send_error(404)
                return
            body = b"<html><title>WebKit QA</title><body>Offline</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            requested.set()

    with TCPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_address[1]}/probe.html"
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            exercise(bundle, url)
            if not requested.is_set():
                raise RuntimeError("The test server received no page request")
        finally:
            server.shutdown()
            worker.join()


def exercise(bundle, url):
    with tempfile.TemporaryDirectory(prefix="petcore-web-") as directory:
        root = Path(directory)
        probe = root / "mods/aa.webtest"
        probe.mkdir(parents=True)
        source = bundle / "Contents/Resources/mods/tool.ai-browser/mod.json"
        data = json.loads(source.read_text(encoding="utf-8"))
        data.update(id="aa.webtest", entrypoint="probe.py:create_host")  # citation-exempt 运行时生成的 Mod 入口
        (probe / "mod.json").write_text(json.dumps(data), encoding="utf-8")
        shutil.copyfile(__file__, probe / "probe.py")
        executable = bundle / "Contents/MacOS/dsh-pet-core"
        with subprocess.Popen([str(executable), "--root", directory, "--allow-feature-mods", "--frameseq", "off"],
                              env=dict(os.environ, QT_QPA_PLATFORM="cocoa", PETCORE_WEB_TEST=directory, PETCORE_WEB_URL=url)) as app:
            try:
                code = app.wait(timeout=90)
            except subprocess.TimeoutExpired:
                try:
                    subprocess.run(["/usr/bin/sample", str(app.pid), "2", "-file", "mac-sample.txt"], timeout=15)
                finally:
                    app.kill()
                raise
            if code:
                raise RuntimeError(f"Packaged app exited with {code}")
        if not (root / "loaded").exists():
            raise RuntimeError("The packaged web view did not finish loading")
        print("Packaged WebKit local page loaded, application closed")


class Probe:
    def __init__(self, context):
        self.host = context.host
        self.root = Path(os.environ["PETCORE_WEB_TEST"])

    def start(self):
        from PySide6.QtCore import QTimer
        import faulthandler
        print("Web test extension loaded", flush=True)
        faulthandler.dump_traceback_later(30)
        self.ready = QTimer(self.host.window)
        self.ready.timeout.connect(self.open)
        self.ready.start(100)

    def open(self):
        from PySide6.QtCore import QTimer
        if "tool.ai-browser" not in self.host.features.features:
            return
        self.ready.stop()
        print("Web test dependencies ready", flush=True)
        from petcore_feature_tool_ai_browser.web_pane import WebPane

        self.pane = WebPane(config=None, storage_root=self.root)
        self.pane.resize(760, 480)
        self.pane.show()
        print("Web pane shown", flush=True)
        site = self.pane._default_site()
        view = self.pane._ensure_view(site)
        print("Native web view created", flush=True)
        self.pane._current_id = site.id
        self.pane._stack.setCurrentWidget(self.pane._containers[site.id])
        self.timer = QTimer(self.pane)
        self.timer.timeout.connect(self.check)
        self.timer.start(100)
        self.view = view
        self.requested = False
        self.previous = None

    def check(self):
        from PySide6.QtCore import QUrl
        if not self.requested:
            if not self.view.isExposed():
                return
            self.requested = True
            print("Web view exposed, loading loopback page", flush=True)
            self.view.setUrl(QUrl(os.environ["PETCORE_WEB_URL"]))
        status = self.pane._status.text()
        if status != self.previous:
            self.previous = status
            print("Page status", status, flush=True)
        if status != "就绪" or self.view.url() != QUrl(os.environ["PETCORE_WEB_URL"]):
            return
        self.timer.stop()
        self.pane.shutdown()
        self.pane.close()
        (self.root / "loaded").touch()
        print("Local page loaded, requesting shutdown", flush=True)
        self.host.quit_app()

    def stop(self):
        pass

    close = stop


def create_host(context):
    from petcore.contracts.feature import FeatureDefinition
    return FeatureDefinition(owner="aa.webtest", runtime_factory=Probe)


if __name__ == "__main__":
    smoke(Path(sys.argv[1]).resolve())
