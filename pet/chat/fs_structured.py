# -*- coding: utf-8 -*-
"""K4C / F1：文本、代码与结构化数据的可预测读写（含 `fs_document` 的统一入口）。

**为什么单独一个模块**：编码、BOM、换行、流式分页、CSV/JSON/XML/INI 的视图，是
「内容怎么理解」这一层职责；`agent_tools.py` 是注册表与安全收口，`agent_write.py` 是
写事务面，两者都不该继续兼职格式解析（总账 F0a）。安全的每一道闸仍复用既有实现：
路径一律走 `agent_tools.resolve_in_roots`（白名单 + realpath + 设备名 + 不泄露存在性），
写仍走 `agent_write`（围栏 + 原子写 + 备份 + 撤销）。

五条边界（改之前先读完）：

1. **可预测解码**：UTF-8 / UTF-8 BOM / UTF-16 BOM / GB18030 逐个认；认不出就是
   ``fs_binary`` / ``fs_decode``，**绝不用 U+FFFD 顶上**（替换字符会把"读不懂"变成
   "读到了怪字符"，模型据此改文件就是改错）。
2. **写回原样**：``encode_text`` 按检测到的编码 + BOM 写回，所以编辑一个 GB18030 的
   CSV 之后它还是 GB18030 + CRLF；编码表示不了新文字时明确拒绝
   （``fs_encoding_unsupported_char``），不静默换成 UTF-8。
3. **大文件有界**：超过一次性读取上限的文本走**流式分页**（增量解码、按字符跳过），
   内存与整数无关只与块大小有关；此时 ``total`` 如实是 None（没数完就不编数字）。
4. **结构化按内容处理，缺解析器就如实说**：CSV/TSV、JSON/JSONL、XML、INI、Markdown
   各有视图；XML 的 DOCTYPE/实体一律拒绝（XXE 与实体膨胀）；**没有 YAML 解析器就按
   纯文本处理并明说**，不伪造结构化成功。
5. **只读入口不外扩**：本模块的 `fs_document` 只挂在 `agent_registry` 上；定时任务
   那条装配面（`agent_tools._fs_tools`）一个字节都没变（`scheduler 不扩权`）。
"""

from __future__ import annotations

import codecs
import configparser
import csv
import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from .. import platform_facts
from . import tool_execution as tx
from .agent_tools import (
    FS_DOCUMENT_TIMEOUT_S,
    FS_READ_MAX_BYTES,
    FS_READ_MAX_CHARS,
    FS_READ_PAGE_TOTAL_CHARS,
    RESULT_BUDGET_FS_DOCUMENT,
    ToolError,
    ToolOutcome,
    ToolSpec,
    _paging_int_arg,
    resolve_in_roots,
)

log = logging.getLogger(__name__)

#: 文本后缀（按内容解码，不按后缀拒绝）。扩展名只用来选视图，不决定能不能读。
TEXT_SUFFIXES = frozenset({
    ".txt", ".text", ".md", ".markdown", ".rst", ".log", ".out", ".err",
    ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".xml", ".ini", ".cfg", ".conf",
    ".yaml", ".yml", ".toml", ".properties", ".env", ".sql", ".html", ".htm",
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".java", ".c", ".h", ".cpp", ".hpp",
    ".cs", ".go", ".rs", ".rb", ".php", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd",
    ".css", ".scss", ".less", ".lua", ".kt", ".swift", ".m", ".mm", ".r", ".pl",
    ".gitignore", ".dockerignore", ".editorconfig",
})
#: 结构化视图（有专门解析器）；YAML 没有解析器，属于**保守文本**而不是这一类。
STRUCTURED_KINDS = {
    ".csv": "csv",
    ".tsv": "tsv",
    ".json": "json",
    ".jsonl": "jsonl",
    ".ndjson": "jsonl",
    ".xml": "xml",
    ".ini": "ini",
    ".cfg": "ini",
    ".conf": "ini",
}
#: 只按纯文本处理、但视图有专门说法（不解析）。
TEXTUAL_KINDS = {
    ".yaml": "yaml",
    ".yml": "yaml",
    ".md": "markdown",
    ".markdown": "markdown",
    ".log": "log",
    ".out": "log",
    ".err": "log",
}
_CODE_SUFFIXES = frozenset({
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".java", ".c", ".h", ".cpp", ".hpp",
    ".cs", ".go", ".rs", ".rb", ".php", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd",
    ".css", ".scss", ".less", ".lua", ".kt", ".swift", ".m", ".mm", ".r", ".pl", ".sql",
    ".html", ".htm", ".toml",
})

#: 一次性读入的上限与分页上限（与 `agent_tools` 同一口径，由测试钉住相等）。
RETRY_READ_MAX_BYTES = FS_READ_MAX_BYTES
TEXT_PAGE_MAX_CHARS = FS_READ_MAX_CHARS
#: 流式分页的块大小（增量解码的粒度；内存 ≈ 2 块）。
STREAM_CHUNK_CHARS = 64 * 1024
#: 结构化解析的字数/行数上限：超过就如实拒绝（先分页读，再按需处理）。
STRUCTURED_MAX_CHARS = 2_000_000
STRUCTURED_MAX_ROWS = 200_000
STRUCTURED_PREVIEW_ROWS = 5
STRUCTURED_MAX_BAD_LINES = 10
STRUCTURED_MAX_KEYS = 40
STRUCTURED_MAX_DEPTH = 12

#: 文档视图上限。
DOC_MAX_SHEET_CELLS = 400
DOC_MAX_TEXT_CHARS = 20000

#: 附件取材（B3）：一次发送里每种文档最多带多少"单位"进入上下文。
#: 这些是**页/表**的硬上限，与 :data:`DOC_MAX_TEXT_CHARS` 的字数上限一起兜住
#: 最坏解析时间——撞上上限一律如实标注，不静默砍掉。
DOC_ATTACH_MAX_SHEETS = 3
DOC_ATTACH_MAX_SLIDES = 30
DOC_ATTACH_MAX_PDF_PAGES = 20
#: 单张工作表 XML 的解析上限（附件取材专用）：聊天只取前几百个单元格，没有理由为了
#: 它们把一张几十万行的表整份解析一遍。实测 ``read_sheet`` 的成本约 0.08 ms/KB
#: （XML 163 KB → 29 ms / 855 KB → 80 ms / 1.7 MB → 164 ms / 7.2 MB → 543 ms），
#: 2 MiB 封顶约 200 ms，且只在**按下发送**那一刻发生一次；超过这个上限就只报工作表名
#: 与一句原因（`xlsx_sheet_parse_too_large`），不静默丢。
DOC_ATTACH_SHEET_MAX_BYTES = 2 * 1024 * 1024

_NEWLINE_KINDS = (("\r\n", "CRLF"), ("\n", "LF"), ("\r", "CR"))
_UTF8_BOM = b"\xef\xbb\xbf"
_UTF16_LE_BOM = b"\xff\xfe"
_UTF16_BE_BOM = b"\xfe\xff"

#: 二进制**魔数**：改个 .txt 后缀不等于它是文本。判据分两档（K4D-FIX）：
#:
#: * **硬签名**（第三项 ``None``）：魔数本身含控制字节/高位字节，正常文本不可能以它
#:   开头（``PK\x03\x04``、``\x7fELF``、``Rar!\x1a\x07``…）——直接判二进制。
#: * **软签名**（第三项是校验函数）：魔数是**可打印 ASCII**（``%PDF-``、``GIF87a``、
#:   ``wOFF``…），一份"讲 PDF 的变更说明"也能这么开头。这时必须再过一个**有界结构**
#:   校验（只看前 4 KiB，不做全文扫描），并且接受"内容本身就像二进制"作为旁证。
#:   两道都不成立就按文本处理——**不能凭前缀拒绝合法文本**。
BINARY_SIGNATURES = (
    (b"\x7fELF", "ELF 可执行文件", None),
    (b"MZ\x90\x00", "Windows 可执行文件", None),
    (b"\x89PNG\r\n\x1a\n", "PNG 图片", None),
    (b"\xff\xd8\xff", "JPEG 图片", None),
    (b"PK\x03\x04", "ZIP 压缩包（也可能是 Office 文档）", None),
    (b"\x1f\x8b\x08", "gzip 压缩文件", None),
    (b"7z\xbc\xaf\x27\x1c", "7z 压缩包", None),
    (b"Rar!\x1a\x07", "RAR 压缩包", None),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "OLE 复合文档（加密的 Office 文件）", None),
    (b"SQLite format 3\x00", "SQLite 数据库", None),
    (b"ID3\x03\x00", "MP3 音频", None),
    (b"ID3\x04\x00", "MP3 音频", None),
    (b"OggS\x00", "Ogg 媒体文件", None),
    (b"\xca\xfe\xba\xbe", "Java class / Mach-O 二进制", None),
    (b"%PDF-", "PDF 文档", "_pdf_structure"),
    (b"GIF87a", "GIF 图片", "_gif_structure"),
    (b"GIF89a", "GIF 图片", "_gif_structure"),
    (b"wOFF", "WOFF 字体", "_woff_structure"),
    (b"wOF2", "WOFF2 字体", "_woff_structure"),
)

#: 软签名结构校验只看这么长的头部（有界；不为了"是不是 PDF"读整份文件）。
SNIFF_HEAD_BYTES = 4096

_PDF_HEAD_RE = re.compile(rb"%PDF-\d\.\d")


def _content_looks_binary(sample: bytes) -> bool:
    """内容特征：NUL，或非打印控制字符超过 2%（``\\t\\r\\n\\f`` 不算）。"""
    if b"\x00" in sample:
        return True
    if not sample:
        return False
    text = sample.decode("latin-1")
    control = sum(1 for char in text if char < " " and char not in "\t\r\n\f")
    return control * 50 >= len(text)


def _has_control_bytes(sample: bytes) -> bool:
    """这一小段里有没有**控制字节**（不含 	

，也不算 0x7f 以外的高位字节）。

    为什么不是"非 ASCII 就算二进制"：中文 UTF-8 全是高位字节，而真正的 GIF 宽高、
    WOFF 表数量这些字段里必有 0x00/低位控制字节——用控制字节区分才不会误伤中文段落。
    """
    for byte in sample:
        if byte == 0x7F:
            return True
        if byte < 0x20 and byte not in (0x09, 0x0A, 0x0D, 0x0C):
            return True
    return False


def _pdf_structure(head: bytes) -> bool:
    """真 PDF 的头部**紧跟着对象**（``1 0 obj`` / ``/Type``），说明文档里没有这些。"""
    if not _PDF_HEAD_RE.match(head):
        return False
    window = head[:SNIFF_HEAD_BYTES].lower()
    return b" obj" in window or b"/type" in window or b"%%eof" in window


def _gif_structure(head: bytes) -> bool:
    """GIF 的 6 字节签名后面是宽高与标志位：真图这里必有控制字节。"""
    return _has_control_bytes(head[6:13])


def _woff_structure(head: bytes) -> bool:
    """WOFF 的签名后面是 flavor/表数量：真字体这里必有控制字节。"""
    return _has_control_bytes(head[4:16])


_STRUCTURE_CHECKS = {
    "_pdf_structure": _pdf_structure,
    "_gif_structure": _gif_structure,
    "_woff_structure": _woff_structure,
}


class StructuredError(ValueError):
    """读不懂这份内容时的可预期失败：``code`` 给程序读，消息给用户看。"""

    def __init__(self, message, code: str = "fs_structured_failed"):
        super().__init__(message)
        self.code = str(code or "fs_structured_failed")


@dataclass(frozen=True)
class TextMeta:
    """一份文本的真实形态：编码、BOM、换行、尾部换行。

    ``encoding`` 是可以直接交给 ``str.encode`` 的编解码器名（``utf-8`` /
    ``utf-8-sig`` / ``gb18030`` / ``utf-16-le`` / ``utf-16-be``）；BOM 单独记，
    写回时**原样**再贴上去。
    """

    encoding: str = "utf-8"
    bom: bytes = b""
    newline: str = ""
    trailing_newline: bool = False
    mixed_newline: bool = False


@dataclass(frozen=True)
class TextPage:
    """一页正文。``total`` 为 None 表示"没数过整份"（流式读取），不是"未知就编一个"。"""

    text: str
    offset: int
    limit: int
    total: int | None
    has_more: bool
    next_offset: int | None
    meta: TextMeta
    streaming: bool = False


@dataclass(frozen=True)
class StructureView:
    """一份结构化/文本内容的结构摘要。``facts`` 是给程序与测试读的事实。"""

    kind: str
    text: str
    facts: dict = field(default_factory=dict)


@dataclass(frozen=True)
class DocumentText:
    """一份文档**附件**取到的正文（B3）。

    与 :class:`TextPage` 的区别：那一条是"给工具读的一页"，能分页、能按 offset 续读；
    附件的取材料是**一次性的、有界的**——发送时读一份，超限如实标注，不留在内存里。

    - ``units`` / ``total_units``：真正解析到的单位数与文件里的真实单位数（工作表 /
      幻灯片 / 页）。两者不等就一定 ``truncated``，"共 40 页只带了 20 页"必须能说出来。
    - ``note``：一句补充（哪张表、多少行多少列、编码/跳过了什么），空串表示不用补充。
    """

    kind: str
    text: str
    truncated: bool
    units: int
    total_units: int
    note: str = ""


# ---------------------------------------------------------------- 解码 / 编码

def _newline_meta(text: str) -> tuple:
    """``(换行串, 是否混合, 是否有换行)``：三种换行各自计数，不把 CRLF 里的 LF 再数一遍。"""
    crlf = text.count("\r\n")
    cr = text.count("\r") - crlf
    lf = text.count("\n") - crlf
    counts = {"\r\n": crlf, "\r": cr, "\n": lf}
    present = [pattern for pattern, value in counts.items() if value]
    if not present:
        return "", False, False
    if len(present) > 1:
        # 混合换行：报出现最多的那种，同时标记 mixed（调用方不许当成"统一换行"）。
        newline = max(counts, key=lambda pattern: counts[pattern])
        return newline, True, True
    return present[0], False, True


def binary_signature(data) -> str:
    """文件头是不是某个二进制格式；是就返回**人话格式名**，不是返回空串。

    软签名（可打印 ASCII 魔数）必须同时满足"有界结构成立"或"内容本身就像二进制"，
    否则按文本处理——``%PDF-`` 开头的变更说明、``GIF89a`` 开头的科普段落都是正常文本。
    """
    head = bytes(data or b"")[:SNIFF_HEAD_BYTES]
    for magic, label, check in BINARY_SIGNATURES:
        if not head.startswith(magic):
            continue
        if check is None:
            return label
        verify = _STRUCTURE_CHECKS.get(check)
        if verify is not None and verify(head):
            return label
        if _content_looks_binary(head):
            return label
        return ""                       # 只是长得像：按文本处理，不拒绝
    return ""


def _binary_message(label: str) -> str:
    return (f"这不是文本文件：文件头是{label}的格式（可能只是改了后缀）。"
            "按文本读会把二进制当文字，所以没有读；要处理它请用对应的工具/程序")


#: UTF-16 无 BOM 的探针只看开头这么多字节（有界，且够长到能看出字节奇偶规律）。
UTF16_PROBE_BYTES = 4096
#: 探针要求：较稀那一侧的 NUL 个数不超过较密一侧的这个比例（"奇偶规律"够显著）。
UTF16_PROBE_MAX_MINOR_RATIO = 0.25
#: 探针要求：解出来的文本里"控制字符"占比不超过这个值（二进制解出来会满是控制字节）。
UTF16_PROBE_MAX_CONTROL_RATIO = 0.02


def _text_is_plausible(text: str) -> bool:
    """解出来的东西像不像文本：控制字符（制表/换行/换页以外）必须很少。"""
    if not text:
        return False
    control = sum(1 for char in text if char < " " and char not in "\t\r\n\f")
    return control * 100 <= len(text) * (UTF16_PROBE_MAX_CONTROL_RATIO * 100)


def _utf16_without_bom(payload: bytes) -> tuple[str, str] | None:
    """没有 BOM 的 UTF-16 → ``(文本, 编码名)``；不像就返回 ``None``。

    为什么值得单独一条：Windows 上一堆工具（导出、脚本、.reg 旁路、部分编辑器）
    写出的"Unicode 文本"就是**无 BOM 的 UTF-16LE**，而它含 0x00 字节，会被"含 NUL
    就是二进制"这条正确但不够细的规则直接拒掉，用户拿到「请先另存为 UTF-8」。

    判据（保守，宁可漏判也不误判——误判会把二进制当文本吐一屏乱码）：

    1. 只看前 4 KiB，按**字节奇偶**数 NUL：纯 ASCII 的 UTF-16LE 里 NUL 几乎全落在
       奇数位（``'a'`` = ``61 00``），BE 反过来；
    2. 少数侧不能超过多数侧的 25%——中文码位的高字节偶尔也会是 0（``一`` = ``00 4E``），
       所以是**比例**判据而不是"必须为 0"；
    3. 能按该编码**严格**解出（不 replace），解出的文本不含 NUL、控制字符占比 <2%。

    三条同时成立才算；否则交给后面的 NUL 判据说"这是二进制"。**纯 CJK 的无 BOM
    UTF-16（前面一个 NUL 都没有）不走这条**，仍按二进制报错并提示另存 UTF-8——
    报告 §5 写了这个已知边界。
    """
    sample = payload[:UTF16_PROBE_BYTES]
    if len(sample) < 8:
        return None
    even_nuls = sample[0::2].count(0)
    odd_nuls = sample[1::2].count(0)
    if odd_nuls > even_nuls:
        encoding, major, minor = "utf-16-le", odd_nuls, even_nuls
    elif even_nuls > odd_nuls:
        encoding, major, minor = "utf-16-be", even_nuls, odd_nuls
    else:
        return None
    if major < 2 or minor > major * UTF16_PROBE_MAX_MINOR_RATIO:
        return None
    # 首字符的**低字节**不许是 0（码位是 256 的整数倍，如 `Ā`=U+0100、`一`=U+4E00）：
    # 这类极罕见，而"以 0x00 打头的字节流"恰恰是二进制文件的常见形态。**宁可不猜**——
    # 漏判只是回到原来那句"请另存为 UTF-8"，误判才会把二进制当文本吐一屏乱码。
    # `tests/file_corpus.py` 的 `utf16/no_bom.txt`（`\x00\x01\x02\x03` + 正常 UTF-16LE
    # 正文）就是这个判据的反例样本：它能被"解出来"，但前面四个字节是垃圾。
    low_byte = sample[0] if encoding == "utf-16-le" else sample[1]
    if low_byte == 0:
        return None
    try:
        text = payload.decode(encoding)
    except UnicodeDecodeError:
        return None
    if "\x00" in text or not _text_is_plausible(text[:UTF16_PROBE_BYTES]):
        return None
    return text, encoding


def decode_bytes(data) -> tuple[str, TextMeta]:
    """字节 → ``(文本, 形态)``；二进制/错编码**明确失败**，不做替换解码。

    **BOM 不改变结论**（K4D-FIX）：判"是不是文本"看的是 BOM 之后的正文。同一段内容
    加不加 UTF-8 BOM，必须得到同一个答案——否则"文件被我另存成带 BOM"就会悄悄改变
    工具的判断。UTF-16 的 BOM 本身就是"这是一份文本"的声明，其正文是解码后的文本。
    **没有 BOM 的 UTF-16** 由 :func:`_utf16_without_bom` 认（2026-10-31 补的漏网）。
    """
    payload = bytes(data or b"")
    if not payload:
        return "", TextMeta()
    if payload.startswith(_UTF8_BOM):
        body = payload[len(_UTF8_BOM):]
        binary = binary_signature(body)
        if binary:
            raise StructuredError(_binary_message(binary), code="fs_binary")
        text = _decode_strict(body, ("utf-8",), "UTF-8 BOM")
        return text, _meta("utf-8-sig", _UTF8_BOM, text)
    if payload.startswith(_UTF16_LE_BOM):
        body = payload[len(_UTF16_LE_BOM):]
        text = _decode_strict(body, ("utf-16-le",), "UTF-16LE BOM")
        return text, _meta("utf-16-le", _UTF16_LE_BOM, text)
    if payload.startswith(_UTF16_BE_BOM):
        body = payload[len(_UTF16_BE_BOM):]
        text = _decode_strict(body, ("utf-16-be",), "UTF-16BE BOM")
        return text, _meta("utf-16-be", _UTF16_BE_BOM, text)
    binary = binary_signature(payload)
    if binary:
        raise StructuredError(_binary_message(binary), code="fs_binary")
    if b"\x00" in payload:
        # 含 NUL 不一定就是二进制：无 BOM 的 UTF-16 正文里满是 0x00（见上面那条）。
        detected = _utf16_without_bom(payload)
        if detected is not None:
            text, encoding = detected
            return text, _meta(encoding, b"", text)
        raise StructuredError(
            "这不是文本文件（含 NUL 字节）；没有 BOM 的 UTF-16 也按二进制处理，"
            "请先另存为 UTF-8", code="fs_binary")
    text = _decode_strict(payload, ("utf-8", "gb18030"), "UTF-8 或 GB18030")
    return text, _meta("utf-8" if _fits(payload, "utf-8") else "gb18030", b"", text)


def _fits(payload: bytes, encoding: str) -> bool:
    try:
        payload.decode(encoding)
    except UnicodeDecodeError:
        return False
    return True


def _decode_strict(payload: bytes, encodings, label: str) -> str:
    for encoding in encodings:
        try:
            text = payload.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" in text:
            raise StructuredError(
                "这不是文本文件（解码后含 NUL 字节）", code="fs_binary")
        return text
    raise StructuredError(
        f"无法按 {label} 解码（编码不支持）：没有用替换字符顶上，"
        "请先确认文件编码，或另存为 UTF-8", code="fs_decode")


def _meta(encoding: str, bom: bytes, text: str) -> TextMeta:
    newline, mixed, _has = _newline_meta(text)
    return TextMeta(
        encoding=encoding, bom=bom, newline=newline,
        trailing_newline=text.endswith(("\n", "\r")),
        mixed_newline=mixed and newline != "")


def encode_text(text: str, meta: TextMeta | None = None) -> bytes:
    """按 ``meta`` 的编码 + BOM 写回；表示不了的字符明确拒绝（不偷偷换编码）。"""
    shape = meta or TextMeta()
    codec = "utf-8" if shape.encoding == "utf-8-sig" else (shape.encoding or "utf-8")
    try:
        body = str(text or "").encode(codec)
    except UnicodeEncodeError as exc:
        raise StructuredError(
            f"这份文件是 {shape.encoding} 编码，表示不了新内容里的某个字符"
            f"（{exc.reason}）：没有写入，免得把文件变成一半一个编码。"
            "可以先用 UTF-8 另存一份再改", code="fs_encoding_unsupported_char") from exc
    except LookupError as exc:
        raise StructuredError(
            f"不认识的编码：{shape.encoding}", code="fs_decode") from exc
    return bytes(shape.bom or b"") + body


def meta_summary(meta: TextMeta) -> str:
    """编码/换行的人话摘要（只在这两项**不是默认值**时才需要播报）。"""
    parts = []
    if meta.encoding not in ("", "utf-8"):
        parts.append(f"编码 {meta.encoding.upper()}")
    if meta.bom and meta.encoding == "utf-8":
        parts.append("带 UTF-8 BOM")
    if meta.newline:
        label = {"\r\n": "CRLF", "\n": "LF", "\r": "CR"}.get(meta.newline, "未知换行")
        parts.append(f"换行 {label}" + ("（混合）" if meta.mixed_newline else ""))
    if not meta.trailing_newline and meta.encoding not in ("", "utf-8"):
        parts.append("末尾没有换行")
    return " · ".join(parts)


# ---------------------------------------------------------------- 读（有界 / 流式）

READ_CONDITION_UNKNOWN = "unknown"


def _read_condition(path) -> str:
    """按**普通读取**的共享条件再探一次：``"ok"`` / ``"blocked"`` / ``"unknown"``。

    为什么必须"与普通读取一致"：CPython 的 ``open(path, "rb")`` 用的是
    ``share=READ|WRITE|DELETE``。探测如果用独占共享（``share=0``），那么**任何一个
    正常读者**都会让探测失败——把"别人正在读"错判成"别人在写"，于是把一次权限问题
    说成"文件被占用"。所以这里复刻普通读取的条件：

    * 探测**成功** ⇒ 同样的条件现在能读 ⇒ 原来的失败不是"被占用"（是权限/其它）；
    * 探测失败且 WinError 是 32/33 ⇒ 连普通读都拿不到 ⇒ 确实被独占着；
    * 其它失败（含探测本身出错）⇒ ``unknown``，调用方按"权限或占用（无法确定）"如实说。
    """
    if not platform_facts.is_windows():
        return READ_CONDITION_UNKNOWN
    try:
        import ctypes
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        ]
        invalid = ctypes.c_void_p(-1).value
        share_all = 0x00000001 | 0x00000002 | 0x00000004     # 与 open() 一致
        handle = kernel32.CreateFileW(
            str(path), 0x80000000, share_all, None, 3, 0x02000000, None)
        if handle in (None, invalid):
            code = int(ctypes.get_last_error())
            if code in (32, 33):
                return "blocked"
            if code in (2, 3):
                return "ok"                    # 文件不在了：与"占用"无关
            return READ_CONDITION_UNKNOWN
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return "ok"
    except Exception:  # noqa: BLE001 - 探测失败就是"不确定"，不许猜
        return READ_CONDITION_UNKNOWN


def _os_read_error(exc, target=None) -> StructuredError:
    """把读盘的 OS 失败翻成**人话 + 稳定码**：占用、权限、不存在必须分开。

    判定顺序（K4D-FIX）：

    1. **明确的非共享冲突 winerror** 优先保留 —— 那是 OS 已经说清楚的原因，不用再探；
    2. 明确的 32/33（共享冲突/锁冲突）→ ``fs_locked``；
    3. 底层没给原因（CPython 把共享冲突映射成不带 winerror 的 ``EACCES``）才去探，
       而且探的是**与普通读取一样的共享条件**；
    4. 探不出来就报"权限或占用（无法确定）"，不许把不确定说成确定。
    """
    if isinstance(exc, FileNotFoundError):
        return StructuredError("文件不存在", code="fs_not_found")
    if isinstance(exc, PermissionError):
        winerror = int(getattr(exc, "winerror", 0) or 0)
        if winerror in (32, 33):
            return StructuredError(
                "这个文件正被别的程序占用（读不出来）：先关掉占用它的程序再试",
                code="fs_locked")
        if winerror:
            return StructuredError(
                f"没有读取这个文件的权限（WinError {winerror}，不是共享冲突）",
                code="fs_permission")
        condition = _read_condition(target) if target is not None else READ_CONDITION_UNKNOWN
        if condition == "blocked":
            return StructuredError(
                "这个文件正被别的程序占用（读不出来）：先关掉占用它的程序再试",
                code="fs_locked")
        if condition == "ok":
            return StructuredError(
                "没有读取这个文件的权限（或这份文件在只读位置上）", code="fs_permission")
        return StructuredError(
            "读不出来：没有读取权限，或者文件正被别的程序占用（这两种从系统返回的错误里"
            "分辨不出来）；先确认文件没被打开着、再看它的权限", code="fs_permission")
    return StructuredError(f"读取失败（{type(exc).__name__}）", code="fs_not_found")


def os_read_error(exc, target=None) -> StructuredError:
    """读盘失败 → 人话 + 稳定码的**公开入口**（占用 / 权限 / 不存在分开）。

    附件链（`pet/chat/attachments.read_text_attachment`）用它，是为了让"被 Excel
    开着的表格"得到「这个文件正被别的程序占用」，而不是 `errno` 翻过来的
    「Permission denied」。判定逻辑只有 `_os_read_error` 那一份。
    """
    return _os_read_error(exc, target)


def read_text_page(path, offset: int = 0, limit: int = TEXT_PAGE_MAX_CHARS, *,
                   max_bytes: int = RETRY_READ_MAX_BYTES) -> TextPage:
    """读一页正文：小文件整份解码（有界），大文件**流式**跳过再取。

    ``total`` 只在整份数过时才给数字；流式读取时是 None。``offset`` 超过正文长度
    返回空页（``has_more=False``），不抛异常——模型上翻过头不该被当成错误打断。
    """
    target = Path(str(path))
    start = max(0, int(offset))
    page_limit = max(1, int(limit))
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise _os_read_error(exc, target) from exc
    if size <= max_bytes:
        data = _read_bytes(target, max_bytes)
        text, meta = decode_bytes(data)
        total = len(text)
        actual = min(start, total)
        end = min(total, actual + page_limit)
        has_more = end < total
        return TextPage(text=text[actual:end], offset=actual, limit=page_limit,
                        total=total, has_more=has_more,
                        next_offset=end if has_more else None,
                        meta=meta, streaming=False)
    return _stream_page(target, start, page_limit)


def _read_bytes(target: Path, limit: int) -> bytes:
    try:
        with open(target, "rb") as handle:
            return handle.read(limit + 1)
    except OSError as exc:
        raise _os_read_error(exc, target) from exc


def _stream_page(target: Path, start: int, page_limit: int) -> TextPage:
    """流式读一页：增量解码 + 按字符跳过，内存与文件大小无关。

    **编码候选可以重启**：无 BOM 的文件只能靠前面一小段猜编码，而"前 64 KiB 是 ASCII、
    后面才是 GB18030 中文"是很常见的真实形态（国产软件导出的日志/CSV 就是这样）。所以
    这里按候选表逐个试：某个候选在中途解码失败就从头用下一个候选重来，全部失败才是
    ``fs_decode``。NUL 检查放在**解码之后**——UTF-16 的原始字节本来就含 0x00。
    """
    ladder = _candidate_ladder(target)
    failure = None
    for encoding, bom_len in ladder:
        try:
            return _stream_page_with(target, start, page_limit, encoding, bom_len)
        except _DecodeRestart as restart:
            failure = restart
            continue
    tried = "/".join(encoding.upper() for encoding, _bom in ladder)
    raise StructuredError(
        f"这个文件不是可解码的文本（按 {tried} 都读不出来：{failure.reason}），"
        "没有用替换字符顶上", code="fs_decode")


class _DecodeRestart(Exception):
    """当前编码候选在中途失败：换下一个候选从头再来（不是最终错误）。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = str(reason)


def _candidate_ladder(target: Path) -> tuple:
    """→ 有序候选 ``((编码, BOM 字节数), ...)``。

    有 BOM 时 BOM 是权威（只有一个候选）；没有 BOM 也没有 NUL 时先看头部能不能按
    UTF-8 解，能就 UTF-8 优先、GB18030 兜底，否则反过来——两种都会真的试到底。

    **没有 BOM 又有 NUL** 的那一类先过 :func:`_utf16_without_bom`（2026-10-31 补的
    漏网，与 ``decode_bytes`` 用**同一个**探针）：判定通过就只给那一个候选、BOM 字节数
    为 0（没有 BOM 可跳），其余情况仍然按二进制拒掉——探针本身是保守的，宁可漏判。
    """
    try:
        with open(target, "rb") as handle:
            head = handle.read(STREAM_CHUNK_CHARS)
    except OSError as exc:
        raise _os_read_error(exc, target) from exc
    if head.startswith(_UTF8_BOM):
        return (("utf-8", len(_UTF8_BOM)),)
    if head.startswith(_UTF16_LE_BOM):
        return (("utf-16-le", len(_UTF16_LE_BOM)),)
    if head.startswith(_UTF16_BE_BOM):
        return (("utf-16-be", len(_UTF16_BE_BOM)),)
    binary = binary_signature(head)
    if binary:
        raise StructuredError(_binary_message(binary), code="fs_binary")
    if b"\x00" in head:
        # 没有 BOM 又有 NUL：先问无 BOM UTF-16 探针（Windows 上一堆工具写出的
        # "Unicode 文本"就是这种），探针不认才按二进制拒。
        detected = _utf16_without_bom(head)
        if detected is not None:
            return ((detected[1], 0),)
        raise StructuredError(
            "这不是文本文件（含 NUL 字节）；没有 BOM 的 UTF-16 也按二进制处理，"
            "请先另存为 UTF-8 或带 BOM 的 UTF-16", code="fs_binary")
    try:
        codecs.getincrementaldecoder("utf-8")().decode(head, False)
    except UnicodeDecodeError:
        return (("gb18030", 0), ("utf-8", 0))
    return (("utf-8", 0), ("gb18030", 0))


def _stream_page_with(target: Path, start: int, page_limit: int,
                      encoding: str, bom_len: int) -> TextPage:
    """按**一个**候选编码流式读一页；中途解不出来抛 :class:`_DecodeRestart`。"""
    decoder = codecs.getincrementaldecoder(encoding)()
    collected: list = []
    collected_chars = 0
    skipped = 0
    head_sample: list = []
    head_chars = 0
    try:
        with open(target, "rb") as handle:
            if bom_len:
                handle.read(bom_len)
            while True:
                # K5：流式读大文件时按块检查取消/预算（每块 64 KiB，代价可忽略）。
                tx.checkpoint('分页读取文件时')
                chunk = handle.read(STREAM_CHUNK_CHARS)
                if not chunk:
                    try:
                        text = decoder.decode(b"", True)
                    except UnicodeDecodeError as exc:
                        # 末尾是多字节字符的一半（下载中断/写了一半）：这不是"读完了"，
                        # 而是这个编码候选在这一份上不成立 —— 交给候选表换下一个。
                        raise _DecodeRestart(
                            f"末尾按 {encoding.upper()} 有半截字符（{exc.reason}）") from exc
                    if text:
                        _reject_nul(text)
                        skipped, collected_chars = _take(
                            text, start, skipped, page_limit, collected, collected_chars)
                        head_sample, head_chars = _sample(head_sample, head_chars, text)
                    break
                try:
                    text = decoder.decode(chunk, False)
                except UnicodeDecodeError as exc:
                    raise _DecodeRestart(
                        f"第 {skipped + collected_chars} 字附近读到按 {encoding.upper()} "
                        f"解不开的字节（{exc.reason}）") from exc
                if not text:
                    continue
                _reject_nul(text)
                head_sample, head_chars = _sample(head_sample, head_chars, text)
                skipped, collected_chars = _take(
                    text, start, skipped, page_limit, collected, collected_chars)
                if collected_chars > page_limit:
                    break
    except (_DecodeRestart, StructuredError):
        raise
    except OSError as exc:
        raise _os_read_error(exc, target) from exc

    page = "".join(collected)
    has_more = len(page) > page_limit
    text = page[:page_limit]
    meta = TextMeta(
        encoding=encoding,
        bom=_bom_bytes(encoding) if bom_len else b"",
        newline=_newline_meta("".join(head_sample) + text)[0],
        trailing_newline=text.endswith(("\n", "\r")),
    )
    actual = min(start, skipped)
    return TextPage(
        text=text, offset=actual, limit=page_limit, total=None,
        has_more=has_more,
        next_offset=(actual + len(text)) if has_more else None,
        meta=meta, streaming=True)


def _reject_nul(text: str) -> None:
    """解码之后的 NUL 才是"二进制"的证据（UTF-16 的原始字节天然含 0x00）。"""
    if "\x00" in text:
        raise StructuredError("这不是文本文件（解码后含 NUL 字节）", code="fs_binary")


def _take(text: str, start: int, skipped: int, page_limit: int,
          collected: list, collected_chars: int) -> tuple[int, int]:
    """从 ``text`` 里按「还要跳过多少字 / 还差多少字」取料；返回新的两个计数。"""
    index = 0
    if skipped < start:
        need = start - skipped
        step = min(need, len(text))
        skipped += step
        index = step
    remaining = text[index:]
    if not remaining:
        return skipped, collected_chars
    room = page_limit + 1 - collected_chars
    if room <= 0:
        return skipped, collected_chars
    piece = remaining[:room]
    collected.append(piece)
    return skipped, collected_chars + len(piece)


def _sample(sample: list, chars: int, text: str) -> tuple[list, int]:
    room = 4096 - chars
    if room <= 0 or not text:
        return sample, chars
    piece = text[:room]
    sample.append(piece)
    return sample, chars + len(piece)


def _bom_bytes(encoding: str) -> bytes:
    return {"utf-8": _UTF8_BOM, "utf-16-le": _UTF16_LE_BOM,
            "utf-16-be": _UTF16_BE_BOM}.get(encoding, b"")


def _sniff_encoding(target: Path) -> tuple[str, int]:
    """流式读取前先认 BOM / 前 64 KiB 探测编码（返回 ``(编码, BOM 字节数)``）。"""
    try:
        with open(target, "rb") as handle:
            head = handle.read(STREAM_CHUNK_CHARS)
    except OSError as exc:
        raise StructuredError(f"读取失败（{type(exc).__name__}）", code="fs_not_found") from exc
    if head.startswith(_UTF8_BOM):
        return "utf-8", len(_UTF8_BOM)
    if head.startswith(_UTF16_LE_BOM):
        return "utf-16-le", len(_UTF16_LE_BOM)
    if head.startswith(_UTF16_BE_BOM):
        return "utf-16-be", len(_UTF16_BE_BOM)
    if b"\x00" in head:
        raise StructuredError("这不是文本文件（含 NUL 字节）", code="fs_binary")
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        decoder.decode(head, False)
    except UnicodeDecodeError:
        return "gb18030", 0
    return "utf-8", 0


# ---------------------------------------------------------------- 结构化视图

def kind_of(path) -> str:
    """→ ``csv``/``json``/…/``markdown``/``code``/``log``/``text``（按后缀，不改内容）。"""
    suffix = str(getattr(path, "suffix", "") or "").lower()
    if suffix in STRUCTURED_KINDS:
        return STRUCTURED_KINDS[suffix]
    if suffix in TEXTUAL_KINDS:
        return TEXTUAL_KINDS[suffix]
    if suffix in _CODE_SUFFIXES:
        return "code"
    return "text"


def structure_view(path, kind: str | None = None, *, label=None) -> StructureView:
    """结构化/文本视图（有界）。缺解析器的格式**如实降级成纯文本**。

    ``label`` 是渲染用的**路径标签**（`<根名>/相对路径`）：结构化正文会进模型上下文与
    K1 工作记录，绝对路径在那里既是隐私也不是可复用信息，所以调用方传标签进来。
    """
    target = Path(str(path))
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise StructuredError("文件不存在", code="fs_not_found") from exc
    # 只读实际需要的那一点：结构化解析上限是 2M 字，按 UTF-8 最多 4 倍字节；但**先按文件
    # 真实大小封顶**，否则一个 24 字节的 CSV 也会先分配 8 MB 的读缓冲（实测 7.8 MB 峰值）。
    payload = _read_bytes(target, min(max(size, 1), STRUCTURED_MAX_CHARS * 4))
    text, meta = decode_bytes(payload)
    if len(text) > STRUCTURED_MAX_CHARS:
        raise StructuredError(
            f"内容超过 {STRUCTURED_MAX_CHARS} 字的解析上限：先用分页读看清结构，"
            "或拆小之后再解析", code="data_too_large")
    chosen = str(kind or kind_of(target)).lower()
    builder = _BUILDERS.get(chosen, _text_view)
    view = builder(target if label is None else Path(str(label)), text, meta, chosen)
    return view


def _view_text_for(prefix: str, target: Path, text: str, meta: TextMeta) -> tuple[str, dict]:
    """纯文本类视图的公共正文：行数 / 字数 / 编码换行，空文件如实说空。"""
    lines = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
    facts = {"lines": lines, "chars": len(text), "encoding": meta.encoding}
    shape = meta_summary(meta)
    if not text:
        head = f"{prefix} {target}：（空文件：0 字节）"
        return (f"{head} {shape}" if shape else head), facts
    shape_text = f"{shape} · " if shape else ""
    return f"{prefix} {target}：{shape_text}{lines} 行 · {len(text)} 字", facts


def _text_view(target: Path, text: str, meta: TextMeta, kind: str) -> StructureView:
    prefix = {"code": "代码文件", "log": "日志文件"}.get(kind, "文本文件")
    body, facts = _view_text_for(prefix, target, text, meta)
    return StructureView(kind=kind, text=body, facts=facts)


def _yaml_view(target: Path, text: str, meta: TextMeta, kind: str) -> StructureView:
    """YAML **没有**解析器（零新增依赖）：按纯文本处理，并明说没有解析。"""
    body, facts = _view_text_for("YAML 文件", target, text, meta)
    facts.update({"parsed": False, "reason": "no_parser", "keys": None})
    note = ("本机没有 YAML 解析器（零新增依赖），按**纯文本**处理："
            "不解析键值、不判断类型，也不假装解析成功；要看内容请用文本视图分页读")
    return StructureView(kind="yaml", text=f"{body}\n{note}", facts=facts)


def _markdown_view(target: Path, text: str, meta: TextMeta, kind: str) -> StructureView:
    body, facts = _view_text_for("Markdown 文件", target, text, meta)
    headings = [line.strip() for line in text.splitlines() if line.lstrip().startswith("#")]
    facts["headings"] = len(headings)
    lines = [f"标题 {index + 1}：{item[:80]}" for index, item in enumerate(headings[:10])]
    detail = "\n".join([body, *lines]) if lines else body
    return StructureView(kind="markdown", text=detail, facts=facts)


def _csv_view(target: Path, text: str, meta: TextMeta, kind: str) -> StructureView:
    delimiter = "\t" if kind == "tsv" else ","
    rows: list = []
    total = 0
    width = 0
    truncated = False
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    try:
        for row in reader:
            total += 1
            width = max(width, len(row))
            if total <= STRUCTURED_PREVIEW_ROWS + 1:
                rows.append(row)
            if total > STRUCTURED_MAX_ROWS:
                truncated = True
                break
    except csv.Error as exc:
        raise StructuredError(
            f"{kind.upper()} 解析失败（{exc}）：文件可能不是这种分隔格式，"
            "按文本视图读更稳妥", code="data_csv_bad") from exc
    header = rows[0] if rows else []
    data_rows = max(0, total - 1) if rows else 0
    shape = meta_summary(meta)
    lines = [
        f"{kind.upper()} 结构（{target}）" + (f"：{shape}" if shape else "") + "：",
        f"列数 {width}：" + (", ".join(header) if header else "（空表）"),
        f"数据行 {data_rows}（首行是表头；分隔符 {delimiter!r}）",
    ]
    if len(rows) > 1:
        lines.append(f"前 {min(len(rows) - 1, STRUCTURED_PREVIEW_ROWS)} 行：")
        for index, row in enumerate(rows[1:STRUCTURED_PREVIEW_ROWS + 1], start=1):
            lines.append(f"  {index}: " + delimiter.join(row)[:200])
    if truncated:
        lines.append(f"…（只解析到前 {STRUCTURED_MAX_ROWS} 行，后面的没有统计）")
    facts = {
        "columns": width,
        "header": list(header),
        "rows": data_rows,
        "delimiter": delimiter,
        "truncated": truncated,
        "encoding": meta.encoding,
    }
    return StructureView(kind=kind, text="\n".join(lines), facts=facts)


def _type_name(value) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    if value is None:
        return "null"
    return type(value).__name__


def _json_view(target: Path, text: str, meta: TextMeta, kind: str) -> StructureView:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StructuredError(
            f"JSON 解析失败：第 {exc.lineno} 行第 {exc.colno} 列（{exc.msg}）",
            code="data_json_bad") from exc
    root_type = _type_name(payload)
    keys = sorted(payload) if isinstance(payload, dict) else []
    items = len(payload) if isinstance(payload, (dict, list)) else 1
    lines = [
        f"JSON 结构（{target}）：根类型 {root_type}（{items} 项）",
        "键：" + (" · ".join(
            f"{key}({_type_name(payload[key])})"
            for key in keys[:STRUCTURED_MAX_KEYS]) or "（没有键）"),
    ]
    if len(keys) > STRUCTURED_MAX_KEYS:
        lines.append(f"…（还有 {len(keys) - STRUCTURED_MAX_KEYS} 个键没有列出）")
    facts = {"root_type": root_type, "keys": keys, "items": items,
             "encoding": meta.encoding}
    return StructureView(kind="json", text="\n".join(lines), facts=facts)


def _jsonl_view(target: Path, text: str, meta: TextMeta, kind: str) -> StructureView:
    lines = [line for line in text.splitlines() if line.strip()]
    valid = 0
    bad: list = []
    keys: list = []
    for number, line in enumerate(lines, start=1):
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            if len(bad) < STRUCTURED_MAX_BAD_LINES:
                bad.append(number)
            continue
        valid += 1
        if not keys and isinstance(item, dict):
            keys = sorted(item)[:STRUCTURED_MAX_KEYS]
    body = [
        f"JSONL 结构（{target}）：{len(lines)} 行，其中 {valid} 行是合法 JSON",
    ]
    if bad:
        body.append("不合法的行号：" + "、".join(str(item) for item in bad)
                    + ("…" if len(bad) >= STRUCTURED_MAX_BAD_LINES else ""))
    if keys:
        body.append("键（第一行对象）：" + ", ".join(keys))
    facts = {"lines": len(lines), "valid": valid, "bad_lines": bad, "keys": keys,
             "encoding": meta.encoding}
    return StructureView(kind="jsonl", text="\n".join(body), facts=facts)


_DOCTYPE_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _xml_view(target: Path, text: str, meta: TextMeta, kind: str) -> StructureView:
    # 先拦 DOCTYPE / 内部实体：XXE 与实体膨胀都是"读一个文件就把内存吃光"的来源。
    if _DOCTYPE_RE.search(text):
        raise StructuredError(
            "这份 XML 带 DOCTYPE 或实体声明：为了防实体膨胀与外部实体引用，"
            "没有解析（这类文件本身也不安全）", code="data_xml_doctype")
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as exc:
        raise StructuredError(f"XML 解析失败：{exc}", code="data_xml_bad") from exc
    # 一次遍历同时数元素与最大深度：`root.iter()` + 逐节点回溯父链是 O(n²)，在 2M 字的
    # XML 上会跑到分钟级（实测过一次），这里必须是 O(n)。
    elements = 0
    depth = 0
    stack = [(root, 1)]
    while stack:
        node, level = stack.pop()
        elements += 1
        if level > depth:
            depth = level
        for child in node:
            stack.append((child, level + 1))
    children = [str(node.tag).rpartition("}")[2] for node in list(root)[:10]]
    body = [
        f"XML 结构（{target}）：根元素 {str(root.tag).rpartition('}')[2]} · "
        f"{elements} 个元素 · 最深 {depth} 层",
        "一级子元素：" + (", ".join(children) or "（没有子元素）"),
    ]
    facts = {"root": str(root.tag).rpartition("}")[2], "depth": depth,
             "elements": elements, "children": children, "encoding": meta.encoding}
    return StructureView(kind="xml", text="\n".join(body), facts=facts)


def _ini_view(target: Path, text: str, meta: TextMeta, kind: str) -> StructureView:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # 保留键的原始大小写（配置文件里的键常区分大小写）
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        raise StructuredError(
            f"INI 解析失败（{type(exc).__name__}）：文件可能不是 INI 格式，"
            "按文本视图读更稳妥", code="data_ini_bad") from exc
    sections = sorted(parser.sections())
    keys = {name: sorted(parser.options(name)) for name in sections}
    body = [f"INI 结构（{target}）：{len(sections)} 个节"]
    for name in sections[:STRUCTURED_MAX_KEYS]:
        body.append(f"[{name}] " + (", ".join(keys[name]) or "（没有键）"))
    if len(sections) > STRUCTURED_MAX_KEYS:
        body.append(f"…（还有 {len(sections) - STRUCTURED_MAX_KEYS} 个节没有列出）")
    facts = {"sections": sections, "keys": keys, "encoding": meta.encoding}
    return StructureView(kind="ini", text="\n".join(body), facts=facts)


_BUILDERS = {
    "csv": _csv_view,
    "tsv": _csv_view,
    "json": _json_view,
    "jsonl": _jsonl_view,
    "xml": _xml_view,
    "ini": _ini_view,
    "yaml": _yaml_view,
    "markdown": _markdown_view,
    "code": _text_view,
    "log": _text_view,
    "text": _text_view,
}


# ---------------------------------------------------------------- 渲染（工具结果）

def render_text_body(label: str, page: TextPage, *, paged: bool = False,
                     truncated_mark: str = "…（已截断）") -> str:
    """把一页正文渲染成工具结果正文。

    两种形态：
    - ``paged=False``（没要分页、文件也不大）：保持历史口径——`` 的内容：`` + 正文，
      超长时只加一句 ``已截断``（老会话/老测试逐字兼容）；
    - ``paged=True``（要了 offset/limit，或文件大到必须流式）：给
      offset/limit/total/next_offset/has_more/streaming 元数据与下一页提示。

    `` 的内容：`` 这个标记位置不变：K1 的 ``work_record._read_content`` 靠它取正文。
    """
    prefix = f"文件 {label} 的内容："
    shape = meta_summary(page.meta)
    if not paged:
        body = f"{prefix}\n{page.text}"
        if page.has_more or (page.total is not None and page.total > len(page.text)):
            body += f"\n{truncated_mark}"
        if shape and page.meta.encoding not in ("", "utf-8"):
            body += f"\n（{shape}）"
        return body
    end = page.offset + len(page.text)
    total_text = (f"total={page.total}" if page.total is not None
                  else "total=unknown（文件较大，流式读取没有数完）")
    meta = (f"（分页：offset={page.offset}，limit={page.limit}，{total_text}，"
            f"next_offset={end}，has_more={'true' if page.has_more else 'false'}，"
            f"streaming={'true' if page.streaming else 'false'}"
            + (f"，{shape}" if shape else "") + "）")
    if page.has_more:
        tail = f"（本页结束；下一页请用 offset={end}）"
    elif not page.text:
        tail = "（offset 已到或超过正文末尾，本次没有新内容；已到正文末尾）"
    else:
        tail = "（已到正文末尾）"
    return f"{prefix}\n{page.text}\n{meta}\n{tail}"


def _label(path, roots) -> str:
    """路径标签：绝对路径不进结果（会落进会话与工作记录），用根标签 + 相对路径。"""
    from .fs_discovery import _label as discovery_label

    return discovery_label(path, roots)


def _int_arg(payload: dict, key: str, *, default=None):
    value = _paging_int_arg(payload, key)
    return default if value is None else value


def _view_arg(payload: dict) -> str:
    raw = payload.get("view")
    if raw is None:
        return "auto"
    if not isinstance(raw, str):
        raise ToolError("view 只能是 auto / text / structure", code="fs_bad_view")
    text = raw.strip().lower() or "auto"
    if text not in ("auto", "text", "structure"):
        raise ToolError(
            f"view 只能是 auto / text / structure（收到 {raw!r}）", code="fs_bad_view")
    return text


# ---------------------------------------------------------------- 文档视图（分派）

def _document_text(path: Path, payload: dict, roots) -> ToolOutcome:
    label = _label(path, roots)
    offset = _int_arg(payload, "offset", default=0)
    limit = _int_arg(payload, "limit", default=TEXT_PAGE_MAX_CHARS)
    if offset is not None and offset < 0:
        raise ToolError("offset 不能为负数（按字符计，从 0 开始）", code="fs_bad_offset")
    if limit is None or limit <= 0:
        raise ToolError("limit 必须是正整数（按字符计）", code="fs_bad_limit")
    if limit > TEXT_PAGE_MAX_CHARS:
        raise ToolError(
            f"limit 超过单页上限 {TEXT_PAGE_MAX_CHARS} 字符", code="fs_limit_too_large")
    try:
        page = read_text_page(path, offset or 0, limit)
    except StructuredError as exc:
        raise ToolError(str(exc), code=exc.code) from exc
    paged = offset is not None or page.streaming
    body = render_text_body(label, page, paged=paged)
    detail = (f"读取 {len(page.text)} 字" if not page.streaming
              else f"流式读取 {len(page.text)} 字")
    return ToolOutcome(body, True, (f"📁 正在读取：{path.name}",), detail=detail)


def _document_structure(path: Path, payload: dict, roots) -> ToolOutcome:
    kind = str(payload.get("kind") or "").strip().lower() or None
    if kind is None and kind_of(path) in ("text",) and not str(payload.get("kind") or ""):
        # 纯文本没有"结构化"这回事：如实拒绝，别编一份假结构。
        raise ToolError(
            "这个文件没有结构化视图（只有 CSV/TSV/JSON/JSONL/XML/INI/YAML/Markdown/"
            "代码/日志有）：请用默认的文本视图读，或用 fs_grep 找内容",
            code="fs_bad_view")
    try:
        view = structure_view(path, kind, label=_label(path, roots))
    except StructuredError as exc:
        raise ToolError(str(exc), code=exc.code) from exc
    detail = f"{view.kind} 结构"
    return ToolOutcome(f"文件 {_label(path, roots)} 的结构：\n{view.text}", True,
                       (f"🔍 正在分析：{path.name}",), detail=detail)


def _document_office(path: Path, payload: dict, roots) -> ToolOutcome:
    from . import ooxml_edit as ox

    kind = ox.suffix_kind(path)
    label = _label(path, roots)
    data = _read_document_bytes(path, ox.OOXML_MAX_BYTES)
    try:
        if kind == "xlsx":
            sheets = ox.list_sheets(data)
            wanted = str(payload.get("sheet") or "").strip()
            cell_range = payload.get("range")
            if not wanted and cell_range is None:
                lines = [f"表格 {label}：{len(sheets)} 个工作表"]
                for sheet in sheets:
                    suffix = "（隐藏）" if sheet["hidden"] else ""
                    lines.append(f"- {sheet['name']}{suffix}")
                lines.append("用 sheet= 指定工作表、range= 指定范围（如 A1:D20）再读内容")
                return ToolOutcome("\n".join(lines), True,
                                   (f"📊 正在查看：{path.name}",),
                                   detail=f"{len(sheets)} 个工作表")
            view = ox.read_sheet(data, sheet=wanted or None, cell_range=cell_range,
                                 max_cells=DOC_MAX_SHEET_CELLS)
            lines = [f"表格 {label} · 工作表「{view.name}」"
                     f"（{len(view.cells)} 个单元格，含 {view.formula_count} 个公式）"]
            used = 0
            for position, cell in enumerate(view.cells):
                if position % 256 == 0:
                    tx.checkpoint('读取表格单元格时')
                line = f"{cell.ref} = {cell.text}" + ("" if cell.kind in ("text", "empty")
                                                      else f"（{_kind_label(cell.kind)}）")
                if used + len(line) > DOC_MAX_TEXT_CHARS:
                    lines.append(f"…（内容到 {DOC_MAX_TEXT_CHARS} 字上限，后面的没有列出）")
                    break
                lines.append(line)
                used += len(line) + 1
            if view.truncated:
                lines.append(f"…（只列出前 {DOC_MAX_SHEET_CELLS} 个单元格，请用 range 缩小）")
            return ToolOutcome("\n".join(lines), True,
                               (f"📊 正在读取：{path.name}",),
                               detail=f"{len(view.cells)} 个单元格")
        # 清单可以有界，**总数必须是真的**：一份 300 页的稿子不许被说成 200 页。
        total_slides = ox.slide_count(data)
        slides = ox.list_slides(data)
        slide = _int_arg(payload, "slide")
        if slide is None:
            lines = [f"幻灯片 {label}：共 {total_slides} 页"]
            # 每页首行来自**一次**包解析（逐页 read_slide 会把整包重解析 N 遍）
            headlines = ox.slide_headlines(data)
            broken = []
            for record in headlines:
                tx.checkpoint('读取幻灯片清单时')
                marker = f"- 第 {record['index']} 页："
                if record["error"] == "pptx_no_slide_part":
                    lines.append(f"{marker}（这一页的部件在包里找不到：{record['part']}）")
                    broken.append(record["index"])
                elif record["error"]:
                    lines.append(f"{marker}（这一页读不出来：{record['error']}）")
                    broken.append(record["index"])
                else:
                    lines.append(f"{marker}{record['first'] or '（没有文字）'}")
            if headlines and len(broken) == len(headlines):
                # 一页都读不出来就不是"没有文字"，是这份文件读不出来
                raise ToolError(
                    f"这份演示文稿的 {len(headlines)} 页都读不出来（部件缺失或 XML 损坏），"
                    "文件可能已损坏", code="pptx_corrupt_xml")
            if broken:
                pages = "、".join(str(index) for index in broken)
                lines.append(
                    f"（其中 {len(broken)} 页读不出来：第 {pages} 页。"
                    "清单照实标注：「读不出来」不等于「没有文字」）")
            if total_slides > len(slides):
                lines.append(
                    f"（这里只列出前 {len(slides)} 页；用 slide= 直接读第 "
                    f"{len(slides) + 1}–{total_slides} 页）")
            lines.append("用 slide= 指定页码再读完整正文与备注")
            return ToolOutcome("\n".join(lines), True,
                               (f"📊 正在查看：{path.name}",),
                               detail=f"共 {total_slides} 页 · 列出 {len(slides)} 页"
                                      + (f" · {len(broken)} 页读不出来" if broken else ""))
        view = ox.read_slide(data, slide)
        body = [f"幻灯片 {label} 第 {slide} 页（共 {total_slides} 页）：",
                view.text or "（这一页没有文字）"]
        if view.notes:
            body.append(f"备注：{view.notes}")
        text = "\n".join(body)
        if len(text) > DOC_MAX_TEXT_CHARS:
            text = text[:DOC_MAX_TEXT_CHARS] + "\n…（已截断）"
        return ToolOutcome(text, True, (f"📊 正在读取：{path.name}",),
                           detail=f"第 {slide} 页")
    except ox.OoxmlError as exc:
        raise ToolError(str(exc), code=exc.code) from exc


def _kind_label(kind: str) -> str:
    return {"number": "数字", "bool": "布尔", "formula": "公式", "error": "错误值",
            "empty": "空"}.get(kind, kind)


def _document_pdf(path: Path, payload: dict, roots) -> ToolOutcome:
    from . import pdf_document as pdf

    label = _label(path, roots)
    page_start = _int_arg(payload, "page_start", default=1) or 1
    page_end = _int_arg(payload, "page_end")
    limit = _int_arg(payload, "limit", default=pdf.PDF_READ_MAX_CHARS)
    try:
        view = pdf.read_pdf(path, page_start=page_start, page_end=page_end,
                            max_chars=min(limit or pdf.PDF_READ_MAX_CHARS,
                                          pdf.PDF_READ_MAX_CHARS))
    except pdf.PdfError as exc:
        raise ToolError(str(exc), code=exc.code) from exc
    lines = [f"PDF {label}：{view.total_pages} 页"
             f"（本次读第 {view.pages[0].index}–{view.pages[-1].index} 页）"]
    for page in view.pages:
        lines.append(f"--- 第 {page.index} 页 ---")
        lines.append(page.text)
    if view.more_pages:
        lines.append(f"（后面还有页：用 page_start/page_end 继续读，一次最多 "
                     f"{pdf.PDF_READ_MAX_PAGES} 页）")
    else:
        lines.append(f"（要看别的页就用 page_start/page_end 指定页码范围，"
                     f"一次最多 {pdf.PDF_READ_MAX_PAGES} 页）")
    if view.truncated:
        lines.append("（文字到输出上限，已截断）")
    return ToolOutcome("\n".join(lines), True, (f"📄 正在读取：{path.name}",),
                       detail=f"{view.total_pages} 页 · 本次 {len(view.pages)} 页")


def _document_docx(path: Path, payload: dict, roots) -> ToolOutcome:
    """Word 正文的分页读取。

    与 ``agent_tools._fs_read_docx`` 同一套口径（同一份提取上限、同一套
    ``extraction_capped`` 语义）：**提取上限不是正文末尾**——撞上上限的那一页必须
    ``has_more=true``、``next_offset=none``，否则模型会以为"Word 就这么长"。
    """
    from .attachments import AttachmentContentError, extract_docx_text

    label = _label(path, roots)
    offset = _int_arg(payload, "offset", default=0)
    limit = _int_arg(payload, "limit", default=TEXT_PAGE_MAX_CHARS)
    if offset is None or offset < 0:
        raise ToolError("offset 不能为负数（按字符计，从 0 开始）", code="fs_bad_offset")
    if limit is None or limit <= 0:
        raise ToolError("limit 必须是正整数（按字符计）", code="fs_bad_limit")
    if limit > TEXT_PAGE_MAX_CHARS:
        raise ToolError(f"limit 超过单页上限 {TEXT_PAGE_MAX_CHARS} 字符",
                        code="fs_limit_too_large")
    try:
        text, extraction_capped = extract_docx_text(path, FS_READ_PAGE_TOTAL_CHARS)
    except AttachmentContentError as exc:
        raise ToolError(f"读不了这个 Word 文件：{exc}", code="fs_docx_unreadable") from exc
    total = len(text)
    actual = min(offset, total)
    end = min(total, actual + limit)
    capped_tail = bool(extraction_capped) and end >= total
    has_more = end < total or capped_tail
    page = text[actual:end]
    total_text = (f"total={total}（提取上限，正文还有更多未提取）"
                  if extraction_capped else f"total={total}")
    next_text = "none" if capped_tail else str(end)
    meta = (f"（分页：offset={actual}，limit={limit}，{total_text}，"
            f"next_offset={next_text}，has_more={'true' if has_more else 'false'}"
            f"{'，extract_capped=true' if extraction_capped else ''}）")
    if capped_tail:
        tail = (f"（已到本次提取上限 {total} 字符：正文还有更多没有提取；"
                "提取上限不会因为重读而变大，用同一个 offset 再读一次也拿不到新内容）")
    elif actual >= total:
        tail = "（offset 已到或超过正文末尾，本次没有新内容；已到正文末尾）"
    elif has_more:
        tail = f"（本页结束；下一页请用 offset={end}）"
    else:
        tail = "（已到正文末尾）"
    body = [f"Word 文件 {label} 的正文（只取文字，图片和格式不在里面）：", page, meta, tail]
    return ToolOutcome("\n".join(body), True, (f"📁 正在读取：{path.name}",),
                       detail="Word 正文")


def _read_document_bytes(path: Path, limit: int) -> bytes:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ToolError(f"读取失败（{type(exc).__name__}）", code="fs_not_found") from exc
    if size > limit:
        raise ToolError(
            f"文件超过 {limit // (1024 * 1024)}MB 上限，没有读取", code="fs_too_large")
    try:
        with open(path, "rb") as handle:
            return handle.read(limit + 1)
    except OSError as exc:
        raise ToolError(f"读取失败（{type(exc).__name__}）", code="fs_not_found") from exc


# ---------------------------------------------------------------- 附件取材（B3）
#
# 附件链（`pet/chat/attachments.py`）在**发送时**要一份文档的纯文字。它不该认识
# zip 部件、PDF 页、共享字符串这些事，也不该自己再写一遍解析：这里给一个**薄**入口，
# 解析全部交给 `ooxml_edit` / `pdf_document` 里已有的实现，本段只做三件事——
# 有界、拼接、把失败翻译成用户能看懂的原因码（`doc_*`）。
#
# 为什么原因码要分开：加密、扫描件无文字层、文件损坏、格式不支持是四种完全不同的事，
# 笼统说一句"读取失败"会让用户去修错的东西（加密的 PDF 他要的是密码，不是重装）。

#: 附件取材能读的后缀（与 `pet.chat.attachments.DOCUMENT_EXTENSIONS` 相等，由测试钉住）。
DOCUMENT_ATTACH_SUFFIXES = frozenset({".xlsx", ".xlsm", ".pptx", ".pptm", ".pdf"})

_DOC_ENCRYPTED = ("doc_encrypted",
                  "这份文件是加密的，需要打开密码；先在对应的程序里另存为不加密的文件再给我")
_DOC_NO_TEXT = ("doc_no_text",
                "这份文件里没有可提取的文字（可能是扫描件，文字在图片里）；"
                "要读内容得先做 OCR")
_DOC_EMPTY = ("doc_empty", "文件里没有可读取的正文（空表 / 空页，或者内容不在我能读的部分）")
_DOC_CORRUPT = ("doc_corrupt", "读不出来：文件已损坏，或者不是有效的这种格式")


def _doc_error(reason: tuple) -> StructuredError:
    message, code = reason[1], reason[0]
    return StructuredError(message, code=code)


def _attachment_bytes(path: Path, limit: int) -> bytes:
    """读整份字节（有界）；读不了/太大都翻译成 `doc_*` 原因码。"""
    try:
        return _read_document_bytes(path, limit)
    except ToolError as exc:
        if exc.code == "fs_too_large":
            raise StructuredError(str(exc), code="doc_too_large") from exc
        raise StructuredError(str(exc), code="doc_missing") from exc


def _office_error(exc) -> StructuredError:
    """`OoxmlError` → `doc_*`：加密要单独说（用户要的是密码，不是"文件坏了"）。"""
    if str(exc.code).endswith("_encrypted"):
        return _doc_error(_DOC_ENCRYPTED)
    if str(exc.code).endswith("_no_slide"):
        return StructuredError(str(exc), code="doc_empty")
    return StructuredError(str(exc), code="doc_corrupt")


def _pdf_error(exc) -> StructuredError:
    """`PdfError` → `doc_*`（四种原因必须是四句话，尤其加密 ≠ 损坏）。"""
    code = str(getattr(exc, "code", "") or "")
    if code == "pdf_encrypted":
        return _doc_error(_DOC_ENCRYPTED)
    if code == "pdf_no_text":
        return _doc_error(_DOC_NO_TEXT)
    if code == "pdf_qt_unavailable":
        return StructuredError(str(exc), code="doc_qt_unavailable")
    if code == "pdf_too_large":
        return StructuredError(str(exc), code="doc_too_large")
    if code in ("pdf_not_found", "pdf_bad_page_range"):
        return StructuredError(str(exc), code="doc_missing")
    return _doc_error(_DOC_CORRUPT)


def document_text(path, *, max_chars: int = DOC_MAX_TEXT_CHARS) -> DocumentText:
    """一份**文档附件**的正文取材（表格 / 幻灯片 / PDF）。**只读、无副作用**。

    与 `fs_document` 的分工：那边是"工具读一页、模型可以接着要下一页"；这里是
    "发送一条消息时把这份文件带进上下文"，**一次性**取完（受
    :data:`DOC_ATTACH_MAX_SHEETS` / :data:`DOC_ATTACH_MAX_SLIDES` /
    :data:`DOC_ATTACH_MAX_PDF_PAGES` 与 ``max_chars`` 三重上界），撞上任何一条都在
    `truncated` 与 `note` 里说清楚。解析器一行都没重写。
    """
    target = Path(str(path))
    suffix = target.suffix.lower()
    # 预算为 0 也得给出一句话：调用方（托盘）会按"预算用尽"降级，而不是拿到空串。
    budget = max(0, int(max_chars))
    if suffix in (".xlsx", ".xlsm"):
        return _attach_xlsx(target, budget)
    if suffix in (".pptx", ".pptm"):
        return _attach_pptx(target, budget)
    if suffix == ".pdf":
        return _attach_pdf(target, budget)
    raise StructuredError(
        f"暂不支持 {suffix or target.name} 的正文取材", code="doc_unsupported")


def _place(blocks: list, block: str, used: int, budget: int) -> tuple[int, bool]:
    """把一个块按剩余预算放进 ``blocks`` → ``(新的已用字符数, 是否没放下)``。

    "没放下" ≠ "丢掉"：还有余量就把块切到余量为止**留下半份**，让调用方在 ``note``
    里说明截断；余量已经为 0 才是真的一个字都放不下。
    """
    room = budget - used
    if room <= 0:
        return used, True
    if len(block) <= room:
        blocks.append(block)
        return used + len(block) + 1, False
    blocks.append(block[:room])
    return budget, True


def _attach_xlsx(path: Path, budget: int) -> DocumentText:
    from . import ooxml_edit as ox

    data = _attachment_bytes(path, ox.OOXML_MAX_BYTES)
    try:
        sheets = ox.list_sheets(data)
        if not sheets:
            raise _doc_error(_DOC_EMPTY)
        lines: list = []
        used = 0
        truncated = False
        parsed = 0
        cells_seen = 0
        too_large = 0
        for sheet in sheets[:DOC_ATTACH_MAX_SHEETS]:
            tx.checkpoint('读取表格附件时')
            parsed += 1
            try:
                view = ox.read_sheet(data, sheet=sheet["name"],
                                     max_cells=DOC_MAX_SHEET_CELLS,
                                     max_part_bytes=DOC_ATTACH_SHEET_MAX_BYTES)
            except ox.OoxmlError as exc:
                if str(exc.code) != "xlsx_sheet_parse_too_large":
                    raise
                # 单张表超成本闸：**照实说**并继续下一张，不让一份大表把整条附件判死。
                too_large += 1
                truncated = True
                lines.append(f"工作表「{sheet['name']}」：{exc}，这次没有展开内容")
                continue
            cells_seen += len(view.cells)
            head = (f"工作表「{view.name}」"
                    + ("（隐藏）" if view.hidden else "")
                    + f"：{len(view.cells)} 个单元格，{view.rows} 行 × {view.cols} 列")
            if len(view.cells) >= DOC_MAX_SHEET_CELLS:
                head += f"（只列了前 {DOC_MAX_SHEET_CELLS} 个单元格）"
                truncated = True
            used, filled = _place(lines, head, used, budget)
            if filled:
                truncated = True
                break
            for cell in view.cells:
                used, filled = _place(lines, f"{cell.ref} = {cell.text}", used, budget)
                if filled:
                    truncated = True
                    break
            if truncated:
                break
        if not cells_seen and not too_large:
            raise _doc_error(_DOC_EMPTY)
        if parsed < len(sheets):
            truncated = True
            lines.append(f"（这个表格有 {len(sheets)} 张工作表，只带了前 {parsed} 张）")
        if too_large:
            lines.append(f"（其中 {too_large} 张表太大，没有展开内容）")
        return DocumentText(
            kind="xlsx", text="\n".join(lines), truncated=truncated,
            units=parsed, total_units=len(sheets),
            note=f"共 {len(sheets)} 张工作表，这次带上了 {parsed} 张")
    except StructuredError:
        raise
    except ox.OoxmlError as exc:
        raise _office_error(exc) from exc
    except (OSError, EOFError, RuntimeError, NotImplementedError, ValueError, KeyError,
            zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise _doc_error(_DOC_CORRUPT) from exc


def _attach_pptx(path: Path, budget: int) -> DocumentText:
    from . import ooxml_edit as ox

    data = _attachment_bytes(path, ox.OOXML_MAX_BYTES)
    try:
        pages, total, truncated = ox.slides_text(
            data, limit=DOC_ATTACH_MAX_SLIDES, max_chars=max(budget, 1))
        if not any(page["text"] or page["notes"] for page in pages):
            # 一页正文与备注都没有：这是"没有可读文字"，不是"读到了空内容"。
            raise _doc_error(_DOC_EMPTY)
        lines: list = []
        used = 0
        for page in pages:
            block = f"第 {page['index']} 页\n{page['text'] or '（这一页没有文字）'}"
            if page["notes"]:
                block += f"\n备注：{page['notes']}"
            used, filled = _place(lines, block, used, budget)
            if filled:
                truncated = True
                break
        carried = len(lines)
        note = f"共 {total} 页"
        if carried < total:
            note += f"，这次带上了前 {carried} 页"
        return DocumentText(
            kind="pptx", text="\n\n".join(lines), truncated=truncated or carried < total,
            units=carried, total_units=total, note=note)
    except StructuredError:
        raise
    except ox.OoxmlError as exc:
        raise _office_error(exc) from exc
    except (OSError, EOFError, RuntimeError, NotImplementedError, ValueError, KeyError,
            zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise _doc_error(_DOC_CORRUPT) from exc


def _attach_pdf(path: Path, budget: int) -> DocumentText:
    from . import pdf_document as pdf

    chars = max(1, min(budget, pdf.PDF_READ_MAX_CHARS))
    try:
        view = pdf.read_pdf(
            path, max_pages=DOC_ATTACH_MAX_PDF_PAGES,
            default_pages=DOC_ATTACH_MAX_PDF_PAGES, max_chars=chars)
    except pdf.PdfError as exc:
        raise _pdf_error(exc) from exc
    lines: list = []
    used = 0
    cut = False
    for page in view.pages:
        used, filled = _place(lines, f"第 {page.index} 页\n{page.text}", used, budget)
        if filled:
            cut = True
            break
    carried = len(lines)
    truncated = bool(cut or view.truncated or view.more_pages or carried < len(view.pages))
    note = f"共 {view.total_pages} 页"
    if carried < view.total_pages:
        note += f"，这次带上了前 {carried} 页"
    return DocumentText(
        kind="pdf", text="\n\n".join(lines), truncated=truncated,
        units=carried, total_units=view.total_pages, note=note)


def _fs_document(args: dict, roots, alias_roots=None) -> ToolOutcome:
    payload = args if isinstance(args, dict) else {}
    target = resolve_in_roots(payload.get("path"), roots, alias_roots=alias_roots)
    try:
        if not target.exists():
            raise ToolError("文件不存在", code="fs_not_found")
        if target.is_dir():
            raise ToolError("这是一个目录，请用 fs_list 查看", code="fs_not_directory")
    except ToolError:
        raise
    except OSError as exc:
        raise ToolError(f"访问失败（{type(exc).__name__}）") from exc
    view = _view_arg(payload)
    suffix = target.suffix.lower()
    from . import pdf_document as pdf

    if pdf.is_pdf_path(target):
        return _document_pdf(target, payload, roots)
    if suffix in (".xlsx", ".xlsm"):
        return _document_office(target, payload, roots)
    if suffix in (".pptx", ".pptm"):
        return _document_office(target, payload, roots)
    if suffix in (".docx",):
        return _document_docx(target, payload, roots)
    if view == "structure":
        return _document_structure(target, payload, roots)
    return _document_text(target, payload, roots)


def document_tools(roots, *, alias_roots=None) -> list:
    """→ `fs_document`（只读：文本/结构化/表格/幻灯片/PDF/Word 的统一入口）。"""
    roots = tuple(roots or ())
    if not roots:
        return []
    roots_text = "、".join(str(root) for root in roots)
    return [
        ToolSpec(
            "fs_document",
            "读取一份文档的内容（只读，比 fs_read 多认表格/幻灯片/PDF 与结构化视图）。"
            "允许访问的根目录：" + roots_text + "。路径规则同 fs_read。按后缀自动分派："
            "① 文本/代码/日志：正文 + 编码（UTF-8/BOM/UTF-16/GB18030）+ 换行；"
            f"大文件自动流式分页（offset/limit 按字符，上限 {TEXT_PAGE_MAX_CHARS}）；"
            "② CSV/TSV/JSON/JSONL/XML/INI 给结构视图（列数/键/根元素/节）：view=structure；"
            "YAML 本机没有解析器，会按纯文本处理并明说，不伪造结构；"
            "③ Excel（.xlsx/.xlsm）：不带 sheet 先列工作表，带上 sheet 读单元格"
            "（range 可选，如 A1:D20），公式按公式本身给出；"
            "④ PowerPoint（.pptx）：不带 slide 先列每页首页文字，带上 slide 读正文与备注；"
            "⑤ PDF：页数 + 逐页文字（page_start/page_end 分页）——没有文字层会明确说；"
            "⑥ Word（.docx）：正文文字。二进制与错编码明确失败，不做替换解码。",
            {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': '要读取的文件路径'},
                    'view': {'type': 'string',
                             'description': '可选，auto（默认）/ text / structure'},
                    'sheet': {'type': 'string', 'description': '可选，Excel 工作表名'},
                    'range': {'type': 'string',
                              'description': '可选，Excel 单元格范围，如 A1:D20'},
                    'slide': {'type': 'integer', 'description': '可选，PPT 页码（1 起）'},
                    'page_start': {'type': 'integer', 'description': '可选，PDF 起始页（1 起）'},
                    'page_end': {'type': 'integer', 'description': '可选，PDF 结束页'},
                    'offset': {'type': 'integer',
                               'description': '可选，文本按字符计的起始位置（0 开始）'},
                    'limit': {'type': 'integer',
                              'description': f'可选，文本本页最多字符数（1–{TEXT_PAGE_MAX_CHARS}）'},
                },
                'required': ['path'],
            },
            lambda args: _fs_document(args, roots, alias_roots),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_DOCUMENT_TIMEOUT_S,
            idempotent=True,
            read_only=True, concurrent_safe=True, result_budget=RESULT_BUDGET_FS_DOCUMENT,
        ),
    ]


__all__ = [
    "DOC_ATTACH_MAX_PDF_PAGES",
    "DOC_ATTACH_MAX_SHEETS",
    "DOC_ATTACH_MAX_SLIDES",
    "DOCUMENT_ATTACH_SUFFIXES",
    "DocumentText",
    "STRUCTURED_KINDS",
    "STREAM_CHUNK_CHARS",
    "STRUCTURED_MAX_CHARS",
    "StructureView",
    "StructuredError",
    "TEXT_PAGE_MAX_CHARS",
    "TEXT_SUFFIXES",
    "TextMeta",
    "TextPage",
    "decode_bytes",
    "document_text",
    "document_tools",
    "encode_text",
    "kind_of",
    "meta_summary",
    "read_text_page",
    "render_text_body",
    "structure_view",
]
