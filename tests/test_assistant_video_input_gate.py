# -*- coding: utf-8 -*-
"""视频输入链路（台账 G6）：**声明落盘** + **发不出去就当场说实话**。

用户口径：4.5 不许留东西给 5.0。视频这一条在 4.5 之前的状态是"字段不落盘、没有
消费方、页面只有一句只读事实"——那不是落地，那是把决定推给下一版。本文件钉住三件
可核的事，缺一件这条链路就还是半截：

1. **只读回显声明**：模型现有的视频三态原样保留，但没有传输能力时不允许编辑。
   未声明的旧模型保存后继续缺席，不擅自补写声明。
2. **不发假货**：Harness 本版**没有**视频输入面（证据是下面这些行号，不是形容词），
   所以命中视频的附件必须被**当场拒收并说清原因**，不许静默当图片、不许静默丢、
   也不许给一个"选了会生效"的死开关。
3. **有硬上限**：本版对视频的接收面是 **0 字节**（`VIDEO_ACCEPTED_BYTES`）。将来
   Harness 支持视频时必须同批立字节/尺寸/时长三条上限并改这条用例——它不是"很小
   的上限"，而是"今天一个字节都不收"。

Harness 侧证据（`D:/dsh-pet-4.5/worktrees/harness-4.5`）：

- `crates/pet-providers/src/capabilities.rs:65-66` —— `--capabilities` 只认
  `imageInput` / `toolCalling` / `thinking`，未知键直接 `Err`；
- `crates/pet-providers/src/capabilities.rs:166` —— 视频与音频一样是"这个 build
  不消费的事实"，`canonical_key` 把它折成 `None`（既不是槽位也不报错）；
- `crates/pet-kernel/src/media.rs:22-36` —— `sniff_image_mime` 只认 PNG/JPEG/GIF/WEBP
  四种魔数，视频容器的字节在这里是 `None`（"不是这个 harness 能命名的格式"）；
- `crates/pet-providers/src/anthropic.rs:731-738` / `openai.rs:185-190` /
  `gemini.rs:763` —— 三种协议里的图片 part 全是写死的图片形状（`"type": "image"` /
  `image_url` / `image` part 的 `mimeType`），没有一个能表达视频。

为什么全用**延迟导入**：本文件要在改动之前先红——模块顶层 import 一个还不存在的
模块会把整份文件变成 collection error，一个用例都跑不到；放进用例里红才是"这一条
断言今天不成立"。
"""
from __future__ import annotations

import os

import pytest

pytest.importorskip("PySide6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QComboBox,
    QLabel,
    QWidget,
)

from pet.chat.attachments import validate_attachment_additions  # noqa: E402


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


# --------------------------------------------------------------- 0. 契约事实
def test_the_harness_has_no_video_slot_and_the_module_pins_that():
    """本版 Harness 没有视频输入面：这是**结论**，不是"还没查"。

    `HARNESS_VIDEO_SUPPORTED` 是这条结论的唯一出处：产品侧任何"能不能发视频"的判断
    都必须读它，而不是各写一份 `if False`。它变成 `True` 的那一天，同批必须改
    `--capabilities` 契约、`video_input` 的预算与这几条用例。
    """
    from pet.assistant import model_caps
    from pet import video_input

    assert video_input.HARNESS_VIDEO_SUPPORTED is False, (
        "Harness 本版没有视频输入面（capabilities.rs 只认三个键、media.rs 只认四种图片"
        "魔数）；谁的证据变了就同批改这里与报告")
    assert "inputVideo" not in model_caps.CONTRACT_KEYS
    payload = model_caps.capability_payload({
        "imageInput": {"state": "supported"},
        "inputVideo": {"state": "supported"},
    })
    assert "inputVideo" not in (payload or {}), (
        "视频声明**不许**进 --capabilities：未知键会让 Harness 直接 Err（起不来）")


def test_the_acceptance_cap_for_video_is_zero_bytes():
    """硬上限 = 0 字节：不是"上限很小"，是这一版一个字节都不收。

    无上限与假上限都不行：无上限会让将来的人以为可以随便放视频进来；假的上限
    （比如 200MB）读起来像"200MB 以内能发"，那是把不支持说成"小一点就行"。
    """
    from pet import video_input

    assert video_input.VIDEO_ACCEPTED_BYTES == 0, (
        "本版把视频送不到模型（Harness 没有视频 part），接收面就是 0 字节；"
        "将来接真实视频面时必须同批立 字节/尺寸/时长 三条上限")


# --------------------------------------------------------------- 1. 三态判定
def test_the_declared_video_state_changes_the_sentence_and_never_pretends():
    """三态各说各的，但**每一档都说清"本版发不出去"**（不许留一档像"能发"）。"""
    from pet import video_input

    supported = video_input.refusal_text("旅行.mp4", True)
    unsupported = video_input.refusal_text("旅行.mp4", False)
    undeclared = video_input.refusal_text("旅行.mp4", None)
    assert supported != unsupported != undeclared != supported
    for text in (supported, unsupported, undeclared):
        assert "旅行.mp4" in text, text
        assert "没有发送" in text or "没有收" in text, text
    assert "执行引擎" in supported and "不支持" in supported, supported
    assert "声明" in supported, "声明支持的那一档必须点名「这是模型的事，不是模型的错」"
    assert "不支持的" in unsupported or "声明了「不支持" in unsupported, unsupported
    assert "没有这个模型的视频能力记录" in undeclared, undeclared


def test_a_video_attachment_is_refused_with_the_harness_reason(tmp_path):
    """拖一个视频进来：拒收的理由必须是 **Harness 没有视频面**，而不是"暂不支持该格式"。"""
    video = tmp_path / "旅行.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)

    accepted, warnings = validate_attachment_additions([], [str(video)])

    assert accepted == [], "本版发不出视频：不许把它当作附件收下"
    assert len(warnings) == 1, warnings
    text = warnings[0]
    assert "旅行.mp4" in text, text
    assert "执行引擎" in text, f"理由必须点名 Harness（真正发不出去的那一层）：{text}"
    assert "视频" in text, text
    assert "暂不支持 .mp4 的文件格式" not in text, (
        "通用格式话术读不出「模型可能支持、是本版 Harness 发不出去」，等于把原因藏起来")


def test_other_video_containers_are_recognised_too(tmp_path):
    """`.mov/.webm/.mkv/.m4v/.avi` 与 `.mp4` 同一档（按后缀识别，不猜内容）。"""
    from pet import video_input

    for suffix in (".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi"):
        path = tmp_path / f"clip{suffix}"
        path.write_bytes(b"\x00" * 32)
        assert video_input.attachment_is_video(path), suffix
    assert not video_input.attachment_is_video(tmp_path / "shot.png")
    assert not video_input.attachment_is_video(tmp_path / "notes.txt")


# --------------------------------------------------------------- 2. 落盘
def _build(app):
    """复用既有页面的最小替身（与 `test_assistant_model_input_declaration` 同源）。"""
    from tests.test_assistant_model_input_declaration import build

    return build(app)


def _facts(document: dict, model_id: str) -> dict:
    from tests.test_assistant_model_input_declaration import _facts as read

    return read(document, model_id)


def test_the_page_does_not_offer_a_video_declaration(app):
    window, _connection = _build(app)
    combo = window.findChild(QComboBox, "ai-settings-input-video")
    assert combo is None
    window.deleteLater()


def test_saved_video_support_is_preserved_and_never_sent_as_a_flag(app):
    from pet.assistant import harness_session
    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.ai_settings_client import AiSettingsClient, PAGE_MODELS
    from tests.test_assistant_model_input_declaration import FakeConnection

    connection = FakeConnection()
    previous = {"state": "supported", "source": "user"}
    connection.models_document["connections"][0]["models"][0]["facts"]["inputVideo"] = previous
    window = AiSettingsWindow(AiSettingsClient(connection), session_id="session:slot0")
    assert not hasattr(window, "video_state")
    window._on_save(PAGE_MODELS)

    facts = _facts(connection.models_document, "exact-model-a")
    assert facts["inputVideo"] == previous
    payload = harness_session.capability_args(object(), facts)
    assert "inputVideo" not in (payload[-1] if payload else ""), (
        "视频声明不许进 --capabilities（未知键会让 Harness 起不来）")
    window.deleteLater()


def test_an_untouched_model_gains_no_video_fact(app):
    """没动过的模型：**一个字节都不写**（缺席 = 没说过，不是 unknown 记录）。"""
    from pet.assistant.ai_settings_client import PAGE_MODELS

    window, connection = _build(app)
    window._on_save(PAGE_MODELS)
    facts = _facts(connection.models_document, "exact-model-a")
    assert "inputVideo" not in facts, (
        f"用户没说过视频能力，就不许替他写下一条事实：{facts}")
    window.deleteLater()


def test_the_page_has_no_video_explanation(app):
    window, _connection = _build(app)
    assert window.findChild(QLabel, "ai-settings-video-note") is None
    window.deleteLater()


# --------------------------------------------------------------- 3. 托盘入口
def _tray():
    from pet.assistant.harness_attachments import image_pick_gate
    from pet.chat.attachment_tray import AttachmentTray

    host = QWidget()
    tray = AttachmentTray(host, object_name="probe-strip")
    tray.image_gate = lambda: image_pick_gate(True)
    return tray, host, image_pick_gate


def test_the_tray_refuses_a_video_with_the_model_clause(app, tmp_path):
    """托盘的三个入口（拖放/粘贴/「所有文件」）都要在**递进来那一刻**说实话。"""
    video = tmp_path / "旅行.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)

    tray, host, _gate = _tray()
    notices: list[str] = []
    tray.notice.connect(notices.append)

    accepted = tray.add_attachments([str(video)])

    assert accepted == [], "视频不许被收进附件列表（收下就等于假装能发）"
    assert notices, "被拒的视频必须当场说原因，不许静默消失"
    text = "；".join(notices)
    assert "执行引擎" in text, text
    assert "视频" in text, text
    assert "旅行.mp4" in text, text
    tray.deleteLater()
    host.deleteLater()


def test_the_tray_says_whether_the_model_was_declared_able_to_read_video(app, tmp_path):
    """模型被声明「支持视频」时，那句拒收要**点名**这一档（用户才不以为是模型的问题）。"""
    from pet.assistant.harness_attachments import image_pick_gate
    from pet.chat.attachment_tray import AttachmentTray

    video = tmp_path / "旅行.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)

    host = QWidget()
    tray = AttachmentTray(host, object_name="probe-strip")
    tray.image_gate = lambda: image_pick_gate(True, video_declared=True)
    notices: list[str] = []
    tray.notice.connect(notices.append)

    tray.add_attachments([str(video)])

    text = "；".join(notices)
    assert "声明" in text and "支持" in text, text
    tray.deleteLater()
    host.deleteLater()


def test_a_folder_drop_names_the_video_it_could_not_take(tmp_path):
    """拖一个**文件夹**进来：里面那段视频不许无声无息地消失（G6）。

    旧行为是 `expand_folder` 对不支持的格式直接 `continue`——文件夹里 1 张图 + 1 段视频
    时，屏上只多一枚图片芯片，"视频没被收"这件事一个字都没有（计数里也看不出来）。
    现在那条汇总说明必须点名视频，并给出理由（本版 Harness 发不出视频）。
    """
    from pet.chat.attachment_sources import expand_sources

    folder = tmp_path / "行程"
    folder.mkdir()
    (folder / "地图.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    (folder / "旅行.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)

    from pet.chat.attachments import attachment_is_supported

    files, notices = expand_sources([str(folder)], slots=10,
                                    is_supported=attachment_is_supported)

    assert [path.name for path in files] == ["地图.png"], (files, notices)
    text = "，".join(notices)
    assert "视频" in text, f"文件夹展开跳过了视频却不说：{notices}"
    assert "执行引擎" in text, text


def test_the_video_tristate_does_not_borrow_the_image_explanations():
    """视频那枚下拉的候选文案不许照抄图片那一套（"图片不会被发送"在视频行上是错的）。"""
    from pet import video_input
    from pet.assistant import model_caps

    labels = [label for _value, label in video_input.TRISTATE_CHOICES]
    assert all("图片" not in label for label in labels), labels
    assert video_input.TRISTATE_CHOICES != model_caps.TRISTATE_CHOICES
    assert [data for data, _label in video_input.TRISTATE_CHOICES] == [None, True, False]
