# AI 对话窗：几何与阅读（原误记为肥鱼助手 UI-1）

> **基线**：`f999d77a`（脏工作树，未提交）
> **分支**：`main`（worktree `D:/dsh-pet-wt-main`）　**日期**：2026-10-29
> **范围**：5 个文件（实现 3、测试 1、工具 2）
> **归属订正（2026-10-29）**：本批实际修改与截图对象均为 `pet/chat/` 的 AI 对话窗，
> **不是 `pet/assistant/` 肥鱼助手，不计入肥鱼助手 UI-1**。代码与测试作为 AI 对话窗
> 独立改进保留；总账已改列，肥鱼助手 UI-1 仍未实施。下文保留的「UI-1」均指这个
> AI 对话窗独立批次，不再指设计文档的肥鱼助手 UI-1。
> **关联**：原误关联 [`ASSISTANT-UI-DESIGN-2026-10-26.md`](ASSISTANT-UI-DESIGN-2026-10-26.md)；
> 该设计的适用范围仅为 `pet/assistant/`。

## 一、核心特性

聊天窗此前没有内容列契约：消息区固定 76px 边距、输入区固定 76px（紧凑布局 22 与 20），
顶栏标题固定 20px，三处各自为政；窗口一拉宽，正文行长跟着无限变长。改后三处共用
**一条内容轴**，正文列上限 720px，宽出来的宽度变成两侧留白。

| # | 能力 | 改前 → 改后（1200×800 实测） |
|---|---|---|
| 1 | 正文列上限 | 无上限（气泡 ≈810px）→ **720px** |
| 2 | 宽窗居中 | 靠左顶死 → 两侧各 **113px** 等宽留白 |
| 3 | 消息/输入同轴 | 76 与 76（紧凑 22 与 20）→ 同一轴，逐像素相等 |
| 4 | 顶栏标题同轴 | 固定 20px（与正文差 93px）→ 与正文左缘对齐 |
| 5 | 用户气泡宽度 | 被 QLabel 换行压到 **141px**、一句 30 字折成 5 行 → 按正文自然宽度取宽，上限 **500px** |
| 6 | 助手正文 | 13px + QSS 里注定无效的 `line-height:1.55` → **15px**，行高 1.65 落到富文本 |

**红线 / 不变量**：`StepBar.lines()`、失败零步骤无假摘要、工具展开状态不被流式刷新重置、
气泡宽度刷新不改变消息顺序与贴底行为、`widgets.py` 结构行预算 2787 不得越线。

## 二、修改文件说明

`git diff --numstat`：

```
pet/chat/widgets.py        115  +105 -19（含注释与空行，净增 86 行）
pet/chat/modern_styles.qss   2    +1 -1
pet/chat/markdown_view.py    7    +5 -2
tests/test_chat_ui_geometry.py  新增（13 条用例）
tools/ui_shot.py / tools/ui_resize_bench.py  新增（视觉与性能探针，不进产品）
```

### `pet/chat/widgets.py`

- 新增模块级常量与唯一真源 `content_side_margin(viewport_width, *, compact)`：
  **先算「装下 720 后两侧各留多少」，再取至少最小边距**。顺序反过来写（紧凑布局直接
  返回 22）会让 860px 窗口拿到 800px 的正文列——窗口明明装得下内容列，却因为侧栏刚
  收成抽屉就把正文拉到上限之外。这条在实现时踩到过，测试
  `test_compact_layout_still_respects_the_content_cap` 钉住。
- 新增 `ChatWindow._apply_content_axis()`：一次性落消息区、输入区、顶栏标题三处边距，
  带早退（三处都已是目标值就不重排），内部再调 `_update_bubble_widths()`。
- `resizeEvent` 里原来分三行硬编码 76/76/20/22 的边距全部换成 `_apply_content_axis()`。
- `eventFilter` 的 viewport `Resize` 钩子从直接调 `_update_bubble_widths` 改为
  `_apply_content_axis`：**viewport 宽度才是内容轴的真源**，侧栏开合会改变它而窗口
  宽度不变，只看窗口宽度会算出错的轴。
- 新增 `MessageBubble.content_width_hint()`：用 `fontMetrics().horizontalAdvance()`
  取最长一行的自然宽度 + QSS 的 12+12 内边距。理由：`QLabel` 开了 `wordWrap` 之后
  水平 `sizeHint` 会退化成「最短词宽」，中文长句可以在任意字间断行，实测一句 30 字
  的话被压成 141px、5 行。用户气泡按此取宽、受 `USER_BUBBLE_MAX_WIDTH` 封顶。
- 初始 `message_horizontal_margin` 从 76 改为 `CONTENT_SIDE_MARGIN`（建窗兜底，
  真实值随第一次 resize 落）。

### `pet/chat/modern_styles.qss`

`QLabel#bubble-body` 的 `font-size` 13 → 15px，并**删掉 `line-height: 1.55`**：Qt 的
QSS 不支持 `line-height`，那一行从来没有生效过，留着只会让人以为行高已经改过了。

### `pet/chat/markdown_view.py`

新增 `_BODY_LINE_HEIGHT = 'line-height:165%;'`，在替换 `<body style>` 时写回。实测
同一段文本 `heightForWidth(680)`：无该样式 **42px** → 加上 **70px**，即 165% 真的被
Qt 富文本引擎吃下去了（`QSS 管不了富文本行高`，这是唯一可行的落点）。

### 测试与工具

- `tests/test_chat_ui_geometry.py`：13 条。宽窗上限、居中、窄窗退最小轴、输入区与
  消息区同轴（宽/紧凑两种）、紧凑布局仍守上限、顶栏标题同轴、用户气泡不碎行、用户
  气泡撞上限、以及 900/1100/1460 三档的参数化上限守卫。
- `tools/ui_shot.py`：真实平台渲染截图（`WA_DontShowOnScreen`，不映射到桌面）。
  用 offscreen QPA 会拿不到系统中文字体，截图全是方块——这一条写进脚本注释。
- `tools/ui_resize_bench.py`：尺寸切换与单次轴计算的耗时探针。

## 三、性能分析

命令：`python tools/ui_resize_bench.py`（12 条消息、4 档尺寸 ×30 轮、Windows /
CPython 3.13 / 同机同负载，主树旧代码与副本新代码各跑一次）

| 指标 | 旧代码 | 新代码 | 结论 |
|---|---:|---:|---|
| 每轮 4 次尺寸切换 p50 | 115.47 ms | **107.22 ms** | −7% |
| 同上 p95 | 124.05 ms | **114.35 ms** | −8% |
| 单次「内容轴 + 气泡重排」p50 | 0.029 ms | **0.004 ms** | −86% |

- **稳态开销**：零。轴计算只在 `resizeEvent` 与 viewport `Resize` 触发，不是每帧、
  不是定时器；早退条件命中时直接 return，不触碰布局。
- **为什么反而更快**：旧代码每次 resize 都对全部气泡无条件重排一次；新代码先比对
  目标边距，三处都已是目标值就不再重排，连续等值 resize（Qt 常见）直接跳过。
- **新增路径成本**：一次 `horizontalAdvance` 遍历（每条用户气泡的文本行数），实测
  包含在单次 0.004ms 里。
- **无新增系统调用 / 网络 / 磁盘 / 线程 / 定时器**。

## 四、实机运行记录

1. `QT_QPA_PLATFORM=offscreen python tools/ui_shot.py .scratch/ui-shots`
   — 三档尺寸实测打印：

   ```
   940x680:  轴边距 32/32   气泡宽 622  viewport 679
   1200x800: 轴边距 113/113 气泡宽 720  viewport 946
   860x580:  轴边距 58/58   气泡宽 721  viewport 837
   ```

2. 真实平台渲染（`WA_DontShowOnScreen`，不进桌面）逐张人眼检查，发现并修掉两个
   问题：① 用户气泡被压成 141px 的碎行（→ `content_width_hint()`）；② 顶栏标题
   与内容轴差 93px（→ 标题也落同一轴）。
3. 聚焦族：`test_chat_ui_geometry` + `test_chat_subsystem` + `test_chat_markdown`
   + `test_architecture` + `test_settings_copy_lint` = **205 passed / 1 skipped**。
4. `ruff check pet tests tools` 绿；`git diff --check` exit 0。
5. 合回主树后重跑同一族：**205 passed / 1 skipped**（与副本一致）。
6. **最终全量**（含本批 13 条新用例）：**13474 passed / 18 skipped / exit 0**
   （45:18，`ui1-full-suite-v4.log`）。与上一版全量 13461 的差值 **+13** 正是本批新增
   用例数，说明没有用例被静默吞掉。

**未验**（如实列出）：

- **非 Windows 平台**：本机只有 Windows，macOS/Linux 的字体度量与 DPI 行为未跑；
  `desktop-pet-ui-style` 要求的 Cocoa 截图无法产出。
- **真实 `QT_SCALE_FACTOR=1.25/1.5`**：本轮只做了逻辑与 offscreen/真实平台渲染，
  高 DPI 下的 1px 对齐与圆角未逐档截图。
- **暗色外观**：QSS 本轮只改字号，未引入新颜色，暗色证据留到 UI-2（气泡与回合结构
  会真正换色板）时一起出。
- **列表悬挂缩进与代码块**（设计 §5.4 余下两条）：本轮**未做**，且已实测出一条
  硬限制——Qt 富文本的列表缩进只有 `-qt-list-indent` 一个旋钮，置 0（想让项目符号
  与段落左缘对齐）后**编号会落到控件外被裁掉**（真实渲染截图确认，`1. 2. 3.` 全部
  消失）；置 1 则是默认的整块右移一级。也就是说「符号与正文同缘的悬挂缩进」在
  `QTextDocument` 的列表实现里做不到，要做只能自绘列表节点。故本条与代码块
  （语言标签 + 复制按钮）一起转入 UI-2，并先写行为测试再自绘。
- **用户气泡配色**（设计 §5.1 浅雾蓝 `#E9EFF8`）：本轮试改后**主动回退**。现状底色
  `#f0f3f8` 已经是浅灰蓝，单改一个 hex 与 `#E9EFF8` 的视觉差几乎不可见，而设计
  真正要的是整套色板（`PRIMARY/INK/PRIMARY_SOFT` 一起换）+ 深墨字 + 暗色分支证据。
  零散改一个值只会让后续对色板时更难对齐，全部并入 UI-2 一次做完。
