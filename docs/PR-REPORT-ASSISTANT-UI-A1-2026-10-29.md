# PR 报告：肥鱼助手 A1 —— 单列外壳与辅助页（2026-10-29）

批次：`DS-UNIFIED-ROADMAP-2026-10-29.md` §5 的 A1，**R1-A 里唯一的结构性迁移**。撤掉常驻会话侧栏、历史/设置/任务记录变成主区整页、顶栏补「新对话」、内容列封顶 760。

## 1. 修改文件说明

| 文件 | 增删 | 改了什么 / 为什么 |
|---|---:|---|
| `pet/assistant/panel.py` | 4502 → **4833**（净 +331） | 结构迁移本体。**删**：`_Scrim`（遮罩+渐变淡出带 66 行）、`_right_rounded_rect`（22）、`_build_rail`（220px 侧栏 111）、`_ensure_drawer`（整树 `QGraphicsDropShadowEffect` + 自带「收起」页头）、`_show_drawer`、`_drawer_width`、`_layout_overlay`、`resizeEvent` 里 `<900` 收窄侧轨分支、`close_drawer`、恒真的 `rail_visible`、`drawer_page`，共约 −460 行。**加**（约 +790）：`page_stack` 四页 + `_build_history_page`/`_build_aux_page`/`_ensure_page_built`；导航 `current_page`/`open_history`/`open_settings`/`open_task_log`/`_show_page`/`back_to_conversation`/`_remember_page_state`/`_restore_page_state`/`_sync_aux_busy`/`rail_visible`（真查询）；内容轴 `content_axis`/`_axis_margins`/`_apply_axis`；细头重写 + `_build_more_menu` + `_sync_header_actions` + `new_session_disabled_reason` + `_elide_header_title`；视觉 timer `_visual_timers`/`_pause_visual_timers`/`_resume_visual_timers`/`_enforce_visual_pause`；`_layout_floating`。 |
| `pet/assistant/theme.py` | 338 → 340 | 删 `RAIL_WIDTH`/`RAIL_WIDTH_COMPACT`/`DRAWER_WIDTH`/`DRAWER_WIDTH_COMPACT`/`DRAWER_INSET`/`RADIUS_DRAWER` 与 `TOKENS["RADIUS_DRAWER"]`；加 `PAGE_HEAD_HEIGHT=56`、`CONTENT_COLUMN_MAX=760`、`CONTENT_AXIS_MIN=24`。**死令牌必须删**：留一个没人构造的抽屉宽度就是下一个误读源。`CONTENT_AXIS=32` 保留并改注释（它现在不是固定内边距，而是"列封顶之前的轴"）。 |
| `pet/assistant/assistant_styles.qss` | 1290 → 1339 | 删 `#assistant-rail` 表面、`#assistant-brand`、`#assistant-rail-rule`、底部导航两条、整个抽屉段（含 16px 圆角与 `__RADIUS_DRAWER__`）、遮罩相关。`#assistant-new-session` 从"整宽导航行"改成细头文字按钮，与新增 `#assistant-open-history`/`#assistant-more` 共用 hover/focus/disabled。新增 `#assistant-more-menu`、`#assistant-more-path|caption|fact`、`#assistant-page-{conversation,history,settings,task-log}`、`#assistant-page-header|title|busy|busy-text|stop|back|footer|scroll|content|body`。 |
| `pet/assistant/turn.py` | +3 | `status_summary(config, *, facts=None, include_workspace: bool = True)`。默认行为**逐字不变**（`test_assistant_workspace_display.py` 12 条一条不改即绿）；面板传 `False`，让顶栏不再重复工作区。 |
| `tests/test_assistant_panel.py` | 131 → **147** 条用例（4597 行） | 新增 16 条 A1 用例；改写 24 条既有用例（下表）。 |
| `tests/test_assistant_visual_tokens.py` | 720 行，25 条 | 改写 2 条（内容轴、卡片菜单页名）。`test_radii_come_from_the_pinned_scale` **未改**——是产品 QSS 的 6px 越界被改回令牌后自然转绿（改产品，不改测试）。 |
| `tools/assistant_ui_shot.py` | — | `panel.rail.width()` / `drawer_page()` / `panel.drawer` 已不存在 → 改 `page_stack`/`current_page()`/当前页几何；`state_history` 补 `panel.open_history()`（否则"历史"那一张抓到的还是对话页）。 |
| `tools/assistant_ui_perf.py` | — | 「抽屉开合」→「整页切换」；新增 `a1_gate_facts()`：内容列/轴、空闲周期 timer、辅助页视觉 timer（**先真跑一轮把脉冲点起来**再进页）、滚动/resize/进页往返的 `_layout_floating` 调用数、30 次往返控件普查。 |

### 主线追加的视觉微调（A1 交付后由主线直接改）

| 文件 | 改动 | 为什么 |
|---|---|---|
| `pet/assistant/panel.py` | `_build_header` 在 wordmark 与标题之间插入 1px 竖线 `QFrame#assistant-header-rule`（`setFixedSize(1, 16)`） | 实测截图里 `16px/600/INK` 的 wordmark 与 `15px/600/INK` 的会话名连读成一句（"肥鱼助手 整理这周的截图到图片/截图"）。断成「头像 ｜ 肥鱼助手 ｜ 会话名」两个信息层后，哪段是身份、哪段是当前位置一眼可分。 |
| `pet/assistant/assistant_styles.qss` | `#assistant-title` 字重 600 → **500**；新增 `#assistant-header-rule` | 同上：品牌保持强，会话名降一档。改后 `test_assistant_panel` + `test_assistant_visual_tokens` **172 passed**，没有断言被破坏。 |

### 被改写的既有断言（30 条，原文 → 新断言 → 理由）

| # | 用例 | 原文 | 新断言 | 理由 |
|---|---|---|---|---|
| 1 | `test_header_shows_the_workspace_…` → `test_the_header_hands_the_workspace_to_more_and_keeps_the_model_in_the_tooltip` | `"工作区" in status_text() and "只读" in status_text()` | `"工作区" not in status_text()`；`"工具已关闭" in status_text()`；`"只读" in workspace_fact_text()`；模型名仍在 `status_label.toolTip()` | A1 要求工作区撤出顶栏且不重复；事实没丢，落点是「更多 › 位置」 |
| 2 | `test_header_follows_permission_changes` | `"只读" in status_text()` | `"只读" in workspace_fact_text()` | 只读档位现在属于工作区那一行 |
| 3 | `test_the_trust_badge_opens_the_settings_drawer` | `drawer_page() == "settings"` | `current_page() == "settings"` | 抽屉页名 → 主区页名 |
| 4 | `test_settings_drawer_is_lazy_…` → `test_settings_page_is_lazy_and_carries_the_permission_rows` | `panel.drawer is None` | `settings_drawer is None` + `_page_built["settings"] is False` + `settings_page is not None` | 页壳构造期就建（页序稳定），**贵的那一步（28 控件）仍懒建** |
| 5 | `test_settings_drawer_scrolls_…` → `test_settings_page_scrolls_instead_of_squeezing_its_rows` | `drawer.findChild(_QScrollArea,"assistant-drawer-scroll")`；`drawer.width() >= 360` | `settings_page.findChild(...,"assistant-page-scroll")`；`可用 − 2*轴 == min(760, 可用−48)` | 滚动区从抽屉换成整页；宽度合同换成内容列 |
| 6 | `test_settings_drawer_toggles_closed_on_second_click` → `…_toggles_back_on_second_open` | `drawer_page() == ""` | `current_page() == "conversation"` | 空串语义 → 对话页 |
| 7 | `test_task_log_drawer_switches_page_and_refreshes` → `test_task_log_page_switches_and_refreshes` | `drawer_page() == "task_log"` | `current_page() == "task_log"` | 同上 |
| 8 | `test_failed_settings_save_note_survives_closing_…` → `…_leaving_and_reopening_the_page` | `drawer_page()` 两次 | `current_page()` 两次 | 同上；"保存失败提示跨往返存活"行为一字未改 |
| 9 | `test_saving_the_settings_drawer_refreshes_the_header` | `"只读" in status_text()` | `"只读" in workspace_fact_text()` | 同 #1 |
| 10 | `test_header_and_rail_keep_their_names_for_visual_contract` → `…_header_and_pages_…` | `findChild(QWidget,"assistant-rail").width() == 220`；两个侧栏按钮 objectName | `history_button=="assistant-open-history"`、`more_button=="assistant-more"`、`page_stack.count()==4`、`settings_action.text()=="设置"` | 侧栏与侧栏按钮已撤；56px 细头/无边框窗/940×680/最小 860×580/36px 发送键一条没动 |
| 11 | `test_window_drag_zones_are_the_rail_brand_and_the_header` → `test_window_drag_zone_is_the_header` | `panel.rail in zones and panel.header in zones` | `zones == [panel.header]`、`not hasattr(panel,"rail")` | 拖动区随侧栏消失 |
| 12 | `test_drawer_keeps_the_rail_and_restores_after_closing` → `test_pages_take_the_main_area_without_resizing_it` | `rail_visible()` 恒真；`settings_button.click()` 收起 | `rail_visible() is False`；`main_frame.width()` 不变；`current_page()` 开合回对话 | 整页接管：主区宽度合同保留，"侧轨不动"的对象没了 |
| 13 | `test_drawer_close_button_is_reachable_while_the_overlay_is_open` → `test_page_back_button_is_reachable_on_every_page` | `drawer_close.text()=="收起"`、`scrim.isHidden()` | 每页**恰好一个** `assistant-page-back`（文字「返回对话」） | 辅助页不许建第二个关闭控件 |
| 14 | `test_session_title_in_the_header_follows_the_conversation` | 直读 `title_label.text()` | `header_title()` 真值 + 能放下时 `title_label.text()` 逐字相等（先 `show()`） | 标题允许省略一行后，显示文本不再是真值 |
| 15 | `test_drawer_is_an_overlay_and_never_squeezes_the_main_area` → `test_a_page_never_squeezes_the_main_area_and_is_not_an_overlay` | `drawer.width()==400`、`scrim` 盖住主区、`DRAWER_INSET` | 940/860 两档 `main_frame.width()` 不变、`page.parent() is page_stack`、`not hasattr(panel,"drawer"/"scrim")` | 覆盖层语义整体作废 |
| 16 | `test_drawer_closes_on_scrim_click_and_escape` → `test_aux_pages_are_left_by_escape_and_return_button_only` | 点遮罩关 | `not hasattr(panel,"scrim")`；Esc 从设置/记录页回对话 | 遮罩随整页撤销（同时满足"不加渐变遮罩"） |
| 17 | `test_settings_actions_are_sticky_in_the_drawer_footer` → `…_page_footer` | `actions_bar.parent() is panel.drawer_footer`；`drawer_footer.isHidden()` | `footer.objectName()=="assistant-page-footer"`；`footer.parent() is settings_page` 且 `footer.isVisible() is False` | 页脚搬整页底部；隐藏语义从 `isHidden` 改 `isVisible`（父页隐藏时子件 isHidden 为假） |
| 18 | `test_fillet_and_border_scale_is_one_source_of_truth` | `RADIUS_DRAWER==16`、`QFrame#assistant-drawer {…}` | `not hasattr(theme,"RADIUS_DRAWER")`、`"QFrame#assistant-drawer {" not in sheet` | 浮层抽屉消失 → 16px 档没有使用者 |
| 19 | `test_drawer_floats_with_breathing_room_on_all_four_sides` → `test_a_page_fills_the_whole_main_area_at_both_widths` | 四边各留 10px；`frame.width() == 窗 − 24 − 2 − panel.rail.width()` | `page.geometry() == page_stack.rect()`；`frame.width() == 窗 − 24 − 2` | 整页贴边；主区不再减侧轨 |
| 20 | `test_p1_3_collapsing_the_drawer_keeps_the_persona_draft_and_flags_it` | `"未保存" in settings_button.text()` | `"未保存" in settings_action.text()` | 入口从侧栏按钮 → 「更多」菜单项（草稿归属与时机不变） |
| 21 | `test_p1_3_switching_to_the_task_log_and_back_keeps_the_draft` | `close_drawer()` | `back_to_conversation()` | 收起 → 回对话 |
| 22 | `test_p1_3_closing_the_panel_hands_the_draft_to_the_next_panel` | `second.settings_button.text()` | `second.settings_action.text()` | 同 #20 |
| 23 | `test_p1_3_saving_clears_the_rail_flag` → `…_clears_the_unsaved_flag` | `settings_button.text()=="设置"` | `settings_action.text()=="设置"` | 名字里的 rail 已不存在 |
| 24 | `test_rail_actions_keep_the_title_elided_at_860` → `test_history_row_actions_and_title_elision_at_860` | 860 档行宽 ≤200 时标题必被省略 | 进历史页后行宽 >300（=内容列）；另喂一个 180px 窄 rect 验省略号与不溢出 | 原断言只是 200px 侧轨的副作用；省略契约本身没变 |
| 25 | `test_hover_buttons_only_show_on_the_hovered_or_selected_row` | `QTest.mouseMove(viewport, …)` | 先 `open_history()`，再 `_hover_list_row()`（把 MouseMove 直接投给视口） | 列表只在历史页排过版；离屏平台全局光标被整文件顺序污染（单跑必过、全跑必红） |
| 26 | `test_row_delete_button_deletes_that_row_without_changing_the_selected_one` | 同 #25 | 同 #25（+`open_history()`） | 同 #25 |
| 27 | `test_b8_the_empty_state_hugs_the_content_axis_and_starts_at_the_top` | `(left,right) == (32,32)` | `== (content_axis(), content_axis())`，且与正文、输入区同一条轴 | 轴不再固定 32（940 档是 77） |
| 28 | `test_b2_the_header_shows_the_executor_root_and_the_restart_note` | 三条 `in status_text()` | 同三条 `in workspace_fact_text()`；`"工作区" not in status_text()` | 三根与"重启后生效"搬到「更多 › 位置」，判定与文案逐字不变 |
| 29 | visual: `test_content_axis_is_32_on_both_sides…` → `test_the_content_axis_is_the_same_edge_for_title_body_and_input` | 三处都是 32 | 三处都是 `content_axis()`（940=77）且 `>= CONTENT_AXIS_MIN` | 同上；并把"细头标题同一条轴"纳入 |
| 30 | visual: `test_b4_the_card_menu_only_lists_entries_with_a_real_backend` | `drawer_page() == "task_log"` | `current_page() == "task_log"` | 页名迁移 |

**受影响清单的生成方式**（不手挑）：`rg -l` 对 20 个改动/删除符号扫 `tests/` + `tools/`，再与 `rg -l 'pet\.assistant|asst_panel|AssistantPanel'` 求交 → 只有 `test_assistant_panel.py`、`tools/assistant_ui_shot.py`、`tools/assistant_ui_perf.py` 三个文件真读本批符号（其余命中是 ChatWindow / OverlayShell 的同名概念）。另用更严口径复核：让"产品已改、测试未改"的状态跑一遍，得 31 条红，即完整受影响用例集。

## 2. 性能分析

环境 Windows / CPython 3.13 / PySide6 6.11.2 / `QT_QPA_PLATFORM=windows`，预热后取中位。

### ① 删掉整树 effect 的消融实测

同一份 `AssistantSettingsDrawer`，唯一差别是 host 上有没有那枚 `QGraphicsDropShadowEffect(blur=24, rgba(20,40,90,31))`（参数照抄被删的那一枚），40 次重复：

```
effect=False 子控件 repaint 中位=0.31 ms p95=0.99 ms | host.grab 中位=7.26 ms p95=12.01 ms
effect=True  子控件 repaint 中位=16.05 ms p95=27.85 ms | host.grab 中位=16.57 ms p95=27.40 ms
子树内一次 repaint 的倍数：51.7× (+15.74 ms)
```

即那枚 effect 还在时，子树里任意控件重绘一次要 **16.05 ms**（无 effect 时 0.31 ms）。A1 是**直接删掉**，不是换更大的 blur。机器可验的旁证：`test_a1_aux_pages_build_no_second_close_control_and_no_drop_shadow` 断言 `panel.findChildren(QGraphicsDropShadowEffect) == []` 且四张页面/主区 `graphicsEffect() is None`。

（窗口外壳那枚阴影不是这条：它在 `_shell_shadow_pixmap()` 里离屏渲染一次就丢弃，改造前就是这样，docstring 记录了理由——挂树会让输入框光标闪一下就把整棵子树重渲染，实测 0.26 → 7.2 ms。）

### ② 普通对话回到布局管理器（不许每帧手摆几何）

`_layout_floating` 临时换成计数器，同一块面板滚 7–10 步真实 `QWheelEvent`：

| 尺寸 | 滚动期间浮层重摆 | resize 重摆 | 进页+返回一轮重摆 |
|---|---:|---:|---:|
| 860×580 | **0** | 1 | 2 |
| 940×680 | **0** | 1 | 2 |
| 1200×800 | **0** | 1 | 2 |

pytest 同款：`test_a1_the_conversation_goes_back_to_the_layout_manager`。

### ③ 静止空闲周期 timer = 0

`findChildren(QTimer)` 里 `isActive() and not isSingleShot()` 的个数：三档全是 **0**（单发的 120ms 阴影收敛表不算）。

### ④ 辅助页隐藏时视觉 timer = 0

先在对话页真跑一轮（发一条 + 两条工具播报）把脉冲/转圈点起来，再进页：

| 尺寸 | 对话页 | 进辅助页后 | 后台又来一条播报 | 返回后 |
|---|---:|---:|---:|---:|
| 860 / 940 / 1200 | 2 | **0** | **0** | 2 |

（2 = `_spin_timer` 90ms + `StepBar._pulse_timer` 600ms。业务刷新不在此列：思考 80ms 合并、执行卡 100ms 节流照跑。）

### ⑤ 30 次进页返回后控件数回到平台值

`findChildren(QWidget)` 按类名普查，预热一轮取基线，再跑 30 × (设置→记录→历史→返回)：三档 **636 → 636**，逐类差异 `{}`。

### ⑥ 内容列实测（目标 `min(760, 可用−48)`）

| 窗口 | 可用 | 轴 左/右 | 内容列 | 目标 |
|---|---:|---|---:|---:|
| 860×580 | 834 | 37/37 | **760** | 760 |
| 940×680 | 914 | 77/77 | **760** | 760 |
| 1200×800 | 1174 | 207/207 | **760** | 760 |
| 700×580（窄端分支） | 674 | 24/24 | **626 = 可用−48** | 626 |

改造前对照：860 档对话列 **562**（侧栏吃掉 200）、940 档 **622**、1200 档 **882 且无上限**。R0 就测出 760 目标从未生效，本批才真正落地。

### ⑦ 其它时间成本（同机、同 QPA、预热后中位）

| 路径 | 860 | 940 | 1200 |
|---|---:|---:|---:|
| 面板首次构建（含首帧） | 73.6 ms | 72.4 ms | 68.9 ms |
| 设置页首开（28 控件懒建） | 74.5 | 89.2 | 86–168（波动大，按区间报） |
| 设置页热开 | 2.0 | 11.9 | 7.4–38（同上） |
| 返回对话 | 3.0 | 3.0 | 1.6 |
| 任务记录首开 / 热开 | 59.8 / 5.0 | 39.2 / 5.7 | 28.5 / 3.9 |
| 长文滚动投递中位 / p95 | 6.0 / 14.9 | 9.2 / 18.7 | 8.5 / 15.4 |

**新增 timer / 线程 / 磁盘 / 网络：0。** 页切换是事件驱动（`_show_page`/`back_to_conversation`/`resizeEvent` 各一次）；辅助页显示时**少了** 2 个视觉 timer。`_sync_workspace_row` 复用 `refresh_status` 已算过的那一份 `workspace_facts`。曾给「更多」挂过 `aboutToShow → 重算三个根`，实测 **14.19 ms 中位 / 23.82 p95（n=60）**，为一条几乎不变的路径让菜单卡一下不值得，已撤；新鲜度靠既有 `live_panels.refresh_all() → refresh_status()`。

## 3. 实机运行记录

**验收（主线独立复跑 10 文件，非执行者自述）**

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_panel.py tests/test_assistant_visual_tokens.py \
    tests/test_assistant_settings.py tests/test_assistant_task_log_duration.py \
    tests/test_assistant_attachment_ref.py tests/test_assistant_draft_store.py \
    tests/test_assistant_terminal_codes.py tests/test_assistant_delivery_notify.py \
    tests/test_architecture.py tests/test_pr_report_discipline.py
789 passed in 137.29s (0:02:17)
```

执行者侧 20 文件同一条命令：**1024 passed in 281.12s**（基线 1008，+16 即本批新增 A1 用例）。微调后重跑 `test_assistant_panel` + `test_assistant_visual_tokens`：**172 passed**。

**先红（16 条 A1 用例在产品改动之前）**

```
FAILED tests/test_assistant_panel.py::test_a1_the_body_has_no_standing_rail_and_the_header_carries_the_three_entries
FAILED …::test_a1_history_settings_and_task_log_are_whole_pages_of_the_main_area
FAILED …::test_a1_aux_pages_build_no_second_close_control_and_no_drop_shadow
FAILED …::test_a1_hidden_pages_are_never_disabled_and_cannot_take_focus
FAILED …::test_a1_entering_a_page_keeps_scroll_text_and_cursor_and_returns_them
FAILED …::test_a1_the_settings_draft_still_belongs_to_the_settings_owner
FAILED …::test_a1_busy_can_open_a_page_and_stop_stays_reachable
FAILED …::test_a1_open_settings_and_open_task_log_have_no_disabled_semantics
FAILED …::test_a1_rail_visible_is_a_real_query_of_the_current_page
FAILED …::test_a1_the_header_drops_the_workspace_and_more_carries_a_copyable_path
FAILED …::test_a1_a_long_title_elides_and_never_squeezes_the_close_button
FAILED …::test_a1_new_session_is_a_plain_text_button_and_explains_why_it_is_off
FAILED …::test_a1_thirty_page_round_trips_do_not_grow_the_widget_count
FAILED …::test_a1_the_content_column_is_min_of_760_and_available_minus_48
FAILED …::test_a1_the_conversation_goes_back_to_the_layout_manager
FAILED …::test_a1_no_visual_timer_keeps_running_while_a_page_is_shown
16 failed, 131 deselected in 17.36s
```

第一条原文（结构迁移的第一颗钉子）：

```
>           assert not hasattr(panel, "rail"), "常驻侧栏已经撤掉"
E           AssertionError: 常驻侧栏已经撤掉
E           assert not True
```

**三档真实截图**（`QT_QPA_PLATFORM=windows`，36/36，`meta.json` 记录环境与逐张几何）

- 改造前基线：`.scratch/assistant-45-completion/r1a-before-2026-10-29/`
- A1 后：`.scratch/assistant-45-completion/r1a-after-2026-10-29/`
- 主线微调后：`.scratch/assistant-45-completion/r1a-tuned-2026-10-29/`

主线逐张看过：空态、单轮、历史、设置、1200 档长文。确认侧栏消失、内容列居中、历史/设置整页接管、页脚到位；发现并修掉了"品牌与会话名连读成一句"的问题（见 §1 微调表）。

**真实 QPA 交互冒烟**（`WA_DontShowOnScreen`）

```
当前页=conversation 首页轴=77 内容列=760
顶栏状态行=''（工作区不在其中）
更多菜单项=['设置', '任务记录', '工作区 工作区']
位置行文本='C:\Users\...\工作区' 只读=True 全选后选中文本==路径: True
进页后 current_page=settings 视觉timer=[]
Esc 后 current_page=conversation 输入='这段字不能丢'
忙时页=settings 那一行='仍在运行 · 返回对话' 停止键可用=True 新对话可用=False 原因='这一轮还在运行：先按「停止」或等它结束，才能新建对话'
点了页上的停止 → service.stopped_calls=1
```

## 4. 本批未做的事（如实登记）

1. **气泡宽度上限 500 / 600** —— 属 A3（`AssistantBubble.width_cap` / `alignment`）。A1 只把**列**做到 760，每格气泡仍被旧上限夹住（探针实测面宽 474 / 588 / 238 / 600）。
2. **正文净宽扣 40px（28 头像 + 12 间隙）**：扣减已存在（`apply_available_width` 的 `reserve`），但行间距今天是 10（合计 38 而非 40）。`cards.py` 是 A3 范围。
3. 空态弹性位移（A2）、设置三区与轮数去 12（A5）、记录菜单键盘可达（A5）、状态落点（A6）、减少动画（A7）——全部未动。
4. `pet/assistant/task_log.py:406` 的 objectName 仍叫 `assistant-drawer-summary`（现在是任务记录页副标题，名字里的 drawer 已是历史）。改名要连 QSS 一起动，属 A5。
5. 顶栏标题的 **28 字上限**（`TITLE_CHARS`）没动：超长标题先截到 28 字再省略。要不要放宽是文案/信息架构决定。
6. **只测了 DPR 1.0 三档**：1.25/1.5 缩放、放大字体、混合 DPI 双屏、非 Windows 一律未测，**不宣称可访问性通过**。
7. 「位置」只进了「更多」菜单，没做 composer 上方那颗可点位置入口（§2.1 图里在那里，属 A2/A6 的落点重排）。
8. 历史页交互维持原样（搜索、分组、改名、删除、行内菜单），未加新规则。
9. 执行者侧**全量套件没跑完**（串行 58 分钟被超时截断，`-n 4` 跑了 20+ 分钟仍未结束后主动停）。替代覆盖：验收 20 文件 1024 passed + 助手家族另 12 文件 219 passed + `test_architecture`。全量留到 R1 收尾统一跑。
10. 执行者记录了一次**自己造成的假红**：验收套件与全量套件同时跑时 `test_fix_completed_queued_then_stop_still_keeps_the_supplement`（真实线程 + 排队信号）变红，单跑 1 passed、机器安静后整套 1024 passed。属 CPU 竞争下的时序 flake，与本批改动无关。
