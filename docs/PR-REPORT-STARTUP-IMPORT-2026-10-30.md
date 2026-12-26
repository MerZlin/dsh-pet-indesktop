# 启动 import 链优化：肥鱼助手启动卡顿第一刀（2026-10-30）

一句话：把 `pet/chat` 与 `pet/context_menus` 两个包的顶层 import 改成按需加载（PEP 562），
并断开 `pet/chat/attachment_tray.py` → `pet.context_menus.registry` 这条只为画 16px 图标而存在的链。
`import pet.assistant.panel` 在**同一目录、交替取样**的口径下 **775.1 → 707.3 ms（−67.8 ms / −8.8%）**。
**「降 ≥500 ms」没有达成**，原因与后续需求见最后一节：剩下的重量在 `pet/assistant/panel.py` 自己的
顶层 import 上，不在本批允许动的三个文件里。

---

## 修改文件说明

本工作树（`D:/dsh-pet-wt-pipe`）**不是 git 仓库**（`git status` → `not a git repository`），
所以下面用的是「与改动前原文逐文件 diff」的增删行数（`git diff --no-index --numstat`，只读），
改动前的原文抄本存在 `.scratch/assistant-45-completion/baseline-files/`。

| 文件 | 行数（前 → 后） | 增删 | 改了什么、为什么 |
|---|---:|---:|---|
| `pet/chat/__init__.py` | 2 → 50 | +50 / −2 | 顶层 `from .models import …` / `from .service import ChatService` 改成 PEP 562 模块级 `__getattr__` + `_LAZY_ATTRS` 表，首次访问才 import 提供该名字的子模块，取到后写回 `globals()` 缓存。**为什么**：这个包是 `pet/chat` 的入口，任何一句 `import pet.chat`（哪怕只要 `agent_progress` 这种叶子）都会把 `service → providers → agent_tools → urllib/ssl/certifi` 整条链拉起来。`from pet.chat import X`（`IMPORT_NAME` + `IMPORT_FROM` 走 `__getattr__`）、`pet.chat.X` 属性访问、`from pet.chat import models` 子模块写法三种都保持可用。 |
| `pet/context_menus/__init__.py` | 5 → 40 | +37 / −2 | 同上手法：`from .modern import build_modern_menu` 改成懒加载。**为什么**：`pet/chat/attachment_tray.py` 只要 `context_menus.icons.vector_widget_icon`，但 import 子模块会先执行包 `__init__`，于是白付 `modern → registry → fun_entry → shared → features` 整条链（实测 `pet.context_menus` 累计 **143.6 ms**／单次原始 capture 147.8 ms，其中 `registry` **136.7 / 141.8 ms**）。`pet/context_menu.py`、`pet/sprite_menu_facade.py` 的 `from .context_menus import build_modern_menu` 一行不用改，拿到的仍是同一个函数对象。 |
| `pet/chat/attachment_tray.py` | 447 → 465 | +21 / −3 | 顶层 `from ..context_menus.icons import vector_widget_icon` 删除，改成模块内 `_vector_widget_icon(parent, icon_name, size)` 薄封装（`from ... import` 落在函数体内），两处调用点（`tool_button`、`AttachmentChip` 兜底预览）改用封装；模块头补一段「import 纪律」说明。**为什么**：托盘只在**真的要画图标**时才需要画笔，import 期不需要——见上一条的 147.8 ms。托盘行为、路径列表唯一真值、通知信号都没动。 |
| `tests/test_chat_subsystem.py` | 4034 → 4084 | +50 / −0 | 新增 `test_chat_package_still_exports_every_name_after_the_lazy_import_cut`：用**真语句** `exec("from pet.chat import ChatService, ChatMessage, ChatSession, ChatSettings, ProviderConfig")` 拿全五个名字，逐个断言 `is` 子模块里那一个对象；再在**子进程**里断言 `import pet.chat` 本身不加载 `service/providers/agent_tools`。 |
| `tests/test_chat_attachments.py` | 416 → 467 | +51 / −0 | 新增两条：`test_attachment_tray_keeps_the_menu_registry_out_of_its_import_chain`（子进程断言三类 `pet.context_menus*` 一个都没进 `sys.modules`）、`test_tool_button_still_draws_its_icon_through_the_deferred_painter`（延迟 import 之后图标仍非空、`pixmap()` 非空——空白图标是这条改动最真实的失败模式）。 |

没有删除任何既有断言（既有断言一个都没改）；`pet/assistant/panel.py` 一行未碰。

**测试文件的位置是刻意的**：任务允许修改的产品文件只有三个，但同一条任务又要求「必须有测试证明」。
测试放进验收命令已经覆盖的两个文件，是为了让它们**真的在验收命令里跑**，而不是新增一个没人跑的
新文件；产品代码范围仍严格是那三个。

---

## 性能分析

环境：Windows、Python 3.13.7、PySide6 6.11.2，本机（同一台机上另有子代理在跑全量测试，
所以绝对耗时整体偏高且抖动大）。全部数字是 `python -X importtime -c "import pet.assistant.panel"`
的实测值，不是估算。

### 1. 两把尺子，为什么以第二把为准

**尺子 A：改前跑一遍、改后跑一遍（各自 5 次，取中位数）**

| | 中位数 | 5 次原始值 |
|---|---:|---|
| 改动前（`probe-before.json`） | **902.3 ms** | 1668.6 / 764.0 / 840.4 / 906.3 / 902.3 |
| 改动后（`probe-after-v1.json`） | **741.9 ms** | 728.2 / 739.3 / 781.6 / 741.9 / 761.4 |
| 差 | **−160.4 ms（−17.8%）** | |

**尺子 B：同一目录交替取样（`startup-paired-ab-2026-10-30.py`，6 轮 × 每轮 5 次，取中位数）**

同一棵树、同一路径，每轮先写入改动前原文测 5 次、再写入改动后测 5 次，逐轮配对：

| 轮次 | before | after | 配对差 |
|---|---:|---:|---:|
| 1 | 790.8 | 696.9 | −93.9 |
| 2 | 774.4 | 707.9 | −66.5 |
| 3 | 775.7 | 706.6 | −69.1 |
| 4 | 773.0 | 677.7 | −95.3 |
| 5 | 764.4 | 715.9 | −48.5 |
| 6 | 776.8 | 717.8 | −59.0 |
| **中位数** | **775.1** | **707.3** | **−67.8（−8.8%）** |

6 轮配对差**全部为负**（同号），方向稳定。

**为什么结论取 B 而不是 A**：A 的 before 是"机器正忙那一刻"测的（首跑 1668.6 ms 是冷缓存 +
CPU 争用的产物），after 是稍后测的；**被切掉的那条链在主频/CPU 争用时本身也会变贵**，
所以 A 把「机器负载差」算进了收益里。B 把目录、磁盘、时刻、机器负载都用配对抵消掉，
是本批唯一能支撑结论的数字：**−67.8 ms（−8.8%）**。

噪声有多大，给一组同代码不同时刻的实测：**同一份改动后的代码**，5 次中位数在不同时刻分别是
741.9 / 707.3 / 656.7 / **868.3** ms（最后一个是收尾复测，此时 A6 代理正在跑它自己的用例）。
跨度 210 ms 说明**任何"单次绝对值"都不能用来验收这类改动**——只有同目录配对差可用。

顺带一个**反面证据**（也影响怎么读这份报告）：把**当前代码原样**拷到 `.scratch/` 下另起一棵树测，
比在仓库根测慢 **+51.5 ms**（3 轮中位数）。也就是说"把旧代码拷到别的目录当基线"这种比法，
收益会虚高 40 ms 上下；本报告不用那种比法。

### 2. 改动前后 Top-15 耗时模块（`-X importtime` 累计值，中位数）

| 改动前（累计 ms） | 改动后（累计 ms） |
|---|---|
| `pet.assistant.panel` 902.3 | `pet.assistant.panel` 741.9 |
| `pet.chat` **272.0** | `pet.chat.service` **179.4** |
| `pet.chat.service` 229.9 | `pet.chat.providers` 174.6 |
| `pet.chat.providers` 203.9 | `PySide6.QtCore` 133.2 |
| `pet.chat.attachment_tray` **163.2** | `PySide6` 108.8 |
| `pet.context_menus.icons` **143.7** | `shiboken6` 104.3 |
| `pet.context_menus` **143.6** | `shiboken6.Shiboken` 67.2 |
| `pet.context_menus.modern` **141.5** | `pet.chat.agent_tools` 64.7 |
| `PySide6.QtCore` 140.5 | `pet.window_alerts` **62.9** |
| `pet.context_menus.registry` **136.7** | `shibokensupport.signature.loader` 57.8 |
| `PySide6` 110.4 | `urllib.request` 54.3 |
| `shiboken6` 107.6 | `logging` 49.2 |
| `shiboken6.Shiboken` 72.6 | `http.client` 44.9 |
| `pet.chat.agent_tools` 71.0 | `pet.feature_activation` 39.7 |
| `shibokensupport.signature.loader` 62.2 | `pet.assistant.cards` 39.2 |

加粗的就是这一刀砍掉的三样：`pet.chat`（272.0 → 3.1，包 `__init__` 只剩三行 import）、
`pet.context_menus.registry` / `modern` / `icons`（**从面板链里彻底消失**，探针里显示 `absent`）、
`pet.chat.attachment_tray`（163.2 → 23.5，只余自身与 `.attachments`）。

### 3. 剩下的 707 ms 花在哪（改后一次实测的 `panel` 直接 import 明细）

| 模块 | 累计 ms |
|---|---:|
| `pet.chat.service`（→ `providers` → `agent_tools` → `urllib/ssl/certifi`） | 170.4 |
| `PySide6.QtCore`（含 shiboken 全栈） | 112.9 |
| `pet.window_alerts`（→ `quiet_mode` → `slot_manager` → `feature_activation` → `logging`） | 72.5 |
| `logging` | 43.0 |
| `pet.assistant.cards` | 31.1 |
| `pet.chat.models` | 24.2 |
| `pet.chat.attachment_tray` | 23.5 |
| `dataclasses` | 22.7 |
| `pet.chat.agent_progress` | 16.1 |
| `pet.assistant.turn` / `notes` / `attachment_store` | 12.9 / 12.7 / 12.1 |
| `pathlib` | 10.7 |
| 其余（`QtGui/QtWidgets`、`attachment_ref`、`context_spill`、`draft_store`、`plan`…） | ≈ 115 |
| `pet.assistant.panel` 自身模块体 | ≈ 40 |

结论：这 707 ms 里，**能被"懒加载"拿走的只剩 ~300 ms 量级**（`service` 170 + `window_alerts` 72 +
`cards/notes/attachment_store/turn` 57），而且它们全部挂在 `pet/assistant/panel.py` 的顶层 import 上。

### 4. 反事实实测：为什么"只再切一刀 panel.py"也不够

在临时树里做了三组**探针**（不是交付改动，`startup-paired-ab-2026-10-30.py` 的 `next` 状态）：

| 状态 | 中位数 | 相对 after |
|---|---:|---:|
| before | 775.1 | — |
| after（本批交付） | 707.3 | −67.8 |
| next（`panel.py` 延迟 `ChatService` + 摘掉 `service/compaction/usage/providers` 的 provider 链 import） | 702.3 | **−9.0** |

切掉整条 provider 链只值 **9 ms**，原因用两条实测钉住：

1. `import pet.assistant.panel` 有**三条独立路径**拉 `pet.chat.providers`：`panel.py:87 → chat.service →
   providers`、`pet/assistant/usage.py:29 → providers.parse_usage`、`pet/assistant/turn.py → chat/compaction
   → providers.thinking_payload`。在 `next` 树里核对 `sys.modules`：`pet.chat.service` 确实为 `False`，
   但 `pet.chat.providers` 仍是 `True`。
2. 真正贵的是 `pet.chat.agent_tools`（单独 133.9 ms），而它被 `pet/assistant/turn.py:27`、
   `plan.py:47`、`context_spill.py:52` 三处直接 import。少切任何一处都不省钱——**它们不叠加**。

### 5. 稳态开销、内存与系统调用

- **稳态开销**：`__getattr__` 只在**首次访问每个名字**时进入一次，取到后写回模块 `globals()`，
  之后就是普通属性查表。实测 `pet.chat.ChatService` 稳态访问 **0.050 µs/次**（20 万次），
  `ChatMessage` **0.059 µs/次**——量不出额外开销。
- **新增路径的成本与触发频率**：首次访问某名字时付一次 `importlib.import_module` 的字典命中 +
  子模块 import（这笔 import 改动前在包 `__init__` 里付，总额不变，只是从"随时可能"推迟到"真要用"）。
  `attachment_tray` 的画笔 import 同理，落在第一次构造托盘/按钮上。
- **内存**：`tools/import_cost.py` 实测（Python 堆增量 / 新增 `pet.*` 模块数）

  | 目标 | 改动前 | 改动后 |
  |---|---:|---:|
  | `pet.assistant.panel` | 24.23 MB / 83 个 | **21.73 MB / 67 个** |
  | `pet.chat`（单独） | 13.36 MB / 24 个 | **0.00 MB / 7 个** |
  | `pet.context_menus`（单独） | 14.45 MB / 27 个 | **0.00 MB / 7 个** |

  内存**没有增长**，而是少了 2.50 MB / 16 个模块（面板链里 context_menus 整条子树不再加载）。
- **新的系统调用/网络/磁盘/线程**：零。改动只涉及 import 时机，没有新增定时器、线程、文件读写或
  网络请求；托盘的行为路径（校验、芯片、取材、`notice` 信号）逐字节未动。

---

## 实机运行记录

全部在本机真实环境执行，命令与真实输出如下。

### 1. 先红后绿（新用例在改动前必须失败）

改动前原文临时写回、跑两条断言、再无条件还原（还原后 3 个文件的 md5 与改动前一致，
`aa16780c… / ac1811cd… / b0325d45…`）：

```
E         AssertionError: ['pet.context_menus', 'pet.context_menus.icons', 'pet.context_menus.registry']
E       assert 1 == 0
=========================== short test summary info ===========================
FAILED tests/test_chat_subsystem.py::test_chat_package_still_exports_every_name_after_the_lazy_import_cut
FAILED tests/test_chat_attachments.py::test_attachment_tray_keeps_the_menu_registry_out_of_its_import_chain
2 failed in 3.82s
```

改动后：

```
...                                                                      [100%]
3 passed in 3.44s
```

### 2. import 存活探针（改动前 / 改动后各一次）

```
--- 改动前 ---
import pet.chat.attachment_tray  -> pet.context_menus: True  | registry: True  | chat.service: True
import pet.chat                  -> service: True  providers: True
import pet.context_menus         -> registry: True
--- 改动后 ---
import pet.chat.attachment_tray  -> pet.context_menus: False | registry: False | chat.service: False
import pet.chat                  -> service: False providers: False models: False
import pet.context_menus         -> registry: False
```

### 3. 验收命令（任务指定的四份用例）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_chat_subsystem.py tests/test_chat_attachments.py \
    tests/test_chat_without_agent_tools.py tests/test_architecture.py
217 passed, 1 skipped in 26.37s
```

同一命令在 **A6 批次写入 `panel.py` 之后**又跑了一次（01:22，当前树状态）：

```
217 passed, 1 skipped in 30.69s
```

### 4. 受改动影响面的补充用例（`context_menus` 建造器 / 附件托盘的真实消费者）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_sprite_menu_parity.py tests/test_assistant_attachments.py \
    tests/test_assistant_attachment_documents.py tests/test_assistant_attachment_ref.py
101 passed in 20.23s
```

### 5. 真机渲染（`QT_QPA_PLATFORM=windows`，中文与图标看得清）

脚本 `.scratch/assistant-45-completion/tray-render-probe.py`（真 QApplication + 真渲染，
不起桌宠主程序、不写配置、不联网）：

```
$ QT_QPA_PLATFORM=windows python .scratch/assistant-45-completion/tray-render-probe.py
platform=windows
accepted=['会议纪要.txt', '截图.png'] notices=[]
tray visible=True size=430x52
chips=2
grab=430x52 saved=True -> D:\dsh-pet-wt-pipe\.scratch\assistant-45-completion\tray-windows.png
tool_button icon null=False pixmap null=False
```

截图里 `.txt` 芯片走的是**延迟加载的画笔**画出的文件线稿图标，`.png` 芯片走真实缩略图，
中文文件名与「TXT · 30 B」都在——说明"把画笔 import 挪进函数"没有把图标弄丢。

### 6. 没能自动验证的部分（如实说明）

- **没有在本机起整套桌宠主程序去点「肥鱼助手」**：主树（`D:/dsh-pet-wt-main`）此刻有另一个子代理在跑
  全量测试，起主程序会与它抢 CPU 并污染它正在测的时序用例；且 `panel.py` 正被另一个代理修改，
  在 pipe 树上起主程序看到的"首次打开面板耗时"并不能代表最终合入形态。
  本报告因此只给 `import pet.assistant.panel` 的 import 侧数字与面板构造无关的托盘渲染证据。
  首次构造面板（1290–1436 ms）与首次 `send_message`（2773–3090 ms）两项本批未复测、未声称改善。
- 面板构造期的懒 import（约 811 ms）属于 `panel.py` 的行为，本批未动，也未测量其变化。

### 7. 时间线：这是共用工作树，必须说明一处干扰

`D:/dsh-pet-wt-pipe` 是并行施工树，本批施工期间**另一个代理（A6 批次）也在写**。本次记录到的
产品文件改动时间戳：

```
01:13 pet/assistant/terminal_report.py   ← A6
01:13 tests/test_assistant_panel.py      ← A6
01:17 pet/assistant/panel.py             ← A6
01:17 tests/test_chat_attachments.py     ← 本批
01:18 pet/chat/__init__.py               ← 本批
01:18 pet/chat/attachment_tray.py        ← 本批
01:18 pet/context_menus/__init__.py      ← 本批
```

影响与处理：

- **结论数字不受影响**：性能结论用的是"同一棵树、同一时刻、只换本批三个文件"的配对测量
  （`startup-paired-ab-2026-10-30.py`，最后一轮 01:16 结束，早于 A6 对 `panel.py` 的 01:17 那次写入），
  A6 的改动在 before/after 两个状态里是同一个常量，被配对差消掉了。
- **绝对耗时可能含 A6 的贡献**：报告里的 775.1 / 707.3 ms 是"那几分钟的树"的总量。
- **验收用例结果是一个快照**：217 passed / 1 skipped 是在当时的树状态下得到的。合入前应在
  合并后的树上重跑同一条命令——本报告不给"永久绿"的承诺。
- 本批没有改 `pet/assistant/panel.py`、`pet/assistant/terminal_report.py`、
  `tests/test_assistant_panel.py` 的任何一行（这三个是 A6 的）。

---

## 未做到与后续需求

### 1. 「`import pet.assistant.panel` 降 ≥500 ms」没有达成

- 实测达成：**−67.8 ms（−8.8%）**，同目录交替 6 轮 6 次同号；另一口径（改前/改后各 5 次中位数）
  是 −160.4 ms，但那个口径混入了机器负载差，不作为结论。
- **为什么达不到**：本批只允许动 3 个叶子文件，而改动后剩下的 707 ms 里，最大的三块都在
  `pet/assistant/panel.py` 的顶层 import 上（`chat.service` 170.4、`window_alerts` 72.5、
  `cards/notes/attachment_store/turn` ≈57）。第 4 节的反事实实验还证明：**只切 panel.py 的
  `ChatService` 一行也不省钱（−9.0 ms）**，因为 providers 与 agent_tools 有 3 条并行入口，必须一起切。

### 2. 要过 500 ms 这一关，下一批至少要动这些文件（本批没动，按约束留作需求）

| 需要的改动 | 文件（本批禁止/超出范围） | 依据 |
|---|---|---|
| `agent_tools` 的 import 从模块顶层推迟到真正建 runtime 时（3 处必须同时改） | `pet/assistant/turn.py:27`、`pet/assistant/plan.py:47`、`pet/assistant/context_spill.py:52` | `pet.chat.agent_tools` 单独 **133.9 ms**；少改一处即 0 |
| `providers` 的顶层 import 推迟（3 条并行入口） | `pet/chat/service.py:8`、`pet/chat/compaction.py:29`、`pet/assistant/usage.py:29` | 只改一条实测 −9.0 ms（≈噪声） |
| `quiet_suppressed` 延迟到真的要判断免打扰时 | `pet/assistant/panel.py`（另一个代理在改） | `pet.window_alerts` 累计 **72.5 ms** |
| 面板"先壳后重"：Qt 壳先可见，`cards/notes/attachment_store/turn/session` 等在建窗后加载 | `pet/assistant/panel.py` + `pet/assistant/*` | 剩余 ≈57 ms 的助手子模块 + 构造期 811 ms 的懒 import 属于同一件事 |
| `ChatService` 延迟到首次构造 | `pet/assistant/panel.py:87`（使用点 `:557`） | 反事实已实测，单切无效，需与 provders 那一批同批做 |

### 3. 一个必须写下来的判断

按本批的实测构成推：**"只靠断开 import 链 + 懒加载"想在这个指标上拿到 −500 ms，
等价于把 panel.py 拆成"轻壳 + 重层"，而不是再切几个叶子文件的 import。**
如果目标数字不能让步，建议把这件事作为一个独立的、允许改 `panel.py` 与 `pet/assistant/*` 的批次来做，
并用本报告里的 `startup-paired-ab-2026-10-30.py`（同目录交替取样）作为唯一口径验收——
否则不同目录/不同时刻的测量差（实测存在 +51.5 ms 的换目录底噪）会把收益读成任意数。

### 4. 复现方式

```
# 单树前后对比（Top-15 模块 + 分项）
python .scratch/assistant-45-completion/startup-probe-2026-10-30.py --label before
python .scratch/assistant-45-completion/startup-probe-2026-10-30.py --label after

# 同目录交替 A/B（结论口径；会自动用 baseline-files/ 里的原文切出 before 状态）
python .scratch/assistant-45-completion/startup-paired-ab-2026-10-30.py --rounds 6 --runs 5

# 真机托盘渲染
QT_QPA_PLATFORM=windows python .scratch/assistant-45-completion/tray-render-probe.py
```

原始数据留在 `.scratch/assistant-45-completion/`：`probe-before.json`、`probe-after-v1.json`、
`paired-ab.json`、`raw-importtime-before.txt`、`raw-importtime-after.txt`、
`raw-importtime-next-state.txt`、`tray-windows.png`、`baseline-files/`（改动前原文）、
`current-files/`（改动后原文）。
