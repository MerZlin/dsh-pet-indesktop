# -*- coding: utf-8 -*-
"""聊天附件：上限校验、超限提示与文件选择器过滤。

覆盖：
- validate_attachment_additions 纯函数（附件数量 / 图片单张与总大小 / 文本总长）；
- ChatComposer 在超限时发出 notice 信号并给出明确文案（不再静默跳过）；
- 文件选择器过滤不再宣称支持 PDF（只发文件名的问题所在）。
"""

from __future__ import annotations

import os
import zipfile

import pytest
from PySide6.QtWidgets import QApplication

from pet.chat.attachments import (
    MAX_ATTACHMENTS,
    MAX_IMAGE_BYTES,
    MAX_IMAGE_TOTAL_BYTES,
    MAX_TEXT_TOTAL_CHARS,
    AttachmentContentError,
    extract_docx_text,
    validate_attachment_additions,
)
from pet.chat.widgets import ChatComposer


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _text(tmp_path, name, chars):
    p = tmp_path / name
    p.write_text("x" * chars, encoding="utf-8")
    return p


def _image(tmp_path, name, size):
    p = tmp_path / name
    p.write_bytes(b"\x00" * size)
    return p


_DOCX_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _docx(tmp_path, name, paragraphs):
    """最小合法 .docx：只带 word/document.xml（正文提取只需要这个部件）。"""
    body = "".join(
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_DOCX_NS}"><w:body>{body}</w:body></w:document>'
    )
    path = tmp_path / name
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)
    return path


# --------------------------------------------------------------------------
# validate_attachment_additions 纯函数测试
# --------------------------------------------------------------------------
class TestAttachmentLimits:
    def test_max_attachments_limit(self, tmp_path):
        files = [_text(tmp_path, f"f{i}.txt", 10) for i in range(MAX_ATTACHMENTS + 2)]
        accepted, warnings = validate_attachment_additions([], [str(f) for f in files])
        assert len(accepted) == MAX_ATTACHMENTS
        assert len(warnings) == 2
        assert any("最多 10 个" in w for w in warnings)

    def test_oversized_single_image_rejected(self, tmp_path):
        big = _image(tmp_path, "big.png", MAX_IMAGE_BYTES + 1)
        accepted, warnings = validate_attachment_additions([], [str(big)])
        assert accepted == []
        assert len(warnings) == 1
        assert "超过 10MB" in warnings[0]

    def test_image_total_limit(self, tmp_path):
        # 每张都低于单张 10MB 上限，但三张合计超过 20MB 总上限
        size = MAX_IMAGE_TOTAL_BYTES // 3 + 1
        assert size < MAX_IMAGE_BYTES
        imgs = [_image(tmp_path, f"i{i}.png", size) for i in range(3)]
        accepted, warnings = validate_attachment_additions([], [str(i) for i in imgs])
        assert len(accepted) == 2
        assert any("图片总大小超过 20MB" in w for w in warnings)

    def test_text_total_limit(self, tmp_path):
        t1 = _text(tmp_path, "a.txt", MAX_TEXT_TOTAL_CHARS // 2 + 1)
        t2 = _text(tmp_path, "b.txt", MAX_TEXT_TOTAL_CHARS // 2 + 1)
        accepted, warnings = validate_attachment_additions([], [str(t1), str(t2)])
        assert len(accepted) == 1
        assert any("文本总长超过 20 万字符" in w for w in warnings)

    def test_duplicate_paths_are_ignored_and_a_missing_file_is_reported(self, tmp_path):
        """重复路径静默忽略；**找不到的文件必须说出来**（2026-10-31 改写）。

        原文：`test_duplicate_and_nonfile_ignored_without_warning`，断言
        `validate_attachment_additions([f], [f, missing]) == ([], [])`——即"不存在
        的路径无声无息地消失"。文件处理批把它当缺陷修掉：用户拖进来的东西没出现，
        界面上却一个字都不说，他没法知道是自己拖错了还是程序吞了。
        """
        f = _text(tmp_path, "a.txt", 10)
        missing = tmp_path / "missing.txt"
        accepted, warnings = validate_attachment_additions([f], [str(f), str(missing)])
        assert accepted == [], "重复路径不加第二遍"
        assert len(warnings) == 1 and "找不到这个文件" in warnings[0]
        assert "missing.txt" in warnings[0]

    def test_mixed_within_limits_accepted(self, tmp_path):
        t = _text(tmp_path, "a.txt", 1000)
        img = _image(tmp_path, "a.png", 1000)
        accepted, warnings = validate_attachment_additions([], [str(t), str(img)])
        assert set(accepted) == {t.resolve(), img.resolve()}
        assert warnings == []

    def test_cumulative_limits_with_existing(self, tmp_path):
        existing = _text(tmp_path, "e.txt", MAX_TEXT_TOTAL_CHARS // 2 + 1)
        new = _text(tmp_path, "n.txt", MAX_TEXT_TOTAL_CHARS // 2)
        accepted, warnings = validate_attachment_additions([existing], [str(new)])
        # 已有文本已占用一半以上预算，新增会超出总长上限
        assert accepted == []
        assert any("文本总长超过 20 万字符" in w for w in warnings)

    #: B3：`.pdf` 从"不支持"挪到了支持面（见 `test_assistant_attachment_documents.py`
    #: 的四种真实格式用例）。2026-10-31 文件处理批又把 `.zip` 挪进了支持面，所以这里
    #: 只剩"仍然不支持"的那些；文案也跟着把压缩包写进支持清单。
    @pytest.mark.parametrize("filename,ext_str", [
        ("legacy.doc", ".doc"),
        ("archive.7z", ".7z"),
    ])
    def test_unsupported_formats_rejected_with_notice(self, tmp_path, filename, ext_str):
        unsupported = tmp_path / filename
        unsupported.write_bytes(b"dummy binary content")
        accepted, warnings = validate_attachment_additions([], [str(unsupported)])
        assert accepted == []
        assert len(warnings) == 1
        if ext_str == ".7z":
            # 压缩包这一档有自己的原因（读不了的压缩格式要写得能照做）
            assert warnings[0].startswith(f"暂不支持 {ext_str} 压缩包"), warnings[0]
            assert "7z" in warnings[0] and "解压" in warnings[0]
        else:
            assert warnings[0] == (
                f"暂不支持 {ext_str} 的文件格式（支持：文本、Word (.docx)、"
                "表格 (.xlsx/.xlsm)、幻灯片 (.pptx/.pptm)、PDF、压缩包 "
                "(.zip/.tar/.tar.gz/.gz) 和图片）")

    def test_docx_with_real_body_is_accepted(self, tmp_path):
        doc = _docx(tmp_path, "简历.docx", ("盛一峰", "自动化测试 8300 条"))
        accepted, warnings = validate_attachment_additions([], [str(doc)])
        assert accepted == [doc.resolve()]
        assert warnings == []

    @pytest.mark.parametrize("kind", ["broken", "empty", "encrypted"])
    def test_bad_docx_is_rejected_with_a_real_reason(self, tmp_path, kind):
        path = tmp_path / f"{kind}.docx"
        if kind == "broken":
            path.write_bytes(b"not a zip")
        elif kind == "encrypted":
            # Word 加密文档实际是 OLE 复合文档，不是 zip。
            path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
        else:
            _docx(tmp_path, "empty.docx", ())
            path = tmp_path / "empty.docx"
        accepted, warnings = validate_attachment_additions([], [str(path)])
        assert accepted == []
        assert len(warnings) == 1
        assert path.name in warnings[0]
        assert "读不了" in warnings[0]

    def test_docx_body_enters_the_prompt_as_plain_text(self, tmp_path):
        _app()
        composer = ChatComposer()
        doc = _docx(tmp_path, "简历.docx", ("盛一峰", "自动化测试 8300 条"))
        composer.add_attachments([str(doc)])
        prompt = composer.attachment_prompt()
        assert "盛一峰" in prompt
        assert "自动化测试 8300 条" in prompt

    def test_docx_and_text_share_the_same_budget_across_batches(self, tmp_path):
        """已有 Word 正文必须计入预算，否则分两次添加就能绕开 20 万字上限。"""
        first = _docx(tmp_path, "长文.docx", ("甲" * (MAX_TEXT_TOTAL_CHARS // 2 + 100),))
        accepted, warnings = validate_attachment_additions([], [str(first)])
        assert accepted == [first.resolve()] and warnings == []

        second = _text(tmp_path, "另一份.txt", MAX_TEXT_TOTAL_CHARS // 2)
        accepted, warnings = validate_attachment_additions([first], [str(second)])
        assert accepted == []
        assert any("文本总长超过 20 万字符" in w for w in warnings)

    def test_docx_limit_boundaries_are_exact(self, tmp_path):
        under = _docx(tmp_path, "under.docx", ("abcd",))
        text, truncated = extract_docx_text(under, 5)
        assert (text, truncated) == ("abcd", False)

        exact = _docx(tmp_path, "exact.docx", ("abcde",))
        text, truncated = extract_docx_text(exact, 5)
        assert (text, truncated) == ("abcde", False)

        over = _docx(tmp_path, "over.docx", ("abcdef",))
        text, truncated = extract_docx_text(over, 5)
        assert (text, truncated) == ("abcde", True)

        two = _docx(tmp_path, "two.docx", ("abcd", "ef"))
        text, truncated = extract_docx_text(two, 5)
        assert text == "abcd" and truncated is True

        zero = _docx(tmp_path, "zero.docx", ("abc",))
        text, truncated = extract_docx_text(zero, 0)
        assert (text, truncated) == ("", True)

    def test_exact_budget_plus_one_more_paragraph_is_accepted_with_a_truncation_notice(
            self, tmp_path):
        """**单独一份**正好超预算的文档：收下 + 明说会截断（2026-10-31 改写）。

        原文：`test_exact_budget_plus_one_more_paragraph_is_rejected`，断言
        `accepted == []` 且告警"文本总长超过 20 万字符"。那时的取舍是"超预算就整份
        拒收"，结果是用户一个字都发不出去，而发送侧本来就会按预算截断并标注
        （`attachment_prompt`）。现在只把"这份文件自己就超了"这一档改成收下并说明；
        **预算被别的附件吃光时仍旧拒收**（见下面两条同族用例）。
        """
        doc = _docx(
            tmp_path, "boundary.docx",
            ("甲" * MAX_TEXT_TOTAL_CHARS, "还多一段"))
        accepted, warnings = validate_attachment_additions([], [str(doc)])
        assert accepted == [doc.resolve()], "独自超预算的文件要收下，不能整份拒收"
        assert len(warnings) == 1
        assert "超过单次" in warnings[0] and "截断" in warnings[0], warnings[0]
        assert "boundary.docx" in warnings[0]

    def test_docx_extraction_is_cached_for_same_file_and_budget(self, tmp_path, monkeypatch):
        path = _docx(tmp_path, "cache.docx", ("缓存正文",))
        calls = []
        original = __import__(
            "pet.chat.attachments", fromlist=["_extract_docx_uncached"]
        )._extract_docx_uncached

        def counting(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr("pet.chat.attachments._extract_docx_uncached", counting)
        extract_docx_text(path, 100)
        extract_docx_text(path, 100)
        assert len(calls) == 1, "同一文件同一预算只该解析一次"

    def test_ten_word_attachments_are_parsed_once_across_validate_and_prompt(
            self, tmp_path, monkeypatch):
        docs = [
            _docx(tmp_path, f"文件{i}.docx", (f"第 {i} 份正文",))
            for i in range(MAX_ATTACHMENTS)
        ]
        calls = []
        original = __import__(
            "pet.chat.attachments", fromlist=["_extract_docx_uncached"]
        )._extract_docx_uncached

        def counting(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr("pet.chat.attachments._extract_docx_uncached", counting)
        accepted, warnings = validate_attachment_additions([], [str(p) for p in docs])
        assert len(accepted) == MAX_ATTACHMENTS and warnings == []
        assert len(calls) == MAX_ATTACHMENTS

        _app()
        composer = ChatComposer()
        composer.attachment_paths = list(docs)
        prompt = composer.attachment_prompt(strict=True)
        assert "第 9 份正文" in prompt
        assert len(calls) == MAX_ATTACHMENTS, (
            f"10 个 Word 在校验后又被重解析了：{len(calls)} 次")

    def test_strict_prompt_refuses_a_document_that_grew_over_budget(self, tmp_path):
        """先校验短文档，再把它改长：严格取材必须拒绝，缓存不能把旧短文本当新内容。"""
        doc = _docx(tmp_path, "grew.docx", ("短正文",))
        accepted, warnings = validate_attachment_additions([], [str(doc)])
        assert accepted == [doc.resolve()] and warnings == []

        _docx(tmp_path, "grew.docx", ("甲" * (MAX_TEXT_TOTAL_CHARS + 1),))
        os.utime(doc, None)
        _app()
        composer = ChatComposer()
        composer.attachment_paths = [doc]
        with pytest.raises(AttachmentContentError) as caught:
            composer.attachment_prompt(strict=True)
        assert "超过本次上下文预算" in str(caught.value)

    def test_strict_prompt_refuses_oversized_plain_text(self, tmp_path):
        doc = _text(tmp_path, "long.txt", MAX_TEXT_TOTAL_CHARS + 1)
        _app()
        composer = ChatComposer()
        composer.attachment_paths = [doc]
        with pytest.raises(AttachmentContentError) as caught:
            composer.attachment_prompt(strict=True)
        assert "超过本次上下文预算" in str(caught.value)

    def test_strict_prompt_raises_when_the_file_disappears(self, tmp_path):
        _app()
        composer = ChatComposer()
        doc = _text(tmp_path, "gone.txt", 10)
        composer.attachment_paths = [doc]
        doc.unlink()
        with pytest.raises(AttachmentContentError) as caught:
            composer.attachment_prompt(strict=True)
        assert "读不了" in str(caught.value)

    def test_docx_keeps_tabs_and_manual_breaks(self, tmp_path):
        body = (
            "<w:p><w:r><w:t>alpha</w:t><w:tab/><w:t>beta</w:t>"
            "<w:br/><w:t>gamma</w:t></w:r></w:p>"
        )
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:document xmlns:w="{_DOCX_NS}"><w:body>{body}</w:body></w:document>'
        )
        path = tmp_path / "breaks.docx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("word/document.xml", xml)
        text, truncated = extract_docx_text(path)
        assert text == "alpha\tbeta\ngamma"
        assert truncated is False

    def test_strict_ooxml_namespace_is_supported(self, tmp_path):
        strict = "http://purl.oclc.org/ooxml/wordprocessingml/main"
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:document xmlns:w="{strict}"><w:body>'
            "<w:p><w:r><w:t>Strict 正文</w:t></w:r></w:p></w:body></w:document>"
        )
        path = tmp_path / "strict.docx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("word/document.xml", xml)
        text, _truncated = extract_docx_text(path)
        assert text == "Strict 正文"

    def test_bad_xml_encoding_is_normalized_to_a_visible_rejection(self, tmp_path):
        xml = (
            '<?xml version="1.0" encoding="x-no-such-encoding"?>'
            f'<w:document xmlns:w="{_DOCX_NS}"><w:body><w:p><w:r>'
            "<w:t>正文</w:t></w:r></w:p></w:body></w:document>"
        ).encode("utf-8")
        path = tmp_path / "bad-encoding.docx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("word/document.xml", xml)
        accepted, warnings = validate_attachment_additions([], [str(path)])
        assert accepted == []
        assert len(warnings) == 1 and "读不了" in warnings[0]


# --------------------------------------------------------------------------
# ChatComposer 集成：超限必须明确提示（notice 信号），不静默跳过
# --------------------------------------------------------------------------
class TestComposerNotice:
    def test_oversized_image_flash_notice(self, tmp_path):
        _app()
        composer = ChatComposer()
        big = _image(tmp_path, "big.png", MAX_IMAGE_BYTES + 1)
        notices = []
        composer.notice.connect(notices.append)
        composer.add_attachments([str(big)])
        assert composer.attachment_paths == []
        assert notices, "超限必须发出 notice 信号"
        assert any("超过 10MB" in n for n in notices)

    def test_max_attachments_notice(self, tmp_path):
        _app()
        composer = ChatComposer()
        first = [_text(tmp_path, f"f{i}.txt", 10) for i in range(MAX_ATTACHMENTS)]
        composer.add_attachments([str(f) for f in first])
        assert len(composer.attachment_paths) == MAX_ATTACHMENTS

        notices = []
        composer.notice.connect(notices.append)
        extra = _text(tmp_path, "extra.txt", 10)
        composer.add_attachments([str(extra)])
        assert len(composer.attachment_paths) == MAX_ATTACHMENTS
        assert any("最多 10 个" in n for n in notices)

    def test_image_payloads_notice_for_oversized(self, tmp_path):
        _app()
        composer = ChatComposer()
        big = _image(tmp_path, "big.jpg", MAX_IMAGE_BYTES + 1)
        # 即使被加入（例如手工塞进 attachment_paths），生成 payload 时也要提示
        composer.attachment_paths = [big]
        notices = []
        composer.notice.connect(notices.append)
        payloads = composer.image_payloads()
        assert payloads == []
        assert any("超过 10MB" in n for n in notices)


class TestAttachmentPromptBudget:
    def test_text_total_capped_in_prompt(self, tmp_path):
        _app()
        composer = ChatComposer()
        t1 = _text(tmp_path, "a.txt", MAX_TEXT_TOTAL_CHARS)
        t2 = _text(tmp_path, "b.txt", MAX_TEXT_TOTAL_CHARS // 2)
        composer.attachment_paths = [t1, t2]
        prompt = composer.attachment_prompt()
        # 全部预算被第一个文件占满，第二个文件内容被截断到 0
        assert "x" * MAX_TEXT_TOTAL_CHARS in prompt
        assert "y" * (MAX_TEXT_TOTAL_CHARS // 2) not in prompt


# --------------------------------------------------------------------------
# 文件选择器过滤不再宣称支持 PDF
# --------------------------------------------------------------------------
class TestAttachmentFilter:
    def test_filter_follows_the_accept_surface(self, monkeypatch):
        """选择器与接受面同源：接受什么就声明什么。

        历史：这条用例原名 `test_filter_no_longer_advertises_pdf`，当时的理由是
        "PDF 只能占一个文件名、没有正文可发，所以不许宣称支持"。B3 之后 PDF 能真
        读出正文（见 `test_assistant_attachment_documents.py` 的
        `test_text_pdf_attachment_carries_the_body`），继续断言"不宣称 PDF"就是
        断言与产品事实相反。判据改成"与 `dialog_filter()` 逐字相同"，这样下次扩
        接受面时它会自动跟上，不用再改一次。
        """
        _app()
        captured = {}

        def fake_get_open_file_names(*args, **kwargs):
            captured["filter"] = args[3] if len(args) > 3 else kwargs.get("filter", "")
            return [], ""

        monkeypatch.setattr(
            "pet.chat.widgets.QFileDialog.getOpenFileNames",
            fake_get_open_file_names,
        )
        composer = ChatComposer()
        composer.choose_attachments()

        from pet.chat import attachments as attachments_mod

        assert captured["filter"] == attachments_mod.dialog_filter()
        # 这几类都真的能被接受，选择器必须都列出来（清单本身由接受面表派生）
        for pattern in ("*.txt", "*.docx", "*.xlsx", "*.pptx", "*.pdf", "*.png"):
            assert pattern in captured["filter"], pattern


def test_attachment_tray_keeps_the_menu_registry_out_of_its_import_chain():
    """托盘不该为了画几个 16px 图标就把整条菜单注册表拉起来。

    `pet/chat/attachment_tray.py` 以前在顶层 `from ..context_menus.icons import
    vector_widget_icon`，而 `pet.context_menus` 包的 `__init__` 会 import `modern`
    → `registry` → `fun_entry` → `features`。实测这条链在 `import
    pet.assistant.panel` 里值 **147.8 ms**（`docs/PR-REPORT-STARTUP-IMPORT-2026-10-30.md`
    的 importtime 明细：`pet.context_menus` 147.8 / `registry` 141.8）。

    import 侧必须在子进程里验：本进程里别的用例早就把 `pet.context_menus` 导进来了，
    就地断言只会恒真、永远发现不了回潮。
    """
    import os
    import subprocess
    import sys
    from pathlib import Path

    probe = (
        "import sys\n"
        "import pet.chat.attachment_tray\n"
        "leaked = [m for m in ('pet.context_menus', 'pet.context_menus.icons',"
        " 'pet.context_menus.registry') if m in sys.modules]\n"
        "assert not leaked, leaked\n"
    )
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(root),
        capture_output=True,
        text=True,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
    )
    assert proc.returncode == 0, proc.stderr


def test_tool_button_still_draws_its_icon_through_the_deferred_painter():
    """延迟 import 之后图标仍得画出来——空图标正是这条改动最可能的失败模式。

    只断言"能 import"不算数：`tool_button` 是托盘所有小按钮（移除、添加附件…）
    的唯一入口，`AttachmentChip` 的兜底预览也走同一支画笔。
    """
    _app()
    from pet.chat.attachment_tray import tool_button

    button = tool_button(None, "probe-attach-button", "attach", "添加附件")
    assert button.objectName() == "probe-attach-button"
    assert button.toolTip() == "添加附件"
    assert not button.icon().isNull(), "图标是空的：延迟 import 的画笔没接上"
    assert not button.icon().pixmap(16, 16).isNull()
