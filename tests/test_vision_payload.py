# -*- coding: utf-8 -*-
"""「图 → 模型载荷」单源守卫：五条产品路径共用一份缩放/编码/base64 实现。

这一层的有意差异（PNG 还是 JPEG、长边上限 768 还是 1568、质量参数）都留在各自
调用点，属于产品决定；本文件守的是**机制不许再被抄一份**：

1. ``test_*_bytes_are_the_plain_*``：共享实现的产出必须与"手工调一次库"逐字节
   相同——收敛前这四条流水线各自内联，收敛后一个字节都不能变；
2. ``test_every_call_site_goes_through_the_shared_implementation``：把共享函数换成
   记账替身，断言八条真实路径各自恰好命中一次（"改一处 vs 改八处"的那条判据）；
3. ``test_both_backends_apply_the_same_geometry_rule``：Qt 与 PIL 两个后端实现不同，
   但**几何规则是同一份**，同输入必须落到同一目标尺寸。
"""

from __future__ import annotations

import base64
import io
import threading

import pytest
from PIL import Image
from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtWidgets import QApplication

from pet import desktop_facts, vision, vision_payload
from pet.screen_capture import vision_bridge

# 几何覆盖：不足上限 / 恰好等于上限 / 刚过一像素 / 常见分辨率 / 竖屏 /
# 极端长宽比 / 极窄 / 1×1。
GEOMETRY = [
    ("under", 300, 200),
    ("exact_edge", 768, 400),
    ("one_over", 769, 400),
    ("fhd", 1920, 1080),
    ("portrait", 1080, 1920),
    ("wide", 3000, 400),
    ("thin_tall", 5, 4000),
    ("thin_wide", 4001, 7),
    ("pixel", 1, 1),
]

_TILE = 64
_TILE_ROWS = [
    bytes(value for x in range(_TILE)
          for value in ((x * 7 + y * 3) % 256, (x * 5 + y) % 256, (y * 11 + x) % 256))
    for y in range(_TILE)
]


@pytest.fixture(scope="module", autouse=True)
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _raw(width: int, height: int) -> bytes:
    """确定性像素（无随机数：两次运行必须逐字节可比；平铺只为生成得快）。"""
    repeats = width // _TILE + 1
    return b"".join((_TILE_ROWS[y % _TILE] * repeats)[: width * 3] for y in range(height))


def _qt_image(width: int, height: int):
    from PySide6.QtGui import QImage

    image = QImage(_raw(width, height), width, height, width * 3,
                   QImage.Format.Format_RGB888)
    return image.copy()


def _pil_image(width: int, height: int) -> Image.Image:
    return Image.frombytes("RGB", (width, height), _raw(width, height))


def _plain_qt_bytes(image, image_format, quality=-1) -> bytes:
    """手工调一次 Qt 编码器（完全不经过被测模块）。"""
    buffer = QBuffer()
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    try:
        assert image.save(buffer, image_format, quality)
        return bytes(buffer.data())
    finally:
        buffer.close()


# ------------------------------------------------------------------ 逐字节等价


@pytest.mark.parametrize("name,width,height", GEOMETRY)
def test_qt_png_bytes_are_the_plain_qt_encode(name, width, height):
    """agent 内联 PNG：共享实现 == 缩放后直接 ``QImage.save("PNG")``。

    PNG 无损，逐字节相同等价于像素完全相同；这条把"收敛不许动字节"钉死。
    """
    from pet.chat.screen_access import QtScreenAccess

    image = _qt_image(width, height)
    payload, out_width, out_height = QtScreenAccess().encode_png(image, max_edge=1568)

    scaled = vision_payload.scale_qt_image(image, 1568)
    assert payload == _plain_qt_bytes(scaled, "PNG")
    assert (out_width, out_height) == (scaled.width(), scaled.height())


@pytest.mark.parametrize("name,width,height", GEOMETRY)
def test_qt_jpeg_bytes_are_the_plain_qt_encode(name, width, height):
    """框选问答 JPEG：共享实现 == 缩放后直接 ``QImage.save("JPEG", 质量)``。"""
    image = _qt_image(width, height)
    payload = vision_bridge.image_to_jpeg_bytes(image, max_edge=768, quality=70)
    assert payload == _plain_qt_bytes(vision_payload.scale_qt_image(image, 768), "JPEG", 70)


@pytest.mark.parametrize("name,width,height", GEOMETRY)
def test_pil_jpeg_bytes_are_the_plain_pil_encode(name, width, height):
    """看看屏幕 / 主动识屏 JPEG：共享实现 == 手工 resize + convert + save。

    收敛前这段公式在 ``pet/vision.py`` 与 ``pet/proactive`` 各写过一遍（后者那份
    与 ``screen_jpeg`` 逐字节相同）；这条守住它只剩一份。
    """
    image = _pil_image(width, height)
    payload = vision.screen_jpeg(image)

    scale = vision.MAX_EDGE / max(width, height, 1)
    expected = image
    if scale < 1.0:
        expected = image.resize(
            (max(1, round(width * scale)), max(1, round(height * scale))), Image.LANCZOS)
    buffer = io.BytesIO()
    expected.convert("RGB").save(buffer, "JPEG", quality=vision.JPEG_QUALITY)
    assert payload == buffer.getvalue()


@pytest.mark.parametrize("media_type", ["image/png", "image/jpeg"])
def test_data_uri_shape(media_type):
    payload = b"\x89PNG\r\n\x1a\n" + bytes(range(32))
    assert vision_payload.data_uri(payload, media_type) == (
        f"data:{media_type};base64," + base64.b64encode(payload).decode("ascii"))


# ------------------------------------------------------- 几何规则（两后端同一份）


@pytest.mark.parametrize("name,width,height", GEOMETRY)
@pytest.mark.parametrize("max_edge", [768, 1568])
def test_both_backends_apply_the_same_geometry_rule(name, width, height, max_edge):
    """两个后端实现不同（Qt Smooth / PIL LANCZOS），几何**规则**必须是同一份。"""
    qt_size = _size(vision_payload.scale_qt_image(_qt_image(width, height), max_edge))
    pil_size = vision_payload.scale_pil_image(_pil_image(width, height), max_edge).size

    # 规则本体：长边恰好是上限（图本来就够小则原样）、不放大、短边不塌到 0。
    assert max(qt_size) == max(pil_size) == min(max_edge, max(width, height))
    assert min(qt_size) >= 1 and min(pil_size) >= 1
    # 短边口径允许差一像素：Qt 在 scaled() 内部取整、PIL 走 round()（见已知差异用例）。
    assert abs(qt_size[0] - pil_size[0]) <= 1
    assert abs(qt_size[1] - pil_size[1]) <= 1


def test_the_two_backends_round_the_short_side_differently():
    """已知且**刻意保留**的一像素差：1366×768 缩到长边 768。

    Qt：``QImage.scaled`` 内部按整数比例算，得到 (768, 431)；
    PIL：这里用 ``round(768 * 0.5622)``，得到 (768, 432)。

    拉齐这两者就得改掉其中一条产品路径今天已经发出的像素（Qt 侧改缩放调用、
    PIL 侧改取整方式），不属于"收敛重复"，所以差异保留。这条用例把它钉成
    **已知事实**：一旦某天两边真的对齐了、或差得更多，这里会红，届时按实测更新
    模块 docstring，而不是让一个没人知道的偏差继续漂。
    """
    assert _size(vision_payload.scale_qt_image(_qt_image(1366, 768), 768)) == (768, 431)
    assert vision_payload.scale_pil_image(_pil_image(1366, 768), 768).size == (768, 432)


def _size(image) -> tuple[int, int]:
    return (int(image.width()), int(image.height()))


def test_an_image_that_already_fits_is_returned_untouched():
    """已经在上限内的图不重采样：返回原对象（重采样会改像素，不是无损操作）。"""
    image = _qt_image(300, 200)
    assert vision_payload.scale_qt_image(image, 768) is image
    assert vision_payload.scale_qt_image(image, 300) is image

    pil = _pil_image(300, 200)
    assert vision_payload.scale_pil_image(pil, 768) is pil
    assert vision_payload.scale_pil_image(pil, 300) is pil


def test_extreme_aspect_ratio_never_collapses_the_short_side():
    """5×4000 缩到长边 768 → 短边留 1px（不能被 round 成 0）。"""
    assert vision_payload.scale_pil_image(_pil_image(5, 4000), 768).size == (1, 768)
    assert vision_payload.scale_pil_image(_pil_image(4001, 7), 768).size == (768, 1)


# ------------------------------------------------------------------ 退化输入


def test_a_null_image_is_refused_with_the_same_vocabulary():
    from PySide6.QtGui import QImage

    with pytest.raises(vision_payload.PayloadEncodeError):
        vision_payload.encode_qt_image(QImage(), "PNG")
    with pytest.raises(vision_payload.PayloadEncodeError):
        vision_payload.encode_qt_image(QImage(), "JPEG", 70)
    # PayloadEncodeError 是 RuntimeError 子类：各调用点既有的 except 子句不受影响。
    assert issubclass(vision_payload.PayloadEncodeError, RuntimeError)
    # 框选问答保留自己那句"没有可发送的画面"（ValueError），显式早于编码器。
    with pytest.raises(ValueError):
        vision_bridge.image_to_jpeg_bytes(QImage(), max_edge=768, quality=70)


def test_zero_max_edge_disables_the_cap_for_both_backends():
    """``max_edge <= 0`` 是"不设上限"，不是"缩到 0 像素"（两个后端同语义）。"""
    image = _qt_image(1200, 800)
    assert vision_payload.scale_qt_image(image, 0) is image
    pil = _pil_image(1200, 800)
    assert vision_payload.scale_pil_image(pil, 0) is pil


# ------------------------------------------------- 八条真实路径共用一份实现


class _FrameReady:
    def __init__(self, sink):
        self._sink = sink

    def emit(self, jpeg_bytes, *_rest):
        self._sink.append(jpeg_bytes)


class _WorkerSelf:
    """``ProactiveScreenWatcher._worker_capture`` 真正会碰的那三个属性。"""

    def __init__(self, sink):
        self._bridge = type("Bridge", (), {"frame_ready": _FrameReady(sink)})()
        self._worker_busy = True

    def _bridge_alive(self):
        return True


class _FrameSelf:
    """``ProactiveScreenWatcher._on_frame_ready`` 需要的最小监视器面。"""

    def __init__(self, dispatched):
        self.cfg = type("Cfg", (), {"get": staticmethod(lambda _key, default=None: {
            "enabled": True, "pre_cue": False, "whitelist": ["code.exe"], "daily_cap": 15,
        })})
        self._generation = 0
        self._last_dhash = None
        self._worker_busy = False
        self._request_in_flight = False
        self.limiter = type("Limiter", (), {"dry_run": False,
                                            "try_acquire": lambda _self: (True, "ok")})()
        self.win = type("Win", (), {"hold_bubble": lambda *_a: None,
                                    "show_bubble": lambda *_a, **_k: None})()
        self.memory = type("Mem", (), {"latest": lambda _self: None})()
        self._dispatched = dispatched

    def _resolve_vision_provider(self, _eff):
        return object(), "sys"

    def _worker_request_vision(self, jpeg_bytes, *_rest):
        self._dispatched.append(jpeg_bytes)


class _ChatConfig:
    def __init__(self):
        from pet.chat.models import ProviderConfig

        self._provider = ProviderConfig.from_dict("probe", {"model": "m", "api_key": "k"})

    def chat_settings(self):
        settings = type("Settings", (), {})()
        settings.active_config = self._provider
        settings.default_system_prompt = "sys"
        return settings

    def resolve_api_key(self, _provider):
        return "k"


def _counting(monkeypatch) -> dict:
    """把共享实现换成"记账 + 真实执行"的替身，返回调用计数器。

    计数挂在 ``pet.vision_payload`` 的模块属性上——产品代码一律用
    ``vision_payload.xxx`` 限定名调用，于是谁自己抄一份实现都会让对应计数少一次
    （这正是本测试要抓的东西）。
    """
    counts: dict[str, int] = {}
    for name in ("data_uri", "encode_pil_jpeg", "encode_qt_image",
                 "scale_pil_image", "scale_qt_image"):
        original = getattr(vision_payload, name)

        def wrapper(*args, _original=original, _name=name, **kwargs):
            counts[_name] = counts.get(_name, 0) + 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(vision_payload, name, wrapper)
    return counts


def _hits(counts: dict, action) -> dict:
    """跑一次 ``action``，返回它命中的共享函数次数（隐含"其余一次都不碰"）。"""
    before = dict(counts)
    action()
    return {name: total - before.get(name, 0)
            for name, total in counts.items() if total != before.get(name, 0)}


def test_every_call_site_goes_through_the_shared_implementation(monkeypatch):
    """八条路径各命中一次共享实现——这是"换实现只改一处"的机器判据。

    路径清单就是收敛前各自内联的那几处：看看屏幕全屏、主动识屏 worker、主动
    识屏主线程槽、框选问答 JPEG、agent 内联 PNG 的编码，加三处 base64 组包。
    """
    from pet.chat import agent_screen
    from pet.chat.screen_access import QtScreenAccess
    from pet.proactive import ProactiveScreenWatcher
    from pet.screen_capture.vision_bridge import VisionConversation

    counts = _counting(monkeypatch)
    pil_image = _pil_image(120, 90)
    qt_image = _qt_image(120, 90)

    # ① 看看屏幕：抓来的 PIL 图 → JPEG
    assert _hits(counts, lambda: vision.screen_jpeg(pil_image)) == {
        "scale_pil_image": 1, "encode_pil_jpeg": 1}

    # ② 主动识屏 worker：真实 _worker_capture（含 dHash、降采样、编码）
    sink = []
    monkeypatch.setattr(desktop_facts, "foreground_window_info", lambda: {
        "hwnd": 1, "pid": 2, "process": "code.exe", "title": "t", "rect": (0, 0, 1, 1)})
    monkeypatch.setattr(vision, "capture_window_rect", lambda _rect: pil_image)
    assert _hits(counts, lambda: ProactiveScreenWatcher._worker_capture(
        _WorkerSelf(sink), (0, 0, 120, 90),
        {"hwnd": 1, "process": "code.exe", "title": "t"}, {}, 0)) == {
        "scale_pil_image": 1, "encode_pil_jpeg": 1}
    assert sink, "worker 没有吐出 JPEG"

    # ③ 主动识屏主线程槽：调用方直接给 PIL 图（不降采样，只走编码器）
    dispatched = []

    class _SyncThread:
        def __init__(self, target=None, args=(), **_kw):
            self._target, self._args = target, args

        def start(self):
            self._target(*self._args)

    monkeypatch.setattr(threading, "Thread", _SyncThread)
    assert _hits(counts, lambda: ProactiveScreenWatcher._on_frame_ready(
        _FrameSelf(dispatched), pil_image, "code.exe | t", 1, 0x1234, {})) == {
        "encode_pil_jpeg": 1}
    assert dispatched, "主线程槽没有派发请求"

    # ④ 框选问答：QImage → JPEG
    assert _hits(counts, lambda: vision_bridge.image_to_jpeg_bytes(
        qt_image, max_edge=768, quality=70)) == {
        "scale_qt_image": 1, "encode_qt_image": 1}

    # ⑤ agent 内联 PNG：QImage → PNG
    assert _hits(counts, lambda: QtScreenAccess().encode_png(
        qt_image, max_edge=1568)) == {"scale_qt_image": 1, "encode_qt_image": 1}

    # ⑥ agent 挂图：PNG bytes → data URI
    assert _hits(counts, lambda: agent_screen.attach_pending_images(
        [{"role": "user", "content": "看看"}],
        [agent_screen.PendingImage(png=b"png", width=1, height=1)])) == {"data_uri": 1}

    # ⑦ 框选问答浮窗首轮：JPEG bytes → data URI
    sent = []
    monkeypatch.setattr(vision, "post_vision_messages",
                        lambda messages, _p: sent.append(messages) or "答")
    conversation = VisionConversation(_ChatConfig())
    conversation.start(qt_image)
    assert _hits(counts, lambda: conversation.ask("这是什么？")) == {"data_uri": 1}

    # ⑧ vision 自己的组包：JPEG bytes → data URI
    captured = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, *_args):
            import json

            return json.dumps(
                {"choices": [{"message": {"content": "好"}, "finish_reason": "stop"}]}
            ).encode("utf-8")

    def _fake_urlopen(request, *_args, **_kwargs):
        captured["body"] = request.data
        return _Resp()

    from pet.chat.models import ProviderConfig

    monkeypatch.setattr(vision.urllib.request, "urlopen", _fake_urlopen)
    provider = ProviderConfig.from_dict("p", {"model": "deepseek-v4-flash", "api_key": "k"})
    assert _hits(counts, lambda: vision._post_vision_request(
        b"\xff\xd8jpeg", "code.exe | t", "sys", provider)) == {"data_uri": 1}
    assert captured["body"], "没有真的走到请求体组装"
