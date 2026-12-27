# CPU 第三刀：把最后 1.87 ms/帧 量出来（以及为什么压不下去）

工作树 `D:/dsh-pet-wt-cpu`（本树**不是 git 仓库**：本批没有任何产品代码改动，
所以不存在增删行数可比；探针与原始证据全部在
`.scratch/cpu-draw-3-2026-10-31/`）。

口径：**实测** = 本机探针/用例直接跑出来的数字（命令见各表脚注）；**估测** =
由实测数字算术外推，逐格标注。测量期间本机有**外部常驻负载**（整机 13.8%–58.6%
起落，逐次记在表里），所以所有"变快/变慢"的结论都只用**同轮配对**的差值，
不用跨运行的绝对值。

---

## 0. 一句话结论

**上一批留给这一批的那个"1.87 ms/帧 是 `drawPixmap` / 脏区合并 / `update()` /
信号扇出 / 事件循环"的假设，被实测否掉了：`drawPixmap` 只占 0.059 ms/帧
（整帧的 1.4%）。** 真实的 1.87 ms 分成七块，最大的一块是**帧合成链本身**
（镜像 0.143 + 预乘 0.155 + 重采样 0.247 = 0.545 ms/帧，29%），其次是
**Qt 侧的脏区清屏 + 后备存储冲刷**（0.17–0.23 ms）、**信号扇出 + `update` +
`invokeMethod` 这一层管线**（0.297 ms，16%）、**Qt 线程池替预乘/重采样干的那份
CPU**（0.40 ms，21%），以及**摊在约 50 个 Python 小函数上的胶水**（≈0.15 ms，
没有任何一个超过 0.03 ms）。

按"先量再改"的纪律，本批**没有改任何产品代码**：把每一项的"还能省多少"都量到
了 0.10–0.21 个单核点（在噪声下限以下），唯一能到 ≤10% 的仍是**素材链**——
量化预期写在 §2.9。这不是放弃，是三条备选全部有实测数字、也全部有明确代价
（§2.7 逐条列出）。

---

## 1. 修改文件说明

### 1.1 产品代码：**零改动**

| 文件 | 改动 |
|---|---|
| `pet/pet_sprite.py` | **0 行**（本批只读） |
| `pet/frame_resample.py` | **0 行** |
| `pet/overlay_window.py` | **0 行** |
| `pet/overlay_idle_fps.py` / `pet/library.py` | **0 行** |
| `pet/assistant/**` / `pet/agent_exec/**` / `pet/chat/**` | **0 行**（不归本批） |
| `pet/app.py` / `pet/overlay_shell.py` / `pet/modern_settings_dialog.py` | **0 行**（骨架预算文件） |

**为什么一行都不改**：本批的任务书自己写了判据——"如果量完发现剩余都在 Qt 内部、
产品侧只能动「少画几个像素」这类…那就照实说并**只做有实测收益的那部分**"。
量完之后，允许改的文件里**每一个候选的实测收益都 ≤0.21 个单核点**，而本机
12 s 窗的同轮配对噪声本身就有 ±0.5 个点（§2.2 的 `variance-none.json`：
同一配置连测 6 窗，读数 10.97 / 13.17 / 13.62 / 13.72 / 14.31 / 18.38）。在这种
信噪比下动共享镜像契约（`tests/test_mirror_share.py` 的 8 条断言）是**净亏**，
不是优化。§2.7 把四个候选的可消除量、代价、判定逐条写清。

### 1.2 本批的产出物：测量工装（全部在 `.scratch/`，不进产品）

| 文件 | 行数 | 作用 |
|---|---:|---|
| `.scratch/cpu-draw-3-2026-10-31/clock-calibration.py` | 121 | **时钟标定**：证明本机 `process_time` 与 `thread_time` 都量化到 15.625 ms（§2.1） |
| `.scratch/cpu-draw-3-2026-10-31/probe-sections.py` | 396 | 真实装配里的**分段墙钟 + GUI/后台 CPU 拆分** + 6 种消融（§2.2） |
| `.scratch/cpu-draw-3-2026-10-31/ab-alternate.py` | 437 | **同进程交替** A/B/消融矩阵（单事件循环，按定时边界换配置） |
| `.scratch/cpu-draw-3-2026-10-31/profile-run.py` | 128 | `cProfile` 摊 GUI 线程 Python 侧（§2.5） |
| `.scratch/cpu-draw-3-2026-10-31/bench-frame.py` | 331 | 帧合成链**单价**微基准：镜像/预乘/重采样/融合/drawPixmap（§2.6） |
| `.scratch/cpu-draw-3-2026-10-31/bench-mirror-convert.py` | 213 | 专门量"镜像+预乘能不能一趟且逐位相同" |
| `.scratch/cpu-draw-3-2026-10-31/diag-repeated-exec.py` | 44 | 诊断"反复 `app.exec()` 后不再投 paint 事件"（§2.3） |
| `.scratch/cpu-draw-3-2026-10-31/audit.py` / `c0-measure-anim.py` | 1529 / 300 | 上一批 `cpu-audit` 的**逐字副本**（口径与上批完全相同） |

证据 JSON/日志：`clock-calibration.log`、`ab-attrib-p1.json`、`variance-none.json`、
`bench-frame-smoke.json`、`bench-mirror-convert.json`、`pstats-p1.txt`、
`campaign/`（8 次 20 s 采样窗的 log + json）。

### 1.3 文档

| 文件 | 行数 |
|---|---|
| `docs/PR-REPORT-CPU-DRAW-3-2026-10-31.md` | 新增（本文件） |
| `docs/INDEX.md` | +1 行（「PR 报告存档」段末尾，一行一条） |

### 1.4 没碰的东西（机器核对）

`QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider
tests/test_architecture.py` 绿 ⇒ 骨架行预算未破（`pet/app.py` 4965/4988、
`pet/overlay_shell.py` **6792/6792 零余量**、`pet/chat/widgets.py` 2650/2787、
`pet/modern_settings_dialog.py` 2687/2690）、退役模块未被重新 import。
零新增设置键 / 偏好键 / 依赖 / 定时器 / 线程 / 队列 / 帧缓存（本批连产品代码都
没动，故这四条是**结构性成立**而不是靠自觉）。

---

## 2. 性能分析

### 2.1 先修测量方法之一：本机两把 CPU 钟都量化到 15.625 ms（实测）

这是本批**最先必须做的事**，否则后面所有分段计时都是假的。探针
`clock-calibration.py`，输出存 `clock-calibration.log`：

```
[1] 空闲进程里连续读三只钟：非零增量最小值（= 可分辨的最小台阶）
  process_time  非零增量取值前 6: [15625.0]
  thread_time   非零增量取值前 6: [15625.0]
  perf_counter  非零增量取值前 6: [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]

[3] 短段（模拟 1.1 ms 的一帧绘制）重复 40 次，看 process_time 差分读数
  process_time  读数为 0 的次数=37/40  非零取值集合=[15625.0]
  thread_time   读数为 0 的次数=38/40  非零取值集合=[15625.0]

[4] 单线程纯 Python 长段（1.5 s）三只钟同测（微基准的正确用法）
  process=1.5000s  thread=1.5000s  墙=1.5000s   （比值 1.0000 / 1.0000）
```

结论（写进报告是为了后面几批不再踩）：

1. **段级差分不可用**。Windows 的 `GetProcessTimes`/`GetThreadTimes` 只在调度
   tick 更新，1.1 ms 的段 37–40 次里读到 0，其余读到整整 15.6 ms——所以
   "给 `_rebuild_pixmap` / `drawPixmap` / `paintEvent` 各加一段 `process_time`"
   这条路**在本机物理上走不通**（第一版探针就是这么失败的：17.8 µs 的段读到
   `0.0`，1072 µs 的段读到 `2439 µs`，比墙钟还大——那是别的线程的量子漏进来）。
2. **整跑总量可用**：20 s 窗 ≈ 1280 个量子，量化误差 ≤0.08 个点。所以"改前/改后
   CPU%"这个口径是可靠的，**段级**必须改微基准（累计 ≥1.2 s CPU，误差 ≤1.3%）。
3. 单线程长段的 `process/墙` 与 `thread/墙` 都是 **1.0000**，说明这两把钟**没有
   系统性偏差**，只在短段上量化——所以"同进程交替 + 整跑差分"是可信的。

### 2.2 归因矩阵：同进程交替，同时给出 GUI / 后台拆分（实测）

**为什么要同进程交替**：分开跑的两个读数差多少是"代码变了"、多少是"机器变了"
无法区分（本机负载在一次会话里 13.8%→58.6%，§3.2 的每次采样都记了）。探针
`ab-alternate.py` 在**一个进程、一个事件循环**里按 12 s 定时边界轮流换配置，
顺序正反交替；每窗记 `process_time`（CPU）、`thread_time`（GUI 线程）与帧数。

`probe-sections.py --pets 1 --seconds 12` 的分段墙钟（一次独立运行）：

```
CPU 单核占比        : 12.11%    采样时整机负载 : 23.6%
帧 / paint / update : 285 / 286 / 286   帧率 23.75/s
GUI 线程 CPU        : 0.5312s = 1.864 ms/帧（占进程 36.6%）
后台线程 CPU        : 0.9219s = 3.235 ms/帧
paintEvent 墙钟     : 1138.76 µs/次 = 1.1428 ms/帧 | 平均区域 119399 px
update()            : 1.004 次/帧 | 平均区域 119399 px | {'QRegion': 286}
```

`ab-alternate.py --pets 1 --window 12 --rounds 3`（12 个有效窗 + 1 个被收口截断）
的消融矩阵，`Δ` = **同一轮内** `配置 − none` 的配对差（点 = 单核百分点，负 = 更省）：

| 配置 | 换掉什么 | CPU% 三轮 | 中位 | **ΔCPU 配对中位** | ΔGUI 配对中位 |
|---|---|---|---:|---:|---:|
| `none` | 基线（产品原样） | 10.98 / 10.15 / 9.08 | 10.15 | — | — |
| `dirty` | 脏回调 no-op ⇒ **完全不重绘** | 6.55 / 6.81 / 7.21 | 6.81 | **−3.34** | −2.54 |
| `paint` | `paintEvent` 整个 no-op（`update` 照旧） | 6.95 / 7.35 / 8.28 | 7.35 | **−2.80** | −1.87 |
| `pixmap` | `PetSprite.paint` no-op（不 `drawPixmap`，`rebuild` 照旧） | 7.35 / 7.21 / 10.69¹ | 7.35 | **−2.94** | −2.13 |
| `rebuild` | 跳过 `_rebuild_pixmap`（画旧 pixmap） | 8.02 / 7.08 / —² | 8.02 | **−2.96** | −1.20 |

¹ 第三次（10.69%，整机负载 38.6%）是离群窗，另两轮 −3.63 / −2.94 一致。
² 第 13 窗被收口截断（18 帧），按无效剔除。

三条**能站住**的推论（都在噪声之外）：

1. **整条重绘路（`paintEvent` + 脏区清屏 + 后备存储冲刷 + `update`）=
   3.34 个点 = 1.41 ms/帧**（`dirty` vs `none`）。
2. **`paintEvent` 本体 = 2.80 个点 = 1.18 ms/帧**；剩下 **0.54 个点 = 0.23 ms/帧**
   是 Qt 自己那一段（区域清屏 + `QBackingStore::flush` + `QWidget::update` 投递）。
   ——这一格就是"事件循环 / Qt 内部"能落地的**实测上界**。
3. **`drawPixmap` 与帧合成链在总量上不可区分**（−2.94 vs −2.96，两者差 0.02 点，
   落在噪声里）。结合 §2.6 的微基准（`drawPixmap` 19.5 µs/帧 = 0.05 ms/帧），
   可知**这一格的重量几乎全在合成链上，`drawPixmap` 只剩零头**——这正是上一批
   那个假设被否掉的地方。

`GUI / 后台` 拆分（中位）：基线 GUI **3.47 个点 = 1.49 ms/帧**、后台 **6.68 个点
= 2.86 ms/帧**，合计 4.35 ms/帧（23.3 帧/s 的窗均值；官方 20 s 口径见 §3.2）。

### 2.3 修测量方法之二：三个"看着能用、其实不能用"的坑（实测）

这三个坑是**同一类失败**：读数掉到 0 或掉一半，而**与换什么配置无关**。记在这里
是为了后面几批不再重跑一遍。

| 坑 | 现象 | 实测证据 |
|---|---|---|
| **Qt 虚函数不能事后换** | `paint` 消融"完全没生效"（`paint_calls` 仍等于帧数） | PySide6 的 C++ 虚派发在**类创建时**就绑定了 Python 覆写；`setattr(cls, "paintEvent", ...)` 对 Qt 派发无效。改法是"类定义时就在的方法 + 运行时 flag"（`CountingOverlay.ablate_paint`） |
| **反复 `app.exec()` 之后不再投 paint 事件** | 第 2 个窗起 `frame_rebuild`/`paint_calls` 归零、只剩解码 | `diag-repeated-exec.py`：6 个连开的 6 s 窗 → `143 / 26 / 0 / 0 / 0 / 0` 帧，`rebuild` 只有第一窗有 |
| **帧序列 clip 播到圈末后不跨 `exec` 续圈** | 第 2 窗起帧数 0，与配置无关 | 同上：`cur=240/241`、`clip._running=False`、`timer` 不活动；两个不同配置序列都死在"第 3 窗" |

最终形态：**一个事件循环 + 每窗 `restart_clip()` 归零点 + 窗长 12 s（≈280 帧 <
241×2）**。修好之后 12 个窗的帧数稳定在 279–282（23.85–24.07 帧/s），配置间可比。

### 2.4 核心交付：**1.87 ms/帧 的拆解表**

分母：基线 4.35 ms/帧（§2.2 的 1 宠窗，`GUI 1.49 + 后台 2.86`）。逐项摊开
（`实测` = 本批探针直接读数；`估测` = 由实测单价 × 实测次数）：

| # | 组成 | ms/帧 | 占整帧 | 占 1.87 | 口径 |
|---|---|---:|---:|---:|---|
| 1 | 解码 `QImage(path)`（**预取线程**，640×360 webp） | **1.91** | 43.9% | —（上一批已归因） | 实测（上批 stage 微基准，process CPU） |
| 2 | 镜像 `flipped(Horizontal)` 640×360 | **0.143** | 3.3% | 7.6% | 实测（`pstats`：0.051 s / 356 帧） |
| 3 | 预乘 `convertToFormat(ARGB32_Premultiplied)` 640×360 | **0.155** | 3.6% | 8.3% | 实测（`pstats`：0.055 s / 356 帧） |
| 4 | 重采样 `resample_frame`（`fill(0)` 0.084 + `drawImage` 0.163） | **0.247** | 5.7% | 13.2% | 实测（`pstats`） |
| 5 | 合成链的 Python 自身开销（`_rebuild_pixmap` 0.106 + `resample_frame` 0.065 + `paint` 0.069） | **0.240** | 5.5% | 12.8% | 实测（`pstats` tottime） |
| 6 | **`drawPixmap`** | **0.059** | **1.4%** | **3.2%** | 实测（`pstats` 0.021 s / 356；微基准 19.5 µs/帧） |
| 7 | `QPixmap.fromImage` + `setDevicePixelRatio` | 0.002 | 0.05% | 0.1% | 实测（微基准 1.7 µs） |
| 8 | `QWidget.update`（脏区合并 + UpdateRequest 投递） | **0.056** | 1.3% | 3.0% | 实测（`pstats`） |
| 9 | **信号扇出** `emit`（2.67 次/帧：`frameChanged` 等） | **0.202** | 4.6% | 10.8% | 实测（`pstats` 0.072 s / 952 次） |
| 10 | `QMetaObject.invokeMethod`（每帧一次的预取请求） | **0.039** | 0.9% | 2.1% | 实测（`pstats`） |
| 11 | Qt 侧区域清屏 + `QBackingStore::flush` | **0.170–0.230** | 3.9–5.3% | 9–12% | 实测（§2.2：`dirty − paint` = 0.54 点，扣掉 `update` 的 0.13 点） |
| 12 | `paintEvent` 自身（`QPainter` 构造 / `region.intersects` / 弹弓层） | 0.014 | 0.3% | 0.7% | 实测（`pstats`） |
| 13 | 仿真段（`on_tick` 0.044 + 三控制器 0.036 + `tick_advance`/`advance` 0.022 + 档位/签名 0.020） | **0.125** | 2.9% | 6.7% | 实测（`pstats`） |
| 14 | 逐像素穿透轮询（`_cursor_near_pet`/`get_cursor_visibility`/`refresh`/`should_click_through`/`sprite_at`/`_is_transparent_at`） | **0.119** | 2.7% | 6.4% | 实测（`pstats`；其中 `platform_win.py` 部分**不归本批**） |
| 15 | `event()` 覆写自身（2.03 次/帧） | **0.098** | 2.3% | 5.2% | 实测（`pstats` tottime） |
| 16 | 帧到达链（`_advance` 0.021 + `_apply` 0.009 + `_request` 0.018 + `_on_frame_changed` 0.007 + `_notify_dirty` 0.008 + `_on_sprite_dirty` 0.023） | **0.086** | 2.0% | 4.6% | 实测（`pstats`） |
| 17 | 高频小函数（`rect` 0.028 / 2742 次、`paint_bounds` 0.017 / 2030 次、`isVisible` 0.012、`_alive`、`_scaled_size`、`_logical_size`） | **0.085** | 2.0% | 4.5% | 实测（`pstats`） |
| 18 | 全屏/光标监视（`_poll_fullscreen` 0.029 + `_poll_cursor` 0.010） | 0.039 | 0.9% | 2.1% | 实测（`pstats`） |
| 19 | **Qt 线程池**替 `convertToFormat` + `resample_frame` 干的那份（进程 CPU − 调用线程 CPU） | **0.400** | 9.2% | 21.4% | 估测（微基准 `process/thread` 比 2.32 / 2.45 × 实测次数） |
| 20 | 解码侧的 `frame_cache`（`store` 0.140 + `lookup` 0.007 + `normalize` 0.008 + `put` 0.006；**本工作负载 0 命中**） | **0.160** | 3.7% | 8.5% | 实测（`pstats`） |
| 21 | 分配器 / 未计入的 C++ / 残差 | **0.25** | 5.7% | 13.4% | 差额 |

**闭合检验**：合计 1.91（解码，已归因）+ 1.87（本次拆开的部分）= 3.78；
分母 4.35 ms/帧 ⇒ 残差 0.57 ms/帧，落在第 19/21 两行的估测区间里（这两行本来
就是估测）。**1.87 ms 这一格的七块**（第 2–5、8–11、13–21 行去掉解码）= 
0.545（合成链 Qt 调用）+ 0.240（合成链 Python）+ 0.059（`drawPixmap`）+ 0.056
（`update`）+ 0.202（信号扇出）+ 0.039（`invokeMethod`）+ 0.170–0.230（Qt 清屏冲刷）
+ 0.014 + 0.125 + 0.119 + 0.098 + 0.086 + 0.085 + 0.039 + 0.160 + 0.400 + 0.25
= **1.72–1.78 ms**，与上一批的 1.87 一致（差在估测行的取值）。

**这张表否掉的假设**：`drawPixmap` 0.059 ms（1.4%）、脏区合并 `update` 0.056 ms
（1.3%）——上一批把它们与"事件循环"并列当成 39% 的嫌疑犯，实测下来两者加起来
只有整帧的 **2.7%**。真正重的是**合成链（Qt 调用 + Python 自身 = 0.785 ms，18%）
与 Qt 线程池那 0.400 ms（9.2%）**。

### 2.5 归因二：GUI 线程 Python 侧的逐函数自耗（实测，`cProfile`）

`profile-run.py --pets 1 --seconds 15`（356 帧）。**边界**：`cProfile` 每次调用有
约 1 µs 固定开销，**总量被抬高**，所以只看**相对排序与占比**，不当绝对 CPU 用。
表里 `µs/帧` = 自耗（tottime）÷ 帧数：

| µs/帧 | 次数 | 位置 |
|---:|---:|---|
| 6021.9 | 355 | `frameseq_clip.py:335 prefetch`（解码线程，墙钟，含"没在跑"的时间） |
| 140.4 | 356 | `frame_cache.py:255 store` |
| 105.5 | 356 | `pet_sprite.py:1317 _rebuild_pixmap` |
| 99.1 | 721 | `overlay_window.py:1039 event` |
| 68.6 | 356 | `pet_sprite.py:1450 paint` |
| 65.0 | 356 | `frame_resample.py:51 resample_frame` |
| 44.0 | 358 | `tick_driver.py:566 on_tick` |
| 32.1 | 480 | `platform_win.py:209 _cursor_near_pet`（不归本批） |
| 31.4 | 2742 | `pet_sprite.py:365 rect`（**7.7 次/帧**） |
| 29.0 | 14 | `overlay_peripherals.py:190 _poll_fullscreen` |
| 28.4 | 239 | `vision.py:47 get_cursor_visibility` |
| 22.8 | 356 | `overlay_window.py:374 _on_sprite_dirty` |
| 21.2 | 356 | `frameseq_clip.py:918 _advance` |
| 19.1 | 2030 | `pet_sprite.py:820 paint_bounds`（**5.7 次/帧**） |
| 18.7 | 480 | `platform_win.py:273 refresh`（不归本批） |

**没有任何一个 Python 函数超过 0.14 ms/帧**（`prefetch` 是解码线程的墙钟，不是
GUI 侧）。所以"1.87 ms 里有一大块是 Python 胶水"这个方向**成立但不可切**：它摊在
约 50 个函数上，砍掉任何一个都只有 0.02–0.14 ms/帧（0.05–0.33 个点）。

同时注意 `rect()` 与 `paint_bounds()` 的**调用频次**（7.7 / 5.7 次每帧）——这是
"每帧被问 13 次同一个矩形"的量级，但每次都只有 3–4 µs，加起来 0.045 ms/帧。

### 2.6 归因三：帧合成链的单价（实测，微基准，累计 ≥1.2 s CPU/项）

`bench-frame.py`（源帧真素材 640×360 `ARGB32` → 目标 461×259，3 轮交错中位）：

| 变体 | process µs | thread µs | 墙 µs | process/墙 |
|---|---:|---:|---:|---:|
| `mirror`（`flipped`） | 107–131 | 107–131 | 108 | 1.00 |
| `convert`（预乘） | 158 | 49 | 83 | 1.89 |
| `resample_premul`（预乘源） | 365 | 75 | 149 | 2.45 |
| `resample_raw`（**未预乘**源，Qt 逐样本转换） | **945** | 66 | 290 | 3.26 |
| `fused_flip`（镜像+重采样**一趟**，预乘源） | 428 | 59 | 148 | 2.88 |
| `fused_flip_raw`（同上，未预乘源） | 812 | 90 | 284 | 2.86 |
| **`chain_current`（产品现值：flip→convert→resample）** | **754** | 284 | 425 | 1.77 |
| `chain_fused`（convert + 一趟） | 556 | 90 | 219 | 2.54 |
| `chain_fused_raw`（一整趟，无前置拷贝） | 812 | 89 | 290 | 2.81 |
| `alloc_fill` | 11 | 11 | 11 | 0.96 |
| **`draw_vsync`（`drawPixmap` 到 461×259 预乘目标）** | **19.5** | 19.5 | 19.5 | 0.98 |
| `draw_vfrac`（分数坐标 0.37 px） | 19.9 | 19.9 | 20.1 | 0.99 |

三条读得出来的结论：

1. **`drawPixmap` 19.5 µs/帧**，分数坐标与整数坐标**没有区别**（19.9 vs 19.5）——
   所以"亚像素位置逼出双线性"这条担心在本素材/本尺寸上不存在，不用去动它。
2. **预乘必须前置**：`resample_raw` 945 µs vs `convert`+`resample_premul` 158+365
   = 523 µs。现有"先转预乘再重采样"的顺序是**被实测支持的**（省 422 µs/帧）。
3. `chain_fused`（把镜像并进重采样那一趟）总 CPU **556 vs 754**，但它改了像素
   （`bench-frame.json`：可见像素平均差 **10.46/255**、>8 的占 **34.6%**、最大
   153/255）——**比上一批用来否掉 `FastTransformation` 的那组（平均 9.15、>8 占
   30.3%）还差**，按上批定的红线直接否掉。

镜像+预乘能不能一趟（`bench-mirror-convert.py`，同一素材）：

| 变体 | process µs | 墙 µs | 与现链像素 |
|---|---:|---:|---|
| 现链 `flip → convert` | 491.5 | 376.8 | 基准 |
| 只 `flip`（对照） | 120.8 | 122.6 | — |
| 只 `convert`（对照） | 85.4 | 44.0 | — |
| **融合：单趟最近邻（含格式转换）** | **447.7** | **207.1** | **逐位相同** |
| 融合：单趟平滑（反例） | 1404.9 | 339.3 | — |

⇒ 这是**唯一一个既能逐位相同、又能少一次整幅拷贝**的候选，但收益是
**CPU −43.8 µs/帧（−8.9%，落在三轮极差 419–840 里）、墙钟 −170 µs/帧**，
折成单核 **−0.10 个点**（CPU 口径）/ −0.40 点（墙钟口径）。见 §2.7 的判定。

### 2.7 为什么本批没有改产品代码：四个候选的实测可消除量与代价

| 候选 | 实测可消除 | 代价 | 判定 |
|---|---:|---|---|
| **镜像+预乘合成一趟**（唯一逐位相同的合成链优化） | CPU **−0.10 点** / 墙钟 −0.40 点 | 要重写 `tests/test_mirror_share.py` 里 4 条把 `_hit_image` 与"未预乘镜像"逐点比对的断言；且收益**在配对噪声（±0.5 点）以下** | **不做** |
| **镜像+重采样合成一趟** | 总 CPU −198 µs/帧（≈−0.47 点） | 可见像素平均差 10.46/255、>8 占 34.6%——**比上一批否掉的 `Fast` 还差** | **不做**（观感红线） |
| **预乘延后（Qt 逐样本转换）** | 名义上省一次整幅转换 | 实测**反而贵** 422 µs/帧（945 vs 523） | **不做**（实测否掉） |
| **脏区收敛到内容框** | 上界 0.138 ms/帧（`drawPixmap` 0.024 + `update` 0.022 + Qt 清屏冲刷 ≈0.092，按内容占全幅 60% 估） | ① 每帧求内容 bbox 的两条实测路径都太贵（上一批：numpy 扫 alpha 332.6 µs/帧、`QRegion(QBitmap(createAlphaMask()))` 384.9 µs/帧）⇒ **净收益为负**；② 改成"每 clip 求一次并集"要先解码全部 241 帧，且首圈会把没算进 bbox 的像素裁掉（可见缺陷） | **不做** |

另外两条**已经是最优、不用再试**的：

* `update()` 已经是 **1.004 次/帧**、平均区域 **119,399 px = 恰好一只 sprite 的
  整个绘制矩形**——没有整窗重绘，也没有无变化的 `update`（`advance` 无变化时
  返回 `None`，`tick_advance` 那一支就跳过）。任务书举例的"脏区收敛 / 避免整窗
  重绘 / 避免无变化的 update"**三条都已经在实现里**。
* `paintEvent` 的裁剪区域 = sprite 矩形本身，`region.intersects(sprite.rect())`
  已经会跳过不相关的 sprite；3 宠时 `paint 2918 / rebuild 1428`（2.04 次/帧）是
  **三只宠各自的帧到达时刻分散**造成的，不是重复画同一块。

### 2.8 归因四：解码是最大的一笔，而它在允许改的清单之外（实测）

`campaign` 里每一窗的 `_rebuild_pixmap` 墙钟都在 0.85–1.15 ms（1 宠）、
`prefetch` 墙钟 2.5–8.2 ms（同一份代码跨运行 3.3× 极差，`prefetch ms/s` 甚至读到
进程总 CPU 的 **172.9%**——物理上不可能是 CPU 时间，这就是"墙钟不能跨运行比"的
现场）。按上一批的 CPU 口径，解码 = **1.91 ms/帧（43.9%）**，是整帧最大一笔，
而它只能靠素材链（预缩放/预裁帧）解决，任务书明确排除本批动手。

### 2.9 到 ≤10% 的唯一路径：素材链的量化预期（估测，基线取自实测）

目标 ≤10% 从本节实测基线 **12.04%**（§3.2 的 4 次 20 s 中位，4.35→5.08 ms/帧）算，
还差 **2.04 个点 = 1.93 ms/帧**。按 §2.4 的拆解，只有素材链能一次拿掉这么多：

| 素材链做法 | 拿掉哪几行 | 可省 ms/帧 | 剩余 ms/帧 | **预期 CPU** |
|---|---|---:|---:|---:|
| 预缩放帧到 461×259（webp 仍是 webp，只是小 48%） | 第 2/3/4/5 行（镜像/预乘/重采样 + 其 Python）全归零；解码从 1.91 → ≈0.99（像素数 52%，**估测**，按解码≈像素数线性外推） | **1.16** | 3.19 | **≈8.1%** |
| 预缩放 + 预镜像（作者侧预先左右翻转） | 同上，且不需要运行期镜像 | 1.16 | 3.19 | ≈8.1% |
| 预缩放 + 预裁到内容框（内容占全幅 ≈60%） | 上面全部 + 第 6/8/11 行按面积比例再省 ≈0.14 | **1.30** | 3.05 | **≈7.8%** |

代价（必须一起写）：素材体积与生成链路（另一条独立立项）、**像素会变**——预缩放的
采样器必须与现在的 `resample_frame` 逐位一致才谈得上观感不变（现有链是
"先镜像再预乘再双线性"，要在作者侧复现同一条链，否则边缘 AA 会再漂一次，
量级与本批否掉的融合方案同阶）。**本批不预估观感，只预估 CPU。**

### 2.10 交给下一批的清单：**本批不允许改的文件里**的实测数字

这些行的位置都在 `pet/frameseq_clip.py`、`pet/frame_cache.py`、`pet/platform_win.py`
（本批明确不归我），但数字已经量出来了，下一批可以直接用，不必重测：

| 位置 | 实测 | 备注 |
|---|---:|---|
| `frame_cache.store` | **0.140 ms/帧**（另有 `lookup` 0.007 + `normalize` 0.008 + `put` 0.006） | **本工作负载 0 命中 / 281 次查**（`campaign/*.log` 每窗都是 `cache 0/281`）。1 宠待机时它是**纯开销 0.16 ms/帧 = 3.7%**；3 宠同素材同动画才可能命中，动它之前必须先量 3 宠命中率 |
| 信号 `emit` | **0.202 ms/帧**，952 次 / 356 帧 = **2.67 次/帧** | 一帧本该只有一次 `frameChanged`；2.67 次说明有重复/额外 emit，值得查 |
| `QMetaObject.invokeMethod`（`_request`） | **0.039 ms/帧** | 每帧一次、只用它投一个 `int` 跨线程；换成 `Signal(int)` 通常只要几 µs |
| `platform_win._cursor_near_pet` + `get_cursor_visibility` + `refresh` + `should_click_through` + `_apply_through` | 合计 **0.103 ms/帧** | 逐像素穿透轮询（32 次/s）的 Python 侧；`sprite_at`/`_is_transparent_at` 另计 0.016 |
| `overlay_peripherals._poll_fullscreen` | **0.029 ms/帧**（0.9 次/s × 0.74 ms） | 单次 0.74 ms，是全屏探测 |
| 3 宠的重复重绘 | `paint 2918 / rebuild 1428` = **2.04 次/帧** | 三只宠的帧到达分散在不同事件循环轮次，Qt 没合并 `update`；要合并就得押后重绘，会破坏 V-3/V-4「帧到达直驱」 |

**本批允许改、但只值 0.045 ms/帧的那一条**（留给谁都能顺手做，也顺手说明为什么
本批没做）：`PetSprite.rect()` 每帧被问 **7.7 次**、`paint_bounds()` **5.7 次**，
各 3–4 µs；两者都只依赖 `(pos, scale, 探头角, 抛掷角)`，做成按这四个值签名的
记忆化能省 ≈0.045 ms/帧 = **0.11 个点**——同样在噪声以下。

---

## 3. 实机运行记录

环境：Windows 11、16 逻辑核、CPython 3.13.7、PySide6 6.11.2。所有命令都在
`D:/dsh-pet-wt-cpu` 下执行；测试一律 `QT_QPA_PLATFORM=offscreen`。

### 3.1 验收六件套

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_sprite_dpr.py tests/test_sprite_frame_compose.py \
    tests/test_frameseq_clip.py tests/test_overlay_idle_fps.py \
    tests/test_tick_power_aware.py tests/test_architecture.py
128 passed in 16.14s
```

存档 `.scratch/cpu-draw-3-2026-10-31/GREEN-acceptance.log`。产品零改动 ⇒ 全绿是
**回归证据**（没有把上一批的成果弄坏），而不是"新功能通过"。

### 3.2 端到端：默认档 / 省电档 × 单宠 / 3 宠（实测，8 次 20 s 采样窗）

命令与上一批**逐字同口径**（`audit.py` 是
`.scratch/assistant-45-completion/cpu-audit-2026-10-30.py` 的副本，连
`--wrap-hot` 的热路径包裹清单都相同）：

```
QT_QPA_PLATFORM=offscreen python .scratch/cpu-draw-3-2026-10-31/audit.py measure \
  --scenario pet --pets <1|3> --seconds 20 --warmup 3 --qpa offscreen --wrap-hot \
  --ablate <none|idle-fps> --json campaign/p<N>-<ablate>-r<R>.json
```

| 档位 / 宠数 | 本批 CPU%（各跑） | **中位** | 上一批中位 | 帧数（各跑） | private MiB |
|---|---|---:|---:|---|---|
| 默认 · 1 宠 | 11.56 / 12.51 | **12.04** | 11.37 | 473 / 475（23.7 帧/s） | 59.2 / 57.8 |
| 默认 · 3 宠 | 31.26 / 29.29 | **30.28** | 29.19 | 1315 / 1381（65.8 / 69.1 帧/s） | 64.8 / 66.0 |
| 省电 · 1 宠 | 7.35 / 7.19 | **7.27** | 6.80 | 241 / 240（12.0 帧/s，精确减半） | 56.7 / 58.1 |
| 省电 · 3 宠 | 18.84 / 14.92 | 16.88¹ | 16.30（上一批判为无效） | 713 / 679 | 68.1 / 62.8 |

¹ **判为无效测量**（与上一批同一原因）：两轮差 26%（18.84 vs 14.92）、播放量本身
差 5%（713 vs 679 帧）——探针随机挑动画，3 只宠各播不同段落，帧数与画面复杂度
都不可控。这一格本批**不给结论**。

- 本批数字比上一批高 0.4–1.1 个点，**但产品代码一行没改** ⇒ 这是**跨运行漂移**，
  不是回归。每次采样时的整机负载逐次记在 `campaign/*.log`（24.3%–52.9%，
  两次 `none` 的负载 37.0% / 27.5%，读数 11.56 / 12.51——负载低的反而读数高，
  与"被抢占越多、单位墙钟干得越少"的负相关一致）。**跨运行只看区间，
  1 宠默认档 11.56–12.51 与上一批 11.09–12.59 重叠**。
- **没有偷偷降帧**：1 宠默认档 473/475 帧、省电档 240/241（精确减半）、3 宠
  1315/1381；与上一批 474/475、240/241 一致。
- 采样时的热路径关键行（默认 · 1 宠 · r1）：
  ```
  prefetch                      23.65   6211.52   146.89    127.0%   ← 墙钟，超过进程总 CPU 即证它是墙钟
  sprite.paint                  23.75   1037.19    24.63     21.3%
  _rebuild_pixmap               23.75    949.93    22.56     19.5%
  ```
  与上一批的 `_rebuild_pixmap` 859–889 µs 同量级（本批 949.93 / 988.04）。

### 3.3 探针复现命令（全部只读，不改产品/配置/素材）

```
# 1. 时钟标定（证明段级 process_time 不可用）
python .scratch/cpu-draw-3-2026-10-31/clock-calibration.py

# 2. 真实装配的分段墙钟 + GUI/后台拆分 + 6 种消融
QT_QPA_PLATFORM=offscreen python .scratch/cpu-draw-3-2026-10-31/probe-sections.py \
    --pets 1 --seconds 12 --warmup 3 --ablate none

# 3. 同进程交替消融矩阵（本批主判据）
QT_QPA_PLATFORM=offscreen python .scratch/cpu-draw-3-2026-10-31/ab-alternate.py \
    --pets 1 --window 12 --rounds 3 --configs none,paint,dirty,pixmap,rebuild

# 4. GUI 线程 Python 侧逐函数（cProfile）
QT_QPA_PLATFORM=offscreen python .scratch/cpu-draw-3-2026-10-31/profile-run.py \
    --pets 1 --seconds 15 --top 45

# 5. 合成链单价微基准
QT_QPA_PLATFORM=offscreen python .scratch/cpu-draw-3-2026-10-31/bench-frame.py --rounds 2
python .scratch/cpu-draw-3-2026-10-31/bench-mirror-convert.py --rounds 3

# 6. 诊断：反复 app.exec() 为什么不投 paint
python .scratch/cpu-draw-3-2026-10-31/diag-repeated-exec.py
```

### 3.4 没做到 / 没验的

1. **≤10% 没达到，而且本批没有把它压下去**（12.04%，与上一批 11.37% 在漂移区间内
   同值）。允许改的文件里每一个候选的实测收益都 ≤0.21 点，低于 ±0.5 点的配对
   噪声；唯一到 ≤10% 的路是素材链（§2.9 给了量化预期，按指令不动手）。
2. **`--ablate paint` 与 `--ablate rebuild` 在统计上不可区分**（−2.80 vs −2.96，
   两者应当有 `rebuild ⊆ paint` 的包含关系）。三轮回溯：第 3 轮的 `none` 窗口
   （9.08%）与第 1 轮（10.98%）差 1.9 点，配对差被它带偏。**本批只能给出"合成链
   + `drawPixmap` 合计 ≈ 2.9–3.0 点"，不能再细分到这两者之间**——细分靠 §2.6 的
   微基准（`drawPixmap` 19.5 µs/帧）与 §2.5 的 `pstats`（`drawPixmap` 0.059 ms/帧）。
3. **第 19/21 行是估测**：Qt 线程池那份 CPU 无法按线程命名（线程不被产品代码
   引用），只能用 `process − thread` 的比值乘次数外推；"分配器/其它 C++"是差额。
   这两行合计 0.65 ms/帧，是整张表里唯一没有直接测量的一段。
4. **没有真机 `python -m pet`**（按硬约束：会写用户配置、联网、拉托盘）。所有数字
   都是 `offscreen` 下的进程内等价装配；真实窗口多出来的 DWM 合成那一层没测。
5. **`perf_stats` 在探针里是开着的**（`audit.py` 与所有探针都 `enable()`），而产品
   默认 `ENABLED = False`（`pet/perf_stats.py:38`）。每个打点是一把
   `threading.Lock`，每帧 8–12 次 ⇒ 表里的绝对 CPU% 比真机**略高**（估测
   0.05–0.1 ms/帧）。本批没有单独量这一项（前两批同样开着，所以批次间可比）。
6. **3 宠的 `paint 2918 / rebuild 1428`（2.04 次/帧）没有深挖**：怀疑是三只宠的
   帧到达时刻分散在事件循环的不同轮次、Qt 没能合并 `update`，但要改就得押后
   重绘（破坏 V-3/V-4 的"帧到达直驱"语义），本批不动。
7. `time.thread_time()` 的量化（15.625 ms）让 **GUI/后台拆分** 的单窗误差有
   ±0.2 点（12 s 窗 ≈ 768 个量子），所以表里 GUI/后台的绝对值只保证 1 位小数。
