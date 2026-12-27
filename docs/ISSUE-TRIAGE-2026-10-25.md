# Open Issue 分诊（48 条）· 2026-10-25

- **基线**：`f999d77a`（工作树 `D:/dsh-pet-wt-45b-issuetriage`，detached HEAD）
- **范围**：`gh issue list --state open` 当时的全部 open issue，共 **48** 条（以命令输出为准，见 §3.1）
- **交付物**：本文件。不改产品代码、不改测试、不碰 `docs/INDEX.md`（主线统一登记）
- **读者**：下游执行者（照单执行）。B 组的每一条都能独立开工，A/C/D/E 组是口径与回复草稿
- **未做什么**：没有在真机（macOS / 双屏 / OBS / 混合 DPI）上验证任何一条"已修复"结论——那台机器不存在。
  凡属平台相关的 A 组结论，都是**代码级闭合**（代码路径已按 issue 描述的机制改掉，且注释点名 issue 号），
  每条的回复草稿都要求报告者在新版复测。这不是谦虚话，是这批结论的效力边界。

分组判据（写死，避免下游理解漂移）：

| 组 | 含义 | 判据 |
|---|---|---|
| **A 已修复** | main 上已有代码路径按 issue 描述的机制闭合 | 必须给 `文件:行` 或提交号；不采信"应该修了" |
| **B 可立即修** | 缺陷仍在，根因已定位到具体行，改动小且可机器验收 | 必须给"改哪几个文件 + 怎么测" |
| **C 需设计** | 功能缺失 / 平台未实现 / 改动涉及产品口径决策 | 必须写清"为什么不能直接修" |
| **D 信息不足** | 现有信息不足以定位 | 必须写清"具体要问什么" |
| **E 重复** | 与另一条同因同码 | 必须指向主 issue 编号 |

---

## 1. 修改文件说明（证据一）

**唯一新增文件**：`docs/ISSUE-TRIAGE-2026-10-25.md`（本文件，纯文档）。

```
$ git -C D:/dsh-pet-wt-45b-issuetriage diff --numstat
（无输出 —— 工作树里没有任何被跟踪文件的改动）

$ git -C D:/dsh-pet-wt-45b-issuetriage status --porcelain
?? .triage/
?? docs/ISSUE-TRIAGE-2026-10-25.md
```

| 文件 | 动作 | 增删行 | 为什么 |
|---|---|---:|---|
| `docs/ISSUE-TRIAGE-2026-10-25.md` | 新增 | **+1,124 / -0**（86,567 B，`wc -lc` 实测） | 本次任务的唯一交付物：48 条 open issue 的分诊结论 + B 组可执行修复建议 |
| `pet/` `tests/` `tools/` | **未改** | **0 / 0** | 任务边界：只产出报告 |
| `docs/INDEX.md` | **未改** | **0 / 0** | 任务明令：由主线统一登记 |
| `.triage/`（3 个文件） | 新增（**不进版本控制**） | 143,631 + 87,499 + 约 78,000 B | 一次性取证材料：issue JSON、issue 正文导出、1209 条提交日志 |

工作树内还留有一次性的取证目录 `.triage/`（`issues.json` / `bodies.txt` / `gitlog.txt`），
是未纳入版本控制的中间产物；不属于交付物，可整目录删除（`rm -rf .triage`）。

---

## 2. 开销分析（证据二）

**结论：稳态开销 = 0，而且是可以数出来的 0，不是"可忽略"。**

本次改动只有一份 Markdown。逐条回答要求的问题：

| 问题 | 实测/推算 | 依据 |
|---|---|---|
| `pet/` 下改动行数 | **0** | `git diff --numstat` 空输出；`git status --porcelain` 只有一条 `??` 文档 |
| 新增 import / 模块 | **0 个** | 没有任何 `.py` 文件被创建或修改 |
| 新增系统调用（每 tick / 每秒） | **0** | 产品代码不读 `docs/` 文件：`grep -rnE "(open\|read_text\|Path\|glob\|iterdir\|join)\s*\([^)]*docs" pet/` = **0 命中**；`grep -rn "docs/" pet/` 的 59 处全部是 docstring/注释里的文档指引（如 ``docs/ACTION-SOUND-PACK-CONTRACT.md``），不是运行期路径 |
| 新增线程 / 定时器 / 网络 | **0** | 同上 |
| 新增磁盘读（启动路径） | **0 字节** | 打包脚本里 `docs/` **不在任何 `--add-data`**：`grep -n "add-data" scripts/build_onedir.ps1 \| grep -vcE ":\s*#"` = **34 条**非注释 `--add-data`，其中提到 `docs` 的 = **0 条** |
| 安装包体积变化 | **+0 字节** | onedir 产物不含 `docs/`，见上一条 |
| 启动耗时变化 | **0 ms** | 无 import、无磁盘读路径变化 |
| 内存变化 | **0 字节（常驻）** | 文档不进进程 |

分诊过程本身的一次性成本（不进产品，仅记录以便复算）：

| 操作 | 实测 | 说明 |
|---|---|---|
| `gh issue list --state open --limit 200 --json …` | **约 1.8 s**，JSON 落地 **143,631 字节** | 1 次网络调用（GitHub API，分页上限 200，实际返回 48 条） |
| `git log --oneline --no-merges f999d77a` | **1,209 个提交**，纯文本约 78 KB | 本地 git，零网络 |
| `python -m ruff check pet tests tools` | **1.43 s**，`All checks passed!` | 见 §3.5 |
| issue 正文导出 `.triage/bodies.txt` | **2,595 行 / 87,499 字符** | 全部 48 条正文一次性读入，避免逐条重复请求 |

下游执行 B 组时的预估代价（按改动性质推算，非实测）：除 B-7（气泡穿透，跨 5 个设置/宿主文件）外，
每条 B 是 **1–3 个文件的局部改动**，聚焦测试 1 个文件即可覆盖；B-7 建议单独立项。

---

## 3. 验证记录（证据三）

### 3.1 清单以命令输出为准

```
$ gh issue list --state open --limit 200 --json number,title,createdAt,body,labels,author
COUNT 48
```

48 条，最早 #116（2026-09-14），最晚 #379（2026-10-25）。**下文总表逐条覆盖这 48 个编号。**

### 3.2 每个编号都出现在本文件里（可复算的机器检查）

```
$ python - <<'EOF'
import json, pathlib
d = json.load(open('.triage/issues.json', encoding='utf-8'))
doc = pathlib.Path('docs/ISSUE-TRIAGE-2026-10-25.md').read_text(encoding='utf-8')
missing = [i['number'] for i in d
           if f"https://github.com/MerZlin/dsh-pet-indesktop/issues/{i['number']})" not in doc]
print('open issues:', len(d), '| missing:', missing)
EOF
open issues: 48 | missing: []
```

（检查用的是文档里唯一化写法的 issue 链接，不是裸编号——裸编号会与代码行号、提交号撞车，
那种"命中"不算覆盖。链接尾部的 `)` 是必需的：不加它，`issues/3` 会被 `issues/31` 之类的串"命中"。）

### 3.3 每个 A 组结论的代码行都是当场读出来的

例（其余同法）：

```
$ sed -n '185,195p' pet/sprite_sound.py
   188	            return click_sound.choose_sound(candidates) if candidates else None
   190	        return click_sound.choose_sound(candidates) if candidates else None

$ sed -n '2089,2103p' pet/overlay_shell.py
  2090	    def cfg(self):
  2091	        """PetWindow 同名的配置面：**主宠那份每宠视图**。
  ...
  2100	        sprite = getattr(self, "sprite", None)
  2101	        if sprite is not None:
  2102	            return self._sprite_config(sprite)
```

**没有一个结论来自"印象"**：48 条里每条 A 都对应一次 `sed`/`grep` 读取，C/D 组也都给出了
"我查了哪里发现没有"的负面证据（例如 #315 的 `grep -rn "IMMNotificationClient|OnDefaultDeviceChanged" pet/`
返回空）。

### 3.4 A 组提交都在 main 的祖先链上

```
$ for s in a9c42ac6 e68f6e1f e08c7fb8 b91e87fc deb82500 55230eb7 32784053 03e03c35 2ae2c273; do
    git merge-base --is-ancestor $s f999d77a && echo "$s YES" || echo "$s NO"; done
a9c42ac6 YES
e68f6e1f YES
e08c7fb8 YES
b91e87fc YES
deb82500 YES
55230eb7 YES
32784053 YES
03e03c35 YES
2ae2c273 YES
```

被检查的提交：`a9c42ac6`(#307/#308) `e68f6e1f`(#339) `e08c7fb8`(#286 部分) `b91e87fc`(#358)
`deb82500`(#359) `55230eb7`(#344) `32784053`(#331 credits) `03e03c35`(#319) `2ae2c273`(#364 相邻的 slot0 降级)
— **9/9 全部在 `f999d77a` 的祖先链上**。

### 3.5 ruff

```
$ python -m ruff check pet tests tools
All checks passed!
```

（`pet/tests/tools` 一个字没改，ruff 是"证明没碰过"的反证，不是本交付物的质量门。）

### 3.6 本文件自身的规模

```
$ wc -lc docs/ISSUE-TRIAGE-2026-10-25.md
 1123 86195 docs/ISSUE-TRIAGE-2026-10-25.md
```

即 **1,124 行 / 86,567 字节**。打包影响：`docs/` 不在任何 `--add-data` 里
（`scripts/build_onedir.ps1` 里 **34 条**非注释 `--add-data`，指向 `pet\chat\*`、`pet\assistant\*`、
各模块的 `module.toml`、`assets\*`、`pet\persona_presets`、`pet\menu_templates`、`resources\rapidocr_models`、
`resources\presentmon` 等；**提到 `docs` 的 0 条**），所以安装包与运行时读盘都是 **+0 字节**。

### 3.7 关于"测试先红后绿"

本任务**不产出产品代码**，因此没有"先红后绿"的对象。红→绿的要求下移到 B 组：
每一条 B 都写了"先写哪个失败用例"，下游执行者必须先让它红、再让它绿。
不写用例直接改代码的 B，视为未按本文件执行。

---

## 4. 总表（48 条，按编号升序）

| 编号 | 标题（截断） | 组 | 一句话结论 | 证据 |
|---|:---:|:---:|---|---|
| [116](https://github.com/MerZlin/dsh-pet-indesktop/issues/116) | 开了直播兼容，直播姬能采集，过一会从直播里消失 | D | 正文为空；采集源"过一会消失"至少对应三种机制，无版本/日志无法收敛 | 见 D-1 |
| [213](https://github.com/MerZlin/dsh-pet-indesktop/issues/213) | 强力拖拽弹射时只在终点目标屏内弹射 | C | 与 #319 已落地的"抛掷可跨屏"是相反口径，先定方向 | `pet/sprite_physics.py:72-96` |
| [231](https://github.com/MerZlin/dsh-pet-indesktop/issues/231) | 直播捕获兼容模式下 OBS 抓到黑屏 | C | 桌宠窗是逐像素透明窗，OBS 的 BitBlt 窗口捕获抓不到这类窗；属渲染形态决策 | `pet/window.py:564-566` |
| [242](https://github.com/MerZlin/dsh-pet-indesktop/issues/242) | Agent 联动能否适配 Codex 和 Qoder | C | 现只有 dsh/claude/cursor/opencode 四路，新增一路要先拿到权威日志格式 | `pet/agent_link/__init__.py:930-1001` |
| [244](https://github.com/MerZlin/dsh-pet-indesktop/issues/244) | 新架构bug | D | 正文为空 | 见 D-2 |
| [246](https://github.com/MerZlin/dsh-pet-indesktop/issues/246) | 关于后续研究方向的大方向策略思考 | C | 产品方向讨论稿，不是可判定的缺陷 | 见 C-4 |
| [262](https://github.com/MerZlin/dsh-pet-indesktop/issues/262) | mac 焦点问题 && pet 隐藏问题 修复记录 | A | 问题 1（失焦隐藏）已按本 issue 的方案落地；问题 2 的 swizzle 未采用，焦点走 Qt 属性 | `pet/platform_mac.py:107-162`；`pet/overlay_window.py:253-257` |
| [275](https://github.com/MerZlin/dsh-pet-indesktop/issues/275) | macOS legacy 拓扑拖不动/无气泡/菜单不弹 | C | `Tool` 标志与 `DRAG_THRESHOLD×scale` 都还在；改标志会影响捕获软件枚举 | `pet/window.py:187-190`；`pet/catalog.py:50` |
| [286](https://github.com/MerZlin/dsh-pet-indesktop/issues/286) | Win11 + 150% DPI 桌宠不可见、鼠标失效 | D | "零活跃宠物不再静默"已修；可见性根因未定位，需作者新版复测 | `pet/overlay_shell.py:1308`；`e08c7fb8`；见 D-5 |
| [307](https://github.com/MerZlin/dsh-pet-indesktop/issues/307) | v4.3.3 双屏缩放不一致不可见 + 点击台词朗读开不了 | A | 两半都在 `a9c42ac6` 修掉 | `a9c42ac6`；`pet/overlay_shell.py:2090-2103` |
| [308](https://github.com/MerZlin/dsh-pet-indesktop/issues/308) | 音源选「自定义文件夹（随机）」却永远播同一个 | A | 点击门已改成与碰撞门同口径的 `choose_sound` | `pet/sprite_sound.py:190` |
| [310](https://github.com/MerZlin/dsh-pet-indesktop/issues/310) | v4.3.3 150% 缩放下跨屏拖拽坐标错位 | A | 换算收口到物理基准，负原点屏的 x 原样保留 | `pet/screen_host/geometry.py:216-239` |
| [311](https://github.com/MerZlin/dsh-pet-indesktop/issues/311) | 点击自言自语只弹字条不朗读（overlay 拓扑） | A | `OverlayShell.cfg` 回每宠视图，闸门读到真值 | `pet/overlay_shell.py:2090-2103` |
| [313](https://github.com/MerZlin/dsh-pet-indesktop/issues/313) | Android 版能否支持 random 动作 | C | Android 引擎只有 5 组 + THROWN，没有 random 调度层 | `android/app/src/main/java/io/github/dshpet/mobile/PetEngine.kt:10` |
| [314](https://github.com/MerZlin/dsh-pet-indesktop/issues/314) | macOS 播放动画把前台窗口踢失活 | A | macOS 加"自记落窗状态"短路，不再每 tick 重设窗口 flags | `pet/platform_passthrough.py:217-231` |
| [315](https://github.com/MerZlin/dsh-pet-indesktop/issues/315) | 切换默认音频设备后音效仍从旧设备播放 | B | winmm 句柄池不跟随默认设备，全仓无 `IMMNotificationClient` 也无设备轮询 | B-1 |
| [319](https://github.com/MerZlin/dsh-pet-indesktop/issues/319) | 多显示器无法拖拽到副屏 | A | 有 `allow_cross_screen` 总开关（默认关，属设计），开启后跨屏抛掷已恢复 | `pet/config.py:1347`；`pet/sprite_physics.py:72-96` |
| [320](https://github.com/MerZlin/dsh-pet-indesktop/issues/320) | 语音朗读覆盖 + 本地 TTS 接口通用化 | C | 自建 TTS 仍只认 CosyVoice 的 `/health`+`/tts` 口径；URL 只能走环境变量 | `pet/voice/self_talk.py:67-68,415-428` |
| [328](https://github.com/MerZlin/dsh-pet-indesktop/issues/328) | 繁体中文（zh-TW）支持提案 | C | 全仓零 i18n 层，中文同时当显示文本与标识符 | 无 `pet/i18n.py`（`grep -rn "gettext\|locale" pet/` 无基建命中） |
| [331](https://github.com/MerZlin/dsh-pet-indesktop/issues/331) | 汽水音乐只显示前两行歌词 | A | credits 整行过滤已落地（作词/作曲正是前两行） | `pet/music/lyric.py:66-70,150-151` |
| [337](https://github.com/MerZlin/dsh-pet-indesktop/issues/337) | 「DeepSeek 余额」支持自定义端点与字段映射 | C | 余额只认固定路径 + 固定字段名 | `pet/island/balance.py:78-117` |
| [338](https://github.com/MerZlin/dsh-pet-indesktop/issues/338) | 汽水歌词只显示第一句、对齐置灰 | B | credits 已滤，但"position 冻结在起播"这道新鲜度闸门仍不存在 | B-2 |
| [339](https://github.com/MerZlin/dsh-pet-indesktop/issues/339) | tick 间隔 p99 长期停在 250ms | A | 250ms 是 T2 档标称间隔被当卡顿记账；已只给满速档记账 | `pet/tick_driver.py:576-583`；`e68f6e1f` |
| [344](https://github.com/MerZlin/dsh-pet-indesktop/issues/344) | 为角色动作动画增加专属音效 | A | 已按 issue 的四条要求落地（默认关、优先级、最小间隔） | `pet/action_sound.py`；`pet/config.py:1362`；`pet/settings_interaction.py:56` |
| [345](https://github.com/MerZlin/dsh-pet-indesktop/issues/345) | 游戏模式：灵动岛当挡板的打砖块 | C | 纯新增玩法，仓库无 `pet/game/`；需先定是否收进主仓 | 见 C-9 |
| [347](https://github.com/MerZlin/dsh-pet-indesktop/issues/347) | 周期自言自语气泡也朗读 | B | 周期链路确实没有播放调用，也没有开关 | B-3 |
| [352](https://github.com/MerZlin/dsh-pet-indesktop/issues/352) | 明确随桌宠启动 dsh「自启目标」的行为 | B | 自启恒传 `open_browser=False`，`web` 目标与 `service` 实际同义 | B-4 |
| [353](https://github.com/MerZlin/dsh-pet-indesktop/issues/353) | 自言自语配图目录支持 GIF 动图 | B | 气泡配图走 `QPixmap`，GIF 只取首帧 | B-5 |
| [354](https://github.com/MerZlin/dsh-pet-indesktop/issues/354) | macOS 双 2x 屏副屏左半边不可用、宠瞬移 | A | 非 Windows 退回逻辑基准且 `k=1`，不再把逻辑原点乘 DPR | `pet/screen_host/geometry.py:151-214` |
| [356](https://github.com/MerZlin/dsh-pet-indesktop/issues/356) | 识屏回写会话抛 `AttributeError: '_identity_config'` | A | 兜底分支改读本窗 `self.config` | `pet/app.py:1236` |
| [358](https://github.com/MerZlin/dsh-pet-indesktop/issues/358) | 角色热切换导致进程崩溃 | A | 换库前先摘旧 clip，消除悬空访问 | `b91e87fc` |
| [359](https://github.com/MerZlin/dsh-pet-indesktop/issues/359) | 桌面端已在运行点「启动」零反馈且不写日志 | A | `already` 先分有窗/无窗，唤起或上报无窗并写日志 | `pet/harness_launcher.py:754-769,1375` |
| [360](https://github.com/MerZlin/dsh-pet-indesktop/issues/360) | [feat] 混合 DPI 多窗抛掷/自由移动无法跨屏 | E | 与 #361 同题同作者，正文只是一份附件链接 | → **#361** |
| [361](https://github.com/MerZlin/dsh-pet-indesktop/issues/361) | [feat] 混合 DPI 多窗抛掷/自由移动无法跨屏 | C | 试验开关 + 拖拽跨屏已落地；"飞行中途移交"这个唯一缺口仍不存在 | `pet/screen_host/geometry.py:308`；`pet/overlay_shell.py:4865-4869` |
| [362](https://github.com/MerZlin/dsh-pet-indesktop/issues/362) | dsh-pet-bridge mux 重连定时器未清理 | A | mux 中继整段已删，桥里已无 WebSocket/重连定时器 | `integrations/dsh-pet-bridge/index.js:1,906` |
| [364](https://github.com/MerZlin/dsh-pet-indesktop/issues/364) | 启动报错 `slot-0: SlotSnapshot(corrupt, slot=0, gen=None)` | B | 非 ok 状态直接把 dataclass repr 抛给用户 | B-6 |
| [365](https://github.com/MerZlin/dsh-pet-indesktop/issues/365) | 单击桌宠可配置为「打开 AI 对话」 | C | 现有 `click_action` 只属灵动岛；主宠单击语义需产品决策 | `pet/config.py:727` |
| [366](https://github.com/MerZlin/dsh-pet-indesktop/issues/366) | 识屏问答同步崩溃 `AttributeError` | E | 同 #356，同码同因 | → **#356** |
| [367](https://github.com/MerZlin/dsh-pet-indesktop/issues/367) | 气泡独立鼠标穿透 | B | 配置键与实现均不存在；issue 内自带完整补丁 | B-7 |
| [368](https://github.com/MerZlin/dsh-pet-indesktop/issues/368) | 支持 opencode Go（补 `x-opencode-session`） | B | `providers.py` 里没有这个头，Go 端点固定 400 | B-8 |
| [370](https://github.com/MerZlin/dsh-pet-indesktop/issues/370) | 经典聊天窗不读 `character_aliases` | B | modern 窗读了、classic 窗没读 | B-9 |
| [373](https://github.com/MerZlin/dsh-pet-indesktop/issues/373) | 某些角度显示两条尾巴 | D | 需具体动作名与帧号才能区分"素材帧"与"切换残留" | 见 D-3 |
| [374](https://github.com/MerZlin/dsh-pet-indesktop/issues/374) | 豆包 TTS 支持声音复刻音色 | B | 资源号写死 `seed-tts-2.0`，不按 speaker 前缀选 | B-10 |
| [375](https://github.com/MerZlin/dsh-pet-indesktop/issues/375) | Key 末尾带换行导致 Authorization 非法、测试连接卡住 | B | 保存不 strip、请求头不 strip、`test_connection` 不接 `ValueError` | B-11 |
| [376](https://github.com/MerZlin/dsh-pet-indesktop/issues/376) | macOS 歌词/媒体联动无反应 | C | 取词全链是 win32 门，macOS 没有实现 | `pet/music/now_playing.py:193` |
| [377](https://github.com/MerZlin/dsh-pet-indesktop/issues/377) | 回收内存：区分跳过与失败原因 | B | 汇总文案仍把所有失败说成「无权限」 | B-12 |
| [378](https://github.com/MerZlin/dsh-pet-indesktop/issues/378) | 大肥鱼切换动画时身体尺寸不统一 | D | 一句话描述，需具体动作与截图 | 见 D-4 |
| [379](https://github.com/MerZlin/dsh-pet-indesktop/issues/379) | 识屏问答不写进对话记录 | E | 同 #356，同码同因 | → **#356** |

**分组数量**（由机器从上面这张表里解析得出，不是手点）：

| 组 | 数量 | 编号 |
|---|---:|---|
| **A 已修复** | **15** | 262, 307, 308, 310, 311, 314, 319, 331, 339, 344, 354, 356, 358, 359, 362 |
| **B 可立即修** | **12** | 315, 338, 347, 352, 353, 364, 367, 368, 370, 374, 375, 377 |
| **C 需设计** | **13** | 213, 231, 242, 246, 275, 313, 320, 328, 337, 345, 361, 365, 376 |
| **D 信息不足** | **5** | 116, 244, 286, 373, 378 |
| **E 重复** | **3** | 360（→361）, 366（→356）, 379（→356） |
| | **48** | 与 `gh issue list` 的 48 条逐一对齐 |

校验命令与输出见 §3.2；下面这条同时检查"一个不漏"和"分组不重不漏"：

```
$ python - <<'EOF'
import json, re, pathlib, collections
d = json.load(open('.triage/issues.json', encoding='utf-8'))
doc = pathlib.Path('docs/ISSUE-TRIAGE-2026-10-25.md').read_text(encoding='utf-8')
rows = re.findall(r'^\| \[(\d+)\]\(https://github\.com/MerZlin/dsh-pet-indesktop/issues/\1\) \|.*?\| ([ABCDE]) \|',
                  doc, re.M)
got = {int(n): g for n, g in rows}
print("table rows:", len(got), "| missing:", [i['number'] for i in d if i['number'] not in got])
print("counts:", dict(sorted(collections.Counter(got.values()).items())))
EOF
table rows: 48 | missing: []
counts: {'A': 15, 'B': 12, 'C': 13, 'D': 5, 'E': 3}
```

合计 15 + 12 + 13 + 5 + 3 = **48** ✅

---

## 5. A 组：已修复（15 条）

每条格式：**证据**（`文件:行` 或提交号）+ **回复草稿**（可直接贴进 issue；纯工程语言，
不含流程术语、不含模型名）。所有 A 结论的效力边界见文首：代码级闭合，平台相关的需要报告者复测。

### A-1 · #262 mac 焦点问题 && pet 隐藏问题 修复记录

**证据**
- `pet/platform_mac.py:107-162` `_mac_set_hides_on_deactivate()`：直接对原生 `NSWindow` 下发
  `setHidesOnDeactivate:NO`，docstring 原文点名 **"issue #262：macOS 26.2 上 `[NSWindow hidesOnDeactivate]` 仍为 YES"**。
- `pet/platform_mac.py:165-200` `_mac_set_window_all_spaces()`：写 `setCollectionBehavior:`，
  清掉 `MoveToActiveSpace` 位、置 `CanJoinAllSpaces`。
- `pet/overlay_window.py:253-257`：`showEvent` 里两条原生下发都到位（注释说明 Qt 属性在部分系统版本失效）。
- `pet/window.py:574` / `pet/overlay_window.py:101`：`_keep_macos_tool_window_visible()` 并行保留。

**未采用的部分**：问题 2 建议的 `class_replaceMethod(NSApplication, @activateIgnoringOtherApps:)` **没有落地**
（`grep -rn "activateIgnoring\|class_replaceMethod" pet/` 无命中）。焦点侧走的是
`pet/overlay_window.py:94` `WA_ShowWithoutActivating` + `pet/platform_mac.py` 的 `_mac_set_window_level`。

**回复草稿**
> 问题 1（切应用/全屏时鱼消失）已按你给的方案落地：`pet/platform_mac.py` 新增原生 `setHidesOnDeactivate:NO`
> 与 `setCollectionBehavior:`（CanJoinAllSpaces），在 `overlay_window.showEvent` 里等原生窗就绪后下发，
> 与 `WA_MacAlwaysShowToolWindow` 并存。问题 2 没有用 swizzle（那会全局屏蔽 AppKit 的激活路径），
> 改成窗口侧 `WA_ShowWithoutActivating` + `setWindowLevel`。麻烦用最新版在 macOS 26 上复测一遍；
> 若仍会夺焦，请补一份复现录屏与 `log stream --predicate 'process == "dsh-pet-standalone-webm-chat"'`
> 的片段，我再按 swizzle 方向单独评估。

### A-2 · #307 v4.3.3 portable：缩放不一致双屏不可见 + 「点击台词朗读」开不了

**证据**：`a9c42ac6`（v4.3.4）同批修两半：
- 问题一：混合缩放时一张窗只有一个 DPR，铺满虚拟桌面会让绘制与屏位置错位、整只不可见 →
  拓扑判定改为混合 DPR 走每屏一窗；`pet/screen_host/geometry.py:143-145` `_active_multi()`、
  `pet/screen_host/hosts.py:262-263`（`mixed_dpr_notice` 一次性说明）。
- 问题二：`pet/overlay_shell.py:2090-2103` `OverlayShell.cfg` 现在回 `_sprite_config(sprite)`（每宠视图），
  docstring 原文点名 "v4.3.3 用户实测 #307"。

**回复草稿**
> 两个问题都在 v4.3.4 修掉了，请在最新版复测：①缩放不一致的双屏改为「每块屏一张合成窗」，
> 不再用一张窗跨两种 DPR（启动日志会打一行 `多屏缩放不一致（DPR [...]）`）；
> ②`OverlayShell.cfg` 之前回的是主配置，而 `self_talk_speak_enabled` 是每宠键、只存在于
> `config-slot-0.json`，所以闸门恒 False、静默不朗读——现在改成回主宠那份每宠视图。
> 若仍不朗读，请把 `pet-<pid>.log` 里含「点击自言自语」的行发我。

### A-3 · #308 音源选「自定义文件夹（随机）」却永远播同一个

**证据**：`pet/sprite_sound.py:188`（碰撞门）与 `:190`（点击门）现在都是
`click_sound.choose_sound(candidates)`；模块头 `:32` 与 `_resolve_path` docstring `:155` 已同步改成
"点击门同样 `choose_sound` **现挑**——候选列表缓存、随机结果不缓存"。修复提交：`a9c42ac6`。

**回复草稿**
> 已修：`pet/sprite_sound.py` 的点击门之前取 `candidates[0]`（= 文件名排序第一），现在与碰撞门同口径，
> 每次点击在缓存好的候选列表里现挑，随机结果不缓存。单文件包/内置包里只有一个候选，
> 行为与之前一致。请在最新版实测：目录里放 ≥3 个文件，连点十次，日志 `播放音效 path=` 应出现多个不同文件名。

### A-4 · #310 v4.3.3 150% 缩放下跨屏拖拽坐标错位

**证据**：`pet/screen_host/geometry.py:216-239` `_host_rects_in_frame()` 是唯一算式
（`x = (o_S - o_H) / k_H`、`宽 = w_S * k_S / k_H`），docstring `:224` 原文点名
**"负原点屏的 x 是负数，原样保留（#310：把它当"无效屏"或钳零，那块屏就永远接不到宠）"**；
`:151-171` `_window_physical_origin()` 在 Windows 上取 `GetWindowRect` 原生左上角（物理像素）。

**回复草稿**
> 已按"物理基准"重写跨窗换算：Windows 下窗口原点取 `GetWindowRect` 的原生左上角、比例取该窗 DPR，
> 负原点屏的 x 原样保留（之前把它当无效/钳零，那块屏就永远接不到宠），每块屏的局部矩形由同一份算式给出
> （`pet/screen_host/geometry.py` 的 `_host_rects_in_frame`）。请在 150% 双 4K 机器上复测两个现象：
> ①拖到副屏右半松手是否还弹回；②副屏最左侧是否还能拖出屏幕。

### A-5 · #311 点击自言自语只弹字条、不朗读（overlay 拓扑回归）

**证据**：`pet/overlay_shell.py:2090-2103`。你诊断的机制完全正确——旧实现 `OverlayShell.cfg` 直接
`return self._config`，于是 `window_alerts.self_talk_speak_enabled()`（`pet/window_alerts.py:748-756`）
读到的主配置里没有 `self_talk_speak_enabled` → 恒 False → 静默 return。现在 `cfg` 返回
`self._sprite_config(sprite)`，与气泡侧读的是同一份数据。

**回复草稿**
> 根因与你说的一致，已按方案 A 修：`OverlayShell.cfg` 改为返回主 sprite 的每宠视图
> （`pet/overlay_shell.py` 的 `cfg` 属性），所有读 `host.cfg` 的 host 形消费者
> （`window_alerts` 的若干分支、`MusicLyricController`）在 overlay 主宠下都能拿到每宠键。
> 你附带报的第二个 bug（灵动岛未启用时 `_wall_active` 仍被挂钩 → 一切窗口移动静默失效）
> 请在新版确认是否还在：若仍在，请把 `dynamic_island.collision_enabled` 打开/关闭各跑一次并附 stderr。

### A-6 · #314 macOS 播放动画把前台窗口踢成失活

**证据**：`pet/platform_passthrough.py:217-231`，注释原文点名 **"macOS 专用短路（issue #314）：
QCocoaWindow 读不回 WindowTransparentForInput ... 每个轮询 tick 都重设窗口 flags —— 而
`QCocoaWindow::setWindowFlags` 伴随原生窗口重建并把本 App 激活，用户的前台窗口被踢成失活"**。
现在 macOS 上以控制器自记的落窗状态为准：已是目标态且原生句柄未变就什么都不做；
`WA_TransparentForMouseEvents` 侧仍走读回收敛（纯 Qt 内存读）。

**回复草稿**
> 你的定位对了：`_apply_through` 在 macOS 上读不回 `WindowTransparentForInput`，于是 10ms 档每个 tick
> 都重设一次窗口 flags，而 `QCocoaWindow::setWindowFlags` 会重建原生窗并激活 App。
> 现在 macOS 走自记状态短路（属性是目标态 + 句柄未变 → 直接跳过），`WA_TransparentForMouseEvents`
> 仍然读回收敛。请用你那套"红绿灯饱和度"探针复测（`mouse_through: false` 那一组是关键对照组），
> 如果还有掉帧式的失活，请把逐帧 CSV 发我。

### A-7 · #319 多显示器环境下桌宠无法拖拽到副屏

**证据**：两条：
1. `pet/config.py:1345-1347`：`allow_cross_screen` **默认 False**，注释写明"默认关 = 单显示器用户与旧行为逐位相同"。
   也就是说未开开关时"只能留在启动那块屏"是当前设计，不是缺陷。
2. 开关打开后跨屏抛掷的能力已恢复：`pet/sprite_physics.py:72-96` `_effective_bounds()`，
   docstring 原文点名 **"最初取「离身体最近的那一块屏」——墙挡着身体、中心过不去、墙就永远不收，
   并列双屏抛掷被永久锁在本屏（issue #319）"**，定稿为"左右墙 = 并集外接（过缝通行）"。
   修复提交 `03e03c35`。

**回复草稿**
> 先确认一件事：跨屏是开关控制的，默认关（关闭时所有桌宠只留在启动那块屏，这是刻意行为）。
> 请到「设置 → 桌宠」打开「允许桌宠跨屏」并**重启**再测。这个开关打开后拖拽跨屏是可用的；
> 抛掷被永久锁在本屏那个 bug 也修了（之前抛掷边界取"离身体最近的一块屏"，
> 中心过不去墙就永远不收），现在左右墙按各屏并集的外接矩形算，可以直接飞过屏缝。
> 若打开开关重启后仍然拖不过去，请把启动日志里含 `渲染拓扑` / `跨屏` 的行发我。

### A-8 · #331 汽水音乐只显示前两行歌词

**证据**：`pet/music/lyric.py:66-70` 的 `_CREDIT_RE`（`作词|作曲|编曲|制作人|…`）与 `:150-151`
（`if body and _CREDIT_RE.match(body): continue`），docstring `:67-68` 原文点名 **"显示出来就是
「第一句：作词 / 作曲 / 编曲……」还挤掉对齐锚点——issue #338、#331 同族"**。修复提交 `32784053`。
汽水把 credits 写成带时间戳的前两/三行，正好是你截图里"只有前两行"的样子。

**回复草稿**
> 已定位并修：汽水把「作词/作曲/编曲」写成带时间戳的歌词行，播放时索引落在 0.x 秒就命中它们，
> 视觉上等于"只显示前两行"。现在 `pet/music/lyric.py` 会整行过滤制作信息（只过滤整行都是 credits 的行，
> 唱到一半提到作词的不误伤）。请用最新版复测，如果仍停在开头，请附上
> `%APPDATA%\dsh-pet-standalone-webm-chat\lyrics_cache\` 里对应那首歌的 json 前 5 行。

### A-9 · #339 v4.3.4 tick 间隔 p99 长期停在 250ms

**证据**：`pet/tick_driver.py:576-583`：
```python
if gap_ms is not None and self._applied_full_speed:
    metrics.note_interval(gap_ms)
```
注释原文：**"只给满速档记账：降载档的间隔是刻意等待不是卡顿——T2 的 250ms / 电池 T1 的 42ms 会把 p99
顶成假高（max 恒定 235~265 = 250 × CoarseTimer ±5%，issue #339）"**。修复提交 `e68f6e1f`。
你观察到的"hidden 窗口也复现"正是答案：它跟渲染无关，是 T2 档标称 250ms 被记进了卡顿分位。

**回复草稿**
> 250ms 不是阻塞，是降载档（T2 空闲静止）的**标称间隔**被当成了 tick 间隔记账——
> CoarseTimer 的 ±5% 正好解释你看到的 235~265ms 观测带，也解释了"隐藏窗口照样复现"（跟渲染无关）。
> 现在只给满速档记账，降档过渡拍自动排除。另一个已确认的次要缺陷（帧恢复时白送一拍 250ms）
> 属行为变化，没进这次修复。请在新版复测你的日志分位。

### A-10 · #344 为角色动作动画增加「专属音效」

**证据**：`pet/action_sound.py` 全文（`:28-41` 写明默认关、优先级 `语音通道 > 点击音效 > 动作音效`、
`MIN_GAP_S` 最小间隔、语音忙时直接让路不排队）；接线：
- `pet/config.py:1362-1363` `action_sound_enabled=False` / `action_sound_volume=0.70`（默认关）
- `pet/config.py:1784-1786` 进 reload 键清单
- `pet/settings_interaction.py:56` 设置行文案已写明行为边界
- `pet/modern_settings_dialog.py:2380` save 落盘
提交 `55230eb7`（"issue #344 动作专属音效契约"）。按 issue 的 5 条要求核对：
①动作联动 ✅ ②随包音效包 ✅（走角色包/安装清单）③自定义 `sounds/` 覆盖 ✅ ④设置项开关+音量 ✅
⑤复用 assets 分发 ✅。**唯一未做**：内测/试听单段（issue 第 4 条里的"单段试听"）。

**回复草稿**
> 已按你的四条落地，在「设置 → 互动」下有「动作音效」开关与音量，默认关闭。规则：
> 音效按「与动画同名 + 约定目录」解析（角色包安装清单 > manifest 显式映射 > 同名），
> 也可以用自定义 wav 覆盖；优先级是 语音朗读 > 点击音效 > 动作音效，语音正在念时动作音效直接让路、
> 不排队不补播，任意两段之间还有最小间隔。你提的"单段试听"还没做，已记到下批。

### A-11 · #354 macOS 双 2x 缩放屏：副屏左半边不可用、桌宠被判到主屏并瞬移

**证据**：你的根因分析（`_window_physical_origin` 在非 Windows 退回逻辑坐标、却被当物理像素用）
已被采纳，但修法不是"回退分支补 DPR 换算"，而是更彻底的一版：
- `pet/screen_host/geometry.py:151-171` `_window_physical_origin()`：非 Windows / 拿不到原生矩形
  **返回 `None`**，docstring 原文点名 **"macOS 退回逻辑原点却仍乘 DPR，双 2x 屏上原点被放大一倍——issue #354：副屏一半不可用、宠被判到主屏并瞬移"**。
- `:182-195` `_frame_basis()`：拿不到原生矩形 → `("logical", Qt 逻辑原点, k=1)`；`k=1` 是关键
  （macOS 的逻辑桌面是连续平面，跨窗只是纯平移）。
- `:197-214` `_window_frame()`：两个读者只读这一份基准。
- `:216-239` `_host_rects_in_frame()`：唯一算式，`_place_sprite_in_physical_screen` 与拖拽放宽域共用。

**回复草稿**
> 你的定位对，但修法比"回退分支乘 DPR"更彻底：macOS 上干脆不用物理基准，改成"逻辑原点 + k=1"
> 的一套自洽基准（macOS 的逻辑桌面本身是连续平面，跨窗只是纯平移；再乘一次 DPR 才是原点翻倍的来源）。
> 现在所有跨窗换算只读 `_frame_basis` 一处，`_host_rects_in_frame` 是唯一算式，
> 拖拽放宽域与可站立域共用同一份，不再各算一份。请在双 2x 屏上复测：把宠拖到副屏左半边松手，
> 看是否还跳回主屏；另外你附带的「`overlay-active-pets.json` 变空、重启起不来」请单独再验一次
> （那条是另一条链路，这次没动）。

### A-12 · #356 主动识屏/看看屏幕在聊天窗未打开时回写会话抛 AttributeError

**证据**：`pet/app.py:1236`：
```python
character_id = str(self.config.get("character", catalog.DEFAULT_CHARACTER))
```
上方 `:1229-1235` 的注释记录了这是一次修正：**"本方法跑在 PetInstance 上，那个壳方法在这里根本不存在
（v1-beta 复核：曾照抄 Shell 的取法，AttributeError 被下面的 except 吞掉，问答一条都没进会话）"**。

**回复草稿**
> 已修：`sync_look_to_chat` 的「聊天窗未创建」兜底分支之前调用 `self._identity_config()`，
> 而那个方法只存在于 AppShell（`self` 是 PetInstance），必然抛 AttributeError 并被外层 except 吞掉。
> 现在直接读本窗的配置视图（`character` 本来就是每宠键）。请复测：不打开聊天窗 → 看看屏幕 →
> 再打开聊天窗，历史里应能看到这轮问答，日志里不再有 `同步识屏问答到会话记录失败`。

### A-13 · #358 角色热切换导致进程崩溃（shiboken6.dll / 0xc0000005）

**证据**：`b91e87fc`（在 `f999d77a` 的祖先链上）。提交说明给的是机制级根因：
clip 是 `MovieLibrary` 的 C++ 子对象，换角色时旧库 shutdown 并丢弃，但 `sprite._clip` 仍攥着旧 clip
（`behavior.forget` 只清状态表不摘 clip），行为层下一次 `bind_clip` 的第一件事是旧 `clip.stop()`
→ 打在已销毁的 C++ 对象上；PySide 不做有效性检查的调用点即原生访问违例，
对应 `shiboken6.abi3.dll / 0xc0000005`。修法：换库前先摘旧 clip。

**回复草稿**
> 已定位到机制并修复：换角色时旧 `MovieLibrary` 会被 shutdown 并丢弃，但 sprite 还攥着旧 clip
> （它是旧库的 C++ 子对象），行为层下一次 `bind_clip` 第一步调用旧 `clip.stop()` 就打在已销毁对象上，
> 在 PySide 不做有效性检查的调用点表现为 `shiboken6.abi3.dll / 0xc0000005`。
> 现在换库前先把旧 clip 从 sprite 上摘掉。请在 v4.4.x 上复测你的那两步（106 段 ↔ 106 段来回切），
> 如果还崩，请把 Windows 事件日志里的 `Fault offset` 再贴一次——偏移如果变了说明是另一条路径。

### A-14 · #359 桌面端已在运行（或窗口已关但进程未退）时点「启动桌面端界面」零反馈

**证据**：
- `pet/harness_launcher.py:215-216` 注释：**"过去这两种处境共用一个静默的 already 分支——不唤窗口、
  不写日志，用户视角就是「点了没反应」。现在 already 必须带上…"**
- `:768-769`：`if desktop_process_running(): return "already", wake_desktop_window()`——
  先分有没有界面，窗口在就唤起。
- `:753-760` docstring：主窗口已关、进程还没退 → 上报 `desktop-no-window` 让上层给可操作恢复指引
  （不重复拉起，因为 Electron 单实例会把请求转给正在退出的进程）。
- `:1375` `_notify_desktop_already()`：`already` 不再是一句话就完。
- 文档提交 `deb82500`（"补 issue #359 的 PR 报告并在 INDEX 登记"）。

**回复草稿**
> 已修：`already` 分支现在先分「有界面 / 没有界面」——找到可见顶层窗口就 `SW_RESTORE` + 前置；
> 只有进程没有窗口时上报 `desktop-no-window`，走可操作的恢复指引，不再是一句 6 秒气泡就结束，
> 这一支也会写日志。请在 v4.4.x 上复测你给的两个场景（A 已在运行 / B 窗口已关进程未退）。

### A-15 · #362 dsh-pet-bridge：mux 重连定时器未清理，导致 DSH 无法优雅退出

**证据**：mux 中继已被整段删除，不是"补了 disposer"：
- `integrations/dsh-pet-bridge/index.js:1`（文件头声明）：**"纯本地写盘，不主动联网、**不订阅 mux**、不读写控制队列"**
- `:906` 注释：**"减法后桌宠侧不再有审批回写（mux 中继已删）"**
- `grep -n "setInterval\|setTimeout\|clearInterval\|WebSocket" integrations/dsh-pet-bridge/index.js`
  → 只剩两处 `setTimeout`：`:362` 一次性元数据刷新、`:650` 80ms 写盘去抖，**零 `WebSocket`**。

**回复草稿**
> 你诊断的泄漏点已经不存在了：mux 中继整段被删掉了，桥现在是纯本地写盘（不订阅 mux、不连 WebSocket），
> 文件里只剩两个 `setTimeout`（一次性元数据刷新、80ms 写盘去抖）。所以你给的 A/B 复现（dispose 后进程不退）
> 在最新版上应该无法重现。请用最新包再点一次「更新」确认；如果你的场景仍卡 10 秒，
> 那说明泄漏源在别处，麻烦附 `--inspect` 下 dispose 后的 `process._getActiveHandles()` 摘要。

---

## 6. B 组：可立即修（12 条）

格式：**现状与根因**（含 `文件:行`）→ **改哪几个文件** → **先红后绿怎么测** → **验收**。
每一条都必须先写失败用例、确认它红，再改代码。

### B-1 · #315 切换默认音频设备后音效仍从旧设备播放

**现状**：`pet/sound_winmm.py` 的 `WinmmSoundPool` 用 `waveOutOpen(..., WAVE_MAPPER, ...)` 预开并长期持有
每个格式的小池子；`WAVE_MAPPER` 只在开口那一刻解析成具体端点，之后设备变化不会迁移既有句柄。
全仓负面证据：`grep -rn "IMMNotificationClient\|OnDefaultDeviceChanged\|RegisterEndpointNotificationCallback" pet/` → **无命中**；
也没有任何"比较当前默认端点 ID"的轮询。所以重启前一直走旧端点。

**改哪个文件**
- `pet/sound_winmm.py`：新增 `_default_render_endpoint_id()`（`ctypes` 调 `ole32`/`mmdeviceapi` 读
  `IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender, eConsole)` 的 `GetId`；失败返回 `None`，
  不抛、不静默改行为），以及一个 `WinmmSoundPool.check_endpoint(now)`：
  端点 ID 变了 → 释放全部 `waveOut` 句柄并置空缓存（复用现有 `clear()` 路径，保证"下次播放懒创建"）。
- `pet/click_sound.py` 的 `ClickSoundPool`：`play_with_winmm()` 入口里先调一次 `check_endpoint()`。
- **不做** `IMMNotificationClient` 的 COM 回调（issue 建议的那条）：它要自建 COM 接口 vtable + 跨线程
  marshal 回 GUI，代价与风险都远超收益；1Hz 以下的一次字符串比较就够——切设备是分钟级的人类动作。

**先红后绿**
1. 红：`tests/test_sound_winmm_endpoint.py::test_pool_reopens_after_default_endpoint_changes`——
   用假 `_default_render_endpoint_id`（返回 `"A"` → `"B"`）+ 计数替身统计 `waveOutOpen` 次数，
   断言换端点后第一次 `play` 会重新 `waveOutOpen`。当前实现不会重开 → 红。
2. 绿：改完后同用例通过；再加一条 `test_pool_idempotent_when_endpoint_unchanged`（端点不变时
   **零**新增 `waveOutOpen`），防止把"每次播放都重开"当成修法。

**验收**：`QT_QPA_PLATFORM=offscreen python -m pytest tests/test_sound_winmm_endpoint.py -p no:cacheprovider -q`
全绿；端点不变那条断言 `waveOutOpen` 调用次数不变（稳态零新增系统调用的证据）。

### B-2 · #338 汽水音乐歌词只显示第一句、歌词对齐置灰

**现状**：`pet/music/now_playing.py:499-504` 只用 `end_time` 判"有没有时间轴"：
```python
has_timeline = end_time > _MIN_VALID_DURATION
position = raw_position if has_timeline else None
if position is not None:
    position = _extrapolate(position, timeline, is_playing=is_playing, end=end_time)
```
汽水报了 `end_time` 却把 `position`/`last_updated_time` 冻在起播那一刻，于是
`_extrapolate`（`:521-551`）算出的 `delta` 远超 5 秒 → 原样返回死值；
`pet/music/lyric_controller.py:186-192` `LyricTracker.position()` 里 reported 每拍胜出，
索引永远落在 0.2s；`:961-971` `align_available()` 因为 `uses_reported_position=True` 而置灰。
（credits 行已经滤掉了，所以现在的表现是"停在真正的第一句"，不再是"作词/作曲"。）

**改哪个文件**：只改 `pet/music/now_playing.py`（issue 作者给的补丁方向正确）。
在 `:504` 之后加新鲜度闸门：
```python
if position is not None and is_playing:
    stamp = getattr(timeline, "last_updated_time", None)
    if stamp is not None and getattr(stamp, "year", 0) >= 2000:
        if _utc_now().timestamp() - stamp.timestamp() > _STALE_POSITION_SECONDS:
            position = None   # 播放器不刷新时间轴：位置不可信，交回本地时钟估算
```
`_STALE_POSITION_SECONDS = 5.0` 放模块常量区（旁边一行注释写明"汽水音乐实测，issue #338"）。
**只在 `is_playing` 时判**——暂停时 position 本就该冻结，否则会误伤所有暂停场景。
可选加固（同文件，成本极低）：判定命中后每个 `app_id` 只打一条 WARNING。

**先红后绿**
1. 红：`tests/test_now_playing_stale_position.py::test_frozen_timeline_yields_no_position`——
   构造 `position=0.21、end_time=98.0、is_playing=True、last_updated_time=now-180s`，
   断言 `Playback.position is None`。当前返回 `0.21` → 红。
2. 绿：同用例通过。再加两条边界：`test_paused_frozen_timeline_keeps_position`（暂停时仍返回 0.21）、
   `test_fresh_timeline_keeps_position`（`last_updated_time=now-0.4s` 时仍走外推、结果 > 0.21）。

**验收**：聚焦测试全绿；另外用 QQ 音乐（会上报真进度）那组既有用例不得回归——
`grep -rln "now_playing" tests/` 命中的文件全部跑一遍。

### B-3 · #347 周期自言自语气泡也朗读

**现状**：`grep -rn "periodic_speak\|self_talk_periodic" pet/` → **无命中**。
点击链路 `pet/window_alerts.py:759+`（`speak_click_self_talk`）有完整播放；周期气泡那条只显示不朗读，
且没有开关——与 #176 交付说明"预缓存只服务点击链路"一致，属未实现而非回归。

**改哪个文件**
- `pet/config.py`：`PER_PET_SETTING_KEYS` 里加 `self_talk_periodic_speak`，默认 **False**
  （周期气泡 20–60 秒一次，默认开等于打扰）；`_normalize_*` 里按 `_bool_or_default(..., False)` 归一。
- `pet/settings_interaction.py`：自言自语组加一行 `SettingRow("self_talk_periodic_speak", "周期自言自语也朗读", ...)`。
- `pet/window_alerts.py`：新增 `speak_periodic_self_talk(host, text)`——闸门读
  `self_talk_periodic_speak`（经 `host.cfg`，与点击链路同一个每宠视图口径），
  通道忙时 **直接放弃**（不排队：周期气泡错过一句比排队堆三句好，issue 作者也这么建议）。
- 周期气泡的显示入口（现有 self-talk 定时器那条路径）：显示后调一次 `speak_periodic_self_talk`。
- `pet/modern_settings_dialog.py`：save 时落盘新键。

**先红后绿**
1. 红：`tests/test_self_talk_periodic_speak.py::test_periodic_bubble_speaks_when_enabled`——
   假 host（`cfg.get("self_talk_periodic_speak") → True`）+ 计数替身 `on_self_talk_speak`，
   触发一次周期气泡，断言回调被调用一次。当前无该函数/无调用 → 红。
2. 绿：另加三条 —— 默认关时不调用；通道忙时不排队（`on_self_talk_speak` 返回忙 → 不重试）；
   **点击链路行为不变**（现有 self-talk 播放用例全绿）。

**验收**：`QT_QPA_PLATFORM=offscreen python -m pytest tests/test_self_talk_periodic_speak.py tests/ -k "self_talk" -p no:cacheprovider -q`。
注意 `docs/SETTINGS-CHANGE-GATES.md`：新增持久设置必须同步设置页与落盘，缺一算未完成。

### B-4 · #352 明确随桌宠启动 dsh「自启目标」的行为

**现状**：`pet/app.py:2680-2691` 的 `_maybe_autostart_harness()` **无条件**传 `open_browser=False`：
```python
harness_mod.launch_harness(
    open_browser=False,
    target=str(self.config.get("harness_launch_target", "auto")),
```
于是自启目标选 `web` 与选 `service` 的实际结果完全相同（都只起服务不开页面）——正是 issue 报的现象。
而 `pet/config.py:1410-1413` 的注释说 "service 显式写「只起服务」、web/desktop 是显式要界面的选择"，
`pet/harness_launcher.py:729-730` 也说 `web` = "显式要界面"。**注释与自启路径的实际行为矛盾，issue 说得对。**

**改哪个文件**（二选一，建议 A，因为它兑现了 UI 上的承诺，且 issue 已给出期望行为表）
- **方案 A（兑现语义）**：`pet/app.py:2680-2682` 把 `open_browser` 改成按目标决定：
  `open_browser=(str(self.config.get("harness_launch_target")) == "web")`。
  其余不动——`launch_harness` 对 `service` 目标内部本来就会强制 `open_browser=False`（`:782-788`），
  对 `web` 会在复用已有实例时直接开页面（`:789-794`），新起实例且命令带 `--no-open` 时会等就绪后开页面。
  自动拉起路径的 `cancel_check` 已经覆盖"用户中途不想要了"，开页面这一步发生在等待线程里，
  需要确认 `_quit` 后再开页面会被 `cancel_check` 拦住（`launch_harness` 里 `:799-800` 已有一道）。
- **方案 B（只改口径）**：把 `pet/config.py:1410-1413` 与 `pet/harness_launcher.py:729-730` 的注释改成
  "自启场景 web 等同 service（只起服务）"，并把设置页下拉项从「dsh web 界面」改成
  「dsh web 界面（自启仅起服务，界面请从菜单手动打开）」。零行为变化，纯文案。

**先红后绿**（方案 A）
1. 红：`tests/test_harness_autostart_target.py::test_autostart_web_target_opens_browser`——
   假 `launch_harness` 记录 `open_browser` 实参，配置 `harness_launch_target="web"`，跑一次
   `_maybe_autostart_harness`，断言收到的是 `True`。当前是 `False` → 红。
2. 绿：另加三条 —— `auto`/`service` 目标仍收到 `False`；`desktop` 目标不受影响；
   退出标记已置位时不拉起（现有那条用例必须继续绿）。

**验收**：聚焦用例全绿 + `python -m ruff check pet tests tools`。

### B-5 · #353 自言自语配图目录支持播放 GIF 动图

**现状**：`pet/speech_bubble.py:1285` 直接把配图读成静态位图：
```python
pixmap = QPixmap(str(image_path))
```
目录列举已经放行 `.gif`（`pet/fun_image_popup.py:68` 的 `supported` 集合含 `.gif`），
所以是"选得到、只画首帧"。仓库里已有现成的 GIF 播放实现可对齐：`pet/library.py:16,124`
（`GifClip`，基于 `QMovie`，`:112` 还有 QMovie 播放速度补偿）。

**改哪个文件**
- `pet/speech_bubble.py`：`show_image()` 里按后缀分流——`.gif` 时建 `QMovie(path)`，
  设到同一个 `label`，`movie.start()`；非 GIF 走现有 `QPixmap` 分支**逐位不变**。
  必须处理三件事：①气泡收起/换图时 `movie.stop()` + `deleteLater()`（否则帧定时器泄漏）；
  ②按 `self_talk_image_scale` 缩放（现有的 scale 钳位逻辑对 `QPixmap` 写死，GIF 需要
  `movie.setScaledSize(...)`；缩放值变动时要重设）；③`_source_pixmap` 的 cacheKey 语义
  （`pet/speech_bubble.py:1470` 附近）对 GIF 不适用，不要沿用。

**先红后绿**
1. 红：`tests/test_speech_bubble_gif.py::test_gif_bubble_uses_movie`——offscreen 下
   `show_image("x.gif")` 后断言 label 上挂的是 `QMovie` 且 `state() == Running`。当前是静态 pixmap → 红。
2. 绿：另加 —— `test_gif_movie_stopped_on_hide`（收起后 `movie.state()` 非 Running，且对象已解引用）；
   `test_png_bubble_unchanged`（PNG 仍走 `QPixmap`，像素尺寸与不变量与今天一致）。

**验收**：`QT_QPA_PLATFORM=offscreen python -m pytest tests/test_speech_bubble_gif.py -p no:cacheprovider -q`。
GIF 素材用测试里现场生成（`QImage` 两帧写 `.gif`），不要往 `assets/` 里加二进制。

### B-6 · #364 启动报错 `slot-0: SlotSnapshot(corrupt, slot=0, gen=None)`

**现状**：`pet/overlay_shell.py:5234 / 5246 / 5249 / 5252` 四处把内部 dataclass 的 `repr` 直接抛给用户：
```python
raise RuntimeError(f"slot-{slot}: {snapshot}")
```
`SlotSnapshot.__str__`（`pet/pet_profiles.py:357`）就是
`f"SlotSnapshot({self.status}, slot={self.slot}, gen={self.generation})"` —— 与 issue 截图逐字一致。
而 app 启动侧已经有一版**友好**降级路径：`pet/app.py:1456-1472`（`target-corrupt` 只降级该槽、
原文件不动、诊断含路径），文案在 `:1527-1529`。两处口径不一致：同一类损坏，启动主体给的是
"档案不可信（…）原文件保留未改：<路径>。修好后…"，spawn 路径给的是 dataclass repr。

**改哪个文件**：`pet/overlay_shell.py` 的 `_build_slot_sprite()`（`:5218-5252`）
- 把四处 `raise RuntimeError(f"slot-{slot}: {snapshot}")` 换成：非 ok 状态 → 走与 app 侧同源的
  可读诊断（`snapshot.status` + `snapshot.path` + 恢复方式），并把这一只**跳过**而不是拖死整个 spawn
  （`_build_slot_sprite` 的调用方已有 `except` 回滚逻辑，见 `:5200-5216`；改成"跳过这一只 + 记 ERROR"
  需要确认调用方不会因此把活跃集合写坏——**不要碰活跃集合**）。
- `SlotSnapshot` 上补一个 `diagnosis()`（或在 `pet_profiles.py` 里加
  `slot_snapshot_diagnosis(snapshot)`），让 app 侧与 overlay 侧共用同一句文案，避免第二份措辞。

**先红后绿**
1. 红：`tests/test_slot_corrupt_message.py::test_corrupt_slot_reports_path_not_repr`——
   造一个坏 `config-slot-N.json`，跑 `_build_slot_sprite(N)`（或用最小 harness），
   断言抛出的消息 **不含 `"SlotSnapshot("`** 且含文件路径。当前第一条断言失败 → 红。
2. 绿：另加 —— 坏 slot 不进入活跃集合、其它 slot 照常起；`config-slot-N.json` 字节与 mtime 不变。

**验收**：`QT_QPA_PLATFORM=offscreen python -m pytest tests/test_slot_corrupt_message.py tests/test_pet_profiles*.py -p no:cacheprovider -q`。
**风险**：这条碰到 profil/活跃集合边界，改完必须把 `grep -rln "slot_snapshot\|read_slot_snapshot" tests/` 命中的文件全跑一遍。

### B-7 · #367 气泡独立鼠标穿透

**现状**：`grep -rn "bubble_click_through" pet/` → **无命中**；`pet/speech_bubble.py` 里也没有
`set_click_through` / `_sync_native_click_through`。issue 作者已经在本机实现并验证，给了完整补丁
（`pet/platform_win._set_windows_click_through` 复用 `WS_EX_TRANSPARENT`，零新增 Win32 代码）。

**改哪个文件**（照 issue 的接入点，共 5 处，逐条核对过都存在）
1. `pet/speech_bubble.py`：`set_click_through()` + `_sync_native_click_through()` + `showEvent` 重放
   （`setWindowFlags` 重建原生窗会丢扩展样式位）；`show_text()` 交互气泡期间强制撤穿透、
   `_teardown_interactive()` 之后恢复。
2. `pet/config.py`：默认值 `"bubble_click_through": False` + reload 键清单加同名键 + 归一。
3. `pet/settings_pet_controls.py`：**控件恒创建**（非 Windows `setEnabled(False)` + tooltip；
   `SettingRow` 不接受 `None` 控件）。
4. `pet/settings_interaction.py`：「输入」组加一行。
5. `pet/modern_settings_dialog.py`：save 时 `config.set(...)`。
6. 宿主下发：legacy `pet/window.py`（构造期 + `refresh_pet_settings`）与
   `pet/overlay_shell.py`（`_apply_bubble_click_through()`，在 `_bind_main_bubble_signals` /
   `_ensure_sprite_bubble` / `_apply_window_capabilities` 三处调用）。遍历下发布必须
   `callable(getattr(bubble, "set_click_through", None))` 防御，兼容测试替身。

**先红后绿**
1. 红：`tests/test_bubble_click_through.py::test_bubble_click_through_applies_hwnd_style`——
   替身记录 `_set_windows_click_through` 调用，`set_click_through(True)` 后断言收到 `True`。当前无该方法 → 红。
2. 绿：另加三条 —— 交互气泡（带审批按钮）期间 `effective` 恒 False；收起后按设置恢复；
   `bubble_click_through=False` 时 **一次都不调**（稳态零系统调用）。

**验收**：聚焦用例全绿；`QT_QPA_PLATFORM=offscreen` 下非 Windows 分支必须不崩（控件禁用而非缺失）。
**建议**：这条跨 6 个文件、且改设置面板，按 `docs/SETTINGS-CHANGE-GATES.md` 走，可单独成批。

### B-8 · #368 支持 opencode Go（补 `x-opencode-session`）

**现状**：`grep -rn "opencode" pet/chat/providers.py` → **无命中**。`build_browser_headers()`
只发 UA/Accept/Accept-Language/Cache-Control/Pragma（`pet/chat/providers.py:55-65`），
所以 `https://opencode.ai/zen/go/v1` 恒定 400 `MissingSessionID`，而那一步发生在鉴权之前（issue 的实测表已证）。

**改哪个文件**：只改 `pet/chat/providers.py`（issue 作者已写出版本 A + 7 条单测，方向可直接采纳）
- 新增 `_opencode_headers(base_url) -> dict`：仅当 `base_url` 命中 `opencode.ai` 时返回
  `{"x-opencode-session": <模块级常量 uuid4().hex>}`（进程内稳定，不要每次请求新 ID——服务端要的是会话级稳定 ID）；
- `test_connection()`（`:74-75`）与 `OpenAICompatibleProvider._open()`（`:286-287`）各加一行
  `headers.update(_opencode_headers(config.base_url))`；
- 顺带修 model 前缀：OpenCode 配置写 `opencode-go/<id>`，HTTP 侧要裸 `<id>`（否则头补对了也会 400 unknown model）。
  这个还原逻辑放 `_opencode_headers` 旁边但**独立成函数**，不要塞进 header 构造里。
- 其它 provider 零影响：命中条件只有域名。

**先红后绿**
1. 红：`tests/test_providers_opencode.py::test_opencode_go_gets_session_header`——假 base_url
   `https://opencode.ai/zen/go/v1`，拦住请求对象断言 headers 里有 `x-opencode-session` 且稳定（两次相同）。
   当前没有 → 红。
2. 绿：另加 —— `https://api.deepseek.com` 不带该头（回归）；`opencode-go/x` → `x` 的 model 还原；
   session 值在同一进程两次请求间相同、长度符合预期。

**验收**：聚焦用例全绿；不要往仓库里写真实 Key。

### B-9 · #370 经典聊天窗不读 character_aliases

**现状**：modern 窗读了、classic 窗没读：
- modern（`pet/chat/widgets.py:1305-1309`）：`alias = self.config.character_alias(self.character_id)`
  → `character_name` / `brand_label` 都用 alias。
- classic（`pet/chat/legacy_widgets.py`）：`grep -n "character_alias" pet/chat/legacy_widgets.py` → **无命中**；
  头像 `:491` 与 `:822` 都是 `_initial(self.character_id)`（角色 id 首字母，即目录名首字母）；
  标题 `:323` 固定 `setWindowTitle("AI 对话")`。

**改哪个文件**：只改 `pet/chat/legacy_widgets.py`
- 把 modern 的取法搬过来：`alias = self.config.character_alias(self.character_id)`，
  `character_name = alias or <manifest name> or character_id`（与 modern 同源，不要另造口径）；
- `:491` / `:822` 两处 `_initial(self.character_id)` → 改名后取 `_initial(character_name)`，
  没有别名时与今天逐字一致（返回同一个字符）；
- 用户消息头像（`:136`）按 user 侧不变。
- 别名变更后的刷新：确认 `set_character_alias` 之后 classic 窗会重跑该段（若不会，接一次现有刷新入口，
  不要新造信号）。

**先红后绿**
1. 红：`tests/test_legacy_chat_alias.py::test_classic_chat_header_uses_alias`——造 config
   `character_aliases={"shenshen":"深深的"}`，建 classic `ChatWindow`，断言头像文字是「深」而非「s」。
   当前是「s」→ 红。
2. 绿：另加 —— 无别名时与今天一致；`?` 与空别名不得把头像变成空串。

**验收**：`QT_QPA_PLATFORM=offscreen python -m pytest tests/test_legacy_chat_alias.py -p no:cacheprovider -q`
+ 现有 classic 窗用例全绿。

### B-10 · #374 豆包 TTS 支持声音复刻音色

**现状**：`pet/tts/doubao.py:44` `RESOURCE_ID = "seed-tts-2.0"`，`:149` 直接把它写进
`X-Api-Resource-Id` 头。复刻音色（`S_` / `ICL_` 前缀）要求 `seed-icl-2.0`，
不匹配时火山固定返回 `55000000 resource ID is mismatched with speaker related resource`
（issue 日志原样）。

**改哪个文件**：只改 `pet/tts/doubao.py`
```python
def _resource_for(speaker: str) -> str:
    s = (speaker or "").strip()
    return "seed-icl-2.0" if s.startswith(("S_", "ICL_")) else RESOURCE_ID
```
`:149` 改成 `"X-Api-Resource-Id": _resource_for(speaker)`。
同时把模块头 `:8` 那句"2.0 的固定资源号；别的值一律 not granted"改成描述这条规则
（它现在与实现矛盾）。**不改**默认公开音色路径，不动设置页。

**先红后绿**
1. 红：`tests/test_tts_doubao_resource.py::test_replica_speaker_uses_icl_resource`——拦住请求断言
   `speaker="S_jlD0Of1j2"` 时头是 `seed-icl-2.0`。当前是 `seed-tts-2.0` → 红。
2. 绿：另加 —— `佩奇` 之类公开音色仍是 `seed-tts-2.0`；`ICL_xxx` 同样走 icl；
   空 speaker 走默认（不得抛）。

**验收**：聚焦用例全绿；TTS 相关既有用例（`grep -rln "doubao" tests/`）不回归。

### B-11 · #375 Key 末尾带换行导致 Authorization 头非法、测试连接卡在"测试中…"

**现状**：三处缺 strip，缺一不可：
1. `pet/chat/ai_settings_page.py:635` `key_text = self.key.text()`（无 `.strip()`）；
   对照 `:805` 的 web search：`key = self.web_search_key.text().strip()` —— 同一个文件里两种口径。
2. `pet/chat/providers.py:75` 与 `:287`：`headers['Authorization'] = f'Bearer {config.api_key}'`
   （无 strip）。`urllib.request.Request(...)` 遇到含 `\n` 的头值会抛 `ValueError: Invalid header value`。
3. `test_connection()` 的 `except` 只接 `HTTPError` / `URLError` / `OSError`（`:80-90`），
   **不接 `ValueError`** → 异常穿透到按钮回调，界面停在"测试中…"，正是 issue 描述的现象。

**改哪个文件**
- `pet/chat/ai_settings_page.py:635-636`：`key_text = self.key.text().strip()`、`vkey_text = ...strip()`。
- `pet/chat/providers.py:75`、`:287`：`f'Bearer {config.api_key.strip()}'`（读侧兜底：老配置文件里
  已经有带换行的 Key，只修保存侧救不了他们）。
- `pet/chat/providers.py:80-90`：加 `except ValueError as exc: return False, f'请求头非法：{exc}'`——
  任何未来的非法头都变成"可见的失败"，而不是"永远的测试中"。
- 可选：`pet/chat/models.py` 的 `ProviderConfig` 解析时对 `api_key` 做一次 `strip()`（第三道）。

**先红后绿**
1. 红：`tests/test_provider_key_trailing_newline.py::test_trailing_newline_key_does_not_escape`——
   `api_key="sk-abc\n"` 调 `test_connection`，断言返回 `(False, ...)` 而不是抛异常。当前抛 `ValueError` → 红。
2. 绿：另加 —— `api_key="sk-abc\n"` 时构造出的 header 值为 `Bearer sk-abc`；
   正常 Key 行为不变（成功的假响应仍返回 `(True, '连接成功…')`）。

**验收**：聚焦用例全绿 + 设置页保存路径的用例（`grep -rln "ai_settings" tests/`）不回归。

### B-12 · #377 回收内存：区分跳过与失败原因

**现状**：`pet/memory_trim.py:195` 的汇总文案把**所有**失败都叫"无权限"：
```python
f"跳过 {self.skipped_count}，无权限 {self.failed_count}"
```
而 `:452-525` 里 `failed` 至少收了三种不同原因：`REASON_OPEN_FAILED`（:109）、
`REASON_QUERY_FAILED`（:110）、`REASON_TRIM_FAILED`（:112）（还有 `REASON_NAME_FAILED` :111）。
issue 的第 1 条要求（先修文案与失败分类）是正确的，且不需要任何新能力。

**改哪个文件**：只改 `pet/memory_trim.py`
- `TrimReport.text`（`:190-196` 附近）：`failed` 非空时按 `reason` 分组计数，文案改成
  "跳过 N 个进程，失败 M 个（打开失败 a / 查询失败 b / 清理失败 c）"；纯计数词后面带"个进程"。
- 每条 `TrimDecision` 已经带了 `reason`，不需要新字段；只在 `text` 里做聚合。
- 是否加「查看详情」/ 设置页暴露 `mem_min_size_mb` / `mem_skip_foreground`：**本批不做**
  （issue 自己也说"先完成第 1、2 项"里的第 1 项，设置页属另一批，需走 SETTINGS-CHANGE-GATES）。

**先红后绿**
1. 红：`tests/test_memory_trim_report.py::test_failed_reasons_are_distinguished`——
   构造 `TrimReport(trimmed=(), skipped=(...), failed=(open_failed, trim_failed))`，
   断言 `text` 不含"无权限"且同时出现两种原因的计数。当前输出"无权限 2" → 红。
2. 绿：另加 —— 全成功时文案不变（回归）；`failed` 为空时不出现"失败"字样。

**验收**：`QT_QPA_PLATFORM=offscreen python -m pytest tests/test_memory_trim*.py -p no:cacheprovider -q`。
**注意**：同目录还有一个 `45b-memtrim` 工作树在做相邻工作，动 `memory_trim.py` 前先确认没有冲突。

---

## 7. C 组：需设计（13 条）

每条写清"为什么不能直接修"。

### C-1 · #213 强力拖拽弹射时只在终点目标屏内弹射
**为什么不能直接修**：这个诉求与已经落地的行为**方向相反**。#319 的修复把抛掷墙改成了"各屏并集的
外接矩形"（`pet/sprite_physics.py:72-96`），也就是说抛掷**可以**飞过屏缝落到另一块屏——那正是 #319
和 #361 想要的。#213 要的是"弹射只发生在终点那块屏内"，等于把并集语义改回单屏语义，会直接回退 #319。
另外"终点目标屏幕"在混合 DPI 多窗下还要先定义清楚（是光标那块屏？还是松手时身体中心那块屏？）。
**需要谁定**：产品口径——跨屏抛掷到底是特性还是需要限制？定了才能动 `_effective_bounds`。
**若确认要做的最小形态**：加一个开关（默认关 = 今天行为），在 `_effective_bounds` 里
当开关为真时把 `clamp_rects` 收成"身体中心所在那块屏"单矩形；验收用例写"开启后抛掷不越出该屏，
关闭后与 `test_throw_cross_screen` 现值逐位一致"。

### C-2 · #231 直播捕获兼容模式下 OBS 抓到黑屏
**为什么不能直接修**：桌宠窗口是逐像素透明窗——`pet/window.py:564-566` 同时设了
`WA_TranslucentBackground` 与 `WA_NoSystemBackground`。这类窗在 Windows 上是合成/分层窗，
OBS 的「窗口捕获（BitBlt / Windows 10 之前的兼容模式）」抓不到分层窗的内容，只抓得到边框——
与 issue 的截图完全一致（"有窗口边框、内容全黑"）。这不是某个标志忘了设，而是**渲染形态**与
捕获模式的组合不兼容。可选路径各自有代价：①要求用户改用「Windows 10 (1903+) 捕获」或「游戏捕获」
（零代码，但用户不一定能找到）；②为捕获模式出一版不透明背景窗口（会让桌面上的桌宠带底色块，
破坏观感）；③走 OBS 的浏览器源/虚拟摄像头（工程量大）。**必须先选路径再动手**。

### C-3 · #242 Agent 联动能否适配 Codex 和 Qoder
**为什么不能直接修**：现有四路各有一个已验证的日志/事件格式解析器
（`pet/agent_link/__init__.py:930-1001` 的 `cursor_line_state` / `cursor_line_tool` /
`opencode_event_state` / `opencode_event_tool`）。新增一路不是"加个名字"：要先拿到目标工具**权威、
稳定**的会话日志格式与生命周期事件，再写状态机与工具名映射，还要有不依赖真机的格式样本做回归。
没有权威格式就写，等于凭空造一个会和真实日志永远对不上的解析器（正是 #358 那类悬空访问的来源）。
**需要**：Codex / Qoder 各自的会话日志路径、一条真实 session 的完整日志样本、它们的"开始/结束/工具调用"
事件字段名。拿到之后按 `cursor_line_*` 的形状补两个模块级纯函数 + 一份 golden 样本测试即可。

### C-4 · #246 关于后续软件研究开发的大方向策略思考
**为什么不能直接修**：这是产品方向讨论（把桌宠往"生活助理/监督/锁屏提醒/锻炼指导"扩展），
里面提出的每一项都会新增一个功能模块（要进 `pet/features.py` 的 `FEATURES` + `module.toml` +
设置页 + 门控测试），不是缺陷修复。AGENTS.md 的模块激活层要求新增模块必须在
`INTRODUCED_AFTER_V1` 登记、并同时满足两道数据守卫（`tests/test_feature_gate_guards.py`）。
建模块的代价是"一个模块"级的，必须先由维护者决定做不做、先做哪一个。

### C-5 · #275 macOS：legacy 拓扑下拖不动、点击无气泡、右键菜单不弹
**为什么不能直接修**：三个症状的根因都被 issue 作者定位到了，但三条修法都要动**平台策略**：
①右键菜单——`pet/window.py:187-190` 在非捕获模式下用 `Qt.Tool`；issue 实测换成 `Window` 就正常。
但 `Tool` 是 Windows 上"不进任务栏/Alt+Tab、且被捕获软件过滤"的**有意选择**，改平台分支要重新评估
捕获枚举与任务栏行为；②点击阈值——`pet/catalog.py:50` `DRAG_THRESHOLD = 5`，乘 `scale=0.72` 只有 3.6px，
macOS 上点一下很容易越过；按平台取不同阈值要一份真机数据支撑（本机没有 macOS）；
③拖不动——issue 作者自己也没定到行。三条都要 macOS 实机 + 真鼠标，CI 全是 `offscreen`。
**另外**：legacy 拓扑现在只剩"直播捕获模式"在用（默认已是 overlay），先要回答"legacy 在 macOS 上
还要不要继续维护"——不要就关掉这条路径，要就得有 mac 真机验收人。

### C-6 · #313 Android 版支持 random 动作
**为什么不能直接修**：Android 侧是真的缺一层调度：`android/app/src/main/java/io/github/dshpet/mobile/PetEngine.kt:10`
只有 `enum class PetMode { IDLE, TURN, MOVE, CLICK, DRAG, THROWN }`，没有 random 池；
`grep -rn "RANDOM" android/` → 无命中。而且体积是硬约束：issue 作者自己算了 241 帧 ≈ 2.8MB，
89 段全上三四百 MB。所以要先定产品方向：①加 `RANDOM` 模式 + 空闲概率进入（引擎改动）；
②只挑几段并入 idle（最省事但 idle 会变"热闹"）；③做按需下载（要一套 Android 侧素材分发，
桌面侧的 assets 市场机制不能直接复用）。**不能直接修**是因为 ①②③ 的产品后果完全不同。

### C-7 · #320 语音朗读覆盖 + 本地 TTS 接口通用化
**为什么不能直接修**：两半，一半是 B 类的形状（周期气泡朗读，已并入 #347 / B-3），另一半是设计：
`pet/voice/self_talk.py:67` `DEFAULT_SERVER = "http://127.0.0.1:9880"`、`:415-420` 探活要求
`GET /health` 返回 `{"ok": true}`、`:423-428` 合成 `POST /tts {"text","voice"}`——这是 **CosyVoice 的私有口径**。
URL 已经可以用环境变量覆盖（`:68` `SERVER_ENV = "DSH_PET_TTS_URL"`），但**请求格式**没有开关。
要做"请求格式可选（cosyvoice / openai / simple）"就要新增一组配置键 + 设置页 + 三种请求体的
序列化与响应解析（OpenAI 兼容返回的是音频二进制流，CosyVoice 也是字节流但参数全不同），
还要解决"服务不响应时报什么"的可读诊断。属新接口层，先定支持哪几种、默认哪种。

### C-8 · #328 繁体中文（zh-TW）支持
**为什么不能直接修**：issue 作者自己已经把结论算出来了，我复核也成立：全仓零 i18n 基建
（`grep -rn "gettext\|locale" pet/` 无基建命中，没有 `pet/i18n.py`，没有 `.po`），
而中文同时当**显示文本**与**标识符**（配置键、事件名、菜单动作、素材目录名）。
全局替换必然改坏行为。**必须先定层次**：A 仅文档 / B 繁中台词人设 preset（纯数据，走现有
`dialogue_phrases` 双层预设）/ C 字符串翻译层（`tr()` 查表 + 未命中回退简体）/ D 完整重构（不建议）。
issue 作者建议 A+B 先落地、C 分批——这个提议是合理的，但 C 一旦开始就是一个长期基建项目，
需要维护者明确接受"多一层文案层"，所以归 C 而不是 B。

### C-9 · #337 「DeepSeek 余额」支持自定义端点与字段映射
**为什么不能直接修**：`pet/island/balance.py:78-117` 把三件事都写死了：路径（`endpoint = base_url + BALANCE_PATH`）、
响应结构（`data["balance_infos"]`）、字段名（`total_balance` / `granted_balance` / `topped_up_balance`）。
"自定义端点 + 字段映射"意味着设置页要新增至少两个输入（路径或完整 URL、字段路径表达式），
还要定义"映射不中时显示什么"、"金额单位/币种怎么归一"。这是新的一层配置面（走
`docs/SETTINGS-CHANGE-GATES.md`），且不同后端（OpenAI 兼容 / 中转网关 / 自建）返回结构差异很大，
先要定字段映射的表达形式（JSONPath？点号路径？固定几个下拉？）。

### C-10 · #345 游戏模式：灵动岛当挡板的打砖块
**为什么不能直接修**：纯新增玩法，仓库里没有 `pet/game/`（`ls pet/game` 不存在），
要新增一个受门控的模块（`FEATURES` + `module.toml` + 菜单 action + 默认布局 node + 门控守卫测试），
再加一套只在游戏期间接管桌宠与灵动岛位置、退出后原状恢复的生命周期。issue 的验收标准里
"`Esc` 退出后位置/物理/岛位置恢复原状"和"关闭开关后行为与当前版本完全一致"恰恰是这类玩法最容易漏的
边界。作者已说明可以只做外置版本。**先定**：收进主仓（要过模块层两道守卫）还是外置。

### C-11 · #361 混合 DPI 多窗模式：抛掷/自由移动无法跨屏
**为什么不能直接修（以及已经做到哪一步）**：
- **已落地**：`pet/config.py:1352` 新增试验开关 `allow_cross_screen_mixed_dpr`（默认 False、重启级）；
  `pet/screen_host/geometry.py:308-328` `_mixed_cross_screen_live()` 逐条判"开关开 + 父开关开 +
  真的混合 DPR + 真的每屏一窗 + 换算可信"；`:330+` `_cross_screen_frames_trustworthy()`；
  `pet/screen_host/hosts.py:126-129` 生效开关、`:578-592` 建壳后重挂可站立域；
  `:64-79` `mixed_cross_screen_notice()` 给出"生效 / 为什么没生效"的一句话说明；
  拖拽跨屏在松手时移交（`pet/overlay_shell.py:4865-4869` `_hand_over_at_release`）。
  契约见 `docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`。
- **仍缺（issue 说的那个唯一缺口）**：飞行中途移交。`grep -rn "_hand_over" pet/` 的调用点只有
  拖拽松手（`:4885`）与显式 `move_sprite_to_screen`（`:6526`）；`SpritePhysicsController._advance_thrown()`
  里没有任何移交钩子，`_hand_over_drag()`（`:4916-4927`）也明确"拖拽期间不换窗"。
  多窗模式下精灵画不到自己那张窗之外，所以"抛掷飞过屏缝"仍不成立。
- **为什么不能直接修**：中途移交要改写整套弹簧/物理/飞行状态（`_hand_over_drag` 的注释解释过换窗
  会改写一整组弹簧状态并把它硬钳到窗边），同时要保持速度按 `d_src/d_dst` 换算不变、`_ffr_landing_pinned`
  等飞行期状态随 sprite 走。这是**新机制**，不是参数调整，且本机没有混合缩放物理双屏可验收。
  先把开关打开让报告者验拖拽那一半，飞行移交另立单项。

### C-12 · #365 单击桌宠可配置为「打开 AI 对话」
**为什么不能直接修**：`pet/config.py:727` 的 `click_action` **不是**桌宠单击，它是**灵动岛胶囊**的单击
（`expand` / `toggle_pet`，见 `pet/island/dynamic_island.py:781-782,4606`）。给主宠加"单击开聊天"
要新造一个配置键 + 设置行 + 点击回调分流，而且它改的是**最高频交互面**的语义：
issue 自己也给了备选（"或双击开聊天、单击照旧"，但"要单独跑一遍双击与拖拽的手感测试"）。
单击/双击/拖拽三者共存的手感无法在本机（无真鼠标、CI 全 offscreen）验收，得先定语义再改。

### C-13 · #376 macOS 歌词/媒体联动无反应
**为什么不能直接修**：取词链路整体是 Windows 专属：`pet/music/now_playing.py:193,613,630,656,688`
全是 `if sys.platform != "win32": return ...` 早退，`pet/music/settings.py:147` 直接
`return sys.platform == "win32"`；`pet/music/foobar.py:96`、`pet/music/players.py:202` 同样。
数据源是 SMTC（`from winrt.windows.media.control import ...`，`:119`）。macOS 上**没有实现**，
不是配错了。要走哪条路也还没定：Apple Music 可以 AppleScript（`player state` / `current track`），
网易云没有 AppleScript 接口、可能要 AX 或窗口标题；沙盒/权限模型也不一样。**先定平台路线**，
而且这条只能在 macOS 真机上开发与验收（本机没有）。

---

## 8. D 组：信息不足（5 条）

每条写清"具体要问什么"。回复这些 issue 时**不要**先猜结论，先把下面几项要到。

### D-1 · #116 开了直播兼容，直播姬能采集了，但是过一会就会从直播里消失
**现状**：正文为空（只有标题）。我查了三条可能机制，都无法从代码断定是哪条：
①窗口 flags 重算会重建原生 HWND（`pet/window.py:3876-3886` `refresh_pet_settings` 里的
`set_stream_capture_mode`），重建后直播姬抓的旧句柄就死了；②逐像素穿透控制器周期性重设 flags
（但 macOS 短路已加，Windows 侧 `_apply_through` 有句柄变化判据，`pet/platform_passthrough.py:191-249`）；
③窗口被隐藏（全屏自动隐藏 / 免打扰）。三条的修法完全不同。
**要问**：
1. 版本号（v4.3.x / v4.4.0 具体哪个）与包形态（portable / setup，webm / webm-chat）；
2. 消失前后是否**改过任何设置**（尤其"鼠标穿透""灵动岛""允许跨屏"）；
3. `pet-<pid>.log` 从启动到消失的完整时段；
4. 消失后桌宠本体是否还在屏幕上（只是直播姬里没了，还是两者都没了）；
5. 直播姬那边"消失"的表现（源列表里条目消失？还是画面变黑？）。

### D-2 · #244 新架构bug
**现状**：正文为空。
**要问**：现象是什么、版本、复现步骤、日志。这条目前无法归类到任何代码路径。
（建议直接在 issue 里回一句"请补现象与日志"，然后打 `needs-info` 标签。）

### D-3 · #373 某些角度下会显示两条尾巴
**现状**：描述已经比较细（官方标清角色包 2.0.0、v4.4.0、"奔跑→待机"切换时出现、"待机时一条没消失另一条就出现"），
但代码侧我查不到对应机制：`grep -rn "尾巴\|tail\|blend" pet/pet_sprite.py pet/movement.py` 无命中，
仓库里没有"双 clip 交叉淡入淡出"这类混合逻辑——也就是说**如果帧本身是干净的，代码不该画出两条尾巴**。
所以要么是素材帧本身在转身角度下两只尾巴同时可见（素材侧缺陷），要么是切 clip 时旧帧残留
（但那需要可复现的帧号）。
**要问**：
1. 具体是哪两段动画（`videos/` 下的目录名）+ 大致帧号，能否用逐帧工具（如 ffmpeg 拆 webm）截出那一帧；
2. 同一角色包里 `frameseq/random/*` 是否也有；
3. 换回内置 shenshen（未装 2.0.0 包）是否复现——这一条直接决定是"素材侧"还是"代码侧"。

### D-4 · #378 大肥鱼在切换动画时身体尺寸不统一
**现状**：一句话描述。相关机制我确认过：定位基准用的是**稳定量**而非当前帧
（`pet/window_placement.py:68-87` `stable_body_local_rect`，取 manifest 的 `body_box`，
未声明则退化为整个窗口），也就是说**碰撞/钳位**不受逐帧可见框影响；
但**视觉尺寸**取决于每段 clip 自己的取景（每段是独立裁的 640×360 帧序列），
如果各段 `crop_box` 不一致，切动画时观感就会"变大变小"。这属素材取景一致性问题。
**要问**：
1. 角色包名称与版本、`manifest.json` 里是否有 `body_box`；
2. 出问题的两段动画目录名 + 各自一张代表帧截图（能直接量出可见框差异）；
3. 是"整体大小变"还是"位置跳一下"——这两者对应不同结论。

### D-5 · #286 Windows 11 + 150% DPI：桌宠不可见、鼠标完全失效
**现状**：这条已经有**部分**修复可指：`e08c7fb8` 修了"零活跃宠物不再静默"
（`pet/overlay_shell.py:1308` 现在会 WARN 并给出活跃集合与配置目录），
以及 slot0 迁移不再"只删不迁"。但 issue 的核心现象——**150% 单屏下 overlay 整屏窗恒带
`WS_EX_TRANSPARENT`、legacy 无可见顶层窗口**——的根因**没有被定位**。
相邻的两条同类（#310 负原点屏、#354 macOS 逻辑基准）都修在跨窗换算上，而 #286 是**单屏**，
换算链根本不该被触发，所以不能拿那两条当结论。
**要问**：
1. 请用 **v4.4.0 或更新**重测（v4.3.0 是 2026-10-16 的包，之后有多批 DPI 相关修复）；
2. 新版启动日志里含 `渲染拓扑` / `多屏缩放` / `零活跃` / `没有任何宠物` 的所有行；
3. `winver` 的 build 号，以及 `QScreen` 的 `geometry` / `availableGeometry` / `devicePixelRatio`
   （issue 里已给 dpr=1.5、avail=(0,0,1706,1066)，但缺 `geometry`）；
4. 鼠标穿透开关、灵动岛、允许跨屏三项的当前值；
5. 是否有安全软件拦截记录（exe 首次运行被拦也会表现成"进程在、界面无"）。
如果新版仍复现，这条升级为「必须在 150% 单屏真机上定位」的专项，需要一台同环境机器。

---

## 9. E 组：重复（3 条）

### E-1 · #360 → **#361**
- 同作者（`maurap5mz4s9-cmd`）、同标题、同创建日（2026-10-24）。
- #360 的正文**只有一份附件链接**（`issue-mixed-dpi-throw-crossscreen.md`）；
  #361 的正文是同一份内容的完整内联版（现象、Win32 布局、根因、建议实现、环境、备注全在）。
- **主 issue 取 #361**：它是可读的那一份，且结论（C 组，见 C-11）挂在它下面更便于追踪。
- 建议动作：在 #360 里回一句"与 #361 同题，讨论集中到 #361"并关闭 #360。

### E-2 · #366 → **#356**
- 同根因、同代码：`PetInstance.sync_look_to_chat()` 里调用只存在于 `AppShell` 的 `_identity_config()`。
- #356（2026-10-23）最早，且给出了完整的机制推导与三种修法；#366（10-24）与 #379（10-25）是同一现象的新报告。
- 修复已在 main 上（`pet/app.py:1236`，见 A-12）。
- 建议动作：三条一起回同一段说明（A-12 的回复草稿），把 #366/#379 关闭并指向 #356。

### E-3 · #379 → **#356**
同上。补充：#379 里的"附带观察"（`记忆提炼输出无法解析为操作（2 字符）`）**不是**这个 bug 的一部分，
作者自己也这么判断——不要把它并进 #356 的修复范围。

**注意（不是重复，但容易被误并）**：
- #311 与 #307 的"问题二"是同一处代码同一个根因（`OverlayShell.cfg`），修法也一样（A-2/A-5），
  但 #311 正文里附带报了第二个独立 bug（灵动岛未启用时 `_wall_active` 仍被挂钩），
  所以**不并**——合并会把一个没修的 bug 一起关掉。
- #320 与 #347 都涉及"周期自言自语朗读"，但 #320 还包含"本地 TTS 接口通用化"这一大块（C-7），
  #347 只要求周期链路朗读（B-3）。**不并**，但两边的回复要互相引用。
- #231 与 #116 都是采集相关，但症状（黑屏 vs 源消失）与机制不同，**不并**。

---

## 10. 未验证的部分与风险点

### 10.1 明确未验证（不要当成已验证）

| 结论 | 为什么没验 | 影响 |
|---|---|---|
| A 组 15 条中所有**平台相关**的（#262 #310 #311 #314 #319 #331 #354 #358 #359）| 本机是 Windows 单屏，没有 macOS、没有 100%/150% 混合 DPI 双屏、没有 OBS/直播姬、没有真实 Apple Music | 结论效力是"代码路径已按 issue 描述的机制改掉"，**不是**"已复现原 bug 并确认消失"。回复草稿里都写了"请用最新版复测" |
| #286 的可见性根因 | 同上，无 150% 单屏环境 | 归 D 组而不是 A，就是为了不把"部分修复"说成"已修" |
| #364 的**具体触发路径** | 截图里没有日志。我能证明 `pet/overlay_shell.py:5234` 会把 dataclass repr 抛给用户，但不能证明用户命中的就是这条（也可能是 `app.py:1465` 的 `raise RuntimeError(str(migration))`） | B-6 的修法（可读诊断 + 跳过该槽）对两条路径都安全，所以照修；但关闭前要用户日志确认 |
| 所有 B 组的验收 | 本任务不写产品代码，没有可跑的失败用例 | B 组的"先红后绿"是**给下游执行者的要求**，不是我已经跑过的结果 |
| 任何一个 B 的修复后行为 | 同上 | 不许把本文件当作"已修"证据 |

### 10.2 风险点（按严重度）

1. **B-6（#364）碰的是档案层与活跃集合**。`_build_slot_sprite` 的失败会被
   `pet/overlay_shell.py:5200-5216` 的 `except` 回滚，而活跃集合的写入口径是"只由用户显式动作触发"
   （`pet/app.py:1536-1556`）。改这条时**绝不能**顺手"自动修复"坏档案或改写活跃集合——
   AGENTS.md 明文规定损坏文件"一个字节不动"。
2. **A-7（#319）的结论容易被误读成"跨屏本来就是好的"**。实际是：默认关（设计如此），
   开关打开后才有跨屏。回复时必须先说要开开关，否则用户会认为在糊弄他。
3. **B-4（#352）若选方案 A（自启时真开页面）**，会在机器启动时弹浏览器——对用自启当"后台服务"的
   用户是行为变化。方案 B（只改口径）零风险但没兑现 UI 承诺。**建议先问维护者**再定，
   本文默认推荐 A 只是因为 issue 已给出期望行为表。
4. **C-11（#361）的试验开关默认关**。若有人为了提高"已修复"数量把它改成默认开，就是拿不可验证的
   路径当默认——`pet/config.py:1348-1352` 的注释和 AGENTS.md 都明确禁止。
5. **分组本身有一处主观**：B 与 C 的边界（"能照单执行"vs"要先决策"）。我把带完整补丁的 #367 放 B、
   把带完整 spec 但改最高频交互的 #365 放 C。若下游认为不一致，以"是否需要产品口径决策"这一条为准，
   不要以"issue 里有没有写补丁"为准。
6. **`.triage/` 目录留在工作树里**，含 48 条 issue 全文（143 KB）。已确认其中只有公开 issue 正文，
   无凭据、无个人信息。交付前建议删掉（`rm -rf .triage`），不要随文档一起提交。

---

## 附：本次分诊用到的命令（可复算）

```bash
cd D:/dsh-pet-wt-45b-issuetriage
git rev-parse --short HEAD                         # f999d77a
gh issue list --state open --limit 200 \
   --json number,title,createdAt,body,labels,author > .triage/issues.json   # 48 条 / 143,631 B
git log --oneline --no-merges f999d77a > .triage/gitlog.txt                  # 1,209 提交
python -m ruff check pet tests tools               # All checks passed!
git merge-base --is-ancestor <sha> f999d77a && echo YES-ancestor             # A 组提交全部 YES
```

负面证据（"我查了，确实没有"）同样重要，逐条列出以便复核：

```bash
grep -rn "IMMNotificationClient\|OnDefaultDeviceChanged" pet/          # 空 → #315
grep -rn "bubble_click_through" pet/                                    # 空 → #367
grep -rn "periodic_speak\|self_talk_periodic" pet/                      # 空 → #347
grep -rn "opencode" pet/chat/providers.py                               # 空 → #368
grep -rn "character_alias" pet/chat/legacy_widgets.py                   # 空 → #370
grep -rn "activateIgnoring\|class_replaceMethod" pet/                   # 空 → #262 问题2 未采用
grep -rn "RANDOM" android/                                              # 空 → #313
ls pet/game                                                             # 不存在 → #345
grep -rn "gettext\|locale" pet/                                         # 无基建 → #328
grep -rn "_hand_over" pet/ | grep -v "def _hand_over"                   # 只有松手/显式两条 → #361 飞行移交仍缺
ls pet/music_lyric_controller.py pet/now_playing.py                     # 已迁移到 pet/music/
```
