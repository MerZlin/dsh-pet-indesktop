# -*- coding: utf-8 -*-
"""附件选择器**当场**知道这个模型能不能看图（台账 F2 / H0-W66）。

改前的缺口是"事后才说"：`harness_lane._report_image_transport` 会在**发出去之后**
说清图片有没有真的送达，但挑附件那一刻，选择器对模型的 `input_image` 三态一无所知
——用户可以先挑三张图、按下发送，才在状态行读到"这个模型不能看图"。

本文件钉三态的**界面事实**，判据全部来自权威库那份 `harness.connections` 文档的真实
读取（与起进程那份 `--capabilities` 同源），不是替身字符串：

* `unsupported`：选择器里没有图片这一档、按钮的悬停/无障碍名写着下一步；绕过选择器
  进来的图片**不收**并当场说原因 + 下一步（不许静默丢，也不许等发出去之后再说）；
* `unknown`：图片照收，但收下的那一刻就说"没声明过、发出去会被当成附件说明文字"；
* `supported`：一切照旧（选择器与提示都不出现第二句话）。

"下一步"必须可操作：字面里要有「换一个支持图片的模型」，
否则用户照着找不着。
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_attachments as attach_mod  # noqa: E402
from pet.assistant import harness_session, panel as asst_panel  # noqa: E402
from pet.chat import attachments as chat_attachments  # noqa: E402
from pet.chat.attachment_tray import AttachmentTray  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 三态各一份（与 `model_caps.state_name()` 同字面）。
STATES = ("supported", "unsupported", "unknown")

#: 下一步必须告诉用户可执行的替代动作。
NEXT_STEP_WORDS = ("换一个支持图片的模型",)

#: 选择器里"图片这一档"的后缀（改成过滤器就必须把这些都摘掉）。
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")


def _write_model_document(config, state: str) -> None:
    """把「这条连接那个模型」的能力事实写进权威库（与设置页写的是同一张表同一列）。"""
    root = harness_session.harness_root(config)
    root.mkdir(parents=True, exist_ok=True)
    document = {
        "connections": [{
            "connectionId": "conn:f2",
            "protocol": "openai_chat",
            "baseUrl": "https://api.example.invalid/v1",
            "models": [{
                "id": "model-f2",
                "facts": {"imageInput": {"state": state, "value": None, "source": "user"}},
            }],
        }],
        "assistantModelRef": {"connectionId": "conn:f2", "modelId": "model-f2"},
    }
    with sqlite3.connect(root / "harness.sqlite3") as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS config_documents "
            "(namespace TEXT PRIMARY KEY, document TEXT)")
        connection.execute(
            "INSERT OR REPLACE INTO config_documents (namespace, document) VALUES (?, ?)",
            ("harness.connections", json.dumps(document)))


def _config(tmp_path, state: str) -> Config:
    config = Config(base=tmp_path)
    _write_model_document(config, state)
    return config


def _png(root: Path, name: str = "shot.png") -> Path:
    """真的 PNG 字节（假字节会让芯片的图标加载在 stderr 里喊 libpng 错误）。"""
    image = QImage(8, 8, QImage.Format.Format_RGB32)
    image.fill(QColor(10, 120, 200))
    path = root / name
    assert image.save(str(path), "PNG")
    return path


def _text_file(root: Path, name: str = "notes.txt") -> Path:
    path = root / name
    path.write_text("hello", encoding="utf-8")
    return path


def _tray(gate) -> AttachmentTray:
    tray = AttachmentTray()
    tray.image_gate = (lambda: gate)
    return tray


def _captured_filter(panel) -> str:
    """点一次「添加附件」，把**真正交给选择器**的过滤串截下来（不发真窗口）。"""
    seen: dict[str, str] = {}

    class _Dialog:
        @staticmethod
        def getOpenFileNames(parent, title, directory, filters):
            seen["filters"] = filters
            return [], ""

    original = asst_panel.QFileDialog
    asst_panel.QFileDialog = _Dialog
    try:
        panel.choose_attachments()
    finally:
        asst_panel.QFileDialog = original
    return seen["filters"]


# ---------------------------------------------------------------- 判据来源
def test_declaration_comes_from_the_saved_model_document(tmp_path) -> None:
    """三态读的是权威库那一格（与 `--capabilities` 同一份），不是别处的推断。"""
    expected = {"supported": True, "unsupported": False, "unknown": None}
    for state in STATES:
        config = _config(tmp_path / state, state)
        provider = getattr(config.chat_settings(), "active_config", None)
        assert harness_session.image_input_declared(
            provider, config=config) is expected[state], state


# ---------------------------------------------------------------- 纯判据
def test_gate_three_states() -> None:
    supported = attach_mod.image_pick_gate(True)
    assert supported.state == "supported"
    assert supported.images_allowed is True
    assert supported.button_hint == "添加文件"
    assert supported.picker_notice == ""

    unknown = attach_mod.image_pick_gate(None)
    assert unknown.state == "unknown"
    assert unknown.images_allowed is True
    assert "没声明过" in unknown.button_hint
    assert "附件说明文字" in unknown.accepted_notice(2)
    assert all(word in unknown.accepted_notice(2) for word in NEXT_STEP_WORDS)

    blocked = attach_mod.image_pick_gate(False)
    assert blocked.state == "unsupported"
    assert blocked.images_allowed is False
    assert all(word in blocked.button_hint for word in NEXT_STEP_WORDS)
    assert all(word in blocked.picker_notice for word in NEXT_STEP_WORDS)
    assert "2" in blocked.refusal_notice(2)


def test_picker_filter_drops_only_images() -> None:
    everything = chat_attachments.dialog_filter()
    same = attach_mod.picker_filter_for(everything, allow_images=True)
    assert same == everything
    without = attach_mod.picker_filter_for(everything, allow_images=False)
    assert not [suffix for suffix in IMAGE_SUFFIXES if f"*{suffix}" in without], without
    for suffix in (".txt", ".docx", ".pdf", ".xlsx", ".pptx", ".zip"):
        assert f"*{suffix}" in without, suffix


# ---------------------------------------------------------------- 托盘（三条入口共用）
def test_tray_refuses_images_when_unsupported(tmp_path) -> None:
    """拖放 / 粘贴 / 「所有文件」里挑的图片都一样：不收，但当场说清原因与下一步。"""
    gate = attach_mod.image_pick_gate(False)
    tray = _tray(gate)
    notices: list[str] = []
    tray.notice.connect(notices.append)
    image = _png(tmp_path)
    text = _text_file(tmp_path)
    accepted = tray.add_attachments([str(image), str(text)])
    assert [Path(item).name for item in accepted] == [text.name]
    joined = "；".join(notices)
    assert "图片" in joined and str(image.name) in tray.rejected_note.toolTip()
    assert all(word in joined for word in NEXT_STEP_WORDS)


def test_tray_keeps_images_but_says_unknown(tmp_path) -> None:
    gate = attach_mod.image_pick_gate(None)
    tray = _tray(gate)
    notices: list[str] = []
    tray.notice.connect(notices.append)
    image = _png(tmp_path)
    accepted = tray.add_attachments([str(image)])
    assert [Path(item).name for item in accepted] == [image.name]
    joined = "；".join(notices)
    assert "没声明过" in joined and "附件说明文字" in joined
    assert all(word in joined for word in NEXT_STEP_WORDS)


def test_tray_keeps_images_silently_when_supported(tmp_path) -> None:
    tray = _tray(attach_mod.image_pick_gate(True))
    notices: list[str] = []
    tray.notice.connect(notices.append)
    image = _png(tmp_path)
    assert [Path(item).name for item in tray.add_attachments([str(image)])] == [image.name]
    assert notices == []


# ---------------------------------------------------------------- 面板（真控件）
def _panel(tmp_path, state: str):
    config = _config(tmp_path, state)
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    panel.show()
    _pump_deferred()
    panel.refresh_status()  # 设置保存后就是这一句（`_on_settings_saved`）
    return panel


def test_panel_picker_hides_images_when_unsupported(tmp_path) -> None:
    panel = _panel(tmp_path, "unsupported")
    filters = _captured_filter(panel)
    assert not [suffix for suffix in IMAGE_SUFFIXES if f"*{suffix}" in filters], filters
    assert "*.txt" in filters
    notice = panel.attachment_notice_text()
    assert "不能看图" in notice
    assert all(word in notice for word in NEXT_STEP_WORDS)
    button = panel.attach_button
    assert all(word in button.toolTip() for word in NEXT_STEP_WORDS)
    assert all(word in button.accessibleName() for word in NEXT_STEP_WORDS)


def test_panel_picker_keeps_images_when_unknown(tmp_path) -> None:
    panel = _panel(tmp_path, "unknown")
    filters = _captured_filter(panel)
    assert all(f"*{suffix}" in filters for suffix in IMAGE_SUFFIXES), filters
    assert panel.attachment_notice_text() == ""
    assert "没声明过" in panel.attach_button.toolTip()


def test_panel_picker_unchanged_when_supported(tmp_path) -> None:
    panel = _panel(tmp_path, "supported")
    filters = _captured_filter(panel)
    assert filters == chat_attachments.dialog_filter()
    assert panel.attachment_notice_text() == ""
    assert panel.attach_button.toolTip() == "添加文件"


def test_panel_add_attachments_refuses_images_when_unsupported(tmp_path) -> None:
    """绕过选择器进来的图片（拖放/粘贴）在面板上也是同一句原因 + 同一条下一步。"""
    panel = _panel(tmp_path, "unsupported")
    image = _png(tmp_path)
    accepted = panel.add_attachments([str(image)])
    assert accepted == []
    notice = panel.attachment_notice_text()
    assert "图片" in notice
    assert all(word in notice for word in NEXT_STEP_WORDS)
