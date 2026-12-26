# -*- coding: utf-8 -*-
"""云端 OCR（DeepSeek ``POST /v1/tools/ocr``）—— **用户显式开的可选档**，不是默认。

## 为什么它只补一个洞 — 以及它今天**没有接线**（2026-12-10 复核）

本地 RapidOCR（``pet/screen_capture/ocr.py``）仍是默认档：离线、0 元、隐私不出机器。
默认助手那条发送路径在图片没有以原生视觉送出时，已经在准备 worker 上跑一次本机识别
（``pet/assistant/image_ocr.py`` → ``image_degrade.produce_ocr_text``），所以
``ocr_text`` 那一档**已经有生产者**了。

本模块是另一条「云端识别」的实现，**没有任何生产调用点**：``pet/`` 里零处调用
``ocr_cloud.recognize``，设置页也没有开关。它是一份可用但**未接上**的能力——报告与
注释都按这个事实写，谁要说"云端识别在跑"，先给出调用点。真接上时的职责是：用户显式
选「云端识别」时给 ``ocr_text`` 补一个生产者，并把 provenance 写全（``basis=ocr_text``
/ provider / page_count / 源 SHA）。

**它不许做的事**：不许把云端识别结果写成 ``native_image``（那是「模型真的看过图」的唯一
含义）；不许在本地能做的时候自己偷偷改成云端（计费与隐私都是用户的选择权）；不许在 UI
线程里跑（一次识别暖态 2.65 秒/页，冷启实测 23.8 秒）。

## 三条实测事实 → 实现里的三处

1. **HTTP 200 + ``error`` 体**：垃圾文件伪装 ``.png`` 传上去，状态 200、body 是
   ``{"error": {"message": "...not supported"}}``。只看状态码的客户端会当成成功，于是
   「模型读到了图里的字」这句话变成假的。→ :data:`ERROR_BODY_CODE`，**按失败记账**。
2. **冷启动 23.8 秒、暖态 2.65 秒/页**，服务端从上传开始算总时长硬限 **180 秒**。
   → :data:`DEFAULT_DEADLINE_S` ≥180；首请求慢要**说出来**（:func:`cold_start_note`），
   否则用户以为卡死。
3. **计费按 ``page_count``**（¥1.5/千页），不是按 token；断开连接**不**取消，仍会跑完并
   计费。所以不能拿「断开」当省钱手段，也不能把 ``usage`` 当计费依据。

限额（实测）：文件 ≤100 MiB、≤1000 页、上传 ≤120s 且停顿 ≤30s、账号同时 ≤15 个识别。
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass

from . import image_degrade

PROVIDER_ID = "deepseek.ocr"
ENDPOINT = "https://api.deepseek.com/v1/tools/ocr"
#: 服务端从上传开始算的**总时长硬限**。我们的 deadline 只能比它长，不能比它短——
#: 短了就是「我们自己先放弃了」却会被说成「服务没答」。
DEFAULT_DEADLINE_S = 180.0
#: 冷启动那一次实测 23.8 秒；超过这个阈值就要告诉用户「不是卡死，是首次预热」。
COLD_START_WARN_MS = 5_000

PURPOSE_TEXT = "text_recognition"
PURPOSE_LAYOUT = "rich_layout_recognition"

#: 原因码：与 ``availability()`` 一致，服务层据此选提示。
DISABLED_CODE = "ocr_cloud_disabled"
MISSING_CREDENTIAL = "ocr_cloud_missing_credential"
#: 200 但 body 里有 ``error``——非标准失败，最容易踩的坑。
ERROR_BODY_CODE = "ocr_cloud_error_body"
HTTP_ERROR_CODE = "ocr_cloud_http_error"
BAD_SHAPE_CODE = "ocr_cloud_bad_shape"
TIMEOUT_CODE = "ocr_cloud_timeout"


class CloudOcrError(RuntimeError):
    """云端识别失败；``code`` 与 :func:`availability` 的原因码同一套写法。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class OcrText:
    """一次云端识别的结果**连同它的出处**（出处不是可选项）。"""

    text: str
    basis: str
    provider: str
    page_count: int
    source_sha256: str
    request_id: str
    purpose: str
    elapsed_ms: int = 0
    note: str = ""


# ------------------------------------------------------------------ 纯层


def availability(*, enabled: bool, api_key: str) -> str:
    """空串 = 可用。**用户没开**与**开了没 Key** 是两个不同的原因码。

    「没开」要用户去设置里打开；「没 Key」要用户去填值。用同一个码会把两句不同的
    「怎么办」压成一句。
    """
    if not enabled:
        return DISABLED_CODE
    if not str(api_key or "").strip():
        return MISSING_CREDENTIAL
    return ""


def cold_start_note(*, first_call: bool, elapsed_ms: int) -> str:
    """首请求慢要说出来；暖态慢不必（那只是这一页复杂）。"""
    if not first_call:
        return ""
    if int(elapsed_ms or 0) < COLD_START_WARN_MS:
        return ""
    seconds = int(elapsed_ms) / 1000.0
    return (
        f"云端识别首次请求要预热（实测冷启约 23.8 秒，这次用了 {seconds:.1f} 秒）；"
        "之后同一批会快很多"
    )


def provenance(result: OcrText) -> dict:
    """进 turn 事实的那份 provenance：少一样都不算「说得清出处」。"""
    return {
        "basis": result.basis,
        "provider": result.provider,
        "pageCount": int(result.page_count),
        "sourceSha256": result.source_sha256,
        "requestId": result.request_id,
        "purpose": result.purpose,
    }


def provenance_note(result: OcrText) -> str:
    """一行给用户/模型看的出处（``degradation_sentence`` 的 ``engine_note``）。"""
    digest = (result.source_sha256 or "")[:12]
    parts = [
        result.provider,
        f"{int(result.page_count)} 页",
        result.purpose,
    ]
    if digest:
        parts.append(f"源 {digest}")
    if result.request_id:
        parts.append(f"request {result.request_id[:20]}")
    return " · ".join(parts)


# ------------------------------------------------------------------ IO 层


def _post_ocr(
    data: bytes, filename: str, purpose: str, key: str, deadline_s: float
) -> tuple[int, bytes]:
    """一次 multipart 请求 → ``(状态码, body)``。

    **只有两个字段**（``file`` 与 ``purpose``）：多一个直接 400 ``Unknown field name``。
    这里刻意把 HTTP 错误转成返回值而不是抛异常——状态码与 body 一起交给
    :func:`recognize` 判，才不会出现「两个地方各自解释一次失败」。
    """
    boundary = f"----dshpet{uuid.uuid4().hex}"
    safe_name = str(filename or "upload.bin").replace('"', "_")
    body = bytearray()
    body += f"--{boundary}\r\n".encode()
    body += (
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    body += data
    body += b"\r\n"
    body += f"--{boundary}\r\n".encode()
    body += b'Content-Disposition: form-data; name="purpose"\r\n\r\n'
    body += purpose.encode()
    body += b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    request = urllib.request.Request(
        ENDPOINT,
        data=bytes(body),
        method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {key}",
            "X-Request-Id": str(uuid.uuid4()),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=float(deadline_s)) as response:
            return int(getattr(response, "status", 200) or 200), response.read()
    except urllib.error.HTTPError as error:
        try:
            payload = error.read()
        except Exception:  # noqa: BLE001 - 读不出 body 就只说状态码
            payload = b""
        return int(error.code), payload or b""


def recognize(
    data: bytes,
    *,
    filename: str,
    api_key: str,
    enabled: bool = True,
    purpose: str = PURPOSE_TEXT,
    deadline_s: float = DEFAULT_DEADLINE_S,
    first_call: bool = False,
) -> OcrText:
    """识别一张图/一份文档的一页或多页 → :class:`OcrText`（带出处）。

    **阻塞调用**：必须跑在后台线程 / 文档 worker 进程里，绝不许落 UI 线程（暖态
    2.65 秒/页，冷启 23.8 秒）。
    """
    reason = availability(enabled=enabled, api_key=api_key)
    if reason:
        raise CloudOcrError(
            reason,
            "云端识别没打开" if reason == DISABLED_CODE else "云端识别缺 API Key",
        )
    if purpose not in (PURPOSE_TEXT, PURPOSE_LAYOUT):
        raise CloudOcrError(
            BAD_SHAPE_CODE,
            f"purpose 只能是 {PURPOSE_TEXT} 或 {PURPOSE_LAYOUT}（端点只认这两个）",
        )
    payload = bytes(data or b"")
    if not payload:
        raise CloudOcrError(BAD_SHAPE_CODE, "没有可识别的字节（空文件）")
    started = time.monotonic()
    try:
        status, body = _post_ocr(
            payload, filename, purpose, str(api_key).strip(), float(deadline_s)
        )
    except (TimeoutError, OSError) as error:
        # socket.timeout 在 3.10+ 就是 TimeoutError；两者都按「我们等到 deadline 还没答」处理。
        if isinstance(error, TimeoutError) or "timed out" in str(error).lower():
            raise CloudOcrError(
                TIMEOUT_CODE,
                f"云端识别在 {int(float(deadline_s))} 秒内没有返回（服务端硬限 180 秒）；"
                "这次没有结果，也还没有产生可用的文字",
            ) from error
        raise CloudOcrError(HTTP_ERROR_CODE, f"云端识别连不上：{error}") from error
    elapsed_ms = int((time.monotonic() - started) * 1000)

    if status != 200:
        detail = _error_message(body) or f"HTTP {status}"
        raise CloudOcrError(HTTP_ERROR_CODE, f"云端识别失败（HTTP {status}）：{detail}")
    try:
        parsed = json.loads(body.decode("utf-8", "replace"))
    except Exception as error:  # noqa: BLE001 - 非 JSON 就是非 JSON
        raise CloudOcrError(
            BAD_SHAPE_CODE, f"云端识别的响应不是 JSON（{type(error).__name__}）：{body[:120]!r}"
        ) from error
    if not isinstance(parsed, dict):
        raise CloudOcrError(BAD_SHAPE_CODE, "云端识别的响应不是一个对象")
    if parsed.get("error"):
        # ① 最要紧的一条：状态 200，body 里是 error。当成成功就是把「没识别」说成「识别了」。
        raise CloudOcrError(
            ERROR_BODY_CODE,
            f"云端识别返回 HTTP 200 但正文是错误：{_error_message(body)}",
        )
    pages = parsed.get("pages")
    if not isinstance(pages, list) or not pages:
        raise CloudOcrError(BAD_SHAPE_CODE, "云端识别的响应里没有 pages")
    texts: list[str] = []
    for page in pages:
        if isinstance(page, dict):
            texts.append(str(page.get("text") or "").strip())
        else:
            raise CloudOcrError(BAD_SHAPE_CODE, "pages 里的元素不是对象")
    text = "\n".join(piece for piece in texts if piece)
    if not text:
        raise CloudOcrError(BAD_SHAPE_CODE, "云端识别返回了空文本（没有可引用的字）")
    page_count = int(parsed.get("page_count") or len(pages))
    return OcrText(
        text=text,
        basis=image_degrade.DEGRADE_OCR_TEXT,
        provider=PROVIDER_ID,
        page_count=page_count,
        source_sha256=hashlib.sha256(payload).hexdigest(),
        request_id=str(parsed.get("id") or ""),
        purpose=str(parsed.get("purpose") or purpose),
        elapsed_ms=elapsed_ms,
        note=cold_start_note(first_call=first_call, elapsed_ms=elapsed_ms),
    )


def _error_message(body: bytes) -> str:
    """从错误体里抠出服务端自己那句话（它比我们猜的准得多）。"""
    try:
        parsed = json.loads((body or b"").decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return (body or b"").decode("utf-8", "replace")[:200]
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error)[:200]
        if error:
            return str(error)[:200]
        return str(parsed.get("message") or "")[:200]
    return str(parsed)[:200]


__all__ = [
    "BAD_SHAPE_CODE",
    "COLD_START_WARN_MS",
    "CloudOcrError",
    "DEFAULT_DEADLINE_S",
    "DISABLED_CODE",
    "ENDPOINT",
    "ERROR_BODY_CODE",
    "HTTP_ERROR_CODE",
    "MISSING_CREDENTIAL",
    "OcrText",
    "PROVIDER_ID",
    "PURPOSE_LAYOUT",
    "PURPOSE_TEXT",
    "TIMEOUT_CODE",
    "availability",
    "cold_start_note",
    "provenance",
    "provenance_note",
    "recognize",
]
