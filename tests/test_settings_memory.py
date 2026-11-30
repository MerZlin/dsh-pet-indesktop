# -*- coding: utf-8 -*-
"""设置页「回收内存」两行（issue #377 第 2 项）：阈值 + 跳过前台程序。

行与控件由 ``pet/settings_memory.py`` 自建（``modern_settings_dialog`` 只接线），
分组位置由 ``test_settings_ia_first_cut`` 钉住。本文件管**行为契约**，按
``docs/SETTINGS-CHANGE-GATES.md`` 的准出逐条覆盖：

1. 默认值（50 MB / 跳过前台开）与控件形态；
2. 持久化 round trip：改控件 → ``_write_config`` 落盘 → 重开对话框仍是改后的值；
3. 生效：保存后 ``trigger_memory_trim`` 把新值交给后台 worker（不是死开关）；
4. 文案：降低阈值只扩大**候选范围**，不承诺清理出更多内存；
5. 依赖 / 门控：``system_tools`` 模块未激活时不构造行、也不写回；
6. 平台 capability：三端同建（两个键都与平台无关，仅执行层限 Windows）；
7. 搜索：搜「回收内存」能命中这两行；
8. 恢复：单项「改回默认」把控件设回默认值（不写盘，落盘仍走关闭闸门）。
"""
from __future__ import annotations

import inspect
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import pet.modern_settings_dialog as settings_mod  # noqa: E402
from pet import feature_activation as fa  # noqa: E402
from pet import memory_trim, settings_memory  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.context_menus import shared as shared_mod  # noqa: E402
from pet.settings_widgets import SettingRow  # noqa: E402

app = QApplication.instance() or QApplication([])

ROW_KEYS = ("mem_min_size_mb", "mem_skip_foreground")


def _dialog(tmp_path, monkeypatch, *, include_ai=True):
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    return settings_mod.ModernSettingsDialog(
        Config(base=tmp_path), include_ai=include_ai)


def _row(dialog, key: str) -> SettingRow:
    row = dialog.findChild(SettingRow, f"settingRow_{key}")
    assert row is not None, f"常规域「回收内存」必须有 {key} 这一行"
    return row


@pytest.fixture
def dialog(tmp_path, monkeypatch):
    dlg = _dialog(tmp_path, monkeypatch)
    yield dlg
    dlg.close()
    app.processEvents()


# ---------------------------------------------------------------- ① 默认值 / 形态
def test_rows_default_to_documented_values(dialog):
    threshold = _row(dialog, "mem_min_size_mb")
    skip = _row(dialog, "mem_skip_foreground")

    assert threshold.control.value() == int(memory_trim.DEFAULT_MIN_SIZE_MB) == 50
    # 上下限与执行层是同一份常量：界面能填的值必须真的能生效
    assert threshold.control.minimum() == 0
    assert threshold.control.maximum() == int(memory_trim.MIN_SIZE_MB_MAX) == 8192
    assert threshold.control.suffix() == " MB"
    assert skip.control.isChecked() is True
    # 两个键都是全局键（不在 PER_PET_SETTING_KEYS 里）⇒ 行内标注作用域
    for row in (threshold, skip):
        assert "影响所有桌宠" in row.scope_note.text()


def test_dirty_threshold_is_clamped_before_it_reaches_the_control():
    """手改配置里的脏阈值不许把控件顶到区间之外（与执行层同一份归一化）。"""

    class _Cfg:
        def __init__(self, value):
            self.value = value

        def get(self, key, default=None):
            return self.value

    assert settings_memory._threshold_mb(_Cfg(10 ** 9)) == int(memory_trim.MIN_SIZE_MB_MAX)
    assert settings_memory._threshold_mb(_Cfg(-5)) == 0
    assert settings_memory._threshold_mb(_Cfg("abc")) == int(memory_trim.DEFAULT_MIN_SIZE_MB)
    assert settings_memory._threshold_mb(_Cfg(120.7)) == 121


# ---------------------------------------------------------------- ② 文案契约
def test_threshold_copy_says_wider_range_is_not_more_memory(dialog):
    """门禁要求的这句必须逐字在行里：降低阈值只扩大目标范围，不代表清理更多内存。"""
    hint = _row(dialog, "mem_min_size_mb").hint_label.text()

    assert "候选范围" in hint
    assert "不代表能清理出更多内存" in hint
    assert "右键菜单「回收内存」" in hint, "这一行要说清它管的是哪个动作"


def test_skip_foreground_copy_says_what_turning_it_off_does(dialog):
    hint = _row(dialog, "mem_skip_foreground").hint_label.text()

    assert "你正在用的那个程序" in hint
    assert "回收内存" in hint, "这一行同样要说清它管的是哪个动作"
    assert "关掉后前台程序也处理" in hint


def test_no_row_promises_cache_or_elevation(dialog):
    """范围裁剪：没实现的系统缓存/备用列表清理与提权，文案里一个字都不许承诺。"""
    text = "\n".join(
        _row(dialog, key).hint_label.text() for key in ROW_KEYS)

    for forbidden in ("系统缓存", "备用列表", "管理员", "提权"):
        assert forbidden not in text


# ---------------------------------------------------------------- ③ 保存 / 生效
def test_saving_round_trips_to_disk(tmp_path, monkeypatch):
    cfg = Config(base=tmp_path)
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dlg = settings_mod.ModernSettingsDialog(cfg, include_ai=False)
    try:
        _row(dlg, "mem_min_size_mb").control.setValue(120)
        _row(dlg, "mem_skip_foreground").control.setChecked(False)
        assert dlg._write_config() is True
    finally:
        dlg.close()
        app.processEvents()

    on_disk = Config(base=tmp_path)
    assert on_disk.get("mem_min_size_mb") == 120.0
    assert on_disk.get("mem_skip_foreground") is False

    reopened = _dialog(tmp_path, monkeypatch, include_ai=False)
    try:
        assert _row(reopened, "mem_min_size_mb").control.value() == 120
        assert _row(reopened, "mem_skip_foreground").control.isChecked() is False
    finally:
        reopened.close()
        app.processEvents()


def test_saved_values_reach_the_background_worker(tmp_path, monkeypatch):
    """生效口径：菜单动作读到的是**刚存到盘上**的那两个值（不是另一份真值）。"""
    cfg = Config(base=tmp_path)
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dlg = settings_mod.ModernSettingsDialog(cfg, include_ai=False)
    try:
        _row(dlg, "mem_min_size_mb").control.setValue(77)
        _row(dlg, "mem_skip_foreground").control.setChecked(False)
        assert dlg._write_config() is True
    finally:
        dlg.close()
        app.processEvents()

    # 运行期读的是主进程自己那份 Config（设置进程另开一份）：这里从磁盘重读，
    # 模拟"设置窗写盘 → 主进程那一份读到新值"。
    runtime_cfg = Config(base=tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        memory_trim, "run_in_background",
        lambda on_report, **kwargs: calls.append(kwargs),
    )

    class _Pet:
        pass

    host = _Pet()
    host.cfg = runtime_cfg
    host.show_bubble = lambda *args, **kwargs: None
    shared_mod.trigger_memory_trim(host)

    assert calls == [{"min_size_mb": 77.0, "skip_foreground": False}]


# ---------------------------------------------------------------- ④ 门控 / 平台
def test_rows_are_not_constructed_when_system_tools_is_inactive(tmp_path, monkeypatch):
    """模块停用 ⇒ 行不存在，保存也不碰这两个键（门禁：停用模块不写回）。"""
    cfg = Config(base=tmp_path)
    assert fa.write_enabled(cfg, ["weather"]) is True
    fa.freeze_for_settings_process(cfg)
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    try:
        assert fa.is_active("system_tools") is False
        dlg = settings_mod.ModernSettingsDialog(cfg, include_ai=False)
        try:
            for key in ROW_KEYS:
                assert dlg.findChild(SettingRow, f"settingRow_{key}") is None
            assert getattr(dlg, "mem_min_size_spin", None) is None
            assert dlg._write_config() is True
        finally:
            dlg.close()
            app.processEvents()
    finally:
        fa.reset_snapshot_for_tests()

    reread = Config(base=tmp_path)
    assert reread.get("mem_min_size_mb") == memory_trim.DEFAULT_MIN_SIZE_MB
    assert reread.get("mem_skip_foreground") is True


def test_rows_carry_no_platform_branch(dialog):
    """两个键与平台无关：行三端都建（只有**执行**限 Windows，菜单那条另有平台门）。

    产品代码里出现 ``sys.platform`` 就说明这一节开始分叉了——那需要重新过一遍
    门禁的跨平台条款，故用守卫钉住。
    """
    assert "sys.platform" not in inspect.getsource(settings_memory)
    for key in ROW_KEYS:
        assert _row(dialog, key).control is not None


# ---------------------------------------------------------------- ⑤ 搜索 / 恢复
def test_searching_the_menu_wording_finds_both_rows(dialog):
    dialog.search_edit.setText("回收内存")
    app.processEvents()

    hits = [row.objectName() for row in dialog._search_matches]
    for key in ROW_KEYS:
        assert f"settingRow_{key}" in hits


def test_reset_restores_the_default_control_values(dialog):
    """单项「改回默认」只改控件值（不新增写回路径），落盘仍走关闭闸门。"""
    from pet import settings_default_marks

    threshold = _row(dialog, "mem_min_size_mb")
    threshold.control.setValue(300)
    settings_default_marks.refresh(dialog)
    assert not threshold.modified_mark.isHidden()

    threshold.default_reset_button.click()
    app.processEvents()

    assert threshold.control.value() == 50
    assert threshold.modified_mark.isHidden()
    assert dialog.config.get("mem_min_size_mb") == memory_trim.DEFAULT_MIN_SIZE_MB, (
        "重置不写配置：落盘仍由设置窗关闭时的 _write_config 负责")


def test_save_is_a_noop_when_the_controls_were_never_built(tmp_path):
    """no-chat / 停用模块等没有控件面的宿主：写回函数必须安静返回。"""

    class _Bare:
        config = None

    settings_memory.save_memory_settings(_Bare())
