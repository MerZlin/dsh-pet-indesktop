# 动作专属音效包契约（issue #344 / #344b）

> **2026-11-18 范围收口**：常显版本/来源索引审计区与专属 pack 版本扩张已撤，音效运行时、导入结果、来源说明、逐段试听与原有包规则保留；定向主控复验通过，最终全量/包/实机待验。证据：`D:/dsh-pet-4.5/evidence/45/H0-2026-11-18-RANGE-CORRECTION-AND-REGRESSION.md`。
> **基线**：4.5.0 分支 `feat/45-asset-market-2`（基于主线 `cd07464f`）。
> **状态**：契约、扫描/映射/覆盖/缓存/开关/空态、安装侧与打包侧接线、**导入**与
> **逐段试听**（#344b，见 §九）**已实现并有测试**；
> **仓库里没有官方 shenshen 音效素材**（issue #344 只是需求，未提供音频），所以
> 默认表现仍是「静音空态」——本文件描述的是**机制**：谁能被找到、谁能被导入、
> 谁能被试听。默认不会推销任何声音，也不许诺任何试听效果。
> 相关：[`PACK-PUBLISHING.md`](PACK-PUBLISHING.md)（素材包发布）、
> [`ASSET-PIPELINE.md`](ASSET-PIPELINE.md)（动画素材）、
> [`SETTINGS-CHANGE-GATES.md`](SETTINGS-CHANGE-GATES.md)（两个新键与导入/试听面的准入记录）、
> [`INDEX.md`](INDEX.md)（文档入口）。

## 一、一句话

**动画名 ↔ 同名 wav**：一段动画起播时，找这一段动画的音效（安装清单 → 包内
`sounds/` → 用户自定义覆盖），交给既有唯一音效通道播放；**没有素材就没有声音**，
不伪造、不合成、不占位。

## 二、素材放在哪里（三层，后者被前者覆盖）

| 层 | 位置 | 谁产出 | 覆盖优先级 |
|---|---|---|---|
| 安装清单（权威） | `<角色素材目录>/character.json` 的 `sounds` 列表 | 分包安装（`pet/pack_download.py`）在**同一笔安装事务**里校验并合并 | ③（最低） |
| 包内约定目录 | `<角色素材目录>/sounds/<动画名>.wav`（同名）<br>`<角色素材目录>/sounds/manifest.json`（显式映射） | 角色包作者（`scripts/build_character_pack.py` 收集） | ③（与上一行同一层，清单命中时以清单为准） |
| 用户自定义覆盖 | `<配置目录>/sounds/actions/<动画名>.wav`<br>`<配置目录>/sounds/actions/manifest.json` | 用户自己放（沿用 `sounds/click.wav` 那种"放进去即生效"的机制） | ①（最高） |

- `<角色素材目录>` = `catalog.resolve_character_video_dir(角色)` 的结果：活动包指针
  指向的版本目录 > 外部 `videos` > 内置素材。
- `<配置目录>` = `Config.dir`（用户数据目录下的应用目录）。
- **只收 `.wav`（PCM）**：不收 mp3/ogg。理由是"音效一响就拉起 ffmpeg 后端
  （实测常驻约 40MB）"这条既有教训——wav 走 winmm 直放，无转码、无缓存目录。
  这一条现在有两个**执行点**，都不是"静默跳过"：
  ① 导入（§九）逐条拒绝并写明文件名/后缀/判据；
  ② 运行时扫描把 ``.mp3``/``.ogg``/``.flac``/``.m4a``/``.wma``/``.aac``/``.opus``
  这些文件写进 ``SoundIndex.problems``（例：「`轻轻.mp3` 不会被播放：动作音效只收
  `.wav`（当前是 `.mp3`；压缩音频要转码链与缓存目录，本版不做）」），`README.txt`、
  封面图这类**非音频**文件静默掠过（不算噪音）。
- 动画名 = 素材库里的 clip 名（如 `涮火锅`、`点击回应 - 开心跃动`）。文件名与它
  **逐字相同**（含空格与全角括号），不改写、不做模糊匹配。

### 显式映射文件格式（包内与自定义目录同格式）

```json
{
  "schema": 1,
  "mappings": {
    "涮火锅": "huoguo.wav",
    "点击回应 - 开心跃动": "click_happy.wav"
  }
}
```

- `mappings` 的值是 `sounds/` 下的相对路径或文件名；**不许绝对路径 / `..` 上跳**
  （与包内索引 `safe_rel_dir` 同一把尺），越界条目记进问题列表并忽略。
- 显式映射优先于同名兜底；未被映射覆盖的同名文件仍然可用（两个来源合并）。
- 坏 JSON / 错 schema 只降级成"同名兜底"并记录原因，绝不中断播放链路。
- **兼容旧清单**：schema 仍为 1，只消费 `schema` 与 `mappings`；旧 `pack` 等未知字段惰性忽略，不读取/展示版本、不为其迁移或新增写入。保留原有包规则与音效来源说明。

### 安装清单格式（`character.json` 的 `sounds`）

```json
"sounds": [
  {"name": "涮火锅", "file": "sounds/涮火锅.wav", "sha256": "<64 位十六进制>", "bytes": 123456}
]
```

- 由 `part.json` 的可选 `sounds` 字段带进来（见 §四），安装时逐文件算 sha256 校验，
  通过才落地并合并进索引。
- 运行时扫描**以清单为准、失败关闭**：清单里声明了但盘上缺文件、或摘要不符 → 这段
  不播、记进 `problems`，**不**回退去猜一个同名文件（回退等于用未校验内容顶替校验结论）。

## 三、开关、音量与默认值（默认安全）

| 配置键 | 默认 | 语义 |
|---|---|---|
| `action_sound_enabled` | `False`（**关**） | 动作音效总开关。关着时行为与改动前逐位相同（一声不出） |
| `action_sound_volume` | `0.70` | 动作音效音量（0~1，`0` = 静音但不算关闭）。与这只宠物的点击/碰撞音量分开 |

- 两键都是**全局**偏好（素材随角色包走，不按宠物各存一份音量），设置页位置：
  互动 → 点击与音效 → 点击反馈组，排在「试听音效」之后。
- **默认关**的三条理由：① 仓库当前没有可用素材，默认开 = 让用户面对一个"开了也没
  声音"的开关；② 音量/存在感是主观偏好，动作音效是**环境音**，不该在用户没要求时
  自己响；③ 与既有的主动打扰型能力同口径（`voice_chime_enabled`、`todo_reminder_speak`、
  `festival_reminder_speak` 全部默认关）。
- **体积语义**：音效随 **core** 分件下发——即"用户已经下载了的那一块"，不产生额外的
  下载/更新单位；单文件上限 32 MiB、单分件最多 1024 段（`pet/pack_download.py` 的
  `MAX_SOUND_BYTES` / `MAX_SOUND_COUNT`）。WAV 未压缩，作者侧要按需截短，不要塞整首歌。
- **隐私语义**：音效只在本机播放，不上传、不联网、不产生任何日志正文；文件名与动画名
  相同，不含用户输入内容。自定义覆盖目录由用户自己管理（应用只读，不删除）。

## 四、分发：与帧序列同一条链（不并行两套）

- `part.json` 新增**可选** `sounds` 字段：

  ```json
  {
    "schema": 1, "id": "shenshen", "...": "...",
    "clips": [ ... ],
    "sounds": [
      {"name": "涮火锅", "file": "sounds/涮火锅.wav", "sha256": "...", "bytes": 123456}
    ]
  }
  ```

- 校验口径（`pet/pack_download.py`）：只许 `sounds/` 下、只许 `.wav`、`sha256` 必填、
  `name` 段内唯一；解包前白名单从 `{.webp, .json}` 扩到 `{.webp, .json, .wav}`，其余
  文件类型仍然拒。
- 安装事务与帧序列**同进退**：先记账（`journal.sound_files`）后落地，旧文件改名
  `__old__` 留到索引提交之后才删；`phase=place` 崩溃只会删"本次新放"的文件，
  `merge` 阶段发现音效不完整 → 整笔回滚（宁可不装，也不装一个"看起来有音效、
  播出来是别的东西"的包）。
- 索引只有一处真相：音效清单合并进**同一个** `character.json`（`sounds` 键），
  不新增第二个清单文件、不新增第二个安装器、不新增第二个更新状态。
- 发行不可变：同名音效换了内容 = 必须抬版本号（与帧序列同一条纪律）。
- 打包侧：`scripts/build_character_pack.py` 收集 `<角色目录>/sounds/*.wav` 并随
  **core** 分件下发；发布门在"真装一遍"之后额外核一遍"声明 N 段 = 装完可用 N 段"。
  extra 分件不带音效（extra-only 安装不该凭空造出半个角色）。

## 五、优先级与相互打断（一处判据：`pet/action_sound.py::decide`）

    语音通道（报时 / 台词 / 回复朗读）  >  点击音效  >  动作音效

判定顺序（同时也是 `Decision.reason` 的取值顺序）：

| 顺序 | 条件 | reason | 行为 |
|---:|---|---|---|
| 1 | 总开关关 | `disabled` | 不出声 |
| 2 | 免打扰（手动或全屏等效） | `quiet` | 不出声（与点击音共用同一份 `quiet_mode` 判据） |
| 3 | 语音通道正在发声 | `speech` | **让路**：不排队、不补播，绝不打断正在念的那句 |
| 4 | 歌词/唱歌联动活跃 | `lyrics` | 让路（歌本身在放，桌宠不叠音） |
| 5 | 点击音刚响（0.3s 保护窗内） | `click` | 让路：交互反馈不被环境音效叠掉 |
| 6 | 距上一段动作音效 `< MIN_GAP_S`（0.35s） | `min-gap` | 不出声（连续动作不连珠炮） |
| 7 | 同一段动作冷却中（`CLIP_COOLDOWN_S` = 8s） | `clip-cooldown` | 不出声（idle/移动循环重播不轰炸） |
| 8 | 其它 | `play` | 出声音量为 `action_sound_volume` |

- 占用判据全部是**可注入的 provider**，任一 provider 抛异常一律按"没占用"处理——
  音效绝不许掀掉动画链路。
- **缓存**：索引按（角色 + 素材目录 + 自定义目录）缓存，`INDEX_TTL_S = 5s` 过期后先比一次
  变更戳（素材目录、清单文件、清单声明的映射目标与其最近的**存在**上级目录）——没变只续期、
  变了才重扫；`refresh()` 是"要立刻生效"的主动出口。wav 本身不需要转码缓存（不新增缓存目录）。
- **TTL 不是可选的**（#344b 补这一句）：素材目录的变化（用户手放/导入 wav、换掉 manifest）
  **没有任何变更通知链**，而 `refresh()` 只有"我知道刚变了"这种主动出口——导入面板会调它，
  别处不该依赖它。只靠 `refresh()` 的表现就是"文件放进去了、到重启前都没声音"（既有回归的
  原样）。所以保鲜期必须自己生效；代价只是过期后那一次变更戳（几处 `stat`，实测 0.374 ms /
  5s 周期），而不是每拍整扫（106 段 ≈ 22 ms，落在起播路径上就是掉帧）。
  端到端守卫：`tests/test_action_sound_import.py::
  test_imported_pack_goes_live_without_restart_after_ttl`（真播放器 + 真导入，TTL 内吃缓存、
  过期后自己看见新素材）。
- 没有素材时 `reason == "no-material"`，`status()` 会给出 `count/problems`——这就是
  设置页/报告里那个"0 段"的空态来源。

## 六、接缝（谁在什么时候问）

- 起播点：`pet/pet_sprite.py::PetSprite.bind_clip` 成功拿到 clip 之后转发一次
  `_clip_started_cb(sprite, name)`；`restart_clip()` 的圈内续播**不算**新起播。
- 挂接：`pet/sprite_behavior.py::BehaviorController._ensure_hooks`（与圈末回调同一处），
  `forget()` 时归还（跨屏移交不串味）。
- 播放出口：`click_sound.play_sound`（Windows 下 winmm 直放），**不新造播放器**。
  提交用 `QTimer.singleShot(0, ...)` 推到下一轮事件循环，避免在绑定点上同步阻塞。
- 壳接线：`pet/overlay_shell.py` 建 `ActionSoundPlayer` 并把四个占用判据接到既有对象
  （语音通道对象、`_music_sing_active`、`SpriteSoundPlayer.last_play_at`、`quiet_mode`）。
- **已知边界**：两条拓扑都接线了，起播点各一处。overlay（默认）是
  `pet/pet_sprite.py::PetSprite.bind_clip`（经 `sprite_behavior.BehaviorController` 挂接）；
  legacy 捕获窗（`stream_capture_mode`）没有 `PetSprite`，起播点是
  `pet/window_playback.py::WindowPlaybackMixin._switch`（`movie.start()` **确认接受**之后才通知一次，被拒不算
  起播），接线落在 `pet/services/window_wiring.py`（每窗创建/切角色共用那处）。两者走同一个
  `action_sound_wiring.install()/clip_started()`、同一个 `decide`、同一份
  `_main_config` → `window_alerts.quiet_suppressed` 判据——窗口上**没有**第二份配置视图。

## 七、发布与自验（素材作者）

```powershell
# 1. 把音效按动画名放进角色目录（不入仓库的需要走 §四的分件）
#    assets/characters/shenshen/sounds/涮火锅.wav
# 2. 打包（音效自动随 core 分件）
python scripts/build_character_pack.py --character shenshen --version 2.1.0 `
    --url-base "https://github.com/MerZlin/dsh-pet-indesktop/releases/download/assets-v1"
```

发布门会额外核对"声明 N 段 = 装完可用 N 段"；缺一段即不许发（`PACK-PUBLISHING.md` §6）。

用户侧自验：设置 → 互动 → 点击与音效 → 打开「动作音效」→ 让桌宠播一段该动作 →
出声即通；不出声时先看「桌宠 → 角色与素材」页的「动作音效：N 段」那一行是不是 0。

没有角色包音效时，用户自己那条路是 §九：在同一页「动作音效包」里**导入**一个目录或
zip（或把 wav 直接放进 `<配置目录>/sounds/actions/`），最多 5 秒后生效；那一段是否
装进去了，看同页导入结果、来源说明和逐段试听，不用翻日志。

## 八、明确没做（不要当已完成）

- **官方 shenshen 专属音效素材**：issue #344 请求的是"为 shenshen 制作"，仓库里既没有
  音频文件也没有来源授权声明，本批**不生成、不伪造**。素材到位后只需按 §二/§四放文件、
  打包（或让用户按 §九导入），不需要改代码。**代码侧（导入、运行时扫描、逐段试听）已就绪，
  缺口只在素材与授权。**
- 压缩音频（mp3/ogg）支持：会拉起转码链与缓存目录，收益不抵成本。**这一版仍然不做**，
  但不再是"不提"——§二的两个执行点会逐条说明为什么没有播放某个文件。
- 音效与音乐的**声道级**协调（只做判据级让路，不做混音/闪避）。
- 导入侧**不做**：卸载/删除已导入的音效（导入不删任何文件，见 §九）、
  编辑动画名到文件的映射（用户要改就改 `manifest.json` 原文，格式见 §二）、
  从 url/压缩包以外的地方拉包（不做网络导入）。

## 九、导入与逐段试听（#344b）

实现：`pet/action_sound_pack.py`（导入，Qt-free）、
`pet/action_sound_audition.py`（试听，Qt-free）、
`pet/settings_domains/sound_pack.py`（设置页面板）；
入口：「互动 → 点击与音效 → 点击反馈 → 动作音效包」。

### 导入（目录或 zip）

- **装进哪一层**：用户自定义覆盖层 `<配置目录>/sounds/actions/`（§二第 ① 层，优先级
  最高）。不往角色包里写——那是分包安装（`pack_download`）的地盘，两套写入者同写一棵树
  迟早对不上账。装完**不需要重启**：运行时按 `INDEX_TTL_S` 自保鲜（§五），最多 5 秒生效。
- **包格式**：与运行时读的 `manifest.json` **同一个**（§二），不新增第二套包格式；
  只消费 `schema` 与 `mappings`；旧 `pack` 等未知字段惰性忽略，不追加版本元数据。
- **段名归属**：manifest 显式映射优先，其余按文件名（去后缀）兜底——与运行时同一规则，
  所以"包里有 `huoguo.wav` + 映射 `涮火锅→huoguo.wav`"和"包里有 `涮火锅.wav`"两种包都行。
  导入后**每段都写成显式映射**（不留"靠文件名猜段名"那一层巧合）。
- **拒绝 / 忽略都逐条可见**（`ImportResult.rejected` / `.ignored`，设置页原样显示）：
  非 `.wav` 的音频、改了后缀的非 RIFF 文件、越界路径（含 zip 里的 `../x`）、超大文件
  （`MAX_SOUND_BYTES = 32 MiB`，与分包同一档）、段名重复、段数超上限
  （`MAX_SOUND_COUNT = 1024`）、manifest 指向包里没有的文件。
  **一段都装不上时一个字节都不写**；已有 `manifest.json` 读不开时**拒绝覆盖**（那会丢掉
  用户手写的段名映射），只留一条可读原因。
- **不删不改**：只复制文件、只合并映射；用户手写映射逐字保留；同名文件被重导时内容被覆盖
  （导入的本意），并在结果里点名"替换了哪几段"。旧文件（不再被引用的）留在原地——它们仍然
  可用，可在逐段试听中确认，本功能**不**替你删文件。
- **可核对**：导入结果逐条显示装入、替换、拒绝与忽略；来源说明和逐段试听保留。不提供常显版本/来源索引审计区或索引导出 API，不声明包版本。

### 逐段试听

- 一行一段（段名 + 播放/停止）。**播放只走唯一出口** `click_sound.play_sound`（Windows
  下 winmm 直放）：不新造播放链、不碰 QtMultimedia、不建第二个缓存目录。停止走
  `click_sound.stop_all()`（同一条链自己的句柄/音效对象，只停不丢对象）。
- **不写任何持久状态**：`ActionSoundAudition` 的构造面里没有 config、没有播放器
  （`tests/test_action_sound_audition.py::test_audition_has_no_persistent_state_surface`
  钉着），它够不着配置，也够不着 `ActionSoundPlayer` 的节流账。
- **不触发节流/冷却记账**：试听**不**经过 `decide` / `on_clip_started`，所以
  `_last_play_at`、逐段 `CLIP_COOLDOWN_S`、`last_reason` 一位都不动。否则用户会听到
  "试听完再让桌宠动，它就不响了"（试听那一口白吃掉 8 秒冷却）。
  守卫：`test_preview_does_not_eat_the_next_real_play`。
- **试听不看开关**：`action_sound_enabled` 出厂是关的，用户正是要在打开之前先听一段；
  音量取 `action_sound_volume`（只读）。
