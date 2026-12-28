# -*- coding: utf-8 -*-
"""顶栏权限选择与本地确认。

1. 点击顶栏或按 Alt+M 打开同一个选择器。旧输入区 chip 只保留兼容读数。
2. 模式位 = **两个既有旋钮的组合**（照 dsh 的 preset bundle）：执行档 × 审批档。旋钮各自
   仍是独立事实、各有各的消费者；chip 只是"给用户的那一张脸"。组合对不上任何一档就显示
   「自定义」，**只显示、不可选**——不替用户四舍五入成最近的档。
3. 宽档只确认一次，正文是后果清单，不是"确定吗"——而这一次确认**也在这块本地弹层里**
   （2026-11-18，用户口径「不要额外弹出什么弹窗处理东西」）：三行收起，原地换成后果清单 +
   「确认改成…」/「取消」，不新开窗、不阻塞事件循环；`Esc` 关掉的只是这块弹层，页还在。

为什么单独成模块：`panel.py` 有行数预算守卫（`ASSISTANT_PANEL_PY_LINE_BUDGET`），而这里
既有控件又有状态推导与持久化。面板只通过 `ModeChipMixin` 拿到同一份实现（与
`TurnQueueMixin` / `ProblemNoticeMixin` 同一条做法），骨架里只留四行钩子。

**没有新设置项，但写的是两处既有事实**（W14-CONFIG-WIRE）：模式位的两半现在写进
`harness.execution` 文档（`execTierByWorkspace[workspaceRoot]` + `execTier` + `approvalMode`，
唯一写者是 Rust 的配置服务），同时照写产品**已有的**两个键
（`assistant_harness_exec_tier` / `assistant_harness_approval`）——后者是 `pet-harness serve`
的**启动**事实，一个进程跨回合活着，文档只对下一次构造策略生效。两处由同一个函数写
（`harness_config.mirror_launch_keys`），所以不存在"文档说一套、子进程跑另一套"。

Harness 引擎下的 `config.get` / `runtime.describe` / `config.patch` 走后台 worker（令牌/
代次防迟到回执），慢 RPC 期间 GUI 立刻返回并显示 pending；结局由 `mode_outcome()` 与
`mode_notice()` 给出。文档提交后本机启动档写入失败属于**部分失败**：如实回执两处已分裂，
`current_mode()` 仍读本机旧档，用户重试可补存。

拿不到提交回执时，只允许收窄已提交的启动档，并记录未能按工作区记住的原因
（`mode_write_note()`）。若服务明确返回提交冲突，则不改启动事实。
"""

from __future__ import annotations

import logging


from . import harness_session as session_mod

log = logging.getLogger(__name__)

#: chip 的高度（照 dsh 的 `PermissionSelect`：28px，与发送键/停止键同排）。
CHIP_HEIGHT = 28
#: chip 的最大宽度（同上；超了省略，完整值在 tooltip 里）。
CHIP_MAX_WIDTH = 220

#: 组合对不上任何一档时的显示态。**不可选**，也不持久化。
MODE_CUSTOM = "custom"
#: 「自定义」在 chip 上的字。
MODE_CUSTOM_LABEL = "自定义"

#: 三个模式位 = （执行档，审批档）。审批档就是产品已有的 `assistant_harness_approval`。
#:
#: 为什么「工作区协作」的审批是 `ask` 而不是 `allow`：出厂组合今天就是 `workspace + ask`，
#: 把它悄悄改成 `allow` 等于替用户把"每条命令都问你"这个既有行为撤了，而用户口径是
#: **不许改默认、不许让既有能力退化**。只有用户主动点进宽档，「不再逐条问」才作为那一档的
#: 定义一起给他——这也是五家的共同做法（宽档 = 减少/取消确认的那一档）。
MODE_COMBINATIONS = (
    (session_mod.EXEC_TIER_READ_ONLY, "ask"),
    (session_mod.EXEC_TIER_WORKSPACE, "ask"),
    (session_mod.EXEC_TIER_HOST_AUTO, "allow"),
)

#: 模式位 → 用户读到的一句话（chip、弹层、页内确认那一步、设置页只读行共用**这一份**）。
MODE_COPY = {
    session_mod.EXEC_TIER_READ_ONLY: (
        "能看，不能改、不能跑命令：任何写入与任何进程都不会启动。"
    ),
    session_mod.EXEC_TIER_WORKSPACE: (
        "能改当前工作区，能跑 Python / Node / 测试；每条命令先问你一次。"
        "仍是你这台机器上的普通进程，不是 OS 沙箱：工作区外的路径、敏感目录、"
        "凭据目录、私网地址照样被拒。"
    ),
    session_mod.EXEC_TIER_HOST_AUTO: (
        "能读写这台机器上工作区外的路径，能跑 Python / Node / 测试，不再逐条问你。"
        "仍是你这台机器上的普通进程，不是 OS 沙箱；凭据目录、敏感目录、日志目录、"
        "私网地址都是硬边界，直接拒绝（不会再问你一次）。"
    ),
}

#: 弹层里每行的**短**后果（一行，超了截断；完整正文在 tooltip 与 `MODE_COPY`）。
#: 2026-11-24 用户口径（原话）：「像图片 2 这种详细说明的网页太多了，没有必要还显得
#: 杂乱」。行内只留**能做什么**；「不是沙箱」「硬边界」这类审计措辞留在 tooltip 的
#: `MODE_COPY` 里给要查的人，不再占用户每天看到的那三行。
MODE_ROW_COPY = {
    session_mod.EXEC_TIER_READ_ONLY: "能看，不能改、不能跑命令",
    session_mod.EXEC_TIER_WORKSPACE: "能改当前工作区，每条命令问你一次",
    session_mod.EXEC_TIER_HOST_AUTO: "能读写工作区外，不再逐条问",
}

#: 点回**当前这一档**时说的那句话。点一下不是一次修改（一个字节都不写盘），但也**不许
#: 一声不响**：静默的控件在用户眼里就是坏的（H0-W60 审查的实测结论——点回同一档既没写盘
#: 也没有任何提示，用户以为这一枚控件失灵了）。`{label}` 是这一档的名字。
ALREADY_MODE_TEXT = "已经是这一档（{label}），没有改动任何设置。"

#: 异步写模式的进行中提示（慢 RPC 期间屏上必须有 pending）。
MODE_PENDING_TEXT = "正在保存运行模式…"
#: 后台写模式出现未预期失败时的回执（不能静默）。
MODE_FAILURE_TEXT = "没能保存运行模式，请重试。"


def already_mode_text(mode) -> str:
    """「已经是这一档」那句话（唯一出处，测试按它断言）。"""
    return ALREADY_MODE_TEXT.format(label=mode_label(mode))


def partial_mirror_failure_text(mode) -> str:
    """文档已提交、本机启动档没保存时的部分失败回执（唯一出处）。"""
    return (f"已在配置文档里改成「{mode_label(mode)}」，但未能保存本机启动档："
            "重启或新开进程仍按旧档启动；请重试一次以补存本机启动档。")


def mode_of(config) -> str:
    """这份配置对应的**模式位**：一个组合，或 ``MODE_CUSTOM``。

    只读两处真值：`harness_session.exec_tier` 与 `harness_session.approval_mode`。两边都
    已经有"认不出来的取值不给授权"的口径，所以这里不再判一次脏值——那会是第二张拼写表。
    """
    if session_mod.engine_mode(config) == session_mod.ENGINE_OFF:
        from ..chat.exec_trust import trust_active
        from .turn import capability_facts

        if not capability_facts(config).tools:
            return session_mod.EXEC_TIER_READ_ONLY
        return (session_mod.EXEC_TIER_HOST_AUTO if trust_active(config)
                else session_mod.EXEC_TIER_WORKSPACE)
    pair = (session_mod.exec_tier(config), session_mod.approval_mode(config))
    return pair[0] if pair in MODE_COMBINATIONS else MODE_CUSTOM


#: 三档的名字**只有一张表**（2026-11-23 统一词表）：顶栏 chip、弹层、设置页、诊断行、
#: 能力清单都读 `harness_session.EXEC_TIER_LABELS`。"逐条确认"此前同时是这里的执行档名和
#: 写文件授权的一档（另一件事），用户没法从字面分出这两者在管什么——现在执行档一律用
#: 「只读 / 工作区协作 / 完全开放」，写文件授权另起一套不撞名的词。
MODE_LABELS = dict(session_mod.EXEC_TIER_LABELS)


def mode_label(mode) -> str:
    """chip / 弹层 / 设置只读行共用的**唯一**词表。"""
    if mode == MODE_CUSTOM:
        return MODE_CUSTOM_LABEL
    return MODE_LABELS.get(mode, MODE_CUSTOM_LABEL)


def mode_copy(mode) -> str:
    """一档的完整后果。``MODE_CUSTOM`` 说明"现在这一组合不属于任何一档"。"""
    if mode == MODE_CUSTOM:
        return ("当前执行档与审批档的组合不属于任何一档，所以这里不替它编一个名字。"
                "点开可以把两件事一起调回一个整档。")
    return MODE_COPY.get(mode, "")


#: 官方 `/mode [plan|build|edit|yolo]` 到本产品三档的**唯一**别名映射。
#:
#: 本产品没有单独的 edit 档（文件编辑与命令共用「工作区内」这一档：能改当前工作区，
#: 命令仍逐条询问），所以 edit 与 build 落在同一档；这里不新造权限表，真正写盘仍走
#: :meth:`ModeChipMixin.choose_mode`。
MODE_COMMAND_ALIASES = {
    "plan": session_mod.EXEC_TIER_READ_ONLY,
    "build": session_mod.EXEC_TIER_WORKSPACE,
    "edit": session_mod.EXEC_TIER_WORKSPACE,
    "yolo": session_mod.EXEC_TIER_HOST_AUTO,
}
MODE_COMMAND_TOKENS = tuple(MODE_COMMAND_ALIASES)


def command_mode_target(token):
    """`/mode` 的显式词 → 现有执行档；不认识返回 ``None``（不改任何设置）。"""
    return MODE_COMMAND_ALIASES.get(str(token or "").strip().casefold())


def command_mode_text(host) -> str:
    """`/mode` 无参：当前模式位 + 可选词（与 chip 同一词表）。"""
    try:
        current = host.current_mode()
    except Exception:  # noqa: BLE001 - 读不到就按自定义显示，不猜
        current = MODE_CUSTOM
    options = "、".join(
        f"{token}（{mode_label(tier)}）" for token, tier in MODE_COMMAND_ALIASES.items())
    return (f"当前运行模式：{mode_label(current)}；可选：{options}。"
            "用 /mode 名称切换")


def command_mode_unknown_text(token) -> str:
    return (f"不支持这个运行模式：{token}；可选："
            f"{'、'.join(MODE_COMMAND_TOKENS)}；运行模式未改动")


def mode_is_wide(mode) -> bool:
    """这一档是不是"不再逐条问"的那一档（chip 用 warning 色，照 kimi-code 的 footer）。"""
    return mode == session_mod.EXEC_TIER_HOST_AUTO


def mode_needs_confirm(mode) -> bool:
    """这一档要不要先把真实后果摆出来。只读不需要吓人；另外两档会真的开始跑程序。"""
    return mode != session_mod.EXEC_TIER_READ_ONLY


def mode_confirm_text(mode) -> str:
    """「把运行模式改成 X」那一步的正文：**后果清单**，不是"确定吗"。唯一出处。"""
    label = mode_label(mode)
    return (f"把运行模式改成「{label}」？\n\n"
            f"改完之后，助手在这一档下会做什么：\n{mode_copy(mode)}\n\n"
            "随时可以改回「只读」，改回后就不再启动新进程（已经在跑的那个不会被撤回）。")


def confirm_mode_change(host, mode) -> bool:
    """选一档之前把**真实后果**摆到页内；返回值是"现在就可以写了吗"。

    2026-11-18（用户口径原话「不要额外弹出什么弹窗处理东西，一切都应该在「肥鱼助手」这个
    页面里显示、完成」）：这里以前是 `QMessageBox.question`——一个模态、阻塞、还要用户去
    别处处理掉的窗口。现在是**同一块本地弹层原地换第二步**：三行档位收起，换成后果清单 +
    「确认改成…」/「取消」，不新开任何窗口、不阻塞事件循环。

    因为"等用户点一下"不可能在一次同步调用里完成，返回值只有两种：

    * ``True`` —— 这一档不需要确认（只读），现在就该写；
    * ``False`` —— 确认已经摆在这一页里了（或者压根没有可摆的位置）：**这一轮一个字节都
      不写**；用户点「确认」时走 `choose_mode(mode, confirmed=True)`。

    没有可摆的位置时**fail-closed**（说清原因、不改档），与写文件授权那条
    `no_surface` 同一口径：宁可少改一次，不可在没人看见后果时改宽。
    """
    if not mode_needs_confirm(mode):
        return True
    menu = host.mode_menu() if callable(getattr(host, "mode_menu", None)) else None
    if menu is None:
        note = getattr(host, "_note_mode", None)
        if callable(note):
            note(f"要改成「{mode_label(mode)}」得先把后果摆出来，而这一屏没有可摆的位置："
                 "这次没有改动任何设置")
        return False
    menu.ask_confirm(mode)
    return False
