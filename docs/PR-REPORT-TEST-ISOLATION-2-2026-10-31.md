# PR 报告：顺序/环境依赖型红的收口（测试隔离 · 第二批）

> **工作树**：`D:/dsh-pet-wt-pipe`（本树无 `.git`，增删由开工前 `cp` 的基线 `.scratch/test-isolation-2/baseline/` 用 `diff -U0` 数出）
> **日期**：2026-10-31　**基线**：全量 `14565 passed / 18 skipped`（任务书给定，本批未复跑全量）
> **范围**：9 个测试文件（**产品代码 0 行**）＋ 本报告 ＋ `docs/INDEX.md` 一行
> **关联**：`D:/dsh-pet-wt-cpu/.scratch/isolation-audit/ISOLATION-AUDIT-2026-10-31.md`（取证源，689 行）、
> `docs/PR-REPORT-TEST-ISOLATION-2026-10-31.md`（第一批，只修了 A5 那一条）

## 一、结论摘要

审计（`ISOLATION-AUDIT-2026-10-31.md` §2）点出 **7 条实测可翻转**的顺序/环境依赖红。
本批把 7 条全部收掉，**每一条都先复现红、再修、再用同一个污染探针证明不翻转**：

| # | 用例 | 机制 | 修法（一类加固） |
|---|---|---|---|
| H1 | `test_scheduler_panel.py::test_confirm_round_trip_from_a_worker_thread` | 按 `topLevelWidgets()` + 类型过滤找"这次的卡"，抓到上个用例遗留的同类卡 | **唯一标识**：构造即登记（`_Tracked` 子类），只点自己那张 |
| H1b | `test_confirm_surface_parent.py::test_schedule_confirm_shows_with_a_qobject_parent` | 同族（审计判它"免疫"，本批实测**仍会红**：2 次 1 红 1 绿） | **开工前集合差**（`exclude=before`）+ 前置断言 |
| H2 | `test_assistant_plan_mode.py`（`_plan` 全文件） | `now or datetime.now()` + `%H:%M` 分辨率 ⇒ 两次构建跨分钟不等 | **去掉时间依赖**：`_plan(now=FROZEN_NOW)`，全文件 42 条共用 |
| H3 | `test_assistant_plan.py`（`_plan` / `build_assistant_messages`） | 同上（三次现取时钟） | 同上（`NOON` 常量）；顺带清掉同文件第二条同类红 |
| H4 | `test_chat_roleplay_state.py::_system` | 同上（1 基线 + 6 对照） | `_system` 里 `kwargs.setdefault("now", NOW)` |
| H5 | `test_chat_memory.py::test_begin_generation_injects_memory_into_system` | **用例构建 vs 产品真实发送路径**各取一次时钟 | **钉模块时钟**（fixture 替换 `pet.chat.prompt.datetime`） |
| H6 | `test_agent_timeline.py`（H6 那条 + 全文件 19 处取日期） | `datetime.now().date()` 与 `load_day` 内部 `now` 差一次，跨午夜换边 | **只取一次时刻**：`FROZEN_NOW`/`TODAY`，26 处 `load_day` 全传 `now=FROZEN_NOW` |
| H7 | `test_assistant_s6.py` 性能绊线 | 一条 45 ms 墙钟断言混着"构造"与"真显示"，后者平台相关 | **拆两条腿**（构造腿 / 真显示腿，见 §四） |
| M1 | `test_island_chat.py:467/542` 假绿 | `activeWindow() is not bubble` 在污染下由**别人**的窗口满足 | **显式建立前置条件**：记下锚点，断言"没被换掉" |

**红线**：`pet/assistant/panel.py`、`commands.py`、`slash_palette.py`、`agent_tools.py`、
`settings.py`、`agent_write.py`、`exec_trust.py` 一字未动；`pet/assistant/prompt.py` 与
`pet/chat/prompt.py` **也没动**（md5 与开工前逐字节相同：`7eccd362…` / `ebfabb4f…`）——
本批一次都不需要改产品行为。

## 二、修改文件说明

| 文件 | 增删 | 行数 | 改动意图 |
|---|---|---:|---|
| `tests/test_scheduler_panel.py` | +22 / −8 | 256 → 274 | H1：卡按**构造登记**认领（`_Tracked` 子类 + `created` 列表），不再扫 `topLevelWidgets()`；补 `len(created) == 1` 与 `isVisible()` 两条前置断言 |
| `tests/test_confirm_surface_parent.py` | +17 / −6 | 223 → 235 | H1b：`_schedule_dialogs(exclude=…)` 用**开工前集合差**；`len(mine) == 1` 前置断言；清理循环同样排除别人的卡 |
| `tests/test_assistant_plan_mode.py` | +11 / −2 | 579 → 589 | H2：`FROZEN_NOW` 模块常量 + `_plan(..., now=FROZEN_NOW)` 默认值（覆盖全文件 42 条）；H2 那条加注释说明为什么 |
| `tests/test_assistant_plan.py` | +14 / −5 | 825 → 835 | H3：`NOON` 常量；`build_assistant_messages(..., now=NOON)` ×3；`_plan(...)` 也默认 `now=NOON`（清掉同文件 `test_tools_off_is_byte_identical_and_writes_nothing` 那条同类红） |
| `tests/test_chat_roleplay_state.py` | +7 / −0 | 2836 → 2845 | H4：`NOW` 常量 + `_system()` 里 `kwargs.setdefault("now", NOW)`（7 次构建全部钉住） |
| `tests/test_chat_memory.py` | +25 / −1 | 978 → 1009 | H5：`frozen_prompt_clock` fixture（把 `pet.chat.prompt.datetime` 换成钉死的子类），目标用例显式取用它 |
| `tests/test_agent_timeline.py` | +56 / −46 | 534 → 545 | H6：`FROZEN_NOW`/`TODAY` 一次取定；20 处 `datetime.now().date()` → `TODAY`；26 处 `load_day(...)` 全补 `now=FROZEN_NOW`；H6 那条两处 `now=datetime.now()` → `now=FROZEN_NOW` |
| `tests/test_island_chat.py` | +13 / −2 | 919 → 930 | M1：两处否定式改"锚点身份"（`anchor = activeWindow()` → 断言 `is anchor`），并补 `anchor is not bubble` 前置 |
| `tests/test_assistant_s6.py` | +82 / −27 | 1759 → 1817 | H7：一条墙钟用例拆成**两条腿**（构造 45 ms / 真显示按平台 70·110 ms）；取样器加 `show_panel=False` 参数；抽出 `_a5tail2_stats` |
| `docs/INDEX.md` | +1 / −0 | — | 「PR 报告存档」登记一行 |

**未改动（刻意）**：`pet/assistant/prompt.py`、`pet/chat/prompt.py`（本可加 `now` 注入点，
但两个模块本来就收 `now=`，测试侧传参即可 ⇒ 不动产品）；`tests/test_assistant_panel.py`
（审计判 M2 未翻转，且不在本批允许清单）；`tests/test_chat_window_lifecycle.py`（M4 未实测翻转）；
`tests/test_scheduler_todo.py`（M5 跨午夜，不在允许清单，登记为待办，见 §七）。

## 三、实现要点：逐条「原文 → 新断言 → 理由」

> 纪律：改写不许删。下面每一条的左列都是**逐字原文**，右列是替代它的新断言（原断言的
> 语义全部保留，只是换了更强的载体）。

### 3.1 H1 `tests/test_scheduler_panel.py::test_confirm_round_trip_from_a_worker_thread`

| | 内容 |
|---|---|
| 原文 | `dialogs = [w for w in QApplication.topLevelWidgets() if isinstance(w, create_confirm.ScheduleConfirmDialog)]`；`assert dialogs, "确认卡没建出来"`；`dialogs[0].deny_button.click()` |
| 新断言 | 构造期登记：`class _Tracked(real_dialog)` 的 `__init__` 里 `created.append(self)`；`assert created, "确认卡没建出来"` ＋ `assert len(created) == 1, "前置条件：本次只该建一张卡…"` ＋ `assert this_card.isVisible(), "前置条件：本次这张卡得真在屏幕上"`；`this_card.deny_button.click()` |
| 理由 | 类型过滤**只看类型、不看归属**：关掉的卡在 `deleteLater` 派发之前仍留在 `topLevelWidgets()` 里（本仓 `test_confirm_surface_parent.py:68` 自己的注释就写着这句话）。抓到旧卡 ⇒ 点它只结算旧卡 ⇒ 本次请求无人回答 ⇒ 超时 → `no_surface`（实测红在 `assert None == 'deny'`，离真因很远）。构造登记给"这一张"一个唯一身份，顺带用 `len == 1` 把"前置不成立"和"产品坏了"分开 |

### 3.2 H1b `tests/test_confirm_surface_parent.py::test_schedule_confirm_shows_with_a_qobject_parent`

| | 内容 |
|---|---|
| 原文 | `assert _pump(qt_app, lambda: bool(_schedule_dialogs()))`；`dialog = _schedule_dialogs()[0]`；`for leftover in _schedule_dialogs():` |
| 新断言 | `before = frozenset(QApplication.topLevelWidgets())`；`_schedule_dialogs(exclude=before)`；新增 `mine = …; assert len(mine) == 1, "前置条件：本次只该建一张卡…"`；`dialog = mine[0]` |
| 理由 | 审计判这条"因 `isVisible()` 过滤而免疫"，**本批实测它仍会红**：同一条命令连跑两次 **1 红 1 绿**（`assert box.get("decision") == DECISION_DENY` 红，走的是"Esc 打给遗留卡"这条路径）。可见的遗留卡同样是可见的，`isVisible()` 挡不住别人留下的卡 ⇒ 换成开工前集合差（审计 §5 S8 的判据） |

### 3.3 H2 `tests/test_assistant_plan_mode.py`

| | 内容 |
|---|---|
| 原文 | `def _plan(cfg, session=None, *, text="继续"): return asst_turn.prepare_turn(cfg, user_text=text, session=session)`（内部现取时钟）；`assert after == before`（逐字节） |
| 新断言 | `def _plan(cfg, session=None, *, text="继续", now=FROZEN_NOW): … now=now)`；`assert after == before` **一字未改** |
| 理由 | `pet/assistant/prompt.py:180` 是 `now or datetime.now()`，时间块 `%H:%M`（`pet/chat/prompt.py:86`）⇒ 两次现取时钟跨分钟就差一分钟（实测红：`09:23 != 09:24`）。`prepare_turn` 本来就收 `now`，测试传同一个即可；把默认值放在 `_plan` 上，全文件 42 条一起受益（不止 H2 那一条） |

### 3.4 H3 `tests/test_assistant_plan.py`

| | 内容 |
|---|---|
| 原文 | 三次 `asst_prompt.build_assistant_messages(user_text="在吗", history=[], persona_raw="人设")`（各现取一次时钟）；`assert baseline_messages == explicit_messages == blank_messages`；`assert baseline == explicit == blank` |
| 新断言 | 三次调用各加 `now=NOON`；两条断言**一字未改**；另 `_plan(...)` 默认 `now=NOON` |
| 理由 | 同 H2；这里是三次机会跨分钟。加完默认值后又抓出同文件第二条同类红（`test_tools_off_is_byte_identical_and_writes_nothing`：两次 `_plan()` 的 messages `json.dumps` 逐字节比较），一并清掉 |

### 3.5 H4 `tests/test_chat_roleplay_state.py`

| | 内容 |
|---|---|
| 原文 | `def _system(**kwargs): … PromptBuilder().build_messages(ChatSettings(), "test-character", history, "你好", **kwargs)`；`assert _system(roleplay_state=state) == baseline, state` |
| 新断言 | `kwargs.setdefault("now", NOW)`；断言**一字未改** |
| 理由 | `pet/chat/prompt.py:151` 同款。这条用例是 1 次基线 + 6 次对照，跨分钟机会约是 H2 的 3 倍；`now` 走 `**kwargs` 传进去不需要改调用点（6 处断言一个字没动） |

### 3.6 H5 `tests/test_chat_memory.py::test_begin_generation_injects_memory_into_system`

| | 内容 |
|---|---|
| 原文 | `baseline = window.prompt_builder.build_messages(window.settings, window.character_id, [], "晚上吃什么")`；`window.send_message()`；`assert sent[2][0][0]["content"] == baseline[0]["content"]` |
| 新断言 | 同上，但整个用例跑在 `frozen_prompt_clock` fixture 下（`monkeypatch.setattr(chat_prompt, "datetime", _FrozenDatetime)`）；断言**一字未改** |
| 理由 | 这条最隐蔽：两份 system 一份来自**用例自己**的构建、一份来自**产品真实发送链路**（`send_message()` 起 worker 装配提示词）。只给一边传 `now=` 钉不住 ⇒ 必须钉模块时钟（审计 §2 H5 的原话）。**取值是开工那一刻的墙上时钟而不是写死的日期**：`time_context` 只在间隔 ≥ 600 秒时才追加"距离上一条消息已经过去约…"，历史消息的 `created_at` 来自另一个没被钉的时钟，钉成几天前会让真实发送路径多出这一段、与"空历史"基线不再逐字节相同（第一版就是这么红的，见 §五 的第二次实测） |

### 3.7 H6 `tests/test_agent_timeline.py`

| | 内容 |
|---|---|
| 原文 | `today = datetime.now().date()`；`load_day(tmp_path, "", CHAR, today - timedelta(days=30), now=datetime.now())`；`assert result.day == today - timedelta(days=6)`；`assert future.day == today` |
| 新断言 | `FROZEN_NOW = datetime.now().astimezone()`；`TODAY = FROZEN_NOW.date()`；两条断言**一字未改**，但两侧的时刻变成同一个 |
| 理由 | `pet/chat/agent_timeline.py:559-565` 用**自己那个 `now`** 做"最多回看 7 天 / 不许看未来"的截断；`today` 在 T1 取、产品在 T2 取，跨午夜 ⇒ `result.day` 变 `today-5`、`future` 不再是未来，两条断言**同时**红（实测红：`date(2026,10,25) != date(2026,10,30)-6d`）。按审计 §6 模板第 1 条"用例里 `datetime.now()` 只应出现一次，且那次的结果必须传给所有下游"：全文件 20 处取日期收成 `TODAY`，26 处 `load_day` 全传 `now=FROZEN_NOW`（产品侧 `datetime.now()` 一次都读不到） |

### 3.8 H7 `tests/test_assistant_s6.py`（性能绊线拆腿）

| | 内容 |
|---|---|
| 原文 | 一条 `test_a5tail2_the_first_open_stays_under_the_30ms_budget`：两档 `assert median <= A5TAIL2_FIRST_OPEN_CEILING_MS`（45.0） |
| 新断言 | ① `test_a5tail2_the_first_open_build_stays_under_the_build_budget`：面板**不 show**，`assert median <= A5TAIL2_BUILD_CEILING_MS`（45.0）；② `test_a5tail2_the_first_open_display_stays_under_the_platform_budget`：面板 show 之后首开，`assert median <= A5TAIL2_DISPLAY_CEILING_MS[平台]`（offscreen 70.0 / windows 110.0） |
| 理由 | 一条 45 ms 断言同时管"构造"和"真显示"，而后者平台相关：同一份代码 offscreen 整段 27.9–34.7 ms、`QT_QPA_PLATFORM=windows`、DPR 1.0 下 50.2–58.3 ms ⇒ 45 ms 在真机必红（红绿由"这台机器有没有真显示"决定）。拆成两条腿之后两条**都保留**，各自按自己的口径与实测定绊线；旧的那条用例名消失，功能没有减少（断言条数 1 → 2） |

### 3.9 M1 `tests/test_island_chat.py`（假绿）

| | 内容 |
|---|---|
| 原文① | `assert QApplication.activeWindow() is not bubble  # 预览态不抢焦点`（`test_shell_auto_pop_on_global_chat_finished_when_hidden`） |
| 新断言① | `anchor = QApplication.activeWindow()`（弹之前取）；`assert QApplication.activeWindow() is anchor, "活动窗口被这次弹气泡换掉了"` ＋ `assert anchor is not bubble, "前置条件：气泡不是活动窗口"` |
| 原文② | `assert QApplication.activeWindow() is not bubble, "预览式弹出不抢焦点"`（`test_island_chat_feedback_preview`） |
| 新断言② | 同形：`anchor` 先取，`assert QApplication.activeWindow() is anchor, "预览式弹出不抢焦点"` ＋ `assert anchor is not bubble, "前置条件：气泡不是活动窗口"` |
| 理由 | 否定式在污染下由**别人的**窗口满足（实测三种环境见 §五 M1）：干净环境里它是 `None is not bubble`（**根本证明不了产品做了什么**），污染环境里是"别人的窗口在活动"。改成"和开工前的锚点比身份"之后：换成任何别的窗口都会红（实测 D 组：旧断言绿、新断言红） |

## 四、性能分析

**方法（可复现）**：`QT_QPA_PLATFORM=offscreen|windows python .scratch/test-isolation-2/probe_perf_legs.py`
（复用测试自己的宿主 `tests.test_assistant_panel._panel`，n=15，每个样本一块全新面板；
`ISOLATION_POINTER=1` 打开"窗口出现即投一条 mouseMove"的污染器）。
环境：Windows 11 / CPython 3.13 / PySide6 / `devicePixelRatio=1.0`（默认系统缩放 100%）。

### 4.1 实测（两条腿的出处）

| 腿 | offscreen 860×580 / 940×680 | windows 860×580 / 940×680 |
|---|---|---|
| 构造（面板不 show） | 10.0–10.7 / 10.6–11.0 ms | 10.8–11.6 / 12.0–12.5 ms |
| 整段（面板 show） | 27.9–29.7 / 31.2–34.7 ms | 50.2–52.1 / 50.2–58.3 ms |
| 差 = 真显示那一段 | +17 … +21 ms | +38 … +46 ms |

⇒ **平台差全落在"真显示"那一段**：构造腿两平台差 ≤ 2 ms，整段差 20–25 ms。
（与审计 §2 H7 的"不 show 那层两平台几乎相同（11.91 vs 12.36 ms）"同向、同量级。）

### 4.2 用例宿主里的读数（与上文探针同一宿主，但在 pytest 里跑）

为了拿到"pytest 宿主里到底多少"，临时把绊线设成 1.0 ms 让失败信息把中位数打出来
（跑完立刻还原，`grep -c "110.0"` = 1 复核）：

| 场景 | 构造腿中位 | 真显示腿中位 |
|---|---:|---:|
| 干净（offscreen） | **10.8 ms** | **31.7 ms**（p95 38.2、max 41.6） |
| 污染（`ISOLATION_PROBE_QT_POINTER_ON_SHOW=1`） | **30.3 / 32.1 ms** | **55.7 ms**（p95 67.8、max 75.0） |
| 改前那条单腿（45.0）在污染下 | — | **51.4 ms > 45 → 红**（原文复现见 §五） |

### 4.3 两条腿的阈值、依据与余量

| 腿 | 阈值 | 依据（实测中位） | 余量 | 它咬什么 |
|---|---:|---|---:|---|
| 构造 | **45.0 ms** | 干净 10.0–12.5（两平台一致）；污染 30.3–32.1 | 4.2×（干净）/ 1.4×（污染） | "构造整段翻倍"这一档；细粒度回归由已有的 `tests/test_perf_guards.py::TASKLOG_RENDER_P95_BUDGET_MS = 12.0`（单次 `refresh()` p95）咬住 |
| 真显示 · offscreen | **70.0 ms** | 干净 27.9–34.7（pytest 宿主 31.7） | 2.0–2.5×（干净）/ 1.26×（污染 55.7） | 退回 77 ms 那一档 |
| 真显示 · windows | **110.0 ms** | 50.2–58.3（DPR 1.0，n=15 × 2 轮） | 1.9–2.2× | 同上；这是**真机口径**，45 ms 那条在这台机器上永远红 |

**为什么构造腿不是 30**：`open_task_log()` **自己**会把抽屉上屏，所以这一腿也不是完全
无 paint——外来的"排队一份 paint"实测能把它顶到 30.3–37.7 ms。定 45 在污染之上留
1.4×，把"每一条都不许靠放宽断言变绿"这条守住了：45 仍然只有干净基线的 4.2 倍余量，
而 A5-tail2 之前单 `refresh()` 一项就要 46.3 ms（`docs/PR-REPORT-ASSISTANT-UI-A5-TAIL2-2026-10-31.md`）。

### 4.4 四条问题的回答（模板要求）

1. **稳态开销**：产品代码 0 行改动 ⇒ 运行时开销零变化。改的只是测试如何取时刻、
   如何认领自己的窗口/卡，以及性能断言怎么拆。
2. **新增路径成本**：测试侧每次运行多出 1 条用例（性能两条腿替代一条）：本机
   `2 passed in 7.14s`（干净）vs 改前单腿约 5.4 s；`tests/test_agent_timeline.py`
   26 处 `load_day` 多传一个关键字参数（零成本）。
3. **新增系统调用/网络/磁盘/线程**：无。测试里没有新增 `sleep`、线程、IO。
4. **内存与缓存**：无产品侧变化；测试侧新增的是常量与闭包，量级 KB。

## 五、实机运行记录

**环境**：Windows 11 / CPython / PySide6 / 工作树 `D:/dsh-pet-wt-pipe`；
主树 `D:/dsh-pet-wt-main` 正在跑全量（本批**没有**跑全量，避免争用污染双方读数）。

### 5.1 修前：7 条红的现场复现（`bash .scratch/test-isolation-2/probe_pairs.sh before`）

| 条目 | 控制组（无污染） | 污染组 | 关键输出 |
|---|---|---|---|
| H1 | `1 passed in 2.57s` | `1 failed in 7.30s` | `E AssertionError: assert None == 'deny'` |
| H2 | `1 passed in 2.42s` | `1 failed in 2.70s` | 两份 system 差一分钟（`09:23` vs `09:24`） |
| H3 | `1 passed in 1.83s` | `1 failed in 2.20s` | 同上（消息字典不等） |
| H4 | `1 passed in 1.77s` | `1 failed in 1.98s` | 同上（`assert '你是测试角色。…' == …`） |
| H5 | `1 passed in 2.44s` | `1 failed in 3.35s` | 同上（`assert '你是一只可爱的桌面宠物，…' == …`） |
| H6 | `1 passed in 1.84s` | `1 failed in 1.94s` | `E assert date(2026,10,25) == (date(2026,10,30) - 6 days)` |
| M1 | `1 passed in 1.98s` | `1 passed in 2.13s`（**假绿**） | 见 5.3 的三环境对照 |
| H7 | `1 passed`（45 ms 单腿） | `1 failed in 7.25s` | `E AssertionError: …首开（940x680）中位数 51.4 ms > 绊线 45.0 ms…`（另一次污染跑：860x580 中位 54.2，审计 §2 H7） |

### 5.2 修后：同一批探针（`bash .scratch/test-isolation-2/probe_pairs.sh after`）

| 条目（污染类型） | 控制组 | 污染组 |
|---|---|---|
| H1 · 遗留确认卡 | `5 passed in 2.24s` | `5 passed in 3.07s`（`test_scheduler_panel.py::…worker_thread` + `test_confirm_surface_parent.py` 全族；改前同一命令 **1 红 1 绿**） |
| H2 · 每次 `now()` +61 s（`pet.assistant.prompt.datetime`） | `42 passed in 3.52s` | `42 passed in 3.53s` |
| H3 · 同 H2 | `51 passed in 6.00s` | `51 passed in 6.16s` |
| H4 · 每次 `now()` +61 s（`pet.chat.prompt.datetime`） | `89 passed in 7.24s` | `89 passed in 8.32s` |
| H5 · 同 H4 | `55 passed in 10.41s` | `55 passed in 9.98s` |
| H6 · 每次 `now()` +86401 s（**用例侧**时钟，与红前同一个探针） | `22 passed in 2.98s` | `22 passed in 2.68s` |
| H6 · 每次 `now()` +86401 s（**产品侧** `pet.chat.agent_timeline.datetime`） | — | `22 passed in 2.84s` |
| H7 · 窗口出现即投 mouseMove | `2 passed in 7.21s` | `2 passed in 10.97s / 11.40s / 11.79s`（连跑 3 次全绿） |
| M1 · 外来活动窗 + 焦点 | `2 passed in 1.83s` | `2 passed in 1.89s` |

**H6 的干净 A/B（同一个探针、改前 vs 改后）**：把基线文件临时换回来跑
`ISOLATION_PROBE_MINUTE_STEP=86401 ISOLATION_PROBE_CLOCK_TARGETS=tests.test_agent_timeline.datetime`
⇒ **`17 failed, 5 passed`**；换回改后文件、同一条命令 ⇒ **`22 passed`**。

**H7 的干净 A/B（同一个探针、改前 vs 改后）**：基线文件（45 ms 单腿）在
`ISOLATION_PROBE_QT_POINTER_ON_SHOW=1` 下 ⇒ **`1 failed`（51.4 ms > 45）**；
改后两条腿 ⇒ **`2 passed`**。整文件同污染：`43 passed in 14.39s`（审计当时是 41 passed / 1 failed）。

### 5.3 M1「假绿」的三环境身份对照（`.scratch/test-isolation-2/probe_m1_false_green.py`，真机 offscreen）

```
[A 干净] anchor=None  after=None  旧断言(is not bubble)=绿  新断言(is anchor)=绿
[B 污染] anchor=QWidget('isolationProbeLeftover')  after=QWidget('isolationProbeLeftover')  旧断言=绿 新断言=绿
[C 污染+气泡抢焦点] anchor=…Leftover  after=IslandChatBubble('quick-chat-bubble')  旧断言=红 新断言=红
[D 污染+换成了别的窗口] anchor=…Leftover  after=QWidget('strayWindowGainedActivation')  旧断言=**绿** 新断言=**红**
```

- A：干净口径下旧断言是 `None is not bubble` —— **它什么都没证明**；
- B：污染下由**别人的**窗口满足（审计 §3 M1 的判断，本批实测复现）；
- C：真抢焦点时两版都红（新断言没有丢掉这条判定力）；
- D：产品把活动权交给**别的**窗口时，旧断言绿、新断言红 ⇒ 新写法严格更强。

### 5.4 验收门

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_scheduler_panel.py tests/test_confirm_surface_parent.py \
  tests/test_assistant_plan_mode.py tests/test_assistant_plan.py \
  tests/test_chat_roleplay_state.py tests/test_chat_memory.py \
  tests/test_agent_timeline.py tests/test_island_chat.py \
  tests/test_assistant_s6.py tests/test_architecture.py
→ 365 passed in 38.76s
```

`python -m ruff check <9 个改动文件>` → `All checks passed!`

**真机平台（`QT_QPA_PLATFORM=windows`）专跑两条性能腿**：
`2 passed in 11.09s`（构造腿 10.8–12.5 ms、真显示腿 50.2–58.3 ms，DPR 1.0）——
这条**必须**在真机跑：offscreen 平台没有真字形整形，读数是另一个量级。

### 5.5 真机平台（`QT_QPA_PLATFORM=windows`）整文件复跑

改的是断言读什么，不是读法本身，所以凡涉及 Qt 活动窗口/可见性的几条都要在真机平台上
再确认一遍（offscreen 与 windows 的活动窗口语义不同）：

| 文件 / 用例 | 结果 |
|---|---|
| `tests/test_assistant_s6.py`（整文件，含两条性能腿） | `43 passed in 15.18s` |
| `tests/test_island_chat.py`（整文件，含 M1 那两条） | `29 passed in 5.00s` |
| `tests/test_scheduler_panel.py` + `tests/test_confirm_surface_parent.py` | `13 passed in 3.71s` |

### 5.6 无法自动验证 / 没做到

1. **没跑全量**（主树在跑，任务书禁止）：本批证明的是"这些断言在相应污染下不再翻"，
   不是"全量跑过之后 14565 条仍然全绿"。已在 10 个文件（365 条）上全部验证。
2. **M2/M3/M4/M5（审计 §3）没改**：`test_assistant_panel.py:3213`（初始悬停行 == -1）、
   `focusWidget()` 四处、`test_chat_window_lifecycle.py:242`（进程级控件计数相等）、
   `test_scheduler_todo.py:456/788`（跨午夜 `due`）——前三个不在本批允许清单/未实测翻转；
   M5 属跨午夜时间族但同样不在清单里，登记为待办（§七）。
3. **真机鼠标/前台激活锁没验**：M1/M3 的"真机会不会翻转"仍是从 A5 事故 + 代码路径推出
   的机制判断。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check <9 文件>` | `All checks passed!` |
| 聚焦（本批改动全部 + 骨架） | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider <9 文件> tests/test_architecture.py` | **365 passed in 38.76s** |
| 污染前后对照 | `bash .scratch/test-isolation-2/probe_pairs.sh before` / `after` | §5.1 / §5.2（改前 6 红 + 1 假绿；改后全绿） |
| 同族整文件污染 | `tests/test_assistant_s6.py`（指针污染） | `43 passed` |
| 真机平台 | `QT_QPA_PLATFORM=windows pytest <两条性能腿>` | `2 passed` |
| 全量 | — | **未跑**（主树在跑，争用会污染双方读数） |
| 骨架行预算 | 含在 `test_architecture.py` 21 条里 | 全绿（产品文件 0 行改动） |

## 七、已知限制与后续

1. **M5 `tests/test_scheduler_todo.py:456/788`（跨午夜 `due`）**：机制同 H6（`due` 只落
   `HH:MM`，服务端用注入时钟的日期拼回）。不在本批允许清单 ⇒ 未改，**建议下一批按 H6
   的手法修**（`due` 用注入时钟算，而不是墙上时钟）。
2. **L4 `tests/test_divination_service.py:300`、L5 `tests/test_todo_reminder.py:81`、
   L6 `tests/test_assistant_task_log_duration.py:140/161/182`**：同一午夜类机制，同样不在清单内。
3. **`open_task_log()` 自己会上屏** ⇒ 构造腿无法做到完全无 paint，所以它的绊线只能放宽到
   45 ms（污染下 30.3–37.7）。要更紧的话得给产品加一个"只建不上屏"的取样口，那是产品改动。
4. **`test_a5tail2_the_first_open_stays_under_the_30ms_budget` 这个名字消失了**：
   `docs/PR-REPORT-ASSISTANT-UI-A5-TAIL2-2026-10-31.md:85` 与
   `docs/PR-REPORT-PLAN-UI-2026-10-31.md:175` 里引用的旧名现在指向两条新用例（历史报告
   按纪律不回改，这里登记改名这件事）。
5. 探针本身在本批中途升级过一次（`_ShiftedDatetime` 从"实例替身"改成"`datetime` 子类 +
   `__instancecheck__`"）：原写法把 `pet/chat/agent_timeline.py:560` 的
   `isinstance(current, datetime)` 打成 else 分支，那是**探针把产品改坏**，不是真实条件。
   升级后 H1–H5 的结论一字未变（那几处只读 `now()`），H6 的 A/B 用新探针重跑过。

## 八、风险与回滚

- **影响面**：只在测试层。产品可执行代码 0 行 ⇒ 用户可见行为零变化。
- **新增配置键 / 依赖 / 线程 / 定时器**：无。
- **回滚**：本树无 `.git`；开工前基线在 `.scratch/test-isolation-2/baseline/`，
  `cp .scratch/test-isolation-2/baseline/tests/<文件> tests/<文件>` 即回到改前状态
  （9 个文件逐个可回）。回滚不会留下落盘数据或迁移状态。
- **风险点**：① 构造腿 45 ms 的余量依赖 `test_perf_guards.py` 的 `refresh()` p95 ≤ 12 ms
  一起在；② H5 的冻结时钟取"开工那一刻"，若将来该用例被拉长到 10 分钟以上，
  `time_context` 的"距离上一条消息"一段会重新出现（当前 2.4 s，无现实风险）；
  ③ 性能两条腿在极慢的 CI 上仍可能红，那是**基线**问题（真机 50–58 ms），不是本批引入。
