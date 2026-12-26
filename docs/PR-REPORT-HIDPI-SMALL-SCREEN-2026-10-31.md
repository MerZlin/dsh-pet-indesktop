# 高 DPI 专项：小屏笔记本的输入区（A1）+ 分数 DPR 的 1px 描边（B1）（2026-10-31）

- 工作树：`D:/dsh-pet-wt-pipe`（本树 `pet/assistant/panel.py` 由本批独占）
- 取证基线：`.scratch/assistant-45-completion/hidpi-2026-10-31/HIDPI-BASELINE-2026-10-31.md`
  （27 张截图 + 问题清单，A1 是算术、B1 是像素剖面）
- 本批产物：`.scratch/hidpi-small-screen-2026-10-31/`（探针 3 个 + 截图 90 张 + 读数 5 份）
- 零新增偏好键、零设置项、零布局动画、零阴影、零新定时器/线程

一句话：**A1 修了**——窗口的最小高度与首开尺寸不再按 100% 大屏写死，而是按"这块屏还剩
多少逻辑空间"夹一次；屏幕够大时**一个像素都不改**（三种 DPR × 5 个状态的截图与改动前
**逐字节相同**）。**B1 不改，只登记**——三条候选修法都被实测否掉了（`1.5px` 在 Qt 6.11
里等于 **2 逻辑像素**；线色加深在 125% 反而把 100% 弄难看；自绘件的设备像素对齐够不到
QSS 画的边框）。

---

## 修改文件说明

本树**不是 git 仓库**（`ls -d .git` 无输出）。行数的算法：`theme.py` 与主树同名文件
`diff -u` 只有本批那两段（+46 / −0）；`panel.py` **不能**用主树当基线——主树那一份被
别的批次改过（`BUSY_NEW_SESSION_REASON`、`_handle_remember` 的签名都与本树不同），
`wt-cpu` 也不同，所以改用**反向重建**：把本批那两段从当前文件里摘掉得到 7008 行的基线
（`.scratch/hidpi-small-screen-2026-10-31/panel-before.py`，行数与开工前 `wc -l` 读数一致），
再 `diff -u` 数出 **+34 / −2**。

| 文件（绝对路径） | 性质 | 增/删 | 行数 |
|---|---|---:|---|
| `D:/dsh-pet-wt-pipe/pet/assistant/theme.py` | 新增「屏幕适配（A1）」一节 + `WINDOW_MINIMUM` 注释 | **+46 / −0** | 354 → 400 |
| `D:/dsh-pet-wt-pipe/pet/assistant/panel.py` | 新增 `workspace_logical_size()`（+25）+ 开窗两行改接线（+9 / −2） | **+34 / −2**（净 +32） | 7008 → 7040 |
| `D:/dsh-pet-wt-pipe/tests/test_assistant_hidpi_small_screen.py` | **新增**（14 条） | +362 / −0 | 0 → 362 |
| `D:/dsh-pet-wt-pipe/docs/PR-REPORT-HIDPI-SMALL-SCREEN-2026-10-31.md` | 本报告 | 新增 | — |
| `D:/dsh-pet-wt-pipe/docs/INDEX.md` | 「PR 报告存档」登记一行 | +1 / −0 | — |

**一行未改**（任务列出的允许清单里剩下的文件都是"可以改但不需要"）：
`pet/assistant/assistant_styles.qss`（B1 的结论是不改）、`pet/assistant/chrome.py`、
`pet/assistant/settings.py`、`pet/assistant/task_log.py`、
`tests/test_assistant_visual_tokens.py`、`tests/test_assistant_settings.py`、
`tests/test_assistant_s6.py`、`tests/test_assistant_panel.py`。禁改的
`pet/chat/**`、`pet/overlay_shell.py`、`pet/window.py`、`pet/app.py`、
`pet/chat/widgets.py`、`pet/modern_settings_dialog.py`、`tests/test_architecture.py`、
`tests/test_perf_guards.py` 一律未碰。

### 1.1 A1：`pet/assistant/theme.py`（+46 / −0）

| 位置 | 改了什么 | 为什么 |
|---|---|---|
| `WINDOW_MINIMUM` 上的 7 行注释 | 写明它是**设计下限**（860 保内容列 = 760 + 2×24 轴 + 24 外壳；580 保 100% 档观感），并写明它在小屏上不成立 | 常量本身**没改**。改它会让「够用的屏上也缩窗」，而 100% 档的观感是既有契约 |
| 新增 `_as_pair()`（4 行） | `QSize` 与 `(宽, 高)` 都能读 | `QScreen.availableGeometry()` 给的是 `QSize`，测试与调用方给元组；少一层转换就少一处约定 |
| 新增 `fit_window_to_workspace(preferred, minimum, workspace)`（19 行 + docstring） | 纯函数：高度两边都夹（`min(设计下限, 工作区高)` / `min(首开高, 工作区高)`）；宽度**只在工作区放得下最小宽时**才夹首开宽；`workspace=None` 原样返回 | 这是"可压缩路径"的全部算术。放成纯函数才能在没有屏幕的环境里证伪/证实（14 条用例里有 5 条直接打它） |

高度与宽度的处理**不对称**，理由写在 docstring 里，也在这里复述一遍：

- **高度**是小屏笔记本真正撑不住的那一维（1366×768 @150% 只剩 512 高，比设计下限少 68px）。
- **宽度**最小 860 在 1366×768 @125%/150% 的逻辑宽（1093 / 911）里都放得下，所以最小宽
  从不上调也不下调；只有"这块屏连 860 都放不下"（<860 逻辑宽，例如 1280×720 @150% = 853）
  时宽度一律不动 —— 那时夹了也放不下内容列，**如实登记为未覆盖**，而不是假装处理了。

### 1.2 A1：`pet/assistant/panel.py`（净 +32：新增 34 / 替换 2）

| 位置 | 改了什么 | 为什么 |
|---|---|---|
| 新模块函数 `workspace_logical_size(widget)`（第 342–364 行，23 行 + 2 空行） | 读 `widget.screen().availableGeometry()`（**这块屏**，已扣任务栏），异常/取不到一律 `None` | 无边框面板跟随父窗口或上次位置，多屏下"主屏"是错的那个；屏幕查询失败不该拦住面板 |
| `__init__` 开窗两行（第 707–715 行） | `setMinimumSize(*WINDOW_MINIMUM)` / `resize(*WINDOW_SIZE)` → 先 `fit_window_to_workspace(..., workspace_logical_size(self))` 再落值 | 原来这两行是无条件的：不管屏幕多大都按 860×580 / 940×680 开窗 |

`panel.py` 现 **7040 行**（任务记的 7068 是上一批的读数；本批在它上面净 +32）。
没有新增属性、没有新增信号、没有动布局层级——**只改了"开窗要多大多小"这一件事**，
压下去的空间全部由既有的滚动区吸收：

- 消息区 `assistant-conversation` / 空态 `assistant-empty-scroll` 本来就是 `QScrollArea`；
- 设置页与任务记录页正文 `assistant-page-scroll` 本来就是 `QScrollArea`，页脚
  （保存 / 撤销改动）在滚动区**之外**、贴页底，所以 512 里它照样看得见（截图在 §3.2）。

### 1.3 新增测试：`tests/test_assistant_hidpi_small_screen.py`（362 行 / 14 条）

| # | 用例 | 钉的是什么 |
|---|---|---|
| 1 | `test_a_tight_workspace_shrinks_the_minimum_height_and_the_opening_size` | 911×512 → `minimum=(860,512)`、`size=(911,512)` |
| 2 | `test_the_125_percent_workspace_only_shaves_the_two_pixels_it_must` | 1093×582 → 最小高**保持 580**（只收首开高） |
| 3 | `test_a_roomy_workspace_keeps_the_design_floor_untouched` | 2560×1392 / 1920×1040 / 1536×832 → 一位不动 |
| 4 | `test_without_a_workspace_nothing_is_clamped` | 屏幕查不到 → 原设计尺寸，不抛 |
| 5 | `test_a_workspace_narrower_than_the_minimum_width_keeps_the_widths` | 800×800 → 宽度不动（= 未覆盖档 + offscreen 测试屏的事实） |
| 6 | `test_the_panel_takes_its_minimum_from_the_workspace` | 真面板：`minimumHeight()==512`、窗口真的是 512 高 |
| 7 | `test_the_default_screen_keeps_the_580_floor` | 够用的屏 → `minimumSize()==(860,580)`、`size()==(940,680)` |
| 8 | `test_the_composer_is_fully_visible_in_a_512_logical_workspace` | **A1 验收**：输入区完整在壳里/窗里、输入框与发送键高度与 940×680 档**逐像素相同**、能打字能发 |
| 9 | `test_the_settings_page_scrolls_instead_of_growing_the_window` | 页脚在窗内、滚动区可滚到底、滚到底后最后一行真的进视口；512→680 时**内容自然高度不变**、滚动余量变小 |
| 10 | `test_the_task_log_page_scrolls_in_a_512_logical_workspace` | 页头/返回对话/抽屉/刷新都在窗内、行高令牌 44 不变 |
| 11 | `test_the_compressible_path_does_not_shrink_any_row_or_font` | 输入区 52、细头 56、页头 56、输入字号 14px、Tab 可达性——**一个都没缩** |
| 12 | `test_qss_rounds_a_fractional_border_width_to_whole_logical_pixels` | B1 判决：0.8/1.25px→1 逻辑像素、**1.5px→2**、2px→2 |
| 13 | `test_a_1_5px_hairline_would_be_the_same_as_a_2px_one` | `1.5px` 与 `2px` 的 `contentsRect()` 完全相等 |
| 14 | `test_the_border_token_family_is_unchanged_by_this_batch` | B1 是"不改"：`BORDER`/`BORDER_SOFT`/`BORDER_STRONG`/`WINDOW_FRAME` 一字未动 |

### 1.4 既有断言：改写 0 处、删除 0 处

**本批没有改任何既有断言，也没有删任何既有断言。** 这是设计约束的结果，不是巧合：

`tests/test_assistant_panel.py:1133` 里有 `panel.minimumSize().height() == 580`。
它和本批的目标（小屏上必须能压到 512）看上去对立，但两者都对——**因为最小尺寸是
"够用的屏上 580，够不上的屏上就跟屏幕一样高"**，而不是"要么 580、要么降到底"。
把 `WINDOW_MINIMUM` 直接改成 480 也能修 A1，但那会让这条断言变红，而
`tests/test_assistant_panel.py` 不在本批允许修改的文件清单里；更要紧的是，那样做等于
**在 100% 大屏上也改动观感契约**，与本批对 B1 用的同一把尺子（"别为了修分数 DPR 把 100%
弄难看"）自相矛盾。

| 关注点 | 原文（未改） | 本批的做法 | 理由 |
|---|---|---|---|
| 最小尺寸 | `panel.minimumSize().height() == 580`（`test_assistant_panel.py:1133`） | 一个字没改；另加用例 7 显式钉住"够用的屏仍是 580" | 设计下限保住，只在放不下时才收 |
| 首开尺寸 | `panel.size().height() == 680`（同函数） | 一个字没改 | 2560×1440 / 1080p / offscreen 800×800 三档都放得下 680 |
| 三档几何 | `(940,680) / (860,580) / (1200,800)` 系列断言（s6、panel 多处） | 一个字没改；311 条全绿 | 见 §3.1 的 325 passed |
| 令牌 | `test_assistant_visual_tokens.py` 44 条 | 一个字没改 | B1 不改，令牌自然不动 |

### 1.5 先红后绿（红输出存档）

红（改动前，`.scratch/hidpi-small-screen-2026-10-31/red-before.txt`）：

```
FFFFFFFFFFF...                                                           [100%]
AttributeError: module 'pet.assistant.theme' has no attribute 'fit_window_to_workspace'
AttributeError: <module 'pet.assistant.panel' from '...\panel.py'> has no attribute 'workspace_logical_size'
FAILED tests/test_assistant_hidpi_small_screen.py::test_a_tight_workspace_shrinks_the_minimum_height_and_the_opening_size
...（共 11 条）
11 failed, 3 passed in 2.39s
```

**诚实说明**：那 3 条"一上来就绿"的是 B1 的 12–14 条——它们钉的是 **Qt 6.11 的既有行为**
（QSS 小数边框取整、令牌未动），不是本批新增的行为，所以本来就没有"先红"可言。
B1 的纪律用"先写预测、再逐条对实测"代替（预测写在
`.scratch/hidpi-small-screen-2026-10-31/b1-border-probe.py` 的 docstring 里，
两条与实测不符的地方在 §2-B1 标出）。

绿（改动后）：

```
..............                                                           [100%]
14 passed in 3.65s
```

---

## 性能分析

三档读数来自 `.scratch/hidpi-small-screen-2026-10-31/a1-perf.py`（n 见下，
Windows 11 / PySide6 6.11.2 / PyQt 无关 / Python 3.13.7，本机 2560×1440 @100%）：

### 2.1 新增路径的实测成本

| 项 | n | offscreen 中位 | windows 中位 |
|---|---:|---:|---:|
| `workspace_logical_size(panel)`（一次屏幕查询） | 300 | **0.0024 ms** | **0.0029 ms** |
| `fit_window_to_workspace(2560×1392)`（纯算术） | 3000 | 0.0016 ms | 0.0020 ms |
| `fit_window_to_workspace(911×512)` | 3000 | 0.0016 ms | 0.0020 ms |

合计 **≈0.005 ms / 次开窗**（一次 `QScreen.availableGeometry()` + 一次整数比较）。
触发频率：**每个面板实例一次**（`AssistantPanel.__init__` 里那一行），不是每帧、不是
每次 resize。稳态（开窗之后）**一次都不再算**——本批没有加定时器、信号或 `resizeEvent` 钩子。

### 2.2 面板构造耗时没有退化

同一个进程里各构造 10 次（`n=10`，中位）：

| 模式 | offscreen | windows |
|---|---:|---:|
| 改动前行为（seam→None，完全不夹） | 33.20 ms | 38.01 ms |
| 现在（seam→真实屏幕 2560×1392） | **32.25 ms** | **40.09 ms** |
| 现在（seam→911×512，小屏模拟） | 34.34 ms | 38.67 ms |

三档之间的差（−0.95 … +2.08 ms）与同模式内的抖动同量级，而新增路径本身只有
0.005 ms ⇒ **构造耗时在噪声内，无退化**。（`test_assistant_s6.py` 里那条 45 ms 构造
闸门在本批验收里照样绿，见 §3.1。）

### 2.3 有无新的系统调用 / 网络 / 磁盘 / 线程 / 内存

- **网络 / 磁盘 / 线程：零**。`QScreen.availableGeometry()` 是 Qt 已缓存的屏幕描述，
  本批实测 2.4–2.9 µs（若它每次真去打 OS 的工作区查询，这个数字会高一个量级）。
- **内存**：零新增容器、零缓存的位图/几何；`fit_window_to_workspace` 只返回两个
  2 元组。
- **系统调用**：无显式调用；`availableGeometry()` 在 Windows 上读的是 Qt 插件启动时
  建好的屏幕表（同一进程内 300 次查询中位 2.9 µs 即为证据）。

### 2.4 布局侧：压下去的高度是谁吃掉的

小屏模拟（911×512）下窗口从 580 → 512，少 **68 逻辑像素**。实测分配（
`shots-a1/facts-*.json`，"before / after"两列的 `composer`、`page_scroll` 几何）：

| 位置 | before（窗 580） | after（窗 512） | 差 |
|---|---:|---:|---:|
| 输入区底边（对话页·有消息） | 551 | 483 | −68（整体上移，高度仍 52） |
| 设置页滚动区 | ~ 389 | 321 | −68（内容自然高不变，滚动余量 385 → 453） |
| 任务记录页滚动区 | ~ 442 | 374 | −68 |

也就是说 **68px 全部由滚动区吸收**，一行的像素高度、字号、页头高度都没动
（用例 11 把这条变成断言）。

---

## 实机运行记录

**必须先读的诚实边界**：本机主屏 **2560×1440 @100%**，**做不到**真实的
1366×768 @150%。所以 A1 的验收是
**"算术推导 + 逻辑尺寸验证"**，**不是真机小屏验证**：屏幕有多大这件事在本机是把
`pet.assistant.panel.workspace_logical_size` 这条接缝钉成 911×512 来模拟的，
**布局、开窗尺寸、滚动区走的都是产品真代码**，只有"这块屏剩多少"这一条输入是模拟值。
真机小屏（1366×768 @125%/150% 的笔记本）上的窗口吸附、任务栏高度、字体回退，
本批与本机基线一样**无法区分**。

### 3.1 验收命令（真实输出关键行）

```
$ cd /d/dsh-pet-wt-pipe
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_visual_tokens.py tests/test_assistant_settings.py \
    tests/test_assistant_s6.py tests/test_assistant_panel.py \
    tests/test_assistant_hidpi_small_screen.py
325 passed in 65.07s (0:01:05)

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_architecture.py
21 passed in 4.92s

$ python -m ruff check pet/assistant/theme.py pet/assistant/panel.py \
    tests/test_assistant_hidpi_small_screen.py
All checks passed!

# 产品自带截图探针（未修改）在本批之后仍然跑得通：13 个状态 × 940×680 全出图
$ QT_QPA_PLATFORM=windows python tools/assistant_ui_shot.py \
    .scratch/hidpi-small-screen-2026-10-31/reshot-940x680 940x680
PNG 13/13 张，缺失 0 项，耗时 24.5s

# 报告纪律（新文档入场规则：三节必备标题 + INDEX 登记）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_pr_report_discipline.py
433 passed in 5.45s
```

`WINDOW_MINIMUM` 改动前后的 `minimumHeight()` 读数（同一份探针，windows 平台，
`.scratch/hidpi-small-screen-2026-10-31/shots-a1/facts-*.json`）：

| 场景 | 改动前（seam→None = 旧行为） | 改动后（seam→911×512） |
|---|---:|---:|
| 本机真实屏幕（2560×1392） | `minimumHeight()=580`、`size=940×680` | **`580`、`940×680`（不变）** |
| offscreen 测试屏（800×800） | 580 / 940×680 | **580 / 940×680（不变）** |
| 小屏工作区 911×512 | 580 / **911×580**（比屏幕高 68px） | **512 / 911×512**（正好装下） |
| 小屏工作区 1093×582（125%） | 580 / 1093×580 | **580 / 1093×582** |

> 常量本身**没有变**（仍是 860×580）。变的是"落到窗口上的最小尺寸"：
> 够用的屏上 580，装不下的屏上等于屏幕可用高。任务书要求给"`WINDOW_MINIMUM`
> 改动前后的读数"，这里给的是**生效读数**；为什么不动常量见 §1.4。

### 3.2 三档 DPI × 小屏模拟截图（`QT_QPA_PLATFORM=windows`，90 张 PNG，其中 18 张逐张看过）

命令（一档一进程，Qt 只在启动时读 `QT_SCALE_FACTOR`）：

```
$ QT_QPA_PLATFORM=windows                        python .scratch/hidpi-small-screen-2026-10-31/a1-shots.py native
$ QT_QPA_PLATFORM=windows QT_SCALE_FACTOR=1.25   python .scratch/hidpi-small-screen-2026-10-31/a1-shots.py s125
$ QT_QPA_PLATFORM=windows QT_SCALE_FACTOR=1.5    python .scratch/hidpi-small-screen-2026-10-31/a1-shots.py s150
```

每档 5 个状态 × 3 种模式（before / after / roomy），每个状态另存一张
`*-onscreen.png` = **只保留落在 512 逻辑高工作区里的那部分**（= 小屏笔记本上用户
真正看得到的画面）。

| 档 | DPR | 真实可用逻辑区 | 模拟工作区 | PNG 尺寸（after） |
|---|---:|---|---|---|
| `native` | 1.00 | 2560×1392 | 911×512 | 911×512 |
| `s125` | 1.25 | 2048×1114 | 911×512 | 1139×640 |
| `s150` | 1.50 | 1707×928 | 911×512 | 1367×768 |

**逐张看过的结论**（15 张 `*-after-onscreen.png` **全部**看过：3 档 × 5 个状态；
另看 3 张 `*-before-onscreen.png` 作对照：100% 与 150% 的对话·一轮、125% 的设置页滚到底）：

| 状态 | before（旧行为，截到 512 高） | after（512 里） |
|---|---|---|
| 对话·空态 | 输入区**在**（空态把输入区抬起来了，`composer bottom 466 ≤ 512`） | 在，欢迎块 + 3 条意图行 + 输入区 |
| 对话·一轮（有代码块） | **输入区被推出屏幕**：只露出输入框上沿一条圆角（`composer bottom 551 > 512`） | 输入框 + 附件键 + 发送键 + 右下 resize 角**全部可见**，placeholder「交给肥鱼做点什么？」正常 |
| 设置页 | 页脚「保存 / 撤销改动」**被推出屏幕**（512 截到的是滚动区中部） | 页头「助手设置 / 返回对话」+ 正文滚动条 + **页脚两个按钮都在**；滚到底能到「高级」 |
| 任务记录页 | 页脚/列表底部被切 | 页头「任务记录 / 返回对话」+ 副标题 + 「刷新」+ 行（`10:23 … 26ms`）都可见，行高 44 未变 |

三档之间的**逻辑几何逐项相同**（与基线 §1 的结论一致：px 令牌布局与 DPR 无关），
差别只有光栅：125%/150% 那两张字更清晰、1px 描边更宽（= B1，见下）。

**"100% 档不许被弄难看"的机器证据**：把 seam 钉到**本机真实工作区**（2560×1392）跑
第三种模式 `roomy`，与改动前（seam→None）的同一状态截图做 **md5 逐字节比对**：

```
native empty   before-vs-roomy IDENTICAL      s125 empty   before-vs-roomy IDENTICAL
native turn    before-vs-roomy IDENTICAL      s125 turn    before-vs-roomy IDENTICAL
native settings before-vs-roomy IDENTICAL     ...（三档 × 5 状态 = 15/15 全 IDENTICAL）
native settings-bottom / tasklog …            s150 全 5 状态 全部 IDENTICAL
```

⇒ 够用的屏上本批的输出与改动前**逐字节相同**（不是"看起来差不多"）。

### 3.3 B1：三条候选修法为什么都不走（实测，`b1-borders-2026-10-31.txt`）

探针：`.scratch/hidpi-small-screen-2026-10-31/b1-border-probe.py`（`QFrame` +
`border: Npx solid #DFE3EA`，两种对齐各一行，抓 `grab()` 后读左描边那一行的物理像素游程）。
三档各跑一次，读数如下（`inset` = `contentsRect()` 左内缩 = 这条声明吃掉几**逻辑**像素）：

| 声明 | inset @100% | inset @125% | inset @150% | 100% 物理游程 | 125% 物理游程 | 150% 物理游程 |
|---|---:|---:|---:|---|---|---|
| `1px` | 1 | 1 | 1 | `#dfe3ea`×1 | `#e7eaef`×1（偶对齐）/ `#dfe3ea`×1（奇对齐） | `#dfe3ea`,`#eff1f5` |
| `0.8px` | 1 | 1 | 1 | `#dfe3ea`×1 | `#dfe3ea`+`#f7f8fa` | `#dfe3ea`,`#eff1f5` |
| `1.25px` | 1 | 1 | 1 | `#dfe3ea`×1 | `#e7eaef`×1 | `#dfe3ea`,`#eff1f5` |
| **`1.5px`** | **2** | **2** | **2** | **`#dfe3ea`×2** | `#dfe3ea`×2+`#eff1f5` | **`#dfe3ea`×3** |
| `2px` | 2 | 2 | 2 | `#dfe3ea`×2 | `#dfe3ea`×2 | `#dfe3ea`×3 |

**预测 → 实测的两处修正**（诚实记录）：

1. 预测 P1 说"小数宽度要么被截断成 1、要么整条声明被拒"。实测**都不是**：Qt 用
   `qRound` 取到最近的整数逻辑像素（0.8→1、1.25→1、**1.5→2**），声明被接受、
   布局按整数算；而光栅化那一层仍能看出 0.8 与 1.0 的差别（125% 档 1px 是 25% 覆盖的
   单列、0.8px 是"满格 + 一丝"）。所以"1.5px 能落在半像素之外"这个前提**不成立**。
2. 预测 P3 说"125% 必然两行淡色"。实测要看**对齐**：同一份 `1px`，奇对齐是**单列精确色**
   （`#dfe3ea`）、偶对齐是**25% 覆盖的单列淡色**（`#e7eaef`）。基线里看到的"两行淡色"
   是它们那个坐标下的相位。

三条候选修法的判决：

| 方案 | 实测判决 | 结论 |
|---|---|---|
| ① 线色加深一档 | 125% 档同一份声明在两种对齐下覆盖率差 **4 倍**（`#e7eaef` = 25% vs `#dfe3ea` = 100%）。为了让淡的那一半看起来跟今天一样，得把 alpha 提到约 4 倍 ⇒ 精确对齐的那一半会变成 FAIL 色附近的深线 | **否**：修不好两档，还把 100% 弄难看 |
| ② 细线改 1.5px | `1.5px` 的 `contentsRect()` 内缩是 **2**（与 `2px` 完全相同，三档一致）⇒ 100% 档细线从 1 物理像素变 **2 物理像素**，150% 变 **3** | **否**：不是"更细"，是"更粗"，且 100% 可测变化 |
| ③ 自绘件按 `1/dpr` 对齐设备像素 | 只能用在 Python 画的控件上。基线点名的三处（代码块左边框、ask 选项按钮、窗口外框）全由 `QStyleSheetStyle` 绘制，够不到；唯一的自绘件 `PetAvatar` 的圆描边被基线 §4 判为**假象**（不是缺陷） | **否**：没有可修的对象 |
| （隐含选项）按 DPR 换线色 | 变形逻辑需要在 Python 里按 DPR 重设每个控件的样式表（9 个表面 × 重新 polish），而覆盖率由**对齐**决定、不由 DPR 决定（同上 4 倍差）⇒ 按 DPR 配一支颜色仍然会对一半的控件错 | **否** |

⇒ **B1 不改，只登记**。三支令牌（`BORDER` / `BORDER_SOFT` / `BORDER_STRONG`）与
`WINDOW_FRAME=1` 一字未动，用例 14 把这条钉住。

### 3.4 已知残留 / 别的批次可能踩到的冲突点

1. **宽度**：1366×768 @150% 的逻辑宽是 911，首开宽 940 会被夹到 911（这一步已做）；
   但 **<860 逻辑宽**的屏（1280×720 @150% = 853、以及 offscreen 测试屏 800）**本批不处理**
   ——窗口会比屏幕宽。真要修得重算内容列预算（760 列 + 2×24 轴 + 24 外壳 = 832），
   属另一批。
2. **`tests/test_assistant_panel.py:1133` 的 `minimumSize().height() == 580`** 是一条
   "够用的屏上"断言。谁若把 `WINDOW_MINIMUM` 直接调小（而不是像本批这样按屏幕夹），
   这条会红，而它**不在本批的允许修改清单里** —— 请先确认那条断言该不该改，再动手。
3. **`theme.WINDOW_MINIMUM` 的语义变了**（从"所有屏上的最小尺寸"变成"够用的屏上的
   设计下限"）。其它批次若直接拿它算几何（例如"窗口最小高 580 ⇒ 内容至少 580−56−52"），
   在小屏上会算多 68px。正确读法是 `panel.minimumHeight()`（生效值）。
4. **`pet/assistant/panel.py` 在本树由本批独占**；主树那一份被别的批次改过
   （`BUSY_NEW_SESSION_REASON`、`_handle_remember` 签名不同），三方合并时请只取本批那两段
   （`workspace_logical_size` 函数 + `__init__` 开窗两行）。
5. **B1 的实测结论若被别批复用**：`border: Npx` 的 N 会被 `qRound` 成整数逻辑像素。
   想表达"更细的线"在 QSS 里**没有手段**（除 0 → 没有线）；要 1 物理像素就必须离开 QSS。
6. **本批没跑全量 pytest**（任务要求）。跑过的是 §3.1 那 5 个文件 + `test_architecture.py`
   + `test_pr_report_discipline.py`。
7. **屏幕只在开窗那一刻读一次**：面板建好之后被拖到另一块屏（或多屏 DPI 混合切换）不会
   重算最小尺寸。要做"跟着屏走"就得在 `screenChanged` 上重算并可能触发一次 resize，
   那会引入"用户正在拖窗口时窗口自己改大小"的新行为——本批不做，作为已知残留登记。
