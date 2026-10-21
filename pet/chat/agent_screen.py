# -*- coding: utf-8 -*-
"""Personal Agent v1-alpha：屏幕感知工具（纯编排，不直接 import Qt）。

设计稿：`.scratch/personal-agent/SPEC-v1-alpha-screen.md`。

两个工具：

- ``screen_ocr``：抓屏 → 可选区域裁剪 → 本地 OCR → 文本回传（≤4000 字符）；
- ``screen_look``：抓屏 → 内存中缩放（长边 ≤1568）→ PNG 字节记为「待附带图片」，
  工具结果只回尺寸；最终回答请求由 ``providers.py`` 把这些图挂进用户消息。

线程边界（spec 的 spike 结论）：

- **截图必须经过注入的 GUI marshal 回调**。工具循环跑在聊天工作线程，而 Qt 的
  抓屏（Windows 原生 BitBlt）只在 GUI 线程上赌得起；本模块只调用
  ``runtime.screen_access.marshal(lambda: access.capture(...))``，自己不认识 Qt。
- 缩放/编码/OCR 都在 worker 线程：``encode_png`` / ``ocr`` 由 UI 装配层注入的
  适配器实现，本模块只传 QImage（不透明对象）或字节。

隐私：

- 图只在内存里流转，不落盘；
- 审计只记区域与尺寸（``audit_args``），不记 OCR 正文、不记截图内容；
- ``screen_look`` 的工具描述原文写明「截图会作为图片发给你配置的模型服务」。

门控：``screen_look`` 只在 ``runtime.vision_ready`` 为真时注册（vision 模块激活
且视觉配置可用，fail-closed）；``screen_ocr`` 只要求 GUI 抓屏通道存在。
"""

from __future__ import annotations

import base64
import json
import logging
import math
from dataclasses import dataclass
from typing import Any

from .agent_tools import ToolOutcome, ToolSpec

log = logging.getLogger(__name__)

__all__ = [
    "CapturedFrame",
    "PendingImage",
    "SCREEN_LOOK_MAX_EDGE",
    "SCREEN_LOOK_QUESTION_MAX_CHARS",
    "SCREEN_OCR_MAX_CHARS",
    "ScreenCaptureError",
    "ScreenOcrUnavailable",
    "attach_pending_images",
    "clamp_region",
    "screen_tools",
    "vision_ready",
]

#: OCR 结果进上下文的字符上限（spec §工具语义）。
SCREEN_OCR_MAX_CHARS = 4000
#: 最终回答附带图片的长边上限；1568 是常见多模态模型的安全边长。
SCREEN_LOOK_MAX_EDGE = 1568
#: question 只作为最终回答的补充说明，留一个够用又不至于撑爆上下文的长度。
SCREEN_LOOK_QUESTION_MAX_CHARS = 2000

_INVALID_REGION = "区域参数无效，已改为全屏"
_OUTSIDE_REGION = "区域超出屏幕，已改为全屏"


class ScreenCaptureError(RuntimeError):
    """抓屏/截图编码失败；``code`` 与审计原因码同值。"""

    code = "screen_capture_failed"


class ScreenOcrUnavailable(RuntimeError):
    """本地 OCR 引擎缺席或识别失败。"""

    code = "screen_ocr_unavailable"


@dataclass(frozen=True)
class CapturedFrame:
    """GUI 线程抓到的画面 + 纯数据元信息。

    ``image`` 是 UI 适配器给的 QImage（本模块不认识它，只原样转交给
    ``encode_png`` / ``ocr``）；尺寸一律是**实际参与后续处理的像素尺寸**。
    """

    image: Any
    width: int
    height: int
    region: tuple[int, int, int, int] | None = None
    full_width: int = 0
    full_height: int = 0
    note: str = ""


@dataclass(frozen=True)
class PendingImage:
    """本轮等待挂进最终回答的截图（PNG 字节 + 尺寸，不落盘）。"""

    png: bytes
    width: int
    height: int
    question: str = ""


def clamp_region(raw, screen_width: int | None = None, screen_height: int | None = None) -> tuple[tuple[int, int, int, int] | None, str]:
    """把模型给的 region 归一成逻辑像素矩形；非法/越界一律回退全屏并说明。

    region 口径是 ``[x1, y1, x2, y2]``（屏幕局部逻辑像素，左上闭、右下开）。
    任何一项不满足都返回 ``(None, 说明)``——**宁可不裁，也不裁到一块模型没
    要求的区域**。``screen_width`` / ``screen_height`` 未知时只做结构校验，边界
    校验交给真正抓屏的 GUI 适配器再做一次（它才知道 dpr 后的设备像素尺寸）。
    """
    if raw is None:
        return None, ""
    value = raw
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None, _INVALID_REGION
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None, _INVALID_REGION
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError, OverflowError):
        return None, _INVALID_REGION
    if not all(math.isfinite(item) for item in numbers):
        return None, _INVALID_REGION
    x1, y1, x2, y2 = (int(round(item)) for item in numbers)
    if x1 < 0 or y1 < 0 or x2 <= x1 or y2 <= y1:
        return None, _INVALID_REGION
    if screen_width is not None and screen_height is not None:
        width, height = int(screen_width), int(screen_height)
        if width <= 0 or height <= 0:
            return None, _INVALID_REGION
        if x2 > width or y2 > height:
            return None, _OUTSIDE_REGION
    return (x1, y1, x2, y2), ""


def _audit_args(frame: CapturedFrame) -> dict:
    """审计只记区域/尺寸，不记 OCR 正文或图片内容。"""
    return {
        "screen_region": list(frame.region) if frame.region is not None else None,
        "screen_width": int(frame.width),
        "screen_height": int(frame.height),
        "screen_full_width": int(frame.full_width),
        "screen_full_height": int(frame.full_height),
    }


def _capture(access, region):
    """经注入的 GUI marshal 回调抓一帧；任何异常都收口成 ScreenCaptureError。"""
    try:
        frame = access.marshal(lambda: access.capture(region))
    except ScreenCaptureError:
        raise
    except Exception as exc:  # noqa: BLE001 - 截图边界：失败必须变成可读工具结果
        log.warning("屏幕感知：抓屏失败 (%s)", type(exc).__name__)
        raise ScreenCaptureError("截取屏幕失败，没有拿到画面") from exc
    if frame is None or getattr(frame, "image", None) is None:
        raise ScreenCaptureError("截取屏幕失败，没有拿到画面")
    try:
        width, height = int(frame.width), int(frame.height)
    except (TypeError, ValueError):
        raise ScreenCaptureError("截取屏幕失败，画面尺寸无效") from None
    if width <= 0 or height <= 0:
        raise ScreenCaptureError("截取屏幕失败，画面尺寸无效")
    return frame


def _screen_ocr(access, args: dict) -> ToolOutcome:
    region, note = clamp_region(args.get("region"))
    status = ("👀 正在识别屏幕…",)
    try:
        frame = _capture(access, region)
    except ScreenCaptureError as exc:
        return ToolOutcome(str(exc), False, status, code=exc.code,
                           audit_args={"screen_region": list(region) if region else None})
    note = frame.note or note
    try:
        text = str(access.ocr(frame.image) or "").strip()
    except ScreenOcrUnavailable as exc:
        return ToolOutcome(str(exc) or "本地文字识别不可用", False, status,
                           code=ScreenOcrUnavailable.code, audit_args=_audit_args(frame))
    except Exception as exc:  # noqa: BLE001 - OCR 引擎边界：失败降级为可读结果
        log.warning("屏幕感知：OCR 失败 (%s)", type(exc).__name__)
        return ToolOutcome("本地文字识别失败，请稍后再试", False, status,
                           code=ScreenOcrUnavailable.code, audit_args=_audit_args(frame))

    truncated = len(text) > SCREEN_OCR_MAX_CHARS
    body = text[:SCREEN_OCR_MAX_CHARS]
    if truncated:
        body += "\n…（已截断）"
    if not body:
        body = "没有识别到文字。"
    if note:
        body += f"\n（{note}）"
    return ToolOutcome(body, True, status + (f"　已识别 {len(text)} 字",),
                       audit_args=_audit_args(frame))


def _screen_look(access, pending, args: dict) -> ToolOutcome:
    question = str(args.get("question") or "").strip()[:SCREEN_LOOK_QUESTION_MAX_CHARS]
    status = ("👀 正在看屏幕…",)
    try:
        frame = _capture(access, None)
    except ScreenCaptureError as exc:
        return ToolOutcome(str(exc), False, status, code=exc.code,
                           audit_args={"screen_region": None})
    try:
        png, width, height = access.encode_png(frame.image, max_edge=SCREEN_LOOK_MAX_EDGE)
        png = bytes(png)
        width, height = int(width), int(height)
        if not png or width <= 0 or height <= 0:
            raise ValueError("empty screenshot")
    except Exception as exc:  # noqa: BLE001 - 编码边界：失败必须收口
        log.warning("屏幕感知：截图编码失败 (%s)", type(exc).__name__)
        return ToolOutcome("截取屏幕后编码图片失败", False, status,
                           code=ScreenCaptureError.code, audit_args=_audit_args(frame))

    image = PendingImage(png=png, width=width, height=height, question=question)
    try:
        pending.append(image)
    except Exception:  # noqa: BLE001 - 没有运行时容器就 fail-closed
        return ToolOutcome("没有可以挂载截图的回答上下文", False, status,
                           code=ScreenCaptureError.code, audit_args=_audit_args(frame))
    text = f"已截图（{width}×{height}）"
    return ToolOutcome(text, True, status + (f"　{text}",), audit_args=_audit_args(frame))


def _ocr_parameters() -> dict:
    return {
        "type": "object",
        "properties": {
            "region": {
                "type": "array",
                "items": {"type": "number"},
                "minItems": 4,
                "maxItems": 4,
                "description": "可选的屏幕区域 [x1,y1,x2,y2]，屏幕局部逻辑像素；缺省或非法时为全屏",
            },
        },
    }


def _look_parameters() -> dict:
    return {
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "可选：你想从画面里了解什么"},
        },
    }


def screen_tools(runtime) -> list:
    """按运行时门控装配屏幕感知工具；没有 GUI 抓屏通道时一个都不挂。"""
    access = getattr(runtime, "screen_access", None)
    if access is None:
        return []
    tools = [
        ToolSpec(
            "screen_ocr",
            "识别用户当前屏幕上的文字（本地 OCR，不联网、不落盘）。可选 region 用屏幕局部逻辑像素 "
            "[x1,y1,x2,y2] 指定区域；越界或非法会改为全屏并在结果里说明。",
            _ocr_parameters(),
            lambda args: _screen_ocr(access, args),
        ),
    ]
    if bool(getattr(runtime, "vision_ready", False)):
        tools.append(ToolSpec(
            "screen_look",
            "看用户当前的屏幕画面，用于回答「我现在在做什么/看看我的屏幕」这类请求。"
            "截图会作为图片发给你配置的模型服务；只驻留内存、不落盘。可选 question 说明你想看什么。",
            _look_parameters(),
            lambda args: _screen_look(access, getattr(runtime, "pending_images", None), args),
        ))
    return tools


def vision_ready(config) -> bool:
    """视觉门控（fail-closed）：vision 模块激活 + 当前 provider 有可用视觉配置。

    与 ``pet/vision.py`` 同口径复用 ``vision_same_as_chat`` / ``vision_model`` /
    ``vision_base_url`` / ``vision_api_key`` 这组既有配置；没有新增 config 键。
    """
    try:
        from .. import feature_activation

        if not feature_activation.is_active("vision"):
            return False
    except Exception:  # noqa: BLE001 - 激活层不可用按未激活处理
        return False
    try:
        settings = config.chat_settings()
        provider = settings.active_config
    except Exception:  # noqa: BLE001 - 配置面不可用按未配置处理
        return False
    if provider is None:
        return False
    if bool(getattr(provider, "vision_same_as_chat", True)):
        return bool(str(getattr(provider, "model", "") or "").strip()
                    and str(getattr(provider, "base_url", "") or "").strip())
    model = str(getattr(provider, "vision_model", "") or "").strip()
    base_url = str(getattr(provider, "vision_base_url", "") or getattr(provider, "base_url", "") or "").strip()
    vision_key = str(getattr(provider, "vision_api_key", "") or "").strip()
    vision_key_ref = str(getattr(provider, "vision_api_key_ref", "") or "").strip()
    # 独立视觉端点与 pet/vision.py 同口径：只认视觉自己的 Key（含钥匙串引用），
    # 缺失即视为未配置（fail-closed，绝不回退聊天 Key）。
    return bool(model and base_url and (vision_key or vision_key_ref))


def attach_pending_images(messages, images) -> list:
    """把本轮待附带截图挂到最后一条用户消息；不修改调用方传入的对象。

    content part 形状与 ``pet/chat/widgets.py`` 的 ``image_payloads`` 完全一致：
    ``{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}``。
    """
    pending = [image for image in (images or ()) if isinstance(image, PendingImage) and image.png]
    if not pending:
        return messages
    outgoing = [dict(item) if isinstance(item, dict) else item for item in messages]
    index = next(
        (i for i in range(len(outgoing) - 1, -1, -1)
         if isinstance(outgoing[i], dict) and outgoing[i].get("role") == "user"),
        None,
    )
    if index is None:
        return outgoing
    message = outgoing[index]
    content = message.get("content")
    if isinstance(content, list):
        parts = list(content)
    else:
        parts = [{"type": "text", "text": str(content or "")}]
    questions = [image.question for image in pending if image.question]
    if questions:
        note = "；".join(questions)[:SCREEN_LOOK_QUESTION_MAX_CHARS]
        parts.append({"type": "text", "text": f"（关于截图：{note}）"})
    for image in pending:
        encoded = base64.b64encode(image.png).decode("ascii")
        parts.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{encoded}"},
        })
    outgoing[index] = {**message, "content": parts}
    return outgoing
