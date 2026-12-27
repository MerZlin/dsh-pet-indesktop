# -*- coding: utf-8 -*-
"""设置页「AI 与对话」域（4.5.0 C 线第一刀的首个域）。

**为什么是这个域打头**：它是骨架里内聚度最高、与骨架耦合最低的一块——整段只读
``dialog.ai_page`` 一个宿主属性，加三个认领/排布闭包，不碰侧栏、页面栈、搜索索引
与写盘；同时它又是单域里最长的一段装配（84 行、15 个组）。搬出来之后
``modern_settings_dialog.py`` 少的是**一个职责**，不是一串行。

**行从哪来**：本域不造控件。行由 ``chat/ai_settings_page.py``（``_AiSettingsPage``，
`include_ai=False` 时整个不存在）构造并挂在宿主上，本模块只做三件事：

1. 按 ``settingRow_<键>`` 认领行（``claim`` / ``claim_prefix``）——认领结果决定行
   挂在哪个域、以及谁会被判成「待分类（开发期）」；
2. 按组排布成域页内容（``page_content``：若干 ``SettingsSection`` 竖排）；
3. 组级门控：语音 / 视觉 / 灵动岛三个模块未激活时整组不挂出（行已认领、控件与
   配置都保留，重新激活后原样回来）。

**保存链不在这里**：``ai_page.save()`` 由骨架的 ``_write_config`` 调用（时序不变：
先 reload 再各页写键），本模块不写盘、不读配置。

**认领顺序即契约**：调用点在 ``_rebuild_domain_navigation`` 里的位置原样不变——
``claim_prefix`` 扫的是骨架那份 ``all_rows`` 快照，换位置就会换认领结果。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtWidgets import QWidget

from .. import feature_activation as _fa
from ..settings_widgets import SettingRow

#: 骨架传进来的认领闭包：``claim("setting_id", ...)`` / ``claim_prefix("prefix")``。
Claim = Callable[..., list[SettingRow]]
#: 骨架传进来的排布闭包：``page_content([(组名, 行列表[, advanced]), ...])``。
PageContent = Callable[[Sequence[object]], QWidget]


def build_ai_domain(
    dialog,
    *,
    claim: Claim,
    claim_prefix: Callable[[str], list[SettingRow]],
    page_content: PageContent,
) -> QWidget | None:
    """装配「AI 与对话」域页；本构建没有聊天模块（``ai_page is None``）时返回 ``None``。

    ``None`` 让侧栏整域消失（``domain_content`` 里为 ``None`` 的域不建页），
    与搬移前逐位一致。
    """
    ai_sections = None
    if dialog.ai_page is not None:
        balance_rows = claim_prefix("balance_")
        # 照常 claim（防掉「待分类」并保有控件），挂载与否由语音模块决定
        chat_reply_voice_rows = claim("chat_reply_voice_enabled")
        # 视觉能力组同理：claim 照做，挂载与否由手动视觉模块决定
        vision_rows = claim("vision_same", "vision_model", "vision_url", "vision_key")
        appearance_rows = claim(
            "chat_ui_style", "chat_background", "chat_background_file", "chat_background_opacity", "chat_background_fill", "chat_bg_crops", "modern_chat_card_opacity"
        )
        ai_sections = page_content(
            [
                ("API 列表", claim("provider_list")),
                (
                    "模型与连接",
                    claim(
                        "provider_name",
                        "api_url",
                        # 协议（Harness 的 `--provider`）：不 claim 就会掉进
                        # 「待分类（开发期）」，用户看到的「模型与连接」组里也没有它。
                        "provider_protocol",
                        "model",
                        "api_key",
                        "system_prompt",
                        "connection_test",
                    ),
                ),
                ("场景扮演", claim("roleplay_enabled", "roleplay_scene")),
                (
                    "深度思考与联网",
                    claim(
                        "thinking_mode",
                        "reasoning_effort",
                        "web_search_enabled",
                        "web_search_engine",
                        "web_search_key",
                        "web_search_fetch_pages",
                    ),
                ),
                ("系统通知", claim("system_notifications_enabled")),
                # 回复朗读依赖语音模块（共用其音频通道）：语音未激活时不挂出
                *([("助手回复朗读", chat_reply_voice_rows)]
                  if _fa.is_active("voice") else []),
                # 视觉能力组依赖手动视觉模块：模块停用时不挂出（行已被上面 claim）
                *([("视觉能力", vision_rows)] if _fa.is_active("vision") else []),
                (
                    "生成参数（高级）",
                    claim(
                        "timeout",
                        # Temperature 那一行已删（2026-11-30）：温度是产品固定值
                        # （`pet/chat/models.CHAT_TEMPERATURE`），这里不再 claim 一个
                        # 不存在的行。
                        "max_tokens",
                        # 模型能力事实（上下文窗口 / 最大输出）：不 claim 就会掉进
                        # 「待分类（开发期）」，用户看到的组里也不会有它们。
                        "context_window",
                        "max_output_tokens",
                        "skip_ssl",
                    ),
                    True,
                ),
                ("对话窗口", appearance_rows),
                # 「对话历史」组：发送侧滚动摘要的开关（只改发给模型那一份，原文不动）。
                ("对话历史", claim("chat_auto_compact")),
                # 「记忆」组已随批 10C W4 从普通设置撤掉（纯静默）：行本体不再
                # 构造，所以这里不再 claim 那九个键——claim 找不到行是空列表，
                # 留着只会变成一条"点了不存在的组"的死认领。配置键 `chat_memory_*`
                # 全部保留，写入仍由 `ai_page.save()` 负责。
                # 「工具（Agent）」六行已随 4.5.0 助手分离搬到
                # `pet/assistant/settings.py` 的助手设置抽屉；AI 域不再 claim 它们
                # （行本体已从 `_AiSettingsPage` 删除，这里再 claim 会指到不存在的行）。
                # 余额是灵动岛模块的子能力：岛未激活时不挂出（行已 claim 防
                # 「待分类」），运行时查询链也已被 show_balance 挡住
                *([("余额与服务状态", balance_rows)]
                  if _fa.is_active("dynamic_island") else []),
            ]
        )
        ai_sections.setObjectName("settingsDomain_ai")
        # Keep the control owner alive for save/dependency behavior, but
        # visible rows now belong directly to the shared domain layout.
        dialog.ai_page.setParent(dialog)
        dialog.ai_page.hide()
    return ai_sections
