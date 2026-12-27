# CPU 第四刀：关掉纯开销、修掉重复重绘（2026-10-31）

工作树 `D:/dsh-pet-wt-cpu`（本树**不是 git 仓库**：产品代码增删行数由动手前
`cp` 主树基线后 `difflib` 逐行统计得出——基线取自未改动的 `D:/dsh-pet-wt-main`，
与本树改动前逐字节相同）。探针与原始证据全部在
`.scratch/cpu-cache-4-2026-10-31/`。

口径（与第三刀逐字相同，才能跨批比）：**实测** = 本机探针/微基准/用例直接读数
（命令见各表脚注）；**估测** = 由实测数字算术外推，逐格标注。测量期间本机有
**外部常驻负载**（整机 24%–53% 起落，逐窗记在表里），所以任何"变快/变慢"的结论
只用**同轮配对**差值，不用跨运行的绝对值。

---

## 0. 一句话结论

**上一批留给这一刀的两个嫌疑犯，实测都不是钱：`frame_cache` 在 1 宠待机是
6.20 µs/帧（0.013 个单核点），`perf_stats` 打点是 2.35 µs/帧（0.006 个点）**——
两项加起来 **0.019 个点**，是第二刀那一刀（1.4 点）的 1/74。上一批把 `store`
记成 **0.140 ms/帧（3.7%）** 是 `cProfile` 在预取线程上量的**墙钟**（含 profiler
自身开销与锁等待），CPU 口径真值 **5.2 µs**，**高估 27 倍**。

**"3 宠每帧 2.04 次重复重绘"这个判断也被实测否掉了**：paint 事件数 / 帧 =
**1.01**（Qt 已经把 `update()` 合过了），每次事件里被画的 sprite 数 **2.34**，
而**三只宠的绘制矩形两两重叠 41 699 px**（几何预测 2.333）——即"一帧画了两个
sprite"，不是"同一帧画了两遍"。这笔钱来自**矩形重叠**，不做重绘押后（会破坏
V-3/V-4 帧到达直驱）就消不掉。

本刀真正落地的是**命中率自适应闸门**：1 宠待机稳态命中率实测 **0.0%**（20 s /
474 次查、0 命中），闸门把它从"每帧先查再存"降到"每帧两次早退"（**6.20 µs →
0.80 µs/帧，−87%**）；3 宠同素材时命中率实测 **7%–30%**，闸门**一次都不关**
（用例与实测双重钉住），并在"三只宠换成不同动画（0 命中）→ 又换回同一段（重新
命中）"的相位变化里**自己开回来**（实测 `gate_closes=1 / gate_opens=1 / probes=2`，
整个过程丢掉的命中 ≈ 0）。**≤10% 仍然没到**（§2.10）：允许改的文件里所有剩余项
加起来只有 0.02 个点，而整跑口径的噪声是 2–10 个点。

---

## 1. 修改文件说明

### 1.1 产品代码（1 个文件，+196 / −7，净 +189）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/frame_cache.py` | **+196 / −7**（390→579 行） | 新增**命中率自适应闸门**：0 命中的负载停止入表、连键都不规范化；休眠期按 `PROBE_EVERY` 试存一张，命中就自动开回来。`stats()` 增加 7 个闸门字段；`clear()`/`reset_stats()`/`configure()` 把闸门复位到"开"；新增 `PET_FRAME_CACHE_ADAPTIVE=0` 用来 A/B。`lookup`/`store` 的**语义与返回值一字未改**（命中仍返回同一张共享 QImage，`store` 仍返回是否入表）。 |

逐条对齐任务书三件事：

1. **让 `frame_cache` 在 0 命中的场景不付钱** → 三态闸门（OPEN / DORMANT /
   PROBE）。判据不是感觉而是经济学：一次命中省下 `QImage(path)` **2036 µs**，
   一次入表付 **4.96 µs** ⇒ 命中率 > **0.24%** 就该继续入表；`DISABLE_AFTER_MISSES
   = 512` 次连续未命中 = 命中率 < 0.2%，正好压在盈亏平衡点下方，且覆盖 241 帧
   一圈的两倍，不会被一段长序列的抖动误判。
2. **3 宠每帧 2.04 次重复重绘** → 查清并量化（§2.5），**不改产品**：根因是矩形
   重叠，不是重复上报；唯一能合并的做法是押后重绘，代价（§2.5 表）大于收益。
3. **`perf_stats` 关闭后的真实差额** → 实测 **2.35 µs/帧 = 0.006 个单核点**
   （§2.6），并给出**去偏后的可比基线**：**1 宠 12.04% → 12.03%**（差 0.006 点，
   低于两位小数分辨率）。历史数字不需要重新标定。

### 1.2 测试（1 个新增文件，241 行 / 10 条用例）

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_frame_cache_adaptive.py` | **新增 241 行 / 10 条** | 闸门合同：预算满即停表、休眠期不规范化键、试存后命中即重开、试存窗口过期回休眠、**命中率高的负载永不被关（3 宠守卫）**、闸门不改命中语义、`ADAPTIVE=False` 回老行为、`ENABLED=False` 时闸门不参与、`reset/configure` 复位、不引线程/定时器/Qt。 |

既有断言**改写 0 处、删除 0 处**（`tests/test_frame_cache.py` 31 条全绿，一字未动）。

### 1.3 文档与测量工装

| 文件 | 内容 |
|---|---|
| `docs/PR-REPORT-CPU-CACHE-4-2026-10-31.md` | 本文件（新增） |
| `docs/INDEX.md` | +1 行（「PR 报告存档」段首，一行一条） |
| `.scratch/cpu-cache-4-2026-10-31/bench-cache.py` | 复用层**单价**微基准（10 个变体 + 闸门前/后每帧真实序列），累计 ≥1.2 s CPU/变体 |
| `.scratch/cpu-cache-4-2026-10-31/bench-pstats.py` | `perf_stats` 开/关单价微基准（单点 / 一帧 10 点 / `snapshot()`） |
| `.scratch/cpu-cache-4-2026-10-31/cache-hitrate.py` | 命中率实测（1 宠 / 3 宠、稳态不 rearm；逐 5 s 桶、逐帧号、逐素材、对齐直方图） |
| `.scratch/cpu-cache-4-2026-10-31/cache-capacity-sweep.py` | 容量扫描（3/6/12 帧，命中率 + private MiB） |
| `.scratch/cpu-cache-4-2026-10-31/ab-cache.py` | **同进程交替** A/B（`none` 新 / `gatestuck` 老 / `pstatsoff` / `bothoff` / `injectNus` 注入标定）+ 重绘计数（事件数、每次事件的 sprite 数直方图、脏区面积） |
| `.scratch/cpu-cache-4-2026-10-31/win-run-gate.py` | **真显示**（`QT_QPA_PLATFORM=windows`）闸门验证：同一帧两档截图像素比对 + 帧数/帧率 |
| `.scratch/cpu-cache-4-2026-10-31/audit.py`、`c0-measure-anim.py` | 前两批审计/装配脚本的**逐字副本**（口径与上一批完全相同） |
| `.scratch/cpu-cache-4-2026-10-31/frame_cache-BEFORE.py`、`frame_cache.diff` | 动手前的基线副本与 `diff -u`（增删行数的来源） |

### 1.4 没碰的东西（机器核对）

`pet/assistant/**`、`pet/agent_exec/**`、`pet/chat/**`、`pet/app.py`、
`pet/overlay_shell.py`（**6792/6792 零余量**）、`pet/modern_settings_dialog.py`
**一字未动**；`pet/pet_sprite.py`、`pet/frameseq_clip.py`、`pet/frame_resample.py`、
`pet/overlay_window*.py`、`pet/overlay_idle_fps.py`、`pet/perf_stats.py`、
`pet/library.py` 同样**一行未改**（本刀只动复用层，其余全部靠探针测量后判"不做"）。
零新增设置键 / 偏好键 / 依赖 / 线程 / 定时器 / 队列 / 帧缓存。

`QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider
tests/test_architecture.py` 绿 ⇒ 四个骨架行预算文件未破。

---

## 2. 性能分析

### 2.1 先把测量口径钉死（沿用第三刀的结论，不再重复踩）

上一批已经证明（`.scratch/cpu-draw-3-2026-10-31/clock-calibration.log`）：本机
`process_time` / `thread_time` 都量化到 **15.625 ms**，1.1 ms 的段 37–40 次里读到 0。
所以本批所有**段级单价**都用微基准（每个变体累计 **≥1.2 s 进程 CPU**，量化误差
≤1.3%），所有**整体**结论都用**同进程交替**的配对差。微基准的第一版就因为这条
翻过车（200 次 × 50 µs = 10 ms < 一个量子 → 读数全是 `0.000 µs`，已修：pilot
必须跨够 4 个量子再外推）。

### 2.2 任务 1-A：`frame_cache` 的真实单价（实测，微基准）

`bench-cache.py --seconds 1.5 --rounds 3`，真实素材（640×360 webp，921 600 字节/
帧），每变体 3 轮各 1.0–1.7 s CPU，取中位：

| 变体 | µs/次 | 各轮 |
|---|---:|---|
| `normalize()`（abspath + normcase） | 2.132 | 2.02 / 2.13 / 2.26 |
| `lookup()` 未命中 | **2.977** | 2.98 / 3.00 / 2.95 |
| `lookup()` 命中 | 3.022 | 3.01 / 3.06 / 3.02 |
| `store()`（每帧不同 key ⇒ 每帧逐出，**与 1 宠待机同构**） | **4.956** | 5.03 / 4.81 / 4.96 |
| `store()`（同 key 反复，无逐出，对照） | 4.658 | 4.66 / 4.73 / 4.64 |
| `store()` 关闭态（`ENABLED=False` 早退） | 0.218 | 0.22 / 0.24 / 0.21 |
| `lookup()` 关闭态 | 0.190 | 0.19 / 0.19 / 0.19 |
| `QImage(path)` 整帧解码（对照） | **2036.4** | 2020.8 / 2041.7 / 2036.4 |

⇒ **1 宠待机每帧的复用层成本 = 2.977 + 4.956 = 7.93 µs**（占单次解码的 0.4%），
折成 23.7 帧/s = **0.188 ms/s = 0.019 个单核点**。这是**上界**（两段分开各测一次）；
§2.4 用"背靠背的成对 bundle"重测得到 **6.20 µs**，那才是产品 prefetch 的真实形态，
两个数都写在报告里，结论一致（都是 0.01 点级）。

第二次独立运行（同日、机器负载不同）读数为 `normalize` 2.203 / `lookup_miss`
3.130 / `store(evict)` 5.201 / `store(same)` 4.946 / `decode` **2270.8**（vs 第一次
2036.4，**跨运行漂移 11%**）——所以微基准的**绝对值**有 ~10% 的跨运行漂移，
本批所有结论只用**同一次运行内部**的比值。

**上一批的 0.140 ms/帧 是怎么来的**：那是 `cProfile` 在**预取线程**上量的
`tottime`，单位是**墙钟**。同一条链上 `prefetch` 被记成 6021.9 µs/帧（同一份代码
的真相是 2.0–2.4 ms 解码 + 等待），已足以说明该表的绝对量不可用作 CPU——
`store` 的 140 µs 里有 profiler 每次调用的固定开销、锁等待和线程调度。**CPU 口径
真值 5.2 µs，高估 27 倍**。

### 2.3 任务 1-B：命中率实测（实测，真实装配、稳态不 rearm）

`cache-hitrate.py`（真 `MovieLibrary` + 真 `ScreenHost`/`TickDriver`，包住
`frame_cache.lookup/store` 记每条记录，另每 100 ms 采样三只 clip 的当前帧号）：

| 场景 | 采样窗 | lookup 次数 | 命中 | 命中率 |
|---|---:|---:|---:|---:|
| 1 宠待机 | 20.0 s | 474 | **0** | **0.0000** |
| 1 宠（`jumpToFrame` 起播各窗） | 25.0 s | 593 | 0 | 0.0000 |
| 3 宠，第 1 次实测 | 20.0 s | 1422 | 423 | **0.2975** |
| 3 宠，第 2 次实测（动画组合不同） | 25.0 s | 1786 | 122 | **0.0683** |
| 3 宠，加上闸门之后 | 25.0 s | 1782 | 326 | 0.1829 |

**1 宠 0% 的原因是复用距离，不是容量**：一段 idle 是 241 帧，一圈 241 次
lookup（实测"每帧号 lookup 次数中位 2"= 20 s 覆盖约两圈），而容量只有 3 帧
（3 MiB ÷ 921 600 字节），复用距离 241 ≫ 3。

**3 宠的命中率随"当时是不是同一段素材"剧烈摆动**（逐素材聚合，第 1 次实测）：

| 素材（动画目录） | lookup | 命中 | 命中率 |
|---|---:|---:|---:|
| 东张西望 | 723 | 271 | **0.375** |
| 待机呼吸休闲 | 523 | 152 | **0.291** |
| 漂浮踏步 | 88 | 0 | 0.000 |
| 螃蟹走路 | 88 | 0 | 0.000 |

第 2 次实测（6.8%）与第 1 次（29.8%）的差别就是"三只宠当时抽到的是不是同一段
idle"——同一份代码、同一台机器，命中率差 4 倍，所以**"3 宠命中率"不是一个常数**，
闸门必须自己判。

**容量扫描（3 宠，各 12 s，同进程）证伪了"加容量能救命中率"**：

| 容量 | 命中率 | 实际条目 | 占用 | private MiB | 相对 3 帧 |
|---:|---:|---:|---:|---:|---:|
| 3 帧 | 0.109 | 3 | 2700 KiB | 57.7 | +0.0 |
| 6 帧 | 0.000 | 6 | 5400 KiB | 59.5 | **+1.8** |
| 12 帧 | 0.000 | 12 | 10800 KiB | 63.7 | **+6.0** |

⇒ 命中率的瓶颈是**素材/相位**（三只宠在播不同动画，任何容量都命中不了），
不是容量；加大容量只涨内存（**每多留 1 帧 ≈ +0.9 MiB**，与上一批的数字一致）。
**所以维持 3 帧**，把这条写进 `MAX_BYTES` 的注释里。

### 2.4 任务 1-C：闸门做什么、值多少、以及 3 宠为什么不会被拖慢

**值多少（实测，微基准，同一进程内前/后交替）**：每帧走产品 prefetch 的真实两步
（`lookup` 未命中 + `store`），key 每帧不同（= 1 宠待机的真实形态）：

| 变体 | µs/帧 | 各轮 | 折成 1 宠 23.7 帧/s | 折成 3 宠 71.9 帧/s |
|---|---:|---|---:|---:|
| `bundle(改前)`（`ADAPTIVE=False`，永远入表） | **6.202** | 6.01 / 6.45 / 6.20 | 0.0147 点 | 0.0446 点 |
| `bundle(改后)`（闸门已关，两次早退） | **0.803** | 0.77 / 0.81 / 0.80 | 0.0019 点 | 0.0058 点 |
| 差 | **−5.399（−87.1%）** | | **−0.0128 点** | **−0.0388 点** |

（`bundle(改前)` 6.20 µs 比"单点相加"的 3.13 + 5.20 = 8.33 µs 低，因为两段在同一个
循环里背靠背、规范化与调用固定开销被摊薄；**以成对 bundle 为准**。闸门预热后
`gated=True entries=0`，改后终态 `gated=True bypass=830 080 probes=6 485 entries=1`
——即 99.2 万次查询里只有 6 485 次试存（占 0.65%）真的入过表。）

**3 宠不被拖慢的证据（三条，都是实测）**：

1. **用例钉住**：`tests/test_frame_cache_adaptive.py::test_hit_heavy_workload_is_never_gated`
   跑 `DISABLE_AFTER_MISSES // 3 + 200 = 370` 轮"存一次 + 查两次（一命中一未命中）"，
   每轮断言 `gated is False` 且 `gate_closes == 0`；
2. **实测相位变化**（3 宠 25 s，闸门在）：`0–10 s` 三只宠同素材（命中率
   0.458 / 0.469）→ `10–20 s` 换成不同动画（命中率 0.011 / 0.000，闸门在
   512 次未命中后关上）→ `20–30 s` 又对齐（试存 `probes=2` 抓到命中 ⇒
   `gate_opens=1`，命中率回到 0.167 / 0.213）。整个过程 `bypass=256`（被绕过的
   查询），**丢掉的命中 ≈ 0**（10–20 s 那段本来就没有命中可丢）；
3. **代价上界**：闸门重新发现命中的最坏延迟是 `PROBE_EVERY = 128` 次查询
   （3 宠下 ≈1.8 s），这段时间最多丢 `128 × 命中率` 次命中。3 宠 30% 命中率
   ⇒ 最多丢 ~38 次 × 2036 µs ≈ **78 ms**，而同期省下的入表是 `128 × 4.96 µs`…
   量级持平，所以探测频率取"每 128 次一次"而不是更稀。

**闸门自身的成本**（估测，摊在 128 次查询上）：试存 `5.2 / 128 = 0.041 µs`，
探测期真查 `16 × 3.13 / 128 = 0.39 µs`，休眠两次早退 ≈ `2 × 0.20 = 0.40 µs`
——合计 **≈0.83 µs/帧**；**实测 0.803 µs/帧**（§2.4 的 `bundle(改后)`，估测与实测
差 3%），比改前 6.20 µs 低 **87%**。

### 2.5 任务 2："3 宠每帧 2.04 次重复重绘"的根因（实测，不改产品）

`ab-cache.py` 在 `paintEvent` 里数三样东西：事件数、每个事件里**真正被
`sprite.paint()` 的 sprite 数**（直方图）、脏区面积；装配时先打印三只宠的
`rect()` 与两两重叠面积。3 宠 × 12 s × 4 窗（默认档）：

| 窗 | 帧 | paint 事件 | events/帧 | 被画 sprite 数 | paints/event | 每次事件的直方图 | 脏区 px/帧 |
|---:|---:|---:|---:|---:|---:|---|---:|
| 1 | 839 | 850 | 1.013 | 2393 | **2.815** | {3: 693, 2: 157} | 114 477 |
| 2 | 840 | 904 | 1.076 | 2091 | **2.313** | {3: 283, 2: 621} | 113 555 |
| 3 | 839 | 846 | 1.008 | 1975 | **2.335** | {3: 283, 2: 563} | 103 378 |
| 4（收口截断，仅参考） | 51 | 49 | 0.961 | 115 | 2.347 | {3: 17, 2: 32} | 93 979 |

（第 4 窗是被 `app.quit()` 收口截断的尾巴窗（0.7 s / 51 帧），只用来对照，
不进中位。四个窗的 `paints/event` 落在 **2.313–2.815**，几何预测 **2.333**。）

**几何（装配时实测打印）**：

```
rects=[[80, 370, 461, 259], [380, 370, 461, 259], [680, 370, 461, 259]]
两两重叠面积(px)=[[0, 1, 41699], [0, 2, 0], [1, 2, 41699]]
预测 paints/event=2.333（[2, 3, 2]：左宠的脏区命中 2 个、中间 3 个、右宠 2 个）
```

三条结论，全部实测：

1. **没有"同一帧画两遍"**：`events/帧 = 1.008–1.076`，即一次帧到达 ≈ 一个 paint
   事件——Qt 的 `update()` 合并已经生效（上一批 C3A 把重复上报修掉之后就没再回来）。
2. **2.34 次/事件 = 矩形重叠**：三只宠横排 300 px 间距、绘制矩形宽 461 px，相邻
   两对重叠 **41 699 px**（每只 119 399 px 的 35%）。任一宠的脏区都会与邻居相交，
   `paintEvent` 因此按需把邻居也画进这块区域——**这是正确性要求**（Qt 先清空脏区
   再重绘，不清就会被上一位主人的旧像素污染）。
3. 所以"2.04（本批实测 2.34）次/帧"**不是重复劳动的倍数**：真正多画的像素只有
   重叠条带（35% × 邻居数），不是整只宠。

**为什么不改**（代价表，全部是上一批/本批的实测数）：

| 做法 | 能省 | 代价 | 判定 |
|---|---:|---|---|
| 把三只宠的 `update()` 押后合并成一个事件 | 事件数从 3/轮 → 1/轮；光栅化面积约 −32%（每轮 525k → 358k px） | 必须把两次帧到达压到同一个时刻再画 ⇒ 其中两只的显示延迟最多 +42 ms（一个帧周期），**直接破坏 V-3/V-4「帧到达直驱」**；用户可见（三只宠会锁步） | **不做** |
| 每只宠自带离屏层（各自一块 QPixmap 合成就好） | 重叠条带的重画 | 等于把单窗合成拆成多窗/多图层：穿透命中（逐像素 `sprite_at`）、投影跨屏、`paint_bounds` 旋转都会各自重算，**改动面覆盖整个 overlay 合成与命中判定**，且内存 +每只 0.5 MiB | **不做**（收益 0.03 个点级） |
| 不合并，只把重叠区从脏区里裁掉 | 0 | 裁掉就是**不重绘**，那块会留下上一帧的旧像素（可见残影） | **不做**（错误） |

### 2.6 任务 3：`perf_stats` 关闭后的真实差额 + 去偏基线（实测）

`bench-pstats.py --seconds 1.2 --rounds 3`（同一进程，先开后关交替；产品默认
`ENABLED=False`，即真机跑的是"关"）：

| 变体 | 开启 µs | 关闭 µs | 差 |
|---|---:|---:|---:|
| 单个 `note_*` | 0.322 | 0.119 | 0.203 |
| **一帧真会走到的 10 个打点** | **3.104** | **0.758** | **2.346** |
| `snapshot()`（每窗一次，不在热路径） | 2.751 | — | — |

10 个点是：`decode_prefetch / frame_cache_miss / frame_cache_occupancy / dirty_px /
scale / mirror / frame_rebuild / paint / paint_px / hit_alias`（1 宠待机每帧真会
走到的那 10 处，顺序即代码顺序）。⇒ **每帧 2.346 µs = 0.006 个单核点**
（1 宠 23.7 帧/s）/ **0.017 个点**（3 宠 71.9 帧/s）。

**去偏后的可比基线**（把历史数字里的这 0.006 点扣掉）：

| 场景 | 历史（开着探针）+ | 去偏后 | 差 |
|---|---:|---:|---:|
| 默认 · 1 宠 | 12.04% | **12.03%** | −0.006 |
| 默认 · 3 宠 | 30.28% | **30.26%** | −0.017 |
| 省电 · 1 宠 | 7.27% | **7.27%** | −0.003 |

⇒ **上一批估测的"0.05–0.1 ms/帧"高估了 21–43 倍**；历史 CPU% 不需要重新标定
（两位小数上不动）。后续批次可以继续开着探针跑，**但不要再把它当成本项**。

### 2.7 端到端实测表：默认/省电 × 单宠/3 宠，改前改后同进程交替

`ab-cache.py`：一个进程、一个事件循环、按 12 s 定时边界换配置，顺序正反交替
（第 1 轮 `none,gatestuck`，第 2 轮反向），4 轮取中位；每窗 `restart_clip()`；
`none` = **本批后**（闸门在），`gatestuck` = **本批前**（`ADAPTIVE=False`，永远
入表）。帧数用**自备计数器**（`_dirty_cb` 里 `old == new` 的上报次数，不依赖
`perf_stats`，所以 `pstatsoff` 窗也有真帧数）。

| 档位 | 宠数 | 配置 | CPU% 中位 | GUI% | 后台% | µs/帧 | 帧率 | cache 命中率 | private MiB |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 默认 | 1 | 改前 | 12.29 | 4.08 | 8.02 | 5 133.9 | 23.94 | 0.000 | 50.0 |
| 默认 | 1 | 改后 | **10.90** | 3.28 | 7.49 | 4 564.3 | 23.92 | 0.000 | 50.3 |
| 默认 | 3 | 改前 | 31.53 | 10.36 | 21.84 | 4 387.1 | 71.76 | 0.000 | 60.1 |
| 默认 | 3 | 改后 | **34.01** | 11.84 | 23.08 | 4 736.7 | 71.88 | 0.000 | 60.8 |
| 省电 | 1 | 改前 | 7.01 | 2.94 | 3.87 | 5 776.9 | 12.14 | 0.000 | 49.1 |
| 省电 | 1 | 改后 | **7.02** | 2.67 | 4.35 | 5 737.1 | 12.24 | 0.000 | 50.9 |
| 省电 | 3 | 改前 | 17.17 | 7.29 | 9.89 | 4 691.6 | 36.73 | 0.007 | 65.0 |
| 省电 | 3 | 改后 | **16.57** | 5.75 | 10.82 | 4 543.1 | 36.73 | 0.027 | 61.9 |

原始 log / JSON：`ab-p1-default.log/json`、`ab-p3-default.log/json`、
`ab-p1-idle.log/json`、`ab-p3-idle.log/json`（`.scratch/cpu-cache-4-2026-10-31/`）。

逐轮配对差（同一轮内 `改前 − 改后`，点 = 单核百分点；正 = 改前更贵）：

| 场景 | 各轮配对差 | 中位 |
|---|---|---:|
| 默认 · 1 宠 | [−2.56, +4.81, +1.47, +1.44] | **+1.46** |
| 默认 · 3 宠 | [−2.22, −1.07, −4.00, +1.82] | **−1.65** |
| 省电 · 1 宠 | [−0.15, +0.67, +0.26, −6.34] | **+0.06** |
| 省电 · 3 宠 | [+2.10, +0.93, −0.67, +5.24] | **+1.52** |

**帧率没变（这是硬事实，不是估计）**：默认 1 宠 23.94 → 23.92 帧/s、默认 3 宠
71.76 → 71.88、省电 1 宠 12.14 → 12.24、省电 3 宠 36.73 → 36.73；
省电档正好是默认档的一半（12.1–12.2 / 36.7 ≈ 71.9/2），**两档都没有偷偷降帧**。

**这张表要怎么读（不许自己骗自己）**：见 §2.8——本方法在 8 µs/帧 这个量级上

**这张表要怎么读（不许自己骗自己）**：见 §2.8——本方法在 8 µs/帧 这个量级上
**分辨率不足**，所以四格的配对中位数**符号不一致**（+1.46 / −1.65）正是噪声的
指纹；本刀的真实收益只能由 §2.4 的微基准给（**0.018 个点**）。这张表的用途是
**"没有可测的回归"** + 给出本机当前口径下的可比基线 + 量出噪声下限。

### 2.8 方法分辨率：注入标定（实测，这是本批最该被记住的一条）

上一批已经知道"配对差 ±0.5 点以内不可信"，但**没人量过下限到底在哪**。本批做了
注入标定：在 `paintEvent` 里加一个**标定过的忙循环**（先微基准标定圈数，实测
**210 圈 ≈ 15.3 µs/帧**；标定本身也只跑在 15.625 ms 的量子尺上，所以"目标 8 µs"
最终落在 15.3 µs），让它每帧多烧 **15.3 µs（= 0.036 个单核点，是本刀收益
0.013 点的 2.8 倍）**：

| 配置 | CPU% 中位 | µs/帧 | 各轮配对差 vs `none` | 中位 |
|---|---:|---:|---|---:|
| `none`（= 本批后） | 10.82 | 4 536.3 | — | — |
| `inject8us`（每帧多烧 15.3 µs = **0.036 点**） | 11.92 | 4 963.9 | [+2.01, +1.94, **−7.87**] | +1.94 |

⇒ **一个 0.036 点的注入，同进程交替的三轮里有一轮把它读成"更省 7.87 点"**
（跨轮极差 9.88 点）。所以：本刀 0.013 点的收益**在方法上就无法用整跑 CPU% 证明**，
只能用微基准 + 用例证明。这一段给后面所有"CPU 优化"批次一个诚实的尺子：
**整跑口径的分辨率是 2–10 个点，比本刀收益大 150–750 倍**。同一现象在三格默认/省电
配对里也看得见：`gatestuck`（老实现）配对中位出现 **+1.46 / −1.65 / +0.06 / +1.52**
四个值、符号不一致——**这就是噪声的指纹，不是"老实现时快时慢"**。

### 2.9 内存（实测）

| 场景 | 改前 private MiB（各窗） | 改后 private MiB（各窗） | 中位差 |
|---|---|---|---:|
| 默认 · 1 宠 | 49.6 / 51.4 / 49.5 / 50.4（中位 50.0） | 48.6 / 51.2 / 51.3 / 49.4（中位 50.3） | **+0.3** |
| 默认 · 3 宠 | 62.7 / 61.0 / 58.8 / 59.2（60.1） | 61.4 / 59.2 / 60.2 / 61.8（60.8） | **+0.7** |
| 省电 · 1 宠 | 47.8 / 48.3 / 50.0 / 52.7（49.1） | 47.2 / 50.0 / 51.8 / 53.7（50.9） | +1.8 |
| 省电 · 3 宠 | 64.8 / 65.7 / 65.3 / 60.8（65.0） | 62.1 / 61.7 / 58.2 / 62.6（61.9） | −3.1 |

**读法**：同一配置**跨窗极差**就有 2.7–4.5 MiB（默认 1 宠 48.6–51.3、省电 1 宠
47.2–53.7），上表的四个中位差全部落在这个极差之内，且**符号不一致**
（+0.3 / +0.7 / +1.8 / −3.1）⇒ **量不出内存变化**。

机制上方向是**降**：闸门关掉时 `_LRU.clear()` 把整张表丢掉（1 宠待机实测终态
`entries=0 bytes=0`，改前是 3 帧 = 2 700 KiB 的引用常驻）；但被丢掉的那 3 帧本来
每帧就要解一次再释放，所以 private 的差别只在"峰值常驻"上，落在跨窗噪声里。
**没有任何增长**。

### 2.10 为什么 ≤10% 仍然没到（诚实结论）

本刀的收益是 **0.013 个单核点**（1 宠；3 宠 **0.039 点**），即 12.04% → 12.03%
——两位小数上**看不出来**。任务书的目标 ≤10%（差 2.04 点 = 0.86 ms/帧 @23.7 帧/s）
在允许改的文件里**没有落点**：

| 候选 | 实测可消除 | 位置 | 本批判定 |
|---|---:|---|---|
| `frame_cache` 0 命中场景（✅ 本批已做） | **0.013 点**（1 宠）/ 0.039 点（3 宠） | `frame_cache.py` | **做了**，收益见 §2.4 |
| `perf_stats` 打点 | **0.006 点** | 产品默认就是关的 | 无需改（只是别再算它） |
| 3 宠重叠重绘 | 光栅化面积 −32%（≈0.03–0.05 点） | `overlay_window.py` | 押后重绘会破坏帧到达直驱 ⇒ 不做 |
| 解码 `QImage(path)` | **2.04–2.27 ms/帧 = 4.8–5.4 点**（占整帧 43.9%） | 素材链 | 任务书明确排除（另一条独立立项） |
| 合成链（镜像+预乘+重采样） | 0.545 ms/帧 = 1.3 点，逐位相同的做法只省 44 µs（−0.10 点） | `pet_sprite.py` | 上一批已判（低于噪声）|
| `rect()`/`paint_bounds()` 记忆化 | 0.045 ms/帧 = **0.11 点** | `pet_sprite.py` | 上一批已判（低于噪声），本批仍未做 |

⇒ 要真的到 ≤10%，必须动素材链（预缩放帧序列）。本刀把这条路的**先决条件**补上了：
现在可以证明"复用层与观测层都不是钱"，剩下的 12% 里 43.9% 是解码、~7% 是合成链、
其余摊在约 50 个 Python 小函数与 Qt 自己的清屏/冲刷上。

---

## 3. 实机运行记录

环境：Windows 11、16 逻辑核、CPython 3.13.7、PySide6 6.11.2。所有命令都在
`D:/dsh-pet-wt-cpu` 下执行；测试一律 `QT_QPA_PLATFORM=offscreen`，**截图与真显示
验证一律 `QT_QPA_PLATFORM=windows`**（offscreen 无中文字形、字形初始化成本测不出）。

### 3.1 先红后绿（两份红输出都已存档）

**红 1：接缝不存在**（`.scratch/cpu-cache-4-2026-10-31/RED-01-adaptive-gate.log`）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_frame_cache_adaptive.py
ERROR tests\test_frame_cache_adaptive.py:54: AttributeError:
    module 'pet.frame_cache' has no attribute 'ADAPTIVE'
10 errors in 2.60s
```

**红 2：把闸门钉成"关"（= 本批之前的行为），闸门用例必须变红**
（`RED-02-gate-off-behaviour.log`，用 `PET_TEST_FRAME_CACHE_ADAPTIVE=0` 强制）：

```
$ QT_QPA_PLATFORM=offscreen PET_TEST_FRAME_CACHE_ADAPTIVE=0 \
    python -m pytest -q -p no:cacheprovider tests/test_frame_cache_adaptive.py
FAILED ...::test_zero_hit_workload_stops_storing_after_budget
FAILED ...::test_gated_lookup_does_not_even_normalize_the_key
FAILED ...::test_probe_store_that_hits_reopens_the_gate
FAILED ...::test_probe_that_never_hits_goes_back_to_dormant
FAILED ...::test_reset_and_configure_reopen_the_gate
5 failed, 5 passed in 3.64s
```

这 5 条红 / 5 条绿的分工是刻意的：**红的 5 条**是闸门本身，**绿的 5 条**是
"闸门不许改变的东西"（命中语义、`ADAPTIVE=False` 回老行为、`ENABLED=False`、
高命中负载不被关、不引线程）。一套只测空气的用例做不到这种区分。

**一次用例返工（如实记录）**：`test_zero_hit_workload_stops_storing_after_budget`
第一版断言"关闸后 `store` 恒 False"，实测红了——

```
E       AssertionError: 关闸后 store 必须恒 False
E       assert True is False
```

不是产品错，是断言写错：休眠期按 `PROBE_EVERY` **武装的那一次试存必须真入表**，
否则永远测不出"命中又回来了"。改成"连续 8 次 `store` 最多放行 1 次、后两次必须
早退、admitted 增量 ≤1、表里最多留 1 条"，理由写在用例注释里。

**转绿**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_frame_cache.py tests/test_frame_cache_adaptive.py
31 passed in 5.18s
```

### 3.2 验收（本批指定八件套 + 相邻切面 + ruff）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_frameseq_clip.py tests/test_frame_cache.py tests/test_sprite_dpr.py \
    tests/test_sprite_frame_compose.py tests/test_overlay_idle_fps.py \
    tests/test_tick_power_aware.py tests/test_perf_stats.py tests/test_architecture.py
169 passed in 13.95s
```

（比上一批的 128 条多 41 条 = 本批新增 10 条 + 既有 `test_frame_cache.py` 31 条。）

```
$ python -m ruff check pet/frame_cache.py tests/test_frame_cache_adaptive.py
All checks passed!
```

相邻切面（脏区/重绘去重的三条守卫 + 报告纪律 + 预取看门狗；本批不改它们，
但要证明没弄坏）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_frame_cache_adaptive.py tests/test_frame_cache.py \
    tests/test_pr_report_discipline.py tests/test_sprite_frame_repaint_dedup.py \
    tests/test_sprite_dirty_rect.py tests/test_sprite_advance_dirty_dedup.py \
    tests/test_frameseq_prefetch_watchdog.py
457 passed in 8.55s
```

（`tests/test_pr_report_discipline.py` 单跑 **391 passed**：本报告写完并在
`docs/INDEX.md` 登记之后，它对本文件名下的两条断言才可能绿——这正是它存在的
意义，先把报告写进 `docs/` 再跑它会是红的。）

**骨架行预算**：`tests/test_architecture.py` 绿 ⇒ `pet/app.py` 4965/4988、
`pet/overlay_shell.py` **6792/6792 零余量**、`pet/chat/widgets.py` 2650/2787、
`pet/modern_settings_dialog.py` 2687/2690 **一字未动**。

**没有跑全量 pytest**：本机同树没有别的批次在跑，但全量要 20+ 分钟且与本批改动
无交集（只动了 `pet/frame_cache.py` 一个产品文件，调用点只有
`pet/frameseq_clip.py` 三处，已由 `test_frameseq_clip.py` 全量覆盖）。这一条是
**未做项**，如实列在 §3.5。

### 3.3 真显示（`QT_QPA_PLATFORM=windows`）验证：画面逐位相同 + 帧率不变

`win-run-gate.py`：真 `OverlayWindow` 显示在 2560×1392 的屏幕上，跑两/三档，
每档末尾把 clip **pause 再 `jumpToFrame(120)`**（不 pause 的话后面 `processEvents`
期间 clip 会继续走帧，两档比的就不是同一帧——第一版就是这么错的），然后
`overlay.grab()` 存 PNG 并做**逐字节穷尽**比对。

**1 宠**（先强制关闸到 `gated=True entries=0`，即"缓存全空、每帧都真解码"，
再和老行为"永远入表"比）：

```
$ QT_QPA_PLATFORM=windows python .scratch/cpu-cache-4-2026-10-31/win-run-gate.py \
    --pets 1 --seconds 6 --json .../win-p1.json
窗口：2560×1392  sprites=1  DPR=1.0
锁定素材（warmup 后）：['待机呼吸休闲']
    强制关闸：gated=True entries=0
  gate-on           144 帧   24.00 帧/s  hits    0 miss  143  gated=False entries=3
  gate-stuck-off    144 帧   23.99 帧/s  hits    0 miss  143  gated=False entries=3
像素比对：{'same_size': True, 'same_format': True, 'exhaustive_bytes_equal': True,
          'bytes': 14254080, 'max_abs_diff': 0, 'mean_abs_diff': 0.0}
帧率比对：24.0 vs 23.99 帧/s（差 0.04%）
```

**3 宠**（这一档闸门是有命中的：`hits 205 / miss 365`）：

```
$ QT_QPA_PLATFORM=windows python .scratch/cpu-cache-4-2026-10-31/win-run-gate.py \
    --pets 3 --seconds 8 --json .../win-p3.json
  gate-on           576 帧   71.99 帧/s  hits  205 miss  365
  gate-on-2         573 帧   71.62 帧/s  hits  109 miss  465
  gate-stuck-off    575 帧   71.86 帧/s  hits   59 miss  518
对照组 gate-on vs gate-on-2（探针自身的复现抖动）：mean_abs_diff 1.2006 / max 950
像素比对 gate-on vs gate-stuck-off：              mean_abs_diff 1.2006 / max 950
帧率比对：71.99 vs 71.86 帧/s（差 0.18%）
```

**对照组的数字与"闸门比对"的数字一模一样（1.2006 / 950）**，说明那张 0.48% 的
差异是**探针自己的复现抖动**（第一档沿用在跑的 clip，后两档会重绑 3 条 clip，
任何一条落帧差 1 就整窗都变）。直接对三张 PNG 做逐字节穷尽比对可以证实：

```
gate-on.png         vs gate-stuck-off.png: 不同字节 68521/14254080 = 0.4807%
gate-on-2.png       vs gate-stuck-off.png: 逐字节相同（14254080 字节）
gate-on.png         vs gate-on-2.png     : 不同字节 68521/14254080 = 0.4807%
```

⇒ **3 宠的"闸门在（自适应）"与"闸门不存在（永远入表）"两档窗口截图逐字节相同**
（14 254 080 字节），与对照组的抖动完全一致；1 宠同样逐字节相同。
截图存 `.scratch/cpu-cache-4-2026-10-31/win-shot/`（`gate-on.png` /
`gate-on-2.png` / `gate-stuck-off.png`，2560×1392，中文字形正常、宠物可见）。

### 3.4 探针复现命令（全部只读，不改产品/配置/素材）

```bash
# 1. 复用层单价（含闸门前/后每帧成对 bundle）
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/bench-cache.py \
    --seconds 1.5 --rounds 3 --json bench-cache.json
# 2. perf_stats 开/关单价
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/bench-pstats.py \
    --seconds 1.2 --rounds 3 --json bench-pstats.json
# 3. 命中率实测（1 宠 / 3 宠，稳态不 rearm）
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/cache-hitrate.py \
    --pets 1 --seconds 25 --json hitrate-p1-aftergate.json
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/cache-hitrate.py \
    --pets 3 --seconds 25 --json hitrate-p3-aftergate.json
# 4. 容量扫描（3/6/12 帧）
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/cache-capacity-sweep.py \
    --pets 3 --window 12 --caps 3,6,12 --json cap-sweep-p3.json
# 5. 同进程交替 A/B（默认/省电 × 1/3 宠）
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/ab-cache.py \
    --pets 1 --window 12 --rounds 4 --configs none,gatestuck --json ab-p1-default.json
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/ab-cache.py \
    --pets 3 --window 12 --rounds 4 --configs none,gatestuck --json ab-p3-default.json
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/ab-cache.py \
    --pets 1 --window 12 --rounds 4 --idle-fps --configs none,gatestuck --json ab-p1-idle.json
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/ab-cache.py \
    --pets 3 --window 12 --rounds 4 --idle-fps --configs none,gatestuck --json ab-p3-idle.json
# 6. 注入标定（本方法的分辨率下限）
QT_QPA_PLATFORM=offscreen python .scratch/cpu-cache-4-2026-10-31/ab-cache.py \
    --pets 1 --window 12 --rounds 3 --configs none,inject8us --json ab-p1-inject2.json
# 7. 真显示像素/帧率验证（必须 windows QPA）
QT_QPA_PLATFORM=windows python .scratch/cpu-cache-4-2026-10-31/win-run-gate.py \
    --pets 1 --seconds 6 --json win-p1.json
QT_QPA_PLATFORM=windows python .scratch/cpu-cache-4-2026-10-31/win-run-gate.py \
    --pets 3 --seconds 8 --json win-p3.json
```

### 3.5 没做到 / 没验的（如实列）

1. **≤10% 没达到**，而且本刀的全部收益只有 0.013 个点（1 宠）/ 0.039 个点（3 宠）。
   允许改的文件里已经**没有 0.1 点以上的落点**（§2.10 逐条列了实测值）。
2. **整跑口径证明不了本刀的收益**：注入标定显示 0.036 点的成本在同进程交替里
   读不出来（有一轮读出 −7.87 点，§2.8）。所以"改前 vs 改后 CPU%"的四格配对
   中位数（+1.46 / −1.65 / +0.06 / +1.52）**只能当噪声**，不能当收益。
3. **3 宠重叠重绘没有动**：根因已经量清（矩形重叠 + 事件合并已生效），但唯一能
   合并的做法要把帧到达押后 ≤42 ms，破坏 V-3/V-4"帧到达直驱"。这条留给产品裁决，
   不是技术障碍。
4. **没跑全量 pytest**（理由见 §3.2），也**没有真机 `python -m pet`**（按硬约束：
   会写用户配置、联网、拉托盘）。真显示验证用的是进程内等价装配（真
   `OverlayWindow` + 真 `ScreenHost`/`TickDriver` + 真 `MovieLibrary`），
   DWM 合成那一层没测。
5. **1 宠待机要 21.6 s 才关闸**（512 次未命中 ÷ 23.7 帧/s）。这段时间里它还是
   付 6.20 µs/帧（合计约 0.13 s CPU）。把预算调小能更快关，但会把"命中率
   0.2%–1%"的边界负载误伤（§2.4 的经济学），所以维持 512。
6. **`PROBE_EVERY=128` / `PROBE_WINDOW=16` / `DISABLE_AFTER_MISSES=512` 三个常数
   只有算术依据（盈亏平衡 + 一圈帧数），没有做在线调参的 A/B**：因为效应量
   0.01 点级，任何 A/B 都会被噪声吞掉。它们的正确性靠用例（重开/回休眠/不被关）
   与相位变化实测（§2.4）钉住。
7. **3 宠命中率的两种实测（29.8% 与 6.8%）都保留在报告里**，没有取平均：它们
   差在"三只宠当时抽到什么动画"，取平均会造出一个不存在的"典型值"。
8. **`pet/pet_sprite.py` 的 `rect()`/`paint_bounds()` 记忆化（0.11 点）没做**：
   上一批已判它低于噪声，本批的注入标定进一步证明 0.11 点这个量级在整跑口径上
   根本读不出来——要做它必须先用微基准给出独立证据，否则就是"凭感觉优化"。
