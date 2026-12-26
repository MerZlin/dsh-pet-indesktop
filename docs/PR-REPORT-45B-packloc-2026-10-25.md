# 角色包安装根改到程序所在目录（写不进去才回落用户数据目录）

> **基线**：`f999d77a`（本地 main）　**工作树**：`D:/dsh-pet-wt-45b-packloc`
> **日期**：2026-10-25　**分支**：无（按要求改动留在工作树未提交）
> **范围**：5 个文件（实现 3 改、测试 1 新增、`.gitignore` 1 改）
> **关联**：素材市场二期与延迟删除契约见
> [`PR-REPORT-ASSET-MARKET2-ACTION-SOUND-2026-10-24.md`](PR-REPORT-ASSET-MARKET2-ACTION-SOUND-2026-10-24.md)

## 〇、修订一：旧位置的包**也列出来、也能删**（主线接管后改）

> **本节取代下面 §一 表格第 6 条与 §三「为什么列表只认写根」整段。** 读到任何地方与本节
> 冲突，以本节为准；下文保留原样是为了留下"第一轮为什么那样想"的记录。

第一轮的方案是「列表只认写根，旧位置另给一行说明」。主线验收时判定这是**回归**：本机
`%APPDATA%/dsh-pet-standalone-webm-chat/characters` 里实际躺着 **1.5 GB / 已装 shenshen**，
而 `D:/dsh-pet/characters` 根本不存在——按第一轮方案，升级后设置页会变成「暂无已安装的
角色包」，素材却仍在播放。用户只会认为素材丢了。**改写入根不能顺带让老素材消失。**

修订后的落地（4 处）：

| 位置 | 改动 |
|---|---|
| `pack_runtime.install_roots()`（新） | `[写入根] + catalog.external_character_dirs()`，按 `resolve()` 真实路径去重；`PET_PACK_DIR` 设了时**只返回那一个根**（覆盖即隔离，否则会把开发机上的真实素材卷进测试） |
| `pack_runtime.cleanup_requested(root=None)` | 不给 `root` 时**逐个根**跑同一套边界检查（`_cleanup_root`）；给了就仍是单根（既有测试与显式调用语义不变）。不这么改的话，旧根里的待删标记「设置页能安排、启动时没人清」，标记成黑洞 |
| `pack_runtime.list_requested(root=None)` | 同上（`_list_requested_in`），与清理**同一个根集合**——否则会出现"能安排但列表看不见"或反过来 |
| `character_packs_page.installed_packs(root=None)` | 不给 `root` 时扫**所有**根，每行带 `root` 字段，按真实路径去重（junction/短路径算一次）；`pending_deletions()` 同步逐根 |
| `character_packs_page._inside_characters_root()` | 删除准入从"在写根内"放宽成"在**任一**角色根内且正好两段"（`..`/junction/越界仍一律落空） |
| 卡片渲染 | 不在写根的包徽标追加 `· 旧位置`，并附一行说明（旧路径 / 仍会播放 / 仍能停用与删除 / 新包落到哪）。删掉了第一轮的 `legacy_material_dir()` 与 `_has_pack_material()`（它们的存在理由"列表不认旧根"已经消失） |

**机器判据**（`tests/test_pack_location.py`，18 条）：新增/改写 3 条——
`test_legacy_material_stays_listed_and_is_tagged`（旧根里的包必须出现且带 `root`，
同时写入根仍是程序目录）、`test_settings_page_marks_legacy_packs_and_names_the_real_root`、
`test_settings_page_keeps_both_places_visible_when_both_have_packs`（两处都有包时**恰好一个**
`· 旧位置` 徽标、两张卡都在）、`test_deferred_delete_also_cleans_the_old_place`
（旧根的包能安排删除 → 出现在待删列表 → `cleanup_requested()` 不带参数真的删掉）。

```
$ pytest tests/test_pack_location.py          → 18 passed
$ pytest tests/test_pack_in_use_guard.py tests/test_character_packs_manage.py \
         tests/test_character_pack.py tests/test_catalog_pack_order.py   → 94 passed
$ pytest tests/test_character_packs_page.py tests/test_pack_e2e.py       → 18 passed
$ ruff check pet tests tools                                            → All checks passed!
```

**修订后新增的风险**：`installed_packs()` 现在会 `glob` 每个外部根（本机 2 个真实存在的根），
设置页构建时多几次目录枚举；清理启动时多枚举同样的根。都是"每次启动/每次开设置页"的
固定成本，不在 tick 路径上。

## 〇之二、修订二：实机装好后抓到的三处（2026-10-26）

在部署包上真的点开「设置 → 桌宠 → 角色与素材」才看见的，全部属于**读侧没跟着多根走**：

| 现象（实机） | 根因 | 修法 |
|---|---|---|
| 同一张页面上方列出「106 段动画 · 约 1416 MB」，下方「可下载」却写「已装 **0/7** 个分件 · 一键下载全部（1419 MB）」 | `_installed_part_names(target)` 只查写入根 | 新增 `_installed_part_names_anywhere(target)`：同 `<id>/<版本>` 在**每个** `install_roots()` 里各查一次取名并集；批量下载与下载卡两处都改用它 |
| 「动作音效：还没有已安装的角色包」 | `action_sound_status()` 把 `characters_root()` 当参数传给 `installed_packs(base)`，等于强制单根 | `root is None` 时改调 `installed_packs()`（走全部根）；`root` 显式给了仍单根（测试与外部调用语义不变） |
| 启动日志一条 `WARNING 角色根解析失败，跳过待删清理: …\dsh-pet-standalone\characters` | `install_roots()` 带着发现链里**从没被创建过**的候选根，`resolve(strict=True)` 必然失败 | `_cleanup_root()` 先 `_lexists()`：根不存在 = 没有标记可清，静默返回；"路径在但解析不出来"才保留 warning |

**机器判据**（`tests/test_pack_location.py`，21 条）：新增 3 条——
`test_parts_installed_in_the_old_place_count_as_installed`、
`test_action_sound_status_sees_packs_in_the_old_place`、
`test_missing_optional_root_does_not_warn_at_startup`。前两条做过变异验证（把跨根并集
还原成单根 → `test_action_sound_status_sees_packs_in_the_old_place` 立刻变红）。

```
$ pytest tests/test_pack_location.py tests/test_character_packs_page.py \
         tests/test_pack_e2e.py tests/test_pack_in_use_guard.py   → 81 passed
$ ruff check pet tests tools                                     → All checks passed!
```

**实机复验**（部署版 `D:/dsh-pet`，「桌宠 → 角色与素材」页的无障碍树原文）：
徽标 `● 当前使用 · 旧位置`、说明行「这套在 `C:\Users\me\AppData\Roaming\dsh-pet-standalone-webm-chat\characters`，
是素材改到程序目录之前装的：仍会正常播放，也能在这里停用或安排删除。新装的包会落到
`D:\dsh-pet\characters`。」、「停用」按钮在。启动日志里那条 WARNING 已消失，
`素材加载完成：shenshen 106 段动画` 仍在。

## 一、核心特性

用户反馈：设置页下载素材包默认装到 `%APPDATA%/dsh-pet-standalone-webm-chat/characters/`（C 盘），
而桌宠本体装在 D 盘，用户期望素材跟程序放一起。

`pack_runtime.characters_root()` 就是「装到哪」的唯一来源（下载、本地安装、启用/停用、
删除判定、启动清理全都经它）。它原来只有两级：`PET_PACK_DIR` 覆盖 → 用户数据目录。
现在插了一级并加了**实测探针**：

| # | 能力 | 说明 |
|---|---|---|
| 1 | 冻结态安装根 = `<exe 目录>/characters` | 与发现链第一项同算法，装好即被 `catalog` 认 |
| 2 | 开发态安装根 = `<cwd>/characters` | 同上（发现链开发态也用 `Path.cwd()`） |
| 3 | 写不进去当场回落用户数据目录 | 真建目录 + 真写一个探针文件再删掉；`os.access` 在 Windows 上会谎报可写 |
| 4 | 一个进程只有一个根 | 判定结果按进程缓存，避免"先写程序目录、后写用户目录"把同一角色分裂到两个根 |
| 5 | 设置页文案如实说明装到哪 | 新增 `install_location_hint()`，程序目录/回落/环境变量三种来源各一句 |
| 6 | 旧位置的素材不被静默吞掉 | 列表只认写根（删除/启用都按写根判），另给一行「旧位置的素材」如实说明 + 搬移建议 |

**红线 / 不变量（逐条守住，均有测试或结构断言）**：

1. `PET_PACK_DIR` 仍是最高优先级，**且不触发探测**（覆盖说了算，不许顺带在程序目录建目录）；
2. 「下次启动删除」标记仍在包目录**之外**（`<根>/<id>/.delete-requested/<版本>.json`），
   唯一 `rmtree` 仍在 `pet/app.py::_cleanup_requested_pack_deletions` →
   `pack_runtime.cleanup_requested`；后者的 `resolve(strict=True)` 与根内包含校验**一字未改**
   （本次 diff 只动 `pack_runtime.py` 的 import 段与 `characters_root` 区段，见 §二）；
3. 发现链 `catalog.external_character_dirs()` 仍同时认 exe 旁、变体数据目录、旧目录三处，
   老用户已装在用户数据目录的素材**仍然被发现、被加载、被继续使用**（版本目录布局与
   `<id>/videos` 老布局都有测试）；
4. 写入只有一个根：`pack_runtime.characters_root()` 是唯一实现
   （`character_packs_page.characters_root()` 只是转发）。

## 二、修改文件说明

`git diff --numstat`（真实数字）：

```
2	0	.gitignore
6	4	pet/catalog.py
98	9	pet/character_packs_page.py
158	9	pet/pack_runtime.py
```

新增文件：`tests/test_pack_location.py`（359 行）。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/pack_runtime.py` | +158 / −9 | `characters_root()` 由"两级固定"改成"三级 + 探测"：新增 `_root_key()`（便宜缓存键）、`_program_dir()`（冻结态 exe 旁 / 开发态 cwd）、`_writable_dir()`（真建目录 + 真写探针文件）、`_open_exclusive()`（探针的 OS 边界，供测试注入权限拒绝）、`_resolve_root()`（每进程判定一次 + 有界缓存）、`characters_root_source()`（`env`/`program`/`fallback`）、`reset_characters_root_cache()`（测试用）。删除原来的"环境变量 → 用户数据目录"两行实现。 |
| `pet/character_packs_page.py` | +98 / −9 | `characters_root()` 只改文档（历史三段决策写清楚）；新增 `install_location_hint()`（三种来源各一句真实路径文案）、`_has_pack_material()`、`legacy_material_dir()`（旧位置还有没有素材，只读不写）；`_installed_section()` 的"暂无已安装"文案由写死的"会装到用户数据目录"改为 `install_location_hint()`，并在两个分支都追加一行「旧位置的素材」提示。 |
| `pet/catalog.py` | +6 / −4 | 只改文档：`user_characters_dir()` 从"安装/下载的唯一写入位置"改为"写不进去时的回落位置"；`external_character_dirs()` 第一项注明"也是安装根的首选位置"。**代码零改动**（发现链本来就认 exe 旁/cwd，这次只是让写入真的落到那里）。 |
| `.gitignore` | +2 / −0 | 新增 `/characters/`：开发态安装根 = `<cwd>/characters`，从仓库根跑一次就会落一个素材目录（GB 级）。机器判据：本次聚焦测试跑完确实在 `<repo>/characters/` 建出了这个空目录（探针建目录、探针文件已删），不忽略就有被误提交的风险。 |

### 测试

| 文件 | 行数 | 覆盖 |
|---|---|---|
| `tests/test_pack_location.py` | 359（新） | 17 条：冻结态程序目录优先 / 开发态 cwd / `PermissionError` 回落 / 真 OS 失败（位置被同名文件占住）回落 / 目录可建但探针文件被拒回落 / 探针不许退回 `mkstemp` 且重试有界 / 三条发现链用例（装程序旁、装用户目录、老用户 APPDATA 版本包与 `<id>/videos` 老布局）/ 旧位置只提示不列 / 文案含真实路径（程序目录态与回落态，两个 UI 分支各一条真渲染）/ 延迟删除跟随新根 / `PET_PACK_DIR` 仍最高且不探测 / 同进程根不漂 |

### 未改动（故意没动）

- `pet/pack_runtime.py::cleanup_requested` / `request_dir` / `request_path` / `active_state`：
  删除契约的区域，本次一行未碰（diff hunk 只在 60–352 行的 import 与 `characters_root` 段）。
- `pet/pack_download.py`：所有写盘目标都由 `characters_root()` 传进去，无需改。
- `docs/INDEX.md`：按要求由主线统一登记（见 §七，需主线补一行，否则
  `tests/test_pr_report_discipline.py` 的"报告必须在 INDEX 登记"一条会红）。

## 三、实现要点

**为什么探测必须真写。** `os.access(path, os.W_OK)` 在 Windows 上走 `_waccess`，只看文件的
"只读"属性；对 `Program Files` 这类 ACL 保护目录会返回 True。用它判定等于"先承诺能装，
等用户下了几个 GB 再在解包时炸"。所以判定 = `mkdir(parents=True, exist_ok=True)` +
`open(probe, "xb")` + `unlink(probe)`。

**踩到的真坑（本机实测）：`tempfile.mkstemp` 会卡死。** 第一版探针用
`tempfile.mkstemp(prefix=..., dir=str(path))`。在真实 ACL 拒绝写入的目录上它**不返回**：
`mkstemp` 把 `PermissionError` 当成"文件名撞车"，再调同样会谎报的 `os.access(W_OK)` 判断后
`continue`，而 Windows 的 `os.TMP_MAX` 是 `2**31-1` —— 目录建得成、文件写不进时它会一直转。
实测原始证据：

```
$ timeout 30 python -u /tmp/t1.py           # 目录已被 icacls /deny USER:(W)
exists True
mkdir ok 0.37 ms
exit=124                                     # mkstemp 30s 未返回，被 timeout 杀掉
```

后果是**桌宠启动卡死**（`app.main` 启动早期就会调 `characters_root()`）。改法：自己 `open("xb")`，
只对"文件名撞车"（`FileExistsError`）重试，且上限 `_PROBE_ATTEMPTS = 3`；
`tests/test_pack_location.py::test_probe_does_not_use_mkstemp_and_retries_are_bounded`
用 AST 扫 `_writable_dir` 不许出现 `mkstemp` 调用、模块不许 import `tempfile`，防止回退。

**为什么按进程缓存。** 判定若在运行中漂移（先写程序目录、后写用户目录），同一个角色就会
分裂到两个根：清点看一边、删除判定看一边、发现链各认一边。所以一个进程只判一次，
键是 `(PET_PACK_DIR, 是否冻结, exe 原串 / os.getcwd())` —— 覆盖判定用到的全部输入，
但读键不做 `resolve()`（那是 syscall）。缓存有界（16 条，超了清空），测试换环境自然重判。

**为什么探针名带 pid + 自增序号。** 主程序与设置进程会同时启动、同时判定；共用一个探针
文件名时，后到的一方可看到对方刚建的探针（`O_EXCL` 撞名），把"能写"误判成"不能写"，
于是两个进程各装一个根。

**为什么列表只认写根、旧位置只提示。** 删除动作的标记路径与清理范围都绑在一个根上
（`cleanup_requested` 只扫 `characters_root()`，且其边界校验按要求一字不改）。如果旧位置
的包也进列表，用户会对它们点"删除"——`delete_refusal` 会以"不是角色包目录"拒绝（误导），
或者更糟：标记写进旧根、清理永远不扫那里。所以：旧位置不列、不给删除入口，另起一行如实
说明"它们仍会正常播放、想在这里管理就把整个角色目录搬过去"。

**备选方案与取舍**：① 首次启动把用户数据目录的素材整体迁移到程序目录 —— 拒绝：GB 级移动、
中途失败会同时坏两处，且用户可能有多个变体共用旧目录；② 继续固定用户数据目录、只在设置页
写清路径 —— 拒绝：没解决用户的实际诉求（素材堆在 C 盘）；③ 用 `os.access` 判定 —— 拒绝，
见上。

## 四、性能分析

**方法（可复现）**：本机 Windows（Python 3.13.5 / PySide6 版本同项目依赖），
脚本临时放在 `%TEMP%/packloc_probe.py`（一次性探针，未入库），核心命令：

```
cd D:/dsh-pet-wt-45b-packloc && python -u %TEMP%/packloc_probe.py
```

其中计时用 `time.perf_counter()`，每组取 3 次 `min`（每次 n 轮）。

| 指标 | 实测 | 归属 |
|---|---|---|
| `_writable_dir()`（建目录 + 建探针 + 删探针） | **762.7 µs/次**（n=100×3） | 新增，**每进程一次** |
| `characters_root()` 命中缓存 | **1194 ns/次**（n=20000×3） | 稳态热路径 |
| 旧实现（每次解析用户数据目录） | **12996 ns/次**（n=20000×3） | 被替换 |
| `legacy_material_dir()`（设置页每次构建） | **1482.5 µs/次**（n=20） | 新增，仅设置页构建时一次 |

**逐条回答模板要求**：

1. **稳态开销**：`characters_root()` 从 12.99 µs 降到 1.19 µs（−90.8%，约 10.9×）。
   原因是旧实现每次都跑一遍 `_data_character_dirs()`（平台分支 + `os.environ` +
   `Path` 拼装），新实现是一次 `os.environ.get` + 一次 `dict.get`。
2. **新增路径的绝对成本与触发频率**：探针 **762.7 µs**，频率 = **每进程一次**
   （主进程启动时 `_cleanup_requested_pack_deletions` 会先摸一次 `characters_root()`；
   设置进程另算一次）。即启动路径新增 ≈0.76 ms 一次性成本（其中大头是 Windows 上
   建/删文件的文件系统与杀软扫描，不是解析）。`legacy_material_dir()` 1.48 ms，
   频率 = 每次构建「已安装的角色包」区块一次（用户点开设置页才会发生）。
3. **有没有新增系统调用 / 网络 / 磁盘 / 线程**：新增系统调用 **4 个，每进程一次**
   （`mkdir`（已存在时立即失败返回）、`open(O_CREAT|O_EXCL)`、`close`、`unlink`）；
   新增磁盘**写** 1 个探针文件（0 字节，随即删除），新增磁盘**读** 0；网络 0；
   线程 0。稳态每调用新增系统调用 **0**。
   反向变化：`legacy_material_dir()` 会 `stat` 最多 3 个外部根、对存在的非写根做一次
   `iterdir` + 每个子目录一次 `iterdir`（找 `character.json`）——这是设置页构建期成本，
   量级见上（1.48 ms）。
4. **内存与缓存**：新增一个模块级 `dict`，每条 = 1 个 3 元组 + 1 个 `(Path, str)`；
   有界 16 条（超了清空）。产品里实际只有 1 条。无其他驻留状态。
5. **触发频率总结**：探针 —— 启动一次；缓存命中 —— 每次问根（下载/安装/启用/删除/列表，
   量级是"用户操作一次问几次到几十次"）；旧位置扫描 —— 开设置页一次。

**设置页构建的影响**：`legacy_material_dir()` 只在"存在非写根"时才走目录枚举；本机
APPDATA 里有角色目录时实测 1.48 ms，与页面已有的一次 `installed_packs()`（读每个
`character.json`）同量级或更小，用户不可感知——但这是**数字**，不是形容词。

## 五、实机运行记录

**本机**：Windows 11、Python 3.13.5、桌宠运行在 D 盘工作树（`D:/dsh-pet-wt-45b-packloc`），
`%APPDATA%` 在 C 盘（与用户反馈的环境同形）。下列全部是真实执行，无 mock。

### 5.1 真 ACL 拒绝写：探针必须当场报"不可写"（不是靠 mock）

```
$ icacls D:\tmp-packloc-probe\readonly-dir /deny %USERNAME%:(W)
$ python -u %TEMP%/packloc_probe.py
=== 1. 真 ACL 拒绝写：_writable_dir 必须报 False ===
icacls deny rc = 0
deny 前可写=True / deny 后可写=False / 直接写文件 -> PermissionError: Permission denied
撤 deny rc=0 / 恢复后可写=True
```

### 5.2 端到端：exe 目录被 ACL 拒绝写 → 安装根整体回落（无 mock）

```
$ python -u %TEMP%/packloc_probe2.py
ACL 拒绝写的 exe 目录 -> root = D:\tmp-packloc-probe2\appdata\dsh-pet-standalone\characters
source = fallback
== 用户数据目录 ? True
== exe 旁 characters 存在 ? False
撤 deny 后 root = D:\tmp-packloc-probe2\app\characters
撤 deny 后 source = program
cleaned: True
```

（同一进程里 `reset_characters_root_cache()` 模拟"下一个进程"：撤销 deny 后重判就回到
程序目录——顺带证明判定不吃过期答案。）

### 5.3 exe 在 D 盘、可写：装到程序旁，且发现链/激活/播放解析都认

```
$ python -u %TEMP%/packloc_probe.py
=== 2. 冻结态模拟（exe 在 D 盘）===
root = D:\tmp-packloc-probe\dsh-pet-app\characters | source = program
== exe 目录 + characters ? True | 目录存在? True
发现链 character_pack_dirs = ['1.0.0-base-640x360']
set_active = True
character_pack_active = True
resolve_character_video_dir = True
external_character_dirs = ['D:\\tmp-packloc-probe\\dsh-pet-app\\characters',
                           'D:\\tmp-packloc-probe\\appdata\\dsh-pet-standalone\\characters']
老目录 videos 布局仍可取用 = True
```

### 5.4 用户可见行为（设置页真渲染，offscreen Qt）

`test_pack_location.py::test_settings_page_shows_the_real_root_and_the_legacy_hint`
（空态分支）与 `::test_settings_page_legacy_hint_also_shows_when_packs_exist`
（写根里已有包的非空分支）都真的调 `page.build_content(None)` 并读 `QLabel.text()`：
断言页面上出现 `<exe 目录>/characters` 这个真实路径、「旧位置的素材」这一行，
以及写根里的包照常出卡片。

### 5.5 边界与失败路径（本该失败/本该换根的都验了）

- `characters` 位置被一个**同名文件**占住 → 回落用户数据目录（真 OS 失败，无 mock）；
- `mkdir` 抛 `PermissionError` → 回落（注入在 `Path.mkdir` 这一 OS 边界上）；
- `mkdir` 成功但**探针文件**被拒 → 回落（注入在 `_open_exclusive` 这个 OS 边界上）；
- `PET_PACK_DIR` 覆盖时**不探测**：断言 `<exe>/characters` 根本没被创建；
- 一个进程内判定不漂：第一次判定后把同一目录改成"不可写"，`characters_root()` 仍返回
  同一个根（不分裂）。

### 5.6 无法自动验证的能力（诚实边界）

- **真实 PyInstaller 冻结态未验**：本机没有跑一次 `scripts/build_onedir.ps1` 产物。
  冻结分支的判据（`sys.frozen` + `sys.executable` → `Path(sys.executable).resolve().parent`）
  与 `catalog.external_character_dirs()` 的开发态/冻结态分支是同一段代码，测试通过
  monkeypatch `sys.frozen`/`sys.executable` 走同一条路径；真 exe 旁的写权限表现
  （尤其装在某盘根目录、OneDrive 同步夹、只读 U 盘）**没有在真产物上验**。
- **杀软/企业策略拦截新建文件**的表现未验：探针若被安全软件拦下会判"不可写"→回落用户
  目录（保守方向），但本机没复现出这种拦截。
- **macOS / Linux 未验**：本机是 Windows；非 Windows 分支（`XDG_CONFIG_HOME` /
  `Path.home()`）由既有发现链逻辑承担，本次未实测。
- **升级场景未验**：没有真机走一次"旧版本装过素材 → 换新版本 → 看设置页"的升级流程；
  §七 的行为是由代码路径 + 单元测试推出来的结论，不是实测截图。

## 六、测试与验证

先红后绿（真实命令与输出摘要）：

| 阶段 | 命令 | 结果 |
|---|---|---|
| 红（产品代码未动，新测试先落地） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_pack_location.py -p no:cacheprovider -q` | **12 errors**，主因 `AttributeError: module 'pet.pack_runtime' has no attribute 'reset_characters_root_cache'`（新增 API 不存在） |
| 绿（实现 `characters_root` 新判定后） | 同一条命令 | 12 passed → 追加用例后 13 / 15 / 16 / **17 passed** |
| 聚焦（素材/角色包/架构/相关族，15 个文件） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_pack_location.py tests/test_pack_download.py tests/test_pack_e2e.py tests/test_pack_in_use_guard.py tests/test_pack_sound_part.py tests/test_character_pack.py tests/test_character_packs_manage.py tests/test_character_packs_page.py tests/test_architecture.py tests/test_catalog_pack_order.py tests/test_library_sourceless.py tests/test_assistant_guards.py tests/test_assistant_namespace.py tests/test_click_talk_dialog.py tests/test_chat_roleplay.py -p no:cacheprovider -q` | **332 passed in 122.98s** |
| ruff | `python -m ruff check pet tests tools` | **All checks passed!** |
| 全量 pytest | 未跑（按任务约束：只跑聚焦） | — |

**新测试里值得单独点出的一条**（本轮实机发现后才补的）：
`test_probe_does_not_use_mkstemp_and_retries_are_bounded`，它把 §三 那个"`mkstemp`
在 ACL 拒绝写入的目录上无限重试"的坑钉成结构断言（AST 里不许有 `mkstemp` 调用、模块不许
import `tempfile`、`_PROBE_ATTEMPTS` 有界）。

## 七、行为变化：新用户 / 老用户 / 文案

**新用户（首次装素材包）**：装到**桌宠程序所在目录的 `characters/`**（冻结态
`<exe 目录>/characters`，例如 `D:\dsh-pet\characters\`）。若桌宠装在 `Program Files`
这类非管理员写不进去的位置，当场回落到 `%APPDATA%/dsh-pet-standalone-<变体>/characters/`
——降级行为与今天完全一致，不会出现"装到一半失败"。桌面/开始菜单快捷方式启动还是直接双击
exe 启动，落点都一样（冻结态不看 cwd）。

**老用户（素材已经装在用户数据目录）**：

- **能继续用、能继续播**：发现链 `external_character_dirs()` 仍认变体数据目录与旧目录，
  `character_pack_active()` / `resolve_character_video_dir()` / `list_available_characters()`
  都逐个根查，`active.json` 跟着包目录走。已激活的那套**不需要搬**，重启照旧生效
  （测试：`test_old_user_material_in_appdata_still_loads`、
  `test_old_user_appdata_videos_layout_still_loads`）。
- **设置页「已安装的角色包」列表里不再出现**：列表只扫写根（否则用户会对旧包点"删除"，
  而删除标记/清理只覆盖一个根 —— 见 §三）。为此设置页在旧位置还有素材时增加一行
  「旧位置的素材」：写明旧目录路径、"它们仍会正常播放、但不在上面的列表里"、以及
  "退出桌宠后把对应的角色目录整个搬过去即可"。
- **搬过去之后**：包目录里的 `active.json` 一起搬走，启用关系不变；搬完在设置页即可
  启用/停用/删除。

**文案改动（本次已一起改）**：

| 位置 | 原文案 | 现在 |
|---|---|---|
| 「已安装的角色包」空态（`character_packs_page.build_content`） | 「角色素材会装到**用户数据目录**；下面的「可下载」里可直接安装。」 | `install_location_hint()` + 「下面的「可下载」里可直接安装。」——程序目录态：「角色素材会装到 `<真实路径>`（就在桌宠程序所在目录）；该目录写不进去时自动改用用户数据目录。」回落态：「…（用户数据目录：程序所在目录写不进去，已自动回落）。」环境变量覆盖态：「…（这个位置由启动方式指定）。」 |
| 「已安装的角色包」两个分支 | 无 | 旧位置有素材时追加一行「旧位置的素材」：旧路径 + 仍会播放 + 搬移建议 |

文案不带环境变量名、不带 JSON 字段名（设置页文案纪律）。

## 八、已知限制、后续与风险

**必须在主线完成的事**：

- `docs/INDEX.md` 的「PR 报告存档」需要补一行登记（按要求本次不改 INDEX）。在补之前
  `tests/test_pr_report_discipline.py::test_report_is_registered_in_index[...45B-packloc...]`
  会红——这是本次唯一预期为红的门，原因是流程分工，不是缺陷。

**未验证（与 §5.6 一致）**：真 PyInstaller 产物；杀软/企业策略拦新建文件；macOS/Linux；
真实升级流程；只读介质与网络盘（UNC/OneDrive）上的探针耗时。

**风险点**：

1. **升级/卸载可能带走素材**：素材现在与程序同目录，若用户用"覆盖安装/整目录替换"的方式
   升级，`characters/` 可能被清掉。这是历史决策（固定用户数据目录）当初的理由之一，本次
   按用户诉求改回程序旁，**没有**做"升级保留"的机制。建议发布说明里写清，或后续在安装器
   里把 `characters/` 列为保留目录。
2. **首次启动会在程序目录建一个空 `characters/`**（探针的副作用，也是安装根）：便携版属
   预期行为，但对"程序目录必须干净"的用户是新出现的目录。
3. **程序目录在慢盘/网络盘时启动多一次写探测**：本机 0.76 ms；UNC 路径上可能到数十 ms
   （未实测）。若将来发现启动变慢，可把探测结果落盘缓存——但那样会引入"缓存说可写、实际
   不可写"的新失败面，本次**没做**。
4. **两处入口一致性**：`character_packs_page.characters_root()` 已转发，无第二份实现；
   但如果将来有人在别处直接拼 `user_characters_dir()` 写包，就会破坏"写入只有一个根"
   ——建议后续加一条 AST 守卫（本次未加，避免超出任务边界）。
5. **旧素材不列**是刻意的取舍：老用户可能觉得"我的包不见了"。缓解是 §七 的提示行；如果
   产品上希望旧包也能管理，需要把删除契约扩成多根（`cleanup_requested` 要扫多个根，
   而任务明确要求那段"一字不改"），属于后续独立改动。
6. `legacy_material_dir()` 每次设置页构建扫一次目录（本机 1.48 ms）；页面若被频繁重建
   （下载进度刷新会 `_refresh_installed()`）成本会重复——本机实测该量级仍是亚毫秒级到
   1.5 ms，未做缓存。若将来包数量变大导致页面卡顿，应缓存该扫描结果。

**回滚**：`pack_runtime.characters_root()` 撤回三级判定即恢复旧行为（用户数据目录）；
程序目录里已装的素材不会被删，会退化成"旧位置素材"（仍被发现链认、仍能播），
无数据损坏风险。`.gitignore` 与文案改动可一并 revert。
