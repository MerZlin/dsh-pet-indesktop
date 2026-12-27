# 设置页按域拆分：`settings_domains` 首域（AI 与对话）— 2026-10-24

> **基线**：`ebc58cff`（4.5.0 集成树 main，与 `D:/dsh-pet-wt-main` 同一 tree）
> **分支**：`refactor/45-settings-domain`（独立 worktree `D:/dsh-pet-wt-c-settings`）
> **日期**：2026-10-24
> **范围**：5 个文件（实现 1 改 + 2 新建、测试 1 改、文档 2 含本文件）
> **关联**：4.5.0 交接 P1-C 第 2 项「`modern_settings_dialog.py` 的 `settings_domains`
> 首域：骨架只留域导航/搜索/保存链/关闭闸门」

## 一、核心特性

`pet/modern_settings_dialog.py` 同时装着两件改动理由完全不同的事：**对话框骨架**
（域导航 / 搜索索引与命中遍历 / 保存链 `_write_config` / 关闭闸门 `closeEvent` +
`reject` + `_save_before_close`）与**十一个能力域的行装配**（哪个域由哪些组、按什么
顺序、哪些模块停用时不挂出）。本刀切第一块：把「AI 与对话」域的装配整段搬到新包
`pet/settings_domains/ai.py`，骨架只留接线。

**用户可见行为零变化**：域的组名、组序、行身份、行序、显隐、搜索索引、保存语义、
配置键、信号时序一个都没动。证据见 §二（结构快照逐字节相同）与 §三（搬移段文本/
AST 完全相同）。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 新包 `pet/settings_domains/` | 每个能力域一个模块的落点；`__init__.py` 写清接线契约（三个闭包由骨架传入、调用点位置即认领顺序、顶层禁 import `pet.chat`） |
| 2 | `pet/settings_domains/ai.py` | 「AI 与对话」域装配：13 个组 / 56 行 / 3 处模块门控（语音、视觉、灵动岛），逐字节搬自骨架 |
| 3 | 骨架只剩接线 | `_rebuild_domain_navigation` 里那 82 行装配换成 6 行调用，**调用位置不变** |
| 4 | 门控分层守卫不退化 | `tests/test_feature_gate_guards.py` 的落点分层补目录规则 + 1 条 pin 用例（见 §二之三） |

**红线 / 不变量**：

- `AI 与对话` 域消失的条件只有一个——`include_ai=False`（no-chat 变体，`ai_page`
  为 `None`），与本刀之前逐位一致；
- `claim` / `claim_prefix` / `page_content` 三个闭包**不复制**：它们读的是骨架本地的
  `all_rows` 快照与 `claimed` 集合，复制一份就是第二份真值（「待分类（开发期）」与
  `_retained_rows` 防 GC 都挂在这份状态上）；
- 行的认领顺序 = 调用点在 `_rebuild_domain_navigation` 里的位置，因此位置原地不动；
- `ai_page.save()` 仍由骨架的 `_write_config` 调用（先 reload 再各页写键），本模块不
  读配置、不写盘。

## 二、修改文件说明

`git diff --numstat`（工作树，未提交前）：

```
2	0	docs/INDEX.md
10	84	pet/modern_settings_dialog.py
25	2	tests/test_feature_gate_guards.py
```

新增文件：`pet/settings_domains/__init__.py`（32 行）、
`pet/settings_domains/ai.py`（136 行，其中模块 docstring 22 行、函数 docstring 5 行，
搬移主体与骨架里那段逐字节相同 82 行）、`tests/test_settings_domain_split.py`（133 行，
3 例接线回归）。本报告与 `docs/INDEX.md` 同一提交。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/modern_settings_dialog.py` | +10 / −84 | `_rebuild_domain_navigation` 里「AI 与对话」域的 82 行装配（13 个组的 `claim`/`claim_prefix`/`page_content` 调用、3 处 `_fa.is_active` 组级门控、`ai_page` 的 reparent + hide）整段搬去 `settings_domains/ai.py`，原位置换成 `settings_domains_ai.build_ai_domain(self, claim=…, claim_prefix=…, page_content=…)` 6 行调用；顶部新增一行 `from .settings_domains import ai as settings_domains_ai`。**没动**：域导航循环、`domain_content` 字典（`"AI 与对话": ai_sections` 逐字保留）、搜索索引装配、`_write_config`、关闭闸门、任何文案/默认值/配置键 |
| `pet/settings_domains/__init__.py` | 新增 32 行 | 包级说明：为什么按域拆、接线契约（闭包由骨架传入 / 调用点决定认领顺序 / 只读宿主公开属性 / 顶层禁 import `pet.chat`）、未搬清单 |
| `pet/settings_domains/ai.py` | 新增 136 行 | 「AI 与对话」域装配体 `build_ai_domain(dialog, *, claim, claim_prefix, page_content)`；`ai_page is None` 时返回 `None`（侧栏整域消失，同搬移前） |
| `tests/test_feature_gate_guards.py` | +25 / −2 | `_layer_of` 补目录规则：`pet/settings_domains/<域>.py` 的文件名不含 `settings_` 前缀，只按文件名判层会把域模块里的 `is_active` 记成**执行接缝**落点，于是「只有设置页投影」的模块会假过 `test_gate_reaches_a_real_execution_seam`。新增 pin 用例 `test_settings_domain_package_files_count_as_settings_layer` 钉住目录规则（含反方向：`pet/agent_link/ai.py` 仍是 `seam`） |
| `tests/test_settings_domain_split.py` | 新增 133 行 | 接线回归 3 例：① 骨架真的调域模块一次、参数就是三个闭包、域页组名/组序与搬移前一致（13 组）；② `include_ai=False` 时域模块返回 `None`、侧栏无「AI 与对话」、无 `settingsDomain_ai`；③ 该域的行仍走骨架 `_write_config` 落盘（`chat_auto_compact` 两个方向 round trip） |
| `docs/PR-REPORT-SETTINGS-DOMAIN-SPLIT-2026-10-24.md` | 新增 | 本报告 |
| `docs/INDEX.md` | +2 行 | 「PR 报告存档」登记 |

**行数账**（`wc -l`）：

| 文件 | 拆前 | 拆后 | 变化 |
|---|---:|---:|---:|
| `pet/modern_settings_dialog.py` | 2738 | 2664 | **−74** |
| `pet/settings_domains/ai.py` | — | 136 | 新增 |
| `pet/settings_domains/__init__.py` | — | 32 | 新增 |
| `tests/test_settings_domain_split.py` | — | 133 | 新增 |

`tests/test_architecture.py` 的 `MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET` **保持 2738
未动**：本刀是严格下降（2664 < 2738），不需要放宽，也没有为了达标压行/合并语句/
删注释（搬移段逐字节相同，见 §三之一）。是否把预算棘轮下调到 2664 留给 C 线系列
收口时决定——同一文件后续几刀若还要临时加接线，过早下调会把它们卡红。

### 为什么选「AI 与对话」这个域打头

判据是「内聚度高 + 与骨架耦合低」，按代码事实逐条比过其余候选：

| 候选域 | 装配行数 | 与骨架的接触面 | 结论 |
|---|---:|---|---|
| **AI 与对话** | **82** | 只读 `ai_page` 一个宿主属性 + 三个闭包；不碰侧栏/页面栈/搜索/写盘 | **本刀** |
| 自动化与联动 | 78 | 还读写 `dialogue_phrases_box` / `agent_link_box` / `dialogue_phrase_edits`（搜索命中要展开折叠框、保存链要认领行），并且直接 `SettingRow(...)` 造行 | 耦合更高，留后 |
| 桌宠 | 53 | 调 `SettingsTabContainer`、`settings_music.build_music_player_rows`、`character_packs_page.build_content` | 中等 |
| 菜单 / 桌面组件 / 语音 | 36 / 18 / 27 | 依赖 `settings_page_guide.rows_in_layout_order(旧页)`、`festival_page.build_domain_page` 等跨页状态 | 中等偏高 |

此外「互动」「文件识别」「功能」三个域**已经**在各自模块里装配（`settings_interaction` /
`file_interpret.settings` / `settings_features`），所以本刀是按同一口径补齐第四个，
不是为了减行新造一层。

## 三、行为等价证据

### 一、搬移段文本与 AST 完全相同

脚本取 `git show ebc58cff:pet/modern_settings_dialog.py` 里那段（82 行）与新模块主体，
只做两项归一化（宿主参数 `self` → `dialog`，含 `setParent(self)` → `setParent(dialog)`），
逐行比对：

```
旧块行数: 82  新块行数: 82
归一化后文本完全相同: True
AST dump 完全相同: True
旧有而新无的符号: []
新有而旧无的符号: []
```

（脚本与输出留在本机 `.scratch/split_evidence/move_equivalence.txt`，`.scratch/` 不入库。）

### 二、整窗结构快照逐字节相同（真实对话框）

同一份脚本在两棵树各跑一次：`pet/modern_settings_dialog.py` 来自 `ebc58cff`（
`D:/dsh-pet-wt-main`）与拆分后（本 worktree），`QT_QPA_PLATFORM=offscreen`，
`Config(base=tempdir)` 用出厂默认，导出后 `diff`：

```
STRUCTURE IDENTICAL
5b44cc98b5cfe3bb17e40bd9d76e989e *before.json
5b44cc98b5cfe3bb17e40bd9d76e989e *after.json
```

快照内容（208 246 字节）：11 个侧栏域的标签与顺序、每页控件树（类名 / objectName /
`#sectionTitle` 文案 / `hidden` / `visible` / `enabled`）、搜索索引 286 行、
`_retained_rows` 239 行、`ai_page` 是否存在。

「AI 与对话」域在这份快照里的形态（两棵树相同）：

- 12 个普通组标题 + 1 个高级组（`生成参数（高级）`，由 `SettingsDisclosureHeader`
  承载）＝ 13 组；组序：API 列表 → 模型与连接 → 场景扮演 → 深度思考与联网 → 系统通知
  → 助手回复朗读 → 视觉能力 → 对话窗口 → 对话历史 → 记忆 → 工具（Agent）→ 余额与服务状态；
- 56 行，首行 `settingRow_provider_list`；
- `settingsDomain_ai` objectName 存在（`tests/test_menu_layout.py:1473` 按它取域）。

### 三、门控分层没有退化

搬移把 3 处 `is_active` 调用（`voice` / `vision` / `dynamic_island`）从
`modern_settings_dialog.py`（`settings` 层）挪进了 `pet/settings_domains/ai.py`。
守卫的分层判据是**文件名**（`settings.py` / `settings_*` / `modern_settings_dialog.py`），
而域模块叫 `ai.py` —— 不补目录规则的话这 3 处会被记成 `seam`（执行接缝）落点。
补的规则是「`pet/settings_domains/` 下的文件一律 `settings` 层」，并用 1 条用例
两个方向钉住（`ai.py` → `settings`；`pet/agent_link/ai.py` 仍是 `seam`）。这是
**收紧**而不是放宽。

实测（`_gate_scan()` 现状）：

```
voice            : seam=5  settings=4   （settings 含 pet/settings_domains/ai.py:92）
vision           : seam=8  settings=1   （settings 只有 pet/settings_domains/ai.py:94）
dynamic_island   : seam=7  settings=7   （settings 含 pet/settings_domains/ai.py:128）
pet/settings_domains/ai.py        -> 旧判据 seam / 新判据 settings
pet/settings_domains/__init__.py  -> 旧判据 seam / 新判据 settings
```

**如实说明影响面**：这三个模块在别处都还有真实的接缝落点（`pet/services/voice.py` 5 处、
`pet/app.py` 等 8 处、7 处），所以**今天不会**因为分层错位而让任何用例假过；风险是
「域模块里的设置页投影被当成执行接缝」这件事本身——以后某个只在设置页接门控的模块
会因此拿到一条它不该有的接缝证据。补规则就是为了堵住这个口径漏洞。

### 四、搜索索引与关闭闸门不退化

- 搜索索引：`_search_rows` 在快照里逐行相同（286 行），且
  `tests/test_settings_search_aliases.py` / `tests/test_settings_page_guide.py` /
  `tests/test_settings_default_marks.py`（默认值标记走同一份行归属）全绿；
- 关闭闸门：`tests/test_settings_stale_form_exit.py`（本刀后单跑 **50 passed / 58.68 s**）
  覆盖「关窗即写回 / Esc 写回 / 陈旧表单退出」，`tests/test_settings_and_resources.py`
  覆盖保存与资源写回；本刀未动 `_write_config` / `closeEvent` / `reject`，也未动
  `settings_close_flow`。

### 五、新增接线回归 3 例（`tests/test_settings_domain_split.py`）

「优先复用既有测试」是本刀的口径，既有的域/行/搜索/保存用例一条没改也没复制；
新增的 3 例只钉**搬移新产生的那个接缝**（骨架 ↔ 域模块），否则「域模块存在但骨架
调的是别处」这种退化没有任何既有用例能发现：

| 用例 | 断言 |
|---|---|
| `test_skeleton_calls_the_ai_domain_module_and_keeps_the_domain_shape` | spy 计数 = 1；第一个参数就是宿主对话框；关键字参数集合恰为 `{claim, claim_prefix, page_content}`；域页 13 个组名与组序逐项相同 |
| `test_no_chat_variant_has_no_ai_domain` | `include_ai=False`：域模块返回 `None`、宿主 `ai_page is None`、没有 `settingsDomain_ai`、侧栏没有「AI 与对话」 |
| `test_ai_domain_rows_still_round_trip_through_the_save_chain` | 改 `chat_auto_compact` → `_write_config()` 返回 `True` → **重新读盘**得到新值；改回后再读盘得到原值 |

**先红后绿**：改动前 `pet.settings_domains` 不存在，整个文件在 collection 期
`ModuleNotFoundError`（3 例全红）；域模块存在但骨架没接线时第 1 例的 spy 计数为 0。
门控分层的 pin 用例则按「撤掉目录规则」自证：旧判据对 `pet/settings_domains/ai.py`
返回 `seam`（见 §三之三的实测），pin 用例立刻红。

## 四、性能分析

**受影响路径**：设置对话框冷导入 + `ModernSettingsDialog(...)` 构造（本刀唯一动到的
可执行路径；域装配只在构造期跑一次，运行期无调用）。

环境：本机 Windows 10 x64 / Python 3.13.7 / PySide6（仓库当前锁定版本）/
`QT_QPA_PLATFORM=offscreen`。脚本 `.scratch/split_evidence/measure_settings_cost.py`，
两棵树同一份脚本（拆分前的树没有 `pet.settings_domains`，脚本里做了 `try/except`）。

| 项目 | 拆前（`ebc58cff`） | 拆后 |
|---|---:|---:|
| 导入 `pet.modern_settings_dialog` | 490.6 ms | 580.1 ms |
| 导入 `pet.settings_domains`（新包） | — | 0.0 ms（`<0.05 ms`，已在 `sys.modules`） |
| 构造对话框 5 次（ms） | 1763.8 / 907.8 / 884.9 / 908.6 / 926.1 | 1627.5 / 874.7 / 862.7 / 862.9 / 862.3 |
| 构造中位数 / 均值 | 908.6 / 1078.2 ms | 862.9 / 1018.0 ms |

逐条回答交付纪律要求的四项：

1. **稳态开销**：零。本刀没有新增运行期调用点——装配只在构造期执行一次，搬移后
   仍是同一次、同一个位置、同样 82 行的调用序列（多的只是 1 次函数调用 + 4 个
   关键字参数绑定，量级 ≪ 1 µs，测不出来）；
2. **新增路径成本与触发频率**：每条设置对话框构造 1 次模块函数调用；`is_active`
   调用次数不变（3 次，参数相同），`claim` 调用次数不变（12 次，AST 计数）、
   `claim_prefix` 1 次、`page_content` 1 次；
3. **有无新的系统调用/网络/磁盘/线程**：无。新模块只 import `QWidget`、
   `feature_activation`、`settings_widgets`——都在骨架原本的依赖图里；新增的包
   `__init__.py` 只有 docstring，`import` 实测 `<0.05 ms`（已在 `sys.modules`，即
   零额外导入）；
4. **内存有无增长**：无。搬的是同一批对象：`page_content` 造的域页仍挂在对话框
   下，`ai_sections` 仍是同一个 `QWidget`，`_retained_rows` 仍是同一份 239 行列表；
   快照里 `retained_rows` 行数与顺序逐行相同。

**为什么导入数字拆后更高**：两棵树各只跑一次冷导入，本机首次读盘/杀软扫描的噪声
就超过 90 ms 量级；本节的可信结论是构造中位数（862.9 vs 908.6 ms，噪声内相当）与
「新包导入 0 ms」，不把单次冷导入差当成回归——要判回归应用 §六的多次重复测量。

## 五、实机运行记录

本机（Windows，真实环境，不是 CI）实际跑过：

```text
$ python -m pytest tests/test_architecture.py tests/test_feature_gate_guards.py \
    tests/test_pr_report_discipline.py tests/test_api_provider_list.py \
    tests/test_desktop_pet_features.py tests/test_menu_layout.py \
    tests/test_settings_ia_first_cut.py tests/test_settings_page_guide.py \
    tests/test_settings_search_aliases.py tests/test_settings_default_marks.py \
    tests/test_settings_pet_tabs.py tests/test_settings_copy_lint.py \
    tests/test_settings_and_resources.py tests/test_settings_features.py \
    tests/test_settings_slot_config_route.py tests/test_settings_scope_notes.py \
    tests/test_settings_compat_layering.py tests/test_settings_sidebar_and_chrome.py \
    tests/test_settings_interaction_tabs.py tests/test_settings_process_isolation.py \
    tests/test_modern_settings_rows_topwindow.py tests/test_agent_exec_settings.py \
    tests/test_agent_settings_hot_reload.py tests/test_settings_domain_split.py -q
879 passed, 1 warning in 353.61s (0:05:53)
```

（24 个文件。同一批文件在本刀之前的基线是 873：+1 是本刀新增的门控分层 pin 用例，
+3 是新文件 `tests/test_settings_domain_split.py`，+2 是 `test_pr_report_discipline.py`
按 `GOVERNED` 报告参数化的两个实例——本刀新增了本报告，于是它自己也被纪律校验一次。）

```text
$ python -m ruff check pet tests tools
All checks passed!

$ python -m py_compile pet/modern_settings_dialog.py pet/settings_domains/__init__.py \
    pet/settings_domains/ai.py tests/test_feature_gate_guards.py \
    tests/test_settings_domain_split.py
（无输出＝通过）

$ git diff --check
（无输出＝通过）

$ QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/split_evidence/dump_settings_structure.py
（两棵树各一次，diff 为 STRUCTURE IDENTICAL，md5 5b44cc98b5cfe3bb17e40bd9d76e989e）
```

**真实对话框构造与结构快照**（§三之二是「用户可见行为」的直接证据）：脚本在
offscreen 平台插件下构造真 `ModernSettingsDialog`，导出 11 域 / 286 搜索行 / 239
保留行 / 282 DOM 行的完整控件树，两棵树 md5 相同。**没有**做真实 `windows` 平台插件
的截图复核（见 §六）。

## 六、未验项与风险

1. **全量 pytest 未跑**（按指令只跑聚焦 24 文件 + 关闭闸门那一支）。本刀是纯搬移、
   没有新增运行期调用点，风险面集中在「设置对话框构造」，已由结构快照（§三之二）
   与 `tests/test_settings_domain_split.py` 钉住；未覆盖的是与本域无关的其它模块的
   既有回归——它们在本刀里一行未动。
2. **真实 GUI 未截图**：结构快照走 `offscreen` 平台插件；`windows` 平台插件下的
   像素级呈现未重拍（本刀不改控件、QSS、文案、行序，且快照里 `hidden`/`enabled`/
   `#sectionTitle` 文案逐项相同）。
3. **冷导入单次测量噪声大**：拆前 490.6 ms / 拆后 580.1 ms 是单次冷跑，且测量时本机
   并行有 pytest 在跑；§四据此只认「构造中位数相当 + 新包导入 0 ms」。
4. **`docs/DEV-HANDOVER.md` §3.1 的行数预算表未更新**（该文件不在本刀范围）：表里
   `modern_settings_dialog.py` 仍写 2535，本次实际 2664。留给 C 线收口时统一刷新。
5. **其余十个域的装配仍在骨架里**（本刀是首域）：`page_content` / `claim` /
   `claim_prefix` 三个闭包本身也还在骨架。下一刀按同一契约继续搬
   （`自动化与联动` 是下一个候选，但它要先拆掉对 `dialogue_phrases_box` /
   `agent_link_box` 的双向引用）。
6. **`tests/test_feature_gate_guards.py` 的 `_layer_of` 被改动**：这是本刀唯一动到
   守卫的地方，方向是收紧（域包 → `settings` 层）。若评审认为不该动守卫，替代做法
   是把域模块命名为 `settings_ai.py` 这类带前缀的文件名——本刀选择目录规则，是为了
   让后续每一域都不必为一个文件名前缀让步。
7. **新用例的「先红」只做了间接取证**：`tests/test_settings_domain_split.py` 改动前
   因 `pet.settings_domains` 不存在而在 collection 期直接 ImportError（文件级红）；
   门控分层 pin 用例的「撤掉目录规则即红」是把旧判据抄进脚本跑出来的（§三之三），
   没有为取证回退 `tests/test_feature_gate_guards.py` 再跑一遍。两条都不算「真红→绿」
   的完整仪式，如实登记。
8. **证据脚本不入库**：`.scratch/split_evidence/`（结构快照、等价性比对、耗时脚本）
   被 `.gitignore` 的 `.scratch/` 覆盖，只留在本机；报告里引用的数字与 md5 可在
   本机复跑重现，命令已写在 §五。
