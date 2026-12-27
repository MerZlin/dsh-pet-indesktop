# PR 报告：桌面端「已在运行」的窗口判定与可操作反馈（issue #359）

> **基线**：`e4eb29c1`（`main`，含 4.5.0 撤回人设化思维链）；本改动的实现提交是
> `edb214e8`，合入主线用本地 merge 提交 `5747a947`（`merge: 合入主线 e4eb29c1`）。
> 本改动的分支基线是 `3d6f614e`。
> **分支**：`fix/45-issue359`　**日期**：2026-10-24
> **范围**：5 个文件（实现 1、测试 2、文档/文案 2）
> **关联**：[issue #359](https://github.com/MerZlin/dsh-pet-indesktop/issues/359)
> （`MerZlin/dsh-pet-indesktop`，2026-10-24，作者 Sa1ted-Fi5h）；行为前置报告
> [`PR-REPORT-HARNESS-DUAL-TARGET-2026-10-06.md`](PR-REPORT-HARNESS-DUAL-TARGET-2026-10-06.md)、
> [`PR-REPORT-HARNESS-OWNERSHIP-2026-09-29.md`](PR-REPORT-HARNESS-OWNERSHIP-2026-09-29.md)

## 一、核心特性

issue #359 报的是两种「点了没反应」的处境，根因是同一个：`launch_harness` 的桌面端
`already` 分支只按**镜像名**判活（`DeepSeek Harness.exe` 有进程就算「已在运行」），
于是

- **场景 A**（窗口开着）：不前置窗口、日志一行不写，只冒一句 6 秒气泡
  「DeepSeek Harness 桌面端已在运行。」——用户看到的是「点了没反应」；
- **场景 B**（主窗口已关、进程未退）：同样命中 `already`，既不拉起也不提示，
  用户只能自己去手动开桌面端。

改动后，`already` 必须先回答「到底有没有界面」：

| # | 能力 | 说明 |
|---|---|---|
| 1 | 有窗口就唤起 | 枚举桌面端进程的可见顶层窗口，`ShowWindow(SW_RESTORE/SW_SHOW)` + `SetForegroundWindow` 前置；成功才报「已唤起」 |
| 2 | 没窗口就明说 | 有进程但没有任何可见窗口 → 上报 `desktop-no-window`，**不重复 spawn**，GUI 弹模态框给出三步恢复路径 |
| 3 | 抢不到前台也明说 | `SetForegroundWindow` 被系统前台锁拒绝 → `desktop-window-unraised`，提示用 Alt+Tab 自己切，不谎报成功 |
| 4 | 该分支不再静默 | 三个结局各写一行日志（pid / 窗口标题 / 桌面端路径），GUI 里 `pet-<pid>.log` 是 INFO 级，用户与开发者都能自查 |

**红线 / 不变量**：

- **不重复 spawn**：Electron 单实例会把第二次启动请求转给已在跑（甚至正在驻留）的
  进程，界面照样不出现，只会让用户误以为这次总算拉起了。
- **不杀任何既有进程**：新代码只做只读枚举 + 窗口前置；「结束驻留进程」只出现在
  给用户的文案里，由用户自己在任务管理器执行。
- **不新增配置项**：没有任何需要用户填写的开关/路径。
- **非 Windows 行为不变**：显式 `desktop` 仍报 `unsupported`；窗口代码在
  `DESKTOP_SUPPORTED == False` 时返回空/False。
- **`started` / `not-found` / `unsupported` / `error` 分支行为不变**（`started` 仍是
  6 秒「正在启动……」气泡）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/harness_launcher.py` | +219 / −8 | 见下面逐段说明 |

`pet/harness_launcher.py` 逐段：

1. **新增常量与数据类**（`:214-236`）：`DESKTOP_ALREADY_WINDOW` /
   `DESKTOP_ALREADY_UNRAISED` / `DESKTOP_ALREADY_NO_WINDOW` 三个 info 取值 +
   `DESKTOP_ALREADY_INFOS` 集合 + `DesktopWindow(hwnd, pid, title)`。原来 `already`
   的 info 是含糊的 `"desktop"`，无法区分「界面在」和「只有进程」——这正是 issue
   的判定缺口。
2. **`_user32()`**（`:239-271`）：集中声明用到的 Win32 签名。默认 `restype=c_int`
   在 64 位下会截断 HWND（同 `pet/music/foobar.py:107` 的先例），必须显式声明。
3. **`_visible_desktop_windows(pids=None)`**（`:274-330`）：`EnumWindows` 过一遍，
   只收「属于桌面端 pid + `IsWindowVisible` + `GW_OWNER == 0`（不是从属窗口/模态框）
   + 标题非空 + 窗口面积 > 0」的顶层窗口。判据刻意收紧：Electron 会有一堆隐藏的
   辅助窗口，放宽任何一条都会把「没有界面」误判成「有界面」。
4. **`_focus_desktop_window(window)`**（`:333-350`）：最小化则 `SW_RESTORE`，否则
   `SW_SHOW`，然后 `SetForegroundWindow`，**返回真实结果**（Windows 前台锁会让它静默
   失败，「已唤起」是对用户的承诺，不能靠猜）。
5. **`wake_desktop_window()`**（`:353-375`）：`already` 分支的唯一收尾。三种结局 +
   三行日志。无窗口那条日志会带上 `desktop_install_path()`，让用户知道该手动启动
   哪个程序（issue 的建议 4）。
6. **`launch_harness`**（`:766-767` 一行 + 文档字符串）：`return "already", "desktop"`
   → `return "already", wake_desktop_window()`；docstring 补 `already` 的三态语义与
   「为什么不重复拉起」的理由。
7. **GUI**（`:1354-1400`、`:1439-1449`）：新增 `_DESKTOP_ALREADY_NOTICES`（两种处境的
   「状态说明 + 恢复步骤」文案）与 `_notify_desktop_already(parent, info)`（模态框，
   不会一闪而过）；`_show` 里 `already` 分支按 info 分流——`desktop-window` 用 8 秒
   气泡说明「已切到前台、没有重复启动」，其余弹模态框。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_harness_launcher.py` | +80 / −2 | ① 既有 `test_desktop_already_running_short_circuits` 按新契约更新（`("already","desktop")` → `("already", DESKTOP_ALREADY_NO_WINDOW)`）；② `test_desktop_already_raises_existing_window`（场景 A：唤起 + 日志含 pid 与「唤起」）；③ `test_desktop_residual_process_without_window_is_reported`（场景 B：专用 info + 日志含 pid 与安装路径 + 绝不 spawn/不尝试唤起）；④ `test_desktop_already_window_foreground_refused_is_reported`（抢前台失败 → WARNING 级日志，不谎报） |
| `tests/test_harness_lifecycle.py` | +77 / −0 | ⑤ `test_gui_desktop_already_without_window_is_actionable`（残留分支必须弹模态框、文案含恢复步骤与任务管理器兜底、**不能只冒泡**）；⑥ `test_gui_desktop_window_raised_says_so_without_dialog`（唤起成功给 ≥6 秒气泡说明「切到前台/没有重复启动」，不弹模态框） |

打桩口径遵守 AGENTS「mock 仅限 OS/进程/窗口边界」：测试里被替身的只有
`desktop_process_running` / `desktop_processes`（进程边界）、`_visible_desktop_windows`
（窗口枚举边界）、`_focus_desktop_window`（窗口前置边界）、`_spawn_desktop`（进程派生
边界）与 `QMessageBox.exec`（模态阻塞边界）；`wake_desktop_window`、`launch_harness`、
`launch_harness_gui._show` 这些产品逻辑一律真跑。

### 文档 / 文案

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `README.md` | +1 / −1 | 「启动桌面端界面」条目补上新的用户可见行为：已在运行时切前台、不重复开；找不到窗口时给恢复步骤而非一声不响；桌宠不会替你结束进程 |
| `docs/PR-REPORT-HARNESS-ALREADY-WINDOW-2026-10-24.md` | 新增 | 本文档 |
| `docs/INDEX.md` | +1 | 「PR 报告存档」登记本文档 |

### 未改动（故意）

- **历史 PR 报告**（`PR-REPORT-HARNESS-DUAL-TARGET-2026-10-06.md` 等）里的旧口径
  （`显式 target=desktop（已在跑） | already`）保持原样：它们是当时快照，按模板约定
  「不要重写覆盖」。
- **`pet/harness_launcher.py` 模块头 docstring** 描述的「探测端口——已在运行则直接打
  开浏览器」是 **dsh web** 路径，与新逻辑无冲突，未动。
- **`started` 分支的 6 秒提示**（issue 建议 3）与「可点击通知」（建议 2）未做：前者
  不属于 `already/残留` 范围，后者需要通知基础设施，超出本 issue 的判定与反馈修复。
- 未把「结束驻留进程」做成桌宠动作（会违反 `PR-REPORT-HARNESS-OWNERSHIP-2026-09-29`
  的「桌面端只登记不杀」不变量）。

## 三、实现要点

- **判定顺序**：`desktop_process_running()`（保持原语义的既有门，agent_link 在线旁路
  也读它）→ `wake_desktop_window()` 内部再取 `desktop_processes()` 拿 pid 列表 →
  `_visible_desktop_windows(pids)` → 有窗口则 `_focus_desktop_window(第一个)`。
  窗口列表取第一个：Electron 主窗是唯一 `GW_OWNER == 0` 且有标题的顶层窗口。
- **为什么「没有窗口」不 spawn**：Electron 单实例机制下第二次启动会把参数转交给
  现存的实例，而那个实例此刻没有窗口（正在启动 / 正在退出 / 驻留无界面），所以
  spawn 的**预期结果仍是没界面**，还会让用户以为已在冷启动。宁可如实上报 + 给恢复路径。
  这与「未运行时一键拉起」不冲突：进程真没了，`desktop_process_running()` 为假，
  照旧走 spawn。
- **日志级别**：唤起成功用 INFO（正常结局），抢前台失败用 WARNING（需要用户动手），
  无窗口用 INFO 但带全 pid 列表与安装路径（用户自查 + issue 排障）。
  `pet/app.py._setup_logging` 把根 logger 配到 `pet-<pid>.log` 的 INFO，所以这两条
  INFO 会真的落盘——这是 issue 抱怨的「日志空白」的正面修复。
- **GUI 线程模型不变**：`wake_desktop_window` 仍在 worker 线程里跑（进程枚举 + 窗口
  枚举都是几十毫秒级），模态框经既有的 `QTimer.singleShot(0, bridge, _show)` 回到
  GUI 线程才弹。

## 四、性能分析

**方法（可复现）**：环境 Windows 11（10.0.26300）、Python 3.13.7、DSH 0.2.1-rc2
已安装但未运行；命令在 `D:/dsh-pet-wt-issue359` 下执行：

```python
python -c "
import os, time, statistics
from pet import harness_launcher as hl
def bench(fn, n):
    t=[]
    for _ in range(n):
        s=time.perf_counter(); fn(); t.append(time.perf_counter()-s)
    return statistics.median(t)
print('desktop_process_running      n=15 median=%.4f s' % bench(hl.desktop_process_running, 15))
print('_visible_desktop_windows([own_pid]) n=20 median=%.4f ms' % (bench(lambda: hl._visible_desktop_windows([os.getpid()]), 20)*1000))
print('wake_desktop_window (无进程) n=15 median=%.4f s' % bench(hl.wake_desktop_window, 15))
print('desktop_install_path         n=10 median=%.4f s' % bench(hl.desktop_install_path, 10))
"
```

| 指标 | 实测 | 归属（热路径 / 新增 / 既有） |
|---|---|---|
| `desktop_process_running()`（改动前 `already` 分支的全部成本） | 13.4 ms（n=15，中位） | 既有 |
| `_visible_desktop_windows([own_pid])`（一次完整 `EnumWindows` + 过滤） | 0.64 ms（n=20，本进程 0 个可见窗口） | 新增 |
| `wake_desktop_window()`（无 DSH 进程时） | 14.9 ms（n=15）= 一次进程枚举 + 一次（空）窗口枚举 | 新增 |
| `desktop_install_path()`（无窗口分支才调） | 0.1 ms（n=10） | 既有函数，新增调用点 |
| 实机 `already` 全路径（DSH 在跑、有窗口） | 0.037 s（见第五节，含进程枚举 + 窗口枚举 + 前置） | 新增 |

四条结论：

1. **稳态开销无变化**：这条路径只在用户点「启动桌面端界面」时执行一次，不驻留、
   不随 tick 触发；桌宠空闲时零成本。
2. **新增路径成本**：每次点击 `already` 多一次进程枚举（≈13 ms）与一次窗口枚举
   （≈0.6 ms），量级 14 ms，在 worker 线程里，GUI 不阻塞（实机端到端 0.037 s）。
3. **没有新的系统调用族**：只用既有的 `EnumProcesses`/`OpenProcess` +
   `EnumWindows`/`ShowWindow`/`SetForegroundWindow`（一次点击内个位数调用）；
   **没有**新线程、网络、磁盘写入（`desktop_install_path` 只读注册表/文件存在性，
   每次点击最多 1 次，0.1 ms）。
4. **内存/缓存无增长**：没有任何缓存或常驻结构；`DesktopWindow` 是返回即弃的
   小对象，一次点击最多几个。

## 五、实机运行记录

**本机真实环境**（不是 CI、不是 mock）：Windows 11，`D:/dsh-pet-wt-issue359`，
DSH 桌面端 `0.2.1-rc2`，安装位 `C:\Users\me\AppData\Local\Programs\DeepSeek Harness\DeepSeek Harness.exe`。
脚本 `D:/dsh-pet-wt-issue359/.scratch/issue359/verify_359.py`（`.scratch/` 已被
`.gitignore` 覆盖，不进提交），日志：

- 合并前（`edb214e8`）：`.scratch/issue359/verify_359.log`
- 合并后（`5747a947`，本报告引用的是这一份）：`.scratch/issue359/verify_359_after_merge.log`

脚本开头的安全闸：**起始若有任何 DSH 进程就直接退出**（不碰别人的进程），
只拉起、只终止它自己拉起的 pid。

### 5.1 根因前提的现场复现（场景 A：窗口在）

```
[baseline] 起始 DSH 进程=[] 安装路径=C:\Users\me\AppData\Local\Programs\DeepSeek Harness\DeepSeek Harness.exe
=== 场景 0：未运行 → 拉起 ===
INFO 已拉起 DeepSeek Harness 桌面端：C:\...\DeepSeek Harness.exe
launch_harness(target='desktop') -> ('started', 'desktop')
[after spawn] 等待可见窗口 11.51s -> pids=[20880, 28868, 41304, 42824, 44252] windows=[(20880, 'DeepSeek Harness')]
=== 场景 A：窗口在 → 再点一次「启动桌面端界面」 ===
INFO 桌面端已在运行（pid=20880），已唤起已有窗口：'DeepSeek Harness'
launch_harness(target='desktop') -> ('already', 'desktop-window') (0.037s)
GetForegroundWindow=8129298 目标 hwnd=8129298 前置成功=True
```

结论：**窗口真的被切到前台**（`GetForegroundWindow` 命中目标 hwnd），并且日志有
pid + 窗口标题——issue 里「日志无任何记录」的那一条已经消失。冷启动耗时实测
11.51 s（合并前那次是 38.47 s，两次都远超旧 6 秒气泡），这也是 `started` 分支
提示偏短的实际证据，但本条不在本 issue 范围。

### 5.2 根因前提的现场复现（场景 B：窗口关、进程未退）

```
=== 场景 B：对主窗口发 WM_CLOSE（窗口消失、进程未退） ===
[close 后 0.4s] pids=[20880, 28868, 41304, 42824, 44252] windows=[]
INFO 桌面端已在运行（pid=[20880, 28868, 41304, 42824, 44252]），但没有可显示的窗口
     （可能正在启动或正在退出），未重复拉起；桌面端路径=C:\...\DeepSeek Harness.exe
launch_harness(target='desktop') -> ('already', 'desktop-no-window')
```

结论：`WM_CLOSE` 之后窗口枚举立刻为空而 5 个进程仍在，改动前这一格就是 issue 描述的
「既不写日志、也不拉起、也不给提示」。现在它有了专用 info、日志与 GUI 恢复步骤。

**额外发现（与 issue 描述不同）**：issue 说这段窗口期约 8 秒；本机实测关闭主窗口后
进程**持续驻留超过 60 秒仍未退出**（合并前那次日志的「退出耗时 60.24s」一行，进程
数不变）。所以「残留」不是短暂的 8 秒窗口，而可能是长期状态——恢复文案因此加了第 3 步
「在任务管理器里结束 DeepSeek Harness 后再点一次（桌宠不会替你结束它）」。

### 5.3 用户可见行为的确认

- GUI 侧行为由 ⑤⑥ 两条 Qt 用例覆盖（真实 `launch_harness_gui` + 真实 worker 线程 +
  真实 `QTimer` 回调，仅打桩模态阻塞）：残留分支弹出模态框且文案含
  「5~10 秒后再点一次」「任务管理器」，**不再**冒泡；唤起成功分支冒 ≥6000 ms 气泡
  说明「已为你切到前台（没有重复启动）」且不弹框。
- 模态框布局截图（offscreen + `QMessageBox.exec` 打桩后 `grab()`）：
  `.scratch/issue359/dialog_no_window.png`、`.scratch/issue359/dialog_unraised.png`。
  **注意：截图中文字形显示为方框**——那是 offscreen 裸 `QApplication` 没有字体配置
  的渲染产物，只能证明布局与按钮，不能证明排版观感（见第七节未验证项）。

### 5.4 边界与失败路径（实机观察不到的，说明为什么）

- 「抢前台被拒」这条路径在本机**无法**稳定复现：两轮实机脚本各调用一次
  `SetForegroundWindow`（共 2 次）**全部成功**，前台锁没有生效。因此该分支只有打桩
  覆盖（用例④），没有实机证据——不把它写成「已验证」。
- 非 Windows 分支（`unsupported`）在本机无法实机跑（Windows 桌面），由
  `tests/test_harness_launcher.py::test_desktop_unsupported_platform_keeps_web_default`
  以 `DESKTOP_SUPPORTED=False` 钉住。

## 六、测试与验证

| 门 | 命令（cwd = `D:/dsh-pet-wt-issue359`） | 结果 |
|---|---|---|
| 先红（把产品文件还原到 `3d6f614e`） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_harness_launcher.py tests/test_harness_lifecycle.py -q -k "desktop"` | **6 failed, 8 passed, 58 deselected**（6.76 s） |
| 后绿（聚焦两文件全量） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_harness_launcher.py tests/test_harness_lifecycle.py -q` | **72 passed**（12.55 s） |
| 合入主线后复跑（任务指定四文件） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_harness_launcher.py tests/test_harness_lifecycle.py tests/test_harness_ownership.py tests/test_pr_report_discipline.py -q` | **403 passed**（21.31 s），exit 0 |
| 相关族（不改动面） | `… pytest tests/test_requested_regressions.py tests/test_sprite_menu_parity.py -q` | **84 passed, 1 skipped**（44.23 s） |
| 静态检查 | `python -m ruff check .`（全仓） | All checks passed，exit 0 |
| 语法 | `python -m py_compile pet/harness_launcher.py tests/test_harness_launcher.py tests/test_harness_lifecycle.py` | exit 0 |
| 空白卫生 | `git diff --check` | exit 0 |
| 架构红线 / 全量 | —— | **未跑**（按任务指令不跑全量；改动不涉及模型/配置迁移/生命周期骨架，见下） |

全量未跑的理由（AGENTS「Change discipline」要求记录）：改动局限在
`pet/harness_launcher.py` 的一个分支 + 其 GUI 反馈文案，接口签名、持久化数据、
应用生命周期、线程模型、平台分派都没有变；受影响面已按上表逐族跑过。

### 6.1 合入主线后的复跑（`5747a947`）

- 任务指定四文件：**403 passed / 21.31 s / exit 0**（`test_harness_launcher.py`、
  `test_harness_lifecycle.py`、`test_harness_ownership.py`、`test_pr_report_discipline.py`）。
  最后一条同时校验了本报告：三节必备标题齐全且已在 `docs/INDEX.md` 登记。
- 相关族：`test_requested_regressions.py` + `test_sprite_menu_parity.py` →
  **84 passed, 1 skipped / 44.23 s**。
- 静态三件套：`ruff check .` 全仓通过；`py_compile` 三个文件 exit 0；`git diff --check`
  exit 0（无空白问题）。
- 实机复跑（合并后）：`.scratch/issue359/verify_359_after_merge.log`，结论与合并前
  一致（见 §5）。

断言有效性：先红证据来自把 `pet/harness_launcher.py` 还原成 `3d6f614e` 版本后重跑
（临时备份 `.scratch/issue359/harness_launcher.fixed.py`，跑完已按 md5 校验还原），
6 条用例全部失败——其中两条 GUI 用例的失败原因正是「残留分支只冒泡不弹框」「唤起
成功却什么都没说」，即断言确实能区分新旧实现。

## 七、已知限制与后续

**未验证项（明确没有实机证据，不要当已验证读）**：

1. **桌宠进程内的唤起成功率**：实机验证是从控制台进程主线程调用的；`launch_harness_gui`
   走的是 worker 线程，线程内的 `SetForegroundWindow` 未实机跑过（Windows 前台锁按
   进程判定，推测同结果，但没有证据）。
2. **真实 pet 应用里模态框的观感**：只做了 offscreen 打桩 + 截图（中文字形为方框，
   见 §5.3），真实宿主的字体/尺寸/是否居中未看。
3. **最小化窗口的 `SW_RESTORE` 分支**：只有打桩覆盖，没有实机把 DSH 最小化后验证。
4. **驻留状态下「从开始菜单手动打开」能否让 DSH 重新出窗口**：未验证（Electron 单
   实例交接行为取决于应用自身）。
5. **macOS / Linux**：窗口代码不可达（`DESKTOP_SUPPORTED=False`），只在测试里用打桩
   覆盖了「非 Windows 仍报 unsupported」。
6. **抢前台失败路径**：本机前台锁未生效，无实机证据（§5.4）。

**后续（不在本 issue 范围，未做）**：

- issue 建议 2（可点击/常驻通知）与建议 3（`started` 分支改成「就绪后自动消失」的
  常驻提示）：冷启动实测 11.5–38.5 s，6 秒气泡确实偏短，但那是另一条产品决策，
  需要通知基础设施，本 PR 不碰。
- 「驻留进程无界面」是否要提供桌宠侧的一键处置按钮：与「桌面端只登记不杀」不变量
  冲突，需要产品口径先定。

## 八、风险与回滚

- **影响面**：只有桌面端 `already` 分支与它的 GUI 反馈；`started` / 停止 / 重启 /
  自启路径均未改。契约变更仅一处：`launch_harness(target="desktop")` 在
  `already` 时 info 从 `"desktop"` 变为三个新取值；仓库内除 `not-found` 分支的同名
  字面量外，没有第二处消费者按 `info == "desktop"` 判定（已 `grep` 全仓确认）。
- **无配置迁移**：没有新增 config key，没有落盘数据变化，回滚不残留状态。
- **回滚步骤**：`git revert` 该 merge 即可；无数据副作用。若只想临时关掉唤起行为，
  无需改配置——把调用点退回旧的一行 `return "already", "desktop"` 即可让 GUI 回落到
  旧气泡（不推荐，那条路径就是 issue 本身）。
