# 长任务后台化内核 + 任务中心数据层（D3）

> **基线**：`D:/dsh-pet-wt-cpu`（本树不是 git 仓库，增删由新增文件行数数出）
> **日期**：2026-10-31（任务指定；本机 `date` 实测 `2026-10-30 10:30`，与同批其它报告统一按 10-31 命名）
> **范围**：2 个文件（实现 1、测试 1），**零改动既有文件**
> **取证来源**：`.scratch/assistant-45-completion/HARNESS-GAP-2026-10-31.md` §P0-5
> （「没有 job 注册表，没有『跑完通知你』，关窗即结束」）

## 一、核心特性

**缺口**：用户说"把这 20 个文件里的日期都改一下"然后切走，今天要么盯着，要么放弃——没有
job 注册表、没有"跑完通知你"、关窗即结束。

**本批只做内核 + 数据层，不接界面**（接线留下一批）。新增 `pet/assistant/jobs.py`（842 行，
零 Qt / 零线程 / 零轮询 / 零新依赖）：

| # | 能力 | 说明 |
|---|---|---|
| 1 | 任务注册表 | 每个 job 有 `job_id` / `owner` / `session_id` / `turn_id` / 状态（排队·运行·完成·失败·取消）/ 进度 / 结果摘要 / 失败原因 / 起止时间 |
| 2 | 属主隔离 | 按 `(会话, 属主)` 两级分桶：另一会话或同一会话的另一回合 `get()`=`None`、`jobs()`=`()`、`cancel()`/`finish()`=`False`，**根本没查过那个桶** |
| 3 | 完成通知 | 终态发一条 `JobEvent`，与 `notify.Notice` **同形**（字段是它的超集，`as_notice()` 直接给出既有对象）；去重复用 `notify.OncePerTurn`，限速每会话 3 条 / 10 s 窗口 |
| 4 | 有界 | 并发 4 / 活动 8 / 保留 32 条 / 摘要 200 字 / 事件账本 256 条 / 缓存会话 8 个 / 侧车 256 KB，全部写死常量并有用例钉住 |
| 5 | 取消语义 | 协作式（`cancel=` 回调 + 状态立刻结算成「已取消」），**不许停在运行中**；排队中取消的 job 永远不会被提升；迟到的 `finish()` 不许翻案 |
| 6 | 关窗可查 | 终态原子落盘到该会话自己的侧车；`close_session()` 结算活动任务并释放内存，之后同一个或**全新的**注册表都读得回来 |

**红线 / 不变量**：

* 终态不可变（`done`/`failed`/`cancelled` 之后再变化一律 `False`，不改写已发生的事实）。
* 属主隔离是**结构性的**，不是调用方自觉过滤：所有公开方法第一个参数都是会话，`owner`
  给了就必须相等。
* 有界：任何一项超上限都是**拒绝**（`None`/`False`），不是无界增长。
* 坏数据不抛：坏 JSON / 未知版本 / 超大文件 / 写不出去的磁盘，一律降级（空列表 / 只丢落盘）。
* 内核不 import PySide6，事件驱动，没有常驻线程或定时器。

**对既有通知通道的改动：0 行。** 本批只是 `from . import notify as notify_mod` 复用
`TITLE` / `Notice` / `OncePerTurn` 三个既有公开名字，语义一字未动（任务里"若需极小改动先写进
报告"那条**没有触发**）。

## 二、修改文件说明

### 实现

| 文件 | 行数 | 改动意图 |
|---|---|---|
| `pet/assistant/jobs.py` | **新增 +842** | 本批全部产品代码：状态常量与上限、`Job`（只读快照）/ `_Job`（内部可变记录）/ `JobEvent`（通知载荷）、路径三函数（`jobs_root`/`jobs_path`/`registry_for`）、`JobRegistry`（注册·查询·进度·完成·取消·关窗·写盘·淘汰·提升·事件） |

关键实现点（评审最可能问的四处）：

* **分桶与隔离**（`_Bucket` / `_find`）：一个会话一个桶（内存字典 + 一个 JSON 文件），
  `_find(bucket, job_id, owner)` 是唯一的取用入口——`owner` 给了就必须相等，否则与
  "这条 job 不存在"**不可区分**。所以跨会话/跨回合既查不到也取消不了，没有"先查到再过滤"
  那种会漏的写法。
* **状态机**：`register` 有空位即 `running`、没空位即 `queued`（第 5 个排队）；任一 job
  离开 `running` 后 `_promote` 把最旧的 `queued` 抬成 `running` 并叫一次 `on_start`。
  `cancel` 把状态**立刻**结算成 `cancelled`（不留"取消请求中"这种半截态），随后锁外叫一次
  协作式停止回调。
* **写盘策略**（`_flush` / `_read_bucket`）：只在**终态**写（完成/失败/取消/关窗结算），
  进度不逐次落盘（每步写 = 给磁盘上刑）；原子替换 `tmp + os.replace`，同一套写法与
  `usage.py` / `turn_journal.py` 一致。载入时把残留的 `running`/`queued` **一律结算成
  `cancelled`（原因 `interrupted`）**并立刻回写——进程都没了，它不可能还在跑，界面更不许
  永远转圈。
* **事件**（`_collect_sink`）：锁内只算（占位去重 → 查限速额度 → 造事件），锁外才发；
  出口炸了只记日志，不影响任务状态。限速是每个会话一个 `deque`（长度 ≤ 3），过窗自动
  腾额度，被压掉的条数如实计进 `stats()["suppressed"]`。

### 测试

| 文件 | 行数 | 覆盖 |
|---|---|---|
| `tests/test_assistant_jobs.py` | **新增 +770 / 57 条用例** | 四条主路径（注册/查询/取消/完成）、属主隔离（跨会话 / 同会话跨回合 / 跨宠）、并发与活动与保留与会话缓存四道上限、取消语义（含"任何状态都不许停在运行中"）、完成事件去重与限速与出口异常、关窗后读回、坏数据九种形态、四条静态钉子（零 Qt / 零线程 / 路径同根 / 上限数字） |

### 既有断言：改写 0 处、删除 0 处

本批不改任何既有测试文件，也不改任何既有产品文件（`pet/assistant/panel.py`、`theme.py`、
`task_log.py`、`settings.py`、`chrome.py`、`assistant_styles.qss`、`pet/chat/**`、
`overlay_shell.py`、`window.py`、`app.py`、`chat/widgets.py`、`modern_settings_dialog.py`、
`tests/test_architecture.py` **一字未动**）。骨架行预算因此零占用（`pet/assistant/jobs.py`
是新文件，`panel.py` 本批没碰）。

### 证据文件（不进产品，只做交付证据）

`.scratch/jobs-kernel-2026-10-31/`：`red.txt`（先红的原始输出）、`mutations.py` +
`mutations.txt`（11 条变异检验）、`bench.py` + `bench.txt`（性能实测原始输出）、
`probe_real.py` + `probe_real.txt`（实机探针原始输出）、`jobs.py.orig`（变异前后的
逐字节校验基线）。

## 三、性能分析

**环境**：Windows 11 / Python 3.13.7 / 同一台开发机（其它批次的测试同时在跑）。
**样本**：隔离档 n=40 轮 × 8 次（取最快一轮均值）；循环档 n=2000 轮逐次计时取中位/p95。
**命令**：`QT_QPA_PLATFORM=offscreen python .scratch/jobs-kernel-2026-10-31/bench.py`
（原始输出见 `bench.txt`）。**所有数字都是实测，没有估算**。

### 3.1 单次延迟（两套口径，含义不同）

| 操作 | 隔离（桶内已有 32 条满档） | 循环内中位 / p95（每轮 finish 真写盘） | 说明 |
|---|---:|---:|---|
| `register` | **21.06 µs** | **45.70** / 85.80 µs | 纯内存：uuid4 1.89 + 4 次 `_clip`(0.4/次) + 两条 dataclass + 三处 O(n≤32) 扫描 |
| `get(job_id)` | **1.06 µs** | 12.30 / 25.30 µs | 一次 dict 取 + 一条快照 |
| `jobs(session)`（32 条全量） | **86.54 µs** | 92.90 / 109.70 µs | 每条一个新 `Job` 快照（≈2.7 µs/条）；界面应用 `limit=`（`jobs(limit=5)` = **14.56 µs**） |
| `progress()` | **1.90 µs**（终态被拒时的早退） | 11.40 / 18.40 µs | 热路径：只改两个字段 + 一次 `on_change` |
| `finish()` | **≈1174 µs 增量**（= 一对 1195.29 − register 21.06） | **1534.45** / 2474.30 µs | **一次原子写盘**，见 3.2 |
| `cancel()` | **≈1192 µs 增量**（一对 1213.47 − 21.06，含停止回调） | 1.9 ms 级 | 与 finish 同档：取消也要落盘 |
| 完成并顺带提升一个（排队→运行 + `on_start`） | — | 1810.95 µs | 比 finish 多 **≈277 µs** = 提升 + 一次回调 |
| `finish` + 通知出口 | — | 1830.25 µs | 通知本体只占 ≈300 µs 的噪声内 |
| 新注册表首次读回 32 条 | — | 860.00 µs | 一次 `stat` + JSON 解析 + 32 个快照（进程重启/关窗后第一次查询） |

**两套口径为什么差 2 倍以上**：循环档每次 `finish` 都真的 `os.replace` 一个文件，紧跟着的
`register` 会被同一次 NTFS 元数据更新 + 杀软扫描牵连；隔离档把写盘与计时分离，看的是调用
自身的固有成本。**报告里凡是给"一次操作多少钱"，都用隔离档；凡是给"用户等多久"，用循环档。**

### 3.2 finish 的 1.17 ms 花在哪（cProfile，n=3000）

| 项目 | 每次 | 说明 |
|---|---:|---|
| `nt.replace` | 763 µs | 原子替换：NTFS + 杀软，Windows 上就是这个数 |
| `open` + `write` + `close` | 553 µs | 整个侧车重写（32 条 = 10.8 KB） |
| `json.iterencode` | 151 µs | 32 × 14 字段 |
| `nt.mkdir(parents=True, exist_ok=True)` | **274 µs** | 第一版每次都建目录 → 已改成 `_ensure_dir()` 只在第一次建（**实测 finish 1836 → 1573 µs，省 263 µs**） |
| `nt.stat`（读侧） | 71 µs | 只在校验文件大小时 |

**结论**：一个 job 一生只写一次盘（终态），10.8 KB 侧车、1.5 ms/次；`progress` 与
`register` 不写盘（0 次 I/O）。**没有新增网络、没有新增线程、没有新增定时器、没有轮询**。

### 3.3 上界（实测数字，全部有断言钉住）

| 上界 | 常量 | 实测 |
|---|---:|---|
| 一个会话**同时运行**几个 job | `MAX_RUNNING_PER_SESSION = 4` | 第 5 个 `queued`；空出位置后按注册顺序提升 |
| 一个会话**同时存在**几个活动 job | `MAX_ACTIVE_PER_SESSION = 8` | 第 9 个 `register()` 返回 `None`（拒绝，不抛） |
| 一个会话**保留几条记录** | `MAX_JOBS_PER_SESSION = 32` | 40 个跑完后留下 32 条、最旧的先淘汰、活动任务一条都不淘汰 |
| 内存里缓存几个会话 | `MAX_SESSIONS = 8` | 12 个会话之后 `stats()={'sessions': 8, 'jobs': 8}`，磁盘上 12 个文件一个不少 |
| 单条结果摘要 | `SUMMARY_MAX_CHARS = 200` | 5000 字 → 200 字（末位 `…`） |
| 事件去重账本 | `EVENT_MEMORY = 256` | 复用 `notify.OncePerTurn`（有界 FIFO） |
| 通知限速 | `EVENT_BURST = 3` / `EVENT_WINDOW_S = 10.0` | 7 条完成 → 3 条发出、4 条压掉并计入 `suppressed`；过窗恢复 |
| 侧车文件 | `MAX_STORE_BYTES = 256 KB` | 32 条满载 **11028 字节 = 10.8 KB**（上限的 4.2%） |

**内存上界推导**：最坏 8 会话 × 32 条 × 每条约 0.4 KB ≈ **100 KB**（实测单会话 32 条
`stats()={'sessions':1,'jobs':32}`；`Job`/`_Job` 都是小 dataclass + 定长截断字符串）。
**磁盘上界推导**：会话数不受 `MAX_SESSIONS` 限制（那是内存缓存），但每条会话文件 ≤ 256 KB，
32 条满载仅 10.8 KB——单会话磁盘不可能无界增长。

### 3.4 零轮询证据

`registry` 里注册一个"跑着"的 job，然后**什么都不做** 3 秒（`time.sleep(3)`）：

```
空闲 3.0 s：线程数 1 → 1（差值为 0 = 没有常驻线程）
空闲 3.0 s 的进程 CPU 时间 0.0 ms（0 = 没有轮询）
未终态的 job 不落盘：是
```

加上两条机器化的钉子：`tests/test_assistant_jobs.py:test_the_kernel_never_starts_a_thread_or_a_timer`
（源码里不许出现 `threading.Thread(` / `QTimer` / `.after(` / `while True`，且整个生命周期
线程数不变）与 `test_the_kernel_imports_without_qt`（新解释器里 import 完 `PySide6` 与
`pet.chat.service` 都不在 `sys.modules`）。**推进只由公开方法的调用触发，没有状态机自己跑。**

### 3.5 导入成本

新解释器 `import pet.assistant.jobs` 三次实测 **184.2 / 198.7 / 179.1 ms**（含解释器启动，
基线 `python -c pass` 约 60-70 ms）。多出来的部分是 `notify → turn_journal → chat.terminal_reason`
那条既有链——**不是本批新造的开销**，但下一批接线时应当照 `plan_view` 的先例走
`heavy_imports.lazy_module(...)`（`panel.py:109`），不要把这条链挂在面板模块顶层。

## 四、实机运行记录

**实机 = 真 Windows / 真磁盘 / 真进程，没有 Qt**（内核的能力之一就是脱离 Qt 跑；本批零视觉
改动，因此**没有截图**，也不用 `QT_QPA_PLATFORM=windows` 的特殊字体路径）。
命令：`QT_QPA_PLATFORM=windows python .scratch/jobs-kernel-2026-10-31/probe_real.py`
（原始输出 `probe_real.txt`）。

关键真实输出（逐字）：

```
侧车根 jobs_root=C:\Users\me\AppData\Local\Temp\jobs-probe-43irm5uj\sessions\assistant\jobs
某会话路径 jobs_path=...\sessions\assistant\jobs\sess-probe.json
关窗之前：[('关窗时还在排队的', 'running', None), ('跑着的那一个', 'running', None), ('改第二个目录', 'failed', None), ('把 20 个文件里的日期都改一下', 'done', 0.35)]
  [协作式停止] d277cf4863544221 收到停止
close_session 结算了 2 条；关窗之后：[('关窗时还在排队的', 'cancelled', 'owner-closed'), ('跑着的那一个', 'cancelled', 'owner-closed'), ('改第二个目录', 'failed', ''), ('把 20 个文件里的日期都改一下', 'done', '')]

磁盘侧车 ...\sess-probe.json (1382 字节, version=1, 4 条)
  · '把 20 个文件里的日期都改一下' status=done progress=0.35 summary='20 个文件改成 2026-10-31' reason=''
  · '改第二个目录' status=failed progress=None summary='目录被占用' reason=''
  · '跑着的那一个' status=cancelled progress=None summary='' reason='owner-closed'
  · '关窗时还在排队的' status=cancelled progress=None summary='' reason='owner-closed'

重开一个注册表（模拟重启/关窗后重进）：[('关窗时还在排队的', 'cancelled'), ('跑着的那一个', 'cancelled'), ('改第二个目录', 'failed'), ('把 20 个文件里的日期都改一下', 'done')]
另一条会话什么都看不到：()
另一回合（turn-2）看不到 turn-1 的完成记录：[('关窗时还在排队的', 'cancelled'), ('跑着的那一个', 'cancelled')]

通知出口收到 2 条：
  · [肥鱼助手] 任务「把 20 个文件里的日期都改一下」做完了，点一下回到那一轮结果（带点击回跳=True）
  · [肥鱼助手] 任务「改第二个目录」没做成，点一下回到那一轮看现场（带点击回跳=True）
内存 stats={'sessions': 1, 'jobs': 4, 'suppressed': 0}
```

这段同时证明了六件事：① 现有 `done`/`failed`/`cancelled` 三类终态都落盘且字段完整；
② `progress=0.35` 随终态那一笔一起落盘（进度不单独写盘）；③ 关窗时活动任务被结算成
`cancelled / owner-closed` 且只对真在跑的那个叫了停止回调；④ 重开注册表读回同一个事实；
⑤ 跨会话查不到、同会话跨回合查不到；⑥ 事件载荷能原样喂给**既有**通知出口形状
（`notifier(title, body, on_click=...)`，与 `panel.py:6099-6102` 同一形状）。

### 4.1 先红后绿

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_jobs.py
E   ImportError: cannot import name 'jobs' from 'pet.assistant'
ERROR tests/test_assistant_jobs.py
1 error in 1.21s                     ← 红（red.txt 存档，57 条用例一条都跑不起来）
… 实现之后 …
57 passed in 2.68s                   ← 绿
```

### 4.2 变异检验 11/11 咬住（`mutations.py`，原始输出 `mutations.txt`）

| 变异 | 结果 |
|---|---|
| M1 属主隔离失效（`_find` 不再比 owner） | 1 failed ✔ |
| M2 取消不落地（状态停在运行中） | 2 failed ✔ |
| M3 两层去重一起拆（终态早退 + 占位账本） | 2 failed ✔ |
| M4 速率限制失效 | 1 failed ✔ |
| M5 保留上限失效（记录无界增长） | 1 failed ✔ |
| M6 终态不落盘（关窗后查不到） | 1 failed + 1 passed ✔（另一半靠 M9） |
| M7 排队永不提升 | 1 failed ✔ |
| M8 载入时不结算孤儿运行中记录 | 1 failed ✔ |
| M9 关窗不结算活动任务 | 1 failed ✔ |
| M10 会话缓存不设上限 | 1 failed ✔ |
| M11 活动上限失效（第 9 个也收） | 1 failed ✔ |

`还原后 md5=7a12efe6… 逐字节相同=True`（**这一轮是对最终交付版本重跑的**：`_promote` 改成
"先数一次 running"、`_flush` 改成目录只建一次之后，M7 的锚点字符串随之变化，脚本里那条锚点
已同步更新——第一次重跑就是因为旧锚点找不到而在 M7 处 `assert` 中断，文件未被改动，md5 未变）。

**一处如实记录的"没咬住"，已按事实处理**：去重有**两层**——结构层（终态不可变，`finish`
第二次直接 `False`）与账本层（`notify.OncePerTurn`，先占位再发）。**单独拆任何一层都测不出
差别**（另一层独立挡住），所以 M3 刻意是"两层一起拆"。两层都留着是刻意的：结构层是行为
保证，账本层照 §P0-5 的原话（"完成后恰好一次系统通知，`OncePerTurn` 已有"）复用既有原语，
成本 <2 µs + 一个 ≤256 的字典。**不为它编造一条"咬住"的变异。**

### 4.3 验收命令与真实输出

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_jobs.py tests/test_architecture.py
78 passed in 5.81s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_delivery_notify.py tests/test_assistant_usage.py \
    tests/test_assistant_usage_edges.py tests/test_assistant_plan_view.py
190 passed in 16.38s

$ python -m pytest -q -p no:cacheprovider tests/test_assistant_guards.py tests/test_assistant_namespace.py
52 passed in 11.98s          ← 命名空间/导入边界的静态守卫（新模块没绕过常量）

$ python -m ruff check pet/assistant/jobs.py tests/test_assistant_jobs.py
All checks passed!
```

## 五、下一批接 UI 需要哪三处改动

### ① 面板持有注册表 + "超预算的回合"登记成 job —— `pet/assistant/panel.py`

* **import 槽**：`panel.py:109` 附近（`plan_view_mod = heavy_imports.lazy_module("pet.assistant.plan_view")`
  的同一组），加 `jobs_mod = heavy_imports.lazy_module("pet.assistant.jobs")`。**必须在懒加载组里**
  ——§3.5 实测顶层 import 要多付 ~120 ms。
* **注册表槽**：`panel.py:1183-1188`（`self.todo_view = plan_view_mod.PlanTodoView(bottom)` 那一段）
  旁边加 `self._job_registry = None` + 一个 `_jobs()` 懒建方法
  （`jobs_mod.registry_for(self.config, sink=self._on_job_event)`）。
* **转后台触发**：`panel.py:5299`（`self._active_request_id = request_id`，这一轮真正开始的地方）
  之后判一次时长；阈值用**既有** `pet/agent_exec/coordinator.py:111` 的 `TURN_EXEC_BUDGET_S = 120.0`
  （照 cc-haha 的"前台超 120 秒自动转后台"），超了就 `registry.register(session, owner=turn_uid,
  turn_id=turn_uid, kind="turn", on_start=..., cancel=...)`。
* **回合结束**：`panel.py:5680 / 5818 / 5875`（三处 `self._active_request_id = None` 的收口）
  改成同时 `registry.finish(session, job_id, ok=..., summary=..., error=...)`；「停止」按钮那条
  路径改调 `registry.cancel(session, job_id, reason="user_stop")`。
* 代价：`panel.py` 7068 → 约 **+80~100 行**（该文件无行数守卫，但它是骨架文件，能搬就搬到
  `pet/assistant/jobs_view.py`）。

### ② 把 `JobEvent` 交给既有通知出口 —— `pet/assistant/entry.py`（0 行改动，纯调用）

`entry.py:40 notifier_for(instance)` 与 `entry.py:53 reveal_session(instance, session_id)` 都已
存在，形状与 `panel.py:6085-6102 _emit_delivery_notice` 完全一致，接线就是：

```python
notifier(event.title, event.body,
         on_click=functools.partial(entry.reveal_session, instance, event.session_id))
```

**要不要弹**（隐藏/最小化、系统通知开关、免打扰）那一层今天只在 `notify.should_notify`
里，且它的 `delivered=` 语义绑的是"写盘已确认"。本批刻意**没有**把它复用到 job 上（改它
就是改既有通道语义）——下一批若要复用，正确做法是给 `notify.py` 加一个
`should_notify_job(persisted: bool, hidden: bool, minimized: bool, enabled: bool, quiet: bool)`
薄壳（`persisted` = 我们的 `finish()` 返回 `True`，即已落盘），**不动 `should_notify`**。

### ③ 任务中心视图 —— 新增 `pet/assistant/jobs_view.py`，面板按 `plan_view` 的四处接线

照 `PR-REPORT-PLAN-VIEW-2026-10-31.md` 的成法：新模块放**全部**逻辑（只读视图 + 纯函数文案
+ `apply(snapshots)` 先比签名、没变就一次控件操作都不做），面板只做四处接线
（`panel.py:109` 懒加载 / `1183-1188` 建一次挂上去 / `2315` 附近刷新 / `5656` 事件驱动刷新）。
入口一行摘要：`后台任务 · 2 个在跑 · 1 个完成 ▸`，点开列 3-4 行，每行「停止」调
`registry.cancel(会话, job_id)`；空态整控件 `setVisible(False)`（不写"暂无任务"占位）。

**接线时不要做的事**：不要为 UI 建常驻 `QTimer` 轮询注册表——`on_change` 已经每次状态变化
都推一份快照（本批 `test_every_transition_is_pushed_to_on_change` 钉住），面板只要在槽里
`refresh()`；跨线程时用 queued signal（§P0-5 的风险②）。

## 六、没做到 / 刻意不做（照实登记）

1. **界面未接**：用户今天还看不到任务中心、也没有"跑完通知你"——本批只交付内核与数据层，
   接线是下一批（§五给了确切改动点）。这是任务书划定的边界，不是遗漏。
2. **转后台的判定不在本批**：`TURN_EXEC_BUDGET_S` 的判读、worker 与注册表的结合、
   面板对象被延迟释放时的槽位判定（§P0-5 风险①）都要在面板里做，本批一行没碰 `panel.py`。
3. **过程状态不落盘**：`queued`/`running` 与进度只在内存，进程崩溃后不留痕迹（下一句就是
   "反正也恢复不了"）；落盘只在终态。代价是崩溃后用户看不到"当时在跑什么"——若要，
   需要"启动时写一条 volatile 标记 + 正常退出时删掉"，属另一批的选择。
4. **跨进程未设防**：两个进程同时写同一个侧车文件时，`os.replace` 保证读侧永远看到完整
   文件，但"最后写的那一份赢"（后写的会覆盖前写的记录）。今天每个实例只有主进程写助手
   侧车，所以没有加文件锁；**若将来设置进程也要写 job，必须加锁**（照 `usage.py` 的
   `_IO_LOCK` 不够——那是进程内的）。
5. **限速是每会话固定窗口**，不是令牌桶；窗口是单调钟差值，不随系统时间回拨。
6. **去重账本目前无公开可达的重复路径**（见 §4.2），属预置护栏。
7. **没有全量 pytest**（任务书禁止：会争内存把进程跑崩），也**没有跑 `python -m pet`**。
8. **本树在开工期间被其它批次同步过**（`pet/chat/*`、`pet/assistant/turn.py`、
   `terminal_report.py`、`docs/INDEX.md` 的 mtime 在 09:44–10:30 之间变化过）。我依赖的三个
   外部名字在收尾时逐字核对过：`notify.TITLE="肥鱼助手"`、`Notice` 七字段、
   `OncePerTurn(limit=)`、`turn_journal.OUTCOME_{COMPLETED,FAILED,STOPPED}`。**若别的批次改了
   这几处，本批的 §4.3 需要重跑。**

## 七、别的批次可能踩到的冲突点

1. **`docs/INDEX.md` 是最大的冲突面**：本批按「PR 报告存档」段**末尾追加一行**，与同批
   多个报告改同一个文件的同一段——合并时极易冲突，注意保留每一行（一行一条，不要重排）。
2. **`pet/assistant/guards` 的字面量守卫**：`tests/test_assistant_guards.py::test_only_the_three_assistant_sources_carry_the_literal`
   要求助手包内出现独立字符串 `"assistant"` 的文件**恰好**是
   `cards.py / entry.py / namespace.py / panel.py`。新模块若手写这个字面量会立刻红——
   本批用 `from .namespace import ASSISTANT_NAMESPACE`（已实测 52 passed）。
3. **`turn_journal._sessions_root` 的公式现在有三份副本**（`turn_journal` / `usage` /
   新增的 `jobs._sessions_root`）。本批加了漂移守卫
   （`test_the_store_path_follows_the_session_namespace` 直接比 `journal._sessions_root`），
   所以**改那个公式会让本批的用例红**——这是刻意的，请一起改三处。
4. **`notify.OncePerTurn` / `Notice` / `TITLE` 被本模块复用**：改它们的签名或语义会打穿
   `jobs.py`（`EVENT_MEMORY` 上限、`limit=` 关键字、七个字段名）。
5. **`panel.py` 的行号会漂**：§五引用的 `109 / 1183-1188 / 2315 / 5299 / 5680 / 5818 / 5875 /
   6085-6102` 是 2026-10-31 10:30 的实测行号，接线的批次要重新 `grep` 定位。
6. **`pet/assistant/jobs.py` 这个名字被占了**：如果别的批次也想加一个 `jobs` 模块（例如
   调度侧的 job），请改名或先合并——本批已按 §P0-5 的落点用了这个名字。
