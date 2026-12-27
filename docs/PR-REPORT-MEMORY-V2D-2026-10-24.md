# PR 报告：记忆 v2d 质量批与可逆遗忘

> **基线**：`2220d276`（merge: 记忆 v2d 质量批与可逆遗忘进 main，4.5.0）
> 改动提交 `bbdd57a0`（质量批六项）+ `652e2371`（凭据回显收口与 FORGET 可逆）
> **分支**：`feat/memory-v2d`　**日期**：2026-10-24
> **范围**：14 个文件（实现 6、脚本 2、测试 6）——`git show 2220d276 --stat`
> **关联**：[`PR-REPORT-v4.4.0-CHAT-MEMORY-ROLEPLAY-2026-10-22.md`](PR-REPORT-v4.4.0-CHAT-MEMORY-ROLEPLAY-2026-10-22.md)
> （四层记忆的来源）、[`PR-REPORT-AGENT-QUIET-FIXES-2026-10-24.md`](PR-REPORT-AGENT-QUIET-FIXES-2026-10-24.md)

**一句话摘要**：这一批不新增记忆能力，只把「写进去的东西」和「读出来的东西」做干净——凭据类内容拒写且不回显、忘掉改成可逆软封存、注入量不再静默超限、诚实门只做影子观测不上线、后台整理默认不开、手动记忆后台永不动，并给出一个确定性、无 LLM、无网络的量化基准（24 条共享记忆 / 29 条探针）。

## 一、核心特性

| # | 项 | 说明 |
|---|---|---|
| 1 | 凭据闸（B7） | `credential_kind()` 一张高置信形态表（`sk-` / `AKIA` / `ghp_` / `xox` / `AIza` / JWT / Bearer / PEM / `password=` / 中文「密码是」）。收口只有两个：`add()`（手动钉、记住指令、模型 `memory_remember`）与 `apply_ops()`（后台提炼）。**命中即拒写**：闸在读盘之前返回，盘上零字节改动 |
| 2 | 凭据不回显（旁路） | `remember` / `forget` 的进度行改成常量文案。原来那行带 `text[:40]`，它经 `StreamEvent('status')` → 气泡 activity → `ChatMessage.activity` 会**落进会话文件**——凭据即使被闸拒写，也会因为这一行留在会话副本里 |
| 3 | 拒写与锁冲突分开说 | `add()` 返回 `None` 时读同一 store 的 `last_reject`：`REJECT_CREDENTIAL` → `ToolError(code='memory_credential_rejected')` + 不含原文的人话；否则仍报 `memory_lock_conflict`，文案不变。文案唯一来源是 `memory.CREDENTIAL_REJECT_NOTICE` / `reject_notice()`，`widgets.py` 与 `legacy_widgets.py` 四个调用点都走它 |
| 4 | FORGET 可逆软封存 | `apply_ops` 的 FORGET 从 `entries.remove` 改为复用 `archived` / `archived_at` / `archived_reason="user_forget"`（`_soft_archive_forgotten`）。正文、hits、创建时间一个字节不动；默认注入与召回看不到；设置页既有「恢复」能原样救回来 |
| 5 | 时间块挪段尾（B6） | `build_messages` 的 system 顺序改为 人设 → 扮演 → user 快照 → 摘要 → 命中 → 时间信息。时间块每分钟变，它之前的公共前缀因此可跨分钟命中前缀缓存。无记忆时输出逐字节不变 |
| 6 | 截断不静默（B5） | `_render_entries` 拆出 `_fit_entries`，段尾明写「另有 N 条未展开」；一条都放不下时返回 map-missing stub，不再用空串冒充「库里没有」 |
| 7 | user 层水位（B16） | `render_user_snapshot` 段尾带「本段已用 X/Y 字符，本层共 N 条」，水位行占 64 字预留，段总长仍 ≤ `char_limit` |
| 8 | 诚实门只做影子（B1） | `honest_gate` 纯函数（覆盖率 ≥0.34 + 领先 margin ≥1.2，四个 reason）+ 进程内计数 `gate_observation` / `reset_gate_observation`。`recall` **只调它记账**，注入结果逐字节不变 |
| 9 | 最小基准（B12） | `scripts/memory_bench_v2d.py` + 场景库：24 条共享记忆、29 条探针（ask 15 / chitchat 12 / trap 2）、5 个探针组，两臂对照 + recall@k / 注入精度 / 空转注入率 / 沉默率 / 平均注入字符 |

**红线 / 不变量**：

1. **零 embedding、零外发**。本批没有引入任何向量化或外部模型调用；记忆的召回仍是本地 BM25 词面匹配。核对方式见 §四「3）」。
2. **`FORGET` 不真删**。物理删除入口 `remove()` 仍在，但记忆工具与提炼通道都不走它；用户说「忘掉」= 软封存，可恢复。
3. **`apply_dream` / `undo_dream` 不设凭据闸**。合并与快照写回不产生新文本，在那里丢条目等于替用户删数据。
4. **后台提炼不许把明确忘掉的条目救回来**。自动通道的「逐字重申即复活」跳过 `archived_reason == "user_forget"`。
5. **手动记忆后台永不动**。`memory_dream.is_manual()`（`source == "manual"`）是 dream 红线的**唯一判据**，`manual_count >= 2` 直接否决合并。
6. **无记忆时输出逐字节不变**。这是四层记忆上线时就定的兼容契约，本批的新增文案（水位行、未展开提示）都必须落在「有内容」的分支里。

## 二、修改文件说明

`git show bbdd57a0 --numstat` + `git show 652e2371 --numstat`（两批合并计）：

### 实现

| 文件 | 增删（两批量级） | 改动意图 |
|---|---|---|
| `pet/chat/memory.py` | +110/−3（质量批）+ +101/−9（收口） | `credential_kind()` 形态表 + `REJECT_CREDENTIAL` + `CREDENTIAL_REJECT_NOTICE` + `reject_notice()`；`add()` 在读盘前拒写并置 `last_reject`；`_soft_archive_forgotten()` 把 FORGET 改成软封存（含「同一批 ADD+FORGET = 撤回、用 `entries_digest` 判定净效果为零则不写盘」）；`set_archived(False)` 同时清 `archived_at` / `archived_reason`，恢复后不留失效理由 |
| `pet/chat/memory_recall.py` | +216/−15（质量批）+ +6/−1（收口） | `honest_gate` 纯函数 + `gate_observation` / `reset_gate_observation` 影子记账（`_observe_gate`，注入不变）；`_fit_entries` + 「另有 N 条未展开」；`render_user_snapshot` 的水位行与 `is_archived` 过滤（此前被封存的 user 层条目仍会恒定注入）；已封存条目（`user_forget` 与 dream 的 `stale_fact`）在召回侧统一不可见 |
| `pet/chat/prompt.py` | +13/−6 | `build_messages` 的时间块从段首挪到段尾，为前缀缓存让出公共前缀；三处旧顺序断言同步改为新口径 |
| `pet/chat/agent_tools.py` | +28/−13 | `memory_remember` / `memory_forget` 的进度行去正文（常量文案）；`remember` 读 `last_reject` 分派「含凭据」与「文件被占用」；`forget` 对已封存条目改为**幂等成功**（不再误报锁冲突）；工具描述同步如实（忘掉是可逆的、别对用户说「删掉了」、凭据不会被收进记忆）；删掉因此不再使用的 `_clip` |
| `pet/chat/widgets.py` | +22/−7 | 「记住命令」「钉为记忆」两处的拒绝文案改走 `reject_notice`——凭据拒写说「含凭据」，其它失败逐字保留原锁冲突文案 |
| `pet/chat/legacy_widgets.py` | +22/−7 | 经典界面同两个调用点同样收口（两个界面不许说法不一致） |

### 脚本

| 文件 | 增删 | 用途 |
|---|---|---|
| `scripts/memory_bench_v2d.py` | +491/−0 | 最小基准：两臂（现状 / 假想诚实门生效）对照，`--json` 给逐探针明细（只有 key 与长度，不含记忆正文），`--sweep` 给常量敏感度。确定性：固定 now、无随机、无 LLM、无网络、不写盘 |
| `scripts/memory_bench_v2d_scenarios.json` | +92/−0 | 场景库：24 条共享记忆、5 个探针组、29 条探针（ask 15 / chitchat 12 / trap 2）。`expect` 只写 key，不写正文 |

### 测试

| 文件 | 增删（两批量级） | 覆盖 |
|---|---|---|
| `tests/test_memory_v2d_quality.py` | +364/−0 + +225/−3 | 本批主力：凭据闸六种形态、拒写零落盘、`last_reject` 分派、进度行不含正文、软封存语义（正文不动 / 召回不可见 / 恢复清理由 / 幂等重忘 / ADD+FORGET 撤回 / dream 理由改写 / 自动通道不复活）、时间块顺序、水位行、未展开提示、诚实门纯函数与影子记账。参数化后 47 条 |
| `tests/test_memory_bench_v2d.py` | +175/−0 | 基准的确定性、两臂口径、`--json` 无异味输出（不含正文）、`--sweep` 不崩 |
| `tests/test_chat_memory.py` | +4/−1 + +5/−2 | 既有语义按「FORGET 由物理删除变软封存」改 2 处 |
| `tests/test_chat_memory_extract.py` | +7/−2 | 提炼通道的 FORGET 同样软封存 |
| `tests/test_agent_tools.py` | +9/−2 | 工具侧忘掉语义 |
| `tests/test_chat_compaction.py` | +6/−4 | 时间块挪段尾后的顺序断言 |

### 未改动（有意）

`pet/chat/memory_dream.py`（后台整理的合并算法一个字没动；本批只在 `apply_ops` 的 FORGET 分支与召回侧的 `is_archived` 上收口）、`remove()` 物理删除入口（保留，但工具不调用）、`render_injection`（提炼 prompt 的渲染，旧行为有意保留并在 docstring 写明原因）。

## 三、性能分析

**方法（可复现）**：`QT_QPA_PLATFORM=offscreen python scripts/memory_bench_v2d.py`
环境：Windows 11 / CPython 3.13.7 / 2026-10-24。确定性场景库，固定参考时刻 `2026-10-24T12:00:00+08:00`。

实测输出（未删行）：

```
记忆 v2d 基准 · 探针组 5 个 / 记忆 24 条 / 探针 29 条（ask 15 · chitchat 12 · trap 2） · 参考时刻 2026-10-24T12:00:00+08:00
常量：top_k=3 相对门槛=0.25 门 coverage≥0.34 margin≥1.2

| 臂 | recall@k | 注入精度 | 空转注入率 | 沉默率 | 平均注入字符 |
| 现状（记忆开） | 67% | 73% | 36% | 41% | 7.7 |
| 假想（诚实门生效） | 53% | 80% | 36% | 52% | 5.8 |

诚实门的影子读数（现状臂，**不改变**真实注入）：
- 收益：挡掉 0 条空转/钩子注入 + 1 条错注入（错注入被静音不损召回）
- 代价：误挡 2 条**本来命中**的召回
```

| 指标 | 实测 | 归属 |
|---|---|---|
| 探针组 / 记忆 / 探针 | 5 / 24 / 29（ask 15、chitchat 12、trap 2） | 场景库既定样本量 |
| 现状臂 recall@k | **67%** | 既有召回路径 |
| 现状臂注入精度 | **73%** | 既有 |
| 空转注入率（两臂同值） | **36%** | 既有；诚实门**没有**改善它 |
| 沉默率 | 41%（现状）→ 52%（假想门） | 假想臂=未上线 |
| 平均注入字符 | **7.7 字**（现状）→ 5.8（假想门） | 既有 |
| 诚实门若上线的净效果 | 挡 1 条错注入，**误挡 2 条真召回** | 影子读数 |
| 整条基准跑完 | **0.72 s**（29 探针，含 Python 启动） | 新增（开发工具，不进产品路径） |

**结论**：

1. **稳态开销没变**：诚实门在 `recall` 里**只记账**，`entries` / `text` / 已见集合一个字都不变——这一点由基准的「两臂平均注入字符」与逐探针明细可复核（现状臂 7.7 字就是真实注入量）。
2. **新增路径的绝对成本**：`credential_kind()` 是一次正则表匹配，只在 `add()` / `apply_ops()` 前跑一次；`_fit_entries` 是既有的截断循环加一行计数。两者都不在召回热路径上。
3. **没有引入新的系统调用 / 网络 / 磁盘 / 线程**。凭据闸纯内存；基准脚本不写盘。
4. **注入字符量没有上升**：新增的水位行（64 字预留）与「另有 N 条未展开」（40 字预留）都从各层自己的 `char_limit` 里**预留**，不是外挂。所以段总长上限未变。
5. **诚实门现在不能开**：实测它会把 recall@k 从 67% 压到 53%（误挡 2 条真命中），换来的只有 1 条错注入被静音、注入精度 +7pt。这个交换比在当前样本（29 条）下不成立，**这就是它还留在 shadow 的原因**，不是"忘了打开"。

## 四、实机运行记录

**1）聚焦族（16 个文件，本机真跑，`b6814039`）**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_memory_v2d_quality.py tests/test_memory_bench_v2d.py tests/test_chat_memory.py \
    tests/test_chat_memory_extract.py tests/test_memory_recall.py tests/test_memory_dream.py \
    tests/test_memory_dream_inject.py tests/test_memory_dream_store.py \
    tests/test_memory_dream_schedule.py tests/test_memory_dream_ui.py \
    tests/test_memory_v2c_semantic.py tests/test_chat_compaction.py \
    tests/test_chat_time_awareness.py tests/test_memory_prereq_fixes.py \
    tests/test_proactive_memory_concurrency.py tests/test_agent_tools.py
572 passed, 1 skipped in 66.52s (0:01:06)
```

那 1 条 skip 是平台/依赖门控（既有），**不是**本批引入。同一命令在 `8343d5aa` 上也跑出
`572 passed, 1 skipped`，两次一致。

**2）基准脚本（本机真跑）**：见 §三，`0.72 s` 跑完 29 条探针，输出逐字抄在上面。

**3）红线核对（代码级，逐条指到文件行）**：

| 红线 | 核对方式 | 结果 |
|---|---|---|
| 诚实门仍是 shadow | `grep -rn "honest_gate\|gate_observation" pet/` → `memory_recall.py:812`「v2d 只观测：`recall` 照旧注入，裁决只进计数器」、`:1208` `_observe_gate(honest_gate(...))` | 只有记账调用，无分支采纳 |
| dream 默认关 | `pet/config.py:1364` `"chat_memory_dream_enabled": False`；`memory_dream.py:1279` `if not force and not bool(config.get("chat_memory_dream_enabled", False)): return` | 默认不跑 |
| manual 永不动 | `memory_dream.py:329` `is_manual()`「`source == "manual"`（dream 红线的唯一判据）」；`manual_count(group) >= 2` → 否决合并（`:498`）；封存方是 manual → 否决（`:502`） | 后台通道动不了手动条目 |
| FORGET 可逆 | `memory.py:217` `FORGET_ARCHIVE_REASON = "user_forget"`；`:223-237` `_soft_archive_forgotten` 三条边界（幂等不写盘 / dream 理由改写 / 正文不动）；`agent_tools.py:801` 幂等返回 `这条已经忘掉了：{text}` | 软封存，可恢复 |
| 零 embedding 零外发 | `grep -riE "embedding\|requests\.\|urlopen\|http" pet/chat/memory.py pet/chat/memory_recall.py pet/chat/memory_dream.py` → **零命中** | 无向量化、无网络调用 |

**4）行为侧确认（离屏，非人工点击）**：`572 passed` 里与本批直接对应的是
`tests/test_memory_v2d_quality.py` 的 47 条（凭据闸形态、拒写零落盘、进度行不含正文、
软封存六种边界、水位行、未展开提示、诚实门纯函数）与 `tests/test_memory_bench_v2d.py`
的 17 条（基准口径与确定性）。

**5）没做到的（如实）**：

- **真实模型下的凭据识别率未验**。`credential_kind()` 是形态表，只覆盖高置信模式；「用户把密钥写成一句自然语言」这种没有对抗样本评测。
- **没有真实用户数据的注入体感**。29 条探针是我自己写的场景库，不是线上分布。
- **`chat_memory_dream_enabled` 默认关**，所以在默认配置下 dream 侧的 manual 保护**不生效**（因为 dream 根本不跑）。这条保护只有在用户手动打开后才起作用——本报告不声称"生产上已经保住了手动记忆"。
- **设置页「恢复」按钮**没有人工点过，只有单测覆盖。

## 五、如实登记（未验 / 已知局限）

1. **诚实门仍是 shadow，且短期不该开**。实测开启会把 recall@k 从 67% 压到 53%（误挡 2 条真命中）。要上线得先补样本量、把"误挡"变成可解释的可选项，不是调常量。
2. **空转注入率 36% 两臂同值**：诚实门完全没改善这一项，说明它的判据（覆盖率 + margin）对「寒暄撞上库里高频词」这类空转不敏感。这是已知的能力边界。
3. **样本量小**：29 条探针、24 条记忆。所有百分比的分母是 15（ask）或 29（全体），±1 条就是 ±3~7pt。**不要用这些数字做跨版本强比较**。
4. **dream 默认关**：本批的 dream 侧保护（manual 不动、`user_forget` 不复活）在默认配置下不生效，因为 dream 本身不跑。
5. **凭据形态表是白名单式的**：只认高置信模式，不认自然语言描述；拒写是"宁漏不误"的口径（`FORGET` 不受限，明确写着「清理老数据不许被安全理由拦下」）。
6. **旧数据不迁移**：历史里已经被物理删除的记忆救不回来（`remove()` 曾经用过）。本批只保证从今往后可逆。
7. **`render_injection`（提炼 prompt）有意不动**：它和新渲染的差异在 docstring 里写了原因，但两条渲染路径的文案不同步这件事本身是个已知的债。

## 六、风险与回滚

- **影响面**：`pet/chat/memory.py`（存储语义）、`memory_recall.py`（注入与召回）、`prompt.py`（system 段顺序）、`agent_tools.py` + `widgets.py` + `legacy_widgets.py`（工具与界面文案）。
- **数据风险**：FORGET 从「物理删除」变「软封存」后，`memory.json` 里的条目**只增不减**（被封存的条目留着）。长期使用文件会变大——这是可逆性的代价，已知且接受。
- **行为风险**：`prompt.py` 的段顺序变更会影响前缀缓存命中；无记忆时输出逐字节不变（有断言），但**有记忆时的注入文本排布变了**，旧会话的表现可能与之前不同（内容集合不变，顺序变）。
- **回滚**：
  - 整支回退：`git revert -m 1 2220d276`。
  - 只回退软封存：revert `652e2371`。**注意**：该提交同时含凭据旁路收口（进度行去正文），单退会连凭据保护一起退掉——要拆只能手工挑 `memory.py` 的 `_soft_archive_forgotten` 分支。
  - 只回退质量批：revert `bbdd57a0`。
  - **回滚不会自动复活已封存的条目**：`archived=True` 的条目在旧版本里同样不会被注入（`archived` 字段是 v4.4.0 就有的）。要找回某条，走设置页「恢复」或手工清 `archived`。

## 七、数字出处（本报告每个数字的来源）

| 数字 | 值 | 来源 |
|---|---|---|
| 探针组 / 记忆 / 探针 | 5 / 24 / 29（15·12·2） | **实测**：`scripts/memory_bench_v2d_scenarios.json` 直接读出 + 基准脚本首行打印 |
| recall@k / 注入精度 / 空转注入率 / 沉默率 / 注入字符 | 67% / 73% / 36% / 41% / 7.7 | **实测**：`python scripts/memory_bench_v2d.py` |
| 假想门两臂 | 53% / 80% / 36% / 52% / 5.8 | **实测**：同上（假想臂=基准内的模拟，**未上线**） |
| 影子读数「误挡 2 条真召回」 | 1 挡 / 2 误挡 | **实测**：同上影子段 |
| 572 passed / 1 skipped | — | **实测**：16 文件聚焦族，`b6814039` 与 `8343d5aa` 两次一致 |
| 基准总耗时 0.72 s | — | **实测**：同一次运行（含解释器启动） |
| `chat_memory_dream_enabled` 默认 `False` | — | 代码：`pet/config.py:1364` |
| `FORGET_ARCHIVE_REASON` / 幂等文案 | — | 代码：`pet/chat/memory.py:217`、`pet/chat/agent_tools.py:801` |
| 真实模型下的凭据识别率 | — | **未验**（无对抗样本评测） |
| 线上用户分布下的注入体感 | — | **未验**（29 条探针为自建场景库） |
