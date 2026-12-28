# 助手旧 lane 死栈与孤儿死模块清理 PR 报告

> **基线**：PR #474 分支头 `8b6f86a8`（旧界面清理第一、二批）　**日期**：`2026-12-28`
> **分支**：`chore/remove-legacy-lane-stack`
> **范围**：本批 134 个受控文件（+55 / −27005）；删除 21 个生产不可达死产品模块（21 个 `pet/` 模块）与 14 个纯死测试文件
> **关联**：承接 #474（删除图 1 旧面板 `panel.py`/`sidebar.py` 之后留下的旧 lane 协作者与孤儿模块收尾）。

## 一、核心特性

#474 删掉了旧 `AssistantPanel` 后，`pet/` 里还剩一批只被旧面板懒加载引用的后端协作者与孤儿模块：非 UI 的 `harness_lane.py`（7,573 行旧面板 Harness 协作者）连同只由它驱动的旧提问卡 `pet/chat/question_card.py`、旧子任务视图 `task_tree_view.py` 等 18 个 `pet.assistant` 模块，外加两个全 `pet/` 零引用的孤儿模块 `pet/agent_link/event_priority.py`（735 行）和 `pet/chat/exec_status_dialog.py`（272 行）。它们之所以在纯模块闭包里看似“可达”，只因 `mode_chip.py` 里无人继承的 `ModeChipMixin`、`harness_records.py` 里零调用的 `provider_for`、`goal_criteria.py` 里零调用的 `artifact_scope_text` 这 5 个死定义保留了 `lane_for` 懒加载边。

本批先删除这 5 个生产零调用的死定义（模块其余活常量/函数保留），再按全 `pet/` 生产闭包删除 21 个生产不可达模块与对应死测试；同时做两处**零断言弱化**的测试提速（源码字面量扫描加 `lru_cache`、重试失败测试桩掉真实退避睡眠）。

红线：不删任何测活功能的测试；幸存混合测试文件只摘除引用已删模块/死符号的用例与 helper；跨文件仍被借用的纯工具宿主保留在原位置；现行助手 `k32_ui` 行为不变。

## 二、修改文件说明

### 删除的 21 个死产品模块

| 文件 | 增删 | 说明 |
|---|---|---|
| `pet/assistant/history_notice_queue.py` | +0 / −57 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/session_presence.py` | +0 / −63 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/dispatch_ticket.py` | +0 / −71 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/harness_connection.py` | +0 / −86 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/reveal.py` | +0 / −145 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/session_rail_refresh.py` | +0 / −161 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/deferred_release.py` | +0 / −175 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/reconcile_card.py` | +0 / −207 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/delivery_context.py` | +0 / −209 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/task_carryover.py` | +0 / −218 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/session_navigation.py` | +0 / −237 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/image_ocr.py` | +0 / −257 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/chat/exec_status_dialog.py` | +0 / −272 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/close_confirm.py` | +0 / −281 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/recovery_card.py` | +0 / −465 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/task_resume.py` | +0 / −468 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/harness_history_ui.py` | +0 / −554 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/agent_link/event_priority.py` | +0 / −735 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/chat/question_card.py` | +0 / −825 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/task_tree_view.py` | +0 / −1793 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |
| `pet/assistant/harness_lane.py` | +0 / −7573 | 全 `pet/` 生产闭包不可达、剥掉注释/docstring 后零代码 token 引用（模拟移除上述 5 个死定义后计算），整体删除 |

### 修改的存活产品模块与打包清单

| 文件 | 增删 | 说明 |
|---|---|---|
| `pet/assistant/harness_records.py` | +0 / −19 | 删除零调用 `provider_for`（`lane_for` 懒加载入口） |
| `pet/assistant/mode_chip.py` | +0 / −646 | 删除死类 `ModeChip`/`ModeChipMenu`/`ModeChipMixin` 与无用 import，保留全部活模式判定函数 |
| `pet/assistant/goal_criteria.py` | +2 / −16 | 删除零调用 `artifact_scope_text` 并同步 `__all__` 与 docstring |
| `pet/agent_link/assistant_mirror.py` | +6 / −18 | 更新指向已删模块的 docstring 说明 |
| `pet/assistant/image_degrade.py` | +9 / −11 | 更新指向已删模块的 docstring 说明 |
| `scripts/dynamic_hidden_imports.py` | +1 / −3 | `CHAT_ONLY_TARGETS` 移除已删 `harness_lane` 条目并更新注释 |

### 删除的纯旧栈测试文件（14 个）

| 文件 | 增删 | 说明 |
|---|---|---|
| `tests/test_assistant_overhaul_d.py` | +0 / −50 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_harness_plan_card.py` | +0 / −74 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_harness_source_kind.py` | +0 / −114 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_reveal.py` | +0 / −167 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_close_without_terminal.py` | +0 / −175 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_close_confirm_prepare_barrier.py` | +0 / −198 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_history_conclusion_source.py` | +0 / −213 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_lane_child_thread_lifetime.py` | +0 / −214 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_search_wiring.py` | +0 / −227 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_overhaul_c1.py` | +0 / −246 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_reconcile_card.py` | +0 / −328 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_task_tree_live.py` | +0 / −356 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_event_priority.py` | +0 / −386 | 测试对象为本批删除的死模块/死协作者，整文件删除 |
| `tests/test_assistant_task_tree_view_async.py` | +0 / −465 | 测试对象为本批删除的死模块/死协作者，整文件删除 |

### 修改的测试文件（93 个）

| 文件 | 增删 | 说明 |
|---|---|---|
| `tests/test_assistant_background_stdio_e2e.py` | +0 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_e_ui_w9.py` | +0 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_panel.py` | +0 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_reconcile_e2e.py` | +0 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_verification_inconclusive.py` | +0 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_wiring.py` | +0 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_overhaul_p.py` | +0 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_harness_usage_surface.py` | +0 / −7 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_delivery_final2_lane_regressions.py` | +0 / −8 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_overhaul_c2.py` | +0 / −8 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_harness_packaging.py` | +0 / −8 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_budget_top_up.py` | +0 / −9 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_permission_vocabulary.py` | +0 / −11 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_delivered_unverified_surface.py` | +0 / −16 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_activity_visual.py` | +0 / −17 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_chat_prefs.py` | +0 / −17 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_attachments.py` | +0 / −17 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_task_children_config.py` | +0 / −17 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_goal_page.py` | +0 / −18 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_ui_final_f489.py` | +0 / −19 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_ai_window_entry.py` | +0 / −20 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_capabilities.py` | +0 / −24 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_decision_priority.py` | +0 / −25 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_agent_headless_attachments.py` | +0 / −26 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_kept_session.py` | +0 / −26 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_visual_cleanup.py` | +0 / −27 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_settings_engine.py` | +0 / −29 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_goal_card_regressions.py` | +0 / −30 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_sessions.py` | +0 / −35 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_overhaul_a2.py` | +0 / −41 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_plan_limits.py` | +0 / −41 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_exec_trust.py` | +0 / −43 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_w3b.py` | +0 / −44 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_ai_settings_panel.py` | +0 / −48 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_self_drawn_final.py` | +0 / −49 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_ui_batchb.py` | +0 / −52 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_exec_trust_settings.py` | +0 / −53 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_plan_mode.py` | +0 / −59 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_decision_surfaces.py` | +0 / −62 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_inline_batch2.py` | +0 / −73 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_question_request_wire.py` | +0 / −74 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_w5b.py` | +0 / −75 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_six_page_style.py` | +0 / −84 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_no_modal_surfaces.py` | +0 / −86 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_visible_token_numbers.py` | +0 / −86 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_offthread_imports.py` | +0 / −96 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_approval.py` | +0 / −99 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_harness_lane_send_text_callers.py` | +0 / −110 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_exec_tier.py` | +0 / −121 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_memory_scope_ownership.py` | +0 / −122 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_terminal_budget_shapes.py` | +0 / −124 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_overhaul_activity.py` | +0 / −135 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_task_resume_e2e.py` | +0 / −145 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_subtask_controls.py` | +0 / −159 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_w2_ui2a.py` | +0 / −168 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_annex_a.py` | +0 / −171 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_overhaul_a1.py` | +0 / −173 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_task_projection.py` | +0 / −201 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_terminal_three_surfaces.py` | +0 / −242 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_agent_exec_settings.py` | +0 / −243 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_background_view.py` | +0 / −280 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_fish_runtime.py` | +0 / −381 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_config_wire.py` | +0 / −404 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_question_card.py` | +0 / −417 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_task_resume.py` | +0 / −627 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_task_tree.py` | +0 / −723 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_message_recall.py` | +0 / −750 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/product_e2e_manifest.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_attachment_cleanup.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_attachment_provenance.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_goal_autocontinue.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_goal_continue_e2e.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_history_window.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_memory_turn_wiring.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_steer_plan.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_terminal_truth.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_c4_disconnect_and_admission.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_harness_digest_delivery.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_product_e2e_manifest.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_real_e2e_manifest.py` | +1 / −1 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_attachment_ledger_wiring.py` | +1 / −2 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_steer_turn_identity.py` | +1 / −2 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/real_e2e_baseline.json` | +1 / −3 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_task_records_harness.py` | +1 / −9 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_recall_durable_event.py` | +1 / −21 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_harness_schedule_production.py` | +1 / −24 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_hop_lifetime.py` | +1 / −174 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_task_records_performance.py` | +1 / −197 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_assistant_task_tree_row_lifetime.py` | +1 / −286 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_feature_config_key_liveness.py` | +2 / −0 | 加 `lru_cache` 缓存全 `pet/` 字符串字面量扫描（消除每分片约 35 次全树重复解析） |
| `tests/test_assistant_image_ocr_fallback.py` | +2 / −21 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |
| `tests/test_pack_download.py` | +4 / −2 | 两条瞬断重试失败测试桩掉 `time.sleep`（10 次重试照常跑、断言不变，省约 33–36s 真实睡眠） |
| `tests/product_e2e_baseline.json` | +7 / −191 | 精准移除引用已删模块/死类/死符号的用例与失效 import，保留其余测活代码用例 |

### 未改动（说明）

- `pet/assistant/harness_contracts/`：仅含 JSON 契约数据的目录，`import_bundle_schema.py` 按文件路径读取，不是 UI 代码，保留。
- 剩余 `getattr(host, "_harness_lane", None)` 形式的鸭子类型属性读取（不 import `harness_lane` 模块，宿主无该字段时返回 `None`）：不触发模块加载，保留以免扩大改动面。
- `pet/assistant/mode_chip.py` 里的模块级函数（`mode_of`、`mode_label`、`mode_copy`、`mode_confirm_text` 等）：`k32_ui` 与设置页仍在 import，全部保留。

## 三、实现要点

1. **死定义先行切除，死模块按闭包判定**：先用 AST 确认 `ModeChip`/`ModeChipMenu`/`ModeChipMixin`（无任何子类）、`harness_records.provider_for`（`pet/` 零调用）、`goal_criteria.artifact_scope_text`（`pet/` 零调用）五个定义无活调用后切除，再以真实入口 + `scan_targets(PET)` 动态目标为种子重算生产闭包，得到精确 21 个不可达模块；用 `tokenize` 剥离注释和 docstring 复核模块名 token 与字符串引用（排除 `reveal` 英文单词撞名的误报，按 `MessageReveal` 类名再核实为零）。
2. **测试污点不动点**：跨文件传播已删模块 import、被删产品符号 import、模块别名属性链（含 `from pet.assistant import mode_chip` 模块别名映射）、函数内局部 import、`ClassDef` 基类、fixture 参数名、字符串 patch 目标与具体已删文件路径字符串（如 `harness_lane.py`）；只有整文件用例均污点的测试文件才整删，跨文件仍借用纯工具的宿主原地保留。
3. **e2e 防缩水下限按有意删减下调**：`product_e2e_manifest` 实测基线由 706 条降到 554 条（`PINNED_CASES` 钉住的取证用例一条未掉），低于旧下限 600；按规范将 `MINIMUM_CASES` 调至 540 并注明日期理由后跑官方 `--update` 自检通过。`real_e2e` 更新后为 35 文件 / 107 条。

## 四、性能分析

**方法（可复现）**：
- `test_feature_config_key_liveness.py` 全文件顺序计时（`pytest -p no:platformdirs -q --durations=5 tests/test_feature_config_key_liveness.py`）：优化前画像中该文件在 4 进程并行画像下累计 **132.8s**（69 用例，`_string_literals_outside_config_layer` 被调用约 35 次、每次全量解析约 590 个 `pet/` 文件）；加 `lru_cache` 后顺序实测见下方实测记录。
- `test_pack_download.py` 中 `test_size_mismatch_rejected` 与 `test_unreachable_host_raises_clear_error`：优化前画像分别为 **33.82s / 53.36s**（重试退避真实 `time.sleep` 各睡约 33–36 秒），桩 sleep 后重试次数与断言不变，实测耗时见下方记录。
- 受影响测试分组并行实跑中两个提速文件的 JUnit 累计耗时：`config_key_liveness=6.1s`、`pack_download=31.7s`。
- 冷导入与稳态开销：本批纯删死模块与死定义，不新增运行路径、不新增线程/定时器/网络/磁盘调用；`k32_ui` 运行路径不变。

## 五、实机运行记录

- 生产闭包与 import 审计脚本：全 `pet/` 非 `__init__` 生产不可达模块 **0 个**（`harness_contracts` 为按路径读 JSON 的数据目录）；`pet/`、`scripts/`、`tools/` 对已删模块和 5 个已删产品符号的非测试 import **0 条**；`dynamic_hidden_imports` 声明目标缺文件 **0 个**。
- 全量 `pytest --collect-only`：`25170 tests collected in 89.97s (0:01:29)`（本批 collect 结果），rc=0。
- 受影响测试 + 守卫实跑（2 个独立 pytest 进程，JUnit 核账）：总计 1484 条，失败 0、错误 0、跳过 5。
- 提速文件单独顺序复测：`顺序实测两文件共 124 条：124 passed in 40.39s（画像并行口径下两文件累计约 230.5s）；test_unreachable_host_raises_clear_error 由 53.36s 降至 20.76s，test_size_mismatch_rejected 掉出最慢前 5（原 33.82s）`
- 核心门控/配置键活性守卫补测：`test_feature_modules_gating.py + test_feature_gate_guards.py + test_docs_backlog.py 实跑：229 passed in 54.67s（0 失败）`

## 六、测试与验证

| 门 | 结果 |
|---|---|
| 全部改动文件 `ast.parse` + `ruff check` | 0 语法错误，`All checks passed!` |
| 全量 `pytest --collect-only -q tests/` | `25170 tests collected in 89.97s (0:01:29)`，0 收集错误 |
| 受影响测试 + 核心守卫分组实跑（含引用守卫 `test_reference_citations`、分片守卫 `test_ci_workflows`/`test_ci_shards_env`、打包清单守卫 `test_onedir_lazy_imports`、新 UI `k32_recovered` 等） | 1484 passed 口径中失败 0 / 错误 0（0 失败 0 错误放行） |
| 两套 e2e 基线清单守卫 | `test_product_e2e_manifest.py` 与 `test_real_e2e_manifest.py` 全过（`--update` 自检 rc=0） |
| 交付证据纪律 `test_pr_report_discipline.py` | 本报告写入后实跑通过 |
