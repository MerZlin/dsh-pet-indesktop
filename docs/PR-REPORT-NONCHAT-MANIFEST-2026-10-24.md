# no-chat 变体的 chat 声明与可用性判据（构建阻断修复）

> **基线**：`ca64cc39`（main，`test(arch): 为 4.5.0 C 线四个主干骨架立只降不升预算`）
> **分支**：`fix/45-nonchat-manifest`　**日期**：2026-10-24
> **范围**：7 个文件（实现 4 / 脚本 3 中的构建参数 3 处 + 测试 1）+ 本文档 + `docs/INDEX.md` 登记
> **关联**：[`ONEDIR_PACKAGING.md`](ONEDIR_PACKAGING.md) §四（无 Chat 变体兼容性）、
> [`PR-REPORT-CHAT-WIDGETS-SPLIT-2026-10-24.md`](PR-REPORT-CHAT-WIDGETS-SPLIT-2026-10-24.md)

## 一、核心特性

两个（webm / gif）no-chat 变体**构建全绿、产物起不来**。根因是两条对立的构建参数：
三个构建脚本无条件 `--add-data "pet/chat/module.toml;pet/chat"`，同一变体又
`--exclude-module pet.chat`。于是产物里出现了 `pet/chat/` 目录，里面只有一份
`module.toml`、没有 `__init__.py`——那是 **PEP 420 命名空间包**，不是模块：

1. `pet.features.load_declared` 在冻结态按 `find_spec` + `spec.origin` 查入口，
   `pet.chat` 不在 PYZ 模块表里 ⇒ 判成坏声明 ⇒ `ModuleManifestError` ⇒
   **主进程与 `--settings` 都起不来**（`import pet.features` 即抛）；
2. 同一根因的第二面：`pet/__main__._chat_available()` 用「`find_spec` 不是 None」
   判 no-chat，命名空间 spec 同样骗过它 ⇒ 设置进程带 `include_ai=True` 去构造一个
   根本不在包里的 AI 设置页。

修法分两层，**都不改装载面的异常策略**：

| # | 改动 | 结果 |
|---|---|---|
| 1 | chat 的 `module.toml` 只在 chat 变体打入（`$chatData` / `*-chat` 分支） | no-chat 产物里不再有 `pet/chat/` 目录，声明集合与模块表一致 |
| 2 | `_chat_available()` 改用能证明模块真实存在的判据 | 命名空间包（`origin is None`）判「没有 chat」 |
| 3 | 判据只有一份定义（`module_manifest.module_present`） | 冻结入口检查与可用性探测共用，不会再各写一份 |

**红线 / 不变量**：`features.load_declared` / `merge_declared` 的异常策略**不动**——
「声明在、模块不在」照旧必须在装载期抛错（吞掉它等于把「点了没反应」藏起来）。
本次修的是**构建输入**，不是让装载器宽恕坏声明。

## 二、修改文件说明

### 实现与构建脚本

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `scripts/build_onedir.ps1` | +7 / −1 | ① 把 `'--add-data', 'pet\chat\module.toml;pet\chat'` 从无条件参数段（原 399 行）移进 `$chatData`（`if ($noChat) { @() } else { @(...) }`），让 chat 的声明与 `--exclude-module pet.chat` 用**同一个条件**；② 在 `$chatData` 上方写明这条为什么必须条件化（命名空间包 → 坏声明 → 起不来）。 |
| `scripts/build_linux.sh` | +8 / −2 | 同一条 `--add-data` 从 `args=(…)` 无条件段移进 `if [[ "$name" == *-chat ]]` 分支（与两份 qss 同一处），并把原注释扩成「chat 子系统自己的数据行都跟 chat 变体走」+ 根因说明。 |
| `scripts/build_macos.sh` | +8 / −2 | 与 Linux 逐字同构（两个脚本的这段本来就必须对应）。 |
| `pet/__main__.py` | +10 / −7 | `_chat_available()` 改调 `module_manifest.module_present("pet.chat")`；docstring 写明为什么「`find_spec` 不是 None」不足以回答这个问题（命名空间 spec 空壳）。 |
| `pet/module_manifest.py` | +21 / −16 | `_frozen_entry_exists` → 公开的 `module_present(name)`：判据收敛成一句「有 spec **且** `spec.origin` 非空」，命名空间包的成因与两个调用方（冻结入口检查、设置进程可用性）写进 docstring；`entry_problems` 的冻结分支改为调用它。行为对冻结入口检查完全等价（原本就是同一句判断）。 |
| `packaging/pet_entry_no_chat.py` | +3 / −2 | 只改注释：原文写「经 find_spec 探测到」，那是被修掉的旧判据；改成「经冻结模块表探测到没有这个真实模块（只剩 `--add-data` 目录的命名空间包不算）」。 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_module_manifest.py` | +183 / −3 | 四条新守卫 + 两个解析辅助 + 文件头 docstring 改写（见下）。 |

新增用例（6 个）：

- `TestPackaging::test_chat_manifest_only_reaches_chat_variants`：三端脚本里 chat 声明
  行**恰好一处**，且分别落在 `$chatData` 的 `if ($noChat) { @() }` 分支 / shell 的
  `*-chat` 分支里。计数 + 落位两条都判——只数出现次数抓不住「唯一一处被写回无条件段」。
- `TestChatBuildProbe::test_namespace_only_directory_is_not_a_chat_build`：真 PEP 420
  现场（临时目录里只放 `pet/chat/module.toml`，把 `pet.__path__` 指过去），先断言
  `find_spec` 拿到的确实是 `origin is None` 的 spec，再断言 `_chat_available()` 为 False。
- `TestChatBuildProbe::test_a_real_chat_package_is_a_chat_build`：对照组（同一目录补上
  `__init__.py`）必须为 True——防「一律返回 False」的假修。
- `TestChatBuildProbe::test_missing_package_is_not_a_chat_build`：`find_spec` 返回 None
  时为 False（`module_present` 的查表确实被走到）。
- `TestNoChatProductBoot::test_no_chat_product_loads_its_declarations`：按 no-chat 变体
  实际打进去的 15 份声明造产物目录 + 冻结表（缺 `pet.chat`），`features.load_declared`
  必须正常返回，且运行期静态层照旧有 `chat`。
- `TestNoChatProductBoot::test_shipping_the_chat_declaration_still_fails_loudly`：同一张
  冻结表 + 把 chat 的声明也打进去（= 修复前的产物）⇒ 必须抛
  `ModuleManifestError`（含「不在冻结产物的模块表里」）。这条**故意保持红**：谁哪天
  把 declared 入口检查放松，它就绿了。

### 未改动（明确不动）

- `pet/features.py`（`load_declared` / `merge_declared` 的异常与聚合策略）；
- `packaging/pet_entry.py`、`pet/app.py` 的 `enable_chat` 链；
- `assets/chat` 四个变体照旧随包（那是**素材**，不是模块）；
- `--collect-all keyring` 的四变体无条件收集（2026-10-17 的决定，与本次无关）。

## 三、实现要点

**为什么判据必须是 `origin`。** `importlib.util.find_spec` 对目录的处理与「目录里有没有
`__init__.py`」无关：一个只有数据文件的目录在父包 `__path__` 下会被解析成 PEP 420
命名空间包，spec 的 `origin` 与 `loader` 都是 None，`submodule_search_locations` 指向
那个目录。真实模块/包的 spec 一定带 `origin`（源码路径，或 PYZ 里的冻结路径）。
所以判据是一句 `spec is not None and spec.origin is not None`，并且**只有这一份**：
`pet/module_manifest.py` 早在 4.5.0 B-2 就是为「冻结产物里查入口」写的同一条判断，
把它提成 `module_present` 之后，设置进程的可用性探测直接复用——两个场景本来就是
同一个问题（「这个名字在这份产物里到底有没有代码」），分开写必然再分叉一次。

**为什么用 `$chatData` / `*-chat` 而不是新变量。** 两个既有分支已经分别表达了
「是不是 chat 变体」：Windows 是 `$noChat` 派生的 `$chatData` 数组，POSIX 是
`if [[ "$name" == *-chat ]]`（两份 qss 就在里面）。把声明塞进同一处，条件只有一处真值；
另造一个 `$chatManifest` 变量等于给同一件事开第三个开关。

**备选方案与否决理由。** ① 在 `load_declared` 里对「入口不在模块表」降级成告警——
否决：那正是它要抓的坏声明，降级会让「打包漏了模块」永远静默；② no-chat 变体连
`--exclude-module pet.chat` 一起撤掉（让 chat 进包）——否决：no-chat 变体的存在意义
就是不带 chat，包体与设置页入口都会变；③ `_chat_available` 里 try import `pet.chat`
——否决：设置进程启动要为此付聊天模块的导入成本，而且真有 chat 时也不可能只靠
「导入成功」判（副作用）。

## 四、性能分析

**方法（可复现）**：`PYTHONPATH=. python .scratch/probe-nonchat/perf.py`
（预热 200 次后 n=5000 × 5 轮，取每轮单次耗时中位）
环境：Windows 11 `10.0.26300` / Python 3.13.7 / 仓库 `fix/45-nonchat-manifest`

| 指标 | 实测 | 归属（热路径 / 新增 / 既有） |
|---|---|---|
| 旧判据 `importlib.util.find_spec("pet.chat") is not None` | 中位 **327.8 µs**（min 323.7 / max 336.9） | 既有：`_chat_available()` 每次设置进程启动调 **2 次**（`include_ai` 与 `chat_build_capable` 各一次） |
| 新判据 `module_manifest.module_present("pet.chat")` | 中位 **322.4 µs**（min 317.5 / max 328.6） | 同上，调用次数不变 |
| 差值 | **−5.4 µs / 次**（两轮区间重叠，属噪声） | 结构上只多一次 `spec.origin` 属性读取 |

**结论**：

1. **稳态开销**：没有变化。`module_present` 就是原来的 `find_spec` 加一次属性判断；
   冻结产物里 `entry_problems` 每次启动仍对每份声明调一次（16 次，与改动前逐次相同）。
2. **新增路径成本与触发频率**：零新增路径。唯一"新"成本是 `_chat_available` 多读一个
   属性，被上面 327.8 → 322.4 µs 的噪声区间吸收；触发频率 = 每个设置进程启动 2 次。
   （顺带记录一个非本改动引起的事实：`find_spec` 在本机这份 `pet/` 上约 0.32 ms/次，
   与目录规模相关，与本次改动无关。）
3. **新的系统调用 / 网络 / 磁盘 / 线程**：无。构建脚本侧只是把一条 `--add-data` 从
   无条件参数移进条件分支——no-chat 变体少打一个文件、少建一个目录，产物略小，
   构建期的文件拷贝次数 −1。
4. **内存与缓存**：无增长。`pet/__main__.py` 仍是调用时局部 import
   （`from .module_manifest import module_present`），而 `pet.module_manifest` 在任何
   真实启动路径上都已被 `pet.features` 先加载过，不构成新的模块驻留。

## 五、实机运行记录

全部在本机真实环境（Windows 11 / Python 3.13.7）执行，**没有跑真实 PyInstaller 打包**
（按指令由主代理统一构建），因此「产物里到底有没有 `pet/chat/` 目录」这一条只有
参数级与装载面级的证据，见下面第 3、4 条与 §七。

**1. 构建参数的真实求值（不是文本匹配）——PowerShell `$chatData`**

从脚本里抽出这段赋值、在 `pwsh` 里对两个取值求值：

```
chat    : --add-data pet\chat\module.toml;pet\chat --add-data pet\chat\legacy_styles.qss;pet\chat --add-data pet\chat\modern_styles.qss;pet\chat
no-chat : []
```

**2. 构建参数的真实求值——两个 POSIX 脚本的 `*-chat` 块**

用 `awk` 从 `scripts/build_linux.sh` / `scripts/build_macos.sh` 里把
`if [[ "$name" == *-chat ]]; then … fi` 整块抽出来，在 bash 里对四个变体各 `eval` 一次：

```
== scripts/build_linux.sh
   dsh-pet-standalone-webm-chat => --add-data pet/chat/module.toml:pet/chat --add-data pet/chat/legacy_styles.qss:pet/chat --add-data pet/chat/modern_styles.qss:pet/chat
   dsh-pet-standalone-gif-chat => --add-data pet/chat/module.toml:pet/chat --add-data pet/chat/legacy_styles.qss:pet/chat --add-data pet/chat/modern_styles.qss:pet/chat
   dsh-pet-standalone-webm => <none>
   dsh-pet-standalone-gif => <none>
== scripts/build_macos.sh   （四行同上）
```

**3. 根因现场复现（独立进程）**：造一个只有 `pet/chat/module.toml`、没有
`__init__.py` 的目录，把 `pet.__path__` 指过去后问 `_chat_available()`：

```
probe dir            = .scratch/probe-nonchat/product/pet
find_spec            = ModuleSpec(name='pet.chat', loader=None, submodule_search_locations=_NamespacePath([...]))
spec.origin          = None
spec.loader          = None
_chat_available()    = False
旧判据（find_spec 不是 None） = True
```

同一探针换成真包（补一个空 `__init__.py`）作为对照：
`spec.origin = …\pet\chat\__init__.py`、`spec.loader = SourceFileLoader`、
`_chat_available() = True`。→ 旧判据在这份目录上答 True（就是缺陷），新判据答 False；
真实包两种情况都答 True（不是假修）。

**4. 装载面（主进程与 `--settings` 都会先过它）**：`TestNoChatProductBoot` 用 no-chat
变体实际打进去的 15 份声明 + 一张缺 `pet.chat` 的冻结模块表跑
`features.load_declared`，正常返回；把 chat 的声明也放进去（= 修复前的产物）则抛
`ModuleManifestError`（「不在冻结产物的模块表里」）。

**5. 用户可见行为**：本次没有起可见窗口、没有跑 exe。设置页 `include_ai` 的实际效果
（AI 分组不构造、聊天入口不出现）未在产物里目视确认——这条要等主代理构建后验。

**6. 脚本语法**：`bash -n scripts/build_linux.sh`、`bash -n scripts/build_macos.sh`
均通过；`[System.Management.Automation.Language.Parser]::ParseFile(scripts/build_onedir.ps1)`
→ `parse OK`。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests scripts` | **All checks passed!** |
| 静态检查（改动文件） | `python -m ruff check pet/module_manifest.py pet/__main__.py packaging/pet_entry_no_chat.py tests/test_module_manifest.py` | **All checks passed!** |
| 编译 | `python -m py_compile pet/module_manifest.py pet/__main__.py packaging/pet_entry_no_chat.py tests/test_module_manifest.py` | 通过 |
| 聚焦（本改动主文件） | `python -m pytest -q tests/test_module_manifest.py` | **78 passed**（基线 72 + 新增 6） |
| 架构红线 | `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_architecture.py` | **21 passed** |
| 报告纪律 | `python -m pytest -q tests/test_pr_report_discipline.py` | **277 passed** |
| 相邻打包守卫（被我改的脚本直接命中） | `python -m pytest -q tests/test_packaging_keyring_notices.py` | **16 passed**（含 Windows 脚本必须保留 UTF-8 BOM 那条） |
| no-chat 入口守卫 | `python -m pytest -q "tests/test_chat_subsystem.py::test_no_chat_packaging_uses_isolated_entrypoint"` | **1 passed** |
| 全量 | `python -m pytest -q` | **未跑**（按指令只跑聚焦；见 §七） |
| 真实打包 | `scripts/build_onedir.ps1` 等 | **未跑**（按指令由主代理统一构建） |

**先红后绿**（修复前跑同一批用例，取原始输出）：

```
FAILED tests/test_module_manifest.py::TestPackaging::test_chat_manifest_only_reaches_chat_variants
FAILED tests/test_module_manifest.py::TestChatBuildProbe::test_namespace_only_directory_is_not_a_chat_build
FAILED tests/test_module_manifest.py::TestChatBuildProbe::test_missing_package_is_not_a_chat_build
3 failed, 2 passed, 71 deselected
```

修复后同一批：`76 passed`（当时新增 4 例）；补上 `TestNoChatProductBoot` 两例后
全文件 `78 passed`。

**消融（证明断言真的能区分新旧实现，且是逐条独立生效的）**：

| 消融 | 回退什么 | 结果 |
|---|---|---|
| A | `_chat_available` 换回旧的 `find_spec is not None` | `ChatBuildProbe` **2 failed, 1 passed**（红的正是 namespace 与查表两条，对照那条仍绿） |
| B | 三脚本恢复无条件 `--add-data` | packaging 守卫红：`windows … 实际 2 处，行号 [242, 406]` |
| B′ | 只保留一处、但把它写到 POSIX 无条件参数段 | packaging 守卫红：`linux 第 157 行 … 不在 *-chat 分支里（所在条件：无条件）` |
| B″ | Windows 只保留一处、写到无条件参数段 | packaging 守卫红：`windows 第 405 行 … 不在 $chatData 的 if ($noChat) { @() } 分支里` |

**过程中的一个自伤与修正**（如实登记）：编辑 `scripts/build_onedir.ps1` 时 UTF-8 BOM 被
写掉了，`tests/test_packaging_keyring_notices.py::test_windows_build_script_keeps_its_utf8_bom`
当场变红（`... 1 failed, 15 passed`）；把 BOM 补回后 16 passed。这类"编辑器悄悄改编码"
的坑正是那条守卫存在的理由。

## 七、已知限制与后续

- **没有跑真实打包**：本报告的证据止于「构建参数求值 + 装载面模拟」。产物里
  `_internal/pet/chat/` 是否真的消失、no-chat exe 能否起来，要由主代理的统一构建验证。
- **`--settings` 的 `include_ai` 效果未目视**：只证明了 `_chat_available()` 的返回值，
  没有在产物里打开设置页看 AI 分组是否消失。
- **macOS / Linux 未实机**：两个脚本只做了 `bash -n` 语法检查与块级求值（在同一台
  Windows 的 Git Bash 里），没有在对应平台上真跑 PyInstaller。
- **旧版本 no-chat 产物仍然是坏的**（本次不修，也无法修）：已经发出去的包若带着
  `pet/chat/module.toml`，它一启动就会抛 `ModuleManifestError`。要么重发，要么让装载器
  对「声明存在但模块不在」降级——后者被明确否决（见 §一 红线），所以唯一出路是重发。
- **chat 变体不受影响**：chat 变体照旧带 16 份声明，`pet.chat` 也在模块表里。
- 全量 pytest 未跑（按指令）；`tests/test_module_manifest.py` 只覆盖声明层与打包参数，
  真产物冒烟还需要构建那一关。

## 八、风险与回滚

- **影响面**：三端构建参数（no-chat 变体少一个数据文件）、`_chat_available` 的判据、
  `module_manifest` 里一个私有函数提为公开（唯一调用点在同一文件）。
- **新增配置键 / 数据迁移 / 落盘格式**：无。`config.json`、`module.toml`、产物结构除
  `pet/chat/` 目录消失外均不变。
- **回滚**：`git revert` 即回到旧行为——不需要清理任何落盘状态；但回滚会同时把构建
  阻断带回来（no-chat 产物无法启动），所以回滚只应发生在「chat 变体也出问题」时。
- **风险点**：`module_present` 对 `spec.origin` 的依赖与 4.5.0 B-2 的冻结入口检查完全
  一致（那条已在真实 PyInstaller 产物里验证过），因此不引入新的冻结格式风险；
  唯一的残余风险是「某个平台/打包器给真模块返回 `origin is None` 的 spec」——PyInstaller
  onedir 不这么干，若将来换打包器，`TestChatBuildProbe` 的对照组会先红。
