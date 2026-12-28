# 肥鱼助手废弃旧界面与死原型模块清理 PR 报告

> **基线**：`4e6f1299`（merge: PR #473 时序测试修复后的本地 main 基点）
> **分支**：`chore/remove-dead-assistant-ui`　**日期**：`2026-12-28`
> **范围**：291 个受控文件（+652 / −100590）；删除 `pet/assistant/` 死模块 32 个（22734 行）、旧面板专用截图/压测脚本 6 个、纯旧栈测试文件 95 个
> **关联**：PR #463 曾将 `release/45-final` 整批合入 `main`，把已被 `k32_ui` 替代的旧 `panel.py`（图 1 旧 UI）留在仓库；本批按用户要求彻底清理。

## 一、核心特性

仓库里长期并存着两套助手界面：现行默认新界面（`pet/assistant/entry.py` 的 `open_panel` 只装配 `k32_ui.K32RecoveredPanel`，即图 2「桌面智能体工作台」）和已经被替代的旧面板 `pet/assistant/panel.py`（图 1 带「目标」「工具证据」「输入任务，或 / 调用命令」的旧 `AssistantPanel`）。作者反馈用 GPT 生成 PPT / Release 配图时参考到了旧 UI；本批把废弃旧界面源码、只服务旧面板的专属组件模块、废弃 `k32_*` 原型散件和只测这套死代码的测试从仓库删除，避免源码阅读、AI 配图取材或脚本渲染再次拿到旧界面。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 现行助手入口不变 | `pet/assistant/entry.py::open_panel` 继续只实例化 `pet/assistant/k32_ui/panel.py` 的 `K32RecoveredPanel`；`k32_ui/` 一行未删改。 |
| 2 | 旧界面死代码彻底删除 | 删除 `pet/assistant/panel.py`（8,063 行）、`sidebar.py`、6 个零引用 `k32_*` 原型模块、以及 24 个在移除旧面板后生产闭包不可达的旧面板专属组件模块（共 32 个文件、22,734 行）。 |
| 3 | 只服务旧界面的渲染/压测脚本删除 | 删除 `scripts/render_assistant_ui.py`、`scripts/capture_context_ring_real.py` 与 4 个 `tools/` 下旧面板截图/压测脚本，杜绝再用旧渲染脚本产出图 1 界面截图。 |
| 4 | 测试精确收敛而非一刀切 | 删除 95 个纯旧栈测试文件；在 149 个仍含活代码测试的文件里只摘除引用被删模块的用例/fixture/import；跨文件借用的纯假后端/fixture 宿主保留在原文件原位；4 道仍守卫活代码的结构守卫只从清单摘除 `panel.py` 而保留。 |

**红线 / 不变量**：现行默认助手界面、打包数据（`module.toml`、`assets/skills`、`harness_contracts` 数据目录）与 `k32_ui` 行为完全不变；配置键字面量守卫、模块清单守卫、架构守卫保持全绿。

## 二、修改文件说明

### 产品代码与文档（非删除行明细）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/assistant/harness_lane.py` | +1 / −1 | `_RecoveryCard` 导入改到真正定义处 `recovery_card.py`，不再经旧 `panel.py` 转口；其余旧栈非 UI 后端逻辑未动 |
| `pet/assistant/commands.py` | +1 / −2 | 同步注释/docstring 中的守卫名或面板入口指向（现行入口在 `k32_ui` / `entry.py`） |
| `pet/assistant/heavy_imports.py` | +2 / −3 | 同步注释/docstring 中的守卫名或面板入口指向（现行入口在 `k32_ui` / `entry.py`） |
| `pet/assistant/session_search.py` | +3 / −3 | 同步注释/docstring 中的守卫名或面板入口指向（现行入口在 `k32_ui` / `entry.py`） |
| `scripts/bench_session_open.py` | +0 / −159 | 仅删除内部构造旧 `AssistantPanel` 的 `open_once` 函数及因此闲置的 import；保留 7 个存活测试借用的 `body`/`events`/`seed_store` |
| `scripts/dynamic_hidden_imports.py` | +6 / −12 | 从 `CHAT_ONLY_TARGETS` 移除 5 个已删模块名（PyInstaller hidden-import 隐患），并更新指向旧面板的过时注释 |

### 删除的 32 个 `pet/assistant/` 死模块

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/assistant/model_workspace.py` | +0 / −56 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/send_prep.py` | +0 / −68 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/activity_lines.py` | +0 / −77 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/session_library.py` | +0 / −83 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/trust_confirm.py` | +0 / −90 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/session_delete_confirm.py` | +0 / −93 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/composer_sizing.py` | +0 / −102 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/k32_theme.py` | +0 / −107 | 早期废弃的 `k32_*` 原型散件，全仓生产零引用，整体删除 |
| `pet/assistant/notes.py` | +0 / −111 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/attachment_lifecycle.py` | +0 / −119 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/slash_trigger.py` | +0 / −161 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/compaction_retry.py` | +0 / −163 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/status_facts.py` | +0 / −175 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/undo_ui.py` | +0 / −191 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/search_wiring.py` | +0 / −217 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/ask_card.py` | +0 / −350 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/plan_card.py` | +0 / −354 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/plan_approval.py` | +0 / −378 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/slash_palette.py` | +0 / −494 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/plan_view.py` | +0 / −598 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/sidebar.py` | +0 / −629 | 旧面板专属侧栏组件 `AssistantSidebar`，新界面 `k32_ui` 不使用，整体删除 |
| `pet/assistant/k32_message.py` | +0 / −735 | 早期废弃的 `k32_*` 原型散件，全仓生产零引用，整体删除 |
| `pet/assistant/side_question_ui.py` | +0 / −780 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/queue_strip.py` | +0 / −825 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/search_ui.py` | +0 / −857 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/conversation_usage.py` | +0 / −955 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/goal_autocontinue.py` | +0 / −1002 | 仅被旧 `panel.py`/`sidebar.py` 懒加载链引用的旧面板专属组件模块（生产不可达闭包核实），整体删除 |
| `pet/assistant/k32_chrome.py` | +0 / −1014 | 早期废弃的 `k32_*` 原型散件，全仓生产零引用，整体删除 |
| `pet/assistant/k32_cards.py` | +0 / −1199 | 早期废弃的 `k32_*` 原型散件，全仓生产零引用，整体删除 |
| `pet/assistant/k32_backend.py` | +0 / −1248 | 早期废弃的 `k32_*` 原型散件，全仓生产零引用，整体删除 |
| `pet/assistant/k32_panel.py` | +0 / −1440 | 早期废弃的 `k32_*` 原型散件，全仓生产零引用，整体删除 |
| `pet/assistant/panel.py` | +0 / −8063 | 图 1 旧版 `AssistantPanel` 主面板模块，生产入口已只走 `k32_ui.K32RecoveredPanel`，整体删除 |

### 删除的旧面板专用脚本/工具

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `tools/settings_pinned_footer_perf.py` | +0 / −197 | 只渲染/压测已删除的旧 `AssistantPanel` 的旧截图/性能脚本，随旧面板一并退役（其中 `tools/assistant_ui_shot.py` 自身已标注过时勿用） |
| `tools/write_trust_shot.py` | +0 / −274 | 只渲染/压测已删除的旧 `AssistantPanel` 的旧截图/性能脚本，随旧面板一并退役（其中 `tools/assistant_ui_shot.py` 自身已标注过时勿用） |
| `scripts/capture_context_ring_real.py` | +0 / −310 | 只渲染/压测已删除的旧 `AssistantPanel` 的旧截图/性能脚本，随旧面板一并退役（其中 `tools/assistant_ui_shot.py` 自身已标注过时勿用） |
| `tools/write_trust_perf.py` | +0 / −316 | 只渲染/压测已删除的旧 `AssistantPanel` 的旧截图/性能脚本，随旧面板一并退役（其中 `tools/assistant_ui_shot.py` 自身已标注过时勿用） |
| `tools/assistant_ui_shot.py` | +0 / −959 | 只渲染/压测已删除的旧 `AssistantPanel` 的旧截图/性能脚本，随旧面板一并退役（其中 `tools/assistant_ui_shot.py` 自身已标注过时勿用） |
| `scripts/render_assistant_ui.py` | +0 / −2197 | 只渲染/压测已删除的旧 `AssistantPanel` 的旧截图/性能脚本，随旧面板一并退役（其中 `tools/assistant_ui_shot.py` 自身已标注过时勿用） |

### 删除的纯旧栈测试文件（95 个）

这些文件的全部测试目标都是已删除的旧面板、旧侧栏或 24 个旧专属组件（部分同时借用 `test_assistant_panel` 的假服务工具，纯工具仍保留在保留宿主中）：

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `tests/test_harness_digest_paging.py` | +0 / −29 | 被测对象已随本批删除，整文件移除 |
| `tests/test_c4_panel_approval_retirement.py` | +0 / −69 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_reconnect_identity.py` | +0 / −72 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_session_library.py` | +0 / −76 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_video_transport_matrix.py` | +0 / −76 | 被测对象已随本批删除，整文件移除 |
| `tests/test_harness_digest_history_boundary.py` | +0 / −76 | 被测对象已随本批删除，整文件移除 |
| `tests/test_harness_digest_panel.py` | +0 / −79 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_goal_autocontinue_worker_payload.py` | +0 / −81 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_submit_uncertain.py` | +0 / −88 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_rewind_availability_ui.py` | +0 / −103 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_final2_stale_busy.py` | +0 / −109 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_harness_rewind_undo.py` | +0 / −120 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_delivery_d3_source_utf16.py` | +0 / −126 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_question_subscription.py` | +0 / −127 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_overhaul_s0.py` | +0 / −130 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_queue_rejection_retry.py` | +0 / −131 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_plan_pending_stop.py` | +0 / −138 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_empty_state_padding.py` | +0 / −139 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_search_enable_notice.py` | +0 / −141 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_goal_autocontinue_evaluator.py` | +0 / −143 | 被测对象已随本批删除，整文件移除 |
| `tests/test_c4_history_panels.py` | +0 / −145 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_attachment_lifecycle.py` | +0 / −157 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_activity_dock.py` | +0 / −159 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_harness_plan_approval.py` | +0 / −160 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_fish_expansion.py` | +0 / −162 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_model_limit_visible.py` | +0 / −175 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_overhaul_h.py` | +0 / −176 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_journey_45.py` | +0 / −188 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_goal_action_history.py` | +0 / −196 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_goal_continue_dispatch.py` | +0 / −202 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_settings_subpage.py` | +0 / −203 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_harness_execution_rewind.py` | +0 / −214 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_final2_background_gui_query.py` | +0 / −220 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_harness_delivery_notify.py` | +0 / −224 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_harness_artifacts_e2e.py` | +0 / −231 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_sidebar_current_page.py` | +0 / −234 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_final2_editor_release.py` | +0 / −239 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_recall_live_branch.py` | +0 / −242 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_undo_thread_lifetime.py` | +0 / −242 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_settings_draft_lifecycle.py` | +0 / −243 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_overhaul_s5.py` | +0 / −245 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_session_auto_restore.py` | +0 / −250 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_overhaul_integration.py` | +0 / −259 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_session_rows_rebuild.py` | +0 / −261 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_harness_cross_session_recovery.py` | +0 / −264 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_harness_lifecycle_close.py` | +0 / −271 | 被测对象已随本批删除，整文件移除 |
| `tests/test_c4_panel_cross_period.py` | +0 / −271 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_conversation_usage_offthread.py` | +0 / −273 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_goal_autocontinue_stop.py` | +0 / −274 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_status_facts.py` | +0 / −274 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_final2_plan_background.py` | +0 / −281 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_overhaul_s4.py` | +0 / −281 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_plan_context_owner.py` | +0 / −283 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_harness_queue_identity.py` | +0 / −286 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_recall_b1b2.py` | +0 / −286 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_conversation_usage_switch.py` | +0 / −298 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_budget_history_ack.py` | +0 / −299 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_close_editor.py` | +0 / −301 | 被测对象已随本批删除，整文件移除 |
| `tests/test_chat_page_form.py` | +0 / −304 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_goal_autocontinue_retry.py` | +0 / −308 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_plan_pending_owner.py` | +0 / −326 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_prepare_session_binding.py` | +0 / −328 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_overhaul_decisions.py` | +0 / −339 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_p0_plan_execute.py` | +0 / −341 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_fail_closed_dispatch.py` | +0 / −367 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_plan_view.py` | +0 / −371 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_plan_ui.py` | +0 / −377 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_ui_final_f123.py` | +0 / −396 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_final2_attest_gui_query.py` | +0 / −406 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_panel_lifecycle.py` | +0 / −436 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_close_remaining_regressions.py` | +0 / −447 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_steering_uncertain.py` | +0 / −450 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_recall_action.py` | +0 / −453 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_goal_visibility_queue.py` | +0 / −474 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_side_question_reading.py` | +0 / −501 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_command_audit_fixes.py` | +0 / −508 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_rewind_offthread.py` | +0 / −509 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_mirror_wiring.py` | +0 / −519 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_recall_b3b4b5.py` | +0 / −533 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_slash_new_ui.py` | +0 / −535 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_delivery_final3_lane_regressions.py` | +0 / −581 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_ack_final_regressions.py` | +0 / −586 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_attachment_retry.py` | +0 / −592 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_attachments.py` | +0 / −597 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_recall_history.py` | +0 / −616 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_queue_recall.py` | +0 / −646 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_release_candidate_regressions.py` | +0 / −723 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_ui_final_decisions_async.py` | +0 / −775 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_session_draft.py` | +0 / −906 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_close_reopen.py` | +0 / −924 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_final2_identity_regressions.py` | +0 / −981 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_ui_final_lane_async.py` | +0 / −985 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_close_identity_regressions.py` | +0 / −1162 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_steering_panel.py` | +0 / −1424 | 被测对象已随本批删除，整文件移除 |
| `tests/test_assistant_delivery_lane_regressions.py` | +0 / −1691 | 被测对象已随本批删除，整文件移除 |

### 修改的测试文件（149 个，逐文件增删与原因）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `tests/test_onedir_lazy_imports.py` | +0 / −10 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_problem_notice.py` | +0 / −11 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_unified_ui.py` | +0 / −18 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_visual_cleanup.py` | +0 / −19 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_attachment_documents.py` | +0 / −23 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_l1.py` | +0 / −24 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_slash_commands.py` | +0 / −25 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_compaction_guard.py` | +0 / −27 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_visible_token_numbers.py` | +0 / −28 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_side_question_service.py` | +0 / −30 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_s2.py` | +0 / −31 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_cards_failure_state.py` | +0 / −32 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_process_ownership.py` | +0 / −41 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_chat_agent_progress.py` | +0 / −41 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_wiring.py` | +0 / −42 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_w5b.py` | +0 / −45 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_offthread_imports.py` | +0 / −47 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_self_drawn_final.py` | +0 / −47 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_chat_attachment_tray_reject_row.py` | +0 / −47 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_chat_legacy_delete_confirm.py` | +0 / −48 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_plan_context.py` | +0 / −49 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_activity.py` | +0 / −51 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_human_error.py` | +0 / −53 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_memory_list.py` | +0 / −54 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_stream_coalesce.py` | +0 / −57 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_compaction_retry.py` | +0 / −58 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_goal_conversation.py` | +0 / −58 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_task_records_performance.py` | +0 / −59 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_ui2_cards_fact.py` | +0 / −59 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_permission_vocabulary.py` | +0 / −60 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_settings.py` | +0 / −63 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_chat_composer_paste_fold.py` | +0 / −63 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_harness_usage_surface.py` | +0 / −64 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_migration_ui.py` | +0 / −70 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_settings_engine.py` | +0 / −70 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_memory_fish.py` | +0 / −75 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_s1.py` | +0 / −76 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_settings_rows.py` | +0 / −77 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_fish_settings.py` | +0 / −79 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_reconcile_e2e.py` | +0 / −89 | 保留跨文件借用的纯测试夹具/假后端与测试活逻辑，仅移除引用已删旧 UI 模块的用例、fixture 与失效 import |
| `tests/test_assistant_turn.py` | +0 / −90 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_memory_extract.py` | +0 / −101 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_p0_memory_privacy.py` | +0 / −102 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_six_page_style.py` | +0 / −103 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_chat_broadcast.py` | +0 / −108 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_verification_inconclusive.py` | +0 / −110 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_turn_journal_context.py` | +0 / −110 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_panel.py` | +0 / −113 | 保留跨文件借用的纯测试夹具/假后端与测试活逻辑，仅移除引用已删旧 UI 模块的用例、fixture 与失效 import |
| `tests/test_assistant_overhaul_l2.py` | +0 / −115 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_s6.py` | +0 / −119 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_search_paging.py` | +0 / −128 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_no_modal_surfaces.py` | +0 / −131 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_exec_tier.py` | +0 / −143 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_question_request_wire.py` | +0 / −143 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_background_view.py` | +0 / −151 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_app_exit_order.py` | +0 / −158 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_a1.py` | +0 / −159 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_ui_ops55.py` | +0 / −159 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_perf_guards.py` | +0 / −186 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_budget_top_up.py` | +0 / −190 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_kept_session.py` | +0 / −212 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_history_window.py` | +0 / −213 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_ui_final_settings_theme.py` | +0 / −235 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_ui_batchb.py` | +0 / −239 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_sessions.py` | +0 / −243 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_settings_simplified.py` | +0 / −243 | 保留跨文件借用的纯测试夹具/假后端与测试活逻辑，仅移除引用已删旧 UI 模块的用例、fixture 与失效 import |
| `tests/test_assistant_ai_window_entry.py` | +0 / −246 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_c4_disconnect_and_admission.py` | +0 / −251 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_background_stdio_e2e.py` | +0 / −264 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_write_confirm_ui.py` | +0 / −277 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_w2_ui2a.py` | +0 / −294 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_settings_advanced.py` | +0 / −324 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_approval.py` | +0 / −338 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_visual_tokens.py` | +0 / −346 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_attachments.py` | +0 / −348 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_s6.py` | +0 / −365 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_settings_config_async.py` | +0 / −417 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_goal_continue_e2e.py` | +0 / −421 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_jobs_ui.py` | +0 / −452 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_task_records_harness.py` | +0 / −462 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_settings.py` | +0 / −480 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_startup2.py` | +0 / −542 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_context_ring_real_harness.py` | +0 / −562 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_context_ring.py` | +0 / −565 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_conversation_usage.py` | +0 / −642 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_delivery_final2_lane_regressions.py` | +0 / −646 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_schedule_production.py` | +0 / −651 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_search_wiring.py` | +0 / −698 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_settings_visual_spec.py` | +0 / −1247 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_harness_lane_send_text_callers.py` | +1 / −1 | 扫描器非空转守卫的存活调用点期望更新为 `goal_continue.py`（原期望含已删旧面板文件） |
| `tests/harness_digest_kill_helper.py` | +1 / −5 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_impression.py` | +1 / −23 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_goal_waiting_review.py` | +1 / −43 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_steer_turn_identity.py` | +1 / −58 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_a2.py` | +1 / −65 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_attachment_cleanup.py` | +1 / −67 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_side_question_followup.py` | +1 / −68 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_image_pick_gate.py` | +1 / −70 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_empty_state_capability.py` | +1 / −79 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_attachment_provenance.py` | +1 / −81 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_settings_unify.py` | +1 / −85 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_first_connect.py` | +1 / −122 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_c3.py` | +1 / −123 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_session_workspace_rail.py` | +1 / −124 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_close_confirm_prepare_barrier.py` | +1 / −132 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_p.py` | +1 / −133 | 保留跨文件借用的纯测试夹具/假后端与测试活逻辑，仅移除引用已删旧 UI 模块的用例、fixture 与失效 import |
| `tests/test_assistant_attachment_ledger_wiring.py` | +1 / −138 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_terminal_truth.py` | +1 / −138 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_chat_prefs.py` | +1 / −140 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_queue_attachment_only.py` | +1 / −154 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_motion.py` | +1 / −158 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_memory_turn_wiring.py` | +1 / −159 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_image_ocr_fallback.py` | +1 / −164 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_d.py` | +1 / −172 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_decision_priority.py` | +1 / −207 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_usage.py` | +1 / −207 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_compaction_status.py` | +1 / −226 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_static_visual.py` | +1 / −235 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_ui_final_f489.py` | +1 / −240 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_product_reset.py` | +1 / −242 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_hidpi_small_screen.py` | +1 / −243 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_p0_attachment_async.py` | +1 / −244 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_rewind_ui.py` | +1 / −248 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_activity_visual.py` | +1 / −260 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_c4.py` | +1 / −276 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_conversation.py` | +1 / −353 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_plan_card.py` | +1 / −398 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_pet_voice.py` | +1 / −417 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_overhaul_c1.py` | +1 / −443 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_standing_sidebar.py` | +1 / −468 | 保留跨文件借用的纯测试夹具/假后端与测试活逻辑，仅移除引用已删旧 UI 模块的用例、fixture 与失效 import |
| `tests/test_goal_records_product_regressions.py` | +1 / −504 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_inline_batch2.py` | +1 / −554 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_harness_e_ui_w9.py` | +1 / −568 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_steer_plan.py` | +1 / −583 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_ask_ui.py` | +1 / −613 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_decision_surfaces.py` | +1 / −715 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_harness_digest_delivery.py` | +1 / −726 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_recovery_panel.py` | +1 / −731 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_side_question_ui.py` | +1 / −822 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_delivery_notify.py` | +1 / −1069 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_goal_autocontinue.py` | +1 / −1141 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_slash_ui.py` | +1 / −1233 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_chat_scroll_pin.py` | +2 / −51 | 贴底计时器共用守卫参数表移除已删 `assistant/panel.py`，保留 `chat` 两个活宿主检查 |
| `tests/test_assistant_overhaul_c2.py` | +2 / −182 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_self_drawn_theme.py` | +2 / −183 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_attachment_prepare_timeout.py` | +2 / −203 | 移除引用已删旧 UI 模块的测试用例/fixture/字符串 patch 目标与失效 import，保留其余测试活代码用例 |
| `tests/test_assistant_guards.py` | +6 / −8 | 字面量闭集守卫更新为 2 个存活载体（`entry.py`、`namespace.py`），移除已删 `panel.py` |
| `tests/test_architecture.py` | +28 / −57 | 骨架行预算表摘除已删除的 `assistant/panel.py` 条目及对应常量；其余骨架预算守卫原样保留 |
| `tests/test_assistant_panel.py` | +137 / −6069 | 保留跨文件借用的纯测试夹具/假后端与测试活逻辑，仅移除引用已删旧 UI 模块的用例、fixture 与失效 import |

### 文档更新

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `docs/INDEX.md` | +2 / −0 | AGENTS.md 骨架预算表移除旧 `panel.py` 行并注明现行入口；PR 报告与 INDEX 登记按交付纪律新增 |
| `AGENTS.md` | +2 / −1 | AGENTS.md 骨架预算表移除旧 `panel.py` 行并注明现行入口；PR 报告与 INDEX 登记按交付纪律新增 |
| `docs/PR-REPORT-ASSISTANT-LEGACY-UI-CLEANUP-2026-12-28.md` | +403 / −0 | AGENTS.md 骨架预算表移除旧 `panel.py` 行并注明现行入口；PR 报告与 INDEX 登记按交付纪律新增 |

### 未改动（故意保留）

- `pet/assistant/k32_ui/**`：现行默认界面，一字未动。
- `pet/assistant/harness_lane.py`：非 UI 的旧面板协作者，`mode_chip`、`goal_criteria`、`harness_records` 仍含对它的懒加载桥接引用，且有约 90 个测试文件覆盖它及其共享后端链路；本批只把它的 `_RecoveryCard` 导入改到定义处，不删除文件本体（避免把 80+ 个同时测调度/子进程/后端投影活逻辑的测试文件误删）。
- `pet/assistant/cards.py`、`settings.py`、`settings_host.py`、`task_tree_view.py` 等仍被保留测试或存活模块引用的共享组件文件未删除。
- `pet/assistant/harness_contracts/`：仅含数据 JSON 的契约资产目录（`import_bundle_schema.py` 按路径读取），不属于 UI 代码，保留。
- `scripts/bench_session_open.py`：7 个存活测试文件借用其 `body`/`events`/`seed_store` 造数函数，仅删除内部构造旧 `AssistantPanel` 的 `open_once` 函数，脚本其余部分保留。

## 三、实现要点

1. **删除集以运行时 import 闭包确定**：以 `pet/` 非助手模块对 `pet.assistant` 的真实 import 与 `pet.assistant.entry` 为种子，跟随 AST `Import`/`ImportFrom` 及字符串 import 引用求不动点闭包；`panel.py`+`sidebar.py` 移除后不可达的模块逐一 grep 核对 `module.toml` 配置键字面量与字符串动态加载，确认无生产消费后入选。`harness_contracts` 数据目录经人工核查排除，不误删。
2. **测试污点不动点清理**：用 AST 对全 `tests/` 做跨文件不动点传播，覆盖直接 import 被删模块、`patch("pet.assistant.<deleted>...")` 字符串目标、`pytest.fixture` 参数名注入、`self.<method>` 类内调用、跨文件 helper/fixture 借用与再导出、以及被移除模块级 import 别名。只有整文件测试均污点化的测试文件才整删；混合文件只删污点函数/方法（保留 `setUp`/未污点测试），避免整文件误删活功能用例。
3. **跨文件纯 helper 原地保留**：对 `test_assistant_panel.py`、`_HistoryClient`/`_PlanClient` 等仍被其它存活测试 import 的纯测试替身与工具函数，保留其原文件宿主位置（只删掉该文件里的旧面板测试），因此无需改 168 个借用方的 import 路径，也不产生 QApplication 提前实例化副作用。

## 四、性能分析

**方法（可复现）**：
- 冷导入墙钟：`python -s -B -c "import pet.assistant.entry, pet.app, pet.module_manifest"`（`PYTHONNOUSERSITE=1`、`PYTHONPATH=.venv/Lib/site-packages`、`QT_QPA_PLATFORM=offscreen` 子进程计时，n=7 取中位数）。
- 测试收集：`pytest -p no:platformdirs --collect-only -q tests/`（同机同环境，对比删除前基线与删除后）。
- 环境：Windows 11 本地桌面、CPython 3.13.5、PySide6（`.venv` 现有依赖）。

| 指标 | 实测 | 归属（热路径 / 新增 / 既有） |
|---|---|---|
| 主入口冷导入墙钟中位数（7 次） | 1488.5 ms（样本 1457.7–1514.8 ms） | 既有启动链（`entry.py` 本就不 import 旧 `panel.py`） |
| 全量 `pytest --collect-only` 墙钟 | 删除前 131.57 s / 28,061 条 → 删除后 93.04 s / 25,772 条（收集耗时 −29.3%，少收集 2,289 条死测试） | 测试基建收集路径 |
| 源码树规模 | 仓库受控文件净减少约 99938 行（删除 22734 行死产品代码、约 33439 行纯死测试文件及混合文件内死用例） | 仓库体积/IDE 与 AI 索引负载 |

**结论**：① 稳态运行开销零变化——`entry.open_panel` 自 K32 切换后本就不加载旧 `panel.py`，运行期不新增也不减少任何稳态执行路径；② 无新增路径（纯删除与 import 指向修正），无新增系统调用/网络/磁盘/线程/定时器；③ 内存无增长（删死代码）；④ 直接收益是消除旧界面被误读/误截图/误生成的来源，并减少 CI 测试收集量与旧栈用例耗时（净减 2,289 条测试收集节点，预计缓解 CI 超长与部分时序波动）。

## 五、实机运行记录

见下方「六、测试与验证」中在本机真实执行（非 CI）的命令与输出摘要；另含本机真实 `QApplication`（offscreen）下调用 `pet.assistant.entry.open_panel` 的装配冒烟：验证打开出来的窗口类为 `pet.assistant.k32_ui.panel.K32RecoveredPanel`，且 `pet.assistant.panel` 模块在包内已不存在（`find_spec("pet.assistant.panel") is None`）。

## 六、测试与验证

| 门 | 命令（均在本机真实环境、offscreen、D 盘 TEMP/TMP 下运行） | 实测结果 |
|---|---|---|
| 语法全量 AST 解析 | 对 `pet/`、`tests/`、`scripts/`、`tools/` 全部 `.py` 做 `ast.parse`（2,065 个文件） | **0 个语法错误** |
| Ruff（F 规则） | `ruff check <全部改动与新增 .py 文件>`（`select=["F"]`，与仓库 pyproject 一致） | `All checks passed!`（0 错误，含 0 个 F821/F811） |
| 全量测试收集 | `python -m pytest -p no:platformdirs --collect-only -q tests/`（`PYTHONNOUSERSITE=1`、`QT_QPA_PLATFORM=offscreen`、`PET_HARNESS_BIN=<baseline-4.5.0 release exe>`） | `rc=0`，**25,635 collected in 92.26s**，0 收集报错（基线 28,061 条 / 131.57s，减少 2,426 条死用例、收集耗时降低 29.9%） |
| 受影响测试实跑（被修改测试文件全部用例 + 打包 hidden-import 守卫 + 恢复的贴底/扫描守卫） | 分 2 个独立 pytest 进程并行实跑（`run_affected.py` 生成清单并写 JUnit XML），覆盖 150+ 个被修改测试文件中的全部 2,041 条用例 | **2,041 passed / 0 failed / 0 error**（两组分别 1,035 / 1,006，JUnit 核对，耗时 125.3s） |
| 架构/字面量/清单/门控/配置键活性/文档/新 UI 守卫 + 打包动态目标清单守卫 | `pytest -q tests/test_architecture.py tests/test_assistant_guards.py tests/test_source_manifest.py tests/test_module_manifest.py tests/test_feature_modules_gating.py tests/test_feature_gate_guards.py tests/test_feature_config_key_liveness.py tests/test_assistant_k32_recovered.py tests/test_assistant_k32_model_capabilities.py tests/test_docs_backlog.py tests/test_onedir_lazy_imports.py` | 见 `772 passed in 247.44s（0 失败）`（同一最终源码树实跑） |
| 打包动态目标守卫（单独核对） | `scripts/dynamic_hidden_imports.py` 移除 5 个已删模块后由 `test_onedir_lazy_imports.py` 核对（含 `TestSingleSource::test_declared_targets_are_real_modules` 与源码扫描对账） | 全通过（证实剩余 `pet/` 源码无对已删模块的动态字符串导入漏登） |
| 真机入口装配冒烟 | 本机 `QApplication`（offscreen）+ 临时目录 `Config` 调 `pet.assistant.entry.open_panel(instance)`（脚本 `smoke_k32_entry.py`） | 实开窗口类型为 `pet.assistant.k32_ui.panel.K32RecoveredPanel`；`find_spec("pet.assistant.panel")`、`sidebar`、`slash_palette`、`k32_backend` 全部为 `None`；窗口正常 `show()` 与关闭，exit=0 |
| 交付证据纪律 | `pytest -q tests/test_pr_report_discipline.py`（本报告与 `INDEX.md` 登记写入后执行） | 通过 |

**首轮受影响实跑发现并已闭环的问题（诚实记录）**：
- 第一轮跑 1,884 条时出现 84 个失败/错误，根因全部是清理脚本对「函数内局部 import 被删测试符号」和「通过模块别名属性访问已删再导出别名（`harness._panel`、`ui.asst_panel`）」两处跨模块污点传递遗漏；把这两类局部 import 解析并入 AST 污点不动点后从干净 HEAD 重跑，受影响用例全部清零失败。
- `test_onedir_lazy_imports.py` 抓到 `scripts/dynamic_hidden_imports.py` 的 `CHAT_ONLY_TARGETS` 里仍残留 5 个已删模块名（`plan_card`、`plan_view`、`search_ui`、`ask_card`、`conversation_usage`）——这是真实的 PyInstaller hidden-import 打包隐患，已从清单中删除并更新过时注释，守卫转绿。
- 首轮有 1 条 `test_reveal_follows_a_second_layout_without_range_change` 在两进程并行负载下出现 1 次布局范围检查失败（`reveal.py` 本批未改、用例源码未改），在第二轮 2,041 条完整重跑中已通过。
- 未在本机重跑顺序 4 分片全量 25,635 条（按仓库 `ci_shards.py` 纪律单片顺序跑约需 40–80 分钟，且 CI 会在 ubuntu/windows/macos 三平台跑标准全量门禁）；完整全量以本 PR 的 GitHub CI 结果为准，PR 不自行合并。

**tidiness 自查**：删除了废弃旧 UI 与其专属组件/原型文件/专用渲染脚本/专属测试，无新增重复实现、无未用 import（ruff F 全绿）；更新了 `AGENTS.md` 骨架预算表、`dynamic_hidden_imports.py` 注释、`session_search.py`/`commands.py`/`heavy_imports.py` 中指向旧面板的过时文字；故意保留的非 UI `harness_lane.py` 与共享测试替身宿主已在「未改动」节列明原因。

---

### 原第二轮修正对照记录

第一轮清理脚本按直接 import 删除后，全量收集 `rc=0`（28,061 → 25,772 条），但 1,884 条受影响测试实跑暴露了上述局部 import 跨模块污点漏传；随后补齐污点规则、从干净 HEAD 重跑清理脚本、再次恢复 4 道活守卫并修正 `dynamic_hidden_imports.py`，最终在 25,635 条收集基线上实跑 2,041 条受影响测试全绿。

---

## 第二轮改进（PR #474 首轮 CI 红修复与残留死文件审计闭环，2026-12-28）

### 根因与追加改动

首轮 CI（run 52272090955）暴露了本机受影响子集没覆盖到的 4 类问题；同时按用户追问「确定都清理干净了吗」做了全目录符号审计与生产闭包复扫，追加发现并清掉 3 个漏网死文件：

1. **隔离崩溃族 `tests/test_assistant_k6b1_crash.py` 仍在子进程字符串里 `from pet.assistant import panel`**（首轮污点匹配只认 `pet.assistant.panel` 点分串，没识别 `from pet.assistant import panel` 字符串写法），在 macOS/ubuntu 隔离族各红 3 条。该文件 3 条用例全部通过旧 `AssistantPanel`（`panel._steering_pending`、`send_message(steer=True)`）测旧面板忙时插话崩溃一致性 → 文件整体删除；`scripts/ci_shards.py` 的 `ISOLATED_FAMILIES` 置为空元组（用例级隔离机制本身保留）；`tests/test_ci_workflows.py` 的隔离机制单测改为注入合成族 `tests/test_synthetic_crash_family.py`，隔离粒度与核账断言一字未弱。`test_ci_shards_env.py` 对空列表实测全过。
2. **两套 e2e 基线清单未同步**：按仓库官方命令 `python -B -m tests.product_e2e_manifest --update` 与 `tests.real_e2e_manifest --update` 重生成（更新工具自带规模与清单自检，写盘后 `problems()` 自检通过），新基线为产品 e2e 135 文件 / 706 用例、真 e2e 35 文件 / 109 用例。
3. **注释引用漂移 `test_reference_citations.py`**：删除旧测试函数后 16 处 docstring/注释仍用 `path.py::test_name` 引用已删测试或 `panel.py::AssistantPanel...`，已全部改为现存测试文件路径或纯文字说明，守卫实测通过。
4. **ubuntu 上 `default_fs_roots()` 返回空导致 6 条 `test_scheduler_runtime` 与 1 条 `test_assistant_workspace_display` 失败**：`default_fs_roots` 带 `@lru_cache(maxsize=2)` 按进程缓存，而 headless `ubuntu-latest` 上默认桌面/文档/下载目录不存在（天然为空）。此前 `main` 能过是靠同进程前序测试碰巧先暖了非空 `lru_cache`；本批删文件改变分片构成后暖机运气消失。不改产品 `default_fs_roots` 行为，在两个测试文件里显式 monkeypatch `pet.chat.agent_tools.default_fs_roots` 为本用例真实存在的临时目录，消除对宿主目录与进程缓存暖机顺序的依赖。
5. **追加删掉的死文件 3 个 + 旧面板专用脚本 1 个（实际共 4 个文件）**：
   - `pet/assistant/ocr_cloud.py`（319 行，自身与 `image_degrade.py` 文档均明确「未接生产、全 `pet/` 零调用、无设置开关」）及专属测试 `tests/test_ocr_cloud_deepseek.py`；同步清理 `image_degrade.py`、`image_ocr.py` 中把它描述成现存可用模块的注释。删后复扫：**`pet/assistant/` 生产闭包不可达的模块只剩纯数据目录 `harness_contracts`（按文件路径读 JSON，不 import）**。
   - `tools/assistant_ui_perf.py`（通过 `from tests.test_assistant_panel import _panel` 间接构造旧面板做性能测量的探针，因走测试模块中转首轮脚本未覆盖）与 `tests/test_ocr_cloud_deepseek.py` 一起清理；全仓 `scripts/`、`tools/` AST 符号审计已确认除 `scripts/smoke_petcore_webkit.py` 一处与本批无关的 `petcore_feature_tool_ai_browser` 字符串目标外无失效 import。
   - `pet/assistant/cards.py` 里零调用方的旧输入框提示块（含图 1 提示词 `COMPOSER_EMPTY_HINT = "输入任务，或 / 调用命令"` 及 `composer_hint`/`sync_composer_hint` 等 4 个函数）整块移除，`open_model_settings` 保留；`settings_copy.py` 注释同步更新。

### 第二轮修改文件逐文件增删（相对第一轮提交）

| 文件 | 增删 |
|---|---|
| `AGENTS.md` | +1 / −1 |
| `pet/assistant/cards.py` | +0 / −90 |
| `pet/assistant/chrome.py` | +1 / −1 |
| `pet/assistant/image_degrade.py` | +6 / −11 |
| `pet/assistant/image_ocr.py` | +2 / −2 |
| `pet/assistant/ocr_cloud.py` | +0 / −319 |
| `pet/assistant/pet_voice.py` | +2 / −2 |
| `pet/assistant/settings.py` | +6 / −7 |
| `pet/assistant/settings_copy.py` | +1 / −1 |
| `pet/assistant/settings_diagnostics.py` | +1 / −1 |
| `scripts/ci_shards.py` | +3 / −3 |
| `tests/harness_digest_kill_helper.py` | +1 / −1 |
| `tests/product_e2e_baseline.json` | +8 / −1907 |
| `tests/real_e2e_baseline.json` | +0 / −225 |
| `tests/test_assistant_harness_process_ownership.py` | +1 / −1 |
| `tests/test_assistant_k6b1_crash.py` | +0 / −240 |
| `tests/test_assistant_settings.py` | +1 / −1 |
| `tests/test_assistant_settings_advanced.py` | +1 / −2 |
| `tests/test_assistant_settings_rows.py` | +1 / −2 |
| `tests/test_assistant_slash_commands.py` | +1 / −2 |
| `tests/test_assistant_workspace_display.py` | +4 / −1 |
| `tests/test_ci_workflows.py` | +11 / −1 |
| `tests/test_ocr_cloud_deepseek.py` | +0 / −223 |
| `tests/test_perf_guards.py` | +1 / −2 |
| `tests/test_product_e2e_manifest.py` | +1 / −1 |
| `tests/test_real_e2e_manifest.py` | +1 / −1 |
| `tests/test_scheduler_runtime.py` | +8 / −0 |
| `tools/assistant_ui_perf.py` | +0 / −607 |

### 第二轮验证（本机真实环境，offscreen、D 盘 TEMP/TMP、PYTHONNOUSERSITE=1）

| 门 | 结果 |
|---|---|
| 全仓库 `.py` AST 语法解析 + `ruff check` 全部改动 `.py` | 0 语法错误；`All checks passed!` |
| 全量 `pytest --collect-only -q tests/` | `rc=0`，**25,618 collected in 87.66s**，0 收集错误 |
| 第二轮守卫与受影响测试（`test_reference_citations`、两套 e2e 清单、`test_scheduler_runtime`、`test_assistant_workspace_display`、`test_ci_workflows`、`test_ci_shards_env`、OCR/`image_degrade`/`image_ocr` 全部引用方测试、`test_assistant_cards_failure_state`、`pet_voice`、`k32_recovered` 等 16 个文件） | **343 passed, 3 skipped in 152.17s**（0 失败） |
| `test_pr_report_discipline.py`（本章节与报告写入后复跑） | 复跑通过 |

### 第一轮 PR 正文统计的补充说明

首轮正文里的 291 文件、净 −100,590 行为第一轮提交规模；第二轮追加净变化约 +63 / −3655（含基线 JSON 增删与 4 个追加删除文件）。完整 PR 合计以最终 diff 为准。
