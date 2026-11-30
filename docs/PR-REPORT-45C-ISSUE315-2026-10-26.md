# PR 报告 · 45C-ISSUE315 · 默认音频设备切换后音效跟随（issue #315）

> **基线**：`f999d77a`（本地 main，比 `origin/main` 领先 296 个提交）
> **分支**：工作树 `D:/dsh-pet-wt-main` **未提交**（在途改动约 3000 行，混在其中）
> **日期**：2026-10-26
> **范围**：3 个文件（实现 2、测试 1）
> **关联**：[issue #315](https://github.com/MerZlin/dsh-pet-indesktop/issues/315)、
> 定位建议见 [`ISSUE-TRIAGE-2026-10-25.md`](ISSUE-TRIAGE-2026-10-25.md) §6 B-1

## 一、核心特性

用户把 Windows 默认播放设备从扬声器切到蓝牙耳机（或插拔耳机）后，桌宠的点击音、
碰撞音、动作音、TTS 缓存台词、报时**必须**跟着从新设备出声，不需要重启进程。

### 根因裁定（任务要求先判定再修）

**结论：不是「进程内混音器绑死了旧设备」，而是「默认设备 ID 从来没有被重新解析」**，
且是两层各自"解析一次就再也不看"：

| 层 | 绑定方式 | 证据 |
|---|---|---|
| winmm `waveOut` 句柄池 | `waveOutOpen(..., WAVE_MAPPER, ...)` 在打开那一刻由 wdmaud 解析成具体端点，句柄此后绑死在那台设备上；设备变化不会迁移既有句柄 | `pet/sound_winmm.py:430`（`WAVE_MAPPER` 传入点）；全仓 `grep -rn "IMMNotificationClient\|OnDefaultDeviceChanged\|RegisterEndpointNotificationCallback" pet/` → **无命中** |
| Qt 语音通道 | `QAudioOutput` 在**构造那一刻**解析默认设备（`QAudioOutput()` 无参即取 `QMediaDevices::defaultAudioOutput()`），之后不跟随 | `pet/voice/chime_service.py:1453-1455`（`QMediaPlayer()`/`QAudioOutput()` 只建一次、长期持有） |

进程内**没有**混音器/重采样层：`pet/sound_winmm.py` 把 PCM16 直接 `waveOutWrite` 给
设备，Qt 侧是 `QMediaPlayer → QAudioOutput → WASAPI`，两层都直连系统默认端点，不存在
"混音器自己挑了一台设备"的结构。

### 真正的复发点：已在 HEAD 的"跟随"逻辑在热路径上是死代码

HEAD（`19800293`，2026-10-21）已经写好了 `_default_render_device_id()` +
`_follow_default_device()`（`pet/sound_winmm.py:87`、`:542`），但**只挂在 `play()` 上**。
上层 `ClickSoundPool.play_with_winmm()` 的 PCM16 热路径（"绝大多数情况"）直通
`pool.play_clip()`（`pet/click_sound.py:133`），而 `play_clip()` 不做对账——于是点击音、
碰撞音、动作音**一次都没查过默认设备**。

复现证据（新用例的红色现场，实测 `_default_render_device_id` 调用次数 **0**）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_sound_default_device_315.py -p no:cacheprovider -q
>       assert devices.reads >= 1, "起播前必须对账当前默认端点"
E       AssertionError: 起播前必须对账当前默认端点
E       assert 0 >= 1
>       assert api.closed == [h for (h, _c, _r) in handles_a], "切设备后旧端点上的句柄必须全部关闭"
E       assert [] == [1]
```

`pet/voice/chime_service.py` 那条通道则是另一处独立缺陷：语音通道全程复用一个
`QAudioOutput`，即使 winmm 侧修好，TTS 台词/报时仍会从旧设备出声。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 点击/碰撞/动作音跟随默认设备 | 对账点下沉到 `play_clip()`——所有发声的唯一漏斗（`play()` 也汇流到这里） |
| 2 | TTS/报时/自言自语跟随默认设备 | 语音通道两个起播出口（`_play_and_bubble`/`_play_only`）起播前比一次 `QAudioOutput.device()` 与 `QMediaDevices.defaultAudioOutput()` |
| 3 | 预热期句柄也记账 | `warm()` 入口先对一次账，堵住"会话内第一次切设备漏迁移"的洞 |
| 4 | 零常驻 | 不打 `IMMNotificationClient`、不起线程、不起定时器（红线） |

**红线 / 不变量**

- 不许为盯设备变化新起常驻线程/轮询定时器（8 宠场景）；
- 查询失败（COM 失败、非 Windows、Qt 不可用）**绝不能**影响播放：一律"让路"，宁可
  留旧设备出声也不能没声；
- 端点没变时**零**新增 `waveOutOpen` / `waveOutClose` / `QAudioOutput.setDevice`
  （"每次播放都重开"不是修法，见 `test_steady_state_*`）；
- 不新增第三方依赖（全部 ctypes / 已有 QtMultimedia）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/sound_winmm.py` | +27 / −4 | ① `play_clip()` 入口加 `self._follow_default_device()`（`:605`）——它才是所有发声的唯一漏斗，`play()` 只是从它前面过一道；② `play()` 的重复对账删掉（`:588`）；③ `warm()` 入口先对账（`:669`），让预热开的句柄也进记账，否则"会话内第一次切设备"永远不知道旧句柄绑在哪；④ `_follow_default_device()` 增加"端点未知但已有句柄"分支（`:556-563`）：此时无法证明既有句柄跟当前默认端点一致，**一次性**作废重建，之后稳态零新增 |
| `pet/voice/chime_service.py` | +52 / −0 | ① 新增模块级 `_default_output_device()`（`:267`，返回 `QMediaDevices.defaultAudioOutput()`，失败返回 `None`，是测试注入设备替身的替换点）；② 新增 `VoiceChimeService._sync_output_device()`（`:1466`）：比 `_audio_out.device().id()` 与当前默认设备 id，不同才 `setDevice()`，三条"让路"（读不到默认设备 / 输出对象报不出设备 / 设定抛异常）都不影响播放；③ 两个起播出口各加一行调用（`:1258` 报时朗读、`:1286` 外部播报/点击自言本地播报） |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_sound_default_device_315.py` | 新增 445 行 | 11 条用例，两组：winmm 热路径（真实产品路由 `click_sound.play_sound`、池层 `play_clip`、稳态零重开、限频、查询失败让路、预热记账、端点未知的一次性迁移）与语音通道（对账迁移、查询失败让路、两个起播出口都挂上） |

### 未改动（故意，避免评审误判为漏改）

| 文件 | 为什么不动 |
|---|---|
| `pet/click_sound.py` | PCM16 热路径改走 `play_clip()` 后自动获得对账，无需改动。该文件的 Qt 兜底池（`_qt_player_pool`，`:289-291` 创建、`:303` 复用）**仍**绑旧设备——见 §七 已知限制 1 |
| `pet/action_sound.py` / `pet/action_sound_wiring.py` | 所有发声都汇流到 `click_sound.play_sound`（`pet/action_sound.py:368`），随 1 号改动一起被覆盖 |
| `pet/tts/*`、`pet/chat/*`、`pet/assistant/*` | 任务禁区，且不持有音频输出对象 |

## 三、实现要点

**对账点选在 `play_clip()` 而不是 `play()`**：`ClickSoundPool` 有两条直通
`play_clip()` 的路径（PCM16 wav 与"写盘失败也别丢这一声"的兜底，
`pet/click_sound.py:133`、`:142`），而 PCM16 正是点击音的绝大多数。把对账放在
`play()` 上等于对热路径无效——这正是 HEAD 上的实际状态。

**为什么是"起播前对账"而不是订阅设备变化**：订阅 `IMMNotificationClient` 要自建
COM 接口 vtable + 把回调 marshal 回 GUI 线程（回调来自系统线程，而 `waveOut` 句柄与
`QMediaPlayer` 都只许 GUI 线程碰）。8 宠场景下这是常驻风险，收益只有"快 0–2 秒"。
起播前对一次 id 是零常驻，实测成本见 §四。

**限频（沿用 HEAD 的 `_DEVICE_CHECK_INTERVAL_S = 2.0`，`pet/sound_winmm.py:138`）**
不是拍脑袋：完整查询实测 6.5ms（见 §四），每次播放都查会在连点时把 GUI 线程按
6.5ms×N 阻塞，不可接受。稳态下每次起播只付一次 `time.monotonic()` + 比较
（实测 0.12µs）；窗口过期后的那一次才付 6.5ms。切默认设备是分钟级的人工动作，
2 秒的跟随延迟优于每声 6.5ms 的卡顿。

**"端点未知"分支**：`_default_render_device_id()` 返回 `None`（COM 失败/非 Windows）
时绝不能清池（那会让"读不到"变成"没声"）。但反过来，"当时读不到、后来读到了"的
路径上，既有句柄的开设备时刻无人记录，无法证明它们跟当前默认端点一致——此时
**一次性**清池重建（真机实测：一次 94ms，含 1 次 `waveOutOpen` ≈87ms），之后
`_device_id` 有值即进入稳态。这条分支只在"打开设备时读不到端点"这种病理路径上付一次。

**语音通道不动限频**：`QMediaDevices.defaultAudioOutput()` 是 Qt 进程内缓存设备表的
读取（实测 4.71µs，不是系统调用），所以每次起播比一次 id 完全付得起（整函数 7.42µs）。

## 四、性能分析

**方法**：真机 Windows 10 22H2 / Python 3.13 / PySide6 6.11.2 / `QT_QPA_PLATFORM=offscreen`；
`timeit.repeat(number=N, repeat=5~7)` 取中位。探针为仓库外临时脚本
（`%TEMP%\probe-315-real.py`、`probe-315-qt.py`、`bench-315c.py`），关键命令内联在下方
以便复测。

**① 判据在每次播放时的实测耗时（任务要求的那条数字）**

| 场景 | 实测 | 归属 |
|---|---:|---|
| winmm 稳态（限频窗口内，每次起播都走） | **中位 0.12 µs**（min 0.12 / max 0.12，n=200000×5） | 热路径新增 |
| winmm 完整查询（窗口过期后，≤1 次/2s 且仅在播放时） | **中位 6.51 ms**（min 6.38 / max 7.04，n=100×7） | 热路径新增 |
| 语音通道对账（每次起播一次，真实 `QAudioOutput` + 真机默认设备） | **中位 7.42 µs**（min 7.37 / max 7.56，n=20000×5） | 热路径新增 |

拆分（同机同法）：`CoCreateInstance(IMMDeviceEnumerator)` **4.07 µs**，
`GetDefaultAudioEndpoint(eRender,eConsole)` **6.57 ms**（成本全在这一句），
`QMediaDevices.defaultAudioOutput()` **4.71 µs**，`device().id()` **0.98 µs**。
COM 未初始化线程上每次调用还要自己 `CoInitializeEx(MTA)`/`CoUninitialize`：
**11.19 ms**（Qt GUI 线程是 STA，走的是 `RPC_E_CHANGED_MODE` 分支 ≈7.3ms，两种情况都已实测）。

复测命令（仓库外脚本的核心，`python` 直接跑）：

```bat
python -c "import sys,timeit,statistics;sys.path.insert(0,r'D:/dsh-pet-wt-main');from pet import sound_winmm as sm;print(sm._default_render_device_id());print(statistics.median(s/t*1e6 for s in timeit.repeat(sm._default_render_device_id,number=100,repeat=7) for t in [100]),'us/call')"
```

**② 稳态开销有没有变化**

- 端点不变：**零**新增 `waveOutOpen`/`waveOutClose`/`setDevice`（用例
  `test_steady_state_reuses_handles_and_reads_device_once_per_play` 断言句柄集合与
  `api.closed` 全程为空）；每声只多 0.12µs。
- 设备切换：一次 94.14ms（真机，含 1 次 6.8ms 查询 + 1 次 `waveOutOpen` 87ms，
  首次点击本来也要付这笔开设备的钱）。

**③ 有没有引入新的系统调用 / 网络 / 磁盘 / 线程**

| 项 | 结论 |
|---|---|
| 线程 | **0** 新增（无 `threading`、无 `QThread`、无定时器；对账复用既有起播调用点） |
| 网络 | 0 |
| 磁盘 | 0（新增路径不读盘；`read_pcm16` 解析缓存未改） |
| 系统调用 | 稳态 0；仅在限频窗口过期后的那一次发声前，多一次跨进程 COM 往返（`audiosrv`）。修复前该查询**从未发生**（红用例 `devices.reads == 0`）。语音通道每次起播读的是 Qt 进程内缓存的设备表，不上系统调用；只有设备真的变了才 `setDevice()`（触发 sink 重建，发生在起播前，时机本就安全） |
| 内存 | winmm 侧无新增长生命周期对象；`chime_service` 只在函数内取一次 `QAudioDevice` 值，随作用域释放 |

**④ 为什么不"每次播放都查"**

每声 6.5ms × 密集碰撞 5 声/秒 = 32.5ms/秒（≈2% GUI 线程，且是成块的 6.5ms 卡顿，
60fps 只有 16.7ms/帧）。所以保留 2s 限频：稳态 0.12µs/声，最坏 6.5ms/2s。

## 五、实机运行记录

**本机**：Windows 10 22H2、默认输出「扬声器 (Creative Pebble Pro)」（USB），
6 台 waveOut 设备。

### 1) 根因前提的现场复现（真机，非 mock）

```
$ python %TEMP%\probe-315-real.py
winmm 后端: 可用
MMDevice 当前默认渲染端点: {0.0.0.00000000}.{88d475ff-b05b-4f57-8a35-5be9d96a047b}
1) 预热 + 首次播放
   warm 打开句柄数: 4  记录了端点: True
   首批句柄: [1298508102992, 1298507817392, 1298507814320, 1298507816880]
   play_clip -> True
   对账读端点次数: 1 （限频窗口内应为 1）
2) 模拟默认设备切换到 {SIMULATED-NEW-ENDPOINT}
   play_clip -> True   含一次完整端点查询和解，总耗时 94.14ms
   旧句柄已关闭: True
   新句柄: [1298508101072]
   记账端点 == 真实默认端点: True
3) 稳态：端点不变时每次播放的对账耗时
   限频短路: 中位 0.13µs  min 0.12µs
   完整查询+比较: 中位 6797.75µs
收口完成（句柄全部关闭）
```

探针用**真实** `WinmmApi` + 真实默认端点，写**全零 PCM**（真的进设备，但无声），
在 seam 上改记账端点来模拟"用户切设备"——**没有**改用户的系统音频设置。

`waveOutGetID()` 对 mapper 打开的句柄回的是 `4294967295 (WAVE_MAPPER)`（见上：绑定设备栏
全为 `Microsoft 声音映射器`），所以**句柄层看不出**它落在哪台物理设备上——这也是为
什么本修复的判据只能是"端点 ID 变了就重开"，而不是"读句柄问它绑在哪"。同一探针证明：
重开后的新句柄是从真实默认端点重新解析出来的（记账 id 与 `GetDefaultAudioEndpoint`
一致）。

### 2) 语音通道的现场证据（真实 `QAudioOutput` + 真机设备）

```
$ QT_QPA_PLATFORM=offscreen python %TEMP%\probe-315-qt.py
默认输出设备: 扬声器 (Creative Pebble Pro)
isNull: False
端点不变时 setDevice 次数: 1 （应为 0）   # 这次是我们自己手工 setDevice 初始化的，_sync 没加
可见输出设备: ['扬声器 (Misiom-Gaming Center)', '扬声器 (Creative Pebble Pro)', '耳机 (ROG DELTA II (2.4GHz))', ...]
已指回当前默认: True
_sync_output_device（稳态）: 中位 7.42µs min 7.37µs max 7.56µs

# 反向验证：先人为把输出指到非默认设备，再对账
起始(非默认): 扬声器 (Misiom-Gaming Center)
对账后: 扬声器 (Creative Pebble Pro)  == 默认: True
默认已就位时 setDevice 次数: 1 (只算手工那一次；两次对账零新增)
```

### 3) 用户可见行为 / 无法自动验证的部分

- **"切蓝牙耳机后声音跟着走"这条端到端行为，本次没有真人手切验证**。原因：切换系统
  默认设备只能由人在「设置 → 系统 → 声音」里操作（程序化切换要走未公开的
  `IPolicyConfig::SetDefaultEndpoint`，一旦失败会把用户的默认设备留在错误状态，属越界
  破坏性操作，本任务禁止）。替代证据是上两条：句柄池在端点 ID 变化时真的关旧开新
  （真机）、`QAudioOutput` 真的被指回当前默认设备（真机，反向也能指回来）。
- 需要主线/发布侧补的一次人工确认：装包 → 起桌宠 → 点一下出声 → 切到蓝牙耳机 →
  再点一下，确认从耳机出声。这条我没做，**不许当成已验证**。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests tools` | `All checks passed!` |
| 新用例（先红后绿） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_sound_default_device_315.py -p no:cacheprovider -q` | 红：`10 failed, 1 passed`（`assert 0 >= 1` / `assert [] == [1]` / `_default_output_device` 不存在）→ 绿：`11 passed in 1.51s` |
| 受影响族 | `pytest tests/test_winmm_sound.py tests/test_click_sound.py tests/test_voice_chime_service.py tests/test_voice_chime.py tests/test_voice_chime_mimo.py tests/test_self_talk_voice_precache.py tests/test_chat_reply_voice.py tests/test_action_sound.py tests/test_action_sound_host_wiring.py tests/test_click_self_talk_speech.py tests/test_sprite_sound.py tests/test_config_sound.py`（均 `-p no:cacheprovider`、`QT_QPA_PLATFORM=offscreen`） | `514 passed, 1 skipped in 22.91s` |
| 架构红线 | `pytest tests/test_architecture.py` | `21 passed`（含 `test_c_line_structural_line_budgets`；四个骨架文件本次未改：`app.py` 4964/4988、`modern_settings_dialog.py` 2687/2690、`overlay_shell.py` 6781/6784、`chat/widgets.py` 2568/2787） |
| 交付纪律 | `pytest tests/test_pr_report_discipline.py` | `7 failed, 328 passed`——**全部**是 `test_report_is_registered_in_index`（45C 批次 7 份报告都还没在 `docs/INDEX.md` 登记）。本任务明确要求「不要动 `docs/INDEX.md`，主线统一登记」，故留红待主线收口；三章节校验（`test_report_has_three_evidence_sections`）本身通过 |
| 全量 | **未跑**（任务明确要求交给主线收口） | — |

**先红后绿的红/绿对照**（同一份测试文件、同一批断言，未放宽任何一条）：

- 红（产品改动之前）：`test_click_play_sound_uses_current_default_device` 断言
  `devices.reads >= 1` 得 `0`——热路径连一次都没查；`test_play_clip_reopens_on_default_device_change`
  断言 `api.closed == [1]` 得 `[]`——切设备后旧句柄一个都没关；
  `test_warm_records_endpoint_so_later_switch_reopens` 断言预热句柄被作废得 `[] == [1,2,3,4]`；
  语音通道三条 `AttributeError: ... has no attribute '_default_output_device'`。
- 绿（改动之后）：11 条全过。

## 七、已知限制与后续

1. **`ClickSoundPool` 的 Qt 兜底池仍绑旧设备**（`pet/click_sound.py:289-291` 建、
   `:303` 复用）：该池只在"winmm 用不了"或"首次播放尚未转码的压缩音效"时被创建
   （`pet/click_sound.py:416-443` 说明 winmm 可用时只预热 winmm）。所以残留影响是
   "切设备后第一次播一个从没播过的压缩音效"这一声可能走旧设备，之后转码缓存命中即回
   winmm。修它需要在第二个模块里复制同一套对账 helper（不能新建公共模块——本任务只
   允许改点名文件），故留给主线决定；触发条件是 issue 里再出现"首次点击的 mp3 不跟随"。
2. **`QSoundEffect` 路径未覆盖**：仅当 winmm 不可用（`waveOutOpen` 失败、非 Windows）
   时才走（`pet/click_sound.py:504-507`），且非 Windows 没有 WASAPI 默认设备概念。
3. **跟随延迟最坏 2 秒**（限频窗口）。若把窗口降到 0（每次播放都查），GUI 线程要付
   6.5ms×声数，实测数字见 §四④，不采用。
4. **`IMMNotificationClient` 未采用**：可以做到"切换瞬间就跟随"，但要有常驻 COM 回调 +
   跨线程 marshal（回调不是 GUI 线程，而 `waveOut` 句柄与 `QMediaPlayer` 都只许 GUI 线程碰），
   换来的是"快 0–2s"。若后续产品确实要求瞬时跟随，这条是唯一路径，届时应按
   "常驻成本实测（回调频率、marshal 延迟、每宠一份的叠加成本）"立项，而不是在本修复里塞。

## 八、风险与回滚

- **影响面**：所有发声路径（点击/碰撞/动作/语音）。切设备时才重开设备；端点不变时
  零新增操作（用例断言句柄集合不变）。
- **最坏情况**：`_default_render_device_id()` 在异常机器上变慢（本机 6.5ms）→ 每 2s
  一次 6.5ms。旋钮是 `_DEVICE_CHECK_INTERVAL_S`（`pet/sound_winmm.py:138`）。
- **语音通道风险**：`setDevice()` 会重建 sink。只在"确已不同"时调，且发生在
  `setSource()` 之前、通道空闲时（调用方已判 `_channel_idle`）；三条让路分支保证
  设定失败不会让这一段没声。
- **配置迁移**：无新增 config 键、无落盘数据结构变化。
- **回滚**：`git revert` 即可，无残留状态（已开句柄随进程退出关闭；无持久化数据）。
- **依赖**：无新增第三方依赖（`ctypes` + 已有 QtMultimedia；`_default_output_device()`
  的 import 在函数内，保持模块顶层不 import Qt 的既有约束，`test_architecture.py` 绿）。
