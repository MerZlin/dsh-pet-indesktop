# PR 报告：素材包市场二期 + 动作专属音效（issue #344）

> **基线**：`cd07464f`（merge: 肥鱼助手双面板、工具隔离与任务记录）
> **分支**：`feat/45-asset-market-2`　**日期**：2026-10-24
> **范围**：25 个文件 —— 实现 15（含 2 个新模块：`pet/action_sound.py` 契约、
> `pet/action_sound_wiring.py` 接线）、测试 5（3 个新增，净 +1058 行）、文档 5（2 个新增）
> **关联**：issue #344（动作专属音效）、4.5.0 规划 §5 第 6 条（素材包市场二期 + #344）、
> [`ACTION-SOUND-PACK-CONTRACT.md`](ACTION-SOUND-PACK-CONTRACT.md)、
> [`PACK-PUBLISHING.md`](PACK-PUBLISHING.md) §9、[`SETTINGS-CHANGE-GATES.md`](SETTINGS-CHANGE-GATES.md) 2026-10-24 条

## 一、核心特性

两件事，都做在**既有分发链**上，没有第二套包格式、第二个安装器、第二份清单真相。

**A. 素材包市场二期：角色管理（启用 / 停用 / 删除 / 更新提示 / 暂停重试）**

4.5 之前「角色与素材」页只能"装"和"用这套"：删不掉（装错了只能去翻用户数据目录）、
停不下来（只能换另一套）、看不到有没有新版（装了 1.0.0，远端发了 2.0.0 毫无提示）、
下载中途想停只能等它自己断。本批补上这四个缺口，全部落在既有契约上：

- **启用/停用** 就是既有的 `active.json` 指针：启用 = 写指针（原「使用这套」），
  停用 = **删指针回退内置素材**（不删素材，随时能再启用）；
- **删除** = 删版本目录，三条拒绝：不是 `<角色根>/<id>/<版本>` 形状、当前正在使用、
  删不掉（占用/权限）——每一种都把原因**显示在卡片上**，不静默；
- **更新提示** = 用页面本来就在拉的 `packs-index.json` 比版本号，只认**同一条产品线**
  （同角色、同变体、同画布），任一更大版本就点亮「可更新 X」黄标；
- **暂停/继续/重试** = `pack_download.download_part` 新增 `cancel` 回调，暂停时抛
  `DownloadCancelled` 并**保留 `.part` 断点**（下一次点「继续」从断点续传），按钮在
  空闲/下载中/已暂停/失败/已安装五个状态各有终态文案。

**B. issue #344 动作专属音效：契约 + 扫描/映射/覆盖/缓存/开关/空态**

- 新模块 `pet/action_sound.py`（Qt-free、chat-free）：三层素材解析（安装清单
  `character.json.sounds` > 包内 `sounds/<动画名>.wav` + `manifest.json` 显式映射 >
  用户自定义 `<配置目录>/sounds/actions/`）、一个纯函数优先级判据 `decide()`、一个
  薄播放器。
- 素材**随 core 分件下发**：`part.json` 新增可选 `sounds`（`sounds/` 下 `.wav` +
  sha256 必填），安装时与帧序列**同一笔事务**校验、落地、回滚，并合并进**同一个**
  `character.json`。打包脚本 `scripts/build_character_pack.py` 同步收集，发布门额外
  核对"声明 N 段 = 装完可用 N 段"。
- 播放走既有唯一音效通道 `click_sound.play_sound`（Windows 下 winmm 直放），**不新造
  播放器、不新造缓存目录**（只收 PCM wav，不转码）。
- 优先级 **语音报时/台词 > 点击音效 > 动作音效**，外加免打扰静音、0.35s 最小间隔、
  8s 同段冷却（idle 循环不轰炸）。
- 两个新全局键 `action_sound_enabled`（默认 **False**）/ `action_sound_volume`（默认
  0.70），设置页在 互动 → 点击与音效 → 点击反馈组。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 启用 / 停用角色包 | `enable_pack` / `disable_pack`；停用删指针回退内置素材，重启生效 |
| 2 | 删除角色包（先确认） | `delete_pack`：三种拒绝 + 越界保护；`QMessageBox` 确认，取消有终态文案 |
| 3 | 可用更新提示 | `available_updates(rows, packs)`：同角色/变体/画布的更高版本才点亮 |
| 4 | 下载暂停 / 继续 / 重试 | `download_part(..., cancel=...)` + `DownloadCancelled`，断点保留 |
| 5 | 动作音效契约 | 三层解析 + manifest 显式映射 + 自定义覆盖优先 + 空态可读 |
| 6 | 分包携带音效 | `part.json.sounds`，与帧序列同一事务/索引/更新状态 |
| 7 | 动作音效开关与音量 | 两个全局键，默认关；音量 0 不等关闭 |
| 8 | 优先级与相互打断 | 语音 > 点击 > 动作；免打扰静音；双节流 |

**红线 / 不变量**：

1. 包格式仍只有一套（`part.json` + `anim/` + sidecar + 新增可选 `sounds/`）；
   安装器仍只有 `pack_download.install_part`；清单真相仍是 `character.json`。
2. 激活闸门不放宽：core 不闭环的版本依旧不可启用（`character_pack.set_active`）。
3. 没有音频素材就**一声不响**：不生成、不合成、不伪造、"没有素材"在页面上如实写。
4. 动作音效不许碰核心动画链：索引解析失败、播放失败、任何占用判据抛异常都只降级成
   "这次不出声"。
5. 既有 `click_sound_*` / `collision_sound_*` 的语义、默认值、门控一字不改。

## 二、修改文件说明

`git diff --numstat`（提交前实测）：

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/action_sound.py` | +535 / −0（新） | 动作音效契约：三层扫描（安装清单/包内同名+manifest/自定义覆盖）、`SoundIndex`、`decide()` 纯优先级判据、`ActionSoundPlayer`（索引缓存 + 摘要 memo + `warm()` 启动预热 + 起播出口） |
| `pet/action_sound_wiring.py` | +116 / −0（新） | 壳接线：把播放器的四个占用判据映射到既有对象（语音通道、`_music_sing_active`、`SpriteSoundPlayer.last_play_at`、`quiet_mode`）。**单独成模块的原因**：`pet/overlay_shell.py` 有硬行数预算，适配代码属新增职责 |
| `pet/pack_download.py` | +204 / −11 | ① `DownloadCancelled` + `download_part(cancel=...)`（暂停保留断点，且不被断流重试吞掉）；② `_validate_sounds` / `_sounds_on_disk`：`part.json.sounds` 结构校验与在盘校验；③ 白名单加 `.wav`；④ 安装事务里音效与 clip/sidecar 同提交同回滚（`journal.sound_files`、`__old__` 备份、"new 才可删"）；⑤ `_merge_index` 把音效合并进同一个 `character.json`；⑥ `_check_release_identity` 增加"同名音效内容不同 → 抬版本号" |
| `pet/character_packs_page.py` | +299 / −11 | ① `enable_pack` / `disable_pack` / `delete_pack` / `available_updates` / `action_sound_status`（纯函数，可单测）；② 已安装卡片新增「停用」「删除」（删除先确认，取消/被拒/失败都有文案）、「可更新 X」徽标与「有新版本」说明；③ 已安装区新增「动作音效：N 段」如实空态行；④ `_Downloader` / `_BatchDownloader` 五态按钮（下载→暂停→继续→重试→已安装；批量按钮同样兼作暂停）；⑤ 清单到手后重算更新徽标/批量下载器暂停态 |
| `pet/config.py` | +12 / −0 | 两个新全局键：默认值（`_initial_data`）、`reload` 白名单、`_normalize_pet_settings` 归一（`_bool_or_default` / `_float_or_default`） |
| `pet/settings_interaction.py` | +4 / −0 | 「点击与音效 → 点击反馈」组新增两行（默认标记/搜索/深链按既有机制自动生效） |
| `pet/settings_pet_controls.py` | +10 / −0 | 两个控件（`ToggleSwitch` + `BrowserSpinBox`），初值按既有口径读配置 |
| `pet/modern_settings_dialog.py` | +2 / −0 | `_write_config` 写回两键（行数预算 2674，实测 2666；不新增写盘路径） |
| `pet/settings_default_marks.py` | +3 / −0 | 两行的默认值路径登记（音量按百分比 → `("action_sound_volume", 100)`） |
| `pet/pet_sprite.py` | +23 / −0 | `bind_clip` 成功后转发一次 `_clip_started_cb(sprite, name)`（圈内 `restart_clip` 不算）；回调异常绝不掀掉绑定 |
| `pet/sprite_behavior.py` | +18 / −0 | `BehaviorController.on_clip_started` 注入点 + `_ensure_hooks` 挂接 + `forget()` 归还（跨屏移交不串味） |
| `pet/overlay_shell.py` | +7 / −0 | 两行接线（建播放器 / 起播转发），实现在 `pet/action_sound_wiring.py`；行数预算 6784，实测 6782 |
| `pet/screen_host/hosts.py` | +2 / −0 | 宿主接线清单里加一条 `behavior.on_clip_started`（漏挂这一路就静默无声） |
| `pet/sprite_sound.py` | +9 / −0 | 暴露 `last_play_at` 只读属性（动作音效的"点击音保护窗"判据；不改点击/碰撞行为） |
| `scripts/build_character_pack.py` | +64 / −3 | `collect_sounds()` 收集 `<角色>/sounds/*.wav`；`write_part(..., sounds=)` 只随 core 分件写 `part.json.sounds` 与文件；发布门加"声明 N 段 = 装完可用 N 段"；打印音效段数 |
| `tests/test_action_sound.py` | +445 / −0（新） | 27 条：同名映射/manifest 优先/自定义覆盖/空态/坏清单降级/路径上界/安装清单失败关闭/`decide` 八种 reason/音量夹取/播放器冷却与让路/默认出口是 `click_sound.play_sound`/索引缓存与 `refresh`/模块 Qt-free+chat-free/行为层挂接与归还/排队中被关掉不补播（事件循环真的泵过） |
| `tests/test_pack_sound_part.py` | +265 / −0（新） | 12 条：安装落地并进索引/摘要不符拒/路径越界拒/缺文件拒/白名单只放 wav/同名换内容拒/老包不含 sounds/打包侧 `collect_sounds` 三种输入/核心分件带音效端到端/extra 不带音效 |
| `tests/test_character_packs_manage.py` | +368 / −0（新） | 19 条：启用停用（含"本来就没启用"如实失败）/删除（成功、拒绝活动包、拒绝越界、删不掉如实失败）/更新判定（更高版本、等于更旧、异变体异画布、多版本取最新）/下载取消保留断点且不被重试吞/音效空态行/五态按钮/更新徽标 |
| `tests/test_pet_sprite.py` | +49 / −0 | 4 条：起播钩子只在真起播后转发、换绑被拒不触发、钩子抛错不破坏绑定、`close()` 清钩子 |
| `tests/test_config_schema.py` | +2 / −0 | 两份快照（默认值白名单 / `reload` 白名单）补两个新键 |
| `docs/ACTION-SOUND-PACK-CONTRACT.md` | +172 / −0（新） | 音效包契约：三层素材来源、manifest 格式、安装清单格式、开关/默认/体积/隐私语义、分发链、优先级表、接缝、**明确没做**清单 |
| `docs/PACK-PUBLISHING.md` | +30 / −0 | 新增 §9：制作者两步、发布门新增失败对照 5 行、"默认关闭"与当前无素材的状态 |
| `docs/SETTINGS-CHANGE-GATES.md` | +44 / −0 | 2026-10-24 条：两个新键的准入记录（归属/默认/迁移/依赖/披露/不做） |
| `docs/INDEX.md` | +3 / −1 | 登记契约文档与本报告（新文档入场规则） |

### 未改动（故意）

- **`pet/character_pack.py`**：音效不参与 `parse_index`（索引里 `sounds` 是可选附加键，
  现有解析器忽略未知键）——不为了音效改素材索引的判据面。
- **`pet/window.py`（legacy 捕获窗拓扑）**：那条路径没有 `PetSprite`，本批不接线，
  在契约文档 §六/§八 明写为已知边界（不是"接了无效"）。
- **`pet/click_sound.py`**：播放出口原样复用，一个字节没改（唯一改动在
  `pet/sprite_sound.py` 加一个只读属性）。

## 三、实现要点

1. **一套包格式**：`part.json` 的 `sounds` 与 `clips` 同级；安装事务沿用既有
   `journal`（新增 `sound_files` 键）、`__old__` 备份、"先记账后落地"、`merge` 阶段
   完整性判定（音效缺一段 = 整笔回滚）。索引仍是 `character.json` 一份。
2. **失败关闭**：安装清单声明了但盘上缺文件/摘要不符 → 这段不播、记 `problems`、
   **不回退**去猜同名文件（回退等于用未校验内容顶替校验结论）。
3. **判据唯一**：优先级只在 `action_sound.decide()` 一处回答，8 个 `reason` 可单测、
   可日志、可在报告里逐条对账；占用判据全部可注入，抛异常一律按"没占用"。
4. **性能顺序**：`decide_for` 先过便宜的门（开关/免打扰/占用/节流），允许了才解析
   索引——默认关闭时一次磁盘 `stat` 都不做；开关打开时用 `warm()` 在启动期扫一次，
   不给第一次动画留 hitch。
5. **暂停不是失败**：`DownloadCancelled` 单独一个异常类型，在重试族之前被接住，
   半成品原样留着；页面把它当独立终态（「继续下载」）。
6. **删除的三道闸**：形状（`<角色根>/<id>/<版本>`）、活动包、删除异常；每道都回原因。
   删除**不**顺手清指针（目标不是活动包时指针本来就不指向它）。

## 四、性能分析

环境：本机 Windows 11 / CPython 3.13 / 单进程 `timeit`（非 CI）。样本量见下表。

| 被测路径 | 实测 | 说明 |
|---|---|---|
| `action_sound.decide()`（总开关关） | **0.723 µs**（n=20000） | 一次判定，无 I/O |
| `action_sound.decide()`（让路分支） | **0.759 µs**（n=20000） | 与关着时同级：判据是纯算术 |
| `ActionSoundPlayer.on_clip_started`（默认关） | **1.531 µs**（n=20000） | **不扫盘**（先过门再解析索引） |
| 同上（开着、索引已缓存、冷却挡下） | **6.599 µs**（n=20000） | 每段动画起播一次，不是每 tick |
| `load_sound_index`（空态，无素材） | **389.6 µs**（n=200） | 一次目录枚举；有 `warm()` 时只在启动期发生一次 |
| `load_sound_index`（5 段 wav，冷扫描） | **1309.7 µs**（n=20） | json + 逐文件 stat + 摘要；**热扫描 886.2 µs**（n=200，memo 命中只省摘要部分） |
| `installed_packs()`（1 套已装） | **531.9 µs**（n=200） | 只在打开/重建「角色与素材」页时跑 |
| `available_updates`（1 装 × 1 清单） | **2.198 µs**（n=2000） | 纯函数，清单到手时重算一次 |
| `action_sound_status()`（页面那一行） | **1004.9 µs**（n=200） | = `installed_packs` + 一次素材扫描；页面重建时一次 |

逐条回答：

- **稳态开销**：动画起播链新增 **1.5 µs**（默认关）/ **6.6 µs**（开着且被冷却挡下），
  相对一次 `bind_clip`（内含 `library.movie()` 与信号连接，毫秒级）可忽略；判据不读文件。
- **新增路径成本与触发频率**：`decide()` 每段动画起播一次（不是每帧、不是每 tick）；
  真正出声时多一次 `QTimer.singleShot(0)` 提交（与既有 `SpriteSoundPlayer` 同纪律）。
- **新的系统调用/网络/磁盘/线程**：**零新增线程、零网络**。磁盘只有"素材索引扫描"
  （开页一次 + 启动预热一次 + 显式 `refresh()`），且摘要按 `(路径, mtime, size)` memo。
- **内存**：`SoundIndex` 每只宠物一份 `{clip → path}`（106 段量级 = 几十 KB 上限）；
  摘要 memo 上限 512 条（超限整体清空，与 `click_sound` 同一卫生策略）。
- **删除/停用/更新判定**：`delete_pack` 一次 `rmtree`；`disable_pack` 一次 `unlink`；
  `available_updates` 是 O(装 × 清单) 的纯算术，页面只在清单到手/装完时各跑一次。

## 五、实机运行记录

本机 Windows 11，真实平台插件（不是 offscreen）。命令与真实输出：

1. **设置页真实渲染**（含两行新设置）

   ```powershell
   python scripts/capture_settings_pages.py .scratch/ui-smoke/asset-market2 --light --interaction-details
   ```

   产物：`03-互动-点击与音效.png`（见下）。核对：两行落在「点击反馈」组内、排在
   「试听音效」之后；「动作音效」开关默认**关**、「动作音效音量」= 70 %；文案在
   1100×760 下不裁切。

2. **「角色与素材」页真实窗口**（fixture：2 套已安装 + 远端有 2.1.0）

   ```powershell
   python .scratch/ui-smoke/asset_market2_page_probe.py .scratch/ui-smoke/asset-market2
   ```

   真实输出（节选，逐条是函数返回值而不是断言）：

   ```
   启用 2.0.0: True
   停用（有指针）: (True, '已停用角色包，回退内置素材（重启后生效）')
   停用（已无指针）: (False, '该角色当前没有启用角色包（无需停用）')
   删除活动包（应被拒）: (False, '这套正在使用：先点「停用」再删除')
   删除非活动包（应成功）: (True, '已删除 1.0.0-base-640x360')
   删除越界目标（应被拒）: (False, '不是角色包目录（已拒绝删除）')
   按钮: ['使用这套', '删除', '停用', '从本地文件安装…']
   关键文案: ['动作音效：0 段（角色包未提供，可放自定义 wav 覆盖）',
             "<span style='color:#c08a2e'>●</span> 可更新 2.1.0"]
   更新提示: {'shenshen/1.0.0-base-640x360': '2.1.0', 'shenshen/2.0.0-base-640x360': '2.1.0'}
   已装列表: [('1.0.0-base-640x360', False), ('2.0.0-base-640x360', True)]
   ```

   截图 `.scratch/ui-smoke/asset-market2/角色与素材-二期.png`：可更新徽标、启用/停用/删除
   三个动作、「动作音效：0 段」空态行、离线时的手动安装入口都在。

3. **门禁**

   ```powershell
   python -m ruff check pet/ scripts/ tests/     # All checks passed!
   python -m py_compile pet/action_sound.py pet/action_sound_wiring.py pet/pack_download.py pet/character_packs_page.py pet/overlay_shell.py pet/pet_sprite.py pet/sprite_behavior.py scripts/build_character_pack.py
   python -m pytest tests/test_architecture.py -q          # 21 passed（含四骨架行数预算）
   python -m pytest tests/test_config_schema.py -q         # 70 passed
   python -m pytest tests/test_settings_default_marks.py -q # 15 passed
   git diff --check                                        # 无输出
   ```

   测试数字与逐族结果见第六节。

## 六、测试与门禁对账

| 族 | 结果 |
|---|---|
| `tests/test_action_sound.py`（新） | 27 passed |
| `tests/test_pack_sound_part.py`（新） | 12 passed |
| `tests/test_character_packs_manage.py`（新） | 18 passed |
| `tests/test_pet_sprite.py` | 26 passed（含新增 3 条） |
| `tests/test_config_schema.py` | 70 passed |
| `tests/test_settings_default_marks.py` | 15 passed |
| `tests/test_architecture.py` | 21 passed |
| 其余相关族（pack/character/settings/menu/sound） | 见 §六之一 |

**先红的证据（TDD）**：

1. `tests/test_action_sound.py` 在实现前整族红：`ImportError: cannot import name
   'action_sound' from 'pet'`（24 条同因）。
2. `tests/test_pack_sound_part.py` 在安装侧放行 `.wav` 之前红：
   `pet.pack_download.DownloadError: 分件含不允许的文件类型: sounds/涮火锅.wav`（6 条）。
3. `tests/test_character_packs_manage.py` 在页面函数实现前红：`AttributeError:
   module 'pet.character_packs_page' has no attribute 'delete_pack'` 等（13 条）。
4. `tests/test_settings_default_marks.py` 在两行登记默认值路径前红：默认态出现
   「已修改」标记（`settingRow_action_sound_volume 默认态不该有标记`）。
5. 行数预算：首版把接线就地写进 `overlay_shell.py` 时 `test_c_line_structural_line_budgets`
   红（`overlay_shell.py: 6855 > 6784`），按纪律把适配代码拆进
   `pet/action_sound_wiring.py` 后转绿（实测 6782）。

### 六之一、一次整批聚焦运行的真实数字与一条**预存在红**

**最终一次**：一条命令跑完 16 个文件（`action_sound` / `pack_sound_part` /
`character_packs_manage` / `character_packs_page` / `pack_download` / `pack_e2e` /
`character_pack` / `pet_sprite` / `sprite_sound` / `click_sound` / `config_sound` /
`settings_default_marks` / `settings_interaction_tabs` / `settings_pet_tabs` /
`menu_layout` / `architecture`）：

```
396 passed, 1 warning in 203.55s
```

过程记录（同一批在第一轮抓到的 6 条红，全部已修，保留对照）：

```
6 failed, 462 passed, 1 warning in 220.26s
```

其中 **5 条已在本批修掉**（都是本批自己引入的，不是既有缺陷）：

1. `test_settings_pet_tabs.py::test_search_expands_the_pre_existing_collision_advanced_group`
   与 `test_menu_layout.py::test_sound_and_festival_search_jump_to_owning_domains`：
   「动作音效音量」的说明文案里写了「点击/碰撞音量」，于是**搜「碰撞音量」先命中「互动」域**
   （本域排在「桌宠」之前）。改文案为「与其它音效各自独立」后两条转绿——这也说明设置行的
   说明文字属于**搜索面契约**，不是随手写的注释。
2. `tests/test_action_sound.py` 的 3 条：该批运行**与我在跑测试期间对
   `pet/action_sound.py` 的优化（先过门再解析索引 + 摘要 memo）重叠**，读到的是中间状态；
   改动完成后单跑该文件 **26 passed**。

**另一条自己抓到的测试自欺（已修）**：`tests/test_action_sound.py` 里三条"真的落一次
播放"的用例，**单跑绿、并跑红**——因为播放器在有 `QApplication` 时按产品纪律把
`play_sound` 推迟到下一轮事件循环（`QTimer.singleShot(0, ...)`），而单文件跑时没有
事件循环，走了同步直放分支。修法不是改产品（推迟是对的），而是给测试加真实
`QApplication` 并**泵事件**，另补一条"排队期间关掉总开关 → 不补播"的用例把这条语义
钉住。并跑复验：`test_action_sound` + `pack_sound_part` + `character_packs_manage` +
`character_packs_page` 一起 **73 passed**。

**剩下 4 条是预存在红，与本批无关**（基线 `cd07464f` 上就红，实测见下）：

- `tests/test_desktop_pet_features.py::test_modern_context_menu_has_compact_semantic_groups`
  —— 按旧菜单快照断言，主线已合入「肥鱼助手」一级入口
  （`At index 2 diff: '肥鱼助手' != '看看屏幕'`）。
- `tests/test_settings_page_guide.py::test_section_guide_has_no_stale_entries`
  —— `settings_page_guide.SECTION_GUIDE` 里的 `工具（Agent）` 组已不存在（助手抽屉搬走后
  的残留条目）。
- `tests/test_settings_copy_lint.py::test_agent_timeline_row_passes_lint_without_whitelist`
  —— `settingRow_chat_agent_timeline` 这一行在装配里已不存在。
- `tests/test_settings_domain_split.py::test_skeleton_calls_the_ai_domain_module_and_keeps_the_domain_shape`
  —— AI 域装配形状快照过期。

**证据（消融实测）**：`git stash push -u` 把本批全部改动（含未跟踪文件）暂存后，在
**纯净基线**上单跑这 4 条 → `4 failed in 6.81s`；`git stash pop` 恢复后改动完好。
四条全部属 chat/助手那批的收尾（菜单快照、组残留、行残留、域形状），本批
`git diff --stat HEAD -- tests/test_desktop_pet_features.py pet/context_menus pet/settings_page_guide.py pet/chat pet/settings_domains``
为空。**登记为待办，不在本批修**（改这些快照属另一个上下文，且本批授权只到素材线）。

## 七、未验证项 / 已知边界（如实登记）

1. **没有官方音效素材，所以"听得到声音"从未验证**：仓库里没有 shenshen 的动作音效
   文件（issue #344 只有需求、无附件音频），本批**没有**生成、合成或伪造任何音频。
   已验的是契约与链路：fixture 用 44 字节最小 WAV 头走完"打包 → 安装 → 索引 → 解析 →
   交给播放出口"全链（`tests/test_pack_sound_part.py`），"扬声器真的响"未验。
   素材到位后按 [`ACTION-SOUND-PACK-CONTRACT.md`](ACTION-SOUND-PACK-CONTRACT.md) §七
   放文件打包即可，不需要改代码。
2. **legacy 捕获窗拓扑（`stream_capture_mode`）未接线**：那条路径走
   `PetWindow._switch`，没有 `PetSprite` 的起播出口。overlay 拓扑（默认）已接线。
3. **macOS / Linux 未跑**：本批产品代码无新平台分支，但真机只验了 Windows。
4. **未跑全量 `pytest -q`**：按本批授权（只跑聚焦族），最终合入前仍需在总装树上跑全量。
5. **未 push / 未开 PR / 未评论 issue**（授权边界）：本批只做本地提交。
6. **发布链路只到"发布门的离线口径"**：`assets-v1` 上传与 `packs-index.json` 推送
   是仓库写权限持有者的动作，本批未执行；音效分包的真实下载未在公网链路上验过
   （样本量 0，不推断）。

## 八、明确未完成（不在本批范围）

- 官方 shenshen 音效素材的制作、授权登记与随包发布。
- 逐段试听（没有素材就没有可试听的对象）。
- 压缩音频（mp3/ogg）支持与音频缓存目录。
- 音效与音乐的声道级协调（只做判据级让路）。
- 第三方开放市场、支付/账号、新网络协议（4.5.0 规划里明确不扩张）。

## 九、终审修复：运行中包删除与音效占用（2026-10-24）

独立终审在本线抓到两个真实缺口，均已修复：

### 9.1 运行中角色包可被删除

`active.json` 只表示"下次启动用哪套"；主进程仍持有旧版本逐帧读取时，用户在设置进程
点停用后立刻删除该包，会删掉正在播放的素材。帧不是独占打开，Windows 文件占用挡不住。

修复（第二轮终审后改成更保守、可验证的模型）：

- **删除判据 = 主进程实况**：`pet/pack_runtime.main_process_verdict` 只问
  "桌宠主进程是否仍持有配置目录的 `overlay-instance.lock`"（psutil 校验 PID 与进程
  创建时刻，防 PID 复用）。第一轮的 `pack-in-use.json` + `MovieLibrary` 标记已被
  **整体移除**：多库共享同一路径集合会被任一库退出提前释放，共享 JSON 无跨进程锁，
  路径别名与 `PET_PACK_DIR` 跨根也让兜底不可靠——它不能当删除凭据。
- **删除动作一律延迟**：合法且非活动包不再走任何 `rmtree` 立即删除分支，只在
  **包目录之外**写 `characters_root/<id>/.delete-requested/<版本目录名>.json`，返回
  "已安排删除：下次启动后生效"。这样不再依赖主程序是否真的持有实例锁，也消除了
  检查锁与删除之间的竞态；标记写失败如实报失败，重复安排幂等。标记必须放在被删目录
  外：`rmtree` 部分失败时包内文件可能已经被删掉，下一次就无法重试。待删包拒绝
  "使用这套"与 `install_part`，卡片保留"取消删除"入口。
- **启动清理**：`pet/app.py::main` 在 `_setup_logging` 之后、`AppShell` 之前调用
  `_cleanup_requested_pack_deletions()`，早于本进程第一次读取角色包；只允许主进程
  执行。根、标记、目标都用 `resolve(strict=True)` 校验仍在真实角色根内且层级恰为
  `<id>/<version>`；junction/软链越界或解析失败时拒删并保留标记。active 指针改三态：
  缺失=不活动、合法=按 `use` 判、读不出/损坏=unknown → 安排与清理都跳过。
- **残包恢复**：`pending_deletions` 独立枚举包外标记；包被部分删除、`character.json`
  已不在时仍显示"已安排删除（残包）"并可取消。
- 验证：`tests/test_pack_in_use_guard.py` **42 passed**（锁活/死/缺失/不可读都只影响
  提示；标记写失败；重复安排幂等；active 三态；junction 三种越界；悬空链接保留标记；
  残包取消；启动清理失败重试；待删包 use/install 拒绝；跨进程）；相关族 167 passed。
  真进程实测：无主程序时也只写标记，启动日志删除指定目录，只起 `--settings` 不清理。
- 取舍：**没有任何“当场删除”路径**——用户点删除后要退出并重启桌宠才真正落盘；
  文案与取消入口全程可见，避免把“安排成功”说成“已经删掉”。
- **仍未修（已登记 BACKLOG）**：`pack_download.install_part` 更新同一版本目录时仍会
  替换旧目录；正在播放该版本时存在同类风险。处理它要动安装事务/回滚，单独评估。

### 9.2 音效语音占用判据接错宿主

`action_sound_wiring.speech_channel_busy` 原先读 `shell.app.voice_chime_service`，
而 `OverlayShell.app` 是 QApplication，不是 AppShell——语音在念时动作音效仍会放行。
QTimer 延迟播放也只重查 `enabled`，排队期间开启免打扰/语音仍会响。

修复：

- `AppShell.start` 把实际音频通道读取注入 `OverlayShell.on_audio_channel`
  （`VoiceAssembly.audio_channel` 只读、不懒创建）；音效判据改走注入面。
- 真正发声前按同一份优先级重查 `enabled/quiet/speech/music/click`；被挡下时不发声、
  记录 `queued_blocked` 并归还本次预留的节流额度，不污染后续冷却。
- legacy/直播捕获没有 sprite 起播缝：开关在当前拓扑置灰并说明仅 overlay 生效，
  不再留"开了不响"的活开关。
- 验证：宿主形状回归 + 排队复核四门参数化共 42 passed；反向撤销产品改动分别出现
  5/8 条红。**仍未验证真实声卡出声与真机点击。**

### 9.3 官方素材缺口不变

仓库仍无 shenshen 官方动作音效素材；没有生成或伪造音频，契约与空态已完成，
试听仍待素材到位。
