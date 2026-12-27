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

from tests.test_assistant_harness_attachments import (  # noqa: E402
    _panel,
    _release,
    _send,
)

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


# ------------------------------------------------------- 1. 原生视觉：不跑 OCR
def test_native_images_never_run_ocr_and_keep_the_plain_wording(tmp_path, monkeypatch):
    panel, lane, fake, _workspace = _panel(tmp_path)
    try:
        monkeypatch.setattr(lane_mod, "image_declaration", lambda _panel: True)
        calls: list = []

        def _fail_engine():
            calls.append("engine")
            raise AssertionError("原生视觉那一轮不许跑 OCR")

        monkeypatch.setattr(image_ocr, "_engine", _fail_engine)
        _attach(panel, _png(tmp_path / "cat.png"))

        _send(panel, lane, text="这张图里是什么")

        assert calls == [], "声明支持看图时，图片是以原生视觉送的，不许再塞一段 OCR"
        context = fake.turns[-1].kwargs["context"]
        assert image_degrade.LABEL_OCR_TEXT not in context.text
        payload = context_mod.payload_for(context)
        assert len(payload["attachments"]) == 1, "图片引用照旧进载荷"
        notice = panel.attachment_notice_text()
        assert "OCR" not in notice
        assert "计划" in notice or "已随本次请求提交" in notice
    finally:
        _release(panel)


# ------------------------------------------------- 2. 未声明/不支持：OCR 降级
@pytest.mark.parametrize("declared", [False, None])
def test_unsent_images_arrive_as_ocr_text_and_never_as_native_vision(
        tmp_path, monkeypatch, declared):
    panel, lane, fake, _workspace = _panel(tmp_path)
    try:
        monkeypatch.setattr(lane_mod, "image_declaration", lambda _panel: declared)
        engine = _Engine(["INVOICE 42", "TOTAL 7"])
        monkeypatch.setattr(image_ocr, "_engine", lambda: engine)
        _attach(panel, _png(tmp_path / "invoice.png"))

        _send(panel, lane, text="这张图里写了什么")

        assert engine.calls == [1], "一批图只起一个识别进程"
        context = fake.turns[-1].kwargs["context"]
        # 文字进的是**本轮正文**，并且逐字带着"不是原生视觉"。
        assert image_degrade.LABEL_OCR_TEXT in context.text
        assert "INVOICE 42" in context.text and "TOTAL 7" in context.text
        assert "不是图片本身" in context.text
        # 图片引用仍然在载荷里（发不发由声明决定），但产品没有假装模型看过图。
        assert len(context_mod.payload_for(context)["attachments"]) == 1
        notice = panel.attachment_notice_text()
        assert image_degrade.LABEL_OCR_TEXT in notice
        assert "没有" in notice
        assert "RapidOCR" in notice
    finally:
        _release(panel)


def test_an_ocr_engine_failure_says_no_text_instead_of_pretending(tmp_path, monkeypatch):
    panel, lane, fake, _workspace = _panel(tmp_path)
    try:
        monkeypatch.setattr(lane_mod, "image_declaration", lambda _panel: False)
        monkeypatch.setattr(image_ocr, "_engine",
                            lambda: _Engine([], error=RuntimeError("models missing")))
        _attach(panel, _png(tmp_path / "invoice.png"))

        _send(panel, lane, text="这张图里写了什么")

        context = fake.turns[-1].kwargs["context"]
        assert image_degrade.LABEL_OCR_TEXT not in context.text, (
            "识别失败时正文里不许出现 OCR 块——那会让模型以为它读到了字")
        notice = panel.attachment_notice_text()
        assert "没有" in notice and "OCR" in notice
        assert image_degrade.LABEL_OCR_TEXT not in notice
    finally:
        _release(panel)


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


# --------------------------------------------------------------- 3. 坏图计数
def test_a_candidate_without_a_usable_reference_is_counted_as_not_sent(
        tmp_path, monkeypatch):
    """候选里有 1 份拿不出摘要：通知必须说"一部分没送出"，而且总数仍是候选数。

    修前 `refused` 是在 `attachmentImages` 的**幸存者**里算的（`count - usable`，
    而 count 就是幸存者数）——永远算出 0，"3 张里 1 张没送出"被说成"2 张全部送出"。
    """
    panel, lane, fake, _workspace = _panel(tmp_path)
    try:
        monkeypatch.setattr(lane_mod, "image_declaration", lambda _panel: False)
        monkeypatch.setattr(image_ocr, "_engine", lambda: _Engine(["TEXT"]))
        real_stage = stage_mod.stage

        def broken_stage(workspace, turn_id, paths, **kwargs):
            result = real_stage(workspace, turn_id, paths, **kwargs)
            if not result.ok:
                return result
            return replace(result, files=tuple(
                replace(item, digest="") for item in result.files))

        monkeypatch.setattr(stage_mod, "stage", broken_stage)
        _attach(panel, _png(tmp_path / "broken.png"))

        _send(panel, lane, text="看图")

        notice = panel.attachment_notice_text()
        assert "其中一部分**没有**送出" in notice, notice
        payload = context_mod.payload_for(fake.turns[-1].kwargs["context"])
        assert payload["attachments"][0]["sha256"] == "", (
            "这一份就是拿不出摘要的那一份（产品侧事实）")
    finally:
        _release(panel)


# --------------------------------------------------------- 4/5. 终态两档改口
def test_the_context_overflow_terminal_rewrites_the_image_notice(tmp_path, monkeypatch):
    from pet.assistant import harness_session as session_mod
    from tests.test_assistant_harness_attachments import _DoneView

    panel, lane, _fake, _workspace = _panel(tmp_path)
    try:
        monkeypatch.setattr(lane_mod, "image_declaration", lambda _panel: False)
        monkeypatch.setattr(image_ocr, "_engine", lambda: _Engine(["TEXT"]))
        _attach(panel, _png(tmp_path / "invoice.png"))
        _send(panel, lane, text="看图")
        assert "装不下" not in panel.attachment_notice_text()

        view = _DoneView(
            session_id=lane.harness_session_id(),
            branch_id=lane._current_recall_branch() or session_mod.BRANCH_DEFAULT,
            turn_id=getattr(lane.turn, "harness_turn_id", ""))
        view.reason_codes = (reason.REASON_CONTEXT_OVERFLOW,)
        lane.on_terminal(view)

        notice = panel.attachment_notice_text()
        assert "装不下" in notice, notice
        assert "计划" not in notice
    finally:
        _release(panel)


def test_a_failed_submit_says_the_images_never_went(tmp_path, monkeypatch):
    panel, lane, fake, _workspace = _panel(tmp_path)
    try:
        # 声明支持看图 → 图片本来会随请求送出；这一句没提交成功 ⇒ 它们确定没送出。
        monkeypatch.setattr(lane_mod, "image_declaration", lambda _panel: True)
        _attach(panel, _png(tmp_path / "invoice.png"))

        def refuse(_text, **_kwargs):
            raise RuntimeError("submit refused")

        monkeypatch.setattr(fake, "submit_turn", refuse)
        _send(panel, lane, text="看图")

        notice = panel.attachment_notice_text()
        assert "根本没提交成功" in notice, notice
        assert "模型没有收到" in notice
    finally:
        _release(panel)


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
