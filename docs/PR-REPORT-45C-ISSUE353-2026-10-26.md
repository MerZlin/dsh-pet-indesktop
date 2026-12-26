# PR 报告 45C · issue #353：自言自语配图目录支持播放 GIF

> **基线**：`f999d77a`（本地 main，工作树含他人 3000 行在途改动；本次改动不提交）
> **日期**：2026-10-26
> **范围**：2 个文件（实现 1、测试 1）
> **关联**：issue [#353](https://github.com/MerZlin/dsh-pet-indesktop/issues/353)；triage `docs/ISSUE-TRIAGE-2026-10-25.md` 的 B-5 段

## 一、核心特性

自言自语配图目录里的 `.gif` 现在由 `QMovie` 逐帧播放；PNG/JPG 等静态图仍走原有的
`QPixmap` 绘制路径，代码语义与结果逐字不变。

改动落在气泡的显示接缝 `PetSpeechBubble.show_image`——**一个**接缝，两条调用链
（legacy 单窗 `window_alerts.show_random_self_talk`、overlay 拓扑
`sprite_bubble.show_image`）都经它出图，所以两侧同时生效，调用方一行未改。

| # | 能力 | 说明 |
|---|---|---|
| 1 | GIF 逐帧播放 | `.gif` 后缀（大小写不敏感）分流到 `QMovie`，帧经 `setScaledSize` 直接缩到显示尺寸 |
| 2 | 播放器生命周期收口 | 换图 / 换文字 / 气泡收起三处 `stop()` + 断连 + `deleteLater()`；实测 200 次开收后存活 `QMovie` = 0 |
| 3 | 超大 GIF 拒播并给出原因 | 文件 12MiB / 600 帧 / 长边 1024px 三条预算，全部在打开播放器之前判 |
| 4 | 静态图零回归 | 静态分支代码只把尺寸公式提成 `_standard_image_size()`，算术逐位相同 |

**红线 / 不变量**：

- 静态图（含 overlay 拓扑的 `pixmap=` 直供）的绘制源、尺寸、缓存键语义不变；
- 不为动画常驻线程、不加轮询定时器、不加第三方依赖；
- 气泡收起后不得残留帧定时器或悬垂 `QMovie`；
- `pet/chat/*`、`pet/assistant/*`、`pet/app.py`、`pet/library.py` 一行未动（素材库是另一套，只做了只读参考）。

## 二、修改文件说明

`git diff --numstat`（仅本次改动涉及的两个文件）：

```
204	9	pet/speech_bubble.py
```

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/speech_bubble.py` | +204 / −9 | GIF 播放接入显示接缝；预算、生命周期、绘制签名 |
| `tests/test_speech_bubble_gif.py` | 新增 355 行 | 15 个用例覆盖识别/播放/收尾/预算/静态回归 |

### `pet/speech_bubble.py` 逐处说明

| 位置 | 改动 | 为什么 |
|---|---|---|
| `:140` | 新增 `SELF_TALK_GIF_MAX_BYTES/FRAMES/SIDE` 三个常量 | 预算必须是可被测试与调用方引用的公开数字，不能埋在分支里 |
| `:145` | 新增纯函数 `clamp_image_scale()` | 「配图大小」钳位原来写死在 `show_image` 一行里，GIF 分支也要用；抽出来避免两处公式漂移 |
| `:471` | `_image_movie` / `_image_movie_canvas` / `_image_movie_gen` / `_image_reject_reason` 四个实例字段 | 播放器所有权归属于气泡；画布尺寸留给布局；代数为绘制签名服务；拒绝原因要能被上层读到 |
| `:942` | `show_text()` 开头调用 `_stop_image_movie()` 并清空拒绝原因 | 换文字时必须先停动画，否则帧回调会把 `_source_pixmap` 又写成帧位图，文字气泡上叠一张图 |
| `:1219` | `hideEvent()` 里调用 `_stop_image_movie()` | 超时 / dismiss / 父窗隐藏都走这里；隐藏期间不该继续按 GIF 帧率解帧 |
| `:1302` | `show_image()` 顶部按后缀分流 | 唯一的行为分流点。`.gif` → `_show_movie_image()`；其余继续走原静态分支 |
| `:1319` | 静态分支顶部 `_stop_image_movie()` + 清原因 | 静态图覆盖 GIF 时必须停旧动画；顺带清掉上一次的拒绝原因，避免误导 |
| `:1346` | `last_image_reject_reason()` 访问器 | 拒播是用户可见结果，必须能被程序读到（日志之外的第二条证据链） |
| `:1351` | `_is_gif_path()` | 后缀判定，大小写不敏感；非路径输入返回 False（不让异常冒到自言自语链路） |
| `:1357` | `_inspect_gif()` | 预算检查：`stat` 看字节 → `QImageReader` 读文件头拿帧数与画布尺寸（不逐帧解码） |
| `:1382` | `_movie_scaled_size()` | 标准气泡按 `_standard_image_size()` 给帧定尺寸；呼吸泡返回空尺寸（帧保持原尺寸，几何层自己缩） |
| `:1388` | `_show_movie_image()` | 建 `QMovie`、`CacheNone`、缩放、起播、布局、上屏；任一环节失败则收尾并返回 False |
| `:1449` | `_on_movie_frame()` | 每帧把 `currentPixmap()` 搬到 `_source_pixmap` 并 `update()`——复用静态图的同一条父控件绘制路径，不另开分支 |
| `:1461` | `_stop_image_movie()` | 生命周期唯一出口：`stop()` → 断连 → `deleteLater()` |
| `:1481` | `_standard_image_size()` | 从 `_layout_image_content` 提出来的尺寸公式（盒适配 + 96/64 下限钳位），GIF 与静态图共用 |
| `:1491` | `_layout_image_content()` 改用 `_standard_image_size()`，并按 `_image_movie_canvas` 取源尺寸 | 前一半是等价重构；后一半修掉一个隐蔽问题：帧已按显示尺寸缩放，若仍拿帧尺寸反推，配图大小热改后 `reflow` 再也放不回去 |
| `:1650` | `_image_paint_key()` 播放期返回 `("movie", 代数)` | 帧位图逐帧换 `cacheKey`，若让它进几何签名，鱼移动时每帧都要重建一次 `QPainterPath` 布尔运算；几何只取决于恒定帧尺寸，签名就该恒定 |
| `:29` | QtGui 导入加 `QImageReader`、`QMovie` | 预算检查与播放 |

### 未改动（故意不动）

| 位置 | 为什么不动 |
|---|---|
| `pet/speech_bubble_text.py:131 list_self_talk_images()` | 后缀集合 `SELF_TALK_IMAGE_SUFFIXES:25` 本来就含 `.gif`，目录扫描一直认得它——issue 里「大概只认静态图」的判断在扫描侧不成立，坏的是显示侧。扫描侧不做 `canRead` 过滤与静态图口径一致（坏 PNG 与坏 GIF 同样进池、同样在显示时失败） |
| `pet/overlay_shell.py`、`pet/sprite_bubble.py`、`pet/window_alerts.py` | 两条调用链已经都走到 `PetSpeechBubble.show_image`，接缝改一处即覆盖两侧。`overlay_shell.py` 是骨架文件（预算 6784 行），没有理由为这个特性动它 |
| `pet/fun_image_popup.py:133` | 见§七第 1 条：那是彩蛋窗口（「厉害了我的鲸」），不是自言自语配图，同题不同面，本 issue 不覆盖 |

## 三、实现要点

1. **分流在后缀，不在调用方。** 两条调用链都传 `image_path`，唯 overlay 拓扑额外传一张
   worker 线程预热的首帧 `pixmap`（`overlay_shell.py:710`、`:2652`）。GIF 分支**故意忽略**
   `pixmap`：首帧正是要修的病，动画必须回到文件由 `QMovie` 驱动。用例
   `test_gif_ignores_supplied_first_frame_pixmap` 锁这条。

2. **预算全在打开之前判**（`_inspect_gif`，`:1357`）。顺序有意义：`stat` 看字节（1 个系统调用，
   不读内容）→ 超了就地拒；否则 `QImageReader` 读文件头拿 `imageCount()` 与画布尺寸（不逐帧解码）
   → 帧数/边长超了拒。20MiB 样本实测 0.131ms 就被拒（不进解码），1000 帧样本 0.344ms。

3. **`CacheNone` 不是顺手写的。** `QMovie` 默认 `CacheAll`（已解出的帧全留着）。实测同一段
   640×480 / 60 帧 GIF 播 3s：`CacheAll` 常驻 +56.75MiB，`CacheNone` +1.18MiB。差 48 倍，
   这就是「把内存吃穿」的实际形状，不是理论担忧。

4. **帧在解码侧就缩到显示尺寸**（`setScaledSize`）。三个好处：常驻只要当前帧（1024×1024 源
   ≈ 4MiB/帧而不是每帧全尺寸拼接）、绘制 1:1 不再每帧重采样、布局与静态图同口径。
   缩放尺寸由 `_standard_image_size()` 算——与静态图 label 尺寸同一个函数，不可能各改一半。
   呼吸泡例外：那里几何层自己从裁剪路径反算缩放比，帧保持原尺寸才不会失真。

5. **生命周期三处收口**（换内容 `:942`/`:1319`、换图 `:1412`、收起 `:1219`）+ `setParent(self)`
   兜住对象随气泡销毁。顺序是 `stop()` → `disconnect` → `deleteLater()`：先停内部帧定时器，
   否则 `deleteLater` 执行前的空档里还会再解帧；显式断连保证不再往正在收尾的气泡回写绘制源。

6. **绘制复用、不新开分支。** 帧写进 `_source_pixmap`，父控件 `paintEvent` 两处绘制代码
   （标准 `:1745` 附近、呼吸 `:1770` 附近）**一个字未改**就同时支持静态图与动画。

7. **不做速度补偿。** `pet/library.py` 的 `GifClip` 对角色动画设了 120% 播放速度（那是给素材
   动画调观感用的）。气泡配图是用户的成品 GIF，尊重文件自带帧延时，不加补偿。

## 四、性能分析

**方法**：改动前后对照 = 从 `git show HEAD:pet/speech_bubble.py` 载入的 HEAD 类与工作树类
在同一进程内交替跑（`importlib` 以 `pet._head_sb_*` 注册，相对导入照常解析）。
环境：Windows 11 / Python 3.13.7 / PySide6 6.11.2 / `QT_QPA_PLATFORM=offscreen`（除注明 windows QPA 的两项）。
探针脚本为本轮临时脚本（`%TEMP%\i353\measure2.py`、`measure3.py`、`cpu_split.py`、
`bench_static.py`、`stress.py`、`cold.py`、`headed.py`），未入库；下列每组数字都写明样本量与命令形态，
可用同一形态复测（把 `show_image` 放进去计时即可）。

### 单次打开（`show_image` 全程，含读盘 + 首帧解码 + 缩放 + 上屏）

| 主体 | 样本 | n | 中位数 | 最小值 |
|---|---|---:|---:|---:|
| 静态 PNG 200×100（HEAD 类） | 302B | 60 | 0.719ms | 0.499ms |
| 静态 PNG 200×100（本改动） | 302B | 60 | 0.486ms | 0.319ms |
| GIF 64×48 / 4 帧 | 0.3KiB | 60 | 1.787ms | 1.225ms |
| GIF 640×480 / 60 帧 | 175.3KiB | 60 | 3.824ms | 3.348ms |
| GIF 1024×1024 / 3 帧（预算内最坏像素量） | 10.5KiB | 10 | 9.35ms | 8.69ms |
| GIF 1000 帧（**拒播**） | 60.6KiB | 60 | 0.737ms | 0.586ms |
| GIF 20MiB（**拒播**） | 20480KiB | 60 | 0.392ms | 0.282ms |

**静态图看似「快了 0.23ms」，其实是测量顺序偏置，不是改进**：把两个实现的正序/反序各跑一遍
（n=100），符号会翻转——HEAD→NEW 顺序下 HEAD 中位 0.743 / NEW 0.446，NEW→HEAD 顺序下
NEW 0.808 / HEAD 0.398。结论只能是**静态路径的差异小于本测量装置的分辨率（±0.4ms）**，
按「无变化」处理。

### 冷/热首开（真实 `windows` QPA，同一进程连续 4 次）

| 主体 | 首开（冷进程） | 后续（热） |
|---|---:|---:|
| 静态 PNG | 57.0ms | 3.0 / 3.3 / 3.3ms |
| GIF 640×480 / 60 帧 | 53.4ms | 6.1 / 9.0 / 7.1ms |

冷首开由 QApplication + 窗口创建 + 图像插件加载主导，GIF 不比静态图贵（53.4 < 57.0）。
热路径上 GIF 比静态图多 3–6ms，就是「多解一帧 + 建一个 `QMovie` + 缩放一次」的价格，
每出一次图付一次。

### 播放期稳态（3s 窗口，气泡可见，含逐帧重绘）

| 主体 | 观测帧数 | fps | 解码 CPU | 重绘 CPU | 合计 CPU |
|---|---:|---:|---:|---:|---:|
| GIF 640×480（渲染到 186×140） | 47 | 15.7 | 2.60ms/帧 | +5.55ms/帧 | 8.15ms/帧 |
| GIF 1024×1024（渲染到 220×140） | 27 | 9.0 | 7.25ms/帧 | +6.06ms/帧 | 13.31ms/帧 |

fps 不是本改动引入的损耗：裸 `QMovie`（不挂气泡）同一段 GIF 实测 15.7–16.0fps，
挂上气泡 15.0–15.7fps，差 ≈1fps。真实 windows QPA 下 1.6s 收到 26 帧 ≈16.3fps，
与文件自带 50ms/帧 相符。

重绘那 5.5–6.1ms/帧是气泡窗的光栅绘制（4 层软阴影 + 轮廓 + 裁剪 + 贴图），静态图只在每次
`show` 付一次，GIF 按帧付。2–3 小时长播不会叠加（帧定时器由 GIF 帧延时驱动，不是忙轮询）。

### 内存（RSS，Windows `GetProcessMemoryInfo`）

| 场景 | 基线 | 打开后 | 峰值 | 收起后 |
|---|---:|---:|---:|---:|
| GIF 640×480 / 60 帧，播 3s | 44.59 | 45.77 (+1.18) | 45.80 | 44.62（回落到基线 +0.03） |
| GIF 64×48 / 4 帧，播 3s | 44.05 | 44.18 (+0.13) | 44.59 | 44.59 |
| GIF 1024×1024 / 3 帧，播 3s | 50.83 | 54.84 (+4.01) | 55.68 (+4.86) | 51.68（+0.85） |
| 静态 PNG 2s | 44.62 | 44.62 | 44.74 | 44.74 |
| 裸 `QMovie` `CacheAll` 对照（同段 GIF，3s） | 39.11 | — | 95.86 (**+56.75**) | — |
| 裸 `QMovie` `CacheNone` 对照（同段 GIF，3s） | 39.46 | — | 40.64 (**+1.18**) | — |

**泄漏压力测试**：`show_image(gif)` → 播 1 帧 → `hide()`，循环 200 次，每 50 次采样：

```
start RSS=42.21 MiB live QMovie=0
  after  50 cycles: RSS=43.14 MiB (Δ+0.93) live QMovie=0
  after 100 cycles: RSS=43.82 MiB (Δ+1.61) live QMovie=0
  after 150 cycles: RSS=43.84 MiB (Δ+1.62) live QMovie=0
  after 200 cycles: RSS=43.85 MiB (Δ+1.64) live QMovie=0
```

RSS 在第 100 次后平台化（分配器预热），存活 `QMovie` 始终为 0。

### 结论（逐条）

1. **稳态开销有没有变化**：静态图路径无变化（差异 < ±0.4ms 测量分辨率，正反序符号翻转）。
   只有 `.gif` 新增成本，且只在显示期间存在。
2. **新增路径的绝对成本与触发频率**：每次出图 +3.8ms（常规 GIF）/ +9.4ms（1024² 最坏）；
   播放期 8.15–13.31ms CPU/帧、按文件帧延时推进（50ms 帧延时 ≈ 16% 单核）。
   触发频率 = 现有「配图概率 × 自言自语间隔」（配置项，最小间隔以秒计），不是持续负载。
   拒播路径 0.13–0.34ms，不进解码。
3. **新增系统调用 / 线程 / 网络 / 磁盘**：出图一次 +1×`stat`（仅 GIF 分支）+1×`open`
   （`QImageReader` 读文件头，与 `QMovie` 各自的句柄）；播放期每帧 1×`QFile::read`
   读下一帧块（首帧之后是页缓存命中，已计入上面的解码 CPU）。**无新增线程**
   （用例 `test_gif_playback_uses_no_extra_thread` 断言 `threading.active_count()` 不变）、
   **无网络**、**无自有轮询定时器**（`QMovie` 内部单个帧定时器，`stop()`/`hide` 即停）。
4. **内存与缓存有没有增长**：播放期 +0.13 ～ +4.86MiB，与帧数无关（`CacheNone`），
   收起后回落；`CacheAll` 对照 +56.75MiB 是刻意回避的量级。没有新增跨次出图的缓存
   （每次出图重建播放器、每次收起销毁）。

## 五、实机运行记录

### 1. 根因现场复现（HEAD 类，未改动的产品代码）

`git show HEAD:pet/speech_bubble.py` 载入为 `pet._head_sb_probe`，offscreen 下
`show_image("two.gif", ...)` 后观察绘制源：

```
HEAD show_image -> True
HEAD has _image_movie attr: False
HEAD _source_pixmap == QPixmap(gif) first frame cacheKey: True
HEAD 400ms 后绘制源是否变化: False (False = 只画首帧)
```

即：GIF 被解码成首帧静态位图，400ms（超过 6 个帧周期）后绘制源 `cacheKey` 没变——
issue 报的「只显示第一帧」在本机可复现，且不是崩溃路径。

### 2. 用户可见行为（真实 `windows` QPA，非 offscreen）

窗口真实创建、`show_image` 播 1.6s 后自行 dismiss：

```
QPA platform: windows
show_image: True movie: True open=93.10ms        # 冷进程首开，含 Qt/插件/窗口初始化
1.6s 内帧数: 26 帧序列前 8: [1, 2, 3, 4, 5, 6, 7, 8]
frame size: PySide6.QtCore.QSize(186, 140) label: PySide6.QtCore.QSize(186, 140)
dismiss 后 _image_movie: None
```

帧号连续推进（1→8 无跳号、无重复卡帧），帧尺寸与 label 尺寸严格相等（贴图 1:1），
dismiss 后播放器引用已摘。

### 3. 边界与失败路径

- **超字节预算**：20MiB 样本 → `show_image` 返回 `False`，`last_image_reject_reason()`
  = `文件 20.0MB 超过上限 12MB`，同时 `log.warning("自言自语配图 GIF 未播放（…）：…")`；
  `_image_movie is None`（没有半启动的播放器）。
- **超帧数预算**：1000 帧样本 → `False` + `1000 帧超过上限 600 帧`。
- **超边长预算**：1026×16 → `False` + `1026x16px 超过边长上限 1024px`。
- **坏文件**：`GIF89a` + 32 字节随机垃圾 → `False` + `无法解码：…`，不抛异常
  （用例 `test_corrupt_gif_is_rejected_not_crashing`）。

### 4. 无法自动验证的部分

- **像素级目视观感**（气泡里动图的透明度叠在气泡底色上的观感、圆角裁剪边缘）：
  只能靠截图人工确认。本轮未做真实桌面截图——`headed.py` 探针验证的是「窗口在真实 QPA
  下创建成功 + 帧在推进 + 帧尺寸 = label 尺寸」，不能替代人眼对颜色的判断。
  需要人确认时，把 `assets/big_blue_fat_fish` 里换成一张测试 GIF、配图概率 100%
  即可复现（设置 → 互动 → 自言自语 → 图片目录）。
- **长时播放（>10 分钟）**：未跑。已用 200 次开/收循环 + `CacheNone` 间接覆盖泄漏面，
  但没有连续播放小时的观察。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 红（产品逻辑未动，仅加预算常量） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_speech_bubble_gif.py -p no:cacheprovider -q` | **12 failed, 3 passed**（`AttributeError: '_image_movie'`、`assert False is True` 等） |
| 绿（本改动） | 同上 | **15 passed in 2.70s** |
| 聚焦回归 | `pytest -q tests/test_speech_bubble.py test_sprite_bubble test_overlay_bubble_wiring test_bubble_style_refresh test_bubble_text_scale test_bubble_subtitle_budget test_overlay_self_talk test_overlay_self_talk_image_cache test_self_talk_periodic_speak test_click_self_talk_speech test_alert_queue`（`-p no:cacheprovider`） | **178 passed in 10.99s** |
| 聚焦回归（含本用例与自言自语特性族） | 上面这批 + `test_speech_bubble_gif.py test_desktop_pet_features.py test_window_rendering.py test_quick_chat.py` | **337 passed in 32.50s** |
| 静态检查 | `python -m ruff check pet/speech_bubble.py tests/test_speech_bubble_gif.py` | `All checks passed!` |
| 静态检查（仓库门） | `python -m ruff check pet tests tools` | `All checks passed!` |
| 架构红线 | `pytest -q tests/test_architecture.py -p no:cacheprovider` | **21 passed**（含 `test_c_line_structural_line_budgets`） |

**红灯逐条说明（为什么这 12 条在 HEAD 上红、3 条本来绿）**：

- 红 12 条 = 4 类断言在旧实现上必然不成立：① 要在气泡上找到 `QMovie` 且 `Running`
  （旧实现根本没有播放对象，标准泡与呼吸泡各一条）；② 收起/换图后要求播放器被销毁
  （旧实现没有可销毁对象）；③ 超预算要 `False` + 原因（旧实现一律 `True` + 首帧）；
  ④ 新增访问器 `last_image_reject_reason()` 在旧实现上不存在（`AttributeError`）。
- 绿 3 条是本轮**刻意**保留的既有行为守卫，不是漏测：`test_self_talk_directory_lists_gif_alongside_stills`
  （目录扫描一直认 `.gif`——B-5 段把「选得到」写在注释里，这条锁住它别退化）、
  `test_gif_layout_matches_still_of_same_canvas`（旧实现两者都是首帧，自然一致）、
  `test_gif_playback_uses_no_extra_thread`（旧实现没有播放器，自然无线程）。

**未跑**：全量 `python -m pytest`（按分工由主线收口）。原因是本改动只碰一个展示模块的
一个接缝，接口/持久化/生命周期/平台分支均未变；受影响的 337 条聚焦用例已覆盖。

**过程记录（如实）**：本轮中期，`python -m ruff check pet tests tools` 曾报 1 个错误
`pet/music/lyric_controller.py:267: IndentationError`，`tests/test_desktop_pet_features.py`
的 5 条自言自语用例也被同一个坏文件（`pet/config.py:2583` 导入它）连累失败。该文件属他人
在途改动，我未触碰；收尾复跑时它已被修好——现在 `ruff check pet tests tools` =
`All checks passed!`，`test_desktop_pet_features.py -k self_talk` = **8 passed**。
留此记录是因为它说明：本工作树是多人共享的，本轮内出现过与本改动无关的瞬时红。

## 七、已知限制与后续

1. **彩蛋窗口（「厉害了我的鲸」）仍只画首帧**：`pet/fun_image_popup.py:133`
   `source = QPixmap(str(image_path))`。那是 playful 菜单的彩蛋窗口，配图来自
   `fun_image_path` 而不是自言自语配图目录，与 #353 同题不同面。若要一并支持，
   修法与本次同形（`QMovie` + `setScaledSize` + `closeEvent` 收口）；**未改**，因为
   任务边界是「自言自语配图目录」，且它的目录扫描 `_readable_image_paths:68` 已放行 `.gif`，
   改显示侧属另一批。
2. **overlay 拓扑为 GIF 仍会白解一次首帧**：`overlay_shell.py:710/2652` 会把 worker 线程
   预热的首帧 `pixmap` 传进来，GIF 分支忽略它（正确），但那次解码已经花了。
   要省掉得在预热清单里跳过 `.gif`，改动落在骨架文件 `overlay_shell.py`（预算 6784 行），
   收益 = 每次预热少解一张图，不划算，留作后续。
3. **长时播放观察缺失**（见§五.4）。
4. **`docs/INDEX.md` 未登记本报告**：按分工由主线统一登记。当前
   `tests/test_pr_report_discipline.py` 已因 `PR-REPORT-45C-ISSUE338/352/368-2026-10-26.md`
   三条同类报告未登记而红（3 failed），本报告会成为第 4 条同类失败——这是批次约定，不是回归。

## 八、风险与回滚

**影响面**：`PetSpeechBubble.show_image` 的所有调用点——
`pet/window_alerts.py:736`（legacy 单窗自言自语配图）、`pet/sprite_bubble.py:246`（overlay 拓扑，
经 `overlay_shell.py:710/2652`）。文字气泡、提醒气泡、歌词气泡不进 `show_image`，不受影响。

**新增配置键**：无。**新增依赖**：无。**落盘数据**：无。**开关**：无（`.gif` 后缀即行为开关）。

**已知风险**：

| 风险 | 现状 | 兜底 |
|---|---|---|
| 隐藏后再 `show()` 不会自动恢复动画 | 气泡收起即销毁播放器；每次出图都重建，实际路径不会「隐藏后原地再显示同一张图」 | `_source_pixmap` 保留最后一帧，最坏是定格不动，不会黑屏/花屏 |
| 预算误判把用户想看的 GIF 拒了 | 12MiB / 600 帧 / 1024px 三条都是「明显过量」线（20MiB、1000 帧是 issue/triage 给的样本量级） | 拒绝原因进 `last_image_reject_reason()` + `log.warning`，可据原因调常量；三条都在模块顶部，改一处即生效 |
| 文件在播放中被删/被替换 | `QMovie` 持句柄逐帧读，读失败则该帧不更新 | 停在上一个成功帧，不崩溃（无异常路径） |
| 逐帧重绘 5.5–6.1ms/帧 | 已实测；全窗重绘，不做局部重绘 | 若真机上观感掉帧，后续可把 `_on_movie_frame` 的 `self.update()` 收窄到 label 矩形（收益 ~5ms/帧，代价是 1px 边缘残留风险，需要截图确认，本轮不做） |

**回滚**：本次改动未提交，全部落在工作树。回滚 = 只还原本文件：
`git checkout -- pet/speech_bubble.py`（由主线执行）+ 删除 `tests/test_speech_bubble_gif.py`。
无状态残留：不新增配置键、不写缓存、不留后台对象。
