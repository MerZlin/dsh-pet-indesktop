# 让桌宠镜像助手自己的任务状态（状态事件通路 + 动作映射内核）

> **工作树**：`D:/dsh-pet-wt-cpu`（本树**不是** git 仓库：增删行数由开工前 `cp` 的
> 基线 + `diff -u` 数出，基线 `.scratch/mirror-baseline/__init__.py` 与改动前
> `pet/agent_link/__init__.py` 的 md5 逐字节相同 = `89231a7a49475d2ebd1f6d636248c096`）
> **日期**：2026-10-31
> **范围**：5 个文件（实现 3：新增 2 + 修改 1；测试 1；文档 2）
> **关联**：`.scratch/assistant-45-completion/HARNESS-GAP-2026-10-31.md` §P0-1
> （「桌宠只镜像**外部** agent，自己的助手跑任务时一声不响」）——全报告里「最便宜的缺口」。
> **本批不做**：改 `pet/overlay_shell.py` / `pet/window.py`（骨架行预算，见 §七）。

---

## 零、开工前先看清现有通路（`rg` 出来的真实链路）

任务书的第一条要求是把真实链路写清楚，所以这条链路是**量出来的**，不是猜的：

```
rg -ln "agent_link|request_link_anim" pet/ tests/      →  pet/agent_link/**、pet/app.py、
                                                           pet/window.py、pet/overlay_shell.py、
                                                           pet/multi_window_shared.py、
                                                           pet/window_optional_services.py …
```

**`pet/agent_link/` 是干什么的**：`pet/agent_link/module.toml` 声明它把 **DSH / Claude
Code / Cursor / OpenCode** 的工作进度接到桌宠身上（14 个 `agent_link.*` 配置键 +
`agent_cost_enabled` + `pnpm_bin`，`needs_external_process = true`）。它**观察别人**：
`DshMonitor` / `ClaudeCodeMonitor` / `CursorMonitor` / `OpenCodeMonitor` 各自 tail 外部
agent 写的事件文件，归一成 6 个状态（`idle / thinking / working / attention /
sleeping / error`），由 `AgentLinkManager._on_agent_state` 去抖 + 节流后映射成桌宠动作。

**状态 → 动作的真实链路**（`pet/agent_link/__init__.py:4305-4332`）：

```
monitor.state_event  ──Qt signal──▶  AgentLinkManager._on_agent_state
                                        │ ① 原始状态流 _last_raw（完成判定用）
                                        │ ② 去抖：同 agent 相同状态只生效一次      (:4296)
                                        │ ③ 节流：同 agent 两次切换 ≥ _min_interval  (:4299)
                                        ▼
             thinking/working ──▶ _next_link_anim_rotation() ──▶ win.request_link_anim(anim)
             idle/sleeping    ──▶ win.request_link_idle()
             attention/error  ──▶ 气泡（不走动画）
                                        ▼
        ┌──────────────── 落点（两个渲染拓扑各一份，语义刻意相同）────────────────┐
        │ legacy：pet/window.py:1757      PetWindow.request_link_anim              │
        │ overlay：pet/overlay_shell.py:3259  OverlayShell.request_link_anim       │
        │ 子 sprite / 多宠：pet/overlay_shell.py:545  _SpritePetHost.request_link_anim│
        │ 单进程多窗：pet/multi_window_shared.py:231  MultiWindowProxy.request_link_anim（扇出到可见窗）│
        └──────────────────────────────────────────────────────────────────────────┘
```

两个落点的语义一致且**必须不被破坏**：*一次性动作播放中不打断，存为待播（最新覆盖旧的）*；
`request_link_idle` 取消待播并回待机。动作池轮换在 `_next_link_anim_rotation`
（`:4354`，写代码/吃Token 交替、每第 3 次插播摸鱼），链式接续在两个拓扑各有一个实现
（`window.py _on_anim_ended` / `overlay_shell.py:344 _LinkAnimChain`）。

**结论（这就是本批的立足点）**：通路、动作池、去抖/节流**全都已经在**，缺的只有
「**谁来发布助手自己的状态**」这一件事——所以本批零改 `overlay_shell.py`、零改
`window.py`，把新东西全部落在 `pet/agent_link/`。

---

## 一、核心特性

一句人话：**助手在干活时，桌宠低着头点按；卡在等你回答时，它顶着思考泡；计划摆好等你
批准时，它原地踱步张望；跑完了雀跃一下；失败了垂头冒汗；你按了停止，它就安静回待机。**

本批交付的是这件事的**下半截**：⑥ 个状态的发布面 + 「状态 → 动作」的纯映射表 + 有界/
去重/限速/非阻塞/静默降级的事件通路。**真正让桌宠动起来的呈现接缝是既有的那一对**
（`request_link_anim` / `request_link_idle`），本批一行都没新造。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 六个状态的发布面 | `AssistantMirrorLink.publish(state)`；任意线程可调、永不抛、微秒级 |
| 2 | 动作映射内核 | `ACTION_TABLE`：状态 → 动作名 + 语义回退关键词 + 速率窗口 + 一句人话（唯一真源） |
| 3 | 有界 | 状态集合 6 个、原因码 7 个、记账表 ≤6 条；**表外状态一律拒收** |
| 4 | 去重 + 限速 | 同状态连发 10 次只出 1 次；环境态 6 s / 显著态 3 s 两档窗口 |
| 5 | 非阻塞 | 决定在调用线程做，投递走 `QueuedConnection` 排到桌宠线程：实测一次 5.1 µs |
| 6 | 静默降级 | 桌宠不在 / 接缝未装配 / 窗口隐藏 / 素材缺动作 / 桌宠侧抛异常：只落一个原因码 |
| 7 | 既有链路零改动 | 外部 agent 的 `_on_agent_state`、去抖/节流、完成确认、动作轮换**一行未改** |

### 「状态 → 桌宠表现」表（由 `ACTION_TABLE` 直接生成，不是手抄）

| 状态 | 动作种类 | 动作名（首选） | 语义回退关键词 | 速率窗口 | 桌宠表现 |
|---|---|---|---|---:|---|
| `working` | anim | 工作状态-忙碌点按 | 忙碌、点按、敲击、打字、写代码、干活 | 6 s | 低头忙活（点按 / 敲键盘），一直在干活的样子 |
| `awaiting_answer` | anim | 工作状态-思考冒泡 | 思考、冒泡 | 3 s | 头顶冒个思考泡：它问了你一句，正在等你回答 |
| `awaiting_plan` | anim | 工作状态-原地踱步张望 | 踱步、张望 | 3 s | 原地踱步张望：方案已经摆出来了，等你点「开始执行」 |
| `done` | anim | 工作状态-雀跃庆祝 | 雀跃、庆祝、鼓掌、开心 | 3 s | 雀跃庆祝一下，播完自己回待机 |
| `failed` | anim | 工作状态-垂头叹气冒汗 | 垂头、叹气、冒汗、失败 | 3 s | 垂头叹气冒汗：这一轮失败了，等你处理 |
| `stopped` | idle | （无，回待机） | — | 3 s | 撤掉正在播的联动动作、回待机：不庆祝也不垂头（不是它的错） |

动作名不是编的：六个首选名**逐个命中真实角色包** `assets/characters/shenshen`（实测
`movie()` 能取到 `FrameSeqClip`，见 §六），并且换角色包时按关键词做语义回退（与既有的
`_LINK_*_KEYWORDS` / `_FAIL_ANIM_KEYWORDS` 同一判据），素材里一个都对不上就**静默跳过**
（原因码 `no_action`），绝不自造不存在的动作名。

**红线 / 不变量（本批一条都不许破坏）**

1. 外部 agent 那条链路的行为逐点不变：`_on_agent_state` 的去抖/节流/完成确认/动作轮换
   一行未改，助手镜像**不进**它的 `_last_applied` / `_last_raw` / `any_busy()` 账本；
2. `request_link_anim` / `request_link_idle` 的**调用方语义**不变（本批只新增调用方，
   不改这两个方法的任何实现——它们在 `window.py` / `overlay_shell.py` 里，本批禁改）；
3. 助手侧慢不拖桌宠、桌宠慢也不拖助手：发布是**决定 + 排队**，不是同步调用；
4. 任何降级路径都不许弹窗、不许抛异常、不许重试风暴（`stats()["reasons"]` 是唯一出口）。

---

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/agent_link/assistant_mirror.py` | **+450 / −0（新文件）** | 镜像**内核**（自身零 PySide6 import，只有 `logging/threading/time/dataclasses/typing`）：6 个状态常量、`ACTION_TABLE` 映射表、`resolve_action` 语义回退、`rejection_reason` 纯函数判据、桌宠侧探针（`sink_has_link_seam` / `sink_is_visible` / `sink_acts`）、`deliver_to_sink`、`MirrorPort` / `NullPort` / `DirectPort`、`AssistantMirrorPublisher`（有界 + 去重 + 限速 + 记账 + 线程安全） |
| `pet/agent_link/assistant_mirror_link.py` | **+116 / −0（新文件）** | 镜像的 **Qt 半边**：`AssistantMirrorLink(QObject)` 用一条 `QueuedConnection` 把 `(kind, name)` 排到桌宠自己的线程；`publish()` 只做判定 + emit（5.1 µs）；投递结果回喂计数器 |
| `pet/agent_link/__init__.py` | **+27 / −0**（6303 → 6330） | ① 顶部 `from .assistant_mirror_link import AssistantMirrorLink`（+1）；② 模块 docstring 的「状态 → 桌宠动作映射」补 4 行说明助手也走同一对落点（+4）；③ `AgentLinkManager.__init__` 末尾装配 `self.assistant_mirror = AssistantMirrorLink(window, parent=self)`（+9，含注释）；④ 两个公开入口 `publish_assistant_state(state)` / `assistant_mirror_stats()`（+13）。**`_on_agent_state`、`_next_link_anim_rotation`、`_next_busy_anim`、完成确认、节流表一个字节都没动** |

改动行数是按 `diff -u` 数的（本树不是 git 仓库）：

```
$ diff -u .scratch/mirror-baseline/__init__.py pet/agent_link/__init__.py | awk '/^\+[^+]/{a++} END{print a}'
23          # 非空新增行；另有 4 行空行，合计 27（6303 + 27 = 6330）
$ wc -l pet/agent_link/__init__.py
6330 pet/agent_link/__init__.py
```

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_assistant_mirror.py` | **+554 / −0（新文件，64 条用例）** | ① 映射表（六状态各有条目/确定/正窗口/两档边界/真实素材名解析/关键词回退/缺素材 None/停止=回待机）；② 限速判据（首次放行、同状态窗内 deduped、窗外放行、A→B→A rate_limited、表外 unknown、时钟回拨不锁死）；③ 发布（六状态各一次确定投递、连发 10 次=1、完整回合序列、表外不进桌宠、只碰两个接缝）；④ 静默降级（无端口/NullPort/端口不可用/素材缺/投递抛异常/接缝缺失/无 sink/隐藏）/⑤ 非阻塞（300 ms 慢桌宠下 publish < 50 ms；中位 < 200 µs）；⑥ 有界（原因码固定集、记账表 ≤6、reset）；⑦ 既有外部 agent 链路不变（busy 驱动、idle 回待机、镜像计数为 0）+ 管理器装配入口 + 无桌宠降级 |

### 文档

| 文件 | 增删 | 说明 |
|---|---:|---|
| `docs/PR-REPORT-PET-MIRROR-2026-10-31.md` | 新增 | 本文件 |
| `docs/INDEX.md` | +1 / −0 | 「PR 报告存档」段一行一条追加 |

### 未改动（看起来相关、故意没动；行数已核）

| 文件 | 行数 / 预算 | 为什么不动 |
|---|---|---|
| `pet/overlay_shell.py` | **6792 / 6792（零余量）** | 呈现接缝已存在；要动它的方案与预算换算是 §七（下一批） |
| `pet/window.py` | 无预算 | 同上；本批一次都没碰 |
| `pet/app.py` | 4965 / 4988 | 装配点放在 `AgentLinkManager` 而不是 app（理由见 §三.5） |
| `pet/modern_settings_dialog.py` | 2687 / 2690 | 本批零新增偏好键/设置项 |
| `pet/chat/widgets.py` | 2650 / 2787 | 无关 |
| `pet/assistant/{panel,turn,plan_mode,cards,commands,task_log,settings}.py` | — | **发布点接线**属于下一批（§七.1）；本批只提供发布面 |
| `tests/test_architecture.py` | — | 另一批正在改 |

四个骨架文件行数与开工前逐字节相同（`wc -l` 复核：4965 / 6792 / 2650 / 2687），
`test_architecture.py` 的 `test_c_line_structural_line_budgets` 绿。

---

## 三、实现要点（为什么这么切）

### 1. 三层分家：表 / 决策 / 通路

- **表**（`ACTION_TABLE`）：纯数据。加一个状态就必须回答「桌宠怎么表现、多久内不重播、
  素材缺了怎么回退」——写不出来的状态就进不来。
- **决策**（`rejection_reason` 纯函数 + `AssistantMirrorPublisher`）：不碰 Qt、不碰桌宠，
  可以单测穷举；判定顺序是 *表外 → 通路不可用 → 去重/限速 → 素材解析*——
  最便宜的拒绝排在最前面，而且「桌宠不在」优先于「刚发过」上报（更有行动价值）。
- **通路**（`DirectPort` 零 Qt / `AssistantMirrorLink` Qt）：只有这一层知道桌宠长什么样。

### 2. 记账必须发生在**决定时刻**，不能等投递完成

连发 10 次同一个状态时，投递是排队到 GUI 线程的；如果等「投递完成」再记 `last_at`，
那 10 次全都在投递之前排进队列 → 10 次全放行（桌宠抽风）。所以
`_last_state` / `_last_at_by_state` 在**决定通过时**立刻写。用例
`test_same_state_ten_times_delivers_once` 与变异检验 ⑤ 就是钉这一条。

### 3. 为什么用排队信号（`QueuedConnection`）而不是直接调

助手的回合在后台线程跑（模型流/工具/worker），而 `request_link_anim` 会落到行为控制器
与素材绑定上——**必须**在拥有桌宠的线程上执行（`AGENTS.md`：Qt 对象留在自己的线程，
跨线程只走排队信号）。排队信号同时**天然满足非阻塞**：`emit` 只投一个事件，
`publish()` 立刻返回。实测一次 5.1 µs（§四），慢桌宠 300 ms 时两次发布合计 0.025 ms（§六）。

### 4. 五种降级各落一个原因码（有界 7 个键）

| 情形 | 原因码 | 用户看到什么 |
|---|---|---|
| 状态不在表里 | `unknown_state` | 什么都不发生（写代码的人必须先在表里加一条） |
| 桌宠不在 / 接缝未装配 | `no_port` | 什么都不发生 |
| 窗口隐藏 | `hidden` | 不播（零功耗语义，与外部 agent 那条路一致） |
| 素材里没这个动作 | `no_action` | 不播（不自造名字） |
| 桌宠侧抛异常 | `delivery_failed` | 什么都不发生，助手回合不受影响 |
| 同一状态窗口内重发 | `deduped` | 不重播 |
| 别的状态还在自己窗口内 | `rate_limited` | 不重播 |

`stats()` 的键集合固定（`attempts / accepted / delivered / reasons / last_state /
tracked_states`），跑一整天也不会涨（§四：10 万次发布后堆增量 1.1 KiB）。

### 5. 为什么挂在 `AgentLinkManager` 上，而不是另起一套

- 它就是「把 agent 状态接到桌宠身上」这个责任的现有主人：动作池、节流参数、可见性判据、
  `set_link_next_provider` 的接线都在这里，镜像复用同一个 `win`（overlay 拓扑下是
  `MultiWindowProxy`，自动扇出到所有可见窗）；
- 装配成本为零：`window_optional_services.py:105` 懒建管理器时顺带就有了镜像，
  **不需要动 `app.py` / `window_optional_services.py`**；
- **代价（必须写明）**：「Agent 联动」模块停用 ⇒ 管理器不构造 ⇒ 镜像跟着不存在，
  助手发布静默返回 False。这是**本批接受的降级**，要解耦就得在 app 侧另建装配点（§七.2）。

**为什么不复用 `_on_agent_state`**：那条路会把状态写进 `_last_raw`（完成判定的真值）、
`_last_applied`（去抖/节流）、`any_busy()`（闲置降帧与主动识屏的判据）。助手状态混进去
会让「一个外部 agent 回 idle」与「助手回 idle」互相干扰，还会让 `any_busy()` 在没人跑
外部 agent 时误报——那正是本批要避免的「第二个真源」。所以只在**最后一跳**共用接缝。

### 6. 素材解析：精确名 → 关键词 → 放弃

`resolve_action` 先在 `cats['acts']` 里找精确名（本机六个都能命中），找不到按表里
**有序**关键词做子串回退（换角色包时动作名不统一，这是既有代码的既有做法），
一个都对不上返回 `None` → `no_action`。`stopped` 是 `KIND_IDLE`，不需要素材名（返回 `""`）。

---

## 四、性能分析（**实测**，不是估算）

环境：Windows 11 / Py3.13.7 / 本机（有实时防护）。脚本
`.scratch/mirror/measure.py`，输出存 `.scratch/mirror/perf-offscreen-2026-10-31.txt`
与 `perf-windows-2026-10-31.txt`。单位 µs，中位 / p95。

| 路径 | offscreen 中位 / p95 | windows 中位 / p95 | n |
|---|---:|---:|---:|
| `action_for(state)`（表查询） | 0.2 / 0.2 | 0.1 / 0.2 | 5000 |
| `resolve_action(state, 6 个素材名)` | 0.9 / 1.0 | 0.8 / 1.2 | 5000 |
| `rejection_reason`（去重 + 限速判定） | 0.4 / 0.4 | 0.3 / 0.6 | 5000 |
| `sink_acts`（读 `cats['acts']`） | 0.6 / 0.9 | 0.6 / 0.6 | 2000 |
| **`publish`（桌宠不在 / 通路未装配）** | **0.8 / 1.0** | **0.6 / 0.9** | 5000 |
| **`publish`（已装配，`DirectPort` 同步口径）** | **1.6 / 2.2** | **1.7 / 2.5** | 5000 |
| **`AssistantMirrorLink.publish`（决定 + 排队 emit）** | **5.1 / 6.3** | **5.1 / 5.8** | 2000 |
| `publish` + `processEvents`（含一次真投递，GUI 线程） | 13.6 / 31.9 | 13.9 / 44.3 | 2000 |

**稳态开销：0。** 不发布时不跑任何代码：镜像**不新增线程**（装配前后 `threading.active_count()`
都是 1）、**不新增定时器**（`link.findChildren(QTimer)` = 0）、无轮询、无 IO、无网络。
一次 `publish` 只在助手的回合边界发生，**每个回合最多 2–3 次**（开始、等回答/批准、收尾），
按 5.1 µs/次算，一个回合的总成本 **< 20 µs**——相对于一次回合 17–19 ms 的既有基线
（见 `PR-REPORT-PLAN-MODE-2026-10-31.md`）是 0.1% 量级。

**新增路径的系统调用/线程/内存**

- 系统调用/网络/磁盘：**零**（镜像不打开文件、不联网；`isVisible()` 是 Qt 取布尔）。
- 线程：**零**（`QueuedConnection` 用的是 Qt 既有的投递机制）。
- 内存有界：10 万次发布后 `tracked_states = 6`（= `len(MIRROR_STATES)`）、`reasons` 仍是
  7 个键、`tracemalloc` 堆增量 **1.1 KiB**（噪声级）。

**非阻塞的两种证据**

1. 微秒级：一次发布 5.1 µs（上表），即助手线程付的代价与桌宠侧无关；
2. 端到端：桌宠侧每次调用 `sleep(0.3)` 时，两次 `publish()` 合计 **0.025 ms** 返回，
   而事件泵排空花了 **604.6 ms**（§六 [6]）——发布完全没有等桌宠。

**与外部 agent 那条链路的成本对照**（同为既有基线，未改动）：外部 agent 每次状态变更要
过去抖、节流、完成确认、可能排定时器；镜像**全部不做**——它只有一次表查询 + 一次
排队，所以「最便宜的缺口」这个说法在成本上也成立。

> **估算 vs 实测**：本节的每个数字都是本机实测（命令与样本量见上）。**唯一属于估算**的
> 是「一个回合 2–3 次发布」——发布点还没接线（§七.1），次数取决于下一批怎么接。

---

## 五、先红后绿 + 变异检验（**实测**）

### 红

1. `RED-01`（`.scratch/mirror/RED-01-import-2026-10-31.txt`）：
   `ModuleNotFoundError: No module named 'pet.agent_link.assistant_mirror'` → `1 error`；
2. `RED-02`（`.scratch/mirror/RED-02-core-green-manager-missing-2026-10-31.txt`）：
   写完内核 + Qt 半边、**还没装配到管理器**时 `3 failed, 60 passed`——三条红的原文都是
   `AttributeError: 'AgentLinkManager' object has no attribute 'publish_assistant_state'`
   （即"通路没接上"，不是断言写错）。

### 绿

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_mirror.py
64 passed, 2 warnings in 2.82s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_mirror.py tests/test_agent_link.py tests/test_agent_link_threads.py \
    tests/test_agent_link_subtraction.py tests/test_agent_link_dep_specs.py tests/test_architecture.py
393 passed, 1 skipped, 371 warnings in 74.11s (0:01:14)

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_event_protocol.py tests/test_dsh_state.py tests/test_agent_cost.py \
    tests/test_agent_settings_hot_reload.py tests/test_module_manifest.py \
    tests/test_feature_modules_gating.py tests/test_feature_gate_guards.py
418 passed, 1 warning in 70.37s (0:01:10)

$ python -m ruff check pet/ tests/
All checks passed!
```

（1 skipped 是 `test_agent_link*.py` 里既有的跳过项；`tests/test_assistant_s6.py` 的两条已知
flake 本批没跑——本批禁改的文件与它们无关。）

### 变异检验 5/5 咬住（`.scratch/mirror/mutations.py`，输出 `mutations-2026-10-31.txt`）

| 变异 | 预期红的用例 | 结果 |
|---|---|---|
| 去掉速率限制（`rejection_reason` 恒放行） | `test_same_state_ten_times_delivers_once` | **咬住** `1 failed` |
| 去掉可见性判定（隐藏的桌宠照样播） | `test_hidden_pet_does_not_animate` | **咬住** `1 failed` |
| 去掉通路可用性判定（桌宠不在也照发） | `test_port_reporting_unavailable_is_silent` | **咬住** `1 failed` |
| 去掉素材解析（没这个动作也硬播名字） | `test_missing_asset_is_silent_through_the_real_port` | **咬住** `1 failed` |
| 去掉去重记账（记在投递之后而不是决定时刻） | `test_same_state_ten_times_delivers_once` | **咬住** `1 failed` |

第一轮第 4 条**没咬住**——因为那条用例走的是测试替身 `RecordingPort`（它自己也做素材解析），
产品代码 `delivery_target` 不在路径上。补了一条走**产品端口**的用例
（`test_missing_asset_is_silent_through_the_real_port`）之后才咬住。这类"测试替身把被测
逻辑复制了一份"的自欺，正是变异检验要抓的东西。每次变异后都用 md5 校验文件已逐字节还原
（`331ea7796b5fc84e8b3c31087639f3e5`）。

**既有断言：改写 0 处、删除 0 处**（本批只新增文件与新增用例，没有动过任何一条既有断言）。

---

## 六、实机运行记录（**本机真跑**，`QT_QPA_PLATFORM=windows`）

### 6.1 真 `PetWindow` + 真 `AgentLinkManager`，六状态逐个发布

命令：`QT_QPA_PLATFORM=windows python .scratch/mirror/mirror-demo.py`
输出：`.scratch/mirror/realmachine-windows-2026-10-31.txt`

```
[1] PetWindow 已显示: True
    cats['acts'] = ['写代码', '工作状态-忙碌点按', '工作状态-思考冒泡', '工作状态-垂头叹气冒汗', '工作状态-原地踱步张望', '工作状态-雀跃庆祝']
[2] 装配件: AssistantMirrorLink | sink 是同一个窗口: True
[3] 六个状态逐个发布（期望 → 实际 win.anim）:
    working          publish=True  期望=工作状态-忙碌点按              实际=工作状态-忙碌点按
    awaiting_answer  publish=True  期望=工作状态-思考冒泡              实际=工作状态-思考冒泡
    awaiting_plan    publish=True  期望=工作状态-原地踱步张望            实际=工作状态-原地踱步张望
    done             publish=True  期望=工作状态-雀跃庆祝              实际=工作状态-雀跃庆祝
    failed           publish=True  期望=工作状态-垂头叹气冒汗            实际=工作状态-垂头叹气冒汗
    stopped          publish=True  期望=(待机)                   实际=(idle 请求：不切动作)
[4] 计数: {'attempts': 6, 'accepted': 6, 'delivered': 6, 'last_state': 'stopped', 'tracked_states': 6}
[5] done 连发 10 次（固定时钟）→ 放行 1 次，真投递 1 次；原因码 deduped=9
[6] 桌宠侧每次调用 sleep 300 ms：两次 publish 共 0.025 ms，排空 604.6 ms，投递 2 次（非阻塞证据）
[7] 窗口抓图: .scratch/mirror/shot-window-mirror.png 存在: True
```

（这一跑用替身素材库——媒体边界替身是既有测试惯例如 `tests/pet_window_fakes.py` 的做法，
但窗口、管理器、镜像、接缝全是产品代码。`_play_pending_link_anim()` 是产品自己的方法，
真机上由 `clip.finished → _on_anim_ended` 触发，替身 clip 不会自己播完，脚本里显式调它。）

### 6.2 真角色包 `shenshen`（106 个动画，真 frame）→ 五张截图

命令：`QT_QPA_PLATFORM=windows python .scratch/mirror/mirror-demo-real.py`
输出：`.scratch/mirror/realmachine-realmedia-2026-10-31.txt`，图 `shot-real-<state>.png`

```
窗口可见: True | 素材数: 106
动作池含镜像动作: ['工作状态-原地踱步张望', '工作状态-垂头叹气冒汗', '工作状态-忙碌点按', '工作状态-思考冒泡', '工作状态-清点归档', '工作状态-雀跃庆祝']
working          publish=True  anim=工作状态-忙碌点按      期望=工作状态-忙碌点按      等待= 0.06s 该动作时长=10.04s 非透明像素= 4792 ok=True
awaiting_answer  publish=True  anim=工作状态-思考冒泡      期望=工作状态-思考冒泡      等待=10.07s 该动作时长=10.04s 非透明像素= 4994 ok=True
awaiting_plan    publish=True  anim=工作状态-原地踱步张望  期望=工作状态-原地踱步张望  等待=10.08s 该动作时长=10.04s 非透明像素= 4719 ok=True
done             publish=True  anim=工作状态-雀跃庆祝      期望=工作状态-雀跃庆祝      等待=10.06s 该动作时长=10.04s 非透明像素= 4947 ok=True
failed           publish=True  anim=工作状态-垂头叹气冒汗  期望=工作状态-垂头叹气冒汗  等待=10.05s 该动作时长= 4.92s 非透明像素= 4922 ok=True
镜像计数: {'attempts': 5, 'accepted': 5, 'delivered': 5, 'last_state': 'failed', 'tracked_states': 5}
```

每张截图都**逐张看过**：角色真实渲染（461×281，非透明像素 ~4700–5000，隔点采样），
`done` 与 `awaiting_plan` 两帧的姿势不同 ⇒ 换的是**真的动画**，不是只改了
`win.anim` 这个字符串。

**这一跑量出一个必须写下来的事实**：该角色包每个「工作状态-*」动作时长 **10.04 s**，
而接缝语义是「一次性动作播放中不打断，存为待播」⇒ 状态切换要等上一段播完，
**实测等待 10.05–10.08 s**。这是既有设计（"平滑衔接"），不是本批引入的；但它带来一个
残留风险，见 §八 第 3 条，以及 §七.3 的修法。

### 6.3 没做到的实机项（诚实清单）

- **真机 `python -m pet` 没跑**（任务书禁止）：所以「用户在真桌宠上看到它动起来」这一幕
  没有端到端跑过；替代证据是 6.1/6.2 的**真 `PetWindow` + 真 `AgentLinkManager` + 真角色包**；
- **助手面板里的真实回合没跑**：发布点还没接线（`panel.py`/`turn.py` 不在本批允许清单），
  所以本批证明的是「接了之后会怎样」，不是「已经接上了」；
- **多宠（overlay 拓扑）没截图**：镜像的 sink 在 overlay 下是 `MultiWindowProxy`
  （`multi_window_shared.py:231`，扇出到所有可见窗），本批只按代码路径核对，未跑多宠截图。

---

## 七、下一批要做什么（含 `overlay_shell.py` 的具体方案）

### 7.1 发布点接线（助手侧，5 处；本批禁改的那些文件）

| 状态 | 落点（行号为本树当前值） | 说明 |
|---|---|---|
| `working` | `pet/assistant/panel.py:4963 _send_text`（真派发之前） | 回合开始；忙时插话不重发（同一回合） |
| `awaiting_answer` | `pet/chat/agent_ask.py:406 ask()` 挂起处 | 该内核还没接 UI（见 `PR-REPORT-ASK-USER-2026-10-31.md`），接 UI 的那批一并发布 |
| `awaiting_plan` | `pet/assistant/panel.py:2181 _refresh_plan_ui`（读 `plan_mode.plan_mode()` == `awaiting_approval`，`plan_mode.py:86`） | 只在状态**变化**时发一次，别每帧发 |
| `done` | `pet/assistant/panel.py:5243 _on_finished` | 成功终态 |
| `failed` | `pet/assistant/panel.py:5364 _on_error` | 失败终态 |
| `stopped` | `pet/assistant/panel.py:5426 _on_stopped`（`stop_message:5125` 是用户入口） | 用户主动停 |

调用面只要一句：`manager.publish_assistant_state("done")`（管理器拿不到时返回 `False`，
助手侧**不需要**判空——这正是静默降级的意思）。**注意**：面板里拿到管理器的路径是
`panel → PetWindow/OverlayShell → agent_link_manager`，overlay 拓扑下是
`SharedSubsystems.agent_link`；这条取对象的链属于接线批次，别在面板里另存一份全局。

### 7.2 装配点解耦（可选）

想让镜像**独立于「Agent 联动」模块**（用户关了联动仍然有桌宠反应），需要在那两个
禁改文件里各加 2–3 行：`pet/window_optional_services.py:96 _ensure_agent_link_manager`
旁边加一个 `_ensure_assistant_mirror()`（不受 `is_active("agent_link")` 约束），
以及 `pet/multi_window_shared.py:538` 的 `SharedSubsystems` 里同理。
**本批不做**：那是两个别的批次的文件，且需要一条独立的「助手镜像」特性开关裁决
（会引入新的配置面，本批明令不加键）。

### 7.3 `overlay_shell.py` 的具体方案（预算怎么处理）

**要不要动它？** 只有一件事值得动：§六.2 量出的「等上一段动作播完（最长 10.04 s）」。
本批的镜像已经能在等待期间把状态**排队**，所以这不是"不工作"，而是"慢"。
要压短只有一个办法：让**显著态**（等你回答 / 等你批准 / 完成 / 失败）能抢在环境态
（干活）前面插队——那需要给接缝加一个优先级。

**预算是硬约束**：`pet/overlay_shell.py` **6792 / 6792 行，零余量**。所以顺序必须是
「先减行、再加行」：

| 步骤 | 文件 | 行数变化 | 说明 |
|---|---|---:|---|
| ① 搬走联动动作链 | `overlay_shell.py:344-382`（`class _LinkAnimChain`，37 行 + 2 空行）→ 新模块 `pet/overlay_link_chain.py` | **−39** | 它只依赖 `shell._link_anim_busy()` / `_pending_link_anim` / `_play_pending_link_anim` / `_on_click_anim_finished()` / `_link_next_provider`，构造函数已经收 `shell`，搬出去零语义变化；引用点只有四处（`:344` 定义、`:1174` 类型标注、`:1288` 实例化、`:3297` docstring），改 `import` 一行即可 |
| ② 补 import | `overlay_shell.py` 顶部 | **+1** | `from .overlay_link_chain import _LinkAnimChain`（①+② 合计净 −38） |
| ③ 接缝加优先级 | `overlay_shell.py:3259 request_link_anim` | **+9** | 签名加关键字 `priority: int = 0`；内存里多一个 `self._pending_link_priority`；判据：`待播存在 and 待播优先级 > 新优先级 and _link_anim_busy()` → 丢弃新的（不覆盖）；否则照旧覆盖 |
| ④ 分配与清理 | 同上（`_play_pending_link_anim` / `request_link_idle`） | **+3** | 播完清优先级；idle 一并清 |
| 合计 | | **−39 + 1 + 12 = 净 −26** | 改完 `overlay_shell.py` = **6766 / 6792**，**预算不但没涨，还能把常量下调到 6776（留 16 行呼吸）** |

同一处语义在 legacy 也要有：`pet/window.py:1757 request_link_anim` 加同样 9 行
（`window.py` 无行预算守卫），并把 `_pending_link_anim` 那一对槽位换成带优先级的
（`_pending_link_priority`）。**两侧必须同款**，否则两个拓扑行为分裂——这正是
`AGENTS.md` 反复强调的「两个渲染拓扑，一份语义」。

镜像侧配合（本批**已经**把口子留好了，只是没启用）：`deliver_to_sink` 目前只调
`request_link_anim(name)`；下一批改成
`try: sink.request_link_anim(name, priority=p) except TypeError: sink.request_link_anim(name)`
——但**不要现在就这么写**：在当前树上每次调用都会抛一次 `TypeError` 再兜住，
那是每次发布白付 1–2 µs 并且把"正常"和"降级"混在同一条路径上。

### 7.4 其它两件（便宜、可同批）

- `stopped` 之后桌面左上角那枚「上次任务」状态标（如果产品要做）——本批不做 UI；
- 阈值在线可调（`AMBIENT_WINDOW_S` / `SALIENT_WINDOW_S`）需要偏好键 ⇒ 本批明令不加，
  等 §7.3 的实测等待数字落地后再定值。

---

## 八、未做 / 已知边界（逐条）

1. **发布点一行没接**（`panel.py` / `turn.py` / `agent_ask.py` / `plan_mode.py` 全在禁改清单）
   ——本批交付的是"通了的下半截"，用户今天还看不到变化；
2. **镜像随「Agent 联动」模块开关生死**（装配点挂在 `AgentLinkManager` 上）：
   联动停用 ⇒ 助手状态静默丢弃（`no_port`）。解耦方案见 §7.2；
3. **待播是单槽，最新覆盖旧的**：一次动作 10.04 s 期间来第三个状态，中间那个永远不播。
   实测序列里没发生（每次发布间隔 ≥ 动作时长），但快速连续的
   `done → failed → stopped` 会丢掉 `failed`。修法就是 §7.3 的优先级；
4. **窗口隐藏期不播、且消耗速率窗口**：隐藏时发 `done` 会落 `hidden` 且 3 s 内不再重发
   ——与外部 agent 那条路的语义一致（隐藏=零功耗），但也意味着"用户刚显示桌宠时不补播
   刚刚的完成"；
5. **`awaiting_plan` 的语义只到"状态值"**：`plan_mode` 的四态里有 `awaiting_approval`，
   本批在表里叫 `awaiting_plan`（桌宠侧的词），映射关系写在这份报告里而没有写成代码里的
   别名表——接线的批次要自己对齐（别在助手侧再起一套单词）；
6. **没有按"哪个会话/哪个窗口"分桶**：多会话同时跑时，后一个 `working` 会覆盖前一个的
   语义（桌宠只有一个身体，这是产品裁决，不是缺陷）；
7. **图标/气泡都没做**：本批只有动作，没有"它现在在等你批准"的文字或角标；
8. **未跑全量 pytest**（主树正跑全量，任务书禁止），未跑真机 `python -m pet`。

---

## 九、别的批次可能踩到的冲突点

1. **`pet/agent_link/__init__.py` 我改了 27 行**（顶部 1 行 import、docstring 4 行、
   `__init__` 尾部 9 行、两个新方法 13 行）。如果另一批也在动这个文件的
   `AgentLinkManager.__init__` 尾部（`set_link_next_provider` 那三行之后），冲突面就在这里；
   `_on_agent_state` 与动作池**我一个字节都没动**；
2. **新增两个模块名占了**：`pet/agent_link/assistant_mirror.py`、
   `pet/agent_link/assistant_mirror_link.py`。谁要动"助手状态"这件事，请直接用它们，
   别再起第二份映射表——否则桌宠会对同一个状态有两套答案；
3. **`assets/characters/shenshen` 的六个「工作状态-*」动作名被写进了 `ACTION_TABLE`**。
   换角色包/裁素材的批次如果把 `工作状态-雀跃庆祝` 之类的名字改掉，精确名会失效、
   退到关键词回退（`庆祝`/`垂头`…），**不会报错**——所以改名的那批请顺手跑一次
   `tests/test_assistant_mirror.py::TestActionMappingTable`；
4. **`overlay_shell.py` 的预算我没动，但 §7.3 给了"搬 `_LinkAnimChain` 出去"的方案**：
   谁先动这件事，请先在本树 `rg -n "_LinkAnimChain"` 看有没有第二处引用（当前只有
   `overlay_shell.py:344` 定义 + 驱动器里实例化两处），搬的时候把 `_LINK` 前缀的私有属性
   读写一并带走；
5. **`docs/INDEX.md` 我加了 1 行**（「PR 报告存档」段首），同段并行的批次会在同一位置冲突
   ——按行插入，别整段重写；
6. **`tests/test_architecture.py` 没碰**，但本批新增两个模块：如果后续有"`pet/agent_link/`
   只允许 N 个文件"或"模块入口必须 Qt-free"之类的守卫出现，注意
   `assistant_mirror.py` **自身一个 PySide6 import 都没有**（`grep -c PySide6` = 0，
   只有 `logging/threading/time/dataclasses/typing`），`assistant_mirror_link.py` 才
   import PySide6——切分是刻意的，别把它们合并。**一个必须说清的边界**：
   `import pet.agent_link.assistant_mirror` 会先执行父包 `pet/agent_link/__init__.py`
   （那里有 Qt），所以"零 Qt"指的是**这个文件自己的依赖面**，与包内其它子模块
   （`dsh_state.py` / `event_protocol.py`）同一口径；真要连父包也不碰 Qt，得把它挪到
   `pet/` 顶层，那是另一件事。
