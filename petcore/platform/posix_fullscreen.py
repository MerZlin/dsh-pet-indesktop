"""Read only window IDs, layers and geometry. Never request capture or titles."""
from __future__ import annotations

import ctypes as C
from functools import lru_cache
import os

_P = C.c_void_p
_U = C.c_uint32


def _typed(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


class _ScreenIterator(C.Structure):
    _fields_ = [('data', C.POINTER(_U)), ('rem', C.c_int), ('index', C.c_int)]


class _Xcb:
    def __init__(self):
        from .x11_input import _Cookie
        lib = C.CDLL('libxcb.so.1')
        self.connect = _typed(lib, 'xcb_connect', _P, C.c_char_p, C.POINTER(C.c_int))
        self.disconnect = _typed(lib, 'xcb_disconnect', None, _P)
        self.failed = _typed(lib, 'xcb_connection_has_error', C.c_int, _P)
        self.setup = _typed(lib, 'xcb_get_setup', _P, _P)
        self.screens = _typed(lib, 'xcb_setup_roots_iterator', _ScreenIterator, _P)
        self.advance = _typed(lib, 'xcb_screen_next', None, C.POINTER(_ScreenIterator))
        self.atom = _typed(lib, 'xcb_intern_atom', _Cookie, _P, C.c_uint8, C.c_uint16, C.c_char_p)
        self.atom_reply = _typed(lib, 'xcb_intern_atom_reply', _P, _P, _Cookie, _P)
        self.get = _typed(lib, 'xcb_get_property', _Cookie, _P, C.c_uint8, _U, _U, _U, _U, _U)
        self.reply = _typed(lib, 'xcb_get_property_reply', _P, _P, _Cookie, _P)
        self.value = _typed(lib, 'xcb_get_property_value', C.POINTER(_U), _P)
        self.length = _typed(lib, 'xcb_get_property_value_length', C.c_int, _P)
        self.free = _typed(C.CDLL(None), 'free', None, _P)

    def read(self, conn, window, atom, kind):
        request = self.get(conn, 0, window, atom, kind, 0, 128)
        reply = self.reply(conn, request, None)
        if not reply:
            return []
        try:
            return self.value(reply)[:self.length(reply) // 4] if C.c_uint8.from_address(reply + 1).value == 32 else []
        finally:
            self.free(reply)

    def probe(self):
        index = C.c_int()
        conn = self.connect(None, C.byref(index))
        if not conn:
            return False, 'X11 连接不可用'
        try:
            if self.failed(conn):
                return False, 'X11 连接不可用'
            screens = self.screens(self.setup(conn))
            for _ in range(index.value):
                self.advance(C.byref(screens))
            if not screens.rem:
                return False, '没有 X11 屏幕'
            root = screens.data[0]
            names = (b'_NET_ACTIVE_WINDOW', b'_NET_WM_STATE', b'_NET_WM_STATE_FULLSCREEN', b'_NET_WM_PID')
            requests = [self.atom(conn, 1, len(name), name) for name in names]
            atoms = []
            for req in requests:
                reply = self.atom_reply(conn, req, None)
                if not reply:
                    return False, '无法读取窗口管理器状态'
                try:
                    atoms.append(_U.from_address(reply + 8).value)
                finally:
                    self.free(reply)
            active, state, full, pid = atoms
            if not all(atoms[:3]):
                return False, '窗口管理器未提供 EWMH 状态'
            windows = self.read(conn, root, active, 33)  # WINDOW
            if not windows or not windows[0]:
                return False, '没有活动的 X11 窗口'
            window = windows[0]
            if pid and self.read(conn, window, pid, 6) == [os.getpid()]:  # CARDINAL
                return False, '桌宠自身窗口'
            return full in self.read(conn, window, state, 4), 'X11 活动窗口全屏标记'  # ATOM
        finally:
            self.disconnect(conn)


@lru_cache(maxsize=1)
def _xcb():
    return _Xcb()


def x11_fullscreen():
    if not os.environ.get('DISPLAY'):
        return False, '没有 X11 DISPLAY'
    return _xcb().probe()


class _Rect(C.Structure):
    _fields_ = [(k, C.c_double) for k in ('x', 'y', 'w', 'h')]


def first_visible_fullscreen(windows, screens):
    # A hidden native toolbar at y=-44 is still listed as an on-screen window
    # during a transition to a full-screen space. Ignore off-display surfaces.
    for rect in windows:
        if not any(rect.x < d.x + d.w and d.x < rect.x + rect.w and
                   rect.y < d.y + d.h and d.y < rect.y + rect.h for d in screens):
            continue
        return any(all(abs(getattr(rect, k) - getattr(d, k)) <= 2 for k in ('x', 'y', 'w', 'h'))
                   for d in screens)
    return False


class _Quartz:
    def __init__(self):
        cg = C.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
        cf = C.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
        self.windows = _typed(cg, 'CGWindowListCopyWindowInfo', _P, _U, _U)
        self.count = _typed(cf, 'CFArrayGetCount', C.c_long, _P)
        self.at = _typed(cf, 'CFArrayGetValueAtIndex', _P, _P, C.c_long)
        self.get = _typed(cf, 'CFDictionaryGetValue', _P, _P, _P)
        self.number = _typed(cf, 'CFNumberGetValue', C.c_bool, _P, C.c_long, _P)
        self.rect = _typed(cg, 'CGRectMakeWithDictionaryRepresentation', C.c_bool, _P, C.POINTER(_Rect))
        self.displays = _typed(cg, 'CGGetActiveDisplayList', C.c_int, _U, C.POINTER(_U), C.POINTER(_U))
        self.bounds = _typed(cg, 'CGDisplayBounds', _Rect, _U)
        self.release = _typed(cf, 'CFRelease', None, _P)
        self.keys = {k: _P.in_dll(cg, 'kCGWindow' + k).value for k in ('Layer', 'Bounds', 'OwnerPID')}

    def integer(self, window, key):
        ref = self.get(window, self.keys[key])
        value = C.c_int32()
        if ref and self.number(ref, 3, C.byref(value)):
            return value.value
        return None

    def probe(self):
        displays, count = (_U * 32)(), _U()
        if self.displays(len(displays), displays, C.byref(count)):
            return False, '无法读取显示器范围'
        screens = [self.bounds(n) for n in displays[:count.value]]
        windows = self.windows(1 | 16, 0)  # on-screen only, exclude desktop elements
        if not windows:
            return False, '当前会话没有窗口'
        def ordinary_windows():
            for i in range(self.count(windows)):
                win = self.at(windows, i)
                if self.integer(win, 'Layer') != 0 or self.integer(win, 'OwnerPID') == os.getpid():
                    continue
                rect = _Rect()
                data = self.get(win, self.keys['Bounds'])
                if data and self.rect(data, C.byref(rect)) and rect.w >= 32 and rect.h >= 32:
                    yield rect

        try:
            return first_visible_fullscreen(ordinary_windows(), screens), 'macOS 前台窗口与屏幕范围'
        finally:
            self.release(windows)


@lru_cache(maxsize=1)
def _quartz():
    return _Quartz()


def mac_fullscreen():
    return _quartz().probe()
