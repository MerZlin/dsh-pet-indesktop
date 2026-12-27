# overlay_shell 宿主管理拆分：`pet/screen_host/` 宿主层 — 2026-10-24

> **基线**：`d86e5d97`（4.5.0 集成树 main HEAD，与 `D:/dsh-pet-wt-main` 同一 tree）
> **分支**：`refactor/45-c-overlay-hosts`（独立 worktree `D:/dsh-pet-wt-c-overlay`）
> **日期**：2026-10-24
> **范围**：6 个路径（实现 1 改 + 1 单文件改成 4 文件包、测试 1 新建、文档 2 含本文件）
> **关联**：4.5.0 交接 P1-C 第 3 项「`overlay_shell.py`：宿主管理归
> `pet/screen_host/`，shell 只留精灵编排；不为减行切碎」；上一位同族报告
> [`PR-REPORT-SETTINGS-DOMAIN-SPLIT-2026-10-24.md`](PR-REPORT-SETTINGS-DOMAIN-SPLIT-2026-10-24.md)

## 一、核心特性

`pet/overlay_shell.py`（7927 行）同时装着三类改动理由完全不同的事：**精灵编排**
（生灭/动画/点击/自言自语/音乐/黄金回旋/气泡/菜单/托盘/聊天）、**跨宿主调度**
（跨屏落位、拖拽移交）、以及**宿主管理**——宿主表与 `ScreenHost` 生命周期、每屏
窗口的创建与回收、屏热插拔、拓扑重排、屏集合/窗口矩形/活动区/跨窗坐标的归属。
本刀只动最后一类：把它整段搬进 `pet/screen_host/`，`OverlayShell` 只留前两类。

**用户可见行为零变化**：坐标数学、边界语义、跨屏开关口径、信号时序、生命周期
顺序一处未改；也不碰 #358 已修的 `_release_sprite_clip` 链。零变化的机器证据见
§二（逐方法搬移、所有权与依赖方向的守卫断言）与 §六（既有多屏族 751 条全绿）。

| # | 能力 | 说明 |
|---|---|---|
| 1 | `pet/screen_host/` 成为宿主层 | 由单文件 `pet/screen_host.py` 变包：`host.py`（宿主对象）/ `hosts.py`（宿主表与生命周期）/ `geometry.py`（屏与几何）/ `__init__.py`（公开面 + 边界契约） |
| 2 | 两个 mixin | `ScreenHosts` / `ScreenGeometry` 被 `OverlayShell` 继承（`class OverlayShell(ScreenHosts, ScreenGeometry, QObject)`），**不是**委托壳、不搬状态 |
| 3 | 70 个方法整段搬移 | 方法体逐字节搬运（只改了函数体内的相对导入层级与一词 `_screen_name`→宿主层实现），注释、docstring、行内顺序全部保留 |
| 4 | `overlay_shell.py` 严格下降 | `7927 → 6774` 行（**−1153**）：`+39 / −1192`，其中新增的 39 行全是"搬走了、新家在哪"的指路注释与 1 行 `_init_host_state(screen)` 调用 |
| 5 | 守卫用例 | `tests/test_overlay_host_layer_split.py`：公开导入路径 / 所有权唯一 / 依赖方向（含与 QObject API 不撞名）/ 热插拔所有权往返，共 7 条 |

**红线 / 不变量**：

- **公开名与导入路径不变**：`pet.screen_host.ScreenHost` 仍是那个类；
  `shell.overlay` / `shell._bounds` / `shell.hosts()` / `shell.host_for_sprite()` /
  `shell._create_host()` / `shell.handle_screen_added()` … 全部照旧可用（继承来的
  是**同一个函数对象**，断言见 §二）；
- **坐标与边界语义不变**：`_desktop_bounds` / `_screen_rect` / `_activity_rects` /
  `_probe_bounds` / `_geometry_plan` 的算式一字未动，注释里的故障记录（#302/#307/
  #310/#354）原样保留；
- **`_IS_MACOS` 仍是唯一口径**：宿主层按模块属性**现读**
  `pet.overlay_shell._IS_MACOS`，`monkeypatch.setattr(overlay_shell, "_IS_MACOS", …)`
  照旧生效（`tests/conftest.py` 的 `non_macos_overlay_topology` 与 macOS 专项用例
  都依赖它）；
- **依赖方向单向**：`overlay_shell → screen_host` 是模块级 import；反向只有两条
  **调用期**接缝（建窗取窗口类、macOS 判定取模块常量），由守卫断言钉住。

## 二、修改文件说明

`git diff --cached --numstat`（工作树，未提交前）：

```
39	1192	pet/overlay_shell.py
37	0	pet/screen_host/__init__.py
601	0	pet/screen_host/geometry.py
26	7	pet/{screen_host.py => screen_host/host.py}
765	0	pet/screen_host/hosts.py
239	0	tests/test_overlay_host_layer_split.py
```

外加本文件与 `docs/INDEX.md` 一行登记。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/overlay_shell.py` | +39 / −1192 | 减去 70 个宿主管理方法（含 4 段节标题、`_screen_name`、`mixed_dpr_notice`、`_TOPOLOGY_MAX_PASSES`）；加上：`_init_host_state(screen)` 一行、`ScreenHosts/ScreenGeometry` 导入、`_screen_name` 别名导入、类基改为 `(ScreenHosts, ScreenGeometry, QObject)`、类/模块 docstring 的宿主层指针与形态更正、4 处"新家在哪"的指路注释 |
| `pet/screen_host.py → pet/screen_host/host.py` | +26 / −7 | 宿主对象本体（`ScreenHost`）原样搬入包内；`from .sprite_*` 改 `from ..sprite_*`；模块 docstring 首段从"全进程一张合成窗"更正为当前两种形态（详见 §七）；新增 `screen_name()`（原 `overlay_shell._screen_name`，唯一实现） |
| `pet/screen_host/hosts.py` | +765 / −0 | `ScreenHosts` mixin：宿主表与访问器、建窗/接线/补窗/撤窗/拆窗、屏信号订阅与 DPR 重喂、三个热插拔入口、拓扑重排事务、`_init_host_state`、`_host_overlay_window`（新接缝）、`mixed_dpr_notice`、`_TOPOLOGY_MAX_PASSES` |
| `pet/screen_host/geometry.py` | +601 / −0 | `ScreenGeometry` mixin：屏集合与拓扑判定、跨窗坐标换算、窗口矩形与活动区、屏归属与 DPR 对齐、身体框↔矩形比例、已应用矩形/比例快照与回位、几何应用；`_is_macos()`（新接缝） |
| `pet/screen_host/__init__.py` | +37 / −0 | 包公开面：`ScreenHost` / `ScreenHosts` / `ScreenGeometry` / `screen_name` / `mixed_dpr_notice` + `__all__`；docstring 写清三层分工与"宿主层决定什么、壳决定什么" |

### 新增方法（**不是**搬移，是本刀新长的，逐个说明）

| 方法 | 为什么需要 |
|---|---|
| `ScreenHosts._init_host_state(screen)` | 宿主态那 31 行（`_hosts` / `_initial_screen` / `_screen_list` / `_cross_screen_allowed` / `_mixed_dpr_logged` / `_applied_screen_rects` / `_topology_txn` / `_geometry_save_after_txn` / `_multi_mode` / `_topology_recheck`）原本散在 `__init__` 里，与本层方法一一对应。整块搬成一个方法，字段赋值顺序与注释逐行保留，`__init__` 只剩一行调用（位置在 `self._config` 之后、`_build()` 之前——与原来逐行等价） |
| `ScreenHosts._host_overlay_window(screen)` | `_create_host` 原来直接 `ShellOverlayWindow(...)`。窗口类带菜单/拖放/单击与拖拽判别，属呈现面，留在壳里；本层向壳取窗口，故一条显式接缝。延迟导入（壳在模块级 import 本层） |
| `ScreenGeometry._is_macos()` | `_multi_window` 原来读模块级 `_IS_MACOS`。测试与 conftest 都用 `monkeypatch.setattr(overlay_shell, "_IS_MACOS", …)` 改它，所以宿主层必须**按模块属性现读**，不能另存快照。延迟导入 + 模块句柄缓存（见 §四的性能取舍） |
| `pet/screen_host/host.py::screen_name` | 原 `overlay_shell._screen_name`（屏的持久化身份）被三层共用，家在宿主层；`overlay_shell` 用 `from .screen_host import screen_name as _screen_name` 保持全部调用点一字未改 |

### 搬移等价性机器对账（74 个函数逐条）

用 AST 从基线（`git show d86e5d97:pet/overlay_shell.py`）与两个新模块里各取函数源码
逐字节比对（脚本一次性跑，不进仓库）：

```
moved methods compared: 74
byte-identical (no diff): 62
with differences: 12
```

74 = **71 个搬移**（70 个方法 + 模块级 `mixed_dpr_notice`）+ **3 个新长**
（`_init_host_state` / `_host_overlay_window` / `_is_macos`）。
**12 处差异逐条是**：

| # | 方法 | 差异 |
|---|---|---|
| 1 | `_init_host_state` | 新方法（原 `__init__` 里那 31 行） |
| 2 | `_host_overlay_window` | 新方法（新接缝） |
| 3 | `_is_macos` | 新函数（新接缝） |
| 4 | `_main_host` | docstring：更正"全进程只有这一张合成窗" |
| 5 | `_bounds` | docstring：两种形态下的边界口径 |
| 6 | `host_for_screen` | docstring：多窗下"不回落家宿主" |
| 7 | `_create_host` | docstring 一词（"唯一宿主"→"该屏的宿主"）+ 窗口类改走接缝 + 一处 noqa 说明 |
| 8 | `_wire_host` | 两条函数内相对导入 `.sprite_*` → `..sprite_*` |
| 9 | `_multi_window` | `_IS_MACOS` → `_is_macos()`（同一口径，按模块属性现读） |
| 10 | `_feed_screen_dpr` | 一处 noqa 说明（"同模块"→"宿主层与窗口"） |
| 11 | `_sync_sprite_screens` | 同上 |
| 12 | `_apply_geometry` | 同上两处 |

除此之外**没有一个字符变化**——算式、注释、行内顺序、异常处理全部原样。

### 职责归属（原来归谁 · 为什么搬 · 现在唯一归属）

| 职责块 | 原来归谁 | 为什么搬 | 现在唯一归属 |
|---|---|---|---|
| 宿主表与访问器（`_hosts` / `_main_host` / `hosts()` / `host_for_*` / `_host_of*`） | `OverlayShell` 属性面 | 它们是"进程里有哪几张窗"的唯一真相，壳只该问不该管 | `hosts.py` |
| 建窗/接线/补窗/撤窗/拆窗（`_create_host` / `_wire_host` / `_wire_sprite_removed_hooks` / `_adopt_new_host` / `_discard_partial_host` / `_dismantle_host`） | `OverlayShell._build` 一节的六个方法 | 每屏窗口的创建与回收是一个完整生命周期，混在精灵装配里没人能一次看全 | `hosts.py` |
| 屏信号与热插拔（`_wire_screen_signals` / `_connect_host_screen` / `_feed_screen_dpr` / `handle_screen_*` / `_fallback_screen` / `_migrate_to_screen` / `_refresh_tick_interval`） | `OverlayShell` 屏事件一节 | 信号订阅范围（**每张**宿主订阅**全部**屏）与拔插处置属于宿主集合的维护 | `hosts.py` |
| 拓扑重排事务（`_topology_needs_reconcile` / `_reconcile_hosts_for_dpi` / `_run_topology_pass` / `_reconcile_hosts_locked` / `_flush_deferred_geometry_save`） | `OverlayShell` 屏事件一节 | 事务的对象就是宿主集合与几何，不是精灵 | `hosts.py` |
| 宿主态初始化 | `OverlayShell.__init__` 内散落的 31 行 | 与本层方法同生共死，留在 `__init__` 里等于两个家 | `hosts.py::_init_host_state` |
| 屏集合与拓扑判定（`_seed_screens` / `_screens` / `_mixed_dpr` / `_scaled_multi_screen` / `_multi_window` / `_active_multi`） | `OverlayShell` 屏与几何一节 | 「单窗 ↔ 每屏一窗」的判据是几何归属，不是呈现 | `geometry.py` |
| 跨窗坐标换算（`_window_frame` 三件套 / `_sprite_pos_in`） | 同上 | 跨 DPI 换算的唯一基准，谁都不许再造第二份 | `geometry.py` |
| 窗口矩形与活动区（`_host_window_rect` / `_desktop_bounds` / `_screen_rect` / `_activity_rects` / `_host_activity` / `_probe_bounds` / `_virtual_work_area`） | 同上 | 「窗在哪、可站立域是什么」是宿主层的定义 | `geometry.py` |
| 屏归属与 DPR（`_screen_of_sprite` / `_screen_at_global` / `_advance_screen_sync` / `_sync_sprite_screens`） | 同上 | 逐只的屏归属与逐只 DPR 由宿主坐标决定 | `geometry.py` |
| 身体框↔矩形比例（`_body_ratio` / `_place_body_ratio`） | 跨屏一节（夹在 `_remap_sprite_ratio` 与 `_remember_sprite_screen` 之间） | 档案 rx/ry、换域回位、拆并宿主的成员交接全走这两条，是坐标契约而非精灵逻辑 | `geometry.py` |
| 已应用矩形与比例快照/回位（`_compute_screen_rect_in_host` / `_screen_rect_in_host` / `_remember_applied_screen_rect` / `_capture_screen_ratios` / `_restore_screen_ratios`） | 屏事件一节 | 定标的"旧值"就是上次应用的宿主几何 | `geometry.py` |
| 几何应用（`_sync_host_geometry` / `_apply_geometry` / `_geometry_plan`） | 屏事件一节 | 换域四步顺序（取比例→换域→写落点→同步原点）是宿主层协议 | `geometry.py` |
| 屏的档案名（`_screen_name`） | `overlay_shell` 模块级 | 三层共用（宿主层 8 处、壳 5 处），家在宿主层 | `host.py::screen_name` |
| 混合缩放文案（`mixed_dpr_notice`）、拓扑轮数（`_TOPOLOGY_MAX_PASSES`） | `overlay_shell` 模块级 | 只服务建窗与拓扑事务 | `hosts.py` |

### 留在壳里、**故意**没搬的（评审最可能问的几处）

| 名字 | 为什么不搬 |
|---|---|
| `_wire_host_overlay` / `_bind_feeding` / `_bind_bubble` / `_bind_position_listener` / `_rebind_bubble_follower` | 决定"窗口上呈现什么、谁吃拖放文件、气泡挂谁"——宿主层只决定"有哪张窗" |
| `move_sprite_to_screen` / `_place_sprite_at` / `_move_sprite_onto_screen` / `_remap_sprite_ratio` / `_remember_sprite_screen` | 跨宿主调度（哪只宠该在哪块屏），是壳的判断；坐标算式仍在宿主层 |
| 拖拽族（`_drag_domain_local` / `_hand_over_sprite` / `_place_sprite_in_physical_screen` / `_sync_drag_projection`） | 拖拽会话是精灵交互状态 |
| `_sync_bubble_origin` / `_host_bubble_followers` / `_all_bubble_followers` / `_end_drag` | 宿主几何变化之后**壳侧**要跟着动的呈现面（气泡原点、在途拖拽收尾）；调用方在宿主层，被调方在壳里，这正是分层后的正常接缝 |
| `_default_corner_pos` | 回答"这只的默认落点"，是精灵编排；`window_placement._default_corner_pos` 是它的历史对照 |
| `_island_screen_host` / `_rebind_island_host` / `attach_island` | 岛桥接线（呈现面）；`tests/test_island_shell_wiring.py` 还按类绑定它们 |
| `_apply_host_window_caps` / `_register_session_notifications` / `_on_suspend_changed` | 窗口能力与会话/电源，平台面 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_overlay_host_layer_split.py` | +253 / −0 | ① `pet.screen_host` 变包后公开符号与旧导入路径不变；② 70 个宿主管理方法**都由宿主层定义**、`OverlayShell.__dict__` 里没有第二份、`getattr` 取到的就是同一个函数对象；③ 源码级双向扫描（壳里不许再长出、宿主层必须定义）；④ 宿主层模块级不许 import 壳（+ 两条延迟接缝必须在）；⑤ 搬进来的名字不许与 QObject 的 API 撞名（mixin 在前会遮蔽 Qt 那一面，实测 74 个名字与 `dir(QObject)` 零交集）；⑥ 真壳 + 假双屏的**所有权往返**：补窗→移宠到副屏→拔屏交回（成员、`home_screen`、落在屏内）→再插回按有意归属回位 |

### 未改动（明确）

`pet/app.py`、`pet/chat/widgets.py`、`pet/modern_settings_dialog.py`、`AGENTS.md`、
`tests/test_architecture.py`（含行数预算常量）、`tests/test_module_manifest.py`、
`pet/overlay_window.py`（只有一行文档路径注释"`pet/screen_host.py`"未改，见 §七）、
`pet/tick_driver.py`、`pet/island/bridge.py`。`#358` 的 `_release_sprite_clip`
两条换角色收口逐字节未动。

## 三、实现要点

**为什么用 mixin 而不是组合（`self._hosts_mgr`）。** 宿主管理与精灵编排共享同一份
可变状态（`_hosts` / `_screen_list` / `_multi_mode` / `_applied_screen_rects` /
`_topology_txn`），且双向调用密集：宿主层建窗要问壳要窗口回调、拆窗要把成员交回
并重挂气泡；壳的几何路径要调宿主层的比例算式。组合方案要么把状态整体搬进 manager
（等于改 500+ 处 `self._xxx` 与全部测试替身，不是"零行为变化"），要么为每个方法写
2–3 行委托（约 200 行，`overlay_shell.py` 会**涨**，直接违反"只降不升"预算）。

mixin 让"搬家"落到类基上：`class OverlayShell(ScreenHosts, ScreenGeometry, QObject)`。
由此三条性质同时成立：

1. **公开与半公开名零变化**——`shell.overlay`（property）、`shell.hosts()`、
   `shell._create_host()`、`OverlayShell._x.__get__(fake_self)`（既有用例的写法）
   全部照旧，因为属性解析仍走同一个 `self`；
2. **所有权可机器验证**——被搬的方法在 `OverlayShell.__dict__` 里不存在，取到的
   就是宿主层那个函数对象（守卫用例按对象身份断言）；
3. **行数真下降**——零委托代码，`−1153` 行全部是搬走的实现。

**MRO 与 PySide6。** 本机实测两种基类顺序都能构造 QObject 子类；选
`(ScreenHosts, ScreenGeometry, QObject)` 让本项目的名字优先于 QObject 的同名项
（实际无冲突，已逐个核对 70 个名字与 QObject/QWidget API 无交集），并且
`super().__init__()` 仍直达 `QObject.__init__`（两个 mixin 不定义 `__init__`）。
最终 MRO 实测：`OverlayShell → ScreenHosts → ScreenGeometry → QObject → Object → object`。

**两条反向接缝，都放在调用期。**

- `hosts.py::_host_overlay_window`（`from ..overlay_shell import ShellOverlayWindow`）：
  窗口类是呈现面，家在壳里；只在建壳/补窗时调用，不在导入期。
- `geometry.py::_is_macos`（`from .. import overlay_shell`）：`_IS_MACOS` 必须仍是
  "改 `overlay_shell` 的模块属性就生效"的口径，否则 `tests/conftest.py` 的
  `non_macos_overlay_topology` 与 macOS 专项用例会失效——那不是测试细节，而是
  平台分支的唯一口径。

**`_screen_name` 的处理。** 它是屏的**持久化身份**（档案 `screen_name`、几何自存的
落地键、"这块屏是不是记忆里那块"的判据），被宿主层 8 处、壳 5 处使用。实现搬进
`host.py` 并改名 `screen_name`，`overlay_shell` 侧
`from .screen_host import screen_name as _screen_name` 保住所有调用点（含注释里
"`_screen_name` 口径"的引用）。

**被删掉的一个隐式再导出。** 原来 `pet/overlay_shell.py` 有
`from .screen_host import ScreenHost`，搬完后它不再使用该名字。全仓检索确认没有
`from pet.overlay_shell import ScreenHost` 这一用法（文档与 AGENTS 指向的是
`pet.screen_host.ScreenHost`，本刀保持），故移除这条未使用的导入，不留 F401 豁免。

## 四、性能分析

**方法（可复现）**：同一条脚本
`PYTHONDONTWRITEBYTECODE=1 QT_QPA_PLATFORM=offscreen python /tmp/bench_overlay_hosts.py`
在**基线树**（`D:/dsh-pet-wt-main`，HEAD `d86e5d97`，未改任何文件，禁写字节码）与
**拆分树**（`D:/dsh-pet-wt-overlay`）各跑一遍；`timeit` 取 5 次重复的最小值 / 次数，
`n=20000`（`_body_ratio` 因内部 `body_rect()` 较重用 `n=2000`）。场景：真
`OverlayShell` + 假双屏（`MAIN` 1920×1080@1.0、`LEFT` −1920..0@2.0，混合缩放 →
每屏一窗），`allow_cross_screen=True`。
环境：Windows、Python 3.13、PySide6（仓库锁定的那版）、offscreen。

| 指标（每次调用） | 基线 | 拆分后 | 归属 | 结论 |
|---|---:|---:|---|---|
| `_multi_window()` | 2.083 µs | 2.238 µs | 既有 | **+0.155 µs（+7%）**：新增一次 `_is_macos()`（模块句柄已缓存，0.10 µs） |
| `_desktop_bounds()` | 9.104 µs | 9.396 µs | 既有 | +0.29 µs：内部调 `_multi_window()` ×1，同上 |
| `_screen_of_sprite()` | 0.807 µs | 0.819 µs | **每拍热路径** | +0.012 µs：MRO 多一跳，噪声内 |
| `_active_multi()` | 0.073 µs | 0.077 µs | **每拍热路径** | 噪声内 |
| `host_for_sprite()` | 0.339 µs | 0.364 µs | 既有 | +0.025 µs，噪声内 |
| `hosts()` | 0.115 µs | 0.117 µs | 既有 | 噪声内 |
| `_body_ratio()` | 1136.4 µs | 1136.1 µs | 既有 | 无差异（数值由替身 `sprite.body_rect()` 主导） |
| `overlay` property | 0.427 µs | 0.474 µs | 既有 | +0.047 µs，噪声内 |
| 建壳（`_make_shell`，n=3） | 中位 37.4 ms | 中位 41.7 ms | 冷启动 | 两棵树自身样本跨度 36.7–48.8 / 39.2–51.0 ms，差异在噪声内 |

`_is_macos()` 单测：`from .. import overlay_shell` 每次 2.18 µs → 缓存模块句柄后
**0.099 µs**（`n=200000`，5 次最小）；改 `overlay_shell._IS_MACOS` 后下一次调用
立即读到新值（双向实测 `True/False` 都可见）。缓存的是**模块句柄**不是标志值，
所以补丁可见性一字未变。

**逐条回答**

1. **稳态开销有没有变化**：每拍（110 Hz）路径上的 `_screen_of_sprite` /
   `_active_multi` 实测 +0.012 / +0.004 µs，都在噪声内——多出来的是 MRO 一跳，
   没有新增函数调用。`_multi_window()`（几何/DPI/刷新率信号、拓扑事务、屏拔插时
   才调用，量级为每次会话几十次到几百次）每次 +0.155 µs，一次会话的累计增量上限
   约 0.03 ms。
2. **新增路径的绝对成本与触发频率**：`_host_overlay_window` 与 `_is_macos` 是唯一
   两条新调用；前者只随建窗（进程启动 + 拔插屏）跑，之后就是原来的构造路径（多一层
   普通方法调用，无可测差异）；后者每次 `_multi_window()` 一次，成本见上。
3. **新的系统调用 / 网络 / 磁盘 / 线程**：**零**。没有新增文件 I/O（档案/标记写入
   路径全部原样）、没有新线程/定时器/信号连接、没有网络。
4. **内存与缓存**：新增一个模块级 `_SHELL_MODULE` 引用（一个指针，不持有额外对象）
   与两处 `from ... import` 的 `sys.modules` 命中；没有新增缓存表、没有新增
   `QObject` 或 sprite 级生命周期延长。包比单模块多一层 `__init__`（多一次
   `sys.modules` 条目与 37 行模块对象），导入期一次性成本，未做冷导出的独立测量
   （两棵树的建壳时间差在噪声内）。

## 五、实机运行记录

**本机真实环境**（Windows、Python 3.13、PySide6、offscreen）：以下都是**真**
`QApplication` + **真** `OverlayShell` / `ScreenHost` / `BehaviorController` /
`SpriteCollisionWorld` / `ThrowPhysicsController` / `OverlayWindow` / `PetSprite`，
只有"屏"是假对象（本机只有一块物理屏）。

```
$ cd /c/Users/me && PYTHONPATH=D:/dsh-pet-wt-c-overlay QT_QPA_PLATFORM=offscreen \
    python -c "from pet.screen_host import ScreenHost, ScreenHosts, ScreenGeometry, screen_name; ..."
pkg ok: D:\dsh-pet-wt-c-overlay\pet\screen_host\__init__.py
ScreenHost: pet.screen_host.host.ScreenHost
empty name: ?                                  # 边界：无 name() 的替身
notice: 多屏缩放不一致（DPR [1.0, 2.0]）：
mro: ['OverlayShell', 'ScreenHosts', 'ScreenGeometry', 'QObject', 'Object', 'object']
  _create_host -> pet.screen_host.hosts
  _multi_window -> pet.screen_host.geometry
  hosts -> pet.screen_host.hosts
```

（换到**另一个 cwd** 导入，确认包形态在非仓库目录下同样成立。）

**热插拔所有权往返**（新用例，真壳 + 假双屏，全程事件驱动、无 sleep）：

```
py test_overlay_host_layer_split.py::test_hotplug_round_trip_keeps_host_ownership_and_members
PASSED  —— 初始 hosts=[MAIN, LEFT]，宠在 MAIN；
         move_sprite_to_screen(LEFT) → 归属与成员都到 LEFT；
         handle_screen_removed(LEFT)  → hosts=[MAIN]、left 出屏集合、host_for_screen(left) is None、
                                         宠交回 MAIN 且落在 MAIN 屏内；
         handle_screen_added(LEFT)    → hosts=[MAIN, LEFT]，宠按**有意归属**回到 LEFT。
```

**断言有效性（消融实验，临时注入缺陷后已还原）**：在 `overlay_shell.py` 的构建一节
临时插入一条委托版 `_dismantle_host`（`return super()._dismantle_host(...)`），重跑
守卫用例：

```
FAILED tests/test_overlay_host_layer_split.py::test_host_management_is_owned_by_the_host_layer
FAILED tests/test_overlay_host_layer_split.py::test_overlay_shell_source_has_no_host_management_definitions
（差异第一行：'_dismantle_host'）
```

还原后 7 条全绿——即"所有权唯一"这两条断言确实能区分"搬走了"与"壳里又长回来一份"。

**边界与失败路径的实机观察**：`screen_name(object())` → `"?"`（没有 `name()` 的替身
不抛异常）；`host_for_screen(不在枚举里的屏)` → `None`（`_dismantle_host` 后实测，
不回落家宿主）；`_is_macos()` 在仓库外 cwd 下同样读到 `overlay_shell._IS_MACOS`。

**无法自动验证 / 未验的部分**（不使用沉默代替结论）：

- **真双显示器、真实 DPI 混合、Windows 150%**：本机只有一块物理屏，全部多屏证据来自
  假屏 + 真 Qt 窗口对象；跨屏手感、缝上裁切、异 DPI 观感**没有实机证据**。这是既有
  技术债（交接 P3 第 10 条），本刀既不能推进也不能声称完成；
- **可见窗口 / GUI 截图**：按纪律不打开可见窗口（本机可能另有一份 4.4.0 实例在跑，
  且 offscreen 是测试口径），故没有真窗口截图；
- **macOS / Linux**：未验。`_is_macos` 的取值路径有单测（改标志立即可见），但
  macOS 上真机的"每屏一窗"分支没有跑过；
- **全量 pytest**：按指令**未跑**（只跑聚焦族），全量与总装留给集成者；
- **onedir 打包产物**：未构建。打包需要把 `pet/screen_host/`（4 个模块）纳入 PYZ；
  `tests/test_module_manifest.py` 的"声明目录不许有 `__init__.py`"规则与本包无关
  （`pet/screen_host/` 没有 `module.toml`，不是声明目录），但这只在源码树上验证过，
  没有在 PyInstaller 产物里验证过导入。

## 六、测试与验证

| 门 | 命令（cwd = `D:/dsh-pet-wt-c-overlay`） | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests tools` | `All checks passed!`（0 错） |
| 编译 | `python -m py_compile pet/overlay_shell.py pet/screen_host/*.py` | 通过 |
| 空白/冲突 | `git diff --cached --check` | 无输出（CLEAN） |
| 新守卫 | `pytest -q tests/test_overlay_host_layer_split.py` | **6 passed** |
| 交接指定的聚焦族（6 文件） | `pytest -q tests/test_overlay_shell.py tests/test_overlay_app_hosts.py tests/test_overlay_seam_passage.py tests/test_overlay_virtual_desktop.py tests/test_architecture.py tests/test_character_switch_clip_ownership.py` | **102 passed** |
| 同上 + 交付纪律 + 新守卫（8 文件） | 上一条再加 `tests/test_pr_report_discipline.py tests/test_overlay_host_layer_split.py` | **380 passed / 0 failed** |
| overlay / 跨屏 / 碰撞族合并跑 | `pytest -q tests/test_overlay_*.py tests/test_collision*.py tests/test_sprite_collision*.py tests/test_island_multiscreen_hosts.py tests/test_island_collision.py tests/test_drag_collision_velocity.py tests/test_multi_screen_interaction.py tests/test_agent_screen.py tests/test_architecture.py tests/test_character_switch_clip_ownership.py` | **751 passed / 0 failed**（83.4 s） |
| 其中多屏宿主族 | `tests/test_overlay_hosts_multiscreen.py`（71）、`test_overlay_independent_screens.py`、`test_overlay_screen_migration.py`、`test_overlay_cross_screen_switch.py`、`test_island_multiscreen_hosts.py`、`test_overlay_geometry_parity.py`、`test_cross_screen_coordinate_chain.py`、`test_multi_screen_interaction.py` | 77 passed（单独跑）+ 71 passed（单独跑） |
| 交付纪律（含全部历史报告） | `pytest -q tests/test_pr_report_discipline.py` | **271 passed**（本报告登记后；未登记时唯一红的就是本报告那一格，已修） |
| 功能门控 / 模块清单族 | `pytest -q tests/test_feature_gate_guards.py tests/test_feature_modules_gating.py tests/test_module_manifest.py` | **285 passed** |
| 依赖与打包体检 | `pytest -q tests/test_runtime_dependencies.py tests/test_screen_capture_packaging.py tests/test_agent_timeline.py` | **30 passed** |
| 断言有效性 | 消融注入 `_dismantle_host` 委托壳 → 2 条守卫红 → 还原后全绿 | 见 §五 |
| 全量 | — | **未跑**（按指令只跑聚焦族；总装由集成者按 P5 跑机器独占全量） |

新用例 7 条 = 公开面 2 + 所有权 2 + 依赖方向 2（含 QObject 撞名）+ 热插拔往返 1。

**门控落点随搬移自动跟随**：`cross_screen` 的唯一执行接缝落点
`feature_activation.is_active("cross_screen")` 原在 `overlay_shell.__init__`，本刀
随 `_init_host_state` 进入 `pet/screen_host/hosts.py:102`。`tests/test_feature_gate_guards.py`
与 `tests/test_feature_modules_gating.py` **未改一字**即全绿——落点分层按文件路径
判定，不需要为宿主层补目录规则（与设置页域拆分不同：那边新包会被误判成"设置页投影"，
这边宿主层本来就不是投影层）。`tests/test_module_manifest.py` 的"声明目录不许有
`__init__.py`"规则同样不受影响：`pet/screen_host/` 没有 `module.toml`，不是声明目录。

## 七、已知限制与后续

1. **一批搬来的 docstring 仍带"单窗时代"措辞**（例如 `_create_host` 的"家那块屏"
   表述、`_screen_rect` 注释里的"整桌面"）。它们描述的是**单窗形态**，在每屏一窗
   形态下需要读成"该屏"，本次**原样保留**（改注释容易，但会把"零行为变化"的 diff
   掺进语义改写，评审时无法一眼分辨）。已顺手更正的三处是直接影响本层可读性的：
   `_main_host`（家宿主 + 两种形态）、`_bounds`、`host_for_screen`（多窗下不允许
   回落家宿主），以及 `pet/screen_host/host.py` 首段（"全进程一张合成窗" →
   两种形态并存）。其余属文档清理批次，触发条件：下一次动这几个方法的语义时一并改。
2. **`pet/overlay_window.py:12` 的注释仍写 "`pet/screen_host.py`"**（现在是包）。
   一行文档路径，未改（该文件不在本刀范围）；同一句在 `pet/tick_driver.py:20` 用的
   是 `screen_host.ScreenHost`，仍然正确。
3. **`_is_macos()` 是平台判定的第二跳**。理想形态是把这个标志放进零 Qt 的
   `overlay_settings_command`（拓扑判定已经在那里），但 `_IS_MACOS` 在 3 个测试文件 +
   conftest 里被 monkeypatch，搬迁会改测试口径（"改测试迁就实现"禁止）。触发条件：
   有人愿意同时收拾那批用例时。
4. **`_host_overlay_window` 是唯一"壳 → 窗口类"的接缝**。若将来窗口类也搬进宿主层，
   这条接缝应删除而不是保留（现在留着是因为 `ShellOverlayWindow` 带菜单/拖放/气泡
   呈现面，搬它会把"呈现"带进"宿主"）。
5. **`pet/screen_host/hosts.py` / `geometry.py` 尚无行数预算**。`test_architecture.py`
   的行数红线目前只管 `window.py` 与 `modern_settings_dialog.py`；本刀不新增预算常量
   （新增预算需要同时改 AGENTS，不在本刀范围）。宿主层继续长大的触发条件：出现第三
   类与"窗在哪"无关的职责时，按 `hosts` / `geometry` 的边界再开模块。

## 八、风险与回滚

**影响面**：`OverlayShell` 的类基与导入路径（进程内所有 overlay 拓扑路径）。legacy
拓扑（`PetWindow`）完全不经过本层，零影响。

**风险与缓解**：

| 风险 | 缓解 |
|---|---|
| 某个调用点仍按"属性在 `OverlayShell.__dict__` 里"取方法（反射/`vars()`） | 全仓检索 `__dict__`/`__mro__`/`issubclass`/`OverlayShell.__` 无命中；`OverlayShell._x.__get__(fake)` 这种写法（`tests/test_island_shell_wiring.py`）对继承方法同样成立，且它用的三个名字没搬 |
| 相对导入层级搬错 → 运行时 `ModuleNotFoundError` | 由 751 条聚焦用例覆盖（`_wire_host` 的两条函数内导入、`feature_activation`、`BehaviorController` 等都是真 import）；`ruff F821` 兜模块级 |
| 循环导入（宿主层 import 壳） | 单向依赖 + 守卫用例；两条反向接缝在调用期 |
| `_IS_MACOS` 口径漂移 | 宿主层按模块属性现读；conftest 与 macOS 专项用例照旧通过 |
| 包 vs 单文件的导入歧义（残留 `pet/screen_host.py` 抢先） | 该文件已删除（`git status` 显示 rename），实测 `pet.screen_host.__file__` 指向包的 `__init__.py` |

**配置迁移**：无。不新增/不改任何配置键、档案字段、运行时文件。

**回滚**：`git revert <本提交>` 即回到单文件形态（新增的 `pet/screen_host/` 目录会
随之删除，`pet/screen_host.py` 恢复）。无落盘状态、无迁移脚本、无缓存需要清理；
`tests/test_overlay_host_layer_split.py` 会随 revert 一起消失，不会留下引用旧结构的
红用例。
