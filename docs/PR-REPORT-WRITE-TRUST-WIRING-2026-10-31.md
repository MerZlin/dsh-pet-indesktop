# 写授权三档的接线：让「问不问」这一层真的在装配路径上（2026-10-31）

> **基线**：本树是三个内容相同的工作树之一（`D:/dsh-pet-wt-cpu`，与 `D:/dsh-pet-wt-main`
> 开工前逐字节相同：`diff -q` 对 `pet/chat/agent_write.py`、`pet/chat/exec_trust.py`、
> `pet/assistant/settings.py`、`tests/test_write_trust.py` 全部零输出，`D:/dsh-pet-wt-pipe`
> 的 `agent_tools.py` 与 main 也相同）。**本树无 `.git`**，所以增删行数由
> `diff -u D:/dsh-pet-wt-main/<file> <file>` 数出（基线可信的理由见上）。
> **日期**：2026-10-31　**范围**：5 个文件（实现 2、测试 1 新增、文档 2）
> **关联**：[`PR-REPORT-WRITE-TRUST-2026-10-31.md`](PR-REPORT-WRITE-TRUST-2026-10-31.md)（P7 内核）、
> [`SETTINGS-CHANGE-GATES.md`](SETTINGS-CHANGE-GATES.md)（开档那一批的准入）

## 一、核心特性

**上一批把"写文件要不要先问"这一层做完了，但两个真实装配点一个参数都没传，所以对用户
完全没生效。** 本批只做接线，并把"档位到底能不能从既有键派生"这件事查到底——结论是
**不能**，而且理由是可证明的（§三.2）。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 聊天/助手/角色扮演派发侧接上写授权 | `build_registry` → `agent_registry(write_auth=...)` → `write_tools(trust=, confirmer=, record_dir=)` |
| 2 | 定时任务侧接上写授权 | `scheduler.runtime._build_registry` → `write_tools(root, **write_authorization(config))` |
| 3 | 两处取值来自**同一个**函数 | `agent_tools.write_authorization(config)`；调度侧不自己拼一份（有断言：`scheduler.runtime` 上不许有同名函数） |
| 4 | 档位来源的裁决 | 既有键**派生不出**中间档而不改变已存在用户的行为 ⇒ 本批档位**恒为今天的那一档**（`always`），切换留给开档批（§三.2、§五） |
| 5 | 默认行为逐调用不变 | 默认路径：新建/覆盖都不问、不落任何记录文件、不新增磁盘 I/O；`chat_agent_exec_trust_mode=always`**也不改**写授权 |
| 6 | 无确认面 fail-closed | `confirm` / `workspace` 档下需要确认的那一次，聊天侧与调度侧都拒（`no_surface`），文件一字未动，理由可读 |

**红线 / 不变量（本批一条都没碰）**：

- **默认行为逐调用不变**——不想升级的用户不会被突然弹确认框打断（本批最硬的边界）；
- **`fs_undo` 一字不变**：它是自己那次改动的回滚，任何档位都不过授权层；
- **不双重拒绝**：外层 `destructive_refusal` 与内层写授权永远只有一句；
- **不给工具新增能力**：写工具面仍是 `fs_write` / `fs_edit` / `fs_undo` / `fs_move` 四件；
- **不新增持久设置项**：`chat_agent_write_trust_mode` 只被 **命名**（常量 + 报告），配置里
  查不到它（有断言钉住）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `D:/dsh-pet-wt-cpu/pet/chat/agent_tools.py` | **+57 / −4**（2745 → **2798**） | ① 新增 `WRITE_TRUST_KEY`（未来那个键的名字，只命名不使用）与 `write_authorization(config)`（**写授权三个注入面的唯一来源**，返回 `{"trust": <每次现读的闭包>, "confirmer": None, "record_dir": ""}`）；② `agent_registry()` 新增关键字 `write_auth=None`，把它展开进 `write_tools(write_root, roots, **(write_auth or {}))`（默认 `None` ⇒ 与本层之前逐调用一致）；③ `build_registry()` 在调用 `agent_registry` 时传 `write_auth=write_authorization(config)`。**这就是上一批报告 §5.2 说的"缺的那 2 行"**（实际是 3 处 + 一个 helper）。 |
| `D:/dsh-pet-wt-cpu/pet/scheduler/runtime.py` | **+12 / −2**（492 → **502**） | `_build_registry` 里 `write_tools(root)` → `write_tools(root, **agent_tools_module.write_authorization(config))`（与聊天侧同一份实现，不复制取值逻辑）；顺带把 `_config_fingerprint` 的 docstring 里那一行 `write_tools(root)` 改成现状，并写明**开档那一批必须在这里加一项**（否则改了档位、旧注册表还在用旧档）。 |

**为什么是 `agent_registry` 而不是直接在 `build_registry` 里拼 `write_tools(...)`**：
`write_tools` 的唯一聊天侧调用点在 `agent_registry` 内部（`pet/chat/agent_tools.py:2363`），
`build_registry` 只拿到 `.tools`。要么把参数穿过 `agent_registry`（本批做法，加一个默认
`None` 的关键字），要么把挂载点搬出 `agent_registry`（会连带改 `tests/test_tool_metadata.py`
的核对基准，且那文件本批禁改）。选前者，代价是 `agent_registry` 多一个关键字，
`tests/test_agent_write.py`、`tests/test_agent_directory_ops.py` 等直接调它的位置**一个都不用改**。

### 测试（新增一个文件，既有断言改写 0 处、删除 0 处）

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `D:/dsh-pet-wt-cpu/tests/test_write_trust_wiring.py` | **+453 行 / 21 条**（新文件） | ① 两个装配点**真的**把档位提供者传下去（patch 最外层的 `write_authorization`，断言它在写的那一刻被问到 **1 次**）；② 两处取值来自同一个 helper（含"调度侧不许自己写一份"）；③ 默认档位矩阵（无配置 / `confirm` / `always` / 脏值 / 写开关关）恒为 `DEFAULT_WRITE_TRUST` 且**永不是** `workspace`；④ 默认档位下"有确认面也不问"、结果与**没接线**的装配逐字节相同、`write-trust.jsonl` / `exec-trust.jsonl` 都不出现；⑤ 两处无确认面 fail-closed（`no_surface`，可读理由，文件未动）；⑥ 确认面接上之后真的会问（`("fs_write", "overwrite")`）并按回答放行；⑦ 记录面接上之后真的落证据；⑧ 两处"只拒一次、只说一句"；⑨ `fs_undo` 任何档位都不问且能恢复出原字节；⑩ 写工具面仍是四件；⑪ 档位键仍只是名字（配置里查不到，`set` 它也不改行为）。 |

**既有断言：改写 0 处、删除 0 处。** 本批没有需要改写的既有断言——`tests/test_write_trust.py`
（P7 的 48 条）、`tests/test_agent_write.py`、`tests/test_agent_tools.py`、
`tests/test_tool_metadata.py`、`tests/test_architecture.py` 全部原样通过。

### 故意没改（看起来相关）

| 文件 | 为什么不动 |
|---|---|
| `D:/dsh-pet-wt-cpu/pet/chat/agent_write.py` | 上一批刚改完，本批只接线。**代价**：它的 `write_tools()` docstring 里那句「**今天没有任何调用点传它**」现在过时了，见 §七.2（照实登记，没有偷偷改）。 |
| `D:/dsh-pet-wt-cpu/pet/chat/exec_trust.py` | 三档表、`write_decision()`、`write_trust()`、记录面全部够用，一个字没改。 |
| `D:/dsh-pet-wt-cpu/pet/assistant/settings.py` | 档位没变 ⇒ 设置页那句「写文件现在的授权档位：完全免确认…」仍然是真的，`write_tier_hint()` 读的就是 `DEFAULT_WRITE_TRUST`。截图与 P7 **逐字节相同**（md5 见 §六），证明 UI 一个字没动。 |
| `D:/dsh-pet-wt-cpu/pet/config.py` | **不新增键**（§三.2 的结论）。写授权今天没有落盘载体，`_AUTHORIZATION_KEYS` 仍是单键。 |
| `pet/assistant/panel.py`、`commands.py`、`slash_palette.py`、`pet/overlay_shell.py`、`pet/window.py`、`pet/app.py`、`pet/chat/widgets.py`、`pet/modern_settings_dialog.py`、`tests/test_architecture.py` | 另一批在改 / 骨架行预算 / 本批不需要。四个骨架文件的实测行数与本批无关：`app.py` 4965、`overlay_shell.py` 6766、`chat/widgets.py` 2650、`modern_settings_dialog.py` 2687（都在预算内，`test_architecture.py::test_c_line_structural_line_budgets` 绿）。 |

## 三、实现要点

### 1. 为什么三个注入面挤在一个 `write_authorization(config)` 里

上一批报告 §5.2 的原话是「两个真实装配点没有传 `trust` / `confirmer` / `record_dir`，
**缺的正是那 2 行**」。真的去接的时候会发现"那 2 行"有三个坑：取值必须**两处一模一样**
（否则聊天里能选的档位在定时任务里不存在）、档位必须是**每次写现读**而不是装配期快照
（用户改了档位要立刻生效，与 `TrustConfirmBroker` 同一条口径）、下一批开档时**只许改一个
地方**。所以做成一个返回 dict 的纯函数，两个装配点各自展开：

```python
# 聊天/助手/角色扮演派发
tools.extend(agent_registry(runtime, result_observer=...,
                            write_auth=write_authorization(config)).tools)
# 定时任务
tools.extend(write_tools(root, **agent_tools_module.write_authorization(config)))
```

`trust` 是闭包（`WriteAuthorizer.tier` 每写一次调一次），所以开档批改一行就能变成"读已落盘
的档位"，两个装配点一个字都不用再动。

### 2. 档位为什么**不能**从既有键派生（本批的核心裁决）

任务要求"优先复用既有键"，所以先把这件事查到底。可用的既有键只有两个，都是二值的：

- `chat_agent_write_enabled`：关 ⇒ **写工具根本不挂**（`write_root is None`），谈不到档位；
- `chat_agent_exec_trust_mode`：`confirm`（出厂默认）/ `always`。

也就是说，今天只有**两群**可区分的用户（写开关关着的那一群没有写工具面），而他们今天
**都是** `always`（完全免确认）。三档要落进两群，必然有一群被改行为。两种方向的后果：

| 派生方案 | 默认用户（写开 + 执行逐条确认） | 免确认执行用户（执行 `always`） | 结论 |
|---|---|---|---|
| A：`exec_trust==always` ⇒ 写 `always`，否 ⇒ 写 `confirm` | **每一次写（含新建）都弹确认框**——这是"把功能关掉"，而且 headless 侧直接 `no_surface` | 不变 | **违反最硬的边界** |
| B：`exec_trust==always` ⇒ 写 `workspace`，否 ⇒ 写 `always` | 不变 | 覆盖 / 移动**突然多一次确认**；**定时任务里覆盖写变成 `no_surface` 硬拒**（调度器没有确认卡片）⇒ "到点了自动写文件"静默失效 | 把自动化关掉，同样不可接受 |
| C：任何其它组合 | 至少一侧仍要新增一个三值来源 | 同上 | 派生表达不了，仍要新键 |

本批取的是 **A/B 都不做**：`trust` 恒为 `exec_trust.DEFAULT_WRITE_TRUST`（= 今天的行为）。
理由不是"懒得做"，而是**这两群用户都没有就"写之前要不要问"表达过意见**：开写开关说的是
"能不能写"，开免确认执行说的是"命令要不要问"，把后者当成前者的授权是把一句许可借去当
另一句话。**要真正让用户选到中间档，需要一个用户没表达过的意见的载体**——那就是新键，
必须单独过 `SETTINGS-CHANGE-GATES.md`（§五给出确切改动清单）。

### 3. `confirmer=None`：本批允许的文件里做不出一张写确认卡

聊天侧的确认面在 `pet/chat/exec_confirm.py`（执行确认卡），写确认卡要么复用它（改
`agent_write.py` / 新控件），要么在 `pet/assistant/panel.py` 里注入呈现器——前者的本批禁改，
后者正是另一批在改的文件。所以接线**先接"没有确认面"这一支**：`confirmer=None` 时
`WriteAuthorizer.check` 走 `no_surface` fail-closed（一次都不写、理由可读）。这不是留白，
是**方向上安全的那一侧**：真要开档却没接确认面，用户看到的是"这次没做，去能确认的地方
再做一次"，而不是"悄悄写了"。

### 4. `record_dir=""`：记录面**刻意**留空（这是产品裁决，不是漏了）

`always` 档下"没问就写"的每一次都会落一条 `auto_write` 记录。今天有三条硬事实：

1. **没有消费者**：`write-trust.jsonl` 全仓零读侧（`exec_trust.read_recent()` 读的是
   `exec-trust.jsonl` 且只认 `kind == "auto"`，工具调用本身已经由 `chat-agent-audit.jsonl`
   逐条记过）；
2. **不便宜**：本机实测一次 `append_write_record`（轮转检查 + 追加 + `flush` + `fsync`）
   中位 **1161.85 µs**（n=200，§四），是**每一次写**都要付；
3. **会改默认路径的副作用**：每个默认用户的 `config.dir` 里会凭空多一个文件。

所以本批把参数**接上但值留空**：`write_authorization()` 明确返回 `record_dir=""`，有断言
钉住（`auth["record_dir"] == ""`），并且有一条用例证明"把记录面接上就会真的落证据"
（能力是通的，只是今天不打开）。开档那一批要么同时做读侧（状态对话框），要么就让它空着。

### 5. 不双重拒绝：层次没动，只是内层现在真的会被调用

外层是 `ToolRegistry.run_stream` 里的 `destructive_refusal`（判据：`ToolSpec.destructive`
+ 装配方的 `destructive_confirmed`），内层是 handler 里的 `WriteAuthorizer.check`。
外层先拒 ⇒ 内层一次都不跑（`_authorized` 根本没被调用）；外层放行 ⇒ 只有内层那一句。
本批一个字没改外层，两条路各有用例（§二测试 ⑧）。

### 6. `fs_undo` 不过授权层（本批一字未变）

`write_tools()` 里只有 `fs_write` / `fs_edit` / `fs_move` 三个 handler 包了
`_authorized(...)`；`fs_undo` 的 handler 原样直连。本批只传参数，没有碰这三个包装。
用例：`confirm` 档 + 一个"永远拒绝"的确认面下，`fs_undo` 仍然成功、确认面零调用、
恢复出的字节与原文件相同。

## 四、性能分析

环境：Windows 11 / Python 3.13.7 / PySide6 6.11.2，`QT_QPA_PLATFORM=offscreen`（不涉及
视觉，纯计时）。脚本 `/c/Users/me/AppData/Local/Temp/wt-bench/bench.py`（工作树外，只读临时目录；
主树正在跑全量 ⇒ 读数偏保守）。**中位数 + p90，样本量见每行。**

| 口径 | 实测（中位 / mean / p90） | 频率 | 说明 |
|---|---|---|---|
| `write_authorization(config)`（装配期一次） | **2.50 / 2.76 / 2.60 µs**（n=2000） | 每回合 1 次（聊天）、每次装配 1 次（调度侧按配置指纹缓存） | 含一次 `from . import exec_trust`（模块已加载 ⇒ 只是一次属性查找）+ 建一个闭包 + 一个三键 dict |
| `WriteAuthorizer.tier`（**接线后**） | **0.30 / 0.35 / 0.40 µs**（n=20000） | 每次写 1 次 | 闭包调用 + `exec_trust.write_trust()` 归一化（`str().strip().lower()` + 集合成员） |
| `WriteAuthorizer.tier`（**接线前**，`trust=None`） | **0.10 / 0.15 / 0.20 µs**（n=20000） | — | 对照 |
| **每次写的净增量** | **+0.20 µs** | 每次写 | 占一次 `fs_write` 的 **0.0016%** |
| `fs_write` 端到端（**接线后**） | **12912 / 12982 / 15150 µs**（n=200） | — | 真磁盘写 + 备份 + 审计，路径与本批无关 |
| `fs_write` 端到端（**接线前**） | **13159 / 13237 / 15372 µs**（n=200） | — | 对照：**符号是"接线后更快"** ⇒ 差异在噪声内（第一轮同样两符号相反：12595 vs 12691） |
| `append_write_record`（**本批刻意不启用**的记录面） | **1161.85 / 1244.59 / 1651.70 µs**（n=200） | 每次"免确认写"1 次 | 这是 §三.4 那个裁决的价钱（P7 在它那台机器上量到 941 µs，同一量级） |

**逐条回答模板要求的四个问题**：

- **稳态开销**：一次写多 **0.20 µs**；一次装配多 **2.50 µs**；端到端**测不出**（两个方向都
  出现过，落在 12.6–13.2 ms 的抖动里）。
- **新增路径的成本与触发频率**：`write_authorization` 每回合/每次装配 1 次；
  `tier` 每次写 1 次；默认档位下 `write_decision` 返回 `allow`，**不写记录、不问确认面**，
  所以没有第二条新路径。
- **新增系统调用 / 网络 / 磁盘 / 线程**：**零**。档位判定是纯内存查表；`write_kind_and_target`
  那次 `Path.exists()` 是 P7 的既有成本（"新建还是覆盖"必须问磁盘），本批没有多加一次。
  记录面留空 ⇒ **零新增写盘**（实测：写完两次 `fs_write` 之后 `config.dir` 里既没有
  `write-trust.jsonl` 也没有 `exec-trust.jsonl`，§六）。线程数不变（无新线程/定时器）。
- **内存**：每次装配多一个闭包 + 一个三键 dict（约 200–300 B），随回合结束回收；
  **每次写零分配**（无 list/dict 构造），无累积。

**预估 vs 实测**（分开标注）：

| 项 | 开工前预估 | 实测 | 结论 |
|---|---|---|---|
| 接线后每次写的授权开销 | "< 5 µs，端到端测不出" | **+0.20 µs**，端到端在噪声内 | 预估成立（且比预估小 25×） |
| 装配期新增 | "微秒级，每回合一次" | **2.50 µs** | 成立 |
| 记录面若打开 | "~1 ms/写"（引 P7 的 941 µs） | **1161.85 µs** | 成立（同量级） |
| 默认路径新增磁盘写 | "零" | **零**（两次写之后无记录文件） | 成立 |

## 五、今天用户能不能选到中间档？**不能。还差四件事。**

这是本批必须明确回答的问题，逐条给证据。

**证据 1（代码里没有第二条产生档位的路径）**：
`rg -n "WRITE_TRUST_WORKSPACE|WRITE_TRUST_CONFIRM" pet/` 只命中
`pet/chat/agent_write.py:2202-2203`（**标签文案** `_tier_label`），`pet/` 下没有任何装配点
或 UI 会传 `workspace` / `confirm` 进去。

**证据 2（对任何配置取值都恒为今天那一档）**：参数化用例
（`test_today_the_tier_is_the_default_one_and_never_the_middle_one`）覆盖
`chat_agent_exec_trust_mode` = 缺省 / `confirm` / `always` / 脏值，全部断言
`write_authorization(cfg)["trust"]() == DEFAULT_WRITE_TRUST == "always"` **且 != `workspace`**；
实机回读同样是 `{'trust': 'always', 'confirmer': None, 'record_dir': ''}`。

**证据 3（界面上没有控件）**：`QT_QPA_PLATFORM=windows` 打开助手设置抽屉，扫过全部
`QComboBox` 的选项文本，含「免确认 / 逐条确认 / 工作区内」的选项 **0 个**；「允许写文件」
那一行的展开说明仍然只有一句「写文件现在的授权档位：完全免确认：新建、覆盖、移动都不问…」。

**证据 4（配置里没有键）**：`at.WRITE_TRUST_KEY not in cfg.data`、`_AUTHORIZATION_KEYS`
仍是 `{"chat_agent_exec_trust_mode"}` 单键（`tests/test_write_trust.py` 的既有断言仍绿）。

### 还差什么（开档那一批的确切清单）

按 `docs/SETTINGS-CHANGE-GATES.md` 的准入/准出，新增一个持久设置要交齐契约、TDD、布局与
可访问性、跨平台、视觉与文档五组证据。落到代码上是这四件事：

1. **`pet/config.py`**：`chat_agent_write_trust_mode`
   ①出厂默认 **必须 `always`**（默认改成 `confirm` = 把默认用户的写全变成"要确认"，
   那是关功能不是加固；这条与 `exec_trust.DEFAULT_WRITE_TRUST` 的口径必须一致）；
   ②一支 `_clean_write_trust_mode()`（脏值落 `confirm`，与 `write_trust()` 同一口径，
   别两处各写一套）；
   ③**必须进 `_AUTHORIZATION_KEYS`**——不进这份"已提交快照"，就会出现"界面显示要确认、
   实际没确认"（这正是 2026-10-25 复审 P0-1 那一条）；
   ④`reload()` 的缺键/`null` 收回、`_withdraw_persisted_authorization()`、
   `refresh_persisted_authorization()`、reset 的授权快照更新（按集合迭代，会一起覆盖到）；
   ⑤设置注册表要求的 `domain_id/group_id`、`title/description/search_aliases`、
   `disclosure_level`、`commit_policy`（`immediate`：与执行档位一致，改了就生效，不动
   已装配的工作区）、`migration`（无迁移：缺键 = `always`）、`recovery`。
2. **`pet/chat/agent_tools.py::write_authorization`**：只改 `_tier()` 一行，读**已落盘**的档位
   （`config.persisted_get(WRITE_TRUST_KEY, DEFAULT_WRITE_TRUST)` → `exec_trust.write_trust()`；
   草稿不算授权）。两个装配点不用改。
3. **`pet/assistant/settings.py`**：一行三态控件（文案直接 `exec_trust.write_tier_copy(tier)`，
   别手写第二套措辞），并把 `write_tier_hint()` 从"读 `DEFAULT_WRITE_TRUST`"改成"读当前档位"。
   布局按 `SETTINGS-CHANGE-GATES` §3：三档宽度 / 系统字体 / Tab 顺序 / 明暗主题 / 截图。
4. **确认面（决定开档能不能真的用）**：聊天侧需要一张写确认卡（复用
   `pet/chat/exec_confirm.py` 的确认面形状最省事），并把结果经 `confirmer=(tool, kind) -> bool`
   交进来；**调度侧必须先裁决**——它没有卡片，`workspace`/`confirm` 档下覆盖写会
   `no_surface` 硬拒，即"定时任务里的覆盖写从能用变成不能用"。三种可选裁决：
   （a）调度侧恒为 `always`（诚实但两处不一致，需在设置页明说）；
   （b）调度侧只允许"新建"（`workspace` 语义，覆盖/移动拒）；
   （c）给定时任务一张"创建任务时一次性同意"的授权面（最贵，也最像产品）。
   **本批不做这个裁决**，因为它是产品取舍且没有确认面可用。
   附：`write_authorization` 一旦让档位读配置，`_config_fingerprint`
   （`pet/scheduler/runtime.py`）**必须加一项**，否则"改了档位、缓存的旧注册表还在用旧档"
   ——该 docstring 里已经写了这句提示。

## 六、实机运行记录

### 6.1 接线后的真实装配 + 真实写盘（`QT_QPA_PLATFORM=windows`）

脚本 `/c/Users/me/AppData/Local/Temp/wt-bench/real_run.py`（真 `Config`、真 `build_agent_runtime`、
真 `build_registry`、真 `scheduler.runtime._build_registry`、真磁盘、临时目录），真实输出：

```text
== 1. 聊天/助手派发侧的真实装配 ==
names: ('fs_read', 'fs_list', 'fs_find', 'fs_grep', 'fs_read_many', 'fs_write', 'fs_edit', 'fs_undo',
        'fs_move', 'fs_mkdir', 'fs_copy', 'fs_delete', 'fs_restore', 'fs_batch', 'fs_office_edit',
        'fs_pdf_create', 'fs_document', 'exec_shell', 'schedule_create', ..., 'ask_user')
write_authorization -> {'trust': 'always', 'confirmer': None, 'record_dir': ''}
create: True       overwrite: True
file on disk: 第二次写入
== 2. 定时任务侧的真实装配 ==
names: ('fs_read', 'fs_list', 'fs_find', 'fs_grep', 'fs_read_many', 'fs_write', 'fs_edit', 'fs_undo', 'fs_move') cacheable: True
scheduled write: True
== 3. 有没有弹出任何确认窗口 ==
visible top-level widgets: []
== 4. 新增副作用 ==
cfg dir files: ['chat-agent-audit.jsonl', 'exec-sandbox']
write-trust.jsonl: False      exec-trust.jsonl: False
workspace entries: ['.feiyu-backup', '定时.txt', '验收.txt']
```

用户可见行为：**新建与覆盖都直接完成，没有任何确认窗口弹出**（与今天一致）；
`config.dir` 里没有多出任何文件。

### 6.2 设置页回读 + 截图（`QT_QPA_PLATFORM=windows`，中文字形正常）

```text
hint: 在工作区里新建或改写文本文件。默认开启。 改写有备份、能撤销；… 写文件现在的授权档位：
      完全免确认：新建、覆盖、移动都不问（工作区外的写入一律拒绝，改写有备份、能撤销）。
tier copy in hint: True
combo items mentioning 写授权: []
shot: D:\dsh-pet-wt-cpu\.scratch\write-trust-wiring\settings-windows.png 36997 bytes 940 x 680
```

截图**逐张看过**（940×680）：中文正常、四个分组清晰、「允许写文件」行没有三态控件、
「免确认执行」那行仍写「已生效：逐条确认」。**与 P7 那张截图 md5 相同**
（`899c53c2e8bf3440dc943e860d02dd04`，两者都是 36997 字节）⇒ **本批零视觉改动**，
这也正是"默认行为没变"的界面侧证据。

### 6.3 边界与异常输入探针（**在另一个工作目录**里跑，`cwd=C:\Users\me\AppData\Local\Temp\wt-bench`）

```text
1) 空路径: False fs_no_path | no_surface 吗: False
2) 缺 content（require_args_keys）: False tool_args_mismatch
3) 工作区外路径: False fs_outside_workspace | 越界理由: True
4) 目录当文件写: True
5) write_authorization(None): always
6) write_authorization(瘦替身): always        # 只带 .dir 的替身；本函数今天不碰配置
7) 一个工具都没有时 build_registry: None
8) 档位归一化脏值: ['workspace', 'always', 'confirm', 'confirm', 'confirm']
```

要点：围栏/参数错误**仍然报自己的原因码**，不会被授权层顶成 `no_surface`；
`write_authorization` 对 `None` 与"瘦替身"都不炸（今天完全不读配置）；
没有工具时 `build_registry` 仍返回 `None`。

### 6.4 先红后绿

红（存档 `.scratch/write-trust-wiring/red.txt`，31 KB）：

```text
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_write_trust_wiring.py
FAILED tests/test_write_trust_wiring.py::test_the_chat_assembly_point_consults_the_write_tier
FAILED tests/test_write_trust_wiring.py::test_the_scheduler_assembly_point_consults_the_write_tier
…（共 18 条）
18 failed, 2 passed in 2.97s
```

两条一开始就绿的是 `test_the_default_chat_write_leaves_no_authorization_record` 与
`test_the_default_scheduler_write_needs_no_confirmation`——**它们本来就该是绿的**（默认路径
本来就没有记录、也没有确认面），这两条正是"默认行为逐调用不变"的钉子。

绿：

```text
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_write_trust_wiring.py
21 passed in 2.72s
```

### 6.5 验收（任务给的那条命令，逐字）

```text
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_write_trust.py \
    tests/test_exec_trust.py tests/test_exec_trust_settings.py tests/test_agent_write.py \
    tests/test_agent_tools.py tests/test_tool_metadata.py tests/test_architecture.py
391 passed, 1 skipped in 27.37s
```

**与开工前基线逐字相同**（基线同一条命令：`391 passed, 1 skipped in 28.60s`）⇒ 既有面零回归。

加上本批新文件与调度侧：

```text
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_write_trust.py \
    tests/test_write_trust_wiring.py tests/test_exec_trust.py tests/test_exec_trust_settings.py \
    tests/test_agent_write.py tests/test_agent_tools.py tests/test_tool_metadata.py \
    tests/test_architecture.py tests/test_scheduler_runtime.py
440 passed, 1 skipped in 31.06s
```

相邻切面（`test_agent_directory_ops` / `test_agent_fs_discovery` / `test_agent_settings_hot_reload` /
`test_agent_tools_loop` / `test_agent_tools_k5_fix_round` / `test_tool_retry_policy` /
`test_tool_artifact_verify` / `test_config_schema`）：`281 passed, 1 skipped in 48.49s`。
`python -m ruff check pet/ tests/`：`All checks passed!`

## 七、没做到 / 已知差异（照实写）

1. **中间档今天仍然选不到**（本批裁决）。要么等开档批新增落盘键（§五的四件事），
   要么由别的装配方显式传 `trust="workspace"`（只能测，用户拿不到）。
2. **`pet/chat/agent_write.py` 的 `write_tools()` docstring 现在过时了**：原文
   「``trust``：… **今天没有任何调用点传它**：写授权的落盘键要过
   `docs/SETTINGS-CHANGE-GATES.md`，见报告 §未做到。」本批按要求**没有碰这个文件**
   （上一批刚改完，本批只接线），所以这句现在与事实不符。建议开档批顺手改成
   「两个真实装配点经 `agent_tools.write_authorization(config)` 传入；档位今天恒为
   `DEFAULT_WRITE_TRUST`」。**这是本批唯一已知的文档滞后**，登记在此以免丢失。
3. **写确认面不存在**（`confirmer=None`）：开档批必须一起做，否则一旦档位不是 `always`，
   每一次要确认的写都会 `no_surface` 拒（fail-closed，不会静默放行）。
4. **免确认记录面留空**（§三.4）：零消费者 + 1162 µs/写 ⇒ 本批不启用。开档批若要用，
   得同时做读侧（状态对话框），否则就是给每次写白付一次 `fsync`。
5. **拒绝前仍会先发一条 `start` 播报**（P7 报告 §5.3 的既有差异，本批未处理）：
   写授权在 handler 里、`start` 在它之前。对默认档位没有影响（默认不问）。
6. **全量 pytest 未跑**（主树正在跑，禁止；且争用会污染双方读数）；**`python -m pet` 未跑**（禁止）。
   实机验证用的是真 `Config` / 真注册表 / 真磁盘 / 真 `QApplication`（`windows` 平台）的脚本，
   不是 mock。

## 八、别的批次可能踩到的冲突点

1. **`agent_registry()` 多了一个关键字 `write_auth=None`**（`pet/chat/agent_tools.py:2333`）。
   默认 `None` ⇒ 旧行为；直接调它的既有位置（`tests/test_agent_write.py`、
   `tests/test_agent_directory_ops.py`、`tests/test_agent_pdf.py` 等）**一处都不用改**。
   若别批也在 `write_tools(write_root, roots)` 这一行加东西，冲突点在
   `write_tools(write_root, roots, **(write_auth or {}))`（已改写）。
2. **`scheduler.runtime._build_registry` 的 `write_tools(root)` 调用变成带 kwargs 的版本**，
   并且 `_config_fingerprint` 的 docstring 那一条被改写（同一个 docstring 上的文案改动会撞）。
3. **新文件 `tests/test_write_trust_wiring.py` patch 的是 `at.write_authorization`**
   （模块属性名）。改名/搬走这个函数会让 21 条里的 12 条同时红——那也是"接线断了"的正确信号，
   但要记得同步改。
4. **`WRITE_TRUST_KEY = "chat_agent_write_trust_mode"` 是本批**唯一**给出这个名字的地方**
   （`pet/chat/agent_tools.py:2210`）。开档批若改用别的键名（例如
   `chat_agent_write_trust`），必须同时改这个常量与设置页/配置层，别只改一处。
5. **写授权与执行授权是两个档位**，别把 `chat_agent_exec_trust_mode` 当写授权的代理
   （§三.2 的 A/B 两方案就是这条坑的两个出口）。
6. **本批留下的证据文件**：`.scratch/write-trust-wiring/red.txt`（先红输出）、
   `.scratch/write-trust-wiring/settings-windows.png`（实机截图，与
   `.scratch/write-trust/settings-windows.png` md5 相同）。别批清理 `.scratch` 时别删，
   报告指向它们。
7. **`tests/test_write_trust.py`（P7 的 48 条）一个字没改**：它测的是内核（`write_tools` 层），
   本批测的是接线（装配层）。两边不要合并成一份，否则"内核对不对"与"接上了没有"又混在一起。
