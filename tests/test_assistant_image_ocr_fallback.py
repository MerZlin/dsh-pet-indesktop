# -*- coding: utf-8 -*-
"""2026-12-10：默认助手的**图片 OCR 降级**，以及"不许静默丢图"的三条终态。

这一批修的两个洞（同一件事的两半）：

1. `image_degrade.produce_ocr_text` 有实现、**没有生产调用点**：图片没以原生视觉
   送出时，模型只拿到工作区路径，屏上那句"没有发给模型"读不出"转成文字了"还是
   "没有这条路"。
2. `agent_headless` 只把 `count/declared` 交给通知：坏图、超预算、提交失败三档在
   headless 上**不可达**，而 `declared is None`（未声明 = Harness 也不发图）那一轮
   干脆一个字都不说。

五条判据（每条都能独立变红）：

* **原生视觉**：声明是 ``True`` 的那一轮**一次都不跑** OCR，正文里没有 OCR 块，
  通知里没有"不是原生视觉"；
* **OCR 降级**：另外两档（明确不支持 / 未声明）在准备 worker 上跑一次本机识别，
  识别出来的文字**带 `LABEL_OCR_TEXT`** 进本轮正文；图片引用照旧进载荷（模型拿到
  的是文字，不是图）；
* **坏图**：候选里拿不出可发送引用的那几份按"没送出"计数，不许在幸存者里算出 0；
* **超预算**：终态点名装不下时，通知改口（不是提交前那句"计划"）；
* **失败**：提交没成功时同样改口；headless 的三档由同一份事实产出。

OCR 引擎在测试里用替身（`image_ocr._engine` 是注入缝）：真引擎要加载 100 MB 级
模型，而这里断言的是"产品把什么交给模型、对用户说了什么"，不是识别精度。
真引擎那一段由报告里的实机记录覆盖。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_attachments as stage_mod  # noqa: E402
from pet.assistant import harness_context as context_mod  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import image_degrade, image_ocr  # noqa: E402
from pet.chat import terminal_reason as reason  # noqa: E402
from pet.screen_capture.ocr import TextBlock  # noqa: E402

from tests.test_assistant_harness_attachments import _release, _send  # noqa: E402

app = QApplication.instance() or QApplication([])


# --------------------------------------------------------------------- 夹具
class _Engine:
    """识别引擎替身：每张图一行一块；`error` 用来模拟引擎失败。"""

    def __init__(self, lines, *, error=None):
        self.lines = list(lines)
        self.error = error
        self.calls: list[int] = []

    def recognize_many(self, images):
        self.calls.append(len(images))
        if self.error is not None:
            raise self.error
        # 每张图：若干行、每行一块（`ocr.recognize_many` 的形状）。
        return [[[TextBlock(str(line), 0.99, ())] for line in self.lines]
                for _image in images]


def _png(path: Path) -> Path:
    """一张真 PNG（本测试自己画出来的字节，不是任何用户素材）。"""
    image = QImage(48, 24, QImage.Format.Format_RGB32)
    image.fill(0xFFFFFFFF)
    assert image.save(str(path), "PNG"), path
    return path


def _attach(panel, path: Path) -> None:
    assert panel.attachments.add_attachments([path]) == [path], path


def test_an_image_with_no_recognized_text_is_empty_text_not_ocr_text(tmp_path):
    """识别跑过、图里没字：`empty_text`，正文里**没有** OCR 块，也不说"拿到了文字"。"""
    png = _png(tmp_path / "blank.png")
    candidate = stage_mod.StagedFile(
        name=png.name, source=str(png), path=str(png),
        relative=".dsh-attachments/t/blank.png", size=png.stat().st_size,
        digest="abc123")

    result = image_ocr.degrade([candidate], engine=_Engine([]))

    assert result.state == image_degrade.DEGRADE_EMPTY_TEXT
    assert result.text == "", "没有文字时不许往正文塞一个空的 OCR 块"
    sentence = image_degrade.degradation_sentence(
        result.state, 1, engine_note=result.note)
    assert image_degrade.LABEL_OCR_TEXT not in sentence
    assert "没有从图里读到文字" in sentence


# ------------------------------------------------------------ 6. headless 三档
@dataclass(frozen=True)
class _Staged:
    name: str
    relative: str
    digest: str
    path: str = ""
    size: int = 0


def test_headless_reaches_bad_image_over_budget_and_submit_failure(tmp_path):
    from pet import agent_headless

    # 一张候选一个引用都没有（= 坏图）：facts 必须数出 1/1，而不是 0/0。
    staged = SimpleNamespace(files=(_Staged("a.png", ".dsh-attachments/t/a.png", ""),))
    context = SimpleNamespace(structured={"attachmentImages": []})
    facts = agent_headless._image_notice_facts(context, staged)
    assert facts is not None
    assert (facts["count"], facts["refused"]) == (1, 1)
    # headless 不跑本机 OCR（Qt-free 契约）：它只能按探针说 not_wired / unavailable。
    assert facts["degraded"] in (
        image_degrade.DEGRADE_NOT_WIRED, image_degrade.DEGRADE_UNAVAILABLE)

    good = {"count": 1, "refused": 0,
            "degraded": facts["degraded"], "engine_note": facts["engine_note"]}
    bad = agent_headless._image_transport_text(False, facts, submitted=True)
    overflow = agent_headless._image_transport_text(
        False, good, submitted=True, over_budget=True)
    # 提交失败只有在"本来会发图"（声明 True）时才是关于图片的新事实；声明 False/None
    # 时图片本来就不发，"未发送"那句已经说完了。
    failed = agent_headless._image_transport_text(True, good, submitted=False)
    undeclared = agent_headless._image_transport_text(None, good)

    assert "其中一部分**没有**送出" in bad
    assert "装不下" in overflow and "计划" not in overflow
    assert "根本没提交成功" in failed
    assert "未声明" in undeclared, "未声明那一轮也要说：Harness 缺省同样不发图"
    assert len({bad, overflow, failed, undeclared}) == 4, "四档不许共用一句话"


def test_headless_without_images_emits_nothing():
    from pet import agent_headless

    staged = SimpleNamespace(files=())
    assert agent_headless._image_notice_facts(
        SimpleNamespace(structured={}), staged) is None
    assert agent_headless._image_transport_text(True, None) == ""
