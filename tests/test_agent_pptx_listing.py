# -*- coding: utf-8 -*-
"""K4D-FIX：幻灯片清单里「读不出来」不许冒充「没有文字」。

三个必须分清的结论：

| 现场 | 允许的结论 |
|---|---|
| 部件在、解析成功、确实没有文字 | 空页（"（没有文字）"） |
| 关系指到的部件不在包里 | **部件缺失**（带部件名） |
| 部件在但 XML 坏了 | **这一页读不出来**（带原因码） |

外加两条边界：坏页只有一部分时是**带逐页错误状态的部分成功**（并如实计数），
整份都读不出来时整份失败（不是"这份稿子没有文字"）。
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from pet.chat import agent_tools as at

PML = "http://schemas.openxmlformats.org/presentationml/2006/main"
DML = "http://schemas.openxmlformats.org/drawingml/2006/main"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
FIXED_TIME = (2026, 1, 1, 0, 0, 0)


def _slide_xml(text: str | None) -> str:
    body = "" if text is None else (
        '<p:sp><p:txBody><a:p><a:r>'
        f'<a:t>{text}</a:t>'
        '</a:r></a:p></p:txBody></p:sp>')
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sld xmlns:p="{PML}" xmlns:a="{DML}"><p:cSld><p:spTree>{body}'
        '</p:spTree></p:cSld></p:sld>')


def _deck(parts: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in parts.items():
            info = zipfile.ZipInfo(name, date_time=FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, payload)
    return buffer.getvalue()


def _build(slides: dict, *, declared: int) -> bytes:
    """``slides`` 里可以缺某个 slideN.xml（关系照样声明它）；``declared`` 是声明页数。"""
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{CT}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/ppt/presentation.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            + "".join(
                f'<Override PartName="/ppt/slides/slide{index}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
                for index in range(1, declared + 1))
            + '</Types>'),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="ppt/presentation.xml"/></Relationships>'),
        "ppt/presentation.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<p:presentation xmlns:p="{PML}" xmlns:r="{REL}"><p:sldIdLst>'
            + "".join(
                f'<p:sldId id="{255 + index}" r:id="rId{index + 1}"/>'
                for index in range(1, declared + 1))
            + '</p:sldIdLst></p:presentation>'),
        "ppt/_rels/presentation.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            + "".join(
                f'<Relationship Id="rId{index + 1}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
                f'Target="slides/slide{index}.xml"/>'
                for index in range(1, declared + 1))
            + '</Relationships>'),
    }
    parts.update(slides)
    return _deck(parts)


def _registry(workspace: Path) -> at.ToolRegistry:
    runtime = at.AgentRuntime(fs_roots=(workspace,), write_root=workspace)
    return at.agent_registry(runtime)


def test_a_true_empty_slide_is_reported_as_no_text(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "空页.pptx"
    target.write_bytes(_build({"ppt/slides/slide1.xml": _slide_xml(None)}, declared=1))
    outcome = _registry(workspace).run("fs_document", {"path": str(target)})
    assert outcome.ok is True, outcome.text
    assert "第 1 页：（没有文字）" in outcome.text
    assert "读不出来" not in outcome.text


def test_a_missing_slide_part_is_named_not_called_empty(tmp_path):
    """关系声明了第 2 页，但包里没有那份部件：必须说"找不到"，不许说"没有文字"。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "缺页.pptx"
    target.write_bytes(_build({"ppt/slides/slide1.xml": _slide_xml("第一页")}, declared=2))
    outcome = _registry(workspace).run("fs_document", {"path": str(target)})
    assert outcome.ok is True, "部分页缺失是带状态的部分成功，不是整份失败"
    assert "第 2 页：（这一页的部件在包里找不到：ppt/slides/slide2.xml）" in outcome.text
    assert "（没有文字）" not in outcome.text, "缺页不许被写成空页"
    assert "1 页读不出来" in outcome.text and "第 2 页" in outcome.text
    assert "1 页读不出来" in outcome.detail


def test_a_corrupt_slide_xml_is_reported_as_unreadable(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "坏页.pptx"
    target.write_bytes(_build({
        "ppt/slides/slide1.xml": _slide_xml("第一页"),
        "ppt/slides/slide2.xml": "<p:sld><未闭合>",
    }, declared=2))
    outcome = _registry(workspace).run("fs_document", {"path": str(target)})
    assert outcome.ok is True
    assert "第 2 页：（这一页读不出来：pptx_corrupt_xml）" in outcome.text
    assert "（没有文字）" not in outcome.text
    assert "1 页读不出来" in outcome.text


def test_a_deck_whose_every_page_is_broken_fails_instead_of_claiming_empty(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "全坏.pptx"
    target.write_bytes(_build({
        "ppt/slides/slide1.xml": "<坏>",
        "ppt/slides/slide2.xml": "<也坏>",
    }, declared=2))
    outcome = _registry(workspace).run("fs_document", {"path": str(target)})
    assert outcome.ok is False, "整份都读不出来不许报成功"
    assert outcome.code == "pptx_corrupt_xml", outcome.code
    assert "都读不出来" in outcome.text


def test_listing_a_large_deck_with_one_broken_page_still_names_every_page(tmp_path):
    """201 页里坏 1 页：其余 200 页照常列（一次包解析），坏页单独标注。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    slides = {f"ppt/slides/slide{index}.xml": _slide_xml(f"第{index}页标题")
              for index in range(1, 202)}
    slides["ppt/slides/slide100.xml"] = "<p:sld><坏>"
    target = workspace / "大稿.pptx"
    target.write_bytes(_build(slides, declared=201))
    outcome = _registry(workspace).run("fs_document", {"path": str(target)})
    assert outcome.ok is True
    assert "共 201 页" in outcome.text
    assert "- 第 200 页：第200页标题" in outcome.text
    assert "- 第 100 页：（这一页读不出来：pptx_corrupt_xml）" in outcome.text
    assert "1 页读不出来" in outcome.text


def test_reading_the_broken_page_directly_also_fails(tmp_path):
    """清单标出来的坏页，用 slide= 直接读也必须失败（不是"这一页没有文字"）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "坏页2.pptx"
    target.write_bytes(_build({
        "ppt/slides/slide1.xml": _slide_xml("第一页"),
        "ppt/slides/slide2.xml": "<p:sld>",
    }, declared=2))
    outcome = _registry(workspace).run(
        "fs_document", {"path": str(target), "slide": 2})
    assert outcome.ok is False
    assert outcome.code in ("pptx_corrupt_xml", "pptx_no_slide_part"), outcome.code
