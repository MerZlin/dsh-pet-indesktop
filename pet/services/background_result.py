from PySide6.QtCore import QObject, Signal


class BackgroundResult(QObject):
    done = Signal(bool, object)
