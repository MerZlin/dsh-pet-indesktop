# PR 报告：系统通知尊重免打扰、删除零调用的授权通知钩子

> **基线**：`41a2a258`（main：补登三份 PR 报告）；改动提交 `6f26ed9d`（父 `2220d276`）
> **合并**：`2b0c8bd1`（`git merge --no-ff feat/agent-notice-quiet`，**零冲突**）
> **分支**：`feat/agent-notice-quiet`　**日期**：2026-10-24
> **范围**：7 个文件（实现 6、测试 1）——`git diff --numstat 41a2a258 2b0c8bd1`
> **关联**：[`PR-REPORT-ISSUE-208-QUIET-MODE-2026-10-07.md`](PR-REPORT-ISSUE-208-QUIET-MODE-2026-10-07.md)
> （免打扰的原始规格与「穿透类 vs 普通类」分档）、
> [`PR-REPORT-AGENT-QUIET-FIXES-2026-10-24.md`](PR-REPORT-AGENT-QUIET-FIXES-2026-10-24.md)
> （同一批「低打扰」的另外五项，其中 T6 是执行确认卡的同一类漏洞）

**一句话摘要**：免打扰开着（或全屏等效免打扰生效）的时候，聊天窗不再往桌面右下角弹「对话完成」这类系统通知——**命中就跳过，不入队、不补发、不延后**；同时删掉一个「整仓零调用」的授权通知钩子，并把三处继续承诺「需要授权时会提醒」的文案改成实际会做的两件事。

## 一、核心特性

这个改动不是新能力，是补一条**既有免打扰的漏口**：`quiet_mode` 早就是全应用唯一的抑制判据，气泡、自言自语、待办语音、执行确认卡都接上了，唯独聊天窗的**系统通知**没接——于是用户开了免打扰、窗口切走，AI 回完话照样在右下角弹一个。

| # | 项 | 改前 | 改后 |
|---|---|---|---|
| 1 | 系统通知遇免打扰 | `_show_system_notice` 只看三个条件：notifier 在、开关开着、窗口不在前台。免打扰期间照弹 | 多一道 `quiet_suppressed(self.config)`；命中即 `return` |
| 2 | 判据取配置的代码 | 只有 `quiet_blocked(host)` 一份，且与 host 结构绑死（读 `host.cfg`） | 抽出 `quiet_suppressed(config)`；`quiet_blocked(host)` 改为委托它，只多一句 `getattr(host, "cfg", None)` |
| 3 | 全屏等效免打扰 | 同 1：全屏时系统通知照弹（`quiet_also_on_fullscreen` 默认开） | 同 1：跟 `quiet_mode` 同一份判据，读配置键而非硬编码 |
| 4 | `notify_authorization_required` | 两处定义（modern + legacy），**整仓零调用点**——一个永远不会响的「需要授权」承诺 | 两处定义删除；`grep` 零命中 |
| 5 | 「系统通知」设置文案 | 三处都写「对话完成 / 生成失败 / **需要授权**时…提醒」——第三类是死钩子的承诺 | 改为「对话完成 / 生成失败时…」，只承诺实际会做的两类 |

**红线 / 不变量**：

1. **判据只有一个出处**。新函数不新造状态、不读系统、不缓存：判据仍然是 `quiet_mode.shared_quiet_state().suppression_active(also_on_fullscreen=…)`，`quiet_suppressed` 只做「配置键 → 判据参数」这一步转发。
2. **`quiet_blocked(host)` 的行为逐字不变**。它只换了一条调用路径（改为委托 `quiet_suppressed`），返回值在四种状态下逐个比对全等（见 §四、§五）。
3. **命中即跳过，不入队不补发**。系统通知是列表外的即时播报，「对话完成」这类消息迟到就没有意义了——不写进 `quiet_mode` 的暂存队列（那是给可迟到提醒用的），也不在免打扰结束后补一轮。
4. **「不补发」是结构性成立，不是靠纪律**。`_show_system_notice` 是这两个聊天窗**唯一的系统通知创建点**（modern / legacy 各一个，各 3 个调用点全部经过它），命中即 `return` 之后没有任何第二条路径能再造出一条通知来。
5. **不删任何还活着的通道**。被删的只有那个零调用钩子；认证失败时的「需要授权」通知仍然存在（它走 `_error`，是生成失败的一个分支，**不是**被删的那个钩子）。

**哪些通知被压掉**（这是本批的实质，不是描述）：

| 事件 | 走哪个调用点 | 免打扰期间 |
|---|---|---|
| 对话完成 | `_show_system_notice("对话完成", …)` | **不弹**（窗口内气泡与状态栏照常） |
| 生成失败 | `_show_system_notice("生成失败", …)` | **不弹** |
| 认证失败 | `_show_system_notice("需要授权", "…检查 API Key")` | **不弹** |

> 第三行是本批**需要主线条确认的一处语义**，见 §七 第 1 条与 BACKLOG：issue #208 的原始分档里「错误类」属于**穿透类**，本次实现是「`_show_system_notice` 整口压」，即错误类也一并压掉。这与交接单 §6「命中了就跳过」的裁决一致，但与 #208 的字面分档存在张力。

## 二、修改文件说明

`git diff --numstat 41a2a258 2b0c8bd1`（实现 6、测试 1；无新增/删除文件）：

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/window_alerts.py` | +23 / −11 | 抽出 `quiet_suppressed(config)`：从原 `quiet_blocked` 里把「读 `quiet_also_on_fullscreen` → 交给 `suppression_active`」这三行搬出来独立成函数，判据本身一个字没改；`quiet_blocked(host)` 缩成 `return quiet_suppressed(getattr(host, "cfg", None))`。**为什么要抽**：聊天窗手里只有 `config`，没有 `host`（它是 `QDialog` 不是桌宠控件），而 `quiet_blocked` 的签名要 host；与其在聊天窗里再抄一份取值逻辑（＝第二份判据），不如把取值这一步独立出来 |
| `pet/chat/widgets.py` | +10 / −6 | ① `_show_system_notice` 的早退条件加第四条 `or quiet_suppressed(self.config)`，并在 docstring 里写明「不入队、不延后补发」与判据出处；② 删除 `notify_authorization_required`（6 行，含 docstring） |
| `pet/chat/legacy_widgets.py` | +9 / −6 | 同上，legacy 窗（经典 UI 保留的第二套完整实现）。两套必须同时改——只改一边就是「经典 UI 下免打扰仍然弹」 |
| `pet/chat/ai_settings_page.py` | +1 / −1 | 设置页「系统通知」说明：`对话完成 / 生成失败 / 需要授权时，即使切走窗口也会在桌面右下角提醒。` → 去掉 `/ 需要授权` |
| `pet/chat/settings_dialog.py` | +1 / −1 | legacy 设置对话框的同一条复选框文案，同上去掉 `/ 需要授权` |
| `pet/config.py` | +1 / −1 | `system_notifications_enabled` 的默认值注释：`对话完成/失败/需要授权时弹桌面系统通知` → `对话完成/失败时弹桌面系统通知` |
| `tests/test_chat_subsystem.py` | +107 / −0 | 4 条参数化用例（modern / legacy 各跑一遍 = 7 个用例实例） |

### 三处文案的前后对照

| 位置 | 改前 | 改后 |
|---|---|---|
| `pet/chat/ai_settings_page.py:364`（modern 设置页 SettingRow 说明） | 对话完成 / 生成失败 / **需要授权**时，即使切走窗口也会在桌面右下角提醒。 | 对话完成 / 生成失败时，即使切走窗口也会在桌面右下角提醒。 |
| `pet/chat/settings_dialog.py:133`（legacy 设置对话框复选框） | 对话完成 / 生成失败 / **需要授权**时，在桌面右下角弹系统通知 | 对话完成 / 生成失败时，在桌面右下角弹系统通知 |
| `pet/config.py:1321`（`system_notifications_enabled` 默认值行内注释） | 对话完成/失败/**需要授权**时弹桌面系统通知 | 对话完成/失败时弹桌面系统通知 |

**为什么改文案而不补实现**：那一格「需要授权」的承诺对应的是 `notify_authorization_required`，而它**整仓零调用**（证据见 §三）。承诺的是「有事要你授权时会提醒」，实际从未提醒过一次。此时正确方向是**把承诺收回到实际做的事**，而不是为了圆一句话去新造一条打扰通道——后者是给免打扰开反向口子。

### 未改动（有意）

- `pet/quiet_mode.py`：抑制判据的唯一出处。本批只调用、不修改；`pending_count()` 在用例里被断言为 0，证明系统通知**没有**进暂存队列。
- `pet/chat/exec_runtime.py`：里面的 `_quiet_suppressed(config)` 是**旧批留下的第二份实现**（同判据、不同函数），本批没动它。见 §七 第 3 条。
- 认证失败的「需要授权」通知本体（`_error` 里的 `_looks_like_authorization_error` 分支）：这是活的、有人用的通道，删的是同名的死钩子而不是它。既有用例 `test_system_notification_...` 仍在走这条路径。

## 三、实现要点

### 3.1 判定路径（一次通知的完整链路）

```
ChatWindow._show_system_notice(title, message, on_click=)
  ├─ self._system_notifier is None ?                     → return（没有通知器）
  ├─ config.get("system_notifications_enabled") 为假 ?   → return（用户关了开关）
  ├─ self.isActiveWindow() ?                             → return（窗口在前台，不必弹）
  └─ window_alerts.quiet_suppressed(self.config)
        ├─ also_on_fullscreen = config.get("quiet_also_on_fullscreen", 默认 True)
        └─ quiet_mode.shared_quiet_state()
             .suppression_active(also_on_fullscreen=also_on_fullscreen)
               ├─ manual_active()            → 手动免打扰计时未到点 ⇒ True
               └─ also_on_fullscreen and _fullscreen → 全屏等效 ⇒ True
                                                          → return（不弹、不入队）
  → self._system_notifier(title, message, on_click=…)
```

四道门是**短路 or**，顺序有意：前三条都是零成本属性/字典读，判据放最后，只在「本来真要弹」的时候才算。

### 3.2 为什么新增一层函数而不是在聊天窗里直接读 `quiet_mode`

聊天窗能拿到 `config`，拿不到 `quiet_blocked` 需要的 `host`。三条路：

1. 在聊天窗里写一份「读 `quiet_also_on_fullscreen` → 调 `suppression_active`」——**否决**，那是第二份判据取值逻辑，正是本项目最高频的失败模式（同一个产品能力两处读不同作用域）。
2. 让 `quiet_blocked` 接受「host 或 config」两种形状——**否决**，运行时分辨类型是隐式的，读错也不报错。
3. 把取值这一步剥成 `quiet_suppressed(config)`，`quiet_blocked(host)` 委托它——**采纳**。取值逻辑仍然只有一份，两个调用方各拿自己已有的东西。

代价是 `quiet_blocked` 多一层函数调用帧（实测 +0.024 µs/call，见 §四）。

### 3.3 为什么「不补发」是结构性的

`quiet_mode` 有一套暂存队列（`remember()` / `take_report()` / `ack_report()`），那是给**可迟到的**提醒用的：待办到点、被抑制的普通气泡，免打扰结束后补一轮是有意义的。

系统通知不走这条路，理由是「对话完成」的时间性：一条「AI 已回复完成」在 30 分钟后补发，用户看到的是一个已经过时的、指不到任何东西的提示。所以命中即 `return`，**完全不碰**队列。

这条能成立不是靠「我们没有写补发代码」，而是靠：`_show_system_notice` 是两个聊天窗**唯一的**系统通知创建点。三个调用点（对话完成 / 认证失败 / 生成失败）全部经过它，`self._system_notifier` 只在 `__init__` 里注入、只在它里面被调用。只要它 `return`，本轮就没有任何通知对象被创建——不存在「别处又发了一条」。用例里 `state.pending_count() == 0` 就是钉这一条。

### 3.4 死钩子的证据链

**改动前**（`git grep -n notify_authorization_required 2220d276`，全仓、全部历史内容）：

```
2220d276:pet/chat/legacy_widgets.py:1367:    def notify_authorization_required(self, message: str = "有一条需要授权或确认的请求，点击查看。") -> None:
2220d276:pet/chat/widgets.py:2800:    def notify_authorization_required(self, message: str = "有一条需要授权或确认的请求，点击查看。") -> None:
```

**只有两行，且两行都是 `def`**——零调用点、零赋值、零信号连接、零测试引用。

**改动后**（`grep -rn notify_authorization_required .`，排除 `.git/`）：**0 命中**。

新用例 `test_system_notify_copy_does_not_promise_authorization_notice` 有意**不写这个标识符**——写进测试就等于让上面那条 grep 守卫重新出现命中、失去「零命中」的效力。用例只钉用户可见的那一半：两套设置页文案都不含「授权」，且仍如实说明会通知的两类事件。

### 3.5 两套聊天窗必须同时改

`pet/chat/` 保留了 modern（`widgets.py`）与 legacy（`legacy_widgets.py`）两套完整聊天窗实现（`chat_ui_style` 键切换）。这次改动在两边**逐字对应**：同一个早退条件、同一个判据函数、同样删掉死钩子。四条新用例全部 `@pytest.mark.parametrize("legacy", [False, True])`，漏改一边就会红。

## 四、性能分析

**方法（可复现）**：

```bash
cd /d/dsh-pet-wt-main
QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/probe_notice_quiet/probe_quiet_suppressed.py
QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/probe_notice_quiet/probe_quiet_blocked_delegate.py
```

环境：Windows 11 / CPython 3.13.7 / 本机（同一台机器、同一进程内）/ 2026-10-24。
样本量：n = 200 000 次 × 5 轮，取 `min` 与 5 轮中位数。探针是本地脚手架（`.scratch/` 按
`.gitignore:71` 不入库），核心逻辑见本节末，两行即可重建。

真 `Config(tmp_path)` 对象、真 `quiet_mode` 共享状态、真 `quiet_suppressed` — 没有 mock。

### 实测输出（未删行）

```
$ QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/probe_notice_quiet/probe_quiet_suppressed.py
config.quiet_also_on_fullscreen = True
DEFAULT_QUIET_ALSO_ON_FULLSCREEN = True
suppression_active (plain)      = False
非免打扰                     returns=False min=0.339 us/call  median_of_5=0.340 us/call  n=200000x5
suppression_active (quiet)      = True
免打扰中                     returns=True  min=0.384 us/call  median_of_5=0.386 us/call  n=200000x5
suppression_active (fullscr)    = True
全屏等效免打扰                  returns=True  min=0.333 us/call  median_of_5=0.339 us/call  n=200000x5

delta (免打扰 - 非免打扰)        = +0.045 us/call
```

```
$ QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/probe_notice_quiet/probe_quiet_blocked_delegate.py
== 返回值等价性（旧 vs 新） ==
非免打扰         old=False new=False equal=True
免打扰中         old=True  new=True  equal=True
全屏等效         old=True  new=True  equal=True
全屏但开关关       old=False new=False equal=True

== 成本（非免打扰） ==
旧 quiet_blocked              returns=False min=0.376 us/call  median_of_5=0.377 us/call  n=200000x5
新 quiet_blocked（委托）          returns=False min=0.400 us/call  median_of_5=0.401 us/call  n=200000x5
delta = +0.024 us/call
```

| 指标 | 实测（min / 中位） | 归属 |
|---|---|---|
| `quiet_suppressed(config)`，非免打扰 | **0.339 / 0.340 µs** | **新增**（每次「本来要弹」的通知调用一次） |
| `quiet_suppressed(config)`，手动免打扰中 | **0.384 / 0.386 µs** | **新增** |
| `quiet_suppressed(config)`，全屏等效免打扰 | **0.333 / 0.339 µs** | **新增** |
| 免打扰态 vs 非免打扰态差值 | +0.045 µs | 新增（命中分支更早 return，但仍走完取值） |
| `quiet_blocked(host)` 旧实现 | 0.376 / 0.377 µs | 既有（各桌宠气泡/提醒路径） |
| `quiet_blocked(host)` 新实现（委托） | **0.400 / 0.401 µs** | 既有路径，本批改实现 |
| `quiet_blocked` 委托化增量 | **+0.024 µs（+6.4 %）** | 本批 |

**与分支自测值的差异（如实说明）**：分支自测（`6f26ed9d`）报的是 0.345 µs / 0.413 µs。
我在合并后的 HEAD（`2b0c8bd1`）上重跑，拿到的是 **0.339 µs / 0.384 µs**。两者同量级、
同结论（sub-µs），差异在 `timeit` 轮间抖动与本机当时负载范围内；**本报告采用我这次重跑的
数字**，不搬分支自测值。

**结论（逐条回答规范要求的四问）**：

1. **稳态开销有没有变化**：没有。免打扰**没开**时（绝大多数时间）判据返回 `False`，代价是新增的一次函数调用 = **0.339 µs**。而这个函数**只在「本来真要弹一条系统通知」时才被调用**——一轮对话最多 1 次，也就是每条完成的对话多花 **0.000339 ms**。不在「对话完成/失败」路径上的其他任何代码路径**一次都不调用**它（`grep quiet_suppressed(` 的调用点只有 3 处，见 §3.1）。
2. **新增路径的绝对成本与触发频率**：0.339–0.384 µs/次；触发频率 = 用户切走窗口且 AI 回完一轮话 1 次（`_show_system_notice` 每轮每个结局最多 1 次，3 个调用点互斥）。极端情况（每 2 秒一轮对话、连续 1 小时）累计 1800 × 0.000339 ms ≈ **0.6 ms/小时**。
3. **有没有引入新的系统调用 / 网络 / 磁盘 / 线程**：**零**。`quiet_suppressed` 只做两件事——一次 `dict.get`（读已加载在内存的 config）+ 一次 `quiet_mode` 共享状态读。`suppression_active` 的实现在 `pet/quiet_mode.py:173`：`manual_active()` 只是比较一个单调钟与一个 deadline（`self._clock() >= self._until`），`_fullscreen` 是一个布尔字段。全部在进程内存里，**无锁、无 I/O、无新线程、无定时器**。
4. **内存与缓存有没有增长**：**零**。不新增任何模块级变量、缓存、闭包捕获；`quiet_suppressed` 是纯函数式转发，无状态。`quiet_mode` 的暂存队列**不长**——命中即 `return` 根本不调 `remember()`，用例断言 `pending_count() == 0` 就是钉这一条。

**`quiet_blocked` 委托化的 +0.024 µs 要不要担心**：不用。它的调用方是气泡/提醒的展示判定（用户动作级、每屏每次提醒一两次），不是每帧路径；+6.4 % 作用在 sub-µs 基数上等于 +24 ns。换来的收益是「判据取值逻辑只有一份」。

**重建探针的核心（不需要仓库里那两个文件）**：

```python
import timeit, tempfile
from pathlib import Path
from pet.config import Config
from pet import quiet_mode
from pet.window_alerts import quiet_suppressed

cfg, state = Config(Path(tempfile.mkdtemp())), quiet_mode.shared_quiet_state()
state.end_now()
print(min(timeit.repeat("quiet_suppressed(cfg)", globals=globals(), number=200_000, repeat=5)) / 200_000 * 1e6)
state.start(30)
print(min(timeit.repeat("quiet_suppressed(cfg)", globals=globals(), number=200_000, repeat=5)) / 200_000 * 1e6)
```

## 五、实机运行记录

**本机真实环境**（Windows 11 / CPython 3.13.7），全部在合并后的 HEAD `2b0c8bd1` 上跑。

**1）合并本身：零冲突**

```
$ cd /d/dsh-pet-wt-main && git merge --no-ff feat/agent-notice-quiet
Auto-merging pet/chat/ai_settings_page.py
Auto-merging pet/chat/widgets.py
Merge made by the 'ort' strategy.
 7 files changed, 152 insertions(+), 26 deletions(-)
```

两个文件重叠（`pet/chat/widgets.py`、`pet/chat/ai_settings_page.py`），但改动区相隔很远
（`widgets.py`：main 侧在 `_thinking_summary` / `_send` ≈ 770/2720 行，本分支在
`_show_system_notice` ≈ 2790 行；`ai_settings_page.py`：main 侧 ≈ 461 行，本分支 ≈ 364 行），
git 自动合并成功，**两边内容都在**：

```
$ grep -n "agent_progress" pet/chat/widgets.py          # main 侧的改动仍在
46:from . import agent_progress
776:        buckets = [agent_progress.line_bucket(line) for line in self._activity_lines]
2724:        # v4 播报：角色固定在社区共识的大肥鱼…

$ grep -n "quiet_suppressed" pet/chat/widgets.py pet/chat/legacy_widgets.py pet/window_alerts.py
pet/chat/widgets.py:62:from ..window_alerts import quiet_suppressed
pet/chat/widgets.py:2801:                or quiet_suppressed(self.config)):
pet/chat/legacy_widgets.py:48:from ..window_alerts import quiet_suppressed
pet/chat/legacy_widgets.py:1358:                or quiet_suppressed(self.config)):
pet/window_alerts.py:217:def quiet_suppressed(config) -> bool:
pet/window_alerts.py:249:    return quiet_suppressed(getattr(host, "cfg", None))

$ grep -n "对话完成 / 生成失败时\|整理文件" pet/chat/ai_settings_page.py
364:                "对话完成 / 生成失败时，即使切走窗口也会在桌面右下角提醒。",
465:                "也能「整理文件」——把工作区里或上面可读目录里的**一个文件**挪进工作区"
```

**2）四道本地门（真跑，非 CI）**

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_chat_subsystem.py tests/test_settings_copy_lint.py \
    tests/test_architecture.py tests/test_pr_report_discipline.py
435 passed, 1 skipped in 28.27s

$ ruff check pet/ tests/
All checks passed!

$ git diff --check
（无输出 = 干净）

$ grep -rn notify_authorization_required --include=*.py . | wc -l
0
```

上面是**加本报告之前**那一轮（435 = 报告自身那 2 条纪律断言还没产生）。写完报告 + 登记 INDEX
之后，在 `77ec6e8c`（报告 + INDEX 落地那次提交）上重跑同一组：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_chat_subsystem.py tests/test_settings_copy_lint.py \
    tests/test_architecture.py tests/test_pr_report_discipline.py
437 passed, 1 skipped in 27.02s

$ ruff check pet/ tests/
All checks passed!
```

两轮都是 `1 skipped`——跳过项是 `tests/test_chat_subsystem.py` 里既有的、与本次改动无关的那条。

**3）判据等价性（自动化，非人工点击）**：`quiet_blocked` 旧实现（从 `2220d276` 逐行重建）与
新委托实现，在**四种**状态下返回值全等——非免打扰 `False/False`、手动免打扰 `True/True`、
全屏等效 `True/True`、全屏但用户关了 `quiet_also_on_fullscreen` `False/False`。这是「行为逐字
不变」这句断言的机器证据，不是靠读代码判断。

**4）用户可见行为的确认（离屏 Qt，**不是**人工点击）**：上面 437 条里，与本次改动一一对应的
断言是：

| 用例 | 钉住的语义 |
|---|---|
| `test_system_notice_skipped_during_quiet_and_not_queued[modern]` / `[legacy]` | 免打扰期间零通知，且 `pending_count() == 0`（不补发的结构性证据） |
| `test_system_notice_sent_when_not_quiet[modern]` / `[legacy]` | 非免打扰时照常弹（同一个出口没被误压成常闭） |
| `test_system_notice_follows_fullscreen_equivalent_quiet[modern]` / `[legacy]` | 全屏等效双向：默认开⇒压；用户关掉 `quiet_also_on_fullscreen` 后⇒不压（证明读的是配置键，不是硬编码） |
| `test_system_notify_copy_does_not_promise_authorization_notice` | 两套设置页文案都不含「授权」，且仍如实写「对话完成」「生成失败」 |

这些用例用的是**真 `QApplication`**（`QT_QPA_PLATFORM=offscreen`）+ **真 `ChatWindow`**
（真 `Config(tmp_path)`、真构造、真 `close()`），只有 `_system_notifier` 被换成一个把
`(title, message)` 收进列表的 lambda——即「通知有没有发出去」被观测，「通知长什么样」不在
本批范围。

**5）没做到的（如实登记，不用沉默代替结论）**：

- **真机免打扰手感未验**。没有任何人在真开的免打扰桌面上看过「右下角确实没弹」。离屏用例
  只断言「notifier 没被调用」，这是机制级证据，不等于「用户视角看起来对」。
- **真机全屏等效未验**。`note_fullscreen(True)` 在用例里是直接调状态机；真实的「别的应用
  进全屏」这条探测链（`FullscreenCursorWatcher` / overlay 自己的探测）**本轮没有跑过**。
- **macOS / Linux 未跑**。本批只在 Windows 上验证。改动本身不碰平台分支（判据是纯 Python
  状态读），但「未跑」就是未跑，不推论。
- **通知点击后的跳回未验**。`on_click or self._focus_chat` 这条路径本轮没被真实点击过；
  `test_...` 里 `on_click` 被显式传入或使用默认，但没有真的弹一个系统通知再点它。
- **没有截图**。本报告不含 GUI 截图。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `ruff check pet/ tests/` | **All checks passed!** |
| 空白/冲突残留 | `git diff --check` | 干净（无输出） |
| 死钩子守卫 | `grep -rn notify_authorization_required --include=*.py .` | **0 命中** |
| 聚焦（四族，**加本报告前**） | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_chat_subsystem.py tests/test_settings_copy_lint.py tests/test_architecture.py tests/test_pr_report_discipline.py` | **435 passed, 1 skipped**（28.27 s） |
| 聚焦（四族，**报告与 INDEX 落地后的 `77ec6e8c`**） | 同上 | **437 passed, 1 skipped**（27.02 s）。+2 = 本报告新增的两条参数化纪律断言 |
| 交付证据纪律门（加本报告前） | 单跑 `tests/test_pr_report_discipline.py` | **253 passed** |
| 交付证据纪律门（加本报告后 = `77ec6e8c`） | 同上 | **255 passed**（2.93 s）；+2 同上 |
| 判据等价性 | `python .scratch/probe_notice_quiet/probe_quiet_blocked_delegate.py` | 四态返回值全等（见 §五.3） |
| 全量套件 | — | **本轮按主线要求未跑**（主线独占机器单独跑）。改动面 = 两个聊天窗 + 一个判据转发函数 + 三处文案，不碰生命周期/线程/持久化 schema，按 `AGENTS.md` 「Focused plus related tests are sufficient…」适用于聚焦 + 相关族；跳过全量的理由在此登记 |

`1 skipped` 是 `tests/test_chat_subsystem.py` 里既有的跳过项（与本次改动无关，未新增跳过）。

## 七、已知限制与后续（三条已登记进 BACKLOG）

1. **免打扰期间「生成失败 / 认证失败」的桌面系统通知也不再弹**（窗口内气泡与状态栏照常）。
   当前实现是 `_show_system_notice` **整口压**，与交接单 §6「命中了就跳过」的裁决一致；
   但 issue #208 的原始分档把「错误类」列为**穿透类**。若要按 #208 的字面语义区分，需要
   给函数加 `pierce_quiet` 参数并改 `_error` 那两个调用点（认证失败分支 + 生成失败分支）。
   触发条件：用户实机反馈「勿扰时错过了失败提醒」。**这是本轮最值得主线看一眼的语义缺口。**
2. **判据有两份实现**。`pet/chat/exec_runtime.py:304` 另有一份私有 `_quiet_suppressed(config)`
   （旧批 `9256c787` 留下的，逻辑同构但独立，带 `try/except` fail-open）。本批新增的
   `window_alerts.quiet_suppressed` 是第二份。两者目前行为一致（都转发同一个
   `suppression_active`），但「唯一判据」的主张现在是「唯一**底层**判据 + 两份取值转发」。
   合并成一份需要先决定 `exec_runtime` 那份的 fail-open 语义（读不到状态按可展示）要不要
   统一到公共函数上——那是个语义决定，不是重构，故本轮不做。
3. **通知标题「需要授权」仍然存在**（认证失败时）。设置页文案已不再承诺「需要授权时提醒」，
   但这个通知的**标题**字面仍是「需要授权」，正文才说「模型服务返回认证失败」。文案层面
   有轻微不一致；它属于生成失败的一个分支，语义上站得住，故本轮只登记不改。
4. **未验清单**见 §五.5（真机免打扰手感、真机全屏探测链、macOS/Linux、点击跳回、截图）。

## 八、风险与回滚

- **影响面**：`pet/window_alerts.py`（一个判据转发函数 + 一个委托改造）、
  `pet/chat/widgets.py` + `pet/chat/legacy_widgets.py`（各一个早退条件 + 删一个死方法）、
  三处纯文案。**不新增配置键、不迁移数据、不改通知内容、不改点击行为、不改免打扰计时语义。**
- **风险**：
  - 主要风险是**压过头**——把「本该穿透的」也压掉，即 §七 第 1 条的错误类通知。缓解：
    窗口内气泡与状态栏**不受影响**（本批只动系统通知出口），用户仍能在聊天窗内看到失败；
    且 `quiet_mode` 是用户亲手开的。
  - 次要风险是 `quiet_blocked` 委托化引入行为差异。缓解：旧实现逐行重建、四态返回值全等
    （§五.3），且 `_bench` 之外的等价性断言是 `assert` 硬失败。
  - 文案风险：用户在免打扰下习惯「有授权请求会弹通知」——那个承诺**本来就是假的**（死钩子
    零调用），收回文案不会让任何现有用户失去已存在的行为。
- **回滚**：
  - 整支回退：`git revert -m 1 2b0c8bd1`。
  - 只回退免打扰闸、保留死钩子删除：手工去掉两处 `or quiet_suppressed(self.config)` 与两个
    import 即可（`quiet_suppressed` 与委托化的 `quiet_blocked` 可原样留着，它与免打扰闸无关）。
  - **无落盘残留**：不新增配置文件、不改 `state` 结构、不写新审计事件、不动 `quiet_mode`
    的队列格式。回退后旧版本读得懂现有数据，新版本留下的数据旧版本也读得懂。

## 九、数字出处（本报告每个数字的来源）

| 数字 | 值 | 来源 |
|---|---|---|
| 合并提交 | `2b0c8bd1` | **实测**：`git rev-parse HEAD`（父 `41a2a258` + `6f26ed9d`） |
| 合并冲突 | 0 | **实测**：`git merge` 输出「Merge made by the 'ort' strategy」 |
| 改动规模 | 7 文件 +152 / −26 | **实测**：`git diff --numstat 41a2a258 2b0c8bd1` |
| `quiet_suppressed` 非免打扰 | 0.339 / 0.340 µs | **实测**：`.scratch/probe_notice_quiet/probe_quiet_suppressed.py`，n=200 000×5，min/中位 |
| `quiet_suppressed` 免打扰中 | 0.384 / 0.386 µs | **实测**：同上 |
| `quiet_suppressed` 全屏等效 | 0.333 / 0.339 µs | **实测**：同上 |
| `quiet_blocked` 旧 / 新（委托） | 0.376 / 0.400 µs（+0.024 µs） | **实测**：`.scratch/probe_notice_quiet/probe_quiet_blocked_delegate.py`，n=200 000×5 |
| 分支自测值 0.345 / 0.413 µs | — | **分支自报**，本报告未采用（采用我重跑值，差异见 §四） |
| 435 passed / 1 skipped | — | **实测**：四族聚焦，`2b0c8bd1` |
| 253 → 255 passed | — | **实测**：`tests/test_pr_report_discipline.py` 加本报告前 / 后 |
| 死钩子改动前 2 定义 0 调用 | — | **实测**：`git grep -n notify_authorization_required 2220d276`（仅两行 `def`） |
| 死钩子改动后 | 0 命中 | **实测**：`grep -rn` 全仓（排除 `.git/`） |
| 真机免打扰/全屏手感、macOS/Linux、点击跳回、截图 | — | **未验**（见 §五.5） |
| 全量套件 | — | **本轮未跑**（主线要求，机器独占） |
