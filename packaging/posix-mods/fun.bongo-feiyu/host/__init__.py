"""Feiyu for Qt desktops. Poll activity counts only while the user shows the pet."""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QIODevice, QObject, QSaveFile, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QPainter
from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QWidget

from petcore.contracts.contributions import Contribution
from petcore.contracts.feature import FeatureDefinition
from petcore.ui.settings.base import SettingsPage, make_button, make_checkbox
from .rig import OUTFITS, Rig, mix

OWNER = 'fun.bongo-feiyu'
MODES = ('standard', 'keyboard')
_SPECIAL = {Qt.Key.Key_Return: 13, Qt.Key.Key_Enter: 13, Qt.Key.Key_Shift: 16,
            Qt.Key.Key_Backspace: 8, Qt.Key.Key_Delete: 46, Qt.Key.Key_Escape: 27}


class BongoWindow(QWidget):
    def __init__(self, runtime):
        super().__init__()
        self.rt = runtime
        self.setWindowTitle('肥鱼 Bongo Cat')
        self.setAccessibleDescription('点击或按键拍桌，拖动移动窗口，双击关闭。')
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.rig = Rig()
        self.started = monotonic()
        self.held = {}
        self.buttons = 0
        self.points = [(196, 281), (366, 278)]
        self.pressed = [False, False]
        self.drag = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.step)
        self.sync()

    def sync(self):
        self.rig.images.clear()
        self.held.clear()
        self.resize(round(612 * self.rt.scale), round(378 * self.rt.scale))
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, self.rt.transparent)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self.rt.top)
        self.step()

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start(33)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event):
        self.timer.stop()
        self.rig.close()
        self.rt.window = None
        self.rt.save()
        self.rt.changed.emit()
        super().closeEvent(event)

    def keyPressEvent(self, event):
        if event.isAutoRepeat():
            return
        if event.modifiers() & Qt.KeyboardModifier.AltModifier and 48 <= event.key() <= 52:
            self.rt.configure(face=event.key() - 48)
            return
        self.held[_SPECIAL.get(event.key(), event.key())] = monotonic()
        self.rt.tap()
        self.step()

    def keyReleaseEvent(self, event):
        if not event.isAutoRepeat():
            self.held.pop(_SPECIAL.get(event.key(), event.key()), None)
            self.step()

    def focusOutEvent(self, event):
        self.held.clear()
        self.buttons = 0
        self.drag = None
        super().focusOutEvent(event)

    def mousePressEvent(self, event):
        self.buttons = event.buttons().value & 7
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        self.rt.tap()
        self.step()

    def mouseMoveEvent(self, event):
        if self.drag is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self.drag)

    def mouseReleaseEvent(self, event):
        self.buttons = event.buttons().value & 7
        self.drag = None
        self.step()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.close()

    def step(self):
        mode = self.rt.mode
        cursor = QCursor.pos()
        screen = (QApplication.screenAt(cursor) or self.screen()).geometry()
        pad = ((cursor.x() - screen.x()) / screen.width(), (cursor.y() - screen.y()) / screen.height())
        names = ('mouse', 'hand') if mode == 'standard' else ('righthand', 'lefthand')
        for i, name in enumerate(names):
            if name == 'mouse':
                target = self.rig.mouse(*pad)
                self.pressed[i] = False
            else:
                matches = [(max(self.held[k] for k in chord), j + 1)
                           for j, chord in enumerate(self.rig.cfg[mode][name])
                           if chord and all(k in self.held for k in chord)]
                key = max(matches, default=(0, 0))[1]
                self.pressed[i] = bool(key)
                target = self.rig.cfg['armTargets'][name][key]
            self.points[i] = mix(self.points[i], target, 0.65 if self.pressed[i] else 0.4)
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if not self.rt.transparent:
                painter.fillRect(self.rect(), self.palette().window())
            painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
            painter.scale(self.width() / 612, self.height() / 378)
            self.rig.draw(painter, monotonic() - self.started, self.rt, self.points, self.pressed,
                          self.held, self.buttons)


class BongoRuntime(QObject):
    changed = Signal()

    def __init__(self, root: Path):
        super().__init__()
        self.path = root / 'feiyu.json'
        self.window = None
        self.commands = {'toggle_bongo': self.toggle_bongo, 'switch_mode': self.switch_mode}
        self.day = date.today().isoformat()
        self.error = ''
        self.flush = QTimer(self)
        self.flush.setSingleShot(True)
        self.flush.timeout.connect(self.save)
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        self.purple = data.get('purple') is True
        self.transparent = data.get('transparent') is not False
        self.top = data.get('top') is not False
        self.mode = 'keyboard' if data.get('mode') == 'keyboard' else 'standard'
        self.scale = data.get('scale') if data.get('scale') in (0.5, 0.75, 1.0, 1.25) else 0.75
        self.outfit = data.get('outfit') if type(data.get('outfit')) is int and data['outfit'] in range(9) else 0
        self.face = data.get('face') if type(data.get('face')) is int and data['face'] in range(5) else 0
        self.count = max(0, data['count']) if data.get('day') == self.day and type(data.get('count')) is int else 0

    def start(self):
        pass

    def toggle_bongo(self, *_args, **_kwargs):
        if self.window is not None:
            self.window.close()
        else:
            self.window = BongoWindow(self)
            self.window.show()
            self.changed.emit()

    def tap(self):
        today = date.today().isoformat()
        if today != self.day:
            self.day, self.count = today, 0
        self.count += 1
        if not self.flush.isActive():
            self.flush.start(5000)
        self.changed.emit()

    def save(self):
        self.flush.stop()
        data = {k: getattr(self, k) for k in ('day', 'count', 'outfit', 'purple', 'mode', 'scale', 'top', 'transparent', 'face')}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            file = QSaveFile(str(self.path))
            raw = json.dumps(data).encode('utf-8')
            if not file.open(QIODevice.OpenModeFlag.WriteOnly) or file.write(raw) != len(raw) or not file.commit():
                raise OSError(file.errorString())
            self.error = ''
        except OSError:
            self.error = '无法保存，请检查扩展数据目录。'

    def configure(self, **changes):
        for key, value in changes.items():
            setattr(self, key, value)
        if self.window is not None:
            self.window.sync()
            self.window.show()
        self.save()
        self.changed.emit()

    def switch_mode(self, *_args, **_kwargs):
        self.configure(mode='standard' if self.mode == 'keyboard' else 'keyboard')

    def stop(self):
        if self.window is not None:
            self.window.close()

    close = stop


class BongoPage(SettingsPage):
    title = '肥鱼 Bongo Cat'

    def __init__(self, host, runtime):
        super().__init__(host)
        self.rt = runtime
        section = self.section('桌面陪伴')
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        section.add_row('今日互动', self.status, expand=True)
        self.toggle = make_button('启动', self)
        self.toggle.clicked.connect(runtime.toggle_bongo)
        section.add_buttons([self.toggle])
        self.controls = {}
        for name, label, choices, values in (
            ('outfit', '形象', list(OUTFITS.values()), list(range(len(OUTFITS)))),
            ('mode', '模式', ['键鼠', '双手键盘'], list(MODES)),
            ('scale', '大小', ['50%', '75%', '100%', '125%'], [0.5, 0.75, 1.0, 1.25]),
            ('face', '表情', ['自然', '表情 1', '表情 2', '表情 3', '表情 4'], list(range(5))),
        ):
            box = QComboBox(self)
            box.setAccessibleName(label)
            box.addItems(choices)
            self.controls[name] = box, values
            section.add_row(label, box)
            box.currentIndexChanged.connect(lambda i, key=name, vals=values: self.rt.configure(**{key: vals[i]}))
        for name, label in (('purple', '白龙紫眼'), ('transparent', '透明无边框'), ('top', '窗口置顶')):
            box = make_checkbox(self)
            box.setAccessibleName(label)
            self.controls[name] = box, None
            section.add_row(label, box)
            box.toggled.connect(lambda checked, key=name: self.rt.configure(**{key: checked}))
        self.add_note('修改立即生效。拖动移动，双击关闭。鼠标移动会带动手臂。聚焦窗口后按键或点击拍桌，Alt + 0–4 切换表情。')
        runtime.changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        self.toggle.setText('关闭' if self.rt.window else '启动')
        self.status.setText(self.rt.error or f'{self.rt.count} 次')
        for key, (box, values) in self.controls.items():
            with QSignalBlocker(box):
                if values is None:
                    box.setChecked(getattr(self.rt, key))
                else:
                    box.setCurrentIndex(values.index(getattr(self.rt, key)))
        self.controls['purple'][0].setEnabled(self.rt.outfit in (2, 3))


def create_host(context):
    runtime = BongoRuntime(context.ports.storage.data_dir(OWNER))
    return FeatureDefinition(
        owner=OWNER,
        contributions=(
            Contribution(kind='menu', id='toggle_bongo', data={
                'label': '启动/关闭肥鱼 Bongo Cat', 'command': 'toggle_bongo', 'order': 84, 'icon': 'application'}),
            Contribution(kind='menu', id='switch_mode', data={
                'label': '切换 Bongo Cat 键鼠/双爪模式', 'command': 'switch_mode', 'order': 85, 'icon': 'sparkles'}),
            Contribution(kind='settings_page', id='bongo_feiyu', data={
                'title': BongoPage.title, 'order': 665, 'icon': 'application'}),
        ),
        runtime_factory=lambda _: runtime,
        settings_factory=lambda host: BongoPage(host, runtime),
    )
