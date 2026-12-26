# -*- coding: utf-8 -*-
"""W14-D3：文档 worker —— 扫描件真能读，而且读出来的每个数字都能追溯。

这一批要同时解决两件事（设计见 ``docs/design/FEIYU-T0-AGENT-DESIGN.md`` 与
``docs/plans/HARNESS-V2-CAPABILITY-PLAN-2026-11-15.md`` §D3）：

1. **长解析要能被打断**。Rust 侧 ``doc.read`` 的 PDF 分支原来是
   ``spawn_blocking`` + ``catch_unwind``，没有 kill 手段（B07 的决定记录：
   ``evidence/45/H0-FIX-W5A-2026-11-15.md``）。现在解析跑在一个可 kill 的子进程里，
   本模块就是**产品侧那个后端**：QtPdf 逐页取文字/渲染 + 已有 RapidOCR 识别。
2. **扫描件不再是"空文档"**。产品早就有 QtPdf 和本地 OCR，缺的是把两者接起来。
   这一层不做新引擎、不做新 PDF 库，只做接线；也**不改**识屏那条链的语义。

四条判据（本文件逐条钉住）：

* **一个数字要能追到页、块、源图**。``pages[].basis`` 说文字从哪来
  （``text_layer`` / ``ocr_text`` / ``empty_page`` / ``unreadable``），
  ``renderSha256`` 是识别那张位图的摘要，``blocks`` 是识别块（带框与分值），
  请求里的 ``input.sha256`` 是源文件摘要——四样缺一，这个数字就不该被引用。
* **整批只起一个识别进程**。实测单次识别 2.9–3.4 s、冷启另 1.7 s（设计文档记录），
  20 页按"每页冷启"要一分多钟；因此一页一进程的路径在这里是**缺陷**，不是实现细节。
* **空识别不是空文档**。识别跑过但没读到字 ⇒ ``unreadable`` + 原因；
  没有文字层的空白页 ⇒ ``empty_page``。两者都不许变成"这份文档什么也没说"。
* **本地优先**。识别只走随包 RapidOCR（``resources/rapidocr_models/``）；
  云端识别是可选的另一条路（W10 已接），本模块一个字节都不碰它。

测试用注入缝替换**识别**与**渲染**这两个操作系统/引擎边界（真实引擎的 smoke 用例
单独一条，模型文件或 OCR 运行库缺失时如实 skip 并说明原因）。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtGui import QImage

from pet import document_worker
from pet.screen_capture import ocr


# ---------------------------------------------------------------- 夹具


def _scanned_pdf(pages: int = 2) -> bytes:
    """一个没有文字层、只有绘制内容的 PDF：扫描件在抽取器眼里的样子。

    手工拼一份最小 PDF（与 Rust 侧同一形状），不引入任何 PDF 库：
    这一层要证明的是"没有文字层时我们会渲染并识别"，不是 PDF 语法。
    """
    content = b"0 0 200 200 re f\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
    ]
    kids = " ".join(f"{3 + index} 0 R" for index in range(pages))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode("ascii"))
    for index in range(pages):
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
                f"/Contents {3 + pages + index} 0 R >>"
            ).encode("ascii")
        )
    for _index in range(pages):
        objects.append(
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n"
            + content + b"endstream"
        )
    pdf = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += str(number).encode() + b" 0 obj\n" + body + b"\nendobj\n"
    xref_at = len(pdf)
    pdf += b"xref\n0 " + str(len(objects) + 1).encode() + b"\n0000000000 65535 f \n"
    for offset in offsets:
        pdf += f"{offset:010d} 00000 n \n".encode("ascii")
    pdf += (
        b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R >>\n"
        b"startxref\n" + str(xref_at).encode() + b"\n%%EOF\n"
    )
    return pdf


def _text_pdf() -> bytes:
    """一页**有**文字层的 PDF：这一页不该被送去识别。"""
    content = b"BT /F1 12 Tf 10 100 Td (invoice 8812 total 4210.75 units) Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n"
        + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += str(number).encode() + b" 0 obj\n" + body + b"\nendobj\n"
    xref_at = len(pdf)
    pdf += b"xref\n0 " + str(len(objects) + 1).encode() + b"\n0000000000 65535 f \n"
    for offset in offsets:
        pdf += f"{offset:010d} 00000 n \n".encode("ascii")
    pdf += (
        b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R >>\n"
        b"startxref\n" + str(xref_at).encode() + b"\n%%EOF\n"
    )
    return pdf


class _Rendered:
    """假渲染器：每页一张确定的小图，并记下被渲染了哪些页。"""

    def __init__(self, width: int = 40, height: int = 20) -> None:
        self.width = width
        self.height = height
        self.rendered: list[int] = []

    def __call__(self, document, page_number: int, dpi: int) -> tuple[QImage, bytes]:
        self.rendered.append(page_number)
        image = QImage(self.width, self.height, QImage.Format.Format_RGB888)
        image.fill(0x203040)
        return image, ocr.encode_png(image)


class _Recogniser:
    """假识别器：记录被要求识别的张数与页序，返回预置块。"""

    def __init__(self, texts: list[str] | None = None) -> None:
        self.calls: list[int] = []
        self.texts = texts

    def __call__(self, images: list[QImage]) -> list[list[dict]]:
        self.calls.append(len(images))
        out: list[list[dict]] = []
        for index, _image in enumerate(images):
            if self.texts is None:
                text = f"page {index + 1} invoice 9911 total 87.65 units"
            else:
                text = self.texts[index] if index < len(self.texts) else ""
            out.append(
                [] if not text else [
                    {
                        "text": text,
                        "score": 0.93,
                        "box": [[1.0, 2.0], [30.0, 2.0], [30.0, 6.0], [1.0, 6.0]],
                    }
                ]
            )
        return out


def _request(path: Path, *, pages=None, op="read_pages", ocr_mode="auto") -> dict:
    data = path.read_bytes()
    return {
        "version": document_worker.PROTOCOL_VERSION,
        "type": "request",
        "requestId": "doc:test",
        "operation": op,
        "input": {"path": str(path), "sha256": hashlib.sha256(data).hexdigest()},
        "pages": pages or [],
        "ocr": ocr_mode,
        "limits": {"dpi": 150, "maxPixelsPerPage": 8_000_000, "maxPagesPerBatch": 5},
    }


def _load(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------- 判据 1+2：扫描页真读出来


def test_a_scanned_page_comes_back_as_ocr_text_with_page_block_and_image_evidence(tmp_path):
    path = _load(tmp_path, "scan.pdf", _scanned_pdf(2))
    renderer = _Rendered()
    recogniser = _Recogniser()
    reply = document_worker.handle_request(
        _request(path), renderer=renderer, recogniser=recogniser
    )

    assert reply["status"] == "ok", reply
    pages = reply["pages"]
    assert [page["page"] for page in pages] == [1, 2], pages
    for page in pages:
        assert page["basis"] == "ocr_text", page
        assert page["text"].strip(), page
        # 一个数字要能追到"哪一页、哪个识别块、源图 SHA"。
        assert page["blocks"], page
        assert page["blocks"][0]["box"], page
        assert page["renderSha256"], page
        assert len(page["renderSha256"]) == 64, page
        assert page["ocrModelDigest"], page
        assert page["width"] and page["height"], page
    # 源文件摘要跟着答复走：识别结果属于这些字节。
    assert reply["sourceSha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert reply["capabilities"]["ocr"] is True
    assert "87.65" in pages[1]["text"]


def test_the_whole_batch_uses_one_recognition_session(tmp_path):
    """冷启只付一次：一页一进程会让 20 页多付一分钟。"""
    path = _load(tmp_path, "scan.pdf", _scanned_pdf(3))
    recogniser = _Recogniser()
    document_worker.handle_request(
        _request(path), renderer=_Rendered(), recogniser=recogniser
    )
    assert recogniser.calls == [3], (
        "三页必须一次交给同一个识别会话（实测冷启 1.7 s、单次 2.9–3.4 s）："
        f"{recogniser.calls}"
    )


def test_a_page_with_a_text_layer_is_not_sent_to_recognition(tmp_path):
    path = _load(tmp_path, "text.pdf", _text_pdf())
    renderer = _Rendered()
    recogniser = _Recogniser()
    reply = document_worker.handle_request(
        _request(path), renderer=renderer, recogniser=recogniser
    )
    assert reply["status"] == "ok", reply
    page = reply["pages"][0]
    assert page["basis"] == "text_layer", page
    assert "4210.75" in page["text"], page
    assert renderer.rendered == [], "有文字层的页不需要渲染"
    assert recogniser.calls == [], "有文字层的页不该进识别"


# ---------------------------------------------------------------- 判据 3：空不等于空文档


def test_a_recognition_that_read_nothing_is_unreadable_not_an_empty_document(tmp_path):
    path = _load(tmp_path, "blank.pdf", _scanned_pdf(1))
    reply = document_worker.handle_request(
        _request(path), renderer=_Rendered(), recogniser=_Recogniser(texts=[])
    )
    page = reply["pages"][0]
    assert page["basis"] == "unreadable", page
    assert page["reason"], page
    assert page["text"] == "", page
    # 「识别跑过、没读到字」与「空文档」是两件事。
    assert reply["status"] == "partial", reply
    assert reply["document"]["structured"] is False


def test_a_blank_page_without_a_text_layer_is_empty_page(tmp_path):
    """``ocr: off`` 时我们**不能**说这一页没内容，只能说没有文字层。"""
    path = _load(tmp_path, "scan.pdf", _scanned_pdf(1))
    reply = document_worker.handle_request(
        _request(path, ocr_mode="off"), renderer=_Rendered(), recogniser=_Recogniser()
    )
    page = reply["pages"][0]
    assert page["basis"] == "empty_page", page
    assert "OCR" in (page["reason"] or "") or "识别" in (page["reason"] or ""), page


# ---------------------------------------------------------------- 判据 4 + 协议边界


def test_the_request_digest_is_checked_before_anything_is_read(tmp_path):
    path = _load(tmp_path, "scan.pdf", _scanned_pdf(1))
    request = _request(path)
    request["input"]["sha256"] = "0" * 64
    reply = document_worker.handle_request(
        request, renderer=_Rendered(), recogniser=_Recogniser()
    )
    assert reply["status"] == "failed", reply
    assert "sha256" in json.dumps(reply).lower() or "摘要" in json.dumps(reply), reply


def test_an_unknown_protocol_version_is_refused(tmp_path):
    path = _load(tmp_path, "scan.pdf", _scanned_pdf(1))
    request = _request(path)
    request["version"] = 99
    reply = document_worker.handle_request(
        request, renderer=_Rendered(), recogniser=_Recogniser()
    )
    assert reply["status"] == "failed", reply
    assert "99" in reply["reason"], reply


def test_the_worker_declaration_names_a_command_and_local_ocr_only(tmp_path):
    """产品给的声明：命令 + 能力，本地优先；不声明云端识别。"""
    declaration = document_worker.helper_argv()
    assert declaration and all(isinstance(part, str) and part for part in declaration), declaration
    described = document_worker.capabilities()
    assert described["textLayer"] is True
    assert described["render"] is True
    # 本地模型在不在是安装事实，不是这份声明的猜测。
    assert "ocr" in described, described
    text = Path(document_worker.__file__).read_text(encoding="utf-8")
    for forbidden in ("cloud_ocr", "ocr_cloud", "deepseek_ocr"):
        assert forbidden not in text, (
            f"文档 worker 只走随包本地识别；出现 {forbidden} 说明它被接到了云端路径上"
        )


def _path_finder_answer(monkeypatch, answer):
    """把 `PathFinder.find_spec` 钉成固定答案（部署事实的替身）。"""
    import importlib.machinery

    def find_spec(fullname, path=None, target=None):
        if fullname != "PySide6":
            return None
        return answer

    monkeypatch.setattr(importlib.machinery.PathFinder, "find_spec", staticmethod(find_spec))


def test_the_deployment_answer_is_yes_when_the_package_is_on_the_import_path(monkeypatch):
    """宿主声明问的是「这套部署有没有 Qt」，而不是「本进程加载了没有」。

    两个分支都钉住：找得到 PySide6 ⇒ 可部署；找不到 ⇒ 不可部署。判据只许查部署事实
    （文件层 / 冻结模块表），**不许** import，也不许借 `sys.meta_path` 的钩子去问——
    headless 的守卫把后者记成一次导入尝试（`tests/test_agent_headless.py`）。
    """
    import sys
    from importlib.machinery import ModuleSpec

    monkeypatch.delitem(sys.modules, "PySide6", raising=False)
    _path_finder_answer(
        monkeypatch,
        ModuleSpec("PySide6", loader=None, origin="/deploy/site-packages/PySide6/__init__.py"),
    )

    assert document_worker.qt_deployable() is True
    described = document_worker.host_capabilities()
    assert described["textLayer"] is True, described
    assert described["render"] is True, described
    assert "PySide6" not in sys.modules, "查部署事实不该把 PySide6 加载进来"


def test_the_deployment_answer_is_no_when_the_package_is_absent(monkeypatch):
    """没有 PySide6 的部署仍然如实不声明渲染面（否则就是替一个坏安装打广告）。"""
    import sys

    monkeypatch.delitem(sys.modules, "PySide6", raising=False)
    _path_finder_answer(monkeypatch, None)

    assert document_worker.qt_deployable() is False
    described = document_worker.host_capabilities()
    assert described["textLayer"] is False, described
    assert described["render"] is False, described
    assert described["ocr"] is False, described


def test_a_namespace_leftover_is_not_a_deployed_package(monkeypatch):
    """一个没有 `origin` 的 spec（`--add-data` 留下的空目录）不算装了 PySide6。"""
    import sys
    from importlib.machinery import ModuleSpec

    monkeypatch.delitem(sys.modules, "PySide6", raising=False)
    _path_finder_answer(monkeypatch, ModuleSpec("PySide6", loader=None))

    assert document_worker.qt_deployable() is False


def test_a_frozen_bundle_asks_its_module_table_instead_of_the_disk(monkeypatch):
    """冻结件里 `.py` 在 PYZ 归档里，磁盘上查不到：改查冻结模块表（同一条判据）。"""
    import sys

    from pet import module_manifest

    monkeypatch.delitem(sys.modules, "PySide6", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    _path_finder_answer(monkeypatch, None)  # 磁盘上查不到才是冻结件的常态
    asked: list[str] = []

    def module_present(name: str) -> bool:
        asked.append(name)
        return name == "PySide6"

    monkeypatch.setattr(module_manifest, "module_present", module_present)

    assert document_worker.qt_deployable() is True
    assert asked == ["PySide6"], asked




def test_a_transport_frame_is_the_one_the_rust_side_reads():
    """一行一条 JSON（stdout 只放答复），诊断走 stderr，坏请求一次就收工。"""
    lines = document_worker.iter_replies(["", "not json", '{"version": 1}'])
    assert len(lines) == 1, "一条解析不了的请求就足以中止这次调用，不该继续读下一条"
    reply = json.loads(lines[0])
    assert reply["type"] == "reply", reply
    # 一行一条：答复里不许有裸换行（Rust 侧按行读）。
    assert chr(10) not in lines[0], lines[0]


# ---------------------------------------------------------------- 真实引擎（可能 skip）


def _text_image(text: str = "TOTAL 4210.75") -> QImage:
    """一张白底黑字的位图：识别引擎的真输入，且**不**经过任何产品代码。

    ``QPainter`` 画字需要 ``QGuiApplication``（字体库在它里面）；pytest 进程默认没有，
    缺了它 Qt 会在原生层直接崩（不是异常），所以这里自己拿一个。
    """
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter

    if QGuiApplication.instance() is None:
        QGuiApplication([])
    image = QImage(360, 120, QImage.Format.Format_RGB888)
    image.fill(0xFFFFFF)
    painter = QPainter(image)
    try:
        painter.setPen(QColor(0, 0, 0))
        painter.setFont(QFont("Arial", 28))
        painter.drawText(20, 70, text)
    finally:
        painter.end()
    return image


def _engine_problem() -> str:
    """本机能不能真的跑识别引擎（**依赖装全了**没有）；能返回 ``""``。

    ``ocr.model_problem()`` 只判"模型文件在不在"——内容对不对要等 ONNXRuntime 加载时
    才知道（见 ``ocr_models.model_problem`` 自己的说明）。所以模型齐、运行库没装时下面
    这几条不会走 model 那条 skip，而是直接在引擎里炸。本机实测（2026-11-21，一个没装
    onnxruntime 的 venv，模型文件齐）：

        pet.screen_capture.ocr.OcrUnavailableError:
        本地 OCR 运行库 onnxruntime 没装——依赖随安装包分发，缺失说明安装不完整，请重新安装

    这不是产品缺陷，也不是"识别错了"，所以按本文件与 ``ocr.model_problem()`` 同一口径
    如实 skip。两道门的判据与 ``ocr_worker.load_engine`` 逐条对齐（``find_spec`` 查
    onnxruntime、import 查 rapidocr），测试的前提不许比产品宽。``onnxruntime`` 与
    ``rapidocr`` 都在 ``requirements.txt`` 里声明着，装齐的环境（含 CI）会真跑。
    """
    import importlib.util

    if importlib.util.find_spec("onnxruntime") is None:
        return "本机没装 onnxruntime（本地 OCR 的运行库，见 requirements.txt）"
    try:
        import rapidocr  # noqa: F401  -- 只为探"装没装/能不能导入"
    except ImportError as exc:
        return f"本机 rapidocr 不可用（{exc}）"
    return ""


def _require_local_engine() -> None:
    """模型 + 运行库都齐了才往下走；缺任一如实 skip 并说明原因。"""
    problem = ocr.model_problem()
    if problem:
        pytest.skip(f"本机没有可用的本地 OCR 模型：{problem}")
    problem = _engine_problem()
    if problem:
        pytest.skip(problem)


def _font_problem() -> str:
    """这台机器/这个平台插件能不能画出**真字**（W15-RED 实测到的一条平台前提）。

    下面两条 smoke 的前提是"这张位图上有字"。``QPainter.drawText`` 在字体库为空时
    画的是 .notdef 方块（tofu）：位图仍非空、`dark` 像素仍有一千多个，但上面一个字符
    都没有，于是识别引擎**正确地**读不到东西——红的会是引擎，错的是前提。

    本机实测（W15-RED，2026-11-16）：PySide6 的 ``offscreen`` 平台插件
    ``QFontDatabase.families() == 0``（同一台机器用默认 ``windows`` 插件是 438 个字族），
    所以**带 ``QT_QPA_PLATFORM=offscreen`` 跑全量时这两条必然假红**。这不是产品缺陷，
    照本文件与 ``ocr.model_problem()`` 同一口径如实 skip 并说明原因，不伪装通过。
    """
    from PySide6.QtGui import QFont, QFontDatabase, QFontMetrics, QGuiApplication

    if QGuiApplication.instance() is None:
        QGuiApplication([])
    families = QFontDatabase.families()
    if not families:
        return ("这个 Qt 平台插件的字体库是空的（QFontDatabase.families() == 0），"
                "画出来的是方块而不是字")
    if not QFontMetrics(QFont("Arial", 28)).inFontUcs4(ord("A")):
        return "Arial 在这台机器上没有可用字形（画出来的是方块）"
    return ""


def test_the_real_local_engine_recognises_a_rendered_page():
    """真引擎 smoke：模型缺失/依赖缺失时如实 skip 并说明，不伪装通过。"""
    _require_local_engine()
    problem = _font_problem()
    if problem:
        pytest.skip(problem)
    # 用文档 worker 自己的期限：交互识屏那张 30 s 预算在忙机器上不够（实测本机
    # 全量套件并行时会正好卡在 30 s），而这条用例要证明的是"引擎能认出这张图"。
    engine = ocr.OcrEngine(timeout=document_worker.batch_timeout_s(1))
    blocks = engine.recognize(_text_image())
    assert blocks, "渲染出来的文字必须能被随包模型认出来"
    joined = "".join(block.text for block in blocks)
    assert "4210" in joined.replace(" ", ""), joined


def test_a_batch_of_pages_costs_less_than_one_process_per_page():
    """判据 2 的真引擎证据：冷启只付一次。

    ``recognize`` 每次起一个进程（加载三个模型），``recognize_many`` 一批一个。这里用
    真引擎、真子进程量三次单张与一次三张的墙钟，并断言"批量不超过三倍单张"——松，但
    它正好是这条判据的形状：若实现退回"每张一进程"，批量会明显超过三倍（每次都要
    再付一次 1.7 s 的加载）。数字进报告，不下绝对阈值（忙机器上绝对阈值会假红）。
    """
    problem = ocr.model_problem()
    if problem:
        pytest.skip(f"本机没有可用的本地 OCR 模型：{problem}")
    problem = _engine_problem()
    if problem:
        pytest.skip(problem)
    problem = _font_problem()
    if problem:
        pytest.skip(problem)
    image = _text_image()
    engine = ocr.OcrEngine(timeout=document_worker.batch_timeout_s(3))
    started = time.monotonic()
    single = engine.recognize(image)
    single_ms = (time.monotonic() - started) * 1000.0
    assert single, "前提：单张真能认出来"

    started = time.monotonic()
    batch = engine.recognize_many([image, image, image])
    batch_ms = (time.monotonic() - started) * 1000.0
    assert len(batch) == 3, batch
    assert all(blocks for blocks in batch), batch
    print(
        f"W14-D3 OCR timing: one page {single_ms:.0f} ms, three pages in one process "
        f"{batch_ms:.0f} ms, three separate processes would be ~{single_ms * 3:.0f} ms"
    )
    assert batch_ms < single_ms * 3, (
        f"一批三张用了 {batch_ms:.0f} ms，而单张是 {single_ms:.0f} ms —— 批量没有摊掉冷启，"
        "说明它退回了每张一进程"
    )


# ---------------------------------------------------------------- 真进程、真协议


def _run_worker(request: dict, timeout: float = 180.0):
    """把 `python pet/document_worker.py --serve-stdio` 当真的子进程跑一次。"""
    import subprocess
    import sys as _sys

    root = Path(document_worker.__file__).resolve().parents[1]
    process = subprocess.run(
        [_sys.executable, str(Path(document_worker.__file__)), "--serve-stdio"],
        input=(json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, cwd=str(root),
    )
    assert process.returncode == 0, (
        f"worker 退出码 {process.returncode}: {process.stderr.decode('utf-8', 'replace')[-2000:]}"
    )
    line = process.stdout.decode("utf-8", "replace").strip().splitlines()
    assert len(line) == 1, f"stdout 只许有一条答复：{line}"
    return json.loads(line[0])


def test_a_real_text_layer_page_is_read_page_by_page_through_the_process(tmp_path):
    """真子进程 + 真 QtPdf：文字层的页必须逐页读出来，并带上源文件摘要。"""
    path = _load(tmp_path, "text.pdf", _text_pdf())
    reply = _run_worker(_request(path))
    assert reply["status"] == "ok", reply
    assert reply["sourceSha256"] == hashlib.sha256(path.read_bytes()).hexdigest(), reply
    page = reply["pages"][0]
    assert page["basis"] == "text_layer", page
    assert "4210.75" in page["text"], page
    assert reply["document"]["pageCount"] == 1, reply
    # 不从 OCR 猜结构：表格恒为 0 且给出原因。
    assert reply["document"]["tables"] == 0, reply
    assert reply["document"]["tableReason"], reply


def test_a_real_scanned_page_is_rendered_recognised_and_attributed(tmp_path):
    """真子进程 + 真 QtPdf 渲染 + 真本地识别：扫描页要么读出文字，要么如实说没读到。

    两条都不许变成"空文档"：读到 ⇒ ``ocr_text`` + 块 + 渲染图摘要；没读到 ⇒
    ``unreadable`` + 原因。这条用例证明的是**接线**（渲染 → 识别 → 归因），
    不是识别精度——所以对"读到什么"只断言可追溯性，不断言具体文字。
    """
    _require_local_engine()
    path = _load(tmp_path, "scan.pdf", _scanned_pdf(1))
    reply = _run_worker(_request(path))
    assert reply["status"] in ("ok", "partial"), reply
    page = reply["pages"][0]
    assert page["basis"] in ("ocr_text", "unreadable"), page
    assert page["renderSha256"] and len(page["renderSha256"]) == 64, page
    assert page["width"] and page["height"], page
    if page["basis"] == "ocr_text":
        assert page["blocks"], page
        assert page["ocrModelDigest"], page
    else:
        assert page["reason"], page


def test_the_frozen_entry_routes_document_worker_before_the_app():
    """冻结入口必须在 import pet.app 之前接住 `--document-worker`（漏了就是静默拉桌宠）。"""
    root = Path(document_worker.__file__).resolve().parents[1]
    for name in ("packaging/pet_entry.py", "packaging/pet_entry_no_chat.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert '"--document-worker"' in text, f"{name} 没有分流文档 worker"
        assert "document_worker_main" in text, name
        route = text.index('"--document-worker"')
        # 只认**代码行**里的应用入口：这个文件的注释里到处写着 "import pet.app"。
        code_lines = [
            line for line in text.splitlines()
            if line.strip().startswith(("from pet.app", "import pet.app", "sys.exit(main()"))
        ]
        assert code_lines, f"{name} 找不到应用入口，这条守卫需要更新"
        app_at = text.index(code_lines[-1])
        assert route < app_at, f"{name} 的分流在应用入口之后，来不及"
    main_text = (root / "pet" / "__main__.py").read_text(encoding="utf-8")
    assert '"--document-worker"' in main_text, "pet/__main__.py 也要分流（源码态入口）"


def test_the_recognition_budget_grows_with_the_batch():
    """一批 20 页的期限必须远大于一张截图的 30 s，否则大站点会在半路被自己砍掉。"""
    assert document_worker.batch_timeout_s(1) >= ocr.DEFAULT_RECOGNIZE_TIMEOUT
    assert document_worker.batch_timeout_s(20) > 20 * 3.0, document_worker.batch_timeout_s(20)
    assert document_worker.batch_timeout_s(5) > document_worker.batch_timeout_s(1)
    assert document_worker.batch_timeout_s(0) == document_worker.BATCH_TIMEOUT_BASE_S
