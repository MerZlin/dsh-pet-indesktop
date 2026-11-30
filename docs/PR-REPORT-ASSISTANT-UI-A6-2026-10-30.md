# 肥鱼助手 A6：异常与恢复的落点（2026-10-30）

**一句话**：助手主面板上，四类"出过问题"的事实（保存失败 / 补充未生效 / 压缩失败·暂停 /
恢复可继续·不可继续）现在各自有一个**不会被下一轮「正在处理… · 完成」吞掉**的落点，而且
同一件事**只有一句话**——措辞全部来自 `pet/assistant/terminal_report.py` 那一份表。

本批没有新增控件、没有新增 QSS、没有新增偏好键、没有新增常驻轮询：落点复用的是 A2 已经
做好的**持久问题行**（状态行下方、输入区上方那一条，带 18px 显式关闭键），只是把它从
"只能挂一件事"改成"一行能同时挂好几件各自独立的事"。

先红后绿的证据：`.scratch/assistant-45-completion/a6-red-before-2026-10-30.txt`
（实现前 7 failed / 3 passed），实现后同一条命令 10 passed。

---

## 修改文件说明

工作树 `D:/dsh-pet-wt-pipe`，行数用 `diff` 对齐主树 A4 基线统计（该树无 `.git`，
所以用 `diff -u` 数增删行，不用 `git diff --numstat`）。

| 文件 | 增删 | 改了什么 + 为什么 |
|---|---|---|
| `pet/assistant/terminal_report.py` | **+43 / −1**（169 → 211 行） | 新增「面板级异常事实」一段常量：`SAVE_FAILED_STATE` / `SAVE_FAILED_DETAIL` / `DRAFT_FAILED_STATE` / `DRAFT_FAILED_DETAIL` / `SUPPLEMENTS_RETAINED_TEMPLATE` / `SUPPLEMENTS_RETAINED_DETAIL` / `RECOVERY_CHECK_FAILED_STATE` / `RECOVERY_CHECK_FAILED_DETAIL` / `COMPACTION_FAILED_STATE` / `COMPACTION_PAUSED_STATE` / `COMPACTION_UNWRITTEN_STATE` / `COMPACTION_DEFERRED_STATE`，加一个 `supplements_retained_state(count)`。**为什么**：这四类事实在今天的面板里各自有 2–4 种说法（详见下节），收敛点必须在既有的唯一措辞表里，不能在面板里再造一张。`_TEXTS[REASON_AWAITING_USER]` 的模板改成同一个 `SUPPLEMENTS_RETAINED_TEMPLATE`（原文「已保留 · {p} 条补充未生效（需要你决定）」），这是**唯一**一处改动词表本身：否则同一件事在状态行和问题行会是两种说法。 |
| `pet/assistant/panel.py` | **+236 / −66**（5077 → 5247 行） | ① 新增问题事实登记表 `_problems`（键 → 一句话 + 悬停明细）与 `_set_problem` / `_clear_problem` / `_render_problems`，`_show_attachment_problem` / `_show_draft_problem` 改走它；② `_set_state` 末尾调用 `_render_problems()`，实现"状态行已经说过的句子问题行不重复、状态行换词时事实自己回到屏上"；③ 保存失败集中到新方法 `_note_save_failure()`（`_confirm_delivery` 的空 journal 分支、`_fail_delivery_barrier`、`_show_terminal` 的失败分支三处共用）；④ 停止 / 失败 / 迟到三条路的补充事实统一到 `supplements_retained_state()` 并登记进问题行；⑤ 压缩轮询到点停表时按真源重画（新增 `_render_compaction_after_giving_up`），`_compaction_display` 的四处异常文案改取表里的常量；⑥ 恢复扫描失败不再只写日志（登记 `RECOVERY_CHECK_FAILED_STATE`）、忙时扫不了改成"欠一次"并在收口后补扫（新增 `_recovery_deferred` / `_maybe_refresh_recovery`）。 |
| `tests/test_assistant_panel.py` | **+333 / −0**（5283 → 5616 行） | 新增「A6 异常与恢复的落点」一节共 **10 条用例**：保存失败不被下一轮吞掉 / 保存失败只有一句话 / 补充未生效三条路同一句 / 失败路径同一句 / 压缩轮询放弃后不再假称在途 / 压缩异常跨回合与换会话仍在 / 忙时扫描不丢恢复入口 / 恢复扫描失败不许沉默 / 恢复卡是可继续与不可继续的落点 / 草稿失败不被状态行吞掉。**既有断言一个字符都没删**（`diff` 显示该文件删除行 = 0）。 |
| `docs/PR-REPORT-ASSISTANT-UI-A6-2026-10-30.md` | 新增 | 本报告。 |
| `docs/INDEX.md` | +1 行 | 按新文档入场规则登记一行（`## PR 报告存档` 段首）。 |

未新增文件、未删除文件；`pet/chat/terminal_reason.py`（13 个 `REASON_*`）**一行未改**——
A6 的四类事实都不是"这一轮怎么结束的"，不该塞进那 13 个码。

### 四类事实的落点（改前 / 改后）

| 类 | 改前（实测，见 `.scratch/assistant-45-completion/a6-probe.py`） | 改后 |
|---|---|---|
| 保存失败（会话/回复写盘） | 状态行一句「保存失败 · 窗口已保留」；**下一轮派发就把它改成「正在处理…」，收口改成「完成」，`_delivery_save_failed` 同时被清零**——整屏再也找不到"上一轮的回答没落盘"（探针 1a → 1b：`'保存失败 · 窗口已保留'` → `'完成'`） | 状态行保留那一句**同时**登记进问题行；下一轮说「完成」时问题行自己把这句话放回来（截图 `a6-4-save-failed-*`：状态行「完成」+ 问题行红字「保存失败 · 窗口已保留」） |
| 保存失败（草稿写盘） | 提示条（持久），但句子是面板现拼的 | 句子改取 `DRAFT_FAILED_STATE` + `DRAFT_FAILED_DETAIL`；键 `draft` 存好之后只撤自己那一条（不再 `_reset_attachment_notice()` 顺手清掉别人的问题） |
| 补充未生效 | **四种说法**：停止「已停下 · 补充未生效（已保留）」/ 失败「N 条补充已保留」/ 迟到「N 条补充未生效（已保留）」/ 词表「已保留 · N 条补充未生效（需要你决定）」；且下一轮「完成」之后四句一起消失（探针 2b → 2c） | 一句话 `supplements_retained_state(n)` =「N 条补充未生效（已保留，不会自动重发）」，停止/失败/迟到/词表四处同源；下一轮「完成」之后仍在问题行（截图 `a6-5-supplements-retained-*`） |
| 压缩失败 / 已暂停 | 读数位红字是对的，但**轮询到点停表时一个字都不改**：真源已 `failed`，屏上还挂着「正在压缩较早的对话…」（探针 3c 里"还在"是运气——那一轮的状态恰好没被覆盖） | 停表时按真源重画（`_render_compaction_after_giving_up`），异常文案取自表里的四个常量；读数跨回合、跨会话切换都在（截图 `a6-3-compaction-failed-*`） |
| 恢复可继续 | 恢复卡（有「继续这一轮/重试/放弃」），但 `_refresh_recovery_card()` 忙时直接 return，**之后没有任何地方再扫一次**——入口要等换会话/重开 | 忙时记 `_recovery_deferred`，本轮收口且写盘屏障清空后由 `_maybe_refresh_recovery()` 补扫（截图 `a6-1-recovery-continue-*`） |
| 恢复不可继续 | 记录损坏时卡还在、「继续」禁用，但**扫描本身失败时只写日志**（探针 4d：卡 `None`、状态行空、提示条空） | 扫描失败登记 `RECOVERY_CHECK_FAILED_STATE`「恢复检查没能做完」（持久、可关、下一次扫成功自己撤掉）；记录损坏仍由卡回答"为什么不能继续、还能做什么"（截图 `a6-2-recovery-blocked-*`：继续是灰的、重试/放弃是活的） |

### 为什么压缩异常不进问题行

压缩是**活的读数**：同一个位置在正常时是「已压缩 N 条」、在途时是「正在压缩较早的对话…」。
把它的异常版搬到问题行会让"压缩这件事"分居两处（正常读数在右端、异常在下面），而这正是
本批要挡的反例。所以压缩异常留在读数位（红字 + 完整原因在 tooltip），本批修的是它被
**过期的在途文案顶掉**这个真实缺陷。

### 既有断言改动：0 处

- `tests/test_assistant_panel.py`：删除行 **0**（纯新增 333 行）；
- `tests/test_assistant_steering_panel.py`、`tests/test_assistant_terminal_codes.py`、
  `tests/test_assistant_delivery_notify.py`、`tests/test_assistant_session_draft.py`：
  **一行未改**，全部照旧通过——它们钉的是「保留」「未生效」「保存失败」「草稿」这些
  **语义锚点**，不是某一整句。唯一改动的是两处**产物文案**（`REASON_AWAITING_USER` 的
  状态行、停止/失败路径的补充后缀），锚点仍在新句子里，所以断言不需要改。

---

## 性能分析

环境：本机 Windows，`QT_QPA_PLATFORM=offscreen`，Python 3.13，PySide6；
脚本 `.scratch/assistant-45-completion/a6-bench.py`，原始输出
`.scratch/assistant-45-completion/a6-bench-2026-10-30.txt`。A/B 是**同一进程内**做的：
把 A6 新增的那一次 `_render_problems()` 换成空操作就是旧行为，其余代码完全相同。

### 1. 稳态开销（每回合都会走的路径）

`_set_state` 每回合被调用 **3.0 次**（实测计数，`bench_turn`），A6 在它末尾多一次
`_render_problems()`：

| 场景 | median | p95 | 每次 `_set_state` 相对 A6 关 |
|---|---:|---:|---:|
| A6 关（空操作） | 136.30 µs | 336.00 µs | — |
| A6 开，无任何事实登记（稳态） | 131.50 µs | 254.00 µs | **−3.5%（在噪声内）** |
| A6 开，3 条事实登记着 | 146.70 µs | 306.40 µs | **+7.6%**（+10.4 µs） |

`_render_problems()` 单独计费：空表 **median 1.30 µs**、1 条事实 **4.60 µs**。
`_set_state` 本身被 QSS 的 `unpolish/polish` 主导（~130 µs），A6 加的那一微秒级调用被它
淹没。折成每回合：稳态 **≈ +4 µs**（3 次 × 1.3 µs），相对一个完整回合（假 service 含事件泵
median **164.71 ms**）是 **0.002%**；异常态才多 ~30 µs/回合。

### 2. 新增路径的成本与触发频率

| 新增调用 | 单次成本 | 何时触发 |
|---|---:|---|
| `_render_problems()` | 1.3 µs（空）/ 4.6 µs（1 条） | 每次 `_set_state`、每次问题登记/撤销 |
| `_note_save_failure()` | median 145.50 µs（含一次 `_set_state`） | **只在写盘失败时**（每回合 0–1 次） |
| 问题行出现/消失（含一次完整布局 + `processEvents`） | 出现 median **4.66 ms**、消失 median **4.06 ms**，行高 **18 px** | 一条事实第一次出现 / 被撤掉；不是每回合都发生 |
| 延迟恢复扫描 `_refresh_recovery_card()` | 流水 0 条 **15.77 ms**、40 条 **72.53 ms**（p95 77.78 ms） | **只在"忙时被打开/切会话导致扫不了"发生过之后**、且面板已收口且写盘屏障已清空时补一次 |

注意最后一行：扫描本身是既有代码（`_load_session` 早就在付这笔钱），A6 只是让它**多发生
一次**（在原本会被整个跳过的情形里）。这个代价换来的是"恢复入口不会丢"，而且在同一台
机器上，它比一次会话加载（`_load_session` 已经包含同一次扫描）没有增加新量级。

### 3. 有没有新的系统调用 / 网络 / 磁盘 / 线程

- **没有新增线程、没有新增常驻定时器、没有新增网络**：本批 diff 里没有一处 `QTimer(` /
  `threading` / `socket`；
- **没有新增磁盘读写**：`_registry` 是纯内存字典，压缩状态与恢复记录都读既有真源；
- 恢复扫描的那一次是既有函数（读 journal 目录 + `_index_ensure`），不是新 IO 路径。

### 4. 内存

- `_problems` 的键是**常量集合**（`attachment`/`draft`/`save`/`supplements`/`recovery`，
  最多 5 个），同一个键反复写只覆盖自己：实测写 200 次后 `len(_problems) == 1`；
- 每条值是一个短字符串 + 一段悬停明细，量级几百字节，**不随回合数增长**；
- 没有新增缓存、没有新增 pixmap。

---

## 实机运行记录

全部在本机（Windows，真实文件系统）跑，不是 CI、不是 mock 网络。

### 1. 先红（实现前）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_panel.py -k "a6_"
...
FAILED tests/test_assistant_panel.py::test_a6_a_save_failure_is_not_swallowed_by_the_next_turns_completion
FAILED tests/test_assistant_panel.py::test_a6_the_save_failure_sentence_comes_from_the_one_table
FAILED tests/test_assistant_panel.py::test_a6_a_retained_supplement_says_one_sentence_everywhere
FAILED tests/test_assistant_panel.py::test_a6_a_failed_turn_uses_the_same_supplement_sentence
FAILED tests/test_assistant_panel.py::test_a6_a_compaction_poll_that_gives_up_stops_claiming_it_is_compressing
FAILED tests/test_assistant_panel.py::test_a6_a_busy_scan_does_not_lose_the_recovery_entry
FAILED tests/test_assistant_panel.py::test_a6_a_recovery_scan_that_cannot_run_is_not_silent
7 failed, 3 passed, 164 deselected
```

完整输出：`.scratch/assistant-45-completion/a6-red-before-2026-10-30.txt`（291 行）。
其中 3 条是"锁定既有落点"的用例（压缩异常跨回合、恢复卡三按钮、草稿失败），实现前后都绿。

### 2. 实现后：定向验收

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_panel.py tests/test_assistant_turn.py \
    tests/test_assistant_visual_tokens.py tests/test_architecture.py
262 passed in 100.16s
```

（同一条命令在机子空闲时跑过两次，都是 `262 passed`；下面这次 100.16 s 是在另一个子代理
并发跑全量、CPU 被争用的情况下取的，所以墙钟偏长——**用例数与结论不受影响**。另一份早先的
记录是 `262 passed in 75.18s`。）

相关族（口径与措辞被本批碰到的文件，一并不许红）：

```
tests/test_assistant_terminal_codes.py tests/test_assistant_delivery_notify.py \
tests/test_assistant_compaction_status.py tests/test_assistant_session_draft.py
→ 178 passed in 22.53s

tests/test_assistant_recovery_panel.py
→ 35 passed in 11.00s

tests/test_assistant_steering_panel.py
→ 34 passed in 12.92s

tests/test_assistant_attachment_retry.py tests/test_assistant_attachments.py \
tests/test_assistant_close_reopen.py tests/test_assistant_k6b1_crash.py \
tests/test_assistant_s6.py tests/test_assistant_guards.py \
tests/test_assistant_wiring.py tests/test_assistant_empty_state_capability.py
→ 145 passed in 45.73s
```

**未跑全量**：同一台机上另一个子代理正在跑全量，争用 CPU 会让已知 flake
（`test_fix_completed_queued_then_stop_still_keeps_the_supplement`）翻转，所以只跑定向与相关族。

### 3. 截图（`QT_QPA_PLATFORM=windows`，真实 Windows 平台渲染中文）

脚本 `.scratch/assistant-45-completion/a6-shots.py`，输出目录
`.scratch/assistant-45-completion/a6-after-2026-10-30/`。四态 × 三档尺寸 + 一张附加态，
共 15 张 PNG，脚本对每张做了一次"非底像素占比"粗检（全部 > 4%，0 张空白），并逐张人工看过
（中文字形正常，不是方块）：

| 态 | 860×580 | 940×680 | 1200×800 |
|---|---|---|---|
| 恢复可继续 | `a6-1-recovery-continue-860x580.png` | `…-940x680.png` | `…-1200x800.png` |
| 恢复不可继续 | `a6-2-recovery-blocked-860x580.png` | `…-940x680.png` | `…-1200x800.png` |
| 压缩失败 | `a6-3-compaction-failed-860x580.png` | `…-940x680.png` | `…-1200x800.png` |
| 保存失败 | `a6-4-save-failed-860x580.png` | `…-940x680.png` | `…-1200x800.png` |
| （附加）补充未生效 | `a6-5-supplements-retained-860x580.png` | `…-940x680.png` | `…-1200x800.png` |

脚本真实输出（节选）：

```
OK  a6-4-save-failed-940x680.png  非底像素 7.67%（抽样 71278）  36954 bytes
OK  a6-5-supplements-retained-940x680.png  非底像素 8.64%（抽样 71278）  39959 bytes
空白图数量：0
```

人工核对的关键内容：`a6-4` 里状态行是「完成」、问题行是红字「保存失败 · 窗口已保留」；
`a6-5` 里状态行「完成」、问题行「1 条补充未生效（已保留，不会自动重发）」；`a6-2` 里
「继续这一轮」是禁用态、旁边「重试 / 放弃」是活的；`a6-3` 里右端红字「压缩失败」。

### 4. 诊断探针（改前的现场，落盘留证）

`.scratch/assistant-45-completion/a6-probe.py`，输出摘录（改前）：

```
--- 1a 会话写盘被拒（回合结束那一刻）
    state_text = '保存失败 · 窗口已保留'  kind='failed'
--- 1b 下一轮正常完成之后（保存失败还在不在）
    state_text = '完成'  kind=''            ← 整屏再没有一句说"没落盘"
--- 2c 下一轮正常完成之后（补充未生效还在不在）
    state_text = '完成'                     ← 四句不同措辞一起消失
--- 4d 恢复扫描本身失败（读不到任何东西）
    recovery_card = None ；notice = '' ；state_text = ''   ← 一个完全正常的窗口
```

### 5. 未做到 / 需要下一批

- **压缩异常的可见强度**：读数位 12px 红字，在 1200×800 下位置更靠右、更不显眼；本批只保证
  它不被过期的在途文案顶掉、并给出完整 tooltip。是否升级成问题行里的一条（与"已压缩 N 条"
  分居两处）留给下一批裁决——我认为那是**视觉取舍**而不是诚实性缺陷，理由见上。
- **保存失败在换会话之后不再重挂**：它是"这条会话的上一轮没落盘"的事实，换走之后问题行按
  会话清空；重开那条会话时由恢复卡（「回复没有确认保存（交付未确认）」）回答同一件事——两处
  用的是不同句子（一句说"没落盘"、一句说"交付未确认"），本批没有强行合并它们，因为后者还
  覆盖"交付确认写失败"这一族更宽的事实。
- **没有真人操作录像**：截图是 `panel.grab()` 的静态帧，鼠标悬停展开 tooltip 的观感未录。
- **未在 125%/150% 缩放下复测**这几张截图的换行（A6 只加一行文字，行高 18px 与既有 12px
  文本一致，但没有实测三档缩放）。
