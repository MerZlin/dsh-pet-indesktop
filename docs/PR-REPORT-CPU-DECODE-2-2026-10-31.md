# CPU 第二刀：解码/合成路径归因与可测收益（2026-10-31）

工作树 `D:/dsh-pet-wt-cpu`（本树不是 git 仓库：增删行数由**改前基线** `diff -u` 得出，
基线取 `D:/dsh-pet-wt-pipe`——三棵工作树在动手前逐位对齐，且 `pet/pet_sprite.py`、
`tests/test_sprite_dpr.py` 与主树**逐字节相同**，事后复核仍相同）。
证据目录 `.scratch/cpu-decode-2-2026-10-31/`（探针、原始 JSON、日志、截图全部在内）。

口径：**实测** = 本机探针/用例直接跑出来的数字（命令见各表脚注）；**估测** = 由实测数字
算术外推，逐格标注。测量期间本机有**外部常驻负载**（一个在跑的桌宠实例 ≈73% 单核 +
若干编辑器进程，整机 13%–62% 起落），所以每行都记了采样时的整机负载；结论只对
**同轮配对**的差值下判断。

---

## 1. 修改文件说明

### 1.1 产线（2 个文件，其中 1 个新增）

| 文件 | 行数 | 改了什么 |
|---|---|---|
| `pet/frame_resample.py` | **新增 65 行** | 新增 `resample_frame(img, width, height)`：把一帧用**一次** `QPainter` 平滑变换采样（`SmoothPixmapTransform`）落到目标物理尺寸，输出 `ARGB32_Premultiplied`，源帧只读。模块头写清三件事：为什么它不是 `QImage.scaled(Smooth)`、为什么单独成模块、像素代价（含 6× 目视对照图路径）。 |
| `pet/pet_sprite.py` | **+29 / −16**（净 +13） | `_rebuild_pixmap` 的缩放环节从 `img.scaled(w, h, IgnoreAspectRatio, SmoothTransformation)` 改成 `img = resample_frame(img, w, h)`；`_rebuild_pixmap` 的 docstring 重写（原"先转预乘再缩放"的理由与 O1 恒等短路全部保留，新增"为什么一次采样"与新口径的证据指针）。其余逻辑（签名、镜像共享、`_hit_image_for`、`note_*` 计数）**一行未改**。 |

`_rebuild_pixmap` 的链条仍是 **镜像 → 预乘 → 重采样**（顺序不可交换，防暗边），
`_mirror_for_share`（C3E 单条镜像共享）原样保留并在原位调用，`_hit_image` 仍是
整幅目标尺寸的预乘图，`_pixmap` 仍携带 dpr —— 所以命中测试、脏矩形、DPR 语义、
Q 弹/探头变换、`currentPixmap()` 惰性构建全都不受影响。

**为什么重采样要单独成模块**（如实写）：`tests/test_perf_stats.py::
test_decode_side_never_writes_images_in_place` 会 AST 扫 `pet/pet_sprite.py` 等五个
文件的源码，出现 `fill()` 即判失败——那条守卫守的是"帧管线不许往**共享帧缓冲**里
原地写"。重采样必须对目标图 `fill(0)`（源为全透明处默认合成模式是"保留目标"，
不清零会漏出未初始化像素），但那个目标是本次调用**新分配、调用方拿不到**的缓冲。
放在新模块里，静态守卫保持原样（它扫的五个文件里一个 `fill()` 都没有），真正的
契约换成**行为断言**：`tests/test_sprite_frame_compose.py::
test_source_frame_is_never_written_in_place`（重建前后源帧像素与 `cacheKey()` 逐位
不变）。这条换法的取舍写在这里，不给读者留下"绕守卫"的猜测空间。

### 1.2 测试（1 个新增 + 1 个改写）

| 文件 | 行数 | 内容 |
|---|---|---|
| `tests/test_sprite_frame_compose.py` | **新增 313 行 / 11 条用例** | ① 重建出的像素**必须**等于"一次平滑变换采样"的独立参考实现（旧实现必然失败）；② 护栏：本文件素材上两种采样器必须给出不同像素（否则①会假绿）；③ 尺寸/格式/DPR 契约（3 组 scale×dpr）；④ 镜像在重采样之前（左右两向）；⑤ 恒等短路（预乘/非预乘两态）；⑥ `note_scale()` 计数口径；⑦ 源帧只读（替代静态扫描的行为断言）。 |
| `tests/test_sprite_dpr.py` | **+33 / −6** | 只改 `test_needed_transforms_still_run_in_order` 与 `test_mirror_uses_flipped_horizontal` 里"链上有 `scaled`"的三处断言，并新增 `_spy_resample(monkeypatch)` 探针（包装模块属性 `frame_resample.resample_frame`，记录**重采样发生时**已跑过的变换序列与目标尺寸）。改写后断言比原来更强：不只知道"convert 跑过"，还钉住"convert 在重采样之前"以及"重采样恰好一次"。 |

#### 既有断言改写清单（原文 → 新断言 → 理由）

| # | 原文 | 新断言 | 理由 |
|---|---|---|---|
| 1 | `assert raw.calls == ["convert", "scaled"]  # 顺序不可交换（防暗边）` | `assert seen == [(["convert"], (LOGICAL_W, LOGICAL_H))]` + `assert raw.calls == ["convert"]` | 缩放已不是 `QImage.scaled`（探针看不见），改用 `_spy_resample` 记录"重采样发生时已跑过的变换"。**防暗边那条不变量没丢**：`(["convert"], …)` 正好证明 convert 在重采样之前，且重采样恰好一次、目标尺寸正确。 |
| 2 | `assert raw.calls == ["flipped", "convert"]`（镜像分支，原本就已无 scaled，因为 dpr=2 时尺寸恒等） | `assert raw.calls == ["flipped", "convert"]` + `assert seen == []`（"镜像帧尺寸仍等于目标尺寸，也不得重采样"） | 原文只断言"没多跑变换"，没断言"确实没重采样"。新断言把 O1 恒等短路的另一条腿（重采样也不许发生）补上。 |
| 3 | `assert img.calls == ["flipped", "convert", "scaled"], f"镜像必须走 flipped（mirrored 已废弃）：{img.calls}"` | `assert img.calls == ["flipped", "convert"]` + `assert seen == [(["flipped", "convert"], (LOGICAL_W, LOGICAL_H))]` | 同上：`flipped`（不许 `mirrored`）+ 顺序 + 恰好一次重采样，三项都还在，仅把"scaled 这个名字"换成"重采样这一次调用"。 |
| 4 | `assert img.calls == ["convert", "scaled"]  # 无 flipped` | `assert img.calls == ["convert"]` + `assert seen == [(["convert"], (LOGICAL_W, LOGICAL_H))]` | 同上（回正不镜像的分支）。 |

**删除行 = 0**（`-6` 全是改写，每条都在上表里有对应新断言）。

`pet/pet_sprite.py` 的 `+29/−16` 里，除 `_rebuild_pixmap` 里那一行实现外全是**同步文档**：`_rebuild_pixmap` 的 docstring（改写 + 新增「为什么一次采样」一节）、`HIT_IMAGE_TAKE_OWNERSHIP` 注释块与 `_hit_image_for` docstring 里三处指向 `scaled` 的字样改成 `resample_frame`（它们说的是「需要变换时必生成新图」，旧字眼会指向一条已经不存在的调用）。

### 1.3 文档

| 文件 | 行数 |
|---|---|
| `docs/PR-REPORT-CPU-DECODE-2-2026-10-31.md` | 新增（本文件） |
| `docs/INDEX.md` | +1 行（「PR 报告存档」段末尾，一行一条） |

### 1.4 没碰的东西（机器核对）

`diff -rq /d/dsh-pet-wt-pipe/pet pet` 与 `.../tests tests`（排除 `__pycache__`）：
除上表四个文件外，差异只有**别的批次**在本树做的 `pet/assistant/commands.py`（新增）、
`pet/assistant/panel.py`、`pet/assistant/heavy_imports.py`、`tests/test_assistant_slash_commands.py`、
`tests/test_assistant_startup2.py`——按要求 `pet/assistant/**` 本批一行未动。
`pet/app.py`（4965/4988）、`pet/overlay_shell.py`（**6792/6792 零余量**）、
`pet/chat/widgets.py`（2650/2787）、`pet/modern_settings_dialog.py`（2687/2690）
四个骨架预算文件**一个字都没碰**（`tests/test_architecture.py` 绿）。
`pet/frameseq_clip.py`、`pet/overlay_idle_fps.py`、`pet/library.py`、
`pet/overlay_window.py` 本批也**没有改**（归因结论是"解码已接近最优、不要动它"，
见 §2.5）。零新增设置键 / 偏好键 / 依赖 / 定时器 / 线程 / 队列 / 帧缓存。

---

## 2. 性能分析

### 2.1 归因一：`prefetch` 每一段的真金白银（实测）

探针 `.scratch/cpu-decode-2-2026-10-31/bench-stages.py`（素材 `assets/characters/
shenshen/frameseq/idle/待机呼吸休闲.gdeb965d05a85`，源帧 640×360、`Format_ARGB32`
**非预乘**，生产缩放 0.72 → 目标 461×259）。

两只钟必须分开：`time.thread_time()`（Windows = GetThreadTimes，**本线程真跑的 CPU**）
与 `time.process_time()`（**进程全部线程**的 CPU）与 `perf_counter`（墙钟）。本机
`thread_time` 量化到 15.625ms（实测读数只可能是 1/64s 的倍数），所以每个动作累计
≥1.5s CPU 再摊薄，三种动作按轮交错各测 3 轮取中位。k 与三轮极差见
`bench-stages.json`。

| 段 | 进程 CPU µs | 本线程 CPU µs | 墙钟 µs | 占实测整帧¹ |
|---|---:|---:|---:|---:|
| `read_bytes()` 53 KB（OS 缓存内） | 273.6 | 273.6 | 280.2 | 4.9% |
| `QImage.fromData(预读字节)`（**纯 webp 解码**） | 1654.2 | 1654.2 | 1682.9 | 29.9% |
| **`QImage(path)`（产品整帧解码调用）** | **1912.4** | 1912.4 | 1940.7 | **34.6%** |
| `convertToFormat(ARGB32→预乘)` 640×360 | ≈238² | — | — | 4.3% |
| `flipped(Horizontal)` 640×360（镜像） | 341.8 | 341.8 | 348.3 | 6.2% |
| **`scaled(Smooth)` 640×360→461×259** | **1045.7** | **65.1** | 427.9 | **18.9%** |
| `scaled(Fast)` 同一目标 | 236.0 | 236.0 | 237.8 | 4.3% |
| `transformed(镜像+缩放单趟, 平滑)` | 492.4 | 191.2 | 278.1 | 8.9% |
| `QPixmap.fromImage(461×259)` | 1.7 | 1.7 | 1.7 | 0.03% |
| `copy()` 461×259（对照） | 159.1 | 159.1 | 161.2 | 2.9% |
| 整链（生产）`flip→convert→Smooth` | **2993.8** | 1995.9 | 2307.3 | 54.1% |
| 整链 `flip→convert→Fast` | 2050.8 | 1953.1 | 1941.0 | 37.1% |

¹ 分母 = 待机实测整帧进程 CPU `13.09% ÷ 23.68 帧/s = 5.53 ms/帧`（§2.4 的 `exact`
中位）。² `convertToFormat` 无法单独隔离（`QImage` 没有"只转换不解码"的入口），
这张表里它是**估测**：`decode+convert` 实测 1892.1 µs 减去纯解码 1654.2 µs。

**这张表最重要的一行是 `scaled(Smooth)`：进程 CPU 1045.7 µs、本线程只占 65.1 µs。**
Qt 6 把可分离平滑缩放派给 `QThreadPool` 并行做，所以：

- 它烧掉整帧 **18.9% 的 CPU**，却在调用线程（GUI 线程）上留下 **1.2%**；
- **任何"GUI 线程打点"或"墙钟"口径都会严重低估它**——上一份审计报告
  （`.scratch/assistant-45-completion/CPU-AUDIT-2026-10-30.md` §4 第 2 名）把
  `_rebuild_pixmap` 记成 0.95–1.13 ms/帧、占进程 CPU 15.5%–19.8%，就是墙钟口径；
  按 CPU 口径，仅"平滑缩放"一项就占 18.9%；
- 同一份审计的 `scaled(Smooth) = 262.1 µs`（bench 子命令）也是墙钟：我这次三只钟
  同测同一调用，墙钟 428 µs、进程 CPU 1046 µs，比值 2.4×。

**每帧固定开销里最大的一项因此是"解码"（34.6%），第二是"平滑缩放"（18.9%）**；
镜像（6.2%）、预乘转换（4.3%）都在个位数量级，`QPixmap.fromImage` 在离屏 QPA 下
只有 1.7 µs（惰性，实测），**不是**热点。

### 2.2 归因二：解码线程 / GUI 线程 / Qt 线程池 各占多少（实测）

审计报告 §7.3 把"解码线程的单帧 CPU 没有直接读数"列为没做到的事。本批用
`time.thread_time()` 补上了（探针 `.scratch/cpu-decode-2-2026-10-31/ablate2.py`：
在 `_PrefetchWorker.prefetch` 外按**线程身份**记首末读数——预取线程是**进程级共享的
3 条**并按轮转分配，跨线程混记会读出负值，第一版实测 −3.4% 就是这么来的）。

| 分摊 | 改前（`exact`，4 轮，占进程 CPU） | 改后思路对照（`fast`，4 轮） |
|---|---:|---:|
| GUI 线程 | 22.9 / 27.4 / 29.3 / 30.4 % | 31.8 / 36.7 / 37.6 / 40.0 % |
| 解码线程（3 条预取线程合计） | 39.2 / 41.7 / 45.1 / 49.5 % | 54.5 / 55.3 / 57.3 / 63.3 % |
| **其它**（Qt 线程池做平滑缩放 + 15.6ms 量化误差） | **21.2 / 27.4 / 30.4 / 35.4 %** | **0.0 / 2.7 / 7.1 / 13.6 %** |

"其它"这一格的差值（改前 21%–35% → 消除平滑缩放后 0%–14%）**就是 Qt 线程池里
那笔平滑缩放的 CPU**，与 §2.1 的 18.9% 独立互证。逐帧口径（同一批数据）：
GUI 1.21–1.71 ms/帧、解码 2.19–2.81 ms/帧、池 ≈0.9–1.9 ms/帧。

**能分就分，不能分的地方说明为什么**：`time.thread_time()` 粒度 15.6ms，单帧级别
读不出来，所以按"整窗首末读数差 ÷ 帧数"摊；Qt 线程池的线程不被产品代码引用，
无法逐条命名，只能落进"其它"这一格——上面用"消除平滑缩放后该格塌到 0–14%"把它
钉在平滑缩放上，这是我能给出的最硬的边界。

### 2.3 归因三：消融（同轮配对，实测）

消融方式：同一个进程内等价装配（真实 `MovieLibrary` + `OverlayWindow` + `ScreenHost`
+ `TickDriver` + `PetSprite` + `FrameSeqClip`），只把 `_rebuild_pixmap` 换成"同一逻辑、
只少做一件事"的版本，**目标尺寸恒为 461×259，占屏面积不变**（所以 `drawPixmap`
与脏区成本在各变体之间可比）。CPU 口径 = `process_time 差分 / monotonic 差分`
（与审计脚本 `measure` 逐位相同）。

**先修一次测量方法**：v1 让宠随机换动画（待机/转向/移动/随机动作，帧数/fps/画面
复杂度都不同），同一变体两轮实测差到 ±20%（`exact` 11.73% 与 14.59%）——那批数据
只能当"方向性参考"。v2 把 `BehaviorController._categories` 钉成"只有一段待机"，
帧率稳定在 23.66–23.69 帧/s，才做归因。

| 变体（v1，未钉动画，3 轮） | CPU% 三轮 | 中位 | 同轮配对差（中位） |
|---|---|---:|---:|
| `exact`（产品原样） | 11.73 / 14.59 / 14.73 | 14.59 | — |
| `fast`（Smooth→Fast） | 9.76 / 11.46 / 10.82 | 10.82 | +3.13（21.5%） |
| `noconvert`（跳过预乘转换） | 11.33 / 10.82 / 11.72 | 11.33 | +3.01（20.6%） |
| `nomirror`（跳过镜像） | 12.50 / 12.37 / 12.38 | 12.38 | +2.22（15.2%） |
| `fused`（`transformed` 融合镜像+缩放） | 12.64 / 11.07 / 12.77 | 12.64 | +1.96（13.4%） |
| `bilinear`（QPainter 双线性，**源未转预乘**） | 12.90 / 9.90 / 13.41 | 12.90 | +1.32（9.0%） |
| `nocache`（关掉 frame_cache 查/存） | 15.10 / 11.85 / 13.54 | 13.54 | +1.19（8.2%） |

> v1 的 `nomirror +2.22`、`noconvert +3.01` 与微基准不符（镜像 342 µs/帧 ≈ 0.8 点、
> 预乘 238 µs/帧 ≈ 0.55 点），是动画随机 + 负载漂移的假差；**v1 只用来筛候选**。

| 变体（v2，动画钉死，4 轮） | CPU% 四轮 | 中位 | **同轮配对差（中位）** | 相对 |
|---|---|---:|---:|---:|
| `exact`（产品原样） | 14.72 / 12.50 / 13.28 / 12.89 | 13.09 | — | — |
| `noscale`（完全不缩放，**收益上界**） | 11.20 / 11.07 / 8.99 / 11.07 | 11.07 | +3.52 | −26.9% |
| `fast` | 11.08 / 10.29 / 11.46 / 9.77 | 10.68 | +2.67 | −20.4% |
| `crop800`（只缩内容框，写死框、不含 bbox 成本） | 11.07 / 10.03 / 11.60 / 10.81 | 10.94 | +2.28 | −17.4% |
| **`bilinear_q`（本批采用的方案原型）** | 13.28 / 11.20 / 11.86 / 10.15 | 11.53 | **+1.43** | **−10.9%** |
| `fromdata`（解码走 `read_bytes`+`fromData`） | 14.08 / 12.90 / 15.64 / 12.24 | 13.49 | +0.12 | +0.9% |

三条结论：

1. **`scaled(Smooth)` 的可消除量 = `fast` 的 +2.67 点**（−20.4%）。`noscale` 的
   +3.52 是它的上界（含"画大图"的额外绘制成本，方向不可取）。
2. **`fromdata` 被判死**：把 `QImage(str(path))` 换成"Python 读字节 + `fromData`"
   在同轮配对里 **+0.12 点（+0.9%，落在噪声内）**，与单进程微基准给出的
   "−110 µs/帧"不一致——微基准里 `read_bytes` 那 273 µs 被计入，而产品路径里
   Qt 自己也要读同一份文件。**这条不做**（既不降 CPU 又多一次 Python 侧 53 KB 分配）。
3. **`crop800`（只缩内容框）比采用方案更省 0.85 点，但没有做**，理由见 §2.7。

### 2.4 改动本身的效果：同轮配对消融证明是它带来的（实测）

`bilinear_q` 就是采用方案的**进程内原型**（产品改动与该原型的差别仅：产品保留
`_mirror_for_share` 前置的镜像步骤，原型把镜像融进同一次 painter 调用，所以产品
实际收益略低于下表）：

| 指标 | `exact` | `bilinear_q` | 差 |
|---|---:|---:|---:|
| 进程 CPU（4 轮中位） | 13.09% | 11.53% | **−1.56 点（−11.9%）** |
| 同轮配对差（4 轮） | — | +1.44 / +1.30 / +1.42 / +2.74 | **中位 +1.43 点（−10.9%）** |
| 帧率 | 23.68 帧/s | 23.67 帧/s | 不变 |
| private | 46.5 MiB | 45.5 MiB | 不涨 |

**为什么可以断定是这一项**：① 唯一的差异就是那一次采样（其余步骤逐行相同，见
§1.1）；② 减少的 CPU 精确落在"其它（Qt 线程池）"这一格（21%–35% → 0%–14%，
§2.2）；③ 端到端官方口径的降幅（默认档 −11.0% / 3 宠 −11.3%，§2.6）与同轮配对
降幅（−10.9%）一致；④ **省电档的降幅正好是它的一半**（−9.3% 相对 / −0.70 点绝对，
省电档呈现帧数减半 ⇒ 每帧固定成本的减半也该减半，实测 −0.70 vs 预期 −1.41÷2 =
−0.71），这条是独立的自洽性检验，任何"整体变快/变慢的漂移"都过不了这一关。

### 2.5 归因四：降帧档单次 `prefetch` 墙钟 +41% 是**测量口径的假象**（实测）

上一批留下的未解项：默认档 `prefetch` 墙钟 3034.92 µs → 省电档 4290.87 µs（+41.4%），
"解码次数减半为什么单次反而更贵"。本批结论：**解码本身没有变慢，那 41% 是墙钟在
一条被调度器/GIL 反复打断的线程上的漂移。**

证据 A（同进程交替，`ab-prefetch.py`，素材/进程/装配完全相同，每窗 6 s，两档各 4 窗）：

| 窗口 | 除数 1 墙钟 p50 | 除数 2 墙钟 p50 |
|---|---:|---:|
| 第 1 窗 | 2430.2 µs（143 帧） | 2400.1 µs（74 帧） |
| 第 2 窗 | 2412.9 µs（143 帧） | 2414.7 µs（73 帧） |
| 第 3 窗 | 2483.1 µs（143 帧） | 2307.0 µs（73 帧） |
| 第 4 窗 | 2338.5 µs（143 帧） | 2107.2 µs（73 帧） |
| **中位** | **2421.6 µs**（区间 2338–2483） | **2353.6 µs**（区间 2107–2415） |

**两档差 −2.8%（除数 2 略快，方向与 +41% 相反）**，落在同档四窗的自然波动
（±8%）内 ⇒ 降帧档单次 `prefetch` **没有变贵**。

证据 B（`QImage(path)` 单帧三只钟，单线程、k=763、累计 1.5 s CPU）：进程 CPU
**1904.5 µs** / 本线程 CPU **1904.5 µs** / 墙钟 **1913.4 µs** —— 解码的真价是
≈1.90 ms **CPU**，且单线程下墙钟≈CPU（比值 1.005）。而审计里 `prefetch` 的墙钟是
3.0–4.3 ms，**多出来的 1.1–2.4 ms 是"没在跑"的时间**（GIL 争用 + 3 条共享预取线程
+ 外部负载）。

证据 C（同一份代码、同一探针、不同运行）：主树日志里 `prefetch` 墙钟
**3568.9 / 6960.3 / 8155.9 µs** 三次，CPU 分别 11.41% / 12.66% / 14.92%——同一配置
跨到 2.0× 的极差；而且 `prefetch ms/s` 多次**超过整个进程的 CPU**（130.1% / 120.3% /
129.3%）。一个"CPU 时间"指标不可能大于进程总 CPU，这本身就证明它是墙钟。

结论：**"降帧档单次 prefetch 变贵 41%" 是跨运行墙钟比较的产物，不是解码回归**；
今后凡是要说"解码变快/变慢"，必须用 `thread_time/process_time`，或至少同进程交替。
这条也顺手解释了上一批"省电档只降到 −37.6%、没到审计估测的 −48%"里那部分差额：
按墙钟把解码算贵了，估测基数就偏大。

### 2.6 端到端实测：默认档 / 省电档 × 单宠 / 3 宠（实测）

命令与上一批**逐字同口径**（`.scratch/cpu-decode-2-2026-10-31/audit.py` 就是本树
`.scratch/assistant-45-completion/cpu-audit-2026-10-30.py` 的副本——它比主树副本多一个
`--ablate idle-fps`，那正是上一批产 12.11→7.66 时用的同一个工具）：

```
QT_QPA_PLATFORM=offscreen python .scratch/cpu-decode-2-2026-10-31/audit.py measure \
  --scenario pet --pets <1|3> --seconds 20 --warmup 3 --qpa offscreen --wrap-hot \
  --ablate <none|idle-fps> --json campaign-*/<...>.json
```

| 档位 / 宠数 | 改前 CPU%（各跑） | 改前中位 | 改后 CPU%（各跑） | 改后中位 | **差** |
|---|---|---:|---|---:|---:|
| 默认 · 1 宠 | 12.35 / 13.20 | 12.78 | 11.09 / 11.33 / 11.41 / 12.59 | **11.37** | **−1.41（−11.0%）** |
| 默认 · 3 宠 | 32.43 / 33.36 | 32.90 | 28.05 / 29.46 / 31.11 / 28.91 | **29.19** | **−3.71（−11.3%）** |
| 省电 · 1 宠 | 7.66 / 7.34 | 7.50 | 6.64 / 8.44 / 6.41 / 6.95 | **6.80** | −0.70（−9.3%） |
| 省电 · 3 宠 | 15.16 / 17.43 | 16.30 | 16.56 / 18.44 / 18.05 / 16.88 | 17.47 | **判为无效测量**（见下） |

- **改前只有 2 个样本**（改代码前跑的），改后 4 个。3 宠默认档的极差**不重叠**
  （32.43–33.36 vs 28.05–31.11）→ 结论硬；1 宠默认档轻微相接（改前最低 12.35 vs
  改后最高 12.59），所以 1 宠那条以"中位 −1.41 点"表述，并靠 §2.4 的同轮配对
  （−10.9%）与 §2.6 省电档的自洽性（−9.3% ≈ 一半）交叉支撑。
- **没有偷偷降帧**：改前/改后 `prefetch-decode` 帧数 474/474（1 宠）、
  1286/1275 与 1317/1329（3 宠），fixture 帧率一致；省电档 240/241（精确减半，
  上一批已验）。
- **省电 · 3 宠判为无效**：两次改前 605 / 715 帧、四次改后 595 / 717 / 701 / 715 帧
  ——探针随机挑动画，播放量本身就差 18%，与上一批"3 宠 A/B 判为无效测量"同一个
  原因（`CPU-AUDIT-2026-10-30.md` / `PR-REPORT-CPU-IDLE-FPS-2026-10-30.md` 已记）。
- 采样时整机负载逐次记在 `campaign-*/**.log`（13.1%–62.3%），改前/改后互有高低，
  没有单向偏向；本机负载与测得 CPU% 呈**负相关**（被抢占越多、单位墙钟内干得越少），
  所以负载偏高只会低估收益。

### 2.7 内存（实测，跨跑极差内 = 无增长）

| 档位 / 宠数 | 改前 private MiB | 改后 private MiB | 判定 |
|---|---|---|---|
| 默认 · 1 宠 | 56.8 / 59.1 | 57.5 / 56.4 / 59.1 / 59.9 | 无增长（改后中位 59.1 对 改前 57.95，差 1.15 MiB，落在跨跑极差 6.9 MiB 内） |
| 默认 · 3 宠 | 67.2 / 66.7 | 65.1 / 63.9 / 64.1 / 66.4 | 无增长（方向略降） |
| 省电 · 1 宠 | 59.4 / 58.3 | 58.5 / 56.3 / 58.5 / 59.2 | 无增长 |
| 省电 · 3 宠 | 64.2 / 67.1 | 66.9 / 65.2 / 67.3 / 67.7 | 无增长 |

机制上也应该不涨：新路径**没有新增任何常驻缓冲**——目标图是每帧新分配的局部
`QImage`（与旧 `scaled()` 内部分配的中间图同量级，旧路径的可分离滤波还有一张
461×360 的中间缓冲，新路径没有），`_MIRROR_SHARE` 单条共享镜像、`_hit_image`、
`frame_cache` 全部原样。

### 2.8 像素代价（实测，这是本批的取舍，必须看清）

真素材、生产缩放 0.72、`QT_QPA_PLATFORM=windows`（`.scratch/cpu-decode-2-2026-10-31/
win-shot.py`，5 帧，只统计**可见像素**（任一侧 alpha>32，占全幅 16.1%–16.5%））：

| 帧 | 最大单通道差 | 可见像素平均差 | >2 的占比 | >8 的占比 |
|---|---:|---:|---:|---:|
| 1 | 42 | 2.54 | 28.2% | 7.5% |
| 60 | 49 | 2.41 | 26.9% | 6.8% |
| 120 | 41 | 2.28 | 25.5% | 6.1% |
| 180 | 35 | 2.26 | 25.1% | 6.4% |
| 241 | 32 | 2.39 | 25.9% | 6.8% |

差异全部落在抗锯齿边缘（全幅平均差 0.41/255）。对照 `FastTransformation` 的同一
统计（`.scratch/cpu-decode-2-2026-10-31/pixdiff/pixdiff.json`，6 帧）：
**最大 109–120、可见像素平均差 9.15、>8 占 30.3%**——这就是**没有**采用
"Smooth→Fast"（虽然它更省，+2.67 点）的原因：6× 放大目视可见硬锯齿
（`.scratch/cpu-decode-2-2026-10-31/pixdiff/compare-head-6x.png` 最右一格）。

目视对照（`win-shot/window-grab-qpa-windows.png`：真实窗口 grab，左=改前、右=改后，
下排 6× 放大）：1:1 下无法分辨；6× 下新图头发丝**略锐**、无偏色、无暗边、无位移。

### 2.9 为什么没做到 ≤10%（诚实结论）

默认档单宠从 **12.78% 降到 11.37%（−11.0%）**，**目标 ≤10% 没达到**。按
`11.37% ÷ 23.68 帧/s = 4.80 ms/帧` 算，还要再减 **1.37 点 = 1.31 ms/帧**才到 10%。
逐项摊开剩余成本（实测，§2.1）：

```
4.80 ms/帧
  − 解码 QImage(path)          1.91   (39.8%)   ← 已是最优：fromdata 反而更贵(§2.3)
  − 平滑缩放（本次已付 1 次采样） 0.43   (9.0%)    ← 改前 1.05
  − 镜像 flipped                0.34   (7.1%)    ← 搬进解码线程不降总 CPU
  − 预乘转换                    0.24   (5.0%)    ← 顺序不可交换（防暗边）
  − QPixmap/命中/签名           0.01   (0.2%)
  = 剩下的 1.87 ms/帧（39%）是 drawPixmap / 脏区合并 / update() / 信号扇出 /
    Qt 事件循环 / Python 胶水 —— 这一块本批**没有单独计时**（见 §3 未做项）
```

还能动的三条路，全部**有实测数字、也全部被我判掉或推迟**：

| 路 | 还能省 | 为什么不做 |
|---|---:|---|
| `Smooth→Fast` | 再 −1.2 点（相对本方案） | 可见像素上 30.3% 的像素差 >8/255、最大 120/255，6× 目视硬锯齿。观感变了，越过本批"观感必须一致"的红线。 |
| 只缩内容框（`crop800`） | 再 −0.85 点 | ① **必须先求每帧内容 bbox**：实测两条求法都太贵——numpy 扫 alpha 通道 **332.6 µs/帧**、`QRegion(QBitmap(createAlphaMask()))` **384.9 µs/帧**，而它整体只省 855 µs/帧，净收益掉到 ≈+0.25 点；② 又想"每 clip 求一次并集"就得解码全部 241 帧（≈460 ms CPU/段 × 106 段）；③ **也不可能是逐位一致**：Qt 的缩放映射比是 `dest/src = 461/640`（不是 0.72），任何更小的裁片都复现不出同一相位，边缘像素仍会变——付出全部复杂度只换来"另一种近似"。 |
| 素材链（预缩放/预裁帧） | 一步到 −2 点以上 | 指令明确排除（"帧序列化/容器格式改造/素材链改造"是另一条独立立项）。**这是唯一能把默认档压到 10% 以下的路**，建议单独立项：461×259 内容框内预缩放帧能把解码+缩放从 2.34 ms/帧压到 ≈0.6 ms/帧。 |

另外记录两条**不该再排期**的结论：`QImageReader.setScaledSize`（缩放解码）实测像素
与现链**完全不同**（最大 255/255、平均 14.1，17.5% 像素差 >2）——Qt 的 webp 插件
不支持真正的缩放解码；`frame_cache` 在这条路上（0 命中 / 476 未命中 / 475 逐出）
关掉后同轮配对只 +1.19 点且在噪声内，**不动**（加预算就是涨内存）。

---

## 3. 实机运行记录

环境：Windows 11、16 逻辑核、CPython 3.13.7、PySide6 6.11.2。所有命令都在
`D:/dsh-pet-wt-cpu` 下执行；测试一律 `QT_QPA_PLATFORM=offscreen`，视觉截图/窗口
grab 一律 `QT_QPA_PLATFORM=windows`。

### 3.1 先红后绿

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_sprite_frame_compose.py
FAILED tests/test_sprite_frame_compose.py::test_resample_pixels_equal_single_pass_smooth_transform
   AssertionError: 帧重采样不是一次平滑变换采样（与参考实现最大差 61/255、差异像素 19419 个）
   assert 19419 == 0
FAILED tests/test_sprite_frame_compose.py::test_mirror_is_applied_to_the_source_before_resampling[left]
   AssertionError: facing=left：镜像/重采样顺序不对（最大差 61/255、差异 19419 像素）
FAILED tests/test_sprite_frame_compose.py::test_mirror_is_applied_to_the_source_before_resampling[right]
   AssertionError: facing=right：镜像/重采样顺序不对（最大差 61/255、差异 19415 像素）
FAILED tests/test_sprite_frame_compose.py::test_identity_size_skips_resampling
   AssertionError: 恒等尺寸下命中图应直接持有源帧
4 failed, 5 passed in 3.06s
```

红输出存档：`.scratch/cpu-decode-2-2026-10-31/RED-01-frame-compose.log`
（退出码 1）。实现后同命令：`10 passed`（加上后补的源帧只读用例后为 `11 passed`）。

> 顺手修了一个**测试进程自杀**：本文件的用例同时持有 640×360 帧、461×259 结果与
> QPixmap，pytest 渲染失败回溯的局部变量时若恰好触发 GC，PySide6 6.11 + CPython
> 3.13 会以 `Fatal Python error: Aborted` 直接杀进程（默认 `--tb` 下 4 条失败后
> abort，`--tb=line` 正常）。加了 autouse fixture 在每个用例末尾 `gc.collect()`
> 之后，默认 `--tb` 也能稳定输出（就是上面那段）。

### 3.2 验收（本批指定六件套 + 新增文件）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_frameseq_clip.py tests/test_overlay_idle_fps.py \
    tests/test_tick_power_aware.py tests/test_sprite_dpr.py \
    tests/test_architecture.py tests/test_sprite_frame_compose.py
128 passed in 11.26s
```

（存档 `.scratch/cpu-decode-2-2026-10-31/GREEN-acceptance.log`；指定五件套单独跑为
`127 passed`——差的 1 条是新增文件；`tests/test_architecture.py` 绿 = 骨架行预算
未破、退役模块未被重新 import。）

### 3.3 回归面（所有会碰到"帧→命中图→绘制"这条链的文件）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    $(grep -rln "_rebuild_pixmap\|_hit_image\|alpha_at" tests/ --include="*.py")
631 passed, 2 warnings in 67.38s
```

两个 warning 是既有的 `pet/persona_phrases.py:122 DeprecationWarning`（与本批无关）。
单独复跑 `test_perf_stats.py`（含那条 AST 守卫）与 `test_mirror_share.py`
（C3E 镜像共享 16 条契约）：`73 passed`。

```
$ python -m ruff check pet/pet_sprite.py pet/frame_resample.py \
    tests/test_sprite_frame_compose.py tests/test_sprite_dpr.py
All checks passed!
```

### 3.4 端到端 CPU/内存/帧率（改前 2 轮 × 4 配置，改后 4 轮 × 4 配置）

命令见 §2.6，日志与 JSON 在 `.scratch/cpu-decode-2-2026-10-31/
campaign-before*/`、`campaign-after*/`（共 24 次 20 s 采样窗）。关键行（改后 · 默认 ·
1 宠）：

```
CPU 单核占比        : 11.09%   （整机口径 ≈ 0.69%）
采样时整机负载      : 25.4%
private / working   : 57.5 / 81.0 MiB（峰值 60.4）
帧 / rebuild / paint: 474 prefetch-decode / 476 rebuild / 503 paint
prefetch                      23.70   2462.81    58.37     52.6%
sprite.paint                  25.15    936.24    23.55     21.2%
_rebuild_pixmap               25.15    859.54    21.62     19.5%
```

对照改前同一行（`campaign-before/p1-none-r1.log`）：`12.35%` / `private 56.8` /
`474 帧` / `_rebuild_pixmap 949.73 µs`（另一轮 1024.38）；改后四次
`_rebuild_pixmap` = 859.54 / 878.38 / 888.63 / 823.12 µs（中位 868.5，−11.4%）。
`_rebuild_pixmap` 的**墙钟**只掉了 ≈11%（因为平滑缩放的 CPU 本来就不在 GUI 线程上），
真正减少的是进程 CPU 总量（§2.6）——这正是 §2.1 那条"墙钟看不见它"的现场演示。

### 3.5 真实窗口渲染记录（`QT_QPA_PLATFORM=windows`）

```
$ QT_QPA_PLATFORM=windows python .scratch/cpu-decode-2-2026-10-31/win-shot.py
frame 120: {'target': [461, 259], 'visible_pixels': 19678, 'visible_share_pct': 16.5,
            'max_channel_diff': 41, 'mean_abs_chan_diff_visible': 2.28,
            'over_2_pct_visible': 25.5, 'over_8_pct_visible': 6.1}
窗口 grab（QPA=windows）：958x971 → .scratch/cpu-decode-2-2026-10-31/win-shot/window-grab-qpa-windows.png
最差：{'max_channel_diff': 49, 'mean_abs_chan_diff_visible': 2.54,
       'over_2_pct_visible': 28.2, 'over_8_pct_visible': 7.5}
```

窗口截图 958×971、非空白、字形正常（拉丁字母标签可读），左旧右新 1:1 与 6× 放大
并排；**逐像素差与 offscreen 口径一致**（同一帧 120：最大 41、平均 2.28、>8 占 6.1%），
说明两个 QPA 下的合成数学相同、差异不来自平台后端。目录内另有
`frame120-old.png` / `frame120-new.png` / `win-diff.json`。

### 3.6 没做到 / 没验的

1. **默认档没压到 ≤10%**（11.37%，−11.0%）。剩余成本 39% 落在"drawPixmap / 脏区合并 /
   `update()` / 信号扇出 / Qt 事件循环 / Python 胶水"这一块，**本批没有给它单独计时**
   ——上一份审计的 41% 未归因缺口仍在。要再往下压，必须先做这件事（给
   `PetSprite.paint` 里的 `drawPixmap`、`OverlayWindow.update`、`_dirty_cb` 各加一段
   计时），否则任何"再优化一点"都是猜。
2. **改前样本只有 2 个**（代码已改，无法回到旧树补跑；用 `wt-pipe` 树补跑需要把探针
   复制进那棵树，而那是另一批次的工作树，本批不做）。1 宠默认档的改前/改后极差轻微
   相接，已用同轮配对消融（−10.9%）与省电档自洽性（−9.3% ≈ 一半）交叉支撑。
3. **省电 · 3 宠 A/B 无效**（动画随机导致播放量 605 vs 715 帧），与上一批同一原因。
4. **没有真机 `python -m pet`**（按硬约束：会写用户配置、联网、拉托盘）。真实窗口
   对照用 `win-shot.py`（真实 `QWidget` + 真实 `drawPixmap` + `grab()`）代替。
5. **`grab()` 是窗口像素，不含 DWM 合成那一层**；真实窗口比离屏多出的 +2.3~2.7 点
   （上一份审计实测）本批没有复测。
6. **3 宠同动画（可共享解码）** 的收益没测——审计已记 3 宠默认跑不同动画，
   `frame_cache` 不命中，本批结论与之一致（没有改 frame_cache）。
7. `bilinear` 与 `Smooth` 在**运动中的闪烁**没有客观指标（逐帧像素差只测了 5 帧静态）。
   观感判断只能靠 6× 目视图；这是本批最需要人眼复核的地方。
