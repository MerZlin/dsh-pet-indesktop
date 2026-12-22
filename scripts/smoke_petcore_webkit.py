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
    with tempfile.TemporaryDirectory(prefix="petcore-web-") as directory:
        root = Path(directory)
        probe = root / "mods/zz.webtest"
        probe.mkdir(parents=True)
        source = bundle / "Contents/Resources/mods/tool.ai-browser/mod.json"
        data = json.loads(source.read_text(encoding="utf-8"))
        data.update(id="zz.webtest", entrypoint="probe.py:create_host")
        (probe / "mod.json").write_text(json.dumps(data), encoding="utf-8")
        shutil.copyfile(__file__, probe / "probe.py")
        (root / "test.html").write_text("<html><title>WebKit QA</title><body>Offline</body></html>", encoding="utf-8")
        subprocess.run([str(bundle / "Contents/MacOS/dsh-pet-core"), "--root", directory,
                        "--allow-feature-mods", "--frameseq", "off"],
                       env=dict(os.environ, QT_QPA_PLATFORM="cocoa", PETCORE_WEB_TEST=directory),
                       timeout=100, check=True)
        if not (root / "loaded").exists():
            raise RuntimeError("The packaged web view did not finish loading")
        print("Packaged WebKit local page loaded, application closed")


class Probe:
    def __init__(self, context):
        self.host = context.host
        self.root = Path(os.environ["PETCORE_WEB_TEST"])

    def start(self):
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self.open)

    def open(self):
        from PySide6.QtCore import QTimer, QUrl
        from petcore_feature_tool_ai_browser.web_pane import WebPane

        self.pane = WebPane(config=None, storage_root=self.root)
        self.pane.show()
        site = self.pane._default_site()
        view = self.pane._ensure_view(site)
        self.pane._current_id = site.id
        self.pane._stack.setCurrentWidget(self.pane._containers[site.id])
        self.timer = QTimer(self.pane)
        self.timer.timeout.connect(self.check)
        self.timer.start(100)
        view.setUrl(QUrl.fromLocalFile(str(self.root / "test.html")))

    def check(self):
        if self.pane._status.text() != "就绪":
            return
        self.timer.stop()
        self.pane.shutdown()
        self.pane.close()
        (self.root / "loaded").touch()
        self.host.quit_app()

    def stop(self):
        pass

    close = stop


def create_host(context):
    from petcore.contracts.feature import FeatureDefinition
    return FeatureDefinition(owner="zz.webtest", runtime_factory=Probe)


if __name__ == "__main__":
    smoke(Path(sys.argv[1]).resolve())
