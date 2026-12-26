# -*- coding: utf-8 -*-
"""文档 worker：把「长文档解析」搬到一个**可以杀**的进程里，顺便让扫描件真能读（W14-D3）。

两件事在同一个后端里解决，因为它们本来就是同一条路：

1. **可终止**。Rust 侧 ``doc.read`` 的 PDF 分支原来是 ``spawn_blocking`` +
   ``catch_unwind``：线程池没有取消钩子，``catch_unwind`` 只接 panic 不接循环
   （B07 的决定记录：``evidence/45/H0-FIX-W5A-2026-11-15.md`` §④）。现在解析跑在
   **本模块这个子进程**里，父进程 kill 它 —— 超时、取消都能真的停下。协议见
   ``crates/pet-tools/src/doc_worker.rs``（一行一条 JSON：请求 / ``progress`` / ``reply``）。
2. **扫描件可读**。产品早就有 QtPdf（``pet/chat/pdf_document.py``）和本地 OCR
   （``pet/screen_capture/ocr.py``），缺的只是接线。这里逐页取文字层；**没有文字层
   的页**按既有降级闭集渲染成位图并交给**同一个** ``ocr.worker_command()`` 识别。
   不引入第二套 PDF 引擎，也不新写一套 OCR。

五条纪律，每条都对应一种会出错的写法：

* **一个数字要能追到页、块、源图**。每页带回 ``basis``
  （``text_layer`` / ``ocr_text`` / ``empty_page`` / ``unreadable``）、``blocks``
  （带框与分值）、``renderSha256``（识别那张位图的摘要）与 ``ocrModelDigest``；
  源文件摘要 ``sourceSha256`` 由本进程重算并核对 —— 一份不属于这些字节的文字不是证据。
* **整批一个识别进程**。作者实测单次识别 2.9–3.4 s、冷启另 1.7 s；20 页按"每页冷启"
  要多付三十多秒，全是重复加载。一批图交给同一个工作进程（``--frames N``），
  进程仍然在批次结束时退出（内存照旧还给操作系统）。
* **空不等于空**。识别跑过、没读到字 ⇒ ``unreadable`` + 原因；没有文字层且没开识别
  ⇒ ``empty_page`` + 原因。两种都不许写成"这份文档什么也没说"。
* **不从 OCR 猜结构**。识别块只有文字/分值/框；表格线与图表像素不会被解释成表格。
  ``document.tables`` 恒为 0 且答复里说明原因 —— 想读图表就用视觉模型看渲染图。
* **本地优先**。识别只走随包 RapidOCR（``resources/rapidocr_models/``，PP-OCRv6）；
  云端识别是 W10 的另一条可选路，本模块一个字节都不碰它：默认部署不认识任何网络。

入口形态与 ``pet/assistant/host_services.py`` 一致：源码态
``python pet/document_worker.py --serve-stdio``，冻结态 ``<exe> --document-worker``
（内部子命令登记在 ``pet/__main__.py`` 与 ``packaging/pet_entry*.py``）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from importlib.machinery import PathFinder
from pathlib import Path
from typing import Any, Callable, Iterable

#: 协议版本，与 Rust 侧 ``DOC_WORKER_PROTOCOL`` 是同一个数字。
PROTOCOL_VERSION = 1

#: 冻结包里的内部子命令（exe 自己就是解释器）。
DOCUMENT_WORKER_ARG = "--document-worker"
#: 源码态跑本文件时的形态。
SERVE_STDIO_ARG = "--serve-stdio"

#: 渲染预算：150 DPI、单页不超过 8M 像素。两个都是**处理预算**，不是识别质量承诺
#: （设计文档 D3 明确写了这一点）。
DEFAULT_DPI = 150
MAX_PIXELS_PER_PAGE = 8_000_000
MAX_PAGES_PER_BATCH = 20

#: 降级闭集：一页的文字从哪来。与 Rust 侧 ``doc_worker::BASES`` 逐项相同。
BASIS_TEXT_LAYER = "text_layer"
BASIS_OCR_TEXT = "ocr_text"
BASIS_EMPTY_PAGE = "empty_page"
BASIS_UNREADABLE = "unreadable"

HERE = Path(__file__).resolve()
_REPO_ROOT = HERE.parents[1]


class DocumentWorkerUnavailable(RuntimeError):
    """这套部署里起不了文档 worker（没有解释器 / 冻结入口没登记这条子命令）。"""


def helper_argv() -> list[str]:
    """交给 Harness 的那条命令（声明里的 ``documentWorker.command``）。

    冻结态用 exe 自己 + 内部子命令；源码态用当前解释器 + 本文件。**起不来就抛**：
    一条每次调用都失败的命令等于给模型一个假能力。
    """
    executable = str(sys.executable or "").strip()
    if not executable:
        raise DocumentWorkerUnavailable(
            "这个进程里没有可用的解释器路径（sys.executable 为空），起不了文档 worker"
        )
    if getattr(sys, "frozen", False):
        return [executable, DOCUMENT_WORKER_ARG]
    if not HERE.is_file():
        raise DocumentWorkerUnavailable(f"文档 worker 的入口文件不在磁盘上：{HERE}")
    return [executable, str(HERE), SERVE_STDIO_ARG]


def ocr_model_digest() -> str:
    """随包识别模型的摘要：模型换代时，识别出来的数字要能对应到某一套模型。

    取三个模型文件登记摘要的稳定拼接，不读磁盘（读盘会把"文件在不在"混进"用哪套
    模型"这个问题里，而前者有 ``model_problem()`` 专门回答）。

    取的是 ``ocr_models``（零 Qt）而不是 ``ocr``：这两个函数由**父进程**在声明 host tools
    时调用，而父进程可能就是 headless —— `ocr` 模块顶层 import 了 ``QImage``。
    """
    from pet.screen_capture import ocr_models as ocr

    joined = "|".join(f"{name}:{ocr.MODEL_SHA256[name]}" for name in sorted(ocr.MODEL_SHA256))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def text_layer_reader() -> Callable[[str], Any] | None:
    """QtPdf 的 ``QPdfDocument`` 构造器；这套部署没有 QtPdf 时为 ``None``。

    这里是**诚实的探测**：有 QtPdf 就给构造器，没有就给 ``None``。所以它只许在"问的就是
    这一件事"的地方调用——worker 自己（`capabilities()`）与需要渲染的调用方。
    没有 Qt 的宿主进程**不要在这里拦**（那会让 worker 在真正要干活时也说自己没有 QtPdf，
    见 `host_capabilities()` 的说明）。
    """
    try:
        from pet.chat import pdf_document

        if not pdf_document.qtpdf_available():
            return None
        return pdf_document._document_class()
    except Exception:  # noqa: BLE001 - 没有 QtPdf 就是没有，不是崩溃
        return None


def qt_deployable() -> bool:
    """这套**部署**里有没有 PySide6：回答"文档 worker 子进程能不能渲染"，且零导入。

    `qt_delivery.qt_loaded()` 回答的是另一件事——"本进程加载了没有"。宿主给引擎写 host
    tools 声明时问的是**子进程**能不能渲染，而 worker 与本进程共用同一份解释器/打包，
    所以"这套部署装没装 PySide6"才是那个问题的答案；拿本进程的加载状态去答，headless
    就会把自己的 worker 说成不能渲染（4.5 回归：`textLayer` 恒假、整段声明消失）。

    为什么不用一次试探性 import（**连 `importlib.util.find_spec` 也不用**）：headless
    契约是连 PySide6 都不导入，而 `tests/test_agent_headless.py` 的守卫把 `sys.meta_path`
    上任何对 PySide6 的查找都记成一次导入尝试。所以判据只落在两个**已经存在的部署事实**上：

    * 源码态 / onedir：`PathFinder` 查 `sys.path`（文件层查找器，不经过 `sys.meta_path`）。
      spec 必须带 `origin`——`--add-data` 留下的空目录会给出一个命名空间 spec，那不算装了。
    * 冻结件：`.py` 在 PYZ 归档里，磁盘上看不见，改查冻结模块表（`module_present` 是同一条
      "有 spec 且有 origin" 判据的既有实现）。

    这不改变"能力是事实"：worker 自己仍走 `capabilities()` 的真探，每次答复也带着它真实的
    `capabilities`；这里只回答部署层面的"能不能"。
    """
    if "PySide6" in sys.modules:
        return True
    if getattr(sys, "frozen", False):
        from pet.module_manifest import module_present

        return module_present("PySide6")
    spec = PathFinder.find_spec("PySide6", None)
    return spec is not None and spec.origin is not None


def _description(*, has_render: bool) -> dict:
    """能力表本身（两个入口共用同一份形状，别让声明与事实各长一份）。"""
    from pet.screen_capture import ocr_models

    problem = ocr_models.model_problem()
    return {
        "textLayer": has_render,
        "render": has_render,
        "ocr": has_render and not problem,
        "ocrProblem": problem or None,
        "dpi": DEFAULT_DPI,
        "maxPixelsPerPage": MAX_PIXELS_PER_PAGE,
        "localOnly": True,
    }


def capabilities() -> dict:
    """**本进程**现在真的能做什么（worker 自己用这一档：真探一次 QtPdf）。

    声明与事实同一份函数：worker 每次答复里的 `capabilities` 就是它。
    """
    return _description(has_render=text_layer_reader() is not None)


def host_capabilities() -> dict:
    """宿主替引擎写 host tools 声明时用的能力：只问**部署**，不 import、不探本进程的 Qt。

    `capabilities()` 那一档会 import QtPdf（worker 的活本来就是它，无所谓）；宿主不行——
    headless 的契约是连 PySide6 都不导入。所以这里换 `qt_deployable()`：同一份部署里的
    另一个子进程能不能渲染，看部署事实就够了。
    """
    return _description(has_render=qt_deployable())


# ---------------------------------------------------------------- 渲染 / 识别（两条缝）


def render_page(document, page_number: int, dpi: int) -> tuple[Any, bytes]:
    """第 ``page_number`` 页（1 基）→ ``(QImage, PNG 字节)``，留好识别要的图。

    PNG 字节同时是 ``renderSha256`` 的来源：识别结果属于**这一张图**，换了 DPI 就是
    另一张图、另一个摘要。
    """
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QImage

    from pet.screen_capture import ocr

    point_size = document.pagePointSize(page_number - 1)
    # 72 pt = 1 inch，所以像素 = pt / 72 * dpi。
    width = max(1, int(round(float(point_size.width()) / 72.0 * dpi)))
    height = max(1, int(round(float(point_size.height()) / 72.0 * dpi)))
    if width * height > MAX_PIXELS_PER_PAGE:
        scale = (MAX_PIXELS_PER_PAGE / float(width * height)) ** 0.5
        width = max(1, int(width * scale))
        height = max(1, int(height * scale))
    image = document.render(page_number - 1, QSize(width, height))
    if not isinstance(image, QImage) or image.isNull():
        raise ValueError(
            f"第 {page_number} 页渲染失败（QtPdf 没有给出图像）——"
            "这一页的内容读不到，不能拿空文本当空文档"
        )
    return image, ocr.encode_png(image)


#: 一批识别的期限预算：底价 + 每页加价（毫秒）。
#:
#: 交互识屏那条链的 30 s（``ocr.DEFAULT_RECOGNIZE_TIMEOUT``）是给**一张截图**定的；
#: 文档一批可能是 20 页，按每页 2.9–3.4 s 算就要一分钟以上。直接套 30 s 的后果是
#: "识别到第 8 页自己超时被杀"——这条路径必须按页数放大期限，否则大站点必失败。
BATCH_TIMEOUT_BASE_S = 30.0
BATCH_TIMEOUT_PER_PAGE_S = 8.0


def batch_timeout_s(frames: int) -> float:
    """一批 ``frames`` 页的识别期限（秒）。页数越多给得越多，且只增不减。"""
    return BATCH_TIMEOUT_BASE_S + BATCH_TIMEOUT_PER_PAGE_S * max(0, int(frames))


def recognise_images(images: list) -> list[list[dict]]:
    """一批位图 → 每张图的识别块（默认走随包本地引擎，**一个进程**）。

    缝在这里的原因：真实引擎要加载 100 MB 级模型，测试不该为此付账；而"识别"与
    "渲染"是这台机器上的两个引擎边界，正好是可以注入的两个点。
    """
    from pet.screen_capture import ocr

    # 期限按页数放大：套交互识屏那张 30 s 的预算会让多页批次自己在半路超时。
    engine = ocr.OcrEngine(timeout=batch_timeout_s(len(images)))
    per_image = engine.recognize_many(images)
    return [
        [
            {
                "text": block.text,
                "score": float(block.score),
                "box": [[float(x), float(y)] for x, y in block.box],
            }
            for block in blocks
        ]
        for blocks in per_image
    ]


# ---------------------------------------------------------------- 读文档


@dataclass
class _Page:
    page: int
    basis: str
    text: str
    blocks: list[dict]
    render_sha256: str | None = None
    width: int | None = None
    height: int | None = None
    reason: str | None = None


def _page_text(document, page_number: int) -> str:
    """一页的文字层；取不到就是空（"取不到"与"没有字"在这一层同形，但原因在答复里分开）。"""
    try:
        selection = document.getAllText(page_number - 1)
    except Exception:  # noqa: BLE001 - 单页取字失败只影响这一页
        return ""
    try:
        raw = selection.text()
    except Exception:  # noqa: BLE001 - 老版本 API 只有 toString
        raw = str(selection)
    return str(raw or "").replace("\r\n", "\n").replace("\r", "\n")


def _read_pages(text: str, document_class, *, wanted: list[int], ocr_mode: str,
                renderer, recogniser) -> tuple[list[_Page], dict, int]:
    """按页读：文字层优先，无文字层的页渲染 + 识别（整批一个识别进程）。"""
    if document_class is None:
        raise DocumentWorkerUnavailable(
            "本机没有可用的 PDF 阅读组件（PySide6 的 QtPdf 缺失或版本不支持）"
        )
    document = document_class(None)
    try:
        error = document.load(str(text))
        if error is not None and int(getattr(error, "value", 0) or 0) != 0:
            raise ValueError(f"PDF 打不开（QtPdf 错误码 {int(error.value)}）：{text}")
        total = int(document.pageCount())
        if total <= 0:
            raise ValueError("这个 PDF 里没有可读的页面（文件可能已损坏）")
        selection = wanted or list(range(1, total + 1))
        pages: list[_Page] = []
        pending: list[tuple[_Page, Any, bytes]] = []
        for page_number in selection:
            if page_number < 1 or page_number > total:
                continue
            page_text = _page_text(document, page_number)
            if page_text.strip():
                pages.append(
                    _Page(page=page_number, basis=BASIS_TEXT_LAYER, text=page_text, blocks=[])
                )
                continue
            if ocr_mode == "off":
                pages.append(
                    _Page(
                        page=page_number,
                        basis=BASIS_EMPTY_PAGE,
                        text="",
                        blocks=[],
                        reason=(
                            "这一页没有文字层（扫描图或空白页），而这次调用要求不识别"
                            "（ocr=off）——所以没有可读文字。这不是「文档什么也没说」"
                        ),
                    )
                )
                continue
            image, png = renderer(document, page_number, DEFAULT_DPI)
            page = _Page(page=page_number, basis=BASIS_EMPTY_PAGE, text="", blocks=[])
            # 识别那张图的像素尺寸跟着页走：一个数字的可追溯性包括"它是从多大的图里
            # 认出来的"（同一页 150 DPI 与 300 DPI 是两张不同的图）。
            page.width = int(getattr(image, "width", lambda: 0)())
            page.height = int(getattr(image, "height", lambda: 0)())
            pages.append(page)
            pending.append((page, image, png))
    finally:
        try:
            document.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响已读到的结果
            pass

    if pending:
        recognised = recogniser([image for _page, image, _png in pending])
        if len(recognised) != len(pending):
            raise ValueError(
                f"识别返回了 {len(recognised)} 组结果，这次有 {len(pending)} 页要识别"
                "——数量对不上时不能把某一页的文字算到另一页头上"
            )
        for (page, _image, png), blocks in zip(pending, recognised):
            page.render_sha256 = hashlib.sha256(png).hexdigest()
            page.blocks = list(blocks or [])
            page.text = "\n".join(str(block.get("text") or "") for block in page.blocks).strip()
            if page.text:
                page.basis = BASIS_OCR_TEXT
                page.reason = None
            else:
                page.basis = BASIS_UNREADABLE
                page.reason = (
                    "这一页没有文字层，渲染后也没识别出文字。识别跑过了、没有读到字——"
                    "这不等于文档是空的（可能是纯图、图表或扫描质量太低）"
                )
    return pages, {"structured": False, "paragraphs": 0, "tables": 0}, total


# ---------------------------------------------------------------- 协议


def _failed(request_id, reason: str) -> dict:
    return {
        "version": PROTOCOL_VERSION,
        "type": "reply",
        "requestId": request_id,
        "status": "failed",
        "workerVersion": _version(),
        "capabilities": _capabilities_safe(),
        "pages": [],
        "reason": reason,
    }


def _version() -> str:
    try:
        from pet import __version__ as version

        return f"pet/{version}"
    except Exception:  # noqa: BLE001 - 版本读不出来不该让答复变成故障
        return "pet/unknown"


def _capabilities_safe() -> dict:
    try:
        described = capabilities()
    except Exception:  # noqa: BLE001 - 探测失败按"没有这项能力"报，绝不猜有
        return {"textLayer": False, "render": False, "ocr": False}
    return {
        "textLayer": bool(described.get("textLayer")),
        "render": bool(described.get("render")),
        "ocr": bool(described.get("ocr")),
    }


def handle_request(
    payload,
    *,
    renderer: Callable | None = None,
    recogniser: Callable | None = None,
    document_class: Callable | None = None,
) -> dict:
    """一条请求 → 一条答复。形状不认识就是**类型化的拒绝**，不猜、不默认补值。"""
    if not isinstance(payload, dict):
        return _failed(None, "请求必须是一个 JSON 对象")
    request_id = payload.get("requestId")
    version = payload.get("version", PROTOCOL_VERSION)
    if version != PROTOCOL_VERSION:
        return _failed(request_id, f"不认识的协议版本 {version!r}（本 worker 说 {PROTOCOL_VERSION}）")
    operation = str(payload.get("operation") or "").strip()
    if operation not in ("read_pages", "inspect"):
        return _failed(request_id, f"本 worker 不服务 operation={operation!r}（只有 read_pages / inspect）")
    given = payload.get("input") or {}
    path = str(given.get("path") or "").strip()
    if not path:
        return _failed(request_id, "请求没有给输入路径")
    declared_sha = str(given.get("sha256") or "").strip()
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        return _failed(request_id, f"{path} 读不到：{exc}")
    actual_sha = hashlib.sha256(data).hexdigest()
    if declared_sha and declared_sha != actual_sha:
        return _failed(
            request_id,
            f"{path} 的内容不是调用方准备的那一份（声明 sha256={declared_sha}，"
            f"实读 sha256={actual_sha}）——解析期间文件被改过，这次不读",
        )
    ocr_mode = str(payload.get("ocr") or "auto").strip().lower()
    if ocr_mode not in ("auto", "off", "force"):
        return _failed(request_id, f"ocr 只认识 auto / off / force，收到 {ocr_mode!r}")
    limits = payload.get("limits") or {}
    wanted = [int(page) for page in (payload.get("pages") or []) if isinstance(page, int)]
    batch_limit = int(limits.get("maxPagesPerBatch") or 5)
    batch_limit = max(1, min(MAX_PAGES_PER_BATCH, batch_limit))
    if wanted and len(wanted) > batch_limit:
        return _failed(request_id, f"一次最多 {batch_limit} 页，这次要 {len(wanted)} 页")
    dpi = int(limits.get("dpi") or DEFAULT_DPI)
    if dpi < 36 or dpi > 600:
        return _failed(request_id, f"dpi 必须在 36..600，收到 {dpi}")

    document_class = document_class if document_class is not None else text_layer_reader()
    renderer = renderer if renderer is not None else render_page
    recogniser = recogniser if recogniser is not None else recognise_images

    started = time.monotonic()
    try:
        pages, document, total = _read_pages(
            path, document_class, wanted=wanted, ocr_mode=ocr_mode,
            renderer=renderer, recogniser=recogniser,
        )
    except DocumentWorkerUnavailable as exc:
        return _failed(request_id, str(exc))
    except Exception as exc:  # noqa: BLE001 - 任何失败都要变成有类型的答复
        return _failed(request_id, f"读 {path} 失败：{type(exc).__name__}: {exc}")
    elapsed_ms = int((time.monotonic() - started) * 1000)
    recognised = sum(1 for page in pages if page.basis == BASIS_OCR_TEXT)
    unreadable = sum(1 for page in pages if page.basis == BASIS_UNREADABLE)
    digest = ocr_model_digest() if recognised or unreadable else None
    reply = {
        "version": PROTOCOL_VERSION,
        "type": "reply",
        "requestId": request_id,
        "status": "ok",
        "workerVersion": _version(),
        "capabilities": _capabilities_safe(),
        "sourceSha256": actual_sha,
        "document": {
            "format": "pdf",
            "structured": bool(document.get("structured")),
            "paragraphs": int(document.get("paragraphs") or 0),
            # 不从 OCR 猜结构：识别块里没有表格语义，把它当表格就是把像素猜成结构。
            "tables": 0,
            "tableReason": (
                "本 worker 只读文字层与识别文字，不判断表格结构；"
                "要看表格/图表，请用支持视觉的模型读渲染图"
            ),
            "pageCount": total,
        },
        "pages": [
            {
                "page": page.page,
                "basis": page.basis,
                "text": page.text,
                "blocks": page.blocks,
                "renderSha256": page.render_sha256,
                "ocrModelDigest": digest if page.basis == BASIS_OCR_TEXT else None,
                "width": page.width,
                "height": page.height,
                "reason": page.reason,
            }
            for page in pages
        ],
        "elapsedMs": elapsed_ms,
    }
    next_page = (pages[-1].page + 1) if pages and pages[-1].page < total else None
    reply["nextPage"] = next_page
    if pages and all(page.basis in (BASIS_EMPTY_PAGE, BASIS_UNREADABLE) for page in pages):
        # 没有一页有字：这不是"读完了一份空文档"，而是"这几页都没读到字"。
        reply["status"] = "partial"
        reply["reason"] = "这几页都没有可读文字（见每页的 basis 与 reason）"
    return reply


# ---------------------------------------------------------------- 进程入口


def _reply_for_line(line: str, **seams) -> dict:
    text = str(line or "").strip()
    if not text:
        return _failed(None, "空请求")
    try:
        payload = json.loads(text)
    except ValueError as exc:
        return _failed(None, f"请求不是 JSON（{exc}）")
    return handle_request(payload, **seams)


def iter_replies(lines: Iterable[str], **seams) -> list[str]:
    """把请求行变成答复行（一行一条，stdout 只放答复）。"""
    out: list[str] = []
    for line in lines:
        if not str(line).strip():
            continue
        reply = _reply_for_line(str(line), **seams)
        out.append(json.dumps(reply, ensure_ascii=False, separators=(",", ":")))
        if reply.get("status") == "failed":
            break
    return out


def _emit(sink, reply: dict) -> None:
    """写一条答复，**字节恒为 UTF-8**（与 ``host_services._emit`` 同一条理由）。"""
    line = json.dumps(reply, ensure_ascii=False, separators=(",", ":")) + "\n"
    buffer = getattr(sink, "buffer", None)
    if buffer is not None:
        buffer.write(line.encode("utf-8"))
        buffer.flush()
    else:
        sink.write(line)
        sink.flush()


def serve_stdio(stream_in=None, stream_out=None) -> int:
    source = stream_in if stream_in is not None else sys.stdin
    sink = stream_out if stream_out is not None else sys.stdout
    for line in source:
        if not str(line).strip():
            continue
        reply = _reply_for_line(str(line))
        _emit(sink, reply)
        if reply.get("status") == "failed":
            return 1
    return 0


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    for ignore in (DOCUMENT_WORKER_ARG, SERVE_STDIO_ARG):
        while ignore in args:
            args.remove(ignore)
    return serve_stdio()


if __name__ == "__main__":  # pragma: no cover - 进程入口（源码态宿主就是这么起的）
    _root = str(_REPO_ROOT)
    if _root not in sys.path:
        sys.path.insert(0, _root)
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    from pet.document_worker import main as _main

    raise SystemExit(_main())
