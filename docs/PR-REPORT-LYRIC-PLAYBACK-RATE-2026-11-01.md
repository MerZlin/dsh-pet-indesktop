# PR 报告：歌词专项复核——3 秒净推进判据的成本与边界 + 播放速率（`PlaybackRate`）全链

> **基线**：`f999d77a`（本地 `main` 最新提交；工作树另有他人在途改动，本报告只统计本任务
> 涉及的文件。`pet/music/` 三处改动与两个新测试文件是本批的，`git diff --numstat` 相对 HEAD
> 会把上一批（#338/#417/抖动冻结/罗马化）也算进来，故本批行数按开工/收工两次 `wc -l` 计净增）
> **分支**：`main`（工作树未提交，按任务要求不提交、不推远端、不加 worktree）
> **日期**：2026-11-01
> **范围**：5 个文件（实现 2、测试 2、文档 2；`docs/INDEX.md` 与上一批报告的复核补记各 1 处）
> **关联**：issue [#417](https://github.com/Merzlin/dsh-pet-indesktop/issues/417)（原文把
> `playbackRate` 写进修法）、[#338](https://github.com/Merzlin/dsh-pet-indesktop/issues/338)、
> [#331](https://github.com/Merzlin/dsh-pet-indesktop/issues/331)（评论里的现场诊断）；
> 上一批 [`PR-REPORT-LYRIC-JITTER-FREEZE-2026-11-01.md`](PR-REPORT-LYRIC-JITTER-FREEZE-2026-11-01.md)、
> 第一道闸门 [`PR-REPORT-45C-ISSUE338-2026-10-26.md`](PR-REPORT-45C-ISSUE338-2026-10-26.md)

## 一、核心特性

本批是**专项复核 + 两处确认缺口**，不是新能力：

| # | 能力 | 说明 |
|---|---|---|
| 1 | 复核「3 秒净推进 < 50 ms」判据 | 逐条验真值表与三条分支、暂停/恢复、seek、切歌、用户在冻结下对齐；**未发现需要改动的判据缺陷**（结论与依据见 §三.1） |
| 2 | 复核该判据的性能 | 独立 A/B 复测（不是引用上一批数字）：判据本身 **+0.12~0.14 µs/拍**、整条冻结机制 **+0.19~0.21 µs/拍**，1 Hz ⇒ **每 1000 秒 0.2 ms**；零新线程/定时器/系统调用/分配（§四） |
| 3 | **播放速率全链（本批修的 P1）** | 采样层读到 `playback_rate` 却没人用：外推、锚点、本地时钟推算三处都按 1.0 算 ⇒ 非 1 倍速下位置整段偏。现在三处按速率缩放；脏值一律回 1.0 |
| 4 | 抖动冻结的边界复核 | 发现并**钉住**一处已知盲区：播放器"重盖时间戳、位置死住"，若时间戳**年龄**本身抖动 ≥ 50 ms（1 Hz 轮询相位漂移就会），判据永远不成立，症状与 #338 同形。**本批不修**（无远端证据 + 要扩采样层接口），用例与修法都写进 §七 |

**红线 / 不变量**（一条都不许破）：

- **3 秒纪律与 50 ms 下限原值不动**：`FROZEN_POSITION_SECONDS = 3.0`、
  `REPORTED_ADVANCE_FLOOR_SECONDS = 0.05` 一字未改；速率只参与"推算多少"，不参与"判不判"。
- **1.0 倍速行为逐位不变**：`rate=1.0` 时 `x * 1.0` 与 `x` 逐位相同，既有 260 条歌词用例
  与 528 条音乐族用例全绿（§六）。
- **采样层仍然只读一次 `PlaybackInfo`**：速率从会话快照那一次读里取（`_SessionSnapshot.rate`），
  不新增第二次 WinRT 往返。
- **两道闸门互不合并**：采样层 5 秒陈旧闸（#338 第一道）与 tracker 的净推进闸（第二道）
  各管一种形态，本批没有把任何一道搬进另一道。
- **无新增配置键、无落盘格式变化、无新模块**；`pet/music/` 之外只改测试与文档。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/music/now_playing.py` | **+61**（`wc -l` 1100 → 1161） | ① 新增 `read_playback_rate(holder)`：从 `PlaybackInfo`（或 `Playback`）读速率，缺失/`None`/0/负数/`NaN`/`inf`/非数字一律回 **1.0** 并写明四种脏值各自为什么必须挡（负速率算出负数、0 速率等于位置永不推进、NaN 参与比较恒假使下游钳位失效）。② `Playback` 增 `playback_rate: float = 1.0`（默认值保证既有构造点——foobar 标题源、大量测试替身——逐位不变）。③ `_SessionSnapshot` 增 `rate: float = 1.0`，由 `_session_snapshot` 在**同一次** `PlaybackInfo` 读出时填。④ `_extrapolate(..., rate=1.0)`：`position + delta × rate`（issue #417 原文的公式）。⑤ `_stale_anchor(..., rate=1.0)`：`position + age × rate`；越界判据里的 `age >= end` **保持墙钟**（时间轴比整首歌还老与播放快慢无关）。⑥ `_read_async` 把 `snapshot.rate` 同时交给上面两处与 `Playback`。 |
| `pet/music/lyric_controller.py` | **+50**（`wc -l` 1514 → 1564） | ① `LyricTracker` 增 `_rate`（`reset()` 回 1.0）。② `_estimated_position` 乘速率——冻结/不上报进度时全靠它。③ 新增 `set_rate(rate, *, now)`：**换速必须按"换速那一刻的推算值"重落锚点**，否则 `(now − anchor_at) × 新速率` 会把过去整段按新速率重算，用户中途切倍速时歌词当场跳几句；暂停中不重锚（`_paused_pos` 才是真值）。④ `_on_playback_ready` 每拍 `set_rate`（在 `set_paused(False)` 之后、位置计算之前）。⑤ `_on_lyrics_ready` 两个位置分支都改成**播放时间**口径：`reported + (elapsed − paused) × rate` 与 `base_pos + (now − base_at − paused) × rate`（取词耗时也是播放时间）；`load` 之后紧跟一次 `set_rate`。 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_music_playback_rate.py` | 新增 262 行 / 16 条 | 采样层 5 条（缺字段=1.0 且旧行为逐位不变、新鲜时间轴按 2.0 外推、锚点按 1.5 缩放、时间轴比整首老仍丢锚点、6 种脏值回 1.0）；tracker 3 条（2 倍速本地推算、换速不跳、reset 回 1.0）；控制器 3 条（汽水形状×2 倍速 30 拍走到第 12 句、取词 10 秒×1.5=15 秒、无速率字段按 1.0）；参数化计数见 §六 |
| `tests/test_lyric_restamp_age_boundary.py` | 新增 120 行 / 2 条 | ① 年龄抖 3~4 ms 仍判得出冻结（**已覆盖带宽**的正面钉子）② 年龄锯齿 ≥50 ms 判不出来（**已知盲区**的现状钉子，修好时会红） |

### 文档

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `docs/PR-REPORT-LYRIC-PLAYBACK-RATE-2026-11-01.md` | 新增 | 本报告 |
| `docs/INDEX.md` | +1 行 | 新文档入场规则第 1 条（`test_pr_report_discipline.py` 强制） |
| `docs/PR-REPORT-LYRIC-JITTER-FREEZE-2026-11-01.md` | +12 行 | 在文末追加「复核补记」：指向本报告 §七.1 的边界结论，避免下一个人按"任何重盖形态都已覆盖"读上一批 |

### 未改动（看起来相关但故意没动）

- `pet/music/lyric.py`（取词/缓存/罗马化质量闸）、`pet/music/settings.py`、`pet/context_menus/*`、
  五个骨架预算文件：本批一行未碰（骨架余量未消耗，`test_c_line_structural_line_budgets` 绿）。
- **`_drop_frozen_position`（5 秒陈旧闸）**：它与速率无关（新鲜度看的是时间戳年龄，
  不是位置推进），加乘只会把"时间轴比整首歌还老"的判据算歪。
- **冻结判据本身**：窗口用墙钟、下限用播放秒，两侧余量都在一个数量级以上（0.5 倍速在
  3 秒窗口里也是 1.5 播放秒 = 50 ms 的 30 倍），速率变化不需要动它。

## 三、实现要点与复核结论

### 3.1 「3 秒净推进 < 50 ms」判据：复核通过的六条与两条观察

逐条验真（`pet/music/lyric_controller.py::LyricTracker._reported_value_frozen` + 现有 15 条用例
+ 本批两个探针脚本），**没有发现需要改判据的缺陷**：

| 复核项 | 结论 | 依据 |
|---|---|---|
| 精确冻结（差值为 0）3 秒整判出 | 通过 | `test_exact_freeze_keeps_the_same_three_second_discipline`（2 秒不判、3 秒判） |
| 毫秒/微秒抖动死值 | 通过 | `test_millisecond_jitter_is_judged_frozen_and_lyrics_keep_moving`、`..._microsecond_...` |
| 合法速率 0.5x/1x/2x 不误判 | 通过 | 参数化 3 条；且 50 ms 下限对 0.5x 仍有 30 倍余量 |
| seek（回退/前跳）不算冻结 | 通过 | `abs()` 计净移动，回退也重开窗口 |
| 暂停不判、恢复不解冻 | 通过 | `_resume_hold` 在"窗口为空"之前判，顺序即语义 |
| 冻结下用户对齐不被吃掉 | 通过 | `_anchor_by_user` 压住一次性补偿（P1-01） |
| **观察 1**：一次性补偿最多前跳 ~3 秒 | 符合设计 | 音频在死时间轴期间照常播，补偿正是补回这 3 秒；误差被 50 ms 带宽夹住 |
| **观察 2**：判据的覆盖带宽是"年龄稳定" | **有限制** | 见 §七.1（本批新增用例钉住，未修） |

### 3.2 播放速率：为什么三处都要乘（各自偏差量级不同）

SMTC 的语义是「``Position`` 是 ``LastUpdatedTime`` 那一刻的位置」，所以**每过一秒墙钟位置走
`playback_rate` 秒**。修复前三处都按 1.0：

| 位置 | 偏差 | 1.5 倍速下的量级 |
|---|---|---|
| `_extrapolate` 外推 | (rate−1)×delta（delta = 我们的轮询与播放器推送的相位差，< 5 s） | 最多几秒，典型 < 1 句 |
| `_stale_anchor` 锚点（#417/#338 的事件驱动型播放器） | (rate−1)×age，age 可达几分钟 | **几十秒**：整首歌从第一句起就错位 |
| `LyricTracker` 本地推算（不报进度 / 判出冻结之后） | 每秒差 (rate−1) 秒，**无上界** | 60 秒后差 30 秒，越唱越离谱 |

第三条是本批的主因：上一批把"冻结 → 本地时钟"这条路修通之后，这条路在倍速下**仍然每秒只走
1 秒**，等于把修好的功能在倍速用户身上打折。三处同源（同一条 `playback_rate`），所以一处修、
三处用。

**`rate` 为什么不能夹上下限**：真实倍速是 0.5~3 的小数；夹带等于谎报播放器速率。越界的安全
由既有判据兜：外推有曲尾钳位（`min(corrected, end)`），锚点有"落不进这首歌就丢掉"（`anchor >= end`）。

**`set_rate` 为什么必须重锚**：推算量是 `(now − anchor_at) × rate`，直接换 `rate` 会把
`[anchor_at, now]` 整段按新速率重算——用户在歌曲中途从 1x 切到 2x，歌词会瞬间跳到后面几句。
按"换速这一刻的推算值"重新落锚，前后连续（用例 `test_rate_change_does_not_jump_the_estimate`）。

**API 是查过的，不是猜的**（这一步是任务的硬要求）：

```
$ python -c "from winrt.windows.media.control import \
    GlobalSystemMediaTransportControlsSessionPlaybackInfo as P; \
    print([n for n in dir(P) if not n.startswith('_')])"
['as_', 'auto_repeat_mode', 'controls', 'is_shuffle_active', 'playback_rate',
 'playback_status', 'playback_type']

$ grep playback_rate .../winrt/_winrt_windows_media_control.pyi     # 桩
def playback_rate(self) -> typing.Optional[winrt.system.Double]: ...

$ python -c "import winrt.system as s; print(s.Double)"
typing.Annotated[float, 'd']          # 投影就是 float，float() 直接可用
```

即：字段存在、类型是"可为空的 double"、投影后就是 Python `float`。`float(holder.playback_rate)`
不需要解 `IReference`。

## 四、性能分析

**方法（可复现）**：三个探针都在 `.scratch/lyric-rate-review/`（`.scratch/` 被 `.gitignore` 整目录
忽略，不进仓库），`PYTHONPATH=. python .scratch/lyric-rate-review/<脚本>`。
环境：Windows 11（10.0.26300）/ Python 3.13.7 / AMD64，本机非空载（绝对值随机器浮动，**只看差值**）。

### 4.1 冻结判据（复核上一批的开销）

`perf.py` 与 `perf2.py`，N = 200 000 次 `position()`，5 轮轮转取中位。三个变体：

- **A** = HEAD 的 `position()`（完全没有冻结机制，逐字复制，`git show HEAD:pet/music/lyric_controller.py`）
- **B** = 现结构但判据短路（观测字段照写、分支照走）
- **C** = 现实现

| 输入形状 | A（无机制）µs/拍 | B（+观测）µs/拍 | C（现实现）µs/拍 | C−A | C−B（判据本身） |
|---|---:|---:|---:|---:|---:|
| 1x 正常推进 | 0.1906 | 0.2628 | 0.3831 | **+0.1925** | +0.1204 |
| 毫秒抖动死值 | 0.2064 | 0.2749 | 0.4198 | **+0.2134** | +0.1449 |
| 精确冻结 | 0.1687 | 0.2387 | 0.3752 | **+0.2065** | +0.1365 |

1 Hz、每拍一次 ⇒ 整条冻结机制 **≤ 0.21 µs/s**，即**每 1000 秒 0.2 ms**（另有
`_bubble_blocked` 那一拍的第二次调用，量级相同，仍 < 0.5 ms/1000 s）。
`perf.py` 另用"逐字复刻的旧判据（1e-6 相等）"做 A/B：中位差值 **−0.05 ~ −0.08 µs/拍**（新判据更快，
旧路径把 `_value_changed()` 在 `position()` 与判据里各算一遍），与上一批报的
"+0.03~0.06 µs"方向相反——**绝对值随机器负载浮动，只有"不构成可测开销"这个结论稳定**，
本报告以 C−A/C−B 为口径（上一批的对照基线已含观测开销，两者不矛盾）。

### 4.2 本批新增（速率）

`perf3.py`，N = 500 000~1 000 000，5 轮取中位：

| 新增调用 | 成本 | 频率 |
|---|---:|---|
| `read_playback_rate(playback)` | **0.1924 µs/次** | 每拍 1 次（速率同步） |
| `set_rate()`（速率未变 = 常见路径） | **0.1693 µs/次** | 每拍 1 次 |
| `set_rate()`（速率真的变了 = 最坏路径，含重锚） | **0.3247 µs/次** | 用户切倍速时一次 |
| `position()`（本地推算，含一次乘法） | 0.1920 µs/次 | 每拍 1 次（原本就有） |

合计新增 **≈ 0.36 µs/拍 ⇒ 每秒 0.36 µs、每小时 1.3 ms**；相对一拍采样本身（#404 实测
「有歌在播」469 µs/拍）是 **0.077%**。

### 4.3 稳态开销 / 新增路径 / 系统调用

1. **稳态开销**：见 4.1、4.2，全部在亚微秒级；没有随歌曲时长增长的量。
2. **新增路径成本与触发频率**：一次 `getattr` + 一次 `float()` + 两次比较 + 一次乘法，
   触发频率 = 每拍 1 次（1 Hz）。冻结判据里没有新增分支。
3. **系统调用 / 网络 / 磁盘 / 线程**：新增 **0**。`read_playback_rate` 读的是**已经读过**的
   那一份 `PlaybackInfo`（`_session_snapshot` 每个会话每拍只读一次），**没有**多一次 WinRT 往返。
4. **内存 / 缓存**：新增 1 个 `Playback` 字段（float）、1 个 `_SessionSnapshot` 字段（float）、
   1 个 tracker 字段（float）。无缓存表、无模块级容器。

## 五、实机运行记录

本机是**真实环境**（Windows 11 桌面，非 CI、非 mock），但本节要如实说清"验到了哪一步"：

```
$ python -c "from pet.music import now_playing as np; print(np.get_now_playing())"
None

$ python - <<'PY'   # 直读 SMTC 会话与速率字段
from pet.music import now_playing as np
... cls = np._import_winrt(); m = await cls.request_async()
print("SMTC 会话数 =", len(m.get_sessions()))
PY
SMTC 会话数 = 0
```

- **本机没有可观测的媒体会话**（与前两批一致）：`get_now_playing()` 为 None、会话数 0 ⇒
  **无法**用真实播放器验证速率读取，也无法观察非 1 倍速下的歌词表现。
- **能做且已做的真机验证**：① `playback_rate` 字段确实存在于本机安装的 winrt 投影里，
  类型与转换见 §3.2 的三条真实命令输出；② `read_playback_rate` 对该投影类型（`float`）
  的行为在单测里钉死；③ 全部歌词/音乐族用例在本机真实事件循环下跑绿（`QT_QPA_PLATFORM=offscreen`
  是 Qt 渲染后端，不是业务替身）。
- **用户可见行为未验证**：`python -m pet` **没有跑**（任务禁止：主线独占、不碰真实部署与
  APPDATA），所以"2 倍速下气泡按 2 倍速滚动"这一步**只有假 SMTC 会话的端到端链路**，真机未观察。
  这是本批**唯一**的真机缺口，已列入交付说明（§七.4）。
- **失败路径的实机观察**：脏值（`None`/0/负数/`NaN`/`inf`/非数字）与"时间轴比整首歌老"
  两类边界都在单测里钉住；真机同样无从观察（无会话）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/music/ tests/test_music_playback_rate.py tests/test_lyric_restamp_age_boundary.py` | `All checks passed!` |
| **先红** | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_music_playback_rate.py`（改实现前） | **15 failed / 1 passed**；主症状：`AttributeError: 'Playback' object has no attribute 'playback_rate'`、`assert 40.21 == 60.21`（锚点没乘 1.5） |
| **后绿** | 同上（改实现后） | **16 passed** |
| 边界（新增） | `pytest -q tests/test_lyric_restamp_age_boundary.py` | **2 passed**（覆盖带宽 1 条 + 已知盲区 1 条） |
| 音乐/歌词全集 | 22 个文件（`test_music_*`、`test_lyric_*`、`test_now_playing_*`、`test_overlay_music_sing`、`test_issue_376_music_platform_gate`） | **528 passed** |
| 专项复跑 3 遍 | `test_music_playback_rate` + `test_lyric_jitter_freeze` + `test_lyric_resync_freeze` + `test_music_position_gate` 连跑 3 次 | **65 passed × 3**（无抖动） |
| 采样层相邻族 | `test_now_playing_session` + `test_now_playing_session_probe` | **26 passed** |
| 设置/菜单/配置 | `test_menu_layout -k "music or lyric"`、`test_config_schema -k "music or lyric"`、`test_settings_and_resources`、`test_modern_settings_rows_topwindow`、`test_settings_copy_lint`、`test_settings_compat_layering` | **13 + 39 passed** |
| 架构/模块门 | `test_architecture`（含骨架行预算）、`test_feature_modules_gating`、`test_module_manifest` | **193 passed** |
| 全量 pytest | — | **未跑**（任务明确禁止：全量需独占机器） |
| 构建 | — | **未跑**（同上） |

**断言有效性**：16 条新用例里 15 条在旧实现上红（缺字段/无 API/锚点数值不符），1 条是
对照组（"时间轴比整首歌还老仍丢锚点"，新旧都绿，证明没有为了过测放宽既有判据）。
既有用例**删除 0 条、改写 0 条断言**。

## 七、已知限制与后续（需要主线决定是否登记进 `docs/BACKLOG.md`）

**本批按任务范围只改 `pet/music/` + 测试 + 文档，没有写 `docs/BACKLOG.md`（那是另一责任模块）。
以下每条都有可复核位置，请按 §17 登记。**

1. **【P2，已确认的边界，本批不修】抖动冻结的覆盖带宽是"时间戳年龄稳定"，不是"任何重盖"。**
   机理：外推 `position + (now − stamp)` 在播放器按自己的节奏重盖时间戳时，年龄落在
   `[0, 推送间隔)` ⇒ 死值变成幅度≈推送间隔的锯齿 ⇒ 相对窗口起点一动就过 50 ms ⇒ 冻结永不成立。
   实证（`.scratch/lyric-rate-review/probe_restamp.py`，走生产入口 `_read_async` + 控制器）：
   年龄恒定 0.05 s → 30 拍后第 6 句、判出冻结、对齐可用、提示 1 条；年龄 3~4 ms 抖动 → 同上；
   **年龄锯齿 0~0.84 s → 30 拍后仍是第 0 句、`position_frozen=False`、`uses_reported_position=True`、
   「歌词对齐」置灰、零提示（与 #338 同形）**；锯齿 5~65 ms 同样判不出。
   修法（下一版）：把播放器写下的**原始 position** 一并交给 tracker（`Playback.position_base`），
   判据问"基础位置动没动"而不是"外推值动没动"。代价 = 采样层接口 +1 字段 + tracker 一条判据维度；
   不修的理由：该形态**没有远端 issue 证据**（#338/#417 的实机采样都是时间戳也冻住，走 5 秒陈旧闸），
   且会引入"推送慢于 3 秒的播放器在冻结/信任之间来回"的新风险。现状已由
   `tests/test_lyric_restamp_age_boundary.py::test_age_drifting_past_the_floor_stays_unjudged_known_blind_spot` 钉住。
2. **【P2，未修，产品取舍待定】冻结降级提示每曲一次、`duration_ms=8000`，期间气泡让路。**
   `_bubble_blocked()` 在 `_announce_stalled_progress`（`alert_id="music-lyric-stalled"`）挂着时
   为真 ⇒ 冻结型播放器（汽水）**每首歌**前约 3 秒（判冻结）+ 8 秒（提示）= 约 11 秒不显示歌词。
   是否改成"每个播放器一次"（与 `_maybe_hint_estimated_progress` 同口径）属产品决定，
   上一批是刻意选"每曲一次"并写进报告的，本批不擅自翻案。
3. **【P3】歌词缓存不持久化 `Lyrics.romanized`。** `_write_cache` 只写 `instrumental`/`lines`，
   `_read_cache` 因此总把缓存条目当"原文"。今天只在单次 `fetch_lyrics` 内消费该标记
   （`_best_found` / `_only_romanized`），缓存命中不经过那两处，所以**当前无可观察影响**；
   但任何人以后基于 `Lyrics.romanized` 做决策（例如"缓存里是拼音版就重取"）都会踩到这个洞。
4. **【本批唯一真机缺口】** 无 SMTC 会话 ⇒ "2 倍速下歌词按 2 倍速滚动"未在真机观察；需一台
   装着支持倍速的播放器、真在播放的机器复跑一次（打开歌词 → 播放器里切 1.5x/2x → 看气泡是否
   保持对齐）。
5. **【P3，一致性】音乐的两份平台判据**：`pet/music/settings.py::browser_media_supported()`
   已委托 `music_supported()`（issue #376 的"单一真相"），但同文件的 `foobar_lyrics_supported()`
   仍自己写 `sys.platform == "win32"`。今天两者同值、无行为差异，只是多一份真相。
6. **【新手可见性，复核结论：产品决策，本批不改】** 全新安装时 `feature_activation.enabled = []`
   （纯核心）⇒ `music` 模块未激活 ⇒ 右键「音乐」子菜单不出现、设置页「音乐关联」组不挂载
   （`modern_settings_dialog.py` 的 `music_on` 判据）；启用路径只有「设置 → 功能」里的
   `music` 卡片（`pet/music/module.toml` 的 desc 写明"唱歌/歌词/播放器"）。
   另外**播放控制（暂停/上一首/下一首/退出）跟着 `music_lyric_enabled` 走**
   （`context_menus/registry.py` 四个动作都用 `_music_lyric_configured`），因为控制器只在
   歌词开关打开时才构造（`overlay_shell.sync_music_lyric`）。于是"只开音乐自动唱歌、不开歌词"
   的用户**没有任何播放控制菜单**，且设置行文案只讲气泡里的歌词、没讲这层耦合。
   这不是能小改解决的问题（放开就等于为唱歌用户白养 1 s 轮询 + 取词线程），建议登记为
   "设置行文案补一句耦合说明 + 下一版评估按需构造控制器"。

## 八、风险与回滚

- **影响面**：`_extrapolate` / `_stale_anchor` 两个纯函数的速率参数（默认 1.0）、`Playback` 与
  `_SessionSnapshot` 各一个带默认值的字段、tracker 的推算与一次每拍速率同步。判据、闸门、
  取词、缓存、菜单、设置一个字没改；没有新增配置键、没有迁移、没有落盘变化。
- **1 倍速的等价性**：`x * 1.0` 逐位相同；唯一的差别是两处位置公式的浮点**结合律**
  （`reported + (elapsed − paused) × rate` 与旧 `reported + elapsed − paused`），差 1 ULP
  （≈1e-16 秒），528 条用例全绿即证。
- **误判后果有界**：速率读错（脏值 → 1.0）退化成修复前的行为；速率偏大只会让锚点越界被丢
  （回到"从 0 起算"），不会把歌词锁死。
- **回滚**：`git revert` 本批即可。运行态只有 3 个 float 字段，进程重启即无残留。
