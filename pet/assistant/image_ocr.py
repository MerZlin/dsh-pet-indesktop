# -*- coding: utf-8 -*-
"""默认助手发送路径上的**本地 OCR 备援**：图片没以原生视觉送出时，把图里的字交给模型。

## 为什么存在

`image_degrade` 只定义"模型拿到了什么"的闭集与措辞；它不读图片、也不跑识别。
本模块补的就是那一步：把工作区里那几份图片**副本**的字节变成"每张图有哪些文字"，
再交给 `image_degrade.produce_ocr_text` 出状态 / 出处 / 那句人话。

它**只**在一种情况下被调用（判据在 `harness_lane`）：这一轮带了图片，而且交给
Harness 的能力声明不是 ``True``——也就是图片确定**不会**以原生视觉送出。原生视觉
那一档一个字节都不读：模型真的拿到了图，再塞一段"从图里认出来的字"只会让它以为
自己只看到了转写。

## 四条纪律

1. **本机、离线、用完即走**：识别走 `pet/screen_capture/ocr.py` 的同一条 RapidOCR
   子进程（随包模型，不联网），一批图共用一个进程；超时或失败都会把进程收掉。
2. **有界**：一次最多识别 `MAX_IMAGES` 张、单张最多 `MAX_IMAGE_BYTES`，整批
   `OCR_TIMEOUT_S`。识别跑在装配上下文那条 worker 上（`panel._run_on_worker`，不设墙钟），
   所以它自己的上限就是唯一的界——超预算的那几张**明说没识别**，不静默少算。
3. **失败不装成功**：读不出来 / 解不开 / 引擎报错 → `unavailable`（带原因），
   识别跑过但一个字都没读到 → `empty_text`。两种都不许落成 `ocr_text`。
4. **不判传输**：这里不决定图片发不发（那是能力声明与 Harness 的事），只决定
   "没发的时候模型还能拿到什么"。`caption` 里那句"不是原生视觉"来自
   `image_degrade.LABEL_OCR_TEXT`，不许另写一份。

Qt 只在真要解码像素时才 import（模块顶层零 Qt）：headless 那条路径根本不调用本模块
（见 `image_degrade` 的模块说明），所以"不 import PySide6"的契约没有被改写。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass

from . import image_degrade

#: 识别引擎的名字（进 provenance 与那句人话）。
PROVIDER = "RapidOCR（本地）"
#: 一次最多识别几张：一批 2 张在普通机器上约 8 秒（冷启 1.7 s + 每张 3 s 量级），本机
#: 实测更慢；再多就要冒"备援把这一轮拖成几分钟"的险。超出的几张**明说没识别**，不静默少算。
MAX_IMAGES = 2
#: 单张图片的字节上限：超过就**明说没识别**，不把 100 MB 的图塞进识别子进程。
MAX_IMAGE_BYTES = 8 * 1024 * 1024
#: 单张图片的像素上限（约 4096×4096）：8 MiB 的压缩字节可以解出上亿像素，解码本身
#: 就会吃掉内存；超过就**明说没识别**，不拿宿主的堆去赌一张图。
MAX_IMAGE_PIXELS = 16_000_000
#: 整批识别的期限（秒）。超时只让这一轮降级成"没有文字"，不许把发送卡死。
OCR_TIMEOUT_S = 22.0


@dataclass(frozen=True)
class LocalOcrText:
    """一张图的识别结果，形状与 `image_degrade.produce_ocr_text` 的消费者一致。

    字段名与 `produce_ocr_text` 的 OCR 结果契约一致（早期另有一份同形状的云端
    OCR 类型，已随无接线模块删除）：同一种事实形状，`produce_ocr_text` 不用多认。`page_count` 是识别张数
    （一张图算一页，与文档 worker 的口径一致），不是计费页。
    """

    text: str
    source_sha256: str
    provider: str = PROVIDER
    basis: str = image_degrade.DEGRADE_OCR_TEXT
    page_count: int = 1
    request_id: str = ""
    purpose: str = ""
    elapsed_ms: int = 0
    note: str = ""


@dataclass(frozen=True)
class Degradation:
    """这一轮图片降级的事实 + 要注入正文的那一段（`text` 空 = 没有字可给模型）。"""

    state: str
    note: str = ""
    provenance: dict | None = None
    text: str = ""
    recognized: int = 0
    failed: int = 0
    skipped: int = 0


def _decode(data: bytes):
    """图片字节 → `QImage`；解不开返回 ``None``（不抛：一张坏图不该拦下整轮）。"""
    try:
        from PySide6.QtGui import QImage
    except Exception:  # noqa: BLE001 - 没有 Qt 就解不了像素，按"打不开"处理
        return None
    try:
        image = QImage.fromData(bytes(data or b""))
    except Exception:  # noqa: BLE001 - 解码器炸了也只是这一张打不开
        return None
    return None if image.isNull() else image


def _engine():
    """本机识别引擎（一批一个进程；超时按 `OCR_TIMEOUT_S`）。"""
    from ..screen_capture import ocr

    return ocr.OcrEngine(timeout=OCR_TIMEOUT_S)


def _label(staged) -> str:
    """正文里点名的那条路径（与 `files_text` 用的是同一个相对路径）。"""
    return (str(getattr(staged, "relative", "") or "").strip()
            or str(getattr(staged, "name", "") or "").strip()
            or "（未命名图片）")


def _read(staged) -> tuple[bytes, str]:
    """读一份副本 → ``(字节, 读不出来的原因)``；两者只有一个非空。"""
    path = str(getattr(staged, "path", "") or "").strip()
    if not path:
        return b"", "这份副本没有路径"
    try:
        size = os.path.getsize(path)
    except OSError as error:
        return b"", f"读不到这份副本（{type(error).__name__}）"
    if size > MAX_IMAGE_BYTES:
        return b"", f"这张图太大（{size} 字节，上限 {MAX_IMAGE_BYTES}），这次没有识别"
    try:
        with open(path, "rb") as handle:
            return handle.read(), ""
    except OSError as error:
        return b"", f"读不到这份副本（{type(error).__name__}）"


def _join_notes(*groups) -> str:
    parts = [str(part).strip() for part in groups if str(part or "").strip()]
    return "；".join(parts)


def degrade(candidates, *, engine=None) -> Degradation:
    """这一轮图片的本地 OCR 降级（一批一个进程；任何失败都只降级，不抛）。

    `candidates` 是 `harness_attachments.image_candidates` 的产物（`StagedFile` 序列）；
    `engine` 是测试/调用方的注入缝（需要 `.recognize_many([QImage])`）。
    """
    staged = list(candidates or ())
    if not staged:
        return Degradation(state=image_degrade.DEGRADE_NATIVE)

    selected, rest = staged[:MAX_IMAGES], staged[MAX_IMAGES:]
    items: list[tuple[int, str, bytes, object]] = []
    failures: list[tuple[int, str]] = []
    for index, candidate in enumerate(selected):
        label = _label(candidate)
        data, problem = _read(candidate)
        if problem:
            failures.append((index, problem))
            continue
        image = _decode(data)
        if image is None:
            failures.append((index, "打不开（不是能解码的图片）"))
            continue
        pixels = int(image.width()) * int(image.height())
        if pixels > MAX_IMAGE_PIXELS:
            failures.append((
                index,
                f"像素太多（{image.width()}×{image.height()}，上限 {MAX_IMAGE_PIXELS}），"
                "这次没有识别"))
            continue
        items.append((index, label, data, image))

    skipped_note = (f"另有 {len(rest)} 张这次没有识别（一次最多识别 {MAX_IMAGES} 张）"
                    if rest else "")

    if not items:
        reason = _join_notes(
            "；".join(f"{_label(selected[index])}：{problem}"
                      for index, problem in failures),
            skipped_note,
        ) or "这些图片都没能读出来"
        return Degradation(
            state=image_degrade.DEGRADE_UNAVAILABLE,
            note=reason,
            failed=len(failures),
            skipped=len(rest),
        )

    try:
        engine = engine if engine is not None else _engine()
        lines_per_image = engine.recognize_many([image for _i, _l, _d, image in items])
    except Exception as error:  # noqa: BLE001 - 引擎失败只能说"没有文字"，不能装作认出来了
        # 交给 `produce_ocr_text` 的**同一条**失败口径：它会落成 `unavailable` 并带上原因，
        # 而"有没有产出 ocr_text"这个判断只有那一处。
        failure = error

        def _raiser(_name, _data):
            raise failure

        state, note, _provenance = image_degrade.produce_ocr_text(
            [(label, data) for _i, label, data, _image in items], ocr=_raiser)
        return Degradation(
            state=state,
            note=_join_notes(note, skipped_note),
            failed=len(failures) + len(items),
            skipped=len(rest),
        )

    from ..screen_capture import ocr

    rendered = {index: ocr.render_text(lines)
                for (index, _l, _d, _image), lines
                in zip(items, lines_per_image or ())}
    texts = {hashlib.sha256(data).hexdigest(): rendered[index]
             for index, _l, data, _image in items}

    def _read_one(_name: str, data: bytes):
        digest = hashlib.sha256(data).hexdigest()
        return LocalOcrText(text=texts.get(digest, ""), source_sha256=digest)

    state, note, provenance = image_degrade.produce_ocr_text(
        [(label, data) for _i, label, data, _image in items], ocr=_read_one)
    recognized = sum(1 for text in rendered.values() if str(text).strip())
    failure_note = "；".join(f"{_label(selected[index])}：{problem}"
                            for index, problem in failures)
    note = _join_notes(note, failure_note, skipped_note)
    if state == image_degrade.DEGRADE_OCR_TEXT and recognized == 0:
        # 识别跑过了，但一个字都没读到：这不是 `ocr_text`（模型什么文字也没拿到）。
        state = image_degrade.DEGRADE_EMPTY_TEXT

    failure_by_index = dict(failures)
    entries: list[tuple[str, str, str]] = [
        (_label(candidate), rendered.get(index, ""), failure_by_index.get(index, ""))
        for index, candidate in enumerate(selected)
    ]
    entries.extend((_label(candidate), "", f"这次没有识别（一次最多识别 {MAX_IMAGES} 张）")
                   for candidate in rest)

    block = (image_degrade.render_ocr_block(entries, engine_note=note)
             if state == image_degrade.DEGRADE_OCR_TEXT else "")
    return Degradation(
        state=state,
        note=note,
        provenance=provenance,
        text=block,
        recognized=recognized,
        failed=len(failures),
        skipped=len(rest),
    )


__all__ = [
    "Degradation",
    "LocalOcrText",
    "MAX_IMAGES",
    "MAX_IMAGE_BYTES",
    "MAX_IMAGE_PIXELS",
    "OCR_TIMEOUT_S",
    "PROVIDER",
    "degrade",
]
