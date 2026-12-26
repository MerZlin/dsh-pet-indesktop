# 确认面的父窗归一：QObject 父窗不许把「建定时任务」变成 5s 后的 `no_surface`

> **基线**：`ca64cc39`（4.5.0 C 线结构预算立账，`fix/45-scheduler-confirm` 分支起点）
> **分支**：`fix/45-scheduler-confirm`　**日期**：2026-10-24
> **范围**：4 个文件（实现 2、测试 1 新建、文档 2 含本文件）
> **关联**：issue #45（调度器确认面父窗，P1 功能阻断）；同族先例 `pet/app.py` 三处
> `parent if isinstance(parent, QWidget) else None`；确认卡本体（防伪造纪律、40s 超时、
> 卡上不许出现 task_id）见 [`PR-REPORT-AGENT-V3-SCHEDULER-2026-10-23.md`](PR-REPORT-AGENT-V3-SCHEDULER-2026-10-23.md)，
> 本文只修它的**父窗入参**，不改任何确认语义；交付证据口径见 [`../AGENTS.md`](../AGENTS.md)
> 的 Delivery evidence discipline。

## 一、核心特性

一句用户语言：**默认（overlay）拓扑下，「让肥鱼建 / 取消一个定时任务」不再 100% 失败。**

链路上有三段各自"都正确"的代码，拼起来却是一次功能阻断：

1. `pet/scheduler/runtime.py:469` 按"父窗就是主窗"的直觉装配
   `QtScheduleConfirm(parent_provider=lambda: getattr(app, "win", None))`；
2. overlay 拓扑下 `app.win` 是 `OverlayShell`——**QObject，不是 QWidget**；
3. `pet/scheduler/create_confirm.py` 的 `_present` 把 provider 返回值原样交给
   `ScheduleConfirmDialog(..., parent=parent)`，而 `QDialog.__init__` 只接受 QWidget，
   构造期抛 `TypeError`。

致命的一步在第三段的**执行位置**：`_present` 跑在 `_Bridge.show_requested` 的 queued 槽里，
Qt 吞掉 Python 异常只往 stderr 打一份 traceback，`pending.shown` 永远不 set——调用线程
（工具 handler 所在的对话 worker 线程）等满 `_SHOW_TIMEOUT_S`（5s）后按 `no_surface`
返回，用户看到的是「没有可显示的窗口，跳过了」。**不是"没有界面"，是界面被自己的父窗参数
毒掉了。**

| # | 能力 | 说明 |
|---|---|---|
| 1 | 父窗归一 | 新增 `pet/chat/exec_confirm.widget_parent()`：非 QWidget 一律按"无父窗"处理，两个确认面共用这一处判定 |
| 2 | 行为不变 | QWidget 父窗原样传下去（`dialog.parent() is parent` 由新用例钉住） |
| 3 | 失败可观测 | `_present` 的建窗与父窗取用都补了一条 `log.exception`（原来 provider 异常被静默吞掉、建窗异常只有 stderr 一份 traceback） |
| 4 | 同族防御 | 受控执行 v2 的 `QtConfirmBroker._present` 走同一条归一（产品侧当前 `parent_provider` 为 `None`，是潜在缺陷而非现存故障） |

**红线 / 不变量**：

- 归一**只**影响"父窗能不能当 QWidget 用"，不改变任何 `no_surface` 的判定口径（没有
  QApplication / 无 bridge 仍然 `no_surface`），也不改变确认卡的任何防伪造语义
  （默认焦点、`Enter`/`Space` 永不构成允许、真实点击判定、超时即拒绝）。
- `QWidget` 父窗的行为逐位不变：对话框仍然挂在那个 parent 上。
- 建窗失败仍然是 fail-closed：`_present` 提前返回 → `shown` 不 set → 5s 后 `no_surface`
  → `create_task` 退还确认预算、零落盘。**没有**引入"建不出窗口就当允许"。

## 二、修改文件说明

`git diff --numstat`：

```
21	1	pet/chat/exec_confirm.py
11	2	pet/scheduler/create_confirm.py
```

新增文件：`tests/test_confirm_surface_parent.py`（+223）、本报告、`docs/INDEX.md` 一行。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/exec_confirm.py` | +21 / −1 | ① 新增 `widget_parent(parent)`（模块级、进 `__all__`）：`parent if isinstance(parent, QWidget) else None`，docstring 写清"为什么父窗可能是 QObject"与"为什么这会变成 5s 的 no_surface"；② `QtConfirmBroker._present` 里 provider 异常分支补 `logging.getLogger(__name__).exception(...)`（原来 `except Exception: parent = None` 连日志都没有）；③ 归一那一行插在 provider 取用之后；④ `ExecConfirmDialog(...)` 构造包 `try/except` + `log.exception("执行确认框建不出来（本次按不可展示处理）")` 后 `return`——建窗在 queued 槽里，抛出去只有 stderr 能看到，行为仍是 fail-closed（`shown` 不 set）。 |
| `pet/scheduler/create_confirm.py` | +11 / −2 | ① `QtScheduleConfirm._present` 同样三件事：provider 异常日志、`parent = widget_parent(parent)`（并加注释指向 `pet/app.py` 的同一先例）、建窗 `try/except` + 日志后 `return`；② 从 `..chat.exec_confirm` 多导入 `widget_parent`（该模块本就提供 `_GuardedButton`/`sanitize_display`，是这条依赖的既有下层）。 |

**没有改** `pet/scheduler/runtime.py`：provider 仍是
`lambda: getattr(app, "win", None)`。理由是"谁是消费者谁负责判据"——需要 QWidget 的是
`QDialog`，归一放在确认面这一层，`app.win` 在 overlay 拓扑下**本来就该**是 QObject 壳；
在 runtime 里把它换成某种"取个 widget 出来"的写法反而要在 provider 里再判断一次拓扑。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_confirm_surface_parent.py`（新建） | +223 | 4 个用例，覆盖任务要求的三条：① `QtScheduleConfirm(parent_provider=lambda: QObject())` 的 `confirm()` 必须建出卡、决策照常回传、**不是** 5s 的 `no_surface`；② `QWidget` 父窗仍挂在它上面（归一不许把正常父窗一起丢掉）；③④ 受控执行 `QtConfirmBroker` 的同族两条（QObject / QWidget）。用真 `QApplication` + 真 queued 通路 + worker 线程等待，点击用 `Esc`（=拒绝/取消），不投递鼠标事件、不需要真人。 |

### 未改动（说明为什么看着相关却没动）

- `pet/scheduler/runtime.py`（见上）、`pet/chat/exec_runtime.py:292`（产品侧
  `QtConfirmBroker(...)` 不传 `parent_provider`，本次只做同族防御）。
- `pet/app.py` 的三处已有先例：它们本来就是对的，本次改成共用 helper 反而扩大 diff。

## 三、实现要点

- **归一的位置 = 唯一的 `QDialog(...)` 构造点**。三个确认面（任务面板、待办面板、网络信息）
  早就在 `pet/app.py` 里各自写过同一行判断；两个**内部**再建窗的确认面（`_present`）漏掉了。
  这次把判定收敛成一个函数，并让两个 `_present` 共用，避免"这扇门拦了、那扇门忘了"再发生一次。
- **为什么不 fail-fast**：建窗失败时本可以立刻把 `pending` 标记成 `no_surface` 让调用线程马上
  返回，但那会改动 `_SHOW_TIMEOUT_S` 的语义（它原本也覆盖"GUI 线程忙"这一种可恢复情形）。
  本次只把失败**记录下来**（日志），行为保持 fail-closed 且时序不变。
- **helper 放 `pet/chat/exec_confirm.py`**：`pet/scheduler/create_confirm.py` 已经 import 了它
  的 `_GuardedButton`/`sanitize_display`（"一个进程里只有一处真实点击判定"的既有安排），
  依赖方向不变、没有新增分层，也没有把 GUI 细节塞进 `pet/scheduler` 的纯逻辑层。

## 四、性能分析

**方法（可复现）**：脚本 `%TEMP%\bench_confirm_parent.py`（offscreen 真 `QApplication`，
Windows 本机）　环境：Windows / CPython **3.13.7** / PySide6（仓库锁定版本）/ `QT_QPA_PLATFORM=offscreen`

| 指标 | 实测 | 归属（热路径 / 新增 / 既有） |
|---|---|---|
| `widget_parent(QObject)` | **0.283 µs/次**（n=1 000 000） | 新增（每张卡一次） |
| `widget_parent(QWidget)` | **0.097 µs/次**（同上） | 新增 |
| `widget_parent(None)` | **0.173 µs/次**（同上） | 新增 |
| `ScheduleConfirmDialog` 构造+销毁，`parent=None` | median **0.63 ms**（n=200） | 既有路径（未改动） |
| `ScheduleConfirmDialog` 构造+销毁，`parent=QWidget` | median **0.55 ms**（n=200） | 既有路径（未改动） |
| `QtScheduleConfirm.confirm()` → 决策，父窗为 QObject | median **5.3 ms**（min 3.2 / max 12.0，n=20） | 修复后新增可行路径 |
| 同上，**修复前** | **5010 ms** 且结论是 `no_surface` | 缺陷路径（已消失） |
| `QtConfirmBroker.ask()` → 取消，父窗为 QObject | median **5.4 ms**（min 4.1 / max 12.3，n=20） | 修复后新增可行路径 |

**结论**：

1. **稳态开销**：每张确认卡多一次 `isinstance` —— 0.283 µs 对 630 µs 的构造+销毁是
   **0.045 %**，在噪声内；正常 `QWidget` 父窗那条路（0.097 µs）同样不可测。构造成本本身
   与修复前同档（两张表里的 0.55/0.63 ms 都是同一段未改动代码的实测）。
2. **新增路径的绝对成本与触发频率**：QObject 父窗这条路线的成本 = 一次 `isinstance`，触发
   频率 = 用户在 overlay 拓扑下每次"建/取消定时任务"**一次**（原来这条路是 5s 空等 + 失败）。
   端到端从 **5010 ms → 5.3 ms**（同一台机器、同一张卡、同一段事件泵）。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**零**。日志只在异常分支触发
   （`logging.getLogger(__name__)` 是进程内单例查找 + 一次 `exception()`），失败分支也因此
   从"只有 stderr 一份 traceback"变成"进应用日志"，未新增文件句柄。
4. **内存与缓存**：**没有**新增持久状态或缓存。归一函数是纯函数，只返回入参或 `None`；
   `_present` 的 `try/except` 不持有引用；对话框数量与生命周期跟修复前完全一致。

## 五、实机运行记录

**本机真实环境**（Windows + CPython 3.13.7 + 真 PySide6 事件循环，offscreen 平台插件），
不是 CI、不是 mock。

### 1) 根因复现（修复前）

```
> python %TEMP%\probe_sched_confirm_parent.py
A: QDialog(parent=QObject()) raised TypeError 'PySide6.QtWidgets.QDialog.__init__' called
   with wrong argument types: PySide6.QtWidgets.QDialog.__init__(QObject)
B QObject parent : decision='no_surface' elapsed=5.01s
```

`A` 证明"QObject 当 parent"在构造期就炸；`B` 证明这一炸在真实 `QtScheduleConfirm` 通路里
表现为 **5.01s 后 `no_surface`**（`_SHOW_TIMEOUT_S` 正好 5.0s）。

### 2) 用户可见路径：`service.create_task()`（=「让它建个定时任务」）

替身 `app.win` 用 `QObject()`（overlay 拓扑下它本来就是 `OverlayShell` 这种 QObject 壳），
跑两遍：修好的代码 / 把 `widget_parent` 换成恒等函数（= 修复前）。

```
> python %TEMP%\probe_confirm_e2e.py
定时任务确认卡建不出来（本次按不可展示处理）        <-- 新增的那条日志（只在坏的那遍出现）
Traceback ... TypeError: 'QDialog.__init__' called with wrong argument types (QObject)
修复前(widget_parent=恒等): 卡出现=False code='no_surface'   用时=5.01s task=False
修复后            : 卡出现=True  code='denied_by_user' 用时=0.01s task=False
```

- `code='no_surface'` 就是用户在界面上看到的那句「上次：没有窗口，跳过了」
  （`pet/scheduler/service.py:1201` 的文案表）；修复后卡片真的弹出来，`Esc` 按下 =
  `denied_by_user`，**零落盘**（`task=False`），确认预算按既有口径退还/计账不变。
- 同一份输出还证明了第 4 项：坏的那遍现在会在应用日志里留一行中文 + 完整 traceback，
  不再只有 offscreen stderr 上的一坨。

### 3) 边界与失败路径

- **本该失败仍然失败**：`tests/test_scheduler_panel.py::test_confirm_returns_no_surface_without_a_dialog_backend`
  与 `tests/test_agent_exec_confirm_ui.py::test_no_qapplication_means_no_surface` 仍然绿——
  没有 QApplication / 没有 bridge 时依旧是 `no_surface`，归一没有把这条闸放宽。
- **QWidget 父窗没被顺手丢掉**：新用例断言 `dialog.parent() is parent`、
  `windowTitle() == "创建定时任务"`，并在同一父窗下走完 Esc 决策。
- 建窗失败分支（`except` + `return`）由上面第 2 段实机输出直接命中过（那一遍就是它）。

### 4) 无法自动验证的能力（如实登记）

- **真可见窗口 / 真 overlay 拓扑下的点击**：本机用 offscreen 平台插件跑（不与用户在跑的
  4.4.0 实例抢窗口）。`OverlayShell` 实例本身没有真起——依据是"`app.win` 在 overlay 拓扑下
  是 QObject 壳"这条**类型事实**（`isinstance(app.win, QWidget)` 为假），探针用 `QObject()`
  复刻的正是这个类型事实，不是同类推断。
- **真人点击「创建」**（`_GuardedButton` 要求真实按下-释放）：本次新用例只用 `Esc`（=拒绝），
  允许按钮的真实点击判定本次未碰、也未验（那段代码零改动）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/ tests/` | `All checks passed!` |
| 字节编译 | `python -m py_compile pet/chat/exec_confirm.py pet/scheduler/create_confirm.py tests/test_confirm_surface_parent.py` | 通过 |
| 新回归（修复后） | `python -m pytest tests/test_confirm_surface_parent.py -q` | **4 passed** |
| 新回归（消融：源码回退到 `ca64cc39`） | `git stash push -- pet/chat/exec_confirm.py pet/scheduler/create_confirm.py && python -m pytest tests/test_confirm_surface_parent.py -q` | **2 failed / 2 passed**——红的两条正是 QObject 父窗那两条（`schedule` + `exec`），绿的两条是 QWidget 父窗护栏（证明它们不是"新代码写什么就断言什么"） |
| 受影响族 | `python -m pytest tests/test_scheduler_{engine,model,panel,runtime,service,timeline,todo,tools}.py tests/test_agent_exec_confirm_ui.py tests/test_confirm_surface_parent.py -q` | **230 passed**（14.9s） |
| 全量 | 未跑 | 按指令只跑聚焦族；本次不动接口/持久化/生命周期/平台分支 |
| 断言有效性（消融） | 见上「新回归（消融）」 | 前两条红；把 `widget_parent` 改成 `return None` 恒等丢弃父窗，则 QWidget 两条护栏变红 |

## 七、已知限制与后续

- `QtConfirmBroker` 的同族缺陷目前**没有产品触发点**（`pet/chat/exec_runtime.py:292` 不传
  `parent_provider`）。本次只是把同一族写法收口成一个函数；哪天有人给它接上
  `lambda: app.win`，不会再踩一次。
- 建窗失败仍然要等满 5s 才返回 `no_surface`（有意保持时序语义，见 §三）。若将来需要"更快失败"，
  另行设计一次（把 `_SHOW_TIMEOUT_S` 拆成"GUI 忙"与"建窗失败"两种原因）。
- 真 overlay 拓扑下的可见窗口行为未验（见 §五-4）。
- BACKLOG 登记（AGENTS §17）：本 worktree 没有 `.scratch/`（权威清单在
  `D:/dsh-pet-src/.scratch/BACKLOG.md`，不在本 worktree 范围），#45 的收口状态**未**由本次
  改动更新，留给主控在本分支合入后同步。

## 八、风险与回滚

- **影响面**：只有两处 `_present` 的父窗入参处理 + 两条失败日志。产品侧唯一的现存行为变化是
  overlay 拓扑下确认卡**能建出来**了（这正是修复目标）。
- **开关 / 配置迁移**：无新配置键、无落盘格式变化、无状态迁移。
- **回滚**：`git revert` 即可，无残留状态（不写任何持久数据；日志来自既有 logging 设施）。
