# PR 报告 · issue #352「随桌宠启动 dsh」的自启目标行为：文案回正（45C / ISSUE352）

- 基线：`f999d77a`（本地 main 比 `origin/main` 领先 296 个提交）
- 工作树 `D:/dsh-pet-wt-main` 有一大批在途改动（约 3000 行，别人的工作）。**本支不提交、不 stash、不 reset**，改动留在工作树里。
- 主线裁定：走**如实文案 + 行为一致**路线，不悄悄改变自启行为去开机弹浏览器。

## 结论先说

issue #352 报的不是缺功能，而是**设置页文案承诺了实现做不到的事**。

自启这条路恒传 `open_browser=False`（`pet/app.py:2657-2659`），所以「自启目标」选 `web`
与选 `service` 的实际结果完全相同——都只起服务、不开页面。而设置行原本写着
「也可以显式选择打开 web 界面或桌面端」（`pet/settings_pet_controls.py` 原第 161-171 行），
非 Windows 那句更写成「想在自启时进界面只能显式选「dsh web 界面」」——两处都与实现相反。

本刀把这两句改成说清「哪条路真的会开界面」，**产品行为一行未改**。

## 手动 vs 自启 × 三种目标（行为表，每格带代码依据）

「右键手动启动」列取菜单/托盘的两个固定入口（不读本设置）；「随桌宠自启」列取
`AppShell._maybe_autostart_harness` → `launch_harness` 的实际分支。

| 目标 | 右键手动启动（`target=` 显式给出） | 随桌宠自启（读本设置） |
|---|---|---|
| `auto` | 菜单里**没有**这一项（`pet/context_menus/shared.py:1092-1097` 只有 web / desktop 两个启动项；托盘同：`pet/app.py:4752-4753`） | 解析成 `service`（`pet/harness_launcher.py:385-386`）→ **只起服务**：已有实例直接返回、不开页（`:789-794` 的 `open_browser` 条件为假）；新起实例不等就绪、不开页（`:810-811`）。`pet/app.py:2657-2659` 硬编码 `open_browser=False` |
| `service` | 菜单里**没有**这一项 | 同上；`launch_harness` 对 service 强制 `open_browser = False`（`:782-788`）⇒ 与 auto 逐位相同 |
| `web` | 菜单「启动 dsh web 界面」→ `target="web"` 且**不传** `open_browser`（`pet/context_menus/shared.py:1093` → `:1086` → `pet/harness_launcher.py:1541`）⇒ 默认 `True` ⇒ **会开页面**：已有实例 `webbrowser.open`（`:789-794`）；新起实例带 `--no-open` 时由等待线程就绪后开（`:813-822`） | **只起服务、不开页面**：`open_browser=False` 被 `pet/app.py:2657-2659` 硬编码 ⇒ 已有实例直接返回（`:789-793` 条件假）、新起实例不等就绪（`:810-811`）。**唯一例外**：命令里没有 `--no-open`（旧版 dsh，`:806-808`）时 dsh 自己开浏览器，桌宠无法阻止——这句已如实写进文案 |
| `desktop` | 菜单「启动桌面端界面」→ `target="desktop"`（`shared.py:1095-1097`）⇒ 进程在则唤起窗口（`harness_launcher.py:768-769`）、不在则拉起 exe（`:770-781`） | **会打开界面**：桌面端分支**不读** `open_browser`（`:763-781`）⇒ 与手动路径完全相同 |

两条由表推出的结论，正是文案要写清的事实：

1. 自启时**只有** `desktop` 目标会把界面打开（桌面端分支与 `open_browser` 无关）；
2. `auto` / `service` / `web` 三个目标在自启时**完全同义**（只起服务）。

顺带核实过：`web` 目标不是"随时都会开页面"，而是"手动那条路开、自启那条路不开"，
所以下拉项一律改名解决不了问题（改名只能说明一项，说不清三条同义）——本刀按主线
裁定只改说明。下拉项标签的建议见文末「未做」。

## 修改文件说明

`git diff --numstat`（本支改动；工作树里其它在途改动不计入）：

```
31	9	pet/settings_pet_controls.py
19	9	tests/test_requested_regressions.py
15	5	tests/test_settings_ia_first_cut.py   ← 文件级数字，其中本支只占 +7/−2（见下）
85	0	docs/SETTINGS-CHANGE-GATES.md         ← 文件级数字，其中本支只占 +44（见下）
```

新增文件（untracked，未提交）：

```
tests/test_harness_autostart_target.py   207 行（10 例）
docs/PR-REPORT-45C-ISSUE352-2026-10-26.md  本文件
```

### 逐文件「改了什么 + 为什么」

**1. `pet/settings_pet_controls.py`（+31 / −9，唯一的产品代码改动）**

- 改了什么：`HARNESS_TARGET_HINT_DESKTOP` / `HARNESS_TARGET_HINT_UNSUPPORTED` 两句取消
  「也可以显式选择打开 web 界面」「想在自启时进界面只能显式选「dsh web 界面」」，
  换成与上面行为表一致的四条：①自启时只有「桌面端界面」会把界面打开；②「自动」「仅 dsh
  服务」「dsh web 界面」三项在自启时结果相同（只起服务、不打开界面）；③要进 web 页面就用
  右键菜单「启动 dsh web 界面」手动打开；④旧版 dsh 不支持后台静默启动时会自己弹浏览器，
  桌宠无法阻止。同时把这两句上方的口径注释改成记录这次回正（issue 号 + 依据 + 为什么
  不改行为），并说明作用域句必须留在**末尾**（`SettingRow.set_scope_note` 按 `endswith` 削）。
- 为什么：这是 issue #352 的正文所指的那两句（原 161-171 行），是用户能看到的唯一说明来源。
  改在这里而不是 `modern_settings_dialog.py`：后者 2687/2690 行、属禁改文件，且文案与分流
  函数本来就住在本模块（`harness_target_hint`，2026-10-10 搬迁先例）。
- 没有改：`harness_target_hint()` 的分流逻辑、`DESKTOP_SUPPORTED` 口径、任何配置键与默认值。

**2. `tests/test_harness_autostart_target.py`（新增，207 行 / 10 例）**

- 改了什么：两组用例。
  - 行为守卫（8 例，改动前后都绿，职责是钉住"行为没被悄悄改"）：4 个目标 × 自启实际传给
    `launch_harness` 的 `open_browser is False` 且 `target` 原样透传；自启 + web 目标真不
    开页面（`webbrowser.open` 一次都不调）；手动菜单 web 目标**不传** `open_browser`
    （默认 True ⇒ 会开页面）；桌面端目标在 `open_browser=False/True` 下都拉起桌面端。
  - 文案事实（2 例，改动前**红**）：两句说明必须含「只有「桌面端界面」会把界面打开」
    「三项在自启时结果相同」「不打开界面」「启动 dsh web 界面」+「手动打开」，
    且不得再出现「也可以显式选择打开 web 界面」「想在自启时进界面只能显式选」；
    作用域句必须在末尾；文案里不许出现 `harness_launch_target` / `open_browser` / `--no-open`
    这类实现术语。
- 为什么：验收要求「新测试钉住文案里的关键事实（用 `in` 断言）**与**「行为没被悄悄改」」。
  只钉文案会漏掉"为了让文案成立而改行为"，只钉行为会漏掉"文案又漂回去"。

**3. `tests/test_requested_regressions.py`（+19 / −9，全部在本支改的那一个用例内）**

- 改了什么：`test_harness_target_hint_helper_keeps_both_platform_copies_verbatim` 里三条
  钉**旧文案逐字**的断言换成钉新事实（`startswith("「自动」和「仅 dsh 服务」都会只拉起
  dsh 后台服务（不打开界面）；")` → 公共骨架 + 两句各自的事实），并给两句都加上
  「旧承诺必须消失」的反向断言。
- 为什么：那三条断言钉的是一句**兑现不了的话**，不换就永远是红的。**这是换事实、不是
  放宽**：反向断言（`not in`）与新增的公共骨架断言一起把强度补回来了；改完的用例条数、
  参数化宽度都没缩。

**4. `tests/test_settings_ia_first_cut.py`（文件级 +15 / −5；本支只占 +7 / −2）**

- 改了什么：`test_v1_rewritten_rows_carry_the_final_wording` 里读真实设置行的两处断言
  （原 208 / 211 行）换成新事实，非 Windows 分支补一条「所以自启时一个界面都不会打开」。
- 为什么：同上，钉旧文案的断言必须跟着事实走。该文件另外 4 个 diff hunk（约 330 行起，
  「回收内存」组进常规域）是别人在途的 issue #377 工作，**本支一个字没碰**。

**5. `docs/SETTINGS-CHANGE-GATES.md`（文件级 +85 / −0；本支只占 +44 / −0）**

- 改了什么：在 `## 变更记录` 顶部插入一条 2026-10-26 条目（准入/准出逐项对、行为表指向
  本报告、以及「不做」清单）。文件其余 +41 行是别人在途的「回收内存」条目，未触碰。
- 为什么：任务要求"改设置文案前必读 `docs/SETTINGS-CHANGE-GATES.md` 并按门禁补测试与登记
  条目"。门禁准出 §2 要 TDD、§5 要文档，登记条目是这条门禁的落地形式。
  按任务约定**没有**动 `docs/INDEX.md`（主线统一登记）。

**6. `docs/PR-REPORT-45C-ISSUE352-2026-10-26.md`（本文件，新增）**

## 性能分析

改动是**两个模块级字符串常量**（+ 注释），无新调用、无新分支。受影响路径只有一条：
设置进程构造设置窗时，`modern_settings_dialog.py:519` 调
`settings_pet_controls.harness_target_hint(...)` 取一次文案，填进 `SettingRow`。

环境：本机 Windows，`QT_QPA_PLATFORM=offscreen`，Python 3.13 / PySide6（项目 venv）。

**1. 稳态开销（桌宠主进程）：0。** `pet/settings_pet_controls.py` 在主进程里没有 import
路径——`grep -rn "settings_pet_controls" pet/` 的命中除它自己外只有
`pet/modern_settings_dialog.py`（设置进程）与四份**纯注释/文档串**引用
（`overlay_settings_command.py:174`、`settings_widgets.py:1077`、`settings_network.py:587`、
`music/settings.py:155/167/202/259`）。改的是字符串字面量，主进程既不加载也不求值。

**2. 新增路径成本：0 次系统调用 / 0 线程 / 0 网络 / 0 磁盘读。** 文案只在设置窗构造时从
模块常量读一次（实测常量读取 **0.0761 µs/op**，n=200000）；`SettingRow` 的
`accessibleDescription` 与搜索索引本来就从同一份 `hint_label` 取，没有第二份文案、没有
新增字符串拼接或二次布局遍历。

**3. 文案变长的代价（实测）：**

| 量 | 改前 | 改后 | 差 |
|---|---:|---:|---|
| 说明字数（Windows 分支） | 85 | 204 | +119 |
| 换行后说明高度 @ 真实行宽 644 px | 26 px | 54 px | **+28 px（多一行）** |
| 行重排 + `heightForWidth` 中位耗时 @800 px 宽（n=2000） | 26.30 µs | 53.90 µs | +27.6 µs |
| 设置窗构造中位耗时（交替跑，n=4/组，1000×800） | 1177 ms | 1147 ms | **−30 ms（在噪声内）** |

- 644 px 是同一个对话框里首屏可见行（`settingRow_on_top`）的 `hint_label.width()` 实测值；
  该行本身位于**默认收起**的「启动项（高级）」折叠组，收起时完全不参与布局，首屏高度不变。
- 设置窗构造那 4 组时间：改前 `[1255, 1180, 1169, 1173]`、改后 `[1116, 1185, 1137, 1156]`，
  区间重叠 ⇒ 差值不可分辨（设置窗构造被 QSS/字体度量/各域装配主导）。
- 内存：两个常量各长约 200 字符（UTF-8 约 0.6 KB/分支），相比设置进程的其它装配是 0 量级；
  没有新增缓存、没有新增常驻结构。

**4. 触发频率**：每次打开设置窗 1 次（人手动动作），不是热点路径。

**5. 未能测准的一项（如实记）**：想在真实对话框里量"展开折叠组后本行高度"没量到——
离屏下该折叠组里的行拿不到布局宽度（`hint_label.width()` 停在 100 px 占位值，行高读数
480 px 明显不可信）。所以上表用的是"同一页里可见行的真实行宽 644 px"算出的换行高度，
不是真机截图量出的像素。

重跑命令：

```bash
cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python - <<'PY'
import subprocess, tempfile, pathlib
from PySide6.QtWidgets import QApplication
app = QApplication.instance() or QApplication([])
import pet.modern_settings_dialog as smod, pet.settings_pet_controls as spc
from pet.config import Config
src = subprocess.run(["git","show","HEAD:pet/settings_pet_controls.py"],
                     capture_output=True, text=True, encoding="utf-8").stdout
ns = {}; exec(compile("\n".join(src.splitlines()[160:165]), "<head>", "exec"), ns)
OLD = ns["HARNESS_TARGET_HINT_DESKTOP"]; NEW = spc.HARNESS_TARGET_HINT_DESKTOP
d = smod.ModernSettingsDialog(Config(base=pathlib.Path(tempfile.mkdtemp())), include_ai=True)
d.resize(1000, 800); d.show(); app.processEvents()
w = d.findChild(smod.SettingRow, "settingRow_on_top").hint_label.width()
row = d.findChild(smod.SettingRow, "settingRow_harness_launch_target")
for name, text in (("old", OLD), ("new", NEW)):
    row.hint_label.setText(text); app.processEvents()
    print(name, w, row.hint_label.heightForWidth(w))
PY
```

输出：`first-screen row hint width (real geometry): 644 px` / `old: 26 px` / `new: 54 px`。

## 实机运行记录

本机（Windows）真实进程、真实 Qt（`offscreen` 平台插件），不是 CI、不是 mock 掉 Qt。
OS 边界（`Popen` / 端口探活 / 桌面端探测）只在测试里打桩，这是仓库既有纪律。

**1. 先红（写测试、未改文案）：**

```bash
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -p no:cacheprovider -q tests/test_harness_autostart_target.py
FAILED tests/test_harness_autostart_target.py::test_desktop_hint_names_the_only_target_that_opens_an_interface
FAILED tests/test_harness_autostart_target.py::test_unsupported_hint_does_not_promise_an_interface_at_autostart
2 failed, 8 passed in 2.03s
```

红的两条正是文案事实（断言 `只有「桌面端界面」会把界面打开` 与 `一个界面都不会打开`
当时都不成立）；8 条绿的**是设计如此**——它们钉的是"行为没被改"，改动前就该绿。

**2. 后绿（改文案后）：**

```bash
$ QT_QPA_PLATFORM=offscreen python -m pytest -p no:cacheprovider -q tests/test_harness_autostart_target.py
..........                                                               [100%]
10 passed in 1.61s
```

**3. 相关族（含被同步的两处旧文案断言 + 文案 lint + 作用域标注）：**

```bash
$ QT_QPA_PLATFORM=offscreen python -m pytest -p no:cacheprovider -q \
    tests/test_harness_autostart_target.py tests/test_requested_regressions.py \
    tests/test_settings_ia_first_cut.py tests/test_settings_scope_notes.py tests/test_settings_copy_lint.py
106 passed, 1 skipped, 3 warnings in 72.95s (0:01:12)
```

（改动前同一批文件的基线：`111 passed, 1 skipped` —— 差值是这批里少跑了
`tests/test_harness_launcher.py`，本支未改该文件的任何断言。）

**4. 骨架行数预算（必核项）：**

```bash
$ wc -l pet/app.py pet/modern_settings_dialog.py pet/overlay_shell.py pet/chat/widgets.py
  4965 pet/app.py                       (预算 4988)
  2687 pet/modern_settings_dialog.py    (预算 2690)
  6782 pet/overlay_shell.py             (预算 6784)
  2568 pet/chat/widgets.py              (预算 2787)

$ QT_QPA_PLATFORM=offscreen python -m pytest -p no:cacheprovider -q tests/test_architecture.py -k budget
3 passed, 18 deselected in 1.83s
```

四个骨架文件**本支一个都没碰**，数字是工作树当前值，全部在预算内。

**5. ruff：**

```bash
$ python -m ruff check pet tests tools
All checks passed!
```

**6. 用户可见行为的确认（如实）**：本支**没有**在真人桌面上点开设置窗看那一行的截图
（离屏用例覆盖了行文本、作用域标注与文案 lint；真窗口几何未看图）。**没有**实机验证
"把自启目标设成 web 再重启桌宠"的端到端行为——因为本支不改行为，那条链路由既有的
`tests/test_harness_ownership.py`（自启真拉起的 pid 登记与收口）与本次新增的行为守卫覆盖。

## 想改但没改的（在禁改文件里，只提建议）

1. **`pet/app.py:2624-2643` 的 `_maybe_autostart_harness` docstring 仍是错的**：
   现写着「要界面得用户显式选 web/desktop 目标（菜单里点哪项起哪项）」，而同一函数
   `:2657-2659` 恒传 `open_browser=False` ⇒ 选 web 也不会开界面。建议把该句改成
   「选 desktop 会打开桌面端界面；选 web 只是把服务拉起来，页面要用户自己从菜单打开」。
   需要改的文件不在本支可编辑范围（且 `pet/app.py` 只剩 23 行预算余量）。
2. **下拉项标签**（`pet/modern_settings_dialog.py:392-395`）：`"dsh web 界面"` 建议改成
   `"dsh web 界面（自启只起服务，页面手动开）"`。**但**该控件宽度是按最长项
   `suggestedWidth()` 算的（`:398-400`，同文件有专门的回归用例
   `test_harness_target_select_width_fits_its_longest_item`），加字会连带改宽度断言；
   而文案层面本刀的说明行已经说清三条同义，改标签属可选优化，留给主线判断。
   同时 `:379-389` 那段注释（"web/desktop 才是显式要界面"）也需要随之回正。
3. `README.md` 与 `docs/ISSUE-TRIAGE-2026-10-25.md` §B-4 里的旧口径未改：README 相关段落
   本来就是对的（手动开浏览器、自启只起服务），这刀不需要它动。

## 未验证 / 风险点

- **未验证**：真机 GUI 截图（该行展开后的实际换行与像素）、macOS / Linux 上
  `HARNESS_TARGET_HINT_UNSUPPORTED` 分支的真实渲染（只跑了文案函数与字符串断言）。
- **未验证**：真实"重启桌宠"的端到端（本支不改行为，链路由既有用例覆盖）。
- **风险（低）**：说明变长 119 字，展开折叠组后该行多占一行（+28 px）。若窄窗
  （如 720 px 宽）下用户觉得说明太长，属可用性取舍，可在后续把末句（旧版 dsh 限制）
  降级成 tooltip——本刀选择留在正文，因为它是一条"否则就是假承诺"的限制。
- **风险（流程）**：本支**没有**在 `docs/INDEX.md` 登记本报告（任务约定主线统一登记）。
  `tests/test_pr_report_discipline.py` 对 2026-09-22 之后的新报告要求索引登记，
  因此在该用例上本报告会红——这是约定内的遗留，由主线补登记后转绿。
- **测试改动声明**：`tests/test_requested_regressions.py` 与
  `tests/test_settings_ia_first_cut.py` 里被替换的断言钉的是**旧文案里的假事实**，
  替换时同步加了反向断言（`not in`）与公共骨架断言，强度未降低、用例数未减少。
