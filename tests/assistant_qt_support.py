from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication


def wait_for_qt(condition, budget: float = 30.0) -> bool:
    if condition():
        return True
    loop = QEventLoop()
    poll = QTimer()
    poll.timeout.connect(lambda: loop.quit() if condition() else None)
    poll.start(20)
    QTimer.singleShot(int(budget * 1000), loop, loop.quit)
    loop.exec()
    return bool(condition())


def wait_for_command_card(panel, *, budget: float = 30.0):
    def ready():
        card = panel.pending_confirmation_dialog()
        return card is not None and card.isVisible() and QApplication.activeModalWidget() is card

    assert wait_for_qt(ready, budget), panel.state_text()
    return panel.pending_confirmation_dialog()


def wait_for_command_decision(panel, *, budget: float = 30.0) -> None:
    assert wait_for_qt(lambda: panel._confirm_pending is None, budget), panel.state_text()
