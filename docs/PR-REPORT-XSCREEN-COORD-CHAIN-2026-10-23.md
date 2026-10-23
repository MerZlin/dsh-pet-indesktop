# PR 报告：跨屏坐标链专项（2026-10-23）

> **基线**：`56db58d0`（集成 main = 4.5.0 总装）
> **分支**：`feat/4.5-cross-screen-coords`　**日期**：2026-10-23
> **范围**：6 个实现文件 + 3 个测试文件 + 本报告（实现 261 增 / 108 删，测试 351 行新增）
> **关联**：[跨屏过缝通行与落点吸附（2026-10-22）](PR-REPORT-CROSS-SCREEN-CORRIDOR-2026-10-22.md)、
> issue #286 / #307 / #310 / #354

## 一、核心特性

一份**坐标链诊断 + 三条修复**：把「Qt 逻辑坐标 ↔ 物理像素 ↔ 每屏 DPR ↔ 全局几何」
逐环钉死（探针在 `.scratch/xscreen-diag/`），修掉链上断掉的三环。用户报告的四个
症状里，两个是**已修症状的残留通道**（同一个语义只修了一条路径），两个是**新根因**。

| # | 症状 | 诊断结论 | 本次处置 |
|---|---|---|---|
| 1 | 主屏→副屏，屏幕下方一块像有堵墙过不去（副→主没有） | **拖拽路径已修**（4.4.0 过缝通行）；**漫游路径仍断**：行为控制器拿整桌面并集当可站立域 | 修（环3） |
| 2 | 低速移动靠近屏幕边缘像被黏住又弹回 | **抛掷路径已修**（`WALL_BOUNCE_STOP_VX`）；**漫游路径同 #1**：目标排进空洞 → 顶住磨完整个 clip 再换方向 | 修（环3，与 #1 同一根因） |
| 3 | 副屏上运动时沉到屏幕底边以下，静止又浮上来 | **抛掷路径已修**（`band_bounds` 纵向收窄）；**拖拽路径仍用纯并集外接** → 底边 = 并集最深的底 | 修（环2） |
| 4 | macOS 双 2x：副屏左半不可用、被判到主屏并瞬移 | **未修**：跨窗基准混用（逻辑原点 × 窗口 DPR） | 修（环5） |

**坐标链五环与各环的现状**（诊断结论，逐环有探针读数）：

| 环 | 内容 | 结论 |
|---|---|---|
| 0 | 窗口矩形 = 各屏 `availableGeometry()` 并集包围矩形（窗局部 = 全局 − 窗原点） | 正确（1:1 多屏唯一自洽的做法；非 1:1 走每屏一窗） |
| 1 | 活动区 = 每屏可用区平移到窗局部后的**矩形集合** | 正确 |
| 2 | sprite 钳制：多矩形域 + 拖拽/抛掷期放宽 | **断**（空放竖放的耦合缺失，见 §三.2） |
| 3 | 控制器单矩形边界（behavior/physics/probe） | **断**（behavior 拿并集 = 把空洞算成可站立区） |
| 4 | 屏归属 = 窗原点 + 身体中心 → 全局 → 哪块屏 | 正确（多窗拓扑下直接取宿主屏） |
| 5 | 跨窗 DPR 桥（原点 + 局部×DPR） | **断**（非 Windows 退回逻辑原点却仍乘 DPR） |

**红线 / 不变量**：

- 单屏、未开跨屏、全 1:1 缩放的机器：**逐位不变**（单矩形域恒等；`bounds_for`
  未接线时行为退回原 bounds）。
- 合成窗架构不动：仍是一张窗覆盖并集（混合缩放下每屏一窗，这是 4.3.4 起的既有
  拓扑，本次不改判定）。
- 抛掷与拖拽共用**一个**过缝通行域算式（唯一来源 `corridor_bounds`），不许两份拷贝。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/window_placement.py` | +35 / −1 | 新增纯函数 `corridor_bounds(screens, body)`：过缝通行域 = **左右并集外接、上下按身体 x 带的屏带**。这是环2 的唯一来源（拖拽 + 抛掷共用）。模块 docstring 补登记。 |
| `pet/pet_sprite.py` | +28 / −8 | ① `set_pos` 的拖拽/抛掷放宽域从「纯并集外接」改为 `corridor_bounds`（按**当次位置**现算，不靠壳层换域）；② 新增公开面 `standing_rect()`：多矩形域里离身体最近的那块屏（行为层单矩形口径的来源）。 |
| `pet/sprite_physics.py` | +6 / −21 | `_effective_bounds` 改调 `corridor_bounds`（算式逐位等价、去掉本地重复实现 `_united`，实测更快，见 §四）。 |
| `pet/sprite_behavior.py` | +33 / −7 | 新增 `bounds_for` 钩子 + `_bounds_of(sprite)`；`_plan_move` / `_facing_want` / `_clamp_into_bounds` 的 5 处 `self.bounds` 全部改走逐只解析（未接线 / 返回无效矩形时退回 `self.bounds`）。 |
| `pet/screen_host.py` | +18 / 0 | 建宿主时把 `behavior.bounds_for` 接到 `_sprite_standing_rect`（取 sprite 侧唯一实现 `standing_rect`，缺失/已销毁时返回 None 让行为层回退）。 |
| `pet/overlay_shell.py` | +141 / −71 | 环5：`_window_physical_origin` 改成**拿不到原生矩形返回 None**、新增 `_window_scale` 与唯一基准 `_window_frame(overlay) -> (origin, k)`；`_sprite_pos_in` / `_drag_domain_local` / `_place_sprite_in_physical_screen` 三个消费者统一走它（原实现把"逻辑原点"当"物理原点"用，双 2x 上差一倍）。环2 配套：`_relax_drag_domain` 单窗分支不再把域换成整窗（改由 `set_pos` 逐次现算）、新增 `_host_rects_local` / `_drag_corridor_local` / `_refresh_drag_domain`（多窗拖拽域每拍按当前位置刷新）。 |
| `tests/test_overlay_seam_passage.py` | +12 / −8 | 改契约：拖拽期间活动区集合**不变**（放宽由 `set_pos` 现算），断言补"松手后身体完整落在真实屏上"。 |
| `tests/test_overlay_virtual_desktop.py` | +11 / −5 | 同上（`test_drag_keeps_the_activity_set_and_relaxes_the_corridor_per_write`）。 |
| `tests/test_cross_screen_coordinate_chain.py` | +351（新） | 12 条坐标链回归，见 §六。 |

### 未改动（有意为之）

- `pet/window.py`（legacy/capture 路径）：`move_window_towards` 继续用 `band_bounds`，
  与 overlay 拓扑的差异是既有登记项（见 2026-10-22 报告），本次不动。
- `pet/sprite_edge_probe.py`：探头只用 `bounds` 的**左右缘**（`edge_side_at_rest` /
  `probe_target_x`），而并集的左右缘恒等于最外侧屏的左右缘，副屏与主屏的贴边判定
  因此本来就是对的；探头默认关闭（`edge_probe_enabled=False`），不引入未验证的改动。

## 三、实现要点

### 1. 环5：跨窗换算必须**两端同源**（症状 4，issue #354）

旧实现：

```
p_src = _window_physical_origin(src)   # 非 Windows → 退回 overlay.geometry().topLeft()（逻辑点）
d_src = src.devicePixelRatioF()        # 2.0
phys  = p_src + sprite.pos * d_src     # ← 逻辑原点 + 物理偏移：单位混用
local = (phys − p_dst) / d_dst
```

macOS 双 2x（主 (0,0)、副 (−1920,0) 逻辑）：副屏局部 1500 → `phys = −1920 + 3000 = 1080`
→ 主屏局部 `540`，而正确答案是 `−420`（纯平移）。后果逐条对上用户描述：

| 现象 | 机理（探针实测值） |
|---|---|
| 「副屏左半不可用」 | `_drag_domain_local` 用同一算式求各窗外接：两屏各 1920 逻辑宽，域只剩 **2880**（应 3840），副屏外侧那段在域外 → 拖不过去 |
| 「桌宠被判到主屏并瞬移」 | `_place_sprite_in_physical_screen` 把别家窗口的面算成 `origin + 逻辑宽 × 2`（两倍宽），副屏右半边的身体中心整块落进主屏的口袋 → 移交 + `set_pos` 钳位 → 瞬移 |

修法：**基准对象化**。`_window_frame(overlay)` 返回 `(origin, k)` 满足
`global = origin + local * k`，两种基准各自自洽：

- **物理基准**（Windows 且拿得到原生矩形）：`origin = GetWindowRect`（物理像素），
  `k = 窗 DPR`。混合 DPI 下 Qt 的逻辑桌面是 islands-of-screens（负原点屏报"原生
  原点 + 逻辑宽高"，#310 的现场），只能走物理像素——这条语义**保留不变**。
- **逻辑基准**（非 Windows / 拿不到原生矩形）：`origin = 逻辑全局原点`，**`k = 1`**。
  macOS 的逻辑桌面是连续平面（每屏逻辑尺寸 = 物理 / DPR），跨窗只是纯平移。

三个消费者（位置换算 / 拖拽域 / 落点判定）全部改用同一个 `(origin, k)`，因此
"一个逻辑基准 + 一个物理基准"的混用从**结构上**消失，而不是靠三处各打补丁。
`_window_physical_origin` 返回 `None` 也变成显式语义（"没有物理基准"），
`tests/test_overlay_hosts_multiscreen.py` 里既有的 monkeypatch（返回 `QPoint(0,0)`）
照旧走物理分支——Windows 语义有测试钉着。

### 2. 环2：过缝通行是**横放竖不放**（症状 3）

4.4.0 的结论是「通行域 = 各屏并集外接矩形（含空洞）」，但那只对**横向**成立：
并集外接的底边是**最深那块屏**的底。异高布局（主 1392 + 副 1032）上，副屏的宠
向下拖时，放宽域的底是 1391 → 身体可以整个进到副屏下方那条没有显示器的带里
（探针：body bottom 从 1031 一路到 **1159**），松手吸附再拉回 852——正是用户说的
「运动时沉到屏幕底边以下，静止又浮上来」。

`corridor_bounds` 把两轴拆开：

```
左右 = 并集外接（横向穿缝必须允许暂时在空洞里，否则缝是墙）
上下 = band_bounds(各屏, 身体) 的纵向部分（身体 x 带压到哪块屏，就按那块屏的地板）
```

数学上这是"过缝仍需可见"的最小放宽：任何被允许的位置，其身体 x 带必与某块真实屏
相交，因此**底边永远是某块屏的底**；而打通横向不需要纵向放宽（横向穿缝时身体
x 带会自然从 A 屏滑到 B 屏，地板线随之切换）。代价是过缝瞬间身体被抬到目标屏的
地板线上——一次可见的上移，比"隐形地滑过空洞再弹回来"好，且与抛掷路径 4.4.0 起
就有的行为一致（抛掷路径本来就是这么做的，探针：抛掷最深 1030 ✓）。

抛掷与拖拽共用同一函数：`ThrowPhysicsController._effective_bounds` 与
`PetSprite.set_pos` 都调 `corridor_bounds`，此后**不许**再出现第二份算式。

顺带修掉一处壳层耦合：`_relax_drag_domain` 单窗分支以前把 `_clamp_rects` 换成
"整窗一张矩形"，等于让放宽域**绕过** sprite 侧的语义。现在单窗分支不改域（放宽
在写位置那一刻现算，无 tick 延迟），多窗分支才换域（一张窗只承载一块屏，被拖的
身体必须能画到窗外的邻屏），并新增每拍按当前位置刷新（``_refresh_drag_domain``）。

### 3. 环3：控制器单矩形口径必须按**这只那块屏**（症状 1/2 的行走路径）

`BehaviorController` 只有 `bounds`（宿主 = 整桌面并集）。漫游规划
`body_reach(self.bounds.left(), self.bounds.right(), ...)` 与
`wander_target_y(..., self.bounds.top(), self.bounds.bottom(), ...)` 因此把
副屏下方 y∈[1032,1392) 的空洞算成可站立：

- 目标排进空洞 → 宠按 set_pos 钳在副屏底边，速度还在往下推 → 磨完整个 clip
  （「黏住」），下一次规划再换方向（「弹回来」）；
- 横向 `body_reach` 用并集左右，目标可以排到另一块屏上（与"漫游不改：目标点只在
  屏内"的 2026-10-22 SPEC 结论相矛盾）。

修法：`bounds_for` 钩子（`callable(sprite) -> QRect | None`）。`ScreenHost` 把它接到
`sprite.standing_rect()`（多矩形域里离身体最近的那块，实现仍在 `PetSprite` 一处），
返回 None / 空矩形时退回 `self.bounds`——单屏、测试替身、拿不到域时逐位不变。

## 四、性能分析

**方法（可复现）**：`python .scratch/xscreen-diag/bench_chain.py`（CPython 3.13.0,
Windows 11, PySide6 6.11.2, offscreen；每组 20 万次 × 5 轮取最小值）

| 指标 | 实测 | 归属 |
|---|---|---|
| 旧放宽域算式（纯并集外接，2 屏） | 1.52 µs/次 | 既有（拖拽路径） |
| 旧 `_effective_bounds` 内联算式（2 屏） | 16.93 µs/次 | 既有（抛掷，每 sprite 每拍） |
| 新 `corridor_bounds`（2 屏） | 11.54 µs/次 | 新增唯一来源 |
| 新 `corridor_bounds`（单矩形） | 8.78 µs/次 | 新增 |
| `_window_frame`（逻辑基准，含一次 `winId` 取原生矩形失败） | 6.78 µs/次 | 新增 |
| `_window_scale` | 0.18 µs/次 | 新增 |
| `_bounds_of`（接线 / 回退） | 2.48 µs / 0.86 µs | 新增（仅在规划/朝向/兜底钳制时调用） |

**结论**：

1. **稳态开销**：单屏 / 未开跨屏的机器**零变化**——`corridor_bounds` 只在
   `_clamp_rects` 多于一块屏时才进；`bounds_for` 未接线时 `_bounds_of` 只多一次
   `None` 判断（0.86 µs，且只在规划/朝向/兜底三步调用，不在每拍热路径上）。
2. **抛掷积分路径变快**：`_effective_bounds` 从 16.93 µs → 11.54 µs（−32%），
   因为原实现把 `QRectF→QRect` 转了两遍（`_united` 一遍、`DesktopArea.screens` 又
   一遍）。抛掷期每 sprite 每拍一次，110Hz 单 sprite 约 1.3 ms/s → 0.9 ms/s。
3. **拖拽路径新增约 +10 µs/次位置写入**（1.52 → 11.54 µs）。拖拽期位置写入频率
   = 鼠标事件率上限（高回报率鼠标实测可比刷新率高一个量级，按 1000 Hz 极端值算
   ≈ 10 ms/s = 1% 单核；110Hz tick 常态下 ≈ 1.1 ms/s ≈ 0.1%）。这是本次唯一的
   净增加，且只在"拖着宠走路"这一段时间内存在。
4. **没有新增系统调用/网络/磁盘/线程**：`GetWindowRect` 的调用次数不变（同一批
   消费者，改的是取到值之后的算式）；逻辑基准分支反而**省掉**一次 `GetWindowRect`
   失败调用的解释成本（失败时直接返回 None，不再算 fallback 点）。`_refresh_drag_domain`
   每拍多一次 `corridor_bounds`（11.5 µs），只在多窗拓扑 + 拖拽中运行。
5. **内存**：无新增持久对象。`corridor_bounds` 只用栈上 `QRect`；`standing_rect`
   复用 `_settling_rect` 的现算路径，不缓存、不注册监听。

## 五、实机运行记录

**本机（Windows 11, 单屏 2560×1440@100%）**：`python .scratch/xscreen-diag/probe_real_screens.py`

```
平台 = win32　屏数 = 1　Qt = windows
[屏] #0 'H27T22S' dpr=1 geometry=0,0,2560x1440 available=0,0,2560x1392
     native=(0, 0, 2560, 1392)  dpi={'dpi': 96, 'scale': 1.0, 'awareness': 2}
     monitor={'rcMonitor': (0, 0, 2560, 1440), 'rcWork': (0, 0, 2560, 1392)}
     frame(origin=0,0, k=1)
[窗口] 并集包围矩形（单窗拓扑的窗口）= 0,0,2560x1392
  活动区 'H27T22S' = 0,0,2560x1392
```

结论：本机 DPR=1、`awareness=2`（per-monitor aware），`GetWindowRect == Qt geometry`
→ 物理基准与逻辑基准在 1:1 单屏上**恒等**，这正是"单屏逐位不变"的现场证据。
**真机多屏 / 双 2x 的数据本机无法产生**（只有一块屏），见 §七 的待验证清单。

**实机无法自动验证的两项及理由**：

| 能力 | 为什么不能自动 | 已做的排查证据 |
|---|---|---|
| 跨屏拖/抛的**手感**（过缝瞬间的上移、吸附落点） | 需要两块真实显示器 + 真实光标轨迹；offscreen 的鼠标事件不经过 OS 光标约束，无法代表手感 | 探针脚本可打印真机每步位置；`.scratch/xscreen-diag/diag_chain2.py` 在 offscreen 下已能逐帧复现"沉底 1159 → 松手 852"与修复后"1031" |
| macOS 双 2x（#354） | 本机是 Windows 单屏；macOS 的 `devicePixelRatioF` 与原生矩形口径只有真机能读到 | 逻辑基准的数学正确性用单测钉住（纯平移、域宽 3840）；真机读数由探针脚本 `[窗] frame(...)` 的 k 值回执 |

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/` | All checks passed |
| 新建回归（新增 12 条） | `pytest -q tests/test_cross_screen_coordinate_chain.py` | **12 passed**；同一套用例在基线 `56db58d0`（仅回退 `pet/`）实跑 **11 failed**（先红后绿，红因逐条见下；第 12 条 `corridor_bounds` 纵向堆叠属性为新增守卫，基线 ImportError） |
| 跨屏 + overlay 族 | `pytest -q tests/test_cross_screen_corridor.py tests/test_overlay_hosts_multiscreen.py tests/test_overlay_virtual_desktop.py tests/test_overlay_seam_passage.py tests/test_sprite_physics.py tests/test_sprite_dpr.py tests/test_window_dpr_signals.py tests/test_overlay_independent_screens.py tests/test_multi_screen_interaction.py tests/test_overlay_screen_migration.py tests/test_cross_screen_coordinate_chain.py` | **219 passed** |
| 全量 | `QT_QPA_PLATFORM=offscreen python -m pytest tests/ -q -p no:randomly` | **10237 passed / 18 skipped / 0 failed**（2416.86 s，40:16，本机 CPython 3.13.0 + PySide6 6.11.2；日志 `.scratch/xscreen-diag/full-suite.log` 摘录见下） |
| 架构红线 + 交付纪律 | `pytest -q tests/test_architecture.py tests/test_pr_report_discipline.py` | **257 passed** |

**全量日志尾行（原文）**：

```
10237 passed, 18 skipped, 3135 warnings in 2416.86s (0:40:16)
```

**先红后绿的红因（基线实跑输出摘录）**：

| 用例 | 基线失败原因 |
|---|---|
| `test_macos_dual_2x_pos_mapping_is_a_plain_translation` | `assert 540.0 == -420.0 ± 1`（原点被 DPR 放大一倍） |
| `test_macos_dual_2x_pet_on_the_secondary_is_never_handed_to_the_primary` | `副屏局部 x=900 被误判到主屏`（`True is not False`） |
| `test_macos_dual_2x_drag_domain_spans_both_screens` | `assert 2880.0 == 3840.0 ± 2`（域缩到半张桌面） |
| `test_drag_cannot_sink_below_the_short_screen` | `拖拽期身体下缘最深 1159，越过副屏底边 1031` |
| `test_drag_still_crosses_the_seam_sideways` | `过缝后身体下缘 1329 仍在空洞里` |
| `test_behavior_plans_never_target_the_hole` | `漫游目标 y=1040.0 越出副屏（body 高 180）` |
| 其余 5 条（`corridor_bounds` / `_bounds_of` / `standing_rect` / 回退分支 / Windows 物理基准守卫） | 基线无对应 API（`ImportError` / `AttributeError`）——新面 + §三 的守卫 |

## 七、已知限制与后续

1. **需要真机数据的两项**（探针已备好，见 `.scratch/xscreen-diag/probe_real_screens.py`）：
   - 症状 1/2/3 的验收屏布局（主 2560×1440 + 副 1920×1080 顶对齐）的真机 `[活动区]`
     与 `corridor` 输出；
   - macOS 双 2x 的 `[窗] frame(origin, k)`：**k 必须是 1.0**；若仍为 2.0 说明该机器
     走了物理基准（即 `GetWindowRect` 在该平台意外可用），需要另行核对。
2. **多窗拓扑的拖拽域仍按"每拍刷新"**（最多一个 tick ≈ 8–16 ms 的滞后），单窗拓扑
   是逐次写位置现算、无滞后。若真机在混合缩放机器上仍看到缝上一帧的越界，可以按
   单窗的做法改成 `set_pos` 内现算（需要把"各屏在本窗局部的矩形"缓存到 sprite 上）。
3. **边缘探头的竖直边界仍是宿主并集**（`probe_clamp_bounds` 用 `_bounds`）。探头只用
   左右缘判定，横向并集 == 最外侧屏边缘，故本次判定无影响；若将来探头增加上下缘
   行为，需要与环3 同步改造。
4. **legacy/capture 路径**（`pet/window.py`）语义未对齐（仍 `band_bounds`），属既有
   登记项。
5. 「过缝瞬间身体上移」的观感未做动画（可以后续做成短 tween，触点在
   `set_pos` 的放宽域切换处）。

## 八、风险与回滚

- **影响面**：仅 overlay 拓扑的跨屏几何路径；单屏/未开跨屏/legacy 逐位不变。
  无配置键增删、无落盘格式变化、无迁移。
- **风险点**：`corridor_bounds` 改变了拖拽期的可达集合——如果用户的布局是"错位且
  部分重叠"，过缝时会有一次身体上移（可见）；已在 §三.2 论述这是刻意取舍。
- **回滚**：`git revert` 本次提交即可（无残留状态：不新增文件到用户目录、不改档案
  键）。三个测试契约改动会随之回退。
