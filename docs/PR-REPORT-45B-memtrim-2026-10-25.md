# PR 报告：回收内存的结果分类、跳过原因与设置入口（issue #377 第 1、2 项）

- 分支/工作树：`D:/dsh-pet-wt-45b-memtrim`（基线 `f999d77a`，改动**未提交**）
- SLUG：`memtrim`；对应 issue：`#377`（`gh issue view 377` 全文已读）
- 记录日期：文件名按任务指定的 `2026-10-25`；写这份报告时本机系统日期是 `2026-10-26`
- 范围：issue 建议里的**第 1 项（文案与失败分类）与第 2 项（设置入口 + 权限状态口径）**
  中的"把已有的 `mem_min_size_mb` / `mem_skip_foreground` 接进设置页"。
  **有意不做**：管理员提权 /「以管理员身份重试」、系统缓存与备用页面列表清理
  （见 §六「范围裁剪」）。

结论一句话：气泡不再把所有失败说成"无权限"，四类失败各自计数并带上那一步的 Windows
错误码；跳过原因分组计数并可从右键菜单「回收内存 → 查看详情」重放；两个一直躺在配置里
、没有界面的阈值/前台开关进了常规域「回收内存」组，行文案明说"降低阈值只扩大范围"。

---

## 〇之二、主线接管后的修订（2026-10-26，全量套件抓出来的两处）

第一轮交付在**全量套件**里留下两条红，都是"一行新设置组"带来的连锁，不是功能错误：

1. **`tests/test_settings_page_guide.py` 两条几何用例偶发失败**。原因是「常规」页从
   534px 长到 834px（1000 宽）/ 756px（1600 宽）：`test_anchor_bar_converges_in_both_directions`
   的 1000×1000 只剩 88px 余量、`test_pages_that_already_fit_get_no_past_end_padding` 的
   1600×900 只剩 66px 余量，而这两条用例的前提就是"这一页**装得下**"——余量一旦被无关的
   全局字体/缩放吃掉，判据就翻成"装不下"。单跑该文件 33 passed、在 6 路 CPU 打压下连跑
   3 遍也 33 passed，说明**不是负载敏感**，是前提余量太薄。修法是把两个夹具窗口高度从
   1000/900 提到 1100（余量 88→188px、66→266px），样本条件与判据一个字没改；
   两处都写了注释说明为什么需要余量。
2. **`test_product_copy_has_no_external_brand_reference` 命中新建的分诊文档**。分诊记录
   必须逐字引用上游分支名（上游作者自取的分支名）、PR 标题与 issue 正文，改写就等于结论不可复核。
   按该断言已有的口径（"研究/变更记录是仓库证据、不是用户可见文案"）把
   `PR-TRIAGE-*` / `ISSUE-TRIAGE-*` 加进豁免名单，并写明理由。

同时把两行说明**收短**了一档（默认值、调低阈值的语义、"管的是哪个动作"三件事实都留着，
被删的是重复解释）。注意：收短**没有**改变页面高度（756px 不变）——高度是那一组本身
（组头 + 两张卡 + 两行）吃掉的，不是文案长度。

---

## 〇、先红后绿（先说证据形态，避免误读）

- `pet/memory_trim.py` 与菜单接线：**测试先写、先跑红、再实现**。
  加完新用例、未动产品代码时 `tests/test_memory_trim.py` = **22 failed / 49 passed**
  （红因：`AttributeError: module 'pet.memory_trim' has no attribute 'remember'` /
  `failure_counts` / `detail_text` / `classify_failure` 不存在）；
  实现后同一文件 = **71 passed**。
- 设置面（`pet/settings_memory.py`）：这一片是**先写实现、再补测试**（本支的偏离，如实写出）。
  等价证据用**消融**补：把常规域里那 3 行装配临时删掉后
  `tests/test_settings_memory.py` = **9 failed / 3 passed**，恢复后 = **12 passed**。

---

## 一、修改文件说明

`git diff --numstat`（真实输出）：

```
42	0	docs/SETTINGS-CHANGE-GATES.md
49	9	pet/context_menus/shared.py
313	17	pet/memory_trim.py
7	0	pet/modern_settings_dialog.py
3	0	pet/settings_page_guide.py
3	0	tests/test_architecture.py
275	12	tests/test_memory_trim.py
3	0	tests/test_settings_copy_lint.py
8	3	tests/test_settings_ia_first_cut.py
10	4	tests/test_settings_slot_config_route.py
```

新增文件（未跟踪，`git status` 里是 `??`）：`pet/settings_memory.py`（108 行）、
`tests/test_settings_memory.py`（247 行）。

### `pet/memory_trim.py`（+313 / −17）

改了什么：

1. 新增失败分类常量与判据：`STAGE_OPEN/QUERY/TRIM`、`FAILURE_ACCESS_DENIED /
   FAILURE_PROCESS_GONE / FAILURE_QUERY_FAILED / FAILURE_TRIM_FAILED /
   FAILURE_OPEN_FAILED`、`FAILURE_ORDER` / `FAILURE_LABELS`、`SKIP_ORDER` / `SKIP_LABELS`、
   `ERROR_ACCESS_DENIED(5) / ERROR_INVALID_HANDLE(6) / ERROR_INVALID_PARAMETER(87) /
   ERROR_NOT_FOUND(1168)` 与码→中文表、`DETAIL_ITEM_LIMIT=10`、`classify_failure()`。
2. `TrimDecision` 增加 `error_code` / `stage`（都带默认值，位置构造的老调用点不变）与
   `failure_kind` 属性；`TrimReport` 增加 `min_size_mb` / `skip_foreground` 字段、
   `failure_counts` / `skip_counts` 两个分组属性。
3. `TrimReport.text` 重写：三个数字全部带「个进程」，有失败时追加
   `（类别 数量、…）`；`TrimReport.detail_text` 新增（明细正文，见 §二）。
4. `trim_working_sets`：在**失败发生处**取错误码（`api.last_error()`），三条失败路径
   （打开 / 查询工作集 / 清理调用）分别记 `stage` + `error_code`；返回值带上本轮条件。
5. `Win32ProcessApi`：新增 `_capture_last_error()` / `last_error()`，三个调用点在失败后
   立刻取 `GetLastError`（成功时清零，避免陈旧码被读成这次的失败原因）。
6. `remember()` / `last_report()` / `clear_last_report()`：一份内存里最近的只读报告，
   供菜单「查看详情」重放（不写盘、不起线程）。

为什么：issue 原文三条事实——`failed_count` 全被说成"无权限"、跳过只有一个汇总数字、
汇总数字没有单位——都在这一层；文案与统计口径收在一个模块里（"气泡文案的唯一来源"）。

### `pet/context_menus/shared.py`（+49 / −9）

改了什么：

1. `_MemoryTrimBridge.notice` 由 `Signal(str)` 改为 `Signal(object)`，槽里先
   `memory_trim.remember(report)` 再弹 `report.text`（GUI 线程持有这份记录，跨线程只有
   worker → 槽这一次投递）。
2. 新增 `_memory_trim_detail(pet)`：把 `last_report().detail_text` 交给**同一个**
   `show_bubble`（时长按行数加长、上限 20s）——不新造弹窗体系。
3. `add_memory_trim` 由"一条叶子"改为"子菜单"：`立即回收` + 有记录时才出现的`查看详情`；
   `system_tools` 未激活 / 非 Windows / `memory_trim.is_supported()` 三道门照旧。

为什么：顶层菜单节点集合是外部契约（`context_menu_layout` 默认树 + `test_menu_layout` /
`test_desktop_pet_features` 两处逐项快照），再挂一条顶层项会让所有用户的菜单 IA 变化；
而"详情"只有跑过一轮才有意义，收进同一个顶层节点下方既不占主视线，也不会留下点了没反应
的死项。

### `pet/modern_settings_dialog.py`（+7 / −0）

import 1 行、常规域装配 3 行（含注释）、`_write_config` 末尾写回 1 行、注释 2 行。
为什么：行与控件放到 `pet/settings_memory.py`（本文件行数预算 2690，实测 2687，只剩 3 行余量）。

### `pet/settings_memory.py`（新增，108 行）

两行的控件（`BrowserSpinBox` + `ToggleSwitch`）、行文案、`build_memory_rows()` 与
`save_memory_settings()`。行键与配置键同名 ⇒ 默认值标记走"行键就是顶层键"的回落，
没有第二份默认值；两个键都是全局键 ⇒ 行内带「影响所有桌宠」标注。
为什么单独成模块：与 `settings_quiet` / `settings_hotkeys` 同口径（行数预算 + 归属清晰）。

### `pet/settings_page_guide.py`（+3 / −0）

`SECTION_GUIDE["回收内存"]` 一句组描述（"挑多大、挑哪些进程；挑得宽不等于能腾出更多内存"）。
为什么：`test_every_group_has_a_description` 要求每个可见组都有描述。

### `docs/SETTINGS-CHANGE-GATES.md`（+42 / −0）

新增 2026-10-25 变更记录一条（键、归属、默认、保存时机、平台、依赖、恢复、披露层级、
不做清单、准出对照）。为什么：设置变更门禁要求的登记动作。

### 测试文件

| 文件 | 增删 | 改了什么 / 为什么 |
|---|---|---|
| `tests/test_memory_trim.py` | +275/−12 | `FakeApi` 加 `gone` / 三个阶段的错误码 / `last_error()`；5 处旧文案断言改新文案；菜单用例改点「立即回收」（父节点从叶子变子菜单）。**新增 15 例**：四类失败各计一份 + 每条带错误码、`classify_failure` 真值表、汇总文案逐字（含 3 次「个进程」）、干净一轮的文案、跳过分组（含"没有 0 份分类"）、详情文案（条件/分组/错误码/逐项与截断）、四类标签与六个跳过文案、详情入口只在跑过之后出现且能重放、清掉记录后入口消失、`remember` 不新建线程。 |
| `tests/test_settings_memory.py` | 新增 247 行 | 12 例：默认值与控件形态、脏阈值归一化、两处文案硬要求、反向断言（不承诺系统缓存/管理员）、保存 round trip、**保存后菜单动作真的读到新值**、模块停用不构造也不写回、无平台分支守卫、搜索命中、单项重置不写盘、控件未建时写回 no-op。 |
| `tests/test_settings_ia_first_cut.py` | +8/−3 | 常规域组表加「回收内存」（主视线组，不折叠），并把"高级组从第 3 个起"的下标随之下移。 |
| `tests/test_settings_copy_lint.py` | +3/−0 | `_ROW_WHITELIST["mem_min_size_mb"] = {"MB"}`（理由：这一行讲的就是"工作集多大"）。 |
| `tests/test_architecture.py` | +3/−0 | 在行数预算旁补一条 2026-10-25 实测 2687 的校准注释（预算常量不动）。 |
| `tests/test_settings_slot_config_route.py` | +10/−4 | **被本刀暴露的既有用例失效点**：`test_child_save_does_not_roll_back_external_main_change` 原本拿 `mem_min_size_mb` 当"设置窗没有这一行、外部改了也不该被盖回"的样本；本刀给它加了设置行，`_write_config` 对**已暴露**的键就是 last-writer-wins（函数 docstring 里写明的已知限制），样本于是测成了另一件事。换成语义相同的未暴露全局浮点键 `music_sing_grace_seconds`，并把这个理由写进用例 docstring。**没有放宽任何断言**。 |

---

## 二、气泡文案：改动前后同一组输入的实际字符串

生成方式（真跑，不是手写）：`.scratch/compare_text.py` 用 `git show f999d77a:pet/memory_trim.py`
把改动前的模块注入同一进程，**同一份假 API、同一组进程**（自己 / 前台 / 自己的子进程 /
系统关键 / 太小 / 两个正常 / 一个打开被拒 / 一个读不到映像名）各跑一轮：

```
--- 改动前 f999d77a ---
气泡： 已回收：2 个进程，跳过 6，无权限 1

--- 改动后（本刀） ---
气泡： 已回收 2 个进程，跳过 6 个进程，失败 1 个进程（访问被拒绝 1）
详情：
回收内存明细
成功 2 个进程 · 跳过 6 个进程 · 失败 1 个进程
本次条件：工作集不小于 50 MB 才回收；前台程序不处理
跳过原因：系统关键进程 1 个、低于大小阈值 1 个、前台程序 1 个、自己的子进程 1 个、桌宠自己 1 个、读不到映像名 1 个
失败原因：访问被拒绝 1 个（错误码 5：拒绝访问）
逐项：
· 未知进程（pid 8004）：访问被拒绝
· 未知进程（pid 9001）：桌宠自己
· chrome.exe（pid 5555）：前台程序
· ffmpeg.exe（pid 3333）：自己的子进程
· csrss.exe（pid 700）：系统关键进程
· tiny.exe（pid 8000）：低于大小阈值
· 未知进程（pid 8009）：读不到映像名
```

四类失败同时出现时（500 个假进程、40 个失败，每类 10 个）的汇总：

```
改动前: '已回收：440 个进程，跳过 20，无权限 40'
改动后: '已回收 440 个进程，跳过 20 个进程，失败 40 个进程（访问被拒绝 10、进程已退出 10、查询工作集失败 10、清理调用失败 10）'
```

口径说明（写进代码注释与用例）：

- **分类按阶段**：打开阶段再按错误码细分「访问被拒绝（5）」/「进程已退出（87、1168）」，
  其余打开错误落「打开进程失败」；查询/清理两阶段按阶段归类，**错误码照原样挂在条目上**
  （详情里显示成 `错误码 5：拒绝访问`），所以"清理阶段被拒绝"这件事不会因为归类而消失。
- 打开失败时还没读到映像名，逐项里写「未知进程（pid N）」——如实反映"名字没读到"，
  不编一个进程名。

---

## 三、性能分析（实测，非形容词）

环境：Windows 11、Python 3.13、本机同一进程内运行；`QT_QPA_PLATFORM=offscreen`；
所有进程枚举与三类调用**全部替身化**（不碰本机真实进程）。
脚本：`.scratch/bench_memtrim.py`、`.scratch/bench_extra.py`，原始输出 `.scratch/bench_memtrim.out`。

### 3.1 受影响路径：一轮回收（500 个假进程，40 个失败、20 个跳过）

改动前后各跑 3 轮，每轮 11 组 × 15 次取中位（单位 ms/轮）：

| 轮次 | 改动前 `f999d77a` | 改动后（本刀） | 差 |
|---|---:|---:|---:|
| 1 | 24.452（24.141–25.133） | 25.034（24.540–26.133） | +0.582 |
| 2 | 24.616（23.794–25.328） | 24.389（23.977–24.984） | −0.227 |
| 3 | 24.638（24.149–25.077） | 25.061（24.148–25.500） | +0.423 |

差值落在噪声带内（第 2 轮甚至是负的）；均值 +0.26 ms / +1.1%。
**新增的固定成本可以直接算出来**（同一台机器 microbench）：

| 新增动作 | 单次成本 | 一轮里的次数 | 合计 |
|---|---:|---:|---:|
| `api.last_error()`（失败时取错误码） | 0.192 µs | 每条失败 1 次（40） | ≈7.7 µs |
| 失败条目多带 2 个字段的 `TrimDecision` 构造 | 1.115 µs | 40 | ≈44.6 µs |
| `classify_failure()` | 0.130 µs | 读 `text`/`detail_text` 时每条 1 次（40） | ≈5.2 µs |

真机上一轮回收的主要开销是 500 次 `OpenProcess` + `EnumProcesses` 等系统调用（本机假替身
量到的 24 ms 只是编排层），上面这三项加起来约 50 µs，占比 0.2% 量级。

### 3.2 有没有新增系统调用 / 线程 / 网络 / 磁盘

- **系统调用**：没有。`ctypes.get_last_error()` 是 ctypes 的线程局部读（`use_last_error=True`
  的配套状态），不产生内核调用；且只在**失败**时调用，成功路径清零一个整数。
  对 `pet/memory_trim.py` 做 AST 扫描，出现的 Win32 调用与改动前完全一致
  （`OpenProcess / CloseHandle / EnumProcesses / GetProcessMemoryInfo / EmptyWorkingSet /
  QueryFullProcessImageNameW / CreateToolhelp32Snapshot / Process32FirstW / Process32NextW /
  GetForegroundWindow / GetWindowThreadProcessId`）——没有引入任何新的 Win32 API。
- **线程**：没有。`run_in_background` 仍是一个 `memory-trim` daemon 线程，生命周期不变；
  `remember()` / `last_report()` 只是一次属性赋值/读取（实测 **0.11 µs/对**）。
- **网络**：无。**磁盘**：无（报告只存在内存里；设置写回走既有的 `_write_config` 路径）。
- **内存**：多出"上一次报告"这一份对象（最多几百个 `TrimDecision` 元组，量级 < 100 KB，
  且每次回收覆盖同一份，不累积）。

### 3.3 新增的两处 UI 成本

| 路径 | 成本 | 触发频率 |
|---|---:|---|
| 气泡汇总 `report.text` | 0.548 µs → **14.7 µs**（40 条失败时；干净一轮约 1 µs 量级） | 每次回收 1 次 |
| `report.detail_text` | **60.2 µs**（17 行、477 字符） | 只在用户点「查看详情」时 1 次 |
| 设置窗两行 `build_memory_rows` | **0.894 ms**（含控件构造） | 每次打开设置窗 1 次（该窗整体构造实测 1426 ms，占 0.06%） |
| 菜单建造时多一层子菜单 | 每次右键 1 个 `QMenu` + 2 个 `QAction`（比改动前多 1 个 `QMenu` + 1 个 `QAction`） | 每次右键菜单构建 |

`report.text` 从 0.5 µs 涨到 15 µs 是因为它在 40 条失败上各算一次分类再拼串；
相对一轮 24 ms 的回收是 0.06%，不再做缓存（缓存会让"文案只有一个来源"变成两份状态）。

---

## 四、实机运行记录（命令 + 真实输出摘要）

全部在本机真实 Windows 环境执行（`QT_QPA_PLATFORM=offscreen`，未跑全量套件——按任务
约束只跑聚焦集）。

| # | 命令 | 结果 |
|---|---|---|
| 1 | `python -m pytest tests/test_memory_trim.py -p no:cacheprovider -q`（改动前基线） | `57 passed in 4.64s` |
| 2 | 同上（加完新用例、未改产品代码） | **`22 failed, 49 passed in 4.42s`**（红因见 §〇） |
| 3 | 同上（实现后） | `71 passed in 2.47s` |
| 4 | `pytest tests/test_settings_memory.py -q`（消融：删掉常规域 3 行装配） | **`9 failed, 3 passed`** |
| 5 | 同上（恢复） | `12 passed in 13.32s` |
| 6 | `pytest tests/test_memory_trim.py tests/test_settings_memory.py tests/test_settings_ia_first_cut.py tests/test_settings_page_guide.py tests/test_settings_compat_layering.py tests/test_settings_pet_tabs.py -q` | `149 passed in 106.16s` |
| 7 | `pytest tests/test_menu_layout.py tests/test_desktop_pet_features.py tests/test_feature_modules_gating.py tests/test_sprite_menu_parity.py -q` | `301 passed in 130.80s`（改子菜单后菜单 IA 快照全绿） |
| 8 | `pytest tests/test_feature_gate_guards.py tests/test_feature_modules_gating.py -q` | `221 passed in 47.88s` |
| 9 | `pytest tests/test_architecture.py -q` | `21 passed in 3.88s`（含四个骨架文件行数预算） |
| 10 | `pytest tests/test_config_schema.py tests/test_settings_slot_config_route.py tests/test_settings_default_marks.py tests/test_settings_search_aliases.py tests/test_menu_layout.py tests/test_desktop_pet_features.py -q` | 首轮 `619 passed, 1 failed`（即 §一 里那条样本被本刀暴露的用例）→ 改样本后 `tests/test_settings_slot_config_route.py` = `24 passed in 19.90s` |
| 11 | `python -m ruff check pet tests tools` | `All checks passed!` |
| 12 | `.scratch/bench_memtrim.py` / `.scratch/bench_extra.py` / `.scratch/compare_text.py` | 数字见 §二 / §三（三者都真跑过） |
| 13 | `pytest tests/test_memory_trim.py tests/test_settings_memory.py tests/test_settings_ia_first_cut.py tests/test_settings_slot_config_route.py tests/test_settings_default_marks.py tests/test_settings_copy_lint.py tests/test_architecture.py -q`（收尾合并复跑） | `165 passed in 63.83s` |
| 14 | `pytest tests/test_pr_report_discipline.py -q` | `1 failed, 302 passed`——唯一红就是下一条 INDEX 登记（三个必备证据章节已过） |

**没跑全量 `python -m pytest`**：任务硬约束禁止；本刀改的是纯逻辑层 + 一个菜单建造器 +
两个设置行，接口/持久化格式/生命周期/平台分派都没变，按 `AGENTS.md`「Focused plus related
tests are sufficient … Record why the full suite was skipped」记录：**全量留给合入门禁**。

### 已知会红的一条门禁（需要主线补）

`tests/test_pr_report_discipline.py::test_report_is_registered_in_index[PR-REPORT-45B-memtrim-2026-10-25.md]`
会因本报告未在 `docs/INDEX.md` 登记而红（实测：`1 failed, 302 passed`，其余 302 条包含
"三个必备证据章节"的校验，已过）。任务明确要求"不要改 `docs/INDEX.md`（主线统一登记）"，
所以本支**故意不改**；请在「PR 报告存档」补一行指向本文件，例如：

```
| [PR-REPORT-45B-memtrim-2026-10-25.md](PR-REPORT-45B-memtrim-2026-10-25.md) | issue #377 回收内存：失败分类 / 跳过原因分组 / 查看详情 / 阈值与跳过前台设置行 |
```

---

## 五、没验证的部分 / 风险点

**没验证（不要当成已验证）**：

1. **真实进程上的错误码归类**：本支所有失败路径都是替身喂进去的（红线：单测不碰本机真实
   进程，`EmptyWorkingSet` 会真的抖别人的工作集）。真机上「打开被拒是 5」「枚举后退出是
   87」「查询失败是 6」这三条**是按 Windows 文档与经验配的样本值**，没有在真机上抓到过
   一组真实错误码。`GetLastError` 的取法（失败后立刻取）是标准用法，但"某台机器上受保护
   进程给的是 5 还是 87"没实测。
2. **注入替身时 `last_error()` 恒 0**：这是刻意的（`ctypes.get_last_error` 对纯 Python 替身
   没有意义，读到的会是线程里上一次别处调用留下的值），代价是"假 kernel32 模块"这类
   半真替身测不出错误码——那一层只有 `FakeApi`（整层替身）覆盖。真库路径
   （`WinDLL(use_last_error=True)`）**没有在本机跑过**（跑它就意味着真去抖真实进程）。
3. **气泡的实际呈现**：「查看详情」正文最长 17 行，气泡按页翻；分页翻页的停留时间/页数
   在 offscreen 下**没有肉眼验证**，只验证了文本与时长参数。窄窗/放大字体下的换行也没截图。
4. **设置页视觉**：两行在 720×500 / 1.5 倍字体下的几何没有量过（没有新控件类型，
   `SettingRow` 的既有换行机制接管；但"没量"就是没量）。
5. **macOS / Linux**：一行测试都没跑（产品代码无平台分支，用例里只有一处
   `sys.platform` 不出现的源码守卫）。
6. **多宠（overlay 子宠页）保存**：两个键是全局键，子宠页保存走 `SlotRoutedConfig` 路由，
   已由既有 `test_settings_slot_config_route.py` 覆盖"全局键写主配置"，但**本刀新增的行**
   在子宠页上的实际读写没有单独跑一条用例。

**风险点（我认为审查会盯的）**：

1. **`add_memory_trim` 的返回类型从 `QAction` 变成 `QMenu`**：注册表 `populate` 支持
   子菜单（`isinstance(built, QMenu)` 分支），`test_feature_modules_gating` 只断言"非 None"，
   菜单 IA 三处快照全绿；但**任何仓库外/未来直接拿返回值当 action 用的调用点会炸**。
   本支用 `assert actions[0].text() == "立即回收"` 钉住子菜单形状。
2. **`_MEMORY_TRIM_BRIDGES` 的信号签名 `str → object`**：`Signal(object)` 在 Qt 里是
   `QVariant` 透传，跨线程 queued 连接要求参数可被 Qt 持有——`TrimReport` 是普通
   frozen dataclass（Python 对象），PySide6 会以 PyObject 包装传递（与既有
   `Signal(object)` 用法同族），但这条只在 offscreen + 真线程的用例里跑过
   （`test_unsupported_platform_click_reports_instead_of_crashing` 走的就是真线程 +
   队列信号），**没有在真实 GUI 窗口里点一次菜单验证**。
3. **"上次报告"是进程级状态**：切换形象/多宠之间共用一份（谁的菜单打开都看到同一条
   最近结果）。我认为这符合"界面上最近一次回收"的直觉，但如果产品要"每只宠各自的记录"，
   得把它挂到宿主上——那是新决定，不在本刀范围。
4. **详情里的 `MB` 与「默认：50.0 MB」**：阈值控件的默认值小字取 `Config` 的 `50.0`（float），
   于是"已修改"态会显示「默认：50.0 MB」而不是「50 MB」。为此改共享的
   `settings_default_marks._default_value_text` 属于顺手改别人职责，本刀没动——
   **这是一处已知的文案毛刺**。
5. **`test_settings_default_marks` 的覆盖率**：两行都是 `QSpinBox`/`ToggleSwitch` 且同名回落，
   因此自动进了标记系统（没有改 `NO_DEFAULT_ROWS`）；如果后续有人把阈值换成
   `QDoubleSpinBox`，那一行会静默失去标记与单项重置。

---

## 六、范围裁剪（有意不做）

- **管理员提权 /「以管理员身份重试」**：不做。桌宠本体继续普通权限常驻，不引入 UAC 辅助
  进程，也不在任何文案里暗示"用管理员跑就能清更多"——失败分类里"访问被拒绝"只是四类之一，
  不再被当成默认解释。
- **系统缓存 / 备用页面列表 / 低优先级备用列表清理**：不做。现有能力仍然只有
  「进程工作集」（`EmptyWorkingSet`）。因此设置页**不提供**"清理范围"勾选框：没实现的
  能力不给勾选项（`tests/test_settings_memory.py::test_no_row_promises_cache_or_elevation`
  反向钉住行文案里不出现「系统缓存 / 备用列表 / 管理员 / 提权」）。
- **权限状态展示（issue 第 2 项后半）**：本刀只做了"两个已有键的设置入口"。展示当前是
  普通权限还是管理员权限需要一个新的只读状态行 + 判定实现，属于另一件工作，未做（也就不
  在报告里谎称做了）。
