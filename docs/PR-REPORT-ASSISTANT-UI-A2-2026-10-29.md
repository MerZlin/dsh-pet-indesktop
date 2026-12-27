# PR 报告：肥鱼助手 A2 —— 空态起点组与唯一输入（2026-10-29）

批次：`DS-UNIFIED-ROADMAP-2026-10-29.md` §5 的 A2。目标是让"空态"和"底部输入"是**同一个对象**、只靠弹性空间移位，并撤掉空闲时那条常驻「就绪」。

## 1. 修改文件说明

| 文件 | 增删 | 改了什么 / 为什么 |
|---|---:|---|
| `pet/assistant/panel.py` | 4841 → **5016**（净 +175） | A2 主体，逐项见下。 |
| `pet/assistant/assistant_styles.qss` | 净 +18 | 提示条注释改写（不再写"5 秒后自己消失"）+ 新增 `#assistant-notice-close` 的静息/hover/focus 三态。 |
| `tests/test_assistant_panel.py` | 净 +265 | 新增 5 条 A2 用例 + 改写 1 条既有断言 + `QRect` import。 |
| `tests/test_assistant_attachments.py` | 净 +104 | 新增 3 条（持续可见 / 用户动手才收 / 5 秒回调清不掉）。 |
| `tests/test_assistant_steering_panel.py` | 净 +30 | 新增 1 条 A2 回归守卫（忙时按发送仍是插话）。 |
| `docs/INDEX.md` | +1 | 登记 `PR-REPORT-ASSISTANT-UI-A1-2026-10-29.md`（该报告由主线在 A1 后写入但未登记，使 `test_pr_report_discipline` 在 A2 入场前就红；执行者只补索引行，没写报告文件）。 |

**`pet/assistant/cards.py` 一行未改。** 这是本批最值得记的一点：`AssistantEmptyState` / `SuggestionRow` 原样可用。原因是把栈页上限压到"欢迎块自己的 `sizeHint`"之后，块刚好装下自己，它内部原有的 `holder(stretch 1) + stretch(1)` 退化成中性——不需要动空态控件就能得到"欢迎块贴着输入区"的构图。按"只改必须改的"留白。

### `panel.py` 逐项

**1. 唯一输入对象靠弹性空间移位**
- `conversation_page` 的布局从 2 格变 4 格：`[上段弹性 _lift_top, conversation_stack, 底部输入区 bottom, 下段弹性 _lift_tail]`。**没有任何控件换父级，也没有第二份输入框**——移位只改 stretch 与栈页的高度上限。
- 新增 `_empty_content_height()`：按当前宽度量欢迎块真实需要多高（`layout.totalHeightForWidth` 与 `sizeHint` 取大者）。
- 新增 `_sync_composer_lift()`：空态 → 栈页 `setMaximumHeight(欢迎块高度)` + 上下弹性各 1（实现"欢迎块 + 输入区这一组垂直居中"）；消息态 → 上限放开、上下归零、栈页 stretch 1（输入区回底部）。**幂等**：值没变就一次布局请求都不发。
- 调用点：`_sync_empty_state()`、`_apply_axis()`（宽度变了）、`resizeEvent()`、`refresh_status()`（能力开关改了 → 建议行数变了）。
- **为什么不用重挂父级**：`UI-OPUS-PROPOSAL` §1.2 明确否决（丢焦点 + 输入法组合态）。实测也确认了代价——`id()` 与 `parent()` 在两种状态间恒定不变。

**2. 建议项只填入不发送**：`pick_suggestion` 一字未改，只被既有 `suggestion_picked → _on_suggestion` 调用。用例断言点完 `service.sent == []`。

**3. 附件错误持续可见 + 显式关闭**
- 托盘 `attachments.notice`（格式不支持 / 超限 / 盘上那份坏了）从 `_flash_attachment_notice`（5 秒）改接 `_on_attachment_rejected` → `_show_attachment_problem(..., kind=NOTICE_KIND_ATTACHMENT)`。
- 同类改判：`_send_text` 与 `_offer_steering` 里的 `validation_problems()` / `AttachmentContentError`（附件被删、被改、读不了）也从 5 秒改持续。
- 新增 `NOTICE_KIND_ATTACHMENT`：**用户移除或补齐附件就自己收起**（`attachments.changed → _on_attachments_changed` 只收这一条，不会顺手收掉草稿问题/回合问题）。
- 新增 `notice_row`（`QLabel` + 18×18 关闭键 `assistant-notice-close`，语义图标 `remove`，`accessibleName="关闭提示"`，`TabFocus`）+ `_dismiss_attachment_notice()`：显式关闭只关提示，不碰输入、不碰附件、不改回合事实。
- `_flash_attachment_notice` 现在**不许盖掉**已挂屏的问题提示（否则一句会自动消失的客套话会把失败藏 5 秒）；唯一需要"先撤再贴"的路径（重试成功"沿用原附件"）在 `_retry_with_original_attachments` 里显式 `_reset_attachment_notice()` 一次。

**4. 拖放反馈**：主反馈仍是输入区自己的 `dropActive` 描边，没搬走。`_set_drop_active` 保留原有保护——拖放期间若 `_set_state` 已写过新事实（文案不再是 `DROP_HINT`），释放时**不拿旧文案盖回去**；改为暂存 `(原文, 是否可见)` 二元组，因为状态行现在空闲时是收起的，显隐也要一起还原。

**5. 撤常驻「就绪」**：状态行初始文案 `""` + 隐藏；`_set_state()` 按"有没有事实"显隐整行（含小圆点）。有事实（正在处理… / 完成 / 失败 / 正在停止…）照旧出现。「完成」的常驻与收口**没动**——那是 A6。

**6. 输入法组合态**：`eventFilter` 新增 `QEvent.Type.InputMethod` 分支，`_ime_composing = bool(event.preeditString())`；Enter 命中发送前先看这一位，组合态直接 `return False`（交回输入法/编辑器），不发送。

### 被改写的既有断言（1 条）

`tests/test_assistant_panel.py::test_b8_the_empty_state_hugs_the_content_axis_and_starts_at_the_top`：
- 原文 `assert bottom_gap > top + 60, (bottom_gap, top)`
- 新断言 `assert abs(bottom_gap - margins.bottom()) <= 2, (bottom_gap, margins.bottom())`
- 理由：A2 把留白从"空态块内部"搬到"对话页弹性空间"。块按内容收口后，块内下方只剩自己的下边距（实测 `bottom_gap=24 == margins.bottom()=24`，`top=28`）。留白没有消失，只是不再住在空态里——留着它，输入区就永远抬不到欢迎块下面。同用例其余 7 条断言（内容轴三处共享、avatar/title 的 x、`top`、建议列读宽上限）**一字未改**。

另有两处**不改测试、改产品**（不算断言改写，记录在案）：
- `test_radii_come_from_the_pinned_scale` 的 6px 越界：改 QSS（`6px` → `__RADIUS_FIELD__px`），与 A1 处理同一条守卫的方式一致。
- `test_dropping_a_file_onto_the_input_itself_also_attaches_it` 读 `state_label.text()` 前后相等：`before` 现在是 `""`，一行未改自然仍绿。

## 2. 性能分析

环境：Python 3.13.7 / PySide6 6.11.2 / QPA `windows` / DPR 1.0 / H27T22S 2560×1440 / Microsoft YaHei UI。命令 `QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/a2-perf.py`，数据落 `a2-perf.json`。

**① 空态 ↔ 消息态切换（n=40 往返 = 每档 80 样本）**

| 档 | `_sync_empty_state()` 中位 / p95（A2 后） | 同步 A2 前 | + 一次事件循环（A2 后） | + 一次事件循环（A2 前） | 只算 `_sync_composer_lift()`（稳态 n=200） |
|---|---|---:|---|---:|---:|
| 860×580 | **0.304 / 1.504 ms** | 0.022 / 0.044 ms | **2.09 / 4.49 ms** | 0.020 / 0.105 ms | 0.0028 ms |
| 940×680 | **0.298 / 1.520 ms** | 0.019 / 0.220 ms | **2.28 / 6.11 ms** | 0.021 / 0.097 ms | 0.0027 ms |
| 1200×800 | **0.298 / 1.008 ms** | 0.016 / 0.019 ms | **2.27 / 3.89 ms** | 0.026 / 0.089 ms | 0.0028 ms |

**不粉饰**：A2 之前这一步几乎零成本，因为几何根本没变、Qt 没有东西要排；A2 之后输入区真的换位置，**必须**跑一次布局，于是多出 0.3 ms 同步成本与一次 ~2.1–2.3 ms（p95 ≤ 6.1 ms）的完整布局。触发频率：**只在用户动作上**（发出第一条消息 / 新建或切换会话 / 删掉最后一条 / 改窗口尺寸），没有任何逐帧或逐键路径——打字路径 `_sync_composer_height` 一行未改。

**② 长草稿下输入区高度重算（860×580，n=50）**

| 草稿字数 | 输入区高度 | 中位 / p95 |
|---:|---:|---|
| 0 | 52 px | 0.010 / 0.022 ms |
| 200 | 98 px | 0.045 / 0.058 ms |
| 2000 | 120 px（封顶） | 0.409 / 1.06 ms |
| 20000 | 120 px（封顶） | 0.829 / 1.12 ms |

封顶后只在框内滚动（`COMPOSER_MAX_HEIGHT=120`），既有实现，A2 未改。

**③ 窗口尺寸变化**：860↔940 往返 20 次，中位 **12.38 ms / p95 16.92 ms**（含两次 resize，即每次 ~6.2 ms）；其中 A2 新增的 `_sync_composer_lift()` 是 0.003–0.35 ms 量级，其余是既有内容轴 + 阴影收敛 + 浮层布局。

**④ 新增常驻 timer / 线程 / IO：都没有。** 空闲面板周期 timer 清点为空（`persistent_timers: []`）；无新线程、无新磁盘读写（`_empty_content_height` 只问 Qt 布局，`_sync_composer_lift` 只改两个 spacer 的 stretch 与一个 `maximumHeight`）；新增的两处 `QTimer` 相关行为都是既有单发。内存无增长（只多一个 `QWidget` 行容器 + 一个 18px 按钮）。

## 3. 实机运行记录

**验收（主线独立复跑）**

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_panel.py tests/test_assistant_attachments.py \
    tests/test_assistant_steering_panel.py tests/test_assistant_visual_tokens.py \
    tests/test_pr_report_discipline.py tests/test_architecture.py
（见本批主线复跑结果）
```

执行者侧 20 文件同一条验收命令：**1035 passed in 258.05s**（A1 收口时 1024，+11 新增）。助手家族全扫（`tests/test_assistant*.py` + `test_chat_attachments`）：**1211 passed in 314.11s**。`ruff check` 四个改动文件 → `All checks passed!`。

**入场前它是红的**：首次跑同一条命令得 `1 failed, 1025 passed`，唯一失败是 `test_report_is_registered_in_index[PR-REPORT-ASSISTANT-UI-A1-2026-10-29.md]` —— A1 报告存在但未登记 INDEX。与本批代码无关，但它挡住验收门，所以补了那一行索引（只登记，没写任何报告文件）。

**先红（产品改动之前）**

```
FF..FFFF.                                                                [100%]
FAILED tests/test_assistant_panel.py::test_the_same_composer_lifts_under_the_start_block_and_comes_back_down
  AssertionError: 860×580：空态输入区没有抬起来（86.3%）
FAILED tests/test_assistant_panel.py::test_an_idle_panel_does_not_keep_a_ready_row_sitting_there
  AssertionError: 就绪
FAILED tests/test_assistant_panel.py::test_an_input_method_preedit_never_sends_on_enter
  AssertionError: 组合态里按 Enter 只该提交候选，不许把半句话发出去
FAILED tests/test_assistant_attachments.py::test_a_rejected_attachment_stays_visible_until_the_user_acts
  AssertionError: 这类提示不许自动消失
FAILED tests/test_assistant_attachments.py::test_removing_or_fixing_the_attachment_clears_its_own_problem_notice
  AssertionError: 用户动手了，这条提示不再成立
FAILED tests/test_assistant_attachments.py::test_a_missing_attachment_reason_is_not_a_five_second_flash
6 failed, 3 passed, 195 deselected in 10.11s
```

3 条"改造前就绿"的是回归守卫，不冒充红：`test_an_attachment_alone_is_enough_to_send`、`test_an_860_window_with_a_long_draft_keeps_send_and_stop_reachable`、`test_a2_a_busy_send_still_steers_instead_of_starting_a_turn`。它们覆盖完成门里"仅附件 / 860 长草稿 / 忙时插话"三项——本来就已实现，A2 不许改坏。

**三档截图**：`.scratch/assistant-45-completion/a2-after-2026-10-29/`（36 张状态图 + 3 张 A2 补充图 + `meta.json`，真实 Windows QPA，36/36，79.8s）。主线逐张看过空态与附件错误态。

| 图 | 看什么 | 实测同一刻 |
|---|---|---|
| `ai-empty-{860,940,1200}.png` | 欢迎块 + 输入区成一组、居中、无「就绪」 | 组上下留白 **85/85、135/135、195/195 px**（对称）；输入区顶端 **69.3% / 66.1% / 63.4%**（改造前 86.3%/88.6%/90.5%）；`empty_page` 竖向滚动条 `maximum()==0`（欢迎块没被夹） |
| `ai-single-940x680.png` | 消息态版式**没变**：输入区贴底、状态行在上 | 输入区顶端 88.6%，与改造前逐像素一致 |
| `a2-860-long-draft-busy.png` | 860 + 335 字多行草稿 + 忙 | 输入区 120px（封顶）；发送键 `[765,473,36,36]`、停止键 `[723,473,36,36]`，都在窗内、都在输入区右侧、不重叠 |
| `a2-860-attachment-error.png` | 附件被拒的提示持续可见 + 显式关闭键 | `notice_persistent=true`、`notice_close_visible=true`、关闭键 `[792,413,18,18]`、文案「暂不支持 .exe 的文件格式（…）」 |

**六种情形 × 完成门**

| 完成门 | 用例 | 结果 |
|---|---|---|
| 空文本 | `test_send_button_is_disabled_while_the_input_is_empty`（既有） | 绿 |
| 仅附件 | `test_an_attachment_alone_is_enough_to_send` | 绿 |
| 长中英文 | `test_composer_grows_with_multiline_input_within_a_hard_cap`（既有）+ 860 长草稿几何断言 | 绿 |
| 输入法 | `test_an_input_method_preedit_never_sends_on_enter`（走 `QInputMethodEvent` preedit 通道） | 绿（**不是真实 IME**，见 §4） |
| 失败保留 | 3 条附件用例 + 输入原样留着 | 绿 |
| 忙时插话 | `test_a2_a_busy_send_still_steers_instead_of_starting_a_turn`（`len(service.sent)` 不变、队列 pending+1、输入清空、停止键另占一格） | 绿 |
| 同一个 composer | `test_the_same_composer_lifts_under_the_start_block_and_comes_back_down`（只 1 个 `AttachmentTextEdit`、`is`/`parent()` 恒定、三档几何位移） | 绿 |
| 无常驻「就绪」 | `test_an_idle_panel_does_not_keep_a_ready_row_sitting_there` | 绿 |

## 4. 主线裁决与未做的事

**裁决一：接受"这一组垂直居中"，不追求提案 §2.2 的"欢迎块顶端落在 42%"目标。**
实测欢迎块顶端在 17%（860）/ 23%（940）/ 27%（1200）。原因不是估算误差：860 档"欢迎块 + 输入区"这一组本身就有 328px（占页高 66%），把欢迎块压到 42% 会把输入区又推回底部，等于取消本批改动。当前实现让**这一组**垂直居中（上下留白实测相等），输入区顶端从 86% 抬到 63–69%，这是本批真正要的效果。比例由 `EMPTY_LIFT_TOP_STRETCH / EMPTY_LIFT_TAIL_STRETCH` 两个常量控制，将来要换比例改这两个数即可。

**裁决二：拖放反馈按"不搬走"理解，保持原实现。**
主反馈仍是输入区自己的 `dropActive` 描边，状态行那句「松开以添加文件」是既有代码（评审明确要求保留这段保护）。A2 的唯一影响是空闲时状态行平时收起，这一句要让那一行临时出现再收起。若改成"删掉状态行那句、只留描边"，会动 `_set_drop_active` 的行为，与评审"保留"冲突，故未做。

未做的事：
1. **真实输入法没测。** 只做到"Qt 侧的组合态信号"——产品里 IME 组合态只有一个可见入口 `QInputMethodEvent.preeditString()`；离屏平台没有 IME 会话，截图探针用真实 Windows QPA 但窗口 `WA_DontShowOnScreen`，没有输入法窗口接管。用例构造 `QInputMethodEvent` 走真实事件通道（有字 + preedit → Enter 不发送；提交后 Enter 正常发送），验证的是守卫接线，**不是**微软拼音/搜狗真实选词。需人工过一次。
2. **回合结束后的「完成」仍常驻**（截图可见）。按要求属 A6。
3. **忙时插话的几条失败提示仍是 5 秒短提示**：「这一轮已经结束了」「补充没能安全保存」「队列拒绝」。它们不是附件错误（本批规则只覆盖附件与草稿），落点归 A6。
4. **提示条关闭键 18×18**，低于"普通按钮 ≥32 逻辑像素"门槛。它是提示条上的次要动作（主路径是 chip 上的移除键），A7 的命中区专项会统一量 1.25/1.5 缩放，本轮没放大。已登记，**不宣称可访问性通过**。
5. **1.25/1.5 缩放、放大字体、混合 DPI 双屏、非 Windows 一律未测**。
6. **没跑全量 pytest**。依据 `AGENTS.md`：本批是本地呈现 + 独立控件行为，接口/持久化/生命周期/平台分派未变。替代覆盖：验收 20 文件 1035 passed + 家族 41 文件 1211 passed + ruff + `git diff --check`。
7. 空态 composer 上方那颗「位置」可点入口（提案 §2.1 图里在那里）仍未做——A1 报告 §4.7 已登记。
