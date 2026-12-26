# -*- coding: utf-8 -*-
"""设置页「回收内存」：大小阈值与「跳过前台程序」两行（issue #377 第 2 项）。

**为什么单独一个模块**：``modern_settings_dialog.py`` 的行数预算没有余量，本组
控件与行全部在此构建（与 ``settings_quiet`` / ``settings_hotkeys`` 同口径）。

**为什么这两项进设置页**（``docs/SETTINGS-CHANGE-GATES.md`` 准入 1~6 全中）：它们是
**偏好**（"以后回收内存时按什么范围挑进程"），不是一次性命令（「回收内存」这个动作
本身仍在右键菜单里）；低频、跨任务；默认值安全（50 MB / 跳过前台，与加这两行之前
逐位相同）；归属唯一（常规域「回收内存」组，「回收内存」的文案与真值都只有这一份）；
产品无法替用户推断"要不要动我现在正用的那个程序"；契约完整（两个键都是**全局键**、
无平台差异、随设置窗关闭的既有写回保存）。

**这一刀明确不做的事**（issue #377 建议里的第 1、2 项之外，刻意裁掉）：

- 不做管理员提权 / "以管理员身份重试"——桌宠本体始终普通权限；
- 不做系统级缓存、备用列表/低优先级备用列表的清理——现有能力仍只有
  「进程工作集」（``EmptyWorkingSet``）。

因此这里**不提供**任何"高级清理范围"的勾选项：没实现的能力不给勾选框。
"""

from __future__ import annotations

from . import memory_trim
from .settings_widgets import BrowserSpinBox, SettingRow, ToggleSwitch

#: 设置行 objectName 键（``settingRow_<key>``）：与配置键同名，默认值标记系统因此
#: 走"行键就是顶层键"的回落路径，不必在 ``settings_default_marks`` 再登记一次。
ROW_KEYS = ("mem_min_size_mb", "mem_skip_foreground")

#: 一行的标题 / 说明（详情与搜索共用这一份来源）。
THRESHOLD_TITLE = "大小阈值"
THRESHOLD_HINT = (
    "右键菜单「回收内存」按这个大小挑进程：工作集比它小的不动，默认 50 MB。"
    "调低只是把更多小进程放进候选范围，不代表能清理出更多内存。"
)
SKIP_FOREGROUND_TITLE = "跳过前台程序"
SKIP_FOREGROUND_HINT = (
    "「回收内存」会跳过你正在用的那个程序——抖它的工作集，手上会卡一下；"
    "关掉后前台程序也处理。"
)

#: 全局键的作用域标注（与 settings_hotkeys 同一写法：标注挂在标签那一行，不另占一行）。
SCOPE_NOTE = "影响所有桌宠"


def _threshold_mb(config) -> int:
    """控件回显用整数 MB（配置存 float；脏值按 memory_trim 的归一化夹回区间）。"""
    raw = config.get("mem_min_size_mb", memory_trim.DEFAULT_MIN_SIZE_MB)
    return int(round(memory_trim.normalize_min_size_mb(raw)))


def create_memory_controls(dialog) -> None:
    """建立阈值输入与前台开关（幂等：域重建会再调一次）。"""
    if getattr(dialog, "mem_min_size_spin", None) is not None:
        return
    spin = BrowserSpinBox(dialog)
    spin.setObjectName("memMinSizeSpin")
    # 上下限取 ``memory_trim`` 的同一份常量：执行层的归一化上限是 8192，界面摆一个
    # 能填到 100000 的框只会让用户以为设进去了。
    spin.setRange(0, int(memory_trim.MIN_SIZE_MB_MAX))
    spin.setSingleStep(10)
    spin.setSuffix(" MB")
    spin.setValue(_threshold_mb(dialog.config))
    dialog.mem_min_size_spin = spin

    toggle = ToggleSwitch(dialog)
    toggle.setObjectName("memSkipForegroundToggle")
    toggle.setChecked(bool(dialog.config.get("mem_skip_foreground", True)))
    dialog.mem_skip_foreground_check = toggle


def build_memory_rows(dialog) -> list[SettingRow]:
    """「回收内存」小节的两行（由常规域直接取用，不走 claim）。

    与 ``settings_quiet.build_quiet_rows`` 同口径：本模块自己建控件与行，
    ``modern_settings_dialog`` 只接线，行不进该文件的 ``all_rows`` 快照。
    """
    create_memory_controls(dialog)
    rows = [
        SettingRow(
            ROW_KEYS[0], THRESHOLD_TITLE, THRESHOLD_HINT, dialog.mem_min_size_spin,
        ),
        SettingRow(
            ROW_KEYS[1], SKIP_FOREGROUND_TITLE, SKIP_FOREGROUND_HINT,
            dialog.mem_skip_foreground_check,
        ),
    ]
    for row in rows:
        row.set_scope_note(SCOPE_NOTE)
    return rows


def save_memory_settings(dialog) -> None:
    """把两行写回 config（模块未激活/控件未创建时无操作）。

    两个键都是**全局**键（不在 ``PER_PET_SETTING_KEYS`` 里，运行期由
    ``pet/context_menus/shared.trigger_memory_trim`` 读主配置），子宠页保存由设置
    进程的配置路由直写主配置，改了真生效。
    """
    spin = getattr(dialog, "mem_min_size_spin", None)
    toggle = getattr(dialog, "mem_skip_foreground_check", None)
    if spin is None or toggle is None:
        return
    dialog.config.set("mem_min_size_mb", float(spin.value()))
    dialog.config.set("mem_skip_foreground", bool(toggle.isChecked()))
