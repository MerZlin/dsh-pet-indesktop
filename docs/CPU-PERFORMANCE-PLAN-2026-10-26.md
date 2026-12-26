# CPU 性能治理专项（2026-10-26）

> 状态：已建立实测基线，进入插桩与小步优化；不与插件化混为一个项目。
> 基线工作树：`D:/dsh-pet-wt-main`，部署进程 `D:/dsh-pet/dsh-pet-standalone-webm-chat.exe`。
> 硬约束：**不恢复单进程降帧补偿；不以增加 retained memory 换 CPU；不接受只改报告数字。**
> 2026-10-31 追加：§4 是归因实测补充（单宠稳态 15.35% 单核、帧管线占 68%、4.69 点地板、
> 方法学坑、可改范围 ≤1.3 点故本版不动的结论、三条交别人的方案、省电模式默认开的产品决策、
> 以及部署版 5 倍差的升级复测待办）。

关联：[插件化与功能拆分专项](PLUGIN-MODULARIZATION-PLAN-2026-10-26.md)、[4.5 总账](ASSISTANT-45-COMPLETION-PLAN-2026-10-26.md)。原始调查证据在 `.scratch/assistant-45-completion/CPU-PLUGIN-REVIEW-2026-10-26.md` 与同目录 `cpu-profile-*.raw`。

## 1. 当前事实

- 12 秒进程差分：**58.72% 单核**（全机 3.67%）；private 678.7MiB，working set 151.4MiB。
- 20 秒 py-spy：主线程约 69.9%，帧序列预取约 28.5%。可识别路径为 `QImage(path)` 解码、overlay 绘制与帧重建；网络/GPU/Agent 监控有真实系统调用但不是当前大头。
- 原生 Qt 事件循环占比较高，不能只凭 Python 栈就断言“解码是唯一问题”。绘制、脏区、合成和重复解码必须分别计量。
- 没有恢复降帧补偿的授权；也不把“换多进程/插件化”当性能答案，那会增加 IPC、进程与内存。

## 2. 分阶段执行

### C0 可观测基线

- [x] 增加可开关的低分配计数：相同 path+frame 解码次数、每 clip 解码次数、绘制调用、脏区面积、帧重建/深拷贝/缩放/镜像次数、监控采样耗时。**已完成**：`pet/perf_stats.py`，默认关；主线验证关闭时 2000 轮全入口调用净分配 ≈0.03 字节/次。注意 `decode_repeat` 表有 512 key 上限，溢出后重复率统计不完整（实测 `decode_key_overflows=587`），C2 判门槛要用完整口径。
- [x] 同机同场景记录至少 30 秒：CPU 单核、线程分项、tick p50/p95/p99、到期帧未就绪、private/working set。**已实测，并纠正了口径**：`c0-measure.py` 自带 3 秒动画轮换，轮换场景 CPU 32.7%、稳态（去掉轮换，真实用户）**15.6%**；稳态 tick p95 0.30ms、到期帧未就绪 0、private 51.4MiB/ws 73.5MiB。**以后 CPU 结论一律用稳态口径**，证据 `.scratch/assistant-45-completion/C0C1-MAIN-ACCEPTANCE.md`。
- [x] 观测本身不得引入每帧新分配或常驻缓存；关闭时保持现有零开销口径。已由
  `tests/test_perf_stats.py::test_disabled_calls_allocate_nothing` 与主线复核守住。

### C1 不可变帧所有权

- [x] 明确 FrameSeqClip 交付后 QImage 只替换、不原地修改的所有权契约；WebM 可写/复用缓冲不得混入。**C3D 已启用**：C2 只读契约 + 解码侧只替换 + sprite 只读命中图，默认 `HIT_IMAGE_TAKE_OWNERSHIP=True`；AST 扫描 `test_decode_side_never_writes_images_in_place` 继续守。
- [x] 对不可变帧评估去掉 `_hit_image = img.copy()` 的每帧深拷贝；写跨线程别名、位一致性和生命周期测试。**C1 当时结论：CPU 测不出、内存 −3MiB**；C3D 在真实事件循环复核：copy 2133 → 0，private/WS 各 −3.87MiB，CPU 仍不宣称。
- [x] 做 30 秒 A/B；若 retained memory 上升或画面/命中测试变化，立即放弃该方案。**已做**：retained memory 下降、alpha 网格 2336 点一致；C3D 默认启用。

### C2 重复帧去重（先做重复率门）

- [x] 只在 C0 证明同角色/同动画重复解码足够多时实施；低重复率不增加新架构。**已实施并验收**：`pet/frame_cache.py` 按 `(素材,帧号)` 的有界复用层，3MiB/8 条上限；decode **723→366~521（−28%…−49%）**、命中率 28–39%；CPU 改进落在跨跑极差内，**不声称降 CPU**；内存守住红线（private −0.13MiB / ws +0.1MiB）；缺帧恒 0。证据 `.scratch/assistant-45-completion/C2-MAIN-ACCEPTANCE.md`。**C4 复核**：真实相位漂移下命中率仅 6–20%，加大容量反而涨内存、降命中，维持 3MiB/8 条。
- [x] 使用弱引用/所有权共享，缓存总量不得超过当前各 clip 已持有帧的总和；角色切换、隐藏和退出不得留下无界引用。**已做**（3MiB 上限 ≈3 帧，落在现有帧总量内；4 帧档实测 private +2.3MiB 超红线已弃用）。**遗留**：`clear()` 尚未接角色切换。
- [x] 验收重复解码减少量、到期帧未就绪不增加：已验收；CPU 与内存“双降”不成立（CPU 无结论、内存持平），按诚实口径只记解码减少。

### C3 绘制、帧重建与空转（C3A–C3F 已完成）

- [x] **C3A 同一帧重复上报**：`_notify_dirty` 返回“是否交付”，`_on_frame_changed`
  交付成功才清 `_frame_dirty`；同步 harness `paint_calls/rebuild` 1.79 → 1.00。
  证据 `C3A-DS-REPORT.md`、`c3a-probe.log`、`main-c3a-on-*.json`。
- [x] **C3B 移动拍重复上报**：`advance` 内部 `set_pos` 位移直报抑制、返回值汇总，
  外部 `set_pos`/位置 fanout/亚像素弹簧/异常复位不变；移动 update −69.3%，
  `paint_calls` 不变（Qt 同轮次合批），不宣称 CPU。证据 `C3B-DS-REPORT.md`。
- [x] **C3C 空转动画档**：T1 在 AC/电池统一 42ms + Coarse，tick −59%，帧投递不变；
  探头不再用 `probe_active` 当运动判据，改为过渡期逐拍 `note_tick_activity()`
  请求 T0，PEEKING/隐藏正常降档（Astra P1）。证据 `C3C-DS-REPORT.md`、
  `C3C-FIX-DS-REPORT.md`、`c4-final-*.json`。
- [x] **C3D 命中图零拷贝**：默认 `HIT_IMAGE_TAKE_OWNERSHIP=True`；copy 2133 → 0，
  private/WS 各 −3.87MiB，alpha 网格 2336 点一致；CPU 不宣称。
- [x] **C3E 同帧镜像共享**：单条镜像缓存，镜像 −13.7%（帧相位漂移导致达不到 3→1）；
  CPU/内存不宣称，像素一致。
- [x] **C3F 穿透轮询分档**：光标靠近可见宠物才 10ms，overlay 远离 25ms
  （legacy 小窗仍 50ms），边距 128px；Astra P2 修正后轮询
  **2994.7 → 959.3 次/30s（−68.0%）**，CPU 单核 **37.00% → 33.13%**
  （降 3.87pp，大于跨跑极差 3.02pp），靠近仍 10ms/100Hz。
- [x] 保持透明合成、混合 DPI、跨屏投影与 alpha 命中：所有位一致用例通过；
  未用整屏 repaint 或降帧率。
- [ ] net/sys monitor 采样节流单独测量（本轮未做，不与帧管线混算）。

### C4 验收与交付

- [x] 同机同场景 30 秒 A/B；高负载时序族 10 文件 × 3 遍，每遍 153 passed。
- [x] 新口径以 `c4-real-loop.py`（真实 `app.exec()`、连续续圈、scale 0.72）为准：
  3 宠均值 33.13% 单核、private 52.5–53.7MiB、缺帧 0；8 宠网格 25ms 档
  **51.93% 单核**、private 峰值 61.9MiB、WS 84.1MiB、tick p95 0.395ms、
  缺帧 0、线程数 1。
- [x] 无新增常驻 ffmpeg 进程群（帧序列 harness 无 ffmpeg）。
- [x] webm-chat onedir 构建（`-SkipSlim`，默认瘦身门因 PySide6 QtPdf 闭包失败）
  exit 0；主窗/设置窗 smoke、OCR/TTS/PresentMon/帧序列门通过，portable zip 已生成。
- [ ] 真实 DWM/真实显示器、真实鼠标手感、跨屏与 HiDPI、覆盖 `D:/dsh-pet` 的
  部署复测未做。
- [x] 全量回归 `c4-full-suite-v3.log` = **13423 passed, 18 skipped, exit 0**；
  此前 v2 的 chat 主题用例原生 access violation 未复现（该文件单独 20 passed）。
- [x] 验收汇总与负结果：`.scratch/assistant-45-completion/C4-MAIN-ACCEPTANCE.md`。
  负结果明确不采用：绘制期翻转（非逐位一致、0.5 档更慢）、QImageReader 解码期缩放
  （1.02× 无收益）、加大帧复用层（内存涨、命中率降）。

## 3. 不做

- 不靠 170→60Hz 或降低动画帧率做“优化”。
- 不把完整 raw 预解码、无界 LRU、更多常驻线程/进程当默认答案。
- 不为插件化而拆 worker；只有故障隔离或明确执行边界收益时才允许 worker，并单独算 IPC/内存成本。

## 4. 归因实测补充（2026-10-31）

> **本节是追加，不改 C0–C4 的任何结论。** 逐项读数、命令与原始输出在
> `.scratch/45-release/fragments/cpu-attribution.md`（配 `.scratch/cpu-attrib-45/run-*.json`、
> `pyspyC*.raw`、`dep-*.raw`）；本节 4.4 第 3 条的证伪记录在同目录 `frameseq-affinity.md`。
> 本批**零产品代码改动**，理由是 4.3。

### 4.1 稳态口径与结果（1 宠）

口径：进程内等价装配（**不是** `python -m pet`），真实 `MovieLibrary` + `ScreenHost` +
`OverlayWindow`（`QT_QPA_PLATFORM=windows`，真窗口真 DWM 合成）+ `TickDriver` + `PetSprite` +
`FrameSeqClip` + 真实 `WindowsPerPixelInputController` + 真实 `FullscreenCursorWatcher` + 边缘探头世界；
角色 `assets/characters/shenshen` 帧序列（241 帧 / 24 fps / 640×360，单帧解码后 921 600 B），
scale 0.72（生产默认），每次 30–40 s，已扣除探针自身开销。

| 运行 | 窗口 | 整机负载（采样前） | 进程 CPU（原始 / 扣探针） |
|---|---:|---:|---:|
| C1 | 40 s | 29.4% | 19.37% / **15.47%** |
| C2 | 40 s | 68.4% | 19.10% / **15.23%** |
| C3 | 30 s | 27.0% | 19.41% / **15.82%** |
| C6（打点顺序修正后） | 40 s | 30.8% | 17.85% / **14.45%** |

⇒ **单宠稳态 15.35% 单核（中位，四次 14.45–15.82）**，与 §2 C0 的稳态 15.6% 同量级，
即这次归因和已入库的 C0 口径一致。

分项（两层：先线程级互斥，再 GUI 主线程内部；基准取扣探针后的 14.45 点 = 144.5 ms/s）：

| 层 | 项 | 占进程 |
|---|---|---:|
| 线程级 | GUI 主线程（MainThread） | **54.9%** |
| | 帧序列预取/解码线程（2–3 条） | **32.7%** |
| | 其余 6–8 条原生线程（Qt 内部/合成；帧一停就归零） | **11.3%** |
| GUI 主线程内 | `OverlayWindow.event()` 全部事件（含 paintEvent、含后备存储冲刷） | 30.8% |
| | └ `paintEvent`（含 `sprite.paint`） | 12.4% |
| | └└ `_rebuild_pixmap`（镜像→预乘→重采样） | 11.6% |
| | 帧投递/信号层（`_advance`/`_on_loaded`/`_on_frame_changed`/`_notify_dirty`/`update`） | 2.2% |
| | 仿真 tick（advance/碰撞/行为/物理/fanout） | 1.1% |
| | 未落名（Qt 事件循环本体 + Python 胶水 + 计时粒度损耗） | 21.9% |

消融（同一装配，只停 clip 播放节拍 = C4）：进程从 15.35 点掉到 **4.69 点**，
即 **帧管线 ≈ 9.8–10.8 点（68–70%）**；剩下的 **4.69 点（30%）是「定时器醒来 + Qt 事件派发」的地板**，
全部落在 GUI 线程（帧停后解码线程 30 s 只烧 0.062 s）。

> 与 `PR-REPORT-CPU-IDLE-FPS-2026-10-30.md` 的中位 12.27% **不是同一口径**（那份的装配与素材不同），
> 两份数字不许互相换算：本节 15.35 是归因与消融的基准，10-30 那份只用来量「省电模式」自己的增量。
> 同理 §1 那条 **58.72% 是 12 秒内自带动画轮换的差分**，已被 §2 C0 的稳态口径取代
> （轮换场景 32.7% → 去掉轮换 15.6%）；**以后 CPU 结论一律用稳态口径**，58.72 只作历史记录。

### 4.2 三个会凭空造数字的方法学坑（都踩过）

1. **`psutil.Process().threads()` 在高负载 Windows 上很贵**：本机实测**每次快照 78 ms**，
   1 Hz 采样直接给进程 CPU 抬高 **7.8 点**（这个偏移足以让人以为「优化有效」或「劣化」）。
   最终口径按 2 s 采样，并把探针采样线程自己的 CPU 从结果里扣掉
   （`cpu_single_core_pct_corrected`）。⇒ 用 psutil 逐线程量桌宠前，先证明采样频率本身
   不产生 ≥1 点偏移。对**外部**进程采样时这笔开销落在观察者进程，不会给被观测进程加 CPU
   （4.6 的复测采样器因此可以直接对部署进程用）。
2. **段级打点必须在装配之前装**：产品里大量槽是「构造时 `connect` 的绑定方法」
   （穿透轮询、全屏/光标探测器、帧定时器）。装配之后再 `setattr` 类方法**改不到已绑定的槽** ——
   第一版正是这样把每像素穿透轮询测成 **0 次/s**（真值 **31.3 次/s**）。
   所以 C1–C5 的轮询行全为 0，**真实次数只认 C6**。
3. **`time.thread_time()` 在 Windows 上约 1 ms 粒度**：短调用被大幅低估，损耗跑到「未落名余项」里。
   ⇒ **占比以线程级 psutil 与消融为准**（线程合计 7.078 s vs 进程 7.141 s，误差 0.9%），
   段级 µs/次 只看相对大小；墙钟更不能当 CPU（本机常驻外部负载把单帧墙钟放大 2–6 倍）。

### 4.3 可改范围内所有热项合计 ≤1.3 点、全在噪声内 ⇒ 本版不做零风险改动

判定标准（用户硬要求）：能在**本批可改且不在禁改清单**的文件里安全压低 ＋ 不涨内存 ＋
不改变视觉/时序，且改完能报出大于噪声的数字。

| 可改范围热项 | 预估收益 | 备注 |
|---|---:|---|
| 帧投递/信号层 | 0.3–0.55 点 | 每帧仍有一次字符串式 `QMetaObject.invokeMethod`；C3A/C3B 已把重复上报 1.79 → ~1.0/帧 |
| 仿真 tick | 0.11 点 | 36.7 次/s × 43 µs |
| 轮询空转 | 0.05 点 | C3F 已做到 25/10 ms 两档；单次 17–25 µs |
| 帧复用层 `pet/frame_cache.py` | 0.05 点 | 本机 1 宠命中率实测 0%（miss 440 / hit 0），闸门已早退 |
| `sprite-prewarm` 线程池 | 0 | `warm_predicted` 实测调用 0 次，线程全程空转（py-spy 3624 样本全在 `queue.get()`） |
| **合计** | **≤1.3 点** | 而本机逐次重复极差就有 **±0.4–1.4 点**（14.45/15.23/15.47/15.82） |

⇒ **改了也报不出超过噪声的数字，因此本版不改。** 渲染主链（`pet/overlay_window.py`、
`pet/pet_sprite.py`）与解码链（`pet/frameseq_clip.py`）本来就不在本批可改范围。

两个「能做但拿不出证据」的例子**留档备查、没有去改**：`pet/overlay_peripherals.py` 的
`_poll_cursor` 在 SHOWING 分支每 50 ms 无条件 emit（整条 `_poll_cursor` 按单价×次数估
0.4 ms/s = 0.03 点，emit 部分 <0.01 点）；`pet/sprite_behavior.py` 的 `sprite-prewarm`
单 worker 池空转（没有可压的东西）。

### 4.4 三条需要别人改的方案

| # | 方案 | 预估 | 涨内存吗 | 归属 |
|---|---|---:|---|---|
| 1 | **素材链重制**：241 帧 / 53 KB/帧、解码 921 600 B/帧 ⇒ 缩小源尺寸或提高压缩 | **−1.5 ~ −2 点（估测，未实测）** | 不涨（磁盘与内存都降） | 素材/编码负责人；改素材要按 `PR-REPORT-FRAMESEQ-ALPHA-FLOOR-2026-10-16.md` 的 grade 规则整链重出，不许只改一边 |
| 2 | **overlay 整屏合成面积**：每帧仍走 1 次 UpdateRequest + 1 次 Paint + 后备存储冲刷（实测 56.9 事件/s ÷ 28.4 帧/s = 2 次/帧），`event()` 里 paint 之外的 26.6 ms/s ≈ 1.8 点 | **−1 ~ −2 点（未测）** | 不涨（窗口对象 <1 MiB 量级，未测） | 渲染主链，需主线授权；改法只有按宠分窗/多窗，或换合成路径（`QOpenGLWidget` / 直连 D3D） |
| 3 | ~~`pet/frameseq_clip.py` 的 `label_tid` 疑点~~ → **已证伪，不需要改** | 0 | — | 见下 |

**第 3 条的订正（原先被记成「`_on_loaded` 跑在非 GUI 线程、与 `QueuedConnection` 不符」）**：
那是**探针副作用**，不是产品行为。把被连接的槽换成普通函数（或子类 `@Slot` 覆写）会让
PySide6 6.11.2 退化成「以**发送者**为 context 的 functor 连接」，回调因此搬进
`frameseq-prefetch-N` 线程的事件循环。用 `sys.monitoring` 观测**真实槽**：`_on_loaded`
**49/49 全在 GUI 线程**（`QT_QPA_PLATFORM` offscreen 与 windows 各一遍），交付期间
`QPixmap.fromImage` **48/48 全在 GUI 线程**。⇒ **交付实际发生在 GUI 线程，产品侧连接语义成立，
`frameseq_clip.py` 一行不改**；守卫测试 `tests/test_frameseq_clip_delivery_thread.py`（3 用例）。
口径影响：该项 0.39 ms/s 实际计在**预取线程**的 `thread_time` 上（占比 0.22%，不改任何结论）。

同批观测还带出一条**待派单**的隐患（不在本批可改范围）：在非 GUI 线程构造的 `FrameSeqClip`
会**永久静帧且零日志**（实测 `_on_loaded` 0 次、`frameChanged` 0 次、看门狗 WARNING 0 条）。
今天生产不可达（`MovieLibrary.__init__` 已在主线程预建 high 优先 clip，实测 7/7 段都是
`MainThread`），但 `pet/library.py::_warm_clips` 的 docstring 承诺靠的是这处偶然顺序；
要不要加亲和断言或兜底 `moveToThread`，需主线派单。

### 4.5 产品决策待定：省电模式默认打开？

- **收益**：帧管线 9.8–10.8 点 / 23 帧每秒 ⇒ 每帧 ≈ 0.43–0.47 个单核点；线性外推降到 12 fps
  ⇒ **约 −5 点（−33%）**，而且**内存不涨反降**（少解一半帧）。
- **开关在**：`pet/overlay_idle_fps.py`（overlay 拓扑下 `idle_low_fps_enabled` 的唯一消费点；
  `IDLE_LOW_FPS_DIVISOR = 2` 即 24→12 fps，阈值默认 30 s，与 legacy `pet/window.py` 同键同值）。
  **出厂默认关**。
- **已有同机实测**（`docs/PR-REPORT-CPU-IDLE-FPS-2026-10-30.md`，用它自己的口径）：
  单宠待机 12.27% → **7.66% 单核（−4.61 点 / −37.6%）**，呈现帧率 23.7 → 12.05 帧/s（精确减半），
  private 63.0 → 63.8 MiB（落在该基线自身跨跑极差内）。默认档（关）逐位不变。
- **本版不擅自改默认值**：闲置时画质减半是可见的行为变化，属产品/用户决策；且改默认值还要按
  `docs/SETTINGS-CHANGE-GATES.md` 走设置页口径与迁移说明。实测当前部署用户的
  `%APPDATA%\dsh-pet-standalone-webm-chat\config.json` 里该键就是 `false`，
  默认翻开会直接改变他的观感。
- **待主线拍板三选一**：① 保持出厂关（用户自己开，本版现状）；② 出厂开 + 首次启动提示；
  ③ 出厂开且静默。选 ②③ 需补设置页文案、`BACKLOG` 迁移说明与「关掉后逐位恢复」的回归用例。

### 4.6 待办（明确未闭合）：部署版 0.8 核 vs 当前树 15.35% 的 5 倍差

**现象**：用户部署进程 `D:\dsh-pet\dsh-pet-standalone-webm-chat.exe`（PID 8328，2026-10-26 构建，
4.4 时代，已跑 3.07 h）25 s 窗口 **82.0% 单核**（另一时点 55.7%，区间 55–82%）、**32 线程**、
private 166–176 MiB。对照当前树 1 宠稳态 15.35% ⇒ **约 5 倍差**。

**已知不足以解释它的部分**：版本差（缺 DECODE-2 / CACHE-4 / IDLE-FPS 三刀）同轮配对实测
每宠只值 **+2.4 ~ +4.0 点**（中位 +3.7，`run-S1/S2` 对 `run-C1/C2`）。

**同机可复核的三条对照条件（2026-10-31 磁盘侧）**：

- `%APPDATA%\dsh-pet-standalone-webm-chat\overlay-active-pets.json`（mtime 2026-10-11）记录
  active = slots **0 / 14 / 15**（3 只），但活实例 PID 8328 只有 **1 个**运行标记
  `pet-runtime-v2-8328-slot-0.json`（2026-10-31 06:34，单窗 184×230）⇒ **当时实际渲染几只未核实**，
  复测必须同时记录这两处，不许猜。参考量级：当前树 3 宠实测 **46.38%**。
- `config.json` 的 `feature_activation.enabled` 有 **13 个模块**（music / chat / vision /
  proactive / agent_link / dynamic_island / quick_launch / cross_screen / system_tools /
  weather / todo / divination / assistant），而本节的等价装配里是 **0 个**。灵动岛 / 内存整理 /
  系统监控 / 音乐歌词的周期任务（psutil 全系统进程枚举等）在部署进程的 py-spy 里都拿得到样本
  （当时多在 `wait`）。这部分成本**不在 15.35 里**，是 5 倍差的**第一嫌疑**，且**未计价**。
- `idle_low_fps_enabled = false`、`stream_capture_mode = false`（overlay 拓扑 + 省电关）——
  复测的对照条件之一。

**复测步骤（升级后同配置，一次做完，别分批）**：

- [ ] 1. 构建 4.5.0 包（**不覆盖** `D:/dsh-pet` 用户部署）：
      `powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant webm-chat`
- [ ] 2. 用隔离 `APPDATA` 沿用**同一份**配置（`pet/config.py` 实测按 `%APPDATA%` 定位数据目录）：
      `robocopy "%APPDATA%\dsh-pet-standalone-webm-chat" "D:\cpu-retest-45\appdata\dsh-pet-standalone-webm-chat" /E`
      然后以 `APPDATA=D:\cpu-retest-45\appdata` 启动新包；宠数 / 角色 / scale / feature 开关
      必须与部署版逐个一致（见上三条对照条件）。
- [ ] 3. **同一段墙钟内**对两个进程跑同一支采样器（psutil 逐线程 + 内存，2 s 级，25 s 窗口），
      两支读数之间的整机负载差要记下来：
      ```
      python - <PID> 25 <<'PY'
      import sys, time, psutil
      pid, secs = int(sys.argv[1]), float(sys.argv[2])
      p = psutil.Process(pid)
      def snap():
          try:
              return {t.id: t.user_time + t.system_time for t in p.threads()}
          except psutil.NoSuchProcess:
              return {}
      t0 = time.monotonic(); a = snap(); time.sleep(secs); b = snap()
      wall = time.monotonic() - t0
      keys = set(a) | set(b)
      gained = sum(max(0.0, b.get(k, 0.0) - a.get(k, 0.0)) for k in keys)
      mi = p.memory_info()
      print(f"window {wall:.1f}s  threads {len(b)}  cpu {gained:.3f}s = {gained/wall*100:.1f}% single-core")
      print(f"memory private {getattr(mi, 'private', mi.rss)/1048576:.1f} MiB / rss {mi.rss/1048576:.1f} MiB")
      for gain, tid in sorted(((b.get(k, 0.0) - a.get(k, 0.0), k) for k in keys), reverse=True)[:5]:
          print(f"  tid {tid:>8}  {gain/wall*100:6.2f}%")
      PY
      ```
      （本机已验证可用：对一个满跑 CPU 的 Python 子进程读回 `97.4% single-core`、
      `threads 4`、`private 9.8 MiB`。psutil 7.x 的线程字段是 `user_time`/`system_time`，
      不是 `user`/`system`；2 s 级采样让观察者自己的枚举开销摊薄，且这笔开销落在观察者进程。）
- [ ] 4. py-spy 只读附加（不写被观测进程）：
      `py-spy record -p <PID> -f raw -t --idle --nonblocking -r 100 -d 35 -o .scratch/cpu-retest-45/<tag>.raw`
- [ ] 5. 判定规则**先写死**，别事后解释：
      ① 升级后同配置仍 **≥2×** 等价装配基线（≳31 点）⇒ 差距来自 feature 模块 / 素材 / 宠数，
      按「一次只关一族模块」做消融归因，结果回填本节；② 落到 **≈1.2×**（≈18 点）以内 ⇒
      版本差即是答案，15.35 可以作为对用户口径；③ 两种结果都**不许**拿等价装配的数字冒充
      部署版数字（`AGENTS.md` 实机证据纪律），也不许把「等价装配」写成「实机」。

**本节不宣称已完成升级复测**：以上部署版读数来自 4.4 时代构建，与当前树的 5 倍差**根因未闭合**。
