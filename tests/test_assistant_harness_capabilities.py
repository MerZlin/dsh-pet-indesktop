# -*- coding: utf-8 -*-
"""D4.5-A9 产品侧：**能力声明**、**图片进提交载荷**、**超窗终态的人话**。

这一批要钉住的三件事（每条都能独立变红）：

1. **能力声明只有一条来源**：产品不猜模型能力，只把用户**已经做过的那条选择**
   （视觉路由：聊天模型自己看图 / 另配视觉端点 / 没配）翻成 `--capabilities`。没配 ≠
   不支持——那两种情况 Harness 要给出的下一步完全不同。
2. **图片不是"摊成文本"**：图片副本以 `{kind,path,bytes,sha256}` 进 `payload.attachments`，
   由 Harness 按声明决定真发还是明说未发；产品侧不许再把它当成"线缆上表达不了"丢掉
   （`unmapped` 只留给**没有副本可引用**的那一轮）。
3. **"装不下"与"没做成"是两句话**：`context_overflow_unrecoverable` 映射到
   `turn_context_overflow`，措辞与「完成」「这一轮没做成」都不同，并指出用户能改的
   三件事（窗口/任务长度/附件）。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import harness_attachments as stage_mod  # noqa: E402
from pet.assistant import harness_context as context_mod  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_projection as projection_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import terminal_report as report_mod  # noqa: E402
from pet.chat import terminal_reason as reason  # noqa: E402

# A real 1×1 PNG: the bytes are what the payload's digest has to match.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2d2b400000000049454e44ae426082"
)


class _Provider:
    """`ProviderConfig` 的最小形状（只看视觉路由要用的那几个字段）。

    三个真实的取值组合，分别对应 `chat.agent_screen.vision_route` 的三条路由：

    * 本身多模态的聊天模型（`kimi-k2` 这类不映射到视觉模型的名字）→ `chat_inline`；
    * 文本聊天模型 + 另配了**带 Key 的**视觉端点 → `vision_endpoint`；
    * 文本聊天模型 + 视觉端点没有 Key（用户没配完）→ `none`。
    """

    def __init__(self, *, same=True, vision_model="", model="kimi-k2",
                 base_url="https://api.moonshot.cn/v1", vision_base_url="",
                 vision_api_key="", max_tokens=2048, context_window=None,
                 max_output_tokens=None):
        self.vision_same_as_chat = same
        self.vision_model = vision_model
        self.model = model
        self.base_url = base_url
        self.vision_base_url = vision_base_url
        self.vision_api_key = vision_api_key
        self.vision_api_key_ref = ""
        self.api_key = "sk-test"
        self.api_key_ref = ""
        self.max_tokens = max_tokens
        self.context_window = context_window
        self.max_output_tokens = max_output_tokens


class _Config:
    """只用 `get` 的配置替身（`harness_context.build` 的每个旁路都会读它）。"""

    def __init__(self, **values):
        self._values = dict(values)

    def get(self, key, default=None):
        return self._values.get(key, default)


# ---------------------------------------------------------------- 1. 能力声明
def test_the_capability_declaration_follows_the_users_vision_route():
    """三种路由 → 三种声明，"没配"绝不写成"不支持"。"""
    from pet.chat.agent_screen import vision_route

    multimodal = _Provider(model="kimi-k2")
    assert vision_route(multimodal) == "chat_inline"
    assert session_mod.capability_args(multimodal) == (
        session_mod.CAPABILITIES_FLAG, json.dumps({"imageInput": True}))

    # 文本聊天模型 + 另配了带 Key 的视觉端点：聊天模型本身不看图 → 明确声明不支持。
    separate = _Provider(same=False, model="deepseek-v4-flash",
                         base_url="https://api.deepseek.com",
                         vision_base_url="https://api.deepseek.com", vision_api_key="sk-v")
    assert vision_route(separate) == "vision_endpoint"
    assert session_mod.capability_args(separate) == (
        session_mod.CAPABILITIES_FLAG, json.dumps({"imageInput": False}))

    # 视觉端点没有 Key（没配完）：什么都不声明，交给 Harness 说"未声明"。
    unfinished = _Provider(same=False, model="deepseek-v4-flash",
                           base_url="https://api.deepseek.com")
    assert vision_route(unfinished) == "none"
    assert session_mod.capability_args(unfinished) == ()


def test_the_provider_cli_carries_the_declaration_and_nothing_when_undeclared():
    def cli_for(provider):
        class _Settings:
            active_config = provider

        class _Cfg(_Config):
            def chat_settings(self):
                return _Settings()

        return session_mod.provider_cli_detail(_Cfg())

    argv, _env, refusal = cli_for(_Provider(model="kimi-k2"))
    assert refusal == ""
    assert session_mod.CAPABILITIES_FLAG in argv
    value = argv[argv.index(session_mod.CAPABILITIES_FLAG) + 1]
    assert json.loads(value) == {"imageInput": True}

    # 未声明的那一路：参数里没有 --capabilities（不是空串、不是 false）。
    argv, _env, refusal = cli_for(
        _Provider(same=False, model="deepseek-v4-flash",
                  base_url="https://api.deepseek.com"))
    assert refusal == ""
    assert session_mod.CAPABILITIES_FLAG not in argv


# ---------------------------------------------------------------- 2. 图片进载荷
def test_the_shipped_default_provider_declares_the_image_input_it_actually_has():
    """出厂的 DeepSeek 配置：**用户的勾选是「视觉模型同聊天模型」，声明就该是 true**。

    修前这里产出 `{"imageInput": false}`（= "模型不支持图像输入"），根源不是用户的选择，
    而是 `resolve_vision_model` 把 `deepseek-v4-flash` 按名字换成了
    `deepseek-v4-flash-vision-exp`，于是 `vision_route` 判成"另配视觉端点"。可这条派生
    出来的**只是旧屏幕视觉功能要用的模型名**（A2：能力不由模型名推断），它不是用户对聊天
    模型说过的任何一句话；Harness 里只有一个模型，图片就是发给它。实测（H0-D §2.4）该端点
    该模型 4×4 图答对、夹具 plate 答对——"不支持"与线路事实相反。
    """
    from pet.chat.agent_screen import vision_route

    shipped = _Provider(model="deepseek-v4-flash",
                        base_url="https://api.deepseek.com",
                        same=True, vision_model="")
    # 路由本身不动：它继续给旧屏幕视觉功能挑 `-vision-exp`（那条链不在本批里改）。
    assert vision_route(shipped) == "vision_endpoint"
    # 声明跟着用户的勾选走，而不是跟着派生出来的模型名走。
    assert session_mod.capability_args(shipped) == (
        session_mod.CAPABILITIES_FLAG, json.dumps({"imageInput": True}))
    # 面板/通知读的是同一份声明（F04 的唯一来源）。
    assert session_mod.image_input_declared(shipped) is True


def test_an_image_attachment_travels_as_a_reference_with_its_own_bytes_digest(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    turn_dir = workspace / stage_mod.ATTACHMENTS_DIR_NAME / "turn-a9"
    turn_dir.mkdir(parents=True)
    source = tmp_path / "cat.png"
    source.write_bytes(PNG)

    staged = stage_mod.stage(workspace, "turn-a9", [source])
    assert staged.ok, staged.problems
    candidates = stage_mod.image_candidates(staged.files)
    assert len(candidates) == 1, candidates
    staged_file = candidates[0]
    assert staged_file.size == len(PNG)

    context = context_mod.build(
        _Config(), session=None, user_text="这张图里是什么？",
        files_text=staged.text_block(), files=staged.relative_paths(),
        images=candidates)
    images = context.structured["attachmentImages"]
    assert len(images) == 1
    assert images[0]["kind"] == "image"
    assert images[0]["path"] == staged_file.relative
    assert images[0]["bytes"] == len(PNG)
    # 摘要的**线路形状**是 `sha256:<64 hex>`（提交契约里的摘要形状）：账本记裸 hex，
    # 而 `payload.attachments[].sha256` 必须带前缀，否则 Harness 在提交期按名字拒
    # （D4.5-C1 实机第一轮就是这么撞出来的：`attachments[0].sha256 must be
    # `sha256:<64 hex characters>``）。这里钉住的正是归一化之后的那一份。
    assert images[0]["sha256"] == f"sha256:{staged_file.digest}"
    assert images[0]["sha256"] == "sha256:" + hashlib.sha256(PNG).hexdigest()

    payload = context_mod.payload_for(context)
    assert payload["attachments"] == images, "图片必须进提交载荷（按声明发不发由 Harness 定）"
    # 图片不再被当成"线缆上表达不了"的东西丢掉。
    assert not any(item.get("kind") == context_mod.UNMAPPED_IMAGE
                   for item in context.unmapped)
    # 正文里仍然明确写着它在工作区的哪条路径（模型可以按路径读）。
    assert staged_file.relative in context.text


def test_a_non_image_attachment_is_not_offered_as_an_image(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / stage_mod.ATTACHMENTS_DIR_NAME / "turn-a9").mkdir(parents=True)
    doc = tmp_path / "notes.txt"
    doc.write_text("纯文本", encoding="utf-8")

    staged = stage_mod.stage(workspace, "turn-a9", [doc])
    assert staged.ok, staged.problems
    assert stage_mod.image_candidates(staged.files) == ()


def test_a_text_only_turn_carries_no_attachments_key_at_all():
    context = context_mod.build(_Config(), session=None, user_text="你好")
    payload = context_mod.payload_for(context)
    assert "attachments" not in payload, "纯文字轮的载荷一个字节都不变"


def test_an_image_with_no_workspace_copy_is_still_reported_as_unmapped():
    """没法引用副本的那一轮：照旧进 `unmapped`（**不静默丢**）。"""
    class _Attachment:
        prompt = ""
        images = ({"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},)

    context = context_mod.build(
        _Config(), session=None, user_text="看图", attachment=_Attachment())
    assert any(item.get("kind") == context_mod.UNMAPPED_IMAGE for item in context.unmapped)
    assert "attachments" not in context_mod.payload_for(context)


def test_the_notice_says_whether_the_image_actually_went():
    """H0-F04：窄签名只说**计划**；"发出了"必须由提交结果那一档来说。"""
    planned = lane_mod.image_transport_notice(2, True)
    unsent = lane_mod.image_transport_notice(2, False)
    # 提交之前不许说"已发送"（修前这里断言的正是那句假话）。
    assert "已按你的设置作为图片随请求发送" not in planned
    assert "计划" in planned
    from pet.assistant import image_degrade as degrade_mod

    planned_degraded = lane_mod.image_transport_notice(
        2, True, degraded=degrade_mod.DEGRADE_UNAVAILABLE, engine_note="本机没有 OCR 模型")
    assert planned_degraded == planned
    assert "没有作为图片送出" not in planned_degraded
    assert "OCR" not in planned_degraded
    sent = lane_mod.image_transport_notice(2, True, submitted=True)
    assert "已随本次请求提交" in sent
    assert sent != planned
    assert "没有" in unsent and "未发送" in unsent
    # 未发送那句必须给出可操作的下一步，而不是让用户以为模型看过。
    assert "视觉路由" in unsent and "使用聊天模型看图" in unsent
    assert sent != unsent


# ---------------------------------------------------------------- 3. 超窗终态
def test_context_overflow_is_its_own_sentence_with_actionable_next_steps():
    assert (projection_mod.HARNESS_REASON_MAP["context_overflow_unrecoverable"]
            == reason.REASON_CONTEXT_OVERFLOW)
    assert reason.REASON_CONTEXT_OVERFLOW in reason.REASONS
    headline, detail = report_mod._TEXTS[reason.REASON_CONTEXT_OVERFLOW][:2]
    assert "装不进" in headline
    body = report_mod._TEXTS[reason.REASON_CONTEXT_OVERFLOW][2]
    for actionable in ("上下文窗口", "缩短任务", "附件"):
        assert actionable in body, body
    # 与「完成」「这一轮没做成」「压缩后答成」都不共用一句话。
    others = {report_mod._TEXTS[code][0] for code in report_mod._TEXTS
              if code != reason.REASON_CONTEXT_OVERFLOW}
    assert headline not in others
    assert report_mod._TEXTS[reason.REASON_CONTEXT_OVERFLOW][0] != \
        report_mod._TEXTS[reason.REASON_FAILED][0]
