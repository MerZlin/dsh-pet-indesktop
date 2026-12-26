# -*- coding: utf-8 -*-
"""视频（G6）：headless 那条链**把副本放进工作区**时的那一句。

`pet/agent_headless.py` 会先把附件复制进工作区、再把每一份的路径写进正文。视频这一档
因此不能套用"没有发送"那句（副本确实在那里，写"没发"就是假话），要说的准确事实是
**"送到了工作区、没送到模型"**——模型只看得到路径，看不到画面（它的 `fs.read` 会拿到
"不是图片"的拒读，`crates/pet-kernel/src/media.rs:22-36` 只认四种图片魔数）。
"""
from __future__ import annotations


def test_staged_video_says_workspace_yes_model_no():
    from pet import video_input

    text = video_input.staged_notice("旅行.mp4", None)

    assert "旅行.mp4" in text, text
    assert "工作区" in text, text
    assert "没有发给模型" in text, text
    assert "本版执行引擎还不支持把视频发给模型" in text, text
    assert "Harness" not in text, text
    assert "看不到画面" in text, text


def test_staged_and_refused_sentences_are_not_the_same_sentence():
    """两句必须分开：一句说"没送到工作区"，一句说"送到了工作区但没送到模型"。"""
    from pet import video_input

    assert video_input.staged_notice("a.mp4") != video_input.refusal_text("a.mp4")
    assert "已放进工作区" not in video_input.refusal_text("a.mp4")


def test_the_declaration_reaches_the_staged_sentence_too():
    """三态在 headless 那一侧也要生效（同一个合成函数，不另写一套）。"""
    from pet import video_input

    assert "声明了「支持视频输入」" in video_input.staged_notice("a.mp4", True)
    assert "不支持视频输入" in video_input.staged_notice("a.mp4", False)
