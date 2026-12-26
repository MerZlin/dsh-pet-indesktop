---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: e1503192c50cbf4a9392ca071882b90f_2224d681b1ac11f18304525400aeaaa3
    ReservedCode1: TrlaPk8+8DyPYWqqXjy/EmDYoYvGBu/wSMjmQpPImYGkIToIR0wv2LQdmKwTxfOMK9N5B7W9+qUE59uhRk4OEB0s1ORks5uevjNiDa/QhBzR21+azdIhQN+GEoKpWz4WqQAMt+DAnEi80ETLWFZUuvr6YeSXxoomEQ6vNKjkzaOYzZL+YNBv5BL8RDY=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: e1503192c50cbf4a9392ca071882b90f_2224d681b1ac11f18304525400aeaaa3
    ReservedCode2: TrlaPk8+8DyPYWqqXjy/EmDYoYvGBu/wSMjmQpPImYGkIToIR0wv2LQdmKwTxfOMK9N5B7W9+qUE59uhRk4OEB0s1ORks5uevjNiDa/QhBzR21+azdIhQN+GEoKpWz4WqQAMt+DAnEi80ETLWFZUuvr6YeSXxoomEQ6vNKjkzaOYzZL+YNBv5BL8RDY=
---

# dsh-pet 开发交接文档（DEV-HANDOVER）

> **先读 [`CURRENT.md`](CURRENT.md) 获取当前状态。** 本文件保留开发流程与历史工程细节；下方的分支、提交、行数和测试数字属于各自记录时点，不作为当前指纹或发布状态。

> 面向对象：接手本项目（含「语音报时」定制功能）的开发者。
> 目标：通读本文即可完成本地运行、改配置、加功能、跑测试、重新打包的全流程，不踩已知的坑。
> 基线：分支 `feat/voice-chime`，最新提交 `d3815b1 feat: 新增语音报时功能（voice_chime）`（上游基线 `20118c8 Merge pull request #114 from klxxya/fix/collision-perf`）。
> 生成日期：2026-09-16。文档内的行数、用例数均为当日实测值，代码改动后请同步校准。

---

## 一、项目概况

### 1.1 项目定位

- **形态**：Windows 桌面宠物（桌宠），角色「深深」——蓝色大肥鱼；PySide6 编写的无边框透明窗口，播放 WebM/GIF 动画，支持拖动、碰撞、边缘探头、彩蛋、气泡说话、AI 对话（Chat 版）、待办提醒、**语音报时（本次定制重点）**。
- **语言/框架**：Python 3.11+（`pyproject.toml` 的 ruff target 为 `py313`），UI 全部 PySide6（Qt6）。
- **源码位置**：`D:\dsh-pet`（本文档所在仓库）。
- **上游**：`dsh-pet-indesktop`（开源项目，见 `README.md`、`LICENSE`、`THIRD_PARTY_NOTICES.md`），本项目在其基础上做定制扩展。

### 1.2 运行环境与依赖

`requirements.txt`（运行时 + 开发依赖）：

```
PySide6>=6.5
imageio-ffmpeg>=0.6
Pillow>=10
keyring>=25
certifi>=2024.0.0
pycaw>=0.0.13; platform_system == "Windows"
tzdata>=2024.1
pytest>=8      # 开发依赖
ruff>=0.5      # 开发依赖（仅 F 级规则，见 pyproject.toml）
```

- **语音合成额外依赖 edge-tts**：代码运行时按需导入（`pet/voice/chime_service.py` 内惰性导入），未安装时功能降级为「只有气泡、没有声音」。若需完整语音能力：

  ```powershell
  pip install edge-tts
  ```

- **重要环境注意**：本机控制台默认 GBK，直接用 `Get-Content` 读 UTF-8 源码会显示乱码（文件本身正常）。排查源码请加编码参数：

  ```powershell
  Get-Content pet\voice\chime.py -Encoding UTF8
  ```

### 1.3 目录结构总览

```text
D:\dsh-pet\
├── AGENTS.md                     # 工程纪律（必读：变更纪律、CI 成本纪律、context pointers）
├── CONTEXT.md                    # 领域术语表（Shared UX Contract / Settings System / Menu Action Model）
├── README.md                     # 用户向说明（下载/安装/使用/隐私/限制）＋开发者入口；工程细节见本文与 docs/
├── requirements.txt / pyproject.toml / pytest.ini
├── run.bat                       # 本地源码启动脚本
├── dsh-pet-standalone-webm-chat.spec   # PyInstaller 规格（onedir）
├── pet\                          # 应用源码（112 个 .py，含子包）
│   ├── __main__.py               # 入口：python -m pet
│   ├── app.py                    # AppShell / PetInstance：进程级与每窗装配（3258 行）
│   ├── window.py                 # 桌宠主窗口（组合根，4599 行，预算 4632）
│   ├── config.py                 # 配置读取/清洗/迁移/持久化（1555 行）
│   ├── modern_settings_dialog.py # 现代设置主对话框（2621 行，预算 2671）
│   ├── settings_widgets.py       # 设置控件库（ToggleSwitch / SettingRow / ModernSelect …）
│   ├── speech_bubble.py          # 气泡绘制与交互（1491 行）
│   ├── speech_bubble_text.py     # 气泡分页/定位纯函数（408 行）
│   ├── voice\chime.py            # ★ 语音报时纯逻辑层（483 行，零 Qt / 零 edge_tts）
│   ├── voice\chime_service.py    # ★ 语音报时服务层（835 行，tick + 合成 + 播放）
│   ├── voice\chime_settings.py   # ★ 语音报时设置页（239 行）
│   ├── voice\chime_quotes.py     # ★ 台词/歌词纯数据库（237 行，中文 120 / 英文 96 条）
│   ├── context_menus\            # 右键菜单（registry.py 动作注册 + modern/fun_entry/shared）
│   ├── menu_templates\           # 菜单布局 JSON（modern-default-v1.json，唯一布局来源）
│   ├── chat\                     # AI 对话子系统（Chat 版打包变体）
│   └── persona_presets\          # 角色台词预设
├── scripts\                      # 构建/校验脚本（build_onedir.ps1、slim_bundle.py 等 19 个）
├── packaging\                    # PyInstaller 入口 + Inno Setup 脚本（dsh-pet.iss）
├── tests\                        # 123 个 py 测试文件 + 9 个 bridge js 测试
├── docs\                         # 42 篇工程文档（含本文件）
├── assets\                       # 动画素材、图标
└── dist-onedir\                  # 构建产物（绿色版目录 + portable zip）
```

**profile 产物默认位置**：运行期配置与语音缓存位于 `%APPDATA%\dsh-pet-standalone-<variant>\`（例如 `%APPDATA%\dsh-pet-standalone-webm-chat\voice_chime_cache`）。

---

## 二、架构说明

### 2.1 模块分层

| 层 | 职责 | 代表文件 | 约束 |
|---|---|---|---|
| 纯逻辑层 | 可无 GUI 直接导入测试的纯函数/纯数据 | `collision.py`、`physics.py`、`collision_codec.py`、`speech_bubble_text.py`、**`pet/voice/chime.py`**、**`pet/voice/chime_quotes.py`** | 禁止 import Qt；`pet/voice/chime.py` 另禁 edge_tts |
| 服务层 | 调度、线程、IO、播放，Qt 惰性导入 | `pet/voice/chime_service.py`、`todo/reminder.py`、`proactive/__init__.py`、`agent_link.py` | 不继承 QObject 的服务需由 AppShell 持引用保证生命周期 |
| UI 层 | 窗口、设置、菜单、气泡绘制 | `window.py`、`modern_settings_dialog.py`、`speech_bubble.py`、`context_menus\*`、`settings_widgets.py` | 受行数预算约束；跨线程只经 queued 信号 |

### 2.2 核心文件职责

| 文件 | 职责要点 |
|---|---|
| `pet/__main__.py` | 入口，构造 `PetApp` 并进入 Qt 事件循环 |
| `pet/app.py` | `PetInstance`（单窗装配）+ `AppShell`（进程级：托盘、多窗共享、配置、生命周期）。4.5.0 C 线第一刀后，**各服务的装配族已按服务搬到 `pet/services/`**（见下一行），本文件只剩 `start` / `aboutToQuit` 的启停顺序与分段释放；菜单回调 `trigger_voice_chime_now` / `toggle_voice_chime` 仍在这里 |
| `pet/services/*.py` | 服务装配族（每服务一个模块，`AppShell` 的基类就是注册表）：`todo.py` / `festival.py` / `voice.py`（进程级音频通道 + 回复朗读 + 台词语音）/ `divination.py` / `dream.py` / `scheduler.py`（v3 定时任务内核 + 待办 tick 接管）。判据（模块闸 ∧ 行为键）、构造点、启停与释放都在这几个文件里 |
| `pet/window.py` | `PetWindow` 组合根：透明窗口、鼠标穿透、拖拽、动画切换、气泡位、碰撞钩子。**新功能优先拆控制器，不要往这里塞**（见第三章） |
| `pet/config.py` | `Config` 类：默认值 dict、`reload()` 白名单、迁移、`set/get/save`。语音报时 11 键默认值在 693-703 行，reload 白名单在 913-923 行 |
| `pet/modern_settings_dialog.py` | 现代设置主对话框：域导航（`_rebuild_domain_navigation`，1591 行起）、`SettingRow` 收集机制、`_write_config` 写回（2133 行起）。控件库/AI 设置页/菜单编辑器/主题 QSS 已拆出 |
| `pet/settings_widgets.py` | 设置控件库（`ModernSelect` 等），被 `modern_settings_dialog` re-export |
| `pet/context_menus/registry.py` | 菜单动作注册表：`MenuActionSpec` + `add_action`；语音报时两项在 125-133 / 219-224 行 |
| `pet/menu_templates/modern-default-v1.json` | 默认菜单布局树（右键菜单「工具」段含语音报时节点） |
| `pet/speech_bubble.py` / `speech_bubble_text.py` | 气泡绘制/交互 与 分页定位纯函数（报时气泡复用该通道） |
| `pet/chat/*` | AI 对话子系统（独立打包变体启用），`modern_settings_dialog` 顶层禁止 import 它 |
| `pet/voice/chime*.py` | 本次定制：纯逻辑 / 服务 / 设置页 / 台词库（详见第五章） |

### 2.3 关键调用链

**（1）应用启动与语音报时服务装配**

```text
python -m pet
  → pet/__main__.py
  → PetApp.start()                       # app.py
  → AppShell.start()                     # aboutToQuit 只绑一次
  → AppShell._sync_chime_service()       # 读 config.voice_chime_enabled
      ├─ 需要：_ensure_chime_service() → VoiceChimeService(app) → service.start()
      └─ 不需要：service.stop() 并丢弃对象
  → win.on_voice_chime_now / on_toggle_voice_chime 赋值（窗口实例属性，供菜单回调）
```

**（2）定时报时（核心链）**

```text
VoiceChimeService.start()  →  QTimer(20s)  →  _on_tick(now)
  ├─ chime.is_chime_minute(now, cfg)     # 六种调度判定
  ├─ chime.chime_slot(now, cfg)          # "YYYY-MM-DDTHH:MM#模式"，同分钟只报一次
  ├─ _consume_precache(slot)                   # 命中则直接拿到已合成 mp3（近零延迟）
  │     └─ 消费前先取 _precache_bubble（气泡文本，与语音文本解耦）
  ├─ 未命中：chime.build_chime_sentence(now, cfg)  # 中文数字口播（TTS 输入 + 缓存键）
  │            chime.build_bubble_sentence(now, cfg) # 阿拉伯数字气泡文本
  ├─ cache_key(text, cfg) → config.dir/voice_chime_cache/<16位哈希>.mp3
  │     ├─ 缓存命中：直接 _play_and_bubble()
  │     └─ 未命中：_TTSWorker（threading.Thread，edge-tts asyncio）
  │            → 完成后经 _AudioBridge（QObject，queued 信号）回到 GUI 线程
  │            → _on_synthesized(path, text, error)
  │            → _play_and_bubble() → QMediaPlayer + QAudioOutput 播放
  │                                 + _bubble(bubble_text) 走桌宠气泡
  └─ _maybe_precache(now)                       # 距下一报时点 ≤60s 提前合成下一次
```

**（3）右键菜单 → 手动报时 / 开关**

```text
menu_templates\modern-default-v1.json（tools 段节点 voice_chime_now / voice_chime_toggle）
  → context_menus\registry.py：MenuActionSpec(_build_voice_chime_now / _build_voice_chime_toggle)
      → pet.on_voice_chime_now()            # 窗口实例属性（app.py 装配时赋值）
      → AppShell.trigger_voice_chime_now()  # 或 toggle_voice_chime()
      → VoiceChimeService.say_now()         # 无视总开关，懒创建服务
```

**（4）设置页 → 配置写回 / 试听**

```text
modern_settings_dialog.py
  ├─ 构造：VoiceChimeSettingsPage(config, self)（约 928-931 行，automation 域）
  ├─ 收集：_rebuild_domain_navigation() 取 voice_chime_page.findChildren(SettingRow)（约 1777-1791 行）
  │         聚合成共享卡片域「语音报时」
  ├─ 保存：_write_config() → voice_chime_page.apply_to_config()（约 2133-2135 行）
  │         → config.set(11 个 voice_chime_* 键) → 保存后 _sync_chime_service()
  └─ 试听：preview_requested 信号 → _on_voice_chime_preview()（约 2221 行）
            → parent().on_voice_chime_now 回调 → 立即播报
```

---

## 三、架构红线与开发约束

> 这些规则**由测试机器化守卫**，违反即本地/CI 直接红。对应测试：`tests/test_architecture.py`（577 行，13 个用例）。

### 3.1 行数预算（绊线，不是红线）

| 文件 | 预算常量 | 当前预算 | 当前实测 |
|---|---|---|---|
| `pet/window.py` | `WINDOW_PY_LINE_BUDGET` | **4671** | 4529（2026-10-17 快照；2026-11-29 实测 4643） |
| `pet/modern_settings_dialog.py` | `MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET` | **2671** | **2621**（2026-11-29） |

（2026-10-17 按实测校正：原表写 4632 / 2347 是更早分支的快照，`tests/test_architecture.py`
里的常量与文件实测都已前进。**这张表只是快照，真值以测试常量为准**——改预算后记得回来
同步这一行，否则本表会再次漂移。
2026-11-29 再校一次：`modern_settings_dialog.py` 因「C 线第三刀」把「桌宠」「菜单」两域装配搬进
`pet/settings_domains/deskpet.py` / `menu.py`，实测 2621，预算同批按「实测 + 50 行余量」由 2694 下调为
**2671**（余量 50）；本行原来写的 2535 / 2535 是 2026-09 的读数。）

**触发预算时的正确动作（优先级从高到低）**：

1. **首选拆分**：新功能拆到独立模块/控制器（`window.py` 见 `docs/WINDOW_PY_SPLIT_GUIDE.md`；设置页拆到 `settings_*` / `chat/*` / 独立 `*_settings.py`）。
2. **实在拆不动**：把预算常量校准到新实测值，**带日期 + 理由注释**，并在 PR 说明。例如 `modern_settings_dialog.py` 于 2026-09-15 因「语音报时设置页接入」由 2018 上调到 2270（实测 2255）。
3. **禁止反向优化**：靠压缩行宽 / 合并语句 / 删注释把行数塞回预算内——比超预算更伤维护性。

### 3.2 依赖方向

- **纯逻辑层零 Qt**：`collision.py` / `physics.py` / `collision_codec.py` 源码中出现 `PySide6` 即红（`test_pure_logic_modules_do_not_import_qt`）。语音报时的 `pet/voice/chime.py`、`pet/voice/chime_quotes.py` 同样保持零 Qt、零 edge_tts（约定，人工与 review 共同守护）。
- **单向依赖**：`decode_fanout.py` 禁止反向 import `pet.window` / `pet.webm_clip`（钩子经 `movie` 属性注入）。
- **窗口私有面冻结**：`app.py` / `agent_link.py` / `context_menus/*.py` 中不得出现 `win._xxx` / `pet._xxx` / `window._xxx` 形式的私有成员访问（`test_window_private_surface_frozen`）。语音报时的窗口钩子因此走**公有属性赋值**（`win.on_voice_chime_now = ...`），而非私有成员。
- **打包变体隔离**：`modern_settings_dialog.py` 的**模块顶层**禁止 import `pet.chat.*`（no-chat 变体 excludes 掉 `pet.chat`，顶层 import 会让打包版设置界面整体打不开）；chat 依赖必须延迟到 `include_ai` 分支内的函数级 import。

### 3.3 顶层配置键三处登记（最易踩）

新增一个顶层配置键（如 `voice_chime_*`）必须**同时**改三处，漏一处 `tests/test_config_schema.py` 立刻红：

1. `pet/config.py` → 默认值 dict（语音报时在 693-703 行）；
2. `pet/config.py` → `reload()` 白名单元组（语音报时在 913-923 行）；
3. `tests/test_config_schema.py` → `DEFAULTS_SNAPSHOT` 与 `RELOAD_WHITELIST_SNAPSHOT` 快照集合（护栏用例：`test_every_defaults_key_is_whitelisted_or_special_cased` 等；特殊键走 `SPECIAL_CASED_KEYS`）。

### 3.4 孤儿文件禁令

`test_settings_widgets_orphan_cluster_guard`：`pet/settings_widgets.py`、`pet/settings_styles*.qss` 不允许「存在且零引用」—— 要么删除，要么被 `pet/` 内模块 import / read_text 读取。

### 3.5 菜单：模板 + registry + 两处测试断言必须同步

新增/修改右键菜单动作时，四件套缺一即红（语音报时两个动作为范例）：

| 序号 | 位置 | 语音报时对应 |
|---|---|---|
| ① | `pet/context_menus/registry.py`（`MenuActionSpec` + builder + `_callback_available`） | `voice_chime_now` / `voice_chime_toggle`（125-133、219-224 行） |
| ② | `pet/menu_templates/modern-default-v1.json`（布局节点） | tools 段两个节点 |
| ③ | `tests/test_menu_layout.py`（节点顺序、resolve 期望、populate 根标签） | 已补两项 |
| ④ | `tests/test_desktop_pet_features.py`（期望标签列表） | 「立即报时」「关闭语音报时」排在「桌宠设置」前 |

### 3.6 设置页控件必须包在 `SettingRow` 内

现代设置对话框的域聚合机制只认 `SettingRow` 为可移植控件：`_rebuild_domain_navigation()` 通过 `findChildren(SettingRow)` 收集，再 reparent 进共享卡片域；页面自带的普通布局子项（含根布局里的按钮）**不会**被并入，原页面被移出 `pages` 后按钮就消失（历史事故：打包版看不到「立即试听」）。

- 正确写法：`SettingRow(key, title, hint, control)`，按钮也可作为 `control` 收纳（如 `voice_chime_preview` 行的试听按钮）。
- **`SettingRow` 的键在 `objectName`**：`settingRow_<key>`，不是 Python 属性 `key`。校验收集性请用 `w.objectName().startswith("settingRow_")`。
- 新增设置项前必读 `docs/SETTINGS-CHANGE-GATES.md`（准入 6 条 / 准出 5 类：契约、TDD、布局、跨平台、视觉）。

### 3.7 其他工程纪律（摘自 `AGENTS.md`）

- 保留 dirty worktree 中的用户改动；构建产物不入提交。
- 行为修复 test-first，在公开接缝处补回归测试；Qt/IPC 回归用真实事件循环与进程边界，只 mock 无法确定性运行的 OS/网络边界。
- 涉及共享模型/配置迁移/生命周期/线程 IPC/打包依赖/平台分支/跨测试域的改动，**必须跑全量测试**。
- 诊断类排查能本地复现就不派付费子代理。

---

## 四、配置体系

### 4.1 配置对象与分组

- `pet/config.py` 的 `Config` 负责读取、清洗、迁移、持久化；键以**顶层平铺**为主，复杂功能用嵌套 dict（chat / agent_link / proactive_screen / collision / menu）。（曾有一层只读域 facade `config_domains`，因「只建不用」于 2026-10-09 整层退役，消费方直接读 `Config`。）
- 配置落盘位置：运行期 `config.dir/config.json`（打包版为 `%APPDATA%\dsh-pet-standalone-<variant>\`）；仓库内 `pet/persona_presets/*.json` 属角色台词预设，不属运行期配置。

### 4.2 语音报时配置键（本项目的主要定制，11 个）

| 键 | 含义 | 默认值 | 校验/清洗 |
|---|---|---|---|
| `voice_chime_enabled` | 语音报时总开关 | `False`（新装默认；存量配置里的显式值保留） | `clean_flag`（兼容 `"1"/"true"/"开"` 等字符串） |
| `voice_chime_schedule` | 调度模式 | `"hourly"` | `clean_schedule`：`hourly` / `every_30` / `every_15` / `every_5` / `every_minute` / `custom`，非法回落 `hourly` |
| `voice_chime_custom_times` | 自定义时间点 | `""`（空串） | `clean_custom_times`：逗号/中文逗号/分号/空白分隔的 `HH:MM`，归一化为 `08:30` 形式，非法项丢弃 |
| `voice_chime_voice` | edge-tts 音色名 | `"zh-CN-XiaoxiaoNeural"` | `clean_voice`：去空白、截断 64 字符，空值回落默认 |
| `voice_chime_rate` | 语速偏移（%） | `0` | `clean_rate`：钳制到 `[-100, 100]` |
| `voice_chime_pitch` | 音调偏移（Hz） | `0` | `clean_pitch`：钳制到 `[-50, 50]` |
| `voice_chime_volume` | 播放音量 | `80` | `clean_volume`：钳制到 `[0, 100]` |
| `voice_chime_show_bubble` | 报时气泡开关 | `True` | `clean_flag` |
| `voice_chime_show_quote` | 台词/歌词开关 | `True` | `clean_flag` |
| `voice_chime_custom_quotes_zh` | 自定义中文台词/歌词（一行一条） | `""` | `clean_custom_quotes`：按行拆分、去控制字符、单条截断 120 字、去重保序；空则回退内置中文库 |
| `voice_chime_custom_quotes_en` | 自定义英文台词/歌词（一行一条） | `""` | 同上；空则回退内置英文库 |

统一清洗出口：`voice_chime.normalize_chime_config(config)` 返回 `enabled / schedule / custom_times / voice / rate / pitch / volume / show_bubble / show_quote / custom_quotes_zh / custom_quotes_en`。

**手工改配置的注意**：运行中的进程**不会热加载** `config.json`（见第九章坑位 1）。要么改完重启，要么通过设置对话框保存（走 `Config.set/save` 并触发服务同步）。

---

## 五、语音报时功能（本项目主要定制点）

涉及四个文件（均为本次定制新增）：

| 文件 | 行数 | 层 | 职责 |
|---|---|---|---|
| `pet/voice/chime.py` | 483 | 纯逻辑 | 配置清洗、调度判定、槽位幂等、报时/气泡文本、台词每日排列轮换、edge 参数与缓存键。**零 Qt、零 edge_tts**，可脱离 GUI 直接单测 |
| `pet/voice/chime_service.py` | 835 | 服务 | 20s tick、预合成、`edge-tts` 后台合成、`_AudioBridge` 信号桥、`QMediaPlayer` 播放、气泡落地、缓存裁剪、降级 |
| `pet/voice/chime_settings.py` | 239 | UI | 设置页（全部控件包 `SettingRow`），`apply_to_config` |
| `pet/voice/chime_quotes.py` | 237 | 数据 | 台词/歌词库：中文 120 条 / 英文 96 条（`CHINESE_QUOTES` / `ENGLISH_QUOTES`），纯数据零依赖 |

### 5.1 六种调度与「槽位幂等」

| `voice_chime_schedule` | 含义 | 命中判定 |
|---|---|---|
| `hourly` | 每小时的 `:00` | 分钟 == 0 |
| `every_30` | 每 30 分钟 | 分钟 % 30 == 0 |
| `every_15` | 每 15 分钟 | 分钟 % 15 == 0 |
| `every_5` | 每 5 分钟 | 分钟 % 5 == 0 |
| `every_minute` | 每分钟（冒烟/调试用） | 恒真 |
| `custom` | 自定义时间点（`voice_chime_custom_times`） | 当前 `HH:MM` 在清洗后的集合内 |

- `is_chime_minute(now, cfg)`：判定当前分钟是否命中（上表）。
- `chime_slot(now, cfg)`：命中时返回幂等槽位 `"YYYY-MM-DDTHH:MM#<schedule>"`，否则返回空串。服务用它做盖戳，**同一分钟只报一次**，天然免疫 20s tick 与设置保存/服务重启造成的重复触发；切换调度模式后模式名进槽位，不会与上一模式互相压盖。
- `next_chime_in_seconds(now, cfg)`：距下一次报时的秒数（预合成窗口判定用）。

### 5.2 edge-tts 合成与信号桥播放

```text
_on_tick(now)
  └─ 未命中缓存 → _TTSWorker(text, voice, rate, pitch, out_path, on_done)
        threading.Thread，内部 asyncio.run(edge_tts.Communicate(...).save(out_path))
        超时保护 _SYNTH_TIMEOUT_S = 45s；结束回调经 _AudioBridge 的 Qt 信号跨线程回主线程
  └─ _AudioBridge.on_synthesized(path, text, error)   # QObject，信号连接为 queued
        → VoiceChimeService._on_synthesized()
             ├─ 成功：写缓存 → _play_and_bubble(path, text, bubble_text)
             │        QMediaPlayer + QAudioOutput，音量 = voice_chime_volume
             └─ 失败：记日志，气泡照常显示（有文字无声音）
```

**线程纪律**：`_TTSWorker` 是普通 `threading.Thread`，绝不允许在其中触碰任何 QWidget/QMediaPlayer；跨线程只经 `_AudioBridge`（Qt 信号）回到 GUI 线程。`_AudioBridge` 是唯一的桥。

### 5.3 预合成降延迟（≤60s 提前合成）

- 常量：`PRECACHE_WINDOW_S = 60`。每个 tick 调 `_maybe_precache(now)`：若距下一报时点 ≤60s，且该槽位未报过、未在合成中，则**提前**在后台合成并写盘，同时记下 `_precache_slot / _precache_text / _precache_bubble / _precache_path`。
- 到点 `_consume_precache(slot)`：槽位匹配且有文件 → 直接返回 mp3 路径，**零合成延迟**直接播放。
- **易错点**：`_consume_precache` 无论命中与否都会**清空整组预合成状态**，因此气泡文本必须在消费**之前**取出（`_on_tick` 里先取 `bubble_text = self._precache_bubble` 再 consume）。这是历史缺陷修复点（预合成气泡残留）。
- 预合成窗口内合成未完时，下个 tick（20s 内）会重试，60s 窗口足够。

### 5.4 气泡与 TTS 文本解耦（阿拉伯数字 vs 中文口播）

| 用途 | 函数 | 输出示例 |
|---|---|---|
| TTS 输入 + 缓存键 | `build_chime_text(now, cfg)` | `现在是上午九点整` / `现在上午九点05分` |
| 气泡报时行 | `build_chime_bubble_text(now)` | `现在上午 09:05` / `现在下午 15:45` |
| TTS 完整句 | `build_chime_sentence(now, cfg)` | `现在是上午九点整。生活就像一盒巧克力…`（`show_quote=False` 时无台词） |
| 气泡完整句 | `build_bubble_sentence(now, cfg)` | `现在上午 09:05。生活就像一盒巧克力…` |

- 缓存键 `cache_key(text, cfg)` = `sha1("文本|音色|+r%|+pHz")[:16]`，**只按语音文本**计算，因此同一时刻的气泡文本变化不会污染语音缓存。
- 两者在同一时刻调用同一条 `pick_quote`，所以**语音与气泡台词一致**，仅时间表示不同。

### 5.5 台词/歌词：每天整套换新 + 日内顺序轮换

- `quote_day_order(pool, day_ordinal)`：按日期把库**确定性洗牌**（自带 64 位 LCG + Fisher–Yates，不用 `random` 模块，故换解释器版本也不会让「今天取哪句」漂移）。同一天内任意时刻、任意调用方都是同一个排列；换一天整套顺序都不同。
- `chime_index_in_day(now, cfg)`：当天 [00:00, now] 命中（含当前）的报时点数量 - 1，即「当天第几次报时」（0 起），各调度直接算术求解，不再逐分钟回溯。
- `pick_quote(now, cfg)`：**条目 = 当天排列的第 `chime_index_in_day % 库长` 条** —— 顺序取用、用尽回环。
- 语言选择：`voice` 以 `zh` 开头用中文库，否则用英文库。
- 自定义：`voice_chime_custom_quotes_zh/en` 非空时**整体替换**对应语言内置库（单条上限 120 字，去控制字符、去重保序）；库短于当天报时次数时按天顺序回环。
- 新增台词只需往 `pet/voice/chime_quotes.py` 的元组里加行，**无需登记任何配置**（洗牌只看库长）。

> **v3 定稿点（2026-09-28，用户反馈「台词几乎每天都是一样」）**：v2 的「8 小时整批轮换」里批次 =`（日期序数 × 3 + 当日第几段）% 3` —— 乘 3 与取模 3 恰好对消，**日期被自己抵消**，批次只由「当天第几段」决定：每天同一时刻永远是同一句、同一批 14/13/13 条来回打转。v3 改为「每天一整套新排列 + 日内顺序取用」，并把库扩到中文 120 / 英文 96（盖得住每 15 分钟一天 96 次），实测 09:00 连续 7 天 6 天以上不同、单日 96 次全不重句。

### 5.6 缓存与清理策略

- 目录：`<config.dir>/voice_chime_cache/<16位哈希>.mp3`（打包版即 `%APPDATA%\dsh-pet-standalone-<variant>\voice_chime_cache`）。
- 上限：`MAX_CACHE_FILES = 200`，超出按 `mtime` 从旧到新删除。
- 节流：`_prune_cache()` 全量 glob+stat 属纯 IO，`_PRUNE_MIN_INTERVAL_S = 300`（5 分钟）内最多执行一次；服务启动时也会清一次。
- 缓存目录不可访问（权限/磁盘）时静默降级（`logger.debug`），不影响报时逻辑与气泡。

### 5.7 降级路径与用户可见行为

| 场景 | 行为 |
|---|---|
| 未安装 `edge-tts` | 合成直接失败 → `_notify_missing_tts()` 给出提示，**气泡照常**显示报时与台词，无声 |
| 网络/代理异常导致合成失败 | 同上：有气泡无声音，日志留痕；已缓存的文本仍可直接播 |
| `voice_chime_enabled=False` | AppShell 不创建服务；「立即报时」菜单项（默认隐藏，菜单编辑器可加回）与设置页试听仍可用（走 `trigger_voice_chime_now` → `say_now`，无视总开关） |
| `voice_chime_show_bubble=False` | 只出声不出气泡 |
| `voice_chime_show_quote=False` | 只报时间，不带台词/歌词 |
| 设置窗口打开导致 `window.show_bubble` 被抑制 | 报时属用户主动关注事件，`_bubble()` 检测到抑制时**直接经桌宠气泡位（`win._speech_bubble`）展示**，避免闪一下就丢 |

### 5.8 设置页（`VoiceChimeSettingsPage`）

- 11 个 `SettingRow`：总开关、调度模式（`ModernSelect`）、自定义时间点、音色（常用音色清单 `VOICE_OPTIONS`，中英双语）、语速、音调、音量、气泡开关、台词开关、自定义中文台词、自定义英文台词，外加**试听按钮**（作为 `SettingRow` 的 control 位，键 `voice_chime_preview`）。
- 试听链路：`preview_requested(str)` → `modern_settings_dialog._on_voice_chime_preview()` → `parent().on_voice_chime_now`（窗口由 AppShell 赋值）。
- 写回：`apply_to_config()` 只写 11 个 `voice_chime_*` 键；`refresh_from_config()` 按当前配置回滚控件显示。
- 域归属：在 `_rebuild_domain_navigation()` 中被收集为共享卡片域「语音报时」（排在灵动岛/主动识屏/探索看门狗之后）。

---

## 六、测试体系

### 6.1 组织方式

- `tests/` 下 123 个 `.py`（另含 bridge 的 JS 测试）；`pytest.ini` 指定 `testpaths = tests`。
- `tests/conftest.py`（275 行）提供 autouse fixture：**静音音频**（测试不出声）、模态框直通、`no-real-dsh`（禁止真实拉起外部 dsh）、Qt 资源收口（防 offscreen 泄漏）等。
- 打包与桥接验证脚本另存于 `scripts/`（如 `verify_bundle_qt.py`）、`tests/` 内的 smoke/手动校验脚本（如 `manual_ssl_proxy_check.py`，代理/证书诊断用）。

### 6.2 关键测试族

| 文件 | 用例数 | 覆盖 |
|---|---|---|
| `tests/test_voice_chime.py`（952 行） | 61 个 def / 参数化后 153 用例 | 11 键默认值与清洗、六种调度数学、`chime_slot` 幂等、`build_chime_text`/`build_chime_bubble_text` 解耦、台词每日排列轮换（`quote_day_order`/`chime_index_in_day`/`pick_quote`）、库长不重复护栏、自定义台词清洗、预合成状态机、缓存裁剪、edge 参数格式化与 `cache_key` |
| `tests/test_config_schema.py` | 5 | 三处登记护栏：`DEFAULTS_SNAPSHOT`、`RELOAD_WHITELIST_SNAPSHOT`、`SPECIAL_CASED_KEYS`，代表用例 `test_every_defaults_key_is_whitelisted_or_special_cased` |
| `tests/test_architecture.py`（577 行） | 13 | 纯逻辑零 Qt、依赖方向、窗口私有面冻结、`window.py` / `modern_settings_dialog.py` 行数预算、孤儿簇守卫、多进程层与旧版菜单退役层的防复活守卫 |
| `tests/test_menu_layout.py`（2108 行） | 65 | 菜单模板节点顺序、动作 resolve、populate 标签（含语音报时两项） |
| `tests/test_desktop_pet_features.py`（3118 行） | 94 | 桌宠能力集成（含菜单标签断言） |
| `tests/test_bundle_slim.py` | 10 | `plan_removals` / `verify_no_live_reference` / `verify_required` / dry-run / 实际应用 / 拒绝越界 |

### 6.3 运行方式

```powershell
cd D:\dsh-pet
pip install -r requirements.txt
$env:QT_QPA_PLATFORM = "offscreen"     # 无头环境必须
python -m pytest -q                     # 全量
python -m pytest tests\test_voice_chime.py -q            # 语音报时族
python -m pytest tests\test_architecture.py tests\test_config_schema.py tests\test_menu_layout.py -q
python -m ruff check pet/ tests/        # 静态检查（仅 F 级规则）
python -m compileall pet packaging scripts
```

需要**真实窗口**验证时不要设 `offscreen`，直接 `python -m pet`（或运行 `run.bat`），重点看：透明穿透与拖动无回归、气泡位于角色正上方、报时气泡与语音内容一致、设置页试听按钮可见可点。

### 6.4 已知环境性 flaky 与测试纪律

- **`test_drag_move_coalescing`（拖拽合并定时器）**：环境调度抖动会假红（历史现象为 8ms vs 7ms 定时精度，与语音报时无关）。重跑单测确认即可，不要为它改产品逻辑。
- 写时序测试的硬纪律（`AGENTS.md`）：用事件同步（Event/Condition）+ 宽预算，禁止固定 `sleep` 猜时序、禁止赌目录枚举顺序、禁止用 `monotonic` 绝对值做回拨算术。
- CI 中 webm 生命周期族、低优预热族被**隔离出主套件**并单独复跑（`.github/workflows/pr-test.yml`），避免概率性红污染 PR 门禁。
- 最近实测记录（2026-09-15，`feat/voice-chime` 分支）：全量 **2166 passed / 7 skipped / 1 failed**（即上述 flaky）；语音报时相关族 **161 passed**；`ruff` 干净。对比基线：`main`（PR #76 合并后，2026-09-06）为 1322 passed / 7 skipped。

---

## 七、打包与交付

### 7.1 一键构建（Windows onedir + 绿色版 zip）

```powershell
cd D:\dsh-pet
pip install pyinstaller
powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant webm-chat
```

- 入口与规格：`packaging/pet_entry.py`（Chat 版）、`packaging/pet_entry_no_chat.py`（无 Chat 版）、`dsh-pet-standalone-webm-chat.spec`。
- 产物：`dist-onedir\dsh-pet-standalone-webm-chat\`（目录）+ `dist-onedir\dsh-pet-standalone-webm-chat-portable.zip`（绿色版，实测约 146.5 MB）。
- 其他平台/变体：`scripts/build_linux.sh`、`scripts/build_macos.sh`；GIF 变体用 `scripts/convert_to_gif.py` 同步生成；安装包用 Inno Setup 脚本 `packaging/dsh-pet.iss`（`/D` 参数选变体，免管理员）。
- **onedir 特性**：运行期零解压，**不产生 `_MEI` 临时缓存**；历史 onefile 版遗留缓存可用 `scripts/cleanup_mei_cache.py` 检查/清理。

### 7.2 `build_onedir.ps1` 的校验门禁（顺序执行，任一失败即中止）

| 步骤 | 门禁 | 作用 |
|---|---|---|
| 1 | `PYTHONUTF8=1` 环境隔离 | 保证中文路径/源码/产物编码一致 |
| 2 | bridge 零依赖检查 | `integrations/dsh-pet-bridge` 不得引入第三方 node 依赖 |
| 3 | DLL 冲突预检 + PATH 剔除 | 剔除会与 PyInstaller 抢 DLL 的目录 |
| 4 | PyInstaller `--onedir` | 产出程序目录 |
| 5 | Qt runtime 复制与验证 | `platforms` / `styles` / `imageformats` / `multimedia` 等插件齐全（语音播放依赖 multimedia） |
| 6 | DLL 冲突自检 | 构建后目录内不得有重名冲突库 |
| 7 | `scripts/slim_bundle.py` 瘦身 | 见 7.3 |
| 8 | `scripts/check_bundle_encoding.py` | 产物中文编码自检（历史 issue #26） |
| 9 | `scripts/verify_bundle_qt.py` + 启动冒烟 | 进程存活 >8 秒，且程序目录与系统临时目录**均无新增 `_MEI`** |
| 10 | 打包 portable zip | 生成绿色版压缩包 |

### 7.3 `slim_bundle.py` 瘦身白名单

- **删除项（`REMOVAL_GLOBS`）**：Qt Quick/Qml、VirtualKeyboard、QtPdf、`opengl32sw.dll`、非 `zh`/`en` 的 `.qm` 翻译、PIL 的 AVIF 插件等（实测移除 124 个文件 / 约 53 MB）。
- **必需项（`REQUIRED_GLOBS`）**：删除后逐一复检仍在。
- **依赖闭包校验**：用 `pefile` 解析被删 DLL 的导入关系，确认无「活引用」（`verify_no_live_reference`），避免删掉仍被加载的库。
- **安全兜底**：默认 dry-run（`plan_removals` 只输出计划），越界路径直接拒绝；`tests/test_bundle_slim.py` 的 10 个用例覆盖以上全部行为。

### 7.4 冒烟验证要求

打包完成后至少验证：

1. 启动进程存活 >8 秒，无新增 `_MEI`。
2. 设置页可见「语音报时」域全部行（含**试听按钮**）——这是 `SettingRow` 收集机制的历史事故点。
3. 把 `voice_chime_schedule` 临时设为 `every_minute`，观察 1-2 分钟内：`%APPDATA%\dsh-pet-standalone-<variant>\voice_chime_cache\` 出现 mp3，气泡与语音内容一致，随后缓存文件数随裁剪策略收敛。
4. 语音报时/节日四项默认不在右键菜单（模板 `visible:false`）；经菜单编辑器加回后「立即报时」「启用/关闭语音报时」可用且状态同步。
5. 断网（或卸载 edge-tts）时仍有气泡、无崩溃。

---

## 八、开发流程规范

### 8.1 分支与提交

- 命名：`feat/<slug>`、`fix/<slug>`、`docs/<slug>`；从 `main` 起分支。示例：`feat/voice-chime`。
- 提交信息：`<type>: <中文描述>`，必要时补范围，如
  - `feat: 新增语音报时功能（voice_chime）`
  - `fix: 语音报时预合成气泡文本残留`
- 构建产物（`dist-onedir/`、`dist/`、`build/`）与 `__pycache__` 不入提交；保留 worktree 中用户的未提交改动。

### 8.2 fork + PR 流程

1. fork 上游仓库，本地切 `feat/<slug>` 开发；
2. 提交前过**三道本地门**（见 8.4）；
3. push 到自己的 fork，向上游 `main` 开 PR；
4. PR 描述必须包含：变更点清单、**修改文件说明**、**性能分析**、**实机运行记录**
   （三份交付证据的硬要求见 8.3）、验证证据（命令 + 结果数字）、风险门与回滚方式；
5. 合并前阅读 `docs/PR-MERGE-LESSONS-2026-09-12.md`：叠放 PR 在父 PR squash 后的冲突、两个 PR 合并后才越线的预算/红线、时序测试写法。

### 8.3 PR 报告文档写法与存放位置

**三份交付证据是硬要求**（2026-09-22 起，`AGENTS.md` 的 Delivery evidence discipline
是权威口径；本节是细则）：

| # | 证据 | 判定标准（不合格的典型写法） |
|---|---|---|
| 1 | **修改文件说明** | 逐文件「改了什么 + 为什么」+ 增删行数（`git diff --numstat`）+ 新增/删除文件。（不合格：「修了 bug」「优化了逻辑」） |
| 2 | **性能分析** | 受影响路径的**实测**数字：命令 + 环境 + 样本量，并逐条回答稳态开销、新增路径成本与触发频率、有无新的系统调用/网络/磁盘/线程、内存有无增长。（不合格：「开销可忽略」「性能更好」——形容词不算分析） |
| 3 | **实机运行记录或报告** | 本机真实环境（非 CI、非 mock）跑过的命令 + 真实输出 + 用户可见行为确认；无法自动验证的能力必须给出「为什么不能自动」的探针证据。（不合格：只贴 pytest 结果，或用沉默代替结论） |

- **豁免**：纯文档 / 文案 / 依赖版本号这类不改变运行行为的改动，可只保留第 1 条，
  但必须在 PR 描述里写明豁免理由。
- 存放：`docs/PR-REPORT-<主题>-<YYYY-MM-DD>.md`，模板见
  [`PR-REPORT-TEMPLATE.md`](PR-REPORT-TEMPLATE.md)（复制后逐节填写），并在
  [`INDEX.md`](INDEX.md) 的「PR 报告存档」登记一行。示例：
  - `docs/PR-REPORT-VOICE-CHIME-2026-09-15.md`（语音报时，含九轮改进章节）
  - `docs/PR-REPORT-GATES-2026-09-10.md`、`docs/PR-REPORT-PR76-2026-09-10.md`
  - `docs/PR-REPORT-music-lyric-align-2026-09-22.md`（三个必备章节的完整范例）
- **机器化校验**：`tests/test_pr_report_discipline.py` 对 `2026-09-22` 及之后的
  报告强制校验「修改文件说明 / 性能分析 / 实机运行记录」三个章节、模板存在、
  `AGENTS.md` 与本文件仍写明该要求；历史报告豁免。
- 结构建议（在三个必备章节之外）：
  1. **核心特性**：一句话定位 + 能力清单 + 红线/不变量；
  2. **修改文件清单**：逐文件说明改动意图（含新增/删除）；
  3. **实现要点**：关键算法、数据结构、线程与信号模型；
  4. **测试与验证**：命令、通过数、构建冒烟结果、断言有效性验证；
  5. **已知限制与后续**：明确未完成项；
  6. **风险与回滚**：影响面、开关、配置迁移、回滚步骤。
- **迭代写法**：后续轮次在同一文档**追加新章节**（如「第二轮改进」「第九轮修正」），保留新旧逻辑对照表，不要重写覆盖——评审依赖历史对照。

### 8.4 变更门禁

- **本地三道门（推送前必过）**：① `ruff check pet/ tests/`；② 全量 `pytest -q`；③ 受影响时序测试族高负载复跑（本地 CPU 打满跑 3 遍）。缝合/脚本化改动后**必须重跑 ruff**（重复定义、残留 import 不许交给 CI 发现）。
- **交付证据门（2026-09-22 起）**：修改文件说明 + 性能分析 + 实机运行记录三份证据缺一即视为未完成（细则见 8.3，机器化校验见 `tests/test_pr_report_discipline.py`）。
- **设置相关变更门禁**：`docs/SETTINGS-CHANGE-GATES.md` —— 准入 6 条（是否必须持久化、是否有默认值、是否进 reload 白名单、是否包 `SettingRow`、是否有测试、是否跨平台）+ 准出 5 类验证（契约、TDD、布局、跨平台、视觉）。
- **配置键变更**：同步三处（第三章 3.3）。
- **菜单变更**：同步四件套（第三章 3.5）。
- **行数预算变更**：优先拆分；确需校准则带日期 + 理由注释 + PR 说明（第三章 3.1）。
- **改前必读的 context pointers**（`AGENTS.md`）：`docs/WINDOW_PY_SPLIT_GUIDE.md`（动 `window.py`）、`docs/SETTINGS-CHANGE-GATES.md`（动设置）、`docs/ONEDIR_PACKAGING.md`（动打包）、`docs/ISSUE-111-WINDOWS-SESSION-END-FFMPEG-2026-09-12.md`（动 ffmpeg/关机路径）等。

---

## 九、已知问题、坑位清单与后续待办

### 9.1 坑位清单（按踩坑频率排序）

1. **运行中的进程不热加载 `config.json`**：外部直接改文件对已运行实例无效，需重启；通过设置对话框保存才即时生效（并触发 `_sync_chime_service`）。
2. **顶层配置键三处登记**：默认 dict + reload 白名单 + `test_config_schema.py` 快照，漏一处立刻红（记忆中最常见失误）。
3. **设置页控件必须包 `SettingRow`**：普通布局里的按钮在打包版**不可见**；且 `SettingRow` 的键在 `objectName`（`settingRow_<key>`），校验收集性要用 `objectName().startswith("settingRow_")`，不要按属性 `key` 查。
4. **`modern_settings_dialog.py` 顶层禁止 import `pet.chat`**：no-chat 变体会 exclude `pet.chat`，顶层 import 会让设置界面整体打不开。
5. **菜单动作四件套同步**：registry + 模板 JSON + 两处测试断言，缺一即红。
6. **`window.py`「只许瘦不许胖」**：当前 4599 行（预算 4632）。增量按 `docs/WINDOW_PY_SPLIT_GUIDE.md` 域地图拆控制器；超预算只随实测校准（写日期+理由）。
7. **纯逻辑层禁 Qt / 禁 edge_tts**：`pet/voice/chime.py`、`pet/voice/chime_quotes.py` 不得 import Qt 与 edge_tts；`edge-tts` 只在服务层惰性导入（缺失即降级为纯气泡）。
8. **跨线程纪律**：`_TTSWorker` 中禁止触碰 QWidget/QMediaPlayer；一律经 `_AudioBridge` queued 信号回 GUI 线程。
9. **预合成状态的清理时机**：`_consume_precache` 会清空整组状态，气泡文本必须先取后用（历史缺陷点）。
10. **缓存 IO 静默降级**：缓存目录不可访问时不报错、只记 debug 日志，排查报时无声时先看目录权限与磁盘。
11. **在线依赖与代理**：edge-tts 依赖微软在线语音服务，企业代理/证书异常会合成失败（`certifi` 已入依赖）；离线场景只能靠已有缓存或纯气泡。诊断脚本见 `tests/manual_ssl_proxy_check.py`。
12. **编码坑**：目标机控制台 GBK，用 `Get-Content` 读 UTF-8 源码会乱码（文件无问题，加 `-Encoding UTF8` 或 `PYTHONUTF8=1`）；打包链有 `check_bundle_encoding.py` 门禁。
13. **并发编辑同一文件互相覆盖**：同一文件的多处并行编辑会互相冲掉，必须串行改。
14. **时序测试纪律**：禁止固定 `sleep`、赌目录顺序、`monotonic` 绝对值算术；用事件同步 + 宽预算。
15. **变体差异**：Chat 版含 `pet.chat`，no-chat 版 exclude；新功能若依赖 chat 需在两条链路都验证。
16. **历史遗留清理**：旧 onefile 的 `_MEI*` 缓存、安装版旧自启项需 `scripts/cleanup_mei_cache.py` 等脚本清理，否则会出现「改了没生效」的错觉。
17. **ruff 仅 F 级**：格式/风格问题不会让 CI 变红，别指望 CI 帮你抓格式。
18. **环境性 flaky**：`test_drag_move_coalescing` 等定时精度用例偶发假红，重跑确认即可。

### 9.2 后续待办

| 优先级 | 事项 | 说明 / 切入点 |
|---|---|---|
| 高 | `window.py` 增量拆分 | 4599/4632；按 `docs/WINDOW_PY_SPLIT_GUIDE.md` 域地图拆控制器 |
| 高 | `modern_settings_dialog.py` 再拆分 | 已迈出第一步：「互动」域整页搬进 `pet/settings_interaction.py`（页内任务标签），本文件 2441 → 2347 行并**首次因拆分下调预算**；下一步按同法拆其余长域（「自动化与联动」94 行仍最长） |
| 中 | 离线音色兜底（候选：Windows SAPI / pyttsx3） | 当前 edge-tts 不可用时仅气泡；可评估本地离线音色作为第二合成后端 |
| 中 | 任务栏隐藏模式下的报时行为验证 | 隐藏/自动隐藏场景下气泡与播放位置的体验待专项验证 |
| 中 | 报时缓存管理入口 | 设置页可加「清理语音缓存」按钮（当前仅自动裁剪 200 文件） |
| 中 | 时区/系统时间变更下的槽位与台词排列行为 | 夏令时、手动回拨时钟时 `chime_slot` 与当天台词排列（按本地日期洗牌）的表现可补测试 |
| 低 | 自定义台词批量导入 | 当前仅文本域手填（一行一条）；可考虑文件导入与数量上限提示 |
| 低 | GIF 变体与语音报时共存验证 | GIF 变体走 `convert_to_gif.py`，需回归报时链路 |
| 低 | flaky 用例收口 | `test_drag_move_coalescing` 等定时精度问题根治 |

---

## 十、从 README 下沉的工程细节（2026-10-15 补录）

> 2026-10-15 把 `README.md` 收口为「用户优先」（下载/安装/使用/隐私/限制在前，开发者只留简洁入口），
> 本章接收从 README 下沉的工程细节，避免用户主页堆工程数字与实现口径。
> 本章数值均为**当时实测**，代码改动后请同步校准并写清命令/环境/样本量。

### 10.1 Harness 启动器（DeepSeek Harness / DSH）机制

用户可见的入口与行为在 `README.md`「桌宠窗口」一节；这里只记实现口径：

- **端口**：一键启动 `dsh web` 默认用 **38080**，可用环境变量 `DSH_PORT` 覆盖。
  `pet/harness_launcher.py:49` 的注释写明原因——3080 在部分 Windows 上会落入 winnat/Hyper-V
  的动态保留段（EACCES），端口监听不起来。
- **复用而非重复拉起**：拉起前先探测本机是否已有 dsh web 实例（默认端口与官方 3080 都算），
  有就直接打开现有实例。端口探测走 `socket.create_connection`；注意本机 loopback 对
  **未监听端口**不返回 RST 而是丢包，探测会走满超时（实测 38080 / 3080 / 59999 约 509–512 ms，
  对照有监听的 host 只需 0.2–0.6 ms）——这是机器特性，不是缺陷。
- **启动命令自动适配**：PATH 上的 `dsh` → node + npm 全局包 → 官方 `npx @deepseek-ai/dsh`；
  macOS 的 .app 环境额外探测 Homebrew/nvm 等常见目录；Windows 上 node/pnpm 解析覆盖
  nvm-windows / nvm / fnm / Volta / scoop 等布局。
- **重启 / 停止服务**：停止按「谁在监听该端口」反查属主（Windows `GetExtendedTcpTable`，
  POSIX `/proc/net/tcp` + `/proc/*/fd`），并**核验命令行确实是 dsh web** 才终止；端口被非 dsh
  进程占用或反查不到属主时一律只报告、不终止（防 pid 复用误杀）。macOS 无 `/proc`，反查不可用，
  会如实报告「读不到持有它的进程」。桌宠退出只收口**自己拉起的那份**，用户自己起的 dsh 不受影响。
- **自启门与收口例外**（设置页 hint、README 段落、代码三处同口径，
  `tests/test_requested_regressions.py::test_readme_harness_autostart_paragraph_matches_the_launch_gates`
  有机器守卫）：自启还要求同时开着 DSH 联动（联动关着时 dsh web 没有消费者，不会拉起）；
  关闭开关只是不再自动拉起，已经在跑的实例要等桌宠退出或关闭联动才收口；
  唯一例外是**在拉起探测期间**关掉开关，那一次刚拉起的实例会被立刻收掉。
- 逐项证据（「自拉起 pid 登记表」「桌面端只登记不杀」两轮收口的实测数字）见
  [`PR-REPORT-HARNESS-OWNERSHIP-2026-09-29.md`](PR-REPORT-HARNESS-OWNERSHIP-2026-09-29.md) 与
  [`PR-REPORT-HARNESS-SERVICE-TARGET-2026-10-06.md`](PR-REPORT-HARNESS-SERVICE-TARGET-2026-10-06.md)。

### 10.2 性能与内存治理（口径与键位）

- **解码链收敛**：同角色多窗共享一条进程内解码链（`pet/decode_fanout.py` 的 `DecodeFanoutHub`），
  3 窗只启动 1 个 ffmpeg 解码进程；ffmpeg 固定 `-threads 1`，并按 `ffmpeg_recycle_minutes`
  （默认 10 分钟）在圈边界定期回收，避免子进程内存无限爬升。失败无感回退：无发布者、断流等
  任何情况下消费端都自动回退本地解码，播放行为与关闭时一致。
- **首帧缓存预算**：`first_frame_cache_max_mb`（默认 8，范围 4–64）只保留点击/转向/拖拽等
  瞬时交互核的 pinned 缓存，idle/move 交给预测式预热与 LRU（历史现象是「每播一段新动画就
  +1.76 MB 不释放」的慢涨）。
- **启动与内存降载**：未启用点击/碰撞音效时不拉起 QtMultimedia（省约 38 MB）；
  PIL 只在「看看屏幕 / 主动识屏」截图路径懒加载。
- **频闪根因**：全屏自动隐藏排除截图覆盖层/工具窗口；Windows 光标穿透改用原生
  `WS_EX_TRANSPARENT`，不再用 `setWindowFlag` 重建原生窗口。
- **历史结论**：早期版本多开长时运行内存单调上涨（每只 220 MB+ 且不回落）；专项治理后
  「多只为同一进程内的多窗，共用 1 条解码链」，浸泡数小时无单调上涨。
  逐轮实测见本仓 `docs/INDEX.md` 的 PR 报告存档（PR #76、内存专项）与
  [`RELEASE-v4.3.0.md`](RELEASE-v4.3.0.md)「平台、性能与包体」节
  （帧序列素材磁盘 573.3 → 379.1 MB、单宠稳态 214.75 → 156.17 MB、设置窗打开中位 2238 → 1026 ms）。
- **内存调节三键**（无设置 UI，编辑数据目录 `config.json` 后重启生效，README「内存调节（高级）」同表）：
  `first_frame_cache_max_mb`（默认 8，4-64，多开时进程共享一份预算）、
  `predict_prewarm_lead_ms`（默认 350，有效 200–600，越界由 `_float_or_default` 夹到边界，**没有「关闭」档**
  ——`pet/config.py:2031` 与 `pet/window.py:423` 都按 200–600 夹取，写 0 只会得到 200；要停后台预热用省电模式）、
  `ffmpeg_recycle_minutes`（默认 10，2-120，0=不回收）。

### 10.3 模块一览（当前 `pet/` 与顶层目录）

```text
pet/
├── app.py                    # AppShell + PetInstance：进程级/每窗容器与装配（托盘、多窗共享）
├── config.py                 # 配置读取、迁移和持久化（reload 白名单 + schema 测试）
├── window.py                 # 桌宠主窗口（组合根；碰撞/平台层/动画链已拆出，受行数预算红线）
├── window_optional_services.py # 窗口可选服务懒装配 mixin（todo/file_eater 等）
├── collision.py              # 碰撞物理核心（纯 Python，无 Qt）
├── sprite_collision.py       # 进程内 sprite 碰撞世界（多宠统一世界 + 岛静态成员）
├── overlay_shell.py          # 单合成窗产品壳（overlay 拓扑入口：sprite 世界/托盘/指令通道）
├── overlay_spawn_state.py    # 活跃宠清单 + 无锁 slot 身份分配 + 每身份几何持久化
├── pet_sprite.py             # 合成窗内的宠物 sprite（帧签名缓存/拖拽轨迹/抛掷）
├── decode_fanout.py          # 同角色共享解码链（进程内帧扇出 DecodeFanoutHub，单向依赖约束）
├── frame_cache.py            # 通用字节预算 LRU（webm 元数据缓存等小缓存用）
├── perfstats.py              # 性能打点（PET_PERF_STATS=1 启用，atexit 落盘）
├── predictive_prewarm.py     # 预测式预解码预热（切动画前预拉下一段，默认提前 350ms）
├── platform_win.py           # Windows 平台层（鼠标穿透/全屏判定/PerPixel 输入/WS_EX_TRANSPARENT）
├── platform_mac.py           # macOS 平台层（NSWindow level/激活策略）
├── catalog.py                # 角色和动画素材发现
├── library.py                # 动画库访问（懒加载 + 优先级预热）
├── webm_clip.py              # WebM 播放（reader 线程/软停 re-arm/定期回收/fan-out 钩子）
├── speech_bubble.py          # 气泡绘制与交互
├── speech_bubble_text.py     # 气泡分页/定位纯函数
├── click_sound.py            # 点击音效（ClickSoundPool 单例封装）
├── desktop_notify.py         # 自绘右下角系统通知
├── slot_manager.py           # slot 身份/配置落种/旧 spawn 迁移/runtime 标记
├── file_eater.py             # 拖拽文件“吃”动画与统计（不真实删除/移动文件）
├── proactive\__init__.py     # 主动识屏陪伴（Watcher 编排）
├── proactive\limiter.py      # 主动识屏频控
├── proactive\memory.py       # 主动识屏记忆
├── agent_link.py             # Agent 联动监视器（多 Agent 事件源：CLI/IDE/SQLite 轮询）
├── multi_window_shared.py    # 进程级多窗共享子系统（agent_link/proactive/全屏 watcher）
├── vision.py                 # 视觉模型调用（看看屏幕/主动识屏；PIL 懒加载）
├── harness_launcher.py       # DeepSeek Harness 一键启动
├── modern_settings_dialog.py # 新版设置主对话框（已拆分瘦身，保留 re-export；受行数预算红线）
├── settings_widgets.py       # 设置控件库（自绘开关/SettingRow/ModernSelect 等）
├── settings_menu_layout_editor.py # 右键菜单布局编辑器
├── settings_theme_qss.py     # 设置主题 QSS（明暗）
├── todo\reminder.py          # 待办提醒调度（气泡/桌面通知；进程级单例）
├── todo\panel.py             # 待办管理面板（右键菜单「待办提醒」打开）
├── context_menus/            # 现代右键菜单建造器（注册表/图标/彩蛋入口/共享建造器）
├── chat/                     # 独立 AI 对话子系统（现代双栏 + 经典手机式）
│   ├── models.py             # 数据模型（ProviderConfig/ChatSession/...）
│   ├── providers.py          # Provider 请求与连接测试
│   ├── service.py            # 对话服务
│   ├── session_store.py      # 会话持久化（异步 writer + 注册表）
│   ├── geometry.py           # 聊天窗跟随定位（双 UI 共享纯函数）
│   ├── utils.py              # 会话标题/时间格式化（双 UI 共享）
│   ├── themes.py             # 聊天窗背景主题
│   ├── widgets.py            # 新版聊天窗（骨架：会话装配/发送编排/流式生命周期）
│   ├── activity_view.py      # activity 展示（思考/联网面板 + 工具执行卡片落点）
│   ├── attachments.py        # 附件接入（上限口径/校验/剪贴板临时物化）
│   ├── screen_access.py      # 抓屏适配器（GUI 线程抓屏 / PNG 编码 / 本地 OCR）
│   ├── legacy_widgets.py     # 经典手机式聊天窗
│   ├── markdown_view.py      # Markdown → HTML（md4c / GitHub 方言 / 不渲染原始 HTML）
│   ├── ai_settings_page.py   # AI 设置页
│   ├── modern_styles.qss / legacy_styles.qss
│   └── ...
└── updater.py                # 检查更新与发布资产解析

integrations/dsh-pet-bridge/  # DSH 桥接插件（Agent 联动）
packaging/
├── pet_entry.py              # Chat 构建入口
├── pet_entry_no_chat.py      # 无 Chat 构建入口
└── dsh-pet.iss               # Inno Setup 通用安装包脚本（/D 参数编译各变体）

scripts/
├── build_onedir.ps1          # Windows onedir 构建 + zip 绿色版打包（本地与 CI 共用入口）
├── build_macos.sh            # macOS .app 构建（本地与 CI 共用入口）
├── build_linux.sh            # Linux onedir 构建（本地与 CI 共用入口）
├── check_bundle_encoding.py  # 产物中文编码自检，构建脚本内自动调用
├── make_icon.py              # 从待机动画提取封面帧生成应用图标（assets/icon.ico）
├── convert_to_gif.py         # WebM → GIF 全量同步脚本
└── cleanup_mei_cache.py      # 检查/清理旧 onefile 版本遗留的 _MEI 缓存（默认预览）

tests/                        # 单元测试、Qt offscreen 测试和构建相关验证
                              # （含 test_architecture.py 架构红线：依赖方向 /
                              #  窗口私有面冻结 / 行数预算 / 孤儿簇守卫）
```

> 本表随 README 下沉于 2026-10-15（原 README「开发结构」节，正文逐字保留）；
> §1.3 的文件级结构总览仍是 2026-09-16 的基线快照（含语音报时定制标注），两表口径不同，互为补充。
> 给 `window.py` 加功能前必读 [`WINDOW_PY_SPLIT_GUIDE.md`](WINDOW_PY_SPLIT_GUIDE.md)：
> 它处于「只许瘦不许胖」的增量拆分公约下（CI 有行数预算红线），新功能先按公约拆对应控制器再动手。
> `modern_settings_dialog.py` 同理：控件库/菜单编辑器/AI 设置页/主题 QSS 已拆出，
> 再往主对话框塞新页面会被预算红线拦下。

### 10.4 人工验证清单（真实窗口）

不设置 `QT_QPA_PLATFORM=offscreen`，直接运行 `python -m pet` 或打包后的程序，重点检查：

1. 桌宠透明背景、鼠标穿透、拖动和动画播放没有回归。
2. 自言自语气泡位于角色形象正上方，靠近屏幕边缘时不会遮住角色。
3. 动作等待间隔只限制相邻非待机动画，不阻塞待机、转向和窗口操作。
4. WebM 播放速率切换后，当前片段和下一片段节奏都发生变化。
5. 聊天窗为无边框圆角窗口（窗外无方形背景）、位于桌宠可见形象旁边，跟随开关符合设置。
6. 切换会话和角色时，旧消息、旧流式气泡不会串入当前会话。

---

## 附录 A：常用命令速查

```powershell
# 源码运行
cd D:\dsh-pet
pip install -r requirements.txt
pip install edge-tts                # 需要语音合成时
python -m pet                        # 或 run.bat

# 测试与检查
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest -q
python -m pytest tests\test_voice_chime.py -q
python -m ruff check pet/ tests/
python -m compileall pet packaging scripts

# 打包
powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant webm-chat
# 产物：dist-onedir\dsh-pet-standalone-webm-chat-portable.zip

# 运行期目录（配置 + 语音缓存）
explorer "%APPDATA%\dsh-pet-standalone-webm-chat"
```

## 附录 B：关键位置索引

| 内容 | 位置 |
|---|---|
| 语音报时 11 键默认值 | `pet/config.py` 693-703 行 |
| 语音报时 reload 白名单 | `pet/config.py` 913-923 行 |
| 配置键三处登记护栏 | `tests/test_config_schema.py`（`DEFAULTS_SNAPSHOT` / `RELOAD_WHITELIST_SNAPSHOT`） |
| 语音报时纯逻辑总入口 | `pet/voice/chime.py`（`normalize_chime_config` 226 行、`chime_slot` 299 行、`build_chime_text` 313 行、`build_chime_bubble_text` 416 行、`pick_quote` 381 行、`cache_key` 454 行） |
| 语音报时服务 | `pet/voice/chime_service.py`（常量 125-127 行、`_on_tick` 194 行、`_maybe_precache` 218 行、`_bubble` 403 行、`_prune_cache` 460 行） |
| 语音报时设置页 | `pet/voice/chime_settings.py` |
| 语音报时设置页接入 | `pet/modern_settings_dialog.py` 928-931（构造）、1777-1791（域收集）、2133-2135（写回）、2221（试听） |
| 语音报时服务启停 | `pet/services/voice.py`（`_chime_wanted` / `_ensure_chime_service` / `_sync_chime_service`）、`pet/app.py`（菜单回调 `trigger_voice_chime_now` / `toggle_voice_chime`） |
| 菜单动作注册 | `pet/context_menus/registry.py` 125-133、219-224 行 |
| 菜单模板节点 | `pet/menu_templates/modern-default-v1.json` |
| 行数预算常量 | `tests/test_architecture.py`（`WINDOW_PY_LINE_BUDGET` / `MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET`） |
| 构建脚本 | `scripts/build_onedir.ps1`、`scripts/slim_bundle.py`、`scripts/check_bundle_encoding.py`、`scripts/verify_bundle_qt.py` |
| 相关工程文档 | `docs/ONEDIR_PACKAGING.md`、`docs/SETTINGS-CHANGE-GATES.md`、`docs/WINDOW_PY_SPLIT_GUIDE.md`、`docs/PR-REPORT-VOICE-CHIME-2026-09-15.md`、`docs/PR-MERGE-LESSONS-2026-09-12.md` |

*（内容由AI生成，仅供参考）*
