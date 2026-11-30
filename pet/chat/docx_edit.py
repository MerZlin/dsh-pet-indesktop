# -*- coding: utf-8 -*-
"""Word (.docx) 正文的定点改写：纯标准库，本模块自身不 import Qt。

跑在聊天 worker 线程里，所以这里**只依赖标准库**（``zipfile`` / ``xml.parsers.expat``
/ ``xml.sax.saxutils``），连同包的 ``pet/chat/attachments.py`` 都不 import：那个模块
归属的是「附件链」（剪贴板图片、附件预算、提取缓存），写面拿它当依赖等于把两套语义绑
在一起。（Qt 本身在 ``import pet.chat`` 时就被 ``service.py`` 拉进来了，与本模块无关；
本次不受影响，也不假装它能改变这件事。）
两边共用的口径（``.docx`` 后缀、20MB 文件上限、4MB 正文 XML 上限）由
``tests/test_agent_docx.py`` 钉住相等，不在运行时互相 import。

三条边界（改之前先读完）：

1. **只改 ``<w:t>`` 的文字字节，其它字节一个都不动**。定位用 ``expat`` 的
   ``CurrentByteIndex``（实测：StartElement 指向 ``<``、CharacterData 指向该段
   原文起点、EndElement 指向 ``</w:t>`` 起点），拿到每个 run 文字在 XML 里的
   字节区间后在**原始字节**上做 splice。因此命名空间声明、``mc:Ignorable``、
   注释、属性顺序、``<w:pPr>``/``<w:rPr>``/表格/图片/rels 全部原样保留——
   这是「重新序列化整份 document.xml」做不到的：``ElementTree`` 会把没用到的
   前缀声明丢掉，Word 随后以「内容有问题」拒绝打开引用了 ``mc:Ignorable``
   的文档。
2. **其它 zip 条目逐条复制，不重新编码**：除 ``word/document.xml`` 外每个条目用
   原 ``ZipInfo``（保留 ``date_time``/``external_attr``/``compress_type``）写回，
   内容字节与原件完全相同。
3. **失败必须说人话**：不是有效 ZIP / OLE 加密文档 / 没有正文 / 正文 XML 过大 /
   找不到唯一匹配 / 正文只有一个空 run / 要写的文字带换行——各有独立的 ``code``，
   绝不静默退化成「改了个大概」。
"""

from __future__ import annotations

import difflib
import io
import zipfile
import zlib
from dataclasses import dataclass, field
from xml.parsers import expat
from xml.sax.saxutils import escape

#: 支持的扩展名（与 ``attachments.DOCX_EXTENSIONS`` 相等，由测试钉住）。
DOCX_SUFFIXES = frozenset({".docx"})
#: 单个 .docx 上限与解压后正文 XML 上限（与 ``attachments`` 同值，由测试钉住）：
#: 既防压缩炸弹，也把 worker 线程里最坏一次解析时间压住。
MAX_DOCX_BYTES = 20 * 1024 * 1024
MAX_DOCX_XML_BYTES = 4 * 1024 * 1024
#: 正文部件名：Word 的正文永远在它里面（styles/numbering/media/rels 都不是正文）。
DOCUMENT_PART = "word/document.xml"
#: OLE 复合文档签名：Word 的**加密**文档实际是 OLE 而不是 ZIP，zipfile 只会报
#: "不是 ZIP"，用户看到的结论就成了「文件损坏」——那是误导，所以先认签名。
OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
#: WordprocessingML 的两个命名空间：Transitional（Word 默认）与 Strict。
WORD_NAMESPACES = (
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
)
_XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"
#: expat 的命名空间分隔符（URI 里不可能出现的字符），用来把 URI 与本地名拆开。
_NS_SEP = "|"
#: run 上"保留首尾空格"的开关；缺省时 Word 会吃掉文字两端的空白。
_SPACE_ATTR = "space"
_ZIP_ENCRYPTED_FLAG = 0x1
#: 不能直接写进 ``<w:t>`` 的控制字符：换行/制表在 Word 里是独立节点（``w:br``/
#: ``w:tab``），塞进一个 run 只会渲染成一行，等于默默改错文件。
#: 这条闸只拦 ``new_text``：``old_text`` 里的换行/制表是**合法输入**——正文里真的
#: 有 ``w:br``/``w:tab`` 时，提取出来的文字就带这些字符，模型照着给是对的；那种
#: 命中由 :data:`docx_edit_complex_range` 那条更准确的原因拒绝。
_REFUSED_CHARS = ("\n", "\r", "\t")


class DocxEditError(ValueError):
    """Word 正文改不了时的可预期失败：``code`` 给程序读，消息给用户看。"""

    def __init__(self, message, code: str = "docx_edit_failed"):
        super().__init__(message)
        self.code = str(code or "docx_edit_failed")


@dataclass(frozen=True)
class DocxEdit:
    """一次成功改写的产物与如实交代。

    ``data`` 是**整份新 .docx**（交给调用方原有的原子写 + 备份事务面）；
    ``merged`` 说明该段文字是否被合并进一个 run（此时必须把 :attr:`merge_note`
    原样告诉用户，格式确实变了）。
    """

    data: bytes
    before_text: str
    after_text: str
    prev_text: str = ""
    next_text: str = ""
    merged: bool = False
    merge_note: str = ""


def is_docx_path(path) -> bool:
    """路径是不是 Word 文档（只看后缀，大小写不敏感）。"""
    return str(getattr(path, "suffix", "") or "").lower() in DOCX_SUFFIXES


def is_ole_document(head: bytes) -> bool:
    """前 8 字节是不是 OLE 复合文档签名（= 加密的 Office 文档）。"""
    return bytes(head[: len(OLE_SIGNATURE)]) == OLE_SIGNATURE


@dataclass
class _Run:
    """一个 ``<w:t>``：文字内容 + 它在原始 XML 里的字节区间。"""

    start_tag: int
    text_start: int | None = None
    end_tag: int = 0
    space: str | None = None
    chunks: list = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(self.chunks)

    @property
    def has_bytes(self) -> bool:
        return self.text_start is not None and self.end_tag > self.text_start


#: 段内条目：``("t", _Run)``，或 ``("tab", "\\t")`` / ``("br", "\\n")`` 这类单字符标记。
_Item = tuple


def _split_name(name: str) -> tuple[str, str]:
    namespace, separator, local = name.rpartition(_NS_SEP)
    return (namespace if separator else ""), local


def _scan_document(raw: bytes) -> list[list[_Item]]:
    """把正文 XML 扫成「一段一个列表」，只收 ``<w:t>``/``<w:tab>``/``<w:br>``。

    用 expat 而不是 ``ElementTree``：只有 expat 给出节点在**原始字节**里的偏移，
    改写因此只碰文字那几个字节，其余字节连编码都不变。段落用栈处理——文本框里
    的段落是嵌套的，内层的 run 只能算内层那段。
    """
    parser = expat.ParserCreate(namespace_separator=_NS_SEP)
    paragraphs: list[list[_Item]] = []
    stack: list[list[_Item]] = []
    state: dict = {"run": None}

    def start_element(name, attrs):
        namespace, local = _split_name(name)
        if namespace not in WORD_NAMESPACES:
            return
        if local == "p":
            paragraph: list[_Item] = []
            stack.append(paragraph)
            paragraphs.append(paragraph)
        elif local == "t":
            run = _Run(start_tag=parser.CurrentByteIndex,
                       space=attrs.get(f"{_XML_NAMESPACE}{_NS_SEP}{_SPACE_ATTR}"))
            state["run"] = run
            if stack:
                stack[-1].append(("t", run))
        elif local in ("tab", "br", "cr"):
            if stack:
                stack[-1].append((local, "\t" if local == "tab" else "\n"))

    def end_element(name):
        namespace, local = _split_name(name)
        if namespace not in WORD_NAMESPACES:
            return
        if local == "t":
            run = state["run"]
            if run is not None:
                run.end_tag = parser.CurrentByteIndex
                state["run"] = None
        elif local == "p" and stack:
            stack.pop()

    def character_data(data):
        run = state["run"]
        if run is None:
            return
        if run.text_start is None:
            run.text_start = parser.CurrentByteIndex
        run.chunks.append(data)

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.CharacterDataHandler = character_data
    parser.Parse(raw, True)
    return paragraphs


def _paragraph_text(items: list[_Item]) -> str:
    return "".join(payload.text if kind == "t" else payload for kind, payload in items)


def _paragraph_texts(items_list: list[list[_Item]]) -> list[tuple[str, int]]:
    """``[(段全文, 段首剥掉的空白数)]``——与 ``extract_docx_text`` 的 strip 口径对齐。"""
    out: list[tuple[str, int]] = []
    for items in items_list:
        text = _paragraph_text(items)
        out.append((text, len(text) - len(text.lstrip())))
    return out


def _segments(items: list[_Item]):
    """``(kind, payload, start, end)``：条目在**段内全文坐标**里占的区间。"""
    position = 0
    for kind, payload in items:
        length = len(payload.text) if kind == "t" else len(payload)
        yield kind, payload, position, position + length
        position += length


def _locate(paragraph_texts: list[tuple[str, int]], needle: str) -> list[tuple[int, int]]:
    """全文按**段内**查 ``needle``，返回 ``[(段下标, 段内原始坐标)]``。

    段首空白先剥（``extract_docx_text`` 输出的就是 strip 过的段落），所以模型
    看到的文字与这里能对上的文字是同一份。计数按**重叠**口径（``aa`` 在 ``aaa``
    里算 2 次），与文本路径的 ``_count_occurrences`` 同一条保守口径。
    """
    hits: list[tuple[int, int]] = []
    for index, (text, lead) in enumerate(paragraph_texts):
        body = text[lead:]
        position = 0
        while True:
            found = body.find(needle, position)
            if found < 0:
                break
            hits.append((index, lead + found))
            position = found + 1
    return hits


def _tag_end(raw: bytes, start_tag: int) -> int:
    """``start_tag`` 处那个起始标签的 ``>`` 字节下标（跳过属性值里的引号）。"""
    quote = None
    position = start_tag
    limit = len(raw)
    while position < limit:
        char = raw[position:position + 1]
        if quote is not None:
            if char == quote:
                quote = None
        elif char in (b'"', b"'"):
            quote = char
        elif char == b">":
            return position
        position += 1
    raise DocxEditError("正文 XML 的标签没有闭合（文件损坏）", code="docx_not_zip")


def _needs_space_attribute(text: str) -> bool:
    return bool(text) and (text[0].isspace() or text[-1].isspace())


def _splice(raw: bytes, edits) -> bytes:
    """按字节区间替换；区间按起点排序后依次拼接，重叠即内部错误。"""
    out = bytearray()
    cursor = 0
    for start, end, replacement in sorted(edits, key=lambda item: (item[0], item[1])):
        if start < cursor:
            raise DocxEditError("改写区间重叠（内部错误），没有写入", code="docx_edit_verify_failed")
        out += raw[cursor:start]
        out += replacement
        cursor = end
    out += raw[cursor:]
    return bytes(out)


def _nearest_paragraph(items_list: list[list[_Item]], needle: str) -> tuple[int, str] | None:
    """找不到时给一条线索：与 ``needle`` 最像的那一段（段号 1 起，跳过空段）。"""
    best: tuple[float, int, str] | None = None
    number = 0
    for items in items_list:
        text = _paragraph_text(items).strip()
        if not text:
            continue
        number += 1
        ratio = difflib.SequenceMatcher(None, needle.strip(), text).ratio()
        if best is None or ratio > best[0]:
            best = (ratio, number, text)
    if best is None:
        return None
    return best[1], best[2]


def _run_text_edits(raw: bytes, run: _Run, text: str) -> list[tuple[int, int, bytes]]:
    """一个 run 的文字替换；文字两端有空白时补 ``xml:space="preserve"``。

    Word 在缺省（``xml:space`` 不是 preserve）时会吃掉 ``<w:t>`` 两端的空白，
    所以「把首尾空格写进 run」这件事必须连属性一起补，否则用户看到的和工具说
    改成的不是同一份。原标签带着别的不认识的值时不猜，如实拒绝。
    """
    edits = [(run.text_start, run.end_tag, escape(text).encode("utf-8"))]
    if _needs_space_attribute(text) and run.space != "preserve":
        if run.space is not None:
            raise DocxEditError(
                f'这个文字片段上带着 xml:space="{run.space}"，改写会吃掉首尾空格，没有改',
                code="docx_edit_space_attr")
        tag_end = _tag_end(raw, run.start_tag)
        closing = tag_end - 1 if raw[tag_end - 1:tag_end] == b"/" else tag_end
        edits.append((closing, closing, b' xml:space="preserve"'))
    return edits


def _neighbour_text(paragraph_texts: list[tuple[str, int]], index: int, step: int) -> str:
    """相邻的非空段落文字（给工具结果当上下文，截短到 100 字）。"""
    position = index + step
    while 0 <= position < len(paragraph_texts):
        text = paragraph_texts[position][0].strip()
        if text:
            return text[:100]
        position += step
    return ""


def replace_docx_text(docx_bytes: bytes, old_text: str, new_text: str) -> DocxEdit:
    """在整份 .docx 的正文里把 ``old_text`` 换成 ``new_text``，返回新整份字节。

    只改 ``word/document.xml`` 里命中的 ``<w:t>`` 文字字节；其余 zip 条目逐条原样
    写回。命中跨多个 run 时按**段**合并：整段文字写进被命中段的第一个 run（保留它的
    ``rPr``），该段其它 run 的文字清空——这件事必须如实报给用户（``merged`` /
    ``merge_note``），不许默默丢格式。
    """
    if not isinstance(docx_bytes, (bytes, bytearray)):
        raise TypeError("docx_bytes 必须是 bytes")
    data = bytes(docx_bytes)
    if len(data) > MAX_DOCX_BYTES:
        raise DocxEditError(
            f"Word 文件超过 {MAX_DOCX_BYTES // (1024 * 1024)}MB，没有编辑", code="docx_too_large")
    if is_ole_document(data[: len(OLE_SIGNATURE)]):
        raise DocxEditError(
            "这是加密的 Office 文档（OLE 复合文档），先在 Word 里另存为不加密的 .docx 再改",
            code="docx_encrypted")
    for char in _REFUSED_CHARS:
        if char in new_text:
            raise DocxEditError(
                "new_text 里有换行或制表符：Word 正文的换行/制表是独立节点"
                "（w:br / w:tab），直接写进一个 run 会连成一行；"
                "请只改同一行内的文字，或分两次改",
                code="docx_edit_control_char")
    raw = _read_document_xml(data)
    try:
        items_list = _scan_document(raw)
    except expat.ExpatError as exc:
        raise DocxEditError(
            "读不出来：正文 XML 不是有效的 XML（文件可能已损坏）", code="docx_not_zip") from exc

    paragraph_texts = _paragraph_texts(items_list)
    if not any(text.strip() for text, _lead in paragraph_texts):
        raise DocxEditError(
            "这份 Word 文档的正文是空的（只有一个空的文字片段），没有可以替换的内容",
            code="docx_no_text")

    hits = _locate(paragraph_texts, old_text)
    if not hits:
        joined = "\n".join(text.strip() for text, _lead in paragraph_texts if text.strip())
        if old_text in joined:
            raise DocxEditError(
                "要替换的文字跨了段落：Word 的正文一段一段改，请把 old_text 缩到同一段之内",
                code="docx_edit_cross_paragraph")
        hint = _nearest_paragraph(items_list, old_text)
        if hint is None:
            message = "没有找到要替换的文字"
        else:
            number, snippet = hint
            message = f"没有找到要替换的文字。最接近的是第 {number} 段：{snippet[:80]}"
        raise DocxEditError(message, code="fs_no_match")
    if len(hits) > 1:
        raise DocxEditError(
            f"要替换的文字在 Word 正文里出现了 {len(hits)} 次，请提供更长的上下文让它唯一",
            code="fs_ambiguous_edit")

    index, start = hits[0]
    end = start + len(old_text)
    items = items_list[index]
    touched = [segment for segment in _segments(items) if segment[2] < end and segment[3] > start]
    if any(segment[0] != "t" for segment in touched):
        raise DocxEditError(
            "要替换的文字里跨过了制表符或换行（w:tab / w:br），这种位置暂时改不了："
            "请只给它同一段连续文字",
            code="docx_edit_complex_range")

    paragraph_text = paragraph_texts[index][0]
    after_text = paragraph_text[:start] + new_text + paragraph_text[end:]
    first_run = touched[0][1]
    merged = len(touched) > 1
    edits: list[tuple[int, int, bytes]] = []
    if merged:
        # 跨 run：整段文字合并进命中的第一个 run（保留它的 rPr），该段其余 run 清空。
        edits.extend(_run_text_edits(raw, first_run, after_text))
        for kind, payload, _start, _end in _segments(items):
            if kind == "t" and payload is not first_run and payload.has_bytes:
                edits.append((payload.text_start, payload.end_tag, b""))
    else:
        local_start = start - touched[0][2]
        local_end = end - touched[0][2]
        run_text = first_run.text[:local_start] + new_text + first_run.text[local_end:]
        edits.extend(_run_text_edits(raw, first_run, run_text))

    new_raw = _splice(raw, edits)
    _verify(new_raw, index, after_text)
    return DocxEdit(
        data=_rewrite_zip(data, new_raw),
        before_text=paragraph_text.strip(),
        after_text=after_text.strip(),
        prev_text=_neighbour_text(paragraph_texts, index, -1),
        next_text=_neighbour_text(paragraph_texts, index, 1),
        merged=merged,
        merge_note=(
            f"该段内文字已合并为一个 run（命中的文字原本由 {len(touched)} 个 run 拼成，"
            "现在整段文字写进命中的第一个 run、保留它的格式，该段其余 run 的文字已清空）"
            if merged else ""
        ),
    )


def _read_document_xml(data: bytes) -> bytes:
    """从整份 .docx 里取出 ``word/document.xml`` 的字节（含大小与加密校验）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            try:
                info = archive.getinfo(DOCUMENT_PART)
            except KeyError as exc:
                raise DocxEditError(
                    "文件里没有正文部件（word/document.xml），可能已损坏",
                    code="docx_no_body") from exc
            if int(info.flag_bits) & _ZIP_ENCRYPTED_FLAG:
                raise DocxEditError(
                    "这个 .docx 的正文是加密条目，改不了；先在 Word 里另存为不加密的文档",
                    code="docx_encrypted")
            if int(info.file_size) > MAX_DOCX_XML_BYTES:
                raise DocxEditError(
                    f"正文 XML 超过 {MAX_DOCX_XML_BYTES // (1024 * 1024)}MB，没有编辑",
                    code="docx_too_large")
            return archive.read(info)
    except DocxEditError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise DocxEditError(
            "读不出来：这不是有效的 .docx（不是 ZIP 包，文件可能已损坏）",
            code="docx_not_zip") from exc
    except (OSError, EOFError, RuntimeError, NotImplementedError, zlib.error, LookupError) as exc:
        raise DocxEditError(
            "读不出来：文件损坏或已加密，不是能改的 .docx", code="docx_not_zip") from exc


def _rewrite_zip(data: bytes, new_raw: bytes) -> bytes:
    """逐条复制 zip：只有 ``word/document.xml`` 换字节，其它条目原样写回。"""
    out = io.BytesIO()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as source:
            with zipfile.ZipFile(out, "w") as target:
                if source.comment:
                    target.comment = source.comment
                for info in source.infolist():
                    if int(info.flag_bits) & _ZIP_ENCRYPTED_FLAG:
                        raise DocxEditError(
                            "这个 .docx 里有加密条目，改不了；先在 Word 里另存为不加密的文档",
                            code="docx_encrypted")
                    payload = new_raw if info.filename == DOCUMENT_PART else source.read(info)
                    target.writestr(info, payload)
    except DocxEditError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise DocxEditError(
            "读不出来：这不是有效的 .docx（不是 ZIP 包，文件可能已损坏）",
            code="docx_not_zip") from exc
    except (OSError, EOFError, RuntimeError, NotImplementedError, zlib.error, LookupError) as exc:
        raise DocxEditError(
            f"重新打包 .docx 失败（{type(exc).__name__}），没有写入",
            code="docx_edit_zip_write") from exc
    return out.getvalue()


def _verify(new_raw: bytes, index: int, expected: str) -> None:
    """写回之前自检：新正文能解析，而且那一段的文字正好是预期的那份。

    这是「别把用户的文件改坏」的最后一道闸：字节 splice 只要算错一个偏移，
    结果就是一份 Word 打不开的文档——宁可如实失败，也不落盘。
    """
    try:
        items_list = _scan_document(new_raw)
    except expat.ExpatError as exc:
        raise DocxEditError(
            "改写后的正文不是有效的 XML，没有写入（文件保持原样）",
            code="docx_edit_verify_failed") from exc
    if index >= len(items_list):
        raise DocxEditError(
            "改写后的段落结构和原文对不上，没有写入（文件保持原样）",
            code="docx_edit_verify_failed")
    if _paragraph_text(items_list[index]).strip() != expected.strip():
        raise DocxEditError(
            "改写后的文字和预期不一致，没有写入（文件保持原样）",
            code="docx_edit_verify_failed")
