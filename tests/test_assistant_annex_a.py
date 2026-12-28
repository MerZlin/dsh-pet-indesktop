# -*- coding: utf-8 -*-
"""附项 A（1/2/4/5）：把"让用户自己去找"的四条收成产品内的真实入口。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` 附项 A）：
① 定时任务不该让普通用户去右键菜单里找；② 额外可读目录不该"只在配置文件里设置"；
④ 换引擎不该只甩一句"重启才生效"；⑤ 核对/故障时不给"看这一轮记录"的入口。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from pet.assistant import settings_copy  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(n: int = 6) -> None:
    for _ in range(n):
        app.processEvents()


# ---------------------------------------------------------------- ① 定时任务入口
def test_the_exec_page_has_a_real_scheduler_entry(tmp_path):
    from pet.assistant.execution_page import ExecutionPage

    opened: list[int] = []
    page = ExecutionPage(Config(base=tmp_path / "cfg"),
                         on_open_scheduler=lambda: opened.append(1))
    try:
        buttons = [b for b in page.findChildren(QPushButton)
                   if b.objectName() == "assistantOpenScheduler"]
        assert buttons, "对话偏好页没有定时任务入口"
        button = buttons[0]
        assert button.text() == settings_copy.EXEC_SCHEDULER_OPEN
        button.click()
        assert opened == [1], "按钮没有真的打开调度设置"
        # 文案不再把用户送去右键菜单
        said = settings_copy.EXEC_SCHEDULER_DESC
        assert "右键菜单" not in said, said
    finally:
        page.deleteLater()


def test_without_a_host_the_scheduler_button_says_why_it_cannot(tmp_path):
    from pet.assistant.execution_page import ExecutionPage

    page = ExecutionPage(Config(base=tmp_path / "cfg"))
    try:
        button = next(b for b in page.findChildren(QPushButton)
                      if b.objectName() == "assistantOpenScheduler")
        assert button.isEnabled() is False, "拿不到入口时装成能按"
        assert "这个窗口" in button.toolTip() or "接不上" in button.toolTip(), button.toolTip()
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- ② 额外可读目录
def test_extra_read_dirs_can_be_added_and_removed_in_page(tmp_path):
    from pet.assistant.extra_read_dirs import ExtraReadDirsEditor, read_roots, write_roots

    config = Config(base=tmp_path / "cfg")
    write_roots(config, [str(tmp_path / "one")])
    assert read_roots(config) == [str(tmp_path / "one")]

    editor = ExtraReadDirsEditor(config)
    try:
        editor.add_root(str(tmp_path / "two"))
        _pump()
        assert read_roots(config) == [str(tmp_path / "one"), str(tmp_path / "two")]
        editor.remove_root(str(tmp_path / "one"))
        _pump()
        assert read_roots(config) == [str(tmp_path / "two")]
        # 单一 writer：仍然写的是同一个既有键（不新开第二份配置）
        assert "two" in str(config.get("chat_agent_fs_roots", ""))
    finally:
        editor.deleteLater()


def test_the_extra_dirs_copy_no_longer_says_config_file_only():
    assert "配置文件" not in settings_copy.ADVANCED_DIAG_EXTRA_DIRS
    assert "文件夹" in settings_copy.ADVANCED_DIAG_EXTRA_DIRS or "目录" in settings_copy.ADVANCED_DIAG_EXTRA_DIRS
