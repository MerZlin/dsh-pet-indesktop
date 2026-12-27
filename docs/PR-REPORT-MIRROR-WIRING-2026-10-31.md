# 把桌宠镜像助手的六个发布点接上（P2 接线）

> **基线**：`D:/dsh-pet-wt-pipe`（本树不是 git 仓库，基线由开工前 `cp` 的
> `panel.py` 副本 + `diff -u` 数出：md5 `7b8745fb94d72c0e8828194aa59b42bf`）
> **分支**：`D:/dsh-pet-wt-pipe`（pipe 工作树）　**日期**：2026-10-31
> **范围**：2 个文件（实现 1、测试 1）+ 1 份证据脚本目录（`.scratch/mirror-wiring/`，非产品代码）
> **关联**：
> [`PR-REPORT-PET-MIRROR-2026-10-31.md`](PR-REPORT-PET-MIRROR-2026-10-31.md)（上一批：镜像内核 + Qt 半边 + 管理器入口，**发布点一行没接**）、
> [`PR-REPORT-PLAN-UI-2026-10-31.md`](PR-REPORT-PLAN-UI-2026-10-31.md)（`plan_mode` 的四态与 `awaiting_approval`）、
> [`PR-REPORT-ASK-UI-2026-10-31.md`](PR-REPORT-ASK-UI-2026-10-31.md)（`_on_ask_question` 是那一批的落点）

## 一、核心特性

**上一批交付的是一个通了但没人调用的下半截。** `pet/agent_link/assistant_mirror.py`
（450 行内核）+ `assistant_mirror_link.py`（116 行 Qt 半边）已经就位，
`AgentLinkManager.publish_assistant_state`（`pet/agent_link/__init__.py:3435`）也在，
但全仓 **0 处调用**——用户让助手去改五个文件，然后切去写文档，桌宠从头到尾没有任何反应。
本批只做一件事：**在助手的六个真实时刻各发布一条状态**，中间一层都不新造。

| # | 状态 | 落点（本树当前行号） | 触发条件 |
|---|---|---|---|
| 1 | `working` | `pet/assistant/panel.py:_send_text`（`self._dispatch_turn` 之前） | 三个派发入口（手打 / 重试 / 预热就绪补发）的**唯一**真派发点 |
| 2 | `awaiting_answer` | `panel.py:_on_ask_question`（问题卡上屏之后） | `ask_user` 工具把问题投到 GUI 线程、这一轮真的在等你回答 |
| 3 | `awaiting_plan` | `panel.py:_refresh_plan_ui → _mirror_plan_state_changed` | 计划态**变化**且新值是 `plan_mode.STATE_AWAITING_APPROVAL` |
| 4 | `done` | `panel.py:_on_finished`（`_set_busy(False)` **之前**） | 回合成功终态（`followup` 分支不在这里——那一轮还没结束） |
| 5 | `failed` | `panel.py:_on_error`（`_set_busy(False)` 之前）+ `_send_text` 的派发异常分支 | 失败终态；派发没成也按失败收口 |
| 6 | `stopped` | `panel.py:_on_stopped`（`_set_busy(False)` 之前） | 用户按停止之后的真实终态（`stop_message` 自己不是终态） |

**用户看到的变化**：助手开始跑任务 → 桌宠低头点按 / 敲键盘；模型中途问了你一句 →
桌宠头顶冒思考泡；回合里交了计划 → 桌宠原地踱步张望等你点「开始执行」；跑完 → 雀跃庆祝；
失败 → 垂头叹气冒汗；被你停掉 → 撤动作回待机。

**红线（本批用测试锁住，逐条对应 `tests/test_assistant_mirror_wiring.py`）**

1. 一个完整回合的状态序列正确（`working → 终态`），且 **`working` 排在 `service.send`
   之前**（真派发点），**同一回合不重发**；
2. **不该发的时刻一条都不发**：忙时插话不是新回合（且后续回合是同一轮工作的延续，
   既不发 `done` 也不重发 `working`）；计划态没变不重发 `awaiting_plan`
   （`_refresh_plan_ui` 每回合 / 每次配置发布 / 每次状态行刷新都会被叫一次）；
   `planning` / `executing` / `off` 一条都不发；
3. **管理器拿不到就静默降级**（四种形状：没有宿主 / legacy 宿主没这个属性 / 管理器是
   `None` / overlay 壳里也是 `None`），发布抛异常也不许穿进回合；
4. **发布非阻塞**：桌宠侧一次投递 300 ms 时，`send_message` 依旧 < 250 ms（排队到 GUI 线程）；
5. **词汇只有一套**：面板声明的六个状态必须**逐字**等于镜像内核的 `MIRROR_STATES`，
   且每个都有 `ACTION_TABLE` 条目。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/assistant/panel.py` | **+123 / −1**（6848 → 6970） | 见下（七处，按文件顺序） |

逐处说明（行号为改后值）：

1. **`panel.py:471-528`（+58）**：模块级三段东西——① 六个状态名的字面量常量
   `_MIRROR_WORKING/_AWAITING_ANSWER/_AWAITING_PLAN/_DONE/_FAILED/_STOPPED`；
   ② `MIRROR_PUBLISHED_STATES`（本模块会发布的全部状态，测试读它钉"只有一套词"）；
   ③ `assistant_mirror_manager(host)`：把面板手里的宿主对象解析成管理器**读属性的**
   解析器（legacy = 宿主自己的 `agent_link_manager`；overlay = `_OverlayChatHost._shell`
   上的 `agent_link_manager`），返回 `None` 表示静默降级。
   **为什么不在模块顶层 import 镜像内核**：`assistant_mirror` 是 `pet.agent_link` 的
   下属模块，import 会先执行父包 `__init__.py`（Qt + 四个监视器 + 桥目录读方），那笔
   成本不该回到"打开助手"的路径上（上一批报告 §八.7 已点名这件事，
   `tests/test_perf_guards.py` 的模块面断言是同一道门）。所以这里只有字符串字面量，
   对齐关系由测试钉住。
2. **`panel.py:751-754`（+4）**：`self._mirror_plan_state = ""` 一枚**闩**——上一次发布过的
   计划态。`_refresh_plan_ui` 是高频路径，没有它就会每帧发一条。
3. **`panel.py:2290-2332`（+42 / −1）**：`_refresh_plan_ui` 里把快照的 `state` 提成局部变量
   （原来两处各取一次默认值），新增 `_mirror_plan_state_changed(state)` 与
   `_mirror_publish(state)` 两个方法。后者是六个发布点**唯一**的出口：
   `assistant_mirror_manager(...)` → `publish_assistant_state(...)`，外面包一层
   `except Exception`（桌宠侧坏掉不能反过来炸助手回合）。
4. **`panel.py:2457-2460`（+4）**：`_on_ask_question` 上屏之后发 `awaiting_answer`。
   排在两条早退（"回合已经结束"、"根本没人问"）之后。
5. **`panel.py:5405-5409`（+5）**：`_send_text` 在 `self._dispatch_turn(...)` **之前**发
   `working`。放这里的理由：它是三个入口共用的唯一真派发点，而忙时插话走
   `send_message → _offer_steering` 根本到不了这里——"同一回合不重发 working"因此是
   **结构性**的，不靠调用方记性。
6. **`panel.py:5427-5429`（+3）**：派发异常分支补一条 `failed`。桌宠已经收到"在干活"，
   而这一轮没派出去；不收口它就会一直忙到下一次状态覆盖。面板这一侧说的是「失败」，
   两边必须一致。
7. **`panel.py:5656-5659` / `5780-5783` / `5837-5839`（+4 / +3 / +2）**：`_on_finished` /
   `_on_error` / `_on_stopped` 各在 `self._set_busy(False)` **之前**发终态。
   **顺序是硬要求**：`_set_busy(False)` 内部会顺手调 `_refresh_plan_ui()`（`panel.py:3351`），
   这一轮刚 `submit_plan` 交上来的计划必须成为**最新**一条状态；反过来写就是
   "先庆祝再等批准"，而庆祝那段动作会把接缝占住十秒（见 §四）。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_assistant_mirror_wiring.py` | **+452 / −0（新文件，17 条用例）** | ① 完整回合序列 + `working` 排在 `service.send` 之前；② `failed` / `stopped` 各自一条；③ 忙时插话不是新回合、后续回合不发 `done` 也不重发 `working`；④ `awaiting_plan` **只在状态变化时发一次**（连刷 5 次只出 1 条；批准/退回都不发；再次提交才再发）；⑤ 回合里交了计划 → 序列是 `working, done, awaiting_plan`（**最后一条是等批准**）；⑥ 问题上屏 → `awaiting_answer`；⑦ 四种"拿不到管理器"的形状 + 发布抛异常都静默降级；⑧ overlay 形状（替身 + **真** `app._OverlayChatHost`）都能找回管理器；⑨ 300 ms 慢桌宠下回合 < 250 ms，且排队之后真的落到 `request_link_anim`；⑩ 端到端六状态逐个命中真实动作名（`stopped` → `request_link_idle`）；⑪ 面板 `MIRROR_PUBLISHED_STATES` == 内核 `MIRROR_STATES` |

### 未改动（明确写出，避免评审误以为漏了）

`pet/agent_link/**`（另一批在改）、`pet/overlay_shell.py`、`pet/window.py`、
`pet/chat/agent_ask.py`（本批**不需要**动它：`_on_ask_question` 是它投递的落点，已在面板侧）、
`pet/chat/agent_progress.py`、`pet/chat/agent_tools.py`、`pet/chat/fs_*.py`、
`pet/assistant/assistant_styles.qss`、`settings.py`、`tests/test_architecture.py`。
**零新增配置键**、零新增设置项、零新增线程、零新增定时器。

### 证据（非产品代码，可在评审后删除）

`.scratch/mirror-wiring/` 是**新建目录**（本树不是 git 仓库，`git status` 无从查起），
与任何批次的文件都不重叠：

| 文件 | 是什么 |
|---|---|
| `shots.py` + `shots/{pet-working,pet-working-later,panel-turn,pet-awaiting-plan}.png` | 真机截图脚本与四张图（`QT_QPA_PLATFORM=windows`，真角色包） |
| `red-final.txt` | 把 `panel.py` 换回基线副本后跑**最终版**用例的原始输出（16 failed / 1 passed） |
| `acceptance-4files.txt` | 验收四件套的原始输出（262 passed） |
| `panel.diff` | `diff -u` 基线 ↔ 改后（+123 / −1，逐行可审） |
| `mutate.py` | 7 条变异检验脚本（逐个改坏再还原） |
| `perf.py` | A/B 性能探针（§四那张表的来源） |

## 三、实现要点

1. **六个发布点共用一个出口**（`_mirror_publish`）。六个调用点各自 try/except 会漏；
   一个出口保证"任意失败都不穿进回合"只需证明一次。
2. **状态词不进助手侧的映射表**。`awaiting_approval`（助手侧真源
   `pet/assistant/plan_mode.py:86`）→ `awaiting_plan`（桌宠侧的词）的**唯一**对齐点写在
   `_mirror_plan_state_changed` 的 docstring 里，并用一条测试把六个词钉死等于内核表——
   上一批报告 §八.5 明确要求接线这一批自己对齐、别在助手侧再起第三套说法。
3. **解析器只读属性、不缓存**。`agent_link_manager` 的生命周期不由面板管（`app.py`
   会在 `shutdown`/换宠时把它置 `None`，`window_optional_services` 又会懒建），缓存一份
   就会读到死对象。两次 `getattr` 的成本是 0.3 µs（§四实测）。
4. **`working` 的"不重发"是结构性的**：`send_message` 在忙时分叉给 steering，
   `_send_text` 只在新回合被调用；补发（`_send_when_ready`）与重试也各只调用它一次。

## 四、性能分析

**方法（可复现）**：`QT_QPA_PLATFORM=offscreen python <tmp>/mirror-wiring/perf.py <label>`
（A/B：把 `panel.py` 换回基线副本再跑同一条命令；脚本在
`C:/Users/me/AppData/Local/Temp/mirror-wiring/perf.py`，工作树外）。
环境：Windows 11 / Python 3.13.7 / PySide6（本机），**主树正在跑全量 pytest ⇒ 以下都是
高负载侧的读数**。样本：`_mirror_publish` n=2000（去重路径）/ n=500（放行路径），
发送耗材 n=5；构造与首发送是**单进程内各一次**（量级对齐用，不作精确结论）。

| 指标 | 接线后 | 接线前（基线） | 归属 |
|---|---:|---:|---|
| 构造 `AssistantPanel` | 436.0 ms | 506.3 ms | 既有（差异在噪声里，见下） |
| 未装配管理器时 `_mirror_publish` 一次（中位 / p95） | **0.30 / 0.40 µs** | —（方法不存在） | **新增** |
| 已装配真管理器、被去重挡掉时一次（中位 / p95） | **2.30 / 2.40 µs** | — | **新增** |
| 已装配真管理器、真的放行时一次（中位 / p95） | **5.60 / 6.90 µs** | — | **新增**（与上一批 5.1 µs 同量级） |
| 首发送（无管理器 **/** 有管理器） | 253.9 / 61.7 ms | 250.1 / 51.8 ms | 既有热路径 |
| 稳态发送中位（无管理器 **/** 有管理器） | 46.9 / 49.3 ms | 43.9 / 51.1 ms | 既有热路径 |
| 面板 `findChildren(QTimer)` 数 | 5 | 5 | 既有 |
| 线程数增量（面板构造 + 一次完整回合） | +1 | +1 | 既有（预热线程；**镜像零新增**） |

**结论（逐条）**

1. **稳态开销变了多少**：一次发布 **0.30 µs（未装配）/ 2.30 µs（去重挡掉）/
   5.60 µs（真的放行）**。触发频率由发布点决定：一个回合最多 6 次（干活 / 等你回答 /
   等你批准 / 终态 / 派发失败 / …），即**最多 ~34 µs/回合**，相对一次回合 46.9 ms
   是 **0.07%**。`_refresh_plan_ui` 上的新增成本是"一次字符串比较"（闩没变就直接返回），
   不在采样噪声内可测。
2. **新增路径的绝对成本与触发频率**：见上两行；这是**唯一**新增的代码路径。
   发送耗时接线前后差异（46.9 vs 43.9 ms）落在单样本噪声内——同一台机上主树正在跑
   全量，稳态本身在 42–53 ms 之间摆；`tests/test_perf_guards.py` 的两道闸门
   （构造中位 ≤ 700 ms、首发送 ≤ 稳态 × 10）本批复跑仍绿（§六）。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**都没有**。发布只做三次
   `getattr` + 一次字典查表 + 一次 `Signal.emit`（`QueuedConnection`，投递在 GUI 线程，
   桌宠侧慢会被排队吸收——300 ms 慢桌宠下 `send_message` 仍 < 250 ms 是测试钉死的）。
   计划态那一条**不新增读盘**：它复用 `_refresh_plan_ui` 已经读到的那份快照
   （`plan_mode.state_of` 中位 0.33 ms 的老成本一分没加）。面板定时器数 5 → 5，
   线程增量 +1 → +1（都是既有的预热线程）。
4. **内存与缓存有没有增长**：新增一枚字符串（`_mirror_plan_state`，4 个可能取值）与
   六个模块级常量；镜像内核自己的记账表上一批已量过（10 万次发布后
   `tracked_states=6`、`reasons` 仍 7 键、堆增量 1.1 KiB）。本批没有新增任何随对话增长的容器。

## 五、实机运行记录

**本机真实环境**（不是 CI、不是 offscreen）：
`QT_QPA_PLATFORM=windows python .scratch/mirror-wiring/shots.py`
（真 `MovieLibrary(character_id="shenshen")` + 真 `PetWindow` + 真 `AgentLinkManager`
+ 真 `AssistantPanel`；**只走面板的发布点**，不手调管理器）

真实输出（节选，`.scratch/mirror-wiring/shots/` 下三张图）：

```
"working": {
  "anim": "工作状态-忙碌点按",
  "frame_a": 16, "frame_b": 28, "frames_advanced": true,
  "pet_png": [461, 281, 19180],          # 461×281，非透明像素 19180
  "panel_state": "正在处理…",
  "mirror": {"attempts": 1, "accepted": 1, "delivered": 1, "last_state": "working"}
}
"awaiting_plan": {
  "anim": "工作状态-原地踱步张望",
  "pet_png": [461, 281, 18958],
  "panel_state": "完成", "plan_state": "awaiting_approval",
  "publish_order": ["working", "done", "awaiting_plan"],
  "publish_to_anim_switch_s": 8.881,
  "mirror": {"attempts": 3, "accepted": 3, "delivered": 3, "last_state": "awaiting_plan"}
}
```

- **用户可见行为的确认**：`panel.send_message()` 之后桌宠切到 `工作状态-忙碌点按`，
  并且在**真的动**（0.5 秒里帧号 16 → 28；两张 `pet-working*.png` 的非透明像素
  19180 与另一张不同 ⇒ 不是一张静止的首帧）。面板同一时刻写着「正在处理…」。
  `awaiting_plan` 那张（`pet-awaiting-plan.png`）桌宠换成踱步姿势（非透明像素 18958），
  面板写着「完成」+ `plan_state=awaiting_approval`——即"回合做完了，现在等你批准"。
  三张图逐张看过：真角色渲染（461×281，非方块、非占位），面板是真实中文字形。
- **边界与失败路径**（离屏用例里全都有，真机只验了正常路径）：四种"拿不到管理器"的
  形状、发布抛异常、300 ms 慢桌宠都是 `tests/test_assistant_mirror_wiring.py` 的断言。
- **`awaiting_answer` 的真机时刻没截图**：真实 `ask_user` 需要模型在回合里主动问一句，
  本批没有接真 provider 的脚本（`tests/test_assistant_ask_ui.py` 里有真 provider 的
  端到端用例，走的是同一个 `_on_ask_question` 落点，本批新增的断言在离屏用例里）。

### 必须如实记录的既有语义（**不是本批的 bug，也不许当已解决**）

- 真角色包每段「工作状态-*」动作 **10.04 s**（`MovieLibrary.frames=241`，
  `duration=10.04s`；`工作状态-垂头叹气冒汗` 是 118 帧 / **4.92 s**），
  而接缝 `request_link_anim` 的语义是**一次性动作播放中不打断、存为待播（最新覆盖旧的）**
  （`pet/window.py:1757`）。所以：
  - **状态切换实测要等 10.05–10.08 s**（本批真机实测：`awaiting_plan` 发布到桌宠真的
    换动作 **8.881 s**，等于 10.04 s 减去那一段已经播过的 1.159 s）；
  - **`awaiting_answer` 会晚约 10 秒出现**（问题卡已经上屏、面板写着"等你回答"，
    桌宠可能还在播上一段"忙碌点按"）；
  - 待播是**单槽**：10.04 s 内来第三个状态，中间那个永远不播（上一批 §八.3 已记）。
  修法在上一批报告 §7.3（给接缝加优先级，先搬 `_LinkAnimChain` 减 39 行再加 12 行，
  净 −26 行 ⇒ `overlay_shell.py` 预算不升反降）。**那要动 `overlay_shell.py` 与
  `window.py`，不在本批范围内。**

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/assistant/panel.py tests/test_assistant_mirror_wiring.py` / `python -m ruff check pet/ tests/` | `All checks passed!` |
| 先红 | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_mirror_wiring.py`（把 `panel.py` 换回基线副本跑**最终版**用例） | **16 failed, 1 passed**：失败全部是 `AttributeError: 'AssistantPanel' object has no attribute '_mirror_publish'` 及由此产生的断言失败；唯一过的是 `test_a_manager_that_raises_does_not_break_the_turn`（基线里根本没有发布调用，它自然绿——**这条由变异 M4 负责咬住**） |
| 后绿 | 同上（实现就位后） | **17 passed in 9.02s** |
| 验收四件套（任务书指定） | `... tests/test_assistant_mirror_wiring.py tests/test_assistant_mirror.py tests/test_assistant_panel.py tests/test_perf_guards.py` | **262 passed, 2 warnings in 79.94s**（收尾复跑一次：**262 passed in 68.22s**） |
| 相邻切面 | `... tests/test_assistant_plan_ui.py tests/test_assistant_ask_ui.py` | **26 passed** |
| 助手家族一轮（13 个文件） | `... test_assistant_{ask_ui,plan_ui,plan_mode,rewind_ui,rewind_wiring,rewind_dirs,turn_rewind,slash_ui,slash_commands,settings,visual_tokens,startup2,attachment_documents}.py` | **381 passed in 141.85s** |
| 骨架/纪律 | `... tests/test_assistant_s6.py tests/test_architecture.py tests/test_pr_report_discipline.py` | **474 passed** |
| 全量 | 未跑（主树正在跑全量，任务书禁止） | — |
| 断言有效性 | 7 条变异（工作树外的脚本，逐条改坏再还原） | **7/7 咬住**：M1 计划态闩失效→红；M2 `done` 移到 `_set_busy` 之后→红；M3 删 `awaiting_answer` 发布点→红；M4 拆掉外层异常兜底→红；M5 拆掉 overlay 的 `_shell` 一跳→红；M6 删 `working` 发布点→红；M7 `stopped` 发改成 `done`→红 |

**改写既有断言：0 处；删除既有断言：0 处。** 本批的新用例全部是新增文件
（`tests/test_assistant_mirror_wiring.py`），没有动任何既有测试。

## 七、已知限制与后续

1. **镜像仍随「Agent 联动」模块开关生死**（装配点挂在 `AgentLinkManager` 上，
   上一批 §7.2）：联动停用 ⇒ 助手状态静默丢弃（`no_port`）。解耦要动
   `pet/window_optional_services.py` 与 `pet/multi_window_shared.py`（两个别的批次的文件），
   且需要一条独立的特性开关裁决——**本批不做**。
2. **接缝的单槽与「不打断」没有变**：状态切换仍要等上一段动作播完（§五末），
   `awaiting_answer` 会晚约 10 秒。要压短只能走 §7.3 的优先级方案（动 `overlay_shell.py`
   与 `window.py`），不在本批范围。
3. **没有按"哪个会话/哪个窗口"分桶**：多会话同时跑时后一个 `working` 覆盖前一个的语义
   （桌宠只有一个身体，上一批 §八.6 的产品裁决）。
4. **overlay 拓扑只在离屏用例里验过**（真 `app._OverlayChatHost` + 真类），
   **没有真机多宠截图**（本批真机只跑了 legacy 拓扑）。
5. **`awaiting_answer` 的真机现场没截图**，理由见 §五。
6. **未跑全量 pytest、未跑真机 `python -m pet`**（任务书禁止 / 未要求）。
7. **计划态"没变就不发"的一个副作用**：计划停在 `awaiting_approval` 时又跑了一个别的
   回合，那个回合结束会发 `done`（庆祝），而「等批准」**不会**因此重发一遍（状态确实没变，
   任务书要求"只在状态变化时发一次"）。桌宠此刻的表情与"你还有个计划没批准"不完全一致，
   但面板上的计划卡与态标仍是真实事实。要"每回合结束都提醒一次"必须改闩的语义（按回合
   而不是按状态去抖），本批不做——那会把"每帧重发"的风险重新引进来。
8. **面板侧的闩是"每面板一份"**：换会话/重开面板时若目标会话正处于 `awaiting_approval`，
   会再发一条 `awaiting_plan`（对该面板而言这确实是"状态变了"）。若将来觉得吵，
   正确的改法是把闩挂到镜像内核（按会话分桶），不是在这里加特例。

## 八、风险与回滚

- **影响面**：只有助手面板的六个时刻各多一次微秒级调用；`pet/agent_link/**`、
  `overlay_shell.py`、`window.py` 一行未动，外部 agent（DSH / Claude / Cursor /
  OpenCode）那条链路完全没碰（`tests/test_assistant_mirror.py` 的
  `TestExternalAgentChainUnchanged` 四条仍绿）。
- **开关**：没有新键。桌宠不响应只可能是「Agent 联动」整体停用或桌宠没装配接缝
  （那时如实落 `no_port`，不弹窗、不重试）。
- **回滚**：删掉 `panel.py` 里七处 `_mirror_publish(...)` 调用 + 模块级那一段
  （`assistant_mirror_manager` / `MIRROR_PUBLISHED_STATES` / 六个常量）+ 那枚闩，
  即回到本批基线（`diff -u` 的 +123/−1 全部集中在这几处，没有插进任何既有分支的
  判定条件里）。没有落盘数据、没有配置迁移、没有需要清理的残留态。
