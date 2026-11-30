# Kimi Code 界面参考：可复用的交互逻辑与视觉系统（2026-11-21）

> 目的：给「肥鱼助手」的深度重构提供**有出处**的参照，而不是"我觉得 Kimi 好看"。
> 立场：抄**机制与纪律**，不抄像素；凡不适合肥鱼的地方单列一节说明，防止照搬。
> 边界：本文只读本机安装目录，未联网、未安装任何工具、未改任何源码。

---

## 相关文档（互链）

- [`INDEX.md`](INDEX.md)「调研与设计稿」/「交接、阶段快照」小节：本批五份文档的分工与「何时必读」。
- [`UI-REDESIGN-PROPOSAL-2026-11-21.md`](UI-REDESIGN-PROPOSAL-2026-11-21.md) —— 施工合同 v3（当前权威：数值、判据、证据路径）。
- [`PR-REPORT-ASSISTANT-SETTINGS-REBUILD-2026-11-21.md`](PR-REPORT-ASSISTANT-SETTINGS-REBUILD-2026-11-21.md) —— 设置页重构 B7b 的落地与交付证据（保存按钮钉首屏、21 张重渲、实测数字）。
- [`ASSISTANT-UI-DESIGN-2026-10-26.md`](ASSISTANT-UI-DESIGN-2026-10-26.md) —— 上一版助手 UI 定稿：本批**取代其视觉语言**（配色/卡面/字号），交互骨架与「不新增设置域」的结论继续有效。

## 0. 这份文档怎么用

| 读者 | 该看哪几节 |
|---|---|
| 做交互方案的人 | §2 信息架构、§3 对话页、§4 审批、§5 模型与工作区、§6 设置、§8 文案 |
| 做视觉方案的人 | §7 视觉令牌（这是唯一一套完整数值）、§9 不要抄的部分 |
| 施工与验收的人 | §10 借鉴清单（带优先级/风险）、§11 未确认清单 |

**证据格式约定**：所有断言都带「文件 + 偏移」。原因：本安装包的 CSS/JS 是压缩产物，`main-B5_OOdg1.css` 一行 649 KB、`SegmentedControl-DyjH1cfJ.js` 只有 9 行，**行号没有意义**，所以用**字节偏移**并给出可复跑的 `grep` 命令。凡拿不到证据的写「未确认」，不猜。

**这份文档不是设计规范**：它描述 Kimi Code 现状，不主张肥鱼照做。取舍在 `UI-REDESIGN-PROPOSAL-2026-11-21.md`。

---

## 1. 取证方法、路径与可复现命令

### 1.1 实际读过的东西

| 路径 | 体积 | 读法 | 拿到了什么 |
|---|---|---|---|
| `…/Kimi Code/resources/desktop-dist/index.html` | 6.5 KB | 全文 | 外观持久化（`kimi-web.color-scheme` / `font-scale`）、字体变量注入、主题色 `<meta>`（亮 `#ffffff` / 暗 `#121212`） |
| `…/desktop-dist/assets/style-BCua_rBX.css` | 59 KB | 全文 token 块 | **唯一的设计令牌源**：352 个自定义属性、81 个颜色类、42 个 hex；亮/暗两套完整映射；间距/字号/圆角/阴影/动效/图标/z-index 全套 |
| `…/desktop-dist/assets/main-B5_OOdg1.css` | 649 KB | 定向抽取 | 组件级几何：审批卡 `.appr`、输入卡 `.composer-card`、用户气泡 `.u-bub`、设置分组 `.settings-group`、工具行 `.tool-line`、对话节奏变量 `--chat-*` |
| `…/desktop-dist/assets/SegmentedControl-DyjH1cfJ.js` | 206 KB | 定向抽取 | **整套 i18n 文案表（中英双语）**：审批、权限、会话状态、侧栏、输入区、设置 11 个分类、模型供应商页、快捷键表、错误分类 |
| `…/desktop-dist/assets/main-CNQgh0b-.js` | 3.66 MB | 定点 | 审批卡模板类名（`akind`/`apeek`/`abtns`/`asession`）、顶栏会话信息按钮 |
| `…/desktop-dist/assets/icons-BhhjmADe.css` | 44 KB | 抽样 | `ui-action-card` 等基础组件样式（标题 16 + 提示 13 的两行结构） |

`app.asar`（27 MB）**没有解包**：`desktop-dist` 已含完整前端资源，无需再拆一层。

### 1.2 可复跑的命令

```bash
cd "C:/Users/me/AppData/Local/Programs/Kimi Code/resources/desktop-dist/assets"

# 令牌：间距 / 圆角 / 字号 / 动效
grep -o -- '--space-[0-9-]*: [0-9]*px'   style-BCua_rBX.css | sort -u
grep -o -- '--radius-[a-z0-9]*: [^;}]*'  style-BCua_rBX.css | sort -u
grep -o -- '--text-[a-z0-9]*: [^;}]*'    style-BCua_rBX.css | sort -u
grep -o -- '--duration-[a-z]*: [^;}]*'   style-BCua_rBX.css | sort -u

# 双主题：亮色根块与暗色重映射
python -c "s=open('style-BCua_rBX.css',encoding='utf-8').read();i=s.index(':root{--color-bg');print(s[i:i+6000])"
python -c "s=open('style-BCua_rBX.css',encoding='utf-8').read();i=s.index('html[data-color-scheme=dark]{--color-bg');print(s[i:i+4000])"

# 文案：审批卡（中文/英文）
grep -b -o 'approveSession:"[^"]*"' SegmentedControl-DyjH1cfJ.js
grep -b -o 'title:{browser:"[^"]*"' SegmentedControl-DyjH1cfJ.js

# 组件几何
python -c "s=open('main-B5_OOdg1.css',encoding='utf-8').read();i=s.index('.appr[');print(s[i:i+1200])"
```

### 1.3 版本与局限

- 文件时间戳：全部资源 **2026-11-17 22:51**；`app.asar` 27 MB。**具体版本号未确认**（`index.html` 只有 `<title>Kimi Code</title>`，没有版本串）。
- 这套资源里混着三套并存的样式体系：①`--color-*`/`--space-*` 语义令牌（主）；②`--ms-*` markstream（Markdown 渲染库自带主题，@16186，暗色 @17186）；③一套更老的 `--panel/--panel2/--blue` 变量（@8688，暗色重映射）。**看视觉规范只看 ①**，②③是第三方/遗留，别当主体系引用。
- 压缩代码里组件名被抹掉，能确认的只有：**类名、i18n 键、CSS 作用域 hash**（如 `data-v-44793db9` = 审批卡组件）。文中说"组件"时指这层证据，不说源码里的函数名。
- 没有实机运行 Kimi Code，**动效的观感与交互时序未实测**；文中动效只报数值，不报手感。

---

## 2. 信息架构

### 2.1 侧栏：三个标签页，不是一个长列表

| 元素 | 文案（中） | 证据 |
|---|---|---|
| 标签页 | `进行中` / `已完成` / `项目` | `SegmentedControl…js @105498`（`tabOpen/tabDone/tabWorkspaces`） |
| 空态 | `还没有进行中的会话` / `还没有已完成的会话` / `暂无对话` | 同上（`noOpenSessions/noDoneSessions/noSessions`） |
| 会话行操作 | `分叉会话`·`重新加载`·`导出会话`·`置顶`·`归档`·`删除` | 同上 |
| 完成动作 | `完成`（立即完成，可找回）/`恢复进行中` | 同上 |
| 归档反馈 | `已完成` + `撤销` 或到 `设置` 查看已归档的会话 | 同上（`archiveToast*`） |
| 置顶区 | 可折叠、可调高（`折叠置顶区`/`调整置顶区高度`/`有 {count} 条对话被置顶`） | 同上 |
| 搜索 | `搜索会话或项目`；按键提示 `↑↓ 选择 · ↵ 打开 · Esc 关闭`；无结果 `没有匹配的会话或项目` | 同上 |
| 删除确认 | `将永久删除「{title}」的全部对话记录，无法恢复。项目里的文件和代码改动不受影响。` | 同上 |

可复用的结构判断：

1. **会话有生命周期状态**（进行中/已完成/已归档），不是一个平表。用户完成一个任务后它离开视野，但不消失。
2. **删除文案明确划清"记录"与"文件"**——这是把"删对话"和"删代码"分开的唯一一句，避免用户因恐惧而不敢删。
3. 置顶区是**独立可折叠区块**，不是排序开关。

### 2.2 会话状态在列表上就看得见

| 状态 | 文案 | 证据 |
|---|---|---|
| 待授权 | `待授权`（tooltip `有操作等待你授权`） | `…js @110268`（`awaitingPermission`） |
| 待回答 | `待回答`（tooltip `有提问等待你回答`） | 同上 |
| 失败 | `失败`（tooltip `此会话的上一轮对话因错误中断`） | 同上 |
| 进行中 | `进行中` / `中断` | 同上（`runningShort/interrupt`） |

**这是本节最重要的一条**：`待授权` 与 `待回答` 是两个不同的词、两种不同的状态，都显示在会话列表行上。用户在侧栏就能知道"哪里卡住了在等我"。

### 2.3 设置：11 个分类，按"你在管什么"切

`…js @144738`（中文）/ `@63003`（英文）：

| 顺序 | 中文 | 英文 | 归的是 |
|---|---|---|---|
| 1 | 通用 | General | 语言、外观、字体、通知 |
| 2 | 浏览器 | Browser | 内置浏览器权限、下载、UA |
| 3 | 智能体与会话 | Agent & Sessions | 默认模型/思考/计划模式、子智能体模型、休眠策略 |
| 4 | 账户 | Account | 登录、套餐用量 |
| 5 | 模型供应商 | Model Providers | 连接目录、API Key、模型表、默认模型 |
| 6 | 远程控制 | Remote Control | 设备 |
| 7 | 关于 | About | 版本、更新 |
| 8 | 已归档的会话 | Archived Sessions | 归档区 |
| 9 | 快捷键 | Hotkeys | 可重绑、冲突检测 |
| 10 | 插件 | Plugins | 市场/我的插件 |
| 11 | 实验室 | Lab | 实验开关 |

对照我们已裁决的四类（模型/对话偏好/记忆/高级）：**Kimi 是 11 类，我们是 4 类，这个差异是合理的、不要抄**——它装了浏览器、插件、远程控制三个我们没有的大子系统。可借的只有两条排序原则：

- "关于"永远在最后；
- **实现名不进导航**：它把"默认模型/默认权限/默认思考"收进「智能体与会话」，而不是开一页叫"推理与协议"。

### 2.4 层级与浮层

- z-index 是一套常量：`--z-base:0 / --z-sticky:100 / --z-dropdown:200 / --z-overlay:300 / --z-modal:400 / --z-modal-dropdown:500 / --z-toast:600 / --z-tooltip:650 / --z-max:9999`（`style-BCua…css @9641` 块内）。**菜单永远在弹层之下、浮层之上**，不存在"菜单被自己盖住"。
- 设置是**页面级切换**（`settings-tabs` 左侧 184px 竖列 + `grid-area:tabs`），不是弹窗；`关闭 (Esc)` 是唯一退出键（`…js @144738`）。

---

## 3. 对话页

### 3.1 节奏是数值化的，不是手感

`main-B5_OOdg1.css @294253` 附近：

```
--chat-turn-gap:16px     /* 轮与轮 */
--chat-block-gap:10px    /* 消息与工具行 */
--chat-strip-gap:12px    /* 消息与下一段 */
--chat-group-gap:6px     /* 工具行与工具行（展开态） */
--chat-strip-tight:4px   /* 工具行与工具行（折叠态） */
--chat-section-gap:18px
```

规则（同一处 CSS 的直接表现）：
- 第一条轮/块 `margin-top:0`；
- `.tool-line.open` 打开后，下一个工具行回到 `group-gap`（6px）而不是 `tight`（4px）——**展开会改变节奏**，这是"展开了就变成独立一段"的唯一表达。

### 3.2 阅读列与用户气泡

| 项 | 值 | 证据 |
|---|---|---|
| 阅读列宽上限 | **760px**（`--p-content-max:760px`，另有 `--read-max:760px`） | `style-BCua…css @23389` |
| 用户气泡最大宽 | `min(640px, 78%)`（`--p-bubble-max:78%`） | `main…css @295636` `.u-bub` |
| 用户气泡底 | `--color-user-bubble-bg`（亮 `#f5f5f5` / 暗 `#292929`） | `style-BCua…css @26055` |
| 用户气泡圆角/内距 | `--radius-lg`(12px) / `padding:10px 12px` | `.u-bub` |
| 气泡无描边无阴影 | 只有底色 | 同上 |
| 正文 | `font-size:var(--ui-font-size)`（默认 14）/ `line-height:var(--leading-prose)`（1.6）/ `font-weight:500` | `.msg` 规则 |

值得注意：**Kimi 的助手正文没有卡片、没有左边框、没有头像**（`.msg` 只有字），而用户消息是唯一的底色块。这与我们 `CHAT-PAGE-FORM` 的结论一致，且**760px 这个数完全撞上了我们的 `CONTENT_COLUMN_MAX`**——这不是巧合，是长文的可读上限。

### 3.3 工具行（`.tool-line`）：一行 + 可展开，缩进靠计算

`main…css @213860`：

```css
.tool-line{ --tl-gutter:20px; --tl-gap:8px; --tl-indent: calc(20+8)=28px }
.tl-lead   { display:flex; align-items:center; gap:8px }   /* 图标 + 名称 + 参数 */
.tl-tail   { display:flex; align-items:center; gap:8px }   /* 右侧状态/时长/动作 */
.tl-status.error      { color: var(--color-danger) }
.tl-status.cancelled  { color: var(--color-text-faint) }
.tl-name / .tl-mono / .tl-dim { color: var(--color-text-muted) }  /* 名称与参数都是 muted */
.tl-file:hover { color: var(--color-accent); text-decoration:underline; text-underline-offset:3px }
.tl-tail .tl-pill { font-size:12px; padding:0 8px; border-radius:999px }
```

可复用点：

1. **展开区的缩进 = 20（图标槽）+ 8（间距）= 28px**，由变量算出来，不是手写 magin。我们的规格写 24px，机制一样，取值不同（我们的图标槽是 16+8）。
2. 名称与参数**同色（muted）**，不靠"粗体名 + 灰参数"分层——Kimi 靠的是**字号与位置**，不靠字重。这一点与我们 `PRODUCT-INTERACTION-RESET §2.3`（"动词短句 600，参数 12px muted"）**不一致**；两者都能读，我们的更像 CLI，它的更轻。取舍见方案 §5.1。
3. 文件名 hover 才变主色 + 下划线（**可点性靠 hover 揭示**，默认不抢注意力）。
4. 失败色只在 `status.error`；取消用 `faint`（不是 danger）——**"被取消"不是"出错了"**。

### 3.4 一整轮可以折成一行

`…js @13626`（英文）/ 中文对应同键：

```
fold:{ worked:"Worked {duration}", workedUnknown:"Work details" }
turnFiles:{ titleOne:"{number} file changed", titleOther:"{number} files changed",
            more:"{number} more files", showLess:"Show less",
            rebuilding:"Loading this turn's changes…",
            diffUnavailable:"This file's changes can't be shown line by line" }
retry:{ chip:"Retried {count} time | Retried {count} times",
        attempts:"Full sequence ({count} calls)" }
```

这是 Kimi 与我们差别最大的一处交互：

- 一轮的工具序列可以整体折成**一行 `工作用时 1m 20s`**（不是"3 步 · 收起"）；
- 本轮改了哪些文件是**轮级摘要**（`{n} 个文件已更改`），不是一个文件一条；
- 重试**不产生新行**，只在原行上加一个 `已重试 {count} 次` 的 chip，展开才看全部尝试（`完整序列（{count} 次调用）`）。

### 3.5 空态：品牌 + 一句话 + 输入框（没有建议卡片阵）

`main…css` 空态段：

```css
.empty-hint-title { font-size: calc(var(--ui-font-size) + 16px); font-weight:600 }  /* 30px */
.empty-logo       { width: min(304px, 62vw) }
.empty-hint       { display:flex; flex-direction:column; align-items:center; gap:8px }
```

结构是：**居中 logo（≤304px）+ 标题（+16px，600）+ 一行说明 + 输入框就是同一个 composer**。没有三张建议卡、没有"功能卖点"。输入框在空态里**不复制**，就是底部那个。

### 3.6 加载/运行/重试/中断

| 状态 | 文案 | 证据 |
|---|---|---|
| 开始 | `正在创建对话…` / `请求中…` / `工作中…` | `…js @109482` 附近 |
| 模型重试 | `模型请求失败，正在重试（第 {n}/{max} 次）…` | 同上 |
| 插话 | `正在发送引导消息…` / `等待上一步完成，然后插入你的输入` / `已插入，继续` | 同上 |
| 上下文压缩 | `正在压缩上下文…` / `上下文已压缩` / `上下文已自动压缩（{before} → {after} tokens）` | 同上 |
| 撤销 | `撤销`（tooltip `撤销消息`）；确认句 `这会从对话上下文中移除这条消息及之后的所有消息，并把本条文本放回输入框。文件和代码改动不受影响。`；完成 `已撤销，消息已回到输入框` | 同上 |
| 手动停止 | `人工停止`（`turnInterrupted`） | 同上 |

**撤销的确认句**是本节最值得抄的一条：一句话讲清"删的是什么、不删什么、东西去哪了"。

### 3.7 会话内搜索

`搜索对话…` / `{current}/{total} 结果`（超出上限写 `{current}/{total}+`）/ `上一个匹配` / `下一个匹配` / `没有结果` / `关闭搜索`；快捷键 `Ctrl/Cmd+F` 固定占用（`…js @155418` 的 `reservedFind`）。

---

## 4. 审批与权限

### 4.1 审批卡：位置与骨架

`main…css @516735`（作用域 `data-v-44793db9`）：

```css
.appr { display:flex; flex-direction:column;
        max-height: calc(var(--app-height,100dvh) - var(--dock-card-top-clearance));
        margin: 8px 0;
        background: var(--color-surface-raised);
        border: var(--p-hairline) solid var(--color-line);   /* 0.5px 发丝线 */
        border-radius: var(--radius-2xl);                    /* 20px */
        box-shadow: var(--shadow-…) }
.appr.minimized:hover { background: var(--color-hover) }      /* 收起态整条可点 */
.ah   { display:flex; align-items:center; gap:6px; padding:16px 16px 0 }
.adot { width:14px; height:14px }                             /* 6px 圆点，attention 色 */
.akind{ font-size: var(--text-lg); font-weight: var(--weight-medium); white-space:nowrap }
.apeek{ font: var(--content-font-size)/1.571 var(--font-mono); color: var(--color-text-muted) }
.ab   { padding: 8px 16px 0 }                                  /* 正文区 */
.af   { display:flex; align-items:center; gap:10px; margin-top:10px; padding:0 16px 16px }
.abtns{ display:flex; justify-content:flex-end; gap:8px; width:100% }
.abtns > .asession { margin-right: auto }                      /* 会话级选项推到最左 */
```

**骨架结论（可直接照做）**：

```
┌──────────────────────────────────────────────┐
│ ●  写入文件？          <命令预览>   [⌃][—]     │ ← 头：6px 琥珀点 + 问句16 + mono 预览 + 收起/最小化
│                                              │
│ <正文：命令块 / diff / 字段 / todo / plan>    │ ← 体：8px 16px，可滚，顶部有渐隐缝
│                                              │
│ [本会话内批准]              [拒绝] [批准]      │ ← 脚：会话级靠左，拒绝/批准靠右
└──────────────────────────────────────────────┘
```

- 加粗的不是边框，是**问句（16px）**；边框只有 0.5px 发丝线。
- `⌃/—` 是**最小化**，收起后只剩一行（`akind` 或 `apeek`），整条可点展开（`.appr.minimized .ah.clickable{cursor:pointer}`）。
- 危险操作有独立一行：`.shell-danger{color:danger; background:danger-soft; border-radius:8px; padding:8px 12px}`。
- 底部：`.abtns` 右对齐，**唯一左对齐的是"本会话内批准"**（`margin-right:auto`）——用对齐位置表达"这是作用域选项，不是第二个主按钮"。这是整份文档里最值得直接借的一条版面法。

### 4.2 文案：问句 + 三档选项 + 拒绝理由

`…js @124870`（中文，逐字）：

```
title: 运行命令? / 应用修改? / 写入文件? / 文件操作? / 抓取 URL? / 搜索? /
       调用? / 更新 todo? / 按这份 plan 开始实现? / 批准操作? / 浏览器操作
allowOp: 允许 Kimi Code {verb} {name}          /* verb ∈ 读取/搜索/查找/编辑/写入/删除 */
danger:  危险: {detail}
approve: 批准
approveSession: 本会话内批准
reject:  拒绝
feedback: 反馈
feedbackPlaceholder: 说明拒绝原因…
feedbackSubmit: 提交并拒绝
approvePlan: 批准 plan / revise: 修改 / rejectAndExit: 拒绝并退出
expandPlan: 放大 / collapsePlan: 还原
```

英文对应 `@32602`。可借的四条：

1. **标题是一个问句，不是名词短语**（`运行命令?` 而不是"命令执行审批"）。
2. **允许动作写成一句可读的话**：`允许 Kimi Code 写入 项目笔记.md`——动词表是枚举的（读/搜/查/编辑/写/删），不是模型自由生成。
3. **三档 = 批准 / 本会话内批准 / 拒绝**，拒绝还能带理由（反馈 + 提交并拒绝）。
4. **plan 审批是四选**：批准 / 修改 / 拒绝并退出 / 放大——计划类操作需要"先看全再决定"。

### 4.3 权限档位：三档 + 每个档一句后果

`…js @10283`（英文原文，中文同键）：

| 档 | 英文 | 说明（逐字） |
|---|---|---|
| Always Ask | 手动 | `Auto-read only; everything else needs your approval first` |
| Never Ask | 自动 | `Everything runs and is decided automatically; only plans in Plan mode wait for your review` |
| Ask When Needed | 智能 | `Routine edits and commands run automatically; risky actions, questions, and plans still ask` |

> 注意：这三个英文字面与语义看起来是错位的（"Never Ask"挂在"全自动"上）。这是**原文如此**，不是笔误抄错。可借的是**结构**：每档都给一句"这一档会替我自动做什么、什么还会问我"，而不是只给档名。

### 4.4 权限控件的形态（视觉可借、位置不可借）

`main…css`（作用域 `data-v-76d4f48a`）：

```css
.perm-pill, .model-pill { height: var(--composer-control-size) /* 32px */;
    padding: 0 12px; border: 0.5px solid transparent; border-radius: 999px;
    background: transparent; font-size: 13px; font-weight: 500 }
.perm-pill:hover:after { opacity:1 }                 /* 悬停是伪元素叠一层 color-hover 3% */
.perm-pill.open { background: var(--color-accent-soft) }
.perm-pill.perm-manual { color: var(--dim) }
.perm-pill.perm-yolo   { color: var(--color-warning) }
.perm-pill.perm-auto   { color: var(--color-danger) }   /* 最宽档用危险色 */
.perm-dropdown { position:absolute; bottom: calc(100% + 4px); left: var(--composer-control-inset);
    min-width:220px; max-width: calc(100vw - 32px); padding:4px; gap:1px }
```

三条可借、一条不可借：

- ✅ **药丸 32px、透明底、0.5px 透明边、悬停叠 3% 墨**——"可点"由 hover 揭示，不靠常驻边框（我们现在每个选择器都像输入框）。
- ✅ **打开态 = accent-soft 底**（唯一的状态色），不是加边框。
- ✅ **档位越高、颜色越危险**（手动=dim，智能=warning，自动=danger）——用颜色表达"放开程度"，而不是用更多文字。
- ❌ **位置**：Kimi 把权限/模型/计划/swarm 全部塞在输入卡底部一行。我们 11-20 已裁决"顶栏拥有工作区/模型/权限、输入区只留附件/正文/发送"。**这条不抄**（理由见 §9.1），但药丸的视觉语法可以整体搬到顶栏。

### 4.5 项目信任：审批之外的第二道门

`…js @109482`（逐字）：

```
title: 信任此项目
desc:  信任前，你无法向此项目发送消息，其中的 Agent 说明与 MCP 配置等项目级配置也不会加载。
       这些文件可以指示 Kimi 执行命令，请仅信任来源可靠的项目。
       信任后，工具调用仍会按你的权限设置逐个请求批准；信任会被记住，之后的配置变更同样生效。
trustAction: 信任此项目   rejectAction: 拒绝
```

这是"一次性、项目级、和逐条审批叠加"的授权层。**它明确写了"信任 ≠ 免审"**，防止用户误以为信任等于全放开。我们产品当前只有顶栏档位一个层级，不需要照搬，但**"信任不豁免逐条审批"这句话的结构**值得记住。

### 4.6 键盘路径（审批相关）

| 键 | 语义 | 证据 |
|---|---|---|
| `Esc` | 关闭最上层（搜索/设置/页面），第二次 Esc 才中断运行 | `再按一次 Esc 中断`（`…js @115166`） |
| `Esc`（提问内） | 放弃回答（`dismiss:"放弃"`） | `…js @125104` |
| `↑ ↓` + `Enter` | 提问选项导航/确认（`hint:"↑↓ 选择 · Enter …"`） | 同上 |
| 数字键 `1 2 3` | plan 审批的四选项（`.popt-key` 20×20 圆角 6 的键帽） | `main…css` 审批段 |
| `Ctrl/Cmd + F` | 会话内搜索（固定占用，不可重绑） | `…js @155418` |
| `Ctrl/Cmd + S` | **插话**（steer，固定占用，不可重绑） | 同上（`reservedSteer`） |

> 审批卡本身有没有专属快捷键：**未确认**（CSS 里有 `.popt-key` 键帽，说明 plan 选项支持数字键；普通审批的 Y/N 未在文案表里找到）。

---

## 5. 模型与工作区

### 5.1 模型选择器：药丸 + 弹出面板（不是设置页里的表单）

`…js @30669`（英文标题）/ `@123515`（中文）：

| 元素 | 中文文案 | 说明 |
|---|---|---|
| 面板标题 | `切换模型` | 一个独立面板，不是下拉列表 |
| 页签 | `全部` + 各 `模型提供商` | **按供应商分页** |
| 搜索 | `搜索模型或提供商…` / `清除搜索` ||
| 行内信息 | `{size} ctx`（如 `128k ctx`）+ 能力：`图片输入`/`视频输入`/`工具调用`/`思考`/`始终思考` | **同名模型靠"上下文 + 能力 + 供应商页签"三重区分** |
| 收藏 | `添加到收藏` / `取消收藏`；顶部 `Starred` 区 + `More models…` ||
| 空态 | `暂无可用模型` / `无匹配模型` / `暂无可用模型列表` ||
| 键盘 | `导航` / `选择` / `关闭` ||

### 5.2 换模型会失效缓存 —— 显式三选

`…js @123515` 附近（逐字）：

```
switchConfirmTitle: 确认切换模型？
switchConfirmNew:     新建会话        desc: 无额外消耗 · 新任务首选
switchConfirmCompact: 压缩后继续      desc: 继续当前会话，成本更低、效果更好
switchConfirmContinue: 直接继续(?)    （第三条的文案在压缩产物里被截断，未完整取到）
cacheNote: 注意：切换模型或思考强度会使现有提示缓存失效。为避免额外的 token 开销，请新建对话。
```

**这是最值得抄的一条交互**：换模型不是"点一下就换"，而是一次有代价的决策，用**三选一 + 每条一句代价**交代清楚。它把"成本"从隐藏知识变成一次可读的选择。

### 5.3 供应商页（设置里的模型页）

`…js @26248`（英文原文，字段齐）：

| 分组/字段 | 键 | 中文 |
|---|---|---|
| 分组 | `groupManaged` / `groupCustom` | `Kimi 订阅` / `自定义供应商` |
| 添加 | `addProvider` / `added` | `添加供应商` / `供应商已添加` |
| 名称 | `fieldId` / `idInvalid` | `名称`；校验：`名称需以字母或数字开头，只能包含字母、数字、"-"、"_" 和空格` |
| 协议 | `fieldType` + `types` | `API 协议`：`Kimi / OpenAI / OpenAI Responses / Anthropic / Google GenAI / Vertex AI`（**6 种**） |
| 密钥 | `fieldApiKey` / `apiKeyManaged` / `apiKeySet` / `showApiKey` | `API Key`；OAuth 登录时显示 `已通过 OAuth 登录`；已存时 `已设置 — 输入新密钥以替换` |
| 地址 | `fieldBaseUrl` / `baseUrlPlaceholder` | `Base URL`，占位 `https://api.example.com/v1` |
| 模型表 | `fieldModels` / `colModelId` / `colContext` / `colDisplayName` / `addModel` / `removeModel` | `模型`：模型 ID / 上下文 / 显示名（显示名可空） |
| 默认 | `fieldDefaultModel` | `默认模型` |
| 保存 | `save` / `saved` | `保存` / `供应商已保存` |
| 删除 | `deleteProvider` / `deleteConfirm` | `删除 {id} 及其 {count} 个模型？` |
| 待配置 | `pendingConfig` | `待配置`（新增但没填完的连接有独立状态） |

### 5.4 自动发现模型：按钮 + 六类错误各一句

`…js @123515` 附近（逐字）：

```
fetchModels.button: 获取模型列表
  done:      已更新模型表（新增 {count} 个模型）
  noNew:     远端模型均已存在，无需更新
  empty:     该端点未返回任何模型
  unsupportedType: Vertex AI 不支持拉取模型列表
  error.auth:    认证失败，请检查 API Key
  error.notFound: 未找到模型列表端点，请检查 Base URL
  error.network:  请求失败，请检查网络或 Base URL 是否可达
  error.timeout:  请求超时，请稍后重试
  error.parse:    响应格式无法识别
  error.http:     请求失败（HTTP {status}）
```

可借的三条：

1. **发现是按钮触发的，且"打开页面自动发现"在 Kimi 这里也没有**——所以我们的模型页缺自动发现，不是"落后于 Kimi"，是"连 Kimi 都没做"。这条要按我们自己的成本判断，不要挂在"对标"上。
2. **每类失败都指向用户下一步动作**（检查 Key / 检查 URL / 稍后重试 / 该协议不支持），不出现"未知错误"。
3. **`noNew` / `empty` 是两个不同的成功态**：没有新模型 ≠ 端点没模型。

### 5.5 工作区/项目

`…js @109482`（逐字）：

```
addTitle: 添加项目   pathLabel: 路径   pathPlaceholder: /项目的绝对路径
add: 添加   cancel: 取消   up: 上一级   browsing: 加载中…
searchPlaceholder: 在此目录下模糊搜索…   noSubfolders: 此处没有子文件夹
browseHint: 点击文件夹进入，再点"打开此文件夹"将其添加为项目。
openThisFolder: 打开此文件夹   selectThisFolder: 选择此文件夹   addSelected: 添加所选（{n}）
addFailed: 无法打开此文件夹，请检查路径后重试。
requiredTitle: 请先选择工作空间   requiredMessage: 发送消息前，需要先选择一个文件夹作为工作区。
dialog.nameLabel: 项目名称   dialog.dirsLabel: 源文件夹   primaryBadge: 主要
dialog.duplicateDir: 源文件夹「{directory}」已添加，请删除重复项后重试
importProjectConfig: 从主目录导入配置（Tooltip 写了 `.kimi-code/local.toml`）
```

可借：

- **工作区 = 可命名的对象（项目）**，不是一个路径字符串：有名字、有"主要"标记、可以挂多个源文件夹。
- **没有工作区时发送会被拦下，并给一句解释 + 一个动作**（`请先选择工作空间` + `打开此文件夹`），不是把发送按钮灰掉不说原因。
- 目录选择器是**页内浮层**（可搜索、可上一级、可"直接输入绝对路径"），不是系统原生对话框；系统原生入口另有快捷键（`openFolder: 通过系统原生选择器添加工作目录`）。

> 我们已裁决工作区走系统 `QFileDialog` + 可编辑路径 + CAS 提交（`workspace_menu.py:36-135`）。这条**不改**；可借的是"没有工作区时发送给出解释+动作"和"重复目录显式报错"两句文案。

---

## 6. 设置

### 6.1 分组：一个面 + 发丝线，不是一堆卡片

`main…css @578389`：

```css
.settings-group { overflow:hidden; border-radius: var(--radius-xl) /*16px*/;
                  background: var(--color-surface) /*#f5f5f5，不是白*/ }
.settings-group > .row { min-height: 52px; padding: 16px;
                         border-top: 0.5px solid var(--color-line) }
.settings-group > .row:first-child { border-top: none }
```

要点：
- 分组**没有描边、没有阴影**，靠 `surface`(#f5f5f5) 与 `bg`(#fff) 的**底色差**成形；
- 行与行之间只有 **0.5px 发丝线**；
- 行高 **52px**、内距 16px，是给"标题 + 一句说明 + 右侧控件"三件套用的；
- 左导航 **184px** 竖列 + 自己的 header（`settings-tabs`/`settings-tabs-header`）。

对照我们现在：白底 + `1px #E6E8EC` + 8px 圆角 + 卡与卡之间 16px。**差别不在颜色，在"卡片边界"这件事本身**：Kimi 的页面只有 2 层（页底 / 分组底），我们的页面每张卡都在画边界，于是页面被切成 10 个同等重要的矩形。

### 6.2 保存语义：偏好即时、连接显式

| 类型 | 语义 | 证据 |
|---|---|---|
| 开关/下拉（偏好） | **即时生效，没有保存按钮**；说明里写清作用域（`仅对之后新建的会话生效`） | `…js @144738`（`notifyUserHint`/`defaultPermissionHint`） |
| 供应商/密钥 | **显式保存 + 回执**（`保存` → `供应商已保存`） | `…js @26248` |
| 需要重启才生效 | 弹一句确认，给 `立即重启` / 取消 | `nativeTitleBarRestartTitle/Message/Confirm` |

三条规则可直接用："即时项不画按钮；需要落盘的项才给按钮并给回执；需要重启的项先问再重启"。

### 6.3 控件形态

- 开关：`36×20`（`--icon-button-sm` 26 只是图标按钮，开关另有尺寸），开态用 `--color-accent`。
- 下拉：`height:32px; border-radius:8px`（与输入框同一套）。
- 危险项：`删除` 用 danger 文字色，确认弹层里给 `永久删除` 这样不可逆的词。
- 空态：`empty-config { font-size: 13px; color: muted; padding: 4px 0 }`——**一句灰字，不画插画、不放按钮阵**。

### 6.4 快捷键设置：可重绑 + 冲突检测

`…js @155418`：`搜索快捷键` / `未分配` / `编辑快捷键` / `恢复默认` / `全部恢复默认` / `按下新的快捷键…` / `该按键组合不能用作快捷键` / `该按键组合无法注册为系统级快捷键` / `该快捷键已被系统占用` / `已被「{action}」占用` / `系统菜单已占用该快捷键` / `对话搜索固定快捷键（Ctrl/Cmd+F），不可占用` / `steer 固定快捷键（Ctrl/Cmd+S），不可占用`。

可借：**"固定占用"要在设置里明写**，否则用户改键后才发现快捷键打架。

---

## 7. 视觉令牌（完整数值）

以下全部出自 `style-BCua_rBX.css`，偏移见括号。这是唯一一套"可以直接抄数值"的东西。

### 7.1 颜色（亮色根块 @9641；暗色重映射 @26055）

| 语义 | 亮 | 暗 | 用在哪 |
|---|---|---|---|
| `--color-bg` | `#ffffff` | `#121212` | 页面底 |
| `--color-surface` | `#f5f5f5` | `#1f1f1f` | 分组/输入卡底 |
| `--color-surface-raised` | `#ffffff` | `#292929` | 审批卡、抬升面 |
| `--color-surface-sunken` | `#f5f5f5` | `#121212` | 凹陷面 |
| `--color-sidebar-bg` | `#f9fbfc` | `#0d0d0d` | 侧栏 |
| `--color-user-bubble-bg` | `#f5f5f5` | `#292929` | 用户气泡（**与 surface 同值**） |
| `--color-text` | `rgba(0,0,0,.9)` | `rgba(255,255,255,.84)` | 正文 |
| `--color-text-muted` | `rgba(0,0,0,.6)` | `rgba(255,255,255,.56)` | 参数/说明 |
| `--color-text-faint` | `rgba(0,0,0,.45)` | `rgba(255,255,255,.42)` | 元信息/取消态 |
| `--color-text-quaternary` | `rgba(0,0,0,.3)` | `rgba(255,255,255,.26)` | 最弱 |
| `--color-line` | `rgba(0,0,0,.2)` | `rgba(255,255,255,.18)` | 发丝线 |
| `--color-line-strong` | `rgba(0,0,0,.24)` | `rgba(255,255,255,.26)` | 强分隔 |
| `--color-hover` | `rgba(0,0,0,.03)` | `rgba(255,255,255,.05)` | 悬停叠层 |
| `--color-selected` | `rgba(0,0,0,.05)` | `rgba(255,255,255,.1)` | 选中底 |
| `--color-accent` | `#1783ff` | `#1a88ff` | 唯一强调 |
| `--color-accent-hover` | `#167ff7` | `#258eff` | |
| `--color-accent-soft` | `#e8f3ff` | `rgba(26,136,255,.1)` | 打开态底 |
| `--color-accent-bd` | `rgba(23,131,255,.25)` | `rgba(26,136,255,.28)` | 强调边 |
| `--color-success` | `#0e7a38` | `#3fb950` | |
| `--color-warning` | `#a9610a` | `#d29922` | |
| `--color-danger` | `#c0392b` | `#f85149` | |
| `--color-attention` | `#ff9f0a` | （继承） | **审批卡的 6px 点** |
| `--color-diff-add-fg` / `-bg` | `#16c456` / 10% | `#3fb950` / 14% | diff |

**关键观察**：整套"灰度"不是 8 个灰值，而是**一个墨色 + 四档透明度**（.9/.6/.45/.3 → 暗色 .84/.56/.42/.26）。所以改主题只需要改一处墨色，不会出现"某个灰忘了换"。

### 7.2 字号与行高（@21277 / @21464）

```css
--ui-t0: min(20px+shift,24)  --ui-t1: min(18px+shift,22)  --ui-t2: 16+shift
--ui-b1: 15+shift  --ui-b2: 14+shift  --ui-c1: 12+shift  --ui-c2: 10+shift
--text-2xs: calc(--ui-c1 - 1px) = 11
--text-xs: 12   --text-sm: 13   --text-base: 14
--text-lg: --ui-t2 = 16   --text-xl: --ui-t1   --text-2xl: --ui-t0
--leading-solid:1  --tight:1.25  --caption:1.4  --normal:1.5  --prose:1.6  --relaxed:1.7
--weight-regular:400  --caption:450  --option-label:475  --medium:500
--weight-ui-strong:525  --section-label:600  --semibold:700
--markdown-body-line-height: 20/14 = 1.428
```

**要点**：
- 字号是**7 档**（11/12/13/14/15/16/20→22→24 封顶），而且**14 是正文、13 是 UI**——两者只差 1px，区分靠**语境与行高**（正文 1.6，UI 行 1.25）。
- 字重有 **450 / 475 / 525** 三档"半档"——这是 Kimi 排版"不靠加粗也能分层"的关键：标题用 525 而不是 700。
- 行高有 **6 档**，正文用 1.6（prose），UI 行用 1.25（tight）。
- 有一个 `--ui-shift: calc(var(--base-font,14px) - 14px)`：**所有字号都是"基准 + 用户字号偏移"**，字号设置整体缩放，不是逐项改。`index.html` 里 `data-font-scale ∈ {small,medium,large,xlarge}` → 12/14/16/18 基准。

### 7.3 间距与几何（@11954 / @23389 / @23510）

```css
--space-05:2  --space-1:4  --space-1-5:6  --space-2:8  --space-3:12
--space-4:16 --space-5:20 --space-6:24     --space-8:32
--p-hairline: 0.5px     (>=1.1dppx 时变 1px，@4175 附近)
--p-ic-sm:14 --p-ic-md:16 --p-ic-lg:20 --p-ic-dock:18 --p-empty-ico:28
--icon-button-sm:26 --icon-button-xs:20 --touch-target-min:44
--p-sidebar-w:264 --p-content-max:760 --p-content-wide:920 --p-table-cell-max:700
--p-bubble-max:78% --p-slash-menu-h:228 --p-mention-menu-h:296
--panel-head-h:48 --panel-tab-h:28 --file-tree-row-h:28
--p-bp-sm:640 --p-bp-md:980
```

**三条硬纪律**：

1. 间距是 **8 档**（2/4/6/8/12/16/20/24/32），不是任意值。
2. **发丝线是 0.5px，并在 ≥1.1 DPR 时变成 1px**——高分屏上"线更细"是刻意的，不是 bug。
3. 内容列 760、表格单元 700、侧栏 264、面板头 48，全部是常量。

### 7.4 圆角（@15738 附近）

```css
--radius-xs:4  --radius-sm:6  --radius-md:8  --radius-lg:12
--radius-xl:16 --radius-2xl:20 --radius-full:999
--radius-window:14
--radius-composer:32          /* 输入卡是"胶囊" */
--radius-menu-item: calc(--radius-lg - --menu-pad(3.5) - --p-hairline)
--radius-select-option / --radius-dropdown-row: 同类派生
--corner-shape-composer: superellipse(1.5)   /* 超椭圆，不是正圆角 */
```

**派生圆角**这一招值得学：菜单项圆角 = 容器圆角 − 内距 − 发丝线，所以**内外圆角同心**，不会出现"大圆角里套小方角"。

### 7.5 阴影（@19278 附近）

```css
--shadow-xs: 0 1px 2px rgba(16,24,40,.04)
--shadow-sm: 0 1px 2px .05 / 0 1px 3px .06
--shadow-md: 0 4px 12px .07 / 0 2px 4px .05
--shadow-lg: 0 12px 32px .12 / 0 4px 10px .08
--shadow-xl: 0 24px 64px .18 / 0 8px 20px .10
--shadow-menu: 三层，最大 18px，alpha ≤ .04
--shadow-input: 0 5px 16px -4px rgba(0,0,0,.07)
--shadow-send: 0 7px 16px -13px rgba(0,0,0,.38), 0 1px 2px .07
--p-focus-ring: 0 0 0 3px var(--color-accent-soft)
--p-focus-ring-strong: 上面 + 0 0 0 1px var(--color-accent)
```

**阴影 alpha 全部 ≤ .18，且每级都是两层**（近处紧阴影 + 远处散阴影）。**焦点环是 3px 的 accent-soft**（不是蓝色实线）——所以聚焦不刺眼，但一定看得见。

### 7.6 动效（@19278 附近）

```css
--ease-out: cubic-bezier(.16, 1, .3, 1)      /* 主缓动，几乎无回弹 */
--ease-in-out: cubic-bezier(.4, 0, .2, 1)
--duration-fast:.12s  --duration-base:.16s  --duration-slow:.26s
--duration-hover-intent:.25s --duration-tooltip:.3s
--duration-spin:.7s  --duration-flash:1.2s
--motion-panel-shift:2px  --motion-panel-scale:.97
```

**只有 3 个常用时长**（120/160/260ms）。展开用 slow(260)，悬停用 fast(120)，状态切换用 base(160)。没有 400ms 以上的动画。

### 7.7 字体栈

```css
--font-ui-system: -apple-system, BlinkMacSystemFont, "Segoe UI Variable Text", "Segoe UI",
  system-ui, "Ubuntu Sans", Ubuntu, "Adwaita Sans", Cantarell, "Noto Sans",
  "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei UI", "Microsoft YaHei",
  "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei", sans-serif, …
--font-ui: var(--user-font-ui, -apple-system), var(--font-ui-system)
--font-mono-system: ui-monospace, "SF Mono", SFMono-Regular, Menlo, "Cascadia Mono", Consolas, monospace
```

另外它自带两套可选字体（`index.html` 的 `fpKimi`）：`Schibsted Grotesk Variable` + `Noto Sans SC Variable`（UI/转录），`JetBrains Mono Variable`（代码/终端）。**这解释了它"看起来不像系统字体"的原因，但那是下载字体，我们不能引入**（见 §9.5）。

### 7.8 图标

- 尺寸阶：14 / 16 / 18 / 20 / 28（空态）。
- 图标按钮盒：`26px`（sm）/ `20px`（xs），**视觉尺寸比盒子小 6–10px**，为点击留白。
- 组件级证据：`.ui-action-card__title{font-size:16;font-weight:500}` + `__hint{font-size:13}`——图标 + 两行文字的行结构。
- 触控：`--touch-target-min:44px`，且 `.send/.stop/.attach-btn:before{inset:-6px}` 把 32px 视觉按钮扩到 44px 热区（**视觉不变、热区变大**，这条技巧我们必须用）。

---

## 8. 文案纪律

### 8.1 量：按钮 ≤5 字，说明 ≤2 行

| 类型 | 长度实例 | 证据 |
|---|---|---|
| 按钮 | `批准` `拒绝` `反馈` `保存` `取消` `关闭` `重试` `恢复` `添加` `移除` | 全篇 i18n |
| 问句 | `运行命令?` `写入文件?` `应用修改?` | `@124870` |
| 行内说明 | `只影响之后新建的会话` `仅对之后新建的会话生效` `稍后重试` | `@144738` |
| 空态 | `暂无可用模型` `还没有进行中的会话` `此处没有子文件夹` | 全篇 |
| 错误 | `认证失败，请检查 API Key` `请求超时，请稍后重试` | `@123515` |
| 长说明（唯一允许长的地方） | 删除确认、信任项目、撤销确认 | `@105498` / `@109482` |

### 8.2 语气：陈述 + 下一步，不用感叹号，不用"请稍候"以外的客套

- 错误一律"**现象 + 你该查什么**"两段式：`认证失败，请检查 API Key`、`未找到模型列表端点，请检查 Base URL`、`无法打开此文件夹，请检查路径后重试`。
- 状态用**动词进行时**：`正在创建对话…` / `正在压缩上下文…` / `正在发送引导消息…`。
- 中断不叫失败：`人工停止`。
- 允许"不显示"：`首次出现的细则之后就不显示`（审批细则）、`<20% 才显示`（用量，见别家调研）。

### 8.3 结构：一个动作一个词，跨页面复用同一个词

- "批准/本会话内批准/拒绝"只出现在审批；"保存/已保存"只出现在连接；
- "待授权/待回答"是会话状态词，**不**用在按钮上；
- 同一个对象在列表、详情、错误里叫同一个名字（`项目` 不叫 `工作空间`——它俩各用一个：`请先选择工作空间` 是唯一例外，出现在拦截句里）。

> 这条我们做不到照抄：我们的中文已经有"工作区/工作空间/目录"三种叫法。方案 §6 会钉死一个词。

---

## 9. 做得好但不适合肥鱼的部分

| # | Kimi 的做法 | 为什么不能照抄 | 我们怎么办 |
|---|---|---|---|
| 9.1 | 权限/模型/计划/swarm 全部塞在**输入卡底部一行** | 我们 11-20 已裁决顶栏拥有工作区/模型/权限，输入区只留附件/正文/发送。移动会重开一场已结束的争论，且 940 宽窗口里输入卡底部放 4 个药丸会挤掉正文宽度 | 沿用顶栏；只借药丸的**视觉语法**（32px、透明底、hover 3%、open=soft） |
| 9.2 | 侧栏 **264px** + 三标签页 + 置顶区 | 我们窗口 940，264 侧栏后内容列只剩 ~620；且我们只有一个工作区、没有"项目"概念 | 侧栏 232，不引入标签页；会话行加"待授权/待回答"状态词 |
| 9.3 | 设置 **11 类** | 它装了浏览器/插件/远程控制三个我们没有的子系统 | 保持已裁决的四类 |
| 9.4 | 阅读列 **760 + 30px 标题字**（`ui-t0` 20→24） | 760 我们已经在用；但 30px 的空态标题在 940×680 里会压过输入区 | 空态标题 22px（我们窗口更小，字号要跟着窗口走） |
| 9.5 | 自带 **Schibsted Grotesk / Noto Sans SC Variable / JetBrains Mono Variable** | 要下载字体、进打包体积、离线首启有闪烁风险 | 只用系统字体（`Microsoft YaHei UI` / `Segoe UI` / `Cascadia Mono` / `Consolas`），不为字形加依赖 |
| 9.6 | **0.5px 发丝线** + `superellipse(1.5)` 输入卡 | Qt QSS 的 `border` 只有整数像素；超椭圆要自绘路径 | 1px 发丝线；输入卡用固定圆角（20），不自绘超椭圆 |
| 9.7 | 内置**浏览器面板**、右侧面板、终端面板 | 我们是桌宠助手，没有这些实体 | 不引入；但"多个并行实体各有状态"这条留给子任务/后台任务 |
| 9.8 | **每轮折成 `工作用时 1m 20s`** 一行 | 我们的用户抱怨过"看不清助手在干什么"（U-10），一轮折一行会让运行中不可见 | 运行中**不折**，完成后才折；折叠行写"做了什么"而不是"用了多久"（方案 §5.4） |
| 9.9 | 无头像（助手正文纯文字） | U-26 明确"保留特色头像，简约≠极简" | 保留 28px 头像，但只在轮首出现一次 |
| 9.10 | **黄色 attention 点**（#ff9f0a） | 引入第四个语义色（我们只有 water/danger/warn） | 用角色状态环 + water/danger 承担；不新增琥珀 |

---

## 10. 对肥鱼助手的可执行借鉴清单（12 条）

优先级：**P0 = 不做就是设计不合格**；P1 = 显著提升；P2 = 有余力再做。风险 = 施工翻车概率。

| # | 借鉴内容 | 落点 | 优先级 | 风险 | 证据 |
|---|---|---|---|---|---|
| 1 | **审批卡版面法**：问句 16px 加粗、0.5px 发丝边、"本会话内批准"靠最左、拒绝/批准靠右、可最小化成一行、危险项独立软底条 | `harness_lane.py::ApprovalCard` | P0 | 中：现有 6 处几何断言按老结构写的 | `main…css @516735`；`…js @124870` |
| 2 | **三档授权**：批准 / 本会话内批准（内存态，不落盘）/ 拒绝（可带理由） | 同上 + `harness_session` trust 键映射 | P0 | 中：我们两个独立 trust 键（exec/write）比 Kimi 单档复杂，映射要写清 | `…js @124870` |
| 3 | **灰度 = 一墨四档透明度**，不搞 8 个灰值 | `theme.py` | P0 | 低 | `style-BCua…css @9641 / @26055` |
| 4 | **字号 7 档 + 半档字重（450/475/525）**，正文 14/1.6、UI 13/1.25 | `theme.py` 字阶常量 + 全部 QSS | P0 | 中：全量 QSS 替换，容易漏 | `style-BCua…css @21277` |
| 5 | **分组 = 一个面 + 发丝线行**，分组本身不画边框 | `settings_visual.qss` | P0 | 中：影响 4 页所有分组 | `main…css @578389` |
| 6 | **列表状态词**「待授权 / 待回答 / 失败」显示在会话行上 | `chrome.py` 侧栏 delegate | P1 | 低 | `…js @110268` |
| 7 | **换模型三选一**（新建会话 / 压缩后继续 / 直接继续）+ 缓存失效说明 | 顶栏模型菜单 → 切换确认 | P1 | 高：涉及会话生命周期，不是纯 UI | `…js @123515` |
| 8 | **工具行缩进由变量算出**（图标槽 + 间距），展开改变行距 | `cards.py` StepBar | P1 | 低 | `main…css @213860` |
| 9 | **视觉 32px 按钮 + `:before{inset:-6px}` 44px 热区** | 输入区附件/发送 | P0 | 低 | `main…css` `.send` 段 |
| 10 | **撤销确认句**：删什么 / 不删什么 / 东西去哪了 | 撤销入口文案 | P1 | 低 | `…js @109482` |
| 11 | **发现模型的失败分类**（认证/端点/网络/超时/解析/HTTP）各一句 + 指向动作 | 模型页自动发现 | P1 | 低（文案层）；中（真跑 `/models`） | `…js @123515` |
| 12 | **焦点环 = 3px accent-soft**，不用实线蓝框 | 全局 QSS `:focus` | P0 | 低 | `style-BCua…css @19278` |

**最容易翻车的一条**是 #7：Kimi 的"压缩后继续"依赖它的上下文压缩是**会话级、可中断、有回执**的操作。我们如果只是把弹窗做出来、后端没有压缩入口，就会变成一个假选项。建议先做文案与入口，后端没就绪前只保留"新建会话 / 直接继续"两选。

---

## 11. 未确认清单（不猜）

| # | 事项 | 为什么没确认 |
|---|---|---|
| 1 | 具体版本号 | 资源里没有版本串 |
| 2 | 审批卡在 DOM 里的确切位置 | 只有 `.appr{margin:8px 0}` 与 `--dock-card-top-clearance` 两个强指向"输入区上方"的证据，没有同级 DOM 结构 |
| 3 | 「本会话内批准」是否跨轮持久、存在哪里 | 只有文案，没有存储代码 |
| 4 | 普通审批是否支持 Y/N 快捷键 | 只确认了 plan 选项有数字键帽；审批按钮的键盘语义未取到 |
| 5 | 模型切换确认的第三个选项原文 | 压缩产物里第三条被截断（`switchConfirmContinue` 只取到键名） |
| 6 | 动效的实际观感与时序 | 未实机运行 |
| 7 | 视觉细节的像素级呈现（截图无法文本抓取） | 全部结论来自 CSS 数值，没看到渲染 |
| 8 | 侧栏在窄窗口下的折叠阈值 | `--p-bp-sm:640` 只说明有断点，未确认侧栏跟不跟 |
| 9 | 设置页 "关于/实验室/插件" 三页的内部结构 | 只读了导航与部分文案，没有逐页读 |
| 10 | 记忆（memory）相关页面 | **本安装包里没有"记忆"分类**，只在别处出现过 memory 字样，未确认是否有独立页面 |

---

*入场提醒：按 `docs/INDEX.md` 规则，本文档入场需登记并互链；本次任务约束为"只写这两份文件"，登记动作留待合并时执行。*
