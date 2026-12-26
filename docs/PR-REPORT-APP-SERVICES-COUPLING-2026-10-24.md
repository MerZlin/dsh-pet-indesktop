# `app.py` 服务装配族三处窄耦合的收口（4.5.0 C 线）

> 基线 `d86e5d97`（`refactor/45-c-app-services`，基于 main）；本次改动是同一分支上的
> 单个本地提交，标题 `refactor(services): 音频通道的判据/让位/同步按使用者登记收口`
> （未 push、未开 PR）。
> 前序：[`PR-REPORT-SETTINGS-DOMAIN-SPLIT-2026-10-24.md`](PR-REPORT-SETTINGS-DOMAIN-SPLIT-2026-10-24.md)
> （C 线第 2 项首域）、首拆登记处 `pet/services/__init__.py`。

## 0. 一句话

`AppShell` 服务装配族首拆时留下的三处「反向读」——通道判据点名另外三个族的 speak
判据、节日同步末尾直接调通道同步、让位钩子摸 `festival_service`——按**谁提供判据谁
声明**收口：三个族各自把判据登记在自己的装配类上，通道只保留聚合规则（并集 / 单钩子
注入 / 「使用者变了」一个收口动作）。零行为变化：真 `AppShell` 的 13 组配置组合 ×
16 个观测量在两棵树上逐字节相同（md5 `355c1710…`），`app.py` 一行未动。

## 1. 三处耦合：原来谁拥有 / 为什么搬 / 搬后谁唯一拥有

### 1.1 通道判据反向读另外三个族（`_chime_wanted`）

- **原来谁拥有**：判据「节日语音 / 抽签语音 / 待办播报要不要念」写在各自模块
  （`festival.py` / `divination.py` / `todo.py`），但**"它们算不算通道存在的理由"**
  写在 `voice.py`：`_chime_wanted` 用一条 `or` 链逐个点名
  `_festival_speak_wanted` / `_divination_speak_wanted` / `_todo_speak_wanted`。
  于是改一族的判据名、或给通道加第七个使用者，都要回来改通道模块。
- **为什么搬**：这条并集是**聚合规则**（谁的"要念"都算），不是通道的知识产权；
  通道真正需要的只是"有哪些使用者、按什么次序问"。知识留在使用者的文件里，通道
  读登记即可——拆开之后「模块关了还会不会留下一条音频通道」这类问题只需看一处。
- **搬后谁唯一拥有**：
  - `festival.py` / `divination.py` / `todo.py` / `voice.py` 各自在装配类上声明
    `CHIME_SPEAK_PREDICATES = ((次序, 谓词方法名), ...)`；
  - 新模块 `pet/services/chime_consumers.py` 唯一拥有**解析规则**（MRO 上只认本类
    声明、去重、按登记次序排序）；
  - `voice.py` 只剩"报时自带开关 | 登记谓词的并集"，一个模块名都不再出现。

### 1.2 节日 → 通道的联动（`_sync_festival_service` 末尾）

- **原来谁拥有**：`festival.py` 末尾直接调 `self._sync_chime_service()`——它知道
  通道的同步动作叫什么；"要不要起/停通道、要不要连带走回复朗读器"的顺序实现却在
  `voice.py`。
- **为什么搬**：起/停通道是**通道的收口决定**，节日的知识只是"我这个使用者变了"。
  改名前节日要跟着通道的方法名走。
- **搬后谁唯一拥有**：`voice.py` 新增 `_chime_consumers_changed()`（唯一调用点是
  `_sync_festival_service` 末尾），`festival.py` 只陈述事实。
  **调用本身没有删除，也不该删除**：
  - 托盘开关 `_toggle_flag("festival_reminder_enabled", self._sync_festival_service)`
    只同步节日，通道靠这一次连带同步收敛；
  - 两条保存链的次序是 **chime 在前、festival 在后**
    （`PetInstance._modern_settings_finished` 的兜底序列 `app.py:1160-1163`、
    `_apply_external_config_change` 的 `app.py:1760-1765`），删掉这次同步会让
    「关掉节日语音后通道仍活着」重新出现。那属于行为变化，不在本刀范围。

### 1.3 让位钩子读 `festival_service`（`_ensure_chime_service`）

- **原来谁拥有**：`_chime_should_yield` 写在 `voice.py`，函数体伸手读
  `self.festival_service.should_speak_at(slot)`——通道模块知道节日族的字段名与
  服务方法名。
- **为什么搬**：「这一分钟要不要让位」的答案只取决于节日提醒自己的状态（今天是否
  节日、是否设定点、`festival_reminder_speak`），所以判据归节日；通道只需要"往
  `yield_slot` 里注入一个可调用对象"，不需要知道是谁在回答。
- **搬后谁唯一拥有**：实现 `_chime_should_yield` 搬进 `festival.py`（逐字同一实现，
  含"服务没建 ⇒ 不让位"）；`festival.py` 声明 `CHIME_YIELD_HOOK = "_chime_should_yield"`，
  `voice.py` 用 `chime_consumers.yield_hook(self)` 注入。
  该方法仍可经 `AppShell` 继承访问，历史调用面（含
  `tests/test_voice_chime_service.py:738`）无需改动。

## 2. 修改文件说明

| 文件 | 改动 | 为什么 |
| --- | --- | --- |
| `pet/services/chime_consumers.py`（**新增** 75 行） | 定义两个登记项名字与两个解析函数 `speak_predicates` / `yield_hook`；零运行期 import | 通道侧的**唯一**聚合规则实现；零 import 才能保证 no-chat 打包变体单独导入、不拖进 `pet.chat`/Qt |
| `pet/services/voice.py`（+40 −18，336 → 358） | ① 声明 `CHIME_SPEAK_PREDICATES = ((30,…),(60,…))`；② `_chime_wanted` 改为「自带开关 → 遍历登记谓词」；③ `_ensure_chime_service` 用 `yield_hook` 注入；④ 新增 `_chime_consumers_changed`；⑤ 删除 `_chime_should_yield`（搬去节日族）；⑥ 模块 docstring 补第二刀口径 | 通道不再点名任何别的族，只执行聚合 |
| `pet/services/festival.py`（+37 −7，95 → 125） | ① 声明两个登记项；② 收入 `_chime_should_yield`；③ 末尾调用改为 `_chime_consumers_changed()`；④ docstring 补交界说明 | 节日的判据/让位答案与节日状态同处一个文件 |
| `pet/services/divination.py`（+4，76 → 80） | 声明 `CHIME_SPEAK_PREDICATES = ((40, "_divination_speak_wanted"),)` | 抽签语音要不要念是抽签的事 |
| `pet/services/todo.py`（+4，94 → 98） | 声明 `CHIME_SPEAK_PREDICATES = ((50, "_todo_speak_wanted"),)` | 同上 |
| `pet/services/__init__.py`（+23 −10，43 → 56） | 表里加 `chime_consumers.py` 一行、festival 行补「报时让位判据」；「未解耦清单」改写为「已收口 + 保留理由」 | 登记处必须与代码同真；留着旧清单会变成误导 |
| `tests/test_app_services_coupling.py`（**新增** 267 行，10 个函数 / 14 例） | 三处耦合各自的「行为等价 + 所有权收口」回归 | 见 §3 |
| `docs/PR-REPORT-APP-SERVICES-COUPLING-2026-10-24.md` + `docs/INDEX.md` | 本报告与索引登记 | 交付证据纪律 |

**行数账**：`pet/app.py` 4978 → 4978（**0**，本刀没有改它；首拆 5315 → 4978 是上一刀）。
`pet/services/` 合计 886 → 1034 行，全部增量在**登记声明 + 所有权说明 + 搬过来的
让位实现**，没有压行、没有合并语句、没有删注释。未改：`pet/overlay_shell.py`、
`pet/chat/widgets.py`、`pet/modern_settings_dialog.py`、`pet/settings_domains/`、
`AGENTS.md`、任何行数预算常量。

## 3. 零行为变化证据

### 3.1 双树等价探针（真对象，13 组配置 × 逐字段比对）

做法：`git archive HEAD` 导出一棵**未改动**的基线树（`/tmp/dsh-base`），两棵树跑
**同一份**探针脚本（每个组合真构造 `AppShell` + 真 `Config`），输出每行一个 JSON，
直接 `diff`。

覆盖：`voice_chime` / `festival`（开/关 × speak 开/关）/ `divination` / `todo` /
`self_talk`（每宠键）/ 全开 / 全关 / 空配置，共 13 组。每组记录：装配后、节日同步后、
通道同步后、全同步后、关掉节日语音后 5 个快照（通道是否存在且在跑、三个服务是否存在、
`_chime_wanted()`），让位钩子的可调用性 + 4 个槽位结论（经钩子与经 `_chime_should_yield`
两路），`festival_service.should_speak_at` 的 4 槽结论，以及**启动链 / 保存链 / 释放链**
逐调用后通道状态。

```
$ diff probe-base.jsonl probe-new.jsonl && echo IDENTICAL
IDENTICAL
$ md5sum probe-*.jsonl
355c17101cdd110906f97d4ef4483ea8 *probe-base.jsonl
355c17101cdd110906f97d4ef4483ea8 *probe-new.jsonl   （16040 字节 / 13 行）
```

探针是临时文件，未进提交。

### 3.2 新回归：先红后绿

`tests/test_app_services_coupling.py` 的 14 例分两类：**行为**（并集仍覆盖六个
consumer、节日开关收敛到通道、让位钩子是节日的活判据）与**所有权**（通道模块不再点名
别的族、登记次序 = 拆前 `or` 链、钩子归节日族、登记是唯一通路）。

在**未改动的基线树**上（只额外放入新增的零依赖模块 `chime_consumers.py`，否则测试
在收集期 ImportError —— 这本身也是"机制原先不存在"的证据）：

```
$ cd /tmp/dsh-base && pytest -q tests/test_app_services_coupling.py
6 failed, 8 passed
FAILED test_voice_assembly_no_longer_names_the_other_assemblies
FAILED test_yield_hook_is_owned_by_the_festival_assembly
FAILED test_speak_predicate_registration_order_matches_the_or_chain
FAILED test_declaration_is_the_only_way_a_consumer_reaches_the_union
FAILED test_festival_speak_change_converges_through_the_channel_seam
FAILED test_injected_yield_hook_answers_from_live_festival_state
```

红的是 6 条**机制/所有权**断言，绿的 8 条全是**行为**断言——正是"行为没变、所有权
变了"的签名。同一份文件在新树上 14 passed。

### 3.3 次序不是自由变量

登记用显式号码（20/30/40/50/60，报时自带开关在链首），不是靠 MRO 顺序：布尔并集虽
可交换，但"哪条判据先被问"决定了异常传播次序与配置读失败的可见位置。新用例
`test_speak_predicate_registration_order_matches_the_or_chain` 逐位比对 5 个 bound
method 的身份，锁死与拆前 `or` 链同序。

## 4. 性能分析

环境：本机 Windows / CPython 3.13.7 / offscreen；真 `AppShell` + 真 `Config`；
`timeit` 5 轮取中位，单轮 `_chime_wanted` 5000 次、`_sync_chime_service` 20 次。
两棵树各跑一遍（`probe_timing_tmp.py`，临时文件未进提交）。

| 量 | 拆前 | 拆后 | 差 |
| --- | ---: | ---: | ---: |
| `_chime_wanted()`（命中第 2 条就短路：开节日语音） | 0.499 µs | 3.837 µs | **+3.34 µs** |
| `_chime_wanted()`（全关 = 默认安装形态，问完 6 条判据） | 5.678 µs | 9.227 µs | **+3.55 µs** |
| `chime_consumers.speak_predicates(shell)`（5 条登记解析） | — | 3.421 µs | 新增固定成本 |
| `chime_consumers.yield_hook(shell)`（每次建通道一次） | — | 0.776 µs | 新增固定成本 |
| `_chime_should_yield(slot)`（含 `festival_service.should_speak_at`） | 3503 µs | 3566 µs | 噪声内（差值 <2%，同一实现） |
| `_sync_chime_service()`（一轮保存链里的通道同步） | 18.27 µs | 23.62 µs | 噪声内（同批 16.96 vs 18.22 的上一轮结果反向，多次采样不显著） |

逐条回答纪律要求的五个问题：

- **稳态开销**：`_chime_wanted()` **每调用 +3.5 µs**，来源是每次现场解析 5 个 bound
  method（MRO 走查 + `getattr`），即 **≈0.7 µs/条登记**。**没有缓存**是有意的：声明
  是类级事实、改了就要立刻生效（`test_declaration_is_the_only_way_a_consumer_reaches_the_union`
  正是靠这一点证明登记不是装饰）；缓存名字会把这条语义变成"重启才生效"。
- **新增路径成本与触发频率**：`_chime_wanted()` 不在 20s tick 上，只在
  `assemble_voice`（每壳 1 次）、`_sync_chime_service`（每次保存/托盘 toggle/外部配置
  变更 1 次）里被调。按一次保存约 10 次计，**一次保存多花 ≈0.035 ms**，相对
  `_sync_chime_service` 自身 18–24 µs × 同次数是同量级；相对一次保存链的毫秒级动作可
  忽略。`yield_hook` 只在建通道时解析一次（0.8 µs）。
- **有无新的系统调用 / 网络 / 磁盘 / 线程**：**零**。新模块没有 import、没有 I/O；
  本刀只搬调用关系。
- **内存有无增长**：每实例零新增容器（登记是类属性常量元组，解析结果是每次调用临时
  列表，调用结束即释放）；`pet/services/chime_consumers.py` 75 行纯函数，导入后常量
  2 个字符串 + 2 个函数对象，实测可忽略（无 tracemalloc 级增长）。
- **回退路径**：删掉新模块即可回到"通道点名"的旧形态（调用面未变，`AppShell` 上的
  方法签名一个没改），本次改造不产生不可逆的数据或配置格式。

## 5. 实机运行记录

本机（Windows 10 / Python 3.13.7 / offscreen Qt / 真 `AppShell`、真 `Config`、真
`VoiceChimeService`、真 `FestivalReminderService`、真 `TodoReminderService`）：

1. 基线聚焦（改动前，10 个文件）：`pytest -q tests/test_architecture.py
   tests/test_feature_modules_gating.py tests/test_feature_gate_guards.py
   tests/test_process_service_identity.py tests/test_voice_chime.py
   tests/test_voice_chime_mimo.py tests/test_voice_chime_service.py
   tests/test_voice_chime_settings_layout.py tests/test_festival.py
   tests/test_festival_settings_layout.py` → **638 passed**（66.04 s）。
2. 改动后同批 + 新回归（11 个文件） → **652 passed**（69.59 s）= 638 + 14 新例。
3. 直接受改名影响的相邻族：`tests/test_agent_settings_hot_reload.py
   tests/test_background_service_gates.py tests/test_harness_ownership.py
   tests/test_requested_regressions.py tests/test_self_talk_voice_precache.py
   tests/test_settings_process_isolation.py tests/test_todo_reminder.py
   tests/test_click_self_talk_speech.py tests/test_chat_reply_voice.py
   tests/test_app_lazy_imports.py tests/test_divination_service_timers.py`
   → **282 passed / 1 skipped**（85.81 s）。这些用例里
   `shell._sync_chime_service = lambda: None` 这类旧桩**无需修改**——
   `_chime_consumers_changed` 委托 `self._sync_chime_service()`，实例桩照旧生效。
4. `python -m ruff check pet tests tools` → `All checks passed!`；
   `python -m py_compile`（5 个实现文件 + 新测试）→ OK；
   `git diff --check` → 干净。
5. 双树等价探针与红/绿对照见 §3（同为真对象、本机执行）。
6. **未跑全量套件**（按指令只跑聚焦族）；真实可见窗口未起、未截图。

## 6. 未验与风险

- **未验：全量 pytest**。聚焦 652 + 相邻 282 覆盖了 `_chime_wanted` / 让位钩子 /
  三条同步链的全部调用方（`grep -rn "_sync_chime_service\|_sync_festival_service" pet/ tests/`
  逐个落地过），但没有全量跑；合并前建议主树补一次全量。
- **未验：真机可见窗口与声音**。让位行为用真服务对象 + 打桩 `_fire` 的既有用例覆盖，
  本机没有起可见窗口听"这一分钟只有节日说话"。
- **风险（有意保留）**：`_sync_festival_service` → 通道同步仍是**同步调用**，节日族
  仍要通知一个人。真正去掉这次调用需要把三处保存链的次序重排或改成事件化，那会把
  "保存设置后立刻收敛"变成异步——风险大于收益，本刀不做（理由写在
  `pet/services/__init__.py`）。
- **风险（口径）**：`yield_hook` 找不到登记时返回 `None`，而拆前永远注入一个 bound
  method。生产宿主只有 `AppShell`（恒有节日族），两者等价；但**只实现 `VoiceAssembly`
  的子类**（本仓库目前只出现在新用例里）现在会拿到 `None`——通道既有语义就是"没有
  钩子 = 不让位"，因此不是行为退化，已用 `test_yield_hook_is_none_when_nothing_registers_it`
  把这个语义钉住。
- **新增成本**：`_chime_wanted()` +3.5 µs/次（§4）。若将来有人把 `_chime_wanted` 挪到
  定时器上，需要重新评估（那时的正解是按类缓存 + 显式失效，不是现在这个现场解析）。

## 7. 先例（可复用的教训）

1. **并集是可交换的，求值次序不是**。把 `or` 链改成"遍历登记"时，把次序显式登记下来
   （号码/优先级），否则"谁先抛异常"这种可观测行为会跟着实现走。守卫要逐位比对
   bound method 身份，而不是"和为真"。
2. **反向读是一种所有权错误，不是风格问题**。`A` 点名 `B._private_predicate`，等于
   `A` 帮 `B` 记住了实现细节；正解是让 `B` 在类上声明（类级、导入期即可用），而不是
   让 `A` 猜或者搞运行期注册——运行期注册会被"装配顺序早于装配"吃掉（本仓
   `assemble_voice` 早于 `assemble_festival`）。
3. **"通知"与"决定"要分开**。使用者只该说"我变了"，起/停的收口顺序只有一份实现；
   但**通知本身不能为了"解耦"删掉**——先去看每个调用点的次序，本仓有两条链是
   chime 在 festival 之前，删了就是行为变化。
4. **红/绿要按断言类型分层看**。同一份新测试在旧代码上 6 红 8 绿：绿的全是行为、
   红的全是所有权——这比"全绿"更能说明这是一次纯结构改造。
5. **零依赖的新模块是打包承诺的机器化表达**。`chime_consumers.py` 连 `import` 都不许有
   （只有 `__future__`），no-chat 变体就不可能在导入期被它拖进 Qt/`pet.chat`。
