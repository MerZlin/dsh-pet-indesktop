# -*- coding: utf-8 -*-
"""抓屏适配器：把 `agent_screen` 的抓屏/编码/OCR 需求接到真实 GUI 线程与真实屏幕。

从 `pet/chat/widgets.py` 拆出的唯一归属地（4.5.0 C 线）：这是"屏幕感知工具的宿主
适配层"，与聊天窗的控件树无关，只是由聊天窗在初始化时创建并注入工具循环。

职责边界（原样保留）：

- ``marshal``：唯一线程跳板，GUI 线程执行抓屏；
- ``capture``：隐藏自家窗口 → 等一帧 → 抓屏 →（可选）裁剪 → 还原窗口；
- ``encode_png`` / ``ocr``：在 worker 线程做缩放/编码/本地 OCR；
- ``_GuiInvoker.invoke``：可调用对象跨线程投递 + 阻塞取回（worker → GUI）。

``hider_factory`` / ``grabber`` / ``screen_getter`` / ``settler`` 全部可注入：
offscreen 测试用假宿主钉死顺序与线程，不碰真实屏幕。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QBuffer, QIODevice, QMetaObject, QObject, QRect, Qt, Slot

from .agent_screen import CapturedFrame, ScreenCaptureError, ScreenOcrUnavailable, clamp_region


class _GuiInvoker(QObject):
    """把一个可调用对象投递到本对象所属线程执行，并阻塞调用方取回结果。

    屏幕感知工具跑在聊天工作线程；抓屏必须回 GUI 线程（spec 的 spike 结论）。
    本对象在 UI 装配层（ChatWindow 初始化）创建，线程亲和性即 GUI 线程。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._fn = None
        self._result = None
        self._error = None

    @Slot()
    def _run(self):
        fn, self._fn = self._fn, None
        try:
            self._result = fn()
        except BaseException as exc:  # noqa: BLE001 - 异常原样抛回调用方线程
            self._error = exc

    def invoke(self, fn):
        from PySide6.QtCore import QCoreApplication, QThread

        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() == app.thread():
            return fn()
        self._fn = fn
        self._error = None
        QMetaObject.invokeMethod(self, "_run", Qt.ConnectionType.BlockingQueuedConnection)
        if self._error is not None:
            error, self._error = self._error, None
            raise error
        result, self._result = self._result, None
        return result


class QtScreenAccess:
    """UI 装配层注入给 agent_screen 的抓屏适配器。

    职责边界：
    - ``marshal``：唯一线程跳板，GUI 线程执行抓屏；
    - ``capture``：隐藏自家窗口 → 等一帧 → 抓屏 →（可选）裁剪 → 还原窗口；
    - ``encode_png`` / ``ocr``：在 worker 线程做缩放/编码/本地 OCR。

    ``hider_factory`` / ``grabber`` / ``screen_getter`` / ``settler`` 全部可注入：
    offscreen 测试用假宿主钉死顺序与线程，不碰真实屏幕。
    """

    def __init__(self, parent=None, *, hider_factory=None, grabber=None, screen_getter=None, settler=None):
        self._invoker = _GuiInvoker(parent)
        self._hider_factory = hider_factory
        self._grabber = grabber
        self._screen_getter = screen_getter
        self._settler = settler

    def marshal(self, fn):
        return self._invoker.invoke(fn)

    def _screen(self):
        if self._screen_getter is not None:
            return self._screen_getter()
        from PySide6.QtGui import QGuiApplication

        return QGuiApplication.primaryScreen()

    def _hider(self):
        if self._hider_factory is not None:
            return self._hider_factory()
        from ..screen_capture.host import WindowHider, visible_top_level_windows

        return WindowHider(visible_top_level_windows())

    def _grab(self, screen):
        if self._grabber is not None:
            return self._grabber(screen)
        from ..screen_capture.pixels import grab_screen_image

        return grab_screen_image(screen)

    def _wait(self, screen):
        if self._settler is not None:
            self._settler(screen)
            return
        from ..screen_capture.controller import settle_before_grab

        settle_before_grab(screen)

    def capture(self, region):
        """在 GUI 线程抓一帧；隐藏/还原自家窗口复用 screen_capture.host 口径。"""
        screen = self._screen()
        if screen is None:
            raise ScreenCaptureError("没有可用的屏幕")
        hider = self._hider()
        try:
            hider.hide_all()
            self._wait(screen)
            image = self._grab(screen)
        finally:
            hider.restore_all()
        if image is None or image.isNull():
            raise ScreenCaptureError("截取屏幕失败，没有拿到画面")

        full_width, full_height = int(image.width()), int(image.height())
        geometry = screen.geometry() if callable(getattr(screen, "geometry", None)) else None
        logical_width = int(geometry.width()) if geometry is not None else full_width
        logical_height = int(geometry.height()) if geometry is not None else full_height
        actual_region, note = clamp_region(region, logical_width, logical_height)
        if actual_region is not None:
            dpr = float(screen.devicePixelRatio() or 1.0)
            left = int(round(actual_region[0] * dpr))
            top = int(round(actual_region[1] * dpr))
            width = int(round((actual_region[2] - actual_region[0]) * dpr))
            height = int(round((actual_region[3] - actual_region[1]) * dpr))
            rect = QRect(left, top, width, height).intersected(image.rect())
            if rect.isEmpty():
                actual_region, note = None, "区域超出屏幕，已改为全屏"
            else:
                image = image.copy(rect)
                image.setDevicePixelRatio(1.0)

        from ..screen_capture.pixels import to_srgb8

        image = to_srgb8(image)
        return CapturedFrame(
            image=image,
            width=int(image.width()),
            height=int(image.height()),
            region=actual_region,
            full_width=full_width,
            full_height=full_height,
            note=note,
        )

    def encode_png(self, image, *, max_edge):
        """worker 线程：长边缩到 ``max_edge`` 后编码 PNG（内存，不落盘）。"""
        scaled = image
        longest = max(int(image.width()), int(image.height()))
        if max_edge > 0 and longest > max_edge:
            scaled = image.scaled(
                int(max_edge), int(max_edge),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        if scaled.isNull():
            raise ScreenCaptureError("截图缩放失败")
        buffer = QBuffer()
        if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
            raise ScreenCaptureError("无法打开内存缓冲用于编码截图")
        try:
            if not scaled.save(buffer, "PNG"):
                raise ScreenCaptureError("截图编码失败")
            return bytes(buffer.data()), int(scaled.width()), int(scaled.height())
        finally:
            buffer.close()

    def ocr(self, image):
        """worker 线程：复用 screen_capture 的本地 OCR 引擎 seam。"""
        from ..screen_capture.actions import resolve_ocr_engine

        engine = resolve_ocr_engine()
        if engine is None:
            raise ScreenOcrUnavailable("本地文字识别引擎尚未接入")
        try:
            return str(engine(image) or "")
        except Exception as exc:  # noqa: BLE001 - OCR 引擎边界：降级为可读原因
            logging.getLogger(__name__).warning("屏幕 OCR 失败：%s", type(exc).__name__)
            raise ScreenOcrUnavailable("本地文字识别失败，请稍后再试") from exc
