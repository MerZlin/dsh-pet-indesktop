# -*- coding: utf-8 -*-
"""视频输入（台账 G6）：**能声明、能落盘、发不出去就当场说实话**（零 Qt）。

## 这一层为什么存在

4.5 之前视频这件事只到"页面上一句只读事实"（`model_caps.VIDEO_FACT_TEXT` 的旧版）：
字段不落盘、也没有消费方。用户口径是 4.5 不许把东西留给 5.0，所以本模块把那一句话
拆成三件可核的事：

1. **声明**：`harness.connections` 的 `models[i].facts.inputVideo` 是三态模型事实，
   不是传输能力。模型页不显示该字段，仍读取既有值；保存其他字段不改视频事实，缺席仍表示未声明。
2. **判定**：附件链路里"这份文件是不是视频"只有一处判据（:func:`attachment_is_video`，
   按后缀）。
3. **实话**：本版 Harness **没有视频输入面**，所以命中视频的附件必须被当场拒收，并把
   原因说出来 —— 不是静默当图片、不是静默丢、也不是给一个点了会生效的死开关。

## 本版 Harness 到底支不支持视频（结论 + 证据行号）

**不支持。** 四处独立证据（`D:/dsh-pet-4.5/worktrees/harness-4.5`）：

===========================================  ==========================================
`crates/pet-providers/src/capabilities.rs:65-66`  `--capabilities` 只认 `imageInput` /
                                                  `toolCalling` / `thinking`，未知键直接
                                                  `Err`（助手起不来）
`crates/pet-providers/src/capabilities.rs:166`  视频与音频一样被归入"这个 build 不消费
                                                  的事实"，`canonical_key` 折成 `None`
`crates/pet-kernel/src/media.rs:22-36`           `sniff_image_mime` 只认 PNG/JPEG/GIF/WEBP
                                                  四种魔数；`.mp4` 的字节在这里是 `None`
`crates/pet-providers/src/anthropic.rs:733`     `anthropic_messages` 只编码 `image` block
`crates/pet-providers/src/openai.rs:187`        `openai_chat` 只编码 `image_url`
`crates/pet-providers/src/gemini.rs:762`        `gemini_generate_content` 的 `inlineData` 只接图片
`crates/pet-providers/src/responses.rs:727`     `openai_responses` 只编码 `input_image`
===========================================  ==========================================

所以"把视频塞进图片 part"这条捷径不能走，理由按协议分开说（**别把没验过的说成验过**）：

* Anthropic 的 Messages `image` block 只接受图片 MIME；OpenAI 的 `image_url` 是图片位
  ——这两家把 `video/mp4` 塞进去，最可能的结局是 400，或者让模型对着一堆字节编故事；
* Gemini 的 part 形状（`inlineData.mimeType`）**理论上**能带视频 mime，但本仓的适配器
  是按 `pet_kernel::ports::ImagePart` 构造图片 part 的（`gemini.rs:763`），而且**根本没有
  视频字节能走到那一步**：媒体入口 `sniff_image_mime` 只认四种图片魔数。也就是说
  "能带"与"能读到"之间缺的是**整条摄入链**，不是一个 `mimeType` 字符串。
* 上游其它入口（Gemini File API、各家的异步视频面）本机无凭据、无网络核查条件，**未验**。

本模块因此**不做**那个转换，也不假装 `image_url` 能装视频。

`HARNESS_VIDEO_SUPPORTED` 是这条结论的唯一出处；它翻成 ``True`` 的那一天，同批必须
做四件事：扩 `--capabilities` 契约、给各家协议加真视频 part（含上传/引用/回收）、
给媒体层加容器识别、把 :data:`VIDEO_ACCEPTED_BYTES` 换成一整套真实预算
（字节 + 尺寸 + 时长，与 `pet-kernel/src/media.rs:40-70` 的图片三条预算同一套思路）。

## 预算

本版对视频的接收面是 **0 字节**（:data:`VIDEO_ACCEPTED_BYTES`）。这不是"上限很小"，
是"一个字节都不收"：既然送不到模型，任何"超过 N MB 才拒"的话术都会读成"N MB 以内
能发"，那正是把不支持说成"小一点就行"。无上限更不行。将来真接上视频面时，三条预算
（单份字节、单帧/长边、时长）必须与图片同一套口径，并且由拒收路径**真的读**。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

#: 本版 Harness 有没有视频输入面。**不是开关**，是一条可核对的结论（见模块说明）。
HARNESS_VIDEO_SUPPORTED = False

#: 本版对视频的接收面（字节）。0 = 一个字节都不收；理由见模块说明。
VIDEO_ACCEPTED_BYTES = 0

#: 认作视频的后缀。按后缀识别是有意的：判定"这份文件是不是视频"不需要解码容器，
#: 而真正的发送侧判据（本版没有）将来必须按魔数——后缀只是**拒收**的理由分类。
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi"})

#: 设置页「视频输入」那一行旁边**必须**出现的说明。它是这句话的唯一出处：
#: 三态下拉的 tooltip、页面上的说明行、以及将来任何再提这件事的地方都读它。
DECLARATION_CAVEAT = (
    "本版 Harness 的连接协议不支持视频输入；此处只显示已有的模型声明，视频不会发送。"
)

TRISTATE_CHOICES = (
    (None, "未声明"),
    (True, "已声明支持（仅记录）"),
    (False, "已声明不支持"),
)


def attachment_is_video(path) -> bool:
    """这份附件是视频吗（按后缀；`:data:`VIDEO_EXTENSIONS`）。"""
    try:
        return Path(str(path)).suffix.lower() in VIDEO_EXTENSIONS
    except (TypeError, ValueError):  # pragma: no cover - 调用方给的都是 Path
        return False


def video_candidates(paths) -> tuple:
    """这一批里看上去是视频的那几份（保持入参顺序）。"""
    return tuple(item for item in (paths or ()) if attachment_is_video(item))


def _declared_clause(declared: bool | None) -> str:
    if declared is True:
        return ("这个模型在已有记录声明了「支持视频输入」——所以发不出去不是模型的问题，"
                "是本版执行引擎不支持发送视频。")
    if declared is False:
        return "这个模型在已有记录声明了「不支持视频输入」，本版执行引擎也不支持把视频发给模型。"
    return "没有这个模型的视频能力记录。"


def refusal_text(name: str, declared: bool | None = None) -> str:
    """一份视频被拒收时**唯一**那句人话（三态各说各的，但都说清"没发出去"）。

    `declared` 是这条模型的事实表里 `inputVideo` 的三态（``True`` / ``False`` /
    ``None``）。它只改变"这是谁的问题"那一半，**不改变结论**：本版一个字节都不发。
    """
    label = str(name or "").strip() or "这份视频"
    return (f"「{label}」没有发送：本版执行引擎还不支持把视频发给模型。"
            f"{_declared_clause(declared)}"
            f"本版对视频的接收面是 {VIDEO_ACCEPTED_BYTES} 字节——不是上限很小，是一个字节都不收。")


def staged_notice(name: str, declared: bool | None = None) -> str:
    """视频**已经在工作区里**（headless 那条链会先复制副本）时该说的那句。

    与 :func:`refusal_text` 的区别只有一个事实：副本确实进了工作区，所以正文里那句
    "没有发送"会被读成假话。这里说的是"送到了工作区、没送到模型"——模型只看得到路径，
    看不到画面（它的 `fs.read` 会拿到"不是图片"的拒读）。
    """
    label = str(name or "").strip() or "这份视频"
    return (f"「{label}」已放进工作区，但**没有发给模型**：本版执行引擎还不支持把视频"
            f"发给模型。{_declared_clause(declared)}模型只看得到这条路径，看不到画面。")


@dataclass(frozen=True)
class VideoPickGate:
    """这条模型「视频」这一档 → 附件入口当场该怎么做（纯值对象）。

    与图片的 `ImagePickGate` 同一个形状、同一个注入点（附件托盘只认一个可调用），
    区别只有一点：视频**没有**"收下"这一档——三态只改变那句原因，不改变收不收。
    """

    declared: bool | None = None
    accepted_bytes: int = VIDEO_ACCEPTED_BYTES

    @property
    def videos_allowed(self) -> bool:
        """本版永远 ``False``：接收面 0 字节。"""
        return self.accepted_bytes > 0

    def notice(self, name: str) -> str:
        return refusal_text(name, self.declared)

    def refusal_notice(self, names) -> str:
        """一次递进来多份视频：逐份点名（一份都不许消失）。"""
        return "；".join(self.notice(item) for item in (names or ()))


def video_pick_gate(declared: bool | None = None) -> VideoPickGate:
    """三态 → 这一档的判定（纯函数：同一个输入永远同一个答案）。"""
    return VideoPickGate(declared=declared)


def video_pick_gate_for_facts(facts: Mapping[str, Any] | None) -> VideoPickGate:
    """从这条模型的 `facts` 读视频三态（读法与图片同一个 `model_caps.state_of`）。"""
    from .assistant import model_caps

    return video_pick_gate(model_caps.state_of(facts, model_caps.VIDEO_KEY))


__all__ = [
    "DECLARATION_CAVEAT",
    "HARNESS_VIDEO_SUPPORTED",
    "VIDEO_ACCEPTED_BYTES",
    "VIDEO_EXTENSIONS",
    "TRISTATE_CHOICES",
    "VideoPickGate",
    "attachment_is_video",
    "refusal_text",
    "staged_notice",
    "video_candidates",
    "video_pick_gate",
    "video_pick_gate_for_facts",
]
