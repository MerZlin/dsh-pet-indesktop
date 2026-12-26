# 大肥鱼助手 UI 重设计 v2 —— 白瓷鲸屋（2026-11-21）

定位：在 2026-11-20 交互重置裁决（顶栏三选择器 / 设置四页 / Kimi Code 卡片纪律）之上做角色化深化，
不是推倒重来。约束源：`pet/assistant/theme.py`、`docs/` 规格、聊天页守卫（≤9 色、嵌套≤1、
全页唯一带底色圆角块 = 用户消息）。

**用户口径（2026-11-21，本方案的立论）**：参考 Kimi Code 的交互逻辑与页面语言，结合大肥鱼形象；
不为个性另造一套交互——agent 交互已趋成熟，自成一套很难被接受；大肥鱼的元素只作为**个性化设计语言**
（配色、图标语言、状态素材），不改变信息架构。

素材事实（已核实，`assets/characters/shenshen/`）：Q 版蓝鲸娘，发色蓝 #4A5FA5→#2E3D75、
裙摆墨 #1C2233、白围裙 #F6F8FB、裙上小面积金 ≈#C9A24B、眼睛高光青 ≈#7CC4F2。
已有工作状态动画：思考冒泡 / 忙碌点按 / 雀跃庆祝 / 清点归档 / 垂头叹气冒汗 / 原地踱步张望，
另有鲸鱼吐泡泡特效 —— Agent 五态素材已齐，零新动画资产。

## 相关文档（互链）

- [`INDEX.md`](INDEX.md)「调研与设计稿」/「交接、阶段快照」小节：本批五份文档的分工与「何时必读」。
- [`UI-REDESIGN-PROPOSAL-2026-11-21.md`](UI-REDESIGN-PROPOSAL-2026-11-21.md) —— 施工合同 v3（当前权威：数值、判据、证据路径）。
- [`PR-REPORT-ASSISTANT-SETTINGS-REBUILD-2026-11-21.md`](PR-REPORT-ASSISTANT-SETTINGS-REBUILD-2026-11-21.md) —— 设置页重构 B7b 的落地与交付证据（保存按钮钉首屏、21 张重渲、实测数字）。

## 0. 三个方向（简表）

| 方向 | 气质 | 隐喻 | 风险 |
|---|---|---|---|
| A 白瓷鲸屋（推荐） | 白天瓷屋，蓝留在角色身上 | 白蕾丝=底色，发色蓝=唯一强调，裙上金=印章 | 太白会退回现状；花边多一处即油腻 |
| B 深海值夜室 | 水下夜值，只有她和该看的东西亮 | 裙摆墨为底，眼高光青做"活着"指示 | 暗色=全量第二套令牌+全部截图重做；白天可读性 |
| C 蓝墨纸页 | 蓝墨水值班日志 | 纸底+单色墨+书写线 | 禁衬线纪律下易单调；状态语义表达力弱 |

推荐 A：桌面常驻+干活为主 ⇒ 浅色；角色本人配色即"白+蓝+一点金"，界面与她同一套语言；
B 的眼高光青与"灯"被吸收为 A 的受控特例（GLOW）。

## 1. 视觉系统

### 1.1 颜色 token（9 主色 + 3 受控特例；对比度为预算值，以 theme.contrast_ratio 实测为准）

| token | hex | 用途 | 禁用 |
|---|---|---|---|
| PORCELAIN | #FCFBF8 | 主区底（唯一暖白） | 侧栏、输入框内 |
| SIDEBAR | #F4F6F9 | 侧栏/辅助区底 | 主区 |
| SURFACE | #FFFFFF | 输入框、下拉、弹层字段 | 卡片大面 |
| INK | #232B45 | 正文（裙摆墨） | 次要文字 |
| INK_MUTED | #5C6B84 | 次级文字（白底 ≈5.3:1） | 正文、按钮标签 |
| WHALE | #4A5FA5 | 唯一强调：发送键/焦点环/当前会话/链接/运行态（白底与白字均 ≈6:1） | 大面积填充 |
| WHALE_DEEP | #3A4C83 | WHALE 按下/深化 | 背景 |
| WHALE_SOFT | #EAEEF7 | 选中底、悬停底、tag 底 | 边框 |
| GLAZE | #DCE2EC | 釉线：全部 1px 描边与分隔 | 文字 |
| FAIL_TEXT | #A63D40 | 失败文字与图形（≈7:1） | 大面积底 |
| FAIL_BG | #FBEFED | 失败块淡底 | 非失败场景 |
| SUCCESS | #2E7D5B | 完成 ✓（≈5.2:1） | 大面积填充 |

受控特例（各一个唯一使用点）：GILT #B48A3E（鲸鱼徽记描线/"已记住"徽标，每屏≤1 处，禁做文字色）；
GLOW #7CC4F2（运行中气泡点呼吸色，图形非文字）；LACE_WAVE（WHALE_SOFT 色 2px 扇贝纹 pixmap，仅空态页顶部）。
删除 INLINE_* 八色双轨族。BORDER_SOFT/STRONG 变体删除，强弱用透明度（hover 描边 = WHALE 35%）。

### 1.2 字阶（全部系统黑体，禁衬线）

H1 20/DemiBold/140%（空态与页标题）；标题 15/DemiBold/140%（审批问句）；正文 14/Regular/160%；
辅助 12/Regular/140%；等宽 12.5/150%（代码、路径、数字列）。中文左对齐不两端对齐；760 内容列 ≈48 全角字。

### 1.3 间距/圆角/描边/阴影

间距只用 4/8/12/16/24/32 六档；消息间 24、卡内 12/16。圆角：卡/气泡 12、字段 8、药丸全圆、窗口 14；
头像/状态点/进度环一律正圆。描边全屏只有 GLAZE 1px。阴影只窗口外壳一层（沿用离屏缓存）；
卡片一律无阴影。

### 1.4 图标

线性 1.5px 圆角线帽，16/20 两档。状态符号：运行中=上升小气泡（三圆点渐大）、完成=✓、失败=✕、
等授权=铃铛轮廓；禁 emoji、禁齿轮 spinner。图标着色仅 INK_MUTED/WHALE/语义色。

### 1.5 角色出现规则（硬边界）

侧栏品牌 36px（静态）；每条助手消息 28px；空态 64px 用「原地踱步张望」首帧；思考/等待=「思考冒泡」帧；
运行中=「忙碌点按」帧；等授权=「原地踱步张望」帧；完成=「雀跃庆祝」帧停留至下一轮开始；
失败=「垂头叹气冒汗」帧。绝不在：设置页正文、审批卡内部、错误详情展开区、任务记录行。
面板里永远只是 28/36/64 头像帧，不播 webm/帧序列；桌面那只才是本体。

### 1.6 动效（全部走 theme.motion_ms()，系统减少动画=全归零）

① 运行中气泡点呼吸：opacity 100→45→100%，1600ms 循环，GLOW 色；② 新消息淡入 0→1 + 上移 4px，
220ms OutCubic；③ 审批卡从输入区上沿展开 200ms / 收起 180ms OutCubic；④ 头像帧切换交叉淡入 150ms。
不做：视差、悬浮浮起、骨架屏、>400ms 动画。

## 2. 交互系统

五态节奏：空闲（空态）→ 接任务（气泡右发，头像切思考帧）→ 运行（气泡点+动词短句，
工具行=状态符号+粗动作+muted 参数，默认折叠，展开三行+"还有 N 行"）→ 等授权（审批面板在输入区正上方
与 composer 同宽，问句 15px 第一层级，允许=WHALE 实底 / 拒绝=釉线描边，Esc=拒，Tab 直达主按钮）
→ 完成/失败（状态行一行结论+对应帧；失败块=FAIL_BG+原因人话+重试/查看细节）。
审批问句自称改"我"："允许我写入「项目笔记.md」吗？"。事实层（文件/原因码/数量）零改动；
终态码措辞纪律（没人判过 ≠ 判过没通过）原样保留。
渐进披露：默认=结论/当前动作/待办；一行=工具摘要/用时/用量；展开=输出/diff/详情；
tooltip=原始原因码/完整路径。键盘：Tab=输入区→发送→审批主按钮→消息区；Esc=拒绝最上层那件事；
Ctrl+N 新会话、Ctrl+L 聚焦输入；自绘行焦点环=WHALE 35% 外晕 2px。
对齐 Kimi Code：信息位置稳定、少打断、运行态可读、审批决策主导；不学终端底/等宽正文。

## 3. 页面级

聊天页：瓷白主区+760 列不动；空态=扇贝线+64px 张望帧+H1"要做点什么？"+副行+建议×3（行高 24）；
失败块 padding 12/16 圆角 12；取消类破坏性行内动作改 muted，hover 才 FAIL_TEXT。验收截图：空/运行/
等授权/失败/多步五态，看角色帧、无裸红、竖轨对齐。
审批卡：问句 15px 第一层级，后果一句 12px muted，「查看改动」默认收起，按钮位置绝对稳定。
设置四页（模型/对话偏好/记忆/高级）：分组卡=瓷白+釉线+12 圆角+20/16 内边距，字段行高 28；
主按钮 WHALE 实底；开关 36×20；角色不进设置正文，仅高级页脚允许一枚 GILT 徽记。
工作区菜单/侧栏/会话列表/任务记录：当前会话=WHALE_SOFT 圆角 8+左侧 3px WHALE 竖条；行高 36/32；
×/··· 常显；任务记录空态一行说明不放插画。

## 4. 组件规格

主按钮 高32 WHALE 实底白字 14 DemiBold 圆角 8；次按钮 透明+釉线 INK；危险动作=次按钮+InlineConfirmStrip；
输入框 高32/多行 52–120 SURFACE+釉线+聚焦 WHALE 晕；下拉同输入框、菜单圆角 12 行高 32；
开关 36×20 开态 WHALE；复选 16×16 圆角 4；卡片仅三种（分组卡/失败块/计划卡）全无阴影；
用户气泡 WHALE_SOFT 底无描边圆角 12 右对齐；列表行高 32 无 zebra hover SIDEBAR；
空态=角色帧+H1+一句+≤3 动作；错误态=FAIL_BG+FAIL_TEXT+重试主按钮；运行态=气泡点+动词；
代码块 #F6F5F1 等宽 12.5 行高 150%；附件=16 图标+文件名 12px chip 圆角 8；头像 28/36/64 正圆。

## 5. 用户 8 条不满的逐条落点

### 5.1 模型名悬停弹一大坨
定性：顶栏是导航不是诊断，tooltip 越权。落点：`pet/assistant/status_facts.py::status_line`（:68 tooltip 组装）、
`panel.py` 顶栏模型按钮 setToolTip 调用点、`ai_settings.py:93` 的 combo tooltip 拼接模式。
改成：tooltip 白名单=模型显示名+连接名，≤2 行 ≤40 字符；无配置="尚未配置模型"。
禁出现：路径、权限档、写入根/执行根/可读根、协议细节、用量。
验收：`tests/` 断言 tooltip 不含根/路径关键词；截图 hover 模型名。

### 5.2 右下角"工作区协作"重复入口
定性：同一权限两个入口。落点：`pet/assistant/mode_chip.py`（输入区 28px chip 整个删除）；
顶栏权限按钮复用 `ModeChipMenu` 菜单组件；Alt+M 快捷键改指顶栏按钮。
改成：输入区只剩附件/正文/发送-停止（11-20 裁决）；权限唯一入口=顶栏。
验收：截图输入区无 chip；`ModeChip` 在 panel.py 仅顶栏一处实例化；键盘测试 Alt+M 开顶栏菜单。

### 5.3 输入栏附件按钮不垂直居中
定性：composer 对齐口径缺失。落点：`panel.py` 输入区组装段（attach 按钮 addWidget 未给对齐旗标）。
改成：附件与发送按钮统一 AlignVCenter，垂直中心偏差 ≤1px；多行增高时两按钮钉底部基线（52px 最小高）。
验收：`scripts/render_assistant_ui.py` 渲染后几何断言：两按钮中心 y 差 ≤1px，单行/三行各验一次。

### 5.4 工作区点开不能自选
定性：选择器被做成了事实标签。落点：`workspace_menu.py`（可编辑+浏览+`save_workspace` CAS 提交已实现，
需确认面板接线）、`panel.py` 顶栏工作区按钮、`status_facts.py::WorkspaceRow`。
改成：顶栏按钮点击弹 WorkspaceMenu（可输入/选择目录…/使用这个目录）；写路径=harness.execution+
`workspace_registry.workspace_after_path_edit`+CAS 唯一写者；进程内执行根固定 ⇒ 保存后如实提示
"重启后生效（当前执行仍在旧根）"（restart_pending 逻辑已有）。
验收：路径 round-trip、无效路径不清空输入、CAS 冲突保留输入、重启生效提示文案断言+截图。

### 5.5 设置页 IA（搜索引擎/DeepSeek 搜索）
定性：实现模块当成了用户目标。落点：`settings_host.py`（CATEGORY 表现为 模型/对话与工作区/能力与工具/记忆）、
`settings.py:758`（工具轮数分段选择）与 :110 高级组、`ai_settings.py::WebSearchSettings`、
`agent_pages.py:49`（CAPABILITIES_TITLE）。
改成：一级恰好四类=模型/对话偏好/记忆/高级；联网搜索=对话偏好页一个开关+引擎自动，
删 DeepSeek 按次计费文案；"能力与工具"降级为 高级→工具管理；本机与诊断进 高级→诊断。
逐个点名不给用户看：工具轮数上限、额外可读目录、配方与执行状态、DS 收费文案、能力声明细节。
验收：导航枚举测试=恰好 4 项；grep 断言轮数/额外目录控件不存在；四页截图。

### 5.6 模型配置难用
定性：发现能力存在但暴露不足。落点：`ai_settings.py`（model_combo 手填 :355、fetch_models_button :396）、
`model_switcher.py`、`harness_config.py`（connections 目录）。
改成：连接目录（多连接×每连接多模型）；打开模型页自动 `/models` 发现填候选（四协议 probe_connection
的 ProbeResult.models）；默认模型=单一引用；顶栏模型菜单=连接·模型两级；facts 不按名推断
（unknown/source=absent）。
验收：两连接×两模型切换、四协议发现合并、facts 不丢、顶栏切换后下次 argv 一致。

### 5.7 能力与工具丑且廉价
定性：工程师表格直接外露。落点：`agent_pages.py`（QTreeWidget 行 + :468/:698 " · ".join 全文 tooltip）。
改成：收进 高级→工具管理；行=名称 14 + 一句用途 12 muted + 右侧开关，行高 32；
tooltip 信息堆改为展开详情；启停不可用原因显示为行内 muted 文字（:477 的 tooltip 下移）。
验收：截图行高统一、无长 tooltip；键盘可达开关。

### 5.8 记忆 + 轮数/额外目录 + 关窗语义
落点：`memory_page.py`（MemoryPage/MemoryWidget，类型与范围 disclosure 已有）、
`settings.py` 高级组、`ai_settings.py` 关窗行为、`jobs.py`/`goal_schedule.py`。
语义裁定：记忆三消费者同源（助手面板/旧聊天窗/桌宠气泡共用 MemoryStore）；范围=个人（跨工作区共享）/
本工作区/这个角色（隔离）；每条记忆以 12px muted 标签显示范围。关窗：只影响当前窗口当前任务；
后台与定时任务由桌宠调度器执行，应用退出即停，不暗示退出后仍跑。轮数与额外目录从设置删除（引擎自决）。
验收：范围文案与真实消费者一致；关窗说明文案断言；记忆页截图。

## 6. 文件级施工映射（P0）

修改：
- `pet/assistant/theme.py` — 令牌换血（9 主色+3 特例，删 INLINE_*），对比度门禁。
- `pet/assistant/assistant_styles.qss`、`settings_visual.qss` — hex 散值清零，全走 __TOKEN__。
- `pet/assistant/chrome.py` — 侧栏选中态、头像控件接状态帧钩子。
- `pet/assistant/cards.py` — AssistantEmptyState 重排、失败块、气泡色、StepBar 状态符号。
- `pet/assistant/panel.py` — 只许钩子（composer 对齐 1 行、头像帧接线、状态行文案），预算 8196 不动。
- `pet/assistant/settings_host.py` — 分类表改四类。
- `pet/assistant/settings.py` / `settings_sections.py` — 删轮数/额外目录控件。
- `pet/assistant/ai_settings.py` — WebSearchSettings 收敛；模型页自动发现。
- `pet/assistant/status_facts.py` — tooltip 白名单。
- `pet/assistant/mode_chip.py` — 删输入区 chip，菜单宿主移顶栏。
- `pet/assistant/workspace_menu.py` — 确认/补强顶栏接线（逻辑已在，主要是呈现）。
- `pet/assistant/memory_page.py` — 视觉重排+范围标签。
- `pet/assistant/agent_pages.py` — 能力与工具行形态（可放 P2）。

新增协作模块（panel.py 零增长）：
- `pet/assistant/pet_frames.py` — 状态→frameseq 首帧映射常量表 + 28/36/64 取帧与正圆裁切。
- `pet/assistant/lace_divider.py` — 扇贝纹 pixmap 生成/加载 + 空态分隔控件。
- `pet/assistant/tooltip_rules.py` — tooltip 白名单纯函数（panel/chrome/status_facts 共用）。

新增测试：`tests/test_assistant_beauty_tokens.py`（token 数/对比度/QSS 无散 hex）、
`tests/test_assistant_tooltip_whitelist.py`、`tests/test_assistant_composer_geometry.py`。

P1：micro_motion（四微动效，motion_ms 首个消费者+平台判据测试）、键盘焦点路径、文案语气层。
P2：多步树竖轨重画、审批卡三层级重排、设置分组卡节奏统一。

机器验收：21 张截图重渲染过 §守卫（≤9 色/嵌套≤1/唯一底色块）；contrast_ratio 全 token 对 ≥4.5（正文 ≥7）；
940×680 与 860×580 两档；125%/150% DPI 各抽 3 张；混合 DPI。

## 7. 明确不做

暗色主题（留作方向 B 独立立项）；零新依赖；不引入 WebView/Electron；面板内不播 webm/帧序列；
零删功能；不改 11-20 已裁决的顶栏/权限/设置 IA。

## 8. 开放问题

① ~~动作行高 24 vs 28~~ **已决（2026-11-21）**：统一为 **24**——`pet/assistant/theme.py:179`
`ACTION_ROW_HEIGHT = 24` 是唯一真值，`assistant_styles.qss` 里把 `#assistant-inline-disclosure`
/ `#assistant-runtime-row` 钉成 28 的那几处（连同会把按钮压到 13px 的 `min-height: 0`）已删；
守卫 `tests/test_chat_page_form.py::test_action_row_height_has_one_truth`；
② 审批自称"我"还是"肥鱼"（涉及 write_confirm 文案与断言，一行常量可回退）；
③ 雀跃庆祝帧停留时长（默认停到下一轮，可退化为 800ms 闪回）；
④ 扇贝纹若实机嫌油，降级为 3 圆点波浪并删 pixmap 依赖；
⑤ 本文档入场需按 docs/INDEX.md 规则登记互链。
