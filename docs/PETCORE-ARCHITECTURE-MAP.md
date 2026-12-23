# `petcore` 现行架构与上手总手册

> **基线**：`2026-11-23` · 分支 `feat/petcore-vpet-architecture` · `petcore 0.5.0`（API 1 / schema 1）· 旧线 `pet/` v4.3.4。
>
> **伴侣视图**：需要可点击筛选、链路步进追踪、端口/扩展浏览器与 AI 审查勾选单时，直接用浏览器离线打开 [`PETCORE-ARCHITECTURE-MAP.html`](PETCORE-ARCHITECTURE-MAP.html)。
> 历史阶段记录（P0–P8 / §1–§27）保存在演进档案 [`PETCORE-ARCHITECTURE.md`](PETCORE-ARCHITECTURE.md)；每批精确改动查 [`PETCORE-LOG-INDEX.md`](PETCORE-LOG-INDEX.md)。

---

## 第 0 章 · 一页看懂仓库全景（五大疆域）

这个仓库经过 `L001–L203` 共 203 批迭代，目前并存着 **5 块边界清晰的疆域**。理解整个项目的第一步，是把它们分清，避免把旧线、桌面新核、移动端或未追踪小游戏混为一谈：

```mermaid
flowchart TB
    subgraph Core["1. 新桌面主核：petcore/ (287 py / 89,619 行)"]
        CLI["python -m petcore (petcore/cli.py)"]
        HOST["CoreHost + PetManager + PetWindow"]
        PORTS["HostPorts (22/27 已注入)"]
        CLI --> HOST --> PORTS
    end

    subgraph Mods["2. 外部扩展样板：examples/petcore-mods/ (91 py / 23,244 行)"]
        EX["12 个可安装 Feature Mod\n(media.music / ai.chat / ai.agent ...)"]
    end

    subgraph Legacy["3. 旧发布线：pet/ (220 py / 129,976 行 · v4.3.4)"]
        LAPP["python -m pet (PetApp / OverlayShell / PetSprite)"]
        LMOD["frameseq_clip / webm_clip / GifClip / frameseq_provision"]
    end

    subgraph Satellites["4. 跨端与外部桥接：android/ & integrations/"]
        AND["android/ (69 文件 · Android 0.2.1 悬浮宠)"]
        INT["integrations/ (dsh-pet-bridge / hermes-pet-bridge)"]
    end

    subgraph LocalGames["5. 本地独立游戏：games/ (工作区未追踪)"]
        GM["feiyu_sanguosha (Godot) / feiyu_sanguosha_noname (Noname)"]
    end

    Mods -- "仅通过 HostPorts & Contribution 接入\n(需装入 mods/ + 授信)" --> PORTS
    HOST -- "严格隔离：全仓库仅 5 处 import pet.*" --> LMOD
    INT -. "本地 JSONL / 桥目录只读协同" .-> Mods
    GM -. "各自独立运行与存档，不耦合 petcore" .-> Core
```

### 五大疆域对照表

| 疆域 | 入口与形态 | 当前规模（2026-11-23） | 独立配置/数据目录 | 与 `petcore/` 的真实关系 |
|---|---|---|---|---|
| **`petcore/`（新桌面核心）** | `python -m petcore`；单进程、多宠独立窗口（`MAX_PETS = 99`） | **287 `.py` / 89,619 行**（22 个子包 + 11 个根模块） | `%APPDATA%/dsh-pet-core/`（Linux `~/.config/dsh-pet-core`，macOS `~/Library/Application Support/dsh-pet-core`） | **当前开发主轴**。Core 只负责让桌宠活着、渲染、物理、配置、端口、聊天/语音底座与扩展宿主。 |
| **`examples/petcore-mods/`（可安装扩展）** | 按 `mod.json` 打包、安装到 `<data_root>/mods/<id>` 或 `{app}/mods/<id>` | **91 `.py` / 23,244 行**（12 个扩展） | `<data_root>/feature-data/<owner>/` 与全局/每宠配置 | 承载 AI 对话、Agent 联动、音乐歌词、待办、天气、OCR、QQ 等业务功能，**不得反向越过端口 import core 实现**。 |
| **`pet/`（旧发布线 v4.3.4）** | `python -m pet`；含 `OverlayShell`、`PetSprite`、`ScreenHost` | **220 `.py` / 129,976 行** | `%APPDATA%/dsh-pet-standalone/`（`config-slot-N.json` / `overlay-active-pets.json`） | 保留作迁移源、对照参照与媒体解码底层库。两者**配置格式、窗口拓扑、打包产物完全隔离**。 |
| **`android/` + `integrations/`** | Android 悬浮宠 + Node/Python 外部 Agent 桥 | `android/` 69 文件；`integrations/` 9 文件 | 独立 APK / 外部桥接目录 | `integrations/dsh-pet-bridge` 与 `hermes-pet-bridge` 写入本地事件目录，由 `ai.agent` 或 `CoreHost` 消费；Android 端共享素材与配置思路。 |
| **`games/`（工作区本地游戏）** | 肥鱼三国杀独立 Godot / Noname 工程 | 工作区未追踪独立目录 | 游戏各自目录与存档 | 独立构建与存档，不进入 `petcore/` 主干依赖。 |

### `petcore/` 对旧版 `pet/` 仅存的 5 处耦合（AST 锁死）

整个近 9 万行的 `petcore/` 里，**只有下面 5 处 `import pet.*` 语句**，由 [`tests/test_petcore_architecture.py`](../tests/test_petcore_architecture.py) 强制锁在 [`petcore/media/`](../petcore/media/) 和 [`petcore/content/legacy.py`](../petcore/content/legacy.py) 两个适配层内：

1. [`petcore/content/legacy.py`](../petcore/content/legacy.py) (`pet.frameseq_provision`) — 读取旧版角色目录时复用帧序列可用性/首跑供给判定。
2. [`petcore/media/provision.py`](../petcore/media/provision.py) (`pet.frameseq_provision`) — 后台按预算把 WebM 转为帧序列缓存。
3. [`petcore/media/clip.py`](../petcore/media/clip.py) (`pet.frameseq_clip.FrameSeqClip`) — 帧序列播放后端。
4. [`petcore/media/backends.py`](../petcore/media/backends.py) (`pet.webm_clip.WebMClip`) — WebM 透明视频播放后端。
5. [`petcore/media/backends.py`](../petcore/media/backends.py) (`pet.library.GifClip`) — GIF 回退播放后端。

---

## 第 1 章 · `petcore` 五层架构与 AST 机械红线

把 `petcore/` 的 22 个子包和 11 个根模块按**依赖方向**压成 5 个层级。铁律只有一句话：**上层可以调用下层，下层绝对不能反向 `import` 上层；业务扩展（`builtin/` + `examples/`）只能经 `contracts/` 的端口与 `CoreHost` 通信**。

```mermaid
flowchart TB
    subgraph L4["L4 · 入口与扩展生态"]
        CLI["cli.py / config.py / settings_*.py (11文件 / 4,429行)"]
        BUILTIN["builtin/ (7 内置特性 + demo · 2,466行)"]
        EXMODS["examples/petcore-mods/ (12 可安装扩展 · 23,244行)"]
    end

    subgraph L3["L3 · Qt 外壳与宿主装配 (42,453行)"]
        UI["ui/ (app.CoreHost / PetManager / PetWindow / island / settings / chat / screen)"]
    end

    subgraph L2["L2 · 平台与媒体适配 (12,625行)"]
        PLATFORM["platform/ (32文件 · 9,382行 · 8个零Qt探针 + OS输入/窗口/截图/自启)"]
        MEDIA["media/ (14文件 · 2,129行)"]
        CONTENT["content/ (9文件 · 1,114行)"]
    end

    subgraph L1["L1 · 领域服务与基础设施 (22,933行)"]
        NET["net/ · api/ · account/ (唯一网络出口 & 钥匙串)"]
        DOM["speech/(零Qt) · chat/(零Qt) · island/(零Qt) · interop/"]
        OPS["mods/ · market/ · update/ · community/ · storage/ · migration/ · menu_templates/"]
    end

    subgraph L0["L0 · 纯逻辑核与契约 (零 Qt · 4,219行)"]
        ENGINE["engine/ (21文件 · 2,545行 · 零Qt · 动画/物理/碰撞/几何/状态机)"]
        CONTRACTS["contracts/ (17文件 · 1,674行 · 仅8个标准库 · HostPorts & Contribution)"]
    end

    L4 --> L3
    BUILTIN & EXMODS -. "仅依赖 contracts/ + 允许的 settings 基类" .-> CONTRACTS
    L3 --> L2 --> L1 --> L0
    L3 --> L0
```

### 全部 22 个子包 + 根模块实测清账表

| 层级 | 包路径 | `.py` 文件 / 行数 | 核心模块与职责 | 关键约束（可测） |
|---|---|---:|---|---|
| **L0** | [`petcore/contracts/`](../petcore/contracts/) | 17 / 1,674 | `host.py` (27 `HostPorts`), `contributions.py` (11 kinds), `feature.py`, `content.py`, `capabilities.py`, `worker.py`, `http.py`, `speech.py`, `screen.py`, `api.py`, `chat.py`, `market.py` | **仅允许 8 个标准库**（`dataclasses`, `pathlib`, `typing`, `enum`, `json`, `collections`, `abc`, `__future__`）与同包互引 |
| **L0** | [`petcore/engine/`](../petcore/engine/) | 21 / 2,545 | `catalog.py`, `animation.py`, `behavior.py`, `motion.py`, `geometry.py`, `collision.py`, `edge.py`, `physics.py`, `pointer.py`, `island_field.py`, `keyboard_drive.py`, `head_pat.py`, `spawn.py`, `spin.py`, `squash.py`, `viewport.py`, `pet_state.py`, `enums.py` | **零 PySide6/PyQt**；只能依赖标准库、`engine`、`contracts` |
| **L1** | [`petcore/net/`](../petcore/net/) | 18 / 6,635 | `http.py`, `github_mirrors.py`, `packs.py`, `market.py`, `market_transport.py`, `tts.py`, `websearch.py`, `webhook.py`, `dsh.py`, `bilibili.py`, `aboutme_packs.py`, `ranged.py`, `stream_download.py`, `asr.py`, `errors.py` | **全核三大网络出口之一**（`urllib/http/socket` 允许区）；直连优先 + 有界代理回退 |
| **L1** | [`petcore/api/`](../petcore/api/) | 9 / 2,247 | `chat.py` (1,286 行：SSE `select+read1` / 思考 / 联网兜底), `spec.py`, `store.py` (`api.json`), `credentials.py` (`KeyringCredentials`), `presets.py` | **网络出口之一**；密钥**只进系统钥匙串**，绝不写盘 |
| **L1** | [`petcore/account/`](../petcore/account/) | 4 / 523 | `service.py` (余额查询), `pricing.py` (北京时间 DeepSeek 峰谷算价), `presenter.py` | **网络出口之一**；仅 `net/`/`api/`/`account/` 可导网络库 |
| **L1** | [`petcore/mods/`](../petcore/mods/) | 12 / 2,737 | `loader.py`, `manifest.py`, `feature.py` (`FeatureManager`), `trust.py` (`.trusted`), `install.py` (`open_archive`), `url_install.py`, `state.py` (`mods-state.json`), `workers.py`, `meme_images.py`, `cli.py` | 负责发现、校验、授信、`create_host` 装配、按 owner 停止 |
| **L1** | [`petcore/market/`](../petcore/market/) | 8 / 2,299 | `model.py`, `download.py`, `install.py`, `cli.py` | 静态索引 + 分段下载 + SHA-256 校验 + 回滚；属于 Core 基础设施 |
| **L1** | [`petcore/interop/`](../petcore/interop/) | 5 / 2,198 | `memory.py` (1,442 行：分层人格记忆/相关度裁剪/防泄露脱敏), `external_memory.py` (DSH/外部只读镜像融合), `messages.py`, `persona.py` | AI/DSH/QQ 共享记忆卡片真源 |
| **L1** | [`petcore/migration/`](../petcore/migration/) | 5 / 1,862 | `__init__.py`, `config_data.py`, `sessions.py`, `todos.py`, `accounts.py` | 7 域幂等迁移（标记文件 + `--dry-run` + `--rollback`） |
| **L1** | [`petcore/island/`](../petcore/island/) | 3 / 1,203 | `layout.py` (五态圆点归并 / 呼吸位移 / 折叠档位), `segments.py` (第三方面板段契约) | **零 Qt**；布局数学与状态归并与绘制解耦 |
| **L1** | [`petcore/community/`](../petcore/community/) | 4 / 1,065 | `service.py`, `model.py`, `store.py`, `data/credits.json`, `data/fans.json` | 随包静态快照只读 + 运行期写 `<data_root>/community/` |
| **L1** | [`petcore/update/`](../petcore/update/) | 3 / 838 | `service.py`, `model.py` | 多源 manifest 检测与安装包下载校验 |
| **L1** | [`petcore/speech/`](../petcore/speech/) | 4 / 706 | `service.py` (5 家合成后端路由/preflight), `cache.py`, `asr.py` | **零 Qt**；具体网络请求经 `net/tts.py` |
| **L1** | [`petcore/storage/`](../petcore/storage/) | 3 / 590 | `roots.py` (`location.json` 指针/缓存根绑定/目录搬迁), `config_lock.py` | 目录锁 + 原子写 + 搬迁后保留旧根备份 |
| **L1** | [`petcore/chat/`](../petcore/chat/) | 3 / 523 | `session_store.py`, `history_buckets.py` | **零 Qt**；会话 JSON 存储与 30 天回收站 |
| **L1** | [`petcore/menu_templates/`](../petcore/menu_templates/) | 1 / 1 (+JSON) | `petcore-default-v1.json` | 随包菜单默认结构模板 |
| **L2** | [`petcore/platform/`](../petcore/platform/) | 32 / 9,382 | 8 个零 Qt 探针（`gpu`, `gpu_monitor`, `fps`, `fps_permission`, `sysmon`, `netmon`, `sampling`, `foreground`）+ `desktop.py`, `win.py`, `x11_input.py`, `macos.py`, `input_region.py`, `window_policy.py`, `screens.py`, `screenshot.py`, `hotkeys.py`, `autostart.py`, `session.py`, `fullscreen.py`, `diskmon.py`, `keyboard_state.py`, `bundle.py` | **8 个监控/前景探针严格零 Qt**；跨平台能力矩阵统一由 `desktop.py` 声明 |
| **L2** | [`petcore/media/`](../petcore/media/) | 14 / 2,129 | `library.py`, `clip.py` (`PreciseTimer`), `backends.py`, `webp_clip.py`, `sheet_clip.py`, `provision.py`, `audio_output.py`, `sound.py`, `click_sound.py`, `talk_images.py`, `thumbnails.py`, `fallback.py` | 含 3 处允许的 `import pet.*` 媒体后端适配 |
| **L2** | [`petcore/content/`](../petcore/content/) | 9 / 1,114 | `collect.py`, `legacy.py`, `modcontent.py`, `character_pack.py`, `sprite_pack.py`, `importer.py`, `pack.py`, `model.py` | 含 1 处允许的 `import pet.frameseq_provision`；产标准 `character.<id>` 目录 |
| **L3** | [`petcore/ui/`](../petcore/ui/) | 91 / 42,453 | **主壳** (41 文件 / 18,273 行：`app.py`, `pet_window.py`, `island.py`, `pet_manager.py`, `ports.py`, `bubble.py`, `menu*.py`, `tray.py`…)<br>**设置** (27 文件 / 13,691 行：`dialog.py`, `pages_core.py`, `coverage.py`, `menu_editor.py`…)<br>**聊天** (17 文件 / 8,648 行：`window.py`, `phone_window.py`, `quick.py`, `controller.py`…)<br>**识屏** (6 文件 / 1,841 行：`screen/controller.py`, `overlay.py`, `selection.py`, `ask_window.py`) | **体量最大层（占全包 47.4%）**；所有 Qt 对象必须留在 GUI 线程；不得直接 import 网络库（用 `net/`/`api/`/`account/` 封装） |
| **L4** | [`petcore/` 根模块](../petcore/) | 11 / 4,429 | `cli.py`, `config.py`, `settings_schema.py`, `settings_cli.py`, `settings_reset.py`, `paths.py`, `log.py`, `performance.py` | 290 配置键唯一真源（`DEFAULTS`）+ 10 条 CLI 分发入口 |
| **L4** | [`petcore/builtin/`](../petcore/builtin/) | 10 / 2,466 | 7 个 `CORE_FEATURE_IDS` + `core.feature-demo` | 运行时不得 import `petcore.net`/`api`/`account`/`platform`/`ui`（受信设置页文件例外） |

### 9 条 AST 机械守卫（[`tests/test_petcore_architecture.py`](../tests/test_petcore_architecture.py)）

`test_petcore_architecture.py` 用 Python `ast` 解析所有相对与绝对 `import`（不是简单的正则 grep），直接锁死 9 条边界：
1. `test_engine_is_qt_free`：`engine/` 禁止导入 `PySide6` / `PyQt5` / `PyQt6` / `shiboken6`。
2. `test_island_speech_chat_are_qt_free`：`island/`、`speech/`、`chat/` 三包必须在无 GUI Worker 中可用，禁止任何 Qt 导入。
3. `test_platform_probes_are_qt_free`：8 个探针（`gpu`、`gpu_monitor`、`fps`、`fps_permission`、`sysmon`、`netmon`、`sampling`、`foreground`）禁止 Qt。
4. `test_engine_only_depends_on_stdlib_and_contracts`：`engine/` 对内部模块只允许引用 `petcore.engine` 与 `petcore.contracts`。
5. `test_contracts_are_stdlib_plus_contracts`：`contracts/` 只允许 8 个标准库根模块 + 自身。
6. `test_pet_import_is_confined_to_media_and_legacy`：`import pet.*` 只允许 `petcore/media/` 与 `petcore/content/legacy.py`。
7. `test_no_network_stack_in_core`：`urllib`、`http`、`socket`、`requests`、`aiohttp`、`httpx` 只允许出现在 `net/`、`api/`、`account/`。
8. `test_engine_public_modules_exist`：锁死 7 个引擎公共模块名存在（`enums`/`geometry`/`catalog`/`animation`/`behavior`/`motion`/`pet_state`）。
9. `test_mods_use_ports_not_core_transport`：`builtin/` 与 `examples/petcore-mods/` 禁止导入 `petcore.net`、`petcore.api`、`petcore.account`、`petcore.platform`，也不得在非 `settings_page.py` 中导入 `petcore.ui`（`petcore.ui.settings` 基类仅限设置页）。

---

## 第 2 章 · 五条端到端黄金运行链路

看懂下面 5 条贯穿各层的端到端主链路，就掌握了整个软件 90% 的运行机制。

### 链路 A：冷启动与首帧后 120ms 三拍异步装配

为什么桌宠能很快先出现在屏幕上、几百毫秒后菜单与灵动岛才补齐？核心在于 `CoreHost.attach_window_shell`（首帧前最小壳）与 `CoreHost.feature_load_steps`（首帧后三拍让出事件循环）的切分。

```mermaid
flowchart LR
    M["1. petcore/cli.py:main()\n解析子命令/参数 & --root"] --> C["2. Config.load(root)\n--check 时 persist=False 只读"]
    C --> P["3. desktop.prepare_environment()\n& startup_problem() (xcb检查等)"]
    P --> R["4. ui/app.py:run()\nQApplication + QLockFile 单实例锁"]
    R --> H["5. CoreHost.__init__()\n装配 Scheduler/Audio/Memory/Api/Speech/Chat/MenuModel\n& load_content() (assets + mods)"]
    H --> PM["6. PetManager.create_primary()\n创建主宠 PetWindow + 首帧 show()"]
    PM --> AT["7. attach_window_shell()\n仅注入 HostPorts(22/27) & restore() 子宠"]
    AT --> T120["8. QTimer.singleShot(120ms)\n让主窗口完成首帧绘制"]
    T120 --> S1["拍1: load_builtins()\n7个内置 + demo"]
    S1 -- "singleShot(0)" --> S2["拍2: load_user_mods()\n已授信且enabled的feature"]
    S2 -- "singleShot(0)" --> S3["拍3: publish()\n注册扩展菜单 & 构造灵动岛"]
    S3 --> BG["9. 全屏监测(1Hz) / 配置监听(2s) / 后台首跑供给 / SessionWatcher"]
```

关键源码路标：
- 子命令路由与无头构建门：[`petcore/cli.py`](../petcore/cli.py) (`main`, `_check`)
- 最小壳与三拍加载器：[`petcore/ui/app.py`](../petcore/ui/app.py) (`CoreHost.__init__`, `attach_window_shell`, `feature_load_steps`, `run`)
- 角色内容与帧序列收集：[`petcore/content/collect.py`](../petcore/content/collect.py) (`collect_characters`)

### 链路 B：桌宠渲染、交互、物理与双碰撞通道

```mermaid
flowchart TB
    IN["鼠标/键盘/拖拽事件\nPetWindow (petcore/ui/pet_window.py)"] --> PA["PointerArbiter (engine/pointer.py)\nWindows仅左键穿透: 左单击SendInput转发 / 左长按拖动 / 右键=点击或菜单"]
    IN --> KB["KeyboardDrive (engine/keyboard_drive.py)\nGetAsyncKeyState轮询 + move_segments分段收尾"]
    PA -- "拖/抛" --> MC["MotionController (ui/motion.py)\n拖动倾斜(±7°) + 弹簧抛掷(_tick_throw) + 接触沿Q弹"]
    PA -- "摸头/点击" --> HP["HeadPatTracker / EffectController\nQ弹(squash) + 黄金回旋 + 击飞旋转(additively)"]
    MC & HP --> CLAMP["出口统一收口: PetWindow._clamp_position()\nbody_local_rect() + clamp_to_screen/screens()"]
    ISLAND["DynamicIsland (ui/island.py)\n几何变化 / 拖拽采样"] --> IF["IslandField (engine/island_field.py + ui/island_collision.py)\n同步硬墙 + 事件驱动拍飞 (零定时器)"]
    IF -- "推出被压桌宠也走同一出口" --> CLAMP
    PM["PetManager._tick_collision()\n仅 ≥2 宠开 16ms 定时器\n矩形粗筛 → 内切三圆链(engine/collision.py)"] --> CLAMP
    CLAMP --> PAINT["paintEvent() & is_transparent_at()\n逆变换顺序严格一致：先 Q 弹逆变换，再旋转逆变换\n按 _mirrored() 水平镜像；原生帧不预缩放"]
```

关键不变式（高频踩坑区）：
1. **贴边/摆放唯一锚点是 `body_box`**（来自角色 `manifest.json`，缺失才回退整窗），不允许用整窗 `content_size()` 贴边，否则透明边距会把桌宠推离屏幕边缘。
2. **`paintEvent()` 与 `is_transparent_at()` 必须互逆**（先 Q 弹逆变换、再旋转逆变换），否则边缘探头/旋转 45° 时会出现“看得见点不到”。
3. **碰撞与岛墙两条规则分开**：多宠互撞在 `PetManager` 的 16ms tick 中结算（单宠直接停表，先按身体框粗筛再跑 `engine/collision.py` 内切三圆链）；灵动岛是挂在 `_clamp_position()` 上的**同步硬墙**，漫游前预采样目标点必须传 `settle=False`，否则静止桌宠会被凭空拍飞。

### 链路 C：配置真源、菜单与设置闭环

```mermaid
flowchart LR
    DEF["唯一真源: petcore/config.py\nDEFAULTS = 290 键\n(185 全局 + 105 每宠)"] --> SC["ScopedConfig(global_cfg, pet_cfg)\n主宠读/写 config.json\n子宠按全局表路由到 config-pet-N.json"]
    DEF --> SCH["只读镜像: petcore/settings_schema.py\n(290 SettingSpec)\n驱动 petcore settings CLI"]
    SC <--> DLG["SettingsDialog (ui/settings/dialog.py)\n非模态 · 11个侧栏页\n实时16ms预览 (persist=False)"]
    DLG -- "保存 / 标题栏X" --> SAVE["config.save() 落盘\n目录锁保护 (config_lock.py)"]
    DLG -- "取消 / Esc" --> ROLL["恢复打开时 _snapshot 并重应用"]
    DLG -- "重置本宠 / 重置全局" --> RST["settings_reset.py\n写盘后直接 done(Accepted)\n跳过_commit防写回旧控件"]
    SC --> MENU["MenuModel + menu_layout.resolve()\n默认模板 petcore-default-v1.json\n+ 扩展 Contribution(menu)"]
    MENU --> COV["防遗漏守卫: coverage.py\n25 个 Core 菜单项一一对应设置入口\n(modern_settings 豁免)"]
```

- 外部进程通过 `petcore settings get/set`（[`petcore/settings_cli.py`](../petcore/settings_cli.py)）修改配置时带目录锁与回读；运行中的 `CoreHost` 每 2 秒监听配置改动，若设置窗正打开则延后生效，避免覆盖用户正在编辑的草稿。

### 链路 D：Core + Mod 扩展加载与跨线程通信

```mermaid
sequenceDiagram
    participant Loader as mods/loader.py
    participant Trust as mods/trust.py
    participant FM as mods/feature.py (FeatureManager)
    participant Mod as Mod entrypoint:create_host
    participant Ports as HostPorts (ui/ports.py)
    participant UI as CoreHost / GUI 线程

    Loader->>Loader: 按数据目录 → 安装目录 → 仓库 → 额外目录扫描 (同id后者覆盖)
    Loader->>Trust: 校验 mod.json / 路径逃逸 / allow_feature_mods 或 .trusted
    FM->>Mod: 在 GUI 线程调用 create_host(FeatureContext)
    Mod-->>FM: 返回 FeatureDefinition(contributions, runtime_factory, settings_factory, view_factories)
    FM->>Mod: runtime.start() (可开后台线程执行阻塞任务)
    Note over Mod,Ports: mod 只通过 context.ports 访问能力 (22 已注入 / 5 为 None)
    Mod->>Ports: 后台线程完成后调用 ports.scheduler.call_later(0, cb)
    Ports->>UI: QtScheduler 信号排队到 GUI 主线程执行 cb() (冒泡/刷新菜单/更新Chat)
```

### 链路 E：AI 对话、本地模型、语音与联动全景

```mermaid
flowchart TB
    subgraph ChatMods["业务编排在 Mod / 联动方"]
        AICHAT["examples/petcore-mods/ai.chat\n人设/系统提示词(≤20000)/记忆视图/翻译/主动识屏"]
        AIAGENT["examples/petcore-mods/ai.agent\nDSH & Agent 六态事件聚合"]
        IMQQ["examples/petcore-mods/im.qq\nOneBot Webhook 双向消息"]
        OCR["examples/petcore-mods/tool.ocr\n随包 RapidOCR (+145MB常驻)"]
    end

    subgraph CoreUI["UI 窗口与通道在 Core"]
        WIN["ChatWindow (双栏) / PhoneChatWindow (380/440窄窗+常驻栏)\nQuickChatBubble (快捷气泡)"]
        SCR["ScreenAskController + 截图选区与品牌图标"]
        PG["PresentationGate\nbegin_scene/refresh_scene/hide(owner) 防冒泡互抢"]
    end

    subgraph CoreSvc["底层服务与联网全在 Core (零暴露密钥)"]
        AC["api/chat.py\nSSE select+read1(防慢首字毒化) / 思考参数 / 联网失败纯API兜底"]
        MEM["interop/memory.py + external_memory.py\n分层记忆 + DSH/外部只读融合"]
        SP["speech/service.py + net/tts.py\n5后端: edge / sapi / doubao / mimo / local(含gpt_sovits)"]
        NET["net/http.py + github_mirrors.py + KeyringCredentials\n系统钥匙串存 Key · 直连优先 · 局部显式路由不污染全局"]
    end

    AICHAT -->|"HostPorts.chat / quick_chat / screen_ask / api / memory"| WIN & SCR & AC & MEM
    AIAGENT -->|"HostPorts.presentation / pets / storage"| PG
    IMQQ -->|"HostPorts.webhook / chat / credentials"| CoreSvc
    OCR -->|"HostPorts.screen_ask / resources"| SCR
    AC & SP --> NET
```

---

## 第 3 章 · 桌宠核心引擎与跨平台深拆

### 3.1 `engine/` 21 个纯逻辑模块分工

`petcore/engine/` 没有任何 Qt 依赖，可在无头环境毫秒级单测全部几何与状态演算：

| 子域 | 模块文件 | 核心职责 |
|---|---|---|
| **动画与目录** | `enums.py`, `catalog.py`, `animation.py`, `animation_policy.py`, `behavior.py` | 定义 `GraphType`（含不进随机池的 `EVENT` 与工作锁 `WORK`）、`AnimatType`、`ModeType`；`AnimationPlayer` 推进节拍；`BehaviorDirector` 按 `anim_weight_idle/turn/act/move` 权重掷骰 |
| **空间与位置** | `geometry.py`, `motion.py`, `pet_state.py`, `viewport.py`, `spawn.py` | `body_local_rect()` 算身体框；`clamp_to_screen()` / `clamp_to_screens()` 钳制；`move_position_at_frame()` 按 clip 帧号与 `move_curves` 同步位移；`choose_spawn_position()` 逐圈找子宠落座空位 |
| **物理与互动** | `physics.py`, `pointer.py`, `edge.py`, `collision.py`, `island_field.py`, `keyboard_drive.py`, `head_pat.py`, `feeding.py`, `spin.py`, `squash.py` | 拖拽倾斜/抛掷弹跳；`PointerArbiter` 穿透短按/长按仲裁；`edge_side_at_rest` 与探头旋转投影；三圆链多宠碰撞；胶囊体育场岛墙几何；WASD 分段与摔倒收尾；摸头/喂食/黄金回旋/Q 弹参数 |

### 3.2 `media/` 四级播放回退与 `PetWindow` 控制器拼装

1. **素材与后端回退链**（[`petcore/media/clip.py`](../petcore/media/clip.py)、[`library.py`](../petcore/media/library.py)、[`backends.py`](../petcore/media/backends.py)）：
   - 优先级：**WebP 帧序列 (`frameseq_dir`) / 精灵表 (`SheetSpec` in `sheet_clip.py` / `webp_clip.py`) → WebM (`pet.webm_clip`) → GIF (`pet.library.GifClip`)**；
   - 帧序列必须用 `PreciseTimer`（Windows `CoarseTimer` 15.625ms 颗粒会把 2x 48fps 量化掉成 32fps）；`renderer.frame_pixmap()` 不每帧预缩放，缩放/镜像交由 `paintEvent` 的 `QPainter` 完成。
2. **`PetWindow`（[`petcore/ui/pet_window.py`](../petcore/ui/pet_window.py)）由 6 个专注控制器协同驱动**：
   - `MotionController`（[`ui/motion.py`](../petcore/ui/motion.py)）：拖动物理、拖动倾斜、抛掷；
   - `EdgeProbeController`（[`ui/edge_probe.py`](../petcore/ui/edge_probe.py)）：贴边 0.55/0.82 探头曝光与 ±45° 旋转状态机；
   - `EffectController`（[`ui/effects.py`](../petcore/ui/effects.py)）：点击/撞边/落地 Q 弹、黄金回旋、探头被撞击飞彩蛋；
   - `SlingshotController`（[`ui/slingshot.py`](../petcore/ui/slingshot.py)）：拖拽中右键拉弓发射；
   - `FeedingController`（[`ui/feeding.py`](../petcore/ui/feeding.py)）：拖入文件喂食互动；
   - `EasterEggController`（[`ui/easter_egg.py`](../petcore/ui/easter_egg.py)）：彩蛋独立展示。

### 3.3 灵动岛分层（`island/` + `ui/island.py`）

- **布局纯计算在 [`petcore/island/`](../petcore/island/)（零 Qt）**：`segments.py` 定义第三方指标段声明、超宽降级与四态；`layout.py` 计算五态小圆点归并（优先级：`error(8s TTL)` > `pending` > `working` > `hidden` > `done(4s)` > `idle`，多来源不互相覆盖）、折叠档位、5 秒整数像素呼吸位移。
- **绘制与碰撞接线在 [`petcore/ui/island.py`](../petcore/ui/island.py) & [`island_collision.py`](../petcore/ui/island_collision.py)**：内容位图缓存与 130ms 淡化隔离（采样值与窗口宽度禁止进入结构键）；仅在 `working` 可见未展开时开启 33ms 声纳定时器；C 盘空间（`platform/diskmon.py`）与 GPU/FPS 探针只在展开或可见未停靠时采样。

### 3.4 三端平台能力矩阵（[`petcore/platform/desktop.py`](../petcore/platform/desktop.py)）

| 能力 ID | 中文名 | Windows | Linux (`xcb` / XWayland) | macOS (Cocoa) | 备注与源码落点 |
|---|---|---|---|---|---|
| `desktop_input` | 桌宠定位与逐像素穿透 | 支持（含仅左键穿透 `SendInput`） | 支持（XFixes ShapeInput，**原生 Wayland 不支持**，需 `QT_QPA_PLATFORM=xcb`） | 支持（NSWindow `ignoresMouseEvents`，整窗穿透） | `win.py` / `x11_input.py` / `macos.py` / `input_region.py` |
| `autostart` | 登录自启 | 注册表 | 用户级 XDG `.desktop` | 用户级 LaunchAgent | `platform/autostart.py`（区分 `sys.frozen`） |
| `screen_capture` | 截图与识屏 | 支持 | 支持 | 需先检查系统录屏权限 | `platform/screenshot.py` / `macos.py` |
| `global_hotkeys` | 全局快捷键 (`toggle_pet`) | 支持 (`RegisterHotKey`) | 不支持 | 不支持 | `platform/hotkeys.py` |
| `fullscreen_detection` | 全屏自动隐藏 (1Hz) | 支持（连拍 2 次确认） | 不支持 | 不支持 | `platform/fullscreen.py` / `ui/fullscreen_hide.py` |
| `foreground_window` | 前台窗口识别 | 支持 | 不支持 | 不支持 | `platform/foreground.py` |
| `microphone` | 系统麦克风 (ASR) | 支持 | 不支持 | 不支持 | `platform/mic.py` / `asr_windows.py` |
| `system_speech` | 系统语音 (SAPI) | 支持 | 不支持 | 不支持 | `platform/sapi.py` |
| `system_media` | 系统媒体识别 (SMTC) | 支持（专用线程+0.5s超时自愈） | 不支持 | 不支持 | `media.music` 消费 |
| `gpu` | GPU 占用监控 | 支持 (PDH) | 不支持 | 不支持 | `platform/gpu.py` / `gpu_monitor.py` |
| `game_fps` | 游戏帧率 | 支持（随包 PresentMon；权限不够报 access denied） | 不支持 | 不支持 | `platform/fps.py` / `fps_permission.py` |

---

## 第 4 章 · Core + Mod 扩展生态与分工判据

### 4.1 `HostPorts`（27 声明 / 22 实装 / 5 恒 `None`）与 `Contribution`（11 声明 / 3 生效）

定义于 [`petcore/contracts/host.py`](../petcore/contracts/host.py)，装配于 [`petcore/ui/ports.py`](../petcore/ui/ports.py)`::build_ports()`：

| 类别 | 已注入的 22 个端口 | 运行期恒为 `None` 的 5 个端口及替代方式 |
|---|---|---|
| **展示与交互** | `presentation`, `pets`, `interaction`, `quiet`, `reminders`, `audio` | `commands` → 改为在 `runtime.commands` 字典暴露 |
| **数据与配置** | `storage`, `credentials`, `resources`, `config` | `menu` → 改为在 `FeatureDefinition` 返回 `Contribution(kind="menu")` |
| **AI、通信与识屏** | `http`, `api`, `chat`, `quick_chat`, `screen`, `screen_ask`, `speech`, `memory`, `webhook` | `windows` → 扩展在菜单回调自建 `QDialog`/`QWidget` |
| **系统与调度** | `scheduler` (**唯一允许跨线程调用**), `system`, `worker` | `input` → 拖文件改走 `interaction.on_drop` |
| **能力校验** | — | `capabilities` → 目前仅在 `mod.json` 做静态展示与 `--check` 汇总，无运行期拦阻 |

`Contribution`（[`petcore/contracts/contributions.py`](../petcore/contracts/contributions.py)）白名单含 11 种，当前有真实 UI 消费点的仅 **3 种**（由 Python 入口 `create_host()` 动态返回，而非 `mod.json` 静态填写）：
1. `menu` → `FeatureManager.menu_contributions()` → 合并进 `MenuModel`（默认落进「扩展」子菜单）。
2. `settings_page` → `FeatureManager.settings_pages()` → 内置带 `host_page` 的入 Core 页，其余入「扩展管理」左侧竖向导航（`ui/settings/page_extensions.py`）。
3. `chat_view` → `FeatureManager.chat_views()` + `view_factories` → 注入聊天窗口顶栏/手机模式栏（当前由 `ai.chat` 记忆页与 `tool.ai-browser` 网页 AI 使用）。
*(其余 8 种 `command` / `hotkey` / `card` / `phrases` / `sound` / `theme` / `seasonal` / `install_hook` 仅在清单校验白名单中保留，暂无消费者。)*

### 4.2 全部 20 个扩展全表（7 Core 内置 + 1 接缝示例 + 12 示例 Mod）

| 分组 | ID (`mod.json`) | 中文名 / 版本 | 行数 (`.py`) | 生效贡献 & 归属页 | 实际使用的 `HostPorts` |
|---|---|---|---:|---|---|
| **Core 内置** | `fun.click-talk` | 点击台词 / 1.1.0 | 328 | `settings_page` → 嵌入 `interaction` 页 | `presentation` |
| **Core 内置** | `fun.self-talk` | 自言自语 / 1.2.0 | 1,241 | `settings_page` → 嵌入 `interaction` 页 | `presentation`, `scheduler` (+ `speech`/配图走 `host`) |
| **Core 内置** | `tool.quiet-mode` | 免打扰 / 1.0.0 | 265 | `menu`, `settings_page` → 嵌入 `interaction` | `quiet` (经 `host`) |
| **Core 内置** | `tool.quick-launch` | 快捷启动 / 1.0.0 | 164 | `menu`, `settings_page` → 嵌入 `menu` | `presentation` |
| **Core 内置** | `tool.links` | 链接与项目主页 / 1.0.0 | 150 | `menu`, `settings_page` → 嵌入 `about` | —（调用系统打开链接） |
| **Core 内置** | `tool.memory-trim` | 回收内存 / 1.0.0 | 132 | `menu`, `settings_page` → 嵌入 `about` | `presentation` |
| **Core 内置** | `tool.network-info` | 本机网络信息 / 1.0.0 | 124 | `menu`, `settings_page` → 嵌入 `about` | `presentation` |
| **接缝示例** | `core.feature-demo` | 功能接缝示例 / 1.0.0 | 62 | `menu` (设置进「基础扩展」) | `presentation` |
| **示例 Mod** | `media.music` | 音乐 / 1.4.0 | 6,938 | `menu`, `settings_page` | `config`, `storage`, `presentation`, `pets`, `scheduler`, `http` |
| **示例 Mod** | `ai.chat` | AI 对话 / 1.6.0 | 5,509 | `menu`, `settings_page`, `chat_view` (记忆) | `api`, `chat`, `quick_chat`, `config`, `presentation`, `scheduler`, `screen`, `screen_ask`, `memory`, `quiet`, `storage` |
| **示例 Mod** | `ai.agent` | Agent 联动 / 1.1.0 | 2,520 | `menu`, `settings_page` | `scheduler`, `config`, `presentation`, `storage`, `pets`, `audio`, `resources` |
| **示例 Mod** | `fun.festival` | 节日提醒 / 1.1.0 | 1,793 | `menu`, `settings_page` | `pets`, `presentation`, `reminders`, `scheduler`, `speech`, `storage` |
| **示例 Mod** | `voice.chime` | 语音报时 / 1.1.1 | 1,153 | `menu`, `settings_page` | `config`, `presentation`, `speech`, `quiet`, `scheduler` |
| **示例 Mod** | `tool.ai-browser` | AI 网页 / 2.0.0 | 1,139 | `menu`, `settings_page`, `chat_view` (网页) | `chat`, `presentation`, `storage`, `config` |
| **示例 Mod** | `tool.weather` | 天气 / 1.0.0 | 988 | `menu`, `settings_page` | `config`, `presentation`, `scheduler`, `http` |
| **示例 Mod** | `fun.divination` | 抽签 / 1.1.0 | 971 | `menu`, `settings_page` | `interaction`, `pets`, `presentation`, `quiet`, `reminders`, `scheduler`, `speech`, `storage` |
| **示例 Mod** | `im.qq` | QQ 互通 / 0.1.0 | 805 | `settings_page` | `webhook`, `credentials`, `chat`, `config`, `scheduler`, `http`, `api`, `memory`, `presentation` |
| **示例 Mod** | `reminder.todo` | 待办提醒 / 1.1.0 | 619 | `menu`, `settings_page` | `pets`, `presentation`, `reminders`, `scheduler`, `speech`, `storage` |
| **示例 Mod** | `tool.file-reader` | 文件解读 / 1.0.0 | 518 | `menu`, `settings_page` | `interaction`, `presentation`, `scheduler`, `api`, `chat`, `config` |
| **示例 Mod** | `tool.ocr` | 本地 OCR / 1.0.0 | 291 | 无菜单/设置（向 `screen_ask` 注册后端） | `resources`, `screen_ask` |

### 4.3 「新功能该进 Core 还是做成 Mod」决策树

- **进 Core（`petcore/`）**：需要操作主窗口/托盘/原生 OS 句柄/透明穿透；需要提供共享基础设施（HTTP 出口、钥匙串、TTS 合成、聊天窗口骨架、截图遮罩、市场下载）；或者不装它桌宠本身无法正常存活。
- **进 Core 内置特性（`petcore/builtin/features/`）**：属于基础通用桌面陪伴能力（`CORE_FEATURE_IDS` 7 项），需要无条件启动且内嵌到 Core 既有设置页（带 `host_page`），不该暴露卸载入口。
- **做可安装 Mod（Feature Mod）**：独立业务玩法或第三方联动（音乐、天气、待办、占卜、节日、AI 编排、Agent 桥、QQ、OCR、网页），只需通过 `HostPorts` 与 3 个贡献槽位即可完成。
- **做角色内容包（Content Mod，`character.<id>`）**：纯动画视频/帧序列/精灵表 + `manifest.json`，零 Python 代码（含可执行后缀会被校验器拒绝）。

---

## 第 5 章 · 数据目录、存储真源与七域迁移地图

### 运行时 `<data_root>` 全景树

```text
<引导指针位置：Windows %APPDATA%/dsh-pet-core/location.json 或绿色版 <exe>/location.json>
  └─ 若用户未搬迁且无 --root/--instance，默认指向同名目录：
<data_root>/
├── config.json                  # 全局配置(185键) + 主宠(slot 0)每宠配置(105键) + active_pets + menu_layout
├── config-pet-N.json            # 子宠(slot 1..98)独立每宠配置（不存全局键；播种不复制位置/屏幕/朝向）
├── api.json                     # AI 服务规格列表（只存 URL/model/协议，绝不存 API Key）
├── mods-state.json              # 已停用的扩展 ID 集合
├── petcore.lock                 # QLockFile 单进程实例锁
├── mods/                        # 用户安装或从 URL/ZIP 导入的 feature/content 包
│   └── <id>/mod.json
├── feature-data/
│   └── <owner>/                 # 扩展私有持久化数据（经 StoragePort.data_dir 分配；卸载扩展时不删）
├── chat/                        # 会话 JSON 与 30 天回收站（petcore/chat/session_store.py）
├── memory/                      # 分层人格记忆卡片（petcore/interop/memory.py）
├── community/                   # 运行期刷新的粉丝/致谢缓存与唯一签名字库 signature.png + signature.json
├── logs/petcore.log             # 轮转运行日志
└── cache/                       # （可随 cache_root 指针拆到别的盘）TTS 音频缓存、动画缩略图缓存、市场下载缓存
```
*(说明：Windows 安装器随附勾选的官方扩展落在 `{app}/mods/<id>/` 并自带 `.trusted` 标记，由 [`petcore/paths.py`](../petcore/paths.py)`::install_mods_dir()` 与用户 `mods/` 并列扫描；所有机密凭据统一存入系统钥匙串 [`KeyringCredentials`](../petcore/api/credentials.py)，当前 4 类 owner 为 `core.api`、`core.web_search`、`speech.<provider>`、`community.bilibili` 以及 `im.qq`。)*

### 旧数据七域迁移（[`petcore/migration/`](../petcore/migration/)）

支持 `--dry-run` 预演、完成标记幂等防重跑、以及 `--rollback` 按备份回退。覆盖 7 个数据域：
`config`（全局基础配置）→ `slots`（旧 `config-slot-N.json`）→ `active_pets` → `sessions`（聊天记录）→ `todos`（待办）→ `api`（服务列表）→ `credentials`（导入钥匙串）。

---

## 第 6 章 · 打包构建、CLI 诊断与测试守卫体系

### 6.1 `python -m petcore` 全量 10 条入口（[`petcore/cli.py`](../petcore/cli.py)）

| 命令 | 作用 |
|---|---|
| `python -m petcore [--root DIR] [--character ID] [--allow-feature-mods]` | 正常启动桌面宠物 GUI（支持 `--portable`、`--instance NAME`、`--frameseq auto\|off\|only`） |
| `python -m petcore --check [--strict] [--out report.json]` | **只读无头自检**（绝不写配置/不迁 slot）：输出角色、clip 后端、mod 诊断、每日台词池、语音/凭据可用性、桌面能力；`--strict` 用于打包构建门 |
| `python -m petcore settings get\|set\|list\|schema ...` | 公开设置接口（带目录锁与回读验证，status 键只读） |
| `python -m petcore mods list\|validate\|install\|enable\|disable\|uninstall ...` | 命令行校验与管理扩展包 |
| `python -m petcore market ...` | 插件市场索引查询与安装 |
| `python -m petcore update check\|download\|status` | 检测与下载 Core 更新包（走镜像回退策略） |
| `python -m petcore migrate [--dry-run] [--force] [--rollback]` | 从旧版 `pet/` 数据目录执行或回滚七域迁移 |
| `python -m petcore pack-character <src> --out <dir>` / `pack-legacy <id> --out <dir>` | 把素材目录打包为标准 `character.<id>` content mod |
| `python -m petcore autostart on\|off\|status` | 管理当前数据根的开机自启（区分源码与 `sys.frozen`） |
| `python -m petcore provision [character]` | 同步跑一轮 WebM → WebP 帧序列转换供给 |

### 6.2 三平台构建脚本与当前诚实边界

| 平台 | 构建入口 | 输出产物 | 实测状态与边界（截至 2026-11-23） |
|---|---|---|---|
| **Windows** | [`scripts/build_petcore.ps1`](../scripts/build_petcore.ps1) + [`packaging/petcore.iss`](../packaging/petcore.iss) + [`dsh-pet-core.spec`](../dsh-pet-core.spec) | onedir 目录 + Inno Setup 安装包 | 需 `verify_presentmon.py` + `--check --strict` + 签名；本机 SAC 强制模式会拦截新建未认证 exe（源码运行完全正常） |
| **Linux** | [`scripts/build_petcore_linux.sh`](../scripts/build_petcore_linux.sh) | `dsh-pet-core-linux-x86_64.tar.gz` | Ubuntu 22.04 基线（PySide6 6.11.3），含 Fcitx 插件校验与 ELF/GIO 隔离；已验 Ubuntu 24.04 GNOME Wayland+xcb |
| **macOS** | [`scripts/build_petcore_macos.sh`](../scripts/build_petcore_macos.sh) | 目标 `dsh-pet-core-macos-arm64.app.zip` | Intel macOS 15.8.2 / Qt 6.12.0 源码验收通过；缺 Apple Silicon 真机验证 arm64 `.app` 与公证 |

### 6.3 自动化防回归守卫家族（235 个 `test_petcore_*.py`）

改完任何模块后，**先跑对应守卫再提交**：
- **分层与边界**：`tests/test_petcore_architecture.py`（9 项 AST 守卫）
- **文档与索引同步**：`tests/test_petcore_docs.py`、`tests/test_pr_report_discipline.py`、`tests/test_desktop_pet_features.py -k external_brand`
- **设置与菜单契约**：`tests/test_petcore_settings_coverage.py`、`tests/test_petcore_settings_cli.py`、`tests/test_petcore_settings.py`、`tests/test_petcore_settings_search.py`
- **内置与示例扩展合约**：`tests/test_petcore_builtin_mods.py`、`tests/test_petcore_example_mods.py`、`tests/test_petcore_mods_trust.py`、`tests/test_petcore_mods_reload.py`
- **关键链路与打包门**：`tests/test_petcore_cli.py`、`tests/test_petcore_migration*.py`、`tests/test_petcore_posix_*.py`

---

## 第 7 章 · 管住 AI 的 12 条架构审查红线清单

每次让 AI 改完代码，**按这 12 条过一遍即可挡掉 95% 的架构腐化与隐蔽 Bug**：

1. **零 Qt 与零网络边界**：AI 是否在 `engine/`、`island/`、`speech/`、`chat/` 或 8 个 `platform` 探针里偷偷 `import PySide6`？是否在 `ui/` 或 mod 里直接 `import urllib/requests`？（验证：`test_petcore_architecture.py`）
2. **Mod 端口与判空纪律**：AI 写的 mod 是否绕过 `HostPorts` 直接 `import petcore.net/api/account/platform/ui`？调用可选端口前是否判空？（5 个端口恒为 `None`）
3. **密钥零落盘**：AI 是否把 API Key、OneBot token、B 站 SESSDATA 写入了 `config.json`、`api.json` 或日志？必须全部走 `KeyringCredentials`。
4. **菜单项与设置页一一对应 + 扩展不写死**：Core 新增菜单项必须在 `ui/settings/coverage.py` 登记并在设置页做出入口；属于扩展的菜单只能通过 `Contribution(kind="menu")` 注册成 `<owner>:<id>`，严禁写进 `core_items()`。（验证：`test_petcore_settings_coverage.py`）
5. **配置键作用域与 Schema 同步**：新增设置键是否同时进了 `config.py::DEFAULTS`、判断清楚是否该进 `GLOBAL_CONFIG_KEYS`（全局 vs 每宠 105 键）、并补进 `settings_schema.py`？（验证：`test_petcore_settings_cli.py`）
6. **身体框 `body_box` 与逆变换顺序**：位置钳制/贴边/落位/探头必须用 `body_local_rect()`；`paintEvent()` 与 `is_transparent_at()` 的逆变换顺序必须严格同为「先 Q 弹逆变换，再旋转逆变换」。
7. **跨线程回 GUI 唯一通道**：后台 HTTP/TTS/解码线程严禁触碰任何 Qt Widget 或窗口方法，必须走 `ports.scheduler.call_later(...)` 切回主线程，并带代次号/取消守卫防迟到覆写。
8. **展示会话闸门与非置顶层级**：持续气泡（歌词等）必须走 `PresentationPort.begin_scene/refresh_scene/hide(owner)`；非置顶气泡不许裸调 `show()`/`raise_()` 抢前台；右键菜单统一走 `show_context_menu`。
9. **帧节拍与空闲零空转**：帧序列动画保持 `PreciseTimer`；禁止每帧预缩放或新开无条件常驻定时器（隐藏/锁屏/单宠时必须停表或降频，如 `PetManager` 单宠不跑碰撞表）。
10. **代理路由与本地直连**：本地 TTS 保持 `direct_only=True`；单次 `prefer_direct` 不得污染进程级直连结论；GitHub 索引清单与无摘要 ZIP 绝不走第三方公益加速镜像。
11. **手机对话窗与多宠兼容**：对话窗新功能必须同步覆盖桌面顶栏与手机版 `⋮` 菜单且保持 `phone_view_bar` 跨页常驻；交互监听（点击/拖放）必须适配 `PetManager.spawn()` 生成的子宠。
12. **改动收口与禁词检查**：改完 `petcore/` 必须追加 `docs/PETCORE-LOG.md` 的 `LNNN` 与 `docs/PETCORE-LOG-INDEX.md` 索引行，且产物文案/文档不得出现违禁外部品牌词。（验证：`test_petcore_docs.py` + `-k external_brand`）

---

## 第 8 章 · 动手改代码定位地图（Task Router）

| 我想修改或排查… | 先去读/改哪几个文件 | 关键类 / 函数入口 | 改完先跑的聚焦测试 |
|---|---|---|---|
| **加一个全局/每宠配置键** | `petcore/config.py`, `petcore/settings_schema.py` | `DEFAULTS`, `GLOBAL_CONFIG_KEYS`, `SETTINGS` | `pytest -q tests/test_petcore_settings_cli.py` |
| **加一个 Core 右键菜单项** | `petcore/ui/menu_actions.py`, `petcore/ui/settings/coverage.py`, `petcore/menu_templates/petcore-default-v1.json` | `core_items()`, `CORE_MENU_SETTINGS_COVERAGE` | `pytest -q tests/test_petcore_settings_coverage.py` |
| **改右键菜单样式 / 编辑器 / 图标** | `petcore/ui/menu.py`, `menu_model.py`, `menu_layout.py`, `menu_style.py`, `icons.py`, `ui/settings/menu_editor.py` | `show_context_menu()`, `MenuModel`, `resolve()` | `pytest -q tests/test_petcore_menu*.py` |
| **改设置页布局 / 搜索 / 重置** | `petcore/ui/settings/dialog.py`, `pages_core.py`, `page_*.py`, `petcore/settings_reset.py` | `SettingsDialog`, `reveal_text()`, `apply_reset()` | `pytest -q tests/test_petcore_settings*.py` |
| **改拖动 / 抛掷 / 探头 / Q 弹 / 旋转** | `petcore/ui/pet_window.py`, `motion.py`, `edge_probe.py`, `effects.py`, `slingshot.py`, `petcore/engine/pointer.py` | `_clamp_position()`, `MotionController`, `EdgeProbeController` | `pytest -q tests/test_petcore_edge*.py tests/test_petcore_motion*.py` |
| **改多宠生成与碰撞** | `petcore/ui/pet_manager.py`, `petcore/engine/collision.py`, `petcore/engine/spawn.py` | `PetManager.spawn()`, `_tick_collision()`, `collide()` | `pytest -q tests/test_petcore_collision*.py tests/test_petcore_max_pets*.py` |
| **改灵动岛段 / 状态点 / 撞岛** | `petcore/island/layout.py`, `segments.py`, `petcore/ui/island.py`, `island_collision.py`, `engine/island_field.py` | `DynamicIsland`, `IslandField`, `dot_state()` | `pytest -q tests/test_petcore_island*.py` |
| **改动画后端 / 帧序列 / 角色包** | `petcore/media/clip.py`, `library.py`, `webp_clip.py`, `sheet_clip.py`, `petcore/content/collect.py`, `character_pack.py` | `ClipLibrary`, `create_frame_clip()`, `collect_characters()` | `pytest -q tests/test_petcore_clip*.py tests/test_petcore_character*.py` |
| **改气泡样式或防打扰抢占** | `petcore/ui/bubble.py`, `bubble_style.py`, `presentation_gate.py`, `petcore/ui/ports.py` | `SpeechBubble._present()`, `PresentationGate` | `pytest -q tests/test_petcore_bubble*.py tests/test_petcore_presentation*.py` |
| **开发或调试一个 Mod** | `petcore/mods/loader.py`, `feature.py`, `examples/petcore-mods/<id>/host/`, `petcore/ui/ports.py` | `FeatureManager.load()`, `build_ports()`, `create_host()` | `pytest -q tests/test_petcore_example_mods.py tests/test_petcore_builtin_mods.py` |
| **改 AI 对话 / 本地 LLM / 记忆** | `petcore/api/chat.py`, `petcore/ui/chat/controller.py`, `window.py`, `phone_window.py`, `petcore/interop/memory.py`, `examples/petcore-mods/ai.chat/` | `stream_chat()`, `ChatController`, `MemoryStore` | `pytest -q tests/test_petcore_ai_mod.py tests/test_petcore_memory*.py` |
| **改语音 TTS / 本地 GPT-SoVITS** | `petcore/speech/service.py`, `petcore/net/tts.py`, `petcore/ui/speech_channel.py`, `ui/settings/page_voice.py` | `SpeechService.synthesize()`, `PROVIDER_SPECS` | `pytest -q tests/test_petcore_speech*.py` |
| **改下载镜像 / 市场 / 自动更新** | `petcore/net/github_mirrors.py`, `packs.py`, `petcore/market/`, `petcore/update/service.py`, `petcore/mods/url_install.py` | `expand_github_urls()`, `UpdateService`, `preview_zip()` | `pytest -q tests/test_petcore_market*.py tests/test_petcore_github*.py` |
| **改 Win/Linux/macOS 平台能力** | `petcore/platform/desktop.py`, `win.py`, `x11_input.py`, `macos.py`, `autostart.py`, `fullscreen.py` | `capabilities()`, `startup_problem()`, `create_controller()` | `pytest -q tests/test_petcore_posix*.py` |
| **改老版本数据迁移** | `petcore/migration/__init__.py`, `config_data.py`, `sessions.py`, `todos.py`, `accounts.py` | `migration.run()`, `plan()`, `rollback()` | `pytest -q tests/test_petcore_migration*.py` |

---

## 第 9 章 · 诚实边界、已知债务与代码热点

1. **Worker 扩展尚未启用**：`mod.json` 虽然支持写 `execution: "worker"` 且存在 `petcore/mods/workers.py` 与 `dsh-pet-core-worker.spec`，但 `CoreHost.feature_load_steps()` 目前对非 `host-only` 扩展直接记录 `worker feature is not supported yet` 并跳过；`worker_host` 主要用于 Core 自有/测试边界，**已加载的 Feature Mod 全部同进程运行，无沙箱、无模块级热卸载**。
2. **契约预留未接实的部分**：`HostPorts` 27 个声明中 5 个恒为 `None`（`commands`/`menu`/`windows`/`input`/`capabilities`）；`Contribution` 11 个类型中 8 个暂无消费点。
3. **四大巨型文件热点（重构优先关注区）**：`petcore/ui/` 内部已有 4 个超过 2,100 行的重型文件：
   - [`petcore/ui/pet_window.py`](../petcore/ui/pet_window.py)（2,948 行）
   - [`petcore/ui/island.py`](../petcore/ui/island.py)（2,573 行）
   - [`petcore/ui/settings/pages_core.py`](../petcore/ui/settings/pages_core.py)（2,207 行）
   - [`petcore/ui/app.py`](../petcore/ui/app.py)（2,199 行）
   后续往这些模块加超过 ~100 行的新逻辑时，应拆出独立协作者或控制器，避免回到旧版 `pet/window.py` 膨胀老路。
4. **跨平台与本机硬件限制**：
   - 真双屏混合缩放、Linux KDE/Hyprland/原生 Wayland、macOS Apple Silicon arm64 `.app` 公证仍缺真机完整验收；
   - 本机 Windows 启用强制 Smart App Control (SAC) 会拦截未信任的本地新建 exe；
   - 游戏 FPS 采集仅在 Windows + 用户手动提权加入 Performance Log Users 并重登后可读出真实帧率，否则只展示权限错误而不伪造 `0`。
