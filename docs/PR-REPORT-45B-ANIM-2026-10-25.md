# PR 报告：动画「双尾」「尺寸跳变」机制调查（issues #373 / #378）

- 日期：2026-10-25　基线 `f999d77a`　工作树 `D:/dsh-pet-wt-45b-anim`（未提交）
- 性质：**只读调查**。产品代码 **0 行改动**；交付物 = 分析文档 + 只读探针脚本。
- 分析正文：`docs/ASSET-ANIM-SIZE-TAIL-2026-10-25.md`（本报告只写三份交付证据）

---

## 1. 修改文件说明（逐文件：改了什么 + 为什么）

```
$ cd D:/dsh-pet-wt-45b-anim
$ git status --short
?? docs/ASSET-ANIM-SIZE-TAIL-2026-10-25.md
?? docs/PR-REPORT-45B-ANIM-2026-10-25.md
$ git diff --numstat
（空 —— 无任何 tracked 文件改动；`.scratch/anim-probe/` 被 `.gitignore:71`
  忽略，故连 `??` 都不出现）
```

| 文件 | 新增/删除行 | 改了什么 | 为什么 |
|---|---:|---|---|
| `docs/ASSET-ANIM-SIZE-TAIL-2026-10-25.md` | +388 / -0（新文件） | 现象 → 机制假设 → 证据（file:line + 探针真实数字）→ 方案与代价 → 下一步实测命令；含素材侧可机检验收标准 | 本次任务的指定产出 |
| `docs/PR-REPORT-45B-ANIM-2026-10-25.md` | +234 / -0（新文件；行数自指，以 `wc -l` 为准） | 本报告：三份交付证据 | `AGENTS.md`「Delivery evidence discipline」硬要求 |
| `.scratch/anim-probe/probe.py` | +550 / -0（**未跟踪**：`.gitignore:71` 忽略 `.scratch/`） | 只读素材探针：`clips` / `bbox` / `edges` / `coresize` / `sides` / `lobes` / `islands` / `grid` 八个子命令，直读角色包 zip 内的 webp 帧，不解压、不写素材 | 证据生成器；报告里每条数字都由它产出，可复跑 |
| `.scratch/anim-probe/probe_runtime.py` | +62 / -0（**未跟踪**同上） | 用**产品代码本体**（`pet.pet_sprite.PetSprite` + `pet.catalog`）量 `rect` / `_scaled_size` / `body_rect` 随 scale 的变化 | 把"整画布等比缩放、body_box 不参与缩放"从"读代码推测"变成"跑出来的一行行数" |
| `.scratch/anim-probe/{idle_cycle,idle_left,idle_hem,fin_idle,run_pose,sheet1}.png`、`.scratch/anim-probe/img/*.png` | 二进制，未跟踪 | 素材帧对照图 / issue 截图 4× 放大 | 视觉证据（"两个尾叶"、"尾鳍扫到另一侧"、"俯卧爬行姿态"） |

**未改动的**：`pet/` 下任何 `.py`、`tests/`、`tools/`、`docs/INDEX.md`、素材（webm /
webp / zip）、`unblend-white-v6` 相关常量（`pet/frameseq_provision.py` 未触碰）。
主线要求"不许改 `docs/INDEX.md`"，已遵守（登记由主线统一做）。

> 探针放在 `.scratch/`（被 `.gitignore:71` 忽略）是任务指定位置。因此它**不会**
> 进提交；若主线希望它长期可复跑，应另行决定是否迁到 `tools/`（那需要走 ruff /
> 构建门禁流程，本次不做）。

---

## 2. 性能分析（受影响路径：无 —— 因为产品代码 0 改动）

| 项 | 数字 |
|---|---|
| 新增系统调用 | **0**（`pet/` 未改动，运行路径逐条不变） |
| 新增线程 / 网络 / 磁盘读 | **0 / 0 / 0** |
| 稳态 CPU / 内存开销 | **0**（无新增代码进入产品路径） |
| 默认行为变化 | **无**（`git diff --numstat` 为空是机器证据） |

调查工具自身的开销（一次性、离线、只在开发机上跑，不进产品）：

| 命令 | 样本量 | 实测墙钟 |
|---|---:|---:|
| `probe.py bbox <7 zip> --step 8` | 106 clip × 31 帧 = 3300 帧（含 webp 解码 + alpha bbox） | **8.9 s** |
| `probe.py sides <core.zip> --step 1` | 11 clip × 241 帧 = 2651 帧 | **6.6 s** |
| `probe.py lobes <core.zip> --step 2 --erode 3` | 11 clip × 121 帧 = 1331 帧（含 3 次腐蚀 + 并查集连通块） | **7.3 s** |
| `probe.py edges` / `coresize`（core 分件） | 11 clip，step 4~8 | **2.6 s / 2.7 s** |

单帧成本拆解（本机，640×360 WEBP，预热后 100~120 次均值，**两次独立运行**取两侧）：

| 步骤 | 实测 |
|---|---:|
| `QImage.fromData(..., 'WEBP')` 解码 | **1.355 / 1.895 ms/帧** |
| 解码 + alpha 通道复制出 numpy 数组 | **2.061 ms/帧** |
| alpha≥16 的 bbox（numpy） | **0.039 / 0.052 ms/帧** |
| `img.scaled` 640×360 → 461×259 Smooth | **0.296 / 0.363 ms/次** |
| `img.copy()` 全幅 640×360（运行时每帧也做一次） | **0.064 ms/次** |

（同机重复测量本身就有 ±30% 抖动——探针脚本单帧成本只用于"数量级判断"，
不当成精确基准。）

顺带这组数否决了一条候选方案（"运行时逐帧按 body_box 对齐"）：它要每帧多一次
bbox（≈0.04~0.05 ms）+ **再**一次 `scaled()`（≈0.30~0.36 ms）≈ **0.34~0.42 ms/帧**，
24 fps × 3 宠 ⇒ **≈24~30 ms/s（≈2.4~3.0% 单核）**，且语义上会把俯卧姿态硬拉成等高。
详见分析文档 §6.2(A)。

---

## 3. 实机运行记录（真实命令 + 真实输出）

### 3.1 静态检查

```
$ python -m ruff check pet tests tools
All checks passed!
```

### 3.2 受影响几何路径的聚焦测试（headless）

产品代码未改动，此处目的是证明引用的几何路径（`rect`/`_scaled_size`/`body_box`/
`_frame_draw_rect`）在基线上是绿的，报告里的 file:line 与行为断言与当前代码一致。

```
$ QT_QPA_PLATFORM=offscreen python -m pytest \
    tests/test_pet_sprite_hardening.py tests/test_sprite_dpr.py \
    tests/test_catalog_pack_order.py -q -p no:cacheprovider
...................................................                      [100%]
51 passed in 4.24s
```

未跑全量 pytest（任务红线：不许裸跑 `python -m pytest`）。

### 3.3 探针实跑输出（报告结论的原始数据，节选）

```
$ QT_QPA_PLATFORM=offscreen python .scratch/anim-probe/probe_runtime.py
CANVAS = 640x360   PAD = 30.0   DEFAULT_SCALE = 0.72
manifest body_box（逻辑 640x360 坐标）= (212, 60, 428, 330)
manifest head_box = (185, 60, 436, 195)
 scale         rect (x,y,w,h)   scaled_size    body_rect (w x h) body/rect 高
  0.50   (100, 100, 320, 180)    (320, 180)           (108, 135)      75.00%
  0.72   (100, 100, 461, 259)    (461, 259)           (156, 194)      74.90%
  1.00   (100, 100, 640, 360)    (640, 360)           (216, 270)      75.00%
  1.50   (100, 100, 960, 540)    (960, 540)           (324, 405)      75.00%
```

```
$ python .scratch/anim-probe/probe.py edges <core.zip> --step 4     # 落点/收尾姿态
点击回应-傲娇生气  640x360  215, 65,424,329 (209x264)  215, 65,424,329 (209x264)  med h=265 y0=65
待机呼吸休闲     640x360  214, 64,425,329 (211x265)  214, 66,426,329 (212x263)  med h=266 y0=63
左转奔跑        640x360  211, 65,427,330 (216x265)  212, 63,426,330 (214x267)  med h=263 y0=65
（11 个热点 clip：首/末帧高 263~267 px，y0 63~66 px）
```

```
$ python .scratch/anim-probe/probe.py coresize <core.zip> --step 4  # 主体尺寸
待机呼吸休闲  coreH_med=194 (min 184 max 207, span 11.9%)
螃蟹走路     coreH_med=176 (min 163 max 209, span 26.1%)
左转奔跑     coreH_med=191 (min  84 max 216, span 69.1%)
跨 11 个 clip：coreH median 的中位 193 px，最少 176，最多 205，极差 15.0%
```

```
$ python .scratch/anim-probe/probe.py lobes <core.zip> --step 2 --erode 3 --min-area 40
左转奔跑         sampled=121 [1块:51 2块:69 3块:1]    同帧≥2块: 70 (58%)
东张西望         sampled=121 [1块:81 2块:34 3块:6]    同帧≥2块: 40 (33%)
点击回应-元气挥手    sampled=121 [1块:83 2块:36 3块:2]    同帧≥2块: 38 (31%)
点击回应-害羞惊讶    sampled=121 [1块:87 2块:34]       同帧≥2块: 34 (28%)
待机呼吸休闲       sampled=121 [1块:109 2块:12]       同帧≥2块: 12 (10%)
被鼠标拖拽悬空反馈   sampled=121 [1块:121]            同帧≥2块:  0 ( 0%)
左转奔跑 f_0037  块1 a=188 y=[211,232) x=[387,399) ｜ 块2 a=93 y=[241,258) x=[387,394)
```

```
$ python .scratch/anim-probe/probe.py bbox <7 zip> --step 8 --json bbox_all.json
real 0m8.9s；106 clip；源画布集合 = {'640x360'}
bbox 中位高：min 185 max 329 median 264 → 占画布高 51.4% .. 91.4%
```

```
$ ffprobe ... assets/characters/shenshen/videos/**/*.webm   (106 个)
canvas 640x360 -> 106 clips      非 640x360：0 个
```

```
$ sha256sum shenshen-2.0.0-base-640x360.core.zip
64d81c15c2ea85e1ae214490502504db084a650723056afa1d010399383e1c8c
（与 shenshen-2.0.0.registry.json 声明的 core 分件 sha256 一致 ⇒ 官方原件、未被改动）
```

### 3.4 红 → 绿

**本次没有"先红后绿"**，因为**产品代码 0 改动**：没有新测试，也没有行为修复。
诚实记录如下：

- 有红的：调查过程中的**探针自身**失败过两次，均已修好并留证——
  1. `alpha_of()` 用 `np.frombuffer(img.constBits())` 返回视图，QImage 析构后
     像素缓冲失效 ⇒ **SIGSEGV（exit 139）**；改为返回 `.copy()` 后通过
     （修法与原因已写进函数 docstring，防止后人再踩）。
  2. `cmd_grid` 用 `QPainter` 在无 `QGuiApplication` 下 `drawText` ⇒ 进程硬崩
     （exit 127，无 traceback）；改为 numpy 手工合成 + `QImage(bytes,...)` 保存。
- 无红的：产品代码、测试、素材都没动，因此不存在"修复前失败、修复后通过"的
  产品级红绿对照。这条**不能**包装成红绿证据。

**已知红灯（提前声明，非本次可修）**：`tests/test_pr_report_discipline.py` 要求
生效日后的每份 `docs/PR-REPORT-*.md` 都在 `docs/INDEX.md` 登记，而本次任务
明令禁止改 `docs/INDEX.md`。实测结果：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_pr_report_discipline.py     -q -p no:cacheprovider
FAILED tests/test_pr_report_discipline.py::test_report_is_registered_in_index
       [PR-REPORT-45B-ANIM-2026-10-25.md]
1 failed, 302 passed in 3.98s
```

唯一失败项就是"未在 INDEX 登记"；三个必备章节（修改文件说明 / 性能分析 /
实机运行记录）**已按标题级要求补齐并通过**（同一轮 302 passed 覆盖了它们）。
主线登记后这一条会自动转绿，不需要改本报告内容。

---

## 4. 结论摘要（详见 `docs/ASSET-ANIM-SIZE-TAIL-2026-10-25.md`）

1. **缩放口径**：整画布 `IgnoreAspectRatio` 缩放到 `CANVAS×scale` 的固定矩形
   （`pet/pet_sprite.py:281-288`、`:1194-1195`；`pet/window.py:2027-2031`），
   `body_box` **只做定位**（`pet/catalog.py:592-605`、`pet/pet_sprite.py:338-347`）。
   换 clip 改不动任何缩放参数。
2. **画布一致**：106/106 素材帧 = 640×360（包内 frameseq 与随包 webm 均如此）
   ⇒ "画布不一致导致尺寸跳变"这条假设被否掉。
3. **尺寸跳变是素材内容**：热点 11 clip 的主体高度中位 176~205 px（极差 **15.0%**）；
   `左转奔跑` f121 是俯卧爬行姿态，bbox 314×182，待机 f1 是 211×265
   ⇒ **高 182→265（+45.6%）、顶边 155→64（-91 px）**。而 clip 首/末帧姿态高度
   263~267 px（极差 1.5%）⇒ **在 clip 边界切换不跳，跳的是"从中间姿态切走/切进"**。
4. **双尾是单帧素材事实**：鲸尾是一枚带两叶的尾鳍，同侧双叶可见率
   `左转奔跑` **58%**、`东张西望` 33%、`待机` 10%；这些是**单帧解码结果**，
   而运行时每帧只画一张 pixmap、无混合代码 ⇒ 不是过渡帧叠画。
   "一边没消失另一边出现" = 尾鳍在待机里**从右侧扫到左侧**（`idle_hem.png`）。
5. **修复归属**：#373 只能素材侧修（运行时裁/遮 = 违反"不许裁剪用户素材"红线）；
   #378 建议素材侧统一落点姿态 + 状态机只在落点段切走（运行时可做，需单独立项）。

## 5. 没验证的部分（不要当成已验证）

- **没有带屏实机跑应用**：所有素材数字来自离线解码；"屏幕上看到的就是这两个尾叶"
  由素材帧 + 用户截图形态一致性推断，**没有真实渲染截图对照**。
- **没有运行时打点**：切进待机时到底显示第几帧、热点路径上的帧号序列，未采集。
- **尾鳍跨侧判据未做成机检**：试过颜色分离（尾鳍 mean RGB (59,83,134) vs 头发
  (74,91,137)，重叠失败），未做出可用判据；分析文档 §8 已列出这条待办。
- **只量了 `shenshen` 一套素材**：#378 报主用的是哪套包未知；若为自制包，画布/
  body_box/内部尺度都可能完全不同。
- **`原地重力下蹲压缩`(hMed 185 = body_box 高的 68.5%) 这类下蹲姿态是否算缺陷**，
  需要美术定口径，报告只给数字与判据，不下结论。

## 6. 风险点

1. **本文档可能被误读成"#373 已定位到美术 bug"**：实际是"双叶是素材里客观存在的
   形态"，是否算 bug 由美术判；运行时侧无 bug 可修（这条是最容易被误引的结论）。
2. **`coreH` 判据在极端姿态下不稳**：`左转奔跑` 的 `wMax=312` 会把"行宽 ≥60% 最宽行"
   的核心判到很少行，span 69.1% 里有测量伪影成分；用它跨 clip 比"中位数"是稳的，
   比"单帧 min/max"不稳。报告里只用中位数下结论。
3. **`docs/INDEX.md` 未登记**（主线要求不动）⇒ `tests/test_pr_report_discipline.py::
   test_report_is_registered_in_index` **现在就是红的**（实测 1 failed / 302 passed，
   见 §3.4）。提交前必须由主线登记，否则 CI 必红。
4. **探针在 `.scratch/`（gitignored）**：不进提交，将来复跑需要按报告 §7 的
   命令 + `probe.py` 内容重建；若主线希望长期保留，需要单独决定是否迁到 `tools/`。
5. **素材侧 sha 只锁了 core 分件**：另外 6 个分件未逐一 sha 校验（只读了 `part.json`
   的 clip 清单与帧），若其中一个分件被替换过，报告里对应 clip 的数字可能不复现。
