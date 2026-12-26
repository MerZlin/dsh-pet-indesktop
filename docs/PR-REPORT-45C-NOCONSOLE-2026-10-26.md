# PR 报告：子进程控制台窗口总闸（NOCONSOLE）

> **基线**：`f999d77a`（本地 main，领先 `origin/main` 296 个提交）
> **分支**：`main`（工作树 `D:/dsh-pet-wt-main`，改动不提交，留给主线收口）
> **日期**：2026-10-26　**范围**：3 个文件（实现 1、测试 1、接线 1 行）
> **关联**：上游 PR #265（`gh pr diff 265`）；机主 2026-10-13 两次报「弹窗」；
> 已修的另一条路径 `pet/agent_exec/job.py::spawn_suspended`（ctypes 直调
> `CreateProcessW`，PR #265 的 Popen 补丁盖不到，**本次未改动**）

## 一、核心特性

把「本进程拉起的子进程不许弹控制台窗口」从**每个调用点各自记得写**，升级成
**进程级护栏**：`import pet.no_console` 即给 `subprocess.Popen` 打上默认
`creationflags |= CREATE_NO_WINDOW`，同时把进程错误模式设成
`SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX`（子进程继承）。

桌面宠物是 `--windowed` 产物：windowed 父进程拉起 console 子程序（ffmpeg、
`tasklist`、`npm`、`cmd /c …`）时，Windows **默认给子进程新建一个可见控制台窗口**。
历史上逐点加 flag 的做法漏过两次（webm 解码链 → `pet/ffmpeg_hide.py`；
TTS 变调链 → `pet/tts/doubao.py:240`），所以做成默认值。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 默认隐窗 | 任何 `subprocess.Popen/run/call/check_output`（含第三方库内部）自动带 `CREATE_NO_WINDOW` |
| 2 | 尊重显式意图 | 调用方写了 `DETACHED_PROCESS` / `CREATE_NEW_CONSOLE` 时**不改写**（MSDN：三者同用时 `CREATE_NO_WINDOW` 被忽略） |
| 3 | 位置参数安全 | `creationflags` 按位置传的老写法也会被合并，不产生 `got multiple values` |
| 4 | 签名不被破坏 | 包一层后 `inspect.signature(Popen.__init__)` 仍看到真实签名 |
| 5 | 系统错误框总闸 | 子进程缺 DLL／硬崩时不再弹系统模态框（`creationflags` 拦不住那种框） |
| 6 | 幂等 / 非 Windows no-op | 重复 `install()` 不套娃；非 win32 连 `Popen` 都不碰 |

**红线 / 不变量**：

- `pet/app.py` 模块级 import 是本护栏在真实应用里的**唯一接线点**（它没有功能调用点，
  是 `# noqa: F401` 的"未使用导入"，极易被清理顺手删掉 → 由
  `test_app_imports_the_guard` 用 AST 钉住）。
- 不许把 `DETACHED_PROCESS` 调用点改成隐窗：`pet/updater.py::start_installer`
  必须在桌宠退出后继续活着（安装器），与父进程的控制台/进程组脱离是它的前提。
- 不许为了让测试过而放宽断言；本报告的每条断言都在真实 Windows 进程上跑过。

## 二、修改文件说明

> ⚠️ 工作树里有约 3000 行**别人的在途改动**（禁止 checkout/reset/stash），
> 所以 `git diff --numstat` 的数字是整份脏工作树口径，不能直接当本 PR 的行数用。
> 已改文件的本 PR 增量单独标注如下。

| 文件 | 本 PR 增删 | `git diff --numstat`（脏工作树口径） | 改动意图 |
|---|---|---|---|
| `pet/no_console.py`（新） | +133 / −0 | 未跟踪，`wc -l` = 133 | 总闸本体：`install()` + `Popen.__init__` 包装 + 错误模式 |
| `tests/test_no_console.py`（新） | +263 / −0 | 未跟踪，`wc -l` = 263 | 12 条回归（见下） |
| `pet/app.py` | +1 / −0 | `7 29`（含在途改动 +6/−29） | 模块级 `from . import no_console  # noqa: F401`，插在 `feature_activation` 与 `overlay_instance_gate` 之间（保持字母序） |

`pet/app.py` 的本 PR 增量（隔离后的 hunk，`git diff -U2 pet/app.py`）：

```
@@ -41,4 +41,5 @@ from . import catalog
 from . import click_sound
 from . import feature_activation as feature_activation_mod
+from . import no_console  # noqa: F401 —— 导入即生效：本进程拉起的子进程一律不弹控制台窗口
 from . import overlay_instance_gate as overlay_gate_mod
 from . import pack_runtime
```

行数预算：`pet/app.py` **4964 → 4965**（预算 4988，未超）。
`tests/test_architecture.py::test_c_line_structural_line_budgets` 绿。

### 测试覆盖（12 条，`tests/test_no_console.py`）

| # | 用例 | 钉住什么 |
|---|---|---|
| 1 | `test_app_imports_the_guard` | `pet/app.py` 的接线行还在（AST 静态检查，删了就红） |
| 2 | `test_install_is_idempotent` | 导入即生效；重复 install 返回 True 且不套娃；签名仍含 `creationflags` |
| 3 | `test_spawned_process_gets_create_no_window` | 调用方什么都不写也带 `CREATE_NO_WINDOW` |
| 4 | `test_existing_flags_survive_the_guard` | 调用方原有的 flag 只被 OR，不被覆盖 |
| 5 | `test_detached_process_is_not_forced_hidden` | `DETACHED_PROCESS` 不被改写（= `pet/updater.py` 那个点） |
| 6 | `test_explicit_new_console_is_not_forced_hidden` | `CREATE_NEW_CONSOLE` 不被改写 |
| 7 | `test_positional_creationflags_are_merged_not_duplicated` | 位置参数写法不炸、不丢原 flag |
| 8 | `test_install_is_noop_off_windows` | 非 Windows 连 `Popen` 都不碰（局部 `sys` 替身，不动全局 `sys.platform`） |
| 9 | `test_error_mode_suppresses_system_dialogs` | 清零基线后 `install()` 真的把两个 bit 设上（读回验证） |
| 10 | `test_child_process_inherits_error_mode` | **真子进程**读回同一错误模式（罩整条链，不只本进程） |
| 11 | `test_guard_does_not_break_a_real_spawn` | 真起进程、拿输出与退出码（护栏对 Popen 透明） |
| 12 | `test_flag_reaches_the_real_create_process_call` | flag 落到 `_execute_child`（即 `CreateProcessW` 的入参）那一层，顺带证明 `class X(Popen)` 继承用法没坏 |

测试写法要点（防「测了个寂寞」）：`_arm()` 先把 `Popen.__init__` 换成记录器，
**再把 `_INSTALLED` 复位重新 `install()`**，让护栏包住记录器——这样断言的才是
「调用方 → 护栏 → 记录器」这条真实链路，而不是护栏自己的返回值。

### 未改动（看起来相关但故意没动）

| 文件 | 为什么不动 |
|---|---|
| `pet/agent_exec/job.py` | 已单独修完（`spawn_suspended` 的 `CreateProcessW` 自带 `CREATE_NO_WINDOW`，`job.py:786`），本次重复劳动无收益 |
| `pet/ffmpeg_hide.py` | 它补的是 `imageio_ffmpeg._utils._popen_kwargs`。总闸上线后它**已冗余**（OR 幂等，无害）；清理属独立改动，不在本 PR 动别人的闸门 |
| 14 处自带 `creationflags` 的调用点 | 同上，已冗余但无害；删掉会扩大本 PR 面 |
| `docs/INDEX.md` | 任务明确禁止改动，由主线统一登记（见 §七） |

## 三、实现要点

### 1. 为什么仍走"包装 `Popen.__init__`"而不是 `_execute_child`

`_execute_child` 是更深的唯一收口，但它在 Windows 上拿到的是**位置参数**
（`Popen.__init__` 不把 flags 存成 `self.creationflags`——本 PR 的测试第 12 条就是
因为踩到 `AttributeError: '_SpyPopen' object has no attribute 'creationflags'`
才发现这一点），在那一层改参数比在 `__init__` 改 kwargs 更容易写错。`__init__`
层能同时看到关键字与位置两种传法，且在 `subprocess.run/call/check_output` 全部
汇聚于此。

### 2. 与上游 PR #265 的三处差异（都是实测出来的真实缺陷）

反事实实验（一次性 scratch 脚本，逻辑就是"把上游实现原样复刻成 `patched`
再喂真实调用形态"，未入库；下文 §5.3 是它的原始输出）：

| # | 上游行为 | 实测证据 | 本 PR |
|---|---|---|---|
| a | 只看 `kwargs` 里的 `creationflags` | 位置传 `CREATE_NEW_PROCESS_GROUP` 时同时留下位置值 512 与 `kwargs['creationflags']=134217728`；真实 `Popen` 抛 `TypeError: Popen.__init__() got multiple values for argument 'creationflags'`（实跑复现） | 按 `inspect` 推导的槽位合并进位置值 |
| b | 只跳过 `DETACHED_PROCESS` | `CREATE_NEW_CONSOLE`(0x10) 被改写成 `0x8000010`，MSDN 明确 `CREATE_NO_WINDOW` 与 `DETACHED_PROCESS`/`CREATE_NEW_CONSOLE` 同用时**被忽略**——叠加既无效又抹掉意图 | `_RESPECT_EXPLICIT = DETACHED_PROCESS \| CREATE_NEW_CONSOLE` 一律不改写 |
| c | 不碰错误模式 | `SetErrorMode` 未设置时进程错误模式可低到 `0`（实测：父进程置 0 → 子进程继承 `0`；装护栏后子进程继承 `3`） | 补 `SetErrorMode(SEM_FAILCRITICALERRORS\|SEM_NOGPFAULTERRORBOX)` |
| d | `patched(self, *args, **kwargs)` 裸包装 | `inspect.signature(Popen.__init__)` 里 **没有** `creationflags` 了（实跑输出 `False`）——`mock.create_autospec` / 任何 introspection 调用方被拖坏 | `functools.update_wrapper`，签名沿 `__wrapped__` 保持可内省 |

第 (c) 项该不该加——**该加**，理由是控制台窗口只是"弹窗"的一半：子进程缺 DLL／
硬崩时 Windows 弹的是**系统模态对话框**（"应用程序无法正常启动 (0xc000007b)"、
"已停止工作"），`creationflags` 对它完全无效；而错误模式被子进程继承（本 PR 实测
父子一致），一处设置即罩住整条链。仓库内没有任何调用点传
`CREATE_DEFAULT_ERROR_MODE`（`grep -rn CREATE_DEFAULT_ERROR_MODE pet/ tests/` 零命中），
不存在"子进程把继承值重置掉"的路径。代价是**本进程自己崩了也不再弹"已停止工作"**
——崩溃照旧写日志，红线优先。这条取舍写在模块 docstring 里，不隐藏。

### 3. 槽位缓存

`_SLOT` 在第一次真实安装时算一次并缓存，理由写在代码里：这个槽位是
**CPython `Popen` 的属性**，不随「当前 `Popen.__init__` 绑的是谁」变化。不缓存的话，
在「先替换 `Popen.__init__`、再 install」的场景（本仓库测试就是这么写的）会退化成
只会看关键字——那正好重新制造 (§2 a) 的 `got multiple values`。

### 4. 幂等与重入

`_INSTALLED` 之外再加函数标记 `_dsh_no_console`（与仓库既有 `pet/ffmpeg_hide.py`
的 `_dsh_no_window` 同款），使 `_INSTALLED` 与真实包装状态不同步时（`importlib.reload`、
双份 import）也不会套娃。

## 四、性能分析

环境：Windows，CPython **3.13.7** (MSC v.1944, 64bit)，全部为本机实测。

| 项 | 数字 | 方法 |
|---|---|---|
| **稳态每次 spawn 的护栏记账开销** | **+0.63 µs**（记录器裸跑 0.5020 µs → 护栏后 1.1339 µs；显式带 `creationflags` 关键字 1.1673 µs） | `timeit`，N=200000（一次性 scratch 脚本：记录器 + 复位 `_INSTALLED` 再 `install()`，同测试 `_arm` 写法） |
| 一次性 `install()` 内的 `SetErrorMode` | **19.09 µs/次**（每进程只跑一次） | `timeit`，N=5000 |
| `import pet.no_console` 的增量（app 已有 `subprocess/inspect/functools/ctypes` 的上下文里） | **≈2.0 ms**（3 次：1.95 / 2.27 / 2.05 ms） | `perf_counter` 包住 import，新进程各 1 次 |
| Python 堆增长 | **63.9 KiB**（3 次同值；对照：`import colorsys` 8.5 KiB） | `tracemalloc` 快照差；分解：`importlib._bootstrap_external` ≈46 KiB（读源 + 编译本模块）、`ctypes.WinDLL` 2.4 KiB、其余为模块命名空间与包装闭包 |
| **新增系统调用** | **每次 spawn 0 个**（`CreateProcessW` 调用次数不变，只是参数多一个 bit） | 代码路径：只在 kwargs/args 上做位运算 |
| **新增线程** | **0** | 无 threading 导入 |
| **新增网络 / 磁盘读** | **0**（稳态 0；启动期 +1 次本模块 `.py` 读取，与其它 `pet/*.py` 同性质） | 代码路径 |
| 子进程本身的开销 | 0（`CREATE_NO_WINDOW` 让子进程不创建窗口，理论上比默认更省，未单独测量，不作断言） | — |

**触发频率**：护栏是每次 `Popen` 一次，频率等于应用原本的起进程频率（ffmpeg 解码
每次换片一次、`tasklist`/`npm --version` 探测按需、点击音在 Windows 走 winmm
不起进程）。0.63 µs/spawn 相对 `CreateProcessW` 本身（毫秒级）低 3 个数量级，
不构成可测量影响。

## 五、实机运行记录

### 5.1 红 → 绿（三轮，都是真实报错原文）

1. **红**：`QT_QPA_PLATFORM=offscreen python -m pytest tests/test_no_console.py -p no:cacheprovider -q`
   → `ImportError: cannot import name 'no_console' from 'pet'`（模块尚未存在）。
2. **红**：写出第一版模块后，`test_positional_creationflags_are_merged_not_duplicated` 红：
   `AssertionError: 位置值还在，又塞了关键字值——真实 Popen 会抛 got multiple values`
   ——**这一版就是上游 §2(a) 的写法**（槽位从被替换的 `Popen.__init__` 推不出来 →
   退化成只认关键字）。修法：缓存 `_SLOT` → 绿。
3. **红**：新增 `test_flag_reaches_the_real_create_process_call` 先红：
   `AttributeError: '_SpyPopen' object has no attribute 'creationflags'`
   ——发现 Windows 上 `Popen.__init__` **不存** `self.creationflags`，改从
   `_execute_child(*args)` 的槽位读 → 绿。

### 5.2 绿（命令 + 真实输出摘要）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_no_console.py -p no:cacheprovider -q
11 passed in 1.76s                      # 加 test_app_imports_the_guard 前

$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_no_console.py tests/test_architecture.py -p no:cacheprovider -q
33 passed in 4.44s                      # 12 + 21（含四个骨架行数预算）

$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_no_console.py tests/test_architecture.py \
    tests/test_ffmpeg_hide.py tests/test_ffmpeg_job_object.py tests/test_frameseq_no_console.py \
    tests/test_tts_doubao.py tests/test_click_sound.py tests/test_updater.py \
    tests/test_screen_capture_ocr.py tests/test_scheduler_panel.py -p no:cacheprovider -q
180 passed, 1 skipped in 36.98s

$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_agent_link.py tests/test_harness_launcher.py \
    tests/test_harness_ownership.py tests/test_harness_lifecycle.py tests/test_app_lazy_imports.py \
    tests/test_webm_first_frame_lock.py -p no:cacheprovider -q
378 passed, 1 skipped in 78.30s (0:01:18)

$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_harness_launcher.py tests/test_harness_ownership.py \
    tests/test_app_lazy_imports.py tests/test_frameseq_provision.py -p no:cacheprovider -q
188 passed in 24.19s                    # 该组合连跑 4 次全绿

$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_fps_monitor.py tests/test_settings_fps_permission.py \
    tests/test_click_sound.py tests/test_tts_doubao.py tests/test_ffmpeg_hide.py \
    tests/test_frameseq_no_console.py -p no:cacheprovider -q
126 passed, 1 skipped in 39.99s

$ python -m ruff check pet tests tools
All checks passed!

$ wc -l pet/app.py
4965 pet/app.py                         # 预算 4988
```

### 5.3 关键行为实测（不是断言自证）

```
# 位置参数写法：真实 Popen 的报错原文
①' 真实 Popen: TypeError - Popen.__init__() got multiple values for argument 'creationflags'

# 错误模式继承链：父进程先置 0，看子进程继承到什么
④' 父=0 时子进程继承: 0
④' 装护栏后子进程继承: 3

# 接线行活着（AST 检查的活性）
带该行     : True
删掉该行后 : False      (删掉后 4964 行)

# 反事实：上游实现原样复刻
① 位置 creationflags: {'args': (... , 512), 'kwargs': {'creationflags': 134217728}}
② CREATE_NEW_CONSOLE: {'args': (['cmd'],), 'kwargs': {'creationflags': 134217744}}   # 0x8000010
③ inspect.signature 里还有 creationflags 吗: False
```

### 5.4 **本机无法验证**：可见黑窗是否真的消失

探针（`GetConsoleWindow()`，真子进程读回）：

```
child GetConsoleWindow  unguarded : 0
child GetConsoleWindow  guarded   : 0
```

**没装护栏的对照子进程也读到 0**，因为本次会话的父进程（Git Bash / mintty）
没有 Win32 控制台，这一整条链上根本不出现可见窗口——所以"用户真的看不到黑窗"
这件事在本机**不可复现、也就不可证明**。本 PR 的证据只到「flag 确实传到
`CreateProcessW` 入口」以及「子进程错误模式确实继承」这两层。
要闭合最后一步，必须在 **PyInstaller windowed 产物 + 从资源管理器启动** 的机器上
复看（那条路径父进程无控制台，正是历史两次报「弹窗」的场景）。
把 `GetConsoleWindow()` 写成测试断言会被判为"测了个寂寞"（对照也过），故**没有**写。

### 5.5 一次不可复现的批量失败（如实记录）

某次 `tests/test_harness_launcher.py + test_harness_ownership.py + test_app_lazy_imports.py
+ test_frameseq_provision.py` 跑出 `26 failed, 162 passed`（失败集中在
`test_harness_ownership.py`）。随后：

- 单跑 `tests/test_harness_ownership.py` → `40 passed`；
- 同一条 4 文件命令**连跑 4 次** → 每次 `188 passed`；
- 按原顺序重放（先 6 文件批、紧接着 4 文件批）→ 两批全绿。

护栏在这两次绿/红里都是装着状态（该文件 import `pet.app`，两次一样），所以**无法归因**
于本改动。另有一次两个 pytest 进程被并行启动（我自己的操作失误）时出现
`SyntaxError: invalid character '（'`，属并发写 `__pycache__` 的同类现象，之后串行跑未再出现。
建议主线全量收口时留意 `test_harness_ownership.py` 是否有既有的机器状态依赖
（该文件 `_no_desktop_boundary` 之外的探针会碰真机 `which("dsh")`）。

## 六、受益调用点盘点（`grep` 实测）

```
$ grep -rn 'subprocess\.' pet/ --include=*.py | wc -l                          → 80 行提及
$ grep -rn 'subprocess\.\(Popen\|run\|call\|check_output\|check_call\)(' pet/ --include=*.py | wc -l
                                                                              → 20 个调用点
$ grep -rn "os\.system(\|os\.popen(\|asyncio\.create_subprocess\|subprocess\.getoutput\|subprocess\.getstatusoutput" pet/ --include=*.py
                                                                              → 0 命中（无绕过护栏的入口）
```

20 个调用点的实际归属：

| 类别 | 数量 | 是否因本 PR 改变 |
|---|---|---|
| 已自带 `CREATE_NO_WINDOW`（`_creation_flags()` / `**_HIDDEN_KWARGS` / 显式 kwarg） | 15（`agent_link` ×2、`harness_launcher` ×6 [430/481/538/691/989/1102]、`fps_monitor` ×4、`frameseq_provision`、`screen_capture/ocr`、`tts/doubao`） | 不变（OR 幂等，重复但无害） |
| **故意不该被改写**：`pet/updater.py:301` `DETACHED_PROCESS \| CREATE_NEW_PROCESS_GROUP` | 1 | **被护栏跳过**（本 PR 的 §2 b） |
| 只跑在 POSIX 的回退（`pet/click_sound.py:902` aplay/paplay/afplay；`pet/scheduler/panel.py:281/283` open/xdg-open） | 3 | 不变（护栏非 win32 是 no-op） |
| `pet/harness_launcher.py:708` 拉起 **desktop exe**（GUI 程序，无 flags） | 1 | 加 `CREATE_NO_WINDOW`（GUI 程序下 MSDN 说被忽略，无副作用） |
| 第三方库内部（`imageio_ffmpeg` 的 ffmpeg、任何库自己 `Popen`） | 不限 | **主要收益面**：`pet/ffmpeg_hide.py` 存在的唯一理由就是这块漏了窗口 |

补一个 grep 没匹配到、但确实存在的第 21 个入口：`pet/fps_permission.py:329`
用默认参数 `run=subprocess.run` 绑定，调用写成 `run(...)`（它已自带
`creationflags=_NO_WINDOW`，护栏对 `subprocess.run` 同样生效，因为 run 内部才建
`Popen`）。

结论要说得直白：**仓库自己现有的 Windows 调用点几乎都已自带 flag**，本 PR 的现实收益是
(a) 第三方库内部那条链（历史两次弹窗的落点）、(b) 未来新增调用点不必再"记得写"、
(c) 把"漏写"从一类 bug 变成一次性默认值。它**不是**在修 14 个写错的点。

注意：任务简报里把 dsh web 当成"要脱离控制台"的例子，本仓库的事实相反——
`pet/harness_launcher.py:666-667` 明确写着「Windows 只用 `CREATE_NO_WINDOW`
（隐藏窗口但保留隐藏控制台，子进程的 npm/node 输出有处可去且不可见）——**不要再叠加
`DETACHED_PROCESS`**」，因为退出收口要靠进程组 `/T` 收干净。
真正故意脱离控制台的是**安装器**（`pet/updater.py::start_installer`）。

## 七、风险、遗留与未验证

### 风险

1. **本进程自己崩溃也不再弹"已停止工作"框**（§2 c 的取舍）。若机主希望保留崩溃对话框，
   去掉 `_suppress_error_dialogs()` 一行即可，其余不受影响。
2. `pet/app.py` 那行是 `# noqa: F401`：任何"清理未使用导入"的动作都可能删掉它。
   现有防线是 `test_app_imports_the_guard`（AST），不是类型检查。
3. 护栏假设"调用方不写 `creationflags` 时就该隐窗"。若将来有人确实需要可见控制台，
   必须显式写 `CREATE_NEW_CONSOLE`（护栏会尊重），而不是指望默认行为。

### 未验证（明确列出）

1. **可见黑窗是否真消失** —— §5.4：本机环境不可复现（对照也读到 `GetConsoleWindow()==0`）。
   需要 windowed 打包产物 + 资源管理器启动的实机复看。
2. **非 Windows 分支** —— 只在测试里用局部 `sys` 替身覆盖了 `install()` 的早退分支，
   **没有**在真实 macOS/Linux 上跑过（本机只有 Windows）。
3. **全量 pytest** —— 按任务分工由主线收口，本次只跑聚焦集（§5.2）。
4. **`docs/INDEX.md` 未登记** —— 任务明确禁止改动；`tests/test_pr_report_discipline.py`
   会因"报告未登记"红，直到主线登记一行（本报告已含三个必备章节，只差索引条目）。
5. **`pet/ffmpeg_hide.py` 与 14 处显式 flag 已冗余** —— 未清理（本 PR 不动别人的闸门）；
   建议后续单独一刀收掉，并把本报告作为依据。
