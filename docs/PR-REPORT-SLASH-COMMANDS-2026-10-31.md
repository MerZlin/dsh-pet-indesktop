# PR 报告：斜杠命令内核（解析器 + 命令注册表 + 候选数据源）

**一句话**：助手第一次有了「`/` 命令」这件事的**内核**——一张可读的声明表（10 条命令，中文名 +
一句话说明 + 危险级别 + 中文别名）、一个纯函数解析器（把输入框文本判成 plain / command /
unknown / bare 四态）、一个候选过滤器（前缀 / 子串 / 子序列 / 中文别名，产出带高亮区间的纯
数据）、以及一条**由调用方注入回调**的执行派发。**本批不含任何界面接线**：`panel.py`、
`settings.py`、`task_log.py`、`assistant_styles.qss` 一个字节未动（这是本批的硬约束，也是
"内核先立住、接线下一批"的拆分方式）。

**为什么先把内核做完再做面板**：命令最省事的写法是在面板里 `if text.startswith("/new")` 一路
if 下去，结局必然是"命令散落在界面代码里 + 解析规则只在 `keyPressEvent` 里一份 + 文案与危险级别
无处可查"。所以本批把三件事抽成不依赖 Qt 的一层，界面下一批只负责"弹候选 / 涂高亮 / 调
`invoke`"。**已实测**：`import pet.assistant.commands` 之后 `PySide6` 与 `pet.assistant.panel`
都不在 `sys.modules` 里（子进程断言，见 `tests/test_assistant_slash_commands.py::
test_the_kernel_imports_no_qt_and_no_panel`）。

**本树的 git 说明**：`D:/dsh-pet-wt-cpu` 不是 git 仓库，所以增删行数不用 `git diff --numstat`，
而是"动手前 `cp` 基线 → `diff -u`"；本批改动四份文件里三份是**新文件**（基线为空，增删直接
取行数），唯一被改的既有文件是 `docs/INDEX.md`（`diff -u` 证明只加 1 行，见 §1.2）。

---

## 修改文件说明

| 文件 | 增删 | 改了什么 + 为什么 |
|---|---|---|
| `pet/assistant/commands.py` | **新增 670 行**（+670 / −0） | 本批的全部实现。四块：① 常量与四态/结局/危险级别/参数档（`KIND_*`/`STATUS_*`/`DANGER_*`/`ARG_*`，每档都带中文标签，界面直接显示，不留死字段）；② `CommandSpec` 声明表 + `BUILTIN_SPECS` 十条命令 + `_validate_spec`（构造期校验：名字形、文案非空、参数档与提示自洽、破坏性命令必须有确认问句、别名不许带空白、全表不许重名）；③ `parse_input`（四态解析）、`split_arguments`（引号切分、反斜杠不转义）、`suggest`/`Candidate`（带高亮区间的候选数据）、`CommandRegistry`（索引查表 / `bind` 注入回调 / `invoke` 派发）；④ 只读的 `_subsequence_spans` / `_match_spec` 打分。**为什么单独成文件**：解析规则只能有一份，且必须能脱离 Qt 单测——放进 `panel.py` 等于把这条纪律交给"以后别忘了"。 |
| `tests/test_assistant_slash_commands.py` | **新增 668 行**（+668 / −0），65 条用例 | 先红后绿的那一份。覆盖：10 条命令声明与文案 lint（复用 `tests/test_settings_copy_lint.py` 的 `_tokens` 判据，不抄第二份正则）、参数档自洽、危险级别与确认问句、重名/坏名字构造期拒绝；**15 条"不是命令"样本**（空/空白/纯中文/`D:/proj/a/b`/`C:/Users/me/Desktop`/`http://`/`https://`/正则 `/a+/g`/`s/old/new/g`/`see /new`/`   hi /new`/跨行粘贴第二行 `/new`/中文全角斜杠在中间/`「/help」`）；命令识别（前后空格、换行、全角空格、大小写、全角斜杠、中文别名）；bare（`/`、`／`、`/   `、`  /  `、`/\n`、`/　`）；未知命令（不执行、不切参数、原文逐字、回显用户打的词）；参数切分 6 类边界；候选排序与高亮区间；执行派发 8 类结局（含"回调抛异常不许穿出去"）；层纪律 3 条（零 Qt / 不碰面板 / 解析不改注册表）。**第 65 条是值域守卫**（`KINDS`/`STATUSES` 与真实走过的四种态/七种结局**集合相等**）：它盯的是"声明与实现不许漂移"——新增结局码忘了登记、或某个码再也走不到，都会被它拦下。 |
| `docs/PR-REPORT-SLASH-COMMANDS-2026-10-31.md` | 新增（本文） | 三份交付证据 + 下一批接线说明。 |
| `docs/INDEX.md` | **+1 / −0** | 「PR 报告存档」段一行登记（`diff -u` 见 §1.2，只有 1 行 `+`）。 |
| `docs/ASSISTANT-45-COMPLETION-PLAN-2026-10-26.md` | **+1 / −0** | 「斜杠命令与轻量命令面板」那一条下面加一条子项，写明**本批落了内核、下一批接界面**（不勾掉整条：整条还包含启用/禁用原因、键盘鼠标完整操作等未做项）。 |

**没改的**：`pet/assistant/panel.py`、`settings.py`、`task_log.py`、`assistant_styles.qss`、
`pet/app.py`、`pet/overlay_shell.py`、`pet/chat/widgets.py`、`pet/modern_settings_dialog.py`
（四个骨架行预算文件全部一字未动，`test_c_line_structural_line_budgets` 绿）、零新增偏好键、
零新增依赖、零新增设置项。

### 1.2 `docs/INDEX.md` 的 diff（只有 1 行）

```
$ diff -u .scratch/slash-commands/INDEX-before.md docs/INDEX.md
--- .scratch/slash-commands/INDEX-before.md
+++ docs/INDEX.md
@@ (「## PR 报告存档」下面第一行)
+- [斜杠命令内核：解析器 / 命令注册表 / 候选数据源（2026-10-31）](PR-REPORT-SLASH-COMMANDS-2026-10-31.md)：……
```

（真实输出见 §3.6 的 `diff -u` 计数；`tail` 已核过没有粘成一行。）

### 1.3 先红后绿的证据链（三份原始输出都在 `.scratch/slash-commands/`）

| 阶段 | 文件 | 真实输出 |
|---|---|---|
| 先红（用例写完、模块还不存在） | `red-before.txt` | `64 failed in 4.83s`（全部 `ModuleNotFoundError: pet.assistant.commands`） |
| 第一版实现 | `green-1.txt` | `5 failed, 59 passed in 3.34s` |
| 修正后 | `green-2.txt` | `64 passed in 5.02s` |

第一版那 5 条红，暴露的是**两处设计缺陷 + 三处我自己写错的期望**，逐条如下（不是"调断言让它
变绿"，每一条都改了实现或补强了用例）：

| # | 红的现象 | 判断 | 处理 |
|---|---|---|---|
| 1 | `parse_input("/")` 的 `is_command` 是 `False` | **实现缺陷**：`/` 属于"命令通道"，绝不能当正文发给模型 | 实现改成 `is_command` 覆盖 `KIND_BARE`（fail-closed，只有 `plain` 返回 False），docstring 写明这条口径 |
| 2 | `suggest("")` 只返回 8 条（10 条命令被默认 `limit=8` 截断） | **实现缺陷**：内核静默截断会造出"命令存在却搜不到" | `DEFAULT_CANDIDATE_LIMIT` 改成 `None`（**内核不截断**，显示几条是界面的决定） |
| 3 | 见 §1.4 第 1 条 | 我的期望写错 | 改写断言 |
| 4 | 见 §1.4 第 2 条 | 我的期望写错 | 改写断言 |
| 5 | 见 §1.4 第 3 条 | 守卫写得比目的更宽 | 改写断言 |

### 1.4 既有断言改写（3 处，**删除 0 处**）

| # | 原文 | 新断言 | 理由 |
|---|---|---|---|
| 1 | `assert [c.spec.name for c in suggest("is")] == ["history"]` | `assert ranked == ["history", "settings"]` + `assert suggest("is")[0].score > suggest("is")[1].score`（`ranked` 是同一调用的结果） | 实测 `settings` 里 i（第 5 位）…s（第 8 位）**是子序列命中**，属正确的模糊匹配，不是噪声。原断言把"子序列也能命中"当成了 bug，等于把模糊搜索砍成子串搜索。新断言按换行/`settings` 排后并显式比较档位，判据比原来更强。 |
| 2 | `assert new[0].alias == "新对话"` | `assert new[0].alias == "新"` + 新增 `assert suggest("新对")[0].alias == "新对话"` | 命令 `new` 声明的别名里有一位「新」，「新」与它**全等**（90 分）压过标题「新对话」的**前缀**（70 分），所以回显命中词"新"才对——原断言与我自己的排序口径矛盾。原意是"标题也要能搜"，于是**补一条**用标题前缀（`新对`）验证，改写不是删除。 |
| 3 | `assert "PySide6" not in source` | `assert "import PySide6" not in source and "from PySide6" not in source` | 原断言连"文档里写『不许 import PySide6』这句话"都判红，与它自己的目的相反（一条纪律若不能在模块里被写下来，它就只剩机器可读性）。真正的兜底是同一个用例里的**子进程 `sys.modules` 断言**：`import pet.assistant.commands` 之后 `qt=-` / `panel=False`，这一条没有放宽。 |

### 1.5 设计取舍（写在这里，免得下一批以为是遗漏）

1. **回调不放在 `CommandSpec` 里**，而由 `registry.bind(name, callback)` 注入。任务要求"回调由调用方注入、本层不直接 import `panel.py`"，而声明表还要能在没有窗口的进程里读（单测 / 将来
   的设置页预览）。把回调塞进冻结的声明表，等于让这张表"必须先有面板才能 import"。
   `registry.unbound()` 如实说出"哪些还没接上"，界面据此说"还不能用"，**不许装作执行成功**。
2. **先查接线、再问确认**：一条还没接上的破坏性命令不该先弹"确定要清空吗"、再告诉你"其实还不能用"。
3. **未知命令不做参数切分**（`argument` 空、`arguments` 空）：连"它有几个参数"都不该假装知道。
4. **`/ new` 与 `/new` 同义**（斜杠后紧跟的空白被跳过），只有"斜杠 + 全是空白"才是 bare。
   理由：中文输入法下 `/` 后面常常先出来一个空格；而被误判的 `/ xxx` 走的是 unknown 分支
   （不执行、原文保留、给提示），失败方向是安全的。
5. **反斜杠不转义**（`split_arguments` 的 docstring 写了理由）：`C:\new\a.txt` 一旦被当转义就
   变成换行，用户会看到"文件不存在"而输入框里的字符串已经不是他打的那一份。
6. **高亮区间是字符下标**（半开区间），命令名全是 ASCII、中文别名都在 BMP 内，因此字符下标与 Qt
   的 UTF-16 下标一致，界面可以直接 `setFormat(start, end-start, ...)`。

---

## 性能分析

**环境（实测）**：`python 3.13.7`，`Windows-11-10.0.26300-SP0`，16 逻辑核，本机；跑法
`PYTHONPATH=. python .scratch/slash-commands/perf.py`，口径 `timeit.repeat(repeat=5, number=20000)`
取**每轮中位数 / 每次调用**（原始输出 `.scratch/slash-commands/perf.txt`）。同一棵树上另有一个
批次在跑它自己的基准，所以下面数字是同段取样里的**中位**，不追极值。

### 2.1 实测：解析一次、过滤一次（µs / 次）

| 用例 | 中位 | 最小 | 最大 |
|---|---:|---:|---:|
| `parse_input("/new")`（最短命令） | **2.024** | 2.001 | 2.103 |
| `parse_input("/model gpt-5-mini")`（带参数 + 引号切分） | **3.336** | 3.311 | 3.378 |
| `parse_input("帮我看看 D:/proj/a/b 这个文件")`（正文含斜杠） | **1.293** | 1.284 | 1.306 |
| `parse_input("/zzz")`（未知命令） | **1.675** | 1.621 | 1.685 |
| `parse_input("")`（空输入） | **1.244** | 1.206 | 1.888 |
| `suggest("")`（全部 10 条，不截断） | **11.845** | 11.706 | 13.005 |
| `suggest("mo")`（前缀收窄到 1 条） | **17.988** | 16.818 | 18.534 |
| `suggest("新")`（中文别名命中） | **19.701** | 19.375 | 21.085 |
| `suggest("hst")`（子序列最差档） | **18.372** | 18.139 | 19.740 |
| `CommandRegistry.get("new")`（索引查表） | **0.138** | 0.136 | 0.142 |
| `split_arguments('"C:/a b/c.txt" d e f g')` | **1.800** | 1.752 | 1.822 |
| `invoke` 已接线命令（含回调派发） | **2.014** | 2.009 | 2.163 |
| `invoke` 未接线命令（如实报 unbound） | **1.240** | 1.232 | 1.275 |
| `invoke` 普通文本（skipped） | **0.842** | 0.830 | 0.887 |

**一条完整"回车执行命令"** = `parse` 2.0 + `invoke` 2.0 ≈ **4.0 µs**（实测两段相加；不是估算：
两段分别实测，合成路径没有额外分配）。

**一个字符的候选过滤** ≈ **12–20 µs**（空查询最便宜 11.8，带查询反而更贵：非空查询要对 10 条
命令 × 34 个可输入词逐个跑名字档判定 + 子序列扫描，所以 `mo` 比 `""` 贵 6 µs）。这是本层唯一
"贵"的数字，因此给下一批一条硬建议：**只在文本以斜杠开头时才调 `suggest`**（否则每个普通字符
都要白付 18 µs）。按"中文打字 10 字/秒"估算（**这是估算**）：≈0.18 ms/s ≈ 单核 0.018%。

### 2.2 实测：内存与导入

- **内存**：`tracemalloc` 下跑 2 万轮 ×（`parse("/model gpt-5")` + `parse("D:/a/b")` +
  `suggest("mo")`）= 6 万次调用之后，归属 `commands.py` 的堆增量 **96 字节**（等于噪声：一次
  快照的结构开销），`traced current=1424 B / peak=2880 B`。**没有缓存、没有累积**——`parse` 与
  `suggest` 只新建会被立刻丢弃的 frozen dataclass。
- **导入**：冷进程 `python -X importtime -c "import pet.assistant.commands"` → **累计 85.5 ms，
  其中本模块自身 6.3 ms**，其余是 stdlib（`logging` 47 ms / `re` 25 ms / `dataclasses` 23 ms /
  `typing` 4.9 ms，这台机器上纯 stdlib 冷导入本身就要 71–77 ms）。**面板已加载时**再 import 本
  模块的边际成本 **5.0–6.3 ms（3 次取值：6.33 / 5.02 / 5.39，中位 ≈5.4）**——下一批在
  `panel.py` 顶层 import 它，就是这个量级（实测，`panel_ms` 同段取 552/472/469 说明机器有负载
  抖动）。

### 2.3 稳态开销 / 新增路径成本 / 触发频率

| 问题 | 回答 |
|---|---|
| 稳态开销 | **0**：模块只有一个模块级常量表 + 一张 34 词的索引 dict，没有定时器、没有轮询、没有线程、没有后台任务。不输入就不花任何 CPU。 |
| 新增路径成本 | 回车命中命令 ≈ **4 µs**；普通文本（含 `D:/a/b` 这种）只走 `parse` 的 plain 早退 ≈ **1.3 µs**（下一批若不接 `suggest`，这就是普通输入的全部新增成本）。 |
| 触发频率 | 回车/发送：每次按发送键 1 次（**实测/估算**：真实频率取决于用户，本机无法测）；候选过滤：仅"输入以斜杠开头"期间每字符 1 次 → **建议下一批这么接**。 |
| 新增系统调用 / 网络 / 磁盘 / 线程 | **零**。本层不 open 文件、不发请求、不起线程、不建 QObject。 |
| 内存增长 | 无（见 §2.2：6 万次调用 +96 字节 = 噪声）。 |

---

## 实机运行记录

全部命令都在 `D:/dsh-pet-wt-cpu`（Windows 11 实机，不是 CI、不是 mock）跑；原始输出存在
`.scratch/slash-commands/`。**本机 `date` 输出是 `Fri Oct 30 03:5x 2026`，报告文件名按批次指令
写 `2026-10-31`**（同一棵树上另一批次的存档目录也按 10-31 命名），这里如实记录这个差异。

### 3.1 先红（模块尚不存在）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_slash_commands.py
64 failed in 4.83s        # → .scratch/slash-commands/red-before.txt
```

### 3.2 第一版实现 → 5 红（暴露的问题见 §1.3）

```
5 failed, 59 passed in 3.34s      # → .scratch/slash-commands/green-1.txt
FAILED test_only_a_slash_is_bare                 # is_command 没覆盖 bare
FAILED test_empty_query_lists_every_command...    # 默认 limit=8 截断
FAILED test_prefix_ranks_above_substring...       # settings 的子序列命中被我漏算
FAILED test_alias_and_title_are_searchable        # 别名全等 > 标题前缀
FAILED test_the_kernel_imports_no_qt_and_no_panel # 断言禁掉了"写纪律的那句话"
```

### 3.3 转绿 + 验收三件套

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_slash_commands.py
64 passed in 5.02s                # → green-2.txt（当时 64 条）

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_slash_commands.py tests/test_architecture.py tests/test_settings_copy_lint.py
90 passed in 12.97s               # 64 + 22 + 4；骨架行预算、纯逻辑零 Qt、文案 lint 全绿
```

收尾（补上第 65 条值域守卫、写完报告与 INDEX 之后的**最终一次**）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_slash_commands.py
65 passed in 2.56s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_slash_commands.py tests/test_architecture.py tests/test_settings_copy_lint.py
91 passed in 10.01s               # 65 + 22 + 4

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_pr_report_discipline.py
377 passed in 6.58s               # 本报告进纪律范围：三章节齐、已在 INDEX 登记

# 最后还是同一把尺子，四份文件一起（这就是最终门禁那一次）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_slash_commands.py tests/test_architecture.py tests/test_settings_copy_lint.py tests/test_pr_report_discipline.py
468 passed in 14.40s              # 65 + 22 + 4 + 377
```

相邻切面（本批新增了一个 `pet/assistant/*.py`，会进 `test_assistant_guards` 的 AST 全包扫描）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_guards.py tests/test_feature_gate_guards.py tests/test_module_manifest.py tests/test_assistant_defaults.py
254 passed in 22.46s

# 面板本体也一起跑（同树上另一个批次正在改 panel.py，这一跑顺带证明我这一层没拖它）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_slash_commands.py tests/test_assistant_guards.py tests/test_assistant_defaults.py \
    tests/test_assistant_wiring.py tests/test_assistant_panel.py tests/test_architecture.py tests/test_settings_copy_lint.py
329 passed in 64.59s        # → .scratch/slash-commands/related-slice.txt
```

### 3.4 ruff

```
$ python -m ruff check pet/assistant/commands.py tests/test_assistant_slash_commands.py
All checks passed!
```

### 3.5 实机探针（`.scratch/slash-commands/probe.py`，全文 `.scratch/slash-commands/probe.txt`）

探针做三件事，都是**读源码 + 跑真实调用**，不 import 面板、不建任何窗口：

1. **文案与本面板既有措辞对齐**（AST 读 `panel.py` 里的字面量，不是抄一份字符串）：

```
  /new       新对话      新对话              same      （NEW_SESSION_TEXT）
  /history   历史对话     历史对话             same      （PAGE_TITLES['history']）
  /settings  助手设置     助手设置             same      （PAGE_TITLES['settings']）
  /task      任务记录     任务记录             same      （PAGE_TITLES['task_log']）
  /attach    添加文件     添加文件             same      （composer 的 setToolTip）
  /stop      停止       停止               same      （PAGE_STOP_TEXT）
  /clear /retry /model /help  → 面板无对应入口，本层自定
  旁证：菜单按钮 '设置' / 页标题 '助手设置'；按钮 '历史' / 页标题 '历史对话'
文案不一致条数 = 0
```

2. **十种输入的真实结局**（界面会看到的每一句话）：

```
'你好'                              kind=plain     status=skipped
'帮我看看 D:/proj/a/b 这个文件'        kind=plain     status=skipped
'http://example.com/x/y'            kind=plain     status=skipped
'/'                                 kind=bare      status=incomplete
'/nw'                               kind=unknown   status=unknown   message=没有这个命令：/nw；是想用 /new 吗
'/new'                              kind=command   status=executed
'/model gpt-5-mini'                 kind=command   status=executed  arg=gpt-5-mini
'/attach "C:/我的 文档/a.txt"'          kind=command   status=executed  args=('C:/我的 文档/a.txt',)
'/clear'                            kind=command   status=needs_confirm message=清空之后这段对话就找不回来了。确定清空吗
'/清空'                              kind=command   status=needs_confirm message=（同上）
```

3. **候选数据与确认闸**：

```
query='':  /new score=0 | /clear score=0 | /history score=0 | /settings score=0
query='n': /new score=80 spans=((1, 2),) | /settings score=60 spans=((6, 7),)
query='清': /clear score=70 spans=() alias=清空对话
query='hst': /history score=30 spans=((1, 2), (3, 5))
未确认时回调调用次数 = 3（其中 clear 出现次数 = 0）      # 3 次是前面 /new、/model、/attach 的
显式确认后 status=executed，clear 累计调用次数 = 1
```

（`clear` 在"未确认"时**回调一次都没跑**，是这一批最该被证明的一件事。）

### 3.6 `docs/INDEX.md` 只加一行（`diff -u`）

```
$ diff -u .scratch/slash-commands/INDEX-before.md docs/INDEX.md | grep -c '^+[^+]'
1
```
另按纪律 `tail` 核过：新增那行是**独立一行**，没有与相邻条目粘连（`tail -3 docs/INDEX.md` 的单行
以 `- [` 开头、以 `。` 结束）。

### 3.7 没有做的事（不许用沉默代替结论）

1. **全量 pytest 未跑**。理由两条：① 本批是**新增一个独立文件**，不改任何既有模块的调用点、
   不改配置/生命周期/线程，按 `AGENTS.md`「Change discipline」属"聚焦 + 相邻切面"档；② 更要紧的是
   **这棵树此刻有另一个批次正在改 `pet/assistant/panel.py` / `settings.py` / `task_log.py`**
   （`ls -la` 显示这几份文件 3 分钟前刚被写过），此时跑全量 13871 条，红的是别人的中间态，不是我
   的证据。全量留待合树后在主树跑。
2. **没有任何界面/截图证据**：本批不含 UI（硬约束），一行像素都没改，所以没有截图，也就没有
   "视觉自审"这一步。截图的验收责任在下一批。
3. **真机 `python -m pet` 未跑**（硬约束禁止：会写用户配置、联网、拉托盘）。所以"打开面板后
   输入 `/` 会怎样"**没有**被端到端验证——本批能证明的边界是"内核在该输入上的判定与文案"。
4. **`/clear` 的真实语义未落**：本层只声明"会丢内容 + 确认问句"，真的清空动作要复用
   `pet/chat/exec_confirm.py` 的确认卡与既有的会话写盘路径，属下一批。
5. **`/model` / `/help` 在面板里没有现成入口**（见 §4 第 3 条），下一批需要新的落点。

---

## 下一批接 UI 需要的三处改动（照这个接）

**第①处：输入事件 —— `pet/assistant/panel.py` 的 `eventFilter`（`panel.py:1634`）**

`KeyPress` 分支（`panel.py:1642–1650`）现在只有"Enter 且不带 Shift → `send_message()`"。候选面板
开口期间要在**同一个分支前面**拦 Up / Down / Enter / Esc / Tab：

- Up/Down：移动候选选中项（不改变输入框文本）；
- Enter：把选中的命令**补全进输入框**（`"/" + spec.name + " "`），不直接执行——用户在候选里选
  中的那一下是"我在挑"，不是"我要执行"；
- Esc：关面板并把文本原样留着；
- 输入法组合态（`self._ime_composing`，同一函数 `panel.py:1641` 已有这个标志）里的 Enter
  **仍然归输入法**，不许被命令面板抢走。

**第②处：候选数据源 —— `panel.py:1546–1547` 那两个 `self.input.textChanged.connect(...)` 旁边**

再加一条 `connect`：只在 `self.input_text().startswith(("/", "／"))` 时才调
`commands.parse_input` + `commands.suggest`，把 `Candidate` 列表喂给新面板（`label` 按 `spans`
涂高亮、第二行放 `summary`，`danger != safe` 时挂 `DANGER_LABELS[...]`）。**普通文本一个字符都
不要走这条路过**（§2.1：18 µs/字符）；`bare`（只有斜杠）时直接给全量候选。
面板控件建议新开 `pet/assistant/slash_palette.py`（`pet/assistant/` 下没有行预算限制），不改
`pet/chat/widgets.py`（6787/6792 已无余量）。

**第③处：命令回调接线 —— `_send_text`（`panel.py:4521`）顶部 + 一处 `bind` 装配**

派发口只能有一个：`_send_text` 是三条路（`send_message:4167`、`retry_last_turn:3855`、补充
`:3931`）的**唯一共同入口**，`_handle_remember(text)` 就在它里面（`panel.py:4549`），把斜杠解析
放在它**前面**即可复用同一条"本地指令不进模型"的路径：

```python
parsed = commands.parse_input(text)
if parsed.is_command:
    outcome = self._commands.invoke(parsed, confirm_destructive=False)
    ...按 outcome.status 回显/弹确认/把原文补回输入区...
    return False   # 交给 _stash_draft 的那套出口
```

`bind` 只用**既有方法**，一行一条（都在 `panel.py` 里，改前先 grep 确认还没改名）：

| 命令 | 接到哪个既有方法 | 位置 |
|---|---|---|
| `/new` | `new_session()` | `panel.py:2923`（忙时有 `new_session_disabled_reason()` 要照原样说出来） |
| `/history` | `open_history()` | `panel.py:1971` |
| `/settings` | `open_settings()` | `panel.py:1979` |
| `/task` | `open_task_log()` | `panel.py:1992` |
| `/attach` | `choose_attachments()` | `panel.py:2408`（带参数时要走 `attachments.add_attachments(...)`） |
| `/stop` | `stop_message()` | `panel.py:4671` |
| `/retry` | `retry_last_turn()` | `panel.py:3830` |
| `/clear` `/model` `/help` | **面板里还没有落点，需要新增** | `/clear` 必须复用 `pet/chat/exec_confirm.py` 的确认卡（内核只给确认问句，**不许**用 `QMessageBox` 另造一套）；`/model`/`/help` 需要新的轻量落点 |

三条接线纪律（从本批的实测里直接得来）：① `_send_text` 的 `retry_last_turn` 入口**不要**再解析
命令（重试的是"上一条用户输入"，重跑一次 `/new` 是另一种语义）；② 危险命令的确认
**必须**从 `outcome.status == "needs_confirm"` 走，不许界面自己判 `spec.danger`；③ 命令执行完要
把输入区清空并 `_stash_draft()`（与 `_handle_remember` 同一出口），否则草稿会把命令文本留在下次。

> **§4 已被 C2 落地（2026-10-31，见 `PR-REPORT-SLASH-UI-2026-10-31.md`）**，三处落点中有一处
> 与本节建议**有意不同**：本节第①处写"Enter 只补全、不执行"，C2 按任务书改成**回车执行选中项、
> Tab 只补全**（执行路径与手打命令 + 回车完全相同，`/clear` 照样过确认卡）。本节其余建议
> （只在斜杠开头时调 `suggest`、组合态 Enter 归输入法、`/clear` 复用 `exec_confirm`、
> `retry` 入口不解析）逐条照做。行号也不再对得上（`panel.py` 已被多个批次改动），按名字找。

---

## 未做 / 已知边界（写给下一批）

1. **界面的启用/禁用与原因**（进度计划里那条要求"按会话状态启用/禁用及原因"）本层**没有**：
   `CommandSpec` 只描述命令本身，`/new` 忙时要禁用是由界面读 `new_session_disabled_reason()` 决定
   的。真要做成声明式，需要给 spec 加一个 `available(session_state)` 的钩子——那是下一批或再下一批
   的决定，本批不猜。
2. **进度计划里另外 10 条命令没做**：`/undo` `/resume` `/compact` `/goal` `/plan` `/tasks`
   `/workspace` `/archive` `/export` `/remember`（`docs/ASSISTANT-45-COMPLETION-PLAN-2026-10-26.md`
   批 10 那一条）。`CommandRegistry(specs=...)` 已经是扩展点：新增命令只加一条 `CommandSpec`，
   界面零改动。
3. **英文别名只到命令名本身**（`/new` 之类），没有 `new-session` 这种长写法；中文别名每条都有。
4. **参数切分不支持转义与嵌套引号**（刻意的，理由见 §1.5 第 5 条）；也不支持"`--flag=value`"这类
   结构化参数——需要时由命令自己的回调解析 `argument`。
5. **`/clear` 的确认问句是内核提供的文案**，但"确认一次之后要不要记住"（例如本回合内不再问）
   没做。
