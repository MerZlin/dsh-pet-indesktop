# PR 报告：汽水音乐「位置冻结」导致歌词停在第一句（issue #338）

> **基线**：`f999d77a`（本地 main 最新提交；工作树另有约 3000 行他人在途改动，本报告只统计本任务涉及的文件）
> **分支**：`main`（工作树未提交，按任务要求不提交、不加 worktree）
> **日期**：2026-10-26
> **范围**：3 个文件（实现 2、测试 1）
> **关联**：[issue #338](https://github.com/MerZlin/dsh-pet-indesktop/issues/338)、
> [`ISSUE-TRIAGE-2026-10-25.md` §B-2](ISSUE-TRIAGE-2026-10-25.md)、#331（credits 过滤，另一半）

## 一、核心特性

汽水音乐（Soda Music 3.7.0）在 SMTC 里**上报了** `end_time`/`position`，却把
`position` 与 `last_updated_time` 一起冻结在起播那一刻。旧实现只看
`end_time > 0.01` 就判定"有真进度"，于是：

- 每拍拿到的都是 `0.21` → 歌词永远落在第 0.2 秒那句（issue 里是 `作词/作曲/编曲`，
  #331 滤掉 credits 之后是"真正的第一句"）；
- `LyricTracker.uses_reported_position` 因此为 `True` → 「音乐 → 歌词对齐」整组置灰，
  用户最后一根纠正手段也没了。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 识别"时间轴冻结" | 播放中 `last_updated_time` 超过 5 秒没动 → 该 `position` 判为不可信，`Playback.position` 交 `None`（与网易云"完全不上报"同一口径） |
| 2 | 兜底识别"上报值不前进" | 播放中连续 3 秒上报同一个值（播放器重盖时间戳但 position 不动）→ tracker 撤销"有真值"，改本地时钟推算 |
| 3 | 降级后歌词真的走 | 本地时钟从**最后一次可信位置**接着推算，不打回第一句；歌词逐句推进 |
| 4 | 手动对齐恢复可用 | 降级即撤销 `uses_reported_position` → `align_available()` 回 `True`（菜单由 `pet/context_menus/shared.py:1376` 每拍现读，无需接线） |
| 5 | 文案如实 | 每曲一次提示，写明「不推进播放进度（位置停在 X.XX 秒不再变化）。歌词已改为按时间估算……用右键菜单「音乐 → 歌词对齐」校正」；日志同时打一条带实数的 WARNING |

**红线 / 不变量**：

- **暂停不判**：暂停时位置本来就该冻结，两条闸门都只在"播放中"生效，且
  `LyricTracker.set_paused()` 会清掉冻结观测（否则"暂停 10 秒再恢复"会被误判）。
- **回跳照旧是真值**：上报值变小按真进度处理（歌词回到对应句），不触发任何降级提示。
- **不破坏取词链**：`pet/music/lyric.py` 完全没动——直连优先、只在传输失败或
  500/502/504 时切一次代理、共享同一 deadline 的语义原样保留。
- **不伪装**：判不出来时（时间戳缺失/1601 纪元/非 Windows）一律放行，保持旧行为，
  绝不因为"没数据"就降级。

## 二、修改文件说明

`git diff --numstat`（真实输出）：

```
141  1   pet/music/lyric_controller.py
70   0   pet/music/now_playing.py
```

新增文件：`tests/test_music_position_gate.py`（452 行，14 个用例）。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/music/now_playing.py` | +70 / −0 | 采样层新鲜度闸门（主修） |
| `pet/music/lyric_controller.py` | +141 / −1 | tracker 级冻结兜底 + 控制器降级与如实提示 |

**`pet/music/now_playing.py`**

- 新增 `_STALE_POSITION_SECONDS = 5.0` 与 `_frozen_logged: set[str]`（模块级常量区）。
- 新增 `_timeline_age_seconds(timeline)`：读 `last_updated_time` 距现在多少秒；
  `None`／`year < 2000`（epoch 1601 这类无效值）／异常 → 返回 `None`，表示"无从判断"。
- 新增 `_drop_frozen_position(position, timeline, *, is_playing, app_id)`：只在
  `is_playing` 时判；`age > 5s` → 返回 `None`。这是 issue #338 的主因修复点，
  接在 `_read_async` 的外推之后（`:504` 一带）。
- 新增 `_warn_frozen_timeline(...)`：每个归一化 `app_id` 只打一条 WARNING，
  文案带 `position` 与 `age` 实数，便于以后排查"哪个播放器又冻住了"。
- 为什么必须在这里判：`_extrapolate`（`delta` 超出 0~5 秒就原样返回）本来就在
  拒绝这个死值的外推，但它只是"不外推"，并没有说"这个值不可信"——下游于是继续
  把它当真值。判在采样层，才是把"不可信"这个事实一次性交给所有调用方。
  落点：`now_playing.py:517-522`（接在外推之后）、`_drop_frozen_position` 定义在
  `:596`、常量 `_STALE_POSITION_SECONDS` 在 `:48`。

**`pet/music/lyric_controller.py`**

- `FROZEN_POSITION_SECONDS = 3.0` + `_REPORTED_UNCHANGED_EPSILON = 1e-6`（模块常量区）。
- `LyricTracker`：新增 `_last_reported_at` / `_last_reported_value` / `_position_frozen`
  状态（在 `reset()`、`load()`、`set_paused()` 里按曲目/暂停边界清理），
  新增 `_reported_value_frozen()`、`_estimated_position()`、`position_frozen`、
  `last_reported_position`、`drop_reported_position()`；
  `position()` 的上报分支先问"这个值是不是又没动"，判冻结就改走本地时钟并撤销
  "有真值"（`_reported_position = False`）。
- `MusicLyricController`：新增 `_progress_trusted` / `_stall_hint_shown`
  （切歌与 `_reset()` 都复位），新增 `_note_progress_health(playback)`
  与 `_announce_stalled_progress(last_position)`，在 `_on_playback_ready` 的两条
  同曲分支（让路分支与正常分支）各调用一次。
- 为什么要在控制器再判一次：采样层的闸门看的是 `last_updated_time`。一个播放器
  只要重盖时间戳却不推进 `position`，那条闸门就永远不响，而用户看到的现象完全
  一样（歌词停住 + 对齐置灰）。两条闸门互为补充，判据不同、后果相同。
- 为什么提示里必须有数字：降级本身在界面上不可见（只是位置来源换了），用户必须
  被告知"现在偏了"以及"补救入口就是那个刚从置灰变可用的菜单"。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_music_position_gate.py` | +452 / −0（新） | 采样层闸门 6 例、控制器三状态 4 例、tracker 冻结细节 3 例、正常推进 1 例 |

用例与验收的对应：

| 验收状态 | 用例 | 断言的具体输出 |
|---|---|---|
| 位置正常前进 | `test_advancing_position_advances_lyrics` | 气泡依次为 `作词：陈没` → `时光是琥珀` → `泪一滴滴被反锁`；`align_available() is False`；零提示 |
| 位置冻住 | `test_frozen_sampler_degrades_and_keeps_lyrics_moving`（SMTC 字段 → `_read_async` → 控制器 → 气泡，端到端）、`test_frozen_sampler_tells_user_with_numbers`、`test_frozen_reported_value_with_fresh_stamp_also_degrades` | 冻结后气泡从 `作词：陈没` 变为 `时光是琥珀`、下一秒 `泪一滴滴被反锁`；`align_available() is True`；提示 1 条，`alert_id == "music-lyric-stalled"`，正文含 `停在 1.61 秒` / `不推进播放进度` / `按时间估算` / `歌词对齐` |
| 位置回跳 | `test_backward_jump_moves_lyrics_back` | 40s → 11s → 2s 时气泡为 `情书再不朽` → `泪一滴滴被反锁` → `作词：陈没`；`align_available() is False`；零提示 |
| 闸门阈值/边界 | `test_gate_threshold_boundary`、`test_paused_frozen_timeline_keeps_position`、`test_invalid_or_missing_stamp_keeps_position` | 4.9s → `5.11`（照常外推）；5.2s → `None`；暂停 → `0.21`；时间戳 `None`/1601 → `42.0` |
| 提示去重 | `test_frozen_timeline_warns_once_per_app_id`、提示用例尾段 | 同一 app_id 三次采样 → 1 条 WARNING（含 `0.21`/`180.0`/`SodaMusic`）；同曲再降级 → 仍 1 条提示 |

### 未改动

- `pet/music/lyric.py`：取词链与代理回退语义未动（任务红线）。
- `pet/context_menus/shared.py`：`align_available()` 每拍现读，无需接线。
- `pet/app.py`：本次不需要接线——控制器已有的 1 秒轮询链路自带这次改动。
- `docs/INDEX.md`：按任务要求不登记，由主线统一收录（见 §七 的后果说明）。

## 三、实现要点

1. **两条闸门，一个后果**。采样层看"时间戳多久没动"（硬证据），tracker 看
   "值是不是一直没变"（兜底）。两者都把结果收敛成"没有可信进度"，下游只有
   一条路径：本地时钟估算 + 手动对齐恢复可用 + 如实提示一次。
2. **降级不平移基准**。`drop_reported_position()` 保留 anchor，`_estimated_position()`
   从最后一次可信位置`anchor_pos + (now - anchor_at)` 接着走。打回 0 等于让歌词
   重头唱一遍，是另一种"假装对齐"。
3. **外推与闸门的阈值是刻意对齐的**。`_extrapolate` 在 `delta < 5s` 时给出
   `position + delta`（即真实进度），闸门在同一 5 秒处切断。汽水"起播即冻结"
   的情况下，最后几拍的外推值已经把进度追到真实位置，所以降级瞬间的误差是
   **亚秒级**，不是 5 秒级。
4. **手动对齐的可用性由结论驱动**，不是由"position 是否为 None"驱动。
   `_on_lyrics_ready` 那条已有的 `reported=` 参数口径保持不变；本次新增的
   `drop_reported_position()` 只在"曾经有真值、现在没了"时撤销结论。
5. **不做的事情**：不尝试用 `end_time` 推算真实进度、不猜用户拖到哪里、不把
   冻结值外推到分钟级（stamp 过旧时外推的假设不成立，宁可明说"这是估算"）。

## 四、性能分析

**方法（可复现）**：`python` + `timeit`，`N=200000`，同机实测。
环境：Windows 11 (10.0.26300)、Python 3.13.7、AMD64 Family 25 Model 116。
基准代码：见本节末尾的命令（三步各自独立，可直接粘回执行）。

| 指标 | 实测 | 归属 |
|---|---|---|
| `now_playing._drop_frozen_position`（新鲜，放行） | **1.613 µs/次** | 新增，稳态 |
| `now_playing._drop_frozen_position`（冻结，命中一次去重） | **1.954 µs/次** | 新增，稳态 |
| `now_playing._drop_frozen_position`（暂停短路） | **0.179 µs/次** | 新增，稳态 |
| `now_playing._timeline_age_seconds` | **1.454 µs/次** | 新增（上面两个数的构成部分） |
| `LyricTracker.position(reported=)` 旧实现等价分支 | 0.124 µs/次 | 既有 |
| `LyricTracker.position(reported=)` 现实现（含冻结判定） | 0.297 µs/次 | 既有路径 **+0.173 µs/拍** |
| `MusicLyricController._note_progress_health`（可信路径） | **0.580 µs/拍** | 新增，稳态 |
| `MusicLyricController._note_progress_health`（降级路径） | **0.628 µs/拍** | 新增，稳态 |

**结论**（逐条）：

1. **稳态开销**：采样链路每拍（1 Hz）+1.6 µs，控制器每拍（1 Hz）+0.6 µs，
   tracker 每拍 +0.17 µs。合计约 **2.4 µs/秒**，占 1 秒轮询周期的
   0.00024%。相对既有实测（`get_now_playing` 单次采样耗时远超此值，见文档里
   "正常采样 ~5ms"）不构成可测变化。
2. **新增路径的绝对成本与触发频率**：冻结判定在命中后每拍都会走（因为死值每拍
   都来），但 WARNING 文本生成只在首次（`_frozen_logged` 命中后直接 return，
   上表 1.954 µs 已含命中路径）；用户提示每曲最多 1 次。
3. **系统调用 / 网络 / 磁盘 / 线程**：**均无新增**。`_drop_frozen_position` 只做
   一次 `datetime.now(timezone.utc)`（纯用户态，无系统调用）与若干属性读取；
   控制器侧只读内存状态；没有新线程、没有网络、没有磁盘读写（歌词缓存路径未动）。
4. **内存与缓存**：新增一个 `set[str]`（`_frozen_logged`），元素数量等于本进程
   见过的播放器 app_id 数（本机 1~3 个，上界是个位数量级），每条约 60 字节级；
   tracker 新增 3 个字段（int/float/bool）。无随曲目增长的结构。

```bash
# ① 采样层闸门
python - <<'EOF'
import timeit
from datetime import datetime, timedelta, timezone
from pet.music import now_playing as np_mod
class _Sec:
    def __init__(self, v): self._v = v
    def total_seconds(self): return self._v
NOW = datetime.now(timezone.utc)
class _Frozen:
    position=_Sec(0.21); end_time=_Sec(98.149); last_updated_time=NOW-timedelta(seconds=180)
class _Fresh:
    position=_Sec(0.21); end_time=_Sec(98.149); last_updated_time=NOW-timedelta(seconds=0.4)
N=200000
print(timeit.timeit(lambda: np_mod._drop_frozen_position(0.21,_Frozen(),is_playing=True,app_id="SodaMusic"),number=N)/N*1e6)
np_mod._frozen_logged.clear()
print(timeit.timeit(lambda: np_mod._drop_frozen_position(0.61,_Fresh(),is_playing=True,app_id="SodaMusic"),number=N)/N*1e6)
EOF
# ② tracker 上报分支新旧对比、③ 控制器每拍健康检查：同上思路，脚本见本次会话记录
```

## 五、实机运行记录

**本机能做到什么、做不到什么（探针结果，不用沉默代替结论）**：

```text
$ python -c "import importlib.util; print(bool(importlib.util.find_spec('winrt')))"
winrt: True

$ python -c "...now_playing.get_now_playing()..."
elapsed_ms=193.5
playback: None

$ python - <<probe: 枚举真实 SMTC 会话与其时间轴年龄>>
sessions: 0
```

- 本机装得起 winrt（`True`），真实调用不抛异常、193.5 ms 内返回（含首次 WinRT
  初始化），无会话时按 `None` 返回——**说明新闸门不会在"没有播放器"时误伤**。
- 但本机**此刻没有任何 SMTC 会话**（`sessions: 0`），也**没有安装汽水音乐**
  （`E:\Soda Music\3.7.0\SodaMusic.exe` 属于 issue 报告者的机器）。因此
  "冻结时间轴"这一现象**无法在本机实机复现**：它需要那个特定播放器在播。
  替代证据是：issue 里的实机采样（`pos=0.210 end=98.149 last_updated` 恒定）
  被逐字段复刻成假会话，走的是**同一个生产入口 `now_playing._read_async`**
  （只替换 `_import_winrt` 的 manager），而不是绕开它直接构造 `Playback`。
- 用户可见行为的确认（气泡逐句推进、告警文案、"歌词对齐"由置灰变可用）同样
  只能在上述等价会话上验证，**没有在装有汽水音乐的真机上点过**——这一点如实
  记为未验证项，见 §七。

## 六、测试与验证

先红后绿的证据（同一文件，同一条命令）：

```text
# 红：产品代码改动前
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_music_position_gate.py -p no:cacheprovider -q
4 failed, 2 passed, 8 errors in 2.17s
  ERROR ... AttributeError: module 'pet.music.now_playing' has no attribute '_frozen_logged'
  FAILED test_tracker_reported_value_frozen_after_three_seconds
         assert 40.0 == 43.0 ± 4.3e-05      # 冻结值被原样当成真值返回
  FAILED test_tracker_pause_resume_is_not_mistaken_for_freeze
  FAILED test_tracker_new_value_after_freeze_restores_trust
  FAILED test_frozen_reported_value_with_fresh_stamp_also_degrades

# 绿：实现之后
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_music_position_gate.py -p no:cacheprovider -q
14 passed in 1.72s
```

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests tools` | `All checks passed!` |
| 聚焦（本次新增） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_music_position_gate.py -p no:cacheprovider -q` | `14 passed in 1.72s` |
| 邻近既有（歌词/采样/菜单/架构） | `... pytest tests/test_music_lyric.py tests/test_now_playing_session.py tests/test_now_playing_media_type.py tests/test_now_playing_session_probe.py tests/test_lyric_sources.py tests/test_sprite_menu_parity.py tests/test_lyric_agent_priority.py tests/test_music_title.py tests/test_music_player_cache.py tests/test_menu_layout.py tests/test_window_pause.py` | `462 passed, 4 warnings in 68.01s` |
| 其余 `grep -rln now_playing tests/` 命中 | `... pytest tests/test_config_schema.py tests/test_feature_modules_gating.py tests/test_firefox_media_session.py tests/test_runtime_dependencies.py tests/test_music_peak_probe.py tests/test_chat_reply_voice.py` | `213 passed in 173.01s` |
| 结构性行数预算 | `... pytest tests/test_architecture.py -k structural_line` | `1 passed, 20 deselected in 2.36s` |
| 行数实测 | `wc -l pet/app.py pet/modern_settings_dialog.py pet/overlay_shell.py pet/chat/widgets.py` | 4965 / 2687 / 6784 / 2568（预算 4988 / 2690 / 6784 / 2787，全部未超，且本次未触碰这四个文件） |
| 全量套件 | 未跑（按任务要求：只跑聚焦，全量由主线收口） | — |

**断言有效性（为什么不是"看起来对"）**：断言全部落在**具体字符串/数值**上——
气泡正文的确切歌词文本、`alert["alert_id"]`、提示正文里的 `停在 1.61 秒`、
`position == 5.11` / `is None`、`align_available()` 的布尔值、WARNING 条数。
红记录里 `assert 40.0 == 43.0` 就是旧实现把冻结值原样返回的直接证据。

## 七、已知限制与后续

1. **未在装有汽水音乐的真机上验证**（§五 已给探针证据说明为什么不能）。发布前
   建议有人在那台机器上跑一次：播放任意一首歌，确认①歌词逐句推进、②出现"这个
   播放器不推进播放进度（位置停在 X 秒…）"提示、③右键「歌词对齐」可点。
2. **降级瞬间的残留偏差**：汽水"起播即冻结"时，外推已把位置追到真实处（误差
   亚秒级）；但若是"中途才打开桌宠"，`load()` 拿到的是 `position=None` →
   从检测时刻按 0 起算，可能与真实进度差一首歌的几分之一。此时用户会看到
   **已有的一次性提示**（"这个播放器不上报播放进度……用歌词对齐校正"，每会话一次），
   手动对齐入口可用。若希望这条也精确，需要额外的"从时长反推"手段——那是猜，
   本次刻意不做。
3. **采样层闸门命中时若发生在歌词装载之前**，`_on_lyrics_ready` 以 `reported=False`
   装载，不会触发本次新增的"降级"提示（那条提示针对"曾经有真值"）。这类曲目由
   上面第 2 条的既有一次性提示覆盖。
4. **`_frozen_logged` 每进程只警告一次**：播放器修好后再次冻结不会再打日志。要
   "每次冻结都记"，把 `set` 改成 TTL 字典即可，代价是每拍多一次时间比较。
5. **`docs/INDEX.md` 未登记本报告**（任务要求主线统一登记）。后果：
   `tests/test_pr_report_discipline.py::test_report_is_registered_in_index[...]`
   在登记前会红。实测该文件当前 3 条红（`324 passed`）：
   `...ISSUE338...`（本报告）、`...ISSUE352...`、`...ISSUE368...`——后两份是同一
   工作树里并行任务的报告，同样未登记。三条都属于主线登记这一步，不是本次改动的
   功能回归（本报告的三节标题检查通过，其余 324 条断言全绿）。
   登记行建议放在「PR 报告存档」按日期的位置：
   `- [PR-REPORT-45C-ISSUE338-2026-10-26.md](PR-REPORT-45C-ISSUE338-2026-10-26.md) — 汽水音乐位置冻结导致歌词停在第一句（issue #338）`。

## 八、风险与回滚

| 风险 | 说明 | 缓解 |
|---|---|---|
| 误判"冻结"（播放器只是上报稀疏） | 采样层阈值 5 秒 = 常规推送间隔（~1 秒）的 5 倍；tracker 阈值 3 秒 | 误判后果有界：改按本地时钟推进，下一拍真值回来立即重锚（`_REPORTED_UNCHANGED_EPSILON` 判"值变了"） |
| 暂停被误判 | 采样层 `is_playing` 分支直接短路；tracker 在 `set_paused()` 清观测 | 用例 `test_paused_frozen_timeline_keeps_position`、`test_tracker_pause_resume_is_not_mistaken_for_freeze` |
| 提示刷屏 | 每曲一次（`_stall_hint_shown`），8 秒自动消失 | 提示占位期间歌词让路（既有 `_bubble_blocked` 口径），位置照常累计，8 秒后接上 |
| 对既有播放器（QQ 音乐/Chrome）回归 | 它们时间戳每拍都在动 | 462 条邻近既有用例全绿 |
| 配置/落盘迁移 | 无新增配置键、无落盘格式变化 | — |

**回滚**：`git revert` 本次改动即可，无残留状态、无落盘数据、无配置键。工作树里
本次改动未提交（按任务要求），回滚等价于 `git checkout -- pet/music/now_playing.py
pet/music/lyric_controller.py && rm tests/test_music_position_gate.py`。
