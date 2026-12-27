# 素材包下载落地目录：把「装到哪」写在下载按钮旁边

> **基线**：`f999d77a`（本地 main）＋ 树上未提交的 4.5 收口工作（本树不是 git 仓库，
> 行数由与 `D:/dsh-pet-wt-main` 同名文件的 `diff -u` 得出）
> **工作树**：`D:/dsh-pet-wt-pipe`　**日期**：2026-10-30　**分支**：无（改动留在工作树未提交）
> **范围**：2 个实现/测试文件（`pet/character_packs_page.py` +15/−1（净 +14，1485→1499 行）、
> `tests/test_pack_location.py` +109/−0（442→551 行））＋ 本报告 ＋ `docs/INDEX.md` 一行
> **关联**：[`PR-REPORT-45B-packloc-2026-10-25.md`](PR-REPORT-45B-packloc-2026-10-25.md)
> （写入根从用户数据目录改到程序目录的那一批；本批是它的收尾）

## 〇、结论先说（先读这段，再看证据）

用户反馈原话：「有用户反馈设置页面里下载素材包默认下载到 c 盘而不是桌宠那个安装包里」。

**这个反馈指向的目录判定，在本次动手前就已经改对了**：`pack_runtime.characters_root()`
现在优先「程序所在目录下的 `characters/`」，用户数据目录（`%APPDATA%\…`，在 C 盘）
只在程序目录**真写不进去**时回落。本机实测两条硬证据（命令与原文见 §五）：

- 源码树里 `characters_root()` = `D:\dsh-pet-wt-pipe\characters`，来源 `program`；
- 用户机器上那 1.5 GB 素材在 `%APPDATA%\dsh-pet-standalone-webm-chat\characters\shenshen`，
  **文件时间全是 2026-10-20 16:50–19:31**，而改根的那批是 2026-10-25/26、部署的 exe
  是 2026-10-26 04:21、程序旁边的 `D:\dsh-pet\characters` 是 2026-10-29 14:37 才被
  写入根探针建出来的——**C 盘那份是改根之前留下的残料，不是新下载还落在 C 盘**。

**本批补的是这条反馈里真正还没修的那一半：页面上不写它会下到哪。** 当时「装到哪」
那句话只出现在「暂无已安装的角色包」空态里；已经装了素材的老用户（正是提这条反馈
的人）打开「设置 → 桌宠 → 角色与素材」只看得到一排下载按钮，几个 GB 落到哪全靠猜；
装在 `Program Files` 下（程序目录写不进去 → 回落用户数据目录 = C 盘）的人更要在下完
1.4 GB 之后才发现素材进了 C 盘。现在「可下载」区块在每个渲染分支都先写一行
「装到哪 → <真实路径>（就在桌宠程序所在目录）」，回落时写
「<真实路径>（用户数据目录：程序所在目录写不进去，已自动回落）」。

## 一、核心特性

| # | 能力 | 说明 |
|---|---|---|
| 1 | 落地目录可见 | 「可下载」区块的三个渲染分支（清单到手 / 清单为空 / 清单拉不到）都以「装到哪」开头或紧跟状态行，文案取自 `install_location_hint()`——单一真相，不在页面上另算一遍根 |
| 2 | 回落原因同屏 | 程序目录写不进去时，用户看到的是 C 盘路径 **＋**「已自动回落」的理由，而不是一个没有解释的 C 盘路径 |
| 3 | 位置不变量不变 | 落地目录本身一行没改：仍然是 `characters_root()/id/folder_name()`（下载根只有一个，见 §三） |

**红线 / 不变量**：本批**不改变任何写入位置**、不新增配置键、不迁移/删除任何用户文件。
「素材落在哪」仍由 `pack_runtime.characters_root()` 一处决定（每进程缓存一次）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| [`pet/character_packs_page.py`](../pet/character_packs_page.py) | +15 / −1（净 +14） | 新增 `_DownloadSection._location_row()`（:1127-1140）：一条 `_InfoRow("装到哪", install_location_hint())`，文案与回落原因都复用既有函数（:331-348），不新算根、不新增文案源。三处渲染分支各接一次：清单为空（:1152-1156）、清单到手（:1227 `[self._location_row(), *rows]`）、清单拉不到（:1239-1243，紧跟「暂时拉不到素材清单」之后） |

为什么落在 `_DownloadSection` 而不是别处：落地目录的判定（`characters_root()`）与下载
按钮在同一个类里，三个分支都从这里出内容；写在这一层才能保证「任何一次出现下载按钮，
同一屏都有落点」，也不会去动 `pet/modern_settings_dialog.py`（该文件行预算余量只有
3 行，本批**一行未动**）。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| [`tests/test_pack_location.py`](../tests/test_pack_location.py) | +109 / −0 | 3 条新用例（见 §六）：程序目录可写时落地目录写在按钮**之前**；程序目录不可写时写清 C 盘路径 + 「回落」；清单拉不到时同样写（那一刻用户走的是「从本地文件安装」）。**既有断言 0 处改写**（本批新增行里没有删除行） |

### 未改动（明确不做的）

| 文件 | 为什么不动 |
|---|---|
| `pet/pack_download.py` | `download_part()` / `install_part()` 的落点完全由调用方传入的 `target_dir` 决定（:220-247、:1116-1147），半成品 `.part`、下载锁、解包暂存目录全都**就在 `target_dir` 里**——没有任何一条路径会自己去找临时目录/用户目录。默认目录不在这一层，改这里等于凭空造一个默认值 |
| `pet/character_pack.py` | 只做索引/manifest 解析与活动指针（`set_active` 写在包目录自己的 `active.json` 里），不参与选目录 |
| `pet/config.py` | 不新增偏好键（硬约束），也不需要新增读取逻辑：目录事实已由 `pack_runtime` + `catalog` 提供 |
| `pet/modern_settings_dialog.py` / `pet/app.py` / `pet/overlay_shell.py` | 行预算余量 3 / 23 / 0 行；本需求不需要它们（页面内容由 `character_packs_page.build_content` 提供） |
| `pet/animation_thumbnail.py`、`pet/updater.py` | 仍然各有一处系统临时目录（缩略图缓存 `%TEMP%\dsh-pet-thumbs`、安装包暂存 `%TEMP%\dsh-pet-updates`），与本反馈（素材落地）无关，且不在本批允许改动范围内，仅在 §七 登记 |

## 三、根因与事实（代码行号 + 现场证据）

### 3.1 现在「默认下载目录」是怎么算出来的

```
pet/character_packs_page.py:1168   target = characters_root() / pack.id / pack.folder_name()
pet/character_packs_page.py:1194   _BatchDownloader(pack, parts, target, ...)      # 一键下载全部
pet/character_packs_page.py:1215   _Downloader(part, target, ...)                 # 单个分件
pet/pack_download.py:233-236       final = target_dir / 文件名;partial = final + ".part"
pet/pack_download.py:1147          staging = target_dir / ".stage-<pid>-<archive>"
```

→ 下载、断点续传、解包暂存**全部落在同一个 `target_dir`**，没有任何一处再引入第二个目录。
`characters_root()` 是唯一的来源：

```
pet/pack_runtime.py:343-367  _resolve_root():
     1) PET_PACK_DIR 环境变量（覆盖即隔离，不探测）
     2) 程序所在目录 + /characters    ← _program_dir() = exe 目录（冻结）/ cwd（开发）
        并且 _writable_dir() 真建目录 + 真 open("xb") 写一个探针文件再删（:307-340）
     3) 上面真写不进去 → catalog.user_characters_dir()（= %APPDATA%\<变体>\characters，在 C 盘）
pet/pack_runtime.py:260      _ROOT_CACHE：判定每进程一次（缓存是契约：根漂移会把同一个角色拆到两处）
pet/pack_runtime.py:370-387  characters_root() / characters_root_source() = 唯一入口
```

### 3.2 「桌宠自己的目录」在这个项目里其实是两套

| | 写入根（素材装到哪） | 数据/配置目录 |
|---|---|---|
| 谁定义 | `pack_runtime.characters_root()`（:370） | `config._default_base()/APP_DIR_NAME`（config.py:611-637） |
| 位置 | `<exe 目录>/characters`（冻结）或 `<cwd>/characters`（开发）；`PET_PACK_DIR` 可覆盖 | Windows `%APPDATA%\<变体>`（Roaming）；macOS `~/Library/Application Support/…`；其它 `~/.config/…` |
| 优先级 | `PET_PACK_DIR` > 程序目录（写探针通过）> 用户数据目录（回落） | 无优先级，固定一处；只有 `--data-dir` 之类的显式入口会换 |
| 用来放 | 角色包素材（分件 zip、解包后的帧、音效、活动指针） | `config*.json`、实例锁、会话、审计、桥接 |

**读侧比写侧宽**：`pack_runtime.install_roots()`（:403-430）= `[写入根] + catalog.external_character_dirs()`
（exe 旁/cwd 的 `characters` → 变体数据目录 → 旧共享目录，按真实路径去重）。所以换根
不会让老素材消失——它仍被列出（徽标 `· 旧位置`）、仍能停用/安排删除。

### 3.3 C 盘那 1.5 GB 是什么时候来的（实测）

| 证据 | 值 |
|---|---|
| `%APPDATA%\dsh-pet-standalone-webm-chat\characters\shenshen\` 内文件时间 | 2026-10-20 16:50:37 – 19:31:51（分件 `.dl.lock`、`anim/`、`character.json`、`active.json`） |
| 该目录总大小 | `1.5G`（`du -sh`） |
| 改写入根的那批报告 | `docs/PR-REPORT-45B-packloc-2026-10-25.md`（2026-10-25/26） |
| 部署的 exe | `/d/dsh-pet/dsh-pet-standalone-webm-chat.exe`，mtime 2026-10-26 04:21 |
| 程序旁的写入根 | `D:\dsh-pet\characters` 存在、空，目录 mtime 2026-10-29 14:37（= 改根后写入根探针建出来的） |

→ **下载时间早于改根，C 盘那份是旧版本留下的**；改根后程序旁边已经长出 `characters/`，
新下载不会再去 C 盘（除非程序目录不可写，那时页面现在会当场说清，见 §一）。

### 3.4 旧文件怎么办（不破坏已有数据的方案，以及为什么不做自动迁移）

**采取的策略：不迁移、不复制、不删除，全部只读兼容 + 页面说清。** 具体落到四个既有机制：

1. 旧根在发现链里（`catalog.external_character_dirs()`），旧素材照常播放；
2. 设置页把旧根里的包照常列出，徽标 `· 旧位置`，并给出所在根的真实路径
   （`_is_old_place` :461、卡片说明 :1386-1389）；
3. 旧根的包仍能「停用」与「安排删除」，删除走既有的延迟删除契约（标记写在包外
   `<根>/<id>/.delete-requested/<版本>.json`，只有启动期 `pet/app.py` 那条唯一路径会 `rmtree`）；
4. 卡片上写着怎么合到一处：「想合并到一处，退出桌宠后把角色目录整个搬过去」。

**为什么不自动迁移**（这是本批明确裁决，不是遗漏）：

- 全仓只有**一条** `rmtree` 路径（启动期 `_cleanup_requested_pack_deletions`），自动搬 =
  复制 1.5 GB + 删源，必须接进这套延迟删除契约，而动 `pet/app.py` 不在本批允许文件内，
  且删除契约在 AGENTS 里是经过多轮盲审的敏感面（标记在包外、真实路径判边界、三态活动指针）；
- 跨卷移动不可原子：中途失败会留下「新处不完整 + 旧处已删」的最坏状态，正好违反
  「不破坏已有数据」；
- 现有页面已经写清「旧位置 / 仍会播放 / 新包会落到哪 / 怎么搬」，用户用资源管理器剪切
  一次即可，成本低于一个新事务机制的长期风险。

### 3.5 旧版本已下载到 C 盘的用户会看到什么（逐条）

| 用户动作 | 改前（本批之前） | 改后（本批） |
|---|---|---|
| 打开「角色与素材」 | 「已安装」列出该包，徽标 `● 当前使用 · 旧位置`，说明行给出 C 盘真实路径与「新装的包会落到 `<程序目录>/characters`」 | 同左，**不变** |
| 切到「可下载」准备更新/补件 | 只有一排按钮，**一个字都没写会下到哪** | 区块第一行「装到哪：角色素材会装到 `<真实路径>`（就在桌宠程序所在目录）…」 |
| 装在 `Program Files`（程序目录不可写） | 同上，无任何提示 → 下完才发现进了 C 盘 | 「装到哪：…（用户数据目录：程序所在目录写不进去，已自动回落）。」 |
| 断网 / 清单拉不到，走「从本地文件安装…」 | 只有入口，没有落点 | 「暂时拉不到素材清单」下面紧跟「装到哪」，**仍保留**「从本地文件安装…」 |
| 已有素材会不会被搬走 / 被删 | 不会 | **仍然不会**（本批没有迁移、没有删除、没有改写入位置） |

## 四、性能分析

**方法（可复现）**：`QT_QPA_PLATFORM=windows python .scratch/pack-download-dir/bench.py`
（脚本：[`.scratch/pack-download-dir/bench.py`](../.scratch/pack-download-dir/bench.py)）
**环境**：Windows 10/11 本机、Python 3.13（冻结包同为 cp313）、PySide6；
测量期间**同机另有一轮全量 pytest 在跑（CPU 争用）**——这一点决定了下面第 3 行的解释。

| 指标 | 实测（中位，**同一脚本跑 3 次**） | 归属 |
|---|---|---|
| `install_location_hint()`（根已缓存） | **5.5 / 5.5 / 5.8 µs**（n=2000） | 新增，每次渲染一次 |
| 一条 `_InfoRow("装到哪", …)` 构造 | **70.7 / 79.9 / 81.3 µs**（n=200） | 新增，每次渲染一次 |
| 首次 `sizeHint()`（720px 宽，含该行） | 长路径文案 **0.020 / 0.018 ms**；单字符文案 **0.018 / 0.020 ms**（n=120）→ 自动换行本身**落在噪声内（≤0.002 ms，两次方向还相反）** | 新增，换来行高 18–36px |
| 整块渲染 `_on_loaded`（3 包 × 3 分件 = 9 卡） | 改前 **21.05 / 21.13 / 21.67 ms**；成对差值中位 **−0.069 / +1.216 / +1.953 ms**，三次区间都是 **−10.6 … +22.5 ms**（n=40，逐轮交替取样） | 结论：**符号在三次运行里翻转**，说明差值被同机负载（另一轮全量 pytest）淹没，**量不出方向** |
| 渲染期间 `_writable_dir()`（真建目录 + 真写文件）调用次数 | 首次渲染 **0**、重铺一次后累计 **0**（3 次运行一致） | 既有（根判定缓存），本批不新增 |

**结论（逐条）**：

1. **稳态开销**：`tick` 路径零改动——本行只在「可下载」区块重铺时构造一次，动画/交互
   循环上没有任何新增工作。设置页稳态（区块不重建）为 **0**。
2. **新增路径的绝对成本与触发频率**：每次重铺 **≈ 5.5–5.8 µs + 70.7–81.3 µs ≈ 0.08–0.09 ms**
   （上表前两行是直接测量，跨运行稳定）。触发点共三处、都是低频事件：进入设置页一次、
   每次装完/取消安装后 `_rerender` 一次、清单拉取成功/失败各一次。按 9 卡的页面算，
   0.08–0.09 ms 相对 21.05–21.67 ms 的整块渲染 = **0.4%**；上表第 4 行的成对 A/B
   **三次都量不出来**（符号翻转、区间横跨 ±20 ms），所以本批不宣称任何加速或减速。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有**。`install_location_hint()` 只读
   `_ROOT_CACHE`（表内最后一行实测：两次渲染里 `_writable_dir()` 0 次 → 不建目录、不写探针）；
   文案是纯字符串拼接。不联网、不落盘、不起线程/定时器（`_DownloadSection` 的网络线程是
   既有的清单加载线程，本批没有增删）。
4. **内存与缓存**：每次重铺多 3 个 QWidget（1 行容器 + 标题/说明两个 QLabel，量级为几 KB），
   随旧 `SettingsSection` 一起 `deleteLater()` 释放；不新增任何进程级缓存或文件缓存。

## 五、实机运行记录

**本机真实环境**（不是 CI、不是 mock）。证据文件：
[`.scratch/pack-download-dir/evidence-2026-10-30.txt`](../.scratch/pack-download-dir/evidence-2026-10-30.txt)

### 5.1 前提的现场复现（用户机器上此刻到底是什么状态）

```
$ ls -la "$APPDATA/dsh-pet-standalone-webm-chat/characters/shenshen"
drwxr-xr-x 1 me 197609  0 Oct 20 19:31 .
drwxr-xr-x 1 me 197609  0 Oct 20 16:50 ..
drwxr-xr-x 1 me 197609  0 Oct 20 18:41 2.0.0-base-640x360
-rw-r--r-- 1 me 197609 29 Oct 20 19:31 active.json
drwxr-xr-x 1 me 197609  0 Oct 29 14:38 frameseq

$ du -sh "$APPDATA/dsh-pet-standalone-webm-chat/characters"
1.5G    C:\Users\me\AppData\Roaming/dsh-pet-standalone-webm-chat/characters

$ ls -la /d/dsh-pet/characters
drwxr-xr-x 1 me 197609 0 Oct 29 14:37 .
drwxr-xr-x 1 me 197609 0 Oct 26 04:21 ..

$ ls -la /d/dsh-pet/*.exe
-rwxr-xr-x 1 me 197609 22890026 Oct 26 04:21 /d/dsh-pet/dsh-pet-standalone-webm-chat.exe

$ QT_QPA_PLATFORM=offscreen python -c "from pet import pack_runtime; print(pack_runtime.characters_root(), pack_runtime.characters_root_source())"
D:\dsh-pet-wt-pipe\characters program
```

读法：素材在 C 盘（2026-10-20 下载）→ 改根那批 10-25/26 → 部署 exe 10-26 04:21 →
程序旁 `characters/` 10-29 14:37 才出现。**新下载已经落在程序旁边，C 盘是旧料。**

（附注：本工作树的 `characters` 是指向 `D:/dsh-pet-wt-main/characters` 的目录链接，
所以上面最后一行打印的是工作树路径；根判定来源仍是 `program`，判定逻辑与实机一致。
探针在这个链接目标里写过一次临时文件并**立即删除**，未改动任何项目文件。）

### 5.2 用户可见行为的确认（真机截图，`QT_QPA_PLATFORM=windows`）

截图脚本：[`.scratch/pack-download-dir/shot.py`](../.scratch/pack-download-dir/shot.py)
（offscreen 拿不到中文字体，按纪律用 windows 平台；截图前冲一遍 `DeferredDelete`，
否则 `_replace()` 里 `deleteLater()` 掉的旧外壳会和新区块叠在同一位置——那是截图假象）

| 图 | 内容 |
|---|---|
| [`shot-program-dir.png`](../.scratch/pack-download-dir/shot-program-dir.png) | 「可下载」→ **「装到哪 / 角色素材会装到 `D:\dsh-pet-wt-pipe\characters`（就在桌宠程序所在目录）；该目录写不进去时自动改用用户数据目录。」** → 「标清角色包 · 1.0.0 / 未安装 / 已装 0/1 个分件 · 共 1419 MB」→「一键下载全部（1419 MB）」→ 分件明细 → 「从本地文件安装…」。中文字形正常，路径**完整显示在按钮上方** |
| [`shot-fallback.png`](../.scratch/pack-download-dir/shot-fallback.png) | 同一页面在「程序目录不可写」时的样子：「装到哪 / 角色素材会装到 `C:\Users\me\AppData\Roaming\dsh-pet-standalone\characters`（用户数据目录：程序所在目录写不进去，已自动回落）。」 |

两种状态下截图都不是空白、无方块字、按钮仍可点（`一键下载全部（1419 MB）`、`分件明细（1 个）`、`从本地文件安装…` 都在）。

### 5.3 边界与失败路径（本该「说清楚」而不是沉默的）

- **离线（清单拉不到）**：`test_download_section_names_the_landing_dir_when_the_registry_is_down`
  断言那一刻「装到哪」仍在、且「从本地文件安装…」入口没被挤掉（离线用户走的正是这条路）；
- **回落（程序目录不可写）**：`test_download_section_explains_the_fallback_instead_of_staying_silent`
  用「`characters` 被文件占住」造出真实的探针失败，断言页面写的是用户数据目录 +「回落」；
- **程序目录可写**：`test_download_section_names_the_landing_dir_before_the_buttons` 断言路径
  出现在「一键下载全部」**之前**（下之前就该看见），而不是只在页面别处出现一次。

### 5.4 无法自动验证的能力（不许用沉默代替结论）

- **真机点一次下载 1.4 GB**：未做。原因：会真联网从 jsdelivr 拉完整分件、耗时与流量都属于
  用户级动作；落点已由「`target = characters_root()/id/folder`（:1168）+ `download_part`
  只写 `target_dir`（pack_download:233-236）」这条代码路径与 §六 的用例共同锁定，
  但**「下载完成的字节确实在程序旁边」这一步本机未跑**。
- **真机装在 `Program Files`**：本机部署在 `D:\dsh-pet`（非受保护目录），回落分支无法在真机
  上自然出现；证据来自 §5.2 的 windows 平台截图（用 `characters` 被文件占住造出探针失败）
  与 `tests/test_pack_location.py::test_dir_creatable_but_file_denied_falls_back`（在
  `_open_exclusive` 这个操作系统边界注入 `PermissionError`）。
- **用户确认**：无。本批没有真人反馈回归，只有上面的截图与用例。

## 六、测试与验证

先红后绿（红输出存档：[`.scratch/pack-download-dir/red-before-2026-10-30.txt`](../.scratch/pack-download-dir/red-before-2026-10-30.txt)，
绿输出：[`green-after-2026-10-30.txt`](../.scratch/pack-download-dir/green-after-2026-10-30.txt)）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_pack_location.py -k download_section
（改前，3 条全红）
E  AssertionError: 下载区必须写明会下到哪: ['可下载', '', '正在拉取角色包列表…', …,
   '一键下载全部（0 MB）', '分件明细（1 个）', …, '从本地文件安装…', '']
FAILED tests/test_pack_location.py::test_download_section_names_the_landing_dir_before_the_buttons
FAILED tests/test_pack_location.py::test_download_section_explains_the_fallback_instead_of_staying_silent
FAILED tests/test_pack_location.py::test_download_section_names_the_landing_dir_when_the_registry_is_down
3 failed, 21 deselected in 2.36s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_pack_location.py -k download_section
3 passed, 21 deselected in 1.78s
```

红输出里那份「整块渲染出来的全部文案」就是缺陷本身：**从区块标题到「从本地文件安装…」，
一个字节都没提素材会落在哪。**

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/character_packs_page.py tests/test_pack_location.py` | `All checks passed!` |
| 基线（改前） | 15 个相关测试文件 + `tests/test_architecture.py` | **407 passed in 204.67s** |
| 聚焦（改后） | `pytest -q tests/test_pack_location.py -k "download_section or location or landing or fallback or legacy"` | **24 passed in 2.31s** |
| 验收（改后） | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider <15 个相关测试文件> tests/test_architecture.py` | **410 passed in 198.51s**（exit 0；基线 407 + 本批新增 3 条），存档 [`acceptance-2026-10-30.txt`](../.scratch/pack-download-dir/acceptance-2026-10-30.txt)。15 个文件由 `rg -ln "pack_download\|character_pack" tests/` 取全：`test_pack_location` `test_character_packs_page` `test_character_packs_manage` `test_pack_download` `test_pack_e2e` `test_pack_in_use_guard` `test_character_pack` `test_catalog_pack_order` `test_settings_page_guide` `test_settings_pet_tabs` `test_feature_gate_guards` `test_assistant_namespace` `test_library_sourceless` `test_pack_sound_part` `test_architecture`（未抽样） |
| 报告纪律 | `pytest -q tests/test_pr_report_discipline.py` | **365 passed in 5.32s**（三个必备章节 + `docs/INDEX.md` 登记） |
| 全量 | 未跑 | 本树同时段另有一轮全量 pytest 在跑（CPU 争用会把已知 flake `test_fix_completed_queued_then_stop_still_keeps_the_supplement` 翻转），按派发要求不跑全量；受影响域已由上面 16 个文件覆盖 |

**既有断言改写**：**0 处**（`tests/test_pack_location.py` 本批只新增 109 行、删除 0 行（442→551））。

## 七、已知限制与后续（含本批扫出来但**没有**修的东西）

1. **补装/更新会把旧位置的包拆成两处（发现但未修，需要产品裁决）**：下载目标恒为写入根
   （:1168），而「已装了几个分件」的判定是**跨根并集**（`_installed_part_names_anywhere`
   :1282-1304）。于是「包在旧位置、缺一个分件」的用户点下载时，缺件会下到**新根**：
   同一角色的分件一半在 C 盘一半在程序旁，两个根的 `character.json` 各自只列自己那半。
   证据：`_installed_part_names_anywhere` 只并集「读」，写侧仍是单根。
   **为什么没修**：两种修法都超出本批授权——(a) 补装目标改成「这个包所在的根」= 又把
   1.4 GB 写回 C 盘，和用户反馈的方向相反；(b) 提供一键迁移 = 新事务机制（见 §3.4 的三条理由）。
   建议下一步：先做「迁移」再谈补装落点，或由主线裁决「宁可拆包也不写回 C 盘」。
2. **不做一键迁移**：理由见 §3.4（删除契约在 `pet/app.py`，不在本批允许文件内）。
3. **系统临时目录里仍有两处非素材文件**：`%TEMP%\dsh-pet-thumbs`（`pet/animation_thumbnail.py:32`，
   角色包预览缩略图缓存）、`%TEMP%\dsh-pet-updates`（`pet/updater.py:312`，安装包暂存）。
   都不是素材落点，且不在本批允许改动的文件范围内，**未动**；如用户抱怨「C 盘 Temp 有桌宠的
   大文件」，那是安装包暂存（可配置 `update_cache_dir(config_dir)`），另开批次。
4. **真机下载/Program Files 安装**：见 §5.4，未验。

## 八、风险与回滚

- **影响面**：纯展示层——「可下载」区块多一行文字，无写入位置、无配置键、无落盘状态、
  无迁移、无删除。
- **回滚**：删掉 `_location_row()` 与三处调用即可完全复原（无残留数据、无向后不兼容）；
  同时删掉 3 条用例。回滚不会让任何用户文件变动（本批从未写过用户目录）。
- **行预算**：`pet/app.py`、`pet/modern_settings_dialog.py`、`pet/overlay_shell.py`、
  `pet/chat/widgets.py` 四个骨架文件**一字未动**（`test_architecture.py` 的行预算用例在
  §六 验收里跑过）。
