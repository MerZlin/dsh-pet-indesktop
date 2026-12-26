# 计划模式接上界面：`/plan`、细头态标、消息流里的计划卡（2026-10-31）

**上一批交付的是内核，界面上一点都看不到、也进不去**——`pet/assistant/plan_mode.py`
的四态状态机、计划产物、只读闸、提示词注入全在，但没有 `/plan`、没有徽标、没有计划卡，
`submit_plan` 交上来的计划只活在磁盘上。本批把它接上：一条命令 + 一枚态标 + 一张卡 +
一句人话的拒绝原因，**新增零个偏好键、零个设置项、零线程、零定时器、零网络**。

* 工作树：`D:/dsh-pet-wt-pipe`（**不是 git 仓库**：增删行数由动手前 `cp` 的基线
  `.scratch/assistant-45-completion/plan-ui-baseline/` 用 `diff -u` 逐行数出来）
* 上一批报告：`docs/PR-REPORT-PLAN-MODE-2026-10-31.md`（§7.2 点名的三处改动）
* 截图与探针：`.scratch/assistant-45-completion/plan-ui-2026-10-31/`、
  `plan-ui-shots.py`、`plan-ui-perf.py`、`plan-ui-construct-ab.py`

---

## 一、修改文件说明

| 文件 | 改了什么 / 为什么 | 增删 |
|---|---|---|
| `pet/assistant/plan_card.py`（**新增**） | 计划模式的两个界面件：`PlanStateBadge`（细头里一行字的态标，`off` 收起、三态互斥）与 `PlanCard`（条目 + 状态 + 目标 + 三个动作）。另外三个纯函数：`badge_text(state)`、`card_visible(snapshot)`、`plan_lines(snapshot)`。**为什么单独一个模块**：`panel.py` 已有 6330 行且没有行预算守卫，而这是自成一体的视觉件（药丸 + 一张卡）；放进面板等于让"改一行卡的排版"要在六千行里找位置。卡自己**不留任何状态**：`render(snapshot)` 每次按快照重画，签名没变就一次控件操作都不做（实测 0.0009 ms），三个动作只发信号，真正的状态变更全在 `plan_mode.approve/revise/void`。 | 350 行（新增文件） |
| `pet/assistant/panel.py` | 接线，四件事：① 细头加那枚态标（`_build_header`，排在能力事实之后、免确认徽标之前）；② 计划模式一节（`plan_state` / `toggle_plan_mode` / `approve_plan` / `revise_plan` / `void_plan` / `_refresh_plan_ui` / `_refresh_plan_badge` / `_refresh_plan_card` / `_drop_plan_card`）；③ 生命周期三处挂钩（`refresh_status`、`_load_session`、`_set_busy(False)` 的收口）；④ 只读期反馈在 `_on_activity` 与 `_split_activity` 里把原因码换成人话。另外 `/plan` 绑进 `_bind_command_handlers`（接线表 11 → 12 条），`_command_plan` 与态标共用 `toggle_plan_mode()`**唯一入口**。`_sync_empty_state` 把计划卡算进"有内容"（一条消息都没有、但磁盘上有一份等批准的计划时卡必须看得见）。 | +259 / −5（6330 → 6584，净 +254） |
| `pet/assistant/commands.py` | 声明表加一条 `plan`（标题「计划模式」、说明「先交方案，你点头了再动手」、中文别名「计划」「规划」、`danger=write`）。位置在 `undo` 之后、`help` 之前：`/help` 永远是清单最后一行。**不加偏好键、不加设置项**——入口就是这条命令与那枚态标。 | +7 / −0（722 → 729） |
| `pet/assistant/plan_mode.py` | 只加**界面侧的一句人话**：`READONLY_STEP_TEXT` + `readable_step(text)`。原因码 `plan_mode_readonly` 由核心侧播报（`pet/chat/agent_progress`）原样落到步骤行上，界面在**上屏与落盘之前**把它换成「计划模式里批准前不动手」。状态机、四态、闸门、注入**一行未改**。为什么不用 `DENIED_TEXT` 那张表：它在 `pet/chat/agent_progress.py`（属另一个批次，本批禁改）；这条替换是**幂等且前向兼容**的——那边补上 `plan_mode_readonly` 之后码就不再出现在行里，本函数原样返回。 | +25 / −0（952 → 977） |
| `pet/assistant/assistant_styles.qss` | 计划模式段：态标（22px 药丸 + 1px 描边 + 三态字色，**无整面色块**）、计划卡（白底 + 1px 细线 + 12px 圆角）、步骤行（12px 编号列 + 14px 正文）、三个描边动作按钮（主操作只用主色描边）。色值全部走既有令牌（`__INK__` / `__INK_MUTED__` / `__PRIMARY__` / `__PRIMARY_DEEP__` / `__PRIMARY_SOFT__` / `__SUCCESS__` / `__BORDER_STRONG__`），圆角只用 `__RADIUS_CARD__` / `__RADIUS_FIELD__` / `__TAG_RADIUS__`，字号 12/14。 | +107 / −0（1505 → 1612） |
| `pet/assistant/slash_palette.py` | `MAX_ROWS` 11 → 12：这一条只是"打个斜杠就能看见几条"的**上限**，与声明表同长才不会把最后一条（`/help`）挤出清单；窗口矮时仍由 `_palette_max_rows` 按可用高度收行。 | +5 / −4（377 → 378） |
| `tests/test_assistant_plan_ui.py`（**新增**） | 11 条用例，钉住五条红线 + 两条纪律（见 §三）。走真链路：`ToolRegistry.run_stream` → `agent_progress` 旁白 → 面板 `_on_activity` → 步骤行；写工具**真的落盘**（批准前断言文件不存在、批准后断言存在）。 | 376 行（新增文件） |
| `tests/test_assistant_slash_commands.py` | 两处**改写**（见下表），一处未删。 | +21 / −4 |
| `docs/PR-REPORT-PLAN-UI-2026-10-31.md` + `docs/INDEX.md` | 本报告与索引登记一行。 | 新增 + 1 行 |

### 既有断言的改写（原文 → 新断言 → 理由）

| 用例 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `test_the_declared_commands_are_exactly_these` | `EXPECTED_NAMES = (… "undo", "help")` | `EXPECTED_NAMES = (… "undo", "plan", "help")` | `/plan` 是 P1-2 新增的命令。断言仍是**逐条全等（含顺序）**，不是放宽；函数名与 docstring 一起改成"十二条"。 |
| `test_prefix_ranks_above_substring_and_subsequence` | `assert names == ["attach", "clear", "task"]` | `assert names == ["attach", "clear", "task", "plan"]` + 新增 `scores["attach"] > scores["clear"]` 与 `scores["clear"] == scores["task"] == scores["plan"]` | `suggest("a")` 多命中一条：`a` 在 `plan` 里是**子串**（与 `clear`/`task` 同分，同档按声明顺序垫底）。新加的两行把这条用例真正想证明的三件事（前缀档更前、三条同档、同档靠声明顺序）钉得比原来更死。 |

`panel.py` 里另有一处**文案**改写（不是断言）：`_bind_command_handlers` 的 docstring
「十一条命令」→「十二条命令」，并注明原因。

### 一分未动的文件（硬约束逐条核对）

- **禁改**：`pet/assistant/task_log.py`、`pet/assistant/settings.py`、
  `pet/chat/agent_write.py`、`pet/chat/fs_directory_ops.py`、`pet/chat/agent_tools.py`
  ——`stat` 的 mtime 都还是本批开工之前（2026-10-28 ~ 10-30）。
  同样未动的还有 `pet/chat/agent_progress.py`、`pet/assistant/turn.py`（**在允许清单里
  但本批不需要动**：闸门、`TurnPlan.plan_mode`、注入上一批已经接好）。
- **骨架行预算**（`tests/test_architecture.py` 唯一真源）：`pet/app.py` 4965/4988、
  `pet/overlay_shell.py` 6792/6792、`pet/chat/widgets.py` 2650/2787、
  `pet/modern_settings_dialog.py` 2687/2690 ——**四个文件一字未动**，`test_architecture.py` 全绿。
- **`pet/assistant/panel.py` 没有行预算守卫**（任务书已注明），本批净 +254 行；
  能拆的都拆到 `plan_card.py` 了（350 行），留在面板里的是纯接线。

---

## 二、性能分析

环境：Windows 11 (10.0.26300)、Python 3.13.7、PySide6、`QT_QPA_PLATFORM=offscreen`
（性能只测代码路径，视觉在 §三 单独用 `windows` 平台）。探针：
`.scratch/assistant-45-completion/plan-ui-perf.py`，原始输出存档
`plan-ui-perf-2026-10-31.json`。**每条样本先热身 5 次**，再取 n 次；

| 路径 | n | 中位 (ms) | p95 (ms) | 最大 (ms) |
|---|---:|---:|---:|---:|
| `plan_mode.state_of()`（只读 state/status） | 200 | 0.3072 | 1.2360 | 5.4785 |
| `plan_mode.snapshot()`（12 步满长，含正文清洗） | 200 | 0.4677 | 0.7297 | 3.2954 |
| `badge.apply_state()` 同一态（幂等命中） | 200 | 0.0058 | 0.0062 | 0.0066 |
| `badge.apply_state()` 换态（含 repolish） | 200 | 0.0708 | 0.0759 | 0.1264 |
| `panel._refresh_plan_badge()`（含一次读盘） | 200 | 0.4457 | 0.7037 | 0.9453 |
| `PlanCard` **首次构建 + 渲染 12 步** | 50 | **4.1354** | 6.0944 | 7.1952 |
| `PlanCard.render()` 签名命中（无变化） | 200 | **0.0009** | 0.0010 | 0.0068 |
| `PlanCard.render()` 换版本重画 12 步 | 200 | 0.0201 | 0.0207 | 0.0231 |
| `panel._refresh_plan_card()`（无变化） | 200 | 0.4468 | 1.2280 | 8.9577 |
| `panel._refresh_plan_ui()`（无变化，态标+卡） | 200 | **0.4417** | 0.6464 | 1.1226 |
| `plan_mode.readable_step()`（播报行那一句） | 200 | **0.0005** | 0.0005 | 0.0007 |
| `refresh_status()`，计划模式 **off** | 50 | 6.1108 | 7.5920 | 8.0940 |
| `refresh_status()`，**等批准 + 12 步卡在屏上** | 50 | 6.3388 | 8.4337 | 9.2698 |

**结论与逐条回答**（AGENTS.md 要求的四问）：

1. **稳态开销**：`refresh_status()` 是本批唯一被加速的既有路径，新增部分 = 一次小 JSON 读
   （0.31 ms）+ 幂等控件写（无变化 0.006 ms）；实测 `refresh_status` 从 **6.1108 → 6.3388 ms
   （中位 +0.228 ms，+3.7%）**，**off 与"等批准+12 步卡"两种状态的差只有 0.23 ms**——
   也就是说"屏上有没有卡"几乎不影响这条路径（`render()` 签名命中后什么都不做）。
   第一次实现时态标与卡**各读一次盘**，`_refresh_plan_ui` 中位 **0.7225 ms**；改成
   "一次读盘喂两个件"之后 **0.4417 ms（−38.9%）**，两个数字都在存档里（前者见同目录
   早一次的运行记录，后者是最终口径）。
2. **新增路径成本与触发频率**：
   * 计划卡**首次构建**（12 步满长）**4.14 ms**——一条会话里只发生一次（提交/换会话/重开
     面板各一次），之后每次都是签名命中的 0.0009 ms；
   * 换版本重画（模型重新 `submit_plan`）**0.0201 ms**，比首次便宜 200 倍（控件进池子，
     只改文字）；
   * 每个**工具被拦**的播报行多一次 `readable_step` **0.5 µs**（只做一次
     `str.replace`，码不在行里就直接返回）；
   * 每个回合收口 1 次 `_refresh_plan_ui`（0.44 ms）、每次配置发布 1 次（`refresh_status`
     里，同上）、每次换会话 1 次。
3. **有无新的系统调用 / 网络 / 磁盘 / 线程**：**网络 0、线程 0、定时器 0**；磁盘只有
   **读**——每个 `_refresh_plan_ui` 一次 `stat` + 一次 ≤64 KiB 的 JSON 解析（就是计划产物
   本身，`plan_mode.MAX_FILE_BYTES` 钉住上限），**没有新增任何写入**（写只发生在用户点三个
   动作时，走 `plan_mode` 的既有原子写）。导入侧：`plan_mode` / `plan_card` 走
   `heavy_imports.lazy_module`，`import pet.assistant.panel` **不再拉起它们**
   （`-X importtime` 证据见 §三 第 5 条）；面板构造期第一次 `_refresh_plan_ui` 付一次
   **≈14.9 ms** 的 import（`plan_mode` 12.3 + `plan_card` 2.5），进程级一次。
   **构造期整体成本的变化量不出来**：两轮 A/B 的中位差是 −8.38 / +8.29 ms（符号相反，
   见 §三 第 5 条），说明"多读一次小 JSON + 付一次 import"落在这把尺子的噪声里。
4. **内存**：`PlanCard` 的步骤行是**池子**（`_step_rows`），步数没变只改文字，最多
   `MAX_STEPS = 12` 对 `(编号, 正文)` 标签；态标是一个固定高度的 `QPushButton`。
   没有缓存、没有跨会话残留（换会话 `_drop_plan_card()` 直接 `deleteLater`）。
   *（估算）* 12 步卡 + 态标的控件总量约 30 个 `QWidget` 级对象，与一张恢复卡同量级；
   本批**没有做** `tracemalloc` 峰值测量——计划卡不复制任何正文（只 `setText`），
   所以这一项按"控件数固定且 ≤12 行"判断，未实测。

另外两条**实测**（本批自己是消费者，不是作者）：
* `plan_mode.state_of()` 0.31 ms 里绝大部分是 `stat` + `json.loads`（冷启动第一次
  5.48 ms 是文件系统缓存未命中的最大值，p95 1.24 ms）；
* 计划模式 **off** 时 `_refresh_plan_ui` 仍然要读一次盘才知道"off"——这是刻意取舍：
  进程内不留影子副本，所以"界面显示的"与"闸门判的"永远是同一份磁盘事实。
  代价是每回合收口 +0.44 ms（相对一次 164.71 ms 的回合 = 0.27%）。

---

## 三、实机运行记录

全部命令在本机 `D:/dsh-pet-wt-pipe` 真实执行，输出逐字摘录。

### 1. 先红（写用例 → 跑 → 存档）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_plan_ui.py
E       AttributeError: 'AssistantPanel' object has no attribute '_refresh_plan_ui'
tests\test_assistant_plan_ui.py:81: AttributeError
FAILED tests/test_assistant_plan_ui.py::test_slash_plan_enters_and_leaves_and_the_gate_follows
… （共 11 条）
11 failed in 4.83s
```

存档：`.scratch/assistant-45-completion/plan-ui-2026-10-31/red-plan-ui-2026-10-31.txt`
（11 条全红：面板没有 `plan_state` / `plan_badge` / `plan_card` / `/plan` 命令）。

### 2. 转绿

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_plan_ui.py
11 passed in 4.95s
```

### 3. 验收七件套 + 新用例

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_plan_mode.py tests/test_assistant_plan.py \
    tests/test_assistant_slash_ui.py tests/test_assistant_slash_commands.py \
    tests/test_assistant_panel.py tests/test_assistant_visual_tokens.py \
    tests/test_architecture.py tests/test_assistant_plan_ui.py
442 passed in 90.49s (0:01:30)
```

分文件也都单独跑过：`test_assistant_panel.py 174 passed in 51.69s`、
`test_assistant_slash_commands.py 65 passed in 3.10s`、
`slash_ui + visual_tokens + architecture 99 passed in 20.82s`。

### 4. 相邻面（不是验收清单里，但会被本批碰到的）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_tools_plan_mode.py tests/test_assistant_guards.py \
    tests/test_assistant_startup2.py tests/test_pr_report_discipline.py
```
（最终数字见本节末尾"最终收口"——`test_pr_report_discipline.py` 要在本报告与
`docs/INDEX.md` 落地之后才会绿。）

**`tests/test_assistant_s6.py` 的 5 条红与本批无关（A/B 证据），并且已经由另一个批次转绿**：
开工期间该文件里 `test_b6_the_denied_marker_is_not_red_and_rows_have_no_tile`、
`test_a5_tab_walks_from_a_row_into_its_own_menu_button`、
`test_a5tail_every_visible_row_is_still_a_tab_stop_in_list_order`、
`test_a5tail2_the_first_open_build_stays_under_the_build_budget`、
`test_a5tail2_the_first_open_display_stays_under_the_platform_budget`、
`test_a5tail2_a_shape_change_keeps_the_focus_on_the_same_task` 是红的；把本批六个改动文件
**换回基线**（`plan_card.py` 删掉）之后同样 `5 failed, 33 deselected` ⇒ 本批不是原因。
随后同一个工作树里 `pet/assistant/task_log.py`（06:27）与 `tests/test_assistant_s6.py`（06:30）
被**另一个并发批次**改过，重跑变成 **`38 passed in 8.49s`**。
（另：任务书点名的两条已知 flake 这次**没翻转**。）

**⚠ 这一条要写进交接**：`D:/dsh-pet-wt-pipe` 在本批执行期间**同时被另一个批次写入**
（`task_log.py`、`tests/test_assistant_s6.py`、`tests/test_assistant_settings.py`，mtime
都在本批的 A/B 窗口内）。本批六个文件没有被对方碰过（逐个 `cmp` 核对），但"整树某刻全绿"
这种结论在这个树里随时会变，合并时要按文件对齐而不是按时间对齐。

### 5. 启动 import 链没有被本批拉长

```
$ QT_QPA_PLATFORM=offscreen python -X importtime -c "import pet.assistant.panel" | grep plan
（无输出：plan_mode / plan_card / plan 一个都没被顶层拉起）

$ QT_QPA_PLATFORM=offscreen python -X importtime -c "import pet.assistant.panel; \
    import pet.assistant.plan_card, pet.assistant.plan_mode" | grep -E "plan_mode|plan_card|plan$"
import time:      5319 |       5319 |     pet.assistant.plan
import time:      5654 |      12334 |   pet.assistant.plan_mode
import time:      2538 |      14872 | pet.assistant.plan_card
```

构造期 A/B（基线 vs 本批，各 10 个全新子进程，只量 `AssistantPanel(cfg)`、
不 show 不 pump）——**两轮符号相反，落在噪声内**：

| 轮次 | 基线中位 | 本批中位 | 差 |
|---|---:|---:|---:|
| 第 1 轮 | 202.14 ms（min 173.02 / max 273.07） | 193.76 ms（min 170.46 / max 310.63） | **−8.38 ms** |
| 第 2 轮 | 182.76 ms（min 168.84 / max 296.34） | 191.05 ms（min 172.65 / max 262.97） | **+8.29 ms** |

结论照实说：**构造期新增的那一次读盘 + 首次 import 在这把尺子下量不出来**（同一份代码
跨轮就有 ±10 ms 中位漂移、极差 100 ms 以上）。确定的只有 import 侧那 **12.3 + 2.5 ≈
14.9 ms**（`-X importtime` 直接测得，进程级一次）。探针：
`plan-ui-construct-ab.py`，存档 `plan-ui-construct-ab-2026-10-31.json`（它是**自己换文件**
做 A/B 的：两侧文件在 `finally` 里换回本批版本，跑完 `cmp` 逐文件核对过）。

### 6. 截图（`QT_QPA_PLATFORM=windows`，18 张，逐张看过）

```
$ QT_QPA_PLATFORM=windows python .scratch/assistant-45-completion/plan-ui-shots.py
OK  plan-ui-1-planning-860x580.png    860x580   态标=计划模式 · 规划中  计划卡=无  非底像素 8.83%
OK  plan-ui-1-planning-940x680.png    940x680   态标=计划模式 · 规划中  计划卡=无  非底像素 6.82%
OK  plan-ui-1-planning-1200x800.png  1200x800   态标=计划模式 · 规划中  计划卡=无  非底像素 4.90%
OK  plan-ui-2-awaiting-860x580.png    860x580   态标=计划模式 · 等批准  计划卡=有  非底像素 9.15%
OK  plan-ui-2-awaiting-940x680.png    940x680   态标=计划模式 · 等批准  计划卡=有  非底像素 7.64%
OK  plan-ui-2-awaiting-1200x800.png  1200x800   态标=计划模式 · 等批准  计划卡=有  非底像素 5.30%
OK  plan-ui-3-executing-860x580.png   860x580   态标=计划模式 · 执行中  计划卡=有  非底像素 9.13%
OK  plan-ui-3-executing-940x680.png   940x680   态标=计划模式 · 执行中  计划卡=有  非底像素 7.48%
OK  plan-ui-3-executing-1200x800.png 1200x800   态标=计划模式 · 执行中  计划卡=有  非底像素 4.70%
OK  plan-ui-4-revise-860x580.png      860x580   态标=计划模式 · 规划中  计划卡=有  非底像素 10.54%
OK  plan-ui-4-revise-940x680.png      940x680   态标=计划模式 · 规划中  计划卡=有  非底像素 8.10%
OK  plan-ui-4-revise-1200x800.png    1200x800   态标=计划模式 · 规划中  计划卡=有  非底像素 5.62%
OK  plan-ui-5-void-860x580.png        860x580   态标=（收起）          计划卡=无  非底像素 8.57%
OK  plan-ui-5-void-940x680.png        940x680   态标=（收起）          计划卡=无  非底像素 7.06%
OK  plan-ui-5-void-1200x800.png      1200x800   态标=（收起）          计划卡=无  非底像素 5.05%
OK  plan-ui-6-denied-860x580.png      860x580   态标=计划模式 · 规划中  计划卡=无  非底像素 9.02%
OK  plan-ui-6-denied-940x680.png      940x680   态标=计划模式 · 规划中  计划卡=无  非底像素 7.37%
OK  plan-ui-6-denied-1200x800.png    1200x800   态标=计划模式 · 规划中  计划卡=无  非底像素 5.24%

共 18 张；空白/无内容 0 张
```

**逐张看过的结论**（每张都读过原图，不是只看非空像素比）：

* **三档都不挤**：860 档细头 `小头像 / 肥鱼助手 / 会话名 / [计划模式 · 规划中] / 新对话 / 历史 / 更多 / − ×`
  全部装得下，会话名没有被挤掉（`_elide_header_title` 只在更长标题时才省略）；
  1200 档内容列仍是 760 居中，计划卡跟着同一条内容轴。
* **态标三态一眼可辨**：规划中=灰字灰边、等批准=主色字 + 浅主色底 + 主色边、
  执行中=完成绿字 + 深灰边。形状一个像素都没变（22px 药丸、半径 11），
  没有整面色块。
* **计划卡**：标题「计划 · <目标>」；第二行「共 N 步 · 草稿（还没批准） · 第 1 版 · 等批准」；
  步骤是「编号列（右对齐 12px 灰）+ 正文（14px）」两列，**编号不进正文**；
  下面是那句"接下来会发生什么"，再下面三个描边按钮（开始执行用主色边与深主色字）。
* **「开始执行」按下之后**：卡上第二行变「已批准」，主色按钮**变灰不可点**（没有第二次批准），
  `改一改`/`放弃` 仍可点，底部状态行出现「计划已批准：现在按计划执行…」。
* **「改一改」按下之后**：态标回到「规划中」、卡上第二行回到「草稿（还没批准）」、
  计划正文四步回到输入框（输入框升到 120px 上限并出现滚动条——既有输入框上限，
  不是本批新增行为）、状态行说「回到规划：批准状态已收回」。
* **「放弃」按下之后**：卡消失、态标收起（细头立刻回到没有它的样子）、
  状态行说「计划已放弃：这份计划不会再被执行；要重新规划就打 `/plan`。」——
  这一句是**唯一**说清"放弃之后会怎样"的地方。
* **拒绝那一行**：`✕ 🗑 写文件没成功：计划模式里批准前不动手`（红字，在对话流里），
  下面跟着模型自己那句话。**没有出现英文原因码**。

### 7. 没能验证的（诚实边界）

* **真机 `python -m pet` 没跑**（会读写用户配置、联网，且任务书禁止）。
  `/plan` 在真窗口里的键盘路径（输入框打 `/plan` 回车）由离屏用例覆盖
  （`send_message → _handle_command_text → invoke`），但"真人用输入法打斜杠"没测。
* **计划卡的逐条状态没有画**：内核的步骤是纯字符串，没有"完成/进行中"字段；
  执行进度是**另一张表**（`pet/assistant/plan.py` 的 K3 账本，由 `todo_write` 写）。
  画一个勾就是编数据，所以卡上只有"整份计划的批准结论"。要不要在批准时把步骤播种进账本
  属于产品裁决，本批没做。
* **`/plan` 在 `awaiting_approval` / `executing` 态的语义**：一律按"出"处理（`leave`，
  不改稿子、不写作废）。作废只有卡上的「放弃」这一个入口。
* **高 DPI（125%/150%）与暗色**没复测；本批的颜色全部走既有令牌，理论上不引入新的缩放
  问题，但没有截图证据。
* **多个会话同时有等批准的计划**：卡跟着**当前会话**走（换会话就重算），
  另一条会话的计划只在那条会话里看得见；没有"全局待批准"汇总入口，也没做。

### 8. 最终收口（本报告与 INDEX 落地之后重跑）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_plan_mode.py tests/test_assistant_plan.py \
    tests/test_assistant_slash_ui.py tests/test_assistant_slash_commands.py \
    tests/test_assistant_panel.py tests/test_assistant_visual_tokens.py \
    tests/test_architecture.py tests/test_assistant_plan_ui.py \
    tests/test_agent_tools_plan_mode.py tests/test_assistant_guards.py \
    tests/test_assistant_startup2.py tests/test_pr_report_discipline.py
908 passed in 151.54s (0:02:31)
```

存档：`.scratch/assistant-45-completion/plan-ui-2026-10-31/final-acceptance-2026-10-31.txt`。
（这一跑包含验收七件套 + 本批新用例 + 三个相邻面 + 报告纪律：`test_pr_report_discipline.py`
要求本报告逐字含三个章节、且在 `docs/INDEX.md` 登记——两条都过了。）

**第二次收口**（把 `tests/test_assistant_s6.py` 一起拉进同一次运行；那次跑的同时**另一个
批次的 pytest 也在同一棵树上跑**）：

```
947 passed, 1 failed in 154.48s (0:02:34)
FAILED tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover
```

这一条**正是任务书点名的已知 flake**（`test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover`，CPU 争用下会翻转），而且它在
`s6` **单独跑时是绿的**——`38 passed in 8.49s`（同一棵树、同一天、相隔几分钟）。
存档：`final-acceptance-2-2026-10-31.txt`。

---

## 四、风险与回滚

* **影响面**：`refresh_status()` 多一次小 JSON 读（+0.23 ms 中位）；`_on_activity` 多一次
  0.5 µs 的字符串替换；细头多一个默认收起的控件（`off` 时零宽度零操作）。
  既有的十一条斜杠命令与 `/undo` 全部照旧（`test_assistant_slash_ui.py` 41 条 +
  `test_assistant_slash_commands.py` 65 条全绿）。

* **回滚**：删 `pet/assistant/plan_card.py`、还原 `panel.py` / `commands.py` /
  `slash_palette.py` / `plan_mode.py` / `assistant_styles.qss` 五个文件即可
  （基线在 `.scratch/assistant-45-completion/plan-ui-baseline/`）。
  **没有落盘状态需要迁移**：`plan-mode/<sid>.json` 是纯增量，旧代码不读它；
  **没有新增偏好键**，所以不需要配置迁移。
* **别的批次可能踩到的冲突点**（写给下一位）：
  1. `pet/chat/agent_progress.py` 的 `DENIED_CODES` / `DENIED_TEXT` **还没有**
     `plan_mode_readonly`。本批在面板侧先做了人话替换；那边补上之后
     `plan_mode.readable_step` 自动变成 no-op（它只找一个码），**两批不会打架**。
     但补的时候要注意 `tests/test_assistant_terminal_codes.py`：
     `DENIED_CODES` 必须被 `terminal_reason` 的两个集合覆盖，否则那条用例会红。
  2. `MAX_ROWS`（`slash_palette.py`）= 12 与声明表条数**同长**。再加命令就要一起长，
     否则 `/help` 会掉出"打个斜杠就能看见"的清单（`slash_palette.py` 的注释写着这条）。
  3. `tests/test_assistant_slash_commands.py` 的 `EXPECTED_NAMES` 与
     `test_prefix_ranks_above_substring_and_subsequence` 里的字面清单都是
     **逐条全等**断言：加命令必须同步（本批已示范怎么改写而不是删）。
  4. `panel._sync_empty_state()` 的 `has_content` 现在把 `self._plan_card` 算进去了；
     以后再加"消息流里的卡"（第三张）要一起加，否则会出现"卡建好了却被欢迎面盖住"
     （本批第一版就是这样，靠截图自审抓到的）。
  5. **`D:/dsh-pet-wt-pipe` 在本批期间被另一个批次并发写入**（`pet/assistant/task_log.py`
     + `tests/test_assistant_s6.py` + `tests/test_assistant_settings.py`）。本批文件一个
     都没被碰到（逐个 `cmp` 核对过），但下一位要接手时**先按文件核对、别按时间对齐**：
     这个树里"刚才全绿"不代表"现在全绿"。
