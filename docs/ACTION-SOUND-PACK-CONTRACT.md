# 动作专属音效包契约（issue #344）

> **基线**：4.5.0 分支 `feat/45-asset-market-2`（基于主线 `cd07464f`）。
> **状态**：契约、扫描/映射/覆盖/缓存/开关/空态、安装侧与打包侧接线**已实现并有测试**；
> **仓库里没有官方 shenshen 音效素材**（issue #344 只是需求，未提供音频），所以
> 默认表现是「静音空态」——本文件不描述、也不许诺任何试听效果。
> 相关：[`PACK-PUBLISHING.md`](PACK-PUBLISHING.md)（素材包发布）、
> [`ASSET-PIPELINE.md`](ASSET-PIPELINE.md)（动画素材）、
> [`SETTINGS-CHANGE-GATES.md`](SETTINGS-CHANGE-GATES.md)（两个新键的准入记录）、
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
- **缓存**：索引按（角色 + 素材目录 + 自定义目录）缓存，`refresh()` 清空；wav 本身
  不需要转码缓存（不新增缓存目录）。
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
- **已知边界**：legacy 捕获窗拓扑（`stream_capture_mode`）走的是 `PetWindow._switch`，
  没有 `PetSprite`，本批**未接线**（那边一行也没有；不是"接了无效"）。overlay 拓扑
  （默认）已接线。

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

## 八、明确没做（不要当已完成）

- **官方 shenshen 专属音效素材**：issue #344 请求的是"为 shenshen 制作"，仓库里既没有
  音频文件也没有来源授权声明，本批**不生成、不伪造、不试听**。素材到位后只需按 §二/§四
  放文件、打包、发布，不需要改代码。
- 逐段试听按钮（没有素材就没有可试听的对象，加了也是空按钮）。
- 压缩音频（mp3/ogg）支持：会拉起转码链与缓存目录，收益不抵成本。
- legacy 捕获窗拓扑的接线（见 §六）。
- 音效与音乐的**声道级**协调（只做判据级让路，不做混音/闪避）。
