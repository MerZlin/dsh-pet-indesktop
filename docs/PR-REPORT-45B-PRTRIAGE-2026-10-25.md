# PR 分级评估（17 个 open PR 的本地事实评估）— 2026-10-25

**任务**：对除 #369 外的 16 个 open PR 做本地事实评估，给主线一个可直接执行的合并排序。**只产出报告，不改产品代码。**

**主交付物**：[`PR-TRIAGE-2026-10-25.md`](PR-TRIAGE-2026-10-25.md)（逐 PR 事实 + 总结表 + 排序 + 未验证清单）。本文件只交付三份证据。

---

## 一、修改文件说明

只新增 2 个 Markdown 文档，**未改任何产品代码、测试、配置**。

| 文件 | 改了什么 | 为什么 |
|---|---|---|
| `docs/PR-TRIAGE-2026-10-25.md` | 新增 324 行：16 个 PR 逐个事实段 + 总结表 + 4 批合并排序 + 未验证清单 + 复现命令 | 任务主交付物 |
| `docs/PR-REPORT-45B-PRTRIAGE-2026-10-25.md` | 新增 202 行（本文件）：三份证据 | `AGENTS.md` 的 Delivery evidence discipline |

`git diff --no-index --numstat /dev/null <file>`（两文件均为新增，故对 `/dev/null` 取真实行数）：

```
324  0  docs/PR-TRIAGE-2026-10-25.md
202  0  docs/PR-REPORT-45B-PRTRIAGE-2026-10-25.md
```

**未做**：没有改 `docs/INDEX.md`（任务明确要求由主线统一登记），没有改任何 `pet/`、`tests/`、`tools/` 文件，没有 `git commit`/`push`/`tag`，没有在 `/d/dsh-pet-wt-main` 里写入任何东西。

### 副作用清单（需要主线知道的两个）

1. **创建了 2 个工作树**：`D:/dsh-pet-wt-45b-prtriage`（本任务工作树，分支 `triage/45b-prtriage` @ `f999d77a`）和 `D:/dsh-pet-tmp-prtriage`（临时试合树，detached @ `f999d77a`，**已删除**）。
2. **创建并清理了 `refs/prtriage/pr-<n>` 共 16 个本地 ref**（`git fetch origin pull/<n>/head` 的落点，与共享对象库同源）。用完已 `git update-ref -d` 全部删除；未动任何人的分支、未碰 `origin/main`、`myfork/*`。

---

## 二、性能分析

### 结论先说

**运行时稳态开销 = 0。** 两个新增文件都是 Markdown 文档，不被任何 `pet/` 模块 import、不被 `packaging/` 打包、不在任何启动路径上；因此：

| 项目 | 新增量 | 依据 |
|---|---:|---|
| 新增系统调用 | 0 | 无 Python 代码被加载 |
| 新增线程 | 0 | 同上 |
| 新增网络 I/O | 0 | 同上 |
| 运行时磁盘读 | 0 | Markdown 不在 `MovieLibrary`／配置／素材库任何读取路径上 |
| 常驻内存增量 | 0 B | 从不进入进程地址空间 |

### 唯一真实可测的开销：`tests/test_pr_report_discipline.py` 的 glob 集合

该测试会 `glob` `docs/PR-REPORT-*.md` 并对每份报告做断言（第 3/4 条断言），所以新增 1 份报告 = 该测试多 1 组断言。这是**唯一**能被机器量到的增量，实测如下。

**基线（改动前，HEAD + 本任务未写入状态）**：`docs/PR-REPORT-*.md` = **156 个文件**，该测试 **301 passed**，连跑 3 次：

```
301 passed in 4.57s
301 passed in 4.09s
301 passed in 3.80s
```

**预测（改动后）**：157 个文件、**302** 个断言，其中 **1 条会红** —— 本报告在 `docs/INDEX.md` 里没有登记行（任务禁止我改 INDEX），而该测试第 4 条断言要求「文件名日期 ≥ 2026-09-22 的报告必须在 `docs/INDEX.md` 登记」。运行时增量应在噪声内（±0.3s 量级，受 Windows 文件系统缓存影响）。

**实测（改动后）**：`docs/PR-REPORT-*.md` = **157 个文件**，该测试 **302 passed / 1 failed**，连跑 3 次：

```
1 failed, 302 passed in 3.86s
1 failed, 302 passed in 3.70s
1 failed, 302 passed in 3.85s
```

**读法**：断言数 301 → 302（+1，与「多一份报告」精确对应）；**运行时长没有可分辨的增加**（基线 3.80–4.57s，改动后 3.70–3.86s，改动后反而落在基线区间低端 —— 说明这 ±0.5s 是 Windows 文件系统缓存噪声，不是本改动带来的成本）。红的那 1 条就是上面预测的 `test_report_is_registered_in_index[PR-REPORT-45B-PRTRIAGE-2026-10-25.md]`，原因是没有 INDEX 登记行。

### 这条红是已知且必然的，不是缺陷

`test_pr_report_discipline` 红是「报告已写、索引待登记」的必然中间态。约束冲突是明摆的：

- `AGENTS.md` 要求新报告必须在 `docs/INDEX.md` 登记；
- 本次任务明确「**不要**改 `docs/INDEX.md`（主线统一登记）」。

我选择遵守任务指令并**显式暴露**这条红，而不是偷偷改 INDEX 让它变绿。主线登记后这一条即转绿。

### 试合工作量本身的成本（不是本改动的开销，但对主线有用）

| 动作 | 实测耗时 |
|---|---:|
| `git fetch` 16 个 PR head（串行，含 42.6s 总墙钟） | 42.6 s |
| 单个 `git merge-tree`（只读冲突面） | ≈0.7 s |
| 单个 PR 真实 merge + 冲突解析 | 0.6–1.3 s |
| 聚焦测试最慢一例（#346，11 个文件 282 条） | 114.97 s |
| 聚焦测试最快一例（#363，32 条） | 3.44 s |
| 纯 HEAD 的 `tests/test_architecture.py` | 4.58 s |

---

## 三、实机运行记录

全部在**本机真实环境**（Windows，Python 3.13.7 / pytest 9.1.0 / ruff 0.16.6 / Git 2.45.1），`QT_QPA_PLATFORM=offscreen`，一律带 `-p no:cacheprovider`。**没有跑裸全量 pytest**（任务禁止）。

### 3.1 前置核对

```bash
$ git -C ... rev-list --left-right --count origin/main...HEAD
0       296                     # 本地 main 领先 origin/main 296 个提交
$ git rev-parse --short HEAD
f999d77a
```

16 个 PR 的 head SHA 与 `gh pr view --json headRefOid` **逐一相同**（`refs/prtriage/pr-<n>` 与 `e87371b6 / 8b2444d1 / b4fc4882 / 05d89c80 / eec186fa / 335f317c / b9e1346b / e1ad1133 / f3e3205f / 8b7b92cb / 2149c29d / fbbf07b6 / 1769a780 / c6faf869 / c6519817 / 82a3ab89`）。本地试合用的就是 GitHub 上那个提交。

### 3.2 冲突面（`git merge-tree --write-tree`，只读）

16 个 PR **全部**与本地 HEAD 冲突。扣掉机械追加的 `docs/INDEX.md` 之后：

```
PR-372: other=(pet/app.py)
PR-371: other=(docs/SETTINGS-CHANGE-GATES.md pet/config.py tests/test_architecture.py)
PR-355: other=(docs/PR-REPORT-PEAK-PROBE-2026-10-23.md pet/music/detect.py tests/test_music_peak_probe.py)
PR-363: INDEX-ONLY
PR-351: other=(pet/harness_launcher.py)
PR-346: INDEX-ONLY
PR-326: other=(docs/SETTINGS-CHANGE-GATES.md pet/music/now_playing.py tests/test_architecture.py tests/test_config_schema.py)
PR-341: other=(pet/context_menus/menu_styles/modern.py)
PR-299: other=(docs/DSH-BRIDGE-PET-EVENT-CONTRACT-2026-09-02.md)
PR-298: other=(tests/test_hermes_pet_bridge.py)
PR-270: other=(pet/config.py pet/modern_settings_dialog.py pet/overlay_shell.py pet/platform_win.py pet/screen_capture/ocr.py pet/sprite_behavior.py tests/test_architecture.py)
PR-265: other=(pet/app.py)
PR-245: other=(...16 files...)   # overlay_shell 6 块 / overlay_window 5 块
PR-236: INDEX-ONLY
PR-232: other=(...11 files...)   # config.py 3 块 / __main__.py 2 块
PR-156: other=(pet/chat/ai_settings_page.py pet/config.py pet/vision.py requirements.txt scripts/build_linux.sh scripts/build_macos.sh)
```

### 3.3 六个试合 PR 的真实测试结果（红 → 绿 / 红）

| PR | 合并态 | 聚焦测试结果 |
|---|---|---|
| **#346** | 仅 `docs/INDEX.md` 冲突，并集解决 | `282 passed in 114.97s` |
| **#346** 补测架构门禁 | 同一合并态 | `1 failed, 20 passed in 4.55s` — `app.py: 4990 > 4988` |
| **#363** | 仅 `docs/INDEX.md` 冲突，并集解决（3 行） | `32 passed in 3.44s` |
| **#372** | 解析：`app.py` 保留 HEAD 的 3 行转发 + 接线行移植进 `window_wiring.py` | `141 passed in 26.57s` |
| **#372** 架构门禁 | 同上 | `1 failed, 20 passed in 4.48s` — `app.py: 5002 > 4988` |
| **#371** | 解析：`config.py` 两键并集、预算采纳 HEAD 的 2690、两份 docs 并集 | `188 passed, 1 failed in 86.51s` — `overlay_shell.py: 6800 > 6784` |
| **#351** | 解析：`harness_launcher.py` docstring 两段都留 | `47 passed in 3.24s` |
| **#355** | 未合（已落地） | HEAD 上 `66 passed in 4.83s` |

**纯 HEAD 基线对照（证明上面的红是 PR 引入的，不是树本身红）**：

```bash
$ QT_QPA_PLATFORM=offscreen python -m pytest -p no:cacheprovider -q tests/test_architecture.py
.....................                                    [100%]
21 passed in 4.58s
$ wc -l pet/app.py pet/overlay_shell.py pet/modern_settings_dialog.py pet/chat/widgets.py
 4987 pet/app.py              # 预算 4988，余量 1
 6781 pet/overlay_shell.py    # 预算 6784，余量 3
 2680 pet/modern_settings_dialog.py  # 预算 2690，余量 10
 2567 pet/chat/widgets.py     # 预算 2787，余量 220
```

### 3.4 「已落地」的机器证据

```bash
$ git cherry HEAD refs/prtriage/pr-355
- 596842af...            # '-' = 等价补丁已在上游；#355 唯一提交
$ git log --oneline -3 -- pet/music/detect.py
ca49906e fix(music): 唱歌门峰值探针合流 + 复审修复 COM 接口跨公寓复用
596842af fix: 唱歌门峰值采样挪到后台探针（修 tick 250ms 长帧）   # 与 #355 提交信息逐字相同
$ git diff HEAD refs/prtriage/pr-355 --numstat -- pet/music/detect.py tests/test_music_peak_probe.py
19      74      pet/music/detect.py            # HEAD 比 PR 多 55 行的修复
0       179     tests/test_music_peak_probe.py # HEAD 比 PR 多 179 行测试
```

#298：6 个文件里 4 个与 HEAD 逐字节相同（`git diff --quiet HEAD refs/prtriage/pr-298 -- <f>` 返回 0），唯一测试差异是 1 行 import（PR `pet.dsh_state` / HEAD `pet.agent_link.dsh_state`）；落地提交 `022828f9 ... (#306)`。

#341：HEAD `pet/context_menus/menu_styles/modern.py:96` 含注释「（根因分析致谢社区 PR #341 @nolocus）」，且已实现根因修复 `setWindowFlag(Qt.WindowType.FramelessWindowHint, True)`；该 PR 自身 `git show --name-only` **不含任何 `tests/` 文件**。

### 3.5 静态检查（任务要求）

```bash
$ python -m ruff check pet tests tools
All checks passed!          # exit=0
```

### 3.6 报告纪律测试（预测 → 实测）

```bash
$ QT_QPA_PLATFORM=offscreen python -m pytest -p no:cacheprovider -q tests/test_pr_report_discipline.py
FAILED tests/test_pr_report_discipline.py::test_report_is_registered_in_index[PR-REPORT-45B-PRTRIAGE-2026-10-25.md]
1 failed, 302 passed in 3.86s        # 改动前：301 passed in 3.80-4.57s
```

**这一条红是预期的、已知的**：本报告没有在 `docs/INDEX.md` 登记，因为任务明确要求「不要改 `docs/INDEX.md`（主线统一登记）」。主线登记一行后即转绿。详见 §二。

---

## 四、未验证清单（不得当作已验证）

1. **`#326 / #270 / #245 / #232 / #156` 的聚焦测试一条都没跑** —— 它们的冲突未解，没有可跑的合并态。报告表里写的是「未跑」。
2. **`#265 / #299 / #298 / #341` 没有合并态测试**。`#298`/`#341` 的判定依据是文件逐字节比对与 HEAD 既有实现，不是测试。
3. **CI 红灯全部未复现**：`#363`（ubuntu）、`#351`/`#346`（windows）、`#341`（4 平台）在本地对应测试都是绿的。我没读 CI 日志，所以「本地绿」**不能**推断 CI 会绿。
4. **`#299` 的 Android/JS 侧完全未验**（无 Android 工具链、`lan-stream.js` 需 node 与真实局域网）。
5. **`#363` 的 `docs/images/ai-upscale-2x-preview.png` 未比对内容**（二进制，numstat 显示 `0 0`）。
6. **没有任何一个 PR 做过真实桌面环境的用户可见行为验证**（全部 offscreen）。`#341` 的菜单四角、`#265` 的控制台窗口这类「肉眼才能确认」的能力，本地一律未验。
7. **未跑全量 pytest**（任务禁止）。因此「合进来会不会打破别的测试族」只在 6 个试合 PR 的聚焦范围里答过。
