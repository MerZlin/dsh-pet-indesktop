# -*- coding: utf-8 -*-
"""K4C / F2：PDF 的真实读取与有界生成。

**为什么单独一个模块**：PDF 不是 OOXML（没有 zip 部件可以逐条保留），它有两套完全
不同的实现边界——读靠 Qt 的 PDF 引擎（PySide6 自带的 QtPdf，不新增依赖），写只能靠
我们自己的最小写入器。这两件事都与"文本/表格/幻灯片的定点编辑"没有共同代码，塞进
`agent_tools.py` 或 `ooxml_edit.py` 都会让那两个文件变成收容所（总账 F0a）。

四条边界（改之前先读完）：

1. **读的是真文件**：页数、逐页文字全部来自 `QPdfDocument`（pdfium）。没有文字层的页
   （空白页、扫描图）如实返回 ``has_text=False``，整份都没有文字就**明确失败**
   （``pdf_no_text``），绝不把"没读到字"写成"读到空内容"。
2. **有界**：单次读取的页数上限、输出字符硬上限、文件字节上限都在这里定；撞上上限
   时如实标记 ``truncated`` / ``more_pages``，不静默截断。
3. **不做假编辑**：PDF 的原地编辑需要重建交叉引用与对象流，标准库做不到"保留原件
   结构"这件事，而栅格化重打印会把可选择文字变成图片——那是冒充原文编辑，本模块
   **明确不支持**（``pdf_edit_unsupported``）。`fs_edit` / `fs_office_edit` 撞上 .pdf
   就报这个码，一个字节都不动。
4. **生成限在工作区、且不覆盖**：`fs_pdf_create` 只写工作区，走 `agent_write` 的
   原子提交（同目录临时文件 + 排他发布），目标已存在直接拒绝。

生成器只写标准 14 号字体 Helvetica（WinAnsi）：Latin-1 之外的字符（含中文）**明确
拒绝**（``pdf_create_encoding``），不生成一份"打开是方块"的假 PDF。要写中文 PDF 需要
嵌入字体子集（新依赖或几百行 TTF/CMap 代码），不在零新增依赖的范围内——这条限制写在
工具描述里，模型不会误以为能生成中文 PDF。
"""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import tool_execution as tx
from .agent_tools import (
    FS_OFFICE_TIMEOUT_S,
    ToolError,
    ToolOutcome,
    ToolSpec,
)

log = logging.getLogger(__name__)

PDF_SUFFIXES = frozenset({".pdf"})

#: 读取上限：单文件字节、单次页数、默认页数、输出字符。
PDF_READ_MAX_BYTES = 64 * 1024 * 1024
PDF_READ_MAX_PAGES = 20
PDF_READ_DEFAULT_PAGES = 5
PDF_READ_MAX_CHARS = 20_000
#: 生成上限：页数、正文字符（写入器是纯内存拼装，这两个上限就是它的内存上限）。
PDF_CREATE_MAX_PAGES = 200
PDF_CREATE_MAX_CHARS = 200_000
#: 页面文字为空时的如实说明（不是空串：空串会让用户以为文件是空的）。
PAGE_NO_TEXT = "（这一页没有文字层：空白页或扫描图片，没有可提取的文字）"
TRUNCATION_MARK = "…（已截断）"

PAGE_WIDTH = 612
_A4_HEIGHT = 792
_LEFT_MARGIN = 72
_TOP_MARGIN = 720
_BOTTOM_MARGIN = 72
_LEADING = 16
_FONT_SIZE = 11
#: 折行时只用到可用宽度的 97%：字宽表或阅读器有 3% 误差也不会让文字出界。
LINE_WIDTH_SAFETY = 0.97
#: 非 ASCII（Latin-1 高位）字符按"最宽字形"估宽——只会排得更松，不会出界。
_WIDEST_GLYPH = 1015
#: Helvetica 的 ASCII 32..126 字宽（Adobe AFM，1/1000 em）。标准 14 号字体里我们只发
#: Helvetica，所以这张表就是排版依据；不要凭印象改，改之前先对着 AFM 核。
_HELVETICA_WIDTHS = (
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
)
assert len(_HELVETICA_WIDTHS) == 95


class PdfError(ValueError):
    """PDF 读/写不了时的可预期失败：``code`` 给程序读，消息给用户看。"""

    def __init__(self, message, code: str = "pdf_failed"):
        super().__init__(message)
        self.code = str(code or "pdf_failed")


@dataclass(frozen=True)
class PdfPage:
    """一页的读取结果。``text`` 在"有文字"时是真实文字，没有文字时是那句如实说明。"""

    index: int
    text: str
    chars: int
    has_text: bool
    truncated: bool = False


@dataclass(frozen=True)
class PdfView:
    total_pages: int
    pages: tuple
    has_any_text: bool
    truncated: bool
    more_pages: bool
    encoded_chars: int


def is_pdf_path(path) -> bool:
    """是不是 PDF（只看后缀，大小写不敏感）。"""
    return str(getattr(path, "suffix", "") or "").lower() in PDF_SUFFIXES


def qtpdf_available() -> bool:
    """QtPdf 是否可用（缺模块/缺插件时返回 False，让调用方优雅降级）。"""
    try:
        from PySide6.QtPdf import QPdfDocument  # noqa: F401 - 只探测可导入性
    except Exception:  # noqa: BLE001 - 老版本 PySide6 可能没有 QtPdf
        log.warning("QtPdf 不可用：PDF 读取与生成会明确降级")
        return False
    return True


def _document_class():
    from PySide6.QtPdf import QPdfDocument

    return QPdfDocument


def _load_error_code(error) -> str:
    """`QPdfDocument.load` 的错误 → 稳定原因码（按枚举名判，不认数值）。

    PySide6 的枚举成员名带尾下划线（``Error.None_``），所以先归一化再比——
    按数值比会在 Qt 版本调整枚举顺序时悄悄错位，按名字比不会。
    """
    name = str(getattr(error, "name", "") or "").strip().lower().rstrip("_")
    if name in ("", "none"):
        return ""
    if name in ("incorrectpassword", "unsupportedsecurityscheme"):
        return "pdf_encrypted"
    if name == "filenotfound":
        return "pdf_not_found"
    return "pdf_unreadable"


def read_pdf(path, *, page_start: int = 1, page_end: int | None = None,
             max_pages: int | None = None,
             max_chars: int = PDF_READ_MAX_CHARS,
             default_pages: int | None = None) -> PdfView:
    """读一份 PDF 的页数与逐页文字。

    ``page_start`` 是 1 基页号；``page_end`` 省略时最多读到
    :data:`PDF_READ_DEFAULT_PAGES` 页（并标记 ``more_pages``）。页数上限
    :data:`PDF_READ_MAX_PAGES`、字符上限 ``max_chars`` 都是硬的——撞上了就如实标记
    ``truncated``/``more_pages``，不会悄悄多读也不会悄悄丢。

    ``default_pages`` 只影响 ``page_end`` 省略时的默认页数（附件取材要多读几页，
    工具面保持历史口径）：它**不是**第二套上限，仍受 ``max_pages`` 夹住。
    """
    target = Path(str(path))
    try:
        if not target.is_file():
            raise PdfError("文件不存在", code="pdf_not_found")
        size = target.stat().st_size
    except OSError as exc:
        raise PdfError(f"读取失败（{type(exc).__name__}）", code="pdf_not_found") from exc
    if size > PDF_READ_MAX_BYTES:
        raise PdfError(
            f"PDF 超过 {PDF_READ_MAX_BYTES // (1024 * 1024)}MB，没有读取", code="pdf_too_large")
    if not qtpdf_available():
        raise PdfError(
            "本机没有可用的 PDF 阅读组件（PySide6 的 QtPdf 缺失或版本不支持），"
            "没有读取；装好 PySide6 的 PDF 模块后可以再试", code="pdf_qt_unavailable")
    if not isinstance(page_start, int) or isinstance(page_start, bool) or page_start < 1:
        raise PdfError("page_start 必须是 1 起的整数页码", code="pdf_bad_page_range")
    cap = PDF_READ_MAX_PAGES if max_pages is None else max(1, int(max_pages))

    document = _document_class()(None)
    try:
        error = document.load(str(target))
        code = _load_error_code(error)
        if code:
            raise PdfError(_load_message(code), code=code)
        total = int(document.pageCount())
        if total <= 0:
            raise PdfError("这个 PDF 里没有可读的页面（文件可能已损坏）", code="pdf_unreadable")
        if page_start > total:
            raise PdfError(
                f"page_start={page_start} 超过总页数 {total}", code="pdf_bad_page_range")
        if page_end is None:
            # 默认只读前几页：请求区间自动夹到最后页（这不是错误，是"读前几页看看"）。
            wanted = PDF_READ_DEFAULT_PAGES if default_pages is None else max(1, int(default_pages))
            end = min(total, page_start + min(wanted, cap) - 1)
        else:
            end = page_end
            if not isinstance(end, int) or isinstance(end, bool):
                raise PdfError("page_end 必须是整数页码", code="pdf_bad_page_range")
            if end < page_start:
                raise PdfError(
                    f"page_end={end} 小于 page_start={page_start}", code="pdf_bad_page_range")
            if end > total:
                raise PdfError(
                    f"page_end={end} 超过总页数 {total}", code="pdf_bad_page_range")
        if end - page_start + 1 > cap:
            raise PdfError(
                f"一次最多读 {cap} 页（这次要 {end - page_start + 1} 页）："
                "请缩小 page_start/page_end，或分几次读", code="pdf_page_range_too_large")

        budget = max(0, int(max_chars))
        used = 0
        truncated = False
        pages: list[PdfPage] = []
        for index in range(page_start, end + 1):
            # K5：逐页读是这里最长的循环（一份 200 页的 PDF 要解 200 遍）。
            tx.checkpoint('读取 PDF 页面时')
            text = _page_text(document, index)
            chars = len(text)
            page_truncated = False
            if used + chars > budget:
                room = max(0, budget - used)
                text = text[:room] + (TRUNCATION_MARK if chars > room else "")
                page_truncated = True
                truncated = True
                chars = room
            used += chars
            pages.append(PdfPage(
                index=index,
                text=text if text else PAGE_NO_TEXT,
                chars=chars,
                has_text=bool(text.strip()),
                truncated=page_truncated,
            ))
            if truncated:
                break
        more_pages = (pages[-1].index if pages else page_start - 1) < total
        has_any_text = any(page.has_text for page in pages)
        if not has_any_text:
            raise PdfError(
                f"这个 PDF 的第 {page_start}–{pages[-1].index if pages else page_start} 页"
                "没有文字层（是扫描图片或空白页），没有可提取的文字；"
                "要读内容得先做 OCR，我不能把“没读到字”当成读到了内容",
                code="pdf_no_text")
        return PdfView(
            total_pages=total,
            pages=tuple(pages),
            has_any_text=has_any_text,
            truncated=truncated,
            more_pages=more_pages,
            encoded_chars=used,
        )
    finally:
        try:
            document.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响已读到的结果
            log.debug("QPdfDocument 关闭失败", exc_info=True)


def _page_text(document, index: int) -> str:
    """一页的文字；QtPdf 的换行是 ``\\r\\n``，归一成 ``\\n``。"""
    try:
        selection = document.getAllText(index - 1)
    except Exception:  # noqa: BLE001 - 单页取字失败只影响这一页
        log.warning("PDF 第 %s 页取文字失败（按无文字处理）", index, exc_info=True)
        return ""
    try:
        text = str(selection.text() or "")
    except Exception:  # noqa: BLE001
        return ""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def _load_message(code: str) -> str:
    if code == "pdf_encrypted":
        return ("这个 PDF 是加密的（需要打开密码），没有读取；"
                "先在阅读器里另存为不加密的 PDF 再给我")
    if code == "pdf_not_found":
        return "文件不存在"
    return "读不出来：这不是有效的 PDF（文件可能已损坏）"


# ---------------------------------------------------------------- 生成

def create_pdf(text, *, title: str = "", author: str = "") -> bytes:
    """把纯文本排成一份多页 PDF，返回整份字节（调用方负责原子落盘）。

    **排版是有界的、也是如实保证的**：按 Helvetica 的字宽表算宽（ASCII 用真实 AFM 宽度，
    其它 Latin-1 字符按最宽字形保守估），超过可用宽度就自动折行（优先在空格处断，长到
    没有空格的连续串按字符断），排到页面底部就自动翻页。所以不会出现"文字画到页面外面
    还说成功"的情况；如果折行+翻页之后页数超过上限，**在生成字节之前**就报
    ``pdf_too_large``，一个文件都不产出。

    分页符是换页字符 ````（与常见文本工具一致）：每一段从新的一页开始。只支持
    Latin-1 可表示的字符（Helvetica / WinAnsi），中文等字符**明确拒绝**并说明原因——
    不生成一份"打开是方块"的假 PDF。
    """
    if not isinstance(text, str):
        raise PdfError("text 必须是文本", code="pdf_invalid_text")
    if len(text) > PDF_CREATE_MAX_CHARS:
        raise PdfError(
            f"正文超过 {PDF_CREATE_MAX_CHARS} 字上限，没有生成", code="pdf_too_large")
    # 先按 Latin-1 过一遍编码闸：编码都不成立就别说排版。
    segments = [_encode_page(page) for page in text.split("")]
    pages: list = []
    for segment in segments:
        pages.extend(_layout_segment(segment))
    if len(pages) > PDF_CREATE_MAX_PAGES:
        raise PdfError(
            f"排完需要 {len(pages)} 页，超过 {PDF_CREATE_MAX_PAGES} 页上限（正文没有"
            "超出字数上限，但按页面宽度折行后页数过多）：请缩短内容或拆成几份，"
            "这次没有生成文件", code="pdf_too_large")
    return _assemble(pages, title=str(title or ""), author=str(author or ""))


def _layout_segment(lines) -> list:
    """一段（```` 之间）的行 → 一页或多页的**已折行**行列表。"""
    usable = (PAGE_WIDTH - 2 * _LEFT_MARGIN) * LINE_WIDTH_SAFETY
    per_page = max(1, int((_TOP_MARGIN - _BOTTOM_MARGIN) // _LEADING))
    wrapped: list = []
    for line in lines:
        wrapped.extend(_wrap_line(line, usable))
    if not wrapped:
        return [[]]
    return [wrapped[start:start + per_page] for start in range(0, len(wrapped), per_page)]


def _char_width(char: str) -> int:
    """单个字符在 Helvetica 里的宽度（1/1000 em）。

    ASCII 用真正的 AFM 宽度（这样每行能放 80 多个字符，不至于排得像窄条）；其余
    Latin-1 字符按 :data:`_WIDEST_GLYPH` 保守估——估大一点只会让行短一些，绝不会让
    文字跑到页面外面。
    """
    code = ord(char)
    if 32 <= code <= 126:
        return _HELVETICA_WIDTHS[code - 32]
    return _WIDEST_GLYPH


def _text_width(text: str, size: float) -> float:
    return sum(_char_width(char) for char in text) * size / 1000.0


def _wrap_line(line: str, usable: float) -> list:
    """按可用宽度折行；优先在空格处断，超长无空格串按字符硬断。空行保留为空行。"""
    text = line.decode("latin-1") if isinstance(line, (bytes, bytearray)) else str(line)
    if not text:
        return [b""]
    lines: list = []
    rest = text
    while rest:
        if _text_width(rest, _FONT_SIZE) <= usable:
            lines.append(rest.encode("latin-1"))
            break
        # 能放下的最长前缀
        width = 0.0
        cut = 0
        for index, char in enumerate(rest):
            width += _char_width(char) * _FONT_SIZE / 1000.0
            if width > usable:
                break
            cut = index + 1
        cut = max(1, cut)
        break_at = rest.rfind(" ", 0, cut)
        if break_at > 0:
            lines.append(rest[:break_at].encode("latin-1"))
            rest = rest[break_at + 1:]
        else:
            lines.append(rest[:cut].encode("latin-1"))
            rest = rest[cut:]
    return lines or [b""]


def _encode_page(page: str) -> list:
    """一页 → 逐行 Latin-1 字节；不可表示的字符在这里就拒绝（不带原文回显）。"""
    lines: list[bytes] = []
    for line in page.split("\n"):
        try:
            lines.append(line.encode("latin-1"))
        except UnicodeEncodeError:
            bad = _first_unencodable(line)
            raise PdfError(
                "这段文字里有 Latin-1 表示不了的字符"
                f"（第一个是 U+{ord(bad):04X}）："
                "生成的 PDF 用的是标准字体 Helvetica（WinAnsi），中文等字符需要嵌入字体，"
                "当前不新增依赖，所以没有生成。可以改用文本文件（.txt/.md），"
                "或把内容写成英文/数字再生成 PDF",
                code="pdf_create_encoding") from None
    return lines


def _first_unencodable(line: str) -> str:
    for char in line:
        try:
            char.encode("latin-1")
        except UnicodeEncodeError:
            return char
    return ""


def _escape(line: bytes) -> bytes:
    """PDF 字面量字符串的转义：``\\`` ``(`` ``)`` 三个字符。"""
    return (line.replace(b"\\", b"\\\\")
            .replace(b"(", b"\\(")
            .replace(b")", b"\\)"))


def _content_stream(lines) -> bytes:
    body = bytearray(b"BT\n")
    body += f"/F1 {_FONT_SIZE} Tf\n{_LEADING} TL\n".encode("ascii")
    body += f"{_LEFT_MARGIN} {_TOP_MARGIN} Td\n".encode("ascii")
    for index, line in enumerate(lines):
        if index:
            body += b"T*\n"
        body += b"(" + _escape(line) + b") Tj\n"
    body += b"ET\n"
    return bytes(body)


def _assemble(pages, *, title: str, author: str) -> bytes:
    """拼一份结构完整的 PDF（未压缩内容流 + 正确的 xref 偏移）。"""
    # 对象编号：1 = Catalog，2 = Pages，其后每页两个（Page, Contents），最后 Font / Info。
    font_id = 3 + 2 * len(pages)
    info_id = font_id + 1
    objects: list[bytes] = [b"", b""]
    for offset, lines in enumerate(pages):
        if offset % 8 == 0:
            # K5：生成大 PDF 时按页检查取消/预算（拼装是纯内存工作，停下不需要回滚）。
            tx.checkpoint('拼装 PDF 页面时')
        page_id = 3 + 2 * offset
        content_id = page_id + 1
        stream = _content_stream(lines)
        objects.append(
            (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 {_A4_HEIGHT}] "
             f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
             f"/Contents {content_id} 0 R >>").encode("ascii"))
        objects.append(
            b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n"
            + stream + b"endstream")
    objects.append(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    info = b"<< /Producer (feiyu-assistant)"
    if title:
        info += b" /Title (" + _escape(_info_text(title)) + b")"
    if author:
        info += b" /Author (" + _escape(_info_text(author)) + b")"
    info += b" >>"
    objects.append(info)

    kids = " ".join(f"{3 + 2 * offset} 0 R" for offset in range(len(pages)))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = (
        f"<< /Type /Pages /Count {len(pages)} /Kids [{kids}] >>").encode("ascii")

    out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode("ascii")
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info {info_id} 0 R >>\n"
        f"startxref\n{xref_at}\n%EOF\n").encode("ascii")
    return bytes(out)


def _info_text(value: str) -> bytes:
    """信息字典里的字符串同样只收 Latin-1；不合法就整段留空（不阻断生成）。"""
    try:
        return str(value).encode("latin-1")
    except UnicodeEncodeError:
        return b""


# ---------------------------------------------------------------- 工具面

def document_tools(root=None, *, trust=None, confirmer=None, record_dir="") -> list:
    """`fs_pdf_create`（生成新 PDF，限工作区、不覆盖）。读取走 `fs_structured` 的
    `fs_document`（同一份白名单根），本模块不重复挂一个读工具。

    ``trust`` / ``confirmer`` / ``record_dir`` 是写授权的三个注入面（与
    `agent_write.write_tools` 同一份实现）：生成 PDF 是**新建**一个文件（目标已存在就
    拒绝、绝不覆盖），所以危险类是 `create`——`workspace` 档下它不用问。
    """
    from .agent_write import (
        _commit_new_file,
        _ensure_parent,
        _quiet_unlink,
        _workspace_root,
        authorize_write_tools,
        resolve_workspace_path,
    )

    workspace = _workspace_root(root)

    def create(args: dict) -> ToolOutcome:
        target = resolve_workspace_path(args.get("path"), workspace)
        if not is_pdf_path(target):
            raise ToolError(
                "生成 PDF 时路径要用 .pdf 后缀（否则后面打开它的程序会认错格式）",
                code="pdf_suffix_required")
        text = args.get("text")
        if not isinstance(text, str) or not text:
            raise ToolError("没有给出要写进 PDF 的正文", code="fs_no_text")
        status = (f"📄 正在生成 PDF：{target.name}",)
        tx.checkpoint('生成 PDF 之前')
        try:
            data = create_pdf(text, title=str(args.get("title") or ""))
        except PdfError as exc:
            raise ToolError(str(exc), code=exc.code) from exc
        page_count = len(text.split("\f"))
        # 生成不是覆盖：已有文件（含悬空链接占位）就明说，绝不静默替换用户的文件。
        if os.path.lexists(str(target)):
            raise ToolError("目标位置已经有东西了（生成 PDF 不覆盖）", code="fs_target_exists")
        _ensure_parent(target, workspace)
        staged = _stage_bytes(target, data)
        try:
            identity = _commit_new_file(staged, target)
        except FileExistsError:
            raise ToolError("目标位置已经有东西了（生成 PDF 不覆盖）",
                            code="fs_target_exists") from None
        finally:
            _quiet_unlink(staged)
        # 生成记录：撤销"生成"要靠它（没有旧内容可备份，所以判据是发布凭据）。
        # 记不下来就回滚刚发布的那一份——绝不留"文件生成了、却撤不掉"的中间态。
        from .agent_write import TARGET_REMOVED, _drop_published_target, record_created_file

        try:
            record_created_file(target, workspace, identity)
        except ToolError as exc:
            removed, _verdict = _drop_published_target(target, identity)
            tail = "" if removed or _verdict == TARGET_REMOVED else                 "；刚生成的那一份也没能删掉，请手动确认"
            raise ToolError(
                f"{exc}（所以这份 PDF 没有保留下来{tail}）",
                code=exc.code) from exc
        body = (f"已生成 PDF：{target}\n大小：{len(data)} 字节 · {page_count} 页\n"
                f"（只写标准字体 Helvetica，Latin-1 之外的字符在生成前就会被拒绝）")
        return ToolOutcome(body, True, status, detail=f"生成 {page_count} 页 PDF")

    tools = [
        ToolSpec(
            "fs_pdf_create",
            "在工作区里生成一份新的 PDF（原子写入，**不覆盖**已有文件）。"
            f"正文按换行分行、按换页符（\\f）分页；上限 {PDF_CREATE_MAX_PAGES} 页 / "
            f"{PDF_CREATE_MAX_CHARS} 字。"
            "生成用的是标准字体 Helvetica（WinAnsi），只支持 Latin-1 能表示的字符："
            "中文等字符会被明确拒绝（需要嵌入字体，当前不新增依赖），"
            "这种时候请改写成 .txt / .md 文本文件，不要说 PDF 已经生成。"
            "读取已有 PDF 用 fs_document（本工具只生成，不改已有 PDF）。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": "工作区内的 .pdf 目标路径（已存在会拒绝）"},
                    "text": {"type": "string",
                             "description": "PDF 正文（换行=换行，\\f=换页）"},
                    "title": {"type": "string", "description": "可选，PDF 标题元信息"},
                },
                "required": ["path", "text"],
            },
            create,
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_OFFICE_TIMEOUT_S,
            # 只生成**新文件**：目标已存在就拒绝（`fs_target_exists`），不覆盖任何内容。
            read_only=False,
        ),
    ]
    return authorize_write_tools(tools, workspace=workspace, trust=trust,
                                 confirmer=confirmer, record_dir=record_dir)


def _stage_bytes(target: Path, data: bytes) -> Path:
    """把字节写到目标同目录的临时文件（发布由 ``_commit_new_file`` 排他完成）。"""
    from .agent_write import _quiet_unlink

    handle = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    fd, name = handle
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        _quiet_unlink(Path(name))
        raise
    return Path(name)


__all__ = [
    "PDF_CREATE_MAX_CHARS",
    "PDF_CREATE_MAX_PAGES",
    "PDF_READ_DEFAULT_PAGES",
    "PDF_READ_MAX_CHARS",
    "PDF_READ_MAX_PAGES",
    "PAGE_NO_TEXT",
    "PdfError",
    "PdfPage",
    "PdfView",
    "create_pdf",
    "document_tools",
    "is_pdf_path",
    "qtpdf_available",
    "read_pdf",
]
