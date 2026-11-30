# 首次发送预热：把「第一次开口」从 659 ms 砍到 68 ms（2026-10-31）

> **工作树**：`D:/dsh-pet-wt-pipe`（本树**不是 git 仓库**，增删行数由动手前 `cp` 的
> 基线 + `difflib` 逐行统计得出；基线取自未改动的主树 `D:/dsh-pet-wt-main`，并用
> `cmp` 确认与 `D:/dsh-pet-wt-cpu` 的同名文件逐字节相同）
> **日期**：2026-10-31　**范围**：2 个实现文件 + 1 个测试文件 + 1 份报告
> **上游**：`.scratch/assistant-45-completion/FIRST-SEND-BREAKDOWN-2026-10-30.md`
> （只读取证，在 `D:/dsh-pet-wt-cpu` 里；本批按它施工，并把它的两个候选之一证成了真因）

## 一、核心结论（先说最要紧的三句）

1. **那 533 ms 的真因找到了：不是字体族，不是 QSS，不是布局——是 `⋯`（U+22EF）
   这一个字形在本进程里第一次被整形时的一次性初始化。** 二分证据：把助手消息格右上角
   `⋯` 按钮的文案换成 ASCII `:`，`bubble.set_state` 从 **435.3 ms 掉到 0.6 ms**；
   其余三个带中文的按钮（「技术详情 ›」「重试」「复制详情」）换成 ASCII **毫无变化**
   （437.9 / 437.9 / 432.6 ms）。单独量
   `QFontMetrics(app.font()).horizontalAdvance("⋯")`：首次 **401.2 ms**、第二次
   **0.0 ms**，换 `Segoe UI Symbol` 也一样贵（426.8 ms）⇒ 与字体族无关，是 shaping
   引擎对这类字形的首次初始化。
2. **`provider_config_for` 的 337 ms 在上一批就已经不是账了，本批实测 2.5 ms。**
   报告认为后台线程预热的是"另一个 `SecretStore()` 实例所以白做"，实测不成立：
   `keyring.get_keyring()` 自己把后端缓存在 `keyring.core` 里，**第二个实例的
   `available` 是 0.0 ms**（首次 212.1 ms 全在 `import keyring` 与首次探测上，那两笔
   上一批的 `_warm_credential_store` 已经在后台付掉）。所以 `models.py` 的 `_usable`
   **保持实例属性、不加进程级缓存**（理由与代价见 §2.2，不是省事是测量结果）。
3. **真正剩在发送路径上的第二笔是 `exec_runtime_for` 冷 184.4 ms**（启用自检子进程 +
   `ExeRegistry.build` + 确认 broker）。它**必须在 GUI 线程**（broker 是 QObject），
   所以挪到"预热收口"那一刻在 GUI 线程做一次。

配对实测（同一 swap-tree、同一路径、只换文件、真显示、3 轮 × 3 次中位）：

| 指标 | 改前 | 改后 | Δ | Δ% |
|---|---:|---:|---:|---:|
| 打开（import+构造+首帧） | 982.8 | **978.3** | −4.5 | −0.5 % |
| **首次发送（预热已收口）** | **659.4** | **68.2** | **−591.2** | **−89.7 %** |
| 　└ 气泡首显 | 415.3 | 3.8 | −411.5 | −99.1 % |
| 　└ `provider_config_for` | 2.5 | 3.2 | +0.7 | — |
| 　└ `exec_runtime_for` | 184.4 | 10.4 | −174.0 | −94.4 % |
| 第二次发送（稳态） | 53.4 | 49.2 | −4.2 | −7.9 % |
| 立刻发：按下到**返回** | 3.9 | 2.6 | −1.3 | −33.3 % |
| 立刻发：按下到**真派发** | 1264.2 | 1259.3 | −4.9 | −0.4 % |

**三个硬指标全部达成**：首次发送 68.2 ms（目标 ≤150，争取 ≤100）；稳态 49.2 ms
（要求 ≤55，改前 53.4）；打开 978.3 ms 未退化（改前 982.8）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/assistant/heavy_imports.py` | **+111 / −6**（224 → 329 行） | ① 新增 `_FONT_WARM_GLYPHS` + `_warm_fonts()` + `_start_font_warm()`：在后台预热线程里**并行**摸一次 `⋯` 的字形度量，把进程级一次性整形从"首次发送"挪走；② `warm(font=None)` 新增 `font` 参数（面板传自己的字体），不传时 `_app_font()` 在调用线程取应用字体——**漏参数不等于静默不做**；③ `_warm_once(font=None)` 在 import 与 keyring 之后 `fonts.join(FONT_WARM_JOIN_S)` 才 `_READY.set()`（**有界等待**：字体线程卡住时照常放行就绪 + 一条 warning，否则面板会永远停在「正在准备…」、发送被永久排队）；④ `_warm_credential_store()` 的 docstring 补上实测结论（第二个实例 0.0 ms），锁住"不加缓存"这个决定；⑤ `_REPORT` 多一行 `QFontMetrics(⋯)`，`warm_report()` 照旧。 |
| `pet/assistant/panel.py` | **+50 / −5**（5462 → 5507 行） | ① 新增 `_ensure_lookup_warm()`（幂等）：在 **GUI 线程**把 `turn.provider_config_for` 与 `chat.exec_runtime.exec_runtime_for` 各跑一遍；`exec_runtime_for` 内部造 QObject，所以**不能**放后台；② `_on_heavy_ready()` 里在"收口"最前面调它（在 `_ensure_service` / `refresh_status` / 补发之前）；③ `_send_text()` 在 `refresh_status()` 之后兜一次——预热完成与用户按发送之间隔着一次 80 ms 轮询，用户可能正好抢在那条缝里；④ `_start_heavy_warmup()` 改成 `heavy_imports.warm(self.font())`（控件字体只能在 GUI 线程取）；⑤ 新增 `self._lookup_warmed` 幂等标记。 |

**新增文件**：无。**删除文件**：无。四个骨架行预算文件（`pet/app.py`、
`pet/overlay_shell.py`、`pet/chat/widgets.py`、`pet/modern_settings_dialog.py`）**一行未动**；
`pet/chat/models.py` 也**一行未动**（见 §2.2）。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_assistant_startup2.py` | **+282 / −13**（472 → 741 行） | 5 条新用例 + 1 条既有闸门改写 + `_run()` 新增 `qpa` 参数 |

新增用例：

| 用例 | 钉住什么 |
|---|---|
| `test_first_send_is_not_slower_than_the_steady_state` | 首次 ≤ 稳态×3 + 40 ms（问"还有没有一次性开销"，与机器快慢无关） |
| `test_first_send_is_instant_on_a_real_display` | **`QT_QPA_PLATFORM=windows`** 下首次发送中位 ≤150 ms（3 个全新进程）——上一批的 218/637 都是 offscreen 口径，**量不到气泡那一笔** |
| `test_send_still_works_when_the_warmup_never_runs` | 把 `heavy_imports.warm` 换成 no-op（永远不 ready）后发送仍必须派发成功、输入区清空 |
| `test_warmup_primes_the_card_menu_glyph` | 预热就绪之后量 `horizontalAdvance("⋯")` ≤20 ms（**这才是真因的机器判据**，比量发送总耗时稳定） |
| `test_a_stuck_font_warm_still_lets_the_engine_become_ready` | 把 `_warm_fonts` 换成睡 60 s、上限压到 0.1 s：**就绪仍必须在 5 s 内放行**（有界等待）。没有这条，字体子系统一卡死就是"发不出去"而不是"慢一点" |
| `test_a_second_secret_store_does_not_re_probe_the_backend` | 第二个 `SecretStore()` 的 `available` ≤5 ms —— 把"`_usable` 不需要进程级缓存"这个前提写成用例，哪天 keyring 不再自己缓存，这条转红才值得去动 `models.py` |

**既有断言的改写（1 处，未删除任何断言）**：

| 位置 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `test_first_send_message_after_warmup_is_fast` | `assert payload["elapsed_ms"] <= 900.0`（预算 900 ms） | `assert payload["elapsed_ms"] <= 150.0`（预算 150 ms） | 900 ms 是上一批"先别更差"的临时门，它放过了本批要压掉的两笔一次性初始化（实测仍有 222.8 ms）。150 是任务书硬指标，也是稳态（约 50 ms）的 3 倍余量。同一函数里脚本也换了：面板改成 `show()` 后等 `_warm_ready_done`（生产时序），否则 GUI 线程那 184 ms 会落在被测量的"发送"里 |

### 2.2 为什么**没有**动 `pet/chat/models.py` 的 `_usable`（任务书前提被实测证伪）

任务书要求"`_usable` 改成进程级缓存，否则后台线程预热的是另一个实例 → 白做"。实测三条：

```
import models                    114.6 ms
SecretStore()#1                  251.1 ms      ← import keyring
.available#1                     212.1 ms      ← 后端探测
SecretStore()#2                    0.0 ms
.available#2（新实例）              0.0 ms      ← 关键：新实例也免费
```

`keyring.get_keyring()` 把后端缓存在 `keyring.core` 里，所以 `_usable` 是不是实例属性
对**耗时没有影响**。改成进程级缓存的代价却是真的：`tests/test_chat_subsystem.py` 有
**7 处** `store._usable = None`（先 `store._keyring = _FakeKeyring` 再重置以强制重新
探测），进程级缓存会让这 7 条用例互相污染。**收益 0.0 ms、代价是动核心凭据路径 + 改 7
条既有用例**，所以不加；改为把"新实例免费"写成用例（见上表最后一条）钉住。

## 三、性能分析

### 3.1 口径（哪些是实测、哪些是估算）

- **实测**：本节所有表格。命令与原始 JSON 都在 `.scratch/assistant-45-completion/`。
- 配对口径：`firstsend-paired-ab-2026-10-31.py`（`pet/` 拷到 swap-tree，同一路径轮换
  换文件），探针 `firstsend-probe-2026-10-31.py`，**`QT_QPA_PLATFORM=windows`**，
  3 轮 × 3 次中位；冷口径 = 删 `__pycache__` 后第一次运行。
- 服务面是假的（`FakeService`：`send/stop/detach/shutdown` + 六个信号），配置落在
  `%TEMP%`，**不联网、不写用户配置、没跑 `python -m pet`**。真实 provider 的线程/HTTP/
  TLS 不在本表任何数字里（它们本来就不占 GUI 线程）。
- **估算（明说）**：§3.5 里"打包版（PyInstaller）数值会更大"是估算，本机没测。

### 3.2 二分：533 ms 到底花在哪（真显示、全新进程、每个变体 2 次、全部 `sent==1`）

第一版探针有三个变体是**假的**（桩替换抛异常被 `_send_text` 的 `except` 吞掉，于是
"耗时归零"只证明这一轮没派发）。修好桩并把 `sent==1` 做成硬判据后的结果：

| 变体 | 发送总耗时 ms | `bubble.set_state` ms | 结论 |
|---|---:|---:|---|
| `base`（什么都不动） | 577.3 | 502.9 | 基线 |
| `no_head`（只跳过 `head.setVisible`） | **67.1** | **0.3** | 成本就在"第一次真正显示"这一下 |
| `plain_body`（正文 QLabel 改 PlainText） | 507.1 | 435.4 | 不是富文本解析 |
| `no_body_text`（正文一开始就空串） | 514.3 | 443.8 | 不是正文字形 |
| `font_cjk`（应用字体换 Microsoft YaHei） | 571.5 | 493.0 | **不是应用字体族** |
| `no_thinking_real`（`ThinkingPanel` 结构等价替身） | 578.9 | 519.3 | 不是思考面板 |
| `head_only`（先手动 `setVisible(True)` 再走原逻辑） | 573.4 | 492.2（其中首次 `setVisible` **491.8**） | 成本精确落在**第一次 `setVisible(True)`** 上 |
| `pre_bubble`（先造一格、`set_state`、摘除） | 91.2 | 767.2（预热自己吃掉 **768.4**） | 预热一格能吃掉这笔钱（上一批的反事实复现） |

再把卡头那四个带文字的控件逐个换成 ASCII（`base` 本轮 491.9 / 435.3）：

| 只换这一个 | 总耗时 ms | `set_state` ms |
|---|---:|---:|
| `⋯` → `:`（菜单按钮） | **69.1** | **0.6** |
| 「技术详情 ›」→ `details` | 494.6 | 437.9 |
| 「重试」→ `retry` | 499.5 | 437.9 |
| 「复制详情」→ `copy` | 487.1 | 432.6 |

平台对照（同一段代码、同一台机器）：`QT_QPA_PLATFORM=offscreen` 的
`set_state` = **0.9 ms**，`windows` = **447.9 ms**。**这就是为什么上一批的配对（offscreen）
与 218 ms 首次发送里根本没有这一笔**——offscreen 没有真正的中文字形引擎。

字形微测（每个都是全新进程，应用字体 `Microsoft YaHei UI`）：

```
inFont('⋯')                        55.1 ms  -> True
horizontalAdvance('技术详情') 首调   0.5 ms  -> 48
horizontalAdvance('⋯') 首调        401.2 ms  -> 6
horizontalAdvance('⋯') 第二次        0.0 ms  -> 6
```

候选字形横向对照（各自全新进程）：`U+22EF ⋯` 658.4 / 0.03 ms、`U+2026 …` 258.6 / 0.03、
`U+2022 •` 20.4 / 0.03、`U+FE19 ︙` 22.0 / 0.06、`U+22EE ⋮` 683.8 / 0.03。
⇒ 这一类"稀有标点"在本机要走额外字体文件的初始化，**换哪个都不免费**；`U+2022`/`U+FE19`
便宜但换字形是设计决策（同一个 `⋯` 也出现在 `pet/assistant/task_log.py`，本批无权改），
所以本批选择**预热而不是换字**。

### 3.3 修法：三笔各自落到哪里

| 一次性成本 | 改前落在 | 改后落在 | 依据 |
|---|---|---|---|
| `⋯` 字形整形 400–690 ms | 首格气泡第一次显示（= 用户按发送那一刻） | **后台预热线程**（与 import 并行，`fonts.join()` 之后才算 ready） | 线程实测 5/5 次 687.8/733.7/699.0/714.7/693.9 ms，**GUI 侧之后量同一字形 1.54/1.65/2.06/1.82/2.23 ms**；只做度量、不建 QObject、不画东西 |
| `exec_runtime_for` 184.4 ms | `prepare_turn` → `build_agent_runtime` | **GUI 线程的 `_on_heavy_ready`**（`_ensure_lookup_warm`） | broker 是 QObject，`exec_runtime.py:342` 必须 GUI 线程；改后发送时那一次调用 10.4 ms（热） |
| `provider_config_for` 2.5 ms | 发送时 | 同上（已经是热的，顺手确认一次） | 上一批的 `_warm_credential_store` 已覆盖 |

**没有把卡顿搬个地方的两条证据**（这是本批最该被质疑的点，所以单列）：

1. **"立刻发"（用户画完第一帧就按发送）的总等待没有变长**：改前 1264.2 ms、改后
   1259.3 ms（按下→真的派发出去）。字形线程与 import 线程并行，没有把 ready 往后推。
   这条路径的语义也没变：`send_message()` 立刻返回（2.6 ms）、输入原文留着、状态行说
   "正在准备…"、装好之后补发（既有用例
   `test_send_pressed_during_warmup_is_queued_not_blocking` 仍绿）。
2. **预热一次都没跑时照旧可用**：新增
   `test_send_still_works_when_the_warmup_never_runs`（把 `warm` 换成 no-op）——
   派发成功、输入区清空。预热是加速，不是前置条件。

### 3.4 稳态开销、新增路径成本与触发频率、资源

| 问题 | 回答（实测） |
|---|---|
| 稳态（第二次起）有没有退化 | **没有，反而略快**：53.4 → 49.2 ms（−7.9 %）。新增的两处调用点都是布尔短路（`_lookup_warmed`），实测 0 次系统调用 |
| 新增路径成本 / 触发频率 | `_ensure_lookup_warm()` **每面板进程一次**（幂等标记），首次 184–190 ms（GUI 线程）、之后 0 ms；`_warm_fonts()` **每进程一次**（在预热线程里，不在 GUI 线程） |
| 新增系统调用 / 网络 / 磁盘 | **无**。字形预热只调 `QFontMetrics.horizontalAdvance`；`_ensure_lookup_warm` 的两条调用在改前本来就各发生一次，只是提前了 |
| 新增线程 | **+1 条 daemon**（`assistant-font-warm`），活约 0.7 s 就退出；预热主线 `assistant-heavy-warm` 一直等到它 join 才 set ready |
| 内存 | 一个 `QFont` 副本 + 一个 `QFontMetrics`（瞬时，随线程结束释放）。没有新缓存、没有新队列 |
| 是否泄漏 | 没有长期引用；`_REPORT` 只多一行字典 |

### 3.5 冷口径（删 `__pycache__` 后第一次运行）

| 指标 | 改前 | 改后 | Δ |
|---|---:|---:|---:|
| 打开（import+构造+首帧） | 1515.8 | 1504.5 | −11.3 |
| 首次发送（预热已收口） | 649.3 | **59.5** | −589.8 |
| 　└ 气泡首显 | 406.0 | 4.2 | −401.8 |
| 　└ `exec_runtime_for` | 181.8 | 8.8 | −173.0 |
| 第二次发送 | 45.4 | 52.0 | +6.6（单样本，波动内） |
| 立刻发：按下到真派发 | 1193.8 | 1271.3 | +77.5（冷口径单样本；热口径 3×3 是 1264.2 → 1259.3，没变） |

**估算**：打包版（PyInstaller）冷 import 更慢，字形初始化那 0.4–0.7 s 也会更靠后，
本批没有测打包版。

## 四、实机运行记录

### 4.1 先红（存档 `.scratch/assistant-45-completion/firstsend-red-summary-2026-10-31.txt`）

```
E       AssertionError: 预热之后首次 send_message 仍要 222.8 ms（预算 150 ms）
E       AssertionError: 首次发送 221.5 ms 仍是一次性量级（稳态 41.6 ms）：还有初始化漏在发送路径上
E       AssertionError: 真显示下首次发送中位 685.1 ms（3 次：[685.1, 706.2, 670.5]，预算 150 ms）
E       AssertionError: 预热就绪之后量 `⋯` 仍要 757.4 ms（说明预热没摸这个字形，这次仍会砸在首次发送上）
================= 4 failed, 2 passed, 13 deselected in 24.66s =================
```

（另 2 条新用例当时就是绿的——它们是"属性保持不变"的守卫：
"预热不跑也能发"与"第二个 SecretStore 免费"。第 3 条守卫
`test_a_stuck_font_warm_still_lets_the_engine_become_ready` 是**实现过程中补的**
（自审 diff 时发现 `fonts.join()` 无界等待会把"就绪"永久按死），它不在先红那一批里，
只做过"改后必绿"的验证——如实记账。）

### 4.2 后绿

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_startup2.py -k "fast or steady or instant or primes"
....                                                                     [100%]
4 passed, 15 deselected in 17.56s
```

**任务书要求的验收命令（6 个文件）**（最终交付代码上重跑，日志存档
`.scratch/assistant-45-completion/acceptance-final-2026-10-31.log`）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_startup2.py tests/test_assistant_panel.py \
    tests/test_assistant_turn.py tests/test_chat_subsystem.py \
    tests/test_agent_tools.py tests/test_architecture.py
510 passed, 2 skipped in 111.29s (0:01:51)
```

（510 = 上一批这批文件的 509 + 本批新增的 1 条守卫。逐文件也单独跑过一遍：
`test_assistant_startup2.py` 20 passed / `test_assistant_panel.py` 174 passed /
`test_assistant_turn.py` 32 passed / `test_agent_tools.py` 105 passed 1 skipped /
`test_architecture.py` 21 passed。）

> **一次"看起来卡住"的排查记录（如实留档）**：合并跑第一次重跑时，后台任务的
> 管道在 9 分钟后仍未收尾，一度怀疑是本批引入的挂起。逐文件跑全部通过、随后
> **把输出重定向到文件再跑一次只用了 108 s**——所以那次是 `| tail -6` 的管道没有
> 收到 EOF（任务包装层的收尾问题），**不是测试挂起**，产品代码里也没有挂起路径。

`ruff`（本批改动的三个文件）：

```
$ python -m ruff check pet/assistant/heavy_imports.py pet/assistant/panel.py \
    tests/test_assistant_startup2.py
All checks passed!
```

> **注意**：已知的两条 flake（`tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover`
> 与 `test_fix_completed_queued_then_stop_still_keeps_the_supplement`）不在上面这 6 个文件里，
> 本批没有碰它们所在的模块。

### 4.3 配对测量（命令 + 真实输出）

```
$ QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/firstsend-paired-ab-2026-10-31.py --rounds 3 --runs 3
建 swap-tree …
  round 1: | before open 1105 send 857 | after open 903 send 74 ms
  round 2: | before open 964 send 659 | after open 1023 send 67 ms
  round 3: | before open 983 send 648 | after open 978 send 68 ms
  cold before: open 1516 ms | send 649
  cold after: open 1504 ms | send 60
```

（完整表见 §1 与 §3.5；原始数据 `firstsend-paired-ab-2026-10-31.json`。）

### 4.4 三档截图（`QT_QPA_PLATFORM=windows`，逐张看过中文）

`.scratch/assistant-45-completion/firstsend-after-2026-10-31/`，3 态 × 3 档 = 9 张：

| 文件 | 看什么 | 结论 |
|---|---|---|
| `firstsend-1-first-reply-{860x580,940x680,1200x800}.png` | 首次发送后的回答：思考面板 + 进行中步骤 + 正文 | 中文正常、`⋯` 可见、无方块 |
| `firstsend-2-card-menu-{...}.png` | 卡头 `⋯` 打开的菜单（复制结论 / 重试 / 打开记录） | 三项中文正常；「重试」在完成态是禁用的（产品行为） |
| `firstsend-3-done-steps-{...}.png` | 终态：步骤折成「2 步 ›」 | 折叠摘要与正文都对；中文正常 |

**取景说明（诚实边界）**：`⋯` 的菜单是**独立顶层弹窗**，`panel.grab()` 截不到它，
所以第 2 组是把 `menu.grab()` 按按钮位置贴回面板图上——合成是**取景手段**，
不是产品渲染（与上一批确认卡那张同一条口径）。其余 6 张是 `panel.grab()` 原图。

## 五、没做到 / 下一步该量哪里

1. **`⋯` 的那 400–690 ms 只是被挪到了后台线程，没有被消除。** 想真消除有三条路，
   都需要产品/设计裁决，本批没动：
   - 换字形（`U+2022`/`U+FE19` 实测只要 20–22 ms）——但同一个 `⋯` 也在
     `pet/assistant/task_log.py`（不属本批文件），只改一处会让两个"更多"不一致；
   - 让卡头的 `⋯` **悬停/焦点才出现**（`task_log.py` 的行已经是这个行为），代价是
     气泡的"更多"从常显变成隐藏发现；
   - 给这一个按钮用一张**图标**而不是字形（不再走 shaping）。
2. **后台线程做 `QFontMetrics` 的线程安全性没有被官方文档明确背书。** Qt 6 的
   `QFontMetrics` 文档页没有写明 reentrant（`QFont` 写明 reentrant）；本批的做法是
   **只做度量、线程内自建 `QFont`/`QFontMetrics`、不建 QObject、不碰控件**，并实测
   5/5 次稳定、GUI 侧之后 1.5–2.2 ms。**残留风险如实登记**：如果将来出现字体相关崩溃，
   第一嫌疑是这里；退路是把它挪回 GUI 线程（代价是窗口刚出来时多 0.4–0.7 s 冻结）。
3. **真机 `python -m pet` 没跑**（按禁令）。所以"用户点开面板→打字→回车"的整链路
   只有组件级证据：面板是真的、QSS/字体是真的、发送路径是真的，但**没有端到端实录**。
4. **有历史的会话 / 带附件的发送没测**（上一批报告 §7.3 同样的边界）。
5. **打包版没测**（估算见 §3.5）。

## 六、别的批次可能踩到的冲突点

1. **`heavy_imports.warm()` 的签名变了**（`warm(font=None)`）。不带参数照旧可用
   （会自己在调用线程取应用字体），但**任何在非 GUI 线程调用 `warm()` 的新代码**
   都会走 `_app_font()` → `QApplication.instance()`（返回 None 就跳过字形预热）。
   目前唯一的产品调用点是 `panel._start_heavy_warmup()`（GUI 线程）。
2. **`_READY` 的语义变严了**：现在它表示"连字形都备好了"，因此
   `heavy_imports.wait_ready()` 的返回时间会比上一批晚 0–0.7 s（取决于 import 与字形
   哪条先跑完）。任何把 `wait_ready()` 当"import 就绪"来用的新代码要注意这一点。
3. **`panel._on_heavy_ready()` 现在多一段 184–190 ms 的同步工作**
   （`_ensure_lookup_warm`）。它跑在 GUI 线程、在预热收口那一拍。如果有别的批次在这个
   回调里加了"必须在 X ms 内完成"的假设，会撞上；反过来，**任何在 `_on_heavy_ready`
   里加耗时操作的人也要知道这里已经有一笔**。
4. **`panel._send_text()` 多一次 `_ensure_lookup_warm()` 调用**（幂等、之后 0 ms）。
   别的批次若在这个函数里插桩计时，第一次会看到那 184 ms 落在 `_send_text` 里
   （只有当预热收口没跑过时才会发生，例如测试里不 `show()` 面板）。
5. **`pet/chat/models.py` 一个字没改**——`_usable` 仍是实例属性。谁要加进程级缓存，
   先看 §2.2 的 7 处 `store._usable = None`，并先跑
   `tests/test_chat_subsystem.py -k secret_store`。
6. **`pet/assistant/cards.py` 一个字没改**（`⋯` 保持原样）。想换那个字形的人，请连带
   `pet/assistant/task_log.py` 一起评估。
