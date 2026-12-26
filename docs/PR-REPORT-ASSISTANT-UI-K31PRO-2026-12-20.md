# 肥鱼助手主对话与模型设置全面优化（2026-12-20）

> **基线**：`D:/dsh-pet-wt-main` 当前脏工作树（保留全部历史未提交改动）
> **范围**：助手主对话、模型设置与统一呈现；不改 Harness 内核、桌宠其他功能或持久化契约
> **证据总入口**：`.scratch/45-release/ui-k31pro-20261220/`

## 一、核心特性

本次实际重排了主对话和模型设置，而非继续换色。主对话以肥鱼回合头、16px 回答和回答后的渐进工作过程为主；模型设置以当前模型为起点，依次进入切换/发现、密钥测试和服务商高级事实。两套主对话草案与两套模型草案先做真实 Qt 对照，选优后实施，见证据目录的 `COMPOSITION-REVIEW.md` 与 `proposals/`。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 肥鱼回合头 | `turn_header.TurnHeader` 复用 32px 软件头像，显示肥鱼身份与真实 `StepBar.activity_text()`；回答优先，无正文时当前动作仍立即可见 |
| 2 | 阅读与输入 | 正文 16px、助手使用完整 760px 内容列、输入区 64px；空态为 80px 头像、28px 标题、15px 说明和真实键盘提示 |
| 3 | 模型主路径 | `CurrentModelSummary` 复用原 `active_title/active_label`，不建第二份模型状态；切换与发现 → 密钥与测试 → 服务商高级折叠 |
| 4 | 高 DPI 与稳定性 | 修复模型密度停初始化、单行输入取整撑高、顶栏首字裁切；普通 DPI 顶栏零漂移 |
| 5 | 全面证据 | 最终 57 个场景 ×（DPR 1 / 1.25 / 1.5）共 171 张真实 Windows QPA 图，含技能/MCP/任务记录与长中英文 |

**红线 / 不变量**：未新增用户设置项；未改 CAS、模型发现、密钥保存、权限、审批、步骤原文/工具身份、输出分页、会话生命周期或 Harness 接口。没有 reset、commit、push 或打包。

## 二、修改文件说明

工作树原本就有大量未提交改动。下表的 `git diff --numstat` 是**当前累计 diff**，含前序改动，不能解释为 K3.1 Pro 单批净增；新组件给出现行行数。没有删除文件。

### 实现

| 文件 | 增删 / 规模 | 改动意图 |
|---|---|---|
| `pet/assistant/turn_header.py` | 新增 40 行 | 独立回合身份与当前动作组件，避免把新职责塞回大面板 |
| `pet/assistant/model_overview.py` | 新增 55 行 | 当前模型、连接、密钥事实和切换入口；复用原在用控件 |
| `pet/assistant/cards.py` | 累计 +412 / −371 | 回合头接入、回答优先、过程摘要、16px 正文、头像归回合头；移除装饰轨迹轴 |
| `pet/assistant/ai_settings.py` | 累计 +1148 / −269 | 模型主路径、摘要同步、发现动作固定、可见 Tab 顺序；`showEvent` 同步密度 |
| `pet/assistant/model_list.py` | 累计 +466 / −63 | 获取/添加固定在模型组顶部、次级按钮层级、动作左对齐 |
| `pet/assistant/settings_copy.py` | 累计 +105 / −189 | 用户目标文案：切换与发现、模型目录、访问密钥 |
| `pet/assistant/settings_visual.qss` | 累计 +123 / −48 | 当前模型表面与 22px 唯一大标题、切换按钮全状态 |
| `pet/assistant/assistant_styles.qss` | 累计 +341 / −371 | 回合头、过程带、用户浅蓝气泡、正文/输入/空态字级 |
| `pet/assistant/theme.py` | 累计 +171 / −108 | 16px 正文、760px 正文列、64px 输入区、80px 空态头像、32px 回合头像；清掉死轨迹令牌 |
| `pet/assistant/composer_sizing.py` | 工作树未跟踪文件 | 单行与多行统一 `QTextDocument` 基线，消除高 DPI 取整撑高 |
| `pet/assistant/workspace_menu.py` | 累计 +140 / −2 | 只在 DPR>1 时补 2px 光栅余量，普通 DPI 不改变布局 |
| `scripts/render_assistant_ui.py` | 累计 +142 / −106 | 等待模型稳定态、DPR 物理像素与合成、技能/MCP/任务记录、长文本与真实聚焦场景 |

### 测试

| 文件 | 覆盖 |
|---|---|
| `tests/test_assistant_turn_rail.py` | 回合身份、回答优先、流式动作、用户侧无重复回合头（现行 88 行） |
| `tests/test_assistant_overhaul_models.py` | 当前模型真实切换、主路径、Tab、密钥三档无重叠（现行 602 行） |
| `tests/test_assistant_overhaul_conversation.py` | 回答与过程带几何、整行展开（现行 509 行） |
| `tests/test_assistant_panel.py` | 累计 +230 / −124；正文列、空态、输入取整、顶栏光栅余量与零漂移 |
| `tests/test_assistant_visual_tokens.py` | 累计 +150 / −89；内容轴、用户浅蓝气泡、状态图形与 punctuation 区分 |
| `tests/test_assistant_settings_visual_spec.py` | 累计 +98 / −38；模型组序、22px 唯一例外、主路径首屏与高级滚动可达 |
| `tests/test_assistant_static_visual.py` | 累计 +6 / −6；64px 输入区与控件阶梯 |
| `tests/test_assistant_self_drawn_theme.py` | 移除无消费者的轨迹令牌期望 |
| `tests/test_assistant_ui_final_settings_theme.py` | 同上，保持主题清单与运行时一致 |

### 文档与证据

同步 `AGENTS.md`、`.ui-craft/brief.md`、`.ui-craft/tokens.md`、`docs/ASSISTANT-UI-DESIGN-2026-10-26.md`、`docs/BACKLOG.md` 与 `.agents/skills/desktop-pet-ui-style/references/visual-system.md`，防止旧轨迹轴、旧字级和旧模型顺序继续指导后续施工。证据目录保存草案、五轮截图、测试日志、`REVIEW.md`、`RED-GREEN.md` 与性能探针。

## 三、实现要点

- **主对话**：Kimi Code 的真实 `ChatMessage.tsx` 使用稳定身份行和步骤连接关系；本实现保留肥鱼头像，但把正文置于过程之前。过程数据仍由 `StepBar` 持有，折叠只改显示。
- **模型设置**：当前摘要直接复用列表的在用控件，连接/密钥刷新只投影现有事实。高级服务商字段仍是原控件与原写入路径。
- **Qt 密度**：`showEvent` 与 viewport resize 共用 `_sync_model_density`，避免先 resize 后 show 停在初始化几何。
- **高 DPI**：截图按真实 DPR 校验物理尺寸，画布也设置相同 DPR；几何采样换算到物理像素。顶栏只在 DPR>1 时补偿取整，避免普通 DPI 位置漂移。
- **未采用草案**：全工具导轨继续压过回答；三段并排模型卡则在窄窗牺牲长模型名与字段，故均未实施。

## 四、性能分析

**方法**：`QT_QPA_PLATFORM=windows python .scratch/45-release/ui-k31pro-20261220/perf_probe.py`；Windows、Python 3.13.7、PySide6 6.11.2、Microsoft YaHei UI，每项 200 次。完整结果在证据目录 `performance.json`。

| 指标 | 中位 / p95 | 归属 |
|---|---|---|
| 回合头 `set_activity` | 0.0206ms / 0.0247ms | 新摘要刷新；只在步骤或状态变化时触发 |
| 模型摘要 `sync_connection` | 0.0023ms / 0.0025ms | 模型列表或密钥状态变化时触发 |
| 输入区新高度算法（两次文档测量） | 0.1019ms / 0.1332ms | 输入文本或视口宽度变化时触发 |
| 旧公式等价实现（一次文档测量） | 0.0639ms / 0.0958ms | 对照公式 |

新增高度计算的中位绝对增量约 **0.0380ms/次**，没有新增线程、定时器、网络、磁盘、子进程或系统调用。两个摘要组件只持有 Qt 子控件，没有新增事实副本或跨会话缓存；未引入常驻内存池。最终 57 张 Windows 渲染约 30s（DPR 1）、33s（1.25）、37s（1.5），用于检查重排和截图链路，不作为用户启动时延。

## 五、实机运行记录

- 基线：真实 Windows QPA 首轮 51 场景；随后扩至 57 场景。证据依次在 `shots/round-01-baseline/`、`round-02-first-implementation/`、`round-03-refined/`、`round-04-density-fixed/`、`round-05-final/`。
- 高 DPI：`shots/dpi-125/` 与 `shots/dpi-150/` 各 57 张；真实物理尺寸分别如 1175×850（940 档）与 2160×1350（1440 档）。
- 真实聚焦：`chat-composer-focus.png` 由真实显示、激活窗口和 `TabFocusReason` 产生；没有直接写焦点属性。
- 真实后端：`tests/test_assistant_ai_window_entry.py` 覆盖本机 `pet-harness` + 脚本 provider 的“设置保存 → 同一 serve 下一回合变化”；与 Qt 交互合计 `57 passed`，见 `tests-interactions.log`。未发真实外网模型请求。
- 失败路径：模型缺密钥、密钥三档、测试/发现失败重试、长文本 940、860 审批/写确认、错误/取消/恢复均有截图或真实组件断言。
- 环境故障：首次模型基线因固定 100ms 等待早于探测回执而失败；改为等待真实稳定态。pytest 外部自动加载插件缺失后，显式使用 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`，没有安装或修改项目依赖。

## 六、测试与验证

| 门 | 结果 |
|---|---|
| 主对话/模型/设置最终组 | `392 passed in 141.06s`，见 `tests-final-main.log` |
| 视觉/主题/架构组 | `160 passed in 45.96s`，见 `tests-final-support.log`；其中架构测试整组通过 |
| 真实 Harness + Qt 交互 | `57 passed in 13.55s`，见 `tests-interactions.log` |
| Ruff | 触及实现、脚本与测试文件全部通过 |
| 交付纪律与 BACKLOG | `523 passed in 7.39s`（`test_pr_report_discipline.py` + `test_docs_backlog.py`） |
| `git diff --check` | 通过 |
| 全量 `python -m pytest -q` | 未跑；本次是隔离呈现与组件行为修改，未改共享模型、配置迁移、生命周期、线程或打包。长套件未以单进程代替项目分片脚本 |

各组覆盖有交集，不能把数字相加冒充独立全量。

## 七、已知限制与后续

- 未调用真实收费模型或外网 `/models`；真实链路验收使用本机 Harness 与脚本 provider。真实模型表现不在本报告结论内。
- 未翻转 Windows“减少动画”系统设置复验；本批未新增动效，既有 `motion_ms` 路径保留。
- macOS / Linux 未运行；真实 GUI 证据仅指本机 Windows。
- 模型高级折叠区和长会话的极端历史规模未做额外压力测试；长中英文、代码、常用工具链和现有有界窗口已覆盖。

## 八、风险与回滚

本批没有新增配置键、迁移或落盘格式变化。回滚这些呈现文件即可恢复原构图，不会留下数据侧状态。历史脏树必须继续保留，不能用 reset 清理。
