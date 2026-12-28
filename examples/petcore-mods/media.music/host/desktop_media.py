"""Desktop media adapters. Called by the music sampling/control worker, never the GUI."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import subprocess
import sys


@dataclass(frozen=True, slots=True)
class Track:
    target: str
    title: str
    artist: str
    position: float | None
    duration: float
    playing: bool
    browser: bool = False

    @property
    def player(self) -> str:
        if self.target in ('com.apple.Music', 'com.spotify.client'):
            return 'Music' if self.target == 'com.apple.Music' else 'Spotify'
        return self.target.removeprefix(_PREFIX).split('.')[0]


_PREFIX = 'org.mpris.MediaPlayer2.'
_PLAYER = 'org.mpris.MediaPlayer2.Player'
_METHOD = {'pause': 'PlayPause', 'next': 'Next', 'prev': 'Previous', 'stop': 'Stop'}


def _dbus(service, interface, method, args=()):
    from PySide6.QtDBus import QDBus, QDBusConnection, QDBusMessage

    path = '/org/freedesktop/DBus' if service == 'org.freedesktop.DBus' else '/org/mpris/MediaPlayer2'
    call = QDBusMessage.createMethodCall(service, path, interface, method)
    call.setAutoStartService(False)
    call.setArguments(list(args))
    reply = QDBusConnection.sessionBus().call(call, QDBus.CallMode.Block, 200)
    if reply.type() != QDBusMessage.MessageType.ReplyMessage:
        raise OSError('MPRIS session unavailable')
    return reply.arguments()


def _properties(service):
    # PySide6 exposes a{sv} as an opaque QDBusArgument (read cursor not bound).
    # Ask the system bus client for a typed JSON response. Keep the packaged
    # GLib and Qt libraries out of this host executable.
    env = os.environ.copy()
    if getattr(sys, 'frozen', False):
        env['LD_LIBRARY_PATH'] = env.get('LD_LIBRARY_PATH_ORIG', '')
    result = subprocess.run(
        ['/usr/bin/busctl', '--user', '--json=short', '--auto-start=no', '--timeout=250ms',
         'call', service, '/org/mpris/MediaPlayer2', 'org.freedesktop.DBus.Properties', 'GetAll', 's', _PLAYER],
        check=True, capture_output=True, encoding='utf-8', timeout=0.35, env=env,
    )
    props = {k: v['data'] for k, v in json.loads(result.stdout)['data'][0].items()}
    props['Metadata'] = {k: v['data'] for k, v in props.get('Metadata', {}).items()}
    return props


def _mpris():
    bus = 'org.freedesktop.DBus'
    names = sorted(n for n in _dbus(bus, bus, 'ListNames')[0] if n.startswith(_PREFIX))
    result = []
    for service in names:
        try:
            props = _properties(service)
            meta = props.get('Metadata') or {}
            artists = meta.get('xesam:artist') or []
            position = props.get('Position')
            player = service[len(_PREFIX):].split('.')[0].lower()
            result.append(Track(
                service, str(meta.get('xesam:title') or ''),
                artists if isinstance(artists, str) else ', '.join(artists),
                max(0, float(position) / 1e6) if position is not None else None,
                max(0, float(meta.get('mpris:length') or 0) / 1e6),
                props.get('PlaybackStatus') == 'Playing',
                player.startswith(('firefox', 'chromium', 'chrome', 'brave', 'microsoft-edge', 'opera', 'vivaldi')),
            ))
        except (OSError, TypeError, ValueError, AttributeError, KeyError, IndexError, subprocess.SubprocessError):
            # A player can vanish between ListNames and GetAll.
            continue
    if names and not result:
        raise OSError('MPRIS metadata unavailable')
    return result


# Fixed script and player IDs only. Never interpolate titles/artist names into a command.
_SCRIPT = '''
function run(argv) {
    const [target, action] = argv, tracks = [];
    for (const id of ["com.apple.Music", "com.spotify.client"]) {
        if (target && id !== target) continue;
        let app;
        try { app = Application(id); } catch (e) { continue; }
        if (!app.running()) continue;
        if (action) {
            if (action === "pause") app.playpause();
            else if (action === "next") app.nextTrack();
            else if (action === "prev") app.previousTrack();
            else if (action === "stop" && id === "com.apple.Music") app.stop();
            else if (action === "stop") app.pause();
            return "true";
        }
        const state = app.playerState();
        if (state === "stopped") continue;
        const t = app.currentTrack();
        tracks.push([id, t.name() || "", t.artist() || "", app.playerPosition(),
                     t.duration() / (id === "com.spotify.client" ? 1000 : 1), state === "playing"]);
    }
    return JSON.stringify(action ? false : tracks);
}
'''


def _apple(target='', action=''):
    reply = subprocess.run(['/usr/bin/osascript', '-l', 'JavaScript', '-e', _SCRIPT, target, action],
                           capture_output=True, encoding='utf-8', check=True, timeout=1.8)
    return json.loads(reply.stdout)


def tracks():
    if sys.platform == 'linux':
        return _mpris()
    return [Track(*row) for row in _apple()]


def command(target, action):
    if sys.platform == 'linux':
        _dbus(target, _PLAYER, _METHOD[action])
    elif not _apple(target, action):
        raise OSError('player exited')
