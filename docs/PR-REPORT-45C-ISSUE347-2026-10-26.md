# PR 报告：周期自言自语气泡也朗读（issue #347）

> **基线**：`f999d77a`　**日期**：2026-10-26　**工作树**：`D:/dsh-pet-wt-main`（改动留在工作树，未提交）
> **分支**：无（同工作树有约 3000 行在途改动，本轮不 commit / 不 checkout / 不 stash）
> **范围**：2 个实现文件 + 1 个新增测试文件（`+134 / −3` 属本任务；`pet/overlay_shell.py` 的其余差异是在途工作，见 §二）
> **关联**：issue #347、[`ISSUE-TRIAGE-2026-10-25.md`](ISSUE-TRIAGE-2026-10-25.md) 的 B-3、先例 [`PR-REPORT-CHAT-REPLY-VOICE-2026-10-20.md`](PR-REPORT-CHAT-REPLY-VOICE-2026-10-20.md)

## 一、核心特性

issue #347：v4.3.4 上「预缓存」与「点击朗读」两条底层链路都已通，**唯独周期气泡那条链路不调用播放**
（作者统计一段会话：5 条预缓存 + 11 条「点击自言自语」播放记录 + 周期气泡 0 条）。本改动把**周期自言自语**
这一拍接进同一条音频通道，并在四个场景下让路。

**接线的确切位置（问题：在哪个函数里接的线）**

周期链路只有两个到点入口，都在 `pet/overlay_shell.py`：

| 宿主 | 方法 | 改动 |
|---|---|---|
| 主 sprite | `OverlayShell._on_self_talk_timeout()`（`pet/overlay_shell.py:2578`） | `window_alerts.on_self_talk_timeout(self)` → `self_talk_voice.on_periodic_self_talk(self)` |
| 子 sprite | `_SpriteSelfTalkHost._on_timeout()`（`pet/overlay_shell.py:666`） | 同上 |

新入口 `pet/voice/self_talk.py::on_periodic_self_talk(host)` 只做两件事（气泡/定时器仍归 `window_alerts`）：

1. **进这一拍前**把 `host._last_self_talk_text` 置 `None`；
2. 调既有的 `window_alerts.on_self_talk_timeout(host)` 显示，然后把 `_last_self_talk_text`
   （= 这一拍**真正显示**的那句，图片气泡那里显式记 `None`）交给 `speak_periodic_self_talk(host, text)`。

朗读落点 = `host.on_self_talk_speak`（`pet/app.py:2280` 注入的 `AppShell.speak_self_talk`），
与点击朗读**同一个注入桥、同一条进程级通道、同一份预缓存查找**。

**为什么不会重复念（三条结构依据，不靠时序运气）**

1. **接线只挂在周期定时器到点这一个入口**。点击链路走 `window_alerts.show_click_self_talk`，
   它自己在显示后调 `speak_click_self_talk`，**不经过** `_on_self_talk_timeout`
   ⇒ 一次点击只由点击链路念一次（`test_click_speech_is_not_duplicated_by_the_periodic_wiring` 钉住）。
2. **一拍只念一次**，且文本来自这一拍自己写的 `_last_self_talk_text`。
3. **进这一拍前先清空 `_last_self_talk_text`**——这是"同一句话念两遍"的唯一现实入口：被挡下的一拍
   （审批气泡占用 / 飞行中 / 气泡门禁）不会改写它，不清空就会把上一句当成这一拍的新显示再念一遍
   （`test_blocked_tick_does_not_repeat_the_previous_sentence` 钉住）。

**四个让路判断（任务要求做出判断并写测试钉住）**

| 场景 | 判断 | 依据 | 钉住它的用例 |
|---|---|---|---|
| 免打扰（含全屏等效） | **让路**（只丢声音，气泡照出） | 周期气泡是**主动打扰型**播报，与报时/节日语音同口径；**不**沿用点击朗读的「交互应答豁免」（那是用户主动点出来的回应） | `test_periodic_tick_yields_in_quiet_mode`、`test_periodic_tick_speaks_again_after_quiet_ends` |
| 静音（`voice_chime_volume` = 0） | **让路** | 仓库既有口径「0 是合法用户值 = 静音」（`pet/sprite_sound.py:10`、`pet/action_sound.py:30`）；念了也听不见，还白占一次通道 | `test_periodic_tick_yields_when_voice_volume_is_zero` |
| 语音占用（报时/节日/回复朗读在播） | **让路且不排队** | 通道深度 1 且"新覆盖旧"；周期气泡错过一句好过排队堆三句（issue #347 作者建议） | `test_periodic_tick_yields_when_channel_is_busy`（含"忙两拍 → 空出来后只念一次"） |
| 点击朗读正在播 | **让路**（同一条通道忙） | 同一条 `channel_idle` 判据 ⇒ 结构上不可能叠音（单通道，不是两条流混音） | `test_periodic_tick_yields_while_click_speech_is_playing` |

**开关**：新键 `self_talk_periodic_speak`，**默认关**（周期 20–60 秒一次，默认开等于持续打扰——issue 作者
明确要求默认关）。刻意**不**复用点击朗读的 `self_talk_speak_enabled`：那一行文案是「点击台词朗读」，
跟着它开等于在没有开关的情况下给用户已选的交互加声音。

> **⚠️ 本 PR 单独合入时，周期链路仍不发声**：新键的默认值 / 归一 / 每宠登记 / 设置页行 / 落盘回写 /
> 通道判据登记**都在本轮允许编辑的文件之外**（任务只给了 `pet/voice/self_talk.py` +
> `pet/overlay_shell.py` 的自言自语段 + 新测试）。**主线必须落 §六 的 11 处改动**，
> 开关才可见、通道才不被设置保存收掉。读端已按「缺键 = 关」实现，主线补配置后**读端不需要再改**。

## 二、修改文件说明

`git diff --numstat`（工作树，HEAD=`f999d77a`）：

| 文件 | 增删 | 属本任务 | 改了什么 / 为什么 |
|---|---|---|---|
| `pet/voice/self_talk.py` | **+131 / −0** | 全部 | 三处 hunk：① 模块 docstring 补 6 行说明「周期气泡是预缓存的第二个消费者」；② 常量区 6 行（`PERIODIC_SETTING_KEY` / `VOLUME_KEY` / `DEFAULT_VOLUME`）；③ 文件末尾 119 行新节「周期气泡朗读」：`periodic_speak_enabled` / `_shell_of` / `_voice_muted` / `periodic_yield_reason` / `speak_periodic_self_talk` / `on_periodic_self_talk` |
| `pet/overlay_shell.py` | **+13 / −10** | **+4 / −3** | 我的三个 hunk：`@@ -148,0 +150 @@`（+1 行 `from .voice import self_talk as self_talk_voice`）、`@@ -666 +667 @@`（子宠宿主到点入口，1 行换 1 行）、`@@ -2578,2 +2579,2 @@`（主 sprite 到点入口，2 行换 2 行）。其余 `+9 / −7` 是**同工作树里别人的在途工作**（B-6 / issue #364 槽档案报错文案：`@@ -125 / -418 / -5229 / -5234 / -5236 / -5246 / -5249 / -5252` 那几段），本轮未碰 |
| `tests/test_self_talk_periodic_speak.py` | **+268**（新增） | 全部 | 13 条用例，见 §一 的表与 §四 |

**只碰过的 `pet/overlay_shell.py` hunk（全部列出）**

```
@@ -148,0 +150 @@ from .tick_driver import TickDriver
+from .voice import self_talk as self_talk_voice

@@ -666 +667 @@ class _SpriteSelfTalkHost:
-        window_alerts.on_self_talk_timeout(self)
+        self_talk_voice.on_periodic_self_talk(self)

@@ -2578,2 +2579,2 @@ class OverlayShell(...):
-        """周期定时器到点（``window_alerts.on_self_talk_timeout`` host 形转发）。"""
-        window_alerts.on_self_talk_timeout(self)
+        """周期定时器到点：显示后按闸门朗读同一句（``self_talk.on_periodic_self_talk``）。"""
+        self_talk_voice.on_periodic_self_talk(self)
```

**没有动**：`pet/chat/*`、`pet/assistant/*`、`pet/app.py`、`pet/action_sound*.py`、`pet/config.py`、
`pet/window_alerts.py`、`pet/window.py`、`pet/services/voice.py`、`pet/settings_*.py`、`docs/INDEX.md`
（`INDEX.md` 按任务指令由主线统一登记，见 §六 第 11 条）。

**边界情况**

- 空文本 / 纯空白 / `None`（图片气泡、配图未命中且文本池为空）→ 不进通道、不抛（`test_empty_text_is_not_sent_to_the_channel`）；
- 桥明确拒收（`speak_self_talk` 返回 `False`：语音模块未激活 / 通道建不起来）→ 只降级为「有气泡没声音」，气泡照出（`test_bridge_refusal_keeps_the_bubble`）；
- 语义上只认**显式 `False`** 为拒收（替身/桥返回 `None` 视为已转交）。

## 三、性能分析

**环境**：本机 Windows（Python 3.12 本项目 venv）、`logging.disable(CRITICAL)`（只量判据+分发 CPU，不含日志 IO）、
`time.perf_counter` 单次计时，`n=20000`，先做 50 次预热（首次调用会把 `action_sound_wiring` 惰性 import 进来，属一次性）。

| 路径 | n | 均值 | 中位 | p99 |
|---|---:|---:|---:|---:|
| `speak_periodic_self_talk`（开关开、可念，含一次桥调用） | 20000 | **6.13 µs** | 5.80 µs | 8.50 µs |
| `speak_periodic_self_talk`（通道忙 → 让路） | 20000 | **5.97 µs** | 5.80 µs | 7.60 µs |
| `speak_periodic_self_talk`（静音 → 让路，第二道闸前返回） | 20000 | **3.09 µs** | 3.00 µs | 4.10 µs |
| `speak_periodic_self_talk`（**默认：开关缺键**，一个 `cfg.get` 后返回） | 20000 | **1.22 µs** | 1.20 µs | 1.80 µs |
| `periodic_yield_reason`（三道闸全走完） | 20000 | **5.78 µs** | 5.30 µs | 8.20 µs |

**触发频率**：默认 `self_talk_min_interval=20.0` / `max_interval=60.0`（`pet/config.py:109-110`）
⇒ **每 20–60 秒一拍**，一拍最多一次判据 + 一次桥调用。折算稳态占用：
`6.13 µs / 20 s ≈ 0.00003 %`，`6.13 µs / 60 s ≈ 0.00001 %` 的单核时间。

**逐条回答纪律要求的四问**

- **稳态开销（默认配置，开关缺键）**：每拍 **1.22 µs**（一次 `cfg.get` + 一次 `host._last_self_talk_text = None`）。
  按 20 s 一拍折算 = 0.000006 % 单核时间。注意这条在**本轮交付后**是实际稳态——开关在设置页可见之前就是它。
- **新增路径成本与频率**：开关打开后，每拍在 GUI 线程多 `6.13 µs` 判据+分发；真正发声时另外付通道侧**既有**的
  `find_audio`（实测：缓存命中 **402.1 µs**、未命中 **151.1 µs**，n=2000，含目录 glob + `stat` + 读 12 字节 wav 头）
  与 `play_file`——这是点击朗读**同一份**代价，本轮没有新增一条查找/合成路径，只是多了一个调用者（≤ 1 次/20 s）。
- **有无新增系统调用 / 网络 / 磁盘 / 线程**：
  - **线程**：0。新代码不建线程；模块里唯一的 `threading.Thread` 是既有的预缓存线程（`pet/voice/self_talk.py:544`），未动。
  - **网络**：0。`urllib` 只出现在既有的合成路径（`:299/:305`），周期朗读优先播本地缓存文件；未命中时的在线合成是
    `AppShell.speak_self_talk` 既有行为，不是新路径。
  - **磁盘**：**没有新增读**。唯一读盘的是 `find_audio`（既有点击路径同一个函数、同一份缓存目录）；`periodic_yield_reason`
    三道闸全部只读内存对象（`cfg.get` / `quiet_mode` 进程级共享状态 / 宿主注入的通道只读桥），**没有任何 `stat`/`is_file`**。
  - **系统调用**：判据链路 0 次；发声时的 `stat`/`open` 属既有 `find_audio`。
- **内存**：无增长。新增的是 3 个模块级常量 + 2 个函数；不留缓存、不入队（让路即丢弃），闭包/引用一个都不持有。

**实测到的一个风险（如实登记，非本轮新增）**：`find_audio` 内部会 `from .. import tts`，冷 import 实测 **283.9 ms**。
若用户「开了周期朗读 + 关了台词预缓存 + 整个会话一次都没点过桌宠」，第一次周期朗读会在 **GUI 线程**付这 283.9 ms。
这与"第一次点击朗读"是同一条既有代价（预缓存开启时后台线程早已 import，实际多数用户不付）。本轮**不**为它新增预热
线程（那会是新职责 + 新线程）；建议主线在开关开启路径上顺手 `warm` 一次，或接受该一次性成本。

## 四、实机运行记录

**真实执行过的命令与输出摘要**（全部本机、`QT_QPA_PLATFORM=offscreen`、一律 `-p no:cacheprovider`）

1. **先红**（产品代码未改时，测试文件当时 11 条）：
   `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_self_talk_periodic_speak.py -p no:cacheprovider -q`
   → `6 failed, 5 passed in 2.73s`
   失败项全部是"周期气泡该出声却没出声"（`assert [] == ['自言自语台词']`），例如
   `test_periodic_tick_speaks_the_displayed_text`、`test_sprite_self_talk_host_speaks_on_its_own_tick`。
   当时通过的 5 条是**空绿**（"不出声"类断言在功能完全缺失时天然成立），实现后它们才真正起到钉住作用——如实登记。
2. **后绿**（实现后）：同命令 → `13 passed in 3.63s`
   （11 条原有 + 2 条实现后补的边界用例：空文本、桥拒收）。
3. **聚焦 + 相关族合并跑**（15 个文件）：
   `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_self_talk_periodic_speak.py tests/test_overlay_self_talk.py tests/test_click_self_talk_speech.py tests/test_self_talk_voice_precache.py tests/test_voice_chime_service.py tests/test_architecture.py tests/test_action_sound_host_wiring.py tests/test_flight_bubble_suppression.py tests/test_overlay_app_hosts.py tests/test_overlay_per_slot_settings.py tests/test_overlay_profile_reset.py tests/test_overlay_shell.py tests/test_proactive.py tests/test_app_services_coupling.py tests/test_feature_modules_gating.py -p no:cacheprovider -q`
   → **507 passed, 4 warnings in 79.06s**
4. **ruff**：`python -m ruff check pet tests tools` → `All checks passed!`
5. **骨架行数预算**：`python -m pytest tests/test_architecture.py -p no:cacheprovider -q -k "budgets or structural"` → `1 passed`。
   实测 `pet/overlay_shell.py` = **6784 行（= 预算 6784，余量 0）**；`pet/app.py` 4965（余量 23）、
   `modern_settings_dialog.py` 2687（余量 3）、`pet/chat/widgets.py` 2568（余量 219）、`pet/voice/self_talk.py` 690（无预算）。
   **本任务的净增是 +1 行（import）**：开工时该文件 6781 行，我改完 6782；交付时 6784 是因为同工作树里
   B-6(#364) 的在途改动在我工作期间又加了 2 行。**余量 0 是这次交付最需要主线注意的一条**（见 §六 末尾）。
6. **`tests/test_pr_report_discipline.py`**：本报告落盘前后各跑一次。
   - 落盘前 → `3 failed, 324 passed`（3 条失败都是「报告未在 `docs/INDEX.md` 登记」：`PR-REPORT-45C-ISSUE338/352/368-2026-10-26.md`，同批并行子任务的报告）；
   - 落盘后 → `4 failed, 325 passed`：**只多出一条同类失败** `test_report_is_registered_in_index[PR-REPORT-45C-ISSUE347-2026-10-26.md]`，
     三份证据章节那条断言（`test_report_has_three_evidence_sections[...ISSUE347...]`）**通过**。
   按任务指令我不动 `docs/INDEX.md`，主线登记后转绿（现成的一行见 §六 第 11 条）。这是**已知未绿项**，不是"没跑"。

**做不到 / 没有验的（不许沉默代替结论）**

- **没有验证"真的听见声音"**：本机测试全在 `QT_QPA_PLATFORM=offscreen` 下，不构造真实播放器、无音频设备、
  不联网合成。用例证明的是**「周期触发 → 请求到达注入桥（= 通道入口）」与「四个场景让路」**；
  桥之后（`AppShell.speak_self_talk` → `play_file`/`speak` → `QMediaPlayer`）的一半由既有
  `tests/test_click_self_talk_speech.py` / `tests/test_voice_chime_service.py` 覆盖，本轮未改那半边，
  也**不声称**端到端出声。
- **没有跑全量 pytest**（任务明确禁止裸跑，全量由主线收口）；只跑了上列 15 个文件 507 条。
- **没有跑 legacy 拓扑**：`PetWindow` 的周期入口 `pet/window.py:3748-3750` 本轮没改（不在允许编辑范围），
  **legacy 拓扑下周期气泡仍然不朗读**——见 §六 第 9 条（一行改动）。`tests/test_proactive.py` 里那条
  `win._on_self_talk_timeout()` 用例跑过且绿，但它不涉及朗读。
- **没有真机长时间会话验证**（20–60 s 周期真实到点 × 多句）：时序靠信号直调驱动，不 sleep 赌时序。

## 五、未做的取舍

- **没有做「周期与点击共用一句去重」**：不需要——两者是不同时刻的不同气泡，且点击后会 `after_display`
  重排下一次（`+duration`），结构上不会对同一气泡念两遍。
- **没有给周期让路加"补播"**：明确选择丢弃（issue 作者建议），也不引入任何队列状态。
- **没有新增 `speak_periodic_self_talk` 到 `pet/services/voice.py`**：见 §六 第 8 条——那里的 `log_tag` 需要
  参数化，否则周期播放的日志仍会以「点击自言自语」开头（support 侧 grep 会误判）。

## 六、交给主线的改动（本轮文件范围之外，逐条给锚点）

1. `pet/config.py:1370`（`self_talk_speak_enabled` 那行之后）：加默认
   `"self_talk_periodic_speak": False,  # 周期气泡也朗读（默认关：20–60s 一次，默认开等于持续打扰，issue #347）`
2. `pet/config.py:1218`（`_normalize_pet_profile_values`，`self_talk_speak_enabled` 那行之后）：
   `data["self_talk_periodic_speak"] = _bool_or_default(data.get("self_talk_periodic_speak"), False)`
3. `pet/config.py:1791`（`Config.reload()` 里的热改白名单 `for key in (...)`，`self_talk_speak_enabled` 之后）：
   加 `"self_talk_periodic_speak",`（不加则改配置要重启才生效）
4. `pet/config.py:2753`（`Config._store` 的 `if key in {...}` 归一触发集，`self_talk_voice_precache_enabled` 之后）：加同名键
5. `pet/pet_profiles.py:214`（`PER_PET_KEYS` 自言自语族）：加 `"self_talk_periodic_speak"`
   —— **不加则每宠路由不到**：`normalize_pet_profile_snapshot` 只保留 `PER_PET_KEYS` 里的键，
   slot 档案里写了也会被丢掉、回落主配置（多宠会一起出声/一起静音）
6. `pet/features.py:286`（语音模块的设置键清单，`self_talk_speak_enabled` 附近）：加同名键
7. 设置页三处（`docs/SETTINGS-CHANGE-GATES.md`：新增持久设置必须同步设置页与落盘）：
   `pet/settings_pet_controls.py:463`（`click_self_talk_speak_check` 之后新建
   `host.self_talk_periodic_speak_check = ToggleSwitch(host)` + `setChecked`）、
   `pet/settings_interaction.py:83`（`SettingRow` 组里加一行，文案建议「周期自言自语也朗读 / 周期气泡冒出来时也用语音报时的音色读出来（通道忙或免打扰时自动跳过）」）、
   `pet/modern_settings_dialog.py:1422`（`_update_self_talk_content_controls` 的 `keys` 加 `"self_talk_periodic_speak"`）
   \+ `:2429`（`if _fa.is_active("voice")` 分支里 `self.config.set(...)` 写回）
8. `pet/services/voice.py`：
   - `VoiceAssembly.CHIME_SPEAK_PREDICATES`（`:47`）加 `(35, "_self_talk_periodic_speak_wanted")`，
     并实现该判据（`self_talk_periodic_speak` 任一活跃视图为真）。**为什么必须**：`_sync_chime_service()`
     在任一次设置保存时按 `_chime_wanted()` 决定起/停——没登记的话保存一次就会 `stop()` + 置 `None`。
     现状不会静默失效（`speak_self_talk` 走 `ensure_audio_channel()` 会懒建），但每次保存都要重建一次通道；
     `_chat_reply_voice_wanted` 那类"保存即收敛"的语义也就对不上；
   - `speak_self_talk`（`:286`）加 `log_tag` 形参（默认 `"点击自言自语"`），周期路径传 `"周期自言自语"`
     —— 否则周期播放的日志会以「点击自言自语：播放预缓存台词 …」开头，support 按日志统计时会重演 issue #347
     的困惑。
9. `pet/window.py:3748-3750`（legacy 拓扑 `PetWindow._on_self_talk_timeout`）：同样一行换成
   `self_talk_voice.on_periodic_self_talk(self)`（注意该方法带 `*args, **kwargs` 兼容签名）。**不改则 legacy 拓扑仍不出声。**
10. `tests/test_config_schema.py`（`RELOAD_WHITELIST_SNAPSHOT` 等快照）：键数 +1 需要同步。
11. `docs/INDEX.md`「PR 报告存档」（第 155 行前，按任务指令由主线登记）：
    `- [周期自言自语气泡也朗读（issue #347，2026-10-26）](PR-REPORT-45C-ISSUE347-2026-10-26.md)：**用户反馈修复**（基线 f999d77a，2 实现文件 +4/−3 属本任务 + 新增 268 行测试）。周期链路原先只显示不朗读（作者实测 11 条播放记录全是点击链路、周期 0 条）；现把两个到点入口（OverlayShell._on_self_talk_timeout / _SpriteSelfTalkHost._on_timeout）改为走 pet/voice/self_talk.py::on_periodic_self_talk：先清 _last_self_talk_text 再显示、再把真正显示的那句交给与点击同一个注入桥。四道让路：开关（新键 self_talk_periodic_speak 默认关）/ 免打扰 / 音量 0 / 通道忙（含点击朗读在播），让路即丢弃不排队。开销：判据+分发 6.13 µs/拍（默认关 1.22 µs），20–60s 一拍；0 新线程/网络/新增磁盘读。**未完成**：配置默认值与归一、设置页行、每宠键、通道判据登记、legacy 拓扑（11 处锚点见报告 §六）——开关在设置页可见前功能不生效。 | 改周期/点击自言自语的朗读、或回答「周期气泡为什么不出声」时读。`

**⚠️ 骨架行数预算告警**：`pet/overlay_shell.py` 交付时 **6784 行 = 预算 6784（余量 0）**。本任务净增 +1 行（import），
余下是 B-6(#364) 在途改动。任何后续净增都会直接撞 `test_c_line_structural_line_budgets`；建议下一刀把自言自语
宿主/入口整体迁进 `pet/voice/`（或 `screen_host/`），而不是在这里省注释。
