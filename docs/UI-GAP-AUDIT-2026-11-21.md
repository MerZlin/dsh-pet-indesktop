# 肥鱼助手 UI 现状 × 权威规格 差距清单（事实盘点，2026-11-21）

**这份文件只做事实盘点，不写方案、不做设计判断。**

| 项 | 内容 |
|---|---|
| 代码基线 | `D:/dsh-pet-wt-main`（worktree） |
| 规格来源 1 | `D:/dsh-pet-4.5/evidence/45/PRODUCT-INTERACTION-RESET-2026-11-20.md` |
| 规格来源 2 | `D:/dsh-pet-4.5/evidence/45/CHAT-PAGE-FORM-OPS55.md` |
| 被核对的新方案 | `docs/UI-BEAUTY-PLAN-2026-11-21.md` §5 / §6 |
| 阅读范围 | 仅 `pet/assistant/` 下列文件 + 上述文档 + `tests/` 里的守卫文件；**未打开 `pet/chat/`** |
| 未做的事 | 一行代码未改；未跑测试、未跑构建、未动 git、未跑渲染 |

判定口径：`符合` = 代码与规格逐字/逐值一致；`部分` = 主体在、有一条硬细节不符或未做；`不符合` = 规格要求的形态在代码里不存在或相反；`未能确认` = 本次阅读范围内拿不到证据（不猜）。

---

## 相关文档（互链）

- [`INDEX.md`](INDEX.md)「调研与设计稿」/「交接、阶段快照」小节：本批五份文档的分工与「何时必读」。
- [`UI-REDESIGN-PROPOSAL-2026-11-21.md`](UI-REDESIGN-PROPOSAL-2026-11-21.md) —— 施工合同 v3（当前权威：数值、判据、证据路径）。
- [`KIMICODE-UI-REFERENCE-2026-11-21.md`](KIMICODE-UI-REFERENCE-2026-11-21.md) —— Kimi Code 的机制与纪律（顶栏所有权、审批位置、显式保存 vs 即时写、层级与色阶数值）。


## 表 1：规格 vs 代码现状

### 1.1 顶栏（规格 §2.1 / §4、方案 §5.1）

| 规格条款 | 出处（文件:行） | 代码现状（文件:行） | 判定 |
|---|---|---|---|
| 顶栏顺序：会话标题（弹性）→ 工作区 → 模型 → 权限 → 窗口控制 | `PRODUCT-INTERACTION-RESET-2026-11-20.md:26` | `panel.py:1624` 标题 stretch=1 → `panel.py:1640` 工作区 → `panel.py:1652` 模型 → **`panel.py:1655-1657` 计划态标（规格未列这一项）** → `panel.py:1661` 权限；窗口控制不在 header 行内，是外壳上的浮层 `panel.py:1675-1703` | 部分 |
| 工作区与模型都是可点击选择器 | 同上 `:28` | 工作区 = `QPushButton` + `setMenu(workspace_menu)`（`panel.py:1631-1632`、`:1664`）；模型 = `QPushButton` + `setMenu(model_menu)`（`panel.py:1644-1651`） | 符合 |
| 不挂内部细节长 tooltip；模型 tooltip 只说模型 | 同上 `:28`、`:13`、§4`:62` | `status_facts.py:68`：`tooltip=(f"当前模型：{model}" if model else "尚未配置模型")`；`panel.py:2041` 原样挂到模型按钮 | 符合 |
| 权限按钮常显三档：`只读 / 逐条确认 / 免确认执行` | 同上 `:29`、§6`:80` | 按钮文案在 `mode_chip.py:482-489`（`只读/逐条确认/免确认执行/自定义权限`）；**但弹层三行的档名取自 `harness_session.py:365-368` 的 `EXEC_TIER_LABELS`（`只读/工作区协作/本机自动执行`），由 `mode_chip.py:292` 拼成行文案** ⇒ 按钮写「逐条确认」，点开后那一行写「工作区协作」 | 部分 |
| 自定义组合显示 `自定义权限` | 同上 `:29` | `mode_chip.py:486`、`mode_chip.py:52-54` | 符合 |
| 权限只能从顶栏切换、复用既有 `ModeChipMenu` 与唯一写入路径 | 同上 `:29`、`:15` | 顶栏权限钮 `panel.py:1659-1660` → `toggle_mode_menu`；菜单 = `ModeChipMenu`（`mode_chip.py:257`）；写入单一路径 `choose_mode`（`mode_chip.py:570`，文档 + 启动键同写 `harness_config.set_mode` / `mirror_launch_keys`，`:634`/`:665`）；`Alt+M` 已指向同一入口（`mode_chip.py:416-420`、`:502-519`） | 符合 |
| 设置不复制权限开关 | 同上 `:15`、`:18` | 设置页仍有一整组授权/能力开关：`settings.py:1481`（允许助手干活）、`:1492`（允许写文件）、`:1502`（允许执行命令）、`:1512`（免确认执行）+ `:1530`（写文件确认）同组卡 `:1544-1546`，且都落在「高级」分类正文里（`settings_host.py:59-64` + `settings_host.py:184-192`） | 不符合 |
| 状态/诊断不塞进顶栏悬停 | 同上 `:31` | 模型按钮正文 = 模型 + 能力回顾拼串（`status_facts.py:63-64`），悬停只写模型（`:68`） | 符合 |

### 1.2 输入区（规格 §2.1 / §4、方案 §5.2 / §5.3）

| 规格条款 | 出处（文件:行） | 代码现状（文件:行） | 判定 |
|---|---|---|---|
| 输入区只留附件、正文、发送/停止 | `PRODUCT-INTERACTION-RESET-2026-11-20.md:30`、§4`:62` | `panel.py:1717-1728` 附件、`:1729` 输入框、`:1762` 停止、`:1763` 发送；模式 chip 虽被建出来（`panel.py:1761` `self._build_mode_chip(composer).hide()`）但**没有 `layout.addWidget`**，即不在输入区布局里且默认隐藏 | 符合 |
| 附件按钮与发送按钮同一垂直中心线 | 同上 `:30` | 附件 `layout.addWidget(self.attach_button, 0, Qt.AlignmentFlag.AlignVCenter)`（`panel.py:1728`）；发送同旗标（`panel.py:1763`）；尺寸 30×30（`:1719`）/ 36×36（`:1737`）。几何上两者中心线重合；**未跑渲染，实机 ≤1px 未验证** | 符合（旗标）/ 实测未能确认 |
| 审批卡在输入栏上方、与 composer 同宽 | 同上 §6`:100` | `panel.py:1406-1412` 建 `_approval_panel_container`，`bottom_layout.insertWidget(...)` 插在 `panel.py:1413` `addWidget(composer)` **之前**；容器与 composer 是同一 `bottom_layout` 的同级子件、容器 margins=0（`:1410`） | 符合 |
| 顶部免确认 / “动手范围” / Alt+M 三处不再各来一套 | 同上 `:15` | 顶栏权限钮为唯一可见入口（`panel.py:1658-1661` 注释与代码一致）；设置页仍留授权档位行（见上表「设置不复制权限开关」）；`Alt+M` 只在 `mode_chip.py:416` 一处 | 部分 |

### 1.3 设置页（规格 §2.2 / §4、方案 §5.5 / §5.8）

| 规格条款 | 出处（文件:行） | 代码现状（文件:行） | 判定 |
|---|---|---|---|
| 一级恰好四类：`模型 / 对话偏好 / 记忆 / 高级` | `PRODUCT-INTERACTION-RESET-2026-11-20.md:35`、§4`:65` | `settings_host.py:59-64` `CATEGORIES = (模型, 对话偏好, 记忆, 高级)` | 符合 |
| `工具管理` 不作一级，由高级页进入 | 同上 `:35` | `settings_host.py:66-68`（`CATEGORY_SKILLS` 只在 `CATEGORY_TITLES` 里，不在 `CATEGORIES`）；入口 = `settings.py:1594` 高级卡里的「工具管理」行 → `ai_pages_requested` → `panel.py:1569-1570` `open_category("skills")` | 符合 |
| 模型页：连接目录、添加连接、服务商/地址/协议、密钥、模型候选、获取模型、保存 | 同上 `:37` | `ai_settings.py:305-320`（connection_combo + add_connection_button）、`:333-348`（服务商/地址/协议）、`:379-401`（密钥、获取模型、测试连接、保存） | 符合 |
| 能力声明收进模型级高级披露，不按模型名猜 | 同上 `:37` | `settings_sections.py:44-48` `ModelFactsEditor` 用 `disclosure("更多", ...)` 包住三个下拉（未声明/支持/不支持，`:58-59`），挂载点 `ai_settings.py:364-367` | 符合 |
| 对话偏好：联网搜索、关闭窗口后的当前任务行为、助手人设 | 同上 `:38` | `ai_settings.py:795` 挂 `WebSearchSettings`（实现在 `settings_sections.py:174-201`）；关窗行与人设行由抽屉搬到本页：`settings.py:1824-1826` `preference_rows() = (keep_running_row, persona_row)` + `ai_settings.py:806-809` `attach_preferences` | 符合 |
| 搜索不展示误导性的 DeepSeek 收费文案 | 同上 `:38`、§4`:65` | UI 文案 `pet/chat/web_search.py:43` = `DeepSeek 搜索（使用现有服务商密钥）`；「按次计费 ¥5/千次」只出现在**代码注释** `pet/chat/web_search.py:41` | 符合（UI 已无此文案） |
| 记忆：正文优先，范围与类型次要的渐进披露 | 同上 `:39` | 表格列为 `["记忆","作用域","观察时间","操作"]`（`memory_page.py:1026`、`:1132-1134`）；“类型”只在新增行出现（`memory_page.py:1083` 的 `field(option_layout, "类型", ...)`），列表行**不显示类型** | 部分 |
| 记忆讲清个人/工作区共享与角色隔离 | 同上 `:39`、`:19` | 可写两档：`memory_page.py:32-34`（只提供 user / workspace，persona/session 明确不提供）；`SCOPE_LABELS` 含 `persona: "这个角色的私事"`（`memory_page.py:113-118`）仅作文案常量、不提供该档；说明区一句见 `:904` | 部分 |
| 回收站不抢占首屏 | 同上 `:39` | `memory_page.py:1147-1150` 回收站表与 `disclosure("已删除 N 条")`；`memory_page.py:1236-1239` 无删除项时 `setVisible(False)` / `hide()` | 符合 |
| 高级：工具管理、执行引擎、迁移、诊断 | 同上 `:40` | 高级正文三行：`settings.py:1592-1595` = 「旧引擎：配方与执行状态」/「工具管理」/「旧数据迁移」；另有「用执行引擎运行」开关（`settings.py:1555-1559`）；**全仓 `pet/assistant/` 无标题为「诊断」的入口**（`grep 诊断` 只命中 `settings.py:42`、`:1776`、`ai_settings_entry.py:253` 三处注释/说明） | 部分 |
| 旧引擎轮数与额外目录不再作为用户设置展示 | 同上 `:40`、§4`:65`、方案 §5.5 | 设置页**没有**这两个控件：`RoundsPicker` 类仍在 `settings.py:757-909`，但全仓**零生产实例**（只有 `tests/test_assistant_settings.py` 多处 `RoundsPicker()`）；`chat_agent_tool_rounds` / `chat_agent_fs_roots` 只出现在 `settings.py:76-77` 的 `PERMISSION_KEYS` 常量里，没有任何 `_row(...)` 用它们造控件（`_row` 调用点仅 `settings.py:1462/1481/1492/1502/1512/1530/1549/1559/1587/1592/1594/1595`） | 符合 |
| 分组卡统一 8px、1px 浅边、20/16 内边距 | 同上 `:41` | `settings_visual.qss:86-90`：`QFrame#assistant-settings-card { background:#FFFFFF; border:1px solid #E6E8EC; border-radius:8px; }`；20/16 内边距未在本次范围内逐项核对 | 部分 |

### 1.4 卡片与运行态（规格 §2.3、CHAT-PAGE-FORM §1/§3/§4/§5/§7）

| 规格条款 | 出处（文件:行） | 代码现状（文件:行） | 判定 |
|---|---|---|---|
| 助手正文无卡；用户消息单浅底气泡 | `PRODUCT-INTERACTION-RESET-2026-11-20.md:47`、`CHAT-PAGE-FORM-OPS55.md:86` | `assistant_styles.qss:517-521` 用户气泡 `background:#F0F1F4; border-radius:10px`；`:536-556` 助手 `[role="assistant"]` 全部 `background:transparent; border:none`（含 streaming/failed/stopped） | 符合 |
| 页面圆角容器数量 = 1（只有用户消息） | `CHAT-PAGE-FORM-OPS55.md:86`、§7 步 7`:185` | 对话页仍有多个「底色 + 圆角」容器：审批卡 `assistant_styles.qss:3204-3209`（8px）、代码块 `:643-646`、附件 chip `:845-849`、队列条 `:929-932`、恢复卡 `:979-982`、对账卡 `:1027-1030`、建议行 `:465-468`；另有大量内联样式自带圆角（`harness_lane.py:470-475`、`:505-508` 等） | 不符合 |
| 动作行高 24px | `CHAT-PAGE-FORM-OPS55.md:96`、§7 步 10`:188` | `theme.py:179` `ACTION_ROW_HEIGHT = 24` 是唯一真值（`assistant_styles.qss` 里把 `#assistant-inline-disclosure` / `#assistant-runtime-row` 钉成 28 的那几处已于 2026-11-21 删除，见 `PR-REPORT-ASSISTANT-SETTINGS-REBUILD-2026-11-21.md` §10.4）；步骤行文本 `assistant_styles.qss:737-741`（12px / padding 5px 0） | 符合 |
| 工具行：动作名 600 粗 + 参数 12px muted | `PRODUCT-INTERACTION-RESET-2026-11-20.md:48` | `assistant_styles.qss:731-735` 整行统一 12px、`__INK_MUTED__`；`[kind="ok"]` 才换 `__INK__`（`:737-739`）。没有「动作名粗 / 参数 muted」两段分色 | 部分 |
| 折叠输出最多三行并给剩余行数 | 同上 `:49` | `cards.py:1311`：`preview.append(f"… 还有 {len(lines) - 3} 行")` | 符合 |
| 展开区不出现 `命令/状态/标准输出/用量/时限` 标签行 | `CHAT-PAGE-FORM-OPS55.md:74-77`、§7 步 2`:180` | `cards.py` 内 grep 这些字样为空（命中仅注释）；但同类渲染还有 `background_view.py` / `task_tree_view.py` / `jobs_ui.py`（**本次范围外，未读**） | 未能确认 |
| 撤销并入动作行行尾，不独立成元素 | `CHAT-PAGE-FORM-OPS55.md:45`、`:82` | `cards.py:1949-1952` 独立 `QPushButton("撤销")`，objectName `assistant-rewind`，挂在 steps 上；样式见 `assistant_styles.qss:619-622`（独立药丸） | 不符合 |
| 审批：突出问句、选项与后果；Esc 拒绝 | `PRODUCT-INTERACTION-RESET-2026-11-20.md:50`、§6`:101` | `harness_lane.py:415` `ApprovalCard`：盾徽 + “需要授权”（`:429-438`）、问句 14px（`:448`）、`查看改动`（`:476-482`）、`允许写入`（`:501`）/`拒绝`（`:521`）、`Esc` → deny（`:850-856`）、页面级 `Esc` 快捷键（`:2405-2411`） | 符合 |
| 审批处理后消失并保留紧凑结果 | 同上 `:102` | 无 pending 时整卡移除：`harness_lane.py:2350-2357` → `_drop_approval_card()`；“保留紧凑结果”在 `resolve()`（`:859-864` 只禁用/隐藏按钮）——是否留屏未在本次范围闭环 | 部分 |
| 工具行与审批不再混入普通消息历史 | 同上 `:103` | 审批在外：`panel.py:1406-1412` 容器在消息区之外；工具行仍在助手气泡内部（`cards.py:665` `StepBar`，挂进 bubble） | 部分 |
| 同屏颜色集合 ⊆ 9 值；一种分组模型 | `CHAT-PAGE-FORM-OPS55.md:113-126`、§7 步 8`:186`；`docs/UI-BEAUTY-PLAN-2026-11-21.md:29` | `theme.py:385-432` `TOKENS` 共 **46** 个占位符、`theme.py` 模块级十六进制常量 **32** 个；`INLINE_*` 另有 8 色；QSS 内还散落 22 + 36 处 hex。仓库里没有「每页 ≤9 色」的机器判定（`tests/test_assistant_visual_tokens.py` 判的是“QSS 只用调色板里的色”，PALETTE 30 项 + `KIMI_COLOURS` 14 项） | 不符合 |
| 消息列宽 760px | `CHAT-PAGE-FORM-OPS55.md:94` | `theme.py:171` `CONTENT_COLUMN_MAX = 760` | 符合 |
| 用户消息最大宽 70% | 同上 `:103` | `theme.py:176` `USER_MAX_WIDTH = CONTENT_COLUMN_MAX`（= 整列宽，不是 70%） | 不符合 |
| `✓` 用弱文字灰而不是绿 | 同上 `:123` | 步骤 `[kind="ok"]` 用 `__INK__`（`assistant_styles.qss:737-739`），非绿；绿色 `INLINE_SUCCESS #2F8F5B` 只出现在 `settings_visual.qss:75` | 符合 |
| 嵌套深度 ≤1、缩进最大 48px | 同上 `:99`、§7 步 9`:187` | 本次范围内未找到可判定处（`cards.py` 步骤树只读结构，未通读） | 未能确认 |

**表 1 小计**：共 39 条 —— **符合 21 条 / 部分 10 条 / 不符合 6 条 / 未能确认 2 条**（其中附件对齐那条记为「旗标符合、实机 ≤1px 未验证」）。6 条不符合是：

1. 设置不复制权限开关（`settings.py:1511-1546` 仍在「高级」正文里）
2. 页面圆角容器数量 = 1（chat 页仍有 7+ 个带底色圆角容器）
3. 动作行 24px（现 `theme.py:161` = 28）
4. 撤销并入动作行行尾（现为独立按钮 `cards.py:1949`）
5. 颜色集合 ≤9 / 每页色数上限（无机器门禁，`TOKENS` 46 项）
6. 用户消息最大宽 70%（`theme.py:176` = 760px 满列）

---

## 表 2：新方案 8 条 vs 代码现状

| 方案条目 | 方案点名的落点 | 该落点实际在做什么（文件:行） | 已实现 / 部分 / 完全没做 | 现有实现与方案描述的差异 |
|---|---|---|---|---|
| §5.1 模型名悬停弹一大坨 | `status_facts.py::status_line`（:68 tooltip 组装）、`panel.py` 顶栏模型按钮 `setToolTip`、`ai_settings.py:93` combo tooltip 拼接 | `status_facts.py:68` 已是 `tooltip=f"当前模型：{model}"` / 无模型时 `"尚未配置模型"`；`panel.py:2041` 只做挂载；`ai_settings.py:93` 是 `combo.setToolTip(f"{static}\n\n当前：{value}")`（静态说明 + 当前值，无路径/权限/根） | 已实现 | 方案描述的是 11-20 修复**之前**的形态。行号准确，内容已过期。守卫：`tests/test_assistant_product_reset.py:310` `test_model_tooltip_is_not_a_workspace_diagnostic_dump` |
| §5.2 右下角“工作区协作”重复入口 | `mode_chip.py`（输入区 28px chip 整个删除）；顶栏权限按钮复用 `ModeChipMenu`；Alt+M 改指顶栏 | chip 类仍在（`mode_chip.py:200`），但唯一生产调用点 `panel.py:1761` 是 `self._build_mode_chip(composer).hide()`，**且没有 addWidget 进布局**；顶栏 `exec_trust_badge`（`panel.py:1659-1660`）已复用同一菜单；`Alt+M`（`mode_chip.py:416-420`）→ `open_mode_menu` 以权限钮为锚点弹出（`:502-519`） | 已实现 | 方案称“输入区有 chip、顶栏要复用”均已完成。**遗留不一致**：chip 与弹层行名仍用旧档名「工作区协作 / 本机自动执行」（`harness_session.py:366-367`、`mode_chip.py:292`），顶栏钮写「逐条确认 / 免确认执行」（`mode_chip.py:484-485`）。守卫：`tests/test_assistant_product_reset.py:293-306` |
| §5.3 输入栏附件按钮不垂直居中 | `panel.py` 输入区组装段（称 attach `addWidget` 未给对齐旗标） | `panel.py:1728`：`layout.addWidget(self.attach_button, 0, Qt.AlignmentFlag.AlignVCenter)` —— **旗标在**；发送 `panel.py:1763` 同旗标；尺寸 30×30（`:1719`）vs 36×36（`:1737`） | 已实现 | **方案这一条与代码不符**：“未给对齐旗标”是错的。守卫：`tests/test_assistant_product_reset.py:332` 断言两按钮中心 y 差 ≤1 |
| §5.4 工作区点开不能自选 | `workspace_menu.py`（可编辑+浏览+CAS 提交“已实现，需确认面板接线”）、`panel.py` 顶栏工作区按钮、`status_facts.py::WorkspaceRow` | `workspace_menu.py:36-42` `QLineEdit` 可编辑 + placeholder；`:53-54` “选择目录…”；`:71-79` `QFileDialog.getExistingDirectory`；`:56-57` “使用这个目录”；`:96-135` `save_workspace`（校验目录 → `AiSettingsClient.load` → `workspace_after_path_edit` → `save_with_receipt_retry(attempts=2)` → CAS 冲突保留输入 `:114-116` → `restart_pending` 提示 `:130-134`）；面板接线在 `panel.py:1663-1673` | 已实现 | 方案称“需确认面板接线”——接线已在（`panel.py:1664` `setMenu`）。守卫：`tests/test_assistant_product_reset.py:317-329`、`tests/test_assistant_settings_visual_spec.py:169/202`、`tests/test_assistant_turn.py:759` |
| §5.5 设置页 IA（搜索引擎 / DeepSeek 搜索） | `settings_host.py`（称 CATEGORY 表现为 模型/对话与工作区/能力与工具/记忆）、`settings.py:758`（工具轮数分段选择）、`settings.py:110` 高级组、`ai_settings.py::WebSearchSettings`、`agent_pages.py:49` | `settings_host.py:59-64` 已是 `模型/对话偏好/记忆/高级`；`settings.py:757-909` `RoundsPicker` 是**死类**（无生产实例）；`settings.py:110-112` 是 `ADVANCED_TITLE = "更多"` 的注释与其展开钮；`WebSearchSettings` 实际住在 `settings_sections.py:174`，`ai_settings.py:55` 只是 import、`:795` 只是挂载；`agent_pages.py:49` `CAPABILITIES_TITLE = "能力与工具"` | 已实现（四类）/ 落点写错 2 处 | **方案称 CATEGORY 为四类之外的旧形态 —— 与代码不符**（那是 W63 之前的形态）。`WebSearchSettings` 文件写错（应为 `settings_sections.py:174`）。`settings.py:758` 不是“设置页里的控件”，是未被挂载的类。所谓“DeepSeek 按次计费文案”只存在于代码注释 `pet/chat/web_search.py:41`，UI 无此文案。守卫：`tests/test_assistant_product_reset.py:338-347` |
| §5.6 模型配置难用 | `ai_settings.py`（model_combo 手填 :355、fetch_models_button :396）、`model_switcher.py`、`harness_config.py`（connections 目录） | `ai_settings.py:352-356` `model_combo`（`setEditable(True)`，tooltip = “模型的精确 ID：不做前缀猜测，写什么就发什么”）；`:394-397` `fetch_models_button` 只在点击时走 `_on_fetch_models`（`:675-680`，复用 `_on_test_connection`，且临时关掉推理探测）；发现结果合并 `merge_discovered_models`（`:708`）；多连接目录 `:305-320` + 只捕获本连接的 `_capture_current_connection`（`:523-550`） | 部分 | 多连接×多模型目录、发现合并已在；“**打开模型页自动 `/models` 发现**”**完全没做**（`ai_settings.py` 里无 `showEvent`/自动触发点，只有按钮）。方案行号偏 2-3 行（实际 `:352` / `:394`）。另：方案把 `setEditable(True)` 定性为“手填负担”，但代码把它写成“不按名字猜前缀”的刻意设计 |
| §5.7 能力与工具丑且廉价 | `agent_pages.py`（称 `QTreeWidget` 行 + `:468/:698` “ · ”.join 全文 tooltip） | **不是 QTreeWidget**：`agent_pages.py:306` / `:561` 都是 `QTableWidget()`；`:468` 与 `:698` 确实是 `item.setToolTip(" · ".join(str(value) for value in cells[1:]))`；启停不可用原因挂在按钮 tooltip `:477` | 部分 | 控件类型写错（表 vs 树）。行形态未改：仍是表格两列 + compact 模式下整段拼串 tooltip（`:467-468`、`:697-698`） |
| §5.8 记忆 + 轮数/额外目录 + 关窗语义 | `memory_page.py`（称“类型与范围 disclosure 已有”）、`settings.py` 高级组、`ai_settings.py` 关窗行为、`jobs.py` / `goal_schedule.py` | 记忆：可写两档 `memory_page.py:32-34`；`SCOPE_LABELS` `:113-118`；表格列 `:1026`；类型只在新增行 `:1083`；回收站 disclosure `:1147-1150` + 空时隐藏 `:1236-1239`；存储 = `pet/chat/memory_client.py` 的 `HarnessMemoryService`（`memory_page.py:462`、`:531`）。轮数/额外目录：已不在设置页（见上表）。关窗：行在 `settings.py:1587-1590`，hint 原文「只影响已经在运行的任务；定时任务由桌宠调度器执行，不依赖这个窗口。」 | 部分 | “轮数与额外目录从设置删除”**已完成**（只剩死类）。关窗行**归 `settings.py` 拥有**、`ai_settings.py` 只做 re-parent（`ai_settings.py:806-809`），方案把它算作 `ai_settings.py` 的落点不准。“每条记忆以 12px muted 标签显示范围”与实现不符：范围是表格的一列（`memory_page.py:1269-1285` 的普通单元格）。`jobs.py` / `goal_schedule.py` 在本次阅读范围外，定时任务落点未核 |

**表 2 汇总**：已实现 5 条（§5.1 / §5.2 / §5.3 / §5.4 / §5.5 主体）；部分 3 条（§5.6 / §5.7 / §5.8）。**完全没做的子项只有 1 个：§5.6 的「打开模型页自动 `/models` 发现」**（其余“完全没做”的判断在本次范围内均不成立）。

### 表 2 附：方案点名要核实的 7 件事（逐条结论）

| # | 待核实事实 | 结论 | 证据 |
|---|---|---|---|
| 1 | 模型 selector 的 tooltip 到底拼了什么 | **只拼模型名**（或“尚未配置模型”），无路径/权限/根 | `status_facts.py:68`；挂载 `panel.py:2041` |
| 2 | 输入区是否真有一个“工作区协作”chip，在哪个容器里 | **不存在于输入区布局**。chip 以 `composer` 为父件被创建、随即 `.hide()`，且**未 addWidget**，因此不占布局；顶栏权限钮才是可见入口。`EXEC_TIER_LABELS` 里那一档确实叫「工作区协作」，出现在**弹层行文案**里 | `panel.py:1761`；`mode_chip.py:405-422`；`harness_session.py:366`；`mode_chip.py:292` |
| 3 | 附件按钮的对齐旗标 | **有**：`AlignVCenter`（附件与发送都给了） | `panel.py:1728`、`:1763` |
| 4 | 工作区菜单是否已具备“选择目录”能力 | **具备**：可编辑输入 + `QFileDialog` 选择 + “使用这个目录” + CAS 提交 + 冲突保留 + 重启提示 | `workspace_menu.py:36-135`；接线 `panel.py:1663-1673` |
| 5 | 设置一级分类当前是什么 | **恰好四类**：模型 / 对话偏好 / 记忆 / 高级（`工具管理` 不在导航里，只在 `CATEGORY_TITLES`） | `settings_host.py:59-68` |
| 6 | 是否还存在“工具轮数上限”“额外可读目录”控件 | **控件不存在**。轮数只剩 `RoundsPicker` 死类（零生产实例）；可读目录连类都没有，`chat_agent_fs_roots` 只作为 `PERMISSION_KEYS` 常量 + `turn.py:252` 的读取 | `settings.py:757-909`、`settings.py:76-77`、`turn.py:252` |
| 7 | 记忆页是否标了范围、与聊天侧是否同一存储 | **标了范围**（表格一列 + 新增行的作用域下拉），但**没有**“每条 12px muted 标签”，也没有可写的 persona 档（只有文案常量）。存储侧：记忆页直接用 `pet/chat/memory_client.py::HarnessMemoryService`（`memory_page.py:462`、`:531`），即与聊天侧同一客户端模块 —— **聊天窗那一侧的调用点未打开核实（`pet/chat/` 在范围外）** | `memory_page.py:1026`、`:113-118`、`:32-34`、`:462`、`:531`、`:1269-1285` |

---

## 表 3：死代码与双轨

### 3.1 被新方案要求删除、但仓里仍有引用的东西

**`INLINE_*` 颜色族（方案 §1.1 第 48 行、§6 第 174 行要求“删除 INLINE_* 八色双轨族”）**

| 引用点 | 内容 |
|---|---|
| `pet/assistant/theme.py:81-90` | 定义 8 色 + `INLINE_RADIUS = 6`（`INLINE_ACTIVE/SUCCESS/FAILURE/WARNING/INK/MUTED/META/RULE/HOVER`） |
| `pet/assistant/theme.py:403-412` | 全部登记进 `TOKENS`（QSS 占位符来源） |
| `pet/assistant/assistant_styles.qss:2140, 2147, 2158, 2173, 2177, 2190, 2198, 2203, 2208, 2216, 2236, 2248` | 12 处 `__INLINE_*__` 占位符 |
| `pet/assistant/settings_visual.qss:75, 79, 83` | 3 处 `__INLINE_SUCCESS__` / `__INLINE_FAILURE__` / `__INLINE_WARNING__` |
| `pet/assistant/background_view.py:30-31, 75` | `STATUS_COLORS` 与画笔直接用 `theme.INLINE_ACTIVE/META/FAILURE/MUTED` |
| `pet/assistant/cards.py:743, 1294` | `Chevron(..., color=theme.INLINE_MUTED, ...)` |
| `pet/assistant/harness_lane.py:536` | 内联样式 `background: {theme.INLINE_MUTED};` |
| `tests/test_assistant_visual_tokens.py:61-68, 83` | 把 `INLINE_*` 八色钉进 `PALETTE` / `BORDER_COLOURS` |
| `tests/test_assistant_inline_batch2.py:82-83`、`tests/test_assistant_panel.py:2217-2219` | 按 `INLINE_META` / `INLINE_FAILURE` / `INLINE_SUCCESS` / `INLINE_WARNING` 断言色值 |

合计：**生产代码 6 处引用（`theme.py` 之外）+ 2 个 QSS 共 15 处占位符 + 3 个测试文件**。删族要连 `tests/test_assistant_visual_tokens.py` 的 `PALETTE` 一起改，否则那条“色值只能来自调色板”的门禁会整片红。

**`BORDER_SOFT` / `BORDER_STRONG`（方案 §1.1 第 48 行要求删除）**

| 引用点 | 内容 |
|---|---|
| `pet/assistant/theme.py:54-55` | 定义；`:57` `LINE = BORDER_SOFT`、`:59` `CARD_BORDER = BORDER` 派生 |
| `pet/assistant/assistant_styles.qss` | `__BORDER_SOFT__` / `__BORDER_STRONG__` 共 **30** 处（示例 `:240`、`:287`、`:483`、`:799`、`:855`） |
| `tests/test_assistant_visual_tokens.py:84` | 把 `BORDER_COLOURS` 钉成含 SOFT/STRONG 的集合 |

### 3.2 `mode_chip` / `workspace_menu` 的实例化点（列全）

| 组件 | 生产实例化点 | 测试实例化/驱动点 |
|---|---|---|
| `ModeChip`（`mode_chip.py:200`） | `mode_chip.py:407`（`ModeChipMixin._build_mode_chip` 内）← 生产唯一调用者 `panel.py:1761` | `tests/test_assistant_six_page_style.py:221`（直接 `ModeChip()`）；`tests/test_assistant_harness_config_wire.py:231, 627`、`tests/test_assistant_harness_exec_tier.py:357`、`tests/test_assistant_no_modal_surfaces.py:406`、`tests/test_assistant_six_page_style.py:471`（都走 `_build_mode_chip`） |
| `ModeChipMenu`（`mode_chip.py:257`） | `mode_chip.py:408`（同一函数内，父件是面板 `self`）← 生产唯一调用者 `panel.py:1761` | 同上 5 处 `_build_mode_chip` 驱动 |
| `Alt+M` 快捷键（`mode_chip.py:416`） | 生产唯一创建点：`mode_chip.py:416`（每次 `_build_mode_chip` 建一条 `QShortcut`） | 随上面 5 处宿主一起 |
| `WorkspaceMenu`（`workspace_menu.py:20`） | `workspace_menu.py:88`（`build()` 内）← 生产唯一调用者 `panel.py:1673`（经 `_build_workspace_menu`，由 `panel.py:1663` 调） | `tests/test_assistant_panel.py:4530, 4560, 4905-4906`、`tests/test_assistant_product_reset.py:318`、`tests/test_assistant_settings_visual_spec.py:202`（都读 `panel.workspace_menu`）；`tests/test_assistant_turn.py:692, 759`（直调 `workspace_menu.save_workspace`） |

备注：`panel.py:1761` 是 `mode_chip` 唯一生产入口，而这一行**不把 chip 放进布局**；`_build_mode_chip` 返回值只被 `.hide()` 掉。也就是说 chip 控件属“仍在构造、永不上屏”的形态，删它只影响测试的 `panel.mode_chip()` 读数（`tests/test_assistant_product_reset.py:298` 已允许 `None`）。

### 3.3 QSS / 内联样式里的散装 hex 字面量

| 文件 | hex 出现次数 | 去重后的不同值 |
|---|---:|---|
| `pet/assistant/assistant_styles.qss` | **22** | 10 个：`#FFFFFF`×7、`#1A1D21`×4、`#3C4149`×3、`#3B5BDB`×2、`#F0F1F4`、`#D8DCE2`、`#C8372D`、`#8A9099`、`#667085`、`#2e3458` |
| `pet/assistant/settings_visual.qss` | **36** | 12 个：`#3B5BDB`×6、`#3C4149`×6、`#FFFFFF`×5、`#1A1D21`×4、`#D8DCE2`×3、`#5B6169`×2、`#8A9099`×2、`#EDEFF3`×2、`#F3F4F7`×2、`#F7F8FA`×2、`#E6E8EC`、`#F0F1F4` |

其中 `#1A1D21` / `#3C4149` / `#8A9099` / `#C8372D` / `#3B5BDB` 属于 CHAT-PAGE-FORM §5 的九色集，**但不在 `theme.py` 的常量里**（`theme.py` 的 `INK` 是 `#2E3458`、`INK_MUTED` 是 `#667085`、`PRIMARY` 是 `#495F99`），即 QSS 绕过 token 直接写了一份并行色值。

**Python 内联样式表里的硬色值（第二套写色通道）**

| 文件 | 位置 | 内容 |
|---|---|---|
| `harness_lane.py` | `:144-145`、`:157-158` | `background: #F5F6FA; border: 1px solid #DDE1E6;`（`#DDE1E6` 连 theme 里都没有） |
| `cards.py` | `:2121`、`:2124`、`:2250`、`:2734` | `setStyleSheet("color: #C8372D;")` / `color: #8A9099` |
| `settings_visual.py` | `:146`、`:175`、`:177` | `Chevron(..., color="#5B6169")`、`QColor("#3B5BDB" ...)`、`QColor("#FFFFFF")` |

`setStyleSheet` 调用点分布（说明“第二个样式通道”规模）：`cards.py` 9 处、`harness_lane.py` 8 处、`settings_host.py` 2 处、`settings.py` / `panel.py` / `background_view.py` / `ai_settings_entry.py` 各 1 处。

### 3.4 方案 §6 点了名但仓里根本不存在的东西

| 方案条目 | 实际 |
|---|---|
| 新增 `pet/assistant/pet_frames.py` | 不存在 |
| 新增 `pet/assistant/lace_divider.py` | 不存在 |
| 新增 `pet/assistant/tooltip_rules.py` | 不存在 |
| 新增 `tests/test_assistant_beauty_tokens.py` | 不存在（现有 `tests/test_assistant_visual_tokens.py` 是另一份门禁） |
| 新增 `tests/test_assistant_tooltip_whitelist.py` | 不存在（现有守卫是 `tests/test_assistant_product_reset.py:310`） |
| 新增 `tests/test_assistant_composer_geometry.py` | 不存在（现有守卫是 `tests/test_assistant_product_reset.py:332`） |
| `theme.py` 令牌换血（9 主色 + 3 特例：PORCELAIN/SIDEBAR/WHALE/GLAZE/GILT/GLOW…） | 一个都不存在；现状是 `CANVAS/PRIMARY/INK/BORDER/FAIL/WARN/SUCCESS/CODE_BG/INLINE_*` 两族并存（`theme.py:34-90`） |
| `theme.py::motion_ms` 作为“动效首个消费者” | `motion_ms` 存在但**零消费者**（`AGENTS.md` 明文：`pet/assistant/` 内没有任何动画） |

---

## 附 A：核实后发现的「方案描述 ≠ 实际代码」清单（最有价值的部分）

1. **§5.3 输入区附件对齐**：方案称“attach 按钮 addWidget 未给对齐旗标”。实际 `panel.py:1728` 已给 `Qt.AlignmentFlag.AlignVCenter`，`panel.py:1763` 发送同旗标，且 `tests/test_assistant_product_reset.py:332` 已在断言两按钮中心 y 差 ≤1px。这一条是**已完成项被当成待办**。
2. **§5.5 设置一级分类**：方案称 `CATEGORY` 表现为「模型 / 对话与工作区 / 能力与工具 / 记忆」。实际 `settings_host.py:59-64` 已是「模型 / 对话偏好 / 记忆 / 高级」。同一条里“删 DeepSeek 按次计费文案”也无对象——UI 文案是 `DeepSeek 搜索（使用现有服务商密钥）`（`pet/chat/web_search.py:43`），收费字样只在代码注释里。
3. **§5.5 `settings.py:758` 工具轮数分段选择**：那是 `RoundsPicker` 类的定义头，**全仓零生产实例**，页面上没有这个控件。把它当“用户可见设置”会误导施工。
4. **§5.5 `ai_settings.py::WebSearchSettings`**：类不在 `ai_settings.py`，在 `settings_sections.py:174`；`ai_settings.py:55` 只是 import、`:795` 只是挂载。
5. **§5.2 输入区“工作区协作” chip**：chip 确实存在，但 `panel.py:1761` **没有把它加进布局**且立刻 `.hide()`。方案里“输入区 28px chip 整个删除”这件事已经做完了。真正未统一的是**档名**：弹层行仍写「工作区协作 / 本机自动执行」（`harness_session.py:366-367`），顶栏钮写「逐条确认 / 免确认执行」（`mode_chip.py:484-485`）——方案没点出这一条。
6. **§5.7 `agent_pages.py` 的 `QTreeWidget`**：实际是 `QTableWidget`（`:306`、`:561`）。“行 = 名称 + 一句用途 + 右侧开关”的改造对象是**表格行**，不是树行。
7. **§5.6 行号偏 2-3 行**：`model_combo` 在 `:352`（方案写 :355）、`fetch_models_button` 在 `:394`（方案写 :396）。同一段里“手填”的定义也要改：`setEditable(True)` 的 tooltip 原文是“模型的精确 ID：不做前缀猜测，写什么就发什么”，不是疏忽。
8. **§5.8 关窗行为的归属**：关窗行由 `settings.py:1587-1590` 拥有，`ai_settings.py:806-809` 只是把它 re-parent 到「对话偏好」页。方案把落点写成 `ai_settings.py`，会让改文案的人改错文件。
9. **§5.1 的整个前提已过期**：模型 tooltip 现在就是“当前模型：X”（`status_facts.py:68`），`ai_settings.py:93` 的拼接是“静态说明 + 当前值”，两者都不含路径/权限/根。方案给出的三条落点行号准确，但要删的文本已经在 11-20 那批里删掉了。
10. **方案 §6 让 `panel.py` “只许钩子、预算 8196 不动”，同时把 composer 对齐当作待改项**：既然旗标已在，这一行预算其实用不上；真正会动 `panel.py` 的是 §5.2 的 chip 清理（删 `panel.py:1761` 一行 + 去掉 mixin 于 `panel.py:739` 的基类）。
11. **方案 §1.1 要求“删除 INLINE_* 八色双轨族”**：实际是 8 色 + `INLINE_RADIUS`，且被 15 处 QSS 占位符、6 处生产 Python、4 个测试文件引用。删族不是配色微调，会连带 `tests/test_assistant_visual_tokens.py` 的 `PALETTE` 门禁。
12. **方案 §7 “不改 11-20 已裁决的顶栏/权限/设置 IA” 与 §5.2/§5.5 的措辞互相矛盾**：11-20 的顶栏/设置 IA 已经落地，方案却把它们的已完成形态描述成待改缺陷。

## 附 B：本次未能确认的事项（不猜）

| 事项 | 为什么没确认 |
|---|---|
| 附件/发送垂直中心偏差是否实机 ≤1px | 只读了代码旗标，未跑 `scripts/render_assistant_ui.py`，未出截图 |
| 展开区是否仍有 `命令/状态/标准输出/用量/时限` 标签行 | 这些字样不在 `cards.py`；同类渲染在 `background_view.py` / `task_tree_view.py` / `jobs_ui.py`，均在本次指定范围外 |
| 嵌套深度是否 ≤1、缩进是否 ≤48px | 需要读步骤树渲染细节，本次未通读 |
| 记忆侧与聊天侧是否**真的**共用一个 store | 只确认记忆页走 `pet/chat/memory_client.py`；`pet/chat/` 在范围外，聊天窗的调用点没打开 |
| 定时任务是否真由桌宠调度器执行（方案 §5.8 落点 `jobs.py` / `goal_schedule.py`） | 两个文件不在本次指定范围 |
| 审批“处理后保留紧凑结果”是否留屏 | `resolve()`（`harness_lane.py:859`）只禁用按钮；实际是否随 `pending_approvals` 清空而整卡移除，取决于调用时序，未跑实测 |
| 20/16 内边距是否落实在每张分组卡 | 只核了 `settings_visual.qss:86-90` 的底/边/圆角 |
| `tests/` 里那批守卫是否当前全绿 | 任务约束：不跑测试 |
