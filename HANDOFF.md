# HANDOFF —— 肥鱼 4.5.x（P0 收口之后的口径页）

> 这一份只写**现在真实是什么**，不写过程。过程与每个决定的理由在 `docs/PR-REPORT-*.md`，
> 索引在 `docs/INDEX.md` 的「PR 报告存档」。**改了代码就同步改这里**，尤其是下面两张表。
>
> 核对日期：**2026-10-31**。每个数字后面都写了核实方式，照着重跑就能验。

---

## 0. 关于这份文件本身

- 2026-10-31 之前仓库里**没有**根级 `HANDOFF.md`，可复核的两条命令：

  ```bash
  git -C <repo> ls-tree -r --name-only HEAD | grep -i handoff
  #   docs/PROJECT_HANDOFF.md        ← 2026-09 早期交接（194 passed 那个时代）
  #   docs/agents/handoff.md         ← 交接纪律本身（活交接放 .scratch/<slug>/）
  #   tests/test_g2_handoff_and_repeat.py
  find . -iname "*HANDOFF*"          # 工作树内只命中批次内副本
  #   ./.scratch/turn-rewind/HANDOFF.md
  ```

  也就是说：那两份"交接文档"（`docs/PROJECT_HANDOFF.md`、`docs/DEV-HANDOVER.md`）都**不含**
  §1/§2 要校准的行数与用例数，历史里也从没有过根级 `HANDOFF.md`（`git log --all` 只出现过
  `.scratch/settings-redesign/HANDOFF.md` 这类批次内副本）。
- 项目纪律（`docs/agents/handoff.md`）：跨任务的活交接放 `.scratch/<feature-slug>/HANDOFF.md`，
  完成的工作不留永久交接。所以**这个根级文件只放"不随批次变"的基线事实**（行预算、
  测试基线、守卫在哪、该读哪份报告），不写"当前在做什么"——那个归批次自己的 `.scratch`。

---

## 1. 结构行预算：当前真实行数（2026-10-31 实测）

核实命令（在任一工作树根跑）：

```bash
wc -l pet/app.py pet/overlay_shell.py pet/chat/widgets.py \
      pet/modern_settings_dialog.py pet/assistant/panel.py pet/assistant/entry.py
```

| 文件 | 实测行数 | 预算 | 余量 | 说明 |
|---|---:|---:|---:|---|
| `pet/app.py` | **4970** | 4988 | 18 | 结构预算唯一真源：`tests/test_architecture.py::APP_PY_LINE_BUDGET` |
| `pet/overlay_shell.py` | **6771** | 6782 | 11 | 2026-10-31 搬走 `_LinkAnimChain` 后净减 26 行；#367 的气泡穿透注入拆进 `pet/bubble_click_through.py`，壳只留 1 行 import + 4 个调用点。新职责仍应优先进 `pet/screen_host/` |
| `pet/chat/widgets.py` | **2771** | 2787 | 16 | AI 对话附件异步批新增约 105 行后只剩 16 行余量；下一次动它前先拆附件/会话职责 |
| `pet/modern_settings_dialog.py` | **2621** | 2671 | 50 | 「C 线第三刀」（`AGENTS.md` 记 2026-11-27 的改动；落到本工作树 2026-11-29 02:03）：把「桌宠」（显示与音乐 / 动作与碰撞 / 角色与素材）与「菜单」（菜单编排 / 快捷启动 / 外观）两个域的装配整块搬进 `pet/settings_domains/deskpet.py`（101 行）/ `menu.py`（84 行），骨架各留一行原地委派 ⇒ 实测 2621，预算按「实测 + 50 行余量」下调 2694 → 2671；守卫 `tests/test_settings_domain_split.py`。此前记的 2678 / 2690（余量 12）是 2026-10-31 的快照 |
| `pet/assistant/panel.py` | **8111** | 8116 | 5 | 2026-11-02 实测 8111：自动释放策略拆到 `pet/assistant/deferred_release.py`（行预算仍按 C 线纪律不上调）。新职责优先进 `search_ui` / `jobs_ui` / `write_confirm` / `deferred_release` 这类职责模块 |
| `pet/assistant/entry.py` | 178 | — | — | 助手装配入口（不是骨架预算文件） |

**预算常量都在 `tests/test_architecture.py`，那份文件是唯一真源**；四个骨架文件的行预算
断言是 `test_c_line_structural_line_budgets`。不要在别处抄一份数字。
本表除 `pet/modern_settings_dialog.py` 一行已于 2026-11-29 刷新外，其余行是 2026-10-31 / 11-02 的快照，
用之前请按常量 + 现场 `wc -l` 重测（例：`pet/app.py` 2026-11-29 实测 **2537** / 预算 **2754**，已与本表那行不符）。

---

## 2. 测试基线（别把"收集数"当"通过数"）

| 口径 | 值 | 出处 / 说明 |
|---|---:|---|
| 收集到的用例数 | **16354** | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider --collect-only tests`（2026-11-02）。它是收集数，**不是通过数** |
| 最近一次**完整跑完且全绿**的全量 | **16336 passed / 18 skipped / exit 0**，56:58 | `.scratch/full-suite-45-final9.log`；同一份源码另有一次连续全绿 `.scratch/full-suite-45-final8.log`（16336 passed，56:41）。收集数 16354 − 跳过 18 = 通过 16336，数对得上 |
| 之前失败轮次 | 5 红 → 1 红 → 原生 139 → 0 红 → 0 红 | `full-suite-45-final{4,5,6,7,8,9}.log`：final4 是助手交付/延迟释放真实回归（已修），final5 是 `panel.py` 行预算（拆 `deferred_release.py` 后 8111/8116），final6 是 `Qt6Core.dll` 原生 access violation，邻近 30 轮压力测试未复现；final7/8/9 连续全绿 |
| 当前树构建 | **双包已按 final8 源码重打并通过安装/升级/卸载与 58/58 部署旅程** | Chat `304,385,351 B` / No-Chat `300,390,319 B`；两个 portable ZIP `testzip()` 均为 None；详细哈希见 `.scratch/45-release/REMOTE-ACTIONS.md` §1 |

**已知 flake（CPU 争用下会翻，单条重跑必过）**——遇到先单跑，不要当回归：

- `tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover`
- `tests/test_assistant_steering_panel.py::test_fix_completed_queued_then_stop_still_keeps_the_supplement`
- `tests/test_assistant_rewind_offthread.py::test_a_second_undo_while_the_first_is_running_does_not_open_a_card`
  （判据已按 2 s 旧路径设为 1 s；全量并行仍可能出现接近阈值的一次，单跑 3/3 通过）
- 全量偶发 **Qt6Core.dll access violation（exit 139）**：2026-11-02 第 6 次全量在 `test_quick_chat.py:59` 命中一次；该文件单跑 30/30、相邻 8 文件 + 该文件连续 30 轮全绿，第 7 次全量 16335 passed 全绿，第 8/9 次又连续 16336 passed 全绿。属于既有 Qt 生命周期崩溃族，遇到先重跑，不能把单次 139 当业务回归，也不能把未复现当成已修复。

---

## 3. 已经落地、**不许改回去**的优化与它们的守卫

"改回去"这件事此前没有任何机器判据拦得住，现在有了。阈值与依据逐条在
`docs/PR-REPORT-PERF-GUARDS-2026-10-31.md` §性能分析。

| 指标 | 现在实测 | 报告 | 守卫（会红的用例） |
|---|---:|---|---|
| `import pet.assistant.panel` 不许拉起 `pet.chat.{service,agent_tools,providers,exec_runtime}` / `pet.agent_exec.coordinator` | 都不在 `sys.modules` | `PR-REPORT-STARTUP-IMPORT-2026-10-30.md`、`PR-REPORT-STARTUP-2-2026-10-30.md` | `test_perf_guards.py::test_panel_import_does_not_reach_the_chat_engine`；`test_assistant_startup2.py` 同族两条 |
| 打开助手（构造）耗时 | 中位 **228 ms**（本机高负载 3 次） | `PR-REPORT-STARTUP-2-2026-10-30.md` §4.1（配对中位 155 ms） | `test_perf_guards.py::test_opening_the_assistant_stays_under_the_construct_budget`（≤700 ms，**粗网**）；精确那一侧是 `test_assistant_startup2.py::test_first_construct_does_not_import_settings_page_or_exec_runtime` |
| 预热就绪后首发送 ÷ 稳态 | **5.4–5.9 倍** | 同上 §4.1（218.6 / 40.8 ms） | `test_perf_guards.py::test_first_send_after_warmup_is_a_small_multiple_of_the_steady_state`（≤10 倍）；`test_assistant_startup2.py` 的预热覆盖三条 |
| 任务记录页单次渲染 p95 | **3.24 ms**（n=20，940×680） | `PR-REPORT-ASSISTANT-UI-A5-TAIL-2026-10-30.md`、`-A5-TAIL2-2026-10-31.md` | `test_perf_guards.py::test_task_log_render_p95_stays_under_budget`（≤12 ms，改前是 61.7–63.0 ms） |
| 记忆注入总量 | **1500 字**（600 热 + 300 纪要 + 600 命中），且 10 条库与 1000 条库**等长** | `PR-REPORT-MEMORY-TIERS-2026-10-30.md` | `test_perf_guards.py` 两条 + `tests/test_memory_tiers.py` 既有 |
| 斜杠命令解析一次 | **2.0–3.3 µs** | `PR-REPORT-SLASH-COMMANDS-2026-10-31.md` §2.1 | `test_perf_guards.py::test_slash_parse_one_call_stays_microseconds`（≤100 µs） |

**守卫的边界（别把它当万灵药）**：计时类闸门只挡数量级回归。实测有一条变异
（构造期把设置页/执行器/`refresh_status()` 搬回来，构造从 228 → 312–365 ms）
**没有**被 700 ms 的闸门咬住，是被 `test_assistant_startup2.py` 的结构断言咬住的；
"预热清单被清空"那条同理（比值 6.6–7.3 仍 < 10，被 `test_warmup_preimports_everything_the_first_send_needs` 咬住）。
所以**结构断言和计时闸门要一起留着**，删掉任何一侧都会留下盲区。

---

## 4. 「哪批之后该重读哪份报告」

按主题查，比按时间查有用。完整索引见 `docs/INDEX.md`「PR 报告存档」（一条一行，含"何时必读"）。

| 你要动的东西 | 先读这些 |
|---|---|
| 助手界面骨架 / 侧轨 / 空态 / 确认框 | `PR-REPORT-ASSISTANT-UI-A1/A2/A3/A4/A5-2026-10-29.md`、`PR-REPORT-ASSISTANT-UI-A6/A7-2026-10-30.md` |
| 助手设置页（三区 + 高级层）、轮数上限 | `PR-REPORT-ASSISTANT-UI-A5-2026-10-29.md` |
| 任务记录页（行池 / 懒建 / 焦点 / 首开） | `PR-REPORT-ASSISTANT-UI-A5-TAIL-2026-10-30.md`、`-A5-TAIL2-2026-10-31.md` |
| 附件与拖放（B1a/B3）、终端卡片（B2）、会话草稿（B1b）、交付通知（B4） | `PR-REPORT-ASSISTANT-ATTACH-REF-B1A-2026-10-29.md`、`-FILE-ENTRY-B3`、`-TERMINAL-B2`、`-SESSION-DRAFT-B1B`、`-DELIVERY-NOTIFY-2026-10-29.md` |
| 启动卡顿（import 链 / 打开 / 预热） | `PR-REPORT-STARTUP-IMPORT-2026-10-30.md`、`PR-REPORT-STARTUP-2-2026-10-30.md` |
| 第一次发送为什么慢 / 预热覆盖了什么 | `PR-REPORT-STARTUP-2-2026-10-30.md` §4.1、`PR-REPORT-FIRST-SEND-WARM-2026-10-31.md` |
| 记忆三层、注入预算、召回打分、淘汰 | `PR-REPORT-MEMORY-TIERS-2026-10-30.md`（后读 `docs/MEMORY-SILENT-PRODUCT-PLAN-2026-10-26.md` 的产品口径） |
| CPU / 帧率 / 解码 / 复用层 | `PR-REPORT-CPU-IDLE-FPS-2026-10-30.md`、`PR-REPORT-CPU-DRAW-3-2026-10-31.md`、`PR-REPORT-CPU-CACHE-4-2026-10-31.md`、`PR-REPORT-CPU-DECODE-2-2026-10-31.md`（**先读 DRAW-3 的测量方法一节**：本机 `process_time` 量化到 15.6 ms，段级只能微基准） |
| 斜杠命令（解析内核 / 候选面板 / 12 条声明） | `PR-REPORT-SLASH-COMMANDS-2026-10-31.md`、`PR-REPORT-SLASH-UI-2026-10-31.md` |
| 回合回退（内核 / 接线 / 目录） | `PR-REPORT-TURN-REWIND-2026-10-31.md`、`PR-REPORT-REWIND-WIRING-2026-10-31.md`、`PR-REPORT-REWIND-DIRS-2026-10-31.md` |
| 计划模式（内核 / 界面） | `PR-REPORT-PLAN-MODE-2026-10-31.md`、`PR-REPORT-PLAN-UI-2026-10-31.md` |
| `ask_user`（模型问到一半问用户） | `PR-REPORT-ASK-USER-2026-10-31.md` |
| 文件处理（文件夹 / 压缩包 / 大文件 / 编码） | `PR-REPORT-FILE-HANDLING-2026-10-31.md` |
| 素材包落点 / 下载目录 | `PR-REPORT-45B-packloc-2026-10-25.md`、`PR-REPORT-PACK-DOWNLOAD-DIR-2026-10-30.md` |
| 4.5 收口：附件隐私 / 附件异步 / 计划执行 / 检索 / 任务中心 / 看屏 / 写授权 | `PR-REPORT-4.5-P0-ASSISTANT-2026-10-31.md`、`PR-REPORT-4.5-CHAT-ATTACH-ASYNC-2026-10-31.md`、`PR-REPORT-4.5-SEARCH-JOBS-UI-2026-10-31.md`、`PR-REPORT-4.5-ASSISTANT-SCREEN-2026-10-31.md`、`PR-REPORT-4.5-WRITE-TRUST-E2E-2026-10-31.md` |
| 设置面与运行时对不上（周期朗读 / 死开关 / 写档位） | `PR-REPORT-4.5-SETTINGS-CLOSURE-2026-10-31.md`、`PR-REPORT-4.5-WRITE-TRUST-E2E-2026-10-31.md`、`docs/SETTINGS-CHANGE-GATES.md` 的 2026-10-31 记录 |
| issue #367 / #370 / #369 P1（气泡穿透、经典窗别名、本进程前台元数据） | `PR-REPORT-4.5-ISSUES-367-370-2026-10-31.md`、`PR-REPORT-4.5-ISSUE-369-P1-2026-10-31.md` |
| 默认构建 / 瘦身 / PyInstaller 惰性导入 | `PR-REPORT-4.5-BUILD-SLIM-2026-10-31.md`、`tests/test_onedir_lazy_imports.py` |
| **4.5 最终收口：全量、双变体、剩余边界** | `PR-REPORT-4.5.0-CLOSURE-2026-10-31.md`（先读这份，再按需下钻各批报告） |
| 性能回到解放前 / 想知道哪里被钉住了 | `PR-REPORT-PERF-GUARDS-2026-10-31.md`（本文件 §3 就是它的摘要） |

---

## 5. 交接时必须核的几件事

1. **`pet/overlay_shell.py` 实测 6777 / 预算 6782（余量 5）**：要加逻辑先看能不能进
   `pet/screen_host/`、`pet/bubble_click_through.py` 或别的职责模块；真要动骨架，必须带
   日期与理由改预算常量，并同步 `AGENTS.md` 的预算表。
2. **`pet/assistant/panel.py` 实测 8113 / 预算 8116（余量 3）**：2026-10-31 收口批已按
   "实测 + 10" 钉进 `ASSISTANT_PANEL_PY_LINE_BUDGET`。新职责进 `search_ui` / `jobs_ui` /
   `write_confirm` 这类职责模块；再要长面板，先拆再按同一条规则校准。
3. **跑测试**：并行施工时只跑定向文件；**全量必须独占机器、同一指纹**：
   `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider <若干文件>`
4. **视觉截图必须 `QT_QPA_PLATFORM=windows`**：offscreen 没有中文字体引擎，截图里全是方块，
   而且首个中文气泡的字形整形成本在 offscreen 下量不到（实测差 430–690 ms）。
5. **动性能相关代码前先跑一遍守卫**：`python -m pytest -q -p no:cacheprovider tests/test_perf_guards.py`
   （约 16 s）；它红了就是你在往回改。
