# 扮演状态 v1+v2（4.5.0 P2-1）：场景状态收进 chat orchestration

> **基线**：`d86e5d97`（merge: 多角色 TTS 评估，含扮演状态设计稿 `cea6ae72`）
> **分支**：`feat/45-roleplay-state`　**日期**：2026-10-24
> **范围**：12 个文件（实现 8 改 + 2 新建、测试 1 新建 + 1 改、文档 1 + 索引登记）
> **关联**：设计稿 [`ROLEPLAY-STATE-DESIGN-2026-10-24.md`](ROLEPLAY-STATE-DESIGN-2026-10-24.md)；
> 上位口径 `肥鱼Agent-4.5.0-DS主导交接.md` P2-1、`AGENTS.md`

## 一、核心特性

扮演（场景卡）此前每轮整段重发、**没有任何跨轮状态**：模型不知道这场戏演到第几轮、
不认识自己在剧情里临时起意造出来的人、也没人替它保存"还有哪条线索没收"。这一版把
**扮演状态（roleplay state）**落成会话级数据（`ChatSession.roleplay`，与 `summary`
平级），由 `PromptBuilder.build_messages` 注入最终回答的 system（**场景卡之后、
记忆之前**），并对 agent 侧维持"两张皮"：状态与场景卡正文一个字都不进
`AgentRuntime` / planner prompt / 工具 schema 或结果，唯一的接触面是播报禁播 guard。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 纯函数状态层 | 新 `pet/chat/roleplay_state.py`：`scene_revision` / `clean_state` / `next_state` / `render_state`（另有 `turns_since` / `guard_fragments` / `merge_extraction` / `split_summary_response` / `sync_session`），**零 Qt、零磁盘** |
| 2 | 会话级存储 | `ChatSession.roleplay`：空不落盘、未知键忽略、畸形/未知版本/超限/凭据形态一律降级为空、旧会话（没有这个键）照旧读得出来 |
| 3 | 注入 seam | `build_messages(..., roleplay_state=None)`：段序 人设 → 引导/场景卡 → **状态** → 记忆 → 摘要 → 时间块（仍最后）；无状态时输出与旧行为**逐字节**相同 |
| 4 | 三面统一接线 | 现代窗 / 经典窗 / 快捷气泡三个装配口共用同一个 seam；v1 只在**场景卡指纹变化**时重建，随既有的那条保存落盘（零新增写盘通道） |
| 5 | v2（零新增 LLM 调用） | 复用既有压缩请求产出结构化状态块（在场人物 + 未收束线索），**同锁一次 save** 同时写 `summary` 与 `roleplay`；解析失败/越界保留旧状态、不写盘 |
| 6 | 播报禁播 | 状态里的在场人物姓名并入 `status_guard_strict`（严格档，不做长度阈值），现代窗与经典窗都接 |
| 7 | 有界 | v1 注入 ≤80 字/轮、v2 ≤400 字/轮（硬上限）；整块落盘 v1 ≤300 / v2 ≤600 字符，超限整块拒绝 |

**红线 / 不变量**：

- 扮演状态/场景卡正文**绝不**进 `AgentRuntime`、planner prompt、工具 schema 或结果
  （对 agent 的唯一形态是"不许复述"的 guard）——`pet/chat/agent_tools.py`、
  `pet/chat/providers.py` 一行未改，由 `test_state_never_reaches_the_planner_or_the_tool_surface`
  对着**真实** `planner_prompt` / `_recent_dialogue` / `agent_registry().schemas()` 钉住；
- 状态缺失/损坏时 `build_messages` 输出**逐字节**等于旧行为；
- 不新增用户配置键、不新增 sidecar / 线程 / 写盘通道，不改 `trim_history`、不改时间块位置，
  不动 `pet/pet_sprite.py`、`pet/overlay_shell.py`、`pet/settings_domains/`、
  `modern_settings_dialog.py`、`AGENTS.md`、行数预算测试。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/roleplay_state.py` | +512 / −0（新建） | 扮演状态的全部纯逻辑：指纹、清洗、推进、合并、渲染、轮数、禁播片段、压缩产出解析。零 Qt / 零磁盘，`tests/test_architecture.py` 的零 Qt 守卫已把它纳入 |
| `pet/chat/credential_shapes.py` | +88 / −0（新建） | 把「高置信凭据形态表」从 `memory.py` 下沉成零 Qt 模块：同一份判定现在有三个消费者（记忆落库闸 / 播报闸 / 扮演状态块），而 `roleplay_state` 是纯函数层，不能经 `memory.py` 间接拉进 Qt。`memory.credential_kind` 仍是**同一个函数对象**（公开 API 不变，不是第二套口径） |
| `pet/chat/memory.py` | +5 / −70 | 只做上述下沉的接线：删掉表与函数体，改成顶部 `from .credential_shapes import credential_kind`，`REJECT_CREDENTIAL` 等公开名原地保留 |
| `pet/chat/models.py` | +15 / −1 | `ChatSession.roleplay: dict`（与 `summary` 平级，构造参数加在末尾）；`to_dict` **空即不写**（旧版本读新文件与读自己写的一样）；`from_dict` 走 `roleplay_state.clean_state`（畸形/未知版本/超限/凭据形态 → 空，绝不抛） |
| `pet/chat/prompt.py` | +12 / −5 | `build_messages(..., roleplay_state=None)`：状态段插在场景卡之后、`memory_text` 之前；轮数由 `turns_since(state, history)` 现算（锚点被裁掉就不显示轮数）；无状态时**一个字节都不加** |
| `pet/chat/compaction.py` | +71 / −11 | v2：① 新增 `STATE_PROMPT`（只在**本会话已有状态**时追加到摘要指令之后）；② `build_summary_request(..., roleplay=False)`（默认 False = 请求逐字节等于旧行为）；③ `_run` 先读一次状态、按需请求状态段、解析后 `merge_extraction`；④ `_commit_summary(..., roleplay=None)` 在**同一把 io 锁、同一次 save** 里写 `summary` + `roleplay`；⑤ `_complete(..., max_tokens=)` 仅在带状态段时提到 800 |
| `pet/chat/session_store.py` | +18 / −0 | 新增 `SessionStore.save_roleplay(session, state)`：同一把 io 锁内 load → 只改 `roleplay` → 走既有 `save`。快捷气泡用它落盘，避免整会话覆盖别人刚落盘的摘要/消息 |
| `pet/chat/widgets.py` | +27 / −4 | 现代窗装配口：新增 `_roleplay_inputs()`（逐键读每宠 key），`_begin_generation` 开头 `sync_session` 后由**既有的** `save_absorbing` 一并落盘；`config.agent_status_guard_strict` 并入 `guard_fragments(roleplay_state)`；`build_messages` 传 `roleplay_state` |
| `pet/chat/legacy_widgets.py` | +25 / −5 | 经典窗同款（同一个 seam + 同一档 guard），不留第二套行为 |
| `pet/quick_chat.py` | +17 / −0 | 快捷气泡同款 seam；只有状态**变了**才 `save_roleplay`；它不装配 agent 运行环境，因此没有播报档可接（现状如此，不是漏接） |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_chat_roleplay_state.py` | +814 / −0（新建，36 例） | 纯函数真值表（指纹/清洗/推进/合并/渲染/轮数/禁播片段）、会话往返与旧会话兼容、畸形/超限/凭据降级、段序与"无状态逐字节等于基线"、红线（真实 planner prompt / 工具 schema / 最近对话）、播报拦截、删会话零残留、`save_roleplay` 只动一个键、v2 请求形状 / 畸形保留旧状态 / **一次 save**、三面真实装配用例（现代窗含"关掉扮演冻结状态"、经典窗、快捷气泡） |
| `tests/test_architecture.py` | +4 / −0 | 零 Qt 守卫纳入 `chat/roleplay_state.py` 与 `chat/credential_shapes.py` |

### 未改动（故意）

- `pet/chat/agent_tools.py`、`pet/chat/providers.py`、`pet/chat/agent_progress.py`：
  红线要求的"状态不进工具面"是**靠不改它们**成立的；播报严格档复用既有的
  `guard_strict` 参数（`validate_public_status` 早已支持），因此也不改。
- `pet/config.py` / `pet/pet_profiles.py`：不新增任何配置键（状态是会话级运行时数据）。
- `trim_history`、时间块位置、`clear_session` 不清 `summary` 的既有 quirk：
  前者是既有不变量；后者按设计稿 §七"明确不做"保留，靠 anchor 失效自愈。

## 三、实现要点

1. **为什么是 `ChatSession.roleplay` 而不是 `AgentRuntime`**：`AgentRuntime` 是工具循环
   唯一可见的每回合运行环境（frozen、不落盘、消费者就是工具面）。放进去等于把可信端
   的扮演正文交给不可信侧。会话 JSON 内的一个对象则天然满足：与消息**同一次原子写盘**、
   删会话即删状态、旧版本忽略未知键、同角色多故事互不污染。
2. **v1 的唯一写入口是"场景卡指纹变化"**：`sha1(scene + "\x00" + cast)[:12]`。指纹相同
   → 原样沿用（**不刷新 `started_at`/`anchor`**，否则"本场第几轮"永远归零）；指纹不同
   或缺失 → 内存重建，随本轮既有保存落盘；取消/崩溃 → 下轮重建，自愈。零 LLM、零解析。
3. **失败方向统一是"降级为空"**：`render_state` 返回空串 ⇒ system 逐字节回到旧行为；
   `clean_state` 返回 `{}` ⇒ 不注入、不禁播、不写盘。任何状态问题都不阻断发送。
4. **凭据闸判在原始值上**：`sk-…` 这类形态依赖"前缀 + 足够长的随机串"，若先按字段上限
   截成 12 字再检测就再也不匹配——状态会带着凭据前半段进 system 并落盘。因此
   `clean_state` 在**清洗之前**对整份原始输入跑 `credential_kind`（与记忆落库闸同一个
   函数对象）。这是 `PR-REPORT-SCHEDULER-WEB-GUARD-2026-10-24.md` 登记过的同类教训。
5. **"超限整块拒绝"分两层**：字段级按各自上限截断（带可见省略号，因为它们是展示文本），
   整块级按落盘 JSON 长度卡 300/600 字符；压缩产出的**原始**字段若超过声明上限
   （cast>5、name>12、note>20、threads>3、每条>40）则整块拒绝——那说明这一轮模型没按
   契约产出，错误的状态比没有状态更贵。
6. **v2 复用既有压缩请求**：`_run` 在后台线程读一次会话状态，有状态才在摘要指令后追加
   `STATE_PROMPT`（多约 150 字提示，仅扮演会话）；模型在同一次回复里给摘要 + 结构化
   状态段，`split_summary_response` 切分（**无论有没有状态都切掉状态段**，摘要正文要注入
   system，混进一个 `【状态】` 块就是第二类垃圾），`merge_extraction` 只允许追加
   `cast`/`threads`——`scene_rev`/`scene`/`started_at`/`anchor` 是可信端（场景卡）定下的
   身份，模型不许改写，否则一次摘要就能把"当前是哪一版场景卡"改掉，改卡的旧场景就漏回来。
7. **一次 save**：`_commit_summary(..., roleplay=...)` 在 `_io_lock_for` 内 load → 同一
   会话对象上写两个键 → 一次 `store.save`。不会出现"摘要换了、状态还是旧的"半截组合。
   `roleplay=None` = 这次没有可信产出 ⇒ 一个字节都不动它（保留旧状态）。
8. **播报只接姓名**：`guard_fragments(state)` 只返回 v2 的在场人物姓名并进**严格档**
   （任何非空片段都算命中）——姓名通常 2–3 字，走场景卡那条 4 字阈值等于把真名放行
   （`validate_public_status` 的 `guard=` 对「格雷，小满」这种多段卡实测**放行**）。
   场景文本仍走它原来那档宽松 guard（再塞进严格档会把「桌子」这类通用名词一并杀掉），
   `threads` 是剧情线索不是人名，不进禁播。
9. **关掉扮演不清状态**：三个装配口都在 `roleplay_on` 为真时才 `sync_session`。
   关掉再打开同一张卡，故事接着演（清空场景卡才算改卡）；关着时状态既不注入也不进 guard。

## 四、性能分析

**方法（可复现）**：`PYTHONPATH=. python /tmp/bench_rpstate.py`（脚本内容 = 各纯函数
× 2000 次 × 3 轮取最好值；同一脚本含 `build_messages` 端到端对比）
环境：Windows 11 / CPython **3.13.7** / 本机桌面会话（非 CI）

| 指标 | 实测 | 归属 |
|---|---|---|
| `clean_state(v1)`（含凭据闸） | **41.7 µs** | 新增，每条消息一次（`from_dict` 读会话时另有一次） |
| `clean_state(v2)`（5 人物 + 3 线索） | **80.9 µs** | 新增，同上 |
| `credential_kind(状态文本)` | **32.8 µs**（占 `clean_state` 的 80%） | 新增，与记忆落库闸同一个函数 |
| `next_state(同卡，v2 前值)` | **81.6 µs** | 新增，每条消息一次 |
| `next_state(换卡)` | **110.6 µs** | 新增，仅换卡那一次 |
| `sync_session(未变化)` | **93.0 µs**（优化前 170.8 µs） | 新增，每条消息一次 |
| `render_state(v2, turns)` | **86.4 µs** | 新增，每条消息一次（注入时） |
| `guard_fragments(v2)` | **82.0 µs** | 新增，每条消息一次 |
| `split_summary_response(典型)` | **4.5 µs** | 新增，仅压缩时 |
| `merge_extraction(典型)` | **116.1 µs** | 新增，仅压缩时 |
| `build_messages`（无状态） | **344.8 µs** | 既有 |
| `build_messages`（带 v2 状态） | **558.6 µs**（+213.8 µs，+62%） | 新增部分 = 状态段渲染 + 轮数 |
| 对照：40 条消息会话的 `to_dict + json.dumps` | **174.3 µs / 15.7 KB** | 既有（每次保存都付） |

**结论**（逐条回答）：

1. **稳态开销有没有变化、变了多少**：每条消息的发送路径新增 ≈ **0.26 ms**（v1 状态）到
   **≈0.48 ms**（v2 状态）的纯 CPU 时间：`sync_session` + `render_state`（含一次
   `turns_since`）+ `guard_fragments`，再加 `build_messages` 内部那一次渲染（+0.21 ms）。
   同一路径上既有的整会话序列化就是 0.17 ms（40 条消息）、网络请求以秒计，因此这档开销
   在噪声里但**不是零**，如实记在这里。没有任何状态时的成本是 0（不进入任何状态分支）。
2. **新增路径的绝对成本与触发频率**：换卡那次多一次 `next_state(换卡)` ≈0.11 ms（低频，
   一张卡一次）；压缩那次多 ≈0.12 ms（`_session_roleplay` 的一次会话读 + `merge_extraction`），
   压缩本身已是「20 条消息以上才触发」的后台请求。两者都不在热路径上多出请求次数。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有新增 LLM 调用**（v2 挂在既有压缩请求
   上）；**没有新增磁盘写通道**（v1 随既有 `save_absorbing`、v2 随 `_commit_summary` 的
   同一次 `save`；快捷气泡走 `save_roleplay`，它内部仍是 `save`）；**没有新增线程**
   （压缩后台线程是既有的）；新增的磁盘写只有"换卡"那一次（`store.save` 级别，低频）。
   压缩前多一次会话读（`store.load`，读穿 pending，热态 0.5 ms 级，后台线程）。
4. **内存与缓存有没有增长**：状态块 ≤600 字符/会话，无进程级缓存、无新线程局部状态；
   `_inflight`、写盘队列等既有结构一律未动。

**优化记录**：`sync_session` 原本先 `clean_state(previous)` 再交给 `next_state`
（后者内部还要清洗一次），实测 170.8 µs → 去掉重复清洗后 **93.0 µs**（省一次凭据闸）。
`clean_state` 的成本 80% 是 13 条凭据正则——这是安全代价，没有为了省 30 µs 去削弱闸口。

## 五、实机运行记录

**本机真实环境**（Windows 11 / CPython 3.13.7 / 真实 Qt `QApplication`，`QT_QPA_PLATFORM=offscreen`
避免在你正在用的桌面上弹窗），不是 CI、不是 mock 替身：

```text
$ PYTHONPATH=. python /tmp/probe_rpstate.py
== system 段序（只看标记位置）==
  【场景卡】: @754
  【场景状态】: @800
  【前情提要】: 未注入
  【时间信息】: @852
== 状态段原文 ==
  【场景状态】 / 场景：雨夜的便利店，灯管忽明忽暗。 / 在场：格雷（总在擦杯子） / 线索：座钟停在三点十七分
== 播报严格档 == ('店员阿澈：总在擦同一个杯子。', '格雷')
== 落盘 JSON 的键 == ['character_id', 'created_at', 'messages', 'pinned', 'provider_id', 'roleplay', 'session_id', 'system_prompt', 'title', 'updated_at']
== 落盘 roleplay == {'v': 2, 'scene_rev': '5bbf306dfdec', 'scene': '雨夜的便利店，灯管忽明忽暗。', 'started_at': '2026-10-24T00:08:05+00:00', 'anchor': 'm0', 'source': 'compact', 'cast': [{'name': '格雷', 'note': '总在擦杯子'}], 'threads': ['座钟停在三点十七分']}
== 红线：planner/最近对话里的状态片段 == 无（0 处）
```

这条探针走的是**真实**装配链：真 `Config` → 真 `ChatWindow`（现代窗，offscreen）→
真 `send_message` → 真 `SessionStore` 落盘 → 真 `build_agent_runtime` / `planner_prompt` /
`_recent_dialogue`。它同时证明了四件事：① 段序正确且时间块仍在最后；② 落盘 JSON 里
`roleplay` 与 `messages` 平级；③ 状态里的 v2 人物姓名进了播报严格档；④ **状态片段在
planner prompt 与最近对话里 0 处**（红线）。

**用户可见行为**：真窗口里发一句话、看 system 段与列表标题都属于"要人眼看"的部分——
本次**没有人眼验收记录**（`QT_QPA_PLATFORM=offscreen` 不让窗口真的弹出来）。行为层面
能自动断言的部分（提示词内容、落盘内容、guard 内容、三面一致性）全部由用例覆盖。

**边界与失败路径的实机观察**：把会话 JSON 里的 `roleplay` 手改成 `{"v": 99, ...}`、
字符串、缺指纹、含 `sk-…` 四种形态后重新 `load()`，四种都读成 `{}` 且不抛
（`test_malformed_roleplay_in_the_file_loads_as_empty`，真 `SessionStore` + 真文件）。

**无法自动验证的能力（如实登记）**：真实模型会不会按 `STATE_PROMPT` 的格式产出状态段、
产出质量如何——本机**没有发过一次真实压缩请求**（用例里的 provider 是本地替身，只回放
固定字符串）。所以 v2 目前只有"请求形状 + 解析 + 落盘"的证据，没有"模型真的能给对"
的证据。

## 六、测试与验证

**先红后绿**：先写 `tests/test_chat_roleplay_state.py`（36 例）后写实现。

| 阶段 | 命令 | 结果 |
|---|---|---|
| 红（模块未实现） | `pytest tests/test_chat_roleplay_state.py -q` | `ModuleNotFoundError: pet.chat.roleplay_state`（收集期失败） |
| **消融（实现层回退、纯函数层保留）** | `git stash push -- <8 个实现文件>` 后重跑 | **21 failed / 14 passed**（红的是集成面：模型/提示词/压缩/三面接线；绿的正好是纯函数真值表） |
| 恢复 | `git stash pop` | 36 passed |
| 绿 | `pytest tests/test_chat_roleplay_state.py -q` | **36 passed**（连跑 3 次稳定） |

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests scripts` | All checks passed |
| 编译 | `python -m py_compile <10 个实现文件>` | 通过 |
| 新用例 | `pytest tests/test_chat_roleplay_state.py -q` | **36 passed** |
| 全部 chat 族 | `pytest tests/test_chat_*.py -q` | **642 passed / 1 skipped**（73.3 s） |
| 扮演/提示词/压缩/记忆/播报 | `pytest tests/test_chat_roleplay.py tests/test_chat_compaction.py tests/test_chat_time_awareness.py tests/test_chat_memory.py tests/test_chat_agent_progress.py -q` | 238 passed |
| 会话存储/列表/子系统/快捷 | `pytest tests/test_session_store_async.py tests/test_chat_session_list_light.py tests/test_chat_subsystem.py tests/test_chat_shared_behavior.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py -q` | 274 passed / 1 skipped |
| 服务/联网/分页/生命周期/上下文桥 | `pytest tests/test_chat_service.py tests/test_chat_thinking_web_search.py tests/test_chat_history_paging.py tests/test_chat_window_lifecycle.py tests/test_agent_context_bridge.py -q` | 79 passed |
| 架构红线 | `pytest tests/test_architecture.py -q` | 通过（含新增的零 Qt 两条） |
| 功能门/快捷/灵动岛对话 | `pytest tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_island_chat.py tests/test_island_chat_identity.py tests/test_overlay_chat_proactive.py tests/test_feature_modules_gating.py tests/test_pr_report_discipline.py -q` | 426 passed |
| 全量 | 未跑（按指令只跑聚焦族） | — |

**断言有效性**：消融那一行是这条的答案——把 8 个实现文件回退、只留纯函数模块，36 例里
21 例变红且红在"该红的位置"（模型字段、段序、压缩请求、三面接线），14 例（纯函数真值表）
仍绿。说明断言区分的是**接线**而不是"函数能不能跑"。

## 七、已知限制与后续

1. **v2 没有真模型证据**：`STATE_PROMPT` 的产出质量（会不会按格式给、会不会给错人名）
   一次都没在真端点上验过。下一步应该在真 provider 上跑 2–3 轮真压缩，看 `cast`/`threads`
   的实际形态。
2. **整块上限会把"字段都合规但内容顶满"的 v2 状态整块拒掉**：字段上限算术上界
   ≈665 字符 > 600 的整块上限，因此"5 个人物各 20 字特征 + 3 条 40 字线索 + 60 字场景"
   这种极端组合会被拒绝（退回 v1 状态，不写盘）。真实模型输出远小于此，但这是设计取舍，
   写在用例里（`test_clean_state_rejects_malformed_unknown_version_and_oversized`）。
3. **注入量的上限是"保证"而不是"常常触发"**：v2 合法状态的渲染长度实测上界约 300 字，
   ≤400 的硬上限靠渲染预算兜底（v1 的 80 字上限在大轮数下会真的触发截断，用例钉住）。
4. **`clear_session` 不清 `roleplay`**：与它不清 `summary` 的既有 quirk 同族，按设计稿
   "明确不做"保留；锚点被清掉后轮数不再显示（`turns_since` 返回 `None`）。
5. **快捷气泡没有播报面**：它不装配 `AgentRuntime`，所以 status guard 在那一面无可接
   （不是漏接，用例断言 `sent[0][1].agent is None`）。
6. **`threads` 不进禁播**：它是剧情线索不是人名，进严格档会把正常播报大面积杀成中性行。
   若后续认为线索也算隐私，需要单独一档，不能直接复用严格档。

## 八、风险与回滚

- **影响面**：全部落在 `pet/chat/`（+ `pet/quick_chat.py`）。不新增配置键、不新增开关、
  不迁移磁盘格式（旧会话没有 `roleplay` 键，读到就是空）。
- **风险 1：提示词变长**。v1 ≤80 字、v2 ≤400 字/轮，对照场景卡 ≤1100 字 / 摘要 ≤1200 字 /
  历史窗口 ≤24000 字，v2 约占历史预算的 1.6%。仍是新增 token，成本随扮演会话数线性增长。
- **风险 2：播报更容易退回中性行**。v2 人物姓名进严格档后，播报里出现任何在场人物姓名
  都会被判越界，退回本地真实状态行。方向是"少说一句"（设计稿 §八.2 的裁决）。
- **风险 3：`save_roleplay` 是新的 store 方法**。它复用同一把 io 锁与同一个 `save`，
  不是新通道；但它是"只写一个键"的读-改-写，需要 `store.load` 能读到自己刚提交的
  pending（既有语义，`test_save_roleplay_only_touches_the_roleplay_key` 钉住）。
- **回滚**：`git revert` 该提交即可。已落盘的 `roleplay` 键会成为旧版本里的未知键——
  `ChatSession.from_dict` 在旧版本里忽略未知键、`to_dict` 不会再写它，因此**无残留状态**；
  若一定要清干净，删掉会话 JSON 里的 `roleplay` 即可（或新建会话）。
- **不影响**：agent 工具面、planner、审计、调度器、记忆、设置页、打包。
