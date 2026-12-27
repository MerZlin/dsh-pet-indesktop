# PR 报告：4.5.0 收口（社区缺陷 + 性能 + 安装/测试链整备）

- **日期**：2026-10-31
- **范围**：插件化之前的最后一个版本。不含插件运行时、不含 petcore 适配、不含素材播放架构重写。
- **施工方式**：主线（K3.1 层）主导设计与验收，4 波共 49 个执行代理施工（W1=21 / W2=12 / W3=10 / W4=6），每批按风险做实际 diff 审查。全部执行报告在 `.scratch/45-release/fragments/`。
- **远端动作**：**0**。没有 push / tag / Release / 评论 / 关闭 / 合并。所有文案在 `.scratch/45-release/REMOTE-ACTIONS.md`。

## 一、修改文件说明

本轮触达 **102 个文件**（`find -newermt 2026-10-31 04:05`，不含 `__pycache__`）：产品代码 33、测试 44、脚本 5、文档 14、打包 4、示例 3。

> 因本工作树仍有 4.5.0 全周期的未提交改动，`git diff --numstat` 会把更早的工作算进来，所以下表给的是**本轮的增量与来源**，逐文件行数见对应的分片报告。

### 1.1 产品代码（33 个文件）

| 文件 | 改了什么 | 为什么 | 来源 |
|---|---|---|---|
| `pet/music/lyric_controller.py` | `LyricTracker` 的冻结判据从"上一次调用时刻"改按"这个值第一次出现的时刻" | 1Hz 采样下相邻两拍恒差约 1s，`FROZEN_POSITION_SECONDS=3.0` 永远达不到 ⇒ "时间戳新鲜、位置不动"的播放器整首歌判不出冻结 | #331/#338/#417 · `fix-338-lyric.md` |
| `pet/music/lyric.py` | lrclib 走回 `_as_lyrics()` 质量闸；新增 `_looks_romanized`；`Lyrics.romanized`；`_best_found` 排序键；`_only_romanized` 收尾条件；`_CACHE_VERSION` 2→3 | 拼音版能压过中文版，且提前收尾整次取词；另修 lrclib 占位文案绕过纯音乐判据、0 行空壳 `Lyrics` 冒充命中 | 同族缺陷 · `lrclib-quality.md` |
| `pet/music/now_playing.py` | SMTC manager 按线程复用（类身份 + 300s 寿命校验）+ `dial()` 收敛 POST 出网 | 每拍重新激活是采样里最贵的一步（中位 5.94ms / 79% 墙钟），而 manager 本身是进程级单例 | #404 · `inv-404-405.md` |
| `pet/music/settings.py` | 新增 `music_supported()`，`browser_media_supported()` 委托它 | 平台真值只能一份：传输控制与播放器定位都建在 Windows SMTC 上 | #376 · 主线 |
| `pet/context_menus/registry.py` | 新增 `_music_supported_here`；`_music_lyric_configured` 加平台门；四条 `music_open_*` 加平台可用性 | macOS 上「音乐」子菜单整组是死按钮 | #376 · 主线 |
| `pet/context_menus/shared.py` | `_music_gated()` 加平台判据；`_thumbnail_fallback_icon` + `_apply_thumbnail_fallback`（新增） | 回调闸与菜单投影必须同一真相；无来源动作不再永久停在 loading 圆点 | #376/#403 · `tail-thumb-fallback.md` |
| `pet/library.py` | `clip_path()` 对无源素材包返回帧序列目录；`_warm_clips` 拆"已建就地预热 / 缺的投递回 GUI"，新增 `clips_missing` 信号与 `_on_clips_missing` 槽 | #403 缩略图无路径；非 GUI 线程构造 `FrameSeqClip` 会永久静帧且零日志 | #403/#373 · `fix-403.md` `warmclips-affinity.md` |
| `pet/animation_thumbnail.py` | 新增帧序列目录分支（沿用 `REPRESENTATIVE_FRACTION` 策略） | 同上 | #403 · `fix-403.md` |
| `pet/pet_sprite.py` | 帧签名加入"哪张源帧"（`_src_key`）；`bind_clip` 起播通知挪到 `clip.start()` 确认接受之后 | 圈末末帧被盖章成帧 0、真帧 0 被吞；被拒的起播白响一声并吃掉 8s 冷却 | #373/#378 · `inv-373-378.md` `sprite-bindclip.md` |
| `pet/window_alerts.py` | `on_self_talk_timeout` 补周期朗读，新增 `_speak_periodic_self_talk` 与显示来源位 | legacy 周期气泡只显示不朗读；显示来源位防 overlay 同句念两遍 | #347/#394 · `fix-347-394.md` |
| `pet/voice/self_talk.py` | 新增 `PERIODIC_LOG_TAG`、`_speaker_accepts_log_tag` 适配器 | 周期朗读的日志标签不该写"点击" | 同上 · `tail-wiring.md` |
| `pet/services/voice.py` | `speak_self_talk` 增加 `log_tag` 参数（默认值渲染结果与旧字面量逐字符相同） | 同上 | 同上 |
| `pet/services/window_wiring.py` | legacy 窗补 `on_audio_channel` | 通道忙闸门读不到通道 ⇒ 恒"不忙" | 同上 |
| `pet/action_sound.py` | 索引缓存加 `INDEX_TTL_S=5.0` + 变更戳；空态 `SoundIndex` 不再被 falsy 吃掉 | 热加载"放进去即生效"此前是空口承诺；空态诊断被 `or` 合并丢失 | #344 · `fix-344-sound.md` |
| `pet/action_sound_wiring.py` | 新增 `_main_config`，`quiet_active` 走 `window_alerts.quiet_suppressed` | legacy 拓扑免打扰恒为 True（过抑制） | #344 · `legacy-quiet.md` |
| `pet/settings_pet_controls.py` | legacy 下动作音效音量行随开关一起置灰 | 开关置灰而音量可调 ⇒ 用户以为"变小了" | 主线 |
| `pet/character_packs_page.py` | `action_sound_status` 改读 `Config.dir`（收敛成 `config_data_dir`） | 默认安装下设置页那句话统计的是错的目录，用户照着假数字排查 | #344 · `tail-packstatus.md` |
| `pet/settings_domains/island_icon.py`（新） | `IslandIconSelect`：未列项取值以「自定义图片（当前设置）」合成项如实入表并原样写回 | 配置值是路径时下拉匹配不到 ⇒ 停 index 0 ⇒ 保存时按 `currentData()` 写回 `auto` | #400 · `island-settings-preserve.md` |
| `pet/settings_domains/__init__.py` | 包文档补"非域模块"说明 | 同上 | 同上 |
| `pet/modern_settings_dialog.py` | 图标块 18 行压成 5 行委派；保存行 `currentData()` → `.value()`；净 **−12**（2690→2678） | 同上 + 骨架预算余量 0，必须先拆 | 同上 |
| `pet/config.py` | 新增 `island_icon_looks_like_path`（Qt-free 纯函数）；归一化新增"看起来就是路径就保留"分支（限长 260） | 裸路径被截成 8 字符，岛侧拿不到真路径 | #400 · `tail-config-icon.md` |
| `pet/island/dynamic_island.py` | 圆形裁切、`assets/` 双根解析、失败回退 `auto`；改为 import 配置层那份判据 | 裸路径落文字模式变字母头像；`img:` 失败画空底圈 | #400 · `fix-400.md` |
| `pet/frameseq_clip.py` | 预取线程退出钩子从"普通函数 + UniqueConnection"换 QObject 成员 + 显式去重 + DirectConnection；并发建池互斥；注册幂等 | PySide6 直接拒连 ⇒ 启动刷 3 条警告 + 退出收口丢失 | #408 · `fix-408.md` |
| `pet/overlay_instance_gate.py` | 判据与 `pack_runtime` 同源；证据式接管；清只读位；拒绝/接管全程落盘留痕 | pid 复用要等到锁龄 30s 才自愈；只读残锁永久拒绝 | #411 · `inv-411.md` |
| `pet/startup_failure_log.py`（新） | `sys.excepthook` + `threading.excepthook`，按 `_trace` 同格式写 `<config dir>/pet-startup-failure.log`，带打码与重入闸 | 单实例门跑在 `_setup_logging` 之前，pythonw 无 stderr ⇒ 双击无反应且无日志 | #411 · `tail-startup-log.md` |
| `pet/__main__.py` / `packaging/pet_entry.py` / `pet_entry_no_chat.py` | 在最早可控点装上述钩子（纯加法，各 6–9 行） | 同上；`_main()` 被测试与服务进程调用，不能装在那里 | 同上 |
| `pet/overlay_window.py` | 四个事件点（showEvent/焦点/Active/选宠）原生 `SetWindowPos(HWND_TOPMOST)` 重申 + 可见性翻转留痕 | 灵动岛有置顶保活、合成窗没有 | #392 · `inv-392.md` |
| `pet/harness_launcher.py` | stdout 落盘 + 字节偏移增量解析 token 链接；`_redact`/`_open_url` 唯一出口；`final_scrub`；POSIX 0600；`_POLL_TOKEN_SECONDS=0.05` | 401 根因在本仓：stdout 丢 `DEVNULL` + 端口一通就开裸地址；`os.startfile` 异常会把整条认证 URL 当 filename 进错误框 | #381/#351 · `inv-381.md` `pr-351-token.md` |
| `pet/chat/network_policy.py` | 新增模块级 `RESOLVER` 解析缝与 `dial()` 拨号缝；`build_opener(redirects=False)` | 出网只有两处可拦截的缝（解析与拨号），否则验收 A 层"零外网流量"是假绿 | `netpolicy-isolation.md` |
| `pet/chat/web_search.py` | POST 出网改走 `np.dial` | 同上 | 同上 |
| `pet/chat/widgets.py` | `_update_header_avatar` 兜底改 `_initial(self.character_name)`（净 +3，2755→2758） | 改过别名后桌宠隐藏时头像仍是目录名英文首字母 | #370 · 主线 |
| `pet/assistant/panel.py` + `pet/assistant/reveal.py`（新） | `_reveal_message` 委派给 `MessageReveal`（跟 `rangeChanged` 反复重算）；净 **−3**（8113→8110） | 一次会话结算两步，只调一次 `ensureWidgetVisible` 命中的格子会掉到视口外（实测 y=-76） | `provider-journey.md` `reveal-message.md` |
| `pet/app.py` | `main()` 里 `QApplication` 之后 5 行装 `install_responsive_menu_style`（4965→4970） | 六个 menu hint 在主进程一直是死开关 | #346 · `app-menu-install.md` |
| `pet/context_menus/menu_styles/common.py` / `pet/context_menu.py` / `pet/sprite_menu_facade.py` | hint 改成进程级安装；删除"每菜单递归 setStyle" | 实测后者对六 hint **和滚动箭头**完全无效（998.6ms ≈ 不装的 1004.1ms） | #346 · `pr-346.md` |
| `pet/window.py` | `on_character_renamed` 注入位（改名后扇出） | 改名后已开窗要等关设置/重启才跟上 | #372 · `pr-372.md` |

### 1.2 测试（44 个文件，其中 22 个新建）

新增回归文件：`test_self_talk_periodic_legacy.py`、`test_self_talk_periodic_wiring.py`、`test_animation_thumbnail_frameseq.py`、`test_animation_menu_thumbnail_fallback.py`、`test_island_icon.py`、`test_island_icon_settings_preserve.py`、`test_pet_sprite_bind_clip_started.py`、`test_frameseq_clip_delivery_thread.py`、`test_overlay_topmost_reassert.py`、`test_overlay_instance_gate.py`、`test_startup_failure_log.py`、`test_warm_clip_affinity`（`test_library_warm_clip_affinity.py`）、`test_lyric_quality.py`、`test_action_sound_quiet_legacy.py`、`test_network_policy_egress_seam.py`、`test_examples_static_checks.py`、`test_docs_backlog.py`、`test_menu_response.py`、`test_app_menu_install.py`、`test_assistant_reveal.py`、`test_chat_rename_refresh.py`、`test_issue_376_music_platform_gate.py`、`test_ci_workflows.py`、`test_agent_acceptance_live_provider.py`、`test_agent_acceptance_live_criteria.py`、`test_assistant_journey_45.py`、`win_visibility_diag.py`（诊断工具，不是测试）。

追加/修改的既有测试：`test_music_position_gate.py`（含修正两处按旧算术写死的期望 13.0→14.0、43.0→43.0+）、`test_frameseq_clip.py`、`test_action_sound.py`、`test_now_playing_session*.py`、`test_screen_host_mixed_cross_screen.py`、`test_harness_launcher.py`、`test_character_packs_page.py`、`test_pack_location.py`、`test_installer_variants.py`、`test_desktop_pet_features.py`（品牌守卫加 `docs/BACKLOG.md` 白名单）、`test_web_network_pinning.py`（替换点 `urlopen`→`np._open`，因为旧写法在真网络上会打到博查真实 API）、`test_chat_legacy_alias.py`、`test_architecture.py`（只补预算注释）、`test_self_talk_periodic_setting.py`（只改 docstring）、`test_animation_icon_worker_lifecycle.py`。

### 1.3 脚本与打包（9 个文件）

| 文件 | 改了什么 | 为什么 |
|---|---|---|
| `scripts/build_onedir.ps1` | 变体身份（短名/exe 名/onedir/AppId/显示名）单一来源 `$variants`；提示与真实编译共用同一张参数表 | 原提示指向 `packaging/dsh-pet-$Variant.iss`，那个文件从来不存在；手找通用 .iss 又拿不到逐变体 AppId |
| `packaging/dsh-pet.iss` | 只改注释：指针改到构建脚本；顺带修掉一句"默认版本与 `__version__` 一致"的假话 | 同 CI 改动；`/D` 定义与 `[Setup]` 一行未动 |
| `.github/workflows/build-windows.yml` | 安装器改成只调 `build_onedir.ps1 -Variant $VARIANT -Installer`；编译器路径定一次写进 `$env:INNO_ISCC`；删掉整段手抄 `/D` 的 `Compile installers` | workflow 与脚本两张参数表必然漂 |
| `scripts/verify_installer.ps1` | 适配新参数 | 同上 |
| `scripts/agent_acceptance_live.py` | 读 `api_key_ref`（系统钥匙串）；`max_tokens=8192`；`_RequestTap`；workspace 进 `fs_roots`；`ACCEPT_TURN_UID`；联网判据抽成 `_research_checks` | 旧 runner 只读明文 `api_key`，把一份完整可用的配置误报成"缺少配置"；`max_tokens=64` 会饿死深度思考 |
| `scripts/agent_acceptance_scenarios.py` | `TransportMock` 改替换 `network_policy` 的两个缝 + socket 兜底 | A 层隔离在 `build_opener().open()` 面前失效 |
| `scripts/agent_acceptance.py` | 环境表与文档串改成新机制 | 报告里写的是用户会读到的证据文本 |

### 1.4 文档（14 个）与示例（3 个）

`AGENTS.md`（+9 条架构事实，panel 实测 8110、settings 2678 订正）、`docs/BACKLOG.md`（新，18+1 条下一版台账）、`docs/INDEX.md`（登记）、`docs/ONEDIR_PACKAGING.md`、`docs/AGENT-ACCEPTANCE.md`（v1.3，5 处旧机制订正）、`docs/SETTINGS-CHANGE-GATES.md`（岛图标保存语义变更记录）、`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`（§5.1 两条定案不做）、`docs/CPU-PERFORMANCE-PLAN-2026-10-26.md`（§4 归因实测补充）、`docs/HARNESS-WEB-TOKEN-EXPOSURE-2026-10-31.md`（新，token 口径）、`examples/marvis-custom-agent/`（3 文件，PR #236 落地并修正）。

## 二、性能分析

所有数字都是本机实测，命令与环境在对应分片报告里。**没有用"可忽略/更快"代替数字。**

### 2.1 稳态开销（改动的路径有没有变慢）

| 路径 | 改前 | 改后 | 说明 |
|---|---|---|---|
| 音乐监听一拍采样（有歌在播） | 5.45–5.70 ms / 1979 µs CPU | **1.02–1.12 ms / 469 µs CPU** | SMTC 激活 1.53 次/秒 → **0** |
| 音乐监听整条链进程 CPU（120s 窗口，有歌） | 0.43% 单核 | **0.22% 单核** | 空闲态 0.35% → **0.10%** |
| 90s RSS | 44.06–45.02 MB | 43.72–44.66 MB | 同一抖动带，**不涨** |
| 音乐门读到的事实最大年龄 | 1.07–1.08 s | **0.89 s** | 更紧，不是拿精度换 CPU |
| legacy 周期朗读（开关关 / 开） | — | 4.7 µs / 8.7 µs 每拍 | 20–60 秒一拍 ⇒ ≈0.00002% CPU，无新线程/IO |
| `_speaker_accepts_log_tag` | — | 10.1 µs/拍 | 同上量级 |
| 动作音效索引保鲜 | 永不失效 | 0.374 ms / 5 s | 一次 5 次 `stat`，真变了才整扫 |
| 菜单样式装配 | — | **15.5 µs 一次性**（N=200，p95 18.8 µs） | 无稳态开销；换来子菜单 60ms / sloppy 120ms / 滚动箭头生效 |
| 缩略图（帧序列代表帧） | 不加载 | 3.8 ms/段，磁盘缓存 | 后台线程，不在菜单弹出路径 |
| `island_icon_looks_like_path` | — | +0.001 µs（路径值）/ −0.003 µs（auto）/ +0.14 µs（emoji） | 只有 emoji 用户每帧付一次；图片与 auto 走位图不评估 |
| `quiet_active` | 2.04 µs | 2.80 µs（overlay）/ 2.99 µs（legacy） | 每段起播一次 / 每宠 20–60s 一拍 |
| `action_sound_status` 注入路径 | — | 0.00084 ms | 页面构建期一次 |
| `_looks_romanized` | — | 5.2–31.2 µs/首（40 行） | `fetch_lyrics` 端到端无明显退化（0.20s→0.20s；拼音→中文那例 1.21s→1.80s 是因为要等中文源） |
| `_on_loaded` / `QPixmap.fromImage` 线程归属 | — | 49/49、48/48 全在 GUI 线程 | 用 `sys.monitoring` 全量计数，两档 QPA 各一遍 |

### 2.2 新增的系统调用 / 网络 / 磁盘 / 线程

| 改动 | 新增了什么 | 结论 |
|---|---|---|
| SMTC manager 复用 | **减少**：每秒 1.53 次跨进程激活 → 0 | 净减少 |
| 动作音效索引保鲜 | 每 5 秒 5 次 `stat`（仅在有 sprite 起播活动时） | 可忽略 |
| 缩略图帧序列 | 首次 3.8ms 解码 + 一次磁盘写；后台线程 | 不进菜单弹出路径 |
| 预取线程收口 | 无新线程（把已有的 3 个线程的退出钩子接对） | 净持平，但退出真的收口了 |
| `clips_missing` 队列信号 | 无新线程，走 GUI 线程事件循环 | 替代了原来的"在后台线程同步构造 QObject"（那是缺陷） |
| 出网缝 | 无新增请求；`socket` 兜底只在验收运行时装 | 产品运行时不生效 |
| token 脱敏 | 每 50ms 轮询一次 stdout 文件（原 500ms） | 暴露窗口 500→50ms；实测链接滞后 6.73–7.34s，50ms 轮询成本可忽略 |
| startup 钩子 | 零运行期开销（只在未捕获异常时写一次文件） | — |

### 2.3 CPU 治理专项（用户专项）

详见 `docs/CPU-PERFORMANCE-PLAN-2026-10-26.md` §4 与 `fragments/cpu-attribution.md`。结论：

- 当前树单宠稳态 **15.35% 单核**（中位，四次 14.45/15.23/15.47/15.82），分项 GUI 线程 **54.9%** / 解码线程 **32.7%** / 原生绘制线程 **11.3%**。
- 消融（动画节拍全停）证明帧管线值 **9.8–10.8 点（68–70%）**，剩下 **4.69 点**是"定时器醒来 + Qt 事件派发"的地板。
- **可改范围内所有热项合计 ≤1.3 点，都在噪声带（±0.4–1.4 点）内**，因此本版**不做零风险改动**——做了也证明不出效果。
- 音乐监听只占 **0.05% 单核**，不是"CPU 100%"的真凶。
- 部署版实测 0.8 核 / 32 线程 / 176 MiB，与当前树 1 宠 15.35% 有 5 倍差 —— **未闭合**，需要升级后同配置复测（五步命令已写进文档 §4.6）。第一嫌疑是部署版真实开着的 feature 模块在定时扫全系统进程（`gpu_monitor` / `memory_trim` / `net_monitor`），这些不在归因装配里。

## 三、实机运行记录

### 3.1 环境

Windows，Git Bash，`QT_QPA_PLATFORM=offscreen`（测试）/ `windows`（视觉与真 HWND 探针）。仓库根 `D:/dsh-pet-wt-main`，HEAD `f999d77a` + 本版未提交改动。

### 3.2 定稿全量

见 `.scratch/45-release/FINGERPRINT.md`（本轮代码指纹 + 全量日志对应关系）。

### 3.3 双变体构建与 smoke

见 `.scratch/45-release/FINGERPRINT.md`。

### 3.4 安装 / 升级 / 卸载（自动）

用隔离解包的 ISCC 6.7.4 真编出 `dist-onedir/dsh-pet-standalone-webm-setup.exe`（**最终 300,214,277 B**；chat 变体 304,151,130 B——两者在素材裁剪前分别是 1,646,896,681 / 1,650,835,577 B，见「五、」），在隔离 `APPDATA` + 隔离安装目录下跑完三场景，逐文件 sha256 核对：配置目录与 `<安装目录>\characters\` 里的素材包**一个都没丢、没被改**，卸载后安装目录只剩 `characters\`。详见 `fragments/install-chain.md`，升级残留与裁剪两修见 `fragments/fix-upgrade-stale-files.md`、`fragments/fix-payload-slim.md` 与本文第五节。

⚠️ 那份 payload **不是当前 HEAD 构建的**，定稿构建后会重跑（见 `FINGERPRINT.md`）。

### 3.5 助手旅程

- **A 层（离线、零外网）**：15 pass / 1 not_run（慢场景默认不跑），完成率 100%，错误成功 0。`A-WEB-01` 修复前 **fail / 61439.8ms**（且 `blocked_hosts: []` 是假绿），修复后 **pass / 552.3ms**，`socket_egress` 与 `resolved_hosts` 有真实记录。
- **B 层（真端点）**：4/4 pass，门禁 pass，完成率 1.0，错误成功 0，**连续两轮复跑都是 pass**。凭据从系统钥匙串读 `api_key_ref`，全程没有打印 key。
- 不依赖 provider 的助手旅程 **677 条自动项 0 失败**（全文检索定位、任务中心活动/停止/终态/重开、附件、写授权三档、无界面 fail-closed、确认默认拒绝、撤权生效、连续发送/换会话/steering 收口等竞争反例）。
- **部署版 exe 的助手旅程没测**（现装的是 2026-10-26 旧包），已进人工清单 `M-25`。

### 3.6 真实 GUI 探针（`QT_QPA_PLATFORM=windows`）

- 主进程菜单 hint：`SH_Menu_Scrollable 0→1`、`SH_Menu_SubMenuPopupDelay 0→60`、`SH_Menu_SubMenuSloppyCloseTimeout 0→120`，基样式仍是 `windows11`。
- 检索定位：布局结算两步（`rangeChanged(0,2928)@190.3ms` → `rangeChanged(0,2088)@210.0ms`），旧实现命中格 `y=-76`，新实现 `y=24`。
- 线程归属：`_on_loaded` 49/49、`QPixmap.fromImage` 48/48 全在 GUI 线程（`offscreen` 与 `windows` 各一遍）。
- 预热线程：修前非 GUI 线程构造的 clip `frame_changed=0 / currentImage()=None / warning=0`，修后 `frame_changed=4 / 图非空`。
- 强杀残锁：修前 30.113 s 才自愈，修后 96.7 ms 冷 / 17.6 ms 温。
- 桌面可见性：对用户正在运行的桌宠进程（pid 8328）做 20s / 80 样本只读采样，`rank=15/15` 恒定、`IsWindowVisible=1`、`cloaked=0`、零翻转 —— #392 在本机复现不出。

### 3.7 没能自动验证的（**不冒充通过**）

全部集中在 `.scratch/45-release/MANUAL-ACCEPTANCE.md`，共 **49 项**（M-1–M-49），按 OLE 拖放 / 剪贴板 / 中文 IME / 真实写确认 / 混合 DPI 双屏 / 真声卡 / Linux Wayland / macOS / 真实 provider 视觉端点 / dsh web 全链 / OBS / 安装向导观感 / **助手面板真机观感（UI 终审 10 条）** / **部署版旅程只能真人的 8 条**分组，每项写了前置环境、精确步骤、预期与取证方式。**已经自动化、不需要人做的部分**在同文件末尾单列（本波补齐了安装三场景的升级强判据、部署版 9 条自动旅程与 UI 视觉基线）。

## 四、审查链与第二轮返工（2026-10-31 下午）

按用户要求，交付前走了「审查 → 返工 → 复审 → 副审 → UI 专项评审」的完整链。这一节记录**第一轮之后**才出现的东西。

### 4.1 第一轮审查（gpt-6-astra）与它的 12 项

出了 7 项 P1 + 5 项 P2。**全部返工**，逐项证据在 `.scratch/45-release/fragments/fix-*.md`：

| 编号 | 问题 | 落地 |
|---|---|---|
| P1-01 | 歌词手动对齐被下一拍冻结采样撤销 | `pet/music/lyric_controller.py`：`_freeze_settled` / `_anchor_by_user` 两个独立字段，无采样的位置查询不再改写冻结观测 |
| P1-02 | A→B→A 仍会把 A 的旧末帧记成新帧 0 | `pet_sprite._source_frame_origin` + `frameq_clip.displayedFrameNumber()` |
| P1-03 | rescan 后新动作连分类表与随机池都进不去（比台账写的严重） | `library._declared_folder_files` 从完整声明重算交集 |
| P1-04 | 聊天贴底回调撤销用户上翻 | `pet/chat/scroll_pin.py`（新）：可取消可合并的实例计时器 |
| P1-06 | 社区处置包有错误定案（#390 / #404 / #417 / #275 等 12 条） | `COMMUNITY-MATRIX.md` 与 `REMOTE-ACTIONS.md` 重判 |
| P1-07 | 延期登记未闭合（BACKLOG 缺 7 条 + 3 处过期） | `docs/BACKLOG.md` 补 20 条、订正 3 处 |
| P2-01 | 灵动岛图标设置显示错误当前值 | `pet/settings_domains/island_icon.py`：未列项以「自定义图片（当前设置）」合成项如实入表 |
| P2-02 | 动作音效 TTL 漏嵌套显式映射 | `pet/action_sound.py`：变更戳纳入映射目标与其最近存在祖先 |
| P2-03 | `clips_missing` 槽创建前未复核代次 | `library._warm_request_alive`（fail-closed） |
| P2-05 | `AGENTS.md` 网络缝约束写得比代码覆盖面大 | 收窄成「网页搜索/抓取类工具」 |

### 4.2 UI 专项评审（claude-opus-5-5）→ 7 个代理返工

评审基于 13 张真平台截图，结论：辨识度 3/10、可用性 6/10、克制 6/10。落地（报告 `ui-*.md`）：

- **P0 三处硬伤**：失败/停下态内容凭空右移 14px（`setContentsMargins` 残留，删）；空态 64px 头像被画成灰方块（`halo=False`）；助手正文行距 29.7px（字号 2.12 倍）→ **23.0px（1.64 倍）**，与列表一致。
- **可用性**：复制从 2 步变 1 步；无步骤时隐藏卡头并对齐头像；写文件确认卡**显示目标路径**且 `fs_write` 不上屏；执行确认改「一行完整命令 + argv 折叠 + 去掉内部档位名」；空会话标题「工作台」→「未开始」；常态「本轮 未提供」不再上屏；任务记录毫秒改秒；设置首屏说明压行、矢量 Chevron、「高风险」组、`motion_ms` 接系统减少动画判据。
- **辨识度（新增能力面）**：新建 `pet/assistant/pet_voice.py`（357 行）——面板收起时**桌宠本人**冒泡报告「整理好了 / 有一步要你点头 / 这轮没成」，点击回到那一轮会话；闸门全部复用 `notify.should_notify` 的单一真源，多宠按 slot 路由。

### 4.3 第二轮审查（claude-opus-5-5 兼复审）与 A1 副审

复审出 4 个 P1，全部返工：

| 编号 | 问题 | 落地 |
|---|---|---|
| P1-1 | 贴底返工引入新回归：切会话后视口停在旧位置 | 两窗 `_load()` 末尾 `_bottom(always=True)`（+2/−1 each），「上翻不被夺回」与「切会话必落底」同时被用例钉住 |
| P1-2 | #417 锚点被 `end` 夹住会把用户丢到曲尾 | 采样层越界即**丢弃**锚点（不再 `min(anchor, end)`），控制器再守一道「必须严格落在曲长内」 |
| P1-3 | 台账/矩阵/处置包落后于代码 | 三处按当前树重写（#400 已落地、#417 补 `position_anchor`、BACKLOG 两处过期） |
| P1-4 | 指纹脚本漏整目录未跟踪文件 | 改用 `git status --porcelain -uall`，并把指纹拆成 `pet/ packaging/ scripts/ tests/ .github/` 子指纹（只改 tests/docs 不再让构建证据失效） |

A1 副审的 2 个 P2 与复审重合（`_workbench_html` 全局替换、`PetVoice` 生命周期），都已修。另修复审的 P2：暂停恢复冲掉用户对齐、兄弟库不跟重扫、`id()` 去重用 `weakref`、同文案自动收起误收、`_host` 缓存、执行确认在 BACKLOG 登记、安装脚本预检（Run 值改「快照 + 还原」以免挡住开发机，卸载登记键仍 hard-refuse）、`_ACTION_STYLE` 同样从全局替换改锚定替换。

### 4.4 原生崩溃修复（发布阻塞项）

复审在 66 次有效运行里抓到 1 次 `access violation`（退出码 139），**三条不同入口都撞 `pet/assistant/panel.py::_rebuild_session_rows` 的 `session_list.clear()`**（点桌宠气泡 → `pet_voice` → `entry.reveal_session`；回合结束；会话草稿）。

修法：`clear()` → **从尾部往前的 `takeItem()` 循环**。`QListModel::clear()` 是「beginResetModel + C++ 侧逐个 delete item + endResetModel」，删 Python 包装过的 item 时在本仓留有同一线原生崩溃实录；`takeItem` 把所有权随取随行交回 Python 同步回收。该列表没有用 `setItemWidget`（纯数据 item + delegate），所以不存在孤儿控件。

**验证**：修复后 A/B/C 三组 **50 轮 / 11060 passed / 0 failed / 0 崩溃**（`%TEMP%/crash-verify/summary.csv` 与逐轮完整日志）；新增回归 `tests/test_assistant_session_rows_rebuild.py`，其 3 条判据在旧代码上 **3/3 次稳定红**。未拿到原生栈（本机无 cdb/WinDbg，py-spy 只能给 Python 栈），机制结论是「排除法 + 稳定红回归 + 50 轮零复现」，不是「拿到了原生调用栈」。

### 4.5 这一轮之后新增/改动的文件（相对第一节）

`pet/music/lyric_controller.py`、`pet/music/now_playing.py`、`pet/pet_sprite.py`、`pet/frameseq_clip.py`、`pet/library.py`、`pet/chat/widgets.py`、`pet/chat/legacy_widgets.py`、`pet/chat/scroll_pin.py`(新)、`pet/chat/exec_confirm.py`、`pet/agent_exec/confirm.py`、`pet/chat/agent_write.py`、`pet/assistant/cards.py`、`pet/assistant/panel.py`、`pet/assistant/settings.py`、`pet/assistant/theme.py`、`pet/assistant/chrome.py`、`pet/assistant/usage.py`、`pet/assistant/task_log.py`、`pet/assistant/write_confirm.py`、`pet/assistant/pet_voice.py`(新)、`pet/assistant/entry.py`、`pet/assistant/notify.py`、`pet/settings_domains/island_icon.py`、`pet/action_sound.py`、`pet/action_sound_wiring.py`、`pet/settings_pet_controls.py`、`pet/window.py`、`pet/services/window_wiring.py`、`pet/context_menus/registry.py`、`pet/context_menus/shared.py`、`pet/music/settings.py`、`pet/startup_failure_log.py`、`packaging/pet_entry*.py`、`pet/__main__.py`、`scripts/verify_installer.ps1`、`scripts/agent_acceptance*.py`、`AGENTS.md`、`docs/BACKLOG.md`、`docs/SETTINGS-CHANGE-GATES.md`、`docs/ACTION-SOUND-PACK-CONTRACT.md`、`docs/AGENT-ACCEPTANCE.md`、`docs/CPU-PERFORMANCE-PLAN-2026-10-26.md`、`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`、`docs/ONEDIR_PACKAGING.md`、`docs/HARNESS-WEB-TOKEN-EXPOSURE-2026-10-31.md`(新)、`docs/INDEX.md`，以及 40+ 个测试文件（其中 25 个新建）。

最终指纹与逐组子指纹见 `.scratch/45-release/FINGERPRINT.md`（改动文件 518 个，全树 `0308e09b…`；`pet/` 163 文件、`tests/` 227 文件）。

## 五、UI 专项四轮评审与安装链收口（2026-10-31 夜间）

这一节记第四轮之后才定下来的事：UI 专项走完四轮并**通过**、安装链挖出两个真问题并修掉、部署版旅程第一次在真产物上跑（出一条发布阻塞）。**它同时订正了前文两处已失效的数字**：§3.4 里那个 `1,646,749,176 B` 的首个 setup.exe 与 §3.7 的「32 项」人工清单。

### 5.1 UI：三轮返工 → 终审通过

| 轮次 | 执行方 | 打分（辨识度 / 可用性 / 克制） | 结论 | 落地条目（逐条报告在 `.scratch/45-release/fragments/`） |
|---|---|---|---|---|
| 第 1 轮 | `ops5.5` | **3 / 6 / 6**（满 10） | 4 P0 + 11 P1 + 5 P2 | `ui-*.md` 7 个代理：① 失败/停下态内容凭空右移 14px（`setContentsMargins` 残留）；② 空态 64px 头像被画成灰方块（`halo=False`）；③ 正文行距 **29.7px（字号 2.12 倍）→ 23.0px（1.64 倍）**，与列表一致；④ 复制两步变一步；⑤ 无步骤时隐藏卡头并对齐头像；⑥ 写文件确认卡**显示目标路径**且 `fs_write` 不上屏；⑦ 执行确认改「一行完整命令 + argv 折叠 + 去内部档位名」；⑧ 空会话标题「工作台」→「未开始」；⑨ 常态「本轮 未提供」不再上屏；⑩ 任务记录毫秒改秒；⑪ 设置首屏压行、矢量 Chevron、「高风险」组；⑫ 新建 `pet/assistant/pet_voice.py`（357 行，面板收起时**桌宠本人**冒泡报告） |
| 第 2 轮 | `ops5.5` 复审（Astra 渠道 502、书生 429 后改派）+ `书生 Agents-A1` 副审 | — | 4 P1 + 14 P2 | `ui2-*.md` 8 个代理：`file_fact` 只读事实判定、卡片布局、复制/语音、面板与测试；A1 的 2 条 P2 与复审重合（`_workbench_html` 全局替换、`PetVoice` 生命周期） |
| 第 3 轮 | `ops5.5` | — | 必修 1 + 3 P2 | `ui3-rework.md`：① 空会话细头把右侧三入口拉散（940 档空会话 400/539/677 vs 有标题 609/680/738，最远差 **209px**）→ `chrome.fit_header_title` 只收品牌竖线、标题位保持可见，`panel.py` 一行布局没动；补**几何守卫**（940/860 两档 × 空/有标题两态 drift ≤1px）；② `schedule_list` 完成词改专属说法「看完定时任务」+ **表级守卫**（读类完成词必须与自己的标签共享 ≥2 字主题词）；③ 确认卡页脚上方空行（空 QLabel 仍占一字高）→ 卡高 **341 → 316px**；④ `exec_status_dialog` 的 `[L2]/[L3]` 改 `tier_word()` 人话，与确认卡**两处共用一份映射** |
| **第 4 轮（终审）** | `ops5.5` | **4 / 8 / 8**（辨识度 7 分制、另两项 8 分制） | **通过**：可用性达标、克制达标、**辨识度未达标** | 复核数字：细头三入口 x 在 940/860/**1200** 三档 × 空会话/有标题/回到空会话三态 **drift 全 0**；`file_fact` 682 组合探针误报 **8 → 0**；执行确认卡高 **341 → 316px** |

**辨识度的诚实结论（不许美化）**：助手面板本身仍是中性灰蓝工作台，**遮住头像认不出是谁家的**；今天能认出来的是**面板之外**那句桌宠气泡「弄好了 · 点我看」。往上走的两件事是 P2，已按 AGENTS §17 登记进 `docs/BACKLOG.md`（索引 42–43、45–48 共 6 条：读类完成词「读完」非专属、细头实时动作行、三个自称未统一、历史页选中行两颗按钮、860×580 组头被页脚压住、措辞与内置配方取向）。

**两条边界要写清**：① 几何守卫只参数化到 940/860，**1200 档目前只有探针证据、没有机器守卫**（已写进索引 46 的下一版目标）；② `pet/assistant/theme.py::motion_ms` 与 `system_animations_enabled()` 在 `pet/` 下**仍是零消费点**（`grep -rn "motion_ms" pet/ --include=*.py` 只命中定义本身），所以**不能**说「系统减少动画已接上助手 UI」——第 1 轮那条结论已在 `fragments/ui-settings.md` 里被自己的订正注记推翻过一次，这里按订正后的口径记。

### 5.2 安装链：两个真缺陷 + 两条验收脚本自身的判据缺陷

**缺陷 1（升级残留旧版本文件）**。发现方式是把升级验收的判据换掉：旧的「升级写文件数 == payload 文件数」在 Inno 从压缩包恢复**原始 mtime** 的前提下什么都证明不了；新判据是**升级后安装目录与新 payload 双向逐文件 sha256 等价**（更强，而且能抓出"多出来的"）。真实官方 v4.4.0 → 本版升级实测安装目录比新 payload **多 156 个文件**：

| 类目 | 例子 | 成因 |
|---|---|---|
| 旧解释器扩展 | `PIL\_imaging*.cp311-win_amd64.pyd`、`aiohttp\_http_*.cp311-*.pyd` | 4.4.0 随包是 Python 3.11，本版是 `python313` |
| 旧 FFmpeg 私有 DLL | `PySide6\av{codec,format,util}-*.dll` | 版本不同的 PySide6/Qt Multimedia |
| 系统 api-set | `api-ms-win-*.dll` | 同上 |
| **元数据** | **61 个旧 `*.dist-info`** | 同一 `_internal\` 下两份并存，`importlib.metadata.version()` 读到哪份看枚举顺序 |

修法：`packaging/dsh-pet.iss` 加一段 `[InstallDelete] Type: filesandordirs; Name: "{app}\_internal"`。**只删 `_internal`，绝不删 `{app}\characters`**——那是 `pack_runtime.characters_root()` 的写根，用户素材在里面（`tests/test_installer_variants.py` 契约 7 钉住"任何删除段都不许出现会带走 `characters` 的条目"）。代价写在 `.iss` 注释与 `docs/ONEDIR_PACKAGING.md` 里：复制阶段先删后铺，**中途失败会留下不完整的程序目录**（重跑一次安装即修好；卸载器文件在 `{app}` 根上，不受影响）。

**缺陷 2（本地构建缺 CI 那道素材裁剪）**。本机 fresh 验收被既有门拦下：`the bundle carries non-core character material (events/random)`。根因是 CI 在 PyInstaller **之前** `rm -rf` 掉 `assets/characters/shenshen/{videos,frameseq}/{events,random}`（`.github/workflows/build-windows.yml:144-145`），本地 `build_onedir.ps1` 没有等价动作，而 `--add-data` 对 `assets\characters` 是**整树**拷贝。修法：裁剪动作进 `scripts/build_onedir.ps1` 的 `[1.55/3]` 段（`$devActionCats = @('events','random')`，`:783`）：**裁产物不裁源码树**（开发机上删的是 frameseq 派生产物，重转 106 段冷缓存约 28 min）、默认执行、`-KeepDevAssets` 可保留、**`-SkipBuild` 也执行**、幂等、删完立刻对**产物**验 core 闭包五类，缺一类 `throw`。

**判据自身两条**：① 上面那条"更严的等价判据"；② `scripts/verify_installer.ps1` 加 fail-closed 预检（卸载登记键存在即拒绝），HKCU Run 从"直接改"改成「快照 + `finally` 还原 + 失败 fail-loud」——否则真装过桌宠的开发机上永远过不了预检。

**实测（命令 + 数字，样本 1 轮/场景）**：

```
# scripts/build_onedir.ps1 -Variant webm-chat -SkipBuild -SkipZip -Installer
[1.55/3] Trimming bundled character material to the core closure...
[assets] removed 22962 file(s) of developer-only material: events/videos@shenshen, random/videos@shenshen, events/frameseq@shenshen, random/frameseq@shenshen
[assets] bundle carries the core closure only (idle/move/turn/click/drag)

# 升级验收（installer-accept/upgrade-run5/…/report.md）
2-upgrade program files : payload=3813 payload-checked=3813 payload-missing=0 payload-mismatched=0 payload-leftover=0
2-upgrade user data : config + packs kept (sha256 identical)
退出码 0
```

| 项 | 裁剪前 | 裁剪后 |
|---|---:|---:|
| webm-chat payload | 26,775 文件 / 1,969,942,932 B | **3,813 文件 / 580,494,441 B** |
| webm payload | 26,767 文件 / 1,962,804,461 B | **3,805 文件 / 573,355,970 B** |
| `…-webm-chat-setup.exe` | 1,650,835,577 B | **304,151,130 B（−81.6%）** |
| `…-webm-setup.exe` | 1,646,896,681 B | **300,214,277 B（−81.8%）** |
| 升级 `payload-leftover` | **156** | **0** |

**瘦身的副作用（如实写，不许省）**：内置角色 `shenshen` **不再自带随机动作/余额动作**——`pet/catalog.py::build_categories` 的 `acts`（`:778-794`）取 `random/` 与未知子目录（含 `events/balance`），两类目录被整体裁掉（`videos` 95 个文件 + `frameseq` 22,867 个文件，合计 22,962 个 / 1,389,448,491 B）后 `acts` 为空。**这与 CI 自 2026-10-22 起的发布包完全一致，不是本版新引入**；能力通过素材包取回（`packs-index.json` 的 `shenshen` 2.0.0 = `core` + 6 个 `extra`，合计 1,344,079,752 B）。保留清单实测：`idle` 待机呼吸休闲 / `move` 左转奔跑·漂浮踏步·螃蟹走路 / `turn` 东张西望 / `click` 点击回应 ×5 / `drag` 被鼠标拖拽悬空反馈（`videos` 与 `frameseq` 各 11 段）。

### 5.3 部署版助手旅程：9 条自动通过 + 1 条发布阻塞

在隔离沙箱里静默装出来的 **304 MB 干净包**上跑（不是源码树、不是 `dist-onedir` 那棵打包树）：

- **自动通过 9 条**：静默安装（exit 0，32.3 s，3815 文件）、启动 ≤1.69 s 到事件循环、右键菜单含「肥鱼助手」、面板 940×680、读到磁盘 4 份预置会话、发消息→回复上屏并落盘（干净轮 0.454 s）、全文检索命中长会话中部词、**点结果第 30 条贴顶**（`pet/assistant/reveal.py` 在部署版里生效）、关窗 + 重启后会话仍在。
- **自动失败 1 条（产物级，发布阻塞 → 已排期重打）**：那个包**不是当前源码树打的**。逐代码对象比对 380 个 `pet.*` 模块得 `374 相同 / 6 落后`（`pet.assistant.{cards, chrome, notify, panel, pet_voice, task_log}`；PYZ 建于 17:24，这 6 个文件 20:04–20:14 才改）。方法：`CArchiveReader(exe).open_embedded_archive("PYZ.pyz").extract(name)` 取代码对象，与 `compile(源码)` 逐字段比（`co_code`/`co_names`/`co_varnames`/`co_flags`/`co_consts`，忽略 `co_filename`）。**所以那 9 条绿描述的是旧助手界面**——源码树上的 `chrome.fit_header_title` 那条重构在部署版里根本不存在（部署版新会话细头仍写「未开始」）。
- **新文件在不在包里**：`pyi-archive-viewer` 显示 `reveal` / `scroll_pin` / `startup_failure_log` / `pet_voice` 四个都在 `PYZ.pyz` 里；前三个与磁盘源码**逐字段相同**，`pet_voice` 落后（426 vs 432 行，差异是文案常量）。
- **只能真人 8 条**：任务中心四态、写授权三档、headless fail-closed、确认卡三态、连续发送与 steering、切角色、B 层四项（`screen_look`/`screen_ocr` 会把屏幕内容发给第三方视觉服务，明确不跑）、真鼠标类交互——已并入 `MANUAL-ACCEPTANCE.md` §8（M-42–M-49），**一条都没有被记成通过**。
- **给下一轮验收的提示**：重跑时打开 `chat_agent_exec`、给脚本化端点补 `tool_calls`，任务中心/写授权三档/确认卡三态就能从「只能真人」变成自动可验。
- **隔离与保护自证**：`D:\dsh-pet` 清单（26,772 文件 / 315 目录，路径|字节|mtime）跑前跑后 sha256 逐字节相同；四个 AppId 卸载键 0→0；HKCU Run 全 12 个值逐条相同（`dsh-pet-standalone-webm-chat → D:\dsh-pet`）；真实 `%APPDATA%` 配置目录 mtime 仍是 2026-10-28 16:51。

### 5.4 这一节之后仍未闭环的三件（前两件已写进 `REMOTE-ACTIONS.md` §5 前置）

1. **按当前源码树全量重打包并重跑旅程**——现在那个包落后 6 个模块，发布前必须重打（重打后复跑 9 条自动项）。
2. **绿色版 `dsh-pet-standalone-webm-chat-portable.zip` 仍是裁剪前的脏树产物**（1,156,515,518 B / 17:37），发布前去掉 `-SkipZip` 重打；解包文件数应从 26,775 降到 **3,813**。
3. 次要：`scripts/build_macos.sh` / `build_linux.sh` 仍无等价的素材裁剪（CI 三端都在源码树上删，所以 **CI 产物干净**），已登记台账索引 44。

### 5.5 本节触达的文件（相对第一节）

打包面 2 个：`packaging/dsh-pet.iss`（`[InstallDelete]` + 注释，+22/−0）、`scripts/build_onedir.ps1`（裁剪段 + `-KeepDevAssets`，+87 行）；验收脚本 1 个：`scripts/verify_installer.ps1`（预检 fail-closed、HKCU Run 快照/还原）；测试 2 个：`tests/test_installer_variants.py`（契约 7/8，+118/+194）、`tests/test_ci_workflows.py`（CI 类目对账，+23）；文档 2 个：`docs/ONEDIR_PACKAGING.md`（两处新章节）、`docs/BACKLOG.md`（+8 条，索引 1–48）；台账 4 个（`.scratch/45-release/`：`MANUAL-ACCEPTANCE.md`、`REMOTE-ACTIONS.md`、`WORKLOG.md`、`fragments/*`）。**`pet/` 下本节的改动为零**（骨架五文件行数不变）。

### 5.6 部署版旅程抓出的欠报缺陷（F1）与修法

部署版旅程（在隔离装出来的干净包上跑）发现：失败卡的「只做了查看和读取，文件没有被改动」这句**在真实回合里永远不出现**。

原因：真实回合的第一条活动行永远是 `正在判断是否需要使用工具…`。它被判成"步骤"（`line_is_step` 为真）但认不出工具种类，于是 `file_fact` 走"认不出就不说"的安全分支返回空串——而每个真实回合都命中这一分支。评审方当初用**直接构造的步骤**测过、是绿的，只有真实回合形状才暴露。

**方向是安全的**（上一轮 P0-1 的"谎报文件没被改动"确实已经修掉：部署版实测 `fs_copy` 真的复制出文件后作答轮 500，卡上只写「这一轮没做成。」），但这等于新功能半残。

修法：`pet/chat/agent_progress.py` 新增**编排/状态行**这一显式分类（`_ORCHESTRATION_PATTERNS` + `is_orchestration_line()`，13 条状态文案由 AST 扫描全量登记），`cards.py::file_fact` 把步骤行分三类——**编排/状态行跳过**（不参与"是不是全是只读"的判定）、**认得出的工具行参与判定**、**认不出的工具行整句空串**（上轮的安全防线一字未松）。

守卫：①AST 扫 `providers.py` 里全部状态字面量，新增文案不登记就红；②上轮那条「`TOOL_SPECS` 里所有写/执行类工具必须返回空串」的参数化守卫仍绿（21 个工具）；③真实回合形状的两条端到端用例（只读失败要说那句话、写类失败一个字不说）。
