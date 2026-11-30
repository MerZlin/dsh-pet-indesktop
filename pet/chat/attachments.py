# -*- coding: utf-8 -*-
"""聊天附件接入：上限口径、纯校验与剪贴板临时物化。

从 `pet/chat/widgets.py` 拆出的唯一归属地（4.5.0 C 线）：

- 预算常量（`MAX_*`）是附件链的**单一**口径——发送侧（`pet/chat/attachment_tray.py`
  的 `AttachmentTray.attachment_prompt` / `image_payloads`，聊天窗与助手面板共用）
  与校验侧共用，不允许各留一份；纯文本与 `.docx` 正文共用同一个字符预算；
- `validate_attachment_additions` 及其判定助手是**纯函数**：只读磁盘元信息，
  不碰任何控件、不弹任何提示（警告文案由调用方决定怎么呈现）；
- 剪贴板缓存（`paste-*.png`）是"附件链只认路径"这条不变量在粘贴入口的落地：
  内存图先落成临时文件，归属纪律只收我们自己的文件。

本模块不 import 任何 Qt 控件类（只用 `QImage` / `QPixmap` 做 mime 形态归一），
所以 attach 之外的纯逻辑可以在没有窗口的环境里断言。
"""

from __future__ import annotations

import logging
import mimetypes
import tempfile
import time
import zipfile
import zlib
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree

from PySide6.QtGui import QImage, QPixmap

from .attachment_archive import (
    ARCHIVE_EXTENSIONS,
    ArchiveError,
    archive_kind,
    archive_text,
    unsupported_reason,
)
from .. import video_input

# 附件上限（与发送逻辑共用，超限时明确提示而非静默跳过）
MAX_ATTACHMENTS = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024          # 单张图片 10MB 上限
MAX_IMAGE_TOTAL_BYTES = 20 * 1024 * 1024     # 图片总大小 20MB 上限
MAX_TEXT_TOTAL_CHARS = 200_000               # 文本总长 20 万字符上限
MAX_DOCX_BYTES = 20 * 1024 * 1024            # 单个 .docx 20MB 上限
#: 单份**文档**附件（表格/幻灯片/PDF）的字节上限。与 `ooxml_edit.OOXML_MAX_BYTES`
#: 同一量级：超过这个尺寸连读都不读，明确说原因（解析前先量大小，别让 GUI 线程去读 200MB）。
MAX_DOCUMENT_BYTES = 40 * 1024 * 1024
#: 单份**压缩包**附件的字节上限。与文档同一量级：添加阶段只 `stat` 这一个数，
#: 打开压缩包发生在发送时（那里另有成员数/总大小/单成员/扫描四条上限）。
MAX_ARCHIVE_BYTES = 40 * 1024 * 1024
#: 单份**文本**附件的字节读取上限。按"每个字符最多 4 字节"（UTF-8/GB18030/UTF-16
#: 里最宽的形态）算出来的，超过它的文件本来也塞不满 20 万字符的预算。
MAX_TEXT_FILE_BYTES = 4 * MAX_TEXT_TOTAL_CHARS
#: 解压后的正文 XML 上限：既防压缩炸弹，也把 GUI 线程里的最坏解析时间压住。
#: 实测 12 MiB 富节点 XML 要 650 ms（不可接受）；4 MiB 约 200 ms 以内，
#: 而常见简历/报告正文远小于这个量级。
MAX_DOCX_XML_BYTES = 4 * 1024 * 1024
TEXT_EXTENSIONS = {".txt", ".md", ".json", ".csv", ".py", ".log", ".yaml", ".yml", ".xml"}
DOCX_EXTENSIONS = {".docx"}
#: 表格 / 幻灯片 / PDF（B3）：解析**复用** `fs_structured` 里已有的实现，
#: 本模块只负责"接不接受"与"把正文拼进请求"。
XLSX_EXTENSIONS = frozenset({".xlsx", ".xlsm"})
PPTX_EXTENSIONS = frozenset({".pptx", ".pptm"})
PDF_EXTENSIONS = frozenset({".pdf"})
DOCUMENT_EXTENSIONS = frozenset(XLSX_EXTENSIONS | PPTX_EXTENSIONS | PDF_EXTENSIONS)
#: 图片后缀（**只为文件选择器**声明一次：判定仍走 mime，见 `attachment_is_image`）。
#: 选择器的可选项由这两张表派生（`dialog_filter`），不许再抄一份字面量清单。
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})


#: Word 正文 XML 的命名空间：Transitional（Word 默认）与 Strict 两种规范都收。
_WORD_NAMESPACES = (
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
)
_DOCX_DOCUMENT_PART = "word/document.xml"


class AttachmentContentError(ValueError):
    """附件内容读不出来时抛这个（消息直接给用户看，不暴露内部路径/栈）。"""

#: 粘贴/拖拽进来的内存图落盘处（系统临时目录下；附件链只认路径，图必须先有路径）。
CLIPBOARD_IMAGE_DIR = "dsh-pet-chat-clipboard"
#: 剪贴板缓存的懒清扫阈值：超过一天没人引用的 paste-*.png 在下次落盘时清掉。
CLIPBOARD_IMAGE_MAX_AGE_S = 24 * 3600


def attachment_is_image(path: Path) -> bool:
    mime = mimetypes.guess_type(path.name)[0] or ""
    return mime.startswith("image/")


def attachment_is_text(path: Path) -> bool:
    return path.suffix.lower() in TEXT_EXTENSIONS


def attachment_is_docx(path: Path) -> bool:
    return path.suffix.lower() in DOCX_EXTENSIONS


def attachment_is_document(path: Path) -> bool:
    """表格 / 幻灯片 / PDF（正文由 `fs_structured.document_text` 取）。"""
    return path.suffix.lower() in DOCUMENT_EXTENSIONS


def attachment_is_archive(path: Path) -> bool:
    """压缩包（`.zip` / `.tar` / `.tar.gz` / `.tgz` / `.gz`）：正文由
    `attachment_archive.archive_text` 在**发送时**取，添加阶段只量大小。"""
    return archive_kind(path) in ("zip", "tar", "tar.gz", "gz")


def attachment_kind_label(path) -> str:
    """一枚附件的类型说法：「图片 / Word 文档 / PDF 文档 / 表格 / 幻灯片 / 压缩包 / 文本 / 文件」。

    2026-11-11 D3.3：芯片的元信息旧版写 `PY · 40 B`（后缀大写 + 字节数）——开发者口吻，
    而且后缀本来就写在文件名里，重复一遍等于没说话。判据复用上面那几个
    `attachment_is_*`，所以这张表不会与接受面各说一套。
    """
    target = Path(path)
    suffix = target.suffix.lower()
    if attachment_is_image(target):
        return "图片"
    if suffix in DOCX_EXTENSIONS:
        return "Word 文档"
    if suffix in PDF_EXTENSIONS:
        return "PDF 文档"
    if suffix in XLSX_EXTENSIONS:
        return "表格"
    if suffix in PPTX_EXTENSIONS:
        return "幻灯片"
    if attachment_is_archive(target):
        return "压缩包"
    if suffix in TEXT_EXTENSIONS:
        return "文本"
    return "文件"


def attachment_suffix_is_supported(suffix: str) -> bool:
    """这个**后缀**会不会被接受（选择器与校验共用这一条判定）。"""
    text = str(suffix or "").lower()
    if not text.startswith("."):
        return False
    return (text in TEXT_EXTENSIONS or text in DOCX_EXTENSIONS
            or text in DOCUMENT_EXTENSIONS or text in ARCHIVE_EXTENSIONS
            or _suffix_is_image(text))


def _suffix_is_image(suffix: str) -> bool:
    mime = mimetypes.guess_type("probe" + suffix)[0] or ""
    return mime.startswith("image/")


def attachment_is_supported(path: Path) -> bool:
    return (attachment_is_image(path) or attachment_is_text(path)
            or attachment_is_docx(path) or attachment_is_document(path)
            or attachment_is_archive(path))


def dialog_filter() -> str:
    """文件选择器的过滤串——**由接受面派生**，不是第二份字面量清单。

    用户反复反馈的另一半是"选择器里根本看不到我想发的文件"。可选项等于
    「我们声明过的后缀里真正会被接受的那些」，所以加一种格式只改上面那几张表，
    选择器与校验不可能各说一套。
    """
    declared = (IMAGE_EXTENSIONS | frozenset(TEXT_EXTENSIONS)
                | frozenset(DOCX_EXTENSIONS) | DOCUMENT_EXTENSIONS | ARCHIVE_EXTENSIONS)
    # 文本 → Word → 表格/幻灯片/PDF → 压缩包 → 图片：与用户的直觉顺序一致
    # （也是"最常发什么"）。
    order = (frozenset(TEXT_EXTENSIONS), frozenset(DOCX_EXTENSIONS),
             DOCUMENT_EXTENSIONS, ARCHIVE_EXTENSIONS, IMAGE_EXTENSIONS)
    seen: list = []
    for group in order:
        for suffix in sorted(group):
            if suffix in declared and attachment_suffix_is_supported(suffix):
                if suffix not in seen:
                    seen.append(suffix)
    patterns = " ".join(f"*{suffix}" for suffix in seen)
    return f"支持的文件 ({patterns});;所有文件 (*)"



def _docx_limit(max_chars) -> int:
    try:
        return max(0, int(max_chars))
    except (TypeError, ValueError):
        return MAX_TEXT_TOTAL_CHARS


@lru_cache(maxsize=MAX_ATTACHMENTS * 2)
def _extract_docx_cached(path_text: str, mtime_ns: int, size: int, limit: int) -> tuple[str, bool]:
    """按（路径, mtime, 大小, 预算）缓存一次提取。

    容量至少覆盖一批附件的两倍，校验与发送同批 10 个 Word 时不会互相淘汰。
    正常保存会换 mtime/size；同尺寸且刻意保留时间戳的替换无法被这个键识别。
    """
    return _extract_docx_uncached(Path(path_text), limit, mtime_ns=mtime_ns, size=size)


def extract_docx_text(path: Path, max_chars: int = MAX_TEXT_TOTAL_CHARS) -> tuple[str, bool]:
    """从 `.docx` 的正文 XML 流式提取纯文本，返回 (文本, 是否截断)。

    只读 `word/document.xml`，不执行宏、不解压附件里的其它部件。用 `iterparse`
    边走边收，并在**确实还有后续正文**时才提前停止；"刚好等于预算"的文档不会被
    误报为截断。Transitional 与 Strict 两种 WordprocessingML 命名空间都支持；
    `w:tab`、`w:br`、`w:cr` 会保留为制表/换行。

    Word 的加密文档实际不是 ZIP（是 OLE 复合文档），这里会按"不是有效的 .docx"
    明确拒绝；损坏、缺正文、空正文也各有原因，不返回空字符串冒充读过。
    同一文件在添加校验与发送取材之间只解析一次（按 mtime/size/预算缓存）。
    """
    limit = _docx_limit(max_chars)
    try:
        stat = Path(path).stat()
    except OSError as exc:
        raise AttachmentContentError(
            f"读不了：{exc.strerror or '文件不存在'}") from exc
    return _extract_docx_cached(
        str(Path(path).resolve()), int(stat.st_mtime_ns), int(stat.st_size), limit)


def _extract_docx_uncached(
    path: Path, limit: int, *, mtime_ns: int = 0, size: int = 0
) -> tuple[str, bool]:
    del mtime_ns  # 只参与缓存键
    if size > MAX_DOCX_BYTES:
        raise AttachmentContentError("Word 文件超过 20MB，暂时读不了")
    paragraphs: list[str] = []
    buffer: list[str] = []
    used = 0
    truncated = False
    saw_text = False
    try:
        with zipfile.ZipFile(path) as archive:
            try:
                info = archive.getinfo(_DOCX_DOCUMENT_PART)
            except KeyError as exc:
                raise AttachmentContentError("文件里没有正文（可能已损坏）") from exc
            if info.file_size > MAX_DOCX_XML_BYTES:
                raise AttachmentContentError("正文过大，暂时读不了")
            with archive.open(info) as stream:
                for _event, elem in ElementTree.iterparse(stream, events=("end",)):
                    tag = str(elem.tag)
                    local = tag.rsplit("}", 1)[-1]
                    namespace = tag[1:].split("}", 1)[0] if tag.startswith("{") else ""
                    if namespace not in _WORD_NAMESPACES:
                        continue
                    if local == "t":
                        buffer.append(elem.text or "")
                    elif local == "tab":
                        buffer.append("\t")
                    elif local in ("br", "cr"):
                        buffer.append("\n")
                    elif local == "p":
                        text = "".join(buffer).strip()
                        buffer.clear()
                        elem.clear()
                        if not text:
                            continue
                        saw_text = True
                        separator = 1 if paragraphs else 0
                        if used + separator + len(text) > limit:
                            room = max(0, limit - used - separator)
                            if room:
                                paragraphs.append(text[:room])
                            truncated = True
                            break
                        paragraphs.append(text)
                        used += separator + len(text)
    except AttachmentContentError:
        raise
    except (OSError, EOFError, zipfile.BadZipFile, zipfile.LargeZipFile,
            RuntimeError, NotImplementedError, zlib.error, LookupError,
            UnicodeError, ValueError, ElementTree.ParseError) as exc:
        raise AttachmentContentError(
            "读不出来：文件损坏、已加密或不是有效的 .docx") from exc

    if not saw_text:
        raise AttachmentContentError("没有可读取的正文")
    return "\n".join(paragraphs), truncated


# ---------------------------------------------------------------- 文本 / 文档正文

def decode_text_prefix(payload: bytes, *, more_bytes: bool) -> tuple:
    """按 `fs_structured.decode_bytes` 的口径解码附件文本（可预测解码，不替换）。

    ``more_bytes=True`` 表示"我们只读了前缀，后面还有"，此时末尾可能截在半个多字节
    字符上：**只在这种情况下**把它当作可修的截断，最多回退 3 字节重试。真的认不出的
    编码（``fs_decode``）与二进制（``fs_binary``）一律照实报，不做任何猜测。

    **为什么回退要先试 UTF-8（2026-10-31 实机发现）**：一份 1.1 MB 的 UTF-8 日志按
    ``MAX_TEXT_FILE_BYTES`` 截断时正好切在「服」的第三个字节上，UTF-8 严格解码失败，
    而 GB18030 **几乎什么都收**——于是整份内容按 GB18030 解成了一片乱码
    （「服务器日志行」→「鏈嶅姟鍣ㄦ棩蹇」），而且不报错。修法：有前缀截断时先在
    trim 0..3 里找**能按 UTF-8 解**的那一份；找到了就用它；四个都不行才回到
    ``decode_bytes`` 的候选顺序（那才是真的 GB18030 文件）。
    """
    from . import fs_structured as fsx

    first_success = None
    last: Exception | None = None
    for trim in range(4 if more_bytes else 1):
        chunk = payload[:len(payload) - trim] if trim else payload
        try:
            text, meta = fsx.decode_bytes(chunk)
        except fsx.StructuredError as exc:
            last = exc
            if not more_bytes or exc.code != "fs_decode":
                raise AttachmentContentError(str(exc)) from exc
            continue
        if not more_bytes or str(meta.encoding).startswith("utf-8"):
            return text, meta
        if first_success is None:
            # 可能是真的 GB18030/UTF-16 文件：先留着，万一四个 trim 都不是 UTF-8
            first_success = (text, meta)
    if first_success is not None:
        return first_success
    raise AttachmentContentError(str(last) if last is not None else "读不出来") from last


def read_text_attachment(path: Path, max_chars: int = MAX_TEXT_TOTAL_CHARS) -> tuple[str, bool]:
    """读一份**文本**附件的正文 → ``(文本, 是否截断)``。读不懂就抛（不替换）。

    编码口径与工具侧**同一份**（`fs_structured.decode_bytes`）：UTF-8 / UTF-8 BOM /
    UTF-16 BOM / GB18030 逐个认，认不出明确报错——**绝不用 U+FFFD 顶上**。旧实现固定
    ``errors="replace"``，一份 GB18030 或 UTF-16 的文本会被读成一片替换字符，模型照着
    乱码说话，用户还以为文件坏了。

    有界：最多读 ``max_chars * 4`` 字节（受支持编码里 4 字节至少能出一个字符），
    再按 ``max_chars`` 切。截断与否如实返回，调用方负责把它说出来。
    """
    limit = max(1, int(max_chars))
    cap = min(MAX_TEXT_FILE_BYTES, limit * 4)
    try:
        with open(Path(path), "rb") as handle:
            data = handle.read(cap + 4)
    except OSError as exc:
        raise AttachmentContentError(
            f"读不了：{_read_error_text(exc, path)}") from exc
    more_bytes = len(data) > cap
    payload = data[:cap] if more_bytes else data
    text, _meta = decode_text_prefix(payload, more_bytes=more_bytes)
    truncated = more_bytes or len(text) > limit
    return text[:limit], truncated


def _read_error_text(exc: OSError, path) -> str:
    """读盘失败的人话原因：**占用 / 权限 / 不存在必须分开**。

    复用 `fs_structured._os_read_error` 的那一条判定（那里的探针与普通读取用同样的
    共享条件，所以"别人正在读"不会被误判成"别人正在写"）。旧实现在这里直接抛
    `exc.strerror`，于是被 Excel 开着的表格会得到「读不了：Permission denied」——
    用户以为是自己没权限。
    """
    from . import fs_structured as fsx

    helper = getattr(fsx, "os_read_error", None)
    if helper is None:                                  # 理论上不会发生
        return exc.strerror or exc.__class__.__name__
    return str(helper(exc, Path(str(path))))


def extract_archive_text(path: Path, max_chars: int = MAX_TEXT_TOTAL_CHARS) -> tuple[str, bool]:
    """压缩包附件 → ``(正文, 是否截断)``；读不了抛 `AttachmentContentError`。

    正文由 `attachment_archive.archive_text` 拼（成员清单 + 各成员正文 + 为什么某些
    成员没有正文），这里只加一句"被截断了"，让模型和用户都知道手上不是全份。
    """
    limit = max(0, int(max_chars))
    try:
        text, truncated = archive_text(path, max_chars=limit)
    except ArchiveError as exc:
        raise AttachmentContentError(str(exc)) from exc
    if truncated:
        text += "\n（已截断：这份压缩包没有整份带进上下文，上面写了为什么）"
    return text, bool(truncated)


def extract_document_text(path: Path, max_chars: int = MAX_TEXT_TOTAL_CHARS) -> tuple[str, bool]:
    """表格 / 幻灯片 / PDF 附件 → ``(文本, 是否截断)``；读不了抛 `AttachmentContentError`。

    解析**全部复用** `fs_structured.document_text`（也就是 `ooxml_edit` / `pdf_document`
    里既有的那几份实现），本函数只做两件事：把 ``StructuredError`` 翻成给用户看的
    `AttachmentContentError`，以及把**为什么被截断**写进正文——用户看到的不能只是
    半份内容，他得知道这是截断，而不是"文件就这么长"。
    """
    from . import fs_structured as fsx

    limit = max(0, int(max_chars))
    try:
        view = fsx.document_text(path, max_chars=limit)
    except fsx.StructuredError as exc:
        raise AttachmentContentError(str(exc)) from exc
    text = view.text
    if view.truncated:
        detail = str(view.note or "").strip() or "内容超过单次读取上限"
        text += f"\n（已截断：{detail}；这份文件没有整份带进上下文）"
    return text, bool(view.truncated)


def attachment_file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def format_file_size(size: int) -> str:
    """附件大小的人话写法（1023 B / 2.0 KB / 3.4 MB）。"""
    try:
        value = max(0, int(size))
    except (TypeError, ValueError):
        value = 0
    if value < 1024:
        return f"{value} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.1f} KB"
    return f"{value / (1024 * 1024):.1f} MB"


def attachment_text_chars(path: Path) -> int:
    """文本/Word 附件进入上下文的字符数（读取失败按 0 计，由校验另外报原因）。

    **文档附件（表格/幻灯片/PDF）与压缩包在这里恒为 0**：添加阶段不解析它们（见
    `validate_attachment_additions` 的规则说明），它们的字符预算在**发送时**由
    `attachment_prompt` 的同一份 `MAX_TEXT_TOTAL_CHARS` 兜住。
    """
    if attachment_is_text(path):
        try:
            text, truncated = read_text_attachment(path, MAX_TEXT_TOTAL_CHARS + 1)
            return len(text) + (1 if truncated else 0)
        except AttachmentContentError:
            return 0
    if attachment_is_docx(path):
        try:
            text, truncated = extract_docx_text(path, MAX_TEXT_TOTAL_CHARS + 1)
            return len(text) + (1 if truncated else 0)
        except AttachmentContentError:
            return 0
    return 0


#: 「只带前 N 字符」的说法（添加阶段的超预算告知用这一句；发送阶段的截断说明
#: 由 `attachment_tray._truncation_note` 再补上真实数字）。
TRUNCATED_TO_BUDGET = "只带前 20 万字符"


def _budget_taken_notice(path: Path) -> str:
    """预算已被**别的**附件占满：说清原因并给出下一步（不是这个文件太大）。

    原文案只有"文本总长超过 20 万字符，X 未添加"，用户看不出该删哪一份；
    实测（2026-10-31 实机拖放）里一份 1.1 MB 日志后面跟的 30 字符小文件被这么拒绝，
    那句话读起来像"这个小文件太大"。
    """
    return (f"文本总长超过 20 万字符，{path.name} 未添加"
            "（前面那几份已经把预算占满了，去掉一份再试）")


def _oversize_notice(path: Path, chars: int, truncated: bool) -> str:
    """一份**独自**超过预算的附件：收下它，但把"会截断"说清楚。

    单独一份文件超过 20 万字符时，旧实现是整份拒收（用户拿到一句"文本总长超过
    20 万字符，未添加"，然后一个字都发不出去）。发送侧本来就会按预算截断并标注，
    所以这里改成**收下 + 明说**：这份文件有多少、只带多少。
    """
    amount = (f"很大（至少 {chars:,} 字符）" if truncated else f"有 {chars:,} 字符")
    return (f"{path.name} {amount}，超过单次 {MAX_TEXT_TOTAL_CHARS:,} 字符的上限："
            f"发送时{TRUNCATED_TO_BUDGET}，其余会截断")


def validate_attachment_additions(current, candidates) -> tuple[list[Path], list[str]]:
    """校验新增附件，返回（应接受的新增路径, 超限/跳过的说明文案）。

    规则：
    - 附件总量 ≤ MAX_ATTACHMENTS；
    - 支持图片、纯文本、Word `.docx`、表格/幻灯片/PDF、压缩包与**文件夹**
      （文件夹递归展开成文件，见 `pet/chat/attachment_sources.py`）；其它格式拒绝并提示；
    - **找不到的路径要说出来**（旧实现是 `if not path.is_file(): continue`，静默消失）；
    - `.docx` 必须真能读出正文（损坏/加密/空正文给出原因，不接受）；
    - 表格/幻灯片/PDF/压缩包在这里**只量大小，不解析**：用户一次拖 10 个文件不该等解析，
      真正的取材发生在发送时（那里另有字符/页数/成员数上界，撞上会明确说明）；
    - 图片单张 ≤ MAX_IMAGE_BYTES，图片总大小 ≤ MAX_IMAGE_TOTAL_BYTES；
    - 文本与 Word 正文合计 ≤ MAX_TEXT_TOTAL_CHARS；**单独一份**就超过预算时收下并
      说明会截断（拒绝会让用户一个字都发不出去），预算已被其它附件用光时才继续拒收；
    - 重复路径直接忽略（不视为超限）。
    """
    from .attachment_sources import expand_sources

    accepted: list[Path] = []
    warnings: list[str] = []
    seen = set(current)
    total_count = len(current)
    image_bytes = sum(attachment_file_size(p) for p in current if attachment_is_image(p))
    # 纯文本与 Word 正文共用同一份字符预算；已有附件也必须计入，
    # 否则"分批添加"就能绕过总量限制。
    text_chars = sum(
        attachment_text_chars(p) for p in current
        if attachment_is_text(p) or attachment_is_docx(p))

    # 文件夹在这里展开（只 scandir/stat，不打开任何文件）；找不到的路径变成一句话。
    paths, source_notices = expand_sources(
        candidates, slots=max(0, MAX_ATTACHMENTS - total_count),
        is_supported=attachment_is_supported)
    warnings.extend(source_notices)

    for path in paths:
        if path in seen:
            continue
        # 视频（G6）：拒收的理由是"本版 Harness 没有视频面"，不是"这个格式不认识"。
        # 走专用那句话，因为它是**两层事实**的合成（模型可能支持 / 本版发不出去），
        # 通用格式话术读不出后者（`pet/video_input.py` §Harness 到底支不支持视频）。
        if video_input.attachment_is_video(path):
            warnings.append(video_input.refusal_text(path.name))
            continue
        if not attachment_is_supported(path):
            ext = path.suffix.lower() or path.name
            if archive_kind(path) == "unsupported":
                warnings.append(unsupported_reason(path))
                continue
            warnings.append(
                f"暂不支持 {ext} 的文件格式（支持：文本、Word (.docx)、表格 (.xlsx/.xlsm)、"
                "幻灯片 (.pptx/.pptm)、PDF、压缩包 (.zip/.tar/.tar.gz/.gz) 和图片）")
            continue
        if total_count >= MAX_ATTACHMENTS:
            warnings.append(f"附件最多 {MAX_ATTACHMENTS} 个，{path.name} 未添加")
            continue
        if attachment_is_image(path):
            size = attachment_file_size(path)
            if size > MAX_IMAGE_BYTES:
                warnings.append(f"图片 {path.name} 超过 10MB，未添加")
                continue
            if image_bytes + size > MAX_IMAGE_TOTAL_BYTES:
                warnings.append(f"图片总大小超过 20MB，{path.name} 未添加")
                continue
            image_bytes += size
        elif attachment_is_document(path):
            # 只量大小，**不解析**：添加阶段的耗时里不许出现文档解析（B3 硬要求）。
            # 读不出来（损坏/加密/扫描件）在发送时给出具体原因，而不是这里静默拒收。
            size = attachment_file_size(path)
            if size > MAX_DOCUMENT_BYTES:
                warnings.append(
                    f"{path.suffix.lstrip('.').upper()} 文件 {path.name} 超过 "
                    f"{MAX_DOCUMENT_BYTES // (1024 * 1024)}MB，未添加")
                continue
        elif attachment_is_archive(path):
            # 同上：只量大小。压缩包的成员数/解压总量/嵌套层数在发送时才看。
            size = attachment_file_size(path)
            if size > MAX_ARCHIVE_BYTES:
                warnings.append(
                    f"压缩包 {path.name} 超过 {MAX_ARCHIVE_BYTES // (1024 * 1024)}MB，未添加")
                continue
        elif attachment_is_docx(path):
            size = attachment_file_size(path)
            if size > MAX_DOCX_BYTES:
                warnings.append(f"Word 文件 {path.name} 超过 20MB，未添加")
                continue
            try:
                text, truncated = extract_docx_text(path, MAX_TEXT_TOTAL_CHARS + 1)
            except AttachmentContentError as exc:
                warnings.append(f"读不了 {path.name}：{exc}")
                continue
            # 提取被截断说明正文已超过单份预算，绝不能当"刚好够用"收下。
            chars = len(text) + (1 if truncated else 0)
            if text_chars + chars > MAX_TEXT_TOTAL_CHARS:
                # 只有"**自己**就超过整份预算"的文件才收下（发送时按预算截断并说明）；
                # 本可以放得下、只是名额被别的附件占了的，仍旧拒收——那种加进去也带不全。
                if chars < MAX_TEXT_TOTAL_CHARS:
                    warnings.append(_budget_taken_notice(path))
                    continue
                warnings.append(_oversize_notice(path, chars, truncated))
                chars = MAX_TEXT_TOTAL_CHARS
            text_chars += chars
        elif attachment_is_text(path):
            chars = attachment_text_chars(path)
            if text_chars + chars > MAX_TEXT_TOTAL_CHARS:
                if chars < MAX_TEXT_TOTAL_CHARS:
                    warnings.append(_budget_taken_notice(path))
                    continue
                warnings.append(_oversize_notice(path, chars, True))
                chars = MAX_TEXT_TOTAL_CHARS
            text_chars += chars
        accepted.append(path)
        seen.add(path)
        total_count += 1
    return accepted, warnings


def clipboard_image_dir() -> Path:
    root = Path(tempfile.gettempdir()) / CLIPBOARD_IMAGE_DIR
    root.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - CLIPBOARD_IMAGE_MAX_AGE_S
    for stale in root.glob("paste-*.png"):
        try:
            if stale.stat().st_mtime < cutoff:
                stale.unlink()
        except OSError:
            pass  # 清扫是顺手的事，占用/权限问题不值得中断粘贴
    return root


def mime_to_image(mime) -> QImage:
    """mimeData.imageData() 的两种形态（QImage / QPixmap）归一成 QImage。"""
    data = mime.imageData()
    if isinstance(data, QImage):
        return data
    if isinstance(data, QPixmap):
        return data.toImage()
    return QImage()


def save_clipboard_image(image: QImage) -> Path | None:
    """内存图 → 临时 PNG（附件链只认路径）。失败返回 None（调用方按无图处理）。"""
    if image is None or image.isNull():
        return None
    try:
        path = clipboard_image_dir() / f"paste-{time.time_ns()}.png"
        if image.save(str(path), "PNG"):
            return path
    except OSError:
        logging.getLogger(__name__).exception("剪贴板图片落盘失败")
    return None


def is_clipboard_cache_file(path: Path) -> bool:
    """只认我们自己在剪贴板缓存目录里落盘的文件（用户文件的删除权不在我们）。"""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    return (resolved.name.startswith("paste-") and resolved.suffix == ".png"
            and resolved.parent == (Path(tempfile.gettempdir()) / CLIPBOARD_IMAGE_DIR).resolve())


def discard_clipboard_cache(path) -> None:
    """附件移除/发送完成后，把粘贴产生的临时文件收回（用户文件绝不动）。"""
    try:
        resolved = Path(path).resolve()
    except (OSError, TypeError):
        return
    if not is_clipboard_cache_file(resolved):
        return
    try:
        resolved.unlink(missing_ok=True)
    except OSError:
        pass  # 删除失败只是临时目录里多躺一天，懒清扫会收


def looks_like_real_text(text: str) -> bool:
    """剪贴板文本是"真内容"还是截图工具附带的文件名占位。

    占位形态：单行、不超过 260 字符、长得像图片文件名/路径（"xxx.png"、"
    C:\\tmp\\shot.jpg"）。Office 里复制的文字（多行/自然语言）一律算真内容——
    那时剪贴板里的位图是 Office 顺手渲染的，不是用户想粘的东西（盲审 M4）。
    """
    if not text:
        return False
    if "\n" in text or len(text) > 260:
        return True
    tail = text.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem, dot, ext = tail.rpartition(".")
    return not (dot and stem and ext.lower() in ("png", "jpg", "jpeg", "webp", "gif", "bmp"))
