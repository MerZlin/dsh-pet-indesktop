# 肥鱼助手令牌决策

> 当前规格自 **2026-12-21（印象工作台）起在产品实施**：`theme.py` 是颜色、字阶、间距与圆角真值，`impression.py` 是事件光影真值。

## Primitive

- 纸面：`PAPER #FBFAF7`、`FIELD #FFFEFB`、`SINK #F3F0EA`。
- 中性：`INK #293247`、`INK_2 #3B4354`、`INK_3 #64635F`、`INK_4 #6B7280`。
- 描边：`LINE #E8E3DA`、`LINE_STRONG #D8D0C3`。
- 品牌：`PRIMARY #315F9F`、`PRIMARY_DEEP #274D84`、`PRIMARY_SOFT #E8EDF2`；品牌位保留 `NAVY #203A64`、`NAVY_TEXT #FFFFFF`、`NAVY_MUTED #DCE7F8`。
- 设置洗色：`SURFACE_HOVER #F5F1EA`、`SURFACE_SELECTED #E8EDF2`、`SURFACE_RULE #ECE6DC`。
- 语义：`SUCCESS #28634F`、`WARN #7A5B22`、`FAIL #A33D43`。
- 间距：`4 8 12 16 24 32 48`。
- 圆角：字段 8、证据/代码 8–12、活动/决策 14、窗口 14、输入 18。设置分组用分隔线，不再统一套圆角灰卡。

## Semantic

- 主蓝只用于主操作、焦点、当前状态与运行中；表面保持暖白与低对比中性。
- 用户消息：`PRIMARY_SOFT` 底 + `INK` 字；助手正文无气泡。
- 工具证据：折叠摘要常显，展开时使用 `SINK` 次级表面；命令、路径、diff、测试输出使用等宽。
- 正文 16px / 400 / 行高约 1.65；标题 18px / 500；空态 28px / 600；辅助 13px；代码 13.5px。
- 中文字体使用 Microsoft YaHei UI / PingFang SC；代码使用 Consolas / Cascadia Mono；不使用中文衬线。
- 失败、等待、完成同时有图形与文字，不只靠颜色。

## Component contracts

- 回合头：32px 软件图标 + 15px 身份 + 13px 当前动作；回答先于过程，步骤落盘不变。
- 空态：180×84 小型叠色印记、28px 标题、真实工作入口与 `/` 键盘提示；装饰不超过这一尺寸。
- 输入框：基础 64px；静息中性描边，聚焦主蓝描边且几何不跳；占位直接提示任务或 `/` 命令。
- 命令候选：真实声明 + 中文说明 + 参数提示；底部常显 `↑↓ 选择 · Tab 补全 · Enter 执行 · Esc 关闭`；命令名等宽。
- 鱼群：角色 + 工作 + 当前动作；摘要为在跑 / 待开始 / 待合入 / 结果待确认，禁止内部代际或回执术语。
- 旁路：`旁路问答 · 只读`，宽窗 304px 右栏，窄窗输入区上方；只显示真实结果、错误、用量与快照归属。
- 模型设置：当前模型名 25px，仅此一处；摘要使用浅色静态纸面，主路径与折叠服务商详情保持不变。
- 品牌栏：固定 96px；会话搜索、列表与结果住在按需 SessionLibrary。
- 设置分类：顶部横向导航，正文列封顶 720px 并居中；组间以留白和细分隔线组织。
- 正文：随窗口增长，上限 760px 或 65–75ch。
- 阴影：只用于窗口外壳和真正浮层；消息、会话、设置行无卡片阴影。

## Motion

- 空闲没有任何环境时钟或漂浮动画。
- `ImpressionClock` 只在真实状态变化时启动一次，720ms 内局部提亮并散去，结束后回到确定静态帧并停表。
- 页面、会话库、活动坞使用 120ms opacity-only 过渡；没有几何动画，没有常驻 `QGraphicsEffect`。
- Windows 减少动态 verdict 下，时钟不启动，状态文字、图形和结果仍立即更新。

## 对比度验收

`tests/test_assistant_visual_tokens.py` 与 `tests/test_assistant_overhaul_tokens.py` 持续检查正文与辅助文字对比度；最终视觉验收覆盖 860 / 940 / 1440 与 DPR 1 / 1.25 / 1.5，包含空态、多轮、工具、审批、鱼群、成功、失败、模型页、命令候选与旁路。
