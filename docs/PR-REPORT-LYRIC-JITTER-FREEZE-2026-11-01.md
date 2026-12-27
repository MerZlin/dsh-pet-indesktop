# PR 报告：歌词「抖动冻结」——判据从逐字相等改成播放中推进量不足（issue #338 形态之二）

> **基线**：`f999d77a`（本地 main 最新提交；工作树另有他人在途改动，本报告只统计本任务涉及的文件）
> **分支**：`main`（工作树未提交，按任务要求不提交、不加 worktree、不推远端）
> **日期**：2026-11-01
> **范围**：5 个文件（实现 1、测试 2、文档 2）
> **关联**：[issue #338](https://github.com/Merzlin/dsh-pet-indesktop/issues/338) 的**第二种冻结形态**、
> [`PR-REPORT-45C-ISSUE338-2026-10-26.md`](PR-REPORT-45C-ISSUE338-2026-10-26.md)（第一道闸门 + 兜底闸门的引入）、
> [`test_lyric_resync_freeze.py`](../tests/test_lyric_resync_freeze.py)（#417 与 P1-01 双冻结修复，本批必须不退化）

## 一、核心特性

issue #338 的兜底闸门（`LyricTracker` 里的 `FROZEN_POSITION_SECONDS = 3.0`）原来的判据是
「上报值是否**逐字相等**」（`abs(新值 − 上次值) > 1e-6`）。实机上还有一整类播放器漏在网外：

- 播放器**每拍都重盖** `LastUpdatedTime`（时间戳永远"新鲜"，采样层 `_drop_frozen_position`
  因此判不出来，`Playback.position` 照常交出值）；
- 而 `Position` 经采样层外推（`position + 时间戳年龄`，年龄 ~0.05 s）之后**只抖几微秒到几毫秒**。

于是相邻两拍的差值恒 `> 1e-6` ⇒「值变了」永远成立 ⇒ 观测起点每拍被重置 ⇒ 3 秒闸门永远等不到。
用户看到的是：**30 拍之后歌词仍停在第一句**，而且 `uses_reported_position` 一直是 `True`，
右键「音乐 → 歌词对齐」整组**置灰**——连纠正入口都没有。

修法：判据改成**「播放中一个窗口里上报位置净移动了多少」**——3 秒窗口内净移动不足
50 ms 就判「播放器不推进时间轴」，改本地时钟接着走并撤销"有真值"。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 覆盖抖动冻结 | 窗口内净移动 < 50 ms（含 0）即判冻结；µs 档、ms 档同一条判据 |
| 2 | 精确冻结不退化 | 差值为 0 的 #338 原形状照旧在 3 秒整判出（边界用例钉住） |
| 3 | 不误伤合法速率 | 0.5x / 1x / 2x 每拍移动 0.5/1/2 秒，30 拍全程真值，对齐保持置灰、零提示 |
| 4 | seek 不当冻结 | 回退/前跳都计入"净移动"，同一拍恢复信任，歌词跟着回到对应句 |
| 5 | 暂停不判、恢复不解冻 | 暂停期间照旧不判；暂停前判过冻结的，同一个死值在恢复后第一拍仍按冻结处理 |
| 6 | 抖动形状下的手动对齐 | 用户对齐后，后续抖动拍不许把 anchor 盖回去（P1-01 在抖动形状下同样成立） |
| 7 | 切歌清观测 | 新曲目 `load()` 重建窗口与信任状态，上一首的冻结结论不带过去 |
| 8 | 降级文案不变 | 仍是每曲一次「这个播放器不推进播放进度（位置停在 X.XX 秒不再变化）…用「歌词对齐」校正」 |

**红线 / 不变量**（本批一条都不许破坏）：

- **3 秒纪律不动**：`FROZEN_POSITION_SECONDS = 3.0` 原值，判据只是"这 3 秒里有没有推进"，
  不是把阈值放宽或收紧。
- **暂停不判**：`_paused` 时 `_reported_value_frozen()` 第一行返回 `False`；`set_paused()`
  只清窗口的**时间**那一半（`_advance_since`），保留 `_advance_from` 供恢复后判"动没动"。
- **无采样查询不碰观测字段**：`position(reported=None)`（菜单刷新 / `nudge` /
  `_refresh_lyric_now` 走的那条）只推算位置，一个冻结观测字段都不写（P1-01）。
- **用户锚点优先**：`_anchor_by_user` 压住一次性补偿 `_freeze_settled`。
- **采样层闸门零改动**：`pet/music/now_playing.py` 一个字节没动——两道闸门仍互为补充。
- **幅度而非比例**：判据不用"推进量 / 窗口长度"的比值。理由见 §三。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/music/lyric_controller.py` | 净 **+41**（`wc -l` 1473 → 1514） | ① 常量：删 `_REPORTED_UNCHANGED_EPSILON = 1e-6`，新增 `REPORTED_ADVANCE_FLOOR_SECONDS = 0.05` 并写清阈值理由（抖动上限 / 合法速率下限两侧余量）。② `LyricTracker` 状态：`_unchanged_since`（"这个值第一次出现"）→ `_advance_since`（窗口起点时刻）+ 新增 `_advance_from`（窗口起点值），`_last_reported_value` 语义收窄为"最近一次可信上报值"（只服务 `last_reported_position` 与降级文案）。③ 删 `_value_changed()`，新增 `_start_advance_window()`；`_reported_value_frozen()` 判据整体重写（含三条分支的真值表与逐条理由）。④ `position()` 去掉 `changed and frozen` 的两次判据，冻结分支只调一次 `_reported_value_frozen()`（顺带省掉一次重复计算）；一次性补偿的起点改为 `_advance_since`，并写明误差被抖动带宽夹住。⑤ `set_paused()` 只清 `_advance_since`（保留 `_advance_from`）。⑥ `reset()` / `load()` 同步字段；注释里的旧字段名全部改正。 |

> 行数口径：本文件在工作树里**同时**载着尚未提交的 #338/#417 批次，`git diff --numstat`
> 给的是两批之和（`314 / −11`），无法分离本批；因此实现文件按开工/收工两次 `wc -l`
> 计净增（1473 → 1514 = +41），逐处改动见上表。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_lyric_jitter_freeze.py` | 新增 360 行 / 15 条 | 抖动冻结（ms/µs）、精确冻结 3 秒边界、抖动下手动对齐、0.5x/1x/2x 对照、暂停恢复、seek（回退+前跳）、切歌、两个常量与真值表边界两格、假 SMTC 会话的端到端 |
| `tests/test_lyric_resync_freeze.py` | 文案 2 处（断言零改动） | 只把 docstring 里已被改名的 `_unchanged_since` 写成 `_advance_since`；**没有删用例、没有放宽判据** |

### 文档

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `docs/PR-REPORT-LYRIC-JITTER-FREEZE-2026-11-01.md` | 新增 | 本报告（交付证据纪律）。 |
| `docs/INDEX.md` | +1 行 | 按「新文档入场规则第 1 条」在「PR 报告存档」登记本报告（`test_pr_report_discipline.py` 强制）。 |

### 未改动（看起来相关但故意没动）

- `pet/music/now_playing.py`：采样层的新鲜度闸门与锚点逻辑与本判据正交，本形状采样层本来就
  判不出来（时间戳是新鲜的），改它只会制造第二份真值。
- `pet/context_menus/shared.py`（「歌词对齐」菜单项）：它每拍现读 `align_available()`，
  降级后自动亮起，无需接线。
- 五个骨架行预算文件（`app.py` / `modern_settings_dialog.py` / `overlay_shell.py` /
  `chat/widgets.py` / `assistant/panel.py`）：本批一行未碰。
- 新增播放器 / 插件化取词：按任务要求不在本批。

## 三、实现要点

### 3.1 判据（真值表）

`LyricTracker` 维护一个观测窗口：`_advance_since`（最近一次"位置确实移动了"的时刻）与
`_advance_from`（那一刻的上报值）。每来一拍上报值：

| 播放中 3 秒窗口内的上报净移动 | 判定 | 现实形状 |
|---|---|---|
| ≥ 50 ms | 活 → 重开窗口、恢复信任 | 0.5x（1.5 s）、1x（3 s）、2x（6 s）、seek（回退也算移动）、冻结很久后回魂的第一拍 |
| < 50 ms（含 0） | 冻结 → 本地时钟接着走 + 撤销"有真值" | 精确冻结（#338 汽水音乐）、µs/ms 抖动冻结（本批） |
| 暂停（`_paused`） | 不判 | 时间轴本来就该冻着 |
| 无采样（`reported is None`） | 不判、不写观测字段 | 菜单刷新 / `nudge` / `_refresh_lyric_now` |

判定顺序（`_reported_value_frozen`）：`暂停 → 净移动 ≥ 带宽（重开窗口）→ _resume_hold →
窗口为空（重开）→ 窗口满 3 秒`。顺序本身是语义：**`_resume_hold` 必须在"窗口为空"之前**，
否则暂停恢复后的第一拍会先重开窗口、把死值当真值收下（P2-1 退化）。

### 3.2 阈值为什么是 50 ms（而不是比值）

- **抖动一侧**：实机形态是微秒~毫秒级（复现取 ≤4 ms 往复）。50 ms 是毫秒档的十几倍；
  窗口内的累计抖动也要攒够这个带宽才会被当成"动了"。
- **合法播放一侧**：1 Hz 采样下，0.5x 慢放在 3 秒窗口里也有 1.5 秒净移动 = 50 ms 的 30 倍；
  1x / 2x 分别是 3 秒 / 6 秒，更远。
- **为什么不用「推进量 / 窗口长度」的比例**：比例判据在"冻结很久后播放器回魂"时退不回来
  ——窗口越长，恢复信任需要的追赶时间越长（冻结 5 分钟后按 25% 比例要追 100 秒），
  而绝对下限配合"净移动够带宽就重开窗口"能在**回魂的第一拍**恢复信任。绝对下限的另一面
  是它对慢放更宽容：只要位置在动（每拍 ≥ 带宽），多慢都算活。
- **拒绝的备选**：「按相邻两拍差值判」会在 0.1 秒量化的数据源上误判，也会让"每拍 +20 ms
  的慢爬"（累计确实在走）被判冻结；本批用**窗口累计**，那条慢爬用例是绿的。

### 3.3 一次性补偿与误差边界

首次判出冻结时把本地时钟起点挪到 `_advance_since`（否则判冻结花掉的 3 秒会凭空蒸发，
整首歌永久晚 3 秒）。起点值取这一拍的上报值——窗口内净移动本来就小于一个带宽，
所以补偿误差 **≤ 50 ms**，远小于歌词行距（实机 ≥ 2 s）。补偿只做一次
（`_freeze_settled`）且用户锚点优先（`_anchor_by_user`）。

## 四、性能分析

**方法（可复现）**：`PYTHONPATH=. python .scratch/lyric-jitter-freeze/perf.py`
（探针脚本在 `.scratch/`（`.gitignore` 已忽略），对照实现是把修复前的
`position` / `_value_changed` / `_reported_value_frozen` 三个方法体**逐字复制**进一个子类，
其余状态与输入流完全一致；N = 200 000 次调用，5 轮 A/B 交替取中位）。
环境：Windows 11（10.0.26300）/ Python 3.13.7 / AMD64。

| 输入形状 | 旧判据（µs/call） | 新判据（µs/call） | 差值 | 归属 |
|---|---:|---:|---:|---|
| 1x 正常推进 | 0.319 / 0.321 | 0.354 / 0.354 | **+0.033 ~ +0.035** | 热路径（每拍 1 次） |
| 毫秒抖动死值 | 0.313 / 0.315 | 0.369 / 0.373 | **+0.056 ~ +0.058** | 新增覆盖的路径 |
| 精确冻结（#338 原形状） | 0.497 / 0.505 | 0.365 / 0.366 | **−0.132 ~ −0.138** | 降级路径（更快） |

（表内是两次独立运行的结果；另有一次运行踩在本机 CPU 高负载上，绝对值为 0.85 / 1.03 µs，
但方向与量级一致：1x **+0.024**、抖动 **+0.019**、精确冻结 **−0.159**。绝对值随机器浮动，
**只看差值**。）

**结论**：

1. **稳态开销**：`LyricTracker.position(reported=...)` 每拍只跑一次（1 Hz），增量
   ≤ 0.06 µs ⇒ 每秒 **≤ 0.06 µs**、每小时 **≤ 0.22 ms**。精确冻结路径反而少了一次重复
   判据计算（旧实现 `_value_changed()` 在 `position()` 与 `_reported_value_frozen()` 里
   各算一遍）。
2. **新增路径成本与触发频率**：新增的只有一次 `abs()` + 一次比较（净移动判据）与
   "重开窗口"时的一次属性赋值；触发频率 = 每拍 1 次（含抖动态与冻结态）。
3. **系统调用 / 网络 / 磁盘 / 线程**：新增 **0**。判据是纯算术，不读配置、不 `stat`、
   不起线程、不加定时器（轮询仍是既有 `POLL_MS = 1000` 的那一个 `QTimer`）。
4. **内存 / 缓存**：新增一个实例字段（`_advance_from`，float），`_unchanged_since` 改名为
   `_advance_since` 不新增对象；无缓存、无表、无新模块级常量容器（只多一个 float 常量）。

## 五、实机运行记录

本机是**真实环境**（Windows 11 桌面，非 CI），但本缺陷的现场**无法在本机复现**，排查证据：

```
$ python -c "from pet.music import now_playing as np; print(np.get_now_playing())"
playback = None

$ python -c "... m = await cls.request_async(); print(len(m.get_sessions()))"
SMTC 会话数 = 0
```

- **没有可观测的媒体会话**：`tasklist` 里只有 Edge / WebView2（无媒体会话），SMTC 会话数 0
  ⇒ 无法从真实播放器取到 `Position` / `LastUpdatedTime`。这与 #338 报告登记的情况一致。
- **即使有会话也诱导不出该形状**：缺陷条件是"播放器每拍重盖时间戳、`Position` 抖动 µs~ms"，
  这是播放器内部行为，进程外无法触发（不能也不该改别人的时间线）。
- 因此**证据形态是"逐字段复刻 + 走同一生产入口"**：`tests/test_lyric_jitter_freeze.py::
  test_restamped_jittering_session_is_frozen_end_to_end` 用假 SMTC 会话（`_Session`
  形状同 #338/#417 用例）经 `now_playing._read_async → _extrapolate →
  _drop_frozen_position` 产出 `Playback`，再喂给控制器的真入口 `_on_playback_ready`，
  断言气泡最终停在「第6句」、`align_available()` 为 True、提示恰好一条。
- **用户可见行为**：本机**没有跑** `python -m pet`（任务明确禁止：主线独占、不许碰真实部署与
  APPDATA），所以"真机上气泡开始逐句滚动"这一步**未验证**，只有上面那条端到端替身链路。
- **边界与失败路径的实机观察**：同样只能在替身链路上（`seek` 回退 / 暂停 / 切歌 / 0.5x~2x
  全部有用例），真机未观察。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/music/lyric_controller.py tests/test_lyric_jitter_freeze.py` | `All checks passed!` |
| 先红 | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_lyric_jitter_freeze.py -q`（改实现前） | **7 failed / 7 passed**；主症状行：`30 拍后歌词仍停在第一句：['我在唱《情歌》', '第0句', '第0句', …]` |
| 后绿 | 同上（改实现后） | **15 passed** |
| 消融（换回旧判据） | `QT_QPA_PLATFORM=offscreen PYTHONPATH=. python .scratch/lyric-jitter-freeze/ablation.py` | 4 条缺陷用例 **RED**（ms 抖动 / µs 抖动 / 抖动下对齐 / 端到端假会话），3 条对照 **green**（1x / 2x / seek）——证明断言能区分新旧实现，且对照组不是"怎么都会绿" |
| 双冻结与 #417 专项 | `pytest -q tests/test_music_position_gate.py tests/test_lyric_resync_freeze.py tests/test_lyric_jitter_freeze.py` | **48 passed** |
| 歌词/取词族 | `pytest -q tests/test_music_lyric.py tests/test_lyric_quality.py tests/test_lyric_sources.py tests/test_lyric_agent_priority.py` | **195 passed** |
| now_playing / 音乐族 | `pytest -q tests/test_now_playing_session.py tests/test_now_playing_session_probe.py tests/test_now_playing_media_type.py tests/test_music_detect.py tests/test_music_title.py tests/test_music_player_cache.py tests/test_music_player_detect_refresh.py tests/test_music_player_settings.py tests/test_music_sing_grace.py tests/test_music_sing_timer.py tests/test_music_peak_probe.py tests/test_overlay_music_sing.py tests/test_issue_376_music_platform_gate.py` | **266 passed** |
| 受影响专项复跑 3 遍 | 同上四文件连跑 3 次 | **198 passed × 3**（无抖动） |
| 模块开关 / 菜单 / 配置 / 台词语音 | `pytest -q tests/test_feature_modules_gating.py -k lyric`、`tests/test_menu_layout.py -k "lyric or music"`、`tests/test_config_schema.py -k "lead or lyric or music"`、`tests/test_chat_reply_voice.py` | **2 / 2 / 11 / 10 passed** |
| 全量 pytest | — | **未跑**（任务明确禁止：主线独占） |
| 构建 | — | **未跑**（同上） |

**断言有效性**：新增 15 条里 4 条在旧实现上红、3 条对照与新实现无关（两版都绿）；
既有用例**删除 0 条、改写 0 条断言**（只改了两处 docstring 里的字段名）。

## 七、已知限制与后续

1. **极端抖动频率**：若某播放器的抖动幅度本身就接近 50 ms（不是 µs~ms 档），窗口累计会随机
   跨过带宽而被当成"动了"，表现为"冻结 ↔ 信任"来回摆动（歌词仍按估算在走，对齐菜单会闪）。
   概率极低（实机档位差一个数量级以上）；真出现时把 `REPORTED_ADVANCE_FLOOR_SECONDS` 提高
   一档即可，代价是慢放余量变小。
2. **曲尾钳位**：`playing=True` 但位置钉在 `duration`（某些播放器播完后状态不改）仍会在 3 秒后
   被判冻结并提示一次——与修复前逐字相等判据的行为**完全一致**，本批没有改变它。
3. **绝对下限对"每拍 < 50 ms 的慢爬"宽容**：每拍 +20 ms（4% 实时）会被判"活"。这是刻意的取舍
   （见 §3.2），实机不存在这种速率。
4. **真机未验证**（§五）：需要一台装着这类播放器、真在播放的机器复跑一次观察。

## 八、风险与回滚

- **影响面**：只有 `LyricTracker` 的冻结判据；控制器其余分支、采样层、取词链、菜单、设置页
  一字未改。没有新增配置键、没有迁移、没有落盘格式变化。
- **误判后果有界**：即使判错成冻结，行为也只是"改本地时钟 + 每曲一次提示"，用户仍可手动对齐；
  播放器真推进时**同一拍**恢复信任（`_start_advance_window`）。
- **回滚**：`git revert` 本批即可；无残留状态（纯内存字段，进程重启即无）。回滚后本缺陷复活
  （抖动形状再次停第一句）。

## 复核补记（2026-11-01，DS 专项复核）

判据本身复核通过（逐条真值表 + 暂停/恢复 + seek + 切歌 + 冻结下对齐，均无缺陷），开销独立
复测为 **整条机制 ≤0.21 µs/拍**（1 Hz ⇒ 每 1000 秒 0.2 ms），见
[`PR-REPORT-LYRIC-PLAYBACK-RATE-2026-11-01.md`](PR-REPORT-LYRIC-PLAYBACK-RATE-2026-11-01.md) §四。

**但 §一「覆盖抖动冻结」的覆盖带宽要收窄一句**：本报告的判据只覆盖"**时间戳年龄稳定**"的
重盖形态。真实采样里年龄不是恒定的（1 Hz 轮询与播放器推送无相位关系），死值经外推会变成
幅度≈推送间隔的锯齿，一动就过 50 ms ⇒ 冻结仍不成立，症状与 #338 同形。该边界已由
[`../tests/test_lyric_restamp_age_boundary.py`](../tests/test_lyric_restamp_age_boundary.py) 钉住
（一条钉"年龄抖 3~4 ms 仍判得出"，一条钉"锯齿 ≥50 ms 判不出来"），修法（把播放器写下的原始
position 一并交给 tracker 判定）与不修的理由写在上述报告的 §七.1。
