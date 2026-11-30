# -*- coding: utf-8 -*-
"""Word (.docx) 的读与定点改：`fs_read` / `fs_edit` 的 docx 分支 + 事务面。

夹具全部用 ``zipfile`` 现造（**不用 python-docx**：它不是本项目依赖，测试不能靠
它——而验收要的是「真实的 .docx」，最小合法包正好够）。每个夹具都带多段落、一个
媒体条目、一个 STORED 条目，用来钉住三件事：

- 读：正文文字进工具结果，超预算如实标「已截断」；
- 改：只动 ``word/document.xml`` 里命中的 ``<w:t>`` 文字，其它 zip 条目内容字节
  完全相同、条目顺序与压缩方式不变；跨 run 命中时按段合并并在结果里说明；
- 事务面：备份落到 ``.feiyu-backup``、``fs_undo`` 能把整份 docx 一字不差地还原；
  失败时原文件一个字节都不动。
"""

from __future__ import annotations

import io
import random
import threading
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from pet.chat import agent_tools as at
from pet.chat import docx_edit

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="png" ContentType="image/png"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/vnd.'
    'openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/styles.xml" ContentType="application/vnd.'
    'openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
    "</Types>"
)
_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
    'relationships/officeDocument" Target="word/document.xml"/></Relationships>'
)
_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:styles xmlns:w="{_W}"><w:style w:type="paragraph" w:styleId="a">'
    '<w:name w:val="Normal"/></w:style></w:styles>'
)
_NUMBERING = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:numbering xmlns:w="{_W}"><w:abstractNum w:abstractNumId="0"/></w:numbering>'
)
#: 1×1 透明 PNG（真实图片字节：媒体条目要按二进制比较，不能是占位文本）。
_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06"
    b"\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05"
    b"\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)

#: 夹具的正文：4 段，第一段由 3 个 run 拼成（跨 run 命中的那一例）。
_PARAGRAPH_ONE = [("张", "<w:rPr><w:b/></w:rPr>"), ("三", ""),
                  ("的简历", "<w:rPr><w:i/></w:rPr>")]
_PHONE = "13800000000"
_PHONE_NEW = "13911112222"
_COMPANY = "2020-2024 ACME & Co."


def _run_xml(text: str, rpr: str = "") -> str:
    return f'<w:r>{rpr}<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


def _paragraph_xml(runs) -> str:
    if isinstance(runs, str):
        runs = [(runs, "")]
    return "<w:p>" + "".join(_run_xml(text, rpr) for text, rpr in runs) + "</w:p>"


def _document_xml(paragraphs) -> bytes:
    extra = (' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
             ' xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"'
             ' mc:Ignorable="w14"')
    body = "".join(_paragraph_xml(item) for item in paragraphs)
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
        f'<w:document xmlns:w="{_W}"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        f'{extra}><w:body>{body}<w:sectPr/></w:body></w:document>'
    ).encode("utf-8")


def build_docx(path: Path, paragraphs, *, media_bytes: int = 512,
               document_xml: bytes | None = None) -> Path:
    """造一份最小合法的 .docx（含多段落 + 媒体条目 + 一个 STORED 条目）。

    ``media_bytes`` 大于 PNG 长度时用**随机**字节补齐：零字节 deflate 之后几乎
    不占体积，「文件超过文本编辑上限」那条用例就失去意义了。
    """
    document = document_xml if document_xml is not None else _document_xml(paragraphs)
    filler = max(0, media_bytes - len(_PNG))
    media = _PNG + (random.Random(45).randbytes(filler) if filler else b"")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        archive.writestr("_rels/.rels", _RELS)
        archive.writestr("word/document.xml", document)
        archive.writestr("word/styles.xml", _STYLES)
        archive.writestr("word/numbering.xml", _NUMBERING, compress_type=zipfile.ZIP_STORED)
        archive.writestr("word/media/image1.png", media)
    return path


def build_docx_bytes(document: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        archive.writestr("word/document.xml", document)
    return buf.getvalue()


def _resume(path: Path, **kwargs) -> Path:
    return build_docx(
        path,
        [_PARAGRAPH_ONE, f"电话：{_PHONE}", _COMPANY, "姓名：李四"],
        **kwargs,
    )


def _entries(path: Path) -> list[tuple[str, int, bytes]]:
    with zipfile.ZipFile(path) as archive:
        return [(info.filename, info.compress_type, archive.read(info))
                for info in archive.infolist()]


def _document_part(path: Path) -> bytes:
    with zipfile.ZipFile(path) as archive:
        return archive.read("word/document.xml")


def _document_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read("word/document.xml").decode("utf-8")


@pytest.fixture()
def workspace(tmp_path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def _read_registry(*roots) -> at.ToolRegistry:
    return at.agent_registry(at.AgentRuntime(fs_roots=tuple(roots)))


def _write_registry(root: Path) -> at.ToolRegistry:
    return at.agent_registry(at.AgentRuntime(fs_roots=(root,), write_root=root))


# ---------------------------------------------------------------- 口径一致

def test_docx_limits_and_extensions_match_the_attachment_chain():
    """两个模块各自声明口径（写面不 import attachments，免得把 Qt 拉进依赖图），
    所以这里钉住它们相等——否则读侧接受、改侧拒绝，用户只会看到前后矛盾。"""
    from pet.chat import attachments

    assert docx_edit.DOCX_SUFFIXES == attachments.DOCX_EXTENSIONS
    assert docx_edit.MAX_DOCX_BYTES == attachments.MAX_DOCX_BYTES
    assert docx_edit.MAX_DOCX_XML_BYTES == attachments.MAX_DOCX_XML_BYTES
    assert docx_edit.DOCUMENT_PART == "word/document.xml"


# ---------------------------------------------------------------- fs_read

def test_fs_read_returns_docx_body_text(workspace):
    resume = _resume(workspace / "简历.docx")
    outcome = _read_registry(workspace).run("fs_read", {"path": str(resume)})

    assert outcome.ok is True, outcome.text
    # 段落按行分开，正文原样进结果
    assert f"张三的简历\n电话：{_PHONE}\n{_COMPANY}\n姓名：李四" in outcome.text
    assert "已截断" not in outcome.text


def test_fs_read_marks_the_truncation_of_a_long_docx(workspace):
    long_paragraphs = [f"第{i}段" + "字" * 990 for i in range(30)]
    resume = build_docx(workspace / "长文.docx", long_paragraphs)
    outcome = _read_registry(workspace).run("fs_read", {"path": str(resume)})

    assert outcome.ok is True, outcome.text
    assert "已截断" in outcome.text
    assert len(outcome.text) < at.FS_READ_MAX_CHARS + 1000


def test_fs_read_names_encrypted_and_corrupt_docx(workspace):
    encrypted = workspace / "加密.docx"
    encrypted.write_bytes(docx_edit.OLE_SIGNATURE + b"\x00" * 64)
    corrupt = workspace / "坏了.docx"
    corrupt.write_bytes(b"this is not a zip at all")
    registry = _read_registry(workspace)

    blocked = registry.run("fs_read", {"path": str(encrypted)})
    assert blocked.ok is False
    assert blocked.code == "docx_encrypted"
    assert "加密" in blocked.text

    broken = registry.run("fs_read", {"path": str(corrupt)})
    assert broken.ok is False
    assert broken.code == "docx_not_zip"
    assert ".docx" in broken.text


# ---------------------------------------------------------------- fs_edit

def test_fs_edit_replaces_one_paragraph_and_keeps_the_rest(workspace):
    resume = _resume(workspace / "简历.docx")
    before = _entries(resume)
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "简历.docx", "old_text": _PHONE, "new_text": _PHONE_NEW})

    assert outcome.ok is True, outcome.text
    after = _entries(resume)
    text = _document_part(resume).decode("utf-8")
    assert _PHONE_NEW in text and _PHONE not in text
    # 其它段落一字未动（第一段由 3 个 run 拼成，按 run 逐段核对）
    assert (">张</w:t>" in text and ">三</w:t>" in text and ">的简历</w:t>" in text
            and "ACME &amp; Co." in text)
    # 其它 zip 条目内容字节完全相同，条目顺序与压缩方式也不变
    assert [name for name, _c, _p in before] == [name for name, _c, _p in after]
    for (name, compress, payload), (_n2, compress2, payload2) in zip(before, after):
        if name == "word/document.xml":
            continue
        assert payload == payload2, name
        assert compress == compress2, name


def test_fs_edit_docx_keeps_namespace_declarations_word_needs(workspace):
    """`mc:Ignorable="w14"` 引用的是前缀名字符串：前缀声明丢了 Word 就报文档损坏。"""
    resume = _resume(workspace / "简历.docx")
    original = _document_part(resume)
    assert b'mc:Ignorable="w14"' in original

    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "简历.docx", "old_text": _COMPANY,
                    "new_text": "2021-2025 ACME & Co."})
    assert outcome.ok is True, outcome.text

    edited = _document_part(resume)
    assert b'mc:Ignorable="w14"' in edited
    assert b'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"' in edited
    # 除那几个数字之外没有别的字节被改动：长度完全一致
    assert len(edited) == len(original)


def test_fs_edit_docx_backs_up_and_undo_restores_the_original(workspace):
    resume = _resume(workspace / "简历.docx")
    original = resume.read_bytes()
    registry = _write_registry(workspace)

    outcome = registry.run(
        "fs_edit", {"path": "简历.docx", "old_text": _PHONE, "new_text": _PHONE_NEW})
    assert outcome.ok is True, outcome.text
    assert "原内容备份" in outcome.text
    backups = list((workspace / ".feiyu-backup").rglob("简历.docx.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original

    undone = registry.run("fs_undo", {"path": "简历.docx"})
    assert undone.ok is True, undone.text
    assert resume.read_bytes() == original


def test_fs_edit_docx_reports_a_missing_match_and_leaves_the_file_alone(workspace):
    resume = _resume(workspace / "简历.docx")
    original = resume.read_bytes()
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "简历.docx", "old_text": "这个人不存在", "new_text": "x"})

    assert outcome.ok is False
    assert outcome.code == "fs_no_match"
    assert "最接近的是第" in outcome.text
    assert resume.read_bytes() == original
    assert not (workspace / ".feiyu-backup").exists()


def test_fs_edit_docx_refuses_an_ambiguous_match(workspace):
    resume = build_docx(workspace / "重复.docx", ["同名同姓", "另一个同名同姓"])
    original = resume.read_bytes()
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "重复.docx", "old_text": "同名同姓", "new_text": "x"})

    assert outcome.ok is False
    assert outcome.code == "fs_ambiguous_edit"
    assert "2 次" in outcome.text
    assert resume.read_bytes() == original


def test_fs_edit_docx_merges_runs_and_says_so(workspace):
    resume = _resume(workspace / "简历.docx")
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "简历.docx", "old_text": "张三的简历", "new_text": "李四的简历"})

    assert outcome.ok is True, outcome.text
    # 必须如实说明格式变化，不许默默丢
    assert "该段内文字已合并为一个 run" in outcome.text
    text = _document_part(resume).decode("utf-8")
    assert "李四的简历" in text
    # 整段文字落进命中的第一个 run（保留它的加粗 rPr），其余 run 还在但文字已清空
    assert '<w:rPr><w:b/></w:rPr><w:t xml:space="preserve">李四的简历</w:t>' in text
    assert text.count("<w:t") == 6
    assert "<w:t xml:space=\"preserve\"></w:t>" in text
    # 其它段落不受影响
    assert f"电话：{_PHONE}" in text


def test_fs_edit_docx_refuses_new_text_with_a_line_break(workspace):
    resume = _resume(workspace / "简历.docx")
    original = resume.read_bytes()
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "简历.docx", "old_text": _PHONE, "new_text": "1\n2"})

    assert outcome.ok is False
    assert outcome.code == "docx_edit_control_char"
    assert "w:br" in outcome.text
    assert resume.read_bytes() == original


def test_fs_edit_docx_refuses_a_match_that_crosses_a_hard_break(workspace):
    """一段里带 `w:br` 时，提取出来的文字里是换行——那段文字改不了，得说清楚。"""
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
        f'<w:document xmlns:w="{_W}"><w:body><w:p>'
        '<w:r><w:t xml:space="preserve">上行</w:t></w:r><w:r><w:br/></w:r>'
        '<w:r><w:t xml:space="preserve">下行</w:t></w:r></w:p></w:body></w:document>'
    ).encode("utf-8")
    resume = build_docx(workspace / "换行.docx", [], document_xml=document)
    original = resume.read_bytes()
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "换行.docx", "old_text": "上行\n下行", "new_text": "合并成一行"})

    assert outcome.ok is False
    assert outcome.code == "docx_edit_complex_range"
    assert "w:tab / w:br" in outcome.text
    assert resume.read_bytes() == original


def test_fs_edit_docx_reports_cross_paragraph_matches(workspace):
    resume = _resume(workspace / "简历.docx")
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "简历.docx",
                    "old_text": f"电话：{_PHONE}\n{_COMPANY}", "new_text": "x"})

    assert outcome.ok is False
    assert outcome.code == "docx_edit_cross_paragraph"
    assert "跨了段落" in outcome.text


@pytest.mark.parametrize("payload,code,marker", [
    (docx_edit.OLE_SIGNATURE + b"\x00" * 64, "docx_encrypted", "加密"),
    (b"definitely not a zip", "docx_not_zip", "ZIP"),
])
def test_fs_edit_docx_error_codes_for_broken_files(workspace, payload, code, marker):
    target = workspace / "坏.docx"
    target.write_bytes(payload)
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "坏.docx", "old_text": "a", "new_text": "b"})

    assert outcome.ok is False
    assert outcome.code == code
    assert marker in outcome.text
    assert target.read_bytes() == payload


def test_fs_edit_docx_reports_an_empty_body(workspace):
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
        f'<w:document xmlns:w="{_W}"><w:body><w:p><w:r><w:t/></w:r></w:p>'
        "</w:body></w:document>"
    ).encode("utf-8")
    resume = build_docx(workspace / "空.docx", [], document_xml=document)
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "空.docx", "old_text": "a", "new_text": "b"})

    assert outcome.ok is False
    assert outcome.code == "docx_no_text"
    assert "空的文字片段" in outcome.text


def test_fs_edit_docx_enforces_the_size_limits(workspace, monkeypatch):
    resume = _resume(workspace / "简历.docx")
    original = resume.read_bytes()

    monkeypatch.setattr(docx_edit, "MAX_DOCX_XML_BYTES", 16)
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "简历.docx", "old_text": _PHONE, "new_text": _PHONE_NEW})
    assert outcome.ok is False
    assert outcome.code == "docx_too_large"

    monkeypatch.setattr(docx_edit, "MAX_DOCX_XML_BYTES", docx_edit.MAX_DOCX_BYTES)
    monkeypatch.setattr(docx_edit, "MAX_DOCX_BYTES", 16)
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "简历.docx", "old_text": _PHONE, "new_text": _PHONE_NEW})
    assert outcome.ok is False
    assert outcome.code == "docx_too_large"
    assert resume.read_bytes() == original


def test_fs_edit_docx_is_not_bound_by_the_text_edit_cap(workspace):
    """真正的简历带图，动辄几百 KB——文本编辑的 256 KB 上限不能顺手搬到 docx 上。"""
    resume = _resume(workspace / "带图简历.docx", media_bytes=400 * 1024)
    assert resume.stat().st_size > at.FS_READ_MAX_BYTES
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "带图简历.docx", "old_text": _PHONE, "new_text": _PHONE_NEW})

    assert outcome.ok is True, outcome.text
    with zipfile.ZipFile(resume) as archive:
        assert _PHONE_NEW in archive.read("word/document.xml").decode("utf-8")
        assert archive.read("word/media/image1.png")[:8] == _PNG[:8]


def test_fs_edit_docx_creates_no_threads(workspace):
    resume = _resume(workspace / "简历.docx")
    before = threading.active_count()
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "简历.docx", "old_text": _PHONE, "new_text": _PHONE_NEW})
    assert outcome.ok is True, outcome.text
    assert threading.active_count() == before


def test_fs_edit_still_edits_plain_text(workspace):
    note = workspace / "笔记.txt"
    note.write_text("第一行\n要改的旧文字\n第三行\n", encoding="utf-8")
    outcome = _write_registry(workspace).run(
        "fs_edit", {"path": "笔记.txt", "old_text": "要改的旧文字", "new_text": "新的文字"})

    assert outcome.ok is True, outcome.text
    assert note.read_text(encoding="utf-8") == "第一行\n新的文字\n第三行\n"


# ---------------------------------------------------------------- 纯函数层

def test_replace_docx_text_preserves_escaped_characters():
    """文字里的 `&`/`<`/`>` 必须转义着写回（否则整份正文 XML 直接坏掉）。"""
    result = docx_edit.replace_docx_text(
        build_docx_bytes(_document_xml(["报价 A&B <旧>"])), "A&B <旧>", "C&D <新>")

    text = _document_text(result.data)
    assert "C&amp;D &lt;新&gt;" in text
    assert result.before_text == "报价 A&B <旧>"
    assert result.after_text == "报价 C&D <新>"
    assert result.merged is False
    assert result.merge_note == ""


def test_replace_docx_text_reports_neighbouring_paragraphs():
    result = docx_edit.replace_docx_text(
        build_docx_bytes(_document_xml(["上一段", "要改的", "下一段"])), "要改的", "改好了")

    assert result.before_text == "要改的"
    assert result.after_text == "改好了"
    assert result.prev_text == "上一段"
    assert result.next_text == "下一段"


def test_replace_docx_text_keeps_leading_spaces_with_xml_space():
    """新文字两端有空格时补 `xml:space="preserve"`，否则 Word 会把空白吃掉。"""
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
        f'<w:document xmlns:w="{_W}"><w:body><w:p>'
        '<w:r><w:t>旧</w:t></w:r></w:p></w:body></w:document>'
    ).encode("utf-8")
    result = docx_edit.replace_docx_text(
        build_docx_bytes(document), "旧", " 新 ")

    text = _document_text(result.data)
    assert '<w:t xml:space="preserve"> 新 </w:t>' in text


def test_replace_docx_text_can_delete_text_and_keeps_run_boundaries():
    """删一段字（new_text 为空）与「命中正好落在 run 边界上」都要只动该动的 run。"""
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
        f'<w:document xmlns:w="{_W}"><w:body><w:p>'
        '<w:r><w:t xml:space="preserve">张</w:t></w:r>'
        '<w:r><w:t xml:space="preserve">三</w:t></w:r>'
        '<w:r><w:t xml:space="preserve">的简历</w:t></w:r>'
        '</w:p></w:body></w:document>'
    ).encode("utf-8")
    data = build_docx_bytes(document)

    deleted = docx_edit.replace_docx_text(data, "的简历", "")
    assert deleted.after_text == "张三"
    assert deleted.merged is False
    assert '>张</w:t>' in _document_text(deleted.data)
    assert '>的简历</w:t>' not in _document_text(deleted.data)

    # 命中"张三"正好结束在第二个 run 的末尾：跨了 run，按段合并（结果里会说明）
    across = docx_edit.replace_docx_text(data, "张三", "李四")
    assert across.after_text == "李四的简历"
    assert across.merged is True
    assert "该段内文字已合并为一个 run" in across.merge_note


# ---------------------------------------------------------------- K4C：包级保留

def test_editing_a_docx_leaves_every_other_zip_part_byte_identical():
    """K4C F2 要求：改正文之后，别的部件（样式/图片/关系/页眉页脚）一个字节都不许变。

    这里手搭一份带 图片 + 关系 + 样式 的真实包（不是只有 document.xml 的最小件），
    改完逐条比对：只有 ``word/document.xml`` 变了，其余条目名、顺序、内容全同。
    """
    import zipfile as _zipfile

    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W}"><w:body><w:p>'
        '<w:r><w:t xml:space="preserve">旧内容</w:t></w:r>'
        '</w:p></w:body></w:document>'
    ).encode("utf-8")
    parts = {
        "[Content_Types].xml": _CONTENT_TYPES,
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            '</Relationships>').encode("utf-8"),
        "word/document.xml": document,
        "word/_rels/document.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.png"/>'
            '</Relationships>').encode("utf-8"),
        "word/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:styles xmlns:w="{_W}"><w:style w:styleId="Normal"/></w:styles>').encode("utf-8"),
        "word/header1.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:hdr xmlns:w="{_W}"><w:p><w:r><w:t>页眉</w:t></w:r></w:p></w:hdr>').encode("utf-8"),
        "word/media/image1.png": b"\x89PNG\r\n\x1a\nDOCX-IMAGE-BYTES",
    }
    buffer = io.BytesIO()
    with _zipfile.ZipFile(buffer, "w", _zipfile.ZIP_DEFLATED) as archive:
        for name, payload in parts.items():
            archive.writestr(name, payload)
    before = buffer.getvalue()

    result = docx_edit.replace_docx_text(before, "旧内容", "新内容")
    with _zipfile.ZipFile(io.BytesIO(before)) as old, \
            _zipfile.ZipFile(io.BytesIO(result.data)) as new:
        assert old.namelist() == new.namelist(), "条目名与顺序都要原样保留"
        for name in old.namelist():
            if name == docx_edit.DOCUMENT_PART:
                continue
            assert old.read(name) == new.read(name), f"未触及的部件被改动了：{name}"
    assert "新内容" in _document_text(result.data)


def test_fs_edit_on_docx_goes_through_the_backup_chain(tmp_path):
    """K4C：Word 编辑仍走 `_write_file`（备份 + 撤销），不新增绕过备份的写入口。"""
    from pet.chat import agent_write as aw

    root = tmp_path / "ws"
    root.mkdir()
    target = run_into_file = root / "简历.docx"
    original = build_docx_bytes(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W}"><w:body><w:p><w:r>'
        '<w:t xml:space="preserve">旧电话</w:t></w:r></w:p></w:body></w:document>'.encode("utf-8"))
    target.write_bytes(original)
    outcome = aw.fs_edit({"path": "简历.docx", "old_text": "旧电话", "new_text": "新电话"}, root)
    assert outcome.ok, outcome.text
    assert target.read_bytes() != original
    undo = aw.fs_undo({"path": "简历.docx"}, root)
    assert undo.ok, undo.text
    assert target.read_bytes() == original, "撤销要回到编辑前的整份字节"
    del run_into_file
