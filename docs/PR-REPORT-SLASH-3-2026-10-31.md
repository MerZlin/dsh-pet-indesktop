# 斜杠命令第三批：`/remember` + `/workspace`、声明式可用性 `available(state)`（2026-10-31）

> **基线**：本树无 `.git`；基线 = `D:/dsh-pet-wt-main` 的同名文件（开工前 `wc -l`
> 与本树一致：`commands.py` 729 / `panel.py` 7008 / `slash_palette.py` 378 /
> `assistant_styles.qss` 1790 / `test_assistant_slash_commands.py` 692 /
> `test_assistant_slash_ui.py` 734）。增删由 `diff -u` 数出。
> **增删口径**：`diff -u` 跳过 `---/+++` 两行后逐行数（`grep -c '^+' / '^-'`），
> 与「行数前后差」逐个文件对得上（空行也算一行）。
> **分支**：工作树 `D:/dsh-pet-wt-cpu`（`panel.py` 本批独占）　**日期**：2026-10-31
> **范围**：6 个文件（实现 4、测试 2）+ 本报告 + `docs/INDEX.md` 一行。
> **取证**：`.scratch/wave3/P9-COMMANDS-AND-AVAILABILITY.md`（380 行，逐条判过 8 条候选：
> 做 2 拒 6）。
> **关联**：`PR-REPORT-SLASH-COMMANDS-2026-10-31.md`（内核）、
> `PR-REPORT-SLASH-UI-2026-10-31.md`（界面接线，其中 §3.10-1 点名的缺口就是本批补的那条）。

## 一、核心特性

**命令面 12 → 14，并把「这条命令现在能不能用」从回调里的一条 `if` 变成声明里的一个纯函数。**

| # | 能力 | 用户看到什么 |
|---|---|---|
| 1 | `/remember <一句话>` | 写进助手长期记忆（本地，不发模型），回执一句「已记下（本地，没有发给模型）」；与正文前缀「记住：…」**同一份内核** |
| 2 | `/workspace` | 一句只读回执：「写文件落在：<目录>。改它去 /settings（位置 › 写入目录）。」——不跳转、不写任何配置键 |
| 3 | `available(state)` 钩子 | 这一轮在跑时，候选面板里 `/new` 那一行**整行降一档字色**、第二行换成原因；回车仍然可点，回车后说的是那句原因（不静默失败） |

**明确不做（照取证 §1.2 的判据，逐条给理由）**：

| 候选 | 不做的理由 | 已有的替代 |
|---|---|---|
| `/resume` | 与 `/history` 同义（它的 summary 原文就是「翻以前的对话，**接着聊**」） | `/history` |
| `/tasks` | 与 `/task` 同义（`task` 的别名已有「任务」「记录」） | `/task` |
| `/goal` | `/plan` 就是它的入口（计划卡首行是「计划 · <目标>」） | `/plan` |
| `/compact` | **仓里没有手动触发 API**：`pet/chat/compaction.py` 只有只读入口（`compaction_state` / `compaction_guard` / …），`request`/`start`/`trigger`/`force` 实测 grep 0 命中 | 底栏 `compaction_label` 已常显压缩状态 |
| `/export` `/archive` | 零实现（`grep -rn "archive" pet/assistant/*.py` → 0 命中），且导出要落盘 ⇒ 新写授权面 | 无 |

**红线（每条都有用例钉住，逐条对照见 §5.3 与 §5.4）**：`/remember` 真的写进记忆且与「记住：…」走同一条路径；
`/workspace` 只读回执、不假装跳转；`available` 返回 False 时候选灰掉、Enter 不执行；
其余 12 条命令的执行结果一个字不变；`suggest` 每个字符的增量 ≤ 7 µs。

---

## 二、修改文件说明

### 实现

| 文件 | 增删 | 行数 | 改了什么 + 为什么 |
|---|---|---|---|
| `pet/assistant/commands.py` | **+146 / −8** | 729 → 867（净 +138） | ① `STATUS_UNAVAILABLE` + 进 `STATUSES`（八态）；② `CommandState`（纯 dataclass，唯一字段 `busy`）+ `_available_always` / `_available_when_idle` + `BUSY_NEW_SESSION_REASON_COPY`（那句话的**唯一真源**）；③ `CommandSpec.available: Callable[[CommandState], str] = _AVAILABLE_ALWAYS`（**带默认值 ⇒ 12 条既有声明一行没改**）；④ `/new` 挂 `_available_when_idle`；⑤ `_validate_spec` 加三条（可调用 / 返回 str / 不带 markdown 记号，构造期用空 state 试调一次）；⑥ `Candidate.disabled` + `unavailable` 属性；⑦ `invoke(..., state=None)` 在「查接线」之后、「危险确认」之前插 `_availability`；⑧ `suggest(..., state=None)` 只对**最终被选中**的候选填 `disabled`，且**只给真的用不了的那几条造新对象** |
| `pet/assistant/slash_palette.py` | **+32 / −8** | 378 → 402（净 +24） | ① `MAX_ROWS 12 → 14`（带日期注释，并写明这次有机器判据）；② `SlashRow.set_candidate` 画「用不了」态：`setProperty("unavailable", …)` **只在值变了**才 repolish、名字行高亮色在灰行上降到 `INK_MUTED`、第二行换成 `candidate.disabled`；③ `set_candidates` 的签名加上 `disabled`（**否则**候选集合没变但可用性变了时灰显会停在上一态）。不新增控件、行高与复用池一行未改 |
| `pet/assistant/panel.py` | **+71 / −11** | 7008 → 7068（净 +60） | ① `BUSY_NEW_SESSION_REASON = commands_mod.BUSY_NEW_SESSION_REASON_COPY`（口径纪律：一处文案两处用，内核是源、面板指向它）；② `_command_state()`（15 行，含 docstring：只填 `busy`，并写清为什么另外五个字段被驳回）；③ `_command_remember` / `_command_workspace`（各约 12 行，含 docstring）；④ 接线表 +2 行；⑤ `_handle_command_text` 传 `state=` 并加 `STATUS_UNAVAILABLE` 分支（**只把那句原因上屏**，与 `/new` 改前逐字相同）；⑥ `_on_command_confirmation_decided` 的 `invoke` 同样传 `state=`（确认卡回来之后重跑那一次也不许绕过可用性）；⑦ `_handle_remember(text, *, shown="")` +3 行（气泡与会话里留用户打的那一行，不是合成的「记住：…」）；⑧ 小标题「十一条命令的真实绑定」→「全部命令的真实绑定」（**不再写条数**，见 §6 风险 8） |
| `pet/assistant/assistant_styles.qss` | **+13 / −0** | 1790 → 1803（净 +13，两条规则 + 注释） | 两条规则 + 注释：`assistant-slash-row[unavailable="true"]` 下的名字/标题降 `INK_MUTED`、第二行用 `WARN_TEXT`。**零新色值、零新圆角、无阴影、无动画、无透明度**（12px 中文降透明度会糊，A3 对比度纪律） |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_assistant_slash_commands.py` | **+251 / −6** | 692 → 937；`def test_` 40 → 49。9 条新用例：默认可用性只有 `/new` 有真钩子、忙时文案是同一个常量、坏钩子在构造期炸（含 markdown 记号）、结局顺序（unbound → unavailable → needs_confirm）且判成用不了时回调一次都不跑、`suggest` 只填 `disabled` 不改排序/分数、只判最终上屏的那几条、两条新命令的声明形状与别名纪律、`/记住` 与 `记住：` 各走各的通道、**`suggest` 增量 ≤ 7 µs 的成本红线** |
| `tests/test_assistant_slash_ui.py` | **+192 / −4** | 734 → 922；`def test_` 34 → 42。8 条新用例：`/remember` 写进同一份记忆且两条通道都在、空参数不写、`/workspace` 报出写根且一个键都不写、没设过时说「没设过」、忙时灰掉 + 回车说原因（含样式表里真有那条规则）、**派发真的把 state 交给内核**（摘掉接线就会红，见 §5.2-2）、`MAX_ROWS == len(BUILTIN_SPECS)`、忙时文案与细头按钮同一句话 |

### 既有断言改写（3 处，**删除 0 处**）

| 位置 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `tests/test_assistant_slash_commands.py` `EXPECTED_NAMES` | 12 条（`… "plan", "help"`） | 14 条（`… "plan", "remember", "workspace", "help"`） | 命令面新增两条。断言仍是**逐条全等**（顺序在内），`/help` 仍在末位 |
| 同上 `test_prefix_ranks_above_substring_and_subsequence` | `names == ["attach","clear","task","plan"]`；`scores["clear"] == scores["task"] == scores["plan"]` | `names == ["attach","clear","task","plan","workspace"]`；再加 `scores["workspace"]` 进同档等式；另加一条 `suggest("n")[0] == "new"` | `a` 是 `workspace`（work-sp**a**ce）的子串 ⇒ 同档、按声明顺序垫底。**不是放宽**：清单仍逐条全等，并把「新命令落在子串档、与三者同分」「`/n` 头部仍是 `/new`」两件事钉住 |
| 同上 `test_every_kind_and_status_code_is_declared` | 走七种结局码，断言 `statuses == set(STATUSES)` | 加第 8 条 `registry.invoke(registry.parse("/new"), state=busy).status`（= `unavailable`） | 声明面新增第八个结局码。这条用例的契约就是「走过的集合 == 声明集合」，不补它新码正是它要防的「只存在于文档里的码」（断言仍是相等，不是放宽） |

`tests/test_assistant_slash_ui.py` 只改了模块 docstring 与两个小节标题里的条数（「十条命令」→「每条命令」，理由同 §6 风险 8），**断言改动 0 处**。

### 未改动（故意没动的）

`tests/test_assistant_s6.py`（另一批在改，本批**只跑不改**，见 §5）、`pet/assistant/plan_view.py`、
`settings.py`、`task_log.py`、`cards.py`、`plan*.py`、`ask_card.py`、`turn.py`、`pet/chat/**`、
`pet/overlay_shell.py`、`pet/window.py`、`pet/app.py`、`pet/modern_settings_dialog.py`、
`pet/chat/widgets.py`、`tests/test_architecture.py`（骨架行预算的唯一真源，一行未动）。
零新增偏好键、零新增设置项、零新增依赖、零新增线程/定时器/网络、零布局动画、零阴影。

---

## 三、实现要点（含本批做的三个裁决）

1. **`CommandState` 只留 `busy` 一个字段**。取证列了六个候选字段，其余五个是**主动删掉的**：
   `session_empty` 与 `/clear` 的 `_precheck_clear` 判同一件事（搬过来就是两处真源，而预检那一份
   必须在确认卡之前跑）；`has_user_turn`/`has_last_reply` 对应 `/retry` 的两句话，那是**执行结论**
   而不是「这条命令不能用」（灰掉会让用户以为命令不存在）；`undoable`/`plan_state` 要**读盘**
   （`plan_mode.state_of` 实测中位 0.33 ms），而 `suggest` 是每个字符都跑的第二热点。
   留空字段就是留死开关（`AGENTS.md` §15），所以删掉而不是"留着将来用"。
2. **`available` 管「灰不灰」，`precheck` 管「办不办得成」，两个都留着**（取证 §3.1 的边界）。
   `/clear` 的忙时/空对话仍是预检一条路，**没有**在 `available` 里复制一份。
3. **灰掉的行仍然可点可回车**（`SLASH-UI` §3.10-1 已定的语义）：不改成"灰了就点不动"——
   那样用户不知道为什么点不动。
4. **`suggest` 只给用不了的候选造新对象**（详见 §4 的那笔账）。
5. **小标题不再写条数**：取证 §8-8 建议"注释里不写条数"，本批照做——这一格已经漂过一次
   （写「十一条」时实际十二条）。

---

## 四、性能分析

**方法（可复现）**：`QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/slash-3/suggest-ab.py`
（n=30000 取中位，三档同进程交替，三轮）；机器 Windows 11 / Py 3.13.7 / PySide6 6.11.2，
**主树同时在跑全量**（读数偏高，绝对值不可与上一批直接比，只比同一轮的差值）。

### 4.1 `suggest` 每个字符的增量（本批最大风险，红线 7 µs）

```
--- round 1 ---
query=''   rows=14 | none  17.10 µs | idle  19.40 (+2.30) | busy  21.60 (+4.50)
query='n'  rows= 4 | none  23.40 µs | idle  24.60 (+1.20) | busy  28.30 (+4.90)
query='a'  rows= 5 | none  25.20 µs | idle  26.30 (+1.10) | busy  26.80 (+1.60)
--- round 2 ---
query=''   rows=14 | none  17.50 µs | idle  20.10 (+2.60) | busy  23.60 (+6.10)
query='n'  rows= 4 | none  25.60 µs | idle  25.50 (-0.10) | busy  27.90 (+2.30)
query='a'  rows= 5 | none  25.80 µs | idle  26.00 (+0.20) | busy  26.50 (+0.70)
--- round 3 ---
query=''   rows=14 | none  17.70 µs | idle  19.40 (+1.70) | busy  23.10 (+5.40)
query='n'  rows= 4 | none  25.60 µs | idle  25.50 (-0.10) | busy  27.90 (+2.30)
query='a'  rows= 5 | none  25.90 µs | idle  26.60 (+0.70) | busy  26.40 (+0.50)
```

- `state=None`（既有调用方）= 改前基线；`idle` = 判 14 条但一条都不灰；`busy` = 判 14 条 + 1 条真的灰掉
  （**唯一一次** `dataclasses.replace`）。
- **中位增量：idle +0.2…+2.6 µs，busy +0.5…+6.1 µs**，全部 ≤ 7 µs。
- `busy − idle` 应当约等于一次 `replace`（2.4 µs），实测 2.5–3.5，符合。

### 4.2 上一版写法为什么超预算（这是本批唯一的设计反转）

第一版对**每条**候选都 `dataclasses.replace(c, disabled=reason)`。单件实测（同机 n=50000）：

| 动作 | 中位 |
|---|---:|
| `spec.available(state)` 一次（默认钩子 / `/new` 忙时钩子） | **0.40 / 0.50 µs** |
| `dataclasses.replace(c, disabled=…)` 一次 | **2.40 µs** |
| `Candidate(spec=…, score=…, …)` 直接构造一次 | 1.10 µs |
| `replace` × 4（query=`n` 的候选数） | **9.50 µs** |
| `replace` × 14（`/` 的候选数） | **33.6 µs**（探针实测整体 +34.00 µs） |

⇒ 钩子本身只值 1 µs 上下，**全部成本都在"给用得了的候选也造一份新对象"**。改成
`reason = _availability(...)` 非空才 `replace` 之后，空闲时零分配。这条由用例
`test_suggest_state_increment_stays_under_seven_microseconds` 钉住（同进程交替、3 轮取最小、
增量 ≤ 7 µs **且**比值 ≤ 1.35）；把实现改回"每条都 replace"，该用例实测红在
**+34.00 µs（17.70 → 51.70）**。

### 4.3 面板每字符那一段（端到端，`QT_QPA_PLATFORM=windows`，n=800/3000）

| 指标 | 实测 | 归属 |
|---|---:|---|
| `panel._command_state()` | **0.80 µs**（p95 1.00） | 新增（每字符 1 次） |
| `_sync_slash_palette(force=True)`，面板开着、空闲 | **62.50 µs**（p95 110.6） | 既有热路径（含一次 `suggest` + 签名 + 选中同步） |
| 同上、忙时（1 条灰 + 一次 replace + 那一行 repolish） | **67.35 µs**（p95 109.4） | 差值 **+4.85 µs**，只在"忙/闲切换的那一次"付 |
| 签名从 `tuple(name)` 改成 `tuple((name, disabled))`（8 行） | 0.80 → **1.10 µs** | 每字符 +0.30 µs（只在候选面板开着时） |

### 4.4 结论（逐条）

1. **稳态开销**：`suggest` 的中位增量 ≤ 6.1 µs（预算 7），面板 `_sync_slash_palette` 端到端
   空闲 +0.00（state 传的是本就在内存里的 `_busy`）、忙闲切换那一次 +4.85 µs。
   普通文本（不以 `/` 开头）**一次 `suggest` 都不跑**，零成本——既有用例
   `test_ordinary_text_never_opens_the_palette_and_never_filters` 仍在盯这条。
2. **新增路径的绝对成本与触发频率**：`_command_state()` 0.80 µs × 每个字符（仅在候选面板
   开着的输入过程中）；灰显只在 `/new` 忙时出现（一次 `replace` 2.4 µs + 一轮 repolish）。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**零**。`_command_state` 只读 `self._busy`
   一个布尔；`/workspace` 读的是 `Config.data` 里的一个已有键（内存字典），不 `save()`；
   `/remember` 写记忆走的是「记住：…」那条早已存在的路径（本批一行没加）。
4. **内存与缓存增长**：`CommandState` 是一个单字段实例（每字符一个，立即释放）；
   候选多了一个空串字段（`__dict__` 里多一键）；`SlashRow` 多一个 bool 动态属性。
   **无缓存、无列表增长**。命令面多两条 `CommandSpec`（常量）。

---

## 五、实机运行记录

全部为本机真实环境（Windows 11 / Py 3.13.7 / PySide6 6.11.2 / pytest 9.1.0）。**不跑全量**
（主树 `D:/dsh-pet-wt-main` 正在跑，争用会污染双方读数），不跑 `python -m pet`。

### 5.1 先红后绿（原始输出已存档）

**红（改产品代码之前）**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_slash_commands.py
E       AttributeError: module 'pet.assistant.commands' has no attribute 'CommandState'. Did you mean: 'CommandCall'?
tests\test_assistant_slash_commands.py:852: AttributeError
13 failed, 60 passed in 2.78s        # .scratch/slash-3/red-kernel.txt

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_slash_ui.py
E       AttributeError: module 'pet.assistant.commands' has no attribute 'BUSY_NEW_SESSION_REASON_COPY'
6 failed, 42 passed in 15.01s       # .scratch/slash-3/red-ui.txt
```

**绿（实现之后）**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
      tests/test_assistant_slash_commands.py tests/test_assistant_slash_ui.py
123 passed in 17.01s
```

**诚实标注**：红阶段 `test_the_palette_cap_covers_every_declared_command` 是**绿**的——那时声明表
还是 12 条、`MAX_ROWS` 也还是 12，两边相等。它只有在"加命令忘了改上限"时才咬人，所以
另做了变异检验（§5.2 第 1 条）。另外上面这 6 条红之后还补了一条
`test_the_dispatch_hands_the_command_state_to_the_kernel`（§5.2 第 2 条那个自欺测试的修法），
它的红证据来自变异检验而不是这次的初始红阶段——两件事分开写，不合并成一个好看的数字。

### 5.2 变异检验（三次，每次 `cp` 还原 + `md5sum -c` 全部 OK）

| # | 注入的缺陷 | 结果 |
|---|---|---|
| 1 | `slash_palette.MAX_ROWS = 12`（回到改前） | `test_the_palette_cap_covers_every_declared_command` **红**：`+  where 12 = palette_mod.MAX_ROWS` / `+  and   14 = len(BUILTIN_SPECS)` |
| 2 | `_handle_command_text` 的 `invoke` **不传** `state=` | 第一版用例**没咬住**（1 passed）——`/new` 的回调自己也判忙，所以"回车后没有新建会话"在 state 完全没传时也成立。⇒ 补了一条 `test_the_dispatch_hands_the_command_state_to_the_kernel`（monkeypatch 记 `invoke` 的 kwargs），再跑：`assert False = isinstance(None, CommandState)` **红**。还原后绿 |
| 3 | `suggest` 改回"每条候选都 replace" | 成本用例 **红**：`available(state) 给每个字符加了 34.00 µs（state=None 17.70 / state=busy 51.70，预算 7 µs）` |

第 2 条是本批自己抓到的**自欺测试**，属于交付内容而不是脚注：只断言"可见结果"的接线用例
会在接线被摘掉之后照样绿。

### 5.3 验收门（逐字命令与输出）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
      tests/test_assistant_slash_commands.py tests/test_assistant_slash_ui.py \
      tests/test_assistant_panel.py tests/test_perf_guards.py
304 passed in 75.76s (0:01:15)      # .scratch/slash-3/green-acceptance.txt
                                    # 开工前同一条命令：287 passed
                                    # （287 + 17 条新增用例 = 304）

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
      tests/test_assistant_slash_commands.py tests/test_assistant_slash_ui.py
123 passed in 17.07s               # 49 + 42 条用例定义，参数化后 74 + 49 项
```

相邻切面（**只跑不改**）：

```
tests/test_assistant_visual_tokens.py + test_assistant_rewind_ui.py + test_assistant_rewind_wiring.py
70 passed in 13.32s

tests/test_assistant_s6.py        （另一批在改，本批只读）
42 passed in 7.67s

tests/test_architecture.py + tests/test_pr_report_discipline.py
452 passed in 9.83s               # 骨架行预算 + 报告纪律（本报告落盘前跑的那次）
```

```
$ python -m ruff check pet/assistant/commands.py pet/assistant/slash_palette.py \
      pet/assistant/panel.py tests/test_assistant_slash_commands.py tests/test_assistant_slash_ui.py
All checks passed!
```

### 5.4 截图（`QT_QPA_PLATFORM=windows`，6 张，**逐张看过**）

```
$ QT_QPA_PLATFORM=windows python .scratch/slash-3/shots.py
OK     slash3-1-idle-860x580.png    取景框 860x580   可见行 6（页脚还有 8 条）  非底像素 15.51%  44977 bytes
OK     slash3-1-idle-940x680.png    取景框 940x680   可见行 7（页脚还有 7 条）  非底像素 12.43%  49953 bytes
OK     slash3-1-idle-1200x800.png   取景框 1200x800  可见行 8（页脚还有 6 条）  非底像素  8.34%  54822 bytes
OK     slash3-2-busy-860x580.png    取景框 860x580   可见行 6（页脚还有 8 条）  非底像素 15.52%  46366 bytes
OK     slash3-2-busy-940x680.png    取景框 940x680   可见行 7（页脚还有 7 条）  非底像素 12.43%  51411 bytes
OK     slash3-2-busy-1200x800.png   取景框 1200x800  可见行 8（页脚还有 6 条）  非底像素  8.34%  56393 bytes
共 6 张；空白/无内容 0 张          # .scratch/slash-3/shots.txt
```

看过的结论：
- **三档行数 6 / 7 / 8** 与上一批逐档一致 ⇒ `MAX_ROWS 12 → 14` 没有把面板拉高，
  仍是 `_palette_max_rows` 按可用高度收行（"面板不许比窗口高"没松），页脚如实说"还有 N 条"；
- **忙时只有第一行变**：`/new` 第二行从「开一段新对话，现在这段留在历史里」换成
  「这一轮还在运行：先按「停止」或等它结束，才能新建对话」（琥珀色），其余 13 行一个字没动；
- 中文正常、无方块、无阴影、圆角与描边沿用 A1–A3（面板仍是 1px 细线 + `RADIUS_CARD`）。

**灰显是"真的变了色"还是"我看着像"——取色验证**（对 940×680 两张取名字行最暗像素）：

| 取样区域 | 空闲 | 忙时 |
|---|---|---|
| 第 1 行名字 `/new 新对话` | `#2e3458`（`INK`） | **`#667085`**（`INK_MUTED`） |
| 第 1 行第二行 | `#667085`（`INK_MUTED` 说明） | **`#8a5d1e`**（`WARN_TEXT` 原因） |
| 第 2 行名字 `/clear 清空对话`（对照） | `#2e3458` | `#2e3458`（**没被牵连**） |

### 5.5 用户可见行为（本机跑出来的，不是推演）

- `/` 打开候选：14 条，页脚「还有 8 条 · 继续输入可以收窄」（860×580）；
- 忙时回车选中灰掉的 `/new`：状态行显示那句原因，**会话没有被新建**、`service.sent` 为空
  （用例 `test_an_unavailable_command_greys_out_and_enter_explains_instead_of_running`）；
- `/remember 我的周报都放桌面`：`assistant/memory.json` 多一条（`text` 含原话）、气泡里留下的是
  `/remember 我的周报都放桌面`，随后一句「记住：我习惯用中文」也落进**同一份**记忆；
- `/workspace`（写根设成 `<tmp>/写这里`）：状态行 `写文件落在：<tmp>\写这里。改它去 /settings（位置 › 写入目录）。`，
  `repr(config.data)` 前后逐字相同（**一个键都没写**）；
- `ruff` 全绿；`md5sum -c` 三次变异全部还原成功。

### 5.6 红线逐条对照（任务里点名的五条）

| # | 红线 | 钉住它的用例 | 怎么证明它咬得住 |
|---|---|---|---|
| 1 | `/remember` 真的写进记忆，且与「记住：…」**同一条路径** | `test_slash_remember_writes_the_same_memory_as_the_text_prefix`（先 `/remember 我的周报都放桌面`、再 `记住：我习惯用中文`，两次都在 `session_view.memory(config).load()` 里） | 两条通道共用 `_handle_remember` → `notes.remember`；面板侧没有第二份 notes 逻辑（`grep -c "notes_mod.remember" panel.py` = 1） |
| 2 | `/workspace` 给只读回执、**不假装跳转** | `test_slash_workspace_reports_the_write_root_and_writes_nothing`（`repr(config.data)` 前后逐字相同）+ `..._says_so_when_no_root_is_set` | 断言里没有"已打开设置"这类话；只读一个已有键，不调 `activate()`、不 `save()` |
| 3 | `available` 返回 False 时**候选灰掉**且 **Enter 不执行** | `test_an_unavailable_command_greys_out_and_enter_explains_instead_of_running` | 变异检验 #2（摘掉派发的 state）：只靠"回车没新建会话"**咬不住**（回调也判忙）⇒ 另加 `test_the_dispatch_hands_the_command_state_to_the_kernel` 才杀得掉 |
| 4 | 其余 12 条命令**行为不变** | 既有 34 条界面用例全部照旧全绿（`123 passed`）；`test_slash_stop_and_retry_...`、`test_the_three_navigation_commands_...`、`test_slash_clear_*` 一条没改 | 本批对 12 条命令只做了两件事：`suggest` 多传一个 state（`disabled` 全空 ⇒ 一行都不灰）、`invoke` 多一个默认 `state=None`（内核用例全部不传 ⇒ 同一路径） |
| 5 | `suggest` 每字符增量 **≤ 7 µs** | `test_suggest_state_increment_stays_under_seven_microseconds` | 变异检验 #3（改回"每条候选都 replace"）实测红在 **+34.00 µs** |

---

## 六、风险与已知边界

| # | 事 | 说明 |
|---|---|---|
| 1 | **`/new` 的回调仍自己判忙** | 有意保留：`available` 是"灰不灰"，回调是"办不办得成"的兜底（面板之外的调用方也会 `invoke`）。代价是这个判据在两处，好处是摘掉 state 也不会真的新建会话——§5.2-2 那条用例就是为此补的 |
| 2 | 灰显在**选中态**上的对比略弱 | 选中行底色是 `PRIMARY_SOFT`，名字从 `INK` 降到 `INK_MUTED` 的差值比白底小；语义主要靠第二行那句话（`WARN_TEXT`）承载。取色证据在 §5.4 |
| 3 | `/workspace` **只报写根** | 「能读哪些目录」「免确认档位」要读 `exec_trust`（556 行）+ 额外可读目录列表；为一句回执把重模块拉进构造期会碰 `test_perf_guards.py::test_panel_import_does_not_reach_the_chat_engine` 的边界，留给下一批 |
| 4 | 别名「记住」是**故意不给**的 | 留给正文前缀「记住：…」；`/记住 x` 会报"没有这个命令"并指路到 `/记住这条`（有用例钉住两个通道互不吃） |
| 5 | `docs/INDEX.md` 是多批共写区 | 本批只在「PR 报告存档」段首插 1 行 |
| 6 | 面板 7008 → 7068（净 **+60**，`+71/−11`） | 取证预估「约 +40」，实测净 +60（多出来的是 docstring，含"为什么只有 `/new` 挂钩子"那段）。**面板本批没有行预算守卫**；若下一批要给 `panel.py` 钉预算，基线请用 7068 |
| 7 | 其它批次可能踩的点 | ① 任何调用 `panel._handle_remember(text)` 的地方**不用改**（新参数是 keyword-only 带默认值）；② 若另一批要改 `BUSY_NEW_SESSION_REASON` 的字，改 **`commands.py` 的 `BUSY_NEW_SESSION_REASON_COPY`**（面板那一个现在指向它，改面板会在 import 期被还原）；③ 若另一批要动 `commands.BUILTIN_SPECS`，**必须同步 `slash_palette.MAX_ROWS`**（否则 `test_the_palette_cap_covers_every_declared_command` 红）；④ `STATUSES` 现在是 8 个，任何"枚举全走一遍"的守卫都要跟着补；⑤ `Candidate` 多了一个 `disabled` 字段（关键字构造的地方不受影响，位置构造的第 6 个参数才会踩到）；⑥ `suggest()` 多了一个 `state` 关键字参数（默认 `None` ⇒ 既有行为与成本完全不变） |
| 8 | 计数型注释 | 本批把「十一条命令的真实绑定」改成「全部命令的真实绑定」，并把两处 docstring 里的条数去掉：写了数就会漂（这一格已经漂过一次） |
| 9 | **取证里有一处指错路，本批按代码纠正** | `.scratch/wave3/P9-COMMANDS-AND-AVAILABILITY.md` §4.2 建议 `/workspace` 回执写「改它去 /settings（**能力** › 写入目录）」。实际 `chat_agent_write_root` 那一行在 `settings.py:803-805` 的 `GROUP_TITLES[0]` = **「位置」**那张卡里（`GROUP_TITLES = ("位置", "能力", "免确认执行（即时生效）", "表达")`），照取证写会把用户指到错的卡。落地文案是「（位置 › 写入目录）」，行标签「写入目录」与设置页逐字一致 |

**回滚**：六个文件各自独立，`commands.py` 的 `available` 带默认值 ⇒ 回滚任意单文件都不会让
其余文件 import 失败（除 `panel.py` 引用的 `BUSY_NEW_SESSION_REASON_COPY` 与
`STATUS_UNAVAILABLE`，它们与 `commands.py` 必须同进同出）。无落盘数据、无配置键、无迁移。
