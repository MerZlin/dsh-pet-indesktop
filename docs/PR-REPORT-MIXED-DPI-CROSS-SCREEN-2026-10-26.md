# 混合 DPI 跨屏（试验能力，issue #360/#361）

> **基线**：`081756b4`（`main`：docs 报告补齐部署版实机证据）
> **分支**：`main`（本地交付，未 push）　**日期**：2026-10-26
> **范围**：20 个文件（实现 10、测试 4 + 新增 2、文档 4；新增 3 个文件）
> **关联**：[`MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`](MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md)（契约）、
> [`SETTINGS-CHANGE-GATES.md`](SETTINGS-CHANGE-GATES.md)（2026-10-26 条，设置准入记录）

## 一、核心特性

4.5.0 报告里登记的「#360/#361 混合 DPI 抛掷跨屏仍未实现」这一条，这次做成一条
**默认关闭的显式试验能力**，并把它的契约写下来。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 混合 DPI 下可跨屏（试验） | 多块屏缩放不一致时，打开 `allow_cross_screen_mixed_dpr`（设置：窗口与系统 →「混合缩放跨屏（试验）」）后，每张宿主窗的可站立域里多出**其它各屏经物理基准换算到本窗**的矩形；抛掷物理（`corridor_bounds` 的"横放竖不放"）因此能穿过缝，随后由 `_place_sprite_in_physical_screen` 按同一基准把这只连同位置交给目标窗 |
| 2 | 拿不到可信换算就回退 | 开关关、没有达成每屏一窗、任一屏没有窗、窗矩形为空、`k <= 0`、或**非 macOS 平台拿不到原生窗口矩形**——任一成立即回退成今天的「只留启动那块屏」，并留一条说清原因的提示（`这台机器的缩放组合暂不支持跨屏…`）。默认关时一个字节都不变（活动区、窗矩形、日志） |
| 3 | 一条换算算式 | 新增 `_frame_basis`（`_window_frame` 的唯一实现，带基准来源）与 `_host_rects_in_frame`（每屏窗在源窗局部坐标里的矩形）；拖拽放宽域改为复用后者，跨屏可站立域也用它——**同一段换算只有一份** |
| 4 | 修掉过缝抖动 | 每 tick 的交接段原来按宿主嵌套遍历，刚交接出去的宠会在目标宿主里被再判一次：身体骑在缝上时两次判定的中心分属两屏，同一拍内 A→B→A，位置被 `add_sprite` 之后的单矩形钳回窗边（实测物理 x 从 −180 跳到 0）。改成**每只每拍只判一次**，并把 `_hand_over` 里的顺序改成"先挂目标域、再写落点" |

**红线 / 不变量**：

- 混合 DPR 下**单窗**跨屏这条路依然禁止（一张窗只有一个 DPR，那是 #307/#310 的病根）；
- `_activity_rects` 的 mixed 过滤**没有删除**，只是让位给"开关开 + 换算可信"；
- 默认关 = 与改动前逐位一致（含日志）；
- 不新增第二个配置键，不动预算/围栏/执行器（`pet/agent_exec/` 零改动）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/screen_host/geometry.py` | +157 / −14 | 新增 `_frame_basis`（基准及其来源，`_window_frame` 改为它的两元组视图）、`_host_rects_in_frame`（每屏窗在源窗局部坐标里的矩形，唯一的 `w_S * k_S / k_H` 算式）、`_mixed_cross_screen_live`（能力判据）、`_cross_screen_frames_trustworthy`（契约 §6 的回退条件）、`_cross_screen_activity`（本窗可站立域 = 本屏 + 邻屏换算块）；`_host_activity` 在能力生效时走新分支；`_activity_rects` 的 mixed 过滤改成"且能力未生效"；`_advance_screen_sync` 的交接段改成每只每拍只判一次；`_apply_geometry` 两个分支末尾补一次一次性说明 |
| `pet/screen_host/hosts.py` | +64 / −0 | 新增 `mixed_cross_screen_notice()`（生效/回退两支文案）、`_settle_mixed_cross_screen()`（全部宿主就位后重挂跨屏活动区 + 一次性说明）、`_notice_mixed_cross_screen()`（只打一次，且**只在开关打开时**），并快照 `_mixed_cross_screen_experimental` |
| `pet/overlay_shell.py` | +13 / −14 | `_host_rects_local` 改为委托 `_host_rects_in_frame`（算式下沉、只留一份）；`_build` 在宿主建完后调 `_settle_mixed_cross_screen()`；`_place_sprite_in_physical_screen` 调整顺序（先 `apply_activity` 再 `set_pos`，否则缝上的落点被源窗矩形钳回去） |
| `pet/config.py` | +8 / −0 | 新键 `allow_cross_screen_mixed_dpr`：出厂默认 `False`、reload 白名单、`_bool_or_default` 归一 |
| `pet/settings_pet_controls.py` | +22 / −0 | 新控件 `mixed_cross_screen_check`（与父开关同样在 legacy 拓扑置灰）、常量 `MIXED_CROSS_SCREEN_HINT`、作用域标注表补一行 |
| `pet/modern_settings_dialog.py` | +15 / −1 | 新设置行「混合缩放跨屏（试验）」（紧跟「允许桌宠跨屏」）、保存回写、`claim` 表补行键（否则会掉进「待分类」） |
| `pet/settings_default_marks.py` | +1 / −0 | 行键 → 配置键映射（默认值标记与单项重置可用） |
| `pet/features.py` / `pet/cross_screen/module.toml` | +1/−1 / +1/−1 | 模块清单的 `config_keys` 两个来源同步加上新键（两处必须逐字段一致，否则 import 直接报错） |
| `pet/screen_host/__init__.py` | +2 / −1 | 导出 `mixed_cross_screen_notice` |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_screen_host_mixed_cross_screen.py`（新） | +394 | 7 例：全 1 倍双屏两态逐位一致 / 1x+2x 副屏在右的换算 + 抛掷过缝（逐拍物理位移连续）/ 1x+1.25x 负原点屏（`(-1920,0,1920,1080)`，含向左甩过缝）/ 2x+1.5x 两端各用自己的窗 DPR（`(1920,0,1440,780)`）+ 跨屏落点同比例 / 换算量缺失即回退（活动区收回 + 甩不过缝 + 那句提示）/ 默认关连日志都不多一行 |
| `tests/test_settings_mixed_cross_screen.py`（新） | +146 | 11 例：默认关 + 保存 round trip、行文案四件事（试验/默认关闭/重启后生效/回退表现）、作用域标注、legacy 置灰、默认值标记与单项重置、6 组归一化反例（`"false"` 不许被当开） |
| `tests/test_architecture.py` | +1 / −1 | `modern_settings_dialog.py` 行数预算 2674 → 2690（带日期与理由；AGENTS 表同步） |
| `tests/test_config_schema.py` | +1 / −0 | reload 白名单快照补新键（`DEFAULTS_SNAPSHOT` 由它派生） |
| `tests/test_settings_compat_layering.py` | +1 / −0 | 「窗口与系统」行序快照补新行 |
| `tests/test_settings_ia_first_cut.py` | +5 / −3 | 常规域首屏行序：新行在末位、父开关在它之前、光标穿透再前一位（**断言强度不变**，只是把"最后一行是 cross_screen"改成新的末位） |

### 文档

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`（新） | +138 | 契约：坐标基准、局部↔全局换算表、负原点屏、可站立域三态、六条回退条件、回退表现与那两句提示、开关、用户自测步骤、未验证项 |
| `docs/PR-REPORT-MIXED-DPI-CROSS-SCREEN-2026-10-26.md`（新） | 本文件 | 交付证据 |
| `docs/SETTINGS-CHANGE-GATES.md` | +46 | 2026-10-26 条设置准入/准出记录（键、默认值、归属、依赖、文案、迁移、恢复、披露层级） |
| `docs/INDEX.md` | +1 | 契约文档入场登记（报告登记在「PR 报告存档」） |
| `AGENTS.md` | +12 / −1 | 行数预算表同步；Context pointers 增加一条长期约束（一个换算基准、试验开关、每只每拍只判一次） |

### 未改动（刻意）

- `pet/screen_host/host.py`：`set_activity`/`apply_activity` 的语义一个字没动（活动区仍是矩形集合，只是集合内容可能含邻屏块）。
- `pet/sprite_physics.py` / `pet/window_placement.py`：抛掷过缝的"横放竖不放"早就是既有语义，**没有改物理**——缺的只是可站立域里没有邻屏那块。
- `pet/agent_exec/`、预算、围栏、执行器：与本刀无关，零改动。
- `pet/assistant/*`、`tests/test_assistant_panel.py`：工作树里这几处有**另一个人**的改动，本刀没有碰（`git diff` 里能看到，但不是本刀的）。

## 三、实现要点

1. **一个换算基准**。`_frame_basis(overlay) -> (basis, origin, k)` 是唯一实现：
   拿得到原生窗口矩形 → `("physical", GetWindowRect 左上角, 窗 DPR)`；拿不到 →
   `("logical", Qt 逻辑原点, 1.0)`。`_window_frame` 只是它的两元组视图。契约里
   `global = origin + local * k` 的所有读者（`_sprite_pos_in`、
   `_place_sprite_in_physical_screen`、`_host_rects_in_frame`、拖拽放宽域）都走它。
2. **一个矩形算式**。`_host_rects_in_frame(host)` 给出"每块屏的窗在 host 窗局部
   坐标里的矩形"：`x = (o_S - o_H)/k_H`、`宽 = w_S * k_S / k_H`。拖拽放宽域
   （`overlay_shell._host_rects_local` 现在委托它）与跨屏可站立域共用。
3. **能力判据是合取，任一不成立就回退**：开关 × 父开关 × 混合 DPR × 每屏一窗 ×
   每屏有窗且窗矩形非空且 `k > 0` × （物理基准 或 macOS）。判据只看"换算算不算得准"，
   不看"功能好不好用"。
4. **生效路径只借道既有机制**：可站立域多出邻屏块 → 抛掷物理的 `corridor_bounds`
   放开左右墙 → 每 tick 的 `_place_sprite_in_physical_screen` 按物理基准交接。
   **没有新增任何位移逻辑**，也没有第二条跨屏通道。
5. **过缝抖动是这次暴露出来的既有缺陷**：交接段原来 `for host: for sprite in host.sprites`
   ——刚交给 B 的那只在同一拍里又在 B 的坐标系下被判一次，身体骑缝时两次判定的
   中心分属两屏，于是 A→B→A；回来时 `add_sprite` 之后的 `set_pos` 按 A 的**单矩形**
   域钳制，整只被拉回 A 左边（实测 1x+2x：物理 x 1780 → 1920，看起来就是瞬移）。
   改成"先收快照、每只只判一次、宿主取判定当刻的归属"，并把 `_hand_over` 改成
   先挂目标域再写落点。默认关时身体中心恒在自己那块窗内，两条改动都是 nop。
6. **取舍**：不做"热切换"（重启级，同 `allow_cross_screen`）；不做"按屏开关"；
   不把回退条件做成用户可调键。备选方案"只删 mixed 过滤"被否——那会让宠走进
   单窗跨混合 DPR 的错渲染路径（#307 的实机表现是整只不可见）。

## 四、性能分析

**方法（可复现）**：`QT_QPA_PLATFORM=offscreen python .scratch/mixed-dpi-cross-screen/bench.py`
环境：Windows 10/11 本机、Python 3.13、PySide6（offscreen 平台插件），
假双屏 1920×1080@100% + 1920×1080@200%（每屏一窗），2 张宿主 / 3 只宠，
每组中位数取 500–2000 次。

| 指标 | 实测 | 归属 |
|---|---|---|
| `_mixed_cross_screen_live()` **开关关（默认）** | 中位 **0.20 µs** / 最大 4.0 µs | 新增；短路径（第一个 `getattr` 就返回 False） |
| `_mixed_cross_screen_live()` 开关开（2 张宿主） | 中位 **10.3 µs** / 最大 87.6 µs | 新增；每张宿主一次 `_window_frame` |
| `_host_rects_in_frame()`（2 张宿主） | 中位 **11.1 µs** | 新增（算式从 `overlay_shell` 下沉，不是新成本） |
| `_settle_mixed_cross_screen()`（建壳一次性） | 中位 **89.4 µs** | 新增；每个进程一次 |
| `_advance_screen_sync` 交接段（新写法） | 中位 **4.97 ms** / 最大 9.3 ms | 既有；见下面第 ① 条 |
| `_advance_screen_sync` 交接段（旧写法，同实例对照） | 中位 **4.89 ms** / 最大 8.5 ms | 同上 |
| 成本归属：`sprite.body_rect()` | 中位 **1.5 ms**（本探针的假素材库未命中几何备忘） | 既有 |
| 成本归属：`_window_frame()` / `_host_of()` | 1.9 µs / 0.5 µs | 既有 / 新增 |

**结论**：

① **稳态开销没有变化**。开关关着（默认）时每 tick 的成本一个字节都没变：
`_mixed_cross_screen_live()` 只在建宿主与几何事务里被调用（不在 tick 路径上），
而它关着时 0.2 µs。交接段的旧/新写法差异落在噪声内（4.89 → 4.97 ms，+1.6%）；
那 4.9 ms 的绝对值被**既有的** `sprite.body_rect()` 主导（1.5 ms/只，本探针用的
假素材库没有命中几何备忘；真机首帧后走 `test_pet_sprite_geometry_memo.py` 守着的
备忘路径），本次改动的增量是 `_host_of()` 0.5 µs + 一个列表快照。
② **新增路径的绝对成本与触发频率**：能力判据 10.3 µs 且只在几何事务（建宿主、
屏信号、缩放变化）上跑；建壳收口 89.4 µs，每个进程一次。开关开着时多一次
`_host_rects_in_frame()`（11.1 µs/次，几何事务内），不在热路径。
③ **没有引入新的系统调用/网络/磁盘/线程**。唯一新触发的 OS 调用是
`GetWindowRect`（`_window_physical_origin`），而它**本来**就在 `_window_frame` 里被
每次跨窗换算调用；新判据只是在几何事务里多问几次（每张宿主一次）。off 时为 0 次。
④ **内存没有增长**：每张宿主的活动区多出 (屏数 − 1) 个 `QRect`（2 屏 = 1 个），
其余是既有对象的字段，没有新线程/新缓存/新定时器。

## 五、实机运行记录

**本机真实环境**（`python .scratch/mixed-dpi-cross-screen/probe-screens.py`，
真实 `windows` 平台插件，2026-10-26）：

```
platform: windows
screen_count: 1
  name='H27T22S' geometry=PySide6.QtCore.QRect(0, 0, 2560, 1440) available=PySide6.QtCore.QRect(0, 0, 2560, 1392) dpr=1.0
distinct_dpr: [1.0]
mixed_dpr: False
verdict: 本机无法实机验证混合缩放跨屏（屏数或缩放组合不满足）
```

**这就是"为什么不能自动验证"的排查证据**：本机只有一块 2560×1440@100% 的屏，
没有第二块屏、更没有混合缩放组合。因此：

- **根因/前提的现场复现**：本机能复现的是"混合 DPR + 允许跨屏 + 试验开关"的
  假屏链路（`tests/test_screen_host_mixed_cross_screen.py`，真 `OverlayShell` +
  真 `PetSprite`，只有 OS 边界被接管），以及"拿不到原生矩形 → 回退"这条**在本机
  真实成立**的分支（offscreen 没有原生窗，产品如实报 `None`，回退日志实际打印：
  `多屏缩放不一致（DPR [1.0, 2.0]）：这台机器的缩放组合暂不支持跨屏（拿不到跨窗
  换算所需的原生窗口坐标），桌宠仍只留在启动那块屏`）。
- **用户可见行为的确认**：**没有**。真实双屏混合缩放下"桌宠可见、可点、能拖过去、
  能抛过去"一条都没在物理硬件上验过。请用户按契约 §9 在自己的双屏上开试验开关实测。
  回退时实际打印的那句（本机真实输出，已含"两种原因"的括注）：
  `多屏缩放不一致（DPR [1.0, 2.0]）：这台机器的缩放组合暂不支持跨屏（没达成每屏一窗，
  或拿不到跨窗换算所需的原生窗口坐标），桌宠仍只留在启动那块屏`。
- **边界与失败路径**：默认关时"几何与日志逐位不变"由用例钉住（
  `test_the_experimental_switch_is_off_by_default_and_keeps_todays_behaviour`）；
  回退态下"甩不过缝、身体仍在自家活动区里"由
  `test_capability_falls_back_when_the_native_rect_is_unavailable` 钉住。
- **无法自动验证的能力**：真实混合 DPI 双屏的可见/可点 = 无硬件，证据如上；
  Windows 原生 `GetWindowRect` 在**运行期改缩放**时的即时性也没验（本机只有一块屏，
  改缩放会走"只剩一块屏"的分支，测不出跨窗行为）。
- 另外发现并确认了一处**既有**成本热点：交接段的 `sprite.body_rect()` 在本探针的
  假素材库下每次 1.5 ms（未命中几何备忘）。它不是本刀引入的（旧写法同样成本），
  本机也没在真素材库上测，故只登记不修改。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 先红 | `python -m pytest -q tests/test_screen_host_mixed_cross_screen.py`（产品改动之前） | **7 failed**（`_mixed_cross_screen_live` / `_mixed_cross_screen_experimental` / `_host_rects_in_frame` 不存在，12 处 AttributeError）；日志 `.scratch/mixed-dpi-cross-screen/red-before.txt` |
| 后绿（本刀） | 同上 | **7 passed** |
| 聚焦（含既有跨屏族） | `pytest -q tests/test_screen_host_mixed_cross_screen.py tests/test_overlay_hosts_multiscreen.py tests/test_overlay_cross_screen_switch.py` | **88 passed** |
| 相关族 | `pytest -q tests/test_cross_screen_coordinate_chain.py tests/test_overlay_seam_passage.py tests/test_cross_screen_corridor.py tests/test_overlay_virtual_desktop.py tests/test_overlay_host_layer_split.py tests/test_island_multiscreen_hosts.py tests/test_settings_mixed_cross_screen.py tests/test_settings_cross_screen.py` | **80 passed** |
| 关键词族（screen/cross/mixed/island） | `pytest -q -k "screen or cross or mixed or island"` | **1715 passed, 1 skipped, 9968 deselected**（249.93 s；`.scratch/mixed-dpi-cross-screen/green-keyword.log`） |
| 设置 + 架构（12 文件） | `pytest -q tests/test_settings_pet_tabs.py tests/test_settings_ia_first_cut.py tests/test_settings_compat_layering.py tests/test_settings_page_guide.py tests/test_settings_default_marks.py tests/test_settings_search_aliases.py tests/test_settings_scope_notes.py tests/test_settings_copy_lint.py tests/test_settings_sidebar_and_chrome.py tests/test_architecture.py tests/test_overlay_dead_switches.py tests/test_feature_modules_gating.py` | **265 passed**（243.55 s；`.scratch/mixed-dpi-cross-screen/green-settings-arch.log`） |
| 配置 + 清单 + 门控 | `pytest -q tests/test_config_schema.py tests/test_settings_cross_screen.py tests/test_feature_gate_guards.py tests/test_module_manifest.py` | **286 passed** |
| 设置域（含槽路由） | `pytest -q tests/test_settings_features.py tests/test_settings_slot_config_route.py tests/test_settings_and_resources.py tests/test_menu_layout.py tests/test_overlay_settings_command.py tests/test_settings_overlay_copy.py` | **240 passed** |
| 设置行（本刀新增） | `pytest -q tests/test_settings_mixed_cross_screen.py` | **11 passed** |
| 报告纪律 | `pytest -q tests/test_pr_report_discipline.py` | **301 passed** |

| 静态检查 | `python -m ruff check pet tests tools` | **All checks passed!** |
| 空白/冲突 | `git diff --check` | clean |
| 全量 | `python -m pytest -q` | **未跑**：按任务口径由 Lead 收口跑（本刀只跑聚焦与受影响族） |

断言有效性（没有放宽任何既有断言）：改动既有测试的只有两处**行序快照**与一处
**行数预算**——行序快照把"最后一行是 `cross_screen`"更新为"最后一行是
`mixed_cross_screen`、父开关在它之前"（强度不变）；行数预算 2674 → 2690 按
`AGENTS.md` 的规则带日期与理由上调。

## 七、已知限制与后续

1. **真实混合 DPI 双屏未验证**（本机只有一块屏）。撤销条件写进契约 §8：等真实双屏
   上跑通「可见 / 可点 / 拖过去 / 抛过去 / 过缝不闪 / 关机落盘」六条，才考虑改默认
   或去掉开关。在那之前它是默认关的试验能力，发布说明不许写成"已支持"。
2. **Linux 一律回退**：非 macOS 且拿不到原生窗口矩形即回退。理由是 Windows 与
   X11/Wayland 的逻辑桌面都可能不是连续平面，没有可信基准就不许跨屏。若将来要支持，
   先补"可信基准"的判据，不要放宽回退条件。
3. **过缝那一拍最多半只被本窗裁掉**（下一拍交给目标窗）。拖拽路径有只读投影，
   抛掷路径没有——观感上是极短的一次裁切，没有做投影（成本与复杂度都不划算）。
4. **既有成本热点**：`sprite.body_rect()` 在未命中几何备忘时 1.5 ms/次，被交接段
   每 tick 调用一次。与本次改动无关，登记待独立评估。
5. 三屏以上 / 垂直排列只有纯逻辑用例覆盖，没有实机。

## 八、风险与回滚

- **影响面**：只有 `pet/screen_host/{geometry,hosts}.py`、`overlay_shell` 的
  `_host_rects_local` / `_build` / `_place_sprite_in_physical_screen`，以及配置与
  设置面各一处。混合 DPR 之外的路径（单屏、全 1 倍多屏、关闭跨屏）行为逐位不变，
  由既有 1715 条 screen/cross/island 族用例 + 46 条设置/架构用例覆盖。
- **默认关**：`allow_cross_screen_mixed_dpr` 出厂 `False`，升级用户的盘上没有这个
  键 → 取默认关 → 与改动前逐位一致（含日志）。
- **回滚**：`git revert` 后无残留状态——唯一新增的持久数据是这个布尔键，旧代码读到
  它会当作表外键忽略（`Config` 的未知键不进白名单，不会报错）；活动区与窗口矩形的
  缓存都在进程内，不落盘。
- **工作树**：`pet/assistant/*` 与 `tests/test_assistant_panel.py` 有**另一个人**的
  未提交改动，本刀没有触碰，也没有把它们算进本报告的文件清单。
