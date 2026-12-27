# 扮演状态设计（4.5.0 P2-1）：场景状态收进 chat orchestration，而不是 agent 工具状态

> 基线：`main` @ `ebc58cff`。只读设计稿，未改产品代码。
> 上位口径：`AGENTS.md`、`肥鱼Agent-4.5.0-DS主导交接.md` P2、`肥鱼Agent-4.5.0规划.md` 的「A 补二」与
> 「personal agent 与角色扮演划清界限」。

## 〇、结论

1. **不把场景状态放进 `AgentRuntime`。** 它是工具循环唯一可见的每回合运行环境
   （`pet/chat/agent_tools.py:1011-1045`），放进去等于把扮演正文交给工具面，直接破坏两张皮。
   正式名称改为 **扮演状态（roleplay state）**，落点是 `ChatSession.roleplay`，由
   `PromptBuilder.build_messages` 注入最终回答的 system。
2. **存储归属：会话 JSON 内的 `roleplay` 对象**，与 `summary` 平级。不新增 sidecar，
   不放进 `.meta` 派生缓存，也不放进每宠 `config-slot-N.json`。
3. **v1 写入口只有一个：场景卡指纹变化。** 零 LLM、零文本解析、零新增 UI、零新增写通道。
   v2 增强把抽取复用到既有的压缩请求上，仍然零新增 LLM 调用。
4. 三条硬红线：
   - 扮演状态/场景卡正文不进 `AgentRuntime`、planner prompt、工具 schema 或工具结果；
   - 状态缺失/损坏时，`build_messages` 输出逐字节等于旧行为；
   - 状态中的可见片段同时加入播报禁播 guard。

## 一、现状

| 内容 | 来源 | 位置 |
|---|---|---|
| 扮演引导（九条，含工具约束压过扮演） | `ROLEPLAY_GUIDE` | `pet/chat/prompt.py:24-45` |
| 场景卡（场景 / 在场人物） | `roleplay_context` | `pet/chat/prompt.py:48-60` |
| 注入门槛 | `roleplay_enabled and system.strip()` | `pet/chat/prompt.py:131-133` |
| system 段序 | 人设 → 引导/场景卡 → 记忆 → 摘要 → 按需命中 → 时间块（最后） | `pet/chat/prompt.py:131-154` |

场景卡数据源是每宠配置键 `roleplay_enabled` / `roleplay_scene` / `roleplay_cast`
（`pet/pet_profiles.py:216-217`，上限与清洗在 `pet/config.py:76-79`、`612-620`），
每轮在装配口现读并整段重发：现代窗 `pet/chat/widgets.py:2727-2754`、经典窗
`pet/chat/legacy_widgets.py:1317-1336`、快捷气泡 `pet/quick_chat.py:407-413`。

与 agent 工具循环的共存方式是一条既有不变量：planner 用自己的 system，只取最近
user/assistant 正文（`pet/chat/providers.py:376-405`、`194-202`），从不接收场景卡；
扮演正文对 agent 的唯一形态是 `status_guard` / `status_guard_strict` 的“不许复述”
（`pet/chat/agent_tools.py:1039-1042`、`pet/chat/widgets.py:2730-2738`、
`pet/chat/agent_progress.py:535-618`）。本设计不反转这条形状。

## 二、存什么、不存什么

判定口径：能从历史/配置稳定推导的一律不持久化；散文事实不做规则抽取——错误的状态比没有状态更贵。

| 内容 | 结论 |
|---|---|
| 已发生的事实、最近剧情 | 不存，messages 与摘要里已有 |
| 未收束线索 | v1 不存；v2 仅在压缩请求中结构化产出 |
| 自创人物姓名/特征 | v1 不存；名单每轮从 `roleplay_cast` 派生 |
| 当前场景卡是哪一版 | 存 `scene_rev` 与 `scene` |
| 场景起点 | 存 `started_at` |
| 演了多少轮 | 不存，由 `anchor` 后消息数现算 |

### v1 字段（全部可选，空即不落盘）

| 键 | 上限 | 用途 |
|---|---|---|
| `v` | 固定 1 | 结构版本；未知版本整块丢弃 |
| `scene_rev` | 12 字符 | `sha1(scene + "\x00" + cast)[:12]` |
| `scene` | ≤60 字 | 场景卡首行，仅展示/提示 |
| `started_at` | ISO8601 | 场景起点 |
| `anchor` | 32 字符 | 写入时最后一条消息 id；找不到即过期 |
| `source` | `scene_switch` / `compact` / `manual` | 仅诊断 |

v1 整块 ≤300 字符。v2 增加 `cast`（≤5 项，每项 name≤12、note≤20）与 `threads`
（≤3 条，每条≤40 字），整块 ≤600 字符；超限整块拒绝写入，不截断后假装成功。

## 三、为什么是 `ChatSession.roleplay`

| 选项 | 判定与理由 |
|---|---|
| `AgentRuntime` | 否。frozen、每回合新建、不落盘；消费者就是工具面，会破坏两张皮与可信/不可信边界。**现状澄清（2026-10-24 R2 复核）**：`AgentRuntime.status_guard` / `config.agent_status_guard_strict` 确实持有场景卡与人物卡原文，但只作「不许复述」的禁播片段——不进 planner prompt、不进工具 schema/结果；不进 runtime 的是**扮演状态块本身**（`render_state` 正文与 `cast`/`threads` 结构）。原文「绝不进」的措辞不准确，见 `PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` §九 |
| 独立 sidecar | 否。删会话要成对删除，多一条孤儿清理路径；还有被当会话列出的先例风险 |
| `.meta` 索引 | 否。它是派生缓存，损坏会按会话内容自愈补写，不能放不可推导状态 |
| 每宠 config | 否。角色级设定，不是会话级运行时状态 |
| `ChatSession.roleplay` | 选。与消息同一次原子写入；删会话即删状态；旧版本忽略未知键；同角色多故事互不污染 |

## 四、更新策略

| 方案 | 判定 |
|---|---|
| 解析模型回复里的结构化块 | 否。流式会先闪一屏；模型畸形即静默丢；剥离漏一处就进正文 |
| 从最近消息纯规则提取 | 只用于确定性部分：名单从 `roleplay_cast` 派生，轮数从 anchor 现算 |
| **仅场景卡指纹变化时更新** | **v1 选**。零 LLM、零解析、零新增写通道 |

v1 机制：发送装配口计算 `scene_rev`；相同则原样注入；不同或缺失则内存重建状态，
随本轮既有 `store.append_message` 整份保存。取消/崩溃则下轮重建，自愈。

失败回退三档：指纹算不出 → 不注入；状态畸形/超限 → 丢弃为空；anchor 找不到 →
只保留 `scene`/`scene_rev`，记 info。任何状态问题都不得阻断发送。

v2：把结构化抽取挂到既有压缩请求（`pet/chat/compaction.py` 的 summary request），
在同一个 `_io_lock_for` 内一次 save 同时写 `summary` 与 `roleplay`。解析失败保留旧状态、不写盘。
不新增 LLM 调用，不新造第二套写盘通道。**压缩绑定本场边界**（2026-10-24 R3）：待摘要消息只取
当前状态 `anchor` 之后的部分（锚点不在窗口里就这一轮不压），提交时比对完整场景身份
`(scene_rev, anchor)`——换卡后上一场的剧情与迟到写都进不了这一场。
**摘要自带场景身份**（2026-10-24 R3-2）：`summary` 记下写出它时的 `(scene_rev, anchor)`；压缩请求
只复用身份**完全一致**的那份摘要，上一场的、以及没有身份的旧摘要一律不进请求（数据隔离，
不是"提示词里说忽略"）；非扮演会话没有身份可比，请求与摘要形状逐字节不变。
**旧摘要退役时 `covered` 一起退役**（2026-10-24 R4）：`covered` 收到 anchor 之前（旧场保持不可见，
不进本场请求也不进发送侧历史），anchor 之后的本场消息重新进入待摘要范围——锚点就是场景边界，
摘要正文与它的覆盖清单不许只退役一半。
**关掉扮演只关"抽取"**（2026-10-24 R5）：压缩的场景身份与边界一律取**会话真实状态**（关掉扮演
也按设计保留），`roleplay_active` 只决定要不要追加 `STATE_PROMPT` / 更新状态——把"窗口手里没有
局部状态"当成"没有状态"，上一场的摘要就会混进这一场的抽取并被盖成本场身份。
**裁切边界与派发身份是两件事**（2026-10-24 R7）：边界可以降级成空串（锚点失效 → 从头挑历史），
但 `(scene_rev, anchor)` 必须一起交给后台；后台读到真实状态与派发身份不一致就**放弃本次压缩**
（不写摘要/状态），否则空边界会让身份闸整条失效、旧批消息被盖成新场身份。

## 五、生命周期与降级

| 事件 | 行为 |
|---|---|
| 压缩 | 读互不依赖；v2 同请求同锁一次写；旧摘要退役时 `covered` 同步收到 anchor 之前（2026-10-24 R4） |
| 长历史/裁剪 | 状态不在 history 窗口，轮数按 anchor 现算 |
| 切换角色 | 状态随会话走；换角色即换会话 |
| 删除会话 | 随会话 JSON 删除，零孤儿 |
| 场景卡编辑 | 指纹变化 → 旧状态不注入、就地重建，不弹窗 |
| 清空场景卡与人物卡（扮演仍开） | **显式清空**：状态删掉（盘上无 `roleplay`），三个聊天面一致；扮演关着时清卡不算清空，状态保留（2026-10-24 R3） |
| 清空聊天记录（messages 归零、`roleplay` 留在盘上） | **锚点重绑**（2026-10-24 R3-2）：同卡但状态里的 `anchor` 已不在会话消息里 → 按新的一场重建（锚点指向本场第一条消息、`started_at` 重置、旧 `cast`/`threads` 丢弃），自动压缩随之恢复；**不是**"这一轮跳过压缩"，也不是"清空时删状态"（手删消息、别的窗口清空同样自愈）。**扮演关着时**没人重绑，压缩把"锚点已不在会话里"降级成**无边界**（`roleplay_state.live_anchor` 返回空串，从头挑未覆盖消息），压缩不停摆（2026-10-24 R6） |
| 关闭扮演（状态按设计保留） | 状态不动、不注入、不进播报 guard；**压缩仍按真实场景隔离摘要**，但不追加 `STATE_PROMPT`、不更新状态（`roleplay_active=False`，2026-10-24 R5） |
| 状态损坏/缺失 | `from_dict` 容错为空，逐字节回旧行为 |
| 播报 | 状态可见片段加入 `status_guard` / `status_guard_strict` |

## 六、token 上限

- v1 注入 ≤80 字/轮。
- v2 硬上限 ≤400 字/轮。
- 对照：场景卡≤1100 字、引导≈520 字、摘要≤1200 字、历史窗口≤24000 字。
  v2 约历史预算的 1.6%，不是第二份对话。
- 状态段放在场景卡后、记忆/摘要前；只在换卡时变化，且不越过末尾时间块，保留前缀缓存。

## 七、实施步骤与测试 seam

### v1（最小可用）

改动面：
1. 新 `pet/chat/roleplay_state.py`：`scene_revision` / `clean_state` / `next_state` /
   `render_state`，零 Qt、零磁盘纯函数。
2. `pet/chat/models.py`：`ChatSession.roleplay: dict`，`to_dict` 空不落盘，
   `from_dict` 走 `clean_state`。
3. `pet/chat/prompt.py`：`build_messages(..., roleplay_state=None)`，注入点在场景卡后、记忆前。
4. 现代窗、经典窗、快捷气泡三个装配口统一接同一个 seam。
5. 状态名单并入播报严格 guard。

用例（`tests/test_chat_roleplay_state.py`）：
- 无状态时 system 与旧输出逐字节相同；
- 状态位于场景卡后、记忆前，时间块仍最后；
- 改卡后旧场景不泄露；
- 畸形/超限/凭据形态 → 空状态；
- 状态不进入任何工具面/planner 消息；
- 播报 guard 拒绝状态片段；
- 删除会话无残留。

### v2（增强）

- `compaction.py`：summary 请求追加结构化状态块；同锁一次 save。
- `roleplay_state.clean_state` 增加 v2 字段与总上限。
- 用例：请求形状、畸形保留旧状态、一次 save、v2 有界。

### 明确不做

- 不把场景/状态塞进 `AgentRuntime`、planner、工具 schema/结果；
- 不解析最终回复结构块；
- 不新增用户可编辑“线索”配置；
- 不新增 sidecar/线程/写盘通道；
- 不改 `trim_history` 与时间块位置；
- 不顺手修 `clear_session` 不清 `summary` 的既有 quirk，用 anchor 失效自愈。

## 八、已作的主线裁决

1. v1 与 v2 同批实现，不单独发半成品。
2. 状态片段进 `status_guard_strict`，宁可退回中性播报也不漏人名。
3. 现代窗、经典窗、快捷气泡同时接，避免出现第二套行为。
4. 不登记 `CONTEXT.md` 新术语，等实现稳定后再补。
