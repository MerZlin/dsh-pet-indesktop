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

- 扮演**状态块**（`render_state` 的正文与 `cast`/`threads` 结构）进不了 `AgentRuntime`、
  planner prompt、工具 schema 或结果。**准确口径（R2 修正，见第九节）**：场景卡与人物卡
  的**原文确实**由 `AgentRuntime.status_guard` / `config.agent_status_guard_strict` 持有，
  但只作"不许复述"的禁播片段——它们不进 planner prompt、不进工具 schema/结果，agent 侧
  既不读也不返回。原文写"绝不进 `AgentRuntime`"是不准确的。`pet/chat/agent_tools.py`、
  `pet/chat/providers.py` 一行未改；`test_state_never_reaches_the_planner_or_the_tool_surface`
  对着**真实** `planner_prompt` / `_recent_dialogue` / `agent_registry().schemas()` 钉住，
  R2 又加了 `test_the_runtime_only_holds_the_guard_not_the_roleplay_state`（字段级）
  与 `test_the_window_hands_the_card_to_the_runtime_only_as_a_broadcast_guard`（真装配）；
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
   场景文本仍走它原来那档宽松 guard（再塞进严格档会把「桌子」这类通用名词一并杀掉）。
   `threads`（未收束线索）**进宽松档**、不进严格档——R2 修正，原文写"不进禁播"是缺陷 6，
   裁决与理由见第九节。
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
6. **`threads` 进宽松档**（R2 修正，原写"不进禁播"）：线索是用户私密剧情，"复述一条
   私密线索"与"复述一个人名"是同类泄露。但它是**句子**，进严格档会被 `_guard_fragments`
   按标点/空白拆出「文件」这类通用短词，把正常播报大面积杀成中性行，所以走宽松档：
   整串命中不看长度（2 字线索「钥匙」照样拦），拆开的片段要 ≥4 字才算。1 字线索不进制
   （整串命中会把任何含该字的播报杀光）。已知边界：同义改写的复述仍可能漏过，
   这是既有 guard 机制的形状，不新造第二套检测。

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

## 九、复核轮（2026-10-24 R2）：三路盲审确认的扮演状态缺陷与修复

> 第一节至第八节**保持原样**（只在三处不准确的口径上加了「R2 修正」标注并指向本节）。
> 本节追加三路盲审（两票独立 + 一票裁决）确认的六条缺陷、修法与证据。
> 同一分支 `fix/45-roleplay-state-consistency`，基于 `main` @ `ca64cc39`。

### 9.1 缺陷、修法与回归（逐条）

| # | 缺陷（盲审原文口径） | 修法 | 回归用例 |
|---|---|---|---|
| 1 | 压缩结果被重试后的旧内存状态覆盖 | `save_absorbing` 在 io 锁内回读盘上状态并与内存对账（`roleplay_state.merge_with_disk`），合并结果写回内存；两个窗口在保存后用合并后的状态装配本轮提示词与 guard | `test_save_absorbing_keeps_a_fresher_state_written_by_compaction`、`test_save_absorbing_keeps_the_locally_switched_scene`、`test_retry_after_compaction_injects_the_fresh_state_and_keeps_it_on_disk` |
| 2 | 压缩状态未绑定场景（换卡/迟到压缩把 A 的 cast 挂到 B） | `_commit_summary` 提交时比对「发起压缩时的 `scene_rev`」与锁内 fresh 状态的 `scene_rev`；不一致只写 summary、**保留 fresh 状态** | `test_compaction_discards_the_extraction_when_the_card_changed_in_flight`、`test_compaction_does_not_resurrect_a_state_a_concurrent_window_cleared` |
| 3 | 合法空字段清不掉旧值 | `split_summary_response` 用「标签是否出现」决定键是否存在（显式空 → 空列表）；`merge_extraction` 对空列表**清空**旧值，缺失 / `None` 仍保留 | `test_split_summary_response_tells_missing_fields_from_explicitly_empty_ones`、`test_merge_extraction_clears_old_values_for_explicitly_empty_fields`、`test_compaction_with_explicit_empty_fields_clears_the_old_state` |
| 4 | 轮数少一轮（history 不含当前用户消息） | `turns_since` 增加 `current_turn_id`：锚点即待答消息 → 第 1 轮；否则数「锚点起（含）的用户消息」+ 待答这一轮。三个装配口把待答 id 传进 `build_messages(..., roleplay_turn_id=)` | `test_turns_count_the_pending_user_message`、`test_build_messages_numbers_the_first_and_the_second_turn` + 现代窗 / 经典窗 / 快捷气泡三个真装配用例 |
| 5 | 文档口径不准（`AgentRuntime` 确实持有场景卡 / 人物卡原文） | `roleplay_state` 模块文档与本文三处改成准确表述：guard **确实**持有原文，但只作禁播片段，不进 planner / 工具 schema / 结果；`AgentRuntime` 产品代码一行未改 | `test_the_runtime_only_holds_the_guard_not_the_roleplay_state`、`test_the_window_hands_the_card_to_the_runtime_only_as_a_broadcast_guard`（pin，见 9.5） |
| 6 | cast 之外，threads 是否也该进播报禁播 | **决定：进宽松档**（`thread_fragments`，接到 `runtime.status_guard`）。理由：线索是句子，进严格档会被拆出「文件」这类通用短词杀死正常播报；宽松档整串命中不看长度（2 字线索照样拦）、拆开片段要 ≥4 字 | `test_threads_enter_the_loose_guard_but_one_character_ones_do_not`、`test_guard_fragments_carry_the_v2_cast_names_and_threads`、`test_a_broadcast_line_with_a_state_name_is_dropped` |

缺陷 1 的复现路径（用例就是这么写的）：现代窗持 v1 → 后台压缩成功写入 v2（与 summary 一次
save）→ 回答失败 / 被停止 → `retry_last()` 不经过 `append_message`，手里就是压缩前的旧快照 →
`sync_session` 保留旧 v1 → 整份 `save`。修复后同一路径下：盘上仍是 v2、内存被合并成 v2、
重试这一轮的提示词里有 `在场：格雷（总在擦杯子）` 与 `线索：座钟停在三点十七分`。

### 9.2 修改文件说明（本轮）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/roleplay_state.py` | +115 / −23 | `merge_with_disk`（内存 / 盘上状态对账，缺陷 1）、`turns_since` 加 `current_turn_id` 与含锚点计数（缺陷 4）、`split_summary_response` 区分字段缺失与显式为空（缺陷 3）、`merge_extraction` 支持清空（缺陷 3）、新增 `thread_fragments`（缺陷 6，宽松档），模块文档改准确口径（缺陷 5） |
| `pet/chat/session_store.py` | +13 / −0 | `save_absorbing` 在同一把 io 锁内回读并合并 `roleplay`（缺陷 1）。仍是同一条写盘通道、同一次 `save` |
| `pet/chat/compaction.py` | +24 / −4 | `_commit_summary(..., expect_scene_rev=)` + `_scene_still_matches`：场景指纹不一致时只写 summary（缺陷 2）。两个分支（有 / 无 `.root`）同步改 |
| `pet/chat/prompt.py` | +21 / −3 | `build_messages(..., roleplay_turn_id="")`（缺陷 4）；新增 `roleplay_inputs(config)`——把三面重复的「逐键读场景卡」收成唯一实现（为缺陷 4 的接线腾行数，见 9.4） |
| `pet/chat/widgets.py` | +9 / −15 | 用共享 `roleplay_inputs`、保存后取合并后的状态（缺陷 1）、传 `roleplay_turn_id`（缺陷 4）、`status_guard` 并入 `thread_fragments`（缺陷 6）。**净减 6 行**（2767 → 2761，行数预算只降不升） |
| `pet/chat/legacy_widgets.py` | +9 / −14 | 与 widgets.py 同款四处，不留第二套行为 |
| `pet/quick_chat.py` | +5 / −5 | 用共享 `roleplay_inputs`、传 `roleplay_turn_id`（它没有 agent 运行环境，因此没有播报档可接） |
| `tests/test_chat_roleplay_state.py` | +489 / −9 | 51 例（原 36 例 + 本轮 15 例）；另修掉两处**既有**时钟边界抖动（`_state()` 全等比较跨秒失败，改比场景身份字段，见 9.6 之后的说明） |
| `docs/PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` | 三处口径修正 + 本节 | 「绝不进 AgentRuntime / threads 不进禁播」改成准确表述并标注 R2；追加本节 |
| `docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md` | +4 / −0 | 设计稿 §三 补一句现状澄清（guard 形态确实持有原文） |
| `docs/INDEX.md` | 1 行 | 报告条目补一句复核轮内容（仍为同一条登记，不新增文档） |

**未改动（按硬约束）**：`pet/chat/agent_tools.py`、`pet/chat/providers.py`（`AgentRuntime`
产品代码一行未改）、scheduler / overlay / settings / app services、`pet/app.py`、
`CHAT_WIDGETS_PY_LINE_BUDGET`。**不新增** LLM 调用、配置键、写盘通道或线程。

### 9.3 性能分析（本轮新增路径，实测）

**方法**：`PYTHONPATH=. python .scratch/bench_rpstate_r2.py`（每个函数 2000 次 × 3 轮取最好值）。
环境：Windows 11 / CPython **3.13.7** / 本机桌面会话。

| 指标 | 实测 | 触发频率 |
|---|---:|---|
| `merge_with_disk`（同场戏：压缩产出回流） | **71.2 µs** | 每条消息一次（`save_absorbing` 内） |
| `merge_with_disk`（换卡：内存胜出） | **50.3 µs** | 同上，只在换卡那一次走这条分支 |
| `clean_state(v2, 3 线索)`（对照） | **45.0 µs** | 既有 |
| `thread_fragments`(v2, 3 线索) | **45.8 µs** | 每条消息一次（与既有 `guard_fragments` 45.9 µs 同档） |
| `turns_since`（带待答 id） | **27.3 µs** | 每条消息一次（注入路径内） |
| `split_summary_response`（显式空字段） | **2.9 µs** | 仅压缩时 |
| `merge_extraction`（显式空 → 清空） | **71.8 µs** | 仅压缩时 |
| `_commit_summary` 多出的一次 `clean_state` | **45.0 µs** | 仅压缩时（后台线程，锁内） |

**逐条回答**：

1. **稳态开销变化**：每条消息的发送路径新增 **≈0.12 ms**（`save_absorbing` 内的
   `merge_with_disk` 71 µs + `thread_fragments` 46 µs）。`turns_since` 的 27 µs 是替换原有
   同一条调用（旧实现同样数一遍列表）。对照同一路径既有的整会话序列化 0.17 ms（40 条消息）
   与以秒计的模型请求，这档开销在噪声里但**不是零**，如实记在这里。
2. **新增路径的绝对成本与触发频率**：压缩提交多一次 `clean_state`（45 µs，后台线程、锁内，
   压缩本身已是后台 HTTP 请求）；`merge_with_disk` 只在 `save_absorbing`（每条消息一次）与
   压缩后的第一次保存里跑。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有**。缺陷 1 的「回读」用的是
   `save_absorbing` 本来就有的那一次 `store.load`（同一把 io 锁、同一份 pending 语义），
   没有新增读；缺陷 2 的比对只在 `_commit_summary` 锁内已有的 `load` 结果上做内存比较；
   缺陷 4 只多一个参数；缺陷 6 只多一次纯函数拼接。仍然是**一次** `save`、零新线程。
4. **内存增长**：无新缓存、无新进程级结构；状态块上限未变（v1 ≤300 / v2 ≤600 字符）。

### 9.4 行数预算

`pet/chat/widgets.py` 从 **2767 → 2761** 行（预算 `CHAT_WIDGETS_PY_LINE_BUDGET = 2767`
未动）。缺陷 4 需要三个装配口各传一个参数、缺陷 1 需要在保存后取合并结果——为了不把新增
职责塞进骨架文件，把三面重复的「逐键读场景卡」（现代窗 11 行 + 经典窗 9 行 + 快捷气泡 4 行）
收进 `pet/chat/prompt.py:roleplay_inputs`（零 Qt、零磁盘的唯一实现）。
`test_c_line_structural_line_budgets` 仍绿。

### 9.5 测试与消融（逐缺陷先红后绿）

| 阶段 | 命令 | 结果 |
|---|---|---|
| 红（新用例 + 旧实现） | `pytest tests/test_chat_roleplay_state.py -q` | **15 failed / 35 passed**（新用例全红，且红在各自缺陷上） |
| 绿 | `pytest tests/test_chat_roleplay_state.py -q` | **51 passed**（连跑 3 次稳定：3.44 / 3.18 / 3.23 s） |
| 全部 chat 族 + 存储 + 架构 + 报告纪律 | `pytest tests/test_chat_*.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_session_store_async.py tests/test_architecture.py tests/test_pr_report_discipline.py -q` | **1004 passed / 1 skipped**（82.87 s） |
| 静态检查 | `python -m ruff check pet tests` | All checks passed |
| 编译 | `python -m py_compile <7 个实现文件>` | 通过 |

**逐缺陷消融**（`python .scratch/ablate_rpstate.py`：临时回退一条修复 → 跑它的用例 → 恢复）：

| 缺陷 | 回退后 | 恢复后 |
|---|---|---|
| 1 保存路径回读合并 | 2 failed | 2 passed |
| 2 压缩状态绑定场景 | 2 failed | 2 passed |
| 3 显式空字段清空 | 3 failed | 3 passed |
| 4 轮数少一轮（函数 + 调用口径一起回退） | 5 failed | 5 passed |
| 6 threads 进宽松 guard | 4 failed | 4 passed |
| 全部恢复 | — | 51 passed |

缺陷 5 **没有产品行为改动**（`AgentRuntime` 按硬约束一行未改），因此它的两条用例是
**pin 而不是红→绿**：修复前后都绿，钉住的是「runtime 里只有 guard 形态持有原文、其余字段 /
planner / 工具 schema / 最近对话零状态内容」这一事实——正是文档改成准确表述的依据。

### 9.6 实机运行记录（本轮）

**本机真实环境**（Windows 11 / CPython 3.13.7 / 真 Qt `QApplication`，offscreen），
命令：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/probe_rpstate_r2.py`
（真 `Config` → 真 `ChatWindow` / 真 `LegacyChatWindow` / 真 `QuickChatBubble` → 真
`SessionStore` 落盘；`service.send` 只拦在网络边界上）：

```text
== 现代窗：两轮真装配的轮数 ==
    【场景状态】 / 场景：雨夜的便利店，灯管忽明忽暗。 / 本场第 1 轮
    【场景状态】 / 场景：雨夜的便利店，灯管忽明忽暗。 / 本场第 2 轮
   runtime.status_guard = ('雨夜的便利店，灯管忽明忽暗。', '店员阿澈：总在擦同一个杯子。')
   agent_status_guard_strict = ('店员阿澈：总在擦同一个杯子。',)
== 现代窗：压缩写盘 → 重试 ==
   重试前盘上 roleplay = {"v": 1, "scene_rev": "5bbf306dfdec", ..., "source": "scene_switch"}
   压缩产出（v2）后盘上 roleplay = {"v": 2, ...,
       "cast": [{"name": "格雷", "note": "总在擦杯子"}], "threads": ["座钟停在三点十七分"]}
    重试这一轮注入：在场：格雷（总在擦杯子） / 线索：座钟停在三点十七分 / 本场第 2 轮
   重试这一轮 status_guard = ('雨夜的便利店，灯管忽明忽暗。', '店员阿澈：总在擦同一个杯子。', '座钟停在三点十七分')
   重试这一轮 strict = ('店员阿澈：总在擦同一个杯子。', '格雷')
   重试后盘上 roleplay = {"v": 2, ..., "threads": ["座钟停在三点十七分"]}
   runtime 除 status_guard 外含状态内容的字段 = 无
== 经典窗：两轮真装配的轮数 ==   → 本场第 1 轮 / 本场第 2 轮
== 快捷气泡：两轮真装配的轮数 == → 本场第 1 轮 / 本场第 2 轮
```

这一段同时证明了本轮修复在**真装配链**上的效果：① 三面轮数都是 1、2（缺陷 4）；
② 压缩写盘 → 重试后盘上仍是 v2，且重试这一轮就用上了 `cast` / `threads`（缺陷 1）；
③ 线索进了宽松档 `status_guard`、姓名仍在严格档（缺陷 6）；④ runtime 里除 `status_guard`
外没有任何状态内容（缺陷 5 的准确口径）。

**用户可见行为**：窗口没有真的弹到桌面上（offscreen），所以「列表标题 / 气泡外观」这类要
人眼看的部分本轮**没有人眼验收记录**；能自动断言的部分（提示词、落盘、guard、runtime 字段）
全部由用例与上面这段探针覆盖。

**无法自动验证的能力（如实登记）**：真实模型是否按 `STATE_PROMPT` 在「没有内容时」真的输出
`在场人物：`（带空值）而不是省略整行——本机**没有发过真实压缩请求**（探针里的 provider 是
替身）。缺陷 3 修的是「模型给了空字段时我们能不能清空」，不是「模型会不会给空字段」。

**既有抖动顺手修掉的两处**（不是本轮缺陷，但在同一条用例集里会偶发红）：
`test_malformed_state_block_keeps_the_old_state` 与 `test_save_roleplay_only_touches_the_roleplay_key`
原来用 `fresh.roleplay == _state()` 做全等比较，而 `_state()` 的 `started_at` 取「当前秒」——
跨秒就红。现在比场景身份字段（`v`/`scene_rev`/`scene`/`source`）＋断言 v1 无 cast/threads，
含义不变、不再依赖时钟边界（复跑 6 次稳定）。

### 9.7 本轮确认的已知边界

1. **锚点被摘要覆盖后不显示轮数**：`turns_since` 的「锚点不在窗口里 → None」没变。现代窗的
   `history` 过滤了被 `covered` 覆盖的消息，因此压缩之后锚点常常不在窗口里，轮数会消失。
   这是「宁可少说一句也不报假数字」的既有裁决，本轮**未改**（改它要把轮数锚点与摘要覆盖
   解耦，属设计变更，不在本轮缺陷范围内）。
2. **`threads` 的复述保护是整串 / 实体片段匹配**：同义改写的复述仍可能漏过；这是既有 guard
   机制的形状，本轮不新造第二套检测。1 字线索不进 guard（整串命中会杀光含该字的播报）。
3. **缺陷 2 的判据是 `scene_rev` 相等**：同一张卡演了两场（中间换走再换回）时指纹相同，
   迟到压缩仍会被接受——`scene_rev` 是设计稿写定的场景身份，没有第二把更细的钥匙。
4. **`save_absorbing` 的对账以「同一场戏盘上为准」**：盘上是写入序最新的整份快照，因此同一
   `scene_rev` 下内存里的手改会被盘上覆盖。这是缺陷 1 的方向性选择（盘上更新不许被陈旧内存
   冲掉），`test_save_absorbing_keeps_the_locally_switched_scene` 钉住反方向（换卡时内存胜出）。

## 十、复核轮（2026-10-24 R3）：清空卡片后旧状态复活 / 跨场景压缩

> 第九节（R2）保持原样。本节追加**第二轮**审查确认的两条 P2 及其修复证据。
> 同一分支的第二段：`fix/45-roleplay-state-consistency-2`，基于 `main` @ `1a719ed2`。

### 10.1 缺陷、修法与契约

| # | 缺陷（复现链） | 修法 | 回归用例 |
|---|---|---|---|
| A | **清空场景卡/人物卡后旧状态复活**：会话有 v2 状态 → 用户在设置里把两张卡都清空（扮演仍开）→ `next_state` 返回 `{}`、`sync_session` 清内存 → 现代窗/经典窗 `save_absorbing` → `merge_with_disk` 把「内存空」当成需要补齐，返回盘上旧状态 → 旧场景/人物/线索重新注入并落盘。快捷气泡（`save_roleplay({})`）反而清得掉，三面不一致 | 把「显式清空」升为一等概念：新增 `roleplay_state.explicit_clear(scene, cast)`（扮演开 + 两张卡都空）；`merge_with_disk(..., cleared=)` 在该情形**直接返回 `{}`**（清空是决定，不是缺失）；`SessionStore.save_absorbing(..., roleplay_cleared=)` 把声明透传下去并删掉盘上状态；现代窗/经典窗在装配口算这个标志。扮演**关闭**时不调用 `sync_session`、也不传标志 ⇒ 旧状态按设计保留 | `test_merge_with_disk_tells_an_explicit_clear_from_a_missing_snapshot`、`test_save_absorbing_deletes_the_disk_state_when_the_cards_were_cleared`、`test_clearing_both_cards_deletes_the_state_on_disk_and_stops_injecting`（现代窗真装配）、`test_classic_window_clears_the_state_when_both_cards_are_cleared`、`test_quick_chat_clears_the_state_when_both_cards_are_cleared`（三面一致，pin）、`test_clearing_the_cards_while_roleplay_is_off_keeps_the_state` |
| B | **跨场景压缩仍把旧剧情挂到新场景**：场景 A 有达到阈值的未覆盖历史 → 换卡为 B → 发第一条消息 → 压缩取 A 的旧消息，抽取结果并入 B（`expect_scene_rev` 只比读取时的卡指纹，B 仍是 B，故放行）。A→B→A 也会通过 rev 检查；迟到压缩还能用旧快照覆盖第二次 A 的新 `anchor` | 压缩任务绑定**被摘要历史的场景边界**：`plan_compaction(..., scene_anchor=)` 只取锚点（含）之后的消息，锚点不在这一批里就一条都不摘要；`schedule_compaction(..., scene_anchor=)` 在 `to_summarize` 为空时**不排线程、不发请求**；`_run` 读到盘上状态后先与调度时的边界对账（不一致就这一轮不压）；提交判据从 `scene_rev` 升级为完整场景身份 `(scene_rev, anchor)`（`roleplay_state.scene_identity`）——不一致只写 summary、保留盘上状态 | `test_plan_compaction_never_reaches_before_the_scene_anchor`、`test_a_card_switch_stops_the_old_scene_from_being_summarized`、`test_compaction_after_a_card_switch_summarizes_only_the_new_scene`、`test_a_late_compaction_cannot_overwrite_the_new_anchor_after_a_b_a`、`test_modern_window_binds_compaction_to_the_scene_anchor`（真装配） |

**契约（写进各函数 docstring，契约就是判据）**：

| 情形 | 内存 | 盘上应有 | 谁负责 |
|---|---|---|---|
| 显式清空（扮演开 + 两张卡都空） | `{}` | **无 `roleplay` 键** | 调用方传 `save_absorbing(roleplay_cleared=True)` |
| 手里没有快照（本窗没同步过） | 空 | 保持盘上 | `merge_with_disk(cleared=False)` 按盘上补 |
| 扮演关闭（卡清不清都一样） | 原样保留 | 原样保留 | 调用方**不调** `sync_session`、不传标志 |
| 同一场戏（含压缩产物回流） | 盘上为准 | 盘上 | `merge_with_disk` 比 `scene_rev` |
| 换了场（本窗刚改卡） | 内存为准 | 下一次保存写回 | `merge_with_disk` 比 `scene_rev` |

`anchor` 是否足以表达"被摘要历史的下边界"——这是本轮唯一需要论证的设计点，结论是**够用，且不需要新字段**：

1. `anchor` 在 R2 已落盘（`roleplay_state.ANCHOR_MAX_CHARS`、`turns_since` 已在用），语义是"这一场戏的第一条消息"（装配口把刚落盘的待答消息 id 当锚点）；
2. 它与 `scene_rev`（哪一版卡）**正交**：同一张卡演两次 → rev 相同、anchor 不同，正好区分 A→B→A；
3. 它同时是"边界"和"轮数锚点"，两处口径一致（同一个字段，不是第二套真相）；
4. 边界不可知（锚点不在这一批消息里 / 被裁掉）时按"这一轮不压"处理——失败方向是少压一次摘要，不是压错一场戏。

**不新增**：LLM 调用、配置键、写盘通道、线程。压缩仍然是那一个后台线程、那一次 `save`。

### 10.2 修改文件说明（本轮）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/roleplay_state.py` | +47 / −1 | 新增 `explicit_clear(scene, cast)`（缺陷 A 的判据）、`scene_identity(state)`（缺陷 B 的场景身份）；`merge_with_disk(..., cleared=False)` 支持"显式清空直接判空"；`sync_session` 文档写清返回 `{}` 的两种含义与调用方义务 |
| `pet/chat/session_store.py` | +8 / −2 | `save_absorbing(session, *, roleplay_cleared=False)`：把"显式清空"透传给 `merge_with_disk`，盘上旧状态被删掉而不是补齐；仍是同一把 io 锁、同一次 `save` |
| `pet/chat/compaction.py` | +82 / −23 | `plan_compaction(..., scene_anchor=)` + 新增 `_scene_boundary`（边界不可知 → 空计划）；`schedule_compaction(..., scene_anchor=)`（无本场历史 → 不排线程）；`_run` 的边界一致性闸（盘上锚点 ≠ 调度边界 → 这一轮不压）；`_commit_summary(..., expect_identity=)` / `_scene_still_matches` 改成比 `(scene_rev, anchor)` |
| `pet/chat/widgets.py` | +9 / −2 | 装配口：算 `roleplay_cleared` 传给 `save_absorbing`；`schedule_compaction(scene_anchor=...)` 传本场锚点。**2761 → 2768 行**（预算 2771 未动） |
| `pet/chat/legacy_widgets.py` | +6 / −2 | 与 widgets.py 同款的两处（缺陷 A 的清空标志），不留第二套行为 |
| `tests/test_chat_roleplay_state.py` | +403 / −2 | 11 条新用例（缺陷 A 6 条、缺陷 B 5 条）；`_run_compaction` 测试替身转发 `scene_anchor` / `messages` |
| `docs/PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` | 本节 | 追加 R3 一节（口径、契约、证据） |
| `docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md` | +2 / −0 | §五 生命周期表补「清空两张卡」一行、§四 补压缩绑定场景边界一句（没有新的机制，只是把既有裁决写进设计稿） |
| `docs/INDEX.md` | 1 行 | 报告条目追加一句 R3 内容（仍为同一条登记，不新增文档） |

**未改动（按硬约束）**：`pet/chat/agent_tools.py`、`pet/chat/providers.py`（`AgentRuntime`
产品代码一行未改）、scheduler / overlay / settings / app services、`pet/app.py`、
`CHAT_WIDGETS_PY_LINE_BUDGET`。

### 10.3 性能分析（本轮新增路径，实测）

**方法**：`PYTHONPATH=. python .scratch/bench_rpstate_r3.py`（每项 2000 次 × 3 轮取最好值）。
环境：Windows 11 / CPython **3.13.7** / 本机桌面会话。

| 指标 | 实测 | 触发频率 |
|---|---:|---|
| `explicit_clear(两张卡都空)` | **0.2 µs** | 每条消息一次（两窗装配口） |
| `explicit_clear(有卡)` | **1.3 µs** | 同上 |
| `merge_with_disk({}, v2, cleared=True)` | **0.1 µs** | 每条消息一次（`save_absorbing` 内，清空后提前返回） |
| `merge_with_disk(换卡)`（对照，既有） | 89.9 µs | 换卡那一次 |
| `scene_identity(v2)` | **38.1 µs** | 仅压缩时（后台线程，读一次 + 提交一次） |
| `plan_compaction(40 条, 无边界)`（对照，既有） | 9.9 µs | 每条消息一次（调度护栏内） |
| `plan_compaction(40 条, 带锚点)` | **10.2 µs**（+0.3 µs） | 同上（扮演会话） |
| `plan_compaction(400 条, 无边界)`（对照） | 104.9 µs | 长历史 |
| `plan_compaction(400 条, 带锚点)` | **105.6 µs**（+0.7 µs） | 同上 |
| `plan_compaction(400 条, 锚点不在窗口)` | **91.8 µs**（更便宜：提前返回空计划） | 换卡第一轮 |

**逐条回答**：

1. **稳态开销变化**：每条消息的发送路径新增 **≈0.3 µs**（`explicit_clear` + 两处早返回）——
   与既有的 `merge_with_disk`（89.9 µs，本来就有）相比在噪声之下；扮演关着时是 0（不进任何
   新分支）。压缩调度护栏内的边界扫描是 **+0.3 µs（40 条）/ +0.7 µs（400 条）**，比它已经
   在做的那次遍历低一个数量级。
2. **新增路径的绝对成本与触发频率**：`scene_identity` 的 38.1 µs 每次压缩付两次（读快照、
   提交），都在**后台线程**、且压缩本身是一次 HTTP 请求；换卡第一轮反而更快（空计划提前返回）。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有**。缺陷 A 只多一个布尔参数（写盘仍是
   那次 `save`，而且清空后盘上少一个键）；缺陷 B 只多一个字符串参数与一次纯内存比对，
   请求数**减少**（换卡第一轮不发请求）。零新增配置键、零新增写盘通道、零新增线程。
4. **内存增长**：无新缓存、无新进程级结构；状态块上限未变（v1 ≤300 / v2 ≤600 字符）。

### 10.4 行数预算

`pet/chat/widgets.py` **2761 → 2768** 行（预算 `CHAT_WIDGETS_PY_LINE_BUDGET = 2771` 未动，
余量 3 行）。新增的两处接线（清空标志、场景边界）都在装配口，责任本来就在这个文件；
详细解释写进 `roleplay_state.explicit_clear` / `compaction.plan_compaction` 的 docstring，
窗口侧只留两行指向它。`test_c_line_structural_line_budgets` 仍绿。**余量已经只剩 3 行，
下一次改这两个装配口应当先把「扮演装配」抽成 `pet/chat/` 下的责任模块**（与预算表里写明的
方向一致），而不是继续在这个文件里加行。

### 10.5 测试与消融（逐缺陷先红后绿）

| 阶段 | 命令 | 结果 |
|---|---|---|
| 基线（改动前） | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **79 passed** |
| 红（新用例 + 旧实现） | 同上 | **16 failed / 46 passed**：9 条新用例红（现代窗/经典窗清空后 `【场景状态】`仍在、`plan/schedule` 无边界参数）+ 7 条既有用例红在新契约参数上（契约缺口，`TypeError`） |
| 红（缺陷 A 的行为红） | 同上 | 断言原文：`assert '【场景状态】' not in ...` / 片段 `场景：雨夜的便利店，灯管忽明忽暗。/ 在场：格雷（总在擦杯子）` —— 即"清空后旧状态复活" |
| 红（缺陷 B 的行为红） | `PYTHONPATH=. python .scratch/probe_b_baseline.py`（修前旧 API 探针） | `scheduled=True`、`请求里出现 A 的正文: True`、`A 的人物挂到 B 上了: True` |
| 绿 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **90 passed**（51+28 既有 + 11 新） |
| 绿（连跑） | 同上 ×3 | 90 passed / 5.83 s、5.94 s、5.86 s |

**逐缺陷消融**（`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/ablate_rpstate_r3.py`：
临时回退一条修复 → 跑它的用例 → 按字节恢复）：

| 消融 | 回退后 | 恢复后 |
|---|---|---|
| A：`merge_with_disk` 忽略显式清空声明 | **4 failed / 2 passed**（红：单元 / store / 现代窗 / 经典窗；绿的两条正是 pin：快捷气泡本来就对、扮演关着保留状态） | 6 passed |
| B：调度口不传场景边界 | **2 failed / 1 passed**（红：换卡首轮仍发请求、B 首轮的请求里带 A 的正文；纯函数因自己仍带边界而绿） | 3 passed |
| B：计划层忽略边界（边界恒为 0） | **3 failed** | 3 passed |
| B：提交只比卡指纹（`scene_rev`） | **1 failed / 2 passed**（红的正是 A→B→A 迟到写；另两条本来 rev 就不同，仍被挡住） | 3 passed |
| 全部恢复 | — | **90 passed** |

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests` | All checks passed |
| 编译 | `python -m py_compile pet/chat/{roleplay_state,compaction,session_store,widgets,legacy_widgets}.py` | 通过 |
| 新用例 + 压缩 + 架构 + 报告纪律 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py tests/test_architecture.py tests/test_pr_report_discipline.py -q` | **394 passed** |
| 全部 chat 族 + 快捷 + 会话存储 | `pytest tests/test_chat_*.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_session_store_async.py -q` | **717 passed / 1 skipped**（81.04 s） |
| 扮演/提示词/记忆/播报 族 | `pytest tests/test_chat_roleplay.py tests/test_chat_time_awareness.py tests/test_chat_memory.py tests/test_chat_agent_progress.py -q` | 含在上一条内 |
| 功能门/灵动岛对话/主动播报 | `pytest tests/test_island_chat.py tests/test_island_chat_identity.py tests/test_overlay_chat_proactive.py tests/test_feature_modules_gating.py -q` | **146 passed** |
| 受影响族合计（收尾复跑） | `pytest tests/test_chat_*.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_session_store_async.py tests/test_architecture.py tests/test_pr_report_discipline.py -q` | **1021 passed / 1 skipped**（84.55 s） |
| 全量 | 未跑（按指令只跑聚焦族） | — |

### 10.6 实机运行记录（本轮）

**本机真实环境**（Windows 11 / CPython 3.13.7 / 真 Qt `QApplication`，offscreen），
命令：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/probe_rpstate_r3.py`
（真 `Config` → 真 `ChatWindow` / 真 `LegacyChatWindow` / 真 `QuickChatBubble` → 真
`SessionStore` 落盘；`service.send` 与压缩 provider 只拦在网络边界上）：

```text
== A. 清空两张卡之后（三个面）==
  [现代窗] 清空前盘上 roleplay: cast=[{'name': '格雷', 'note': '总在擦杯子'}] threads=['座钟停在三点十七分']
  [现代窗] 清空后盘上 roleplay: {} / 文件里有 roleplay 键: False
  [现代窗] 这一轮 system 含【场景状态】: False / 含旧场景: False / 含旧人物: False / 含旧线索: False
  [现代窗] 下下轮盘上 roleplay: {}
  [经典窗] …同上（盘上 {}、文件无键、system 四处皆 False、下下轮仍是 {}）
  [快捷气泡] …同上
== A. 扮演关闭 + 清空两张卡（按设计保留旧状态）==
  关着清卡后盘上 roleplay 仍是同一场: True / cast 还在: True / threads 还在: True
  这一轮 system 含【场景状态】: False
== B. 换卡为 B 的第一轮（真窗口 + 真 store + 真 schedule_compaction）==
  压缩请求条数: 0（修前是 1，请求里带 A 的正文）
  请求里出现 A 的正文: False
  盘上 roleplay: {"v": 1, "scene_rev": "17f9ba613938", "scene": "天台，风很大。", "anchor": "fe27b07f…"}
  盘上 summary: {}
  A 的人物挂到 B 上了: False
  当前卡指纹仍是 B: True
  compaction_applied 回调次数: 0
  B 攒够历史后请求条数: 3
  每个请求里出现 A 的正文: [False, False, False]
  cast/threads: [{'name': '格雷', 'note': '总在擦杯子'}] / ['座钟停在三点十七分']
  锚点仍是 B 的入场消息: fe27b07f3b8248e9afa61214ee1b97fe
== B. A→B→A 迟到写（提交时比完整场景身份）==
  scheduled: True / 回调: 1
  摘要（与场景身份无关，照写）: '摘要正文'
  盘上锚点: m22（修前会被盖回 m1）
  盘上 cast/threads: None / None
```

这一段同时证明了本轮的六件事：① 三个面清空之后盘上**没有** `roleplay` 键（不只是空 dict），
下一轮仍是空的；② 清空那一轮的 system 里旧场景/人物/线索四处皆无；③ 扮演关着时清卡不删状态
（`scene_rev` 不变、`cast`/`threads` 还在）；④ 换卡为 B 的第一轮**一个压缩请求都没发**
（修前是 1 个、且请求里带 A 的正文），盘上状态与 summary 都没被旧剧情污染；⑤ B 攒够自己的
历史之后才压缩，请求里 A 的正文 0 处，`anchor` 仍是 B 的入场消息；⑥ A→B→A 的迟到压缩照写
摘要，但**不覆盖**新锚点、也不写入上一场的 `cast`/`threads`。

**用户可见行为**：窗口没有真的弹到桌面上（offscreen），所以"清空后在设置里看到什么、气泡外观"
这类要人眼看的部分本轮**没有人眼验收记录**；能自动断言的部分（盘上内容、提示词内容、请求内容、
回调次数）全部由用例与上面这段探针覆盖。

**无法自动验证的能力（如实登记）**：真实模型在"换卡后的第一轮"会不会因为请求里只有本场历史而
给出更准的 cast/threads——本机**没有发过真实压缩请求**（探针里的 provider 是替身，只回放固定
字符串）。缺陷 B 修的是"不该给它上一场的剧情"，不是"它抽取的质量"。

### 10.7 本轮确认的已知边界

1. **换卡之后，上一场的未覆盖历史不再被自动摘要**：边界规则是"只摘要本场 anchor 之后"，
   所以 A 的历史会一直留在会话里（未覆盖 ⇒ 仍进 history 窗口），直到用户把那张卡演回去。
   这是"宁可多带一点上下文，也不许把 A 的剧情抽成 B 的状态"的方向性取舍；要同时满足两端，
   得把"摘要正文"与"结构化状态抽取"拆成两个请求（新增一次 LLM 调用），**不在本轮范围**。
2. **边界不可知时这一轮不压**：换卡第一轮的锚点正好是待答消息（装配口传的历史不含它），
   因此那一轮 `to_summarize` 为空、不发请求；下一轮锚点进入历史，自然恢复。
3. **边界一致性闸会跳过整轮压缩**：调度时的边界（内存里的状态）与后台读到的盘上状态锚点不一致
   （典型是多窗口并发换卡）时，这一轮**不发请求**，只写一行 info 日志；下一轮重来。
4. **`explicit_clear` 只看两张卡是否都空**：卡里写了凭据形态文本时 `clean_state` 会拒绝整块，
   但 `explicit_clear` 返回 False（那不是用户清空），盘上旧状态保留——沿用"宁可旧、不要错"。

## 十一、复核轮（2026-10-24 R3-2）：旧场摘要污染新场抽取 / 清空聊天记录后压缩停摆

> 第十节（R3）保持原样——本轮**顺带把它从误写入的追加脚本还原成正文**（见 11.8）。
> 本节追加**第三轮**审查（astra 确认）的两条 P2 与修复证据。
> 同一分支的第三段：`fix/45-roleplay-state-consistency-3`，基于 `main` @ `93459ced`。

### 11.1 缺陷、修法与回归（逐条）

| # | 缺陷（复现链） | 修法 | 回归用例 |
|---|---|---|---|
| A | **旧场景摘要污染新场景的 v2 抽取**：A 场已产生 `summary` → 换 B → 窗口把会话级 `summary.text` 原样当 `prev_summary` → `build_summary_request()` 放进「已有摘要」→ 同一个请求又追加 `STATE_PROMPT` 要求抽取「本场」人物/线索；而 `scene_anchor` 只过滤 `to_summarize`、没过滤已有摘要，于是 A 的正文仍是 B 的抽取输入。B 的 `(scene_rev, anchor)` 从头到尾没变，提交检查放行 | **摘自带场景身份 + 请求层数据隔离**：① `summary` 新增 `scene_rev` / `scene_anchor`（`compaction.SUMMARY_SCENE_REV_KEY` / `SUMMARY_SCENE_ANCHOR_KEY`），由 `_run` 用本次压缩的场景身份盖上（`_stamp_scene_identity`；**没有状态 → 一个键都不加**，摘要块形状逐字节不变）；② 新纯函数 `summary_for_scene(summary, state)` 是唯一判据——无状态 → 原样复用；身份完全一致（`scene_rev`+`anchor` 都比）→ 复用，摘要接续；身份不同**或没有身份**（旧数据）→ 空串，本场重新开始；③ `_run` 从**同一次盘上读取**（`_session_snapshot`，原来那次 `load` 多读一个已在内存里的 `session.summary`）拿摘要与状态：扮演会话用盘上那一份（身份与正文是同一次写入，只有它能被验证），调用方传下来的 `prev_summary` 只在**非扮演会话**继续使用 | `test_a_summary_only_feeds_the_request_of_its_own_scene`（真值表）、`test_a_previous_scene_summary_never_reaches_the_extraction_request`（A→B，请求里 A 的摘要正文 0 处）、`test_a_summary_without_scene_identity_restarts_in_a_roleplay_scene`（老摘要安全降级）、`test_a_summary_of_the_same_scene_still_carries_over`（同场接续 + 重新盖身份）、`test_a_non_roleplay_session_keeps_the_old_request_and_summary_shape`（非扮演逐字节不变，pin） |
| B | **清空聊天记录后 anchor 失效，自动压缩永久停摆**：`store.clear()` 只清 `messages`、保留 `roleplay` → `next_state` 同卡继续返回旧 `anchor` → 那条消息已删 → `compaction._scene_boundary` 永远返回"边界不可知" → 每轮 `plan_compaction` 都是空计划，压缩再也不安排（不是"跳过一轮"，是**永久**） | **同卡也要重绑边界**：① `roleplay_state._anchor_still_there(state, session)` —— 只在判得清时回答 `False`（状态没有锚点 → 不算失效；会话一条消息都没有 → 判不清，不动）；② `sync_session` 在指纹相同但锚点已不在 `session.messages` 里时，走**与换卡同一条路径**重建（`next_state(None, ...)`：新锚点=本轮 `anchor`、`started_at` 重置、旧 `cast`/`threads` 一并丢弃——那批人物线索属于已被删掉的正文）；③ `merge_with_disk` 的判据从"只比 `scene_rev`"升级为**完整场景身份** `(scene_rev, anchor)`：否则清空后本窗刚重绑的边界会被盘上旧锚点**当场冲掉**（`save_absorbing` 每条消息都跑），停摆照旧 | `test_clearing_the_chat_record_rebinds_the_scene_boundary`（单元 + 幂等）、`test_merge_with_disk_keeps_the_rebound_anchor_of_a_second_scene`、`test_compaction_resumes_after_the_chat_record_was_cleared`（真 `ChatWindow.clear_session` + 真 store + 22 轮真实发送 + 真压缩：请求真的再发一次）、`test_clearing_one_session_leaves_the_other_sessions_state_alone`（不误删无关会话，pin） |

**为什么不用 `store.clear()` 里退役 roleplay**（另一种允许的修法）：那会把"第四种状态形状"塞进存储层（`clear` 目前只碰 `messages`），而且挡不住另外两条同族路径——手删会话 JSON 里的消息、别的窗口清空后本窗手里的死锚点。判据放在 `sync_session` 这一个 seam 上，三个聊天面**自动一致**（现代窗 / 经典窗 / 快捷气泡都只经它），并且是自愈的：清空后第一条消息就重绑。

**契约（写进各函数 docstring，契约就是判据）**：

| 情形 | 判定 | 结果 | 谁负责 |
|---|---|---|---|
| 摘要身份 == 当前场景身份 | `(scene_rev, anchor)` 相等 | 摘要接续（`【已有摘要】` + 正文进请求） | `summary_for_scene` |
| 摘要身份 != 当前（上一场 / A→B→A 的第二场） | 不等 | 摘要不进请求，本场重新开始 | `summary_for_scene` |
| 摘要没有场景身份（本字段之前写下） | 未知 → 按"不是本场" | 同上（安全降级，代价见 11.7.1） | `summary_for_scene` |
| 非扮演 / 无状态会话 | 不判 | 逐字节旧行为：摘要照进请求、摘要块不长新键 | `summary_for_scene` + `_stamp_scene_identity` |
| 同卡、锚点还在会话消息里 | `_anchor_still_there` 真 | 状态原样（轮数不归零、不刷新起点） | `sync_session` |
| 同卡、锚点已不在会话消息里 | 假 | 按新的一场重建（新锚点、起点重置、丢弃 cast/threads） | `sync_session` |
| 会话里一条消息都没有 | 判不清 | 状态不动，下一次有消息再判 | `_anchor_still_there` |

**不新增**：LLM 调用、配置键、写盘通道、线程。摘要在**既有的那次 save** 里多两个短键；压缩读取仍是既有的那一次 `load`。

### 11.2 修改文件说明（本轮）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/compaction.py` | +67 / −9 | 缺陷 A：新增 `SUMMARY_SCENE_REV_KEY` / `SUMMARY_SCENE_ANCHOR_KEY`（摘要自记的场景身份）、`summary_for_scene(summary, state)`（唯一判据）、`_stamp_scene_identity(summary, identity)`（提交前盖章，无状态不加键）；`_session_roleplay` → `_session_snapshot`（一次 load 同时给出 `summary` 与状态，零新增 I/O）；`_run` 扮演会话改用盘上摘要并盖章，非扮演会话仍用调用方传入的那份 |
| `pet/chat/roleplay_state.py` | +47 / −8 | 缺陷 B：新增 `_anchor_still_there(state, session)`；`sync_session` 同卡但锚点失效 → 按新的一场重建；`merge_with_disk` 判据升级为完整场景身份（否则重绑被盘上旧锚点当场冲掉）；新增 `_identity()`（已清洗状态的比较不重复跑 `clean_state`，`scene_identity` 改为它的包装，公开语义不变） |
| `tests/test_chat_roleplay_state.py` | +311 / −5 | 9 条新用例（缺陷 A 5 条、缺陷 B 4 条，其中 2 条是 pin）；`_run_compaction` 测试替身支持 `prev_summary`；`test_modern_window_puts_state_names_into_the_strict_guard` 去掉手塞的假锚点（它现在会被判成"新的一场"，改为经真实发送产生状态再合并 v2——断言含义不变） |
| `docs/PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` | +210 / −7 | 追加本节；把 R3 误写入正文的追加脚本还原成真实 §十（内容一字未改，见 11.8） |
| `docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md` | +4 / −0 | §四 补一句"摘要自带场景身份，身份不符不进请求"；§五 生命周期表把"清空聊天记录"一行写清（锚点重绑，不是跳过压缩） |
| `docs/INDEX.md` | +1 / −1 | 同一条报告条目追加一句 R3-2 内容（仍是一条登记，不新增文档） |

**未改动（按硬约束）**：`pet/chat/widgets.py`、`pet/chat/legacy_widgets.py`、`pet/quick_chat.py`
（三个装配口**一行未改**——两条修复都落在它们共同经过的 seam 上，见 11.4）、
`pet/chat/session_store.py`、`pet/chat/models.py`、`pet/chat/agent_tools.py`、`pet/chat/providers.py`
（`AgentRuntime` 产品代码）、scheduler / overlay / settings / app services、构建脚本、
`CHAT_WIDGETS_PY_LINE_BUDGET`。

### 11.3 性能分析（本轮新增路径，实测）

**方法**：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/bench_rpstate_r4.py`
（每项 2000 次 × 3 轮取最好值）。环境：Windows 11 / CPython **3.13.7** / 本机桌面会话。

| 指标 | 实测 | 触发频率 |
|---|---:|---|
| `summary_for_scene`（同一场） | **42.1 µs** | 仅压缩时（后台线程） |
| `summary_for_scene`（上一场） | **39.7 µs** | 同上 |
| `summary_for_scene`（无场景身份） | **40.6 µs** | 同上 |
| `summary_for_scene`（非扮演，早返回） | **0.7 µs** | 同上 |
| `_stamp_scene_identity` | **39.9 µs** | 仅压缩时（每次压缩一次） |
| `_session_snapshot`（一次 `store.load`） | **521.6 µs** | 仅压缩时；**这就是原来那次 load**，本轮只多读一个已在内存里的 `session.summary` |
| `sync_session`（同卡，40 条历史） | **39.2 µs**（原路径≈37 µs） | 每条消息一次 |
| `sync_session`（同卡，400 条历史，锚点在尾部 = 最坏扫描） | **67.3 µs** | 同上（多 ≈27 µs，≈0.07 µs/条） |
| `sync_session`（清空后重绑，400 条） | **39.4 µs** | 一次（清空后的第一条消息） |
| `merge_with_disk`（同一场，既有） | **74.0 µs** | 每条消息一次（两条 `clean_state` 占绝大部分） |
| ├ 其中身份比较本身：新判据 / 旧 `.get` 判据 | **3.14 µs / 0.12 µs** | 同上（净增 ≈3 µs） |
| `merge_with_disk`（换了锚点 → 内存胜出） | **62.8 µs** | 仅清空/换卡那一次 |
| `merge_with_disk`（本窗无状态快照） | **37.0 µs** | 既有 |

**逐条回答**：

1. **稳态开销变化**：每条消息的发送路径新增 **≈0.03 ms**（`sync_session` 的锚点扫描，40 条历史
   时 ≈0；400 条历史最坏 ≈27 µs，加上 `merge_with_disk` 身份比较 +≈3 µs）。对照同一路径既有的
   `merge_with_disk` 74 µs 与整会话序列化 0.17 ms（40 条消息）、以秒计的模型请求，这档在噪声里
   但**不是零**，如实记在这里。扮演关着时是 0（不进任何新分支，`sync_session` 根本不被调用）。
2. **新增路径的绝对成本与触发频率**：压缩时多 `summary_for_scene` ≈40 µs + `_stamp_scene_identity`
   ≈40 µs（后台线程、一次压缩各一次；压缩本身是一次 HTTP 请求）；`_session_snapshot` **不新增
   I/O**（沿用原来那次 `load`）；重绑只在清空后的第一条消息上发生一次（39 µs）。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有**。摘要身份写在既有的那次 `save` 里
   （`summary` 里多两个短键，不多一次写盘），`_run` 的读取仍是既有的那一次 `load`，
   没有新增配置键、没有新增 LLM 调用、没有新增线程。
4. **内存与磁盘增长**：摘要块多 `scene_rev`（12 字符）+ `scene_anchor`（≤32 字符），
   约 60 字节/会话，**只落在扮演会话**，无进程级缓存。

### 11.4 行数预算

`pet/chat/widgets.py` **2768 → 2768**（一行未改），预算 `CHAT_WIDGETS_PY_LINE_BUDGET = 2771`
未动，余量仍是 3 行。两条修复都落在三个装配口共同经过的 seam 上（`compaction._run`、
`roleplay_state.sync_session`），所以"三个聊天面一致"是**结构保证**而不是三处重复接线。
`test_c_line_structural_line_budgets` 仍绿。

### 11.5 测试与消融（逐缺陷先红后绿）

| 阶段 | 命令 | 结果 |
|---|---|---|
| 基线（改动前） | `pytest tests/test_chat_roleplay_state.py -q` | **62 passed** |
| 红（新用例 + 旧实现，`git stash push -- pet/chat/compaction.py pet/chat/roleplay_state.py`） | 同上 | **7 failed / 64 passed**：A 4 条（真值表 ImportError + 跨场摘要仍在请求里 ×2 + 摘要没盖身份）、B 3 条（同卡不重绑、合并只比 `scene_rev`、清空后压缩排不上）；两条 pin（非扮演逐字节不变、无关会话不受影响）本来就绿 |
| 红（行为原文） | 同上 | `AssertionError: assert 'A场摘要：格雷在便利店擦杯子…' not in '【已有摘要】\nA场摘…'` / `assert '同卡但旧锚点已删，必须重绑到本场'` |
| 绿 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **99 passed**（62+9+28） |
| 绿（连跑） | 同上 ×3 | 71 passed / 4.67 s、5.78 s、4.68 s |

**逐缺陷消融**（`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/ablate_rpstate_r4.py`：
临时回退一条修复 → 跑它的用例 → 按字节恢复）：

| 消融 | 回退后 | 恢复后 |
|---|---|---|
| A：请求直接吃调用方传来的旧摘要（去掉数据隔离） | **2 failed / 1 passed** | 3 passed |
| A：摘要不盖场景身份 | **1 failed / 1 passed**（同场接续那条红） | 2 passed |
| B：`sync_session` 不检查锚点是否还在 | **2 failed**（单元 + 真窗口那条） | 2 passed |
| B：合并只比 `scene_rev` | **2 failed**（重绑被盘上旧锚点冲掉） | 2 passed |
| 全部恢复 | — | **71 passed** |

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests scripts` | All checks passed |
| 编译 | `python -m py_compile pet/chat/{compaction,roleplay_state}.py tests/test_chat_roleplay_state.py` | 通过 |
| 新用例 + 压缩 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **99 passed** |
| 扮演/提示词/记忆/播报 族 | `pytest tests/test_chat_roleplay.py tests/test_chat_time_awareness.py tests/test_chat_memory.py tests/test_chat_agent_progress.py -q` | **203 passed**（含上一条的压缩族） |
| 全部 chat 族 + 快捷 + 会话存储 | `pytest tests/test_chat_*.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_session_store_async.py -q` | **726 passed / 1 skipped**（82.34 s） |
| 架构红线 + 报告纪律 | `pytest tests/test_architecture.py tests/test_pr_report_discipline.py -q` | **306 passed** |
| 全量 | 未跑（按指令只跑聚焦族） | — |

**断言有效性**：消融表是答案——每条回退都只让**它自己的**用例变红，且红在断言原文上
（请求里出现上一场的摘要正文 / 锚点没重绑），恢复即绿。

### 11.6 实机运行记录（本轮）

**本机真实环境**（Windows 11 / CPython 3.13.7 / 真 Qt `QApplication`，offscreen），
命令：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/probe_rpstate_r4.py`
（真 `Config` → 真 `ChatWindow` → 真 `SessionStore` 落盘 → 真 `schedule_compaction` 后台线程；
`service.send` 与压缩 `_complete_json` 只拦在网络边界上）：

```text
== A. 换卡为 B 之后：上一场的摘要正文进不进 B 的抽取请求 ==
  压缩已安排: True / 请求条数: 1
  请求里出现 A 的摘要正文: False（要求 False）
  请求里出现【已有摘要】: False
  请求里出现 A 的正文/人物: False / False
  新摘要: {"text": "B家摘要正文", "covered": ["m23", "m24", "m25"], "scene_rev": "17f9ba613938", "scene_anchor": "m23"}
  盘上 summary keys: ['covered', 'scene_anchor', 'scene_rev', 'text', 'updated_at']
  盘上 roleplay: {"v": 2, "scene_rev": "17f9ba613938", "scene": "天台，风很大。", "anchor": "m23",
                  "source": "compact", "cast": [{"name": "天台上的阿岚", ...}], "threads": ["座钟停在三点十七分"]}
  第二轮压缩已安排: True / 带上 B 自己的摘要: True
  第二轮请求里出现 A 的正文: False
  老摘要（无场景身份）进请求: False（要求 False）
  非扮演：system 等于 SUMMARY_PROMPT: True / 旧摘要仍进请求: True
  非扮演：summary keys（不许新增）: ['covered', 'text', 'updated_at']
== B. 清空聊天记录之后：锚点重绑与压缩恢复 ==
  清空前锚点: e62289285e66… / cast: [{'name': '格雷', 'note': '总在擦杯子'}]
  清空后 messages 条数: 0 / 内存 roleplay 还在: True
  重绑后锚点: c566835d0bff…（换了: True）
  锚点是当前会话里的消息: True
  内存 roleplay keys: ['anchor', 'scene', 'scene_rev', 'source', 'started_at', 'v']
  盘上 roleplay: {"v": 1, "scene_rev": "5bbf306dfdec", "anchor": "c566835d0bff…", "source": "scene_switch"}
  旧人物/线索复活: False
  装配口传给压缩的 scene_anchor 是新锚点: True
  清空之后还能再压缩: True / covered 条数: 17
  请求里是本场消息: True / 旧锚点消息还在请求里: False
```

这一段同时证明了本轮的六件事：① 换卡为 B 之后，B 的抽取请求里 A 的摘要正文、A 的正文与人物
**0 处**，且没有「已有摘要」段；② 新摘要带着 B 的场景身份落盘（`scene_rev` + `scene_anchor`），
B 自己的第二次压缩**正常接续**；③ 没有场景身份的老摘要在扮演会话里安全降级（不进请求、摘要
重启），非扮演会话则**逐字节**保持旧行为（`SUMMARY_PROMPT` + 旧摘要照进、摘要块不长新键）；
④ 清空聊天记录后第一条消息就把锚点重绑到本场消息上，旧 `cast`/`threads` 不复活、盘上同步为
`v1`（无人物/线索）；⑤ 装配口交给压缩的 `scene_anchor` 就是重绑后的新锚点；⑥ 清空之后
**压缩能真的再发一次请求**，`covered` 17 条全是本场消息，旧锚点那条消息不在请求里。

**用户可见行为**：窗口没有真的弹到桌面上（offscreen），所以"清空后列表/气泡外观"这类要人眼
看的部分本轮**没有人眼验收记录**；能自动断言的部分（请求内容、盘上内容、锚点、`covered`）
全部由用例与上面这段探针覆盖。

**无法自动验证的能力（如实登记）**：真实模型在"没有上一场摘要"的请求里是否给出更干净的
`cast`/`threads`——本机**没有发过真实压缩请求**（探针与用例的 provider 都是替身，只回放
固定字符串）。缺陷 A 修的是"不该把上一场的正文给它"，不是"它抽取的质量"。

### 11.7 本轮确认的已知边界

1. **老摘要（没有场景身份）在扮演会话里会被丢一次**：升级前的角色扮演会话，第一次压缩
   会从本场重新开始，而 `covered` 仍然保留那些旧消息 id（它们不会被重新摘要）——那段剧情的
   摘要信息因此丢失。这是"数据隔离 > 连续性"的方向性取舍（非扮演会话完全不受影响）。
   要同时满足两端，得把"上一场摘要"作为**不可用于抽取**的独立输入，也就是第二次请求，
   **不在本轮范围**。
2. **发送侧的 `【前情提要】` 仍按会话级摘要注入**：换卡后 B 的 system 里仍可能看到 A 的摘要
   正文。缺陷 A 修的是"抽取输入"（会写回状态的那一端），不是"注入"。改发送侧要动
   `build_messages` 的摘要注入口径，与 `clear_session` 不清 `summary` 的既有 quirk 同族，
   属设计变更，本轮**未改**（`test_a_non_roleplay_session_keeps_the_old_request_and_summary_shape`
   只钉住非扮演一侧）。
3. **锚点消失即重建**：手删会话 JSON 里的某条消息也会触发重建（起点重置、丢弃
   `cast`/`threads`）。方法与换卡同一条自愈路径，方向是"宁可重来一场，也不拿旧人物/旧线索
   继续演"；`SessionStore.clear` 是唯一会批量删消息的产品代码路径（已 grep 确认）。
4. **没有锚点的状态不会被补绑**：清空聊天记录后若在"会话里一条消息都没有"时换卡，
   `next_state` 建出的状态没有 `anchor`（装配口此时只能传空串）；这种状态不显示轮数、
   压缩也不绑边界，直到下一次换卡。本轮只修"锚点**失效**"，没新增"从没有锚点 → 补绑"
   的路径（那需要区分"从未有过锚点"与"锚点失效"，是另一条判据）。
5. **两个窗口各持快照时会以内存为准来回一次**：`merge_with_disk` 现在把"同卡换锚点"判成
   换了场，因此两个窗口的锚点不一致时各自以内存为准（与 R3 已接受的"换卡时内存胜出"同方向）；
   两侧都会在下一次发送时按自己的消息表重绑，最终一致。
6. **提交判据仍是 `(scene_rev, anchor)`**（R3 的 `_scene_still_matches`），本轮未改；
   摘要身份用的是**同一把钥匙**，没有第二套真相。

### 11.8 顺手修掉的文档缺陷（R3 的 §十 从来没生效过）

`docs/PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` 在 R3 那一轮是被一个"追加脚本"写入的：
脚本源码（`BLOCK = r'''` 起、连收尾的 `'''` 都没写）整段落在正文末尾，正文的 §十 只是脚本里的
一个字符串字面量——**Markdown 里根本没有这一节**（`grep '^## ' ` 只到 §九）。本轮把它还原成
真实章节（内容一字未改，含 10.1–10.7），再追加本节 §十一。

为什么没被机器拦住：`tests/test_pr_report_discipline.py` 只校验四个必备章节**标题**与
`docs/INDEX.md` 登记，不校验正文里混进了代码（它本来就是"规范还在不在"的检查）。
教训记在这里：往文档里追加长篇内容不要用"脚本自己改自己"的方式，写完必须 `grep` 目录标题确认。

## 十二、复核轮（2026-10-24 R4）：旧摘要退役了，它的 `covered` 没退役

> 第十一节（R3-2）保持原样。本节追加**第四轮**审查（astra 确认）的 P2 与修复证据。
> 同一分支的第四段：`fix/45-roleplay-state-consistency-3`，基于 `main` @ `93459ced`。

### 12.1 缺陷、修法与回归

| 项 | 缺陷（复现链） | 修法 | 回归用例 |
|---|---|---|---|
| A | **摘要退役了，`covered` 没退役**：`previous_summary` 判出"旧摘要属于别的场/没有身份"时正文不再进请求，可 `covered` 还是旧的 → 那批消息既不在摘要里（正文被丢）、也不会被重摘（`plan_compaction` 按 `covered` 跳过）、还不会发送（`uncovered_messages` 按 `covered` 过滤）⇒ **永久退出上下文**。两条真实路径：① 升级后同一场戏的第一次压缩（旧摘要没身份，却覆盖了本场一大段，计划甚至直接为空 → 这一轮连压缩都排不上）；② 换场之后本场已经积累的剧情（旧 `covered` 跨过了新锚点） | 按"**锚点就是场景边界**"把两者绑在一起：新增 `compaction.covered_for_scene(messages, covered_ids, *, scene_anchor, summary_dropped)` —— 旧摘要**退役**且有锚点时，`covered` 只保留 **anchor 之前**的消息 id（属于旧场，保持不可见：不进本场请求、也不进发送侧历史），anchor 之后的本场消息**重新进入待摘要范围**；旧摘要保留 / 没有锚点（非扮演）/ 锚点不在这批消息里 → **原样返回**（逐字节旧行为）。`previous_summary` 改成返回 `(正文, 是否退役)`，**两个值必须出自同一次会话快照**：正文与它的 `covered` 一起退役，谁也不许单独留下。`schedule_compaction(..., prev_summary_dropped=)` 用这个声明算 `covered`（`should_compact` 与 `plan_compaction` 用同一份），`dropped=True` 时正文一律清空；提交的 `covered` = 「anchor 前旧消息 + 本次本场摘要覆盖的消息」 | `test_covered_for_scene_keeps_only_the_finished_scenes_ids`（真值表）、`test_upgrading_a_scene_resummarizes_what_the_stale_covered_hid`（同场升级首压）、`test_a_card_switch_keeps_the_old_scene_invisible_and_the_new_one_summarizable`（A→B + 发送侧）、`test_a_b_a_does_not_reuse_the_first_scenes_summary_or_its_covered`（A→B→A）、`test_an_old_summary_covering_past_the_anchor_is_summarized_again`（旧覆盖跨 anchor）、`test_a_plain_session_keeps_its_covered_chain_verbatim`（非扮演 covered 链逐字不变，pin）、`test_the_window_hands_the_compaction_the_filtered_summary_and_its_verdict`（真装配的三个分支） |

**契约（写进 docstring，契约就是判据）**：

| 情形 | `previous_summary` | `covered` | 谁负责 |
|---|---|---|---|
| 摘要属于本场（身份完全一致） | `(正文, False)` | 原样 | `schedule_compaction` 不看退役分支 |
| 摘要属于上一场 / A→B→A 的第二场 / 没有身份 | `("", True)` | 只留 anchor 之前的 id | `covered_for_scene` |
| 还没有摘要正文 / 摘要没有 `text` | `("", False)` | 原样（没有东西可退役） | `previous_summary` 早返回 |
| 非扮演会话（没有 `scene_rev`） | `(正文, False)` | 原样 | 同上 |
| 扮演会话但锚点不在这批消息里 | 按身份判 | 原样（`plan_compaction` 本来就给空计划，这一轮不压也不写盘） | `covered_for_scene` + `_scene_boundary` |

**为什么判据要挪到装配口那一份快照上**（R3-2 曾把摘要正文的判定放在后台线程、读盘上的摘要）：`covered` 是**计划**的输入，计划在 `schedule_compaction` 里同步算；而调度口只有 `covered_ids`（装配口的内存快照）与锚点。把正文判定留在后台线程，就会出现"计划按 A 的 covered 挑消息、正文却按盘上 B 的身份判退役"两台账。现在正文、身份、`covered` 全部来自**同一次会话读**（装配口的 `self.session.summary` + `roleplay_state`），一个决定两处用；后台线程仍然读盘上状态做 `(scene_rev, anchor)` 边界闸与提交闸，那两道闸一秒没松。

**不新增**：LLM 调用、配置键、写盘通道、线程；`covered` 的写入口仍是那一次 `save`。

### 12.2 修改文件说明（本轮）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/compaction.py` | +82 / −33 | 缺陷 A：`summary_for_scene` → `previous_summary(summary, state) -> (正文, 是否退役)`（补"没有正文 → 不退役"）；新增 `covered_for_scene(...)`（退役时把 `covered` 收到 anchor 之前，其余情形原样返回）；`schedule_compaction(..., prev_summary_dropped=False)` 用它算 `covered` 并让 `should_compact`/`plan_compaction` 共用，`dropped` 时清空正文；`_run` 不再读盘上摘要（判定与计划同源），`_session_snapshot` 回退为 `_session_roleplay` |
| `pet/chat/widgets.py` | +5 / −2 | 装配口：`prev_summary, prev_dropped = previous_summary(summary_data, roleplay_state)`，两个值一起交给调度口（**2768 → 2771 行 = 预算上限**，见 12.4） |
| `tests/test_chat_roleplay_state.py` | +285 / −13 | 7 条新用例（covered 链真值表 + 同场升级 + A→B + A→B→A + 跨 anchor + 非扮演 pin + 真装配三分支）；`_run_compaction` 替身支持 `covered_ids` / `prev_summary_dropped`；上一轮的两条摘要身份用例改用真实生产者 `previous_summary`（不再手拼字符串） |
| `docs/PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` | +170 / −0 | 追加本节（缺陷、契约、实测、消融、实机记录、已知边界） |
| `docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md` | +4 / −1 | §四 补一句"旧摘要退役时 covered 一起退役，锚点就是边界"；§五 生命周期表把压缩一行写全 |
| `docs/INDEX.md` | +1 / −1 | 同一条报告条目追加一句 R4 内容（仍是一条登记，不新增文档） |

**未改动（按硬约束）**：`pet/chat/roleplay_state.py`、`pet/chat/session_store.py`、`pet/chat/models.py`、`pet/chat/legacy_widgets.py`、`pet/quick_chat.py`（经典窗与快捷气泡不排压缩，本轮无需改动）、`pet/chat/agent_tools.py`、`pet/chat/providers.py`（`AgentRuntime`）、scheduler / overlay / settings / app services、构建脚本。

### 12.3 性能分析（本轮新增路径，实测）

**方法**：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/bench_rpstate_r5.py`
（每项 2000 次 × 3 轮取最好值）。环境：Windows 11 / CPython **3.13.7** / 本机桌面会话。

| 指标 | 实测 | 触发频率 |
|---|---:|---|
| `previous_summary`（本场摘要，v2 状态） | **37.0 µs** | 每条消息一次（**扮演会话且有摘要**时） |
| `previous_summary`（上一场摘要） | **37.1 µs** | 同上 |
| `previous_summary`（还没有摘要） | **0.2 µs** | 同上（常见路径，早返回，不跑 `clean_state`） |
| `previous_summary`（非扮演会话） | **0.6 µs** | 同上 |
| `covered_for_scene`（原样，20 条） | **0.2 µs** | 每条消息一次（压缩护栏内） |
| `covered_for_scene`（原样，400 条） | **0.9 µs** | 同上（只 copy 一份 id 序列，不扫描） |
| `covered_for_scene`（退役，20 条，**锚点靠尾** = 最坏路径） | **5.8 µs**（R5 补测） | 仅旧摘要退役 + 换场后的首次压缩 |
| `covered_for_scene`（退役，400 条，**锚点靠尾** = 最坏路径） | **114 µs**（R5 补测；同一形状上一版 list 实现 = **1018 µs**） | 同上 |
| `covered_for_scene`（退役，20 / 400 条，**锚点在首部**） | 0.8 / 1.5 µs | 同上，但**扫描长度为零**，不能当最坏路径 |

> **口径修正（2026-10-24 R5）**：本节最早那一组 `covered_for_scene` 样本用的是"锚点在 m1"
> 的会话——退役分支的循环长度 = anchor 之前的消息数 = **0**，测出来的 0.7/1.4 µs 只说明
> "早返回/空扫描很便宜"，**不能**当作最坏路径。R5 补测了锚点靠尾的两组（见上表），
> O(n) 扫描在 400 条历史、锚点在第 390 条时是 **114 µs**，并且同时把实现里的
> `token not in list`（O(k²)）换成了 `set`（同一形状从 1018 µs → 114 µs，≈9×）。


**逐条回答**：

1. **稳态开销变化**：每条消息的发送路径 **+37 µs**（扮演且已有摘要时）或 **+0.2 µs**（还没有摘要 / 非扮演）——
   这就是 R3-2 那一次 `summary_for_scene`（38 µs）从**后台压缩线程**挪到了**发送路径**：
   计划与正文判定必须同源，代价如实记在上面。对照同一路径既有的 `sync_session` 39 µs、
   `render_state` 86 µs、`merge_with_disk` 74 µs，这是既有扮演开销（≈0.3 ms）里的又一份，
   仍然远小于以秒计的模型请求。`covered_for_scene` 的原样返回分支在护栏内是 **0.2–0.9 µs**
   （只 copy 一份 id 序列，不做去重/清洗——`uncovered_messages` / `plan_compaction` 本来就会
   去重）；退役分支是 5.8–114 µs，但只在换场/升级那一刻跑一次（R5 口径修正）。
2. **新增路径的绝对成本与触发频率**：退役分支（唯一的 O(n) 扫描）只在"旧摘要被判成别的场
   且有锚点"时跑，成本 = **anchor 之前的消息数**（换场/升级那一刻一次）：20 条历史 5.8 µs、
   400 条历史 114 µs（R5 口径修正：原表用的是锚点在首部的样本，等于没测扫描）；`should_compact`
   与 `plan_compaction` 共用同一份 `covered`，没有多算一遍计划。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有**。反而少了一次读：`_run` 不再
   `store.load` 取摘要（只留既有的那一次读状态），`covered` 仍写在既有的那次 `save` 里。
4. **内存**：无新缓存；`covered` 在退役时从"旧摘要那一批"缩到"旧场 id"（更短）。

### 12.4 行数预算

`pet/chat/widgets.py` **2768 → 2771**（= `CHAT_WIDGETS_PY_LINE_BUDGET` 上限，**余量 0**）。
本轮只加了三行：两值解包 + 一个 `prev_summary_dropped=` 关键字 + 一行注释。按预算表的口径，
**下一次再改这个装配口必须先按既定方向把「扮演/压缩装配」抽成 `pet/chat/` 下的责任模块**，
而不是继续在这个文件里加行。`test_c_line_structural_line_budgets` 仍绿（等于上限，不超）。

### 12.5 测试与消融（先红后绿，真实 covered 链）

| 阶段 | 命令 | 结果 |
|---|---|---|
| 基线（改动前，R3-2 提交） | `pytest tests/test_chat_roleplay_state.py -q` | 71 passed |
| 红（新用例 + 上一轮实现） | 同上 | **22 failed / 56 passed**：9 条既有用例红在新契约参数上（`prev_summary_dropped` 还不存在，`TypeError`），13 条是行为红 —— 本轮 7 条 + 上一轮摘要身份用例（改成真实生产者后需要新 API） |
| 绿 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **106 passed**（78 + 28） |
| 绿（连跑） | `pytest tests/test_chat_roleplay_state.py -q` ×3 | 78 passed / 4.94 s、5.04 s、4.89 s |

**逐条消融**（`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/ablate_rpstate_r5.py`：
临时回退一条修复 → 跑它的用例 → 按字节恢复）：

| 消融 | 回退后 | 恢复后 |
|---|---|---|
| A：`covered` 不随旧摘要退役（恒返回原 `covered`） | **5 failed**（真值表 + 同场升级 + A→B + A→B→A + 跨 anchor） | 5 passed |
| A：调度口绕开 `covered_for_scene`（计划仍用旧 `covered`） | **4 failed / 1 passed**（纯函数自己仍对，故真值表那条绿） | 5 passed |
| A：`previous_summary` 不判场景身份（正文永远复用） | **4 failed**（隔离面：真值表 / 跨场请求 / 无身份旧摘要 / 真装配） | 4 passed |
| A：装配口不传退役声明（`prev_summary_dropped=False`） | **1 failed**（真装配三分支） | 1 passed |
| 全部恢复 | — | **78 passed** |

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests scripts` | All checks passed |
| 编译 | `python -m py_compile pet/chat/{compaction,roleplay_state,widgets}.py tests/test_chat_roleplay_state.py` | 通过 |
| 新用例 + 压缩族 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **106 passed** |
| 全部 chat 族 + 快捷 + 会话存储 | `pytest tests/test_chat_*.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_session_store_async.py -q` | **732 passed / 1 skipped**（78.51 s） |
| 架构红线 + 报告纪律 | `pytest tests/test_architecture.py tests/test_pr_report_discipline.py -q` | **306 passed** |
| 全量 | 未跑（按指令只跑聚焦族） | — |

### 12.6 实机运行记录（本轮）

**本机真实环境**（Windows 11 / CPython 3.13.7 / 真 Qt `QApplication`，offscreen），
命令：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/probe_rpstate_r5.py`
（真 `Config` → 真 `ChatWindow` → 真 `SessionStore` 落盘 → 真 `schedule_compaction` 后台线程；
`service.send` 与压缩 `_complete_json` 只拦在网络边界上）。探针每一段都跑**两遍**：
先按现在的实现，再把 `covered_for_scene` 换回"原样返回"的旧行为，直接对比修复前后。

```text
== A-1. 同场景升级后首次压缩（旧摘要无身份、covered 覆盖本场前 18 条）==
  [reset 开（现在的实现）] 旧摘要退役: True / 压缩已安排: True
      请求里出现 本场第1条（被旧 covered 藏掉的 18 条之一）: True
      新摘要 covered 条数: 18 / 其中本场消息: 18
      这 18 条现在在摘要正文里有没有人描述: 有（正文由这 18 条复写）
      盘上 summary: {"text": "重写摘要", "covered": ["m1", …]}
  [reset 关（修前）] 旧摘要退役: True / 压缩已安排: False
      请求里出现 本场第1条: False
      新摘要 covered 条数: 0
      这 18 条现在在摘要正文里有没有人描述: 没有（永久退出上下文）
      盘上 summary: {"text": "升级前的旧摘要", "covered": ["m1", …]}
== A-2. A→B（旧摘要带 A 的身份、covered 覆盖 A 的一部分）==
  [reset 开（现在的实现）] 旧摘要退役: True / 压缩已安排: True / 请求里出现 A 的正文: False
      covered 条数: 41 / A 的消息(≤m22)被 covered: 22
      发送侧还会发出 A 的消息: []
      盘上 roleplay cast/threads: None / None
  [reset 关（修前）] … covered 条数: 37 / A 的消息被 covered: 18
      发送侧还会发出 A 的消息: ['m19', 'm20', 'm21', 'm22']
== A-3. 真窗口：装配口交给压缩的（正文，退役声明）==
  第一次（还没有摘要）: prev_summary='' / dropped=False
  第二次（上一场的摘要）: prev_summary='' / dropped=True
  第三次（本场摘要）    : prev_summary='本场摘要' / dropped=False
```

这一段同时证明了本轮的六件事：① 修前那条路径里压缩**根本没排上**（`scheduled=False`），
那 18 条消息既没有摘要也没有请求，永久退出上下文；修后 `scheduled=True`，请求里就是那 18 条，
`covered` 的 18 条**全部被这次的摘要正文描述**（`covered` 与摘要语义一致）。② A→B 时
修前发送侧还会把 A 的 m19–m22 当成本场历史发出去；修后 `covered=41`（m1–m22 旧场 + m23–m41
本次摘要），发送侧一条 A 的消息都不剩，`cast`/`threads` 也没有被旧场污染。
③ 真装配上，装配口交出的三元组与契约一致：没摘要 → `('', False)`；上一场的摘要 →
`('', True)`；本场摘要 → `('本场摘要', False)`。

**用户可见行为**：窗口没有真的弹到桌面上（offscreen），"升级后第一次压缩之后模型表现如何"
这类要人眼/真模型才能看的部分本轮**没有人眼验收记录**。

**无法自动验证的能力（如实登记）**：升级后第一次压缩时，真实模型面对"18 条原始对话、
没有旧摘要"能不能写出不比旧摘要差的剧情摘要——本机**没有发过真实压缩请求**（探针与用例的
provider 都是替身）。本轮修的是"这 18 条还在不在上下文里"，不是"重写的质量"。

### 12.7 本轮确认的已知边界

1. **升级后第一次压缩会重写一遍本场摘要**——但**只在锚点是本场第一条消息时**成立：那时
   "anchor 之前"是空的，旧摘要覆盖过的消息全部重新进请求（一次性的额外 token）。锚点在中间
   （换场、或清空后重绑）时**不是**这样：anchor 之前的消息一律进 `covered`（不可见），
   不会被重新摘要，见第 5 条。（R5 纠正：原文写成"那批消息重新进摘要请求"，过度概括了。）
2. **旧场消息从此不再发送**：退役之后旧场的 id 进了 `covered`，发送侧不再把它们当本场历史
   （这与 R3 的已登记边界 §10.7.1「上一场的未覆盖历史会一直留在会话里、仍进 history 窗口」
   **方向相反**，是本轮有意收紧：旧场内容留在会话 JSON 里，但不参与本场请求）。
3. **发送侧的 `【前情提要】` 仍按会话级摘要注入**（§11.7.2 未变）：换场后到第一次压缩之间，
   B 的 system 里仍可能看到 A 的摘要正文。现在压缩侧、`covered` 侧都已按场景隔离，**发送侧是
   剩下唯一还没接这条判据的地方**；要改它得同时把发送侧的 `covered` 也换成退役后的那一份，
   是独立一轮的改动。
4. **锚点不在这批消息里时不重置**（换卡第一轮，装配口传的历史切掉了待答消息）：这一轮本来
   就不压（`plan_compaction` 给空计划），`covered` 保持原样，下一轮锚点进历史后自然恢复。
5. **`covered` 的语义是"不可见"，不是"被摘要正文描述过"**（`chat/models.py` 与
   `chat/compaction.py` 的模块文档已写清）：退役时 **anchor 之前的全部旧场消息都会进
   `covered`——包括那些从未被任何摘要描述过的尾部消息**（A 场最后几条还在 `keep_recent`
   窗口里、没进过摘要的那种）。它们从此既不进本场请求、也不发送，也不会被重新摘要。
   这是**有意的取舍**：旧场内容留在会话 JSON 里（可回看），但不许参与本场上下文；
   代价是"上一场最后几句"在换场后退出模型视野——方向与 §10.7.1 相反，是本轮收紧的
   一部分。`covered` 因此会跟着历史长度增长（仍是一个字符串数组，400 条消息约 13 KB 级
   JSON 的一小部分）；要压它需要"旧场消息物理裁剪"这个独立设计，不在本轮。

## 十三、复核轮（2026-10-24 R5）：关掉扮演不等于没有状态

> 第十二节（R4）保持原样（除 12.3 / 12.7 两处口径按本轮 P3 修正，见 13.1）。
> 本节追加**第五轮**审查确认的 P2 与三个 P3。同一分支第五段，基于 `main` @ `93459ced`。

### 13.1 缺陷、修法与 P3

| 项 | 缺陷（复现链） | 修法 | 回归用例 |
|---|---|---|---|
| **P2** | **关掉扮演被当成"没有状态"**：A 场已有摘要 → 切到 B（B 状态已落盘）→ 用户**关闭扮演**继续聊到阈值。窗口按设计保留 `session.roleplay=B`，但传给压缩的是局部 `roleplay_state={}` 与 `scene_anchor=""`；`previous_summary(summary, {})` 因空状态返回 **A 的摘要正文**（身份无从判断），后台 `_run` 又按盘上 B 的状态照样追加 `STATE_PROMPT`，空 anchor 不触发边界闸 ⇒ A 的摘要被送进 B 的抽取、还被盖成 B 的身份。重新打开扮演时，A 的人物/线索已经挂在 B 上 | **把两件事拆开**：`roleplay_active`（**此刻**扮演开着吗 → 只决定要不要抽取/更新状态）与场景身份/边界（一律取**会话真实状态**）分开。① 装配口用 `self.session.roleplay`（关掉扮演也保留的那份）算 `previous_summary` 与 `scene_anchor`，另传 `roleplay_active=bool(roleplay_on)`；② `schedule_compaction(..., roleplay_active=True)` 把它传进后台，`_run` 里 `extract = bool(base_state) and bool(roleplay_active)` 只控制 `STATE_PROMPT`、`max_tokens` 与 `merge_extraction`；身份、边界闸、摘要盖章仍按盘上真实状态。**非扮演且无状态的会话**：`base_state` 为空、没有场景身份、`extract` False ⇒ 请求/摘要/`covered` 链逐字节等于旧行为 | `test_compaction_with_roleplay_off_isolates_the_scene_and_stops_extraction`（请求无 `STATE_PROMPT`、A 摘要 0 处、摘要盖 B 身份、状态不动）、`test_turning_roleplay_off_isolates_the_summary_and_keeps_the_state_untouched`（**真装配**：A 摘要 → 换 B → 关扮演 → 22 轮真实发送 → 真压缩 → 重新打开后 A 的姓名/线索 0 处）、`test_a_session_without_state_is_byte_identical_even_with_roleplay_off`（无状态 pin） |
| P3-1 | `covered_for_scene` 退役分支用 `token not in finished`（list 成员判断）—— O(k²)，且 R4 的性能样本用的是"锚点在 m1"（扫描长度 0），不能代表最坏路径 | 换成 `set` 去重（顺序不变）；补**锚点靠尾**的实测（见 13.3）；把报告 §12.3 的口径改准（原表那两行标注"扫描长度为零，不能当最坏路径"，另加两行最坏路径样本） | `test_covered_for_scene_scales_and_keeps_the_message_order`（400 条历史、锚点 m390，断言完整顺序 + 两个原样返回分支） |
| P3-2 | 模块文档/注释里的失效引用：`SUMMARY_SCENE_REV_KEY` 注释仍指向已改名的 `summary_for_scene`；`covered` 的字段语义只写了"供发送侧过滤"，没写"anchor 前的旧场 id 也会进 covered" | 注释改为 `previous_summary`；`compaction.py` 模块文档与 `models.ChatSession.summary` 的字段注释补一句"`covered` = 不可见，不是被摘要正文描述；anchor 前的旧场消息也会进 `covered`（含从未被摘要的尾部），这是有意取舍" | 文档/注释改动，由 `test_pr_report_discipline` 与既有用例守形状 |
| P3-3 | 报告 §12.7 的过度表述："那批消息重新进摘要请求"（只在锚点是本场第一条时成立） | 改写 §12.7.1（明确只在 anchor 在本场起点时成立）与 §12.7.5（anchor 之前的**全部**旧场消息进 `covered`、含从未被摘要的 tail；这是有意取舍，代价是"上一场最后几句"退出本场上下文） | 文档改动 |

**契约（写进 docstring，契约就是判据）**：

| 情形 | 场景身份/边界（取真实状态） | 抽取/更新状态 | 谁决定 |
|---|---|---|---|
| 扮演开着 + 有状态 | 按 `session.roleplay` / 盘上状态 | 允许（`STATE_PROMPT` + `merge_extraction`） | `roleplay_active=True` |
| 扮演**关着** + 有状态（关掉不清） | **同上**（不许当成没有状态） | **不抽取、不写状态** | `roleplay_active=False` |
| 非扮演会话（从来没有状态） | 空身份、空边界 | 不抽取 | 无状态 |
| 摘要身份不符 / 无身份 | `previous_summary` → `("", True)`，`covered` 收到 anchor 之前 | 与上表正交 | `previous_summary` + `covered_for_scene` |

**不新增**：LLM 调用、配置键、写盘通道、线程（`roleplay_active` 只是线程参数）。

### 13.2 修改文件说明（本轮）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/compaction.py` | +29 / −11 | P2：`schedule_compaction(..., roleplay_active=True)` 与 `_run`/`_run_safely` 的 `extract` 拆分（`STATE_PROMPT`/`max_tokens`/`merge_extraction` 只看它，身份与边界仍看盘上状态）；P3-1：`covered_for_scene` 用 `set` 去重；P3-2：模块文档与 `SUMMARY_SCENE_REV_KEY` 注释修正（`previous_summary`、`covered` 语义） |
| `pet/chat/widgets.py` | +5 / −5 | P2：`previous_summary(summary_data, self.session.roleplay)` 与 `scene_anchor=self.session.roleplay["anchor"]`（取会话真实状态，关掉扮演也在），新增 `roleplay_active=bool(roleplay_on)`；注释压成 3 行，**2771 → 2771 行（仍等于预算上限）** |
| `pet/chat/models.py` | +4 / −1 | P3-2：`ChatSession.summary` 字段注释写清 `scene_rev`/`scene_anchor` 与 `covered` 的真实语义（不可见 ≠ 被描述） |
| `tests/test_chat_roleplay_state.py` | +199 / −4 | 4 条新用例（P2 三条：压缩层 / 真装配 / 无状态 pin；P3-1 一条规模+顺序）；`_run_compaction` 替身支持 `roleplay_active`；`test_modern_window_binds_compaction_to_the_scene_anchor` 改写（它原来把"关掉扮演 = 没有边界"钉死了，那正是本轮缺陷的行为；现在钉"关掉也还有边界、只是不抽取 + 真没状态才是空边界"） |
| `docs/PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` | +192 / −13 | 追加本节；按 P3 把 §12.3 的性能口径与 §12.7 的过度表述改准 |
| `docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md` | +2 / −0 | §四 补一句"关掉扮演只关抽取，场景身份/边界照旧"；§五 生命周期表补"关闭扮演"一行 |
| `docs/INDEX.md` | +1 / −1 | 同一条报告条目追加一句 R5 内容（仍是一条登记，不新增文档） |

**未改动（按硬约束）**：`pet/chat/roleplay_state.py`、`pet/chat/session_store.py`、`pet/chat/legacy_widgets.py`、`pet/quick_chat.py`（经典窗与快捷气泡不排压缩，也不注入状态给压缩）、`pet/chat/agent_tools.py`、`pet/chat/providers.py`（`AgentRuntime` 一行未改）、scheduler / overlay / settings / app services、构建脚本、`CHAT_WIDGETS_PY_LINE_BUDGET`。

### 13.3 性能分析（本轮，实测）

**方法**：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/bench_rpstate_r6.py`
（每项 2000 次 × 3 轮取最好值）。环境：Windows 11 / CPython **3.13.7** / 本机桌面会话。

| 指标 | 实测 | 触发频率 |
|---|---:|---|
| `covered_for_scene`（原样返回，20 / 400 条） | **0.21 / 0.88 µs** | 每条消息一次（压缩护栏内） |
| `covered_for_scene`（退役，20 条，锚点在首部） | **0.77 µs** | **每轮一次**，直到新摘要落盘替换旧摘要为止 |
| `covered_for_scene`（退役，20 条，**锚点靠尾**） | **5.84 µs** | 同上（最坏路径 = 扫满整段历史） |
| `covered_for_scene`（退役，400 条，锚点在首部） | **1.48 µs** | 同上（扫描长度 0，不代表最坏） |
| `covered_for_scene`（退役，400 条，**锚点靠尾 m390**） | **114.1 µs** | 同上（最坏路径） |
| 同形状的上一版实现（`token not in list`） | **1017.8 µs** | 对照：本轮换 `set` 后 ≈**9×** |
| `previous_summary`（本场摘要 + v2 状态 / 还没有摘要 / 非扮演） | **38.0 / 0.22 / 0.56 µs** | 每条消息一次（本轮未改，口径同 §12.3） |

**逐条回答**：

1. **稳态开销变化**：**本轮零新增**。`previous_summary` / `scene_anchor` 只是换了取值来源
   （局部 `roleplay_state` → `self.session.roleplay`，同一次调用、同一个对象），
   `roleplay_active` 是一个布尔参数；`covered_for_scene` 的 `set` 只让退役分支更快。
   扮演关着时的那条路径原本也要跑这些判定，成本不变。
2. **新增路径的绝对成本与触发频率**：退役分支的 O(n) 扫描**不是一次性的**——只要
   `previous_summary` 还判"旧摘要属于别的场"（即新摘要还没落盘替换掉旧摘要），`schedule_compaction`
   **每一轮都会重跑**这次扫描（`should_compact` 未达阈值时也一样，因为 `covered` 要在护栏之前算）。
   20 条历史 5.8 µs、400 条历史 **114 µs**（上一版 1018 µs）；扫到新摘要写成为止，通常 1–2 轮
   （达到阈值的那一轮就压），但**低活跃会话可能持续多轮**，所以这一档要按"每轮"记账。
   **本节同时修正了 §12.3 的口径**：那里原来用的是"锚点在 m1"的样本（扫描长度 0），
   不能当作最坏路径；§14.3 也据此补了"重复扫描"的口径。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有**。`roleplay_active` 只是线程参数；
   关掉扮演时**反而少**一次 `STATE_PROMPT`（~150 字的提示）与一次 `merge_extraction`，
   请求 `max_tokens` 也用回 600。
4. **内存**：无新缓存；`covered` 结构未变。

### 13.4 行数预算

`pet/chat/widgets.py` **2771 → 2771**（仍等于 `CHAT_WIDGETS_PY_LINE_BUDGET` 上限，**余量 0**）。
本轮在装配口同时改了取值来源、加了一个参数，靠把 `if auto_compact:` 的注释压成 3 行抵掉。
按预算表口径，**下一次再改这个装配口必须先抽「扮演/压缩装配」责任模块**。

### 13.5 测试与消融（先红后绿，真装配优先）

| 阶段 | 命令 | 结果 |
|---|---|---|
| 基线（改动前，R4 提交） | `pytest tests/test_chat_roleplay_state.py -q` | 78 passed |
| 红（新用例 + 上一轮实现） | 同上 | **3 failed**：两条红在新契约参数上（`roleplay_active` 还不存在），一条红在行为上（真装配：`scene_anchor` 是空串、`prev_summary` 还是 A 的正文）；另有 1 条既有用例（`test_modern_window_binds_compaction_to_the_scene_anchor`）在新的契约下必须改写——它原来钉的正是本轮缺陷的行为（"关掉扮演 = 没有边界"） |
| 绿 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **110 passed**（82 + 28） |
| 绿（连跑） | `pytest tests/test_chat_roleplay_state.py -q` ×4 | 82 passed / 5.28 s、5.30 s、5.46 s、5.51 s |

**逐条消融**（`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/ablate_rpstate_r6.py`：
临时回退一条修复 → 跑它的用例 → 按字节恢复）：

| 消融 | 回退后 | 恢复后 |
|---|---|---|
| P2：后台忽略 `roleplay_active`（有状态就抽取） | **2 failed / 1 passed**（压缩层 + 真装配；无状态那条本来就对） | 3 passed |
| P2：装配口把 `roleplay_active` 硬编码成 True | **1 failed / 2 passed**（真装配） | 3 passed |
| P2：装配口用局部 `roleplay_state` 判旧摘要（关掉时为空） | **1 failed / 2 passed**（真装配） | 3 passed |
| P2：装配口用局部 `roleplay_state` 取场景边界（关掉时为空串） | **1 failed / 2 passed**（真装配） | 3 passed |
| 全部恢复 | — | **82 passed** |

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests scripts` | All checks passed |
| 编译 | `python -m py_compile pet/chat/{compaction,widgets,models}.py tests/test_chat_roleplay_state.py` | 通过 |
| 新用例 + 压缩族 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **110 passed** |
| 全部 chat 族 + 快捷 + 会话存储 | `pytest tests/test_chat_*.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_session_store_async.py -q` | **737 passed / 1 skipped**（79.79 s） |
| 架构红线 + 报告纪律 | `pytest tests/test_architecture.py tests/test_pr_report_discipline.py -q` | **306 passed** |
| 全量 | 未跑（按指令只跑聚焦族） | — |

### 13.6 实机运行记录（本轮）

**本机真实环境**（Windows 11 / CPython 3.13.7 / 真 Qt `QApplication`，offscreen），
命令：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/probe_rpstate_r6.py`
（真 `Config` → 真 `ChatWindow` → 真 `SessionStore` → 真 `schedule_compaction` 后台线程；
`service.send` 与压缩 `_complete_json` 只拦在网络边界上）。第 2 段把**修前装配口会传的那组值**
原样喂给同一个真调度口，用作对照。

```text
== 1. 现在的装配口（关掉扮演）==
  压缩已安排: True
      边界是 B 的锚点: True
      旧摘要退役（不再是 A 的正文）: True
      不抽取状态: roleplay_active=False
      请求 system 就是旧摘要指令（无 STATE_PROMPT）: True
      请求里出现 A 的摘要正文: False
      summary 身份: scene_rev=17f9ba613938 scene_anchor=1f326c0f…（B 的同一个身份）
      状态没被动过: True
      重新打开后注入状态: True / 含 A 的人物: False / 含 A 的线索: False
== 2. 修前装配口会传的那组值（等价复现）==
  压缩已安排: True
      请求里追加了 STATE_PROMPT: True
      请求里出现 A 的摘要正文: True
      摘要被盖上 B 的身份: scene_rev=17f9ba613938 scene_anchor=5fdbedc7…
      B 的状态被塞进 A 的人物/线索: cast=[{'name': '格雷', 'note': '总在擦杯子'}]
                                  threads=['座钟停在三点十七分']
```

这一段证明了本轮的六件事：① 关掉扮演时装配口交出的边界是 **B 的锚点**（不是空串）；
② 旧摘要被判成别的场（正文为空 + 退役声明），A 的正文 **0 处**进请求；
③ `roleplay_active=False`，请求 system **就是** `SUMMARY_PROMPT`（没有 `STATE_PROMPT`）；
④ 新摘要仍然盖 **B 的身份**（摘要与场景绑定，与"抽不抽取"无关）；⑤ 压缩**一个字节都没动**
状态（`fresh.roleplay == state_b`）；⑥ 重新打开扮演后注入的状态里没有 A 的姓名/线索。
对照段（修前的入参）在同一台机器、同一条真链上复现了原缺陷：`STATE_PROMPT` 被追加、
A 的摘要正文进了请求、B 的状态被塞进 A 的人物与线索。

**用户可见行为**：窗口没有真的弹到桌面上（offscreen）；"关掉扮演再打开时模型表现如何"这类
要人眼/真模型才能看的部分本轮**没有人眼验收记录**。

**无法自动验证的能力（如实登记）**：真实模型在"关掉扮演期间的摘要"上会不会给出比带状态段
更差的摘要——本机**没有发过真实压缩请求**（探针与用例的 provider 都是替身）。

### 13.7 本轮确认的已知边界

1. **关掉扮演期间的摘要可能"信息更少"**：不抽取状态意味着这一轮压缩不会更新 `cast`/`threads`
   （它们保持关掉之前的样子）。这是有意取舍：关掉扮演是用户的明确意图，压缩不该偷偷改状态。
2. **只有现代窗排压缩**：经典窗与快捷气泡不调用 `schedule_compaction`（既有事实），所以本轮
   的 P2 只可能出现在现代窗；三面一致的是"状态注入与落盘"那条 seam（R2 起就是同一个
   `sync_session`）。快捷气泡的 `save_roleplay` 与关闭扮演无关（它不排压缩）。
3. **`roleplay_active` 默认 True**：这是为兼容"未声明"的调用方（旧测试/旧路径）而保留的默认值；
   唯一的装配口总是显式传值。若将来有第二个调用方，**必须**自己传这个开关，否则关掉扮演时
   仍会抽取。
4. **发送侧 `【前情提要】` 仍未按场景过滤**（§11.7.2 / §12.7.3 未变）：关掉扮演期间，B 的
   system 里仍可能看到 A 的摘要正文。压缩侧与 `covered` 侧都已隔离，发送侧是剩下唯一的地方。
5. **关掉扮演期间的 `covered` 链仍会推进**（退役 + 本场覆盖）：重新打开扮演后，旧的 A 摘要
   不会回来——这是对的（摘要已经重写成 B 场的），但意味着"关掉扮演期间聊的内容"一旦被摘要，
   就只在摘要正文里，原文仍在会话 JSON（可回看，不再发送）。

## 十四、复核轮（2026-10-24 R6）：关闭扮演态清空聊天记录后，压缩永久停摆

> 第十三节（R5）保持原样（除 13.3 的触发频率口径按本轮要求改准，见 14.1 的 P3 项）。
> 本节追加**第六轮**审查确认的 P2。同一分支第六段，基于 `main` @ `93459ced`。

### 14.1 缺陷、修法

| 项 | 缺陷（复现链） | 修法 | 回归用例 |
|---|---|---|---|
| **P2** | **关闭态的清空让边界永久失效**：会话曾开扮演并保存了非空 `anchor` → 关掉扮演 → 清空聊天记录（`SessionStore.clear` 只清 `messages`、保留 `roleplay`）→ 关闭态按设计不调 `sync_session`，失效锚点**没人重绑** → 压缩仍按 `session.roleplay` 传那个旧锚点（R5 刚改成取真实状态）→ `compaction._scene_boundary` 永远找不到那条消息 → `plan_compaction` 计划恒空 → **从此不再压缩**。（R5 之前的基线在关闭态传空锚点，所以没这个问题。） | **边界不可知降级成"无边界"，而不是"这一轮不压"**：新增 `roleplay_state.live_anchor(session)` —— 锚点**还在会话消息里**才返回它，否则返回空串。装配口把 `scene_anchor=live_anchor(self.session)` 交给压缩：空串 = 没有边界，`plan_compaction` 走"从窗口开头挑未覆盖消息"的老路（与非扮演会话同一条路径），`covered_for_scene` 也不会误退役/误保留。**扮演开启时**仍走 `sync_session` 的重绑老路（一行未改）：重绑后锚点一定在消息里，`live_anchor` 只是确认。摘要身份判定仍用真实状态（`previous_summary(summary, self.session.roleplay)`），旧摘要若身份不符照旧退役。 | `test_live_anchor_degrades_when_the_anchor_message_is_gone`（真值表：还在 / 清空 / 手删 / 状态无锚点 / 非扮演）、`test_clearing_the_chat_record_with_roleplay_off_still_compacts`（**真装配**：扮演关 → 清聊天 → 22 轮真实发送 → 压缩排上并写摘要、请求里只有新消息、死锚点不进 `covered`、状态不被改动）、`test_clearing_the_chat_record_with_roleplay_on_still_rebinds_the_anchor`（对照：扮演开着仍走重绑，pin） |
| P3 | §13.3 把退役扫描写成"只在换场/升级那一刻跑一次"——**不准确**：只要旧摘要还没被新摘要替换，`schedule_compaction` 每一轮都会重算 `covered`（`should_compact` 未达阈值时也一样，因为 `covered` 要在护栏之前算） | 改正 §13.3 的表格触发频率与"逐条回答 2"：按**每轮**记账，通常 1–2 轮（到阈值那轮就压），低活跃会话可能持续多轮；本节 14.3 同样按"每轮"写 | 文档改动 |

**为什么降级在装配口、而不是把 `_scene_boundary` 的 `None` 直接改成 `0`**（本次消融的第 3 条就是这种错误修法）：

- `plan_compaction` 收到的 `messages` 是 `session.messages[:-1]`（不含待答消息），所以**换卡第一轮**的锚点必然"找不到"——那是 R3 刻意用 `None` 保护的场景：这一轮不压，下一轮锚点进历史后自然恢复。把 `None` 一律当 `0`，换卡首轮就会把上一场的历史摘进本场摘要（R3/R4 的跨场缺陷复活，消融里 `test_a_card_switch_stops_the_old_scene_from_being_summarized` 会红）。
- 二者能不能区分，取决于"锚点是否还在**会话**里"（含待答那条），这只有装配口/unload 全量消息的一侧知道。所以判据放在装配口：**会话里没有这条消息** = 边界真的失效 → 空串（无边界）；**会话里有、只是不在这一批** = 这一轮不压（R3 行为不变）。

**契约（写进 docstring）**：

| 情形 | `live_anchor` | 压缩行为 |
|---|---|---|
| 锚点还在会话消息里（含只是不在 `messages[:-1]` 的待答消息） | 返回锚点 | 与 R3 相同（边界正常；待答那条排除在外时这一轮不压） |
| 锚点已不在会话里（清空聊天记录 / 手删那条消息） | `""` | **无边界**：从窗口开头挑未覆盖消息，摘要照写，身份仍按真实状态盖 |
| 状态没有锚点 / 没有状态 / 会话一条消息都没有 | `""` | 非扮演会话的旧行为，逐字节不变 |
| 扮演开着（`sync_session` 已经重绑） | 新锚点 | 与 R3 完全相同，重绑路径一行未改 |

**不新增**：LLM 调用、配置键、写盘通道、线程。

### 14.2 修改文件说明（本轮）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/roleplay_state.py` | +39 / −1 | 新增公开 `live_anchor(session)`（锚点还在会话里才算边界，否则空串）；`_anchor_still_there` 与它共用新的 `_anchor_present`（同一份口径，`sync_session` 的重绑判据行为不变） |
| `pet/chat/widgets.py` | +2 / −2 | 装配口 `scene_anchor=live_anchor(self.session)`（一行，导入名 +1）；**2771 → 2771 行（仍等于预算上限）** |
| `tests/test_chat_roleplay_state.py` | +139 / −0 | 3 条新用例（`live_anchor` 真值表、关闭态清空后仍能压缩的真装配、开启态重绑的对照 pin） |
| `docs/PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` | +170 / −4 | 追加本节；把 §13.3 的退役扫描触发频率改准（每轮 vs 一次性） |
| `docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md` | +1 / −1 | §五 生命周期表「清空聊天记录」一行补关闭态：边界降级成无边界，压缩不停摆 |
| `docs/INDEX.md` | +1 / −1 | 同一条报告条目追加一句 R6 内容（仍是一条登记，不新增文档） |

**未改动（按硬约束）**：`pet/chat/compaction.py`（本轮零改动——降级在边界取值处，计划/请求/提交三条判据都不动）、`pet/chat/session_store.py`、`pet/chat/models.py`、`pet/chat/legacy_widgets.py`、`pet/quick_chat.py`、`pet/chat/agent_tools.py`、`pet/chat/providers.py`（`AgentRuntime` 一行未改）、scheduler / overlay / settings / app services、构建脚本、`CHAT_WIDGETS_PY_LINE_BUDGET`。

### 14.3 性能分析（本轮）

**方法**：`live_anchor` 是一次 O(n) 的 id 扫描（与既有的 `_anchor_still_there` 同形状，同一份实现
被 `sync_session` 与装配口共用），复用 §13.3 已测的同一形状数据：

**方法**：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/bench_rpstate_r7.py`
（每项 2000 次 × 3 轮取最好值）。

| 指标 | 实测 | 触发频率 |
|---|---:|---|
| `live_anchor`（20 条历史，锚点在首部 / 靠尾） | **0.37 / 1.57 µs** | 每条消息一次（装配口；扮演关着也要算，因为边界按真实状态取） |
| `live_anchor`（40 条历史，锚点在首部） | **0.44 µs** | 同上 |
| `live_anchor`（400 条历史，锚点在首部 / 靠尾 m390） | **0.37 / 26.9 µs** | 同上（靠尾 = 扫满整段历史） |
| `live_anchor`（400 条，锚点**已失效** = 扫满才回答） | **27.7 µs** | 清空聊天记录之后的每一轮 |
| `_anchor_present`（`live_anchor` / `_anchor_still_there` 共用实现，400 条命中尾部） | **27.3 µs** | 同上 |

**逐条回答**：

1. **稳态开销变化**：扮演关着时，原来传 `str(self.session.roleplay.get("anchor") or "")`（O(1)），
   现在传 `live_anchor(self.session)`（O(锚点位置) 扫描：40 条历史 0.44 µs、400 条历史
   0.37–27.7 µs，命中越靠前越快）。扮演开着时 `sync_session` 本来就在做同一份扫描
   （`_anchor_still_there`），现在这一条路径上多算一次同样的 O(n)——`_anchor_present` 抽出来
   两处共用，没有第二套逻辑。对照同一路径既有的 `sync_session` 39 µs / `previous_summary` 38 µs，
   这一档在噪声里（最坏 27.7 µs），远小于以秒计的模型请求。
2. **新增路径的绝对成本与触发频率**：没有新路径——只是把"锚点还在不在"这一问多问了一处。
   **顺带纠正 §13.3 的口径**：`covered_for_scene` 的退役扫描**不是一次性**的，旧摘要没被替换前
   每一轮都会重算（20 条 5.8 µs / 400 条 114 µs，按"每轮"记账，不只是换场那一刻）。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有**。`live_anchor` 只读内存里的会话对象。
4. **内存**：无新缓存、无新结构。

### 14.4 行数预算

`pet/chat/widgets.py` **2771 → 2771**（仍等于 `CHAT_WIDGETS_PY_LINE_BUDGET` 上限，**余量 0**）：
本轮只是把一个表达式换成一次函数调用（`+1` 行留给注释/导入名的替换空间由注释压缩抵掉）。
按预算表口径，**下一次再改这个装配口必须先抽「扮演/压缩装配」责任模块**。

### 14.5 测试与消融（先红后绿，真装配优先）

| 阶段 | 命令 | 结果 |
|---|---|---|
| 基线（改动前，R5 提交） | `pytest tests/test_chat_roleplay_state.py -q` | 82 passed |
| 红（新用例 + 上一轮实现） | 同上 | **2 failed / 1 passed**：`live_anchor` 还不存在（ImportError）；真装配那条红的断言原文是 `assert '25b8d806…' == ''`（装配口把失效锚点当边界传下去）；对照那条（扮演开着重绑）本来就该绿（pin） |
| 绿 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **113 passed**（85 + 28） |
| 绿（连跑） | `pytest tests/test_chat_roleplay_state.py -q` ×3 | 85 passed / 5.80 s、5.72 s、5.75 s |

**逐条消融**（`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/ablate_rpstate_r7.py`：
临时回退一条修复 → 跑它的用例 → 按字节恢复）：

| 消融 | 回退后 | 恢复后 |
|---|---|---|
| P2：`live_anchor` 不判存活（修前：直接返回状态里的锚点） | **2 failed / 1 passed** | 3 passed |
| P2：装配口回退成直接取状态里的锚点 | **1 failed / 2 passed**（真装配） | 3 passed |
| （错误修法对照）把 `_scene_boundary` 的"不可知"直接当成 `0` = 从头摘要 | **1 failed / 2 passed**——红的是 R3 的换卡保护 `test_a_card_switch_stops_the_old_scene_from_being_summarized` | 3 passed |
| 全部恢复 | — | **85 passed** |

消融第 3 条就是"为什么不把 `None` 改成 `0`"的机器证据：那条路会让换卡首轮把上一场的历史
摘进本场（R3/R4 已修过的缺陷复活）。

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests scripts` | All checks passed |
| 编译 | `python -m py_compile pet/chat/{roleplay_state,widgets}.py tests/test_chat_roleplay_state.py` | 通过 |
| 新用例 + 压缩族 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **113 passed** |
| 全部 chat 族 + 快捷 + 会话存储 | `pytest tests/test_chat_*.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_session_store_async.py -q` | **740 passed / 1 skipped**（79.91 s） |
| 架构红线 + 报告纪律 | `pytest tests/test_architecture.py tests/test_pr_report_discipline.py -q` | **306 passed** |
| 全量 | 未跑（按指令只跑聚焦族） | — |

### 14.6 实机运行记录（本轮）

**本机真实环境**（Windows 11 / CPython 3.13.7 / 真 Qt `QApplication`，offscreen），
命令：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/probe_rpstate_r7.py`
（真 `Config` → 真 `ChatWindow` → 真 `SessionStore` → 真 `schedule_compaction` 后台线程；
`service.send` 与压缩 `_complete_json` 只拦在网络边界上）。第 2 段把**修前装配口会传的那个
失效锚点**原样喂给同一个真调度口，用作对照。

```text
== 1. 扮演关着 + 清空聊天记录（本轮修的路径）==
  状态里的锚点（已失效）: f5e441e4db9d472191d19ca3a524abc5
  装配口交给压缩的 scene_anchor: '' （降级成空串 = 无边界）
  roleplay_active: False
  压缩已安排: True / 请求里出现新消息: True
  请求里出现已删的旧消息: False
  盘上 summary: {"text": "关着扮演清空之后的摘要", "covered": ["727cd092…", "5cad84bf…", …]}
  盘上 roleplay 的锚点仍是失效值（关着扮演不许动状态）: True
== 2. 修前：把失效锚点当边界传下去（等价复现）==
  压缩已安排: False / 请求条数: 0
  盘上 summary（空 = 一轮都没压过，永久停摆）: {}
== 3. 对照：扮演开着 + 清空聊天记录（重绑那条老路不变）==
  装配口交给压缩的 scene_anchor: '3a45be9514ab40cc94919e1e51403b6b'
  换了锚点（重绑）: True
  锚点是当前会话里的消息: True
  roleplay_active: True
```

这一段证明了本轮的六件事：① 关闭态清空之后装配口交出的边界是**空串**（降级），不再是那个
失效的锚点；② 压缩**照常排上**并写出摘要，`covered` 是本场新消息的 id；③ 请求里只有清空之后
的新消息，**没有**已删的旧消息；④ 关着扮演时压缩**没有**动状态（锚点仍是那个失效值）；⑤ 修前
的入参在同一台机器、同一条真链上复现了停摆（`scheduled=False`、0 个请求、`summary` 一直是空）；
⑥ 扮演开着时走的仍是重绑老路（新锚点、在消息里、`roleplay_active=True`）。

**用户可见行为**：窗口没有真的弹到桌面上（offscreen）；"清空聊天记录之后压缩出来的摘要好不好"
要真模型才能看，本轮**没有人眼验收记录**。

**无法自动验证的能力（如实登记）**：真实模型在"边界降级、从头摘要"的请求上给出的摘要质量——
本机**没有发过真实压缩请求**（探针与用例的 provider 都是替身）。

### 14.7 本轮确认的已知边界

1. **边界失效后"从头摘要"**：降级路径下 `plan_compaction` 从窗口开头挑未覆盖消息。清空聊天记录
   之后本来就没有旧消息，等价于"整段都是本场"；手工删掉锚点消息这种极端情形下，之前的消息
   可能被并进本次摘要——这与"整段历史本来就在同一个窗口里"一致，代价远小于永久停摆，也**不会**
   把别的场景的 `cast`/`threads` 挂到本场（`(scene_rev, anchor)` 提交闸还在）。
2. **关闭态清空之后状态里的锚点仍然是失效值**（本轮不重绑、不清状态）：这是"关掉扮演不清状态"
   的既有约定；重新打开扮演时 `sync_session` 会重绑并（按 R3 的规则）丢弃旧 `cast`/`threads`。
3. **摘要身份在关闭态清空后可能"看起来仍匹配"**：关闭态不重绑锚点，摘要记的身份与状态一致，
   所以旧摘要不会被判成"别的场"（`previous_summary` 保留它）。这是"清空不清摘要"这条既有 quirk
   的延续（摘要正文会继续注入，见 §11.7.2）；扮演开着时则会因为重绑而退役旧摘要。
4. **`live_anchor` 不改变 R3 的"待答消息"延迟**：锚点就是本轮待答消息时，它仍在会话里但不在
   `messages[:-1]` 里，这一轮照样不压（下一轮自然恢复）——两件事用不同的判据，互不替代。
5. **只有现代窗排压缩**：经典窗与快捷气泡不调用 `schedule_compaction`，所以本轮的 P2 只可能
   出现在现代窗（三面一致的是注入/落盘那条 seam）。

## 十五、复核轮（2026-10-24 R7）：派发身份不能跟着裁切边界一起丢

> 第十四节（R6）保持原样。本节追加**第七轮**审查确认的 P2。同一分支第七段，
> 基于 `main` @ `93459ced`。

### 15.1 缺陷、修法

| 项 | 缺陷（复现链） | 修法 | 回归用例 |
|---|---|---|---|
| **P2** | **空边界把身份闸整条跳过**：关闭扮演 + 清空聊天记录后 `live_anchor` 返回空串（R6 的降级），调度批次按"从头挑历史"选好；在**后台读状态之前**，用户重新开启扮演并发了一条消息 → `sync_session` 重绑出新锚点/新身份。后台读到的是新身份，但因为传入的 `bound=""`，`compaction._run` 里的身份闸（`if bound and identity[1] != bound`）被整条跳过 ⇒ 旧批消息的摘要被盖成**新场**的身份；之后开启态的压缩就会把旧内容抽进新场的 `cast`/`threads` | **把"可用的裁切边界"与"派发时的场景身份"分开传**：新增 `roleplay_state.dispatch_scene(session) -> (可用边界, (scene_rev, anchor))`（一次 `clean_state` 算出两者，`live_anchor` 变成它的单值视图）；`schedule_compaction(..., expect_identity=)` 把身份一路带到后台，`_run` 在**任何边界形态下**都校验 `identity != expected` → **放弃本次压缩**（不写请求、不写摘要、不写状态），下一轮重来。`expect_identity` 为空元组（无扮演/无状态）时不新增任何检查 → 逐字节旧行为；空边界但身份一致（关闭态清空后正常继续）照常压缩 | `test_dispatch_scene_separates_the_boundary_from_the_identity`（真值表：边界失效但身份在 / 无状态两者都空）、`test_a_dispatched_compaction_dies_when_the_scene_is_rebound_before_the_read`（**确定性钩子**：后台第一次读状态时正好完成"重开扮演 + 重绑"，断言 0 请求 / 不写摘要 / 状态不动 / 下一轮正常压缩）、`test_an_empty_boundary_with_a_matching_identity_still_compacts`、`test_the_window_dispatches_the_dispatch_time_identity`（真装配：关闭态清空后边界为空、身份照旧传下去） |

**确定性钩子（不靠 sleep）**：测试用例里把 store 包一层（`_StoreRebindingAtRead`），
在后台**第一次** `load` 时先把"用户重开扮演 + 新一场的 `sync_session` 重绑"落到盘上，
再把最新会话交给后台。`_run` 读到状态的那一刻正好在重绑之后——时序是构造出来的，
不是赌出来的。探针里用的是同一手法（外加 `_inflight` 状态轮询，无固定 sleep）。

**契约（写进 docstring）**：

| 情形 | 派发（装配口） | 后台 `_run` |
|---|---|---|
| 扮演开着、锚点活着 | `scene_anchor=锚点`，`expect_identity=(rev, anchor)` | 身份一致 → 正常压缩；不一致（换卡/重绑在途）→ 放弃 |
| 扮演关着、锚点已失效（清空聊天记录） | `scene_anchor=""`，`expect_identity=(rev, 死锚点)` | 身份一致 → **照常压缩**（空边界 = 从头挑）；被重开扮演重绑 → 放弃 |
| 无扮演 / 无状态会话 | `("", ("", ""))` | 不新增检查，逐字节旧行为 |
| 锚点活着但不在这一批（换卡首轮待答消息） | `scene_anchor=锚点` | 计划为空（R3 行为不变），身份闸也不额外拦 |

**不新增**：LLM 调用、配置键、写盘通道、线程（`expect_identity` 只是线程参数）。

### 15.2 修改文件说明（本轮）

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/roleplay_state.py` | +27 / −13 | 新增 `dispatch_scene(session) -> (可用边界, 场景身份)`（一次 `clean_state`）；`live_anchor` 改成它的单值视图（文档补"只有边界不够"） |
| `pet/chat/compaction.py` | +20 / −1 | `schedule_compaction(..., expect_identity=("", ""))` → `_run_safely` → `_run`；`_run` 在任何边界形态下都校验派发身份，不一致就放弃（新增一条 info 日志）；原来的 `bound` 闸保留给只传边界的调用方 |
| `pet/chat/widgets.py` | +5 / −5 | 装配口改用 `dispatch_scene(self.session)`，把边界与身份一起交给压缩；注释压成 1 行；**2771 → 2771 行（仍等于预算上限）** |
| `tests/test_chat_roleplay_state.py` | +215 / −2 | 4 条新用例（`dispatch_scene` 真值表、确定性钩子的"派发作废"、空边界+身份一致仍压缩、真装配传身份）；`_run_compaction` 替身支持 `expect_identity`；R6 的真装配用例补传/断言派发身份 |
| `docs/PR-REPORT-ROLEPLAY-STATE-2026-10-24.md` | +154 / −0 | 追加本节（缺陷、契约、实测、消融、实机、已知边界） |
| `docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md` | +3 / −0 | §四 补一句"裁切边界与派发身份是两件事" |
| `docs/INDEX.md` | +1 / −1 | 同一条报告条目追加一句 R7 内容（仍是一条登记，不新增文档） |

**未改动（按硬约束）**：`pet/chat/session_store.py`、`pet/chat/models.py`、`pet/chat/legacy_widgets.py`、`pet/quick_chat.py`、`pet/chat/agent_tools.py`、`pet/chat/providers.py`（`AgentRuntime` 一行未改）、scheduler / overlay / settings / app services、构建脚本、`CHAT_WIDGETS_PY_LINE_BUDGET`。

### 15.3 性能分析（本轮）

**方法**：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/bench_rpstate_r8.py`
（每项 2000 次 × 3 轮取最好值）。环境：Windows 11 / CPython **3.13.7** / 本机桌面会话。

| 指标 | 实测 | 触发频率 |
|---|---:|---|
| `dispatch_scene`（20 / 40 条历史，锚点在首部） | **24.0 / 23.9 µs** | 每条消息一次（装配口） |
| `dispatch_scene`（400 条历史，锚点在首部 / 靠尾 m390） | **23.9 / 51.9 µs** | 同上（靠尾 = 加上扫满整段历史） |
| `dispatch_scene`（400 条，锚点已失效 = 扫满） | **52.6 µs** | 清空聊天记录之后的每一轮 |
| `dispatch_scene`（400 条，非扮演无状态） | **0.52 µs** | 同上（早返回，不跑 `clean_state`） |
| 其中 `clean_state`（v2 状态，对照） | **24.0 µs** | 就是上面那 24 µs 的来源 |
| 其中 `_anchor_present`（400 条，命中尾部，对照） | **27.4 µs** | 上一轮已测的同形状扫描 |

**逐条回答**：

1. **稳态开销变化**：扮演会话（有状态）每条消息 **+24 µs**——`dispatch_scene` 为了给出身份
   必须清洗一次状态（`clean_state`），而上一轮的单值 `live_anchor` 是直接读字典（0.4–27.7 µs）。
   非扮演/无状态会话 **0.5 µs**（`clean_state({})` 早返回）。对照同一路径既有的 `previous_summary`
   38 µs、`sync_session` 39 µs、`render_state` 86 µs，这是同一量级的又一份，仍远小于以秒计的
   模型请求。**已知的可省项**：装配口现在有两次 `clean_state`（`previous_summary` 一次、
   `dispatch_scene` 一次）；要合需要把 `previous_summary` 也改成接收已清洗状态，属接口调整，
   本轮不做（13.3 那种"顺手压一行"才是本轮的纪律）。
2. **新增路径的绝对成本与触发频率**：没有新路径——`expect_identity` 只是一个线程参数，
   后台多一次元组比较（<0.1 µs）。`_run` 在放弃时**少发一次请求**（比修前更省）。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**没有**。
4. **内存**：无新缓存；身份是 `(str, str)` 元组。

### 15.4 行数预算

`pet/chat/widgets.py` **2771 → 2771**（仍等于 `CHAT_WIDGETS_PY_LINE_BUDGET` 上限，**余量 0**）。
本轮在装配口加了"两值解包 + 一个关键字参数"两行，靠把 3 行注释压成 1 行抵掉。
按预算表口径，**下一次再改这个装配口必须先抽「扮演/压缩装配」责任模块**。

### 15.5 测试与消融（先红后绿，真装配优先）

| 阶段 | 命令 | 结果 |
|---|---|---|
| 基线（改动前，R6 提交） | `pytest tests/test_chat_roleplay_state.py -q` | 85 passed |
| 红（新用例 + 上一轮实现） | 同上 | **4 failed**：`dispatch_scene` 还不存在（ImportError×2）、`_run_compaction` 不认识 `expect_identity`（TypeError）、真装配 `KeyError: 'expect_identity'` |
| 绿 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **117 passed**（89 + 28） |
| 绿（连跑） | `pytest tests/test_chat_roleplay_state.py -q` ×3 | 89 passed / 6.05 s、6.02 s、6.31 s |

**逐条消融**（`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/ablate_rpstate_r8.py`）：

| 消融 | 回退后 | 恢复后 |
|---|---|---|
| P2：后台跳过派发身份闸（修前：只比可用边界） | **1 failed**（确定性钩子那条：请求被发了出去） | 4 passed |
| P2：`dispatch_scene` 在边界失效时连身份一起丢 | **4 failed**（真值表 + 钩子 + 空边界 + 真装配全红） | 4 passed |
| P2：装配口只传边界、不传派发身份 | **1 failed**（真装配那条） | 4 passed |
| 全部恢复 | — | **89 passed** |

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests scripts` | All checks passed |
| 编译 | `python -m py_compile pet/chat/{compaction,roleplay_state,widgets}.py tests/test_chat_roleplay_state.py` | 通过 |
| 新用例 + 压缩族 | `pytest tests/test_chat_roleplay_state.py tests/test_chat_compaction.py -q` | **117 passed** |
| 全部 chat 族 + 快捷 + 会话存储 | `pytest tests/test_chat_*.py tests/test_quick_chat.py tests/test_child_bubble_quick_chat.py tests/test_session_store_async.py -q` | **744 passed / 1 skipped**（81.95 s） |
| 架构红线 + 报告纪律 | `pytest tests/test_architecture.py tests/test_pr_report_discipline.py -q` | **306 passed** |
| 全量 | 未跑（按指令只跑聚焦族） | — |

### 15.6 实机运行记录（本轮）

**本机真实环境**（Windows 11 / CPython 3.13.7 / 真 Qt `QApplication`，offscreen），
命令：`PYTHONPATH=. QT_QPA_PLATFORM=offscreen python .scratch/probe_rpstate_r8.py`
（真 `Config` → 真 `ChatWindow` → 真 `SessionStore` → 真 `schedule_compaction` 后台线程；
`service.send` 与压缩 `_complete_json` 只拦在网络边界上；后台线程的结束用 `_inflight`
状态轮询，没有固定 sleep）。

```text
== 1. 现在：派发（空边界 + 派发身份）→ 后台读到的是重绑后的新场 ==
  派发: scene_anchor='' / expect_identity=('5bbf306dfdec', '15bdd711…')（旧状态 5bbf306dfdec/15bdd711…）
  请求条数: 0（要求 0）
  盘上 summary 仍是空: True
  状态是重绑后的那一场: True
  状态里没有旧批的人物/线索: True
== 2. 修前：只传可用边界（身份闸被跳过）==
  请求条数: 1（修前会发出去）
  盘上 summary: {"text": "旧批内容的摘要", "covered": ["f114e336…", "0c89b046…", …]}
  摘要被盖成重绑后的新场身份: True（摘要 ('5bbf306dfdec', 'n23') / 重绑后 ('5bbf306dfdec', 'n23')）
== 3. 下一轮（身份一致）照常压缩 ==
  派发: scene_anchor='' / expect_identity=('5bbf306dfdec', 'n22')
  请求条数: 1 / 摘要写成: '重建之后的摘要'
  摘要身份 == 当前这一场: True
```

这一段证明了本轮的六件事：① 关闭态清空之后派发的是"**空边界 + 旧场身份**"；
② 后台读到重绑后的新场时**一个请求都不发**、**不写摘要**、状态一个字节没动；
③ 修前的等价入参（身份为空）会把旧批内容的摘要写出去，并盖成**重绑后的新场身份**
（缺陷复现）；④ 下一轮身份一致时照常压缩，摘要盖的是当前这一场的身份；⑤ 空边界 +
身份一致仍然能压（第 3 段就是这条路）；⑥ 关闭态下压缩不动状态。

**用户可见行为**：窗口没有真的弹到桌面上（offscreen）；"放弃之后下一轮压缩出来的摘要好不好"
要真模型才能看，本轮**没有人眼验收记录**。

**无法自动验证的能力（如实登记）**：真实模型在"放弃了一轮、下一轮才压"的时序下给出的摘要
质量——本机**没有发过真实压缩请求**（探针与用例的 provider 都是替身）。

### 15.7 本轮确认的已知边界

1. **放弃是"这一轮不发"，不是"这一段历史丢掉"**：消息、`covered`、摘要都没动，下一轮会重新
   按新身份派发并压缩；只多花一轮的延迟。若用户频繁开关扮演，最坏情况是"每轮都被放弃"，
   直到场景稳定下来——方向是"宁可晚压，也不许把旧内容盖成新场"。
2. **派发身份只防"场景变了"，不防"消息被改了"**：若两个窗口在同一场戏里同时写，身份一致
   仍然会压（`_commit_summary` 的 `(scene_rev, anchor)` 提交闸兜底）。
3. **两次 `clean_state`（装配口）**：`previous_summary` 与 `dispatch_scene` 各清洗一次状态
   （≈48 µs/轮，仅扮演会话）。合并需要改 `previous_summary` 的入参契约，本轮不做（15.3.1）。
4. **只传边界的旧调用方仍然只受旧闸保护**：`_run` 保留了 `bound` 闸（R3 起就在），
   但没有 `expect_identity` 的调用方在"空边界 + 场景变了"这条路上仍然会漏——产品里唯一的
   调用方（现代窗）已经传了；这是接口的默认值，不是遗漏（docstring 已写明）。
5. **只有现代窗排压缩**：经典窗与快捷气泡不调用 `schedule_compaction`，所以本轮的 P2 只可能
   出现在现代窗。
