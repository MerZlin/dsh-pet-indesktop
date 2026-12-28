"""One short-lived viewer per open inspection. Only item IDs cross a local pipe."""

from __future__ import annotations

import secrets
import sys
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from shiboken6 import isValid

from petcore import paths


class Inspection(QObject):
    selected = Signal(str)
    finished = Signal(bool)

    def __init__(self, parent):
        super().__init__(parent)
        self.process = QProcess(self)
        self.process.setStandardOutputFile(QProcess.nullDevice())
        self.process.setStandardErrorFile(QProcess.nullDevice())
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._connected)
        self.pipe = None
        self.ready = self.closing = self.ended = False
        self.process.finished.connect(self._finished)
        self.process.errorOccurred.connect(self._error)
        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.timeout.connect(self.process.kill)

    def start(self, item_id, font_size, dark):
        name = "sv" + secrets.token_hex(9)
        if not self.server.listen(name):
            self._finished(1, QProcess.ExitStatus.CrashExit)
            return
        args = ["--souvenir-viewer", name, item_id, str(font_size), str(int(dark))]
        executable = Path(sys.executable)
        if not paths.is_frozen():
            self.process.setWorkingDirectory(str(paths.repo_root()))
            args[:0] = ["-m", "petcore"]
            if sys.platform == "win32" and executable.with_name("pythonw.exe").is_file():
                executable = executable.with_name("pythonw.exe")
        self.timeout.start(20000)
        self.process.start(str(executable), args)

    def _connected(self):
        if self.closing or self.ended:
            return
        self.pipe = self.server.nextPendingConnection()
        self.server.close()
        self.pipe.readyRead.connect(self._read)
        self._read()

    def _read(self):
        while self.pipe.canReadLine():
            item_id = bytes(self.pipe.readLine()).decode("ascii", "ignore").strip()
            if not self.closing:
                self.timeout.stop()
                self.ready = True
                self.selected.emit(item_id)

    def _error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._finished(1, QProcess.ExitStatus.CrashExit)

    def _finished(self, code, status):
        if self.ended:
            return
        self.ended = True
        self.timeout.stop()
        self.server.close()
        ok = self.ready and code == 0 and status == QProcess.ExitStatus.NormalExit
        self.finished.emit(self.closing or ok)
        self.deleteLater()

    def stop(self):
        if self.closing or self.ended:
            return
        self.closing = True
        # During application teardown Qt may have destroyed the socket before hideEvent.
        if isValid(self.server):
            self.server.close()
        if self.pipe is not None and isValid(self.pipe):
            self.pipe.abort()
        # Includes the race where the page closes during interpreter startup.
        if isValid(self.timeout):
            self.timeout.start(1200)


def viewer_format():
    from PySide6.QtGui import QSurfaceFormat

    fmt = QSurfaceFormat()
    fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    fmt.setDepthBufferSize(24)
    fmt.setSamples(4)
    return fmt


def prepare_viewer_format():
    # Cocoa needs the same profile for its compositor and QOpenGLWidget.
    # An unshared context can draw a valid FBO but present a black window.
    from PySide6.QtGui import QSurfaceFormat

    QSurfaceFormat.setDefaultFormat(viewer_format())


def run_viewer(args):
    """Run before the regular host, settings, mods and instance locks start."""
    if len(args) != 4:
        return 2
    name, initial, font_size, dark = args
    if not font_size.isdigit() or len(font_size) > 2 or dark not in ("0", "1"):
        return 2
    from PySide6.QtWidgets import QApplication
    from ..style import stylesheet
    from .art import collection, texture
    from .viewer import Inspector

    prepare_viewer_format()
    app = QApplication([sys.argv[0]])
    pipe = QLocalSocket()
    pipe.connectToServer(name)
    if not pipe.waitForConnected(3000):
        return 2
    items = []
    for item in collection():
        try:
            for side in (False, True):
                texture(item, side)
        except ValueError:
            continue
        items.append(item)
    ids = [item.id for item in items]
    if initial not in ids:
        return 2
    dialog = Inspector(items, ids.index(initial), None)
    dialog.setStyleSheet(stylesheet(dark == "1", int(font_size)))
    pipe.disconnected.connect(dialog.reject)

    def notify():
        pipe.write((ids[dialog.index] + "\n").encode("ascii"))
        pipe.flush()

    dialog.title_changed.connect(notify)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    notify()
    return app.exec()
