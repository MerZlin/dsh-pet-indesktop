# 肥鱼助手令牌决策

> 目标规格，不代表当前产品已实施。完整角色与验收见 `docs/ASSISTANT-UI-DESIGN-2026-10-26.md`。

## Primitive

- 品牌：`PRIMARY #315F9F`、`PRIMARY_HOVER #274D84`、`PRIMARY_ACTIVE #5070B0`、`PRIMARY_SOFT #E9EFF8`。
- 中性：`CANVAS #F5F6FA`、`SIDEBAR #F2F4F9`、`SURFACE #FCFDFF`、`INK #24304A`、`INK_MUTED #667085`。
- 描边：`BORDER #DDE3EC`、`BORDER_SOFT #E9EDF3`。
- 语义：`SUCCESS #28634F`、`WARN #7A5B22`、`FAIL #A33D43`。
- 间距：`4 8 12 16 24 32 48`。
- 圆角：字段 8、消息/代码 10–12、窗口/对话框 14、抽屉 16。

## Semantic

- 主蓝只用于主操作、焦点和当前轨迹；90%+ 表面保持中性。`PRIMARY_SOFT` 专归**状态**
  （选中 / 悬停 / 焦点 / 当前行）：侧栏「新对话」那一格用白底 + 1px 主蓝描边 + 深主蓝字，否则与
  选中的会话同色，读不出"动作 vs 状态"（2026-11-01 ops5.5 复审尾巴）。
- 用户消息：`PRIMARY_SOFT` 底 + `INK` 字；助手正文无气泡。
- 正文 15px / 400 / 行高 1.65–1.7；标题 18px / 600；空态 24px / 600；辅助 12–13px；代码 12.5px。
- 中文字体明确走 Microsoft YaHei UI / PingFang SC；不使用衬线或文艺字体。
- 失败/等待/完成必须同时有图形与文字，不只靠颜色。

## Component contracts

- 肥鱼轨迹轴：28px 软件图标为轴头，工具/思考为节点，结果起点为终点；不沿长文延伸，不改步骤落盘。
- 输入框：静息 1px 中性描边；聚焦 2px 主蓝；状态并入输入区上沿。
- 侧栏：208px（窄窗 200；窗口设计下限 860，只有这两档，没有更窄的折叠档）；选中浅底，操作 hover/focus 才出现。
- 正文：随窗口增长，上限 720px 或 65–75ch；不固定 600px。
- 阴影：只用于窗口外壳和真正浮层；消息、会话、设置行无卡片阴影。
- 动效：120–160ms，仅状态变化；减少动画时直接终态；不新增每帧动画和整树 QGraphicsEffect。

## 对比度实测（2026-10-26）

- `PRIMARY` / 白：6.43:1。
- `INK` / `PRIMARY_SOFT`：11.38:1；`INK` / `SURFACE`：12.92:1。
- `INK_MUTED` / `SURFACE`：4.89:1。
- `SUCCESS` / `SURFACE`：6.91:1；`WARN` / `SURFACE`：6.16:1；`FAIL` / `SURFACE`：6.24:1。
