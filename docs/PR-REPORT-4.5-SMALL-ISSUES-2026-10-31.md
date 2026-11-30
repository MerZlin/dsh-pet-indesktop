# 4.5.0 四个本地小项：#409 / #407 / #410 / #406 剩余（2026-10-31）

> 一句话：四条都是"错误用法 / 错误边界"，不是新功能。**产品行为唯一的可观测变化是
> 启动时不再打一条无意义的激活告警**（#409），其余三条改的是"测试怎么探、子进程怎么解
> 码"，判据一格没动。`pet/overlay_shell.py` 仍是 **6766/6782**（本批净 0 行）。

---

## 〇、范围与纪律

| 项 | 本批取值 |
|---|---|
| 工作树 | `D:/dsh-pet-wt-cpu`（**本树没有 `.git`**，是主树的普通副本 + `assets`/`characters` 软链） |
| 禁止项（全遵守） | git 写操作、`python -m pet`、全量 pytest |
| 测试口径 | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider <定向文件>` |
| 基线怎么数 | 开工前 `cp` 快照到 `.scratch/small-4-baseline/`，用 `diff -u` 数（同 P10-lite 批的做法） |
| `git diff --check` | 本树无 `.git` ⇒ 逐文件跑 `git diff --no-index --check <基线> <当前>`（见 §三.2） |
| 允许清单外的文件 | 一处未改（`pet/assistant/**`、`pet/chat/service.py`、`pet/config.py`、`pet/voice/**`、`pet/festival/**`、四个骨架文件的行预算常量都没碰） |

四条 issue 的来源是 `.scratch/assistant-45-completion/ISSUE-PR-INVENTORY-2026-10-30.md` §4.2 与
`docs/PR-REPORT-ISSUE-406-408-2026-10-31.md` §八（那一批只复核了位置，没动代码）。

---

## 一、修改文件说明

### 1.1 逐文件清单

| 文件 | 行数 | 增/删 | 为什么 |
|---|---|---|---|
| `pet/overlay_shell.py` | 6766 → **6766** | +4/−4 | #409：`select_slot` 不再无条件 `activateWindow()`，改调 `bring_to_front()`（净 0 行，预算余量仍 16） |
| `pet/overlay_window.py` | 1216 → 1228 | +12/−0 | #409：新职责落在窗口自己的类上（z 序抬升，永不请求激活） |
| `tests/test_slot0_lifecycle.py` | 684 → 731 | +47/−0 | #409：1 条回归用例（真窗口上断言"没有 requestActivate 告警 + 抬的是这只那块屏的窗"） |
| `tests/test_application_icon.py` | 328 → 470 | +145/−3 | #407：`_posix_bash`/`_is_wsl_launcher`/`_windows_bash_candidates` + 7 条解析用例；原语法门只换解析入口 |
| `pet/agent_link/__init__.py` | 6330 → 6340 | +10/−0 | #410：2 处文本模式子进程显式 `encoding="utf-8", errors="replace"` + 理由注释 |
| `pet/harness_launcher.py` | 1576 → 1598 | +22/−0 | #410：5 处（3 个 Node 系 + 2 个控制台系）+ 两档口径的注释 |
| `pet/fps_permission.py` | 361 → 368 | +8/−1 | #410：1 处（powershell）显式系统代码页 + `errors="replace"` |
| `tests/test_agent_link.py` | 6532 → 6538 | +6/−0 | #410：既有 `calls` 捕获用例里补两条"编码口径"断言 |
| `tests/test_harness_launcher.py` | 914 → 991 | +77/−0 | #410：2 条接线用例（Node 系一档、控制台系一档）+ 一个 `os` 命名空间垫片 |
| `tests/test_fps_permission.py` | 199 → 205 | +6/−0 | #410：既有 `test_grant_maps_exit_codes` 里补两条编码断言 |
| `tests/test_architecture.py` | 924 → 963 | +39/−0 | #410：全树机器判据 `test_text_mode_subprocesses_declare_an_encoding` |
| `tests/test_agent_link_dep_specs.py` | 526 → 531 | +6/−1 | #406：桩从 `Path.stat` 下移到 `os.stat` |
| `tests/test_proactive_memory_concurrency.py` | 860 → 914 | +61/−7 | #406：`_deny_target_stat` 改 `os.stat` 桩 + 1 条边界形状用例 |
| `tests/test_desktop_pet_features.py` | 3360 → 3363 | +10/−7 | #406：设置页清空记忆那条的探测桩同样下移 |
| `tests/test_file_eater.py` | 495 → 498 | +17/−14 | #406：两处"慢 stat"计数桩下移 |
| `tests/test_background_service_gates.py` | 505 → 507 | +8/−6 | #406：inode 替身桩下移 |
| `docs/PR-REPORT-4.5-SMALL-ISSUES-2026-10-31.md` | 新增 | — | 本文件 |
| `docs/INDEX.md` | 496 → 497 | +1/−0 | PR 报告存档追加一行 |

### 1.2 issue #409 —— 对"永不接受焦点"的合成窗请求激活

**根因（触发路径是启动，不是用户手势）**

1. 合成窗在构造期就声明了永不接受焦点：`pet/overlay_window.py:79-94`
   `FramelessWindowHint | Tool | WindowStaysOnTopHint | **WindowDoesNotAcceptFocus**`
   + `WA_ShowWithoutActivating`（类注释写明理由：它是视觉/输入面，键盘所有者永远是用户
   前台那个应用；Windows 侧还有 `platform_win._set_windows_no_activate` 的
   `WS_EX_NOACTIVATE`，issue #98 同口径）。
2. 唯一的生产调用点是一次**开机级**动作，全程没有用户手势：
   `pet/app.py:2285-2288` → `self._overlay_shell.start()` 之后立刻
   `selector(self._slot_id)`（`--slot N` 来自启动参数/自启）。`select_slot` 是
   `grep -rn "select_slot"` 在 `pet/` 里的**唯一**调用方。
3. 改前的 `select_slot` 在 `raise_()` 之后无条件 `activateWindow()`。Qt 侧
   `QWidget::activateWindow()` → `QWidgetWindow::requestActivateWindow()` 发现
   `Qt::WindowDoesNotAcceptFocus`，只打一条告警然后放弃。本机实跑（offscreen，
   `.scratch/small-4/` 探针与回归用例的红轮输出逐字）：

   ```
   requestActivate() called for  QWidgetWindow(0x…, name="ShellOverlayWindowClassWindow")
   which has Qt::WindowDoesNotAcceptFocus set.
   ```

   也就是说这条"激活"**既不可能成功、又是不该发生的抢前台**（若日后有人去掉那个标志，
   它会立刻真的把用户正在输入的应用踢失活）。z 序目标本来就由 `raise_()` 单独满足。

**改动（不靠删功能，功能换个正确的原语表达）**

- `pet/overlay_window.py` 新增 `OverlayWindow.bring_to_front()`：只 `raise_()`，docstring
  写清"本窗恒 `WindowDoesNotAcceptFocus`、激活会把用户前台应用踢失活、z 序由 `raise_()`
  满足"。放在窗口自己的类里而不是壳里——它是这张窗的窗口能力（壳的 docstring 也是这么
  分层的：宿主窗的"窗口能力"归自己，"抬哪一张"归壳）。
- `pet/overlay_shell.py:3353-3365` 的 `select_slot` 改为
  `self.host_for_sprite(target).overlay.bring_to_front()`：语义（抬**这只所在屏**的
  窗口）一字未变，删掉的只是一个语义上不可能成功的激活请求。**净 0 行**（5 行换 5 行），
  预算 6766/6782，余量 16 行不受影响。

**测试（先红后绿，原始输出）**

新增 `tests/test_slot0_lifecycle.py::test_select_slot_raises_the_targets_window_without_requesting_activation`：

- 红（改前，`1 failed`）：
  `AssertionError: 不许再对永不接受焦点的合成窗请求激活：['This plugin does not support raise()', 'This plugin does not support raise()', 'requestActivate() called for  QWidgetWindow(0x1bdff426a90, name="ShellOverlayWindowClassWindow")  which has Qt::WindowDoesNotAcceptFocus set.']`
- 绿（改后）：该用例 + 既有 `test_slot_focus_does_not_activate_inactive_profile`
  → `2 passed in 7.57s`。

判据两条：① 真窗口上调用 `select_slot` 之后**没有** `requestActivate` 告警；
② 抬 z 序照旧发生，且抬的正是 `shell.host_for_sprite(child).overlay`（多屏下抬错屏等于
没抬）。第 ② 条是"不许靠删功能掩盖"的机器判据。

**仍未验证点**

- 没有真机截图/真机焦点录像：本批零视觉改动，且禁 `python -m pet`；
  "启动不再抢前台"的**用户可见**结论来自"这条 Qt 调用本来就被回绝"（机制证据）+ 告警
  消失（用例证据），不是录屏。
- 启动路径本身（`AppShell.start`）没有单独用例覆盖：覆盖的是同一个函数 `select_slot`
  在真窗口上的行为，加上静态读出的唯一调用点。overlay 拓扑下把 `AppShell.start()` 整个
  跑起来的用例不存在（会拉起一堆服务），本批不新开这条。
- `raise_()` 在 Windows 真机上对 topmost 带内重排的能力有限（`platform_win.py:89-97`
  的 docstring 说过这件事）；本批**不**改变这一点——原代码也只有 `raise_()` 干这件事，
  激活那一行从来无效。

### 1.3 issue #407 —— `shutil.which("bash")` 命中 WSL 启动器

**根因**

`tests/test_application_icon.py:248` 原来只判 `shutil.which("bash") is None`。启用 WSL 的
Windows 上 `which("bash")` 可能命中 `%SystemRoot%\System32\bash.exe`——那是 WSL 启动器，
**不做 Windows→POSIX 路径转换**：`bash -n F:\…\scripts\build_linux.sh` 到 Linux 侧变成
`F:dsh-pet-indesktopscriptsbuild_linux.sh`，以 127 退出（bash 的真实语法错误是 2），
断言只看 `returncode == 0` ⇒ 两个参数化用例必红，且错误信息指向不存在的路径。

本机（装了 WSL 但没装发行版）实测同一条路：

```
$ /c/Windows/System32/bash.exe -n "C:\…\scripts\build_linux.sh"
… WSL2: 无法访问/挂载该磁盘 … Bash/Service/CreateInstance/MountDisk/HCS/ERROR_PATH_NOT_FOUND
rc=1
```

**改动（平台确定、可复现，不整条跳过）**

`test_application_icon.py` 里新增三个纯函数 + 把它们接进语法门：

| 名字 | 作用 |
|---|---|
| `_is_wsl_launcher(path)` | 路径里含 `\system32\` 或 `\windowsapps\` ⇒ 是启动器，不是可用 bash |
| `_windows_bash_candidates()` | Git for Windows（`$ProgramFiles`/`$ProgramW6432`/`$ProgramFiles(x86)`/`$LOCALAPPDATA\Programs\Git` 的 `bin\bash.exe`、`usr\bin\bash.exe`）+ `C:\msys64\usr\bin\bash.exe` |
| `_posix_bash(platform, which, candidates)` | 返回 `(bash 路径, None)` 或 `(None, 跳过原因)`：非 Windows 照旧用 `which`；Windows 先看候选表，再接受 PATH 上**非启动器**的 bash，只有启动器时返回 `None` + 点名原因 |

语法门本体只换入口（`bash, why = _posix_bash()`；`bash is None → pytest.skip(why)`），
`CreateFileMapping` 那条沙箱跳过一字未动，断言口径（必须 rc==0）不变，只在消息里补上
"解释器 + 返回码"，让 127 与 2 一眼可分。

**测试（先红后绿，原始输出）**

- 红（**真实复现**，不是注入）：把 `%SystemRoot%\System32` 放到 PATH 最前，跑**改前**的
  测试文件：

  ```
  PATH="/c/Windows/System32:$PATH" python -m pytest -q .scratch/small-4/before/test_application_icon.py::test_shell_build_scripts_stay_syntactically_valid
  → 2 failed, 2 warnings in 1.53s
  ```
  （顺带炸出一个与本批 #410 同源的读线程异常：`UnicodeDecodeError: 'utf-8' codec can't
  decode byte 0xe0`——WSL 启动器的 stderr 不是 UTF-8。）
- 绿（**同一条 PATH**，改后的文件）：

  ```
  PATH="/c/Windows/System32:$PATH" python -m pytest -q tests/test_application_icon.py::test_shell_build_scripts_stay_syntactically_valid
  → 2 passed in 2.95s
  ```
  原因：解析器从候选表拿到 `C:\Program Files\Git\bin\bash.exe`，与 PATH 顺序无关。
- 新增 7 条解析用例（`..._alone_is_not_a_usable_bash`、`..._store_bash_launcher_is_rejected_too`、
  `..._prefers_a_real_git_bash_over_the_wsl_launcher`、`..._non_shim_bash_on_path_is_accepted`、
  `..._posix_resolution_still_uses_path`、`..._candidates_cover_git_and_msys2`、
  `..._no_bash_at_all_still_skips_with_a_plain_reason`）：注入
  `which`/`candidates`/`platform`，不依赖本机装了什么。
- 整个文件：`28 passed in 5.16s`（改前 21 条 + 新 7 条）。

**仍未验证点**

- 本机 WSL 没有发行版，所以"127 + `No such file or directory`"这个**确切**形态是本机复现不
  出来的（本机是 rc=1 + 挂载错误）；issue 报的 127 属引用。**但"启动器不能用于语法门"这条
  性质本机已真实复现**（两个参数化用例在改前确实红了）。
- 没有在 Linux/macOS CI 上跑：非 Windows 分支的口径是"一字未变"（`which("bash")`），
  另有一条注入用例钉住它。

### 1.4 issue #410 —— 子进程文本模式没声明编码

**根因（机制）**

`subprocess` 的文本模式在没有 `encoding=` 时，把 `io.text_encoding(None)` 的哨兵 `"locale"`
交给 `TextIOWrapper`（本机实测 `io.text_encoding(None) == 'locale'`），最终按
`locale.getpreferredencoding(False)` 解码——**中文 Windows 上是 GBK(936)**。而：

- **Node 系子进程恒以 UTF-8 写** stdout/stderr（不看你机器的区域设置）。本机实测
  `node -e "process.stdout.write('dsh 已就绪 → ✔')"` 的字节是
  `64736820e5b7b2e5b0b1e7bbaa20e2869220e29c94`（UTF-8），同一串字节按 GBK 解立刻就炸：

  ```
  UnicodeDecodeError: 'gbk' codec can't decode byte 0xaa in position 12: illegal multibyte sequence
  ```

- **Windows 控制台工具（powershell/taskkill）写的是控制台代码页**，不是 UTF-8。

失败的形态很难查：异常只发生在 `_readerthread` 里（调用方拿到 `stdout=None`，rc 仍是 0），
于是"读不到输出"被当成"没有输出"——`--no-open` 探测误判"不支持"、版本探测误判"没装"。

**逐处确认子进程真实输出编码，再显式声明（8 处，两档，不搞一刀切）**

| 调用点 | 子进程 | 它真实写什么 | 显式声明 | 依据 |
|---|---|---|---|---|
| `agent_link/__init__.py:469` | `node <npm-cli> install -g pnpm` | UTF-8 | `encoding="utf-8", errors="replace"` | node 恒 UTF-8（上表字节证据） |
| `agent_link/__init__.py:515` | `_pnpm_command()`：node 直调 pnpm CLI / `cmd.exe /c pnpm.cmd` / `powershell -File *.ps1` | 主体是 node ⇒ UTF-8；`cmd` 包装层偶发 OEM 字节 | 同上 | 主负载是 pnpm 的 node 输出；cmd 那层只可能出错误行，`replace` 兜住而不是炸线程 |
| `harness_launcher.py:443` | `dsh --version`（node CLI） | UTF-8 | `utf-8` + `replace` | 同上 |
| `harness_launcher.py:495` | `dsh web --help`（node CLI） | UTF-8（要读 `--no-open` 在不在） | `utf-8` + `replace` | 同上 |
| `harness_launcher.py:553` | `npm root -g` | UTF-8（输出是路径，可能含中文用户名） | `utf-8` + `replace` | npm 主进程是 node |
| `fps_permission.py:343` | `powershell -EncodedCommand <UAC 加组>` | 控制台代码页 | `encoding=locale.getpreferredencoding(False), errors="replace"` | **保持系统编码**（见下） |
| `harness_launcher.py:1005` | `powershell Get-CimInstance … .CommandLine` | 控制台代码页 | 同上一格 | **保持系统编码**：输出是 Windows 路径，中文目录名必须按控制台代码页解；判定只认 ASCII token（`dsh`/`web`），替换字符不会造成误判 |
| `harness_launcher.py:1121` | `taskkill /PID … /T /F` | 控制台代码页 | 同上一格 | **保持系统编码**：只进日志；`replace` 让"失败时打不出原因"变成"能打出来" |

**"某处应保持系统编码"的理由（逐条写清，不是偷懒）**

1. 这三个子进程的字节**不是** UTF-8，写 `utf-8` 会把中文 Windows 上原本正确的解析改成乱码
   ——正是任务里点名禁止的"机械全写 utf-8"。
2. 显式写出的 `locale.getpreferredencoding(False)` **逐字就是原先隐式生效的那一个**
   （`text_encoding(None) == "locale"` → 同一个解码器），所以中文 Windows 的解析口径
   **一分不变**；变的只有"解码失败时抛异常"变成"替换成 U+FFFD"。本机实测该调用
   0.37 µs（`harness_launcher` 那两处在调用点取值，`fps_permission` 也是调用点取值）。
3. `fps_permission.grant` 的输出**根本不参与解析**（只读 `proc.returncode`），所以
   `errors="replace"` 是纯防噪音，不改变任何判断。

`pet/island/fps_monitor.py` 那 3 处（`Popen`/`logman`×2）早就是
`encoding="utf-8", errors="replace"`，本批**一处未改**，只把它当作既有先例引用。

**测试（先红后绿，原始输出）**

新增机器判据 `tests/test_architecture.py::test_text_mode_subprocesses_declare_an_encoding`
（全树 AST 扫：凡是文本模式子进程调用必须出现 `encoding=`）：

- 红（改前）：
  ```
  AssertionError: 文本模式子进程没声明 encoding（issue #410：中文 Windows 按 GBK 解 UTF-8 输出…）：
    agent_link/__init__.py:461
    agent_link/__init__.py:506
    fps_permission.py:342
    harness_launcher.py:430
    harness_launcher.py:481
    harness_launcher.py:1102
    harness_launcher.py:538
    harness_launcher.py:989
  ```
- 绿（改后）：`1 passed in 1.85s`（全树 `pet/` 下文本模式子进程 11 处、未声明 0 处；
  11 = 本批 8 + `island/fps_monitor.py` 3）。

三处接线断言（钉住"声明的是**哪一个**编码"，不只"有没有声明"）：

- `tests/test_agent_link.py::TestInstallErrorSummary::test_install_bridge_auto_installs_pnpm`：
  原有两条 argv 断言逐字保留，新增"两条调用都 `encoding="utf-8"` 且 `errors="replace"`"。
- `tests/test_harness_launcher.py::test_node_child_processes_are_decoded_as_utf8`（新）：
  `_dsh_version` / `_probe_no_open` / `_npm_global_roots` 三处实跑的 kwargs 必须是 utf-8+replace。
- `tests/test_harness_launcher.py::test_console_child_processes_are_decoded_as_the_system_codepage`（新）：
  `process_command_line` / `_terminate_process_tree` 必须是
  `locale.getpreferredencoding(False)` + `replace`。
- `tests/test_fps_permission.py::test_grant_maps_exit_codes`：既有断言逐字保留，补
  `encoding == locale.getpreferredencoding(False)` 与 `errors == "replace"`。

**仍未验证点**

- **本机复现不出 issue 的失败形态**：本机 `ACP/OEMCP/ConsoleOutputCP = 65001/65001/65001`
  （`locale.getpreferredencoding(False) == "cp65001"`），所以隐式解码也是 UTF-8。
  `setlocale(LC_CTYPE, "Chinese_China.936")` 改不了它（字符串解码走 OS ACP，不走 CRT
  locale，实测无效）。本批交付的是"把解码口径显式钉住 + 机器判据"，不是"在本机复现并修好
  了 GBK 崩溃"。
- 没有 3.14 解释器（issue 报的是 3.14.5），`_readerthread` 里抛异常后 `stdout` 究竟是
  `None` 还是 `IndexError`，本机未实测（issue 原文给的是 `None`）。
- 没有真机跑 `python -m pet` 看"偶发"那条线程异常消失（禁止项）。可核的是：那些线程异常
  的**触发条件**（子进程输出含当前区域编码解不了的字节）在本机用 node 字节 + GBK 解码
  的探针复现了（见 §三.3 的 `encoding_evidence.txt`）。

### 1.5 issue #406 剩余五个文件 —— stat 桩下移到 `os.stat`

**根因**

issue 报的是 Python 3.14：`Path.is_file()/is_dir()/exists()` 改为**直连 `os.stat`**，绕过
`Path.stat`。桩打在 `Path.stat` 上就漏计/漏拒。本机 3.13.7 上 `is_file` 逐字仍是
`S_ISREG(self.stat(...).st_mode)`，所以这五条**在本机改前也是绿的**（issue 的形态复现不出来
——同 #406 上一批的结论）。本批只做"把桩挪到两版都经过的系统调用边界"。

本机取证（`.scratch/small-4/stat_seam_probe.py`，结论已固化成用例，见下）：

| 桩打在哪 | 3.13 形状探测（`path.is_file()`） | 3.14 形状探测（直连 `os.stat`） |
|---|---:|---:|
| `Path.stat`（改前） | 1 | **0（漏计）** |
| `os.stat`（改后） | 1 | 1 |

**改动（逐文件，过滤条件逐字保留，断言一字未改）**

| 文件 | 桩的作用 | 改后过滤条件 | 被保住的断言 |
|---|---|---|---|
| `test_agent_link_dep_specs.py:147` | 所有 stat 抛 `PermissionError` | 不判路径（全抛） | `_safe_is_dir(target) is False`、`_safe_mtime(target) == 0.0` |
| `test_proactive_memory_concurrency.py::_deny_target_stat` | 目标文件 stat 抛指定 `OSError` | `fspath(file) == fspath(target)` | 8 条用例的全部断言（strict→None、load→[]、latest→None、record 后字节不变、clear→False、日志文案） |
| `test_desktop_pet_features.py:3334` | 记忆文件 stat 抛 WinError 5 | `fspath ∈ {mem_file, resolve()}` | 设置页走失败分支的那条 |
| `test_file_eater.py:362 / 468` | `.bin` 文件每次 stat 加 0.3 s / 1.0 s | `Path(file).name.endswith(".bin")` | `scanned == 7` / `scanned == 2`、`bytes`、气泡文案 |
| `test_background_service_gates.py:494` | 目标文件返回"同 mtime/size、换 inode"的 stat | `fspath(file) == fspath(path)` | `applies == [1, 1]` |

顺带清掉的两处"手搓备份"（`real_stat = Path.stat` 再自己还原）改成
`real_stat = os.stat` + `monkeypatch.setattr(os, "stat", …)`（还原交给 monkeypatch）。

**诚实登记：哪几处在 3.14 上才是真的会坏**

- 真的会坏（探测类）：`agent_link._safe_is_dir`、`ProactiveMemory.is_file()`、
  设置页的 `is_file()`——三处都在 `is_file/is_dir` 上。
- **不会坏**（本来就是直接 `Path.stat()`）：`file_eater` 的计数点（`(Path(root)/name).stat()`）
  与 `background_service_gates` 的 `_config_signature`（`self.config.path.stat()`）。
  这两处本批仍然下移，是为了让同一文件里的"探测"与"统计"共用**一个**边界——否则下次有人
  把 `is_file` 塞进被计数的热点，就会静默漏计（本批不为它编造"修好了一个 3.14 bug"）。

**测试（先红后绿怎么取红）**

- **3.13 上无法把既有用例跑红**：改前后这五条断言都必须绿（判据不变）。所以"红"取的是
  **边界形状**：`tests/test_proactive_memory_concurrency.py::test_the_stat_seam_is_the_syscall_not_a_pathlib_private`
  把四种组合的命中数钉死（1 / **0** / 1 / 1）——那个 0 就是 3.14 上会漏计的证据。改前跑同
  一段代码得到的是 `Path.stat` 桩 + 3.14 形状 = 0（即"旧桩漏计"），改后新桩两种形状都 1。
- **绿**：十三个定向文件整体 **306 passed in 53.94s**（见 §三.1/§三.4）。
- 五个文件的耗时 A/B（同一台机器，旧桩 vs 新桩，各跑两轮）见 §二。

**仍未验证点**

- **没有 Python 3.14，不声称 3.14 已修**。本机交付的是"更稳的边界 + 3.13 证据"；3.14 的
  实现形态（`is_file` 直连 `os.stat`）属**引用 issue、未验证**。
- `os.stat` 桩的作用域比 `Path.stat` 宽（例如 Qt/pytest 内部 stat 也会经过它）。所有桩都
  按路径白名单/文件名过滤并转调真 `os.stat`，但没有专门验证"第三方库在这个窗口内 stat
  同路径"的极端情形。

### 1.6 既有断言改写/删除清单

**删除 0 处。改写 3 处（逐条说明）**，全部是"桩换了、判据没换"：

1. `tests/test_agent_link_dep_specs.py::test_safe_probes_swallow_permission_errors`：
   `monkeypatch.setattr(Path, "stat", boom)` → `monkeypatch.setattr(os, "stat", boom)`；
   docstring 补一段"为什么打在系统调用边界"。两条断言逐字未动。
2. `tests/test_proactive_memory_concurrency.py::_deny_target_stat`：函数体（`self` → `file`
   + `fspath` 比较）与两处 `monkeypatch.setattr` 目标改变；调用方断言逐字未动。
3. `tests/test_application_icon.py::test_shell_build_scripts_stay_syntactically_valid`：
   bash 解析入口换成 `_posix_bash()`；断言仍是 `returncode == 0`，只在失败消息里补上
   "解释器 + 返回码"（`127` 与语法错误 `2` 从此可分）。

另有 4 处**只加不改**（既有断言逐字保留，后面追加新断言或新用例）：
`test_agent_link.py`、`test_fps_permission.py`、`test_harness_launcher.py`、
`test_slot0_lifecycle.py`（新用例）、`test_proactive_memory_concurrency.py`（新用例）。

---

## 二、性能分析

**先说结论：零新增线程 / 零新增定时器 / 零新增网络、零新增子进程、零新增磁盘 IO。**
四条改的都是"已有的那一次调用怎么写"，没有多出任何周期性活动。

### 2.1 逐项实测数字（本机 Windows 11 / Py3.13.7 / PySide6 / offscreen，`.scratch/small-4/bench.py`）

| 项 | 指标 | 改前 | 改后 | 说明 |
|---|---|---|---|---|
| #409 | 一次"抬到前面" | **15.3 µs**（min 14.1，max 123.5） | **6.7 µs**（min 6.3，max 21.4） | `raise_()+activateWindow()` → `raise_()`；n=200，Qt offscreen。真机上 `activateWindow()` 还多一次 `SetForegroundWindow` 的尝试与一条 qWarning 的格式化 |
| #409 | 每次进程启动的告警条数 | 1（必现） | 0 | 用例断言（`requestActivate` 计数） |
| #407 | 解析一次 bash | `shutil.which("bash")` **2657.9 µs**（min 1812，max 6067） | `_posix_bash()` **201.2 µs**（min 119，max 660） | 前者要扫整个 PATH 并对每个候选 stat（本机 stat 很慢，见 #406 行）；后者先查 10 个固定候选路径，命中即返回。**只在跑测试时发生**（2 次/进程），产品运行期零调用 |
| #410 | 解码 104 KB 纯中文 UTF-8（最坏情形） | strict **119.1 µs** | replace **104.7 µs** | n=200×7；`errors=` 只在**出错字节**上跑，成功路径零增量（这行差异在噪声内） |
| #410 | 解码 86 KB 混合文本 | strict 62.7 µs | replace 62.8 µs | 同上，差异 0.2% |
| #410 | `locale.getpreferredencoding(False)` | — | **0.37 µs** | 控制台那 3 处取值成本；`harness_launcher` 的 2 处在调用点取，`fps_permission` 也是调用点 |
| #406 | 一次被桩包装的 `os.stat` | 原生 **82.6 µs** | 包装后 **83.6 µs** | +1.0 µs/+1.2%（一个 Python 帧 + 一次 `fspath` 比较）。本机 `os.stat` 本身贵是 Defender 实时扫描主导，不是本批引入 |
| #406 | 五个测试文件总时长（旧桩 vs 新桩，各 2 轮） | 27.90 / 26.33 s（90 passed） | 26.86 / 31.34 s（91 passed） | **区间重叠 ⇒ 落在噪声内**，只敢主张"没变慢"；第 91 条是本批新增的边界形状用例 |
| #410 守卫 | `test_text_mode_subprocesses_declare_an_encoding` | 首版整树 `ast.parse`：**5.25 s** | 加字面量预筛后：**1.85 s** | 同一文件里相邻的文本扫描守卫是 2.04 s，现在不再是最慢的一条 |

### 2.2 为什么这些数字不会在别处翻车

- #409 的那 8.6 µs 省在**每次 `--slot` 选中**上（一次进程一次），不影响帧率/tick。
  合成窗的 tick 驱动器、绘制、解码一行未改。
- #410 的两个档位都是"构造 `TextIOWrapper` 时多传两个字符串"，滚动解码路径不变；
  `errors="replace"` 只在坏字节上触发。
- #406 只在**测试**里加了一层包装，产品代码一行未改 ⇒ 运行期零开销。

---

## 三、实机运行记录

### 3.1 测试（全部 `QT_QPA_PLATFORM=offscreen`，`-p no:cacheprovider`，只跑定向文件）

| 批次 | 命令里的文件 | 结果 |
|---|---|---|
| 红轮 #409 | `tests/test_slot0_lifecycle.py::test_select_slot_raises_the_targets_window_without_requesting_activation` | **1 failed**（`requestActivate() … WindowDoesNotAcceptFocus`）→ 改后 `2 passed in 7.57s` |
| 红轮 #407 | 改前文件 + `PATH="/c/Windows/System32:$PATH"` | **2 failed, 2 warnings in 1.53s** → 改后同 PATH `2 passed in 2.95s` |
| 红轮 #410 | `tests/test_architecture.py::test_text_mode_subprocesses_declare_an_encoding` | **1 failed**（列出 8 处）→ 改后 `1 passed in 1.85s` |
| 批 1（#406/#407/#410 的测试文件） | `test_agent_link_dep_specs.py` `test_proactive_memory_concurrency.py` `test_file_eater.py` `test_background_service_gates.py` `test_fps_permission.py` `test_application_icon.py` | **151 passed in 33.32s** |
| 批 2（#409 相邻 + 架构守卫 + harness） | `test_slot0_lifecycle.py` `test_architecture.py` `test_harness_launcher.py` `test_overlay_window.py` `test_overlay_hardening.py` `test_overlay_host_layer_split.py` `test_overlay_spawn.py` | **154 passed in 29.34s** |
| 最终验收（13 文件一起） | 上面 13 个文件 | 见 §3.4（最后一次跑的原文） |

单测点名跑过的几条（原文）：`tests/test_slot0_lifecycle.py` 的焦点/生命周期两条
`2 passed`；`TestMissingDependencySpecs` `6 passed in 2.77s`；
`test_probe_failure_is_read_failure_and_never_an_empty_memory` +
`test_clear_reports_failure_when_probe_fails` `8 passed in 3.68s`；
`test_clear_proactive_memory_reports_failure_when_probe_fails` `1 passed in 6.01s`；
`tests/test_file_eater.py` 整个文件 `15 passed in 3.51s`；
`test_same_mtime_size_new_inode_is_not_suppressed` `1 passed in 5.16s`；
`tests/test_fps_permission.py` 整个文件 `33 passed in 2.75s`；
`tests/test_harness_launcher.py` 两条新用例 `2 passed, 36 deselected in 2.62s`；
`tests/test_proactive_memory_concurrency.py -k "stat_seam or probe_failure or clear_reports"` `11 passed`。

**没跑的**：全量 pytest（禁止）、`python -m pet`（禁止）。

### 3.2 ruff 与空白检查

```
$ ruff check pet/ tests/
All checks passed!
```

`git diff --check` 的等价执行（本树无 `.git`，不许做 git 写操作，所以用 `--no-index` 比
基线快照与当前文件）：

```
$ git diff --no-index --check .scratch/small-4-baseline/<path> <path>
17 个有基线的文件（16 个代码/测试 + docs/INDEX.md）全部 rc=1 且**零告警输出**
$ git diff --no-index --check /dev/null docs/PR-REPORT-4.5-SMALL-ISSUES-2026-10-31.md
rc=1，同样零告警（只有一条 LF→CRLF 的提示性 warning，属新建文件的行尾说明）
```

（有空白错误时 git 会打印 `path:line: trailing whitespace` 并以 3 退出；本机用一条故意带
行尾空格的临时文件验证过这条判据是活的。）

行尾形态：本批改过的 17 个既有文件全部是纯 CRLF（与改动前一致）；
`tests/test_architecture.py` 的追加块首版写成 LF（混合），已改回纯 CRLF（实测
`crlf=963, lf_only=0`）。新建的 PR 报告用 LF（与同日的 `PR-REPORT-ISSUE-406-408-*` 一致，
`docs/` 下 70 个 LF、233 个 CRLF 并存）。

### 3.3 编码与 stat 边界的现场取证

- `.scratch/small-4/encoding_evidence.txt`：`ACP/OEMCP/ConsoleOutputCP = 65001/65001/65001`、
  `io.text_encoding(None) == 'locale'`、node 输出字节 `6473…`（UTF-8）且 GBK 解码抛
  `UnicodeDecodeError … position 12`、powershell 输出按系统代码页解码正常。
- `.scratch/small-4/stat_seam_probe.py`：`Path.stat` 桩 vs `os.stat` 桩 × 两种探测形状
  = 1 / **0** / 1 / 1（§1.5 的表就是它的输出）。
- `.scratch/small-4/bench.py`：§二 的 µs 数字。

### 3.4 最后一次验收跑的原文

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider       tests/test_slot0_lifecycle.py tests/test_application_icon.py tests/test_architecture.py       tests/test_agent_link_dep_specs.py tests/test_proactive_memory_concurrency.py       tests/test_file_eater.py tests/test_background_service_gates.py tests/test_fps_permission.py       tests/test_harness_launcher.py tests/test_overlay_window.py tests/test_overlay_hardening.py       tests/test_overlay_host_layer_split.py tests/test_overlay_spawn.py
........................................................................ [ 23%]
........................................................................ [ 47%]
........................................................................ [ 70%]
........................................................................ [ 94%]
.................                                                        [100%]
306 passed in 53.94s
```

### 3.5 未做 / 已知边界（汇总）

1. 没有 3.14 解释器 ⇒ #406 不声称"3.14 已修"；#410 的 issue 现场（GBK）本机复现不出。
2. 没有真机截图、没有 `python -m pet` 实跑（禁止项），#409 的"用户可见"结论靠机制证据
   （Qt 本来就回绝）+ 告警计数用例。
3. 未跑全量 pytest；未做 git 提交/分支操作（禁止项）。
4. #409 的 `raise_()` 在 Windows topmost 带内的重排能力维持原样（不扩大改动面）。
5. 四条 issue 里只有 #409 有产品可观测变化（少一条告警），其余三条产品行为零变化。
