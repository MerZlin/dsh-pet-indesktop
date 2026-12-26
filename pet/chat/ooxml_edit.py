# -*- coding: utf-8 -*-
"""K4C / F2：XLSX / XLSM / PPTX 的读取与定点编辑（纯标准库 OOXML）。

**为什么单独一个模块**：SpreadsheetML 与 PresentationML 是两套部件树，和 Word 的
``word/document.xml`` 不是同一种东西；`agent_tools.py` 是注册表与安全收口，
`agent_write.py` 是整个写事务面，把两套新格式塞进任何一个都会让它们继续膨胀
（总账 F0a）。这里只做「包 → 部件 → 单元格/文本」这一层，落盘仍复用
``agent_write`` 的围栏 + 原子写 + 备份，工具仍是 ``ToolSpec``。

四条边界（改之前先读完）：

1. **只改要改的那一个部件，其余部件逐字节复制**。改写用的是**字节级 splice**
   （``expat`` 的 ``CurrentByteIndex`` 给出标签在原始字节里的偏移），不是
   「ElementTree 解析整份再序列化」：后者会重排命名空间声明、丢掉未使用的
   ``mc:Ignorable`` 前缀，Excel/PowerPoint 随后会以「内容有问题」拒绝打开。除目标
   部件外，每个 zip 条目都用**原 ZipInfo**（保留 ``date_time`` / ``external_attr`` /
   ``compress_type``）写回，内容字节与原件完全相同——共享字符串、样式、图片、关系、
   宏（``vbaProject.bin``）因此天然被保留。
2. **写完要自证**：提交之前重新比对两个包的条目名/顺序、未触及部件的字节，并重新解析
   目标部件（必须是合法 XML）、重新读出目标单元格/段落（必须等于预期文字）。任何一条
   不成立就如实失败，绝不把「大概改成了」落盘。
3. **不安全的包明确拒绝**：加密（OLE 复合文档）、数字签名（``_xmlsignatures``）、
   受保护（``workbookProtection`` / ``modifyVerifier`` 等）、损坏 ZIP，各有独立原因码；
   拒绝发生在**读字节之前**，原件一个字节都不动。
4. **宏一旦可能丢就拒绝**：``.xlsm`` 只有「content-type 声明宏 + 包里真有
   ``vbaProject.bin`` + 改写后这两者逐字节不变」同时成立才允许保存，否则
   ``xlsx_macro_inconsistent``。

取值口径：文本写内联字符串（``t="inlineStr"``），**不动** ``sharedStrings.xml``
（改共享字符串表要同步 ``count``/``uniqueCount``，是历史上最容易把表写坏的一步）；
读侧两种都吃。公式写成 ``<f>…</f>`` 且**不写缓存值**——留着旧 ``<v>`` 会让读者显示
旧数，比空着更容易骗人。
"""

from __future__ import annotations

import io
import math
import posixpath
import re
import shutil
import zipfile
from dataclasses import dataclass
from xml.etree import ElementTree
from xml.parsers import expat
from xml.sax.saxutils import escape

from . import docx_edit
from . import tool_execution as tx
from .agent_tools import (
    FS_OFFICE_TIMEOUT_S,
    ToolError,
    ToolOutcome,
    ToolSpec,
)

#: 支持的扩展名（读与改都只认这四个；.pdf 由 `pdf_document` 管，且**明确不支持编辑**）。
XLSX_SUFFIXES = frozenset({".xlsx", ".xlsm"})
PPTX_SUFFIXES = frozenset({".pptx", ".pptm"})
OOXML_SUFFIXES = XLSX_SUFFIXES | PPTX_SUFFIXES | docx_edit.DOCX_SUFFIXES

#: 包字节上限与单个部件解压上限（防压缩炸弹，也把 worker 线程最坏解析时间压住）。
OOXML_MAX_BYTES = 40 * 1024 * 1024
OOXML_MAX_PART_BYTES = 12 * 1024 * 1024
#: 整次操作的**总解压预算**：重新打包要把每个部件按字节复制一遍，所以它必须有一个
#: 明确的整体上限，而不是"每个部件各 12MB"×N 个。超过就拒绝，不试探着做。
OOXML_MAX_TOTAL_BYTES = 200 * 1024 * 1024
#: 读取上限：单次返回的单元格数、字符数、幻灯片数。
SHEET_MAX_CELLS = 2000
OOXML_READ_MAX_CHARS = 20000
PPTX_MAX_SLIDES = 200

SSML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
PML = "http://schemas.openxmlformats.org/presentationml/2006/main"
DML = "http://schemas.openxmlformats.org/drawingml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS_SEP = "|"
_ZIP_ENCRYPTED_FLAG = 0x1
#: 流式复制/分块比较的块大小（未触及部件不会整份进内存）。
COPY_CHUNK_BYTES = 1024 * 1024

_WORKBOOK_PART = "xl/workbook.xml"
_WORKBOOK_RELS = "xl/_rels/workbook.xml.rels"
_SHARED_STRINGS = "xl/sharedStrings.xml"
_CONTENT_TYPES = "[Content_Types].xml"
_PRESENTATION_PART = "ppt/presentation.xml"
_PRESENTATION_RELS = "ppt/_rels/presentation.xml.rels"
_VBA_PART = "xl/vbaProject.bin"
_SIGNATURE_PREFIX = "_xmlsignatures/"
_MACRO_CONTENT_TYPE = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"

_CELL_REF_RE = re.compile(r"^([A-Za-z]{1,3})([0-9]{1,7})$")
_RANGE_RE = re.compile(r"^([A-Za-z]{1,3}[0-9]{1,7})(?::([A-Za-z]{1,3}[0-9]{1,7}))?$")
_NUMBER_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_ELEMENT_REF = "（这一格是共享公式的主格，公式写在别处）"


class OoxmlError(ValueError):
    """读写不了这个 Office 包时的可预期失败：``code`` 给程序读，消息给用户看。"""

    def __init__(self, message, code: str = "ooxml_failed"):
        super().__init__(message)
        self.code = str(code or "ooxml_failed")


@dataclass(frozen=True)
class CellValue:
    """一个单元格的读值。``kind`` 是 ``text`` / ``number`` / ``bool`` / ``error`` /
    ``formula`` / ``empty``；``text`` 对公式格是公式本身（不是缓存值）。"""

    ref: str
    kind: str
    text: str


@dataclass(frozen=True)
class SheetView:
    name: str
    part: str
    cells: tuple
    rows: int
    cols: int
    formula_count: int
    truncated: bool
    hidden: bool = False


@dataclass(frozen=True)
class SlideView:
    index: int
    part: str
    text: str
    notes: str
    paragraphs: tuple = ()


@dataclass(frozen=True)
class OoxmlEdit:
    """一次成功改写的产物与如实交代（``data`` 是**整份新包**）。"""

    data: bytes
    part: str
    before: str
    after: str
    note: str = ""


@dataclass(frozen=True)
class PackageFacts:
    kind: str
    has_vba: bool = False
    signed: bool = False
    protected: bool = False
    encrypted: bool = False
    macro_declared: bool = False


# ---------------------------------------------------------------- 包与原因码

def _family(kind: str) -> str:
    """原因码前缀：``.xlsm`` 与 ``.xlsx`` 同一族（都是 SpreadsheetML）。"""
    return "pptx" if kind == "pptx" else "xlsx"


def _code(kind: str, suffix: str) -> str:
    return f"{_family(kind)}_{suffix}"


def suffix_kind(path) -> str:
    suffix = str(getattr(path, "suffix", "") or "").lower()
    if suffix in XLSX_SUFFIXES:
        return "xlsx"
    if suffix in PPTX_SUFFIXES:
        return "pptx"
    if suffix in docx_edit.DOCX_SUFFIXES:
        return "docx"
    return ""


def is_office_path(path) -> bool:
    return suffix_kind(path) in ("xlsx", "pptx", "docx")


def _split_name(name: str) -> tuple[str, str]:
    namespace, separator, local = str(name).rpartition(_NS_SEP)
    return (namespace if separator else ""), local


def _tag_end(raw: bytes, start: int) -> int:
    """``start`` 处那个起始标签的 ``>`` 字节下标（跳过属性值里的引号）。

    与 ``docx_edit._tag_end`` 同一件事，但这里不 import 那个私有函数：docx 的字节
    splce 规则（只改 ``<w:t>``）与本模块（重建整个 ``<c>`` / ``<a:t>``）不是同一条
    策略，共用一个 helper 反而会让两边互相牵制。
    """
    quote = None
    position = start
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
    raise OoxmlError("XML 标签没有闭合（文件损坏）", code="ooxml_corrupt_xml")


def _splice(raw: bytes, edits) -> bytes:
    """按字节区间替换；区间按起点排序后依次拼接，重叠即内部错误（不落盘）。"""
    out = bytearray()
    cursor = 0
    for start, end, replacement in sorted(edits, key=lambda item: (item[0], item[1])):
        if start < cursor:
            raise OoxmlError("改写区间重叠（内部错误），没有写入", code="ooxml_edit_verify_failed")
        out += raw[cursor:start]
        out += replacement
        cursor = end
    out += raw[cursor:]
    return bytes(out)


class _Package:
    """一份 OOXML 包的只读视图：按需取部件，拒绝加密条目。"""

    def __init__(self, data, *, kind: str):
        self.kind = str(kind or "xlsx")
        self.data = bytes(data or b"")
        self._zip = None
        if not self.data:
            raise OoxmlError("这个文件是空的", code=_code(self.kind, "not_zip"))
        if len(self.data) > OOXML_MAX_BYTES:
            raise OoxmlError(
                f"文件超过 {OOXML_MAX_BYTES // (1024 * 1024)}MB，没有处理",
                code=_code(self.kind, "too_large"))
        if docx_edit.is_ole_document(self.data[:len(docx_edit.OLE_SIGNATURE)]):
            raise OoxmlError(
                "这是加密的 Office 文档（OLE 复合文档），先另存为不加密的文件再给我",
                code=_code(self.kind, "encrypted"))
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(self.data))
            self._infos = self._zip.infolist()
        except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError, ValueError) as exc:
            raise OoxmlError(
                "读不出来：这不是有效的 Office 包（不是 ZIP，文件可能已损坏）",
                code=_code(self.kind, "not_zip")) from exc
        self.names = [info.filename for info in self._infos]
        for info in self._infos:
            if int(info.flag_bits) & _ZIP_ENCRYPTED_FLAG:
                raise OoxmlError(
                    "这个包里还有加密条目，处理不了；先另存为不加密的文件",
                    code=_code(self.kind, "encrypted"))

    def close(self) -> None:
        if self._zip is not None:
            try:
                self._zip.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False

    def has(self, name: str) -> bool:
        return name in self.names

    def read(self, name: str) -> bytes | None:
        if not self.has(name):
            return None
        try:
            info = self._zip.getinfo(name)
            if int(info.file_size) > OOXML_MAX_PART_BYTES:
                raise OoxmlError(
                    f"部件 {name} 解压后超过 "
                    f"{OOXML_MAX_PART_BYTES // (1024 * 1024)}MB，没有处理",
                    code=_code(self.kind, "too_large"))
            return self._zip.read(info)
        except OoxmlError:
            raise
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, NotImplementedError,
                ValueError) as exc:
            raise OoxmlError(
                f"部件 {name} 读不出来（包已损坏）", code=_code(self.kind, "not_zip")) from exc

    def text(self, name: str) -> str | None:
        payload = self.read(name)
        if payload is None:
            return None
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OoxmlError(
                f"部件 {name} 不是 UTF-8 文本（文件可能已损坏）",
                code=_code(self.kind, "corrupt_xml")) from exc

    def ensure_repackable(self) -> None:
        """改写前把**所有**将解压的部件统一核一遍预算（不是只核当前解析的那个）。

        写一次要重打包整包：每个部件都会被按字节读出来再写回去。所以"某个大媒体这次
        没被解析"不等于"它不会被读"——只检查当前解析部件的话，一个 13 MB 的视频会
        在重打包那一步被整份塞进内存，而用户以为只是在改一个单元格。
        """
        total = 0
        for info in self._infos:
            size = int(info.file_size)
            if size > OOXML_MAX_PART_BYTES:
                raise OoxmlError(
                    f"部件 {info.filename} 解压后有 {size // (1024 * 1024)}MB，"
                    f"超过单部件上限 {OOXML_MAX_PART_BYTES // (1024 * 1024)}MB："
                    "改写要重打包整包，所以没有改（文件保持原样）",
                    code=_code(self.kind, "part_too_large"))
            total += size
        if total > OOXML_MAX_TOTAL_BYTES:
            raise OoxmlError(
                f"这个包解压后共 {total // (1024 * 1024)}MB，超过整次操作上限 "
                f"{OOXML_MAX_TOTAL_BYTES // (1024 * 1024)}MB：没有改（文件保持原样）",
                code=_code(self.kind, "package_too_large"))


def package_facts(data, *, kind: str | None = None) -> PackageFacts:
    """包的安全特征：宏、签名、保护、加密。不解析内容，只看部件名与两个元数据部件。"""
    family = kind or _guess_kind(data)
    if not data:
        return PackageFacts(kind=family or "xlsx")
    if docx_edit.is_ole_document(bytes(data)[:len(docx_edit.OLE_SIGNATURE)]):
        return PackageFacts(kind=family or "xlsx", encrypted=True)
    with _Package(data, kind=family or "xlsx") as package:
        names = package.names
        signed = any(name.startswith(_SIGNATURE_PREFIX) for name in names)
        has_vba = _VBA_PART in names
        macro_declared = _MACRO_CONTENT_TYPE in (package.text(_CONTENT_TYPES) or "")
        protected = _is_protected(package)
        return PackageFacts(kind=family or "xlsx", has_vba=has_vba, signed=signed,
                            protected=protected, macro_declared=macro_declared)


def _guess_kind(data) -> str:
    """从部件名猜包类型（只用于 `package_facts` 的默认族）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(data))) as archive:
            names = archive.namelist()
    except Exception:  # noqa: BLE001 - 猜不出来就按表格族报错
        return ""
    if any(name.startswith("ppt/") for name in names):
        return "pptx"
    if any(name.startswith("xl/") for name in names):
        return "xlsx"
    if any(name.startswith("word/") for name in names):
        return "docx"
    return ""


def _is_protected(package: _Package) -> bool:
    """受保护包：工作簿/工作表结构保护、演示文稿的「修改密码」。"""
    workbook = package.text(_WORKBOOK_PART) or ""
    if "<workbookProtection" in workbook or "<fileSharing" in workbook:
        return True
    presentation = package.text(_PRESENTATION_PART) or ""
    if "modifyVerifier" in presentation or "protection" in presentation.lower():
        # 只认真正的保护元素（`modifyVerifier`/`*Protection`），不把 extLst 里的普通词算进来
        if "modifyVerifier" in presentation or re.search(
                r"<(?:p:)?(?:modifyVerifier|presentationProtection|protection)\b", presentation):
            return True
    for name in package.names:
        if not name.startswith("xl/worksheets/") or not name.endswith(".xml"):
            continue
        tx.checkpoint('检查工作表保护状态时')
        sheet = package.text(name) or ""
        match = re.search(r"<sheetProtection\b[^>]*/>", sheet)
        if match and "sheet=\"0\"" not in match.group(0):
            return True
    return False


def _refuse_unsafe(package: _Package, *, editing: bool) -> PackageFacts:
    """编辑前的安全闸。读操作不过签名/保护闸（读不改变文件），写操作必须过。"""
    facts = package_facts(package.data, kind=package.kind)
    if facts.encrypted:
        raise OoxmlError(
            "这是加密的 Office 文档（OLE 复合文档），先另存为不加密的文件再给我",
            code=_code(package.kind, "encrypted"))
    if not editing:
        return facts
    if facts.signed:
        raise OoxmlError(
            "这个包带数字签名：任何改写都会让签名失效，所以没有改。"
            "要改就先在 Office 里删掉签名（或另存为不带签名的副本）",
            code=_code(package.kind, "signed"))
    if facts.protected:
        raise OoxmlError(
            "这个包是受保护的（工作簿/演示文稿结构保护），改不了；"
            "先在 Office 里取消保护再给我",
            code=_code(package.kind, "protected"))
    return facts


# ---------------------------------------------------------------- 部件复制

def _rewrite_parts(data: bytes, replacements: dict) -> bytes:
    """逐条复制 zip：只有 ``replacements`` 里的部件换字节，其它条目原样写回。

    用原 ``ZipInfo`` 写回，所以 ``date_time`` / ``external_attr`` / ``compress_type``
    逐项保留；包注释也保留。条目名与顺序与原件完全一致。

    **未触及的部件按块流式复制**（``shutil.copyfileobj``），不把整份内容读进内存：
    一个 10 MB 的图片不该因为"改了一个单元格"而占 10 MB 峰值；单部件/总量预算由
    :meth:`_Package.ensure_repackable` 在改写之前统一核过。
    """
    out = io.BytesIO()
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(data))) as source:
            with zipfile.ZipFile(out, "w") as target:
                if source.comment:
                    target.comment = source.comment
                for info in source.infolist():
                    if int(info.flag_bits) & _ZIP_ENCRYPTED_FLAG:
                        raise OoxmlError(
                            "这个包里还有加密条目，处理不了", code="ooxml_encrypted")
                    if info.filename in replacements:
                        target.writestr(info, replacements[info.filename])
                        continue
                    with source.open(info) as reader:
                        with target.open(info, "w") as writer:
                            shutil.copyfileobj(reader, writer, COPY_CHUNK_BYTES)
    except OoxmlError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError, RuntimeError,
            NotImplementedError, ValueError) as exc:
        raise OoxmlError(
            f"重新打包失败（{type(exc).__name__}），没有写入",
            code="ooxml_edit_zip_write") from exc
    return out.getvalue()


def _verify_package(before: bytes, after: bytes, changed: str) -> None:
    """提交前的自证：条目名/顺序一致、未触及部件逐字节一致、目标部件是合法 XML。

    未触及部件的比较走**分块流式比较**（``COPY_CHUNK_BYTES``）：保留性校验本身不能
    成为"把每个部件整份读进内存"的第二个入口。单部件/总量预算由
    :meth:`_Package.ensure_repackable` 在**改写之前**统一核过，这里不重复判一次
    （两处各判一遍只会得到两个码，让调用方分不清该信哪个）。
    """
    with zipfile.ZipFile(io.BytesIO(bytes(before))) as old:
        old_infos = old.infolist()
        with zipfile.ZipFile(io.BytesIO(bytes(after))) as new:
            new_infos = new.infolist()
            if [info.filename for info in old_infos] != [info.filename for info in new_infos]:
                raise OoxmlError(
                    "改写后的部件清单和原文对不上，没有写入（文件保持原样）",
                    code="ooxml_edit_verify_failed")
            for old_info, new_info in zip(old_infos, new_infos):
                if old_info.filename == changed:
                    continue
                if old_info.file_size != new_info.file_size:
                    raise OoxmlError(
                        f"未触及的部件 {old_info.filename} 大小变了，没有写入",
                        code="ooxml_edit_verify_failed")
                with old.open(old_info) as left, new.open(new_info) as right:
                    while True:
                        left_chunk = left.read(COPY_CHUNK_BYTES)
                        right_chunk = right.read(COPY_CHUNK_BYTES)
                        if left_chunk != right_chunk:
                            raise OoxmlError(
                                f"未触及的部件 {old_info.filename} 内容变了，没有写入",
                                code="ooxml_edit_verify_failed")
                        if not left_chunk:
                            break
            payload = new.read(changed)
    try:
        ElementTree.fromstring(payload)
    except ElementTree.ParseError as exc:
        raise OoxmlError(
            "改写后的部件不是有效的 XML，没有写入（文件保持原样）",
            code="ooxml_edit_verify_failed") from exc


# ---------------------------------------------------------------- 关系解析

def _relationships(package: _Package, rels_part: str, base_part: str) -> dict:
    """→ ``{rId: (type, 目标部件名)}``；目标已按 ``base_part`` 的目录归一。"""
    raw = package.read(rels_part)
    if raw is None:
        return {}
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise OoxmlError(
            f"关系部件 {rels_part} 不是有效 XML（包已损坏）",
            code=_code(package.kind, "corrupt_xml")) from exc
    base_dir = posixpath.dirname(base_part)
    out: dict = {}
    for node in root:
        if not str(node.tag).endswith("Relationship"):
            continue
        rel_id = str(node.get("Id") or "")
        target = str(node.get("Target") or "")
        if not rel_id or not target:
            continue
        if target.startswith("/"):
            resolved = target.lstrip("/")
        else:
            resolved = posixpath.normpath(posixpath.join(base_dir, target))
        out[rel_id] = (str(node.get("Type") or ""), resolved)
    return out


# ---------------------------------------------------------------- XLSX 读取

def _workbook_sheets(package: _Package) -> list:
    """→ ``[{name, sheet_id, part, hidden}]``（按 workbook 声明顺序）。"""
    raw = package.read(_WORKBOOK_PART)
    if raw is None:
        raise OoxmlError(
            "这个包里没有工作簿部件（xl/workbook.xml），不是可读的表格",
            code=_code(package.kind, "no_workbook"))
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise OoxmlError("工作簿部件不是有效 XML（文件可能已损坏）",
                         code=_code(package.kind, "corrupt_xml")) from exc
    rels = _relationships(package, _WORKBOOK_RELS, _WORKBOOK_PART)
    sheets: list = []
    sheets_node = root.find(f"{{{SSML}}}sheets")
    for node in list(sheets_node if sheets_node is not None else []):
        rel_id = ""
        for key, value in node.attrib.items():
            if str(key).endswith("}id"):
                rel_id = str(value)
                break
        part = rels.get(rel_id, ("", ""))[1]
        state = str(node.get("state") or "").lower()
        sheets.append({
            "name": str(node.get("name") or ""),
            "sheet_id": str(node.get("sheetId") or ""),
            "part": part,
            "hidden": state in ("hidden", "veryhidden"),
        })
    if not sheets:
        raise OoxmlError("这个工作簿里一个工作表都没有",
                         code=_code(package.kind, "no_sheet"))
    return sheets


def list_sheets(data) -> list:
    """列出工作表（按工作簿声明顺序），带 ``hidden`` 标记。"""
    package = _Package(data, kind="xlsx")
    try:
        _refuse_unsafe(package, editing=False)
        return _workbook_sheets(package)
    finally:
        package.close()


def _pick_sheet(sheets, name):
    if name is None or not str(name).strip():
        return sheets[0]
    wanted = str(name).strip()
    for sheet in sheets:
        if sheet["name"] == wanted:
            return sheet
    lowered = wanted.casefold()
    for sheet in sheets:
        if sheet["name"].casefold() == lowered:
            return sheet
    names = "、".join(sheet["name"] for sheet in sheets)
    raise OoxmlError(
        f"没有叫「{wanted}」的工作表；这个文件里有：{names}", code="xlsx_bad_sheet")


def _shared_strings(package: _Package) -> list:
    """共享字符串表（``<si>`` 里可能是单 ``<t>``，也可能是多个 ``<r><t>``）。"""
    raw = package.read(_SHARED_STRINGS)
    if raw is None:
        return []
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise OoxmlError("共享字符串表不是有效 XML（文件可能已损坏）",
                         code="xlsx_shared_strings_bad") from exc
    values: list = []
    for item in list(root):
        values.append("".join(
            str(node.text or "") for node in item.iter() if _local(node.tag) == "t"))
    return values


def _local(tag) -> str:
    return str(tag).rpartition("}")[2]


def _column_index(letters: str) -> int:
    """``A`` → 1、``Z`` → 26、``AA`` → 27（1 基，与 Excel 列号一致）。"""
    value = 0
    for char in str(letters).upper():
        if not ("A" <= char <= "Z"):
            raise OoxmlError(f"单元格列名不合法：{letters}", code="xlsx_bad_cell")
        value = value * 26 + (ord(char) - ord("A") + 1)
    return value


def _column_letters(index: int) -> str:
    if index < 1:
        raise OoxmlError("列号必须从 1 开始", code="xlsx_bad_cell")
    letters = ""
    value = int(index)
    while value:
        value, remainder = divmod(value - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def parse_ref(ref) -> tuple:
    """``B12`` → ``(2, 12)``；不合法抛 ``xlsx_bad_cell``。"""
    match = _CELL_REF_RE.match(str(ref or "").strip())
    if not match:
        raise OoxmlError(
            f"单元格引用不合法：{ref!r}（要写成 B12 这种「列字母+行号」）",
            code="xlsx_bad_cell")
    column = _column_index(match.group(1))
    row = int(match.group(2))
    if row < 1:
        raise OoxmlError(f"单元格行号不合法：{ref!r}", code="xlsx_bad_cell")
    return column, row


def parse_range(text) -> tuple:
    """``A1:C3`` → ``((1,1),(3,3))``；单个格子也接受；不合法抛 ``xlsx_bad_range``。"""
    raw = str(text or "").strip()
    match = _RANGE_RE.match(raw)
    if not match or not raw:
        raise OoxmlError(
            f"单元格范围不合法：{raw!r}（要写成 A1:C3 这种「起点:终点」，或单个 B12）",
            code="xlsx_bad_range")
    try:
        start = parse_ref(match.group(1))
        end = parse_ref(match.group(2)) if match.group(2) else start
    except OoxmlError as exc:
        raise OoxmlError(str(exc), code="xlsx_bad_range") from exc
    if end[0] < start[0] or end[1] < start[1]:
        raise OoxmlError(
            f"单元格范围的终点在起点左上：{raw!r}", code="xlsx_bad_range")
    return start, end


def _cell_value(node, shared) -> CellValue:
    ref = str(node.get("r") or "")
    kind = str(node.get("t") or "")
    formula = node.find(f"{{{SSML}}}f")
    if formula is not None:
        text = str(formula.text or "").strip()
        return CellValue(ref, "formula", text or _ELEMENT_REF)
    value_node = node.find(f"{{{SSML}}}v")
    raw = "" if value_node is None else str(value_node.text or "")
    if kind == "s":
        try:
            index = int(raw)
        except (TypeError, ValueError):
            return CellValue(ref, "error", raw)
        text = shared[index] if 0 <= index < len(shared) else ""
        return CellValue(ref, "text", text)
    if kind == "inlineStr":
        inline = node.find(f"{{{SSML}}}is")
        text = "" if inline is None else "".join(
            str(item.text or "") for item in inline.iter() if _local(item.tag) == "t")
        return CellValue(ref, "text", text)
    if kind == "b":
        return CellValue(ref, "bool", "true" if raw.strip() in ("1", "true") else "false")
    if kind == "e":
        return CellValue(ref, "error", raw)
    if kind == "str":
        return CellValue(ref, "text", raw)
    if not raw:
        return CellValue(ref, "empty", "")
    return CellValue(ref, "number", raw)


def read_sheet(data, sheet=None, cell_range=None, *, max_cells: int = SHEET_MAX_CELLS,
               max_part_bytes: int | None = None) -> SheetView:
    """读一个工作表的有界区域（默认整张表，但有单元格数上限）。

    ``max_part_bytes``（4.5.0 B3）给**不需要整表**的读者（聊天附件只取前几百个单元格）
    一道成本闸：工作表 XML 解压后超过它就报 ``xlsx_part_too_large``，不去解析。
    默认 ``None`` 保持历史行为（工具面照旧读得动大表，因为它可以按 range 分次读）。
    """
    package = _Package(data, kind="xlsx")
    try:
        _refuse_unsafe(package, editing=False)
        sheets = _workbook_sheets(package)
        chosen = _pick_sheet(sheets, sheet)
        raw = package.read(chosen["part"])
        if raw is None:
            raise OoxmlError(
                f"工作表「{chosen['name']}」的部件 {chosen['part']} 不在包里（文件已损坏）",
                code="xlsx_no_sheet_part")
        if max_part_bytes is not None and len(raw) > max(1, int(max_part_bytes)):
            raise OoxmlError(
                f"工作表「{chosen['name']}」的 XML 解压后有 "
                f"{len(raw) / (1024 * 1024):.2f}MB，超过单次解析上限 "
                f"{int(max_part_bytes) / (1024 * 1024):.2f}MB",
                code="xlsx_sheet_parse_too_large")
        try:
            root = ElementTree.fromstring(raw)
        except ElementTree.ParseError as exc:
            raise OoxmlError(
                f"工作表「{chosen['name']}」不是有效 XML（文件可能已损坏）",
                code="xlsx_corrupt_xml") from exc
        shared = _shared_strings(package)
        bounds = parse_range(cell_range) if cell_range is not None else None
        cells: list = []
        truncated = False
        max_row = 0
        max_col = 0
        formulas = 0
        data_node = root.find(f"{{{SSML}}}sheetData")
        for row_node in list(data_node if data_node is not None else []):
            if _local(row_node.tag) != "row":
                continue
            for node in list(row_node):
                if _local(node.tag) != "c":
                    continue
                ref = str(node.get("r") or "")
                try:
                    column, row = parse_ref(ref)
                except OoxmlError:
                    continue
                if bounds is not None:
                    (c1, r1), (c2, r2) = bounds
                    if not (c1 <= column <= c2 and r1 <= row <= r2):
                        continue
                if len(cells) >= max(1, int(max_cells)):
                    truncated = True
                    break
                cell = _cell_value(node, shared)
                if cell.kind == "formula":
                    formulas += 1
                max_row = max(max_row, row)
                max_col = max(max_col, column)
                cells.append(cell)
            if truncated:
                break
        cells.sort(key=lambda item: parse_ref(item.ref)[::-1])
        return SheetView(
            name=chosen["name"], part=chosen["part"], cells=tuple(cells),
            rows=max_row, cols=max_col, formula_count=formulas,
            truncated=truncated, hidden=bool(chosen["hidden"]))
    finally:
        package.close()


# ---------------------------------------------------------------- XLSX 编辑（字节级）

_ROW_ATTR_RE = re.compile(rb"<(?:\w+:)?row\b[^>]*>")
_CELL_ATTR_RE = re.compile(rb"<(?:\w+:)?c\b[^>]*?(?:/>|>)")


@dataclass
class _CellSpan:
    """一个 ``<c>`` 元素在原始字节里的位置与它的起始标签原文。"""

    ref: str
    column: int
    row: int
    start: int
    end: int
    attrs: bytes


@dataclass
class _RowSpan:
    row: int
    start: int
    inner_end: int
    end: int
    cells: list
    self_closing: bool = False


@dataclass
class _SheetLayout:
    raw: bytes
    sheet_data_start: int
    sheet_data_inner_end: int
    sheet_data_end: int
    self_closing: bool
    rows: list
    dimension: tuple | None
    #: 这份工作表给 SpreadsheetML 用的前缀（默认命名空间就是 ``""``，`x:worksheet` 就是
    #: ``"x:"`）。新写进去的元素必须带同一个前缀——否则它们落在"无命名空间"里，
    #: 命名空间感知的读者（Excel、我们自己的解析器）都看不见它们。
    prefix: str = ""


def _scan_sheet(raw: bytes) -> _SheetLayout:
    """扫出 sheetData / row / c 的字节区间（只看 SpreadsheetML 命名空间）。

    expat 的 ``CurrentByteIndex`` 在 ``EndElement`` 上指向**结束标签的起点**；自闭合
    元素（``<c r="A1"/>``）没有结束标签，它指向元素**之后**的下标。两者差一个字节区间
    就会把整份工作表写坏，所以这里按原始字节自己判（``</`` 开头才是结束标签）。
    """
    parser = expat.ParserCreate(namespace_separator=_NS_SEP)
    rows: list = []
    stack: list = []
    state: dict = {"cell": None}
    layout: dict = {"sheet_data_start": -1, "inner_end": -1, "end": -1,
                    "self_closing": False, "dimension": None}

    def start_element(name, attrs):
        namespace, local = _split_name(name)
        if namespace != SSML:
            return
        position = parser.CurrentByteIndex
        tag_end = _tag_end(raw, position)
        self_closing = raw[tag_end - 1:tag_end] == b"/"
        if local == "sheetData":
            layout["sheet_data_start"] = position
            layout["self_closing"] = self_closing
        elif local == "row":
            try:
                number = int(attrs.get("r") or 0)
            except (TypeError, ValueError):
                number = 0
            span = _RowSpan(row=number, start=position, inner_end=-1, end=-1, cells=[],
                            self_closing=self_closing)
            rows.append(span)
            stack.append(span)
        elif local == "c" and stack:
            ref = str(attrs.get("r") or "")
            try:
                column, row = parse_ref(ref)
            except OoxmlError:
                column, row = 0, 0
            state["cell"] = _CellSpan(ref=ref, column=column, row=row, start=position,
                                      end=-1, attrs=raw[position:tag_end + 1])
        elif local == "dimension" and layout["dimension"] is None:
            layout["dimension"] = (position, tag_end, str(attrs.get("ref") or ""))

    def end_element(name):
        namespace, local = _split_name(name)
        if namespace != SSML:
            return
        position = parser.CurrentByteIndex
        closing = raw[position:position + 2] == b"</"
        if local == "c":
            cell = state["cell"]
            if cell is not None and stack:
                cell.end = _tag_end(raw, position) + 1 if closing else position
                stack[-1].cells.append(cell)
                state["cell"] = None
        elif local == "row" and stack:
            span = stack.pop()
            if closing:
                span.inner_end = position
                span.end = _tag_end(raw, position) + 1
            else:
                span.inner_end = position
                span.end = position
        elif local == "sheetData":
            layout["inner_end"] = position
            layout["end"] = _tag_end(raw, position) + 1 if closing else position

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    try:
        parser.Parse(raw, True)
    except expat.ExpatError as exc:
        raise OoxmlError("工作表 XML 不是有效的 XML（文件可能已损坏）",
                         code="xlsx_corrupt_xml") from exc

    if layout["sheet_data_start"] < 0:
        raise OoxmlError("工作表里没有 sheetData（文件可能已损坏）", code="xlsx_corrupt_xml")
    start_tag_end = _tag_end(raw, layout["sheet_data_start"])
    inner_end = (start_tag_end + 1 if layout["self_closing"]
                 else layout["inner_end"])
    return _SheetLayout(
        raw=raw,
        sheet_data_start=layout["sheet_data_start"],
        sheet_data_inner_end=inner_end,
        sheet_data_end=layout["end"],
        self_closing=bool(layout["self_closing"]),
        rows=rows,
        dimension=layout["dimension"],
        prefix=_ssml_prefix(raw),
    )


_NS_DECL_RE = re.compile(
    rb'xmlns(?::(?P<prefix>[A-Za-z_][\w.-]*))?\s*=\s*"(?P<uri>[^"]*)"'
    rb"|xmlns(?::(?P<prefix2>[A-Za-z_][\w.-]*))?\s*=\s*'(?P<uri2>[^']*)'")


def _ssml_prefix(raw: bytes) -> str:
    """这份部件给 SpreadsheetML 用的前缀（``""`` = 默认命名空间）。

    只看根起始标签里的命名空间声明：前缀是**文档自己的选择**，我们只能跟着它写，
    不能替它换一种写法（换写法要改所有已存在元素的标签名）。
    """
    match = re.search(rb"<(?:[A-Za-z_][\w.-]*:)?[A-Za-z_][\w.-]*", raw)
    if not match:
        return ""
    tag_end = _tag_end(raw, match.start())
    head = raw[match.start():tag_end + 1]
    for declaration in _NS_DECL_RE.finditer(head):
        uri = declaration.group("uri") or declaration.group("uri2") or b""
        prefix = declaration.group("prefix") or declaration.group("prefix2") or b""
        if uri.decode("utf-8", "replace") != SSML:
            continue
        return f"{prefix.decode('ascii', 'replace')}:" if prefix else ""
    return ""


def _attrs_without(attrs: bytes, drop=("t", "r")) -> bytes:
    """原始起始标签 → 去掉 ``t`` / ``r`` 属性后的属性片段（保留 ``s`` 等其它属性）。"""
    text = attrs
    if text.endswith(b"/>"):
        text = text[:-2] + b">"
    body = text[text.find(b" ") + 1 if b" " in text else len(text) - 1:-1]
    kept: list = []
    for match in re.finditer(rb"([\w:.-]+)\s*=\s*(\"[^\"]*\"|'[^']*')", body):
        name = match.group(1).decode("utf-8", "replace")
        if name in drop:
            continue
        kept.append(match.group(0))
    if not kept:
        return b""
    return b" " + b" ".join(kept)


def _xml_text(value: str) -> bytes:
    return escape(str(value)).encode("utf-8")


def _cell_element(ref: str, attrs: bytes, kind: str, value, prefix: str = "") -> bytes:
    """按取值类型拼一个 ``<c>`` 元素（``attrs`` 是原标签里保留下来的属性）。

    ``prefix`` 跟着文档自己的 SpreadsheetML 前缀（默认命名空间时是空串）：前缀工作表
    里写一个无前缀的 ``<c>`` 等于创建一个谁也不认识的元素。
    """
    tag = f"{prefix}c".encode("ascii")
    value_tag = f"{prefix}v".encode("ascii")
    head = b"<" + tag + b" r=\"" + ref.encode("ascii") + b"\"" + attrs
    if kind == "number":
        return head + b"><" + value_tag + b">" + str(value).encode("ascii")             + b"</" + value_tag + b"></" + tag + b">"
    if kind == "bool":
        return head + b" t=\"b\"><" + value_tag + b">"             + (b"1" if value else b"0") + b"</" + value_tag + b"></" + tag + b">"
    if kind == "formula":
        return head + b"><" + f"{prefix}f".encode("ascii") + b">" + _xml_text(value)             + b"</" + f"{prefix}f".encode("ascii") + b"></" + tag + b">"
    space = b" xml:space=\"preserve\"" if str(value) != str(value).strip() else b""
    return (head + b" t=\"inlineStr\"><" + f"{prefix}is".encode("ascii") + b"><"
            + f"{prefix}t".encode("ascii") + space + b">" + _xml_text(value)
            + b"</" + f"{prefix}t".encode("ascii") + b"></"
            + f"{prefix}is".encode("ascii") + b"></" + tag + b">")


def _coerce_value(value, kind: str) -> tuple:
    """``(实际 kind, 值)``：``auto`` 时按内容判断公式/数字/布尔/文本。"""
    wanted = str(kind or "auto").strip().lower()
    if isinstance(value, bool):
        return "bool", bool(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(float(value)):
            raise OoxmlError("数字必须是有限值（NaN/Infinity 写不进表格）", code="xlsx_bad_value")
        return "number", repr(float(value)) if isinstance(value, float) else str(int(value))
    text = "" if value is None else str(value)
    if wanted == "number":
        if not _NUMBER_RE.match(text.strip()):
            raise OoxmlError(f"这个值不是合法数字：{text[:40]!r}", code="xlsx_bad_value")
        return "number", text.strip()
    if wanted == "formula":
        body = text[1:] if text.startswith("=") else text
        if not body.strip():
            raise OoxmlError("公式是空的", code="xlsx_bad_value")
        return "formula", body.strip()
    if wanted == "bool":
        lowered = text.strip().lower()
        if lowered not in ("true", "false", "1", "0"):
            raise OoxmlError(f"这个值不是布尔：{text[:40]!r}", code="xlsx_bad_value")
        return "bool", lowered in ("true", "1")
    if wanted not in ("auto", "text", ""):
        raise OoxmlError(
            f"不认识的取值类型：{kind!r}（只能是 auto/text/number/formula/bool）",
            code="xlsx_bad_value")
    if wanted == "text":
        return "text", text
    stripped = text.strip()
    if stripped.startswith("=") and len(stripped) > 1:
        return "formula", stripped[1:]
    if _NUMBER_RE.match(stripped) and stripped:
        return "number", stripped
    return "text", text


def edit_cell(data, *, sheet=None, cell, value, kind="auto") -> OoxmlEdit:
    """改写一个单元格（文本/数字/公式/布尔），其余部件逐字节保留。

    目标格已存在时**保留它的 ``s`` 等样式属性**，只换内容与类型；不存在时按
    ``r`` 顺序插入到对应行（行不存在就新建行）。写完重新读出该格核对。
    """
    package = _Package(data, kind="xlsx")
    try:
        facts = _refuse_unsafe(package, editing=True)
        # 改写要重打包整包：**所有**部件先统一过一遍单部件/总量预算（不是只核被解析的那个）。
        package.ensure_repackable()
        if facts.has_vba != facts.macro_declared:
            raise OoxmlError(
                "这个包里的宏状态不一致（包里有 vbaProject.bin 但 content-type 没声明宏，"
                "或者声明了宏却没有那个部件）：改写可能把宏弄丢，所以没有改",
                code="xlsx_macro_inconsistent")
        sheets = _workbook_sheets(package)
        chosen = _pick_sheet(sheets, sheet)
        if not chosen["part"]:
            raise OoxmlError(
                f"工作表「{chosen['name']}」没有对应的部件（文件已损坏）",
                code="xlsx_no_sheet_part")
        raw = package.read(chosen["part"])
        if raw is None:
            raise OoxmlError(
                f"工作表「{chosen['name']}」的部件不在包里（文件已损坏）",
                code="xlsx_no_sheet_part")
        column, row = parse_ref(cell)
        actual_kind, actual_value = _coerce_value(value, kind)
        # 共享公式/数组公式是"一组格共用一个公式"：改主格或任一组员都会让其它格失去语义。
        # 本批做不到完整保全组语义（要重写 ref/si 与所有成员），所以**写前明确拒绝**，
        # 一个字节都不动；独立公式（没有 t="shared"/"array"）照旧能改。
        blocked = _formula_group_block(raw, column, row)
        if blocked:
            raise OoxmlError(blocked, code="xlsx_shared_formula_unsupported")
        layout = _scan_sheet(raw)
        new_raw = _splice_cell(layout, column, row, actual_kind, actual_value)

        replacements = {chosen["part"]: new_raw}
        shared = _shared_strings(package)
        expected = _expected_cell(actual_kind, actual_value)
        before_pair = _cell_pair(raw, str(cell), shared)
        after_pair = _cell_pair(new_raw, str(cell), shared)
        # **值 + 类型**都要和预期完全一致：只判断"元素还在"会把"写错了值/写错了类型"
        # 当成成功（例如公式被写成文本、数字被写成内联字符串）。
        if after_pair != expected:
            raise OoxmlError(
                f"改写后读回的是 {after_pair!r}，与预期 {expected!r} 不一致，"
                "没有写入（文件保持原样）",
                code="xlsx_edit_verify_failed")
        new_data = _rewrite_parts(data, replacements)
        _verify_package(data, new_data, chosen["part"])
        before_view = before_pair[1] if before_pair is not None else ""
        after_view = after_pair[1]
        return OoxmlEdit(
            data=new_data, part=chosen["part"],
            before=before_view or "", after=after_view or "",
            note=_edit_note(facts, actual_kind))
    finally:
        package.close()


def _edit_note(facts: PackageFacts, kind: str) -> str:
    parts = []
    if kind == "formula":
        parts.append("公式只写 <f>、没有写缓存值：Excel 打开时会自己重算")
    if facts.has_vba:
        parts.append("宏（vbaProject.bin）与 content-type 原样保留")
    return "；".join(parts)


def _formula_group_block(raw: bytes, column: int, row: int) -> str | None:
    """目标格是否落在共享公式/数组公式组里；是则返回一句拒绝理由。

    判定按**语义范围**做，不只看目标格自己有没有 ``<f>``：
    - ``<f t="shared" ref="C2:C4">`` 是主格，``C2:C4`` 里每一格都属于这一组；
    - ``<f t="shared" si="0"/>``（没有文本、没有 ref）是成员，只代表自己那一格；
    - ``<f t="array" ref="D2:D4">`` 的整个范围都是这一组（D3/D4 自己没有 ``<f>``）。
    """
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return None  # 解析不了交给后面的 _scan_sheet 报损坏
    for cell in root.iter():
        if _local(cell.tag) != "c":
            continue
        formula = cell.find(f"{{{SSML}}}f")
        if formula is None:
            continue
        flavour = str(formula.get("t") or "").strip().lower()
        if flavour not in ("shared", "array"):
            continue
        label = "共享公式" if flavour == "shared" else "数组公式"
        span = str(formula.get("ref") or "").strip()
        if not span:
            try:
                cell_column, cell_row = parse_ref(str(cell.get("r") or ""))
            except OoxmlError:
                continue
            if (cell_column, cell_row) == (column, row):
                return (f"这一格是{label}组的成员（si={formula.get('si')}）：改它会让整组"
                        "其它格失去语义，所以没有改；先在 Excel 里取消共享公式再改")
            continue
        try:
            (c1, r1), (c2, r2) = parse_range(span)
        except OoxmlError:
            continue
        if c1 <= column <= c2 and r1 <= row <= r2:
            return (f"这一格在{label}组的范围内（{span}）：改它会让整组其它格失去语义，"
                    "所以没有改；先在 Excel 里取消共享/数组公式再改")
    return None


def _cell_pair(raw: bytes, ref: str, shared=()) -> tuple | None:
    """从部件字节里直接读出某一格的 ``(类型, 值)``（用于自证与"改前/改后"）。"""
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return None
    target = str(ref).strip().upper()
    for node in root.iter():
        if _local(node.tag) != "c":
            continue
        if str(node.get("r") or "").strip().upper() != target:
            continue
        value = _cell_value(node, list(shared or ()))
        return (value.kind, value.text)
    return None


def _cell_text(raw: bytes, ref: str, shared=()) -> str | None:
    pair = _cell_pair(raw, ref, shared)
    return None if pair is None else pair[1]


def _expected_cell(kind: str, value) -> tuple:
    """按"要写什么"算出应当读回来的 ``(类型, 文本)``。"""
    if kind == "number":
        return ("number", str(value))
    if kind == "bool":
        return ("bool", "true" if value else "false")
    if kind == "formula":
        return ("formula", str(value))
    return ("text", str(value))


def _splice_cell(layout: _SheetLayout, column: int, row: int,
                 kind: str, value) -> bytes:
    """把「设定某一格」算成一次字节 splice，返回新部件字节。"""
    cells = [cell for span in layout.rows if span.row == row for cell in span.cells]
    existing = next((cell for cell in cells if cell.column == column), None)
    attrs = _attrs_without(existing.attrs) if existing is not None else b""
    ref = f"{_column_letters(column)}{row}"
    prefix = layout.prefix
    element = _cell_element(ref, attrs, kind, value, prefix)

    edits: list = []
    if existing is not None:
        edits.append((existing.start, existing.end, element))
    else:
        row_span = next((span for span in layout.rows if span.row == row), None)
        if row_span is not None and not row_span.self_closing:
            before = next((cell for cell in cells if cell.column > column), None)
            position = before.start if before is not None else row_span.inner_end
            edits.append((position, position, element))
        else:
            row_tag = f"{prefix}row".encode("ascii")
            new_row = (b"<" + row_tag + b" r=\"" + str(row).encode("ascii") + b"\">"
                       + element + b"</" + row_tag + b">")
            if row_span is not None:
                edits.append((row_span.start, row_span.end, new_row))
            else:
                later = next((span for span in layout.rows if span.row > row), None)
                if later is not None:
                    edits.append((later.start, later.start, new_row))
                elif layout.self_closing:
                    data_tag = f"{prefix}sheetData".encode("ascii")
                    edits.append((
                        layout.sheet_data_start,
                        _tag_end(layout.raw, layout.sheet_data_start) + 1,
                        b"<" + data_tag + b">" + new_row + b"</" + data_tag + b">"))
                else:
                    position = layout.sheet_data_inner_end
                    edits.append((position, position, new_row))

    new_raw = _splice(layout.raw, edits)
    dimension_edit = _dimension_edit(layout, column, row)
    if dimension_edit is not None:
        start, end, replacement = dimension_edit
        # dimension 在 sheetData 之前，位置不受上面 splice 的影响。
        return _splice(new_raw, [(start, end, replacement)])
    return new_raw


def _dimension_edit(layout: _SheetLayout, column: int, row: int):
    """``<dimension ref="A1:C3"/>`` 被新格子撑大时同步改掉（存在才改）。"""
    if layout.dimension is None:
        return None
    start, tag_end, ref = layout.dimension
    match = _RANGE_RE.match(str(ref or "").strip())
    if not match:
        return None
    try:
        (c1, r1) = parse_ref(match.group(1))
        (c2, r2) = parse_ref(match.group(2)) if match.group(2) else (c1, r1)
    except OoxmlError:
        return None
    max_col = max(c2, column)
    max_row = max(r2, row)
    if (max_col, max_row) == (c2, r2):
        return None
    new_ref = f"{_column_letters(c1)}{r1}:{_column_letters(max_col)}{max_row}"
    tag = layout.raw[start:tag_end + 1]
    replaced = re.sub(rb'ref\s*=\s*"[^"]*"',
                      b'ref="' + new_ref.encode("ascii") + b'"', tag, count=1)
    if replaced == tag:
        return None
    return start, tag_end + 1, replaced


# ---------------------------------------------------------------- PPTX

def _slides(package: _Package) -> list:
    """→ ``[{index, part, notes_part}]``，顺序按 ``p:sldIdLst``（**不是**文件名）。"""
    rels = _relationships(package, _PRESENTATION_RELS, _PRESENTATION_PART)
    raw = package.read(_PRESENTATION_PART)
    if raw is None:
        raise OoxmlError(
            "这个包里没有演示文稿部件（ppt/presentation.xml），不是可读的幻灯片",
            code="pptx_no_presentation")
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise OoxmlError("演示文稿部件不是有效 XML（文件可能已损坏）",
                         code="pptx_corrupt_xml") from exc
    order: list = []
    listed = root.find(f"{{{PML}}}sldIdLst")
    for node in list(listed if listed is not None else []):
        if _local(node.tag) != "sldId":
            continue
        rel_id = ""
        for key, attr in node.attrib.items():
            if str(key).endswith("}id"):
                rel_id = str(attr)
                break
        part = rels.get(rel_id, ("", ""))[1]
        if part and part not in order:
            order.append(part)
    if not order:
        # 有些生成器不写 sldIdLst：退回按文件名数字序（仍然确定性）。
        order = sorted(
            (name for name in package.names
             if name.startswith("ppt/slides/") and name.endswith(".xml")),
            key=lambda name: int(re.sub(r"\D", "", posixpath.basename(name)) or 0))
    if not order:
        raise OoxmlError("这个演示文稿里一页幻灯片都没有",
                         code="pptx_no_slide")
    slides: list = []
    for index, part in enumerate(order, start=1):
        rels_part = f"{posixpath.dirname(part)}/_rels/{posixpath.basename(part)}.rels"
        slide_rels = _relationships(package, rels_part, part)
        notes = next((target for kind, target in slide_rels.values()
                      if kind.endswith("/notesSlide")), None)
        slides.append({"index": index, "part": part, "notes_part": notes})
    return slides


def list_slides(data, *, limit: int | None = PPTX_MAX_SLIDES) -> list:
    """列出幻灯片（按演示文稿里的真实顺序），带备注部件名。

    ``limit`` 是**列表**上限（默认 :data:`PPTX_MAX_SLIDES`），不是总数：总数要用
    :func:`slide_count` 单独取，否则"共 200 页"会把一份 300 页的稿子说成 200 页。
    """
    package = _Package(data, kind="pptx")
    try:
        _refuse_unsafe(package, editing=False)
        slides = _slides(package)
        return slides if limit is None else slides[:max(0, int(limit))]
    finally:
        package.close()


def slide_count(data) -> int:
    """这份演示文稿的**真实**页数（不受清单上限影响）。"""
    package = _Package(data, kind="pptx")
    try:
        _refuse_unsafe(package, editing=False)
        return len(_slides(package))
    finally:
        package.close()


def slide_headlines(data, *, limit: int | None = PPTX_MAX_SLIDES,
                    chars: int = 60) -> list:
    """清单用的逐页摘要：``[{"index", "first", "part", "error"}]``，整包只解析一次。

    为什么单独一个函数：清单要的是"每页第一行"，而 :func:`read_slide` 每次都会
    重新建 ``_Package`` 并重新解析 presentation/rels——200 页的稿子等于把同一个包
    解析 200 遍（实测 2.6 秒，纯 CPU）。这里开一次包，逐页只解压一个部件。

    **读不出来 ≠ 没有文字**（K4D-FIX）：部件缺失、XML 损坏都带 ``error`` 原样返回，
    由调用方逐页如实标注；只有"部件在、解析成功、确实没有文字"才是空页。
    """
    package = _Package(data, kind="pptx")
    try:
        _refuse_unsafe(package, editing=False)
        slides = _slides(package)
        chosen = slides if limit is None else slides[: max(0, int(limit))]
        out: list = []
        for index, item in enumerate(chosen, start=1):
            record = {"index": index, "part": str(item.get("part") or ""),
                      "first": "", "error": ""}
            raw = package.read(record["part"]) if record["part"] else None
            if raw is None:
                record["error"] = _code("pptx", "no_slide_part")
                out.append(record)
                continue
            try:
                text = _view_text(_part_paragraphs(raw, namespace=DML)).strip()
            except ElementTree.ParseError:
                record["error"] = _code("pptx", "corrupt_xml")
                out.append(record)
                continue
            first = text.splitlines()[0] if text else ""
            record["first"] = first[:chars]
            out.append(record)
        return out
    finally:
        package.close()


def _part_paragraphs(raw: bytes, *, namespace: str) -> list:
    """按段落收 ``<a:t>`` 的文字（``<a:tab>``/``<a:br>`` 保留成制表/换行）。"""
    root = ElementTree.fromstring(raw)
    paragraphs: list = []
    for para in root.iter():
        if _local(para.tag) != "p" or not str(para.tag).startswith("{" + namespace):
            continue
        chunks: list = []
        for node in para.iter():
            local = _local(node.tag)
            if local == "t":
                chunks.append(str(node.text or ""))
            elif local == "tab":
                chunks.append("\t")
            elif local in ("br", "cr"):
                chunks.append("\n")
        paragraphs.append("".join(chunks))
    return paragraphs


def _view_text(paragraphs) -> str:
    return "\n".join(text for text in paragraphs if text.strip())


def read_slide(data, index, *, include_notes: bool = True) -> SlideView:
    """读一页幻灯片的正文（和备注）。``index`` 是 1 起的真实顺序。"""
    package = _Package(data, kind="pptx")
    try:
        _refuse_unsafe(package, editing=False)
        slides = _slides(package)
        if not isinstance(index, int) or isinstance(index, bool) or not 1 <= index <= len(slides):
            raise OoxmlError(
                f"幻灯片页码超出范围：{index!r}（这份文件有 {len(slides)} 页）",
                code="pptx_bad_slide")
        chosen = slides[index - 1]
        raw = package.read(chosen["part"])
        if raw is None:
            raise OoxmlError(
                f"第 {index} 页的部件 {chosen['part']} 不在包里（文件已损坏）",
                code="pptx_no_slide_part")
        try:
            paragraphs = _part_paragraphs(raw, namespace=DML)
        except ElementTree.ParseError as exc:
            raise OoxmlError(
                f"第 {index} 页不是有效 XML（文件可能已损坏）",
                code="pptx_corrupt_xml") from exc
        notes = ""
        if include_notes and chosen["notes_part"]:
            notes_raw = package.read(chosen["notes_part"])
            if notes_raw:
                try:
                    notes = _view_text(_part_paragraphs(notes_raw, namespace=DML))
                except ElementTree.ParseError:
                    notes = "（备注部件损坏，没有读到）"
        return SlideView(index=index, part=chosen["part"], text=_view_text(paragraphs),
                         notes=notes, paragraphs=tuple(paragraphs))
    finally:
        package.close()


def slides_text(data, *, limit: int | None = None, max_chars: int = OOXML_READ_MAX_CHARS,
                include_notes: bool = True) -> tuple:
    """逐页正文的**批量**读取：``(pages, total, truncated)``。

    ``pages`` 是 ``[{"index", "text", "notes"}]``；``total`` 是这份演示文稿的**真实**
    页数（清单上限不影响它），``truncated`` 表示"没读完"（撞上 ``limit`` 页数或
    ``max_chars`` 字）。

    为什么要一个批量入口：``read_slide`` 每次调用都会重新建 ``_Package`` 并重新解析
    presentation/rels，一份 50 页的稿子等于把同一个包解 50 遍（实测见 B3 性能报告）。
    这里开**一次**包，逐页只解压一个部件——解析器、保护闸、页序全部复用上面那几个
    函数，没有第二套 PPTX 解析。

    读不出来的页（部件缺失、XML 损坏）**不静默跳过**：它在 ``text`` 里写着原因，
    调用方照原样带出去（"读不出来" ≠ "这一页没字"）。
    """
    package = _Package(data, kind="pptx")
    try:
        _refuse_unsafe(package, editing=False)
        slides = _slides(package)
        total = len(slides)
        wanted = total if limit is None else max(0, min(total, int(limit)))
        cap = max(0, int(max_chars))
        used = 0
        truncated = False
        pages: list = []
        for position, item in enumerate(slides[:wanted], start=1):
            tx.checkpoint('读取幻灯片正文时')
            record = {"index": position, "text": "", "notes": ""}
            raw = package.read(item["part"])
            if raw is None:
                record["text"] = f"（这一页的部件在包里找不到：{item['part']}）"
                pages.append(record)
                continue
            try:
                paragraphs = _part_paragraphs(raw, namespace=DML)
            except ElementTree.ParseError:
                record["text"] = "（这一页读不出来：XML 损坏）"
                pages.append(record)
                continue
            record["text"] = _view_text(paragraphs)
            if include_notes and item["notes_part"]:
                notes_raw = package.read(item["notes_part"])
                if notes_raw:
                    try:
                        record["notes"] = _view_text(
                            _part_paragraphs(notes_raw, namespace=DML))
                    except ElementTree.ParseError:
                        record["notes"] = ""
            used += len(record["text"]) + len(record["notes"]) + 16
            pages.append(record)
            if used >= cap:
                truncated = True
                break
        if wanted < total or len(pages) < total:
            truncated = True
        return pages, total, truncated
    finally:
        package.close()


def edit_slide_text(data, *, slide, old_text, new_text) -> OoxmlEdit:
    """在一页幻灯片里把唯一命中的文字换掉，其它页与部件逐字节保留。

    命中落在同一段内且只跨一个 ``<a:t>`` 时只改那个 run 的文字；跨多个 run 时把整段
    文字合并进第一个 run（保留它的 ``rPr``）并在 ``note`` 里如实说明——与 ``fs_edit``
    改 Word 正文同一套口径。
    """
    if not str(old_text or ""):
        raise OoxmlError("old_text 不能为空", code="pptx_no_match")
    if any(char in str(new_text) for char in ("\n", "\r", "\t")):
        raise OoxmlError(
            "new_text 里有换行或制表符：幻灯片里的换行是独立节点（a:br），"
            "直接写进文字片段会变成一行；请只改同一行内的文字，或分两次改",
            code="pptx_edit_control_char")
    package = _Package(data, kind="pptx")
    try:
        _refuse_unsafe(package, editing=True)
        package.ensure_repackable()
        slides = _slides(package)
        if not isinstance(slide, int) or isinstance(slide, bool) or not 1 <= slide <= len(slides):
            raise OoxmlError(
                f"幻灯片页码超出范围：{slide!r}（这份文件有 {len(slides)} 页）",
                code="pptx_bad_slide")
        chosen = slides[slide - 1]
        raw = package.read(chosen["part"])
        if raw is None:
            raise OoxmlError(
                f"第 {slide} 页的部件不在包里（文件已损坏）", code="pptx_no_slide_part")
        new_part, before, after, merged = _replace_in_part(raw, old_text, new_text)
        new_data = _rewrite_parts(data, {chosen["part"]: new_part})
        _verify_package(data, new_data, chosen["part"])
        note = ""
        if merged:
            note = ("这段文字原本由多个 run 拼成，已合并进第一个 run（保留它的格式），"
                    "该段其余 run 的文字已清空")
        return OoxmlEdit(data=new_data, part=chosen["part"],
                         before=before, after=after, note=note)
    finally:
        package.close()


def _replace_in_part(raw: bytes, old_text: str, new_text: str) -> tuple:
    """在 DrawingML 部件里做一次唯一命中的段落内替换（字节 splice）。"""
    paragraphs = _scan_paragraphs(raw)
    texts = [(text, len(text) - len(text.lstrip())) for text in paragraphs]
    hits: list = []
    for index, (text, lead) in enumerate(texts):
        body = text[lead:]
        position = 0
        while True:
            found = body.find(old_text, position)
            if found < 0:
                break
            hits.append((index, lead + found))
            position = found + 1
    if not hits:
        raise OoxmlError(
            "这一页里没有找到要替换的文字（先读一遍这一页，按读到的原文给 old_text）",
            code="pptx_no_match")
    if len(hits) > 1:
        raise OoxmlError(
            f"要替换的文字在这一页里出现了 {len(hits)} 次，请给出更长的上下文让它唯一",
            code="pptx_ambiguous_edit")
    index, start = hits[0]
    end = start + len(old_text)
    segments = _paragraph_segments(raw, index)
    touched = [item for item in segments if item.start < end and item.end > start]
    if not touched:
        raise OoxmlError("定位到的文字没有落在任何文字片段上，没有改",
                         code="pptx_edit_verify_failed")
    if any(not item.is_run for item in touched):
        # 命中跨过硬换行/制表符：它们是独立节点（a:br / a:tab），改写只能整段拒绝。
        raise OoxmlError(
            "要替换的文字跨过了硬换行或制表符（a:br / a:tab）：请只给它同一行内的连续"
            "文字（这些位置本工具不拆节点，也不伪造一个能改的样子）",
            code="pptx_complex_range")
    paragraph_text = texts[index][0]
    after_text = paragraph_text[:start] + new_text + paragraph_text[end:]
    merged = len(touched) > 1
    edits: list = []
    if merged:
        # 声明的合并策略**真正执行**：第一个 run 拿「前文 + 新文字 + 后文」，
        # 其余被命中的 run 文字清空——否则那些 run 的文字会重复留在段落里。
        first, last = touched[0], touched[-1]
        merged_text = (first.text[:start - first.start] + new_text
                       + last.text[end - last.start:])
        edits.append((first.text_start, first.text_end, _xml_text(merged_text)))
        for item in touched[1:]:
            edits.append((item.text_start, item.text_end, b""))
    else:
        first = touched[0]
        local_start = start - first.start
        local_end = end - first.start
        run_text = first.text[:local_start] + new_text + first.text[local_end:]
        edits.append((first.text_start, first.text_end, _xml_text(run_text)))
    new_raw = _splice(raw, edits)
    try:
        verified = _scan_paragraphs(new_raw)
    except ElementTree.ParseError as exc:
        raise OoxmlError("改写后的幻灯片不是有效 XML，没有写入（文件保持原样）",
                         code="pptx_edit_verify_failed") from exc
    if index >= len(verified) or verified[index].strip() != after_text.strip():
        raise OoxmlError("改写后的文字和预期不一致，没有写入（文件保持原样）",
                         code="pptx_edit_verify_failed")
    return new_raw, paragraph_text.strip(), after_text.strip(), merged


@dataclass
class _Segment:
    """段内文字模型：一个 ``<a:t>`` 或一个标记（``a:br`` / ``a:tab`` / ``a:cr``）。

    ``start`` / ``end`` 是**段内字符坐标**（标记也占字符位置：``
``/``	`` 各一个），
    与 ``_scan_paragraphs`` 的段落文字坐标**完全一致**——两套坐标各算一遍就是"硬换行
    之后的文字定位偏一位"的根源。``text_start`` / ``text_end`` 是文字在 XML 字节里的
    区间；标记没有自己的文字节点，所以是 ``-1``，改写时只能整段拒绝。
    """

    text: str = ""
    start: int = -1
    end: int = -1
    text_start: int = -1
    text_end: int = -1
    is_run: bool = True


def _scan_paragraphs(raw: bytes) -> list:
    """段落文字列表（与 ``_part_paragraphs`` 同一口径，但按 XML 字节顺序收）。"""
    parser = expat.ParserCreate(namespace_separator=_NS_SEP)
    paragraphs: list = []
    stack: list = []
    state: dict = {"run": None}

    def start_element(name, attrs):
        namespace, local = _split_name(name)
        if namespace != DML:
            return
        if local == "p":
            items: list = []
            stack.append(items)
            paragraphs.append(items)
        elif local == "t":
            chunks: list = []
            state["run"] = chunks
            if stack:
                stack[-1].append(chunks)
        elif local in ("tab", "br", "cr"):
            if stack:
                stack[-1].append(["\t" if local == "tab" else "\n"])

    def character_data(data):
        chunks = state["run"]
        if chunks is not None:
            chunks.append(str(data or ""))

    def end_element(name):
        namespace, local = _split_name(name)
        if namespace == DML and local == "t":
            state["run"] = None

    parser.StartElementHandler = start_element
    parser.CharacterDataHandler = character_data
    parser.EndElementHandler = end_element
    try:
        parser.Parse(raw, True)
    except expat.ExpatError as exc:
        raise OoxmlError("幻灯片 XML 不是有效的 XML（文件可能已损坏）",
                         code="pptx_corrupt_xml") from exc
    return ["".join("".join(chunk) for chunk in items) for items in paragraphs]


def _paragraph_segments(raw: bytes, index: int) -> list:
    """第 ``index`` 段的段内模型：``<a:t>`` 与 ``a:br``/``a:tab`` 标记放进同一套坐标。"""
    parser = expat.ParserCreate(namespace_separator=_NS_SEP)
    paragraphs: list = []
    stack: list = []
    state: dict = {"run": None}

    def start_element(name, attrs):
        namespace, local = _split_name(name)
        if namespace != DML:
            return
        if local == "p":
            items: list = []
            stack.append(items)
            paragraphs.append(items)
        elif local == "t":
            position = parser.CurrentByteIndex
            tag_end = _tag_end(raw, position)
            segment = _Segment(text_start=tag_end + 1,
                               text_end=tag_end + 1 if raw[tag_end - 1:tag_end] == b"/" else -1)
            state["run"] = segment
            if stack:
                stack[-1].append(segment)
        elif local in ("tab", "br", "cr") and stack:
            stack[-1].append(_Segment(text="\t" if local == "tab" else "\n",
                                       is_run=False))

    def character_data(data):
        segment = state["run"]
        if segment is not None:
            segment.text += str(data or "")

    def end_element(name):
        namespace, local = _split_name(name)
        if namespace != DML:
            return
        if local == "t":
            segment = state["run"]
            position = parser.CurrentByteIndex
            if segment is not None and raw[position:position + 2] == b"</":
                segment.text_end = position
            state["run"] = None

    parser.StartElementHandler = start_element
    parser.CharacterDataHandler = character_data
    parser.EndElementHandler = end_element
    try:
        parser.Parse(raw, True)
    except expat.ExpatError as exc:
        raise OoxmlError("幻灯片 XML 不是有效的 XML（文件可能已损坏）",
                         code="pptx_corrupt_xml") from exc
    if index >= len(paragraphs):
        raise OoxmlError("定位到的段落不在这一页里，没有改", code="pptx_edit_verify_failed")
    segments = paragraphs[index]
    cursor = 0
    for segment in segments:
        segment.text = segment.text or ""
        segment.start = cursor
        segment.end = cursor + len(segment.text)
        cursor = segment.end
        if segment.is_run and segment.text_end < segment.text_start:
            segment.text_end = segment.text_start
    return segments


# ---------------------------------------------------------------- 工具面

def office_tools(root=None, roots=(), *, trust=None, confirmer=None,
                 record_dir="") -> list:
    """`fs_office_edit`：表格单元格 / 幻灯片文字的定点改写（限工作区）。

    ``trust`` / ``confirmer`` / ``record_dir`` 是写授权的三个注入面（与
    `agent_write.write_tools` 同一份实现）：改单元格／改幻灯片文字就是**覆盖用户已有
    的文件内容**，所以与 `fs_edit` 同属 `overwrite`，要过同一个授权层。
    """
    from .agent_write import (
        _source_token,
        _workspace_root,
        _write_file,
        _write_lock_for,
        authorize_write_tools,
        resolve_workspace_path,
    )

    workspace = _workspace_root(root)

    def edit(args: dict) -> ToolOutcome:
        target = resolve_workspace_path(args.get("path"), workspace)
        kind = suffix_kind(target)
        if str(target.suffix or "").lower() == ".pdf":
            raise ToolError(
                "PDF 不支持原地编辑：重建整份对象结构才安全，而栅格化重打印会把可选择文字"
                "变成图片（那是冒充原文编辑）。要改内容请改源文件再重新导出；"
                "这份 PDF 没有写入任何字节", code="pdf_edit_unsupported")
        if not kind:
            raise ToolError(
                "这个工具只改 .xlsx/.xlsm（单元格）和 .pptx（幻灯片文字），"
                "Word 文档请用 fs_edit，PDF 不支持编辑",
                code="office_unsupported_format")
        status = (f"📝 正在修改：{target.name}",)
        tx.checkpoint('修改 Office 文档之前')
        with _write_lock_for(target):
            token = _source_token(target)
            if kind == "docx":
                return _edit_docx(target, args, workspace, token)
            data = _read_office_bytes(target)
            if kind == "xlsx":
                if not str(args.get("cell") or "").strip():
                    raise ToolError(
                        "改表格要给出 sheet（可选）与 cell（如 B2），以及 value",
                        code="office_missing_cell")
                try:
                    result = edit_cell(
                        data, sheet=args.get("sheet"), cell=str(args.get("cell")),
                        value=args.get("value"), kind=str(args.get("kind") or "auto"))
                except OoxmlError as exc:
                    raise ToolError(str(exc), code=exc.code) from exc
                body = (
                    f"已修改表格单元格：{target}"
                    f"（工作表「{_sheet_label(args.get('sheet'))}」· {str(args.get('cell')).strip()}）\n"
                    f"改前：{result.before or '（空）'}\n改后：{result.after}\n"
                    f"只改了这一个部件：{result.part}；"
                    "其它部件（样式/共享字符串/图片/关系/宏）字节未变")
                detail = f"单元格 {str(args.get('cell')).strip()} 已改"
            else:
                if not str(args.get("old_text") or ""):
                    raise ToolError("改幻灯片要给出 slide 与 old_text/new_text",
                                    code="office_missing_text")
                try:
                    slide_index = int(args.get("slide"))
                except (TypeError, ValueError):
                    raise ToolError("slide 必须是 1 起的整数页码", code="pptx_bad_slide") from None
                try:
                    result = edit_slide_text(
                        data, slide=slide_index, old_text=str(args.get("old_text") or ""),
                        new_text=str(args.get("new_text") or ""))
                except OoxmlError as exc:
                    raise ToolError(str(exc), code=exc.code) from exc
                body = (f"已修改幻灯片第 {slide_index} 页：{target.name}\n"
                        f"改前：{_clip(result.before, 100)}\n改后：{_clip(result.after, 100)}\n"
                        f"只改了这一个部件：{result.part}；版式/媒体/备注/关系未变")
                detail = f"第 {slide_index} 页文字已改"
            if result.note:
                body += f"\n{result.note}"
            backup = _write_file(target, result.data, workspace, expected=token)
            if backup is not None:
                body += f"\n原文件备份：{backup}"
        return ToolOutcome(body, True, status, detail=detail)

    tools = [
        ToolSpec(
            "fs_office_edit",
            "在**工作区里**定点修改 Office 文档的内容（只改文字/单元格，版式与其它部件原样保留）："
            "① Excel（.xlsx/.xlsm）：给 sheet（省略=第一个工作表）、cell（如 B2）、"
            "value，可选 kind=auto/text/number/formula/bool（auto 时以 = 开头当公式、"
            "纯数字当数字、其余当文本）；② PowerPoint（.pptx）：给 slide（1 起的页码）、"
            "old_text（这一页里必须唯一）、new_text。"
            "Word 文档用 fs_edit（同样只改文字）。PDF **不支持编辑**（不栅格化冒充原文）。"
            "加密、带数字签名、受保护的文件一律拒绝；.xlsm 只有确认宏部件原样保留才保存。"
            "每次修改都会先备份到 .feiyu-backup，可以用 fs_undo 撤回。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内的 .xlsx/.xlsm/.pptx 路径"},
                    "sheet": {"type": "string",
                              "description": "可选，工作表名（省略=第一个工作表）"},
                    "cell": {"type": "string", "description": "表格单元格引用，如 B2"},
                    "value": {"type": ["string", "number", "boolean"],
                              "description": "要写进单元格的值（文本/数字/公式）"},
                    "kind": {"type": "string",
                             "description": "可选，auto/text/number/formula/bool（默认 auto）"},
                    "slide": {"type": "integer",
                              "description": "幻灯片的 1 起页码（改 .pptx 时必填）"},
                    "old_text": {"type": "string",
                                 "description": "要替换的原文（在指定页里必须唯一）"},
                    "new_text": {"type": "string", "description": "替换后的新文字"},
                },
                "required": ["path"],
            },
            edit,
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_OFFICE_TIMEOUT_S,
            # 改单元格/改幻灯片 = 覆盖用户 Office 文件里已有的内容。
            read_only=False, destructive=True,
            # 9A4c：改完之后那份 Office 文件必须还在盘上（它是原地改写，不是另存）。
            artifact_arg="path", artifact_base=workspace,
        ),
    ]
    return authorize_write_tools(tools, workspace=workspace, trust=trust,
                                 confirmer=confirmer, record_dir=record_dir)


def _sheet_label(name) -> str:
    return str(name).strip() if str(name or "").strip() else "第一个工作表"


def _clip(text, limit: int) -> str:
    value = str(text or "")
    return value if len(value) <= limit else value[:limit] + "…"


def _read_office_bytes(target) -> bytes:
    """整份包读进内存（上限在读之前就查，不把超大文件拉进内存）。"""
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise ToolError(f"读取失败（{type(exc).__name__}）", code="fs_not_found") from exc
    if size > OOXML_MAX_BYTES:
        raise ToolError(
            f"文件超过 {OOXML_MAX_BYTES // (1024 * 1024)}MB，没有处理",
            code="office_too_large")
    try:
        with open(target, "rb") as handle:
            return handle.read(OOXML_MAX_BYTES + 1)
    except OSError as exc:
        raise ToolError(f"读取失败（{type(exc).__name__}）", code="fs_not_found") from exc


def _edit_docx(target, args: dict, workspace, token=None) -> ToolOutcome:
    """Word 文档走既有 `docx_edit`（不在这里重写一套 docx 字节编辑）。"""
    from .agent_write import _read_docx_bytes, _write_file

    old_text = str(args.get("old_text") or "")
    new_text = str(args.get("new_text") or "")
    if not old_text:
        raise ToolError("改 Word 文档要给出 old_text / new_text", code="office_missing_text")
    tx.checkpoint('修改 Word 正文之前')
    data = _read_docx_bytes(target)
    try:
        result = docx_edit.replace_docx_text(data, old_text, new_text)
    except docx_edit.DocxEditError as exc:
        raise ToolError(str(exc), code=exc.code) from exc
    backup = _write_file(target, result.data, workspace, expected=token)
    body = (f"已修改 Word 正文：{target.name}\n"
            f"改前：{_clip(result.before_text, 100)}\n改后：{_clip(result.after_text, 100)}\n"
            f"样式/图片/表格结构没动")
    if result.merge_note:
        body += f"\n{result.merge_note}"
    if backup is not None:
        body += f"\n原文件备份：{backup}"
    return ToolOutcome(body, True, (f"✂️ 正在编辑：{target.name}",),
                       detail="Word 正文已改")


__all__ = [
    "CellValue",
    "OOXML_MAX_BYTES",
    "OOXML_SUFFIXES",
    "OoxmlEdit",
    "OoxmlError",
    "PPTX_SUFFIXES",
    "PackageFacts",
    "SHEET_MAX_CELLS",
    "SheetView",
    "SlideView",
    "XLSX_SUFFIXES",
    "edit_cell",
    "edit_slide_text",
    "is_office_path",
    "list_sheets",
    "list_slides",
    "office_tools",
    "package_facts",
    "parse_range",
    "parse_ref",
    "read_sheet",
    "read_slide",
    "slides_text",
    "suffix_kind",
]
