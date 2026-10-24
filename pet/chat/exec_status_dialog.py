# -*- coding: utf-8 -*-
"""受控执行 v2：设置页的只读「可用配方与执行状态」对话框（SPEC §3 设置 UI）。

三块内容，全部只读——配方清单是内置的（§1.13「设置页只读查看，无用户自定义入口」），
状态来自本进程的执行器实例（latch 原因、配方可用性、当前预算）：

1. **配方表**：`recipe_id` / 分级 / 参数 / 超时上限 / 副作用摘要。分级只升不降的规则
   与「L2 只有三条纯版本查询」的理由都在文案里说清，避免用户以为能在别处加配方。
2. **执行状态**：总开关是否开、依赖（`chat_agent_tools`）、latch 是否置位及原因/路径/
   时间戳（§2.5.6 的恢复条件必须写在界面上：**重启 + 在这里重新打开开关**）。
3. **诚实边界**：执行 = 当前用户权限、不是沙箱；内存/CPU/磁盘不受控；极小概率残留
   挂起进程需手动结束（§2.4.4 窗口乙）。
4. **授权档位与记录**（2026-10-25）：当前档位（每次确认 / 完全授权）与「最近的免确认
   执行」最多 5 条（本机时间 / 配方 / 风险档）+ 记录文件路径。读取走
   `pet.chat.exec_trust.read_recent`（只读文件尾、坏行跳过），读不到就明说读不到。

开关本身在设置页那一行（`chat_agent_exec`），档位开关在助手设置抽屉那一行
（`chat_agent_exec_trust_mode`），本对话框不提供任何写入入口。
"""

from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
)

__all__ = ["ExecStatusDialog", "recipes_text", "status_text"]

_HONEST_LINES = (
    "诚实边界（照 spec 原文，不美化）：",
    "· 执行用的是当前用户权限，不是沙箱；cwd 只是起始目录，不是权限边界。",
    "· 内存、进程数、CPU 时间片、磁盘写入量、网络带宽都不受控。",
    "· 一次确认只覆盖这一次执行，不冻结被运行代码之后的行为与依赖。",
    "· 极小概率会残留一个挂起进程（宿主在创建与入组之间崩溃），需手动结束或重启系统。",
)


def recipes_text() -> str:
    """配方表的纯文本形态（从配方表演化，不手抄一份）。"""
    from ..agent_exec.recipes import RECIPES

    lines = []
    for recipe in RECIPES:
        params = "、".join(
            f"{spec.name}（{spec.kind}"
            + (f"，{spec.minimum}–{spec.maximum}" if spec.kind == "int" else "")
            + "）"
            for spec in recipe.params
        ) or "无参数"
        lines.append(
            f"[{recipe.min_tier.label}] {recipe.recipe_id}\n"
            f"    参数：{params}\n"
            f"    超时上限：{recipe.timeout_cap} 秒\n"
            f"    副作用：{'；'.join(recipe.side_effects) or '无'}"
            + (f"\n    确认文案：{recipe.risk_notice}" if recipe.risk_notice else "")
        )
    return "\n".join(lines)


def status_text(config) -> str:
    """当前执行状态（总开关 / 依赖 / 授权档位 / latch / 最近的免确认执行）。"""
    from .exec_runtime import exec_enabled, peek_exec_runtime

    switch = "开" if exec_enabled(config) else "关"
    tools = bool(config.get("chat_agent_tools", True))
    lines = [
        f"受控执行总开关：{switch}",
        f"依赖「对话里可用工具」：{'开' if tools else '关'}"
        + ("" if tools else "（关着时执行功能整体不可用，§1.15）"),
        # 授权档位（2026-10-25）：只读展示，写入入口在助手设置抽屉那一行。
        f"执行授权档位：{_trust_label(config)}",
    ]
    # **只读**：不在这里装配执行器（那会跑启用自检并做恢复扫描，只能由主进程做一次）。
    runtime = peek_exec_runtime()
    if runtime is None:
        lines.append(
            "执行器实例：本进程里还没有装配（总开关关闭，或这次运行还没用到执行功能）。"
            "禁用原因只存在于真正运行执行功能的主进程里——在那份设置页打开本对话框即可看到。"
        )
        lines.extend(_recent_lines(config))
        return "\n".join(lines)
    latch = runtime.coordinator.latch
    if latch is None:
        lines.append("禁用状态：未禁用")
    else:
        lines.append(
            "禁用状态：已禁用\n"
            f"    原因：{latch.reason}\n"
            f"    位置：{latch.path or '—'}\n"
            f"    时间：{latch.ts or '—'}\n"
            "    恢复条件：重启应用 + 在设置页重新打开「允许执行命令」。"
            "拨开关、改配置、等一段时间都不会清除禁用状态。"
        )
    confirm_used, exec_used = runtime.coordinator.budget_snapshot()
    lines.append(f"本回合已用：确认 {confirm_used} 次 / 执行 {exec_used:.1f} 秒（上限 3 次 / 120 秒）")
    available = runtime.registry.available()
    lines.append("已解析的可执行文件：" + ("、".join(available) if available else "无"))
    for exe_ref, code in runtime.registry.unavailable.items():
        lines.append(f"    {exe_ref} 不可用：{code}")
    lines.extend(_recent_lines(config))
    return "\n".join(lines)


def _trust_label(config) -> str:
    """档位的人话（`always` 必须写明它**重启后仍然生效**，别让用户以为是一次性）。"""
    from .exec_trust import trust_active

    if trust_active(config):
        return "完全授权（免确认，重启后仍生效）"
    return "每次确认"


def _recent_lines(config) -> list[str]:
    """「最近的免确认执行」区块（只读；读不到就明说，不许假装没有记录）。"""
    from .exec_trust import read_recent, trust_log_path

    config_dir = str(getattr(config, "dir", "") or "")
    lines = ["", "最近的免确认执行（最多 5 条）："]
    path = trust_log_path(config_dir)
    if not config_dir:
        lines.append("    读不到：本进程没有可用的配置目录，无法定位免确认记录文件。")
        lines.append("记录文件：—")
        return lines
    records = read_recent(config_dir, limit=5)
    if not records:
        if path.exists():
            lines.append("    文件存在但读不出可用的记录（坏行会被跳过），明细见文件本身。")
        else:
            lines.append("    还没有记录（免确认记录文件还不存在）。")
        lines.append(f"记录文件：{path}")
        return lines
    for record in records:
        when = _format_ts(record.get("ts"))
        recipe = str(record.get("recipe_id") or "—")
        tier = record.get("effective_tier")
        tier_text = f"L{tier}" if isinstance(tier, int) else "—"
        lines.append(f"    {when} · {recipe} · 风险档 {tier_text}")
    lines.append(f"记录文件：{path}")
    return lines


def _format_ts(value) -> str:
    """本机时间（记录里存的是 epoch 秒；脏值不许把整个对话框搞崩）。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(value)))
    except (TypeError, ValueError, OSError):
        return "—"


class ExecStatusDialog(QDialog):
    """只读查看：8 条配方 + 执行状态 + 诚实边界。"""

    def __init__(self, config, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("execStatusDialog")
        self.setWindowTitle("受控执行：可用配方与状态")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        state = QLabel(status_text(config), self)
        state.setTextFormat(Qt.TextFormat.PlainText)
        state.setWordWrap(True)
        state.setObjectName("execStatusState")
        layout.addWidget(state)

        self.view = QPlainTextEdit(self)
        self.view.setObjectName("execStatusRecipes")
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.view.setPlainText(recipes_text() + "\n\n" + "\n".join(_HONEST_LINES))
        self.view.setMinimumHeight(320)
        layout.addWidget(self.view, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
