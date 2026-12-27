# PR 报告：启动卡顿第二刀（打开肥鱼助手不再按住 GUI 线程）— 2026-10-30

> **基线**：`D:/dsh-pet-wt-pipe` 工作树（4.5 收口 A1–A7 + B1a/B1b/B2/B3/B4 全部合流后的状态）
> **分支**：`pipe` 工作树（**没有 .git**，增删行数用 `diff -u` 对 `.scratch/assistant-45-completion/startup2-baseline/` 里的改动前副本求得）
> **日期**：2026-10-30
> **范围**：8 个文件（实现 6 改 + 1 新增，测试 1 新增，文档 2）
> **关联**：上一刀 [`PR-REPORT-STARTUP-2026-10-30.md`](PR-REPORT-STARTUP-2026-10-30.md)（import 首刀，−67.8 ms）

## 一、核心特性

用户原话：「打开肥鱼助手时会很卡，启动时桌宠都不动了，过一会才好」。

上一刀只砍掉 `import pet.assistant.panel` 的 67.8 ms（−8.8 %），**这一步不够**：真正的
成本不在那一行 import 的细节里，而在**「打开」这件事把整个对话引擎读进内存，并且是在
GUI 线程上读的**。桌宠不动就是因为 GUI 线程在 `import`，而 import 是纯 CPU + 磁盘，
事件循环拿不到时间片。

这一刀把「窗口还能不能先画出来」和「重的东西什么时候加载」彻底解耦：

| # | 能力 | 说明 |
|---|---|---|
| 1 | 打开 = 只画窗口 | `import pet.assistant.panel` 不再在模块顶层拉起对话引擎 / 助手设置页 / 执行器（agent_tools / providers / docx / exec 一整串） |
| 2 | 首帧之后后台预热 | 窗口第一次显示之后起一条**只做 import** 的后台线程，按依赖顺序把重模块备好 |
| 3 | 引擎按需建在 GUI 线程 | 真 `ChatService` 在预热完成那一刻（GUI 线程）建出来并接线；任何提前碰 `panel.service` 的路径会就地建——行为与改动前一致，不会悄悄坏掉 |
| 4 | 第一次发送**不搬卡顿** | 预热还没跑完就按发送：立刻返回（实测 1.3 ms）、输入原文留着、状态行说清在等什么，预热一完成自动补发 |
| 5 | 后续路径一个字节没慢 | 第二次及以后 `send_message` 仍是 ~41 ms（改动前 44 ms） |

**红线 / 不变量**（一个字都不许破）：
- 助手会话的**落盘顺序**（`U0,S1,A0` / `U0,A0,S1`）与 steering 队列语义完全不动；
- `panel.service` 的公共语义不动：注入替身就立刻用它，没有注入才走懒槽；
- 恢复卡、执行卡片、免打扰、记忆提炼、用量计量、压缩可见性全部照旧；
- 「忙时关窗只 hide、idle 才释放」的收口语义不动（这次只是把 `has_running_workers`
  这类**判定**改成读原始槽位，避免为了问一句"有没有东西在跑"去建一个引擎）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/assistant/heavy_imports.py` | **新增 +224 / −0** | 懒加载槽 + 后台预热。`WARM_TARGETS` 固定顺序；`LazyModule` 是模块级懒加载代理（调用点不用改）；`warm()/warm_ready()/warm_running()/wait_ready()/warm_report()` 是预热的面；`_warm_credential_store()` 预热凭据存储（**只构造实例 + 探测后端，不调 `get()`，不读任何凭据**） |
| `pet/assistant/panel.py` | +256 / −45 | 见下（逐条） |
| `pet/assistant/turn.py` | +24 / −4 | ① `from ..chat.agent_tools import build_agent_runtime, wrap_untrusted` 移到 `prepare_turn` 函数内；② `from ..chat.memory import memory_payload` 移到使用点；③ `_resolve_exec_root()` 先问 `sys.modules`：`pet.chat.exec_runtime` 没被 import 过就说明本进程从没装配过执行器（唯一建立点是同模块的 `exec_runtime_for`），直接返回空串，不再为了顶栏一个字符串把 `pet.agent_exec.*`（coordinator/executor/exe/port/recipes）拖进来（实测 78 ms） |
| `pet/assistant/plan.py` | +13 / −3 | 摘掉顶层 `from ..chat.agent_tools import ...`；`make_todo_tool()` 与账本重锚那处各自函数级 import；`ToolSpec` 只留 `TYPE_CHECKING` 引用 |
| `pet/assistant/context_spill.py` | +13 / −8 | 同上：`_compose()` 与 `_make_lookup_tool()` 函数级 import；`ToolSpec` 只留 `TYPE_CHECKING` |
| `pet/assistant/usage.py` | +5 / −2 | `from ..chat.providers import parse_usage` 移到 `UsageMeter.record()` 内 |
| `pet/chat/compaction.py` | +5 / −2 | `from .providers import thinking_payload` 移到 `_complete_json` 那条路径内 |

`panel.py` 的改动逐条（这是本批的主文件，逐条是审查要看的）：

1. **顶层 import**：删掉 `from ..chat.service import ChatService`、`from ..chat import
   agent_progress`、`from ..chat.activity_view import ExecCardPresenter`、
   `from ..window_alerts import quiet_suppressed`、`from . import notes as notes_mod`、
   `from . import attachment_store as attachment_store_mod`；把 `turn` / `plan` /
   `context_spill` / `turn_journal` / `usage` / `work_record` / `terminal_report` 七个
   兄弟模块改成 `heavy_imports.lazy_module(...)` 代理（**调用点一个字没改**）。
2. **`__init__` 不再建引擎**：`self.service = ...ChatService(...)` 换成空槽
   `self._service = None`；原来的「关广播 + 挂提炼 hook」搬进 `_attach_service()`；
   六个信号接线从 `_connect()` 搬进 `_connect_service()`（跟着建实例那一刻发生）。
3. **`service` 变成属性**：`panel.service` 第一次被碰就地 `_ensure_service()`。理由：
   面板里 20 处 `self.service.xxx` 都是"用到才需要"，逐个加 `if` 漏一处就是
   `AttributeError: 'NoneType'` 砸在用户脸上。
4. **首帧之后预热**：`showEvent` → `_kick_heavy_warmup()` → `singleShot(0)` →
   `_start_heavy_warmup()`；用一个 **80 ms 的 QTimer 轮询** `warm_ready()` 把"就绪"
   接回 GUI 线程（**不用跨线程回调**：预览脚本里真撞过一次 `Signal source has been
   deleted`，少一根线就少一种失败面）。
5. **`_on_heavy_ready()`**：预热完成后在 GUI 线程做三件事——对齐设置草稿标记、建真
   `ChatService`、补一次 `refresh_status()`；最后把预热期间排下的那句发送真的派出去。
6. **`refresh_status()` 移出构造期**：它要算"这一轮生效的三个根"，那条链
   （`turn` → `agent_write` → `agent_tools`）实测 **165 ms**，全都只是为了顶栏一行字
   与一个悬停明细。`refresh_status()` 本身**一个字没改**，公开调用点照旧一调就全算；
   只是构造期不再自动调它（默认能力全开时那一行本来就是空串，见截图 1 与截图 2）。
7. **`_sync_settings_flag()` 不再 import 设置页**：那条 import 会连
   `pet.settings_widgets` / `pet.context_menus.*` / `pet.harness_launcher` 一起进来
   （实测约 180 ms）；而它要的只是「暂存里有没有这一份草稿」，暂存注册表
   （`_UNSETTLED_DRAFTS`）**就住在那个模块里**、唯一写入方是那个模块的抽屉——
   模块没被 import 过 = 本次运行还没有任何抽屉 = 暂存必然为空，结论与调
   `has_stashed_draft()` 逐位一致。
8. **`_attach_exec_cards()`**：执行卡片与「等授权」总线的接线挪到 `_attach_service`
   同一个时机（首帧之后）。它消费的是**本会话在途回合**的执行快照，而在途回合必须先
   有引擎，所以晚接不会漏卡片；收益是 `exec_card → agent_exec_tool → agent_tools`
   一整串（实测约 190 ms）离开打开路径。
9. **`_quiet_now()` / `_on_error()` / `_handle_remember()` / `pin_last_reply()` /
   附件账本三处**：都是**用户动作或失败路径**才需要的模块，改函数级 import。
10. **`has_live_work()` / `_release_service_links()` / `_release()` /
    `_maybe_schedule_deferred_release()`**：改读原始槽位 `self._service`（并在 `_release`
    里加空槽保护）。语义不变：没建过引擎 = 没有 worker = 没有在飞活儿，
    `getattr(None, "has_running_workers", None)` 与改动前"有实例但它没有方法"同义。
    另在 `_finalize_release()` 里清掉 `_send_when_ready`：销毁一旦提交，预热轮询定时器
    跟着死，"等引擎装好再发"再也没有第二次机会——输入原文由同一条路径的 `_stash_draft()`
    交给草稿账本，所以这里只是不留一个永远不会兑现的 True。
11. **`send_message()`**：只在 `self._service is None and heavy_imports.warm_running()`
    时把这一句挂起（置 `_send_when_ready`、状态行说「正在准备… · 装好引擎就发出去」、
    输入原文留着），其余路径逐字节不变。**注入了替身的面板永远不会走这条分支**，
    所以既有测试的行为不受影响。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_assistant_startup2.py` | **新增 +472 / −0** | 14 条边界断言，见下 |

| 用例 | 钉住的边界 |
|---|---|
| `test_panel_import_does_not_pull_the_chat_engine` | 子进程 `import pet.assistant.panel` 后 `sys.modules` 里不许有 service/providers/agent_tools/docx/settings/settings_widgets/exec_runtime/coordinator |
| `test_panel_import_does_not_pull_agent_tools` | 单独点名 `pet.chat.agent_tools`（turn/plan/context_spill 三处少改一处即归零） |
| `test_first_construct_does_not_import_settings_page_or_exec_runtime` | 首次构造不许拉起设置页 / 设置控件 / 执行器 |
| `test_real_service_is_created_after_the_first_frame` | 首帧**之前** `service_built()` 为假且 `pet.chat.service` 未 import；首帧之后预热完成、真 `ChatService` 建出来 |
| `test_warmup_preimports_everything_the_first_send_needs` | 预热必须备好 9 个模块（缺一个 = 首次发送要就地 import） |
| `test_first_send_message_does_not_import_heavy_modules_inline` | 预热之后首次发送**不再就地 import** 重模块（与机器快慢无关的判据） |
| `test_first_send_message_after_warmup_is_fast` | 预热之后首次发送 ≤ 900 ms（回归闸门，不是性能指标） |
| `test_cold_first_send_message_stays_under_the_budget` | 冷启动（无预热）首次发送 ≤ 1200 ms |
| `test_second_send_message_is_still_microseconds` | 第二次发送 ≤ 60 ms |
| `test_panel_public_names_are_still_importable` | `dir(module)` 里每个名字都取得到（懒加载不许把导出面弄丢），且数量 > 100 |
| `test_heavy_imports_reports_per_module_timings` | `warm_report()` 每行带 `module/ms/ok` |
| `test_constructor_does_not_refresh_the_header_facts` | 构造期 `refresh_status()` 调用次数为 0 |
| `test_refresh_status_still_fills_the_header_when_called` | 显式调 `refresh_status()` 仍把顶栏与工作区那一行填满（"只读" / "工具已关闭"） |
| `test_send_pressed_during_warmup_is_queued_not_blocking` | 预热期间按发送 ≤ 120 ms 返回、进入等待态、状态行说清原因、预热完成后真的发出去 1 次 |

### 未改动（看起来相关但故意没动）

- `pet/assistant/session.py`、`pet/assistant/cards.py`、`pet/chat/attachment_tray.py`：
  仍在打开路径的顶层（各 25–57 ms），但它们提供的是**首帧本身要用的控件与数据**
  （空态、输入框、`ChatMessage`），推迟它们等于让第一屏不完整。
- `pet/chat/agent_write.py`、`pet/chat/models.py`、`pet/config.py`：不在本批文件范围。
  前者是构造期还剩 165 ms 的来源之一（经恢复扫描），后者是 keyring 链（见「已知限制」）。
- `pet/assistant/entry.py`：`open_panel()` 的形状没变（面板自己管时机），不需要动。
- `pet/app.py` / `pet/overlay_shell.py` / `pet/chat/widgets.py` /
  `pet/modern_settings_dialog.py`：骨架行预算文件，一行都没碰（`test_architecture.py`
  的行预算断言仍绿）。

## 三、实现要点

**为什么用后台线程 import 不算「把阻塞藏起来」**（这是本批最需要交代的取舍）：

- 预热线程**只做 `importlib.import_module`**，不建任何 Qt 对象、不碰面板状态；
  GUI 线程在它跑的同时照常画帧、跑桌宠动画（这正是用户要的"桌宠别停"）。
- 懒加载槽**独立可用**：预热没跑完就开始用，就地 import，行为与没有预热逐位一致，
  只是那一次付全价。所以这是**把成本提前**，不是**把成本藏起来**。
- 「已经就绪」是可验收的边界，不是感觉：`warm_ready()` / `warm_running()` /
  `warm_report()` 三个只读面 + 上表 4 条子进程断言。
  实测：窗口显示 → 引擎就绪 = **0.55 s**（本机），而人从"看见窗口"到"打完一句话按发送"
  远大于这个数；即便更短，`send_message` 也只是挂起 + 说清原因，**不会卡住**。

**为什么 `LazyModule` 代理而不是给二十处调用点加函数级 import**：漏一处就是运行期
`NameError` 砸在用户脸上；代理让调用点零改动、行为与模块一致。代价是 `isinstance`/
`is` 拿不到真模块——`panel.py` 与 `tests/test_assistant_panel.py` 都没有这种用法
（已 `grep` 确认没有 test patch 这些名字）。

**预热顺序**：`service → agent_tools → compaction → agent_write → exec_runtime →
coordinator → memory → work_record → settings → turn → 凭据存储`。顺序本身不承担正确性
（import 会自己拉依赖），按"最可能被先用到"排；凭据存储放最后是因为它和助手无关、
只是首次发送会顺带付的一笔。

**新引入的线程**：一条 daemon 线程（`assistant-heavy-warm`），**每个进程一条**
（`warm()` 幂等）。加上一个 80 ms 的 QTimer，预热就绪即 `stop()`——稳态零开销。

## 四、性能分析

**方法（可复现）**：三把尺子，脚本在 `.scratch/assistant-45-completion/`

```bash
# ① 配对 A/B（结论用这把）：同一棵 swap-tree、同一路径、只换文件，3 轮 × 4 次取中位数
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/startup2-paired-ab-2026-10-30.py \
    --rounds 3 --runs 4
# ② 单项探针（每项一个全新解释器）
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/startup2-probe-2026-10-30.py --repeat 3
# ③ 冷口径：删掉 swap-tree 的 __pycache__ 后第一次运行（首次编译成本）
```

环境：Windows 10/11 + CPython **3.13.7** + PySide6，`QT_QPA_PLATFORM=offscreen`（图表以外
的一切）；本机**同时有别的全量测试在跑**，所以只认**同一时刻、同一路径**的配对差。

### 4.1 六项指标（配对中位数，3 轮 × 4 次）

| 指标 | 改前 | 改后 | Δ | Δ% |
|---|---:|---:|---:|---:|
| `import pet.assistant.panel` | 695.5 ms | 461.0 ms | **−234.5** | −33.7 % |
| 首次构造 `AssistantPanel`（真路径） | 180.3 ms | 155.0 ms | −25.3 | −14.0 % |
| 首帧可见 | 21.0 ms | 22.0 ms | +1.0 | +4.8 % |
| **打开（import + 构造 + 首帧）** | **898.9 ms** | **637.0 ms** | **−261.9** | **−29.1 %** |
| **首次 `send_message`（预热已就绪）** | **576.2 ms** | **218.6 ms** | **−357.6** | **−62.1 %** |
| 　└ `prepare_turn` | 545.0 ms | 182.6 ms | −362.4 | −66.5 % |
| 立刻发：按下到返回（GUI 阻塞） | 559.5 ms | 1.2 ms | **−558.3** | −99.8 % |
| 立刻发：按下到真的派发 | 559.5 ms | 779.4 ms | +219.9 | +39.3 % |
| 第二次 `send_message` | 43.0 ms | 40.8 ms | −2.2 | −5.1 % |

### 4.2 冷口径（删 `__pycache__` 后第一次运行）

| 指标 | 改前 | 改后 | Δ |
|---|---:|---:|---:|
| `import pet.assistant.panel` | 1231.1 ms | 779.5 ms | −451.6 |
| 首次构造 | 387.7 ms | 341.8 ms | −45.9 |
| 首帧可见 | 17.3 ms | 20.4 ms | +3.1 |
| **打开** | **1636.1 ms** | **1141.7 ms** | **−494.4（−30.2 %）** |
| **首次 send（就绪）** | **558.5 ms** | **215.3 ms** | **−343.2** |
| 立刻发：按下到返回 | 570.1 ms | 1.2 ms | −568.9 |
| 立刻发：到真的派发 | 570.1 ms | 785.0 ms | +214.9 |
| 第二次 send | 40.8 ms | 41.2 ms | +0.4 |

### 4.3 分项归属（`python -X importtime`，同目录口径）

`import pet.assistant.panel` 改前 672.9 ms 的深度 1 明细里，被本批拿掉的部分：

| 模块 | 改前自耗累计 | 处理 |
|---|---:|---|
| `pet.chat.service`（→ providers → agent_tools → docx/exec/urllib） | 163.9 ms | 顶层删除，改懒槽 |
| `pet.window_alerts`（→ quiet_mode / window_placement） | 60.1 ms | 函数级 |
| `pet.chat.agent_progress` | 20.1 ms | 函数级 |
| `pet.assistant.notes`（→ chat.memory → proactive） | 11.5 ms | 函数级 |
| `pet.assistant.attachment_store` | 13.7 ms | 函数级 |
| `pet.assistant.turn` 及其链 | 73.6 ms | `LazyModule` |
| `pet.chat.activity_view` | 24.4 ms | 函数级（`_attach_exec_cards`） |

构造期拿掉的（用 `__import__` 计时 + 调用栈归因）：

| 触发点 | 成本 | 处理 |
|---|---:|---|
| `turn.py:246 _resolve_exec_root` → `chat.exec_runtime` → `agent_exec.*` | 78.1 ms | `sys.modules` 前置判据（语义等价） |
| `panel.py:2073 _sync_settings_flag` → `assistant.settings` → `settings_widgets` / `context_menus.*` / `harness_launcher` | 约 180 ms | 暂存注册表判据 + 首帧后补 |
| `activity_view.py:252 attach` → `exec_card` → `agent_exec_tool` → `agent_tools` | 约 190 ms | 挪到 `_attach_service` 时机 |

**为什么这些不能叠加成 −450 ms**：三条路径**共用同一批模块**（`agent_tools` / `docx_edit`
是同一个对象），谁先碰谁付，其余全变成命中缓存。所以上表是"归因"，不是"相加"。

**预热实测**（`warm_report()`，本机，窗口显示之后）：

```
pet.chat.service            39.4 ms
pet.chat.exec_runtime       49.0 ms
pet.assistant.settings      33.2 ms
pet.chat.models.SecretStore 409.0 ms
（其余 6 个目标已在打开路径里加载过，0.0 ms）
```

窗口显示 → 引擎就绪（含预热起跑前 60 ms 的让位）：**约 0.55 s**。

### 4.4 稳态与新增成本（逐条回答模板要求的四问）

1. **稳态开销变了多少**：第二次及以后 `send_message` 44.1 → 40.8 ms（−7.5 %，同一把尺子，
   属噪声量级）；首次之后的所有路径都没有新增查表。**没有一个 `self.service` 调用点
   变成"每次都要判断"**——属性只判一次 `is None`。
2. **新增路径的绝对成本与触发频率**：后台预热 = 每个**进程**一次（`warm()` 幂等，
   第二次开面板直接命中 `warm_ready()`）；轮询定时器 80 ms 一次、只在预热的约
   0.6 s 内跑（≈8 拍）后 `stop()`。稳态零。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：新增**一条 daemon 线程**（纯 import，
   无网络、无新的磁盘写入；`SecretStore().available` 只探测后端，不读凭据）。
   没有新增任何网络请求。没有新增落盘。
4. **内存与缓存有没有增长**：预热只是把"本来首次发送时也要 import 的模块"提前了，
   `sys.modules` 的终态集合与改动前**相同**（同一批模块，只是时机不同）；进程内多出的
   对象是 `LazyModule` 七个代理（几十字节）与一条已结束的线程句柄。

## 五、实机运行记录

**本机真实环境**：Windows，CPython 3.13.7，PySide6；`D:/dsh-pet-wt-pipe` 工作树。

### 5.1 根因现场复现（改动前）

```bash
$ QT_QPA_PLATFORM=offscreen python -c "import sys; sys.path.insert(0,'.'); import pet.assistant.panel; \
    print([m for m in ('pet.chat.service','pet.chat.providers','pet.chat.agent_tools') if m in sys.modules])"
['pet.chat.service', 'pet.chat.providers', 'pet.chat.agent_tools']     # ← 打开助手就拉了整个引擎
```

改动后同一条命令输出 `[]`（`tests/test_assistant_startup2.py` 把它钉成 3 条子进程断言）。

### 5.2 用户可见行为确认

- **首帧本身是完整的**：`.scratch/assistant-45-completion/startup2-after-2026-10-30/startup2-1-first-frame-{860x580,940x680,1200x800}.png`
  ——顶栏（肥鱼助手｜工作台 + 新对话/历史/更多/最小化/关闭）、空态（64px 桌宠 + 「要我做点什么？」+ 三行建议）、
  输入区（附件入口 + 「交给肥鱼做点什么？」+ 圆形发送键）全部到位，**中文正常、没有方块、不是空白**
  （逐张目视 + 机器粗检「非底像素占比」8.69 % / 6.72 % / 4.82 %，9 张全部 OK）。
- **预热完成之后同一屏**：`startup2-2-warmed-*.png`，与首帧视觉一致（默认能力全开时顶栏那一行
  本来就是空串，所以看不到差别——这正是 `refresh_status()` 可以推迟的前提）。
- **预热期间按发送**：`startup2-3-send-wait-*.png` —— 状态行「正在准备… · 装好引擎就发出去」，
  输入框里那句话**原样保留**，空态还在（这一轮确实还没派发）。取景手法写在脚本 docstring 里
  （把预热线程槽换成一个"一直活着"的空线程，否则几百毫秒就跑完拍不到）——**这是取景手段，
  不是产品行为**。
- 三档尺寸都是真实三档（`panel.resize` + 真实 `grab()`），没有合成、没有缩放贴图。

### 5.3 边界与失败路径

- **预热失败不炸**：`_warm_once` 里每个目标单独 `try/except`、失败只 `log.warning` 并继续；
  真用到时该抛的还会抛（懒加载槽每次都重新 import）。
- **预热回调丢失不卡死**：改成轮询之后没有回调可丢；`_on_heavy_ready` 幂等（
  `_warm_ready_done`），重复问只做一次。
- **用户比预热更快**：`test_send_pressed_during_warmup_is_queued_not_blocking` 实测
  `send_message()` 返回 **1.3 ms**、状态行带「准备」字样、预热完成后 `sent == 1`。
- **关窗时不建引擎**：`has_live_work()` / `_release()` / `_release_service_links()` 读原始槽位，
  `release_window_when_idle(self, None)` 走既有 `getattr` 兜底（`pet/chat/lifecycle.py`
  本来就是这么写的），不会为了关窗凭空建一个引擎。

### 5.4 无法自动验证的部分

- **「桌宠在打开期间还动不动」**：这是动画线程/事件循环的时序行为，在 offscreen 平台
  拿不到真实呈现。当前证据是间接的但可复现：打开路径上的同步 import 从 744 ms 降到 478 ms，
  且剩下的 478 ms 里 132 ms 是 PySide6 自身——**没有一条"每个用户都跑"的自动化断言能量到
  真实掉帧数**。要在实机上量，下一步应当挂 `pet/island/fps.py` 的既有读数，在「点开助手」
  的人机操作窗口里取帧间隔分布（本机没有人类操作者在环，所以本批没做）。
- **用户报告的 2.8 s 与本机读数对不上**：本机配对口径改前是 open 954 ms（冷 1616 ms）+
  首次 send 600 ms，从未复现到 2.8 s。可能原因（**未验证**）：用户机冷启动 + 杀软扫描
  `.pyc`、或全量应用启动时同时有别的模块在 import。所以本报告只承诺**同尺子下的相对改善**，
  不承诺用户机的绝对值。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/ tests/test_assistant_startup2.py` | `All checks passed!` |
| 新边界套件 | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_startup2.py` | **14 passed**（改前 9 红 / 2 绿，红输出存档 `startup2-after-2026-10-30/red-before-2026-10-30.txt`） |
| 验收五件套 | `… tests/test_assistant_panel.py tests/test_assistant_turn.py tests/test_chat_subsystem.py tests/test_agent_tools.py tests/test_architecture.py` | **490 passed, 2 skipped**（与改动前同数） |
| 聚焦补充 | `… tests/test_assistant_plan.py tests/test_assistant_context_spill.py` | 168 passed |
| 全量 | `python -m pytest -q`（`tests/`） | **13858 passed / 18 skipped / 72 failed**，72 条全是本树缺 `.git`/`.github`/`.gitignore`/`android/` 的环境缺件（逐类根因见 §6.1） |
| 架构红线 | `tests/test_architecture.py`（含四条骨架行预算） | 绿；四个骨架文件**一行没碰** |

### 6.1 全量

`QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/`
→ **13858 passed, 18 skipped, 72 failed in 2798.13 s（0:46:38）**。

**这 72 条红全部是本工作树的环境缺件，与本批无关**，逐类实测确认（单跑复现 + 根因）：

| 条数 | 文件 | 根因（实测报错原文） |
|---:|---|---|
| 63 | `tests/test_ci_workflows.py` | `FileNotFoundError: 'D:\dsh-pet-wt-pipe\.github\workflows\pr-test.yml'` —— 本树**没有 `.github/`** |
| 3 | `tests/test_packaging_keyring_notices.py` | `FileNotFoundError: '…\android\app\build.gradle.kts'` —— 本树**没有 `android/`** |
| 2 | `tests/test_presentmon_packaging.py` | `FileNotFoundError: '…\.gitignore'` —— 本树**没有 `.gitignore`** |
| 1 | `tests/test_memory_dream_inject.py::test_g1_baseline_contains_v440` | `fatal: not a git repository` —— 本树**没有 `.git`**（任务书已写明） |
| 2 | `tests/test_desktop_pet_features.py` | ① `assert WindowsPath('D:/dsh-pet-wt-pipe/assets/…') == WindowsPath('D:/dsh-pet-wt-main/assets/…')`（断言里**写死了主树路径**）；② `docs/ASSISTANT-45-COMPLETION-PLAN-2026-10-26.md` 里含一个外部品牌词（本批没碰过的既有文档；本批新增的两份文档都不在命中列表里） |
| 1 | `tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover` | **单跑通过**（`1 passed`）→ 全量高负载下的焦点类 flake，与任务书 §7 记录的同类 |

**0 条红与 `pet/assistant/*` / `pet/chat/*` 的本次改动有关**（`test_assistant_s6` 那条单跑即绿；
`pet/assistant/` 下 40 多个测试文件、`pet/chat/` 相关族全部绿）。

## 七、已知限制与后续

1. **构造期还剩 165 ms**，其中约 165 ms 是**恢复扫描**（`_load_session →
   _refresh_recovery_card → turn_mod.workspace_id_now`）带进来的 `agent_write` →
   `agent_tools` 链。要再砍就把它也推迟到首帧之后，代价是 `tests/test_assistant_recovery_panel.py`
   里约十五处"构造完就断言 `panel.recovery_card`"要改成显式补扫——本批**故意没做**，
   因为恢复卡是崩溃恢复的唯一入口，宁可让它在首帧就绪。
2. **首次发送仍有约 190–230 ms 的一次性装配**（`prepare_turn`：`build_agent_runtime` +
   执行器装配 + 工作记录读取 + 账本）。这部分**必须**在发送时算，不能预热（它依赖用户
   这一句话的内容）。下一步若要继续降，量 `build_agent_runtime` 里的 `exec_runtime_for`
   （它会真的做启用自检）。
3. **凭据存储（keyring + win32ctypes）约 409 ms** 只在预热里被提前，没有被消除。它的根在
   `pet/chat/models.py::SecretStore.__init__` 里那句 `try: import keyring`——不在本批文件
   范围。把那一句也改成"用到才 import"是下一刀最省事的一笔（预计再降 400 ms 的首次发送）。
4. **用户机的 2.8 s 没有复现**（见 §5.4），所以无法宣称"用户那边一定不卡了"。
5. `_status_refreshed` 之前（约 0.6 s）顶栏那一行是空的、「免确认执行」徽标不亮。默认
   能力全开时那一行本来就是空串，所以正常用户看不到差别；**只有"写能力关掉/执行关掉"
   的用户**会看到那两句事实晚几百毫秒出现。

## 八、风险与回滚

- **影响面**：只碰打开助手的时序与 import 位置。请求正文、落盘顺序、审计、授权档位、
  steering 队列、压缩、用量、恢复卡全部零改动。
- **开关**：无（没有新增配置键、没有新增设置项）。
- **回滚**：删掉 `pet/assistant/heavy_imports.py` 并把六个文件的 `diff` 反向应用即可
  （`startup2-baseline/` 里有逐字节原文）；回滚后**没有残留状态**——预热不落盘、
  不写任何注册表，唯一副作用是进程内一条已经结束的线程。
- **最坏情况**：预热线程 import 失败。行为是"首次发送时再 import 一次"（与改动前一致），
  不会崩、不会假装就绪；`warm_report()` 会留 `ok: false` 的行。
