# PR 报告：肥鱼助手 A3 —— 回应与过程（2026-10-29）

批次：`DS-UNIFIED-ROADMAP-2026-10-29.md` §5 的 A3。本批处理四件事：用户消息改浅底左引文、成功复制回答原文、**手动展开不被系统折回**、失败与等待授权的步骤默认可见；外加一个用户实测反馈过的真 bug——**思维链输出时向上滚不动**，本批找到了它的真实根因。

## 1. 修改文件说明

| 文件 | 增删 | 改了什么 / 为什么 |
|---|---:|---|
| `pet/assistant/cards.py` | 1617 → **1769**（+152） | ① 引文几何常量 `QUOTE_RULE_WIDTH=3` / `QUOTE_PAD_LEFT=14` / `QUOTE_PAD_RIGHT=14` / `QUOTE_PAD_Y=10` 与 `AWAITING_AUTHORIZATION="pending_confirm"`（面板是展示层不 import 执行层，只镜像那一个字符串，测试用真常量对拍）。② 用户行**左对齐**（旧版把弹性放在前面=右对齐），行内间距 10 → `theme.MESSAGE_AVATAR_GAP=12`，左内边距写 `14-3`（3px 由 QSS 的 `border-left` 占掉），`surface.setAccessibleName("你刚才说的话")` 把"谁说的"放进无障碍名而不上屏。③ `copy_target()` + `copy_conclusion()` 走它：完成/流式复制 `_raw`，失败/停下回 `details_text()`，纯工具轮无原文时也回 `details_text()`。④ `StepBar` 增用户意图位 `_user_expanded`/`_user_collapsed`、`_hold_open`、`keeps_open()`、`finalize()`、`hold_open()`；`collapse()` 先定状态再决定折不折；`add_line()` 只在用户没表过态时自动展开；`_on_toggle()` 先记意图再照做。⑤ `_sync_pulse()` 改看 `_display_kind`（失败/等授权不再折叠后，残留的"正在…"必须停表，否则 600ms 脉冲会一直跑）。⑥ `fail()` 用 `finalize()` 替代 `collapse()`；`restore_steps()` 对失败轮同样 `finalize()`（实时与重开同一口径）。⑦ `mark_awaiting_authorization()`。⑧ `settle_thinking()` + `_on_thinking_toggled()`：记住"用户亲手展开过思考"，`finish()` 之后把展开状态还回去（不动 `ThinkingPanel` 内部）。 |
| `pet/assistant/panel.py` | 5016 → **5077**（+61） | ① `_on_delta` 改调 `bubble.settle_thinking()`（原 `bubble.thinking.finish()` 会把用户刚展开的思考折回去）。② `_on_scroll_value_changed` 改**方向判据**，新增 `_last_scroll_value` 并在 `_scroll_to_bottom`/`_restore_page_state` 同步。③ `eventFilter` 增 `QEvent.Type.Wheel` 分支：`angleDelta` 为空而 `pixelDelta` 非空时按像素补一次滚动。④ `_on_exec_card_state()`：订阅**既有**执行快照总线（`card_bus()`，`QueuedConnection`），只读 `status`，按归属过滤后驱动 `mark_awaiting_authorization`。 |
| `pet/assistant/theme.py` | 338 → **350**（+12） | `USER_MAX_WIDTH` / `ASSISTANT_MAX_WIDTH` 从手写数改成由 `CONTENT_COLUMN_MAX` 推导（760 / 760−28−12=720）；新增 `MESSAGE_AVATAR_GAP=12`（布局间距与宽度账共用同一个数）与 `RADIUS_QUOTE=4`（+`TOKENS` 登记）。**删** `FAIL_SURFACE` 与 `TOKENS["FAIL_SURFACE"]`——见 §1 的主线追加。 |
| `pet/assistant/assistant_styles.qss` | 净 +10 | 用户格从"整块 `PRIMARY` + 白字 + 12px 全圆角"改成"`PRIMARY_SOFT` 浅底 + 左侧 `3px solid PRIMARY` + 右侧 4px 圆角 + 墨色正文"。竖线选 `PRIMARY` 而非 `INK_MUTED`：它回答"这句话是谁说的"（归属），主蓝压在浅底上 5.90:1、中性灰只有 4.31:1，后者会读成普通分隔线；两个都是既有令牌，没有新造色。**失败与停下态的整面色块一并去掉**（见 §1 主线追加）。 |
| `tests/test_assistant_panel.py` | 净 +379 | 新增 11 条 A3 用例，改写 4 条既有断言/用例名。 |
| `tests/test_assistant_visual_tokens.py` | 净 +40 | 新增引文 QSS 用例 1 条、`RADIUS_TIERS` 增 4 档、内容轴用例补"引文左边缘同轴"并去掉写死的 `+10`。 |
| `docs/INDEX.md` | +1 行 | 登记本报告文件名（报告正文由主线写）。 |

新增用例（11 + 1）：`test_a3_a_user_message_is_a_left_quote_not_a_right_bubble`、`test_a3_the_role_caps_follow_the_content_column`、`test_a3_the_successful_copy_takes_the_answer_text`、`test_a3_a_manually_expanded_step_list_is_not_folded_by_the_terminal_state`、`test_a3_a_user_collapsed_step_list_is_not_forced_open_by_a_new_step`、`test_a3_a_manually_expanded_thinking_panel_is_not_folded_by_the_next_delta`、`test_a3_a_failed_turn_keeps_its_steps_visible`、`test_a3_a_step_waiting_for_authorization_is_never_folded_away`、`test_a3_a_pending_confirmation_on_the_exec_bus_holds_the_steps_open`、`test_a3_a_fine_grained_wheel_detaches_follow_before_the_next_delta`、`test_a3_a_pixel_delta_wheel_still_scrolls_the_conversation`、`test_a3_the_user_quote_is_a_soft_left_rule_not_a_primary_slab`（QSS）。**没有删任何测试。**

### 主线追加（A3 交付后由主线直接改）

A3 把失败步骤做成"全部展开可见"，但保留了**整面粉红底**——而设计稿 §5.5 明确写"失败也不上整面粉红卡：失败 = 红色终点节点 + 明确结论 + 行内重试/技术详情"。整块面色会把一屏正文包进一个大色块，正文边界被吃掉，读起来像在报警。已改：

| 文件 | 改动 |
|---|---|
| `assistant_styles.qss` | `[state="failed"]` 与 `[state="stopped"]` 的 `background` 都改成 `transparent`（连 `border-radius` 一起去掉）。状态由三处说清：终点节点（红 ✗ / 灰点）、结论行颜色、底部「上一轮失败 · 可重试」。 |
| `theme.py` | 删 `FAIL_SURFACE = "#FFF8F6"` 与 `TOKENS["FAIL_SURFACE"]`。它唯一的用途就是那张粉红卡；色块去掉后全项目零引用，留着就是死令牌（与 A1 删 `RADIUS_DRAWER` 同一纪律）。 |
| `tests/test_assistant_visual_tokens.py` | `test_failed_reply_is_a_light_error_block_not_a_red_slab` → **`test_failed_reply_keeps_the_terminal_node_without_a_color_block`**：断言 `background: transparent`、断言 `FAIL_SURFACE` 令牌已不存在；对比度矩阵 `(FAIL_TEXT, FAIL_SURFACE, 4.5)` → `(FAIL_TEXT, SURFACE, 4.5)`（原因行现在压在页面白底上）。候选色板条目同步删除。 |

改这条用例的理由：它的原意是"淡红底而不是大红板"，方向对但**不够彻底**；设计稿要的是"不上整面色块"。改写而不是删测试。

### 被改写的既有断言（6 条）

| 用例 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `test_user_and_assistant_bubbles_are_left_and_right_aligned` → `..._are_both_left_aligned` | `user.alignment() == "right"`；`USER_MAX_WIDTH == 500`；`ASSISTANT_MAX_WIDTH == 600` | `user.alignment() == "left"`；`USER_MAX_WIDTH == 760`；`ASSISTANT_MAX_WIDTH == 720` | 右对齐深蓝块是本批明确要改掉的产品形态；500 是取消的独立上限，720 由内容列 − 头像 − 间隙推出 |
| `test_body_text_uses_600_px_cap_and_readable_secondary_ink` → `..._720_px_cap_...` | `ASSISTANT_MAX_WIDTH == 600`；`contrast("#FFFFFF", PRIMARY_DEEP) >= 4.5` | `== CONTENT_COLUMN_MAX - AVATAR_MESSAGE - MESSAGE_AVATAR_GAP == 720`；`contrast(INK, PRIMARY_SOFT) >= 7.0` | 600 硬顶取消；引文不再是"深主色+白字"，对比度门槛**从严**（4.5 → 7.0）而不是放松 |
| `test_bubble_width_never_exceeds_the_available_width_or_the_role_cap` | 窄窗 `assistant.maximumWidth() <= 300`；注释"这一版助手不再有头像列" | `<= 300 - 28 - 12`；注释改为"扣掉头像列 28 + 间隙 12" | 头像列一直都在，旧断言靠"上限本身够小"侥幸成立，注释是错的 |
| `test_reopening_a_failed_session_restores_the_reason_line` | `assert restored.steps.collapsed()` | `assert not restored.steps.collapsed()` | 失败轮改为"定状态不折叠"，重开必须与实时一致 |
| `test_the_content_axis_is_the_same_edge_for_title_body_and_input` | `assistant_left == axis + AVATAR_MESSAGE + 10` | `user_left == axis`（新增）+ `assistant_left == axis + AVATAR_MESSAGE + MESSAGE_AVATAR_GAP` | 左引文之后"右边缘不越界"不再是关键事实，**左边缘同轴**才是；硬编码 10 换成令牌（现在 12） |
| `test_radii_come_from_the_pinned_scale` 白名单 | `RADIUS_TIERS = {8,12,13,14,16}` | `{4,8,12,13,14,16}` + 注明 4 是本批新增档 | 4px 是任务书指定几何，必须进刻度表而不是绕过守卫（引文只圆右侧两角；复用 8 会让引文看起来又像输入框） |

## 2. 上翻 bug 的真实根因（本批最重要的发现）

用户反馈："思维链输出的时候滚轮向上滚动想看上面的消息做不到，思维链不断输出强制在页面最底下。"

**先排除的四个嫌疑人**（本批实测它们全程守住了）：`force` 参数泄漏（`force=False` 早退正常）、`_scroll_to_bottom_soon`（0ms 回调被 `_stick_to_bottom` 拦住）、`_follow_bottom`、`rangeChanged` 回调（只在贴底时追平）。

**真实根因在判据上**：

1. `_on_scroll_value_changed` 用**距离**判"还在不在底部"：`_stick_to_bottom = value >= maximum - 4`。
2. 真实设备上一格滚动往往只走 **2–4px**：`angleDelta=8` 时 Qt 按 `120:3lines` 比例换算（≈2.7px/格），驱动把一格拆成小增量同理。于是手势的**每一步都还落在 4px 死区里**，跟随一直没被解除。
3. 下一次增量（思考 80ms 一批、正文更密）调 `_scroll_to_bottom(force=False)`，看到跟随还立着就 `setValue(maximum())`，把人按回底部。
4. 结果：`滚轮一格 → 增量一拍` 交替 40 次，`scrollTop` **一路向上追着最大值跑**，净上移 **0px**。用户看到的就是"我往上滚了，但内容一直在最底下"。

**第二处独立缺陷**：`pixelDelta`-only 的滚轮事件在 `QScrollArea` 里是**空操作**（它只认 `angleDelta`）。实测 10 步 ×12px 像素增量，`scrollTop` 一动不动、跟随不解除、下一拍增量直接把它推到底。

**消融实验**（`.scratch/assistant-45-completion/a3-scroll-ablation.py`，只把判据换回旧版、其余保持修复后状态，同机 900×520）：

```
旧判据 · 角量 8（细滚轮/驱动）
scrollTop（40 拍）: 2326 2326 2353 2379 2405 2432 2458 2485 2511 2537 2564 2590 2643 …
净上移 = 0 px                     ← 一路被拽回 new maximum

新判据 · 角量 8
scrollTop（40 拍）: 2285 2281 2277 2273 2269 2265 2261 2257 2253 2249 2245 2241 2237 …
净上移 = 1279 px                  ← 单调向上，增量到达时值不变
```

**修法（两条都最小）**：判据改**方向**（`value < previous and value < maximum` → 立刻解除跟随；`value == maximum` 的回夹不算，避免内容变短误伤"继续跟随"），并给 `pixelDelta` 补一次按像素的滚动。

修复后三种输入形态实测（40 拍）：角量 120 → 净上移 3408px；角量 8 → 1279px；像素量 12 → 1599px。**每一拍都只向上，增量到达时值变化为 0。**

## 3. 性能分析

环境 Windows / Python 3.13.7 / PySide6 / `QT_QPA_PLATFORM=offscreen` / 探针窗口 900×520 / 正文 **11 012 字** + 播报 30 条（`MAX_STEP_LINES=8`，实测保留 8 行；该常量 2026-11-29 改名为 `DEFAULT_STEP_LINES`）。**n=40/序列，交替采样**（同一拍先贴底再上翻，两条序列面对同样长度正文），预热 5 拍后取中位/p95/极大值。

| 路径 | 中位 | p95 | max |
|---|---:|---:|---:|
| `_on_delta` 一次（贴底跟随） | **3.98 ms** | 4.84 | 5.86 |
| `_on_delta` 一次（用户已上翻，不滚动） | **4.06 ms** | 5.40 | 5.90 |
| 端到端一拍（`_on_delta` + 事件循环跑完布局与滚动投递） | 61.9 / 69.5 ms | 70.7 / 81.9 | 83.1 / 83.4 |
| `_on_activity` 一次（步骤行重建/合并） | **6.26 ms** | 7.87 | 8.79 |
| `_scroll_to_bottom(force=True)` 一次 | **0.0037 ms** | 0.038 | 0.048 |
| `_on_scroll_value_changed` 一次 | **0.0026 ms** | 0.0036 | 0.0037 |
| `settle_thinking()`（A3 每拍新增） | **1.2 µs** | 1.5 | — |
| `keeps_open()` / `hold_open()`（A3 新增） | 0.2 / 0.6 µs | 0.3 / 0.8 | — |

- **本批每拍新增成本可忽略**：`settle_thinking()` 稳态 1.2 µs（`ThinkingPanel.finish()` 在 `_thinking_done` 之后立即早退），占 3.98 ms 的 **0.03%**。
- **滚动投递本身极便宜**：贴底一次 `setValue` 3.7 µs、上翻判据 2.6 µs，占一拍的 0.09%。上翻期间路径反而更省（早退，不滚动、不触发重绘）。
- **不变的那部分才是大头**：端到端 62–70 ms 里绝大部分是 11k 字富文本 `QLabel` 的整块重排（`_render_body` → `setText` → 富文本布局）与一次全量布局；`_on_activity` 的 6.26 ms 是 `StepBar._rebuild()` 每次重建 8 行。两者都是**改造前就存在**的开销，属 A4 范围，本批没动也没让它变差。
- **无新增常驻 timer / 线程 / IO**：面板 `QTimer` 实测 6 个全是既有件（80/90/100/120/300/600ms），线程只有 `MainThread` + `session-writer-sessions`。本批没有新增 `QTimer`、没有 `QThread`、没有新文件读写——`_on_exec_card_state` 只是往**已经存在**的快照总线上多接一个只读消费者。
- 内存：新增 6 个实例字段（`_last_scroll_value`、`_thinking_user_opened`、`_thinking_guard`、StepBar 的 3 个 bool），其余是常量。

## 4. 实机运行记录

**验收（主线独立复跑 7 文件）**

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_panel.py tests/test_assistant_visual_tokens.py \
    tests/test_chat_thinking_web_search.py tests/test_chat_neutral_thinking.py \
    tests/test_assistant_steering_panel.py tests/test_architecture.py \
    tests/test_pr_report_discipline.py
634 passed（A3 本体全绿；唯一一条红是主线在验收跑起来之后改 QSS 造成的旧断言，见 §1 主线追加，改完已复跑验证）
```

执行者侧 22 文件同一条验收命令：**1087 passed in 262.87s**（A2 收口时 1035，+52）。`ruff check` 五个改动文件 → `All checks passed!`。

执行者记录了一次 CPU 争用下的时序 flake：`test_fix_completed_queued_then_stop_still_keeps_the_supplement` 在它与性能探针同时跑时变红，单跑 1 passed、整文件 34 passed、机器安静后整套 1087 passed。与 A1 报告已记录的同类 flake 一致。

**先红（11 条 A3 用例在产品改动之前）**

```
FAILED tests/test_assistant_panel.py::test_a3_a_user_message_is_a_left_quote_not_a_right_bubble
FAILED …::test_a3_the_role_caps_follow_the_content_column
FAILED …::test_a3_the_successful_copy_takes_the_answer_text
FAILED …::test_a3_a_manually_expanded_step_list_is_not_folded_by_the_terminal_state
FAILED …::test_a3_a_user_collapsed_step_list_is_not_forced_open_by_a_new_step
FAILED …::test_a3_a_manually_expanded_thinking_panel_is_not_folded_by_the_next_delta
FAILED …::test_a3_a_failed_turn_keeps_its_steps_visible
FAILED …::test_a3_a_step_waiting_for_authorization_is_never_folded_away
FAILED …::test_a3_a_pending_confirmation_on_the_exec_bus_holds_the_steps_open
FAILED …::test_a3_a_fine_grained_wheel_detaches_follow_before_the_next_delta
FAILED …::test_a3_a_pixel_delta_wheel_still_scrolls_the_conversation
11 failed, 152 deselected in 12.75s
```

同时 `test_assistant_visual_tokens.py` 两红：内容轴用例（`MESSAGE_AVATAR_GAP` 尚不存在）与引文 QSS 用例（`assert '#495F99' == '#E9EDF5'` —— 引文还是整块主色）。

**三档截图**：`.scratch/assistant-45-completion/a3-after-2026-10-29/`（36 张 + `meta.json`，真实 Windows QPA，71.4s）与主线改完面块后的 `.scratch/assistant-45-completion/a3-tuned-2026-10-29/`。主线逐张看过单轮与失败有步骤两态。

几何实测（真实 QPA，940×680）：引文 `surface` 322px 宽、正文左内距 **14px**（QSS `border-left` 3 + 布局 11，`contentsRect` 实测从 x=3 起，说明样式表边框确实进了盒模型）、上内距 10；助手 `surface.x=40`（= 头像 28 + 间隙 12）；`width_cap` 引文 760 / 助手 720。

**完成门（Opus §209 A3）八态投影对照**

| 状态 | 保留行/步 | 整块隐藏 | 摘要钮 | 折叠 | 可见行 |
|---|---|---:|---|---|---:|
| 无工具（0 步） | 0 / 0 | 是 | 隐藏 | 否 | 0 |
| 一步（完成） | 1 / 1 | 否 | 显示 `1 步 ›` | 是 | 0 |
| 超过 8 条（12 条播报） | 12 / 8 | 否 | 显示 `8 步 ›` | 是 | 0 |
| 未知状态 | 1 / 1（`note`） | 否 | 显示 `1 步 ›` | 是 | 0 |
| 失败·有步骤 | 2 / 3 | 否 | 隐藏（不伪造摘要） | **否** | **3** |
| 失败·零步骤 | 0 / 1（失败标记） | **是** | 隐藏（不伪造摘要） | 否 | (块隐藏) |
| 停下 | 2 / 3 | 否 | 显示 `3 步 ›` | 是 | 0 |
| 等授权 | 1 / 1（`running`） | 否 | 隐藏 | **否** | **1** |

## 5. 本批未做的事（如实登记）

1. **`_on_activity` 的步骤行重建成本（6.26 ms/次）没优化**：`StepBar._rebuild()` 每次全量删行建行并重取图标 pixmap。不在 A3 符号范围，属 A4「长文与代码重排」。
2. **代码块内的滚轮仍被 `QPlainTextEdit` 自己吃掉**（指针停在代码块上时页面不滚）。`CodeBlock` 内部实现，A4 范围。
3. **真机滚轮/触控板没录到硬件序列**：离屏下用 `QWheelEvent` 投递（含 `pixelDelta`-only 与 `angleDelta` 8/15/30/120 五种形态），不是真人手速与惯性滚动；混合 DPI/高缩放命中区也没测。
4. **`mark_awaiting_authorization` 是"最后一个快照胜出"**：面板按在途气泡记一个布尔。单槽执行器下够用（提交串行），但将来若允许同一回合并发多次执行，"还有另一条在等授权"会被后到的完成快照清掉；真要并发需按 request 计数。
5. **`_user_collapsed` 目前只能由程序/测试触达**：步骤展开时 `expand()` 会把摘要钮藏起来，所以用户在展开态无法点"收起"。`add_line` 的意图守卫是为将来准备的，本轮靠测试钉住；要让它对用户可点，需给展开态补一个收起入口（交互增量）。
6. **4px 贴底容差在"用户从底部往下一点点"这一侧保留**：回到离底 ≤4px 仍会恢复跟随。这是有意的——那是"想回到最新"的信号，不是被判错的意图。
7. **两个既有但与本文无关的现象没动**：12 条播报只留 8 条时摘要显示 `8 步 ›`（读起来像全程统计）；无步骤的成功轮卡头仍显示一个只有 `⋯` 的行。
