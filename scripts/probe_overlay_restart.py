"""Replay a geometry save and overlay restart in two isolated Qt processes.

Run with the project's Python, e.g. python -B scripts/probe_overlay_restart.py
--platform windows --case crowded. JSON on stdout; diagnostics on stderr.
Qt frame pixels are not a screen capture or evidence of DWM composition.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
CASES = {
    'control': ((.2, .2), (.5, .5), (.8, .8)),
    'out-of-range': ((1.10625, .50625), (-1., 2.), (.5, -1.)),
    'crowded': ((1.10625, .50625),) + ((1.02, .5),) * 16,
}
GEOMETRY_KEYS = ('rx', 'ry', 'scale', 'screen_name', 'facing')


def rect(value):
    return [value.x(), value.y(), value.width(), value.height()]


def point(value):
    return [value.x(), value.y()]


def native_window(window):
    import ctypes as ct
    from ctypes import wintypes as wt

    user = ct.WinDLL('user32')
    dwm = ct.WinDLL('dwmapi')
    handle = wt.HWND(int(window.winId()))

    def call(lib, name, types, result):
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = types, result
        return fn

    def read_rect(name):
        bounds = wt.RECT()
        result = call(user, name, [wt.HWND, ct.POINTER(wt.RECT)], ct.c_int)(
            handle, ct.byref(bounds))
        coords = [bounds.left, bounds.top, bounds.right - bounds.left, bounds.bottom - bounds.top]
        return result, coords if result else None

    region_kind, clip = read_rect('GetWindowRgnBox')
    cloak = wt.DWORD()
    hr = call(dwm, 'DwmGetWindowAttribute', [wt.HWND, wt.DWORD, ct.c_void_p, wt.DWORD],
              ct.c_long)(handle, 14, ct.byref(cloak), ct.sizeof(cloak))
    return {
        'hwnd': int(window.winId()),
        'visible': bool(call(user, 'IsWindowVisible', [wt.HWND], wt.BOOL)(handle)),
        'exstyle': hex(call(user, 'GetWindowLongW', [wt.HWND, ct.c_int], wt.LONG)(handle, -20)),
        'dpi': call(user, 'GetDpiForWindow', [wt.HWND], wt.UINT)(handle),
        'rect_px': read_rect('GetWindowRect')[1],
        'client_rect_px': read_rect('GetClientRect')[1],
        'region_kind': region_kind,
        'explicit_hrgn_box_px': clip,
        'dwm_cloaked': cloak.value if hr == 0 else None,
        'dwm_cloaked_hresult': hr,
    }


def pixels(image):
    from PIL import Image
    from PySide6.QtGui import QImage

    if image.isNull():
        return {'size_px': [0, 0], 'nontransparent_px': 0, 'alpha_box_px': None}
    dpr = image.devicePixelRatio()
    image = image.convertToFormat(QImage.Format.Format_RGBA8888)
    rgba = Image.frombytes('RGBA', (image.width(), image.height()), bytes(image.constBits()),
                           'raw', 'RGBA', image.bytesPerLine())
    alpha = rgba.getchannel('A')
    return {'size_px': list(rgba.size), 'dpr': dpr,
            'nontransparent_px': image.width() * image.height() - alpha.histogram()[0],
            'alpha_box_px': alpha.getbbox()}


def worker(root, platform, case, phase, fullscreen_watch):
    import logging

    from PIL import Image, ImageDraw
    from PySide6 import __version__ as pyside_version
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtGui import QGuiApplication, QImage, QPainter
    from PySide6.QtWidgets import QApplication
    from pet import catalog, feature_activation, pet_profiles
    from pet.config import Config
    from pet.library import MovieLibrary
    from pet.overlay_shell import OverlayShell
    from pet.overlay_window import OverlayWindow
    from pet.pet_sprite import PetSprite

    if fullscreen_watch == 'ambient':
        logging.basicConfig(level=logging.INFO)
    app = QApplication(['overlay-restart-probe'])
    app.setQuitOnLastWindowClosed(False)
    if app.platformName() != platform:
        raise RuntimeError(f'requested platform {platform}, got {app.platformName()}')
    config = Config(base=root / 'profile')
    assets = root / 'assets'
    screen = QGuiApplication.primaryScreen()
    cases = CASES[case]
    slots = range(len(cases))

    def disk(slot):
        data = pet_profiles.read_slot_profile(config.dir, slot).data
        return {key: data[key] for key in GEOMETRY_KEYS if key in data}

    if phase == 'save':
        (assets / 'idle').mkdir(parents=True)
        box = (212, 60, 428, 330)
        (assets / 'manifest.json').write_text(json.dumps({'body_box': box}), encoding='utf-8')
        image = Image.new('RGBA', (catalog.CANVAS_W, catalog.CANVAS_H))
        ImageDraw.Draw(image).ellipse((box[0], box[1], box[2] - 1, box[3] - 1), fill='#2ea2c1')
        image.save(assets / 'idle' / 'idle.gif', format='GIF')
        for key, value in {
            'feature_activation': {'version': feature_activation.CURRENT_VERSION, 'enabled': []},
            'allow_cross_screen': True,
            'edge_probe_enabled': True,
            'auto_hide_fullscreen': fullscreen_watch == 'ambient',
            'mouse_through': True,
            'click_sound_enabled': False,
            'collision_sound_enabled': False,
        }.items():
            config.set(key, value)
        if not config.save():
            raise RuntimeError('could not save isolated config')
        screen_names = [s.name() for s in QGuiApplication.screens()]
        for slot in slots:
            if not pet_profiles.write_profile_settings(config.dir, slot, {
                'scale': .5, 'character': 'shenshen', 'click_sound_enabled': False,
                'collision_enabled': True, 'collision_sound_enabled': False,
            }).ok:
                raise RuntimeError(f'could not seed settings for slot {slot}')
            if not pet_profiles.write_profile_geometry(config.dir, slot, {
                'rx': .5, 'ry': .5, 'screen_name': screen_names[slot % len(screen_names)],
            }).ok:
                raise RuntimeError(f'could not seed initial geometry for slot {slot}')
        if not pet_profiles.save_active_set(config.dir, list(slots), on_broken='backup-overwrite').ok:
            raise RuntimeError('could not seed active set')
    feature_activation.decide_and_freeze(config)

    class Instance:
        def _create_library(self, character_id):
            return MovieLibrary(character_id=character_id, asset_dir=assets, prewarm_enabled=False)

    instance = Instance()
    instance.config = config
    requested, spawns, saves, paint_events, drawn = {}, {}, [], {}, {}
    frames, capture_errors, fullscreen_events = [], [], []
    stage = 'startup'
    first_paint_queued = False

    class ProbeShell(OverlayShell):
        def _build_tray(self):
            return None

        def _on_fullscreen_changed(self, hit):
            super()._on_fullscreen_changed(hit)
            fullscreen_events.append({'hit': hit, 'auto_hidden': self._auto_hidden,
                                      'ticks': self.driver._tick_count})

        def _spawn_sprite_pos(self, sprite, state, screen=None):
            pos = super()._spawn_sprite_pos(sprite, state, screen)
            requested[sprite] = {'input': state, 'raw_pos': point(pos)}
            return pos

        def _spawn_slot(self, slot):
            super()._spawn_slot(slot)
            sprite = self._sprite_for_slot(slot)
            spawns[slot] = {**requested[sprite], **position(self, sprite)}

        def _save_child_geometry(self, sprite, *, slot=None, geometry=None):
            slot = self._spawned_slots[sprite] if slot is None else slot
            host_screen = self._screen_of_sprite(sprite)
            measured = geometry if geometry is not None else self._sprite_geometry(
                sprite, self._screen_rect(host_screen))
            injected = phase == 'save' and stage == 'quit'
            values = measured
            if injected:
                rx, ry = cases[slot]
                values = {**measured, 'rx': rx, 'ry': ry}
            before = disk(slot)
            ok = super()._save_child_geometry(sprite, slot=slot,
                                              geometry=values if injected else geometry)
            saves.append({'slot': slot, 'stage': stage, 'injected': injected,
                          'host_screen': host_screen.name(), 'measured': measured,
                          'supplied': values, 'disk_before': before, 'disk_after': disk(slot), 'ok': ok})
            return ok

    def position(shell, sprite):
        host = shell.host_for_sprite(sprite)
        host_screen = shell._screen_of_sprite(sprite)
        activity = shell._screen_rect(host_screen)
        return {'clamped_pos': point(sprite.pos), 'body': rect(sprite.body_rect()),
                'activity': rect(activity), 'body_inside_activity': activity.contains(sprite.body_rect()),
                'host_screen': host.screen.name(), 'placement_screen': host_screen.name(),
                'awaiting_screen': getattr(sprite, '_awaiting_screen', None),
                'probe_mode': host.probe.mode_of(sprite), 'sprite_visible': sprite.visible,
                'sprite_dpr': sprite.dpr}

    class ProbeSprite(PetSprite):
        def __init__(self, lib, pos, scale):
            super().__init__(lib, pos=pos, scale=scale)

        def paint(self, painter):
            if stage != 'capture':
                drawn[self] = drawn.get(self, 0) + 1
            super().paint(painter)

    base_paint = OverlayWindow.paintEvent

    def paint_event(window, event):
        nonlocal first_paint_queued
        if stage != 'capture':
            events = paint_events.setdefault(window, {'count': 0, 'first_region': rect(event.rect())})
            events['count'] += 1
        base_paint(window, event)
        if stage != 'capture' and phase == 'restore' and not first_paint_queued:
            first_paint_queued = True
            QTimer.singleShot(0, lambda: sample('after first paint'))

    OverlayWindow.paintEvent = paint_event
    shell = ProbeShell(app, instance, screen=screen, sprite_factory=ProbeSprite)

    def capture(label):
        nonlocal stage
        stage = 'capture'
        frame = {'sample': label, 'ticks': shell.driver._tick_count,
                 'auto_hidden': shell._auto_hidden, 'hosts': []}
        hosts = frame['hosts']
        for host in shell.hosts():
            window = host.overlay
            dpr = window.devicePixelRatioF()
            native = native_window(window) if platform == 'windows' else None
            screen_handle = window.windowHandle()
            group_frame = pixels(window.grab().toImage())
            widgets = []
            for slot in slots:
                sprite = shell._sprite_for_slot(slot)
                if sprite is None or shell.host_for_sprite(sprite) is not host:
                    continue
                area = window.rect().intersected(sprite.paint_bounds())
                image = QImage(round(area.width() * dpr), round(area.height() * dpr),
                               QImage.Format.Format_ARGB32_Premultiplied)
                if not image.isNull():
                    image.setDevicePixelRatio(dpr)
                    image.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(image)
                    painter.translate(-area.x(), -area.y())
                    sprite.paint(painter)
                    painter.end()
                widgets.append({'slot': slot, **position(shell, sprite),
                                'paint_bounds': rect(sprite.paint_bounds()),
                                'paint_calls': drawn.get(sprite, 0),
                                'isolated_clipped_frame': pixels(image)})
            hosts.append({'host_screen': host.screen.name(), 'qt_visible': window.isVisible(),
                          'qt_exposed': screen_handle.isExposed(), 'qt_geometry': rect(window.geometry()),
                          'qt_mask_bounds': rect(window.mask().boundingRect()), 'qt_dpr': dpr,
                          'native': native, 'paint_events': paint_events.get(window, {}).copy(),
                          'group_frame': group_frame, 'sprites': widgets})
        frames.append(frame)

    def sample(label):
        nonlocal stage
        try:
            capture(label)
        except Exception as exc:
            capture_errors.append(f'{label}: {type(exc).__name__}: {exc}')
        finally:
            stage = 'runtime'

    def quit_probe():
        nonlocal stage
        if phase == 'restore':
            sample('settled')
        stage = 'quit'
        app.quit()

    try:
        if phase == 'restore':
            shell.start()
            QTimer.singleShot(1500, quit_probe)
        else:
            QTimer.singleShot(0, quit_probe)
        app.exec()
    finally:
        shell.stop()
    screens = [{'name': s.name(), 'rect': rect(s.geometry()), 'available': rect(s.availableGeometry()),
                'dpr': s.devicePixelRatio()} for s in QGuiApplication.screens()]
    return {'phase': phase, 'pid': os.getpid(), 'pyside': pyside_version,
            'platform': app.platformName(), 'screens': screens, 'spawns': spawns,
            'saves': saves, 'frames': frames, 'capture_errors': capture_errors,
            'fullscreen_events': fullscreen_events,
            'final_disk': {slot: disk(slot) for slot in slots}}


def assess(saved, restored, case, platform):
    issues = list(restored['capture_errors'])
    for slot, ratios in enumerate(CASES[case]):
        key = str(slot)
        disk = saved['final_disk'][key]
        spawn = restored['spawns'].get(key)
        if (disk.get('rx'), disk.get('ry')) != ratios:
            issues.append(f'slot {slot}: old ratios did not reach disk')
        if not spawn or tuple(spawn['input'].get(k) for k in ('rx', 'ry')) != ratios:
            issues.append(f'slot {slot}: restart did not consume saved ratios')
        elif not spawn['body_inside_activity']:
            issues.append(f'slot {slot}: startup body outside placement activity')
    if not restored['frames'] or restored['frames'][-1]['sample'] != 'settled':
        return [*issues, 'no settled sample']
    hosts = restored['frames'][-1]['hosts']
    seen_slots = sorted(sprite['slot'] for h in hosts for sprite in h['sprites'])
    if seen_slots != list(range(len(CASES[case]))):
        issues.append(f'expected all slots in their hosts, got {seen_slots}')
    for host in hosts:
        if not host['sprites']:
            continue
        if not host['qt_visible'] or not host['qt_exposed']:
            issues.append(f"host {host['host_screen']}: Qt window hidden or not exposed")
        if platform == 'windows' and (not host['native']['visible'] or host['native']['dwm_cloaked']):
            issues.append(f"host {host['host_screen']}: native window hidden or cloaked")
        if not host['paint_events'].get('count') or not host['group_frame']['nontransparent_px']:
            issues.append(f"host {host['host_screen']}: no paint or transparent group frame")
        for sprite in host['sprites']:
            if (not sprite['sprite_visible'] or not sprite['paint_calls']
                    or not sprite['isolated_clipped_frame']['nontransparent_px']):
                issues.append(f"slot {sprite['slot']}: no visible paint/pixels in settled overlay")
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--platform', choices=('offscreen', 'windows'), default='offscreen')
    parser.add_argument('--case', choices=tuple(CASES), default='out-of-range')
    parser.add_argument('--fullscreen-watch', choices=('off', 'ambient'), default='off',
                        help='opt in to the real foreground fullscreen detection')
    args = parser.parse_args()
    if args.platform == 'windows' and sys.platform != 'win32':
        parser.error('windows QPA requires Windows')
    with tempfile.TemporaryDirectory(prefix='pet-restart-') as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith(('PET_', 'DSH_'))}
        env.update({k: str(root) for k in ('APPDATA', 'LOCALAPPDATA', 'HOME', 'USERPROFILE',
                                          'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME')})
        env.update(PET_PACK_DIR=str(root / 'packs'), QT_QPA_PLATFORM=args.platform,
                   PYTHONDONTWRITEBYTECODE='1')
        results = []
        for phase in ('save', 'restore'):
            result = subprocess.run(
                [sys.executable, '-B', '-c',
                 'import json, sys; from pathlib import Path; '
                 'from probe_overlay_restart import worker; '
                 'print(json.dumps(worker(Path(sys.argv[1]), *sys.argv[2:])))',
                 str(root), args.platform, args.case, phase, args.fullscreen_watch],
                cwd=REPO / 'scripts',
                env={**env, 'PYTHONPATH': str(REPO)}, check=True, timeout=45,
                stdout=subprocess.PIPE, encoding='utf-8')
            results.append(json.loads(result.stdout))
    issues = assess(*results, args.case, args.platform)
    print(json.dumps({'case': args.case, 'issues': issues, 'save': results[0], 'restore': results[1]},
                     indent=2))
    return int(bool(issues))


if __name__ == '__main__':
    raise SystemExit(main())
