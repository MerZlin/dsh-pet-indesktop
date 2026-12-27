"""The real settings window, its modal inspector and the bundled four-piece set."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, Qt, QEvent, QDeadlineTimer, QEventLoop, QProcess
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QAbstractButton, QDialog

from petcore.ui.settings.dialog import SettingsDialog
from petcore.ui.settings.page_thanks import ThanksPage
from tests.test_petcore_settings import FakeHost


def wait_for(predicate, timeout):
    deadline = QDeadlineTimer(timeout)
    while not predicate() and not deadline.hasExpired():
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
    return predicate()


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def settings(app, tmp_path):
    window = SettingsDialog(FakeHost(tmp_path), initial_page="致谢")
    window.resize(720, 500)
    window.show()
    app.processEvents()
    try:
        yield window
    finally:
        window.reject()
        window.deleteLater()
        app.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def test_thanks_search_and_return(app, settings):
    page = settings.findChild(ThanksPage)
    assert page.tab_container is not None
    assert page.tab_container.labels() == ("致谢名单", "纪念品")
    assert page.panel.isVisible()
    from PySide6.QtWidgets import QLabel

    assert any("形象来源  B站 @ZipZipPipe" in note.text() for note in page.findChildren(QLabel))
    for term in ("纪念品", "镭射票", "小卡", "拍立得", "徽章"):
        settings.search.setText(term)
        app.processEvents()
        assert page.tab_container.currentKey() == "souvenirs"
        assert page.scroll.horizontalScrollBar().maximum() == 0
        settings.search.setText("签名")
        app.processEvents()
        assert page.panel.isVisible()
    assert not page.dirty()
    settings.search.clear()
    page.tab_container.setCurrentKey("souvenirs")
    app.processEvents()
    assert page.scroll.verticalScrollBar().maximum() < 110
    settings.resize(1100, 760)
    app.processEvents()
    assert page.scroll.verticalScrollBar().maximum() == 0
    page.tab_container.setCurrentKey("credits")
    app.processEvents()
    assert page.scroll.verticalScrollBar().maximum() > 0


def test_bundled_surfaces(app):
    from petcore.ui.settings.souvenirs.art import collection

    items = collection()
    assert [(i.id, i.width, i.height) for i in items] == [
        ("ticket", 210, 70),
        ("photo", 70, 100),
        ("card", 56, 88),
        ("badge", 58, 58),
    ]
    for item, min_width in zip(items, (1380, 644, 510, 390), strict=True):
        front = QImage(str(item.path("front")))
        assert front.width() >= min_width
        assert front.width() / front.height() == pytest.approx(item.width / item.height, rel=0.025)
    for item in items[1:3]:
        assert item.back
        back = QImage(str(item.path("back")))
        assert back.size() == QImage(str(item.path("front"))).size()
        # Dark ink extends from bottom left to top right of each signed back.
        points = [
            (x, y)
            for y in range(4, 100, 2)
            for x in range(4, 100, 2)
            if back.pixelColor(x * back.width() // 100, y * back.height() // 100).lightness() < 180
        ]
        assert len(points) > 12
        assert sum((x - 50) * (y - 50) for x, y in points) < 0
    ticket = items[0]
    for side in ("front", "back"):
        img = QImage(str(ticket.path(side)))
        mask = QImage(str(ticket.path(side + "_mask")))
        assert mask.size() == img.size() and img.width() >= 1380
        # Compare the foil field and the illustration in normalized coordinates.
        x, y = mask.width(), mask.height()
        assert mask.pixelColor(x // 23, y // 8).red() > mask.pixelColor(x // 2, y // 2).red()


def test_cabinet_and_process_follow_visibility(app, settings):
    import psutil
    from shiboken6 import isValid

    from petcore.ui.settings.souvenirs.art import texture

    page = settings.findChild(ThanksPage)
    cabinet = page.cabinet
    cache_size = texture.cache_info().currsize
    before = settings.config.snapshot()
    assert not page.findChildren(QAbstractButton, "souvenir_ticket")
    assert settings.select_page("致谢#镭射票")
    app.processEvents()
    ticket = page.findChild(QAbstractButton, "souvenir_ticket")
    assert ticket and ticket.isVisible()
    cabinet.grab()
    assert texture.cache_info().currsize == cache_size
    QTest.keyClick(ticket, Qt.Key.Key_Return)
    assert wait_for(lambda: cabinet.viewer_ready, 15000)
    child = cabinet.findChild(QProcess)
    pid = child.processId()
    assert pid != os.getpid() and psutil.pid_exists(pid)
    assert not settings.findChildren(QDialog, "souvenirInspector")
    ticket.click()
    assert cabinet.findChildren(QProcess) == [child]
    retiring = (cabinet.session, *cabinet.buttons)
    page.tab_container.setCurrentKey("credits")
    assert wait_for(lambda: cabinet.session is None and not psutil.pid_exists(pid), 8000)
    for obj in retiring:
        if isValid(obj):
            app.sendPostedEvents(obj, QEvent.Type.DeferredDelete)
    assert not any(isValid(obj) for obj in retiring)
    assert not page.findChildren(QAbstractButton, "souvenir_ticket")
    assert not cabinet.findChildren(QProcess)
    assert not cabinet.viewer_ready and not page.dirty() and settings.config.snapshot() == before
    page.tab_container.setCurrentKey("souvenirs")
    app.processEvents()
    page.findChild(QAbstractButton, "souvenir_photo").click()
    assert wait_for(lambda: cabinet.viewer_ready, 15000)
    pid = cabinet.findChild(QProcess).processId()
    settings.reject()
    assert wait_for(lambda: cabinet.session is None and not psutil.pid_exists(pid), 8000)


def test_inspector_keyboard_drag_and_focus(app, settings):
    from petcore.ui.settings.souvenirs.art import collection
    from petcore.ui.settings.souvenirs.viewer import Inspector

    before = settings.config.snapshot()
    page = settings.findChild(ThanksPage)
    dialog = Inspector(collection(), 0, settings)
    dialog.open()
    dialog.raise_()
    dialog.activateWindow()
    assert wait_for(dialog.isActiveWindow, 10000)
    view = dialog.view
    QTest.keyClick(view, Qt.Key.Key_Home)
    assert view.pose.back and view.item.id == "ticket"
    initial = view.grab().toImage()
    QTest.keyClick(view, Qt.Key.Key_Left)
    assert wait_for(lambda: not view.moving, 4000)
    assert initial != view.grab().toImage()
    QTest.keyClick(view, Qt.Key.Key_Plus)
    assert view.pose.zoom > 1
    QTest.keyClick(view, Qt.Key.Key_Home)
    assert view.pose.zoom == 1 and initial == view.grab().toImage()
    p = view.rect().center()
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=p)
    QTest.mouseMove(view, p + QPoint(view.width() // 3, 0))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=p + QPoint(view.width() // 3, 0))
    assert not view.pose.back
    QTest.keyClick(view, Qt.Key.Key_Home)
    QTest.keyClick(view, Qt.Key.Key_F)
    assert wait_for(lambda: not view.moving, 4000)
    assert not view.pose.back
    QTest.keyClick(view, Qt.Key.Key_R)
    assert wait_for(lambda: not view.moving, 4000)
    assert view.pose.roll == 90
    for item in ("photo", "card", "badge", "ticket", "photo"):
        dialog.findChild(QAbstractButton, "nextSouvenir").click()
        assert view.item.id == item
        assert not view.grab().isNull()
    QTest.keyClick(view, Qt.Key.Key_Escape)
    assert wait_for(lambda: not dialog.isVisible(), 2000)
    assert settings.isVisible() and not page.dirty() and settings.config.snapshot() == before
    assert dialog.index == 1


def test_foil_moves_with_the_view_and_returns_to_same_color(app):
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QPainter
    from petcore.ui.settings.souvenirs.art import Pose, collection, draw_item

    def sample(yaw):
        image = QImage(690, 230, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.black)
        with QPainter(image) as painter:
            draw_item(painter, collection()[0], Pose(yaw), QRectF(image.rect()))
        return image

    left = sample(168)
    right = sample(192)
    assert left == sample(168)

    # Compare chroma in the white foil area, not just the projected outlines.
    def distance(x, y):
        a = left.pixelColor(x, y).getRgb()
        b = right.pixelColor(x, y).getRgb()
        return sum(abs(c - d) for c, d in zip(a, b))

    assert distance(76, 50) > 100
    assert distance(310, 117) < 55


def test_geometry_has_independent_prints_and_physical_edges(app):
    from array import array
    from petcore.ui.settings.souvenirs.art import collection
    from petcore.ui.settings.souvenirs.mesh import FLOATS, geometry

    for item in collection():
        raw = array("f", geometry(item))
        assert len(raw) % (FLOATS * 3) == 0
        points = [raw[i : i + FLOATS] for i in range(0, len(raw), FLOATS)]
        assert {point[-1] for point in points} == {0, 1, 2}
        if item.model == "dome":
            assert min(point[2] for point in points) < -item.thickness / item.width
        else:
            assert max(raw[2::FLOATS]) - min(raw[2::FLOATS]) == pytest.approx(item.thickness / item.extent)
            for point in points:
                if point[-1] != 2:
                    x = point[0] * item.extent / item.width
                    assert point[6] == pytest.approx(0.5 + (x if point[-1] == 0 else -x), abs=1e-6)


def test_portrait_rotation_keeps_drag_horizontal(app):
    from PySide6.QtGui import QVector3D
    from petcore.ui.settings.souvenirs.art import Pose

    normal = Pose(roll=90).tilted(15, 0).rotation().mapVector(QVector3D(0, 0, 1))
    assert normal.x() > 0.2
    assert abs(normal.y()) < 0.001


def test_badge_foil_keeps_the_character_clear(app):
    from petcore.ui.settings.souvenirs.art import collection, texture

    badge = collection()[-1]
    front = texture(badge, False)
    assert front.pixelColor(front.width() // 2, front.height() // 2).alpha() < 40
    assert front.pixelColor(front.width() // 12, front.height() // 2).alpha() > 150
    assert texture(badge, True).pixelColor(32, 32).alpha() == 255


def test_inspector_auto_rotation_and_foil_toggle(app, settings):
    from PySide6.QtWidgets import QCheckBox
    from petcore.ui.settings.souvenirs.art import collection
    from petcore.ui.settings.souvenirs.viewer import Inspector

    dialog = Inspector(collection(), 0, settings)
    dialog.open()
    try:
        view = dialog.view
        view.reset()
        auto = dialog.findChild(QCheckBox, "autoSpin")
        foil = dialog.findChild(QCheckBox, "showFoil")
        assert auto and not auto.isChecked() and foil.isChecked()
        initial = view.grab().toImage()
        foil.click()
        assert not view.foil and initial != view.grab().toImage()
        auto.click()
        assert wait_for(lambda: view.pose.yaw > 180.5, 4000)
        auto.click()
        assert not view.spin_timer.isActive()
        dialog.select(1)
        assert not foil.isEnabled()
        dialog.select(3)
        view.reset()
        assert not foil.isChecked() and foil.isEnabled()
        plain = view.grab().toImage()
        foil.click()
        assert view.foil and view.grab().toImage() != plain
        auto.click()
        dialog.hide()
        assert not view.spin_timer.isActive()
        dialog.show()
        assert wait_for(view.spin_timer.isActive, 3000)
    finally:
        dialog.reject()


def test_signed_backs_include_corner_inscription(app):
    from petcore.ui.settings.souvenirs.art import collection

    for item in collection()[1:3]:
        back = QImage(str(item.path("back")))
        w, h = back.width(), back.height()
        assert any(
            back.pixelColor(x, y).lightness() < 145
            for x in range(w * 6 // 10, w * 96 // 100, 5)
            for y in range(h * 86 // 100, h * 96 // 100, 5)
        )

def test_viewer_process_sets_core_format_before_qapplication(tmp_path):
    """Cocoa needs a compatible shared context before constructing the application."""
    import subprocess
    import sys

    code = """
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QSurfaceFormat
from petcore.ui.settings.souvenirs.session import prepare_viewer_format

assert QCoreApplication.instance() is None
prepare_viewer_format()
fmt = QSurfaceFormat.defaultFormat()
assert (fmt.majorVersion(), fmt.minorVersion()) >= (3, 3)
assert fmt.profile() == QSurfaceFormat.OpenGLContextProfile.CoreProfile
assert fmt.depthBufferSize() >= 24 and fmt.samples() == 4
assert QCoreApplication.instance() is None
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=30)
