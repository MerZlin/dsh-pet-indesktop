# 定时任务联网工具真挂上、缓存不钉失败、播报凭据与场景卡漏检、加载期参数契约（2026-10-24）

> **基线**：`878383a2`（合并 `723fdb00` 的 `fs_move` 事务面上一轮修复之后）
> **提交**：`000acb90`（六项修复本体），并入 `59587a30` 的合并提交
> **分支**：`fix/45-fix2-write`　**日期**：2026-10-24
> **范围**：9 个文件（实现 4、测试 5），另加本文档
> **关联**：同批合并进来的 [`fs_move` 事务面第三轮修复](PR-REPORT-FS-MOVE-TXN2-2026-10-24.md)、
> 定时任务工具面上一批 [`定时任务补写记忆`](PR-REPORT-SCHEDULER-MEMORY-2026-10-24.md)
> （本轮修的 `character` 缺失 fail-closed 就是那一批定下的）、
> [`agent 干活过程的固定角色播报`](PR-REPORT-AGENT-PROGRESS-PERSONA-2026-10-24.md)
> （本轮改的 `target_of` / guard 就在那条链路上）。

> **本报告是补写的**：`000acb90` 是一批**行为变更**（新增错误码、改工具面装配、
> 改播报目标派生），合入时没有随交付证据，也没在 `docs/INDEX.md` 登记——按
> [`../AGENTS.md`](../AGENTS.md) 的 Delivery evidence discipline 属于未完成。
> 补写时**一律按代码事实重建**：每条结论都指到 `file:line` 或实测输出，不抄提交
> 说明的意图描述；提交说明与实测不符的地方如实登记在第六节。

## 一、核心特性

六个缺陷全部是**「看起来在工作、实际没工作」**这一类：能力表放行而工具面没装、
缓存把失败钉死、检测器在错误的时机跑、判据比真实文件系统宽松、参数契约只在新任务
上生效。没有一项是新增功能。

| # | 缺陷（旧行为） | 修后行为 |
|---|---|---|
| 1 | `runtime` 读 `getattr(config, "web_search", None)`，而真实 `Config` **没有**这个属性（`hasattr(Config, "web_search") is False`，实测）→ 永远 None。用户开了联网搜索，定时任务里**从来没有** `web_search` / `web_fetch`；创建期能力表照样放行，到点必 `failed/tool_error` | `_web_settings(config)` 走真入口 `config.chat_settings().web_search`；配置指纹由 2 项扩到 6 项（`enabled`/`fetch_pages`/`engine`/`max_results`/`api_key_ref`/`api_key` 摘要），并给两个测试替身加「不许比真货多出属性」的同形守卫 |
| 2 | 注册表缓存无条件写入：一次瞬时装配失败（`None`）或降级装配（少了记忆一族与红线网关）被**永久**钉住，环境恢复后也永远拿不到完整工具面 | `_build_registry` 返回 `(registry, cacheable)`；异常 → `(None, False)`、记忆路径降级 → `(registry, False)`、其余（含**有意的** fail-closed）→ `(registry, True)`；只有「成功且完整」进缓存 |
| 3 | 播报目标**先截断再判凭据**：`github_pat_` 需 ≥20 位后缀、`AIza` 需 35–40 位，截成 24 字之后检测器再也认不出来 → 凭据**前半段**进 `ChatMessage.activity`（那些行会落盘） | `_credential_free` / `_safe_target` 在**原始值**上先判再截，命中即整段留空；`target_of` 的每个分支（`web_search.query` / `exec_shell.recipe_id` / `_basename` 的路径 / `_host_only` 的整个 URL）统一走这道闸 |
| 4 | 场景卡分隔符只有 `\r\n\t`：`海底咖啡馆 窗边有红桌子` 这种**空格**分段的卡片 `_collapse` 只折空白不拆分，播报只泄露其中一段就照样放行 | `_GUARD_SPLIT_RE` 补普通空格与全角空格 `\u3000`；片段折叠后不产生空片段；4 字片段阈值不变 |
| 5 | `valid_character_id` 复用的 `_safe_component` 只拒 `空 / . / .. / 分隔符 / 盘符 / ord<32`：`CON`、`CON.txt`、`COM1`、`shenshen.`、DEL、U+200B、`a<b` 全部放行（实测）→ 任务创建成功、到点写不进记忆，或两个 id 落进同一个目录 | `model.py` 里加一层更严的 Windows 文件名判据（保留设备名按**主干**比对、尾点、`unicodedata.category ∈ Cc/Cf/Cs/Co/Cn`、`<>"|?*`）；**不动** `pack_download._safe_component` |
| 6 | 从磁盘加载的旧任务不重新过 `build_task`：`fs_write` 的旧 args 是 `{"path","text"}`，工具读 `content` 拿不到就返回空串 → **清空已有文件并报成功**（实测 0 字节 + `ok=True`） | 新增 `runtime._args_contract_problem`，执行前对着**真实** `ToolSpec.parameters` 双向核对（少 `required` 键拒、多 schema 不认识的键也拒），挂在 `make_tool_runner` 的唯一执行口，返回新错误码 `tool_args_mismatch` |

**红线 / 不变量**：

- 播报目标**不含凭据的任何片段**，包括前缀与「截断后剩下来的那半段」；宁可这一行不带
  目标，也不做部分涂抹。
- 工具面的缓存**只加速成功**，不许把「这次装不上」变成「以后都装不上」。
- 加载期参数契约只**拒绝**，不改写、不补缺省值——缺省值不是用户确认过的那个值。
- 角色 id 判据可以更严，但不许把真实在用的 id 误杀（`shenshen` / `big_blue_fat_fish` /
  `COM0` / `CONSOLE` / `fish.2` / `a b` 实测全部仍为合法）。
- 不改 `pet/pack_download.py`：`_safe_component` 服务于角色包安装（`id`/`variant`/`version`
  直接拼进安装路径），收紧它的影响面与「角色目录命名」不是同一件事。

## 二、修改文件说明

`git show 000acb90 --numstat`：

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/scheduler/runtime.py` | +134 / −17 | `_web_settings` / `_key_digest` 新增；指纹 2→6 项；`_build_registry` 与 `_memory_face` 改返回二元/三元组；新增 `_args_contract_problem` 并接到唯一执行口 |
| `pet/chat/agent_progress.py` | +56 / −13 | `_credential_free` / `_safe_target` 新增；`_basename` / `_host_only` / `target_of` 三处改为「先判后截」；`_GUARD_SPLIT_RE` 补空格与全角空格；`REASON_TEXT` 加 `tool_args_mismatch` 一行 |
| `pet/scheduler/model.py` | +42 / −1 | 新增 `_RESERVED_DEVICE_NAMES` / `_ILLEGAL_NAME_CHARS` / `_FORBIDDEN_CHAR_CATEGORIES` / `_is_reserved_device_name`；`valid_character_id` 加四条判据 |
| `scripts/agent_acceptance_scenarios.py` | +20 / −6 | 验收替身 `_AcceptanceConfig` 去掉幻影 `.web_search`，改为绑定真实 `Config.get` + `chat_settings()` |

逐项（函数级）：

1. **`_web_settings(config)`**（`pet/scheduler/runtime.py:121`）：唯一真入口。两级容错都
   **只降级不抛**——没有 `chat_settings`（`getattr(..., None)` 不可调用）或调用抛异常，
   都记一条 `log.warning` 并返回 `None`（=不挂联网工具）。理由：读设置失败不该连带
   整个工具面（`fs_*` / 写 / 记忆）装配失败。
2. **`_key_digest(value)`**（`runtime.py:108`）：`sha256(str(value))[:12]`。
3. **`_config_fingerprint`**（`runtime.py:148`）：原来 2 项联网维度（`enabled` /
   `fetch_pages`）扩到 6 项（再加 `engine` / `max_results` / `api_key_ref` / `api_key` 摘要）。
4. **`make_tool_runner`**（`runtime.py:187`）：缓存写入条件从「直接 `cache[key] = registry`」
   改为「`registry is not None and cacheable`」；`runner()` 在 `registry.run` 之前插一次
   `_args_contract_problem`，不成立就 `return False, "tool_args_mismatch", problem`。
5. **`_args_contract_problem(registry, name, args)`**（`runtime.py:241`）：在 `registry.tools`
   里按名字找 `ToolSpec`，取 `parameters`，算 `missing = set(required) - present` 与
   `extra = present - set(properties)`；未知工具名与没有 dict schema 的工具**不判**
   （`registry.run` 自己有 `unknown_tool`；没有 schema 无从判）。返回的正文只含**键名**，
   不含值——错误信息本身不许成为第二条泄露通道。
6. **`_build_registry`**（`runtime.py:283`）→ `tuple[object | None, bool]`。
7. **`_memory_face`**（`runtime.py:333`）→ `(tools, lesson_source, memory_ok)`。
8. **`_credential_free(raw)` / `_safe_target(raw, limit)`**（`pet/chat/agent_progress.py:245`）：
   原始值先过 `_credential_kind`（复用 `memory.credential_kind` 的同一张形态表，惰性
   import；检测器自己抛异常时按**命中**处理并留痕）。
9. **`_basename` / `_host_only` / `target_of`**：三处都在拿到原始值的第一时间过闸。
   `_basename` 判的是**传进来的整条路径**（挡住「文件名本身是凭据」与
   `/home/u/<凭据>/notes.txt` 这种把凭据摆在上一段里的形态）。
10. **`_GUARD_SPLIT_RE`**（`agent_progress.py:106`）：字符类补 ` ` 与 `\u3000`。
11. **`valid_character_id`**（`pet/scheduler/model.py:244` 起）：在原有
    「长度 / 原样即规范 / `_safe_component`」之上加四条：尾点、保留设备名（`CON.txt` 按
    主干 `CON` 比对，不收扩展名）、`<>"|?*`、Unicode 类别 `Cc/Cf/Cs/Co/Cn`。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_scheduler_runtime.py` | +222 / −19 | 7 个新用例（S-WEB 3 / S-CACHE 2 / S-ARGS 2）；替身 `_Config` 重写为「逐字借用真实 `Config.get` / `chat_settings`」 |
| `tests/test_chat_agent_progress.py` | +88 / −2 | 3 个新用例：先判后截、正常目标反证、空格分段 guard |
| `tests/test_scheduler_model.py` | +35 / −0 | 1 个新用例：16 个非法 id 全拒 + 7 个真实 id 不误杀 |
| `tests/test_agent_acceptance_runner.py` | +19 / −0 | 1 个新用例：验收替身同形守卫 |
| `tests/scheduler_harness.py` | +34 / −1 | `config_double_extra_attributes()` 同形守卫公共实现；`tool_action()` 只给 schema 里真有 `path` 的工具补默认值 |

新增 `def test_` 共 **12 个**（实测：`git show 000acb90 -- tests/ | grep -c '^+.*def test_'`
记 12 条；提交说明写「新增 14 例」，对不上，见第六节第 1 条）。

新增用例与缺陷的对应：

| 用例 | 钉什么 |
|---|---|
| `test_the_config_double_has_no_attribute_the_real_config_lacks` | 替身不许提供真实 `Config` 没有的属性（空集豁免） |
| `test_the_acceptance_config_double_has_no_attribute_the_real_config_lacks` | 同上，验收替身那一份 |
| `test_the_real_config_mounts_the_web_tools_the_user_enabled` | **用真 `Config`** 跑装配：开联网 → 有 `web_search`/`web_fetch`；`fetch_pages=False` → 只 `web_search` |
| `test_web_settings_are_part_of_the_cache_fingerprint` | 关掉联网后旧注册表作废（探针 = 空搜索词，见第五节「未验」） |
| `test_a_transient_assembly_failure_is_retried_on_the_next_call` | 瞬时失败不钉住（第二次真的写进记忆文件） |
| `test_a_degraded_memory_face_is_not_cached_forever` | 降级装配不钉住（恢复后第二次成功） |
| `test_a_tool_call_with_a_key_the_real_schema_does_not_know_is_refused` | 多余键 + 缺必填键都拒，且一个字都不落盘 |
| `test_a_legacy_fs_write_task_loaded_from_disk_cannot_empty_the_file` | 真调度器 + 真盘：旧任务被拒成 `failed/tool_error`，已有文件内容不变 |
| `test_a_target_is_checked_for_credentials_before_it_is_clipped` | 7 种参数形态 + 三段播报行都不含凭据片段 |
| `test_normal_targets_still_show_up_after_the_credential_gate` | 反证：正常目标照旧显示（含长搜索词仍按 24 字截断） |
| `test_guard_splits_on_plain_spaces_too` | 空格 / 全角空格分段；不产生空片段；3 字片段不单独判越界 |
| `test_character_ids_must_also_be_legal_windows_directory_names` | Windows 名字判据 + `build_task` 返回 `REJECT_SCHEMA_INVALID` |

### 未改动（故意）

- **`pet/pack_download.py:_safe_component`**：一行未动。它挡的是「角色包安装路径越界」
  （`/ \ :`、`..`、`ord<32`），收严它会连带改掉素材包的安装行为；本批要的是「角色目录
  命名」更严，所以在 `model.py` 上另加一层，`_safe_component` 仍是最后一道共用兜底。
- `pet/chat/memory.py` 的 `credential_kind` **形态表本身**：一行未动。播报侧只是改为在
  正确的时机调用同一个检测器——两家各写一份阈值正是这类漏检的来源。
- `pet/chat/web_search.py`：未动。`resolve_api_key()` 本来就**每次搜索都解析**
  （`web_search.py:229`），所以 SecretStore 里的 Key 轮换不需要重建注册表（见第三节第 4 条）。
- `pet/scheduler/policy.py` 的能力表：未动。本轮修的是「表里收了但装不上」，不是表本身。

## 三、实现要点与取舍

1. **为什么指纹要把整份 `WebSearchSettings` 盯住**：`_web_tools(config, settings)` 把
   **整份设置对象闭包**进 `search()` / `fetch()`。只看 `enabled`，用户把引擎从
   `baidu` 换成 `tavily`（要 API Key）之后，缓存命中的旧注册表里闭包的是**旧设置**，
   于是继续用旧引擎、旧 Key、旧条数——形状上「设置生效了」，实际一个字节没变。实测六项
   逐项都能把指纹改掉（见第五节 5）。
2. **为什么 `api_key` 只进摘要不进明文**：`_config_fingerprint()` 的结果是**字典键**，
   常驻内存，也可能出现在断言/诊断输出（`repr` 一次就带出来了）。这里要回答的问题只是
   「换了没有」，不是身份认证；12 位十六进制足够，碰撞的后果仅是「沿用旧 Key」——
   与完全不加这一项等价，所以它**不是**一条新的安全边界。实测：指纹元组里检索不到明文。
3. **为什么 `api_key` 摘要仍然必要**（即 SecretStore 轮换之外的那一半）：闭包里存的是
   `settings` 对象，`resolve_api_key()` 每次调用都重新读 SecretStore（所以那一半自动新鲜），
   但它的**兜底**是 `settings.api_key`——那个明文值被闭包冻住了。用户改掉设置里的明文
   Key 而指纹不变，就会出现「设置里明明是新的，定时任务还在用旧的」。
4. **为什么 `character` 缺失算「可缓存」**：可缓存与否的判据不是「结果是否完美」，而是
   **失败的原因会不会自己消失**。`character=""` 是任务定义里没有角色——**等多久都不会
   变成有**，重装配只会得到同一份结果，缓存它是正确的。反之「磁盘抖了一下」「会话目录
   暂时不可读」是**环境**状态，会恢复，钉住它就是永久降级。
5. **为什么降级装配仍然「可用」**：记忆路径解析失败时 `_build_registry` 返回**可用的**
   注册表（`fs_*` 照旧），只是 `cacheable=False`。失败方向取「还能干活」，而不是
   「什么都不给」。
6. **为什么空工具面不缓存**：`if not tools: return None, memory_ok` —— 这个 `(None, True)`
   是可达的（配置里什么都没开 + 没角色），语义是「没有可挂的工具」而非「环境有问题」。
   但 `registry is None` 时缓存条件不成立，所以它每次调用都会重装配一次。代价是
   一次装配/调用，只在「全关」这种配置下发生；不给它单独开一条缓存分支，是为了让
   缓存只有一条判据。
7. **为什么凭据闸是「整段留空」而不是「涂掉命中部分」**：涂抹要精确知道命中区间的边界，
   而形态表给的是**模式**不是区间；涂不干净比不涂更危险（残留片段照样是凭据）。
   代价见第六节第 3 条：`web_fetch` 的 URL 里带 token 时，连主机名一起不显示了。
8. **为什么 `_basename` 判的是整条路径**：`/home/u/github_pat_xxx/notes.txt` 的末段是
   干净的 `notes.txt`，只判末段等于把上一段里的凭据放出去。
9. **为什么设备名按「主干」比对**：Windows 的 `CON.txt` 仍然是 `CON` 设备，扩展名不算数。
   判据用 `str(name).split(".", 1)[0].strip().upper()`；`COM0` / `CONSOLE` / `lpt` 因此
   不受影响（实测仍合法）。
10. **为什么用 `unicodedata.category` 而不是枚举码位**：要挡的是**类别**——控制符、
    格式符、代理项、私用区、未分配。枚举码位永远漏（新的格式字符不断出现），按类别
    判天然覆盖 `Co`（私用平面 `U+F0000` 实测被拒）与 `Cn`。
11. **为什么参数契约校验只拒不改**：缺 `content` 时能"补"的唯一值是空串，而那正是缺陷
    本身（清空文件）。校验只允许「按用户写下的参数执行」或「明确失败」。
12. **为什么拒「多余键」**：`{"text": "结论"}` 这种形态，静默忽略等于按缺省值跑，而用户
    以为它写的是那句话——**错误的成功**比失败更贵。所以与「缺必填键」同等对待。

## 四、性能分析

**方法**：`.scratch/bench_web_fingerprint.py`（一次性脚本，`.scratch/` 已 gitignore，
不进库；全文见第七节复跑命令）。
环境：Windows 11（`Windows-11-10.0.26300-SP0`）、CPython 3.13.7、`QT_QPA_PLATFORM=offscreen`。
**测量时同机另有主树的全量 pytest 在跑**（`tasklist` 实测 4 个 `python.exe`，其中 1 个
占用约 **3.8 GB**）——绝对数字偏大，比值与量级仍可用；A/B 一格因此被噪声吞掉（如实登记）。

| 指标 | 实测（中位） | 区间 | 样本 | 归属 |
|---|---|---|---|---|
| `_config_fingerprint`（改后，走 `chat_settings()`） | **9.508 µs** | 9.265 – 12.582 | n=20 000 × 5 组 | 新增成本 |
| `_config_fingerprint`（改前，`getattr` 幻影属性） | **0.775 µs** | 0.760 – 0.780 | n=20 000 × 5 组 | 基线 |
| ↳ 增量 | **+8.734 µs**（+1127%） | — | — | 新增 |
| `config.chat_settings()` 本身 | **8.063 µs** | 7.941 – 8.278 | n=20 000 × 5 组 | 既有函数（新被调用） |
| `runtime._web_settings(config)` | **8.387 µs** | 8.072 – 8.975 | n=20 000 × 5 组 | 新增 |
| `_args_contract_problem(registry, 'fs_read', {...})` | **1.381 µs** | 1.371 – 1.412 | n=20 000 × 5 组 | 新增 |
| 暖工具调用 `runner('fs_read')` 总耗时 | **1.767 ms** | 1.752 – 1.837 | n=2 000 × 5 组 | 既有（任务执行） |
| ↳ 指纹占比 | **0.54%** | — | — | — |
| ↳ 契约校验占比 | **0.08%** | — | — | — |
| A/B（把指纹换回改前形状，同一次暖调用） | 1.792 ms | 1.726 – 1.822 | n=2 000 × 5 组 | — |

**A/B 读数不可用，如实记录**：A/B 差为 **−25.3 µs（−1.41%，方向相反）**，而单项增量只有
**+8.7 µs**——差值的量级被同机负载噪声（±1.4% 即 ±25 µs）完全盖住。所以「暖调用里指纹
占多少」只能由**隔离测量相乘**得到：9.508 µs ÷ 1 767 µs = **0.54%**，不能由 A/B 直接读出。

**调用频率（探针实测，不是推断）**：`.scratch/probe_fingerprint_calls.py` 把
`_config_fingerprint` 包成计数器，跑真调度器（`tests/scheduler_harness.Harness` + 真
`make_tool_runner`）：

```
装配 + reload 之后 fingerprint 调用次数 = 0
① 200 拍空转（未到期）后次数 = 0（增量 0）
② 跨过到期点执行一次之后次数 = 1（增量 1）
③ 再 200 拍空转后次数 = 1（增量 0）

   审计文件 scheduler-audit.jsonl（1126 字节）:
     event=occurrence_due status=None code=None
     event=occurrence_dispatched status=None code=None
     event=occurrence_end status=executed code=ok

结论：空转 400 拍 fingerprint 调用增量 = 0
      一次工具执行 += 1
```

即：**tick 空转一次都不碰**（`_config_fingerprint` 只从 `_registry()` 进，而 `_registry()`
只在 `runner()` 里调；`runner()` 经 `service._run_tool` 只在动作**真的执行**时被调，
`service.py:1230`）。触发频率 = 用户让定时任务执行工具动作的次数，不是每拍、不是每帧。

**逐条回答**：

- **稳态开销有没有变化**：没有。不新增线程、定时器、watcher；空闲（tick 空转）时
  `_config_fingerprint` 调用数为 0（上表实测），CPU 增量为 0。
- **新增路径的绝对成本与触发频率**：每次工具**执行** +8.734 µs（指纹）+1.381 µs（契约），
  合计约 **+10.1 µs**，占一次暖工具调用的 **0.62%**；触发频率 = 工具动作执行次数。
  定时任务的动作最短间隔是分钟级，这个量级不进入任何可感知区间。
- **有无新的系统调用 / 网络 / 磁盘 / 线程**：都没有。`chat_settings()` 是纯内存解析
  （`data["chat"]` → `WebSearchSettings.from_dict`），指纹本身不做 stat、不读盘
  （这是 `_config_fingerprint` docstring 里既有的纪律：解析路径要 stat 磁盘，所以指纹取
  原始配置值）；`_key_digest` 是纯 CPU 的 sha256 of 一个短字符串。契约校验只遍历
  已在内存里的 `registry.tools`。
- **内存有没有增长**：注册表缓存仍是「每个 `(角色, 指纹)` 一份」，判据没变；变的是
  **指纹的维度变多**（引擎/条数/Key 摘要都会产生新键）。用户频繁换引擎或换明文 Key
  时，缓存条目会比以前多几条（每条是一个注册表对象），量级与「换配置的次数」同阶。
  缓存**从不淘汰**是既有属性（本轮没动），见第六节第 5 条。
- **可选优化方向（未实现，明确不做）**：把 `ChatSettings` 按 `Config` 缓存（配置写完时
  失效），或在 `_web_settings` 上做一层 `(id(config), 配置代际)` 的记忆化，可把这
  ~8.0 µs 的大部分省掉。**本轮不实现**：实测占比 0.54%，而缓存一份可变设置对象会引入
  「改了设置但缓存没失效」的新一类缺陷——那正是本批第 1 项要消灭的形态。

## 五、实机运行记录

全部在本机真环境跑（真 `Config`、真文件、真调度器；不是 CI、不是 mock 的文件系统）。
对照脚本 `.scratch/probe_before_after.py` 把 `878383a2` 那一版源文件用 `git show` 取出、
以 `__package__ = pet.chat / pet.scheduler` exec 成临时模块，与当前实现**逐条并排**比。

**1. 联网设置的死代码属性（根因前提）**：

```
hasattr(Config, 'web_search') = False
getattr(Config(base=...), 'web_search', None) = <无此属性，返回缺省 None>
chat_settings().web_search 形状 = WebSearchSettings(enabled=False, engine='baidu',
    api_key_ref='websearch/api', api_key='', max_results=5, fetch_pages=True)
```

**2. 凭据「先截还是先判」的真实泄露（改前红 / 改后绿）**：
样本 `github_pat_` + 32 位随机串（长度 43）、`AIza` + 38 位（长度 41）；
`_QUERY_CHARS=24`、`_TARGET_CHARS=32`。

```
  web_search  改前='github_pat_A1b2C3d4E5f6G…'      改后=''           ← 改前泄露
  web_search  改前='查一下 AIzaSyAb7C9d2E4f6G8h…'   改后=''           ← 改前泄露
  exec_shell  改前='github_pat_A1b2C3d4E5f6G7h8I9j0K…' 改后=''       ← 改前泄露
  fs_read     改前='github_pat_A1b2C3d4E5f6G7h8I9j0K…' 改后=''       ← 改前泄露
  fs_list     改前='github_pat_A1b2C3d4E5f6G7h8I9j0K…' 改后=''       ← 改前泄露
  fs_write    改前='github_pat_A1b2C3d4E5f6G7h8I9j0K…' 改后=''       ← 改前泄露
  web_fetch   改前='example.com'                    改后=''
  fs_move     改前='github_pat_A1b2C3d4E5f6G7h8I9j0K… → note.txt'  改后='note.txt'  ← 改前泄露
  → 改前泄露 7/8 条；改后泄露 0 条
  → 正常目标反证：'明天天气 北京' / 'a.com'
```

`web_fetch` 那一条改前**没有**泄露（`_host_only` 只留主机名），改后反而**整段留空**——
这是有意的保守方向，见第六节第 3 条。

**3. 场景卡空格分段（改前红 / 改后绿）**：

```
  card='海底咖啡馆 窗边有红桌子'       line='我正在海底咖啡馆翻资料'  改前='我正在海底咖啡馆翻资料'  改后=''
  card='海底咖啡馆\u3000窗边有红桌子'  line='我在海底咖啡馆等你'      改前='我在海底咖啡馆等你'      改后=''
  改前片段表: ('海底咖啡馆 窗边有红桌子',)
  改后片段表: ('海底咖啡馆 窗边有红桌子', '海底咖啡馆', '窗边有红桌子')
```

**4. 角色 id：Windows 名字（改前红 / 改后绿）**：

```
  'CON'            改前=True  改后=False  ← 改前放行
  'con'            改前=True  改后=False  ← 改前放行
  'CON.txt'        改前=True  改后=False  ← 改前放行
  'COM1'           改前=True  改后=False  ← 改前放行
  'LPT9'           改前=True  改后=False  ← 改前放行
  'shenshen.'      改前=True  改后=False  ← 改前放行
  'x\x7f'          改前=True  改后=False  ← 改前放行
  'she\u200bnshen' 改前=True  改后=False  ← 改前放行
  'a<b'            改前=True  改后=False  ← 改前放行
  'a|b'            改前=True  改后=False  ← 改前放行
  反证（真实 id 不许误杀）：shenshen / big_blue_fat_fish / COM0 / CONSOLE / lpt /
                            fish.2 / a b —— 改前改后全部 True
```

**5. 指纹对六项联网设置逐个敏感（实测）**：

```
base 指纹: (... , True, True, 'baidu', '5', 'websearch/api', '', None, True)
换明文 api_key 后整体变化 = True
换引擎后整体变化 = True （engine 位: tavily）
换 api_key_ref 后整体变化 = True
换 max_results 后整体变化 = True
换 fetch_pages 后整体变化 = True
指纹里出现明文 'sk-proj-oldkey0123456789' = False
指纹里出现摘要 = 99709dff46b7
```

指纹元组第 11、12 位是 `timeout` / `verify_ssl`：真实 `Config` 两者都没有 → 取
`None` / `True`（`_web_tools` 自己的缺省值 20 秒夹取 / 校验证书）。留着这两项是为了
「将来把 runner 接到 provider 形状的 config 上」时不漏键。

**6. 加载期参数契约：真实的数据破坏被挡住**：

```
① 绕过契约校验直接 registry.run: ok=True code='' 正文='…已写入：C:\Users\me\AppData\Loca'
   目标文件现在是 '' （0 字节）
   → 已有内容被清空 = True
② 走执行前契约校验: ok=False code='tool_args_mismatch'
   正文='fs_write 的参数与工具契约不符：缺少 content，不认识 text'
   目标文件现在是 '原有内容不能被清空\n'（未被改动）
```

①就是缺陷本体：**清空已有文件并报成功**。②是修后行为。

**7. 门禁（本工作树实测）**：

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_scheduler_runtime.py tests/test_chat_agent_progress.py \
  tests/test_scheduler_model.py tests/test_agent_acceptance_runner.py
→ 100 passed（收集 100）

再加 6 个调度器相邻文件（engine / service / timeline / tools / todo / panel）：
→ 249 passed
```

**8. 未验（必须说清楚的空白）**：

- **真联网搜索一次都没有实际发出请求**。联网工具「挂上了」的证据是**间接**的：空搜索词
  在发请求**之前**就被 `web_empty_query` 拒掉（`test_web_settings_are_part_of_the_cache_fingerprint`），
  没挂上时同一个调用返回 `unknown_tool`；以及 `_build_registry` 的工具名集合里有
  `web_search` / `web_fetch`。**没有**一条证据证明「百度/必应/tavily 真的返回了结果」——
  那需要真发 HTTP（会打到第三方站点），本轮没做。
- **没有真 GUI 截图**：本批没有界面改动（播报行与错误码是数据层），且主树在跑全量 pytest，
  没有开 GUI 会话。
- 用户可见行为的确认：**没有**用户操作路径的现场观察。播报行、`tool_args_mismatch` 文案、
  角色 id 拒建的可见效果，全部来自数据层断言与审计行，不是屏幕上的截图。

## 六、如实登记（未核实 / 未验 / 已知局限）

1. **提交说明里两个数字与本轮实测对不上，如实并列**：
   - 提交说明写「聚焦用例 **282 passed / 1 skipped**（含新增 **14** 例）」。本轮实测：
     4 个直接改动的测试文件 **100 passed**；再加 6 个调度器相邻文件 **249 passed**；
     新增 `def test_` 用 `grep -c` 数出 **12 个**。**282 / 1 skipped / 14 例三个数字都
     没有复现**——提交当时的聚焦集合没有记录，无法确认是哪几个文件；`1 skipped` 在本机
     （`QT_QPA_PLATFORM=offscreen`）也没出现。这三个数字作「引用自提交说明，未核实」处理。
   - 提交说明写「ruff 全绿」「`git diff --check` 干净」「`agent_acceptance.py --layer offline`
     完成率 100% / A-SCHED-04 pass」：**本轮没有再跑**这三项（补写报告不改代码，且
     `--layer offline` 会占用较大机器资源、与主树全量 pytest 争用）。
2. **`web_fetch` 的目标比以前少信息**：URL 查询串里带凭据形态时，改前显示主机名
   （`example.com`），改后**整段留空**（一行「正在阅读」不带目标）。这是有意的保守方向
   （保守方向应是「这条播报不带目标」而不是「只留主机名所以随便放」），但确实是一次
   **可见的信息减少**，登记在此以便产品侧知情。
3. **凭据闸可能误杀正常目标**：`_credential_kind` 是形态表 + fail-closed（检测器抛异常
   按命中处理）。一个恰好长得像凭据的正常搜索词会让那一行不带目标。误杀代价是「少显示
   一个目标」，不是丢数据。
4. **SecretStore 里的 Key 轮换不改变指纹**（也不需要）：`web_search.py:229` 每次搜索都
   调 `settings.resolve_api_key()` 重新读 SecretStore，所以轮换自动生效。指纹里的
   `api_key` 摘要管的是**明文兜底字段**（被闭包冻住的那一份）。如果将来把
   `resolve_api_key()` 改成闭包时解析一次，这条不变量就会被破坏——那时指纹必须改。
5. **注册表缓存从不淘汰**（既有属性，本轮未改）：每个 `(角色, 指纹)` 一份，进程内常驻。
   指纹维度变多意味着换配置会产生更多条目。量级与「换配置次数」同阶（每条一个注册表
   对象），但**没有上限**。
6. **契约校验只覆盖有 `parameters` 的工具**：没有 dict schema（或不在 `registry.tools` 里）
   的工具直接放行。当前 `_fs_tools` / `_web_tools` / `write_tools` / `_memory_tools` 都有
   schema，但这是**约定**不是结构保证。
7. **契约校验不知道「语义上必填、schema 上可选」的参数**：例如某个参数缺省值有副作用，
   契约成立但语义不成立时它拦不住。它只解决「参数名对不上」这一类。
8. **本批未覆盖的相邻面**：`memory_forget` 的旧参数形态、`screen_*` 工具的加载期契约、
   `exec` 类动作的 args（走 `policy` 不是 `ToolSpec`）都**没有**过
   `_args_contract_problem`。`UNMOUNTED_TOOLS` 里的工具在创建期就被拒，不受影响。
9. **未跑全量 pytest**：主树另有全量在跑（`tasklist` 实测同机 4 个 `python.exe`，其一
   约 3.8 GB）。按 `AGENTS.md`「聚焦 + 相关文件」的例外执行，理由：本批没有改持久化格式
   （`WebSearchSettings` 字段一个没增）、没有改 `pet/` 的公共接口签名（`_build_registry`
   是包内私有，调用点已全部同步），错误码只增 `tool_args_mismatch` 一个（`REASON_TEXT`
   同步加了一行）。
10. **未 push / 未开 PR / 未打 tag**；本轮补写报告只新增文档与 `docs/INDEX.md` 一行。

## 七、复跑命令

```bash
cd /d/dsh-pet-wt-fix2-write

# 聚焦（4 个直接改动的测试文件）
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_scheduler_runtime.py tests/test_chat_agent_progress.py \
  tests/test_scheduler_model.py tests/test_agent_acceptance_runner.py

# 聚焦（加 6 个调度器相邻文件）
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_scheduler_engine.py tests/test_scheduler_model.py \
  tests/test_scheduler_runtime.py tests/test_scheduler_service.py \
  tests/test_scheduler_timeline.py tests/test_scheduler_tools.py \
  tests/test_scheduler_todo.py tests/test_scheduler_panel.py \
  tests/test_chat_agent_progress.py tests/test_agent_acceptance_runner.py

# 交付证据纪律
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_pr_report_discipline.py

# 一次性探针（都不进库；.scratch/ 已 gitignore）
python .scratch/bench_web_fingerprint.py          # 指纹 / 契约校验 / 暖调用耗时
QT_QPA_PLATFORM=offscreen python .scratch/probe_fingerprint_calls.py   # tick 空转碰不碰
QT_QPA_PLATFORM=offscreen python .scratch/probe_before_after.py        # 改前红 / 改后绿
```

三个探针的路径只是**当时的落点**（`.scratch/` 不随仓库分发）。要长期复跑请把脚本挪进
`scripts/` 并同时在 `docs/INDEX.md` 登记；本轮按「只为这一份报告取证」处理，不进库。
