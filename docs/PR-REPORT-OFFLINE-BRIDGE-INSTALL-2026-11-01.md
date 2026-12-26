# 消灭用户侧 npm/pnpm 下载链：DSH 桥接插件改成本地复制 + 校验（2026-11-01）

> **基线**：`f999d77a`（revert(assistant): 撤掉卡底三行交付语；工作树里另有未提交改动，见 §2 的归因说明）
> **分支**：`main`（本地工作树，未推送）　**日期**：2026-11-01
> **范围**：5 个实现文件（1 新增）、1 个构建脚本、3 个配置/清单文件、12 个测试文件（1 新增、1 删除）
> **关联**：`docs/ONEDIR_PACKAGING.md`（随包分发的第三方二进制）、
> `docs/HARNESS-WEB-TOKEN-EXPOSURE-2026-10-31.md`（dsh 子进程口径）、
> 上游契约：`@deepseek-ai/dsh-app-boot@0.1.5-rc.2` 的 `resolveBundleDir` / `loadProfileDirectory`

## 一、核心特性

**问题**：打开 DSH 联动时，桌宠要往 dsh 的 profile 里装一个桥接插件。旧实现是
`node <pnpm CLI> add <目录>`；pnpm 找不到时还会先 `npm install -g pnpm` 去 registry
下载。于是「用桌宠看 AI 在干什么」这件事，普通用户要先自备 Node + pnpm + 能连
registry——离线机器、被安全软件挡住的机器、只有 dsh 桌面端安装包的机器全都装不上，
失败时用户看到的是 pnpm 的 stderr 尾巴。

**根因（可验证）**：dsh 的 profile 加载器**根本不经过 pnpm**。`resolveBundleDir`
（`@deepseek-ai/dsh-app-boot`）以 profile 的 `package.json` 为锚点，按 Node 的
node_modules 查找顺序读 `<profile>/node_modules/<包名>/package.json`，再按它的
`dsh.bundle.patch` 挂补丁层；`dsh.profile.bundles` 只提供包名列表。没有 lockfile
要求。桥插件本身零运行时依赖（`integrations/dsh-pet-bridge` 只 import `node:`
内置模块），且随桌宠一起打包。

**做法**：安装退化成三步——把随包插件目录**复制**进 profile、在清单里登记依赖条目
与 bundles 层、装前装后各校验一遍（结构 + 可选摘要清单）。整个链路零子进程、
零网络、零 Node。卸载 = 删清单登记 + 删副本。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 无 Node / 无 pnpm / 无缓存 / 离线可装 | 安装路径里没有任何 `subprocess`/`socket` 调用；用例用替身把两者都设成「触发即失败」 |
| 2 | 完整性校验 | 结构（清单可解析、包名/版本、patch 目标不出目录、声明文件非空、零运行时依赖）+ 构建期 `bundle-digests.json` 摘要逐文件比对 |
| 3 | 原子半安装恢复 | 先复制到 `.dsh-pet-bridge-stage-*` 并复验，再两次 `os.replace` 换位；替换失败**回滚**旧副本；崩溃遗留的 stage/old 目录下次安装时清理，`old` 且目标缺失时先认领回来 |
| 4 | 幂等重试 | 内容一致时返回 `unchanged`，不动文件、不动清单、不产 `package.json.bak-*`；Windows 共享冲突退避重试 3 次 |
| 5 | 空格 / 中文路径 | 全程 `pathlib` + `shutil.copyfile`，不经 shell、不拼命令行；用例覆盖 `C 盘 磁盘/用户 数据`、`Program Files 安装目录/桌宠 内核`、profile 名 `网页 预设` |
| 6 | 只读失败说人话 | `PermissionError`/`EROFS`/`ENOSPC`/共享冲突各有一句可操作的中文，不含 traceback、异常类名与整条 stderr |
| 7 | 「DSH 正在跑，要重启」 | 装完探测本机 web 端口（3080 + launcher 避让端口）与桌面端进程；命中就在成功文案里明说，未命中也有固定的重启条件句 |
| 8 | 自检按**内容**判陈旧 | 装卸只发生在用户切换开关时，升级后同路径换内容必须靠摘要发现；`bridge_install_stale` / `refresh_stale_bridge_installs` 在启动路径静默刷新（只修不装） |
| 9 | 卸载零 Node | 先删清单登记、再删副本（顺序与安装相反，见 §3），返回 bool 与既有调用方兼容 |
| 10 | 不踩坏旧 pnpm 安装 | 旧安装留下的是指向程序目录的 junction：替换/卸载时**只摘重解析点**，绝不 `rmtree` 跟进链接目标（`_discard`）；用真 junction 的用例钉住 |

**红线 / 不变量**：

- 桥插件保持**零运行时依赖**（`dependencies`/`peerDependencies`/`optionalDependencies`
  必须为空）——离线安装不装依赖，声明了就装不上，所以构建门禁与运行期校验各有一道。
- profile 清单绝不允许出现「`dsh.profile.bundles` 里有一个解析不到的包」：装时先副本
  后清单，卸时先清单后副本（2026-09 事故同型）。
- 真实 `~/.dsh`、`%APPDATA%`、`HOME` 一个字节都不动（所有用例与实机脚本都在临时目录）。
- **不假装消除 dsh web 自己的下载链**：`npx @deepseek-ai/dsh` 首次拉包与 dsh 自举仍在
  （README 原文保留），本批只管桥插件那一条。
- 不重构桥接事件协议：`index.js`、`cordis.patch.yml`、`package.json` 的内容与形状一字未改。

## 二、修改文件说明

> **归因说明**：本工作树里另有多批未提交的改动（`pet/config.py`、`pet/features.py`、`README.md`、
> `AGENTS.md` 以及**多个 `tests/*.py`** 里都有与本批无关的 hunk），所以 `git diff --numstat`
> 的整文件数字不能单独归到本批（例：`tests/test_config_schema.py` 的 numstat 是 `17/1`，
> 本批只删了 1 行）。下表给的是**本批实际改动**（新增/删除文件给整数，改入既有文件的给逐处增删）。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/agent_link/bridge_install.py` | **新增 495 行** | 离线安装链本体：`locate_bundle` / `verify_bundle`（结构 + 摘要）/ `manifest_files` / `file_digests` / `inspect_install`（absent/current/outdated/stale/broken）/ `install`（复制→复验→两次原子换位→必要时回滚）/ `sweep`（stage 清理 + old 认领）/ `remove` / `has_install` / `human_os_error`（人话翻译）/ `_retry`（共享冲突退避）。刻意不含 Qt、不起子进程，可单独测 |
| `pet/agent_link/__init__.py` | **−652 / +369** | ① 删掉整条 pnpm 下载链：`_find_pnpm_cli`/`_npm_cli`/`_pnpm_cli`（含 `npm install -g pnpm`）/`_pnpm_command`/`_run_pnpm`/`_cmd_line_for`/`_PNPM_MISSING_HINT`/`_node_version*`/`pnpm_bin` 配置注入（−405 行）；② 删掉只为解释 pnpm 失败而存在的依赖体检族：`_path_spec_target`/`_suggest_path_replacement`/`_missing_dependency_specs`/`_dependency_spec_hint`/`_repair_missing_dependency_specs`/`_run_pnpm_repairing_specs` 等（−247 行）；③ 新增清单原子写（`_write_manifest_atomic`/`_backup_manifest`/`_set_plugin_record`/`_plugin_spec`/`_manifest_records_plugin`）与陈旧判定（`_staleness_reasons`、`_dsh_runtime_hint`）；④ `install_bridge`/`uninstall_bridge`/`bridge_install_stale`/`refresh_stale_bridge_installs`/`schedule_bridge_selfcheck`/`_install_effect_note` 全部改走本地复制链，文案写清「不需要 Node/pnpm/联网」与重启条件；⑤ `bundled_plugin_dir` 委托给新模块；⑥ `_link_check_started` → `_bridge_check_started`，线程名 `dsh-bridge-selfcheck` |
| `pet/config.py` | **−4** | 删 `pnpm_bin` 默认值与 reload 白名单条目（该键唯一消费者已被删除，留着就是死开关） |
| `pet/features.py` | **−7 / +4** | `agent_link` 的 `config_keys` 去掉 `pnpm_bin`；`needs_external_process` 由 `True`（注释：「装桥走 pnpm 子进程」）改为 `False`（本地复制不起子进程）；`system_tools`/`agent_link` 两处讲「pnpm_bin 与系统工具共用」的注释同步修正 |
| `pet/agent_link/module.toml` | **−3 / +3** | 同上：`config_keys` 去 `pnpm_bin`、`needs_external_process = false`、头注释重写（说明装桥为何不再需要外部进程） |
| `pet/system_tools/module.toml` | **−1** | 注释里「pnpm_bin 唯一归 agent_link」随该键一起删 |
| `scripts/fix_bridge_bundle.py` | **+51 / −2** | 新增第三道防线：`write_digest_manifest()` 给 dist 副本写 `bundle-digests.json` 并 import **运行时校验器** `bridge_install.verify_bundle` 复验——构建期与安装期共用一套判据，不许各写一份口径；dist 副本缺声明文件即构建失败 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_bridge_offline_install.py` | **新增 612 行 / 31 条** | 无 Node/无 pnpm/零子进程/零 socket、空格中文路径、幂等、半安装三种遗留、摘要不符/缺文件/patch 越界/清单损坏四种拒装、只读人话与回滚、重启提示（含探针口径与预算）、自检按内容刷新、卸载与卸载幂等、真 Node 只做隔离 import、仓库内插件自身可离线安装、旧 pnpm junction 的替换与卸载不踩目标 |
| `tests/test_agent_link_dep_specs.py` | **删除（526 行）** | 全部用例只测被删的 pnpm 入口发现、依赖体检与 pnpm 重试；替代覆盖见上一行与 `tests/test_agent_link.py::TestUninstallBridge` |
| `tests/test_agent_link.py` | **−137 / +185** | 删 `TestInstallErrorSummary`（只测 pnpm 输出摘要器，该函数随链删除）；`TestDshBridgeDiagnostics._installable` 改成造一个可离线安装的插件目录；`TestUninstallBridgeWithoutPnpm` → `TestUninstallBridge`（不再分「有/无 pnpm」两条路，新增「卸载零子进程」） |
| `tests/test_windows_node_env.py` | **−309** | 删 `TestConfiguredPnpmBin`（配置键已删）、`TestPnpmCliDiscovery`（发现器已删）与 4 条只测 pnpm 发现的 POSIX 用例；`node_runtime`（`augmented_path`/`global_node_modules_roots`）的覆盖原样保留 |
| `tests/test_fix_bridge_bundle.py` | **+52 / −2** | 造件形状升级为可被运行时校验器接受的桥插件；新增「摘要清单写出且能被 `verify_bundle` 复验」「缺声明文件 → 构建红」 |
| `tests/test_agent_settings_hot_reload.py` | **+7 / −7** | 出机边界替身从「pnpm 调用记录」改成「`subprocess.run/Popen` 记录」——现在任何子进程都是偏离 |
| `tests/test_background_service_gates.py` | **+9 / −9** | 外部改盘探针键 `pnpm_bin` → `foobar_title_format`（仍是设置页不拥有的自由字符串键） |
| `tests/test_settings_process_isolation.py` | **+4 / −4** | 探针键 → `idle_low_fps_threshold`（设置页不写入的浮点键；实测 `mem_skip_foreground` 会被设置页写回，故未采用） |
| `tests/test_config_schema.py` | **−1** | 白名单快照去掉 `pnpm_bin` |
| `tests/test_dsh_mid_attach_done.py` | **−2 / +2** | 自检入口改名 `schedule_bridge_selfcheck` |
| `tests/conftest.py` | **+7 / −7** | 全局隔离 fixture 改为拦 `_spawn_bridge_selfcheck`（拦的仍是「起真线程」这一步，自检逻辑照旧可测） |
| `docs/SETTINGS-CHANGE-GATES.md` | **+14** | 按门禁纪律为「删 1 个持久键」补 2026-11-01 变更记录（键集/设置页/迁移/依赖/用户可见变化/不做/TDD/回滚） |
| `AGENTS.md` / `README.md` | **+16 / −1、+3 / −1** | 写清这条链的不变量与顺序契约（AGENTS）；用户可见规则：装桥不需要 Node、且与 dsh web 自己的首次下载链分开说（README） |

### 未改动（故意）

- `integrations/dsh-pet-bridge/*`：插件源码、`package.json`、`cordis.patch.yml` 一个字节没改
  （事件协议不动；零依赖红线原来就成立）。
- `pet/harness_launcher.py`（dsh web 自己的启动与 `npx` 回退）、`docs/ONEDIR_PACKAGING.md`：
  那是 dsh **自身**的下载链，本批不碰也不假装消除。
- `.github/workflows/pr-test.yml`：桥插件门禁（`node --test` 9 个契约用例 + `verify_import.mjs`）
  已经在跑，不需要新增；新用例进的是 pytest 套件。

## 三、实现要点

**为什么是复制而不是链接**：Windows 上 `os.symlink` 要管理员或开发者模式；junction
只能靠 `cmd /c mklink /J`（又回到空格/中文路径的引号地狱，而这正是旧链栽过的地方）。
插件只有 3 个文件、55,880 字节，复制没有权限门槛、不起子进程，原子替换的语义和链接
一样清楚。清单里仍写 `link:<随包目录>` 作为**来源**（与旧 pnpm 产物逐字一致，兼容
用户自己跑 pnpm 的情形），所以「路径陈旧」仍然可读；但**副本内容**才是运行时事实，
自检因此按 `file_digests` 比较。

**两次 rename 的原子性**：`os.replace(stage, target)` 在目标非空目录上不能用，所以是
「target → `.dsh-pet-bridge-old-<rand>`」+「stage → target」两步。崩在两步之间时，正式
路径是**空的**（不是混的），下次安装先认领 old 再照常替换；第二步失败则立刻把 old
挪回 target——用例 `test_read_only_target_never_deletes_the_working_copy` 把
`os.replace` 打到抛 `PermissionError`，断言旧副本逐字节还在。

**装/卸顺序相反**：装 = 副本 → 清单（副本失败时清单绝不先改）；卸 = 清单 → 副本
（中途失败只留一个没人引用的目录，无害；反了就是 bundles 指向空目录，dsh 起不来）。

**清单原子 + 幂等**：`_write_manifest_atomic` 先写同目录临时文件再 `os.replace`；
`_set_plugin_record` 先比「依赖条目 + bundles 层是否已经等于目标状态」，等于就返回
`False` 不写盘——所以「切换开关」「启动自检」「重复点安装」都不会刷出 `package.json.bak-*`
（实机记录 §5 里只有首次安装产了一份）。

**别把 `_dsh_state_candidate_ports` 直接拿来探测**：它含桌面端的 19387。桌面端有更便宜
且更准的进程判定（`harness_launcher.desktop_process_running`），端口探测只留两个 web
端口，并给了总预算（见性能分析里的 1.5 s → 1.05 s）。

## 四、性能分析

**方法**：`python .scratch/offline-bridge/bench.py`（`.scratch/` 被仓库整目录忽略，脚本只留在本机工作树；复核时按本节表格的量法重写一个十行脚本即可，命令与样本量已在表中）　环境：Windows 11 / Python 3.13.7 / 本机 SSD，n=30~50，全部路径在临时目录。

| 指标 | 实测（中位 / 最小 / 最大） | 归属 |
|---|---|---|
| 冷装一次（复制 3 文件 + 复验 + 两次 rename） | **39.2 / 16.4 / 61.2 ms**（n=30） | 新增路径，用户手动点「开启联动」时一次 |
| 幂等重装一次（内容一致 → 不写盘） | **11.2 / 5.2 / 69.0 ms**（n=50） | 同上（重复点击 / 切换开关来回） |
| 启动自检单 profile（读清单 + 3 个 sha256） | **5.8 / 2.9 / 13.4 ms**（n=50） | 新增，每个进程启动一次 × profile 数 |
| `verify_bundle`（安装前那道门） | **2.3 / 1.3 / 4.9 ms**（n=50） | 新增，每次安装/自检 |
| `_dsh_runtime_hint()`（本机没有 dsh 在跑，端口不通但**不是**立刻被拒） | **1043.8 / 1027.8 / 1067.2 ms**（n=20） | 新增，只在用户手动安装成功后一次 |
| `_dsh_runtime_hint()` 未加预算时（三个候选端口） | **1553.3 / 1539.2 / 1561.8 ms**（n=20） | 对照：这就是加预算的理由 |
| 装进去的体积 | 55,880 字节 / 3 个文件 | — |
| 线程数 | 安装前后 1 → 1（Δ0） | 无新线程 |

**逐条回答**：

1. **稳态开销**：启动自检从「读一份 package.json + 比一次路径字符串」变成「+ 3 个
   文件的 sha256」——单 profile **5.8 ms**，且每个进程只跑一次、只在后台线程里跑
   （`_bridge_check_started` 门）。相对整个启动路径可忽略，但**不是零**，5 个 profile
   的机器约 29 ms，仍在后台线程。
2. **新增路径的绝对成本与触发频率**：冷装 39 ms、幂等 11 ms，都是用户点一次开关的一次性
   动作（对比旧链：`pnpm add` 起进程 + 解析本地目录，实测区间是秒级到 300 s 超时）。
   探测 1.05 s 只在**装成功且确有变化**时发生一次，界面不阻塞（安装本就在 daemon 线程）。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：磁盘 = 复制 3 个文件（56 KB）与一条
   清单写；系统调用 = 无子进程（用例用替身证明 0 次 `subprocess.run/Popen`）；网络 =
   无（离线用例把 `socket.socket`/`create_connection` 设成触发即失败）；线程 = 0 新增
   （线程数前后都是 1）；定时器 = 0 新增。唯一「网络味道」的是安装后的本机回环端口探测，
   不对外网。
4. **内存与缓存**：无缓存、无常驻对象；摘要只在校验的栈上算一遍就丢。装好的副本
   55,880 字节落在磁盘上（旧链的 `pnpm` 链接不占空间，但旧链本身要装 pnpm 全局包，
   实测量级是几十 MB）。

## 五、实机运行记录

**本机真实环境**：Windows 11 / Python 3.13.7 / Node v22.23.2 / dsh `@deepseek-ai/dsh@0.1.5-rc.2`
（`%APPDATA%\npm` 全局安装）。以下都是本机真实运行，不是 CI、不是 mock；除「复制到
临时目录」外不写任何用户目录。

### 5.1 端到端装卸（`DSH_HOME` 指到临时目录，PATH 清空 = 本机没有 node 的样子）

`PATH="" python .scratch/offline-bridge/e2e_run.py`（原始输出节选）：

```
DSH_HOME = C:\Users\me\AppData\Local\Temp\dsh-home-y7z3p7o4
PATH = (empty)

--- 1) 首次安装（无 node、PATH 清空）---
ok = True
message = 桥接插件已就绪（1 个 dsh 实例：web）；它随桌宠一起打包，安装只做本地复制与校验，
          不需要 Node、pnpm 或联网；重启 DSH 后插件才会加载（已开着的实例不会热载），
          之后在 DSH 里跑一轮对话或工具调用，桌宠才会收到事件；本次安装的 profile 目录是
          C:\Users\me\AppData\Local\Temp\dsh-home-y7z3p7o4，DSH 进程必须用同一个 DSH_HOME 启动才能加载它

--- 2) 落到 profile 的东西 ---
    node_modules\@dsh-pet\bridge\cordis.patch.yml 155
    node_modules\@dsh-pet\bridge\index.js 55226
    node_modules\@dsh-pet\bridge\package.json 499
    manifest: {'dependencies': {'@dsh-pet/bridge': 'link:D:\\dsh-pet-wt-main\\integrations\\dsh-pet-bridge'},
               'dsh': {'profile': {'bundles': ['@dsh-pet/bridge']}}}

--- 3) 幂等重装 ---
ok = True | index.js mtime unchanged = True
bak files = ['package.json.bak-20261101-091200']      ← 只有首次安装那一份

--- 4) 半安装恢复（残缺副本 + 残留暂存目录）---
stale = broken
ok = True | state = current
leftovers = []

--- 5) 损坏的随包插件（改一个字节）---
ok = False
message = 内置桥接插件不完整：文件与构建时的摘要不符：index.js（被改动或复制不完整）
          （多半被安全软件隔离或安装包不完整，重新安装桌宠可修复）

--- 6) 卸载 ---
uninstall = True
plugin dir exists = False
manifest: {'dependencies': {}, 'dsh': {'profile': {'bundles': []}}}
```

### 5.2 用 **dsh 自带的加载器**验证契约（最强证据：pnpm 真的不必要）

`python .scratch/offline-bridge/e2e_contract.py` —— 用已安装的
`@deepseek-ai/dsh-app-boot/lib/index.js`（dsh 自己的 `resolveBundleDir` /
`loadProfileDirectory`）去读一个临时 profile，装前/装后各一次：

```
=== A) 装之前（对照组）===
resolveBundleDir FAILED -> dsh: cannot resolve profile bundle "@dsh-pet/bridge" from the dsh
  installation or C:\Users\...\profiles\web; run 'dsh plugin --profile web install' if its depen...
loadProfileDirectory OK -> layers = [dsh-base, dsh-web-app]           ← 桥不在层里

install ok = True

=== B) 离线复制安装之后 ===
resolveBundleDir OK -> C:\Users\me\AppData\Local\Temp\dsh-contract-uo6ijexa\profiles\web\node_modules\@dsh-pet\bridge
loadProfileDirectory OK -> layers = [
  {name: "@deepseek-ai/dsh-base",     patches: 1},
  {name: "@deepseek-ai/dsh-web-app",  patches: 28},
  {name: "@dsh-pet/bridge", patches: 1,
   dir: ...\profiles\web\node_modules\@dsh-pet\bridge,
   patch: ...\profiles\web\node_modules\@dsh-pet\bridge\cordis.patch.yml},
]
```

即：**dsh 用自己的代码**，从一个只被本机复制进去的目录里解析到桥插件，并成功解析了它的
`cordis.patch.yml`（1 条 patch）。整个过程没有 pnpm、没有 lockfile 变更、没有网络。

### 5.2b 旧 pnpm 安装留下的 junction（真 mklink 建出来的）

`pytest tests/test_bridge_offline_install.py -k Junction` 在本机建**真 junction**
（`cmd /c mklink /J`，只在测试里用；产品代码不起子进程），两条：

- 替换：junction 指向「旧构建目录」→ `install_bridge` 判 `stale` → 装副本、把 junction
  退成 `.dsh-pet-bridge-old-*` 再**只摘重解析点**。断言：旧构建目录的文件逐名还在、
  目标位置是真目录且内容已换新、没有残留的 `old-*`。**真 red 过**：把 `_discard` 换成
  裸 `shutil.rmtree`（`ignore_errors=True`）后该用例红——`rmtree` 在 junction 上直接拒绝，
  于是退役链接留在 `node_modules` 里变成垃圾（见 §6 的 M4）。
- 卸载：junction 指向随包目录 → `uninstall_bridge` 只删链接，随包目录文件逐名还在。

### 5.3 真 Node 只做隔离 import（不出网）

`pytest tests/test_bridge_offline_install.py::TestRealNodeImport`：把真 `index.js`
用同一条离线链装进临时 profile，然后 `node -e "import(fileURL)"` 断言导出 `apply`、
且 stderr 不含 `ERR_MODULE_NOT_FOUND`（用例在本机跑到，非 skip）。

### 5.4 边界与失败路径（实机观察）

- 只读/权限失败：用例把 `_copy_files` 打成抛 `PermissionError`，文案是「没有写入权限
  （<目录>）。请用有写权限的账户运行桌宠……」——无 `Traceback`、无 `PermissionError`
  字样，且**目标目录一个字节没建**。
- 替换失败回滚：`os.replace` 在 stage→target 那一步抛错，旧副本逐字节还原
  （`test_read_only_target_never_deletes_the_working_copy`）。
- 损坏拒装：改一个字节即拒，profile 里连 `node_modules/@dsh-pet` 都不会创建。
- 「DSH 正在跑」提示：`test_probe_sees_a_running_web_service` 用替身把 3080 置为在线，
  文案出现「检测到 DSH 正在运行（端口 3080 有服务在听）」；本机真实状态下
  `_dsh_runtime_hint()` 返回空串（没有 dsh 在跑），文案仍含「重启 DSH 后插件才会加载」。

### 5.5 无法自动验证的部分（照实说）

- **真机「重启 dsh 后插件真的加载」**：需要真的起一个 dsh 实例并让它加载插件，
  本任务禁止真实部署与写真实 profile（`~/.dsh/profiles/*` 有真实用户数据），
  因此只做到「dsh 自己的加载器解析成功」（§5.2）。剩下的最后一跳（cordis 把层装进
  插件树、桥开始写 `dsh-{pid}.jsonl`）需要在验收机的隔离 `DSH_HOME` 里跑一次 dsh web。
- **Windows 只读目录的真实 ACL 现场**：本机没有现成的只读 profile 目录，权限分支是用
  「`_copy_files` 抛 `PermissionError`」模拟的（真实的 `EACCES` 与 `PermissionError` 在
  Python 层同一类）；`EROFS`/`ENOSPC` 分支只有单测覆盖，没有实机。
- **构建产物**：本批不跑 PyInstaller（主线稍后构建验收）。摘要清单的写入路径由
  `tests/test_fix_bridge_bundle.py` 在临时 dist 结构上验证，真实产物待构建确认。
- **未跑全量 pytest / 未跑 `python -m pet`**（CI 成本纪律与主线独占）。
- **打包版路径**：`bundled_plugin_dir()` 在 `sys._MEIPASS` 下的分支只在源码运行模式下
  实际走过；打包布局（`_internal/integrations/dsh-pet-bridge`）由 `build_onedir.ps1` 的
  `--add-data "integrations;integrations"` 与 `fix_bridge_bundle.py` 的产物定位保证，
  本次没有真实产物可验。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/agent_link/ pet/config.py pet/features.py scripts/fix_bridge_bundle.py tests/...`（逐文件） | 全部 `All checks passed!` |
| 新增矩阵 | `QT_QPA_PLATFORM=offscreen pytest -q tests/test_bridge_offline_install.py` | **先红**：`ImportError: cannot import name 'bridge_install'` → **后绿 29 passed** |
| 桥接安装/卸载族 | `pytest -q tests/test_agent_link.py` | **251 passed** |
| 相关族 | `pytest -q tests/test_agent_settings_hot_reload.py tests/test_feature_modules_gating.py tests/test_architecture.py tests/test_uninstall_cleanup.py` | **146 passed** |
| 功能门/清单/配置 | `pytest -q tests/test_feature_gate_guards.py tests/test_module_manifest.py tests/test_config_schema.py` | 278 passed + 2 failed（`pnpm_bin` 快照）→ 改快照后 **test_config_schema 74 passed** |
| 环境发现族 | `pytest -q tests/test_windows_node_env.py` | **21 passed**（删掉 pnpm 发现那两族之后） |
| 构建期摘要 | `pytest -q tests/test_fix_bridge_bundle.py` | **4 passed** |
| 启停/主动/设置隔离族 | `pytest -q tests/test_dsh_mid_attach_done.py tests/test_proactive.py tests/test_settings_process_isolation.py` | **140 passed** |
| 外部改盘/自检族 | `pytest -q tests/test_settings_process_isolation.py`、`tests/test_background_service_gates.py` | 39 passed（探针键调整前 1 红 → 调整后 3 passed 子集）/ **16 passed** |
| 全量 | — | **未跑**（任务约束；见 §5.5） |

**先红后绿**：新用例第一次跑是收集期 `ImportError`（`bridge_install` 还不存在）；
实现后 25 passed / 3 failed（`has_install` 缺、`_install_effect_note` 把「重启」交给探针、
patch 越界文案），逐条修完 **29 passed**；补上旧 pnpm junction 的两条后 **31 passed**。

**断言有效性（变异，真跑过）**：`python .scratch/offline-bridge/mutate.py` 逐条注入缺陷、
跑对应用例、再逐字节还原（md5 `cea82ad883c3f1448512b9ff534131a9` 前后一致）：

| 变异 | 注入 | 结果 |
|---|---|---|
| M1 | `install()` 里的 `sweep(profile_dir)` 换成 `pass` | **2 failed**（残留 stage/trash 两条用例） |
| M2 | `inspect_install` 不再比摘要（恒不判 `outdated`） | **1 failed**（升级同路径刷新） |
| M3 | 权限失败文案换成 `str(exc)` | **1 failed**（人话用例：出现 `PermissionError`） |
| M4 | `_discard` 换回裸 `_rmtree`（不区分链接） | **1 failed**（退役的 junction 留在 `node_modules` 里没被摘掉） |

## 七、已知限制与后续

1. **dsh web 自己的首次组件下载没消除**（`npx @deepseek-ai/dsh` / dsh 自举）：那是 dsh
   的安装器，不是我们注入的东西，README 原文保留并写清了两者的区别。
2. **`pnpm_bin` 配置键退役**：老用户的 `config.json` 里可能残留 `"pnpm_bin": "..."`。
   `Config` 对未知键的处理是「读进来但不认」，不会报错；下一次保存时按既有未知键策略
   保留在盘上（不做迁移删除，避免替用户删数据）。
3. **`tests/test_agent_link_dep_specs.py` 整份删除**：它覆盖的 `_path_spec_target` /
   `_suggest_path_replacement` / pnpm 重试全部随链删除；profile 里其它坏依赖的提示不再由
   我们给出（那已经是 dsh 自己的启动报错）。
4. **过期副本的判定粒度是「整套文件摘要」**：用户手动改过 profile 里的副本会被下一次
   自检覆盖回来（这是有意的——那是安装产物，不是用户配置）。
5. **起点/终态没有「多版本共存」概念**：两个不同版本桌宠同时跑（多开、不同安装目录）时，
   后装的那份赢，自检会来回刷。旧 pnpm `link:` 也是同样的「最后写者赢」，没有变差。

## 八、风险与回滚

- **影响面**：只有 DSH 联动这条链（安装/卸载/自检/文案）+ 构建期桥插件校验 + 一处配置键
  退役。桥接事件协议、`index.js`、`_poll`/状态机一行未改。
- **降级路径**：若用户机器上出现意外，`install_bridge` 的失败是**可读且不破坏现状**的
  （不写清单、不回滚已成功项、保留旧副本）；用户仍可自己 `pnpm add` 安装——我们写进清单
  的 `link:<随包目录>` 规格与 pnpm 语义兼容。
- **回滚**：`git revert` 本批即回到 pnpm 链；残留状态只有 profile 里的
  `node_modules/@dsh-pet/bridge` 副本（pnpm 版会把它换成链接，不影响加载）与
  `package.json.bak-*` 备份（既有 `keep 5` 清理逻辑会自然收口）。**没有**新增持久配置键，
  因此没有迁移负担；退役键的残留值不会被读也不会报错。
